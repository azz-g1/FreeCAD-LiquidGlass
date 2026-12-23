# SPDX-License-Identifier: LGPL-2.1-or-later

"""Application-level initialization of the MCP module.

Registers the tool provider modules and unit tests. No network listener is
started here.

FreeCAD runs this file with ``exec()`` inside a method, so the names defined at
the top level are not visible from inside a function: pass them as arguments.
"""

import mcpserver

# Tool provider modules and unit test modules of this Mod. Add new names here.
_PROVIDER_MODULES: list[str] = [
    "mcpserver.tools_document",
    "mcpserver.tools_inspect",
    "mcpserver.tools_sketcher",
    "mcpserver.tools_partdesign_core",
    "mcpserver.tools_partdesign_modify",
    "mcpserver.tools_part",
    "mcpserver.tools_io",
    "mcpserver.tools_fem",
    "mcpserver.tools_assembly",
    "mcpserver.tools_spreadsheet",
    "mcpserver.tools_techdraw",
    "mcpserver.tools_draft",
    "mcpserver.tools_mesh",
    "mcpserver.tools_material",
    "mcpserver.tools_measure",
    "mcpserver.tools_cam",
    "mcpserver.tools_surface",
    "mcpserver.tools_bim",
    "mcpserver.tools_points",
    "mcpserver.tools_reverse",
    "mcpserver.tools_inspection",
    "mcpserver.tools_robot",
    "mcpserver.tools_openscad",
    "mcpserver.prompts",
    "mcpserver.tools_view",
    "mcpserver.tools_view_overlay",
]
_TEST_MODULES: list[str] = [
    "TestMcpAgents",
    "TestMcpCore",
    "TestMcpDispatch",
    "TestMcpDocument",
    "TestMcpGeoSight",
    "TestMcpProtocol2026",
    "TestMcpTransport",
    "TestMcpSketcher",
    "TestMcpPartDesignCore",
    "TestMcpPartDesignModify",
    "TestMcpPartAndIO",
    "TestMcpFem",
    "TestMcpAssembly",
    "TestMcpSpreadsheet",
    "TestMcpTechDraw",
    "TestMcpDraft",
    "TestMcpMesh",
    "TestMcpMaterial",
    "TestMcpMeasure",
    "TestMcpCam",
    "TestMcpSurface",
    "TestMcpBim",
    "TestMcpPoints",
    "TestMcpReverse",
    "TestMcpInspection",
    "TestMcpRobot",
    "TestMcpOpenscad",
]


def _register_unit_tests(module_names: list[str]) -> None:
    import FreeCAD

    for module_name in module_names:
        if module_name not in FreeCAD.__unit_test__:
            FreeCAD.__unit_test__.append(module_name)


for _module_name in _PROVIDER_MODULES:
    mcpserver.register_provider_module(_module_name)

_register_unit_tests(_TEST_MODULES)
