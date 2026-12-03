#!/usr/bin/env python3
"""Place a Derive (v3 API) perp/option order, signing locally and sending via an AWS Lambda relay.

Why a relay: api.derive.xyz is Cloudflare-fronted and some egress regions are blocked, while
EU AWS regions (eu-north-1 tested) work. The relay (derive_relay_lambda.py) is a stateless
HTTPS forwarder; the private key never leaves this machine. Every request (auth header + the
EIP-712 action signature) is produced here and only the signed payload travels to AWS.

Usage
-----
  export DERIVE_4842_API=0x...        # session key registered on the Derive wallet
  export AWS_Key=AKIA... AWS_Pass=...  # AWS credentials (or standard AWS_* vars)

  python3 derive_order.py --key-env DERIVE_4842_API --instrument ETH-PERP --direction buy \
      --amount 0.1 --dry-run              # validates signature with private/order_debug only
  python3 derive_order.py --key-env DERIVE_4842_API --instrument ETH-PERP --direction buy --amount 0.1

Without --subaccount the wallet is looked up from the session key and the single funded
subaccount is used; if several are funded you must pass --subaccount.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any

import boto3
import requests
from derive_action_signing import SignedAction, TradeModuleData
from eth_account import Account
from eth_account.messages import encode_defunct

# Derive v3 mainnet protocol constants (docs.derive.xyz -> Getting started -> Contracts).
DOMAIN_SEPARATOR = "0xda616dfabb88681b08e1592820a41d55ddc62d68de110e327ae99d734506fe19"
ACTION_TYPEHASH = "0x4d7a9f27c403ff9c0f19bce61d76d82f9aa29f8d6d4b0c5474607d9770d1af17"
TRADE_MODULE = "0xB8D20c2B7a1Ad2EE33Bc50eF10876eD3035b5e7b"
RELAY_FUNCTION = "derive-http-relay"
AUTH_HEADERS = ("X-DeriveWallet", "X-DeriveTimestamp", "X-DeriveSignature")


def aws_kwargs() -> dict[str, str]:
    """Prefer the AWS_Key/AWS_Pass pair used in this environment, else boto3 defaults."""
    if os.environ.get("AWS_Key") and os.environ.get("AWS_Pass"):
        return {"aws_access_key_id": os.environ["AWS_Key"], "aws_secret_access_key": os.environ["AWS_Pass"]}
    return {}


class RelayClient:
    def __init__(self, private_key: str, region: str, function: str = RELAY_FUNCTION):
        self.acct = Account.from_key(private_key)
        self.lam = boto3.client("lambda", region_name=region, **aws_kwargs())
        self.function = function
        self.ua = requests.utils.default_user_agent()

    def call(self, path: str, body: dict[str, Any], wallet: str | None = None) -> Any:
        headers = {"User-Agent": self.ua}
        if wallet:
            ts = str(int(time.time() * 1000))
            sig = self.acct.sign_message(encode_defunct(text=ts)).signature.hex()
            sig = sig if sig.startswith("0x") else "0x" + sig
            headers.update(dict(zip(AUTH_HEADERS, (wallet, ts, sig))))
        payload = {"path": path, "body": json.dumps(body), "headers": headers}
        raw = self.lam.invoke(FunctionName=self.function, Payload=json.dumps(payload).encode())["Payload"].read()
        resp = json.loads(raw)
        if "status" not in resp:
            raise SystemExit(f"relay error: {json.dumps(resp)[:400]}")
        try:
            data = json.loads(resp["body"])
        except ValueError:
            raise SystemExit(f"{path}: HTTP {resp['status']} non-JSON: {resp['body'][:300]}")
        if isinstance(data, dict) and data.get("error"):
            raise SystemExit(f"{path}: API error {json.dumps(data['error'])[:500]}")
        return data.get("result", data)


def load_key(name: str) -> str:
    v = os.environ.get(name, "").strip()
    if not v:
        raise SystemExit(f"env var {name} is not set")
    return v if v.startswith("0x") else "0x" + v


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Place a Derive order via the AWS relay.")
    ap.add_argument("--key-env", default="DERIVE_4842_API")
    ap.add_argument("--instrument", default="ETH-PERP")
    ap.add_argument("--direction", choices=["buy", "sell"], required=True)
    ap.add_argument("--amount", required=True, help="Base amount, e.g. 0.1")
    ap.add_argument("--subaccount", type=int)
    ap.add_argument("--wallet", help="Derive wallet; default: looked up from the session key")
    ap.add_argument("--order-type", choices=["market", "limit"], default="market")
    ap.add_argument("--limit-price", help="For limit orders. Market orders use best quote +/- slippage as cap.")
    ap.add_argument("--slippage", default="0.003", help="Price cap buffer for market orders (fraction)")
    ap.add_argument("--tif", default=None, help="gtc|ioc|fok|post_only (default ioc for market, gtc for limit)")
    ap.add_argument("--max-fee", default="10", help="Max fee per unit in quote currency (signed cap)")
    ap.add_argument("--region", default="eu-north-1")
    ap.add_argument("--dry-run", action="store_true", help="Only call private/order_debug")
    ap.add_argument("--json-out")
    args = ap.parse_args(argv)

    pk = load_key(args.key_env)
    client = RelayClient(pk, args.region)
    signer = client.acct.address
    print(f"[auth] key env {args.key_env} -> signer {signer}; relay {RELAY_FUNCTION}@{args.region}", file=sys.stderr)

    wallet = args.wallet
    if not wallet:
        wallets = client.call("public/get_wallets_from_session_key", {"public_session_key": signer})["wallets"]
        if len(wallets) != 1:
            raise SystemExit(f"session key maps to {len(wallets)} wallets {wallets}; pass --wallet")
        wallet = wallets[0]
    print(f"[info] wallet {wallet}", file=sys.stderr)

    sub = args.subaccount
    if sub is None:
        ids = client.call("private/get_subaccounts", {"wallet": wallet}, wallet)["subaccount_ids"]
        funded = []
        for sid in ids:
            s = client.call("private/get_subaccount", {"subaccount_id": sid}, wallet)
            if Decimal(str(s.get("subaccount_value") or 0)) != 0 or s.get("positions"):
                funded.append((sid, s.get("label"), s.get("subaccount_value")))
        if len(funded) != 1:
            raise SystemExit(f"funded subaccounts: {funded}; pass --subaccount")
        sub = funded[0][0]
        print(f"[info] using subaccount {sub} ({funded[0][1]!r}, value {funded[0][2]})", file=sys.stderr)

    inst = client.call("public/get_instrument", {"instrument_name": args.instrument})
    tk = client.call("public/get_ticker", {"instrument_name": args.instrument})
    tick = Decimal(inst["tick_size"])
    amount = Decimal(args.amount)
    if amount < Decimal(inst["minimum_amount"]):
        raise SystemExit(f"amount {amount} below minimum {inst['minimum_amount']}")
    is_bid = args.direction == "buy"
    if args.limit_price:
        limit = Decimal(args.limit_price)
    else:
        ref = Decimal(tk["a"] if is_bid else tk["b"])
        slip = Decimal(args.slippage)
        limit = (ref * (1 + slip)).quantize(tick, rounding=ROUND_UP) if is_bid else (ref * (1 - slip)).quantize(tick, rounding=ROUND_DOWN)
    tif = args.tif or ("ioc" if args.order_type == "market" else "gtc")

    server_ms = int(client.call("public/get_time", {}))
    nonce = server_ms * 10**6 + random.randrange(10**6)
    expiry = server_ms // 1000 + 300
    action = SignedAction(
        subaccount_id=sub, owner=wallet, signer=signer, signature_expiry_sec=expiry, nonce=nonce,
        module_address=TRADE_MODULE, DOMAIN_SEPARATOR=DOMAIN_SEPARATOR, ACTION_TYPEHASH=ACTION_TYPEHASH,
        module_data=TradeModuleData(
            asset_address=inst["base_asset_address"], sub_id=int(inst["base_asset_sub_id"]),
            limit_price=limit, amount=amount, max_fee=Decimal(args.max_fee), recipient_id=sub, is_bid=is_bid,
        ),
    )
    action.sign(pk)
    action.validate_signature()
    order = {
        "instrument_name": args.instrument, "direction": args.direction, "order_type": args.order_type,
        "time_in_force": tif, "mmp": False, "reduce_only": False, **action.to_json(),
    }
    order["nonce"] = str(order["nonce"])
    if not order["signature"].startswith("0x"):
        order["signature"] = "0x" + order["signature"]
    print(f"[order] {args.direction} {amount} {args.instrument} {args.order_type}/{tif} limit {limit} "
          f"(bid {tk['b']} ask {tk['a']} mark {tk['M']})", file=sys.stderr)

    if args.dry_run:
        dbg = client.call("private/order_debug", order, wallet)
        ok = dbg.get("action_hash", "").lower() == "0x" + action._get_action_hash().hex().lower().removeprefix("0x")
        print(f"[dry-run] order_debug action_hash match: {ok}; domain_separator {dbg.get('domain_separator')}", file=sys.stderr)
        result: Any = dbg
    else:
        result = client.call("private/order", order, wallet)
        o = result.get("order", {})
        print(f"[result] status={o.get('order_status')} filled={o.get('filled_amount')} avg={o.get('average_price')} "
              f"fee={o.get('order_fee')} order_id={o.get('order_id')}", file=sys.stderr)

    out = {"request": {k: v for k, v in order.items() if k != "signature"}, "result": result}
    if args.json_out:
        with open(args.json_out, "w") as fh:
            json.dump(out, fh, indent=2, default=str)
    else:
        print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
