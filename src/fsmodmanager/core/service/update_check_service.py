"""Update check against the Giants Modhub.

The Modhub has no documented API, so this reads its public web pages:

1. Find the mod: search the Modhub by the mod's title, open the first few hits
   and accept the one whose *file name* equals the local ZIP's. Titles alone
   are ambiguous, the file name is not.
2. Read the version from that mod's detail page and compare it with the
   version in the local modDesc.xml.

Being polite to a server we have no agreement with matters more than speed:
requests are spaced out, and everything learned is cached on disk - a mod
once matched costs a single request per later check, a mod that is not on
the Modhub is not searched for again for a week.

The page layout is not a contract. Anything that does not parse is treated as
"not found" for that mod; only an unreachable server aborts the whole run.
"""
from __future__ import annotations

import html
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

from fsmodmanager.core.model.mod import Mod
from fsmodmanager.core.model.update_info import MODHUB_BASE_URL, UpdateInfo

log = logging.getLogger(__name__)

# Generic on purpose: nothing about the user or their machine is sent.
USER_AGENT = "FSModManager"

# "FS25_", "LSFM25_", "SLM_FS25_": the game/author prefix is no use as a search term.
_PREFIX_RE = re.compile(r"^(?:[A-Za-z]+_)?[A-Za-z]+\d\d_")

_MAX_CANDIDATES = 6                 # search hits whose detail page is opened per term
_MAX_CONSECUTIVE_FAILURES = 3       # network failures in a row before giving up
_FRESH_SECONDS = 3600               # a matched mod checked within the hour is not asked again
_NOT_FOUND_RETRY_SECONDS = 7 * 86400


class ModhubError(Exception):
    """The Modhub could not be reached; message is shown to the user."""


# ── HTTP ──────────────────────────────────────────────────────────────────────

def http_fetch(url: str, timeout: float = 15.0) -> str:
    if not url.startswith(MODHUB_BASE_URL):
        raise ValueError(f"refusing to fetch non-Modhub URL: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - https, checked above
        return response.read().decode("utf-8", errors="replace")


# ── page parsing (pure) ───────────────────────────────────────────────────────

_SEARCH_ID_RE = re.compile(r"mod\.php\?mod_id=(\d+)&(?:amp;)?title=fs\d{4}")
_DETAIL_ROW_RE = re.compile(
    r'<div class="table-cell"><b>([^<]+)</b></div>\s*<div class="table-cell">(.*?)</div>',
    re.S,
)
# The page is requested with lang=en, the German labels are a fallback.
_FILENAME_LABELS = {"filename", "file name", "dateiname"}
_VERSION_LABELS = {"version"}


def parse_search_ids(page: str) -> list[str]:
    """Mod ids on a search-result page, in page order, without duplicates."""
    return list(dict.fromkeys(_SEARCH_ID_RE.findall(page)))


def parse_detail(page: str) -> tuple[str, str] | None:
    """(file name, version) from a mod's detail page, or None if not found."""
    filename = version = ""
    for label, value in _DETAIL_ROW_RE.findall(page):
        key = html.unescape(label).strip().casefold()
        text = html.unescape(re.sub(r"<[^>]+>", "", value)).strip()
        if key in _FILENAME_LABELS and not filename:
            filename = text
        elif key in _VERSION_LABELS and not version:
            version = text
    return (filename, version) if filename and version else None


# ── service ───────────────────────────────────────────────────────────────────

class UpdateCheckService:
    """Looks mods up on the Modhub and remembers the answers.

    cache_file=None disables persistence (used by tests).
    """

    def __init__(
        self,
        cache_file: Path | None = None,
        fetch: Callable[[str], str] = http_fetch,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        request_delay: float = 1.0,
    ) -> None:
        self._cache_file = cache_file
        self._fetch = fetch
        self._clock = clock
        self._sleep = sleep
        self._request_delay = request_delay
        self._last_request = 0.0
        self._details: dict[str, tuple[str, str] | None] = {}   # per-run memo: mod id -> detail

    # ── public API ────────────────────────────────────────────────────────────

    def cached_results(self, mods: list[Mod], game: str) -> dict[str, UpdateInfo]:
        """What the cache already knows, compared against the mods' *current*
        local versions. Never touches the network."""
        entries = self._load().get(game, {})
        return {m.filename: self._to_info(m, entries.get(m.filename), game) for m in mods}

    def check(
        self,
        mods: list[Mod],
        game: str,
        progress: Callable[[int, int], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> dict[str, UpdateInfo]:
        """Ask the Modhub about every mod and return the up-to-date results.

        Raises ModhubError when the server cannot be reached; everything
        learned up to that point is kept in the cache.
        """
        cache = self._load()
        entries: dict[str, dict] = cache.setdefault(game, {})
        self._details = {}
        failures = 0
        error: ModhubError | None = None
        total = len(mods)

        try:
            for done, mod in enumerate(mods):
                if should_cancel is not None and should_cancel():
                    break
                if progress is not None:
                    progress(done, total)
                try:
                    entries[mod.filename] = self._lookup(mod, game, entries.get(mod.filename))
                    failures = 0
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    failures += 1
                    log.warning("Modhub request failed for %s: %s", mod.filename, exc)
                    if failures >= _MAX_CONSECUTIVE_FAILURES:
                        error = ModhubError(
                            "Der Modhub ist nicht erreichbar. Bitte Internetverbindung "
                            f"prüfen und später erneut versuchen. ({exc})"
                        )
                        break
                except Exception:  # noqa: BLE001 - one odd page must not stop the run
                    log.exception("Update check failed for %s", mod.filename)
            else:
                if progress is not None:
                    progress(total, total)
        finally:
            self._save(cache)

        if error is not None:
            raise error
        return {m.filename: self._to_info(m, entries.get(m.filename), game) for m in mods}

    # ── lookup ────────────────────────────────────────────────────────────────

    def _lookup(self, mod: Mod, game: str, entry: dict | None) -> dict:
        """New cache entry for one mod (may do 0..n requests)."""
        now = self._clock()
        if entry is not None:
            age = now - float(entry.get("checked_at", 0))
            if entry.get("found"):
                if age < _FRESH_SECONDS:
                    return entry
                detail = self._detail(str(entry.get("mod_id", "")), game)
                if detail is not None and detail[0].casefold() == mod.filename.casefold():
                    return self._entry(True, str(entry["mod_id"]), detail[1], now)
                # Page gone or no longer this file: search from scratch.
            elif age < _NOT_FOUND_RETRY_SECONDS:
                return entry

        match = self._search(mod, game)
        if match is None:
            return self._entry(False, "", "", now)
        mod_id, version = match
        return self._entry(True, mod_id, version, now)

    def _search(self, mod: Mod, game: str) -> tuple[str, str] | None:
        stem = Path(mod.filename).stem
        terms = [mod.title, _PREFIX_RE.sub("", stem)]
        seen: set[str] = set()
        for term in dict.fromkeys(t.strip() for t in terms if t and t.strip()):
            query = urllib.parse.urlencode({
                "lang": "en", "country": "gb", "title": game,
                "filter": "latest", "searchMod": term, "page": 0,
            })
            ids = parse_search_ids(self._get(f"{MODHUB_BASE_URL}mods.php?{query}"))
            for mod_id in ids[:_MAX_CANDIDATES]:
                if mod_id in seen:
                    continue
                seen.add(mod_id)
                detail = self._detail(mod_id, game)
                if detail is not None and detail[0].casefold() == mod.filename.casefold():
                    return mod_id, detail[1]
        return None

    def _detail(self, mod_id: str, game: str) -> tuple[str, str] | None:
        if not mod_id.isdigit():
            return None
        if mod_id not in self._details:
            query = urllib.parse.urlencode(
                {"lang": "en", "country": "gb", "mod_id": mod_id, "title": game}
            )
            self._details[mod_id] = parse_detail(self._get(f"{MODHUB_BASE_URL}mod.php?{query}"))
        return self._details[mod_id]

    def _get(self, url: str) -> str:
        wait = self._request_delay - (time.monotonic() - self._last_request)
        if wait > 0:
            self._sleep(wait)
        try:
            return self._fetch(url)
        finally:
            self._last_request = time.monotonic()

    # ── cache ─────────────────────────────────────────────────────────────────

    def _entry(self, found: bool, mod_id: str, version: str, now: float) -> dict:
        return {"found": found, "mod_id": mod_id, "remote_version": version, "checked_at": now}

    @staticmethod
    def _to_info(mod: Mod, entry: dict | None, game: str) -> UpdateInfo:
        if not entry or not entry.get("found"):
            return UpdateInfo(filename=mod.filename, local_version=mod.version)
        return UpdateInfo(
            filename=mod.filename,
            local_version=mod.version,
            found=True,
            remote_version=str(entry.get("remote_version", "")),
            mod_id=str(entry.get("mod_id", "")),
            game=game,
        )

    def _load(self) -> dict:
        if self._cache_file is None or not self._cache_file.exists():
            return {}
        try:
            data = json.loads(self._cache_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("Ignoring unreadable update cache %s", self._cache_file)
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, cache: dict) -> None:
        if self._cache_file is None:
            return
        try:
            self._cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self._cache_file)
        except OSError:
            log.exception("Could not write update cache %s", self._cache_file)
