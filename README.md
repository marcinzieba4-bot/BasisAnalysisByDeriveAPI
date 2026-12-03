# BasisAnalysisByDeriveAPI

Tooling to pull and analyse a [Derive](https://www.derive.xyz/) (formerly Lyra)
subaccount: positions, collaterals, equity, net delta, and a funding/basis view
for perps.

## API host (v3) and the AWS relay

Derive's REST API is now **`https://api.derive.xyz/v3`** with `X-DeriveWallet` /
`X-DeriveTimestamp` / `X-DeriveSignature` headers. The old `api.lyra.finance`
host returns Cloudflare 521/522 from everywhere (as of 2026-12-03) and must not
be used. Cloudflare also bans the default `Python-urllib` user-agent; send a
client UA (the `python-requests` default works).

Because some egress regions are blocked, requests can be routed through a
stateless AWS Lambda relay, `derive-http-relay` in **eu-north-1**
(`derive_relay_lambda.py`, role `TestLayer_Fct-role-zvxmu7zu`). It only
forwards `{path, headers, body}` to `api.derive.xyz/v3`; all signing happens
locally, so no key is ever on AWS.

## Placing orders: `derive_order.py`

```bash
export DERIVE_4842_API=0x...   # session key; wallet 0x2920…4842, funded subaccount 61222
export AWS_Key=... AWS_Pass=...

python3 derive_order.py --key-env DERIVE_4842_API --instrument ETH-PERP \
    --direction buy --amount 0.1 --dry-run     # signs + checks with private/order_debug
python3 derive_order.py --key-env DERIVE_4842_API --instrument ETH-PERP \
    --direction buy --amount 0.1               # places a market/IOC order
```

Signing uses the official `derive_action_signing` package with the v3 mainnet
constants (`DOMAIN_SEPARATOR 0xda61…fe19`, `ACTION_TYPEHASH 0x4d7a…af17`,
`TRADE_MODULE 0xB8D2…5e7b`). Nonce = server ms × 1e6 + 6 random digits.
Known keys: `DERIVE_4842_API` → wallet …4842 (sub 61222 "WstETH check");
`DERIVE_67BF_API` → wallet …67Bf (sub 65812).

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
| `X-DeriveWallet`    | owner (Derive smart-contract) wallet address               |
| `X-DeriveTimestamp` | current UTC time in **milliseconds** (string)              |
| `X-DeriveSignature` | `personal_sign(timestamp)` by the session key (EIP-191)    |

If your account uses a different signing scheme, the script surfaces the raw
API error so it can be adjusted.

## Liquidation headroom: `derive_liq_headroom.py`

Estimates, per subaccount, how much ETH-PERP can be bought while the downside
liquidation point stays at or below a target ETH price, plus the buy size Derive
accepts right now on initial margin. Uses `private/get_margin` simulations for
the requirement change and Black-76 repricing of the book at the target spot;
prints Derive's own reported liquidation price next to the model's as a check.

```bash
python3 derive_liq_headroom.py --key-env DERIVE_67BF_API --target 1100
```
