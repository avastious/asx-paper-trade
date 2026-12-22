"""Paper spot market: one price-time priority limit order book per stock, paper
accounts, a price band around the oracle, and a trade log.

Orders. Limit (rests until filled or cancelled) and market (immediate or cancel:
whatever cannot fill at once is cancelled). Incoming orders match against the best
opposite price first and, within a price, the oldest order first; a trade prints at
the resting order's price. Partial fills leave the remainder working.

Self-trade prevention. If an incoming order would match a resting order of the same
account, the resting order is cancelled (reason self_trade_prevented) and matching
continues. This keeps a bot's own bid and ask from trading with each other.

Price band. Each stock has a reference (the Phase 1 oracle price and its one-sigma
uncertainty). Limit orders priced outside
    price * exp(+-max(band_sigmas * sigma, band_min_bps / 1e4))
are rejected, market orders do not fill outside it, and resting orders left outside
when the reference moves are cancelled. Without a reference the stock does not trade.

Accounts. Users ("user") have cash and shares and no margin: a buy needs free cash
(cash minus open buy orders at their limit; a market buy is checked against the cost
of sweeping the book), a sell needs free shares (no short selling). Bots ("bot") are
the house market makers: no cash check, short positions allowed, but a hard position
limit per stock that counts open orders, so |position| can never exceed it.

Prices are integer units of $0.001 inside (engine/ticks.py) and cash is integer
units too, so cash and shares are conserved exactly. Times are tz-aware UTC.
Persistence (optional `store`): trades are appended to store/trades/YYYY-MM-DD.jsonl
(Sydney date) and save_state() writes store/state.json (accounts, open orders, references).
"""
import bisect
import json
import math
import numbers
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from config.market import LEARNING_HALFLIFE_MINUTES, PRICE_BAND_MIN_BPS, PRICE_BAND_SIGMAS
from engine.ticks import _units_on_tick, contract_divisor, from_units, to_units
from ingest.durable import read_json, write_json
from session.state import SYDNEY, to_utc

SIDES = ("buy", "sell")
TYPES = ("limit", "market")
KINDS = ("user", "bot")
USER_FLOW_KINDS = ("user", "margin")   # whose fills count as user flow for the bots' learning signal
UNITS_PER_DOLLAR = 1000
RECENT_CLOSED = 20_000


def cash_units_of(ticker: str, units: int, qty: int) -> int:
    """Exact cash (units of $0.001) for `qty` contracts at a price of `units`."""
    cash, rest = divmod(units * qty, contract_divisor(ticker))
    if rest:
        raise ValueError(f"{qty} {ticker} at {units} units is not a whole number of cash units")
    return cash


@dataclass
class Order:
    id: int
    account: str
    ticker: str
    side: str
    type: str
    price_units: int | None
    qty: int
    remaining: int
    created: pd.Timestamp
    status: str = "open"          # open, partial, filled, cancelled
    reason: str | None = None
    tag: str | None = None

    @property
    def price(self) -> float | None:
        return None if self.price_units is None else from_units(self.price_units)

    @property
    def filled(self) -> int:
        return self.qty - self.remaining

    def to_dict(self) -> dict:
        return {"id": self.id, "account": self.account, "ticker": self.ticker, "side": self.side,
                "type": self.type, "price": self.price, "qty": self.qty, "remaining": self.remaining,
                "created": self.created.isoformat(), "status": self.status, "reason": self.reason, "tag": self.tag}

    @classmethod
    def from_dict(cls, d: dict) -> "Order":
        return cls(id=d["id"], account=d["account"], ticker=d["ticker"], side=d["side"], type=d["type"],
                   price_units=None if d["price"] is None else to_units(d["price"]), qty=d["qty"],
                   remaining=d["remaining"], created=to_utc(pd.Timestamp(d["created"])), status=d["status"],
                   reason=d["reason"], tag=d.get("tag"))


@dataclass
class Trade:
    id: int
    ticker: str
    price: float
    qty: int
    buyer: str
    seller: str
    buy_order: int
    sell_order: int
    aggressor: str                # side of the incoming order
    ts: pd.Timestamp

    @property
    def notional(self) -> float:
        """Traded value in A$ (qty is contracts)."""
        return self.price * self.qty / contract_divisor(self.ticker)

    def to_dict(self) -> dict:
        return {"id": self.id, "ticker": self.ticker, "price": self.price, "qty": self.qty,
                "notional": self.notional, "buyer": self.buyer,
                "seller": self.seller, "buy_order": self.buy_order, "sell_order": self.sell_order,
                "aggressor": self.aggressor, "ts": self.ts.isoformat()}


@dataclass
class OrderResult:
    ok: bool
    order: Order | None = None
    trades: list = field(default_factory=list)
    reason: str | None = None


@dataclass
class Account:
    id: str
    kind: str
    cash_units: int = 0
    positions: dict = field(default_factory=dict)        # ticker -> shares
    position_limits: dict = field(default_factory=dict)  # ticker -> max |shares| (bots)


class _Book:
    """Price levels per side: price_units -> FIFO deque of orders; sorted price list per side."""

    def __init__(self):
        self.levels = {"buy": {}, "sell": {}}
        self.prices = {"buy": [], "sell": []}   # ascending

    def add(self, o: Order) -> None:
        lv = self.levels[o.side]
        if o.price_units not in lv:
            lv[o.price_units] = deque()
            bisect.insort(self.prices[o.side], o.price_units)
        lv[o.price_units].append(o)

    def remove(self, o: Order) -> None:
        q = self.levels[o.side][o.price_units]
        q.remove(o)
        if not q:
            del self.levels[o.side][o.price_units]
            self.prices[o.side].remove(o.price_units)

    def best(self, side: str) -> int | None:
        p = self.prices[side]
        if not p:
            return None
        return p[-1] if side == "buy" else p[0]

    def walk(self, side: str):
        """Levels of `side` from best to worst: (price_units, deque)."""
        prices = reversed(self.prices[side]) if side == "buy" else iter(self.prices[side])
        for p in list(prices):
            yield p, self.levels[side][p]


class Exchange:
    kinds = KINDS          # account kinds this exchange accepts (engine/perps.py adds its own)

    def __init__(self, tickers, band_sigmas: float = PRICE_BAND_SIGMAS, band_min_bps: float = PRICE_BAND_MIN_BPS,
                 store: Path | None = None, keep_trades: int = 200_000,
                 flow_halflife_minutes: float = LEARNING_HALFLIFE_MINUTES):
        self.tickers = list(tickers)
        self.band_sigmas = float(band_sigmas)
        self.band_min_bps = float(band_min_bps)
        self.store = None if store is None else Path(store)
        self.books = {tk: _Book() for tk in self.tickers}
        self.accounts: dict[str, Account] = {}
        self.open_orders: dict[int, Order] = {}
        self.open_by_account: dict[str, dict[str, set]] = {}   # account -> ticker -> order ids
        self.recent: OrderedDict[int, Order] = OrderedDict()
        self.refs: dict[str, dict] = {}
        self._trades: deque = deque(maxlen=keep_trades)
        self.next_order_id = 1
        self.next_trade_id = 1
        self.trade_listeners = []   # callables(trade, exchange)
        # Net user flow per stock (signed notional of user fills, buys +), decayed exponentially.
        self.flow_halflife = pd.Timedelta(minutes=flow_halflife_minutes)
        self._flow: dict[str, tuple[float, pd.Timestamp]] = {}

    # --- accounts ---------------------------------------------------------------------

    def open_account(self, account_id: str, kind: str = "user", cash: float = 0.0, positions=None,
                     position_limits=None) -> Account:
        if kind not in self.kinds:
            raise ValueError(f"kind must be one of {self.kinds}")
        if account_id in self.accounts:
            raise ValueError(f"account {account_id!r} exists")
        acct = Account(account_id, kind, round(cash * UNITS_PER_DOLLAR), dict(positions or {}),
                       dict(position_limits or {}))
        self.accounts[account_id] = acct
        self.open_by_account[account_id] = {}
        return acct

    def _open_of(self, account_id: str, ticker: str | None = None, side: str | None = None):
        by_ticker = self.open_by_account[account_id]
        sets = [by_ticker.get(ticker, ())] if ticker is not None else list(by_ticker.values())
        for ids in sets:
            for oid in ids:
                o = self.open_orders[oid]
                if side is None or o.side == side:
                    yield o

    def _available_cash_units(self, acct: Account) -> int:
        reserved = sum(cash_units_of(o.ticker, o.price_units, o.remaining) for o in self._open_of(acct.id, side="buy"))
        return acct.cash_units - reserved

    def _available_shares(self, acct: Account, ticker: str) -> int:
        return acct.positions.get(ticker, 0) - sum(o.remaining for o in self._open_of(acct.id, ticker, "sell"))

    def orders_of(self, account_id: str, ticker: str | None = None, side: str | None = None) -> list[Order]:
        """Open orders of an account, oldest first."""
        return sorted(self._open_of(account_id, ticker, side), key=lambda o: o.id)

    def account_view(self, account_id: str) -> dict:
        acct = self.accounts[account_id]
        return {
            "id": acct.id, "kind": acct.kind,
            "cash": acct.cash_units / UNITS_PER_DOLLAR,
            "available_cash": self._available_cash_units(acct) / UNITS_PER_DOLLAR,
            "positions": {tk: q for tk, q in sorted(acct.positions.items()) if q != 0},
            "position_limits": dict(acct.position_limits),
            "open_orders": [o.to_dict() for o in sorted(self._open_of(account_id), key=lambda o: o.id)],
        }

    def add_ticker(self, ticker: str) -> bool:
        """Add an empty book for a new stock (a wider live universe after a restart)."""
        if ticker in self.books:
            return False
        self.tickers.append(ticker)
        self.books[ticker] = _Book()
        return True

    # --- reference and band ---------------------------------------------------------------

    def set_reference(self, ticker: str, price: float, sigma: float, now, state: str | None = None) -> list[Order]:
        """Set the oracle reference; cancel resting orders now outside the band. Returns them."""
        now = to_utc(now)
        half = max(self.band_sigmas * float(sigma), self.band_min_bps / 1e4)
        lo, hi = float(price) * math.exp(-half), float(price) * math.exp(half)
        self.refs[ticker] = {"price": float(price), "sigma": float(sigma), "band_lo": lo, "band_hi": hi,
                             "lo_units": math.ceil(lo * UNITS_PER_DOLLAR - 1e-9),
                             "hi_units": math.floor(hi * UNITS_PER_DOLLAR + 1e-9),
                             "state": state, "as_of": now}
        cancelled = []
        book = self.books[ticker]
        for side in SIDES:
            for p, q in list(book.walk(side)):
                if not (self.refs[ticker]["lo_units"] <= p <= self.refs[ticker]["hi_units"]):
                    for o in list(q):
                        self._close(o, "cancelled", "outside_price_band")
                        cancelled.append(o)
        return cancelled

    def clear_reference(self, ticker: str) -> None:
        """Remove the reference (stale oracle): no new orders until a fresh one arrives."""
        self.refs.pop(ticker, None)

    def reference(self, ticker: str) -> dict | None:
        r = self.refs.get(ticker)
        return None if r is None else {k: r[k] for k in ("price", "sigma", "band_lo", "band_hi", "state", "as_of")}

    def band(self, ticker: str) -> tuple[float, float]:
        r = self.refs[ticker]
        return r["band_lo"], r["band_hi"]

    def _in_band(self, ticker: str, units: int) -> bool:
        r = self.refs[ticker]
        return r["lo_units"] <= units <= r["hi_units"]

    # --- book queries ----------------------------------------------------------------------

    def best_bid(self, ticker: str) -> float | None:
        b = self.books[ticker].best("buy")
        return None if b is None else from_units(b)

    def best_ask(self, ticker: str) -> float | None:
        a = self.books[ticker].best("sell")
        return None if a is None else from_units(a)

    def depth(self, ticker: str, levels: int = 10) -> dict:
        book = self.books[ticker]
        out = {}
        for side, key in (("buy", "bids"), ("sell", "asks")):
            rows = []
            for p, q in book.walk(side):
                rows.append((from_units(p), sum(o.remaining for o in q), len(q)))
                if len(rows) >= levels:
                    break
            out[key] = rows
        return out

    def order(self, order_id: int) -> Order | None:
        return self.open_orders.get(order_id) or self.recent.get(order_id)

    def trades(self, ticker: str | None = None, limit: int | None = None) -> list[Trade]:
        rows = [tr for tr in self._trades if ticker is None or tr.ticker == ticker]
        return rows[-limit:] if limit else rows

    # --- orders ----------------------------------------------------------------------------

    def _reject(self, reason: str) -> OrderResult:
        return OrderResult(ok=False, reason=reason)

    def _sweep_cost_units(self, account_id: str, ticker: str, side: str, qty: int) -> int:
        """Cost of filling `qty` at once against the opposite side (own orders and out-of-band levels skipped)."""
        opp = "sell" if side == "buy" else "buy"
        cost, left = 0, qty
        for p, q in self.books[ticker].walk(opp):
            if left <= 0 or not self._in_band(ticker, p):
                break
            for o in q:
                if o.account == account_id:
                    continue
                f = min(left, o.remaining)
                cost += cash_units_of(ticker, p, f)
                left -= f
                if left <= 0:
                    break
        return cost

    def place(self, account_id: str, ticker: str, side: str, qty, now, order_type: str = "limit",
              price: float | None = None, tag: str | None = None, reduce_only: bool = False) -> OrderResult:
        now = to_utc(now)
        acct = self.accounts.get(account_id)
        if acct is None:
            return self._reject("unknown_account")
        if ticker not in self.books:
            return self._reject("unknown_ticker")
        if side not in SIDES:
            return self._reject("bad_side")
        if order_type not in TYPES:
            return self._reject("bad_order_type")
        if isinstance(qty, bool) or not (isinstance(qty, numbers.Integral) or (isinstance(qty, float) and qty.is_integer())):
            return self._reject("bad_quantity")
        qty = int(qty)
        if qty <= 0:
            return self._reject("bad_quantity")
        units = None
        if order_type == "limit":
            if price is None:
                return self._reject("limit_needs_price")
            try:
                units = to_units(float(price))
            except (TypeError, ValueError):
                return self._reject("price_not_on_tick")
            if not _units_on_tick(units, ticker):
                return self._reject("price_not_on_tick")
        if ticker not in self.refs:
            return self._reject("no_reference_price")
        if units is not None and not self._in_band(ticker, units):
            return self._reject("outside_price_band")

        reason = self._risk_check(acct, ticker, side, qty, units, order_type, reduce_only)
        if reason is not None:
            return self._reject(reason)

        o = Order(id=self.next_order_id, account=account_id, ticker=ticker, side=side, type=order_type,
                  price_units=units, qty=qty, remaining=qty, created=now, tag=tag)
        self.next_order_id += 1
        trades = self._match(o, now)
        if o.remaining == 0:
            o.status = "filled"
            self._remember(o)
        elif order_type == "market":
            o.status, o.reason = "cancelled", ("ioc_remainder" if trades else "no_liquidity")
            self._remember(o)
        else:
            o.status = "partial" if trades else "open"
            self.books[ticker].add(o)
            self.open_orders[o.id] = o
            self.open_by_account[account_id].setdefault(ticker, set()).add(o.id)
        return OrderResult(ok=True, order=o, trades=trades)

    def _risk_check(self, acct: Account, ticker: str, side: str, qty: int, units: int | None, order_type: str,
                    reduce_only: bool = False) -> str | None:
        """Reject reason for a new order, or None. Users: cash and shares. Bots: position limit."""
        account_id = acct.id
        if acct.kind == "user":
            if side == "buy":
                need = cash_units_of(ticker, units, qty) if units is not None else self._sweep_cost_units(account_id, ticker, side, qty)
                if need > self._available_cash_units(acct):
                    return "insufficient_cash"
            elif qty > self._available_shares(acct, ticker):
                return "insufficient_position"
            return None
        limit = acct.position_limits.get(ticker, 0)
        pos = acct.positions.get(ticker, 0)
        if side == "buy":
            worst = pos + sum(o.remaining for o in self._open_of(account_id, ticker, "buy")) + qty
            if worst > limit:
                return "position_limit"
        else:
            worst = pos - sum(o.remaining for o in self._open_of(account_id, ticker, "sell")) - qty
            if worst < -limit:
                return "position_limit"
        return None

    def _match(self, o: Order, now: pd.Timestamp) -> list[Trade]:
        book = self.books[o.ticker]
        opp = "sell" if o.side == "buy" else "buy"
        trades = []
        while o.remaining > 0:
            best = book.best(opp)
            if best is None:
                break
            if o.type == "limit":
                if (o.side == "buy" and best > o.price_units) or (o.side == "sell" and best < o.price_units):
                    break
            elif not self._in_band(o.ticker, best):
                break
            resting = book.levels[opp][best][0]
            if resting.account == o.account:
                self._close(resting, "cancelled", "self_trade_prevented")
                continue
            fill = min(o.remaining, resting.remaining)
            buy, sell = (o, resting) if o.side == "buy" else (resting, o)
            self._settle(buy.account, sell.account, o.ticker, best, fill, taker=o.account)
            tr = Trade(id=self.next_trade_id, ticker=o.ticker, price=from_units(best), qty=fill,
                       buyer=buy.account, seller=sell.account, buy_order=buy.id, sell_order=sell.id,
                       aggressor=o.side, ts=now)
            self.next_trade_id += 1
            trades.append(tr)
            self._record_trade(tr)
            o.remaining -= fill
            resting.remaining -= fill
            if resting.remaining == 0:
                self._close(resting, "filled", None)
            else:
                resting.status = "partial"
        return trades

    def _settle(self, buyer: str, seller: str, ticker: str, units: int, qty: int, taker: str | None = None) -> None:
        b, s = self.accounts[buyer], self.accounts[seller]
        cash = cash_units_of(ticker, units, qty)
        b.cash_units -= cash
        s.cash_units += cash
        b.positions[ticker] = b.positions.get(ticker, 0) + qty
        s.positions[ticker] = s.positions.get(ticker, 0) - qty

    def _remember(self, o: Order) -> None:
        self.recent[o.id] = o
        while len(self.recent) > RECENT_CLOSED:
            self.recent.popitem(last=False)

    def _close(self, o: Order, status: str, reason: str | None) -> None:
        self.books[o.ticker].remove(o)
        self.open_orders.pop(o.id, None)
        self.open_by_account[o.account].get(o.ticker, set()).discard(o.id)
        o.status, o.reason = status, reason
        self._remember(o)

    def cancel(self, account_id: str, order_id: int, now=None) -> bool:
        o = self.open_orders.get(order_id)
        if o is None or o.account != account_id:
            return False
        self._close(o, "cancelled", "cancelled_by_owner")
        return True

    def cancel_all(self, account_id: str, ticker: str | None = None) -> int:
        orders = list(self._open_of(account_id, ticker))
        for o in orders:
            self._close(o, "cancelled", "cancelled_by_owner")
        return len(orders)

    # --- trade log and persistence ------------------------------------------------------------

    def user_flow(self, ticker: str, now) -> float:
        """Net user buying (+) or selling (-) in AUD, decayed with the flow half-life to `now`."""
        value, as_of = self._flow.get(ticker, (0.0, None))
        if as_of is None:
            return 0.0
        dt = max(to_utc(now) - as_of, pd.Timedelta(0))
        return value * 0.5 ** (dt / self.flow_halflife)

    def _record_trade(self, tr: Trade) -> None:
        self._trades.append(tr)
        signed = tr.notional * ((self.accounts[tr.buyer].kind in USER_FLOW_KINDS)
                                        - (self.accounts[tr.seller].kind in USER_FLOW_KINDS))
        if signed:
            self._flow[tr.ticker] = (self.user_flow(tr.ticker, tr.ts) + signed, tr.ts)
        for fn in self.trade_listeners:
            fn(tr, self)
        if self.store is not None:
            path = self.store / "trades" / f"{tr.ts.tz_convert(SYDNEY).date().isoformat()}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(tr.to_dict()) + "\n")

    def state_dict(self) -> dict:
        return {
            "contract_divisors": {tk: contract_divisor(tk) for tk in self.tickers if contract_divisor(tk) != 1},
            "tickers": self.tickers, "band_sigmas": self.band_sigmas, "band_min_bps": self.band_min_bps,
            "next_order_id": self.next_order_id, "next_trade_id": self.next_trade_id,
            "accounts": [{"id": a.id, "kind": a.kind, "cash_units": a.cash_units, "positions": a.positions,
                          "position_limits": a.position_limits} for a in self.accounts.values()],
            "open_orders": [o.to_dict() for o in sorted(self.open_orders.values(), key=lambda o: o.id)],
            "refs": {tk: {**{k: v for k, v in r.items() if k != "as_of"}, "as_of": r["as_of"].isoformat()}
                     for tk, r in self.refs.items()},
        }

    def save_state(self, path: Path | None = None) -> Path:
        path = Path(path) if path is not None else self.store / "state.json"
        return write_json(path, self.state_dict(), indent=1)

    @classmethod
    def load_state(cls, store: Path, path: Path | None = None) -> "Exchange":
        store = Path(store)
        d = read_json(Path(path) if path is not None else store / "state.json")
        x = cls(d["tickers"], d["band_sigmas"], d["band_min_bps"], store=store)
        x._restore(d)
        return x

    def _restore(self, d: dict) -> None:
        """Accounts, open orders (with their time priority), references and ids from state_dict().
        Quantities saved under a larger contract are converted to today's contract size, so
        every position, order and limit keeps its value (cash and prices do not change)."""
        saved = d.get("contract_divisors", {})       # absent before 2026-12-22: 1 everywhere

        def convert(tk: str, qty: int) -> int:
            new, old = contract_divisor(tk), saved.get(tk, 1)
            if new % old:
                raise ValueError(f"{tk}: cannot convert quantities from contract divisor {old} to {new}")
            return qty * (new // old)
        self.next_order_id, self.next_trade_id = d["next_order_id"], d["next_trade_id"]
        self.accounts, self.open_by_account = {}, {}
        for a in d["accounts"]:
            self.accounts[a["id"]] = Account(a["id"], a["kind"], a["cash_units"],
                                             {tk: convert(tk, q) for tk, q in a["positions"].items()},
                                             {tk: convert(tk, q) for tk, q in a["position_limits"].items()})
            self.open_by_account[a["id"]] = {}
        for tk, r in d["refs"].items():
            self.refs[tk] = {**r, "as_of": to_utc(pd.Timestamp(r["as_of"]))}
        for od in d["open_orders"]:   # in id order, so time priority is kept
            o = Order.from_dict(od)
            o.qty, o.remaining = convert(o.ticker, o.qty), convert(o.ticker, o.remaining)
            self.books[o.ticker].add(o)
            self.open_orders[o.id] = o
            self.open_by_account[o.account].setdefault(o.ticker, set()).add(o.id)
