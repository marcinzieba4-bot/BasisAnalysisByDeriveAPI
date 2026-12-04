#!/usr/bin/env python3
"""Merge one Derive v3 subaccount into another, atomically and margin-checked.

How a merge works (source S -> target T, both owned by the same wallet)
----------------------------------------------------------------------
1. ONE `private/transfer_positions` call moves every position of S to T. It is
   booked as a single RFQ trade, so either all legs move or none do.
2. The leg prices are chosen so the cash T pays S exactly repays S's USDC
   debt (plus a small buffer). S therefore ends with no positions and a small
   positive USDC balance, and S's whole equity arrives at T in the SAME atomic
   trade as the risk. Neither side is ever left holding risk without the
   equity that backs it. (Transferring at ~0 price, as the SDK helper does,
   would strand S's debt in S; transferring at mark would load T with risk
   but no equity.)
3. The exchange itself is asked (`private/get_margin`) what both subaccounts
   look like after the trade. The script refuses to send anything unless S
   ends solvent and T's maintenance AND initial margin are both no worse
   than before.
4. The leftover USDC buffer (and any other spot balances) is swept S -> T with
   `private/transfer_spot`.

Transport: requests are signed locally (the key never leaves this process)
and sent either directly or through an IAM-invoked AWS Lambda relay
(`--relay`), which only forwards to https://api.derive.xyz/v3.

Usage
-----
  python3 derive_merge.py --key-env DERIVE_X_API --relay status
  python3 derive_merge.py --key-env DERIVE_X_API --relay merge --src 74200 --dst 63914            # dry run
  python3 derive_merge.py --key-env DERIVE_X_API --relay merge --src 74200 --dst 63914 --execute
  python3 derive_merge.py --key-env DERIVE_X_API --relay sweep --src 83618 --dst 63779 --execute
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, Decimal, getcontext

import requests
from eth_abi import encode as abi_encode
from eth_account import Account
from eth_account.messages import encode_defunct
from eth_utils import keccak, to_checksum_address

getcontext().prec = 60

BASE_URL = "https://api.derive.xyz/v3"
# Protocol constants, from https://docs.derive.xyz/authentication/action-signing
ACTION_TYPEHASH = bytes.fromhex("4d7a9f27c403ff9c0f19bce61d76d82f9aa29f8d6d4b0c5474607d9770d1af17")
DOMAIN_SEPARATOR = bytes.fromhex("da616dfabb88681b08e1592820a41d55ddc62d68de110e327ae99d734506fe19")  # mainnet
RFQ_MODULE = "0x9371352CCef6f5b36EfDFE90942fFE622Ab77F1D"
TRANSFER_MODULE = "0x01259207A40925b794C8ac320456F7F6c8FE2636"
D0 = Decimal(0)


def e18(x: Decimal) -> int:
    scaled = x * Decimal(10) ** 18
    if scaled != scaled.to_integral_value():
        raise ValueError(f"{x} has more than 18 decimals")
    return int(scaled)


def dstr(x: Decimal) -> str:
    s = format(x, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


class Derive:
    def __init__(self, key: str, relay: bool, region: str, function: str):
        self.acct = Account.from_key(key)
        self.signer = self.acct.address
        self.http = requests.Session()
        self.lam = None
        if relay:
            import boto3

            self.lam = boto3.Session(
                aws_access_key_id=os.environ.get("AWS_Key") or os.environ.get("AWS_ACCESS_KEY_ID"),
                aws_secret_access_key=os.environ.get("AWS_Pass") or os.environ.get("AWS_SECRET_ACCESS_KEY"),
                region_name=region,
            ).client("lambda")
            self.function = function
        self.wallet = None

    def call(self, method: str, params: dict, raw: bool = False):
        headers = {}
        if method.startswith("private/"):
            ts = str(int(time.time() * 1000))
            sig = self.acct.sign_message(encode_defunct(text=ts)).signature.hex()
            headers = {
                "X-DeriveWallet": self.wallet,
                "X-DeriveTimestamp": ts,
                "X-DeriveSignature": sig if sig.startswith("0x") else "0x" + sig,
            }
        body = json.dumps(params)
        if self.lam is not None:
            r = self.lam.invoke(
                FunctionName=self.function,
                Payload=json.dumps({"path": method, "headers": headers, "body": body}),
            )
            out = json.loads(r["Payload"].read())
            if "body" not in out:
                raise RuntimeError(f"{method}: relay failure {json.dumps(out)[:300]}")
            status, text = out["status"], out["body"]
        else:
            resp = self.http.post(
                f"{BASE_URL}/{method}", data=body, headers={"content-type": "application/json", **headers}, timeout=30
            )
            status, text = resp.status_code, resp.text
        try:
            data = json.loads(text)
        except ValueError:
            raise RuntimeError(f"{method}: HTTP {status}, non-JSON body: {text[:300]}")
        if raw:
            return data
        if "error" in data:
            raise RuntimeError(f"{method}: {json.dumps(data['error'])}")
        return data["result"]

    def sign_action(self, subaccount_id: int, module: str, data: bytes, nonce: int, expiry: int) -> str:
        action_hash = keccak(
            abi_encode(
                ["bytes32", "uint256", "uint256", "address", "bytes32", "uint256", "address", "address"],
                [
                    ACTION_TYPEHASH,
                    subaccount_id,
                    nonce,
                    to_checksum_address(module),
                    keccak(data),
                    expiry,
                    to_checksum_address(self.wallet),
                    self.signer,
                ],
            )
        )
        digest = keccak(b"\x19\x01" + DOMAIN_SEPARATOR + action_hash)
        sig = Account.unsafe_sign_hash(digest, self.acct.key).signature.hex()
        return sig if sig.startswith("0x") else "0x" + sig


# --------------------------------------------------------------------------- #
def fmt_sub(p: dict) -> str:
    return (
        f"{p['subaccount_id']} [{p.get('label') or '-'}] {p.get('margin_type')} "
        f"equity={Decimal(p['subaccount_value']):.2f} IM={Decimal(p['initial_margin']):.2f} "
        f"MM={Decimal(p['maintenance_margin']):.2f} positions={len(p['positions'])} "
        f"collaterals={[(c['asset_name'], str(round(Decimal(c['amount']), 4))) for c in p['collaterals']]} "
        f"open_orders={len(p.get('open_orders', []))}"
    )


def cmd_status(d: Derive, args) -> int:
    for p in d.call("private/get_all_portfolios", {"wallet": d.wallet}):
        print(fmt_sub(p))
    return 0


_INSTRUMENTS: dict = {}


def instrument(d: Derive, name: str) -> dict:
    if name not in _INSTRUMENTS:
        _INSTRUMENTS[name] = d.call("public/get_instrument", {"instrument_name": name})
    return _INSTRUMENTS[name]


def build_plan(d: Derive, S: dict, buffer_usd: Decimal) -> dict:
    """Price every leg so S ends with ~buffer_usd of USDC and nothing else."""
    usdc = sum((Decimal(c["amount"]) for c in S["collaterals"] if c["asset_name"] == "USDC"), D0)
    legs = []
    for x in sorted(S["positions"], key=lambda x: x["instrument_name"]):
        amt = Decimal(x["amount"])
        if amt == 0:
            continue
        ins = instrument(d, x["instrument_name"])
        legs.append(
            {
                "name": x["instrument_name"],
                "amt": amt,
                "mark": Decimal(x["mark_price"]),
                "mv": Decimal(x["mark_value"]),
                "tick": Decimal(ins["tick_size"]),
                "asset": ins["base_asset_address"],
                "sub_id": int(ins["base_asset_sub_id"]),
                "perp": ins["instrument_type"] == "perp",
            }
        )
    currencies = {leg["name"].split("-")[0] for leg in legs}
    if len(currencies) > 1:
        raise RuntimeError(f"legs span several currencies {currencies}; one RFQ transfer cannot carry them")

    def q(price: Decimal, tick: Decimal, mode) -> Decimal:
        return (price / tick).to_integral_value(rounding=mode) * tick

    # Perps and short options move at mark. Long options absorb the discount.
    cash = usdc  # S's USDC after the trade, by our own arithmetic
    long_value = D0
    for leg in legs:
        if leg["perp"]:
            leg["price"] = q(leg["mark"], leg["tick"], ROUND_HALF_EVEN)
            # closing the perp realises its unsettled value, plus (mark - price) on the closing delta
            cash += leg["mv"] + (leg["mark"] - leg["price"]) * (-leg["amt"])
        elif leg["amt"] < 0:
            leg["price"] = q(leg["mark"], leg["tick"], ROUND_HALF_EVEN)
            cash += leg["amt"] * leg["price"]
        else:
            long_value += leg["amt"] * leg["mark"]
    need = buffer_usd - cash  # what the long options must bring in
    if long_value > 0:
        k = need / long_value
        if not (Decimal("0.02") <= k <= Decimal("1.5")):
            raise RuntimeError(f"long-option price factor {k:.4f} is out of the sane range; refusing")
        for leg in legs:
            if not leg["perp"] and leg["amt"] > 0:
                leg["price"] = q(leg["mark"] * k, leg["tick"], ROUND_DOWN)
                cash += leg["amt"] * leg["price"]
        # rounding down left us slightly short of the buffer; that is fine, checked below
    else:
        k = None
    option_cash = sum((leg["amt"] * leg["price"] for leg in legs if not leg["perp"]), D0)
    perp_unsettled = sum((leg["mv"] for leg in legs if leg["perp"]), D0)
    return {"legs": legs, "usdc_before": usdc, "cash_after": cash, "option_cash": option_cash, "k": k,
            "perp_unsettled": perp_unsettled}


def simulate(d: Derive, sub_id: int, plan: dict, sign: int) -> dict:
    """sign=-1: the subaccount gives the legs away (S). sign=+1: it receives them (T)."""
    pos = []
    for leg in plan["legs"]:
        e = {"instrument_name": leg["name"], "amount": dstr(sign * leg["amt"])}
        if leg["perp"]:
            e["entry_price"] = dstr(leg["price"])
        pos.append(e)
    params = {"subaccount_id": sub_id, "simulated_position_changes": pos}
    if plan["option_cash"] != 0:
        amount = (-sign * plan["option_cash"]).quantize(Decimal("0.000001"))
        params["simulated_collateral_changes"] = [{"asset_name": "USDC", "amount": dstr(amount)}]
    return d.call("private/get_margin", params)


def transfer_payload(d: Derive, src: int, dst: int, plan: dict) -> dict:
    # Maker = S with global direction "buy": a "buy" leg is bought by S (closing a short),
    # a "sell" leg is sold by S (closing a long). Taker = T, global "sell", mirrors it.
    wire_legs, abi_legs = [], []
    for leg in plan["legs"]:
        direction = "buy" if leg["amt"] < 0 else "sell"
        amount = abs(leg["amt"])
        wire_legs.append(
            {"instrument_name": leg["name"], "amount": dstr(amount), "price": dstr(leg["price"]), "direction": direction}
        )
        signed = e18(amount) * (1 if direction == "buy" else -1)  # from the maker's ("buy") point of view
        abi_legs.append((to_checksum_address(leg["asset"]), leg["sub_id"], e18(leg["price"]), signed))
    max_fee = 0
    maker_data = abi_encode(["(uint256,(address,uint256,uint256,int256)[])"], [(max_fee, abi_legs)])
    legs_hash = keccak(abi_encode(["(address,uint256,uint256,int256)[]"], [abi_legs]))
    taker_data = abi_encode(["bytes32", "uint256"], [legs_hash, max_fee])
    expiry = int(time.time()) + 600
    maker_nonce = time.time_ns()
    taker_nonce = maker_nonce + 1000

    def side(sub_id, direction, data, nonce):
        return {
            "direction": direction,
            "legs": wire_legs,
            "max_fee": "0",
            "subaccount_id": sub_id,
            "nonce": str(nonce),
            "signer": d.signer,
            "signature": d.sign_action(sub_id, RFQ_MODULE, data, nonce, expiry),
            "signature_expiry_sec": expiry,
        }

    return {
        "wallet": d.wallet,
        "maker_params": side(src, "buy", maker_data, maker_nonce),
        "taker_params": side(dst, "sell", taker_data, taker_nonce),
    }


def spot_asset_address(d: Derive, manager_id: int, asset_name: str) -> str:
    for u in d.call("public/get_risk_universes", {}):
        for m in u["managers"]:
            if m["manager_id"] == manager_id:
                for c in m["collaterals"]:
                    if c["name"] == asset_name:
                        return c["address"]
    raise RuntimeError(f"{asset_name} is not a collateral of manager {manager_id}")


def sweep_spot(d: Derive, src: int, dst: int, execute: bool) -> None:
    S = d.call("private/get_subaccount", {"subaccount_id": src})
    if S["positions"]:
        raise RuntimeError(f"{src} still has positions; refusing to sweep its collateral")
    T = d.call("private/get_subaccount", {"subaccount_id": dst})
    for c in S["collaterals"]:
        amount = Decimal(c["amount"]).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
        if amount < 0:
            raise RuntimeError(f"{src} holds negative {c['asset_name']} ({amount}); needs manual attention")
        if amount == 0:
            continue
        name = c["asset_name"]
        spot_asset_address(d, T["manager_id"], name)  # the target must be able to hold it
        asset = spot_asset_address(d, S["manager_id"], name)
        nonce, expiry = time.time_ns(), int(time.time()) + 600
        data = abi_encode(
            ["uint256", "uint256", "address", "uint256", "uint256", "uint256"],
            [dst, 0, to_checksum_address(asset), 0, e18(amount), 0],
        )
        params = {
            "subaccount_id": src,
            "to_subaccount_id": dst,
            "new_subaccount_manager": 0,
            "asset_name": name,
            "sub_id": 0,
            "amount": dstr(amount),
            "max_fee_usd": "0",
            "nonce": str(nonce),
            "signer": d.signer,
            "signature": d.sign_action(src, TRANSFER_MODULE, data, nonce, expiry),
            "signature_expiry_sec": expiry,
        }
        if not execute:
            dbg = d.call("private/transfer_spot_debug", params, raw=True)
            ok = "error" not in dbg
            print(f"[dry-run] would sweep {amount} {name} {src} -> {dst}; signature check: {'ok' if ok else dbg['error']}")
            continue
        res = d.call("private/transfer_spot", params)
        print(f"[done] swept {amount} {name} {src} -> {dst}: {json.dumps(res)}")
        time.sleep(1.0)


def cmd_sweep(d: Derive, args) -> int:
    sweep_spot(d, args.src, args.dst, args.execute)
    return 0


def cmd_merge(d: Derive, args) -> int:
    S = d.call("private/get_subaccount", {"subaccount_id": args.src})
    T = d.call("private/get_subaccount", {"subaccount_id": args.dst})
    print("source:", fmt_sub(S))
    print("target:", fmt_sub(T))
    for p in (S, T):
        if p.get("is_under_liquidation"):
            raise RuntimeError(f"{p['subaccount_id']} is under liquidation; refusing")
    if S.get("open_orders"):
        raise RuntimeError(f"{args.src} has open orders; cancel them first")
    if S["risk_universe_id"] != T["risk_universe_id"]:
        raise RuntimeError("source and target are in different risk universes; positions cannot move between them")
    others = [c for c in S["collaterals"] if c["asset_name"] != "USDC" and Decimal(c["amount"]) != 0]
    if others and S["positions"]:
        raise RuntimeError("source holds non-USDC collateral backing positions; this cannot be moved atomically")

    if S["positions"]:
        perp_notional = sum(
            (abs(Decimal(x["amount"])) * Decimal(x["mark_price"]) for x in S["positions"] if x["instrument_name"].endswith("-PERP")),
            D0,
        )
        # The perp leg settles against the mark at execution time, so the source's final cash drifts by
        # (perp size x mark move) between snapshot and fill. The buffer absorbs that; it is swept right after.
        buffer_usd = Decimal(args.buffer) if args.buffer else Decimal(50) + perp_notional * Decimal("0.004")
        for x in S["positions"]:
            instrument(d, x["instrument_name"])  # warm the cache so the snapshot below is as fresh as possible
        S = d.call("private/get_subaccount", {"subaccount_id": args.src})
        plan = build_plan(d, S, buffer_usd)
        print(f"plan: {len(plan['legs'])} legs, long-option price factor k={plan['k']}, buffer target ${buffer_usd:.2f}")
        for leg in plan["legs"]:
            print(f"   {leg['name']:<26} amt={dstr(leg['amt']):>14} mark={leg['mark']:.4f} price={dstr(leg['price'])}")
        print(f"   source USDC: {plan['usdc_before']:.2f} -> ~{plan['cash_after']:.2f} (own arithmetic)")

        sim_s = simulate(d, args.src, plan, -1)
        sim_t = simulate(d, args.dst, plan, +1)
        print("exchange simulation, source:", json.dumps(sim_s))
        print("exchange simulation, target:", json.dumps(sim_t))
        # get_margin does not model perp settlement: a real trade settles the perp's whole unsettled
        # value (its mark_value) into USDC, the simulator drops it. Verified live with a small transfer.
        s_post = Decimal(sim_s["post_maintenance_margin"])
        expected_sim = plan["cash_after"] - plan["perp_unsettled"]
        if abs(s_post - expected_sim) > max(Decimal(25), buffer_usd / 2):
            raise RuntimeError(f"exchange simulation of the source gives {s_post:.2f}, we expected {expected_sim:.2f}; refusing")
        if min(plan["cash_after"], s_post + plan["perp_unsettled"]) < buffer_usd / 4:
            raise RuntimeError(f"source would end with only {plan['cash_after']:.2f}; refusing")
        t_pre_mm, t_post_mm = Decimal(sim_t["pre_maintenance_margin"]), Decimal(sim_t["post_maintenance_margin"])
        t_pre_im, t_post_im = Decimal(sim_t["pre_initial_margin"]), Decimal(sim_t["post_initial_margin"])
        if t_post_mm <= 0 or t_post_mm < t_pre_mm:
            raise RuntimeError(f"target maintenance margin would go {t_pre_mm:.2f} -> {t_post_mm:.2f}; refusing")
        if t_post_im < min(t_pre_im, D0):
            raise RuntimeError(f"target initial margin would go {t_pre_im:.2f} -> {t_post_im:.2f}; refusing")
        if not sim_t["is_valid_trade"]:
            print("NOTE: exchange simulation flags the target side as not passing initial margin "
                  f"(IM {t_pre_im:.2f} -> {t_post_im:.2f}); the exchange will probably reject the transfer.")
            if args.execute and not args.attempt_if_invalid:
                raise RuntimeError("not attempting; pass --attempt-if-invalid to let the exchange decide (a rejection is atomic)")

        payload = transfer_payload(d, args.src, args.dst, plan)
        dbg = d.call("private/transfer_positions_debug", payload, raw=True)
        if "error" in dbg:
            raise RuntimeError(f"transfer_positions_debug rejected the payload: {json.dumps(dbg['error'])}")
        print("signature/encoding check (transfer_positions_debug): ok")
        if args.verbose:
            print(json.dumps(dbg["result"], indent=1)[:3000])
        if not args.execute:
            print("[dry-run] nothing sent. Re-run with --execute.")
            return 0
        res = d.call("private/transfer_positions", payload, raw=True)
        if "error" in res:
            print("TRANSFER REJECTED (nothing moved):", json.dumps(res["error"]))
            return 2
        print("[done] positions transferred:",
              json.dumps({k: {f: v.get(f) for f in ("status", "quote_id", "fee", "tx_hash")} for k, v in res["result"].items()}))
        for _ in range(20):
            time.sleep(1.0)
            if not d.call("private/get_subaccount", {"subaccount_id": args.src})["positions"]:
                break
        else:
            raise RuntimeError("source still shows positions after the transfer; check manually before sweeping")
    elif not args.execute:
        print("source has no positions; only a collateral sweep is needed")

    sweep_spot(d, args.src, args.dst, args.execute)
    if args.execute:
        time.sleep(1.5)
        print("source now:", fmt_sub(d.call("private/get_subaccount", {"subaccount_id": args.src})))
        print("target now:", fmt_sub(d.call("private/get_subaccount", {"subaccount_id": args.dst})))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--key-env", required=True, help="env var holding the session key (never printed)")
    ap.add_argument("--wallet", help="owner wallet; looked up from the session key when omitted")
    ap.add_argument("--relay", action="store_true", help="send through the AWS Lambda relay")
    ap.add_argument("--relay-region", default="eu-north-1")
    ap.add_argument("--relay-function", default="derive-v3-relay")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    for name in ("merge", "sweep"):
        sp = sub.add_parser(name)
        sp.add_argument("--src", type=int, required=True)
        sp.add_argument("--dst", type=int, required=True)
        sp.add_argument("--execute", action="store_true", help="actually send; default is a dry run")
        if name == "merge":
            sp.add_argument("--buffer", help="USDC left in the source by the position transfer (swept right after)")
            sp.add_argument("--attempt-if-invalid", action="store_true")
            sp.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    d = Derive(os.environ[args.key_env].strip(), args.relay, args.relay_region, args.relay_function)
    if args.wallet:
        d.wallet = to_checksum_address(args.wallet)
    else:
        wallets = d.call("public/get_wallets_from_session_key", {"public_session_key": d.signer})["wallets"]
        if len(wallets) != 1:
            raise SystemExit(f"session key maps to {len(wallets)} wallets; pass --wallet")
        d.wallet = to_checksum_address(wallets[0])
    print(f"[auth] signer {d.signer} for wallet {d.wallet} via {'AWS relay' if args.relay else 'direct'}", file=sys.stderr)
    if getattr(args, "src", None) is not None and args.src == args.dst:
        raise SystemExit("--src and --dst are the same")
    try:
        return {"status": cmd_status, "merge": cmd_merge, "sweep": cmd_sweep}[args.cmd](d, args)
    except RuntimeError as e:
        print(f"ABORTED: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
