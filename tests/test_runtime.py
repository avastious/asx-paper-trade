"""config/runtime.py: settings from environment variables."""
from pathlib import Path

import pytest

from config.runtime import DEFAULT_DATA_DIR, DEFAULT_PUBLIC_BLOCK, SettingsError, load


def test_defaults_match_local_use():
    s = load({})
    assert s.data_dir == DEFAULT_DATA_DIR and not s.custom_data_dir
    assert s.http_host == "127.0.0.1" and s.public_port is None and not s.gateway
    assert (s.market_port, s.oracle_port) == (8766, 8765)
    assert not s.public_mode and s.demo_flow and not s.offline and not s.bootstrap_cache
    assert s.oracle_restart_after == 600 and s.log_file is None
    assert s.site_url() == "http://127.0.0.1:8766"
    assert s.oracle_file == DEFAULT_DATA_DIR / "live" / "latest.json"


def test_defaults_agree_with_service_config():
    from config.live import HTTP_PORT
    from config.market import MARKET_HTTP_PORT
    from ingest.yahoo import DATA_DIR
    s = load({})
    assert (s.oracle_port, s.market_port, s.data_dir) == (HTTP_PORT, MARKET_HTTP_PORT, DATA_DIR)


def test_cloud_settings(tmp_path):
    s = load({"ASX_DATA_DIR": str(tmp_path), "ASX_HTTP_HOST": "0.0.0.0", "PORT": "8080",
              "ASX_PUBLIC_MODE": "1", "ASX_DEMO_FLOW": "no", "ASX_BOOTSTRAP_CACHE": "true",
              "ASX_PUBLIC_BASE_URL": "https://asx.example.org/", "ASX_ORACLE_RESTART_AFTER": "0"})
    assert s.custom_data_dir and s.market_dir == tmp_path / "market" and s.live_dir == tmp_path / "live"
    assert s.gateway and s.public_port == 8080 and s.http_host == "0.0.0.0"
    assert s.public_mode and not s.demo_flow and s.bootstrap_cache and s.oracle_restart_after == 0
    assert s.site_url() == "https://asx.example.org"


def test_asx_http_port_wins_over_port():
    assert load({"PORT": "8080", "ASX_HTTP_PORT": "9000"}).public_port == 9000


def test_site_url_from_gateway():
    assert load({"ASX_HTTP_HOST": "0.0.0.0", "ASX_HTTP_PORT": "8080"}).site_url() == "http://127.0.0.1:8080"


@pytest.mark.parametrize("env", [
    {"PORT": "abc"}, {"PORT": "0"}, {"PORT": "70000"},
    {"PORT": "8766"},                                    # clashes with the market's own port
    {"ASX_MARKET_PORT": "9000", "ASX_ORACLE_PORT": "9000"},
    {"ASX_PUBLIC_MODE": "maybe"},
    {"ASX_PUBLIC_BLOCK": "chart"},
    {"ASX_PUBLIC_BASE_URL": "asx.example.org"},
    {"ASX_ORACLE_RESTART_AFTER": "-5"},
])
def test_bad_values_raise(env):
    with pytest.raises(SettingsError):
        load(env)


def test_public_block_rules():
    s = load({"ASX_PUBLIC_MODE": "1"})
    assert s.public_block == DEFAULT_PUBLIC_BLOCK
    for p in ("/chart", "/chart/", "/chart/series", "/chart/trades"):
        assert s.is_blocked(p)
    for p in ("/trade", "/chart/tickers", "/perp/reference", "/health", "/perp/orders"):
        assert not s.is_blocked(p)
    assert not load({}).is_blocked("/chart")                       # only in public mode
    custom = load({"ASX_PUBLIC_MODE": "1", "ASX_PUBLIC_BLOCK": "/admin*, /chart"})
    assert custom.is_blocked("/admin/x") and custom.is_blocked("/chart") and not custom.is_blocked("/chart/series")
    assert not load({"ASX_PUBLIC_MODE": "1", "ASX_PUBLIC_BLOCK": ""}).is_blocked("/chart")


def test_log_file(tmp_path):
    assert load({"ASX_LOG_FILE": str(tmp_path / "x.log")}).log_file == Path(tmp_path / "x.log")
