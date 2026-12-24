# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools for materials and for the mass of parts and assemblies.

Every shape object has a material, "Default" at first. That one has a density of
1 kg/m3, so the mass tool of FreeCAD gives a steel part less than a thousandth of its
mass. ``mass_properties`` counts it as no material and names the parts that have it.
"""

import difflib
import functools
import math
import re

import FreeCAD
import Materials

from mcpserver import guards, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_inspect import _bound_box
from mcpserver.tools_part import (
    _ALLOW_CLEAR_REDO,
    _DOCUMENT,
    _flag,
    _mutate,
    _names,
    _recompute,
    _schema,
    _string,
)

# result name: (property, unit)
_VALUES = {
    "density_kg_m3": ("Density", "kg/m^3"),
    "youngs_modulus_mpa": ("YoungsModulus", "MPa"),
    "poisson_ratio": ("PoissonRatio", None),
    "yield_strength_mpa": ("YieldStrength", "MPa"),
    "tensile_strength_mpa": ("UltimateTensileStrength", "MPa"),
    "elongation_percent": ("UltimateStrain", None),
    "thermal_expansion_per_k": ("ThermalExpansionCoefficient", "1/K"),
    "thermal_conductivity_w_m_k": ("ThermalConductivity", "W/m/K"),
}
_SHORT = ("density_kg_m3", "youngs_modulus_mpa", "yield_strength_mpa", "tensile_strength_mpa")
_MODELS = ("Density", "LinearElastic")  # as in the library, with the strength
_DEFAULT = "7f9fd73b-50c9-41d8-b7b2-575a030c1eeb"  # what no one has chosen
_MAX_PARTS = 5000
_MAX_ROWS = 100
_UNITS = {"mass": "kg", "volume": "mm3", "length": "mm", "inertia": "kg*mm2"}


# ---------------------------------------------------------------------------
# The library


def _value(material, name: str) -> float | None:
    """Return a value of ``_VALUES``, or None if the material does not have it."""
    prop, unit = _VALUES[name]
    if not material.hasPhysicalProperty(prop):
        return None
    value = material.getPhysicalValue(prop)
    if value is None:
        return None
    # What is not known is nan, mostly without a unit. The library has single precision.
    if not math.isfinite(float(value)) or float(value) == 0:
        return None
    if isinstance(value, FreeCAD.Units.Quantity):
        value = value.getValueAs(unit) if unit else value.Value
    return float(f"{float(value):.6g}")


def _values(material, names=tuple(_VALUES)) -> dict:
    values = {name: _value(material, name) for name in names}
    return {name: value for name, value in values.items() if value is not None}


def _text(material, prop: str) -> str:
    value = material.getPhysicalValue(prop) if material.hasPhysicalProperty(prop) else None
    return str(value) if value else ""


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower().replace("aluminum", "aluminium"))


def _library() -> list:
    """Return the materials with a density; the others are only colors and patterns."""
    manager = Materials.MaterialManager()
    found = [
        item
        for item in manager.Materials.values()
        if item.UUID != _DEFAULT and _value(item, "density_kg_m3")
    ]
    return sorted(found, key=lambda item: item.Name.lower())


def _category(material) -> str:
    return material.Directory.removeprefix("Standard/")


def _find(name: str):
    """Return the one material with this name or UUID."""
    materials = _library()
    found = [
        item for item in materials if item.UUID == name or item.Name.lower() == name.lower()
    ]
    if len(found) == 1:
        return found[0]
    if found:
        choices = ", ".join(f"{item.UUID} ({_category(item)})" for item in found)
        raise GuardError("AMBIGUOUS_MATERIAL", f"{name!r} is in the library as: {choices}")
    names = [item.Name for item in materials]
    close = [item for item in names if _plain(name) in _plain(item)][:5]
    close = close or difflib.get_close_matches(name, names, 5, 0.3)
    raise GuardError(
        "MATERIAL_NOT_FOUND",
        f"there is no material {name!r}; similar: {', '.join(close) or 'none'}. "
        "material_search lists them",
    )


def _material_search(arguments: dict) -> dict:
    words = [_plain(word) for word in arguments.get("query", "").split()]
    limits = [
        (name.removeprefix("min_"), arguments[name], 1)
        for name in ("min_yield_strength_mpa", "min_tensile_strength_mpa")
        if name in arguments
    ]
    if "max_density_kg_m3" in arguments:
        limits.append(("density_kg_m3", arguments["max_density_kg_m3"], -1))
    found = []
    for material in _library():
        texts = (material.Name, material.Directory, material.Description)
        numbers = (_text(material, name) for name in ("MaterialNumber", "KindOfMaterial"))
        text = _plain(" ".join((*texts, *numbers)))
        if not all(word in text for word in words):
            continue
        if any(
            (value := _value(material, name)) is None or value * sign < limit * sign
            for name, limit, sign in limits
        ):
            continue
        found.append(material)
    # The name is a better match than a word in the description.
    found.sort(key=lambda item: not all(word in _plain(item.Name) for word in words))
    limit = arguments.get("limit", 20)
    return {
        "materials": [
            {
                "name": item.Name,
                "category": _category(item),
                **_values(item, _VALUES if len(found) == 1 else _SHORT),
            }
            for item in found[:limit]
        ],
        "total": len(found),
        "categories": sorted({_category(item) for item in found}),
    }


# ---------------------------------------------------------------------------
# Assign


def _custom(values: dict):
    material = Materials.Material()
    material.Name = values["name"]
    for model in _MODELS:
        material.addPhysicalModel(getattr(Materials.UUIDs(), model))
    for name, value in values.items():
        if name != "name":
            prop, unit = _VALUES[name]
            material.setPhysicalValue(prop, f"{value} {unit}" if unit else str(value))
    return material


def _leaves(root, subname: str = "", hidden: list | None = None):
    """Yield ``(object, subname)`` for every single part in ``root``.

    What is hidden inside a container is left out and named in ``hidden``: it can be an
    operand of a boolean operation.
    """
    obj = root.getSubObject(subname, retType=1) if subname else root
    original = obj.getLinkedObject(True)
    single = original.isDerivedFrom("Part::Feature") or original.isDerivedFrom("Mesh::Feature")
    if single and not getattr(obj, "ElementCount", 0):
        yield original, subname
        return
    for name in root.getSubObject(subname, retType=1).getSubObjects():
        child = root.getSubObject(subname + name, retType=1)
        if child is None or child.isDerivedFrom("App::Origin"):
            continue
        if not child.Visibility and not getattr(obj, "ElementCount", 0):
            if hidden is not None and getattr(child, "Shape", None):
                hidden.append(child.Name)
            continue
        yield from _leaves(root, subname + name, hidden)


def _views(part) -> list:
    """Return the view of ``part`` and those of the features in it, if there are any."""
    views = [item.ViewObject for item in (part, *getattr(part, "Group", ()))]
    return [view for view in views if hasattr(view, "ShapeAppearance")]


def _material_assign(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    if ("material" in arguments) == ("custom" in arguments):
        raise GuardError("INVALID_ARGUMENT", "pass either material or custom")
    if "material" in arguments:
        material = _find(arguments["material"])
    else:
        material = _custom(arguments["custom"])

    targets = {}
    for name in arguments["objects"]:
        obj = get_object(document, name)
        parts = [part for part, _subname in _leaves(obj) if hasattr(part, "ShapeMaterial")]
        parts = [part for part in parts if part.Shape.Solids]  # no sketches or datum planes
        if not parts:
            raise GuardError("NO_SOLID", f"{obj.Name} holds no visible solid")
        for part in parts:
            if part.Document != document:
                raise GuardError("OTHER_DOCUMENT", f"{part.Name} belongs to {part.Document.Name}")
            targets[part.Name] = part

    recolor = arguments.get("change_color", False) and bool(material.AppearanceModels)

    def change():
        invalid_before = guards.invalid_objects(document)
        for part in targets.values():
            views = _views(part)
            before = [view.ShapeAppearance for view in views]
            if recolor:
                # FreeCAD lets a color that someone chose win over that of the material.
                for view in views:
                    view.ShapeAppearance = FreeCAD.Material()
            part.ShapeMaterial = material
            for view, appearance in zip(views, before):
                view.ShapeAppearance = views[0].ShapeAppearance if recolor else appearance
        count = _recompute(document, invalid_before)
        for part in targets.values():
            if part.ShapeMaterial.Name != material.Name:
                raise GuardError("VALUE_NOT_KEPT", f"{part.Name} does not keep the material")
        return count

    count, summary = _mutate(arguments, document, "material_assign", change)
    return {
        "document": document.Name,
        "material": {"name": material.Name, **_values(material)},
        "objects": sorted(targets),
        **summary,
        "recompute_count": count,
    }


# ---------------------------------------------------------------------------
# Mass


def _density(part) -> tuple[str | None, float | None]:
    """Return the name and density of the material of ``part``."""
    material = getattr(part, "ShapeMaterial", None)
    chosen = material is not None and material.UUID != _DEFAULT
    density = _value(material, "density_kg_m3") if chosen else None
    if density is None and getattr(part, "Base", None) and hasattr(part, "ArrayType"):
        return _density(part.Base)  # an array of Draft does not take over the material
    return (material.Name, density) if density else (None, None)


class _Sum:
    """Adds up bodies: mass in kg, first and second moments about the origin."""

    def __init__(self) -> None:
        self.mass = 0.0
        self.moment = FreeCAD.Vector()
        self.tensor = [[0.0] * 3 for _ in range(3)]

    def add(self, solid, density: float) -> None:
        factor = density * 1e-9  # kg/m3 to kg/mm3
        mass, center = solid.Volume * factor, solid.CenterOfMass
        matrix = solid.MatrixOfInertia.A
        self.mass += mass
        self.moment += center * mass
        for i in range(3):
            for k in range(3):
                own = matrix[4 * i + k] * factor
                self.tensor[i][k] += own + _shift(mass, center, i, k)

    def result(self) -> dict:
        center = self.moment / self.mass
        inertia = [
            [_round(self.tensor[i][k] - _shift(self.mass, center, i, k)) for k in range(3)]
            for i in range(3)
        ]
        return {
            "mass": _round(self.mass),
            "center_of_mass": [_round(value) for value in center],
            "inertia_at_center_of_mass": inertia,
        }


def _shift(mass: float, center, i: int, k: int) -> float:
    """Return the term of the parallel axis theorem."""
    square = center.dot(center) if i == k else 0.0
    return mass * (square - center[i] * center[k])


def _round(value: float) -> float:
    return float(f"{value:.9g}") if abs(value) > 1e-9 else 0.0


def _mass_properties(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    fallback = None
    if "material_for_others" in arguments:
        material = _find(arguments["material_for_others"])
        fallback = material.Name, _value(material, "density_kg_m3")
    hidden, rows, total = [], {}, _Sum()
    volume, count, without, box = 0.0, 0, set(), None
    for name in arguments["objects"]:
        root = get_object(document, name)
        for part, subname in _leaves(root, hidden=hidden):
            count += 1
            if count > _MAX_PARTS:
                raise GuardError("TOO_LARGE", f"more than {_MAX_PARTS} parts")
            shape = root.getSubObject(subname) if part.isDerivedFrom("Part::Feature") else None
            if shape is None or shape.isNull() or not shape.Solids:
                continue
            size = sum(solid.Volume for solid in shape.Solids)
            volume += size
            limits = FreeCAD.BoundBox(*[_bound_box(shape)[side] for side in _SIDES])
            box = limits if box is None else box.united(limits)
            material, density = _density(part)
            if density is None and fallback:
                material, density = fallback
            row = rows.setdefault(
                (part.Document.Name, part.Name),
                {"object": part.Name, "label": part.Label, "material": material, "quantity": 0},
            )
            row["quantity"] += 1
            if density is None:
                without.add(part.Name)
                continue
            row["mass_each"] = _round(size * density * 1e-9)
            for solid in shape.Solids:
                total.add(solid, density)
    if not rows:
        raise GuardError("NO_SOLID", "these objects hold no visible solid")

    materials = {}
    for row in rows.values():
        if "mass_each" in row:
            mass = materials.get(row["material"], 0.0) + row["mass_each"] * row["quantity"]
            materials[row["material"]] = mass
    parts = sorted(
        rows.values(), key=lambda row: -row.get("mass_each", math.inf) * row["quantity"]
    )
    result = {
        "document": document.Name,
        "complete": not without,
        "volume": _round(volume),
        "size": [_round(value) for value in (box.XLength, box.YLength, box.ZLength)],
        "by_material": {name: _round(mass) for name, mass in materials.items()},
        "part_count": sum(row["quantity"] for row in parts),
        "parts": parts[:_MAX_ROWS],
        "units": _UNITS,
    }
    if total.mass:
        result.update(total.result())
    if without:
        result["without_density"] = sorted(without)
        result["hint"] = (
            "the mass leaves out the parts without a density: use material_assign, or "
            "material_for_others for an estimate"
        )
    if hidden:
        result["hidden_and_left_out"] = sorted(set(hidden))[:_MAX_ROWS]
    return result


_SIDES = ("XMin", "YMin", "ZMin", "XMax", "YMax", "ZMax")


# ---------------------------------------------------------------------------
# Registration


def _positive(description: str) -> dict:
    return {"type": "number", "exclusiveMinimum": 0, "description": description}


_CUSTOM = _schema(
    {
        "name": _string("Name of the material."),
        "density_kg_m3": _positive("Such as 7850 for steel."),
        "youngs_modulus_mpa": _positive("Such as 210000 for steel."),
        "poisson_ratio": {"type": "number", "minimum": 0, "exclusiveMaximum": 0.5},
        "yield_strength_mpa": _positive("Yield strength."),
        "tensile_strength_mpa": _positive("Ultimate tensile strength."),
    },
    ("name", "density_kg_m3"),
)

# (name, handler, changes the model, description, input schema)
_TOOLS = (
    (
        "material_search",
        _material_search,
        False,
        "Find materials of the FreeCAD library by name, number, kind or properties, with density "
        "and strength. One single match is returned with all its values.",
        _schema(
            {
                "query": _string("Words such as steel S235, 6061 or 1.0037."),
                "min_yield_strength_mpa": _positive("Only stronger ones."),
                "min_tensile_strength_mpa": _positive("Only stronger ones."),
                "max_density_kg_m3": _positive("Only lighter ones."),
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            }
        ),
    ),
    (
        "material_assign",
        _material_assign,
        True,
        "Give bodies, parts or everything in an assembly a material of the library, or a custom "
        "one. mass_properties and fem_create_analysis use it.",
        _schema(
            {
                "objects": _names("Internal names of the objects."),
                "material": _string("Exact name from material_search."),
                "custom": _CUSTOM,
                "change_color": _flag("Also take the color of the material."),
                "document": _DOCUMENT,
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            },
            ("objects",),
        ),
    ),
    (
        "mass_properties",
        _mass_properties,
        False,
        "Mass, center of mass and inertia of parts, assemblies and copies with their materials, "
        "and how much of it is which part and material. Hidden parts inside a container are left "
        "out. Parts without a density are named.",
        _schema(
            {
                "objects": _names("Internal names of the objects."),
                "material_for_others": _string("Material to assume for parts without one."),
                "document": _DOCUMENT,
            },
            ("objects",),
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
                annotations={"readOnlyHint": not mutates},
            )
        )
