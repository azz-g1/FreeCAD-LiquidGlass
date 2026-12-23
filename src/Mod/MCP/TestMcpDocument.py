# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the document tools and of the shared workspace and transaction guards.

Tools are called through the protocol engine, so that the argument schemas and the
shape of the results are checked too. Every file lives in a temporary directory.
"""

import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import FreeCAD
import Part  # noqa: F401  -- registers the Part object types
import Sketcher  # noqa: F401  -- registers the sketch object type

import mcpserver
from mcpserver import config, guards, protocol, tools_document

_MUTATING = {
    "activate_workbench",
    "close_document",
    "create_document",
    "delete_object",
    "open_document",
    "recompute_document",
    "redo",
    "save_document",
    "set_active_document",
    "set_expression",
    "undo",
}
_READING = {"get_server_status", "list_documents", "list_workbenches"}


class _Proxy:
    """A Python proxy, as scripted objects have one."""

    def execute(self, obj):
        pass


def _write_archive(path, entries):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries:
            archive.writestr(name, content)


# What the GUI saves for the idle TempoVis of a native sketch.
_NULL_PYTHON = '<Python value="bnVsbA==" encoded="yes" json="yes"/>'


def _tempovis(content=_NULL_PYTHON, name="TempoVis", extra=""):
    return (
        f'<Property name="{name}" type="App::PropertyPythonObject" status="16777217"{extra}>'
        f"\n    {content}\n</Property>"
    )


def _view_providers(prop, after=""):
    return (
        '<ViewProviderData Count="1">'
        '<ViewProvider name="Sketch" expanded="0" treeRank="4608" Extensions="True">'
        '<Extensions Count="1"><Extension type="Gui::ViewProviderSuppressibleExtension"'
        ' name="ViewProviderSuppressibleExtension"></Extension></Extensions>'
        f'<Properties Count="1" TransientCount="0">{prop}</Properties>'
        f"{after}</ViewProvider></ViewProviderData>"
    )


def _declaration(type_id="Sketcher::SketchObject", extra=""):
    return f'<Object type="{type_id}" name="Sketch"{extra}/>'


class _ToolTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(os.path.realpath(temporary.name))
        self.workspace = self.base / "ws"
        self.outside = self.base / "outside"
        self.workspace.mkdir()
        self.outside.mkdir()
        self.settings = config.Settings(allowed_workspace=str(self.workspace))
        patch = mock.patch.object(config, "load_settings", lambda *args: self.settings)
        patch.start()
        self.addCleanup(patch.stop)
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        self.engine = self.make_engine()

    @staticmethod
    def make_engine():
        registries = (protocol.ToolRegistry(), protocol.ResourceRegistry())
        registries += (protocol.PromptRegistry(),)
        tools_document.register(*registries)
        return protocol.McpProtocolEngine(*registries)

    def close_documents(self):
        """Close the documents that this test opened."""
        for name in set(FreeCAD.listDocuments()) - self.initial_documents:
            if name in FreeCAD.listDocuments():
                FreeCAD.closeDocument(name)

    def call(self, tool, **arguments):
        """Call a tool and return its result, checked for both representations."""
        response = self.engine.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            }
        )
        self.assertIn("result", response, response)
        result = response["result"]
        self.assertEqual(result["content"][0]["type"], "text")
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        return result

    def ok(self, tool, **arguments):
        result = self.call(tool, **arguments)
        self.assertFalse(result["isError"], result["structuredContent"])
        return result["structuredContent"]

    def refused(self, code, tool, **arguments):
        result = self.call(tool, **arguments)
        self.assertTrue(result["isError"], result["structuredContent"])
        error = result["structuredContent"]["error"]
        self.assertEqual(error["code"], code, error)
        return error

    def box_document(self, name="McpBox"):
        document = FreeCAD.newDocument(name)
        box = document.addObject("Part::Box", "Box")
        document.recompute()
        return document, box

    def files(self):
        """Every file and link below the temporary directory, with its content."""
        found = {}
        for directory, names, files in os.walk(self.base):
            for name in names + files:
                path = Path(directory) / name
                if path.is_symlink():
                    found[str(path)] = os.readlink(path)
                elif path.is_file():
                    found[str(path)] = path.read_bytes()
                else:
                    found[str(path)] = None
        return found


class TestMcpDocumentTools(_ToolTestCase):
    def test_registration(self):
        self.assertIn("mcpserver.tools_document", mcpserver.get_provider_modules())
        self.assertIn("TestMcpDocument", FreeCAD.__unit_test__)
        registries = (protocol.ToolRegistry(), protocol.ResourceRegistry())
        registries += (protocol.PromptRegistry(),)
        tools_document.register(*registries)
        specs = {spec.name: spec.mutates for spec in registries[0].specs()}
        self.assertEqual(set(specs), _MUTATING | _READING)
        self.assertEqual({name for name, mutates in specs.items() if mutates}, _MUTATING)

    def test_document_lifecycle(self):
        name = self.ok("create_document", name="McpLife", label="Life")["name"]
        other = self.ok("create_document", name="McpOther")["name"]
        listed = self.ok("list_documents")
        self.assertEqual(listed["active_document"], other)
        self.assertLessEqual({name, other}, {entry["name"] for entry in listed["documents"]})
        self.assertTrue(self.ok("set_active_document", document=name)["active"])

        FreeCAD.getDocument(name).addObject("Part::Box", "Box")
        self.assertEqual(self.ok("recompute_document")["errors"], [])
        self.refused("NO_FILE_NAME", "save_document")
        saved = self.ok("save_document", path="life")
        target = self.workspace / "life.FCStd"
        self.assertEqual(saved["saved_to"], str(target))
        self.assertEqual(saved["file_name"], str(target))
        self.assertEqual(saved["label"], "life")
        self.assertTrue(target.is_file())
        self.ok("save_document")  # its own file needs no overwrite
        self.assertEqual(os.listdir(self.workspace).count("life.FCStd"), 1)
        self.assertFalse([n for n in os.listdir(self.workspace) if n.startswith(".mcp-")])

        self.assertEqual(self.ok("close_document", document=name)["closed"], name)
        self.refused("DOCUMENT_NOT_FOUND", "close_document", document=name)
        opened = self.ok("open_document", path="life.FCStd")
        self.assertEqual(opened["object_count"], 1)
        self.assertEqual(opened["invalid_objects"], {})
        self.assertFalse(opened["already_open"])
        self.assertTrue(self.ok("open_document", path=str(target))["already_open"])
        self.refused("FILE_NOT_FOUND", "open_document", path="absent.FCStd")

        status = self.ok("get_server_status")
        self.assertIn(status["server"]["state"], ("stopped", "running", "error"))
        self.assertEqual(status["active_document"], opened["name"])
        self.assertEqual(status["workspace"], str(self.workspace))
        self.assertFalse(status["busy"])
        self.assertTrue(status["modules"]["Part"])

    def test_undo_and_redo(self):
        document, box = self.box_document()
        self.refused("NOTHING_TO_UNDO", "undo", document=document.Name)
        self.refused("NOTHING_TO_REDO", "redo", document=document.Name)
        result = self.ok("set_expression", object="Box", property="Length", expression="3 * 10 mm")
        self.assertEqual((result["undo_count"], result["redo_count"]), (1, 0))

        undone = self.ok("undo", document=document.Name)
        self.assertEqual(undone["transaction"], "MCP: set_expression")
        self.assertEqual((undone["undo_count"], undone["redo_count"]), (0, 1))
        self.assertEqual(box.Length.Value, 10)
        self.assertEqual(box.ExpressionEngine, [])

        redone = self.ok("redo", document=document.Name)
        self.assertEqual((redone["undo_count"], redone["redo_count"]), (1, 0))
        self.assertEqual(box.Length.Value, 30)

    def test_expression_drives_property(self):
        document, box = self.box_document()
        variables = document.addObject("App::VarSet", "VarSet")
        variables.addProperty("App::PropertyLength", "Width", "Base")
        variables.Width = 20
        result = self.ok(
            "set_expression", object="Box", property="Length", expression="VarSet.Width"
        )
        self.assertEqual(result["expressions"], {"Length": "VarSet.Width"})
        self.assertEqual(box.Length.Value, 20)
        variables.Width = 35
        self.ok("recompute_document")
        self.assertEqual(box.Length.Value, 35)

        self.refused("PROPERTY_NOT_FOUND", "set_expression", object="Box", property="Nope",
                     expression="1")
        self.refused("OBJECT_NOT_FOUND", "set_expression", object="Nope", property="Length",
                     expression="1")
        error = self.refused("INVALID_EXPRESSION", "set_expression", object="Box",
                             property="Width", expression="1 +")
        self.assertTrue(error["details"]["rolled_back"])
        self.assertEqual(document.getBookedTransactionID(), 0)

        self.ok("set_expression", object="Box", property="Length", expression=None)
        self.assertEqual(box.ExpressionEngine, [])

    def test_delete_object_reports_dependents(self):
        document, box = self.box_document()
        tool = document.addObject("Part::Box", "Tool")
        cut = document.addObject("Part::Cut", "Cut")
        cut.Base = box
        cut.Tool = tool
        document.recompute()
        expected = [{"document": document.Name, "name": "Cut", "type": "Part::Cut"}]

        error = self.refused("HAS_DEPENDENTS", "delete_object", name="Box")
        self.assertEqual(error["details"]["dependents"], expected)
        self.assertIsNotNone(document.getObject("Box"))
        self.assertEqual(document.UndoCount, 0)

        result = self.ok("delete_object", name="Box", force=True)
        self.assertEqual(result["dependents_before"], expected)
        self.assertEqual([entry["name"] for entry in result["dependents_after"]], ["Cut"])
        self.assertTrue(result["dependents_after"][0]["invalid"])
        self.assertEqual(result["removed_objects"], ["Box"])
        self.assertIsNone(document.getObject("Box"))

        self.ok("undo")
        self.assertEqual(document.getObject("Cut").Base.Name, "Box")

    def test_registration_without_freecadgui(self):
        registries = (protocol.ToolRegistry(), protocol.ResourceRegistry())
        registries += (protocol.PromptRegistry(),)
        providers = lambda: ("mcpserver.tools_document",)  # noqa: E731
        with (
            mock.patch.dict(sys.modules, {"FreeCADGui": None}),
            mock.patch.object(mcpserver, "tools_document", tools_document),
            mock.patch.object(mcpserver, "get_provider_modules", providers),
            mock.patch.object(FreeCAD, "GuiUp", 0),
        ):
            del sys.modules["mcpserver.tools_document"]
            loaded = protocol.load_registered_providers(*registries)
            self.assertEqual(loaded, ("mcpserver.tools_document",))
            self.engine = protocol.McpProtocolEngine(*registries)
            self.refused("GUI_UNAVAILABLE", "list_workbenches")
            self.refused("GUI_UNAVAILABLE", "activate_workbench", name="PartWorkbench")
            self.assertFalse(self.ok("get_server_status")["modules"]["FreeCADGui"])


class TestMcpTransactionGuards(_ToolTestCase):
    def setUp(self):
        super().setUp()
        self.document, self.box = self.box_document()

    def assert_all_refuse_transaction(self):
        name = self.document.Name
        booked = self.document.getBookedTransactionID()
        state = (len(self.document.Objects), self.document.UndoCount, self.box.ExpressionEngine)
        self.refused("ACTIVE_TRANSACTION", "set_expression", document=name, object="Box",
                     property="Length", expression="5 mm")
        self.refused("ACTIVE_TRANSACTION", "delete_object", document=name, name="Box")
        self.refused("ACTIVE_TRANSACTION", "recompute_document", document=name)
        self.refused("ACTIVE_TRANSACTION", "undo", document=name)
        self.assertEqual(self.document.getBookedTransactionID(), booked)
        self.assertEqual(
            (len(self.document.Objects), self.document.UndoCount, self.box.ExpressionEngine), state
        )

    def test_booked_transaction_is_refused(self):
        self.document.openTransaction("user")
        self.assertNotEqual(self.document.getBookedTransactionID(), 0)
        self.assertFalse(self.document.HasPendingTransaction)
        self.assert_all_refuse_transaction()
        self.document.abortTransaction()

    def test_active_transaction_is_refused(self):
        self.document.openTransaction("user")
        self.document.addObject("App::VarSet", "Pending")
        self.assertTrue(self.document.HasPendingTransaction)
        self.assert_all_refuse_transaction()
        self.assertIsNotNone(self.document.getObject("Pending"))
        self.document.abortTransaction()

        # One that was started for the application, while another document is active.
        FreeCAD.setActiveDocument(FreeCAD.newDocument("McpActive").Name)
        FreeCAD.setActiveTransaction("user")
        try:
            self.assert_all_refuse_transaction()
        finally:
            FreeCAD.closeActiveTransaction()

    def test_redo_history_is_preserved(self):
        arguments = {"object": "Box", "property": "Length", "expression": "5 mm"}
        name = self.document.Name
        self.ok("set_expression", document=name, **arguments)
        self.ok("undo", document=name)
        self.refused("REDO_HISTORY_PRESENT", "set_expression", document=name, **arguments)
        self.refused("REDO_HISTORY_PRESENT", "delete_object", document=name, name="Box")
        self.assertEqual(self.document.RedoCount, 1)
        self.assertEqual(self.box.ExpressionEngine, [])

        result = self.ok(
            "set_expression", document=name, allow_clear_redo=True, **arguments
        )
        self.assertEqual((result["undo_count"], result["redo_count"]), (1, 0))

    def test_failure_after_first_change_rolls_back(self):
        def mutate():
            self.document.addObject("App::VarSet", "Leak")
            self.box.Length = 99
            raise RuntimeError("forced")

        with self.assertRaises(guards.GuardError) as caught:
            guards.transacted_mutation(self.document, "test", mutate)
        self.assertEqual(caught.exception.code, "MUTATION_FAILED")
        self.assertTrue(caught.exception.details["rolled_back"])
        self.assertEqual([obj.Name for obj in self.document.Objects], ["Box"])
        self.assertEqual(self.box.Length.Value, 10)
        self.assertEqual(self.document.getBookedTransactionID(), 0)
        self.assertEqual(self.document.UndoCount, 0)
        self.ok("set_expression", object="Box", property="Length", expression="12 mm")
        self.assertEqual(self.box.Length.Value, 12)

    def test_failed_recompute_rolls_back(self):
        error = self.refused("RECOMPUTE_FAILED", "set_expression", object="Box",
                             property="Length", expression="0 mm")
        self.assertEqual(error["details"]["errors"][0]["object"], "Box")
        self.assertTrue(error["details"]["rolled_back"])
        self.assertEqual(self.box.ExpressionEngine, [])
        self.assertEqual(self.box.Length.Value, 10)
        self.assertNotIn("Invalid", self.box.State)
        self.assertEqual(self.document.getBookedTransactionID(), 0)
        self.assertEqual(self.document.UndoCount, 0)

        # An object that was broken before does not block other changes.
        broken = self.document.addObject("Part::Box", "Broken")
        broken.Length = 0
        self.document.recompute()
        result = self.ok("set_expression", object="Box", property="Length", expression="12 mm")
        self.assertEqual([entry["object"] for entry in result["warnings"]], ["Broken"])


class TestMcpWorkspace(_ToolTestCase):
    def test_workspace_must_be_configured_and_exist(self):
        document, _ = self.box_document()
        (self.base / "plain").write_text("not a directory")
        cases = (
            ("", "WORKSPACE_NOT_CONFIGURED"),
            (str(self.base / "absent"), "WORKSPACE_MISSING"),
            (str(self.base / "plain"), "WORKSPACE_MISSING"),
        )
        before = self.files()
        for workspace, code in cases:
            self.settings = config.Settings(allowed_workspace=workspace)
            self.refused(code, "save_document", path=str(self.outside / "x"))
            self.refused(code, "open_document", path=str(self.outside / "x.FCStd"))
        self.assertEqual(self.files(), before)
        self.assertEqual(document.FileName, "")

    def test_paths_outside_the_workspace_are_refused(self):
        document, _ = self.box_document()
        sibling = self.base / "ws2"
        sibling.mkdir()
        (self.workspace / "sub").mkdir()
        (self.workspace / "sub" / "link").symlink_to(self.outside)
        _write_archive(sibling / "x.FCStd", [("Document.xml", "<Document/>")])
        _write_archive(self.outside / "x.FCStd", [("Document.xml", "<Document/>")])
        before = self.files()
        names = set(FreeCAD.listDocuments())
        for path in (
            str(sibling / "x.FCStd"),
            "../ws2/x.FCStd",
            "sub/../../outside/x.FCStd",
            "sub/link/x.FCStd",
            str(self.outside / "x.FCStd"),
        ):
            with self.subTest(path=path):
                self.refused("PATH_OUTSIDE_WORKSPACE", "save_document", path=path, overwrite=True)
                self.refused("PATH_OUTSIDE_WORKSPACE", "open_document", path=path)
        self.assertEqual(self.files(), before)
        self.assertEqual(set(FreeCAD.listDocuments()), names)
        self.assertEqual(document.FileName, "")

    def test_file_name_is_the_one_freecad_would_use(self):
        document, _ = self.box_document()
        for name in ("a", "b.", "c.fcstd", "d.step", "e.fcbak", "f.fcbak.FCStd"):
            with self.subTest(name=name):
                expected = guards.document_file_name(str(self.outside / name))
                document.saveAs(str(self.outside / name))
                self.assertEqual(document.FileName, expected)

    def test_derived_file_name_is_checked(self):
        document, _ = self.box_document()
        (self.workspace / "taken.FCStd").write_bytes(b"old")
        (self.workspace / "notes.txt").write_bytes(b"notes")
        (self.outside / "victim.FCStd").write_bytes(b"victim")
        (self.workspace / "escape.FCStd").symlink_to(self.outside / "victim.FCStd")
        (self.workspace / "alias.FCStd").symlink_to(self.workspace / "notes.txt")
        before = self.files()
        self.refused("FILE_EXISTS", "save_document", path="taken")
        self.refused("PATH_OUTSIDE_WORKSPACE", "save_document", path="escape", overwrite=True)
        self.refused("INVALID_PATH", "save_document", path="alias", overwrite=True)
        self.refused("DIRECTORY_MISSING", "save_document", path="absent/part")
        self.assertEqual(self.files(), before)
        self.assertEqual(document.FileName, "")

        self.ok("save_document", path="taken", overwrite=True)
        self.assertTrue(zipfile.is_zipfile(self.workspace / "taken.FCStd"))

    def test_own_file_outside_the_workspace_is_not_saved(self):
        document, box = self.box_document()
        document.saveAs(str(self.outside / "mine.FCStd"))
        box.Length = 42
        before = self.files()
        self.refused("PATH_OUTSIDE_WORKSPACE", "save_document")
        self.assertEqual(self.files(), before)
        self.assertEqual(document.FileName, str(self.outside / "mine.FCStd"))

    def test_failed_publish_changes_nothing(self):
        document, _ = self.box_document()
        self.ok("save_document", path="original")
        (self.workspace / "destination.FCStd").write_bytes(b"old")
        identity = (document.FileName, document.Label, document.LastModifiedDate)
        before = self.files()
        with mock.patch.object(guards.os, "replace", side_effect=OSError("forced")):
            self.refused("WRITE_FAILED", "save_document", path="destination", overwrite=True)
            self.refused("WRITE_FAILED", "save_document", path="fresh")
            self.refused("WRITE_FAILED", "save_document")
        self.assertEqual(self.files(), before)
        self.assertEqual((document.FileName, document.Label, document.LastModifiedDate), identity)

        def partial_write(path):
            Path(path).write_bytes(b"half")
            Path(path + ".extra").write_bytes(b"half")
            raise OSError("forced")

        with self.assertRaises(guards.GuardError) as caught:
            guards.publish_file(
                self.workspace / "destination.FCStd", partial_write, overwrite=True
            )
        self.assertEqual(caught.exception.code, "WRITE_FAILED")
        self.assertEqual(self.files(), before)


class TestMcpOpenChecks(_ToolTestCase):
    def saved_document(self, name, path):
        document = FreeCAD.newDocument(name)
        document.addObject("Part::Box", "Box")
        document.recompute()
        document.saveAs(str(path))
        return document

    def link(self, owner, target):
        link = owner.addObject("App::Link", "Link")
        link.LinkedObject = target.getObject("Box")
        owner.recompute()
        owner.save()

    def assert_open_refused(self, code, path):
        before = self.files()
        error = self.refused(code, "open_document", path=str(path))
        self.assertEqual(set(FreeCAD.listDocuments()), self.initial_documents)
        self.assertEqual(self.files(), before)
        return error

    def test_links_leaving_the_workspace_are_refused(self):
        outer = self.saved_document("McpC", self.outside / "c.FCStd")
        middle = self.saved_document("McpB", self.workspace / "b.FCStd")
        first = self.saved_document("McpA", self.workspace / "a.FCStd")
        self.link(middle, outer)
        self.link(first, middle)
        self.close_documents()
        for name in ("b.FCStd", "a.FCStd"):  # one hop, then two hops
            with self.subTest(name=name):
                self.assert_open_refused("EXTERNAL_LINK_OUTSIDE_WORKSPACE", self.workspace / name)

        relative = '<Document><XLink file="../outside/c.FCStd" name="Box"/></Document>'
        _write_archive(self.workspace / "relative.FCStd", [("Document.xml", relative)])
        self.assert_open_refused(
            "EXTERNAL_LINK_OUTSIDE_WORKSPACE", self.workspace / "relative.FCStd"
        )

    def test_link_cycles_and_limits(self):
        first = self.saved_document("McpA", self.workspace / "a.FCStd")
        second = self.saved_document("McpB", self.workspace / "b.FCStd")
        self.link(first, second)
        self.link(second, first)
        first.save()
        self.close_documents()
        a, b = self.workspace / "a.FCStd", self.workspace / "b.FCStd"
        self.assertEqual(guards.check_document_archive(a), (a, b))
        for limit in ({"max_depth": 0}, {"max_archives": 1}, {"max_xml_bytes": 100}):
            with self.subTest(limit=limit):
                with self.assertRaises(guards.GuardError) as caught:
                    guards.check_document_archive(a, **limit)
                self.assertEqual(caught.exception.code, "ARCHIVE_LIMIT_EXCEEDED")

    def test_python_proxies_are_refused(self):
        scripted = self.saved_document("McpProxy", self.workspace / "proxy.FCStd")
        scripted.addObject("App::FeaturePython", "Scripted").Proxy = _Proxy()
        scripted.save()
        owner = self.saved_document("McpOwner", self.workspace / "owner.FCStd")
        self.link(owner, scripted)
        value = self.saved_document("McpValue", self.workspace / "value.FCStd")
        variables = value.addObject("App::VarSet", "VarSet")
        variables.addProperty("App::PropertyPythonObject", "Extra", "Base")
        variables.Extra = {"key": 1}
        value.save()
        self.close_documents()
        gui = '<Document><ViewProvider name="Box"><Python value=""/></ViewProvider></Document>'
        _write_archive(
            self.workspace / "view.FCStd",
            [("Document.xml", "<Document/>"), ("GuiDocument.xml", gui)],
        )
        for name in ("proxy.FCStd", "owner.FCStd", "value.FCStd", "view.FCStd"):
            with self.subTest(name=name):
                error = self.assert_open_refused("UNTRUSTED_PYTHON_PROXY", self.workspace / name)
                self.assertIn("open it yourself in FreeCAD", error["message"])

    def test_native_sketch_tempovis_null_reopens(self):
        document = FreeCAD.newDocument("McpSketch")
        sketch = document.addObject("Sketcher::SketchObject", "Sketch")
        sketch.addGeometry(Part.LineSegment(FreeCAD.Vector(), FreeCAD.Vector(10, 0, 0)))
        document.recompute()
        document.saveAs(str(self.outside / "native.FCStd"))
        self.close_documents()
        with zipfile.ZipFile(self.outside / "native.FCStd") as native:
            entries = [
                (name, native.read(name))
                for name in native.namelist()
                if name != "GuiDocument.xml"
            ]
        gui = f'<Document SchemaVersion="1">{_view_providers(_tempovis())}</Document>'
        _write_archive(self.workspace / "sketch.FCStd", [*entries, ("GuiDocument.xml", gui)])

        opened = self.ok("open_document", path="sketch.FCStd")
        self.assertEqual(opened["invalid_objects"], {})
        restored = FreeCAD.getDocument(opened["name"]).getObject("Sketch")
        self.assertEqual(restored.TypeId, "Sketcher::SketchObject")
        self.assertEqual(restored.GeometryCount, 1)

    def test_tempovis_non_inert_and_wrong_context_are_refused(self):
        def archive(prop=None, declared=None, after="", document_extra="", data=""):
            document = (
                f"<Document><Objects>{_declaration() if declared is None else declared}"
                f"</Objects><ObjectData>{data}</ObjectData>{document_extra}</Document>"
            )
            gui = f"<Document>{_view_providers(prop or _tempovis(), after)}</Document>"
            return [("Document.xml", document), ("GuiDocument.xml", gui)]

        # The controls: the unchanged pair is accepted, so that each case below is
        # refused for what it changes.
        native_view = ' ViewType="SketcherGui::ViewProviderSketch"'
        for name, entries in (
            ("control.FCStd", archive()),
            ("view-type.FCStd", archive(declared=_declaration(extra=native_view))),
        ):
            _write_archive(self.workspace / name, entries)
            guards.check_document_archive(self.workspace / name)

        def python(attributes, content=""):
            return _tempovis(f"<Python {attributes}>{content}</Python>")

        null = 'value="bnVsbA==" encoded="yes" json="yes"'
        box = _declaration("Part::Box")
        other_view = ' ViewType="PartGui::ViewProviderPart"'
        cases = {
            "in-document": archive(document_extra=_view_providers(_tempovis())),
            "wrong-owner": archive(declared=box),
            "wrong-view-type": archive(declared=_declaration(extra=other_view)),
            "declared-twice": archive(declared=_declaration() * 2),
            "sketch-then-box": archive(declared=_declaration() + box),
            "box-then-sketch": archive(declared=box + _declaration()),
            "only-object-data": archive(declared="", data=_declaration()),
            "other-property": archive(_tempovis(name="Proxy")),
            "dynamic-property": archive(_tempovis(extra=' group="Base"')),
            "module-class": archive(python(f'{null} module="Show.mTempoVis" class="TempoVis"')),
            "file": archive(python(f'{null} file="extra.dat"')),
            "object": archive(python(f'{null} object="yes"')),
            "vobject": archive(python(f'{null} vobject="yes"')),
            "not-null": archive(python('value="e30=" encoded="yes" json="yes"')),
            "empty-value": archive(python('value="" encoded="yes" json="yes"')),
            "nested-element": archive(python(null, "<Extra/>")),
            "nested-python": archive(python(null, _NULL_PYTHON)),
            "text-in-python": archive(python(null, "text")),
            "text-in-property": archive(_tempovis(_NULL_PYTHON + "text")),
            "no-python": archive(_tempovis("")),
            "two-pythons": archive(_tempovis(_NULL_PYTHON * 2)),
            "stray-python": archive(after=_NULL_PYTHON),
        }
        for name, entries in cases.items():
            _write_archive(self.workspace / f"{name}.FCStd", entries)
        # The sketch of one archive does not speak for the view providers of another.
        link = '<XLink file="wrong-owner.FCStd" name="Sketch"/>'
        _write_archive(self.workspace / "linking.FCStd", archive(data=link))
        for name in (*cases, "linking"):
            with self.subTest(name=name):
                self.assert_open_refused("UNTRUSTED_PYTHON_PROXY", self.workspace / f"{name}.FCStd")

    def test_unusual_archives_are_refused(self):
        document = ("Document.xml", "<Document/>")
        cases = {
            "order.FCStd": [("other.xml", "<Document/>"), document],
            "doctype.FCStd": [("Document.xml", "<!DOCTYPE Document><Document/>")],
            "broken.FCStd": [("Document.xml", "<Document>")],
        }
        for name, entries in cases.items():
            _write_archive(self.workspace / name, entries)
        (self.workspace / "text.FCStd").write_bytes(b"not a zip archive, but long enough")
        # Data before the first local header: FreeCAD would not read what a zip
        # library finds through the central directory.
        _write_archive(self.workspace / "prefixed.FCStd", [document])
        content = (self.workspace / "prefixed.FCStd").read_bytes()
        (self.workspace / "prefixed.FCStd").write_bytes(b"prefix" + content)
        for name in (*cases, "text.FCStd", "prefixed.FCStd"):
            with self.subTest(name=name):
                self.assert_open_refused("INVALID_ARCHIVE", self.workspace / name)
