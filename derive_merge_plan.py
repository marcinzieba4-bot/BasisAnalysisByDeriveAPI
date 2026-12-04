#!/usr/bin/env python3
"""Plan (read-only) the merge of a Derive v3 wallet's subaccounts into one.

Nothing here signs or moves anything: it uses only public v3 endpoints
(public/get_subaccounts, public/margin_watch, public/get_margin), so no key
is needed. It answers "what is the safe order and pricing for the merge?".

Why pricing matters
-------------------
private/transfer_positions is atomic per call and clears at the prices you
put on the legs; collateral moves separately (private/transfer_spot). If the
legs are priced at mark, the source keeps its whole equity as cash and the
destination holds the extra positions with none of the extra equity until a
second call lands. For a leveraged book that gap can put the destination
below maintenance margin. Pricing the perp leg off mark by exactly the
source's equity moves positions *and* equity in the same atomic call, so the
source ends at ~0 USDC and no intermediate state is ever worse than today.

Usage
-----
  python3 derive_merge_plan.py --wallet 0x... --dest 63779 --order 74200,63914
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

import requests

BASE_URL = "https://api.derive.xyz/v3"
# Documented RFQ price band for BTC/ETH (docs: trading/price-banding). Position
# transfers book as RFQ trades; whether the band applies to them is unverified,
# so the plan is shown both ways.
RFQ_SPOT_SHOCK = 0.015
_S = requests.Session()


def call(path: str, body: dict[str, Any]) -> Any:
    r = _S.post(f"{BASE_URL}/{path}", json=body, timeout=30)
    d = r.json()
    if "result" not in d:
        raise SystemExit(f"{path}: {json.dumps(d)[:400]}")
    return d["result"]


def f(x: Any) -> float:
    return float(x or 0)


class Book:
    """A simulated subaccount: option amounts, perps (amount + unsettled PnL), collateral."""

    def __init__(self, watch: dict[str, Any] | None = None):
        self.opts: dict[str, float] = {}
        self.perps: dict[str, list[float]] = {}  # name -> [amount, unsettled_pnl, mark]
        self.coll: dict[str, float] = {}
        self.marks: dict[str, float] = {}
        self.band_room = 0.0  # USD the total cost may sit off mark inside the RFQ band
        for p in (watch or {}).get("positions", []):
            n = p["instrument_name"]
            self.marks[n] = f(p["mark_price"])
            self.band_room += RFQ_SPOT_SHOCK * abs(f(p["amount"]) * f(p["delta"])) * f(p["index_price"])
            if p["instrument_type"] == "perp":
                self.perps[n] = [f(p["amount"]), f(p["mark_value"]), f(p["mark_price"])]
            else:
                self.opts[n] = f(p["amount"])
        for c in (watch or {}).get("collaterals", []):
            self.coll[c["asset_name"]] = f(c["amount"])

    def option_value(self) -> float:
        return sum(a * self.marks[n] for n, a in self.opts.items())

    def perp_pnl(self) -> float:
        return sum(v[1] for v in self.perps.values())

    def margin(self, market: str) -> tuple[float, float]:
        """(initial, maintenance) net margin: positive = healthy."""
        pos = [{"instrument_name": n, "amount": f"{a:.8f}"} for n, a in self.opts.items() if abs(a) > 1e-9]
        for n, (a, pnl, mark) in self.perps.items():
            if abs(a) > 1e-9:
                # entry price chosen so the simulator sees the same unsettled PnL
                pos.append({"instrument_name": n, "amount": f"{a:.8f}", "entry_price": f"{mark - pnl / a:.6f}"})
        col = [{"asset_name": n, "amount": f"{a:.8f}"} for n, a in self.coll.items()]
        if not pos and not col:
            return 0.0, 0.0
        r = call("public/get_margin", {"margin_type": "PM2", "market": market,
                                        "simulated_positions": pos, "simulated_collaterals": col})
        return f(r["post_initial_margin"]), f(r["post_maintenance_margin"])


def move(src: Book, dst: Book, equity_shift: float) -> tuple[Book, Book]:
    """All of src's positions into dst; equity_shift is the value handed over with them."""
    s, d = Book(), Book()
    d.opts, d.perps, d.coll, d.marks = dict(dst.opts), {k: list(v) for k, v in dst.perps.items()}, dict(dst.coll), {**dst.marks, **src.marks}
    s.coll, s.marks = dict(src.coll), dict(src.marks)
    for n, a in src.opts.items():
        d.opts[n] = d.opts.get(n, 0.0) + a
    for n, (a, _pnl, mark) in src.perps.items():
        cur = d.perps.get(n, [0.0, 0.0, mark])
        d.perps[n] = [cur[0] + a, cur[1], mark]  # arrives at mark: no PnL comes with it
    # dst pays for the options (less the shift). src's unsettled perp PnL is
    # realised against the clearing house when it closes, not paid by dst.
    paid = src.option_value() - equity_shift
    s.coll["USDC"] = s.coll.get("USDC", 0.0) + paid + src.perp_pnl()
    d.coll["USDC"] = d.coll.get("USDC", 0.0) - paid
    return s, d


def main() -> int:
    ap = argparse.ArgumentParser(description="Read-only merge planner for Derive v3 subaccounts.")
    ap.add_argument("--wallet", required=True, help="Derive wallet that owns the subaccounts.")
    ap.add_argument("--dest", type=int, required=True, help="Subaccount everything ends up in.")
    ap.add_argument("--order", required=True, help="Comma-separated source subaccounts, in merge order.")
    ap.add_argument("--market", default="ETH", help="PM2 market parameter for the simulator.")
    args = ap.parse_args()

    owned = call("public/get_subaccounts", {"wallet": args.wallet})["subaccount_ids"]
    sources = [int(x) for x in args.order.split(",")]
    for sid in [args.dest, *sources]:
        if sid not in owned:
            raise SystemExit(f"subaccount {sid} is not owned by {args.wallet} (owned: {owned})")

    watch = {sid: call("public/margin_watch", {"subaccount_id": sid}) for sid in [args.dest, *sources]}
    kinds = {(w["margin_type"], w["risk_universe_id"]) for w in watch.values()}
    if len(kinds) != 1 or next(iter(kinds))[0] != "PM2":
        raise SystemExit(f"subaccounts differ in manager/universe or are not PM2: {kinds}")

    print(f"{'subaccount':<12}{'equity':>12}{'IM excess':>12}{'MM excess':>12}   simulator drift (MM)")
    books = {}
    for sid, w in watch.items():
        books[sid] = Book(w)
        _, mm = books[sid].margin(args.market)
        print(f"{sid:<12}{f(w['subaccount_value']):>12,.0f}{f(w['initial_margin']):>12,.0f}"
              f"{f(w['maintenance_margin']):>12,.0f}   {mm - f(w['maintenance_margin']):+,.0f}")

    dst = books[args.dest]
    ok = True
    for sid in sources:
        src = books[sid]
        equity = f(watch[sid]["subaccount_value"])
        print(f"\n--- move {sid} -> {args.dest}  (equity {equity:,.0f}) ---")
        room = min(equity, src.band_room)
        print(f"  price-band room if transfers are banded: {src.band_room:,.0f} of {equity:,.0f} needed"
              f" ({'fits' if src.band_room >= equity else 'does NOT fit: remainder needs a transfer_spot after'})")
        for label, shift in (("at mark, cash later (UNSAFE gap)", 0.0),
                             ("max shift inside RFQ band", room),
                             ("equity bundled in same call", equity)):
            s2, d2 = move(src, dst, shift)
            im, mm = d2.margin(args.market)
            flag = "LIQUIDATABLE" if mm < 0 else ("below IM" if im < 0 else "ok")
            print(f"  {label:<34} dest IM {im:>10,.0f}  MM {mm:>10,.0f}  [{flag}]   source USDC left {s2.coll.get('USDC', 0):,.0f}")
        s2, d2 = move(src, dst, equity)
        if d2.margin(args.market)[1] < 0:
            ok = False
        perps = [(n, v) for n, v in src.perps.items() if abs(v[0]) > 1e-9]
        if perps:
            n, (a, _pnl, mark) = max(perps, key=lambda kv: abs(kv[1][0]) * kv[1][2])
            price = mark - equity / a
            print(f"  legs: every option at mark; {n} {a:+.6f} at {price:,.2f} "
                  f"(mark {mark:,.2f}, {100 * (price / mark - 1):+.2f}%) carries the equity")
        else:
            print("  no perp leg: spread the equity shift across option leg prices instead")
        dst = d2

    im, mm = dst.margin(args.market)
    print(f"\nfinal merged {args.dest}: IM excess {im:,.0f}   MM excess {mm:,.0f}")
    print("PLAN OK: no step leaves the destination below maintenance margin" if ok
          else "PLAN NOT SAFE: a step leaves the destination below maintenance margin")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
