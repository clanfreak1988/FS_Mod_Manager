"""Prototype: Modhub-Update-Check fuer FS25-Mod-ZIPs.

Nutzung:  python prototypes/modhub_check.py <ordner-oder-zip> [...]

Ablauf je Mod:
  1. modDesc lokal lesen (Titel, Version) via parse_mod
  2. Modhub-Suche nach Titel (dann nach Dateiname ohne FS25_-Praefix)
  3. Fuer die ersten Treffer die Detailseite laden und den *Dateinamen*
     vergleichen -> eindeutige Zuordnung
  4. Version vergleichen (Tupel aus ints)

Nur stdlib + parse_mod. Netzwerk gedrosselt, Antworten werden gecacht.
"""

from __future__ import annotations

import html
import re
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from fsmodmanager.core.parser.mod_parser import ModParseError, parse_mod  # noqa: E402

BASE = "https://www.farming-simulator.com/"
USER_AGENT = "FSModManager-prototype/0.1"
DELAY_S = 1.0          # Pause zwischen echten Requests
MAX_CANDIDATES = 6     # so viele Detailseiten pro Suche maximal pruefen
CACHE_DIR = Path(__file__).resolve().parent / ".cache"

_last_request = 0.0


def _get(url: str) -> str:
    """GET mit Datei-Cache und Drosselung."""
    global _last_request
    CACHE_DIR.mkdir(exist_ok=True)
    cache_file = CACHE_DIR / (re.sub(r"[^A-Za-z0-9]+", "_", url)[-180:] + ".html")
    if cache_file.exists() and time.time() - cache_file.stat().st_mtime < 86400:
        return cache_file.read_text(encoding="utf-8")
    wait = DELAY_S - (time.monotonic() - _last_request)
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    _last_request = time.monotonic()
    cache_file.write_text(body, encoding="utf-8")
    return body


def search_ids(term: str) -> list[str]:
    qs = urllib.parse.urlencode(
        {"lang": "en", "country": "gb", "title": "fs2025",
         "filter": "latest", "searchMod": term, "page": 0}
    )
    page = _get(f"{BASE}mods.php?{qs}")
    ids = re.findall(r'mod\.php\?mod_id=(\d+)&(?:amp;)?title=fs2025', page)
    return list(dict.fromkeys(ids))  # eindeutig, Reihenfolge behalten


@dataclass
class ModhubInfo:
    mod_id: str
    filename: str
    version: str

    @property
    def url(self) -> str:
        return f"{BASE}mod.php?mod_id={self.mod_id}&title=fs2025"


def fetch_detail(mod_id: str) -> ModhubInfo | None:
    page = _get(f"{BASE}mod.php?lang=en&country=gb&mod_id={mod_id}&title=fs2025")
    # Zeilen: <div ...><b>Label</b></div><div ...>Wert</div>
    rows = dict(
        (html.unescape(k).strip(), html.unescape(re.sub(r"<[^>]+>", "", v)).strip())
        for k, v in re.findall(
            r'<div class="table-cell"><b>([^<]+)</b></div>\s*'
            r'<div class="table-cell">(.*?)</div>',
            page, re.S,
        )
    )
    filename, version = rows.get("Filename"), rows.get("Version")
    if not filename or not version:
        return None
    return ModhubInfo(mod_id, filename, version)


def find_on_modhub(zip_name: str, title: str) -> ModhubInfo | None:
    stem = Path(zip_name).stem
    terms = [title, re.sub(r"^FS\d\d_", "", stem)]
    seen: set[str] = set()
    for term in dict.fromkeys(t for t in terms if t):
        for mod_id in search_ids(term)[:MAX_CANDIDATES]:
            if mod_id in seen:
                continue
            seen.add(mod_id)
            info = fetch_detail(mod_id)
            if info and info.filename.lower() == zip_name.lower():
                return info
    return None


def version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(p) if p.isdigit() else 0 for p in v.split("."))


def main(paths: list[str]) -> None:
    zips: list[Path] = []
    for p in map(Path, paths):
        zips += sorted(p.glob("*.zip")) if p.is_dir() else [p]
    print(f"{'Mod':38} {'lokal':12} {'Modhub':12} Status")
    for z in zips:
        try:
            mod = parse_mod(z)
        except ModParseError as e:
            print(f"{z.name:38} -- nicht lesbar: {e}")
            continue
        try:
            info = find_on_modhub(z.name, mod.title)
        except Exception as e:  # Netzwerk/Parsing
            print(f"{z.name:38} {mod.version:12} {'?':12} Fehler: {e}")
            continue
        if info is None:
            print(f"{z.name:38} {mod.version:12} {'-':12} nicht auf Modhub gefunden")
            continue
        newer = version_tuple(info.version) > version_tuple(mod.version)
        status = "UPDATE VERFUEGBAR" if newer else "aktuell"
        print(f"{z.name:38} {mod.version:12} {info.version:12} {status}  {info.url}")


if __name__ == "__main__":
    main(sys.argv[1:] or ["tests/integration/fixtures"])
