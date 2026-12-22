"""Paper perpetuals on the ASX stocks: margin accounts, leverage by session state, fees,
mark price, hourly funding, liquidations, the insurance fund and auto-deleveraging.

Built on the spot matching engine (engine/exchange.py): one price-time book per stock,
the same price band around the oracle, the same integer cash units. A perp position is
accounted as cash plus shares, like spot, except that shorts are allowed and orders are
checked against margin instead of cash:

    value(account)       = cash + sum(q * mark)       (q in shares; index contracts / divisor)
    maintenance(account) = sum(|q| * mark * maintenance_rate(state))
    initial(account)     = sum(worst-case |q| incl. open orders * mark / leverage)

Margin is a stand-in for the Aureous model (Hyperliquid's public model, config/perps.py).
Accounts:
  margin     a user. Cross margin by default: one cash balance backs every position.
             An isolated position lives in a sub-account "<account>~<ticker>" holding only
             that stock and its own margin, moved over from the cross balance.
  bot        the house market makers (engine/../bots): no margin, a hard position limit.
  insurance  the insurance fund: receives fees and backstops liquidations.

New risk must meet the initial margin at min(leverage setting, the stock's max leverage);
an order that only reduces a position is always accepted. The max leverage is the
state's (session/policy.py), capped at 5x while the oracle is the model or a held model
value (so 5x holds after the open until the delayed open print arrives), and by any
announcement cut. A drop is phased in (engine/margin.LeverageRamp): new risk is capped at
the new max at once, and the maintenance rate moves linearly to the new rate over 30
minutes, so liquidations at 16:11 and Saturday 00:00 do not bunch. Rises are instant.
Positions are not grandfathered: an account left below maintenance is partially liquidated.
House bots pay no fees and are not ADL counterparties.

Every transfer (trades, fees, funding, liquidation takeovers, ADL) moves integer cash
units between accounts, and every long has a short, so the sum of all account values
equals the sum of deposits exactly.
"""
import json
import math
from pathlib import Path

import pandas as pd

from config.perps import (
    BACKSTOP_FRACTION, DEFAULT_LEVERAGE, HANDOVER_SECONDS, HOUSE_BOTS_IN_ADL, HOUSE_BOTS_PAY_FEES,
    INSURANCE_ACCOUNT, INSURANCE_SEED_CASH, INSURANCE_UNWIND_MAX_NOTIONAL, LEVERAGE_SETTING_MAX,
    LIQ_TARGET_BUFFER, MAINTENANCE_FRACTION, MAKER_FEE_BPS, MARK_MAX_MOVE_BPS_PER_SECOND, TAKER_FEE_BPS,
)
from engine.exchange import UNITS_PER_DOLLAR, Account, Exchange, Order, cash_units_of
from engine.funding import FundingClock, funding_payments, premium
from engine.margin import LeverageRamp, liquidation_price
from engine.mark import MarkTracker
from engine.ticks import contract_divisor
from ingest.durable import read_json
from session.policy import liquidations_allowed, max_leverage_for
from session.state import SessionState, to_utc

ISO_SEP = "~"


class PerpExchange(Exchange):
    kinds = ("bot", "margin", "insurance")

    def __init__(self, tickers, store=None, insurance_cash: float = INSURANCE_SEED_CASH,
                 handover_seconds: float = HANDOVER_SECONDS,
                 mark_max_move_bps_per_second: float = MARK_MAX_MOVE_BPS_PER_SECOND, **kwargs):
        super().__init__(tickers, store=store, **kwargs)
        self.handover_seconds = float(handover_seconds)
        self.mark_max_move = float(mark_max_move_bps_per_second)
        MarkTracker(handover_seconds=self.handover_seconds)       # validates the range
        self.oracle: dict[str, dict] = {}              # ticker -> price, sigma, state, source, as_of, stale
        self.marks: dict[str, float] = {}              # ticker -> current mark (engine/mark.py)
        self.trackers: dict[str, MarkTracker] = {}
        self.last_price: dict[str, float] = {}         # ticker -> last trade price
        self.funding = FundingClock()
        self.funding_log: list[dict] = []
        self.liquidation_log: list[dict] = []          # one row per liquidation event
        self.adl_log: list[dict] = []                  # one row per ADL fill
        self.entry: dict[str, dict[str, float]] = {}   # account -> ticker -> average entry price
        self.lev: dict[str, dict[str, int]] = {}       # account -> ticker -> leverage setting
        self.isolated: dict[str, tuple[str, str]] = {} # sub-account -> (parent, ticker)
        self.ramps: dict[str, LeverageRamp] = {}       # ticker -> max leverage and phased maintenance rate
        self.leverage_caps: dict[str, int] = {}        # ticker -> extra cap (announcement rules), if any
        self.deposits_units = 0
        self.fees_units = 0
        self.open_account(INSURANCE_ACCOUNT, kind="insurance", cash=insurance_cash)

    # --- accounts -------------------------------------------------------------------------

    def open_account(self, account_id: str, kind: str = "margin", cash: float = 0.0, positions=None,
                     position_limits=None) -> Account:
        acct = super().open_account(account_id, kind, cash, positions, position_limits)
        self.deposits_units += acct.cash_units
        return acct

    def deposit(self, account_id: str, amount: float) -> None:
        """Add paper cash to an account (counted as a deposit)."""
        units = round(float(amount) * UNITS_PER_DOLLAR)
        self.accounts[account_id].cash_units += units
        self.deposits_units += units

    def open_margin_account(self, account_id: str, cash: float) -> Account:
        if ISO_SEP in account_id:
            raise ValueError(f"account ids may not contain {ISO_SEP!r}")
        return self.open_account(account_id, kind="margin", cash=cash)

    def sub_account(self, parent: str, ticker: str, create: bool = False) -> str | None:
        sub = f"{parent}{ISO_SEP}{ticker}"
        if sub not in self.accounts:
            if not create:
                return None
            super().open_account(sub, kind="margin")
            self.isolated[sub] = (parent, ticker)
        return sub

    def set_leverage(self, account_id: str, ticker: str, leverage) -> str | None:
        if account_id not in self.accounts or ticker not in self.books:
            return "unknown_account_or_ticker"
        try:
            lev = int(leverage)
        except (TypeError, ValueError):
            return "leverage_out_of_range"
        if lev != leverage or not 1 <= lev <= LEVERAGE_SETTING_MAX:
            return "leverage_out_of_range"
        self.lev.setdefault(account_id, {})[ticker] = lev
        return None

    def leverage_of(self, account_id: str, ticker: str) -> int:
        return self.lev.get(account_id, {}).get(ticker, DEFAULT_LEVERAGE)

    def entry_price(self, account_id: str, ticker: str) -> float | None:
        return self.entry.get(account_id, {}).get(ticker)

    # --- oracle, mark, state -----------------------------------------------------------------

    def update_oracle(self, ticker: str, price: float, sigma: float, now, state, source: str) -> list[Order]:
        now = to_utc(now)
        self.oracle[ticker] = {"price": float(price), "sigma": float(sigma), "state": SessionState(state).value,
                               "source": source, "as_of": now, "stale": False}
        self._update_ramp(ticker, now)
        return self.set_reference(ticker, price, sigma, now, SessionState(state).value)

    # --- max leverage and maintenance per stock ------------------------------------------------

    def target_leverage(self, ticker: str) -> int:
        """Max leverage for new risk now: the state's, capped while the oracle is the model,
        and by any announcement cut."""
        o = self.oracle[ticker]
        lev = max_leverage_for(o["state"], o["source"])
        cap = self.leverage_caps.get(ticker)
        return lev if cap is None else max(1, min(lev, int(cap)))

    def set_leverage_cap(self, ticker: str, cap: int | None, now=None) -> None:
        """An extra max-leverage cap for one stock (None removes it); phased like any drop."""
        if cap is None:
            self.leverage_caps.pop(ticker, None)
        else:
            self.leverage_caps[ticker] = int(cap)
        if now is not None and ticker in self.oracle:
            self._update_ramp(ticker, to_utc(now))

    def _update_ramp(self, ticker: str, now) -> None:
        r = self.ramps.get(ticker)
        if r is None:
            r = self.ramps[ticker] = LeverageRamp()
        r.update(now, self.target_leverage(ticker))

    def max_leverage_of(self, ticker: str) -> int:
        r = self.ramps.get(ticker)
        if r is None or r.target is None:
            raise KeyError(f"no oracle for {ticker}")
        return r.target

    def maintenance_rate_of(self, ticker: str) -> float:
        """Maintenance margin per unit of notional in force (phased after a drop)."""
        r = self.ramps.get(ticker)
        if r is None or r.rate is None:
            raise KeyError(f"no oracle for {ticker}")
        return r.rate

    def mark_oracle_stale(self, ticker: str) -> None:
        """No fresh oracle: no new orders (no reference), the mark and funding samples stop,
        and liquidations of accounts holding the stock pause. Positions keep their last mark."""
        if ticker in self.oracle:
            self.oracle[ticker]["stale"] = True
        self.clear_reference(ticker)

    def liquidations_paused(self, ticker: str, now) -> bool:
        o = self.oracle.get(ticker)
        if o is None or o["stale"] or not liquidations_allowed(o["state"]):
            return True
        tr = self.trackers.get(ticker)
        return tr is not None and tr.in_handover(now)

    # --- the per-tick cycle: mark, funding, liquidations --------------------------------------

    def step(self, now) -> None:
        """Update every mark, sample premiums, settle funding on the hour, run liquidations."""
        now = to_utc(now)
        for tk in self.oracle:
            self._update_ramp(tk, now)                 # the phase-in runs on the clock, even if stale
        for tk, o in self.oracle.items():
            if o["stale"] or tk not in self.refs:
                continue
            tr = self.trackers.get(tk)
            if tr is None:
                tr = self.trackers[tk] = MarkTracker(handover_seconds=self.handover_seconds,
                                                     max_move_bps_per_second=self.mark_max_move)
            r = self.refs[tk]
            m = tr.update(now, o["price"], r["band_lo"], r["band_hi"], self.best_bid(tk), self.best_ask(tk),
                          self.last_price.get(tk), o["source"])
            self.marks[tk] = m
            self.funding.sample(tk, now, premium(m, o["price"]))
        hour = self.funding.due(now)
        if hour is not None:
            self._settle_funding(hour)
        self.run_liquidations(now)
        self.sweep_isolated()

    # --- liquidations, insurance fund, ADL ------------------------------------------------------

    def run_liquidations(self, now) -> None:
        """Unwind the fund's positions, liquidate accounts below maintenance (value at the
        mark), then deleverage the fund if its own value has gone negative."""
        now = to_utc(now)
        self._unwind_insurance(now)
        for acct_id in self.margin_accounts():
            held = [tk for tk, q in self.accounts[acct_id].positions.items() if q]
            if not held or any(self.liquidations_paused(tk, now) for tk in held):
                continue
            value, mm = self.value(acct_id), self.maintenance(acct_id)
            if value < mm:
                self._liquidate(acct_id, now, value, mm)
        ins = self.accounts[INSURANCE_ACCOUNT]
        held = [tk for tk, q in ins.positions.items() if q]
        if held and self.value(INSURANCE_ACCOUNT) < 0 and not any(self.oracle[tk]["stale"] for tk in held) \
                and any(self._adl_rank(tk, 1 if ins.positions[tk] > 0 else -1, INSURANCE_ACCOUNT) for tk in held):
            n = len(self.adl_log)
            deficit = self._adl(INSURANCE_ACCOUNT, now)
            if len(self.adl_log) > n:
                self.liquidation_log.append(self._event(INSURANCE_ACCOUNT, now, "adl", None, None, held, 0, 0.0,
                                                        deficit))

    def _event(self, acct_id, now, kind, value, mm, tickers, qty, notional, deficit=0.0) -> dict:
        st = {self.oracle[tk]["state"] for tk in tickers}
        return {"time": now.isoformat(), "account": acct_id, "kind": kind, "tickers": sorted(tickers),
                "state": st.pop() if len(st) == 1 else ",".join(sorted(st)), "value_before": value,
                "maintenance_before": mm, "qty_closed": qty, "notional_closed": notional, "deficit": deficit,
                "value_after": self.value(acct_id) if acct_id in self.accounts else None}

    def _liquidate(self, acct_id: str, now, value: float, mm: float) -> None:
        acct = self.accounts[acct_id]
        held = [tk for tk, q in acct.positions.items() if q]
        self.cancel_all(acct_id)
        if value <= BACKSTOP_FRACTION * mm:
            self._backstop(acct_id, now, value, mm, held)
            return
        closed_qty, closed_notional, unfilled = 0, 0.0, {}
        for tk in sorted(held, key=lambda t: -abs(self._notional(t, acct.positions[t]))):
            v, m = self.value(acct_id), self.maintenance(acct_id)
            if v >= (1 + LIQ_TARGET_BUFFER) * m:
                break
            q = acct.positions[tk]
            mm_each = self._notional(tk, 1) * self.maintenance_rate_of(tk)
            want = min(abs(q), math.ceil((m - v / (1 + LIQ_TARGET_BUFFER)) / mm_each))
            if want <= 0:
                continue
            r = self.place(acct_id, tk, "sell" if q > 0 else "buy", want, now, order_type="market",
                           tag="liquidation", reduce_only=True)
            filled = sum(t.qty for t in r.trades) if r.ok else 0
            closed_qty += filled
            closed_notional += sum(t.notional for t in r.trades) if r.ok else 0.0
            if filled < want:
                unfilled[tk] = want - filled
        if unfilled and self.value(acct_id) < self.maintenance(acct_id):
            if self.value(acct_id) > BACKSTOP_FRACTION * self.maintenance(acct_id):
                # thin book: the fund takes over only what the book could not, at the mark
                for tk, n in unfilled.items():
                    q = acct.positions.get(tk, 0)
                    n = min(n, abs(q)) * (1 if q > 0 else -1)
                    cash = round(self._notional(tk, n) * UNITS_PER_DOLLAR)
                    self._transfer_position(acct_id, INSURANCE_ACCOUNT, tk, n, cash)
                    closed_qty += abs(n)
                    closed_notional += abs(cash) / UNITS_PER_DOLLAR
                self.liquidation_log.append(self._event(acct_id, now, "partial_backstop", value, mm, held,
                                                        closed_qty, closed_notional))
                return
            rest = [tk for tk, q in acct.positions.items() if q]
            self._backstop(acct_id, now, value, mm, rest, pre_closed=(closed_qty, closed_notional))
            return
        kind = "partial" if any(acct.positions.values()) else "full"
        self.liquidation_log.append(self._event(acct_id, now, kind, value, mm, held, closed_qty, closed_notional))

    def _backstop(self, acct_id: str, now, value: float, mm: float, tickers, pre_closed=(0, 0.0)) -> None:
        """The insurance fund takes the positions over at the mark; it keeps any margin left
        and pays any deficit. If it cannot pay the deficit, ADL instead."""
        acct = self.accounts[acct_id]
        held = {tk: q for tk, q in acct.positions.items() if q}
        at_mark = {tk: round(self._notional(tk, q) * UNITS_PER_DOLLAR) for tk, q in held.items()}
        equity_units = acct.cash_units + sum(at_mark.values())
        deficit = max(0, -equity_units)
        notional = sum(abs(v) for v in at_mark.values()) / UNITS_PER_DOLLAR
        qty = sum(abs(q) for q in held.values())
        if deficit > 0 and self.value(INSURANCE_ACCOUNT) * UNITS_PER_DOLLAR < deficit:
            d = self._adl(acct_id, now)
            self.liquidation_log.append(self._event(acct_id, now, "adl", value, mm, tickers, pre_closed[0] + qty,
                                                    pre_closed[1] + notional, d))
            return
        for tk, q in held.items():
            self._transfer_position(acct_id, INSURANCE_ACCOUNT, tk, q, at_mark[tk])
        # whatever is left (margin kept by the fund, or the deficit it pays) settles the account at zero
        self._move_cash(acct_id, INSURANCE_ACCOUNT, acct.cash_units)
        self.liquidation_log.append(self._event(acct_id, now, "backstop", value, mm, tickers, pre_closed[0] + qty,
                                                pre_closed[1] + notional, deficit / UNITS_PER_DOLLAR))

    def _adl_rank(self, ticker: str, side_sign: int, exclude: str) -> list[str]:
        """Accounts holding the opposite side of `ticker` (sign -side_sign), best ADL candidates
        first: unrealised PnL % x leverage (house bots count as 1x)."""
        rows = []
        for a in self.accounts.values():
            q = a.positions.get(ticker, 0)
            if a.id in (exclude, INSURANCE_ACCOUNT) or q == 0 or (q > 0) == (side_sign > 0):
                continue
            if a.kind == "bot" and not HOUSE_BOTS_IN_ADL:
                continue
            mark, entry = self._price_for(ticker), self.entry_price(a.id, ticker) or self._price_for(ticker)
            pnl_pct = (mark - entry) / entry * (1 if q > 0 else -1)
            if a.kind == "bot":
                lev = 1.0
            else:
                v = self.value(a.id)
                gross = sum(abs(self._notional(t, qq)) for t, qq in a.positions.items() if qq)
                lev = gross / v if v > 0 else 1e6
            rows.append((-(pnl_pct * lev), -abs(q), a.id))
        return [r[2] for r in sorted(rows)]

    def _adl(self, acct_id: str, now) -> float:
        """Close every position of `acct_id` against the opposite side at its bankruptcy
        price (where its value is exactly zero). Returns the deficit borne (A$).
        Counterparties are users (house bots are exempt); what no user can take, the
        insurance fund takes at the bankruptcy price. The fund's own positions are only
        deleveraged against users; what is left stays with it and is unwound through the book."""
        acct = self.accounts[acct_id]
        held = {tk: q for tk, q in acct.positions.items() if q}
        at_mark = {tk: round(self._notional(tk, q) * UNITS_PER_DOLLAR) for tk, q in held.items()}
        equity_units = acct.cash_units + sum(at_mark.values())
        deficit = max(0, -equity_units)
        gross = sum(abs(v) for v in at_mark.values())
        shares, given = {}, 0
        for i, tk in enumerate(sorted(held)):
            d = deficit - given if i == len(held) - 1 else (deficit * abs(at_mark[tk])) // gross if gross else 0
            shares[tk], given = d, given + d
        for tk, q in held.items():
            amount = at_mark[tk] + shares[tk]       # what the bankrupt account receives for the whole position
            remaining, paid = abs(q), 0
            sign = 1 if q > 0 else -1
            cps = self._adl_rank(tk, sign, acct_id)
            if acct_id != INSURANCE_ACCOUNT:
                cps.append(INSURANCE_ACCOUNT)           # last resort: only house bots hold the other side
            for cp in cps:
                if remaining == 0:
                    break
                take = remaining if cp == INSURANCE_ACCOUNT else min(remaining, abs(self.accounts[cp].positions[tk]))
                cash = amount - paid if take == remaining else round(amount * take / abs(q))
                self._transfer_position(acct_id, cp, tk, sign * take, cash)
                self.adl_log.append({"time": now.isoformat(), "bankrupt": acct_id, "counterparty": cp, "ticker": tk,
                                     "qty": take, "price": abs(cash) / take / UNITS_PER_DOLLAR * contract_divisor(tk),
                                     "mark": self._price_for(tk), "state": self.oracle[tk]["state"]})
                remaining -= take
                paid += cash
        return deficit / UNITS_PER_DOLLAR

    def _unwind_insurance(self, now) -> None:
        ins = self.accounts[INSURANCE_ACCOUNT]
        for tk, q in list(ins.positions.items()):
            if q == 0 or tk not in self.refs or self.liquidations_paused(tk, now):
                continue
            qty = min(abs(q), max(1, int(INSURANCE_UNWIND_MAX_NOTIONAL / self._notional(tk, 1))))
            self.place(INSURANCE_ACCOUNT, tk, "sell" if q > 0 else "buy", qty, now, order_type="market",
                       tag="insurance_unwind")

    def _settle_funding(self, hour) -> None:
        ins = self.accounts[INSURANCE_ACCOUNT]
        for tk, info in self.funding.settle(hour).items():
            o = self.oracle[tk]
            pos = {a.id: a.positions.get(tk, 0) for a in self.accounts.values() if a.positions.get(tk, 0)}
            pays, residue = funding_payments(pos, o["price"] / contract_divisor(tk), info["rate"])
            for a, u in pays.items():
                self.accounts[a].cash_units -= u
            ins.cash_units -= residue
            self.funding_log.append({
                "time": hour.isoformat(), "ticker": tk, "rate": info["rate"], "premium_mean": info["premium_mean"],
                "samples": info["samples"], "oracle": o["price"], "mark": self.marks.get(tk), "state": o["state"],
                "open_interest": sum(q for q in pos.values() if q > 0),
                "paid_by_longs": sum(u for a, u in pays.items() if pos[a] > 0) / UNITS_PER_DOLLAR,
            })

    def mark(self, ticker: str) -> float | None:
        m = self.marks.get(ticker)
        if m is not None:
            return m
        o = self.oracle.get(ticker)
        return None if o is None else o["price"]

    def state_of(self, ticker: str) -> SessionState | None:
        o = self.oracle.get(ticker)
        return None if o is None else SessionState(o["state"])

    def _price_for(self, ticker: str) -> float:
        m = self.mark(ticker)
        if m is None:
            raise KeyError(f"no oracle or mark for {ticker}")
        return m

    def _notional(self, ticker: str, qty: int) -> float:
        """Signed A$ value of `qty` contracts at the mark."""
        return qty * self._price_for(ticker) / contract_divisor(ticker)

    # --- valuation ----------------------------------------------------------------------------

    def value(self, account_id: str) -> float:
        acct = self.accounts[account_id]
        return acct.cash_units / UNITS_PER_DOLLAR + sum(self._notional(tk, q) for tk, q in acct.positions.items() if q)

    def maintenance(self, account_id: str) -> float:
        acct = self.accounts[account_id]
        return sum(abs(self._notional(tk, q)) * self.maintenance_rate_of(tk)
                   for tk, q in acct.positions.items() if q)

    def _open_qty(self, account_id: str, ticker: str) -> tuple[int, int]:
        buys = sells = 0
        for o in self._open_of(account_id, ticker):
            if o.side == "buy":
                buys += o.remaining
            else:
                sells += o.remaining
        return buys, sells

    def initial_required(self, account_id: str, extra: tuple[str, str, int] | None = None) -> float:
        """Initial margin of positions plus open orders (worst case per stock), plus `extra`
        = (ticker, side, qty) for an order being placed."""
        acct = self.accounts[account_id]
        tickers = {tk for tk, q in acct.positions.items() if q} | set(self.open_by_account[account_id])
        if extra is not None:
            tickers.add(extra[0])
        need = 0.0
        for tk in tickers:
            pos = acct.positions.get(tk, 0)
            buys, sells = self._open_qty(account_id, tk)
            if extra is not None and extra[0] == tk:
                buys += extra[2] if extra[1] == "buy" else 0
                sells += extra[2] if extra[1] == "sell" else 0
            worst = max(abs(pos + buys), abs(pos - sells))
            if worst:
                lev = max(1, min(self.leverage_of(account_id, tk), self.max_leverage_of(tk)))
                need += self._notional(tk, worst) / lev
        return need

    def below_maintenance(self, account_id: str) -> bool:
        acct = self.accounts[account_id]
        if not any(acct.positions.values()):
            return False
        return self.value(account_id) < self.maintenance(account_id)

    def margin_accounts(self) -> list[str]:
        return [a.id for a in self.accounts.values() if a.kind == "margin"]

    # --- orders ------------------------------------------------------------------------------------

    def _reducing(self, acct: Account, ticker: str, side: str, qty: int) -> bool:
        pos = acct.positions.get(ticker, 0)
        buys, sells = self._open_qty(acct.id, ticker)
        return (side == "sell" and pos > 0 and sells + qty <= pos) or (side == "buy" and pos < 0 and buys + qty <= -pos)

    def _risk_check(self, acct: Account, ticker: str, side: str, qty: int, units: int | None, order_type: str,
                    reduce_only: bool = False) -> str | None:
        if acct.kind == "bot":
            return super()._risk_check(acct, ticker, side, qty, units, order_type, reduce_only)
        if acct.kind == "insurance":
            return None if self._reducing(acct, ticker, side, qty) else "insurance_reduce_only"
        iso = self.isolated.get(acct.id)
        if iso is not None and iso[1] != ticker:
            return "isolated_wrong_ticker"
        if self._reducing(acct, ticker, side, qty):
            return None
        if reduce_only:
            return "reduce_only_would_increase"
        need = self.initial_required(acct.id, (ticker, side, qty))
        px = self._price_for(ticker) if units is None else max(units / UNITS_PER_DOLLAR, self._price_for(ticker))
        fee = qty * px / contract_divisor(ticker) * TAKER_FEE_BPS / 1e4
        if self.value(acct.id) - fee < need:
            return "insufficient_margin"
        return None

    def place_perp(self, account_id: str, ticker: str, side: str, qty, now, order_type: str = "limit",
                   price: float | None = None, leverage=None, isolated: bool = False, reduce_only: bool = False,
                   tag: str | None = None):
        """A user's perp order: optional leverage setting, cross (default) or isolated."""
        from engine.exchange import OrderResult

        acct = self.accounts.get(account_id)
        if acct is None or acct.kind != "margin" or account_id in self.isolated:
            return OrderResult(ok=False, reason="unknown_account")
        if isinstance(qty, float) and qty.is_integer():
            qty = int(qty)
        target = account_id
        if isolated:
            if ticker not in self.books:
                return OrderResult(ok=False, reason="unknown_ticker")
            target = self.sub_account(account_id, ticker, create=True)
            if leverage is None and ticker not in self.lev.get(target, {}):
                leverage = self.leverage_of(account_id, ticker)
        if leverage is not None:
            reason = self.set_leverage(target, ticker, leverage)
            if reason is not None:
                return OrderResult(ok=False, reason=reason)
        if isolated and ticker in self.oracle and side in ("buy", "sell") and isinstance(qty, int) and qty > 0 \
                and not self._reducing(self.accounts[target], ticker, side, qty) and not reduce_only:
            px = self._price_for(ticker) if price is None else max(float(price), self._price_for(ticker))
            need = self.initial_required(target, (ticker, side, qty)) \
                + qty * px / contract_divisor(ticker) * TAKER_FEE_BPS / 1e4
            top_up = math.ceil((need - self.value(target)) * UNITS_PER_DOLLAR)
            if top_up > 0:
                if self._free_units(account_id) < top_up:
                    return OrderResult(ok=False, reason="insufficient_margin")
                self._move_cash(account_id, target, top_up)
        return self.place(target, ticker, side, qty, now, order_type=order_type, price=price, tag=tag,
                          reduce_only=reduce_only)

    def _free_units(self, account_id: str) -> int:
        """Cash (units) the cross account can move out without breaching its initial margin.
        (Cash itself may be negative: a long position is bought with it.)"""
        free = self.value(account_id) - self.initial_required(account_id)
        return max(0, math.floor(free * UNITS_PER_DOLLAR))

    def _move_cash(self, src: str, dst: str, units: int) -> None:
        self.accounts[src].cash_units -= units
        self.accounts[dst].cash_units += units

    def add_isolated_margin(self, account_id: str, ticker: str, amount: float, now=None) -> str | None:
        """Move `amount` (A$, negative to withdraw) between the cross balance and an isolated position."""
        sub = self.sub_account(account_id, ticker)
        if sub is None:
            return "no_isolated_position"
        units = round(float(amount) * UNITS_PER_DOLLAR)
        if units >= 0:
            if self._free_units(account_id) < units:
                return "insufficient_margin"
            self._move_cash(account_id, sub, units)
            return None
        if self.value(sub) + units / UNITS_PER_DOLLAR < self.initial_required(sub):
            return "insufficient_isolated_margin"
        self._move_cash(sub, account_id, -units)
        return None

    def sweep_isolated(self) -> None:
        """Return the margin of closed isolated positions (flat, no open orders) to the cross balance."""
        for sub, (parent, tk) in self.isolated.items():
            acct = self.accounts[sub]
            if acct.cash_units and not acct.positions.get(tk, 0) and not self.open_by_account[sub].get(tk):
                self._move_cash(sub, parent, acct.cash_units)

    # --- settlement: entry prices and fees ------------------------------------------------------------

    def _update_entry(self, account_id: str, ticker: str, dq: int, price: float) -> None:
        q0 = self.accounts[account_id].positions.get(ticker, 0)
        q1 = q0 + dq
        book = self.entry.setdefault(account_id, {})
        if q1 == 0:
            book.pop(ticker, None)
        elif q0 == 0 or (q0 > 0) == (dq > 0):
            book[ticker] = (abs(q0) * book.get(ticker, 0.0) + abs(dq) * price) / abs(q1)
        elif (q0 > 0) != (q1 > 0):          # flipped through zero
            book[ticker] = price

    def _transfer_position(self, src: str, dst: str, ticker: str, qty: int, cash_units: int) -> None:
        """Move `qty` contracts of `ticker` (signed, as seen by src: src's position falls by qty)
        from src to dst, with dst paying src `cash_units` (negative: src pays dst)."""
        price = abs(cash_units / qty) / UNITS_PER_DOLLAR * contract_divisor(ticker) if qty else 0.0
        self._update_entry(src, ticker, -qty, price)
        self._update_entry(dst, ticker, qty, price)
        s, d = self.accounts[src], self.accounts[dst]
        s.positions[ticker] = s.positions.get(ticker, 0) - qty
        d.positions[ticker] = d.positions.get(ticker, 0) + qty
        s.cash_units += cash_units
        d.cash_units -= cash_units

    def _settle(self, buyer: str, seller: str, ticker: str, units: int, qty: int, taker: str | None = None) -> None:
        price = units / UNITS_PER_DOLLAR
        self._update_entry(buyer, ticker, qty, price)
        self._update_entry(seller, ticker, -qty, price)
        super()._settle(buyer, seller, ticker, units, qty, taker)
        self.last_price[ticker] = price
        ins = self.accounts[INSURANCE_ACCOUNT]
        for acct_id in (buyer, seller):
            acct = self.accounts[acct_id]
            if acct.kind == "insurance" or (acct.kind == "bot" and not HOUSE_BOTS_PAY_FEES):
                continue
            fee = round(cash_units_of(ticker, units, qty) * (TAKER_FEE_BPS if acct_id == taker else MAKER_FEE_BPS) / 1e4)
            acct.cash_units -= fee
            ins.cash_units += fee
            self.fees_units += fee

    # --- views ------------------------------------------------------------------------------------------

    def position_rows(self, account_id: str) -> list[dict]:
        acct = self.accounts[account_id]
        cash = acct.cash_units / UNITS_PER_DOLLAR
        held = {tk: q for tk, q in sorted(acct.positions.items()) if q}
        value = self.value(account_id)
        rows = []
        for tk, q in held.items():
            mark, st, mmr = self._price_for(tk), self.state_of(tk), self.maintenance_rate_of(tk)
            others = cash + sum(self._notional(t2, qq) - abs(self._notional(t2, qq)) * self.maintenance_rate_of(t2)
                                for t2, qq in held.items() if t2 != tk)
            entry = self.entry_price(account_id, tk)
            rows.append({
                "ticker": tk, "qty": q, "entry_price": entry, "mark": mark,
                "oracle": self.oracle[tk]["price"], "state": st.value, "notional": abs(self._notional(tk, q)),
                "unrealised_pnl": None if entry is None else q * (mark - entry) / contract_divisor(tk),
                "leverage_setting": self.leverage_of(account_id, tk),
                "effective_leverage": abs(self._notional(tk, q)) / value if value > 0 else None,
                "max_leverage": self.max_leverage_of(tk),
                "maintenance_rate": mmr, "maintenance_leverage": MAINTENANCE_FRACTION / mmr,
                "leverage_phase": self.ramps[tk].phase,
                "liquidation_price": liquidation_price(q / contract_divisor(tk), others, mmr),
            })
        return rows

    def account_summary(self, account_id: str) -> dict:
        acct = self.accounts[account_id]
        value, mm, im = self.value(account_id), self.maintenance(account_id), self.initial_required(account_id)
        out = {
            "id": account_id, "kind": acct.kind, "mode": "isolated" if account_id in self.isolated else "cross",
            "cash": acct.cash_units / UNITS_PER_DOLLAR, "value": value, "maintenance": mm, "initial": im,
            "free_margin": value - im, "below_maintenance": self.below_maintenance(account_id),
            "positions": self.position_rows(account_id),
            "open_orders": [o.to_dict() for o in self.orders_of(account_id)],
        }
        if acct.kind == "margin" and account_id not in self.isolated:
            out["isolated"] = {tk: self.account_summary(sub) for sub, (p, tk) in self.isolated.items()
                               if p == account_id and (self.accounts[sub].cash_units or
                                                       self.accounts[sub].positions.get(tk, 0) or
                                                       self.open_by_account[sub].get(tk))}
        return out

    def total_value_units(self) -> int:
        """Sum of cash over all accounts (units). Equals deposits; positions net to zero per stock."""
        return sum(a.cash_units for a in self.accounts.values())

    def net_positions(self) -> dict[str, int]:
        return {tk: sum(a.positions.get(tk, 0) for a in self.accounts.values()) for tk in self.tickers}

    # --- persistence ------------------------------------------------------------------------------------

    LOG_KEEP = 20_000

    def state_dict(self) -> dict:
        d = super().state_dict()
        d["perp"] = {
            "handover_seconds": self.handover_seconds, "mark_max_move": self.mark_max_move,
            "deposits_units": self.deposits_units, "fees_units": self.fees_units,
            "oracle": {tk: {**o, "as_of": o["as_of"].isoformat()} for tk, o in self.oracle.items()},
            "marks": self.marks, "entry": self.entry, "lev": self.lev,
            "isolated": {k: list(v) for k, v in self.isolated.items()}, "last_price": self.last_price,
            "trackers": {tk: tr.state_dict() for tk, tr in self.trackers.items()},
            "ramps": {tk: r.to_dict() for tk, r in self.ramps.items()}, "leverage_caps": self.leverage_caps,
            "funding": {"hour": None if self.funding.hour is None else self.funding.hour.isoformat(),
                        "samples": self.funding.samples,
                        "last_sample": {tk: t.isoformat() for tk, t in self.funding.last_sample.items()}},
            "funding_log": self.funding_log[-self.LOG_KEEP:], "liquidation_log": self.liquidation_log[-self.LOG_KEEP:],
            "adl_log": self.adl_log[-self.LOG_KEEP:],
        }
        return d

    @classmethod
    def load_state(cls, store, path=None) -> "PerpExchange":
        store = Path(store)
        d = read_json(Path(path) if path is not None else store / "state.json")
        p = d["perp"]
        x = cls(d["tickers"], store=store, insurance_cash=0.0, handover_seconds=p["handover_seconds"],
                mark_max_move_bps_per_second=p["mark_max_move"], band_sigmas=d["band_sigmas"],
                band_min_bps=d["band_min_bps"])
        x._restore(d)
        x.deposits_units, x.fees_units = p["deposits_units"], p["fees_units"]
        x.oracle = {tk: {**o, "as_of": to_utc(pd.Timestamp(o["as_of"]))} for tk, o in p["oracle"].items()}
        x.marks, x.entry, x.lev, x.last_price = dict(p["marks"]), p["entry"], p["lev"], dict(p["last_price"])
        x.isolated = {k: tuple(v) for k, v in p["isolated"].items()}
        for tk, t in p["trackers"].items():
            tr = x.trackers[tk] = MarkTracker(handover_seconds=x.handover_seconds,
                                              max_move_bps_per_second=x.mark_max_move)
            tr.load(t)
        x.ramps = {tk: LeverageRamp.from_dict(r) for tk, r in p.get("ramps", {}).items()}
        x.leverage_caps = dict(p.get("leverage_caps", {}))
        for tk, o in x.oracle.items():               # state saved before the phase-in existed
            if tk not in x.ramps:
                x._update_ramp(tk, o["as_of"])
        f = p["funding"]
        x.funding.hour = None if f["hour"] is None else to_utc(pd.Timestamp(f["hour"]))
        x.funding.samples = {tk: list(v) for tk, v in f["samples"].items()}
        x.funding.last_sample = {tk: to_utc(pd.Timestamp(t)) for tk, t in f["last_sample"].items()}
        x.funding_log, x.liquidation_log, x.adl_log = p["funding_log"], p["liquidation_log"], p["adl_log"]
        return x
