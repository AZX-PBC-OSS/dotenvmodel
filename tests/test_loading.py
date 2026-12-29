"""Tests for .env file loading and environment variable handling."""

import errno
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from dotenvmodel import (
    DotEnvConfig,
    DotenvLayer,
    Field,
    MissingFieldError,
    get_env_var_names,
    read_env_file,
    resolve_env_value,
)
from dotenvmodel.fields import FieldInfo
from dotenvmodel.loading import (
    get_env_var,
    get_env_var_name,
    get_field_env_var_names,
    resolve_env_value_by_names,
)
from tests.conftest import assert_secret_absent_from_chain


class TestEnvFileLoading:
    """Test .env file loading functionality."""

    def test_load_from_env_dir(self, tmp_path: Path) -> None:
        """Test loading from .env file."""
        # Create .env file
        env_dir = tmp_path / ".env"
        env_dir.write_text("DATABASE_URL=postgresql://localhost/test\nDEBUG=true\n")

        class Config(DotEnvConfig):
            database_url: str = Field()
            debug: bool = Field()

        config = Config.load(env_dir=tmp_path)
        assert config.database_url == "postgresql://localhost/test"
        assert config.debug is True

    def test_load_with_environment_cascade(self, tmp_path: Path) -> None:
        """Test cascading .env files (.env, .env.local, .env.dev, .env.dev.local)."""
        # Create base .env
        (tmp_path / ".env").write_text(
            "DATABASE_URL=postgresql://localhost/prod\nDEBUG=false\nPORT=8000\n"
        )

        # Create .env.local (local base overrides)
        (tmp_path / ".env.local").write_text("DATABASE_URL=postgresql://localhost/local_base\n")

        # Create .env.dev (environment-specific)
        (tmp_path / ".env.dev").write_text("DEBUG=true\nLOG_LEVEL=DEBUG\n")

        # Create .env.dev.local (local environment overrides)
        (tmp_path / ".env.dev.local").write_text("PORT=3000\n")

        class Config(DotEnvConfig):
            database_url: str = Field()
            debug: bool = Field()
            log_level: str = Field(default="INFO")
            port: int = Field()

        config = Config.load(env="dev", env_dir=tmp_path)
        # Should use .env.local value for DATABASE_URL (overrides .env)
        assert config.database_url == "postgresql://localhost/local_base"
        # Should use .env.dev value for DEBUG (overrides .env)
        assert config.debug is True
        # Should use .env.dev value for LOG_LEVEL
        assert config.log_level == "DEBUG"
        # Should use .env.dev.local value for PORT (overrides .env)
        assert config.port == 3000

    def test_load_with_explicit_env(self, tmp_path: Path) -> None:
        """Test loading with explicit environment."""
        (tmp_path / ".env").write_text("PORT=8000\n")
        (tmp_path / ".env.prod").write_text("PORT=80\n")

        class Config(DotEnvConfig):
            port: int = Field()

        config = Config.load(env="prod", env_dir=tmp_path)
        assert config.port == 80

    def test_load_env_from_environment_variable(self, tmp_path: Path, monkeypatch) -> None:
        """Test loading env from ENV environment variable."""
        (tmp_path / ".env").write_text("VALUE=base\n")
        (tmp_path / ".env.custom").write_text("VALUE=custom\n")

        # Set ENV environment variable
        monkeypatch.setenv("ENV", "custom")

        class Config(DotEnvConfig):
            value: str = Field()

        config = Config.load(env_dir=tmp_path)
        assert config.value == "custom"

    def test_load_override_true(self, tmp_path: Path, monkeypatch) -> None:
        """Test override=True (env file overrides existing env vars)."""
        # Set environment variable
        monkeypatch.setenv("PORT", "9000")

        # Create .env file with different value
        (tmp_path / ".env").write_text("PORT=8000\n")

        class Config(DotEnvConfig):
            port: int = Field()

        config = Config.load(env_dir=tmp_path, override=True)
        # .env file should override env var
        assert config.port == 8000

    def test_load_override_false(self, tmp_path: Path, monkeypatch) -> None:
        """Test override=False (existing env vars take precedence)."""
        # Set environment variable
        monkeypatch.setenv("PORT", "9000")

        # Create .env file with different value
        (tmp_path / ".env").write_text("PORT=8000\n")

        class Config(DotEnvConfig):
            port: int = Field()

        config = Config.load(env_dir=tmp_path, override=False)
        # Existing env var should take precedence
        assert config.port == 9000

    def test_load_missing_env_dir_directory(self) -> None:
        """Test loading with non-existent env file directory."""

        class Config(DotEnvConfig):
            value: str = Field(default="test")

        with pytest.raises(FileNotFoundError) as exc_info:
            Config.load(env_dir=Path("/nonexistent/directory"))

        assert "does not exist" in str(exc_info.value)

    def test_load_from_cwd(self, tmp_path: Path, monkeypatch) -> None:
        """Test loading from current working directory."""
        # Change to temp directory
        monkeypatch.chdir(tmp_path)

        # Create .env in cwd
        (tmp_path / ".env").write_text("VALUE=from_cwd\n")

        class Config(DotEnvConfig):
            value: str = Field()

        config = Config.load()
        assert config.value == "from_cwd"

    def test_load_from_dotenv_dir_env_var(self, tmp_path: Path, monkeypatch) -> None:
        """Test loading from DOTENV_DIR environment variable."""
        # Set DOTENV_DIR
        monkeypatch.setenv("DOTENV_DIR", str(tmp_path))

        # Create .env in that directory
        (tmp_path / ".env").write_text("VALUE=from_dotenv_dir\n")

        class Config(DotEnvConfig):
            value: str = Field()

        config = Config.load()
        assert config.value == "from_dotenv_dir"

    def test_missing_env_dirs_are_ignored(self, tmp_path: Path, monkeypatch) -> None:
        """Test that missing .env files are silently ignored."""
        # Don't create any .env files
        # Clear any existing VALUE env var to avoid pollution
        monkeypatch.delenv("VALUE", raising=False)

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        # Should not raise error, just use defaults
        config = Config.load(env="dev", env_dir=tmp_path)
        assert config.value == "default"

    def test_env_parameter_validation_prevents_path_traversal(self, tmp_path: Path) -> None:
        """Test that env parameter is validated to prevent path traversal attacks."""

        class Config(DotEnvConfig):
            value: str = Field(default="test")

        # Test various malicious env values
        malicious_envs = [
            "../etc/passwd",
            "../../secrets",
            "..",
            ".",
            "dev/../prod",
            "dev/../../etc",
            "dev/local",
            "/etc/passwd",
        ]

        for malicious_env in malicious_envs:
            with pytest.raises(ValueError) as exc_info:
                Config.load(env=malicious_env, env_dir=tmp_path)

            assert "Invalid environment name" in str(exc_info.value)
            assert "alphanumeric" in str(exc_info.value)

    def test_env_parameter_allows_valid_names(self, tmp_path: Path, monkeypatch) -> None:
        """Test that valid environment names are accepted."""
        # Clear any existing VALUE env var to avoid pollution
        monkeypatch.delenv("VALUE", raising=False)

        class Config(DotEnvConfig):
            value: str = Field(default="test")

        # Test valid env names
        valid_envs = ["dev", "prod", "test", "staging", "dev-local", "test_env", "prod123"]

        for valid_env in valid_envs:
            # Should not raise error
            config = Config.load(env=valid_env, env_dir=tmp_path)
            assert config.value == "test"


class TestEnvVarName:
    """Test environment variable name handling."""

    def test_field_name_to_upper(self, monkeypatch) -> None:
        """Test field name converts to UPPER_CASE for env var."""
        monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/db")

        class Config(DotEnvConfig):
            database_url: str = Field()

        config = Config.load()
        assert config.database_url == "postgresql://localhost/db"

    def test_alias_used_instead_of_field_name(self, monkeypatch) -> None:
        """Test alias is used for env var name."""
        monkeypatch.setenv("DB_CONNECTION", "postgresql://localhost/db")

        class Config(DotEnvConfig):
            postgres_dsn: str = Field(alias="DB_CONNECTION")

        config = Config.load()
        assert config.postgres_dsn == "postgresql://localhost/db"

    def test_load_from_dict_supports_both_names(self) -> None:
        """Test load_from_dict supports both field name and env var name."""

        class Config(DotEnvConfig):
            database_url: str = Field()

        # Using field name
        config1 = Config.load_from_dict({"database_url": "test1"})
        assert config1.database_url == "test1"

        # Using env var name (UPPER_CASE)
        config2 = Config.load_from_dict({"DATABASE_URL": "test2"})
        assert config2.database_url == "test2"


class TestGetEnvVarNames:
    """Every name a field reads, in the order `load()` tries them."""

    def test_unaliased_field_uses_the_prefixed_upper_case_name(self) -> None:
        assert get_env_var_names("database_url") == ("DATABASE_URL",)
        assert get_env_var_names("host", prefix="DB_") == ("DB_HOST",)

    def test_alias_is_absolute_and_ignores_the_prefix(self) -> None:
        assert get_env_var_names("dsn", alias="DATABASE", prefix="APP_") == ("DATABASE",)

    def test_ordered_aliases_keep_declaration_order(self) -> None:
        assert get_env_var_names("api_key", alias=["NEW_KEY", "OLD_KEY"], prefix="APP_") == (
            "NEW_KEY",
            "OLD_KEY",
        )

    def test_primary_name_helper_matches_the_first_entry(self) -> None:
        aliases = ["NEW_KEY", "OLD_KEY"]

        assert get_env_var_name("api_key", aliases) == get_env_var_names("api_key", aliases)[0]
        assert get_env_var_name("api_key", aliases) == "NEW_KEY"

    def test_legacy_empty_alias_falls_back_to_the_prefixed_field_name(self) -> None:
        assert get_env_var_names("legacy", alias="", prefix="APP_") == ("APP_LEGACY",)

    @pytest.mark.parametrize(
        ("alias", "expected"),
        [
            (None, ("APP_API_KEY",)),
            ("", ("APP_API_KEY",)),
            ("OLD_KEY", ("OLD_KEY",)),
            (["NEW_KEY", "OLD_KEY"], ("NEW_KEY", "OLD_KEY")),
        ],
        ids=["unaliased", "legacy-empty", "single", "multi"],
    )
    def test_field_info_form_uses_the_declared_alias_snapshot(
        self, alias: str | list[str] | None, expected: tuple[str, ...]
    ) -> None:
        assert get_field_env_var_names("api_key", FieldInfo(alias=alias), "APP_") == expected

    @pytest.mark.parametrize(
        ("alias", "error"),
        [
            (b"NEW_KEY", TypeError),
            ({"NEW_KEY", "OLD_KEY"}, TypeError),
            ([], ValueError),
            (["NEW_KEY", ""], ValueError),
            (["NEW_KEY", "NEW_KEY"], ValueError),
        ],
        ids=["bytes", "set", "empty", "blank", "duplicate"],
    )
    def test_invalid_aliases_are_rejected(self, alias: object, error: type[Exception]) -> None:
        with pytest.raises(error):
            get_env_var_names("api_key", alias)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    def test_get_env_var_reads_the_first_alias_present(self, monkeypatch) -> None:
        monkeypatch.delenv("DOTENVMODEL_TEST_NEW_KEY", raising=False)
        monkeypatch.setenv("DOTENVMODEL_TEST_OLD_KEY", "fallback")

        assert get_env_var("api_key", ["DOTENVMODEL_TEST_NEW_KEY", "DOTENVMODEL_TEST_OLD_KEY"]) == (
            "fallback"
        )

        monkeypatch.setenv("DOTENVMODEL_TEST_NEW_KEY", "primary")
        assert get_env_var("api_key", ["DOTENVMODEL_TEST_NEW_KEY", "DOTENVMODEL_TEST_OLD_KEY"]) == (
            "primary"
        )

        monkeypatch.setenv("DOTENVMODEL_TEST_NEW_KEY", "")
        assert (
            get_env_var("api_key", ["DOTENVMODEL_TEST_NEW_KEY", "DOTENVMODEL_TEST_OLD_KEY"]) == ""
        )


class TestResolveEnvValueByNames:
    """Source-layer priority first, alias declaration order second."""

    def test_higher_priority_layer_wins_across_aliases(self) -> None:
        layer = DotenvLayer(values={"NEW_KEY": "from-file"}, base_dir=Path("/srv"), files=())

        name, value = resolve_env_value_by_names(
            ("NEW_KEY", "OLD_KEY"), dotenv_layer=layer, environ={"OLD_KEY": "from-environ"}
        )

        assert (name, value) == ("OLD_KEY", "from-environ")

    def test_dotfile_layer_wins_across_aliases_under_override(self) -> None:
        layer = DotenvLayer(values={"OLD_KEY": "from-file"}, base_dir=Path("/srv"), files=())

        name, value = resolve_env_value_by_names(
            ("NEW_KEY", "OLD_KEY"),
            dotenv_layer=layer,
            environ={"NEW_KEY": "from-environ"},
            override=True,
        )

        assert (name, value) == ("OLD_KEY", "from-file")

    def test_alias_order_decides_within_one_layer(self) -> None:
        name, value = resolve_env_value_by_names(
            ("NEW_KEY", "OLD_KEY"), environ={"NEW_KEY": "new", "OLD_KEY": "old"}
        )

        assert (name, value) == ("NEW_KEY", "new")

    def test_present_empty_value_stops_the_search(self) -> None:
        layer = DotenvLayer(values={"OLD_KEY": "from-file"}, base_dir=Path("/srv"), files=())

        name, value = resolve_env_value_by_names(
            ("NEW_KEY", "OLD_KEY"), dotenv_layer=layer, environ={"NEW_KEY": ""}
        )

        assert (name, value) == ("NEW_KEY", "")

    def test_unset_reports_the_primary_name_and_no_value(self) -> None:
        name, value = resolve_env_value_by_names(("NEW_KEY", "OLD_KEY"), environ={})

        assert (name, value) == ("NEW_KEY", None)

    @pytest.mark.parametrize(
        ("names", "error"),
        [("NEW_KEY", TypeError), (42, TypeError), ((), ValueError)],
        ids=["single-string", "non-sequence", "empty"],
    )
    def test_invalid_name_collections_are_rejected(
        self, names: object, error: type[Exception]
    ) -> None:
        with pytest.raises(error):
            resolve_env_value_by_names(names, environ={})  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]


class TestMultiAliasResolution:
    """`load()` and `load_from_dict()` resolve a field's aliases in priority order."""

    def test_process_environment_fallback_outranks_the_dotfile_primary(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("NEW_API_KEY", raising=False)
        monkeypatch.setenv("OLD_API_KEY", "from-environ")
        (tmp_path / ".env").write_text("NEW_API_KEY=from-dotenv\n")

        class Config(DotEnvConfig):
            api_key: str = Field(alias=["NEW_API_KEY", "OLD_API_KEY"])

        assert Config.load(env_dir=tmp_path).api_key == "from-environ"

    def test_dotfile_fallback_outranks_the_process_environment_primary_under_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEW_API_KEY", "from-environ")
        (tmp_path / ".env").write_text("OLD_API_KEY=from-dotenv\n")

        class Config(DotEnvConfig):
            api_key: str = Field(alias=["NEW_API_KEY", "OLD_API_KEY"])

        assert Config.load(env_dir=tmp_path, override=True).api_key == "from-dotenv"

    def test_declaration_order_decides_within_one_layer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEW_API_KEY", "primary")
        monkeypatch.setenv("OLD_API_KEY", "fallback")

        class Config(DotEnvConfig):
            api_key: str = Field(alias=["NEW_API_KEY", "OLD_API_KEY"])

        assert Config.load(read_dotfiles=False).api_key == "primary"

    def test_empty_earlier_alias_masks_a_later_alias(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NEW_PORT", "")
        monkeypatch.setenv("OLD_PORT", "9000")

        class Config(DotEnvConfig):
            port: int = Field(default=8000, alias=["NEW_PORT", "OLD_PORT"])

        assert Config.load(read_dotfiles=False).port == 8000

    def test_empty_higher_layer_value_masks_a_lower_layer_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEW_PORT", "")
        (tmp_path / ".env").write_text("OLD_PORT=9000\n")

        class Config(DotEnvConfig):
            port: int = Field(default=8000, alias=["NEW_PORT", "OLD_PORT"])

        assert Config.load(env_dir=tmp_path).port == 8000

    def test_empty_dotfile_alias_masks_the_process_environment_under_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OLD_PORT", "9000")
        (tmp_path / ".env").write_text("NEW_PORT=\n")

        class Config(DotEnvConfig):
            port: int = Field(default=8000, alias=["NEW_PORT", "OLD_PORT"])

        assert Config.load(env_dir=tmp_path, override=True).port == 8000

    def test_empty_winning_value_keeps_a_required_field_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEW_PORT", "")
        monkeypatch.setenv("OLD_PORT", "9000")

        class Config(DotEnvConfig):
            port: int = Field(alias=["NEW_PORT", "OLD_PORT"])

        with pytest.raises(MissingFieldError):
            Config.load(read_dotfiles=False)

    def test_dict_load_tries_aliases_in_order_before_the_field_name(self) -> None:
        class Config(DotEnvConfig):
            api_key: str = Field(alias=["NEW_API_KEY", "OLD_API_KEY"])

        assert Config.load_from_dict({"OLD_API_KEY": "legacy"}).api_key == "legacy"
        assert (
            Config.load_from_dict({"NEW_API_KEY": "primary", "OLD_API_KEY": "legacy"}).api_key
            == "primary"
        )
        assert Config.load_from_dict({"api_key": "field-name"}).api_key == "field-name"
        assert (
            Config.load_from_dict({"OLD_API_KEY": "legacy", "api_key": "field-name"}).api_key
            == "legacy"
        )

    def test_dict_empty_alias_masks_later_aliases_and_the_field_name(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8000, alias=["NEW_PORT", "OLD_PORT"])

        config = Config.load_from_dict({"NEW_PORT": "", "OLD_PORT": "9000", "port": "7000"})

        assert config.port == 8000


def _make_symlink(target: Path, link: Path, *, target_is_directory: bool = False) -> None:
    """Create a symlink or skip where the platform forbids it (Windows without privilege)."""
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError as exc:
        if sys.platform == "win32" and getattr(exc, "winerror", None) == 1314:
            pytest.skip(f"Symlink creation unavailable: {exc}")
        raise


class TestReadEnvFile:
    """read_env_file() reads one explicit file, hermetically by default, without mutating os.environ."""

    def test_reads_only_the_named_file_ignoring_sibling_cascade(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("VALUE=base\n")
        (tmp_path / ".env.local").write_text("VALUE=local\n")
        (tmp_path / ".env.dev").write_text("VALUE=dev\n")
        (tmp_path / ".env.dev.local").write_text("VALUE=dev_local\n")
        environ_before = dict(os.environ)

        layer = read_env_file(tmp_path / ".env.dev")

        assert layer.values == {"VALUE": "dev"}
        assert layer.raw_values == {"VALUE": "dev"}
        assert layer.files == (tmp_path / ".env.dev",)
        assert layer.base_dir == tmp_path
        assert dict(os.environ) == environ_before

    def test_accepts_str_and_path_equivalently(self, tmp_path: Path) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text("VALUE=1\n")

        assert read_env_file(env_file) == read_env_file(str(env_file))

    def test_relative_path_is_absolutized_lexically_without_normalization(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        nested = tmp_path / "nested"
        nested.mkdir()
        (tmp_path / ".env").write_text("VALUE=1\n")
        monkeypatch.chdir(nested)

        layer = read_env_file("../.env")

        expected = Path.cwd() / ".." / ".env"
        assert layer.values == {"VALUE": "1"}
        assert layer.files == (expected,)
        assert ".." in layer.files[0].parts
        assert layer.base_dir == expected.parent

    def test_tilde_path_is_treated_literally_without_home_expansion(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        cwd = tmp_path / "cwd"
        literal_dir = cwd / "~"
        home = tmp_path / "home"
        literal_dir.mkdir(parents=True)
        home.mkdir()
        (literal_dir / ".env").write_text("VALUE=literal\n")
        (home / ".env").write_text("VALUE=expanded\n")
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.chdir(cwd)

        layer = read_env_file("~/.env")

        expected = cwd / "~" / ".env"
        assert layer.values == {"VALUE": "literal"}
        assert layer.files == (expected,)
        assert layer.base_dir == expected.parent

    def test_missing_file_raises_and_logs_error_by_default(self, tmp_path: Path, caplog) -> None:
        missing = tmp_path / ".env"

        with (
            caplog.at_level(logging.DEBUG, logger="dotenvmodel"),
            pytest.raises(FileNotFoundError) as excinfo,
        ):
            read_env_file(missing)

        assert excinfo.value.errno == errno.ENOENT
        assert excinfo.value.strerror == os.strerror(errno.ENOENT)
        assert excinfo.value.filename == str(missing)
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert "not found" in errors[0].getMessage()
        assert not any(
            r.levelno == logging.INFO and "Reading .env file" in r.getMessage()
            for r in caplog.records
        )

    @pytest.mark.parametrize("interpolate", [True, False])
    def test_missing_file_with_missing_ok_returns_empty_layer(
        self, tmp_path: Path, caplog, interpolate: bool
    ) -> None:
        missing = tmp_path / "absent-dir" / ".env"

        with caplog.at_level(logging.DEBUG, logger="dotenvmodel"):
            layer = read_env_file(missing, missing_ok=True, interpolate=interpolate)

        assert layer.values == {}
        assert layer.raw_values == {}
        assert layer.values is layer.raw_values
        assert layer.files == ()
        assert layer.base_dir == missing.parent
        records = [r for r in caplog.records if r.name == "dotenvmodel"]
        assert not any(r.levelno >= logging.INFO for r in records)
        assert any(r.levelno == logging.DEBUG and "not found" in r.getMessage() for r in records)

    def test_existing_empty_file_is_a_successful_read(self, tmp_path: Path, caplog) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text("")

        with caplog.at_level(logging.DEBUG, logger="dotenvmodel"):
            layer = read_env_file(env_file)

        assert layer.values == {}
        assert layer.raw_values == {}
        assert layer.files == (env_file,)
        assert layer.base_dir == tmp_path
        records = [r for r in caplog.records if r.name == "dotenvmodel"]
        assert not any(r.levelno >= logging.WARNING for r in records)
        assert any(
            r.levelno == logging.INFO and "Reading .env file" in r.getMessage() for r in records
        )

    @pytest.mark.parametrize("missing_ok", [False, True])
    def test_directory_path_raises_is_a_directory(self, tmp_path: Path, missing_ok: bool) -> None:
        with pytest.raises(IsADirectoryError) as excinfo:
            read_env_file(tmp_path, missing_ok=missing_ok)

        assert excinfo.value.errno == errno.EISDIR
        assert excinfo.value.strerror == "Environment file path is a directory"
        assert excinfo.value.filename == str(tmp_path)

    @pytest.mark.parametrize("missing_ok", [False, True])
    @pytest.mark.parametrize("spelling", ["", "."])
    def test_empty_and_dot_spellings_resolve_to_cwd_and_raise(
        self, tmp_path: Path, monkeypatch, missing_ok: bool, spelling: str
    ) -> None:
        monkeypatch.chdir(tmp_path)

        with pytest.raises(IsADirectoryError) as excinfo:
            read_env_file(spelling, missing_ok=missing_ok)

        assert excinfo.value.errno == errno.EISDIR
        assert excinfo.value.filename == str(Path.cwd())

    @pytest.mark.parametrize("missing_ok", [False, True])
    def test_symlink_to_directory_raises_is_a_directory(
        self, tmp_path: Path, missing_ok: bool
    ) -> None:
        link = tmp_path / "link.env"
        _make_symlink(tmp_path, link, target_is_directory=True)

        with pytest.raises(IsADirectoryError) as excinfo:
            read_env_file(link, missing_ok=missing_ok)

        assert excinfo.value.errno == errno.EISDIR
        assert excinfo.value.filename == str(link)

    def test_non_directory_ancestor_propagates_even_when_missing_ok(self, tmp_path: Path) -> None:
        not_a_dir = tmp_path / "regular-file"
        not_a_dir.write_text("content")

        with pytest.raises(NotADirectoryError):
            read_env_file(not_a_dir / ".env", missing_ok=True)

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits are not enforced")
    def test_unreadable_file_propagates_even_when_missing_ok(self, tmp_path: Path) -> None:
        if os.geteuid() == 0:
            pytest.skip("root bypasses file permission checks")
        env_file = tmp_path / ".env"
        env_file.write_text("VALUE=1\n")
        env_file.chmod(0o000)
        try:
            with pytest.raises(PermissionError):
                read_env_file(env_file, missing_ok=True)
        finally:
            env_file.chmod(0o644)

    def test_invalid_utf8_propagates_even_when_missing_ok(self, tmp_path: Path, caplog) -> None:
        env_file = tmp_path / ".env"
        env_file.write_bytes(b"KEY=\xff\xfe\n")

        with (
            caplog.at_level(logging.INFO, logger="dotenvmodel"),
            pytest.raises(UnicodeDecodeError),
        ):
            read_env_file(env_file, missing_ok=True)

        assert any(
            r.levelno == logging.INFO and str(env_file) in r.getMessage() for r in caplog.records
        )

    def test_symlink_to_file_reads_target_and_keeps_lexical_link_path(self, tmp_path: Path) -> None:
        target = tmp_path / "real.env"
        target.write_text("VALUE=target\n")
        link = tmp_path / "link.env"
        _make_symlink(target, link)

        layer = read_env_file(link)

        assert layer.values == {"VALUE": "target"}
        assert layer.files == (link,)
        assert layer.base_dir == tmp_path

    def test_broken_symlink_raises_by_default_and_is_tolerated_with_missing_ok(
        self, tmp_path: Path
    ) -> None:
        link = tmp_path / "broken.env"
        _make_symlink(tmp_path / "absent.env", link)

        with pytest.raises(FileNotFoundError):
            read_env_file(link)

        layer = read_env_file(link, missing_ok=True)
        assert layer.values == {}
        assert layer.files == ()
        assert layer.base_dir == tmp_path

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="mkfifo unavailable")
    def test_fifo_is_read_in_one_snapshot_with_duplicate_warning(
        self, tmp_path: Path, caplog
    ) -> None:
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
                result.append(read_env_file(fifo_path))
            except BaseException as exc:  # pragma: no cover - surfaced below
                read_error.append(exc)

        writer_thread = threading.Thread(target=_write_fifo, daemon=True)
        reader = threading.Thread(target=_read_fifo, daemon=True)
        writer_thread.start()
        try:
            with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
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
        assert layer.files == (fifo_path,)
        duplicate_warnings = [r for r in caplog.records if "Duplicate key" in r.getMessage()]
        assert len(duplicate_warnings) == 1
        assert "lines 1, 2" in duplicate_warnings[0].getMessage()

    def test_default_is_hermetic_and_ignores_ambient_loading_knobs(
        self, tmp_path: Path, monkeypatch, caplog
    ) -> None:
        monkeypatch.setenv("PROCESS_ONLY", "from-process")
        monkeypatch.setenv("ENV", "../etc")
        monkeypatch.setenv("DOTENV_DIR", str(tmp_path / "elsewhere"))
        for knob in (
            "DOTENV_OVERRIDE",
            "DOTENV_READ_DOTFILES",
            "DOTENV_READ_ENVIRON",
            "DOTENV_LOAD_LOCAL",
        ):
            monkeypatch.setenv(knob, "banana")
        env_file = tmp_path / ".env"
        env_file.write_text("A=${PROCESS_ONLY}\nB=${A}-suffix\n")

        with caplog.at_level(logging.DEBUG, logger="dotenvmodel"):
            layer = read_env_file(env_file)

        assert layer.values == {"A": "", "B": "-suffix"}
        assert "PROCESS_ONLY" not in layer.values
        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert warnings == []

    @pytest.mark.parametrize("env_var_value", ["true", "banana"])
    def test_dotenv_read_environ_has_no_effect(
        self, tmp_path: Path, monkeypatch, env_var_value: str
    ) -> None:
        monkeypatch.setenv("PROCESS_ONLY", "from-process")
        monkeypatch.setenv("DOTENV_READ_ENVIRON", env_var_value)
        env_file = tmp_path / ".env"
        env_file.write_text("A=${PROCESS_ONLY}\n")

        layer = read_env_file(env_file)

        assert layer.values == {"A": ""}

    def test_read_environ_true_seeds_interpolation_without_merging_process_env(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("PROCESS_ONLY", "from-process")
        monkeypatch.setenv("SHADOWED", "from-process")
        monkeypatch.setenv("ONLY_IN_PROCESS", "present")
        monkeypatch.setenv("FORWARD_REF", "from-process")
        env_file = tmp_path / ".env"
        env_file.write_text(
            "A=${PROCESS_ONLY}\nSHADOWED=from-file\nB=${SHADOWED}\nC=${FORWARD_REF}\nFORWARD_REF=late\n"
        )
        environ_before = dict(os.environ)

        layer = read_env_file(env_file, read_environ=True)

        assert layer.values == {
            "A": "from-process",
            "SHADOWED": "from-file",
            "B": "from-file",
            "C": "from-process",
            "FORWARD_REF": "late",
        }
        assert "ONLY_IN_PROCESS" not in layer.values
        assert dict(os.environ) == environ_before

    def test_interpolate_true_preserves_raw_values_for_opt_out_lookups(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.delenv("HOST", raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text(
            "HOST=db.internal\n"
            "URL=postgres://${HOST}/app\n"
            "DEFAULTED=${MISSING:-fallback}\n"
            "ESCAPED=${{HOST}\n"
        )

        layer = read_env_file(env_file)

        assert layer.values == {
            "HOST": "db.internal",
            "URL": "postgres://db.internal/app",
            "DEFAULTED": "fallback",
            "ESCAPED": "${HOST}",
        }
        assert layer.raw_values == {
            "HOST": "db.internal",
            "URL": "postgres://${HOST}/app",
            "DEFAULTED": "${MISSING:-fallback}",
            "ESCAPED": "${{HOST}",
        }
        assert resolve_env_value("URL", dotenv_layer=layer, environ={}) == (
            "postgres://db.internal/app"
        )
        assert (
            resolve_env_value("URL", dotenv_layer=layer, environ={}, interpolate=False)
            == "postgres://${HOST}/app"
        )

    def test_interpolate_false_keeps_literal_text_in_both_views(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("PROCESS_ONLY", "from-process")
        env_file = tmp_path / ".env"
        env_file.write_text("A=${PROCESS_ONLY}\n")

        layer = read_env_file(env_file, read_environ=True, interpolate=False)

        assert layer.values is layer.raw_values
        assert layer.values == {"A": "${PROCESS_ONLY}"}
        assert (
            resolve_env_value("A", dotenv_layer=layer, environ={}, interpolate=False)
            == "${PROCESS_ONLY}"
        )

    @pytest.mark.skipif(not Path("/dev/null").exists(), reason="/dev/null unavailable")
    def test_dev_null_reads_as_an_empty_file(self) -> None:
        layer = read_env_file("/dev/null")

        assert layer.values == {}
        assert layer.files == (Path("/dev/null"),)
        assert layer.base_dir == Path("/dev")

    def test_parses_quotes_export_comments_and_utf8_bom(self, tmp_path: Path) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text(
            '\ufeffQUOTED="a b"\n'
            "export EXPORTED=yes\n"
            "HASH_VALUE=#literal\n"
            "EMPTY_VALUE= # comment\n"
            "BARE_KEY\n",
            encoding="utf-8",
        )

        layer = read_env_file(env_file)

        assert layer.values == {
            "QUOTED": "a b",
            "EXPORTED": "yes",
            "HASH_VALUE": "#literal",
            "EMPTY_VALUE": "",
        }
        assert "BARE_KEY" not in layer.values

    def test_duplicate_key_warns_with_lines_and_never_logs_values(
        self, tmp_path: Path, caplog
    ) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text("API_TOKEN=s3cr3t-first\nAPI_TOKEN=s3cr3t-second\n")

        with caplog.at_level(logging.DEBUG, logger="dotenvmodel"):
            layer = read_env_file(env_file)

        assert layer.values == {"API_TOKEN": "s3cr3t-second"}
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert "'API_TOKEN'" in message
        assert "lines 1, 2" in message
        for record in caplog.records:
            assert "s3cr3t-first" not in record.getMessage()
            assert "s3cr3t-second" not in record.getMessage()
        assert "API_TOKEN" in repr(layer)
        assert "s3cr3t-first" not in repr(layer)
        assert "s3cr3t-second" not in repr(layer)

    @pytest.mark.parametrize("option_name", ["read_environ", "interpolate", "missing_ok"])
    @pytest.mark.parametrize(
        "invalid",
        ["false", 0, ["hunter2"]],
        ids=["str", "int", "list"],
    )
    def test_rejects_non_bool_options_before_stat(
        self, tmp_path: Path, option_name: str, invalid: Any
    ) -> None:
        kwargs: dict[str, Any] = {option_name: invalid}

        with pytest.raises(TypeError) as exc_info:
            read_env_file(tmp_path / "missing" / ".env", **kwargs)

        message = str(exc_info.value)
        assert option_name in message
        assert type(invalid).__name__ in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")
