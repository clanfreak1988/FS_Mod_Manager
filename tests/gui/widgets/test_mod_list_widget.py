"""Tests for ModListWidget / ModListModel / ModDelegate."""
import zipfile
from pathlib import Path

import pytest

from fsmodmanager.core.model.mod import Mod
from fsmodmanager.gui.widgets.mod_list_widget import (
    ModListModel,
    ModListWidget,
    _resolve_icon_entry,
)

# ── helpers ───────────────────────────────────────────────────────────────────

_MOD_DESC = """\
<?xml version="1.0" encoding="utf-8" standalone="yes"?>
<modDesc descVersion="72">
    <author>{author}</author>
    <version>{version}</version>
    <title><en>{title}</en></title>
    <iconFilename>icon.png</iconFilename>
</modDesc>"""


def _make_zip(directory: Path, filename: str, title: str, author: str = "A", version: str = "1.0") -> Path:
    p = directory / filename
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("modDesc.xml", _MOD_DESC.format(title=title, author=author, version=version))
        # tiny 1×1 white PNG as icon
        import io
        from PIL import Image
        img = Image.new("RGBA", (1, 1), (255, 255, 255, 255))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        zf.writestr("icon.png", buf.getvalue())
    return p


def _mod(
    filename: str,
    title: str = "Title",
    author: str = "Author",
    version: str = "1.0",
    is_map: bool = False,
) -> Mod:
    return Mod(
        filename=filename, title=title, author=author, version=version,
        icon_filename="icon.png", is_map=is_map,
    )


def _make_zip_with_icon_entry(
    directory: Path, filename: str, icon_entry: str, title: str = "Title"
) -> Path:
    """Build a mod ZIP whose modDesc.xml <iconFilename> is "icon.png", but the
    actual icon asset is stored under `icon_entry` (e.g. "icon.dds") – the
    real-world mismatch some FS mods ship (declared .png, shipped .dds)."""
    import io

    from PIL import Image

    p = directory / filename
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("modDesc.xml", _MOD_DESC.format(title=title, author="A", version="1.0"))
        img = Image.new("RGBA", (2, 2), (10, 20, 30, 255))
        buf = io.BytesIO()
        fmt = "DDS" if icon_entry.lower().endswith(".dds") else "PNG"
        img.save(buf, format=fmt)
        zf.writestr(icon_entry, buf.getvalue())
    return p


# ── ModListModel ──────────────────────────────────────────────────────────────

class TestModListModel:
    def test_empty_by_default(self, qtbot) -> None:
        model = ModListModel()
        assert model.rowCount() == 0

    def test_set_mods_updates_row_count(self, qtbot) -> None:
        model = ModListModel()
        model.set_mods([_mod("A.zip"), _mod("B.zip")])
        assert model.rowCount() == 2

    def test_display_role_returns_title(self, qtbot) -> None:
        from PySide6.QtCore import Qt, QModelIndex
        model = ModListModel()
        model.set_mods([_mod("A.zip", title="My Mod")])
        idx = model.index(0)
        assert model.data(idx, Qt.ItemDataRole.DisplayRole) == "My Mod"

    def test_user_role_returns_mod(self, qtbot) -> None:
        from PySide6.QtCore import Qt
        mod = _mod("A.zip")
        model = ModListModel()
        model.set_mods([mod])
        idx = model.index(0)
        assert model.data(idx, Qt.ItemDataRole.UserRole) is mod

    def test_map_mod_has_tooltip(self, qtbot) -> None:
        from PySide6.QtCore import Qt
        model = ModListModel()
        model.set_mods([_mod("Map.zip", is_map=True)])
        idx = model.index(0)
        tooltip = model.data(idx, Qt.ItemDataRole.ToolTipRole)
        assert tooltip is not None
        assert "Karte" in tooltip

    def test_regular_mod_has_no_tooltip(self, qtbot) -> None:
        from PySide6.QtCore import Qt
        model = ModListModel()
        model.set_mods([_mod("Regular.zip", is_map=False)])
        idx = model.index(0)
        assert model.data(idx, Qt.ItemDataRole.ToolTipRole) is None

    def test_invalid_name_mod_has_tooltip(self, qtbot) -> None:
        from PySide6.QtCore import Qt
        model = ModListModel()
        model.set_mods([_mod("Invalid Name (1).zip")])
        idx = model.index(0)
        tooltip = model.data(idx, Qt.ItemDataRole.ToolTipRole)
        assert tooltip is not None
        assert "Invalid mod name" in tooltip

    def test_invalid_name_tooltip_takes_priority_over_map_tooltip(self, qtbot) -> None:
        """A mod can't realistically be both, but if it were, the actionable
        naming problem should be what the user sees, not the map notice."""
        from PySide6.QtCore import Qt
        model = ModListModel()
        model.set_mods([_mod("Invalid Name (1).zip", is_map=True)])
        idx = model.index(0)
        tooltip = model.data(idx, Qt.ItemDataRole.ToolTipRole)
        assert "Invalid mod name" in tooltip

    def test_mods_dropped_signal(self, qtbot) -> None:
        from PySide6.QtCore import QByteArray, QMimeData, Qt, QModelIndex
        model = ModListModel()
        model.set_mods([_mod("A.zip"), _mod("B.zip")])

        mime = QMimeData()
        mime.setData("application/x-fsmod-filenames", QByteArray(b"A.zip\nB.zip"))

        with qtbot.waitSignal(model.mods_dropped, timeout=1000) as blocker:
            model.dropMimeData(mime, Qt.DropAction.MoveAction, -1, -1, QModelIndex())

        assert set(blocker.args[0]) == {"A.zip", "B.zip"}

    def test_mime_data_encodes_filenames(self, qtbot) -> None:
        model = ModListModel()
        model.set_mods([_mod("A.zip"), _mod("B.zip")])
        indexes = [model.index(0), model.index(1)]
        mime = model.mimeData(indexes)
        raw = bytes(mime.data("application/x-fsmod-filenames")).decode()
        assert "A.zip" in raw
        assert "B.zip" in raw


# ── ModListWidget ─────────────────────────────────────────────────────────────

class TestModListWidget:
    def test_widget_shows_mods(self, qtbot) -> None:
        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.set_mods([_mod("A.zip"), _mod("B.zip")])
        assert widget.list_model.rowCount() == 2

    def test_selected_mods_returns_selection(self, qtbot) -> None:
        widget = ModListWidget()
        qtbot.addWidget(widget)
        mods = [_mod("A.zip"), _mod("B.zip")]
        widget.set_mods(mods)
        widget.show()
        # Select first item programmatically
        idx = widget.list_model.index(0)
        widget.setCurrentIndex(idx)
        selected = widget.selected_mods()
        assert len(selected) == 1
        assert selected[0].filename == "A.zip"

    def test_filter_hides_non_matching_mods(self, qtbot) -> None:
        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.set_mods([
            _mod("FS25_Alpha.zip", title="Alpha Mod", author="Dev"),
            _mod("FS25_Beta.zip",  title="Beta Mod",  author="Dev"),
        ])
        widget.set_filter("alpha")
        assert widget.list_model.rowCount() == 1
        assert widget.list_model.mods()[0].filename == "FS25_Alpha.zip"

    def test_filter_matches_title(self, qtbot) -> None:
        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.set_mods([
            _mod("A.zip", title="Precision Farming", author="Dev"),
            _mod("B.zip", title="Other Mod",         author="Dev"),
        ])
        widget.set_filter("precision")
        assert widget.list_model.rowCount() == 1

    def test_filter_matches_author(self, qtbot) -> None:
        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.set_mods([
            _mod("A.zip", title="Mod X", author="Giants"),
            _mod("B.zip", title="Mod Y", author="Someone"),
        ])
        widget.set_filter("giants")
        assert widget.list_model.rowCount() == 1

    def test_filter_is_case_insensitive(self, qtbot) -> None:
        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.set_mods([_mod("FS25_BigMod.zip", title="Big Mod", author="Dev")])
        widget.set_filter("BIG")
        assert widget.list_model.rowCount() == 1

    def test_filter_cleared_shows_all(self, qtbot) -> None:
        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.set_mods([
            _mod("X1.zip", title="Mod X1", author="Dev"),
            _mod("X2.zip", title="Mod X2", author="Dev"),
            _mod("X3.zip", title="Mod X3", author="Dev"),
        ])
        widget.set_filter("X1")
        assert widget.list_model.rowCount() == 1
        widget.set_filter("")
        assert widget.list_model.rowCount() == 3

    def test_set_mods_reapplies_active_filter(self, qtbot) -> None:
        """When the mod list is replaced, an active filter is preserved."""
        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.set_mods([_mod("FS25_Krone.zip", title="Krone", author="Dev"),
                         _mod("FS25_Claas.zip", title="Claas", author="Dev")])
        widget.set_filter("krone")
        # Replace the list – filter must still apply to the new list
        widget.set_mods([_mod("FS25_Krone.zip",  title="Krone",  author="Dev"),
                         _mod("FS25_Fendt.zip",  title="Fendt",  author="Dev"),
                         _mod("FS25_Deutz.zip",  title="Deutz",  author="Dev")])
        assert widget.list_model.rowCount() == 1
        assert widget.list_model.mods()[0].filename == "FS25_Krone.zip"

    def test_icon_loaded_from_zip(self, qtbot, tmp_path) -> None:
        _make_zip(tmp_path, "FS25_Test.zip", "Test Mod")
        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.set_collection_dir(tmp_path)
        widget.set_mods([_mod("FS25_Test.zip")])
        # Trigger icon load via DecorationRole
        from PySide6.QtCore import Qt
        idx = widget.list_model.index(0)
        # The icon loads on a worker thread: the first lookup starts the load
        # and returns None, the finished pixmap is served from the cache.
        assert widget.list_model.data(idx, Qt.ItemDataRole.DecorationRole) is None
        qtbot.waitUntil(
            lambda: widget.list_model.data(idx, Qt.ItemDataRole.DecorationRole) is not None,
            timeout=3000,
        )
        pixmap = widget.list_model.data(idx, Qt.ItemDataRole.DecorationRole)
        assert not pixmap.isNull()

    def test_icon_loaded_when_png_declared_but_dds_shipped(self, qtbot, tmp_path) -> None:
        """Real-world mismatch (e.g. FS25_BresselUndLadeBumperPack.zip):
        modDesc.xml declares "icon.png" but the ZIP only contains
        "icon.dds". The icon must still resolve and render, not fall back
        to the "N/A" placeholder."""
        _make_zip_with_icon_entry(tmp_path, "FS25_Test.zip", "icon.dds")
        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.set_collection_dir(tmp_path)
        widget.set_mods([_mod("FS25_Test.zip")])  # icon_filename="icon.png"

        from PySide6.QtCore import Qt
        idx = widget.list_model.index(0)
        # The icon loads on a worker thread: the first lookup starts the load
        # and returns None, the finished pixmap is served from the cache.
        assert widget.list_model.data(idx, Qt.ItemDataRole.DecorationRole) is None
        qtbot.waitUntil(
            lambda: widget.list_model.data(idx, Qt.ItemDataRole.DecorationRole) is not None,
            timeout=3000,
        )
        pixmap = widget.list_model.data(idx, Qt.ItemDataRole.DecorationRole)
        assert not pixmap.isNull()

    def test_map_mod_row_rendered_with_amber_background(self, qtbot) -> None:
        """Rendering-level check (not just role plumbing) that map mods are
        actually painted with the highlight color, unselected/unhovered."""
        from fsmodmanager.gui.widgets.mod_list_widget import _MAP_MOD_COLOR

        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.resize(320, 100)
        widget.set_mods([_mod("Map.zip", is_map=True, title="Map Mod")])
        widget.show()
        qtbot.waitExposed(widget)

        img = widget.grab().toImage()
        # Sample near the right edge of the first row - past the text
        # column, still inside the row's fill area.
        color = img.pixelColor(img.width() - 10, 10)
        assert (color.red(), color.green(), color.blue()) == (
            _MAP_MOD_COLOR.red(), _MAP_MOD_COLOR.green(), _MAP_MOD_COLOR.blue(),
        )

    def test_regular_mod_row_not_rendered_with_amber_background(self, qtbot) -> None:
        from fsmodmanager.gui.widgets.mod_list_widget import _MAP_MOD_COLOR

        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.resize(320, 100)
        widget.set_mods([_mod("Regular.zip", is_map=False, title="Regular Mod")])
        widget.show()
        qtbot.waitExposed(widget)

        img = widget.grab().toImage()
        color = img.pixelColor(img.width() - 10, 10)
        assert (color.red(), color.green(), color.blue()) != (
            _MAP_MOD_COLOR.red(), _MAP_MOD_COLOR.green(), _MAP_MOD_COLOR.blue(),
        )

    def test_invalid_name_mod_row_rendered_with_red_background(self, qtbot) -> None:
        from fsmodmanager.gui.widgets.mod_list_widget import _INVALID_NAME_COLOR

        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.resize(320, 100)
        widget.set_mods([_mod("Invalid Name (1).zip", title="Broken Mod")])
        widget.show()
        qtbot.waitExposed(widget)

        img = widget.grab().toImage()
        color = img.pixelColor(img.width() - 10, 10)
        assert (color.red(), color.green(), color.blue()) == (
            _INVALID_NAME_COLOR.red(), _INVALID_NAME_COLOR.green(), _INVALID_NAME_COLOR.blue(),
        )

    def test_invalid_name_takes_priority_over_map_background(self, qtbot) -> None:
        from fsmodmanager.gui.widgets.mod_list_widget import _INVALID_NAME_COLOR

        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.resize(320, 100)
        widget.set_mods([_mod("Invalid Name (1).zip", is_map=True, title="Broken Map")])
        widget.show()
        qtbot.waitExposed(widget)

        img = widget.grab().toImage()
        color = img.pixelColor(img.width() - 10, 10)
        assert (color.red(), color.green(), color.blue()) == (
            _INVALID_NAME_COLOR.red(), _INVALID_NAME_COLOR.green(), _INVALID_NAME_COLOR.blue(),
        )


# ── icon entry resolution ────────────────────────────────────────────────────

class TestResolveIconEntry:
    def test_exact_match_wins(self) -> None:
        names = ["icon.png", "icon.dds"]
        assert _resolve_icon_entry(names, "icon.png") == "icon.png"

    def test_png_declared_dds_shipped(self) -> None:
        """Matches Java's Main.createMod(), which unconditionally rewrites
        a declared ".png" iconFilename to ".dds" before the ZIP lookup –
        the common real-world FS modding convention."""
        names = ["modDesc.xml", "icon.dds"]
        assert _resolve_icon_entry(names, "icon.png") == "icon.dds"

    def test_dds_declared_png_shipped(self) -> None:
        """Reverse direction – not handled by Java, added robustness."""
        names = ["modDesc.xml", "icon.png"]
        assert _resolve_icon_entry(names, "icon.dds") == "icon.png"

    def test_case_insensitive_fallback(self) -> None:
        names = ["Icon.DDS"]
        assert _resolve_icon_entry(names, "icon.png") == "Icon.DDS"

    def test_no_match_returns_none(self) -> None:
        names = ["modDesc.xml", "other.dds"]
        assert _resolve_icon_entry(names, "icon.png") is None

    def test_no_extension_no_match_returns_none(self) -> None:
        names = ["modDesc.xml"]
        assert _resolve_icon_entry(names, "icon") is None


# ── MainWindow smoke test ─────────────────────────────────────────────────────

class TestMainWindowSmoke:
    def test_window_opens_without_crash(self, qtbot, tmp_path) -> None:
        from fsmodmanager.core.service.collection_service import CollectionService
        from fsmodmanager.core.service.config_service import ConfigService
        from fsmodmanager.core.service.link_service import LinkService
        from fsmodmanager.core.service.settings_service import SettingsService
        from fsmodmanager.core.model.settings import Settings
        from fsmodmanager.gui.main_window import MainWindow
        from fsmodmanager.gui.viewmodels.main_viewmodel import MainViewModel

        source = tmp_path / "mods"
        collection = tmp_path / "collection"
        source.mkdir()
        collection.mkdir()
        data_dir = tmp_path / "data"
        configs_dir = tmp_path / "configs"

        settings = Settings(
            source_mod_folder=str(source),
            mod_collection_folder=str(collection),
            savegame_path=str(tmp_path),
            # Avoids the blocking "Konfigurationen aus Savegames erstellen?"
            # QMessageBox that _do_initialize() would otherwise show – nothing
            # answers it in a headless test, so it would hang forever.
            savegames_read=True,
        )
        svc = SettingsService(data_dir=data_dir)
        svc.save(settings)

        vm = MainViewModel(
            settings_service=SettingsService(data_dir=data_dir),
            config_service=ConfigService(configs_dir=configs_dir),
            link_service=LinkService(),
            collection_service=CollectionService(),
        )
        window = MainWindow(view_model=vm)
        qtbot.addWidget(window)
        # Wait for the QTimer.singleShot(0) initialization to complete
        with qtbot.waitSignal(vm.available_mods_changed, timeout=2000):
            window.show()
        qtbot.waitExposed(window)
        assert window.isVisible()


# ── grouped mode ──────────────────────────────────────────────────────────────

from PySide6.QtCore import QModelIndex, QPoint, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from fsmodmanager.gui.widgets.mod_list_widget import GroupHeader  # noqa: E402


def _cat_mod(filename: str, title: str, *categories: str, is_map: bool = False) -> Mod:
    return Mod(filename=filename, title=title, author="A", version="1",
               icon_filename="icon.png", is_map=is_map, categories=list(categories))


def _sample_mods() -> list[Mod]:
    return [
        _cat_mod("FS25_b.zip", "Beta Anhänger", "trailers"),
        _cat_mod("FS25_t2.zip", "zeta Traktor", "tractorsL"),
        _cat_mod("FS25_t1.zip", "Alpha Traktor", "tractorsM"),
        _cat_mod("FS25_s.zip", "Script"),
        _cat_mod("FS25_m.zip", "Karte", is_map=True),
    ]


def _labels(model: ModListModel) -> list[str]:
    return [model.index(r).data(Qt.ItemDataRole.DisplayRole) for r in range(model.rowCount())]


class TestGroupedModel:
    def test_groups_in_fixed_order_with_sorted_mods(self, qtbot) -> None:
        model = ModListModel()
        model.set_mods(_sample_mods(), grouped=True)
        assert _labels(model) == [
            "Traktoren (2)", "Alpha Traktor", "zeta Traktor",
            "Anhänger (1)", "Beta Anhänger",
            "Karten (1)", "Karte",
            "Skripte & Sonstiges (1)", "Script",
        ]

    def test_empty_groups_have_no_header(self, qtbot) -> None:
        model = ModListModel()
        model.set_mods([_cat_mod("FS25_a.zip", "A", "trailers")], grouped=True)
        assert _labels(model) == ["Anhänger (1)", "A"]

    def test_flat_mode_keeps_given_order(self, qtbot) -> None:
        model = ModListModel()
        mods = _sample_mods()
        model.set_mods(mods)
        assert [model.mod_at(model.index(r)) for r in range(model.rowCount())] == mods

    def test_header_row_is_not_a_mod_and_not_draggable(self, qtbot) -> None:
        model = ModListModel()
        model.set_mods(_sample_mods(), grouped=True)
        header = model.index(0)
        assert model.mod_at(header) is None
        assert isinstance(model.header_at(header), GroupHeader)
        assert not (model.flags(header) & Qt.ItemFlag.ItemIsDragEnabled)
        assert model.mod_at(model.index(1)) is not None

    def test_mime_data_skips_headers(self, qtbot) -> None:
        model = ModListModel()
        model.set_mods(_sample_mods(), grouped=True)
        mime = model.mimeData([model.index(0), model.index(1)])
        assert bytes(mime.data("application/x-fsmod-filenames")).decode() == "FS25_t1.zip"

    def test_toggle_collapses_and_expands_in_place(self, qtbot) -> None:
        model = ModListModel()
        model.set_mods(_sample_mods(), grouped=True)
        model.toggle_group("tractors")
        assert _labels(model)[:2] == ["Traktoren (2)", "Anhänger (1)"]
        assert model.header_at(model.index(0)).collapsed is True
        assert model.mods() == _sample_mods()           # nothing is lost, only hidden
        model.toggle_group("tractors")
        assert _labels(model)[:3] == ["Traktoren (2)", "Alpha Traktor", "zeta Traktor"]
        assert model.header_at(model.index(0)).collapsed is False

    def test_toggle_emits_row_signals_not_a_reset(self, qtbot) -> None:
        model = ModListModel()
        model.set_mods(_sample_mods(), grouped=True)
        with qtbot.waitSignal(model.rowsRemoved, timeout=1000):
            model.toggle_group("tractors")
        with qtbot.waitSignal(model.rowsInserted, timeout=1000):
            model.toggle_group("tractors")

    def test_collapsed_state_survives_set_mods(self, qtbot) -> None:
        model = ModListModel()
        model.set_mods(_sample_mods(), grouped=True)
        model.toggle_group("tractors")
        model.set_mods(_sample_mods(), grouped=True)
        assert _labels(model)[:2] == ["Traktoren (2)", "Anhänger (1)"]

    def test_expand_all_ignores_collapsed_set(self, qtbot) -> None:
        model = ModListModel()
        model.set_mods(_sample_mods(), grouped=True)
        model.toggle_group("tractors")
        model.set_mods(_sample_mods(), grouped=True, expand_all=True)
        assert "Alpha Traktor" in _labels(model)
        model.toggle_group("tractors")                  # no-op while expanded by filter
        assert "Alpha Traktor" in _labels(model)
        model.set_mods(_sample_mods(), grouped=True)    # back to the user's choice
        assert "Alpha Traktor" not in _labels(model)


class TestGroupedWidget:
    def test_click_on_header_toggles_group(self, qtbot) -> None:
        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.resize(500, 600)
        widget.show()
        widget.set_grouped(True)
        widget.set_mods(_sample_mods())
        model = widget.list_model
        rect = widget.visualRect(model.index(0))
        QTest.mouseClick(widget.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
        assert model.header_at(model.index(0)).collapsed is True
        assert model.rowCount() == 9 - 2   # 4 headers + 5 mods, minus the 2 hidden

    def test_keyboard_toggles_header(self, qtbot) -> None:
        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.set_grouped(True)
        widget.set_mods(_sample_mods())
        widget.setCurrentIndex(widget.list_model.index(0))
        QTest.keyClick(widget, Qt.Key.Key_Left)         # collapse
        assert widget.list_model.header_at(widget.list_model.index(0)).collapsed
        QTest.keyClick(widget, Qt.Key.Key_Right)        # expand
        assert not widget.list_model.header_at(widget.list_model.index(0)).collapsed

    def test_selected_mods_ignores_selected_headers(self, qtbot) -> None:
        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.set_grouped(True)
        widget.set_mods(_sample_mods())
        sel = widget.selectionModel()
        for row in (0, 1):                              # header + first mod
            sel.select(widget.list_model.index(row), sel.SelectionFlag.Select)
        assert [m.filename for m in widget.selected_mods()] == ["FS25_t1.zip"]

    def test_filter_expands_all_groups_and_counts_matches(self, qtbot) -> None:
        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.set_grouped(True)
        widget.set_mods(_sample_mods())
        widget.list_model.toggle_group("tractors")
        widget.set_filter("zeta")
        assert _labels(widget.list_model) == ["Traktoren (1)", "zeta Traktor"]
        widget.set_filter("")
        assert _labels(widget.list_model)[:2] == ["Traktoren (2)", "Anhänger (1)"]  # still collapsed

    def test_switching_back_to_flat_restores_plain_list(self, qtbot) -> None:
        widget = ModListWidget()
        qtbot.addWidget(widget)
        mods = _sample_mods()
        widget.set_mods(mods)
        widget.set_grouped(True)
        widget.set_grouped(False)
        assert widget.list_model.rowCount() == len(mods)
        assert widget.uniformItemSizes()


class TestAsyncIcons:
    def test_first_lookup_does_not_block_and_marks_pending(self, qtbot, tmp_path) -> None:
        from fsmodmanager.gui.widgets.mod_list_widget import _ICON_PENDING_ROLE

        _make_zip(tmp_path, "FS25_Test.zip", "Test Mod")
        model = ModListModel()
        model.set_collection_dir(tmp_path)
        model.set_mods([_mod("FS25_Test.zip")])
        idx = model.index(0)
        assert model.data(idx, Qt.ItemDataRole.DecorationRole) is None
        assert model.data(idx, _ICON_PENDING_ROLE) is True
        qtbot.waitUntil(lambda: model.data(idx, _ICON_PENDING_ROLE) is False, timeout=3000)

    def test_row_is_repainted_when_icon_arrives(self, qtbot, tmp_path) -> None:
        _make_zip(tmp_path, "FS25_Test.zip", "Test Mod")
        model = ModListModel()
        model.set_collection_dir(tmp_path)
        model.set_mods([_mod("FS25_Test.zip")])
        with qtbot.waitSignal(model.dataChanged, timeout=3000):
            model.data(model.index(0), Qt.ItemDataRole.DecorationRole)

    def test_missing_icon_ends_as_not_pending_without_pixmap(self, qtbot, tmp_path) -> None:
        from fsmodmanager.gui.widgets.mod_list_widget import _ICON_PENDING_ROLE

        model = ModListModel()
        model.set_collection_dir(tmp_path)               # ZIP does not exist
        model.set_mods([_mod("FS25_Gone.zip")])
        idx = model.index(0)
        model.data(idx, Qt.ItemDataRole.DecorationRole)
        qtbot.waitUntil(lambda: model.data(idx, _ICON_PENDING_ROLE) is False, timeout=3000)
        assert model.data(idx, Qt.ItemDataRole.DecorationRole) is None

    def test_result_for_old_collection_folder_is_dropped(self, qtbot, tmp_path) -> None:
        old, new = tmp_path / "old", tmp_path / "new"
        old.mkdir(); new.mkdir()
        _make_zip(old, "FS25_Test.zip", "Test Mod")
        model = ModListModel()
        model.set_collection_dir(old)
        model.set_mods([_mod("FS25_Test.zip")])
        model.data(model.index(0), Qt.ItemDataRole.DecorationRole)
        model.set_collection_dir(new)                    # switched while loading
        qtbot.wait(300)
        assert model._icon_cache == {}


class TestRapidHeaderClicks:
    @staticmethod
    def _send(widget: ModListWidget, event_type, pos) -> None:
        from PySide6.QtCore import QEvent, QPointF
        from PySide6.QtGui import QMouseEvent
        from PySide6.QtWidgets import QApplication

        pressed = event_type != QEvent.Type.MouseButtonRelease
        event = QMouseEvent(
            event_type, QPointF(pos), QPointF(widget.viewport().mapToGlobal(pos)),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton if pressed else Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(widget.viewport(), event)

    def test_second_quick_click_still_toggles(self, qtbot) -> None:
        """A window system reports two quick clicks as press, release,
        double-click, release - and Qt emits no clicked() for the second one,
        only doubleClicked(). Both clicks must toggle the group."""
        from PySide6.QtCore import QEvent

        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.resize(500, 600)
        widget.show()
        widget.set_grouped(True)
        widget.set_mods(_sample_mods())
        model = widget.list_model
        pos = widget.visualRect(model.index(0)).center()
        for event_type in (
            QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
            QEvent.Type.MouseButtonDblClick, QEvent.Type.MouseButtonRelease,
        ):
            self._send(widget, event_type, pos)
        # collapsed by the first click, expanded again by the second
        assert model.header_at(model.index(0)).collapsed is False
        assert model.rowCount() == 9


# ── Modhub update markers ─────────────────────────────────────────────────────

from fsmodmanager.core.model.update_info import UpdateInfo  # noqa: E402
from fsmodmanager.gui.widgets.mod_list_widget import _UPDATE_ROLE  # noqa: E402


def _upd(filename: str, local: str, remote: str, found: bool = True) -> UpdateInfo:
    return UpdateInfo(filename, local, found, remote, "42", "fs2025")


class TestUpdateMarkers:
    def test_mod_with_newer_modhub_version_has_update_role_and_tooltip(self, qtbot) -> None:
        model = ModListModel()
        model.set_mods([_mod("FS25_A.zip", version="1.0.0.0")])
        model.set_update_info({"FS25_A.zip": _upd("FS25_A.zip", "1.0.0.0", "1.1.0.0")})
        idx = model.index(0)
        assert model.data(idx, _UPDATE_ROLE).remote_version == "1.1.0.0"
        tip = model.data(idx, Qt.ItemDataRole.ToolTipRole)
        assert "1.0.0.0 → 1.1.0.0" in tip and "Modhub" in tip

    @pytest.mark.parametrize("info", [
        _upd("FS25_A.zip", "1.0.0.0", "1.0.0.0"),                  # current
        _upd("FS25_A.zip", "1.0.0.0", "", found=False),            # not on the Modhub
    ])
    def test_no_marker_without_a_newer_version(self, qtbot, info) -> None:
        model = ModListModel()
        model.set_mods([_mod("FS25_A.zip", version="1.0.0.0")])
        model.set_update_info({"FS25_A.zip": info})
        assert model.data(model.index(0), _UPDATE_ROLE) is None
        assert model.data(model.index(0), Qt.ItemDataRole.ToolTipRole) is None

    def test_update_tooltip_is_added_to_the_map_tooltip(self, qtbot) -> None:
        model = ModListModel()
        model.set_mods([_mod("FS25_M.zip", is_map=True, version="1.0")])
        model.set_update_info({"FS25_M.zip": _upd("FS25_M.zip", "1.0", "2.0")})
        tip = model.data(model.index(0), Qt.ItemDataRole.ToolTipRole)
        assert "Karte" in tip and "Update verfügbar" in tip

    def test_invalid_name_tooltip_still_wins(self, qtbot) -> None:
        model = ModListModel()
        model.set_mods([_mod("bad name.zip", version="1.0")])
        model.set_update_info({"bad name.zip": _upd("bad name.zip", "1.0", "2.0")})
        assert "Ungültiger Dateiname" in model.data(model.index(0), Qt.ItemDataRole.ToolTipRole)

    def test_markers_survive_set_mods(self, qtbot) -> None:
        """A mod moved to the other list is set again - its marker must stay."""
        model = ModListModel()
        model.set_update_info({"FS25_A.zip": _upd("FS25_A.zip", "1.0", "2.0")})
        model.set_mods([_mod("FS25_A.zip", version="1.0")])
        assert model.data(model.index(0), _UPDATE_ROLE) is not None

    def test_set_update_info_repaints_rows(self, qtbot) -> None:
        model = ModListModel()
        model.set_mods([_mod("FS25_A.zip", version="1.0")])
        with qtbot.waitSignal(model.dataChanged, timeout=1000):
            model.set_update_info({"FS25_A.zip": _upd("FS25_A.zip", "1.0", "2.0")})

    def test_widget_passes_info_through_and_works_with_groups(self, qtbot) -> None:
        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.set_grouped(True)
        widget.set_mods([_cat_mod("FS25_T.zip", "Traktor", "tractorsM")])
        widget.set_update_info({"FS25_T.zip": _upd("FS25_T.zip", "1", "2")})
        model = widget.list_model
        assert model.data(model.index(0), _UPDATE_ROLE) is None            # header row
        assert model.data(model.index(1), _UPDATE_ROLE) is not None

    def test_update_row_is_painted_with_the_accent_colour(self, qtbot) -> None:
        from PySide6.QtGui import QColor

        widget = ModListWidget()
        qtbot.addWidget(widget)
        widget.resize(420, 140)
        widget.set_mods([_mod("FS25_A.zip", version="1.0.0.0")])
        widget.set_update_info({"FS25_A.zip": _upd("FS25_A.zip", "1.0.0.0", "1.1.0.0")})
        widget.show()
        image = widget.grab().toImage()
        orange = QColor("#e65100")
        assert any(
            abs(QColor(image.pixel(x, y)).red() - orange.red()) < 30
            and abs(QColor(image.pixel(x, y)).green() - orange.green()) < 30
            and abs(QColor(image.pixel(x, y)).blue() - orange.blue()) < 30
            for x in range(image.width()) for y in range(image.height())
        )
