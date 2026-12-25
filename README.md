# BasisAnalysisByDeriveAPI

Tooling to pull and analyse a [Derive](https://www.derive.xyz/) (formerly Lyra)
subaccount: positions, collaterals, equity, net delta, and a funding/basis view
for perps.

## The geo-block, and why you run this from the EU

Derive's REST API (`https://api.lyra.finance`) is behind Cloudflare and
**geo/WAF-blocks some egress regions**. A US-based host currently gets
`HTTP 503` from Cloudflare for every endpoint, public ones included. Run this
from a region that is *not* blocked — e.g. one of the EU EC2 instances
(Stockholm / Paris) — and it works.

## Credentials

Derive private REST endpoints are authenticated by signing the request
timestamp with a **session key**: an Ethereum private key that the owner wallet
has registered on Derive (or the owner EOA key itself). The script reads this
key from the environment and **never prints it** — see `--key-env` / `--scan-env`
in `derive_portfolio.py`.

```bash
pip install -r requirements.txt

export DERIVE_PRIVATE_KEY=0x...        # registered session key (or owner EOA key)

python3 derive_portfolio.py \
  --wallet 0xfDB01a2b6c447F79c0DE5279bc42C1C4963867Bf \
  --subaccount 65812 \
  --json-out portfolio_65812.json
```

If the key lives in a differently-named env var, point at it with
`--key-env NAME`, or let the script find it with `--scan-env` (it reports only
the derived public address of each key-shaped value, never the key).

## Output

- A readable summary to stderr/stdout (equity, net delta, per-perp basis &
  annualised funding, options, collaterals).
- The full JSON (`analysis` + `raw_subaccount`) to stdout or `--json-out`.

## Auth scheme reference

Headers on each authenticated request:

| Header            | Value                                                        |
|-------------------|--------------------------------------------------------------|
| `X-LyraWallet`    | owner wallet address                                         |
| `X-LyraTimestamp` | current UTC time in **milliseconds** (string)                |
| `X-LyraSignature` | `personal_sign(timestamp)` by the session key (EIP-191)      |

If your account uses a different signing scheme, the script surfaces the raw
API error so it can be adjusted.

## Letting options expire against a perp: `expiry_perp_close.py`

Crypto options settle at 08:00 UTC to the 30-minute TWAP of the spot index, so an
ITM option's delta runs off linearly between 07:30 and 08:00. This tool closes the
perp that hedges the expiring ITM options in equal one-minute, reduce-only IOC
slices over that window. It never trades the options.

```bash
python3 expiry_perp_close.py --expiry 20261225 --account DERIVE_4842_API:61222 --plan   # sizes only
python3 expiry_perp_close.py --expiry 20261225 --account DERIVE_4842_API:61222          # dry run at 07:30
python3 expiry_perp_close.py --expiry 20261225 --account DERIVE_4842_API:61222 --live   # real orders
```

- Repeat `--account KEY_ENV:SUBACCOUNT` for more accounts; they run in parallel.
- Uses the v3 host (`api.derive.xyz/v3`) and `X-Derive*` headers. Orders go through the
  `derive-http-relay` Lambda (needs `AWS_Key` / `AWS_Pass`); keys never leave the machine.
- Restart-safe: fills are recounted from trade history by the order label `exp<expiry>`.
- Refuses a strike within 3% of the index, where the delta is not simply 0 or 1.
- Derive's pre-trade margin check overstates perp buybacks, so clips are kept small and
  shrink after a rejection.
- `python3 -m pytest tests` runs the offline tests (fake exchange and clock).
