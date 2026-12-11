"""Rendering of parseable example values for scalars, collections and factories.

``format_default`` renders values in the format dotenvmodel itself parses:
``timedelta``, ``datetime``, ``date``, ``Decimal`` and ``UUID`` defaults take
their ``.env`` wire form in ``.env.example`` output, factories are invoked once,
collections are joined with the field's separator, dicts as ``key=value``
pairs, and ``Json`` fields as JSON. Collection items and ``dict`` keys take
the same scalar wire form, ``Enum`` unwrapping, and ``BaseDsn``/``SecretStr``
masking, so scalar-containing collections round-trip and sensitive keys never
reach the output. Display formats keep the 1.x ``str``/``repr`` rendering. An
empty collection renders as an empty value; a callable repr like
``<<lambda()>>`` never appears.
"""

import json
import logging
import os
import re
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import ClassVar, Literal
from uuid import UUID

import pytest

from dotenvmodel import DotEnvConfig, Field, field_validator, generate_env_example
from dotenvmodel.coercion import coerce_value
from dotenvmodel.describe.formatters import format_default
from dotenvmodel.loading import read_env_files
from dotenvmodel.types import Json, PostgresDsn, SecretStr


def _raising_factory() -> list[str]:
    raise RuntimeError("no defaults available")


# A generated value line, e.g. ``# TTL=PT30M``. Matches nothing else the dotenv
# renderer emits: description, ``# Type:``, and ``# Example:`` lines carry no
# uppercase environment variable directly followed by ``=``.
_GENERATED_VALUE_LINE = re.compile(r"^# (?P<key>[A-Z][A-Z0-9_]*)=(?P<value>.*)$")


def _generated_value(example: str, env_var: str) -> str:
    """Return the value the single generated line for *env_var* carries."""
    values = [
        match["value"]
        for match in map(_GENERATED_VALUE_LINE.fullmatch, example.splitlines())
        if match is not None and match["key"] == env_var
    ]
    assert len(values) == 1, f"expected one value line for {env_var} in:\n{example}"
    return values[0]


def _write_generated_env_file(
    tmp_path: Path, example: str, *, skip_values: frozenset[str] = frozenset()
) -> dict[str, str]:
    """Uncomment the generated value lines into a real `.env` and return its raw values.

    Reading the file back confirms the raw text supplied the value, not the
    field's own default of the same value. A value in *skip_values* stays
    commented: placeholder lines like the secret sentinel must not be
    uncommented into a loadable value.
    """
    lines = [
        f"{match['key']}={match['value']}"
        for match in map(_GENERATED_VALUE_LINE.fullmatch, example.splitlines())
        if match is not None and match["value"] not in skip_values
    ]
    assert lines, f"no value lines in:\n{example}"
    (tmp_path / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return read_env_files(env_dir=tmp_path, read_environ=False, load_local=False).values


_DISPLAY_TTL = timedelta(hours=1)
_DISPLAY_MOMENT = datetime(2025, 1, 15, 10, 30, tzinfo=UTC)
_DISPLAY_PRICE = Decimal("19.99")
_DISPLAY_IDENT = UUID("12345678-1234-5678-1234-567812345678")

# The 1.x display rendering of each scalar; only `.env.example` departs from it.
_DISPLAY_DEFAULTS = {
    "ttl": "1:00:00",
    "moment": repr(_DISPLAY_MOMENT),
    "price": repr(_DISPLAY_PRICE),
    "ident": repr(_DISPLAY_IDENT),
}


class _ScalarDefaults(DotEnvConfig):
    """Every scalar whose `.env` wire form differs from its display form."""

    ttl: timedelta = Field(default=_DISPLAY_TTL)
    moment: datetime = Field(default=_DISPLAY_MOMENT)
    price: Decimal = Field(default=_DISPLAY_PRICE)
    ident: UUID = Field(default=_DISPLAY_IDENT)


class Color(Enum):
    RED = "red"
    GREEN = "green"


class TestFactoryExampleRendering:
    """default_factory fields render their invoked result, never a callable repr."""

    def test_lambda_list_factory_rendered_parseable(self) -> None:
        class Config(DotEnvConfig):
            hosts: list[str] = Field(default_factory=lambda: ["a", "b"])

        example = Config.generate_env_example()
        assert "# HOSTS=a,b" in example
        assert "<lambda" not in example

    def test_factory_result_joined_with_custom_separator(self) -> None:
        class Config(DotEnvConfig):
            hosts: list[str] = Field(default_factory=lambda: ["a", "b"], separator=";")

        example = Config.generate_env_example()
        assert "# HOSTS=a;b" in example

    def test_default_factory_list_renders_empty_with_generic_example(self) -> None:
        class Config(DotEnvConfig):
            tags: list[str] = Field(default_factory=list)

        example = Config.generate_env_example()
        assert "# Example: TAGS=value1,value2,value3" in example
        assert "# TAGS=\n" in example
        assert "[]" not in example

    def test_default_factory_dict_renders_empty(self) -> None:
        class Config(DotEnvConfig):
            limits: dict[str, str] = Field(default_factory=dict)

        example = Config.generate_env_example()
        assert "# LIMITS=\n" in example

    def test_dict_factory_rendered_as_key_value_pairs(self) -> None:
        class Config(DotEnvConfig):
            labels: dict[str, str] = Field(default_factory=lambda: {"env": "dev", "tier": "web"})

        example = Config.generate_env_example()
        assert "# LABELS=env=dev,tier=web" in example

    def test_raising_factory_renders_placeholder_and_warns(self, caplog) -> None:
        class Config(DotEnvConfig):
            hosts: list[str] = Field(default_factory=_raising_factory)

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            example = Config.generate_env_example()

        assert "# HOSTS=<<set per environment>>" in example
        assert "# Example: HOSTS" not in example
        assert any("_raising_factory" in r.message for r in caplog.records)
        assert any(r.levelno == logging.WARNING for r in caplog.records)


class TestParseableRendering:
    """Rendered example values round-trip through dotenvmodel's own parser."""

    def test_literal_list_default_rendered_everywhere_and_parsed_back(self) -> None:
        class Config(DotEnvConfig):
            hosts: list[str] = Field(default=["a", "b"])

        assert "a,b" in Config.describe()
        example = Config.generate_env_example()
        assert "# HOSTS=a,b" in example

        config = Config.load_from_dict({"HOSTS": "a,b"})
        assert config.hosts == ["a", "b"]

    def test_set_default_rendered_joined(self) -> None:
        class Config(DotEnvConfig):
            tags: set[str] = Field(default={"alpha"})

        example = Config.generate_env_example()
        assert "# TAGS=alpha" in example

    def test_dict_literal_default_round_trips(self) -> None:
        class Config(DotEnvConfig):
            limits: dict[str, str] = Field(default={"cpu": "4", "mem": "2"})

        example = Config.generate_env_example()
        assert "# LIMITS=cpu=4,mem=2" in example

        config = Config.load_from_dict({"LIMITS": "cpu=4,mem=2"})
        assert config.limits == {"cpu": "4", "mem": "2"}

    def test_bytes_literal_default_round_trips_through_env_file(self, tmp_path: Path) -> None:
        """A bytes Literal default uses the UTF-8 spelling its coercer accepts."""

        class Config(DotEnvConfig):
            marker: Literal[b"x"] = Field(default=b"x")
            markers: list[Literal[b"x"]] = Field(default=[b"x"])
            empty: Literal[b""] = Field(default=b"")
            template: Literal[b"${BASE}"] = Field(default=b"${BASE}")
            templates: list[Literal[b"${BASE}"]] = Field(default=[b"${BASE}"])

        example = Config.generate_env_example()

        assert _generated_value(example, "MARKER") == '"x"'
        assert _generated_value(example, "MARKERS") == "x"
        assert _generated_value(example, "EMPTY") == '""'
        assert _generated_value(example, "TEMPLATE") == '"${{BASE}"'
        assert _generated_value(example, "TEMPLATES") == "${{BASE}"
        raw = _write_generated_env_file(tmp_path, example)
        assert raw["MARKER"] == "x"
        assert raw["TEMPLATE"] == "${BASE}"
        assert raw["TEMPLATES"] == "${BASE}"
        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.marker == b"x"
        assert type(loaded.marker) is bytes
        assert loaded.markers == [b"x"]
        assert loaded.empty == b""
        assert loaded.template == b"${BASE}"
        assert loaded.templates == [b"${BASE}"]

    def test_literal_default_shadowed_by_string_member_renders_placeholder(self, caplog) -> None:
        """An example must not silently change a non-string default to its string peer."""

        class Config(DotEnvConfig):
            number: Literal[1, "1"] = Field(default=1)
            flag: Literal[True, "True"] = Field(default=True)
            marker: Literal[b"x", "x"] = Field(default=b"x")
            choice: Literal[Color.RED, "red"] = Field(default=Color.RED)
            markers: list[Literal[b"x", "x"]] = Field(default=[b"x"])
            nothing: Literal[None, ""] = Field(default=None)

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            example = Config.generate_env_example()

        assert _generated_value(example, "NUMBER") == "<<set per environment>>"
        assert _generated_value(example, "FLAG") == "<<set per environment>>"
        assert _generated_value(example, "MARKER") == "<<set per environment>>"
        assert _generated_value(example, "CHOICE") == "<<set per environment>>"
        assert _generated_value(example, "MARKERS") == "<<set per environment>>"
        assert _generated_value(example, "NOTHING") == "<<set per environment>>"
        # The placeholder is this declaration's documented rendering, not a
        # rendering failure, so it must not trip the never-crash warning.
        assert not [record for record in caplog.records if record.levelno == logging.WARNING]

    def test_ambiguous_literal_default_renders_placeholder(self) -> None:
        """An ambiguous external spelling must not stand in for a valid typed default."""

        class Config(DotEnvConfig):
            number: Literal[1, True] = Field(default=1)
            numbers: list[Literal[1, True]] = Field(default=[1])
            flag: Literal[1, True] = Field(default=True)

        example = Config.generate_env_example()

        assert _generated_value(example, "NUMBER") == "<<set per environment>>"
        assert _generated_value(example, "NUMBERS") == "<<set per environment>>"
        assert _generated_value(example, "FLAG") == "True"

    def test_blank_bytes_member_does_not_capture_none_default(self) -> None:
        """An empty bytes member must not capture a None default's empty line."""

        class Config(DotEnvConfig):
            value: Literal[None, b""] = Field(default=None)

        example = Config.generate_env_example()

        assert _generated_value(example, "VALUE") == "<<set per environment>>"

    def test_blank_enum_member_does_not_capture_none_default(self) -> None:
        """An empty Enum member must not capture a None default's empty line."""

        class Empty(Enum):
            VALUE = ""

        class Config(DotEnvConfig):
            value: Literal[None, Empty.VALUE] = Field(default=None)

        example = Config.generate_env_example()

        assert _generated_value(example, "VALUE") == "<<set per environment>>"

    def test_blank_member_does_not_capture_direct_enum_none_default(self) -> None:
        """A direct Enum's empty member must not capture a None default's empty line."""

        class Empty(Enum):
            VALUE = ""

        class Config(DotEnvConfig):
            value: Empty = Field(default=None)

        example = Config.generate_env_example()

        assert _generated_value(example, "VALUE") == "<<set per environment>>"

    def test_empty_non_string_literal_collection_items_render_placeholder(self) -> None:
        """Empty non-string items cannot share the empty collection's external spelling."""

        class Empty(Enum):
            VALUE = ""

        class Config(DotEnvConfig):
            bytes_items: list[Literal[b""]] = Field(default=[b""])
            enum_items: list[Literal[Empty.VALUE]] = Field(default=[Empty.VALUE])
            mixed_items: list[Literal[b"", b"x"]] = Field(default=[b"x", b""])

        example = Config.generate_env_example()

        for env_var in ("BYTES_ITEMS", "ENUM_ITEMS", "MIXED_ITEMS"):
            assert _generated_value(example, env_var) == "<<set per environment>>"

    def test_none_literal_collection_item_renders_placeholder(self) -> None:
        """A collection has no blank-default path that could supply a None item."""

        class Config(DotEnvConfig):
            values: list[Literal[None, "a"]] = Field(default=[None])

        example = Config.generate_env_example()

        assert _generated_value(example, "VALUES") == "<<set per environment>>"

    def test_padded_literal_enum_default_renders_placeholder(self) -> None:
        """Dotenv trimming must not change an Enum member's declared value."""

        class Choice(Enum):
            PADDED = " value "

        class Config(DotEnvConfig):
            choice: Literal[Choice.PADDED] = Field(default=Choice.PADDED)

        example = Config.generate_env_example()

        assert _generated_value(example, "CHOICE") == "<<set per environment>>"

    def test_bare_enum_defaults_with_lossy_dotenv_syntax_render_placeholder(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Bare Enum defaults with comments or whitespace must not reload as another member."""

        class Choice(Enum):
            COMMENT = "a # b"
            PLAIN = "a"
            WHITESPACE = "   "
            EMPTY = ""

        class Config(DotEnvConfig):
            comment_choice: Choice = Field(default=Choice.COMMENT)
            whitespace_choice: Choice = Field(default=Choice.WHITESPACE)
            plain_choice: Choice = Field(default=Choice.PLAIN)
            empty_choice: Choice = Field(default=Choice.EMPTY)
            optional_empty_choice: Choice | None = Field(default=Choice.EMPTY)

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            example = Config.generate_env_example()

        assert _generated_value(example, "COMMENT_CHOICE") == "<<set per environment>>"
        assert _generated_value(example, "WHITESPACE_CHOICE") == "<<set per environment>>"
        assert _generated_value(example, "OPTIONAL_EMPTY_CHOICE") == "<<set per environment>>"
        assert _generated_value(example, "PLAIN_CHOICE") == "a"
        assert _generated_value(example, "EMPTY_CHOICE") == ""
        assert not [record for record in caplog.records if record.levelno == logging.WARNING]

        # Writing the non-placeholder lines to a real .env file and loading
        # confirms safe Enum defaults still round-trip while lossy ones stay
        # behind the placeholder instead of silently selecting PLAIN or EMPTY.
        raw = _write_generated_env_file(
            tmp_path, example, skip_values=frozenset({"<<set per environment>>"})
        )
        assert raw == {"PLAIN_CHOICE": "a", "EMPTY_CHOICE": ""}
        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.comment_choice is Choice.COMMENT
        assert loaded.whitespace_choice is Choice.WHITESPACE
        assert loaded.plain_choice is Choice.PLAIN
        assert loaded.empty_choice is Choice.EMPTY
        assert loaded.optional_empty_choice is Choice.EMPTY

    def test_enum_collection_defaults_with_lossy_items_render_placeholder(
        self, tmp_path: Path
    ) -> None:
        """Enum collections with comment, padded, empty, or separator items emit placeholders."""

        class Choice(Enum):
            COMMENT = "a # b"
            PADDED = " pad "
            PLAIN = "a"
            EMPTY = ""

        class Config(DotEnvConfig):
            with_comment: list[Choice] = Field(default=[Choice.COMMENT, Choice.PLAIN])
            with_padded: list[Choice] = Field(default=[Choice.PLAIN, Choice.PADDED])
            with_empty: list[Choice] = Field(default=[Choice.EMPTY])
            as_dict_key: dict[Choice, str] = Field(default={Choice.COMMENT: "v"})
            safe_list: list[Choice] = Field(default=[Choice.PLAIN])

        example = Config.generate_env_example()

        for env_var in ("WITH_COMMENT", "WITH_PADDED", "WITH_EMPTY", "AS_DICT_KEY"):
            assert _generated_value(example, env_var) == "<<set per environment>>"
        assert _generated_value(example, "SAFE_LIST") == "a"

        raw = _write_generated_env_file(
            tmp_path, example, skip_values=frozenset({"<<set per environment>>"})
        )
        assert raw == {"SAFE_LIST": "a"}
        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.safe_list == [Choice.PLAIN]

    def test_non_literal_collection_defaults_with_lossy_dotenv_syntax_render_placeholder(
        self, tmp_path: Path
    ) -> None:
        """Unquoted collection defaults that dotenv would rewrite emit placeholders."""

        class Config(DotEnvConfig):
            commented_list: list[str] = Field(default=["a # b", "c"])
            padded_list: list[str] = Field(default=[" pad "])
            commented_set: set[str] = Field(default={"a # b", "c"})
            commented_dict: dict[str, str] = Field(default={"k": "a # b"})
            safe_list: list[str] = Field(default=["a", "c"])

        example = Config.generate_env_example()

        for env_var in ("COMMENTED_LIST", "PADDED_LIST", "COMMENTED_SET", "COMMENTED_DICT"):
            assert _generated_value(example, env_var) == "<<set per environment>>"
        assert _generated_value(example, "SAFE_LIST") == "a,c"

        raw = _write_generated_env_file(
            tmp_path, example, skip_values=frozenset({"<<set per environment>>"})
        )
        assert raw == {"SAFE_LIST": "a,c"}
        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.safe_list == ["a", "c"]

    def test_dotenv_syntax_in_literal_defaults_renders_placeholder(self) -> None:
        """Unquoted dotenv syntax must not select a different declared member on reload."""

        class Choice(Enum):
            COMMENT = "a # b"
            PLAIN = "a"

        class Config(DotEnvConfig):
            choice: Literal[Choice.COMMENT, Choice.PLAIN] = Field(default=Choice.COMMENT)
            mixed: Literal[1, "a # b", "a"] = Field(default="a # b")
            quoted: Literal[1, '"a"', "a"] = Field(default='"a"')
            values: list[Literal["a # b", "a"]] = Field(default=["a # b"])

        example = Config.generate_env_example()

        assert _generated_value(example, "CHOICE") == "<<set per environment>>"
        assert _generated_value(example, "MIXED") == "<<set per environment>>"
        assert _generated_value(example, "QUOTED") == "<<set per environment>>"
        assert _generated_value(example, "VALUES") == "<<set per environment>>"

    def test_blank_or_padded_literal_collection_items_render_placeholder(self) -> None:
        """Collection item trimming must not rewrite a declared Literal member."""

        class Choice(Enum):
            PADDED = " value "

        class Config(DotEnvConfig):
            empty_string: list[Literal[""]] = Field(default=[""])
            padded_string: list[Literal[" value "]] = Field(default=[" value "])
            padded_bytes: list[Literal[b" value "]] = Field(default=[b" value "])
            padded_enum: list[Literal[Choice.PADDED]] = Field(default=[Choice.PADDED])

        example = Config.generate_env_example()

        for env_var in ("EMPTY_STRING", "PADDED_STRING", "PADDED_BYTES", "PADDED_ENUM"):
            assert _generated_value(example, env_var) == "<<set per environment>>"

    def test_none_literal_default_without_blank_member_keeps_empty_example(
        self, tmp_path: Path
    ) -> None:
        """With no blank member, a non-Optional None default still uses blank fallback."""

        class Config(DotEnvConfig):
            value: Literal[None, "a"] = Field(default=None)

        example = Config.generate_env_example()

        assert _generated_value(example, "VALUE") == ""
        _write_generated_env_file(tmp_path, example)
        assert Config.load(env_dir=tmp_path, read_environ=False, load_local=False).value is None

    def test_optional_none_literal_default_keeps_empty_example(self, tmp_path: Path) -> None:
        """Optional empty handling resolves None before an empty Literal member is considered."""

        class Config(DotEnvConfig):
            value: Literal[None, ""] | None = Field(default=None)

        example = Config.generate_env_example()

        assert _generated_value(example, "VALUE") == ""
        _write_generated_env_file(tmp_path, example)
        assert Config.load(env_dir=tmp_path, read_environ=False, load_local=False).value is None

    def test_literal_collection_separator_and_dict_key_delimiter_roundtrip(
        self, tmp_path: Path
    ) -> None:
        """Collection Literal defaults containing separators or dict '=' keys use placeholders."""

        class BadConfig(DotEnvConfig):
            cities: list[Literal["Washington, DC", "Washington", "DC"]] = Field(
                default=["Washington, DC"]
            )
            bad_keys: dict[Literal["a=b", "a"], Literal["b=c", "c"]] = Field(default={"a=b": "c"})
            padded: list[Literal[" a ", "a"]] = Field(default=[" a "])
            interpolated: list[Literal["${HOME}", "/tmp"]] = Field(default=["${HOME}"])

        bad_example = BadConfig.generate_env_example()
        assert _generated_value(bad_example, "CITIES") == "<<set per environment>>"
        assert _generated_value(bad_example, "BAD_KEYS") == "<<set per environment>>"
        assert _generated_value(bad_example, "PADDED") == "<<set per environment>>"
        assert _generated_value(bad_example, "INTERPOLATED") == "<<set per environment>>"

        class GoodConfig(DotEnvConfig):
            cities: list[Literal["Washington, DC", "Washington", "DC"]] = Field(
                default=["Washington, DC"], separator=";"
            )
            eq_values: dict[Literal["a=b", "a"], Literal["b=c", "c"]] = Field(default={"a": "b=c"})

        good_example = GoodConfig.generate_env_example()
        assert _generated_value(good_example, "CITIES") == "Washington, DC"
        assert _generated_value(good_example, "EQ_VALUES") == "a=b=c"

        _write_generated_env_file(tmp_path, good_example)
        loaded = GoodConfig.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.cities == ["Washington, DC"]
        assert loaded.eq_values == {"a": "b=c"}

    def test_string_literal_defaults_quote_escape_and_verify_roundtrip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """String-like Literal defaults escape quotes, newlines, and ${VAR}, and reject unrepresentable chars."""
        monkeypatch.setenv("HOME", "/tmp")

        class GoodConfig(DotEnvConfig):
            quoted: Literal['say "hi"', "bye"] = Field(default='say "hi"')
            template: Literal["${HOME}", "/tmp"] = Field(default="${HOME}")
            literal_backslash: Literal["a\\nb", "a\nb"] = Field(default="a\\nb")
            literal_newline: Literal["a\\nb", "a\nb"] = Field(default="a\nb")

        good_example = GoodConfig.generate_env_example()
        assert _generated_value(good_example, "QUOTED") == '"say \\"hi\\""'
        assert _generated_value(good_example, "TEMPLATE") == '"${{HOME}"'
        assert _generated_value(good_example, "LITERAL_BACKSLASH") == '"a\\\\nb"'
        assert _generated_value(good_example, "LITERAL_NEWLINE") == '"a\\nb"'

        _write_generated_env_file(tmp_path, good_example)
        loaded = GoodConfig.load(
            env_dir=tmp_path, override=True, read_environ=True, load_local=False
        )
        assert loaded.quoted == 'say "hi"'
        assert loaded.template == "${HOME}"
        assert loaded.literal_backslash == "a\\nb"
        assert loaded.literal_newline == "a\nb"

        class UnrepresentableConfig(DotEnvConfig):
            control: Literal["\x01", "a"] = Field(default="\x01")
            control_bytes: Literal[b"\x01", b"a"] = Field(default=b"\x01")

        unrep_example = UnrepresentableConfig.generate_env_example()
        assert _generated_value(unrep_example, "CONTROL") == "<<set per environment>>"
        assert _generated_value(unrep_example, "CONTROL_BYTES") == "<<set per environment>>"

    def test_case_insensitive_literal_default_round_trips_to_its_canonical_member(
        self, tmp_path: Path
    ) -> None:
        class Config(DotEnvConfig):
            log_level: Literal["DEBUG", "INFO"] = Field(default="debug", case_sensitive=False)
            mode: Literal[1, "auto"] = Field(default="AUTO", case_sensitive=False)

        example = Config.generate_env_example()

        assert _generated_value(example, "LOG_LEVEL") == '"debug"'
        assert _generated_value(example, "MODE") == "AUTO"
        _write_generated_env_file(tmp_path, example)
        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        defaults = Config.load_from_dict({})
        assert loaded.log_level == defaults.log_level == "DEBUG"
        assert loaded.mode == defaults.mode == "auto"

    def test_json_list_default_rendered_as_json(self) -> None:
        class Config(DotEnvConfig):
            roles: Json[list[str]] = Field(default=["admin", "user"])

        rendered = json.dumps(["admin", "user"])
        example = Config.generate_env_example()
        assert f"# ROLES={rendered}" in example

        config = Config.load_from_dict({"ROLES": rendered})
        assert config.roles == ["admin", "user"]

    def test_json_dict_factory_rendered_as_json(self) -> None:
        class Config(DotEnvConfig):
            flags: Json[dict[str, bool]] = Field(default_factory=lambda: {"beta": True})

        example = Config.generate_env_example()
        assert '# FLAGS={"beta": true}' in example

    def test_path_default_renders_plain_in_dotenv_and_repr_in_display_formats(self) -> None:
        """A `.env` value must load back, so the dotenv form drops the `Path(...)` wrapper."""

        class Config(DotEnvConfig):
            data_dir: Path = Field(default=Path("/data"))

        example = Config.generate_env_example()
        assert "# DATA_DIR=/data" in example
        assert "Path(" not in example

        assert "Path('/data')" in Config.describe(output_format="table")
        assert "`Path('/data')`" in Config.describe(output_format="markdown")
        assert "Path('/data')" in Config.describe(output_format="json")
        assert "Path('/data')" in Config.describe(output_format="html")

        config = Config.load_from_dict({"DATA_DIR": "/data"})
        assert config.data_dir == Path("/data")

    @pytest.mark.parametrize(
        "path",
        [
            Path("/tmp/service data #primary"),
            Path("'/tmp/service data'"),
            Path("/tmp/${HOME}/service data"),
            Path("/tmp/${HOME}/a #b"),
            Path("/tmp/service data\t"),
            Path('/tmp/service "primary"'),
            Path("/tmp/service\nprimary"),
            Path("C:\\Program Files\\Acme #1\\${HOME}\\"),
        ],
        ids=[
            "comment-character",
            "single-quotes",
            "interpolation-syntax",
            "interpolation-and-comment",
            "trailing-tab",
            "double-quotes",
            "newline",
            "windows-backslashes-comment-and-interpolation",
        ],
    )
    def test_path_default_with_dotenv_syntax_round_trips_through_env_file(
        self, tmp_path: Path, path: Path
    ) -> None:
        """The generated value must survive dotenv parsing, not just direct dict coercion."""

        class Config(DotEnvConfig):
            data_dir: Path = Field(default=path, resolve_path=False)

        example = Config.generate_env_example()
        value_line = next(line for line in example.splitlines() if line.startswith("# DATA_DIR="))
        (tmp_path / ".env").write_text(value_line.removeprefix("# ") + "\n")

        config = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)

        assert config.data_dir == path
        # The generated line itself must supply the value — not the field's
        # identical default: parse the written .env directly.
        assert read_env_files(env_dir=tmp_path, read_environ=False, load_local=False).values[
            "DATA_DIR"
        ] == str(path)

    def test_path_default_with_interpolation_disabled_round_trips_without_escaping(
        self, tmp_path: Path
    ) -> None:
        """Opted-out Path fields omit `${{` escaping so raw-view reload stays literal."""
        path = Path("/tmp/${HOME}/service data")

        class Config(DotEnvConfig):
            data_dir: Path = Field(default=path, resolve_path=False, interpolate=False)

        example = Config.generate_env_example()
        value_line = next(line for line in example.splitlines() if line.startswith("# DATA_DIR="))
        assert "${{HOME}" not in value_line
        assert "${HOME}" in value_line
        (tmp_path / ".env").write_text(value_line.removeprefix("# ") + "\n")

        config = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert config.data_dir == path

    def test_bare_json_dict_default_rendered_as_json(self) -> None:
        class Config(DotEnvConfig):
            raw_config: Json = Field(default={"nested": {"value": 42}})

        example = Config.generate_env_example()
        assert '# RAW_CONFIG={"nested": {"value": 42}}' in example

        config = Config.load_from_dict({"RAW_CONFIG": '{"nested": {"value": 42}}'})
        assert config.raw_config == {"nested": {"value": 42}}


class TestEnumCollectionRendering:
    """Enum members inside collections render as their values so examples parse.

    ``str(Color.RED)`` is ``"Color.RED"``, which fails coercion when the
    example line is uncommented; the member's value round-trips.
    """

    def test_list_enum_default_renders_values_and_round_trips(self) -> None:
        class Config(DotEnvConfig):
            colors: list[Color] = Field(default=[Color.RED, Color.GREEN])

        example = Config.generate_env_example()
        assert "# COLORS=red,green" in example
        assert "Color.RED" not in example

        config = Config.load_from_dict({"COLORS": "red,green"})
        assert config.colors == [Color.RED, Color.GREEN]

    def test_set_enum_default_renders_sorted_values(self) -> None:
        class Config(DotEnvConfig):
            colors: set[Color] = Field(default={Color.GREEN, Color.RED})

        example = Config.generate_env_example()
        assert "# COLORS=green,red" in example

        config = Config.load_from_dict({"COLORS": "red,green"})
        assert config.colors == {Color.RED, Color.GREEN}

    def test_dict_enum_values_render_unwrapped(self) -> None:
        class Config(DotEnvConfig):
            palette: dict[str, Color] = Field(default={"alert": Color.RED, "ok": Color.GREEN})

        example = Config.generate_env_example()
        assert "# PALETTE=alert=red,ok=green" in example

        config = Config.load_from_dict({"PALETTE": "alert=red,ok=green"})
        assert config.palette == {"alert": Color.RED, "ok": Color.GREEN}


class TestDictionaryKeyRendering:
    """``dict`` keys route through the collection item renderer in both modes.

    Rendering a key with a bare ``f"{key}"`` left ``Enum`` keys as
    ``Color.RED`` (unparseable) and printed loose ``BaseDsn``/``SecretStr``
    keys raw (a leaked password / joinable asterisks) in both display and
    dotenv output. Keys now share ``_render_collection_item`` with values.
    """

    def test_enum_key_unwraps_and_round_trips(self) -> None:
        class Config(DotEnvConfig):
            palette: dict[Color, str] = Field(default={Color.RED: "alert", Color.GREEN: "ok"})

        example = Config.generate_env_example()
        assert "# PALETTE=red=alert,green=ok" in example
        assert "Color.RED" not in example
        assert "red=alert,green=ok" in Config.describe(output_format="table", truncate=False)

        loaded = Config.load_from_dict({"PALETTE": "red=alert,green=ok"})
        assert loaded.palette == {Color.RED: "alert", Color.GREEN: "ok"}

    def test_dsn_key_redacts_password_in_both_modes(self) -> None:
        dsn = PostgresDsn("postgresql://u:hunter2@h:5432/d")

        class Config(DotEnvConfig):
            services: dict[object, str] = Field(default={dsn: "primary"})

        example = Config.generate_env_example()
        table = Config.describe(output_format="table", truncate=False)

        for rendered in (table, example):
            assert "hunter2" not in rendered
            assert "postgresql://u:hunter2@h:5432/d" not in rendered
        assert "# SERVICES=postgresql://u:***@h:5432/d=primary" in example
        assert "postgresql://u:***@h:5432/d=primary" in table

    def test_secretstr_key_masks_in_both_modes(self) -> None:
        class Config(DotEnvConfig):
            credentials: dict[object, str] = Field(default={SecretStr("api-token"): "primary"})

        example = Config.generate_env_example()
        table = Config.describe(output_format="table", truncate=False)

        for rendered in (table, example):
            assert "api-token" not in rendered
            assert "**********" not in rendered
            assert "<secret>=primary" in rendered
        assert "# CREDENTIALS=<secret>=primary" in example

    def test_enum_keys_with_sensitive_values_stay_masked_in_both_modes(self) -> None:
        class DsnKey(Enum):
            PRIMARY = PostgresDsn("postgresql://u:hunter2@h:5432/d")

        class SecretKey(Enum):
            PRIMARY = SecretStr("api-token")

        class Config(DotEnvConfig):
            services: dict[object, str] = Field(
                default={DsnKey.PRIMARY: "dsn", SecretKey.PRIMARY: "secret"}
            )

        example = Config.generate_env_example()
        table = Config.describe(output_format="table", truncate=False)

        for rendered in (table, example):
            assert "hunter2" not in rendered
            assert "api-token" not in rendered
            assert "DsnKey.PRIMARY" not in rendered
            assert "SecretKey.PRIMARY" not in rendered
            assert "postgresql://u:***@h:5432/d=dsn" in rendered
            assert "<secret>=secret" in rendered

    def test_scalar_keys_take_the_dotenv_wire_form_and_round_trip(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            ttl_keyed: dict[timedelta, str] = Field(default={timedelta(minutes=30): "half"})
            ident_keyed: dict[UUID, str] = Field(
                default={UUID("12345678-1234-4678-9234-567812345678"): "v4"}
            )

        raw = _write_generated_env_file(tmp_path, Config.generate_env_example())
        assert raw["TTL_KEYED"] == "PT30M=half"
        assert raw["IDENT_KEYED"] == "12345678-1234-4678-9234-567812345678=v4"

        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.ttl_keyed == {timedelta(minutes=30): "half"}
        assert loaded.ident_keyed == {UUID("12345678-1234-4678-9234-567812345678"): "v4"}


class TestDeterministicSetRendering:
    """Set defaults render sorted, so output does not churn with PYTHONHASHSEED."""

    def test_multi_element_set_default_renders_sorted(self) -> None:
        class Config(DotEnvConfig):
            tags: set[str] = Field(default={"zulu", "alpha", "mike"})

        example = Config.generate_env_example()
        assert "# TAGS=alpha,mike,zulu" in example

    def test_multi_element_frozenset_default_renders_sorted(self) -> None:
        class Config(DotEnvConfig):
            tags: frozenset[str] = Field(default=frozenset({"b", "a"}))

        example = Config.generate_env_example()
        assert "# TAGS=a,b" in example
        assert "a,b" in Config.describe()

    def test_set_rendering_identical_across_hash_seeds(self) -> None:
        program = (
            "from dotenvmodel import DotEnvConfig, Field\n"
            "class Config(DotEnvConfig):\n"
            "    tags: set[str] = Field(default={'zulu', 'alpha', 'mike', 'sierra', 'tango'})\n"
            "print(Config.generate_env_example())\n"
        )
        outputs = set()
        for seed in ("0", "12345"):
            result = subprocess.run(
                [sys.executable, "-c", program],
                timeout=60,
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONHASHSEED": seed},
            )
            assert result.returncode == 0, f"child failed:\n{result.stderr}"
            outputs.add(result.stdout)
        assert len(outputs) == 1


class DurationChoice(timedelta, Enum):
    """A ``timedelta`` mixin: mixed-in members are also ``timedelta`` instances."""

    SHORT = (0, 5)
    HALF_HOUR = (0, 1800)


class MomentChoice(datetime, Enum):
    """A ``datetime`` mixin: mixed-in members are also ``datetime`` instances."""

    EPOCH = (1970, 1, 1, 0, 0, 0, 0, UTC)
    RELEASE = (2025, 1, 15, 10, 30, 0, 0, UTC)


class PriceChoice(Enum):
    """A plain ``Enum`` wrapping ``Decimal`` values (its members are not ``Decimal``).

    Not a ``Decimal`` mixin: ``Decimal.__deepcopy__`` is positional-only while
    ``Enum``'s accepts a keyword, which trips a static LSP diagnostic for no
    runtime benefit. Plain enums wrapping scalars must keep the same
    ``str(member.value)`` contract.
    """

    LOW = Decimal("1.50")
    HIGH = Decimal("2.00")


class ServiceConfig(DotEnvConfig):
    """A realistic config combining every delivered rendering slice.

    Owned by ``TestAssembledRoundTrip``: the assembled end-to-end round-trip
    needs one config holding all of the field kinds at once, so it lives at
    module level beside the other shared fixtures.
    """

    env_prefix = "SERVICE_"

    request_timeout: timedelta = Field(default=timedelta(hours=1, minutes=30))
    maintenance_window: datetime = Field(default=datetime(2025, 6, 1, 12, 0, tzinfo=UTC))
    unit_price: Decimal = Field(default=Decimal("19.99"))
    instance_id: UUID = Field(default=UUID("12345678-1234-5678-1234-567812345678"))

    retry_windows: list[timedelta] = Field(default=[timedelta(minutes=30), timedelta(days=1)])
    checkpoints: set[datetime] = Field(
        default={
            datetime(2025, 1, 15, 10, 30, tzinfo=UTC),
            datetime(2026, 1, 15, 10, 30, tzinfo=UTC),
        }
    )
    tolls: tuple[Decimal, ...] = Field(default=(Decimal("0.50"), Decimal("2")))
    quotas: dict[str, Decimal] = Field(default={"cpu": Decimal("4.5"), "mem": Decimal("2")})
    signals: dict[Color, str] = Field(default={Color.RED: "stop"})
    priorities: dict[str, Color] = Field(default={"high": Color.RED})
    fallback: DurationChoice = Field(default=DurationChoice.HALF_HOUR)

    rate_limit: Json[dict] = Field(default={"beta": True})
    note: str | None = Field(default=None)
    tags: list[str] = Field(default_factory=lambda: ["cache", "edge"])

    api_token: str = Field(default="hunter2", sensitive=True)


class TestMixedInEnumRendering:
    """Enums wrapping scalars keep their ``str(member.value)`` wire contract everywhere.

    ``(timedelta, Enum)`` and ``(datetime, Enum)`` members are also instances
    of their scalar base, so a scalar-first renderer would emit the ISO-8601
    wire form. ``_coerce_enum`` matches ``str(member.value)`` (e.g.
    ``"0:00:05"``), never ``"PT5S"`` or ``isoformat()``, so ``Enum``
    precedence must come first for top-level defaults, collection items, and
    ``dict`` keys and values. Plain ``Enum`` classes wrapping ``Decimal``
    values follow the same contract.
    """

    @pytest.mark.parametrize(
        ("choice", "wire"),
        [
            (DurationChoice.SHORT, "0:00:05"),
            (DurationChoice.HALF_HOUR, "0:30:00"),
            (MomentChoice.EPOCH, "1970-01-01 00:00:00+00:00"),
            (PriceChoice.LOW, "1.50"),
        ],
        ids=["timedelta-seconds", "timedelta-half-hour", "datetime", "decimal"],
    )
    def test_top_level_scalar_enum_renders_value_form_and_round_trips(
        self, tmp_path: Path, choice: Enum, wire: str
    ) -> None:
        if isinstance(choice, DurationChoice):

            class DurationConfig(DotEnvConfig):
                selected: DurationChoice = Field(default=choice)

            config_cls = DurationConfig
        elif isinstance(choice, MomentChoice):

            class MomentConfig(DotEnvConfig):
                selected: MomentChoice = Field(default=choice)

            config_cls = MomentConfig
        elif isinstance(choice, PriceChoice):

            class PriceConfig(DotEnvConfig):
                selected: PriceChoice = Field(default=choice)

            config_cls = PriceConfig
        else:
            raise AssertionError("unexpected enum fixture")

        example = config_cls.generate_env_example()
        assert _generated_value(example, "SELECTED") == wire

        assert _write_generated_env_file(tmp_path, example)["SELECTED"] == wire
        loaded = config_cls.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.selected is choice

    def test_scalar_types_rendered_via_enum_value_form_in_collections(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            ttl_choices: list[DurationChoice] = Field(
                default=[DurationChoice.SHORT, DurationChoice.HALF_HOUR]
            )
            moment_choices: list[MomentChoice] = Field(
                default=[MomentChoice.EPOCH, MomentChoice.RELEASE]
            )
            price_choices: list[PriceChoice] = Field(default=[PriceChoice.LOW, PriceChoice.HIGH])
            moment_choice_tuple: tuple[MomentChoice, ...] = Field(
                default=(MomentChoice.EPOCH, MomentChoice.RELEASE)
            )
            price_choice_set: set[PriceChoice] = Field(default={PriceChoice.LOW, PriceChoice.HIGH})

        raw = _write_generated_env_file(tmp_path, Config.generate_env_example())
        assert raw["TTL_CHOICES"] == "0:00:05,0:30:00"
        assert raw["MOMENT_CHOICES"] == ("1970-01-01 00:00:00+00:00,2025-01-15 10:30:00+00:00")
        assert raw["PRICE_CHOICES"] == "1.50,2.00"
        assert raw["MOMENT_CHOICE_TUPLE"] == ("1970-01-01 00:00:00+00:00,2025-01-15 10:30:00+00:00")
        assert raw["PRICE_CHOICE_SET"] == "1.50,2.00"

        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.ttl_choices == [DurationChoice.SHORT, DurationChoice.HALF_HOUR]
        assert loaded.moment_choices == [MomentChoice.EPOCH, MomentChoice.RELEASE]
        assert loaded.price_choices == [PriceChoice.LOW, PriceChoice.HIGH]
        assert loaded.moment_choice_tuple == (MomentChoice.EPOCH, MomentChoice.RELEASE)
        assert loaded.price_choice_set == {PriceChoice.LOW, PriceChoice.HIGH}

    def test_mixed_in_enums_round_trip_as_dict_keys_and_values(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            ttl_keyed: dict[DurationChoice, str] = Field(default={DurationChoice.SHORT: "short"})
            ttl_valued: dict[str, DurationChoice] = Field(default={"short": DurationChoice.SHORT})
            moment_keyed: dict[MomentChoice, str] = Field(default={MomentChoice.EPOCH: "epoch"})
            moment_valued: dict[str, MomentChoice] = Field(default={"epoch": MomentChoice.EPOCH})
            price_keyed: dict[PriceChoice, str] = Field(default={PriceChoice.LOW: "cheap"})
            price_valued: dict[str, PriceChoice] = Field(default={"cheap": PriceChoice.LOW})

        raw = _write_generated_env_file(tmp_path, Config.generate_env_example())
        assert raw["TTL_KEYED"] == "0:00:05=short"
        assert raw["TTL_VALUED"] == "short=0:00:05"
        assert raw["MOMENT_KEYED"] == "1970-01-01 00:00:00+00:00=epoch"
        assert raw["MOMENT_VALUED"] == "epoch=1970-01-01 00:00:00+00:00"
        assert raw["PRICE_KEYED"] == "1.50=cheap"
        assert raw["PRICE_VALUED"] == "cheap=1.50"
        assert "1970-01-01T00:00:00+00:00" not in "".join(raw.values())

        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.ttl_keyed == {DurationChoice.SHORT: "short"}
        assert loaded.ttl_valued == {"short": DurationChoice.SHORT}
        assert loaded.moment_keyed == {MomentChoice.EPOCH: "epoch"}
        assert loaded.moment_valued == {"epoch": MomentChoice.EPOCH}
        assert loaded.price_keyed == {PriceChoice.LOW: "cheap"}
        assert loaded.price_valued == {"cheap": PriceChoice.LOW}

    def test_decimal_mixin_enum_preserves_value_form_in_every_position(self) -> None:
        choice_type = Enum("DecimalMixinChoice", {"LOW": "1.50"}, type=Decimal)
        choice = next(iter(choice_type))
        assert isinstance(choice, Decimal)

        cases = [
            (choice_type, choice, "1.50"),
            (list[choice_type], [choice], "1.50"),
            (dict[choice_type, str], {choice: "low"}, "1.50=low"),
            (dict[str, choice_type], {"low": choice}, "low=1.50"),
        ]
        for field_type, default, wire in cases:
            rendered = format_default(
                Field(default=default), field_type, truncate=False, dotenv=True
            )
            assert rendered == wire
            assert coerce_value("price", rendered, field_type, "PRICE") == default


class TestUnrenderableDefaults:
    """A default that cannot be rendered never crashes generation."""

    def test_json_unserializable_factory_renders_placeholder_in_describe(self, caplog) -> None:
        class Config(DotEnvConfig):
            blob: Json[dict] = Field(default_factory=lambda: {"x": object()})

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            table = Config.describe()  # must not raise

        assert "<<set per environment>>" in table
        assert any(r.levelno == logging.WARNING for r in caplog.records)

    def test_json_unserializable_factory_renders_placeholder_in_env_example(self, caplog) -> None:
        class Config(DotEnvConfig):
            blob: Json[dict] = Field(default_factory=lambda: {"x": object()})

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            example = Config.generate_env_example()  # must not raise

        assert "# BLOB=<<set per environment>>" in example
        assert "# Example: BLOB" not in example
        assert any(r.levelno == logging.WARNING for r in caplog.records)

    def test_render_failure_warning_logs_exception_type_only(self, caplog) -> None:
        """Warnings carry the exception TYPE, never its message (secrets ride in messages)."""

        class Leaky:
            def __repr__(self) -> str:
                raise ValueError("TOP_SECRET_TOKEN")

        class Config(DotEnvConfig):
            blob: object = Field(default=Leaky())

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            example = Config.generate_env_example()

        assert "# BLOB=<<set per environment>>" in example
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "ValueError" in warnings[0].message
        assert all("TOP_SECRET_TOKEN" not in r.message for r in caplog.records)

    def test_raising_factory_warning_logs_exception_type_only(self, caplog) -> None:
        """The factory-raise warning carries the exception TYPE, never its message."""

        def leaky_factory() -> list[str]:
            raise RuntimeError("SECRET_IN_MESSAGE")

        class Config(DotEnvConfig):
            hosts: list[str] = Field(default_factory=leaky_factory)

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            Config.generate_env_example()

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("leaky_factory" in r.message for r in warnings)
        assert any("RuntimeError" in r.message for r in warnings)
        assert all("SECRET_IN_MESSAGE" not in r.message for r in caplog.records)


class TestBoundedDisplay:
    """Truncated display formats bound collection defaults; .env.example stays complete."""

    def test_env_example_complete_for_long_list_default(self) -> None:
        class Config(DotEnvConfig):
            items: list[str] = Field(default=[f"item{i:02d}" for i in range(20)])

        example = Config.generate_env_example()
        assert "item19" in example
        assert "..." not in example


class TestSeparatorAwareExamples:
    """Generic type-based Example lines use the field's separator."""

    def test_empty_list_default_with_custom_separator_gets_separator_example(self) -> None:
        class Config(DotEnvConfig):
            hosts: list[str] = Field(default_factory=list, separator=";")

        example = Config.generate_env_example()
        assert "# Example: HOSTS=value1;value2;value3" in example
        assert "# HOSTS=\n" in example


class TestNoDuplicateExampleLines:
    """The value line already shows a default; no byte-identical Example line."""

    def test_no_example_line_when_value_line_shows_default(self) -> None:
        class Config(DotEnvConfig):
            hosts: list[str] = Field(default=["a", "b"])
            port: int = Field(default=8000)

        example = Config.generate_env_example()
        assert "# HOSTS=a,b" in example
        assert "# PORT=8000" in example
        assert "# Example: HOSTS=" not in example
        assert "# Example: PORT=" not in example


class TestStrDefaultQuoting:
    """Str defaults render unquoted on non-str fields so they round-trip."""

    def test_str_default_on_list_field_renders_unquoted_and_round_trips(self) -> None:
        class Config(DotEnvConfig):
            hosts: list[str] = Field(default="a,b")

        example = Config.generate_env_example()
        assert '# HOSTS="a,b"' not in example
        assert "# HOSTS=a,b" in example

        config = Config.load_from_dict({"HOSTS": "a,b"})
        assert config.hosts == ["a", "b"]

    def test_str_default_on_str_field_stays_quoted(self) -> None:
        class Config(DotEnvConfig):
            name: str = Field(default="a,b")

        example = Config.generate_env_example()
        assert '# NAME="a,b"' in example


class TestValueFidelityExampleRendering:
    """A generated example labels a field whose value is not interpolated."""

    def test_interpolation_opt_out_is_labelled(self) -> None:
        class Config(DotEnvConfig):
            interpolate_values: bool = False
            signing_key: str = Field(default="${BASE}/x")

        example = Config.generate_env_example()
        assert "# Type: str | Constraints: interpolate=False" in example
        assert '# SIGNING_KEY="${BASE}/x"' in example


class TestTimedeltaDefaultEnvExampleRendering:
    """timedelta defaults render as the ISO-8601 durations the parser reads back."""

    @pytest.mark.parametrize(
        ("value", "wire"),
        [
            (timedelta(0), "PT0S"),
            (timedelta.min, "-P999999999D"),
            (timedelta.max, "P999999999DT23H59M59.999999S"),
            (timedelta(microseconds=500_000), "PT0.5S"),
            (timedelta(microseconds=123_450), "PT0.12345S"),
            (timedelta(microseconds=1), "PT0.000001S"),
            (timedelta(seconds=-1), "-PT1S"),
            (timedelta(microseconds=-1), "-PT0.000001S"),
            (timedelta(microseconds=-1_500_000), "-PT1.5S"),
            (timedelta(days=-1, seconds=3600), "-PT23H"),
            (
                timedelta(days=-2, hours=-3, minutes=-4, seconds=-5, microseconds=-6),
                "-P2DT3H4M5.000006S",
            ),
            (timedelta(days=2), "P2D"),
            (timedelta(weeks=2), "P14D"),
            (timedelta(hours=1), "PT1H"),
            (timedelta(seconds=59, microseconds=999_999), "PT59.999999S"),
            (timedelta(days=1, hours=2, minutes=3, seconds=4, microseconds=5), "P1DT2H3M4.000005S"),
        ],
        ids=[
            "zero",
            "minimum",
            "maximum",
            "half-second",
            "trailing-zero-fraction-trimmed",
            "one-microsecond",
            "negative-second",
            "negative-microsecond-carry",
            "negative-fraction",
            "negative-sub-day",
            "negative-multiple-days-with-microseconds",
            "days-only",
            "weeks-rendered-as-days",
            "hours-only",
            "maximum-fraction",
            "mixed-components",
        ],
    )
    def test_default_round_trips_through_env_file(
        self, tmp_path: Path, value: timedelta, wire: str
    ) -> None:
        class Config(DotEnvConfig):
            ttl: timedelta = Field(default=value)

        example = Config.generate_env_example()
        assert _generated_value(example, "TTL") == wire

        assert _write_generated_env_file(tmp_path, example)["TTL"] == wire

        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.ttl == value


class _FoldAwareTz(tzinfo):
    """Deterministic DST-like tzinfo for hermetic fold/offset tests without system tzdata."""

    def utcoffset(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=-4) if dt is None or dt.fold == 0 else timedelta(hours=-5)

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=1) if dt is None or dt.fold == 0 else timedelta(0)

    def tzname(self, dt: datetime | None) -> str:
        return "EDT" if dt is None or dt.fold == 0 else "EST"


class TestDatetimeDefaultEnvExampleRendering:
    """datetime defaults render as ISO-8601 timestamps ``fromisoformat`` reads back."""

    @pytest.mark.parametrize(
        ("value", "wire"),
        [
            (datetime(2025, 1, 15, 10, 30, tzinfo=UTC), "2025-01-15T10:30:00+00:00"),
            (
                datetime(2025, 1, 15, 10, 30, tzinfo=timezone(timedelta(hours=-5))),
                "2025-01-15T10:30:00-05:00",
            ),
            (datetime(2025, 1, 15, 10, 30), "2025-01-15T10:30:00"),  # noqa: DTZ001
            (
                datetime(2025, 1, 15, 10, 30, 0, 123456, tzinfo=UTC),
                "2025-01-15T10:30:00.123456+00:00",
            ),
        ],
        ids=["aware-utc", "fixed-offset", "naive", "microseconds"],
    )
    def test_default_round_trips_through_env_file(
        self, tmp_path: Path, value: datetime, wire: str
    ) -> None:
        class Config(DotEnvConfig):
            moment: datetime = Field(default=value)

        example = Config.generate_env_example()
        assert _generated_value(example, "MOMENT") == wire

        assert _write_generated_env_file(tmp_path, example)["MOMENT"] == wire

        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.moment == value

    def test_dynamic_tzinfo_default_preserves_the_instant_but_not_zone_or_fold(
        self, tmp_path: Path
    ) -> None:
        value = datetime(2025, 11, 2, 1, 30, tzinfo=_FoldAwareTz(), fold=1)

        class Config(DotEnvConfig):
            moment: datetime = Field(default=value)

        raw = _write_generated_env_file(tmp_path, Config.generate_env_example())
        assert raw["MOMENT"] == "2025-11-02T01:30:00-05:00"

        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert value.utcoffset() == timedelta(hours=-5)
        assert loaded.moment.utcoffset() == timedelta(hours=-5)
        assert loaded.moment.astimezone(UTC) == value.astimezone(UTC)
        assert type(loaded.moment.tzinfo) is timezone
        assert loaded.moment.fold == 0


class TestDecimalDefaultEnvExampleRendering:
    """Decimal defaults keep their exact coefficient and exponent in a `.env` file."""

    @pytest.mark.parametrize(
        ("value", "wire"),
        [
            (Decimal("19.99"), "19.99"),
            (Decimal("3.141592653589793238462643383279"), "3.141592653589793238462643383279"),
            (Decimal("-0.00"), "-0.00"),
            (Decimal("1E+3"), "1E+3"),
            (Decimal("Infinity"), "Infinity"),
            (Decimal("-Infinity"), "-Infinity"),
            (Decimal("NaN"), "NaN"),
        ],
        ids=[
            "standard",
            "high-precision",
            "negative-zero",
            "scientific-exponent",
            "infinity",
            "negative-infinity",
            "nan",
        ],
    )
    def test_default_round_trips_through_env_file(
        self, tmp_path: Path, value: Decimal, wire: str
    ) -> None:
        class Config(DotEnvConfig):
            price: Decimal = Field(default=value)

        example = Config.generate_env_example()
        assert _generated_value(example, "PRICE") == wire

        assert _write_generated_env_file(tmp_path, example)["PRICE"] == wire

        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        # as_tuple compares the exact coefficient and exponent (so -0.00 and
        # trailing zeros survive) and is the only comparison that matches NaN.
        assert loaded.price.as_tuple() == value.as_tuple()


class TestUuidDefaultEnvExampleRendering:
    """UUID defaults render as canonical UUID strings that load back identically."""

    @pytest.mark.parametrize(
        ("value", "wire"),
        [
            (
                UUID("12345678-1234-4678-9234-567812345678"),
                "12345678-1234-4678-9234-567812345678",
            ),
            (UUID(int=0), "00000000-0000-0000-0000-000000000000"),
            (UUID(int=2**128 - 1), "ffffffff-ffff-ffff-ffff-ffffffffffff"),
        ],
        ids=["version-4", "nil", "max"],
    )
    def test_default_round_trips_through_env_file(
        self, tmp_path: Path, value: UUID, wire: str
    ) -> None:
        class Config(DotEnvConfig):
            ident: UUID = Field(default=value)

        example = Config.generate_env_example()
        assert _generated_value(example, "IDENT") == wire

        assert _write_generated_env_file(tmp_path, example)["IDENT"] == wire

        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.ident.int == value.int


class TestScalarCollectionEnvExampleRendering:
    """Scalar collection items take their `.env` wire form so examples parse back.

    ``_render_collection_item`` applies the same scalar codec as top-level
    defaults to ``list``, ``set``, homogeneous ``tuple``, and ``dict`` keys and
    values. Each test writes the generated lines to a real `.env` file and
    asserts both the raw text (``read_env_files``) and the loaded typed value.
    """

    def test_timedelta_collections_round_trip_through_env_file(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            ttl_list: list[timedelta] = Field(
                default=[timedelta(minutes=30), timedelta.max, timedelta.min]
            )
            ttl_set: set[timedelta] = Field(default={timedelta(days=1), timedelta(seconds=5)})
            ttl_tuple: tuple[timedelta, ...] = Field(
                default=(timedelta(0), timedelta(microseconds=500_000))
            )
            ttl_keyed: dict[timedelta, str] = Field(default={timedelta(hours=1): "hour"})
            ttl_valued: dict[str, timedelta] = Field(default={"hour": timedelta(hours=1)})

        raw = _write_generated_env_file(tmp_path, Config.generate_env_example())
        assert raw["TTL_LIST"] == "PT30M,P999999999DT23H59M59.999999S,-P999999999D"
        assert raw["TTL_SET"] == "P1D,PT5S"
        assert raw["TTL_TUPLE"] == "PT0S,PT0.5S"
        assert raw["TTL_KEYED"] == "PT1H=hour"
        assert raw["TTL_VALUED"] == "hour=PT1H"

        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.ttl_list == [timedelta(minutes=30), timedelta.max, timedelta.min]
        assert loaded.ttl_set == {timedelta(days=1), timedelta(seconds=5)}
        assert loaded.ttl_tuple == (timedelta(0), timedelta(microseconds=500_000))
        assert loaded.ttl_keyed == {timedelta(hours=1): "hour"}
        assert loaded.ttl_valued == {"hour": timedelta(hours=1)}

    def test_datetime_collections_round_trip_through_env_file(self, tmp_path: Path) -> None:
        aware = datetime(2025, 1, 15, 10, 30, tzinfo=UTC)
        offset = datetime(2025, 1, 15, 10, 30, tzinfo=timezone(timedelta(hours=-5)))
        naive = datetime(2025, 1, 15, 10, 30)  # noqa: DTZ001

        class Config(DotEnvConfig):
            moments: list[datetime] = Field(default=[aware, offset, naive])
            moment_set: set[datetime] = Field(default={aware, offset})
            moment_tuple: tuple[datetime, ...] = Field(default=(aware, naive))
            moment_keyed: dict[datetime, str] = Field(default={aware: "utc"})
            moment_valued: dict[str, datetime] = Field(default={"utc": aware})

        raw = _write_generated_env_file(tmp_path, Config.generate_env_example())
        assert raw["MOMENTS"] == (
            "2025-01-15T10:30:00+00:00,2025-01-15T10:30:00-05:00,2025-01-15T10:30:00"
        )
        assert raw["MOMENT_SET"] == "2025-01-15T10:30:00+00:00,2025-01-15T10:30:00-05:00"
        assert raw["MOMENT_TUPLE"] == "2025-01-15T10:30:00+00:00,2025-01-15T10:30:00"
        assert raw["MOMENT_KEYED"] == "2025-01-15T10:30:00+00:00=utc"
        assert raw["MOMENT_VALUED"] == "utc=2025-01-15T10:30:00+00:00"

        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.moments == [aware, offset, naive]
        assert loaded.moment_set == {aware, offset}
        assert loaded.moment_tuple == (aware, naive)
        assert loaded.moment_keyed == {aware: "utc"}
        assert loaded.moment_valued == {"utc": aware}

    def test_decimal_collections_round_trip_through_env_file(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            prices: list[Decimal] = Field(
                default=[Decimal("19.99"), Decimal("-0.00"), Decimal("1E+3")]
            )
            price_set: set[Decimal] = Field(default={Decimal("Infinity"), Decimal("-1.5")})
            price_tuple: tuple[Decimal, ...] = Field(
                default=(Decimal("3.141592653589793238462643383279"),)
            )
            price_keyed: dict[Decimal, str] = Field(default={Decimal("1E+3"): "kilo"})
            price_valued: dict[str, Decimal] = Field(default={"kilo": Decimal("-0.00")})

        raw = _write_generated_env_file(tmp_path, Config.generate_env_example())
        assert raw["PRICES"] == "19.99,-0.00,1E+3"
        assert raw["PRICE_SET"] == "-1.5,Infinity"
        assert raw["PRICE_TUPLE"] == "3.141592653589793238462643383279"
        assert raw["PRICE_KEYED"] == "1E+3=kilo"
        assert raw["PRICE_VALUED"] == "kilo=-0.00"

        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert [price.as_tuple() for price in loaded.prices] == [
            Decimal("19.99").as_tuple(),
            Decimal("-0.00").as_tuple(),
            Decimal("1E+3").as_tuple(),
        ]
        assert loaded.price_set == {Decimal("Infinity"), Decimal("-1.5")}
        assert (
            loaded.price_tuple[0].as_tuple()
            == Decimal("3.141592653589793238462643383279").as_tuple()
        )
        assert next(iter(loaded.price_keyed)).as_tuple() == Decimal("1E+3").as_tuple()
        assert loaded.price_keyed == {Decimal("1E+3"): "kilo"}
        assert loaded.price_valued["kilo"].as_tuple() == Decimal("-0.00").as_tuple()

    def test_uuid_collections_round_trip_through_env_file(self, tmp_path: Path) -> None:
        v4 = UUID("12345678-1234-4678-9234-567812345678")
        nil = UUID(int=0)
        max_uuid = UUID(int=2**128 - 1)

        class Config(DotEnvConfig):
            ids: list[UUID] = Field(default=[v4, nil, max_uuid])
            id_set: set[UUID] = Field(default={nil, max_uuid})
            id_tuple: tuple[UUID, ...] = Field(default=(v4, nil))
            id_keyed: dict[UUID, str] = Field(default={nil: "nil"})
            id_valued: dict[str, UUID] = Field(default={"nil": nil})

        raw = _write_generated_env_file(tmp_path, Config.generate_env_example())
        assert raw["IDS"] == (
            "12345678-1234-4678-9234-567812345678,00000000-0000-0000-0000-000000000000,"
            "ffffffff-ffff-ffff-ffff-ffffffffffff"
        )
        assert raw["ID_SET"] == (
            "00000000-0000-0000-0000-000000000000,ffffffff-ffff-ffff-ffff-ffffffffffff"
        )
        assert raw["ID_TUPLE"] == (
            "12345678-1234-4678-9234-567812345678,00000000-0000-0000-0000-000000000000"
        )
        assert raw["ID_KEYED"] == "00000000-0000-0000-0000-000000000000=nil"
        assert raw["ID_VALUED"] == "nil=00000000-0000-0000-0000-000000000000"

        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert [ident.int for ident in loaded.ids] == [v4.int, nil.int, max_uuid.int]
        assert {ident.int for ident in loaded.id_set} == {nil.int, max_uuid.int}
        assert tuple(ident.int for ident in loaded.id_tuple) == (v4.int, nil.int)
        assert {ident.int: value for ident, value in loaded.id_keyed.items()} == {nil.int: "nil"}
        assert loaded.id_valued == {"nil": nil}


class TestScalarCollectionDisplayParity:
    """Display rendering of scalar collections keeps ``str()``/``repr()`` forms."""

    def test_table_does_not_emit_wire_forms_for_collection_items(self) -> None:
        class Config(DotEnvConfig):
            ttl: list[timedelta] = Field(default=[timedelta(minutes=30)])
            moments: tuple[datetime, ...] = Field(
                default=(datetime(2025, 1, 15, 10, 30, tzinfo=UTC),)
            )

        table = Config.describe(output_format="table", truncate=False)

        assert "0:30:00" in table
        assert "2025-01-15 10:30:00+00:00" in table
        assert "PT30M" not in table
        assert "2025-01-15T10:30:00+00:00" not in table

    def test_format_default_without_dotenv_keeps_collection_display_rendering(self) -> None:
        class Config(DotEnvConfig):
            ttl: list[timedelta] = Field(default=[timedelta(minutes=30)])
            moment: dict[str, datetime] = Field(
                default={"start": datetime(2025, 1, 15, 10, 30, tzinfo=UTC)}
            )

        ttl_type, ttl_info = Config.get_fields()["ttl"]
        moment_type, moment_info = Config.get_fields()["moment"]

        assert format_default(ttl_info, ttl_type, truncate=False, dotenv=False) == "0:30:00"
        assert (
            format_default(moment_info, moment_type, truncate=False, dotenv=False)
            == "start=2025-01-15 10:30:00+00:00"
        )


class TestScalarDisplayParity:
    """.env.example uses the wire form; display formats keep their 1.x rendering."""

    def test_env_example_uses_wire_form(self) -> None:
        example = _ScalarDefaults.generate_env_example()

        assert _generated_value(example, "TTL") == "PT1H"
        assert _generated_value(example, "MOMENT") == "2025-01-15T10:30:00+00:00"
        assert _generated_value(example, "PRICE") == "19.99"
        assert _generated_value(example, "IDENT") == "12345678-1234-5678-1234-567812345678"
        for display in _DISPLAY_DEFAULTS.values():
            assert display not in example

    def test_table_keeps_display_rendering(self) -> None:
        table = _ScalarDefaults.describe(output_format="table", truncate=False)
        for display in _DISPLAY_DEFAULTS.values():
            assert display in table

    def test_markdown_keeps_display_rendering(self) -> None:
        markdown = _ScalarDefaults.describe(output_format="markdown", truncate=False)
        for display in _DISPLAY_DEFAULTS.values():
            assert f"`{display}`" in markdown

    def test_html_keeps_display_rendering(self) -> None:
        html = _ScalarDefaults.describe(output_format="html", truncate=False)
        for display in _DISPLAY_DEFAULTS.values():
            assert display in html

    def test_json_keeps_display_rendering(self) -> None:
        data = json.loads(_ScalarDefaults.describe(output_format="json", truncate=False))
        defaults = {field["field_name"]: field["default"] for field in data["fields"]}
        assert defaults == _DISPLAY_DEFAULTS

    def test_format_default_without_dotenv_keeps_display_rendering(self) -> None:
        for name, display in _DISPLAY_DEFAULTS.items():
            field_type, field_info = _ScalarDefaults.get_fields()[name]
            assert format_default(field_info, field_type, truncate=False, dotenv=False) == display


class TestJsonScalarExclusion:
    """A Json[...] scalar default never renders as a bare number."""

    def test_json_decimal_default_is_not_a_bare_number(self) -> None:
        class Config(DotEnvConfig):
            price: Json[Decimal] = Field(default=Decimal("19.99"))

        value = _generated_value(Config.generate_env_example(), "PRICE")

        # A bare "19.99" would be read back as a float, silently losing the
        # Decimal the annotation promised.
        assert value != "19.99"
        with pytest.raises(json.JSONDecodeError):
            json.loads(value)


class TestScalarDefaultGuards:
    """Optional, str, factory, sensitive, truncation and never-crash guards."""

    def test_optional_scalar_defaults_render_wire_form_and_empty(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            ttl: timedelta | None = Field(default=timedelta(minutes=30))
            moment: datetime | None = Field(default=None)

        example = Config.generate_env_example()
        assert _generated_value(example, "TTL") == "PT30M"
        assert "# MOMENT=\n" in example

        raw_values = _write_generated_env_file(tmp_path, example)
        assert raw_values["TTL"] == "PT30M"
        assert raw_values["MOMENT"] == ""

        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.ttl == timedelta(minutes=30)
        assert loaded.moment is None

    def test_str_default_on_scalar_field_renders_unquoted(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            ttl: timedelta = Field(default="PT5M")

        example = Config.generate_env_example()
        assert _generated_value(example, "TTL") == "PT5M"

        assert _write_generated_env_file(tmp_path, example)["TTL"] == "PT5M"

        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.ttl == timedelta(minutes=5)

    def test_deterministic_factory_renders_wire_form(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            ttl: timedelta = Field(default_factory=lambda: timedelta(hours=2))
            moment: datetime = Field(default_factory=lambda: datetime(2025, 6, 1, tzinfo=UTC))

        example = Config.generate_env_example()
        assert _generated_value(example, "TTL") == "PT2H"
        assert _generated_value(example, "MOMENT") == "2025-06-01T00:00:00+00:00"

        assert _write_generated_env_file(tmp_path, example)["TTL"] == "PT2H"

        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.ttl == timedelta(hours=2)

    def test_nondeterministic_factory_renders_parseable_value(self) -> None:
        class Config(DotEnvConfig):
            started: datetime = Field(default_factory=lambda: datetime.now(UTC))

        value = _generated_value(Config.generate_env_example(), "STARTED")

        parsed = datetime.fromisoformat(value)
        assert parsed.utcoffset() == timedelta(0)
        assert Config.load_from_dict({"STARTED": value}).started == parsed

    def test_sensitive_zero_scalar_defaults_stay_masked(self) -> None:
        class Config(DotEnvConfig):
            ttl: timedelta = Field(default=timedelta(0), sensitive=True)
            price: Decimal = Field(default=Decimal("0"), sensitive=True)
            ident: UUID = Field(default=UUID(int=0), sensitive=True)

        example = Config.generate_env_example()

        assert "# TTL=your_secret_here" in example
        assert "# PRICE=your_secret_here" in example
        assert "# IDENT=your_secret_here" in example
        assert "PT0S" not in example
        assert "00000000-0000-0000-0000-000000000000" not in example

    def test_forced_truncation_bounds_the_wire_form(self) -> None:
        class Config(DotEnvConfig):
            ttl: timedelta = Field(default=timedelta.max)

        full = _generated_value(Config.describe(output_format="dotenv"), "TTL")
        assert full == "P999999999DT23H59M59.999999S"

        truncated = _generated_value(Config.describe(output_format="dotenv", truncate=True), "TTL")

        # Forcing truncation on dotenv output knowingly yields an incomplete
        # example; the wire form must still be bounded like every other default.
        assert truncated.endswith("...")
        assert full.startswith(truncated.removesuffix("..."))
        assert len(truncated) < len(full)

    def test_date_default_renders_iso_date_and_round_trips(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            released: date = Field(default=date(2025, 1, 15))

        example = Config.generate_env_example()
        assert _generated_value(example, "RELEASED") == "2025-01-15"
        assert _write_generated_env_file(tmp_path, example)["RELEASED"] == "2025-01-15"

        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.released == date(2025, 1, 15)

    def test_date_collection_default_renders_iso_dates(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            releases: list[date] = Field(default=[date(2025, 1, 15), date(2025, 2, 28)])

        example = Config.generate_env_example()
        assert _generated_value(example, "RELEASES") == "2025-01-15,2025-02-28"

        assert _write_generated_env_file(tmp_path, example)["RELEASES"] == "2025-01-15,2025-02-28"
        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.releases == [date(2025, 1, 15), date(2025, 2, 28)]

    def test_scalar_render_failure_uses_placeholder(self, caplog) -> None:
        class BrokenDecimal(Decimal):
            def __str__(self) -> str:
                raise ValueError("SECRET_IN_MESSAGE")

        class Config(DotEnvConfig):
            price: BrokenDecimal = Field(default=BrokenDecimal("19.99"))

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            example = Config.generate_env_example()

        assert "# PRICE=<<set per environment>>" in example
        assert any("ValueError" in record.message for record in caplog.records)
        assert all("SECRET_IN_MESSAGE" not in record.message for record in caplog.records)


class TestClassVarExclusion:
    """`ClassVar` class state is not an environment variable to document."""

    def test_classvar_is_not_rendered(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            VERSION: ClassVar[str] = "1.0"
            port: int = Field(default=8000)

        example = Config.generate_env_example()

        assert "VERSION" not in example
        assert "APP_PORT" in example


class TestAssembledRoundTrip:
    """One realistic config combining every slice, end to end.

    Top-level scalars, scalar/Enum collections (including ``dict`` keys and
    values), ``Optional``, a mixed-in ``Enum``, ``Json``, a
    ``default_factory``, and a sensitive field together go through
    ``generate_env_example()`` -> a real `.env` file -> ``Config.load()`` and
    reload to the exact typed configuration, while the display formats keep
    the 1.x rendering.
    """

    SECRET_PLACEHOLDER = "your_secret_here"

    # The raw `.env` wire value of every uncommentable generated line. The
    # sensitive field's placeholder is the one line that stays commented.
    _WIRE_VALUES: ClassVar[dict[str, str]] = {
        "SERVICE_REQUEST_TIMEOUT": "PT1H30M",
        "SERVICE_MAINTENANCE_WINDOW": "2025-06-01T12:00:00+00:00",
        "SERVICE_UNIT_PRICE": "19.99",
        "SERVICE_INSTANCE_ID": "12345678-1234-5678-1234-567812345678",
        "SERVICE_RETRY_WINDOWS": "PT30M,P1D",
        "SERVICE_CHECKPOINTS": "2025-01-15T10:30:00+00:00,2026-01-15T10:30:00+00:00",
        "SERVICE_TOLLS": "0.50,2",
        "SERVICE_QUOTAS": "cpu=4.5,mem=2",
        "SERVICE_SIGNALS": "red=stop",
        "SERVICE_PRIORITIES": "high=red",
        "SERVICE_FALLBACK": "0:30:00",
        "SERVICE_RATE_LIMIT": '{"beta": true}',
        "SERVICE_NOTE": "",
        "SERVICE_TAGS": "cache,edge",
    }

    def test_example_round_trips_through_a_real_env_file(self, tmp_path: Path) -> None:
        example = ServiceConfig.generate_env_example()

        # The masked default is the only line left commented.
        assert f"# SERVICE_API_TOKEN={self.SECRET_PLACEHOLDER}" in example
        raw_values = _write_generated_env_file(
            tmp_path, example, skip_values=frozenset({self.SECRET_PLACEHOLDER})
        )
        assert raw_values == self._WIRE_VALUES

        loaded = ServiceConfig.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert loaded.request_timeout == timedelta(hours=1, minutes=30)
        assert loaded.maintenance_window == datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
        assert loaded.unit_price == Decimal("19.99")
        assert loaded.instance_id == UUID("12345678-1234-5678-1234-567812345678")
        assert loaded.retry_windows == [timedelta(minutes=30), timedelta(days=1)]
        assert loaded.checkpoints == {
            datetime(2025, 1, 15, 10, 30, tzinfo=UTC),
            datetime(2026, 1, 15, 10, 30, tzinfo=UTC),
        }
        assert loaded.tolls == (Decimal("0.50"), Decimal("2"))
        assert loaded.quotas == {"cpu": Decimal("4.5"), "mem": Decimal("2")}
        assert loaded.signals == {Color.RED: "stop"}
        assert loaded.priorities == {"high": Color.RED}
        assert loaded.fallback == DurationChoice.HALF_HOUR
        assert loaded.rate_limit == {"beta": True}
        assert loaded.note is None
        assert loaded.tags == ["cache", "edge"]
        # Never uncommented: the sensitive field kept its own default.
        assert loaded.api_token == "hunter2"

    @pytest.mark.parametrize("output_format", ["table", "markdown", "html", "json"])
    def test_display_formats_keep_the_1x_rendering(
        self, output_format: Literal["table", "markdown", "html", "json"]
    ) -> None:
        output = ServiceConfig.describe(output_format=output_format, truncate=False)

        assert "1:30:00" in output
        assert "Decimal('19.99')" in output
        assert "PT1H30M" not in output


class TestMultiAliasExampleRendering:
    """A field's primary name is the emitted variable; fallbacks are documented."""

    def test_fallback_aliases_are_named_in_the_type_comment(self) -> None:
        class Config(DotEnvConfig):
            api_key: str = Field(default="", alias=["NEW_API_KEY", "OLD_API_KEY", "LEGACY_API_KEY"])

        lines = Config.generate_env_example().splitlines()

        assert "# Type: str | Constraints: fallback_aliases=OLD_API_KEY, LEGACY_API_KEY" in lines
        assert any(line.startswith("# NEW_API_KEY=") for line in lines)
        assert not any(line.startswith("OLD_API_KEY=") for line in lines)

    def test_single_alias_emits_no_fallback_comment(self) -> None:
        class Config(DotEnvConfig):
            api_key: str = Field(default="", alias="DATABASE_URL")

        output = Config.generate_env_example()

        assert "fallback_aliases" not in output
        assert any(line.startswith("# DATABASE_URL=") for line in output.splitlines())


class TestOptionalNestedExampleRendering:
    """An optional section renders its real leaves, and one uncomment activates it."""

    def test_optional_section_leaves_are_rendered_with_their_defaults(self) -> None:
        class Section(DotEnvConfig):
            env_prefix = "APP_SECTION_"
            port: int = Field(default=10)
            label: str = Field(default="section-label")

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            section: Section | None = Field(default=None)

        example = Config.generate_env_example()

        assert _generated_value(example, "APP_SECTION_PORT") == "10"
        assert _generated_value(example, "APP_SECTION_LABEL") == '"section-label"'
        # The section's own env var is never read, so it is not rendered as one.
        assert not any(line.startswith("# APP_SECTION=") for line in example.splitlines())

    def test_generated_leaves_round_trip_into_an_active_section(self, tmp_path: Path) -> None:
        class Section(DotEnvConfig):
            env_prefix = "APP_SECTION_"
            port: int = Field(default=10)
            label: str = Field(default="section-label")

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            section: Section | None = Field(default=None)

        assert Config.load(env_dir=tmp_path, read_environ=False, load_local=False).section is None

        _write_generated_env_file(tmp_path, Config.generate_env_example())
        loaded = Config.load(env_dir=tmp_path, read_environ=False, load_local=False)

        assert loaded.section is not None
        assert loaded.section.port == 10
        assert loaded.section.label == "section-label"


class _TierSection(DotEnvConfig):
    env_prefix = "APP_TIER_"
    tier: Literal["Dev", "Prod"] = Field(
        default="dev",
        alias=["APP_TIER_NEW", "APP_TIER_OLD"],
        case_sensitive=False,
    )
    token: SecretStr = Field(
        default=SecretStr("unset"), alias=["APP_TIER_NEW_TOKEN", "APP_TIER_OLD_TOKEN"]
    )


class _MetricsSection(DotEnvConfig):
    env_prefix = "APP_METRICS_"
    launch: date = Field(default=date(2025, 6, 1), ge=date(2020, 1, 1), le=date(2030, 1, 1))
    ratio: float = Field(default=0.5, ge=0.0, le=1.0)


class FeatureRoundTripApp(DotEnvConfig):
    """A root combining every assembled field feature for the `.env.example`
    round trip."""

    env_prefix = "APP_"
    allow_non_finite = False
    service: _TierSection | None = Field(default=None)
    metrics: _MetricsSection = Field(default_factory=_MetricsSection)


class TestAssembledTypeFeaturesRoundTrip:
    """The generated `.env.example` of the fully assembled feature
    combination is a loadable `.env`: uncommenting any optional section's leaf
    activates it, every wire value re-coerces to its typed default, and a
    reload through a fallback alias re-canonicalizes."""

    def test_example_renders_every_feature_in_wire_form(self) -> None:
        example = FeatureRoundTripApp.generate_env_example()

        assert _generated_value(example, "APP_TIER_NEW") == '"dev"'
        assert _generated_value(example, "APP_METRICS_LAUNCH") == "2025-06-01"
        assert _generated_value(example, "APP_METRICS_RATIO") == "0.5"
        # The sensitive default stays a commented placeholder...
        assert "# APP_TIER_NEW_TOKEN=your_secret_here" in example
        # ...and the feature markers reach the type comments.
        assert (
            "# Type: Literal[Dev, Prod] | Constraints: case_insensitive, "
            "fallback_aliases=APP_TIER_OLD" in example
        )
        assert "# Type: date | Constraints: ge=2020-01-01, le=2030-01-01" in example
        assert "# Type: float | Constraints: ge=0.0, le=1.0, finite" in example

    def test_uncommented_example_activates_the_optional_section_and_round_trips(
        self, tmp_path: Path
    ) -> None:
        example = FeatureRoundTripApp.generate_env_example()
        _write_generated_env_file(tmp_path, example, skip_values=frozenset({"your_secret_here"}))

        loaded = FeatureRoundTripApp.load(env_dir=tmp_path, read_environ=False, load_local=False)

        assert loaded.service is not None
        # The declared default "dev" canonicalizes to the declared member
        # spelling once it round-trips through the wire.
        assert loaded.service.tier == "Dev"
        assert loaded.service.token.get_secret_value() == "unset"
        assert loaded.metrics.launch == date(2025, 6, 1)
        assert loaded.metrics.ratio == 0.5

    def test_reload_through_a_fallback_alias_re_canonicalizes(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text(
            "APP_TIER_OLD=prod\nAPP_METRICS_LAUNCH=2026-03-01\nAPP_METRICS_RATIO=0.75\n"
        )

        config = FeatureRoundTripApp.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert config.service is not None
        assert config.service.tier == "Prod"

        (tmp_path / ".env").write_text(
            "APP_TIER_NEW=DEV\nAPP_METRICS_LAUNCH=2026-03-01\nAPP_METRICS_RATIO=0.75\n"
        )
        config.reload()

        assert config.service is not None
        assert config.service.tier == "Dev"
        assert config.metrics.launch == date(2026, 3, 1)

    def test_a_metrics_only_env_file_leaves_the_optional_section_inactive(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".env").write_text("APP_METRICS_LAUNCH=2026-03-01\nAPP_METRICS_RATIO=0.75\n")

        config = FeatureRoundTripApp.load(env_dir=tmp_path, read_environ=False, load_local=False)

        assert config.service is None
        assert config.metrics.launch == date(2026, 3, 1)


class TestAuthorDeclaredExampleRendering:
    """`Field(example=...)` drives the public placeholder in .env.example."""

    def test_required_field_example_is_a_comment_and_never_prefills_the_value(self) -> None:
        class Config(DotEnvConfig):
            api_url: str = Field(example="https://api.example.com")

        example = Config.generate_env_example()

        assert "# Example: API_URL=https://api.example.com" in example
        assert "\nAPI_URL=\n" in example
        assert "\nAPI_URL=https://api.example.com" not in example

    def test_required_field_example_replaces_the_type_based_hint(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(example="9000")

        example = Config.generate_env_example()

        assert "# Example: PORT=9000" in example
        assert "# Example: PORT=8000" not in example
        assert "\nPORT=\n" in example

    def test_defaulted_field_shows_the_example_above_its_commented_default(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8000, example="9000")

        example = Config.generate_env_example()
        lines = example.splitlines()

        assert lines.index("# Example: PORT=9000") < lines.index("# PORT=8000")

    def test_declared_example_replaces_the_masked_secret_placeholder(self) -> None:
        class Config(DotEnvConfig):
            api_key: SecretStr = Field(default=SecretStr("real-secret"), example="sk-placeholder")

        example = Config.generate_env_example()

        assert "# API_KEY=sk-placeholder" in example
        assert "real-secret" not in example
        assert "your_secret_here" not in example
        assert "# Example: API_KEY" not in example

    def test_flagged_sensitive_field_uses_the_declared_example(self) -> None:
        class Config(DotEnvConfig):
            token: str = Field(default="real-secret", sensitive=True, example="placeholder")

        example = Config.generate_env_example()

        assert "# TOKEN=placeholder" in example
        assert "real-secret" not in example

    def test_omitting_the_example_keeps_the_existing_masking(self) -> None:
        class Config(DotEnvConfig):
            declared: SecretStr = Field(default=SecretStr("d"), example="placeholder")
            undeclared: SecretStr = Field(default=SecretStr("u"))

        example = Config.generate_env_example()

        assert "# DECLARED=placeholder" in example
        assert "# UNDECLARED=your_secret_here" in example

    def test_empty_example_renders_an_empty_placeholder(self) -> None:
        class Config(DotEnvConfig):
            blank: str = Field(default="", example="")
            secret: SecretStr = Field(default=SecretStr("real-secret"), example="")

        lines = Config.generate_env_example().splitlines()

        assert "# Example: BLANK=" in lines
        assert '# BLANK=""' in lines
        assert "# SECRET=" in lines
        assert not any("your_secret_here" in line for line in lines)

    def test_example_text_stays_on_its_comment_line(self) -> None:
        class Config(DotEnvConfig):
            note: str = Field(default="x", example="a b=c # not a comment")

        lines = Config.generate_env_example().splitlines()

        assert "# Example: NOTE=a b=c # not a comment" in lines
        assert not any(line.startswith("NOTE=") for line in lines)

    def test_multiline_description_prefixes_every_line_and_never_injects_assignments(self) -> None:
        import io

        from dotenv import dotenv_values

        class Config(DotEnvConfig):
            port: int = Field(
                default=8000,
                description="Server port\nDB_PASSWORD=from-description\r\n\r\nAPI_KEY=injected",
            )

        example = Config.generate_env_example(line_ending="\n")

        non_empty_lines = [line for line in example.splitlines() if line]
        assert all(line.startswith("#") for line in non_empty_lines)
        assert "# Server port" in non_empty_lines
        assert "# DB_PASSWORD=from-description" in non_empty_lines
        assert "#" in non_empty_lines
        assert "# API_KEY=injected" in non_empty_lines
        assert dotenv_values(stream=io.StringIO(example)) == {}

    def test_multiline_default_and_type_constraints_prefix_every_line_without_injection(
        self,
    ) -> None:
        import io

        from dotenv import dotenv_values

        class Config(DotEnvConfig):
            banner: str = Field(default="line1\nAPP_PWNED=1")
            mode: Literal["ok", "line1\nLIT_PWNED=1"] = Field(
                default="ok",
                regex="line1\nREGEX_PWNED=1",
            )

        example = Config.generate_env_example(line_ending="\n")

        non_empty_lines = [line for line in example.splitlines() if line]
        assert all(line.startswith("#") for line in non_empty_lines)
        assert '# BANNER="line1' in non_empty_lines
        assert '# APP_PWNED=1"' in non_empty_lines
        assert any("LIT_PWNED=1" in line and line.startswith("# ") for line in non_empty_lines)
        assert any("REGEX_PWNED=1" in line and line.startswith("# ") for line in non_empty_lines)
        assert dotenv_values(stream=io.StringIO(example)) == {}

    def test_include_examples_false_suppresses_the_declared_hint_line(self) -> None:
        class Config(DotEnvConfig):
            api_url: str = Field(example="https://api.example.com")

        rendered = Config.generate_env_example(line_ending="\n", include_examples=False)

        assert "# Example: API_URL" not in rendered
        assert "\nAPI_URL=\n" in rendered

    def test_generate_env_example_matches_the_dotenv_describe_format(self) -> None:
        class Config(DotEnvConfig):
            api_url: str = Field(example="https://api.example.com")
            token: SecretStr = Field(default=SecretStr("s"), example="placeholder")

        assert Config.generate_env_example() == Config.describe(output_format="dotenv")


class _RequiredAndOptional(DotEnvConfig):
    env_prefix = "APP_"
    api_key: str = Field(description="API key")
    api_url: str = Field(description="API URL", example="https://api.example.com")
    port: int = Field(default=8000, ge=1, le=65535)


class _NestedOidc(DotEnvConfig):
    env_prefix = "APP_OIDC_"
    issuer: str = Field(default="")
    session_max_age: int = Field(default=3600, ge=1)


class _NestedApp(DotEnvConfig):
    env_prefix = "APP_"
    port: int = Field(default=8000)
    oidc: _NestedOidc = Field(default_factory=_NestedOidc)


class _Billing(DotEnvConfig):
    env_prefix = "BILLING_"
    public_key: str = Field(description="Billing public key")


type _RecursiveAlias = list[_RecursiveAlias]


class TestEnvExampleFormattingControls:
    """The generate-only formatting controls: ``comment_required``,
    ``include_header``, ``include_descriptions``, ``include_examples``,
    ``include_validators``, ``group_by_section``, and ``line_ending``.
    """

    def test_comment_required_only_comments_the_required_value_lines(self) -> None:
        output = _RequiredAndOptional.generate_env_example(line_ending="\n")
        commented = _RequiredAndOptional.generate_env_example(
            line_ending="\n", comment_required=True
        )

        assert "\nAPP_API_KEY=\n" in output
        assert "\n# APP_API_KEY=\n" in commented
        assert "\nAPP_API_KEY=\n" not in commented
        # Every other line - defaults, examples, descriptions - is untouched.
        uncommented = commented.replace("# APP_API_KEY=", "APP_API_KEY=").replace(
            "# APP_API_URL=", "APP_API_URL="
        )
        assert uncommented == output

    def test_include_header_false_omits_every_header_variant(self) -> None:
        class MixedPrefix(DotEnvConfig):
            env_prefix = "APP_"
            local: str = Field(default="x", alias="OTHER_VAR")

        assert _RequiredAndOptional.generate_env_example(line_ending="\n").startswith(
            "# Configuration for _RequiredAndOptional\n# All variables prefixed with: APP_"
        )
        assert MixedPrefix.generate_env_example(line_ending="\n").startswith(
            "# Configuration for MixedPrefix\n# Top-level env_prefix: APP_"
        )

        for config_cls in (_RequiredAndOptional, MixedPrefix):
            output = config_cls.generate_env_example(line_ending="\n", include_header=False)
            assert not output.startswith("# Configuration for")
            assert "# All variables prefixed with" not in output
            assert "# Top-level env_prefix" not in output
            assert output.startswith(("# Type:", "# API key"))

    def test_include_validators_false_hides_hook_names_but_keeps_constraints(self) -> None:
        def positive(value: object, ctx: object) -> object:
            return value

        class Config(DotEnvConfig):
            port: int = Field(default=8000, ge=1, validator=positive)  # type: ignore[arg-type]

        documented = Config.generate_env_example(line_ending="\n")
        hidden = Config.generate_env_example(line_ending="\n", include_validators=False)

        assert "validator=positive" in documented
        assert "validator=" not in hidden
        assert "ge=1" in hidden

    def test_include_descriptions_false_omits_descriptions_but_keeps_type_and_value_lines(
        self,
    ) -> None:
        documented = _RequiredAndOptional.generate_env_example(line_ending="\n")
        bare = _RequiredAndOptional.generate_env_example(
            line_ending="\n", include_descriptions=False
        )

        assert "# API key" in documented
        assert "# API URL" in documented
        assert "# API key" not in bare
        assert "# API URL" not in bare
        # Type/constraint comments, example hints, and value lines all stay.
        assert "# Type: str" in bare
        assert "# Type: int | Constraints: ge=1, le=65535" in bare
        assert "# Example: APP_API_URL=https://api.example.com" in bare
        assert "\nAPP_API_KEY=\n" in bare
        assert "# APP_PORT=8000" in bare

    def test_include_descriptions_false_applies_to_every_config_in_a_sequence(self) -> None:
        output = generate_env_example(
            [_RequiredAndOptional, _Billing], line_ending="\n", include_descriptions=False
        )

        assert "# API key" not in output
        assert "# Billing public key" not in output
        assert "# Configuration for _Billing" in output
        assert "\nBILLING_PUBLIC_KEY=\n" in output

    def test_include_examples_false_suppresses_hint_lines_and_keeps_masked_placeholders(
        self,
    ) -> None:
        class Secrets(DotEnvConfig):
            env_prefix = "APP_"
            required_url: str = Field(example="https://api.example.com")
            generic_port: int
            generic_token: SecretStr = Field(default=SecretStr("other-real-secret"))
            token: SecretStr = Field(default=SecretStr("real-secret"), example="sk-placeholder")

        documented = Secrets.generate_env_example(line_ending="\n")
        assert "# Example: APP_REQUIRED_URL=https://api.example.com" in documented
        assert "# Example: APP_GENERIC_PORT=8000" in documented

        bare = Secrets.generate_env_example(line_ending="\n", include_examples=False)
        assert bare == generate_env_example(Secrets, line_ending="\n", include_examples=False)
        assert "# Example:" not in bare
        # The masked sensitive placeholder value line survives, and the real
        # secret never reaches the output.
        assert "# APP_GENERIC_TOKEN=your_secret_here" in bare
        assert "# APP_TOKEN=sk-placeholder" in bare
        assert "other-real-secret" not in bare
        assert "real-secret" not in bare
        assert "\nAPP_GENERIC_PORT=\n" in bare

    @pytest.mark.parametrize("line_ending", ["\n", "\r\n", "\r"])
    def test_line_ending_is_honoured_for_a_single_config(self, line_ending: str) -> None:
        output = _RequiredAndOptional.generate_env_example(line_ending=line_ending)

        assert line_ending in output
        assert "\n" not in output.replace(line_ending, "")
        assert "\r" not in output.replace(line_ending, "")

    @pytest.mark.parametrize("line_ending", ["\n", "\r\n", "\r"])
    def test_line_ending_is_honoured_for_multiple_configs(self, line_ending: str) -> None:
        output = generate_env_example([_RequiredAndOptional, _Billing], line_ending=line_ending)

        assert output.count("# Configuration for") == 2
        assert "\n" not in output.replace(line_ending, "")
        assert "\r" not in output.replace(line_ending, "")

    def test_group_by_section_emits_one_banner_before_each_nested_section(self) -> None:
        grouped = _NestedApp.generate_env_example(line_ending="\n", group_by_section=True)
        ungrouped = _NestedApp.generate_env_example(line_ending="\n")

        assert grouped.count("# Section: oidc") == 1
        assert grouped.index("# Section: oidc") < grouped.index("# APP_OIDC_ISSUER")
        assert grouped.index("# Section: oidc") > grouped.index("# APP_PORT")
        assert grouped.replace("# Section: oidc\n\n", "") == ungrouped
        assert "# Section:" not in ungrouped

    def test_group_by_section_with_recursive_false_emits_no_banner(self) -> None:
        output = _NestedApp.generate_env_example(
            line_ending="\n", recursive=False, group_by_section=True
        )

        assert "# Section:" not in output
        assert "# APP_OIDC" in output

    def test_grouped_env_example_matches_grouped_describe(self) -> None:
        assert _NestedApp.generate_env_example(
            line_ending="\n", group_by_section=True, include_validators=False
        ) == _NestedApp.describe(
            output_format="dotenv",
            line_ending="\n",
            group_by_section=True,
            include_validators=False,
        )


class TestMultipleConfigEnvExample:
    """A sequence of config classes renders one combined .env.example."""

    def test_each_block_renders_in_order_with_one_blank_line_between(self) -> None:
        single_app = _RequiredAndOptional.generate_env_example(line_ending="\n")
        single_billing = _Billing.generate_env_example(line_ending="\n")

        combined = generate_env_example([_RequiredAndOptional, _Billing], line_ending="\n")

        assert combined == "\n".join([single_app, single_billing])
        assert combined.index("# Configuration for _RequiredAndOptional") < combined.index(
            "# Configuration for _Billing"
        )
        assert "APP_API_KEY=" in combined
        assert "BILLING_PUBLIC_KEY=" in combined

    def test_a_single_entry_sequence_matches_the_scalar_call(self) -> None:
        scalar = generate_env_example(_NestedApp, line_ending="\n")

        assert generate_env_example([_NestedApp], line_ending="\n") == scalar
        assert generate_env_example((_NestedApp,), line_ending="\n") == scalar
        assert scalar == _NestedApp.generate_env_example(line_ending="\n")

    def test_single_config_output_path_remains_positional(self, tmp_path: Path) -> None:
        function_output = tmp_path / "function.env.example"
        method_output = tmp_path / "method.env.example"

        from_function = generate_env_example(_Billing, function_output, line_ending="\n")
        from_method = _Billing.generate_env_example(method_output, line_ending="\n")

        assert from_function == from_method
        assert function_output.read_text(encoding="utf-8") == from_function
        assert method_output.read_text(encoding="utf-8") == from_method

    def test_empty_sequence_returns_and_writes_an_empty_string(self, tmp_path: Path) -> None:
        output = tmp_path / "empty.env.example"

        result = generate_env_example([], output=output)

        assert result == ""
        assert output.read_text(encoding="utf-8") == ""

    def test_headerless_fieldless_config_leaves_no_blank_block(self) -> None:
        class Empty(DotEnvConfig):
            pass

        combined = generate_env_example([Empty, _Billing], line_ending="\n", include_header=False)
        billing_only = _Billing.generate_env_example(line_ending="\n", include_header=False)

        assert combined == billing_only

    def test_output_file_preserves_the_requested_line_endings(self, tmp_path: Path) -> None:
        output = tmp_path / ".env.example"

        result = generate_env_example([_NestedApp, _Billing], output=output, line_ending="\r\n")

        assert output.read_bytes() == result.encode("utf-8")

    def test_every_entry_is_validated_before_rendering_or_writing(self, tmp_path: Path) -> None:
        output = tmp_path / ".env.example"
        output.write_text("existing template", encoding="utf-8")
        rendered: list[str] = []

        def default_value() -> str:
            rendered.append("rendered")
            return "value"

        class First(DotEnvConfig):
            value: str = Field(default_factory=default_value)

        with pytest.raises(TypeError, match="DotEnvConfig subclasses"):
            generate_env_example(
                [First, 42],  # type: ignore[list-item]  # ty: ignore[invalid-argument-type]
                output=output,
            )

        assert rendered == []
        assert output.read_text(encoding="utf-8") == "existing template"

    def test_a_rendering_failure_preserves_an_existing_output_file(self, tmp_path: Path) -> None:
        output = tmp_path / ".env.example"
        output.write_text("existing template", encoding="utf-8")

        class Broken(DotEnvConfig):
            value: _RecursiveAlias = Field(default=None)

        with pytest.raises(TypeError, match="cyclic type alias"):
            generate_env_example([_Billing, Broken], output=output)

        assert output.read_text(encoding="utf-8") == "existing template"

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("_NestedApp", "must be a DotEnvConfig subclass or a sequence"),
            (b"_NestedApp", "must be a DotEnvConfig subclass or a sequence"),
            (42, "must be a DotEnvConfig subclass or a sequence"),
            ({"_NestedApp": 1}, "must be a DotEnvConfig subclass or a sequence"),
            (iter([_NestedApp]), "must be a DotEnvConfig subclass or a sequence"),
            ([_NestedApp, "_Billing"], "entries must be DotEnvConfig subclasses"),
            ([DotEnvConfig], "not DotEnvConfig itself"),
        ],
    )
    def test_invalid_config_arguments_are_rejected(self, value: object, expected: str) -> None:
        with pytest.raises(TypeError, match=expected):
            generate_env_example(value)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    def test_error_messages_report_type_names_only(self) -> None:
        class NotAConfig:
            pass

        with pytest.raises(TypeError) as exc_info:
            generate_env_example(
                [{"DB_PASSWORD": "hunter2"}],  # type: ignore[list-item]  # ty: ignore[invalid-argument-type]
            )

        assert "hunter2" not in str(exc_info.value)
        assert "dict" in str(exc_info.value)
        assert "DotEnvConfig subclasses" in str(exc_info.value)

        # A plain class is a type, but not a DotEnvConfig subclass.
        with pytest.raises(TypeError, match="entries must be DotEnvConfig subclasses"):
            generate_env_example(NotAConfig)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]


class TestMultiConfigExampleAndTypeFeatureIntegration:
    """`Field(example=...)` and multi-config `generate_env_example()` preserve all type constraints."""

    def test_examples_combine_with_aliases_dates_finiteness_case_insensitive_and_optional_sections(
        self,
    ) -> None:
        def _custom_check(value: str, _ctx: object) -> str:
            return value

        class AbsentableOpt(DotEnvConfig):
            env_prefix = "INT_OPT_"
            tier: Literal["Dev", "Prod"] = Field(
                default="Dev",
                alias=["INT_TIER_NEW", "INT_TIER_OLD"],
                case_sensitive=False,
                example="Prod",
                validator=_custom_check,
            )
            secret: SecretStr = Field(
                default=SecretStr("real-opt-secret"),
                example="opt-placeholder",
            )

        class RequiredWithRequiredLeaf(DotEnvConfig):
            env_prefix = "INT_REQ_"
            endpoint: str = Field(example="https://req.example.com")
            ratio: float = Field(default=0.5, finite=True, example="0.75")

        class RequiredAllDefaulted(DotEnvConfig):
            env_prefix = "INT_ACT_"
            launch: date = Field(
                default=date(2025, 6, 1),
                ge=date(2020, 1, 1),
                le=date(2030, 1, 1),
                example="2026-01-15",
            )

        class ServiceA(DotEnvConfig):
            env_prefix = "INT_A_"
            allow_non_finite = False
            opt: AbsentableOpt | None = Field(default=None)
            req: RequiredWithRequiredLeaf | None = Field(...)

        class ServiceB(DotEnvConfig):
            env_prefix = "INT_B_"
            activation: RequiredAllDefaulted | None = Field(...)

        rendered = generate_env_example(
            [ServiceA, ServiceB],
            line_ending="\n",
            group_by_section=True,
            include_validators=False,
        )

        # Section banners emitted for optional sections across both configs.
        assert "# Section: opt" in rendered
        assert "# Section: req" in rendered
        assert "# Section: activation" in rendered

        # Validator name suppressed while every field constraint stays intact.
        assert "validator=" not in rendered
        assert "case_insensitive" in rendered
        assert "fallback_aliases=INT_TIER_OLD" in rendered
        assert "finite" in rendered
        assert "ge=2020-01-01, le=2030-01-01" in rendered
        assert "activates required section 'activation'" in rendered

        # Examples render cleanly without leaking real defaults or prefilling active required lines.
        assert "# Example: INT_TIER_NEW=Prod" in rendered
        assert "# INT_OPT_SECRET=opt-placeholder" in rendered
        assert "real-opt-secret" not in rendered
        assert "your_secret_here" not in rendered
        assert "# Example: INT_REQ_ENDPOINT=https://req.example.com" in rendered
        assert "\nINT_REQ_ENDPOINT=\n" in rendered
        assert "# Example: INT_REQ_RATIO=0.75" in rendered
        assert "# Example: INT_ACT_LAUNCH=2026-01-15" in rendered
        assert "# INT_ACT_LAUNCH=2025-06-01" in rendered

        # comment_required=True comments out required leaves inside explicitly required optional sections.
        commented = generate_env_example(
            [ServiceA, ServiceB],
            line_ending="\n",
            comment_required=True,
            group_by_section=True,
            include_validators=False,
        )
        assert "\n# INT_REQ_ENDPOINT=\n" in commented
        assert "\nINT_REQ_ENDPOINT=\n" not in commented


class _SharedConnection(DotEnvConfig):
    """Nested section reused by two roots; its own prefix is absolute."""

    env_prefix = "DB_"
    dsn: str = Field(default="postgresql://localhost/app", description="Database DSN")


class _ApiRoot(DotEnvConfig):
    env_prefix = "API_"
    port: int = Field(default=8000, description="API port")
    database: _SharedConnection = Field(default_factory=_SharedConnection)


class _WorkerRoot(DotEnvConfig):
    env_prefix = "WORKER_"
    concurrency: int = Field(default=4, description="Worker concurrency")
    database: _SharedConnection = Field(default_factory=_SharedConnection)


class _WorkerOnlySharedRoot(DotEnvConfig):
    env_prefix = "WORKER_"
    database: _SharedConnection = Field(default_factory=_SharedConnection)


class _ServiceDatabase(DotEnvConfig):
    env_prefix = "SVC_"
    database_url: PostgresDsn = Field(alias="DATABASE_URL", description="Service database")


class _HealthDatabase(DotEnvConfig):
    env_prefix = "HEALTH_"
    database_url: PostgresDsn | None = Field(alias="DATABASE_URL", default=None)


class _PlainToken(DotEnvConfig):
    env_prefix = "APP_"
    token: str = Field(alias="SHARED_TOKEN", default="plain-default")


class _SensitiveToken(DotEnvConfig):
    env_prefix = "APP_"
    token: str = Field(alias="SHARED_TOKEN", default="secret-default", sensitive=True)


class _ApiSection(DotEnvConfig):
    env_prefix = "API_"
    region: str = Field(default="us")
    token: str = Field(alias="SHARED_TOKEN", default="t")


class _WorkerSection(DotEnvConfig):
    env_prefix = "WORKER_"
    token: str = Field(alias="SHARED_TOKEN", default="t")


class _DatabaseSection(DotEnvConfig):
    env_prefix = "DB_"
    url: str = Field(alias=["DB_URL", "SHARED_TOKEN"], default="postgresql://localhost/db")


class _ApiSectionRoot(DotEnvConfig):
    api: _ApiSection = Field(default_factory=_ApiSection)


class _WorkerSectionRoot(DotEnvConfig):
    worker: _WorkerSection = Field(default_factory=_WorkerSection)


class _DatabaseSectionRoot(DotEnvConfig):
    db: _DatabaseSection = Field(default_factory=_DatabaseSection)


class TestSharedVariableReconciliation:
    """A primary env var declared in several places renders exactly once.

    Declarations are grouped by their exact primary env var across roots and
    inside one flattened config. Compatible ones collapse into a single entry
    with the safest sensitivity and requiredness, incompatible ones fail closed
    before anything is written, and the retained entry carries names-only
    ownership and fallback-coupling notes.
    """

    def test_identical_roots_render_one_block(self) -> None:
        assert generate_env_example(
            [_SharedConnection, _SharedConnection], line_ending="\n"
        ) == generate_env_example(_SharedConnection, line_ending="\n")

    def test_shared_nested_section_renders_its_variable_once(self) -> None:
        output = generate_env_example([_ApiRoot, _WorkerRoot], line_ending="\n")

        assert _generated_value(output, "DB_DSN") == '"postgresql://localhost/app"'
        # Both roots keep their own block and variables.
        assert "# Configuration for _ApiRoot" in output
        assert "# Configuration for _WorkerRoot" in output
        assert _generated_value(output, "API_PORT") == "8000"
        assert _generated_value(output, "WORKER_CONCURRENCY") == "4"
        # The retained entry names the other root that reaches the shared
        # section, which its own block does not show.
        assert "# Also used by: _WorkerRoot" in output

    def test_a_root_and_the_section_it_nests_render_the_variable_once(self) -> None:
        output = generate_env_example([_ApiRoot, _SharedConnection], line_ending="\n")

        assert _generated_value(output, "DB_DSN") == '"postgresql://localhost/app"'
        assert "# Configuration for _SharedConnection" not in output
        # The standalone section is a second declaration of the same variable.
        assert "# Also used by: _SharedConnection" in output

    def test_shared_nested_section_invokes_a_default_factory_once(self) -> None:
        calls: list[str] = []

        def next_value() -> str:
            calls.append("called")
            return f"value-{len(calls)}"

        class Shared(DotEnvConfig):
            env_prefix = "SHARED_"
            token: str = Field(default_factory=next_value)

        class First(DotEnvConfig):
            shared: Shared = Field(default_factory=Shared)

        class Second(DotEnvConfig):
            shared: Shared = Field(default_factory=Shared)

        output = generate_env_example([First, Second], line_ending="\n")

        assert calls == ["called"]
        assert _generated_value(output, "SHARED_TOKEN") == '"value-1"'

    def test_duplicate_primary_vars_within_one_config_are_merged(self) -> None:
        class Primary(DotEnvConfig):
            url: str = Field(alias="DATABASE_URL", default="postgresql://localhost/app")

        class Replica(DotEnvConfig):
            url: str = Field(alias="DATABASE_URL", default="postgresql://localhost/app")

        class App(DotEnvConfig):
            primary: Primary = Field(default_factory=Primary)
            replica: Replica = Field(default_factory=Replica)

        output = generate_env_example(App, line_ending="\n")

        assert _generated_value(output, "DATABASE_URL") == '"postgresql://localhost/app"'
        assert "# Also used by: Replica" in output
        # describe() stays lossless where the template merges.
        documented = App.describe(output_format="dotenv", line_ending="\n")
        assert documented.count("# DATABASE_URL=") == 2

    def test_a_block_emptied_by_deduplication_disappears(self) -> None:
        output = generate_env_example([_ApiRoot, _WorkerOnlySharedRoot], line_ending="\n")

        assert _generated_value(output, "DB_DSN") == '"postgresql://localhost/app"'
        assert "# Configuration for _WorkerOnlySharedRoot" not in output
        # The pruned root survives as the retained entry's ownership note, so a
        # reader still learns which config uses the variable.
        assert "# Also used by: _WorkerOnlySharedRoot" in output
        assert "\n\n\n" not in output
        assert output.endswith("\n")
        assert not output.endswith("\n\n")

    def test_ownership_note_names_the_root_whose_block_was_pruned(self) -> None:
        class ApiPool(DotEnvConfig):
            env_prefix = "API_"
            size: int = Field(alias="SHARED_POOL", default=5)

        class WorkerPool(DotEnvConfig):
            env_prefix = "WORKER_"
            size: int = Field(alias="SHARED_POOL", default=5)

        class Api(DotEnvConfig):
            pool: ApiPool = Field(default_factory=ApiPool)

        class Worker(DotEnvConfig):
            pool: WorkerPool = Field(default_factory=WorkerPool)

        output = generate_env_example([Api, Worker], line_ending="\n")

        assert _generated_value(output, "SHARED_POOL") == "5"
        assert "# Configuration for Worker" not in output
        # The note names the pruned root rather than a section class the file
        # itself never shows.
        assert "# Also used by: Worker" in output
        assert "WorkerPool" not in output

    @pytest.mark.parametrize(
        ("configs", "note"),
        [
            ([_ServiceDatabase, _HealthDatabase], "Also used by: _HealthDatabase"),
            ([_HealthDatabase, _ServiceDatabase], "Also used by: _ServiceDatabase (required)"),
        ],
        ids=["required-first", "optional-first"],
    )
    def test_required_and_optional_declarations_promote_to_one_required_entry(
        self, configs: list[type[DotEnvConfig]], note: str
    ) -> None:
        output = generate_env_example(configs, line_ending="\n")

        assert output.count("\nDATABASE_URL=\n") == 1
        assert "# DATABASE_URL=" not in output
        # The required declaration presents the entry, never the Optional spelling.
        assert "PostgresDsn | None" not in output
        assert "# Type: PostgresDsn" in output
        assert note in output

    def test_promoted_requiredness_honours_comment_required(self) -> None:
        output = generate_env_example(
            [_HealthDatabase, _ServiceDatabase], line_ending="\n", comment_required=True
        )

        assert "\n# DATABASE_URL=\n" in output
        assert "\nDATABASE_URL=\n" not in output

    def test_required_optional_presenter_uses_its_non_optional_type(self) -> None:
        class NullableRequired(DotEnvConfig):
            value: str | None = Field(..., alias="SHARED_VALUE")

        class Defaulted(DotEnvConfig):
            value: str = Field(alias="SHARED_VALUE", default="fallback")

        output = generate_env_example([Defaulted, NullableRequired], line_ending="\n")

        assert "# Type: str\n" in output
        assert "str | None" not in output
        assert "\nSHARED_VALUE=\n" in output
        assert "fallback" not in output

    @pytest.mark.parametrize(
        "configs",
        [
            [_PlainToken, _SensitiveToken],
            [_SensitiveToken, _PlainToken],
        ],
        ids=["plain-first", "sensitive-first"],
    )
    def test_sensitivity_tightens_into_one_masked_entry(
        self, configs: list[type[DotEnvConfig]]
    ) -> None:
        output = generate_env_example(configs, line_ending="\n")

        assert _generated_value(output, "SHARED_TOKEN") == "your_secret_here"
        assert "plain-default" not in output
        assert "secret-default" not in output
        assert "# Type: str | Constraints: sensitive" in output

    def test_sensitivity_tightening_masks_literal_members_and_choices(self) -> None:
        class Plain(DotEnvConfig):
            mode: Literal["dev", "prod"] = Field(alias="SHARED_MODE", default="dev")
            level: str = Field(alias="SHARED_LEVEL", default="debug", choices=["debug", "info"])
            color: Color = Field(alias="SHARED_COLOR", default=Color.RED)

        class Sensitive(DotEnvConfig):
            mode: Literal["dev", "prod"] = Field(
                alias="SHARED_MODE", default="prod", sensitive=True
            )
            level: str = Field(
                alias="SHARED_LEVEL",
                default="info",
                choices=["debug", "info"],
                sensitive=True,
            )
            color: Color = Field(alias="SHARED_COLOR", default=Color.GREEN, sensitive=True)

        output = generate_env_example([Sensitive, Plain], line_ending="\n")

        assert "# Type: Literal[<secret>, <secret>] | Constraints: sensitive" in output
        assert "choices=[<secret>, <secret>], sensitive" in output
        assert "# Type: Color (<secret>, <secret>)" in output
        assert "choices: <secret>, <secret>" in output
        for member in ("dev", "prod", "debug", "info", "red", "green"):
            assert member not in output
        assert _generated_value(output, "SHARED_MODE") == "your_secret_here"
        assert _generated_value(output, "SHARED_LEVEL") == "your_secret_here"
        assert _generated_value(output, "SHARED_COLOR") == "your_secret_here"

    def test_differing_sensitive_defaults_never_conflict(self) -> None:
        class First(DotEnvConfig):
            token: str = Field(alias="SHARED_TOKEN", default="first-secret", sensitive=True)

        class Second(DotEnvConfig):
            token: str = Field(alias="SHARED_TOKEN", default="second-secret", sensitive=True)

        output = generate_env_example([First, Second], line_ending="\n")

        assert _generated_value(output, "SHARED_TOKEN") == "your_secret_here"
        assert "first-secret" not in output
        assert "second-secret" not in output

    def test_type_sensitive_choices_must_match_before_declarations_are_merged(self) -> None:
        class First(DotEnvConfig):
            token: SecretStr = Field(alias="SHARED_TOKEN", choices=["first-choice"])

        class Second(DotEnvConfig):
            token: SecretStr = Field(alias="SHARED_TOKEN", choices=["second-choice"])

        with pytest.raises(ValueError) as exc_info:
            generate_env_example([First, Second])

        message = str(exc_info.value)
        assert "SHARED_TOKEN" in message
        assert "differ in constraints" in message
        assert "first-choice" not in message
        assert "second-choice" not in message

    def test_equivalent_secret_choice_wrappers_remain_compatible(self) -> None:
        class Wrapped(DotEnvConfig):
            token: SecretStr = Field(alias="SHARED_TOKEN", choices=[SecretStr("shared-choice")])

        class Plain(DotEnvConfig):
            token: SecretStr = Field(alias="SHARED_TOKEN", choices=["shared-choice"])

        output = generate_env_example([Wrapped, Plain], line_ending="\n")

        assert output.count("\nSHARED_TOKEN=\n") == 1
        assert "shared-choice" not in output

    def test_differing_validators_conflict_even_when_validator_names_are_hidden(self) -> None:
        def double(value: int, ctx: object) -> int:
            return value * 2

        def triple(value: int, ctx: object) -> int:
            return value * 3

        class First(DotEnvConfig):
            port: int = Field(alias="SHARED_PORT", default=80, validator=double)  # type: ignore[arg-type]

        class Second(DotEnvConfig):
            port: int = Field(alias="SHARED_PORT", default=80, validator=triple)  # type: ignore[arg-type]

        with pytest.raises(ValueError, match=r"SHARED_PORT.*differ in constraints"):
            generate_env_example([First, Second], include_validators=False)

    @pytest.mark.parametrize("mode", ["before", "after"])
    def test_differing_decorator_validators_conflict_even_when_validator_names_are_hidden(
        self, mode: Literal["before", "after"]
    ) -> None:
        class Plain(DotEnvConfig):
            value: int = Field(alias="SHARED_VALUE", default=1)

        class Hooked(DotEnvConfig):
            value: int = Field(alias="SHARED_VALUE", default=1)

            @field_validator("value", mode=mode)
            def double(self, value: int, ctx: object) -> int:
                return value * 2

        with pytest.raises(ValueError, match=r"SHARED_VALUE.*differ in constraints"):
            generate_env_example([Plain, Hooked], include_validators=False)

    def test_shared_section_with_the_same_decorator_validator_merges(self) -> None:
        class Shared(DotEnvConfig):
            value: int = Field(alias="SHARED_VALUE", default=1)

            @field_validator("value")
            def double(self, value: int, ctx: object) -> int:
                return value * 2

        class First(DotEnvConfig):
            shared: Shared = Field(default_factory=Shared)

        class Second(DotEnvConfig):
            shared: Shared = Field(default_factory=Shared)

        output = generate_env_example([First, Second], line_ending="\n")

        assert output.count("# SHARED_VALUE=1") == 1
        assert "# Also used by: Second" in output

    @pytest.mark.parametrize(
        ("require_exists", "resolve_path"),
        [(True, True), (False, False)],
        ids=["require-exists", "do-not-resolve"],
    )
    def test_differing_path_loading_options_fail_closed(
        self, require_exists: bool, resolve_path: bool
    ) -> None:
        class DefaultPath(DotEnvConfig):
            path: Path = Field(alias="SHARED_PATH", default=Path("data"))

        class DifferentPath(DotEnvConfig):
            path: Path = Field(
                alias="SHARED_PATH",
                default=Path("data"),
                require_exists=require_exists,
                resolve_path=resolve_path,
            )

        with pytest.raises(ValueError, match=r"SHARED_PATH.*differ in constraints"):
            generate_env_example([DefaultPath, DifferentPath])

    def test_differing_strip_pattern_flags_fail_closed(self) -> None:
        class CaseSensitiveStrip(DotEnvConfig):
            value: str = Field(alias="SHARED_VALUE", default="x", strip=re.compile("x"))

        class CaseInsensitiveStrip(DotEnvConfig):
            value: str = Field(
                alias="SHARED_VALUE", default="x", strip=re.compile("x", re.IGNORECASE)
            )

        with pytest.raises(ValueError, match=r"SHARED_VALUE.*differ in constraints"):
            generate_env_example([CaseSensitiveStrip, CaseInsensitiveStrip])

    @pytest.mark.parametrize("strip", [True, False], ids=["enabled", "disabled"])
    def test_equivalent_explicit_and_inherited_strip_modes_merge(self, strip: bool) -> None:
        class Explicit(DotEnvConfig):
            value: str = Field(alias="SHARED_VALUE", default="x", strip=strip)

        class Inherited(DotEnvConfig):
            strip_strings = strip
            value: str = Field(alias="SHARED_VALUE", default="x")

        output = generate_env_example([Explicit, Inherited], line_ending="\n")

        assert output.count("# SHARED_VALUE=") == 1
        assert "# Also used by: Inherited" in output

    def test_shared_required_section_mounted_under_different_names_merges(self) -> None:
        class Telemetry(DotEnvConfig):
            env_prefix = "TEL_"
            endpoint: str = Field(default="http://localhost:4318")

        class App(DotEnvConfig):
            telemetry: Telemetry | None = Field(...)

        class Worker(DotEnvConfig):
            observability: Telemetry | None = Field(...)

        output = generate_env_example([App, Worker], line_ending="\n")

        assert output.count("# TEL_ENDPOINT=") == 1
        # Setting the retained variable activates the section under either
        # root, so both mounting paths are named.
        assert "activates required section 'telemetry'" in output
        assert "activates required section 'observability'" in output
        assert "# Also used by: Worker" in output

    def test_type_sensitive_defaults_are_never_compared(self) -> None:
        class Primary(DotEnvConfig):
            dsn: PostgresDsn = Field(
                alias="SHARED_DSN", default=PostgresDsn("postgresql://u:p@primary/db")
            )

        class Replica(DotEnvConfig):
            dsn: PostgresDsn = Field(
                alias="SHARED_DSN", default=PostgresDsn("postgresql://u:p@replica/db")
            )

        output = generate_env_example([Primary, Replica], line_ending="\n")

        assert _generated_value(output, "SHARED_DSN") == '"postgresql://u:***@primary/db"'
        assert "u:p@primary" not in output
        assert "u:p@replica" not in output

    def test_a_primary_variable_that_is_another_entrys_fallback_alias_keeps_both(self) -> None:
        class PrimaryDb(DotEnvConfig):
            url: str = Field(alias=["DB_URL", "DATABASE_URL"], default="postgresql://localhost/a")

        class AliasDb(DotEnvConfig):
            url: str = Field(alias="DATABASE_URL", default="postgresql://localhost/a")

        output = generate_env_example([PrimaryDb, AliasDb], line_ending="\n")

        assert _generated_value(output, "DB_URL") == '"postgresql://localhost/a"'
        assert _generated_value(output, "DATABASE_URL") == '"postgresql://localhost/a"'
        assert "# Fallback alias for DB_URL in PrimaryDb" in output

    def test_incompatible_types_fail_closed_with_names_only(self) -> None:
        class Counter(DotEnvConfig):
            limit: int = Field(alias="SHARED_LIMIT", default=1)

        class Label(DotEnvConfig):
            limit: str = Field(alias="SHARED_LIMIT", default="1")

        with pytest.raises(ValueError) as exc_info:
            generate_env_example([Counter, Label])

        message = str(exc_info.value)
        assert "SHARED_LIMIT" in message
        assert "Counter" in message
        assert "Label" in message
        assert "differ in type" in message
        assert "SHARED_LIMIT" in message
        assert "=1" not in message

    def test_incompatible_defaults_fail_closed_without_values(self) -> None:
        class First(DotEnvConfig):
            host: str = Field(alias="SHARED_HOST", default="alpha")

        class Second(DotEnvConfig):
            host: str = Field(alias="SHARED_HOST", default="beta")

        with pytest.raises(ValueError) as exc_info:
            generate_env_example([First, Second])

        message = str(exc_info.value)
        assert "SHARED_HOST" in message
        assert "First" in message
        assert "Second" in message
        assert "differ in default" in message
        assert "alpha" not in message
        assert "beta" not in message

    def test_incompatible_constraints_fail_closed(self) -> None:
        class Narrow(DotEnvConfig):
            port: int = Field(alias="SHARED_PORT", default=80, ge=1)

        class Wide(DotEnvConfig):
            port: int = Field(alias="SHARED_PORT", default=80, le=1)

        with pytest.raises(ValueError, match=r"SHARED_PORT.*differ in constraints"):
            generate_env_example([Narrow, Wide])

    def test_incompatible_separators_fail_closed(self) -> None:
        class Comma(DotEnvConfig):
            tags: list[str] = Field(alias="SHARED_TAGS", default_factory=list)

        class Semicolon(DotEnvConfig):
            tags: list[str] = Field(alias="SHARED_TAGS", default_factory=list, separator=";")

        with pytest.raises(ValueError, match=r"SHARED_TAGS.*differ in .*separator"):
            generate_env_example([Comma, Semicolon])

    def test_incompatible_fallback_aliases_fail_closed(self) -> None:
        class Older(DotEnvConfig):
            link: str = Field(alias=["SHARED_LINK", "SHARED_LINK_OLD"], default="x")

        class Newer(DotEnvConfig):
            link: str = Field(alias=["SHARED_LINK", "SHARED_LINK_NEW"], default="x")

        with pytest.raises(ValueError, match=r"SHARED_LINK.*differ in .*fallback_aliases"):
            generate_env_example([Older, Newer])

    def test_an_intra_class_conflict_names_the_competing_fields(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            first: int = Field(default=1)
            second: str = Field(default="x", alias="APP_FIRST")

        with pytest.raises(ValueError) as exc_info:
            generate_env_example(Config)

        message = str(exc_info.value)
        assert "APP_FIRST" in message
        assert "Config.first" in message
        assert "Config.second" in message
        assert "type" in message

    def test_an_intra_class_conflict_across_sections_names_the_dotted_fields(self) -> None:
        class FirstSection(DotEnvConfig):
            value: int = Field(alias="SHARED_VALUE", default=1)

        class SecondSection(DotEnvConfig):
            value: str = Field(alias="SHARED_VALUE", default="1")

        class Config(DotEnvConfig):
            first: FirstSection = Field(default_factory=FirstSection)
            second: SecondSection = Field(default_factory=SecondSection)

        with pytest.raises(ValueError) as exc_info:
            generate_env_example(Config)

        message = str(exc_info.value)
        assert "Config.first.value" in message
        assert "Config.second.value" in message
        assert "differ in type" in message

    def test_classes_sharing_a_qualified_name_still_report_the_variable(self) -> None:
        def config_with(default: str) -> type[DotEnvConfig]:
            class Shared(DotEnvConfig):
                url: str = Field(alias="SHARED_URL", default=default)

            return Shared

        with pytest.raises(ValueError) as exc_info:
            generate_env_example([config_with("alpha"), config_with("beta")])

        message = str(exc_info.value)
        assert "SHARED_URL" in message
        assert "differ in default" in message
        assert "alpha" not in message
        assert "beta" not in message

    def test_one_shared_section_under_differing_root_policies_fails_closed(self) -> None:
        class Shared(DotEnvConfig):
            env_prefix = "SH_"
            url: str = Field(default="literal")

        class NonInterpolating(DotEnvConfig):
            interpolate_values = False
            shared: Shared = Field(default_factory=Shared)

        class Interpolating(DotEnvConfig):
            shared: Shared = Field(default_factory=Shared)

        with pytest.raises(ValueError) as exc_info:
            generate_env_example([NonInterpolating, Interpolating])

        message = str(exc_info.value)
        assert "NonInterpolating.shared.url" in message
        assert "Interpolating.shared.url" in message
        assert "constraints" in message

    def test_distinct_classes_sharing_a_name_are_told_apart(self) -> None:
        def api_config() -> type[DotEnvConfig]:
            class Shared(DotEnvConfig):
                url: int = Field(alias="SHARED_URL", default=1)

            return Shared

        def worker_config() -> type[DotEnvConfig]:
            class Shared(DotEnvConfig):
                url: str = Field(alias="SHARED_URL", default="1")

            return Shared

        with pytest.raises(ValueError) as exc_info:
            generate_env_example([api_config(), worker_config()])

        message = str(exc_info.value)
        assert "api_config.<locals>.Shared" in message
        assert "worker_config.<locals>.Shared" in message

    def test_shared_section_conflict_disambiguates_same_named_roots(self) -> None:
        class Shared(DotEnvConfig):
            url: str = Field(alias="SHARED_URL", default="literal")

        def non_interpolating_root() -> type[DotEnvConfig]:
            class Root(DotEnvConfig):
                interpolate_values = False
                shared: Shared = Field(default_factory=Shared)

            return Root

        def interpolating_root() -> type[DotEnvConfig]:
            class Root(DotEnvConfig):
                shared: Shared = Field(default_factory=Shared)

            return Root

        with pytest.raises(ValueError) as exc_info:
            generate_env_example([non_interpolating_root(), interpolating_root()])

        message = str(exc_info.value)
        assert "non_interpolating_root.<locals>.Root.shared.url" in message
        assert "interpolating_root.<locals>.Root.shared.url" in message
        assert "differ in constraints" in message

    def test_invalid_later_root_prevents_extraction_and_file_write(self, tmp_path: Path) -> None:
        calls: list[str] = []

        def factory() -> str:
            calls.append("called")
            return "value"

        class Valid(DotEnvConfig):
            value: str = Field(default_factory=factory)

        output = tmp_path / ".env.example"
        output.write_bytes(b"existing template")

        with pytest.raises(TypeError, match="DotEnvConfig subclasses"):
            generate_env_example([Valid, object], output=output)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        assert calls == []
        assert output.read_bytes() == b"existing template"

    def test_primary_variable_names_are_case_sensitive(self) -> None:
        class Upper(DotEnvConfig):
            value: str = Field(alias="SHARED_NAME", default="upper")

        class Lower(DotEnvConfig):
            value: str = Field(alias="shared_name", default="lower")

        output = generate_env_example([Upper, Lower], line_ending="\n")

        assert '# SHARED_NAME="upper"' in output
        assert '# shared_name="lower"' in output
        assert "Also used by" not in output

    def test_a_conflict_leaves_an_existing_output_file_untouched(self, tmp_path: Path) -> None:
        output = tmp_path / ".env.example"
        output.write_text("existing template", encoding="utf-8")

        class First(DotEnvConfig):
            host: str = Field(alias="SHARED_HOST", default="alpha")

        class Second(DotEnvConfig):
            host: str = Field(alias="SHARED_HOST", default="beta")

        with pytest.raises(ValueError, match="SHARED_HOST"):
            generate_env_example([First, Second], output=output)

        assert output.read_text(encoding="utf-8") == "existing template"

    def test_notes_stay_with_their_field_under_section_grouping(self) -> None:
        output = generate_env_example(
            [_ApiSectionRoot, _WorkerSectionRoot, _DatabaseSectionRoot],
            line_ending="\n",
            group_by_section=True,
        )

        lines = output.splitlines()
        token_line = lines.index('# SHARED_TOKEN="t"')
        assert lines[token_line - 1] == "# Fallback alias for DB_URL in _DatabaseSection"
        assert lines[token_line - 2] == "# Also used by: _WorkerSectionRoot"
        assert "# Section: api" in lines
        assert "# Section: worker" not in lines
        assert "# Section: db" in lines
        assert _generated_value(output, "DB_URL") == '"postgresql://localhost/db"'

    def test_a_promoted_entry_stays_in_the_first_occurrence_section(self) -> None:
        class ApiSection(DotEnvConfig):
            env_prefix = "API_"
            region: str = Field(default="us")
            token: str = Field(alias="SHARED_TOKEN", default="t")

        class WorkerSection(DotEnvConfig):
            env_prefix = "WORKER_"
            token: str = Field(alias="SHARED_TOKEN")

        class ApiRoot(DotEnvConfig):
            api: ApiSection = Field(default_factory=ApiSection)

        class WorkerRoot(DotEnvConfig):
            worker: WorkerSection = Field(default_factory=WorkerSection)

        output = generate_env_example(
            [ApiRoot, WorkerRoot], line_ending="\n", group_by_section=True
        )

        lines = output.splitlines()
        assert lines.count("# Section: worker") == 0
        token_line = lines.index("SHARED_TOKEN=")
        assert lines[token_line - 1] == "# Also used by: WorkerRoot (required)"
        assert lines.index("# Section: api") < token_line
        assert _generated_value(output, "API_REGION") == '"us"'

    def test_notes_survive_suppressed_descriptions_and_examples(self) -> None:
        output = generate_env_example(
            [_ApiSectionRoot, _WorkerSectionRoot],
            line_ending="\n",
            include_descriptions=False,
            include_examples=False,
        )

        lines = output.splitlines()
        token_line = lines.index('# SHARED_TOKEN="t"')
        assert lines[token_line - 1] == "# Also used by: _WorkerSectionRoot"
        assert "# Example:" not in output
        assert "# Type: str" in lines

    def test_generated_template_reads_without_duplicate_key_warnings(
        self, tmp_path: Path, caplog
    ) -> None:
        class ServiceA(DotEnvConfig):
            db_url: str = Field(alias="DATABASE_URL", default="postgresql://localhost/app")
            port: int = Field(default=8000)

        class ServiceB(DotEnvConfig):
            db_url: str = Field(alias="DATABASE_URL", default="postgresql://localhost/app")
            workers: int = Field(default=4)

        example = generate_env_example([ServiceA, ServiceB], line_ending="\n")
        assert _generated_value(example, "DATABASE_URL") == '"postgresql://localhost/app"'

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            values = _write_generated_env_file(tmp_path, example)

        assert [
            record.message for record in caplog.records if "Duplicate key" in record.message
        ] == []
        assert values["DATABASE_URL"] == "postgresql://localhost/app"
        assert values["PORT"] == "8000"
        assert values["WORKERS"] == "4"
