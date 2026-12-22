"""A market-maker bot on the paper exchange: quotes a layered Avellaneda-Stoikov
ladder (bots/avellaneda.py) around each stock's reference price.

On refresh the bot computes its desired ladder, keeps resting orders that already
match it (same side, price and remaining size, so they keep their time priority),
cancels the rest, then places what is missing. Its exchange account is a "bot"
account whose hard position limit per stock is inventory_limit_notional / F at start.
A market in BOT_SIZE_SCALE (config/market.py: the ASX 200 perp) gets that multiple of
the bot's sizes and inventory limit.
"""
from dataclasses import replace
import math
from collections import Counter

from bots.avellaneda import BotParams, Quote, build_quotes, needs_refresh
from config.live import OPEN_SCHEDULE
from config.market import BOT_SIZE_SCALE, LEARNING_FLOW_NORM_NOTIONAL, LEARNING_WEIGHT
from engine.exchange import Exchange
from engine.reference import Reference
from engine.ticks import contract_divisor
from session.state import session_times, sydney_date, to_utc


class MarketMakerBot:
    def __init__(self, params: BotParams, exchange: Exchange, tickers, fair0: dict[str, float],
                 learning_weight: float = LEARNING_WEIGHT, schedule: str = OPEN_SCHEDULE):
        self.params = params
        self.x = exchange
        self.tickers = [tk for tk in tickers if tk in fair0]
        self.learning_weight = float(learning_weight)
        self.schedule = schedule
        existing = exchange.accounts.get(params.name)
        if existing is not None:   # reloaded exchange state: keep the account and its limits
            self.limits = {tk: existing.position_limits[tk] for tk in tickers if tk in existing.position_limits}
            self.tickers = list(self.limits)
        else:
            self.limits = {tk: int(self.params_for(tk).inventory_limit_notional / fair0[tk]) for tk in self.tickers}
            exchange.open_account(params.name, kind="bot", position_limits=self.limits)
        self.last: dict[str, tuple] = {}
        self.stats = {"orders_placed": 0, "qty_posted": 0, "cancels": 0, "rejects": Counter()}

    def add_ticker(self, ticker: str, fair: float) -> None:
        """Start quoting a stock added after the bot was made (limit from today's fair price)."""
        if ticker in self.limits:
            return
        self.limits[ticker] = int(self.params_for(ticker).inventory_limit_notional / fair)
        self.x.accounts[self.name].position_limits[ticker] = self.limits[ticker]
        self.tickers.append(ticker)

    def params_for(self, ticker: str) -> BotParams:
        """The bot's parameters in `ticker`'s market: sizes scaled by BOT_SIZE_SCALE and by the
        contract divisor, so that size / fair price is a number of contracts."""
        k = BOT_SIZE_SCALE.get(ticker, 1.0) * contract_divisor(ticker)
        if k == 1.0:
            return self.params
        return replace(self.params, size_notional=self.params.size_notional * k,
                       inventory_limit_notional=self.params.inventory_limit_notional * k)

    @property
    def name(self) -> str:
        return self.params.name

    def inventory(self, ticker: str) -> int:
        return self.x.accounts[self.name].positions.get(ticker, 0)

    def flow_signal(self, ticker: str, now) -> float:
        return math.tanh(self.x.user_flow(ticker, now) / LEARNING_FLOW_NORM_NOTIONAL)

    def desired(self, ticker: str, ref: Reference, now) -> list[Quote]:
        auction = session_times(sydney_date(now), ticker, self.schedule).auction_start
        band = self.x.band(ticker) if ticker in self.x.refs else None
        return build_quotes(self.params_for(ticker), ref.price, ref.sigma, self.inventory(ticker), self.limits[ticker], ref.state,
                            now, auction, flow_signal=self.flow_signal(ticker, now),
                            learning_weight=self.learning_weight, band=band, ticker=ticker)

    def refresh(self, ticker: str, ref: Reference, now, force: bool = False) -> bool:
        """Re-quote `ticker` if the refresh rule says so (or `force`). Returns True if it re-quoted."""
        now = to_utc(now)
        last_time, last_fair = self.last.get(ticker, (None, None))
        if not force and not needs_refresh(now, last_time, ref.price, last_fair, ticker=ticker):
            return False
        want = self.desired(ticker, ref, now)
        want_qty = {(q.side, q.price_units): q.qty for q in want}
        kept = set()
        for o in self.x.orders_of(self.name, ticker):
            key = (o.side, o.price_units)
            if want_qty.get(key) == o.remaining and key not in kept:
                kept.add(key)
            else:
                self.x.cancel(self.name, o.id, now)
                self.stats["cancels"] += 1
        for q in want:
            if (q.side, q.price_units) in kept:
                continue
            r = self.x.place(self.name, ticker, q.side, q.qty, now, price=q.price_units / 1000, tag="bot")
            if r.ok:
                self.stats["orders_placed"] += 1
                self.stats["qty_posted"] += q.qty
            else:
                self.stats["rejects"][r.reason] += 1
        self.last[ticker] = (now, ref.price)
        return True

    def pull(self, ticker: str | None = None) -> int:
        """Cancel the bot's resting orders (all stocks, or one)."""
        return self.x.cancel_all(self.name, ticker)

    def pnl(self, prices: dict[str, float]) -> float:
        """Mark-to-reference PnL: cash plus inventory valued at the reference prices (bots start flat)."""
        acct = self.x.accounts[self.name]
        return acct.cash_units / 1000 + sum(q * prices[tk] / contract_divisor(tk)
                                              for tk, q in acct.positions.items() if q)
