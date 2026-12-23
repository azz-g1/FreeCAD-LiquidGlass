# SPDX-License-Identifier: LGPL-2.1-or-later

SET(MCP_SRCS
    Init.py
    InitGui.py
    TestMcpAgents.py
    TestMcpAgentsGui.py
    TestMcpAssembly.py
    TestMcpBim.py
    TestMcpCam.py
    TestMcpCore.py
    TestMcpDispatch.py
    TestMcpDocument.py
    TestMcpDraft.py
    TestMcpFem.py
    TestMcpGeoSight.py
    TestMcpIntegrationGui.py
    TestMcpLiveGui.py
    TestMcpInspection.py
    TestMcpMaterial.py
    TestMcpMeasure.py
    TestMcpMesh.py
    TestMcpPartAndIO.py
    TestMcpPartDesignCore.py
    TestMcpPartDesignModify.py
    TestMcpPoints.py
    TestMcpReverse.py
    TestMcpRobot.py
    TestMcpOpenscad.py
    TestMcpPreferencesGui.py
    TestMcpProtocol2026.py
    TestMcpSketcher.py
    TestMcpSpreadsheet.py
    TestMcpSurface.py
    TestMcpTechDraw.py
    TestMcpTransport.py
    TestMcpViewAndPromptsGui.py
    TestMcpViewOverlayGui.py
)

# Everything importable except the unit tests lives in the mcpserver package:
# Mod/MCP is on sys.path, so a loose module here would be a top-level import name
# for all of FreeCAD.
SET(MCP_PKG_SRCS
    mcpserver/__init__.py
    mcpserver/agents.py
    mcpserver/arabic.py
    mcpserver/cam_simulation.py
    mcpserver/client_snippets.py
    mcpserver/config.py
    mcpserver/dispatcher.py
    mcpserver/dlg_settings_mcp.py
    mcpserver/guards.py
    mcpserver/lifecycle.py
    mcpserver/live.py
    mcpserver/prompts.py
    mcpserver/protocol.py
    mcpserver/status_indicator.py
    mcpserver/stdio_bridge.py
    mcpserver/robot_motion.py
    mcpserver/shape_fitting.py
    mcpserver/tools_assembly.py
    mcpserver/tools_bim.py
    mcpserver/tools_cam.py
    mcpserver/tools_document.py
    mcpserver/tools_draft.py
    mcpserver/tools_fem.py
    mcpserver/tools_inspect.py
    mcpserver/tools_io.py
    mcpserver/tools_inspection.py
    mcpserver/tools_material.py
    mcpserver/tools_measure.py
    mcpserver/tools_mesh.py
    mcpserver/tools_part.py
    mcpserver/tools_partdesign_core.py
    mcpserver/tools_partdesign_modify.py
    mcpserver/tools_points.py
    mcpserver/tools_reverse.py
    mcpserver/tools_openscad.py
    mcpserver/tools_robot.py
    mcpserver/tools_sketcher.py
    mcpserver/tools_spreadsheet.py
    mcpserver/tools_surface.py
    mcpserver/tools_techdraw.py
    mcpserver/tools_view.py
    mcpserver/tools_view_overlay.py
    mcpserver/transport_http.py
)

SOURCE_GROUP("" FILES ${MCP_SRCS})
SOURCE_GROUP("mcpserver" FILES ${MCP_PKG_SRCS})

ADD_CUSTOM_TARGET(MCP ALL
    SOURCES ${MCP_SRCS} ${MCP_PKG_SRCS}
)

# fc_copy_sources keeps the relative path, so mcpserver/ stays a subdirectory.
fc_copy_sources(MCP "${CMAKE_BINARY_DIR}/Mod/MCP" ${MCP_SRCS})
fc_copy_sources(MCP "${CMAKE_BINARY_DIR}/Mod/MCP" ${MCP_PKG_SRCS})

INSTALL(
    FILES
        ${MCP_SRCS}
    DESTINATION Mod/MCP
)
INSTALL(
    FILES
        ${MCP_PKG_SRCS}
    DESTINATION Mod/MCP/mcpserver
)
