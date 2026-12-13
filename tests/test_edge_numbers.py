"""Edge case tests for number formats."""

import decimal
import math
import tracemalloc
from collections.abc import Callable
from decimal import Decimal

import pytest

from dotenvmodel import ConstraintViolationError, DotEnvConfig, Field
from dotenvmodel.exceptions import TypeCoercionError


class TestFloatEdgeCases:
    """Test float coercion edge cases."""

    def test_scientific_notation_positive(self) -> None:
        class Config(DotEnvConfig):
            f: float = Field()

        config = Config.load_from_dict({"F": "1e5"})
        assert config.f == 100000.0

    def test_scientific_notation_negative_exponent(self) -> None:
        class Config(DotEnvConfig):
            f: float = Field()

        config = Config.load_from_dict({"F": "1.5e-3"})
        assert config.f == 0.0015

    def test_scientific_notation_uppercase(self) -> None:
        class Config(DotEnvConfig):
            f: float = Field()

        config = Config.load_from_dict({"F": "1E10"})
        assert config.f == 10000000000.0

    def test_negative_float(self) -> None:
        class Config(DotEnvConfig):
            f: float = Field()

        config = Config.load_from_dict({"F": "-3.14"})
        assert config.f == -3.14

    def test_leading_dot(self) -> None:
        class Config(DotEnvConfig):
            f: float = Field()

        config = Config.load_from_dict({"F": ".5"})
        assert config.f == 0.5

    def test_trailing_dot(self) -> None:
        class Config(DotEnvConfig):
            f: float = Field()

        config = Config.load_from_dict({"F": "5."})
        assert config.f == 5.0

    def test_zero_float(self) -> None:
        class Config(DotEnvConfig):
            f: float = Field()

        config = Config.load_from_dict({"F": "0.0"})
        assert config.f == 0.0

    def test_very_small_float(self) -> None:
        class Config(DotEnvConfig):
            f: float = Field()

        config = Config.load_from_dict({"F": "1e-300"})
        assert config.f == 1e-300

    def test_positive_sign(self) -> None:
        class Config(DotEnvConfig):
            f: float = Field()

        config = Config.load_from_dict({"F": "+3.14"})
        assert config.f == 3.14

    def test_whitespace_trimmed(self) -> None:
        class Config(DotEnvConfig):
            f: float = Field()

        config = Config.load_from_dict({"F": " 3.14 "})
        assert config.f == 3.14


class TestIntEdgeCases:
    """Test int coercion edge cases."""

    def test_negative_int(self) -> None:
        class Config(DotEnvConfig):
            i: int = Field()

        config = Config.load_from_dict({"I": "-42"})
        assert config.i == -42

    def test_leading_zeros(self) -> None:
        class Config(DotEnvConfig):
            i: int = Field()

        config = Config.load_from_dict({"I": "007"})
        assert config.i == 7

    def test_all_zeros(self) -> None:
        class Config(DotEnvConfig):
            i: int = Field()

        config = Config.load_from_dict({"I": "000"})
        assert config.i == 0

    def test_underscore_separators(self) -> None:
        class Config(DotEnvConfig):
            i: int = Field()

        config = Config.load_from_dict({"I": "1_000_000"})
        assert config.i == 1000000

    def test_positive_sign(self) -> None:
        class Config(DotEnvConfig):
            i: int = Field()

        config = Config.load_from_dict({"I": "+42"})
        assert config.i == 42

    def test_whitespace_trimmed(self) -> None:
        class Config(DotEnvConfig):
            i: int = Field()

        config = Config.load_from_dict({"I": " 42 "})
        assert config.i == 42

    def test_very_large_int(self) -> None:
        class Config(DotEnvConfig):
            i: int = Field()

        config = Config.load_from_dict({"I": "999999999999999999999"})
        assert config.i == 999999999999999999999

    def test_hex_fails(self) -> None:
        class Config(DotEnvConfig):
            i: int = Field()

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({"I": "0x1F"})

    def test_binary_fails(self) -> None:
        class Config(DotEnvConfig):
            i: int = Field()

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({"I": "0b101"})


class TestDecimalEdgeCases:
    """Test Decimal coercion edge cases."""

    def test_high_precision(self) -> None:
        class Config(DotEnvConfig):
            d: Decimal = Field()

        config = Config.load_from_dict({"D": "0.123456789012345678901234567890"})
        assert config.d == Decimal("0.123456789012345678901234567890")

    def test_scientific_notation(self) -> None:
        class Config(DotEnvConfig):
            d: Decimal = Field()

        config = Config.load_from_dict({"D": "1.5e10"})
        assert config.d == Decimal("1.5E+10")

    def test_very_large_decimal(self) -> None:
        class Config(DotEnvConfig):
            d: Decimal = Field()

        config = Config.load_from_dict({"D": "999999999999999999999"})
        assert config.d == Decimal("999999999999999999999")

    def test_negative_decimal(self) -> None:
        class Config(DotEnvConfig):
            d: Decimal = Field()

        config = Config.load_from_dict({"D": "-0.001"})
        assert config.d == Decimal("-0.001")

    def test_positive_sign(self) -> None:
        class Config(DotEnvConfig):
            d: Decimal = Field()

        config = Config.load_from_dict({"D": "+3.14"})
        assert config.d == Decimal("3.14")


class TestMultipleOfEdgeNumbers:
    """Exact divisibility holds for the numeric spellings the loader produces."""

    def test_float_steps_compare_the_decimal_spelling_not_the_binary_value(self) -> None:
        class Config(DotEnvConfig):
            tenths: float = Field(multiple_of=0.1)

        assert Config.load_from_dict({"TENTHS": "0.3"}).tenths == 0.3

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"TENTHS": "0.30000000000000004"})

        assert exc_info.value.constraint == "multiple_of=0.1"

    def test_a_tenths_decimal_step_rejects_smaller_values(self) -> None:
        class Config(DotEnvConfig):
            amount: Decimal = Field(multiple_of=Decimal("0.1"))

        assert Config.load_from_dict({"AMOUNT": "0.3"}).amount == Decimal("0.3")
        assert Config.load_from_dict({"AMOUNT": "1e-1"}).amount == Decimal("0.1")

        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"AMOUNT": "0.05"})

    def test_an_extreme_exponent_is_decided_without_allocating_ten_to_power(self) -> None:
        """A 10-million-place value is judged by modular arithmetic, not expansion."""

        class Config(DotEnvConfig):
            huge: Decimal = Field(multiple_of=Decimal("3"))

        already_tracing = tracemalloc.is_tracing()
        if not already_tracing:
            tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            baseline, _ = tracemalloc.get_traced_memory()

            assert Config.load_from_dict({"HUGE": "3e10000000"}).huge == Decimal("3e10000000")

            with pytest.raises(ConstraintViolationError) as exc_info:
                Config.load_from_dict({"HUGE": "1e10000000"})

            _, peak = tracemalloc.get_traced_memory()
        finally:
            if not already_tracing:
                tracemalloc.stop()

        assert exc_info.value.constraint == "multiple_of=3"
        assert peak - baseline < 1_000_000

    def test_a_coefficient_longer_than_the_int_string_digit_limit_is_checked(self) -> None:
        """Digit folding never goes through int(str), which is length-limited."""

        class Config(DotEnvConfig):
            many_nines: Decimal = Field(multiple_of=Decimal("3"))

        # 5000 digits exceeds the default 4300-digit int<->str limit.
        assert Config.load_from_dict({"MANY_NINES": "9" * 5000}).many_nines == Decimal("9" * 5000)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"MANY_NINES": "1" * 5000})

        assert exc_info.value.constraint == "multiple_of=3"

    def test_a_long_step_is_accepted_as_the_modulus(self) -> None:
        """The declared step may itself exceed the int-string digit limit."""
        step = Decimal("9" * 5000)

        class Config(DotEnvConfig):
            amount: Decimal = Field(multiple_of=step)

        assert Config.load_from_dict({"AMOUNT": "9" * 5000}).amount == step

    def test_ambient_decimal_context_precision_and_traps_cannot_change_the_answer(self) -> None:
        """The check reads the exact representation, so no context rounding runs."""

        class Config(DotEnvConfig):
            amount: Decimal = Field(multiple_of=Decimal("0.01"))

        with decimal.localcontext() as context:
            context.prec = 1
            context.traps[decimal.Inexact] = True
            context.traps[decimal.Rounded] = True

            assert Config.load_from_dict({"AMOUNT": "0.35"}).amount == Decimal("0.35")
            with pytest.raises(ConstraintViolationError):
                Config.load_from_dict({"AMOUNT": "0.351"})

    def test_a_shifted_integer_step_is_exact(self) -> None:
        class Config(DotEnvConfig):
            thousands: Decimal = Field(multiple_of=Decimal("1000"))

        assert Config.load_from_dict({"THOUSANDS": "3000"}).thousands == Decimal("3000")
        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"THOUSANDS": "2500"})
        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"THOUSANDS": "2500.5"})

    @pytest.mark.parametrize(
        ("raw", "step", "is_multiple"),
        [
            pytest.param("0.30", Decimal("0.030"), True, id="trailing-zeros-on-both-sides"),
            pytest.param(
                "0.301", Decimal("0.030"), False, id="trailing-zeros-do-not-hide-remainder"
            ),
            pytest.param("0.3", Decimal("0.06"), True, id="positive-shift-with-even-modulus"),
            pytest.param("0.03", Decimal("0.06"), False, id="same-exponent-with-remainder"),
            pytest.param("0.03", Decimal("0.3"), False, id="negative-shift"),
            pytest.param("-0.30", Decimal("0.030"), True, id="negative-value"),
        ],
    )
    def test_equivalent_decimal_spellings_preserve_exact_divisibility(
        self, raw: str, step: Decimal, is_multiple: bool
    ) -> None:
        class Config(DotEnvConfig):
            amount: Decimal = Field(multiple_of=step)

        if is_multiple:
            assert Config.load_from_dict({"AMOUNT": raw}).amount == Decimal(raw)
        else:
            with pytest.raises(ConstraintViolationError) as exc_info:
                Config.load_from_dict({"AMOUNT": raw})
            assert exc_info.value.constraint == f"multiple_of={step}"

    def test_an_int_step_beyond_the_int_string_digit_limit_is_checked(self) -> None:
        """A valid integer step must not depend on CPython's decimal string limit."""
        step = 10**5000
        rendered_step = str(Decimal(step))

        class Config(DotEnvConfig):
            amount: int = Field(default=step * 2, multiple_of=step)

        assert f"multiple_of={rendered_step}" in repr(Field(multiple_of=step))

        config = Config.load_from_dict({})
        assert config.amount == step * 2

        with pytest.raises(ConstraintViolationError) as exc_info:
            config.with_overrides(amount=step + 1)

        assert exc_info.value.constraint == f"multiple_of={rendered_step}"
        assert exc_info.value.error_msg == f"Value must be a multiple of {rendered_step}"


class TestNonFiniteValues:
    """Unbounded numeric fields accept non-finite values under the default policy."""

    @pytest.mark.parametrize("raw", ["inf", "-inf", "Infinity", "-Infinity"])
    def test_unbounded_float_accepts_signed_infinity(self, raw: str) -> None:
        class Config(DotEnvConfig):
            ratio: float = Field()

        config = Config.load_from_dict({"RATIO": raw})

        assert math.isinf(config.ratio)

    @pytest.mark.parametrize(
        ("raw", "check"),
        [
            ("NaN", Decimal.is_nan),
            ("sNaN", Decimal.is_snan),
            ("Infinity", Decimal.is_infinite),
            ("-Infinity", Decimal.is_infinite),
        ],
        ids=["nan", "signaling-nan", "infinity", "negative-infinity"],
    )
    def test_unbounded_decimal_accepts_non_finite_by_default(
        self, raw: str, check: Callable[[Decimal], bool]
    ) -> None:
        class Config(DotEnvConfig):
            amount: Decimal = Field()

        config = Config.load_from_dict({"AMOUNT": raw})

        assert check(config.amount)
