"""ASX price steps and tick rounding (written before engine/ticks.py).

ASX equity price steps (ASX Operating Rules procedures, as published for ASX Trade):
  price up to and including 10 cents      0.1 cent
  over 10 cents, up to and including $2   0.5 cent
  over $2                                 1 cent
"""
import pytest

from config.market import ASX_PRICE_STEPS
from engine.ticks import from_units, is_on_tick, round_down, round_nearest, round_up, tick_size, to_units


def test_table_matches_asx_steps():
    assert ASX_PRICE_STEPS == ((0.10, 0.001), (2.00, 0.005), (None, 0.01))


@pytest.mark.parametrize("price,step", [
    (0.001, 0.001), (0.05, 0.001), (0.10, 0.001), (0.105, 0.005), (1.50, 0.005), (2.00, 0.005),
    (2.01, 0.01), (45.23, 0.01), (167.61, 0.01),
])
def test_tick_size(price, step):
    assert tick_size(price) == pytest.approx(step)


def test_units_are_exact_tenths_of_a_cent():
    assert to_units(45.23) == 45230
    assert from_units(45230) == pytest.approx(45.23)
    assert to_units(0.1 + 0.2) == 300  # float noise is absorbed
    with pytest.raises(ValueError):
        to_units(1.0004)
    with pytest.raises(ValueError):
        to_units(0.0)


@pytest.mark.parametrize("price,ok", [
    (45.23, True), (45.235, False), (1.995, True), (1.997, False), (2.00, True), (2.005, False),
    (0.101, False), (0.105, True), (0.099, True),
])
def test_on_tick(price, ok):
    assert is_on_tick(price) is ok


def test_rounding_directions():
    assert from_units(round_down(45.237)) == pytest.approx(45.23)
    assert from_units(round_up(45.231)) == pytest.approx(45.24)
    assert from_units(round_nearest(45.236)) == pytest.approx(45.24)
    # On-tick prices are unchanged.
    assert from_units(round_down(45.23)) == pytest.approx(45.23)
    assert from_units(round_up(45.23)) == pytest.approx(45.23)
    # Across the $2 boundary: rounding stays on a valid step of its result.
    assert from_units(round_down(2.004)) == pytest.approx(2.00)
    assert from_units(round_up(1.998)) == pytest.approx(2.00)
    assert from_units(round_up(2.001)) == pytest.approx(2.01)
    assert from_units(round_down(1.997)) == pytest.approx(1.995)
    assert from_units(round_up(0.1004)) == pytest.approx(0.105)


def test_rounded_prices_are_always_valid():
    p = 0.0015
    while p < 300:
        for f in (round_down, round_up, round_nearest):
            assert is_on_tick(from_units(f(p))), (p, f.__name__)
        p *= 1.0137
