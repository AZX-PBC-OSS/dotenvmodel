"""Tests for Field constraint declaration and ge/le/gt/lt enforcement."""

import math
import typing
from collections import UserList
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import Enum, IntEnum, StrEnum
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID

import pytest

from dotenvmodel import (
    ConstraintViolationError,
    DotEnvConfig,
    Field,
    HttpUrl,
    Json,
    SecretStr,
    TypeCoercionError,
)
from dotenvmodel.fields import FieldInfo
from tests.conftest import assert_secret_absent_from_chain

type ReleaseDate = date
type RatioSetting = float
type PortSetting = int
type AmountSetting = Decimal
type LevelSetting = Literal["Dev", "dev"]
type EnvNameSetting = str
type MaybeEnvNameSetting = str | None
type SessionSecretSetting = SecretStr
type RequiredFilePath = Path
type MaybeRequiredFilePath = Path | None


class _Color(Enum):
    RED = "red"


class _OutputFormat(StrEnum):
    FAST = "fast"


class _CustomText(str):
    """A custom str subclass: `reject_blank` only accepts the exact ``str``."""


class _StampPath(Path):
    """A Path subclass annotation: path options only accept exact ``Path``."""


class _PathlessSection(DotEnvConfig):
    name: str = Field(default="plain")


def _config_class(field_type: Any, field_info: FieldInfo) -> type[DotEnvConfig]:
    """Build a one-field config class for the constraint parametrizations."""
    namespace: dict[str, Any] = {
        "__annotations__": {"value": field_type},
        "value": field_info,
    }
    return type("Config", (DotEnvConfig,), namespace)


def _field_declaring(option: str, value: Any) -> FieldInfo:
    """Declare one Path option by name, for the option-validation matrix."""
    if option == "resolve_path":
        return Field(resolve_path=value)
    if option == "require_exists":
        return Field(require_exists=value)
    if option == "require_file":
        return Field(require_file=value)
    if option == "require_dir":
        return Field(require_dir=value)
    raise AssertionError(f"not a path option: {option}")


class TestFieldConstraintValidation:
    """Test that Field() validates constraint parameters."""

    def test_ge_greater_than_le(self) -> None:
        """Test that ge > le raises ValueError."""
        with pytest.raises(ValueError) as exc_info:
            Field(ge=10, le=5)

        assert "ge" in str(exc_info.value)
        assert "le" in str(exc_info.value)
        assert "cannot be greater than" in str(exc_info.value).lower()

    def test_gt_greater_than_or_equal_lt(self) -> None:
        """Test that gt >= lt raises ValueError."""
        with pytest.raises(ValueError) as exc_info:
            Field(gt=10, lt=10)

        assert "gt" in str(exc_info.value)
        assert "lt" in str(exc_info.value)
        assert "must be less than" in str(exc_info.value).lower()

    def test_min_length_greater_than_max_length(self) -> None:
        """Test that min_length > max_length raises ValueError."""
        with pytest.raises(ValueError) as exc_info:
            Field(min_length=10, max_length=5)

        assert "min_length" in str(exc_info.value)
        assert "max_length" in str(exc_info.value)
        assert "cannot be greater than" in str(exc_info.value).lower()

    def test_min_items_greater_than_max_items(self) -> None:
        """Test that min_items > max_items raises ValueError."""
        with pytest.raises(ValueError) as exc_info:
            Field(min_items=10, max_items=5)

        assert "min_items" in str(exc_info.value)
        assert "max_items" in str(exc_info.value)
        assert "cannot be greater than" in str(exc_info.value).lower()

    def test_invalid_constraint_type(self) -> None:
        """Test that unsupported ge/le/gt/lt values raise TypeError."""
        with pytest.raises(TypeError) as exc_info:
            Field(ge="10")  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        assert "ge" in str(exc_info.value)
        assert "int, float, Decimal, timedelta, datetime, or date" in str(exc_info.value)

    def test_bool_bound_rejected(self) -> None:
        """bool is an int subclass, but it is never a meaningful bound."""
        with pytest.raises(TypeError, match="ge must be int, float, Decimal"):
            Field(ge=True)

    def test_negative_min_length(self) -> None:
        """Test that negative min_length raises ValueError."""
        with pytest.raises(ValueError) as exc_info:
            Field(min_length=-1)

        assert "min_length" in str(exc_info.value)
        assert "non-negative" in str(exc_info.value).lower()

    def test_negative_min_items(self) -> None:
        """Test that negative min_items raises ValueError."""
        with pytest.raises(ValueError) as exc_info:
            Field(min_items=-1)

        assert "min_items" in str(exc_info.value)
        assert "non-negative" in str(exc_info.value).lower()

    def test_invalid_uuid_version(self) -> None:
        """Test that invalid UUID version raises ValueError."""
        with pytest.raises(ValueError) as exc_info:
            Field(uuid_version=6)

        assert "uuid_version" in str(exc_info.value)
        assert "1, 3, 4, or 5" in str(exc_info.value)

    def test_invalid_regex_pattern(self) -> None:
        """Test that invalid regex pattern raises ValueError."""
        with pytest.raises(ValueError) as exc_info:
            Field(regex="[invalid(regex")

        assert "regex" in str(exc_info.value).lower()
        assert "invalid" in str(exc_info.value).lower()

    def test_both_default_and_default_factory(self) -> None:
        """Test that specifying both default and default_factory raises ValueError."""
        with pytest.raises(ValueError) as exc_info:
            Field(default="value", default_factory=lambda: "value")

        assert "default" in str(exc_info.value).lower()
        assert "default_factory" in str(exc_info.value).lower()

    def test_valid_constraints(self) -> None:
        """Test that valid constraints are accepted."""
        numeric = Field(ge=5, le=10)
        assert (numeric.ge, numeric.le) == (5, 10)
        exclusive = Field(gt=5, lt=10)
        assert (exclusive.gt, exclusive.lt) == (5, 10)
        length = Field(min_length=5, max_length=10)
        assert (length.min_length, length.max_length) == (5, 10)
        items = Field(min_items=1, max_items=5)
        assert (items.min_items, items.max_items) == (1, 5)
        assert Field(uuid_version=4).uuid_version == 4
        assert Field(regex=r"^\d+$").regex == r"^\d+$"
        assert Field(default="test").default == "test"
        assert Field(default_factory=list).default_factory is list

    def test_equal_ge_le(self) -> None:
        """Test that ge == le is valid."""
        field = Field(ge=5, le=5)
        assert (field.ge, field.le) == (5, 5)

    def test_decimal_constraints(self) -> None:
        """Test that Decimal values work for numeric constraints."""
        inclusive = Field(ge=Decimal("0"), le=Decimal("1"))
        assert (inclusive.ge, inclusive.le) == (Decimal("0"), Decimal("1"))
        exclusive = Field(gt=Decimal("0"), lt=Decimal("1"))
        assert (exclusive.gt, exclusive.lt) == (Decimal("0"), Decimal("1"))

    def test_temporal_constraints_accepted(self) -> None:
        """timedelta, datetime, and date bounds are all valid declarations."""
        duration = Field(ge=timedelta(minutes=1), le=timedelta(hours=1))
        assert (duration.ge, duration.le) == (timedelta(minutes=1), timedelta(hours=1))
        moment = Field(ge=datetime(2025, 1, 1, tzinfo=UTC), lt=datetime(2026, 1, 1, tzinfo=UTC))
        assert (moment.ge, moment.lt) == (
            datetime(2025, 1, 1, tzinfo=UTC),
            datetime(2026, 1, 1, tzinfo=UTC),
        )
        day = Field(ge=date(2025, 1, 1), lt=date(2026, 1, 1))
        assert (day.ge, day.lt) == (date(2025, 1, 1), date(2026, 1, 1))

    def test_mixed_bound_families_rejected(self) -> None:
        """One field has one value family, so mixed-family bounds cannot compare."""
        with pytest.raises(ValueError, match="same value family"):
            Field(ge=date(2025, 1, 1), le=datetime(2025, 2, 1, tzinfo=UTC))
        with pytest.raises(ValueError, match="same value family"):
            Field(ge=1, le=timedelta(seconds=1))
        with pytest.raises(ValueError, match="same value family"):
            Field(gt=timedelta(0), lt=date(2025, 1, 1))

    def test_mixed_naive_and_aware_datetime_bounds_rejected(self) -> None:
        """A naive and an aware datetime can never be ordered against each other."""
        with pytest.raises(ValueError, match="all timezone-aware or all naive"):
            Field(ge=datetime(2025, 1, 1), le=datetime(2025, 2, 1, tzinfo=UTC))  # noqa: DTZ001 — the naive bound is what the test mixes

    def test_aware_datetime_bounds_accepted(self) -> None:
        field = Field(ge=datetime(2025, 1, 1, tzinfo=UTC), lt=datetime(2025, 2, 1, tzinfo=UTC))
        assert (field.ge, field.lt) == (
            datetime(2025, 1, 1, tzinfo=UTC),
            datetime(2025, 2, 1, tzinfo=UTC),
        )

    def test_impossible_temporal_intervals_rejected(self) -> None:
        """All four interval contradictions fail at declaration for each family."""
        with pytest.raises(ValueError, match="cannot be greater than"):
            Field(ge=timedelta(hours=2), le=timedelta(hours=1))
        with pytest.raises(ValueError, match="must be less than"):
            Field(gt=timedelta(hours=1), lt=timedelta(hours=1))
        with pytest.raises(ValueError, match="cannot be greater than or equal to"):
            Field(ge=date(2025, 1, 1), lt=date(2025, 1, 1))
        with pytest.raises(ValueError, match="cannot be greater than or equal to"):
            Field(gt=datetime(2025, 1, 1, tzinfo=UTC), le=datetime(2025, 1, 1, tzinfo=UTC))

    def test_impossible_exclusive_intervals_rejected_for_numbers(self) -> None:
        """The `ge >= lt` and `gt >= le` contradictions also hold for numbers."""
        with pytest.raises(ValueError, match="ge \\(5\\)"):
            Field(ge=5, lt=5)
        with pytest.raises(ValueError, match="gt \\(5\\)"):
            Field(gt=5, le=5)

    def test_nan_numeric_bounds_rejected(self) -> None:
        """A NaN bound would compare false against every value; reject it."""
        with pytest.raises(ValueError, match="ge cannot be NaN"):
            Field(ge=float("nan"))
        with pytest.raises(ValueError, match="le cannot be NaN"):
            Field(le=Decimal("NaN"))
        with pytest.raises(ValueError, match="gt cannot be NaN"):
            Field(gt=float("nan"))
        with pytest.raises(ValueError, match="lt cannot be NaN"):
            Field(lt=Decimal("sNaN"))

    def test_signaling_nan_bound_rejected_before_constraint_comparison(self) -> None:
        """A signaling-NaN bound must not escape as decimal.InvalidOperation."""
        with pytest.raises(ValueError, match="ge cannot be NaN"):
            Field(ge=Decimal("sNaN"), le=Decimal("1"))


class TestBoundAnnotationCompatibility:
    """A bound must match the value family of the field it constrains."""

    def test_date_bound_on_datetime_field_rejected(self) -> None:
        with pytest.raises(TypeError, match="cannot carry date bounds"):

            class Config(DotEnvConfig):
                moment: datetime = Field(ge=date(2025, 1, 1))

    def test_datetime_bound_on_date_field_rejected(self) -> None:
        with pytest.raises(TypeError, match="cannot carry datetime bounds"):

            class Config(DotEnvConfig):
                released: date = Field(ge=datetime(2025, 1, 1, tzinfo=UTC))

    def test_timedelta_bound_on_int_field_rejected(self) -> None:
        with pytest.raises(TypeError, match="cannot carry timedelta bounds"):

            class Config(DotEnvConfig):
                timeout: int = Field(ge=timedelta(seconds=1))

    def test_numeric_bound_on_temporal_field_rejected(self) -> None:
        with pytest.raises(TypeError, match="cannot carry numeric bounds"):

            class Config(DotEnvConfig):
                timeout: timedelta = Field(ge=0)

    def test_numeric_bound_on_str_field_rejected(self) -> None:
        """A bound on a text field would never be compared; reject it early."""
        with pytest.raises(TypeError, match="cannot carry numeric bounds"):

            class Config(DotEnvConfig):
                name: str = Field(ge=1)

    def test_bound_on_collection_field_rejected(self) -> None:
        """A bound on a collection could never apply to the whole value."""
        with pytest.raises(TypeError, match="cannot carry numeric bounds"):

            class Config(DotEnvConfig):
                ports: list[int] = Field(min_items=1, ge=1)

    def test_optional_and_aliased_annotations_are_accepted(self) -> None:
        class Config(DotEnvConfig):
            timeout: timedelta | None = Field(default=None, ge=timedelta(0))
            released: ReleaseDate | None = Field(default=None, ge=date(2025, 1, 1))
            port: int | None = Field(default=None, ge=1)

        loaded = Config.load_from_dict({})

        assert loaded.timeout is None
        assert loaded.released is None

    def test_forward_reference_annotation_is_checked_after_resolution(self) -> None:
        with pytest.raises(TypeError, match="cannot carry date bounds"):

            class Config(DotEnvConfig):
                moment: "datetime" = Field(ge=date(2025, 1, 1))

    def test_inherited_field_keeps_its_own_declaration(self) -> None:
        """A subclass inheriting a valid field does not re-check its base's annotation."""

        class Base(DotEnvConfig):
            ttl: timedelta = Field(default=timedelta(minutes=5), ge=timedelta(0))

        class Child(Base):
            pass

        assert Child.load_from_dict({"TTL": "PT10M"}).ttl == timedelta(minutes=10)

    def test_int_enum_field_keeps_its_numeric_bounds(self) -> None:
        """Bounds follow the value's runtime family, so an IntEnum stays numeric."""

        class Level(IntEnum):
            LOW = 1
            HIGH = 5

        class Config(DotEnvConfig):
            level: Level = Field(le=3)

        assert Config.load_from_dict({"LEVEL": "LOW"}).level is Level.LOW

        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"LEVEL": "HIGH"})

    def test_integer_literal_field_keeps_its_numeric_bounds(self) -> None:
        """Integer Literal members load as ints and remain numerically bounded."""

        class Config(DotEnvConfig):
            replicas: Literal[2, 3] = Field(ge=3)

        assert Config.load_from_dict({"REPLICAS": "3"}).replicas == 3

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"REPLICAS": "2"})

        assert exc_info.value.constraint == "ge=3"

    def test_boolean_literal_field_keeps_its_numeric_bounds(self) -> None:
        """Boolean field values remain numeric even though bool bounds are invalid."""

        class Config(DotEnvConfig):
            enabled: Literal[True, False] = Field(ge=1)

        assert Config.load_from_dict({"ENABLED": "true"}).enabled is True

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"ENABLED": "false"})

        assert exc_info.value.constraint == "ge=1"

    def test_split_integer_literals_keep_the_combined_declarations_bounds(self) -> None:
        class Config(DotEnvConfig):
            replicas: Literal[2] | Literal[3] = Field(ge=3)

        assert Config.load_from_dict({"REPLICAS": "3"}).replicas == 3

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"REPLICAS": "2"})

        assert exc_info.value.constraint == "ge=3"

    def test_scalar_json_field_keeps_its_numeric_bounds(self) -> None:
        """Numeric JSON values retain the bounds enforced before annotation checks."""

        class Config(DotEnvConfig):
            retries: Json[int] = Field(ge=3)

        assert Config.load_from_dict({"RETRIES": "3"}).retries == 3

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"RETRIES": "2"})

        assert exc_info.value.constraint == "ge=3"

    def test_temporal_enum_literal_field_accepts_matching_bounds(self) -> None:
        """A temporal Enum member keeps its runtime family inside Literal too."""

        class Window(timedelta, Enum):
            SHORT = (0, 5)
            LONG = (0, 10)

        class Config(DotEnvConfig):
            timeout: Literal[Window.SHORT, Window.LONG] = Field(gt=Window.SHORT)

        assert Config.load_from_dict({"TIMEOUT": "0:00:10"}).timeout is Window.LONG

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"TIMEOUT": "0:00:05"})

        # Enum coercion reads str(member.value), so that is the bound's wire form.
        assert exc_info.value.constraint == "gt=0:00:05"

    @pytest.mark.parametrize(
        ("field_type", "field_info", "sentinel"),
        [
            pytest.param(int | Literal["auto"], Field(ge=1), "auto", id="int"),
            pytest.param(float | Literal["auto"], Field(le=1.5), "auto", id="float"),
            pytest.param(Decimal | Literal["auto"], Field(gt=Decimal("0")), "auto", id="decimal"),
            pytest.param(bool | Literal["auto"], Field(ge=1), "auto", id="bool"),
            pytest.param(date | Literal["never"], Field(ge=date(2025, 1, 1)), "never", id="date"),
            pytest.param(
                datetime | Literal["never"],
                Field(ge=datetime(2025, 1, 1, tzinfo=UTC)),
                "never",
                id="datetime",
            ),
            pytest.param(
                timedelta | Literal["never"],
                Field(lt=timedelta(hours=1)),
                "never",
                id="timedelta",
            ),
            pytest.param(int | Literal["auto"] | None, Field(ge=1), "auto", id="optional-int"),
        ],
    )
    def test_a_union_carries_the_bound_of_its_scalar_arm(
        self, field_type: Any, field_info: FieldInfo, sentinel: str
    ) -> None:
        """The bound belongs to the arm that loads real values, sentinels aside."""

        config_cls = _config_class(field_type, field_info)
        # The class is built dynamically, so the checkers cannot see its field.
        loaded = cast("Any", config_cls.load_from_dict({"VALUE": sentinel}))

        assert loaded.value == sentinel

    @pytest.mark.parametrize(
        ("field_type", "field_info", "family"),
        [
            pytest.param(
                timedelta | Literal["never"], Field(ge=0), "numeric", id="numeric-on-timedelta"
            ),
            pytest.param(
                int | Literal["auto"], Field(ge=timedelta(0)), "timedelta", id="timedelta-on-int"
            ),
            pytest.param(
                date | Literal["never"],
                Field(ge=datetime(2025, 1, 1, tzinfo=UTC)),
                "datetime",
                id="datetime-on-date",
            ),
        ],
    )
    def test_a_union_rejects_a_bound_from_another_value_family(
        self, field_type: Any, field_info: FieldInfo, family: str
    ) -> None:
        with pytest.raises(TypeError, match=f"cannot carry {family} bounds"):
            _config_class(field_type, field_info)

    @pytest.mark.parametrize(
        "field_type",
        [
            pytest.param(_Color | Literal["hunter2-secret"], id="enum-scalar"),
            pytest.param(timedelta | Literal["hunter2-secret"], id="timedelta-scalar"),
        ],
    )
    def test_a_bound_family_error_never_renders_literal_members(self, field_type: Any) -> None:
        with pytest.raises(TypeError) as exc_info:
            _config_class(field_type, Field(ge=0, sensitive=True))

        assert "hunter2-secret" not in str(exc_info.value)

    def test_a_json_payload_union_keeps_the_bound_rejection(self) -> None:
        """A JSON payload is opaque, so its arms cannot justify a bound."""

        with pytest.raises(TypeError, match="cannot carry numeric bounds"):
            _config_class(Json[int | Literal["auto"]], Field(ge=1))


class TestTemporalBoundEnforcement:
    """ge/le/gt/lt enforce over timedelta, datetime, and date field values."""

    @pytest.mark.parametrize(
        ("build_field", "value", "constraint"),
        [
            pytest.param(lambda: Field(ge=timedelta(hours=1)), "30m", "ge=PT1H", id="ge"),
            pytest.param(lambda: Field(le=timedelta(hours=1)), "2h", "le=PT1H", id="le"),
            pytest.param(lambda: Field(gt=timedelta(hours=1)), "1h", "gt=PT1H", id="gt"),
            pytest.param(lambda: Field(lt=timedelta(hours=1)), "1h", "lt=PT1H", id="lt"),
        ],
    )
    def test_timedelta_field_rejects_out_of_range_value(
        self, build_field: Callable[[], FieldInfo], value: str, constraint: str
    ) -> None:
        config_cls = _config_class(timedelta, build_field())

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"VALUE": value})

        assert exc_info.value.constraint == constraint

    def test_timedelta_bound_is_inclusive_and_exclusive_as_declared(self) -> None:
        class Config(DotEnvConfig):
            at_least: timedelta = Field(ge=timedelta(minutes=5))
            below: timedelta = Field(lt=timedelta(minutes=5))

        loaded = Config.load_from_dict({"AT_LEAST": "5m", "BELOW": "299s"})

        assert loaded.at_least == timedelta(minutes=5)
        assert loaded.below == timedelta(seconds=299)

    @pytest.mark.parametrize(
        ("build_field", "value", "constraint"),
        [
            pytest.param(
                lambda: Field(ge=date(2025, 1, 1)), "2024-12-31", "ge=2025-01-01", id="ge"
            ),
            pytest.param(
                lambda: Field(le=date(2025, 1, 1)), "2025-01-02", "le=2025-01-01", id="le"
            ),
            pytest.param(
                lambda: Field(gt=date(2025, 1, 1)), "2025-01-01", "gt=2025-01-01", id="gt"
            ),
            pytest.param(
                lambda: Field(lt=date(2025, 1, 1)), "2025-01-01", "lt=2025-01-01", id="lt"
            ),
        ],
    )
    def test_date_field_rejects_out_of_range_value(
        self, build_field: Callable[[], FieldInfo], value: str, constraint: str
    ) -> None:
        config_cls = _config_class(date, build_field())

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"VALUE": value})

        assert exc_info.value.constraint == constraint

    def test_datetime_field_rejects_out_of_range_value(self) -> None:
        class Config(DotEnvConfig):
            starts_at: datetime = Field(ge=datetime(2025, 1, 1, tzinfo=UTC))

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"STARTS_AT": "2024-12-31T23:59:59Z"})

        assert exc_info.value.constraint == "ge=2025-01-01T00:00:00+00:00"
        assert exc_info.value.error_msg == (
            "Value must be greater than or equal to 2025-01-01T00:00:00+00:00"
        )

    def test_datetime_bound_is_inclusive_and_exclusive_as_declared(self) -> None:
        class Config(DotEnvConfig):
            at_least: datetime = Field(ge=datetime(2025, 1, 1, tzinfo=UTC))
            below: datetime = Field(lt=datetime(2025, 1, 1, tzinfo=UTC))

        loaded = Config.load_from_dict(
            {
                "AT_LEAST": "2025-01-01T00:00:00Z",
                "BELOW": "2024-12-31T23:59:59Z",
            }
        )

        assert loaded.at_least == datetime(2025, 1, 1, tzinfo=UTC)
        assert loaded.below == datetime(2024, 12, 31, 23, 59, 59, tzinfo=UTC)

    def test_naive_value_against_aware_bound_is_a_constraint_violation(self) -> None:
        """The comparison itself raises TypeError; report it as this library's error."""

        class Config(DotEnvConfig):
            starts_at: datetime = Field(ge=datetime(2025, 1, 1, tzinfo=UTC))

        with pytest.raises(ConstraintViolationError, match="naive datetime cannot be compared"):
            Config.load_from_dict({"STARTS_AT": "2025-01-15T10:30:00"})

    def test_aware_value_against_naive_bound_is_a_constraint_violation(self) -> None:
        class Config(DotEnvConfig):
            starts_at: datetime = Field(lt=datetime(2025, 1, 1))  # noqa: DTZ001 — the naive bound is what the test checks

        with pytest.raises(
            ConstraintViolationError, match="timezone-aware datetime cannot be compared"
        ):
            Config.load_from_dict({"STARTS_AT": "2024-12-31T10:30:00Z"})

    def test_bounds_apply_to_a_resolved_default(self) -> None:
        class Config(DotEnvConfig):
            ttl: timedelta = Field(default=timedelta(minutes=1), ge=timedelta(hours=1))

        with pytest.raises(ConstraintViolationError, match="greater than or equal to PT1H"):
            Config.load_from_dict({})

    def test_environment_load_enforces_a_temporal_bound(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The real environment path enforces bounds exactly like a dict load."""

        class Config(DotEnvConfig):
            released: date = Field(ge=date(2025, 1, 1))

        monkeypatch.setenv("RELEASED", "2024-12-31")

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load(env_dir=tmp_path)

        assert exc_info.value.env_var_name == "RELEASED"
        assert exc_info.value.constraint == "ge=2025-01-01"

    def test_mismatched_default_reports_a_constraint_violation(self) -> None:
        """A default of the wrong type cannot be ordered; never leak a raw TypeError."""

        class Config(DotEnvConfig):
            ttl: timedelta = Field(default=3600, ge=timedelta(0))

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({})

        assert exc_info.value.constraint == "bounds"
        assert "A value of type int cannot be compared" in exc_info.value.error_msg


class TestMultipleOfDeclaration:
    """`Field(multiple_of=...)` validates its step at declaration time."""

    @pytest.mark.parametrize(
        "step",
        [True, False, "5", 5j, timedelta(minutes=1), [1]],
        ids=["true", "false", "str", "complex", "timedelta", "list"],
    )
    def test_a_non_numeric_step_is_rejected(self, step: Any) -> None:
        with pytest.raises(TypeError, match="multiple_of must be int, float, or Decimal"):
            Field(multiple_of=step)  # Deliberately invalid declaration.

    @pytest.mark.parametrize(
        "step",
        [
            float("nan"),
            float("inf"),
            float("-inf"),
            Decimal("NaN"),
            Decimal("sNaN"),
            Decimal("Infinity"),
        ],
        ids=["nan", "inf", "-inf", "decimal-nan", "decimal-snan", "decimal-infinity"],
    )
    def test_a_non_finite_step_is_rejected(self, step: int | float | Decimal) -> None:
        """A signaling NaN must be reported as non-finite, not raise from a comparison."""
        with pytest.raises(ValueError, match="multiple_of must be finite"):
            Field(multiple_of=step)

    @pytest.mark.parametrize(
        "step",
        [0, -1, -0.5, -0.0, Decimal("0"), Decimal("-0"), Decimal("-1.5")],
        ids=[
            "zero",
            "negative-int",
            "negative-float",
            "negative-zero-float",
            "zero-decimal",
            "negative-zero-decimal",
            "negative-decimal",
        ],
    )
    def test_a_non_positive_step_is_rejected(self, step: int | float | Decimal) -> None:
        with pytest.raises(ValueError, match="multiple_of must be greater than zero"):
            Field(multiple_of=step)

    def test_an_invalid_step_is_reported_before_a_contradictory_finiteness_flag(self) -> None:
        """The step's own validity is decided in the required order."""
        with pytest.raises(TypeError, match="multiple_of must be int, float, or Decimal"):
            Field(multiple_of=True, finite=False)
        with pytest.raises(ValueError, match="multiple_of must be greater than zero"):
            Field(multiple_of=0, finite=False)
        with pytest.raises(ValueError, match="multiple_of must be finite"):
            Field(multiple_of=float("nan"), finite=False)

    def test_finite_false_cannot_be_combined_with_a_step(self) -> None:
        with pytest.raises(ValueError, match="finite=False cannot be combined with multiple_of"):
            Field(multiple_of=5, finite=False)

    def test_the_bounds_message_is_preserved_when_both_are_combined(self) -> None:
        """An existing bounds-only declaration keeps its established error text."""
        with pytest.raises(ValueError, match="finite=False cannot be combined with ge, le, gt"):
            Field(multiple_of=5, finite=False, ge=1)

    @pytest.mark.parametrize(
        "bounds",
        [
            pytest.param({"ge": timedelta(0)}, id="timedelta"),
            pytest.param({"lt": date(2025, 1, 1)}, id="date"),
            pytest.param({"ge": datetime(2025, 1, 1, tzinfo=UTC)}, id="datetime"),
        ],
    )
    def test_a_temporal_bound_cannot_be_combined_with_a_step(self, bounds: dict[str, Any]) -> None:
        with pytest.raises(ValueError, match="multiple_of requires a numeric field"):
            Field(multiple_of=5, **bounds)

    def test_numeric_bounds_combine_with_a_step(self) -> None:
        field_info = Field(ge=0, lt=100, multiple_of=10)

        assert field_info.multiple_of == 10
        assert (field_info.ge, field_info.lt) == (0, 100)

    def test_field_info_repr_shows_the_step_after_the_bounds(self) -> None:
        assert "multiple_of=100" in repr(FieldInfo(ge=0, lt=1000, multiple_of=100))
        assert "multiple_of" not in repr(FieldInfo())

    def test_field_info_equality_distinguishes_the_step(self) -> None:
        assert FieldInfo(multiple_of=5) == FieldInfo(multiple_of=5)
        assert FieldInfo(multiple_of=5) != FieldInfo(multiple_of=10)
        assert FieldInfo(multiple_of=5) != FieldInfo()


class TestMultipleOfAnnotationCompatibility:
    """A step only applies to the exact numeric annotations the loader produces."""

    @pytest.mark.parametrize(
        "field_type",
        [
            int,
            float,
            Decimal,
            int | None,
            float | None,
            Decimal | None,
            typing.Optional[int],  # noqa: UP045 — the legacy spelling is what the test checks
            PortSetting,
            RatioSetting,
            AmountSetting,
        ],
        ids=[
            "int",
            "float",
            "decimal",
            "optional-int",
            "optional-float",
            "optional-decimal",
            "typing-optional-int",
            "int-alias",
            "float-alias",
            "decimal-alias",
        ],
    )
    def test_supported_annotations_accept_a_step(self, field_type: Any) -> None:
        config_cls = _config_class(field_type, Field(multiple_of=2))

        assert config_cls.get_fields()["value"][1].multiple_of == 2

    @pytest.mark.parametrize(
        "field_type",
        [
            bool,
            bool | None,
            str,
            timedelta,
            date,
            datetime,
            list[int],
            dict[str, int],
            Literal["auto"],
            Json[int],
            int | float,
            timedelta | Literal["never"],
            _Color,
        ],
        ids=[
            "bool",
            "optional-bool",
            "str",
            "timedelta",
            "date",
            "datetime",
            "list",
            "dict",
            "standalone-literal",
            "json",
            "multi-numeric-union",
            "non-numeric-union-arm",
            "enum",
        ],
    )
    def test_unsupported_annotations_reject_a_step(self, field_type: Any) -> None:
        with pytest.raises(TypeError, match="cannot carry an exact divisibility check"):
            _config_class(field_type, Field(multiple_of=2))

    def test_an_int_enum_is_rejected_despite_being_an_int_subclass(self) -> None:
        class Level(IntEnum):
            LOW = 1

        with pytest.raises(TypeError, match="cannot carry an exact divisibility check"):
            _config_class(Level, Field(multiple_of=2))

    def test_a_custom_numeric_subclass_is_rejected(self) -> None:
        class WeirdInt(int):
            pass

        with pytest.raises(TypeError, match="cannot carry an exact divisibility check"):
            _config_class(WeirdInt, Field(multiple_of=2))

    def test_a_nested_section_is_rejected(self) -> None:
        with pytest.raises(TypeError, match="cannot carry an exact divisibility check"):
            _config_class(_PathlessSection, Field(multiple_of=2))

    def test_a_forward_reference_is_checked_after_resolution(self) -> None:
        with pytest.raises(TypeError, match="cannot carry an exact divisibility check"):

            class Config(DotEnvConfig):
                name: "str" = Field(multiple_of=2)

    def test_a_step_error_never_renders_literal_members(self) -> None:
        with pytest.raises(TypeError) as exc_info:
            _config_class(
                tuple[Literal["hunter2-secret"], int],
                Field(multiple_of=2, sensitive=True),
            )

        assert "hunter2-secret" not in str(exc_info.value)


class TestMultipleOfEnforcement:
    """`multiple_of` enforces exact numeric divisibility at load time."""

    @pytest.mark.parametrize(
        ("field_type", "step", "raw", "expected"),
        [
            pytest.param(int, 100, "300", 300, id="int-above"),
            pytest.param(int, 100, "0", 0, id="int-zero"),
            pytest.param(int, 100, "-300", -300, id="int-negative"),
            pytest.param(float, 0.1, "0.3", 0.3, id="float-tenths"),
            pytest.param(float, 0.25, "1.5", 1.5, id="float-quarters"),
            pytest.param(Decimal, Decimal("0.01"), "0.35", Decimal("0.35"), id="decimal-cents"),
            pytest.param(int, 2.5, "5", 5, id="int-with-float-step"),
            pytest.param(float, 2, "8", 8.0, id="float-with-int-step"),
            pytest.param(Decimal, 1, "0", Decimal("0"), id="decimal-zero"),
        ],
    )
    def test_an_exact_multiple_is_accepted(
        self, field_type: Any, step: int | float | Decimal, raw: str, expected: Any
    ) -> None:
        config_cls = _config_class(field_type, Field(multiple_of=step))

        loaded = config_cls.load_from_dict({"VALUE": raw})

        assert loaded.dict()["value"] == expected

    @pytest.mark.parametrize(
        ("field_type", "step", "raw"),
        [
            pytest.param(int, 100, "250", id="int"),
            pytest.param(int, 100, "-250", id="negative-int"),
            pytest.param(float, 0.1, "0.35", id="float"),
            pytest.param(Decimal, Decimal("0.01"), "0.355", id="decimal"),
            pytest.param(int, 2.5, "6", id="int-with-float-step"),
            pytest.param(float, 2, "9", id="float-with-int-step"),
            pytest.param(float, 0.5, "0.7", id="float-smaller-than-step"),
        ],
    )
    def test_a_non_multiple_is_rejected(
        self, field_type: Any, step: int | float | Decimal, raw: str
    ) -> None:
        config_cls = _config_class(field_type, Field(multiple_of=step))

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"VALUE": raw})

        assert exc_info.value.constraint == f"multiple_of={step}"
        assert exc_info.value.error_msg == f"Value must be a multiple of {step}"

    def test_none_on_an_optional_field_passes(self) -> None:
        config_cls = _config_class(int | None, Field(default=None, multiple_of=10))

        assert config_cls.load_from_dict({}).dict()["value"] is None

    def test_validate_false_skips_the_step(self) -> None:
        config_cls = _config_class(int, Field(multiple_of=10))

        assert config_cls.load_from_dict({"VALUE": "15"}, validate=False).dict()["value"] == 15

    @pytest.mark.parametrize(
        ("field_type", "step", "raw"),
        [
            pytest.param(float, 0.5, "nan", id="float-nan"),
            pytest.param(float, 0.5, "inf", id="float-inf"),
            pytest.param(float, 0.5, "-inf", id="float-negative-inf"),
            pytest.param(Decimal, Decimal("0.5"), "sNaN", id="decimal-signaling-nan"),
            pytest.param(Decimal, Decimal("0.5"), "Infinity", id="decimal-infinity"),
        ],
    )
    def test_a_non_finite_value_is_a_finiteness_violation(
        self, field_type: Any, step: int | float | Decimal, raw: str
    ) -> None:
        """A step can never divide a non-finite value, whatever the class policy."""
        config_cls = _config_class(field_type, Field(multiple_of=step))

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"VALUE": raw})

        assert exc_info.value.constraint == "finite"
        assert (
            exc_info.value.error_msg == "Value must be finite when a multiple_of constraint is set"
        )

    def test_a_wrong_typed_default_fails_closed(self) -> None:
        """bool is an int subclass but never a quantity, so it must not divide."""

        class Config(DotEnvConfig):
            amount: int = Field(default=True, multiple_of=5)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({})

        assert exc_info.value.constraint == "multiple_of=5"
        assert "A value of type bool cannot be checked" in exc_info.value.error_msg

    def test_a_resolved_default_is_checked(self) -> None:
        class Config(DotEnvConfig):
            amount: int = Field(default=250, multiple_of=100)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({})

        assert exc_info.value.constraint == "multiple_of=100"

    def test_bounds_are_checked_before_the_step(self) -> None:
        class Config(DotEnvConfig):
            amount: int = Field(default=0, ge=0, le=100, multiple_of=10)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"AMOUNT": "105"})

        assert exc_info.value.constraint == "le=100"


class TestFiniteDeclarationValidation:
    """`Field(finite=...)` is validated at declaration time."""

    @pytest.mark.parametrize(
        "build_field",
        [
            pytest.param(lambda: Field(finite=False, ge=0), id="ge"),
            pytest.param(lambda: Field(finite=False, le=0), id="le"),
            pytest.param(lambda: Field(finite=False, gt=0), id="gt"),
            pytest.param(lambda: Field(finite=False, lt=0), id="lt"),
            pytest.param(lambda: Field(finite=False, ge=date(2025, 1, 1)), id="ge-date"),
            pytest.param(
                lambda: Field(finite=False, le=datetime(2025, 1, 1, tzinfo=UTC)),
                id="le-datetime",
            ),
            pytest.param(lambda: Field(finite=False, gt=timedelta(0)), id="gt-timedelta"),
        ],
    )
    def test_finite_false_with_a_bound_is_rejected(
        self, build_field: Callable[[], FieldInfo]
    ) -> None:
        """A bounded numeric field always requires a finite value, whatever
        family the bound belongs to."""

        with pytest.raises(ValueError, match="finite=False cannot be combined"):
            build_field()

    @pytest.mark.parametrize("finite", [1, 0, "true", Decimal("1")], ids=repr)
    def test_non_bool_finite_is_rejected(self, finite: Any) -> None:
        with pytest.raises(TypeError, match="finite must be bool or None"):
            Field(finite=finite)  # Deliberately invalid declaration.

    @pytest.mark.parametrize(
        "field_type",
        [
            int,
            str,
            bool,
            list[float],
            int | None,
            dict[str, float],
            Json[float],
            date,
            datetime,
            timedelta,
        ],
        ids=[
            "int",
            "str",
            "bool",
            "list-float",
            "optional-int",
            "dict",
            "json-float",
            "date",
            "datetime",
            "timedelta",
        ],
    )
    @pytest.mark.parametrize("finite", [True, False])
    def test_explicit_finite_on_an_incompatible_annotation_is_rejected(
        self, field_type: Any, finite: bool
    ) -> None:
        with pytest.raises(
            TypeError,
            match=r"explicit Field\(finite=\.\.\.\) applies only to float, Decimal, and their Optional forms",
        ) as exc_info:
            _config_class(field_type, Field(finite=finite))
        assert "cannot hold a non-finite value" not in str(exc_info.value)

    def test_explicit_finite_on_a_nested_section_is_rejected(self) -> None:
        class Section(DotEnvConfig):
            pass

        with pytest.raises(
            TypeError,
            match=r"explicit Field\(finite=\.\.\.\) applies only to float, Decimal, and their Optional forms",
        ):
            _config_class(Section, Field(finite=True))

    @pytest.mark.parametrize(
        "field_type",
        [float, Decimal, float | None, Decimal | None],
        ids=["float", "decimal", "optional-float", "optional-decimal"],
    )
    @pytest.mark.parametrize("finite", [True, False])
    def test_explicit_finite_is_accepted_on_supported_annotations(
        self, field_type: Any, finite: bool
    ) -> None:
        config_cls = _config_class(field_type, Field(finite=finite))

        assert config_cls.get_fields()["value"][1].finite is finite

    def test_finite_on_a_pep695_alias_of_float_is_accepted(self) -> None:
        config_cls = _config_class(RatioSetting, Field(default=1.0, finite=True))

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"VALUE": "nan"})

        assert exc_info.value.constraint == "finite"

    def test_finite_on_a_pep695_alias_of_int_is_rejected(self) -> None:
        with pytest.raises(
            TypeError,
            match=r"explicit Field\(finite=\.\.\.\) applies only to float, Decimal, and their Optional forms",
        ):
            _config_class(PortSetting, Field(finite=True))

    def test_forward_reference_annotation_is_checked_after_resolution(self) -> None:
        with pytest.raises(
            TypeError,
            match=r"explicit Field\(finite=\.\.\.\) applies only to float, Decimal, and their Optional forms",
        ):

            class Config(DotEnvConfig):
                ratio: "int" = Field(finite=True)

    def test_allow_non_finite_false_checks_json_scalar_root_but_not_nested_containers(self) -> None:
        """Class-level allow_non_finite=False rejects non-finite JSON scalar roots, not container elements."""

        class Config(DotEnvConfig):
            allow_non_finite = False
            scalar_json: Json[float] = Field(default=1.0)
            list_json: Json[list[float]] = Field(default_factory=list)
            dict_json: Json[dict[str, float]] = Field(default_factory=dict)

        for raw in ("NaN", "Infinity", "-Infinity"):
            with pytest.raises(ConstraintViolationError) as exc_info:
                Config.load_from_dict({"SCALAR_JSON": raw})
            assert exc_info.value.constraint == "finite"

        loaded = Config.load_from_dict(
            {
                "SCALAR_JSON": "[NaN]",
                "LIST_JSON": "[NaN]",
                "DICT_JSON": '{"a": NaN}',
            }
        )
        assert isinstance(loaded.scalar_json, list) and math.isnan(loaded.scalar_json[0])
        assert math.isnan(loaded.list_json[0])
        assert math.isnan(loaded.dict_json["a"])

    def test_field_info_repr_renders_explicit_finite_false_and_true(self) -> None:
        """Explicit finite=False is visible in FieldInfo repr, while unset finite=None stays omitted."""
        assert "finite=False" in repr(FieldInfo(finite=False))
        assert "finite=True" in repr(FieldInfo(finite=True))
        assert "finite" not in repr(FieldInfo())

    @pytest.mark.parametrize(
        "field_type",
        [
            pytest.param(float | Literal["off"], id="float"),
            pytest.param(Decimal | Literal["off"], id="decimal"),
            pytest.param(float | Literal["off"] | None, id="optional-float"),
        ],
    )
    @pytest.mark.parametrize("finite", [True, False])
    def test_finite_is_accepted_on_a_float_or_decimal_union_arm(
        self, field_type: Any, finite: bool
    ) -> None:
        config_cls = _config_class(field_type, Field(finite=finite))

        assert config_cls.get_fields()["value"][1].finite is finite

    @pytest.mark.parametrize(
        "field_type",
        [
            pytest.param(int | Literal["auto"], id="int"),
            pytest.param(bool | Literal["auto"], id="bool"),
            pytest.param(timedelta | Literal["never"], id="timedelta"),
        ],
    )
    def test_finite_is_rejected_on_a_non_numeric_union_arm(self, field_type: Any) -> None:
        with pytest.raises(
            TypeError,
            match=r"explicit Field\(finite=\.\.\.\) applies only to float, Decimal, and their Optional forms",
        ):
            _config_class(field_type, Field(finite=True))

    def test_a_finite_error_never_renders_literal_members(self) -> None:
        with pytest.raises(TypeError) as exc_info:
            _config_class(int | Literal["hunter2-secret"], Field(finite=True, sensitive=True))

        assert "hunter2-secret" not in str(exc_info.value)

    @pytest.mark.parametrize(
        ("field_type", "field_info"),
        [
            pytest.param(
                Json[Literal["hunter2-secret"]],
                Field(finite=True, sensitive=True),
                id="explicit-sensitive-json-payload",
            ),
            pytest.param(
                tuple[Json[Literal["hunter2-secret"]], SecretStr],
                Field(finite=True),
                id="type-derived-sensitive-json-payload",
            ),
        ],
    )
    def test_a_sensitive_annotation_masks_the_whole_declared_type(
        self, field_type: Any, field_info: FieldInfo
    ) -> None:
        """A runtime generic reaches its parameters through str(), so mask it whole."""

        with pytest.raises(TypeError) as exc_info:
            _config_class(field_type, field_info)

        assert "hunter2-secret" not in str(exc_info.value)


class TestDropEmptyDeclaration:
    """`Field(drop_empty=True)` is validated at declaration time."""

    @pytest.mark.parametrize("drop_empty", [1, 0, "true", None], ids=repr)
    def test_non_bool_drop_empty_is_rejected(self, drop_empty: Any) -> None:
        with pytest.raises(TypeError, match="drop_empty must be bool"):
            Field(drop_empty=drop_empty)  # Deliberately invalid declaration.

    # `typing.List` and friends are the supported unparameterized spellings;
    # pyupgrade would otherwise rewrite the annotations under test.
    @pytest.mark.parametrize(
        "field_type",
        [
            list[str],
            set[int],
            tuple[str, ...],
            typing.List,  # noqa: UP006
            typing.Set,  # noqa: UP006
            typing.Tuple,  # noqa: UP006
            list[str] | None,
            set[int] | None,
            tuple[str, ...] | None,
        ],
        ids=[
            "list",
            "set",
            "variadic-tuple",
            "typing-list",
            "typing-set",
            "typing-tuple",
            "optional-list",
            "optional-set",
            "optional-tuple",
        ],
    )
    def test_delimited_collections_accept_drop_empty(self, field_type: Any) -> None:
        config_cls = _config_class(field_type, Field(default_factory=list, drop_empty=True))

        assert config_cls.get_fields()["value"][1].drop_empty is True

    # Bare builtin containers and `typing.Dict` reach no delimited parsing
    # path, so the option has nothing to filter there.
    @pytest.mark.parametrize(
        "field_type",
        [
            str,
            int,
            bool,
            list[str] | str,
            tuple[str, int],
            tuple[()],
            dict[str, str],
            dict[str, str] | None,
            typing.Dict,  # noqa: UP006
            Json[list],
            frozenset[str],
            list,
            set,
            tuple,
        ],
        ids=[
            "str",
            "int",
            "bool",
            "multi-member-union",
            "fixed-tuple",
            "empty-tuple",
            "dict",
            "optional-dict",
            "typing-dict",
            "json-list",
            "frozenset",
            "bare-list",
            "bare-set",
            "bare-tuple",
        ],
    )
    def test_annotations_without_delimited_items_reject_drop_empty(self, field_type: Any) -> None:
        with pytest.raises(
            TypeError, match=r"declares drop_empty=True, but its type .* does not parse"
        ):
            _config_class(field_type, Field(drop_empty=True))

    def test_a_nested_section_is_rejected(self) -> None:
        with pytest.raises(TypeError, match=r"does not parse delimited items"):
            _config_class(
                _PathlessSection, Field(default_factory=_PathlessSection, drop_empty=True)
            )

    def test_a_drop_empty_error_never_renders_literal_members(self) -> None:
        with pytest.raises(TypeError) as exc_info:
            _config_class(
                tuple[Literal["hunter2-secret"], int],
                Field(drop_empty=True, sensitive=True),
            )

        assert "hunter2-secret" not in str(exc_info.value)

    def test_field_info_repr_shows_drop_empty_only_when_enabled(self) -> None:
        assert "drop_empty=True" in repr(FieldInfo(drop_empty=True))
        assert "drop_empty" not in repr(FieldInfo())

    def test_field_info_equality_distinguishes_drop_empty(self) -> None:
        assert FieldInfo(drop_empty=True) == FieldInfo(drop_empty=True)
        assert FieldInfo(drop_empty=True) != FieldInfo()


class TestRejectBlankDeclaration:
    """`Field(reject_blank=True)` is limited to exact str and SecretStr fields."""

    @pytest.mark.parametrize("reject_blank", [1, 0, "true", None], ids=repr)
    def test_non_bool_reject_blank_is_rejected(self, reject_blank: Any) -> None:
        with pytest.raises(TypeError, match="reject_blank must be bool"):
            Field(reject_blank=reject_blank)  # Deliberately invalid declaration.

    def test_non_bool_reject_blank_error_names_only_the_type(self) -> None:
        offending: Any = "hunter2-secret"

        with pytest.raises(TypeError) as exc_info:
            Field(reject_blank=offending)

        assert str(exc_info.value) == "reject_blank must be bool, got str"
        assert "hunter2-secret" not in str(exc_info.value)

    @pytest.mark.parametrize(
        "field_type",
        [
            str,
            SecretStr,
            str | None,
            SecretStr | None,
            EnvNameSetting,
            MaybeEnvNameSetting,
            SessionSecretSetting,
        ],
        ids=[
            "str",
            "secretstr",
            "optional-str",
            "optional-secretstr",
            "str-alias",
            "optional-str-alias",
            "secretstr-alias",
        ],
    )
    def test_supported_annotations_accept_reject_blank(self, field_type: Any) -> None:
        config_cls = _config_class(field_type, Field(reject_blank=True))

        assert config_cls.get_fields()["value"][1].reject_blank is True

    @pytest.mark.parametrize(
        "field_type",
        [
            HttpUrl,
            _CustomText,
            _OutputFormat,
            Literal["fast", "slow"],
            int | Literal["auto"],
            list[str],
            int,
            bool,
        ],
        ids=[
            "dsn",
            "str-subclass",
            "strenum",
            "literal",
            "disjoint-union",
            "collection",
            "int",
            "bool",
        ],
    )
    def test_other_annotations_are_rejected(self, field_type: Any) -> None:
        with pytest.raises(
            TypeError,
            match=(
                r"declares reject_blank=True, which is not supported for type .*; "
                r"reject_blank applies only to str, SecretStr, and their Optional forms"
            ),
        ):
            _config_class(field_type, Field(reject_blank=True))

    @pytest.mark.parametrize(
        "field_type",
        [int, list[str], HttpUrl, Literal["fast", "slow"]],
        ids=["int", "collection", "dsn", "literal"],
    )
    def test_reject_blank_false_is_legal_on_any_annotation(self, field_type: Any) -> None:
        config_cls = _config_class(field_type, Field(reject_blank=False))

        assert config_cls.get_fields()["value"][1].reject_blank is False

    def test_a_str_subclass_with_equality_overload_is_still_rejected(self) -> None:
        class TextMeta(type):
            def __eq__(cls, other: object) -> bool:
                return other is str

        class Text(str, metaclass=TextMeta):
            pass

        with pytest.raises(TypeError, match="reject_blank applies only to str, SecretStr"):
            _config_class(Text, Field(reject_blank=True))

    def test_a_sensitive_declaration_error_never_renders_its_type(self) -> None:
        with pytest.raises(TypeError) as exc_info:
            _config_class(
                int | Literal["hunter2-secret"],
                Field(reject_blank=True, sensitive=True),
            )

        assert_secret_absent_from_chain(exc_info.value, "hunter2-secret")
        assert "<sensitive>" in str(exc_info.value)

    def test_a_type_derived_sensitive_declaration_error_masks_literal_members(self) -> None:
        with pytest.raises(TypeError) as exc_info:
            _config_class(
                tuple[Literal["hunter2-secret"], SecretStr],
                Field(reject_blank=True),
            )

        assert_secret_absent_from_chain(exc_info.value, "hunter2-secret")
        assert "<sensitive>" in str(exc_info.value)

    def test_a_declaration_tolerates_an_alias_it_cannot_expand(self) -> None:
        """There is no live type to judge, so load owns the alias failure."""
        namespace: dict[str, Any] = {}
        exec("type Loop = Loop\n", namespace)  # the cycle needs lazy alias source

        config_cls = _config_class(namespace["Loop"], Field(reject_blank=True))

        with pytest.raises(TypeCoercionError, match="cyclic type alias"):
            config_cls.load_from_dict({})

    def test_a_deferred_alias_that_loads_as_str_is_enforced(self) -> None:
        namespace: dict[str, Any] = {"DotEnvConfig": DotEnvConfig, "Field": Field}
        exec(
            "type DeferredText = DeferredName\n"
            "class Config(DotEnvConfig):\n"
            "    value: DeferredText = Field(reject_blank=True)\n"
            "DeferredName = str\n",
            namespace,
        )

        config_cls = namespace["Config"]

        assert config_cls.load_from_dict({"VALUE": "  token  "}).value == "  token  "
        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"VALUE": "   "})

        assert exc_info.value.constraint == "reject_blank=True"

    def test_a_deferred_alias_resolving_to_another_type_fails_at_load(self) -> None:
        namespace: dict[str, Any] = {"DotEnvConfig": DotEnvConfig, "Field": Field}
        exec(
            "type DeferredValue = DeferredNumber\n"
            "class Config(DotEnvConfig):\n"
            "    value: DeferredValue = Field(default=0, reject_blank=True)\n"
            "DeferredNumber = int\n",
            namespace,
        )

        with pytest.raises(TypeCoercionError, match="reject_blank applies only to str, SecretStr"):
            namespace["Config"].load_from_dict({})

    def test_a_deferred_alias_resolving_to_a_sensitive_unsupported_type_masks_its_type(
        self,
    ) -> None:
        namespace: dict[str, Any] = {
            "DotEnvConfig": DotEnvConfig,
            "Field": Field,
            "Literal": Literal,
            "SecretStr": SecretStr,
        }
        exec(
            "type DeferredSecret = DeferredShape\n"
            "class Config(DotEnvConfig):\n"
            "    value: DeferredSecret = Field(reject_blank=True)\n"
            'DeferredShape = tuple[Literal["hunter2-secret"], SecretStr]\n',
            namespace,
        )

        with pytest.raises(
            TypeCoercionError, match="reject_blank applies only to str, SecretStr"
        ) as exc_info:
            namespace["Config"].load_from_dict({"VALUE": "top-secret-input"})

        assert_secret_absent_from_chain(exc_info.value, "hunter2-secret", "top-secret-input")
        assert "<sensitive>" in str(exc_info.value)

    def test_field_info_repr_shows_reject_blank_only_when_enabled(self) -> None:
        assert "reject_blank=True" in repr(FieldInfo(reject_blank=True))
        assert "reject_blank" not in repr(FieldInfo())

    def test_field_info_equality_distinguishes_reject_blank(self) -> None:
        assert FieldInfo(reject_blank=True) == FieldInfo(reject_blank=True)
        assert FieldInfo(reject_blank=True) != FieldInfo()


class TestRejectBlankEnforcement:
    """The blank check runs on the resolved value before other string constraints."""

    def test_whitespace_only_session_secret_is_rejected(self) -> None:
        class AppConfig(DotEnvConfig):
            session_secret: SecretStr = Field(min_length=16, strip=False, reject_blank=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            AppConfig.load_from_dict({"SESSION_SECRET": " " * 16})

        error = exc_info.value
        assert error.constraint == "reject_blank=True"
        assert error.error_msg == "String must not be empty or whitespace-only"
        assert repr(error.value) == "SecretStr('**********')"

    def test_valid_surrounding_whitespace_is_preserved_when_strip_is_disabled(self) -> None:
        class AppConfig(DotEnvConfig):
            strip_strings = True

            session_secret: SecretStr = Field(strip=False, reject_blank=True)

        config = AppConfig.load_from_dict({"SESSION_SECRET": "  valid-secret-value  "})

        assert config.session_secret.get_secret_value() == "  valid-secret-value  "

    @pytest.mark.parametrize(
        ("field_type", "raw", "expected_constraint"),
        [
            pytest.param(str, "", "reject_blank=True", id="str-empty"),
            pytest.param(str, "   ", "reject_blank=True", id="str-spaces"),
            pytest.param(str, " " * 16, "reject_blank=True", id="str-min-length-sized-blank"),
            pytest.param(str, "abc", "min_length=16", id="str-too-short"),
            pytest.param(SecretStr, " " * 16, "reject_blank=True", id="secretstr-blank"),
            pytest.param(SecretStr, "abc", "min_length=16", id="secretstr-too-short"),
        ],
    )
    def test_blank_is_reported_before_min_length(
        self, field_type: Any, raw: str, expected_constraint: str
    ) -> None:
        config_cls = _config_class(field_type, Field(min_length=16, strip=False, reject_blank=True))

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"VALUE": raw})

        assert exc_info.value.constraint == expected_constraint

    @pytest.mark.parametrize(
        "raw",
        ["\u00a0", "\u3000", "\u2028", "\t\n\r"],
        ids=["no-break-space", "ideographic-space", "line-separator", "tabs-newlines"],
    )
    def test_unicode_whitespace_is_blank(self, raw: str) -> None:
        config_cls = _config_class(str, Field(reject_blank=True))

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"VALUE": raw})

        assert exc_info.value.constraint == "reject_blank=True"

    @pytest.mark.parametrize(
        "raw",
        ["\u200b", "  token  "],
        ids=["zero-width-space", "surrounded-token"],
    )
    def test_non_whitespace_characters_are_not_blank(self, raw: str) -> None:
        config_cls = _config_class(str, Field(reject_blank=True))

        assert config_cls.load_from_dict({"VALUE": raw}).dict()["value"] == raw


class TestChoicesDeclaration:
    """`Field(choices=...)` accepts any sequence and snapshots it into a list."""

    @pytest.mark.parametrize(
        "choices",
        [
            pytest.param(None, id="none"),
            pytest.param(["dev", "prod"], id="list"),
            pytest.param(("dev", "prod"), id="tuple"),
            pytest.param(range(2), id="range"),
            pytest.param(UserList(["dev", "prod"]), id="custom-sequence"),
        ],
    )
    def test_accepted_sequences_are_snapshotted_into_a_list(
        self, choices: Sequence[Any] | None
    ) -> None:
        field_info = Field(choices=choices)

        if choices is None:
            assert field_info.choices is None
        else:
            assert field_info.choices == list(choices)
            assert isinstance(field_info.choices, list)

    def test_snapshot_is_isolated_from_later_mutation_of_the_declared_sequence(self) -> None:
        choices = ["dev", "prod"]

        class Config(DotEnvConfig):
            environment: str = Field(choices=choices, case_sensitive=False)

        choices.extend(["DEV", "staging"])
        field_info = Config.get_fields()["environment"][1]

        assert field_info.choices == ["dev", "prod"]
        assert Config.load_from_dict({"ENVIRONMENT": "DEV"}).environment == "dev"
        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"ENVIRONMENT": "staging"})

    def test_casefold_collision_is_detected_in_a_tuple(self) -> None:
        with pytest.raises(ValueError, match="same casefolded spelling"):
            Field(choices=("Dev", "dev"), case_sensitive=False)

    @pytest.mark.parametrize(
        ("choices", "type_name"),
        [
            pytest.param("s3cr3t-token", "str", id="str"),
            pytest.param(b"s3cr3t-token", "bytes", id="bytes"),
            pytest.param(bytearray(b"s3cr3t-token"), "bytearray", id="bytearray"),
            pytest.param(memoryview(b"s3cr3t-token"), "memoryview", id="memoryview"),
            pytest.param({"s3cr3t-token"}, "set", id="set"),
            pytest.param({"s3cr3t-token": 1}, "dict", id="dict"),
            pytest.param((entry for entry in ("s3cr3t-token",)), "generator", id="generator"),
            pytest.param(42, "int", id="int"),
            pytest.param(3.5, "float", id="float"),
        ],
    )
    @pytest.mark.parametrize(
        "case_sensitive", [True, False], ids=["case-sensitive", "case-insensitive"]
    )
    def test_non_sequence_choices_are_rejected_without_leaking_values(
        self, choices: Any, type_name: str, case_sensitive: bool
    ) -> None:
        with pytest.raises(TypeError) as exc_info:
            # Deliberately invalid declaration.
            Field(choices=choices, case_sensitive=case_sensitive)

        message = str(exc_info.value)
        assert message == (
            "choices must be a Sequence of allowed values (such as a list or tuple), "
            f"got {type_name}"
        )
        assert_secret_absent_from_chain(exc_info.value, "s3cr3t")


class TestCaseSensitiveDeclaration:
    """`Field(case_sensitive=...)` is validated at declaration time."""

    @pytest.mark.parametrize("case_sensitive", [1, 0, "false", None], ids=repr)
    def test_non_bool_case_sensitive_is_rejected(self, case_sensitive: Any) -> None:
        with pytest.raises(TypeError, match="case_sensitive must be bool"):
            Field(case_sensitive=case_sensitive)  # Deliberately invalid declaration.

    def test_choices_that_collide_under_casefold_are_rejected(self) -> None:
        """Two choices casefolding to one spelling report their positions without echoing values."""
        with pytest.raises(ValueError, match="same casefolded spelling") as exc_info:
            Field(choices=["Dev", "dev"], case_sensitive=False)

        message = str(exc_info.value)
        assert "indices 0 and 1" in message
        assert "Dev" not in message
        assert "dev" not in message

    def test_choices_collision_reports_original_sequence_indices_past_non_strings(self) -> None:
        """Reported positions match the caller's choices list even with non-str entries before them."""
        with pytest.raises(ValueError, match="indices 1 and 3"):
            Field(choices=[1, "Dev", 2, "dev"], case_sensitive=False)

    def test_unicode_casefold_collision_is_rejected(self) -> None:
        """Collision detection uses ``str.casefold()``, not a simple lowercase."""
        with pytest.raises(ValueError, match="same casefolded spelling"):
            Field(choices=["Straße", "STRASSE"], case_sensitive=False)

    def test_colliding_sensitive_choices_are_redacted(self) -> None:
        """A declaration-time collision error never leaks sensitive choices."""
        with pytest.raises(ValueError, match="indices 0 and 1") as exc_info:
            Field(
                choices=["Alpha-token", "alpha-token"],
                case_sensitive=False,
                sensitive=True,
            )

        assert "Alpha-token" not in str(exc_info.value)
        assert "alpha-token" not in str(exc_info.value)

    def test_colliding_plain_choices_on_secretstr_never_leak_plaintext(self) -> None:
        """Field() runs before the metaclass sees SecretStr, so choices must never be echoed."""
        with pytest.raises(ValueError, match="indices 0 and 1") as exc_info:

            class Config(DotEnvConfig):
                api_key: SecretStr = Field(
                    choices=["SecretToken-42", "secrettoken-42"],
                    case_sensitive=False,
                )

        message = str(exc_info.value)
        assert "secrettoken" not in message.lower()
        assert "42" not in message

    def test_colliding_choices_redact_url_credentials(self) -> None:
        """Value-free position reporting never leaks URL credentials or hosts."""
        with pytest.raises(ValueError, match="indices 0 and 1") as exc_info:
            Field(
                choices=[
                    "https://user:pw-secret@api.example.com",
                    "HTTPS://USER:PW-SECRET@API.EXAMPLE.COM",
                ],
                case_sensitive=False,
            )

        message = str(exc_info.value)
        assert "pw-secret" not in message.lower()
        assert "api.example.com" not in message.lower()

    def test_distinct_casefolded_choices_are_accepted(self) -> None:
        field_info = Field(choices=["dev", "test"], case_sensitive=False)

        assert field_info.case_sensitive is False
        assert field_info.choices == ["dev", "test"]

    @pytest.mark.parametrize(
        ("field_type", "build_field"),
        [
            pytest.param(SecretStr, lambda: Field(case_sensitive=False), id="secretstr"),
            pytest.param(
                SecretStr | None, lambda: Field(case_sensitive=False), id="optional-secretstr"
            ),
            pytest.param(HttpUrl, lambda: Field(case_sensitive=False), id="dsn"),
            pytest.param(HttpUrl | None, lambda: Field(case_sensitive=False), id="optional-dsn"),
            pytest.param(
                Literal[1, 2], lambda: Field(case_sensitive=False), id="non-string-literal"
            ),
            pytest.param(
                str,
                lambda: Field(case_sensitive=False),
                id="str-without-choices",
            ),
            pytest.param(
                int,
                lambda: Field(choices=["1", "2"], case_sensitive=False),
                id="non-string-field-with-string-choices",
            ),
        ],
    )
    def test_annotations_with_nothing_to_match_are_rejected(
        self, field_type: Any, build_field: Callable[[], FieldInfo]
    ) -> None:
        with pytest.raises(TypeError, match="case_sensitive=False"):
            _config_class(field_type, build_field())

    @pytest.mark.parametrize("optional", [False, True], ids=["enum", "optional-enum"])
    def test_enum_field_is_rejected(self, optional: bool) -> None:
        class Mode(Enum):
            DEV = "dev"

        field_type = Mode | None if optional else Mode
        with pytest.raises(TypeError, match="is an Enum"):
            _config_class(field_type, Field(case_sensitive=False))

    def test_literal_members_that_collide_under_casefold_are_rejected(self) -> None:
        with pytest.raises(ValueError, match="same casefolded spelling") as exc_info:
            _config_class(Literal["Dev", "dev"], Field(case_sensitive=False))

        assert "Config.value" in str(exc_info.value)

    def test_colliding_sensitive_literal_members_are_redacted(self) -> None:
        with pytest.raises(ValueError) as exc_info:
            _config_class(
                Literal["Alpha-token", "alpha-token"],
                Field(case_sensitive=False, sensitive=True),
            )

        message = str(exc_info.value)
        assert "Alpha-token" not in message
        assert "alpha-token" not in message
        assert "<secret>" in message

    def test_colliding_literal_members_redact_url_credentials(self) -> None:
        with pytest.raises(ValueError) as exc_info:
            _config_class(
                Literal[
                    "https://user:pw-secret@api.example.com",
                    "HTTPS://USER:PW-SECRET@API.EXAMPLE.COM",
                ],
                Field(case_sensitive=False),
            )

        message = str(exc_info.value)
        assert "pw-secret" not in message.lower()
        assert "https://user:***@api.example.com" in message

    def test_pep695_alias_literal_collision_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="same casefolded spelling"):
            _config_class(LevelSetting, Field(case_sensitive=False))

    @pytest.mark.parametrize(
        ("field_type", "build_field"),
        [
            pytest.param(
                str,
                lambda: Field(choices=["a", "b"], case_sensitive=False),
                id="str-with-choices",
            ),
            pytest.param(
                str | None,
                lambda: Field(choices=["A", "B"], case_sensitive=False),
                id="optional-str-with-choices",
            ),
            pytest.param(
                EnvNameSetting,
                lambda: Field(choices=["A", "B"], case_sensitive=False),
                id="pep695-alias-of-str-with-choices",
            ),
            pytest.param(
                Literal["DEBUG", "INFO"],
                lambda: Field(case_sensitive=False),
                id="string-literal",
            ),
            pytest.param(
                Literal[1, "auto"],
                lambda: Field(case_sensitive=False),
                id="mixed-literal",
            ),
            pytest.param(
                Literal["DEBUG"] | None,
                lambda: Field(case_sensitive=False),
                id="optional-literal",
            ),
        ],
    )
    def test_annotations_with_casefoldable_members_are_accepted(
        self, field_type: Any, build_field: Callable[[], FieldInfo]
    ) -> None:
        config_cls = _config_class(field_type, build_field())

        assert config_cls.get_fields()["value"][1].case_sensitive is False

    @pytest.mark.parametrize(
        "field_type",
        [
            pytest.param(int | Literal["auto"], id="disjoint-int"),
            pytest.param(timedelta | Literal["never"], id="disjoint-timedelta"),
            pytest.param(int | Literal["auto"] | None, id="optional-disjoint"),
            pytest.param(Literal["dev"] | Literal["prod"], id="flattened-literal-union"),
            pytest.param(Literal["dev"] | Literal["prod"] | None, id="optional-flattened"),
        ],
    )
    def test_union_plain_string_members_are_casefoldable(self, field_type: Any) -> None:
        config_cls = _config_class(field_type, Field(case_sensitive=False))

        assert config_cls.get_fields()["value"][1].case_sensitive is False

    def test_a_union_without_a_plain_string_member_is_rejected(self) -> None:
        with pytest.raises(TypeError, match="nothing to match case-insensitively"):
            _config_class(int | Literal[_Color.RED], Field(case_sensitive=False))

    def test_a_casefold_induced_enum_overlap_is_rejected(self) -> None:
        """Casefolding widens the arm's spellings until both arms accept one text."""

        class Shade(Enum):
            SCARLET = "red"

        with pytest.raises(TypeError, match="cannot be loaded unambiguously"):
            _config_class(Shade | Literal["RED"], Field(case_sensitive=False))

    def test_the_same_union_loads_when_matching_stays_case_sensitive(self) -> None:
        class Shade(Enum):
            SCARLET = "red"

        class Config(DotEnvConfig):
            value: Shade | Literal["RED"] = Field(default="RED")

        assert Config.load_from_dict({"VALUE": "RED"}).value == "RED"
        assert Config.load_from_dict({"VALUE": "red"}).value is Shade.SCARLET

    def test_union_literal_members_that_collide_under_casefold_are_rejected(self) -> None:
        with pytest.raises(ValueError, match="same casefolded spelling"):
            _config_class(int | Literal["Dev", "dev"], Field(case_sensitive=False))

    def test_colliding_sensitive_union_members_are_redacted(self) -> None:
        with pytest.raises(ValueError) as exc_info:
            _config_class(
                int | Literal["Alpha-token", "alpha-token"],
                Field(case_sensitive=False, sensitive=True),
            )

        message = str(exc_info.value)
        assert "Alpha-token" not in message
        assert "alpha-token" not in message
        assert "<secret>" in message

    def test_a_casefold_induced_overlap_never_renders_a_sensitive_member(self) -> None:
        class Token(Enum):
            VALUE = "hunter2"

        with pytest.raises(TypeError) as exc_info:
            _config_class(
                Token | Literal["HUNTER2"],
                Field(case_sensitive=False, sensitive=True),
            )

        assert "hunter2" not in str(exc_info.value).lower()


class TestFinitenessPolicyEnforcement:
    """The class-level `allow_non_finite` policy and per-field `finite` override."""

    @pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "Infinity", "-Infinity"])
    def test_strict_class_policy_rejects_non_finite_float(self, raw: str) -> None:
        class Config(DotEnvConfig):
            allow_non_finite = False
            ratio: float = Field(default=1.0)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"RATIO": raw})

        error = exc_info.value
        assert error.constraint == "finite"
        assert error.env_var_name == "RATIO"
        assert error.error_msg == "Value must be finite"

    @pytest.mark.parametrize("raw", ["NaN", "Infinity", "-Infinity", "sNaN"])
    def test_strict_class_policy_rejects_non_finite_decimal(self, raw: str) -> None:
        class Config(DotEnvConfig):
            allow_non_finite = False
            amount: Decimal = Field(default=Decimal("1"))

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"AMOUNT": raw})

        assert exc_info.value.constraint == "finite"

    def test_strict_policy_still_allows_none_on_optional_numeric_fields(self) -> None:
        class Config(DotEnvConfig):
            allow_non_finite = False
            ratio: float | None = Field(default=None)
            amount: Decimal | None = Field(default=None)

        missing = Config.load_from_dict({})
        blank = Config.load_from_dict({"RATIO": "", "AMOUNT": ""})

        assert missing.ratio is None
        assert missing.amount is None
        assert blank.ratio is None
        assert blank.amount is None

    def test_strict_policy_rejects_non_finite_on_optional_numeric_fields(self) -> None:
        class Config(DotEnvConfig):
            allow_non_finite = False
            ratio: float | None = Field(default=None)
            amount: Decimal | None = Field(default=None)

        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"RATIO": "nan"})
        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"AMOUNT": "Infinity"})

    @pytest.mark.parametrize("raw", ["nan", "inf", "-inf"])
    def test_strict_class_policy_rejects_non_finite_on_a_literal_union_arm(self, raw: str) -> None:
        """The union's Literal sentinels are not numeric, so the policy covers only its scalar arm."""

        class Config(DotEnvConfig):
            allow_non_finite = False
            ratio: float | Literal["off"] = Field(default="off")

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"RATIO": raw})

        assert exc_info.value.constraint == "finite"
        assert Config.load_from_dict({"RATIO": "off"}).ratio == "off"

    @pytest.mark.parametrize("raw", ["nan", "inf", "-inf"])
    def test_field_finite_true_opts_in_under_the_default_policy(self, raw: str) -> None:
        class Config(DotEnvConfig):
            ratio: float = Field(default=1.0, finite=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"RATIO": raw})

        assert exc_info.value.constraint == "finite"

    @pytest.mark.parametrize("raw", ["nan", "inf", "-inf"])
    def test_field_finite_false_opts_out_of_a_strict_class_policy(self, raw: str) -> None:
        class Config(DotEnvConfig):
            allow_non_finite = False
            ratio: float = Field(default=1.0, finite=False)

        config = Config.load_from_dict({"RATIO": raw})

        assert not math.isfinite(config.ratio)

    @pytest.mark.parametrize("raw", ["nan", "inf", "-inf"])
    def test_field_finite_false_opts_a_literal_union_arm_out_of_a_class_policy(
        self, raw: str
    ) -> None:
        class Config(DotEnvConfig):
            allow_non_finite = False
            ratio: float | Literal["off"] = Field(default="off", finite=False)

        config = Config.load_from_dict({"RATIO": raw})

        assert isinstance(config.ratio, float)
        assert not math.isfinite(config.ratio)

    def test_field_finite_false_opts_a_decimal_out_of_a_strict_class_policy(self) -> None:
        class Config(DotEnvConfig):
            allow_non_finite = False
            amount: Decimal = Field(default=Decimal("1"), finite=False)

        config = Config.load_from_dict({"AMOUNT": "sNaN"})

        assert config.amount.is_snan()

    def test_strict_policy_leaves_non_numeric_fields_unaffected(self) -> None:
        class Config(DotEnvConfig):
            allow_non_finite = False
            count: int = Field(default=0)
            label: str = Field(default="x")
            enabled: bool = Field(default=False)

        config = Config.load_from_dict({"COUNT": "3", "LABEL": "y", "ENABLED": "true"})

        assert (config.count, config.label, config.enabled) == (3, "y", True)

    def test_strict_policy_validates_a_resolved_non_finite_default(self) -> None:
        class Config(DotEnvConfig):
            allow_non_finite = False
            ratio: float = Field(default=float("inf"))

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({})

        assert exc_info.value.constraint == "finite"

    def test_environment_load_enforces_the_strict_policy(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The real environment path applies the policy exactly like a dict load."""

        class Config(DotEnvConfig):
            allow_non_finite = False
            ratio: float = Field(default=1.0)

        monkeypatch.setenv("RATIO", "inf")

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load(env_dir=tmp_path)

        assert exc_info.value.env_var_name == "RATIO"
        assert exc_info.value.constraint == "finite"

    @pytest.mark.parametrize(
        "field_type",
        [Json[float], Json, Json[Any], Json[int]],
        ids=["float", "untyped", "any", "int"],
    )
    def test_strict_policy_rejects_a_non_finite_json_number(self, field_type: Any) -> None:
        """The policy applies to a numeric value produced by scalar JSON coercion."""
        config_cls = type(
            "Config",
            (DotEnvConfig,),
            {
                "__annotations__": {"value": field_type},
                "value": Field(default=1.0),
                "allow_non_finite": False,
            },
        )

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"VALUE": "NaN"})

        assert exc_info.value.constraint == "finite"


class TestPathOptionDeclaration:
    """Path options are validated where the class is defined."""

    @pytest.mark.parametrize(
        "option",
        ["resolve_path", "require_exists", "require_file", "require_dir"],
    )
    @pytest.mark.parametrize("value", [1, 0, "false", None], ids=repr)
    def test_non_bool_path_option_is_rejected(self, option: str, value: Any) -> None:
        with pytest.raises(TypeError, match=f"{option} must be bool"):
            _field_declaring(option, value)

    def test_file_and_directory_requirements_are_mutually_exclusive(self) -> None:
        with pytest.raises(ValueError, match="require_file and require_dir cannot both be True"):
            Field(require_file=True, require_dir=True)

    @pytest.mark.parametrize("value", [1, 0, None, ["env_dir"]], ids=repr)
    def test_non_string_relative_anchor_is_rejected(self, value: Any) -> None:
        with pytest.raises(TypeError, match="resolve_relative_to must be str"):
            Field(resolve_relative_to=value)

    @pytest.mark.parametrize("value", ["envdir", "ENV_DIR", "", "cwd "])
    def test_unknown_relative_anchor_is_rejected(self, value: Any) -> None:
        with pytest.raises(ValueError, match="resolve_relative_to must be 'cwd' or 'env_dir'"):
            Field(resolve_relative_to=value)

    def test_env_dir_anchor_requires_resolution(self) -> None:
        with pytest.raises(ValueError, match="resolve_relative_to='env_dir' requires"):
            Field(resolve_path=False, resolve_relative_to="env_dir")

    def test_working_directory_anchor_may_skip_resolution(self) -> None:
        assert Field(resolve_path=False, resolve_relative_to="cwd").resolve_relative_to == "cwd"

    @pytest.mark.parametrize("option", ["require_file", "require_dir"])
    @pytest.mark.parametrize(
        "field_type",
        [
            Path,
            Path | None,
            RequiredFilePath,
            MaybeRequiredFilePath,
            list[Path],
            set[Path],
            frozenset[Path],
            tuple[Path, ...],
            tuple[Path, str],
            dict[str, Path],
            dict[Path, str],
            list[list[Path]],
            dict[str, list[Path]],
            list[Path] | None,
        ],
        ids=[
            "path",
            "optional-path",
            "alias",
            "optional-alias",
            "list",
            "set",
            "frozenset",
            "variadic-tuple",
            "fixed-tuple",
            "dict-value",
            "dict-key",
            "nested-list",
            "nested-dict",
            "optional-list",
        ],
    )
    def test_path_holding_annotations_accept_the_kind_flags(
        self, field_type: Any, option: str
    ) -> None:
        config_cls = _config_class(field_type, _field_declaring(option, True))

        _, stored = config_cls.get_fields()["value"]
        assert getattr(stored, option) is True
        other_option = "require_dir" if option == "require_file" else "require_file"
        assert getattr(stored, other_option) is False

    @pytest.mark.parametrize("option", ["require_file", "require_dir"])
    @pytest.mark.parametrize(
        "field_type",
        [
            str,
            int,
            Any,
            list,
            list[str],
            tuple[()],
            Path | str,
            Json[Path],
            Literal["a"],
            _Color,
            _StampPath,
            Sequence[Path],
            _PathlessSection,
        ],
        ids=[
            "str",
            "int",
            "any",
            "bare-list",
            "list-str",
            "empty-tuple",
            "union",
            "json",
            "literal",
            "enum",
            "path-subclass",
            "abstract-sequence",
            "nested-section",
        ],
    )
    def test_annotations_without_a_path_reject_the_kind_flags(
        self, field_type: Any, option: str
    ) -> None:
        with pytest.raises(TypeError, match="supported Path-containing annotation"):
            _config_class(field_type, _field_declaring(option, True))

    @pytest.mark.parametrize(
        ("field_type", "field_info", "option", "expected"),
        [
            pytest.param(
                list[Path], Field(resolve_path=False), "resolve_path", False, id="list-resolve-path"
            ),
            pytest.param(
                str, Field(resolve_path=False), "resolve_path", False, id="str-resolve-path"
            ),
            pytest.param(
                str, Field(require_exists=True), "require_exists", True, id="str-require-exists"
            ),
            pytest.param(
                list[Path],
                Field(require_exists=True),
                "require_exists",
                True,
                id="list-require-exists",
            ),
        ],
    )
    def test_legacy_path_options_stay_declaration_compatible(
        self, field_type: Any, field_info: FieldInfo, option: str, expected: bool
    ) -> None:
        config_cls = _config_class(field_type, field_info)

        _, stored = config_cls.get_fields()["value"]
        assert getattr(stored, option) is expected

    def test_forward_reference_is_checked_after_resolution(self) -> None:
        with pytest.raises(TypeError, match="supported Path-containing annotation"):

            class Config(DotEnvConfig):
                value: "list[str]" = Field(require_file=True)

    @pytest.mark.parametrize(
        "field_type",
        [
            Path,
            Path | None,
            list[Path],
            tuple[Path, Path],
            dict[Path, str],
            RequiredFilePath,
        ],
        ids=[
            "path",
            "optional-path",
            "list",
            "fixed-tuple",
            "dict-key",
            "alias",
        ],
    )
    def test_path_holding_annotations_accept_the_env_dir_anchor(self, field_type: Any) -> None:
        config_cls = _config_class(field_type, Field(resolve_relative_to="env_dir"))

        _, stored = config_cls.get_fields()["value"]
        assert stored.resolve_relative_to == "env_dir"
        assert stored.resolve_path is True

    @pytest.mark.parametrize(
        "field_type",
        [str, int, Any, list[str], tuple[()], Path | str, Literal["a"], _StampPath],
        ids=["str", "int", "any", "list-str", "empty-tuple", "union", "literal", "subclass"],
    )
    def test_annotations_without_a_path_reject_the_env_dir_anchor(self, field_type: Any) -> None:
        with pytest.raises(TypeError, match="supported Path-containing annotation"):
            _config_class(field_type, Field(resolve_relative_to="env_dir"))

    @pytest.mark.parametrize(
        "field_type",
        [
            pytest.param(Literal["declaration-secret"], id="literal"),
            pytest.param(Json[Literal["declaration-secret"]], id="json-literal"),
        ],
    )
    def test_sensitive_unsupported_annotation_does_not_leak_values(self, field_type: Any) -> None:
        with pytest.raises(TypeError, match="supported Path-containing annotation") as exc_info:
            _config_class(field_type, Field(require_file=True, sensitive=True))

        assert "declaration-secret" not in str(exc_info.value)

    def test_type_derived_sensitive_annotation_does_not_leak_literal_values(self) -> None:
        field_type = tuple[Literal["declaration-secret"], SecretStr]

        with pytest.raises(TypeError, match="supported Path-containing annotation") as exc_info:
            _config_class(field_type, Field(require_file=True))

        assert "declaration-secret" not in str(exc_info.value)

    def test_declaration_tolerates_an_alias_it_cannot_expand(self) -> None:
        """A cyclic alias is a load-time error, not a class-definition one."""
        namespace: dict[str, Any] = {}
        exec("type Loop = Loop\n", namespace)  # the cycle needs lazy alias source

        config_cls = _config_class(namespace["Loop"], Field(require_file=True))

        with pytest.raises(TypeCoercionError, match="cyclic type alias"):
            config_cls.load_from_dict({})


class TestLiteralUnionConstraintDeclaration:
    """A value-shape constraint is rejected when neither union arm carries it."""

    @pytest.mark.parametrize(
        "field_info",
        [
            pytest.param(Field(min_length=2), id="min-length"),
            pytest.param(Field(max_length=8), id="max-length"),
            pytest.param(Field(regex="^a"), id="regex"),
            pytest.param(Field(starts_with="a"), id="starts-with"),
            pytest.param(Field(ends_with="z"), id="ends-with"),
        ],
    )
    def test_string_constraints_are_rejected_on_a_non_string_arm(
        self, field_info: FieldInfo
    ) -> None:
        with pytest.raises(
            TypeError, match="string constraints apply only to a str-like scalar arm"
        ):
            _config_class(int | Literal["auto"], field_info)

    def test_string_constraints_are_accepted_on_a_str_mixing_enum_arm(self) -> None:
        class Mode(StrEnum):
            RED = "red"

        class Config(DotEnvConfig):
            value: Mode | Literal["auto"] = Field(min_length=2)

        assert Config.load_from_dict({"VALUE": "auto"}).value == "auto"
        assert Config.load_from_dict({"VALUE": "red"}).value is Mode.RED

    @pytest.mark.parametrize(
        "field_info",
        [
            pytest.param(Field(min_items=1), id="min-items"),
            pytest.param(Field(max_items=2), id="max-items"),
        ],
    )
    def test_collection_size_constraints_are_rejected(self, field_info: FieldInfo) -> None:
        with pytest.raises(
            TypeError, match="collection constraints apply only to collection fields"
        ):
            _config_class(int | Literal["auto"], field_info)

    def test_uuid_version_is_rejected_on_a_non_uuid_arm(self) -> None:
        with pytest.raises(TypeError, match="uuid_version applies only to a UUID scalar arm"):
            _config_class(int | Literal["auto"], Field(uuid_version=4))

    def test_uuid_version_is_accepted_on_a_uuid_arm(self) -> None:
        class Config(DotEnvConfig):
            value: UUID | Literal["auto"] = Field(uuid_version=4)

        assert Config.load_from_dict({"VALUE": "auto"}).value == "auto"

    def test_require_exists_is_rejected_on_a_union(self) -> None:
        with pytest.raises(TypeError, match="require_exists applies only to Path fields"):
            _config_class(int | Literal["auto"], Field(require_exists=True))

    @pytest.mark.parametrize("option", ["require_file", "require_dir"])
    def test_path_kind_options_are_rejected_on_a_union(self, option: str) -> None:
        with pytest.raises(TypeError, match="supported Path-containing annotation"):
            _config_class(int | Literal["auto"], _field_declaring(option, True))

    def test_the_env_dir_anchor_is_rejected_on_a_union(self) -> None:
        with pytest.raises(TypeError, match="supported Path-containing annotation"):
            _config_class(int | Literal["auto"], Field(resolve_relative_to="env_dir"))

    def test_a_sensitive_union_error_never_renders_its_members(self) -> None:
        with pytest.raises(TypeError) as exc_info:
            _config_class(int | Literal["hunter2-secret"], Field(min_length=4, sensitive=True))

        assert "hunter2-secret" not in str(exc_info.value)

    def test_a_declaration_tolerates_an_alias_it_cannot_expand(self) -> None:
        """There is no live type to judge, so load owns the alias failure."""
        namespace: dict[str, Any] = {}
        exec("type Loop = Loop\n", namespace)  # the cycle needs lazy alias source

        config_cls = _config_class(namespace["Loop"], Field(min_length=2))

        with pytest.raises(TypeCoercionError, match="cyclic type alias"):
            config_cls.load_from_dict({})


class TestDisjointLiteralUnionConstraintEnforcement:
    """Runtime constraints follow the arm the loaded value came from."""

    def test_a_declared_sentinel_skips_the_scalar_arms_bounds(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(default="auto", ge=1)

        assert Config.load_from_dict({}).worker == "auto"
        assert Config.load_from_dict({"WORKER": "4"}).worker == 4

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"WORKER": "0"})

        assert exc_info.value.constraint == "ge=1"

    def test_a_temporal_sentinel_skips_the_temporal_bounds(self) -> None:
        class Config(DotEnvConfig):
            released: date | Literal["never"] = Field(default="never", ge=date(2025, 1, 1))

        assert Config.load_from_dict({}).released == "never"

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"RELEASED": "2024-06-01"})

        assert exc_info.value.constraint == "ge=2025-01-01"

    def test_a_wrong_type_default_still_fails_closed(self) -> None:
        """A typed default that is not a declared sentinel runs the scalar path."""

        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(default=timedelta(0), ge=1)

        with pytest.raises(ConstraintViolationError, match="cannot be compared"):
            Config.load_from_dict({})

    def test_the_finiteness_policy_still_applies_to_the_scalar_arm(self) -> None:
        class Config(DotEnvConfig):
            ratio: float | Literal["off"] = Field(default="off", finite=True)

        assert Config.load_from_dict({}).ratio == "off"

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"RATIO": "nan"})

        assert exc_info.value.constraint == "finite"

    def test_string_constraints_apply_to_the_str_mixing_arm_only(self) -> None:
        class Mode(StrEnum):
            RED = "red"
            GREEN = "green"

        class Config(DotEnvConfig):
            mode: Mode | Literal["auto"] = Field(default="auto", min_length=5)

        assert Config.load_from_dict({}).mode == "auto"
        assert Config.load_from_dict({"MODE": "green"}).mode is Mode.GREEN

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"MODE": "red"})

        assert exc_info.value.constraint == "min_length=5"

    def test_uuid_version_applies_to_the_uuid_arm_only(self) -> None:
        class Config(DotEnvConfig):
            token: UUID | Literal["auto"] = Field(default="auto", uuid_version=4)

        assert Config.load_from_dict({}).token == "auto"

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"TOKEN": "12345678-1234-5678-1234-567812345678"})

        assert exc_info.value.constraint == "uuid_version=4"

    def test_choices_are_enforced_on_both_arms(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(choices=["auto", 1])

        assert Config.load_from_dict({"WORKER": "auto"}).worker == "auto"
        assert Config.load_from_dict({"WORKER": "1"}).worker == 1

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"WORKER": "2"})

        assert exc_info.value.constraint == "choices=['auto', 1]"

    def test_choices_reject_a_sentinel_outside_the_allowed_set(self) -> None:
        """Skipping scalar-shaped checks must not skip choices on the literal arm."""

        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(default="auto", ge=1, choices=[1])

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({})

        assert exc_info.value.constraint == "choices=[1]"
