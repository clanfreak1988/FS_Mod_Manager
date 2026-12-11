"""Result of comparing a local mod with its Modhub listing."""
from __future__ import annotations

from dataclasses import dataclass

MODHUB_BASE_URL = "https://www.farming-simulator.com/"


def version_tuple(version: str) -> tuple[int, ...]:
    """"1.2.0.10" -> (1, 2, 0, 10); a non-numeric part counts as 0.

    FS mod versions are dotted integers, so comparing them as strings would
    rank "1.0.0.9" above "1.0.0.10".
    """
    return tuple(int(p) if p.strip().isdigit() else 0 for p in version.strip().split("."))


def modhub_url(mod_id: str, game: str) -> str:
    """Detail page of a Modhub mod; `game` is the Modhub title, e.g. "fs2025"."""
    return f"{MODHUB_BASE_URL}mod.php?mod_id={mod_id}&title={game}"


@dataclass(frozen=True)
class UpdateInfo:
    """What the Modhub says about one local mod ZIP.

    found=False means the mod is not on the Modhub (or the lookup could not
    place it), which is normal for mods from other sources.
    """

    filename: str
    local_version: str
    found: bool = False
    remote_version: str = ""
    mod_id: str = ""
    game: str = ""

    @property
    def has_update(self) -> bool:
        return self.found and version_tuple(self.remote_version) > version_tuple(self.local_version)

    @property
    def url(self) -> str:
        return modhub_url(self.mod_id, self.game) if self.found and self.mod_id.isdigit() else ""
