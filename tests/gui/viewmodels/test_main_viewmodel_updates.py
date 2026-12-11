"""MainViewModel: Modhub update check (background thread, signals, cache)."""
import threading
import zipfile
from pathlib import Path

import pytest

from fsmodmanager.core.model.mod import Mod
from fsmodmanager.core.model.settings import Settings
from fsmodmanager.core.model.update_info import UpdateInfo
from fsmodmanager.core.service.collection_service import CollectionService
from fsmodmanager.core.service.config_service import ConfigService
from fsmodmanager.core.service.link_service import LinkService
from fsmodmanager.core.service.settings_service import SettingsService
from fsmodmanager.core.service.update_check_service import ModhubError
from fsmodmanager.gui.viewmodels.main_viewmodel import MainViewModel

_MOD_DESC = """<?xml version="1.0" encoding="utf-8"?>
<modDesc descVersion="72"><author>A</author><version>1.0.0.0</version>
<title><en>{title}</en></title><iconFilename>icon.png</iconFilename></modDesc>"""


class FakeUpdateService:
    """Stands in for UpdateCheckService; check() blocks until released so tests
    can look at the 'running' state."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.release.set()
        self.checked: list[tuple[list[str], str]] = []
        self.raise_error: Exception | None = None
        self.cache: dict[str, UpdateInfo] = {}

    @staticmethod
    def _info(mod: Mod, game: str, remote: str) -> UpdateInfo:
        return UpdateInfo(mod.filename, mod.version, True, remote, "42", game)

    def cached_results(self, mods, game):
        return {m.filename: self.cache.get(m.filename, UpdateInfo(m.filename, m.version)) for m in mods}

    def check(self, mods, game, progress=None, should_cancel=None):
        self.checked.append(([m.filename for m in mods], game))
        for i, _ in enumerate(mods):
            if progress:
                progress(i, len(mods))
        self.release.wait(5)
        if self.raise_error is not None:
            raise self.raise_error
        return {m.filename: self._info(m, game, "2.0.0.0") for m in mods}


def _make_vm(tmp_path: Path, service, game_dir: str = "FarmingSimulator2025") -> MainViewModel:
    home = tmp_path / game_dir
    source, collection = home / "mods", tmp_path / "collection"
    source.mkdir(parents=True)
    collection.mkdir()
    for name in ("FS25_A.zip", "FS25_B.zip"):
        with zipfile.ZipFile(collection / name, "w") as zf:
            zf.writestr("modDesc.xml", _MOD_DESC.format(title=name[:-4]))
    data_dir = tmp_path / "data"
    SettingsService(data_dir=data_dir).save(Settings(
        source_mod_folder=str(source), mod_collection_folder=str(collection),
        savegame_path=str(home),
    ))
    vm = MainViewModel(
        settings_service=SettingsService(data_dir=data_dir),
        config_service=ConfigService(configs_dir=tmp_path / "configs"),
        link_service=LinkService(),
        collection_service=CollectionService(),
        update_check_service=service,
    )
    vm.initialize()
    return vm


@pytest.fixture
def svc() -> FakeUpdateService:
    return FakeUpdateService()


def _run_check(vm: MainViewModel, qtbot) -> None:
    with qtbot.waitSignal(vm.update_check_running_changed, timeout=3000,
                          check_params_cb=lambda running: running is False):
        vm.check_for_updates()


class TestCheck:
    def test_check_reports_results_for_all_mods(self, tmp_path, qtbot, svc) -> None:
        vm = _make_vm(tmp_path, svc)
        with qtbot.waitSignal(vm.update_results_changed, timeout=3000) as blocker:
            vm.check_for_updates()
        results = blocker.args[0]
        assert set(results) == {"FS25_A.zip", "FS25_B.zip"}
        assert all(r.has_update for r in results.values())
        assert vm.update_results == results

    def test_check_uses_the_games_modhub_title_and_every_mod(self, tmp_path, qtbot, svc) -> None:
        vm = _make_vm(tmp_path, svc)
        _run_check(vm, qtbot)
        assert svc.checked == [(["FS25_A.zip", "FS25_B.zip"], "fs2025")]

    def test_selected_mods_are_checked_too(self, tmp_path, qtbot, svc) -> None:
        vm = _make_vm(tmp_path, svc)
        vm.move_to_selected([m for m in vm.available_mods if m.filename == "FS25_B.zip"])
        _run_check(vm, qtbot)
        assert sorted(svc.checked[0][0]) == ["FS25_A.zip", "FS25_B.zip"]

    def test_running_state_is_reported_and_blocks_a_second_start(self, tmp_path, qtbot, svc) -> None:
        svc.release.clear()
        vm = _make_vm(tmp_path, svc)
        vm.check_for_updates()
        assert vm.update_check_running
        vm.check_for_updates()                         # ignored while one is running
        with qtbot.waitSignal(vm.update_check_running_changed, timeout=3000):
            svc.release.set()
        assert not vm.update_check_running
        assert len(svc.checked) == 1

    def test_progress_is_shown_in_the_status(self, tmp_path, qtbot, svc) -> None:
        vm = _make_vm(tmp_path, svc)
        statuses: list[str] = []
        vm.status_changed.connect(statuses.append)
        _run_check(vm, qtbot)
        assert any(s.startswith("Update-Prüfung: ") for s in statuses)
        assert "2 Update(s)" in statuses[-1]

    def test_cancel_sets_the_flag_the_service_polls(self, tmp_path, qtbot) -> None:
        seen = {}

        class Slow(FakeUpdateService):
            def check(self, mods, game, progress=None, should_cancel=None):
                self.release.wait(5)
                seen["cancelled"] = should_cancel()
                return {}

        slow = Slow()
        slow.release.clear()
        vm = _make_vm(tmp_path, slow)
        vm.check_for_updates()
        vm.cancel_update_check()
        with qtbot.waitSignal(vm.update_check_running_changed, timeout=3000):
            slow.release.set()
        assert seen["cancelled"] is True

    def test_modhub_error_is_shown_but_partial_results_kept(self, tmp_path, qtbot, svc) -> None:
        svc.raise_error = ModhubError("Der Modhub ist nicht erreichbar.")
        svc.cache["FS25_A.zip"] = UpdateInfo("FS25_A.zip", "1.0.0.0", True, "1.5.0.0", "7", "fs2025")
        vm = _make_vm(tmp_path, svc)
        errors: list[str] = []
        vm.error_occurred.connect(errors.append)
        with qtbot.waitSignal(vm.update_results_changed, timeout=3000):
            vm.check_for_updates()
        assert errors == ["Der Modhub ist nicht erreichbar."]
        assert vm.update_results["FS25_A.zip"].has_update

    def test_unexpected_crash_does_not_leave_the_check_running(self, tmp_path, qtbot, svc) -> None:
        svc.raise_error = RuntimeError("boom")
        vm = _make_vm(tmp_path, svc)
        errors: list[str] = []
        vm.error_occurred.connect(errors.append)
        _run_check(vm, qtbot)
        assert not vm.update_check_running
        assert errors and "boom" in errors[0]


class TestAvailability:
    def test_without_a_service_nothing_can_be_checked(self, tmp_path, qtbot) -> None:
        vm = _make_vm(tmp_path, None)
        assert not vm.can_check_updates
        vm.check_for_updates()                         # silently does nothing
        assert not vm.update_check_running

    def test_unsupported_game_warns_and_does_not_start(self, tmp_path, qtbot, svc) -> None:
        vm = _make_vm(tmp_path, svc, game_dir="FarmingSimulator2022")
        assert not vm.can_check_updates
        warnings: list[str] = []
        vm.warning_occurred.connect(warnings.append)
        vm.check_for_updates()
        assert warnings and "Farming Simulator 25" in warnings[0]
        assert svc.checked == []

    def test_supported_game_can_check(self, tmp_path, qtbot, svc) -> None:
        assert _make_vm(tmp_path, svc).can_check_updates


class TestCachedResults:
    def test_initialize_publishes_cached_results_without_a_check(self, tmp_path, qtbot, svc) -> None:
        svc.cache["FS25_A.zip"] = UpdateInfo("FS25_A.zip", "1.0.0.0", True, "1.5.0.0", "7", "fs2025")
        vm = _make_vm(tmp_path, svc)
        assert vm.update_results["FS25_A.zip"].has_update
        assert svc.checked == []                       # no network involved
