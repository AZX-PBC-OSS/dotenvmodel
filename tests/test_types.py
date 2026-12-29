"""Tests for advanced type coercion (Path, UUID, Decimal, datetime, date,
timedelta) and the declared-type sensitive-value predicates."""

import sys
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

import pytest

from dotenvmodel import (
    ConstraintViolationError,
    DotEnvConfig,
    Field,
    HttpUrl,
    Json,
    MissingFieldError,
    PostgresDsn,
    TypeCoercionError,
)
from dotenvmodel.types import (
    BaseDsn,
    SecretStr,
    coerce_timedelta,
    contains_sensitive_type,
    is_field_sensitive,
    is_sensitive_type,
    parse_timedelta,
)
from tests.conftest import assert_secret_absent_from_chain


class EnumWithSensitiveValues(Enum):
    """Enum members wrapping secrets; ``contains_sensitive_type`` treats them as sensitive."""

    API_KEY = SecretStr("sk-enum-secret")
    DSN = PostgresDsn("postgresql://user:hunter2@localhost/db")


class TestPathType:
    """Test Path type coercion."""

    def test_path_field(self) -> None:
        """Test Path field coercion."""

        class Config(DotEnvConfig):
            config_path: Path = Field()

        config = Config.load_from_dict({"CONFIG_PATH": "/etc/app/config"})
        assert config.config_path == Path("/etc/app/config").resolve()
        assert isinstance(config.config_path, Path)

    def test_path_with_default(self) -> None:
        """Test Path field with default."""

        class Config(DotEnvConfig):
            log_dir: Path = Field(default=Path("/var/log"))

        config = Config.load_from_dict({})
        assert config.log_dir == Path("/var/log").resolve()

    def test_path_relative(self) -> None:
        """Test relative path is resolved by default."""

        class Config(DotEnvConfig):
            data_dir: Path = Field()

        config = Config.load_from_dict({"DATA_DIR": "data/output"})
        assert config.data_dir == Path("data/output").resolve()
        assert config.data_dir.is_absolute()


class TestUUIDType:
    """Test UUID type coercion."""

    def test_uuid_field(self) -> None:
        """Test UUID field coercion."""

        class Config(DotEnvConfig):
            tenant_id: UUID = Field()

        config = Config.load_from_dict({"TENANT_ID": "550e8400-e29b-41d4-a716-446655440000"})
        assert isinstance(config.tenant_id, UUID)
        assert str(config.tenant_id) == "550e8400-e29b-41d4-a716-446655440000"

    def test_uuid_without_hyphens(self) -> None:
        """Test UUID without hyphens."""

        class Config(DotEnvConfig):
            trace_id: UUID = Field()

        config = Config.load_from_dict({"TRACE_ID": "550e8400e29b41d4a716446655440000"})
        assert isinstance(config.trace_id, UUID)

    def test_uuid_invalid(self) -> None:
        """Test invalid UUID format."""

        class Config(DotEnvConfig):
            id: UUID = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"ID": "not-a-uuid"})

        assert "Invalid UUID format" in str(exc_info.value)

    def test_uuid_version_valid(self) -> None:
        """Test UUID version validation - valid."""

        class Config(DotEnvConfig):
            # UUID v4
            tenant_id: UUID = Field(uuid_version=4)

        # Valid UUID v4
        config = Config.load_from_dict({"TENANT_ID": "550e8400-e29b-41d4-a716-446655440000"})
        assert config.tenant_id.version == 4

    def test_uuid_version_invalid(self) -> None:
        """Test UUID version validation - invalid."""

        class Config(DotEnvConfig):
            # Require UUID v4
            tenant_id: UUID = Field(uuid_version=4)

        # UUID v1
        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"TENANT_ID": "6ba7b810-9dad-11d1-80b4-00c04fd430c8"})

        assert "UUID must be version 4" in str(exc_info.value)
        assert "got version 1" in str(exc_info.value)

    def test_uuid_version_v1(self) -> None:
        """Test UUID v1 validation."""

        class Config(DotEnvConfig):
            trace_id: UUID = Field(uuid_version=1)

        config = Config.load_from_dict({"TRACE_ID": "6ba7b810-9dad-11d1-80b4-00c04fd430c8"})
        assert config.trace_id.version == 1

    def test_uuid_version_v3(self) -> None:
        """Test UUID v3 validation."""

        class Config(DotEnvConfig):
            namespace_id: UUID = Field(uuid_version=3)

        config = Config.load_from_dict({"NAMESPACE_ID": "6fa459ea-ee8a-3ca4-894e-db77e160355e"})
        assert config.namespace_id.version == 3

    def test_uuid_version_v5(self) -> None:
        """Test UUID v5 validation."""

        class Config(DotEnvConfig):
            resource_id: UUID = Field(uuid_version=5)

        config = Config.load_from_dict({"RESOURCE_ID": "886313e1-3b8a-5372-9b90-0c9aee199e5d"})
        assert config.resource_id.version == 5

    def test_uuid_without_version_constraint(self) -> None:
        """Test UUID without version constraint accepts any version."""

        class Config(DotEnvConfig):
            any_id: UUID = Field()

        # Should accept any valid UUID
        config = Config.load_from_dict({"ANY_ID": "6ba7b810-9dad-11d1-80b4-00c04fd430c8"})
        assert config.any_id.version == 1

        config = Config.load_from_dict({"ANY_ID": "550e8400-e29b-41d4-a716-446655440000"})
        assert config.any_id.version == 4


class TestDecimalType:
    """Test Decimal type coercion."""

    def test_decimal_field(self) -> None:
        """Test Decimal field coercion."""

        class Config(DotEnvConfig):
            price: Decimal = Field()

        config = Config.load_from_dict({"PRICE": "19.99"})
        assert config.price == Decimal("19.99")
        assert isinstance(config.price, Decimal)

    def test_decimal_precision(self) -> None:
        """Test Decimal maintains precision."""

        class Config(DotEnvConfig):
            tax_rate: Decimal = Field()

        config = Config.load_from_dict({"TAX_RATE": "0.0825"})
        assert config.tax_rate == Decimal("0.0825")
        # Verify no floating point errors
        assert str(config.tax_rate) == "0.0825"

    def test_decimal_with_validation(self) -> None:
        """Test Decimal with numeric validation."""

        class Config(DotEnvConfig):
            discount: Decimal = Field(ge=Decimal("0"), le=Decimal("1"))

        config = Config.load_from_dict({"DISCOUNT": "0.15"})
        assert config.discount == Decimal("0.15")

    def test_decimal_invalid(self) -> None:
        """Test invalid Decimal format."""

        class Config(DotEnvConfig):
            amount: Decimal = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"AMOUNT": "not-a-number"})

        assert "Invalid decimal format" in str(exc_info.value)

    @pytest.mark.parametrize("raw", ["NaN", "sNaN", "Infinity", "-Infinity"])
    def test_non_finite_decimal_violates_numeric_constraint(self, raw: str) -> None:
        """A non-finite Decimal fails a numeric bound instead of bypassing it."""

        class Config(DotEnvConfig):
            ratio: Decimal = Field(ge=Decimal("0"))

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"RATIO": raw})

        assert exc_info.value.constraint == "finite"

    def test_unconstrained_decimal_accepts_nan(self) -> None:
        """1.x compatibility: a Decimal without numeric constraints still allows NaN."""

        class Config(DotEnvConfig):
            ratio: Decimal = Field()

        config = Config.load_from_dict({"RATIO": "NaN"})
        assert config.ratio.is_nan()

    def test_signaling_nan_choice_does_not_escape_invalid_operation(self) -> None:
        """A signaling-NaN comparison is a choice violation, not a raw InvalidOperation."""

        class Config(DotEnvConfig):
            tier: Decimal = Field(choices=[Decimal("1"), Decimal("2")])

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"TIER": "sNaN"})

        assert "Value must be one of" in exc_info.value.error_msg

    def test_identical_signaling_nan_choice_is_accepted(self) -> None:
        """Choice membership keeps Python's identity-implies-equality semantics."""
        choice = Decimal("sNaN")

        class Config(DotEnvConfig):
            tier: Decimal = Field(default=choice, choices=[choice])

        assert Config.load_from_dict({}).tier is choice


class TestDatetimeType:
    """Test datetime type coercion."""

    def test_datetime_iso8601(self) -> None:
        """Test datetime parsing with ISO 8601 format."""

        class Config(DotEnvConfig):
            created_at: datetime = Field()

        config = Config.load_from_dict({"CREATED_AT": "2025-01-15T10:30:00"})
        assert isinstance(config.created_at, datetime)
        assert config.created_at.year == 2025
        assert config.created_at.month == 1
        assert config.created_at.day == 15
        assert config.created_at.hour == 10
        assert config.created_at.minute == 30

    def test_datetime_with_timezone(self) -> None:
        """Test datetime with timezone."""

        class Config(DotEnvConfig):
            timestamp: datetime = Field()

        config = Config.load_from_dict({"TIMESTAMP": "2025-01-15T10:30:00+00:00"})
        assert isinstance(config.timestamp, datetime)

    def test_datetime_invalid(self) -> None:
        """Test invalid datetime format."""

        class Config(DotEnvConfig):
            when: datetime = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"WHEN": "not-a-datetime"})

        assert "Invalid datetime format" in str(exc_info.value)


class TestDateType:
    """Test datetime.date coercion."""

    def test_date_iso8601(self) -> None:
        """An ISO 8601 calendar date loads as a date, not a datetime."""

        class Config(DotEnvConfig):
            released: date = Field()

        config = Config.load_from_dict({"RELEASED": "2025-01-15"})

        assert config.released == date(2025, 1, 15)
        assert type(config.released) is date

    def test_date_leap_day(self) -> None:
        class Config(DotEnvConfig):
            released: date = Field()

        assert Config.load_from_dict({"RELEASED": "2024-02-29"}).released == date(2024, 2, 29)

    def test_invalid_date(self) -> None:
        class Config(DotEnvConfig):
            released: date = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"RELEASED": "2024-02-30"})

        assert "Invalid date format" in str(exc_info.value)
        assert exc_info.value.env_var_name == "RELEASED"

    def test_date_collection(self) -> None:
        class Config(DotEnvConfig):
            releases: list[date] = Field()

        config = Config.load_from_dict({"RELEASES": "2025-01-15,2025-02-28"})

        assert config.releases == [date(2025, 1, 15), date(2025, 2, 28)]

    def test_datetime_field_keeps_timestamp(self) -> None:
        """The date branch must not steal a datetime field's value."""

        class Config(DotEnvConfig):
            moment: datetime = Field()

        loaded = Config.load_from_dict({"MOMENT": "2025-01-15T10:30:00"}).moment

        assert type(loaded) is datetime
        assert loaded.hour == 10


class TestTimedeltaType:
    """Test timedelta type coercion."""

    def test_timedelta_seconds(self) -> None:
        """Test timedelta with plain seconds."""

        class Config(DotEnvConfig):
            timeout: timedelta = Field()

        config = Config.load_from_dict({"TIMEOUT": "30"})
        assert config.timeout == timedelta(seconds=30)

    def test_timedelta_with_units(self) -> None:
        """Test timedelta with units."""

        class Config(DotEnvConfig):
            cache_ttl: timedelta = Field()

        config = Config.load_from_dict({"CACHE_TTL": "1h30m"})
        assert config.cache_ttl == timedelta(hours=1, minutes=30)

    def test_timedelta_days(self) -> None:
        """Test timedelta with days."""

        class Config(DotEnvConfig):
            retention: timedelta = Field()

        config = Config.load_from_dict({"RETENTION": "7d"})
        assert config.retention == timedelta(days=7)

    def test_timedelta_weeks(self) -> None:
        """Test timedelta with weeks."""

        class Config(DotEnvConfig):
            period: timedelta = Field()

        config = Config.load_from_dict({"PERIOD": "2w"})
        assert config.period == timedelta(weeks=2)

    def test_timedelta_milliseconds(self) -> None:
        """Test timedelta with milliseconds."""

        class Config(DotEnvConfig):
            latency: timedelta = Field()

        config = Config.load_from_dict({"LATENCY": "500ms"})
        assert config.latency == timedelta(milliseconds=500)

    def test_timedelta_float_hours(self) -> None:
        """Test timedelta with float hours."""

        class Config(DotEnvConfig):
            duration: timedelta = Field()

        config = Config.load_from_dict({"DURATION": "1.5h"})
        assert config.duration == timedelta(hours=1.5)

    def test_timedelta_invalid(self) -> None:
        """Test invalid timedelta format."""

        class Config(DotEnvConfig):
            wait: timedelta = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"WAIT": "not-a-duration"})

        assert "Invalid timedelta format" in str(exc_info.value)

    def test_parse_timedelta_overflow_raises_value_error(self) -> None:
        """The public parser normalizes overflow before its coercion wrapper runs."""
        with pytest.raises(ValueError, match="Duration out of range"):
            parse_timedelta("1e20")

    def test_timedelta_signed_and_scientific_seconds(self) -> None:
        """Plain seconds keep scientific notation and a leading sign."""

        class Config(DotEnvConfig):
            span: timedelta = Field()

        assert Config.load_from_dict({"SPAN": "+90"}).span == timedelta(seconds=90)
        assert Config.load_from_dict({"SPAN": "1e2"}).span == timedelta(seconds=100)
        assert Config.load_from_dict({"SPAN": "-30m"}).span == timedelta(minutes=-30)

    @pytest.mark.parametrize("milliseconds", [0.0005, 9.0005, 1000.0005, 1000000000.0005])
    def test_timedelta_fractional_milliseconds_preserve_rounding(self, milliseconds: float) -> None:
        """Millisecond conversion retains the established seconds-based rounding."""
        assert parse_timedelta(f"{milliseconds}ms") == timedelta(seconds=milliseconds / 1000)

    def test_timedelta_preserves_case_insensitive_units_and_outer_whitespace(self) -> None:
        """Unit parsing remains case-insensitive and ignores surrounding whitespace."""

        class Config(DotEnvConfig):
            span: timedelta = Field()

        config = Config.load_from_dict({"SPAN": " \t1H30M\r\n"})
        assert config.span == timedelta(hours=1, minutes=30)

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("1h 30m", timedelta(hours=1, minutes=30)),
            ("1d 2h 30m", timedelta(days=1, hours=2, minutes=30)),
            ("1h\t30m", timedelta(hours=1, minutes=30)),
        ],
    )
    def test_timedelta_allows_whitespace_between_components(
        self, raw: str, expected: timedelta
    ) -> None:
        """Whitespace-separated duration components remain supported."""

        class Config(DotEnvConfig):
            span: timedelta = Field()

        config = Config.load_from_dict({"SPAN": raw})
        assert config.span == expected

    @pytest.mark.parametrize("raw", ["1hour", "1h; rm -rf /", "30m extra", "1 h", "1h 30"])
    def test_timedelta_rejects_unconsumed_input(self, raw: str) -> None:
        """The whole string must be a duration; a discarded tail is rejected."""

        class Config(DotEnvConfig):
            span: timedelta = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"SPAN": raw})

        assert "Invalid timedelta format" in str(exc_info.value)

    def test_direct_timedelta_parsing_still_rejects_blank_input(self) -> None:
        """Direct callers keep the blank-input rejection; the unset path is load-time only."""

        with pytest.raises(ValueError, match="Invalid timedelta format"):
            parse_timedelta("   ")

        with pytest.raises(TypeCoercionError, match="Invalid timedelta format"):
            coerce_timedelta("   ", "span", "SPAN")

    def test_whitespace_only_external_value_is_unset(self) -> None:
        """A whitespace-only external value is unset, so a required timedelta is missing."""

        class Config(DotEnvConfig):
            span: timedelta = Field()

        with pytest.raises(MissingFieldError):
            Config.load_from_dict({"SPAN": "   "})

    @pytest.mark.parametrize(
        "raw", ["1e20", "999999999999999999999w", "1e400h-1e400h", "P999999999999D"]
    )
    def test_timedelta_overflow_raises_type_coercion_error(self, raw: str) -> None:
        """An unrepresentable duration is a coercion error, never a raw OverflowError."""

        class Config(DotEnvConfig):
            span: timedelta = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"SPAN": raw})

        assert "Duration out of range" in str(exc_info.value)

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            pytest.param("PT5S", timedelta(seconds=5), id="seconds"),
            pytest.param("PT24H", timedelta(days=1), id="hours-roll-into-days"),
            pytest.param("P120D", timedelta(days=120), id="days"),
            pytest.param("P3650D", timedelta(days=3650), id="many-days"),
            pytest.param("P2W", timedelta(weeks=2), id="weeks"),
            pytest.param("P1W2D", timedelta(weeks=1, days=2), id="weeks-and-days"),
            pytest.param(
                "P1W2DT3H4M5S",
                timedelta(weeks=1, days=2, hours=3, minutes=4, seconds=5),
                id="all-components",
            ),
            pytest.param(
                "P1W2DT3H4M5.5S",
                timedelta(weeks=1, days=2, hours=3, minutes=4, seconds=5.5),
                id="fractional-seconds",
            ),
            pytest.param("PT1M", timedelta(minutes=1), id="minutes-not-calendar-months"),
            pytest.param("PT0.5S", timedelta(seconds=0.5), id="dot-fraction"),
            pytest.param("PT0,5S", timedelta(seconds=0.5), id="comma-fraction"),
            pytest.param("P0.5D", timedelta(days=0.5), id="fractional-days"),
            pytest.param("P1.5W", timedelta(weeks=1.5), id="fractional-weeks"),
            pytest.param("P1,5W", timedelta(weeks=1.5), id="fractional-weeks-comma"),
            pytest.param("PT1.5H", timedelta(hours=1.5), id="fractional-hours"),
            pytest.param(
                "P1DT2.5H", timedelta(days=1, hours=2.5), id="fraction-on-final-component"
            ),
            pytest.param("-PT30M", timedelta(minutes=-30), id="negative"),
            pytest.param("+PT5S", timedelta(seconds=5), id="explicit-positive"),
            pytest.param("p1dt2h", timedelta(days=1, hours=2), id="lowercase"),
            pytest.param("  PT5S\n", timedelta(seconds=5), id="outer-whitespace"),
            pytest.param("PT0S", timedelta(0), id="zero"),
            pytest.param(
                "P999999999DT0.000001S",
                timedelta(days=999_999_999, microseconds=1),
                id="max-range-microseconds",
            ),
            pytest.param("P999999999DT23H59M59.999999S", timedelta.max, id="maximum-timedelta"),
            pytest.param("-P999999999D", timedelta.min, id="minimum-timedelta"),
        ],
    )
    def test_iso_duration_parses_components(self, raw: str, expected: timedelta) -> None:
        """ISO-8601 durations map onto the exact timedelta they describe."""
        assert parse_timedelta(raw) == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            pytest.param("PT1H30M", timedelta(hours=1, minutes=30), id="minutes-and-hours"),
            pytest.param("-PT30M", timedelta(minutes=-30), id="negative"),
            pytest.param("P2W", timedelta(weeks=2), id="weeks"),
        ],
    )
    def test_timedelta_iso_durations_load_from_dict(self, raw: str, expected: timedelta) -> None:
        """A timedelta field accepts ISO-8601 values through the config entry point."""

        class Config(DotEnvConfig):
            span: timedelta = Field()

        assert Config.load_from_dict({"SPAN": raw}).span == expected

    @pytest.mark.parametrize(
        "raw",
        [
            pytest.param("P", id="empty-designator"),
            pytest.param("+P", id="signed-empty-designator"),
            pytest.param("-P", id="negative-empty-designator"),
            pytest.param("PT", id="empty-time-designator"),
            pytest.param("+PT", id="signed-empty-time-designator"),
            pytest.param("-PT", id="negative-empty-time-designator"),
            pytest.param("P1DT", id="dangling-time-separator"),
            pytest.param("P2WT", id="dangling-time-separator-after-weeks"),
            pytest.param("PT1.5H30M", id="fraction-not-on-final-component"),
            pytest.param("P1.5DT2H", id="date-fraction-with-time"),
            pytest.param("P0.5W1D", id="week-fraction-with-days"),
            pytest.param("PT1e2S", id="scientific-notation"),
            pytest.param("PT.5S", id="bare-leading-decimal-point"),
            pytest.param("PT5.S", id="bare-trailing-decimal-point"),
            pytest.param("P 1D", id="space-after-designator"),
            pytest.param("PT 5S", id="space-after-time-designator"),
            pytest.param("P1D T2H", id="space-before-time-separator"),
            pytest.param("PT-5S", id="per-component-sign"),
            pytest.param("P-1D", id="per-component-date-sign"),
            pytest.param("PT5Sfoo", id="trailing-garbage"),
            pytest.param("P1D2D", id="duplicate-unit"),
            pytest.param("PT1M1H", id="out-of-order-units"),
            pytest.param("PT\u0665S", id="non-ascii-digits"),
            pytest.param("PT1\u017f", id="unicode-long-s"),
        ],
    )
    def test_iso_duration_rejects_malformed_input(self, raw: str) -> None:
        """Anything outside the ISO-8601 duration grammar fails with the format hint."""
        with pytest.raises(ValueError) as exc_info:
            parse_timedelta(raw)

        message = str(exc_info.value)
        assert message.startswith(f"Invalid timedelta format: {raw}.")
        assert "PT5S" in message

    @pytest.mark.parametrize(
        "raw",
        [
            pytest.param("P1Y", id="years"),
            pytest.param("P1M", id="date-months"),
            pytest.param("P0Y", id="zero-years"),
            pytest.param("P0M", id="zero-date-months"),
            pytest.param("P1Y2M3D", id="mixed-calendar-and-days"),
            pytest.param("P1MT5S", id="calendar-month-with-time"),
            pytest.param("-P6M", id="negative-date-months"),
        ],
    )
    def test_iso_duration_rejects_calendar_units(self, raw: str) -> None:
        """Well-formed calendar durations are unrepresentable and explained actionably."""
        with pytest.raises(ValueError) as exc_info:
            parse_timedelta(raw)

        message = str(exc_info.value)
        assert message.startswith(f"Invalid timedelta format: {raw}.")
        assert "years ('Y')" in message
        assert "calendar months" in message
        assert "P30D" in message
        assert "PT30M" in message

    @pytest.mark.parametrize("raw", ["Python", "PM"])
    def test_iso_prefixed_non_durations_use_standard_error(self, raw: str) -> None:
        """A P-prefixed string that is not an ISO duration gets the generic error."""
        with pytest.raises(ValueError) as exc_info:
            parse_timedelta(raw)

        message = str(exc_info.value)
        assert message.startswith(f"Invalid timedelta format: {raw}.")
        assert "calendar months" not in message

    def test_iso_duration_malformed_surfaces_type_coercion_error(self) -> None:
        """Malformed ISO-8601 input reaches callers as a TypeCoercionError."""

        class Config(DotEnvConfig):
            span: timedelta = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"SPAN": "PT1.5H30M"})

        assert "Invalid timedelta format" in str(exc_info.value)

    def test_iso_duration_calendar_unit_surfaces_type_coercion_error(self) -> None:
        """A calendar duration surfaces the actionable message through coercion."""

        class Config(DotEnvConfig):
            span: timedelta = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"SPAN": "P1M"})

        message = str(exc_info.value)
        assert "Invalid timedelta format" in message
        assert "calendar months" in message

    @pytest.mark.parametrize(
        "raw",
        [
            pytest.param("P999999999999D", id="days-beyond-range"),
            pytest.param("-P999999999DT1S", id="negation-beyond-range"),
            pytest.param("P" + "9" * 5000 + "D", id="huge-integer"),
        ],
    )
    def test_iso_duration_out_of_range(self, raw: str) -> None:
        """An ISO duration beyond timedelta's range is a ValueError, not an OverflowError."""
        with pytest.raises(ValueError, match="Duration out of range"):
            parse_timedelta(raw)


class TestSecretStrType:
    """Test SecretStr type."""

    def test_secret_str_field(self) -> None:
        """Test SecretStr field."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field()

        config = Config.load_from_dict({"API_KEY": "secret-key-12345"})
        assert isinstance(config.api_key, SecretStr)
        assert config.api_key.get_secret_value() == "secret-key-12345"

    def test_secret_str_hidden_in_str(self) -> None:
        """Test that SecretStr hides value in str()."""

        class Config(DotEnvConfig):
            password: SecretStr = Field()

        config = Config.load_from_dict({"PASSWORD": "super-secret"})
        assert str(config.password) == "**********"
        assert "super-secret" not in str(config.password)

    def test_secret_str_hidden_in_repr(self) -> None:
        """Test that SecretStr hides value in repr()."""

        class Config(DotEnvConfig):
            token: SecretStr = Field()

        config = Config.load_from_dict({"TOKEN": "my-token"})
        assert repr(config.token) == "SecretStr('**********')"
        assert "my-token" not in repr(config.token)

    def test_secret_str_equality(self) -> None:
        """Test SecretStr equality."""
        secret1 = SecretStr("same-value")
        secret2 = SecretStr("same-value")
        secret3 = SecretStr("different-value")

        assert secret1 == secret2
        assert secret1 != secret3
        assert secret1 != "same-value"  # Not equal to plain string

    def test_secret_str_hashable(self) -> None:
        """Test SecretStr is hashable."""
        secret = SecretStr("my-secret")
        # Should be able to use in sets/dicts
        secret_set = {secret}
        assert secret in secret_set

    def test_secret_str_rejects_nested_secret_str(self) -> None:
        """Constructing from another SecretStr raises instead of nesting."""
        with pytest.raises(TypeError, match="SecretStr"):
            SecretStr(SecretStr("inner"))  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    def test_secret_str_deepcopy_preserves_subclass_type(self) -> None:
        """deepcopy of a SecretStr subclass keeps the subclass type.

        pyright checks these assignments in CI. ``copy.deepcopy`` infers
        from its argument, so the direct ``__deepcopy__`` call is what
        fails if ``SecretStr.__deepcopy__`` stops returning ``Self``.
        """

        class ApiKey(SecretStr):
            pass

        key: ApiKey = deepcopy(ApiKey("sk-123"))
        copied: ApiKey = key.__deepcopy__({})
        assert copied.get_secret_value() == "sk-123"

    def test_secret_str_rejects_non_str_input(self) -> None:
        """Non-str construction input raises, naming the offending type."""
        with pytest.raises(TypeError, match="int"):
            SecretStr(123)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    def test_get_secret_value_always_returns_str(self) -> None:
        """The construction guard keeps get_secret_value()'s return a str."""
        unwrapped = SecretStr("round-trip").get_secret_value()
        assert isinstance(unwrapped, str)
        assert SecretStr(unwrapped).get_secret_value() == "round-trip"

    @pytest.mark.parametrize(
        "raw",
        ["", "   ", "\u00a0", "\u2003", "\u3000", "\u200b", "a", " a "],
        ids=["empty", "spaces", "nbsp", "em-space", "ideographic", "zero-width", "word", "padded"],
    )
    def test_secret_str_truthiness_matches_len(self, raw: str) -> None:
        """bool(secret) matches the plain-string invariant bool(x) == len(x) > 0."""
        secret = SecretStr(raw)
        assert bool(secret) == (len(secret) > 0)

    def test_blank_secret_is_truthy(self) -> None:
        """A whitespace-only secret is truthy, like any non-empty str."""
        assert bool(SecretStr("")) is False
        assert bool(SecretStr("   ")) is True

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("", True),
            ("   ", True),
            ("\t\n\r\f\v", True),
            ("\u00a0\u2003\u3000", True),
            ("\u200b", False),
            ("secret", False),
            (" secret ", False),
        ],
        ids=[
            "empty",
            "ascii-spaces",
            "ascii-control",
            "unicode-spaces",
            "zero-width",
            "word",
            "padded",
        ],
    )
    def test_is_blank_matches_string_strip(self, raw: str, expected: bool) -> None:
        """is_blank() agrees with not value.strip() across Unicode whitespace."""
        assert SecretStr(raw).is_blank() is expected

    def test_is_blank_matches_strip_for_every_unicode_code_point(self) -> None:
        """Every single-code-point string follows str.strip() blankness."""
        for codepoint in range(sys.maxunicode + 1):
            raw = chr(codepoint)
            assert SecretStr(raw).is_blank() is (not raw.strip()), f"U+{codepoint:04X}"

    def test_is_blank_on_loaded_config_value(self) -> None:
        """is_blank() works on loaded fields without unwrapping plaintext."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field()

        blank = Config.load_from_dict({"API_KEY": "\u3000"})
        assert blank.api_key.is_blank() is True
        assert bool(blank.api_key) is True

        populated = Config.load_from_dict({"API_KEY": "real-key"})
        assert populated.api_key.is_blank() is False

    def test_secret_str_subclass_inherits_bool_and_is_blank(self) -> None:
        """Subclasses inherit both methods unchanged."""

        class ApiKey(SecretStr):
            pass

        key = ApiKey("  ")
        assert bool(key) is True
        assert key.is_blank() is True
        assert ApiKey("token").is_blank() is False

    def test_secret_str_with_validation(self) -> None:
        """Test SecretStr with min_length validation."""

        class Config(DotEnvConfig):
            jwt_secret: SecretStr = Field(min_length=32)

        # Valid
        config = Config.load_from_dict({"JWT_SECRET": "a" * 32})
        assert len(config.jwt_secret.get_secret_value()) == 32

        # Invalid - too short
        # Note: SecretStr validation happens on the string value before wrapping
        from dotenvmodel import ConstraintViolationError

        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"JWT_SECRET": "short"})


type _SecretToken = SecretStr
type _PlainToken = str
type _SecretBox[T] = tuple[T, SecretStr]
type _PlainBox[T] = list[T]
type _RecursivePlain = list[_RecursivePlain]
type _RecursiveSecret = SecretStr | list[_RecursiveSecret]
type _RecursiveGeneric[T] = T | list[_RecursiveGeneric[T]]
type _JsonValue = str | int | list[_JsonValue] | dict[str, _JsonValue]


class TestContainsSensitiveType:
    """The recursive sensitive-type predicate and its scalar-only sibling.

    Masking decisions key off the declared annotation, so ``list[SecretStr]``
    must be recognised as sensitive before any element is wrapped. Both
    predicates live in ``dotenvmodel.types``: ``contains_sensitive_type``
    answers the recursive question, while ``is_sensitive_type`` stays
    scalar-only because it also gates constructing a declared wrapper.
    """

    @pytest.mark.parametrize(
        "annotation",
        [
            pytest.param(SecretStr, id="secretstr"),
            pytest.param(BaseDsn, id="base-dsn"),
            pytest.param(HttpUrl, id="http-url"),
            pytest.param(SecretStr | None, id="optional-secretstr"),
            pytest.param(list[SecretStr], id="list"),
            pytest.param(dict[str, SecretStr], id="dict-value"),
            pytest.param(dict[SecretStr, str], id="dict-key"),
            pytest.param(set[SecretStr], id="set"),
            pytest.param(frozenset[SecretStr], id="frozenset"),
            pytest.param(tuple[SecretStr, ...], id="tuple"),
            pytest.param(list[PostgresDsn], id="list-dsn"),
            pytest.param(list[list[SecretStr]], id="nested-list"),
            pytest.param(list[SecretStr] | None, id="optional-list"),
            pytest.param(Annotated[list[SecretStr], "meta"], id="annotated"),
            pytest.param(EnumWithSensitiveValues, id="enum"),
            pytest.param(list[EnumWithSensitiveValues], id="list-enum"),
        ],
    )
    def test_detects_sensitive_types_at_any_depth(self, annotation: Any) -> None:
        assert contains_sensitive_type(annotation) is True

    @pytest.mark.parametrize(
        "annotation",
        [
            pytest.param(str, id="str"),
            pytest.param(list[str], id="list-str"),
            pytest.param(dict[str, int], id="dict-str-int"),
            pytest.param(Json[list[SecretStr]], id="json"),
            pytest.param(Json[dict[str, _JsonValue]], id="recursive-json"),
        ],
    )
    def test_ignores_annotations_without_sensitive_types(self, annotation: Any) -> None:
        assert contains_sensitive_type(annotation) is False

    def test_scalar_predicate_does_not_unwrap_collections(self) -> None:
        """Bare-``str`` re-wrapping must never construct a generic alias."""
        assert is_sensitive_type(SecretStr) is True
        assert is_sensitive_type(PostgresDsn | None) is True
        assert is_sensitive_type(list[SecretStr]) is False
        assert is_sensitive_type(dict[str, PostgresDsn]) is False

    def test_detects_pep695_type_aliases_and_fails_closed_on_cycles(self) -> None:
        assert contains_sensitive_type(_SecretToken) is True
        assert contains_sensitive_type(list[_SecretToken]) is True
        assert contains_sensitive_type(_SecretBox[int]) is True
        assert contains_sensitive_type(_PlainBox[SecretStr]) is True
        assert contains_sensitive_type(_RecursiveSecret) is True
        assert contains_sensitive_type(_RecursiveGeneric[SecretStr]) is True
        # Unresolvable recursive aliases fail closed as sensitive.
        assert contains_sensitive_type(_RecursivePlain) is True
        assert contains_sensitive_type(_RecursiveGeneric[int]) is True

        assert contains_sensitive_type(_PlainToken) is False
        assert contains_sensitive_type(_PlainBox[int]) is False

    def test_field_sensitivity_rejects_non_bool_explicit_flag(self) -> None:
        invalid: Any = ["hunter2"]

        with pytest.raises(TypeError) as exc_info:
            is_field_sensitive(sensitive=invalid)

        message = str(exc_info.value)
        assert "sensitive" in message
        assert "list" in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")


class TestRootTypeExports:
    """The package root re-exports the public DSN base type."""

    def test_base_dsn_is_exported_from_package_root(self) -> None:
        """`from dotenvmodel import BaseDsn` resolves to the same class."""
        import dotenvmodel
        from dotenvmodel import BaseDsn as RootBaseDsn

        assert RootBaseDsn is BaseDsn
        assert "BaseDsn" in dotenvmodel.__all__
