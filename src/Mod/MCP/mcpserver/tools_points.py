# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools for point clouds: read a scan, check and clean it, and put it in its place.

A cloud keeps its points in single precision and its placement in double precision. Points far
from the origin, as in a survey, are therefore kept near it and the placement holds the rest.

Colors, normals and intensities are lists beside the points, so every tool that takes points
away or puts them in another order does the same with these lists.
"""

import math
import re

import FreeCAD
import numpy

from mcpserver import guards, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_io import _mesh_of, _module, _publish
from mcpserver.tools_part import (
    _ALLOW_CLEAR_REDO,
    _DOCUMENT,
    _LABEL,
    _LENGTH,
    _choice,
    _flag,
    _mutate,
    _names,
    _require_unbound,
    _schema,
    _string,
    _triple,
)

_MAX_POINTS = 3_000_000  # 10 s from the file to the document
_MAX_BYTES = 400_000_000
_MAX_SAMPLES = 500_000
_NEIGHBOURS = 8
_UNITS = {"length": "mm", "angle": "deg"}
_FILE_UNITS = {"mm": 1.0, "cm": 10.0, "m": 1000.0, "in": 25.4, "ft": 304.8}
_TEXT_FORMATS = (".asc", ".xyz", ".txt", ".csv", ".pts")
_BINARY_FORMATS = (".ply", ".pcd", ".e57")
_WRITTEN_FORMATS = (".asc", ".ply", ".pcd")
_LISTS = {
    "Color": "App::PropertyColorList",
    "Normal": "Points::PropertyNormalList",
    "Intensity": "Points::PropertyGreyValueList",
}
# What a column can be called in the first line of a text file.
_COLUMNS = {
    "x": "x", "y": "y", "z": "z",
    "r": "r", "red": "r", "g": "g", "green": "g", "b": "b", "blue": "b",
    "nx": "nx", "ny": "ny", "nz": "nz", "normal_x": "nx", "normal_y": "ny", "normal_z": "nz",
    "i": "i", "intensity": "i", "reflectance": "i",
}  # fmt: skip


# ---------------------------------------------------------------------------
# Clouds


class _Cloud:
    """Points in the coordinates of their object, with what belongs to each of them."""

    def __init__(self, points, **lists) -> None:
        self.points = points
        self.lists = {name: values for name, values in lists.items() if values is not None}

    def __len__(self) -> int:
        return len(self.points)

    def of(self, chosen) -> "_Cloud":
        return _Cloud(
            self.points[chosen], **{name: values[chosen] for name, values in self.lists.items()}
        )


def _cloud_object(document, name: str):
    obj = get_object(document, name)
    if not obj.isDerivedFrom("Points::Feature"):
        raise GuardError("NOT_A_CLOUD", f"{obj.Name} is not a point cloud")
    if not obj.Points.CountPoints:
        raise GuardError("EMPTY_CLOUD", f"{obj.Name} has no points")
    if obj.Points.CountPoints > _MAX_POINTS:
        raise GuardError("TOO_LARGE", f"{obj.Name} has more than {_MAX_POINTS} points")
    return obj


def _editable(document, name: str):
    obj = _cloud_object(document, name)
    _require_unbound(obj, "Placement")
    return obj


def _array(vectors):
    values = numpy.fromiter(
        (value for vector in vectors for value in vector), dtype=float, count=3 * len(vectors)
    )
    return values.reshape(-1, 3)


def _read(obj) -> _Cloud:
    """Return the cloud of ``obj`` without its placement."""
    kernel = obj.Points.copy()
    kernel.Placement = FreeCAD.Placement()
    points = _array(kernel.Points)
    lists = {}
    for name in _LISTS:
        values = getattr(obj, name, None)
        if values is not None and len(values) == len(points):
            lists[name] = numpy.array([tuple(value) for value in values]) if (
                name != "Intensity"
            ) else numpy.array(values, dtype=float)
    return _Cloud(points, **lists)


def _write(obj, cloud: _Cloud, placement) -> None:
    """Give ``obj`` other points. Lists that the cloud does not have are emptied."""
    kernel = _module("Points").Points()
    kernel.addPoints(list(map(tuple, cloud.points.tolist())))
    kernel.Placement = placement
    for name, kind in _LISTS.items():
        values = cloud.lists.get(name)
        if values is None:
            if hasattr(obj, name):
                setattr(obj, name, [])
            continue
        if not hasattr(obj, name):
            obj.addProperty(kind, name)
        values = values.tolist()
        if name == "Normal":
            values = [FreeCAD.Vector(*value) for value in values]
        elif name == "Color":
            values = list(map(tuple, values))
        setattr(obj, name, values)
    obj.Points = kernel
    if FreeCAD.GuiUp and "Color" in cloud.lists:
        view = obj.ViewObject
        if "Color" in view.listDisplayModes():
            view.DisplayMode = "Color"


def _matrix(placement):
    """Return the rotation and the position of ``placement`` as arrays."""
    rotation = numpy.array(placement.Rotation.toMatrix().A).reshape(4, 4)[:3, :3]
    return rotation, numpy.array(tuple(placement.Base))


def _placement(rotation, position):
    values = numpy.eye(4)
    values[:3, :3], values[:3, 3] = rotation, position
    return FreeCAD.Placement(FreeCAD.Matrix(*values.ravel().tolist()))


def _moved(points, placement):
    rotation, position = _matrix(placement)
    return points @ rotation.T + position


def _parent_placement(obj):
    """Return the placement of what holds ``obj``; the identity at the top level."""
    return obj.getGlobalPlacement() * obj.Placement.inverse()


def _tree(points):
    return _module("scipy.spatial").cKDTree(points)


def _spacing(points, tree=None) -> float:
    """Return the usual distance from a point to the next one."""
    if len(points) < 2:
        return 0.0
    sample = points[:: max(1, len(points) // 20_000)]
    distances = (tree or _tree(points)).query(sample, k=2, workers=-1)[0][:, 1]
    return float(numpy.median(distances))


def _box(points) -> dict:
    low, high = points.min(axis=0), points.max(axis=0)
    return {
        "min": low.round(4).tolist(),
        "max": high.round(4).tolist(),
        "size": (high - low).round(4).tolist(),
    }


def _new_object(document, arguments: dict, cloud: _Cloud, name: str, placement=None):
    # A name can only have letters, digits and underscores; the label keeps the rest.
    obj = document.addObject("Points::Feature", re.sub(r"\W", "_", name, flags=re.ASCII))
    obj.Label = arguments.get("label", name)
    _write(obj, cloud, placement or FreeCAD.Placement())
    obj.purgeTouched()
    return obj


def _facts(obj, cloud: _Cloud | None = None) -> dict:
    cloud = cloud or _read(obj)
    points = _moved(cloud.points, obj.getGlobalPlacement())
    return {
        "object": obj.Name,
        "label": obj.Label,
        "point_count": len(points),
        "spacing": round(_spacing(points), 5),
        "bound_box": _box(points),
        "has": sorted(name.lower() for name in cloud.lists),
    }


# ---------------------------------------------------------------------------
# Files


def _split(line: str) -> tuple[str | None, list[str]]:
    """Return the separator of ``line``, None for spaces, and its columns."""
    for separator in (";", ","):
        if separator in line:
            parts = [part.strip() for part in line.split(separator)]
            # Spaces inside a column: these are the decimal commas of "1,5 2,5 3,5".
            if any(" " in part or "\t" in part for part in parts):
                break
            return separator, parts
    return None, line.split()


def _numbers(line: str) -> list[float] | None:
    try:
        return [float(part) for part in _split(line)[1] if part]
    except ValueError:
        return None


def _column_names(header: str, count: int) -> list[str] | None:
    words = [word.strip('"').lower() for word in _split(header.lstrip("#/ \t"))[1]]
    names = [_COLUMNS.get(word, "") for word in words]
    good = len(names) == count and all(names.count(axis) == 1 for axis in "xyz")
    return names if good else None


def _guessed_names(values) -> list[str]:
    """Tell from the numbers what the columns after x, y and z are."""
    count = values.shape[1]

    def is_color(first: int) -> bool:
        part = values[:, first : first + 3]
        whole = (part == part.round()).all() and part.min() >= 0 and part.max() <= 255
        return bool(whole and part.max() > 1)

    def is_normal(first: int) -> bool:
        lengths = numpy.linalg.norm(values[:, first : first + 3], axis=1)
        return bool(numpy.mean(abs(lengths - 1) < 0.01) > 0.9)

    names = ["x", "y", "z"]
    if count in (4, 7, 10):
        names.append("i")
    while len(names) + 3 <= count:
        first = len(names)
        if is_color(first) and "r" not in names:
            names += ["r", "g", "b"]
        elif is_normal(first) and "nx" not in names:
            names += ["nx", "ny", "nz"]
        else:
            break
    return names + [""] * (count - len(names))


def _read_text(target) -> tuple[_Cloud, dict]:
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    first = next((n for n, line in enumerate(lines) if len(_numbers(line) or ()) >= 3), None)
    if first is None:
        raise GuardError(
            "NO_POINTS",
            f"{target.name} has no line with three numbers; they need a decimal point and "
            "spaces, commas or semicolons between them",
        )
    separator, columns = _split(lines[first])
    count = len(columns)
    body = lines[first:]
    skipped = 0
    try:
        values = numpy.loadtxt(body, delimiter=separator, ndmin=2, comments="#")
    except ValueError:
        # Some line is different: a comment, a break in the scan, or a damaged one.
        rows = [_numbers(line) for line in body]
        good = [row for row in rows if row is not None and len(row) == count]
        skipped = sum(1 for line in body if line.strip()) - len(good)
        values = numpy.array(good, dtype=float).reshape(-1, count)
    names = first and _column_names(lines[first - 1], values.shape[1])
    names = names or _guessed_names(values)

    def columns_of(*wanted):
        if not set(wanted) <= set(names):
            return None
        return values[:, [names.index(name) for name in wanted]]

    color = columns_of("r", "g", "b")
    if color is not None:
        color = numpy.c_[color / (255.0 if color.max() > 1 else 1.0), numpy.ones(len(color))]
    intensity = columns_of("i")
    cloud = _Cloud(
        columns_of("x", "y", "z"),
        Color=color,
        Normal=columns_of("nx", "ny", "nz"),
        Intensity=None if intensity is None else intensity[:, 0],
    )
    facts = {"columns": [name or "not used" for name in names]}
    if skipped:
        facts["skipped_lines"] = skipped
    return cloud, facts


def _read_binary(target) -> tuple[_Cloud, dict]:
    """Read a file with FreeCAD's own readers, in a hidden document."""
    active = FreeCAD.ActiveDocument
    hidden = FreeCAD.newDocument("McpPoints", hidden=True, temp=True)
    try:
        _module("Points").insert(str(target), hidden.Name)
        obj = hidden.Objects[0]
        if not obj.Points.CountPoints:
            raise GuardError("NO_POINTS", f"{target.name} holds no points that can be read")
        if obj.Points.CountPoints > _MAX_POINTS:
            raise GuardError(
                "TOO_LARGE",
                f"{target.name} has {obj.Points.CountPoints} points; {_MAX_POINTS} are possible",
            )
        return _read(obj), {}
    except GuardError:
        raise
    except Exception as error:
        raise GuardError("IMPORT_FAILED", f"{target.name} could not be read: {error}") from error
    finally:
        FreeCAD.closeDocument(hidden.Name)
        if active is not None:
            FreeCAD.setActiveDocument(active.Name)


def _points_import(arguments: dict) -> dict:
    target = guards.resolve_workspace_path(arguments["path"])
    suffix = target.suffix.lower()
    if suffix not in _TEXT_FORMATS + _BINARY_FORMATS:
        raise GuardError(
            "UNSUPPORTED_FORMAT",
            f"{target.name} does not end in one of: "
            + ", ".join(_TEXT_FORMATS + _BINARY_FORMATS),
        )
    if not target.is_file():
        raise GuardError("FILE_NOT_FOUND", f"{target} does not exist or is not a file")
    if target.stat().st_size > _MAX_BYTES:
        raise GuardError("TOO_LARGE", f"{target} is larger than {_MAX_BYTES // 10**6} MB")
    document = get_document(arguments.get("document"))
    # The standard of E57 files fixes the unit.
    unit = arguments.get("unit", "m" if suffix == ".e57" else "mm")
    cloud, facts = (_read_text if suffix in _TEXT_FORMATS else _read_binary)(target)
    if len(cloud) > _MAX_POINTS:
        raise GuardError(
            "TOO_LARGE", f"{target.name} has {len(cloud)} points; {_MAX_POINTS} are possible"
        )
    valid = numpy.isfinite(cloud.points).all(axis=1)
    if not valid.any():
        raise GuardError("NO_POINTS", f"{target.name} holds no valid points")
    if not valid.all():
        facts["invalid_points_left_out"] = int(len(cloud) - valid.sum())
        cloud = cloud.of(valid)
    # FreeCAD's readers have single precision, which is coarse far from the origin.
    step = 0.0
    if suffix in _BINARY_FORMATS:
        step = float(numpy.spacing(numpy.float32(abs(cloud.points).max()))) * _FILE_UNITS[unit]
    cloud.points = cloud.points * _FILE_UNITS[unit]
    middle = (cloud.points.min(axis=0) + cloud.points.max(axis=0)) / 2
    offset = numpy.zeros(3)
    if abs(cloud.points).max() > 10_000:
        offset = middle.round(-3)
        cloud.points = cloud.points - offset

    def change():
        placement = FreeCAD.Placement(FreeCAD.Vector(*offset.tolist()), FreeCAD.Rotation())
        return _new_object(document, arguments, cloud, target.stem, placement)

    obj, summary = _mutate(arguments, document, "points_import", change)
    result = _facts(obj, cloud)
    notes = []
    if step > 0.005:
        notes.append(
            f"The file was read in steps of {step:.3g} mm, because its "
            "points are far from the origin; a text file is read exactly."
        )
    size = max(result["bound_box"]["size"])
    if unit == "mm" and size < 5:
        notes.append(f"The cloud is only {size:.3g} mm large; its unit may be m or in.")
    return {
        "document": document.Name,
        "path": str(target),
        "unit_of_file": unit,
        **result,
        **facts,
        "notes": notes,
        "units": _UNITS,
        **summary,
    }


def _points_export(arguments: dict) -> dict:
    target = guards.resolve_workspace_path(arguments["path"])
    if target.suffix.lower() not in _WRITTEN_FORMATS:
        raise GuardError(
            "UNSUPPORTED_FORMAT",
            f"{target.name} does not end in one of: {', '.join(_WRITTEN_FORMATS)}",
        )
    document = get_document(arguments.get("document"))
    obj = _cloud_object(document, arguments["object"])
    points = _module("Points")

    def write(temporary: str) -> None:
        points.export([obj], temporary)

    _publish(target, write, arguments.get("overwrite", False))
    return {
        "document": document.Name,
        "object": obj.Name,
        "path": str(target),
        "byte_size": target.stat().st_size,
        "point_count": obj.Points.CountPoints,
        "without": sorted(name.lower() for name in _LISTS if getattr(obj, name, None))
        if target.suffix.lower() == ".asc"
        else [],
        "units": _UNITS,
    }


# ---------------------------------------------------------------------------
# Points on objects


def _facets(document, obj, deviation: float):
    """Return the corners of the triangles of ``obj``, where it is in the document."""
    points, facets = _mesh_of(document, obj, deviation, 10.0).Topology
    return _array(points)[numpy.array(facets)]


def _surface_points(corners, distance: float, name: str):
    """Return points about ``distance`` apart on triangles, and the triangle of each."""
    edge1, edge2 = corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0]
    areas = _areas(corners)
    wanted = areas.sum() / distance**2
    if wanted > _MAX_SAMPLES:
        raise GuardError(
            "TOO_LARGE",
            f"{name} would get about {wanted:.3g} points; {_MAX_SAMPLES} are possible, "
            f"from a distance of {math.sqrt(areas.sum() / _MAX_SAMPLES):.3g} mm",
        )
    # Many random points, always the same ones, of which each small cube keeps one.
    random = numpy.random.default_rng(1)
    facet = random.choice(len(areas), size=int(6 * wanted) + 1000, p=areas / areas.sum())
    along, across = random.random((2, len(facet)))
    outside = along + across > 1
    along[outside], across[outside] = 1 - along[outside], 1 - across[outside]
    points = corners[facet, 0] + along[:, None] * edge1[facet] + across[:, None] * edge2[facet]
    # The next point is mostly nearer than the size of the cubes.
    chosen = _one_for_each_cell(points, 1.35 * distance)
    return points[chosen], facet[chosen]


def _areas(corners):
    across = numpy.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0])
    return numpy.linalg.norm(across, axis=1) / 2


def _normals(corners):
    normals = numpy.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0])
    return normals / numpy.maximum(numpy.linalg.norm(normals, axis=1), 1e-12)[:, None]


def _one_for_each_cell(points, size: float):
    """Return which points to keep: of each cube, the one nearest to the mean of its points."""
    cells = numpy.floor((points - points.min(axis=0)) / size).astype(numpy.int64)
    _, cell, counts = numpy.unique(cells, axis=0, return_inverse=True, return_counts=True)
    cell = cell.ravel()
    means = numpy.stack(
        [numpy.bincount(cell, weights=points[:, axis]) / counts for axis in range(3)], axis=1
    )
    away = numpy.linalg.norm(points - means[cell], axis=1)
    order = numpy.lexsort((away, cell))
    return numpy.sort(order[numpy.r_[0, numpy.cumsum(counts)[:-1]]])


def _points_from_object(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    source = get_object(document, arguments["object"])
    if source.isDerivedFrom("Points::Feature"):
        raise GuardError("INVALID_ARGUMENT", f"{source.Name} is a point cloud already")
    distance = float(arguments["distance"])
    corners = _facets(document, source, min(0.1, distance / 10))
    points, facet = _surface_points(corners, distance, source.Name)
    cloud = _Cloud(points, Normal=_normals(corners)[facet])

    def change():
        return _new_object(document, arguments, cloud, f"{source.Label} points")

    obj, summary = _mutate(arguments, document, "points_from_object", change)
    return {
        "document": document.Name,
        "source": source.Name,
        **_facts(obj, cloud),
        "units": _UNITS,
        **summary,
    }


# ---------------------------------------------------------------------------
# Check, clean and cut


def _stray(points, tree, factor: float, group: int):
    """Return which points lie alone, or in a group of less than ``group`` points."""
    count = len(points)
    neighbours = min(_NEIGHBOURS + 1, count)
    distances, indices = tree.query(points, k=neighbours, workers=-1)
    distances, indices = distances[:, 1:], indices[:, 1:]
    usual = numpy.median(distances.mean(axis=1))
    if usual <= 0:
        return numpy.zeros(count, dtype=bool)
    near = distances <= factor * usual
    rows = numpy.repeat(numpy.arange(count), neighbours - 1)[near.ravel()]
    sparse = _module("scipy.sparse")
    graph = sparse.coo_matrix(
        (numpy.ones(len(rows), dtype=bool), (rows, indices.ravel()[near.ravel()])),
        shape=(count, count),
    )
    _, label = _module("scipy.sparse.csgraph").connected_components(graph, directed=False)
    return numpy.bincount(label)[label] < group


def _points_get_info(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    obj = _cloud_object(document, arguments["object"])
    whole = _read(obj)
    valid = numpy.isfinite(whole.points).all(axis=1)
    if valid.sum() < 2:
        raise GuardError("EMPTY_CLOUD", f"{obj.Name} has no two valid points")
    cloud = whole.of(valid)
    points = _moved(cloud.points, obj.getGlobalPlacement())
    tree = _tree(points)
    sample = points[:: max(1, len(points) // 20_000)]
    near, indices = tree.query(sample, k=min(16, len(points)), workers=-1)
    result = {
        "document": document.Name,
        **_facts(obj, cloud),
        "invalid_points": int(len(whole) - len(cloud)),
        "duplicate_points": int(len(points) - len(numpy.unique(points.round(4), axis=0))),
        "largest_spacing": round(float(numpy.percentile(near[:, 1], 99)), 5),
        "stray_points": int(_stray(points, tree, 4.0, 20).sum()),
    }
    if len(points) >= 16:
        # How far the points around a point are from a plane, which is the noise of the scan
        # where the surface is flat. The lower half is flat in most scans.
        around = points[indices]
        around = around - around.mean(axis=1, keepdims=True)
        smallest = numpy.linalg.eigvalsh(numpy.einsum("nki,nkj->nij", around, around))[:, 0]
        roughness = numpy.sqrt(numpy.maximum(smallest, 0) / (around.shape[1] - 3))
        result["noise"] = round(float(numpy.percentile(roughness, 25)), 5)
    return {**result, "units": _UNITS}


def _to_triangles(points, corners):
    """Return the distance of each point to its triangle."""
    a, b, c = corners[:, 0], corners[:, 1], corners[:, 2]
    dot = lambda first, second: numpy.einsum("ij,ij->i", first, second)  # noqa: E731
    best = numpy.full(len(points), numpy.inf)
    for start, end in ((a, b), (b, c), (c, a)):
        edge = end - start
        length = numpy.maximum(dot(edge, edge), 1e-30)
        part = numpy.clip(dot(points - start, edge) / length, 0, 1)
        best = numpy.minimum(
            best, numpy.linalg.norm(points - start - part[:, None] * edge, axis=1)
        )
    normal = _normals(corners)
    inside = numpy.ones(len(points), dtype=bool)
    for start, end in ((a, b), (b, c), (c, a)):
        inside &= dot(numpy.cross(end - start, points - start), normal) >= 0
    return numpy.where(inside, numpy.minimum(best, abs(dot(points - a, normal))), best)


def _is_near(document, name: str, points, limit: float):
    """Return which of ``points`` are not further than ``limit`` from an object."""
    other = get_object(document, name)
    if other.isDerivedFrom("Points::Feature"):
        found = _moved(_read(_cloud_object(document, name)).points, other.getGlobalPlacement())
        found = found[numpy.isfinite(found).all(axis=1)]
        return _tree(found).query(points, distance_upper_bound=limit, workers=-1)[0] <= limit
    corners = _facets(document, other, min(0.1, limit / 10))
    step = max(limit / 4, math.sqrt(_areas(corners).sum() / 100_000))
    # Samples only lead to the triangles that can be nearest; their distance is then exact.
    samples, facet = _surface_points(corners, step, other.Name)
    samples = numpy.concatenate([samples, corners.reshape(-1, 3)])
    facet = numpy.concatenate([facet, numpy.repeat(numpy.arange(len(corners)), 3)])
    distance, index = _tree(samples).query(points, k=8, workers=-1)
    near = distance[:, 0] <= limit
    unsure = numpy.flatnonzero(~near & (distance[:, 0] <= limit + 2 * step))
    for neighbour in range(8):
        triangles = corners[facet[index[unsure, neighbour]]]
        near[unsure] |= _to_triangles(points[unsure], triangles) <= limit
    return near


def _chosen(arguments: dict, document, cloud: _Cloud, points):
    """Return which points stay, and facts about it."""
    operation = arguments["operation"]
    fits = {
        "crop": {"box_min", "box_max", "near_object", "within", "keep_outside"},
        "clean": {"factor", "group"},
        "thin": {"distance"},
    }
    extra = set(arguments) & (set().union(*fits.values()) - fits[operation])
    if extra:
        raise GuardError("INVALID_ARGUMENT", f"{operation} takes no {', '.join(sorted(extra))}")
    if operation == "thin":
        if "distance" not in arguments:
            raise GuardError("INVALID_ARGUMENT", "thin needs distance")
        kept = numpy.zeros(len(points), dtype=bool)
        kept[_one_for_each_cell(points, float(arguments["distance"]))] = True
        return kept
    if operation == "clean":
        return ~_stray(
            points,
            _tree(points),
            float(arguments.get("factor", 4)),
            int(arguments.get("group", 20)),
        )
    boxed = {"box_min", "box_max"} & set(arguments)
    if bool(boxed) == ("near_object" in arguments):
        raise GuardError("INVALID_ARGUMENT", "crop needs a box or near_object, not both")
    if boxed:
        low = numpy.array(arguments.get("box_min", [-math.inf] * 3), dtype=float)
        high = numpy.array(arguments.get("box_max", [math.inf] * 3), dtype=float)
        if (low >= high).any():
            raise GuardError("INVALID_ARGUMENT", "box_min must be less than box_max on each axis")
        kept = ((points >= low) & (points <= high)).all(axis=1)
    else:
        if "within" not in arguments:
            raise GuardError("INVALID_ARGUMENT", "near_object needs within")
        kept = _is_near(
            document, arguments["near_object"], points, float(arguments["within"])
        )
    return ~kept if arguments.get("keep_outside", False) else kept


def _points_edit(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    obj = _editable(document, arguments["object"])
    cloud = _read(obj)
    valid = numpy.isfinite(cloud.points).all(axis=1)
    cloud = cloud.of(valid)
    kept = _chosen(
        arguments, document, cloud, _moved(cloud.points, obj.getGlobalPlacement())
    )
    count = int(kept.sum())
    if count == 0:
        raise GuardError("NOTHING_LEFT", "no point would be left")
    removed = len(valid) - count
    if removed == 0 and not arguments.get("as_copy", False):
        raise GuardError("NOTHING_CHANGED", "no point would be removed")
    result = cloud.of(kept)

    def change():
        if arguments.get("as_copy", False):
            made = _new_object(document, arguments, result, obj.Label, obj.Placement)
            container = obj.getParentGeoFeatureGroup()
            if container:
                container.addObject(made)
            obj.Visibility = False
            return made
        _write(obj, result, obj.Placement)
        if "label" in arguments:
            obj.Label = arguments["label"]
        obj.purgeTouched()
        return obj

    made, summary = _mutate(arguments, document, "points_edit", change)
    notes = []
    if arguments["operation"] == "clean" and removed > 0.2 * len(valid):
        notes.append("More than a fifth was taken for stray points; look at the result.")
    return {
        "document": document.Name,
        "operation": arguments["operation"],
        **_facts(made, result),
        "removed": removed,
        "notes": notes,
        "units": _UNITS,
        **summary,
    }


def _points_merge(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    sources = [_cloud_object(document, name) for name in arguments["objects"]]
    clouds = [_read(obj) for obj in sources]
    if sum(map(len, clouds)) > _MAX_POINTS:
        raise GuardError("TOO_LARGE", f"together they have more than {_MAX_POINTS} points")
    # The first one says where the points are kept; the others go into its coordinates.
    base = sources[0].getGlobalPlacement()
    for obj, cloud in zip(sources, clouds):
        step = base.inverse() * obj.getGlobalPlacement()
        cloud.points = _moved(cloud.points, step)
        if "Normal" in cloud.lists:
            cloud.lists["Normal"] = cloud.lists["Normal"] @ _matrix(step)[0].T
    common = set.intersection(*(set(cloud.lists) for cloud in clouds))
    lost = set().union(*(set(cloud.lists) for cloud in clouds)) - common
    merged = _Cloud(
        numpy.concatenate([cloud.points for cloud in clouds]),
        **{name: numpy.concatenate([cloud.lists[name] for cloud in clouds]) for name in common},
    )
    merged = merged.of(numpy.isfinite(merged.points).all(axis=1))
    if "distance" in arguments:
        merged = merged.of(_one_for_each_cell(merged.points, float(arguments["distance"])))

    def change():
        obj = _new_object(document, arguments, merged, "Merged points", base)
        for source in sources:
            source.Visibility = False
        return obj

    obj, summary = _mutate(arguments, document, "points_merge", change)
    return {
        "document": document.Name,
        **_facts(obj, merged),
        "not_kept": sorted(name.lower() for name in lost),
        "units": _UNITS,
        **summary,
    }


# ---------------------------------------------------------------------------
# Put in place


def _fitted(source, target):
    """Return the rotation and the way that bring ``source`` nearest to ``target``."""
    middle, goal = source.mean(axis=0), target.mean(axis=0)
    left, _, right = numpy.linalg.svd((source - middle).T @ (target - goal))
    turn = numpy.diag([1, 1, numpy.linalg.det(right.T @ left.T)])
    rotation = right.T @ turn @ left.T
    return rotation, goal - rotation @ middle


def _normals_of(points, tree):
    """Return a direction across the surface at each point of a cloud."""
    _, indices = tree.query(points, k=min(12, len(points)), workers=-1)
    around = points[indices]
    around = around - around.mean(axis=1, keepdims=True)
    return numpy.linalg.eigh(numpy.einsum("nki,nkj->nij", around, around))[1][:, :, 0]


def _refined(source, tree, target, normals, start, share: float, rounds: int):
    """Move ``source`` step by step to the nearest points of the target.

    Only the best ``share`` of the pairs counts, because a scan has parts that the target does
    not have. Return the rotation, the way and the mean distance of these pairs.
    """
    rotation, way = start
    kept = max(6, int(share * len(source)))
    last = math.inf
    for _ in range(rounds):
        moved = source @ rotation.T + way
        distance, index = tree.query(moved, workers=-1)
        best = numpy.argpartition(distance, kept - 1)[:kept]
        across = normals[index[best]]
        gap = numpy.einsum("ij,ij->i", target[index[best]] - moved[best], across)
        middle = moved[best].mean(axis=0)
        system = numpy.c_[numpy.cross(moved[best] - middle, across), across]
        # What the pairs do not fix, as the turn of a cylinder, stays as it is.
        solution = numpy.linalg.lstsq(system, gap, rcond=1e-4)[0]
        angle = numpy.linalg.norm(solution[:3])
        if angle > 0.5:
            solution = solution * (0.5 / angle)
            angle = 0.5
        step = numpy.eye(3)
        if angle > 0:
            step = _matrix(
                FreeCAD.Placement(
                    FreeCAD.Vector(),
                    FreeCAD.Rotation(FreeCAD.Vector(*solution[:3]), math.degrees(angle)),
                )
            )[0]
        rotation = step @ rotation
        way = step @ (way - middle) + middle + solution[3:]
        error = float(numpy.sqrt((gap**2).mean()))
        if abs(last - error) < 1e-7 * (1 + error) and angle < 1e-6:
            break
        last = error
    moved = source @ rotation.T + way
    distance, index = tree.query(moved, workers=-1)
    best = numpy.argpartition(distance, kept - 1)[:kept]
    flat = abs(numpy.einsum("ij,ij->i", target[index] - moved, normals[index]))
    return rotation, way, float(numpy.sqrt((flat[best] ** 2).mean())), flat, distance


def _starts(source, target):
    """Return the 24 ways to lay the main directions of the one on those of the other."""

    def frame(points):
        middle = points.mean(axis=0)
        axes = numpy.linalg.eigh(numpy.cov((points - middle).T))[1]
        axes[:, 0] *= numpy.linalg.det(axes)
        return middle, axes

    middle, axes = frame(source)
    goal, goal_axes = frame(target)
    for order in ((0, 1, 2), (1, 2, 0), (2, 0, 1), (0, 2, 1), (1, 0, 2), (2, 1, 0)):
        for first in (1, -1):
            for second in (1, -1):
                turn = numpy.zeros((3, 3))
                turn[0, order[0]], turn[1, order[1]] = first, second
                turn[2] = numpy.cross(turn[0], turn[1])
                rotation = goal_axes @ turn @ axes.T
                yield rotation, goal - rotation @ middle


def _angle_between(first, second) -> float:
    cosine = (numpy.trace(first @ second.T) - 1) / 2
    return math.degrees(math.acos(min(1.0, max(-1.0, cosine))))


def _sampled(points, count: int):
    if len(points) <= count:
        return points
    return points[numpy.random.default_rng(1).choice(len(points), count, replace=False)]


def _align_to_object(arguments: dict, document, obj, points) -> tuple:
    other = get_object(document, arguments["to_object"])
    if other == obj:
        raise GuardError("INVALID_ARGUMENT", "a cloud cannot be aligned to itself")
    if other.isDerivedFrom("Points::Feature"):
        target = _read(_cloud_object(document, other.Name)).points
        target = _moved(target, other.getGlobalPlacement())
        target = _sampled(target[numpy.isfinite(target).all(axis=1)], 200_000)
        normals = _normals_of(target, _tree(target))
    else:
        corners = _facets(document, other, 0.1)
        distance = math.sqrt(_areas(corners).sum() / 50_000)
        target, facet = _surface_points(corners, distance, other.Name)
        normals = _normals(corners)[facet]
    share = float(arguments.get("overlap", 0.9))
    source = _sampled(points, 5000)
    size = float(numpy.linalg.norm(numpy.ptp(target, axis=0)))
    # Numbers far from the origin would spoil the turns.
    center = target.mean(axis=0)
    source, target = source - center, target - center
    tree = _tree(target)
    if arguments.get("start", "search") == "here":
        start = numpy.eye(3), numpy.zeros(3)
        found = [_refined(source, tree, target, normals, start, share, 80)]
    else:
        few = _sampled(source, 500)
        tried = [
            _refined(few, tree, target, normals, start, share, 25) for start in _starts(few, target)
        ]
        tried.sort(key=lambda fit: fit[2])
        # Many starts end at the same place; look at the best ones that differ.
        different = []
        for fit in tried:
            if all(_angle_between(fit[0], other[0]) > 5 for other in different):
                different.append(fit)
        found = [
            _refined(source, tree, target, normals, fit[:2], share, 60) for fit in different[:4]
        ]
        found.sort(key=lambda fit: fit[2])
    rotation, way, error, flat, distance = found[0]
    if error > 0.03 * size:
        raise GuardError(
            "NO_FIT",
            f"the cloud does not fit to {other.Name}: the mean distance stays {error:.3g} mm; "
            "check its unit, crop what does not belong to it, or give pairs",
        )
    facts = {
        "mean_distance": round(error, 5),
        "median_distance": round(float(numpy.median(flat)), 5),
        "share_within_3_times_mean": round(
            float((distance <= 3 * error + 2 * _spacing(target, tree)).mean()), 3
        ),
    }
    notes = []
    for fit in found[1:]:
        turned = _angle_between(fit[0], rotation)
        if fit[2] < 1.5 * error + 1e-4 * size and turned > 5:
            notes.append(
                f"It fits nearly as well when turned by {turned:.0f} deg; look at "
                "the result, and give pairs if it is the wrong way round."
            )
            break
    return rotation, way + center - rotation @ center, facts, notes


def _align_by_pairs(pairs: list) -> tuple:
    source = numpy.array([pair["from"] for pair in pairs], dtype=float)
    target = numpy.array([pair["to"] for pair in pairs], dtype=float)
    for name, points in (("from", source), ("to", target)):
        spread = numpy.linalg.svd(points - points.mean(axis=0), compute_uv=False)
        if spread[1] < 1e-3 * spread[0] or spread[0] < 1e-9:
            raise GuardError("INVALID_ARGUMENT", f"the {name} points lie on one line")
    rotation, way = _fitted(source, target)
    gaps = numpy.linalg.norm(source @ rotation.T + way - target, axis=1)
    return rotation, way, {"gaps_of_pairs": gaps.round(4).tolist()}, []


def _align_to_ground(points) -> tuple:
    """Lay the largest flat area of the cloud on z = 0, with the rest above it."""
    random = numpy.random.default_rng(1)
    sample = _sampled(points, 20_000)
    limit = max(1.5 * _spacing(points), 1e-6)
    limit = min(limit, 0.005 * float(numpy.linalg.norm(numpy.ptp(points, axis=0))))
    best = None
    for _ in range(400):
        a, b, c = sample[random.choice(len(sample), 3, replace=False)]
        normal = numpy.cross(b - a, c - a)
        length = numpy.linalg.norm(normal)
        if length < 1e-9:
            continue
        near = abs((sample - a) @ (normal / length)) < limit
        if best is None or near.sum() > best.sum():
            best = near
    if best is None or best.mean() < 0.05:
        raise GuardError("NO_FLAT_AREA", "no flat area holds a twentieth of the points")
    for _ in range(5):
        flat = sample[best]
        middle = flat.mean(axis=0)
        normal = numpy.linalg.svd(flat - middle, full_matrices=False)[2][2]
        best = abs((sample - middle) @ normal) < limit
    # In a cloud without a flat area, a slab of three times the thickness has three times as many.
    if (abs((sample - middle) @ normal) < 3 * limit).sum() > 2 * best.sum():
        raise GuardError("NO_FLAT_AREA", "the cloud has no flat area")
    heights = (points - middle) @ normal
    if (heights > limit).sum() < (heights < -limit).sum():
        normal = -normal
    turn = FreeCAD.Rotation(FreeCAD.Vector(*normal), FreeCAD.Vector(0, 0, 1))
    rotation = _matrix(FreeCAD.Placement(FreeCAD.Vector(), turn))[0]
    way = numpy.array([0, 0, -(rotation @ middle)[2]])
    error = float(numpy.sqrt((((sample[best] - middle) @ normal) ** 2).mean()))
    facts = {"share_in_flat_area": round(float(best.mean()), 3), "flatness": round(error, 5)}
    return rotation, way, facts, []


def _points_align(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    obj = _editable(document, arguments["object"])
    ways = [name for name in ("to_object", "pairs", "to_ground") if arguments.get(name)]
    if len(ways) != 1:
        raise GuardError("INVALID_ARGUMENT", "pass one of to_object, pairs and to_ground")
    if ways != ["to_object"] and {"start", "overlap"} & set(arguments):
        raise GuardError("INVALID_ARGUMENT", "start and overlap belong to to_object")
    cloud = _read(obj)
    cloud = cloud.of(numpy.isfinite(cloud.points).all(axis=1))
    if len(cloud) < 20:
        raise GuardError("EMPTY_CLOUD", f"{obj.Name} has less than 20 valid points")
    place = obj.getGlobalPlacement()
    points = _moved(cloud.points, place)
    if ways == ["to_object"]:
        rotation, way, facts, notes = _align_to_object(arguments, document, obj, points)
    elif ways == ["pairs"]:
        rotation, way, facts, notes = _align_by_pairs(arguments["pairs"])
    else:
        rotation, way, facts, notes = _align_to_ground(points)
    step = _placement(rotation, way)
    parent = _parent_placement(obj)
    others = {}
    for name in arguments.get("move_along", ()):
        other = _editable(document, name)
        if other == obj:
            raise GuardError("INVALID_ARGUMENT", "move_along names the cloud itself")
        others[other] = _parent_placement(other)

    def change():
        obj.Placement = parent.inverse() * step * parent * obj.Placement
        for other, around in others.items():
            other.Placement = around.inverse() * step * around * other.Placement
        for changed in (obj, *others):
            changed.purgeTouched()

    _, summary = _mutate(arguments, document, "points_align", change)
    return {
        "document": document.Name,
        **_facts(obj, cloud),
        **facts,
        "turned_by": round(_angle_between(rotation, numpy.eye(3)), 4),
        "moved_by": round(
            float(numpy.linalg.norm(_moved(points.mean(axis=0), step) - points.mean(axis=0))), 4
        ),
        "notes": notes,
        "units": _UNITS,
        **summary,
    }


# ---------------------------------------------------------------------------
# Registration

_CLOUD = _string("Internal name of the point cloud.")
_COMMON = {"document": _DOCUMENT, "allow_clear_redo": _ALLOW_CLEAR_REDO}
_NEW = {"label": _LABEL, **_COMMON}

# (name, handler, changes the document or a file, description, input schema)
_TOOLS = (
    (
        "points_import",
        _points_import,
        True,
        "Read a point cloud, such as a 3D scan, from the allowed workspace: .asc, .xyz, .txt, "
        ".csv, .pts, .ply, .pcd or .e57, with its colors, normals and intensities. For a .ply "
        "file with facets use import_model.",
        _schema(
            {
                "path": _string("File, absolute or relative to the workspace."),
                "unit": _choice(
                    _FILE_UNITS,
                    "Unit of the numbers in the file. Only E57 has a fixed one, m; the default "
                    "for the others is mm. Scanners for buildings mostly write m.",
                ),
                **_NEW,
            },
            ("path",),
        ),
    ),
    (
        "points_export",
        _points_export,
        True,
        "Write a point cloud where it is in the document to an .asc, .ply or .pcd file in the "
        "allowed workspace, in mm.",
        _schema(
            {
                "object": _CLOUD,
                "path": _string("File, absolute or relative to the workspace."),
                "overwrite": _flag("Replace an existing file."),
                "document": _DOCUMENT,
            },
            ("object", "path"),
        ),
    ),
    (
        "points_from_object",
        _points_from_object,
        True,
        "Put points on the surface of a part or mesh, with their normals.",
        _schema(
            {
                "object": _string("Internal name of the part or mesh."),
                "distance": {**_LENGTH, "description": "About the distance between the points."},
                **_NEW,
            },
            ("object", "distance"),
        ),
    ),
    (
        "points_get_info",
        _points_get_info,
        False,
        "Tell the size of a point cloud, the usual distance between its points, the noise on "
        "flat places, and how many points are invalid, doubled or stray.",
        _schema({"object": _CLOUD, "document": _DOCUMENT}, ("object",)),
    ),
    (
        "points_edit",
        _points_edit,
        True,
        "Take points away. crop keeps what is in a box or near an object; clean removes stray "
        "points and small groups in the air; thin keeps one point in each cube of distance.",
        _schema(
            {
                "object": _CLOUD,
                "operation": _choice(("crop", "clean", "thin"), "What to do."),
                "box_min": _triple("crop: lowest corner. Without it the box is open below."),
                "box_max": _triple("crop: highest corner. Without it the box is open above."),
                "near_object": _string("crop: a part, mesh or cloud instead of a box."),
                "within": {**_LENGTH, "description": "crop: distance to near_object."},
                "keep_outside": _flag("crop: keep the points outside instead."),
                "factor": {
                    "type": "number",
                    "minimum": 1.5,
                    "maximum": 100,
                    "description": "clean: points belong together up to this many times the usual "
                    "distance. Default 4.",
                },
                "group": {
                    "type": "integer",
                    "minimum": 2,
                    "maximum": 100_000,
                    "description": "clean: smaller groups are removed. Default 20.",
                },
                "distance": {**_LENGTH, "description": "thin: size of the cubes."},
                "as_copy": _flag("Make a new cloud and hide the old one."),
                **_NEW,
            },
            ("object", "operation"),
        ),
    ),
    (
        "points_merge",
        _points_merge,
        True,
        "Make one point cloud of several, where they are. Align them first. The old ones are "
        "hidden.",
        _schema(
            {
                "objects": {**_names("Internal names of the clouds."), "minItems": 2},
                "distance": {
                    **_LENGTH,
                    "description": "Keep one point in each cube of this size, where they overlap.",
                },
                **_NEW,
            },
            ("objects",),
        ),
    ),
    (
        "points_align",
        _points_align,
        True,
        "Move a point cloud to its place, without changing its shape: onto a part, mesh or other "
        "cloud (best fit of the surfaces), by pairs of points, or with its largest flat area on "
        "z = 0.",
        _schema(
            {
                "object": _CLOUD,
                "to_object": _string("Part, mesh or cloud that it should lie on."),
                "start": _choice(
                    ("search", "here"),
                    "to_object: try all main directions, which needs a scan of the whole part "
                    "(default), or start where the cloud is, for a part of it.",
                ),
                "overlap": {
                    "type": "number",
                    "minimum": 0.1,
                    "maximum": 1,
                    "description": "to_object: share of the cloud that to_object has too. "
                    "Default 0.9.",
                },
                "pairs": {
                    "type": "array",
                    "minItems": 3,
                    "maxItems": 100,
                    "items": _schema(
                        {
                            "from": _triple("Place on the cloud as it is now."),
                            "to": _triple("Where this place should be."),
                        },
                        ("from", "to"),
                    ),
                    "description": "Three or more places that are not on one line.",
                },
                "to_ground": _flag("Lay the largest flat area on z = 0, the rest above it."),
                "move_along": {**_names("Other clouds that make the same move."), "minItems": 1},
                **_COMMON,
            },
            ("object",),
        ),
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
