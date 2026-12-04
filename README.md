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

## Merging subaccounts (`derive_merge.py`, Derive v3 API)

`derive_merge.py` moves a whole subaccount into another one on the v3 API
(`https://api.derive.xyz/v3`, `X-Derive*` headers, EIP-712 signed actions).

- All positions move in **one** `private/transfer_positions` call (atomic).
- Leg prices are set so the cash paid to the source exactly repays its USDC
  debt plus a small buffer, so the source's equity travels with its risk in
  the same trade. Neither side is ever left with risk but no equity.
- Before sending, `private/get_margin` is asked for both sides' post-trade
  margin, and `private/transfer_positions_debug` checks the signatures.
  The script refuses if the source would end insolvent or the target's
  maintenance or initial margin would get worse.
- The leftover buffer is swept with `private/transfer_spot`.
- Default is a dry run; add `--execute` to send.

```bash
python3 derive_merge.py --key-env DERIVE_X_API --relay status
python3 derive_merge.py --key-env DERIVE_X_API --relay merge --src 74200 --dst 63914            # dry run
python3 derive_merge.py --key-env DERIVE_X_API --relay merge --src 74200 --dst 63914 --execute
python3 derive_merge.py --key-env DERIVE_X_API --relay sweep --src 83618 --dst 63779 --execute  # spot only
```

`--relay` sends requests through the `derive-v3-relay` AWS Lambda
(eu-north-1, invoked with IAM credentials from `AWS_Key` / `AWS_Pass`, no
public URL). Requests are signed locally; the Lambda holds no keys and only
forwards to `api.derive.xyz/v3`. Without `--relay` the script calls the API
directly.

Limits: one transfer carries legs of a single currency (RFQ rule), and a
source holding non-USDC collateral behind open positions is refused, because
that collateral cannot move in the same atomic step.

Note: `private/get_margin` does not model perp settlement. A real trade
settles the perp's whole unsettled value into USDC; the script accounts for
that itself.
