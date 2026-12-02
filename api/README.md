<!--
SPDX-FileCopyrightText: MAS4TE Developers

SPDX-License-Identifier: MIT
-->

# api

FastAPI service under `./api/` with four endpoints:

- `POST /power_request` — accepts up to four timeseries of a buyer, validates them, sums
  them element-wise, and sets them as the buyer's schedule for these time steps, assigned
  to the sellers the buyer was matched with in the market. The buyer has one valid
  schedule value per time step and may change it until shortly before delivery.
- `GET /power_request` — polled by the sellers: their share of every valid time step they
  have not reported yet.
- `POST /actual_schedule` — accepts the schedule actually driven by a seller, validates
  it time step by time step against its share of the valid schedule, persists it, and
  returns the validation result.
- `POST /market_results` — accepts the trades of a market clearing from ASSUME and
  persists them.

## Installation

From the repository root:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

Optional: create a `.env` file in the repository root (loaded via `python-dotenv`).

## Configuration (environment variables)

| Variable | Required | Purpose |
| -------- | -------- | ------- |
| `POWER_REQUEST_PASSWORD` | yes | Password for HTTP Basic Auth of buyers and sellers |
| `MARKET_RESULTS_PASSWORD` | yes | HTTP Basic Auth password of ASSUME (username `assume`) at `POST /market_results` |
| `DB_PATH` | yes | SQLite database file |

[`example.env`](../example.env) lists them; copy it to `.env` in the repository root.

## Running

From the repository root:

```bash
export POWER_REQUEST_PASSWORD=secret
export MARKET_RESULTS_PASSWORD=other-secret
export DB_PATH=database.db

uvicorn --app-dir ./api main:app --reload
```

Interactive API docs: `http://localhost:8000/docs`

## Endpoint: `POST /power_request`

- **Authentication:** HTTP Basic Auth (username is ignored; password must match `POWER_REQUEST_PASSWORD`).
- **Body:** the buyer's `blockchain_address`, the `trade_ids` the schedule is made up of, 1–4 optional series (`eeg`, `wholesale`,
  `community`, `home`) plus `time_steps`.
- **Query parameter:** `is_real_world_test` (boolean, default `false`). When `true`, time
  steps that start within the next 15 minutes are fixed (see below).
- **Response:** `200 OK` with the first time step that was taken over:

```json
{"accepted_from": "2026-05-08T12:00:00"}
```

### Request body schema

```json
{
  "blockchain_address": "0x...",
  "trade_ids": [
    "0b6f5c1e-8a4d-4e7b-9f3a-2c1d5e6a7b80",
    "7d2e9a14-3b5c-4f60-8a1e-9c4b2d7f1a35"
  ],
  "time_steps": [
    "2026-05-08T12:00:00",
    "2026-05-08T12:15:00"
  ],
  "eeg": [0.0, 0.0],
  "wholesale": [0.02, 0.98],
  "community": [0.0, 0.0],
  "home": [0.0, 0.0]
}
```

At least one series must be present. Each provided series must have the same length as `time_steps`.

A request has no id: it only sets the buyer's schedule for its `time_steps` (see
[One valid schedule per time step](#one-valid-schedule-per-time-step)). The sellers get
their share by `GET /power_request` and report back with their `trade_ids`.

**Validation (always):**

- `time_steps` must be ISO 8601 datetimes, strictly increasing, with no duplicates.
  Ordering is checked on the parsed datetimes in UTC, so it holds across differing
  offsets (see [Time zone](#time-zone-all-times-are-utc)).
- Consecutive `time_steps` must be exactly 15 minutes apart.
- At least one series must be present.
- Series values must be finite numbers (`NaN` and `Infinity` are rejected).
- Series lengths must match `time_steps` (enforced by Pydantic and again in the handler).

**Validation (`is_real_world_test=true` only):**

- The first `time_step` must align to a quarter-hour (`:00`, `:15`, `:30`, `:45`, seconds and microseconds zero).
- At least one time step must start more than 15 minutes in the future (UTC); the
  earlier ones are fixed and skipped, see
  below. A request with only fixed time steps is rejected with `422`.

### Assignment to the sellers

The schedule is assigned from the market results stored by `POST /market_results`:

- `trade_ids` lists the trades of the buyer the schedule is made up of (see
  `POST /market_results`). The buyer does not need to know the sellers, and a
  schedule may span several trades, also with the same seller. At least one is required, no
  duplicates. A trade may be used by several requests, e.g. for different parts of its
  delivery period.
- Each trade must be a trade of the buyer (`buyer_address` = the buyer's
  `blockchain_address`) whose delivery period covers the whole schedule, i.e. `start_time` ≤ first
  `time_step` and last `time_step` + 15 min ≤ `end_time`. Otherwise the request is rejected
  with `422` naming the offending trades, and nothing is stored.
- Every seller of these trades gets a share of the schedule proportional to the
  `volume_kwh` of **these** trades (e.g. 1 kWh and 3 kWh → 25 % and 75 %). Other trades of the
  buyer are not considered.

### One valid schedule per time step

The buyer (same `blockchain_address`) has exactly one valid schedule value per time step.
A request sets the values of its `time_steps` and replaces what earlier requests set for
them; the other time steps of the earlier requests stay valid. So a buyer can send its
schedule in parts and change it as often as it likes, as long as the time steps are not
fixed yet:

- **Real world** (`is_real_world_test=true`): a time step is fixed once it starts within
  the next 15 minutes. Fixed time steps of a request are skipped and keep their valid
  value; the response's `accepted_from` names the first time step taken over. Example: at
  11:50, a request for 12:00–14:00 is taken over from 12:15, 12:00 keeps its value.
- **Simulation** (`is_real_world_test=false`): the simulated time lies in the past, so
  every time step can be changed at any time. Schedules a seller has already reported
  keep the result they were measured with.

Replacing is done on equal instants (UTC), so the requests of a buyer need the same
quarter-hour grid.

### Storage limits

The buyer's schedule must not store more or faster than its trades allow. Checked is the
schedule as it would be valid after the request, over the whole delivery period of the
request's trades, i.e. together with the valid time steps of earlier requests in that
period. The storage is empty at the start of the period (positive power charges, negative
power discharges). With `volume_kwh` and `c_rate` of the trades a time step is made up of
(1 kWh at c-rate 1 = 1 kW), summed over these trades:

- **Power:** in no time step may the schedule charge or discharge faster than
  `Σ volume × c_rate` (kW).
- **Energy:** the stored energy (cumulative power × 15 min) may not fall below empty and
  may not exceed `Σ volume` kWh in any time step.
- **End:** the storage has to be empty again after the last valid time step, i.e. the
  schedule discharges exactly what it charged.

Charging losses are not considered. Otherwise the request is rejected with `422` and
nothing is stored. The `actual_schedule` of each seller is checked against the power and
energy limits of its own trades (see below); it does not have to end empty, a shortfall
shows up as missing energy.

### SQLite persistence

On success, the request is stored in `DB_PATH`:

- `power_requests`: one row per request (`id` as internal key, `buyer_address`,
  `requested_at` UTC timestamp, `is_real_world_test`).
- `power_request_time_steps`: one row per time step the request set and that is still
  valid (`power_request_id`, `time_step`, `power_rate_w`). Per buyer and time step there
  is at most one row; a request left without time steps is deleted.
- `power_request_trades`: one row per trade the request is made up of
  (`power_request_id`, `trade_id`).

Shares and storage limits of the sellers are derived from the `trades` table. All rows are
written in one transaction; if it fails, nothing is stored. The internal `id` never leaves
the service.

### Time zone: all times are UTC

All times of the service are UTC, in every endpoint (`time_steps`, `start_time`,
`end_time`) and for the 15-minute rule of real-world schedules, whatever time zone the
server runs in:

- Values **without offset** are read as UTC (`2026-05-08T12:00:00` = 12:00 UTC). Send
  local times only with their offset.
- Values **with offset** are converted to UTC (`2026-05-08T14:00:00+02:00` and
  `2026-05-08T12:00:00Z` = 12:00 UTC).

Both may be mixed. The service stores and hands out every time as UTC in ISO 8601
without offset (`2026-05-08T12:00:00`), so one instant has exactly one spelling, and
sorting the strings also sorts them chronologically.

### Error responses

| Status | When |
| ------ | ---- |
| `401` | Invalid HTTP Basic password |
| `422` | Validation failed (body or `is_real_world_test` rules, e.g. all time steps fixed), or `trade_ids` unknown, not trades of the buyer, or not covering the taken-over time steps, or the resulting schedule exceeds the storage limits |
| `500` | `POWER_REQUEST_PASSWORD` not configured, or SQLite read/persist failed |

## Example: build a request with pandas

```python
import pandas as pd
import requests

timestamps = pd.date_range("2026-05-08T12:00:00", periods=4, freq="15min")
df = pd.DataFrame(
    {
        "eeg": [0.0, 0.1, 0.2, 0.0],
        "wholesale": [0.5, 0.5, 0.5, 0.5],
        "community": [0.0, 0.0, 0.0, 0.0],
        "home": [0.0, 0.0, 0.0, 0.0],
    },
    index=timestamps,
)

payload = {
    "blockchain_address": "0x...",
    "trade_ids": ["0b6f5c1e-8a4d-4e7b-9f3a-2c1d5e6a7b80"],
    "time_steps": [ts.isoformat() for ts in df.index],
    **{col: df[col].tolist() for col in df.columns},
}

response = requests.post(
    "http://localhost:8000/power_request",
    params={"is_real_world_test": False},
    auth=("brp", "secret"),
    json=payload,
)
response.raise_for_status()
```

### curl example

```bash
curl -u brp:secret \
  -X POST "http://localhost:8000/power_request" \
  -H "Content-Type: application/json" \
  -d '{
    "blockchain_address": "0x...",
    "trade_ids": ["0b6f5c1e-8a4d-4e7b-9f3a-2c1d5e6a7b80"],
    "time_steps": ["2026-05-08T12:00:00", "2026-05-08T12:15:00"],
    "eeg": [0.0, 0.0],
    "wholesale": [0.02, 0.98]
  }'
```

Real-world test mode:

```bash
curl -u brp:secret \
  -X POST "http://localhost:8000/power_request?is_real_world_test=true" \
  -H "Content-Type: application/json" \
  -d @payload.json
```

## Endpoint: `GET /power_request`

Polled by the sellers (e.g. every 30 s) to learn what they have to drive.

- **Authentication:** HTTP Basic Auth (username is ignored; password must match `POWER_REQUEST_PASSWORD`).
- **Query parameter:** `blockchain_address` of the seller.
- **Response:** `200 OK` with the valid time steps assigned to the seller that it has not
  yet validly reported via `POST /actual_schedule`, one entry per set of `trade_ids`.
  Since buyers may change their schedule until shortly before delivery, the values can
  change between two polls; always drive the latest ones. A time step disappears once it
  is reported. Time steps sent with `is_real_world_test=true` are left out once they are
  over (UTC). Simulated time steps
  lie in the past on purpose and stay in the list until they are reported or their
  market period is cleared again (see `POST /market_results`).

`trade_ids` are the seller's trades these time steps were assigned from; the seller
reports with exactly these to `POST /actual_schedule`. `time_steps` are sorted, but need
not be contiguous. `power_rate_w` is the seller's share of the requested power (W):

```json
[
  {
    "trade_ids": ["0b6f5c1e-8a4d-4e7b-9f3a-2c1d5e6a7b80"],
    "time_steps": ["2026-05-08T12:00:00", "2026-05-08T12:15:00"],
    "power_rate_w": [5.0, 245.0]
  }
]
```

| Status | When |
| ------ | ---- |
| `401` | Invalid HTTP Basic password |
| `422` | `blockchain_address` missing |
| `500` | SQLite read failed |

```bash
curl -u seller:secret "http://localhost:8000/power_request?blockchain_address=0x..."
```

## Endpoint: `POST /actual_schedule`

Reported by a seller after driving its share of a schedule. The service validates the
actually driven schedule time step by time step against the seller's share of the
buyer's schedule valid at that time step, stores it, and returns the validation result
synchronously. A seller may report any time steps within the delivery period of its
trades, in one or several reports (e.g. every hour), but each time step only once.

- **Authentication:** HTTP Basic Auth (username is ignored; password must match `POWER_REQUEST_PASSWORD`).
- **Body:** the seller's `blockchain_address`, `trade_ids`, `time_steps`, and `power_rate_w` (equal lengths).
- **Response:** `200 OK` with the validation result as JSON.

### Request body schema

```json
{
  "blockchain_address": "0x...",
  "trade_ids": ["0b6f5c1e-8a4d-4e7b-9f3a-2c1d5e6a7b80"],
  "time_steps": ["2026-05-08 12:00:00", "2026-05-08 12:15:00"],
  "power_rate_w": [5.0, 245.0]
}
```

- `trade_ids` are the seller's trades as handed out by `GET /power_request`: all must be
  trades of this seller with the same buyer, and their delivery period must cover the
  `time_steps`. If the buyer's valid schedule assigned a time step to the seller from other
  trades, the report is invalid.
- `time_steps` must be strictly increasing and not reported before (for these
  `trade_ids`). A time step for which the buyer has no valid schedule counts as requested
  0 W.

The comparison is made in UTC (see [Time zone](#time-zone-all-times-are-utc)), not on the raw text, so any
ISO 8601 spelling of the right instant is accepted — `T` or a space as separator, and any
UTC offset. A timestamp that cannot be parsed as ISO 8601 is reported as a validation
error (`200 OK` with `valid: false`), not as a `422`.

### Response

On success:

```json
{
  "valid": true,
  "errors": [],
  "missing_energy_wh": 0.0
}
```

On business-validation failure (unknown trades, trades not of this seller or of several
buyers, time steps outside the delivery period or already reported, time steps assigned
from other trades, power or energy above what the seller's trades allow) — still
`200 OK`:

```json
{
  "valid": false,
  "errors": ["Time steps already reported: [...]."]
}
```

`missing_energy_wh` is the missing discharge energy (Wh) summed over the reported time
steps where the seller's share of the requested power is negative and the actual power
is below it (see `missing_energy_wh` in `util.py`). The power and energy limits are
checked together with the time steps the seller reported before for these trades.

### SQLite persistence

What gets stored in the table `reported_schedules` at `DB_PATH` depends on the validation
outcome:

- **Valid:** one row per time step, with `time_step`, `power_rate_w` (actual),
  `requested_power_rate_w` (the seller's share it was measured against, as valid when
  reported) and the per-timestep `missing_energy_wh`.
- **Invalid:** a single summary row with `time_step`/`power_rate_w`/
  `requested_power_rate_w`/`missing_energy_wh` set to `NULL` and `validation_errors`
  filled in.

All rows have `seller_address`, `trade_ids` as sorted JSON list, `received_at` (UTC
timestamp of this submission), and `valid`. Reports are kept when the buyer changes its
schedule afterwards; they are only deleted with their market result (see
`POST /market_results`).

### Error responses

| Status | When |
| ------ | ---- |
| `401` | Invalid HTTP Basic password |
| `422` | Body does not match the schema (e.g. `power_rate_w`/`time_steps` length mismatch) |
| `200` with `valid: false` | See above, or an unparseable timestamp |
| `500` | SQLite read/persist failed |

### curl example

```bash
curl -u bob:secret \
  -X POST "http://localhost:8000/actual_schedule" \
  -H "Content-Type: application/json" \
  -d '{
    "blockchain_address": "0x...",
    "trade_ids": ["0b6f5c1e-8a4d-4e7b-9f3a-2c1d5e6a7b80"],
    "time_steps": ["2026-05-08 12:00:00", "2026-05-08 12:15:00"],
    "power_rate_w": [5.0, 245.0]
  }'
```

## Endpoint: `POST /market_results`

Sent by ASSUME after every clearing of the battery market. Tells the service who may
store how much at whom, and for which delivery period.

- **Authentication:** HTTP Basic Auth with username `assume` and password `MARKET_RESULTS_PASSWORD`.
- **Body:** `market_id`, the delivery period of the cleared product (`start_time`,
  `end_time`), and the list of `trades`. The list is empty if nothing was traded.
- **Response:** `200 OK` with the number of stored trades.

### Request body schema

```json
{
  "market_id": "BatteryMarket",
  "start_time": "2023-05-09T01:00:00",
  "end_time": "2023-05-16T01:00:00",
  "trades": [
    {
      "trade_id": "0b6f5c1e-8a4d-4e7b-9f3a-2c1d5e6a7b80",
      "buyer_address": "0x...",
      "seller_address": "0x...",
      "volume_kwh": 0.5,
      "price": 0.15,
      "c_rate": 1
    },
    {
      "trade_id": "7d2e9a14-3b5c-4f60-8a1e-9c4b2d7f1a35",
      "buyer_address": "0x...",
      "seller_address": "0x...",
      "volume_kwh": 1.5,
      "price": 0.15,
      "c_rate": 1
    }
  ]
}
```

Each trade appears once, with buyer and seller. `volume_kwh` (positive) is what the buyer
may store at the seller, `c_rate` (default 1) the charge/discharge power in relation to it
(1 kWh at c-rate 1 = 1 kW). `trade_id`s must be unique; `start_time` must be before
`end_time`.

### Response

```json
{
  "market_id": "BatteryMarket",
  "stored_trades": 2
}
```

### SQLite persistence

Each trade is stored as one row in the table `trades` (`trade_id`, `market_id`,
`start_time`, `end_time`, `buyer_address`, `seller_address`, `volume_kwh`, `price`,
`c_rate`, `received_at`). `start_time`/`end_time` are stored as UTC, see
[Time zone](#time-zone-all-times-are-utc) above.

A result for a `market_id` and delivery `start_time` that is already stored (e.g. from a
re-run of the simulation) is replaced, not added to, also if the new result has no
trades. Everything that belongs to the old trades is reset with it: the buyers'
schedules made up of them and the schedules the sellers reported for them. Buyers and
sellers have to send them again. Deletes and insert happen in one transaction.

### Error responses

| Status | When |
| ------ | ---- |
| `401` | Invalid HTTP Basic username or password |
| `422` | Body does not match the schema |
| `500` | SQLite persist failed |
