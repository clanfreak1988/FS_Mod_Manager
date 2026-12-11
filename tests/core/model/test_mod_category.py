import pytest

from fsmodmanager.core.model.mod import Mod
from fsmodmanager.core.model.mod_category import (
    BUILDINGS, HARVESTERS, IMPLEMENTS, MAPS, OBJECTS, OTHER, TRACTORS, TRAILERS, VEHICLES,
    group_for_categories, group_for_category, group_for_mod,
)


@pytest.mark.parametrize("category, group", [
    ("tractorsS", TRACTORS), ("tractorsM", TRACTORS), ("tractorsL", TRACTORS),
    ("trailers", TRAILERS), ("lowloaders", TRAILERS), ("lowLoaders", TRAILERS),
    ("woodTransport", TRAILERS), ("powerHarrows", IMPLEMENTS), ("weights", IMPLEMENTS),
    ("harvesters", HARVESTERS), ("trucks", VEHICLES), ("sheds", BUILDINGS),
    ("Sheds", BUILDINGS), ("productionPoints", BUILDINGS), ("bigbags", OBJECTS),
])
def test_known_categories(category: str, group) -> None:
    assert group_for_category(category) == group


@pytest.mark.parametrize("category, group", [
    ("fendtGTPackTractor", TRACTORS),          # keyword fallback for author-invented keys
    ("lsfmUniversalTankPackBarrels", OBJECTS),
    ("lsfmBaggingPackTrailer", TRAILERS),
])
def test_keyword_fallback(category: str, group) -> None:
    assert group_for_category(category) == group


@pytest.mark.parametrize("category", ["", "misc", "Misc", "somethingNew"])
def test_unrecognised_category_is_none(category: str) -> None:
    assert group_for_category(category) is None


def test_misc_does_not_hide_a_more_specific_category() -> None:
    assert group_for_categories(["misc", "trailers"]) == TRAILERS


def test_first_recognised_category_wins() -> None:
    assert group_for_categories(["trailers", "lowloaders", "tractorsM"]) == TRAILERS


def test_no_categories_falls_back_to_other() -> None:
    assert group_for_categories([]) == OTHER
    assert group_for_categories(["somethingNew"]) == OTHER


def test_map_wins_over_categories() -> None:
    assert group_for_categories(["sheds"], is_map=True) == MAPS


def test_group_for_mod_uses_categories_and_map_flag() -> None:
    mod = Mod("FS25_A.zip", "A", "x", "1", "i.png", categories=["tractorsL"])
    assert group_for_mod(mod) == TRACTORS
    assert group_for_mod(Mod("FS25_M.zip", "M", "x", "1", "i.png", is_map=True)) == MAPS
