"""Delimited collection parsing: empty items and JSON-array diagnostics.

A leading, trailing, or repeated separator leaves a blank token. By default
those blanks are preserved for string items and skipped for element types
that cannot coerce them; ``Field(drop_empty=True)`` drops every blank token
before element coercion. The module also covers the value-free warning a
delimited collection emits when its input reads as a JSON array.
"""

import logging
import typing

import pytest

from dotenvmodel import ConstraintViolationError, DotEnvConfig, Field, TypeCoercionError
from dotenvmodel.types import Json, SecretStr


class TestEmptyItemsInCollections:
    """Test empty item handling in collections."""

    def test_list_str_preserves_empty_items(self) -> None:
        """Test that list[str] preserves empty items as empty strings."""

        class Config(DotEnvConfig):
            names: list[str] = Field()

        config = Config.load_from_dict({"NAMES": "alice,,bob"})
        assert config.names == ["alice", "", "bob"]

    def test_list_int_skips_empty_items(self) -> None:
        """Test that list[int] skips empty items."""

        class Config(DotEnvConfig):
            numbers: list[int] = Field()

        config = Config.load_from_dict({"NUMBERS": "1,,3"})
        assert config.numbers == [1, 3]

    def test_list_bool_maps_empty_items_to_false(self) -> None:
        """An empty item inside list[bool] is False; only a whole empty value is unset."""

        class Config(DotEnvConfig):
            flags: list[bool] = Field()

        config = Config.load_from_dict({"FLAGS": "true,,false"})
        assert config.flags == [True, False, False]

    def test_list_str_with_only_empty_items(self) -> None:
        """Test list[str] with only empty items."""

        class Config(DotEnvConfig):
            values: list[str] = Field()

        config = Config.load_from_dict({"VALUES": ",,"})
        assert config.values == ["", "", ""]

    def test_set_str_preserves_empty_string(self) -> None:
        """Test that set[str] includes empty string."""

        class Config(DotEnvConfig):
            tags: set[str] = Field()

        config = Config.load_from_dict({"TAGS": "foo,,bar"})
        assert config.tags == {"foo", "", "bar"}

    def test_set_int_skips_empty_items(self) -> None:
        """Test that set[int] skips empty items."""

        class Config(DotEnvConfig):
            numbers: set[int] = Field()

        config = Config.load_from_dict({"NUMBERS": "1,,2,,3"})
        assert config.numbers == {1, 2, 3}

    def test_tuple_str_preserves_empty_items(self) -> None:
        """Test that tuple[str, ...] preserves empty items."""

        class Config(DotEnvConfig):
            values: tuple[str, ...] = Field()

        config = Config.load_from_dict({"VALUES": "a,,b,,c"})
        assert config.values == ("a", "", "b", "", "c")

    def test_tuple_int_skips_empty_items(self) -> None:
        """Test that tuple[int, ...] skips empty items."""

        class Config(DotEnvConfig):
            scores: tuple[int, ...] = Field()

        config = Config.load_from_dict({"SCORES": "10,,20,,30"})
        assert config.scores == (10, 20, 30)

    def test_list_optional_int_keeps_none_for_empty(self) -> None:
        """Test that list[int | None] keeps None for empty items."""

        class Config(DotEnvConfig):
            numbers: list[int | None] = Field()

        config = Config.load_from_dict({"NUMBERS": "1,,3"})
        assert config.numbers == [1, None, 3]

    def test_dict_with_empty_string_values(self) -> None:
        """Test dict with empty string values."""

        class Config(DotEnvConfig):
            mapping: dict[str, str] = Field()

        config = Config.load_from_dict({"MAPPING": "key1=,key2=value"})
        assert config.mapping == {"key1": "", "key2": "value"}

    def test_dict_skips_empty_int_keys(self) -> None:
        """Test that dict[int, str] skips pairs with empty keys."""

        class Config(DotEnvConfig):
            mapping: dict[int, str] = Field()

        config = Config.load_from_dict({"MAPPING": "1=one,=empty,2=two"})
        assert config.mapping == {1: "one", 2: "two"}

    def test_trailing_separator_creates_empty_item(self) -> None:
        """Test that trailing separator creates empty item for str types."""

        class Config(DotEnvConfig):
            values: list[str] = Field()

        config = Config.load_from_dict({"VALUES": "a,b,"})
        assert config.values == ["a", "b", ""]

    def test_leading_separator_creates_empty_item(self) -> None:
        """Test that leading separator creates empty item for str types."""

        class Config(DotEnvConfig):
            values: list[str] = Field()

        config = Config.load_from_dict({"VALUES": ",a,b"})
        assert config.values == ["", "a", "b"]

    def test_multiple_consecutive_separators(self) -> None:
        """Test multiple consecutive separators."""

        class Config(DotEnvConfig):
            values: list[str] = Field()

        config = Config.load_from_dict({"VALUES": "a,,,b"})
        assert config.values == ["a", "", "", "b"]

    def test_whitespace_only_value_is_a_single_blank_item(self) -> None:
        """Sequence and set types retain their existing blank-item coercion."""

        class StrConfig(DotEnvConfig):
            values: list[str] = Field()

        class BoolConfig(DotEnvConfig):
            flags: list[bool] = Field()

        class SetConfig(DotEnvConfig):
            values: set[str] = Field()

        class TupleConfig(DotEnvConfig):
            values: tuple[str, ...] = Field()

        assert StrConfig.load_from_dict({"VALUES": "   "}).values == [""]
        assert BoolConfig.load_from_dict({"FLAGS": "   "}).flags == [False]
        assert SetConfig.load_from_dict({"VALUES": "   "}).values == {""}
        assert TupleConfig.load_from_dict({"VALUES": "   "}).values == ("",)

    def test_whitespace_only_dict_value_uses_pair_parser(self) -> None:
        """A dict still requires key=value pairs rather than treating whitespace as unset."""

        class Config(DotEnvConfig):
            values: dict[str, str] = Field(default_factory=dict)

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({"VALUES": "   "})


class TestDropEmptyItems:
    """`Field(drop_empty=True)` drops blank tokens before element coercion."""

    def test_list_set_and_variadic_tuple_drop_blank_tokens(self) -> None:
        class Config(DotEnvConfig):
            names: list[str] = Field(drop_empty=True)
            tags: set[str] = Field(drop_empty=True, max_items=1)
            coordinates: tuple[str, ...] = Field(drop_empty=True)

        config = Config.load_from_dict({"NAMES": "a,,b,", "TAGS": "x,,x,", "COORDINATES": ",a,b,"})

        assert config.names == ["a", "b"]
        assert config.tags == {"x"}
        assert config.coordinates == ("a", "b")

    def test_unparameterized_typing_collections_drop_blank_tokens(self) -> None:
        # The unparameterized `typing` spellings are the supported bare forms;
        # the bare builtin `list`/`set`/`tuple` classes are rejected.
        class Config(DotEnvConfig):
            names: typing.List = Field(default_factory=list, drop_empty=True)  # noqa: UP006
            tags: typing.Set = Field(default_factory=set, drop_empty=True)  # noqa: UP006
            coordinates: typing.Tuple = Field(default_factory=tuple, drop_empty=True)  # noqa: UP006

        config = Config.load_from_dict({"NAMES": "a,,b", "TAGS": "x,,x", "COORDINATES": "a,,b"})

        assert config.names == ["a", "b"]
        assert config.tags == {"x"}
        assert config.coordinates == ("a", "b")

    def test_items_are_filtered_before_element_coercion(self) -> None:
        class Config(DotEnvConfig):
            numbers: list[int] = Field(drop_empty=True)
            flags: list[bool] = Field(drop_empty=True)

        config = Config.load_from_dict({"NUMBERS": "1,,3,", "FLAGS": "true,,false"})

        assert config.numbers == [1, 3]
        assert config.flags == [True, False]

    def test_a_blank_token_is_dropped_before_url_decoding(self) -> None:
        class Config(DotEnvConfig):
            secrets: list[SecretStr] = Field(drop_empty=True, url_unquote=True)

        config = Config.load_from_dict({"SECRETS": "%20,,"})

        assert [secret.get_secret_value() for secret in config.secrets] == [" "]

    def test_element_error_reports_the_original_source_index(self) -> None:
        class Config(DotEnvConfig):
            values: list[Json[int]] = Field(drop_empty=True, separator="|")

        # The blank token at index 1 is dropped, so the failing third token is
        # still reported at its position in the declared value.
        with pytest.raises(TypeCoercionError, match="list element at index 2"):
            Config.load_from_dict({"VALUES": "1||not-json"})

    def test_filtering_runs_when_validation_is_disabled(self) -> None:
        class Config(DotEnvConfig):
            names: list[str] = Field(drop_empty=True, min_items=3)

        config = Config.load_from_dict({"NAMES": "a,,b,"}, validate=False)

        assert config.names == ["a", "b"]

    def test_size_constraints_count_the_kept_items(self) -> None:
        class Config(DotEnvConfig):
            names: list[str] = Field(drop_empty=True, min_items=2, max_items=2)

        assert Config.load_from_dict({"NAMES": "a,,b,"}).names == ["a", "b"]

        with pytest.raises(ConstraintViolationError, match="at least 2 items"):
            Config.load_from_dict({"NAMES": "a,,"})
        with pytest.raises(ConstraintViolationError, match="at most 2 items"):
            Config.load_from_dict({"NAMES": "a,,b,,c,"})

    def test_all_blank_tokens_produce_the_empty_collection(self) -> None:
        class Config(DotEnvConfig):
            names: list[str] = Field(drop_empty=True)
            tags: set[str] = Field(drop_empty=True)
            coordinates: tuple[str, ...] = Field(drop_empty=True)

        config = Config.load_from_dict({"NAMES": ",,", "TAGS": " , ", "COORDINATES": ",,"})

        assert config.names == []
        assert config.tags == set()
        assert config.coordinates == ()

    def test_filtering_uses_the_declared_separator(self) -> None:
        class Config(DotEnvConfig):
            names: list[str] = Field(drop_empty=True, separator=";")

        assert Config.load_from_dict({"NAMES": "a;;b;"}).names == ["a", "b"]

    def test_optional_blank_value_stays_unset_while_whitespace_filters(self) -> None:
        class Config(DotEnvConfig):
            names: list[str] | None = Field(drop_empty=True)

        assert Config.load_from_dict({"NAMES": ""}).names is None
        assert Config.load_from_dict({"NAMES": "   "}).names == []

    def test_typed_defaults_keep_their_blank_items(self) -> None:
        class Config(DotEnvConfig):
            names: list[str] = Field(default=["a", ""], drop_empty=True)

        assert Config.load_from_dict({}).names == ["a", ""]

    def test_typed_overrides_keep_their_blank_items(self) -> None:
        class Config(DotEnvConfig):
            names: list[str] = Field(default_factory=list, drop_empty=True)

        config = Config.load(read_dotfiles=False, overrides={"names": ["a", ""]})

        assert config.names == ["a", ""]

    def test_without_the_option_blank_items_are_still_preserved(self) -> None:
        class Config(DotEnvConfig):
            names: list[str] = Field(default_factory=list)

        assert Config.load_from_dict({"NAMES": "a,,b,"}).names == ["a", "", "b", ""]


class TestJsonArrayLookalikeWarning:
    """A delimited collection warns when its input reads as a JSON array."""

    def test_list_set_and_tuple_warn_once_and_recommend_json_list(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LOOKALIKE_"
            names: list[str] = Field(default_factory=list)
            tags: set[str] = Field(default_factory=set)
            coordinates: tuple[str, ...] = Field(default_factory=tuple)

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            config = Config.load_from_dict(
                {
                    "LOOKALIKE_NAMES": '["a", "b"]',
                    "LOOKALIKE_TAGS": '["a"]',
                    "LOOKALIKE_COORDINATES": '["x"]',
                }
            )

        assert config.names == ['["a"', '"b"]']
        messages = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING and "Json[list]" in record.getMessage()
        ]
        assert len(messages) == 3
        assert (
            "Field 'names' (env var 'LOOKALIKE_NAMES') looks like a JSON array, but list "
            "parses delimited items (separator=','); use Json[list] to parse JSON arrays."
        ) in messages
        assert any("but set parses delimited items" in message for message in messages)
        assert any("but tuple parses delimited items" in message for message in messages)

    def test_unparameterized_typing_collections_warn(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        class Config(DotEnvConfig):
            names: typing.List = Field(default_factory=list)  # noqa: UP006
            tags: typing.Set = Field(default_factory=set)  # noqa: UP006
            coordinates: typing.Tuple = Field(default_factory=tuple)  # noqa: UP006

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            config = Config.load_from_dict(
                {"NAMES": '["a"]', "TAGS": '["a"]', "COORDINATES": '["a"]'}
            )

        assert config.names == ['["a"]']
        assert config.tags == {'["a"]'}
        assert config.coordinates == ('["a"]',)
        messages = [
            record.getMessage() for record in caplog.records if "Json[list]" in record.getMessage()
        ]
        assert len(messages) == 3
        assert any("but list parses delimited items" in message for message in messages)
        assert any("but set parses delimited items" in message for message in messages)
        assert any("but tuple parses delimited items" in message for message in messages)

    def test_the_message_names_no_input_value(self, caplog: pytest.LogCaptureFixture) -> None:
        class Config(DotEnvConfig):
            names: list[str] = Field(default_factory=list)

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            Config.load_from_dict({"NAMES": '["hunter2-item"]'})

        assert "hunter2-item" not in caplog.text
        assert "Json[list]" in caplog.text

    @pytest.mark.parametrize(
        "raw",
        ['  ["a"]  ', "[]", '["a", 1, null]', "[[]]"],
        ids=["surrounding-whitespace", "empty-array", "mixed-members", "nested-array"],
    )
    def test_a_parsed_json_array_warns(self, raw: str, caplog: pytest.LogCaptureFixture) -> None:
        class Config(DotEnvConfig):
            names: list[str] = Field(default_factory=list)

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            Config.load_from_dict({"NAMES": raw})

        assert any("Json[list]" in record.getMessage() for record in caplog.records)

    @pytest.mark.parametrize(
        "raw",
        ["[::1]", "[INFO]", "[a, b]", "[1, 2,]", '{"a": 1}', "[unclosed"],
        ids=[
            "ipv6-host",
            "bracketed-label",
            "unquoted-words",
            "trailing-comma",
            "json-object",
            "unclosed-bracket",
        ],
    )
    def test_a_non_json_or_non_array_value_does_not_warn(
        self, raw: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        class Config(DotEnvConfig):
            names: list[str] = Field(default_factory=list)

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            Config.load_from_dict({"NAMES": raw})

        assert [record for record in caplog.records if "Json[list]" in record.getMessage()] == []

    def test_an_array_at_the_size_limit_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        raw = '["' + "a" * (65_536 - 4) + '"]'
        assert len(raw) == 65_536

        class Config(DotEnvConfig):
            names: list[str] = Field(default_factory=list)

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            config = Config.load_from_dict({"NAMES": raw})

        assert config.names == [raw]
        assert (
            len([record for record in caplog.records if "Json[list]" in record.getMessage()]) == 1
        )

    def test_an_oversized_array_is_not_parsed(self, caplog: pytest.LogCaptureFixture) -> None:
        oversized = '["' + "a" * 65_536 + '"]'

        class Config(DotEnvConfig):
            names: list[str] = Field(default_factory=list)

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            Config.load_from_dict({"NAMES": oversized})

        assert [record for record in caplog.records if "Json[list]" in record.getMessage()] == []

    def test_deeply_nested_brackets_do_not_break_collection_coercion(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        raw = "[" * 10_000 + "]" * 10_000

        class Config(DotEnvConfig):
            names: list[str] = Field(default_factory=list)

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            config = Config.load_from_dict({"NAMES": raw})

        assert config.names == [raw]
        # Older CPython JSON decoders hit RecursionError and skip the warning,
        # while iterative decoders (Python 3.15+) parse the array and warn once.
        warnings = [record for record in caplog.records if "Json[list]" in record.getMessage()]
        assert len(warnings) <= 1

    def test_json_recursion_failure_does_not_break_collection_coercion(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        class Config(DotEnvConfig):
            names: list[str] = Field(default_factory=list)

        def fail_with_recursion(_raw: str) -> object:
            raise RecursionError("maximum recursion depth exceeded")

        monkeypatch.setattr("dotenvmodel.coercion.json.loads", fail_with_recursion)

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            config = Config.load_from_dict({"NAMES": "[[]]"})

        assert config.names == ["[[]]"]
        assert [record for record in caplog.records if "Json[list]" in record.getMessage()] == []

    def test_a_coercion_failure_emits_no_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        class Config(DotEnvConfig):
            numbers: list[int] = Field(default_factory=list)

        with (
            caplog.at_level(logging.WARNING, logger="dotenvmodel"),
            pytest.raises(TypeCoercionError),
        ):
            Config.load_from_dict({"NUMBERS": '["a"]'})

        assert [record for record in caplog.records if "Json[list]" in record.getMessage()] == []

    def test_the_warning_is_independent_of_drop_empty(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        class Config(DotEnvConfig):
            names: list[str] = Field(default_factory=list, drop_empty=True)

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            Config.load_from_dict({"NAMES": '["a"]'})

        assert (
            len([record for record in caplog.records if "Json[list]" in record.getMessage()]) == 1
        )

    def test_fixed_tuple_warns_once_without_echoing_values(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LOOKALIKE_"
            pair: tuple[str, str] = Field()

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            config = Config.load_from_dict({"LOOKALIKE_PAIR": '["admin", "user"]'})

        assert config.pair == ('["admin"', '"user"]')
        messages = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING and "Json[list]" in record.getMessage()
        ]
        assert messages == [
            "Field 'pair' (env var 'LOOKALIKE_PAIR') looks like a JSON array, but tuple "
            "parses delimited items (separator=','); use Json[list] to parse JSON arrays."
        ]
        assert "admin" not in caplog.text
        assert "user" not in caplog.text

    def test_dict_warns_once_without_echoing_values(self, caplog: pytest.LogCaptureFixture) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LOOKALIKE_"
            mapping: dict[str, str] = Field(default_factory=dict)

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            config = Config.load_from_dict({"LOOKALIKE_MAPPING": '["a=1", "b=2"]'})

        assert config.mapping == {'["a': '1"', '"b': '2"]'}
        messages = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING and "Json[list]" in record.getMessage()
        ]
        assert messages == [
            "Field 'mapping' (env var 'LOOKALIKE_MAPPING') looks like a JSON array, but dict "
            "parses delimited items (separator=','); use Json[list] to parse JSON arrays."
        ]
        assert "a=1" not in caplog.text
        assert "b=2" not in caplog.text

    def test_failed_fixed_tuple_and_dict_coercions_emit_no_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        class FixedTupleConfig(DotEnvConfig):
            pair: tuple[str, str] = Field()

        class DictConfig(DotEnvConfig):
            mapping: dict[str, str] = Field(default_factory=dict)

        with (
            caplog.at_level(logging.WARNING, logger="dotenvmodel"),
            pytest.raises(TypeCoercionError),
        ):
            FixedTupleConfig.load_from_dict({"PAIR": '["only-one"]'})

        with (
            caplog.at_level(logging.WARNING, logger="dotenvmodel"),
            pytest.raises(TypeCoercionError),
        ):
            DictConfig.load_from_dict({"MAPPING": '["no-equals", "still-none"]'})

        assert [record for record in caplog.records if "Json[list]" in record.getMessage()] == []

    def test_sensitive_fixed_tuple_and_dict_warnings_never_leak_values(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        class Config(DotEnvConfig):
            secret_pair: tuple[SecretStr, SecretStr] = Field()
            secret_mapping: dict[str, SecretStr] = Field(default_factory=dict)

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            Config.load_from_dict(
                {
                    "SECRET_PAIR": '["hunter2-first", "hunter2-second"]',
                    "SECRET_MAPPING": '["k1=hunter2-dict-one", "k2=hunter2-dict-two"]',
                }
            )

        messages = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING and "Json[list]" in record.getMessage()
        ]
        assert len(messages) == 2
        assert any("but tuple parses delimited items" in message for message in messages)
        assert any("but dict parses delimited items" in message for message in messages)
        for secret in ("hunter2-first", "hunter2-second", "hunter2-dict-one", "hunter2-dict-two"):
            assert secret not in caplog.text
