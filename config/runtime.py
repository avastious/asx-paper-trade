"""Runtime settings from environment variables (cloud and local), read by engine/launch.py
and engine/gateway.py. With no variables set everything behaves as before on this PC:
oracle on 127.0.0.1:8765, market on 127.0.0.1:8766, state under <repo>/data, no gateway.

  ASX_DATA_DIR            state folder (live/ and market/ go under it). Default <repo>/data.
                          The Yahoo cache still lives in ingest.yahoo.DATA_DIR (<repo>/data),
                          so in a container mount the volume at /app/data and leave this unset.
  ASX_HTTP_HOST           address the public gateway binds (0.0.0.0 in the cloud). Default 127.0.0.1.
  ASX_HTTP_PORT / PORT    public gateway port. Unset = no gateway (local use: the market
                          service is reached directly on ASX_MARKET_PORT). PORT is the name
                          most hosts set; ASX_HTTP_PORT wins if both are set.
  ASX_MARKET_PORT         market service port, always bound to 127.0.0.1. Default 8766.
  ASX_ORACLE_PORT         oracle service port, always bound to 127.0.0.1. Default 8765.
  ASX_PUBLIC_MODE         1 = the gateway blocks back-end routes, drops "cash" from account
                          opening, caps request bodies and rate-limits writes. Default 0.
  ASX_PUBLIC_BLOCK        comma list of blocked paths in public mode; an entry ending in "*"
                          is a prefix. Default: the back-end chart page and its data series.
  ASX_PUBLIC_BASE_URL     the site's public address, e.g. https://asx.example.org (printed
                          in the log; for links). Default none.
  ASX_TRUST_PROXY         1 = take the client address from X-Forwarded-For (only behind a
                          reverse proxy you run, e.g. Caddy). Default 0.
  ASX_DEMO_FLOW           0 = no paper noise trader. Default 1.
  ASX_OFFLINE             1 = oracle from the cache only. Default 0.
  ASX_BOOTSTRAP_CACHE     1 = before starting, download any missing Yahoo history the live
                          universe needs (free, throttled; a first cloud boot). Default 0.
  ASX_ORACLE_RESTART_AFTER  seconds without a new latest.json before the launcher restarts
                          the oracle (0 = never). Default 600.
  ASX_LOG_FILE            append both services' output here instead of stdout. Default none.

Paper money only: nothing here routes orders anywhere.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

REPO_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = REPO_DIR / "data"            # same as ingest.yahoo.DATA_DIR
DEFAULT_MARKET_PORT = 8766                      # config.market.MARKET_HTTP_PORT
DEFAULT_ORACLE_PORT = 8765                      # config.live.HTTP_PORT
LOCAL_HOST = "127.0.0.1"

# Public mode: paths the gateway refuses. The back-end chart page (/chart) and its data
# series are for the operator; /chart/tickers stays open because the trader page uses it.
# The spot book's routes are off too: the public site trades perps only.
DEFAULT_PUBLIC_BLOCK = ("/chart", "/chart/", "/chart/series", "/chart/trades",
                        "/accounts", "/account", "/orders", "/cancel", "/trades", "/book", "/reference")
# Account-opening routes whose "cash" field is dropped in public mode (the default
# starting balance applies), so nobody can open a paper account with any balance.
ACCOUNT_OPEN_PATHS = ("/accounts", "/perp/accounts")
MAX_BODY_BYTES = 16 * 1024                      # largest POST body accepted in public mode
WRITES_PER_MINUTE_PER_CLIENT = 240              # POSTs per client address per minute (public mode)
MAX_PUBLIC_ACCOUNTS = 5000                      # accounts the public site will open in total
MIN_ACCOUNT_KEY_CHARS = 32                      # the browser's random account key (X-Account-Key)
ACCOUNTS_PER_HOUR_PER_CLIENT = 10               # account openings per client address per hour


class SettingsError(ValueError):
    """An environment variable has a value that cannot be used."""


def _flag(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    v = raw.strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    raise SettingsError(f"{name} must be 1/0, true/false, yes/no or on/off, not {raw!r}")


def _port(env: Mapping[str, str], name: str, default: int | None) -> int | None:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        p = int(raw)
    except ValueError:
        raise SettingsError(f"{name} must be a port number, not {raw!r}") from None
    if not 0 < p < 65536:
        raise SettingsError(f"{name} must be between 1 and 65535, not {p}")
    return p


def _nonneg_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        v = int(raw)
    except ValueError:
        raise SettingsError(f"{name} must be a whole number of seconds, not {raw!r}") from None
    if v < 0:
        raise SettingsError(f"{name} must be >= 0, not {v}")
    return v


@dataclass(frozen=True)
class RuntimeSettings:
    data_dir: Path = DEFAULT_DATA_DIR
    http_host: str = LOCAL_HOST
    public_port: int | None = None
    market_port: int = DEFAULT_MARKET_PORT
    oracle_port: int = DEFAULT_ORACLE_PORT
    public_mode: bool = False
    public_block: tuple[str, ...] = DEFAULT_PUBLIC_BLOCK
    public_base_url: str | None = None
    trust_proxy: bool = False
    demo_flow: bool = True
    offline: bool = False
    bootstrap_cache: bool = False
    oracle_restart_after: int = 600
    log_file: Path | None = None

    # --- derived paths --------------------------------------------------------------------
    @property
    def live_dir(self) -> Path:
        return self.data_dir / "live"

    @property
    def market_dir(self) -> Path:
        return self.data_dir / "market"

    @property
    def oracle_file(self) -> Path:
        return self.live_dir / "latest.json"

    @property
    def account_keys_file(self) -> Path:
        """Hashes of the public accounts' keys (engine/gateway.py). Never the keys themselves."""
        return self.market_dir / "account_keys.json"

    @property
    def custom_data_dir(self) -> bool:
        return self.data_dir.resolve() != DEFAULT_DATA_DIR.resolve()

    @property
    def gateway(self) -> bool:
        return self.public_port is not None

    def site_url(self) -> str:
        """Where a person opens the site: the public base URL, else the gateway, else the market."""
        if self.public_base_url:
            return self.public_base_url.rstrip("/")
        if self.gateway:
            host = "127.0.0.1" if self.http_host in ("0.0.0.0", "::", "") else self.http_host
            return f"http://{host}:{self.public_port}"
        return f"http://{LOCAL_HOST}:{self.market_port}"

    def is_blocked(self, path: str) -> bool:
        """True if `path` (no query string) is refused in public mode."""
        if not self.public_mode:
            return False
        for rule in self.public_block:
            if rule.endswith("*"):
                if path.startswith(rule[:-1]):
                    return True
            elif path == rule:
                return True
        return False


def load(env: Mapping[str, str] | None = None) -> RuntimeSettings:
    """Settings from `env` (default os.environ). Raises SettingsError on a bad value."""
    env = os.environ if env is None else env
    data_dir = Path(env["ASX_DATA_DIR"]).expanduser() if env.get("ASX_DATA_DIR", "").strip() else DEFAULT_DATA_DIR
    public_port = _port(env, "ASX_HTTP_PORT", None)
    if public_port is None:
        public_port = _port(env, "PORT", None)
    market_port = _port(env, "ASX_MARKET_PORT", DEFAULT_MARKET_PORT)
    oracle_port = _port(env, "ASX_ORACLE_PORT", DEFAULT_ORACLE_PORT)
    if market_port == oracle_port:
        raise SettingsError(f"ASX_MARKET_PORT and ASX_ORACLE_PORT are both {market_port}")
    if public_port is not None and public_port in (market_port, oracle_port):
        raise SettingsError(f"the public port {public_port} must differ from the market ({market_port}) "
                            f"and oracle ({oracle_port}) ports, which stay on 127.0.0.1")
    block_raw = env.get("ASX_PUBLIC_BLOCK")
    block = DEFAULT_PUBLIC_BLOCK if block_raw is None else tuple(
        p.strip() for p in block_raw.split(",") if p.strip())
    for p in block:
        if not p.startswith("/"):
            raise SettingsError(f"ASX_PUBLIC_BLOCK entries must start with '/', not {p!r}")
    base = (env.get("ASX_PUBLIC_BASE_URL") or "").strip() or None
    if base is not None and not base.startswith(("http://", "https://")):
        raise SettingsError(f"ASX_PUBLIC_BASE_URL must start with http:// or https://, not {base!r}")
    log = (env.get("ASX_LOG_FILE") or "").strip()
    return RuntimeSettings(
        data_dir=data_dir,
        http_host=(env.get("ASX_HTTP_HOST") or "").strip() or LOCAL_HOST,
        public_port=public_port,
        market_port=market_port,
        oracle_port=oracle_port,
        public_mode=_flag(env, "ASX_PUBLIC_MODE", False),
        public_block=block,
        public_base_url=base,
        trust_proxy=_flag(env, "ASX_TRUST_PROXY", False),
        demo_flow=_flag(env, "ASX_DEMO_FLOW", True),
        offline=_flag(env, "ASX_OFFLINE", False),
        bootstrap_cache=_flag(env, "ASX_BOOTSTRAP_CACHE", False),
        oracle_restart_after=_nonneg_int(env, "ASX_ORACLE_RESTART_AFTER", 600),
        log_file=Path(log).expanduser() if log else None,
    )
