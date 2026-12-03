#!/usr/bin/env python3
"""Estimate how much ETH-PERP can be bought per Derive subaccount while keeping the downside
liquidation point at or below a target ETH price (default 1100), and the initial-margin limit.

Method (Derive has no "margin at a different spot" endpoint):
  * private/get_margin with simulated ETH-PERP buys -> requirement change per ETH bought and the
    initial-margin validity limit, both at today's spot (Derive's own PM2 engine).
  * Book repriced at the target spot: perp PnL linear, ETH/wstETH collateral scaled with spot,
    ETH options repriced with Black-76 at their current IV (sticky strike), BTC/USDC unchanged.
  * Maintenance requirement assumed to scale with spot for the ETH share of the book; the
    requirement increase from the simulated buy is scaled the same way.
  * Sanity check printed: the model's downside liquidation price for the current book vs the
    liquidation_price Derive reports on the positions (typically within ~50 USD).

Usage:
  python3 derive_liq_headroom.py --key-env DERIVE_67BF_API --target 1100
  python3 derive_liq_headroom.py --key-env DERIVE_4842_API --target 1100 --subaccount 61222
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from math import erf, log, sqrt

from derive_order import AUTH_HEADERS, RelayClient, load_key  # noqa: F401  (relay + auth)

GRID = [0, 5, 10, 20, 30, 50, 75, 100, 150, 200, 300]


def N(x: float) -> float:
    return 0.5 * (1 + erf(x / sqrt(2)))


def black(F: float, K: float, T: float, iv: float, cp: str) -> float:
    if T <= 0:
        return max(0.0, (F - K) if cp == "C" else (K - F))
    d1 = (log(F / K) + 0.5 * iv * iv * T) / (iv * sqrt(T))
    d2 = d1 - iv * sqrt(T)
    return F * N(d1) - K * N(d2) if cp == "C" else K * N(-d2) - F * N(-d1)


class Book:
    def __init__(self, client: RelayClient, wallet: str, sub: dict, tickers: dict, grid: dict):
        self.r, self.tk, self.grid = sub, tickers, grid
        self.S0 = float(tickers["ETH-PERP"]["I"])
        self.now = time.time()
        self.eq0 = float(sub["subaccount_value"])
        self.req0 = self.eq0 - float(sub["maintenance_margin"])
        tot = sum(abs(float(p["maintenance_margin"])) for p in sub["positions"]) or 1.0
        self.w_eth = sum(abs(float(p["maintenance_margin"])) for p in sub["positions"] if p["instrument_name"].startswith("ETH")) / tot

    def value(self, S: float) -> float:
        v = 0.0
        for c in self.r["collaterals"]:
            mv = float(c["mark_value"])
            v += mv * S / self.S0 if c["asset_name"] in ("ETH", "WSTETH") else mv
        for p in self.r["positions"]:
            n, amt, mv = p["instrument_name"], float(p["amount"]), float(p["mark_value"])
            if not n.startswith("ETH"):
                v += mv
            elif n == "ETH-PERP":
                v += mv + amt * (S - self.S0)
            else:
                _, d, K, cp = n.split("-")
                T = (datetime.strptime(d, "%Y%m%d").replace(hour=8, tzinfo=timezone.utc).timestamp() - self.now) / (365 * 86400)
                op = self.tk[n]["option_pricing"]
                v += amt * float(op["df"]) * black(float(op["f"]) * S / self.S0, float(K), T, float(op["i"]), cp)
        return v

    def dreq(self, X: float) -> float:
        xs = sorted(self.grid)
        f = lambda x: float(self.grid[x]["pre_maintenance_margin"]) - float(self.grid[x]["post_maintenance_margin"])
        for a, b in zip(xs, xs[1:]):
            if a <= X <= b:
                return f(a) + (f(b) - f(a)) * (X - a) / (b - a)
        return f(xs[-1])

    def net_mm(self, S: float, X: float) -> float:
        mtm = self.eq0 + self.value(S) - self.value(self.S0) + X * (S - self.S0)
        req = self.req0 * (self.w_eth * S / self.S0 + 1 - self.w_eth) + self.dreq(X) * S / self.S0
        return mtm - req

    def liq_price(self, X: float, lo: float = 300.0) -> float | None:
        hi = self.S0
        if self.net_mm(lo, X) > 0:
            return None
        for _ in range(60):
            mid = (lo + hi) / 2
            lo, hi = (lo, mid) if self.net_mm(mid, X) > 0 else (mid, hi)
        return (lo + hi) / 2

    def max_buy(self, S_target: float, hi: float = 1000.0) -> float:
        lo = 0.0
        if self.net_mm(S_target, 0) < 0:
            return 0.0
        for _ in range(60):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if self.net_mm(S_target, mid) > 0 else (lo, mid)
        return lo

    def im_limit(self) -> float:
        """Largest simulated buy Derive still reports as a valid trade (post initial margin >= 0)."""
        xs = sorted(self.grid)
        valid = [x for x in xs if self.grid[x]["is_valid_trade"]]
        if not valid or valid[-1] == xs[-1]:
            return valid[-1] if valid else 0.0
        a = valid[-1]; b = xs[xs.index(a) + 1]
        ia, ib = float(self.grid[a]["post_initial_margin"]), float(self.grid[b]["post_initial_margin"])
        return a + (b - a) * ia / (ia - ib) if ia != ib else a


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--key-env", default="DERIVE_67BF_API")
    ap.add_argument("--subaccount", type=int, action="append")
    ap.add_argument("--target", type=float, default=1100.0, help="ETH price the account must survive down to")
    ap.add_argument("--region", default="eu-north-1")
    args = ap.parse_args(argv)

    pk = load_key(args.key_env)
    client = RelayClient(pk, args.region)
    wallets = client.call("public/get_wallets_from_session_key", {"public_session_key": client.acct.address})["wallets"]
    if len(wallets) != 1:
        raise SystemExit(f"session key maps to wallets {wallets}")
    wallet = wallets[0]
    ids = args.subaccount or client.call("private/get_subaccounts", {"wallet": wallet}, wallet)["subaccount_ids"]
    tickers: dict = {}
    total_liq, total_im = 0.0, 0.0
    for sid in ids:
        sub = client.call("private/get_subaccount", {"subaccount_id": sid}, wallet)
        if not sub["positions"] and not sub["collaterals"]:
            continue
        for n in ["ETH-PERP"] + [p["instrument_name"] for p in sub["positions"]]:
            if n not in tickers:
                tickers[n] = client.call("public/get_ticker", {"instrument_name": n})
        grid = {}
        for x in GRID:
            body = {"subaccount_id": sid}
            if x:
                body["simulated_position_changes"] = [{"instrument_name": "ETH-PERP", "amount": str(x)}]
            grid[x] = client.call("private/get_margin", body, wallet)
        b = Book(client, wallet, sub, tickers, grid)
        api_liq = sorted({float(p["liquidation_price"]) for p in sub["positions"]
                          if p.get("liquidation_price") and p["instrument_name"].startswith("ETH") and float(p["liquidation_price"]) < b.S0})
        mb, im = b.max_buy(args.target), b.im_limit()
        total_liq += mb; total_im += im
        eth_perp = next((float(p["amount"]) for p in sub["positions"] if p["instrument_name"] == "ETH-PERP"), 0.0)
        print(f"\nsub {sid} {sub.get('label')!r}  equity {b.eq0:,.0f}  net MM {float(sub['maintenance_margin']):,.0f}  net IM {float(sub['initial_margin']):,.0f}  ETH-PERP {eth_perp:+.2f}")
        print(f"  downside liq price now: Derive {api_liq or 'none'} | model {b.liq_price(0)}")
        print(f"  max ETH-PERP buy keeping liq price <= {args.target:.0f}: {mb:.1f}")
        print(f"  max buy Derive accepts now (initial margin):   {im:.1f}")
        print(f"  => tradable now with liq <= {args.target:.0f}: {min(mb, im):.1f} ETH"
              + (f"  (model liq after that buy: {b.liq_price(min(mb, im)):.0f})" if b.liq_price(min(mb, im)) else ""))
    print(f"\nTOTAL max buy for liq <= {args.target:.0f}: {total_liq:.1f} ETH;  of which allowed by initial margin now: {total_im:.1f} ETH  (ETH index {b.S0:.0f})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
