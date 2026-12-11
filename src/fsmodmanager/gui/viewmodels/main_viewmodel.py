"""MainViewModel – single source of truth for the GUI.

Signals/Slots contract (enforced here, never broken by widgets):
  • Widgets NEVER call Core services directly.
  • Widgets call ViewModel methods (slots).
  • ViewModel emits signals when state changes.
  • Widgets connect to signals and update themselves.

Dependency injection via __init__ keeps everything testable without a display.
"""
from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, Signal

log = logging.getLogger(__name__)

from fsmodmanager.core.model.configuration import Configuration
from fsmodmanager.core.model.game_profile import GameProfile
from fsmodmanager.core.model.mod import Mod, is_valid_mod_name, sanitize_mod_name
from fsmodmanager.core.model.settings import Settings
from fsmodmanager.core.model.update_info import UpdateInfo
from fsmodmanager.core.parser.mod_parser import ModParseError, parse_mod
from fsmodmanager.core.parser.savegame_parser import SavegameParseError, parse_savegame
from fsmodmanager.core.service.collection_service import (
    CollectionService,
    ConflictResolution,
    MoveConflict,
)
from fsmodmanager.core.service.config_service import (
    ConfigAlreadyExistsError,
    ConfigNotFoundError,
    ConfigService,
)
from fsmodmanager.core.service.export_service import ExportError, ExportService
from fsmodmanager.core.service.folder_move_service import FolderMoveService
from fsmodmanager.core.service.link_service import LinkError, LinkService
from fsmodmanager.core.service.mod_rename_service import ModRenameService
from fsmodmanager.core.service.settings_service import SettingsService
from fsmodmanager.core.service.update_check_service import ModhubError, UpdateCheckService


class MainViewModel(QObject):
    """Holds all GUI-visible state and wraps every Core operation.

    Signals
    -------
    available_mods_changed(list[Mod])
        Emitted when the left-column mod list changes.
    selected_mods_changed(list[Mod])
        Emitted when the right-column mod list changes.
    config_names_changed(list[str])
        Emitted when the set of saved configurations changes.
    active_config_changed(str)
        Emitted when the active configuration name changes.
    profiles_changed(list[str])
        Emitted when the set of game profiles changes.
    active_profile_changed(str)
        Emitted when a different game profile becomes active.
    new_mods_detected(list[str])
        Emitted after collect(); filenames of newly moved mods (for highlighting).
    conflicts_detected(list)
        Emitted when collect() finds filename collisions.
        GUI must call resolve_conflict() for each item.
    status_changed(str)
        Short status text for display in the main window.
    error_occurred(str)
        User-facing error message; GUI shows a dialog.
    warning_occurred(str)
        User-facing warning message; GUI shows a warning dialog.
    update_results_changed(dict)
        filename -> UpdateInfo for every mod of the collection; emitted from
        the cache on initialize() and again when an update check finishes.
    update_check_running_changed(bool)
        An update check started (True) or ended (False).
    """

    available_mods_changed = Signal(list)   # list[Mod]
    selected_mods_changed = Signal(list)    # list[Mod]
    config_names_changed = Signal(list)     # list[str]
    active_config_changed = Signal(str)
    profiles_changed = Signal(list)         # list[str]
    active_profile_changed = Signal(str)
    new_mods_detected = Signal(list)        # list[str]
    conflicts_detected = Signal(list)       # list[MoveConflict]
    status_changed = Signal(str)
    error_occurred = Signal(str)
    warning_occurred = Signal(str)
    update_results_changed = Signal(dict)   # dict[str, UpdateInfo]
    update_check_running_changed = Signal(bool)

    # Worker thread -> GUI thread hand-over (emitting a signal from a Python
    # thread delivers it queued to the receiver's thread).
    _update_progress = Signal(int, int)
    _update_finished = Signal(object, str)   # dict[str, UpdateInfo] | None, error text

    def __init__(
        self,
        settings_service: SettingsService,
        config_service: ConfigService,
        link_service: LinkService,
        collection_service: CollectionService,
        folder_move_service: FolderMoveService | None = None,
        export_service: ExportService | None = None,
        mod_rename_service: ModRenameService | None = None,
        update_check_service: UpdateCheckService | None = None,
        configs_dir_factory: Callable[[Settings], Path] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings_svc = settings_service
        self._config_svc = config_service
        self._configs_dir_factory = configs_dir_factory
        self._link_svc = link_service
        self._collection_svc = collection_service
        self._folder_move_svc = folder_move_service or FolderMoveService()
        self._export_svc = export_service or ExportService()
        self._rename_svc = mod_rename_service or ModRenameService()
        # None = update checking is not available (no network code is reachable).
        self._update_svc = update_check_service
        self._update_results: dict[str, UpdateInfo] = {}
        self._update_cancel: threading.Event | None = None
        self._update_game: str | None = None   # Modhub title the running check was started for
        self._update_progress.connect(self._on_update_progress)
        self._update_finished.connect(self._on_update_finished)

        self._settings: Settings | None = None
        self._available_mods: list[Mod] = []
        self._selected_mods: list[Mod] = []
        self._active_config_name: str = ""

    # ------------------------------------------------------------------
    # Read-only state (copies so callers can't mutate internals)
    # ------------------------------------------------------------------

    @property
    def settings(self) -> Settings | None:
        return self._settings

    @property
    def available_mods(self) -> list[Mod]:
        return list(self._available_mods)

    @property
    def selected_mods(self) -> list[Mod]:
        return list(self._selected_mods)

    @property
    def active_config_name(self) -> str:
        return self._active_config_name

    # ------------------------------------------------------------------
    # Initialisation (called once at startup)
    # ------------------------------------------------------------------

    def initialize(self, ask_for_path: Callable[[], str] | None = None) -> None:
        """Load settings, collect new mods, scan collection.

        The previously active configuration is deliberately *not*
        auto-selected here: showing a pre-filled config name with a full
        "selected" list right after startup falsely suggests those mods are
        already active, even though activate_config() has not run this
        session.
        """
        self._settings = self._settings_svc.load(ask_for_path)
        log.info("Settings loaded: source=%s  collection=%s  savegames=%s",
                 self._settings.source_mod_folder,
                 self._settings.mod_collection_folder,
                 self._settings.savegame_path)

        # If a factory was supplied (main.py use-case), realign the ConfigService
        # to the path that was actually resolved after ask_for_path ran.
        if self._configs_dir_factory is not None:
            configs_dir = self._configs_dir_factory(self._settings)
            log.info("ConfigService path updated to: %s", configs_dir)
            self._config_svc = ConfigService(configs_dir=configs_dir)

        self._collect_new_mods()
        self._load_mods_from_collection()
        self._publish_cached_updates()

    # ------------------------------------------------------------------
    # Update check (Modhub)
    # ------------------------------------------------------------------

    @property
    def update_results(self) -> dict[str, UpdateInfo]:
        return dict(self._update_results)

    @property
    def update_check_running(self) -> bool:
        return self._update_cancel is not None

    def _modhub_game(self) -> str | None:
        """Modhub title of the active profile, None if it isn't supported."""
        if self._settings is None:
            return None
        return self._settings.active_game_profile.modhub_title

    @property
    def can_check_updates(self) -> bool:
        return self._update_svc is not None and self._modhub_game() is not None

    def _publish_cached_updates(self) -> None:
        """Show what earlier checks found - no network involved."""
        game = self._modhub_game()
        if self._update_svc is None or game is None:
            self._update_results = {}
        else:
            self._update_results = self._update_svc.cached_results(
                self._available_mods + self._selected_mods, game
            )
        self.update_results_changed.emit(dict(self._update_results))

    def check_for_updates(self) -> None:
        """Ask the Modhub about every mod in the collection, in the background."""
        if self._update_svc is None or self.update_check_running:
            return
        game = self._modhub_game()
        if game is None:
            self.warning_occurred.emit(
                "Die Update-Prüfung unterstützt nur den Farming Simulator 25. "
                "Die aktive Spielversion wird nicht erkannt oder nicht unterstützt."
            )
            return
        mods = self._available_mods + self._selected_mods
        if not mods:
            self.status_changed.emit("Keine Mods zum Prüfen vorhanden")
            return

        cancel = threading.Event()
        self._update_cancel = cancel
        self._update_game = game
        service = self._update_svc
        self.update_check_running_changed.emit(True)
        self.status_changed.emit(f"Update-Prüfung: 0/{len(mods)}")

        def work() -> None:
            try:
                results = service.check(
                    mods, game,
                    progress=self._update_progress.emit,
                    should_cancel=cancel.is_set,
                )
                self._update_finished.emit(results, "")
            except ModhubError as exc:
                # What was learned before the failure is cached; show it.
                self._update_finished.emit(service.cached_results(mods, game), str(exc))
            except Exception as exc:  # noqa: BLE001 - never leave the UI waiting
                log.exception("Update check crashed")
                self._update_finished.emit(None, f"Update-Prüfung fehlgeschlagen: {exc}")

        # Daemon: a check still waiting on the network must not keep the app
        # from exiting.
        threading.Thread(target=work, name="modhub-update-check", daemon=True).start()

    def cancel_update_check(self) -> None:
        if self._update_cancel is not None:
            self._update_cancel.set()

    def _on_update_progress(self, done: int, total: int) -> None:
        if self.update_check_running:
            self.status_changed.emit(f"Update-Prüfung: {done}/{total}")

    def _on_update_finished(self, results: object, error: str) -> None:
        cancelled = self._update_cancel is not None and self._update_cancel.is_set()
        game = self._update_game
        self._update_cancel = None
        self._update_game = None
        self.update_check_running_changed.emit(False)

        if error:
            self.error_occurred.emit(error)
        # The profile may have been switched while the check ran.
        if isinstance(results, dict) and game == self._modhub_game():
            self._update_results = results
            self.update_results_changed.emit(dict(results))
            updates = sum(1 for r in results.values() if r.has_update)
            if not error:
                prefix = "Update-Prüfung abgebrochen" if cancelled else "Update-Prüfung abgeschlossen"
                self.status_changed.emit(
                    f"{prefix}: {updates} Update(s) verfügbar" if updates
                    else f"{prefix}: alle gefundenen Mods sind aktuell"
                )

    # ------------------------------------------------------------------
    # Configuration management
    # ------------------------------------------------------------------

    def select_config(self, name: str) -> None:
        """Load config and split mods into available / selected."""
        # Return all currently selected mods to available first
        self._available_mods.extend(self._selected_mods)
        self._selected_mods = []

        if not self._config_svc.exists(name):
            self._set_active_config("")
            self._emit_mod_lists()
            return

        config = self._config_svc.load(name)
        selected_filenames = set(config.mod_filenames)

        remaining: list[Mod] = []
        moved: list[Mod] = []
        for mod in self._available_mods:
            (moved if mod.filename in selected_filenames else remaining).append(mod)

        self._available_mods = remaining
        self._selected_mods = moved
        bounced_maps = self._enforce_single_active_map()
        self._set_active_config(name)
        self._emit_mod_lists()
        self._warn_about_bounced_maps(bounced_maps)

        # Warn about mods that are in the config but no longer in the collection
        moved_filenames = {m.filename for m in moved}
        missing = [fn for fn in config.mod_filenames if fn not in moved_filenames]
        if missing:
            lines = "\n".join(f"  • {fn}" for fn in missing[:10])
            if len(missing) > 10:
                lines += f"\n  … und {len(missing) - 10} weitere"
            self.warning_occurred.emit(
                f"Folgende Mods sind nicht mehr in der Sammlung vorhanden:\n{lines}"
            )

    def save_config(self) -> None:
        """Persist the current selection under the active config name."""
        if not self._active_config_name:
            return
        config = Configuration(
            name=self._active_config_name,
            mod_filenames=[m.filename for m in self._selected_mods],
        )
        self._config_svc.save(config)
        self.status_changed.emit("Gespeichert")

    def reload(self) -> None:
        """Re-scan the collection and re-apply the active config."""
        self._load_mods_from_collection()
        if self._active_config_name:
            self.select_config(self._active_config_name)
        self.config_names_changed.emit(self._config_svc.list_names())
        self.status_changed.emit("Neu geladen")

    def activate_config(self) -> None:
        """Create symlinks in source_dir for the current selection."""
        if self._settings is None:
            return
        # Safety net: _selected_mods should never hold more than one map
        # (every mutation path enforces that below), but activation is
        # irreversible enough (symlinks replace whatever was there) that
        # it's worth refusing outright if that invariant is ever violated,
        # rather than silently symlinking every map in.
        maps = [m for m in self._selected_mods if m.is_map]
        if len(maps) > 1:
            names = ", ".join(f"'{m.title or m.filename}'" for m in maps)
            self.error_occurred.emit(
                f"Es sind mehrere Karten in der Auswahl ({names}). "
                "Es darf immer nur eine Karte gleichzeitig aktiviert werden."
            )
            return
        filenames = [m.filename for m in self._selected_mods]
        source = Path(self._settings.source_mod_folder)
        collection = Path(self._settings.mod_collection_folder)
        try:
            self._link_svc.activate(filenames, source, collection)
        except LinkError as exc:
            self.error_occurred.emit(str(exc))
            return
        if self._settings and self._active_config_name:
            self._settings.active_modpack = self._active_config_name
            self._settings_svc.save(self._settings)
        self.status_changed.emit(f"{self._active_config_name} aktiv")

    def create_config(self, name: str) -> None:
        """Create a new empty configuration and select it."""
        config = Configuration(name=name, mod_filenames=[])
        self._config_svc.save(config)
        self._set_active_config(name)
        self.config_names_changed.emit(self._config_svc.list_names())

    def delete_config(self, name: str) -> None:
        try:
            self._config_svc.delete(name)
        except ConfigNotFoundError as exc:
            self.error_occurred.emit(str(exc))
            return
        if self._active_config_name == name:
            self._set_active_config("")
        self.config_names_changed.emit(self._config_svc.list_names())
        self.status_changed.emit(f"Konfiguration '{name}' gelöscht")

    def copy_config(self, source_name: str, target_name: str) -> None:
        try:
            self._config_svc.copy(source_name, target_name)
        except (ConfigNotFoundError, ConfigAlreadyExistsError) as exc:
            self.error_occurred.emit(str(exc))
            return
        self.config_names_changed.emit(self._config_svc.list_names())
        self.status_changed.emit(f"'{source_name}' kopiert nach '{target_name}'")

    def rename_config(self, old_name: str, new_name: str) -> None:
        try:
            self._config_svc.rename(old_name, new_name)
        except (ConfigNotFoundError, ConfigAlreadyExistsError) as exc:
            self.error_occurred.emit(str(exc))
            return
        if self._active_config_name == old_name:
            self._set_active_config(new_name)
        self.config_names_changed.emit(self._config_svc.list_names())

    def assign_mods_to_configs(self, assignments: dict[str, list[str]]) -> None:
        """Add mod filenames to saved configurations, many-to-many.

        `assignments` maps a configuration name to the filenames that should
        be added to it; the same filename may appear under several configs
        and a config may receive several filenames. Filenames a config
        already lists are skipped, so re-applying an assignment is a no-op.
        Unknown config names are ignored rather than created - the caller
        offers a list of existing configs to choose from.

        Used by the "neue Mods gefunden" dialog after startup's collect().
        """
        map_filenames = {
            m.filename for m in self._available_mods + self._selected_mods if m.is_map
        }
        changed_configs: list[str] = []
        rejected_maps: list[tuple[str, str]] = []
        for name, filenames in assignments.items():
            if not filenames or not self._config_svc.exists(name):
                log.warning("Skipping assignment to unknown config %r", name)
                continue
            config = self._config_svc.load(name)
            existing = set(config.mod_filenames)
            # A config must never end up with two maps - "alle neuen Mods zu
            # allen Konfigurationen" would otherwise quietly put a new map
            # into every single one, only for select_config() to bounce it
            # again later. Refuse it here and say so instead.
            has_map = bool(existing & map_filenames)
            added: list[str] = []
            for fn in filenames:
                if fn in existing:
                    continue
                if fn in map_filenames:
                    if has_map:
                        rejected_maps.append((fn, name))
                        continue
                    has_map = True
                added.append(fn)
            if not added:
                continue
            self._config_svc.save(
                Configuration(name=name, mod_filenames=[*config.mod_filenames, *added])
            )
            changed_configs.append(name)
            log.info("Added %d mod(s) to config %r", len(added), name)

        self._warn_about_rejected_maps(rejected_maps)

        if not changed_configs:
            self.status_changed.emit("Keine Zuordnung vorgenommen")
            return

        # Reload the active config so its column reflects what was just
        # written to disk (no-op if the active one wasn't among them).
        if self._active_config_name in changed_configs:
            self.select_config(self._active_config_name)

        self.status_changed.emit(
            f"Neue Mods zu {len(changed_configs)} Konfiguration(en) hinzugefügt"
        )

    # ------------------------------------------------------------------
    # Mod list manipulation
    # ------------------------------------------------------------------

    def move_to_selected(self, mods: list[Mod]) -> None:
        to_move = set(id(m) for m in mods)
        self._available_mods = [m for m in self._available_mods if id(m) not in to_move]
        self._selected_mods.extend(mods)
        bounced = self._enforce_single_active_map()
        self._emit_mod_lists()
        self._warn_about_bounced_maps(bounced)

    def move_to_available(self, mods: list[Mod]) -> None:
        to_move = set(id(m) for m in mods)
        self._selected_mods = [m for m in self._selected_mods if id(m) not in to_move]
        self._available_mods.extend(mods)
        self._emit_mod_lists()

    def move_all_to_selected(self) -> None:
        self._selected_mods.extend(self._available_mods)
        self._available_mods = []
        bounced = self._enforce_single_active_map()
        self._emit_mod_lists()
        self._warn_about_bounced_maps(bounced)

    def move_all_to_available(self) -> None:
        self._available_mods.extend(self._selected_mods)
        self._selected_mods = []
        self._emit_mod_lists()

    # ------------------------------------------------------------------
    # Savegame import
    # ------------------------------------------------------------------

    def import_savegame(self, xml_path: Path) -> None:
        """Parse savegame XML, save as config, select it."""
        try:
            config = parse_savegame(xml_path)
        except SavegameParseError as exc:
            self.error_occurred.emit(str(exc))
            return
        self._config_svc.save(config)
        self.config_names_changed.emit(self._config_svc.list_names())
        self.select_config(config.name)
        self.status_changed.emit(f"Savegame '{config.name}' geladen")

    def import_all_savegames(self) -> None:
        """Import every savegame\\d+ folder as a config (first-start flow)."""
        import re as _re
        if self._settings is None:
            return
        savegame_base = Path(self._settings.savegame_path)
        if not savegame_base.is_dir():
            return
        imported = 0
        for d in sorted(savegame_base.iterdir()):
            if not (d.is_dir() and _re.fullmatch(r"savegame\d+", d.name)):
                continue
            xml_path = d / "careerSavegame.xml"
            if not xml_path.exists():
                continue
            try:
                config = parse_savegame(xml_path)
                self._config_svc.save(config)
                imported += 1
            except SavegameParseError as exc:
                log.warning("Skipping savegame %s: %s", d.name, exc)
        if imported:
            self.config_names_changed.emit(self._config_svc.list_names())
            self.status_changed.emit(f"{imported} Savegame(s) importiert")

    # ------------------------------------------------------------------
    # Export (new feature, no Java equivalent)
    # ------------------------------------------------------------------

    def export_selected_mods(self, target_path: Path) -> None:
        """Bundle every mod currently in the "selected" column into one ZIP
        at target_path, so the whole set can be shared as a single file.

        Operates on the current in-memory selection – it does not require
        the selection to match a saved configuration.
        """
        if self._settings is None:
            return
        if not self._selected_mods:
            self.warning_occurred.emit("Es sind keine Mods in der Auswahl zum Exportieren.")
            return

        collection = Path(self._settings.mod_collection_folder)
        filenames = [m.filename for m in self._selected_mods]
        try:
            result = self._export_svc.export(filenames, collection, target_path)
        except ExportError as exc:
            self.error_occurred.emit(str(exc))
            return

        if result.missing:
            lines = "\n".join(f"  • {fn}" for fn in result.missing)
            self.warning_occurred.emit(
                f"{len(result.missing)} Mod(s) wurden im Sammelordner nicht "
                f"gefunden und daher nicht mit exportiert:\n{lines}"
            )
        self.status_changed.emit(
            f"{len(result.exported)} Mod(s) exportiert nach {result.target_path.name}"
        )

    # ------------------------------------------------------------------
    # Game profiles (several FS installations side by side)
    # ------------------------------------------------------------------

    @property
    def profile_names(self) -> list[str]:
        return self._settings.profile_names if self._settings else []

    @property
    def active_profile_name(self) -> str:
        return self._settings.active_profile if self._settings else ""

    def switch_profile(self, name: str) -> None:
        """Make another FS installation the active one.

        Persists the current profile's state, applies the new one and runs
        the full initialize() again - which re-points the ConfigService at
        the new collection folder, collects that installation's new mods and
        refills both mod lists. Symlinks already placed in the *previous*
        installation's mods folder are deliberately left alone: each game
        keeps whatever was last activated for it.
        """
        if self._settings is None or name == self._settings.active_profile:
            return
        if name not in self._settings.profile_names:
            self.error_occurred.emit(f"Unbekannte Spielversion: '{name}'")
            return

        # Fold anything the session changed (active_modpack, savegames_read)
        # back into the profile being left, before its fields are overwritten.
        self._settings.sync_active_profile()
        self._settings.apply_profile(name)
        self._settings_svc.save(self._settings)
        # The old config name belongs to the old collection folder - it must
        # not survive into a profile whose configs live somewhere else.
        self._set_active_config("")
        self.initialize()
        self.active_profile_changed.emit(name)
        self.config_names_changed.emit(self._config_svc.list_names())
        self.status_changed.emit(f"Spielversion '{name}' aktiv")
        self._warn_about_missing_profile_folders(self._settings.active_game_profile)

    def add_profile(self, profile: GameProfile) -> bool:
        """Add a new game profile (without switching to it). False on error."""
        if self._settings is None:
            return False
        error = self._validate_profile(profile)
        if error:
            self.error_occurred.emit(error)
            return False
        self._settings.profiles = [*self._settings.profiles, profile]
        self._settings_svc.save(self._settings)
        self.profiles_changed.emit(self._settings.profile_names)
        self.status_changed.emit(f"Spielversion '{profile.name}' angelegt")
        return True

    def update_active_profile(self, profile: GameProfile) -> bool:
        """Apply an edited name/paths to the currently active profile.

        savegames_read and active_modpack are kept from the stored profile -
        they are state, not something the edit form shows. Changing paths
        here only re-points the profile; it never moves files (that is what
        the settings dialog's folder-move prompt is for).
        """
        if self._settings is None:
            return False
        current = self._settings.active_game_profile
        error = self._validate_profile(profile, ignore_name=current.name)
        if error:
            self.error_occurred.emit(error)
            return False

        updated = GameProfile(
            name=profile.name,
            source_mod_folder=profile.source_mod_folder,
            mod_collection_folder=profile.mod_collection_folder,
            savegame_path=profile.savegame_path,
            savegames_read=current.savegames_read,
            active_modpack=current.active_modpack,
        )
        self._settings.profiles = [
            updated if p is current else p for p in self._settings.profiles
        ]
        self._settings.apply_profile(updated.name)
        self._settings_svc.save(self._settings)
        self.profiles_changed.emit(self._settings.profile_names)
        self.active_profile_changed.emit(updated.name)
        self.status_changed.emit(f"Spielversion '{updated.name}' geändert")
        return True

    def delete_profile(self, name: str) -> bool:
        """Remove a profile. Never touches any files on disk."""
        if self._settings is None:
            return False
        if name not in self._settings.profile_names:
            self.error_occurred.emit(f"Unbekannte Spielversion: '{name}'")
            return False
        if name == self._settings.active_profile:
            self.error_occurred.emit(
                f"'{name}' ist gerade aktiv und kann nicht gelöscht werden. "
                "Bitte zuerst auf eine andere Spielversion wechseln."
            )
            return False

        self._settings.profiles = [
            p for p in self._settings.profiles if p.name != name
        ]
        self._settings_svc.save(self._settings)
        self.profiles_changed.emit(self._settings.profile_names)
        self.status_changed.emit(f"Spielversion '{name}' gelöscht")
        return True

    def _validate_profile(
        self, profile: GameProfile, ignore_name: str | None = None
    ) -> str | None:
        """Return an error message if `profile` may not be stored, else None.

        Two profiles sharing a collection folder would silently share their
        configurations (they live next to it), and two sharing a mods folder
        would overwrite each other's symlinks - both look like data loss to
        the user, so they are refused up front.
        """
        assert self._settings is not None
        name = profile.name.strip()
        if not name:
            return "Der Name der Spielversion darf nicht leer sein."

        others = [
            p
            for p in self._settings.profiles
            if ignore_name is None or p.name != ignore_name
        ]
        if any(p.name.casefold() == name.casefold() for p in others):
            return f"Eine Spielversion mit dem Namen '{name}' existiert bereits."

        for other in others:
            if self._same_path(other.mod_collection_folder, profile.mod_collection_folder):
                return (
                    f"Der Sammelordner wird bereits von '{other.name}' benutzt. "
                    "Jede Spielversion braucht einen eigenen Sammelordner, sonst "
                    "teilen sich beide ihre Konfigurationen."
                )
            if self._same_path(other.source_mod_folder, profile.source_mod_folder):
                return (
                    f"Der Mod-Ordner wird bereits von '{other.name}' benutzt. "
                    "Jede Spielversion braucht einen eigenen Mod-Ordner."
                )
        return None

    @staticmethod
    def _same_path(a: str, b: str) -> bool:
        def norm(raw: str) -> str:
            return os.path.normcase(os.path.abspath(os.path.expanduser(raw)))

        return norm(a) == norm(b)

    def _warn_about_missing_profile_folders(self, profile: GameProfile) -> None:
        missing = [
            label
            for label, raw in (
                ("Mod-Ordner", profile.source_mod_folder),
                ("Sammelordner", profile.mod_collection_folder),
                ("Savegame-Pfad", profile.savegame_path),
            )
            if not Path(raw).is_dir()
        ]
        if missing:
            self.warning_occurred.emit(
                f"Für '{profile.name}' fehlen folgende Ordner: "
                f"{', '.join(missing)}.\nBitte in den Einstellungen prüfen."
            )

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    def save_settings(self, settings: Settings) -> None:
        self._settings = settings
        self._settings_svc.save(settings)

    def move_collection_folder(self, old_dir: Path, new_dir: Path) -> list[str]:
        """Physically move mod files into a newly chosen collection folder.

        Called by the GUI, after user confirmation, when the collection
        path changes in Settings. Returns filenames that failed to move.
        """
        failed = self._folder_move_svc.move_collection_folder(old_dir, new_dir)
        if failed:
            log.warning("Konnte %d Mod(s) nicht in den neuen Sammelordner verschieben: %s",
                        len(failed), failed)
        return failed

    def move_source_folder(self, old_dir: Path, new_dir: Path, new_collection_dir: Path) -> list[str]:
        """Physically move mods/symlinks into a newly chosen source folder.

        Called by the GUI, after user confirmation, when the source path
        changes in Settings. Returns filenames that failed to move.
        """
        failed = self._folder_move_svc.move_source_folder(old_dir, new_dir, new_collection_dir)
        if failed:
            log.warning("Konnte %d Mod(s) nicht in den neuen Mod-Ordner verschieben: %s",
                        len(failed), failed)
        return failed

    # ------------------------------------------------------------------
    # Conflict resolution (called by GUI after conflicts_detected)
    # ------------------------------------------------------------------

    def resolve_conflict(self, conflict: MoveConflict, resolution: ConflictResolution) -> None:
        self._collection_svc.resolve_conflict(conflict, resolution)
        if resolution != ConflictResolution.SKIP:
            # Reload mods so the newly linked mod appears correctly
            self._load_mods_from_collection()

    # ------------------------------------------------------------------
    # Mod renaming (fixing a Mod.has_invalid_name filename)
    # ------------------------------------------------------------------

    def suggest_valid_mod_name(self, filename: str) -> str:
        """Best-effort corrected filename for the GUI to prefill; the user
        can still edit it before confirming."""
        return sanitize_mod_name(filename)

    def check_rename_conflict(self, mod: Mod, new_filename: str) -> MoveConflict | None:
        """Call before rename_mod(): non-None means new_filename is already
        taken and the GUI must ask the user to resolve it (same
        Überschreiben/Behalten/Überspringen prompt as a collect() conflict)."""
        if self._settings is None:
            return None
        collection = Path(self._settings.mod_collection_folder)
        return self._rename_svc.check_conflict(mod.filename, new_filename, collection)

    def rename_mod(
        self,
        mod: Mod,
        new_filename: str,
        resolution: ConflictResolution = ConflictResolution.OVERWRITE,
    ) -> None:
        """Fix mod's invalid filename (see Mod.has_invalid_name) in the
        collection folder, including the active symlink if it's currently
        selected+activated and every saved Configuration that references the
        old filename - so a saved pack doesn't silently lose the mod the
        next time it's loaded.

        resolution only matters when check_rename_conflict() found an
        existing file at new_filename: OVERWRITE replaces it with this mod,
        KEEP_EXISTING discards this mod as a duplicate of the existing one,
        SKIP (the default GUI escape hatch) does nothing at all.
        """
        if self._settings is None or resolution == ConflictResolution.SKIP:
            return
        collection = Path(self._settings.mod_collection_folder)
        source = Path(self._settings.source_mod_folder)
        old_filename = mod.filename
        was_selected = mod in self._selected_mods
        applied = self._rename_svc.rename(old_filename, new_filename, collection, source, resolution)

        self._remove_filename_from_configs(old_filename, replacement=new_filename)
        if applied:
            # Mutate *before* reloading: _load_mods_from_collection() matches
            # the freshly re-scanned mods back to _selected_mods by filename,
            # so without this the renamed mod would wrongly fall back to
            # "available" even though it was selected a moment ago.
            mod.filename = new_filename
            self.status_changed.emit(f"Mod umbenannt: {old_filename} → {new_filename}")
        else:
            self.status_changed.emit(
                f"'{old_filename}' verworfen – '{new_filename}' war bereits vorhanden"
            )
        self._load_mods_from_collection()

        if not applied and was_selected:
            # The invalid mod's file is gone (deduplicated away); carry the
            # selection over to the pre-existing mod it was matched against,
            # so the user doesn't lose their selection over a rename.
            for i, m in enumerate(self._available_mods):
                if m.filename == new_filename:
                    self._selected_mods.append(self._available_mods.pop(i))
                    self._emit_mod_lists()
                    break

    def delete_mod(self, mod: Mod) -> None:
        """Permanently delete mod's file from the collection folder (and its
        active symlink, if present). Also drops it from every saved
        Configuration that references it, so a saved pack doesn't keep
        pointing at a file that no longer exists."""
        if self._settings is None:
            return
        collection = Path(self._settings.mod_collection_folder)
        source = Path(self._settings.source_mod_folder)
        self._collection_svc.delete(mod.filename, collection, source)
        self._remove_filename_from_configs(mod.filename)
        self.status_changed.emit(f"Mod gelöscht: {mod.filename}")
        self._load_mods_from_collection()

    def _remove_filename_from_configs(self, filename: str, replacement: str | None = None) -> None:
        """Remove filename from every saved Configuration that references it,
        optionally replacing it with `replacement` instead of just dropping
        it (used by rename_mod(); delete_mod() just drops it). No-op for
        configs that don't mention it."""
        for name in self._config_svc.list_names():
            config = self._config_svc.load(name)
            if filename not in config.mod_filenames:
                continue
            filenames = [f for f in config.mod_filenames if f != filename]
            if replacement is not None and replacement not in filenames:
                filenames.append(replacement)
            self._config_svc.save(Configuration(name=name, mod_filenames=filenames))

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _collect_new_mods(self) -> None:
        if self._settings is None:
            return
        source = Path(self._settings.source_mod_folder)
        collection = Path(self._settings.mod_collection_folder)
        log.debug("Collecting new mods: source=%s  collection=%s", source, collection)
        if not source.exists():
            log.warning("Source mod folder does not exist: %s", source)
            return
        # Real (non-symlink) .zip files are exactly the ones collect() is
        # about to move+link – i.e. genuinely new this run. Must be captured
        # *before* collect() runs, since it turns them into symlinks.
        # Re-scanning source for symlinks *after* collect() (as done
        # previously) would also catch symlinks left over from an earlier
        # activate_config() call and wrongly flag already-active mods as new.
        # Mirrors Java moveMods(), which builds newMods from the same
        # pre-collect realFiles list.
        new_filenames = [
            p.name for p in source.iterdir()
            if p.suffix.lower() == ".zip" and p.is_file() and not p.is_symlink()
        ]
        conflicts = self._collection_svc.collect(source, collection)
        log.debug("New mods after collect: %s", new_filenames)
        if new_filenames:
            self.new_mods_detected.emit(new_filenames)
            self._warn_about_invalid_names(new_filenames)
        if conflicts:
            log.info("%d conflict(s) detected during collect", len(conflicts))
            self.conflicts_detected.emit(conflicts)

    def _load_mods_from_collection(self) -> None:
        if self._settings is None:
            return
        collection = Path(self._settings.mod_collection_folder)
        log.debug("Loading mods from collection: %s", collection)
        if not collection.exists():
            log.warning("Collection folder does not exist: %s", collection)
            self._available_mods = []
            self.available_mods_changed.emit([])
            return

        selected_filenames = {m.filename for m in self._selected_mods}
        mods: list[Mod] = []
        zip_paths = sorted(collection.glob("*.zip"))
        log.debug("ZIP files found in collection: %d", len(zip_paths))
        for zip_path in zip_paths:
            try:
                mods.append(parse_mod(zip_path))
            except ModParseError as exc:
                log.warning("Skipping unreadable mod ZIP %s: %s", zip_path.name, exc)

        log.info("Mods loaded from collection: %d total, %d selected, %d available",
                 len(mods),
                 sum(1 for m in mods if m.filename in selected_filenames),
                 sum(1 for m in mods if m.filename not in selected_filenames))

        # Preserve current selection split
        self._available_mods = [m for m in mods if m.filename not in selected_filenames]
        self._selected_mods = [m for m in mods if m.filename in selected_filenames]
        self._emit_mod_lists()

    def _enforce_single_active_map(self) -> list[Mod]:
        """At most one map mod (Mod.is_map) may be in "selected" at once -
        FS only loads one map per savegame, so having several active
        simultaneously doesn't make sense. New feature, no Java equivalent.

        Called after every mutation that can add mods to _selected_mods
        (move_to_selected, move_all_to_selected, select_config). Keeps the
        *last* map in list order - since every caller appends newly-added
        mods to the end of _selected_mods, that's the most recently added
        one, giving natural "picking a new map swaps out the old one"
        behaviour - and bounces any earlier map(s) back to "available".

        Returns the bounced maps (empty if nothing needed to change) so the
        caller can emit lists-changed *before* warning about it - matches
        the ordering select_config() already uses for its "missing mods"
        warning, so the GUI shows the resulting state before explaining it.
        """
        maps = [m for m in self._selected_mods if m.is_map]
        if len(maps) <= 1:
            return []

        bounced = maps[:-1]
        bounced_ids = {id(m) for m in bounced}
        self._selected_mods = [m for m in self._selected_mods if id(m) not in bounced_ids]
        self._available_mods.extend(bounced)
        return bounced

    def _warn_about_bounced_maps(self, bounced: list[Mod]) -> None:
        """Emit the warning for maps _enforce_single_active_map() had to
        bounce back to "available". No-op if the list is empty."""
        if not bounced:
            return
        keep = next((m for m in self._selected_mods if m.is_map), None)
        keep_label = f"'{keep.title or keep.filename}'" if keep else "die zuletzt gewählte Karte"
        bounced_names = ", ".join(f"'{m.title or m.filename}'" for m in bounced)
        self.warning_occurred.emit(
            "Es kann immer nur eine Karte gleichzeitig aktiv sein. "
            f"{keep_label} bleibt ausgewählt; "
            f"folgende Karte(n) wurden zurück nach 'Verfügbar' verschoben: {bounced_names}"
        )

    def _warn_about_invalid_names(self, filenames: list[str]) -> None:
        """Warn right away about newly collected mods whose filename FS itself
        will reject at load time with "Invalid mod name ...!" - catching this
        here, instead of leaving the user to find it in FS's log later, is the
        whole point: it's a recurring mistake (e.g. a browser adding "(1)" to
        a duplicate download)."""
        invalid = [fn for fn in filenames if not is_valid_mod_name(fn)]
        if not invalid:
            return
        lines = "\n".join(f"  • {fn}" for fn in invalid[:10])
        if len(invalid) > 10:
            lines += f"\n  … und {len(invalid) - 10} weitere"
        self.warning_occurred.emit(
            "Folgende neu hinzugefügte Mods haben einen ungültigen Dateinamen "
            "und werden vom Farming Simulator abgelehnt (\"Invalid mod name\"):\n"
            f"{lines}\n\n"
            "Erlaubt sind nur Buchstaben, Ziffern und Unterstrich (_); "
            "das erste Zeichen darf keine Ziffer sein. Bitte die Datei(en) "
            "entsprechend umbenennen."
        )

    def _set_active_config(self, name: str) -> None:
        self._active_config_name = name
        self.active_config_changed.emit(name)

    def _warn_about_rejected_maps(self, rejected: list[tuple[str, str]]) -> None:
        """Tell the user which map/config pairs assign_mods_to_configs()
        refused because the config already contains a map."""
        if not rejected:
            return
        lines = "\n".join(f"  • {fn} → {name}" for fn, name in rejected)
        self.warning_occurred.emit(
            "Folgende Karten wurden nicht hinzugefügt, weil die Konfiguration "
            f"bereits eine Karte enthält:\n{lines}"
        )

    @staticmethod
    def _sort_key(mod: Mod) -> str:
        return (mod.title or mod.filename).casefold()

    def _emit_mod_lists(self) -> None:
        self._available_mods.sort(key=self._sort_key)
        self._selected_mods.sort(key=self._sort_key)
        self.available_mods_changed.emit(list(self._available_mods))
        self.selected_mods_changed.emit(list(self._selected_mods))
