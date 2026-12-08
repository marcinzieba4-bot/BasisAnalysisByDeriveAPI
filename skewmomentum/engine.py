"""Skew Momentum - hourly backtest engine with a trade log, open positions and Derive PM2 maintenance margin.

Two sleeves on one USDC account (ETH options + ETH perp):

LADDER (weekly, 4 tranches on rolling 28-day slots; a new tranche every Friday 08:00 UTC)
  - sell a 28-day put 20% below spot;  hedge 0.75 x its delta with a short perp, rebalanced daily 08:00 UTC
  - stop: buy it back if ETH falls 8% below the tranche's entry (only with >= 7 days left);
    re-sell a fresh 20% put (same expiry) at a weekly check, only after an up week
  - buy an ATM put (1/6 of the short-put size): sold back if ETH rises 10% above entry, re-bought weekly
  - buy a call 10% above spot (1/6 of the short-put size), held to expiry
  - size: base notional x min(1.5, 65% / (0.955 x DVOL))
MONTHLY 3c (Deribit monthly expiry, last Friday 08:00 UTC)
  - ETH up over the last expiry-to-expiry month -> sell the one-month ATM put (no hedge)
  - ETH down -> sell the one-month ATM call, buy the call 10% above spot (same size), and hold a long perp of the
    same size while ETH is above last month's high (closed below last month's low, re-entered on each new break)
  - size: base notional x min(1.5, 65% / ATM implied vol at the roll)

Pricing: ladder options from DVOL x today's Derive smile, rescaled to real Deribit trades (20% put = 1.096 x DVOL,
20% call = 0.989 x DVOL, ATM = 0.955 x DVOL), +-1 vol point per trade, 0.03% fee capped at 12.5% of premium, perp 0.05%.
3c options at the real Deribit implied vol traded at each roll (ATM; 10% call fitted from real trades), 1% slippage,
the same fee. Real hourly funding on every perp. Settlement at the 08:00 UTC hourly price."""
import datetime as dt
import math
from pathlib import Path

import numpy as np
import pandas as pd

import liquidation_check as lc

DATA = Path(__file__).parent / "data"
CFG = dict(equity=150_000.0, ladder_notional=432_000.0, monthly_notional=262_000.0, vol_target=0.65, size_cap=1.5,
           otm_put=0.20, stop=0.92, hedge=0.75, atm_put_frac=1 / 6, call_frac=1 / 6, call_otm=0.10, atm_put_stop=1.10,
           spread=0.01, opt_fee=0.0003, perp_fee=0.0005, slip3c=0.01, perp_fee3c=0.001)
# Derive Dec-26 smile on 28-Nov-2026, IV / ATM IV by log(K/F) (from ETHStraddlePlusWing/model/backtest.py)
SMILE = [(-0.320, 83.8 / 62.6), (-0.239, 77.0 / 62.6), (-0.165, 71.4 / 62.6), (-0.097, 67.0 / 62.6), (-0.032, 63.7 / 62.6), (0.0, 1.0),
         (0.029, 61.7 / 62.6), (0.058, 61.1 / 62.6), (0.086, 60.8 / 62.6), (0.113, 60.8 / 62.6), (0.140, 60.9 / 62.6), (0.191, 61.9 / 62.6),
         (0.240, 63.4 / 62.6), (0.286, 65.5 / 62.6)]


def smile_ratio(k):
    if k <= SMILE[0][0]:
        return SMILE[0][1]
    if k >= SMILE[-1][0]:
        return SMILE[-1][1]
    for (k0, v0), (k1, v1) in zip(SMILE, SMILE[1:]):
        if k0 <= k <= k1:
            return v0 + (v1 - v0) * (k - k0) / (k1 - k0)


SP = 1.096 / (0.955 * smile_ratio(math.log(0.8)))
SC = 0.989 / (0.955 * smile_ratio(math.log(1.2)))


def ivf(S, K, dv):
    k = math.log(K / S)
    sc = 1 + (SP - 1) * min(k / math.log(0.8), 1.5) if k < 0 else 1 + (SC - 1) * min(k / math.log(1.2), 1.5)
    return max(dv * 0.955 * smile_ratio(k) * sc, 0.05)


def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs(S, K, T, v, cp):
    if T <= 1e-9:
        return (max(K - S, 0.0), (-1.0 if S < K else 0.0)) if cp == "P" else (max(S - K, 0.0), (1.0 if S > K else 0.0))
    sd = v * math.sqrt(T)
    d1 = (math.log(S / K) + 0.5 * sd * sd) / sd
    d2 = d1 - sd
    if cp == "P":
        return K * ncdf(-d2) - S * ncdf(-d1), ncdf(d1) - 1
    return S * ncdf(d1) - K * ncdf(d2), ncdf(d1)


def label(expiry, K, cp):
    return f"ETH-{expiry:%Y%m%d}-{int(round(K / 50) * 50)}-{cp}"


# ---------------------------------------------------------------- data
def load():
    eth = pd.read_csv(DATA / "eth_hourly.csv", parse_dates=["time"]).set_index("time").tz_localize(None) if False else \
        pd.read_csv(DATA / "eth_hourly.csv", parse_dates=["time"]).set_index("time")
    eth.index = eth.index.tz_convert(None)
    dv = pd.read_csv(DATA / "dvol_hourly.csv", parse_dates=["time"]).set_index("time")["close"]
    dv.index = dv.index.tz_convert(None)
    fu = pd.read_csv(DATA / "funding_hourly.csv", parse_dates=["time"]).set_index("time")["interest_1h"]
    fu.index = fu.index.tz_convert(None) - pd.Timedelta(hours=1)  # stamped at the end of the hour it covers
    eth["dvol"] = dv.reindex(eth.index).ffill() / 100
    eth["funding"] = fu.reindex(eth.index).fillna(0.0)
    q = pd.read_csv(DATA / "atm_quotes.csv", parse_dates=["sell_date", "expiry"]).sort_values("sell_date").reset_index(drop=True)
    tr = pd.read_csv(DATA / "otmcall_trades.csv", parse_dates=["sell_date"])
    sched = {}
    for i in range(1, len(q)):
        r, p = q.iloc[i], q.iloc[i - 1]
        t0, t1 = r.sell_date + pd.Timedelta(hours=8), r.expiry + pd.Timedelta(hours=8)
        win = eth.loc[(eth.index >= p.sell_date + pd.Timedelta(hours=8)) & (eth.index < t0)]
        iv10 = _fit_iv(tr[tr.sell_date == r.sell_date], 1.10)
        sched[t0.to_pydatetime()] = dict(t1=t1.to_pydatetime(), up=r.spot >= p.spot, iv=r.iv_median / 100, iv10=iv10 or r.iv_median / 100,
                                         lo=float(win.low.min()), hi=float(win.high.max()), prev_spot=float(p.spot), spot=float(r.spot),
                                         next_roll=t1.to_pydatetime())
    return eth, sched, q


def _fit_iv(g, m):
    if len(g) < 3:
        return None
    g = g.assign(m=g.strike / g["index"])
    by = g.groupby("strike").apply(lambda x: pd.Series({"m": np.average(x.m, weights=x.amount), "iv": np.average(x.iv, weights=x.amount)}), include_groups=False)
    if len(by) < 2:
        return None
    cf = np.polyfit(by.m, by.iv, 2 if len(by) >= 4 else 1)
    return float(np.polyval(cf, min(max(m, by.m.min() - 0.02), by.m.max() + 0.02))) / 100


# ---------------------------------------------------------------- engine
def run(start="2021-11-26 08:00", end=None, cfg=CFG):
    eth, sched, q = load()
    e = eth.loc[start:end] if end else eth.loc[start:]
    times = list(e.index.to_pydatetime())
    S, DV, FU = list(e.close.astype(float)), list(e.dvol.astype(float)), list(e.funding.astype(float))
    idx = {t: i for i, t in enumerate(times)}
    E0, sp, fe, pf = cfg["equity"], cfg["spread"], cfg["opt_fee"], cfg["perp_fee"]
    tranche_notional = cfg["ladder_notional"] / 4
    sides = {
        "short put": dict(legs=[(1 - cfg["otm_put"], "P", -1.0)], hedge=cfg["hedge"], stop=lambda s, s0: s <= cfg["stop"] * s0, min_days=7,
                          entry=lambda first, up: True if first else up, why_stop="stop: ETH -8% from entry", why_re="re-sell after up week"),
        "atm put": dict(legs=[(1.0, "P", cfg["atm_put_frac"])], hedge=0.0, stop=lambda s, s0: s >= cfg["atm_put_stop"] * s0, min_days=2,
                        entry=lambda first, up: True, why_stop="sold back: ETH +10% from entry", why_re="weekly re-buy"),
        "10% call": dict(legs=[(1 + cfg["call_otm"], "C", cfg["call_frac"])], hedge=0.0, stop=lambda s, s0: False, min_days=2,
                         entry=lambda first, up: True, why_stop="", why_re="weekly re-buy"),
    }
    names = list(sides)
    t_start = times[0]
    while t_start.weekday() != 4:
        t_start += dt.timedelta(days=1)
    t_start = t_start.replace(hour=8)
    trn = [{n: dict(pos=None, flat=None) for n in names} | {"slot0": t_start + dt.timedelta(days=7 * k)} for k in range(4)]
    hedge = {(k, n): 0.0 for k in range(4) for n in names}
    hpnl = {(k, n): 0.0 for k in range(4) for n in names}       # running hedge P&L per ladder position (incl. fees, funding)
    cashL = perpL = 0.0
    cash3 = perp3 = 0.0
    h3 = 0.0
    m3 = None
    prev = S[0]
    trades, closed, rows = [], [], []
    pid = [0]

    def log(t, sleeve, action, instr, qty, px, fee, why, spot):
        trades.append(dict(time=t, sleeve=sleeve, action=action, instrument=instr, qty=abs(qty), price=px, fee=fee, reason=why, eth=spot))

    def trade_legs(legs, s, T, dvv, sign, t, sleeve, why, expiry):
        cf = 0.0
        for K, qq, cp in legs:
            dq = sign * qq
            px = bs(s, K, T, max(ivf(s, K, dvv) + (sp if dq > 0 else -sp), 0.05), cp)[0]
            fee = abs(dq) * min(fe * s, 0.125 * px)
            cf += -dq * px - fee
            log(t, sleeve, "Buy" if dq > 0 else "Sell", label(expiry, K, cp), dq, px, fee, why, s)
        return cf

    for i, t in enumerate(times):
        s, dv = S[i], DV[i]
        for key, hq in hedge.items():
            if hq:
                d = hq * (s - prev) - hq * prev * FU[i]
                perpL += d
                hpnl[key] += d
        perp3 += h3 * (s - prev) - h3 * prev * FU[i]
        prev = s
        j = idx.get(t - dt.timedelta(days=7))
        up = j is not None and S[j] < s
        # ---------------- ladder
        for k, x in enumerate(trn):
            if t < x["slot0"]:
                continue
            while t >= x["slot0"] + dt.timedelta(days=28):           # slot end: settle at intrinsic
                for n in names:
                    p = x[n]["pos"]
                    if p:
                        cf = 0.0
                        for K, qq, cp in p["legs"]:
                            val = bs(s, K, 0, 0.5, cp)[0]
                            cf += qq * val
                            log(t, f"Ladder T{k + 1}", "Expiry", label(p["exp"], K, cp), qq, val, 0.0, "settled at 08:00 UTC", s)
                        cashL += cf
                        fee = abs(hedge[(k, n)]) * s * pf
                        cashL -= fee
                        hpnl[(k, n)] -= fee
                        _close(closed, p, t, s, cf, hpnl[(k, n)], "expiry")
                        x[n]["pos"] = None
                    elif hedge[(k, n)]:
                        cashL -= abs(hedge[(k, n)]) * s * pf
                    x[n]["flat"] = None
                    hedge[(k, n)] = 0.0
                    hpnl[(k, n)] = 0.0
                x["slot0"] += dt.timedelta(days=28)
            exp = x["slot0"] + dt.timedelta(days=28)
            T = (exp - t).total_seconds() / 86400 / 365
            for n in names:
                cfgn, y = sides[n], x[n]

                def open_(why):
                    nonlocal cashL
                    scale = min(cfg["size_cap"], cfg["vol_target"] / (0.955 * dv))
                    legs = [(s * m, w * tranche_notional / s * scale, cp) for m, cp, w in cfgn["legs"]]
                    cf = trade_legs(legs, s, T, dv, +1, t, f"Ladder T{k + 1}", why, exp)
                    cashL += cf
                    pid[0] += 1
                    return dict(id=pid[0], sleeve=f"Ladder T{k + 1}", side=n, S0=s, legs=legs, exp=exp, opened=t, open_cf=cf, scale=scale)

                if t == x["slot0"] and y["pos"] is None and cfgn["entry"](True, up):
                    y["pos"] = open_("new tranche")
                p = y["pos"]
                if p and T * 365 >= cfgn["min_days"] and cfgn["stop"](s, p["S0"]):
                    cf = trade_legs(p["legs"], s, T, dv, -1, t, f"Ladder T{k + 1}", cfgn["why_stop"], exp)
                    cashL += cf
                    fee = abs(hedge[(k, n)]) * s * pf
                    cashL -= fee
                    hpnl[(k, n)] -= fee
                    _close(closed, p, t, s, cf, hpnl[(k, n)], cfgn["why_stop"])
                    hedge[(k, n)] = 0.0
                    hpnl[(k, n)] = 0.0
                    y["pos"] = None
                    y["flat"] = t
                elif p is None and y["flat"] is not None and T * 365 >= 7 and (t - y["flat"]).total_seconds() % (7 * 86400) == 0 and cfgn["entry"](False, up):
                    y["pos"] = open_(cfgn["why_re"])
                    y["flat"] = None
                elif p is None and y["flat"] is None and t == x["slot0"]:
                    y["flat"] = t
                p = y["pos"]
                if p and cfgn["hedge"] and t.hour == 8:
                    dlt = sum(qq * bs(s, K, T, ivf(s, K, dv), cp)[1] for K, qq, cp in p["legs"])
                    tgt = -cfgn["hedge"] * dlt
                    fee = abs(tgt - hedge[(k, n)]) * s * pf
                    cashL -= fee
                    hpnl[(k, n)] -= fee
                    hedge[(k, n)] = tgt
        # ---------------- monthly 3c
        if m3 and t >= m3["t1"]:
            cf = 0.0
            for K, qq, cp, _ in m3["legs"]:
                val = bs(s, K, 0, 0.5, cp)[0]
                cf += qq * val
                log(t, "Monthly 3c", "Expiry", label(m3["t1"], K, cp), qq, val, 0.0, "settled at 08:00 UTC", s)
            cash3 += cf
            if h3:
                fee = abs(h3) * s * cfg["perp_fee3c"]
                cash3 -= fee
                m3["hedge_pnl"] -= fee
                log(t, "Monthly 3c", "Sell", "ETH-PERP", h3, s, fee, "breakout hedge closed at expiry", s)
            m3["hedge_pnl"] += 0.0
            _close(closed, m3, t, s, cf, m3["hedge_pnl"], "expiry")
            h3 = 0.0
            m3 = None
        if t in sched:
            sc = sched[t]
            u = cfg["monthly_notional"] / s * min(cfg["size_cap"], cfg["vol_target"] / sc["iv"])
            T = (sc["t1"] - t).total_seconds() / 86400 / 365
            legs = [(s, -u, "P", sc["iv"])] if sc["up"] else [(s, -u, "C", sc["iv"]), (s * (1 + cfg["call_otm"]), u, "C", sc["iv10"])]
            cf = 0.0
            for K, qq, cp, v in legs:
                px = bs(s, K, T, v, cp)[0]
                fill = px * (1 - cfg["slip3c"] if qq < 0 else 1 + cfg["slip3c"])
                fee = abs(qq) * min(fe * s, 0.125 * px)
                cf += -qq * fill - fee
                log(t, "Monthly 3c", "Buy" if qq > 0 else "Sell", label(sc["t1"], K, cp), qq, fill, fee,
                    ("last month up: sell ATM put" if sc["up"] else ("last month down: sell ATM call" if qq < 0 else "upside wing")), s)
            cash3 += cf
            pid[0] += 1
            m3 = dict(id=pid[0], sleeve="Monthly 3c", side="ATM put" if sc["up"] else "ATM call + 10% call", S0=s, t1=sc["t1"], exp=sc["t1"],
                      legs=[(K, qq, cp, v / max(dv, 0.05)) for K, qq, cp, v in legs], call=not sc["up"], lo=sc["lo"], hi=sc["hi"], u=u,
                      opened=t, open_cf=cf, hedge_pnl=0.0, scale=u * s / cfg["monthly_notional"], iv=sc["iv"])
        elif m3 and m3["call"]:
            if h3 == 0 and s >= m3["hi"]:
                h3 = m3["u"]
                fee = m3["u"] * s * cfg["perp_fee3c"]
                cash3 -= fee
                m3["hedge_pnl"] -= fee
                log(t, "Monthly 3c", "Buy", "ETH-PERP", h3, s, fee, f"breakout hedge: ETH above last month's high {m3['hi']:,.0f}", s)
            elif h3 > 0 and s <= m3["lo"]:
                fee = h3 * s * cfg["perp_fee3c"]
                cash3 -= fee
                m3["hedge_pnl"] -= fee
                log(t, "Monthly 3c", "Sell", "ETH-PERP", h3, s, fee, f"breakout hedge off: ETH below last month's low {m3['lo']:,.0f}", s)
                h3 = 0.0
        if m3 is not None and h3:
            m3["hedge_pnl"] += h3 * 0.0
        # ---------------- mark to market and margin
        st = lc.State(now_s=t.replace(tzinfo=dt.timezone.utc).timestamp(), spot={"ETH": s}, fwd={}, df={},
                      perps={"ETH-PERP": ["ETH", sum(hedge.values()) + h3, s]}, opts=[], coll={}, mtm=0.0, rc_ccys=set())
        mtmL = mtm3 = 0.0
        for k, x in enumerate(trn):
            for n in names:
                p = x[n]["pos"]
                if not p:
                    continue
                ee = p["exp"].replace(tzinfo=dt.timezone.utc).timestamp()
                T = max((ee - st.now_s) / 86400 / 365, 0.0)
                st.fwd[("ETH", ee)] = s
                st.df[("ETH", ee)] = 1.0
                for K, qq, cp in p["legs"]:
                    v = ivf(s, K, dv)
                    mtmL += qq * bs(s, K, T, v, cp)[0]
                    st.opts.append(lc.Opt(f"L{k}{K:.0f}{cp}", "ETH", ee, K, cp, qq, v))
        if m3:
            ee = m3["t1"].replace(tzinfo=dt.timezone.utc).timestamp()
            T = max((ee - st.now_s) / 86400 / 365, 0.0)
            st.fwd[("ETH", ee)] = s
            st.df[("ETH", ee)] = 1.0
            for K, qq, cp, ratio in m3["legs"]:
                v = max(ratio * dv, 0.05)
                mtm3 += qq * bs(s, K, T, v, cp)[0]
                st.opts.append(lc.Opt(f"M{K:.0f}{cp}", "ETH", ee, K, cp, qq, v))
        req = -lc.mm_breakdown(st)["mm"] if (st.opts or abs(st.perps["ETH-PERP"][1]) > 1e-9) else 0.0
        rows.append((t, s, dv, cashL + perpL + mtmL, cash3 + perp3 + mtm3, req, sum(hedge.values()), h3))
    path = pd.DataFrame(rows, columns=["t", "S", "dvol", "pL", "p3", "mm_req", "ladder_hedge", "monthly_hedge"]).set_index("t")
    path["pnl"] = path.pL + path.p3
    # open positions at the end, marked
    t, s, dv = times[-1], S[-1], DV[-1]
    open_pos = []
    for k, x in enumerate(trn):
        exp = x["slot0"] + dt.timedelta(days=28)
        for n in names:
            p = x[n]["pos"]
            T = max((exp - t).total_seconds() / 86400 / 365, 0.0)
            if p:
                mark = sum(qq * bs(s, K, T, ivf(s, K, dv), cp)[0] for K, qq, cp in p["legs"])
                open_pos.append(dict(p, mark_value=mark, hedge=hedge[(k, n)], hedge_pnl=hpnl[(k, n)], slot_expiry=exp, flat_since=None))
            else:
                open_pos.append(dict(sleeve=f"Ladder T{k + 1}", side=n, flat_since=x[n]["flat"], slot_expiry=exp, legs=[], S0=None))
    if m3:
        T = max((m3["t1"] - t).total_seconds() / 86400 / 365, 0.0)
        mark = sum(qq * bs(s, K, T, max(r * dv, 0.05), cp)[0] for K, qq, cp, r in m3["legs"])
        open_pos.append(dict(m3, mark_value=mark, hedge=h3, flat_since=None))
    return dict(path=path, trades=pd.DataFrame(trades), closed=pd.DataFrame(closed), open=open_pos, sched=sched, quotes=q, cfg=cfg,
                last=dict(t=t, eth=s, dvol=dv))


def _close(closed, p, t, s, close_cf, hedge_pnl, why):
    closed.append(dict(id=p["id"], sleeve=p["sleeve"], side=p["side"], opened=p["opened"], closed=t, entry_eth=p["S0"], exit_eth=s,
                       legs=" / ".join(f"{'+' if qq > 0 else '-'}{abs(qq):.2f} {label(p['exp'], K, cp)}" for K, qq, cp, *_ in p["legs"]),
                       option_pnl=p["open_cf"] + close_cf, hedge_pnl=hedge_pnl, pnl=p["open_cf"] + close_cf + hedge_pnl, exit=why))


if __name__ == "__main__":
    import sys
    end = sys.argv[1] if len(sys.argv) > 1 else None
    r = run(end=end)
    p = r["path"]
    me = p.pnl.resample("ME").last()
    mon = me.diff()
    mon.iloc[0] = me.iloc[0]
    eq = r["cfg"]["equity"] + p.pnl
    print(f"{p.index[0]} -> {p.index[-1]}: avg month {mon.mean():+,.0f}, worst {mon.min():+,.0f}, max DD {(eq - eq.cummax()).min():+,.0f}, "
          f"trades {len(r['trades'])}, closed positions {len(r['closed'])}")
