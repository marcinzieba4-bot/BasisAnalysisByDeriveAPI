#!/usr/bin/env python3
"""Merge Derive subaccounts of one wallet into a single target subaccount (v3 API).

How it stays safe
-----------------
A whole source subaccount (all positions of one currency *plus the equity backing
them*) is moved in ONE `private/transfer_positions` call. That call is an atomic
RFQ-module trade which the exchange margin-checks on both sides: it either fully
happens or is rejected, there is no half-moved state.

The equity travels inside the same trade through the leg prices: perps cross at
mark, while the option legs are priced away from mark (longs cheaper first) so
that the source is left with ~`--buffer` USD of cash and nothing else. The target
therefore receives positions and the cash/debt backing them at the same instant,
so its margin can only improve. The leftover cash is swept with
`private/transfer_spot` afterwards.

If the pricing model were wrong the source would end below zero and the exchange
rejects the trade - the failure mode is "nothing happened".

Transport
---------
Derive refuses private *write* requests from geo-blocked regions (see
`public/get_region_status`). Requests are signed locally (the key never leaves
this machine) and can be sent through an AWS Lambda relay in an allowed region
with `--relay-lambda NAME --relay-region eu-north-1` (needs boto3 and AWS creds in
AWS_Key/AWS_Pass or the standard AWS variables).

Usage
-----
  python3 derive_merge_subaccounts.py --key-env DERIVE_X_API --target 70349 \
      --source 74204 [--execute]

Without --execute it only plans, simulates margin and verifies the signatures
against the exchange's *_debug endpoint.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from decimal import ROUND_DOWN, ROUND_UP, Decimal, getcontext

import requests
from eth_abi import encode as abi_encode
from eth_account import Account
from eth_account.messages import encode_defunct
from eth_utils import keccak, to_checksum_address

getcontext().prec = 60

BASE_URL = "https://api.derive.xyz/v3"
ACTION_TYPEHASH = bytes.fromhex("4d7a9f27c403ff9c0f19bce61d76d82f9aa29f8d6d4b0c5474607d9770d1af17")
DOMAIN_SEPARATOR = bytes.fromhex("da616dfabb88681b08e1592820a41d55ddc62d68de110e327ae99d734506fe19")  # mainnet
RFQ_MODULE = "0x9371352CCef6f5b36EfDFE90942fFE622Ab77F1D"
TRANSFER_MODULE = "0x01259207A40925b794C8ac320456F7F6c8FE2636"
E18 = Decimal(10) ** 18


def D(x) -> Decimal:
    return Decimal(str(x))


def e18(x: Decimal) -> int:
    scaled = x * E18
    if scaled != scaled.to_integral_value():
        raise ValueError(f"{x} has more than 18 decimals")
    return int(scaled)


def fmt(x: Decimal) -> str:
    s = format(x, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


class Api:
    def __init__(self, key: str, relay_lambda: str | None, relay_region: str):
        self.acct = Account.from_key(key)
        self.signer = self.acct.address
        self.wallet: str | None = None
        self.http = requests.Session()
        self.lam = None
        if relay_lambda:
            import boto3

            kw = {}
            if os.environ.get("AWS_Key") and os.environ.get("AWS_Pass"):
                kw = dict(aws_access_key_id=os.environ["AWS_Key"], aws_secret_access_key=os.environ["AWS_Pass"])
            self.lam = boto3.Session(**kw).client("lambda", region_name=relay_region)
            self.relay_name = relay_lambda

    def _headers(self) -> dict:
        ts = str(int(time.time() * 1000))
        sig = self.acct.sign_message(encode_defunct(text=ts)).signature.hex()
        return {
            "X-DeriveWallet": self.wallet,
            "X-DeriveTimestamp": ts,
            "X-DeriveSignature": sig if sig.startswith("0x") else "0x" + sig,
        }

    def raw(self, path: str, body: dict) -> dict:
        headers = self._headers() if path.startswith("private/") else {}
        if self.lam is not None:
            r = self.lam.invoke(
                FunctionName=self.relay_name,
                Payload=json.dumps({"path": path, "body": body, "headers": headers}).encode(),
            )
            out = json.loads(r["Payload"].read())
            if "body" not in out:
                raise RuntimeError(f"relay failure on {path}: {str(out)[:300]}")
            try:
                return json.loads(out["body"])
            except ValueError:
                raise RuntimeError(f"{path}: HTTP {out.get('status')} {out['body'][:300]}")
        r = self.http.post(f"{BASE_URL}/{path}", json=body, headers={"content-type": "application/json", **headers}, timeout=30)
        try:
            return r.json()
        except ValueError:
            raise RuntimeError(f"{path}: HTTP {r.status_code} {r.text[:300]}")

    def call(self, path: str, body: dict):
        out = self.raw(path, body)
        if "error" in out:
            raise RuntimeError(f"{path}: {json.dumps(out['error'])[:600]}")
        return out["result"]

    # ---- EIP-712 action signing -------------------------------------------------
    def sign_action(self, subaccount_id: int, module: str, data: bytes, nonce: int, expiry: int) -> str:
        action_hash = keccak(
            abi_encode(
                ["bytes32", "uint256", "uint256", "address", "bytes32", "uint256", "address", "address"],
                [ACTION_TYPEHASH, subaccount_id, nonce, to_checksum_address(module), keccak(data), expiry,
                 to_checksum_address(self.wallet), self.signer],
            )
        )
        digest = keccak(b"\x19\x01" + DOMAIN_SEPARATOR + action_hash)
        sig = Account.unsafe_sign_hash(digest, self.acct.key).signature.hex()
        return sig if sig.startswith("0x") else "0x" + sig


def summarize(sub: dict) -> str:
    return (f"sub {sub['subaccount_id']} [{sub.get('label','')}] value={D(sub['subaccount_value']):.2f} "
            f"IM_surplus={D(sub['initial_margin']):.2f} MM_surplus={D(sub['maintenance_margin']):.2f} "
            f"positions={len(sub['positions'])} "
            f"collat={[(c['asset_name'], str(round(D(c['amount']), 4))) for c in sub['collaterals']]}")


def build_plan(api: Api, src: dict, currency: str, buffer: Decimal) -> dict:
    """Legs + prices that move every `currency` position and the equity behind it."""
    positions = sorted((p for p in src["positions"] if p["instrument_name"].startswith(currency + "-")),
                       key=lambda p: p["instrument_name"])
    others = [p for p in src["positions"] if not p["instrument_name"].startswith(currency + "-")]
    if others:
        raise SystemExit("source holds more than one currency; the equity-carrying transfer handles one at a time")
    non_usdc = [c for c in src["collaterals"] if c["asset_name"] != "USDC" and D(c["amount"]) != 0]
    if non_usdc:
        raise SystemExit(f"source holds non-USDC collateral {[c['asset_name'] for c in non_usdc]}; not handled")
    usdc = sum((D(c["amount"]) for c in src["collaterals"] if c["asset_name"] == "USDC"), Decimal(0))
    pending_interest = sum((D(c.get("pending_interest") or 0) for c in src["collaterals"]), Decimal(0))

    legs = []
    perp_unsettled = Decimal(0)
    for p in positions:
        inst = api.call("public/get_instrument", {"instrument_name": p["instrument_name"]})
        tick = D(inst["tick_size"])
        amount = D(p["amount"])
        mark = D(p["mark_price"])
        price = (mark / tick).to_integral_value(rounding=ROUND_DOWN) * tick
        is_perp = p["instrument_type"] == "perp"
        if is_perp:
            perp_unsettled += D(p["mark_value"])
        legs.append(dict(name=p["instrument_name"], amount=amount, mark=mark, price=price, tick=tick, is_perp=is_perp,
                         asset=inst["base_asset_address"], sub_id=int(inst["base_asset_sub_id"])))

    # Cash the source receives from the option legs (it sells its longs, buys back its shorts).
    def option_cash() -> Decimal:
        return sum((l["amount"] * l["price"] for l in legs if not l["is_perp"]), Decimal(0))

    # Source cash after the trade = usdc + settled perp pnl + option cash. Aim for `buffer`.
    wanted_cash = buffer - usdc - perp_unsettled - min(pending_interest, Decimal(0))
    excess = option_cash() - wanted_cash
    if excess < 0:
        raise SystemExit("source equity is below the buffer; nothing sensible to move")
    # Spread the equity over the option prices: first cheapen the legs the source
    # sells (its longs), and only if that is not enough, pay up on the legs it buys back.
    longs = [l for l in legs if not l["is_perp"] and l["amount"] > 0]
    shorts = [l for l in legs if not l["is_perp"] and l["amount"] < 0]
    long_value = sum((l["amount"] * l["price"] for l in longs), Decimal(0))
    short_value = sum((-l["amount"] * l["price"] for l in shorts), Decimal(0))
    from_longs = min(excess, long_value * Decimal("0.95"))
    from_shorts = excess - from_longs
    if from_shorts > 0 and short_value <= 0:
        raise SystemExit("equity does not fit in the option leg prices; not handled")
    for l in longs:
        if from_longs > 0:
            p = l["price"] * (1 - from_longs / long_value)
            l["price"] = max((p / l["tick"]).to_integral_value(rounding=ROUND_DOWN) * l["tick"], l["tick"])
            l["carrier"] = True
    for l in shorts:
        if from_shorts > 0:
            p = l["price"] * (1 + from_shorts / short_value)
            l["price"] = (p / l["tick"]).to_integral_value(rounding=ROUND_UP) * l["tick"]
            l["carrier"] = True
    cash_to_src = option_cash()
    return dict(legs=legs, usdc=usdc, perp_unsettled=perp_unsettled, cash_to_src=cash_to_src,
                expected_src_cash=usdc + perp_unsettled + cash_to_src, pending_interest=pending_interest)


def leg_tuples(legs: list[dict]) -> list[tuple]:
    # Maker (source) global direction is "buy"; a leg it sells (its longs) is negative.
    out = []
    for l in legs:
        sign = -1 if l["amount"] > 0 else 1
        out.append((to_checksum_address(l["asset"]), l["sub_id"], e18(l["price"]), e18(abs(l["amount"])) * sign))
    return out


def wire_legs(legs: list[dict]) -> list[dict]:
    return [dict(instrument_name=l["name"], amount=fmt(abs(l["amount"])), price=fmt(l["price"]),
                 direction="sell" if l["amount"] > 0 else "buy") for l in legs]


def signed_transfer(api: Api, src_id: int, dst_id: int, legs: list[dict]) -> dict:
    tuples = leg_tuples(legs)
    maker_data = abi_encode(["(uint256,(address,uint256,uint256,int256)[])"], [(0, tuples)])
    taker_data = abi_encode(["bytes32", "uint256"],
                            [keccak(abi_encode(["(address,uint256,uint256,int256)[]"], [tuples])), 0])
    expiry = int(time.time()) + 600
    n1 = time.time_ns()
    n2 = n1 + 1000
    wl = wire_legs(legs)
    mk = dict(direction="buy", legs=wl, max_fee="0", subaccount_id=src_id, nonce=str(n1), signer=api.signer,
              signature=api.sign_action(src_id, RFQ_MODULE, maker_data, n1, expiry), signature_expiry_sec=expiry)
    tk = dict(direction="sell", legs=wl, max_fee="0", subaccount_id=dst_id, nonce=str(n2), signer=api.signer,
              signature=api.sign_action(dst_id, RFQ_MODULE, taker_data, n2, expiry), signature_expiry_sec=expiry)
    return dict(wallet=api.wallet, maker_params=mk, taker_params=tk)


def recover_ok(api: Api, typed_data_hash: str, signature: str) -> bool:
    h = bytes.fromhex(typed_data_hash[2:] if typed_data_hash.startswith("0x") else typed_data_hash)
    return Account._recover_hash(h, signature=signature).lower() == api.signer.lower()


def simulate(api: Api, plan: dict, src_id: int, dst_id: int) -> tuple[dict, dict]:
    pos_in = []
    for l in plan["legs"]:
        ch = dict(instrument_name=l["name"], amount=fmt(l["amount"]))
        if l["is_perp"]:
            ch["entry_price"] = fmt(l["price"])
        pos_in.append(ch)
    dst = api.call("private/get_margin", dict(
        subaccount_id=dst_id, simulated_position_changes=pos_in,
        simulated_collateral_changes=[dict(asset_name="USDC", amount=fmt(-plan["cash_to_src"]))]))
    pos_out = [dict(instrument_name=l["name"], amount=fmt(-l["amount"])) for l in plan["legs"]]
    src = api.call("private/get_margin", dict(
        subaccount_id=src_id, simulated_position_changes=pos_out,
        simulated_collateral_changes=[dict(asset_name="USDC", amount=fmt(plan["cash_to_src"]))]))
    return src, dst


def sweep_usdc(api: Api, src_id: int, dst_id: int, execute: bool) -> None:
    src = api.call("private/get_subaccount", {"subaccount_id": src_id})
    if src["positions"]:
        raise SystemExit("refusing to sweep cash: source still has positions")
    usdc = sum((D(c["amount"]) for c in src["collaterals"] if c["asset_name"] == "USDC"), Decimal(0))
    amount = usdc.quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
    if amount <= 0:
        print(f"[sweep] nothing to sweep from {src_id} (USDC {usdc})")
        return
    cur = api.call("public/get_currency", {"currency": "USDC"})
    asset = next((x["address"] for x in cur.get("spot") or [] if x.get("name") == "USDC"), None)
    if not asset:
        raise SystemExit(f"could not resolve USDC spot asset address from get_currency: {list(cur)}")
    expiry = int(time.time()) + 600
    nonce = time.time_ns()
    data = abi_encode(["uint256", "uint256", "address", "uint256", "uint256", "uint256"],
                      [dst_id, 0, to_checksum_address(asset), 0, e18(amount), 0])
    body = dict(subaccount_id=src_id, to_subaccount_id=dst_id, new_subaccount_manager=0, asset_name="USDC", sub_id=0,
                amount=fmt(amount), max_fee_usd="0", nonce=str(nonce), signer=api.signer,
                signature=api.sign_action(src_id, TRANSFER_MODULE, data, nonce, expiry), signature_expiry_sec=expiry)
    dbg = api.raw("private/transfer_spot_debug", body)
    if "error" in dbg:
        print(f"[sweep] debug endpoint: {json.dumps(dbg['error'])[:300]}")
    else:
        print(f"[sweep] signature verifies against exchange hash: {recover_ok(api, dbg['result']['typed_data_hash'], body['signature'])}")
    print(f"[sweep] USDC {amount} from {src_id} -> {dst_id}")
    if execute:
        print("[sweep] result:", json.dumps(api.raw("private/transfer_spot", body))[:400])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--key-env", required=True, help="env var holding the session key (never printed)")
    ap.add_argument("--wallet", help="owner wallet; looked up from the session key when omitted")
    ap.add_argument("--target", type=int, help="subaccount everything is merged into")
    ap.add_argument("--source", type=int, help="subaccount to empty into the target")
    ap.add_argument("--currency", help="currency of the source's positions (default: detected)")
    ap.add_argument("--buffer", default="150", help="USD of cash left in the source by the atomic trade (swept after)")
    ap.add_argument("--min-im-surplus", default="0", help="abort unless target's simulated IM surplus exceeds this")
    ap.add_argument("--sweep-only", action="store_true", help="only sweep leftover USDC source -> target")
    ap.add_argument("--execute", action="store_true", help="actually send the transfer (default: dry run)")
    ap.add_argument("--relay-lambda", help="AWS Lambda relay function name (for geo-blocked hosts)")
    ap.add_argument("--relay-region", default="eu-north-1")
    args = ap.parse_args()

    api = Api(os.environ[args.key_env], args.relay_lambda, args.relay_region)
    api.wallet = args.wallet or api.call("public/get_wallets_from_session_key", {"public_session_key": api.signer})["wallets"][0]
    print(f"[auth] signer {api.signer} for wallet {api.wallet}; region {api.call('public/get_region_status', {})}")

    if args.source is None or args.target is None:
        for sub in api.call("private/get_all_portfolios", {"wallet": api.wallet}):
            print(summarize(sub))
        return 0

    if args.sweep_only:
        sweep_usdc(api, args.source, args.target, args.execute)
        return 0

    src = api.call("private/get_subaccount", {"subaccount_id": args.source})
    dst = api.call("private/get_subaccount", {"subaccount_id": args.target})
    print("[before] " + summarize(src))
    print("[before] " + summarize(dst))
    if src.get("open_orders") or dst.get("open_orders"):
        raise SystemExit("open orders present; cancel them first")
    if src["is_under_liquidation"] or dst["is_under_liquidation"]:
        raise SystemExit("a subaccount is under liquidation")
    currency = args.currency or sorted({p["instrument_name"].split("-")[0] for p in src["positions"]})[0]

    plan = build_plan(api, src, currency, D(args.buffer))
    for l in plan["legs"]:
        print(f"  leg {l['name']:<24} amount={fmt(l['amount']):>8} mark={l['mark']:.4f} price={fmt(l['price'])}"
              + ("   <- priced to carry the equity" if l.get("carrier") else ""))
    print(f"[plan] source USDC {plan['usdc']:.2f}, perp pnl settling to cash {plan['perp_unsettled']:.2f}, "
          f"option cash to source {plan['cash_to_src']:.2f} -> source ends with ~{plan['expected_src_cash']:.2f} USDC")

    sim_src, sim_dst = simulate(api, plan, args.source, args.target)
    print(f"[sim] source: IM {D(sim_src['pre_initial_margin']):.2f} -> {D(sim_src['post_initial_margin']):.2f}, "
          f"MM {D(sim_src['pre_maintenance_margin']):.2f} -> {D(sim_src['post_maintenance_margin']):.2f}, valid={sim_src['is_valid_trade']}")
    print(f"[sim] target: IM {D(sim_dst['pre_initial_margin']):.2f} -> {D(sim_dst['post_initial_margin']):.2f}, "
          f"MM {D(sim_dst['pre_maintenance_margin']):.2f} -> {D(sim_dst['post_maintenance_margin']):.2f}, valid={sim_dst['is_valid_trade']}")
    ok = (sim_dst["is_valid_trade"] and D(sim_dst["post_initial_margin"]) > D(args.min_im_surplus)
          and D(sim_dst["post_initial_margin"]) >= D(sim_dst["pre_initial_margin"])
          and D(sim_dst["post_maintenance_margin"]) >= D(sim_dst["pre_maintenance_margin"]))
    if not ok:
        raise SystemExit("ABORT: simulation says the target's margin would not improve / pass")

    body = signed_transfer(api, args.source, args.target, plan["legs"])
    dbg = api.raw("private/transfer_positions_debug", body)
    if "error" in dbg:
        raise SystemExit(f"ABORT: debug endpoint rejected the payload: {json.dumps(dbg['error'])[:500]}")
    r = dbg["result"]
    sides = {k: v for k, v in r.items() if isinstance(v, dict) and "typed_data_hash" in v}
    checks = {}
    for name, side in sides.items():
        params = body["maker_params"] if "maker" in name else body["taker_params"]
        checks[name] = recover_ok(api, side["typed_data_hash"], params["signature"])
    print(f"[sign] local signatures verify against the exchange's own hashes: {checks}")
    if not checks or not all(checks.values()):
        raise SystemExit("ABORT: signature mismatch; nothing sent\n" + json.dumps(r)[:1500])

    if not args.execute:
        print("[dry-run] nothing sent. Re-run with --execute.")
        return 0

    out = api.raw("private/transfer_positions", body)
    if "error" in out:
        print("[REJECTED] exchange refused the transfer, nothing moved:", json.dumps(out["error"])[:800])
        return 2
    print("[done] transfer accepted:", json.dumps(out["result"])[:600])
    time.sleep(3)
    print("[after] " + summarize(api.call("private/get_subaccount", {"subaccount_id": args.source})))
    print("[after] " + summarize(api.call("private/get_subaccount", {"subaccount_id": args.target})))
    return 0


if __name__ == "__main__":
    sys.exit(main())
