# SPDX-FileCopyrightText: MAS4TE Developers
#
# SPDX-License-Identifier: MIT

from datetime import datetime, timedelta
from uuid import UUID
from pydantic import (
    BaseModel,
    Field,
    FiniteFloat,
    PositiveFloat,
    ValidationInfo,
    field_validator,
    model_validator,
)

SERIES_NAMES = ("eeg", "wholesale", "community", "home")
TIME_STEP = timedelta(minutes=15)


def _check_trade_ids(value: list[UUID]) -> list[UUID]:
    if not value:
        raise ValueError("trade_ids must contain at least one trade.")
    if len(set(value)) != len(value):
        raise ValueError("trade_ids must not contain duplicates.")
    return value


class PowerRequestPayload(BaseModel):
    """Schedule of a buyer, made up of some of its trades."""

    # identifies the buyer; the schedule is assigned to the sellers it was matched with
    blockchain_address: str
    # trades of the market clearing the schedule is made up of; their sellers share it
    trade_ids: list[UUID]
    time_steps: list[datetime] = Field(min_length=1)
    eeg: None | list[FiniteFloat] = None
    wholesale: None | list[FiniteFloat] = None
    community: None | list[FiniteFloat] = None
    home: None | list[FiniteFloat] = None

    _validate_trade_ids = field_validator("trade_ids")(_check_trade_ids)

    @field_validator("time_steps")
    @classmethod
    def _check_time_steps_sorted(cls, value: list[datetime]) -> list[datetime]:
        """Run after parsing, so the comparison is on real datetimes rather than on the
        raw strings — otherwise ordering would be decided lexicographically and mixing
        tz-aware with tz-naive values would go unnoticed."""
        for prev, cur in zip(value, value[1:]):
            try:
                if cur <= prev:
                    raise ValueError(
                        "time_steps must be strictly increasing (sorted ascending, no duplicates)."
                    )
                if cur - prev != TIME_STEP:
                    raise ValueError("time_steps must be exactly 15 minutes apart.")
            except TypeError as exc:
                raise ValueError(
                    "time_steps must be comparable datetimes (do not mix tz-aware and tz-naive values)."
                ) from exc
        return value

    @field_validator("time_steps", mode="before")
    @classmethod
    def _check_time_steps_is_datetime(cls, value: list[datetime]) -> list[datetime]:
        for ts in value:
            if isinstance(ts, datetime):
                continue
            try:
                datetime.fromisoformat(ts)
            except (TypeError, ValueError):
                raise ValueError("time_steps must be a list of datetimes.")
        return value

    @field_validator(*SERIES_NAMES, mode="before")
    @classmethod
    def _check_series_length(
        cls, value: list[float] | None, info: ValidationInfo
    ) -> list[float] | None:
        if value is None:
            return value
        timestamps = info.data.get("time_steps")
        if timestamps is not None and len(value) != len(timestamps):
            raise ValueError(
                f"Length mismatch for series '{info.field_name}': "
                f"got {len(value)}, expected {len(timestamps)}."
            )
        return value

    @model_validator(mode="after")
    def _check_at_least_one_series(self) -> "PowerRequestPayload":
        if all(getattr(self, name) is None for name in SERIES_NAMES):
            raise ValueError(
                f"At least one series must be present ({', '.join(SERIES_NAMES)})."
            )
        return self


class ActualSchedulePayload(BaseModel):
    """Schedule actually driven by a seller, sent back for validation.

    Every time step is measured against the seller's share of the buyer's schedule
    valid at that time step."""

    # identifies the seller; its share of the request is validated
    blockchain_address: str
    # trades of this seller the time steps were assigned from
    trade_ids: list[UUID]
    time_steps: list[str] = Field(min_length=1)
    power_rate_w: list[FiniteFloat]

    _validate_trade_ids = field_validator("trade_ids")(_check_trade_ids)

    @field_validator("power_rate_w")
    @classmethod
    def _check_lengths_match(
        cls, value: list[float], info: ValidationInfo
    ) -> list[float]:
        time_steps = info.data.get("time_steps")
        if time_steps is not None and len(value) != len(time_steps):
            raise ValueError(
                f"power_rate_w length ({len(value)}) must match "
                f"time_steps length ({len(time_steps)})."
            )
        return value


class Trade(BaseModel):
    """One trade of a market clearing: the buyer may store volume_kwh at the seller."""

    trade_id: UUID
    buyer_address: str
    seller_address: str
    volume_kwh: PositiveFloat
    price: FiniteFloat
    # charge/discharge power in relation to the volume (1 kWh at c_rate 1 = 1 kW)
    c_rate: PositiveFloat = 1.0


class MarketResultsPayload(BaseModel):
    """Trades of one market clearing, sent by ASSUME."""

    market_id: str
    # delivery period of the cleared product, also sent if nothing was traded
    start_time: datetime
    end_time: datetime
    trades: list[Trade]

    @model_validator(mode="after")
    def _check_period_and_trade_ids(self) -> "MarketResultsPayload":
        if self.start_time >= self.end_time:
            raise ValueError("start_time must be before end_time.")
        trade_ids = [trade.trade_id for trade in self.trades]
        if len(set(trade_ids)) != len(trade_ids):
            raise ValueError("trade_ids must not contain duplicates.")
        return self
