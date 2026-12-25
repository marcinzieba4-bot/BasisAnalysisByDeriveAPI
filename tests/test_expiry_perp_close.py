"""Offline tests: a fake exchange and a fake clock drive Leg.run() through a whole settlement window."""
import argparse
import os
import random
import sys
import types
from decimal import Decimal as D

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import expiry_perp_close as m

T1 = 1798185600.0            # 2026-12-25 08:00 UTC
T0 = T1 - 1800


class Clock:
    def __init__(self, now): self.now = now
    def time(self): return self.now
    def sleep(self, s): self.now += max(s, 0)


class Exchange:
    def __init__(self, clock, opts, perp, max_clip=None, timeout_rate=0.0, partial_rate=0.0, key_from=0.0, seed=1):
        self.clock, self.opts, self.perp = clock, opts, D(perp)
        self.max_clip, self.timeout_rate, self.partial_rate, self.key_from = max_clip, timeout_rate, partial_rate, key_from
        self.trades, self.rng, self.wallet = [], random.Random(seed), None
        self.pk, self.acct = "0x" + "11" * 32, types.SimpleNamespace(address="0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A")

    def login(self):
        if self.clock.now < self.key_from: raise m.ApiError("Session key not found")
        self.wallet = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"

    def call(self, method, p, relay=False):
        self.clock.now += 0.3
        if method == "private/get_subaccount":
            live = self.opts if self.clock.now < T1 else []
            pos = [{"instrument_name": n, "amount": a, "index_price": "49000"} for n, a in live]
            if self.perp: pos.append({"instrument_name": "BTC-PERP", "amount": str(self.perp), "index_price": "49000"})
            return {"subaccount_value": "1", "initial_margin": "1", "maintenance_margin": "1", "positions": pos}
        if method == "public/get_instrument":
            return dict(amount_step="0.0001", minimum_amount="0.01", tick_size="0.1", taker_fee_rate="0.0003", base_fee="0.01",
                        base_asset_address="0x" + "22" * 20, base_asset_sub_id="0")
        if method == "public/get_ticker": return {"a": "49001", "b": "49000", "M": "49000.5"}
        if method == "private/get_trade_history":
            return {"trades": list(self.trades), "pagination": {"num_pages": 1}}
        assert method == "private/order" and relay and p["reduce_only"] is True and p["time_in_force"] == "ioc", method
        q = D(p["amount"])
        assert q >= D("0.01") and q % D("0.0001") == 0
        if self.max_clip and q > D(self.max_clip): raise m.ApiError("Insufficient buying power")
        lost = self.rng.random() < self.timeout_rate
        if lost and self.rng.random() < .5: raise TimeoutError("never arrived")
        if self.rng.random() < self.partial_rate: q = (q / 2).quantize(D("0.0001"))
        self.perp += q if p["direction"] == "buy" else -q
        self.trades.append(dict(label=p["label"], trade_amount=str(q), trade_price="49001", t=self.clock.now))
        if lost: raise TimeoutError("answer lost")
        return {"order": dict(filled_amount=str(q), average_price="49001", order_status="filled")}


def leg(monkeypatch, clock, ex):
    monkeypatch.setattr(m, "time", clock)
    monkeypatch.setattr(m, "Client", lambda env: ex)
    a = argparse.Namespace(expiry="20261225", live=True, slice_sec=60, max_clip="1.5", max_orders=6, slippage="0.001",
                           max_vs_mark="0.003", catch_up_min=5)
    return m.Leg("DERIVE_X_API:1", a, T0, T1)


SYN = [("BTC-20261225-40000-C", "0.7"), ("BTC-20261225-40000-P", "-0.7"), ("BTC-20270326-40000-C", "5")]


@pytest.mark.parametrize("kw", [{}, {"max_clip": "0.02"}, {"timeout_rate": .3}, {"partial_rate": .5},
                                {"max_clip": "0.024", "timeout_rate": .3, "partial_rate": .3}])
@pytest.mark.parametrize("seed", range(20))
def test_closes_exactly_the_target(monkeypatch, kw, seed):
    clock = Clock(T0 - 900); ex = Exchange(clock, SYN, "-2.0", seed=seed, **kw)
    leg(monkeypatch, clock, ex).run()
    assert abs(ex.perp - D("-1.3")) < D("0.01")          # 0.7 closed, the rest of the short is untouched
    assert all(T0 <= t["t"] <= T1 + 310 for t in ex.trades)


def test_even_over_the_window(monkeypatch):
    clock = Clock(T0 - 900); ex = Exchange(clock, SYN, "-2.0")
    leg(monkeypatch, clock, ex).run()
    for minute in range(1, 30):                          # never ahead/behind the linear path by over ~1 slice + minimum
        done = sum(D(t["trade_amount"]) for t in ex.trades if t["t"] <= T0 + 60 * minute)
        assert abs(done - D("0.7") * minute / 30) <= D("0.035")
    assert ex.trades[-1]["t"] < T1


def test_restart_does_not_double_close(monkeypatch):
    clock = Clock(T0 - 900); ex = Exchange(clock, SYN, "-2.0")
    first = leg(monkeypatch, clock, ex); first.plan()
    for k in range(12):
        clock.now = max(clock.now, T0 + 60 * k + 30); first.step_once(clock.now)
    assert ex.trades
    clock.now = T0 + 20 * 60                             # crashed for 8 minutes, new process
    leg(monkeypatch, clock, ex).run()
    assert abs(ex.perp - D("-1.3")) < D("0.01")


def test_late_key_catches_up(monkeypatch):
    clock = Clock(T0 - 900); ex = Exchange(clock, SYN, "-2.0", key_from=T0 + 900)
    leg(monkeypatch, clock, ex).run()
    assert abs(ex.perp - D("-1.3")) < D("0.01") and ex.trades[0]["t"] > T0 + 900


def test_never_flips_the_perp(monkeypatch):
    clock = Clock(T0 - 900); ex = Exchange(clock, SYN, "-0.3")
    leg(monkeypatch, clock, ex).run()
    assert ex.perp == 0


def test_worthless_options_need_no_trade(monkeypatch):
    clock = Clock(T0 - 900); ex = Exchange(clock, [("BTC-20261225-60000-C", "3")], "-2.0")
    leg(monkeypatch, clock, ex).run()
    assert not ex.trades and ex.perp == D("-2.0")


def test_near_strike_is_refused(monkeypatch):
    clock = Clock(T0 - 900); ex = Exchange(clock, [("BTC-20261225-49500-C", "3")], "-3")
    leg(monkeypatch, clock, ex).run()
    assert not ex.trades
