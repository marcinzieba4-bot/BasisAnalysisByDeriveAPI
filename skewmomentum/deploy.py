"""Deploy Skew Momentum to zembihf.xyz (S3 static site behind CloudFront), in the slot of ImpliedVol Premia (Crypto).

Same mechanism as DispersionForRetail/scripts/deploy_site.py (DefensiveBook):
  index.html + index.txt   main-page card: ImpliedVol Premia -> Skew Momentum, rewritten in the server HTML, the RSC payload
                           inside index.html and the standalone RSC file index.txt, so React hydration keeps it
  strategies/index.html    Crypto tab button label, overview card, and the _CONTENT["impliedvol-premia"] description block
  Strategies/SkewMomentum/{,status/}index.html, Strategies/ImpliedVolETH/index.html (redirect to the new page)
  data/skewmomentum.json, data/skewmomentum_status.json, data/skewmomentum_trades.csv, data/strategy_desk.json
Then a CloudFront invalidation of /* and a check through the CDN. Every overwritten object is backed up to site/backup/.
Usage: python3 report.py && python3 deploy.py --dry-run   (writes to $DEPLOY_DRY_DIR)   then python3 deploy.py"""
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent
SITE = ROOT / "site"
BK = SITE / "backup"
BK.mkdir(exist_ok=True)
BUCKET, PREFIX, DIST, HOST = "s3bucketmz", "veerock-site/static/", "E15IJW4438D21G", "https://zembihf.xyz"
CACHE = "public, max-age=60, must-revalidate"
KEYS = dict(aws_access_key_id=os.environ["AWS_Key"].strip(), aws_secret_access_key=os.environ["AWS_Pass"].strip())
s3 = boto3.client("s3", region_name="eu-north-1", **KEYS)
cf = boto3.client("cloudfront", **KEYS)
stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
DRY = "--dry-run" in sys.argv
OUT = Path(os.environ.get("DEPLOY_DRY_DIR", str(ROOT / "site" / "dry")))
OUT.mkdir(parents=True, exist_ok=True)
OLD_ID, NEW_ID = "impliedvol-premia", "skew-momentum"


def get(key):
    return s3.get_object(Bucket=BUCKET, Key=PREFIX + key)["Body"].read().decode("utf-8")


def put(key, body, ctype):
    if DRY:
        (OUT / key.replace("/", "__")).write_text(body)
        print("dry-run wrote", key, len(body), "bytes")
        return
    try:
        (BK / f"{key.replace('/', '__')}.{stamp}").write_text(get(key))
    except Exception:
        pass
    s3.put_object(Bucket=BUCKET, Key=PREFIX + key, Body=body.encode("utf-8"), ContentType=ctype, CacheControl=CACHE)
    print("uploaded", key, len(body), "bytes")


ST = json.load(open(SITE / "data" / "skewmomentum_status.json"))
SM = json.load(open(SITE / "data" / "skewmomentum.json"))
S = SM["stats"]
perf = ST["perf"]


def fmt(v):
    return "–" if v is None else ("+" if v >= 0 else "−") + f"{abs(v):.1f}%"


# ---------------- main-page card (one tree rendered as HTML and as React Server Components JSON)
def el(tag, props=None, children=None):
    return (tag, props or {}, children)


def to_html(n):
    if isinstance(n, str):
        return n.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    tag, props, ch = n
    attrs = "".join(f' {"class" if k == "className" else k}="{str(v).replace("&", "&amp;").replace(chr(34), "&quot;")}"' for k, v in props.items())
    inner = "" if ch is None else (to_html(ch) if isinstance(ch, str) else "".join(to_html(c) for c in ch))
    return f"<{tag}{attrs}>{inner}</{tag}>"


def to_rsc(n):
    if isinstance(n, str):
        return n
    tag, props, ch = n
    p = dict(props)
    if ch is not None:
        p["children"] = to_rsc(ch) if isinstance(ch, str) else [to_rsc(c) for c in ch]
    return ["$", tag, None, p]


asof_date = dt.date.fromisoformat(ST["asof"][:10])
asof_js = asof_date.strftime("%b %-d, %Y")
ytd = perf["YTD"]["pct"]
col = "text-vr-green" if ytd >= 0 else "text-vr-red"
note = f"MTD {fmt(perf['MTD']['pct'])} · QTD {fmt(perf['QTD']['pct'])} · marked {ST['asof'][:10]} · next roll {ST['monthly']['next_roll']} · "
CARD_CLASS = "rounded-2xl border border-vr-border bg-vr-card p-7 flex flex-col"
CARD = el("div", {"className": CARD_CLASS}, [
    el("div", {"className": "flex items-start justify-between gap-3 mb-1"}, [
        el("a", {"href": "/Strategies/SkewMomentum/", "className": "font-serif text-2xl font-bold text-vr-text hover:text-vr-gold transition-colors min-w-0"}, "Skew Momentum"),
        el("span", {"className": "text-vr-faint text-[10px] font-semibold tracking-widest uppercase shrink-0 mt-1"}, "Crypto")]),
    el("div", {"className": "text-vr-faint text-xs uppercase tracking-wide mb-6"}, "Short ETH downside skew · long upside wings · monthly momentum"),
    el("div", {"className": "mb-6"}, [
        el("div", {"className": "text-vr-muted text-[10px] font-semibold tracking-widest uppercase mb-2.5"}, "Current signals"),
        el("div", {"className": "flex items-center gap-2.5"}, [
            el("span", {"className": "w-1.5 h-1.5 rounded-full bg-vr-gold shrink-0", "id": f"sd-sigdot-{NEW_ID}"}),
            el("span", {"className": "text-vr-muted text-sm", "id": f"sd-sigtext-{NEW_ID}"}, f"{ST['signal_text']} · as of {asof_js}")])]),
    el("div", {"className": "border-t border-vr-border pt-3 mt-auto"}, [
        el("div", {"className": "text-vr-muted text-[10px] font-semibold tracking-widest uppercase mb-2.5"}, "Model book · year to date"),
        el("div", {"className": "flex items-center justify-between mb-1"}, [
            el("span", {"className": f"font-serif text-2xl font-bold {col}", "id": f"sd-pfval-{NEW_ID}", "data-sd": "1"}, fmt(ytd)),
            el("span", {"className": "text-sm font-semibold text-vr-faint", "id": f"sd-pfdelta-{NEW_ID}"}, str(asof_date.year))]),
        el("div", {"className": "text-vr-faint text-xs", "id": f"sd-pfnote-{NEW_ID}"}, [note, el("a", {"href": "/Strategies/SkewMomentum/status/", "className": "hover:text-vr-gold"}, "full report →")])])])
card_html = to_html(CARD)
card_rsc = json.dumps(to_rsc(CARD), ensure_ascii=False, separators=(",", ":"))


def anchor_pos(text, escaped):
    q = '\\"' if escaped else '"'
    for ident in (OLD_ID, NEW_ID):
        i = text.find(f"{q}id{q}:{q}sd-pfval-{ident}{q}") if escaped is not None else text.find(f'id="sd-pfval-{ident}"')
        if i > 0:
            return i
    return -1


def replace_html_card(doc):
    i = doc.find(f'id="sd-pfval-{OLD_ID}"')
    i = i if i > 0 else doc.find(f'id="sd-pfval-{NEW_ID}"')
    assert i > 0, "main-page card not found"
    start = doc.rfind(f'<div class="{CARD_CLASS}"', 0, i)
    end = doc.find(f'<div class="{CARD_CLASS}"', i)
    assert 0 < start < end, "card bounds not found"
    return doc[:start] + card_html + doc[end:]


def replace_rsc_card(text, escaped):
    q = '\\"' if escaped else '"'
    i = -1
    for ident in (OLD_ID, NEW_ID):
        i = text.find(f"{q}id{q}:{q}sd-pfval-{ident}{q}")
        if i > 0:
            break
    assert i > 0, "RSC card anchor not found"
    head = f'[{q}${q},{q}div{q},null,{{{q}className{q}:{q}{CARD_CLASS}{q}'
    start = text.rfind(head, 0, i)
    end = text.find(head, i)
    assert 0 < start < end, "RSC card bounds not found"
    new = card_rsc if not escaped else json.dumps(card_rsc, ensure_ascii=False)[1:-1]
    return text[:start] + new + "," + text[end:] if text[end - 1] == "," else text[:start] + new + text[end:]


idx = get("index.html")
idx = replace_html_card(idx)
done = False
for mm in list(re.finditer(r'self\.__next_f\.push\(\[1,"', idx)):
    a = mm.end()
    b = idx.find('"])</script>', a)
    if f"sd-pfval-{OLD_ID}" in idx[a:b] or f"sd-pfval-{NEW_ID}" in idx[a:b]:
        idx = idx[:a] + replace_rsc_card(idx[a:b], escaped=True) + idx[b:]
        done = True
        break
assert done, "RSC chunk with the card not found"
assert "ImpliedVol Premia" not in idx and f"sd-pfval-{OLD_ID}" not in idx and idx.count(f"sd-pfval-{NEW_ID}") == 2, "main page still carries the old card"
put("index.html", idx, "text/html; charset=utf-8")
try:
    txt = replace_rsc_card(get("index.txt"), escaped=False)
    assert f"sd-pfval-{OLD_ID}" not in txt
    put("index.txt", txt, "text/x-component")
except Exception as ex:
    print("index.txt:", str(ex)[:120])

# ---------------- strategies listing
lst = get("strategies/index.html")
lst = re.sub(r'(data-strategy="impliedvol-premia" onclick="loadStrategy\(\'impliedvol-premia\',this\)">)[^<]*(</button>)', r"\1Skew Momentum\2", lst)
i = lst.find("loadStrategy('impliedvol-premia',document.querySelector")
assert i > 0, "overview card not found"
cs = lst.rfind('<div class="card-hover', 0, i)
ce = lst.find("</div>", lst.find('<span class="text-vr-gold text-xs font-semibold">View Strategy', i)) + len("</div>")
ovc = f'''<div class="card-hover cursor-pointer rounded-2xl border border-vr-gold bg-gradient-to-b from-vr-gold/8 to-vr-card p-7 flex flex-col" onclick="loadStrategy('impliedvol-premia',document.querySelector('[data-strategy=impliedvol-premia]'))">
      <div class="font-serif text-2xl font-bold text-vr-text mb-1">Skew Momentum</div>
      <div class="text-vr-faint text-xs uppercase tracking-wide mb-4">Short ETH downside skew · long upside wings · monthly momentum</div>
      <div class="grid grid-cols-2 gap-3 mb-5 flex-1">
        <div><div class="font-serif text-xl font-bold text-vr-gold">+{S['avg_month'] / 150000 * 100:.1f}%</div><div class="text-vr-faint text-xs">Avg / Month (of $150k)</div></div>
        <div><div class="font-serif text-xl font-bold text-vr-gold">{S['sharpe']:.2f}</div><div class="text-vr-faint text-xs">Sharpe</div></div>
        <div><div class="font-serif text-xl font-bold text-vr-text">{S['calmar']:.2f}</div><div class="text-vr-faint text-xs">Return / Max DD</div></div>
        <div><div class="font-serif text-xl font-bold text-vr-text">&#8722;{abs(S['max_dd_pct']):.0f}%</div><div class="text-vr-faint text-xs">Max DD (of $150k)</div></div>
      </div>
      <span class="text-vr-gold text-xs font-semibold">View Strategy &#8594;</span>
    </div>'''
lst = lst[:cs] + ovc + lst[ce:]
desc = (f"Sells the expensive part of the ETH option market, crash protection 20% below spot, buys the cheap part, upside calls, and lets a monthly "
        f"trend rule pick which at-the-money option to sell. Weekly put ladder plus a monthly momentum sleeve on one Derive account, sized by implied volatility. "
        f"Hour-by-hour backtest {S['start'][:4]}&ndash;{S['end'][:4]} on a $150k account: {S['annual_pct']:.0f}% a year, Sharpe {S['sharpe']:.2f}, "
        f"largest drawdown ${abs(S['max_dd']) / 1000:.0f}k. <a href=\"/Strategies/SkewMomentum/status/\" class=\"text-vr-gold\">What is on now &#8594;</a>")
block = ('<div class="mb-10"><div class="flex items-center gap-2 mb-4"><span class="w-6 h-px bg-vr-gold"></span><span class="text-vr-gold text-xs font-semibold tracking-widest uppercase">Crypto Strategy</span></div>'
         '<h1 class="font-serif text-4xl md:text-5xl font-bold text-vr-text mb-4">Skew Momentum</h1><p class="text-vr-muted text-lg max-w-2xl leading-relaxed">' + desc + '</p></div>'
         '<iframe src="/Strategies/SkewMomentum/index.html" title="Skew Momentum strategy page" style="width:100%;height:1400px;border:1px solid #e5e5ee;border-radius:12px;background:#ffffff" '
         'onload="try{var d=this.contentWindow.document;this.style.height=(d.documentElement.scrollHeight+32)+&#39;px&#39;}catch(e){}"></iframe>')
cm = re.search(r"// 2026-09-20: ImpliedVol Premia \(crypto\).*?\n(?=_CONTENT\[\"impliedvol-premia\"\])", lst, re.S)
if cm:
    lst = lst[:cm.start()] + f"// {ST['asof'][:10]}: Skew Momentum (replaces ImpliedVol Premia, crypto). Pages: /Strategies/SkewMomentum/ (+status/), data at /data/skewmomentum*.json.\n// Rendered by BasisAnalysisByDeriveAPI skewmomentum/report.py + deploy.py.\n" + lst[cm.end():]
bm = re.search(r'_CONTENT\["impliedvol-premia"\] = \'.*?\';\n(_CONTENT\["skew-momentum"\] = _CONTENT\["impliedvol-premia"\];\n)?', lst, re.S)
assert bm, "description block not found"
lst = lst[:bm.start()] + "_CONTENT[\"impliedvol-premia\"] = '" + block + "';\n_CONTENT[\"skew-momentum\"] = _CONTENT[\"impliedvol-premia\"];\n" + lst[bm.end():]
assert "ImpliedVolETH/index.html" not in lst.split('_CONTENT["impliedvol-premia"] = ')[-1][:3000]
put("strategies/index.html", lst, "text/html; charset=utf-8")

# ---------------- pages, data, redirect, feed
put("Strategies/SkewMomentum/index.html", (SITE / "SkewMomentum.html").read_text(), "text/html; charset=utf-8")
put("Strategies/SkewMomentum/status/index.html", (SITE / "SkewMomentum_status.html").read_text(), "text/html; charset=utf-8")
put("Strategies/ImpliedVolETH/index.html", '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Skew Momentum — ZembiHF</title>'
    '<meta http-equiv="refresh" content="0; url=/Strategies/SkewMomentum/"><link rel="canonical" href="/Strategies/SkewMomentum/"></head>'
    '<body><p>This strategy was replaced by <a href="/Strategies/SkewMomentum/">Skew Momentum</a>.</p></body></html>', "text/html; charset=utf-8")
put("data/skewmomentum.json", (SITE / "data" / "skewmomentum.json").read_text(), "application/json")
put("data/skewmomentum_status.json", (SITE / "data" / "skewmomentum_status.json").read_text(), "application/json")
put("data/skewmomentum_trades.csv", (SITE / "data" / "skewmomentum_trades.csv").read_text(), "text/csv; charset=utf-8")
feed = json.loads(get("data/strategy_desk.json"))
feed.setdefault("strategies", {}).pop(OLD_ID, None)
feed["strategies"][NEW_ID] = {"status": "awaiting", "signal": {"text": ST["signal_text"], "as_of": ST["asof"][:10] + "T15:00:00+00:00"}}
feed["generated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
put("data/strategy_desk.json", json.dumps(feed, indent=1), "application/json")
if DRY:
    print("dry run: nothing uploaded, no invalidation")
    sys.exit(0)
inv = cf.create_invalidation(DistributionId=DIST, InvalidationBatch={"Paths": {"Quantity": 1, "Items": ["/*"]}, "CallerReference": stamp})
print("cloudfront invalidation", inv["Invalidation"]["Id"])
for _ in range(60):
    time.sleep(10)
    if cf.get_invalidation(DistributionId=DIST, Id=inv["Invalidation"]["Id"])["Invalidation"]["Status"] == "Completed":
        break


def fetch(path):
    try:
        r = urllib.request.urlopen(urllib.request.Request(HOST + path, headers={"Cache-Control": "no-cache", "User-Agent": "deploy-check"}), timeout=30)
        return r.status, r.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return e.code, ""


checks = {"/": ["sd-pfval-skew-momentum", "Skew Momentum", "!ImpliedVol Premia"], "/index.txt": ["sd-pfval-skew-momentum"],
          "/strategies/": ["Skew Momentum", "/Strategies/SkewMomentum/index.html"], "/Strategies/SkewMomentum/": ["Every position", "How it works"],
          "/Strategies/SkewMomentum/status/": ["Indicators we are waiting on", "What the book is playing"], "/data/strategy_desk.json": ["skew-momentum"],
          "/Strategies/ImpliedVolETH/": ["SkewMomentum"]}
ok = True
for path, marks in checks.items():
    code, body = fetch(path)
    bad = [m for m in marks if (m.startswith("!") and m[1:] in body) or (not m.startswith("!") and m not in body)]
    print(f"  {code} {path}" + (f"  FAILED: {bad}" if bad or code != 200 else "  ok"))
    ok &= code == 200 and not bad
print("VERIFIED" if ok else "CHECK FAILED")
