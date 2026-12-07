# SolarProof — verify a daily solar-output claim against real public weather

**One Intelligent Contract that turns a public weather record into an
agreed on-chain verdict on a solar installation's claimed daily output,
with no LLM and no off-chain oracle operator.**

Anyone submits a daily output claim for a solar installation: an
installation id, a date, the claimed energy in watt-hours, the installed
capacity in watts, and the site's latitude/longitude (an inverter-data URL
may be attached as supporting evidence). Anyone can then call
`verify(claim_id)`: GenLayer validators fetch the Open-Meteo archive for
that place and date and agree on the sunshine that day, and the contract
stores a verdict computed deterministically from what they agreed on.

This is a building block, not an app: no frontend, no token, no money moves.

## Live deployment (studionet, chain 61999)

- **Contract:** `0xC329455aA6103A53CB54743cD45049eAf49B92b5`
- **Explorer:** https://explorer-studio.genlayer.com/address/0xC329455aA6103A53CB54743cD45049eAf49B92b5
- **Deployer / owner:** `0xfD7d408f5Cc0A4d507bDc41c48B4A00A8C9Fc399`
- **Live check:** 4 of 4 pass (`live-check-results.json`, 2026-12-08) — PLAUSIBLE
  (2026-06-15, 30,000 Wh claimed, expected 44,306 Wh, max 59,075 Wh),
  IMPLAUSIBLE (2026-01-15, 50,000 Wh claimed, max 21,311 Wh), UNVERIFIABLE
  (2027-06-15, archive has no future data); every `verify` finalized with
  MAJORITY_AGREE and `recompute_verdict()` agrees with each stored verdict.
- **Superseded instance:** `0xDE19eE9B6c730f333117e87fD16D93Bd2059C71d` (deployed
  2026-12-07) — every `verify` failed there: its proposal carried a float
  (`radiation_mj`), which GenLayer's calldata encoding cannot carry, so the
  leader errored and validators disagreed on all three cases. Fixed by
  making the whole observation and verdict integer (radiation in 0.0001
  MJ/m² units, whole watt-hours); this instance is the fixed one. The v1
  deployment and live-check records are kept in
  `deployment-v1-superseded.json` / `live-check-results-v1.json`.

## How it works

`submit_claim(installation_id, date, claimed_wh, capacity_w, latitude,
longitude, inverter_url)` stores a claim. Latitude/longitude are strings
(the exact values that go into the Open-Meteo URL). The inverter URL is
optional and is never fetched by validators; it is claimant-supplied
evidence only. Anyone may submit any claim; submission proves nothing.

`verify(claim_id)` fetches the Open-Meteo archive daily record for the
claim's place and date:
`https://archive-api.open-meteo.com/v1/archive?latitude=…&longitude=…&start_date=<date>&end_date=<date>&daily=sunshine_duration,shortwave_radiation_sum&timezone=auto`

### Consensus rule

Validators agree on the *observation*, never on a verdict:

- **leader** fetches the URL and proposes the raw observation: the HTTP
  status, the sunshine duration in seconds, the shortwave radiation sum
  in MJ/m², and whether the record covers the claimed date. It has no
  verdict of its own to choose.
- **validator** fetches the same URL itself and accepts only if the proposal
  is exactly the observation its own fetch gives. A fetch that fails on
  both sides is itself an agreed observation (status 0, `data_ok` false).
- **contract** after consensus, deterministic code computes the verdict from
  the accepted observation and the claim, and stores it with the
  observation, so anyone can redo it with `recompute_verdict(id)`:
  - `expected_wh = capacity_w × sunshine_hours × 0.75`
  - `max_wh = capacity_w × sunshine_hours`
  - no usable record for the date → `UNVERIFIABLE`
  - `claimed_wh > max_wh` → `IMPLAUSIBLE`
  - `claimed_wh ≤ expected_wh × 1.1` → `PLAUSIBLE`
  - otherwise (above expected, below the physical max) → `IMPLAUSIBLE`

Why sunshine hours, not radiation: the verdict needs a physical upper
bound, and sunshine duration is the binding one — a panel cannot produce
more than its nameplate capacity times the hours the sun shone. The
radiation sum is recorded in every verification as an audit value (and
converted to Wh/m² in the record), but it does not drive the verdict.
Note the unit: Open-Meteo returns `shortwave_radiation_sum` in MJ/m², not
Wh/m² (Wh/m² = MJ/m² × 1,000,000 / 3,600).

Each verification is stored as
`{id, claim_id, installation_id, date, claimed_wh, capacity_w, verdict,
expected_wh, max_wh, status, sunshine_seconds, radiation_mj_x10000,
radiation_wh_m2, data_ok, verified_at}`. All numbers are integers: the
observation crosses GenLayer's consensus boundary, and the calldata
encoding it passes through has no float — radiation is recorded in units
of 0.0001 MJ/m² (19.27 MJ/m² → 192700, -10000 when the API omits it), and
expected/max energies are whole watt-hours.

### Views

- `get_claim(id)` / `get_claim_count()` — claims
- `get_verification(id)` / `list_verifications(limit)` — records, newest first
- `get_verification_count()` — number of verifications stored
- `recompute_verdict(id)` — the verdict recomputed from the stored
  observation and claim; it always equals the stored verdict
- `get_owner()` — the deployer address

## Live cases (real Open-Meteo values, Berlin 52.52 / 13.405, 5,000 W)

- **PLAUSIBLE** — 2026-06-15, claimed 30,000 Wh: sunshine 42,534 s,
  expected 44,306 Wh, max 59,075 Wh.
- **IMPLAUSIBLE** — 2026-01-15, claimed 50,000 Wh: sunshine 15,344 s,
  expected 15,983 Wh, max 21,311 Wh.
- **UNVERIFIABLE** — 2027-06-15, claimed 30,000 Wh: the archive has no
  future data (range ends 2026-12-07), so the fetch answers 400.

## What is NOT proven

- **Submission alone proves nothing.** Anyone can submit any claim for any
  installation; only a `PLAUSIBLE` verification means validators fetched
  the weather record for that place and date and found the claim within
  the physical bounds.
- **Verification is a point-in-time fact about one claimed day.** It does
  not prove the installation exists, that the claimant owns it, or that
  the inverter URL (claimant-supplied, never fetched) says what the
  claimant says it says.
- **The verdict is only as good as the weather record.** A site whose
  panels are shaded, dirty, or broken can produce far less than expected
  and still be `PLAUSIBLE`; the verdict judges the claim against the
  weather, not the installation's real output.
- **The 0.75 performance ratio is a fixed rule**, not a measured property
  of the installation. A genuinely excellent system on an exceptional day
  could in principle be judged `IMPLAUSIBLE` for exceeding it.

## Local checks

```sh
npm test        # pytest: pure helpers + gltest direct-mode contract tests
npm run lint    # genvm-lint check contracts/solarproof.py
```

`node_modules` is a symlink to the shared install in
`../genlayer-rainshield/node_modules` (genlayer-js 2.2.0) and `.venv` is a
symlink to `../genlayer-x402-marketplace/.venv`; no install step is needed
and none should be run without approval. `node --check` passes on all
scripts in `deploy/`.

## Deploy and live check (coordinator step)

```sh
PRIVATE_KEY=0x<testnet key> EXPECT_DEPLOYER=0x... node deploy/deploy.mjs
CONTRACT=0x<deployed instance> node deploy/live-check.mjs
```

`deploy.mjs` deploys only and writes `deployment.json` (resumable with
`CONTRACT=0x...`). `live-check.mjs` uses a throwaway account funded by the
Studio faucet, submits the three claims above, verifies each, reads all
three records back, and writes `live-check-results.json`. No private key
is needed for the live check.
