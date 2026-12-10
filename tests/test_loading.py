"""Tests for .env file loading and environment variable handling."""

import errno
import logging
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import dotenvmodel.loading as loading_module
from dotenvmodel import DotEnvConfig, Field, read_env_file, resolve_env_value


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


def _make_symlink(target: Path, link: Path, *, target_is_directory: bool = False) -> None:
    """Create a symlink or skip where the platform forbids it (Windows without privilege)."""
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError as exc:
        if sys.platform == "win32" and getattr(exc, "winerror", None) == 1314:
            pytest.skip(f"Symlink creation unavailable: {exc}")
        raise


class _UnreadableEnvironment:
    """Mapping-shaped stand-in that fails if a reader consults the process environment."""

    def keys(self) -> list[str]:
        raise AssertionError("the process environment was read")

    def get(self, key: str, default: str | None = None) -> str | None:
        raise AssertionError(f"the process environment key {key!r} was read")

    def __getitem__(self, key: str) -> str:
        raise AssertionError(f"the process environment key {key!r} was read")


def _guard_against_process_environment_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block environment reads without narrowing unrelated stdlib `os` behaviour."""
    environ = _UnreadableEnvironment()
    guarded_os = SimpleNamespace(**(vars(os) | {"environ": environ, "getenv": environ.get}))
    monkeypatch.setattr(loading_module, "os", guarded_os)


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
        assert not any(r.levelno >= logging.WARNING for r in records)
        assert any(r.levelno == logging.DEBUG and "not found" in r.getMessage() for r in records)

    def test_missing_optional_file_does_not_read_process_environment(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        _guard_against_process_environment_reads(monkeypatch)

        layer = read_env_file(tmp_path / "missing.env", read_environ=True, missing_ok=True)

        assert layer.values == {}
        assert layer.values is layer.raw_values
        assert layer.files == ()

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

        assert not any("Reading .env file" in record.message for record in caplog.records)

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

        def _write_fifo() -> None:
            try:
                with fifo_path.open("w", encoding="utf-8") as writer:
                    writer.write("A=1\nA=2\n")
            except BaseException as exc:  # pragma: no cover - surfaced below
                write_error.append(exc)

        thread = threading.Thread(target=_write_fifo, daemon=True)
        thread.start()
        try:
            with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
                layer = read_env_file(fifo_path)
        finally:
            thread.join(timeout=5)

        assert not thread.is_alive()
        assert write_error == []
        assert layer.values == {"A": "2"}
        assert layer.files == (fifo_path,)
        duplicate_warnings = [r for r in caplog.records if "Duplicate key" in r.getMessage()]
        assert len(duplicate_warnings) == 1
        assert "lines 1, 2" in duplicate_warnings[0].getMessage()

    def test_default_read_does_not_access_process_environment(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text("A=1\nB=${A}-suffix\n")
        _guard_against_process_environment_reads(monkeypatch)

        layer = read_env_file(env_file)

        assert layer.values == {"A": "1", "B": "1-suffix"}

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
