# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tools that compare a made part with its design (Inspection workbench)."""

import csv
import math
import time

import FreeCAD
import numpy

from mcpserver import guards, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_io import _mesh_of, _module, _publish, _resolved_shape
from mcpserver.tools_part import (
    _ALLOW_CLEAR_REDO,
    _DOCUMENT,
    _LABEL,
    _LENGTH,
    _flag,
    _mutate,
    _schema,
    _string,
    _triple,
)
from mcpserver.tools_points import (
    _UNITS,
    _areas,
    _array,
    _Cloud,
    _facets,
    _moved,
    _new_object,
    _normals,
    _read,
    _spacing,
    _surface_points,
    _to_triangles,
    _tree,
)

_NOT_MEASURED = 1e30  # FreeCAD gives the largest float to points beyond the search radius
_MOST_SECONDS = 40.0
_SPREAD_POINTS = 30_000
_MAX_RAYS = 30_000
_MOST_FACES = 40


# ---------------------------------------------------------------------------
# Geometry


def _measurable(document, name: str):
    """Return an object that FreeCAD can inspect."""
    obj = get_object(document, name)
    if any(map(obj.isDerivedFrom, ("Points::Feature", "Mesh::Feature"))):
        return obj
    if obj.isDerivedFrom("Part::Feature"):
        if obj.Shape.isNull() or not obj.Shape.Faces:
            raise GuardError("NULL_SHAPE", f"{obj.Name} has no faces")
        return obj
    raise GuardError(
        "INVALID_ARGUMENT",
        f"{obj.Name} is not a part, a mesh or a point cloud; name the parts in it one by one",
        {"contains": [child.Name for child in obj.OutList][:50]},
    )


def _is_part(obj) -> bool:
    return obj.isDerivedFrom("Part::Feature")


def _is_cloud(obj) -> bool:
    return obj.isDerivedFrom("Points::Feature")


def _reach(points) -> float:
    """Return the distance of scanned points, also if they lie close only along lines."""
    if len(points) < 9:
        return _spacing(points)
    sample = points[:: max(1, len(points) // 20_000)]
    distances = _tree(points).query(sample, k=9, workers=-1)[0][:, 8]
    return float(numpy.median(distances)) / math.sqrt(2)  # as on a square grid


def _longest_edges(corners):
    return numpy.linalg.norm(corners - numpy.roll(corners, 1, axis=1), axis=2).max(axis=1)


def _positions(document, obj):
    """Return the points that FreeCAD measures of ``obj``, their weights and their spacing.

    The vertices of a mesh lie close together where it is curved. Each counts as much as the
    surface around it.
    """
    if _is_cloud(obj):
        points = _moved(_read(obj).points, obj.getGlobalPlacement())
        return points, numpy.ones(len(points)), None
    nodes, facets = _mesh_of(document, obj, 0.1, 10.0).Topology
    points, facets = _array(nodes), numpy.array(facets)
    weights = numpy.zeros(len(points))
    corners = points[facets]
    areas = _areas(corners)
    for corner in facets.T:
        numpy.add.at(weights, corner, areas / 3)
    spacing = (_longest_edges(corners) * areas).sum() / max(areas.sum(), 1e-30)
    return points, weights, float(spacing)


class _Surface:
    """The triangles of the design, and the face that each belongs to."""

    def __init__(self, document, objects: list, deviation: float) -> None:
        corners, owners = [], []
        self.names = []  # of the faces
        for obj in objects:
            if _is_cloud(obj):
                continue
            if not _is_part(obj):
                corners.append(_facets(document, obj, deviation))
                owners.append(numpy.full(len(corners[-1]), -1))
                continue
            # A copy: meshing replaces the triangulation of the shape it is given.
            shape = _resolved_shape(document, obj.Name).shape.copy()
            mesh = _module("MeshPart").meshFromShape(
                Shape=shape,
                LinearDeflection=deviation,
                AngularDeflection=math.radians(10),
                Relative=False,
                Segments=True,
            )
            nodes, facets = mesh.Topology
            triangles = _array(nodes)[numpy.array(facets)]
            prefix = f"{obj.Name}:" if len(objects) > 1 else ""
            for number in range(mesh.countSegments()):
                facets = mesh.getSegment(number)
                corners.append(triangles[facets])
                owners.append(numpy.full(len(facets), len(self.names)))
                self.names.append(f"{prefix}Face{number + 1}")
        self.corners = numpy.concatenate(corners) if corners else numpy.zeros((0, 3, 3))
        self.owners = numpy.concatenate(owners) if owners else numpy.zeros(0, dtype=int)
        sound = _areas(self.corners) > 0
        self.corners, self.owners = self.corners[sound], self.owners[sound]
        self.normals = _normals(self.corners)
        self._places = None

    def nearest(self, points):
        """Return the triangle nearest to each point, and how far it is."""
        if self._places is None:
            step = math.sqrt(_areas(self.corners).sum() / 60_000)
            spread, facet = _surface_points(self.corners, step, "surface")
            every = numpy.arange(len(self.corners))
            self._places = _tree(
                numpy.concatenate(
                    [spread, self.corners.mean(axis=1), self.corners.reshape(-1, 3)]
                )
            ), numpy.concatenate([facet, every, numpy.repeat(every, 3)])
        tree, facets = self._places
        _, near = tree.query(points, k=min(8, len(facets)), workers=-1)
        best, chosen = numpy.full(len(points), numpy.inf), numpy.zeros(len(points), dtype=int)
        for column in near.reshape(len(points), -1).T:
            away = _to_triangles(points, self.corners[facets[column]])
            nearer = away < best - 1e-9
            best[nearer], chosen[nearer] = away[nearer], facets[column][nearer]
        return chosen, best

    def face_names(self, facets) -> list:
        """Return the names of the faces of some triangles, the most frequent first."""
        owners = self.owners[facets]
        numbers, counts = numpy.unique(owners[owners >= 0], return_counts=True)
        return [self.names[numbers[index]] for index in numpy.argsort(-counts, kind="stable")]


def _first_hits(origins, directions, corners):
    """Return how far each ray goes until it meets a triangle, and which one it meets."""
    # Neighbours come next to each other, so that halves of the list are halves of the space.
    middles = corners.mean(axis=1)
    order = numpy.arange(len(corners))[None, :]
    size = 1 << max(0, math.ceil(math.log2(max(1, len(corners) / 4))))
    order = numpy.concatenate(
        [order[0], numpy.full(-len(corners) % size, order[0, -1])]
    )[None, :]
    while len(order) < size and order.shape[1] > 1:
        places = middles[order]
        axis = numpy.ptp(places, axis=1).argmax(axis=1)
        along = numpy.take_along_axis(places, axis[:, None, None], axis=2)[:, :, 0]
        order = numpy.take_along_axis(order, along.argsort(axis=1), axis=1)
        half = order.shape[1] // 2
        if order.shape[1] % 2:
            break
        order = order.reshape(-1, half)
    low, high = [corners[order].min(axis=(1, 2))], [corners[order].max(axis=(1, 2))]
    while len(low[0]) > 1:
        low.insert(0, low[0].reshape(-1, 2, 3).min(axis=1))
        high.insert(0, high[0].reshape(-1, 2, 3).max(axis=1))
    with numpy.errstate(divide="ignore"):
        inverse = 1 / directions
    rays, nodes = numpy.arange(len(origins)), numpy.zeros(len(origins), dtype=int)
    for level in range(len(low)):
        with numpy.errstate(invalid="ignore"):
            first = (low[level][nodes] - origins[rays]) * inverse[rays]
            second = (high[level][nodes] - origins[rays]) * inverse[rays]
        # A ray along the side of a box gives a number that is none: then the others decide.
        enter = numpy.fmax.reduce(numpy.minimum(first, second), axis=1)
        leave = numpy.fmin.reduce(numpy.maximum(first, second), axis=1)
        met = (enter <= leave + 1e-6) & (leave >= -1e-6)
        rays, nodes = rays[met], nodes[met]
        if level + 1 < len(low):
            rays = numpy.repeat(rays, 2)
            nodes = (2 * nodes[:, None] + [0, 1]).ravel()
    best, facet = numpy.full(len(origins), numpy.inf), numpy.full(len(origins), -1)
    for part in range(0, len(rays), 200_000 // order.shape[1] + 1):
        chosen = slice(part, part + 200_000 // order.shape[1] + 1)
        ray = numpy.repeat(rays[chosen], order.shape[1])
        triangle = order[nodes[chosen]].ravel()
        a, b, c = corners[triangle].transpose(1, 0, 2)
        way = directions[ray]
        across = numpy.cross(way, c - a)
        size_ = numpy.einsum("ij,ij->i", b - a, across)
        with numpy.errstate(divide="ignore", invalid="ignore"):
            start = origins[ray] - a
            u = numpy.einsum("ij,ij->i", start, across) / size_
            other = numpy.cross(start, b - a)
            v = numpy.einsum("ij,ij->i", way, other) / size_
            far = numpy.einsum("ij,ij->i", c - a, other) / size_
            met = (u >= -1e-9) & (v >= -1e-9) & (u + v <= 1 + 1e-9) & (far > 0)
        ray, triangle, far = ray[met], triangle[met], far[met]
        sort = numpy.lexsort((far, ray))
        ray, index = numpy.unique(ray[sort], return_index=True)
        far, triangle = far[sort][index], triangle[sort][index]
        nearer = far < best[ray]
        best[ray[nearer]], facet[ray[nearer]] = far[nearer], triangle[nearer]
    return best, facet


# ---------------------------------------------------------------------------
# Report


def _list(vector) -> list:
    return [round(float(value), 4) + 0.0 for value in vector]


def _share(part) -> str:
    return f"{100 * float(part):.2f} %"


def _groups(points, spacing: float):
    """Return the number of the group of points that lie together, for each point."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    cells, cell = numpy.unique(
        numpy.floor(points / (2.5 * spacing)).astype(numpy.int64), axis=0, return_inverse=True
    )
    pairs = _tree(cells).query_pairs(1.8, output_type="ndarray")
    links = coo_matrix(
        (numpy.ones(len(pairs)), (pairs[:, 0], pairs[:, 1])), shape=(len(cells), len(cells))
    )
    return connected_components(links, directed=False)[1][cell.ravel()]


def _places(points, excess, spacing: float, most: int, describe) -> tuple[list, int]:
    """Return the places with the most ``excess``, and how many places are left out."""
    if not len(points):
        return [], 0
    group = _groups(points, spacing)
    order = numpy.argsort(-numpy.bincount(group, weights=excess), kind="stable")
    found = []
    for number in order[:most]:
        members = numpy.flatnonzero(group == number)
        worst = members[excess[members].argmax()]
        found.append(
            {
                **describe(members, worst),
                "at": _list(points[worst]),
                "from": _list(points[members].min(axis=0)),
                "to": _list(points[members].max(axis=0)),
                "points": len(members),
            }
        )
    return found, max(0, len(order) - most)


class _Result:
    """What an ``Inspection::Feature`` measured."""

    def __init__(self, document, obj) -> None:
        self.document, self.obj = document, obj
        self.actual, self.nominals = obj.Actual, list(obj.Nominals)
        if self.actual is None or not self.nominals:
            raise GuardError("INCOMPLETE", f"{obj.Name} has lost an object that it compares")
        self.points, self.weights, spacing = _positions(document, self.actual)
        self.distances = numpy.array(obj.Distances, dtype=float)
        if len(self.points) != len(self.distances) or "Invalid" in obj.State:
            raise GuardError("OUTDATED", f"{obj.Name} has no current result; recompute it")
        known = numpy.isfinite(self.points).all(axis=1)
        self.points, self.weights = self.points[known], self.weights[known]
        self.distances = self.distances[known]
        if not len(self.points) or not self.weights.sum():
            raise GuardError("EMPTY_CLOUD", f"{self.actual.Name} has no points")
        self.far = abs(self.distances) > _NOT_MEASURED
        self.spacing = max(spacing or _reach(self.points), 1e-6)
        self.size = float(numpy.linalg.norm(numpy.ptp(self.points, axis=0)))

    def is_outdated(self) -> bool:
        """Say whether something has changed since, such as the place of a container."""
        if any("Touched" in obj.State for obj in (self.obj, self.actual, *self.nominals)):
            return True
        some = slice(None, None, max(1, len(self.points) // 50))
        now = numpy.array(
            _module("Inspection").distances(
                [tuple(point) for point in self.points[some].tolist()], self.nominals
            )
        )
        now[abs(now) > self.obj.SearchRadius] = numpy.inf
        then = numpy.where(self.far[some], numpy.inf, self.distances[some])
        same = numpy.isclose(abs(now), abs(then), rtol=0, atol=1e-3 + 1e-6 * self.size)
        # Of points right at the search radius it is open on which side they are.
        return bool((~same).mean() > 0.05)

    def limits(self, arguments: dict) -> tuple[float, float]:
        upper = arguments.get("tolerance", getattr(self.obj, "Tolerance", None))
        if upper is None:
            raise GuardError("INVALID_ARGUMENT", f"{self.obj.Name} needs a tolerance")
        lower = arguments.get("lower_tolerance")
        if lower is None:
            kept = getattr(self.obj, "LowerTolerance", -upper)
            lower = -upper if "tolerance" in arguments else kept
        return float(lower), float(upper)

    def surface(self, tolerance: float) -> _Surface:
        deviation = max(min(tolerance / 10, self.size / 500), self.size * 2e-5)
        return _Surface(self.document, self.nominals, deviation)


def _statistics(result: _Result, lower: float, upper: float) -> dict:
    values, near = result.distances, ~result.far
    weights = result.weights / result.weights.sum()
    share = lambda chosen: _share(weights[chosen].sum())  # noqa: E731
    facts = {
        "within_tolerance": share((values >= lower) & (values <= upper)),
        "over": share(values > upper),
        "under": share(values < lower),
        "further_than_search_radius": share(result.far),
    }
    if near.any():
        measured, part = values[near], weights[near] / max(weights[near].sum(), 1e-30)
        mean = float((measured * part).sum())
        order = numpy.argsort(measured)
        ranks = numpy.cumsum(part[order])
        quantile = lambda q: float(  # noqa: E731
            measured[order[min(numpy.searchsorted(ranks, q), len(order) - 1)]]
        )
        places = result.points[near]
        facts["deviation"] = {
            "mean": round(mean, 5),
            "spread": round(math.sqrt(float(((measured - mean) ** 2 * part).sum())), 5),
            "middle_95_percent": [round(quantile(0.025), 5), round(quantile(0.975), 5)],
            **{
                name: {"value": round(float(measured[index]), 5), "at": _list(places[index])}
                for name, index in (("highest", measured.argmax()), ("lowest", measured.argmin()))
            },
        }
    return facts


def _by_face(result: _Result, surface: _Surface, facets, away, lower, upper) -> tuple[list, int]:
    """Return the deviation of each face of the design, the worst first."""
    values, points = result.distances, result.points
    height = numpy.einsum(
        "ij,ij->i", points - surface.corners[facets, 0], surface.normals[facets]
    )
    # Beyond the border of a face it is not the face that is measured.
    beside = away - abs(height) > 0.1 * away + 1e-4 * result.size
    owners = numpy.where(result.far | beside, -1, surface.owners[facets])
    faces = []
    for number in numpy.unique(owners[owners >= 0]):
        chosen = owners == number
        value, weight = values[chosen], result.weights[chosen]
        weight = weight / max(weight.sum(), 1e-30)
        mean = float((value * weight).sum())
        outside = float(weight[(value < lower) | (value > upper)].sum())
        faces.append(
            (
                outside,
                abs(mean),
                {
                    "face": surface.names[number],
                    "mean": round(mean, 5),
                    "spread": round(math.sqrt(float(((value - mean) ** 2 * weight).sum())), 5),
                    "lowest": round(float(value.min()), 5),
                    "highest": round(float(value.max()), 5),
                    "out_of_tolerance": _share(outside),
                    "points": int(chosen.sum()),
                },
            )
        )
    faces.sort(key=lambda face: (-face[0], -face[1]))
    return [face for *_, face in faces[:_MOST_FACES]], max(0, len(faces) - _MOST_FACES)


def _not_measured(result: _Result, surface: _Surface) -> dict:
    """Say which part of the design has no measured points."""
    step = max(result.spacing, math.sqrt(_areas(surface.corners).sum() / 60_000))
    places, facet = _surface_points(surface.corners, step, "The design")
    limit = max(3 * result.spacing, 2 * step, float(result.obj.SearchRadius))
    empty = _tree(result.points).query(places, workers=-1)[0] > limit
    owners = surface.owners[facet]
    faces = []
    for number in numpy.unique(owners[owners >= 0]):
        share = float(empty[owners == number].mean())
        if share > 0.2:
            faces.append((share, surface.names[number]))
    faces.sort(key=lambda face: -face[0])
    return {
        "surface": _share(empty.mean()),
        "faces": [{"face": name, "share": _share(share)} for share, name in faces[:_MOST_FACES]],
    }


def _better_place(result: _Result, surface: _Surface, facets) -> dict | None:
    """Return the small move of the measured object that would bring it nearer to the design."""
    chosen = numpy.flatnonzero(~result.far & (result.weights > 0))
    if len(chosen) < 20:
        return None
    if len(chosen) > 50_000:
        chosen = numpy.random.default_rng(1).choice(chosen, 50_000, replace=False)
    points, values = result.points[chosen], result.distances[chosen]
    root = numpy.sqrt(result.weights[chosen] / result.weights[chosen].sum())
    middle, reach = points.mean(axis=0), max(result.size / 2, 1e-9)
    normals = surface.normals[facets[chosen]]
    arms = numpy.cross((points - middle) / reach, normals)
    matrix = numpy.hstack([normals, arms])
    change = numpy.linalg.lstsq(matrix * root[:, None], -values * root, rcond=1e-3)[0]
    before = float(numpy.linalg.norm(values * root))
    after = float(numpy.linalg.norm((values + matrix @ change) * root))
    return {
        "move": _list(change[:3]),
        "turn_degrees": _list(numpy.degrees(change[3:] / reach)),
        "around": _list(middle),
        "rms_now": round(before, 5),
        "rms_then": round(after, 5),
    }


def _report(result: _Result, arguments: dict) -> dict:
    lower, upper = result.limits(arguments)
    if lower > upper:
        raise GuardError("INVALID_ARGUMENT", "lower_tolerance is larger than tolerance")
    values, points = result.distances, result.points
    radius = float(result.obj.SearchRadius)
    report = {
        "actual": result.actual.Name,
        "nominal": [obj.Name for obj in result.nominals],
        "tolerance": [lower, upper],
        "search_radius": radius,
        "points": len(points),
        **_statistics(result, lower, upper),
    }
    findings = []
    surface = facets = None
    if not all(map(_is_cloud, result.nominals)):
        surface = result.surface(upper - lower)
        facets, away = surface.nearest(points)
    excess = numpy.maximum(values - upper, lower - values)
    excess = numpy.where(result.far, radius, excess)
    places = []
    left_out = 0
    for kind, chosen in (("over", values > upper), ("under", values < lower)):
        chosen = numpy.flatnonzero(chosen)

        def describe(members, worst, kind=kind, chosen=chosen):
            group = chosen[members]
            known = group[~result.far[group]]
            facts = {"kind": kind, "surface": _share(
                result.weights[group].sum() / result.weights.sum()
            )}
            if len(known):
                facts["mean"] = round(float(values[known].mean()), 5)
            if result.far[chosen[worst]]:
                facts["worst"] = f"more than {radius:g}"
            else:
                facts["worst"] = round(float(values[chosen[worst]]), 5)
            if surface is not None and surface.names:
                facts["faces"] = surface.face_names(facets[group])[:5]
            return facts

        found, more = _places(
            points[chosen], excess[chosen], result.spacing, arguments.get("places", 8), describe
        )
        places += found
        left_out += more
    report["places_out_of_tolerance"] = places
    if left_out:
        report["smaller_places_left_out"] = left_out
    if surface is None:
        findings.append("The nominal is a point cloud: distances have no sign")
    else:
        if surface.names:
            report["faces"], more = _by_face(result, surface, facets, away, lower, upper)
            if more:
                report["faces_left_out"] = more
        report["not_measured"] = _not_measured(result, surface)
        better = _better_place(result, surface, facets)
        if better and better["rms_then"] < 0.7 * better["rms_now"]:
            if better["rms_now"] > 0.1 * (upper - lower):
                report["better_place"] = better
                findings.append(
                    "Much of the deviation comes from where the measured object lies, not from "
                    "its shape. Align it (points_align) before judging the part"
                )
    far = result.weights[result.far].sum() / result.weights.sum()
    if far > 0.01:
        findings.append(
            f"{_share(far)} is further away than search_radius: a poor alignment, stray points, "
            "the wrong unit, or a detail that is missing or extra"
        )
    if result.is_outdated():
        findings.append(
            "Outdated: the compared objects have changed or moved since. Compare them again"
        )
    report["findings"] = findings
    return report


# ---------------------------------------------------------------------------
# Tools


def _names(value) -> list:
    return [value] if isinstance(value, str) else list(dict.fromkeys(value))


def _check_time(points, nominals: list) -> None:
    """Refuse what would block FreeCAD for long."""
    points = points[numpy.isfinite(points).all(axis=1)]
    sample = points[:: max(1, len(points) // 400)][:400]
    start = time.perf_counter()
    _module("Inspection").distances([tuple(point) for point in sample.tolist()], nominals)
    needed = (time.perf_counter() - start) * len(points) / max(1, len(sample))
    if needed > _MOST_SECONDS:
        possible = int(len(points) * _MOST_SECONDS / needed)
        raise GuardError(
            "TOO_LARGE",
            f"Comparing {len(points)} points with this shape takes about {needed:.0f} s. Use at "
            f"most {possible} points (points_edit thin) or a fine mesh of the design",
        )


def _measured_cloud(document, obj, arguments: dict, tolerance: float) -> _Cloud | None:
    """Return points all over the surface of ``obj``, or None if it has them already."""
    given = arguments.get("spacing")
    corners = _facets(document, obj, max(tolerance / 20, 1e-4))
    areas = _areas(corners)
    area = float(areas.sum())
    spacing = float(given) if given else math.sqrt(area / _SPREAD_POINTS)
    if not _is_part(obj) and not given:
        longest = _longest_edges(corners)
        if areas[longest > 3 * spacing].sum() < 0.1 * area:
            return None  # a mesh from a scan
    points, facets = _surface_points(corners, spacing, obj.Name)
    return _Cloud(points, Normal=_normals(corners)[facets])


def _inspection_compare(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    actual = _measurable(document, arguments["actual"])
    nominals = [_measurable(document, name) for name in _names(arguments["nominal"])]
    if actual in nominals:
        raise GuardError("INVALID_ARGUMENT", f"{actual.Name} cannot be compared with itself")
    tolerance = float(arguments["tolerance"])
    lower = float(arguments.get("lower_tolerance", -tolerance))
    if lower > tolerance:
        raise GuardError("INVALID_ARGUMENT", "lower_tolerance is larger than tolerance")
    widest = max(abs(lower), abs(tolerance))
    radius = float(arguments.get("search_radius", 5 * widest))
    if radius < widest:
        raise GuardError("INVALID_ARGUMENT", "search_radius is smaller than the tolerance")
    if _is_cloud(actual) and "spacing" in arguments:
        raise GuardError("INVALID_ARGUMENT", "spacing is for parts and meshes")
    cloud = None if _is_cloud(actual) else _measured_cloud(document, actual, arguments, widest)
    points = _positions(document, actual)[0] if cloud is None else cloud.points
    if not numpy.isfinite(points).all(axis=1).any():
        raise GuardError("EMPTY_CLOUD", f"{actual.Name} has no points")
    _check_time(points, nominals)

    def change():
        measured = actual
        if cloud is not None:
            label = {"label": f"{actual.Label} measured"}
            measured = _new_object(document, label, cloud, f"{actual.Name}_measured")
        groups = document.findObjects("Inspection::Group")
        group = groups[0] if groups else document.addObject("Inspection::Group", "Inspection")
        obj = group.newObject("Inspection::Feature", f"{actual.Name}_Inspect")
        obj.Label = arguments.get("label", f"{actual.Label} compared")
        obj.Actual, obj.Nominals, obj.SearchRadius = measured, nominals, radius
        for name, value in (("Tolerance", tolerance), ("LowerTolerance", lower)):
            obj.addProperty("App::PropertyFloat", name, "Inspection", "Allowed deviation")
            setattr(obj, name, value)
        document.recompute([obj, measured, group])
        if FreeCAD.GuiUp:
            obj.ViewObject.PointSize = 6  # or a cloud can hardly be seen
            for other in {actual, measured, *nominals}:
                other.ViewObject.Visibility = False
        return obj, _report(_Result(document, obj), arguments)

    (obj, report), summary = _mutate(arguments, document, "inspection_compare", change)
    return {
        "document": document.Name,
        "object": obj.Name,
        **report,
        "colors": f"from -{radius:g} (blue) over 0 (green) to {radius:g} mm (red)",
        "units": _UNITS,
        **summary,
    }


def _inspected(document, name: str) -> _Result:
    obj = get_object(document, name)
    if not obj.isDerivedFrom("Inspection::Feature"):
        raise GuardError("INVALID_ARGUMENT", f"{obj.Name} is not a comparison")
    return _Result(document, obj)


def _inspection_get_report(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    result = _inspected(document, arguments["object"])
    return {
        "document": document.Name,
        "object": result.obj.Name,
        **_report(result, arguments),
        "units": _UNITS,
    }


def _state(value: float, lower: float, upper: float) -> str:
    return "over" if value > upper else "under" if value < lower else "ok"


def _inspection_measure_points(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    nominals = [_measurable(document, name) for name in _names(arguments["nominal"])]
    points = numpy.array(arguments["points"], dtype=float)
    distances = _module("Inspection").distances([tuple(point) for point in points], nominals)
    upper = arguments.get("tolerance")
    lower = arguments.get("lower_tolerance", None if upper is None else -upper)
    if upper is not None and lower > upper:
        raise GuardError("INVALID_ARGUMENT", "lower_tolerance is larger than tolerance")
    names = [None] * len(points)
    if any(map(_is_part, nominals)):
        surface = _Surface(document, nominals, 0.02)
        for index, owner in enumerate(surface.owners[surface.nearest(points)[0]]):
            names[index] = surface.names[owner] if owner >= 0 else None
    found = []
    for point, distance, name in zip(points, distances, names):
        entry = {"point": _list(point), "deviation": round(distance, 5)}
        if upper is not None:
            entry["state"] = _state(distance, lower, upper)
        if name:
            entry["face"] = name
        found.append(entry)
    values = numpy.array(distances)
    result = {
        "document": document.Name,
        "nominal": [obj.Name for obj in nominals],
        "points": found,
        "mean": round(float(values.mean()), 5),
        "lowest": round(float(values.min()), 5),
        "highest": round(float(values.max()), 5),
        "sign": "none, the nominal is a point cloud"
        if all(map(_is_cloud, nominals))
        else "outside the material positive, inside negative",
        "units": _UNITS,
    }
    if upper is not None:
        result["out_of_tolerance"] = sum(entry["state"] != "ok" for entry in found)
    return result


def _inspection_wall_thickness(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    obj = _measurable(document, arguments["object"])
    if _is_cloud(obj):
        raise GuardError("INVALID_ARGUMENT", f"{obj.Name} is a point cloud and has no inside")
    minimum = float(arguments["minimum"])
    closed = (
        all(shell.isClosed() for shell in obj.Shape.Shells) and obj.Shape.Solids
        if _is_part(obj)
        else obj.Mesh.isSolid()
    )
    if not closed:
        raise GuardError("NOT_SOLID", f"{obj.Name} is not closed, so its walls have no thickness")
    size = obj.Shape.BoundBox if _is_part(obj) else obj.Mesh.BoundBox
    surface = _Surface(document, [obj], max(min(minimum / 20, size.DiagonalLength / 500), 1e-3))
    corners = surface.corners
    area = float(_areas(corners).sum())
    spacing = float(arguments.get("spacing", max(math.sqrt(area / 15_000), minimum / 10)))
    if area / spacing**2 > _MAX_RAYS:
        raise GuardError(
            "TOO_LARGE",
            f"A spacing of {spacing:g} mm needs too many points; use at least "
            f"{math.sqrt(area / _MAX_RAYS):.3g}",
        )
    normals = surface.normals
    if numpy.einsum("ij,ij->", corners[:, 0], numpy.cross(corners[:, 1], corners[:, 2])) < 0:
        normals = -normals  # the mesh is turned inside out
    points, facets = _surface_points(corners, spacing, obj.Name)
    away = 1e-6 * size.DiagonalLength
    inward = -normals[facets]
    thickness = _first_hits(points + away * inward, inward, corners)[0] + away
    known = numpy.isfinite(thickness)
    points, facets, thickness = points[known], facets[known], thickness[known]
    if not len(points):
        raise GuardError("NOT_SOLID", f"No wall of {obj.Name} could be measured")
    thin = numpy.flatnonzero(thickness < minimum)

    def describe(members, worst):
        facts = {
            "thinnest": round(float(thickness[thin[worst]]), 4),
            "mean": round(float(thickness[thin[members]].mean()), 4),
            "surface": _share(len(members) / len(points)),
        }
        if surface.names:
            facts["faces"] = surface.face_names(facets[thin[members]])[:5]
        return facts

    places, left_out = _places(
        points[thin],
        minimum - thickness[thin] + 1e-9,
        _spacing(points),
        arguments.get("places", 8),
        describe,
    )
    result = {
        "document": document.Name,
        "object": obj.Name,
        "minimum": minimum,
        "thinnest": {
            "value": round(float(thickness.min()), 4),
            "at": _list(points[thickness.argmin()]),
        },
        "thinner_than_minimum": _share(len(thin) / len(points)),
        "usual_thickness": round(float(numpy.median(thickness)), 4),
        "thin_places": places,
        "points": len(points),
        "spacing": round(spacing, 4),
        "method": "straight through the material, square to the surface; a wall narrower than "
        "spacing can be missed, and a sharp edge counts as thin",
        "units": _UNITS,
    }
    if left_out:
        result["smaller_places_left_out"] = left_out
    return result


def _inspection_export(arguments: dict) -> dict:
    target = guards.resolve_workspace_path(arguments["path"])
    if target.suffix.lower() != ".csv":
        raise GuardError("UNSUPPORTED_FORMAT", f"{target.name} does not end in .csv")
    document = get_document(arguments.get("document"))
    result = _inspected(document, arguments["object"])
    lower, upper = result.limits(arguments)
    names = [""] * len(result.points)
    if any(map(_is_part, result.nominals)):
        surface = result.surface(upper - lower)
        owners = surface.owners[surface.nearest(result.points)[0]]
        names = [surface.names[owner] if owner >= 0 else "" for owner in owners]

    def write(temporary: str) -> None:
        with open(temporary, "w", newline="", encoding="utf-8") as file:
            table = csv.writer(file)
            table.writerow(["x_mm", "y_mm", "z_mm", "deviation_mm", "state", "face"])
            for point, value, far, name in zip(
                result.points.tolist(), result.distances.tolist(), result.far, names
            ):
                table.writerow(
                    [
                        *(f"{number:.5f}" for number in point),
                        "" if far else f"{value:.5f}",
                        "beyond search radius" if far else _state(value, lower, upper),
                        name,
                    ]
                )

    _publish(target, write, arguments.get("overwrite", False))
    return {
        "document": document.Name,
        "object": result.obj.Name,
        "path": str(target),
        "byte_size": target.stat().st_size,
        "points": len(result.points),
        "tolerance": [lower, upper],
        "units": _UNITS,
    }


# ---------------------------------------------------------------------------
# Schemas

_NOMINAL = {
    "anyOf": [
        {"type": "string"},
        {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 50},
    ],
    "description": "Internal name of the design, or a list of parts: parts, bodies, meshes or "
    "clouds.",
}
_COMPARISON = _string("Internal name of the comparison.")
_LOWER = {
    "type": "number",
    "description": "Allowed deviation to the inside in mm, usually negative. Default: -tolerance.",
}
_KEPT = {
    **_LENGTH,
    "description": "Allowed deviation to the outside. Default: as compared.",
}
_PLACES = {
    "type": "integer",
    "minimum": 1,
    "maximum": 50,
    "description": "How many places to list, of each kind. Default 8.",
}

_TOOLS = (
    (
        "inspection_compare",
        _inspection_compare,
        True,
        "Compare a scan, mesh or part with its design: the deviation all over it as a colored "
        "object, and a report with the places and faces out of tolerance, what was not measured, "
        "and whether a poor alignment is the reason. Positive is outside the design (too much "
        "material), negative inside. Hides the compared objects. Align the scan first.",
        _schema(
            {
                "actual": _string("Internal name of the made part: a cloud, mesh or part."),
                "nominal": _NOMINAL,
                "tolerance": {**_LENGTH, "description": "Allowed deviation to the outside, in mm."},
                "lower_tolerance": _LOWER,
                "search_radius": {
                    **_LENGTH,
                    "description": "Points further away are only counted. It is also the end of "
                    "the color scale. Default: 5 times the tolerance.",
                },
                "spacing": {
                    **_LENGTH,
                    "description": "Distance of the measured points on a part or mesh. A scan has "
                    "its own points.",
                },
                "places": _PLACES,
                "label": _LABEL,
                "document": _DOCUMENT,
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            },
            ("actual", "nominal", "tolerance"),
        ),
    ),
    (
        "inspection_get_report",
        _inspection_get_report,
        False,
        "Read the report of a comparison again, also with another tolerance.",
        _schema(
            {
                "object": _COMPARISON,
                "tolerance": _KEPT,
                "lower_tolerance": _LOWER,
                "places": _PLACES,
                "document": _DOCUMENT,
            },
            ("object",),
        ),
    ),
    (
        "inspection_measure_points",
        _inspection_measure_points,
        False,
        "Say how far single points, such as probed ones, are from a design, and next to which "
        "face.",
        _schema(
            {
                "nominal": _NOMINAL,
                "points": {
                    "type": "array",
                    "items": _triple("Point in global coordinates."),
                    "minItems": 1,
                    "maxItems": 500,
                },
                "tolerance": {**_LENGTH, "description": "Allowed deviation to the outside."},
                "lower_tolerance": _LOWER,
                "document": _DOCUMENT,
            },
            ("nominal", "points"),
        ),
    ),
    (
        "inspection_wall_thickness",
        _inspection_wall_thickness,
        False,
        "Find the walls of a solid or closed mesh that are thinner than a minimum, for printing, "
        "casting or molding.",
        _schema(
            {
                "object": _string("Internal name of the part, body or mesh."),
                "minimum": {**_LENGTH, "description": "The least thickness that is allowed."},
                "spacing": {
                    **_LENGTH,
                    "description": "Distance of the points where it is measured.",
                },
                "places": _PLACES,
                "document": _DOCUMENT,
            },
            ("object", "minimum"),
        ),
    ),
    (
        "inspection_export",
        _inspection_export,
        True,
        "Write every measured point of a comparison with its deviation, state and face to a .csv "
        "file in the allowed workspace.",
        _schema(
            {
                "object": _COMPARISON,
                "path": _string("File, absolute or relative to the workspace."),
                "tolerance": _KEPT,
                "lower_tolerance": _LOWER,
                "overwrite": _flag("Replace an existing file."),
                "document": _DOCUMENT,
            },
            ("object", "path"),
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
