"""Grouping of mods by store category (tractors, trailers, implements, ...).

The raw categories come from the <storeData><category> element of a mod's
store-item XMLs (see mod_parser). Giants' keys are fine-grained (tractorsS /
tractorsM / tractorsL, ...) and mod authors invent their own, so they are
folded into a small, fixed set of groups for display. Anything unknown ends
up in the fallback group instead of vanishing.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from fsmodmanager.core.model.mod import Mod


@dataclass(frozen=True)
class ModGroup:
    key: str
    label: str


TRACTORS = ModGroup("tractors", "Traktoren")
VEHICLES = ModGroup("vehicles", "Fahrzeuge & LKW")
HARVESTERS = ModGroup("harvesters", "Erntemaschinen")
TRAILERS = ModGroup("trailers", "Anhänger")
IMPLEMENTS = ModGroup("implements", "Anbaugeräte")
BUILDINGS = ModGroup("buildings", "Gebäude & Platzierbares")
OBJECTS = ModGroup("objects", "Paletten & Objekte")
MAPS = ModGroup("maps", "Karten")
OTHER = ModGroup("other", "Skripte & Sonstiges")

# Display order of the groups.
GROUPS: tuple[ModGroup, ...] = (
    TRACTORS, VEHICLES, HARVESTERS, TRAILERS, IMPLEMENTS,
    BUILDINGS, OBJECTS, MAPS, OTHER,
)

# Giants' own category keys (case-insensitive) -> group.
_EXACT: dict[str, ModGroup] = {
    # vehicles
    "trucks": VEHICLES, "cars": VEHICLES, "forklifts": VEHICLES,
    "skidsteervehicles": VEHICLES, "teleloadervehicles": VEHICLES,
    "wheelloaders": VEHICLES, "forestryexcavators": VEHICLES,
    "forestryharvesters": VEHICLES, "forestryforwarders": VEHICLES,
    # trailers
    "trailers": TRAILERS, "trailerschangingsystem": TRAILERS,
    "trailersflatbed": TRAILERS, "trailerssemi": TRAILERS,
    "lowloaders": TRAILERS, "woodtransport": TRAILERS,
    "animaltransport": TRAILERS, "augerwagons": TRAILERS,
    "cuttertrailers": TRAILERS,
    # implements
    "baleloaders": IMPLEMENTS,
    "loaderwagons": IMPLEMENTS, "cultivators": IMPLEMENTS,
    "mowers": IMPLEMENTS, "mulchers": IMPLEMENTS, "powerharrows": IMPLEMENTS,
    "rollers": IMPLEMENTS, "seeders": IMPLEMENTS, "slurrytanks": IMPLEMENTS,
    "slurrytools": IMPLEMENTS, "sprayers": IMPLEMENTS,
    "subsoilers": IMPLEMENTS, "tedders": IMPLEMENTS, "weeders": IMPLEMENTS,
    "weights": IMPLEMENTS, "windrowers": IMPLEMENTS,
    "frontloadertools": IMPLEMENTS, "skidsteertools": IMPLEMENTS,
    "teleloadertools": IMPLEMENTS, "forestryexcavatortools": IMPLEMENTS,
    "forestryplanters": IMPLEMENTS, "forestrystumpcutters": IMPLEMENTS,
    "woodchippers": IMPLEMENTS, "forestrymisc": IMPLEMENTS,
    "winterequipment": IMPLEMENTS, "plows": IMPLEMENTS, "balers": IMPLEMENTS,
    # harvesters
    "harvesters": HARVESTERS, "forageharvesters": HARVESTERS,
    "beetharvesters": HARVESTERS, "cutters": HARVESTERS,
    "cornheaders": HARVESTERS, "forageharvestercutters": HARVESTERS,
    # buildings / placeables
    "animalpens": BUILDINGS, "farmhouses": BUILDINGS, "fences": BUILDINGS,
    "gardensheds": BUILDINGS, "sheds": BUILDINGS, "silos": BUILDINGS,
    "storages": BUILDINGS, "productionpoints": BUILDINGS,
    "sellingpoints": BUILDINGS, "placeablemisc": BUILDINGS,
    "decoration": BUILDINGS, "generators": BUILDINGS,
    # objects
    "bigbags": OBJECTS, "pallets": OBJECTS, "palletseeds": OBJECTS,
    "palletfertilizerherbicide": OBJECTS, "palletanimals": OBJECTS,
    "barrels": OBJECTS, "ibc": OBJECTS, "dieseltanks": OBJECTS,
    "belts": OBJECTS,
}

# Fallback rules for keys not listed above (mod-author inventions such as
# "lsfmUniversalTankPackBarrels" or "fendtGTPackTractor").
_KEYWORDS: tuple[tuple[str, ModGroup], ...] = (
    ("tractor", TRACTORS),
    ("harvester", HARVESTERS),
    ("trailer", TRAILERS),
    ("placeable", BUILDINGS),
    ("shed", BUILDINGS),
    ("barrel", OBJECTS),
    ("ibc", OBJECTS),
    ("pallet", OBJECTS),
    ("tool", IMPLEMENTS),
    ("loader", IMPLEMENTS),
)


def group_for_category(category: str) -> ModGroup | None:
    """Group of one raw category key, or None if it isn't recognised.

    "misc" is deliberately unrecognised: it says nothing about the mod, so
    a more specific category of the same mod should win (see group_for_mod).
    """
    key = category.strip().casefold()
    if not key or key == "misc":
        return None
    if key in _EXACT:
        return _EXACT[key]
    for needle, group in _KEYWORDS:
        if needle in key:
            return group
    return None


def group_for_categories(categories: Iterable[str], is_map: bool = False) -> ModGroup:
    """Single group for a mod: maps win, then the first recognised category
    (store-item order), else the fallback group."""
    if is_map:
        return MAPS
    for category in categories:
        group = group_for_category(category)
        if group is not None:
            return group
    return OTHER


def group_for_mod(mod: Mod) -> ModGroup:
    return group_for_categories(mod.categories, mod.is_map)
