"""Tests for hermetic loading: environ isolation, layered resolution, pure .env reading.

Covers the resolution model behind ``DotEnvConfig.load()`` — layered lookup
across the process environment, the merged dotfile cascade, and field
defaults, with no ``os.environ`` mutation — plus the suite-wide
``os.environ`` isolation that makes the ``DOTENV_*`` env-var channel safe
to use between tests.
"""

import inspect
import logging
import os
import sys
import threading
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any

import pytest

import dotenvmodel.loading as loading_module
from dotenvmodel import DotEnvConfig, Field, LoadParams, MissingFieldError
from dotenvmodel.loading import (
    DotenvLayer,
    get_env_var,
    read_env_files,
    resolve_bool,
    resolve_env_dir,
    resolve_env_name,
    resolve_env_value,
    resolve_env_value_by_names,
    resolve_load_params,
)
from tests.conftest import assert_secret_absent_from_chain


class TestEnvironIsolationFixture:
    """The autouse os.environ clear/snapshot fixture in tests/conftest.py."""

    def test_isolate_environ_applies_to_every_test(self, request: pytest.FixtureRequest) -> None:
        """``_isolate_environ`` is autouse: no test opts in, so none can opt out.

        Without autouse, a single test forgetting to request isolation would
        let an ambient ``DOTENV_OVERRIDE`` flip precedence for every test
        that runs after it — exactly the cross-test pollution this fixture
        exists to prevent.
        """
        assert "_isolate_environ" in request.fixturenames

    def test_setup_clears_ambient_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Setup clears knobs, field collisions, and scanned prefixes alike.

        POSIX keeps no ambient variables, so even PATH is gone while the test
        runs; only the deterministic HOME remains.
        """
        from tests.conftest import _snapshot_and_restore_environ

        monkeypatch.setattr("tests.conftest.os", SimpleNamespace(name="posix", environ=os.environ))
        os.environ.clear()
        os.environ.update(
            {
                "ENV": "prod",
                "DOTENV_DIR": "/somewhere",
                "DOTENV_OVERRIDE": "true",
                "DOTENV_READ_DOTFILES": "false",
                "DOTENV_LOAD_LOCAL": "true",
                "DOTENV_READ_ENVIRON": "false",
                "API_KEY": "ambient",
                "NAME": "ambient-hostname-value",
                "PORT": "8080",
                "APP_SERVICE_NAME": "ambient",
                "app_service_name": "ambient",
                "PATH": "/usr/bin",
            }
        )
        before = dict(os.environ)

        gen = _snapshot_and_restore_environ()
        next(gen)  # setup

        assert dict(os.environ) == {"HOME": "/home/dotenvmodel"}

        with pytest.raises(StopIteration):
            next(gen)  # teardown restores the pre-test snapshot

        assert dict(os.environ) == before

    @pytest.mark.parametrize("name", ["VALUE", "API_URL", "REGION", "MODE", "LEVEL"])
    def test_setup_clears_arbitrary_ambient_field_names(
        self, monkeypatch: pytest.MonkeyPatch, name: str
    ) -> None:
        """Any ambient name is cleared during setup and restored afterward.

        These are ordinary field names that a selective scrub table missed.
        """
        from tests.conftest import _snapshot_and_restore_environ

        monkeypatch.setattr("tests.conftest.os", SimpleNamespace(name="posix", environ=os.environ))
        os.environ.clear()
        os.environ[name] = "ambient"

        gen = _snapshot_and_restore_environ()
        next(gen)  # setup

        assert name not in os.environ

        with pytest.raises(StopIteration):
            next(gen)  # teardown restores the pre-test snapshot

        assert os.environ[name] == "ambient"

    @pytest.mark.parametrize("uppercase_keys", [False, True], ids=["mixed-case", "uppercase"])
    def test_setup_keeps_windows_platform_allowlist_and_sets_home(
        self, monkeypatch: pytest.MonkeyPatch, uppercase_keys: bool
    ) -> None:
        """Windows keeps startup variables and replaces the ambient home with a test home.

        Real Windows ``os.environ`` stores uppercase keys, while lookup is
        case-insensitive; exercise both that mapping and a mixed-case one.
        """
        from tests.conftest import _snapshot_and_restore_environ

        monkeypatch.setattr("tests.conftest.os", SimpleNamespace(name="nt", environ=os.environ))
        os.environ.clear()
        ambient = {
            "SystemRoot": r"C:\Windows",
            "Path": r"C:\Windows\System32",
            "UserProfile": r"C:\Users\ambient",
            "TEMP": r"C:\Temp",
            "tmp": r"C:\Temp",
            "VALUE": "ambient",
            "DOTENV_OVERRIDE": "true",
        }
        if uppercase_keys:
            ambient = {name.upper(): value for name, value in ambient.items()}
        os.environ.update(ambient)
        before = dict(os.environ)

        gen = _snapshot_and_restore_environ()
        next(gen)  # setup

        assert {name.casefold(): value for name, value in os.environ.items()} == {
            "systemroot": r"C:\Windows",
            "userprofile": r"C:\Users\dotenvmodel-tests",
            "temp": r"C:\Temp",
            "tmp": r"C:\Temp",
        }

        with pytest.raises(StopIteration):
            next(gen)  # teardown restores the pre-test snapshot

        assert dict(os.environ) == before

    def test_teardown_restores_the_exact_snapshot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Values added or overwritten during the test do not survive it."""
        from tests.conftest import _snapshot_and_restore_environ

        monkeypatch.setattr("tests.conftest.os", SimpleNamespace(name="posix", environ=os.environ))
        os.environ.clear()
        os.environ["HERMETIC_PRESENT"] = "kept"  # in the snapshot, overwritten mid-test
        before = dict(os.environ)

        gen = _snapshot_and_restore_environ()
        next(gen)  # setup

        os.environ["HERMETIC_LEAK"] = "leaked"
        os.environ["HERMETIC_PRESENT"] = "overwritten"

        with pytest.raises(StopIteration):
            next(gen)  # teardown

        assert dict(os.environ) == before
        assert "HERMETIC_LEAK" not in os.environ
        assert os.environ["HERMETIC_PRESENT"] == "kept"

    def test_teardown_restores_when_the_test_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A failure during the yield still restores the exact snapshot."""
        from tests.conftest import _snapshot_and_restore_environ

        monkeypatch.setattr("tests.conftest.os", SimpleNamespace(name="posix", environ=os.environ))
        os.environ.clear()
        os.environ["HERMETIC_PRESENT"] = "kept"
        before = dict(os.environ)

        gen = _snapshot_and_restore_environ()
        next(gen)  # setup
        os.environ["HERMETIC_LEAK"] = "leaked"
        os.environ["HERMETIC_PRESENT"] = "overwritten"

        with pytest.raises(RuntimeError, match="test failed"):
            gen.throw(RuntimeError("test failed"))

        assert dict(os.environ) == before


class TestNonMutation:
    """load()/reload()/cached() resolve dotfiles without injecting them into os.environ."""

    @pytest.mark.parametrize("override", [None, False, True])
    def test_load_leaves_os_environ_untouched(self, tmp_path: Path, override: bool | None) -> None:
        """Populated .env files must not leak into the process environment.

        The probed keys (VALUE, OTHER) are ones no test ever sets, so any
        value in os.environ after the load is an unambiguous leak.
        """
        (tmp_path / ".env").write_text("VALUE=from_file\nOTHER=also_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        before = dict(os.environ)
        # override=None exercises the default (argument tier skipped), same
        # as omitting the parameter entirely.
        config = Config.load(env_dir=tmp_path, override=override)
        assert config.value == "from_file"
        assert dict(os.environ) == before
        assert "OTHER" not in os.environ

    def test_reload_leaves_os_environ_untouched(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        config = Config.load(env_dir=tmp_path)
        before = dict(os.environ)
        (tmp_path / ".env").write_text("VALUE=updated_file\n")
        config.reload()
        assert config.value == "updated_file"
        assert dict(os.environ) == before

    def test_cached_leaves_os_environ_untouched(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        before = dict(os.environ)
        config = Config.cached(env_dir=tmp_path)
        assert config.value == "from_file"
        assert dict(os.environ) == before


class TestSharedBoundaryValidation:
    """Every resolver accepts a resolved record or layer and rejects a mistyped one.

    The message names only the value's type: a mistyped argument may be a
    mapping that holds real environment values, so it must never reach the
    text of the error.
    """

    def test_resolve_env_value_rejects_a_non_load_params_record(self) -> None:
        with pytest.raises(TypeError, match="params must be a LoadParams") as exc_info:
            # Deliberately invalid: exercises the runtime guard.
            resolve_env_value("VALUE", params={"env": "hunter2"})  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    def test_resolve_env_value_rejects_a_non_layer(self) -> None:
        with pytest.raises(TypeError, match="dotenv_layer must be a DotenvLayer") as exc_info:
            # Deliberately invalid: exercises the runtime guard.
            resolve_env_value("VALUE", dotenv_layer={"VALUE": "hunter2"})  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    def test_resolve_env_value_by_names_rejects_a_non_load_params_record(self) -> None:
        with pytest.raises(TypeError, match="params must be a LoadParams") as exc_info:
            # Deliberately invalid: exercises the runtime guard.
            resolve_env_value_by_names(["VALUE"], params={"env": "hunter2"})  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    def test_resolve_env_value_by_names_rejects_a_non_layer(self) -> None:
        with pytest.raises(TypeError, match="dotenv_layer must be a DotenvLayer") as exc_info:
            # Deliberately invalid: exercises the runtime guard.
            resolve_env_value_by_names(["VALUE"], dotenv_layer={"VALUE": "hunter2"})  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    def test_env_var_names_validation_keeps_its_precedence(self) -> None:
        """A bad name list reports itself, not a mistyped record passed alongside it."""
        with pytest.raises(ValueError, match="env_var_names must contain at least one"):
            resolve_env_value_by_names(
                [],
                params={"env": "dev"},  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
                dotenv_layer=object(),  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

    @pytest.mark.parametrize(
        "option_name",
        ["override", "read_dotfiles", "read_environ", "load_local"],
    )
    @pytest.mark.parametrize(
        "invalid",
        ["false", "true", 0, 1, ["hunter2"]],
        ids=["str-false", "str-true", "int-zero", "int-one", "list"],
    )
    def test_load_rejects_non_bool_options_before_file_io(
        self, tmp_path: Path, option_name: str, invalid: Any
    ) -> None:
        """Non-bool load knobs raise TypeError before reading dotfiles or checking env_dir."""

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        kwargs: dict[str, Any] = {option_name: invalid}
        with pytest.raises(TypeError) as exc_info:
            Config.load(env_dir=tmp_path / "missing", **kwargs)

        message = str(exc_info.value)
        assert option_name in message
        assert type(invalid).__name__ in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    @pytest.mark.parametrize(
        "option_name",
        ["override", "read_dotfiles", "read_environ", "load_local"],
    )
    @pytest.mark.parametrize(
        "invalid",
        ["false", 0, ["hunter2"]],
        ids=["str", "int", "list"],
    )
    def test_resolve_load_params_rejects_non_bool_options_before_env_resolution(
        self, option_name: str, invalid: Any
    ) -> None:
        kwargs: dict[str, Any] = {option_name: invalid}

        with pytest.raises(TypeError) as exc_info:
            resolve_load_params(env="../invalid", env_dir=Path.cwd(), **kwargs)

        message = str(exc_info.value)
        assert option_name in message
        assert type(invalid).__name__ in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    @pytest.mark.parametrize(
        "resolver_name",
        ["resolve_env_value", "resolve_env_value_by_names"],
    )
    @pytest.mark.parametrize("option_name", ["override", "read_environ", "interpolate"])
    def test_resolve_env_value_rejects_non_bool_options(
        self, tmp_path: Path, resolver_name: str, option_name: str
    ) -> None:
        resolver = (
            resolve_env_value
            if resolver_name == "resolve_env_value"
            else resolve_env_value_by_names
        )
        target: Any = "VALUE" if resolver_name == "resolve_env_value" else ["VALUE"]
        layer = DotenvLayer(values={}, base_dir=tmp_path, files=())
        kwargs: dict[str, Any] = {option_name: ["hunter2"]}

        with pytest.raises(TypeError) as exc_info:
            resolver(target, dotenv_layer=layer, **kwargs)

        message = str(exc_info.value)
        assert option_name in message
        assert "list" in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    @pytest.mark.parametrize(
        "field_name",
        ["override", "read_dotfiles", "read_environ", "load_local"],
    )
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    @pytest.mark.parametrize(
        "call_name",
        ["resolve_env_value", "resolve_env_value_by_names", "read_env_files"],
    )
    def test_hand_built_load_params_non_bool_fields_are_rejected(
        self, tmp_path: Path, field_name: str, invalid: Any, call_name: str
    ) -> None:
        base = LoadParams(
            env="dev",
            override=False,
            env_dir=tmp_path,
            read_dotfiles=False,
            read_environ=False,
            load_local=False,
        )
        params = replace(base, **{field_name: invalid})

        def invoke() -> object:
            if call_name == "resolve_env_value":
                return resolve_env_value("VALUE", params=params)
            if call_name == "resolve_env_value_by_names":
                return resolve_env_value_by_names(["VALUE"], params=params)
            return read_env_files(params=params)

        with pytest.raises(TypeError) as exc_info:
            invoke()

        message = str(exc_info.value)
        assert f"params.{field_name}" in message
        assert type(invalid).__name__ in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    @pytest.mark.parametrize(
        "option_name",
        ["load_local", "read_environ", "read_dotfiles", "interpolate"],
    )
    @pytest.mark.parametrize(
        "invalid",
        ["false", 0, ["hunter2"]],
        ids=["str", "int", "list"],
    )
    def test_read_env_files_rejects_non_bool_options_before_any_io(
        self, tmp_path: Path, option_name: str, invalid: Any
    ) -> None:
        kwargs: dict[str, Any] = {option_name: invalid}

        with pytest.raises(TypeError) as exc_info:
            read_env_files(env_dir=tmp_path / "missing", **kwargs)

        message = str(exc_info.value)
        assert option_name in message
        assert type(invalid).__name__ in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    @pytest.mark.parametrize("option_name", ["load_local", "read_environ", "interpolate"])
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_read_env_files_validates_options_after_read_dotfiles_false_before_return(
        self, tmp_path: Path, option_name: str, invalid: Any
    ) -> None:
        kwargs: dict[str, Any] = {option_name: invalid}

        with pytest.raises(TypeError) as exc_info:
            read_env_files(env_dir=tmp_path / "missing", read_dotfiles=False, **kwargs)

        message = str(exc_info.value)
        assert option_name in message
        assert type(invalid).__name__ in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")


class TestPrecedence:
    """Layered lookup: process env -> merged dotfiles -> field default (override flips the first two)."""

    def test_env_var_only_resolves_from_env_in_both_modes(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("VALUE", "from_env")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        assert Config.load(env_dir=tmp_path).value == "from_env"
        assert Config.load(env_dir=tmp_path, override=True).value == "from_env"

    def test_file_only_resolves_from_file_in_both_modes(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.delenv("VALUE", raising=False)
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        assert Config.load(env_dir=tmp_path).value == "from_file"
        assert Config.load(env_dir=tmp_path, override=True).value == "from_file"

    def test_both_set_env_wins_by_default(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("VALUE", "from_env")
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        assert Config.load(env_dir=tmp_path).value == "from_env"

    def test_both_set_file_wins_with_override_true(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("VALUE", "from_env")
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        assert Config.load(env_dir=tmp_path, override=True).value == "from_file"

    def test_neither_set_falls_back_to_field_default(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.delenv("VALUE", raising=False)

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        assert Config.load(env_dir=tmp_path).value == "default"

    @pytest.mark.parametrize(
        ("override", "env_val", "file_val", "expected_source"),
        [
            (False, "", "8080", "process env"),
            (False, "   ", "8080", "process env"),
            (True, "8080", "", "dotfile layer"),
        ],
        ids=[
            "override_false_env_empty_masks_file",
            "override_false_env_whitespace_masks_file",
            "override_true_file_empty_masks_env",
        ],
    )
    def test_empty_winning_layer_masks_losing_layer_and_logs_default_fallback(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        override: bool,
        env_val: str,
        file_val: str,
        expected_source: str,
    ) -> None:
        """Presence wins first; an empty winning scalar masks lower layers and logs default fallback."""
        monkeypatch.setenv("PORT", env_val)
        (tmp_path / ".env").write_text(f"PORT={file_val}\n")

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        with caplog.at_level(logging.DEBUG, logger="dotenvmodel"):
            config = Config.load(env_dir=tmp_path, override=override)

        assert config.port == 8000
        port_records = [
            r.message for r in caplog.records if r.levelno == logging.DEBUG and "PORT" in r.message
        ]
        assert len(port_records) >= 2
        assert expected_source in port_records[0]
        assert "default" in port_records[1].lower()
        assert "8000" not in port_records[1]
        assert "8080" not in port_records[1]

    @pytest.mark.parametrize(
        ("override", "env_val", "file_val"),
        [
            (False, "", "8080"),
            (False, "   ", "8080"),
            (True, "8080", ""),
        ],
        ids=[
            "override_false_env_empty_masks_file",
            "override_false_env_whitespace_masks_file",
            "override_true_file_empty_masks_env",
        ],
    )
    def test_empty_winning_layer_masks_losing_layer_for_required_field(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        override: bool,
        env_val: str,
        file_val: str,
    ) -> None:
        """Presence wins first; an empty winning scalar raises MissingFieldError instead of falling through."""
        monkeypatch.setenv("PORT", env_val)
        (tmp_path / ".env").write_text(f"PORT={file_val}\n")

        class Config(DotEnvConfig):
            port: int = Field()

        with pytest.raises(MissingFieldError):
            Config.load(env_dir=tmp_path, override=override)

    @pytest.mark.parametrize("strip_strings", [False, True], ids=["default_strip", "class_strip"])
    def test_whitespace_only_winning_layer_masks_file_for_optional_field(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, strip_strings: bool
    ) -> None:
        """A whitespace-only process-env value masks a concrete dotfile value and resolves None."""
        monkeypatch.setenv("PORT", "   ")
        (tmp_path / ".env").write_text("PORT=8080\n")
        strip_default = strip_strings

        class Config(DotEnvConfig):
            strip_strings = strip_default

            port: int | None = Field(default=8000)

        assert Config.load(env_dir=tmp_path).port is None


class TestCascadeLayer:
    """Inside the file layer, later (more specific) files win."""

    def test_env_specific_local_file_beats_base_file(self, tmp_path: Path) -> None:
        """A value set in a later file beats the same key set in an earlier
        one. The override policy applies once against the whole merged file
        layer.
        """
        (tmp_path / ".env").write_text("X=base\n")
        (tmp_path / ".env.dev.local").write_text("X=local\n")

        class Config(DotEnvConfig):
            x: str = Field(default="unset")

        assert Config.load(env="dev", env_dir=tmp_path).x == "local"

    def test_full_cascade_most_specific_file_wins(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("X=base\nONLY_BASE=y\n")
        (tmp_path / ".env.local").write_text("X=local_base\nONLY_LOCAL_BASE=z\n")
        (tmp_path / ".env.dev").write_text("X=dev\n")
        (tmp_path / ".env.dev.local").write_text("X=dev_local\n")

        class Config(DotEnvConfig):
            x: str = Field(default="unset")
            only_base: str = Field(default="unset")
            only_local_base: str = Field(default="unset")

        config = Config.load(env="dev", env_dir=tmp_path)
        assert config.x == "dev_local"
        assert config.only_base == "y"
        assert config.only_local_base == "z"


class TestResolveEnvValue:
    """The public cascade resolver shared by ``load()`` and direct callers."""

    @staticmethod
    def _layer(value: str | None) -> DotenvLayer:
        values = {} if value is None else {"VALUE": value}
        return DotenvLayer(values=values, base_dir=Path("/srv"), files=())

    @staticmethod
    def _params(*, override: bool = False, read_environ: bool = True) -> LoadParams:
        return LoadParams(
            env="dev",
            override=override,
            env_dir=Path("/srv"),
            read_dotfiles=True,
            read_environ=read_environ,
            load_local=False,
        )

    @pytest.mark.parametrize(
        ("override", "env_value", "file_value", "expected"),
        [
            pytest.param(False, "from_env", "from_file", "from_env", id="env-wins-by-default"),
            pytest.param(True, "from_env", "from_file", "from_file", id="file-wins-with-override"),
            pytest.param(False, "from_env", None, "from_env", id="env-only"),
            pytest.param(True, "from_env", None, "from_env", id="env-only-with-override"),
            pytest.param(False, None, "from_file", "from_file", id="file-only"),
            pytest.param(True, None, "from_file", "from_file", id="file-only-with-override"),
            pytest.param(False, None, None, None, id="unset-everywhere"),
            pytest.param(True, None, None, None, id="unset-everywhere-with-override"),
        ],
    )
    def test_precedence_matrix(
        self,
        override: bool,
        env_value: str | None,
        file_value: str | None,
        expected: str | None,
    ) -> None:
        environ = {} if env_value is None else {"VALUE": env_value}

        resolved = resolve_env_value(
            "VALUE",
            dotenv_layer=self._layer(file_value),
            override=override,
            environ=environ,
        )

        assert resolved == expected

    def test_empty_env_value_is_present_and_beats_the_file_layer(self) -> None:
        """An empty string is a value, not a missing layer — `or` would silently pick the file."""
        resolved = resolve_env_value(
            "VALUE",
            dotenv_layer=self._layer("from_file"),
            environ={"VALUE": ""},
        )

        assert resolved == ""

    def test_empty_file_value_wins_with_override(self) -> None:
        resolved = resolve_env_value(
            "VALUE",
            dotenv_layer=self._layer(""),
            override=True,
            environ={"VALUE": "from_env"},
        )

        assert resolved == ""

    def test_read_environ_false_ignores_the_mapping_entirely(self) -> None:
        resolved = resolve_env_value(
            "VALUE",
            dotenv_layer=self._layer("from_file"),
            read_environ=False,
            environ={"VALUE": "from_env"},
        )

        assert resolved == "from_file"

    def test_read_environ_false_does_not_access_the_supplied_mapping(self) -> None:
        class UnreadableMapping(Mapping[str, str]):
            def __getitem__(self, key: str) -> str:
                raise AssertionError("the excluded environment mapping was read")

            def __iter__(self) -> Iterator[str]:
                return iter(("VALUE",))

            def __len__(self) -> int:
                return 1

        resolved = resolve_env_value(
            "VALUE",
            dotenv_layer=self._layer("from_file"),
            read_environ=False,
            environ=UnreadableMapping(),
        )

        assert resolved == "from_file"

    def test_read_environ_false_without_a_layer_returns_none(self) -> None:
        assert resolve_env_value("VALUE", read_environ=False, environ={"VALUE": "from_env"}) is None

    def test_override_is_moot_when_the_process_env_is_excluded(self) -> None:
        layer = self._layer("from_file")
        environ = {"VALUE": "from_env"}

        assert (
            resolve_env_value(
                "VALUE", dotenv_layer=layer, override=False, read_environ=False, environ=environ
            )
            == "from_file"
        )
        assert (
            resolve_env_value(
                "VALUE", dotenv_layer=layer, override=True, read_environ=False, environ=environ
            )
            == "from_file"
        )

    def test_params_supply_the_override_and_read_environ_defaults(self) -> None:
        resolved = resolve_env_value(
            "VALUE",
            dotenv_layer=self._layer("from_file"),
            params=self._params(override=True, read_environ=True),
            environ={"VALUE": "from_env"},
        )

        assert resolved == "from_file"

    def test_params_can_exclude_the_process_environment(self) -> None:
        resolved = resolve_env_value(
            "VALUE",
            dotenv_layer=self._layer("from_file"),
            params=self._params(read_environ=False),
            environ={"VALUE": "from_env"},
        )

        assert resolved == "from_file"

    def test_explicit_arguments_beat_params(self) -> None:
        resolved = resolve_env_value(
            "VALUE",
            dotenv_layer=self._layer("from_file"),
            params=self._params(override=True, read_environ=False),
            override=False,
            read_environ=True,
            environ={"VALUE": "from_env"},
        )

        assert resolved == "from_env"

    def test_explicit_environ_mapping_replaces_os_environ(self, monkeypatch) -> None:
        """The mapping is the whole process-env layer, not an overlay on os.environ."""
        monkeypatch.setenv("VALUE", "from_process")

        assert resolve_env_value("VALUE", environ={}) is None
        assert resolve_env_value("VALUE", environ={"VALUE": "from_mapping"}) == "from_mapping"

    def test_logs_the_winning_source_but_never_the_value(self, caplog) -> None:
        caplog.set_level(logging.DEBUG, logger="dotenvmodel")

        resolve_env_value("API_TOKEN", environ={"API_TOKEN": "super-secret-value"})

        assert "API_TOKEN: resolved from process env" in caplog.text
        assert "super-secret-value" not in caplog.text

    def test_logs_an_unset_variable_without_a_value(self, caplog) -> None:
        caplog.set_level(logging.DEBUG, logger="dotenvmodel")

        assert resolve_env_value("VALUE", environ={}) is None

        assert "VALUE: unset in every layer" in caplog.text


class TestReadDotfilesFalse:
    """read_dotfiles=False skips the cascade entirely: no probing, no report, no missing-dir error."""

    def test_missing_env_dir_does_not_raise(self, monkeypatch) -> None:
        monkeypatch.delenv("VALUE", raising=False)

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        config = Config.load(env_dir=Path("/nonexistent/hermetic"), read_dotfiles=False)
        assert config.value == "default"

    def test_dotenv_read_dotfiles_false_skips_a_missing_env_dir(self, monkeypatch) -> None:
        """The env-var tier reaches the reader the same way the explicit argument does."""
        monkeypatch.setenv("DOTENV_READ_DOTFILES", "false")
        monkeypatch.delenv("VALUE", raising=False)

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        config = Config.load(env_dir=Path("/nonexistent/hermetic"))

        assert config.value == "default"
        assert config.loaded_with().read_dotfiles is False

    def test_no_env_files_found_message_is_suppressed(self, tmp_path: Path, caplog) -> None:
        """An empty-but-existing dir would log INFO if dotfiles were read; this load must not."""

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        with caplog.at_level(logging.INFO, logger="dotenvmodel"):
            config = Config.load(env_dir=tmp_path, read_dotfiles=False)

        assert config.value == "default"
        assert not any("No .env files found" in r.message for r in caplog.records)
        assert not any(r.levelno >= logging.WARNING for r in caplog.records)

    def test_values_come_from_env_and_defaults_only(self, tmp_path: Path, monkeypatch) -> None:
        (tmp_path / ".env").write_text("VALUE=from_file\n")
        monkeypatch.delenv("VALUE", raising=False)

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        assert Config.load(env_dir=tmp_path, read_dotfiles=False).value == "default"

        monkeypatch.setenv("VALUE", "from_env")
        assert Config.load(env_dir=tmp_path, read_dotfiles=False).value == "from_env"

    def test_override_is_moot_without_files(self, tmp_path: Path, monkeypatch) -> None:
        """With no file layer there is nothing for override to promote — the env var wins anyway."""
        monkeypatch.setenv("VALUE", "from_env")
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        config = Config.load(env_dir=tmp_path, read_dotfiles=False, override=True)
        assert config.value == "from_env"


class TestLoadFromDictLogging:
    """load_from_dict() reads no dotfiles and emits no load-level log records."""

    def test_successful_load_from_dict_emits_no_records(self, caplog, monkeypatch) -> None:
        monkeypatch.setattr(logging.getLogger("dotenvmodel"), "propagate", True)

        class Config(DotEnvConfig):
            value: str = Field()

        with caplog.at_level(logging.DEBUG, logger="dotenvmodel"):
            config = Config.load_from_dict({"VALUE": "from_dict"})

        assert config.value == "from_dict"
        assert not any(
            record.name == "dotenvmodel" or record.name.startswith("dotenvmodel.")
            for record in caplog.records
        )


class TestReadEnvironFalse:
    """read_environ=False excludes the process environment as a value source: dotfiles and defaults only."""

    def test_env_var_excluded_the_dotfile_value_wins_in_both_modes(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """The WSL NAME repro shape: a monkeypatched env var must not beat the .env value."""
        monkeypatch.setenv("VALUE", "from_env")
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        default_mode = Config.load(env_dir=tmp_path, read_environ=False)
        assert default_mode.value == "from_file"

        override_mode = Config.load(env_dir=tmp_path, read_environ=False, override=True)
        assert override_mode.value == "from_file"

    def test_var_only_in_the_process_env_falls_back_to_the_field_default(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("VALUE", "from_env")
        (tmp_path / ".env").write_text("OTHER=also_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        assert Config.load(env_dir=tmp_path, read_environ=False).value == "default"

    def test_override_is_moot_without_the_process_env(self, tmp_path: Path, monkeypatch) -> None:
        """With the process env excluded there is nothing for override to demote — the file wins anyway."""
        monkeypatch.setenv("VALUE", "from_env")
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        config = Config.load(env_dir=tmp_path, read_environ=False, override=True)
        assert config.value == "from_file"

    def test_selector_channel_still_resolves_env_from_the_process_env(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """ENV keeps selecting `.env.{env}` files with `read_environ=False`.

        The selector is load behavior, not a field value: excluding the
        process environment as a value source must not change which
        files are read.
        """
        monkeypatch.setenv("ENV", "prod")
        (tmp_path / ".env.prod").write_text("VALUE=from_prod_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        assert Config.load(env_dir=tmp_path, read_environ=False).value == "from_prod_file"


class TestEnvVarTier:
    """Behavior knobs: explicit argument > DOTENV_* env var > default."""

    def test_dotenv_override_flips_precedence(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("DOTENV_OVERRIDE", "true")
        monkeypatch.setenv("VALUE", "from_env")
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        assert Config.load(env_dir=tmp_path).value == "from_file"

    def test_explicit_argument_beats_env_var(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("DOTENV_OVERRIDE", "true")
        monkeypatch.setenv("VALUE", "from_env")
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        assert Config.load(env_dir=tmp_path, override=False).value == "from_env"

    def test_invalid_boolean_env_var_warns_and_uses_default(
        self, tmp_path: Path, monkeypatch, caplog
    ) -> None:
        monkeypatch.setenv("DOTENV_OVERRIDE", "banana")
        monkeypatch.setenv("VALUE", "from_env")
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = Config.load(env_dir=tmp_path)

        assert config.value == "from_env"  # default override=False held
        assert any("DOTENV_OVERRIDE" in r.message for r in caplog.records)
        assert "banana" not in caplog.text

    def test_dotenv_read_dotfiles_false_skips_files(
        self, tmp_path: Path, monkeypatch, caplog
    ) -> None:
        monkeypatch.setenv("DOTENV_READ_DOTFILES", "false")
        monkeypatch.delenv("VALUE", raising=False)
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        with caplog.at_level(logging.INFO, logger="dotenvmodel"):
            config = Config.load(env_dir=tmp_path)

        assert config.value == "default"
        assert not any("No .env files found" in r.message for r in caplog.records)

    def test_dotenv_read_environ_false_excludes_the_process_env(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("DOTENV_READ_ENVIRON", "false")
        monkeypatch.setenv("VALUE", "from_env")
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        assert Config.load(env_dir=tmp_path).value == "from_file"

    def test_explicit_read_environ_beats_the_env_var(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("DOTENV_READ_ENVIRON", "false")
        monkeypatch.setenv("VALUE", "from_env")
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        assert Config.load(env_dir=tmp_path, read_environ=True).value == "from_env"

    def test_invalid_dotenv_read_environ_warns_and_uses_default(
        self, tmp_path: Path, monkeypatch, caplog
    ) -> None:
        monkeypatch.setenv("DOTENV_READ_ENVIRON", "banana")
        monkeypatch.setenv("VALUE", "from_env")
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = Config.load(env_dir=tmp_path)

        assert config.value == "from_env"  # default read_environ=True held
        assert any("DOTENV_READ_ENVIRON" in r.message for r in caplog.records)
        assert "banana" not in caplog.text


class TestLoadLocalRule:
    """.local files are skipped by default when env is "test".

    Extends the Next.js/dotenv-flow rule (which skips only .env.local in
    test) to all .local files — a gitignored .env.test.local must not
    decide test outcomes either.
    """

    @staticmethod
    def _write_test_cascade(tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("X=base\n")
        (tmp_path / ".env.local").write_text("X=local_base\n")
        (tmp_path / ".env.test").write_text("X=test\n")
        (tmp_path / ".env.test.local").write_text("X=test_local\n")

    def test_test_env_skips_local_files_by_default(self, tmp_path: Path) -> None:
        self._write_test_cascade(tmp_path)

        class Config(DotEnvConfig):
            x: str = Field(default="unset")

        assert Config.load(env="test", env_dir=tmp_path).x == "test"

    def test_dotenv_load_local_true_re_includes_local_files(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        self._write_test_cascade(tmp_path)
        monkeypatch.setenv("DOTENV_LOAD_LOCAL", "true")

        class Config(DotEnvConfig):
            x: str = Field(default="unset")

        assert Config.load(env="test", env_dir=tmp_path).x == "test_local"

    def test_load_local_true_re_includes_local_files(self, tmp_path: Path) -> None:
        self._write_test_cascade(tmp_path)

        class Config(DotEnvConfig):
            x: str = Field(default="unset")

        assert Config.load(env="test", env_dir=tmp_path, load_local=True).x == "test_local"

    def test_dev_env_reads_local_files_by_default(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("X=base\n")
        (tmp_path / ".env.local").write_text("X=local_base\n")

        class Config(DotEnvConfig):
            x: str = Field(default="unset")

        assert Config.load(env="dev", env_dir=tmp_path).x == "local_base"

    def test_load_local_false_excludes_local_files_in_dev(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("X=base\n")
        (tmp_path / ".env.local").write_text("X=local_base\n")
        (tmp_path / ".env.dev").write_text("X=dev\n")
        (tmp_path / ".env.dev.local").write_text("X=dev_local\n")

        class Config(DotEnvConfig):
            x: str = Field(default="unset")

        assert Config.load(env="dev", env_dir=tmp_path, load_local=False).x == "dev"

    def test_invalid_dotenv_load_local_warns_and_uses_default(
        self, tmp_path: Path, monkeypatch, caplog
    ) -> None:
        (tmp_path / ".env").write_text("X=base\n")
        (tmp_path / ".env.test.local").write_text("X=test_local\n")
        monkeypatch.setenv("DOTENV_LOAD_LOCAL", "banana")

        class Config(DotEnvConfig):
            x: str = Field(default="unset")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = Config.load(env="test", env_dir=tmp_path)

        assert config.x == "base"  # the env="test" auto rule held
        assert any("DOTENV_LOAD_LOCAL" in r.message for r in caplog.records)
        assert "banana" not in caplog.text


class TestLoadParamsRecording:
    """loaded_with() reports the resolved LoadParams; it raises when there is nothing to report."""

    def test_records_resolved_values_from_env_var_tier(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("ENV", "staging")
        monkeypatch.setenv("DOTENV_DIR", str(tmp_path))

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        config = Config.load()
        assert config.loaded_with() == LoadParams(
            env="staging",
            override=False,
            env_dir=tmp_path,
            read_dotfiles=True,
            load_local=True,
            read_environ=True,
        )

    def test_records_test_env_auto_local_rule(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            value: str = Field(default="x")

        config = Config.load(env="test", env_dir=tmp_path)
        params = config.loaded_with()
        assert params.env == "test"
        assert params.load_local is False

    def test_records_read_environ(self, tmp_path: Path) -> None:
        """True is the default recording; an explicit False is recorded as asked."""

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        default_recording = Config.load(env_dir=tmp_path).loaded_with()
        explicit_recording = Config.load(env_dir=tmp_path, read_environ=False).loaded_with()
        assert default_recording.read_environ is True
        assert explicit_recording.read_environ is False

    def test_params_equality(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            value: str = Field(default="x")

        first = Config.load(env="dev", env_dir=tmp_path).loaded_with()
        second = Config.load(env="dev", env_dir=tmp_path).loaded_with()
        assert first == second
        assert first != LoadParams(
            env="prod",
            override=False,
            env_dir=tmp_path,
            read_dotfiles=True,
            load_local=True,
            read_environ=True,
        )

    def test_loaded_with_raises_on_never_loaded_instance(self) -> None:
        class NeverLoaded(DotEnvConfig):
            value: str = Field(default="x")

        with pytest.raises(RuntimeError, match=r"NeverLoaded instance was never loaded"):
            NeverLoaded().loaded_with()

    def test_load_params_rejects_positional_construction(self) -> None:
        """Every field is keyword-only, so a future knob cannot silently
        break positional constructions: there are none.
        """
        signature = inspect.signature(LoadParams)
        kinds = {param.kind for param in signature.parameters.values()}
        assert kinds == {inspect.Parameter.KEYWORD_ONLY}


class TestNestedConfigLayer:
    """Nested DotEnvConfig fields resolve against the same dotfile layer as their parent."""

    def test_nested_config_resolves_from_dotenv_layer(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("PARENT_FLAG=parent_file\nNESTED_TOKEN=nested_file\n")

        class Nested(DotEnvConfig):
            env_prefix = "NESTED_"
            token: str = Field(default="unset")

        class Parent(DotEnvConfig):
            env_prefix = "PARENT_"
            flag: str = Field(default="unset")
            nested: Nested

        config = Parent.load(env_dir=tmp_path)
        assert config.flag == "parent_file"
        assert config.nested.token == "nested_file"
        assert "NESTED_TOKEN" not in os.environ  # resolved, never injected

    def test_override_policy_threads_into_nested_config(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("NESTED_TOKEN", "nested_env")
        (tmp_path / ".env").write_text("NESTED_TOKEN=nested_file\n")

        class Nested(DotEnvConfig):
            env_prefix = "NESTED_"
            token: str = Field(default="unset")

        class Parent(DotEnvConfig):
            nested: Nested

        assert Parent.load(env_dir=tmp_path).nested.token == "nested_env"
        assert Parent.load(env_dir=tmp_path, override=True).nested.token == "nested_file"

    def test_read_environ_threads_into_nested_config(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("NESTED_TOKEN", "nested_env")
        (tmp_path / ".env").write_text("NESTED_TOKEN=nested_file\n")

        class Nested(DotEnvConfig):
            env_prefix = "NESTED_"
            token: str = Field(default="unset")

        class Parent(DotEnvConfig):
            nested: Nested

        assert Parent.load(env_dir=tmp_path).nested.token == "nested_env"
        assert Parent.load(env_dir=tmp_path, read_environ=False).nested.token == "nested_file"

    def test_reload_resolves_nested_from_updated_files(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("NESTED_TOKEN=v1\n")

        class Nested(DotEnvConfig):
            env_prefix = "NESTED_"
            token: str = Field(default="unset")

        class Parent(DotEnvConfig):
            nested: Nested

        config = Parent.load(env_dir=tmp_path)
        assert config.nested.token == "v1"

        (tmp_path / ".env").write_text("NESTED_TOKEN=v2\n")
        config.reload()
        assert config.nested.token == "v2"


class TestCachedDisagreement:
    """cached()'s warm-path warning compares the resolved LoadParams, including the new knobs."""

    def test_read_dotfiles_disagreement_warns(self, caplog) -> None:
        class Config(DotEnvConfig):
            value: str = Field(default="x")

        Config.cached(read_dotfiles=False)

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            Config.cached(read_dotfiles=True)

        assert any("arguments were ignored" in r.message for r in caplog.records)

    def test_read_environ_disagreement_warns(self, caplog) -> None:
        class Config(DotEnvConfig):
            value: str = Field(default="x")

        Config.cached(read_environ=False)

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            Config.cached(read_environ=True)

        assert any("arguments were ignored" in r.message for r in caplog.records)

    def test_load_local_disagreement_warns(self, tmp_path: Path, caplog) -> None:
        class Config(DotEnvConfig):
            value: str = Field(default="x")

        Config.cached(env="test", env_dir=tmp_path)  # load_local auto-resolves to False

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            Config.cached(env="test", env_dir=tmp_path, load_local=True)

        assert any("arguments were ignored" in r.message for r in caplog.records)

    def test_disagreement_warning_presents_resolved_vs_recorded(
        self, tmp_path: Path, caplog
    ) -> None:
        """The warning compares the call's resolved configuration against the cache's
        recorded LoadParams — neither tuple is the caller's raw arguments."""

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        Config.cached(env="test", env_dir=tmp_path)  # load_local auto-resolves to False

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            Config.cached(env="test", env_dir=tmp_path, load_local=True)

        warnings = [r for r in caplog.records if "cached() called" in r.message]
        assert len(warnings) == 1
        message = warnings[0].message
        assert "resolved configuration" in message
        assert "LoadParams recorded on the cached instance" in message
        assert "arguments were ignored" in message

    def test_matching_arguments_stay_silent(self, tmp_path: Path, caplog) -> None:
        class Config(DotEnvConfig):
            value: str = Field(default="x")

        Config.cached(env="test", env_dir=tmp_path)

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            caplog.clear()
            Config.cached(env="test", env_dir=tmp_path)
            Config.cached(env="test", env_dir=tmp_path, load_local=False)

        assert list(caplog.records) == []

    def test_matching_read_environ_stays_silent(self, caplog) -> None:
        class Config(DotEnvConfig):
            value: str = Field(default="x")

        Config.cached(read_environ=False)

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            caplog.clear()
            Config.cached(read_environ=False)

        assert list(caplog.records) == []

    def test_override_installed_dict_instance_is_returned_without_judging(
        self, monkeypatch
    ) -> None:
        """cached() inside a cached_override() block must keep working with a dict-loaded instance.

        loaded_with() raises on instances that never went through an
        environment load; the warm path must not let that escape — an
        override-installed instance has no recorded params to disagree
        with, so it is returned as-is.
        """
        monkeypatch.setenv("VALUE", "env")

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        override = Config.load_from_dict({"VALUE": "override"})
        with Config.cached_override(override):
            assert Config.cached() is override


class TestReloadReuse:
    """A bare reload() repeats all five recorded load parameters."""

    def test_bare_reload_repeats_read_dotfiles_false(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        config = Config.load(env_dir=tmp_path, read_dotfiles=False)
        assert config.value == "default"
        config.reload()
        assert config.value == "default"  # files still not read

    def test_bare_reload_repeats_read_environ_false_even_after_the_env_var_changes(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        config = Config.load(env_dir=tmp_path, read_environ=False)
        assert config.value == "from_file"

        monkeypatch.setenv("VALUE", "from_env")
        monkeypatch.setenv("DOTENV_READ_ENVIRON", "true")
        config.reload()
        assert config.value == "from_file"  # the process env is still excluded
        assert config.loaded_with().read_environ is False

    def test_bare_reload_repeats_load_local_skip_for_test_env(self, tmp_path: Path) -> None:
        (tmp_path / ".env.test").write_text("VALUE=from_test\n")
        (tmp_path / ".env.test.local").write_text("VALUE=from_local\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        config = Config.load(env="test", env_dir=tmp_path)
        assert config.value == "from_test"
        config.reload()
        assert config.value == "from_test"  # .env.test.local still skipped

    def test_bare_reload_repeats_override(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("VALUE", "from_env")
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        config = Config.load(env_dir=tmp_path, override=True)
        assert config.value == "from_file"
        config.reload()
        assert config.value == "from_file"  # override=True reused, env var loses again

    def test_bare_reload_repeats_recorded_override_over_env_var_channel(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Recorded params are what reload() repeats — the env-var tier is not re-consulted."""
        monkeypatch.setenv("VALUE", "from_env")
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        config = Config.load(env_dir=tmp_path)  # override=False recorded
        assert config.value == "from_env"

        monkeypatch.setenv("DOTENV_OVERRIDE", "true")
        config.reload()
        assert config.value == "from_env"

    def test_reload_picks_up_env_var_changes_over_files(self, tmp_path: Path, monkeypatch) -> None:
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        config = Config.load(env_dir=tmp_path)
        assert config.value == "from_file"

        monkeypatch.setenv("VALUE", "new_env")
        config.reload()
        assert config.value == "new_env"

    def test_reload_updates_recorded_params(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            value: str = Field(default="default")

        config = Config.load(env="dev", env_dir=tmp_path, read_dotfiles=False)
        config.reload(
            env="prod",
            env_dir=tmp_path,
            override=True,
            read_dotfiles=True,
            load_local=False,
        )
        assert config.loaded_with() == LoadParams(
            env="prod",
            override=True,
            env_dir=tmp_path,
            read_dotfiles=True,
            load_local=False,
            read_environ=True,
        )

        # An explicit read_environ argument overrides the recorded value too.
        config.reload(read_environ=False)
        assert config.loaded_with().read_environ is False

    def test_reload_after_load_from_dict_uses_tier_defaults(self, monkeypatch) -> None:
        """A dict-loaded instance has no recorded params; reload() resolves from the tiers."""
        monkeypatch.setenv("VALUE", "env_value")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        config = Config.load_from_dict({"VALUE": "dict_value"})
        assert config.value == "dict_value"

        config.reload()
        assert config.value == "env_value"
        assert config.loaded_with().env == "dev"


class TestReadEnvFilesUnits:
    """Unit tests for `read_env_files()`, the pure merged-cascade reader."""

    def test_later_files_win_within_the_layer(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("A=1\nB=base\n")
        (tmp_path / ".env.local").write_text("A=2\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)
        assert layer.values == {"A": "2", "B": "base"}
        assert layer.base_dir == tmp_path
        assert layer.files == (tmp_path / ".env", tmp_path / ".env.local")

    def test_bare_keys_are_left_unset(self, tmp_path: Path) -> None:
        """python-dotenv returns None for a bare `KEY`, and its load_dotenv() skips
        such keys entirely — the merged layer leaves them unset rather than "".

        Normalizing them to "" would silently satisfy required fields with an
        empty value python-dotenv itself would never set.
        """
        (tmp_path / ".env").write_text("BARE\nSET=x\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)
        assert layer.values == {"SET": "x"}
        assert "BARE" not in layer.values

    def test_empty_value_with_inline_comment_resolves_to_empty_string(self, tmp_path: Path) -> None:
        """An empty unquoted value followed by an inline comment parses as "".

        Pinned to python-dotenv>=1.2.4 semantics (1.2.3 parsed `# comment` as
        the value). A `#` without leading whitespace remains part of the value.
        """
        (tmp_path / ".env").write_text("KEY= # comment\nOTHER=val # inline\nNOSPACE=#novalue\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)
        assert layer.values == {"KEY": "", "OTHER": "val", "NOSPACE": "#novalue"}

    def test_missing_base_dir_raises_file_not_found(self) -> None:
        with pytest.raises(FileNotFoundError, match="does not exist"):
            read_env_files(env="dev", env_dir=Path("/nonexistent/hermetic"))

    def test_no_files_found_logs_at_info_and_returns_empty_layer(
        self, tmp_path: Path, caplog
    ) -> None:
        """Config supplied entirely by the process environment is a normal deployment.

        Under Python's default WARNING logging the absence must stay silent; the
        record still exists at INFO, symmetric with the success message.
        """
        with caplog.at_level(logging.INFO, logger="dotenvmodel"):
            layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values == {}
        assert layer.files == ()
        missing = [r for r in caplog.records if "No .env files found" in r.message]
        assert len(missing) == 1
        assert missing[0].levelno == logging.INFO
        assert not any(r.levelno >= logging.WARNING for r in caplog.records)

    def test_load_local_false_skips_local_probes(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("A=base\n")
        (tmp_path / ".env.local").write_text("A=local\nB=local_only\n")
        (tmp_path / ".env.dev.local").write_text("C=dev_local_only\n")

        layer = read_env_files(env="dev", env_dir=tmp_path, load_local=False)
        assert layer.values == {"A": "base"}
        assert tmp_path / ".env.local" not in layer.files
        assert tmp_path / ".env.dev.local" not in layer.files

    def test_env_name_resolved_from_env_var(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("ENV", "ci")
        (tmp_path / ".env.ci").write_text("VALUE=ci_file\n")

        layer = read_env_files(env_dir=tmp_path)
        assert layer.values == {"VALUE": "ci_file"}

    def test_env_dir_resolved_from_dotenv_dir(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("DOTENV_DIR", str(tmp_path))
        (tmp_path / ".env").write_text("VALUE=dir_file\n")

        layer = read_env_files(env="dev")
        assert layer.base_dir == tmp_path
        assert layer.values == {"VALUE": "dir_file"}

    def test_never_mutates_os_environ(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("VALUE=from_file\n")
        before = dict(os.environ)

        read_env_files(env="dev", env_dir=tmp_path)

        assert dict(os.environ) == before

    def test_invalid_env_name_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="Invalid environment name"):
            read_env_files(env="../etc", env_dir=Path("."))

    def test_invalid_utf8_logs_file_path_at_info_before_raising(
        self, tmp_path: Path, caplog
    ) -> None:
        env_file = tmp_path / ".env"
        env_file.write_bytes(b"KEY=\xff\xfe\n")

        with (
            caplog.at_level(logging.INFO, logger="dotenvmodel"),
            pytest.raises(UnicodeDecodeError),
        ):
            read_env_files(env="dev", env_dir=tmp_path)

        assert any(
            r.levelno == logging.INFO and str(env_file) in r.getMessage() for r in caplog.records
        )


class TestReadEnvFilesLoadParams:
    """read_env_files() accepts resolved LoadParams and its own read_dotfiles knob."""

    @staticmethod
    def _params(
        env_dir: Path,
        *,
        env: str = "dev",
        read_dotfiles: bool = True,
        read_environ: bool = True,
        load_local: bool = False,
    ) -> LoadParams:
        """A resolved record carrying the reader-relevant settings for one test."""
        return LoadParams(
            env=env,
            override=False,
            env_dir=env_dir,
            read_dotfiles=read_dotfiles,
            read_environ=read_environ,
            load_local=load_local,
        )

    def test_params_supply_env_env_dir_and_load_local(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("A=base\n")
        (tmp_path / ".env.local").write_text("B=local\n")
        (tmp_path / ".env.ci").write_text("C=ci\n")

        layer = read_env_files(params=self._params(tmp_path, env="ci", load_local=True))

        assert layer.base_dir == tmp_path
        assert layer.values == {"A": "base", "B": "local", "C": "ci"}
        assert layer.files == (
            tmp_path / ".env",
            tmp_path / ".env.local",
            tmp_path / ".env.ci",
        )

    def test_params_supply_read_environ_false(self, tmp_path: Path, monkeypatch) -> None:
        """A recorded read_environ=False keeps the process env out of interpolation."""
        monkeypatch.setenv("HOST", "db.internal")
        (tmp_path / ".env").write_text("URL=postgres://${HOST}/app\n")

        layer = read_env_files(params=self._params(tmp_path, read_environ=False))

        assert layer.values["URL"] == "postgres:///app"

    def test_explicit_keywords_beat_params(self, tmp_path: Path) -> None:
        """An explicit keyword overrides one recorded setting; the rest still come from params."""
        params_dir = tmp_path / "from_params"
        params_dir.mkdir()
        (params_dir / ".env").write_text("A=params\n")
        explicit_dir = tmp_path / "explicit"
        explicit_dir.mkdir()
        (explicit_dir / ".env").write_text("A=explicit\n")

        params = self._params(params_dir, read_dotfiles=False)

        assert read_env_files(params=params).values == {}
        layer = read_env_files(params=params, env_dir=explicit_dir, read_dotfiles=True)
        assert layer.base_dir == explicit_dir
        assert layer.values == {"A": "explicit"}

    def test_explicit_env_load_local_and_read_environ_beat_params(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOST", "from-process")
        (tmp_path / ".env").write_text("BASE=base\nURL=${HOST}\n")
        (tmp_path / ".env.local").write_text("LOCAL=excluded\n")
        (tmp_path / ".env.recorded").write_text("SOURCE=recorded\n")
        (tmp_path / ".env.explicit").write_text("SOURCE=explicit\n")
        params = self._params(tmp_path, env="recorded", load_local=True, read_environ=False)

        layer = read_env_files(params=params, env="explicit", load_local=False, read_environ=True)

        assert layer.values == {
            "BASE": "base",
            "URL": "from-process",
            "SOURCE": "explicit",
        }
        assert layer.files == (tmp_path / ".env", tmp_path / ".env.explicit")

    @pytest.mark.parametrize(
        ("ambient", "recorded", "explicit", "expected"),
        [
            ("false", True, None, True),
            ("true", False, None, False),
            ("false", False, True, True),
            ("true", True, False, False),
        ],
        ids=[
            "params_true_beats_ambient_false",
            "params_false_beats_ambient_true",
            "explicit_true_beats_params_and_ambient_false",
            "explicit_false_beats_params_and_ambient_true",
        ],
    )
    def test_read_dotfiles_precedence_across_params_and_ambient_tiers(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        ambient: str,
        recorded: bool,
        explicit: bool | None,
        expected: bool,
    ) -> None:
        monkeypatch.setenv("DOTENV_READ_DOTFILES", ambient)
        (tmp_path / ".env").write_text("A=file\n")
        params = self._params(tmp_path, read_dotfiles=recorded)

        layer = read_env_files(params=params, read_dotfiles=explicit)

        assert layer.values == ({"A": "file"} if expected else {})

    def test_ambient_read_dotfiles_false_is_honoured(
        self, tmp_path: Path, monkeypatch, caplog
    ) -> None:
        """Without a kwarg or params, the reader honours DOTENV_READ_DOTFILES itself."""
        monkeypatch.setenv("DOTENV_READ_DOTFILES", "false")
        missing_dir = tmp_path / "missing"

        with caplog.at_level(logging.DEBUG, logger="dotenvmodel"):
            layer = read_env_files(env="dev", env_dir=missing_dir)

        assert layer.values == {}
        assert layer.files == ()
        assert layer.base_dir == missing_dir
        skip_records = [r for r in caplog.records if "Dotfile reading disabled" in r.message]
        assert [r.levelno for r in skip_records] == [logging.DEBUG]

    def test_read_dotfiles_false_returns_empty_layer_with_shared_views(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".env").write_text("A=x\n")

        layer = read_env_files(env="dev", env_dir=tmp_path, read_dotfiles=False)

        assert layer.values == {}
        assert layer.files == ()
        assert layer.values is layer.raw_values

    @pytest.mark.parametrize("kind", ["missing", "file"])
    def test_read_dotfiles_false_skips_the_directory_check(self, tmp_path: Path, kind: str) -> None:
        """A dotfile-free deployment may point env_dir at anything; neither case raises."""
        if kind == "missing":
            env_dir = tmp_path / "missing"
        else:
            env_dir = tmp_path / ".env"
            env_dir.write_text("A=x\n")

        layer = read_env_files(env_dir=env_dir, read_dotfiles=False)

        assert layer.values == {}
        assert layer.files == ()
        assert layer.base_dir == env_dir

    def test_read_dotfiles_false_performs_no_filesystem_checks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".env").write_text("A=file\n")

        def _unexpected_filesystem_access(path: Path) -> bool:
            raise AssertionError(f"Unexpected filesystem access for {path}")

        for method_name in ("is_dir", "exists", "is_file", "is_fifo"):
            monkeypatch.setattr(Path, method_name, _unexpected_filesystem_access)

        layer = read_env_files(env_dir=tmp_path, read_dotfiles=False)

        assert layer.values == {}
        assert layer.files == ()
        assert layer.values is layer.raw_values

    def test_non_load_params_is_rejected(self, tmp_path: Path) -> None:
        """An untyped caller (JSON, a config loader) must fail loudly, not misbehave."""
        with pytest.raises(TypeError, match="LoadParams"):
            read_env_files(env_dir=tmp_path, params={"env": "dev"})  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]  # Deliberately invalid: exercises the runtime guard.

    def test_params_env_name_is_revalidated(self, tmp_path: Path) -> None:
        params = self._params(tmp_path, env="../etc", read_dotfiles=False)

        with pytest.raises(ValueError, match="Invalid environment name"):
            read_env_files(params=params)

    def test_params_relative_env_dir_is_absolutized(self, tmp_path: Path, monkeypatch) -> None:
        """params.env_dir is re-resolved, so a relative spelling follows the cwd."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "conf").mkdir()
        (tmp_path / "conf" / ".env").write_text("A=x\n")

        layer = read_env_files(params=self._params(Path("conf")))

        assert layer.base_dir == tmp_path / "conf"
        assert layer.values == {"A": "x"}

    def test_loaded_with_round_trips_into_read_env_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """read_env_files(params=cfg.loaded_with()) reproduces the config's dotfile layer."""
        monkeypatch.setenv("AMBIENT_HOST", "from-process")
        (tmp_path / ".env").write_text("BASE=base\nURL=https://${AMBIENT_HOST}/api\n")
        (tmp_path / ".env.local").write_text("LOCAL=ignored\n")
        (tmp_path / ".env.staging").write_text("STAGE=staging\n")

        class Config(DotEnvConfig):
            base: str = Field()
            stage: str = Field()
            url: str = Field()

        cfg = Config.load(
            env="staging",
            env_dir=tmp_path,
            load_local=False,
            read_environ=False,
        )

        layer = read_env_files(params=cfg.loaded_with())

        assert layer.base_dir == tmp_path
        assert layer.files == (tmp_path / ".env", tmp_path / ".env.staging")
        assert layer.values == {
            "BASE": cfg.base,
            "STAGE": cfg.stage,
            "URL": cfg.url,
        }
        assert cfg.url == "https:///api"
        assert "LOCAL" not in layer.values


class TestDuplicateKeyWarnings:
    """A within-file duplicate key is reported once; cross-file overrides are not."""

    def test_duplicate_key_warns_once_naming_key_file_and_lines(
        self, tmp_path: Path, caplog
    ) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text(
            "CACHE_ENABLED=false\n# keep me\nOTHER=x\n# and me\nCACHE_ENABLED=true\n"
        )

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values["CACHE_ENABLED"] == "true"
        assert layer.raw_values["CACHE_ENABLED"] == "true"
        duplicate_warnings = [r for r in caplog.records if "Duplicate key" in r.message]
        assert len(duplicate_warnings) == 1
        assert duplicate_warnings[0].name == "dotenvmodel"
        assert duplicate_warnings[0].levelno == logging.WARNING
        assert duplicate_warnings[0].message == (
            f"Duplicate key 'CACHE_ENABLED' in {env_file} (lines 1, 5): "
            "the later definition wins. Remove the duplicate entry."
        )

    @pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
    def test_duplicate_lines_skip_blank_lines_before_assignments(
        self, tmp_path: Path, caplog, newline: str
    ) -> None:
        content = newline.join(["", "FIRST=one", "", "", "SECOND=two", "FIRST=three", ""])
        (tmp_path / ".env").write_bytes(content.encode("utf-8"))

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values == {"FIRST": "three", "SECOND": "two"}
        duplicate_warnings = [r for r in caplog.records if "Duplicate key" in r.message]
        assert len(duplicate_warnings) == 1
        assert "lines 2, 6" in duplicate_warnings[0].message

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param("  KEY=1\nKEY=2\n", id="indented-first-line"),
            pytest.param("\ufeffKEY=1\nKEY=2\n", id="utf8-bom-first-line"),
        ],
    )
    def test_first_line_bom_and_indentation_report_line_one(
        self, tmp_path: Path, caplog, content: str
    ) -> None:
        (tmp_path / ".env").write_text(content, encoding="utf-8")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values == {"KEY": "2"}
        duplicate_warnings = [r for r in caplog.records if "Duplicate key" in r.message]
        assert len(duplicate_warnings) == 1
        assert "lines 1, 2" in duplicate_warnings[0].message

    def test_duplicate_warning_never_includes_either_value(self, tmp_path: Path, caplog) -> None:
        (tmp_path / ".env").write_text("API_TOKEN=s3cr3t-first\nAPI_TOKEN=s3cr3t-second\n")

        with caplog.at_level(logging.DEBUG, logger="dotenvmodel"):
            layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values["API_TOKEN"] == "s3cr3t-second"
        assert any("Duplicate key 'API_TOKEN'" in r.message for r in caplog.records)
        assert "s3cr3t-first" not in caplog.text
        assert "s3cr3t-second" not in caplog.text

    def test_every_definition_line_is_reported_in_appearance_order(
        self, tmp_path: Path, caplog
    ) -> None:
        (tmp_path / ".env").write_text("DUP=1\nX=2\nDUP=3\nY=4\nDUP=5\n")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            read_env_files(env="dev", env_dir=tmp_path)

        duplicate_warnings = [r for r in caplog.records if "Duplicate key" in r.message]
        assert len(duplicate_warnings) == 1
        assert "lines 1, 3, 5" in duplicate_warnings[0].message

    def test_each_duplicated_key_in_a_file_gets_one_warning(self, tmp_path: Path, caplog) -> None:
        (tmp_path / ".env").write_text("A=1\nB=first\nA=2\nB=second\nA=3\n")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values == {"A": "3", "B": "second"}
        duplicate_warnings = [r.message for r in caplog.records if "Duplicate key" in r.message]
        assert len(duplicate_warnings) == 2
        assert any(
            "'A'" in message and "lines 1, 3, 5" in message for message in duplicate_warnings
        )
        assert any("'B'" in message and "lines 2, 4" in message for message in duplicate_warnings)

    def test_duplicate_in_environment_file_warns_for_that_file(
        self, tmp_path: Path, caplog
    ) -> None:
        (tmp_path / ".env").write_text("A=base\n")
        environment_file = tmp_path / ".env.dev"
        environment_file.write_text("A=dev-first\nA=dev-second\n")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values == {"A": "dev-second"}
        duplicate_warnings = [r for r in caplog.records if "Duplicate key" in r.message]
        assert len(duplicate_warnings) == 1
        assert str(environment_file) in duplicate_warnings[0].message
        assert "lines 1, 2" in duplicate_warnings[0].message

    def test_cross_file_override_is_not_a_duplicate(self, tmp_path: Path, caplog) -> None:
        (tmp_path / ".env").write_text("A=base\n")
        (tmp_path / ".env.local").write_text("A=local\n")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values == {"A": "local"}
        assert [r for r in caplog.records if "Duplicate key" in r.message] == []

    def test_quoted_multiline_value_does_not_false_positive(self, tmp_path: Path, caplog) -> None:
        (tmp_path / ".env").write_text('PROMPT="line one\nKEY=not a key\nline two"\nKEY=real\n')

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values["KEY"] == "real"
        assert [r for r in caplog.records if "Duplicate key" in r.message] == []

    @pytest.mark.parametrize(
        ("content", "expected_values"),
        [
            pytest.param("KEY\nKEY=val\n", {"KEY": "val"}, id="bare-then-assigned"),
            pytest.param("KEY\nKEY\n", {}, id="two-bare-keys"),
            pytest.param("# note\nA=1\n", {"A": "1"}, id="comment-line"),
            pytest.param(
                "A=1\nthis is not valid !!!\nB=2\n", {"A": "1", "B": "2"}, id="malformed-line"
            ),
        ],
    )
    def test_non_assignment_lines_are_not_duplicates(
        self, tmp_path: Path, caplog, content: str, expected_values: dict[str, str]
    ) -> None:
        (tmp_path / ".env").write_text(content)

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values == expected_values
        assert [r for r in caplog.records if "Duplicate key" in r.message] == []

    def test_empty_assignments_count_as_duplicates(self, tmp_path: Path, caplog) -> None:
        (tmp_path / ".env").write_text("KEY=\nKEY=value\n")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values == {"KEY": "value"}
        duplicate_warnings = [r for r in caplog.records if "Duplicate key" in r.message]
        assert len(duplicate_warnings) == 1
        assert "lines 1, 2" in duplicate_warnings[0].message

    def test_malformed_line_does_not_hide_a_later_duplicate(self, tmp_path: Path, caplog) -> None:
        (tmp_path / ".env").write_text("A=1\nthis is not valid !!!\nA=2\n")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values == {"A": "2"}
        duplicate_warnings = [r for r in caplog.records if "Duplicate key" in r.message]
        assert len(duplicate_warnings) == 1
        assert "lines 1, 3" in duplicate_warnings[0].message

    def test_export_prefixed_assignment_counts_as_a_duplicate(self, tmp_path: Path, caplog) -> None:
        (tmp_path / ".env").write_text("export KEY=1\nKEY=2\n")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            read_env_files(env="dev", env_dir=tmp_path)

        duplicate_warnings = [r for r in caplog.records if "Duplicate key" in r.message]
        assert len(duplicate_warnings) == 1
        assert "lines 1, 2" in duplicate_warnings[0].message

    def test_missing_tokenizer_module_degrades_without_raising(
        self, tmp_path: Path, monkeypatch, caplog
    ) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text("A=1\nA=2\n")
        monkeypatch.setitem(sys.modules, "dotenv.parser", None)

        with caplog.at_level(logging.DEBUG, logger="dotenvmodel"):
            layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values == {"A": "2"}
        assert [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING and "Duplicate key" in r.message
        ] == []
        assert any(
            r.levelno == logging.DEBUG
            and "Skipping duplicate-key scan" in r.message
            and str(env_file) in r.message
            for r in caplog.records
        )

    def test_directory_named_dotenv_does_not_raise_or_warn(self, tmp_path: Path, caplog) -> None:
        env_dir = tmp_path / ".env"
        env_dir.mkdir()

        with caplog.at_level(logging.INFO, logger="dotenvmodel"):
            layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values == {}
        assert layer.files == (env_dir,)
        assert not any(record.levelno >= logging.WARNING for record in caplog.records)
        assert not any("Reading .env file" in record.message for record in caplog.records)

    @pytest.mark.parametrize("mutation", ["rewrite", "delete"])
    def test_single_snapshot_survives_concurrent_rewrite_or_delete(
        self, tmp_path: Path, monkeypatch, caplog, mutation: str
    ) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text("A=1\nA=2\n")
        real_dotenv_values = loading_module.dotenv_values

        def _mutating_dotenv_values(
            dotenv_path: str | os.PathLike[str] | None = None,
            stream: IO[str] | None = None,
            verbose: bool = False,
            interpolate: bool = True,
            encoding: str | None = "utf-8",
        ) -> dict[str, str | None]:
            if mutation == "rewrite":
                env_file.write_text("B=1\nB=2\n")
            else:
                env_file.unlink()
            return real_dotenv_values(
                dotenv_path=dotenv_path,
                stream=stream,
                verbose=verbose,
                interpolate=interpolate,
                encoding=encoding,
            )

        monkeypatch.setattr(loading_module, "dotenv_values", _mutating_dotenv_values)

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values == {"A": "2"}
        duplicate_warnings = [r for r in caplog.records if "Duplicate key" in r.message]
        assert len(duplicate_warnings) == 1
        assert "'A'" in duplicate_warnings[0].message
        assert "lines 1, 2" in duplicate_warnings[0].message
        assert "'B'" not in duplicate_warnings[0].message

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="mkfifo unavailable")
    def test_fifo_dotenv_is_read_once_and_warns_on_duplicates(self, tmp_path: Path, caplog) -> None:
        fifo_path = tmp_path / ".env"
        os.mkfifo(fifo_path)
        write_error: list[BaseException] = []
        read_error: list[BaseException] = []
        result: list[DotenvLayer] = []

        def _write_fifo() -> None:
            try:
                with fifo_path.open("w", encoding="utf-8") as writer:
                    writer.write("A=1\nA=2\n")
            except BaseException as exc:  # pragma: no cover - surfaced below
                write_error.append(exc)

        def _read_fifo() -> None:
            try:
                result.append(read_env_files(env="dev", env_dir=tmp_path))
            except BaseException as exc:  # pragma: no cover - surfaced below
                read_error.append(exc)

        writer_thread = threading.Thread(target=_write_fifo, daemon=True)
        reader = threading.Thread(target=_read_fifo, daemon=True)
        writer_thread.start()
        try:
            with caplog.at_level("WARNING", logger="dotenvmodel"):
                reader.start()
                reader.join(timeout=5)
        finally:
            writer_thread.join(timeout=5)

        assert not reader.is_alive()
        assert not writer_thread.is_alive()
        if read_error:
            raise read_error[0]
        assert write_error == []
        assert len(result) == 1
        layer = result[0]
        assert layer.values == {"A": "2"}
        duplicate_warnings = [r for r in caplog.records if "Duplicate key" in r.message]
        assert len(duplicate_warnings) == 1
        assert "'A'" in duplicate_warnings[0].message
        assert "lines 1, 2" in duplicate_warnings[0].message

    def test_env_local_deduplicates_cascade_file_and_warns_once(
        self, tmp_path: Path, caplog
    ) -> None:
        local_file = tmp_path / ".env.local"
        local_file.write_text("DUP=1\nDUP=2\n")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            layer = read_env_files(env="local", env_dir=tmp_path)

        assert layer.values == {"DUP": "2"}
        assert layer.files == (local_file,)
        duplicate_warnings = [r for r in caplog.records if "Duplicate key" in r.message]
        assert len(duplicate_warnings) == 1
        assert "'DUP'" in duplicate_warnings[0].message
        assert "lines 1, 2" in duplicate_warnings[0].message

    def test_env_local_with_load_local_false_does_not_log_skip_for_loaded_file(
        self, tmp_path: Path, caplog
    ) -> None:
        local_file = tmp_path / ".env.local"
        local_file.write_text("KEY=from_local_env\n")

        with caplog.at_level(logging.INFO, logger="dotenvmodel"):
            layer = read_env_files(env="local", env_dir=tmp_path, load_local=False)

        assert layer.values == {"KEY": "from_local_env"}
        assert layer.files == (local_file,)
        assert not any(f"Skipping {local_file}:" in r.message for r in caplog.records)


class TestInterpolation:
    """${VAR} references resolve once against the merged layer, then os.environ."""

    def test_single_file_self_reference(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("HOST=localhost\nURL=http://${HOST}:5432\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)
        assert layer.values["URL"] == "http://localhost:5432"

    def test_escaped_reference_stays_literal_in_file_values(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`${{VAR}` survives the file-value pass even when the name is resolvable."""
        monkeypatch.setenv("HOST", "db.internal")
        (tmp_path / ".env").write_text("URL=/srv/${{HOST}/data\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values["URL"] == "/srv/${HOST}/data"

    def test_cross_file_reference_reads_earlier_files_values(self, tmp_path: Path) -> None:
        """A reference resolves against a value defined in an EARLIER cascade file.

        Order matters: the reverse arrangement resolves to "" instead — see
        ``test_cross_file_forward_reference_resolves_to_empty`` below.
        """
        (tmp_path / ".env").write_text("HOST=db.internal\n")
        (tmp_path / ".env.local").write_text("URL=postgres://${HOST}/app\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)
        assert layer.values["URL"] == "postgres://db.internal/app"

    def test_cross_file_forward_reference_resolves_to_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The mirror image of the test above: a reference to a key defined
        in a LATER cascade file does NOT see that file's value.

        `_interpolate` walks the merged mapping in order, seeding its base
        from os.environ and adding each key only once resolved, so a file
        value's reference sees earlier keys only. Merge order and reference
        order are the same ordering, which makes file layout semantically
        load-bearing: swapping which file defines HOST and which consumes it
        changes the result even though the merged key set is identical.

        The forward reference falls through to os.environ, which is why HOST
        is unset here — that fallthrough is the documented behavior, and ""
        is what it produces when the name is absent there too. Note this is
        the FILE-VALUE rule specifically: a `${VAR}` in a string field
        default resolves against the fully merged cascade with no ordering
        restriction (see the string-default interpolation tests).

        Pinned because the failure is silent — `postgres://${HOST}/app`
        becomes `postgres:///app` with no warning. A future refactor that
        split merge and interpolate, or resolved file values in two passes,
        would "fix" this into a behavior change that diverges from
        python-dotenv without any test objecting.
        """
        monkeypatch.delenv("HOST", raising=False)
        # Reversed against the test above: the consumer is now the earlier file.
        (tmp_path / ".env").write_text("URL=postgres://${HOST}/app\n")
        (tmp_path / ".env.local").write_text("HOST=db.internal\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values["URL"] == "postgres:///app"
        assert layer.values["HOST"] == "db.internal"

    def test_merged_layer_beats_process_env_in_the_interpolation_base(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("HOST", "from_env")
        (tmp_path / ".env").write_text("HOST=from_file\nURL=http://${HOST}\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)
        assert layer.values["URL"] == "http://from_file"

    def test_os_environ_is_the_fallback_base(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("EXTRA", "from_env")
        (tmp_path / ".env").write_text("X=prefixed-${EXTRA}\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)
        assert layer.values["X"] == "prefixed-from_env"

    def test_read_environ_false_excludes_os_environ_from_the_file_value_base(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """With read_environ=False the file-value base is the merged dotfiles only: a
        reference defined only in the process environment resolves to "", while an
        earlier-key reference within the cascade still resolves.
        """
        monkeypatch.setenv("EXTRA", "from_env")
        (tmp_path / ".env").write_text("HOST=db.internal\nURL=postgres://${HOST}/app\n")
        (tmp_path / ".env.local").write_text("X=prefixed-${EXTRA}\n")

        layer = read_env_files(env="dev", env_dir=tmp_path, read_environ=False)

        assert layer.values["URL"] == "postgres://db.internal/app"
        assert layer.values["X"] == "prefixed-"

    def test_unresolved_reference_becomes_empty_string(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.delenv("MISSING", raising=False)
        (tmp_path / ".env").write_text("X=${MISSING}-suffix\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)
        assert layer.values["X"] == "-suffix"

    def test_interpolation_is_independent_of_override(self, tmp_path: Path, monkeypatch) -> None:
        """override flips per-field precedence, not the interpolation base.

        HOST resolves from the process env for the field lookup when
        override=False, but URL — read from the file — still interpolates
        against the file layer's HOST in both modes.
        """
        monkeypatch.setenv("HOST", "from_env")
        (tmp_path / ".env").write_text("HOST=from_file\nURL=http://${HOST}\n")

        class Config(DotEnvConfig):
            host: str = Field(default="unset")
            url: str = Field(default="unset")

        default_mode = Config.load(env_dir=tmp_path)
        assert default_mode.host == "from_env"
        assert default_mode.url == "http://from_file"

        override_mode = Config.load(env_dir=tmp_path, override=True)
        assert override_mode.host == "from_file"
        assert override_mode.url == "http://from_file"

    def test_colon_dash_default_used_when_the_variable_is_unset(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.delenv("MISSING", raising=False)
        (tmp_path / ".env").write_text("X=${MISSING:-fallback}\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values["X"] == "fallback"

    def test_colon_dash_default_ignored_when_the_variable_is_set_empty(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """python-dotenv 1.2.3 applies the default only to a MISSING name.

        `Variable.resolve` uses `env.get(name, default)` — plain dict.get —
        so a present-but-empty value wins over the default. This is not the
        POSIX "unset or empty" reading of `:-`; it is what 1.2.3 does.
        """
        monkeypatch.setenv("EMPTY", "")
        (tmp_path / ".env").write_text("X=${EMPTY:-fallback}\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values["X"] == ""

    def test_colon_dash_default_ignored_when_the_variable_is_set(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("PRESENT", "real")
        (tmp_path / ".env").write_text("X=${PRESENT:-fallback}\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values["X"] == "real"

    def test_colon_dash_default_ignored_when_an_earlier_file_sets_the_value_empty(
        self, tmp_path: Path
    ) -> None:
        """The merged layer sits above os.environ in the base — and an empty
        value there wins over the default too (the same dict.get rule).
        """
        (tmp_path / ".env").write_text("EMPTY=\n")
        (tmp_path / ".env.local").write_text("X=${EMPTY:-fallback}\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values["X"] == ""

    def test_bare_dollar_and_shorthand_reference_stay_literal(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """No $VAR shorthand: only the ${...} form is interpolated."""
        monkeypatch.delenv("HOST", raising=False)
        (tmp_path / ".env").write_text("PRICE=costs $5\nSHORTHAND=$HOST not ${HOST}\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values["PRICE"] == "costs $5"
        assert layer.values["SHORTHAND"] == "$HOST not "

    def test_unclosed_reference_stays_literal(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("A=unclosed ${VAR and ${VAR:-x\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values["A"] == "unclosed ${VAR and ${VAR:-x"

    def test_reference_to_a_later_key_resolves_against_the_environ_only(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """The base is built sequentially, exactly like python-dotenv 1.2.3's
        resolve_variables(override=True): each key's already-resolved value
        is overlaid on os.environ as it is produced, so a reference sees
        EARLIER keys (and os.environ) — never a later key's raw value.
        """
        monkeypatch.delenv("LATER", raising=False)
        (tmp_path / ".env").write_text("A=a-${LATER}-b\nLATER=late\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values["A"] == "a--b"
        assert layer.values["LATER"] == "late"


class TestReadEnvFilesInterpolateSwitch:
    """The reader always keeps the pre-interpolation text, and can skip the pass."""

    def test_raw_values_hold_the_text_before_interpolation(self, tmp_path: Path) -> None:
        """The raw snapshot keeps the merged cascade's text before interpolation."""
        (tmp_path / ".env").write_text("HOST=db.internal\nURL=postgres://${HOST}/base\n")
        (tmp_path / ".env.local").write_text("URL=postgres://${HOST}/local\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values["URL"] == "postgres://db.internal/local"
        assert layer.raw_values["URL"] == "postgres://${HOST}/local"
        assert layer.raw_values["HOST"] == "db.internal"

    def test_interpolate_false_skips_the_whole_layer_pass(self, tmp_path: Path) -> None:
        """With the pass skipped, both views hold the literal merged text."""
        (tmp_path / ".env").write_text("HOST=db.internal\nURL=postgres://${HOST}/app\n")

        layer = read_env_files(env="dev", env_dir=tmp_path, interpolate=False)

        assert layer.values["URL"] == "postgres://${HOST}/app"
        assert layer.raw_values["URL"] == "postgres://${HOST}/app"

    def test_interpolate_false_still_merges_the_cascade(self, tmp_path: Path) -> None:
        """Skipping interpolation does not weaken the later-file-wins merge."""
        (tmp_path / ".env").write_text("A=base\n")
        (tmp_path / ".env.dev").write_text("A=dev-${X}\n")

        layer = read_env_files(env="dev", env_dir=tmp_path, interpolate=False)

        assert layer.values["A"] == "dev-${X}"

    def test_raw_text_does_not_affect_layer_equality(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The raw snapshot is bookkeeping: two layers with equal merged values are equal."""
        monkeypatch.delenv("MISSING", raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text("A=xy\n")
        resolved = read_env_files(env="dev", env_dir=tmp_path)

        env_file.write_text("A=x${MISSING}y\n")
        templated = read_env_files(env="dev", env_dir=tmp_path)

        assert templated.values == resolved.values
        assert templated.raw_values != resolved.raw_values
        assert templated == resolved


class TestResolveEnvValueInterpolation:
    """`resolve_env_value()` reads a dotfile layer in either interpolated or raw view."""

    def test_reads_the_interpolated_value(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("HOST=db.internal\nURL=postgres://${HOST}/app\n")
        layer = read_env_files(env="dev", env_dir=tmp_path)

        assert (
            resolve_env_value("URL", dotenv_layer=layer, read_environ=False)
            == "postgres://db.internal/app"
        )

    def test_reads_the_raw_text_when_interpolation_is_disabled(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("HOST=db.internal\nURL=postgres://${HOST}/app\n")
        layer = read_env_files(env="dev", env_dir=tmp_path)

        assert (
            resolve_env_value("URL", dotenv_layer=layer, read_environ=False, interpolate=False)
            == "postgres://${HOST}/app"
        )

    def test_raw_view_keeps_present_empty_and_absent_keys_distinct(self, tmp_path: Path) -> None:
        """The raw view keeps a present empty value, an absent key, and raw text distinct."""
        (tmp_path / ".env").write_text("HOST=db.internal\nURL=postgres://${HOST}/app\nEMPTY=\n")
        layer = read_env_files(env="dev", env_dir=tmp_path)

        assert (
            resolve_env_value("EMPTY", dotenv_layer=layer, read_environ=False, interpolate=False)
            == ""
        )
        assert (
            resolve_env_value("ABSENT", dotenv_layer=layer, read_environ=False, interpolate=False)
            is None
        )
        assert (
            resolve_env_value("URL", dotenv_layer=layer, read_environ=False, interpolate=False)
            == "postgres://${HOST}/app"
        )

    def test_missing_key_returns_none(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("OTHER=1\n")
        layer = read_env_files(env="dev", env_dir=tmp_path)

        assert resolve_env_value("ABSENT", dotenv_layer=layer, read_environ=False) is None

    def test_no_layer_returns_none(self) -> None:
        """A load that read no dotfiles has no dotfile value to offer."""
        assert resolve_env_value("ANYTHING", dotenv_layer=None, read_environ=False) is None

    def test_hand_built_layer_without_raw_values_uses_values_when_interpolation_is_disabled(
        self,
    ) -> None:
        """A hand-built layer omitting raw_values treats values as its literal view."""
        layer = DotenvLayer(
            values={"TOKEN": "${RAW}", "EMPTY": ""},
            base_dir=Path("."),
            files=(),
        )

        assert (
            resolve_env_value("TOKEN", dotenv_layer=layer, read_environ=False, interpolate=False)
            == "${RAW}"
        )
        assert (
            resolve_env_value("EMPTY", dotenv_layer=layer, read_environ=False, interpolate=False)
            == ""
        )
        assert (
            resolve_env_value("ABSENT", dotenv_layer=layer, read_environ=False, interpolate=False)
            is None
        )

    def test_hand_built_layer_feeds_opted_out_config_fields_through_load(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Opted-out config fields use a hand-built layer's values instead of defaults."""
        import dotenvmodel.config as config_module

        monkeypatch.delenv("TOKEN", raising=False)
        monkeypatch.delenv("EMPTY", raising=False)
        monkeypatch.delenv("ABSENT", raising=False)

        layer = DotenvLayer(
            values={"TOKEN": "${RAW}", "EMPTY": ""},
            base_dir=tmp_path,
            files=(),
        )

        def _fake_read_env_files(*_args: object, **_kwargs: object) -> DotenvLayer:
            return layer

        monkeypatch.setattr(config_module, "read_env_files", _fake_read_env_files)

        class Config(DotEnvConfig):
            token: str = Field(default="fallback", interpolate=False)
            empty: str = Field(default="fallback", interpolate=False)
            absent: str = Field(default="fallback", interpolate=False)

        config = Config.load(env_dir=tmp_path)

        assert config.token == "${RAW}"
        assert config.empty == ""
        assert config.absent == "fallback"


class TestPackageRootExports:
    """The readers, their layer type, and their lookup helper are public at the root."""

    def test_readers_and_their_layer_type_are_importable_from_the_package_root(self) -> None:
        import dotenvmodel
        import dotenvmodel.loading as loading_module

        for name in ("read_env_files", "read_env_file", "DotenvLayer"):
            assert name in dotenvmodel.__all__

        from dotenvmodel import DotenvLayer, read_env_file, read_env_files

        assert read_env_files is loading_module.read_env_files
        assert read_env_file is loading_module.read_env_file
        assert DotenvLayer is loading_module.DotenvLayer

    def test_cascade_and_field_helpers_are_importable_from_the_package_root(self) -> None:
        import dotenvmodel
        import dotenvmodel.fields as fields_module
        import dotenvmodel.loading as loading_module

        for name in ("resolve_env_value", "resolve_load_params", "FieldInfo", "get_env_var_name"):
            assert name in dotenvmodel.__all__

        assert dotenvmodel.resolve_env_value is loading_module.resolve_env_value
        assert dotenvmodel.resolve_load_params is loading_module.resolve_load_params
        assert dotenvmodel.get_env_var_name is loading_module.get_env_var_name
        assert dotenvmodel.FieldInfo is fields_module.FieldInfo


class TestBareKeyParity:
    """A bare `KEY` line is unset in every layer, matching python-dotenv's load_dotenv()."""

    def test_required_field_with_a_bare_key_line_still_raises(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("REQUIRED\n")

        class Config(DotEnvConfig):
            required: str = Field()

        with pytest.raises(MissingFieldError, match="REQUIRED"):
            Config.load(env_dir=tmp_path)

    def test_defaulted_field_with_a_bare_key_line_uses_its_default(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("FLAG\n")

        class Config(DotEnvConfig):
            flag: str = Field(default="fallback")

        assert Config.load(env_dir=tmp_path).flag == "fallback"


class TestLocalRuleCaseInsensitivity:
    """The test-env .local skip matches TEST/Test too, not just lowercase "test"."""

    @staticmethod
    def _write_cascade(tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("X=base\n")
        (tmp_path / ".env.local").write_text("X=local_base\n")
        (tmp_path / ".env.TEST").write_text("X=test\n")
        (tmp_path / ".env.TEST.local").write_text("X=test_local\n")

    def test_uppercase_test_env_skips_local_files_in_load(self, tmp_path: Path) -> None:
        self._write_cascade(tmp_path)

        class Config(DotEnvConfig):
            x: str = Field(default="unset")

        assert Config.load(env="TEST", env_dir=tmp_path).x == "test"

    def test_ambient_uppercase_env_env_var_skips_local_files_in_load(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("ENV", "TEST")
        self._write_cascade(tmp_path)

        class Config(DotEnvConfig):
            x: str = Field(default="unset")

        assert Config.load(env_dir=tmp_path).x == "test"

    def test_reader_skips_local_files_for_uppercase_test_env(self, tmp_path: Path) -> None:
        self._write_cascade(tmp_path)

        layer = read_env_files(env="TEST", env_dir=tmp_path)
        assert layer.values == {"X": "test"}
        assert layer.files == (tmp_path / ".env", tmp_path / ".env.TEST")

    def test_resolve_load_params_auto_rule_is_case_insensitive(self) -> None:
        assert resolve_load_params("Test").load_local is False
        assert resolve_load_params("dev").load_local is True


class TestReaderLoadLocalTier:
    """read_env_files() resolves load_local through the same tiers as load()."""

    @staticmethod
    def _write_test_cascade(tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("X=base\n")
        (tmp_path / ".env.local").write_text("X=local_base\n")
        (tmp_path / ".env.test").write_text("X=test\n")
        (tmp_path / ".env.test.local").write_text("X=test_local\n")

    def test_reader_default_matches_load_for_test_env(self, tmp_path: Path) -> None:
        """The reader resolves `load_local` exactly like `load()` does."""
        self._write_test_cascade(tmp_path)

        layer = read_env_files(env="test", env_dir=tmp_path)
        assert layer.values == {"X": "test"}
        assert layer.files == (tmp_path / ".env", tmp_path / ".env.test")

        class Config(DotEnvConfig):
            x: str = Field(default="unset")

        assert Config.load(env="test", env_dir=tmp_path).x == "test"

    def test_dotenv_load_local_env_var_steers_the_reader(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("DOTENV_LOAD_LOCAL", "true")
        self._write_test_cascade(tmp_path)

        layer = read_env_files(env="test", env_dir=tmp_path)
        assert layer.values["X"] == "test_local"
        assert tmp_path / ".env.test.local" in layer.files

    def test_skipped_local_files_are_logged_with_restore_knobs(
        self, tmp_path: Path, caplog
    ) -> None:
        """A present-but-skipped .local file is named, with both ways to restore it."""
        self._write_test_cascade(tmp_path)

        with caplog.at_level("INFO", logger="dotenvmodel"):
            read_env_files(env="test", env_dir=tmp_path)

        skip_messages = [r.message for r in caplog.records if "Skipping" in r.message]
        assert len(skip_messages) == 2
        assert any(str(tmp_path / ".env.local") in m for m in skip_messages)
        assert any(str(tmp_path / ".env.test.local") in m for m in skip_messages)
        for message in skip_messages:
            assert "load_local=True" in message
            assert "DOTENV_LOAD_LOCAL=true" in message

    def test_no_skip_log_when_no_local_file_exists(self, tmp_path: Path, caplog) -> None:
        (tmp_path / ".env").write_text("X=base\n")

        with caplog.at_level("INFO", logger="dotenvmodel"):
            read_env_files(env="test", env_dir=tmp_path)

        assert not any("load_local=True" in r.message for r in caplog.records)

    def test_reading_a_file_logs_the_reading_wording(self, tmp_path: Path, caplog) -> None:
        """Nothing is injected into the environment anymore — the log says "Reading"."""
        (tmp_path / ".env").write_text("A=1\n")

        with caplog.at_level("INFO", logger="dotenvmodel"):
            read_env_files(env="dev", env_dir=tmp_path)

        assert any(f"Reading .env file: {tmp_path / '.env'}" in r.message for r in caplog.records)


class TestReaderReadEnvironTier:
    """read_env_files() resolves read_environ through the same tiers as load()."""

    def test_dotenv_read_environ_false_steers_the_reader(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("DOTENV_READ_ENVIRON", "false")
        monkeypatch.setenv("EXTRA", "from_env")
        (tmp_path / ".env").write_text("X=prefixed-${EXTRA}\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values["X"] == "prefixed-"

    def test_reader_default_keeps_the_os_environ_base(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("EXTRA", "from_env")
        (tmp_path / ".env").write_text("X=prefixed-${EXTRA}\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values["X"] == "prefixed-from_env"


class TestWarmPathRobustness:
    """A warm cached() never raises and never warns from unresolvable arguments."""

    def test_warm_cached_survives_a_deleted_process_cwd(
        self, tmp_path: Path, monkeypatch, caplog
    ) -> None:
        """Path.cwd() failing (deleted cwd) must not break a call whose arguments are ignored anyway.

        The warm path resolves the caller's arguments only to compare them;
        when resolution itself fails there is nothing to judge — the cached
        instance is returned silently.
        """
        monkeypatch.chdir(tmp_path)

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        first = Config.cached(read_dotfiles=False)

        tmp_path.rmdir()  # the process cwd is now unlinked; Path.cwd() raises

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            caplog.clear()
            second = Config.cached(read_dotfiles=False)

        assert second is first
        assert list(caplog.records) == []

    def test_warm_cached_survives_an_ambient_invalid_env(self, monkeypatch, caplog) -> None:
        monkeypatch.setenv("ENV", "valid-env")

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        first = Config.cached(read_dotfiles=False)

        monkeypatch.setenv("ENV", "../etc")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            caplog.clear()
            second = Config.cached(read_dotfiles=False)

        assert second is first
        assert list(caplog.records) == []

    def test_warm_cached_with_invalid_env_argument_returns_cached_silently(self, caplog) -> None:
        class Config(DotEnvConfig):
            value: str = Field(default="x")

        first = Config.cached(read_dotfiles=False)

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            caplog.clear()
            second = Config.cached(env="../etc", read_dotfiles=False)

        assert second is first
        assert list(caplog.records) == []


class TestEnvDirAbsolutization:
    """resolve_env_dir() returns absolute paths so recorded params stay cwd-stable."""

    def test_explicit_relative_env_dir_is_joined_onto_cwd(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        assert resolve_env_dir(Path("rel")) == tmp_path / "rel"

    def test_relative_dotenv_dir_is_joined_onto_cwd(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("DOTENV_DIR", "rel")
        assert resolve_env_dir(None) == tmp_path / "rel"

    def test_absolutization_is_lexical_not_normalized(self, tmp_path: Path, monkeypatch) -> None:
        """No resolve(): .. segments and duplicate separators survive as written."""
        monkeypatch.chdir(tmp_path)
        assert resolve_env_dir(Path("rel/../rel2")) == tmp_path / "rel" / ".." / "rel2"

    def test_bare_reload_reads_the_original_directory_after_chdir(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """A relative env_dir is recorded absolute, so a bare reload() is cwd-stable.

        Recording "rel" unresolved would make the reload read the NEW cwd's
        rel/ directory instead of the one the load actually used.
        """
        base = tmp_path / "a"
        (base / "rel").mkdir(parents=True)
        (base / "rel" / ".env").write_text("VALUE=original\n")
        other = tmp_path / "b"
        (other / "rel").mkdir(parents=True)
        (other / "rel" / ".env").write_text("VALUE=moved\n")

        class Config(DotEnvConfig):
            value: str = Field(default="unset")

        monkeypatch.chdir(base)
        config = Config.load(env_dir=Path("rel"))
        assert config.value == "original"

        monkeypatch.chdir(other)
        config.reload()
        assert config.value == "original"

    def test_bare_reload_reads_original_directory_with_relative_dotenv_dir(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        base = tmp_path / "a"
        (base / "rel").mkdir(parents=True)
        (base / "rel" / ".env").write_text("VALUE=original\n")
        other = tmp_path / "b"
        (other / "rel").mkdir(parents=True)
        (other / "rel" / ".env").write_text("VALUE=moved\n")

        class Config(DotEnvConfig):
            value: str = Field(default="unset")

        monkeypatch.chdir(base)
        monkeypatch.setenv("DOTENV_DIR", "rel")
        config = Config.load()
        assert config.value == "original"

        monkeypatch.chdir(other)
        config.reload()
        assert config.value == "original"

    def test_warm_cached_with_a_relative_dir_stays_silent(
        self, tmp_path: Path, monkeypatch, caplog
    ) -> None:
        """A relative env_dir spelling of the recorded directory must not warn as a disagreement."""
        base = tmp_path / "a"
        (base / "rel").mkdir(parents=True)
        (base / "rel" / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="unset")

        monkeypatch.chdir(base)
        first = Config.cached(env_dir=base / "rel")
        assert first.value == "from_file"

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            caplog.clear()
            second = Config.cached(env_dir=Path("rel"))

        assert second is first
        assert list(caplog.records) == []


class TestStrEnvDirAcceptance:
    """A str env_dir is accepted everywhere, converted to Path once at the resolution boundary.

    `load(env_dir="/app/config")` is the natural spelling for a caller who
    got the directory as a string (`DOTENV_DIR`, argv, a platform variable);
    it must behave exactly like the `Path` spelling, not die with
    `AttributeError` deep in the reader.
    """

    def test_load_resolves_values_with_a_str_env_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        assert Config.load(env_dir=str(tmp_path)).value == "from_file"

    def test_reload_with_a_str_env_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        config = Config.load(env_dir=str(tmp_path))
        (tmp_path / ".env").write_text("VALUE=updated_file\n")
        config.reload(env_dir=str(tmp_path))
        assert config.value == "updated_file"

    def test_cached_with_a_str_env_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        assert Config.cached(env_dir=str(tmp_path)).value == "from_file"

    def test_read_env_files_with_a_str_env_dir_returns_a_path_base_dir(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        layer = read_env_files(env="dev", env_dir=str(tmp_path))

        assert layer.values == {"VALUE": "from_file"}
        assert layer.base_dir == tmp_path
        assert isinstance(layer.base_dir, Path)

    def test_resolve_env_dir_converts_a_str_to_a_path(self, tmp_path: Path) -> None:
        resolved = resolve_env_dir(str(tmp_path))
        assert resolved == tmp_path
        assert isinstance(resolved, Path)

    def test_a_relative_str_is_absolutized_like_a_relative_path(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        assert resolve_env_dir("rel") == resolve_env_dir(Path("rel")) == tmp_path / "rel"

    def test_load_params_env_dir_is_always_a_path(self, tmp_path: Path) -> None:
        """The record holds the resolved Path however the argument was
        spelled, so recorded params stay comparable and a bare reload()
        stays cwd-stable.
        """
        (tmp_path / ".env").write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        config = Config.load(env_dir=str(tmp_path))
        assert config.loaded_with().env_dir == tmp_path
        assert isinstance(config.loaded_with().env_dir, Path)


class TestEnvDirIsADirectory:
    """env_dir must be a directory: a file path is a distinct error, not an empty layer.

    ``is_dir()`` is the check, not ``exists()``: a regular file passes an
    existence check, so a load with ``DOTENV_DIR`` pointed at ``.env`` itself
    (rather than its parent) would build an empty layer and log "No .env
    files found" — a misconfigured directory indistinguishable from a
    correctly-configured empty one, and a required field then failing as
    MissingFieldError naming the field instead of the real cause.
    """

    def test_reader_raises_not_a_directory_for_a_file_env_dir(self, tmp_path: Path) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text("VALUE=from_file\n")

        with pytest.raises(NotADirectoryError, match="is not a directory"):
            read_env_files(env_dir=env_file)

    def test_load_raises_not_a_directory_for_a_file_env_dir(self, tmp_path: Path) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        with pytest.raises(NotADirectoryError, match="is not a directory"):
            Config.load(env_dir=env_file)

    def test_dotenv_dir_pointing_at_a_file_raises(self, tmp_path: Path, monkeypatch) -> None:
        """The env-var tier must reach the same guard as the explicit argument."""
        env_file = tmp_path / ".env"
        env_file.write_text("VALUE=from_file\n")
        monkeypatch.setenv("DOTENV_DIR", str(env_file))

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        with pytest.raises(NotADirectoryError, match="is not a directory"):
            Config.load()

    def test_file_env_dir_does_not_log_no_files_found(self, tmp_path: Path, caplog) -> None:
        """The failure must not masquerade as an ordinary empty-directory load."""
        env_file = tmp_path / ".env"
        env_file.write_text("VALUE=from_file\n")

        with (
            caplog.at_level(logging.INFO, logger="dotenvmodel"),
            pytest.raises(NotADirectoryError),
        ):
            read_env_files(env_dir=env_file)

        assert not any("No .env files found" in r.message for r in caplog.records)

    def test_missing_env_dir_still_raises_file_not_found(self, tmp_path: Path) -> None:
        """The absent-path case keeps its own exception type; only the file case is new."""
        with pytest.raises(FileNotFoundError, match="does not exist"):
            read_env_files(env_dir=tmp_path / "nonexistent")

    def test_not_a_directory_is_not_a_file_not_found(self, tmp_path: Path) -> None:
        """NotADirectoryError and FileNotFoundError are sibling OSErrors, not sub/superclass.

        Pins the distinction the type is chosen for: a caller catching
        FileNotFoundError must NOT silently swallow the wrong-kind-of-path case.
        """
        env_file = tmp_path / ".env"
        env_file.write_text("VALUE=from_file\n")

        with pytest.raises(NotADirectoryError) as excinfo:
            read_env_files(env_dir=env_file)

        assert not isinstance(excinfo.value, FileNotFoundError)

    def test_read_dotfiles_false_ignores_a_file_env_dir(self, tmp_path: Path, monkeypatch) -> None:
        """read_dotfiles=False skips the cascade entirely, so the guard never runs.

        Mirrors test_missing_env_dir_does_not_raise: the documented escape
        hatch must stay usable no matter what env_dir points at.
        """
        monkeypatch.delenv("VALUE", raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text("VALUE=from_file\n")

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        config = Config.load(env_dir=env_file, read_dotfiles=False)
        assert config.value == "default"


class TestEnvNameResolution:
    """resolve_env_name(): an empty ENV env var is treated as unset."""

    def test_empty_env_env_var_is_treated_as_unset(self, monkeypatch) -> None:
        monkeypatch.setenv("ENV", "")
        assert resolve_env_name(None) == "dev"

    def test_empty_env_env_var_resolves_to_dev_in_load(self, monkeypatch) -> None:
        monkeypatch.setenv("ENV", "")

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        assert Config.load(read_dotfiles=False).loaded_with().env == "dev"


class TestDotenvLayerRepr:
    """DotenvLayer's repr shows key names and counts, never values — merged values may be secrets."""

    def test_repr_masks_values_but_names_keys(self, tmp_path: Path) -> None:
        """The auto-generated dataclass repr would print every merged value in cleartext,
        including process-env values pulled in via ${VAR} interpolation."""
        (tmp_path / ".env").write_text("SECRET=hunter2\nPLAIN=visible\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)
        rendered = repr(layer)

        assert "SECRET" in rendered
        assert "PLAIN" in rendered
        assert "hunter2" not in rendered
        assert "visible" not in rendered
        assert "values=<2 keys: SECRET, PLAIN>" in rendered
        assert f"base_dir={tmp_path!r}" in rendered

    def test_values_attribute_remains_fully_accessible(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("SECRET=hunter2\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)
        assert layer.values["SECRET"] == "hunter2"

    def test_repr_masks_the_pre_interpolation_text_too(self, tmp_path: Path) -> None:
        """`raw_values` holds pre-interpolation file text, which may be a secret's source."""
        (tmp_path / ".env").write_text("SECRET=${UNRESOLVED}\n")

        layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.raw_values["SECRET"] == "${UNRESOLVED}"
        assert "${UNRESOLVED}" not in repr(layer)


class TestExportToEnviron:
    """DotenvLayer.export_to_environ(): the explicit opt-in write into an environment mapping."""

    def test_exports_interpolated_values_in_write_order(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("HOST=db.internal\nURL=postgres://${HOST}/app\n")
        layer = read_env_files(env="dev", env_dir=tmp_path)
        target: dict[str, str] = {}

        written = layer.export_to_environ(environ=target)

        assert written == ("HOST", "URL")
        assert target == {"HOST": "db.internal", "URL": "postgres://db.internal/app"}

    def test_existing_keys_win_by_default_including_empty_strings(self) -> None:
        """``override=False`` treats a present empty value as set, like the load cascade."""
        layer = DotenvLayer(
            values={"EMPTY": "file", "KEPT": "file", "NEW": "file"},
            base_dir=Path("/srv"),
            files=(),
        )
        target = {"EMPTY": "", "KEPT": "existing"}

        written = layer.export_to_environ(environ=target)

        assert written == ("NEW",)
        assert target == {"EMPTY": "", "KEPT": "existing", "NEW": "file"}

    def test_override_true_replaces_existing_keys(self) -> None:
        layer = DotenvLayer(values={"A": "file"}, base_dir=Path("/srv"), files=())
        target = {"A": ""}

        written = layer.export_to_environ(override=True, environ=target)

        assert written == ("A",)
        assert target == {"A": "file"}

    def test_keys_allowlist_skips_absent_names(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("A=1\nB=2\n")
        layer = read_env_files(env="dev", env_dir=tmp_path)
        target: dict[str, str] = {}

        written = layer.export_to_environ(keys=["B", "MISSING"], environ=target)

        assert written == ("B",)
        assert target == {"B": "2"}

    def test_keys_accepts_a_single_pass_iterable(self) -> None:
        """A generator must be materialized during validation, not exhausted by it."""
        layer = DotenvLayer(values={"A": "1", "B": "2"}, base_dir=Path("/srv"), files=())
        target: dict[str, str] = {}

        written = layer.export_to_environ(keys=(name for name in ("A", "B")), environ=target)

        assert written == ("A", "B")
        assert target == {"A": "1", "B": "2"}

    def test_interpolate_false_exports_the_raw_text(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("HOST=db.internal\nURL=postgres://${HOST}/app\n")
        layer = read_env_files(env="dev", env_dir=tmp_path)
        target: dict[str, str] = {}

        layer.export_to_environ(interpolate=False, environ=target)

        assert target["URL"] == "postgres://${HOST}/app"

    def test_hand_built_layer_without_raw_values_falls_back_to_values(self) -> None:
        """Parity with resolve_env_value(): an omitted raw snapshot leaves values as the literal view."""
        layer = DotenvLayer(values={"A": "${B}"}, base_dir=Path("/srv"), files=())
        target: dict[str, str] = {}

        layer.export_to_environ(interpolate=False, environ=target)

        assert target == {"A": "${B}"}

    def test_defaults_to_the_process_environment(self, monkeypatch) -> None:
        key = "DOTENVMODEL_EXPORT_TARGET"
        monkeypatch.delenv(key, raising=False)
        layer = DotenvLayer(values={key: "value"}, base_dir=Path("/srv"), files=())

        written = layer.export_to_environ()

        assert written == (key,)
        assert os.environ[key] == "value"

    def test_logs_written_key_names_only_at_debug(self, tmp_path: Path, caplog) -> None:
        (tmp_path / ".env").write_text("SECRET=hunter2\nSKIPPED=file\n")
        layer = read_env_files(env="dev", env_dir=tmp_path)
        target = {"SKIPPED": "existing"}

        with caplog.at_level(logging.DEBUG, logger="dotenvmodel"):
            written = layer.export_to_environ(keys=["SECRET", "SKIPPED", "MISSING"], environ=target)

        assert written == ("SECRET",)
        assert target == {"SKIPPED": "existing", "SECRET": "hunter2"}
        export_records = [r for r in caplog.records if "Exported" in r.message]
        assert len(export_records) == 1
        assert export_records[0].levelno == logging.DEBUG
        assert export_records[0].message == "Exported 1 key(s): SECRET"
        assert "hunter2" not in caplog.text

    @pytest.mark.parametrize(
        ("argument", "value", "match"),
        [
            ("override", 1, "override"),
            ("interpolate", 0, "interpolate"),
            ("keys", "AB", "keys"),
            ("keys", b"AB", "keys"),
            ("keys", bytearray(b"AB"), "keys"),
            ("keys", ["A", 1], "keys"),
            ("keys", [""], "non-empty"),
        ],
    )
    def test_invalid_arguments_are_rejected_before_any_write(
        self, argument: str, value: object, match: str
    ) -> None:
        """Atomic validation: a rejected call leaves the target mapping untouched."""
        layer = DotenvLayer(values={"A": "1"}, base_dir=Path("/srv"), files=())
        target = {"EXISTING": ""}
        options: dict[str, object] = {argument: value}

        with pytest.raises(TypeError, match=match):
            layer.export_to_environ(environ=target, **options)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]  # Deliberately invalid: exercises the pre-write guards.

        assert target == {"EXISTING": ""}

    def test_empty_layer_exports_nothing(self) -> None:
        layer = DotenvLayer(values={}, base_dir=Path("/srv"), files=())
        target: dict[str, str] = {}

        assert layer.export_to_environ(keys=["ANY"], environ=target) == ()
        assert target == {}


class TestGetEnvVarUnits:
    """get_env_var() keeps its os.getenv-only contract.

    The layered lookup in _load_fields resolves values without it, but it
    is public API advertised for direct use, so its behavior is pinned here.
    """

    def test_reads_the_prefixed_upper_case_name(self, monkeypatch) -> None:
        monkeypatch.setenv("APP_TOKEN", "value")
        assert get_env_var("token", prefix="APP_") == "value"

    def test_alias_is_absolute_and_ignores_prefix(self, monkeypatch) -> None:
        monkeypatch.setenv("ALIASED", "value")
        assert get_env_var("token", alias="ALIASED", prefix="APP_") == "value"

    def test_unset_variable_returns_none(self, monkeypatch) -> None:
        monkeypatch.delenv("APP_TOKEN", raising=False)
        assert get_env_var("token", prefix="APP_") is None


class TestResolveBool:
    """resolve_bool(): the shared boolean-knob resolver (argument > env var > default)."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("true", True),
            ("TRUE", True),
            ("1", True),
            ("yes", True),
            ("Yes", True),
            ("on", True),
            ("false", False),
            ("0", False),
            ("no", False),
            ("OFF", False),
        ],
    )
    def test_parses_recognized_values_case_insensitively(
        self, monkeypatch, raw: str, expected: bool
    ) -> None:
        monkeypatch.setenv("DOTENV_TEST_FLAG", raw)
        assert resolve_bool(None, "DOTENV_TEST_FLAG", default=not expected) is expected

    def test_explicit_argument_beats_the_env_var(self, monkeypatch) -> None:
        monkeypatch.setenv("DOTENV_TEST_FLAG", "true")
        assert resolve_bool(False, "DOTENV_TEST_FLAG", default=True) is False

    def test_unset_env_var_yields_the_default(self, monkeypatch) -> None:
        monkeypatch.delenv("DOTENV_TEST_FLAG", raising=False)
        assert resolve_bool(None, "DOTENV_TEST_FLAG", default=True) is True

    def test_invalid_value_warns_and_returns_the_default(self, monkeypatch, caplog) -> None:
        monkeypatch.setenv("DOTENV_TEST_FLAG", "banana")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            assert resolve_bool(None, "DOTENV_TEST_FLAG", default=False) is False

        assert any("DOTENV_TEST_FLAG" in r.message for r in caplog.records)
        assert "banana" not in caplog.text

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (" true ", True),
            ("\tfalse\n", False),
            ("  YES  ", True),
        ],
    )
    def test_strips_surrounding_whitespace(self, monkeypatch, raw: str, expected: bool) -> None:
        monkeypatch.setenv("DOTENV_TEST_FLAG", raw)
        assert resolve_bool(None, "DOTENV_TEST_FLAG", default=not expected) is expected

    @pytest.mark.parametrize("raw", ["", "   "])
    def test_whitespace_only_value_is_treated_as_unset_silently(
        self, monkeypatch, caplog, raw: str
    ) -> None:
        """An empty value is ignored, not warned about — DOTENV_DIR's empty-value policy."""
        monkeypatch.setenv("DOTENV_TEST_FLAG", raw)

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            assert resolve_bool(None, "DOTENV_TEST_FLAG", default=True) is True

        assert list(caplog.records) == []

    @pytest.mark.parametrize(
        "invalid",
        ["false", "true", 0, 1, ["false"], {"secret": "hunter2"}],
        ids=["str-false", "str-true", "int-zero", "int-one", "list", "dict"],
    )
    def test_rejects_non_bool_explicit_value(self, invalid: Any) -> None:
        with pytest.raises(TypeError) as exc_info:
            resolve_bool(invalid, "DOTENV_TEST_FLAG", default=False)

        message = str(exc_info.value)
        assert "bool" in message.lower()
        assert type(invalid).__name__ in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    @pytest.mark.parametrize(
        "invalid",
        ["false", 0, ["hunter2"]],
        ids=["str", "int", "list"],
    )
    def test_rejects_non_bool_default(self, invalid: Any) -> None:
        with pytest.raises(TypeError, match="default must be a bool") as exc_info:
            resolve_bool(False, "DOTENV_TEST_FLAG", default=invalid)

        assert type(invalid).__name__ in str(exc_info.value)
        assert_secret_absent_from_chain(exc_info.value, "hunter2")
