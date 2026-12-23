# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the FEM tools with Gmsh and CalculiX on a cantilever.

The results are compared with beam theory, so a wrong unit or direction shows.
"""

import json
import math
import time
import unittest
from unittest import mock

import FreeCAD
import Part  # noqa: F401  -- registers the Part object types

from mcpserver import guards, protocol, tools_document, tools_fem, tools_inspect

_LENGTH, _WIDTH, _HEIGHT = 100.0, 10.0, 10.0
_FORCE = 100.0
_MODULUS = 210000.0
_INERTIA = _WIDTH * _HEIGHT**3 / 12
_DEFLECTION = _FORCE * _LENGTH**3 / (3 * _MODULUS * _INERTIA)
_JOB_TIMEOUT = 60.0


class TestMcpFem(unittest.TestCase):
    def setUp(self):
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        self.addCleanup(tools_fem.end_all_jobs)
        registries = (
            protocol.ToolRegistry(),
            protocol.ResourceRegistry(),
            protocol.PromptRegistry(),
        )
        for provider in (tools_document, tools_inspect, tools_fem):
            provider.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpFem")
        self.document.UndoMode = 1
        self.beam = self.document.addObject("Part::Box", "Beam")
        self.beam.Length, self.beam.Width, self.beam.Height = _LENGTH, _WIDTH, _HEIGHT
        self.document.recompute()

    def close_documents(self):
        for name in set(FreeCAD.listDocuments()) - self.initial_documents:
            FreeCAD.closeDocument(name)

    def call(self, tool, **arguments):
        message = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
        return self.engine.handle(message)

    def ok(self, tool, **arguments):
        response = self.call(tool, **arguments)
        self.assertIn("result", response, response)
        self.assertFalse(response["result"].get("isError"), response)
        return json.loads(response["result"]["content"][0]["text"])

    def refused(self, code, tool, **arguments):
        response = self.call(tool, **arguments)
        self.assertIn(code, json.dumps(response), response)
        return response

    def token(self):
        return self.ok("inspect_geometry", object="Beam")["state_token"]

    def face(self, axis, value):
        for number, face in enumerate(self.beam.Shape.Faces, 1):
            if abs(face.CenterOfMass[axis] - value) < 1e-6:
                return f"Beam:Face{number}"
        return self.fail("no such face")

    def wait(self, analysis):
        end = time.monotonic() + _JOB_TIMEOUT
        while time.monotonic() < end:
            status = self.ok("fem_get_status", analysis=analysis)
            if status["state"] != "running":
                return status
            time.sleep(0.1)
        return self.fail("the job did not end")

    def cantilever(self, **arguments):
        analysis = self.ok("fem_create_analysis", object="Beam", **arguments)["analysis"]
        self.ok(
            "fem_add_constraint",
            analysis=analysis,
            type="fixed",
            references=[self.face(0, 0.0)],
            state_token=self.token(),
        )
        return analysis

    def mesh(self, analysis):
        self.assertEqual(
            self.ok("fem_generate_mesh", analysis=analysis, max_element_size=5)["state"], "running"
        )
        return self.wait(analysis)

    def first_frequency(self):
        """Euler-Bernoulli, in mm, t and s."""
        return (1.8751**2 / (2 * math.pi * _LENGTH**2)) * math.sqrt(
            _MODULUS * _INERTIA / (7.85e-9 * _WIDTH * _HEIGHT)
        )

    def test_static_cantilever(self):
        analysis = self.cantilever()
        load = self.ok(
            "fem_add_constraint",
            analysis=analysis,
            type="force",
            references=[self.face(0, _LENGTH)],
            state_token=self.token(),
            force=_FORCE,
            direction=[0, 0, -2],
        )
        for value, expected in zip(load["direction"], (0, 0, -1)):
            self.assertAlmostEqual(value, expected)
        self.refused("NO_MESH", "fem_solve", analysis=analysis)

        status = self.mesh(analysis)
        self.assertEqual((status["state"], status["job"]), ("done", "mesh"))
        self.assertGreater(status["mesh"]["volume_elements"], 100)

        self.ok("fem_solve", analysis=analysis)
        status = self.wait(analysis)
        self.assertEqual((status["state"], status["job"]), ("done", "solve"))
        (result,) = status["results"]
        displacement = result["max_displacement"]
        self.assertLess(abs(displacement["value"] / _DEFLECTION - 1), 0.03)
        self.assertAlmostEqual(displacement["position"][0], _LENGTH)
        mesh_result = self.document.getObject(result["object"])
        lowest = min(vector.z for vector in mesh_result.DisplacementVectors)
        self.assertLess(abs(lowest / -_DEFLECTION - 1), 0.03)
        # Beam theory gives 60 MPa at the support; the clamped edge adds to it.
        stress = result["max_von_mises"]["value"]
        self.assertTrue(50 < stress < 150, stress)
        self.assertLess(result["max_von_mises"]["position"][0], 10)
        self.assertAlmostEqual(result["safety_factor"], 235 / stress)

        again = self.ok("fem_get_status", analysis=analysis)
        self.assertEqual((again["state"], again["results"]), ("no_job", [result]))
        self.refused("GUI_REQUIRED", "fem_show_result", analysis=analysis)

    def test_frequency(self):
        analysis = self.cantilever(analysis_type="frequency", eigenmodes=2)
        self.mesh(analysis)
        self.ok("fem_solve", analysis=analysis)
        results = self.wait(analysis)["results"]
        self.assertEqual([result["eigenmode"] for result in results], [1, 2])
        self.assertLess(abs(results[0]["frequency"] / self.first_frequency() - 1), 0.03)

    def test_the_default_mesh_is_fine_enough(self):
        analysis = self.cantilever(analysis_type="frequency", eigenmodes=1)
        self.ok("fem_generate_mesh", analysis=analysis)
        self.wait(analysis)
        self.ok("fem_solve", analysis=analysis)
        (result,) = self.wait(analysis)["results"]
        self.assertLess(abs(result["frequency"] / self.first_frequency() - 1), 0.03)

    def test_other_loads(self):
        analysis = self.cantilever(material="aluminium_6061_t6")
        top = self.face(2, _HEIGHT)
        token = self.token()
        load = self.ok(
            "fem_add_constraint",
            analysis=analysis,
            type="pressure",
            references=[top],
            state_token=token,
            pressure=0.1,
        )
        self.assertAlmostEqual(
            self.document.getObject(load["constraint"]).Pressure.getValueAs("MPa").Value, 0.1
        )
        support = self.ok(
            "fem_add_constraint",
            analysis=analysis,
            type="displacement",
            references=[self.face(0, _LENGTH)],
            state_token=token,
            z=0,
        )
        support = self.document.getObject(support["constraint"])
        self.assertEqual((support.xFree, support.yFree, support.zFree), (True, True, False))
        self.ok("fem_add_constraint", analysis=analysis, type="self_weight")
        self.mesh(analysis)
        self.ok("fem_solve", analysis=analysis)
        (result,) = self.wait(analysis)["results"]
        mesh_result = self.document.getObject(result["object"])
        # The pressure pushes on the top face, so the beam goes down.
        lowest = min(mesh_result.DisplacementVectors, key=lambda vector: vector.z)
        highest = max(mesh_result.DisplacementVectors, key=lambda vector: vector.z)
        self.assertLess(lowest.z, -10 * abs(highest.z))

    def test_refusals_change_nothing(self):
        self.refused("OBJECT_NOT_FOUND", "fem_create_analysis", object="Missing")
        self.refused(
            "INVALID_ARGUMENT",
            "fem_create_analysis",
            object="Beam",
            material="pla",
            custom_material={"youngs_modulus": 1, "poisson_ratio": 0.3, "density": 1},
        )
        analysis = self.cantilever()
        names = [obj.Name for obj in self.document.Objects]
        undo = self.document.UndoCount
        face = self.face(0, _LENGTH)
        token = self.token()
        for code, arguments in (
            ("INVALID_ARGUMENT", {"type": "force", "references": [face]}),
            ("INVALID_ARGUMENT", {"type": "fixed", "references": [face], "force": 1}),
            ("INVALID_ARGUMENT", {"type": "displacement", "references": [face]}),
            ("INVALID_ARGUMENT", {"type": "force", "references": ["Beam:Edge1"], "force": 1}),
            ("INVALID_REFERENCE", {"type": "pressure", "references": ["Beam:Edge1"], "pressure": 1}),
        ):
            with self.subTest(arguments):
                self.refused(
                    code, "fem_add_constraint", analysis=analysis, state_token=token, **arguments
                )
        self.refused("NOT_AN_ANALYSIS", "fem_solve", analysis="Beam")
        self.assertEqual([obj.Name for obj in self.document.Objects], names)
        self.assertEqual(self.document.UndoCount, undo)

    def test_missing_constraints_are_named(self):
        analysis = self.ok("fem_create_analysis", object="Beam")["analysis"]
        self.mesh(analysis)
        self.refused("ANALYSIS_INCOMPLETE", "fem_solve", analysis=analysis)

    def test_a_job_can_be_canceled_and_fails_clearly(self):
        analysis = self.cantilever()
        with mock.patch.object(tools_fem, "_program", return_value="/bin/cat"):
            # "cat" has no option -v 3, so it ends with an error.
            self.ok("fem_generate_mesh", analysis=analysis)
            job = tools_fem._jobs[self.document.Name, analysis]
            job.process.wait(_JOB_TIMEOUT)
        self.refused("JOB_FAILED", "fem_get_status", analysis=analysis)
        self.assertEqual(tools_fem._jobs, {})

        self.ok("fem_generate_mesh", analysis=analysis, max_element_size=0.4)
        process = tools_fem._jobs[self.document.Name, analysis].process
        self.refused("JOB_EXISTS", "fem_generate_mesh", analysis=analysis)
        self.assertEqual(self.ok("fem_cancel", analysis=analysis)["canceled"], "mesh")
        self.assertIsNotNone(process.returncode)
        self.assertIsNone(self.ok("fem_cancel", analysis=analysis)["canceled"])

    def test_a_job_ends_with_its_document(self):
        analysis = self.cantilever()
        self.ok("fem_generate_mesh", analysis=analysis, max_element_size=0.4)
        process = tools_fem._jobs[self.document.Name, analysis].process
        FreeCAD.closeDocument(self.document.Name)
        tools_fem._drop_orphans()
        self.assertEqual(tools_fem._jobs, {})
        self.assertIsNotNone(process.returncode)

    def test_a_missing_program_is_named(self):
        with mock.patch.object(tools_fem.shutil, "which", return_value=None):
            with self.assertRaises(guards.GuardError) as caught:
                tools_fem._program("ccx", "Ccx", "mcpNoSuchPreference")
        self.assertEqual(caught.exception.code, "PROGRAM_NOT_FOUND")
