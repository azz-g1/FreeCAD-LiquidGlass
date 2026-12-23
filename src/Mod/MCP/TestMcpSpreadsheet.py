# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the spreadsheet tools."""

import json
import unittest

import FreeCAD
import Part  # noqa: F401  -- registers Part::Box

from mcpserver import protocol, tools_document, tools_spreadsheet


class TestMcpSpreadsheet(unittest.TestCase):
    def setUp(self):
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        registries = (
            protocol.ToolRegistry(),
            protocol.ResourceRegistry(),
            protocol.PromptRegistry(),
        )
        for provider in (tools_document, tools_spreadsheet):
            provider.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpSpreadsheet")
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
        response = self.call(tool, **arguments)
        self.assertIn(code, json.dumps(response), response)

    def write_sizes(self):
        return self.ok(
            "spreadsheet_write",
            name="Sizes",
            cells=[
                {"cell": "A1", "value": "Bore", "style": ["bold"], "alignment": "center"},
                {"cell": "B1", "value": "80.5 mm", "alias": "Bore", "background": [1, 1, 0]},
                {"cell": "B2", "value": "=Bore/2", "alias": "Radius", "unit": "mm"},
                {"cell": "B3", "value": 4},
            ],
            column_widths={"A": 150},
        )

    def test_cells_drive_the_model(self):
        result = self.write_sizes()
        self.assertEqual(result["spreadsheet"], "Sizes")
        self.assertEqual(result["undo_count"], 1)
        values = {cell["cell"]: cell["value"] for cell in result["cells"]}
        self.assertEqual(values["A1"], "Bore")
        self.assertEqual((values["B1"]["value"], values["B2"]["value"]), (80.5, 40.25))
        self.assertEqual(values["B3"], 4)
        box = self.document.addObject("Part::Box", "Box")
        self.ok("set_expression", object="Box", property="Length", expression="Sizes.Radius")
        self.assertEqual(box.Length.Value, 40.25)
        self.ok(
            "spreadsheet_write", spreadsheet="Sizes", cells=[{"cell": "B1", "value": "90 mm"}]
        )
        self.assertEqual(box.Length.Value, 45)
        self.ok("undo")
        self.assertEqual(box.Length.Value, 40.25)

    def test_table_and_range(self):
        rows = [["Part", "Count"], ["Bolt", 10], ["Nut", None], ["Sum", "=D4+1"]]
        self.ok("spreadsheet_write", table={"start": "C3", "rows": rows})
        result = self.ok("spreadsheet_read", spreadsheet="Spreadsheet")
        cells = {cell["cell"]: cell["value"] for cell in result["cells"]}
        self.assertEqual(cells["D6"], 11)
        self.assertEqual(list(cells), ["C3", "D3", "C4", "D4", "C5", "C6", "D6"])
        result = self.ok("spreadsheet_read", spreadsheet="Spreadsheet", range="C4:D4")
        self.assertEqual([cell["value"] for cell in result["cells"]], ["Bolt", 10])
        self.assertEqual(tools_spreadsheet._address(*tools_spreadsheet._position("AZ12")), "AZ12")

    def test_errors_are_refused_and_rolled_back(self):
        def refused(code, *cells):
            self.refused(code, "spreadsheet_write", cells=list(cells))
            self.assertEqual(self.document.Objects, [])

        refused("CELL_ERROR", {"cell": "A1", "value": "=1/0"})
        refused("CELL_ERROR", {"cell": "A1", "value": "=Missing.Length"})
        refused("INVALID_CELL", {"cell": "A1", "value": "=1+*2"})
        refused("INVALID_CELL", {"cell": "A1", "value": 1, "alias": "mm"})
        refused("INVALID_CELL", {"cell": "A1", "value": 1, "unit": "nonsense"})
        refused("INVALID_ARGUMENT", {"cell": "1A", "value": 1})
        refused("INVALID_ARGUMENT", {"cell": "A1", "value": 1}, {"cell": "A1", "value": 2})
        self.document.addObject("Part::Box", "Box")
        self.refused("NOT_A_SPREADSHEET", "spreadsheet_read", spreadsheet="Box")

    def test_text_that_looks_like_an_error_is_text(self):
        result = self.ok("spreadsheet_write", cells=[{"cell": "A1", "value": "ERR: none"}])
        self.assertEqual(result["cells"][0]["value"], "ERR: none")
        self.assertNotIn("error", result["cells"][0])


if __name__ == "__main__":
    unittest.main()
