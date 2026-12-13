"""Tests for ``DOTENV_KNOB_VARS`` and ``dotenvmodel.testing.isolated_env()``.

The constant is verified through the resolution it feeds (setting each name
must steer ``resolve_load_params()``), and the helper through what a test
observes: a scrubbed process environment, suppressed dotfiles, cold caches,
and exact restoration on every exit path.
"""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import dotenvmodel
import dotenvmodel.testing
from dotenvmodel import DOTENV_KNOB_VARS, DotEnvConfig, Field, inspect_env_vars
from dotenvmodel.caching import _CacheEntry
from dotenvmodel.loading import resolve_load_params
from dotenvmodel.testing import DOTENV_KNOB_VARS as TESTING_DOTENV_KNOB_VARS
from dotenvmodel.testing import isolated_env


class Database(DotEnvConfig):
    """Nested section: its own prefix, so it contributes both names and scope."""

    env_prefix = "ISO_DB_"
    host: str = Field(default="localhost")
    port: int = Field(default=5432)


type DatabaseAlias = Database


class Settings(DotEnvConfig):
    env_prefix = "ISO_"
    env_selector_var = "ISO_SELECTOR"
    mode: str = Field(default="dev")
    token: str = Field(default="")
    database: Database = Field(default_factory=Database)


class Unrelated(DotEnvConfig):
    value: str = Field(default="")


class SharedSection(DotEnvConfig):
    env_prefix = "ISO_SHARED_"
    value: str = Field(default="")


class TwoSections(DotEnvConfig):
    """Two fields reusing one section class: the tree contains it once."""

    env_prefix = "ISO_TWO_"
    left: SharedSection = Field(default_factory=SharedSection)
    right: SharedSection = Field(default_factory=SharedSection)


def _enter_isolated_env(*config_classes: object, **kwargs: object) -> None:
    """Enter ``isolated_env()`` with deliberately wrong-typed arguments.

    The argument validation is the behaviour under test, so the wrong types
    are supplied from one place instead of a type-ignore at every call site.
    """
    with isolated_env(*config_classes, **kwargs):  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]  # Wrong-typed arguments are the behaviour under test.
        pass


class _PathLikeOnly:
    """An ``os.PathLike`` that is neither ``Path`` nor ``str``.

    ``isolated_env()`` accepts only those two, so this must be rejected — and
    its ``repr`` exposes the wrapped path so a test can prove the rejection
    message never echoes it.
    """

    def __init__(self, path: str) -> None:
        self._path = path

    def __fspath__(self) -> str:
        return self._path

    def __repr__(self) -> str:
        return f"_PathLikeOnly({self._path!r})"


class TestModuleExports:
    """``dotenvmodel.testing`` declares its public names explicitly."""

    def test_declares_and_resolves_its_public_surface(self) -> None:
        exported = dotenvmodel.testing.__all__

        assert exported == ["DOTENV_KNOB_VARS", "isolated_env"]
        for name in exported:
            assert hasattr(dotenvmodel.testing, name)


class TestDotenvKnobVars:
    """``DOTENV_KNOB_VARS`` is the complete, single-source knob set."""

    def test_names_exactly_the_six_load_knobs(self) -> None:
        expected = frozenset(
            {
                "ENV",
                "DOTENV_DIR",
                "DOTENV_OVERRIDE",
                "DOTENV_READ_DOTFILES",
                "DOTENV_READ_ENVIRON",
                "DOTENV_LOAD_LOCAL",
            }
        )

        assert isinstance(DOTENV_KNOB_VARS, frozenset)
        assert expected == DOTENV_KNOB_VARS

    def test_public_exports_share_the_same_set(self) -> None:
        assert "DOTENV_KNOB_VARS" in dotenvmodel.__all__
        assert TESTING_DOTENV_KNOB_VARS is DOTENV_KNOB_VARS

    @pytest.mark.parametrize(
        ("knob", "value", "attribute", "expected"),
        [
            ("ENV", "staging", "env", "staging"),
            ("DOTENV_OVERRIDE", "true", "override", True),
            ("DOTENV_READ_DOTFILES", "false", "read_dotfiles", False),
            ("DOTENV_READ_ENVIRON", "false", "read_environ", False),
            ("DOTENV_LOAD_LOCAL", "true", "load_local", True),
        ],
        ids=["env", "override", "read-dotfiles", "read-environ", "load-local"],
    )
    def test_every_member_steers_load_param_resolution(
        self,
        monkeypatch: pytest.MonkeyPatch,
        knob: str,
        value: str,
        attribute: str,
        expected: object,
    ) -> None:
        """Each published name is the live channel ``load()`` reads, not a copy."""
        monkeypatch.setenv(knob, value)

        params = resolve_load_params(None, env_dir=Path.cwd())

        assert getattr(params, attribute) == expected

    def test_dotenv_dir_member_selects_the_base_directory(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("DOTENV_DIR", str(tmp_path))

        assert resolve_load_params(None).env_dir == tmp_path


class TestIsolatedEnvValidation:
    """Invalid arguments are rejected before any process or cache state changes."""

    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [
            ({"read_dotfiles": 0}, "read_dotfiles must be a bool"),
            ({"read_dotfiles": "true"}, "read_dotfiles must be a bool"),
            ({"read_dotfiles": None}, "read_dotfiles must be a bool"),
            ({"load_local": 0}, "load_local must be a bool or None"),
            ({"load_local": 1}, "load_local must be a bool or None"),
            ({"load_local": "true"}, "load_local must be a bool or None"),
            ({"env_dir": b"/tmp"}, "env_dir must be a Path, str, or None"),
            ({"env_dir": _PathLikeOnly("/tmp")}, "env_dir must be a Path, str, or None"),
            ({"reset_caches": 1}, "reset_caches must be a bool"),
            ({"reset_caches": None}, "reset_caches must be a bool"),
            ({"env": [("ISO_MODE", "x")]}, "env must be a Mapping"),
            ({"env": {1: "x"}}, "env keys must be str"),
            ({"env": {"ISO_MODE": 5}}, "env values must be str"),
        ],
        ids=[
            "read-dotfiles-int",
            "read-dotfiles-str",
            "read-dotfiles-none",
            "load-local-int-false",
            "load-local-int-true",
            "load-local-str",
            "env-dir-bytes",
            "env-dir-path-like",
            "reset-caches-int",
            "reset-caches-none",
            "env-list",
            "env-int-key",
            "env-int-value",
        ],
    )
    def test_rejects_invalid_arguments_without_mutating_state(
        self,
        monkeypatch: pytest.MonkeyPatch,
        kwargs: dict[str, object],
        match: str,
    ) -> None:
        monkeypatch.setenv("ISO_MODE", "ambient")
        cached_before = Settings.load_from_dict({})

        with Settings.cached_override(cached_before):
            before = dict(os.environ)

            with pytest.raises(TypeError, match=match):
                _enter_isolated_env(Settings, **kwargs)

            assert dict(os.environ) == before
            assert Settings.peek_cached() is cached_before

    @pytest.mark.parametrize(
        ("entry", "match"),
        [
            (Settings(), "arguments must be DotEnvConfig subclasses, got Settings"),
            (int, "arguments must be DotEnvConfig subclasses, got type"),
            ("Settings", "arguments must be DotEnvConfig subclasses, got str"),
            (DotEnvConfig, "not DotEnvConfig itself"),
        ],
        ids=["instance", "plain-class", "str", "base-class"],
    )
    def test_rejects_non_config_arguments_without_mutating_state(
        self,
        monkeypatch: pytest.MonkeyPatch,
        entry: object,
        match: str,
    ) -> None:
        monkeypatch.setenv("ENV", "prod")
        cached_before = Settings.load_from_dict({})

        with Settings.cached_override(cached_before):
            with pytest.raises(TypeError, match=match):
                _enter_isolated_env(entry)

            assert os.environ["ENV"] == "prod"
            assert Settings.peek_cached() is cached_before

    def test_env_validation_never_echoes_a_value(self) -> None:
        secret = "hunter2-do-not-echo"

        with pytest.raises(TypeError) as exc_info:
            _enter_isolated_env(Settings, env={"ISO_TOKEN": [secret]})

        assert "ISO_TOKEN" in str(exc_info.value)
        assert secret not in str(exc_info.value)
        assert "list" in str(exc_info.value)

    @pytest.mark.parametrize("parameter", ["load_local", "env_dir"])
    def test_dotfile_knob_validation_never_echoes_a_value(self, parameter: str) -> None:
        secret = "hunter2-do-not-echo"

        with pytest.raises(TypeError) as exc_info:
            _enter_isolated_env(Settings, **{parameter: _PathLikeOnly(secret)})

        assert "_PathLikeOnly" in str(exc_info.value)
        assert secret not in str(exc_info.value)


class TestIsolatedEnvScrubbing:
    """Inside the block only caller-supplied values and unrelated keys survive."""

    def test_scrubs_knobs_selector_field_names_and_prefix_matches(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ambient = {
            "ENV": "prod",
            "DOTENV_OVERRIDE": "true",
            "ISO_SELECTOR": "prod",
            "ISO_MODE": "ambient",  # root leaf name
            "ISO_DB_HOST": "ambient-db",  # nested leaf name
            "ISO_UNREAD": "ambient-extra",  # prefix match only
            "UNRELATED": "kept",
        }
        for name, value in ambient.items():
            monkeypatch.setenv(name, value)

        with isolated_env(Settings):
            for name in ("ENV", "DOTENV_OVERRIDE", "ISO_SELECTOR", "ISO_MODE", "ISO_DB_HOST"):
                assert name not in os.environ
            assert "ISO_UNREAD" not in os.environ
            assert os.environ["UNRELATED"] == "kept"
            assert os.environ["DOTENV_LOAD_LOCAL"] == "false"
            assert os.environ["DOTENV_READ_DOTFILES"] == "false"

        # The scrub is scoped to the block; the ambient values are back.
        for name, value in ambient.items():
            assert os.environ[name] == value

    def test_case_variants_of_declared_prefixes_are_scrubbed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class MixedCaseSettings(DotEnvConfig):
            env_prefix = "Mixed_"
            value: str = Field(default="")

        ambient = {
            "MIXED_VALUE": "ambient",  # prefix declared in mixed case
            "mixed_unread": "ambient",  # prefix match only, other case again
        }
        for name, value in ambient.items():
            monkeypatch.setenv(name, value)

        with isolated_env(MixedCaseSettings):
            for name in ambient:
                assert name not in os.environ

        for name, value in ambient.items():
            assert os.environ[name] == value

    def test_absolute_alias_scrubbing_matches_platform_case_semantics(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class AliasedSettings(DotEnvConfig):
            env_prefix = "ISO_ALIAS_"
            executable_path: str = Field(default="", alias="Path")

        monkeypatch.setenv("PATH", "/ambient/bin")

        with isolated_env(AliasedSettings):
            # POSIX treats PATH and Path as distinct variables, and Path is an
            # absolute alias outside the config's prefix scope. Windows uses
            # one case-insensitive variable, so there the alias must scrub it.
            expected = None if os.name == "nt" else "/ambient/bin"
            assert os.environ.get("PATH") == expected

        assert os.environ["PATH"] == "/ambient/bin"

    def test_windows_absolute_alias_is_scrubbed_case_insensitively(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class AliasedSettings(DotEnvConfig):
            env_prefix = "ISO_ALIAS_"
            token: str = Field(default="", alias="MixedAlias")

        monkeypatch.setenv("MIXEDALIAS", "ambient")
        monkeypatch.setattr(
            "dotenvmodel.testing.os", SimpleNamespace(name="nt", environ=os.environ)
        )

        with isolated_env(AliasedSettings):
            assert "MIXEDALIAS" not in os.environ

        assert os.environ["MIXEDALIAS"] == "ambient"

    def test_strict_load_sees_no_ambient_key_differing_only_in_case(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class StrictSettings(DotEnvConfig):
            env_prefix = "STRICT_"
            extra_policy = "forbid"
            port: int = Field(default=8000)

        # POSIX keeps `strict_port` distinct from the declared STRICT_PORT, but
        # the unknown-key scan folds the scope, so it still belongs to this
        # config's namespace and must not survive into the block.
        monkeypatch.setenv("strict_port", "9000")

        with isolated_env(StrictSettings):
            assert StrictSettings.load(read_dotfiles=False).port == 8000
            assert inspect_env_vars([StrictSettings], read_dotfiles=False).unknown == ()

        assert os.environ["strict_port"] == "9000"  # noqa: SIM112  # lowercase spelling is the variant under test

    def test_without_config_classes_scrubs_only_the_knobs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ENV", "prod")
        monkeypatch.setenv("ISO_MODE", "ambient")

        with isolated_env():
            assert "ENV" not in os.environ
            assert os.environ["ISO_MODE"] == "ambient"

        assert os.environ["ENV"] == "prod"

    def test_env_mapping_is_applied_last_so_it_wins_over_the_scrub(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ISO_MODE", "ambient")

        with isolated_env(Settings, env={"ISO_MODE": "injected", "ISO_SELECTOR": "staging"}):
            assert os.environ["ISO_MODE"] == "injected"
            loaded = Settings.load(read_dotfiles=False)

        assert loaded.mode == "injected"

    def test_live_environ_mapping_is_snapshotted_before_the_scrub(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        (tmp_path / ".env").write_text("ISO_MODE=base\n")
        (tmp_path / ".env.local").write_text("ISO_MODE=local-base\n")
        monkeypatch.setenv("ISO_UNREAD", "ambient-unread")
        monkeypatch.setenv("DOTENV_LOAD_LOCAL", "true")
        monkeypatch.setenv("DOTENV_READ_DOTFILES", "true")
        before = dict(os.environ)

        with isolated_env(Settings, env=os.environ):
            assert os.environ["ISO_UNREAD"] == "ambient-unread"
            assert os.environ["DOTENV_LOAD_LOCAL"] == "true"
            assert os.environ["DOTENV_READ_DOTFILES"] == "true"
            assert Settings.load(env="dev", env_dir=tmp_path).mode == "local-base"
            os.environ["ISO_UNREAD"] = "mutated-inside"

        assert dict(os.environ) == before

    def test_env_mapping_wins_over_the_local_and_directory_pins(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("ISO_MODE=base\n")
        (tmp_path / ".env.local").write_text("ISO_MODE=local-base\n")

        with isolated_env(
            Settings,
            read_dotfiles=True,
            load_local=False,
            env_dir=tmp_path / "missing",
            env={"DOTENV_LOAD_LOCAL": "true", "DOTENV_DIR": str(tmp_path)},
        ):
            assert os.environ["DOTENV_LOAD_LOCAL"] == "true"
            assert os.environ["DOTENV_DIR"] == str(tmp_path)
            loaded = Settings.load()

        assert loaded.mode == "local-base"
        assert "DOTENV_LOAD_LOCAL" not in os.environ
        assert "DOTENV_DIR" not in os.environ

    def test_dotfiles_are_suppressed_by_default(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("ISO_MODE=from-file\n")

        with isolated_env(Settings):
            loaded = Settings.load(env_dir=tmp_path)

        assert loaded.mode == "dev"

    def test_read_dotfiles_enables_the_cascade_while_suppressing_local_files_by_default(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".env").write_text("ISO_MODE=base\n")
        (tmp_path / ".env.local").write_text("ISO_MODE=local-base\n")
        (tmp_path / ".env.dev.local").write_text("ISO_MODE=local-dev\n")

        with isolated_env(Settings, read_dotfiles=True):
            loaded = Settings.load(env="dev", env_dir=tmp_path)

        assert loaded.mode == "base"

    def test_ambient_selector_cannot_choose_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ISO_SELECTOR", "../escape")

        with isolated_env(Settings):
            loaded = Settings.load(read_dotfiles=False)

        # The scrubbed selector falls through to the ENV default.
        assert loaded.loaded_with().env == "dev"

    def test_ambient_nested_section_selector_is_scrubbed_and_restored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class NestedService(DotEnvConfig):
            env_prefix = "ISO_SVC_"
            env_selector_var = "SVC_STAGE"
            host: str = Field(default="localhost")

        class RootWithNestedSelector(DotEnvConfig):
            env_prefix = "ISO_ROOT_"
            service: NestedService = Field(default_factory=NestedService)

        monkeypatch.setenv("SVC_STAGE", "staging")

        with isolated_env(RootWithNestedSelector):
            assert "SVC_STAGE" not in os.environ
            direct_loaded = NestedService.load(read_dotfiles=False)
            direct_cached = NestedService.cached()

        assert direct_loaded.loaded_with().env == "dev"
        assert direct_cached.loaded_with().env == "dev"
        assert os.environ["SVC_STAGE"] == "staging"

    def test_ambient_override_knob_cannot_flip_dotenv_precedence(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        (tmp_path / ".env").write_text("ISO_MODE=from-file\n")
        monkeypatch.setenv("DOTENV_OVERRIDE", "true")

        with isolated_env(Settings, read_dotfiles=True):
            # Set the value inside the block: an ambient ISO_MODE is scrubbed
            # like every other prefix-matched variable.
            os.environ["ISO_MODE"] = "from-environ"
            loaded = Settings.load(env="dev", env_dir=tmp_path)

        # Default precedence restored: the process environment still wins.
        assert loaded.mode == "from-environ"


class TestIsolatedEnvDotfileKnobs:
    """``read_dotfiles`` / ``load_local`` / ``env_dir`` pin exactly their own knob."""

    @pytest.mark.parametrize(
        ("read_dotfiles", "load_local", "expected"),
        [
            (
                False,
                False,
                {"DOTENV_READ_DOTFILES": "false", "DOTENV_LOAD_LOCAL": "false"},
            ),
            (True, False, {"DOTENV_LOAD_LOCAL": "false"}),
            (
                False,
                True,
                {"DOTENV_READ_DOTFILES": "false", "DOTENV_LOAD_LOCAL": "true"},
            ),
            (False, None, {"DOTENV_READ_DOTFILES": "false"}),
            (True, None, {}),
        ],
        ids=["defaults", "dotfiles-on", "local-on", "local-unset", "production-defaults"],
    )
    def test_pins_only_the_knobs_it_was_asked_for(
        self, read_dotfiles: bool, load_local: bool | None, expected: dict[str, str]
    ) -> None:
        with isolated_env(Settings, read_dotfiles=read_dotfiles, load_local=load_local):
            for knob in ("DOTENV_READ_DOTFILES", "DOTENV_LOAD_LOCAL", "DOTENV_DIR"):
                assert os.environ.get(knob) == expected.get(knob)

    def test_ambient_knobs_left_unset_are_scrubbed_and_restored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DOTENV_READ_DOTFILES", "true")
        monkeypatch.setenv("DOTENV_LOAD_LOCAL", "true")
        monkeypatch.setenv("DOTENV_DIR", "/ambient")

        with isolated_env(Settings, read_dotfiles=True, load_local=None):
            assert "DOTENV_READ_DOTFILES" not in os.environ
            assert "DOTENV_LOAD_LOCAL" not in os.environ
            assert "DOTENV_DIR" not in os.environ

        assert os.environ["DOTENV_READ_DOTFILES"] == "true"
        assert os.environ["DOTENV_LOAD_LOCAL"] == "true"
        assert os.environ["DOTENV_DIR"] == "/ambient"

    def test_env_dir_never_enables_dotfile_reading(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("ISO_MODE=from-file\n")

        with isolated_env(Settings, env_dir=tmp_path):
            assert os.environ["DOTENV_DIR"] == str(tmp_path)
            assert os.environ["DOTENV_READ_DOTFILES"] == "false"
            loaded = Settings.load()

        assert loaded.mode == "dev"
        assert "DOTENV_DIR" not in os.environ

    @pytest.mark.parametrize("as_path", [True, False], ids=["path", "str"])
    def test_env_dir_directs_a_real_load_to_its_dotfiles(
        self, tmp_path: Path, as_path: bool
    ) -> None:
        (tmp_path / ".env").write_text("ISO_MODE=from-file\n")
        env_dir: Path | str = tmp_path if as_path else str(tmp_path)

        with isolated_env(Settings, read_dotfiles=True, env_dir=env_dir):
            assert os.environ["DOTENV_DIR"] == str(tmp_path)
            loaded = Settings.load()

        assert loaded.mode == "from-file"
        assert loaded.loaded_with().env_dir == tmp_path

    def test_empty_env_dir_is_passed_verbatim_and_resolves_to_the_cwd(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        (tmp_path / ".env").write_text("ISO_MODE=from-file\n")
        monkeypatch.chdir(tmp_path)

        with isolated_env(Settings, read_dotfiles=True, env_dir=""):
            assert os.environ["DOTENV_DIR"] == ""
            loaded = Settings.load()

        assert loaded.mode == "from-file"
        assert loaded.loaded_with().env_dir == Path.cwd()

    def test_load_local_none_applies_the_load_default_for_the_selected_environment(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".env").write_text("ISO_MODE=base\n")
        (tmp_path / ".env.local").write_text("ISO_MODE=local-base\n")

        with isolated_env(Settings, read_dotfiles=True, load_local=None, env_dir=tmp_path):
            assert "DOTENV_LOAD_LOCAL" not in os.environ
            dev = Settings.load(env="dev")
            test = Settings.load(env="test")

        # The `load()` default includes `.local` outside tests and skips it in them.
        assert dev.mode == "local-base"
        assert test.mode == "base"

    def test_load_local_true_reads_the_local_dotfiles(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("ISO_MODE=base\n")
        (tmp_path / ".env.local").write_text("ISO_MODE=local-base\n")

        with isolated_env(
            Settings,
            read_dotfiles=True,
            load_local=True,
            env_dir=tmp_path,
        ):
            assert os.environ["DOTENV_LOAD_LOCAL"] == "true"
            loaded = Settings.load()

        assert loaded.mode == "local-base"

    def test_load_local_true_has_no_effect_while_read_dotfiles_is_false(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".env").write_text("ISO_MODE=base\n")
        (tmp_path / ".env.local").write_text("ISO_MODE=local-base\n")

        with isolated_env(Settings, load_local=True, env_dir=tmp_path):
            without_dotfiles = Settings.load()

        with isolated_env(Settings, read_dotfiles=True, load_local=True, env_dir=tmp_path):
            with_dotfiles = Settings.load()

        assert without_dotfiles.mode == "dev"
        assert with_dotfiles.mode == "local-base"


class TestIsolatedEnvRestoration:
    """Every exit path restores the exact pre-entry environment and caches."""

    def test_restores_the_exact_pre_entry_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ISO_KEPT", "kept")
        monkeypatch.setenv("ISO_REMOVED_INSIDE", "x")
        before = dict(os.environ)

        with isolated_env():
            os.environ["ISO_KEPT"] = "changed"
            del os.environ["ISO_REMOVED_INSIDE"]
            os.environ["ISO_ADDED_INSIDE"] = "y"

        assert dict(os.environ) == before

    def test_restores_the_environment_when_the_block_raises(self) -> None:
        with pytest.raises(RuntimeError, match="boom"), isolated_env(Settings):
            os.environ["ISO_MODE"] = "inside"
            raise RuntimeError("boom")

        assert "ISO_MODE" not in os.environ
        assert "DOTENV_LOAD_LOCAL" not in os.environ

    def test_nested_blocks_restore_each_other(self) -> None:
        with isolated_env():
            os.environ["ISO_SCOPE"] = "outer"
            with isolated_env():
                assert os.environ["ISO_SCOPE"] == "outer"
                os.environ["ISO_SCOPE"] = "inner"
            assert os.environ["ISO_SCOPE"] == "outer"

        assert "ISO_SCOPE" not in os.environ

    def test_restores_state_when_applying_env_overrides_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ISO_MODE", "ambient")
        monkeypatch.setenv("ISO_TOKEN", "ambient-token")
        root_before = Settings.load_from_dict({})
        section_before = Database.load_from_dict({})

        with Settings.cached_override(root_before), Database.cached_override(section_before):
            with (
                pytest.raises(ValueError),
                isolated_env(
                    Settings,
                    env={"ISO_TOKEN": "inside", "ISO_MODE": "invalid\0value"},
                ),
            ):
                pass

            assert os.environ["ISO_MODE"] == "ambient"
            assert os.environ["ISO_TOKEN"] == "ambient-token"
            assert "DOTENV_LOAD_LOCAL" not in os.environ
            assert Settings.peek_cached() is root_before
            assert Database.peek_cached() is section_before

    def test_restores_state_when_the_env_dir_cannot_be_installed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DOTENV_DIR", "/ambient")
        root_before = Settings.load_from_dict({})
        section_before = Database.load_from_dict({})
        before = dict(os.environ)

        with Settings.cached_override(root_before), Database.cached_override(section_before):
            with (
                pytest.raises(ValueError),
                isolated_env(Settings, load_local=True, env_dir="/tmp/invalid\0value"),
            ):
                pass

            assert dict(os.environ) == before
            assert Settings.peek_cached() is root_before
            assert Database.peek_cached() is section_before

    def test_clears_and_restores_root_and_nested_section_caches(self) -> None:
        root_before = Settings.load_from_dict({})
        section_before = Database.load_from_dict({})

        with Settings.cached_override(root_before), Database.cached_override(section_before):
            with isolated_env(Settings):
                assert Settings.is_cached() is False
                assert Database.is_cached() is False

            assert Settings.peek_cached() is root_before
            assert Database.peek_cached() is section_before

    def test_restores_exact_root_and_nested_cache_entries(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("dotenvmodel.caching._monotonic", lambda: 100.0)
        root_entry = _CacheEntry(instance=Settings.load_from_dict({}), expires_at=123.0)
        section_entry = _CacheEntry(instance=Database.load_from_dict({}), expires_at=456.0)
        Settings._cached_entry = root_entry
        Database._cached_entry = section_entry
        assert Settings.is_cached() is True
        assert Database.is_cached() is True

        with isolated_env(Settings):
            assert Settings.is_cached() is False
            assert Database.is_cached() is False
            Settings.cached()
            Database.cached()

        assert Settings.__dict__["_cached_entry"] is root_entry
        assert Database.__dict__["_cached_entry"] is section_entry

    def test_discards_instances_cached_inside_the_block(self) -> None:
        with isolated_env(Settings):
            inside = Settings.cached()
            assert Settings.peek_cached() is inside

        assert Settings.is_cached() is False

    def test_restores_caches_when_the_block_raises(self) -> None:
        root_before = Settings.load_from_dict({})

        with Settings.cached_override(root_before):
            with pytest.raises(RuntimeError, match="boom"), isolated_env(Settings):
                Settings.cached()  # populate the isolated cache, then fail
                raise RuntimeError("boom")

            assert Settings.peek_cached() is root_before

    def test_preserves_caches_when_reset_caches_is_false(self) -> None:
        cached_before = Settings.load_from_dict({})

        with Settings.cached_override(cached_before):
            with isolated_env(Settings, reset_caches=False):
                assert Settings.peek_cached() is cached_before

            assert Settings.peek_cached() is cached_before

    def test_outer_caches_survive_nested_isolation(self) -> None:
        root_before = Settings.load_from_dict({})

        with Settings.cached_override(root_before):
            with isolated_env(Settings):
                outer = Settings.cached()
                with isolated_env(Settings):
                    assert Settings.is_cached() is False
                    inner = Settings.cached()
                    assert inner is not outer
                assert Settings.peek_cached() is outer

            assert Settings.peek_cached() is root_before

    def test_leaves_classes_outside_the_tree_cached(self) -> None:
        unrelated_before = Unrelated.load_from_dict({})

        with Unrelated.cached_override(unrelated_before):
            with isolated_env(Settings):
                assert Unrelated.peek_cached() is unrelated_before

            assert Unrelated.peek_cached() is unrelated_before

    def test_clears_a_section_class_reused_across_fields(self) -> None:
        shared_before = SharedSection.load_from_dict({})

        with SharedSection.cached_override(shared_before):
            with isolated_env(TwoSections):
                assert SharedSection.is_cached() is False

            assert SharedSection.peek_cached() is shared_before

    def test_clears_and_restores_a_type_aliased_nested_section_cache(self) -> None:
        class AliasedSettings(DotEnvConfig):
            database: DatabaseAlias = Field(default_factory=Database)

        section_before = Database.load_from_dict({})

        with Database.cached_override(section_before):
            with isolated_env(AliasedSettings):
                assert Database.is_cached() is False

            assert Database.peek_cached() is section_before


type _CyclicNodeARef = _CyclicNodeA | None
type _CyclicNodeBRef = _CyclicNodeB | None


class _CyclicNodeA(DotEnvConfig):
    child: _CyclicNodeBRef = Field(default=None)


class _CyclicNodeB(DotEnvConfig):
    parent: _CyclicNodeARef = Field(default=None)


class TestIsolatedEnvSchemaWalk:
    """The isolation covers exactly the config tree it is given."""

    def test_rejects_a_cyclic_config_tree_before_mutating_state(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cached_before = _CyclicNodeA()
        monkeypatch.setenv("ENV", "prod")

        with _CyclicNodeA.cached_override(cached_before):
            with (
                pytest.raises(
                    ValueError,
                    match=r"cyclic nested configuration: _CyclicNodeA -> _CyclicNodeB -> _CyclicNodeA",
                ),
                isolated_env(_CyclicNodeA),
            ):
                pass

            assert _CyclicNodeA.peek_cached() is cached_before
        assert os.environ["ENV"] == "prod"
        assert "DOTENV_LOAD_LOCAL" not in os.environ

    def test_nested_in_flight_load_leaves_the_root_cache_untouched(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ISO_SENTINEL", "kept")
        should_isolate: list[bool] = []

        class Section(DotEnvConfig):
            value: str = Field(default="x")

            def post_load(self) -> None:
                if should_isolate:
                    with isolated_env(Root):
                        pass

        class Root(DotEnvConfig):
            section: Section = Field(default_factory=Section)

        root_before = Root.cached()
        should_isolate.append(True)

        with pytest.raises(RuntimeError, match="silently discard the isolation"):
            Section.cached()

        assert Root.peek_cached() is root_before
        assert Section.is_cached() is False
        assert os.environ["ISO_SENTINEL"] == "kept"

    def test_reentrant_entry_from_the_same_class_load_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ISO_SENTINEL", "kept")

        class SelfIsolating(DotEnvConfig):
            value: str = Field(default="x")

            def post_load(self) -> None:
                with isolated_env(SelfIsolating):
                    pass
                return None

        with pytest.raises(RuntimeError, match="silently discard the isolation"):
            SelfIsolating.cached()

        assert os.environ["ISO_SENTINEL"] == "kept"


class OptionalCacheSection(DotEnvConfig):
    """Optional nested section with its own prefix and multi-alias leaf."""

    env_prefix = "ISO_OPT_CACHE_"
    host: str = Field(default="localhost")
    token: str = Field(
        default="default-token", alias=["ISO_CACHE_NEW_TOKEN", "ISO_CACHE_OLD_TOKEN"]
    )


type OptionalCacheAlias = OptionalCacheSection | None


class RootWithOptionalAndMultiAlias(DotEnvConfig):
    env_prefix = "ISO_ROOT_"
    api_key: str = Field(default="default-key", alias=["ISO_API_NEW", "ISO_API_OLD", "ISO_API_LEG"])
    cache: OptionalCacheSection | None = Field(default=None)
    aliased_cache: OptionalCacheAlias = Field(default=None)


class AliasedOnlyOptionalSection(DotEnvConfig):
    env_prefix = "ISO_ALIASED_ONLY_"
    endpoint: str = Field(default="https://default.local")


type MaybeAliasedOnlySection = AliasedOnlyOptionalSection | None


class TestIsolatedEnvMultiAliasAndOptionalSections:
    """`isolated_env()` scrubs every fallback alias and isolates optional sections."""

    def test_scrubs_and_restores_all_fallback_aliases_and_optional_section_vars(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ISO_API_NEW", "ambient-new")
        monkeypatch.setenv("ISO_API_OLD", "ambient-old")
        monkeypatch.setenv("ISO_API_LEG", "ambient-legacy")
        monkeypatch.setenv("ISO_CACHE_OLD_TOKEN", "ambient-fallback-token")
        monkeypatch.setenv("ISO_OPT_CACHE_EXTRA", "ambient-prefixed")

        with isolated_env(RootWithOptionalAndMultiAlias):
            for name in (
                "ISO_API_NEW",
                "ISO_API_OLD",
                "ISO_API_LEG",
                "ISO_CACHE_OLD_TOKEN",
                "ISO_OPT_CACHE_EXTRA",
            ):
                assert name not in os.environ

            loaded = RootWithOptionalAndMultiAlias.load(read_dotfiles=False)
            assert loaded.api_key == "default-key"
            assert loaded.cache is None
            assert loaded.aliased_cache is None

        assert os.environ["ISO_API_NEW"] == "ambient-new"
        assert os.environ["ISO_API_OLD"] == "ambient-old"
        assert os.environ["ISO_API_LEG"] == "ambient-legacy"
        assert os.environ["ISO_CACHE_OLD_TOKEN"] == "ambient-fallback-token"
        assert os.environ["ISO_OPT_CACHE_EXTRA"] == "ambient-prefixed"

    def test_snapshots_clears_and_restores_caches_on_optional_and_aliased_sections(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class DirectOptionalSection(DotEnvConfig):
            env_prefix = "ISO_DIRECT_OPT_"
            region: str = Field(default="us-east-1")

        class Parent(DotEnvConfig):
            env_prefix = "ISO_PARENT_"
            direct: DirectOptionalSection | None = Field(default=None)
            aliased: MaybeAliasedOnlySection = Field(default=None)

        monkeypatch.setenv("ISO_DIRECT_OPT_REGION", "eu-west-1")
        monkeypatch.setenv("ISO_ALIASED_ONLY_ENDPOINT", "https://outer.local")

        outer_parent = Parent.cached()
        outer_direct = DirectOptionalSection.cached()
        outer_aliased = AliasedOnlyOptionalSection.cached()

        assert outer_direct.region == "eu-west-1"
        assert outer_aliased.endpoint == "https://outer.local"

        with isolated_env(
            Parent,
            env={
                "ISO_DIRECT_OPT_REGION": "ap-south-1",
                "ISO_ALIASED_ONLY_ENDPOINT": "https://inner.local",
            },
        ):
            assert Parent.is_cached() is False
            assert DirectOptionalSection.is_cached() is False
            assert AliasedOnlyOptionalSection.is_cached() is False

            inner_direct = DirectOptionalSection.cached()
            inner_aliased = AliasedOnlyOptionalSection.cached()
            assert inner_direct.region == "ap-south-1"
            assert inner_aliased.endpoint == "https://inner.local"
            assert inner_direct is not outer_direct
            assert inner_aliased is not outer_aliased

        assert Parent.peek_cached() is outer_parent
        assert DirectOptionalSection.peek_cached() is outer_direct
        assert AliasedOnlyOptionalSection.peek_cached() is outer_aliased
