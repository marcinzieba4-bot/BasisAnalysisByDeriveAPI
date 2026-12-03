#!/usr/bin/env python3
"""Btc-pm (subaccount 65813): close all ETH-20261225-1800-C via RFQ with best-execution checks, then buy ETH-PERP
(--perp-amount, default 30).

Self-contained: needs derive_trade.py next to it. Run from a location where Derive accepts trade requests. Needs env var DERIVE_67BF_API (the session key, never printed)
and: pip install requests eth-account eth-abi eth-utils
  python3 close_calls_buy_perp.py --perp-amount 30            # dry run: every check, no RFQ, no order
  python3 close_calls_buy_perp.py --live --perp-amount 30     # executes when the checks pass
Rules
  calls: RFQ "sell N" executed with direction "buy" (= do the leg as written; verified by margin preview: cash in, IM up).
         Accept the best quote only if price >= max(book bid if it can take the whole size, mark - 2%); taker protection on.
         No acceptable quote within --wait seconds -> cancel the RFQ and stop (or sell on the book with --book-fallback,
         only if the book bid itself passes the same floor).
  perp:  only after the calls are fully closed, and only if Derive's margin engine (public/get_margin on the explicit
         portfolio) keeps initial margin >= 0 after the buy. The order previews misprice perp reductions, so they are only logged.
         RFQ "buy N"; accept if price <= min(book estimate for N, mark + 0.15%); else IOC limit on the book at that cap.
"""
import argparse, sys, time, json
from decimal import Decimal, ROUND_DOWN, ROUND_UP
import derive_trade as dt
CALL, PERP = "ETH-20261225-1800-C", "ETH-PERP"
ap = argparse.ArgumentParser()
ap.add_argument("--live", action="store_true"); ap.add_argument("--book-fallback", action="store_true")
ap.add_argument("--perp-amount", default="30"); ap.add_argument("--wait", type=int, default=120)
ap.add_argument("--call-floor-pct", type=float, default=0.02); ap.add_argument("--perp-cap-pct", type=float, default=0.0015)
A = ap.parse_args()
LIVE = A.live
def log(*a): print(time.strftime("%H:%M:%S"), *a, flush=True)
def pos(name):
    sa = dt.call("private/get_subaccount", {"subaccount_id": dt.SUB})
    return Decimal(next((p["amount"] for p in sa["positions"] if p["instrument_name"] == name), "0")), sa
def ticker(n): return dt.call("public/get_ticker", {"instrument_name": n}, auth=False)
def preview(leg, direction):
    return dt.call("private/rfq_get_best_quote", {"subaccount_id": dt.SUB, "legs": [leg], "direction": direction})
def rfq_fill(leg, accept, label):
    """Send an RFQ, wait for an acceptable quote, execute it as written (direction 'buy'). Returns filled amount and price."""
    pv = preview(leg, "buy")
    log(f"{label}: preview as written -> IM {float(pv['pre_initial_margin']):,.0f} -> {float(pv['post_initial_margin']):,.0f}, cost est {pv.get('estimated_total_cost')}")
    if not LIVE:
        log(f"{label}: DRY RUN - no RFQ sent"); return Decimal(0), None
    rfq = dt.call("private/send_rfq", {"subaccount_id": dt.SUB, "legs": [leg], "label": label})
    rid = rfq["rfq_id"]; log(f"{label}: RFQ {rid} sent")
    t_end = time.time() + A.wait; best = None
    try:
        while time.time() < t_end:
            time.sleep(3)
            qs = dt.call("private/poll_quotes", {"subaccount_id": dt.SUB, "rfq_id": rid}).get("quotes", [])
            live = [q for q in qs if q.get("status") == "open"]
            for q in live:
                px = Decimal(q["legs"][0]["price"])
                ok, why = accept(px)
                log(f"{label}: quote {q['quote_id'][:8]} price {px} -> {'ACCEPTABLE' if ok else 'reject: ' + why}")
                if ok and (best is None or (leg["direction"] == "sell" and px > Decimal(best['legs'][0]['price'])) or (leg["direction"] == "buy" and px < Decimal(best['legs'][0]['price']))):
                    best = q
            if best: break
        if not best:
            log(f"{label}: no acceptable quote in {A.wait}s"); return Decimal(0), None
        bq = preview(leg, "buy")
        max_fee = Decimal(str(bq.get("suggested_max_fee") or "50")) * Decimal("1.2")
        p, dbg = dt.rfq_exec_params(rid, best["quote_id"], "buy", best["legs"], max_fee.quantize(Decimal("0.01"), ROUND_UP))
        p["enable_taker_protection"] = True
        r = dt.call("private/execute_quote", p)
        log(f"{label}: EXECUTED quote {best['quote_id'][:8]} at {best['legs'][0]['price']} -> {json.dumps({k: r.get(k) for k in ('status', 'fill_pct', 'fee')})}")
        return Decimal(leg["amount"]) * Decimal(str(r.get("fill_pct") or "1")), Decimal(best["legs"][0]["price"])
    finally:
        try: dt.call("private/cancel_rfq", {"subaccount_id": dt.SUB, "rfq_id": rid}); log(f"{label}: RFQ closed")
        except Exception as e: log(f"{label}: RFQ cancel note: {str(e)[:120]}")
def book_order(name, direction, amount, limit):
    p, _ = dt.order_params(name, direction, str(amount), str(limit), "20", tif="ioc")
    if not LIVE: log(f"DRY RUN - would send IOC {direction} {amount} {name} @ {limit}"); return
    r = dt.call("private/order", p); o = r.get("order", r)
    log(f"book {direction} {amount} {name} @ {limit}: status {o.get('order_status')}, filled {o.get('filled_amount')} avg {o.get('average_price')}")
# ---------------- 1. calls ----------------
n_calls, sa = pos(CALL)
log(f"Btc-pm {dt.SUB}: {CALL} {n_calls}, ETH-PERP {pos(PERP)[0]}, IM-excess {float(sa['initial_margin']):,.0f}, MM-excess {float(sa['maintenance_margin']):,.0f}, mode {'LIVE' if LIVE else 'DRY'}")
if n_calls <= 0: log("no long 1800 calls to close - stopping"); sys.exit(0)
t = ticker(CALL); mark, bid, bid_sz = Decimal(t["M"]), Decimal(t["b"] or "0"), Decimal(t["B"] or "0")
floor = mark * Decimal(1 - A.call_floor_pct)
book_floor = bid if bid_sz >= n_calls else Decimal(0)
need = max(floor, book_floor).quantize(Decimal("0.1"), ROUND_UP)
log(f"calls: mark {mark} bid {bid} x{bid_sz} ask {t['a']} -> minimum acceptable price {need}")
sold, px = rfq_fill({"instrument_name": CALL, "amount": str(n_calls), "direction": "sell"},
                    lambda p: (p >= need, f"below {need}"), "close-1800C")
left, _ = pos(CALL)
if left > 0 and A.book_fallback:
    t = ticker(CALL); bid = Decimal(t["b"] or "0"); fl = Decimal(t["M"]) * Decimal(1 - A.call_floor_pct)
    if bid >= fl: book_order(CALL, "sell", left, bid)
    else: log(f"book bid {bid} below floor {fl:.2f} - not selling on the book")
left, _ = pos(CALL)
if LIVE and left > 0:
    log(f"{left} calls still open - NOT buying perp. Stop."); sys.exit(1)
# ---------------- 2. perp ----------------
amt = Decimal(A.perp_amount)
tp = ticker(PERP); mp = Decimal(tp["M"]); cap = (mp * Decimal(1 + A.perp_cap_pct)).quantize(Decimal("0.01"), ROUND_DOWN)
pp, _ = dt.order_params(PERP, "buy", str(amt), str(cap), "20")
oq = dt.call("public/order_quote", pp, auth=False)
est = Decimal(oq.get("estimated_fill_price") or cap)
changes = {PERP: float(amt)} if LIVE else {CALL: -float(n_calls), PERP: float(amt)}   # dry run: assume the calls were closed
im_after, mm_after = dt.margin_after(changes)
log(f"perp: mark {mp} bid {tp['b']} ask {tp['a']} -> cap {cap}; book estimate for {amt}: {est}; margin engine after the buy: IM {im_after:,.0f}, MM {mm_after:,.0f} "
    f"(order preview says {float(oq.get('post_initial_margin') or 0):,.0f} - ignored, it misprices perp reductions)")
if im_after < 0:
    log("initial margin would be negative after the perp buy - NOT buying. Stop."); sys.exit(1)
limit = min(cap, max(est, Decimal(tp["a"])))
got, ppx = rfq_fill({"instrument_name": PERP, "amount": str(amt), "direction": "buy"}, lambda p: (p <= limit, f"above {limit}"), "buy-perp")
if got < amt:
    book_order(PERP, "buy", (amt - got).quantize(Decimal("0.001")), cap)
c, sa = pos(CALL); pperp, _ = pos(PERP)
log(f"DONE. {CALL} {c}, ETH-PERP {pperp}, IM-excess {float(sa['initial_margin']):,.0f}, MM-excess {float(sa['maintenance_margin']):,.0f}")
