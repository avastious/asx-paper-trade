"""Phase 4 wider universe: stages, groups, US listings and the polite one-off downloader.
The downloader is tested with fake fetchers; nothing here touches Yahoo."""
from config.universe import (
    ASX_STOCKS, BAND_GROUPS, LIVE_UNIVERSE_DEFAULT, SECTORS, SIZE_BANDS, UNIVERSES, US_LISTINGS,
)
from config.universe_asx200 import ASX200
from ingest.universe import download_missing


def test_stages_keep_the_original_15_first_and_have_no_duplicates():
    assert len(ASX200) == 200 and len({r[0] for r in ASX200}) == 200
    for name, stocks in UNIVERSES.items():
        assert stocks[:15] == ASX_STOCKS and len(set(stocks)) == len(stocks), name
    assert len(UNIVERSES["top50"]) == 50
    assert set(UNIVERSES["top50"]) <= set(UNIVERSES["asx200"])
    assert UNIVERSES["original15"] == ASX_STOCKS and LIVE_UNIVERSE_DEFAULT in UNIVERSES


def test_every_member_has_a_sector_size_band_and_band_group():
    for t in UNIVERSES["asx200"]:
        assert t in SECTORS and t in SIZE_BANDS and t in BAND_GROUPS
    assert BAND_GROUPS["CBA.AX"] == "banks_fin"                 # Phase 0 groups unchanged
    assert BAND_GROUPS["QBE.AX"] == "sec_financials"


def test_us_listings_only_for_members():
    assert set(US_LISTINGS) <= set(UNIVERSES["asx200"])
    assert US_LISTINGS["BHP.AX"] == "BHP" and US_LISTINGS["RMD.AX"] == "RMD"


class Limited(Exception):
    pass


def test_downloader_skips_cached_retries_once_on_rate_limit_then_stops(tmp_path, monkeypatch):
    import ingest.universe as iu
    monkeypatch.setattr(iu, "_cache_path", lambda kind, name: tmp_path / f"{kind}_{name}.csv")
    (tmp_path / "daily_CBA.AX.csv").write_text("cached")
    calls, slept = [], []

    def daily(name, period):
        calls.append(name)
        if name == "BAD.AX":
            raise RuntimeError("Yahoo returned no data")
        if name.startswith("RL"):
            raise Limited("Too Many Requests. Rate limited.")
        return None

    res = download_missing(["CBA.AX", "NEW1.AX", "BAD.AX"], fetch_daily_fn=daily, sleep=slept.append)
    assert "CBA.AX" in res["cached"] and "CBA.AX" not in calls     # cached file: never re-downloaded
    assert res["downloaded"] == ["NEW1.AX"] and "BAD.AX" in res["failed"] and res["stopped"] is None
    calls.clear()
    res = download_missing(["RL1.AX", "NEW2.AX"], fetch_daily_fn=daily, sleep=slept.append, wait=5)
    assert calls == ["RL1.AX", "RL1.AX"]                          # one retry after waiting, then stop
    assert res["stopped"] and "NEW2.AX" not in calls and 5 in slept


def test_codes_starting_with_a_digit_open_with_the_first_group():
    """ASX's staggered open puts codes starting 0-9 in the first group, with A-B."""
    from session.state import open_group

    assert open_group("360.AX", "single") == "A-Z"
    assert open_group("4DX.AX", "staggered") == open_group("ANZ.AX", "staggered") == "A-B"
