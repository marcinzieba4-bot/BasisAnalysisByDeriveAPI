# BasisAnalysisByDeriveAPI

Tooling to pull and analyse a [Derive](https://www.derive.xyz/) (formerly Lyra)
subaccount: positions, collaterals, equity, net delta, and a funding/basis view
for perps.

## The geo-block, and why you run this from the EU

Derive's API is now **v3** at `https://api.derive.xyz/v3` (the old
`api.lyra.finance` host is dead). It is behind Cloudflare and may geo/WAF-block
some egress regions; if every endpoint returns `HTTP 503`, run from an
unblocked region (e.g. an EU EC2 instance).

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
| `X-DeriveWallet`  | owner wallet address                                         |
| `X-DeriveTimestamp` | current UTC time in **milliseconds** (string)                |
| `X-DeriveSignature` | `personal_sign(timestamp)` by the session key (EIP-191)      |

If your account uses a different signing scheme, the script surfaces the raw
API error so it can be adjusted.

## Merging subaccounts safely (`derive_merge_plan.py`)

Read-only planner — public endpoints only, no key, moves nothing:

```bash
python3 derive_merge_plan.py --wallet 0xWALLET --dest 63779 --order 63914,74200
```

For each source subaccount it simulates the destination's margin after the
move, two ways:

- **at mark, cash later** — `private/transfer_positions` at mark prices, then
  `private/transfer_spot` for the cash. Between the two calls the destination
  holds the positions without the equity and can sit below maintenance margin.
- **equity bundled** — options at mark, the perp leg priced off mark by exactly
  the source's equity, so positions and equity land in one atomic call and the
  source ends at 0 USDC.

Rules of thumb it encodes: the destination is the subaccount holding non-USDC
collateral (collateral cannot ride along in a position transfer); pick the
order whose every step ends with initial margin >= 0; PM2 gives no BTC/ETH
offset, so a merge pools the buffer but does not create new margin.

Executing needs a session key *private* key with a `transfer` scope (deleting
emptied subaccounts needs `admin`).

There is no single call that moves positions *and* collateral: one
`transfer_positions` call is atomic for one source/destination pair, and
`transfer_spot` moves one asset per call. A source holding only positions plus
a USDC balance (or debt) still moves whole in one call via the leg pricing.

Not verified yet: whether transfer legs are bound by the RFQ price band (1.5%
spot shock for BTC/ETH). The planner prints a third line, *max shift inside RFQ
band*, for that case; the leftover USDC then follows with `transfer_spot`.
Test with one tiny off-mark leg first.
