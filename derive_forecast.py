#!/usr/bin/env python3
"""Scenario forecast of Derive account equity at a future date (v3 API, read-only).

Model (deliberately simple, every assumption is a flag):
  * Spot moves in a straight line from today's index to the target price on --date.
  * Options are held to expiry and cash-settle at the path price on their expiry day.
  * Perps earn/pay funding at a constant APR (short receives when positive).
  * Hedge handling, --hedge:
      roll   (default) net delta per asset is kept at today's level: when options
             expire, the perp is adjusted by the delta that disappeared.
      static perps are never touched after the options expire.
  * USDC balance accrues the borrow APY when negative, supply APY when positive.
    Perp PnL and funding reach the USDC balance only when the perp is adjusted.
  * Liquid-staking collateral (WSTETH, WEETH) tracks ETH and grows by a staking APR.
  * --reinvest-funding: funding received buys wstETH at the path price as it accrues.
  * No liquidation check along the path, no fees, no slippage.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime, timezone

import requests
from eth_account import Account
from eth_account.messages import encode_defunct

BASE = "https://api.derive.xyz/v3"
DAY = 86400.0


def api(key: str):
    acct = Account.from_key(key)

    def call(path, body, wallet=None):
        h = {"content-type": "application/json"}
        if path.startswith("private"):
            ts = str(int(time.time() * 1000))
            sig = acct.sign_message(encode_defunct(text=ts)).signature.hex()
            h.update({"X-DeriveWallet": wallet, "X-DeriveTimestamp": ts,
                      "X-DeriveSignature": sig if sig.startswith("0x") else "0x" + sig})
        return requests.post(f"{BASE}/{path}", json=body, headers=h, timeout=30).json()

    return acct, call


def forecast(sub: dict, targets: dict, t_end: float, a) -> dict:
    now = time.time()
    span = t_end - now
    idx0 = {}
    for p in sub["positions"]:
        idx0[p["instrument_name"].split("-")[0]] = float(p["index_price"])
    for c in sub["collaterals"]:
        if c["asset_name"] in ("WSTETH", "WEETH", "ETH") and "ETH" not in idx0:
            idx0["ETH"] = a.eth_index
    missing = [c for c in idx0 if c not in targets]
    if missing:
        raise SystemExit(f"no target price for {missing}")

    def spot(cur, t):
        return idx0[cur] + (targets[cur] - idx0[cur]) * min(max((t - now) / span, 0.0), 1.0)

    cash = 0.0
    lst = []  # (amount, ratio0, apr)
    other_collateral = 0.0
    for c in sub["collaterals"]:
        n, amt = c["asset_name"], float(c["amount"])
        if n == "USDC":
            cash += amt + float(c.get("pending_interest") or 0)
        elif n in ("WSTETH", "WEETH", "ETH"):
            ratio = float(c["mark_value"]) / (amt * idx0["ETH"]) if amt else 1.0
            lst.append((amt, ratio, {"WSTETH": a.wsteth_apr, "WEETH": a.weeth_apr, "ETH": 0.0}[n]))
        else:
            other_collateral += float(c["mark_value"])

    perp = {}  # currency -> quantity
    unsettled = 0.0
    options = []
    for p in sub["positions"]:
        parts = p["instrument_name"].split("-")
        if p["instrument_type"] == "perp":
            perp[parts[0]] = perp.get(parts[0], 0.0) + float(p["amount"])
            unsettled += float(p["mark_value"])
        else:
            exp = datetime.strptime(parts[1], "%Y%m%d").replace(hour=8, tzinfo=timezone.utc).timestamp()
            options.append(dict(cur=parts[0], exp=exp, strike=float(parts[2]), call=parts[3] == "C",
                                amount=float(p["amount"]), mark=float(p["mark_price"]), done=False))

    start = dict(equity=float(sub["subaccount_value"]),
                 collateral=sum(am * r * idx0["ETH"] for am, r, _ in lst),
                 option_value=sum(o["amount"] * o["mark"] for o in options))
    comp = dict(perp_price=0.0, funding=0.0, interest=0.0, options=0.0)
    reinvested = []
    fund_apr = {"ETH": a.eth_funding, "BTC": a.btc_funding}
    t = now
    while t < t_end - 1:
        t2 = min(t + DAY, t_end)
        dt = (t2 - t) / (365 * DAY)
        for cur, q in perp.items():
            s1, s2 = spot(cur, t), spot(cur, t2)
            comp["perp_price"] += q * (s2 - s1)
            f = -q * (s1 + s2) / 2 * fund_apr.get(cur, a.other_funding) * dt
            comp["funding"] += f
            if a.reinvest_funding and f > 0:
                # funding received buys wstETH (in ETH-equivalent units) at the path price
                reinvested.append((f / spot("ETH", t2), t2, f))
                unsettled += q * (s2 - s1)
            else:
                unsettled += q * (s2 - s1) + f
        i = cash * (a.borrow_apy if cash < 0 else a.supply_apy) * dt
        cash += i
        comp["interest"] += i
        adjusted = False
        for o in options:
            if not o["done"] and o["exp"] <= t2:
                s = spot(o["cur"], o["exp"])
                payoff = max(s - o["strike"], 0.0) if o["call"] else max(o["strike"] - s, 0.0)
                cash += o["amount"] * payoff
                comp["options"] += o["amount"] * (payoff - o["mark"])
                o["done"] = True
                if a.hedge == "roll" and payoff > 0:
                    perp[o["cur"]] = perp.get(o["cur"], 0.0) + o["amount"] * (1 if o["call"] else -1)
                    adjusted = True
        if adjusted:
            cash += unsettled
            unsettled = 0.0
        t = t2

    live = [o for o in options if not o["done"]]
    live_value = 0.0
    for o in live:  # intrinsic only, flagged in the output
        s = targets[o["cur"]]
        v = max(s - o["strike"], 0.0) if o["call"] else max(o["strike"] - s, 0.0)
        live_value += o["amount"] * v
        comp["options"] += o["amount"] * (v - o["mark"])
    years = span / (365 * DAY)
    coll_end = sum(am * r * (1 + apr * years) * targets["ETH"] for am, r, apr in lst)
    coll_price = sum(am * r * (targets["ETH"] - idx0["ETH"]) for am, r, _ in lst)
    comp["collateral_price"] = coll_price
    comp["staking"] = coll_end - start["collateral"] - coll_price
    reinv_value = sum(u * (1 + a.wsteth_apr * (t_end - tb) / (365 * DAY)) * targets["ETH"] for u, tb, _ in reinvested)
    comp["reinvest_gain"] = reinv_value - sum(c for _, _, c in reinvested)
    end_equity = cash + unsettled + coll_end + other_collateral + live_value + reinv_value
    return dict(start=start["equity"], end=end_equity, comp=comp, usdc_end=cash + unsettled,
                reinvested_usd=sum(c for _, _, c in reinvested),
                eth_bought=sum(u for u, _, _ in reinvested),
                perp_end=perp, unexpired=len(live), idx0=idx0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--key-env", nargs="+", required=True)
    ap.add_argument("--eth", type=float, required=True)
    ap.add_argument("--btc", type=float, required=True)
    ap.add_argument("--date", default="2027-12-31")
    ap.add_argument("--hedge", choices=["roll", "static"], default="roll")
    ap.add_argument("--eth-funding", type=float, default=0.09, help="ETH perp funding APR")
    ap.add_argument("--btc-funding", type=float, default=0.10, help="BTC perp funding APR")
    ap.add_argument("--other-funding", type=float, default=0.10)
    ap.add_argument("--borrow-apy", type=float, default=0.043)
    ap.add_argument("--supply-apy", type=float, default=0.025)
    ap.add_argument("--wsteth-apr", type=float, default=0.026)
    ap.add_argument("--weeth-apr", type=float, default=0.028)
    ap.add_argument("--reinvest-funding", action="store_true",
                    help="funding received is used to buy wstETH (unhedged) instead of reducing the USDC debt")
    ap.add_argument("--json-out")
    a = ap.parse_args()
    t_end = datetime.strptime(a.date, "%Y-%m-%d").replace(hour=8, tzinfo=timezone.utc).timestamp()
    a.eth_index = float(requests.post(f"{BASE}/public/get_ticker", json={"instrument_name": "ETH-PERP"}).json()["result"].get("I", 0) or 0)
    targets = {"ETH": a.eth, "BTC": a.btc}
    rows = []
    for name in a.key_env:
        acct, call = api(os.environ[name])
        r = call("public/get_wallets_from_session_key", {"public_session_key": acct.address})
        wallets = (r.get("result") or {}).get("wallets") or []
        if not wallets:
            print(f"{name}: key is not registered on Derive ({(r.get('error') or {}).get('message')})")
            continue
        for w in wallets:
            for sub in call("private/get_all_portfolios", {"wallet": w}, w)["result"]:
                if abs(float(sub["subaccount_value"])) < 1 and not sub["positions"]:
                    continue
                if not sub["positions"]:
                    rows.append(dict(key=name, sub=sub["subaccount_id"], label=sub.get("label"), idle=True,
                                     start=float(sub["subaccount_value"])))
                    continue
                f = forecast(sub, targets, t_end, a)
                rows.append(dict(key=name, sub=sub["subaccount_id"], label=sub.get("label"), **f))
    for r in rows:
        if r.get("idle"):
            print(f"\n{r['key']} sub {r['sub']} [{r['label']}]: idle balance ${r['start']:,.0f}, no positions")
            continue
        c = r["comp"]
        print(f"\n{r['key']} sub {r['sub']} [{r['label']}]  index now {({k: round(v) for k, v in r['idx0'].items()})}")
        print(f"  equity now ${r['start']:,.0f} -> {a.date} ${r['end']:,.0f}  ({(r['end'] / r['start'] - 1) * 100:+.0f}%)")
        for k in ("collateral_price", "staking", "options", "perp_price", "funding", "interest", "reinvest_gain"):
            print(f"    {k:<17}{c[k]:>12,.0f}")
        if r["eth_bought"]:
            print(f"    reinvested ${r['reinvested_usd']:,.0f} of funding into wstETH worth {r['eth_bought']:.2f} ETH")
        print(f"    USDC balance at end {r['usdc_end']:,.0f}; perps at end {({k: round(v, 3) for k, v in r['perp_end'].items()})}"
              + (f"; {r['unexpired']} options still open (valued at intrinsic)" if r["unexpired"] else ""))
    if a.json_out:
        json.dump(rows, open(a.json_out, "w"), indent=1)


if __name__ == "__main__":
    main()
