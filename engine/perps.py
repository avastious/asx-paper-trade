"""Paper perpetuals on the ASX stocks: margin accounts, leverage by session state, fees,
mark price, hourly funding, liquidations, the insurance fund and auto-deleveraging.

Built on the spot matching engine (engine/exchange.py): one price-time book per stock,
the same price band around the oracle, the same integer cash units. A perp position is
accounted as cash plus shares, like spot, except that shorts are allowed and orders are
checked against margin instead of cash:

    value(account)       = cash + sum(q * mark)
    maintenance(account) = sum(|q| * mark * maintenance_rate(state))
    initial(account)     = sum(worst-case |q| incl. open orders * mark / leverage)

Margin is a stand-in for the Aureous model (Hyperliquid's public model, config/perps.py).
Accounts:
  margin     a user. Cross margin by default: one cash balance backs every position.
             An isolated position lives in a sub-account "<account>~<ticker>" holding only
             that stock and its own margin, moved over from the cross balance.
  bot        the house market makers (engine/../bots): no margin, a hard position limit.
  insurance  the insurance fund: receives fees and backstops liquidations.

New risk must meet the initial margin at min(leverage setting, the state's max leverage);
an order that only reduces a position is always accepted. Maintenance follows the
current state, so when the max leverage drops (e.g. 16:11, 10x -> 5x) positions are not
grandfathered: an account left below the new maintenance is partially liquidated.

Every transfer (trades, fees, funding, liquidation takeovers, ADL) moves integer cash
units between accounts, and every long has a short, so the sum of all account values
equals the sum of deposits exactly.
"""
import math

from config.perps import (
    DEFAULT_LEVERAGE, HANDOVER_SECONDS, INSURANCE_ACCOUNT, INSURANCE_SEED_CASH, LEVERAGE_SETTING_MAX, MAKER_FEE_BPS,
    TAKER_FEE_BPS,
)
from engine.exchange import UNITS_PER_DOLLAR, Account, Exchange, Order
from engine.funding import FundingClock, funding_payments, premium
from engine.margin import effective_leverage, liquidation_price
from engine.mark import MarkTracker
from session.policy import liquidations_allowed, maintenance_rate
from session.state import SessionState, to_utc

ISO_SEP = "~"


class PerpExchange(Exchange):
    kinds = ("bot", "margin", "insurance")

    def __init__(self, tickers, store=None, insurance_cash: float = INSURANCE_SEED_CASH,
                 handover_seconds: float = HANDOVER_SECONDS, **kwargs):
        super().__init__(tickers, store=store, **kwargs)
        self.handover_seconds = float(handover_seconds)
        MarkTracker(handover_seconds=self.handover_seconds)       # validates the range
        self.oracle: dict[str, dict] = {}              # ticker -> price, sigma, state, source, as_of, stale
        self.marks: dict[str, float] = {}              # ticker -> current mark (engine/mark.py)
        self.trackers: dict[str, MarkTracker] = {}
        self.last_price: dict[str, float] = {}         # ticker -> last trade price
        self.funding = FundingClock()
        self.funding_log: list[dict] = []
        self.entry: dict[str, dict[str, float]] = {}   # account -> ticker -> average entry price
        self.lev: dict[str, dict[str, int]] = {}       # account -> ticker -> leverage setting
        self.isolated: dict[str, tuple[str, str]] = {} # sub-account -> (parent, ticker)
        self.deposits_units = 0
        self.fees_units = 0
        self.open_account(INSURANCE_ACCOUNT, kind="insurance", cash=insurance_cash)

    # --- accounts -------------------------------------------------------------------------

    def open_account(self, account_id: str, kind: str = "margin", cash: float = 0.0, positions=None,
                     position_limits=None) -> Account:
        acct = super().open_account(account_id, kind, cash, positions, position_limits)
        self.deposits_units += acct.cash_units
        return acct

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
        return self.set_reference(ticker, price, sigma, now, SessionState(state).value)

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
        for tk, o in self.oracle.items():
            if o["stale"] or tk not in self.refs:
                continue
            tr = self.trackers.get(tk)
            if tr is None:
                tr = self.trackers[tk] = MarkTracker(handover_seconds=self.handover_seconds)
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

    def run_liquidations(self, now) -> None:   # the liquidation engine (milestone C3)
        return None

    def _settle_funding(self, hour) -> None:
        ins = self.accounts[INSURANCE_ACCOUNT]
        for tk, info in self.funding.settle(hour).items():
            o = self.oracle[tk]
            pos = {a.id: a.positions.get(tk, 0) for a in self.accounts.values() if a.positions.get(tk, 0)}
            pays, residue = funding_payments(pos, o["price"], info["rate"])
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

    # --- valuation ----------------------------------------------------------------------------

    def value(self, account_id: str) -> float:
        acct = self.accounts[account_id]
        return acct.cash_units / UNITS_PER_DOLLAR + sum(q * self._price_for(tk) for tk, q in acct.positions.items() if q)

    def maintenance(self, account_id: str) -> float:
        acct = self.accounts[account_id]
        return sum(abs(q) * self._price_for(tk) * maintenance_rate(self.state_of(tk))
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
                lev = effective_leverage(self.leverage_of(account_id, tk), self.state_of(tk))
                need += worst * self._price_for(tk) / lev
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
        fee = qty * px * TAKER_FEE_BPS / 1e4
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
            need = self.initial_required(target, (ticker, side, qty)) + qty * px * TAKER_FEE_BPS / 1e4
            top_up = math.ceil((need - self.value(target)) * UNITS_PER_DOLLAR)
            if top_up > 0:
                if self._free_units(account_id) < top_up:
                    return OrderResult(ok=False, reason="insufficient_margin")
                self._move_cash(account_id, target, top_up)
        return self.place(target, ticker, side, qty, now, order_type=order_type, price=price, tag=tag,
                          reduce_only=reduce_only)

    def _free_units(self, account_id: str) -> int:
        """Cash (units) the cross account can move out without breaching its initial margin."""
        free = self.value(account_id) - self.initial_required(account_id)
        return max(0, min(self.accounts[account_id].cash_units, math.floor(free * UNITS_PER_DOLLAR)))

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
        if self.value(sub) + units / UNITS_PER_DOLLAR < self.initial_required(sub) or \
                self.accounts[sub].cash_units < -units:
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
        """Move `qty` shares of `ticker` (signed, as seen by src: src's position falls by qty)
        from src to dst, with dst paying src `cash_units` (negative: src pays dst)."""
        price = abs(cash_units / qty) / UNITS_PER_DOLLAR if qty else 0.0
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
            if acct.kind == "insurance":
                continue
            fee = round(units * qty * (TAKER_FEE_BPS if acct_id == taker else MAKER_FEE_BPS) / 1e4)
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
            mark, st = self._price_for(tk), self.state_of(tk)
            others = cash + sum(qq * self._price_for(t2) - abs(qq) * self._price_for(t2) * maintenance_rate(self.state_of(t2))
                                for t2, qq in held.items() if t2 != tk)
            entry = self.entry_price(account_id, tk)
            rows.append({
                "ticker": tk, "qty": q, "entry_price": entry, "mark": mark,
                "oracle": self.oracle[tk]["price"], "state": st.value, "notional": abs(q) * mark,
                "unrealised_pnl": None if entry is None else q * (mark - entry),
                "leverage_setting": self.leverage_of(account_id, tk),
                "effective_leverage": abs(q) * mark / value if value > 0 else None,
                "max_leverage": effective_leverage(LEVERAGE_SETTING_MAX, st),
                "maintenance_rate": maintenance_rate(st),
                "liquidation_price": liquidation_price(q, others, maintenance_rate(st)),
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
