# SPDX-FileCopyrightText: MAS4TE Developers
#
# SPDX-License-Identifier: MIT

"""FastAPI service: aggregate 1–4 timeseries of a buyer, assign them to the sellers
it was matched with in the market, hand them out to those sellers, and validate the
sellers' actual schedules against the stored request."""

from __future__ import annotations

import logging
import os
import secrets
from typing import Annotated
from contextlib import asynccontextmanager
import sqlite3

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials

import util
from models import (
    PowerRequestPayload,
    ActualSchedulePayload,
    MarketResultsPayload,
    SERIES_NAMES,
)

load_dotenv()

logger = logging.getLogger(__name__)

POWER_REQUEST_PASSWORD = os.getenv("POWER_REQUEST_PASSWORD")
# only ASSUME may send market results, so it gets its own user and password
MARKET_RESULTS_USER = "assume"
MARKET_RESULTS_PASSWORD = os.getenv("MARKET_RESULTS_PASSWORD")

DB_PATH = os.getenv("DB_PATH")

util.require_env_vars(
    [
        ("POWER_REQUEST_PASSWORD", POWER_REQUEST_PASSWORD),
        ("MARKET_RESULTS_PASSWORD", MARKET_RESULTS_PASSWORD),
        ("DB_PATH", DB_PATH),
    ]
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = sqlite3.connect(DB_PATH)
    util.create_tables(conn)
    conn.close()
    yield


app = FastAPI(
    title="brp-party", version="0.2.0", lifespan=lifespan, root_path="/brp-api/"
)
security = HTTPBasic()


def verify_password(
    credentials: Annotated[HTTPBasicCredentials, Depends(security)],
) -> str:
    if not POWER_REQUEST_PASSWORD:
        logger.error("POWER_REQUEST_PASSWORD env var is not configured")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="POWER_REQUEST_PASSWORD env var is not configured.",
        )
    if not secrets.compare_digest(
        credentials.password.encode("utf-8"), POWER_REQUEST_PASSWORD.encode("utf-8")
    ):
        logger.warning("Invalid credentials for user '%s'", credentials.username)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials.",
            headers={"WWW-Authenticate": "Basic"},
        )
    logger.info("Authenticated request for user '%s'", credentials.username)
    return credentials.username


@app.post("/power_request", status_code=status.HTTP_200_OK)
def power_request(
    payload: PowerRequestPayload,
    user: Annotated[str, Depends(verify_password)],
    is_real_world_test: bool = False,
):
    """Set the buyer's schedule for the time steps of the payload.

    The buyer has one valid value per time step; the request replaces it where it
    may still be changed. Real world: time steps starting within the next 15 minutes
    are fixed and skipped. Answers the first time step that was taken over.
    """
    logger.info(
        "Received power request from user '%s' with %d time steps (%s to %s)",
        user,
        len(payload.time_steps),
        payload.time_steps[0].isoformat(),
        payload.time_steps[-1].isoformat(),
    )

    def reject(detail: str):
        logger.warning("Rejected power request: %s", detail)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=detail
        )

    try:
        first = util.first_changeable_step(payload.time_steps, is_real_world_test)
    except ValueError as exc:
        reject(str(exc))
    if first is None:
        reject(
            "All time_steps start within the next 15 minutes or are over, "
            "none of them can be changed any more."
        )

    series_dict = {
        ts_name: getattr(payload, ts_name)
        for ts_name in SERIES_NAMES
        if getattr(payload, ts_name) is not None
    }
    logger.info(
        "Aggregated %d series for user '%s': %s",
        len(series_dict),
        user,
        ", ".join(series_dict),
    )

    time_steps, power_rate_w = util.aggregate_power_series(payload)
    if first:
        logger.info(
            "Skipped %d fixed time steps of blockchain_address=%s, taking over from %s",
            first,
            payload.blockchain_address,
            time_steps[first],
        )
    time_steps, power_rate_w = time_steps[first:], power_rate_w[first:]
    trade_ids = [str(trade_id) for trade_id in payload.trade_ids]

    conn = sqlite3.connect(DB_PATH)
    try:
        # only schedules made of the buyer's own trades for this period are accepted
        try:
            seller_trades, period = util.find_seller_trades(
                conn, payload.blockchain_address, time_steps, trade_ids
            )
        except ValueError as exc:
            reject(str(exc))

        # the buyer must not store more or faster than its trades allow, checked on
        # the schedule as it would be valid with the new time steps
        limit_errors = util.check_buyer_schedule(
            conn,
            payload.blockchain_address,
            time_steps,
            power_rate_w,
            seller_trades,
            period,
        )
        if limit_errors:
            reject(" ".join(limit_errors))

        util.write_power_request_to_db(
            conn,
            payload.blockchain_address,
            time_steps,
            power_rate_w,
            trade_ids,
            is_real_world_test,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Could not persist schedule to database: %s", e)
        conn.rollback()
        raise HTTPException(status_code=500) from e
    finally:
        conn.close()

    logger.info(
        "Stored power request of blockchain_address=%s from %s, assigned to sellers: %s",
        payload.blockchain_address,
        time_steps[0],
        util.seller_shares(seller_trades),
    )
    return {"accepted_from": time_steps[0]}


@app.get("/power_request", status_code=status.HTTP_200_OK)
def power_requests(
    blockchain_address: str,
    user: Annotated[str, Depends(verify_password)],
):
    """Polled by the sellers: the schedules they still have to fulfil."""
    conn = sqlite3.connect(DB_PATH)
    try:
        open_schedules = util.get_open_schedules(conn, blockchain_address)
    except Exception as e:
        logger.error(
            "Failed to read open schedules for blockchain_address=%s: %s",
            blockchain_address,
            e,
        )
        raise HTTPException(status_code=500) from e
    finally:
        conn.close()

    return open_schedules


@app.post("/actual_schedule", status_code=status.HTTP_200_OK)
def actual_schedule(
    payload: ActualSchedulePayload,
    user: Annotated[str, Depends(verify_password)],
):
    logger.info(
        "Received actual schedule from blockchain_address=%s for trade_ids %s with %d time steps",
        payload.blockchain_address,
        [str(t) for t in payload.trade_ids],
        len(payload.time_steps),
    )

    conn = sqlite3.connect(DB_PATH)
    try:
        result = util.validate_actual_schedule(conn, payload)
    except Exception as e:
        logger.error(
            "Failed to validate actual schedule of blockchain_address=%s: %s",
            payload.blockchain_address,
            e,
        )
        conn.rollback()
        raise HTTPException(status_code=500) from e
    finally:
        conn.close()

    logger.info(
        "Validated actual schedule of blockchain_address=%s: valid=%s",
        payload.blockchain_address,
        result["valid"],
    )
    return result


@app.post("/market_results", status_code=status.HTTP_200_OK)
def market_results(
    payload: MarketResultsPayload,
    credentials: Annotated[HTTPBasicCredentials, Depends(security)],
):
    # compare both, so neither the username nor the password leaks by timing
    is_user_ok = secrets.compare_digest(
        credentials.username.encode("utf-8"), MARKET_RESULTS_USER.encode("utf-8")
    )
    is_password_ok = secrets.compare_digest(
        credentials.password.encode("utf-8"), MARKET_RESULTS_PASSWORD.encode("utf-8")
    )
    if not (is_user_ok and is_password_ok):
        logger.warning(
            "Invalid market results credentials for user '%s'", credentials.username
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials.",
            headers={"WWW-Authenticate": "Basic"},
        )

    logger.info(
        "Received %d trades of market '%s'",
        len(payload.trades),
        payload.market_id,
    )

    conn = sqlite3.connect(DB_PATH)
    try:
        util.write_market_results_to_db(conn, payload)
    except Exception as e:
        logger.error(
            "Could not persist market results of market '%s': %s",
            payload.market_id,
            e,
        )
        conn.rollback()
        raise HTTPException(status_code=500) from e
    finally:
        conn.close()

    return {"market_id": payload.market_id, "stored_trades": len(payload.trades)}
