# SPDX-License-Identifier: LGPL-2.1-or-later

"""Find planes, cylinders, spheres and cones in measured points.

FreeCAD's own search has fixed tolerances, which fit neither a fine nor a noisy scan. This one
takes the tolerance from the noise of the points. It proposes shapes from a few points that are
near each other and their directions, keeps the one that explains most points, fits it, takes its
points away and goes on (R. Schnabel et al., Efficient RANSAC for Point-Cloud Shape Detection).

A direction, or normal, is the way across the surface at a point. All random numbers are always
the same, so that the same points give the same result.
"""

import math

import numpy
from scipy.optimize import least_squares
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import (
    breadth_first_order,
    connected_components,
    maximum_flow,
    minimum_spanning_tree,
)
from scipy.spatial import cKDTree

KINDS = ("plane", "cylinder", "sphere", "cone")
_PROPOSALS = 400  # of each kind, in each round
_JUDGES = 1500  # points that decide which proposals are good
_COSINE = math.cos(math.radians(25))
_FIT_POINTS = 6000


# ---------------------------------------------------------------------------
# Directions


def spacing_of(points, tree=None) -> float:
    tree = tree or cKDTree(points)
    sample = points[:: max(1, len(points) // 20_000)]
    return float(numpy.median(tree.query(sample, k=2, workers=-1)[0][:, 1]))


def _across(points, tree, count: int):
    """Return the direction at each point, and how far its neighbours are from a plane."""
    _, near = tree.query(points, k=min(count, len(points)), workers=-1)
    around = points[near]
    around = around - around.mean(axis=1, keepdims=True)
    values, vectors = numpy.linalg.eigh(numpy.einsum("nki,nkj->nij", around, around))
    return vectors[:, :, 0], numpy.sqrt(numpy.maximum(values[:, 0], 0) / (near.shape[1] - 3))


def directions(points, tree=None):
    """Return the direction at each point, with any sign, and the noise of the points."""
    tree = tree or cKDTree(points)
    normals, rough = _across(points, tree, 16)
    noise = float(numpy.percentile(rough, 25))
    # In a dense scan the 16 nearest points only show the noise.
    wanted = math.pi * (8 * noise / max(spacing_of(points, tree), 1e-12)) ** 2
    if wanted > 24:
        normals, rough = _across(points, tree, min(int(wanted), 80))
        noise = float(numpy.percentile(rough, 25))
    return normals, noise


def oriented(points, normals, tree=None):
    """Turn the directions so that they all look out of the body.

    Neighbours look the same way, which goes from point to point along the smoothest path
    (H. Hoppe et al., Surface Reconstruction from Unorganized Points). Of each piece, the outermost
    points tell which way is out.
    """
    tree = tree or cKDTree(points)
    count = len(points)
    _, near = tree.query(points, k=min(12, count), workers=-1)
    rows = numpy.repeat(numpy.arange(count), near.shape[1] - 1)
    columns = near[:, 1:].ravel()
    # Not 0, which would be no connection for scipy.
    cost = 1.001 - abs(numpy.einsum("ij,ij->i", normals[rows], normals[columns]))
    graph = coo_matrix((cost, (rows, columns)), shape=(count, count)).tocsr()
    paths = minimum_spanning_tree(graph)
    pieces, label = connected_components(paths, directed=False)
    normals = normals.copy()
    middle = points.mean(axis=0)
    for piece in range(pieces):
        members = numpy.flatnonzero(label == piece) if pieces > 1 else numpy.arange(count)
        order, before = breadth_first_order(paths, members[0], directed=False)
        agrees = (
            numpy.einsum("ij,ij->i", normals[order[1:]], normals[before[order[1:]]]) >= 0
        ).tolist()
        sign = numpy.ones(count, dtype=bool)
        for index, parent, same in zip(order[1:].tolist(), before[order[1:]].tolist(), agrees):
            sign[index] = sign[parent] == same
        normals[order[~sign[order]]] *= -1
        # The outermost points in many directions vote.
        ways = numpy.random.default_rng(1).normal(size=(64, 3))
        ways /= numpy.linalg.norm(ways, axis=1)[:, None]
        last = members[numpy.argmax((points[members] - middle) @ ways.T, axis=0)]
        if numpy.einsum("ij,ij->i", normals[last], ways).sum() < 0:
            normals[members] *= -1
    return normals


# ---------------------------------------------------------------------------
# Shapes: a plane is (normal, distance), a sphere (middle, radius), a cylinder (point, axis,
# radius) and a cone (apex, axis, half angle in rad); the axis of a cone looks into its opening.


def distance(kind: str, shape, points):
    """Return the signed distance of points to one shape, and its directions there."""
    if kind == "plane":
        return points @ shape[:3] - shape[3], numpy.broadcast_to(shape[:3], points.shape)
    offset = points - shape[:3]
    if kind == "sphere":
        length = numpy.linalg.norm(offset, axis=1)
        return length - shape[3], offset / numpy.maximum(length, 1e-12)[:, None]
    axis = shape[3:6]
    along = offset @ axis
    radial = offset - along[:, None] * axis
    length = numpy.linalg.norm(radial, axis=1)
    radial = radial / numpy.maximum(length, 1e-12)[:, None]
    if kind == "cylinder":
        return length - shape[6], radial
    cosine, sine = math.cos(shape[6]), math.sin(shape[6])
    return length * cosine - along * sine, radial * cosine - axis * sine


def _unit(vectors):
    return vectors / numpy.maximum(numpy.linalg.norm(vectors, axis=-1), 1e-12)[..., None]


def _judged(kind: str, shapes, points, normals, limit: float):
    """Return how many of ``points`` lie on each of many shapes and look the right way."""
    if kind == "plane":
        away = numpy.einsum("cj,nj->cn", shapes[:, :3], points) - shapes[:, 3:4]
        same = numpy.einsum("cj,nj->cn", shapes[:, :3], normals)
        return ((abs(away) < limit) & (abs(same) > _COSINE)).sum(axis=1)
    offset = points[None] - shapes[:, None, :3]
    if kind == "sphere":
        length = numpy.sqrt(numpy.einsum("cnj,cnj->cn", offset, offset))
        away = length - shapes[:, 3:4]
        same = numpy.einsum("cnj,nj->cn", offset, normals) / numpy.maximum(length, 1e-12)
        return ((abs(away) < limit) & (abs(same) > _COSINE)).sum(axis=1)
    axis = shapes[:, 3:6]
    along = numpy.einsum("cnj,cj->cn", offset, axis)
    square = numpy.einsum("cnj,cnj->cn", offset, offset) - along**2
    length = numpy.sqrt(numpy.maximum(square, 1e-24))
    slope = numpy.einsum("cj,nj->cn", axis, normals)
    outward = (numpy.einsum("cnj,nj->cn", offset, normals) - along * slope) / length
    if kind == "cylinder":
        away, same = length - shapes[:, 6:7], outward
    else:
        cosine, sine = numpy.cos(shapes[:, 6:7]), numpy.sin(shapes[:, 6:7])
        away, same = length * cosine - along * sine, outward * cosine - slope * sine
    return ((abs(away) < limit) & (abs(same) > _COSINE)).sum(axis=1)


def _proposed(kind: str, points, normals, size: float):
    """Make a shape from each group of three points, given as (group, 3, 3)."""
    p, n = points, normals
    if kind == "plane":
        return numpy.c_[n[:, 0], numpy.einsum("ij,ij->i", n[:, 0], p[:, 0])]
    if kind == "cone":
        apex, good = _solved(n, numpy.einsum("gij,gij->gi", n, p))
        toward = _unit(p - apex[:, None])
        axis = numpy.cross(toward[:, 1] - toward[:, 0], toward[:, 2] - toward[:, 0])
        good &= numpy.linalg.norm(axis, axis=1) > 1e-6
        axis = _unit(axis)
        axis *= numpy.where(numpy.einsum("ij,ij->i", axis, toward[:, 0]) < 0, -1, 1)[:, None]
        cosines = numpy.einsum("ij,ij->i", axis, toward.mean(axis=1))
        angle = numpy.arccos(numpy.clip(cosines, -1, 1))
        good &= (angle > math.radians(2)) & (angle < math.radians(85))
        good &= numpy.linalg.norm(apex - p[:, 0], axis=1) < 5 * size
        return numpy.c_[apex, axis, angle][good]
    first, second, one, two = p[:, 0], p[:, 1], n[:, 0], n[:, 1]
    if kind == "cylinder":
        axis = numpy.cross(one, two)
        good = numpy.linalg.norm(axis, axis=1) > 0.05
        axis = _unit(axis)
        gap = second - first
        gap = gap - numpy.einsum("ij,ij->i", gap, axis)[:, None] * axis
    else:
        good = numpy.linalg.norm(numpy.cross(one, two), axis=1) > 0.05
        gap = second - first
    # Where the lines along both directions are nearest to each other.
    b = numpy.einsum("ij,ij->i", one, two)
    d, e = numpy.einsum("ij,ij->i", one, gap), numpy.einsum("ij,ij->i", two, gap)
    below = numpy.maximum(1 - b**2, 1e-9)
    s, t = (d - b * e) / below, (b * d - e) / below
    middle = (first + s[:, None] * one + first + gap + t[:, None] * two) / 2
    radius = (abs(s) + abs(t)) / 2
    good &= (abs(abs(s) - abs(t)) < 0.2 * radius) & (radius < 2 * size)
    if kind == "sphere":
        return numpy.c_[middle, radius][good]
    return numpy.c_[middle, axis, radius][good]


def _solved(matrices, values):
    good = abs(numpy.linalg.det(matrices)) > 1e-3
    result = numpy.zeros((len(matrices), 3))
    if good.any():
        result[good] = numpy.linalg.solve(matrices[good], values[good][..., None])[..., 0]
    return result, good


# ---------------------------------------------------------------------------
# Fitting


def _frame(axis):
    other = numpy.eye(3)[numpy.argmin(abs(axis))]
    first = numpy.cross(axis, other)
    first /= numpy.linalg.norm(first)
    return first, numpy.cross(axis, first)


def fitted(kind: str, shape, points, scale: float):
    """Return the shape with the least distances to ``points``; far ones count little."""
    if len(points) > _FIT_POINTS:
        points = points[numpy.random.default_rng(1).choice(len(points), _FIT_POINTS, False)]
    middle = points.mean(axis=0)
    points = points - middle
    if kind == "plane":
        weights = numpy.ones(len(points))
        for _ in range(8):
            center = (weights[:, None] * points).sum(axis=0) / weights.sum()
            rest = points - center
            normal = numpy.linalg.eigh((weights[:, None] * rest).T @ rest)[1][:, 0]
            weights = 1 / numpy.sqrt(1 + (rest @ normal / scale) ** 2)
        if normal @ shape[:3] < 0:
            normal = -normal
        return numpy.r_[normal, normal @ (center + middle)]
    if kind == "sphere":
        start = numpy.r_[shape[:3] - middle, shape[3]]

        def rebuilt(change):
            return change

    else:
        axis = shape[3:6]
        first, second = _frame(axis)
        base = shape[:3] - middle
        if kind == "cylinder":
            base = base - (base @ axis) * axis
            start = numpy.r_[0, 0, 0, 0, shape[6]]

            def rebuilt(change):
                turned = axis + change[2] * first + change[3] * second
                place = base + change[0] * first + change[1] * second
                return numpy.r_[place, turned / numpy.linalg.norm(turned), change[4]]

        else:
            start = numpy.r_[base, 0, 0, shape[6]]

            def rebuilt(change):
                turned = axis + change[3] * first + change[4] * second
                return numpy.r_[change[:3], turned / numpy.linalg.norm(turned), change[5]]

    solution = least_squares(
        lambda change: distance(kind, rebuilt(change), points)[0],
        start,
        loss="soft_l1",
        f_scale=max(scale, 1e-9),
        x_scale="jac",
        max_nfev=40,
    )
    result = rebuilt(solution.x)
    result[:3] += middle
    return result


def _connected(points, reach: float, least: int):
    """Return which points belong to a group of at least ``least`` points."""
    if len(points) < 2:
        return numpy.zeros(len(points), dtype=bool)
    away, near = cKDTree(points).query(points, k=min(9, len(points)), workers=-1)
    good = away[:, 1:] <= reach
    rows = numpy.repeat(numpy.arange(len(points)), near.shape[1] - 1)[good.ravel()]
    graph = coo_matrix(
        (numpy.ones(len(rows)), (rows, near[:, 1:].ravel()[good.ravel()])),
        shape=(len(points), len(points)),
    )
    label = connected_components(graph, directed=False)[1]
    counts = numpy.bincount(label)
    return counts[label] >= max(least, 0.05 * counts.max())


def _is_sound(kind: str, shape, size: float) -> bool:
    if kind in ("sphere", "cylinder"):
        return 0 < shape[-1] < 3 * size
    if kind == "cone":
        return math.radians(1.5) < shape[6] < math.radians(87)
    return True


class Finder:
    """The search in one cloud. ``normals`` can have any sign."""

    def __init__(self, points, normals, limit: float, kinds=KINDS, least: int = 50) -> None:
        self.points, self.normals = points, normals
        self.limit, self.kinds, self.least = limit, kinds, least
        self.spacing = spacing_of(points)
        self.size = float(numpy.linalg.norm(numpy.ptp(points, axis=0)))
        self.random = numpy.random.default_rng(1)

    def on(self, kind: str, shape, chosen, limit: float | None = None):
        """Return which of the points ``chosen`` lie on the shape."""
        away, across = distance(kind, shape, self.points[chosen])
        same = abs(numpy.einsum("ij,ij->i", across, self.normals[chosen]))
        near = (abs(away) < (limit or self.limit)) & (same > _COSINE)
        found = chosen[near]
        return found[_connected(self.points[found], 4 * self.spacing, self.least // 2)]

    def _best(self, left):
        """Return the kind, the shape and the points of what explains most points."""
        points, normals = self.points[left], self.normals[left]
        judges = self.random.choice(len(left), min(_JUDGES, len(left)), replace=False)
        seeds = self.random.choice(len(left), _PROPOSALS)
        reach = min(1024, len(left))
        near = cKDTree(points).query(points[seeds], k=reach, workers=-1)[1]
        # The partners of a seed are near for one half and further away for the other.
        steps = 2 ** self.random.integers(4, max(5, int(math.log2(reach)) + 1), _PROPOSALS)
        picks = self.random.random((_PROPOSALS, 2)) * numpy.minimum(steps, reach)[:, None]
        partners = numpy.take_along_axis(near, picks.astype(int), axis=1)
        groups = numpy.c_[seeds, partners]
        candidates = []
        for kind in self.kinds:
            shapes = _proposed(kind, points[groups], normals[groups], self.size)
            if not len(shapes):
                continue
            votes = _judged(kind, shapes, points[judges], normals[judges], self.limit)
            for index in numpy.argsort(-votes)[:4]:
                candidates.append((int(votes[index]), kind, shapes[index]))
        candidates.sort(key=lambda candidate: -candidate[0])
        results = []
        for _, kind, shape in candidates[:10]:
            found = self.on(kind, shape, left, 1.5 * self.limit)
            for _ in range(3):
                if len(found) < self.least // 2:
                    break
                shape = fitted(kind, shape, self.points[found], self.limit / 3)
                if not _is_sound(kind, shape, self.size):
                    found = found[:0]
                    break
                found = self.on(kind, shape, left)
            if len(found) >= self.least and self._is_even(kind, shape, found):
                results.append((kind, shape, found))
        if not results:
            return None
        most = max(len(found) for _, _, found in results)
        # A flat place is also a part of a large sphere: the simplest kind is right.
        results = [result for result in results if len(result[2]) > 0.93 * most]
        return min(results, key=lambda result: (KINDS.index(result[0]), -len(result[2])))

    def search(self, most: int):
        """Return the shapes as a list of (kind, shape, indices of the points)."""
        left = numpy.arange(len(self.points))
        found = []
        misses = 0
        while len(found) < most and len(left) >= self.least and misses < 6:
            best = self._best(left)
            if best is None:
                misses += 1
                continue
            misses = 0
            found.append(best)
            left = numpy.setdiff1d(left, best[2], assume_unique=True)
        found = self._shared_out(self._joined(found))
        return [item for item in found if len(item[2]) >= self.least and self._is_even(*item)]

    def _is_even(self, kind: str, shape, members) -> bool:
        """Return if the points lie close to the shape, not only anywhere within the limit.

        What is left along sharp edges also fits some small sphere or cone, but badly.
        """
        points = self.points[members]
        # The points next to a sharp edge form a narrow strip across it.
        length = float(numpy.linalg.norm(numpy.ptp(points, axis=0)))
        if len(points) * self.spacing < 2 * length:
            return False
        away = distance(kind, shape, points)[0]
        return float(numpy.sqrt(numpy.mean(away**2))) < 0.4 * self.limit

    def _joined(self, found):
        """Join shapes that are two parts of the same one."""
        result = []
        for kind, shape, members in found:
            for index, (other_kind, other, theirs) in enumerate(result):
                if kind != other_kind or len(self.on(kind, other, members, 2 * self.limit)) < (
                    0.8 * len(members)
                ):
                    continue
                together = numpy.concatenate([theirs, members])
                both = fitted(kind, other, self.points[together], self.limit / 3)
                if len(self.on(kind, both, together)) > 0.95 * len(together):
                    result[index] = kind, both, together
                    break
            else:
                result.append((kind, shape, members))
        return result

    def _shared_out(self, found):
        """Give each point to the shape that is nearest to it, and fit the shapes again."""
        for _ in range(2):
            if not found:
                break
            away = numpy.full((len(found), len(self.points)), numpy.inf)
            for row, (kind, shape, members) in enumerate(found):
                # Only where the shape is, not where its plane or axis goes on.
                reach = cKDTree(self.points[members]).query(
                    self.points, distance_upper_bound=4 * self.spacing, workers=-1
                )[0]
                length, across = distance(kind, shape, self.points)
                same = abs(numpy.einsum("ij,ij->i", across, self.normals))
                good = numpy.isfinite(reach) & (abs(length) < self.limit) & (same > _COSINE)
                away[row, good] = abs(length[good]) + self.limit * (1 - same[good])
            owner = numpy.where(numpy.isfinite(away.min(axis=0)), away.argmin(axis=0), -1)
            again = []
            for row, (kind, shape, _) in enumerate(found):
                members = numpy.flatnonzero(owner == row)
                if len(members) >= self.least // 2:
                    shape = fitted(kind, shape, self.points[members], self.limit / 3)
                    again.append((kind, shape, members))
            found = again
        return sorted(found, key=lambda item: -len(item[2]))


# ---------------------------------------------------------------------------
# Regular directions


def regular(found, points, scale: float, angle: float):
    """Make directions that differ by less than ``angle`` (rad) parallel or square to each other.

    The directions of the document come first, then those with most points. The shapes are fitted
    again with the new directions held.
    """
    known = [numpy.eye(3)[index] for index in (2, 0, 1)]
    result = []
    for kind, shape, members in found:
        if kind == "sphere":
            result.append((kind, shape, members))
            continue
        old = shape[:3] if kind == "plane" else shape[3:6]
        new = _regular_direction(old, known, angle)
        if not any(abs(new @ other) > 1 - 1e-12 for other in known):
            known.append(new)
        result.append((kind, _held(kind, shape, new, points[members], scale), members))
    return result


def _regular_direction(old, known, angle: float):
    for other in known:
        if abs(old @ other) > math.cos(angle):
            return other * numpy.sign(old @ other)
    for other in known:
        if abs(old @ other) < math.sin(angle):
            square = old - (old @ other) * other
            return square / numpy.linalg.norm(square)
    return old


def _held(kind: str, shape, direction, points, scale: float):
    """Fit a shape again whose direction is fixed."""
    if kind == "plane":
        return numpy.r_[direction, numpy.median(points @ direction)]
    first, second = _frame(direction)
    middle = points.mean(axis=0)
    base = shape[:3] - middle
    across = (first, second)
    if kind == "cylinder":
        base = base - (base @ direction) * direction
    else:
        across = (first, second, direction)
    count = len(across)

    def rebuilt(change):
        place = base + sum(step * way for step, way in zip(change, across))
        return numpy.r_[place, direction, change[count]]

    rest = points - middle
    solution = least_squares(
        lambda change: distance(kind, rebuilt(change), rest)[0],
        numpy.r_[numpy.zeros(count), shape[6]],
        loss="soft_l1",
        f_scale=max(scale, 1e-9),
        x_scale="jac",
        max_nfev=40,
    )
    result = rebuilt(solution.x)
    result[:3] += middle
    return result



def inside(count: int, sides, plain, outside):
    """Choose which of ``count`` cells of the space belong to the body.

    ``sides`` has rows (cell, other, area): scanned area whose points say that the first cell is
    inside and the other one outside. ``plain`` has the same rows for area without points, where a
    side of the body is possible but unlikely. The cells in ``outside`` are not in the body. The
    choice that contradicts the least area is a minimum cut.
    """
    source, sink = count, count + 1
    total = sum(row[2] for row in sides) + sum(row[2] for row in plain) or 1.0
    capacity = {}

    def add(first, second, area) -> None:
        capacity[first, second] = capacity.get((first, second), 0) + area / total * 1e8

    for first, second, area in sides:
        add(source, first, area)
        add(second, sink, area)
    for first, second, area in plain:
        add(first, second, 0.5 * area)
        add(second, first, 0.5 * area)
    for cell in outside:
        add(cell, sink, 4 * total)
    places = numpy.array(list(capacity), dtype=int).reshape(-1, 2)
    values = numpy.array([round(value) for value in capacity.values()], dtype=numpy.int32)
    graph = coo_matrix((values, places.T), shape=(count + 2, count + 2)).tocsr()
    rest = graph - maximum_flow(graph, source, sink).flow
    rest.data[rest.data < 0] = 0
    rest.eliminate_zeros()
    reached = breadth_first_order(rest, source, return_predecessors=False)
    return sorted(int(cell) for cell in reached if cell < count)
