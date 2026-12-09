"""Rendering of parseable example values for collections and factories.

``format_default`` renders values in the format dotenvmodel itself parses:
factories are invoked once, collections are joined with the field's separator,
dicts as ``key=value`` pairs, and ``Json`` fields as JSON. An empty collection
renders as an empty value; a callable repr like ``<<lambda()>>`` never appears.
"""

import json
import logging
import os
import subprocess
import sys
from enum import Enum
from pathlib import Path

import pytest

from dotenvmodel import DotEnvConfig, Field
from dotenvmodel.loading import read_env_files
from dotenvmodel.types import Json


def _raising_factory() -> list[str]:
    raise RuntimeError("no defaults available")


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
        assert "Path\\('/data'\\)" in Config.describe(output_format="markdown")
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


class TestDeterministicSetRendering:
    """Set defaults render sorted, so output does not churn with PYTHONHASHSEED."""

    def test_multi_element_set_default_renders_sorted(self) -> None:
        class Config(DotEnvConfig):
            tags: set[str] = Field(default={"zulu", "alpha", "mike"})

        example = Config.generate_env_example()
        assert "# TAGS=alpha,mike,zulu" in example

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
        assert any("ValueError" in r.message for r in warnings)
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
