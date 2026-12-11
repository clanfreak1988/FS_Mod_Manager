"""Mod list widget: model, delegate, and view.

ModListModel  – QAbstractListModel backed by list[Mod], with lazy icon loading
               and drag-and-drop support (MoveAction, custom MIME type). Can
               show the mods flat or grouped by category, with one collapsible
               header row per group.
ModDelegate   – QStyledItemDelegate: icon (64 px) left, title/author/version/
               filename right; slim header rows for groups.
ModListWidget – QListView preconfigured with the model and delegate.
"""
from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QAbstractListModel,
    QByteArray,
    QMimeData,
    QModelIndex,
    QObject,
    QRect,
    QRunnable,
    QSize,
    Qt,
    QThreadPool,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QImage,
    QKeyEvent,
    QPainter,
    QPixmap,
)
from PySide6.QtWidgets import (
    QListView,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
)

from fsmodmanager.core.model.mod import Mod
from fsmodmanager.core.model.mod_category import GROUPS, group_for_mod
from fsmodmanager.core.model.update_info import UpdateInfo
from fsmodmanager.core.parser.dds_converter import convert_icon

# ── constants ────────────────────────────────────────────────────────────────

_MIME_TYPE = "application/x-fsmod-filenames"
_HIGHLIGHT_ROLE = Qt.ItemDataRole.UserRole + 1
_GROUP_ROLE = Qt.ItemDataRole.UserRole + 2   # GroupHeader for header rows, else None
_ICON_PENDING_ROLE = Qt.ItemDataRole.UserRole + 3   # True while the icon is still loading
_UPDATE_ROLE = Qt.ItemDataRole.UserRole + 4   # UpdateInfo if the Modhub has a newer version, else None
_UPDATE_COLOR = QColor("#e65100")             # deep orange – readable on light and dark rows
_NEW_MOD_COLOR  = QColor("#c8e6c9")   # light green
_MAP_MOD_COLOR  = QColor("#ffe0b2")   # light amber – mods with <maps> in modDesc.xml
_INVALID_NAME_COLOR = QColor("#ffcdd2")  # light red – filename FS itself would reject
_ICON_SIZE = 64
_PADDING = 6                           # px between icon and text column
_TEXT_LEFT = _ICON_SIZE + _PADDING * 2
_ROW_VPAD = 8                          # vertical padding above/below the row content
_HEADER_VPAD = 10                      # vertical padding of a group header row


# ── icon loading (called lazily from the model) ───────────────────────────────

def _resolve_icon_entry(names: list[str], icon_filename: str) -> str | None:
    """Find the ZIP entry that actually holds the mod's icon.

    <iconFilename> in modDesc.xml is not always accurate. A common, known FS
    modding convention: mods declare a ".png" icon but only ship the ".dds"
    asset under the same base name (Java's Main.createMod() hard-codes
    exactly this .png -> .dds rewrite before the ZIP lookup, unconditionally
    and in that direction only). The reverse also occurs in the wild
    (".dds" declared, only ".png" shipped), and some packaging tools
    produce entries whose casing doesn't match modDesc.xml.

    Tries, in order:
      1. The declared name verbatim.
      2. The same base name with the extension swapped between .png/.dds.
      3. A case-insensitive match against either of the above.

    Returns the matching entry name, or None if nothing matches.
    """
    if icon_filename in names:
        return icon_filename

    candidates = [icon_filename]
    lower = icon_filename.lower()
    if lower.endswith(".png"):
        candidates.append(icon_filename[: -len(".png")] + ".dds")
    elif lower.endswith(".dds"):
        candidates.append(icon_filename[: -len(".dds")] + ".png")

    for candidate in candidates:
        if candidate in names:
            return candidate

    lower_candidates = {c.lower() for c in candidates}
    for name in names:
        if name.lower() in lower_candidates:
            return name

    return None


def _load_image(mod: Mod, collection_dir: Path) -> QImage | None:
    """Open the mod ZIP, extract the icon, convert it, return a scaled QImage.

    Runs on a worker thread (opening the ZIP and decoding a DDS takes tens of
    milliseconds per mod), hence QImage: unlike QPixmap it may be created and
    scaled outside the GUI thread.
    """
    if not mod.icon_filename:
        return None
    zip_path = collection_dir / mod.filename
    if not zip_path.exists():
        return None
    try:
        with zipfile.ZipFile(zip_path) as zf:
            entry = _resolve_icon_entry(zf.namelist(), mod.icon_filename)
            if entry is None:
                return None
            data = zf.read(entry)
    except Exception:
        return None

    pil_img = convert_icon(data, entry)
    if pil_img is None:
        return None

    try:
        pil_img = pil_img.convert("RGBA")
        buf = io.BytesIO()
        pil_img.save(buf, format="PNG")
        qimg = QImage.fromData(QByteArray(buf.getvalue()))
        if qimg.isNull():
            return None
        return qimg.scaled(
            _ICON_SIZE,
            _ICON_SIZE,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    except Exception:
        return None


class _IconSignals(QObject):
    """Carries a finished icon from a worker thread to the model (GUI thread)."""

    loaded = Signal(str, str, object)   # collection dir, mod filename, QImage | None


class _IconTask(QRunnable):
    def __init__(self, mod: Mod, collection_dir: Path, signals: _IconSignals) -> None:
        super().__init__()
        self._mod = mod
        self._dir = collection_dir
        self._signals = signals

    def run(self) -> None:
        image = _load_image(self._mod, self._dir)
        self._signals.loaded.emit(str(self._dir), self._mod.filename, image)


# ── model ─────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class GroupHeader:
    """A group's header row in grouped mode."""

    key: str
    label: str
    count: int          # mods of this group that match the current filter
    collapsed: bool


class ModListModel(QAbstractListModel):
    """List model for Mod objects with lazy icon loading and drag-and-drop.

    Signals
    -------
    mods_dropped(list[str])
        Emitted when foreign mod filenames are dropped onto this model.
        The MainWindow forwards these to the ViewModel.
    """

    mods_dropped = Signal(list)   # list[str] – filenames of dragged mods

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._mods: list[Mod] = []
        # What the view actually shows: the mods themselves when flat; in
        # grouped mode a GroupHeader before each group's mods (a collapsed
        # group contributes only its header).
        self._rows: list[Mod | GroupHeader] = []
        self._grouped = False
        self._expand_all = False
        self._collapsed: set[str] = set()   # group keys; survives set_mods()
        self._group_mods: dict[str, list[Mod]] = {}
        # Icons load on a small worker pool: doing it inside data() froze the
        # UI for ~50 ms per mod the first time a group was shown.
        self._icon_pending: set[str] = set()
        # Modhub lookups by filename; kept across set_mods() so a mod moved
        # between the two lists keeps its update marker.
        self._updates: dict[str, UpdateInfo] = {}
        self._icon_signals = _IconSignals()
        self._icon_signals.loaded.connect(self._on_icon_loaded)
        self._icon_pool = QThreadPool(self)   # child: waits for running tasks on delete
        self._icon_pool.setMaxThreadCount(min(4, max(2, QThreadPool.globalInstance().maxThreadCount())))
        self._icon_cache: dict[str, QPixmap | None] = {}
        self._collection_dir: Path | None = None
        self._highlighted: set[str] = set()

    # ── public API ────────────────────────────────────────────────────────────

    def set_collection_dir(self, path: Path | None) -> None:
        self._collection_dir = path
        self._icon_cache.clear()
        self._icon_pending.clear()    # results for the old folder are dropped on arrival
        self.layoutChanged.emit()

    def set_mods(
        self,
        mods: list[Mod],
        grouped: bool = False,
        expand_all: bool = False,
    ) -> None:
        """Replace the shown mods.

        grouped    – group by category (groups in a fixed order, mods within
                     a group sorted by title) instead of keeping `mods` as is.
        expand_all – show every group expanded without touching the user's
                     collapsed set (used while a search filter is active, so
                     a match can't hide inside a collapsed group).
        """
        self.beginResetModel()
        self._mods = list(mods)
        self._grouped = grouped
        self._expand_all = expand_all
        self._rebuild_rows()
        self.endResetModel()

    def mods(self) -> list[Mod]:
        return list(self._mods)

    def mod_at(self, index: QModelIndex) -> Mod | None:
        if index.isValid() and 0 <= index.row() < len(self._rows):
            row = self._rows[index.row()]
            if isinstance(row, Mod):
                return row
        return None

    def header_at(self, index: QModelIndex) -> GroupHeader | None:
        if index.isValid() and 0 <= index.row() < len(self._rows):
            row = self._rows[index.row()]
            if isinstance(row, GroupHeader):
                return row
        return None

    def toggle_group(self, key: str) -> None:
        """Collapse/expand one group in place.

        Inserts/removes just that group's rows instead of resetting the
        model, so scroll position and the selection of other groups stay.
        """
        if not self._grouped or self._expand_all or key not in self._group_mods:
            return
        header_row = next(
            (i for i, r in enumerate(self._rows)
             if isinstance(r, GroupHeader) and r.key == key),
            None,
        )
        if header_row is None:
            return
        mods = self._group_mods[key]
        collapsing = key not in self._collapsed
        first, last = header_row + 1, header_row + len(mods)
        if collapsing:
            self.beginRemoveRows(QModelIndex(), first, last)
            self._collapsed.add(key)
            del self._rows[first:last + 1]
            self.endRemoveRows()
        else:
            self.beginInsertRows(QModelIndex(), first, last)
            self._collapsed.discard(key)
            self._rows[first:first] = mods
            self.endInsertRows()
        old = self._rows[header_row]
        assert isinstance(old, GroupHeader)
        self._rows[header_row] = GroupHeader(old.key, old.label, old.count, collapsing)
        idx = self.index(header_row)
        self.dataChanged.emit(idx, idx)

    def _rebuild_rows(self) -> None:
        self._group_mods = {}
        if not self._grouped:
            self._rows = list(self._mods)
            return
        buckets: dict[str, list[Mod]] = {g.key: [] for g in GROUPS}
        for mod in self._mods:
            buckets[group_for_mod(mod).key].append(mod)
        rows: list[Mod | GroupHeader] = []
        for group in GROUPS:
            mods = sorted(
                buckets[group.key],
                key=lambda m: ((m.title or m.filename).casefold(), m.filename.casefold()),
            )
            if not mods:
                continue
            self._group_mods[group.key] = mods
            collapsed = group.key in self._collapsed and not self._expand_all
            rows.append(GroupHeader(group.key, group.label, len(mods), collapsed))
            if not collapsed:
                rows.extend(mods)
        self._rows = rows

    def set_update_info(self, updates: dict[str, UpdateInfo]) -> None:
        """Replace the Modhub lookup results used to mark mods with an update."""
        self._updates = dict(updates)
        if self._rows:
            self.dataChanged.emit(
                self.index(0), self.index(len(self._rows) - 1),
                [_UPDATE_ROLE, Qt.ItemDataRole.ToolTipRole],
            )

    def update_for(self, mod: Mod) -> UpdateInfo | None:
        """Modhub info for `mod`, if the Modhub has a newer version of it."""
        info = self._updates.get(mod.filename)
        return info if info is not None and info.has_update else None

    def set_highlighted(self, filenames: set[str]) -> None:
        """Mark filenames as newly added (shown with coloured background)."""
        self._highlighted = set(filenames)
        self.layoutChanged.emit()

    # ── QAbstractListModel overrides ──────────────────────────────────────────

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: B008
        return 0 if parent.isValid() else len(self._rows)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._rows)):
            return None
        row = self._rows[index.row()]
        if isinstance(row, GroupHeader):
            if role == Qt.ItemDataRole.DisplayRole:
                return f"{row.label} ({row.count})"
            if role == _GROUP_ROLE:
                return row
            return None
        mod = row
        match role:
            case Qt.ItemDataRole.DisplayRole:
                return mod.title or mod.filename
            case Qt.ItemDataRole.UserRole:
                return mod
            case Qt.ItemDataRole.DecorationRole:
                return self._cached_pixmap(mod)
            case Qt.ItemDataRole.ToolTipRole:
                if mod.has_invalid_name:
                    return (
                        "Ungültiger Dateiname – der Farming Simulator lehnt diesen Mod "
                        "beim Laden ab (\"Invalid mod name\"). Erlaubt sind nur "
                        "Buchstaben, Ziffern und Unterstrich (_); das erste Zeichen "
                        "darf keine Ziffer sein."
                    )
                lines = []
                if mod.is_map:
                    lines.append("Karte (Map-Mod) – enthält <maps> in modDesc.xml")
                update = self.update_for(mod)
                if update is not None:
                    lines.append(
                        f"Update verfügbar: {update.local_version} → {update.remote_version} "
                        "(Rechtsklick → Modhub-Seite öffnen)"
                    )
                return "\n".join(lines) or None
        if role == _HIGHLIGHT_ROLE:
            return mod.filename in self._highlighted
        if role == _ICON_PENDING_ROLE:
            return mod.filename in self._icon_pending
        if role == _UPDATE_ROLE:
            return self.update_for(mod)
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        base = super().flags(index)
        if index.isValid():
            if self.header_at(index) is not None:
                return base & ~Qt.ItemFlag.ItemIsDragEnabled   # selectable, not draggable
            return base | Qt.ItemFlag.ItemIsDragEnabled
        return base | Qt.ItemFlag.ItemIsDropEnabled

    # ── drag-and-drop ─────────────────────────────────────────────────────────

    def supportedDragActions(self) -> Qt.DropAction:
        return Qt.DropAction.MoveAction

    def supportedDropActions(self) -> Qt.DropAction:
        return Qt.DropAction.MoveAction

    def mimeTypes(self) -> list[str]:
        return [_MIME_TYPE]

    def mimeData(self, indexes: list[QModelIndex]) -> QMimeData:
        mime = QMimeData()
        filenames = [m.filename for m in map(self.mod_at, indexes) if m is not None]
        mime.setData(_MIME_TYPE, QByteArray("\n".join(filenames).encode()))
        return mime

    def dropMimeData(
        self,
        data: QMimeData,
        action: Qt.DropAction,
        row: int,
        column: int,
        parent: QModelIndex,
    ) -> bool:
        if not data.hasFormat(_MIME_TYPE):
            return False
        raw = bytes(data.data(_MIME_TYPE)).decode()
        filenames = [f for f in raw.split("\n") if f]
        if filenames:
            self.mods_dropped.emit(filenames)
        return True

    # ── private helpers ────────────────────────────────────────────────────────

    def _cached_pixmap(self, mod: Mod) -> QPixmap | None:
        """The mod's icon if already loaded; otherwise None, and the load is
        started in the background (the row repaints when it arrives)."""
        if mod.filename in self._icon_cache:
            return self._icon_cache[mod.filename]
        if self._collection_dir is not None and mod.filename not in self._icon_pending:
            self._icon_pending.add(mod.filename)
            self._icon_pool.start(_IconTask(mod, self._collection_dir, self._icon_signals))
        return None

    def _on_icon_loaded(self, collection_dir: str, filename: str, image: object) -> None:
        if self._collection_dir is None or str(self._collection_dir) != collection_dir:
            return    # stale: the collection folder changed while this was loading
        if filename not in self._icon_pending:
            return
        self._icon_pending.discard(filename)
        self._icon_cache[filename] = (
            QPixmap.fromImage(image) if isinstance(image, QImage) and not image.isNull() else None
        )
        for row, item in enumerate(self._rows):
            if isinstance(item, Mod) and item.filename == filename:
                idx = self.index(row)
                self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole, _ICON_PENDING_ROLE])


# ── delegate ──────────────────────────────────────────────────────────────────

class ModDelegate(QStyledItemDelegate):
    """Renders each mod row as: [64×64 icon] [title bold] [author] [version] [filename]."""

    _TITLE_FONT: QFont | None = None
    _META_FONT: QFont | None = None

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        if index.data(_GROUP_ROLE) is not None:
            title_h = QFontMetrics(self._title_font(option)).height()
            return QSize(option.rect.width(), title_h + _HEADER_VPAD)
        _, _, _, _, row_height = self._layout_metrics(option)
        return QSize(option.rect.width(), row_height)

    def _paint_header(
        self, painter: QPainter, option: QStyleOptionViewItem, header: GroupHeader
    ) -> None:
        r = option.rect
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        if selected:
            painter.fillRect(r, option.palette.highlight())
            painter.setPen(option.palette.highlightedText().color())
        else:
            painter.fillRect(r, option.palette.mid())
            painter.setPen(option.palette.windowText().color())
        painter.setFont(self._title_font(option))
        arrow = "▸" if header.collapsed else "▾"
        text_rect = r.adjusted(_PADDING * 2, 0, -_PADDING, 0)
        painter.drawText(
            text_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            f"{arrow}  {header.label} ({header.count})",
        )

    @classmethod
    def _layout_metrics(
        cls, option: QStyleOptionViewItem
    ) -> tuple[QFontMetrics, QFontMetrics, int, int, int]:
        """Shared font-metrics/row-height math, used by both sizeHint() and paint()
        so the two never drift apart.

        Returns (fm_title, fm_meta, title_h, meta_h, row_height).
        """
        fm_title = QFontMetrics(cls._title_font(option))
        fm_meta = QFontMetrics(cls._meta_font(option))
        title_h = fm_title.height()
        meta_h = fm_meta.height()
        # title + author + version + filename, stacked
        block_h = title_h + meta_h * 3
        row_height = max(_ICON_SIZE + _ROW_VPAD, block_h + _ROW_VPAD)
        return fm_title, fm_meta, title_h, meta_h, row_height

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex,
    ) -> None:
        painter.save()

        header: GroupHeader | None = index.data(_GROUP_ROLE)
        if header is not None:
            self._paint_header(painter, option, header)
            painter.restore()
            return

        mod: Mod | None = index.data(Qt.ItemDataRole.UserRole)

        # Selection / invalid-name / new-mod / map-mod / hover background, in
        # that priority: selection always wins; an invalid filename is a real
        # problem the user needs to fix, so it outranks the merely-transient
        # "just collected" highlight and the permanent "this is a map"
        # marker; map mods still stand out against plain/hovered rows the
        # rest of the time.
        is_new = bool(index.data(_HIGHLIGHT_ROLE))
        is_map = bool(mod is not None and mod.is_map)
        is_invalid_name = bool(mod is not None and mod.has_invalid_name)
        if option.state & QStyle.StateFlag.State_Selected:
            painter.fillRect(option.rect, option.palette.highlight())
        elif is_invalid_name:
            painter.fillRect(option.rect, _INVALID_NAME_COLOR)
        elif is_new:
            painter.fillRect(option.rect, _NEW_MOD_COLOR)
        elif is_map:
            painter.fillRect(option.rect, _MAP_MOD_COLOR)
        elif option.state & QStyle.StateFlag.State_MouseOver:
            painter.fillRect(option.rect, option.palette.alternateBase())

        if mod is None:
            painter.restore()
            return

        r = option.rect
        top = r.top() + (r.height() - _ICON_SIZE) // 2   # vertically centered

        # ── icon ──────────────────────────────────────────────────────────────
        pixmap: QPixmap | None = index.data(Qt.ItemDataRole.DecorationRole)
        icon_rect = QRect(r.left() + _PADDING, top, _ICON_SIZE, _ICON_SIZE)

        if pixmap is not None:
            # Center within the icon_rect in case the scaled pixmap is smaller
            px_x = icon_rect.left() + (icon_rect.width() - pixmap.width()) // 2
            px_y = icon_rect.top() + (icon_rect.height() - pixmap.height()) // 2
            painter.drawPixmap(px_x, px_y, pixmap)
        else:
            # Placeholder: grey box, with "N/A" only once we know there is no icon
            painter.fillRect(icon_rect, QColor(200, 200, 200))
            if not index.data(_ICON_PENDING_ROLE):
                painter.setPen(QColor(120, 120, 120))
                painter.drawText(icon_rect, Qt.AlignmentFlag.AlignCenter, "N/A")

        # ── text column ───────────────────────────────────────────────────────
        text_left = r.left() + _TEXT_LEFT
        text_width = r.width() - _TEXT_LEFT - _PADDING

        # Chosen text color (invert on selection)
        if option.state & QStyle.StateFlag.State_Selected:
            painter.setPen(option.palette.highlightedText().color())
        else:
            painter.setPen(option.palette.text().color())

        title_font = self._title_font(option)
        meta_font = self._meta_font(option)
        fm_title, fm_meta, title_h, meta_h, _ = self._layout_metrics(option)

        # Vertical layout: title / author / version / filename, packed together
        block_h = title_h + meta_h * 3
        text_top = r.top() + (r.height() - block_h) // 2

        title_rect = QRect(text_left, text_top, text_width, title_h)
        author_rect = QRect(text_left, text_top + title_h, text_width, meta_h)
        version_rect = QRect(text_left, text_top + title_h + meta_h, text_width, meta_h)
        filename_rect = QRect(text_left, text_top + title_h + meta_h * 2, text_width, meta_h)

        painter.setFont(title_font)
        painter.drawText(
            title_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            fm_title.elidedText(mod.title or mod.filename, Qt.TextElideMode.ElideRight, text_width),
        )

        if option.state & QStyle.StateFlag.State_Selected:
            painter.setPen(option.palette.highlightedText().color())
        else:
            painter.setPen(QColor(100, 100, 100))

        painter.setFont(meta_font)
        if mod.author:
            painter.drawText(
                author_rect,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                fm_meta.elidedText(mod.author, Qt.TextElideMode.ElideRight, text_width),
            )
        if mod.version:
            painter.drawText(
                version_rect,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                mod.version,
            )
        update: UpdateInfo | None = index.data(_UPDATE_ROLE)
        if update is not None:
            # "1.0.0.0  →  1.1.0.0  (Update)" – the new version in the accent colour.
            offset = fm_meta.horizontalAdvance(mod.version + "   ") if mod.version else 0
            marker_rect = version_rect.adjusted(offset, 0, 0, 0)
            if not (option.state & QStyle.StateFlag.State_Selected):
                painter.setPen(_UPDATE_COLOR)
            painter.drawText(
                marker_rect,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                fm_meta.elidedText(
                    f"→ {update.remote_version}  (Update)", Qt.TextElideMode.ElideRight,
                    max(marker_rect.width(), 0),
                ),
            )
            # restore the grey meta colour for the filename line below
            painter.setPen(
                option.palette.highlightedText().color()
                if option.state & QStyle.StateFlag.State_Selected else QColor(100, 100, 100)
            )
        painter.drawText(
            filename_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            fm_meta.elidedText(mod.filename, Qt.TextElideMode.ElideRight, text_width),
        )

        painter.restore()

    # ── font helpers ──────────────────────────────────────────────────────────

    @classmethod
    def _title_font(cls, option: QStyleOptionViewItem) -> QFont:
        if cls._TITLE_FONT is None:
            f = QFont(option.font)
            f.setBold(True)
            cls._TITLE_FONT = f
        return cls._TITLE_FONT

    @classmethod
    def _meta_font(cls, option: QStyleOptionViewItem) -> QFont:
        if cls._META_FONT is None:
            f = QFont(option.font)
            f.setPointSize(max(f.pointSize() - 1, 7))
            cls._META_FONT = f
        return cls._META_FONT


# ── view ──────────────────────────────────────────────────────────────────────

class ModListWidget(QListView):
    """QListView preconfigured for mod display with drag-and-drop.

    The widget owns the full mod list internally.  A text filter can be
    applied via set_filter(); only mods whose filename, title, or author
    contain the filter string (case-insensitive) are then shown.  The
    underlying model always reflects the *filtered* view; the complete list
    is kept in _all_mods so that set_filter() can re-apply at any time.

    With set_grouped(True) the mods are shown under one collapsible header
    per category group (click a header, or press Space/Enter/←/→ on it, to
    collapse/expand). While a filter is active every group is shown expanded.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._model = ModListModel(self)
        self.setModel(self._model)
        self.setItemDelegate(ModDelegate(self))

        self.setSelectionMode(QListView.SelectionMode.ExtendedSelection)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QListView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setUniformItemSizes(True)
        self.setSpacing(1)

        self._all_mods: list[Mod] = []
        self._filter_text: str = ""
        self._grouped = False
        self.clicked.connect(self._on_clicked)
        # Qt reports the second of two quick clicks as a double-click and then
        # emits no clicked() for it - without this a header ignores it.
        self.doubleClicked.connect(self._on_clicked)

    # ── convenience passthrough ───────────────────────────────────────────────

    @property
    def list_model(self) -> ModListModel:
        return self._model

    def set_collection_dir(self, path: Path | None) -> None:
        self._model.set_collection_dir(path)

    def set_mods(self, mods: list[Mod]) -> None:
        self._all_mods = list(mods)
        self._apply_filter()

    def set_update_info(self, updates: dict[str, UpdateInfo]) -> None:
        """Mark mods the Modhub has a newer version of (filename -> lookup result)."""
        self._model.set_update_info(updates)

    def set_grouped(self, grouped: bool) -> None:
        """Switch between the flat list and the grouped, collapsible view."""
        self._grouped = grouped
        self._apply_filter()

    @property
    def grouped(self) -> bool:
        return self._grouped

    def set_filter(self, text: str) -> None:
        """Show only mods matching *text* in filename, title, or author."""
        self._filter_text = text
        self._apply_filter()

    def selected_mods(self) -> list[Mod]:
        mods = []
        for index in self.selectedIndexes():
            mod = self._model.mod_at(index)
            if mod is not None:
                mods.append(mod)
        return mods

    # ── private ───────────────────────────────────────────────────────────────

    def _apply_filter(self) -> None:
        # Header rows have different heights than mod rows, which a view
        # with uniform item sizes would flatten.
        self.setUniformItemSizes(not self._grouped)
        if not self._filter_text:
            self._model.set_mods(self._all_mods, grouped=self._grouped)
            return
        lower = self._filter_text.lower()
        filtered = [
            m for m in self._all_mods
            if lower in m.filename.lower()
            or lower in (m.title or "").lower()
            or lower in (m.author or "").lower()
        ]
        self._model.set_mods(filtered, grouped=self._grouped, expand_all=True)

    def _on_clicked(self, index: QModelIndex) -> None:
        header = self._model.header_at(index)
        if header is not None:
            self._model.toggle_group(header.key)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        header = self._model.header_at(self.currentIndex())
        if header is not None:
            key = event.key()
            toggles = {Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter}
            if key in toggles or (key == Qt.Key.Key_Left and not header.collapsed) \
                    or (key == Qt.Key.Key_Right and header.collapsed):
                self._model.toggle_group(header.key)
                return
        super().keyPressEvent(event)
