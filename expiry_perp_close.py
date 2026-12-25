#!/usr/bin/env python3
"""Let Derive options expire and buy/sell back the hedging perp evenly over the settlement TWAP window.

Crypto options on Derive settle at 08:00 UTC to the 30-minute TWAP of the spot index (07:30-08:00), so an
in-the-money option's delta decays linearly to zero over that window. Closing the perp that hedges it in equal
time slices keeps the hedge neutral and makes the average perp price track the settlement price.

For each account and currency:
  close target = sum of amounts of the expiring ITM options (calls +1, puts -1 delta per unit); OTM options count 0.
Only the perp matching that target is traded, always reduce-only, never more than the open perp position.
The options themselves are never traded.

Safe to restart: fills are counted from the exchange's trade history by order label, so a second run (or a rerun
after a crash) continues where the first stopped. Do not run two copies at once (a lock file guards one machine).
Orders are signed locally and sent through the stateless derive-http-relay Lambda (see derive_order.py on branch
claude/festive-keller-o9i0at); reads go directly to api.derive.xyz.

Usage (dry run unless --live):
  python3 expiry_perp_close.py --expiry 20261225 --account DERIVE_4842_API:61222 [--account KEY_ENV:SUB ...] [--live]
  ... --start 2026-12-25T00:40:00Z --minutes 2 --slice-sec 10     # dry-run rehearsal of the schedule
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import random
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, ROUND_UP, Decimal as D
from typing import Any

import boto3
import requests
from derive_action_signing import SignedAction, TradeModuleData
from eth_account import Account
from eth_account.messages import encode_defunct

BASE = "https://api.derive.xyz/v3"
DOMAIN_SEPARATOR = "0xda616dfabb88681b08e1592820a41d55ddc62d68de110e327ae99d734506fe19"
ACTION_TYPEHASH = "0x4d7a9f27c403ff9c0f19bce61d76d82f9aa29f8d6d4b0c5474607d9770d1af17"
TRADE_MODULE = "0xB8D20c2B7a1Ad2EE33Bc50eF10876eD3035b5e7b"
RELAY, RELAY_REGION = "derive-http-relay", "eu-north-1"
_print = threading.Lock()


class ApiError(RuntimeError):
    """The exchange answered with an error: the request was not executed."""


class Client:
    def __init__(self, key_env: str):
        k = os.environ.get(key_env, "").strip()
        if not k:
            raise SystemExit(f"env var {key_env} is not set")
        self.pk = k if k.startswith("0x") else "0x" + k
        self.acct = Account.from_key(self.pk)
        self.wallet: str | None = None
        self.http = requests.Session()
        aws = ({"aws_access_key_id": os.environ["AWS_Key"], "aws_secret_access_key": os.environ["AWS_Pass"]}
               if os.environ.get("AWS_Key") and os.environ.get("AWS_Pass") else {})
        self.lam = boto3.session.Session(**aws).client(
            "lambda", region_name=RELAY_REGION,
            config=boto3.session.Config(read_timeout=30, retries={"total_max_attempts": 1}))  # never resend an order

    def _headers(self) -> dict[str, str]:
        ts = str(int(time.time() * 1000))
        sig = self.acct.sign_message(encode_defunct(text=ts)).signature.hex()
        return {"X-DeriveWallet": self.wallet or "", "X-DeriveTimestamp": ts,
                "X-DeriveSignature": sig if sig.startswith("0x") else "0x" + sig}

    def call(self, method: str, params: dict[str, Any], relay: bool = False) -> Any:
        headers = self._headers() if method.startswith("private/") else {}
        if relay:
            headers["User-Agent"] = requests.utils.default_user_agent()
            r = json.loads(self.lam.invoke(FunctionName=RELAY, Payload=json.dumps(
                {"path": method, "body": json.dumps(params), "headers": headers}).encode())["Payload"].read())
            if "status" not in r:
                raise RuntimeError(f"relay: {json.dumps(r)[:200]}")
            status, text = r["status"], r["body"]
        else:
            resp = self.http.post(f"{BASE}/{method}", json=params, headers=headers, timeout=15)
            status, text = resp.status_code, resp.text
        try:
            d = json.loads(text)
        except ValueError:
            raise RuntimeError(f"{method}: HTTP {status} {text[:200]}")
        if d.get("error"):
            raise ApiError(f"{method}: {json.dumps(d['error'])[:300]}")
        return d.get("result", d)

    def login(self) -> None:
        w = self.call("public/get_wallets_from_session_key", {"public_session_key": self.acct.address})["wallets"]
        if len(w) != 1:
            raise ApiError(f"session key maps to {len(w)} wallets")
        self.wallet = w[0]


def expiring_target(positions: list[dict[str, Any]], expiry: str) -> dict[str, D]:
    """Delta that disappears at settlement, per currency (ITM options only)."""
    out: dict[str, D] = {}
    for p in positions:
        parts = p["instrument_name"].split("-")
        if len(parts) != 4 or parts[1] != expiry:
            continue
        idx, strike = D(p["index_price"]), D(parts[2])
        if abs(idx / strike - 1) < D("0.03"):
            raise SystemExit(f"{p['instrument_name']}: index {idx} within 3% of the strike; its delta is not 0/1, handle it manually")
        itm = idx > strike if parts[3] == "C" else idx < strike
        out.setdefault(parts[0], D(0))
        if itm:
            out[parts[0]] += D(p["amount"]) * (1 if parts[3] == "C" else -1)
    return out


class Leg(threading.Thread):
    """One account + subaccount; trades every currency with an expiring delta."""

    def __init__(self, spec: str, a: argparse.Namespace, t0: float, t1: float):
        super().__init__(name=spec, daemon=True)
        env, sub = spec.split(":")
        self.env, self.sub, self.a, self.t0, self.t1 = env, int(sub), a, t0, t1
        self.c = Client(env)
        self.label = f"exp{a.expiry}"
        self.st: dict[str, dict[str, Any]] = {}

    def log(self, *m: Any) -> None:
        line = f"{datetime.now(timezone.utc):%H:%M:%S} [{self.env.removeprefix('DERIVE_').removesuffix('_API')}/{self.sub}] " + " ".join(map(str, m))
        with _print:
            print(line, flush=True)

    def history(self, perp: str) -> tuple[D, D]:
        """(filled amount, notional) of our labelled perp trades around this expiry window."""
        qty = cost = D(0)
        page = 1
        while True:
            r = self.c.call("private/get_trade_history", {
                "subaccount_id": self.sub, "instrument_name": perp, "from_timestamp": int((self.t0 - 600) * 1000),
                "to_timestamp": int((time.time() + 60) * 1000), "page": page, "page_size": 500})
            for t in r["trades"]:
                if t.get("label") == self.label:
                    qty += D(t["trade_amount"])
                    cost += D(t["trade_amount"]) * D(t["trade_price"])
            if page >= int((r.get("pagination") or {}).get("num_pages") or 1):
                return qty, cost
            page += 1

    def plan(self) -> None:
        self.c.login()
        sa = self.c.call("private/get_subaccount", {"subaccount_id": self.sub})
        pos = {p["instrument_name"]: p for p in sa["positions"]}
        self.log(f"value {D(sa['subaccount_value']):,.2f}  IM excess {D(sa['initial_margin']):,.0f}  MM excess {D(sa['maintenance_margin']):,.0f}")
        for ccy, tgt in expiring_target(sa["positions"], self.a.expiry).items():
            perp = f"{ccy}-PERP"
            inst = self.c.call("public/get_instrument", {"instrument_name": perp})
            step = D(inst["amount_step"])
            done, cost = self.history(perp)
            have = D(pos[perp]["amount"]) if perp in pos else D(0)
            side = "buy" if tgt > 0 else "sell"
            open_hedge = max(D(0), -have if side == "buy" else have)   # perp still open against the options
            total = min(abs(tgt), open_hedge + done).quantize(step, ROUND_DOWN)
            if total < abs(tgt).quantize(step, ROUND_DOWN):
                self.log(f"NOTE {ccy}: expiring delta {tgt} but only {open_hedge + done} {perp} hedges it; closing {total}")
            self.st[ccy] = dict(perp=perp, inst=inst, step=step, min=D(inst["minimum_amount"]), side=side,
                                total=total, done=done, cost=cost, start=have, stale=False, shrink=D(1))
            self.log(f"{ccy}: expiring ITM delta {tgt}, {perp} {have} -> {side} {total} ({done} already done)")

    def order(self, s: dict[str, Any], qty: D) -> bool:
        """Send one IOC order. False if it did not trade; True means fills are known and more can follow in this slice."""
        tk = self.c.call("public/get_ticker", {"instrument_name": s["perp"]})
        buy, tick, mark = s["side"] == "buy", D(s["inst"]["tick_size"]), D(tk["M"])
        ref = D(tk["a"] if buy else tk["b"])
        if ref <= 0 or abs(ref / mark - 1) > D(self.a.max_vs_mark):
            self.log(f"{s['perp']}: quote {ref} too far from mark {mark}; waiting for the next slice")
            return False
        slip = D(self.a.slippage)
        limit = (ref * (1 + slip)).quantize(tick, ROUND_UP) if buy else (ref * (1 - slip)).quantize(tick, ROUND_DOWN)
        max_fee = (limit * D(s["inst"]["taker_fee_rate"]) * 3 + D(s["inst"]["base_fee"]) / qty).quantize(D("0.01"), ROUND_UP)
        now = int(time.time() * 1000)
        act = SignedAction(
            subaccount_id=self.sub, owner=self.c.wallet, signer=self.c.acct.address, signature_expiry_sec=now // 1000 + 400,
            nonce=now * 10**6 + random.randrange(10**6), module_address=TRADE_MODULE,
            DOMAIN_SEPARATOR=DOMAIN_SEPARATOR, ACTION_TYPEHASH=ACTION_TYPEHASH,
            module_data=TradeModuleData(
                asset_address=s["inst"]["base_asset_address"], sub_id=int(s["inst"]["base_asset_sub_id"]), limit_price=limit,
                amount=qty, max_fee=max_fee, recipient_id=self.sub, is_bid=buy))
        act.sign(self.c.pk)
        o = {"instrument_name": s["perp"], "direction": s["side"], "order_type": "limit", "time_in_force": "ioc",
             "mmp": False, "reduce_only": True, "label": self.label, **act.to_json()}
        o["nonce"] = str(o["nonce"])
        o["signature"] = o["signature"] if o["signature"].startswith("0x") else "0x" + o["signature"]
        if not self.a.live:
            dbg = self.c.call("private/order_debug", o, relay=True)
            want = "0x" + act._get_action_hash().hex().removeprefix("0x").lower()
            ok = dbg.get("action_hash", "").lower() == want
            q = self.c.call("private/order_quote", o, relay=True)
            self.log(f"DRY {s['side']} {qty} {s['perp']} IOC @ {limit} (mark {mark}, max_fee {max_fee}/unit) signature ok={ok} "
                     f"valid={q.get('is_valid')} {q.get('invalid_reason') or ''} fee~{q.get('estimated_fee')} "
                     f"IM {float(q.get('pre_initial_margin') or 0):,.0f}->{float(q.get('post_initial_margin') or 0):,.0f}")
            s["done"] += qty
            s["cost"] += qty * ref
            return True
        s["stale"] = True                           # fills unknown until this order has a definite outcome
        try:
            r = self.c.call("private/order", o, relay=True)["order"]
        except ApiError as e:                       # definite answer: rejected, nothing traded
            s["stale"] = False
            s["shrink"] = max(s["shrink"] / 2, D("0.05"))
            self.log(f"REJECTED {s['side']} {qty} {s['perp']}: {e}; trying smaller")
            return False
        except Exception as e:                      # unknown outcome: ask the exchange before doing anything else
            self.log(f"UNCLEAR {s['side']} {qty} {s['perp']}: {type(e).__name__} {str(e)[:150]}; recounting fills")
            time.sleep(5)
            self.recount(s)
            return True
        f = D(r["filled_amount"])
        s["stale"] = False
        s["shrink"] = min(D(1), s["shrink"] * D("1.1"))
        s["done"] += f
        s["cost"] += f * D(r["average_price"] or 0)
        self.log(f"{s['side']} {f}/{qty} {s['perp']} @ {r['average_price']} (mark {mark}) status {r['order_status']}; "
                 f"done {s['done']}/{s['total']}")
        return f > 0

    def recount(self, s: dict[str, Any]) -> None:
        s["done"], s["cost"] = self.history(s["perp"])
        s["stale"] = False

    def step_once(self, now: float) -> None:
        frac = D(str(min(1.0, max(0.0, (now - self.t0 + self.a.slice_sec / 2) / (self.t1 - self.t0)))))
        even = D(self.a.slice_sec) / D(str(self.t1 - self.t0))
        for s in self.st.values():
            if s["stale"]:
                self.recount(s)                     # raises (and skips the slice) if the exchange cannot be read
            for _ in range(self.a.max_orders):      # small clips: the pre-trade margin check overstates big ones
                left = s["total"] - s["done"]
                clip = max(s["min"], s["total"] * even * D(self.a.max_clip) * s["shrink"])
                qty = min(left, s["total"] * frac - s["done"], clip).quantize(s["step"], ROUND_DOWN)
                if qty < s["min"]:
                    if frac < 1 or left < s["min"]:
                        break
                    qty = s["min"]
                if 0 < left - qty < s["min"]:       # do not leave an untradeable remainder
                    qty = left
                shrink = s["shrink"]
                if not self.order(s, qty) and s["shrink"] >= shrink:
                    break                           # no liquidity: wait for the next slice

    def run(self) -> None:
        end = self.t1 + self.a.catch_up_min * 60
        k = 0
        while True:
            due = self.t0 + (k + 0.5) * self.a.slice_sec
            if due > end:
                break
            while (w := due - time.time()) > 0:
                time.sleep(min(w, 20))
            try:
                if not self.st:
                    self.plan()                     # retried each slice, e.g. until a session key is registered
                    if not self.st:
                        self.log("no expiring options in this subaccount")
                        return
                self.step_once(time.time())
            except SystemExit as e:
                self.log(f"STOP {e}")
                return
            except Exception as e:
                self.log(f"slice {k}: {type(e).__name__} {str(e)[:250]}")
            if self.st and all(s["total"] - s["done"] < s["min"] for s in self.st.values()):
                break
            k = max(k + 1, int((time.time() - self.t0) // self.a.slice_sec))
        self.summary()

    def summary(self) -> None:
        if not self.st:
            self.log("RESULT: nothing traded (never got a valid plan; see errors above)")
            return
        for ccy, s in self.st.items():
            try:
                if self.a.live:
                    time.sleep(3)
                    s["done"], s["cost"] = self.history(s["perp"])
                sa = self.c.call("private/get_subaccount", {"subaccount_id": self.sub})
                have = next((p["amount"] for p in sa["positions"] if p["instrument_name"] == s["perp"]), "0")
                tail = f"{s['perp']} {s['start']} -> {have}; IM excess {D(sa['initial_margin']):,.0f}, MM excess {D(sa['maintenance_margin']):,.0f}"
            except Exception as e:
                tail = f"final check failed: {str(e)[:150]}"
            avg = f"{s['cost'] / s['done']:,.2f}" if s["done"] else "-"
            flag = "OK" if s["total"] - s["done"] < s["min"] else "INCOMPLETE"
            self.log(f"RESULT {flag}{'' if self.a.live else ' (dry run)'} {ccy}: {s['side']} {s['done']}/{s['total']} avg {avg}; {tail}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--expiry", required=True, help="YYYYMMDD")
    ap.add_argument("--account", action="append", required=True, metavar="KEY_ENV:SUBACCOUNT")
    ap.add_argument("--live", action="store_true", help="send real orders (default: dry run)")
    ap.add_argument("--start", help="window start, ISO UTC (dry run only; default 07:30 UTC on the expiry day)")
    ap.add_argument("--minutes", type=float, default=30)
    ap.add_argument("--slice-sec", type=int, default=60)
    ap.add_argument("--max-clip", default="1.5", help="order size cap, in multiples of an even slice")
    ap.add_argument("--max-orders", type=int, default=6, help="orders per slice when catching up")
    ap.add_argument("--slippage", default="0.0010", help="IOC limit beyond the best quote (fraction)")
    ap.add_argument("--max-vs-mark", default="0.0030", help="skip the slice if the best quote is further from mark")
    ap.add_argument("--catch-up-min", type=float, default=5, help="keep working an unfinished remainder this long after expiry")
    ap.add_argument("--plan", action="store_true", help="print the plan and exit")
    a = ap.parse_args()
    if a.live and (a.start or a.minutes != 30):
        ap.error("--start/--minutes are for dry runs; live always uses the 30-minute settlement window")
    t1 = datetime.strptime(a.expiry, "%Y%m%d").replace(hour=8, tzinfo=timezone.utc)
    t0 = datetime.fromisoformat(a.start.replace("Z", "+00:00")) if a.start else t1 - timedelta(minutes=a.minutes)
    if a.start:
        t1 = t0 + timedelta(minutes=a.minutes)
    legs = [Leg(s, a, t0.timestamp(), t1.timestamp()) for s in a.account]
    if a.plan:
        for l in legs:
            try:
                l.plan()
            except (Exception, SystemExit) as e:
                l.log(f"PLAN FAILED {str(e)[:250]}")
        return 0
    if a.live:
        lock = open(f"/tmp/expiry_perp_close_{a.expiry}.lock", "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("another live run holds the lock")
        if time.time() > t1.timestamp() + a.catch_up_min * 60:
            raise SystemExit("the window is over")
    print(f"{'LIVE' if a.live else 'DRY RUN'}: {t0:%Y-%m-%d %H:%M:%S} -> {t1:%H:%M:%S} UTC, slice {a.slice_sec}s, {len(legs)} account(s)", flush=True)
    for l in legs:
        l.start()
    for l in legs:
        l.join()
    print("FINISHED", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
