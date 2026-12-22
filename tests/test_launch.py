"""engine/launch.py: commands, restart backoff, oracle watchdog, first-boot download."""
import os
import time

from config.runtime import load
from engine import launch


def test_default_commands_unchanged():
    cmds = launch.build_commands(load({}), python="py")
    assert cmds["oracle"] == ["py", "-m", "oracle.service", "--port", "8765"]
    assert cmds["market"] == ["py", "-m", "engine.service", "--port", "8766", "--demo-flow"]


def test_commands_follow_settings(tmp_path):
    s = load({"ASX_DATA_DIR": str(tmp_path), "ASX_DEMO_FLOW": "0", "ASX_OFFLINE": "1", "ASX_MARKET_PORT": "9100"})
    cmds = launch.build_commands(s, python="py")
    assert cmds["oracle"] == ["py", "-m", "oracle.service", "--port", "8765", "--offline",
                              "--out", str(tmp_path / "live")]
    assert cmds["market"] == ["py", "-m", "engine.service", "--port", "9100",
                              "--store", str(tmp_path / "market"), "--oracle", str(tmp_path / "live" / "latest.json")]


def test_service_parsers_accept_the_flags():
    """The flags the launcher passes exist on the services (checked from their --help)."""
    import subprocess
    import sys
    for mod, flags in (("oracle.service", ("--port", "--out", "--offline")),
                       ("engine.service", ("--port", "--store", "--oracle", "--demo-flow"))):
        out = subprocess.run([sys.executable, "-m", mod, "--help"], capture_output=True, text=True, timeout=120).stdout
        for f in flags:
            assert f in out, (mod, f)


def test_restart_backoff():
    assert [launch.restart_delay(n) for n in (1, 2, 3, 4, 5, 6, 10)] == [10, 20, 40, 80, 160, 300, 300]


def test_oracle_staleness(tmp_path):
    f = tmp_path / "latest.json"
    now = time.time()
    assert not launch.oracle_is_stale(f, now - 100, now, 600)       # still in its grace period
    assert launch.oracle_is_stale(f, now - 700, now, 600)           # never published
    f.write_text("{}")
    os.utime(f, (now - 30, now - 30))
    assert not launch.oracle_is_stale(f, now - 700, now, 600)
    os.utime(f, (now - 900, now - 900))
    assert launch.oracle_is_stale(f, now - 700, now, 600)
    assert not launch.oracle_is_stale(f, now - 700, now, 0)          # watchdog off


class FakeProc:
    def __init__(self, cmd):
        self.cmd, self.returncode, self.signals = cmd, None, []

    def poll(self):
        return self.returncode

    def send_signal(self, sig):
        self.signals.append(sig)
        self.returncode = 0

    def terminate(self):
        self.signals.append("term")
        self.returncode = 0

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


def test_supervisor_restarts_with_backoff():
    t = [0.0]
    started = []

    def popen(cmd, **kw):
        p = FakeProc(cmd)
        started.append(p)
        return p
    sup = launch.Supervisor({"oracle": ["o"], "market": ["m"]}, popen=popen, clock=lambda: t[0], wall=lambda: t[0])
    sup.start("oracle")
    sup.start("market")
    started[1].returncode = 1          # market crashes at once
    t[0] = 1
    sup.poll()
    assert len(started) == 2 and sup.restart_at["market"] == 11
    t[0] = 10.5
    sup.poll()
    assert len(started) == 2
    t[0] = 11
    sup.poll()
    assert len(started) == 3 and started[2].cmd == ["m"] and started[0].poll() is None
    started[2].returncode = 1          # crashes again quickly: 20 s
    t[0] = 12
    sup.poll()
    assert sup.restart_at["market"] == 32
    t[0] = 32
    sup.poll()
    t[0] = 32 + launch.STABLE_SECONDS  # runs a long time, then stops: back to 10 s
    started[3].returncode = 0
    sup.poll()
    assert sup.restart_at["market"] == t[0] + 10


def test_supervisor_pre_start_hook_and_stop_all():
    calls = []
    sup = launch.Supervisor({"oracle": ["o"]}, popen=lambda cmd, **kw: FakeProc(cmd),
                            pre_start={"oracle": lambda: calls.append("hook")})
    sup.start("oracle")
    assert calls == ["hook"]
    p = sup.procs["oracle"]
    sup.stop_all()
    assert p.returncode is not None and p.signals      # asked to stop (SIGINT on POSIX)


def test_ensure_cache_downloads_only_missing():
    state = {"missing": (["AAA.AX"], ["ES=F"])}
    got = []

    def download(tickers, drivers):
        got.append((tickers, drivers))
        state["missing"] = ([], [])
        return {"downloaded": tickers + drivers, "failed": {}, "stopped": None}
    assert launch.ensure_cache(download=download, missing=lambda: state["missing"])
    assert got == [(["AAA.AX"], ["ES=F"])]
    got.clear()
    assert launch.ensure_cache(download=download, missing=lambda: ([], []))
    assert got == []                    # nothing missing: no network
    assert not launch.ensure_cache(download=lambda t, d: {"stopped": "rate limited"},
                                   missing=lambda: (["AAA.AX"], []))


def test_sigterm_stops_the_first_boot_download(monkeypatch):
    """Found on Linux: systemd waited 45 s, then killed a launcher that was still downloading."""
    import threading

    import pytest

    stop = threading.Event()
    asked = []

    def download(tickers, drivers, sleep):
        for t in tickers:
            asked.append(t)
            if t == "B":
                stop.set()                 # SIGTERM arrives during the second download
            sleep(0)
    with pytest.raises(launch.Stopping):
        launch.ensure_cache(download=download, missing=lambda: (["A", "B", "C"], []), stop=stop)
    assert asked == ["A", "B"]


def test_main_serves_the_gateway_before_the_download_and_starts_nothing_after_sigterm(monkeypatch):
    import signal

    order = []

    class Gw:
        def shutdown(self):
            order.append("gateway stopped")

    def ensure(stop):
        order.append("download")
        signal.raise_signal(signal.SIGTERM)
        raise launch.Stopping
    monkeypatch.setattr(launch, "load", lambda: load({"PORT": "18080", "ASX_BOOTSTRAP_CACHE": "1"}))
    monkeypatch.setattr("engine.gateway.start_gateway", lambda s: order.append("gateway") or Gw())
    monkeypatch.setattr(launch, "ensure_cache", ensure)
    monkeypatch.setattr(launch.subprocess, "Popen", lambda *a, **k: order.append("service"))
    old = signal.getsignal(signal.SIGTERM)
    try:
        launch.main([])
    finally:
        signal.signal(signal.SIGTERM, old)
    assert order == ["gateway", "download", "gateway stopped"]
