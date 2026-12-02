# SPDX-FileCopyrightText: MAS4TE Developers
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from itertools import accumulate

import pandas as pd

from models import (
    SERIES_NAMES,
    TIME_STEP,
    ActualSchedulePayload,
    MarketResultsPayload,
    PowerRequestPayload,
)

logger = logging.getLogger(__name__)

# relative slack for the storage limits, so float rounding does not reject a schedule
# that sits exactly on the limit
LIMIT_TOLERANCE = 1e-9


def require_env_vars(name_value_pairs: list[tuple[str, str | None]]) -> None:
    missing = [name for name, value in name_value_pairs if not value]
    if missing:
        raise SystemExit(
            f"Missing required environment variables: {', '.join(missing)}"
        )


def canonical_time_steps(time_steps: Sequence[datetime | str]) -> list[str]:
    """Render timestamps in the one textual form used on the wire, in the database and
    for every comparison.

    Accepts datetimes as well as strings in any ISO 8601 spelling (``T`` or a space as
    separator, any offset); accepting all of them is what makes comparisons independent
    of how the sender wrote them. Timezone-aware values are converted to UTC so that two
    spellings of the same instant produce the same string. Naive values stay naive:
    their zone is unknown and must not be invented. The result is ISO 8601, so sorting
    the strings lexicographically also sorts them chronologically.

    Raises ValueError naming the offending value if a string is not ISO 8601.
    """
    canonical = []
    for step in time_steps:
        if isinstance(step, str):
            try:
                step = datetime.fromisoformat(step)
            except ValueError as exc:
                raise ValueError(
                    f"time_steps contains a value that is not an ISO 8601 datetime: {step!r}."
                ) from exc
        if step.tzinfo is not None:
            step = step.astimezone(timezone.utc)
        canonical.append(step.isoformat())
    return canonical


def aggregate_power_series(payload: PowerRequestPayload) -> tuple[list[str], list[float]]:
    """Sum provided series per timestep and convert aggregated power from kW to W."""
    series_dict = {
        name: getattr(payload, name)
        for name in SERIES_NAMES
        if getattr(payload, name) is not None
    }
    df = pd.DataFrame(series_dict, index=payload.time_steps)
    aggregated_kw = df.sum(axis=1)
    power_rate_w = (aggregated_kw * 1000).tolist()
    return canonical_time_steps(payload.time_steps), power_rate_w


def is_quarter_hour_aligned(dt: datetime) -> bool:
    return dt.minute % 15 == 0 and dt.second == 0 and dt.microsecond == 0


def validate_real_world_test(payload: PowerRequestPayload) -> None:
    """Raise ValueError when real-world test constraints are not met."""
    start_time = payload.time_steps[0]
    end_time = payload.time_steps[-1]

    if not is_quarter_hour_aligned(start_time):
        raise ValueError(
            "start_time must be aligned to a quarter-hour (:00, :15, :30, :45)."
        )
    if len(payload.time_steps) > 1 and start_time >= end_time:
        raise ValueError("start_time must be strictly before end_time.")
    now = datetime.now(tz=start_time.tzinfo) if start_time.tzinfo else datetime.now()
    if start_time <= now + timedelta(minutes=15):
        raise ValueError("start_time must be more than 15 minutes in the future.")


# trade_id -> (volume in kWh, c_rate)
Trades = dict[str, tuple[float, float]]


def create_tables(conn: sqlite3.Connection) -> None:
    create_trades_table(conn)
    conn.executescript("""
        -- schedule of a buyer, made up of some of its trades
        CREATE TABLE IF NOT EXISTS power_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            buyer_address TEXT,
            requested_at TEXT,
            is_real_world_test INTEGER
        );
        CREATE TABLE IF NOT EXISTS power_request_time_steps (
            power_request_id INTEGER,
            time_step TEXT,
            power_rate_w REAL
        );
        CREATE TABLE IF NOT EXISTS power_request_trades (
            power_request_id INTEGER,
            trade_id TEXT
        );
        -- schedules actually driven by the sellers; power_request_id is NULL if the
        -- report matched no request
        CREATE TABLE IF NOT EXISTS reported_schedules (
            power_request_id INTEGER,
            seller_address TEXT,
            trade_ids TEXT,
            time_step TEXT,
            power_rate_w REAL,
            missing_energy_wh REAL,
            received_at TEXT,
            valid INTEGER,
            validation_errors TEXT
        );
    """)
    conn.commit()


def create_trades_table(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            trade_id TEXT PRIMARY KEY,
            market_id TEXT,
            start_time TEXT,
            end_time TEXT,
            buyer_address TEXT,
            seller_address TEXT,
            volume_kwh REAL,
            price REAL,
            c_rate REAL,
            received_at TEXT
        )
    """)
    conn.commit()


def write_market_results_to_db(
    conn: sqlite3.Connection, payload: MarketResultsPayload
) -> None:
    """Store one row per trade.

    A result for a market and delivery period that is already stored (e.g. from a
    re-run of the simulation) replaces the stored one, also if the new result has
    no trades. The power requests made up of the old trades are deleted with them,
    since their assignment is outdated.
    """
    received_at = datetime.now(timezone.utc).isoformat()
    start_time, end_time = canonical_time_steps([payload.start_time, payload.end_time])
    market_period = (payload.market_id, start_time)

    outdated_requests = [
        row[0]
        for row in conn.execute(
            """
            SELECT DISTINCT rt.power_request_id
            FROM power_request_trades rt JOIN trades t ON t.trade_id = rt.trade_id
            WHERE t.market_id = ? AND t.start_time = ?
            """,
            market_period,
        )
    ]
    _delete_power_requests(conn, outdated_requests)
    conn.execute(
        "DELETE FROM trades WHERE market_id = ? AND start_time = ?",
        market_period,
    )
    conn.executemany(
        """
        INSERT INTO trades
        (trade_id, market_id, start_time, end_time, buyer_address, seller_address,
         volume_kwh, price, c_rate, received_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                str(trade.trade_id),
                payload.market_id,
                start_time,
                end_time,
                trade.buyer_address,
                trade.seller_address,
                trade.volume_kwh,
                trade.price,
                trade.c_rate,
                received_at,
            )
            for trade in payload.trades
        ],
    )
    conn.commit()


def _delete_power_requests(conn: sqlite3.Connection, request_ids: list[int]) -> None:
    placeholders = ", ".join("?" * len(request_ids))
    for table, column in (
        ("power_request_time_steps", "power_request_id"),
        ("power_request_trades", "power_request_id"),
        ("power_requests", "id"),
    ):
        conn.execute(
            f"DELETE FROM {table} WHERE {column} IN ({placeholders})", request_ids
        )


def find_seller_trades(
    conn: sqlite3.Connection,
    buyer_address: str,
    time_steps: list[str],
    trade_ids: Sequence[str],
) -> dict[str, Trades]:
    """The given trades of the buyer, grouped by seller.

    Raises ValueError listing every trade that is unknown, is not a trade of this
    buyer, or whose delivery period does not cover all time_steps.
    """
    first_step = datetime.fromisoformat(time_steps[0])
    last_step_end = datetime.fromisoformat(time_steps[-1]) + TIME_STEP

    rows = conn.execute(
        f"""
        SELECT trade_id, seller_address, volume_kwh, c_rate, start_time, end_time
        FROM trades
        WHERE buyer_address = ? AND trade_id IN ({", ".join("?" * len(trade_ids))})
        """,
        (buyer_address, *trade_ids),
    ).fetchall()
    buyer_trades = {row[0]: row[1:] for row in rows}

    errors = []
    seller_trades: dict[str, Trades] = {}
    for trade_id in trade_ids:
        if trade_id not in buyer_trades:
            errors.append(
                f"Trade {trade_id!r} is unknown or not a trade of "
                f"blockchain_address {buyer_address!r}."
            )
            continue
        seller, volume, c_rate, start_time, end_time = buyer_trades[trade_id]
        try:
            is_covered = datetime.fromisoformat(
                start_time
            ) <= first_step and last_step_end <= datetime.fromisoformat(end_time)
        except TypeError:
            # tz-aware schedule vs. tz-naive market result (or vice versa)
            is_covered = False
        if not is_covered:
            errors.append(
                f"Delivery period of trade {trade_id!r} does not cover the schedule."
            )
            continue
        seller_trades.setdefault(seller, {})[trade_id] = (volume, c_rate)
    if errors:
        raise ValueError(" ".join(errors))
    return seller_trades


def seller_shares(seller_trades: dict[str, Trades]) -> dict[str, float]:
    """Share of the schedule each seller fulfils, by matched volume of its trades."""
    seller_volumes = {
        seller: trade_limits(trades)[0] for seller, trades in seller_trades.items()
    }
    total_volume = sum(seller_volumes.values())
    return {
        seller: volume / total_volume for seller, volume in seller_volumes.items()
    }


def write_power_request_to_db(
    conn: sqlite3.Connection,
    buyer_address: str,
    time_steps: list[str],
    power_rate_w: list[float],
    trade_ids: Sequence[str],
    is_real_world_test: bool,
) -> None:
    """Store the requested schedule and the trades it is made up of.

    The new schedule replaces the buyer's older requests where they overlap: their
    time_steps that the new one also covers are deleted, the others stay. Requests
    left without time_steps are deleted.
    """
    cur = conn.cursor()
    buyer_requests = "SELECT id FROM power_requests WHERE buyer_address = ?"
    cur.execute(
        f"""
        DELETE FROM power_request_time_steps
        WHERE power_request_id IN ({buyer_requests})
          AND time_step IN ({", ".join("?" * len(time_steps))})
        """,
        (buyer_address, *time_steps),
    )
    if cur.rowcount:
        logger.info(
            "New power request of blockchain_address=%s replaces %d time steps of older requests",
            buyer_address,
            cur.rowcount,
        )
        emptied = [
            row[0]
            for row in cur.execute(
                f"""
                SELECT id FROM ({buyer_requests}) r
                WHERE NOT EXISTS (SELECT 1 FROM power_request_time_steps s
                                  WHERE s.power_request_id = r.id)
                """,
                (buyer_address,),
            ).fetchall()
        ]
        _delete_power_requests(conn, emptied)

    cur.execute(
        """
        INSERT INTO power_requests (buyer_address, requested_at, is_real_world_test)
        VALUES (?, ?, ?)
        """,
        (buyer_address, datetime.now(timezone.utc).isoformat(), is_real_world_test),
    )
    request_id = cur.lastrowid
    cur.executemany(
        """
        INSERT INTO power_request_time_steps (power_request_id, time_step, power_rate_w)
        VALUES (?, ?, ?)
        """,
        [(request_id, step, power) for step, power in zip(time_steps, power_rate_w)],
    )
    cur.executemany(
        "INSERT INTO power_request_trades (power_request_id, trade_id) VALUES (?, ?)",
        [(request_id, trade_id) for trade_id in trade_ids],
    )
    conn.commit()


def trade_limits(trades: Trades) -> tuple[float, float]:
    """Storage the trades allow: capacity (kWh) and maximum charge/discharge
    power (W), which is the volume times the c_rate of each trade."""
    volume_kwh = sum(volume for volume, _ in trades.values())
    max_power_w = sum(volume * c_rate for volume, c_rate in trades.values()) * 1000
    return volume_kwh, max_power_w


def check_storage_limits(
    power_rate_w: Sequence[float],
    volume_kwh: float,
    max_power_w: float,
    must_end_empty: bool,
) -> list[str]:
    """Errors if the schedule stores more or faster than the awarded trades allow.

    The storage is empty at the start of the schedule. Positive power charges,
    negative power discharges. Charging losses are not considered.

    - power: charging or discharging faster than ``max_power_w`` in any time step
    - energy: the stored energy (cumulative power × 15 min) falls below empty or
      exceeds ``volume_kwh`` in any time step
    - end: with ``must_end_empty``, the storage has to be empty again at the end
    """
    errors = []
    peak_w = max(abs(p) for p in power_rate_w)
    if peak_w > max_power_w * (1 + LIMIT_TOLERANCE):
        errors.append(
            f"Power of {peak_w:.1f} W exceeds the maximum of {max_power_w:.1f} W "
            f"allowed by the awarded volume and c_rate."
        )
    step_hours = TIME_STEP / timedelta(hours=1)
    stored_wh = list(accumulate((p * step_hours for p in power_rate_w)))
    capacity_wh = volume_kwh * 1000
    # slack for float rounding, relative to the capacity
    slack_wh = capacity_wh * LIMIT_TOLERANCE + 1e-6
    if min(stored_wh) < -slack_wh:
        errors.append(
            f"Schedule discharges {-min(stored_wh) / 1000:.3f} kWh more than it "
            f"has charged, the storage starts empty."
        )
    if max(stored_wh) > capacity_wh + slack_wh:
        errors.append(
            f"Stored energy of {max(stored_wh) / 1000:.3f} kWh exceeds the "
            f"awarded {volume_kwh:.3f} kWh."
        )
    if must_end_empty and abs(stored_wh[-1]) > slack_wh:
        errors.append(
            f"Storage must be empty at the end of the schedule, but "
            f"{stored_wh[-1] / 1000:.3f} kWh remain."
        )
    return errors


def _request_seller_trades(
    conn: sqlite3.Connection, request_id: int
) -> dict[str, Trades]:
    """Trades the request is made up of, grouped by seller."""
    seller_trades: dict[str, Trades] = {}
    for trade_id, seller, volume, c_rate in conn.execute(
        """
        SELECT t.trade_id, t.seller_address, t.volume_kwh, t.c_rate
        FROM power_request_trades rt JOIN trades t ON t.trade_id = rt.trade_id
        WHERE rt.power_request_id = ?
        """,
        (request_id,),
    ):
        seller_trades.setdefault(seller, {})[trade_id] = (volume, c_rate)
    return seller_trades


def read_requested_schedule(conn: sqlite3.Connection, request_id: int) -> pd.DataFrame:
    return pd.read_sql_query(
        """
        SELECT time_step AS time_steps, power_rate_w
        FROM power_request_time_steps
        WHERE power_request_id = ?
        ORDER BY time_step
        """,
        conn,
        params=(request_id,),
    )


def get_open_schedules(conn: sqlite3.Connection, seller_address: str) -> list[dict]:
    """Schedules assigned to the seller that it has not validly reported yet,
    each scaled to the seller's share.

    Real-world schedules whose last time step is over are left out; simulated ones
    lie in the past on purpose and stay until they are reported.
    """
    requests = conn.execute(
        """
        SELECT DISTINCT r.id, r.is_real_world_test
        FROM power_requests r
        JOIN power_request_trades rt ON rt.power_request_id = r.id
        JOIN trades t ON t.trade_id = rt.trade_id
        WHERE t.seller_address = ?
          AND NOT EXISTS (
              SELECT 1 FROM reported_schedules s
              WHERE s.power_request_id = r.id
                AND s.seller_address = t.seller_address
                AND s.valid = 1
          )
        ORDER BY r.id
        """,
        (seller_address,),
    ).fetchall()

    open_schedules = []
    for request_id, is_real_world_test in requests:
        schedule = read_requested_schedule(conn, request_id)
        if is_real_world_test:
            last_step = datetime.fromisoformat(schedule["time_steps"].iloc[-1])
            now = (
                datetime.now(tz=last_step.tzinfo)
                if last_step.tzinfo
                else datetime.now()
            )
            if last_step + TIME_STEP <= now:
                continue
        seller_trades = _request_seller_trades(conn, request_id)
        share = seller_shares(seller_trades)[seller_address]
        open_schedules.append(
            {
                "trade_ids": sorted(seller_trades[seller_address]),
                "time_steps": schedule["time_steps"].tolist(),
                "power_rate_w": (schedule["power_rate_w"] * share).tolist(),
            }
        )
    return open_schedules


def write_reported_schedule_to_db(
    conn: sqlite3.Connection,
    request_id: int | None,
    payload: ActualSchedulePayload,
    received_at: str,
    schedule: pd.DataFrame | None,
    errors: list[str],
) -> None:
    """Valid: one row per timestep, including the per-timestep missing energy.
    Invalid: a single summary row with the validation errors."""
    common = (
        request_id,
        payload.blockchain_address,
        json.dumps(sorted(str(t) for t in payload.trade_ids)),
    )
    if schedule is None:
        rows = [(*common, None, None, None, received_at, 0, json.dumps(errors))]
    else:
        rows = [
            (*common, time_step, power_rate_w, missing_energy_wh, received_at, 1, "[]")
            for time_step, power_rate_w, missing_energy_wh in schedule[
                ["time_steps", "power_rate_w", "missing_energy_wh"]
            ].itertuples(index=False, name=None)
        ]
    conn.executemany(
        """
        INSERT INTO reported_schedules
        (power_request_id, seller_address, trade_ids, time_step, power_rate_w,
         missing_energy_wh, received_at, valid, validation_errors)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    conn.commit()


def calc_missing_energy_timeseries(
    actual_schedule: pd.DataFrame,
    requested_schedule: pd.DataFrame,
) -> pd.DataFrame:
    """Per-timestep missing discharge energy (Wh) where requested power is negative
    and actual power under-delivers it."""
    actual = actual_schedule.sort_values("time_steps").reset_index(drop=True)
    requested = requested_schedule.sort_values("time_steps").reset_index(drop=True)

    merged = actual.merge(
        requested,
        on="time_steps",
        suffixes=("_actual", "_requested"),
    )
    diff = merged["power_rate_w_requested"] - merged["power_rate_w_actual"]
    is_underdelivered_discharge = (merged["power_rate_w_requested"] < 0) & (diff < 0)
    step_hours = TIME_STEP / timedelta(hours=1)
    missing_energy_wh = (diff.abs() * step_hours).where(
        is_underdelivered_discharge, 0.0
    )

    return pd.DataFrame(
        {
            "time_steps": merged["time_steps"],
            "power_rate_w": merged["power_rate_w_actual"],
            "missing_energy_wh": missing_energy_wh,
        }
    )


def find_power_request(
    conn: sqlite3.Connection, trade_ids: Sequence[str], first_time_step: str
) -> int | None:
    """The request made up of any of these trades that covers first_time_step.

    There is at most one: a trade belongs to exactly one buyer, and a buyer has at
    most one request per time step, since a newer request replaces older ones.
    """
    row = conn.execute(
        f"""
        SELECT rt.power_request_id
        FROM power_request_trades rt
        JOIN power_request_time_steps s ON s.power_request_id = rt.power_request_id
        WHERE rt.trade_id IN ({", ".join("?" * len(trade_ids))}) AND s.time_step = ?
        """,
        (*trade_ids, first_time_step),
    ).fetchone()
    return row[0] if row else None


def validate_actual_schedule(
    conn: sqlite3.Connection, payload: ActualSchedulePayload
) -> dict:
    """Validate a seller's actual schedule against its share of the requested one,
    which is found by the seller's trade_ids and the time_steps.

    The payload is already schema-validated by FastAPI/Pydantic. Business-level
    validation outcomes (no matching request, time_steps mismatch, ...) are returned
    as ``valid: false`` results; database failures propagate to the caller as
    exceptions.

    On success, a per-timestep timeseries (including missing energy) is persisted.
    On failure, only a single summary row with the validation errors is persisted.
    """
    received_at = datetime.now(timezone.utc).isoformat()
    seller = payload.blockchain_address
    trade_ids = sorted(str(t) for t in payload.trade_ids)

    def invalid(request_id: int | None, errors: list[str]) -> dict:
        write_reported_schedule_to_db(
            conn, request_id, payload, received_at, None, errors
        )
        return {"valid": False, "errors": errors}

    # Compare canonical forms, not raw text: the seller may spell a timestamp
    # differently and still mean the same instant. An unparseable timestamp is a
    # validation outcome, not a server error.
    try:
        actual_time_steps = canonical_time_steps(payload.time_steps)
    except ValueError as exc:
        return invalid(None, [str(exc)])
    if not actual_time_steps:
        return invalid(None, ["time_steps must not be empty."])

    request_id = find_power_request(conn, trade_ids, actual_time_steps[0])
    if request_id is None:
        return invalid(
            None,
            [
                f"No requested schedule found for trade_ids {trade_ids} "
                f"starting at {actual_time_steps[0]!r}."
            ],
        )

    seller_trades = _request_seller_trades(conn, request_id)
    requested_schedule = read_requested_schedule(conn, request_id)
    errors: list[str] = []
    if seller not in seller_trades:
        errors.append(
            f"The requested schedule of trade_ids {trade_ids} is not assigned to "
            f"blockchain_address {seller!r}."
        )
    elif trade_ids != sorted(seller_trades[seller]):
        errors.append(
            f"trade_ids do not match the trades the schedule was assigned to "
            f"blockchain_address {seller!r} from: expected "
            f"{sorted(seller_trades[seller])}, got {trade_ids}."
        )
    elif actual_time_steps != requested_schedule["time_steps"].tolist():
        errors.append(
            f"time_steps mismatch: expected {requested_schedule['time_steps'].tolist()}, "
            f"got {actual_time_steps}."
        )
    else:
        # not more or faster than the seller's trades allow, whatever was requested;
        # ending non-empty is not an error here, a shortfall shows as missing energy
        errors.extend(
            check_storage_limits(
                payload.power_rate_w,
                *trade_limits(seller_trades[seller]),
                must_end_empty=False,
            )
        )
    if errors:
        return invalid(request_id, errors)

    # the seller only has to drive its share of the requested schedule
    requested_schedule["power_rate_w"] *= seller_shares(seller_trades)[seller]
    actual_schedule = pd.DataFrame(
        {"time_steps": actual_time_steps, "power_rate_w": payload.power_rate_w}
    )
    missing_energy_timeseries = calc_missing_energy_timeseries(
        actual_schedule, requested_schedule
    )
    write_reported_schedule_to_db(
        conn, request_id, payload, received_at, missing_energy_timeseries, []
    )

    return {
        "valid": True,
        "errors": [],
        "missing_energy_wh": missing_energy_timeseries["missing_energy_wh"].sum(),
    }
