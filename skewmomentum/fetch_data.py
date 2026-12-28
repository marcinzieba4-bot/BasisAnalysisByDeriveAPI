"""Bring the Skew Momentum market data up to date (Deribit public API, no keys).

Appends to the CSVs in ./data (the history from Nov 2021 came from Martingale_SellETHOptions/fetch_data.py):
  eth_hourly.csv, dvol_hourly.csv   hourly ETH-PERPETUAL OHLC and ETH DVOL
  funding_hourly.csv                hourly ETH-PERPETUAL funding
  delivery_prices.csv               daily 08:00 UTC ETH settlement price
  atm_quotes.csv                    per monthly roll: ATM strike and implied vol of the next monthly expiry, from real trades
  otmcall_trades.csv                per monthly roll: real trades in calls 4-20% above spot of the next monthly expiry
Rolls are Deribit's monthly expiries (last Friday, 08:00 UTC). Safe to re-run: it only fetches what is missing.
"""
import datetime as dt
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pandas as pd

API = "https://www.deribit.com/api/v2/public/"
HIST = "https://history.deribit.com/api/v2/public/"
DATA = Path(__file__).parent / "data"
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
NOW = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)


def get(base, method, **params):
    url = base + method + "?" + urllib.parse.urlencode(params)
    for i in range(6):
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                return json.loads(r.read())["result"]
        except urllib.error.HTTPError as e:
            if e.code == 400:
                return None
            time.sleep(1.5 * (i + 1))
        except Exception:
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"{method} failed")


def ms(t):
    return int(t.timestamp() * 1000)


def last_friday(y, m):
    d = dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1)
    while d.weekday() != 4:
        d -= dt.timedelta(days=1)
    return d


def monthly_expiries(until):
    out, y, m = [], 2021, 11
    while True:
        e = last_friday(y, m)
        if e > until + dt.timedelta(days=40):
            return out
        out.append(e)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def name(expiry, strike, kind):
    return f"ETH-{expiry.day}{MONTHS[expiry.month - 1]}{expiry.year % 100:02d}-{int(strike)}-{kind}"


def extend_hourly():
    for fname, fetch in (("eth_hourly.csv", "ohlc"), ("dvol_hourly.csv", "dvol")):
        old = pd.read_csv(DATA / fname, parse_dates=["time"])
        t = old.time.max().to_pydatetime() + dt.timedelta(hours=1)
        parts = []
        while t < NOW:
            t2 = min(t + dt.timedelta(days=30), NOW)
            if fetch == "ohlc":
                c = get(API, "get_tradingview_chart_data", instrument_name="ETH-PERPETUAL", start_timestamp=ms(t), end_timestamp=ms(t2), resolution=60)
                parts.append(pd.DataFrame({k: c[k] for k in ("ticks", "open", "high", "low", "close")}))
            else:
                v = get(API, "get_volatility_index_data", currency="ETH", start_timestamp=ms(t), end_timestamp=ms(t2), resolution=3600)
                parts.append(pd.DataFrame(v["data"], columns=["ticks", "open", "high", "low", "close"]))
            t = t2
        if parts:
            new = pd.concat(parts).drop_duplicates("ticks").sort_values("ticks")
            new.insert(0, "time", pd.to_datetime(new.ticks, unit="ms", utc=True))
            out = pd.concat([old, new.drop(columns="ticks")]).drop_duplicates("time").sort_values("time")
            out.to_csv(DATA / fname, index=False)
            print(fname, "->", out.time.max())


def extend_funding():
    old = pd.read_csv(DATA / "funding_hourly.csv", parse_dates=["time"])
    t, rows = old.time.max().to_pydatetime(), []
    while t < NOW:
        t2 = min(t + dt.timedelta(days=30), NOW)
        rows += get(API, "get_funding_rate_history", instrument_name="ETH-PERPETUAL", start_timestamp=ms(t), end_timestamp=ms(t2)) or []
        t = t2
    if rows:
        new = pd.DataFrame(rows).drop_duplicates("timestamp")
        new.insert(0, "time", pd.to_datetime(new.timestamp, unit="ms", utc=True))
        out = pd.concat([old, new[["time", "interest_1h", "interest_8h"]]]).drop_duplicates("time").sort_values("time")
        out.to_csv(DATA / "funding_hourly.csv", index=False)
        print("funding_hourly.csv ->", out.time.max())


def extend_delivery():
    rows, offset = [], 0
    while True:
        res = get(API, "get_delivery_prices", index_name="eth_usd", offset=offset, count=200)
        rows += res["data"]
        offset += len(res["data"])
        if not res["data"] or offset >= res["records_total"] or res["data"][-1]["date"] < "2021-10-01":
            break
    df = pd.DataFrame(rows).rename(columns={"delivery_price": "price"})
    df["date"] = pd.to_datetime(df["date"])
    df = df[df.date >= "2021-10-01"].drop_duplicates("date").sort_values("date")
    df.to_csv(DATA / "delivery_prices.csv", index=False)
    print("delivery_prices.csv ->", df.date.max().date())
    return df


def extend_atm_quotes(delivery):
    px = delivery.set_index("date")["price"]
    path = DATA / "atm_quotes.csv"
    old = pd.read_csv(path, parse_dates=["sell_date", "expiry"])
    done = set(old.sell_date.dt.date)
    exps = monthly_expiries(NOW.date())
    rows = []
    for sell, expiry in zip(exps[:-1], exps[1:]):
        if sell in done or dt.datetime(sell.year, sell.month, sell.day, 9, tzinfo=dt.timezone.utc) > NOW:
            continue
        s0 = float(px[pd.Timestamp(sell)])
        t0 = dt.datetime(sell.year, sell.month, sell.day, 8, tzinfo=dt.timezone.utc)
        step = 50 if s0 < 2000 else 100
        base = round(s0 / step) * step
        cands = sorted({base, base - step, base + step, round(s0 / 50) * 50}, key=lambda k: abs(k - s0))
        for k in cands:
            trades = []
            for kind in ("P", "C"):
                res = get(HIST, "get_last_trades_by_instrument_and_time", instrument_name=name(expiry, k, kind), start_timestamp=ms(t0),
                          end_timestamp=ms(t0 + dt.timedelta(hours=24)), count=50, sorting="asc")
                if res:
                    trades += [dict(tr, kind=kind) for tr in res["trades"]]
            if trades:
                tr = pd.DataFrame(trades).sort_values("timestamp")
                first = tr.head(10)
                rows.append(dict(sell_date=sell, expiry=expiry, spot=s0, strike=k, n_trades=len(tr),
                                 first_trade_min=(first.timestamp.iloc[0] - ms(t0)) / 60000, iv_median=first.iv.median(),
                                 put_mark_eth=first[first.kind == "P"].mark_price.median(), call_mark_eth=first[first.kind == "C"].mark_price.median(),
                                 index_at_trades=first.index_price.median()))
                print("atm quote", sell, expiry, s0, k, round(first.iv.median(), 1))
                break
    if rows:
        out = pd.concat([old, pd.DataFrame(rows)])
        out["sell_date"] = pd.to_datetime(out.sell_date).dt.date
        out["expiry"] = pd.to_datetime(out.expiry).dt.date
        out.sort_values("sell_date").to_csv(path, index=False)


def extend_otm_calls():
    q = pd.read_csv(DATA / "atm_quotes.csv", parse_dates=["sell_date", "expiry"])
    path = DATA / "otmcall_trades.csv"
    old = pd.read_csv(path)
    old["sell_date"] = pd.to_datetime(old.sell_date, format="mixed").dt.date   # older rows carry a time, newer ones don't
    done = set(old.sell_date)
    out = []
    for _, r in q.iterrows():
        if r.sell_date.date() in done:
            continue
        t0 = r.sell_date.to_pydatetime().replace(hour=8, tzinfo=dt.timezone.utc)
        end = min(t0 + dt.timedelta(hours=48), NOW)
        for k in range(int(1.04 * r.spot / 50) * 50, int(1.20 * r.spot / 50) * 50 + 50, 50):
            d = get(HIST, "get_last_trades_by_instrument_and_time", instrument_name=name(r.expiry.date(), k, "C"), start_timestamp=ms(t0),
                    end_timestamp=ms(end), count=1000, include_old="true", sorting="asc") or {}
            for tr in d.get("trades", []):
                if tr.get("iv"):
                    out.append({"sell_date": r.sell_date.date(), "expiry": r.expiry.date(), "strike": k, "index": tr["index_price"], "iv": tr["iv"], "amount": tr["amount"]})
            time.sleep(0.05)
        print("otm calls", r.sell_date.date(), sum(1 for o in out if o["sell_date"] == r.sell_date.date()), "trades")
    if out:
        pd.concat([old, pd.DataFrame(out)]).to_csv(path, index=False)


if __name__ == "__main__":
    extend_hourly()
    extend_funding()
    d = extend_delivery()
    extend_atm_quotes(d)
    extend_otm_calls()
