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


def aggregate_power_series(
    payload: PowerRequestPayload,
) -> tuple[list[str], list[float]]:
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


# a real-world time step can be changed until this long before it starts
LOCK_AHEAD = timedelta(minutes=15)


def is_quarter_hour_aligned(dt: datetime) -> bool:
    return dt.minute % 15 == 0 and dt.second == 0 and dt.microsecond == 0


def first_changeable_step(
    time_steps: Sequence[datetime], is_real_world_test: bool
) -> int | None:
    """Index of the first time step a request may still set, None if there is none.

    Real world: time steps that start more than ``LOCK_AHEAD`` from now; the earlier
    ones are fixed and stay as they are. Simulation: every time step, the simulated
    time lies in the past on purpose.

    Raises ValueError if a real-world schedule does not start at a quarter hour.
    """
    if not is_real_world_test:
        return 0
    if not is_quarter_hour_aligned(time_steps[0]):
        raise ValueError(
            "start_time must be aligned to a quarter-hour (:00, :15, :30, :45)."
        )
    for index, step in enumerate(time_steps):
        now = datetime.now(tz=step.tzinfo) if step.tzinfo else datetime.now()
        if step > now + LOCK_AHEAD:
            return index
    return None


# trade_id -> (volume in kWh, c_rate)
Trades = dict[str, tuple[float, float]]


def create_tables(conn: sqlite3.Connection) -> None:
    create_trades_table(conn)
    conn.executescript("""
        -- the schedule of a buyer: one valid value per time step, see
        -- write_power_request_to_db; a request groups the time steps it set and
        -- the trades they are made up of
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
        -- schedules actually driven by the sellers, one row per time step, measured
        -- against the seller's share of the schedule valid when it was reported
        -- (requested_power_rate_w); an invalid report is a single row with the errors
        CREATE TABLE IF NOT EXISTS reported_schedules (
            seller_address TEXT,
            trade_ids TEXT,
            time_step TEXT,
            power_rate_w REAL,
            requested_power_rate_w REAL,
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
    no trades. Everything that belongs to the old trades is reset with them: the
    schedules made up of them and the schedules the sellers reported for them.
    Buyers and sellers have to send them again.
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
        """
        DELETE FROM reported_schedules
        WHERE EXISTS (
            SELECT 1 FROM json_each(reported_schedules.trade_ids) j
            JOIN trades t ON t.trade_id = j.value
            WHERE t.market_id = ? AND t.start_time = ?
        )
        """,
        market_period,
    )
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


def _is_covered(start_time: str, end_time: str, time_steps: Sequence[str]) -> bool:
    """Whether all time_steps (each lasting TIME_STEP) lie in [start_time, end_time)."""
    try:
        return datetime.fromisoformat(start_time) <= datetime.fromisoformat(
            time_steps[0]
        ) and datetime.fromisoformat(
            time_steps[-1]
        ) + TIME_STEP <= datetime.fromisoformat(end_time)
    except TypeError:
        # tz-aware schedule vs. tz-naive market result (or vice versa)
        return False


def find_seller_trades(
    conn: sqlite3.Connection,
    buyer_address: str,
    time_steps: list[str],
    trade_ids: Sequence[str],
) -> tuple[dict[str, Trades], tuple[str, str]]:
    """The given trades of the buyer, grouped by seller, and their common delivery
    period (start, end).

    Raises ValueError listing every trade that is unknown, is not a trade of this
    buyer, or whose delivery period does not cover all time_steps.
    """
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
    periods = []
    for trade_id in trade_ids:
        if trade_id not in buyer_trades:
            errors.append(
                f"Trade {trade_id!r} is unknown or not a trade of "
                f"blockchain_address {buyer_address!r}."
            )
            continue
        seller, volume, c_rate, start_time, end_time = buyer_trades[trade_id]
        if not _is_covered(start_time, end_time, time_steps):
            errors.append(
                f"Delivery period of trade {trade_id!r} does not cover the schedule."
            )
            continue
        seller_trades.setdefault(seller, {})[trade_id] = (volume, c_rate)
        periods.append((start_time, end_time))
    if errors:
        raise ValueError(" ".join(errors))
    # all periods cover the schedule, so they overlap; the common part is the period
    # the buyer's storage is limited by these trades
    period = (
        max(periods, key=lambda p: datetime.fromisoformat(p[0]))[0],
        min(periods, key=lambda p: datetime.fromisoformat(p[1]))[1],
    )
    return seller_trades, period


def seller_shares(seller_trades: dict[str, Trades]) -> dict[str, float]:
    """Share of the schedule each seller fulfils, by matched volume of its trades."""
    seller_volumes = {
        seller: trade_limits(trades)[0] for seller, trades in seller_trades.items()
    }
    total_volume = sum(seller_volumes.values())
    return {seller: volume / total_volume for seller, volume in seller_volumes.items()}


def _all_trades(seller_trades: dict[str, Trades]) -> Trades:
    return {
        trade_id: trade
        for trades in seller_trades.values()
        for trade_id, trade in trades.items()
    }


def check_buyer_schedule(
    conn: sqlite3.Connection,
    buyer_address: str,
    time_steps: list[str],
    power_rate_w: list[float],
    seller_trades: dict[str, Trades],
    period: tuple[str, str],
) -> list[str]:
    """Errors if the buyer's schedule, as it would be valid with the new time steps,
    stores more or faster than its trades allow.

    Checked is the whole delivery period of the trades, not only the new time steps:
    the time steps of earlier requests that the new one does not replace stay valid
    and are part of the same storage. Each time step is limited by the trades it is
    made up of; the storage is empty at the start of the period and has to be empty
    again at the end of the schedule.
    """
    new_limits = trade_limits(_all_trades(seller_trades))
    steps = {
        step: (power, *new_limits) for step, power in zip(time_steps, power_rate_w)
    }
    request_limits: dict[int, tuple[float, float]] = {}
    for step, power, request_id in conn.execute(
        """
        SELECT s.time_step, s.power_rate_w, s.power_request_id
        FROM power_request_time_steps s
        JOIN power_requests r ON r.id = s.power_request_id
        WHERE r.buyer_address = ? AND s.time_step >= ? AND s.time_step < ?
        """,
        (buyer_address, *period),
    ):
        if step in steps:
            continue  # replaced by the new request
        if request_id not in request_limits:
            request_limits[request_id] = trade_limits(
                _all_trades(_request_seller_trades(conn, request_id))
            )
        steps[step] = (power, *request_limits[request_id])

    ordered = sorted(steps.items(), key=lambda item: datetime.fromisoformat(item[0]))
    return check_storage_limits(
        [power for _, (power, _, _) in ordered],
        [volume for _, (_, volume, _) in ordered],
        [max_power for _, (_, _, max_power) in ordered],
        must_end_empty=True,
        time_steps=[step for step, _ in ordered],
    )


def write_power_request_to_db(
    conn: sqlite3.Connection,
    buyer_address: str,
    time_steps: list[str],
    power_rate_w: list[float],
    trade_ids: Sequence[str],
    is_real_world_test: bool,
) -> None:
    """Store the time steps the request sets and the trades they are made up of.

    The buyer has one valid value per time step: the new values replace those of
    the buyer's earlier requests at the same time steps, the other time steps of the
    earlier requests stay valid. Requests left without time steps are deleted.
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
    volume_kwh: Sequence[float],
    max_power_w: Sequence[float],
    must_end_empty: bool,
    time_steps: Sequence[str],
) -> list[str]:
    """Errors if a schedule stores more or faster than allowed in any time step.

    The storage is empty before the first time step; the time steps between the
    given ones do not change it. Positive power charges, negative power discharges.
    Charging losses are not considered. ``volume_kwh`` and ``max_power_w`` are the
    limits per time step.

    - power: charging or discharging faster than ``max_power_w``
    - energy: the stored energy (cumulative power × 15 min) falls below empty or
      exceeds ``volume_kwh``
    - end: with ``must_end_empty``, the storage has to be empty again at the end
    """
    errors = []
    step_hours = TIME_STEP / timedelta(hours=1)
    stored_wh = list(accumulate(p * step_hours for p in power_rate_w))
    first = {}
    for step, power, stored, volume, max_power in zip(
        time_steps, power_rate_w, stored_wh, volume_kwh, max_power_w
    ):
        capacity_wh = volume * 1000
        # slack for float rounding, relative to the limit
        slack_wh = capacity_wh * LIMIT_TOLERANCE + 1e-6
        if "power" not in first and abs(power) > max_power * (1 + LIMIT_TOLERANCE):
            first["power"] = (
                f"Power of {abs(power):.1f} W at {step} exceeds the maximum of "
                f"{max_power:.1f} W allowed by the awarded volume and c_rate."
            )
        if "empty" not in first and stored < -slack_wh:
            first["empty"] = (
                f"Schedule discharges {-stored / 1000:.3f} kWh more than it has "
                f"charged at {step}, the storage starts empty."
            )
        if "full" not in first and stored > capacity_wh + slack_wh:
            first["full"] = (
                f"Stored energy of {stored / 1000:.3f} kWh at {step} exceeds the "
                f"awarded {volume:.3f} kWh."
            )
    errors.extend(first[key] for key in ("power", "empty", "full") if key in first)
    if must_end_empty and stored_wh:
        slack_wh = volume_kwh[-1] * 1000 * LIMIT_TOLERANCE + 1e-6
        if abs(stored_wh[-1]) > slack_wh:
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


def _trade_ids_key(trade_ids: Sequence[str]) -> str:
    """How the trade_ids of a report are stored and compared."""
    return json.dumps(sorted(str(t) for t in trade_ids))


def _reported_steps(
    conn: sqlite3.Connection, seller_address: str, trade_ids: Sequence[str]
) -> dict[str, float]:
    """Time steps the seller has validly reported for these trades, with the power."""
    return dict(
        conn.execute(
            """
            SELECT time_step, power_rate_w FROM reported_schedules
            WHERE seller_address = ? AND trade_ids = ? AND valid = 1
            """,
            (seller_address, _trade_ids_key(trade_ids)),
        ).fetchall()
    )


def get_open_schedules(conn: sqlite3.Connection, seller_address: str) -> list[dict]:
    """The valid time steps assigned to the seller that it has not validly reported
    yet, scaled to the seller's share, one entry per set of trades.

    Real-world time steps that are over are left out; simulated ones lie in the past
    on purpose and stay until they are reported.
    """
    requests = conn.execute(
        """
        SELECT DISTINCT r.id, r.is_real_world_test
        FROM power_requests r
        JOIN power_request_trades rt ON rt.power_request_id = r.id
        JOIN trades t ON t.trade_id = rt.trade_id
        WHERE t.seller_address = ?
        ORDER BY r.id
        """,
        (seller_address,),
    ).fetchall()

    open_steps: dict[tuple[str, ...], dict[str, float]] = {}
    for request_id, is_real_world_test in requests:
        seller_trades = _request_seller_trades(conn, request_id)
        trade_ids = tuple(sorted(seller_trades[seller_address]))
        share = seller_shares(seller_trades)[seller_address]
        reported = _reported_steps(conn, seller_address, trade_ids)
        for step, power in conn.execute(
            """
            SELECT time_step, power_rate_w FROM power_request_time_steps
            WHERE power_request_id = ?
            """,
            (request_id,),
        ):
            if step in reported:
                continue
            if is_real_world_test:
                start = datetime.fromisoformat(step)
                now = datetime.now(tz=start.tzinfo) if start.tzinfo else datetime.now()
                if start + TIME_STEP <= now:
                    continue
            open_steps.setdefault(trade_ids, {})[step] = power * share

    open_schedules = []
    for trade_ids, steps in open_steps.items():
        ordered = sorted(
            steps.items(), key=lambda item: datetime.fromisoformat(item[0])
        )
        open_schedules.append(
            {
                "trade_ids": list(trade_ids),
                "time_steps": [step for step, _ in ordered],
                "power_rate_w": [power for _, power in ordered],
            }
        )
    open_schedules.sort(key=lambda s: datetime.fromisoformat(s["time_steps"][0]))
    return open_schedules


def write_reported_schedule_to_db(
    conn: sqlite3.Connection,
    payload: ActualSchedulePayload,
    received_at: str,
    schedule: pd.DataFrame | None,
    errors: list[str],
) -> None:
    """Valid: one row per timestep, including the requested power and the missing
    energy. Invalid: a single summary row with the validation errors."""
    common = (payload.blockchain_address, _trade_ids_key(payload.trade_ids))
    if schedule is None:
        rows = [(*common, None, None, None, None, received_at, 0, json.dumps(errors))]
    else:
        rows = [
            (*common, *values, received_at, 1, "[]")
            for values in schedule[
                [
                    "time_steps",
                    "power_rate_w",
                    "requested_power_rate_w",
                    "missing_energy_wh",
                ]
            ].itertuples(index=False, name=None)
        ]
    conn.executemany(
        """
        INSERT INTO reported_schedules
        (seller_address, trade_ids, time_step, power_rate_w, requested_power_rate_w,
         missing_energy_wh, received_at, valid, validation_errors)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    conn.commit()


def missing_energy_wh(requested_w: float, actual_w: float) -> float:
    """Missing discharge energy (Wh) of one time step: the requested power is
    negative (discharge) and the actual power under-delivers it."""
    if requested_w < 0 and actual_w > requested_w:
        return (actual_w - requested_w) * (TIME_STEP / timedelta(hours=1))
    return 0.0


def _requested_share(
    conn: sqlite3.Connection,
    buyer_address: str,
    seller_address: str,
    trade_ids: list[str],
    time_step: str,
) -> tuple[float, str | None]:
    """The seller's share of the buyer's valid schedule at time_step, and an error
    if this time step was assigned to the seller from other trades.

    0 if the buyer has no schedule at this time step, or one not made up of the
    seller's trades."""
    row = conn.execute(
        """
        SELECT s.power_rate_w, s.power_request_id
        FROM power_request_time_steps s
        JOIN power_requests r ON r.id = s.power_request_id
        WHERE r.buyer_address = ? AND s.time_step = ?
        """,
        (buyer_address, time_step),
    ).fetchone()
    if row is None:
        return 0.0, None
    power, request_id = row
    seller_trades = _request_seller_trades(conn, request_id)
    if seller_address not in seller_trades:
        return 0.0, None
    assigned = sorted(seller_trades[seller_address])
    if assigned != trade_ids:
        return 0.0, (
            f"Time step {time_step} was assigned to blockchain_address "
            f"{seller_address!r} from trades {assigned}, not {trade_ids}."
        )
    return power * seller_shares(seller_trades)[seller_address], None


def validate_actual_schedule(
    conn: sqlite3.Connection, payload: ActualSchedulePayload
) -> dict:
    """Validate a seller's actual schedule time step by time step against its share
    of the buyer's schedule valid at each time step.

    The seller may report any time steps within the delivery period of its trades,
    in one or several reports, but every time step only once.

    The payload is already schema-validated by FastAPI/Pydantic. Business-level
    validation outcomes (unknown trades, time step already reported, ...) are
    returned as ``valid: false`` results; database failures propagate to the caller
    as exceptions.

    On success, a per-timestep timeseries (requested power and missing energy) is
    persisted. On failure, only a single summary row with the errors is persisted.
    """
    received_at = datetime.now(timezone.utc).isoformat()
    seller = payload.blockchain_address
    trade_ids = sorted(str(t) for t in payload.trade_ids)

    def invalid(errors: list[str]) -> dict:
        write_reported_schedule_to_db(conn, payload, received_at, None, errors)
        return {"valid": False, "errors": errors}

    # Compare canonical forms, not raw text: the seller may spell a timestamp
    # differently and still mean the same instant. An unparseable timestamp is a
    # validation outcome, not a server error.
    try:
        actual_time_steps = canonical_time_steps(payload.time_steps)
        parsed = [datetime.fromisoformat(step) for step in actual_time_steps]
        is_increasing = all(b > a for a, b in zip(parsed, parsed[1:]))
    except (ValueError, TypeError) as exc:
        return invalid([str(exc)])
    if not is_increasing:
        return invalid(["time_steps must be strictly increasing."])

    rows = conn.execute(
        f"""
        SELECT trade_id, buyer_address, seller_address, volume_kwh, c_rate,
               start_time, end_time
        FROM trades WHERE trade_id IN ({", ".join("?" * len(trade_ids))})
        """,
        trade_ids,
    ).fetchall()
    trades = {row[0]: row[1:] for row in rows}
    errors = []
    for trade_id in trade_ids:
        if trade_id not in trades:
            errors.append(f"Trade {trade_id!r} is unknown.")
            continue
        _, trade_seller, _, _, start_time, end_time = trades[trade_id]
        if trade_seller != seller:
            errors.append(
                f"Trade {trade_id!r} is not a trade of blockchain_address {seller!r}."
            )
        elif not _is_covered(start_time, end_time, actual_time_steps):
            errors.append(
                f"Delivery period of trade {trade_id!r} does not cover the time_steps."
            )
    buyers = {trade[0] for trade in trades.values()}
    if len(buyers) > 1:
        errors.append("trade_ids must all be trades with the same buyer.")
    if errors:
        return invalid(errors)
    (buyer,) = buyers

    reported = _reported_steps(conn, seller, trade_ids)
    already = [step for step in actual_time_steps if step in reported]
    if already:
        return invalid([f"Time steps already reported: {already}."])

    # not more or faster than the seller's trades allow, together with the time
    # steps reported before; ending non-empty is not an error here, a shortfall
    # shows as missing energy
    volume_kwh, max_power_w = trade_limits(
        {trade_id: (trades[trade_id][2], trades[trade_id][3]) for trade_id in trade_ids}
    )
    all_steps = {**reported, **dict(zip(actual_time_steps, payload.power_rate_w))}
    ordered = sorted(
        all_steps.items(), key=lambda item: datetime.fromisoformat(item[0])
    )
    errors.extend(
        check_storage_limits(
            [power for _, power in ordered],
            [volume_kwh] * len(ordered),
            [max_power_w] * len(ordered),
            must_end_empty=False,
            time_steps=[step for step, _ in ordered],
        )
    )

    requested_w = []
    for step in actual_time_steps:
        share, error = _requested_share(conn, buyer, seller, trade_ids, step)
        requested_w.append(share)
        if error:
            errors.append(error)
    if errors:
        return invalid(errors)

    schedule = pd.DataFrame(
        {
            "time_steps": actual_time_steps,
            "power_rate_w": payload.power_rate_w,
            "requested_power_rate_w": requested_w,
            "missing_energy_wh": [
                missing_energy_wh(requested, actual)
                for requested, actual in zip(requested_w, payload.power_rate_w)
            ],
        }
    )
    write_reported_schedule_to_db(conn, payload, received_at, schedule, [])

    return {
        "valid": True,
        "errors": [],
        "missing_energy_wh": float(schedule["missing_energy_wh"].sum()),
    }
