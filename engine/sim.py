"""Phase 2 simulation: bots plus synthetic users on the paper exchange, driven by
Phase 1 fair prices replayed from the cache. No network.

    uv run python -m engine.sim --from 2026-12-07 --to 2026-12-18 [--step 60] [--seed 7]

1. Fair-price path. FairPriceEngine (oracle/engine.py) is evaluated on the cache every
   `step` seconds over the Sydney dates [from, to] for the 15 stocks, exactly as the
   live service would (data strictly before each instant). The path is cached in
   data/sim/fair_<from>_<to>_<step>s.csv.gz.
2. Each step, in this order (everything uses only the path up to the current instant):
   a. references: oracle price and sigma (engine/reference.py) -> exchange band
      (resting orders now outside the band are cancelled);
   b. arbitrage users: a resting bot quote that is better than the new reference by more
      than SIM_ARB_EDGE_BPS is hit with probability SIM_ARB_PROB (the oracle is public,
      so this is the pick-off risk of quotes that have not refreshed yet);
   c. bots refresh (every step is >= 1 s, so every bot re-quotes every stock);
   d. the book is sampled (spread, mid against reference);
   e. noise users: Poisson arrivals per stock at a state-dependent rate, market or limit,
      random side, lognormal notional; limit prices scatter around the reference by
      sigma; limit orders older than SIM_LIMIT_TTL_MINUTES are cancelled.
   Optional synthetic halts (SIM_HALTS) freeze a stock's oracle and set its state to halted.
3. Results go to reports/output/phase2_sim/ (summary.json, by_state.csv, bots.csv,
   pnl_by_state.csv, bot_paths.csv, pnl_inventory.png) and a summary is printed.
"""
import argparse
import json
import math
import shutil
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from bots.avellaneda import BotParams
from bots.marketmaker import MarketMakerBot
from config.market import (
    BOTS, LEARNING_WEIGHT, MARKET_TICKERS, SIM_ARB_EDGE_BPS, SIM_ARB_MAX_NOTIONAL, SIM_ARB_PROB, SIM_HALTS,
    SIM_LIMIT_OFFSET_SIGMAS, SIM_LIMIT_TTL_MINUTES, SIM_MARKET_ORDER_PROB, SIM_ORDER_NOTIONAL_MEDIAN,
    SIM_ORDER_NOTIONAL_SIGMA, SIM_ORDER_RATE_PER_MIN, SIM_SEED, SIM_USER_CASH, SIM_USER_POSITION_NOTIONAL,
    SIM_USERS,
)
from engine.exchange import Exchange
from engine.reference import Reference, daytime_sigma, reference_from_record
from engine.ticks import from_units, round_down, round_up
from ingest.yahoo import DATA_DIR
from session.state import SYDNEY, SessionState, sydney_date, to_utc

SIM_DIR = DATA_DIR / "sim"
REPORT_DIR = Path(__file__).resolve().parent.parent / "reports" / "output" / "phase2_sim"
PATH_COLS = ["now", "ticker", "state", "oracle_source", "oracle_price", "fair_price", "band_lo", "band_hi"]


def _sydney_midnight(day: date) -> pd.Timestamp:
    return pd.Timestamp(datetime.combine(day, datetime.min.time(), tzinfo=SYDNEY)).tz_convert("UTC")


# --- 1. fair-price path ------------------------------------------------------------------------

def fair_path(start: date, end: date, step_seconds: int = 60, tickers=MARKET_TICKERS, data=None,
              cache_dir: Path = SIM_DIR, verbose: bool = True) -> pd.DataFrame:
    """Phase 1 oracle records every `step_seconds` over Sydney dates [start, end] (cached)."""
    from config.universe import ASX_STOCKS

    tag = "" if sorted(tickers) == sorted(ASX_STOCKS) else f"_{len(tickers)}tk"   # the original 15 keep the old name
    path = Path(cache_dir) / f"fair_{start.isoformat()}_{end.isoformat()}_{step_seconds}s{tag}.csv.gz"
    if path.exists():
        df = pd.read_csv(path)
        df["now"] = pd.to_datetime(df["now"], utc=True)
        return df
    from oracle.engine import FairPriceEngine
    from oracle.marketdata import MarketData

    engine = FairPriceEngine(data or MarketData.from_cache(), tickers=tickers)
    instants = pd.date_range(_sydney_midnight(start), _sydney_midnight(end + timedelta(days=1)),
                             freq=f"{step_seconds}s", inclusive="left")
    rows, last_day = [], None
    for t in instants:
        day = sydney_date(t)
        if verbose and day != last_day:
            print(f"  fair path {day}", flush=True)
            last_day = day
        for tk, fp in engine.compute(t).items():
            rows.append((t.isoformat(), tk, fp.state.value, fp.oracle_source, fp.oracle_price, fp.fair_price,
                         fp.band_lo, fp.band_hi))
    df = pd.DataFrame(rows, columns=PATH_COLS)
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(path, index=False, compression="gzip")
    df["now"] = pd.to_datetime(df["now"], utc=True)
    return df


def daytime_sigmas(tickers, days) -> dict:
    """(ticker, Sydney date) -> daytime sigma from cached daily closes strictly before the date."""
    from ingest.yahoo import fetch_daily
    from config.universe import DAILY_PERIOD

    out = {}
    for tk in tickers:
        closes = fetch_daily(tk, DAILY_PERIOD, offline=True)["close"]
        for d in days:
            out[(tk, d)] = daytime_sigma(closes, d)
    return out


def apply_halts(path: pd.DataFrame, halts=SIM_HALTS) -> pd.DataFrame:
    """Synthetic halts: within each window the state is halted and the oracle frozen at its last value."""
    path = path.sort_values(["ticker", "now"]).reset_index(drop=True)
    for tk, day, t0, t1 in halts:
        d = date.fromisoformat(day)
        lo = pd.Timestamp(datetime.combine(d, t0, tzinfo=SYDNEY)).tz_convert("UTC")
        hi = pd.Timestamp(datetime.combine(d, t1, tzinfo=SYDNEY)).tz_convert("UTC")
        mask = (path["ticker"] == tk) & (path["now"] >= lo) & (path["now"] < hi)
        before = path[(path["ticker"] == tk) & (path["now"] < lo)]
        if not mask.any() or before.empty:
            continue
        frozen = before["oracle_price"].dropna().iloc[-1]
        path.loc[mask, ["state", "oracle_source", "oracle_price"]] = ["halted", "halted_frozen", frozen]
        path.loc[mask, ["fair_price", "band_lo", "band_hi"]] = np.nan
    return path.sort_values(["now", "ticker"]).reset_index(drop=True)


# --- 2. simulation ---------------------------------------------------------------------------------

class Simulation:
    def __init__(self, path: pd.DataFrame, day_sigma, seed: int = SIM_SEED, bots=BOTS,
                 learning_weight: float = LEARNING_WEIGHT, n_users: int = SIM_USERS, store: Path | None = None):
        self.path = path
        self.day_sigma = day_sigma            # callable (ticker, date) -> sigma
        self.rng = np.random.default_rng(seed)
        self.tickers = sorted(path["ticker"].unique())
        self.x = Exchange(self.tickers, store=store)
        first = path.groupby("ticker")["oracle_price"].first()
        self.fair0 = {tk: float(first[tk]) for tk in self.tickers}
        self.bots = [MarketMakerBot(BotParams(**b), self.x, self.tickers, self.fair0, learning_weight) for b in bots]
        self.bot_names = {b.name for b in self.bots}
        self.users = [f"user{i:02d}" for i in range(n_users)]
        for u in self.users:
            self.x.open_account(u, kind="user", cash=SIM_USER_CASH,
                                positions={tk: int(SIM_USER_POSITION_NOTIONAL / self.fair0[tk]) for tk in self.tickers})
        self.x.open_account("arb", kind="user", cash=SIM_USER_CASH * 50,
                            positions={tk: int(SIM_USER_POSITION_NOTIONAL * 50 / self.fair0[tk]) for tk in self.tickers})
        self.refs: dict[str, Reference] = {}
        self.user_limits: list[tuple[pd.Timestamp, str, int]] = []
        # Tallies.
        self.samples = []
        self.bot_rows = []
        self.counts = Counter()
        self.rejects = Counter()
        self.user_limit_orders: dict[int, int] = {}    # order id -> qty
        self.bot_filled = Counter()
        self.bot_volume = Counter()
        self.trade_kinds = Counter()
        self.x.trade_listeners.append(self._on_trade)

    def _on_trade(self, tr, x) -> None:
        kinds = []
        for side, acct in (("buy", tr.buyer), ("sell", tr.seller)):
            if acct in self.bot_names:
                self.bot_filled[acct] += tr.qty
                self.bot_volume[acct] += tr.qty * tr.price
                kinds.append("bot")
            else:
                kinds.append("arb" if acct == "arb" else "user")
        self.trade_kinds["-".join(sorted(kinds))] += tr.qty * tr.price
        for oid in (tr.buy_order, tr.sell_order):
            if oid in self.user_limit_orders:
                self.counts["user_limit_qty_filled"] += tr.qty

    # --- step parts ---------------------------------------------------------------------------

    def _references(self, now, rows) -> None:
        day = sydney_date(now)
        for rec in rows:
            ref = reference_from_record(rec, self.day_sigma(rec["ticker"], day))
            if ref is None:
                continue
            self.refs[ref.ticker] = ref
            purged = self.x.set_reference(ref.ticker, ref.price, ref.sigma, now, ref.state.value)
            self.counts["purged_outside_band"] += len(purged)

    def _arbitrage(self, now) -> None:
        for tk, ref in self.refs.items():
            edge = SIM_ARB_EDGE_BPS / 1e4
            for side, best, better in (("buy", self.x.best_ask(tk), lambda p: p < ref.price * (1 - edge)),
                                       ("sell", self.x.best_bid(tk), lambda p: p > ref.price * (1 + edge))):
                if best is None or not better(best) or self.rng.random() >= SIM_ARB_PROB:
                    continue
                book = self.x.depth(tk, levels=50)["asks" if side == "buy" else "bids"]
                qty = sum(q for p, q, _ in book if better(p))
                qty = min(qty, int(SIM_ARB_MAX_NOTIONAL / ref.price))
                if qty > 0:
                    r = self.x.place("arb", tk, side, qty, now, order_type="market")
                    self.counts["arb_orders"] += 1
                    self.counts["arb_qty"] += sum(t.qty for t in r.trades)

    def _bots(self, now) -> None:
        for bot in self.bots:
            for tk, ref in self.refs.items():
                bot.refresh(tk, ref, now)

    def _sample(self, now) -> None:
        for tk, ref in self.refs.items():
            bid, ask = self.x.best_bid(tk), self.x.best_ask(tk)
            row = {"now": now, "ticker": tk, "state": ref.state.value, "ref": ref.price, "sigma": ref.sigma,
                   "bid": bid, "ask": ask}
            if bid is not None and ask is not None:
                mid = (bid + ask) / 2
                row["spread_bps"] = (ask - bid) / mid * 1e4
                row["track_bps"] = math.log(mid / ref.price) * 1e4
            self.samples.append(row)

    def _users(self, now, step_seconds: float) -> None:
        for tk, ref in self.refs.items():
            rate = SIM_ORDER_RATE_PER_MIN[ref.state.value] * step_seconds / 60
            for _ in range(self.rng.poisson(rate)):
                user = self.users[self.rng.integers(len(self.users))]
                side = "buy" if self.rng.random() < 0.5 else "sell"
                notional = SIM_ORDER_NOTIONAL_MEDIAN * math.exp(self.rng.normal(0, SIM_ORDER_NOTIONAL_SIGMA))
                qty = max(1, int(notional / ref.price))
                if self.rng.random() < SIM_MARKET_ORDER_PROB:
                    r = self.x.place(user, tk, "buy" if side == "buy" else "sell", qty, now, order_type="market")
                    self.counts["user_market_orders"] += 1
                    self.counts["user_market_qty"] += qty
                    if r.ok:
                        self.counts["user_market_qty_filled"] += sum(t.qty for t in r.trades)
                        self.counts["user_market_no_fill"] += int(not r.trades)
                    else:
                        self.rejects[r.reason] += 1
                else:
                    px = ref.price * math.exp(self.rng.normal(0, SIM_LIMIT_OFFSET_SIGMAS * ref.sigma))
                    lo, hi = self.x.band(tk)
                    px = min(max(px, lo), hi)
                    units = round_down(px) if side == "buy" else round_up(px)
                    units = min(max(units, round_up(lo)), round_down(hi))
                    r = self.x.place(user, tk, side, qty, now, price=from_units(units))
                    self.counts["user_limit_orders"] += 1
                    if r.ok:
                        self.user_limit_orders[r.order.id] = qty
                        self.counts["user_limit_qty"] += qty
                        self.counts["user_limit_qty_filled"] += sum(t.qty for t in r.trades)
                        if r.order.remaining:
                            self.user_limits.append((now, user, r.order.id))
                    else:
                        self.rejects[r.reason] += 1
        ttl = pd.Timedelta(minutes=SIM_LIMIT_TTL_MINUTES)
        keep = []
        for t0, user, oid in self.user_limits:
            if now - t0 >= ttl:
                self.x.cancel(user, oid, now)
            elif self.x.order(oid) is not None and self.x.order(oid).status in ("open", "partial"):
                keep.append((t0, user, oid))
        self.user_limits = keep

    def _bot_snapshot(self, now) -> None:
        prices = {tk: r.price for tk, r in self.refs.items()}
        for bot in self.bots:
            acct = self.x.accounts[bot.name]
            gross = sum(abs(q) * prices[tk] for tk, q in acct.positions.items() if q)
            net = sum(q * prices[tk] for tk, q in acct.positions.items() if q)
            use = [abs(acct.positions.get(tk, 0)) / lim for tk, lim in bot.limits.items()]
            stock_abs = [abs(acct.positions.get(tk, 0)) * prices[tk] for tk in bot.limits if tk in prices]
            self.bot_rows.append({"now": now, "bot": bot.name, "pnl": bot.pnl(prices), "gross_inventory": gross,
                                  "net_inventory": net,
                                  "max_abs_stock_inventory": max(stock_abs, default=0.0),
                                  "mean_abs_stock_inventory": float(np.mean(stock_abs)) if stock_abs else 0.0,
                                  "max_limit_use": max(use, default=0.0),
                                  "mean_limit_use": float(np.mean(use)) if use else 0.0,
                                  "share_at_limit": float(np.mean([u >= 0.9 for u in use])) if use else 0.0})

    def run(self, verbose: bool = True, snapshot_every: int = 1) -> "Simulation":
        steps = sorted(self.path["now"].unique())
        step_seconds = (steps[1] - steps[0]).total_seconds() if len(steps) > 1 else 60.0
        groups = {t: g for t, g in self.path.groupby("now")}
        last_day = None
        for i, now in enumerate(steps):
            now = to_utc(now)
            rows = groups[now].to_dict("records")
            if verbose and sydney_date(now) != last_day:
                last_day = sydney_date(now)
                print(f"  simulating {last_day}", flush=True)
            self._references(now, rows)
            self._arbitrage(now)
            self._bots(now)
            self._sample(now)
            self._users(now, step_seconds)
            if i % snapshot_every == 0 or i == len(steps) - 1:
                self._bot_snapshot(now)
        return self


# --- 3. results ---------------------------------------------------------------------------------------

STATE_ORDER = [s.value for s in SessionState]


def by_state_table(samples: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for state, g in samples.groupby("state"):
        two = g.dropna(subset=["spread_bps"])
        rows.append({
            "state": state, "samples": len(g), "two_sided_pct": 100 * len(two) / len(g),
            "sigma_bps_median": 1e4 * g["sigma"].median(),
            "spread_bps_median": two["spread_bps"].median(), "spread_bps_p90": two["spread_bps"].quantile(0.9),
            "mid_minus_ref_bps_mean": two["track_bps"].mean(),
            "abs_mid_minus_ref_bps_median": two["track_bps"].abs().median(),
            "abs_mid_minus_ref_bps_p90": two["track_bps"].abs().quantile(0.9),
        })
    out = pd.DataFrame(rows).set_index("state")
    return out.loc[[s for s in STATE_ORDER if s in out.index]].round(2)


def bots_table(sim: Simulation, bot_paths: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for bot in sim.bots:
        p = bot_paths[bot_paths["bot"] == bot.name]
        dd = (p["pnl"].cummax() - p["pnl"]).max()
        vol = sim.bot_volume[bot.name]
        rows.append({
            "bot": bot.name, "final_pnl_aud": p["pnl"].iloc[-1], "max_drawdown_aud": dd,
            "volume_aud": vol, "pnl_per_volume_bps": 1e4 * p["pnl"].iloc[-1] / vol if vol else np.nan,
            "fill_rate_pct": 100 * sim.bot_filled[bot.name] / max(1, bot.stats["qty_posted"]),
            "max_gross_inventory_aud": p["gross_inventory"].max(),
            "peak_abs_stock_inventory_aud": p["max_abs_stock_inventory"].max(),
            "mean_abs_stock_inventory_aud": p["mean_abs_stock_inventory"].mean(),
            "max_limit_use_pct": 100 * p["max_limit_use"].max(),
            "mean_limit_use_pct": 100 * p["mean_limit_use"].mean(),
            "stock_time_at_90pct_limit_pct": 100 * p["share_at_limit"].mean(),
            "orders_placed": bot.stats["orders_placed"], "rejects": sum(bot.stats["rejects"].values()),
        })
    return pd.DataFrame(rows).set_index("bot").round(2)


def pnl_by_state(samples: pd.DataFrame, bot_paths: pd.DataFrame) -> pd.DataFrame:
    """Each bot's PnL change per step, summed by the market's (majority) session state.
    Steps where that state changes (e.g. the 16:11 handover from the held price to the
    model, or the 10:00 handover from the model to the open print) are their own rows."""
    st = samples.groupby("now")["state"].agg(lambda s: s.mode().iloc[0])
    prev = st.shift()
    label = st.where((st == prev) | prev.isna(), "handover " + prev.fillna("") + " -> " + st)
    out = {}
    for bot, g in bot_paths.groupby("bot", sort=False):
        pnl = g.set_index("now")["pnl"]
        d = pnl.diff().fillna(pnl.iloc[0])
        out[bot] = d.groupby(label.reindex(d.index)).sum()
    table = pd.DataFrame(out).fillna(0.0)
    table["all_bots"] = table.sum(axis=1)
    order = [s for s in STATE_ORDER if s in table.index] + sorted(i for i in table.index if i not in STATE_ORDER)
    return table.loc[order].round(0)


def summary_dict(sim: Simulation, samples: pd.DataFrame) -> dict:
    c = sim.counts
    two = samples.dropna(subset=["spread_bps"])
    return {
        "steps": int(samples["now"].nunique()), "tickers": len(sim.tickers),
        "user_market_fill_rate_pct": round(100 * c["user_market_qty_filled"] / max(1, c["user_market_qty"]), 2),
        "user_market_orders": c["user_market_orders"], "user_market_no_fill": c["user_market_no_fill"],
        "user_limit_fill_rate_pct": round(100 * c["user_limit_qty_filled"] / max(1, c["user_limit_qty"]), 2),
        "user_limit_orders": c["user_limit_orders"],
        "user_rejects": dict(sim.rejects), "arb_orders": c["arb_orders"], "arb_qty": c["arb_qty"],
        "purged_outside_band": c["purged_outside_band"],
        "trade_notional_by_counterparties": {k: round(v, 0) for k, v in sim.trade_kinds.items()},
        "trades": len(sim.x.trades()),
        "abs_mid_minus_ref_bps_median_all": round(float(two["track_bps"].abs().median()), 2),
        "two_sided_pct_all": round(100 * len(two) / len(samples), 2),
    }


def plot_bots(bot_paths: pd.DataFrame, out: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    # Validated categorical palette (dataviz skill, light surface), slots 1-4 in order; inks as in oracle/chart.py.
    colors = ["#257de0", "#f47230", "#00b894", "#f2a600"]
    text, text2 = "#191919", "#666666"
    fig, axes = plt.subplots(2, 1, figsize=(11, 6.5), sharex=True)
    for (name, g), col in zip(bot_paths.groupby("bot", sort=False), colors):
        t = g["now"].dt.tz_convert(SYDNEY)
        axes[0].plot(t, g["pnl"] / 1e3, color=col, linewidth=1.4, label=name)
        axes[1].plot(t, g["net_inventory"] / 1e3, color=col, linewidth=1.2, label=name)
        axes[0].annotate(name, (t.iloc[-1], g["pnl"].iloc[-1] / 1e3), xytext=(4, 0), textcoords="offset points",
                         va="center", fontsize=8, color=text)
    axes[0].set_ylabel("PnL, A$ thousand", color=text2)
    axes[1].set_ylabel("net inventory, A$ thousand", color=text2)
    axes[0].set_title("Bot PnL (marked to the oracle) and net inventory, simulated", color=text, loc="left")
    for ax in axes:
        ax.axhline(0, color="#bbbbbb", linewidth=0.8)
        ax.grid(axis="y", color="#eeeeee")
        for s in ("top", "right"):
            ax.spines[s].set_visible(False)
        ax.tick_params(colors=text2)
    axes[0].legend(frameon=False, ncol=len(colors), loc="upper left")
    axes[1].xaxis.set_major_formatter(mdates.DateFormatter("%a %d", tz=SYDNEY))
    fig.tight_layout()
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=110)
    plt.close(fig)


def write_results(sim: Simulation, out_dir: Path = REPORT_DIR) -> dict:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    samples = pd.DataFrame(sim.samples)
    bot_paths = pd.DataFrame(sim.bot_rows)
    states = by_state_table(samples)
    bots = bots_table(sim, bot_paths)
    summary = summary_dict(sim, samples)
    pnl_states = pnl_by_state(samples, bot_paths)
    pnl_states.to_csv(out_dir / "pnl_by_state.csv")
    states.to_csv(out_dir / "by_state.csv")
    bots.to_csv(out_dir / "bots.csv")
    bot_paths.to_csv(out_dir / "bot_paths.csv", index=False)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    plot_bots(bot_paths, out_dir / "pnl_inventory.png")
    return {"by_state": states, "bots": bots, "pnl_by_state": pnl_states, "summary": summary}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--from", dest="start", type=date.fromisoformat, default=date(2026, 12, 7))
    parser.add_argument("--to", dest="end", type=date.fromisoformat, default=date(2026, 12, 18))
    parser.add_argument("--step", type=int, default=60, help="seconds between steps (default 60)")
    parser.add_argument("--seed", type=int, default=SIM_SEED)
    parser.add_argument("--learning-weight", type=float, default=LEARNING_WEIGHT)
    parser.add_argument("--no-halts", action="store_true")
    parser.add_argument("--out", type=Path, default=REPORT_DIR)
    parser.add_argument("--path-only", action="store_true", help="build and cache the fair-price path, then stop")
    args = parser.parse_args()
    print(f"fair-price path {args.start} to {args.end}, every {args.step} s (cache: {SIM_DIR})")
    path = fair_path(args.start, args.end, args.step)
    if args.path_only:
        print(f"{len(path)} rows")
        return
    if not args.no_halts:
        path = apply_halts(path)
    days = sorted({sydney_date(t) for t in path["now"].unique()})
    sig = daytime_sigmas(sorted(path["ticker"].unique()), days)
    store = SIM_DIR / "market"
    shutil.rmtree(store, ignore_errors=True)   # each run writes a fresh trade log and state
    sim = Simulation(path, lambda tk, d: sig[(tk, d)], seed=args.seed, learning_weight=args.learning_weight,
                     store=store)
    sim.run()
    sim.x.save_state()
    res = write_results(sim, args.out)
    pd.set_option("display.width", 200)
    print("\nby session state\n" + res["by_state"].to_string())
    print("\nbots\n" + res["bots"].to_string())
    print("\nbot PnL by session state, A$\n" + res["pnl_by_state"].to_string())
    print("\n" + json.dumps(res["summary"], indent=1))
    print(f"\nresults in {args.out}")


if __name__ == "__main__":
    main()
