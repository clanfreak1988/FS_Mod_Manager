import json
import urllib.error
from pathlib import Path

import pytest

from fsmodmanager.core.model.mod import Mod
from fsmodmanager.core.service.update_check_service import (
    ModhubError,
    UpdateCheckService,
    http_fetch,
    parse_detail,
    parse_search_ids,
)

GAME = "fs2025"


# ── fake Modhub ───────────────────────────────────────────────────────────────

def _search_page(*ids: str) -> str:
    return "".join(
        f'<a href="mod.php?mod_id={i}&title=fs2025">MORE INFO</a>' for i in ids
    )


def _detail_page(filename: str, version: str, label: str = "Filename") -> str:
    return (
        '<div class="table-row">'
        f'<div class="table-cell"><b>{label}</b></div><div class="table-cell">{filename}</div>'
        '</div><div class="table-row">'
        f'<div class="table-cell"><b>Version</b></div><div class="table-cell">{version}</div>'
        "</div>"
    )


class FakeModhub:
    """Stands in for the network: serves search/detail pages and counts requests."""

    def __init__(self) -> None:
        self.searches: dict[str, list[str]] = {}      # search term -> mod ids
        self.details: dict[str, tuple[str, str]] = {}  # mod id -> (filename, version)
        self.requests: list[str] = []
        self.fail_with: Exception | None = None

    def __call__(self, url: str) -> str:
        self.requests.append(url)
        if self.fail_with is not None:
            raise self.fail_with
        if "mods.php" in url:
            term = url.split("searchMod=")[1].split("&")[0].replace("+", " ")
            return _search_page(*self.searches.get(term, []))
        mod_id = url.split("mod_id=")[1].split("&")[0]
        if mod_id in self.details:
            return _detail_page(*self.details[mod_id])
        return "<html>nothing</html>"

    @property
    def searches_made(self) -> int:
        return sum("mods.php" in r for r in self.requests)


def _mod(filename: str = "FS25_Tractor.zip", title: str = "Tractor", version: str = "1.0.0.0") -> Mod:
    return Mod(filename, title, "A", version, "icon.png")


def _service(hub: FakeModhub, tmp_path: Path | None = None, clock=lambda: 1000.0) -> UpdateCheckService:
    return UpdateCheckService(
        cache_file=tmp_path / "cache.json" if tmp_path else None,
        fetch=hub, clock=clock, sleep=lambda _s: None, request_delay=0,
    )


# ── page parsing ──────────────────────────────────────────────────────────────

def test_parse_search_ids_keeps_order_and_drops_duplicates() -> None:
    page = _search_page("3", "1", "3", "2")
    assert parse_search_ids(page) == ["3", "1", "2"]


def test_parse_search_ids_handles_html_escaped_ampersand() -> None:
    assert parse_search_ids('<a href="mod.php?mod_id=7&amp;title=fs2025">') == ["7"]


@pytest.mark.parametrize("label", ["Filename", "File Name", "Dateiname"])
def test_parse_detail_reads_filename_and_version(label: str) -> None:
    assert parse_detail(_detail_page("FS25_A.zip", "1.2.3.4", label)) == ("FS25_A.zip", "1.2.3.4")


def test_parse_detail_returns_none_for_an_unknown_layout() -> None:
    assert parse_detail("<html>redesigned</html>") is None


def test_http_fetch_refuses_foreign_urls() -> None:
    with pytest.raises(ValueError):
        http_fetch("https://example.com/")


# ── matching ──────────────────────────────────────────────────────────────────

def test_match_is_by_exact_filename_not_by_title(tmp_path: Path) -> None:
    hub = FakeModhub()
    hub.searches["Tractor"] = ["1", "2"]
    hub.details["1"] = ("FS25_OtherTractor.zip", "9.9.9.9")      # same title word, other file
    hub.details["2"] = ("FS25_Tractor.zip", "1.1.0.0")
    result = _service(hub).check([_mod()], GAME)["FS25_Tractor.zip"]
    assert result.found and result.mod_id == "2" and result.remote_version == "1.1.0.0"
    assert result.has_update


def test_filename_match_ignores_case() -> None:
    hub = FakeModhub()
    hub.searches["Tractor"] = ["1"]
    hub.details["1"] = ("fs25_tractor.ZIP", "1.0.0.0")
    assert _service(hub).check([_mod()], GAME)["FS25_Tractor.zip"].found


def test_falls_back_to_the_filename_as_search_term() -> None:
    hub = FakeModhub()
    mod = _mod("FS25_Tractor.zip", title="Traktor Pro")     # the title finds nothing on the Modhub
    hub.searches["Tractor"] = ["5"]                        # the file name without prefix does
    hub.details["5"] = ("FS25_Tractor.zip", "2.0.0.0")
    assert _service(hub).check([mod], GAME)["FS25_Tractor.zip"].remote_version == "2.0.0.0"


@pytest.mark.parametrize("filename, term", [
    ("FS25_Courseplay.zip", "Courseplay"),
    ("LSFM25_autoTurn.zip", "autoTurn"),
    ("SLM_FS25_CaseIH.zip", "CaseIH"),
])
def test_game_prefixes_are_stripped_from_the_search_term(filename: str, term: str) -> None:
    hub = FakeModhub()
    _service(hub).check([_mod(filename, title="")], GAME)
    assert any(f"searchMod={term}" in r for r in hub.requests)


def test_mod_not_on_modhub_is_reported_as_not_found() -> None:
    result = _service(FakeModhub()).check([_mod()], GAME)["FS25_Tractor.zip"]
    assert not result.found and not result.has_update


def test_equal_version_is_not_an_update() -> None:
    hub = FakeModhub()
    hub.searches["Tractor"] = ["1"]
    hub.details["1"] = ("FS25_Tractor.zip", "1.0.0.0")
    assert not _service(hub).check([_mod()], GAME)["FS25_Tractor.zip"].has_update


# ── caching ───────────────────────────────────────────────────────────────────

def _hub_with_tractor() -> FakeModhub:
    hub = FakeModhub()
    hub.searches["Tractor"] = ["1"]
    hub.details["1"] = ("FS25_Tractor.zip", "1.1.0.0")
    return hub


def test_cache_survives_a_new_service_instance(tmp_path: Path) -> None:
    _service(_hub_with_tractor(), tmp_path).check([_mod()], GAME)
    offline = _service(FakeModhub(), tmp_path)
    result = offline.cached_results([_mod()], GAME)["FS25_Tractor.zip"]
    assert result.found and result.remote_version == "1.1.0.0" and result.has_update


def test_cached_results_use_the_current_local_version(tmp_path: Path) -> None:
    """After the user installs the update, the marker must disappear without a new check."""
    _service(_hub_with_tractor(), tmp_path).check([_mod(version="1.0.0.0")], GAME)
    updated = _service(FakeModhub(), tmp_path).cached_results([_mod(version="1.1.0.0")], GAME)
    assert not updated["FS25_Tractor.zip"].has_update


def test_matched_mod_costs_one_request_later_and_none_when_fresh(tmp_path: Path) -> None:
    now = [1000.0]
    hub = _hub_with_tractor()
    svc = _service(hub, tmp_path, clock=lambda: now[0])
    svc.check([_mod()], GAME)
    first = len(hub.requests)

    now[0] += 60                                   # fresh: no request at all
    svc.check([_mod()], GAME)
    assert len(hub.requests) == first

    now[0] += 7200                                 # stale: exactly the detail page, no search
    hub.requests.clear()
    svc.check([_mod()], GAME)
    assert len(hub.requests) == 1 and "mod_id=1" in hub.requests[0]


def test_new_version_is_picked_up_on_a_later_check(tmp_path: Path) -> None:
    now = [1000.0]
    hub = _hub_with_tractor()
    svc = _service(hub, tmp_path, clock=lambda: now[0])
    svc.check([_mod()], GAME)
    hub.details["1"] = ("FS25_Tractor.zip", "1.2.0.0")
    now[0] += 7200
    assert svc.check([_mod()], GAME)["FS25_Tractor.zip"].remote_version == "1.2.0.0"


def test_not_found_is_not_searched_again_for_a_week(tmp_path: Path) -> None:
    now = [1000.0]
    hub = FakeModhub()
    svc = _service(hub, tmp_path, clock=lambda: now[0])
    svc.check([_mod()], GAME)
    first = len(hub.requests)
    now[0] += 6 * 86400
    svc.check([_mod()], GAME)
    assert len(hub.requests) == first
    now[0] += 2 * 86400
    svc.check([_mod()], GAME)
    assert len(hub.requests) > first


def test_vanished_modhub_page_triggers_a_new_search(tmp_path: Path) -> None:
    now = [1000.0]
    hub = _hub_with_tractor()
    svc = _service(hub, tmp_path, clock=lambda: now[0])
    svc.check([_mod()], GAME)
    del hub.details["1"]                           # page gone
    hub.searches["Tractor"] = ["2"]
    hub.details["2"] = ("FS25_Tractor.zip", "3.0.0.0")
    now[0] += 7200
    assert svc.check([_mod()], GAME)["FS25_Tractor.zip"].mod_id == "2"


def test_games_are_cached_separately(tmp_path: Path) -> None:
    _service(_hub_with_tractor(), tmp_path).check([_mod()], "fs2025")
    assert not _service(FakeModhub(), tmp_path).cached_results([_mod()], "fs2022")["FS25_Tractor.zip"].found


def test_corrupt_cache_file_is_ignored(tmp_path: Path) -> None:
    (tmp_path / "cache.json").write_text("{not json", encoding="utf-8")
    svc = _service(_hub_with_tractor(), tmp_path)
    assert svc.check([_mod()], GAME)["FS25_Tractor.zip"].found
    assert json.loads((tmp_path / "cache.json").read_text(encoding="utf-8"))


def test_detail_pages_are_fetched_once_per_run_even_if_several_mods_list_them() -> None:
    hub = FakeModhub()
    hub.searches["A"] = ["1"]
    hub.searches["B"] = ["1"]
    hub.details["1"] = ("FS25_B.zip", "1.0.0.0")
    _service(hub).check([_mod("FS25_A.zip", "A"), _mod("FS25_B.zip", "B")], GAME)
    assert sum("mod_id=1" in r for r in hub.requests) == 1


# ── failure handling ──────────────────────────────────────────────────────────

def test_unreachable_modhub_aborts_after_three_failures_and_keeps_what_it_learned(tmp_path: Path) -> None:
    hub = _hub_with_tractor()
    mods = [_mod()] + [_mod(f"FS25_M{i}.zip", f"M{i}") for i in range(10)]
    calls = {"n": 0}

    def flaky(url: str) -> str:
        calls["n"] += 1
        if calls["n"] > 2:                                # Tractor resolves, then the network dies
            raise urllib.error.URLError("offline")
        return hub(url)

    svc = UpdateCheckService(tmp_path / "cache.json", fetch=flaky, sleep=lambda _s: None, request_delay=0)
    with pytest.raises(ModhubError, match="nicht erreichbar"):
        svc.check(mods, GAME)
    assert calls["n"] == 2 + 3                            # gave up after three failures, not ten
    assert svc.cached_results(mods, GAME)["FS25_Tractor.zip"].found


def test_a_single_failure_does_not_abort_the_run() -> None:
    hub = _hub_with_tractor()
    state = {"failed": False}

    def once_flaky(url: str) -> str:
        if not state["failed"]:
            state["failed"] = True
            raise TimeoutError("slow")
        return hub(url)

    svc = UpdateCheckService(fetch=once_flaky, sleep=lambda _s: None, request_delay=0)
    results = svc.check([_mod("FS25_First.zip", "First"), _mod()], GAME)
    assert results["FS25_Tractor.zip"].found
    assert not results["FS25_First.zip"].found


def test_unparseable_page_is_not_found_not_a_crash() -> None:
    hub = FakeModhub()
    hub.searches["Tractor"] = ["1"]                       # detail page has an unknown layout
    assert not _service(hub).check([_mod()], GAME)["FS25_Tractor.zip"].found


def test_cancel_stops_before_the_next_mod(tmp_path: Path) -> None:
    hub = _hub_with_tractor()
    cancelled = {"flag": False}
    seen = []

    def progress(done: int, total: int) -> None:
        seen.append(done)
        cancelled["flag"] = done >= 1

    mods = [_mod(), _mod("FS25_Two.zip", "Two"), _mod("FS25_Three.zip", "Three")]
    svc = _service(hub, tmp_path)
    results = svc.check(mods, GAME, progress=progress, should_cancel=lambda: cancelled["flag"])
    assert seen == [0, 1]
    assert results["FS25_Tractor.zip"].found                # what was done before the cancel is kept


def test_progress_reports_every_mod_and_completion() -> None:
    seen = []
    _service(FakeModhub()).check([_mod("FS25_A.zip", "A"), _mod("FS25_B.zip", "B")], GAME,
                                 progress=lambda d, t: seen.append((d, t)))
    assert seen == [(0, 2), (1, 2), (2, 2)]
