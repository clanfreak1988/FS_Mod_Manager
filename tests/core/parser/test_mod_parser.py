from pathlib import Path

import pytest

from fsmodmanager.core.parser.mod_parser import ModParseError, parse_mod


class TestParseModSuccess:
    def test_filename_is_zip_basename(self, mod_en_dds: Path) -> None:
        mod = parse_mod(mod_en_dds)
        assert mod.filename == "FS25_ModEnDds.zip"

    def test_author_extracted(self, mod_en_dds: Path) -> None:
        mod = parse_mod(mod_en_dds)
        assert mod.author == "Max Mustermann"

    def test_version_extracted(self, mod_en_dds: Path) -> None:
        mod = parse_mod(mod_en_dds)
        assert mod.version == "1.2.3.4"

    def test_title_en_preferred(self, mod_en_dds: Path) -> None:
        mod = parse_mod(mod_en_dds)
        assert mod.title == "English Title"

    def test_icon_filename_dds(self, mod_en_dds: Path) -> None:
        mod = parse_mod(mod_en_dds)
        assert mod.icon_filename == "icon.dds"

    def test_icon_path_none_after_parse(self, mod_en_dds: Path) -> None:
        """icon_path is set by Phase 3 (DDS converter), not by the parser."""
        mod = parse_mod(mod_en_dds)
        assert mod.icon_path is None

    def test_is_map_false_for_regular_mod(self, mod_en_dds: Path) -> None:
        mod = parse_mod(mod_en_dds)
        assert mod.is_map is False


class TestMapDetection:
    def test_is_map_true_when_maps_element_present(self, mod_map: Path) -> None:
        mod = parse_mod(mod_map)
        assert mod.is_map is True

    def test_map_mod_other_fields_still_parsed(self, mod_map: Path) -> None:
        mod = parse_mod(mod_map)
        assert mod.title == "Test Map"
        assert mod.author == "Map Author"
        assert mod.version == "1.0.0.0"


class TestTitleFallback:
    def test_de_fallback_when_no_en(self, mod_de_only: Path) -> None:
        mod = parse_mod(mod_de_only)
        assert mod.title == "Nur Deutsch"

    def test_en_wins_over_de(self, mod_en_dds: Path) -> None:
        mod = parse_mod(mod_en_dds)
        assert mod.title == "English Title"


class TestPngIconReference:
    def test_png_icon_filename_stored_as_is(self, mod_png_icon: Path) -> None:
        """Parser stores icon_filename verbatim; DDS vs PNG resolved in Phase 3."""
        mod = parse_mod(mod_png_icon)
        assert mod.icon_filename == "store/icon.png"

    def test_png_mod_fields_correct(self, mod_png_icon: Path) -> None:
        mod = parse_mod(mod_png_icon)
        assert mod.author == "Anna Author"
        assert mod.version == "2.0.0.0"
        assert mod.title == "PNG Icon Mod"


class TestErrorCases:
    def test_missing_moddesc_raises(self, mod_no_moddesc: Path) -> None:
        with pytest.raises(ModParseError, match="modDesc.xml"):
            parse_mod(mod_no_moddesc)

    def test_corrupt_zip_raises(self, mod_corrupt_zip: Path) -> None:
        with pytest.raises(ModParseError, match="corrupt"):
            parse_mod(mod_corrupt_zip)


# ── store categories ──────────────────────────────────────────────────────────

import zipfile  # noqa: E402

_MOD_DESC_ITEMS = """<?xml version="1.0" encoding="utf-8"?>
<modDesc descVersion="72">
    <author>A</author><version>1.0.0.0</version>
    <title><en>T</en></title><iconFilename>icon.png</iconFilename>
    <storeItems>{items}</storeItems>
</modDesc>"""


def _store_xml(category: str) -> str:
    return f"<vehicle><storeData><category>{category}</category></storeData></vehicle>"


def _zip(tmp_path: Path, items: dict[str, str], entries: dict[str, str]) -> Path:
    refs = "".join(f'<storeItem xmlFilename="{name}"/>' for name in items)
    path = tmp_path / "FS25_Cat.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("modDesc.xml", _MOD_DESC_ITEMS.format(items=refs))
        for name, content in entries.items():
            zf.writestr(name, content)
    return path


class TestStoreCategories:
    def test_category_read_from_store_item(self, tmp_path: Path) -> None:
        path = _zip(tmp_path, {"tractor.xml": ""}, {"tractor.xml": _store_xml("tractorsM")})
        assert parse_mod(path).categories == ["tractorsM"]

    def test_pack_collects_unique_categories_in_order(self, tmp_path: Path) -> None:
        entries = {
            "xml/a.xml": _store_xml("trailers"),
            "xml/b.xml": _store_xml("lowloaders"),
            "xml/c.xml": _store_xml("trailers"),
        }
        path = _zip(tmp_path, {k: "" for k in entries}, entries)
        assert parse_mod(path).categories == ["trailers", "lowloaders"]

    def test_space_separated_categories_are_split(self, tmp_path: Path) -> None:
        path = _zip(tmp_path, {"a.xml": ""}, {"a.xml": _store_xml("trucks woodTransport")})
        assert parse_mod(path).categories == ["trucks", "woodTransport"]

    def test_store_item_path_is_case_insensitive(self, tmp_path: Path) -> None:
        path = _zip(tmp_path, {"XML/Tractor.xml": ""}, {"xml/tractor.xml": _store_xml("tractorsS")})
        assert parse_mod(path).categories == ["tractorsS"]

    def test_script_mod_without_store_items_has_no_categories(self, mod_en_dds: Path) -> None:
        assert parse_mod(mod_en_dds).categories == []

    def test_broken_or_missing_store_item_is_skipped_not_fatal(self, tmp_path: Path) -> None:
        items = {"broken.xml": "", "missing.xml": "", "ok.xml": ""}
        entries = {"broken.xml": "<not xml", "ok.xml": _store_xml("sheds")}
        mod = parse_mod(_zip(tmp_path, items, entries))
        assert mod.categories == ["sheds"]
