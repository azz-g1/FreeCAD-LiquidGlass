# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools that simulate the strength of a part with the FEM workbench.

The order is: ``fem_create_analysis``, ``fem_add_constraint`` for every support and
load, ``fem_generate_mesh``, ``fem_solve``. Lengths are in mm, forces in N, pressures
and stresses in MPa.

Jobs
    Gmsh and CalculiX run as processes of their own, so FreeCAD stays usable. The
    tools that start them return at once; ``fem_get_status`` tells how the job is
    going and, once it has ended, puts its result into the document. An analysis has
    one job at a time. A job ends with its document and with FreeCAD.

Importing this module fails without the FEM module, so that the provider is then
skipped as a whole.
"""

import atexit
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass

import FreeCAD
import Fem  # noqa: F401  -- registers the FEM object types
import ObjectsFem

from mcpserver import dispatcher, guards, live, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_inspect import resolve_target_shape
from mcpserver.tools_material import _value
from mcpserver.tools_sketcher import _subelement

_UNITS = {"length": "mm", "force": "N", "stress": "MPa", "frequency": "Hz"}
_LOG_TAIL = 1500
_FEM_PREFERENCES = "User parameter:BaseApp/Preferences/Mod/Fem/"

# Typical values: Young's modulus and yield strength in MPa, density in kg/m^3.
_MATERIALS = {
    "steel_s235": (210000, 0.30, 7850, 235),
    "stainless_steel_304": (193000, 0.29, 8000, 215),
    "aluminium_6061_t6": (68900, 0.33, 2700, 276),
    "titanium_ti6al4v": (113800, 0.342, 4430, 880),
    "abs": (2200, 0.35, 1050, 40),
    "pla": (3500, 0.36, 1240, 50),
}
_RESULT_FIELDS = {
    # name: (property of the result object, field of the result pipeline, unit)
    "von_mises": ("vonMises", "von Mises Stress", "MPa"),
    "displacement": ("DisplacementLengths", "Displacement Magnitude", "mm"),
    "principal_max": ("PrincipalMax", "Major Principal Stress", "MPa"),
    "principal_min": ("PrincipalMin", "Minor Principal Stress", "MPa"),
}


# ---------------------------------------------------------------------------
# Jobs


@dataclass
class _Job:
    kind: str  # "mesh" or "solve"
    process: subprocess.Popen
    directory: str
    generation: int  # of the document, which can be closed while the job runs
    begun: float
    finish: Callable[[], dict]

    def log(self) -> str:
        with open(os.path.join(self.directory, "mcp_job.log"), "rb") as stream:
            return stream.read().decode("utf-8", "replace")[-_LOG_TAIL:]

    def end(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()


_jobs: dict[tuple[str, str], _Job] = {}


def end_all_jobs() -> None:
    for job in _jobs.values():
        job.end()
    _jobs.clear()


atexit.register(end_all_jobs)


def _drop_orphans() -> None:
    """End the jobs whose document or analysis is gone."""
    for key, job in list(_jobs.items()):
        document_name, analysis_name = key
        if (
            dispatcher.get_document_generation(document_name) != job.generation
            or FreeCAD.getDocument(document_name).getObject(analysis_name) is None
        ):
            _jobs.pop(key).end()


def _start_job(analysis, kind: str, command: list[str], directory: str, finish) -> None:
    key = (analysis.Document.Name, analysis.Name)
    environment = dict(os.environ)
    if kind == "solve":
        threads = FreeCAD.ParamGet(_FEM_PREFERENCES + "Ccx").GetInt("AnalysisNumCPUs", 1)
        # 1 is the default of the preference and stands for all, as in the workbench.
        environment["OMP_NUM_THREADS"] = str(threads if threads > 1 else os.cpu_count())
    with open(os.path.join(directory, "mcp_job.log"), "wb") as log:
        try:
            process = subprocess.Popen(
                command,
                cwd=directory,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        except OSError as error:
            raise GuardError("PROGRAM_FAILED", f"{command[0]} did not start: {error}") from error
    _jobs[key] = _Job(
        kind,
        process,
        directory,
        dispatcher.get_document_generation(analysis.Document.Name),
        time.monotonic(),
        finish,
    )


def _require_no_job(analysis) -> None:
    _drop_orphans()
    job = _jobs.get((analysis.Document.Name, analysis.Name))
    if job is not None:
        raise GuardError(
            "JOB_EXISTS",
            f"{analysis.Name} already has a {job.kind} job; call fem_get_status until it is "
            "done, or fem_cancel",
        )


def _program(name: str, group: str, preference: str) -> str:
    """Return the path of an external program: preference, PATH, then this FreeCAD."""
    configured = FreeCAD.ParamGet(_FEM_PREFERENCES + group).GetString(preference, "")
    if configured:
        path = shutil.which(configured)
    else:
        # The application bundle has the programs, but does not add them to PATH.
        path = shutil.which(name) or shutil.which(name, path=os.path.join(sys.prefix, "bin"))
    if path is None:
        raise GuardError(
            "PROGRAM_NOT_FOUND", f"{name} was not found; set its path in the FEM preferences"
        )
    return path


# ---------------------------------------------------------------------------
# Members of an analysis


def _analysis(document, name: str):
    analysis = get_object(document, name)
    if not analysis.isDerivedFrom("Fem::FemAnalysis"):
        raise GuardError("NOT_AN_ANALYSIS", f"{analysis.Name} is not a FEM analysis")
    return analysis


def _member(analysis, matches, wanted: str):
    found = [obj for obj in analysis.Group if matches(obj)]
    if len(found) != 1:
        raise GuardError(
            "ANALYSIS_NOT_SUPPORTED",
            f"{analysis.Name} has {len(found)} objects of the kind {wanted}; one is needed",
        )
    return found[0]


def _type_of(obj) -> str:
    return getattr(getattr(obj, "Proxy", None), "Type", "")


def _mesh(analysis):
    return _member(analysis, lambda obj: _type_of(obj) == "Fem::FemMeshGmsh", "Gmsh mesh")


def _solver(analysis):
    return _member(
        analysis, lambda obj: _type_of(obj) == "Fem::SolverCcxTools", "CalculiX (ccx tools) solver"
    )


def _results(analysis) -> list:
    return [obj for obj in analysis.Group if obj.isDerivedFrom("Fem::FemResultObject")]


def _change(arguments: dict, document, tool: str, mutate) -> tuple[object, dict]:
    return guards.transacted_mutation(
        document, tool, mutate, allow_clear_redo=arguments.get("allow_clear_redo", False)
    )


# ---------------------------------------------------------------------------
# fem_create_analysis


def _own_material(part) -> tuple[str, tuple] | None:
    """Return the material that ``part`` was given, if it is enough for an analysis."""
    material = getattr(part.getLinkedObject(True), "ShapeMaterial", None)
    if material is None:
        return None
    names = ("youngs_modulus_mpa", "poisson_ratio", "density_kg_m3", "yield_strength_mpa")
    values = tuple(_value(material, name) for name in names)
    return None if None in values[:3] else (material.Name, values)


def _material(arguments: dict, part) -> tuple[str, dict]:
    custom = arguments.get("custom_material")
    if custom is not None:
        if "material" in arguments:
            raise GuardError("INVALID_ARGUMENT", "pass either material or custom_material")
        name = custom.get("name", "Custom")
        values = (
            custom["youngs_modulus"],
            custom["poisson_ratio"],
            custom["density"],
            custom.get("yield_strength"),
        )
    elif "material" not in arguments and (own := _own_material(part)):
        name, values = own
    else:
        name = arguments.get("material", "steel_s235")
        values = _MATERIALS[name]
    modulus, ratio, density, strength = values
    card = {
        "Name": name,
        "YoungsModulus": f"{modulus} MPa",
        "PoissonRatio": str(ratio),
        "Density": f"{density} kg/m^3",
    }
    if strength is not None:
        card["YieldStrength"] = f"{strength} MPa"
    return name, card


def _create_analysis(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    part = get_object(document, arguments["object"])
    resolved = resolve_target_shape(document, object_name=part.Name)
    if not resolved.has_shape or not resolved.shape.Solids:
        raise GuardError("NO_SOLID", f"{part.Name} has no solid to analyse")
    material_name, card = _material(arguments, part)
    kind = arguments.get("analysis_type", "static")

    def mutate():
        analysis = ObjectsFem.makeAnalysis(document, arguments.get("name", "Analysis"))
        solver = ObjectsFem.makeSolverCalculiXCcxTools(document)
        solver.AnalysisType = kind
        solver.GeometricalNonlinearity = False
        if kind == "frequency":
            solver.EigenmodesCount = arguments.get("eigenmodes", 6)
        material = ObjectsFem.makeMaterialSolid(document)
        material.Material = {**material.Material, **card}
        mesh = ObjectsFem.makeMeshGmsh(document)
        mesh.Shape = part
        mesh.ElementOrder = "2nd"
        for member in (solver, material, mesh):
            analysis.addObject(member)
        return analysis, solver, material, mesh

    (analysis, solver, material, mesh), summary = _change(
        arguments, document, "fem_create_analysis", mutate
    )
    if FreeCAD.GuiUp:
        import FemGui

        FemGui.setActiveAnalysis(analysis)
    return {
        "document": document.Name,
        "analysis": analysis.Name,
        "analysis_type": kind,
        "solver": solver.Name,
        "material": {"object": material.Name, **card},
        "mesh": mesh.Name,
        "object": part.Name,
        "units": _UNITS,
        **summary,
    }


# ---------------------------------------------------------------------------
# fem_add_constraint

_CONSTRAINT_FIELDS = {
    # type: (required, optional)
    "fixed": (("references",), ()),
    "force": (("references", "force"), ("direction",)),
    "pressure": (("references", "pressure"), ()),
    "displacement": (("references",), ("x", "y", "z")),
    "self_weight": ((), ("direction",)),
}


def _direction(arguments: dict):
    values = arguments.get("direction")
    if values is None:
        return None
    vector = FreeCAD.Vector(*values)
    if vector.Length < 1e-9:
        raise GuardError("INVALID_ARGUMENT", "direction must not be the null vector")
    return vector.normalize()


def _add_constraint(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    analysis = _analysis(document, arguments["analysis"])
    _require_no_job(analysis)
    kind = arguments["type"]
    required, optional = _CONSTRAINT_FIELDS[kind]
    given = set(arguments) & {
        name for fields in _CONSTRAINT_FIELDS.values() for group in fields for name in group
    }
    missing = [name for name in required if name not in given]
    unknown = sorted(given - set(required) - set(optional))
    if missing or unknown:
        raise GuardError(
            "INVALID_ARGUMENT",
            f"{kind}: missing {missing or 'nothing'}, not used {unknown or 'nothing'}",
        )
    if kind == "displacement" and not given & {"x", "y", "z"}:
        raise GuardError("INVALID_ARGUMENT", "displacement needs at least one of x, y and z")
    direction = _direction(arguments)

    part = _mesh(analysis).Shape
    references = []
    for reference in arguments.get("references", ()):
        obj, element = _subelement(
            document, reference, arguments.get("state_token"), ("Face", "Edge", "Vertex")
        )
        if obj != part:
            raise GuardError(
                "INVALID_REFERENCE",
                f"{reference} is not on {part.Name}, the object that is analysed",
            )
        if kind == "pressure" and not element.startswith("Face"):
            raise GuardError("INVALID_REFERENCE", "a pressure needs faces")
        references.append((obj, element))
    if kind == "force" and direction is None:
        if not all(element.startswith("Face") for _obj, element in references):
            raise GuardError("INVALID_ARGUMENT", "a force on edges or vertices needs a direction")

    def mutate():
        make = {
            "fixed": ObjectsFem.makeConstraintFixed,
            "force": ObjectsFem.makeConstraintForce,
            "pressure": ObjectsFem.makeConstraintPressure,
            "displacement": ObjectsFem.makeConstraintDisplacement,
            "self_weight": ObjectsFem.makeConstraintSelfWeight,
        }[kind]
        constraint = make(document)
        if "name" in arguments:
            constraint.Label = arguments["name"]
        analysis.addObject(constraint)
        if references:
            constraint.References = references
        if kind == "force":
            constraint.Force = f"{arguments['force']} N"
            if direction is not None:
                # The constraint takes its direction from an object only.
                line = document.addObject("Part::DatumLine", "LoadDirection")
                line.Placement = FreeCAD.Placement(
                    FreeCAD.Vector(), FreeCAD.Rotation(FreeCAD.Vector(0, 0, 1), direction)
                )
                line.Visibility = False
                analysis.addObject(line)
                constraint.Direction = (line, [""])
        elif kind == "pressure":
            constraint.Pressure = f"{abs(arguments['pressure'])} MPa"
            constraint.Reversed = arguments["pressure"] < 0
        elif kind == "displacement":
            for axis in ("x", "y", "z"):
                if axis in arguments:
                    setattr(constraint, f"{axis}Free", False)
                    setattr(constraint, f"{axis}Displacement", f"{arguments[axis]} mm")
        elif kind == "self_weight" and direction is not None:
            constraint.GravityDirection = direction
        return constraint

    constraint, summary = _change(arguments, document, "fem_add_constraint", mutate)
    result = {
        "document": document.Name,
        "analysis": analysis.Name,
        "constraint": constraint.Name,
        "type": kind,
        "references": [f"{obj.Name}:{element}" for obj, element in references],
        "units": _UNITS,
        **summary,
    }
    if kind == "force":
        # The normal of a face can point into the part, so the client has to see it.
        result["direction"] = list(constraint.DirectionVector)
    return result


# ---------------------------------------------------------------------------
# fem_generate_mesh and fem_solve


def _describe_mesh(mesh) -> dict:
    data = mesh.FemMesh
    return {
        "object": mesh.Name,
        "nodes": data.NodeCount,
        "volume_elements": data.VolumeCount,
        "max_element_size": mesh.CharacteristicLengthMax.Value or None,
    }


def _started(analysis, kind: str, summary: dict) -> dict:
    return {
        "document": analysis.Document.Name,
        "analysis": analysis.Name,
        "job": kind,
        "state": "running",
        "next": "call fem_get_status until the state is no longer running",
        **summary,
    }


def _element_size(shape) -> float:
    """Return a size with about one quadratic element through the walls of ``shape``.

    Gmsh itself would take elements as large as the part, which are far too stiff.
    """
    wall = 2 * shape.Volume / shape.Area
    diagonal = shape.BoundBox.DiagonalLength
    # Not so fine that a large, thin part gets millions of elements.
    return round(max(min(wall, diagonal / 10), diagonal / 60), 3)


def _generate_mesh(arguments: dict) -> dict:
    from femmesh import gmshtools

    document = get_document(arguments.get("document"))
    analysis = _analysis(document, arguments["analysis"])
    _require_no_job(analysis)
    mesh = _mesh(analysis)
    size = arguments.get("max_element_size") or _element_size(mesh.Shape.Shape)
    gmsh = _program("gmsh", "Gmsh", "gmshBinaryPath")
    directory = tempfile.mkdtemp(prefix="fem_mcp_")

    def mutate():
        mesh.CharacteristicLengthMax = f"{size} mm"
        mesh.WorkingDirectory = directory
        tools = gmshtools.GmshTools(mesh)
        # What tools.prepare() does, without its search for the program.
        tools.load_properties()
        tools.update_mesh_data()
        tools.get_tmp_file_paths()
        tools.write_gmsh_input_files()
        return tools

    try:
        tools, summary = _change(arguments, document, "fem_generate_mesh", mutate)
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise

    def finish() -> dict:
        if not os.path.isfile(tools.temp_file_mesh):
            raise GuardError("MESH_FAILED", "Gmsh wrote no mesh")
        tools.update_properties()
        mesh.WorkingDirectory = ""  # it goes away with the job
        if not mesh.FemMesh.VolumeCount:
            raise GuardError("MESH_FAILED", "the mesh has no volume elements")
        return {"mesh": _describe_mesh(mesh)}

    _start_job(analysis, "mesh", [gmsh, "-v", "3", "-", tools.model_file], directory, finish)
    return _started(analysis, "mesh", summary)


def _solve(arguments: dict) -> dict:
    from femtools import ccxtools

    document = get_document(arguments.get("document"))
    analysis = _analysis(document, arguments["analysis"])
    _require_no_job(analysis)
    guards.require_no_transaction(document)
    solver = _solver(analysis)
    if not _mesh(analysis).FemMesh.VolumeCount:
        raise GuardError("NO_MESH", "generate the mesh first, with fem_generate_mesh")
    ccx = _program("ccx", "Ccx", "ccxBinaryPath")
    live.announce(document, "fem_solve")
    live.reveal(document, set())
    directory = tempfile.mkdtemp(prefix="fem_mcp_")
    try:
        tools = ccxtools.FemToolsCcx(analysis, solver)
        tools.update_objects()
        tools.setup_working_dir(directory)
        problems = tools.check_prerequisites().strip()
        if problems:
            raise GuardError("ANALYSIS_INCOMPLETE", problems)
        tools.write_inp_file()
        if not tools.inp_file_name:
            raise GuardError("SOLVE_FAILED", "the input of CalculiX could not be written")
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise

    def finish() -> dict:
        if not os.path.isfile(os.path.splitext(tools.inp_file_name)[0] + ".frd"):
            raise GuardError("SOLVE_FAILED", "CalculiX wrote no result")
        tools.purge_results()
        tools.load_results()
        if not _results(analysis):
            raise GuardError("SOLVE_FAILED", "the result of CalculiX could not be read")
        return {"results": _describe_results(analysis)}

    name = os.path.splitext(os.path.basename(tools.inp_file_name))[0]
    _start_job(analysis, "solve", [ccx, "-i", name], directory, finish)
    return _started(analysis, "solve", {})


# ---------------------------------------------------------------------------
# Results


def _yield_strength(analysis) -> float | None:
    """Return the yield strength in MPa if the analysis has one material with it."""
    cards = [
        obj.Material for obj in analysis.Group if obj.isDerivedFrom("App::MaterialObject")
    ]
    if len(cards) != 1 or not cards[0].get("YieldStrength"):
        return None
    return FreeCAD.Units.Quantity(cards[0]["YieldStrength"]).getValueAs("MPa").Value


def _peak(result, values: list) -> dict:
    """Return the largest value and where it is."""
    index = max(range(len(values)), key=values.__getitem__)
    node = result.NodeNumbers[index]
    return {
        "value": values[index],
        "node": node,
        "position": list(result.Mesh.FemMesh.getNodeById(node)),
    }


def _describe_results(analysis) -> list[dict]:
    strength = _yield_strength(analysis)
    described = []
    for result in _results(analysis):
        entry = {"object": result.Name}
        if result.Eigenmode:
            # The size of a mode shape is arbitrary, and so are its stresses.
            entry["eigenmode"] = result.Eigenmode
            entry["frequency"] = result.EigenmodeFrequency
            described.append(entry)
            continue
        entry["max_displacement"] = _peak(result, result.DisplacementLengths)
        entry["max_von_mises"] = _peak(result, result.vonMises)
        stress = entry["max_von_mises"]["value"]
        if strength is not None and math.isfinite(stress) and stress > 0:
            entry["yield_strength"] = strength
            entry["safety_factor"] = strength / stress
        described.append(entry)
    return described


def _get_status(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    analysis = _analysis(document, arguments["analysis"])
    _drop_orphans()
    header = {"document": document.Name, "analysis": analysis.Name, "units": _UNITS}
    key = (document.Name, analysis.Name)
    job = _jobs.get(key)
    if job is None:
        return {
            **header,
            "state": "no_job",
            "mesh": _describe_mesh(_mesh(analysis)),
            "results": _describe_results(analysis),
        }
    header.update(job=job.kind, elapsed_sec=round(time.monotonic() - job.begun, 1))
    code = job.process.poll()
    if code is None:
        return {**header, "state": "running", "log": job.log()}
    if code != 0:
        log = job.log()
        _forget(key)
        raise GuardError(
            "JOB_FAILED", f"the {job.kind} job ended with code {code}", {**header, "log": log}
        )
    # The arguments are looked at before the job is given up, to keep its result.
    guards.require_no_transaction(document)
    if document.RedoCount > 0 and not arguments.get("allow_clear_redo", False):
        raise GuardError(
            "REDO_HISTORY_PRESENT",
            "loading the result would discard the redo history; pass allow_clear_redo=true to "
            "accept that",
            guards.history_counts(document),
        )
    try:
        value, summary = _change(arguments, document, "fem_get_status", job.finish)
    except GuardError as error:
        raise GuardError(
            error.code, error.message, {**(error.details or {}), "log": job.log()}
        ) from error
    finally:
        _forget(key)
    return {**header, "state": "done", **value, **summary}


def _forget(key: tuple[str, str]) -> None:
    job = _jobs.pop(key)
    job.end()
    shutil.rmtree(job.directory, ignore_errors=True)


def _cancel(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    analysis = _analysis(document, arguments["analysis"])
    _drop_orphans()
    key = (document.Name, analysis.Name)
    job = _jobs.get(key)
    if job is not None:
        _forget(key)
    return {
        "document": document.Name,
        "analysis": analysis.Name,
        "canceled": job.kind if job else None,
    }


def _warp(pipeline):
    return next((o for o in pipeline.Group if o.isDerivedFrom("Fem::FemPostWarpVectorFilter")), None)


def _show_result(arguments: dict) -> dict:
    if not FreeCAD.GuiUp:
        raise GuardError("GUI_REQUIRED", "this needs the graphical interface")
    document = get_document(arguments.get("document"))
    analysis = _analysis(document, arguments["analysis"])
    results = _results(analysis)
    pipelines = [obj for obj in analysis.Group if obj.isDerivedFrom("Fem::FemPostPipeline")]
    if not results or not pipelines:
        raise GuardError("NO_RESULT", "solve the analysis first")
    # FreeCAD puts all eigenmodes into one pipeline, as frames in the order of the results.
    pipeline = pipelines[-1]
    index = 0
    if "eigenmode" in arguments:
        modes = [result.Eigenmode for result in results]
        if arguments["eigenmode"] not in modes:
            raise GuardError("NO_RESULT", f"the eigenmodes with a result are {modes}")
        index = modes.index(arguments["eigenmode"])
    result = results[index]
    name = arguments.get("field", "von_mises")
    attribute, field, unit = _RESULT_FIELDS[name]
    values = getattr(result, attribute)
    if not values or field not in pipeline.ViewObject.getEnumerationsOfProperty("Field"):
        raise GuardError("NO_RESULT", f"the result has no values for {name}")
    scale = arguments.get("deformation_scale", 0)

    def mutate():
        if len(results) > 1:
            pipeline.Frame = pipeline.getEnumerationsOfProperty("Frame")[index]
        warp = _warp(pipeline)
        if scale and warp is None:
            warp = ObjectsFem.makePostVtkFilterWarp(document, pipeline)
        if warp is not None:
            document.recompute()
            warp.Vector = "Displacement"
            warp.Factor = scale
        # Everything else that has the shape of the part would cover the result.
        _mesh(analysis).Shape.Visibility = False
        _mesh(analysis).Visibility = False
        for other in pipelines:
            other.Visibility = False
            for member in other.Group:
                member.Visibility = False
        shown = warp if scale else pipeline
        shown.Visibility = True
        # A pipeline shows its filters together with itself.
        for member in pipeline.Group:
            member.Visibility = member == shown
        shown.ViewObject.DisplayMode = "Surface"
        shown.ViewObject.Field = field
        return shown

    shown, summary = _change(arguments, document, "fem_show_result", mutate)
    return {
        "document": document.Name,
        "analysis": analysis.Name,
        "result": result.Name,
        "shown": shown.Name,
        "field": name,
        "min": min(values),
        "max": max(values),
        "unit": unit,
        "deformation_scale": scale,
        "colors": "blue is the lowest and red the highest value; the legend is in SI units",
        **summary,
    }


# ---------------------------------------------------------------------------
# Registration


def _string(description: str) -> dict:
    return {"type": "string", "minLength": 1, "description": description}


def _positive(description: str) -> dict:
    return {"type": "number", "exclusiveMinimum": 0, "description": description}


def _number(description: str) -> dict:
    return {"type": "number", "description": description}


def _schema(properties: dict, required: tuple[str, ...] = ()) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


_DOCUMENT = _string("Internal name of the document. Defaults to the active document.")
_ANALYSIS = _string("Internal name of the analysis.")
_ALLOW_CLEAR_REDO = {
    "type": "boolean",
    "default": False,
    "description": "Allow the change although it discards the redo history.",
}

# (name, handler, changes the document, description, input schema)
_TOOLS = (
    (
        "fem_create_analysis",
        _create_analysis,
        True,
        "Create a FEM analysis of one solid object: solver (CalculiX), material and an empty "
        "mesh. It uses the material from material_assign, one of the listed ones with typical "
        "values, or custom_material. Next: fem_add_constraint for supports and "
        "loads, fem_generate_mesh, fem_solve.",
        _schema(
            {
                "document": _DOCUMENT,
                "object": _string("Internal name of the object to analyse, such as a Body."),
                "name": _string("Wanted internal name of the analysis."),
                "analysis_type": {
                    "type": "string",
                    "enum": ["static", "frequency"],
                    "default": "static",
                    "description": "static: stress and displacement. frequency: natural modes.",
                },
                "eigenmodes": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "description": "Number of modes of a frequency analysis. Defaults to 6.",
                },
                "material": {
                    "type": "string",
                    "enum": list(_MATERIALS),
                    "description": "Defaults to the material of the object, else steel_s235.",
                },
                "custom_material": _schema(
                    {
                        "name": _string("Name of the material."),
                        "youngs_modulus": _positive("MPa"),
                        "poisson_ratio": {"type": "number", "minimum": 0, "maximum": 0.499},
                        "density": _positive("kg/m^3"),
                        "yield_strength": _positive("MPa; needed for the safety factor."),
                    },
                    ("youngs_modulus", "poisson_ratio", "density"),
                ),
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            },
            ("object",),
        ),
    ),
    (
        "fem_add_constraint",
        _add_constraint,
        True,
        "Add a support or a load to an analysis. fixed: references. force: references, force, "
        "direction (default: the normal of the face; check the returned direction). pressure: "
        "faces, pressure (positive pushes on the face). displacement: references and x, y, z; an "
        "axis that is left out stays free. self_weight: direction (default -Z).",
        _schema(
            {
                "document": _DOCUMENT,
                "analysis": _ANALYSIS,
                "type": {"type": "string", "enum": list(_CONSTRAINT_FIELDS)},
                "name": _string("Label shown in the tree."),
                "references": {
                    "type": "array",
                    "items": _string("object:FaceN, object:EdgeN or object:VertexN"),
                    "minItems": 1,
                    "maxItems": 100,
                    "description": "Elements of the analysed object.",
                },
                "state_token": _string("state_token of the analysed object, for the references."),
                "force": _positive("Total force in N."),
                "pressure": _number("Pressure in MPa."),
                "direction": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 3,
                    "maxItems": 3,
                    "description": "Global direction [x, y, z] of a force or of gravity.",
                },
                "x": _number("Prescribed displacement in mm; 0 blocks the axis."),
                "y": _number("Prescribed displacement in mm; 0 blocks the axis."),
                "z": _number("Prescribed displacement in mm; 0 blocks the axis."),
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            },
            ("analysis", "type"),
        ),
    ),
    (
        "fem_generate_mesh",
        _generate_mesh,
        True,
        "Start meshing the analysed object with Gmsh. Returns at once; call fem_get_status until "
        "it is done.",
        _schema(
            {
                "document": _DOCUMENT,
                "analysis": _ANALYSIS,
                "max_element_size": _positive(
                    "Largest element in mm. By default about the wall thickness. Halve it and solve again to "
                    "see whether the stresses still change."
                ),
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            },
            ("analysis",),
        ),
    ),
    (
        "fem_solve",
        _solve,
        True,
        "Start CalculiX for an analysis that has constraints and a mesh. Returns at once; call "
        "fem_get_status until it is done. It then replaces the earlier results.",
        _schema({"document": _DOCUMENT, "analysis": _ANALYSIS}, ("analysis",)),
    ),
    (
        "fem_get_status",
        _get_status,
        True,
        "Tell how the mesh or solve job of an analysis is going, and load its result into the "
        "document when it has ended: mesh size, or largest displacement, largest von Mises "
        "stress with its position, safety factor against yield, or natural frequencies. While "
        "the state is running, wait a few seconds before asking again.",
        _schema(
            {
                "document": _DOCUMENT,
                "analysis": _ANALYSIS,
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            },
            ("analysis",),
        ),
    ),
    (
        "fem_cancel",
        _cancel,
        False,
        "End the running mesh or solve job of an analysis and drop what it computed.",
        _schema({"document": _DOCUMENT, "analysis": _ANALYSIS}, ("analysis",)),
    ),
    (
        "fem_show_result",
        _show_result,
        True,
        "Color the result in the 3D view, with a legend, and hide the part. Look at it with "
        "capture_viewport. Needs the graphical interface.",
        _schema(
            {
                "document": _DOCUMENT,
                "analysis": _ANALYSIS,
                "field": {
                    "type": "string",
                    "enum": list(_RESULT_FIELDS),
                    "default": "von_mises",
                },
                "eigenmode": {"type": "integer", "minimum": 1},
                "deformation_scale": {
                    "type": "number",
                    "minimum": 0,
                    "default": 0,
                    "description": "Show the displacement, multiplied by this.",
                },
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            },
            ("analysis",),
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
                annotations={"readOnlyHint": False},
            )
        )
