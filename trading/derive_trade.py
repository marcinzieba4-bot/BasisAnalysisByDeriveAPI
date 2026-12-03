"""Minimal Derive v3 trading helpers (session-key signed). Constants from docs.derive.xyz (mainnet)."""
import os, sys, time, json, random
from decimal import Decimal
import requests
from eth_abi import encode as abi_encode
from eth_account import Account
from eth_account.messages import encode_defunct
from eth_utils import keccak, to_checksum_address
BASE = "https://api.derive.xyz/v3"
WALLET = to_checksum_address("0xfDB01a2b6c447F79c0DE5279bc42C1C4963867Bf")
SUB = 65813                                    # label "Btc-pm"
MATCHING = "0xeB8d770ec18DB98Db922E9D83260A585b9F0DeAD"
TRADE_MODULE = "0xB8D20c2B7a1Ad2EE33Bc50eF10876eD3035b5e7b"
RFQ_MODULE = "0x9371352CCef6f5b36EfDFE90942fFE622Ab77F1D"
ACTION_TYPEHASH = bytes.fromhex("4d7a9f27c403ff9c0f19bce61d76d82f9aa29f8d6d4b0c5474607d9770d1af17")
DOMAIN_SEPARATOR = bytes.fromhex("da616dfabb88681b08e1592820a41d55ddc62d68de110e327ae99d734506fe19")
KEY = Account.from_key(os.environ["DERIVE_67BF_API"].strip())
S = requests.Session()
def _hdr():
    ts = str(int(time.time() * 1000))
    sig = Account.sign_message(encode_defunct(text=ts), KEY.key).signature.hex()
    return {"X-DeriveWallet": WALLET, "X-DeriveTimestamp": ts, "X-DeriveSignature": sig if sig.startswith("0x") else "0x" + sig}
def call(method, params, auth=True):
    r = S.post(f"{BASE}/{method}", json=params, headers=_hdr() if auth else {}, timeout=30)
    try: d = r.json()
    except ValueError: raise RuntimeError(f"{method}: HTTP {r.status_code} {r.text[:300]}")
    if "error" in d: raise RuntimeError(f"{method}: {json.dumps(d['error'])[:500]}")
    return d.get("result", d)
def e18(v):
    x = int(Decimal(str(v)) * 10**18)
    assert x % 10**6 == 0, "too many decimals"
    return x
def nonce(): return int(time.time() * 1000) * 10**6 + random.randrange(10**6)
def digest(module, encoded_data, n, expiry):
    ah = keccak(abi_encode(["bytes32", "uint256", "uint256", "address", "bytes32", "uint256", "address", "address"],
                           [ACTION_TYPEHASH, SUB, n, to_checksum_address(module), keccak(encoded_data), expiry, WALLET, KEY.address]))
    return keccak(b"\x19\x01" + DOMAIN_SEPARATOR + ah)
def sign_hash(h):
    s = Account.unsafe_sign_hash(h, KEY.key).signature.hex()
    return s if s.startswith("0x") else "0x" + s
def order_params(instrument, direction, amount, limit_price, max_fee, tif="ioc", order_type="limit", reduce_only=False):
    ins = call("public/get_instrument", {"instrument_name": instrument}, auth=False)
    data = abi_encode(["address", "uint256", "int256", "int256", "uint256", "uint256", "bool"],
                      [to_checksum_address(ins["base_asset_address"]), int(ins["base_asset_sub_id"]), e18(limit_price), e18(amount), e18(max_fee), SUB, direction == "buy"])
    n = nonce(); exp = int(time.time()) + 600
    h = digest(TRADE_MODULE, data, n, exp)
    return dict(subaccount_id=SUB, instrument_name=instrument, direction=direction, limit_price=str(limit_price), amount=str(amount), max_fee=str(max_fee),
                nonce=str(n), signer=KEY.address, signature=sign_hash(h), signature_expiry_sec=exp, order_type=order_type, time_in_force=tif,
                reduce_only=reduce_only), "0x" + h.hex()
def rfq_exec_params(rfq_id, quote_id, direction, legs, max_fee):
    """legs: priced legs exactly as quoted. Ask the exchange for the typed-data hash, cross-check locally, then sign it."""
    n = nonce(); exp = int(time.time()) + 3600
    p = dict(subaccount_id=SUB, rfq_id=rfq_id, quote_id=quote_id, direction=direction, legs=legs, max_fee=str(max_fee),
             nonce=str(n), signer=KEY.address, signature="0x" + "00" * 65, signature_expiry_sec=exp)
    dbg = call("public/execute_quote_debug", p, auth=False)
    # local reconstruction: taker data = (keccak(encoded maker legs), max_fee); legs signed from the maker's side
    enc_legs = bytes.fromhex(dbg["encoded_legs"][2:])
    data = abi_encode(["bytes32", "uint256"], [keccak(enc_legs), e18(max_fee)])
    h = digest(RFQ_MODULE, data, n, exp)
    assert "0x" + h.hex() == dbg["typed_data_hash"], f"hash mismatch: local {h.hex()} vs exchange {dbg['typed_data_hash']}"
    p["signature"] = sign_hash(h)
    return p, dbg
def margin_after(changes):
    """Explicit-portfolio margin (public/get_margin) after `changes` = {instrument: delta_amount} traded at mark.
    Perp size reductions realise (mark - entry) into USDC, so no phantom P&L (unlike the order previews)."""
    w = call("public/margin_watch", {"subaccount_id": SUB}, auth=False)
    pos, usdc = {}, 0.0
    for p in w.get("positions") or []:
        a = float(p["amount"]); mk = float(p["mark_price"])
        entry = (mk - float(p["mark_value"]) / a) if (p.get("instrument_type") == "perp" and a) else None
        pos[p["instrument_name"]] = [a, entry, mk, p.get("instrument_type")]
    col = {c["asset_name"]: float(c["amount"]) for c in w.get("collaterals") or []}
    for name, dq in changes.items():
        mk = float(call("public/get_ticker", {"instrument_name": name}, auth=False)["M"])
        a, entry, _, typ = pos.get(name, [0.0, mk if name.endswith("PERP") else None, mk, "perp" if name.endswith("PERP") else "option"])
        if name.endswith("PERP"):
            if a * dq < 0:
                closed = min(abs(dq), abs(a)); usdc += (closed if a > 0 else -closed) * (mk - entry)
                new = a + dq; entry = mk if abs(new) > abs(a) else entry
            else:
                new = a + dq; entry = (a * entry + dq * mk) / new if new else mk
        else:
            new = a + dq; usdc -= dq * mk
        pos[name] = [new, entry, mk, typ]
    col["USDC"] = col.get("USDC", 0.0) + usdc
    sp = [{"instrument_name": n, "amount": str(round(a, 10)), **({"entry_price": str(round(e, 8))} if e is not None and n.endswith("PERP") else {})}
          for n, (a, e, _, _) in pos.items() if abs(a) > 1e-12]
    cur = w.get("currency"); mkt = cur[0] if isinstance(cur, list) and cur else (cur or "ETH")
    r = call("public/get_margin", {"margin_type": w.get("margin_type") or "PM2", "market": mkt, "simulated_positions": sp,
                                   "simulated_collaterals": [{"asset_name": a, "amount": str(round(v, 10))} for a, v in col.items()]}, auth=False)
    return float(r["pre_initial_margin"]), float(r["pre_maintenance_margin"])
