"""Build the Skew Momentum pages for zembihf.xyz from the engine run.

Writes site/SkewMomentum.html (full report), site/SkewMomentum_status.html (what is on now),
site/data/skewmomentum.json (headline stats), site/data/skewmomentum_status.json (signals + performance)
and site/data/skewmomentum_trades.csv (every simulated trade)."""
import datetime as dt
import html
import json
import math
import urllib.request
from pathlib import Path

import numpy as np
import pandas as pd

import engine

ROOT = Path(__file__).parent
SITE = ROOT / "site"
(SITE / "data").mkdir(parents=True, exist_ok=True)
STYLE = (ROOT / "site_style.css").read_text()
NAME = "Skew Momentum"
SUB = "Short ETH downside skew · long upside wings · monthly momentum"


def money(v, sign=True):
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "–"
    s = ("+" if v >= 0 else "−") if sign else ("" if v >= 0 else "−")
    a = abs(v)
    return f"{s}${a / 1000:,.1f}k" if a >= 10_000 else f"{s}${a:,.0f}"


def pct(v, d=1, sign=True):
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "–"
    return (("+" if v >= 0 else "−") if sign else ("" if v >= 0 else "−")) + f"{abs(v):.{d}f}%"


def cls(v):
    return "pos" if v > 0 else ("neg" if v < 0 else "")


def esc(s):
    return html.escape(str(s))


def page(title, nav_cur, body, desc):
    tabs = (f'<a href="/Strategies/SkewMomentum/"{" class=\"cur\"" if nav_cur == "full" else ""}>Full report</a>'
            f'<a href="/Strategies/SkewMomentum/status/"{" class=\"cur\"" if nav_cur == "status" else ""}>What is on now</a>')
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{esc(title)} — ZembiHF</title><meta name="description" content="{esc(desc)}">'
            '<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;600;700&family=IBM+Plex+Mono:wght@400;500&display=swap">'
            '<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"></script>'
            f'{STYLE}</head><body><div class="wrap"><div class="eyebrow"><a href="/">ZembiHF</a> · <a href="/strategies/">Strategies</a> · Crypto · {NAME}</div>'
            f'<div class="tabs">{tabs}</div>{body}</div><script src="/strategy-desk.js" defer></script></body></html>')


# ======================================================================== run + statistics
R = engine.run()
cfg, P, T, C = R["cfg"], R["path"], R["trades"], R["closed"]
E0 = cfg["equity"]
LAST = R["last"]
asof = LAST["t"]
eq = E0 + P.pnl
daily = eq.resample("D").last().dropna()
mon_eq = eq.resample("ME").last()
mon = mon_eq.diff()
mon.iloc[0] = mon_eq.iloc[0] - E0
monL = P.pL.resample("ME").last().diff()
monL.iloc[0] = P.pL.resample("ME").last().iloc[0]
mon3 = P.p3.resample("ME").last().diff()
mon3.iloc[0] = P.p3.resample("ME").last().iloc[0]
eth_m = P.S.resample("ME").last()
eth_ret = eth_m.pct_change()
eth_ret.iloc[0] = eth_m.iloc[0] / P.S.iloc[0] - 1
full_months = mon.iloc[1:-1] if asof.day < 28 else mon.iloc[1:]      # for statistics: drop the partial first/last month
peak = eq.cummax()
ddser = eq - peak
t_tr = ddser.idxmin()
t_pk = eq.loc[:t_tr].idxmax()
rec = eq.loc[t_tr:][eq.loc[t_tr:] >= peak.loc[t_tr]]
t_rec = rec.index[0] if len(rec) else None
years = (P.index[-1] - P.index[0]).days / 365.25
ann = full_months.mean() * 12
under = (ddser < 0).astype(int)
runs = under.groupby((under != under.shift()).cumsum()).transform("size") * under
longest_under = int(runs.max() / 24)
dchg = daily.diff().dropna()
var95 = full_months.quantile(0.05)
cvar95 = full_months[full_months <= var95].mean()
streak = 0
cur = 0
for v in full_months:
    cur = cur + 1 if v < 0 else 0
    streak = max(streak, cur)
mm_cushion = eq - P.mm_req
# start-date test: largest multiple of these sizes at which no start month is liquidated
p_arr, m_arr = P.pnl.values, P.mm_req.values
starts = [P.index.get_loc(x) for x in P.index[P.index.is_month_start & (P.index.hour == 8)]]
safe_mult = min(E0 / max((m_arr[i:] - (p_arr[i:] - p_arr[i])).max(), 1e-9) for i in starts)


def drawdowns(series, n=5):
    out, pk, pk_t, in_dd, trough, trough_t = [], series.iloc[0], series.index[0], False, None, None
    for t, v in series.items():
        if v >= pk:
            if in_dd:
                out.append((pk_t, trough_t, t, trough - pk))
                in_dd = False
            pk, pk_t = v, t
        else:
            if not in_dd or v < trough:
                trough, trough_t = v, t
            in_dd = True
    if in_dd:
        out.append((pk_t, trough_t, None, trough - pk))
    return sorted(out, key=lambda x: x[3])[:n]


DDS = drawdowns(daily)
STATS = dict(start=str(P.index[0].date()), end=str(asof.date()), months=len(full_months), avg_month=full_months.mean(), median_month=full_months.median(),
             stdev_month=full_months.std(), best_month=full_months.max(), worst_month=full_months.min(), worst_month_when=full_months.idxmin().strftime("%b %Y"),
             win_rate=(full_months > 0).mean(), losing_streak=streak, annual=ann, annual_pct=ann / E0 * 100, max_dd=ddser.min(), max_dd_pct=ddser.min() / E0 * 100,
             dd_peak=str(t_pk.date()), dd_trough=str(t_tr.date()), dd_recovered=str(t_rec.date()) if t_rec is not None else None, longest_under_days=longest_under,
             worst_day=dchg.min(), worst_day_when=str(dchg.idxmin().date()), worst_week=daily.diff(7).min(), var95=var95, cvar95=cvar95,
             sharpe=full_months.mean() / full_months.std() * math.sqrt(12), sortino=full_months.mean() / math.sqrt((np.minimum(full_months, 0) ** 2).mean()) * math.sqrt(12),
             calmar=ann / -ddser.min(), peak_mm=P.mm_req.max(), avg_mm=P.mm_req.mean(), min_cushion=mm_cushion.min(), min_cushion_when=str(mm_cushion.idxmin().date()),
             safe_mult=safe_mult, total=eq.iloc[-1] - E0, ladder_total=P.pL.iloc[-1], monthly_total=P.p3.iloc[-1], n_trades=len(T), n_positions=len(C))
# period performance (calendar, % of the $150k account)
def period(since):
    base = eq.loc[:since - pd.Timedelta(hours=1)]
    b = base.iloc[-1] if len(base) else E0
    bl = P.pL.loc[:since - pd.Timedelta(hours=1)]
    b3 = P.p3.loc[:since - pd.Timedelta(hours=1)]
    return dict(total=(eq.iloc[-1] - b), ladder=P.pL.iloc[-1] - (bl.iloc[-1] if len(bl) else 0), monthly=P.p3.iloc[-1] - (b3.iloc[-1] if len(b3) else 0))


y0 = pd.Timestamp(asof.year, 1, 1)
q0 = pd.Timestamp(asof.year, 3 * ((asof.month - 1) // 3) + 1, 1)
m0 = pd.Timestamp(asof.year, asof.month, 1)
PERF = {"MTD": period(m0), "QTD": period(q0), "YTD": period(y0)}
for k in PERF:
    PERF[k]["pct"] = PERF[k]["total"] / E0 * 100
# by year
yr = pd.DataFrame({"total": mon.groupby(mon.index.year).sum(), "ladder": monL.groupby(monL.index.year).sum(), "monthly": mon3.groupby(mon3.index.year).sum(),
                   "eth": eth_m.groupby(eth_m.index.year).last() / pd.concat([pd.Series([P.S.iloc[0]], index=[eth_m.index[0]]), eth_m]).groupby(lambda d: d.year).first() - 1})
yr_dd = {y: (lambda s: (s - s.cummax()).min())(daily[daily.index.year == y]) for y in yr.index}
# by ETH move
bk = pd.DataFrame({"pnl": mon.iloc[1:], "ladder": monL.iloc[1:], "monthly": mon3.iloc[1:], "eth": eth_ret.iloc[1:]})
bk = bk.iloc[:-1] if asof.day < 28 else bk
bk["bucket"] = pd.cut(bk.eth, [-1, -0.15, -0.05, 0.05, 0.15, 10], labels=["ETH fell more than 15%", "−15% to −5%", "−5% to +5%", "+5% to +15%", "ETH rose more than 15%"])
BUCKETS = bk.groupby("bucket", observed=True).agg(months=("pnl", "size"), eth=("eth", "mean"), total=("pnl", "mean"), ladder=("ladder", "mean"),
                                                   monthly=("monthly", "mean"), positive=("pnl", lambda x: (x > 0).mean()))
top5 = bk.pnl.sort_values(ascending=False).head(5)

# ======================================================================== live indicators (status)
eth_now, dv_now = LAST["eth"], LAST["dvol"]
hist = P.S
wk_ago = hist.asof(asof - pd.Timedelta(days=7))
wk_chg = eth_now / wk_ago - 1
rv30 = np.log(hist.loc[asof - pd.Timedelta(days=30):]).diff().std() * math.sqrt(24 * 365)
ladder_mult = min(cfg["size_cap"], cfg["vol_target"] / (0.955 * dv_now))
sched = R["sched"]
cur_roll = max(t for t in sched if t <= asof)
CUR3 = sched[cur_roll]
next_roll = CUR3["t1"]
open_pos = R["open"]
skew = None
try:  # live Deribit marks for the next monthly expiry after the coming roll: 20% put and 10% call vs ATM
    exp_code = None
    req = urllib.request.urlopen("https://www.deribit.com/api/v2/public/get_book_summary_by_currency?currency=ETH&kind=option", timeout=30)
    rows = json.loads(req.read())["result"]
    by_exp = {}
    for r in rows:
        parts = r["instrument_name"].split("-")
        if len(parts) == 4 and r.get("mark_iv"):
            by_exp.setdefault(parts[1], []).append((float(parts[2]), parts[3], float(r["mark_iv"]), float(r.get("underlying_price") or eth_now)))
    def exp_date(c):
        return dt.datetime.strptime(c, "%d%b%y")
    target = min((c for c in by_exp if exp_date(c) >= next_roll + dt.timedelta(days=20)), key=exp_date)
    pts = by_exp[target]
    F = np.median([u for *_, u in pts])
    def iv_at(m, cp):
        c = sorted([(abs(k / F - m), iv) for k, kind, iv, _ in pts if kind == cp])
        return c[0][1] if c else None
    skew = dict(expiry=exp_date(target).strftime("%d %b %Y"), atm=iv_at(1.0, "C"), call10=iv_at(1.10, "C"), put20=iv_at(0.80, "P"))
except Exception as e:  # keep the page buildable offline
    print("skew fetch skipped:", str(e)[:80])


def tranche_rows():
    out = []
    for p in sorted([x for x in open_pos if x["sleeve"].startswith("Ladder")], key=lambda x: (x["sleeve"], x["side"])):
        if p.get("legs"):
            for K, qq, cp in p["legs"]:
                out.append(dict(sleeve=p["sleeve"], side=p["side"], instr=engine.label(p["exp"], K, cp), qty=qq, opened=p["opened"], entry=p["S0"],
                                mark=p.get("mark_value"), hedge=p.get("hedge", 0.0), exp=p["exp"]))
        else:
            out.append(dict(sleeve=p["sleeve"], side=p["side"], instr="— flat —", qty=0, opened=p.get("flat_since"), entry=None, mark=None, hedge=0.0, exp=p["slot_expiry"]))
    return out


TR = tranche_rows()
M3 = next((x for x in open_pos if x["sleeve"] == "Monthly 3c"), None)
# next Friday 08:00 UTC: which tranche rolls
nf = asof.replace(hour=8, minute=0) + dt.timedelta(days=(4 - asof.weekday()) % 7 or 7) if not (asof.weekday() == 4 and asof.hour < 8) else asof.replace(hour=8, minute=0)
rolling = sorted({r["sleeve"] for r in TR if r["exp"] <= nf + dt.timedelta(hours=1)})
stops = [(r["sleeve"], r["entry"] * cfg["stop"], r["instr"]) for r in TR if r["side"] == "short put" and r["entry"] and r["qty"] < 0]
sellbacks = [(r["sleeve"], r["entry"] * cfg["atm_put_stop"]) for r in TR if r["side"] == "atm put" and r["entry"]]
flat_sp = [r for r in TR if r["side"] == "short put" and r["instr"] == "— flat —"]

STATUS = dict(asof=asof.strftime("%Y-%m-%d %H:%M UTC"), eth=eth_now, dvol=dv_now, rv30=rv30, week_change=wk_chg, ladder_mult=ladder_mult,
              monthly=dict(roll=cur_roll.strftime("%Y-%m-%d"), next_roll=next_roll.strftime("%Y-%m-%d"), mode="put" if CUR3["up"] else "call",
                           roll_spot=CUR3["spot"], prev_spot=CUR3["prev_spot"], hi=CUR3["hi"], lo=CUR3["lo"], hedge_on=bool(M3 and M3.get("hedge")),
                           iv=CUR3["iv"], next_mode_if_now="put" if eth_now >= CUR3["spot"] else "call"),
              perf={k: dict(total=v["total"], pct=v["pct"], ladder=v["ladder"], monthly=v["monthly"]) for k, v in PERF.items()},
              skew=skew, next_friday=nf.strftime("%Y-%m-%d"), rolling=rolling)

# ======================================================================== shared fragments
def sig_text():
    open_sp = sum(1 for r in TR if r["side"] == "short put" and r["qty"] < 0)
    mode = "3c call month" if not CUR3["up"] else "3c put month"
    return (f"{open_sp}/4 put tranches on · {mode} (ETH {CUR3['spot'] / CUR3['prev_spot'] - 1:+.0%} last month) · breakout hedge "
            f"{'ON' if STATUS['monthly']['hedge_on'] else 'off'} · size ×{ladder_mult:.2f} (DVOL {dv_now * 100:.0f})")


# ======================================================================== full report page
def chart_data():
    d = daily.iloc[::1]
    return dict(labels=[x.strftime("%Y-%m-%d") for x in d.index], equity=[round(v, 0) for v in d.values],
                dd=[round(v, 0) for v in (d - d.cummax()).values], eth=[round(v, 1) for v in P.S.resample("D").last().reindex(d.index).values],
                ladder=[round(v, 0) for v in P.pL.resample("D").last().reindex(d.index).values], monthly=[round(v, 0) for v in P.p3.resample("D").last().reindex(d.index).values])


def heat_table():
    m = (mon / E0 * 100)
    yrs = sorted(set(m.index.year))
    h = '<div class="tscroll"><table class="heat"><thead><tr><th>Year</th>' + "".join(f"<th>{dt.date(2000, i, 1):%b}</th>" for i in range(1, 13)) + "<th>Year</th></tr></thead><tbody>"
    for y in yrs:
        row = f"<tr><td>{y}</td>"
        for mo in range(1, 13):
            v = m[(m.index.year == y) & (m.index.month == mo)]
            if len(v):
                x = v.iloc[0]
                a = min(abs(x) / 20, 1) * 0.55
                col = f"rgba(0,138,23,{a:.2f})" if x >= 0 else f"rgba(236,70,71,{a:.2f})"
                row += f'<td class="c" style="background:{col}">{x:+.1f}</td>'
            else:
                row += '<td class="c"></td>'
        tot = m[m.index.year == y].sum()
        row += f'<td><b class="{cls(tot)}">{tot:+.1f}%</b></td></tr>'
        h += row
    return h + "</tbody></table></div>"


def stats_table():
    s = STATS
    rows = [("Average month", money(s["avg_month"]), f"{s['avg_month'] / E0 * 100:+.1f}% of the account"),
            ("Median month", money(s["median_month"]), ""), ("Monthly standard deviation", money(s["stdev_month"], False), ""),
            ("Best / worst month", f"{money(s['best_month'])} / {money(s['worst_month'])}", f"worst: {s['worst_month_when']}"),
            ("Winning months", f"{s['win_rate']:.0%}", f"longest losing streak {s['losing_streak']} months"),
            ("Return per year", money(s["annual"]), f"{s['annual_pct']:+.0f}% of $150k (fixed size, not compounded)"),
            ("Largest drawdown", money(s["max_dd"]), f"{s['max_dd_pct']:.0f}% of $150k · peak {s['dd_peak']} → bottom {s['dd_trough']} → back {s['dd_recovered'] or 'not yet'}"),
            ("Longest time below a previous high", f"{s['longest_under_days']} days", ""),
            ("Worst day / worst 7 days", f"{money(s['worst_day'])} / {money(s['worst_week'])}", f"worst day {s['worst_day_when']}"),
            ("Monthly VaR 95% / CVaR 95%", f"{money(s['var95'])} / {money(s['cvar95'])}", "loss exceeded in 1 month of 20 / average of those months"),
            ("Sharpe / Sortino (monthly, annualised)", f"{s['sharpe']:.2f} / {s['sortino']:.2f}", ""),
            ("Return per year ÷ largest drawdown", f"{s['calmar']:.2f}", ""),
            ("Maintenance margin needed: peak / average", f"{money(s['peak_mm'], False)} / {money(s['avg_mm'], False)}", "Derive PM2, rebuilt hour by hour"),
            ("Smallest margin cushion", money(s["min_cushion"], False), f"on {s['min_cushion_when']}"),
            ("Size multiple that survived every start month", f"{s['safe_mult']:.2f}×", "the sizes here are 1×")]
    return '<div class="tscroll"><table><thead><tr><th>Statistic</th><th>Value</th><th>Note</th></tr></thead><tbody>' + "".join(
        f"<tr><td>{a}</td><td><b>{b}</b></td><td style=\"text-align:left;white-space:normal\">{c}</td></tr>" for a, b, c in rows) + "</tbody></table></div>"


def year_table():
    h = '<div class="tscroll"><table><thead><tr><th>Year</th><th>Total</th><th>% of $150k</th><th>Weekly ladder</th><th>Monthly 3c</th><th>Worst drawdown in year</th><th>ETH</th></tr></thead><tbody>'
    for y, r in yr.iterrows():
        part = f" (from {P.index[0]:%-d %b})" if y == P.index[0].year else (" (to date)" if y == asof.year else "")
        h += (f"<tr><td>{y}{part}</td><td><b class=\"{cls(r.total)}\">{money(r.total)}</b></td><td class=\"{cls(r.total)}\">{r.total / E0 * 100:+.0f}%</td>"
              f"<td class=\"{cls(r.ladder)}\">{money(r.ladder)}</td><td class=\"{cls(r.monthly)}\">{money(r.monthly)}</td><td class=\"neg\">{money(yr_dd[y])}</td><td>{r.eth:+.0%}</td></tr>")
    return h + "</tbody></table></div>"


def bucket_table():
    h = '<div class="tscroll"><table><thead><tr><th>ETH that month</th><th>Months</th><th>Avg ETH move</th><th>Avg month</th><th>Ladder</th><th>Monthly 3c</th><th>Months positive</th></tr></thead><tbody>'
    for b, r in BUCKETS.iterrows():
        h += (f"<tr><td>{b}</td><td>{r.months}</td><td>{r.eth:+.0%}</td><td><b class=\"{cls(r.total)}\">{money(r.total)}</b></td><td class=\"{cls(r.ladder)}\">{money(r.ladder)}</td>"
              f"<td class=\"{cls(r.monthly)}\">{money(r.monthly)}</td><td>{r.positive:.0%}</td></tr>")
    return h + "</tbody></table></div>"


def dd_table():
    h = '<div class="tscroll"><table><thead><tr><th>Previous high</th><th>Bottom</th><th>Back to high</th><th>Depth</th><th>Days</th></tr></thead><tbody>'
    for a, b, c, d in DDS:
        days = ((c or daily.index[-1]) - a).days
        h += f"<tr><td>{a:%d %b %Y}</td><td>{b:%d %b %Y}</td><td>{c.strftime('%d %b %Y') if c is not None else 'not yet'}</td><td class=\"neg\">{money(d)}</td><td>{days}</td></tr>"
    return h + "</tbody></table></div>"


def positions_table(df, limit=None, newest_first=True):
    d = df.sort_values("closed", ascending=not newest_first)
    if limit:
        d = d.head(limit)
    h = ('<div class="tscroll" style="max-height:520px;overflow-y:auto"><table><thead><tr><th>Opened</th><th>Closed</th><th>Sleeve</th><th>Position</th><th>ETH in → out</th>'
         '<th>Options P&amp;L</th><th>Hedge P&amp;L</th><th>Total</th><th>Exit</th></tr></thead><tbody>')
    for _, r in d.iterrows():
        h += (f"<tr><td>{r.opened:%Y-%m-%d}</td><td>{r.closed:%Y-%m-%d}</td><td>{esc(r.sleeve)}</td><td style=\"text-align:left\">{esc(r.legs)}</td>"
              f"<td>{r.entry_eth:,.0f} → {r.exit_eth:,.0f}</td><td class=\"{cls(r.option_pnl)}\">{money(r.option_pnl)}</td><td class=\"{cls(r.hedge_pnl)}\">{money(r.hedge_pnl)}</td>"
              f"<td><b class=\"{cls(r.pnl)}\">{money(r.pnl)}</b></td><td style=\"text-align:left\">{esc(r.exit)}</td></tr>")
    return h + "</tbody></table></div>"


def trades_table(df):
    h = ('<div class="tscroll" style="max-height:420px;overflow-y:auto"><table><thead><tr><th>Time (UTC)</th><th>Sleeve</th><th>Action</th><th>Instrument</th><th>Qty</th>'
         '<th>Price</th><th>ETH</th><th>Why</th></tr></thead><tbody>')
    for _, r in df.sort_values("time", ascending=False).iterrows():
        h += (f"<tr><td>{r.time:%Y-%m-%d %H:%M}</td><td>{esc(r.sleeve)}</td><td>{esc(r.action)}</td><td>{esc(r.instrument)}</td><td>{r.qty:,.2f}</td>"
              f"<td>${r.price:,.2f}</td><td>{r.eth:,.0f}</td><td style=\"text-align:left\">{esc(r.reason)}</td></tr>")
    return h + "</tbody></table></div>"


CD = chart_data()
s = STATS
lad_n, m3_n = cfg["ladder_notional"], cfg["monthly_notional"]
full_body = f"""
<h1>{NAME}</h1>
<p class="lede">A two-sleeve ETH options book on one USDC account (Derive portfolio margin). It sells the part of the ETH option market that is
priced too high, the crash protection 20% below spot, and buys the part priced too low, upside calls, then lets a monthly trend rule decide
which at-the-money option to sell. Hour-by-hour backtest {s['start']} → {s['end']} on Deribit data and Derive's margin model, on a $150k account.</p>
<div class="grid">
<div class="tile"><div class="k">Average month</div><div class="v {cls(s['avg_month'])}">{money(s['avg_month'])}</div><div class="s">{s['avg_month'] / E0 * 100:+.1f}% of $150k · median {money(s['median_month'])}</div></div>
<div class="tile"><div class="k">Per year</div><div class="v">{s['annual_pct']:+.0f}%</div><div class="s">{money(s['annual'])} on $150k, fixed size</div></div>
<div class="tile"><div class="k">Sharpe</div><div class="v">{s['sharpe']:.2f}</div><div class="s">Sortino {s['sortino']:.2f}</div></div>
<div class="tile"><div class="k">Largest drawdown</div><div class="v neg">{money(s['max_dd'])}</div><div class="s">{s['max_dd_pct']:.0f}% of $150k · {s['dd_peak']}</div></div>
<div class="tile"><div class="k">Worst month</div><div class="v neg">{money(s['worst_month'])}</div><div class="s">{s['worst_month_when']}</div></div>
<div class="tile"><div class="k">Winning months</div><div class="v">{s['win_rate']:.0%}</div><div class="s">{s['months']} full months</div></div>
</div>

<h2>How it works</h2>
<div class="sleeves">
<div class="panel sleeve"><h3>Weekly ladder · ${lad_n / 1000:,.0f}k of short puts</h3>
<ul class="m">
<li>Every Friday 08:00 UTC one of four tranches opens a 28-day slot (so four expiries are always staggered a week apart).</li>
<li><b>Sell</b> a 28-day put 20% below spot. Hedge 0.75 of its delta with a short ETH perp, rebalanced daily at 08:00 UTC.</li>
<li><b>Stop:</b> buy the put back if ETH falls 8% below the tranche's entry (with at least 7 days left). Re-sell a fresh 20% put, same expiry, at a weekly check, only after an up week.</li>
<li><b>Buy</b> an at-the-money put, 1/6 of the short-put size (sold back if ETH rallies 10%, re-bought weekly), and a call 10% above spot, 1/6 of the size, held to expiry.</li>
</ul></div>
<div class="panel sleeve"><h3>Monthly 3c · ${m3_n / 1000:,.0f}k notional</h3>
<ul class="m">
<li>At each monthly expiry (last Friday, 08:00 UTC) look at ETH over the month that just ended.</li>
<li><b>ETH rose:</b> sell the one-month at-the-money put. No hedge.</li>
<li><b>ETH fell:</b> sell the one-month at-the-money call and buy the call 10% above spot (same size). Hold a long perp of the same size while ETH trades above last month's high; close it below last month's low; re-enter on each new break.</li>
<li>Everything is held to expiry.</li>
</ul></div>
<div class="panel sleeve"><h3>Sizing and costs</h3>
<ul class="m">
<li><b>Volatility sizing:</b> each new position is scaled by 65% ÷ implied volatility (DVOL for the ladder, the ATM implied vol for 3c), capped at 1.5×. Bigger when options are cheap, smaller when moves are violent.</li>
<li>Ladder options priced from DVOL and the Derive smile, calibrated to real Deribit trades, ±1 vol point per trade. 3c options at the real Deribit implied vol traded at each roll, 1% slippage.</li>
<li>Fees 0.03% of spot (capped at 12.5% of premium), perp 0.05%, real hourly funding.</li>
</ul></div>
</div>

<h2>Equity on a $150k account</h2>
<div class="panel"><div class="chart"><canvas id="eqc"></canvas></div>
<div class="legend"><span style="--c:#257de0">Account equity (left)</span><span style="--c:#9b59b6">Weekly ladder P&amp;L</span><span style="--c:#00b894">Monthly 3c P&amp;L</span><span style="--c:#f47230">ETH price (right)</span></div></div>
<div class="panel"><div class="chart sm"><canvas id="ddc"></canvas></div><p class="note">Drawdown from the previous high, in dollars.</p></div>

<h2>Monthly returns (% of $150k)</h2>
<div class="panel">{heat_table()}</div>

<h2>By year and by sleeve</h2>
<div class="panel">{year_table()}<p class="note">The two sleeves earn in different years: the ladder carried the 2022 bear market, 3c carried 2023 and 2025.</p></div>

<h2>Risk statistics</h2>
<div class="panel">{stats_table()}</div>
<h3>Five deepest drawdowns</h3>
<div class="panel">{dd_table()}</div>

<h2>Where the money came from</h2>
<div class="panel">{bucket_table()}
<p class="note">Best five months: {", ".join(f"{i:%b %Y} {money(v)} (ETH {bk.eth[i]:+.0%})" for i, v in top5.items())}.
They made {top5.sum() / bk.pnl.sum():.0%} of the total. The book profits from <b>big moves in either direction</b> and loses in quiet, range-bound months:
it is direction-neutral but not volatility-neutral.</p></div>

<h2>Margin and account size</h2>
<div class="panel"><ul>
<li>Maintenance margin (Derive PM2, rebuilt every hour on the whole book): peak {money(s['peak_mm'], False)}, average {money(s['avg_mm'], False)}. Smallest cushion {money(s['min_cushion'], False)} ({s['min_cushion_when']}).</li>
<li>Testing every possible start month, the book could have been run at up to <b>{s['safe_mult']:.2f}×</b> these sizes without a liquidation. The sizes shown are 1×: they keep a wide buffer.</li>
<li>On Derive's live margin engine (December 2026 prices) these sizes use $44–52k of initial margin and survive an instant ETH drop of 33–36%.</li>
</ul></div>

<h2>What we tested and kept out</h2>
<div class="panel"><div class="tscroll"><table><thead><tr><th>Change (same sizes)</th><th>Avg month</th><th>Largest drawdown</th><th>Return ÷ drawdown</th><th>Verdict</th></tr></thead><tbody>
<tr><td>Volatility sizing (kept)</td><td>+$10.1k</td><td>−$68k</td><td>1.77</td><td style="text-align:left">vs +$9.2k / −$81k / 1.37 without it</td></tr>
<tr><td>Buy a put 15% below spot in 3c's put months</td><td>+$7.2k</td><td>−$69k</td><td>1.26</td><td style="text-align:left">crash protection costs more than it saves</td></tr>
<tr><td>Drop the ladder's bought ATM puts</td><td>+$9.0k</td><td>−$85k</td><td>1.27</td><td style="text-align:left">they partly hedge 3c's unhedged puts</td></tr>
<tr><td>Stop 3c's put at −8%</td><td>+$8.1k</td><td>−$73k</td><td>1.34</td><td style="text-align:left">sells at the low, then ETH bounces</td></tr>
<tr><td>Delta-hedge 3c's put (0.75)</td><td>+$7.6k</td><td>−$56k</td><td>1.63</td><td style="text-align:left">a valid lower-risk variant</td></tr>
<tr><td>3c on weekly candles</td><td>—</td><td>2× deeper</td><td>0.61</td><td style="text-align:left">no week-to-week trend in ETH</td></tr>
<tr><td>Sell calls 20% above spot (mirror of the puts)</td><td>negative</td><td>—</td><td>—</td><td style="text-align:left">ETH calls are cheap and rallies are violent</td></tr>
</tbody></table></div><p class="note">Figures from the same hourly simulation, Dec 2021–Sep 2026.</p></div>

<h2>Every position</h2>
<div class="panel">{positions_table(C)}<p class="note">{len(C)} closed positions, newest first. Option P&amp;L includes fees and spread; hedge P&amp;L is the ladder's delta hedge or 3c's breakout perp, with funding.
Every individual trade ({s['n_trades']:,}) is in <a href="/data/skewmomentum_trades.csv">skewmomentum_trades.csv</a>. Strikes are the model's, rounded to the nearest 50.</p></div>

<h2>What is behind the edge, and what is not</h2>
<div class="panel"><ul>
<li><b>ETH's upside has been underpriced.</b> Calls 10–20% above spot traded at about 0.99× DVOL while 20% puts traded at about 1.10×, yet ETH's largest monthly moves were rallies. Every bought-call leg made money; every short-call test lost.</li>
<li><b>ETH trends month to month, not week to week.</b> After a down month ETH fell again 55% of the time; after a down week, only 48%. The 3c rule and the breakout hedge lean on the monthly effect.</li>
<li><b>The put premium is small.</b> On its own the 20% put ladder earned little after stops and hedging; it mainly pays for the bought options.</li>
<li><b>Risks:</b> the mix was tuned on this same history; five months made most of the profit; a long quiet market bleeds; option prices are modelled, and Derive's books are thinner than Deribit's in a crash. Plan on roughly half the backtested return.</li>
</ul></div>
<script>
(function(){{
const D={json.dumps(CD)};
const fmt=v=>(v<0?'−$':'$')+Math.abs(v/1000).toFixed(0)+'k';
new Chart(document.getElementById('eqc'),{{type:'line',data:{{labels:D.labels,datasets:[
{{label:'Equity',data:D.equity,borderColor:'#257de0',borderWidth:1.6,pointRadius:0,yAxisID:'y'}},
{{label:'Ladder P&L',data:D.ladder.map(v=>v+{E0}),borderColor:'#9b59b6',borderWidth:1,pointRadius:0,yAxisID:'y'}},
{{label:'3c P&L',data:D.monthly.map(v=>v+{E0}),borderColor:'#00b894',borderWidth:1,pointRadius:0,yAxisID:'y'}},
{{label:'ETH',data:D.eth,borderColor:'#f47230',borderWidth:1,pointRadius:0,yAxisID:'y2',borderDash:[3,3]}}]}},
options:{{maintainAspectRatio:false,interaction:{{mode:'index',intersect:false}},plugins:{{legend:{{display:false}},tooltip:{{callbacks:{{label:c=>c.dataset.label+': '+(c.dataset.yAxisID==='y2'?'$'+c.raw.toFixed(0):(c.datasetIndex===0?'$'+(c.raw/1000).toFixed(1)+'k':fmt(c.raw-{E0})))}}}}}},
scales:{{x:{{ticks:{{maxTicksLimit:10}}}},y:{{ticks:{{callback:v=>'$'+(v/1000)+'k'}}}},y2:{{position:'right',grid:{{display:false}},ticks:{{callback:v=>'$'+v}}}}}}}}}});
new Chart(document.getElementById('ddc'),{{type:'line',data:{{labels:D.labels,datasets:[{{data:D.dd,borderColor:'#ec4647',backgroundColor:'rgba(236,70,71,0.15)',fill:true,borderWidth:1,pointRadius:0}}]}},
options:{{maintainAspectRatio:false,plugins:{{legend:{{display:false}}}},scales:{{x:{{ticks:{{maxTicksLimit:10}}}},y:{{ticks:{{callback:v=>fmt(v)}}}}}}}}}});
}})();
</script>"""
(SITE / "SkewMomentum.html").write_text(page(f"{NAME} — full report", "full", full_body, SUB))

# ======================================================================== status page
st = STATUS
def tile(k, v, s, pill=None):
    vv = f'<span class="pill {pill}">{v}</span>' if pill else v
    return f'<div class="tile"><div class="k">{k}</div><div class="v">{vv}</div><div class="s">{s}</div></div>'


def gauge(label, now, trigger, lo, hi, note):
    w = max(0, min(100, (now - lo) / (hi - lo) * 100))
    b = max(0, min(100, (trigger - lo) / (hi - lo) * 100))
    return f'<p><b>{label}</b> — {note}</p><div class="gauge"><i style="width:{w:.0f}%"></i><b style="left:{b:.0f}%"></b></div>'


m3 = st["monthly"]
open_sp = [r for r in TR if r["side"] == "short put" and r["qty"] < 0]
pos_rows = ""
for r in TR:
    if r["instr"] == "— flat —":
        pos_rows += f"<tr><td>{r['sleeve']}</td><td>{r['side']}</td><td style=\"text-align:left\">flat since {r['opened']:%Y-%m-%d} (waiting for an up week)</td><td>–</td><td>–</td><td>{r['exp']:%Y-%m-%d}</td><td>–</td></tr>" if r["opened"] else ""
        continue
    pos_rows += (f"<tr><td>{r['sleeve']}</td><td>{r['side']}</td><td style=\"text-align:left\">{'Short' if r['qty'] < 0 else 'Long'} {abs(r['qty']):.2f} {r['instr']}</td>"
                 f"<td>{r['opened']:%Y-%m-%d}</td><td>{r['entry']:,.0f}</td><td>{r['exp']:%Y-%m-%d}</td><td>{(f'short perp {abs(r[chr(104)+chr(101)+chr(100)+chr(103)+chr(101)]):.2f}' if r['hedge'] else '–')}</td></tr>")
if M3:
    for K, qq, cp, _ in M3["legs"]:
        pos_rows += (f"<tr><td>Monthly 3c</td><td>{'ATM' if abs(K / M3['S0'] - 1) < 0.01 else '10% wing'}</td><td style=\"text-align:left\">{'Short' if qq < 0 else 'Long'} {abs(qq):.2f} {engine.label(M3['t1'], K, cp)}</td>"
                     f"<td>{M3['opened']:%Y-%m-%d}</td><td>{M3['S0']:,.0f}</td><td>{M3['t1']:%Y-%m-%d}</td><td>{'long perp ' + format(M3['hedge'], '.2f') if M3.get('hedge') else 'breakout hedge off'}</td></tr>")
recent = T[T.time >= asof - pd.Timedelta(days=35)]
perf_rows = "".join(f"<tr><td>{k}</td><td><b class=\"{cls(v['total'])}\">{money(v['total'])}</b></td><td class=\"{cls(v['pct'])}\">{pct(v['pct'], 2)}</td>"
                    f"<td class=\"{cls(v['ladder'])}\">{money(v['ladder'])}</td><td class=\"{cls(v['monthly'])}\">{money(v['monthly'])}</td></tr>" for k, v in PERF.items())
skew_line = ""
if skew and skew.get("call10") and skew.get("put20"):
    gap = skew["put20"] - skew["call10"]
    skew_line = gauge(f"Skew: 20% put IV minus 10% call IV ({skew['expiry']} expiry)", gap, 0, -10, 30,
                      f"put {skew['put20']:.1f}% vs call {skew['call10']:.1f}% (ATM {skew['atm']:.1f}%): a gap of {gap:+.1f} vol points. The edge fades if it closes to zero or below.")
next_up = "put month: sell the ATM put" if eth_now >= m3["roll_spot"] else "call month again: sell the ATM call, buy the 10% call"
stop_lines = "".join(gauge(f"{sl} stop at ETH {lvl:,.0f} ({ins})", eth_now, lvl, lvl * 0.85, lvl * 1.25,
                           f"ETH {eth_now:,.0f} is {eth_now / lvl - 1:+.1%} from the level that triggers the buy-back") for sl, lvl, ins in stops)
status_body = f"""
<h1>{NAME} — what is on now</h1>
<p class="lede">Model book on a $150k account, marked {st['asof']}. ETH {eth_now:,.0f}, DVOL {dv_now * 100:.0f}, 30-day realised volatility {rv30 * 100:.0f}%.
Next ladder tranche Friday {st['next_friday']} 08:00 UTC; next monthly roll {m3['next_roll']} 08:00 UTC.</p>
<div class="grid">
{tile("Put tranches on", f"{len(open_sp)}/4", f"{len(flat_sp)} waiting to re-sell after a stop", "on" if open_sp else "off")}
{tile("Monthly 3c", m3['mode'].upper() + " month", f"since {m3['roll']}: ETH {m3['roll_spot'] / m3['prev_spot'] - 1:+.0%} the month before", "on")}
{tile("Breakout hedge", "ON" if m3['hedge_on'] else "off", f"on above {m3['hi']:,.0f}, off below {m3['lo']:,.0f}" if m3['mode'] == 'call' else "put month: no hedge", "on" if m3['hedge_on'] else "off")}
{tile("Volatility size", f"×{ladder_mult:.2f}", f"65% ÷ (0.955 × DVOL {dv_now * 100:.0f})", "watch" if ladder_mult < 0.9 else "on")}
{tile("Year to date", pct(PERF['YTD']['pct'], 1), f"{money(PERF['YTD']['total'])} · QTD {pct(PERF['QTD']['pct'], 1)}")}
</div>

<h2>What the book is playing</h2>
<div class="panel"><div class="tscroll"><table><thead><tr><th>Sleeve</th><th>Leg</th><th>Position</th><th>Opened</th><th>ETH at entry</th><th>Expiry</th><th>Hedge</th></tr></thead><tbody>{pos_rows}</tbody></table></div>
<p class="note">Quantities are ETH contracts in the model book, scaled by the volatility rule at each entry. Strikes are rounded to the nearest 50: trade the nearest listed strike.</p></div>

<h2>Indicators we are waiting on</h2>
<div class="panel">
{stop_lines}
{gauge(f"Next monthly roll {m3['next_roll']}: ETH vs the last roll price {m3['roll_spot']:,.0f}", eth_now, m3['roll_spot'], m3['roll_spot'] * 0.7, m3['roll_spot'] * 1.3,
       f"ETH {eth_now:,.0f} ({eth_now / m3['roll_spot'] - 1:+.1%}). If it stays below, the roll is a {next_up.split(':')[0]}; above it, a put month.")}
{gauge(f"Breakout hedge: last month's high {m3['hi']:,.0f}", eth_now, m3['hi'], m3['lo'] * 0.8, m3['hi'] * 1.05, f"ETH {eth_now / m3['hi'] - 1:+.1%} from the trigger") if m3['mode'] == 'call' else ''}
{gauge("Re-sell rule: ETH over the last 7 days", wk_chg * 100, 0, -20, 20, f"{wk_chg:+.1%}. Stopped tranches re-sell only at a weekly check after an up week.")}
{gauge("Implied volatility (DVOL) vs the 65% sizing target", dv_now * 100, 65, 30, 120, f"DVOL {dv_now * 100:.0f}: new positions are sized ×{ladder_mult:.2f}")}
{skew_line}
</div>

<h2>Performance</h2>
<div class="panel"><div class="tscroll"><table><thead><tr><th>Period</th><th>Total</th><th>% of $150k</th><th>Weekly ladder</th><th>Monthly 3c</th></tr></thead><tbody>{perf_rows}</tbody></table></div>
<p class="note">Model book, hour-by-hour simulation with the same rules and prices as the full report; positions marked at {st['asof']}. Not a live account.</p></div>

<h2>Trades in the last 35 days</h2>
<div class="panel">{trades_table(recent)}</div>

<h2>What's next</h2>
<ul>
<li>Friday {st['next_friday']} 08:00 UTC: {('tranche ' + ', '.join(rolling) + ' settles and re-opens') if rolling else 'the next tranche in line re-opens'}: sell a 28-day put 20% below spot, buy the ATM put and the 10% call at 1/6, sized ×{ladder_mult:.2f}.</li>
<li>Any tranche whose stop trips: buy back its 20% put and close its hedge; re-sell only after an up week.</li>
<li>{m3['next_roll']} 08:00 UTC monthly roll: the current 3c position settles. Today it would be a <b>{next_up}</b>, sized at 65% ÷ the ATM implied vol at the roll.</li>
<li>Watch the skew: if 10% calls get as expensive as 20% puts, or months stay quiet (ETH moving less than about 9%), cut size.</li>
</ul>"""
(SITE / "SkewMomentum_status.html").write_text(page(f"{NAME} — what is on now", "status", status_body, SUB))

# ======================================================================== data files
T.assign(time=T.time.dt.strftime("%Y-%m-%d %H:%M")).round(4).to_csv(SITE / "data" / "skewmomentum_trades.csv", index=False)
json.dump({"name": NAME, "subtitle": SUB, "asof": st["asof"], "stats": {k: (round(v, 4) if isinstance(v, float) else v) for k, v in STATS.items()},
           "sizes": {"account": E0, "ladder_notional": lad_n, "monthly_notional": m3_n}}, open(SITE / "data" / "skewmomentum.json", "w"), indent=1, default=str)
json.dump(dict(STATUS, signal_text=sig_text()), open(SITE / "data" / "skewmomentum_status.json", "w"), indent=1, default=str)
print("built pages; asof", st["asof"], "| YTD", pct(PERF["YTD"]["pct"]), "QTD", pct(PERF["QTD"]["pct"]), "MTD", pct(PERF["MTD"]["pct"]),
      "| avg month", money(s["avg_month"]), "maxDD", money(s["max_dd"]), "| signal:", sig_text())
