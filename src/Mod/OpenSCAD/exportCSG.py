# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2012 Keith Sloan
# SPDX-FileNotice: Part of the FreeCAD project.

################################################################################
#                                                                              #
#   FreeCAD is free software: you can redistribute it and/or modify            #
#   it under the terms of the GNU Lesser General Public License as             #
#   published by the Free Software Foundation, either version 2.1              #
#   of the License, or (at your option) any later version.                     #
#                                                                              #
#   FreeCAD is distributed in the hope that it will be useful,                 #
#   but WITHOUT ANY WARRANTY; without even the implied warranty                #
#   of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.                    #
#   See the GNU Lesser General Public License for more details.                #
#                                                                              #
#   You should have received a copy of the GNU Lesser General Public           #
#   License along with FreeCAD. If not, see https://www.gnu.org/licenses       #
#                                                                              #
################################################################################

################################################################################
#                                                                              #
#   Thanks to shoogen on the FreeCAD forum for programming advice.             #                             #
#                                                                              #
################################################################################

__title__ = "FreeCAD OpenSCAD Workbench - CSG exporter Version"
__author__ = "Keith Sloan <keith@sloan-home.co.uk>"
__url__ = ["http://www.sloan-home.co.uk/Export/Export.html"]

import FreeCAD
from builtins import open as pyopen

if FreeCAD.GuiUp:
    gui = True
else:
    gui = False

#***************************************************************************
# Tailor following to your requirements ( Should all be strings )          *
#fafs = '$fa = 12, $fs = 2'
#convexity = 'convexity = 10'
params = FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/OpenSCAD")
fa = params.GetFloat('exportFa', 12.0)
fs = params.GetFloat('exportFs', 2.0)
conv = params.GetInt('exportConvexity', 10)
convexity = 'convexity = %d' % conv
#***************************************************************************
# Radius values not fixed for value apart from cylinder & Cone
# no doubt there will be a problem when they do implement Value

def mesh2polyhedron(mesh):
    pointstr = ','.join(['[%f,%f,%f]' % tuple(vec) for vec in mesh.Topology[0]])
    trianglestr = ','.join(['[%d,%d,%d]' % tuple(tri) for tri in mesh.Topology[1]])
    #avoid deprecation warning by changing triangles to faces
    #return 'polyhedron ( points = [%s], triangles = [%s]);' % (pointstr, trianglestr)
    return 'polyhedron ( points = [%s], faces = [%s]);' % (pointstr, trianglestr)


def vector2d(v):
    return [v[0],v[1]]


def vertexs2polygon(vertex):
    pointstr = ','.join(['[%f, %f]'  % tuple(vector2d(v.Point)) for v in vertex])
    return 'polygon ( points = [%s], paths = undef, convexity = 1);}' % pointstr


def shape2polyhedron(shape):
    import MeshPart
    return mesh2polyhedron(MeshPart.meshFromShape(Shape=shape,\
        Deflection = params.GetFloat('meshdeflection', 0.0)))


def number(value):
    """Write a number, or a quantity in mm or deg, as short as possible without a loss."""
    value = float(getattr(value, "Value", value))
    if abs(value) < 1e-12:
        return "0"
    return ("%.12f" % value).rstrip("0").rstrip(".")


def vector(values):
    return "[" + ", ".join(number(value) for value in values) + "]"


class Writer:
    """Writes objects with the operations of OpenSCAD, and as polyhedra where it has none."""

    def __init__(self, write, deflection=None, segments=None):
        self.write = write
        self.fafs = '$fa = %s, $fs = %s' % tuple(map(number, segments or (fa, fs)))
        self.deflection = deflection
        self.depth = 0
        self.tessellated = []  # (object, number of facets) of what became a polyhedron
        self.operands = set()  # what is part of another object of the group that is written

    def line(self, text):
        self.write("\t" * self.depth + text + "\n")

    def block(self, head, content):
        self.line(head + " {")
        self.depth += 1
        content()
        self.depth -= 1
        self.line("}")

    def placed(self, matrix, content):
        """Write the content inside a multmatrix, or alone if the matrix does nothing."""
        if matrix == FreeCAD.Matrix():
            content()
            return
        rows = [matrix.A[row:row + 4] for row in (0, 4, 8, 12)]
        self.block("multmatrix([" + ", ".join(map(vector, rows)) + "])", content)

    def object(self, ob):
        """Write an object where its container sees it."""
        self.line("// " + ob.Label.replace("\n", " "))
        special = self.special(ob)
        if special:
            self.placed(ob.Placement.toMatrix(), special)
        elif isgroup(ob):
            content = self.content(ob)
            if not content:
                raise ValueError(ob.Label + " has no geometry to export")
            self.placed(getattr(ob, "Placement", FreeCAD.Placement()).toMatrix(),
                        lambda: self.children("union", content))
        elif ob.isDerivedFrom("Mesh::Feature"):
            self.polyhedron(ob, *ob.Mesh.Topology)
        elif hasattr(ob, "Shape") and not ob.Shape.isNull():
            self.shape(ob, ob.Shape)
        else:
            raise ValueError(ob.Label + " has no geometry to export")

    def content(self, group):
        """Return what to write of a group. Groups without anything to write are left out."""
        return [
            child for child in group.Group
            if child not in self.operands
            and (self.content(child) if isgroup(child) else hassolid(child))]

    def children(self, operation, objects):
        self.block(operation + "()", lambda: [self.object(ob) for ob in objects])

    def special(self, ob):
        """Return what writes the object without its placement, or None if it has to be a
        polyhedron."""
        kind = ob.TypeId.partition("::")[2] if ob.TypeId.startswith("Part::") else ""

        def cylinder(count, height, first, second):
            return lambda: self.line(
                "cylinder($fn = %d, %s, h = %s, r1 = %s, r2 = %s, center = false);"
                % (count, self.fafs, number(height), number(first), number(second)))

        def isprism():
            return not (ob.FirstAngle.Value or ob.SecondAngle.Value)

        if kind == "Box":
            size = vector((ob.Length, ob.Width, ob.Height))
            return lambda: self.line("cube(size = %s, center = false);" % size)
        if kind == "Sphere" and (ob.Angle1.Value, ob.Angle2.Value, ob.Angle3.Value) == (-90, 90, 360):
            return lambda: self.line("sphere($fn = 0, %s, r = %s);" % (self.fafs, number(ob.Radius)))
        if kind == "Cylinder" and ob.Angle.Value == 360 and isprism():
            return cylinder(0, ob.Height, ob.Radius, ob.Radius)
        if kind == "Cone" and ob.Angle.Value == 360:
            return cylinder(0, ob.Height, ob.Radius1, ob.Radius2)
        if kind == "Prism" and isprism():
            return cylinder(ob.Polygon, ob.Height, ob.Circumradius, ob.Circumradius)
        if kind == "Torus" and (ob.Angle1.Value, ob.Angle2.Value, ob.Angle3.Value) == (-180, 180, 360) \
                and ob.Radius1 > ob.Radius2:
            move = FreeCAD.Matrix()
            move.move(FreeCAD.Vector(ob.Radius1.Value, 0, 0))
            return lambda: self.block(
                "rotate_extrude(angle = 360, %s, $fn = 0, %s)" % (convexity, self.fafs),
                lambda: self.placed(move, lambda: self.line(
                    "circle($fn = 0, %s, r = %s);" % (self.fafs, number(ob.Radius2)))))
        if kind == "Cut":
            return lambda: self.children("difference", (ob.Base, ob.Tool))
        if kind == "Fuse":
            return lambda: self.children("union", (ob.Base, ob.Tool))
        if kind == "Common":
            return lambda: self.children("intersection", (ob.Base, ob.Tool))
        if kind == "MultiFuse":
            return lambda: self.children("union", ob.Shapes)
        if kind == "MultiCommon" and ob.Behavior == "CommonOfAllShapes":
            return lambda: self.children("intersection", ob.Shapes)
        if kind == "Compound" and all(map(hassolid, ob.Links)):
            return lambda: self.children("union", ob.Links)
        if kind == "Mirroring" and not ob.MirrorPlane:
            from OpenSCADUtils import mirror2mat
            matrix = mirror2mat(ob.Normal, ob.Base)
            return lambda: self.placed(matrix, lambda: self.object(ob.Source))
        if kind == "Extrusion":
            return self.extrusion(ob)
        return None

    def extrusion(self, ob):
        """A straight extrusion of a flat area in the XY plane with straight edges."""
        base = getattr(ob.Base, "Shape", None)
        shape = ob.Shape.copy()
        shape.Placement = FreeCAD.Placement()
        if base is None or not base.Faces or ob.TaperAngle.Value or ob.TaperAngleRev.Value:
            return None
        if any(edge.Curve.TypeId != "Part::GeomLine" for edge in base.Edges):
            return None
        box, flat = shape.BoundBox, base.BoundBox
        if max(abs(flat.ZMin), abs(flat.ZMax)) > 1e-7 or box.ZLength < 1e-7:
            return None
        if any((getattr(box, name) - getattr(flat, name)) > 1e-6
               for name in ("XLength", "YLength")) or abs(box.XMin - flat.XMin) > 1e-6 \
                or abs(box.YMin - flat.YMin) > 1e-6:
            return None

        def polygons():
            for face in base.Faces:
                points, paths = [], []
                wires = [face.OuterWire] + [w for w in face.Wires if not w.isSame(face.OuterWire)]
                for wire in wires:
                    corners = [vertex.Point for vertex in wire.OrderedVertexes]
                    paths.append(list(range(len(points), len(points) + len(corners))))
                    points.extend(corners)
                self.line("polygon(points = [%s], paths = %s, convexity = %d);" % (
                    ", ".join(vector((point.x, point.y)) for point in points), paths, conv))

        move = FreeCAD.Matrix()
        move.move(FreeCAD.Vector(0, 0, box.ZMin))
        return lambda: self.placed(move, lambda: self.block(
            "linear_extrude(height = %s, center = false, %s, scale = [1, 1], $fn = 0, %s)"
            % (number(box.ZLength), convexity, self.fafs), polygons))

    def shape(self, ob, shape):
        """Write each solid as a polyhedron. The placement is in the points."""
        solids = shape.Solids
        if not solids:
            raise ValueError(ob.Label + " is not solid")

        def write():
            for solid in solids:
                outer = solid.OuterShell
                shells = [outer] + [shell for shell in solid.Shells if not shell.isSame(outer)]
                if len(shells) == 1:
                    self.polyhedron(ob, *self.triangles(solid))
                    continue
                # A cavity is a body of its own that is taken away
                self.block("difference()", lambda: [
                    self.polyhedron(ob, *self.triangles(outward(shell))) for shell in shells])

        if len(solids) == 1:
            write()
        else:
            self.block("union()", write)

    def triangles(self, solid):
        from OpenSCADUtils import meshtolerance
        deflection = self.deflection or params.GetFloat('meshdeflection', 0.0) or \
            2 * meshtolerance(solid)
        # A copy, since the original may have a finer triangulation for the display. The mesh
        # joins the points that the faces share.
        import MeshPart
        mesh = MeshPart.meshFromShape(
            Shape=solid.copy(), LinearDeflection=deflection, AngularDeflection=0.131)
        mesh.removeDuplicatedPoints()
        return mesh.Topology

    def polyhedron(self, ob, points, facets):
        if not facets:
            raise ValueError(ob.Label + " has no geometry to export")
        self.tessellated.append((ob, len(facets)))
        # OpenSCAD wants the corners clockwise seen from outside, FreeCAD has them the other way
        self.line("polyhedron(points = [%s], faces = [%s], convexity = %d);" % (
            ", ".join(map(vector, points)),
            ", ".join("[%d, %d, %d]" % (a, c, b) for a, b, c in facets), conv))


def outward(shell):
    import Part
    solid = Part.Solid(shell)
    if solid.Volume < 0:
        solid.reverse()
    return solid


def isgroup(ob):
    return ob.isDerivedFrom("App::Part") or ob.TypeId == "App::DocumentObjectGroup"


# The result of these takes the place of what they are made of.
REPLACING = {"Part::" + kind for kind in (
    "Cut", "Fuse", "Common", "MultiFuse", "MultiCommon", "Compound",
    "Fillet", "Chamfer", "Thickness")}


def members(group):
    """Return all objects in a group and in the groups inside."""
    found = []
    for child in group.Group:
        found.append(child)
        if isgroup(child):
            found.extend(members(child))
    return found


def sources(ob):
    """Return the objects that an object is made of, not those that only give it its place."""
    def objects(value):
        if isinstance(value, (tuple, list)):
            return [ob for item in value for ob in objects(item)]
        return [value] if isinstance(value, FreeCAD.DocumentObject) else []

    return [
        source for name in ob.PropertiesList
        if "Link" in ob.getTypeIdOfProperty(name) and name not in ("AttachmentSupport", "Support")
        for source in objects(getattr(ob, name))]


def operands(group):
    """Return what must not be written beside the other objects of a group.

    The operands of a boolean operation lie in the same group as its result. Other operations,
    such as a mirror, can leave their source in place; then it is visible.
    """
    return {
        source for ob in members(group) if not isgroup(ob)
        for source in sources(ob)
        if ob.TypeId in REPLACING or (hassolid(ob) and not source.Visibility)}


def hassolid(ob):
    if ob.isDerivedFrom("Mesh::Feature"):
        return ob.Mesh.CountFacets > 0
    shape = getattr(ob, "Shape", None)
    return hasattr(shape, "Solids") and bool(shape.Solids)


def export(exportList, filename, deflection=None, segments=None):
    """called when FreeCAD exports a file. Returns [(object, facets)] of what became a mesh.

    segments is ($fa, $fs): the largest angle and the least length of the segments in which
    OpenSCAD divides circles.
    """
    lines = []
    writer = Writer(lines.append, deflection, segments)
    for ob in exportList:
        writer.operands = operands(ob) if isgroup(ob) else set()
        parent = ob.getParentGeoFeatureGroup()
        outer = parent.getGlobalPlacement() if parent else FreeCAD.Placement()
        writer.placed(outer.toMatrix(), lambda: writer.object(ob))
    # Only write the file if all went well
    with pyopen(filename, 'w', encoding="utf8") as csg:
        csg.write("// CSG file generated from FreeCAD %s\n" % '.'.join(FreeCAD.Version()[0:3]))
        csg.writelines(lines)
    FreeCAD.Console.PrintMessage("successfully exported" + " " + filename + "\n")
    return writer.tessellated
