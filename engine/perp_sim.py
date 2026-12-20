"""Phase 3 simulation: the perps (engine/perps.py) with the market-maker bots, synthetic
noise and arbitrage users and leveraged synthetic traders, driven by Phase 1 fair prices
replayed from the cache (the Phase 2 path, engine/sim.py). No network.

    uv run python -m engine.perp_sim --from 2026-12-07 --to 2026-12-18 [--seed 7]

Each one-minute step, in order (only the path up to the current instant is used):
  a. oracle: price, sigma, state and source -> the perp exchange (band, open handover);
  b. arbitrage: bot quotes better than the oracle by > SIM_ARB_EDGE_BPS are hit (p = 0.5);
  c. the bots re-quote the perp books;
  d. noise users: market and limit orders as in Phase 2 (margin accounts, deep pockets);
  e. leveraged traders: an idle trader opens a position at a random stock, side and
     leverage (capped by the state's max) using part of its free margin, cross or
     isolated, and closes it after a random holding time (reduce-only market order);
     a trader whose value falls below 20% of its stake is topped up (a new deposit);
  f. the exchange steps: marks, funding samples (and hourly settlement), liquidations,
     the insurance fund's unwind, ADL.
Results: reports/output/phase3_sim/ (summary.json, mark_by_state.csv, funding_by_state.csv,
liquidations_by_state.csv, liquidations.csv, adl.csv, funding.csv, insurance.csv,
open_handovers.csv, close_1611.csv, insurance_liquidations.png).
"""
import argparse
import json
import math
from collections import Counter
from datetime import date, time
from pathlib import Path

import numpy as np
import pandas as pd

from bots.avellaneda import BotParams
from bots.marketmaker import MarketMakerBot
from config.market import (
    BOTS, SIM_ARB_EDGE_BPS, SIM_ARB_MAX_NOTIONAL, SIM_ARB_PROB, SIM_LIMIT_OFFSET_SIGMAS, SIM_LIMIT_TTL_MINUTES,
    SIM_MARKET_ORDER_PROB, SIM_ORDER_NOTIONAL_MEDIAN, SIM_ORDER_NOTIONAL_SIGMA, SIM_ORDER_RATE_PER_MIN, SIM_SEED,
    SIM_USER_CASH, SIM_USERS,
)
from config.perps import (
    INSURANCE_ACCOUNT, INSURANCE_SEED_CASH, PERP_SIM_HOLD_HOURS, PERP_SIM_ISOLATED_SHARE, PERP_SIM_LEVERAGE_CHOICES, PERP_SIM_MARGIN_USE,
    PERP_SIM_OPEN_RATE_PER_HOUR, PERP_SIM_TRADER_CASH, PERP_SIM_TRADERS,
)
from engine.perps import ISO_SEP, PerpExchange
from engine.reference import reference_from_record
from engine.sim import SIM_DIR, apply_halts, daytime_sigmas, fair_path
from engine.ticks import from_units, round_down, round_up
from session.policy import max_leverage
from session.state import SYDNEY, SessionState, session_state, sydney_date, to_utc

REPORT_DIR = Path(__file__).resolve().parent.parent / "reports" / "output" / "phase3_sim"
STATE_ORDER = [s.value for s in SessionState]
TOPUP_BELOW = 0.2


class PerpSimulation:
    def __init__(self, path: pd.DataFrame, day_sigma, seed: int = SIM_SEED, bots=BOTS,
                 n_traders: int = PERP_SIM_TRADERS, n_users: int = SIM_USERS,
                 insurance_cash: float = INSURANCE_SEED_CASH, leverage_choices=PERP_SIM_LEVERAGE_CHOICES,
                 margin_use=PERP_SIM_MARGIN_USE):
        self.path = path
        self.day_sigma = day_sigma
        self.rng = np.random.default_rng(seed)
        self.tickers = sorted(path["ticker"].unique())
        self.x = PerpExchange(self.tickers, insurance_cash=insurance_cash)
        self.leverage_choices = tuple(leverage_choices)
        self.margin_use = tuple(margin_use)
        first = path.groupby("ticker")["oracle_price"].first()
        fair0 = {tk: float(first[tk]) for tk in self.tickers}
        self.bots = [MarketMakerBot(BotParams(**b), self.x, self.tickers, fair0, 0.0) for b in bots]
        self.bot_names = {b.name for b in self.bots}
        self.users = [f"user{i:02d}" for i in range(n_users)]
        for u in self.users:
            self.x.open_margin_account(u, SIM_USER_CASH)
        self.x.open_margin_account("arb", SIM_USER_CASH * 50)
        self.traders = {f"lev{i:02d}": None for i in range(n_traders)}   # -> (holder, ticker, close_at) or None
        for t in self.traders:
            self.x.open_margin_account(t, PERP_SIM_TRADER_CASH)
        self.refs = {}
        self.user_limits: list[tuple[pd.Timestamp, str, int]] = []
        self.counts = Counter()
        self.marks = []          # (now, ticker, state, oracle, mark, band_lo, band_hi, handover, paused)
        self.steps = []          # (now, state, insurance value, open interest, below_mm_paused)

    # --- step parts ----------------------------------------------------------------------------

    def _oracle(self, now, rows) -> None:
        day = sydney_date(now)
        for rec in rows:
            ref = reference_from_record(rec, self.day_sigma(rec["ticker"], day))
            if ref is None:
                continue
            self.refs[ref.ticker] = ref
            purged = self.x.update_oracle(ref.ticker, ref.price, ref.sigma, now, ref.state, rec["oracle_source"])
            self.counts["purged_outside_band"] += len(purged)

    def _arbitrage(self, now) -> None:
        edge = SIM_ARB_EDGE_BPS / 1e4
        for tk, ref in self.refs.items():
            for side, best, better in (("buy", self.x.best_ask(tk), lambda p: p < ref.price * (1 - edge)),
                                       ("sell", self.x.best_bid(tk), lambda p: p > ref.price * (1 + edge))):
                if best is None or not better(best) or self.rng.random() >= SIM_ARB_PROB:
                    continue
                book = self.x.depth(tk, levels=50)["asks" if side == "buy" else "bids"]
                qty = min(sum(q for p, q, _ in book if better(p)), int(SIM_ARB_MAX_NOTIONAL / ref.price))
                if qty > 0:
                    self.x.place("arb", tk, side, qty, now, order_type="market")
                    self.counts["arb_orders"] += 1

    def _bots(self, now) -> None:
        for bot in self.bots:
            for tk, ref in self.refs.items():
                bot.refresh(tk, ref, now)

    def _noise(self, now, step_seconds: float) -> None:
        for tk, ref in self.refs.items():
            rate = SIM_ORDER_RATE_PER_MIN[ref.state.value] * step_seconds / 60
            for _ in range(self.rng.poisson(rate)):
                user = self.users[self.rng.integers(len(self.users))]
                side = "buy" if self.rng.random() < 0.5 else "sell"
                qty = max(1, int(SIM_ORDER_NOTIONAL_MEDIAN * math.exp(self.rng.normal(0, SIM_ORDER_NOTIONAL_SIGMA))
                                 / ref.price))
                if self.rng.random() < SIM_MARKET_ORDER_PROB:
                    r = self.x.place(user, tk, side, qty, now, order_type="market")
                else:
                    px = ref.price * math.exp(self.rng.normal(0, SIM_LIMIT_OFFSET_SIGMAS * ref.sigma))
                    lo, hi = self.x.band(tk)
                    units = round_down(min(max(px, lo), hi)) if side == "buy" else round_up(min(max(px, lo), hi))
                    units = min(max(units, round_up(lo)), round_down(hi))
                    r = self.x.place(user, tk, side, qty, now, price=from_units(units))
                    if r.ok and r.order.remaining:
                        self.user_limits.append((now, user, r.order.id))
                self.counts["noise_orders"] += 1
                self.counts["noise_rejects"] += int(not r.ok)
        ttl = pd.Timedelta(minutes=SIM_LIMIT_TTL_MINUTES)
        keep = []
        for t0, user, oid in self.user_limits:
            if now - t0 >= ttl:
                self.x.cancel(user, oid, now)
            elif self.x.order(oid) is not None and self.x.order(oid).status in ("open", "partial"):
                keep.append((t0, user, oid))
        self.user_limits = keep

    def _trader_value(self, t: str) -> float:
        subs = [f"{t}{ISO_SEP}{tk}" for tk in self.tickers]
        return self.x.value(t) + sum(self.x.value(s) for s in subs if s in self.x.accounts)

    def _traders(self, now, step_seconds: float) -> None:
        p_open = 1 - math.exp(-PERP_SIM_OPEN_RATE_PER_HOUR * step_seconds / 3600)
        for t, held in self.traders.items():
            if held is not None:
                holder, tk, close_at = held
                q = self.x.accounts[holder].positions.get(tk, 0)
                if q == 0:                                   # liquidated (or taken over)
                    self.traders[t] = None
                    self.counts["trader_positions_lost"] += 1
                elif now >= close_at and tk in self.x.refs:
                    r = self.x.place(holder, tk, "sell" if q > 0 else "buy", abs(q), now, order_type="market",
                                     reduce_only=True)
                    if r.ok and self.x.accounts[holder].positions.get(tk, 0) == 0:
                        self.traders[t] = None
                        self.counts["trader_closes"] += 1
                continue
            if not any(self.x.accounts[t].positions.values()) and self._trader_value(t) < TOPUP_BELOW * PERP_SIM_TRADER_CASH:
                self.x.deposit(t, PERP_SIM_TRADER_CASH - max(0.0, self._trader_value(t)))
                self.counts["trader_topups"] += 1
            if self.rng.random() >= p_open:
                continue
            tk = self.tickers[self.rng.integers(len(self.tickers))]
            if tk not in self.x.refs:
                continue
            ref = self.refs[tk]
            lev = min(int(self.rng.choice(self.leverage_choices)), self.x.max_leverage_of(tk))
            use = self.rng.uniform(*self.margin_use)
            free = self.x.value(t) - self.x.initial_required(t)
            qty = int(free * use * lev / ref.price)
            if qty <= 0:
                continue
            side = "buy" if self.rng.random() < 0.5 else "sell"
            iso = bool(self.rng.random() < PERP_SIM_ISOLATED_SHARE)
            r = self.x.place_perp(t, tk, side, qty, now, order_type="market", leverage=lev, isolated=iso)
            self.counts["trader_open_attempts"] += 1
            holder = f"{t}{ISO_SEP}{tk}" if iso else t
            if r.ok and self.x.accounts[holder].positions.get(tk, 0):
                hold = math.exp(self.rng.uniform(math.log(PERP_SIM_HOLD_HOURS[0]), math.log(PERP_SIM_HOLD_HOURS[1])))
                self.traders[t] = (holder, tk, now + pd.Timedelta(hours=hold))
                self.counts["trader_opens"] += 1
                self.counts[f"trader_opens_{lev}x"] += 1

    def _sample(self, now) -> None:
        for tk, o in self.x.oracle.items():
            r = self.x.refs.get(tk)
            tr = self.x.trackers.get(tk)
            self.marks.append((now, tk, o["state"], o["price"], self.x.mark(tk), r["band_lo"], r["band_hi"],
                               bool(tr is not None and tr.in_handover(now)), self.x.liquidations_paused(tk, now),
                               self.x.best_bid(tk), self.x.best_ask(tk)))
        paused_below = 0
        for a in self.x.margin_accounts():
            held = [tk for tk, q in self.x.accounts[a].positions.items() if q]
            if held and any(self.x.liquidations_paused(tk, now) for tk in held) and self.x.below_maintenance(a):
                paused_below += 1
        st = Counter(o["state"] for o in self.x.oracle.values()).most_common(1)[0][0]
        oi = sum(q * self.x.mark(tk) for a in self.x.accounts.values() for tk, q in a.positions.items() if q > 0)
        self.steps.append((now, st, self.x.value(INSURANCE_ACCOUNT), oi, paused_below))

    def run(self, verbose: bool = True) -> "PerpSimulation":
        steps = sorted(self.path["now"].unique())
        step_seconds = (steps[1] - steps[0]).total_seconds() if len(steps) > 1 else 60.0
        groups = {t: g for t, g in self.path.groupby("now")}
        last_day = None
        for now in steps:
            now = to_utc(now)
            if verbose and sydney_date(now) != last_day:
                last_day = sydney_date(now)
                print(f"  simulating {last_day}", flush=True)
            self._oracle(now, groups[now].to_dict("records"))
            self._arbitrage(now)
            self._bots(now)
            self._noise(now, step_seconds)
            self._traders(now, step_seconds)
            self.x.step(now)
            self._sample(now)
        return self


# --- results ----------------------------------------------------------------------------------------

def _syd(ts) -> pd.Series:
    return pd.to_datetime(ts, utc=True).dt.tz_convert(SYDNEY)


def mark_table(marks: pd.DataFrame) -> pd.DataFrame:
    m = marks.copy()
    m["dev_bps"] = 1e4 * np.log(m["mark"] / m["oracle"])
    m["at_edge"] = (np.isclose(m["mark"], m["band_lo"], rtol=1e-9) | np.isclose(m["mark"], m["band_hi"], rtol=1e-9))
    m = m.sort_values(["ticker", "now"])
    m["step_bps"] = 1e4 * np.log(m["mark"] / m.groupby("ticker")["mark"].shift()).abs()
    rows = []
    for st, g in m.groupby("state"):
        rows.append({"state": st, "stock_minutes": len(g), "mark_minus_oracle_mean_bps": g["dev_bps"].mean(),
                     "abs_median_bps": g["dev_bps"].abs().median(), "abs_p90_bps": g["dev_bps"].abs().quantile(0.9),
                     "abs_max_bps": g["dev_bps"].abs().max(), "at_band_edge_pct": 100 * g["at_edge"].mean(),
                     "mark_step_p99_bps": g["step_bps"].quantile(0.99)})
    out = pd.DataFrame(rows).set_index("state")
    return out.loc[[s for s in STATE_ORDER if s in out.index]].round(2)


def funding_table(funding: pd.DataFrame) -> pd.DataFrame:
    f = funding.copy()
    f["rate_bps"] = 1e4 * f["rate"]
    rows = []
    for st, g in f.groupby("state"):
        rows.append({"state": st, "stock_hours": len(g), "rate_mean_bps_per_h": g["rate_bps"].mean(),
                     "abs_median_bps_per_h": g["rate_bps"].abs().median(),
                     "abs_p90_bps_per_h": g["rate_bps"].abs().quantile(0.9),
                     "capped_pct": 100 * (g["rate"].abs() >= 0.001 - 1e-12).mean(),
                     "paid_by_longs_aud": g["paid_by_longs"].sum()})
    out = pd.DataFrame(rows).set_index("state")
    return out.loc[[s for s in STATE_ORDER if s in out.index]].round(3)


def liquidation_tables(liq: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    if liq.empty:
        return pd.DataFrame(), pd.DataFrame()
    by_kind = liq.groupby("kind").agg(events=("account", "size"), qty=("qty_closed", "sum"),
                                      notional_aud=("notional_closed", "sum"), deficit_aud=("deficit", "sum"))
    by_state = liq.pivot_table(index="state", columns="kind", values="notional_closed", aggfunc="size", fill_value=0)
    by_state["notional_aud"] = liq.groupby("state")["notional_closed"].sum()
    return by_kind.round(0), by_state.round(0)


def open_handovers(marks: pd.DataFrame, liq: pd.DataFrame, paths: pd.DataFrame) -> pd.DataFrame:
    """Per stock and day: the step the oracle switched to the open print, the oracle gap,
    the mark's distance at the switch and how long it took to come within 5 bps."""
    p = paths.sort_values(["ticker", "now"])
    prev = p.groupby("ticker")["oracle_source"].shift()
    sw = p[(p["oracle_source"] == "asx_open_print") & prev.isin(["hold_auction", "hold_awaiting_open_print"])]
    m = marks.set_index(["ticker", "now"]).sort_index()
    rows = []
    for _, r in sw.iterrows():
        tk, t = r["ticker"], r["now"]
        before = m.loc[tk].loc[:t - pd.Timedelta(seconds=1)].iloc[-1]
        after = m.loc[tk].loc[t:t + pd.Timedelta(minutes=30)]
        dev = (1e4 * np.log(after["mark"] / after["oracle"])).abs()
        close = dev[dev <= 5.0]
        rows.append({"ticker": tk, "switch": t, "oracle_gap_bps": 1e4 * math.log(r["oracle_price"] / before["oracle"]),
                     "mark_vs_new_oracle_at_switch_bps": float(dev.iloc[0]),
                     "minutes_to_within_5bps": None if close.empty else (close.index[0] - t).total_seconds() / 60,
                     "liquidations_next_30min": 0 if liq.empty else int(
                         ((liq["time"] >= t) & (liq["time"] < t + pd.Timedelta(minutes=30))
                          & liq["tickers"].apply(lambda x: tk in x)).sum())})
    return pd.DataFrame(rows)


def close_1611(steps: pd.DataFrame, liq: pd.DataFrame, marks: pd.DataFrame) -> pd.DataFrame:
    """Per trading day: liquidations at the 16:11 step (10x -> 5x) and in the 30 minutes after,
    and the oracle and mark moves at that step."""
    s = steps.sort_values("now")
    prev = s["state"].shift()
    hits = s[(s["state"] == "overnight") & (prev == "closing_auction")]
    rows = []
    for t in hits["now"]:
        at = marks[marks["now"] == t].set_index("ticker")
        before = marks[marks["now"] == t - pd.Timedelta(minutes=1)].set_index("ticker")
        jo = (1e4 * np.log(at["oracle"] / before["oracle"])).abs()
        jm = (1e4 * np.log(at["mark"] / before["mark"])).abs()
        win = liq[(liq["time"] >= t) & (liq["time"] < t + pd.Timedelta(minutes=30))] if not liq.empty else liq
        first = liq[liq["time"] == t] if not liq.empty else liq
        rows.append({"step": t, "liquidations_at_1611": len(first),
                     "notional_at_1611_aud": 0.0 if first.empty else first["notional_closed"].sum(),
                     "liquidations_1611_to_1641": len(win),
                     "kinds": "" if win.empty else ",".join(f"{k}:{v}" for k, v in win["kind"].value_counts().items()),
                     "oracle_jump_median_bps": jo.median(), "oracle_jump_max_bps": jo.max(),
                     "mark_jump_median_bps": jm.median(), "mark_jump_max_bps": jm.max()})
    return pd.DataFrame(rows)


def drop_instants(times) -> list[pd.Timestamp]:
    """Steps at which the calendar's max leverage drops (16:11 10x -> 5x, Saturday or holiday
    00:00 5x -> 3x), from the session state of a generic ticker."""
    times = sorted(pd.to_datetime(pd.Series(times), utc=True).unique())
    levs = [max_leverage(session_state(t, "")) for t in times]
    return [t for t, a, b in zip(times[1:], levs, levs[1:]) if b < a]


def liquidation_timing(liq: pd.DataFrame, times) -> dict:
    """Liquidation events by time since the last leverage drop: at the drop step, within 30
    minutes after, 30 to 60 minutes after, or other; plus the most events in one step."""
    drops = drop_instants(times)
    out = {"at_drop": 0, "0_30min_after": 0, "30_60min_after": 0, "other": 0, "max_events_in_one_minute": 0,
           "by_drop": {"16:11": 0, "00:00": 0}}
    if liq.empty:
        return out
    t = pd.to_datetime(liq["time"], utc=True)
    for ev in t:
        prior = [d for d in drops if d <= ev]
        mins = None if not prior else (ev - prior[-1]).total_seconds() / 60
        if mins is not None and mins < 60:
            label = prior[-1].tz_convert(SYDNEY).strftime("%H:%M")
            out["by_drop"][label] = out["by_drop"].get(label, 0) + 1
        if mins == 0:
            out["at_drop"] += 1
        elif mins is not None and mins < 30:
            out["0_30min_after"] += 1
        elif mins is not None and mins < 60:
            out["30_60min_after"] += 1
        else:
            out["other"] += 1
    out["max_events_in_one_minute"] = int(t.dt.floor("min").value_counts().max())
    return out


def plot(steps: pd.DataFrame, liq: pd.DataFrame, out: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    colors = {"partial": "#257de0", "full": "#00b894", "partial_backstop": "#8e6bd8", "backstop": "#f47230",
              "adl": "#f2a600"}
    text, text2 = "#191919", "#666666"
    fig, axes = plt.subplots(2, 1, figsize=(11, 6.5), sharex=True)
    t = steps["now"].dt.tz_convert(SYDNEY)
    axes[0].plot(t, steps["insurance"] / 1e3, color="#257de0", linewidth=1.4)
    axes[0].set_ylabel("insurance fund, A$ thousand", color=text2)
    axes[0].set_title("Insurance fund and cumulative liquidated notional, simulated", color=text, loc="left")
    if not liq.empty:
        for kind, g in liq.sort_values("time").groupby("kind"):
            tt = g["time"].dt.tz_convert(SYDNEY)
            axes[1].step(tt, g["notional_closed"].cumsum() / 1e3, where="post", color=colors.get(kind, "#888888"),
                         linewidth=1.3, label=kind)
            axes[1].annotate(kind, (tt.iloc[-1], g["notional_closed"].sum() / 1e3), xytext=(4, 0),
                             textcoords="offset points", va="center", fontsize=8, color=text)
    axes[1].set_ylabel("liquidated notional, A$ thousand", color=text2)
    for ax in axes:
        ax.grid(axis="y", color="#eeeeee")
        for sp in ("top", "right"):
            ax.spines[sp].set_visible(False)
        ax.tick_params(colors=text2)
    axes[1].xaxis.set_major_formatter(mdates.DateFormatter("%a %d", tz=SYDNEY))
    fig.tight_layout()
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=110)
    plt.close(fig)


def write_results(sim: PerpSimulation, out_dir: Path = REPORT_DIR) -> dict:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    x = sim.x
    marks = pd.DataFrame(sim.marks, columns=["now", "ticker", "state", "oracle", "mark", "band_lo", "band_hi",
                                             "handover", "paused", "bid", "ask"])
    steps = pd.DataFrame(sim.steps, columns=["now", "state", "insurance", "open_interest", "below_mm_paused"])
    liq = pd.DataFrame(x.liquidation_log)
    if not liq.empty:
        liq["time"] = pd.to_datetime(liq["time"], utc=True)
    adl = pd.DataFrame(x.adl_log)
    funding = pd.DataFrame(x.funding_log)
    mt = mark_table(marks)
    ft = funding_table(funding) if not funding.empty else pd.DataFrame()
    lk, ls = liquidation_tables(liq)
    oh = open_handovers(marks, liq, sim.path)
    c1611 = close_1611(steps, liq, marks)
    mt.to_csv(out_dir / "mark_by_state.csv")
    ft.to_csv(out_dir / "funding_by_state.csv")
    ls.to_csv(out_dir / "liquidations_by_state.csv")
    liq.to_csv(out_dir / "liquidations.csv", index=False)
    adl.to_csv(out_dir / "adl.csv", index=False)
    funding.to_csv(out_dir / "funding.csv", index=False)
    steps[["now", "insurance", "open_interest", "below_mm_paused"]].to_csv(out_dir / "insurance.csv", index=False)
    oh.to_csv(out_dir / "open_handovers.csv", index=False)
    c1611.to_csv(out_dir / "close_1611.csv", index=False)
    plot(steps, liq, out_dir / "insurance_liquidations.png")
    ins = steps["insurance"]
    traders = [t for t in sim.traders]
    summary = {
        "steps": int(steps["now"].nunique()), "tickers": len(sim.tickers),
        "conservation": {"cash_sum_equals_deposits": x.total_value_units() == x.deposits_units,
                         "net_positions_zero": all(v == 0 for v in x.net_positions().values()),
                         "deposits_aud": x.deposits_units / 1000},
        "insurance_fund_aud": {"start": float(ins.iloc[0]), "end": float(ins.iloc[-1]), "min": float(ins.min()),
                               "max": float(ins.max()), "fees_collected": x.fees_units / 1000,
                               "deficits_paid": float(liq.loc[liq["kind"] == "backstop", "deficit"].sum())
                               if not liq.empty else 0.0,
                               "end_positions": {tk: q for tk, q in x.accounts[INSURANCE_ACCOUNT].positions.items() if q}},
        "liquidations": {} if liq.empty else {k: {"events": int(v["events"]), "notional_aud": float(v["notional_aud"]),
                                                  "deficit_aud": float(v["deficit_aud"])}
                                              for k, v in lk.to_dict("index").items()},
        "adl": {"fills": len(adl), "events": int((liq["kind"] == "adl").sum()) if not liq.empty else 0,
                "qty": int(adl["qty"].sum()) if not adl.empty else 0,
                "notional_aud": float((adl["qty"] * adl["price"]).sum()) if not adl.empty else 0.0},
        "funding": {"stock_hours": len(funding),
                    "capped_pct": float(100 * (funding["rate"].abs() >= 0.001 - 1e-12).mean()) if len(funding) else 0.0},
        "paused_steps_with_accounts_below_maintenance": int((steps["below_mm_paused"] > 0).sum()),
        "liquidation_timing": liquidation_timing(liq, steps["now"]),
        "traders": {"n": len(traders), **{k: v for k, v in sim.counts.items() if k.startswith("trader")}},
        "noise_orders": sim.counts["noise_orders"], "noise_rejects": sim.counts["noise_rejects"],
        "arb_orders": sim.counts["arb_orders"], "trades": len(x.trades()),
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=1, default=str), encoding="utf-8")
    return {"mark": mt, "funding": ft, "liq_kind": lk, "liq_state": ls, "open": oh, "close_1611": c1611,
            "summary": summary}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--from", dest="start", type=date.fromisoformat, default=date(2026, 12, 7))
    parser.add_argument("--to", dest="end", type=date.fromisoformat, default=date(2026, 12, 18))
    parser.add_argument("--seed", type=int, default=SIM_SEED)
    parser.add_argument("--no-halts", action="store_true")
    parser.add_argument("--out", type=Path, default=REPORT_DIR)
    parser.add_argument("--insurance-seed", type=float, default=INSURANCE_SEED_CASH, help="stress: e.g. 0")
    parser.add_argument("--leverage-choices", type=int, nargs="+", default=list(PERP_SIM_LEVERAGE_CHOICES))
    parser.add_argument("--margin-use", type=float, nargs=2, default=list(PERP_SIM_MARGIN_USE))
    args = parser.parse_args()
    print(f"fair-price path {args.start} to {args.end} (cache: {SIM_DIR})")
    path = fair_path(args.start, args.end, 60)
    if not args.no_halts:
        path = apply_halts(path)
    days = sorted({sydney_date(t) for t in path["now"].unique()})
    sig = daytime_sigmas(sorted(path["ticker"].unique()), days)
    sim = PerpSimulation(path, lambda tk, d: sig[(tk, d)], seed=args.seed, insurance_cash=args.insurance_seed,
                         leverage_choices=args.leverage_choices, margin_use=args.margin_use).run()
    res = write_results(sim, args.out)
    pd.set_option("display.width", 200)
    print("\nmark vs oracle by state\n" + res["mark"].to_string())
    print("\nfunding by state\n" + res["funding"].to_string())
    print("\nliquidations by kind\n" + res["liq_kind"].to_string())
    print("\nliquidations by state\n" + res["liq_state"].to_string())
    print("\n16:11\n" + res["close_1611"].to_string())
    oh = res["open"]
    if not oh.empty:
        print("\nopen handovers\n" + oh.describe().round(2).to_string())
    print("\n" + json.dumps(res["summary"], indent=1, default=str))
    print(f"\nresults in {args.out}")


if __name__ == "__main__":
    main()
