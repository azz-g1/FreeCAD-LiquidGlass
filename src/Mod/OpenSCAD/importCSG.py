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
#   Thanks to shoogen on the FreeCAD forum and                                 #
#   Peter Li for programming advice and some code.                             #
#                                                                              #
################################################################################

# -*- coding: utf8 -*-

__title__ = "FreeCAD OpenSCAD Workbench - CSG importer"
__author__ = "Keith Sloan <keith@sloan-home.co.uk>"
__url__ = ["http://www.sloan-home.co.uk/ImportCSG"]

printverbose = False

import io
import os
import re

import xml.sax

import FreeCAD
import Part
import Draft

from OpenSCADFeatures import *
from OpenSCADUtils import *


import ply.lex as lex
import ply.yacc as yacc

params = FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/OpenSCAD")
printverbose = params.GetBool('printVerbose', False)

if FreeCAD.GuiUp:
    gui = True
else:
    if printverbose: print("FreeCAD Gui not present.")
    gui = False

hassetcolor = []
colored = set()  # names of the objects that color() is about
alreadyhidden = []
original_root_objects = []
background_objects = []
# What the last import could not take over exactly
notes = []

# Get the token map from the lexer. This is required.
import tokrules
from tokrules import tokens
from builtins import open as pyopen

translate = FreeCAD.Qt.translate


class CSGSyntaxError(ValueError):
    """The file is not written in the CSG format, or uses something unknown."""


class Children(list):
    """The objects of a block. A child without geometry has no object, but it counts:
    nothing minus something is nothing, and so is the intersection with nothing."""

    def __init__(self, objects, empty):
        super().__init__(objects)
        self.first_is_empty = empty
        self.one_is_empty = empty


def note(text):
    """Remember and show that something is not exactly as in OpenSCAD."""
    if text not in notes:
        notes.append(text)
        FreeCAD.Console.PrintWarning(text + '\n')


def located(name):
    """Return the path of a file that the model uses.

    Its name is relative to the model, or to the CSG file that OpenSCAD made from it.
    """
    for folder in (pathName, csgFolder):
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            return path
    raise ValueError(f"The file {name} is missing")


def usefeature():
    return FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/OpenSCAD").\
        GetBool('useMultmatrixFeature', True)


def is_round(n):
    """Say if a circle with $fn = n becomes a true circle instead of a polygon."""
    fnmax = FreeCAD.ParamGet(\
        "User parameter:BaseApp/Preferences/Mod/OpenSCAD").\
        GetInt('useMaxFN', 16)
    return n < 3 or fnmax != 0 and n > fnmax


def shallHide(subject):
    for obj in subject.OutListRecursive:
        if "Matrix_Union" in str(obj.FullName):
            return False
        if "Extrude" in str(obj.FullName):
            return True
    return False


def setColorRecursively(obj, color, transp):
    '''
    For some reason a part made by cutting or fusing other parts do not have a color
    unless its constituents are also colored. This code sets colors for those
    constituents unless already set elsewhere.
    '''
    obj.ViewObject.ShapeColor = color
    obj.ViewObject.Transparency = transp
    colored.add(obj.Name)
    # Add any other relevant features to this list
    boolean_features = ["Part::Fuse", "Part::MultiFuse", "Part::Cut",
                        "Part::Common", "Part::MultiCommon"]
    if obj.TypeId in boolean_features:
        for currentObject in obj.OutList:
            if printverbose: print(f"Fixing up colors for: {currentObject.FullName}")
            if currentObject not in hassetcolor:
                setColorRecursively(currentObject, color, transp)


def hidemanyedges(obj):
    """Show the facets of a hull or Minkowski sum without the lines between them."""
    if hasattr(obj, "Operation") and len(obj.Shape.Faces) > 200:
        obj.ViewObject.DisplayMode = "Shaded"


def inheritColors():
    """Give the results the color of what they are made from, as OpenSCAD shows them."""
    done = {}

    def visit(obj):
        if obj.Name in done:
            return done[obj.Name]
        sources = [obj.Base] if obj.TypeId == "Part::Cut" else obj.OutList
        colors = {visit(source) for source in sources if hasattr(source, "Shape")}
        if obj.Name in colored:
            color = tuple(obj.ViewObject.ShapeColor[:3]), obj.ViewObject.Transparency
        else:
            color = colors.pop() if len(colors) == 1 else None
            if color:
                obj.ViewObject.ShapeColor, obj.ViewObject.Transparency = color
            elif colors:
                note("Parts of different colors have one color after they are united")
        done[obj.Name] = color
        return color

    if colored:
        for root_object in doc.RootObjects:
            if root_object not in original_root_objects and hasattr(root_object, "Shape"):
                visit(root_object)


def fixVisibility():
    # After an import, only the remaining root objects that we created should be visible, not any
    # of their individual component objects. But make sure to only handle the ones we just imported,
    # not anything that already existed. And objects that exist at the toplevel without any
    # children are ignored.
    for root_object in doc.RootObjects:
        if root_object not in original_root_objects:
            root_object.ViewObject.Visibility = True
            for obj in root_object.OutListRecursive:
                obj.ViewObject.Visibility = False
            hidemanyedges(root_object)
    for obj in background_objects:
        obj.ViewObject.Transparency = 75

def open(filename):
    "called when freecad opens a file."
    global doc
    global pathName
    original_root_objects.clear()
    docname = os.path.splitext(os.path.basename(filename))[0]
    doc = FreeCAD.newDocument(docname)
    if filename.lower().endswith('.scad'):
        tmpfile = callopenscad(filename)
        pathName = os.path.dirname(os.path.normpath(filename))
        processcsg(tmpfile)
        try:
            os.unlink(tmpfile)
        except OSError:
            pass
    else:
        pathName = os.path.dirname(os.path.normpath(filename))
        processcsg(filename)
    return doc


def insert(filename, docname):
    "called when freecad imports a file"
    global doc
    global pathName
    groupname_unused = os.path.splitext(os.path.basename(filename))[0]
    original_root_objects.clear()
    try:
        doc = FreeCAD.getDocument(docname)
        for obj in doc.RootObjects:
            original_root_objects.append(obj)
    except NameError:
        doc = FreeCAD.newDocument(docname)
    if filename.lower().endswith('.scad'):
        tmpfile = callopenscad(filename)
        pathName = os.path.dirname(os.path.normpath(filename))
        processcsg(tmpfile)
        try:
            os.unlink(tmpfile)
        except OSError:
            pass
    else:
        pathName = os.path.dirname(os.path.normpath(filename))
        processcsg(filename)

def processcsg(filename):
    global doc
    global csgFolder
    csgFolder = os.path.dirname(os.path.realpath(filename))

    notes.clear()
    background_objects.clear()
    with io.open(filename, 'r', encoding="utf8") as f:
        text = f.read()
    lexer = lex.lex(module=tokrules, errorlog=lex.NullLogger())
    lexer.lineno = 1

    # Build the parser
    # Disable generation of debug ('parser.out') and table cache ('parsetab.py'),
    # as it requires a writable location
    parser = yacc.yacc(debug=False, write_tables=False, errorlog=yacc.NullLogger())

    # Draft and some importers work in the active document
    active = FreeCAD.ActiveDocument
    FreeCAD.setActiveDocument(doc.Name)
    try:
        result = parser.parse(text, lexer=lexer)
        if printverbose:
            print('End Parser')
            print(result)
        doc.recompute()
        if gui:
            inheritColors()
            fixVisibility()
    finally:
        hassetcolor.clear()
        colored.clear()
        alreadyhidden.clear()
        if active is not None and active.Name in FreeCAD.listDocuments():
            FreeCAD.setActiveDocument(active.Name)
    FreeCAD.Console.PrintMessage('End processing CSG file\n')

def p_block_list_(p):
    '''
    block_list : statement
               | block_list statement
               | statementwithmod
               | block_list statementwithmod
    '''

    objects = p[len(p) - 1]
    background = objects is None  # It takes no part in the model at all
    if len(p) > 2 and isinstance(p[1], Children):
        p[0] = p[1]
        if not background:
            p[0].extend(objects)
            p[0].one_is_empty = p[0].one_is_empty or not objects
    elif not background:
        p[0] = Children(objects, not objects)
    else:
        p[0] = []

def p_render_action(p):
    'render_action : render LPAREN keywordargument_list RPAREN OBRACE block_list EBRACE'
    p[0] = united(p[6], "Render")


def united(objects, name):
    """Return the objects of a block as a list with at most one object."""
    if len(objects) < 2:
        return list(objects)
    for obj in objects:
        checkObjShape(obj)
    return [fuse(objects, name)]

def p_group_action1(p):
    'group_action1 : group LPAREN RPAREN OBRACE block_list EBRACE'
    p[0] = united(p[5], "Group")

def p_group_action2(p):
    'group_action2 : group LPAREN RPAREN SEMICOL'
    if printverbose: print("Group2")
    p[0] = []


def p_boolean(p):
    '''
    boolean : true
            | false
    '''
    p[0] = p[1]


def p_stripped_string(p):
    'stripped_string : STRING'
    p[0] = re.sub(r'\\(.)', lambda m: {'n': '\n', 't': '\t', 'r': '\r'}.get(m[1], m[1]), p[1][1:-1])


def p_statement(p):
    '''statement : part
                 | operation
                 | multmatrix_action
                 | group_action1
                 | group_action2
                 | color_action
                 | render_action
                 | not_supported
    '''
    p[0] = p[1]


def p_anymodifier(p):
    '''anymodifier : MODIFIERBACK
                   | MODIFIERDEBUG
                   | MODIFIERROOT
                   | MODIFIERDISABLE
    '''
    # just return the plain modifier for now
    # has to be changed when the modifiers are implemented
    # please note that disabled objects usually are stripped of the CSG output during compilation
    p[0] = p[1]


def p_statementwithmod(p):
    '''statementwithmod : anymodifier statement'''
    # Only the background modifier changes the model: what it marks is only shown
    if p[1] == '%':
        for obj in p[2]:
            obj.Label = p[1] + obj.Label
            background_objects.append(obj)
        if p[2]:
            note("Objects marked with % do not belong to the model; they stay as separate objects")
        p[0] = None
    else:
        p[0] = p[2]

def p_part(p):
    '''
    part : sphere_action
         | cylinder_action
         | cube_action
         | circle_action
         | square_action
         | text_action
         | polygon_action_nopath
         | polygon_action_plus_path
         | polyhedron_action
         '''
    p[0] = p[1]


def p_2d_point(p):
    '2d_point : OSQUARE NUMBER COMMA NUMBER ESQUARE'
    global points_list
    if printverbose: print("2D Point")
    p[0] = [float(p[2]), float(p[4])]


def p_points_list_2d(p):
    '''
    points_list_2d : 2d_point COMMA
                   | points_list_2d 2d_point COMMA
                   | points_list_2d 2d_point
                   '''
    if p[2] == ',':
        p[0] = [p[1]]
    else:
        if printverbose:
            print(p[1])
            print(p[2])
        p[1].append(p[2])
        p[0] = p[1]


def p_3d_point(p):
    '3d_point : OSQUARE NUMBER COMMA NUMBER COMMA NUMBER ESQUARE'
    global points_list
    if printverbose: print("3d point")
    p[0] = [p[2], p[4], p[6]]


def p_points_list_3d(p):
    '''
    points_list_3d : 3d_point COMMA
               | points_list_3d 3d_point COMMA
               | points_list_3d 3d_point
               '''
    if p[2] == ',':
        if printverbose: print("Start List")
        if printverbose: print(p[1])
        p[0] = [p[1]]
    else:
        if printverbose: print(p[1])
        if printverbose: print(p[2])
        p[1].append(p[2])
        p[0] = p[1]
    if printverbose: print(p[0])

def p_path_points(p):
    '''
    path_points : NUMBER COMMA
                | path_points NUMBER COMMA
                | path_points NUMBER
                '''

    if p[2] == ',':
        p[0] = [int(p[1])]
    else:
        p[1].append(int(p[2]))
        p[0] = p[1]


def p_path_list(p):
    'path_list : OSQUARE path_points ESQUARE'
    p[0] = p[2]


def p_path_set(p):
    '''
    path_set : path_list
             | path_set COMMA path_list
             '''
    if len(p) == 2:
        p[0] = [p[1]]
    else:
        p[1].append(p[3])
        p[0] = p[1]

def p_operation(p):
    '''
    operation : difference_action
              | intersection_action
              | union_action
              | rotate_extrude_action
              | linear_extrude_with_transform
              | rotate_extrude_file
              | import_file1
              | resize_action
              | surface_action
              | projection_action
              | hull_action
              | minkowski_action
              | offset_action
              '''
    p[0] = p[1]

def placeholder(name, children, arguments):
    from OpenSCADFeatures import OpenSCADPlaceholder
    newobj=doc.addObject("Part::FeaturePython",name)
    OpenSCADPlaceholder(newobj, children, str(arguments))
    if gui:
        if FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/OpenSCAD").\
            GetBool('useViewProviderTree', True):
            from OpenSCADFeatures import ViewProviderTree
            ViewProviderTree(newobj.ViewObject)
        else:
            newobj.ViewObject.Proxy = 0
    #don't hide the children
    return newobj

def CGALFeatureObj(name, children,arguments=[]):
    myobj=doc.addObject("Part::FeaturePython", name)
    CGALFeature(myobj, name, children, str(arguments))
    if gui:
        for subobj in children:
            subobj.ViewObject.hide()
        if FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/OpenSCAD").\
            GetBool('useViewProviderTree', True):
            from OpenSCADFeatures import ViewProviderTree
            ViewProviderTree(myobj.ViewObject)
        else:
            myobj.ViewObject.Proxy = 0
    return myobj

def p_offset_action(p):
    'offset_action : offset LPAREN keywordargument_list RPAREN OBRACE block_list EBRACE'
    if len(p[6]) == 0:
        p[0] = []
        return
    subobj = united(p[6], "Offset Union")[0]
    if 'r' in p[3]:
        offset = float(p[3]['r'])
    if 'delta' in p[3]:
        offset = float(p[3]['delta'])
        if p[3].get('chamfer') == 'true':
            note("offset with chamfer has sharp corners")
    checkObjShape(subobj)
    newobj = doc.addObject("Part::Offset2D",'Offset2D')
    newobj.Source = subobj
    newobj.Value = offset
    if 'r' in p[3]:
        newobj.Join = 0
    else:
        newobj.Join = 2
    newobj.recompute()
    if gui:
        subobj.ViewObject.hide()
    p[0] = [newobj]

def checkObjShape(obj):
    if hasattr(obj, 'Shape'):
        if obj.Shape.isNull():
            obj.recompute(True)
        if obj.Shape.isNull():
            print(f'Recompute failed : {obj.Name}')
    else:
        print(f"obj {obj} has no Shape")

def p_hull_action(p):
    'hull_action : hull LPAREN RPAREN OBRACE block_list EBRACE'
    p[0] = combined(p[1], p[5], [])


def combined(name, children, arguments):
    if not children:
        return []
    for obj in children:
        checkObjShape(obj)
    return [CGALFeatureObj(name, children, arguments)]

def p_minkowski_action(p):
    '''
    minkowski_action : minkowski LPAREN keywordargument_list RPAREN OBRACE block_list EBRACE
                     | minkowski LPAREN RPAREN OBRACE block_list EBRACE'''
    p[0] = combined(p[1], p[len(p) - 2], p[3] if len(p) > 7 else [])

def p_resize_action(p):
    '''
    resize_action : resize LPAREN keywordargument_list RPAREN OBRACE block_list EBRACE '''
    if not p[6]:
        p[0] = []
        return
    part = united(p[6], "Resize Union")[0]
    checkObjShape(part)
    box = part.Shape.optimalBoundingBox(False)
    old_size = [box.XLength, box.YLength, box.ZLength]
    new_size = [float(size) for size in p[3]['newsize']]
    auto = [flag in ('1', 'true') for flag in p[3].get('auto', ['0', '0', '0'])]
    # The other directions keep the proportions to the largest given size
    largest = new_size.index(max(new_size))
    ratio = new_size[largest] / old_size[largest] if old_size[largest] > 1e-9 else 1.0
    scale = [1.0, 1.0, 1.0]
    for r in range(0,3):
        if new_size[r] > 0 and old_size[r] > 1e-9:
            scale[r] = new_size[r] / old_size[r]
        elif auto[r] and ratio > 0:
            scale[r] = ratio
    transform_matrix = FreeCAD.Matrix()
    transform_matrix.scale(FreeCAD.Vector(*scale))
    p[0] = [transformed(part, transform_matrix)]


def transformed(part, matrix):
    '''Return an object with the shape of part, stretched or sheared by the matrix.'''
    checkObjShape(part)
    if usefeature():
        new_part = doc.addObject("Part::FeaturePython", 'Matrix_Deformation')
        MatrixTransform(new_part, matrix, part)
        if gui:
            if FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/OpenSCAD").\
                GetBool('useViewProviderTree', True):
                from OpenSCADFeatures import ViewProviderTree
                ViewProviderTree(new_part.ViewObject)
            else:
                new_part.ViewObject.Proxy = 0
            part.ViewObject.hide()
        new_part.recompute()
    else:
        new_part = doc.addObject("Part::Feature", "Matrix_Deformation")
        new_part.Shape = part.Shape.transformGeometry(matrix)
        removesubtree([part])
    return new_part

def p_not_supported(p):
    '''
    not_supported : glide LPAREN keywordargument_list RPAREN OBRACE block_list EBRACE
                  | subdiv LPAREN keywordargument_list RPAREN OBRACE block_list EBRACE
                  '''
    note(f"{p[1]} is not supported; its place is empty")
    p[0] = [placeholder(p[1],p[6],p[3])]

def p_size_vector(p):
    'size_vector : OSQUARE NUMBER COMMA NUMBER COMMA NUMBER ESQUARE'
    if printverbose: print("size vector")
    p[0] = [p[2],p[4],p[6]]

def p_keywordargument(p):
    '''keywordargument : ID EQ boolean
    | ID EQ NUMBER
    | ID EQ size_vector
    | ID EQ vector
    | ID EQ 2d_point
    | text EQ stripped_string
    | ID EQ stripped_string
    | ID EQ undef
     '''
    p[0] = (p[1],p[3])
    if printverbose: print(p[0])

def p_keywordargument_list(p):
    '''
    keywordargument_list : keywordargument
               | keywordargument_list COMMA keywordargument
    '''
    if len(p) == 2:
        p[0] = {p[1][0] : p[1][1]}
    else:
        p[1][p[3][0]] = p[3][1]
        p[0]=p[1]

def p_color_action(p):
    'color_action : color LPAREN vector RPAREN OBRACE block_list EBRACE'
    import math
    if printverbose: print("Color")
    color = tuple([float(f) for f in p[3][:3]]) #RGB
    transp = 100 - int(math.floor(100*float(p[3][3]))) #Alpha
    # One object: a difference would take only the first of several as its base
    p[0] = united(p[6], "Color Union")
    if gui:
        for obj in p[0]:
            if shallHide(obj):
                if "Group" in obj.FullName:
                    obj.ViewObject.Visibility=False
                    alreadyhidden.append(obj)
            setColorRecursively(obj, color, transp)
            hassetcolor.append(obj)

# Error rule for syntax errors
def p_error(p):
    if p is None:
        raise CSGSyntaxError("the file ends too early or is empty")
    known = p.type not in ('ID', 'STRING')
    raise CSGSyntaxError(f"line {p.lineno}: "
                         + (f"unexpected {p.value!r}" if known else f"{p.value} is not known here"))

def fuse(lst,name):
    global doc
    if printverbose: print("Fuse")
    if printverbose: print(lst)
    if len(lst) == 0:
        myfuse = placeholder('group',[],'{}')
    elif len(lst) == 1:
        return lst[0]
    # Is this Multi Fuse
    elif len(lst) > 2:
        if printverbose: print("Multi Fuse")
        myfuse = doc.addObject('Part::MultiFuse',name)
        myfuse.Shapes = lst
        if gui:
            for subobj in myfuse.Shapes:
                subobj.ViewObject.hide()
    else:
        if printverbose: print("Single Fuse")
        myfuse = doc.addObject('Part::Fuse',name)
        myfuse.Base = lst[0]
        myfuse.Tool = lst[1]
        checkObjShape(myfuse.Base)
        checkObjShape(myfuse.Tool)
        myfuse.Shape = myfuse.Base.Shape.fuse(myfuse.Tool.Shape)
        if gui:
            myfuse.Base.ViewObject.hide()
            myfuse.Tool.ViewObject.hide()
    myfuse.Placement = FreeCAD.Placement()
    return myfuse

def p_empty_union_action(p):
    '''union_action : union LPAREN RPAREN SEMICOL
                    | difference LPAREN RPAREN SEMICOL
                    | intersection LPAREN RPAREN SEMICOL
                    | hull LPAREN RPAREN SEMICOL
                    | render LPAREN keywordargument_list RPAREN SEMICOL
                    | minkowski LPAREN keywordargument_list RPAREN SEMICOL
                    | offset LPAREN keywordargument_list RPAREN SEMICOL
                    | resize LPAREN keywordargument_list RPAREN SEMICOL
                    | projection LPAREN keywordargument_list RPAREN SEMICOL
                    | linear_extrude LPAREN keywordargument_list RPAREN SEMICOL
                    | color LPAREN vector RPAREN SEMICOL
                    | multmatrix LPAREN matrix RPAREN SEMICOL'''
    # Older files name the file to extrude instead of a child
    if p[1] == 'linear_extrude' and p[3].get('file'):
        raise CSGSyntaxError("linear_extrude of a file is not supported; extrude import() instead")
    p[0] = []

def p_union_action(p):
    'union_action : union LPAREN RPAREN OBRACE block_list EBRACE'
    p[0] = united(p[5], p[1])

def p_difference_action(p):
    'difference_action : difference LPAREN RPAREN OBRACE block_list EBRACE'
    children = p[5]
    if not children or children.first_is_empty:
        if children:
            note("A difference starts with nothing, so it is empty")
            removesubtree(children)
        p[0] = []
    elif len(children) == 1:
        p[0] = list(children)
    else:
        mycut = doc.addObject('Part::Cut',p[1])
        mycut.Base = children[0]
        mycut.Tool = united(children[1:], 'union')[0]
        checkObjShape(mycut.Base)
        checkObjShape(mycut.Tool)
        if gui:
            mycut.Base.ViewObject.hide()
            mycut.Tool.ViewObject.hide()
        p[0] = [mycut]

def p_intersection_action(p):
    'intersection_action : intersection LPAREN RPAREN OBRACE block_list EBRACE'
    children = p[5]
    if not children or children.one_is_empty:
        if children:
            note("An intersection has a child that is empty, so it is empty")
            removesubtree(children)
        p[0] = []
        return
    if len(children) == 1:
        p[0] = list(children)
        return
    for obj in children:
        checkObjShape(obj)
    if len(children) > 2:
        mycommon = doc.addObject('Part::MultiCommon',p[1])
        mycommon.Behavior = "CommonOfAllShapes"
        mycommon.Shapes = list(children)
    else:
        mycommon = doc.addObject('Part::Common',p[1])
        mycommon.Base, mycommon.Tool = children
    mycommon.recompute()
    if gui:
        for subobj in children:
            subobj.ViewObject.hide()
    p[0] = [mycommon]

def process_rotate_extrude(obj, angle):
    newobj=doc.addObject("Part::FeaturePython",'RefineRotateExtrude')
    RefineShape(newobj,obj)
    if gui:
        if FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/OpenSCAD").\
            GetBool('useViewProviderTree', True):
            from OpenSCADFeatures import ViewProviderTree
            ViewProviderTree(newobj.ViewObject)
        else:
            newobj.ViewObject.Proxy = 0
        obj.ViewObject.hide()
    myrev = doc.addObject("Part::Revolution","RotateExtrude")
    myrev.Source = newobj
    myrev.Axis = (0.00,1.00,0.00)
    myrev.Base = (0.00,0.00,0.00)
    myrev.Angle = angle
    myrev.Placement = FreeCAD.Placement(FreeCAD.Vector(),FreeCAD.Rotation(0,0,90))
    if gui:
        newobj.ViewObject.hide()
    return myrev

def process_rotate_extrude_prism(obj, angle, n):
    newobj=doc.addObject("Part::FeaturePython",'PrismaticToroid')
    PrismaticToroid(newobj, obj, angle, n)
    newobj.Placement=FreeCAD.Placement(FreeCAD.Vector(),FreeCAD.Rotation(0,0,90))
    if gui:
        if FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/OpenSCAD").\
            GetBool('useViewProviderTree', True):
            from OpenSCADFeatures import ViewProviderTree
            ViewProviderTree(newobj.ViewObject)
        else:
            newobj.ViewObject.Proxy = 0
        obj.ViewObject.hide()
    return newobj

def p_rotate_extrude_action(p):
    'rotate_extrude_action : rotate_extrude LPAREN keywordargument_list RPAREN OBRACE block_list EBRACE'
    if printverbose: print("Rotate Extrude")
    angle = 360.0
    if 'angle' in p[3]:
        angle = float(p[3]['angle'])
    n = int(round(float(p[3].get('$fn', 0))))
    if not p[6]:
        p[0] = []
        return
    part = united(p[6], "Rotate Extrude Union")[0]
    checkObjShape(part)
    if is_round(n):
        newobj = process_rotate_extrude(part,angle)
    else:
        newobj = process_rotate_extrude_prism(part,angle,n)
    if 'start' in p[3]:
        turn = FreeCAD.Rotation(FreeCAD.Vector(0,0,1), float(p[3]['start']))
        newobj.Placement = FreeCAD.Placement(FreeCAD.Vector(), turn).multiply(newobj.Placement)
    p[0] = [newobj]
    if printverbose: print("End Rotate Extrude")

def p_rotate_extrude_file(p):
    'rotate_extrude_file : rotate_extrude LPAREN keywordargument_list RPAREN SEMICOL'
    if printverbose: print("Rotate Extrude File")
    angle = 360.0
    if 'angle' in p[3]:
        angle = float(p[3]['angle'])
    filen,ext = p[3]['file'] .rsplit('.',1)
    obj = process_import_file(filen,ext,p[3].get('layer',''))
    n = int(round(float(p[3].get('$fn', 0))))
    if is_round(n):
        p[0] = [process_rotate_extrude(obj,angle)]
    else:
        p[0] = [process_rotate_extrude_prism(obj,angle,n)]
    if printverbose: print("End Rotate Extrude File")

def process_linear_extrude(obj,h) :
    #if gui:
    newobj = doc.addObject("Part::FeaturePython",'RefineLinearExtrude')
    RefineShape(newobj,obj)#mylinear)
    if gui:
        if FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/OpenSCAD").\
            GetBool('useViewProviderTree', True):
            from OpenSCADFeatures import ViewProviderTree
            ViewProviderTree(newobj.ViewObject)
        else:
            newobj.ViewObject.Proxy = 0
        obj.ViewObject.hide()
        #mylinear.ViewObject.hide()
    mylinear = doc.addObject("Part::Extrusion","LinearExtrude")
    mylinear.Base = newobj #obj
    mylinear.Dir = (0,0,h)
    mylinear.Placement=FreeCAD.Placement()
    # V17 change to False mylinear.Solid = True
    mylinear.Solid = False
    if gui:
        newobj.ViewObject.hide()
    return mylinear

def process_linear_extrude_with_transform(base,height,twist,scale) :
    newobj = doc.addObject("Part::FeaturePython",'transform_extrude')
    # base is a FreeCAD Object, height & twist are floats, scale is a two-component vector of floats
    Twist(newobj,base,height,-twist,scale)
    if gui:
        if FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/OpenSCAD").\
            GetBool('useViewProviderTree', True):
            from OpenSCADFeatures import ViewProviderTree
            ViewProviderTree(newobj.ViewObject)
        else:
            newobj.ViewObject.Proxy = 0
    return newobj

def p_linear_extrude_with_transform(p):
    'linear_extrude_with_transform : linear_extrude LPAREN keywordargument_list RPAREN OBRACE block_list EBRACE'
    if printverbose: print("Linear Extrude With Transform")
    h = float(p[3]['height'])
    if printverbose: print("Height : ",h)
    s = [1.0,1.0]
    t = 0.0
    if 'scale' in p[3]:
        if isinstance(p[3]['scale'], str):
            s = [float(p[3]['scale']), float(p[3]['scale'])]
        else:
            s = [float(p[3]['scale'][0]), float(p[3]['scale'][1])]
        if printverbose: print ("Scale: " + str(s))
    if 'twist' in p[3]:
        t = float(p[3]['twist'])
        if printverbose: print("Twist : ",t)
    # Test if null object like from null text
    if len(p[6]) == 0 or h <= 0 :
        removesubtree(p[6])
        p[0] = []
        return
    obj = united(p[6], "Linear Extrude Union")[0]
    checkObjShape(obj)
    if 'v' in p[3]:
        along = FreeCAD.Vector(*(float(value) for value in p[3]['v']))
        if along.x or along.y or along.z <= 0:
            note("linear_extrude goes straight up instead of along v")
    if t != 0.0 or s[0] != 1.0 or s[1] != 1.0:
        newobj = process_linear_extrude_with_transform(obj,h,t,s)
    else:
        newobj = process_linear_extrude(obj,h)
    if p[3].get('center','false')=='true' :
        center(newobj,0,0,h)
    p[0] = [newobj]
    if gui:
        obj.ViewObject.hide()
    if printverbose: print("End Linear Extrude with Transform")

def p_import_file1(p):
    'import_file1 : import LPAREN keywordargument_list RPAREN SEMICOL'
    if printverbose: print("Import File")
    filen,ext = p[3]['file'].rsplit('.',1)
    p[0] = [process_import_file(filen,ext,p[3].get('layer',''))]
    if p[3].get('center') == 'true':
        middle = p[0][0].Shape.BoundBox.Center
        p[0][0].Placement.Base -= middle
    if printverbose: print("End Import File")

def p_surface_action(p):
    'surface_action : surface LPAREN keywordargument_list RPAREN SEMICOL'
    if printverbose: print("Surface")
    obj = doc.addObject("Part::Feature",'surface')
    filename = located(p[3]['file'])
    if not filename.lower().endswith('.dat'):
        raise ValueError("surface() of a picture is not supported: " + p[3]['file'])
    obj.Shape,xoff,yoff=makeSurfaceVolume(filename)
    if p[3].get('center','false') == 'true' :
        center(obj,xoff,yoff,0.0)
    p[0] = [obj]
    if printverbose: print("End surface")

def process_import_file(fname,ext,layer):
    if printverbose: print("Importing : "+fname+"."+ext+" Layer : "+layer)
    if ext.lower() in reverseimporttypes()['Mesh']:
        obj = process_mesh_file(fname,ext)
    elif ext.lower() == 'dxf' :
        obj = processDXF(fname,layer)
    elif ext.lower() == 'svg':
        obj = processSVG(fname, ext)
    else:
        raise ValueError("Unsupported file extension %s" % ext)
    return obj

def processSVG(fname, ext):
    from importSVG import svgHandler
    if printverbose: print("SVG Handler")
    docSVG = FreeCAD.newDocument("OpenSCAD_SVG", hidden=True, temp=True)

    shapes = []
    try:
        FreeCAD.setActiveDocument(docSVG.Name)
        # Set up the parser
        parser = xml.sax.make_parser()
        parser.setFeature(xml.sax.handler.feature_external_ges, False)
        parser.setContentHandler(svgHandler())
        parser._cont_handler.doc = docSVG

        # pathName is a Global
        filename = located(fname+'.'+ext)
        # Use the native Python open which was saved as `pyopen`
        with pyopen(filename, encoding="utf8") as svgfile:
            parser.parse(svgfile)
        note("An SVG drawing can have another place and size than in OpenSCAD")

        #combine SVG objects into one
        for obj in docSVG.Objects:
            if printverbose: print(obj.Name)
            if printverbose: print(obj.Shape)
            shapes.append(obj.Shape)
    finally:
        FreeCAD.closeDocument(docSVG.Name)
        FreeCAD.setActiveDocument(doc.Name)
    if not shapes:
        raise ValueError(f"The file {fname}.{ext} is empty")
    obj=doc.addObject('Part::Feature', "svg")
    obj.Label = os.path.basename(fname)
    obj.Shape=Part.Compound(shapes)
    return obj

def process_mesh_file(fname,ext):
    import Mesh
    filename = located(fname+'.'+ext)
    if not os.path.isfile(filename):
        raise ValueError(f"The file {fname}.{ext} is missing")
    mesh = Mesh.Mesh(filename)
    if not mesh.CountFacets:
        raise ValueError(f"The file {fname}.{ext} holds no facets")
    sh = Part.Shape()
    sh.makeShapeFromMesh(mesh.Topology,0.1)
    solid = Part.Solid(sh).removeSplitter()
    if solid.Volume < 0:
        solid.complement()
    obj = doc.addObject('Part::Feature',"Mesh")
    obj.Label = os.path.basename(fname)
    obj.Shape = solid
    return obj

def processDXF(fname,layer):
    global doc
    global pathName
    from OpenSCAD2Dgeom import importDXFface
    if printverbose: print("Process DXF file")
    if printverbose: print("File Name : "+fname)
    if printverbose: print("Layer : "+layer)
    if printverbose: print("PathName : "+pathName)
    dxfname = fname+'.dxf'
    filename = located(dxfname)
    shortname = os.path.split(fname)[1]
    if printverbose: print("DXF Full path : "+filename)
    face = importDXFface(filename,layer,doc)
    obj=doc.addObject('Part::Feature','dxf_%s_%s' % (shortname,layer or "all"))
    obj.Shape=face
    if printverbose: print("DXF Diagnostics")
    if printverbose: print(obj.Shape.ShapeType)
    if printverbose: print("Closed : "+str(obj.Shape.isClosed()))
    if printverbose: print(obj.Shape.check())
    if printverbose: print([w.isClosed() for w in obj.Shape.Wires])
    return obj

def processSTL(fname):
    if printverbose: print("Process STL file")

def p_multmatrix_action(p):
    'multmatrix_action : multmatrix LPAREN matrix RPAREN OBRACE block_list EBRACE'
    if printverbose: print("MultMatrix")
    transform_matrix = FreeCAD.Matrix()
    if printverbose: print("Multmatrix")
    if printverbose: print(p[3])
    if gui and p[6]:
        parentcolor=p[6][0].ViewObject.ShapeColor
        parenttransparency=p[6][0].ViewObject.Transparency

    m1l=sum(p[3],[])
    if any('x' in me for me in m1l): #hexfloats
        m1l=[float.fromhex(me) for me in m1l]
        matrixisrounded=False
    elif max((len(me) for me in m1l)) >= 14: #might have double precision
        m1l=[float(me) for me in m1l] # assume precise output
        m1l=[(0 if (abs(me) < 1e-15) else me) for me in m1l]
        matrixisrounded=False
    else: #trucanted numbers
        m1l=[round(float(me),12) for me in m1l] #round
        matrixisrounded=True
    transform_matrix = FreeCAD.Matrix(*tuple(m1l))
    if printverbose: print(transform_matrix)
    if printverbose: print("Apply Multmatrix")
#   If more than one object on the stack for multmatrix fuse first
    if len(p[6]) == 0 :
        p[0] = []
        return
    part = united(p[6], "Matrix Union")[0]
    if abs(transform_matrix.submatrix(3).determinant()) < 1e-12 :
        note("An object is scaled to nothing and left out")
        removesubtree([part])
        p[0] = []
        return
    if (isspecialorthogonalpython(fcsubmatrix(transform_matrix))) :
        if printverbose: print("special orthogonal")
        if matrixisrounded:
            if printverbose: print("rotation rounded")
            plm=FreeCAD.Placement(transform_matrix)
            plm=FreeCAD.Placement(plm.Base,roundrotation(plm.Rotation))
            part.Placement=plm.multiply(part.Placement)
        else:
            part.Placement=FreeCAD.Placement(transform_matrix).multiply(\
                    part.Placement)
        new_part = part
    elif isrotoinversionpython(fcsubmatrix(transform_matrix)):
        if printverbose: print("orthogonal and inversion")
        cmat,axisvec = decomposerotoinversion(transform_matrix)
        new_part=doc.addObject("Part::Mirroring",'mirr_%s'%part.Name)
        new_part.Source=part
        new_part.Normal=axisvec
        if matrixisrounded:
            if printverbose: print("rotation rounded")
            plm=FreeCAD.Placement(cmat)
            new_part.Placement=FreeCAD.Placement(plm.Base,roundrotation(plm.Rotation))
        else:
            new_part.Placement=FreeCAD.Placement(cmat)
        new_part.Label="mirrored %s" % part.Label
        if gui:
            part.ViewObject.hide()
    else :
        new_part = transformed(part, transform_matrix)
    if False :
#   Does not fix problemfile or beltTighener although later is closer
        newobj=doc.addObject("Part::FeaturePython",'RefineMultMatrix')
        RefineShape(newobj,new_part)
        if gui:
            newobj.ViewObject.Proxy = 0
            new_part.ViewObject.hide()
        p[0] = [newobj]
    else :
        p[0] = [new_part]
    if gui and p[6]:
        new_part.ViewObject.ShapeColor=parentcolor
        new_part.ViewObject.Transparency = parenttransparency
    if printverbose: print("Multmatrix applied")

def p_matrix(p):
    'matrix : OSQUARE vector COMMA vector COMMA vector COMMA vector ESQUARE'
    if printverbose: print("Matrix")
    p[0] = [p[2],p[4],p[6],p[8]]

def p_vector(p):
    'vector : OSQUARE NUMBER COMMA NUMBER COMMA NUMBER COMMA NUMBER ESQUARE'
    if printverbose: print("Vector")
    p[0] = [p[2],p[4],p[6],p[8]]

def center(obj,x,y,z):
    obj.Placement = FreeCAD.Placement(\
        FreeCAD.Vector(-x/2.0,-y/2.0,-z/2.0),\
        FreeCAD.Rotation(0,0,0,1))

def p_sphere_action(p):
    'sphere_action : sphere LPAREN keywordargument_list RPAREN SEMICOL'
    r = float(p[3]['r'])
    n = int(round(float(p[3].get('$fn', 0))))
    if r <= 0:
        p[0] = []
    elif is_round(n):
        mysphere = doc.addObject("Part::Sphere",p[1])
        mysphere.Radius = r
        p[0] = [mysphere]
    else:
        mysphere = doc.addObject("Part::Feature",p[1])
        mysphere.Shape = polygonalSphere(r, n)
        p[0] = [mysphere]


def polygonalSphere(r, n):
    """The body that OpenSCAD makes: rings with n corners, none of them at the poles."""
    import math
    rings = []
    count = (n + 1) // 2
    for i in range(count):
        phi = math.pi * (i + 0.5) / count
        rings.append([FreeCAD.Vector(r * math.sin(phi) * math.cos(2 * math.pi * k / n),
                                     r * math.sin(phi) * math.sin(2 * math.pi * k / n),
                                     r * math.cos(phi)) for k in range(n)])
    corners = [rings[0], rings[-1]]
    for upper, lower in zip(rings, rings[1:]):
        for k in range(n):
            corners.append([upper[k - 1], upper[k], lower[k], lower[k - 1]])
    faces = [Part.Face(Part.makePolygon(ring + ring[:1])) for ring in corners]
    solid = Part.Solid(Part.makeShell(faces))
    if solid.Volume < 0:
        solid.reverse()
    return solid

def p_cylinder_action(p):
    'cylinder_action : cylinder LPAREN keywordargument_list RPAREN SEMICOL'
    h = float(p[3]['h'])
    r1 = float(p[3]['r1'])
    r2 = float(p[3]['r2'])
    n = int(round(float(p[3].get('$fn', 0))))
    if h <= 0 or r1 < 0 or r2 < 0 or r1 == r2 == 0:
        FreeCAD.Console.PrintWarning('cylinder without height or radius\n')
        p[0] = []
        return
    if r1 == r2 and is_round(n):
        mycyl=doc.addObject("Part::Cylinder",p[1])
        mycyl.Height = h
        mycyl.Radius = r1
    elif r1 == r2:
        mycyl=doc.addObject("Part::Prism","prism")
        mycyl.Polygon = n
        mycyl.Circumradius  = r1
        mycyl.Height  = h
    elif is_round(n):
        mycyl=doc.addObject("Part::Cone",p[1])
        mycyl.Height = h
        mycyl.Radius1 = r1
        mycyl.Radius2 = r2
    else:
        mycyl=doc.addObject("Part::FeaturePython",'frustum')
        Frustum(mycyl,r1,r2,n,h)
        if gui:
            if FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/OpenSCAD").\
                GetBool('useViewProviderTree', True):
                from OpenSCADFeatures import ViewProviderTree
                ViewProviderTree(mycyl.ViewObject)
            else:
                mycyl.ViewObject.Proxy = 0
    if p[3].get('center','false')=='true' :
        center(mycyl,0,0,h)
    p[0] = [mycyl]

def p_cube_action(p):
    'cube_action : cube LPAREN keywordargument_list RPAREN SEMICOL'
    global doc
    l,w,h = [float(str1) for str1 in p[3]['size']]
    if (l > 0 and w > 0 and h >0):
        if printverbose: print("cube : ",p[3])
        mycube=doc.addObject('Part::Box',p[1])
        mycube.Length=l
        mycube.Width=w
        mycube.Height=h
    else:
        FreeCAD.Console.PrintWarning('cube without size\n')
        p[0] = []
        return
    if p[3].get('center','false')=='true' :
        center(mycube,l,w,h)
    p[0] = [mycube]
    if printverbose: print("End Cube")

def p_circle_action(p) :
    'circle_action : circle LPAREN keywordargument_list RPAREN SEMICOL'
    r = float(p[3]['r'])
    n = int(round(float(p[3].get('$fn', 0))))
    if r <= 0:
        p[0] = []
        return
    import Draft
    # Alter Max polygon to control if polygons are circles or polygons
    # in the modules preferences
    if is_round(n):
        mycircle = doc.addObject("Part::Part2DObjectPython",'circle')
        Draft._Circle(mycircle)
        mycircle.Radius = r
        mycircle.MakeFace = True
    else :
        mycircle = doc.addObject("Part::Part2DObjectPython",'polygon')
        Draft._Polygon(mycircle)
        mycircle.FacesNumber = n
        mycircle.Radius = r
        mycircle.DrawMode = "inscribed"
        mycircle.MakeFace = True
    if gui:
        Draft._ViewProviderDraft(mycircle.ViewObject)
    mycircle.recompute()
    p[0] = [mycircle]

def p_square_action(p) :
    'square_action : square LPAREN keywordargument_list RPAREN SEMICOL'
    if printverbose: print("Square")
    size = p[3]['size']
    x = float(size[0])
    y = float(size[1])
    if x <= 0 or y <= 0:
        p[0] = []
        return
    mysquare = doc.addObject('Part::Plane',p[1])
    mysquare.Length=x
    mysquare.Width=y
    if p[3].get('center','false')=='true' :
        center(mysquare,x,y,0)
    p[0] = [mysquare]

def findfont(font):
    """Return the file of a font such as "Arial:style=Bold", or of Arial if there is none."""
    folders = ["/System/Library/Fonts/Supplemental", "/System/Library/Fonts", "/Library/Fonts",
               os.path.expanduser("~/Library/Fonts"), "/usr/share/fonts/truetype",
               os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts")]
    files = {}
    for folder in folders:
        if os.path.isdir(folder):
            for name in os.listdir(folder):
                stem, ending = os.path.splitext(name)
                if ending.lower() in (".ttf", ".otf", ".ttc"):
                    files.setdefault(re.sub("[ _-]|regular", "", stem.lower()),
                                     os.path.join(folder, name))
    family, _, style = font.partition(":")
    style = style.rpartition("=")[2]
    for name in (family + style, family, "arial" + style, "arial", "dejavusans"):
        name = re.sub("[ _-]|regular", "", name.lower())
        if name in files:
            return files[name], name.startswith(re.sub("[ _-]", "", family.lower()))
    return None, False


def p_text_action(p) :
    'text_action : text LPAREN keywordargument_list RPAREN SEMICOL'
    import Draft
    # If text string is null ignore
    text = p[3]['text']
    if not text.strip():
        p[0] = []
        return
    fontfile, found = findfont(p[3].get('font', ''))
    if fontfile is None:
        raise ValueError("There is no font for text()")
    if not found or not p[3].get('font'):
        note(f"text() is drawn with {os.path.basename(fontfile)}")
    if p[3].get('direction', 'ltr') not in ('ltr', ''):
        note("text() is always written from left to right")
    size = float(p[3].get('size', 10))
    mytext = doc.addObject("Part::Part2DObjectPython", 'text')
    Draft.ShapeString(mytext)
    mytext.String = text
    mytext.FontFile = fontfile
    mytext.Size = size
    # OpenSCAD spreads the letters by a factor; the average letter is about 0.75 high ones wide
    mytext.Tracking = (float(p[3].get('spacing', 1)) - 1) * 0.75 * size
    horizontal = p[3].get('halign', 'left').capitalize()
    vertical = p[3].get('valign', 'baseline')
    mytext.JustificationReference = "Cap Height" if vertical == "baseline" else "Shape Height"
    vertical = {"top": "Top", "center": "Middle"}.get(vertical, "Bottom")
    if horizontal not in ("Left", "Center", "Right"):
        horizontal = "Left"
    mytext.Justification = f"{vertical}-{horizontal}"
    mytext.KeepLeftMargin = True
    if gui:
        Draft._ViewProviderDraft(mytext.ViewObject)
    mytext.recompute()
    p[0] = [mytext]

def convert_points_list_to_vector(l):
    v = []
    for i in l :
        if printverbose: print(i)
        v.append(FreeCAD.Vector(float(i[0]),float(i[1])))
    if printverbose: print(v)
    return v


def polygon(points, paths):
    """Return an object with the area that lies inside an odd number of the paths."""
    wires = []
    for path in paths:
        corners = [points[path[0]]]
        for index in path[1:]:
            if not points[index].isEqual(corners[-1], 1e-9):
                corners.append(points[index])
        if corners[0].isEqual(corners[-1], 1e-9):
            corners.pop()
        if len(corners) > 2:
            wires.append(Part.makePolygon(corners + corners[:1]))
    if not wires:
        return []
    shape = Part.Face(wires[0]) if len(wires) == 1 else None
    if shape is None:
        shape = Part.makeFace(wires, "Part::FaceMakerBullseye")
        if len(shape.Faces) == 1:
            shape = shape.Faces[0]
    mypolygon = doc.addObject('Part::Feature', 'polygon')
    mypolygon.Shape = shape
    return [mypolygon]


def p_polygon_action_nopath(p) :
    'polygon_action_nopath : polygon LPAREN points EQ OSQUARE points_list_2d ESQUARE COMMA paths EQ undef COMMA keywordargument_list RPAREN SEMICOL'
    v = convert_points_list_to_vector(p[6])
    p[0] = polygon(v, [range(len(v))])

def p_polygon_action_plus_path(p) :
    'polygon_action_plus_path : polygon LPAREN points EQ OSQUARE points_list_2d ESQUARE COMMA paths EQ OSQUARE path_set ESQUARE COMMA keywordargument_list RPAREN SEMICOL'
    p[0] = polygon(convert_points_list_to_vector(p[6]), p[12])

def make_face(v1,v2,v3):
    wire = Part.makePolygon([v1,v2,v3,v1])
    face = Part.Face(wire)
    return face

def p_polyhedron_action(p) :
    '''polyhedron_action : polyhedron LPAREN points EQ OSQUARE points_list_3d ESQUARE COMMA faces EQ OSQUARE path_set ESQUARE COMMA keywordargument_list RPAREN SEMICOL
                      | polyhedron LPAREN points EQ OSQUARE points_list_3d ESQUARE COMMA triangles EQ OSQUARE points_list_3d ESQUARE COMMA keywordargument_list RPAREN SEMICOL'''
    if printverbose: print("Polyhedron Points")
    v = []
    for i in p[6] :
        if printverbose: print(i)
        v.append(FreeCAD.Vector(float(i[0]),float(i[1]),float(i[2])))
    if printverbose:
        print(v)
        print ("Polyhedron "+p[9])
        print (p[12])
    faces_list = []
    mypolyhed = doc.addObject('Part::Feature',p[1])
    for i in p[12] :
        if printverbose: print(i)
        v2 = FreeCAD.Vector
        pp =[v2(v[k]) for k in i]
        # Add first point to end of list to close polygon
        pp.append(pp[0])
        try:
            w = Part.makePolygon(pp)
            f = Part.Face(w)
        except Exception:
            if len(pp) == 4 : # a triangle without area
                continue
            secWireList = w.Edges[:]
            f = Part.makeFilledFace(Part.__sortEdges__(secWireList))
        faces_list.append(f)
    shell=Part.makeShell(faces_list)
    solid=Part.Solid(shell).removeSplitter()
    if solid.Volume < 0:
        solid.reverse()
    mypolyhed.Shape=solid
    p[0] = [mypolyhed]

def p_projection_action(p) :
    'projection_action : projection LPAREN keywordargument_list RPAREN OBRACE block_list EBRACE'
    if not p[6]:
        p[0] = []
        return
    part = united(p[6], "projection_group")[0]
    checkObjShape(part)
    if p[3].get('cut') != 'true':
        obj = doc.addObject("Part::FeaturePython", 'projection')
        Projection(obj, part)
        if gui:
            obj.ViewObject.Proxy = 0
            part.ViewObject.hide()
        obj.recompute()
        p[0] = [obj]
        return
    bbox = part.Shape.optimalBoundingBox(False)
    plane = doc.addObject("Part::Plane","xy_plane_used_for_projection")
    # Larger than the part: edges that coincide are a needless risk
    margin = 0.01 * (bbox.XLength + bbox.YLength)
    plane.Length = bbox.XLength + 2 * margin
    plane.Width = bbox.YLength + 2 * margin
    plane.Placement = FreeCAD.Placement(FreeCAD.Vector(\
                     bbox.XMin - margin,bbox.YMin - margin,0),FreeCAD.Rotation())
    plane.recompute()
    obj = doc.addObject('Part::MultiCommon','projection_cut')
    obj.Behavior = "CommonOfAllShapes"
    obj.Shapes = [plane, part]
    if gui:
        plane.ViewObject.hide()
        part.ViewObject.hide()
    p[0] = [obj]
