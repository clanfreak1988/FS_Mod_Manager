import pytest

from fsmodmanager.core.model.update_info import UpdateInfo, version_tuple


@pytest.mark.parametrize("a, b", [
    ("1.0.0.10", "1.0.0.9"),     # numeric, not string, comparison
    ("2.0.0.0", "1.9.9.9"),
    ("1.0.1", "1.0.0.5"),
])
def test_version_tuple_orders_numerically(a: str, b: str) -> None:
    assert version_tuple(a) > version_tuple(b)


def test_version_tuple_tolerates_garbage() -> None:
    assert version_tuple("1.x.0") == (1, 0, 0)
    assert version_tuple("") == (0,)


def _info(local: str, remote: str, found: bool = True, mod_id: str = "123") -> UpdateInfo:
    return UpdateInfo("FS25_A.zip", local, found, remote, mod_id, "fs2025")


def test_has_update_only_when_remote_is_newer() -> None:
    assert _info("1.0.0.0", "1.0.0.1").has_update
    assert not _info("1.0.0.1", "1.0.0.1").has_update
    assert not _info("1.0.0.2", "1.0.0.1").has_update      # local ahead (e.g. beta)


def test_not_found_never_has_update_or_url() -> None:
    info = _info("1.0.0.0", "9.9.9.9", found=False)
    assert not info.has_update
    assert info.url == ""


def test_url_points_at_the_detail_page() -> None:
    assert _info("1", "2").url == "https://www.farming-simulator.com/mod.php?mod_id=123&title=fs2025"


def test_url_is_empty_for_a_non_numeric_id() -> None:
    assert _info("1", "2", mod_id="1/../x").url == ""
