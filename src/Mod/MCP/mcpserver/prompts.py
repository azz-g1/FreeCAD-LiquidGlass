# SPDX-License-Identifier: LGPL-2.1-or-later

"""The server instructions and the curated MCP prompts."""

from mcpserver import protocol

INSTRUCTIONS = """\
This server drives a running FreeCAD. Lengths are in mm and angles in deg.

Work in the sight loop: read geometric data -> act -> read geometric data -> capture a visual
screenshot, section or annotation. Read before you change (get_document_tree, get_object_info,
inspect_geometry, inspect_subelements, get_sketch_info). After a change, check the numbers and the
reported errors, then look: capture_viewport or capture_multiview show the model, and
slice_geometry gives a section. The capture tools exist only when FreeCAD runs with its graphical
interface; without it, verify with measurements.

state_token: names such as Face3 or Edge7 can point at something else after any change. Take them
from inspect_subelements together with the state_token of that shape and pass both. If a token is
refused as stale, inspect again; never guess or reuse an old token.

A change to the model (objects, sketches, features, parameters, imports) is one undo step and is
rolled back if the recompute fails. If the document has redo history, such a change is refused: pass
allow_clear_redo=true only when losing that history is intended, because it is lost even if the
change fails. Camera and selection updates (set_camera_view, set_selection, clear_selection) and
captures are not model changes: they make no undo step and keep the redo history.

Workspace: files are opened, saved, imported and exported only inside the allowed workspace set by
the user in the preferences. Relative paths are relative to it. Do not overwrite an existing file
unless the user wants that.

Live building: the user can watch FreeCAD while you build. Make a model as a person would: one
sketch or feature per call, in the order of the work, so that every step can be followed.

Materials: material_search, then material_assign on the bodies. mass_properties then gives mass,
center of mass and inertia of a part or a whole assembly, and fem_create_analysis uses the material.
Never state a mass without naming the material; an assumed one is an assumption.

Simulation: fem_create_analysis, fem_add_constraint, fem_generate_mesh, fem_solve, and
fem_get_status after the last two until the job is done. State the assumed material, supports and
loads with every result, and that a simulation does not replace a test.

Motion: assembly_create, then one assembly_add_joint after the other from the grounded component
outwards, then assembly_simulate with check_pairs for the parts that could collide. Group parts that
move as one with assembly_rigid_group first. Use one assembly for each machine.

Sizes: spreadsheet_write keeps the main sizes in one place; give them an alias and bind dimensions
to them with set_expression.

Drawing: techdraw_create_page, techdraw_add_views, techdraw_get_info for the numbers of edges, then
techdraw_add_dimension, sections and details. Look at the page with techdraw_capture and correct
what covers something else before techdraw_export.

Curves, text and copies: draft_create_curve, draft_create_text for engraving, draft_array for many
copies of anything outside a Body. import_model reads DXF and SVG lines, draft_to_sketch makes a
sketch of them. For laser cutting: draft_lay_flat, then export_model to a DXF file.

Meshes, such as an STL file: mesh_inspect first, then mesh_repair until it is one closed solid,
then mesh_modify or mesh_boolean. mesh_to_solid gives a Part solid for exact work; use it for
meshes with few facets. Before printing a part, check it with mesh_from_object and mesh_inspect.

Free-form shapes, such as covers, ducts and domes: draw their curves first, then surface_loft over
ribs or surface_fill inside a loop, with continuity where the surface goes on from another face.
surface_inspect shows creases, gaps and the smallest radius. surface_sew makes one shell or a solid
of the faces, and part_modify Offset3D with fill gives a skin its thickness. Never raise a tolerance
only to get past a refusal; correct the curves.

Buildings: ask for the plan, the heights and the thickness of walls and slabs. bim_create_building
with the levels, then slab, outer walls as one closed wall, inner walls, openings, stairs with the
hole they need in the slab above, roof, and bim_add_space for each room. bim_get_info after each
level gives areas and volumes and finds what does not fit; correct every finding. bim_make_plan and
the techdraw tools draw the plan, export_model writes IFC for other programs. The tools do not check
strength or building law; say so.

Scans and other point clouds: points_import with the right unit, points_get_info, then points_edit
to clean and crop it. points_align puts it on a part, on another scan or on the ground; read the
mean distance and look at the result. Merge several scans only after they are aligned.

From a scan to a part: remove the table and stray points and lay the scan straight, with
points_align to_ground, before anything else. A machined part: reverse_solid; or, when it must stay
easy to change, reverse_find_shapes and build it new in PartDesign from its numbers. Ask before you
round a measured size to a likely one. A free form: reverse_mesh, or reverse_fit_surface for one
side. Compare the distances in the answer with the noise and name the sides that were not scanned.

Checking a made part: align its scan to the design with points_align, then inspection_compare with
the tolerance of the drawing; ask for it, never invent it. Positive is too much material, negative
too little. Judge a deviation against the noise of the scan, correct the alignment first when the
report asks for it, and name what was not measured. inspection_measure_points takes probed points,
and inspection_wall_thickness finds walls that are too thin to print or cast.

Robots: robot_create with the dimensions, limits and speeds of the data sheet; ask which robot it
is and where it stands. Model its tool at the origin first. robot_create_path along edges (with
square_to both faces for a weld in a corner, and offset for the free wire) or through points, then
robot_check_path with everything around it as obstacles; correct every finding. Look at it with
robot_move to moments of the path. Not checked are the load, the arm against itself, cables and the
true outline of the arm; say so, and that a program must first be tried at reduced speed.

OpenSCAD: openscad_import reads .csg files, and .scad files if openscad_get_info finds the program;
otherwise ask for the .csg export. Tell what the answer lists as not exact. Change a size with
set_object_properties. openscad_export names what became a polyhedron and lost its sizes there.
openscad_combine makes a hull or a Minkowski sum; both have facets, so round edges with
part_modify or partdesign_fillet instead.

Milling: cam_create_job with the size of the real block, cam_add_tool with speeds the user gave or
agreed to, then cam_add_operation in the order of the work: facing, roughing, finishing, holes, and
the outline last, with tabs if nothing else holds the part. Ask for the control of the machine and
the zero point; never invent them. cam_simulate after each operation or two; correct every finding
instead of accepting it. After cam_export_gcode name the zero point, the tools and what was not
checked, and say that the program must be tried in the air first.

Other agents can work in the same FreeCAD at the same time; get_server_status names them. Calls run
one after the other, so nothing is lost, but the model can change between two of your calls:
work_of_others in a result tells what the others changed since your last one. Share the work: give
every agent its own body or part, name objects clearly, and do not change or delete what another
agent made unless that was agreed. Name the document in every call. undo refuses the step of another
agent. After changes by others, read a shape again before you use its faces or edges.

A BUSY answer means the user is editing in FreeCAD: wait or ask them, do not work around it.
PAUSED means the user stopped you for now: do not retry in a loop, wait until they tell you.
Running Python code is not offered.
"""


def _argument(arguments: dict, name: str, fallback: str) -> str:
    return arguments.get(name, "").strip() or fallback


def _parametric_part_workflow(arguments: dict, context) -> str:
    goal = _argument(arguments, "description", "the part I describe next")
    return f"""\
Model this part parametrically in FreeCAD: {goal}

1. Call get_server_status and list_documents; create a document if none fits.
2. Put the driving dimensions in a VarSet (create_varset) and bind them with set_expression, so
   that no dimension is typed twice.
3. Build with create_body, sketches and PartDesign features, or with Part primitives and booleans
   for simple solids.
4. After each feature, read the result (get_object_info, inspect_geometry) and fix errors before
   going on.
5. Look at it with capture_multiview if available, and compare with the intended dimensions.
6. Change one parameter, check that the model follows, and set it back.
"""


def _sketch_and_pad_workflow(arguments: dict, context) -> str:
    profile = _argument(arguments, "profile", "the profile I describe next")
    length = _argument(arguments, "length", "the length I give next")
    return f"""\
Make a solid from a sketch in FreeCAD. Profile: {profile}. Pad length (mm): {length}.

1. create_body, then create_sketch on a plane of that body.
2. Draw the closed profile with sketch_add_geometry.
3. Constrain it with sketch_add_constraints; name the driving dimensions.
4. get_sketch_info: the sketch should be fully constrained, without conflicting or redundant
   constraints.
5. partdesign_pad the sketch.
6. inspect_geometry and check_geometry on the result, then capture_viewport with view
   "isometric" if available.
"""


def _inspect_and_fix_model(arguments: dict, context) -> str:
    problem = _argument(arguments, "problem", "find whatever is wrong")
    return f"""\
Inspect the open FreeCAD model and repair it: {problem}

1. get_document_tree and recompute_document: note the objects that fail and their messages.
2. For each, from the root cause onwards: get_object_info, get_sketch_info for sketches,
   check_geometry for shapes, measure_distance and check_interference where parts meet.
3. Look at the model with capture_multiview if available.
4. Tell me what is wrong and what you would change before deleting or replacing anything.
5. Make one change at a time and verify it with the same readings. Use undo if it made things
   worse.
"""


def _prepare_for_manufacturing_export(arguments: dict, context) -> str:
    target = _argument(arguments, "format", "STEP")
    process = _argument(arguments, "process", "not specified; ask me if it matters")
    return f"""\
Prepare the open FreeCAD model for manufacturing and export it as {target}. Process: {process}.

1. get_document_tree: identify the final solids, not the intermediate features.
2. check_geometry on each: every shape must be a valid, closed solid. check_interference between
   parts that must not overlap.
3. Verify the critical dimensions with inspect_geometry and measure_distance (mm).
4. For the process, point out thin walls, small holes and sharp inner corners you can measure.
5. Look at the parts with capture_multiview if available.
6. export_model into the allowed workspace only after the checks pass; report the file, what was
   exported and anything you could not verify.
"""


def _simulate_strength(arguments: dict, context) -> str:
    loads = _argument(arguments, "loads", "ask me for the supports, loads and material")
    return f"""\
Simulate the strength of the open FreeCAD part. Conditions: {loads}

1. get_document_tree and check_geometry: the part must be one valid solid.
2. fem_create_analysis with the material.
3. inspect_geometry for the faces and the state_token, then fem_add_constraint for each support
   and load. Check the direction that a force reports.
4. fem_generate_mesh, then fem_get_status until it is done.
5. fem_solve, then fem_get_status until it is done.
6. Repeat 4 and 5 with half the element size. If the largest stress still grows clearly, say so:
   at a sharp inner corner or a clamped edge it has no true value.
7. fem_show_result and capture_viewport if available.
8. Report the largest stress and displacement with their places, the safety factor, and what was
   assumed.
"""


# (name, title, description, handler, arguments)
_PROMPTS = (
    (
        "parametric_part_workflow",
        "Model a parametric part",
        "Build a part driven by named parameters and verify it.",
        _parametric_part_workflow,
        (protocol.PromptArgument("description", "What the part is and its dimensions."),),
    ),
    (
        "sketch_and_pad_workflow",
        "Sketch and pad",
        "Make a fully constrained sketch and pad it into a solid.",
        _sketch_and_pad_workflow,
        (
            protocol.PromptArgument("profile", "Shape of the profile and its dimensions."),
            protocol.PromptArgument("length", "Pad length in mm."),
        ),
    ),
    (
        "inspect_and_fix_model",
        "Inspect and fix a model",
        "Find what fails in the open model and repair it step by step.",
        _inspect_and_fix_model,
        (protocol.PromptArgument("problem", "What seems to be wrong."),),
    ),
    (
        "prepare_for_manufacturing_export",
        "Prepare for manufacturing",
        "Check the solids and export them for manufacturing.",
        _prepare_for_manufacturing_export,
        (
            protocol.PromptArgument("format", "STEP, STL or BREP."),
            protocol.PromptArgument("process", "Manufacturing process, such as FDM or milling."),
        ),
    ),
    (
        "simulate_strength",
        "Simulate the strength of a part",
        "Run a FEM analysis of the open part and judge the result.",
        _simulate_strength,
        (protocol.PromptArgument("loads", "Supports, loads and material."),),
    ),
)


def register(tools, resources, prompts) -> None:
    """Register the prompts and set the server instructions."""
    prompts.set_instructions(INSTRUCTIONS)
    for name, title, description, handler, arguments in _PROMPTS:
        prompts.register(protocol.PromptSpec(name, handler, description, arguments, title))
