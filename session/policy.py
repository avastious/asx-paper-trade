"""What the session state decides, in one place: oracle source, bot spreads and sizes,
max leverage, maintenance margin and whether liquidations run.

The state itself is session/state.py (a pure function of the UTC instant and the
ticker); the table is SESSION_POLICY in config/market.py.
"""
from dataclasses import dataclass

from config.market import SESSION_POLICY
from config.perps import MAINTENANCE_FRACTION
from session.state import SessionState


@dataclass(frozen=True)
class StatePolicy:
    state: SessionState
    oracle_sources: tuple[str, ...]
    spread_mult: float
    size_mult: float
    max_leverage: int
    liquidations: bool

    @property
    def maintenance_rate(self) -> float:
        """Maintenance margin per unit of notional: half the initial margin at max leverage."""
        return MAINTENANCE_FRACTION / self.max_leverage


def policy(state) -> StatePolicy:
    s = SessionState(state)
    p = SESSION_POLICY[s.value]
    return StatePolicy(s, tuple(p["oracle_sources"]), float(p["spread_mult"]), float(p["size_mult"]),
                       int(p["max_leverage"]), bool(p["liquidations"]))


def max_leverage(state) -> int:
    return policy(state).max_leverage


def maintenance_rate(state) -> float:
    return policy(state).maintenance_rate


def liquidations_allowed(state) -> bool:
    return policy(state).liquidations
