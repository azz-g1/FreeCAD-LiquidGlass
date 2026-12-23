# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools for meshes: check, repair, change, combine and turn into solids.

The boolean operations of the mesh kernel often leave holes, and are wrong without an error
when two faces lie in one plane or one body is inside the other. ``_combined`` calculates
with Part solids instead, and only gives very large meshes to the kernel. It checks both.
"""

import FreeCAD
import Mesh
import MeshPart
import numpy
import Part

from mcpserver import guards, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_io import _mesh_of
from mcpserver.tools_part import (
    _ALLOW_CLEAR_REDO,
    _DOCUMENT,
    _LABEL,
    _LENGTH,
    _NAME,
    _UNITS,
    _choice,
    _direction,
    _flag,
    _mutate,
    _names,
    _recompute,
    _require_unbound,
    _schema,
    _shape_info,
    _string,
    _token,
    _triple,
    _vector,
)

_MAX_FACETS = 1_000_000
_MAX_SOLID_FACETS = 20_000  # 2 s; merging the faces of so many takes much longer
_MAX_MERGED_FACETS = 8_000
_MAX_EXACT_FACETS = 50_000  # 6 s, of both operands together
_MAX_PARTS = 100
_MAX_REPORTED_PARTS = 20


# ---------------------------------------------------------------------------
# Meshes


def _meshed(document, name: str):
    obj = get_object(document, name)
    if not obj.isDerivedFrom("Mesh::Feature"):
        raise GuardError("NOT_A_MESH", f"{obj.Name} is not a mesh; use mesh_from_object first")
    if not obj.Mesh.CountFacets:
        raise GuardError("EMPTY_MESH", f"{obj.Name} has no facets")
    if obj.Mesh.CountFacets > _MAX_FACETS:
        raise GuardError("TOO_LARGE", f"{obj.Name} has more than {_MAX_FACETS} facets")
    return obj


def _editable(document, name: str):
    obj = _meshed(document, name)
    if obj.TypeId != "Mesh::Feature":
        raise GuardError(
            "PARAMETRIC_MESH", f"{obj.Name} is calculated; copy it with mesh_from_object first"
        )
    _require_unbound(obj, "Placement")
    return obj


def _baked(mesh):
    """Return a copy whose points are where the placement of ``mesh`` puts them."""
    return Mesh.Mesh(mesh.Topology)


def _store(obj, mesh) -> None:
    """Give ``obj`` a baked mesh without changing its placement."""
    placement = obj.Placement
    mesh = mesh.copy()
    mesh.transform(placement.inverse().toMatrix())
    mesh.Placement = placement
    obj.Mesh = mesh


def _container_placement(obj):
    """Return the placement of what holds ``obj``; the identity at the top level."""
    container = obj.getParentGeoFeatureGroup()
    return container.getGlobalPlacement() if container else FreeCAD.Placement()


def _corners(mesh):
    points, facets = mesh.Topology
    points = numpy.array([(point.x, point.y, point.z) for point in points])
    return points[numpy.array(facets)]


def _signed_volume(mesh) -> float:
    """Return the volume, which is negative if the facets look inwards."""
    a, b, c = _corners(mesh).transpose(1, 0, 2)
    return float(numpy.einsum("ij,ij->i", a, numpy.cross(b, c)).sum() / 6)


def _self_intersection(mesh) -> float:
    """Return the length in mm along which facets cross, 0 if it is only rounding.

    Points have single precision, so needles as from a cut cross their neighbours a little.
    """
    if not mesh.hasSelfIntersections():
        return 0.0
    length = sum((end - start).Length for _, _, start, end in mesh.getSelfIntersections())
    return length if length > 2e-3 * mesh.BoundBox.DiagonalLength else 0.0


def _defects(mesh) -> dict:
    """Return what keeps ``mesh`` from being one good closed surface; empty if nothing does."""
    found = {}
    if mesh.hasNonManifolds():
        found["non_manifold"] = True
    elif not mesh.isSolid():
        # Each inner edge has two facets, each open one has one.
        found["open_edges"] = 2 * mesh.CountEdges - 3 * mesh.CountFacets
    wrong = mesh.countNonUniformOrientedFacets()
    if wrong:
        found["facets_turned_wrong"] = wrong
    elif mesh.isSolid() and _signed_volume(mesh) < 0:
        found["inside_out"] = True
    crossing = _self_intersection(mesh)
    if crossing:
        found["self_intersections_mm"] = crossing
    for name, check in (
        ("invalid_points", mesh.hasInvalidPoints),
        ("corrupted_facets", mesh.hasCorruptedFacets),
        ("invalid_neighbourhood", mesh.hasInvalidNeighbourhood),
        # In a closed mesh this is only a very small facet.
        ("points_on_edges", lambda: not mesh.isSolid() and mesh.hasPointsOnEdge()),
    ):
        if check():
            found[name] = True
    return found


def _facts(mesh) -> dict:
    box = mesh.BoundBox
    return {
        "facet_count": mesh.CountFacets,
        "is_closed": mesh.isSolid(),
        "part_count": mesh.countComponents(),
        "volume": mesh.Volume if mesh.isSolid() else None,
        "area": mesh.Area,
        "bound_box": {
            "min": [box.XMin, box.YMin, box.ZMin],
            "max": [box.XMax, box.YMax, box.ZMax],
            "size": [box.XLength, box.YLength, box.ZLength],
        },
    }


def _require_closed(obj, mesh) -> None:
    if not mesh.isSolid() or mesh.countNonUniformOrientedFacets() or _signed_volume(mesh) <= 0:
        raise GuardError("NOT_CLOSED", f"{obj.Name} is not a closed body; use mesh_repair first")


def _new_mesh(document, arguments: dict, mesh, name: str):
    feature = document.addObject("Mesh::Feature", arguments.get("name", name))
    feature.Mesh = mesh
    if "label" in arguments:
        feature.Label = arguments["label"]
    return feature


def _answer(document, obj, summary: dict, **facts) -> dict:
    return {
        "document": document.Name,
        "object": obj.Name,
        "label": obj.Label,
        **facts,
        **_facts(obj.Mesh),
        "units": _UNITS,
        **summary,
    }


# ---------------------------------------------------------------------------
# Inspect, create and repair


def _mesh_inspect(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    obj = _meshed(document, arguments["object"])
    mesh = _baked(obj.Mesh)
    result = {"document": document.Name, "object": obj.Name, **_facts(mesh)}
    result["defects"] = _defects(mesh)
    if 1 < result["part_count"] <= _MAX_PARTS:
        parts = sorted(mesh.getSeparateComponents(), key=lambda part: -part.CountFacets)
        result["parts"] = [
            {
                "facet_count": part.CountFacets,
                "is_closed": part.isSolid(),
                "size": [part.BoundBox.XLength, part.BoundBox.YLength, part.BoundBox.ZLength],
            }
            for part in parts[:_MAX_REPORTED_PARTS]
        ]
    return {**result, "units": _UNITS}


def _mesh_from_object(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    source = get_object(document, arguments["object"])
    linear = float(arguments.get("linear_deflection", 0.1))
    angular = float(arguments.get("angular_deflection", 28.5))
    mesh = _baked(_mesh_of(document, source, linear, angular))

    def change():
        feature = _new_mesh(document, arguments, mesh, "Mesh")
        source.Visibility = False
        return feature

    feature, summary = _mutate(arguments, document, "mesh_from_object", change)
    return _answer(
        document, feature, summary, source=source.Name, defects=_defects(feature.Mesh)
    )


def _mesh_repair(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    obj = _editable(document, arguments["object"])
    mesh = _baked(obj.Mesh)
    before = {"facet_count": mesh.CountFacets, "defects": _defects(mesh)}
    was_closed = mesh.isSolid()

    mesh.removeInvalidPoints()
    mesh.removeDuplicatedPoints()
    mesh.removeDuplicatedFacets()
    mesh.fixDegenerations(0.0)
    if mesh.hasNonManifolds():
        mesh.removeNonManifolds()
        mesh.removeNonManifoldPoints()
    mesh.fixIndices()
    if "remove_parts_below" in arguments:
        mesh.removeComponents(arguments["remove_parts_below"] - 1)
    if not mesh.CountFacets:
        raise GuardError("REPAIR_FAILED", "nothing would be left of the mesh")
    largest_hole = arguments.get("max_hole_edges", 100)
    if largest_hole and not mesh.isSolid():
        mesh.harmonizeNormals()
        mesh.fillupHoles(largest_hole)
    mesh.harmonizeNormals()
    # Bodies that overlap are not cut into each other here: that tears them open.
    if _self_intersection(mesh) and mesh.countComponents() == 1:
        fixed = mesh.copy()
        fixed.fixSelfIntersections()
        if largest_hole:
            fixed.fillupHoles(largest_hole)
        if not _self_intersection(fixed) and fixed.isSolid() >= mesh.isSolid():
            mesh = fixed
    if mesh.isSolid() and _signed_volume(mesh) < 0:
        mesh.flipNormals()
    if was_closed and not mesh.isSolid():
        raise GuardError("REPAIR_FAILED", "the mesh is closed now and would not be afterwards")

    def change():
        _store(obj, mesh)
        return obj

    _changed, summary = _mutate(arguments, document, "mesh_repair", change)
    defects = _defects(_baked(obj.Mesh))
    result = _answer(document, obj, summary, before=before, defects=defects)
    if "self_intersections_mm" in defects and result["part_count"] > 1:
        result["hint"] = "parts overlap: separate them with mesh_modify, join with mesh_boolean"
    elif "open_edges" in defects:
        result["hint"] = "larger holes are left; a higher max_hole_edges closes them"
    return result


# ---------------------------------------------------------------------------
# Change

# operation: (needed, optional) arguments
_CHANGES = {
    "decimate": (("target_facets",), ()),
    "smooth": ((), ("iterations",)),
    "scale": (("factor",), ()),
    "cut": (("plane_point", "plane_normal"), ()),
    "separate": ((), ()),
}


def _behind(mesh, point, normal):
    """Return what a closed mesh has behind the plane, closed again."""
    points, facets = mesh.Topology
    height = [(item - point).dot(normal) for item in points]
    # A point this near is taken to be in the plane, or there would be needles.
    near = 1e-5 * mesh.BoundBox.DiagonalLength
    side = [0 if abs(value) < near else (1 if value > 0 else -1) for value in height]
    points = [item - normal * height[i] if not side[i] else item for i, item in enumerate(points)]
    kept, crossings = [], {}

    def crossing(i, k):
        key = (min(i, k), max(i, k))
        if key not in crossings:
            i, k = key
            part = height[i] / (height[i] - height[k])
            crossings[key] = len(points)
            side.append(0)
            points.append(points[i] + (points[k] - points[i]) * part)
        return crossings[key]

    for facet in facets:
        sides = [side[i] for i in facet]
        if max(sides) <= 0:
            a, b, c = (points[i] for i in facet)
            # A facet in the plane is the end of what is behind it, or belongs to the front.
            if min(sides) < 0 or (b - a).cross(c - a).dot(normal) > 0:
                kept.append(facet)
            continue
        if min(sides) >= 0:
            continue
        polygon = []
        for i, k in zip(facet, facet[1:] + facet[:1]):
            if side[i] <= 0:
                polygon.append(i)
            if side[i] * side[k] < 0:
                polygon.append(crossing(i, k))
        kept += [(polygon[0], polygon[n], polygon[n + 1]) for n in range(1, len(polygon) - 1)]
    if not kept:
        raise GuardError("EMPTY_RESULT", "nothing is left after this operation")
    if max(side) <= 0:
        raise GuardError("NOTHING_CUT", "all of the mesh is behind the plane")
    kept += _cap(points, kept, normal)
    # Without the points in front, which would still count for the bounding box.
    numbers = {i: n for n, i in enumerate(dict.fromkeys(i for facet in kept for i in facet))}
    return Mesh.Mesh(
        ([points[i] for i in numbers], [tuple(numbers[i] for i in facet) for facet in kept])
    )


def _cap(points: list, facets: list, normal) -> list:
    """Return the facets that close the open edges of ``facets``, which are in one plane."""
    edges = {(i, k) for facet in facets for i, k in zip(facet, facet[1:] + facet[:1])}
    following = {}
    for i, k in edges:
        if (k, i) not in edges:
            following.setdefault(k, []).append(i)  # the cap runs the other way
    if not following:
        return []
    wires, places = [], {}
    while following:
        start = i = next(iter(following))
        line = [start]
        while len(line) == 1 or i != start:
            targets = following.get(i)
            if not targets:
                raise GuardError("CUT_FAILED", "the cut has no closed outline; move the plane")
            k = targets.pop()
            if not targets:
                del following[i]
            line.append(k)
            i = k
        places.update((tuple(points[i]), i) for i in line)
        wires.append(Part.makePolygon([points[i] for i in line]))
    face = Part.makeFace(wires, "Part::FaceMakerBullseye")
    cap = []
    for part in face.Faces:
        corners, triangles = part.tessellate(1e3)
        numbers = []
        for corner in corners:
            place = min(places, key=lambda item: corner.distanceToPoint(FreeCAD.Vector(item)))
            numbers.append(places[place])
        for a, b, c in triangles:
            turned = (corners[b] - corners[a]).cross(corners[c] - corners[a]).dot(normal) < 0
            triangle = (a, c, b) if turned else (a, b, c)
            cap.append(tuple(numbers[n] for n in triangle))
    return cap


def _changed_mesh(arguments: dict, obj, operation: str):
    mesh = _baked(obj.Mesh)
    closed = mesh.isSolid()
    if operation == "decimate":
        target = arguments["target_facets"]
        if target >= mesh.CountFacets:
            raise GuardError("INVALID_ARGUMENT", f"{obj.Name} has {mesh.CountFacets} facets")
        mesh.decimate(target)
        if closed and not mesh.isSolid():
            raise GuardError("DECIMATE_FAILED", "the mesh would not stay closed; keep more facets")
    elif operation == "smooth":
        # Taubin: the Laplace method shrinks the body with every step.
        mesh.smooth(
            Method="Taubin", Iteration=arguments.get("iterations", 5), Lambda=0.5, Micro=0.53
        )
    elif operation == "scale":
        # About the origin of the document, as for a file with another unit.
        frame = _container_placement(obj).toMatrix()
        scale = FreeCAD.Matrix()
        scale.scale(*[float(arguments["factor"])] * 3)
        mesh.transform(frame.inverse() * scale * frame)
    else:
        _require_closed(obj, mesh)
        frame = _container_placement(obj).inverse()
        point = frame.multVec(_vector(arguments["plane_point"]))
        normal = frame.Rotation.multVec(_direction(arguments["plane_normal"], "plane_normal"))
        mesh = _behind(mesh, point, normal)
        if not mesh.isSolid() or mesh.countNonUniformOrientedFacets():
            raise GuardError("CUT_FAILED", "the cut does not close; move the plane a little")
    return mesh


def _mesh_modify(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    operation = arguments["operation"]
    needed, optional = _CHANGES[operation]
    for name in needed:
        if name not in arguments:
            raise GuardError("INVALID_ARGUMENT", f"{operation} needs {name}")
    for names in _CHANGES.values():
        for name in names[0] + names[1]:
            if name in arguments and name not in needed + optional:
                raise GuardError("INVALID_ARGUMENT", f"{operation} does not take {name}")
    if operation == "separate":
        return _separate(arguments, document)

    obj = _editable(document, arguments["object"])
    before = {"facet_count": obj.Mesh.CountFacets, "volume": _facts(obj.Mesh)["volume"]}
    mesh = _changed_mesh(arguments, obj, operation)

    def change():
        _store(obj, mesh)
        return obj

    _changed, summary = _mutate(arguments, document, "mesh_modify", change)
    return _answer(
        document,
        obj,
        summary,
        operation=operation,
        before=before,
        defects=_defects(_baked(obj.Mesh)),
    )


def _separate(arguments: dict, document) -> dict:
    obj = _meshed(document, arguments["object"])
    count = obj.Mesh.countComponents()
    if not 2 <= count <= _MAX_PARTS:
        raise GuardError("INVALID_ARGUMENT", f"{obj.Name} has {count} parts; 2 to {_MAX_PARTS} fit")
    parts = sorted(_baked(obj.Mesh).getSeparateComponents(), key=lambda part: -part.CountFacets)
    container = obj.getParentGeoFeatureGroup()

    def change():
        created = []
        for part in parts:
            feature = _new_mesh(document, {}, part, obj.Name)
            if container is not None:
                container.addObject(feature)
            created.append(feature)
        obj.Visibility = False
        return created

    created, summary = _mutate(arguments, document, "mesh_modify", change)
    return {
        "document": document.Name,
        "operation": "separate",
        "source": obj.Name,
        "objects": [{"object": item.Name, **_facts(item.Mesh)} for item in created],
        "units": _UNITS,
        **summary,
    }


# ---------------------------------------------------------------------------
# Boolean operations and solids

_BOOLEANS = ("union", "difference", "intersect")


def _is_good(result, volume: float, size: float) -> bool:
    return (
        result.isSolid()
        and not result.countNonUniformOrientedFacets()
        and abs(_signed_volume(result) - volume) < 1e-4 * size
    )


def _combined(operation: str, first, second):
    """Return the closed mesh of the operation."""
    volumes = _signed_volume(first), _signed_volume(second)
    size = max(volumes)
    count = first.CountFacets + second.CountFacets
    if count <= _MAX_EXACT_FACETS:
        solid, other = _solid_of(first), _solid_of(second)
        call = {"union": solid.fuse, "difference": solid.cut, "intersect": solid.common}
        shape = call[operation](other)
        if not shape.Solids:
            raise GuardError("EMPTY_RESULT", "nothing is left after this operation")
        if count <= _MAX_MERGED_FACETS:
            shape = shape.removeSplitter()
        # The faces are flat, so the deflections add no points.
        result = MeshPart.meshFromShape(Shape=shape, LinearDeflection=0.01, AngularDeflection=0.2)
        if _is_good(result, sum(item.Volume for item in shape.Solids), size):
            return result
        reason = "these meshes cannot be combined into a closed body; repair or decimate them"
    else:
        # The volumes of all three operations belong together, so they prove each other.
        common = first.intersect(second)
        shared = _signed_volume(common) if common.CountFacets else 0.0
        if shared > 0 and _is_good(common, shared, size):
            expected = {"union": sum(volumes) - shared, "difference": volumes[0] - shared}
            if operation == "intersect":
                other = first.unite(second)
                if _is_good(other, expected["union"], size):
                    return common
            else:
                call = {"union": first.unite, "difference": first.difference}
                result = call[operation](second)
                if _is_good(result, expected[operation], size):
                    return result
        reason = (
            f"the meshes are too detailed to combine: {count} facets. mesh_modify decimate to "
            f"{_MAX_EXACT_FACETS} together makes it possible"
        )
    raise GuardError("BOOLEAN_FAILED", reason)


def _solid_of(mesh):
    """Return a baked closed mesh as a Part shape with its cavities."""
    outer, inner = [], []
    for part in mesh.getSeparateComponents():
        shape = Part.Shape()
        shape.makeShapeFromMesh(part.Topology, 0.01)
        solid = Part.Solid(shape)
        if solid.Volume < 0:
            solid.reverse()
        (outer if _signed_volume(part) > 0 else inner).append(solid)
    if not outer:
        raise GuardError("NOT_CLOSED", "the mesh is inside out; use mesh_repair first")
    shape = outer[0] if len(outer) == 1 else Part.makeCompound(outer)
    return shape.cut(inner) if inner else shape


def _mesh_boolean(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    operation = arguments["operation"]
    names = arguments["objects"]
    objects = [_meshed(document, name) for name in names]
    meshes = [_baked(_mesh_of(document, obj, 0.1, 28.5)) for obj in objects]
    for obj, mesh in zip(objects, meshes):
        _require_closed(obj, mesh)
    result = meshes[0]
    for mesh in meshes[1:]:
        before = _signed_volume(result)
        result = _combined(operation, result, mesh)
        if operation == "difference" and before - _signed_volume(result) < 1e-5 * before:
            raise GuardError("NOTHING_CUT", "a mesh to take away does not reach into the first")

    def change():
        feature = _new_mesh(document, arguments, result, operation.capitalize())
        for obj in objects:
            obj.Visibility = False
        return feature

    feature, summary = _mutate(arguments, document, "mesh_boolean", change)
    return _answer(
        document,
        feature,
        summary,
        operation=operation,
        defects=_defects(_baked(feature.Mesh)),
    )


def _new_shape(arguments: dict, document, tool: str, shape, name: str, source) -> tuple:
    def change():
        invalid_before = guards.invalid_objects(document)
        feature = document.addObject("Part::Feature", arguments.get("name", name))
        feature.Shape = shape
        if "label" in arguments:
            feature.Label = arguments["label"]
        source.Visibility = False
        _recompute(document, invalid_before, {feature.Name})
        return feature, _token(document, feature)

    (feature, token), summary = _mutate(arguments, document, tool, change)
    return feature, {
        "document": document.Name,
        "object": feature.Name,
        "label": feature.Label,
        "source": source.Name,
        **_shape_info(feature),
        "state_token": token,
        "units": _UNITS,
        **summary,
    }


def _mesh_to_solid(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    obj = _meshed(document, arguments["object"])
    mesh = _baked(_mesh_of(document, obj, 0.1, 28.5))
    _require_closed(obj, mesh)
    count = mesh.CountFacets
    if count > _MAX_SOLID_FACETS:
        raise GuardError(
            "TOO_LARGE",
            f"{count} facets; a solid takes {_MAX_SOLID_FACETS}. Use mesh_modify decimate on a "
            "copy, or build the part new from mesh_section",
        )
    shape = _solid_of(mesh)
    merged = count <= _MAX_MERGED_FACETS
    if merged:
        shape = shape.removeSplitter()
    volume = sum(solid.Volume for solid in shape.Solids)
    if not shape.isValid() or abs(volume - mesh.Volume) > 1e-3 * mesh.Volume:
        raise GuardError("CONVERSION_FAILED", "the mesh gives no valid solid; use mesh_repair")
    _feature, result = _new_shape(arguments, document, "mesh_to_solid", shape, "Solid", obj)
    return {**result, "faces_merged": merged}


def _without_flat_corners(points: list, tolerance: float) -> list:
    """Leave out the points that lie on the line between their neighbours."""
    result = [points[0]]
    skipped = []
    for point, following in zip(points[1:], points[2:]):
        skipped.append(point)
        line = following - result[-1]
        if line.Length < 1e-9 or any(
            (item - result[-1]).cross(line).Length / line.Length > tolerance for item in skipped
        ):
            result.append(point)
            skipped = []
    return [*result, points[-1]]


def _mesh_section(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    obj = _meshed(document, arguments["object"])
    mesh = _baked(_mesh_of(document, obj, 0.1, 28.5))
    point = _vector(arguments["plane_point"])
    normal = _direction(arguments["plane_normal"], "plane_normal")
    wires = []
    for line in mesh.crossSections([(point, normal)], 0.01)[0]:
        # The kernel works with single precision: put the points exactly into the plane.
        line = [item - normal * (item - point).dot(normal) for item in line]
        if len(line) > 1:
            wires.append(Part.makePolygon(_without_flat_corners(line, 1e-3)))
    if not wires:
        raise GuardError("NOTHING_CUT", f"the plane does not cut {obj.Name}")
    shape = Part.makeCompound(wires)

    def summary_of(wire):
        box = wire.BoundBox
        return {
            "closed": wire.isClosed(),
            "length": wire.Length,
            "corner_count": len(wire.Vertexes),
            "size": [box.XLength, box.YLength, box.ZLength],
            "center": list(box.Center),
        }

    visible = obj.Visibility
    _feature, result = _new_shape(arguments, document, "mesh_section", shape, "Section", obj)
    obj.Visibility = visible
    wires.sort(key=lambda wire: -wire.Length)
    return {
        **result,
        "wire_count": len(wires),
        "wires": [summary_of(wire) for wire in wires[:_MAX_REPORTED_PARTS]],
    }


# ---------------------------------------------------------------------------
# Registration

_COMMON = {"document": _DOCUMENT, "allow_clear_redo": _ALLOW_CLEAR_REDO}
_NEW = {"name": _NAME, "label": _LABEL, **_COMMON}
_MESH = _string("Internal name of the mesh.")
_PLANE = {
    "plane_point": _triple("A point of the plane in mm."),
    "plane_normal": _triple("Direction across the plane."),
}


def _count(least: int, most: int, description: str) -> dict:
    return {"type": "integer", "minimum": least, "maximum": most, "description": description}


# (name, handler, changes the model, description, input schema)
_TOOLS = (
    (
        "mesh_inspect",
        _mesh_inspect,
        False,
        "Check a mesh: size, volume, separate parts, and defects such as open edges, wrong "
        "normals and self intersections. Without defects and closed it can be printed.",
        _schema({"document": _DOCUMENT, "object": _MESH}, ("object",)),
    ),
    (
        "mesh_from_object",
        _mesh_from_object,
        True,
        "Make a mesh from a solid or another mesh. The original is hidden. export_model needs "
        "no mesh.",
        _schema(
            {
                "object": _string("Internal name of the object."),
                "linear_deflection": {
                    **_LENGTH,
                    "description": "Largest distance from the true surface in mm; 0.1.",
                },
                "angular_deflection": {
                    "type": "number",
                    "minimum": 1,
                    "maximum": 90,
                    "description": "Largest angle between facets in deg; 28.5.",
                },
                **_NEW,
            },
            ("object",),
        ),
    ),
    (
        "mesh_repair",
        _mesh_repair,
        True,
        "Repair a mesh in place: duplicates, degenerate and non-manifold facets, holes, normals "
        "and self intersections. Reports the defects before and after.",
        _schema(
            {
                "object": _MESH,
                "max_hole_edges": _count(0, 10000, "Close holes up to this many edges; 100."),
                "remove_parts_below": _count(2, 10**6, "Remove loose parts with fewer facets."),
                **_COMMON,
            },
            ("object",),
        ),
    ),
    (
        "mesh_modify",
        _mesh_modify,
        True,
        "Change a mesh in place: decimate to fewer facets, smooth, scale about the origin (25.4 "
        "for inches), or cut away what is in front of a plane, closed again. separate makes one "
        "object of each loose part.",
        _schema(
            {
                "operation": _choice(_CHANGES, "What to do."),
                "object": _MESH,
                "target_facets": _count(4, _MAX_FACETS, "decimate: wanted number of facets."),
                "iterations": _count(1, 100, "smooth: number of steps; 5."),
                "factor": {"type": "number", "exclusiveMinimum": 0, "maximum": 10000},
                **_PLANE,
                **_COMMON,
            },
            ("operation", "object"),
        ),
    ),
    (
        "mesh_boolean",
        _mesh_boolean,
        True,
        "Combine closed meshes: union, difference (the first without the others) or intersect. "
        "The result is checked. The operands are hidden.",
        _schema(
            {
                "operation": _choice(_BOOLEANS, "Boolean operation."),
                "objects": {**_names("Internal names of the meshes."), "minItems": 2},
                **_NEW,
            },
            ("operation", "objects"),
        ),
    ),
    (
        "mesh_section",
        _mesh_section,
        True,
        "Cut a mesh with a plane and make lines of the outline, to measure it or to build the "
        "part new: draft_to_sketch makes a sketch of them.",
        _schema({"object": _MESH, **_PLANE, **_NEW}, ("object", "plane_point", "plane_normal")),
    ),
    (
        "mesh_to_solid",
        _mesh_to_solid,
        True,
        "Make a Part solid from a closed mesh, for part_boolean and STEP files. Flat faces are "
        "merged; round ones stay facets.",
        _schema({"object": _MESH, **_NEW}, ("object",)),
    ),
)


def register(tools, resources, prompts) -> None:
    """Register the tools of this module."""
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
