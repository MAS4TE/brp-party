<!--
SPDX-FileCopyrightText: MAS4TE Developers

SPDX-License-Identifier: MIT
-->

# brp-party

Single FastAPI service for BRP schedule handling.

## Layout

```
./api/        # the service (entry: main.py)
  main.py     #   HTTP endpoints
  models.py   #   request/response schemas
  util.py     #   aggregation, validation, persistence
```

## Flow

1. After each market clearing, ASSUME sends the trades (buyer, seller, volume, each with
   a `trade_id`) to `POST /market_results`. The service stores them, so it knows who may
   store how much at whom.
2. A buyer sends its schedule with its blockchain address and the `trade_ids` it is made up
   of to `POST /power_request`. The service validates and aggregates it, assigns it to the
   sellers of these trades (share by matched volume of these trades; rejected if a trade is
   unknown, not the buyer's or does not cover the period), and persists it to SQLite.
   The buyer has one valid schedule value per time step: it may send its schedule in parts
   and change it until 15 minutes before a time step starts (real world); the answer names
   the first time step taken over (`accepted_from`).
3. The sellers poll `GET /power_request` (e.g. every 30 s) with their blockchain address and
   get their share of every valid time step they have not reported yet.
4. A seller drives its share and reports the actually driven schedule back to
   `POST /actual_schedule`, together with its `trade_ids`, in one or several reports. The
   service measures every time step against the seller's share of the schedule valid at
   that time step and returns the validation result synchronously.

## Setup

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

Optional: create a `.env` file in the repository root (loaded via `python-dotenv`); see
[`example.env`](example.env).

## Run

```bash
export POWER_REQUEST_PASSWORD=secret
export MARKET_RESULTS_PASSWORD=other-secret
export DB_PATH=database.db

uvicorn --app-dir ./api main:app --reload
```

Interactive API docs: `http://localhost:8000/docs`

See [api/README.md](api/README.md) for endpoint details.
