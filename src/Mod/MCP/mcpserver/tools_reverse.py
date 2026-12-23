# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tools that make a mesh, surfaces or a solid from a scan (ReverseEngineering workbench)."""

import math

import FreeCAD
import numpy
import Part

from mcpserver import guards, protocol
from mcpserver import shape_fitting as fitting
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_io import _module
from mcpserver.tools_part import (
    _ALLOW_CLEAR_REDO,
    _DOCUMENT,
    _LABEL,
    _LENGTH,
    _choice,
    _flag,
    _mutate,
    _schema,
    _string,
    _triple,
)
from mcpserver.tools_points import (
    _UNITS,
    _chosen,
    _Cloud,
    _facets,
    _moved,
    _normals,
    _read,
    _sampled,
    _surface_points,
    _to_triangles,
    _tree,
)

_MESH_POINTS = 80_000  # a mesh of 400 000 facets
_FINE_MESH_POINTS = 400_000  # half a minute
_SHAPE_POINTS = 60_000
_MAX_SHAPES = 60
_FAR = 1e5  # mm; further away numbers get too coarse for shapes


# ---------------------------------------------------------------------------
# Points of the scan


class _Scan:
    """The points of a cloud or mesh in the document, with the directions out of the body."""

    def __init__(self, arguments: dict, document, limit: int) -> None:
        self.source = get_object(document, arguments["object"])
        self.is_mesh = self.source.isDerivedFrom("Mesh::Feature")
        if self.is_mesh:
            corners = _facets(document, self.source, 0.1)
            area = numpy.linalg.norm(
                numpy.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0]), axis=1
            ).sum()
            step = math.sqrt(area / 2 / min(limit, 30_000))
            points, facet = _surface_points(corners, step, self.source.Name)
            normals = _normals(corners)[facet]
        elif self.source.isDerivedFrom("Points::Feature"):
            cloud = _read(self.source)
            cloud = cloud.of(numpy.isfinite(cloud.points).all(axis=1))
            placement = self.source.getGlobalPlacement()
            points = _moved(cloud.points, placement)
            normals = None
            if "Normal" in cloud.lists:
                turn = FreeCAD.Placement(FreeCAD.Vector(), placement.Rotation)
                normals = _moved(cloud.lists["Normal"], turn)
        else:
            raise GuardError(
                "INVALID_ARGUMENT", f"{self.source.Name} is neither a point cloud nor a mesh"
            )
        region = {key: arguments[key] for key in ("box_min", "box_max") if key in arguments}
        if region:
            chosen = _chosen({"operation": "crop", **region}, document, _Cloud(points), points)
            points = points[chosen]
            normals = None if normals is None else normals[chosen]
        if len(points) < 30:
            raise GuardError("EMPTY_CLOUD", f"Only {len(points)} points are left; 30 are needed")
        self.total = len(points)
        if len(points) > limit:
            keep = numpy.random.default_rng(1).choice(len(points), limit, replace=False)
            points = points[keep]
            normals = None if normals is None else normals[keep]
        # Shapes are made near the origin and the placement brings them to a far place.
        middle = points.mean(axis=0)
        self.shift = middle.round() if abs(middle).max() > _FAR else numpy.zeros(3)
        self.points = points - self.shift
        self.given = normals
        self.size = float(numpy.linalg.norm(numpy.ptp(self.points, axis=0)))
        self.tree = _tree(self.points)
        self.spacing = fitting.spacing_of(self.points, self.tree)
        if self.spacing <= 0:
            raise GuardError("DUPLICATE_POINTS", "Most points are doubled; thin the cloud first")
        self.across, self.noise = fitting.directions(self.points, self.tree)

    def outward(self):
        """Return the directions with the sign that looks out of the body."""
        if self.given is not None and numpy.isfinite(self.given).all():
            same = numpy.einsum("ij,ij->i", self.across, self.given)
            if self.is_mesh:
                return self.given
            if (abs(same) > 0.5).mean() > 0.8:
                return self.across * numpy.where(same < 0, -1, 1)[:, None]
        return fitting.oriented(self.points, self.across, self.tree)

    def tolerance(self, arguments: dict) -> float:
        if "tolerance" in arguments:
            return float(arguments["tolerance"])
        # The facets of a mesh lie beside the round shape that they stand for.
        return max(4 * self.noise, (1e-3 if self.is_mesh else 2e-4) * self.size)

    def place(self, obj) -> None:
        if self.shift.any():
            obj.Placement = FreeCAD.Placement(FreeCAD.Vector(*self.shift), FreeCAD.Rotation())

    def facts(self) -> dict:
        return {
            "source": self.source.Name,
            "points": self.total,
            "points_used": len(self.points),
            "spacing": round(self.spacing, 5),
            "noise": round(self.noise, 5),
        }


def _added(document, arguments: dict, type_name: str, name: str, label: str):
    obj = document.addObject(type_name, name)
    obj.Label = arguments.get("label") or label
    return obj


def _vectors(rows) -> list:
    return [FreeCAD.Vector(*row) for row in rows.tolist()]


def _kernel(points):
    kernel = _module("Points").Points()
    kernel.addPoints(_vectors(points))
    return kernel


def _rounded(values, digits: int = 4) -> list:
    return [round(float(value), digits) + 0.0 for value in values]


def _shape_corners(shape, deviation: float):
    nodes, triangles = shape.tessellate(deviation)
    nodes = numpy.array([(node.x, node.y, node.z) for node in nodes], dtype=float)
    return nodes[numpy.array(triangles, dtype=int).reshape(-1, 3)]


def _to_surface(points, corners, step: float):
    """Return the distance of each point to a surface given as triangles, and points all over it.

    It looks at the triangles next to the nearest points of the surface.
    """
    spread, facet = _surface_points(corners, step, "surface")
    middles = corners.mean(axis=1)
    places = numpy.concatenate([spread, middles, corners.reshape(-1, 3)])
    facet = numpy.concatenate(
        [facet, numpy.arange(len(corners)), numpy.repeat(numpy.arange(len(corners)), 3)]
    )
    _, near = _tree(places).query(points, k=min(6, len(places)), workers=-1)
    result = numpy.full(len(points), numpy.inf)
    for column in near.T:
        result = numpy.minimum(result, _to_triangles(points, corners[facet[column]]))
    return result, spread


def _fit_quality(scan: _Scan, shape, tolerance: float) -> dict:
    """Compare a shape with the scan, both ways."""
    points = _sampled(scan.points, 20_000)
    step = max(scan.spacing, scan.size / 300)
    corners = _shape_corners(shape, max(tolerance / 10, scan.size * 1e-5))
    away, places = _to_surface(points, corners, step)
    empty = scan.tree.query(places, workers=-1)[0] > max(4 * scan.spacing, 2 * tolerance)
    return {
        "mean_distance": round(float(away.mean()), 5),
        "largest_distance": round(float(away.max()), 5),
        "points_within_tolerance": f"{100 * float((away <= tolerance).mean()):.1f} %",
        "surface_without_points": f"{100 * float(empty.mean()):.1f} %",
    }


# ---------------------------------------------------------------------------
# Mesh


def _floor(scan: _Scan, normals):
    """Return points for the flat side on which the part stood, which no scanner sees.

    The outline of the lowest points tells what is inside, as a winding number in the plane.
    """
    points = scan.points
    level = float(numpy.percentile(points[:, 2], 0.1))
    ground = -float(scan.shift[2])
    if abs(level - ground) < 3 * scan.spacing:
        level = ground
    height = 4 * scan.spacing
    rim = (points[:, 2] < level + height) & (abs(normals[:, 2]) < 0.5)
    if rim.sum() < 10:
        raise GuardError(
            "NO_OUTLINE",
            "The sides of the part do not go down to the ground; leave out flat_bottom",
        )
    away = scan.tree.query(points[rim], k=min(9, len(points)), workers=-1)[0][:, -1]
    length = math.pi * away**2 / 8 / height
    edge, way = points[rim, :2], normals[rim, :2]
    step = scan.spacing
    low, high = edge.min(axis=0), edge.max(axis=0)
    step = max(step, math.sqrt(float(numpy.prod(high - low)) / 60_000))
    grid = [numpy.arange(start + step / 2, end, step) for start, end in zip(low, high)]
    places = numpy.stack(numpy.meshgrid(*grid), axis=-1).reshape(-1, 2)
    turns = numpy.empty(len(places))
    for start in range(0, len(places), 500):
        gap = edge[None] - places[start : start + 500, None]
        square = numpy.maximum(numpy.einsum("pej,pej->pe", gap, gap), (step / 2) ** 2)
        share = numpy.einsum("pej,ej->pe", gap, way) / square
        turns[start : start + 500] = (share * length).sum(axis=1) / (2 * math.pi)
    places = places[turns > 0.5]
    return numpy.c_[places, numpy.full(len(places), level)]


def _close(mesh) -> None:
    """Close the few places where the reconstruction left out a facet, or met its outer limits."""
    mesh.fillupHoles(20)
    if not mesh.isSolid():
        mesh.fillupHoles(500)
    if mesh.isSolid():
        return
    # Three points on one line are left, which FreeCAD does not fill.
    points, facets = mesh.Topology
    edges = numpy.array(facets)[:, [[0, 1], [1, 2], [2, 0]]].reshape(-1, 2)
    _, index, count = numpy.unique(
        numpy.sort(edges, axis=1), axis=0, return_index=True, return_counts=True
    )
    after = {first: second for first, second in edges[index[count == 1]].tolist()}
    for first in list(after):
        second = after.get(first)
        third = after.get(second)
        if third is not None and after.get(third) == first:
            mesh.addFacet(points[third], points[second], points[first])
            for place in (first, second, third):
                del after[place]


def _reverse_mesh(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    limit = _FINE_MESH_POINTS if "detail" in arguments else _MESH_POINTS
    scan = _Scan(arguments, document, limit)
    if scan.is_mesh:
        raise GuardError("INVALID_ARGUMENT", f"{scan.source.Name} is a mesh already")
    reverse = _module("ReverseEngineering")
    closed = arguments.get("closed", True)
    points, normals = scan.points, scan.outward()
    if arguments.get("flat_bottom", False):
        if not closed:
            raise GuardError("INVALID_ARGUMENT", "flat_bottom belongs to a closed mesh")
        floor = _floor(scan, normals)
        points = numpy.r_[points, floor]
        normals = numpy.r_[normals, numpy.tile((0.0, 0.0, -1.0), (len(floor), 1))]
    kernel, normals = _kernel(points), _vectors(normals)
    if closed:
        depth = arguments.get("detail")
        if depth is None:
            depth = math.ceil(math.log2(max(scan.size / scan.spacing, 2)))
            depth = min(9, max(5, depth))
        # One point in each part of the space keeps the edges; more of them even out much noise.
        samples = 1 + min(9.0, max(0.0, 10 * (scan.noise / scan.spacing - 0.3)))
        mesh = reverse.poissonReconstruction(
            Points=kernel, OctreeDepth=depth, SamplesPerNode=samples, Normals=normals
        )
    else:
        radius = float(arguments.get("bridge", 5 * scan.spacing))
        mesh = reverse.triangulate(Points=kernel, SearchRadius=radius, Normals=normals)
    if not mesh.CountFacets:
        raise GuardError("NO_MESH", "No mesh could be made of these points; check their spacing")
    mesh.harmonizeNormals()
    parts = mesh.countComponents()
    if parts > 1:
        mesh.removeComponents(max(10, mesh.CountFacets // 200))
    if closed and not mesh.isSolid():
        _close(mesh)
    if closed and mesh.Volume < 0:
        mesh.flipNormals()

    def change():
        obj = _added(document, arguments, "Mesh::Feature", "ScanMesh", f"{scan.source.Label} mesh")
        obj.Mesh = mesh
        scan.place(obj)
        scan.source.Visibility = False
        return obj

    obj, summary = _mutate(arguments, document, "reverse_mesh", change)
    mesh = obj.Mesh
    corners = _facets(document, obj, 0.1) - scan.shift
    away, places = _to_surface(_sampled(scan.points, 20_000), corners, scan.spacing)
    empty = scan.tree.query(places, workers=-1)[0] > 4 * scan.spacing
    box = mesh.BoundBox
    result = {
        "document": document.Name,
        "object": obj.Name,
        **scan.facts(),
        "facets": mesh.CountFacets,
        "separate_parts": mesh.countComponents(),
        "is_closed": mesh.isSolid(),
        "size": _rounded((box.XLength, box.YLength, box.ZLength)),
        "mean_distance": round(float(away.mean()), 5),
        "largest_distance": round(float(away.max()), 5),
        "surface_without_points": f"{100 * float(empty.mean()):.1f} %",
        "notes": [],
        "units": _UNITS,
        **summary,
    }
    if closed and not mesh.isSolid():
        result["notes"].append("The mesh is not closed everywhere; use mesh_repair")
    guessed = float(result["surface_without_points"][:-2]) > 2
    if closed and guessed and not arguments.get("flat_bottom", False):
        result["notes"].append(
            "A part of the surface was not scanned and is a guess. If the part stood on a table, "
            "lay the scan on the ground with points_align and use flat_bottom"
        )
    if mesh.isSolid():
        result["volume"] = round(mesh.Volume, 3)
    return result


# ---------------------------------------------------------------------------
# Shapes


def _find(scan: _Scan, arguments: dict) -> tuple[list, float]:
    limit = scan.tolerance(arguments)
    kinds = tuple(kind for kind in fitting.KINDS if kind in arguments.get("kinds", fitting.KINDS))
    least = int(arguments.get("min_points", max(40, len(scan.points) // 400)))
    normals = scan.given if scan.is_mesh else scan.across
    finder = fitting.Finder(scan.points, normals, limit, kinds, least)
    found = finder.search(arguments.get("max_shapes", _MAX_SHAPES))
    if not found:
        raise GuardError(
            "NO_SHAPES",
            "No plane, cylinder, sphere or cone was found. For a free form use reverse_mesh or "
            "reverse_fit_surface; for a coarse scan give a larger tolerance",
        )
    angle = math.radians(arguments.get("straighten", 0.5))
    if angle > 0:
        found = fitting.regular(found, scan.points, limit / 3, angle)
    return found, limit


def _extent(kind: str, shape, points):
    """Return the ends along the axis, and for round shapes how far around the points go (rad)."""
    axis = shape[3:6]
    offset = points - shape[:3]
    along = offset @ axis
    first, second = fitting._frame(axis)
    around = numpy.sort(numpy.arctan2(offset @ second, offset @ first))
    gap = max(numpy.diff(around).max(initial=0), around[0] + 2 * math.pi - around[-1])
    return float(along.min()), float(along.max()), 2 * math.pi - float(gap)


def _described(number: int, item, scan: _Scan, outward) -> dict:
    kind, shape, members = item
    points = scan.points[members]
    away, across = fitting.distance(kind, shape, points)
    shift = scan.shift
    result = {"shape": number, "kind": kind, "points": len(members)}
    if kind == "plane":
        sign = 1 if numpy.einsum("ij,ij->i", across, outward[members]).sum() >= 0 else -1
        normal = shape[:3] * sign
        middle = points.mean(axis=0)
        middle = middle - (middle @ shape[:3] - shape[3]) * shape[:3]
        result["normal"] = _rounded(normal, 5)
        result["point"] = _rounded(middle + shift)
        result["offset"] = round(float((middle + shift) @ normal), 4) + 0.0
    else:
        inside = numpy.einsum("ij,ij->i", across, outward[members]).sum() < 0
        if kind == "sphere":
            result["center"] = _rounded(shape[:3] + shift)
            result["radius"] = round(float(shape[3]), 4)
        else:
            low, high, turn = _extent(kind, shape, points)
            axis = shape[3:6]
            result["axis"] = _rounded(axis, 5)
            result["from"] = _rounded(shape[:3] + low * axis + shift)
            result["to"] = _rounded(shape[:3] + high * axis + shift)
            if kind == "cylinder":
                result["radius"] = round(float(shape[6]), 4)
            else:
                slope = math.tan(shape[6])
                result["radius_from"] = round(low * slope, 4)
                result["radius_to"] = round(high * slope, 4)
                result["angle"] = round(2 * math.degrees(shape[6]), 3)
            result["around"] = round(math.degrees(turn), 1)
        result["side"] = "inside, as a hole" if inside else "outside"
    result["deviation"] = round(float(numpy.sqrt(numpy.mean(away**2))), 5)
    return result


def _reverse_find_shapes(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    scan = _Scan(arguments, document, _SHAPE_POINTS)
    found, limit = _find(scan, arguments)
    outward = scan.outward()
    used = sum(len(members) for _, _, members in found)
    shapes = [_described(index + 1, item, scan, outward) for index, item in enumerate(found)]
    rounds = _rounds(found, scan, limit)
    for index, (first, second) in rounds.items():
        shapes[index]["rounds_edge_between"] = [first + 1, second + 1]
    return {
        "document": document.Name,
        **scan.facts(),
        "tolerance": round(limit, 5),
        "shapes": shapes,
        "points_without_shape": f"{100 * (1 - used / len(scan.points)):.1f} %",
        "units": _UNITS,
    }


def _rounds(found, scan: _Scan, limit: float) -> dict:
    """Return the cylinders that round the edge of two planes, with these planes."""
    result = {}
    for index, (kind, shape, members) in enumerate(found):
        if kind != "cylinder":
            continue
        if _extent(kind, shape, scan.points[members])[2] > math.radians(185):
            continue
        touching = []
        for other, (other_kind, plane, _) in enumerate(found):
            if other_kind != "plane" or abs(plane[:3] @ shape[3:6]) > 0.02:
                continue
            gap = abs(abs(shape[:3] @ plane[:3] - plane[3]) - shape[6])
            if gap < max(4 * limit, 0.06 * shape[6]):
                touching.append((gap, other))
        touching.sort()
        for _, second in touching[1:]:
            first = touching[0][1]
            if abs(found[first][1][:3] @ found[second][1][:3]) < 0.99:
                result[index] = first, second
                break
    return result


def _face(kind: str, shape, points, margin: float):
    """Make the face of a shape a little larger than its points."""
    if kind == "sphere":
        return Part.makeSphere(shape[3], FreeCAD.Vector(*shape[:3])).Faces[0]
    if kind == "plane":
        normal = shape[:3]
        first, second = fitting._frame(normal)
        base = normal * shape[3]
        flat = numpy.c_[points @ first, points @ second]
        (x0, y0), (x1, y1) = flat.min(axis=0) - margin, flat.max(axis=0) + margin
        flat = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
        corners = [base + x * first + y * second for x, y in flat]
        return Part.Face(Part.makePolygon([FreeCAD.Vector(*c) for c in corners + corners[:1]]))
    along = (points - shape[:3]) @ shape[3:6]
    low, high = float(along.min()) - margin, float(along.max()) + margin
    axis = FreeCAD.Vector(*shape[3:6])
    if kind == "cylinder":
        base = FreeCAD.Vector(*(shape[:3] + low * shape[3:6]))
        body = Part.makeCylinder(shape[6], high - low, base, axis)
    else:
        low = max(low, 0.0)
        slope = math.tan(shape[6])
        base = FreeCAD.Vector(*(shape[:3] + low * shape[3:6]))
        body = Part.makeCone(low * slope, high * slope, high - low, base, axis)
    return next(face for face in body.Faces if not isinstance(face.Surface, Part.Plane))


def _outlines(flat) -> list:
    """Return the outline of points in a plane and those of the holes between them."""
    spatial = _module("scipy.spatial")
    corners = spatial.Delaunay(flat).simplices
    sides = numpy.linalg.norm(flat[corners] - flat[numpy.roll(corners, 1, axis=1)], axis=2)
    spacing = float(numpy.median(sides))
    corners = corners[sides.max(axis=1) < 4 * spacing]
    edges = numpy.sort(corners[:, [[0, 1], [1, 2], [2, 0]]].reshape(-1, 2), axis=1)
    edges, count = numpy.unique(edges, axis=0, return_counts=True)
    after = {}
    for first, second in edges[count == 1].tolist():
        after.setdefault(first, []).append(second)
        after.setdefault(second, []).append(first)
    loops = []
    while after:
        loop = [next(iter(after))]
        while after.get(loop[-1]):
            following = after[loop[-1]].pop()
            after[following].remove(loop[-1])
            loop.append(following)
        for place in loop:
            if not after.get(place, True):
                del after[place]
        if len(loop) > 8:
            loops.append(_simplified(flat[loop[:-1]], spacing))
    return [loop for loop in loops if len(loop) > 2]


def _simplified(loop, limit: float) -> list:
    """Leave out the corners of a closed outline that are less than ``limit`` beside it."""
    far = int(numpy.argmax(numpy.linalg.norm(loop - loop[0], axis=1)))
    loop = numpy.concatenate([loop, loop[:1]])
    kept, open_parts = {0, far}, [(0, far), (far, len(loop) - 1)]
    while open_parts:
        start, end = open_parts.pop()
        if end - start < 2:
            continue
        way = loop[end] - loop[start]
        rest = loop[start + 1 : end] - loop[start]
        share = numpy.clip(rest @ way / max(way @ way, 1e-12), 0, 1)
        away = numpy.linalg.norm(rest - share[:, None] * way, axis=1)
        index = int(numpy.argmax(away))
        if away[index] > limit:
            middle = start + 1 + index
            kept.add(middle)
            open_parts += [(start, middle), (middle, end)]
    return [loop[index] for index in sorted(kept)]


def _limited_face(kind: str, shape, points, margin: float):
    """Make the face of a shape only as large as its points, for showing it."""
    if kind == "sphere":
        return _face(kind, shape, points, 0)
    if kind == "plane":
        first, second = fitting._frame(shape[:3])
        points = _sampled(points, 5000)
        flat = numpy.c_[points @ first, points @ second]
        wires = []
        for loop in _outlines(flat):
            corners = [shape[:3] * shape[3] + x * first + y * second for x, y in loop]
            wires.append(Part.makePolygon([FreeCAD.Vector(*c) for c in corners + corners[:1]]))
        try:
            face = Part.makeFace(wires, "Part::FaceMakerBullseye")
            if face.isValid() and face.Faces:
                return face
        except Part.OCCError:
            pass  # an outline that touches itself
        return _face(kind, shape, points, 0)
    return _face(kind, shape, points, 0)


def _reverse_make_faces(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    scan = _Scan(arguments, document, _SHAPE_POINTS)
    found, limit = _find(scan, arguments)
    wanted = arguments.get("shapes") or list(range(1, len(found) + 1))
    if max(wanted) > len(found):
        raise GuardError(
            "INVALID_ARGUMENT",
            f"There are {len(found)} shapes; give the same arguments as to reverse_find_shapes",
        )
    outward = scan.outward()

    def change():
        label = f"{scan.source.Label} faces"
        group = _added(document, arguments, "App::DocumentObjectGroup", "ScanFaces", label)
        made = []
        for number in dict.fromkeys(wanted):
            kind, shape, members = found[number - 1]
            obj = document.addObject("Part::Feature", kind.capitalize())
            obj.Label = f"{kind.capitalize()} {number}"
            obj.Shape = _limited_face(kind, shape, scan.points[members], limit)
            scan.place(obj)
            group.addObject(obj)
            made.append((number, obj))
        return group, made

    (group, made), summary = _mutate(arguments, document, "reverse_make_faces", change)
    return {
        "document": document.Name,
        "object": group.Name,
        "faces": [
            {"object": obj.Name, **_described(number, found[number - 1], scan, outward)}
            for number, obj in made
        ],
        "units": _UNITS,
        **summary,
    }


# ---------------------------------------------------------------------------
# Solid


def _cells(found, scan: _Scan, margin: float) -> list:
    """Cut the space around the scan with all shapes."""
    low = scan.points.min(axis=0) - 0.1 * scan.size
    high = scan.points.max(axis=0) + 0.1 * scan.size
    box = Part.makeBox(*(high - low).tolist(), FreeCAD.Vector(*low))
    faces = [_face(kind, shape, scan.points[members], margin) for kind, shape, members in found]
    pieces, _ = box.generalFuse(faces, 0.0)
    return pieces.Solids


def _united(cells: list):
    solid = cells[0].multiFuse(cells[1:]) if len(cells) > 1 else cells[0].copy()
    return solid.removeSplitter()


def _caps(found, scan: _Scan, limit: float) -> list:
    """Return planes where the scan ends without a side, as below a part on a table."""
    used = numpy.concatenate([members for _, _, members in found])
    points = scan.points[used]
    ways = []
    for kind, shape, _ in found:
        way = shape[:3] if kind == "plane" else shape[3:6]
        if kind != "sphere" and len(ways) < 3 and all(abs(way @ known) < 0.99 for known in ways):
            ways.append(way)
    result = []
    for way in ways:
        along = points @ way
        planes = [
            (shape[3] * numpy.sign(shape[:3] @ way), len(members))
            for kind, shape, members in found
            if kind == "plane" and abs(shape[:3] @ way) > 0.9999
        ]
        for sign in (-1, 1):
            end = sign * float((sign * along).max())
            near = max(3 * scan.spacing, 3 * limit)
            last = abs(along - end) < near
            if numpy.median(abs(scan.across[used[last]] @ way)) > 0.7:
                continue  # a round side closes the body there
            if any(abs(place - end) < near for place, _ in planes):
                continue
            # A part on the ground ends there and not at its lowest point.
            ground = -float(scan.shift @ way)
            if abs(way).max() > 1 - 1e-9 and abs(end - ground) < near:
                end = ground
            result.append(("plane", numpy.r_[way, end], used))
    return result


def _parted(found, scan: _Scan, outward, margin: float, limit: float):
    """Return the parts of the space that belong to the body."""
    cells = _cells(found, scan, margin)
    borders = {}
    for index, cell in enumerate(cells):
        for face in cell.Faces:
            if face.Orientation == "Internal":
                continue  # a face that ends inside the cell
            known = borders.setdefault(face.hashCode(), [])
            for other in known:
                if other[0].isSame(face):
                    other[1].append(index)
                    break
            else:
                known.append((face, [index]))
    sides, plain, outside = [], [], set()
    for face, owners in (border for known in borders.values() for border in known):
        if len(owners) == 1:
            outside.add(owners[0])
            continue
        first, second = owners[:2]
        corners = _shape_corners(face, max(limit, scan.size * 1e-4))
        if not len(corners):
            plain.append((first, second, face.Area))
            continue
        step = max(scan.spacing, math.sqrt(face.Area) / 25)
        places, facet = _surface_points(corners, step, "face")
        if not len(places):
            places, facet = corners.mean(axis=1), numpy.arange(len(corners))
        across = _normals(corners)[facet]
        away, near = scan.tree.query(places, workers=-1)
        same = numpy.einsum("ij,ij->i", across, outward[near])
        gap = abs(numpy.einsum("ij,ij->i", across, places - scan.points[near]))
        good = (away < max(3 * scan.spacing, limit)) & (gap < 2 * limit) & (abs(same) > 0.8)
        part = face.Area / len(places)
        ahead, behind = float((good & (same > 0)).sum()), float((good & (same < 0)).sum())
        sides.append((first, second, part * ahead))
        sides.append((second, first, part * behind))
        plain.append((first, second, part * (len(places) - ahead - behind)))
    return [cells[index] for index in fitting.inside(len(cells), sides, plain, outside)]


def _with_rounds(solid, rounds: dict, found, scan: _Scan, limit: float):
    """Round the edges again that were left sharp while the solid was made."""
    left = []
    for index, (first, second) in rounds.items():
        cylinder, one, two = found[index][1], found[first][1], found[second][1]
        radius = float(cylinder[6])
        members = scan.points[found[index][2]]
        middle = members.mean(axis=0)
        edges = []
        for edge in solid.Edges:
            if not isinstance(edge.Curve, (Part.Line, Part.LineSegment)):
                continue
            center = numpy.array(edge.CenterOfMass)
            way = numpy.array(edge.tangentAt(edge.FirstParameter))
            if abs(way @ cylinder[3:6]) < 0.999:
                continue
            if max(abs(center @ plane[:3] - plane[3]) for plane in (one, two)) > limit:
                continue
            half = edge.Length / 2 + limit
            if abs((middle - center) @ way) < half:
                edges.append(edge)
        try:
            rounded = solid.makeFillet(radius, edges) if edges else None
        except Part.OCCError:
            rounded = None
        if rounded is None or not rounded.isValid() or not rounded.Solids:
            left.append(index + 1)
            continue
        solid = rounded
    return solid, left


def _reverse_solid(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    scan = _Scan(arguments, document, _SHAPE_POINTS)
    found, limit = _find(scan, arguments)
    outward = scan.outward()
    grid = arguments.get("round_to", 0)
    if grid:
        found = [_on_grid(item, grid, 1.5 * limit) for item in found]
    rounds = _rounds(found, scan, limit)
    sides = [item for index, item in enumerate(found) if index not in rounds]
    caps = _caps(found, scan, limit)
    best = None
    # Short faces make few cells; long ones also close what was not scanned.
    short = 0.03 * scan.size + max((found[index][1][6] for index in rounds), default=0)
    for margin in (short, scan.size):
        try:
            cells = _parted(sides + caps, scan, outward, margin, limit)
            solid = _united(cells) if cells else None
        except Part.OCCError:
            continue  # the faces could not be cut with each other
        if solid is None or not solid.Solids or not solid.isValid():
            continue
        quality = _fit_quality(scan, solid, 2 * limit)
        score = float(quality["points_within_tolerance"][:-2])
        if best is None or score > best[0] + 1:
            best = score, solid
        if score > 98:
            break
    if best is None:
        raise GuardError(
            "NOT_CLOSED",
            "The shapes that were found do not enclose a body. Look at them with "
            "reverse_find_shapes: a side may be missing in the scan, or be a free form",
        )
    solid = best[1]
    solid, left_sharp = _with_rounds(solid, rounds, found, scan, limit)
    if len(solid.Solids) == 1:
        solid = solid.Solids[0]

    def change():
        label = f"{scan.source.Label} solid"
        obj = _added(document, arguments, "Part::Feature", "ScanSolid", label)
        obj.Shape = solid
        scan.place(obj)
        scan.source.Visibility = False
        return obj

    obj, summary = _mutate(arguments, document, "reverse_solid", change)
    box = solid.BoundBox
    result = {
        "document": document.Name,
        "object": obj.Name,
        **scan.facts(),
        "tolerance": round(limit, 5),
        "solids": len(solid.Solids),
        "faces": len(solid.Faces),
        "is_valid": solid.isValid(),
        "volume": round(solid.Volume, 3),
        "size": _rounded((box.XLength, box.YLength, box.ZLength)),
        **_fit_quality(scan, solid, 2 * limit),
        "shapes": [_described(i + 1, item, scan, outward) for i, item in enumerate(found)],
        "rounded_edges": len(rounds) - len(left_sharp),
        "notes": [],
        "units": _UNITS,
        **summary,
    }
    if left_sharp:
        result["notes"].append(f"The rounds of the shapes {left_sharp} were left sharp")
    if float(result["surface_without_points"][:-2]) > 2:
        result["notes"].append(
            "A part of the surface has no points: what was not scanned was closed with flat sides "
            "where the scan ends. Measure there and correct it"
        )
    if float(result["points_within_tolerance"][:-2]) < 90:
        result["notes"].append("Many points are not on the solid: compare both before using it")
    return result


def _on_grid(item, grid: float, limit: float):
    """Round sizes and places along the axes, where that stays within the limit."""
    kind, shape, members = item
    shape = shape.copy()

    def near(value):
        rounded = round(value / grid) * grid
        return rounded if abs(rounded - value) <= limit else value

    if kind == "plane":
        if abs(shape[:3]).max() > 1 - 1e-9:
            shape[3] = near(shape[3])
    elif kind != "cone":
        shape[-1] = near(shape[-1])
        if kind == "sphere" or abs(shape[3:6]).max() > 1 - 1e-9:
            free = numpy.ones(3) if kind == "sphere" else 1 - abs(shape[3:6]).round()
            for index in numpy.flatnonzero(free):
                shape[index] = near(shape[index])
    return kind, shape, members


# ---------------------------------------------------------------------------
# Free forms


def _reverse_fit_surface(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    scan = _Scan(arguments, document, _SHAPE_POINTS)
    reverse = _module("ReverseEngineering")
    points = _sampled(scan.points, 15_000)
    limit = scan.tolerance(arguments)
    middle = points.mean(axis=0)
    ways = numpy.linalg.svd(points - middle, full_matrices=False)[2]
    if numpy.linalg.det(ways) < 0:
        ways[2] *= -1
    flat = (points - middle) @ ways[:2].T
    height = (points - middle) @ ways[2]
    # Two points above each other at different heights belong to a surface that turns over.
    near = _tree(flat).query(flat, k=8, workers=-1)[1]
    step = numpy.ptp(height[near], axis=1)
    if numpy.percentile(step, 95) > max(0.3 * numpy.ptp(height), 12 * limit):
        raise GuardError(
            "FOLDED",
            "Seen from no side do these points form a single surface. Give one side of the part "
            "with box_min and box_max, or use reverse_mesh",
        )
    kernel = _kernel(points)
    directions = tuple(FreeCAD.Vector(*way) for way in ways[:2])
    factor = 1 + arguments.get("extend", 0) / 100
    most = min(30, int(math.sqrt(len(points) / 4)))
    if most < 4:
        raise GuardError("TOO_FEW_POINTS", "A surface needs at least 64 points")
    counts = [count for count in (4, 6, 9, 13, 18, 24, 30) if count <= most]
    if "poles" in arguments:
        if arguments["poles"] > most:
            raise GuardError("TOO_FEW_POINTS", f"These points carry at most {most} poles a side")
        counts = [arguments["poles"]]
    best = None
    for count in counts:
        try:
            surface = reverse.approxSurface(
                Points=kernel,
                NbUPoles=count,
                NbVPoles=count,
                Weight=arguments.get("smoothing", 0.01),
                PatchFactor=factor,
                UVDirs=directions,
            )
        except RuntimeError:
            continue
        face = surface.toShape()
        if not face.isValid():
            continue
        quality = _fit_quality(scan, face, limit)
        share = float(quality["points_within_tolerance"][:-2])
        if best is None or share > best[0] + 0.5:
            best = share, face, quality, count
        if share > 98:
            break
    if best is None:
        raise GuardError("NO_SURFACE", "No surface could be laid through these points")
    _, face, quality, count = best

    def change():
        obj = _added(
            document, arguments, "Part::Feature", "ScanSurface", f"{scan.source.Label} surface"
        )
        obj.Shape = face
        scan.place(obj)
        return obj

    obj, summary = _mutate(arguments, document, "reverse_fit_surface", change)
    return {
        "document": document.Name,
        "object": obj.Name,
        **scan.facts(),
        "tolerance": round(limit, 5),
        "poles": [count, count],
        "area": round(face.Area, 3),
        **quality,
        "units": _UNITS,
        **summary,
    }


def _in_order(points):
    """Return the points along the line that they form."""
    sparse = _module("scipy.sparse")
    graphs = _module("scipy.sparse.csgraph")
    count = len(points)
    away, near = _tree(points).query(points, k=min(12, count), workers=-1)
    rows = numpy.repeat(numpy.arange(count), near.shape[1] - 1)
    length = away[:, 1:].ravel() + 1e-9
    graph = sparse.coo_matrix((length, (rows, near[:, 1:].ravel())), shape=(count, count)).tocsr()
    tree = graphs.minimum_spanning_tree(graph)
    if graphs.connected_components(tree, directed=False)[0] > 1:
        raise GuardError("NOT_ONE_LINE", "The points form several lines; crop to one of them")
    start = int(numpy.argmax(graphs.dijkstra(tree, directed=False, indices=0)))
    return points[numpy.argsort(graphs.dijkstra(tree, directed=False, indices=start))]


def _reverse_fit_curve(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    if ("object" in arguments) == ("points" in arguments):
        raise GuardError("INVALID_ARGUMENT", "Give either object or points")
    label = "Curve"
    if "object" in arguments:
        source = get_object(document, arguments["object"])
        if not source.isDerivedFrom("Points::Feature"):
            raise GuardError("INVALID_ARGUMENT", f"{source.Name} is not a point cloud")
        points = _moved(_read(source).points, source.getGlobalPlacement())
        points = points[numpy.isfinite(points).all(axis=1)]
        label = f"{source.Label} curve"
        if len(points) > 20_000:
            raise GuardError("TOO_LARGE", "A line has at most 20000 points; thin or crop the cloud")
    else:
        points = numpy.array(arguments["points"], dtype=float)
    kind = arguments.get("kind", "spline")
    closed = arguments.get("closed", False)
    points = points[numpy.r_[True, numpy.linalg.norm(numpy.diff(points, axis=0), axis=1) > 1e-7]]
    if len(points) < {"line": 2, "circle": 3, "spline": 4}[kind]:
        raise GuardError("TOO_FEW_POINTS", f"{len(points)} different points do not make a {kind}")
    if arguments.get("sort", "object" in arguments) and kind == "spline":
        points = _in_order(points)
    limit = float(arguments.get("tolerance", 0.01))
    middle = points.mean(axis=0)
    ways = numpy.linalg.svd(points - middle, full_matrices=False)[2]
    if kind == "line":
        along = (points - middle) @ ways[0]
        ends = middle + along.min() * ways[0], middle + along.max() * ways[0]
        edge = Part.makeLine(*(FreeCAD.Vector(*end) for end in ends))
        facts = {"length": round(edge.Length, 5), "direction": _rounded(ways[0], 5)}
    elif kind == "circle":
        edge, facts = _circle(points, middle, ways, closed)
    else:
        try:
            curve = _module("ReverseEngineering").approxCurve(
                Points=[tuple(point) for point in points.tolist()], Closed=closed, Tolerance=limit
            )
        except RuntimeError as error:
            raise GuardError("NO_CURVE", f"No curve could be laid: {error}") from error
        edge = curve.toShape()
        facts = {"poles": curve.NbPoles, "degree": curve.Degree, "length": round(edge.Length, 5)}
    sample = _sampled(points, 500)
    away = [edge.distToShape(Part.Vertex(*point))[0] for point in sample.tolist()]

    def change():
        obj = _added(document, arguments, "Part::Feature", "ScanCurve", label)
        obj.Shape = edge
        return obj

    obj, summary = _mutate(arguments, document, "reverse_fit_curve", change)
    return {
        "document": document.Name,
        "object": obj.Name,
        "kind": kind,
        "points": len(points),
        **facts,
        "is_closed": edge.isClosed(),
        "mean_distance": round(float(numpy.mean(away)), 5),
        "largest_distance": round(float(max(away)), 5),
        "units": _UNITS,
        **summary,
    }


def _circle(points, middle, ways, closed: bool) -> tuple:
    flat = (points - middle) @ ways[:2].T
    if numpy.ptp(flat[:, 1]) < 1e-6 * numpy.ptp(flat[:, 0]):
        raise GuardError("NO_CURVE", "The points lie on a straight line, not on a circle")
    matrix = numpy.c_[2 * flat, numpy.ones(len(flat))]
    x, y, rest = numpy.linalg.lstsq(matrix, (flat**2).sum(axis=1), rcond=None)[0]
    radius = math.sqrt(rest + x * x + y * y)
    solution = _module("scipy.optimize").least_squares(
        lambda v: numpy.hypot(flat[:, 0] - v[0], flat[:, 1] - v[1]) - v[2], (x, y, radius)
    )
    x, y, radius = solution.x
    center = middle + x * ways[0] + y * ways[1]
    normal = numpy.cross(ways[0], ways[1])
    rows = numpy.c_[ways[0], ways[1], normal, center]
    frame = FreeCAD.Matrix(*rows.ravel().tolist(), 0, 0, 0, 1)
    edge = Part.makeCircle(radius)
    turn = 2 * math.pi
    if not closed:
        around = numpy.sort(numpy.arctan2(flat[:, 1] - y, flat[:, 0] - x))
        gaps = numpy.diff(numpy.r_[around, around[0] + 2 * math.pi])
        widest = int(numpy.argmax(gaps))
        # A gap much wider than the others is where the arc is open.
        if gaps[widest] > max(0.2, 4 * numpy.median(gaps)):
            start = math.degrees(around[(widest + 1) % len(around)])
            turn = 2 * math.pi - gaps[widest]
            edge = Part.makeCircle(
                radius, FreeCAD.Vector(), FreeCAD.Vector(0, 0, 1), start, start + math.degrees(turn)
            )
    edge.Placement = FreeCAD.Placement(frame)
    return edge, {
        "radius": round(float(radius), 5),
        "center": _rounded(center),
        "axis": _rounded(normal, 5),
        "around": round(math.degrees(turn), 2),
    }


# ---------------------------------------------------------------------------
# Registration

_COMMON = {"document": _DOCUMENT, "allow_clear_redo": _ALLOW_CLEAR_REDO}
_NEW = {"label": _LABEL, **_COMMON}
_SCAN = {
    "object": _string("Internal name of the point cloud, or of a mesh."),
    "box_min": _triple("Use only the points above this corner."),
    "box_max": _triple("Use only the points below this corner."),
}
_TOLERANCE = {
    **_LENGTH,
    "description": "How far points may lie from the result. Default: from the noise of the scan.",
}
_SEARCH = {
    **_SCAN,
    "tolerance": _TOLERANCE,
    "kinds": {
        "type": "array",
        "items": {"type": "string", "enum": list(fitting.KINDS)},
        "minItems": 1,
        "description": "Search only for these.",
    },
    "min_points": {
        "type": "integer",
        "minimum": 20,
        "description": "Smallest number of used points in a shape. Default: 1 in 400.",
    },
    "max_shapes": {"type": "integer", "minimum": 1, "maximum": _MAX_SHAPES},
    "straighten": {
        "type": "number",
        "minimum": 0,
        "maximum": 5,
        "description": "Directions that differ by less than this angle from parallel or square "
        "to the axes or to each other become so. Default 0.5; 0 keeps them as measured.",
    },
}

_TOOLS = (
    (
        "reverse_mesh",
        _reverse_mesh,
        True,
        "Make a mesh from a point cloud: by default a closed one, which also closes gaps of the "
        "scan and smooths its noise; with closed false an open one through the points. For 3D "
        "printing, or for free forms.",
        _schema(
            {
                "object": _string("Internal name of the point cloud."),
                "closed": _flag("Make a closed body. False for one side of a part.", True),
                "detail": {
                    "type": "integer",
                    "minimum": 4,
                    "maximum": 10,
                    "description": "closed: one more halves the smallest detail and makes four "
                    "times the facets. Default: from the distance of the points, of which 80000 "
                    "are used; with detail 400000 are, which can take half a minute.",
                },
                "flat_bottom": _flag(
                    "closed: the part stood on z = 0 or its lowest points, where no point could be "
                    "measured; close it flat there."
                ),
                "bridge": {
                    **_LENGTH,
                    "description": "open: longest side of a facet. Default 5 times the spacing.",
                },
                "box_min": _SCAN["box_min"],
                "box_max": _SCAN["box_max"],
                **_NEW,
            },
            ("object",),
        ),
    ),
    (
        "reverse_find_shapes",
        _reverse_find_shapes,
        False,
        "Find the planes, cylinders, spheres and cones in a scan and measure them: places, "
        "directions, radii, holes or outside, and rounded edges. With these numbers a part can "
        "be built new with sketches; reverse_solid builds a plain one at once.",
        _schema({**_SEARCH, "document": _DOCUMENT}, ("object",)),
    ),
    (
        "reverse_make_faces",
        _reverse_make_faces,
        True,
        "Make a face for each shape that reverse_find_shapes finds, to see them on the scan or "
        "to use them as references. Give the same arguments as there.",
        _schema(
            {
                **_SEARCH,
                "shapes": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 1},
                    "minItems": 1,
                    "description": "Numbers of the shapes. Default: all.",
                },
                **_NEW,
            },
            ("object",),
        ),
    ),
    (
        "reverse_solid",
        _reverse_solid,
        True,
        "Make an exact solid from a scan of a machined part: finds its flat, round, conical and "
        "spherical sides and joins them with sharp or rounded edges. Not for free forms. The "
        "answer compares both; the mean distance should be near the noise.",
        _schema(
            {
                **_SEARCH,
                "round_to": {
                    **_LENGTH,
                    "description": "Round radii and places along the axes to steps of this, as "
                    "0.1 or 0.5, where the scan allows it. Lay the scan straight first.",
                },
                **_NEW,
            },
            ("object",),
        ),
    ),
    (
        "reverse_fit_surface",
        _reverse_fit_surface,
        True,
        "Lay one smooth free form surface through the points of one side of a part. It has four "
        "sides and can go beyond the points; cut it afterwards.",
        _schema(
            {
                **_SCAN,
                "tolerance": _TOLERANCE,
                "poles": {
                    "type": "integer",
                    "minimum": 4,
                    "maximum": 30,
                    "description": "Control points in each direction. Default: as many as needed.",
                },
                "smoothing": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "maximum": 1,
                    "description": "More makes it smoother and less near. Default 0.01.",
                },
                "extend": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 50,
                    "description": "Make it larger by this many percent.",
                },
                **_NEW,
            },
            ("object",),
        ),
    ),
    (
        "reverse_fit_curve",
        _reverse_fit_curve,
        True,
        "Lay a smooth curve, a line or a circle through measured points.",
        _schema(
            {
                "object": _string("Internal name of a cloud whose points form one line."),
                "points": {
                    "type": "array",
                    "items": _triple("Point."),
                    "minItems": 2,
                    "maxItems": 5000,
                    "description": "Instead of object: the points.",
                },
                "kind": _choice(("spline", "line", "circle"), "Default spline."),
                "closed": _flag("Close the curve, or make a full circle of an arc."),
                "sort": {
                    "type": "boolean",
                    "description": "Bring the points in order along the line first. Default: true "
                    "for a cloud, false for points.",
                },
                "tolerance": {
                    **_LENGTH,
                    "description": "How near the spline goes to the points. Default 0.01; for a "
                    "scan about its noise.",
                },
                **_NEW,
            }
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
