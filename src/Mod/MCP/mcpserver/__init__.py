# SPDX-License-Identifier: LGPL-2.1-or-later

"""FreeCAD MCP server package.

The package is named ``mcpserver`` so that it cannot shadow an external ``mcp``
package. Importing it has no side effects.
"""

PACKAGE_VERSION = "0.1.0"
DEFAULT_PORT = 47110
SERVER_NAME = "FreeCAD"

_provider_modules: list[str] = []


def register_provider_module(module_name: str) -> None:
    """Record a module that provides MCP tools. The module is not imported here.

    Registering the same name again has no effect.
    """
    if not module_name:
        raise ValueError("provider module name must not be empty")
    if module_name not in _provider_modules:
        _provider_modules.append(module_name)


def get_provider_modules() -> tuple[str, ...]:
    """Return the registered provider module names in registration order."""
    return tuple(_provider_modules)
