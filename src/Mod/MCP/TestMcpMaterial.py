# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the material and mass tools."""

import json
import unittest

import FreeCAD

from mcpserver import protocol, tools_assembly, tools_fem, tools_material, tools_part


class TestMcpMaterial(unittest.TestCase):
    def setUp(self):
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        registries = (
            protocol.ToolRegistry(),
            protocol.ResourceRegistry(),
            protocol.PromptRegistry(),
        )
        for provider in (tools_part, tools_material, tools_assembly, tools_fem):
            provider.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpMaterial")
        self.document.UndoMode = 1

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
        before = [obj.Name for obj in self.document.Objects]
        response = self.call(tool, **arguments)
        self.assertIn(code, json.dumps(response), response)
        self.assertEqual([obj.Name for obj in self.document.Objects], before)

    def box(self, name="Box", size=(100, 100, 100), position=(0, 0, 0)):
        box = self.document.addObject("Part::Box", name)
        box.Length, box.Width, box.Height = size
        box.Placement.Base = FreeCAD.Vector(*position)
        self.document.recompute()
        return box

    def close(self, values, wanted, places=5):
        self.assertEqual(len(values), len(wanted))
        for value, target in zip(values, wanted):
            self.assertAlmostEqual(value, target, places)

    # -- the library

    def test_search_by_words_and_values(self):
        found = self.ok("material_search", query="6061")
        (row,) = found["materials"]
        self.assertEqual(row["name"], "Aluminum-6061-T6")
        self.assertAlmostEqual(row["density_kg_m3"], 2700)
        self.assertAlmostEqual(row["youngs_modulus_mpa"], 68900)
        self.assertAlmostEqual(row["yield_strength_mpa"], 276)
        self.assertAlmostEqual(row["thermal_conductivity_w_m_k"], 167)
        self.assertEqual(row["category"], "Metal/Aluminum")
        by_number = self.ok("material_search", query="1.0037")
        self.assertEqual([item["name"] for item in by_number["materials"]], ["Steel-S235JR"])
        # Both spellings of the metal are in the library.
        self.assertEqual(
            self.ok("material_search", query="aluminium")["total"],
            self.ok("material_search", query="aluminum")["total"],
        )

    def test_search_by_limits(self):
        limits = {"min_yield_strength_mpa": 300, "max_density_kg_m3": 5000}
        found = self.ok("material_search", limit=100, **limits)
        self.assertGreater(found["total"], 0)
        for row in found["materials"]:
            self.assertGreaterEqual(row["yield_strength_mpa"], 300)
            self.assertLessEqual(row["density_kg_m3"], 5000)
        everything = self.ok("material_search", limit=3)
        self.assertEqual(len(everything["materials"]), 3)
        self.assertGreater(everything["total"], 100)
        self.assertEqual(self.ok("material_search", query="unobtainium")["total"], 0)

    def test_unknown_materials_are_refused_with_similar_names(self):
        self.box()
        response = self.call("material_assign", objects=["Box"], material="S235")
        self.assertIn("MATERIAL_NOT_FOUND", str(response))
        self.assertIn("Steel-S235JR", str(response))
        self.assertEqual(self.document.Box.ShapeMaterial.Name, "Default")

    # -- assigning

    def test_assigned_material_gives_the_mass(self):
        self.box()
        undo = self.document.UndoCount
        result = self.ok("material_assign", objects=["Box"], material="steel-s235jr")
        self.assertEqual(result["material"]["name"], "Steel-S235JR")
        self.assertEqual(self.document.UndoCount, undo + 1)
        mass = self.ok("mass_properties", objects=["Box"])
        self.assertTrue(mass["complete"])
        self.assertAlmostEqual(mass["mass"], 7.8, 4)
        self.close(mass["center_of_mass"], (50, 50, 50))
        side = 7.8 * (100**2 + 100**2) / 12
        for i, row in enumerate(mass["inertia_at_center_of_mass"]):
            self.close(row, [side if i == k else 0 for k in range(3)], 2)
        self.document.undo()
        self.assertEqual(self.document.Box.ShapeMaterial.Name, "Default")

    def test_custom_material(self):
        self.box()
        custom = {"name": "Printed", "density_kg_m3": 1250, "poisson_ratio": 0.35}
        custom["youngs_modulus_mpa"] = 2100
        result = self.ok("material_assign", objects=["Box"], custom=custom)
        self.assertEqual(result["material"], custom)
        self.assertAlmostEqual(self.ok("mass_properties", objects=["Box"])["mass"], 1.25)
        for strength in ({"yield_strength_mpa": 50}, {"tensile_strength_mpa": 60}):
            for more in (strength, {**strength, "yield_strength_mpa": 45}):
                with self.subTest(more=more):
                    wanted = {**custom, **more}
                    result = self.ok("material_assign", objects=["Box"], custom=wanted)
                    self.assertEqual(result["material"], wanted)
        self.assertAlmostEqual(self.ok("mass_properties", objects=["Box"])["mass"], 1.25)

    def test_body_passes_the_material_to_its_features(self):
        body = self.document.addObject("PartDesign::Body", "Body")
        body.newObject("PartDesign::AdditiveBox", "Block")
        self.document.recompute()
        self.ok("material_assign", objects=["Body"], material="Aluminum-6061-T6")
        self.assertEqual(self.document.Block.ShapeMaterial.Name, "Aluminum-6061-T6")
        self.assertAlmostEqual(self.ok("mass_properties", objects=["Body"])["mass"], 0.0027)

    def test_everything_in_a_container_but_not_what_is_hidden(self):
        part = self.document.addObject("App::Part", "Part")
        base, tool = self.box("Base"), self.box("Tool", (10, 10, 100))
        cut = self.document.addObject("Part::Cut", "Cut")
        cut.Base, cut.Tool = base, tool
        plane = self.document.addObject("PartDesign::Plane", "Plane")
        for obj in (cut, base, tool, plane):
            part.addObject(obj)
        base.Visibility = tool.Visibility = False
        self.document.recompute()
        result = self.ok("material_assign", objects=["Part"], material="Steel-S235JR")
        self.assertEqual(result["objects"], ["Cut"])
        mass = self.ok("mass_properties", objects=["Part"])
        self.assertAlmostEqual(mass["mass"], 7.8 * 0.99, 4)
        self.assertEqual(mass["part_count"], 1)

    # -- mass

    def test_parts_without_a_density_are_named(self):
        self.box()
        self.box("Other", position=(100, 0, 0))
        self.ok("material_assign", objects=["Box"], material="Steel-S235JR")
        mass = self.ok("mass_properties", objects=["Box", "Other"])
        self.assertFalse(mass["complete"])
        self.assertEqual(mass["without_density"], ["Other"])
        self.assertAlmostEqual(mass["mass"], 7.8, 4)
        mass = self.ok(
            "mass_properties", objects=["Box", "Other"], material_for_others="Aluminum-6061-T6"
        )
        self.assertTrue(mass["complete"])
        self.assertAlmostEqual(mass["mass"], 10.5, 4)
        self.assertAlmostEqual(mass["center_of_mass"][0], (7.8 * 50 + 2.7 * 150) / 10.5, 4)
        self.close(mass["size"], (200, 100, 100))
        self.assertEqual(set(mass["by_material"]), {"Steel-S235JR", "Aluminum-6061-T6"})
        self.assertEqual(self.document.Other.ShapeMaterial.Name, "Default")
        nothing = self.ok("mass_properties", objects=["Other"])
        self.assertNotIn("mass", nothing)

    def test_two_halves_have_the_inertia_of_the_whole(self):
        self.box("Whole", (60, 40, 20), (7, 8, 9))
        self.box("Left", (25, 40, 20), (7, 8, 9))
        self.box("Right", (35, 40, 20), (32, 8, 9))
        self.ok(
            "material_assign", objects=["Whole", "Left", "Right"], material="Steel-S235JR"
        )
        whole = self.ok("mass_properties", objects=["Whole"])
        halves = self.ok("mass_properties", objects=["Left", "Right"])
        self.close(halves["center_of_mass"], whole["center_of_mass"])
        for row, wanted in zip(
            halves["inertia_at_center_of_mass"], whole["inertia_at_center_of_mass"]
        ):
            self.close(row, wanted)

    def test_links_and_moved_containers_count_at_their_place(self):
        part = self.document.addObject("App::Part", "Part")
        part.addObject(self.box())
        part.Placement.Base = FreeCAD.Vector(0, 0, 500)
        link = self.document.addObject("App::Link", "Copy")
        link.LinkedObject = part
        link.LinkTransform = False
        link.Placement.Base = FreeCAD.Vector(1000, 0, 500)
        row = self.document.addObject("App::Link", "Row")
        row.LinkedObject = self.document.Box
        row.ElementCount = 3
        self.document.recompute()
        self.ok("material_assign", objects=["Copy"], material="Steel-S235JR")
        self.assertEqual(self.document.Box.ShapeMaterial.Name, "Steel-S235JR")
        mass = self.ok("mass_properties", objects=["Part", "Copy"])
        self.assertAlmostEqual(mass["mass"], 15.6, 4)
        self.close(mass["center_of_mass"], (550, 50, 550))
        (only,) = mass["parts"]
        self.assertEqual((only["object"], only["quantity"]), ("Box", 2))
        self.assertAlmostEqual(self.ok("mass_properties", objects=["Row"])["mass"], 23.4, 4)

    def test_an_assembly(self):
        self.box()
        self.box("Lid", (100, 100, 10), (0, 0, 100))
        assembly = self.ok("assembly_create", components=["Box", "Lid"], ground="Box")["assembly"]
        self.ok("material_assign", objects=[assembly], material="Steel-S235JR")
        mass = self.ok("mass_properties", objects=[assembly])
        self.assertAlmostEqual(mass["mass"], 7.8 * 1.1, 4)
        self.assertEqual(mass["part_count"], 2)

    # -- simulation

    def test_an_analysis_takes_the_material_of_the_part(self):
        self.box()
        first = self.ok("fem_create_analysis", object="Box")
        self.assertEqual(first["material"]["Name"], "steel_s235")
        self.ok("material_assign", objects=["Box"], material="Aluminum-6061-T6")
        second = self.ok("fem_create_analysis", object="Box")["material"]
        self.assertEqual(second["Name"], "Aluminum-6061-T6")
        card = self.document.getObject(second["object"]).Material
        modulus = FreeCAD.Units.Quantity(card["YoungsModulus"]).getValueAs("MPa").Value
        self.assertAlmostEqual(modulus, 68900)
        third = self.ok("fem_create_analysis", object="Box", material="pla")
        self.assertEqual(third["material"]["Name"], "pla")

    def test_refusals_change_nothing(self):
        self.box()
        custom = {"name": "X", "density_kg_m3": 1}
        for code, arguments in (
            ("INVALID_ARGUMENT", {"objects": ["Box"]}),
            ("INVALID_ARGUMENT", {"objects": ["Box"], "material": "X", "custom": custom}),
            ("OBJECT_NOT_FOUND", {"objects": ["Missing"], "custom": custom}),
        ):
            with self.subTest(arguments=arguments):
                self.refused(code, "material_assign", **arguments)
        self.document.addObject("App::DocumentObjectGroup", "Empty")
        self.refused("NO_SOLID", "material_assign", objects=["Empty"], custom=custom)
        self.refused("NO_SOLID", "mass_properties", objects=["Empty"])
