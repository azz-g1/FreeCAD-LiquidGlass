# SPDX-License-Identifier: LGPL-2.1-or-later

"""Geometric Sight: MCP tools and resources that look at documents and shapes.

Frames
    ``global`` (the default) is the frame of the document, with every container
    and link placement applied. ``local`` is the frame of the object's immediate
    container: its own placement is applied, those above it are not. Lengths are
    in mm, areas in mm2, volumes in mm3 and angles in deg.

Object references
    A reference is an internal name (``object``) or a dot separated path of
    internal names (``object_path``, such as ``Fixture.Box.``). A name or a path
    that starts below the top level is completed from ``DocumentObject.Parents``.
    A reference that stands for several instances is refused.

Subelement references
    ``FaceN``, ``EdgeN`` and ``VertexN`` are positions in the current shape and
    can name something else after any change. A ``state_token`` ties them to the
    shape they were read from. A tool that changes something must call
    ``validate_subelement_reference`` on the main thread, right before it opens
    its transaction.

Reading never opens a transaction. ``Part`` and ``FreeCADGui`` are only imported
inside a call, so that the module loads in every build.
"""

import dataclasses
import functools
import hashlib
import importlib.util
import itertools
import json
import math
import re

from mcpserver import guards, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object

_UNITS = {"length": "mm", "area": "mm2", "volume": "mm3", "angle": "deg"}
_SUBELEMENT = re.compile(r"(Face|Edge|Vertex)([1-9][0-9]*)")
_SHAPE_LISTS = {"Face": "Faces", "Edge": "Edges", "Vertex": "Vertexes"}
_DEFAULT_LIMIT = 50
_MAX_LIMIT = 500
_LINEAR_TOL = 1e-6
_VOLUME_TOL = 1e-6
_MAX_POINT_PAIRS = 20
_MAX_ITEMS = 100
_MAX_TEXT = 2000


def _part():
    try:
        import Part
    except ImportError as error:
        message = f"the Part module is not available: {error}"
        raise GuardError("PART_UNAVAILABLE", message) from error
    return Part


def _gui():
    import FreeCAD

    if not FreeCAD.GuiUp:
        raise GuardError("GUI_UNAVAILABLE", "the selection needs the FreeCAD graphical interface")
    import FreeCADGui

    return FreeCADGui


# ---------------------------------------------------------------------------
# JSON values


def _num(value) -> float | None:
    """Return ``value`` as a JSON number, or None for an unbounded one."""
    value = float(value)
    # OpenCASCADE uses 1e100 and up for infinite geometry.
    if not math.isfinite(value) or abs(value) > 1e50:
        return None
    return value + 0.0  # no negative zero


def _vector(vector) -> list:
    return [_num(vector.x), _num(vector.y), _num(vector.z)]


def _rotation(rotation) -> dict:
    return {"axis": _vector(rotation.Axis), "angle_deg": _num(math.degrees(rotation.Angle))}


def _placement(placement) -> dict:
    return {"position": _vector(placement.Base), "rotation": _rotation(placement.Rotation)}


def _bound_box(shape) -> dict:
    # Exact, and independent of whether the shape has been triangulated for display.
    box = shape.optimalBoundingBox(False, False)
    names = ("XMin", "XMax", "YMin", "YMax", "ZMin", "ZMax", "XLength", "YLength", "ZLength")
    return {name: _num(getattr(box, name)) for name in names}


def _json_value(value, depth: int = 0):
    """Describe a property value with JSON types."""
    import FreeCAD

    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return _num(value)
    if isinstance(value, str):
        return value[:_MAX_TEXT]
    if isinstance(value, FreeCAD.Vector):
        return _vector(value)
    if isinstance(value, FreeCAD.Placement):
        return _placement(value)
    if isinstance(value, FreeCAD.Rotation):
        return _rotation(value)
    if isinstance(value, FreeCAD.Matrix):
        return [_num(item) for item in value.A]
    if isinstance(value, FreeCAD.Units.Quantity):
        return {"value": _num(value.Value), "text": value.UserString}
    if isinstance(value, FreeCAD.DocumentObject):
        return {"document": value.Document.Name, "object": value.Name}
    if depth < 3 and isinstance(value, (list, tuple)):
        items = [_json_value(item, depth + 1) for item in value[:_MAX_ITEMS]]
        if len(value) > _MAX_ITEMS:
            items.append({"truncated": len(value) - _MAX_ITEMS})
        return items
    if depth < 3 and isinstance(value, dict):
        pairs = itertools.islice(value.items(), _MAX_ITEMS)
        return {str(key): _json_value(item, depth + 1) for key, item in pairs}
    if hasattr(value, "ShapeType"):
        return {"shape": "null" if value.isNull() else value.ShapeType}
    return str(value)[:_MAX_TEXT]


# ---------------------------------------------------------------------------
# Object paths


@dataclasses.dataclass(frozen=True)
class Target:
    """One instance of an object: ``parts`` leads from ``root`` to ``obj``."""

    document: object
    root: object
    parts: tuple[str, ...]
    obj: object
    parent: object  # the object before ``obj`` on the path, None if it is the root

    @property
    def subname(self) -> str:
        return "".join(f"{part}." for part in self.parts)

    @property
    def path(self) -> str:
        return _path(self.root, self.parts)


def _path(root, parts) -> str:
    return f"{root.Name}." + "".join(f"{part}." for part in parts) if parts else root.Name


def _path_objects(root, parts) -> list:
    """Return the objects along ``parts``, ``root`` included."""
    objects = [root]
    for count in range(1, len(parts) + 1):
        subname = "".join(f"{part}." for part in parts[:count])
        child = root.getSubObject(subname, retType=1)
        if child is None:
            raise GuardError(
                "PATH_NOT_FOUND",
                f"{_path(root, parts[:count])} names no object; pass a Face, Edge or Vertex "
                "as subelement",
            )
        objects.append(child)
    return objects


def _containing_chains(obj) -> list[tuple]:
    """Return the distinct ``(root, parts)`` under which containers show ``obj``."""
    chains = {}
    for root, subname in obj.Parents:
        parts = [part for part in subname.split(".") if part]
        objects = _path_objects(root, parts)
        # A link to a container also answers to the name of what it links to. That
        # step replaces the object by the link, so it is no containment.
        start = 0
        for index in range(len(parts)):
            before, after = objects[index], objects[index + 1]
            if before != after and before.getLinkedObject(recursive=False) == after:
                start = index + 1
        root, parts = objects[start], parts[start:]
        # An instance inside another document cannot be named from this one.
        if parts and root.Document == obj.Document:
            chains[(root.Name, tuple(parts))] = (root, tuple(parts))
    return [chains[key] for key in sorted(chains)]


def resolve_target(
    document, object_name: str | None = None, object_path: str | None = None
) -> Target:
    """Return the one instance that a name or a path stands for."""
    if (object_name is None) == (object_path is None):
        raise GuardError("INVALID_REFERENCE", "pass either object or object_path")
    if object_path is None:
        parts = [object_name]
    else:
        parts = object_path.removesuffix(".").split(".")
        if not all(parts) or any(part.startswith("$") for part in parts):
            raise GuardError(
                "INVALID_REFERENCE", f"{object_path!r} is not a dot separated path of names"
            )
    root = get_object(document, parts[0])
    below = tuple(parts[1:])
    chains = _containing_chains(root)
    if len(chains) > 1:
        candidates = [_path(top, chain + below) for top, chain in chains]
        raise GuardError(
            "AMBIGUOUS_PATH",
            f"{parts[0]} has several instances; pass one of: {', '.join(candidates)}",
            {"candidates": candidates},
        )
    if chains:
        root, below = chains[0][0], chains[0][1] + below
    objects = _path_objects(root, below)
    parent = objects[-2] if below else None
    return Target(document, root, below, objects[-1], parent)


@dataclasses.dataclass(frozen=True)
class ResolvedShape:
    target: Target
    frame: str
    shape: object
    matrix: object  # global placement of the target; None in the local frame

    @property
    def has_shape(self) -> bool:
        shape = self.shape
        return not shape.isNull() and bool(shape.Faces or shape.Edges or shape.Vertexes)


def _shape_of(target: Target, frame: str) -> ResolvedShape:
    part = _part()
    if frame == "global":
        shape, matrix, _ = part.getShape(target.root, target.subname, transform=True, retType=1)
    else:
        if target.parts:
            subname = f"{target.parts[-1]}."
            shape = part.getShape(target.parent, subname, transform=False)
        else:
            shape = part.getShape(target.root, "", transform=True)
        matrix = None
    return ResolvedShape(target, frame, shape, matrix)


def resolve_target_shape(
    document,
    object_name: str | None = None,
    object_path: str | None = None,
    frame: str = "global",
) -> ResolvedShape:
    """Resolve a reference and return its shape, which may be null (see ``has_shape``)."""
    return _shape_of(resolve_target(document, object_name, object_path), frame)


def _require_shape(resolved: ResolvedShape) -> None:
    if not resolved.has_shape:
        raise GuardError("NULL_SHAPE", f"{resolved.target.path} has no shape")


# ---------------------------------------------------------------------------
# State tokens


def _samples(function, first: float, last: float, count: int) -> list:
    step = (last - first) / (count - 1)
    return [function(first + step * index) for index in range(count)]


def _geometry_type(shape, attribute: str) -> str:
    """Return the class name of ``edge.Curve`` or ``face.Surface``."""
    try:
        return type(getattr(shape, attribute)).__name__
    except TypeError:  # a geometry that has no Python class
        return "unknown"


def _edge_summary(edge) -> list:
    if edge.Degenerated:
        return ["degenerated", edge.Orientation]
    first, last = edge.ParameterRange
    points = _samples(edge.valueAt, first, last, 5)
    kind = _geometry_type(edge, "Curve")
    return [kind, edge.Orientation, edge.Length, [list(p) for p in points]]


def _face_summary(face) -> list:
    umin, umax, vmin, vmax = face.ParameterRange
    points = [
        list(point)
        for u in _samples(float, umin, umax, 3)
        for point in _samples(functools.partial(face.valueAt, u), vmin, vmax, 3)
    ]
    return [
        _geometry_type(face, "Surface"),
        face.Orientation,
        face.Area,
        list(face.CenterOfMass),
        list(face.normalAt((umin + umax) / 2, (vmin + vmax) / 2)),
        [len(wire.Edges) for wire in face.Wires],
        points,
    ]


def _rounded(value):
    if isinstance(value, float):
        number = _num(value)
        return None if number is None else round(number, 7) + 0.0
    if isinstance(value, (list, tuple)):
        return [_rounded(item) for item in value]
    return value


def compute_shape_state_token(resolved: ResolvedShape) -> str:
    """Return a token for the global shape of one instance in one opened document.

    It changes with the geometry, the topology order, the orientations or the
    placement of that instance, and when the document is reopened. Edits of other
    objects keep it, and undoing a change brings the old token back.
    """
    from mcpserver import dispatcher

    document = resolved.target.document
    digest = hashlib.sha256()

    def feed(value) -> None:
        digest.update(json.dumps(_rounded(value), separators=(",", ":")).encode("utf-8"))
        digest.update(b"\n")

    shape = resolved.shape
    feed(
        [
            dispatcher.get_document_generation(document.Name),
            document.Name,
            resolved.target.path,
            list(resolved.matrix.A),
        ]
    )
    feed([shape.ShapeType, shape.Orientation, _counts(shape)])
    for vertex in shape.Vertexes:
        feed([vertex.Orientation, list(vertex.Point)])
    for edge in shape.Edges:
        feed(_edge_summary(edge))
    for face in shape.Faces:
        feed(_face_summary(face))
    return f"st1-{digest.hexdigest()}"


def _check_state_token(resolved: ResolvedShape, expected: str) -> None:
    """``resolved`` is in the global frame."""
    if not resolved.has_shape or compute_shape_state_token(resolved) != expected:
        raise GuardError(
            "STALE_REFERENCE",
            f"the state token does not match {resolved.target.path}; inspect the shape again",
            {"object_path": resolved.target.path},
        )


def _subshape(resolved: ResolvedShape, subelement: str):
    match = _SUBELEMENT.fullmatch(subelement)
    if match:
        shapes = getattr(resolved.shape, _SHAPE_LISTS[match.group(1)])
        index = int(match.group(2))
        if index <= len(shapes):
            return shapes[index - 1]
    raise GuardError(
        "SUBELEMENT_NOT_FOUND", f"{resolved.target.path} has no subelement {subelement}"
    )


def validate_subelement_reference(
    document, object_or_path: str, subelement: str | None, expected_state_token: str | None
) -> tuple[ResolvedShape, object]:
    """Return ``(global shape, subshape)`` of a reference that is still current.

    Raises ``STALE_REFERENCE`` if the token is not that of the shape as it is now.
    Nothing is changed. The subshape is None without a ``subelement``.
    """
    if not expected_state_token:
        raise GuardError("STATE_TOKEN_REQUIRED", "pass the state_token of the inspected shape")
    key = "object_path" if "." in object_or_path else "object_name"
    resolved = resolve_target_shape(document, **{key: object_or_path})
    _check_state_token(resolved, expected_state_token)
    return resolved, _subshape(resolved, subelement) if subelement else None


def _requested_shape(document, arguments: dict) -> ResolvedShape:
    """Resolve the reference of ``arguments`` and check its token, if it has one."""
    frame = arguments.get("frame", "global")
    target = resolve_target(document, arguments.get("object"), arguments.get("object_path"))
    token = arguments.get("state_token")
    if token is not None:
        resolved = _shape_of(target, "global")
        _check_state_token(resolved, token)
        if frame == "global":
            return resolved
    return _shape_of(target, frame)


def _header(document, target: Target | None = None, frame: str = "global") -> dict:
    return {
        "document": document.Name,
        "object": target.obj.Name if target else None,
        "object_path": target.path if target else None,
        "frame": frame,
        "units": _UNITS,
    }


def _token_of(resolved: ResolvedShape) -> str:
    if resolved.frame != "global":
        resolved = _shape_of(resolved.target, "global")
    return compute_shape_state_token(resolved)


def _page(arguments: dict, items: list) -> tuple[list, dict]:
    offset = arguments.get("offset", 0)
    limit = arguments.get("limit", _DEFAULT_LIMIT)
    selected = items[offset : offset + limit]
    info = {
        "offset": offset,
        "limit": limit,
        "total": len(items),
        "has_more": offset + len(selected) < len(items),
    }
    return selected, info


# ---------------------------------------------------------------------------
# Document tree and objects


def _kind(obj) -> str:
    for type_name, kind in (
        ("App::Part", "part"),
        ("PartDesign::Body", "body"),
        ("App::Link", "link"),
        ("App::LinkElement", "link"),
        ("App::LinkGroup", "link"),
        ("Sketcher::SketchObject", "sketch"),
        ("App::VarSet", "varset"),
        ("App::DocumentObjectGroup", "group"),
    ):
        if obj.isDerivedFrom(type_name):
            return kind
    return "feature"


def _children(obj) -> list:
    # Only own properties: a link can answer attribute reads for what it links to.
    properties = obj.PropertiesList
    return [
        child
        for name in ("Group", "ElementList")
        if name in properties
        for child in getattr(obj, name)
        if child is not None and child.Document == obj.Document
    ]


def _origin_names(document) -> set[str]:
    names = set()
    for obj in document.Objects:
        origin = obj.Origin if "Origin" in obj.PropertiesList else None
        if origin is not None and "OriginFeatures" in origin.PropertiesList:
            names.add(origin.Name)
            names.update(feature.Name for feature in origin.OriginFeatures)
    return names


def _tree_entry(obj, parent: str | None, depth: int, children: list[str]) -> dict:
    entry = {
        "name": obj.Name,
        "label": obj.Label,
        "type": obj.TypeId,
        "kind": _kind(obj),
        "parent": parent,
        "depth": depth,
        "children": children,
        "visibility": bool(obj.Visibility),
        "state": list(obj.State),
        "error": obj.getStatusString() if "Invalid" in obj.State else None,
    }
    if obj.isDerivedFrom("PartDesign::Body"):
        entry["tip"] = obj.Tip.Name if obj.Tip else None
    linked = obj.getLinkedObject(recursive=False)
    if linked is not None and linked != obj:
        entry["linked_object"] = {"document": linked.Document.Name, "object": linked.Name}
    return entry


def _tree(document, include_origin: bool) -> list[dict]:
    """Return the objects in the order of the tree, every one exactly once."""
    skipped = set() if include_origin else _origin_names(document)
    objects = {obj.Name: obj for obj in document.Objects if obj.Name not in skipped}
    containers: dict[str, list[str]] = {name: [] for name in objects}
    for name, obj in objects.items():
        for child in _children(obj):
            if child.Name in containers and child.Name != name:
                containers[child.Name].append(name)

    depths: dict[str, int] = {}

    def depth_of(name: str, seen: frozenset = frozenset()) -> int:
        if name not in depths:
            above = [c for c in containers[name] if c not in seen]
            depths[name] = max((depth_of(c, seen | {name}) + 1 for c in above), default=0)
        return depths[name]

    # The innermost container owns an object: a folder inside a Part, say.
    parents = {
        name: max(above, key=depth_of) if above else None for name, above in containers.items()
    }
    below: dict[str | None, list[str]] = {}
    for name, parent in parents.items():
        below.setdefault(parent, []).append(name)

    entries = []
    visited = set()

    def visit(name: str, parent: str | None, depth: int) -> None:
        if name in visited:
            return
        visited.add(name)
        children = below.get(name, [])
        entries.append(_tree_entry(objects[name], parent, depth, children))
        for child in children:
            visit(child, name, depth + 1)

    for name in below.get(None, []):
        visit(name, None, 0)
    for name in objects:  # members of a dependency cycle
        visit(name, None, 0)
    return entries


def _get_document_tree(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    entries, page = _page(arguments, _tree(document, arguments.get("include_origin", False)))
    return {**_header(document), "objects": entries, **page}


def _global_placement(target: Target) -> dict:
    import FreeCAD

    placement = FreeCAD.GeoFeature.getGlobalPlacementOf(target.obj, target.root, target.subname)
    _, matrix = target.root.getSubObject(
        target.subname, retType=1, matrix=FreeCAD.Matrix(), transform=True
    )
    # getGlobalPlacementOf leaves out a link that follows its target's placement
    # (LinkTransform); the matrix along the path does not.
    values = zip(placement.toMatrix().A, matrix.A)
    if any(abs(left - right) > 1e-7 for left, right in values):
        placement = FreeCAD.Placement(matrix)
    return _placement(placement)


def _object_names(document, objects) -> list[str]:
    names = [
        obj.Name if obj.Document == document else f"{obj.Document.Name}#{obj.Name}"
        for obj in objects
    ]
    return list(dict.fromkeys(names))


def _properties(obj) -> dict:
    properties = {}
    for name in obj.PropertiesList:
        type_name = obj.getTypeIdOfProperty(name)
        if type_name == "Part::PropertyShapeCache":  # FreeCAD's own, filled by reading
            continue
        try:
            value = _json_value(obj.getPropertyByName(name))
        except Exception as error:  # one unreadable property must not hide the rest
            value = {"unreadable": f"{type(error).__name__}: {error}"}
        properties[name] = {"type": type_name, "value": value}
    return properties


def _object_info(document, target: Target, frame: str) -> dict:
    obj = target.obj
    local = getattr(obj, "Placement", None)
    return {
        **_header(document, target, frame),
        "name": obj.Name,
        "label": obj.Label,
        "type": obj.TypeId,
        "Placement": {
            "local": _placement(local) if local is not None else None,
            "global": _global_placement(target),
        },
        "Properties": _properties(obj),
        "ExpressionEngine": {path: text for path, text in obj.ExpressionEngine},
        "InList": _object_names(obj.Document, obj.InList),
        "OutList": _object_names(obj.Document, obj.OutList),
        "State": list(obj.State),
        "StatusString": obj.getStatusString(),
    }


def _get_object_info(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    target = resolve_target(document, arguments.get("object"), arguments.get("object_path"))
    return _object_info(document, target, arguments.get("frame", "global"))


# ---------------------------------------------------------------------------
# Shapes


def _counts(shape) -> dict:
    return {
        "Solids": len(shape.Solids),
        "Shells": len(shape.Shells),
        "Faces": len(shape.Faces),
        "Edges": len(shape.Edges),
        "Vertices": len(shape.Vertexes),
    }


def _center_of_mass(shape) -> list:
    import FreeCAD

    for items, weight in ((shape.Solids, "Volume"), (shape.Faces, "Area"), (shape.Edges, "Length")):
        total = sum(getattr(item, weight) for item in items)
        if total:
            center = FreeCAD.Vector()
            for item in items:
                center += item.CenterOfMass * (getattr(item, weight) / total)
            return _vector(center)
    center = FreeCAD.Vector()
    for vertex in shape.Vertexes:
        center += vertex.Point * (1 / len(shape.Vertexes))
    return _vector(center)


def _inspect_geometry(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    resolved = _requested_shape(document, arguments)
    result = {
        **_header(document, resolved.target, resolved.frame),
        "has_shape": resolved.has_shape,
    }
    if not resolved.has_shape:
        return result
    shape = resolved.shape
    solids = shape.Solids
    result.update(
        {
            "ShapeType": shape.ShapeType,
            "isValid": shape.copy().isValid(),
            "isClosed": shape.isClosed(),
            "Volume": _num(sum(solid.Volume for solid in solids)),
            "Area": _num(shape.Area),
            "CenterOfMass": _center_of_mass(shape),
            "BoundBox": _bound_box(shape),
            "counts": _counts(shape),
            "state_token": _token_of(resolved),
        }
    )
    if len(solids) == 1:
        matrix = solids[0].MatrixOfInertia.A
        result["MatrixOfInertia"] = [
            [_num(matrix[row * 4 + column]) for column in range(3)] for row in range(3)
        ]
        result["PrincipalProperties"] = _json_value(solids[0].PrincipalProperties)
    return result


def _face_fingerprint(face) -> dict:
    surface = face.Surface
    umin, umax, vmin, vmax = face.ParameterRange
    entry = {
        "surface_type": type(surface).__name__,
        "area": _num(face.Area),
        "center": _vector(face.CenterOfMass),
        "normal": _vector(face.normalAt((umin + umax) / 2, (vmin + vmax) / 2)),
        "orientation": face.Orientation,
        "outer_wire_edge_count": len(face.OuterWire.Edges),
        "inner_wire_count": len(face.Wires) - 1,
    }
    if hasattr(surface, "Axis"):
        entry["axis"] = _vector(surface.Axis)
    if hasattr(surface, "Radius"):
        entry["radius"] = _num(surface.Radius)
    return entry


def _edge_fingerprint(edge) -> dict:
    entry = {
        "curve_type": None,
        "length": _num(edge.Length),
        "center": None,
        "orientation": edge.Orientation,
        "endpoints": [_vector(vertex.Point) for vertex in edge.Vertexes],
    }
    if edge.Degenerated:
        return entry
    curve = edge.Curve
    entry["curve_type"] = type(curve).__name__
    entry["center"] = _vector(edge.CenterOfMass)
    if hasattr(curve, "Axis"):
        entry["axis"] = _vector(curve.Axis)
    if hasattr(curve, "Radius"):
        entry["radius"] = _num(curve.Radius)
    return entry


def _inspect_subelements(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    resolved = _requested_shape(document, arguments)
    _require_shape(resolved)
    kind = arguments.get("kind", "face")
    prefix, describe = {
        "face": ("Face", _face_fingerprint),
        "edge": ("Edge", _edge_fingerprint),
    }[kind]
    shapes = getattr(resolved.shape, _SHAPE_LISTS[prefix])
    numbered, page = _page(arguments, list(enumerate(shapes, 1)))
    return {
        **_header(document, resolved.target, resolved.frame),
        "state_token": _token_of(resolved),
        "kind": kind,
        "items": [{"index_name": f"{prefix}{i}", **describe(item)} for i, item in numbered],
        **page,
    }


def _indexer(shapes):
    """Return a function giving the 1-based position of a subshape in ``shapes``."""
    table: dict[int, list] = {}
    for index, shape in enumerate(shapes, 1):
        table.setdefault(shape.hashCode(), []).append((index, shape))

    def index_of(shape) -> int:
        return next(i for i, other in table[shape.hashCode()] if other.isSame(shape))

    return index_of


def _classify_face(shape, face) -> tuple[str, dict | None]:
    """Return ``hole``, ``boss`` or ``unclassified``, and the data of a cylinder."""
    part = _part()
    surface = face.Surface
    if not isinstance(surface, part.Cylinder):
        return "unclassified", None
    umin, umax, vmin, vmax = face.ParameterRange
    axis = surface.Axis
    start = surface.Center + axis * vmin
    end = surface.Center + axis * vmax
    cylinder = {
        "axis": _vector(axis),
        "center": _vector((start + end) * 0.5),
        "radius": _num(surface.Radius),
        "extent": {"length": _num(vmax - vmin), "start": _vector(start), "end": _vector(end)},
    }
    # Only a full turn around a solid tells which side the material is on.
    if umax - umin < 2 * math.pi - 1e-6 or not shape.ancestorsOfType(face, part.Solid):
        return "unclassified", cylinder
    u, v = (umin + umax) / 2, (vmin + vmax) / 2
    radial = face.valueAt(u, v) - surface.Center
    radial -= axis * radial.dot(axis)
    outward = face.normalAt(u, v).dot(radial) / radial.Length
    if outward < -0.99:
        return "hole", cylinder
    if outward > 0.99:
        return "boss", cylinder
    return "unclassified", cylinder


def _inspect_topology(arguments: dict) -> dict:
    part = _part()
    document = get_document(arguments.get("document"))
    resolved = _requested_shape(document, arguments)
    _require_shape(resolved)
    shape = resolved.shape
    faces, edges = shape.Faces, shape.Edges
    face_index, edge_index = _indexer(faces), _indexer(edges)

    edge_faces = [
        sorted({face_index(face) for face in shape.ancestorsOfType(edge, part.Face)})
        for edge in edges
    ]
    shared: dict[tuple[int, int], list[str]] = {}
    for number, owners in enumerate(edge_faces, 1):
        for pair in itertools.combinations(owners, 2):
            shared.setdefault(pair, []).append(f"Edge{number}")

    face_entries = []
    features = []
    for number, face in enumerate(faces, 1):
        name = f"Face{number}"
        classification, cylinder = _classify_face(shape, face)
        neighbours = [a + b - number for a, b in shared if number in (a, b)]
        face_entries.append(
            {
                "name": name,
                "surface_type": type(face.Surface).__name__,
                "edges": [f"Edge{i}" for i in sorted({edge_index(e) for e in face.Edges})],
                "adjacent_faces": [f"Face{i}" for i in sorted(neighbours)],
                "outer_wire_edge_count": len(face.OuterWire.Edges),
                "inner_wire_count": len(face.Wires) - 1,
                "classification": classification,
            }
        )
        if cylinder:
            features.append({"face": name, "classification": classification, **cylinder})
    return {
        **_header(document, resolved.target, resolved.frame),
        "state_token": _token_of(resolved),
        "faces": face_entries,
        "edges": [
            {"name": f"Edge{number}", "faces": [f"Face{i}" for i in owners]}
            for number, owners in enumerate(edge_faces, 1)
        ],
        "adjacency": [
            {"faces": [f"Face{a}", f"Face{b}"], "shared_edges": names}
            for (a, b), names in sorted(shared.items())
        ],
        "outer_wire_count": len(faces),
        "inner_wire_count": sum(len(face.Wires) - 1 for face in faces),
        "cylindrical_features": features,
    }


def _loop_points(wire) -> list:
    """Return points along ``wire`` in the order in which they connect."""
    chain: list = []
    first_edge = 0
    for edge in wire.OrderedEdges:
        if edge.Degenerated:
            continue
        first, last = edge.ParameterRange
        count = 2 if _geometry_type(edge, "Curve") == "Line" else 33
        points = _samples(edge.valueAt, first, last, count)
        if not chain:
            chain, first_edge = points, len(points)
            continue

        def gap(end):
            return min((end - points[0]).Length, (end - points[-1]).Length)

        # Which way the first edge runs is only known once the second one is seen.
        if len(chain) == first_edge and gap(chain[0]) < gap(chain[-1]):
            chain.reverse()
        if (chain[-1] - points[-1]).Length < (chain[-1] - points[0]).Length:
            points.reverse()
        chain += points[1:]
    return chain


def _slice_geometry(arguments: dict) -> dict:
    import FreeCAD

    part = _part()
    document = get_document(arguments.get("document"))
    resolved = _requested_shape(document, arguments)
    _require_shape(resolved)
    normal = FreeCAD.Vector(*arguments.get("normal", (0, 0, 1)))
    if normal.Length < 1e-9:
        raise GuardError("INVALID_ARGUMENT", "the normal must not be zero")
    normal.normalize()
    distance = float(arguments["distance"])
    origin = normal * distance
    reference = FreeCAD.Vector(1, 0, 0) if abs(normal.x) < 0.9 else FreeCAD.Vector(0, 1, 0)
    u_axis = reference - normal * reference.dot(normal)
    u_axis.normalize()
    v_axis = normal.cross(u_axis)
    to_global = FreeCAD.Matrix(
        u_axis.x, v_axis.x, normal.x, origin.x,
        u_axis.y, v_axis.y, normal.y, origin.y,
        u_axis.z, v_axis.z, normal.z, origin.z,
        0, 0, 0, 1,
    )  # fmt: skip
    to_plane = FreeCAD.Placement(to_global).inverse().toMatrix()

    wires = resolved.shape.copy().slice(normal, distance)
    faces = [part.Face(wire) if wire.isClosed() else None for wire in wires]
    loops = []
    for index, wire in enumerate(wires):
        classification = "open"
        if faces[index] is not None:
            # Section loops do not cross, so one point tells whether a loop is
            # inside another; an odd number of surrounding loops makes it a hole.
            probe = part.Vertex(wire.Vertexes[0].Point)
            depth = sum(
                other is not None
                and number != index
                and other.distToShape(probe)[0] < _LINEAR_TOL
                for number, other in enumerate(faces)
            )
            classification = "inner" if depth % 2 else "outer"
        local = wire.copy()
        local.transformShape(to_plane)
        box = local.optimalBoundingBox(False, False)
        offsets = [point - origin for point in _loop_points(wire)]
        loops.append(
            {
                "classification": classification,
                "closed": wire.isClosed(),
                "area": None if faces[index] is None else _num(abs(faces[index].Area)),
                "perimeter": _num(wire.Length),
                "bbox_2d": {
                    "u_min": _num(box.XMin),
                    "u_max": _num(box.XMax),
                    "v_min": _num(box.YMin),
                    "v_max": _num(box.YMax),
                },
                "points_2d": [[_num(p.dot(u_axis)), _num(p.dot(v_axis))] for p in offsets],
            }
        )
    return {
        **_header(document, resolved.target, resolved.frame),
        "state_token": _token_of(resolved),
        "plane": {
            "origin": _vector(origin),
            "normal": _vector(normal),
            "distance": distance,
            "u_axis": _vector(u_axis),
            "v_axis": _vector(v_axis),
        },
        "loops": loops,
    }


def _operand(document, reference: dict) -> tuple[object, dict]:
    """Return the global shape named by one operand, and its description."""
    resolved = _requested_shape(document, {**reference, "frame": "global"})
    _require_shape(resolved)
    subelement = reference.get("subelement")
    shape = _subshape(resolved, subelement) if subelement else resolved.shape
    description = {
        "object": resolved.target.obj.Name,
        "object_path": resolved.target.path,
        "subelement": subelement,
    }
    return shape.copy(), description


def _distance(first, second) -> tuple[float, list]:
    distance, pairs, _ = first.distToShape(second)
    points = [
        {"first": _vector(a), "second": _vector(b)} for a, b in pairs[:_MAX_POINT_PAIRS]
    ]
    return distance, points


def _measure_distance(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    first, first_info = _operand(document, arguments["first"])
    second, second_info = _operand(document, arguments["second"])
    distance, points = _distance(first, second)
    return {
        **_header(document),
        "first": first_info,
        "second": second_info,
        "distance": _num(distance),
        "nearest_points": points,
    }


def _check_interference(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    operands = [_operand(document, arguments[key]) for key in ("first", "second")]
    for shape, description in operands:
        if not shape.Solids:
            raise GuardError("NOT_A_SOLID", f"{description['object_path']} holds no solid")
    (first, first_info), (second, second_info) = operands
    linear_tol = arguments.get("linear_tol", _LINEAR_TOL)
    volume_tol = arguments.get("volume_tol", _VOLUME_TOL)
    distance, points = _distance(first, second)
    common = first.copy().common(second.copy())
    solids = common.Solids
    volume = sum(solid.Volume for solid in solids)
    if volume > volume_tol:
        status = "overlapping"
    elif distance <= linear_tol:
        status = "touching"
    else:
        status = "separated"
    return {
        **_header(document),
        "first": first_info,
        "second": second_info,
        "status": status,
        "distance": _num(distance),
        "nearest_points": points,
        "overlap_volume": _num(volume),
        "intersection_bbox": _bound_box(common) if status == "overlapping" else None,
        "linear_tol": linear_tol,
        "volume_tol": volume_tol,
    }


def _check_geometry(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    resolved = _requested_shape(document, arguments)
    _require_shape(resolved)
    shape = resolved.shape.copy()
    diagnostics = []
    try:
        shape.check(True)  # returns None, and raises for an invalid shape
    except ValueError as error:
        diagnostics = [line.strip() for line in str(error).splitlines() if line.strip()]
        diagnostics = diagnostics or ["the shape check failed"]
    return {
        **_header(document, resolved.target, resolved.frame),
        "state_token": _token_of(resolved),
        "valid": not diagnostics,
        "diagnostics": diagnostics,
    }


# ---------------------------------------------------------------------------
# Selection


def _selection(gui, document) -> list[dict]:
    items = []
    for entry in gui.Selection.getSelectionEx(document.Name, 0):
        for sub in entry.SubElementNames or ("",):
            subname, dot, element = sub.rpartition(".")
            path = f"{entry.ObjectName}.{subname}{dot}" if dot else entry.ObjectName
            items.append({"object_path": path, "subelement": element or None})
    return items


def _get_selection(arguments: dict) -> dict:
    gui = _gui()
    document = get_document(arguments.get("document"))
    return {**_header(document), "selection": _selection(gui, document)}


def _set_selection(arguments: dict) -> dict:
    gui = _gui()
    document = get_document(arguments.get("document"))
    # Everything is checked before the selection changes.
    picks = []
    for item in arguments["items"]:
        target = resolve_target(document, item.get("object"), item.get("object_path"))
        subelement = item.get("subelement")
        token = item.get("state_token")
        if subelement or token:
            validate_subelement_reference(document, target.path, subelement, token)
        picks.append((target.root.Name, target.subname + (subelement or "")))
    if arguments.get("replace", True):
        gui.Selection.clearSelection(document.Name)
    for name, sub in picks:
        gui.Selection.addSelection(document.Name, name, sub)
    return {**_header(document), "selection": _selection(gui, document)}


def _clear_selection(arguments: dict) -> dict:
    gui = _gui()
    document = get_document(arguments.get("document"))
    gui.Selection.clearSelection(document.Name)
    return {**_header(document), "selection": _selection(gui, document)}


# ---------------------------------------------------------------------------
# Resources


def _resource(read):
    """Turn a ``GuardError`` of a resource into a JSON-RPC error."""

    def run(*args):
        try:
            return read(*args)
        except GuardError as error:
            raise protocol.McpError(
                protocol.RESOURCE_NOT_FOUND,
                error.message,
                {"error": error.code, "details": error.details},
            ) from error

    return run


def _read_documents(uri: str, context) -> dict:
    import FreeCAD

    return {
        "documents": [
            {
                "name": document.Name,
                "label": document.Label,
                "file_name": document.FileName or None,
                "object_count": len(document.Objects),
            }
            for document in FreeCAD.listDocuments().values()
        ]
    }


def _read_environment(uri: str, context) -> dict:
    import FreeCAD

    modules = {}
    for name in ("Part", "PartDesign", "Sketcher", "FreeCADGui"):
        try:
            modules[name] = importlib.util.find_spec(name) is not None
        except (ImportError, ValueError):
            modules[name] = False
    return {
        "version": [str(item) for item in FreeCAD.Version()],
        "gui": bool(FreeCAD.GuiUp),
        "modules": modules,
        "units": _UNITS,
    }


def _read_tree(uri: str, variables: dict, context) -> dict:
    return _get_document_tree({"document": variables["doc"], "limit": _MAX_LIMIT})


def _read_object(uri: str, variables: dict, context) -> dict:
    return _get_object_info({"document": variables["doc"], "object": variables["obj"]})


# ---------------------------------------------------------------------------
# Registration


def _string(description: str) -> dict:
    return {"type": "string", "minLength": 1, "description": description}


def _schema(properties: dict, required: tuple[str, ...] = ()) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


_DOCUMENT = _string("Internal name of the document. Defaults to the active document.")
_REFERENCE = {
    "object": _string("Internal name of the object. Pass this or object_path."),
    "object_path": _string("Dot separated path of one instance, such as Fixture.Box."),
}
_FRAME = {
    "type": "string",
    "enum": ["global", "local"],
    "default": "global",
    "description": "global applies all container and link placements; local only the object's own.",
}
_TOKEN = _string("state_token of an earlier inspection. A changed shape is refused.")
_SUB = _string("FaceN, EdgeN or VertexN of the current shape.")
_TARGET = {"document": _DOCUMENT, **_REFERENCE, "frame": _FRAME}
_SHAPE = {**_TARGET, "state_token": _TOKEN}
_PAGE = {
    "offset": {"type": "integer", "minimum": 0, "default": 0},
    "limit": {"type": "integer", "minimum": 1, "maximum": _MAX_LIMIT, "default": _DEFAULT_LIMIT},
}
_OPERAND = _schema({**_REFERENCE, "subelement": _SUB, "state_token": _TOKEN})
_TOLERANCE = {"type": "number", "minimum": 0}

# (name, handler, mutates, description, input schema)
_TOOLS = (
    (
        "get_document_tree",
        _get_document_tree,
        False,
        "List the objects of a document as a tree, one page at a time.",
        _schema(
            {
                "document": _DOCUMENT,
                **_PAGE,
                "include_origin": {"type": "boolean", "default": False},
            }
        ),
    ),
    (
        "get_object_info",
        _get_object_info,
        False,
        "Properties, placements, expressions, dependencies and state of one object.",
        _schema(_TARGET),
    ),
    (
        "inspect_geometry",
        _inspect_geometry,
        False,
        "Measures of a shape: validity, volume, area, center of mass, bounding box, counts, "
        "inertia and its state_token.",
        _schema(_SHAPE),
    ),
    (
        "inspect_subelements",
        _inspect_subelements,
        False,
        "Describe the faces or edges of a shape, one page at a time. Their numbers are only "
        "valid for the returned state_token.",
        _schema({**_SHAPE, "kind": {"type": "string", "enum": ["face", "edge"]}, **_PAGE}),
    ),
    (
        "inspect_topology",
        _inspect_topology,
        False,
        "Which faces and edges touch, and which cylindrical faces are holes or bosses.",
        _schema(_SHAPE),
    ),
    (
        "slice_geometry",
        _slice_geometry,
        False,
        "Exact cross section with the plane normal . point = distance, as loops in plane "
        "coordinates: point = origin + u * u_axis + v * v_axis.",
        _schema(
            {
                **_SHAPE,
                "normal": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 3,
                    "maxItems": 3,
                    "default": [0, 0, 1],
                },
                "distance": {"type": "number"},
            },
            ("distance",),
        ),
    ),
    (
        "measure_distance",
        _measure_distance,
        False,
        "Smallest distance between two shapes or subelements, with the nearest points, in the "
        "global frame.",
        _schema(
            {"document": _DOCUMENT, "first": _OPERAND, "second": _OPERAND}, ("first", "second")
        ),
    ),
    (
        "check_interference",
        _check_interference,
        False,
        "Tell whether two solids are separated, touching or overlapping, in the global frame.",
        _schema(
            {
                "document": _DOCUMENT,
                "first": _OPERAND,
                "second": _OPERAND,
                "linear_tol": _TOLERANCE,
                "volume_tol": _TOLERANCE,
            },
            ("first", "second"),
        ),
    ),
    (
        "check_geometry",
        _check_geometry,
        False,
        "Run the OpenCASCADE shape and boolean checks and report what is invalid.",
        _schema(_SHAPE),
    ),
    (
        "get_selection",
        _get_selection,
        False,
        "What is selected. Needs the graphical interface.",
        _schema({"document": _DOCUMENT}),
    ),
    (
        "set_selection",
        _set_selection,
        True,
        "Select objects or subelements. A subelement needs the state_token of its shape. Needs "
        "the graphical interface.",
        _schema(
            {
                "document": _DOCUMENT,
                "items": {"type": "array", "items": _OPERAND, "minItems": 1, "maxItems": 100},
                "replace": {"type": "boolean", "default": True},
            },
            ("items",),
        ),
    ),
    (
        "clear_selection",
        _clear_selection,
        True,
        "Select nothing in a document. Needs the graphical interface.",
        _schema({"document": _DOCUMENT}),
    ),
)


def register(tools, resources, prompts) -> None:
    """Register the tools and resources of this module."""
    for name, handler, mutates, description, input_schema in _TOOLS:
        tools.register(
            protocol.ToolSpec(
                name,
                description,
                input_schema,
                guards.tool_handler(handler),
                mutates=mutates,
                annotations={"readOnlyHint": not mutates},
            )
        )
    resources.register(
        protocol.ResourceSpec("freecad://documents", "documents", _resource(_read_documents))
    )
    resources.register(
        protocol.ResourceSpec("freecad://environment", "environment", _resource(_read_environment))
    )
    resources.register_template(
        protocol.ResourceTemplateSpec(
            "freecad://document/{doc}/tree", "document-tree", _resource(_read_tree)
        )
    )
    resources.register_template(
        protocol.ResourceTemplateSpec(
            "freecad://document/{doc}/object/{obj}", "object", _resource(_read_object)
        )
    )
