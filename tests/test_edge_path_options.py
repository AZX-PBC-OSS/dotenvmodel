"""Tests for Path field options, the checks they enforce, and their anchor."""

import logging
import os
import sys
from pathlib import Path
from typing import Any, NoReturn

import pytest

from dotenvmodel import (
    DotEnvConfig,
    DotenvLayer,
    Field,
    SecretStr,
    ValidatorContext,
    field_validator,
)
from dotenvmodel._constants import LOGGER_NAME
from dotenvmodel.coercion import coerce_value
from dotenvmodel.exceptions import TypeCoercionError
from tests.conftest import assert_secret_absent_from_chain

type LogDirPath = Path
type MaybeLogDirPath = Path | None


def make_symlink(link: Path, target: Path, *, directory: bool) -> None:
    """Create a symlink, skipping where the platform forbids it."""
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        if sys.platform == "win32" and getattr(exc, "winerror", None) == 1314:
            pytest.skip(f"symlink creation unavailable: {exc}")
        raise


class TestPathResolution:
    """Test resolve_path option."""

    def test_tilde_expanded_by_default(self) -> None:
        class Config(DotEnvConfig):
            path: Path = Field()

        config = Config.load_from_dict({"PATH": "~/logs"})
        assert config.path == (Path.home() / "logs").resolve()

    def test_relative_resolved_by_default(self) -> None:
        class Config(DotEnvConfig):
            path: Path = Field()

        config = Config.load_from_dict({"PATH": "./output"})
        assert config.path == Path("./output").resolve()
        assert config.path.is_absolute()

    def test_disabled_keeps_raw(self) -> None:
        class Config(DotEnvConfig):
            path: Path = Field(resolve_path=False)

        config = Config.load_from_dict({"PATH": "~/logs"})
        assert config.path == Path("~/logs")

    def test_nonexistent_path_does_not_crash(self) -> None:
        class Config(DotEnvConfig):
            path: Path = Field()

        config = Config.load_from_dict({"PATH": "/nonexistent/path/that/does/not/exist"})
        assert isinstance(config.path, Path)

    def test_symlinked_path_resolved_to_target(self, tmp_path: Path) -> None:
        """`resolve_path` follows symlinks, so a linked path reports its target.

        Pins the `resolve` half of the documented `expanduser` + `resolve`
        contract with a link this test owns: which system paths are symlinks
        (macOS `/var`, for one) differs per platform, so the link is made here.
        """
        target = tmp_path / "target"
        target.mkdir()
        link = tmp_path / "link"
        make_symlink(link, target, directory=True)

        class Config(DotEnvConfig):
            path: Path = Field()

        config = Config.load_from_dict({"PATH": str(link)})
        assert config.path == target.resolve()

    def test_reload_resolves_path(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            log_dir: Path = Field(default=Path("/tmp"))

        monkeypatch.delenv("LOG_DIR", raising=False)
        config = Config.load()

        monkeypatch.setenv("LOG_DIR", "~/logs")
        config.reload()
        assert config.log_dir == (Path.home() / "logs").resolve()


class TestRequireExists:
    """Test require_exists option."""

    def test_existing_path_passes(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            cert: Path = Field(require_exists=True)

        config = Config.load_from_dict({"CERT": str(tmp_path)})
        assert config.cert == tmp_path

    def test_nonexistent_path_raises(self) -> None:
        class Config(DotEnvConfig):
            cert: Path = Field(require_exists=True)

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"CERT": "/nonexistent/path.pem"})
        assert "does not exist" in str(exc_info.value)

    def test_require_exists_with_resolve(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            cert: Path = Field(require_exists=True, resolve_path=True)

        real_file = tmp_path / "cert.pem"
        real_file.touch()

        config = Config.load_from_dict({"CERT": str(real_file)})
        assert config.cert.exists()

    def test_require_exists_off_by_default(self) -> None:
        class Config(DotEnvConfig):
            cert: Path = Field()

        config = Config.load_from_dict({"CERT": "/nonexistent/path.pem"})
        assert isinstance(config.cert, Path)


class TestTypedPathDefaults:
    """A typed Path default finalizes like a loaded or overridden Path value.

    A ``default=Path(...)`` / ``default_factory`` Path skips string coercion
    entirely, so default resolution must apply the field's
    ``resolve_path``/``require_exists`` options itself; before this was
    wired, such a default silently loaded raw and unchecked.
    """

    def test_load_resolves_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("LOG_DIR", raising=False)

        class Config(DotEnvConfig):
            log_dir: Path = Field(default=Path("~/typed-default-logs"))

        config = Config.load(read_dotfiles=False)
        assert config.log_dir == (Path.home() / "typed-default-logs").resolve()

    def test_default_factory_resolves(self) -> None:
        class Config(DotEnvConfig):
            log_dir: Path = Field(default_factory=lambda: Path("./typed-factory-logs"))

        config = Config.load_from_dict({})
        assert config.log_dir == Path("./typed-factory-logs").resolve()

    def test_blank_external_value_falls_back_to_resolved_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "TPD_"
            log_dir: Path = Field(default=Path("~/typed-blank-logs"))

        monkeypatch.setenv("TPD_LOG_DIR", "   ")
        config = Config.load(read_dotfiles=False)
        assert config.log_dir == (Path.home() / "typed-blank-logs").resolve()

    def test_blank_override_falls_back_to_resolved_default(self) -> None:
        class Config(DotEnvConfig):
            log_dir: Path = Field(default=Path("~/typed-override-blank-logs"))

        config = Config.load_from_dict({})
        overridden = config.with_overrides(log_dir="")

        assert overridden.log_dir == (Path.home() / "typed-override-blank-logs").resolve()
        assert overridden.field_sources["log_dir"] == "default"

    def test_load_field_resolves_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Config(DotEnvConfig):
            env_prefix = "TPD_LF_"
            log_dir: Path = Field(default=Path("~/typed-load-field-logs"))

        monkeypatch.delenv("TPD_LF_LOG_DIR", raising=False)
        assert (
            Config.load_field("log_dir", read_dotfiles=False)
            == (Path.home() / "typed-load-field-logs").resolve()
        )

    def test_load_field_with_source_resolves_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Config(DotEnvConfig):
            env_prefix = "TPD_LFS_"
            log_dir: Path = Field(default=Path("~/typed-with-source-logs"))

        monkeypatch.delenv("TPD_LFS_LOG_DIR", raising=False)
        value, source = Config.load_field_with_source("log_dir", read_dotfiles=False)
        assert value == (Path.home() / "typed-with-source-logs").resolve()
        assert source == "default"

    def test_reload_resolves_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("LOG_DIR", raising=False)

        class Config(DotEnvConfig):
            log_dir: Path = Field(default=Path("~/typed-reload-logs"))

        assert (
            Config.load(read_dotfiles=False).reload(read_dotfiles=False).log_dir
            == (Path.home() / "typed-reload-logs").resolve()
        )

    def test_resolve_path_false_keeps_raw_default(self) -> None:
        class Config(DotEnvConfig):
            log_dir: Path = Field(default=Path("~/typed-raw-logs"), resolve_path=False)

        assert Config.load_from_dict({}).log_dir == Path("~/typed-raw-logs")

    def test_require_exists_missing_default_raises(self) -> None:
        class Config(DotEnvConfig):
            cert: Path = Field(
                default=Path("/nonexistent/typed-default/cert.pem"), require_exists=True
            )

        with pytest.raises(TypeCoercionError, match="does not exist"):
            Config.load_from_dict({})

    def test_require_exists_existing_default_passes(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            cert: Path = Field(default_factory=lambda: tmp_path, require_exists=True)

        assert Config.load_from_dict({}).cert == tmp_path.resolve()

    def test_optional_default_none_stays_none(self) -> None:
        class Config(DotEnvConfig):
            log_dir: Path | None = Field(default=None)

        assert Config.load_from_dict({}).log_dir is None

    def test_optional_path_default_finalizes(self) -> None:
        class Config(DotEnvConfig):
            log_dir: Path | None = Field(default=Path("~/typed-optional-logs"))

        assert Config.load_from_dict({}).log_dir == (Path.home() / "typed-optional-logs").resolve()

    def test_alias_default_finalizes(self) -> None:
        """A PEP 695 alias to scalar Path finalizes through its target."""

        class Config(DotEnvConfig):
            log_dir: LogDirPath = Field(default=Path("~/typed-alias-logs"))

        assert Config.load_from_dict({}).log_dir == (Path.home() / "typed-alias-logs").resolve()

    def test_optional_alias_default_finalizes(self) -> None:
        class Config(DotEnvConfig):
            log_dir: MaybeLogDirPath = Field(default=Path("~/typed-opt-alias-logs"))

        assert Config.load_from_dict({}).log_dir == (Path.home() / "typed-opt-alias-logs").resolve()

    def test_path_subclass_default_value_finalizes(self) -> None:
        """A Path subclass instance finalizes: the isinstance gate admits it."""

        class StampedPath(Path):
            pass

        class Config(DotEnvConfig):
            log_dir: Path = Field(default=StampedPath("~/typed-subclass-logs"))

        config = Config.load_from_dict({})
        assert config.log_dir == (Path.home() / "typed-subclass-logs").resolve()
        assert isinstance(config.log_dir, Path)

    def test_validate_false_still_finalizes(self) -> None:
        class Config(DotEnvConfig):
            log_dir: Path = Field(default=Path("~/typed-unvalidated-logs"))

        config = Config.load_from_dict({}, validate=False)
        assert config.log_dir == (Path.home() / "typed-unvalidated-logs").resolve()

    def test_validate_false_still_enforces_require_exists(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            cert: Path = Field(default=tmp_path / "missing-cert.pem", require_exists=True)

        with pytest.raises(TypeCoercionError, match="does not exist"):
            Config.load_from_dict({}, validate=False)

    def test_sensitive_missing_default_masks_path_and_detaches_chain(self) -> None:
        secret_path = "/nonexistent/typed-default-secret/cert.pem"

        class Config(DotEnvConfig):
            cert: Path = Field(default=Path(secret_path), require_exists=True, sensitive=True)

        try:
            raise RuntimeError(f"ambient failure containing {secret_path}")
        except RuntimeError:
            with pytest.raises(TypeCoercionError) as exc_info:
                Config.load_from_dict({})

        assert_secret_absent_from_chain(exc_info.value, secret_path)
        assert exc_info.value.value == "**********"
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_sensitive_existence_failure_masks_path_and_detaches_chain(self) -> None:
        secret_path = "/nonexistent/typed-default-secret/permission-denied.pem"
        called = False

        class Config(DotEnvConfig):
            cert: Path = Field(default=Path(secret_path), require_exists=True, sensitive=True)

        def fail_stat(_self: Path) -> NoReturn:
            nonlocal called
            called = True
            raise OSError(f"permission denied for {secret_path}")

        try:
            raise RuntimeError(f"ambient failure containing {secret_path}")
        except RuntimeError:
            with pytest.MonkeyPatch.context() as existence_failure:
                existence_failure.setattr(Path, "stat", fail_stat)
                with pytest.raises(TypeCoercionError, match="could not be verified") as exc_info:
                    Config.load_from_dict({})

        assert called is True
        assert_secret_absent_from_chain(exc_info.value, secret_path, "permission denied")
        assert exc_info.value.value == "**********"
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_non_sensitive_existence_failure_propagates_unchanged(self) -> None:
        called = False

        class Config(DotEnvConfig):
            cert: Path = Field(default=Path("/nonexistent/public-cert.pem"), require_exists=True)

        def fail_stat(_self: Path) -> NoReturn:
            nonlocal called
            called = True
            raise PermissionError("cannot stat /nonexistent/public-cert.pem")

        with pytest.MonkeyPatch.context() as existence_failure:
            existence_failure.setattr(Path, "stat", fail_stat)
            with pytest.raises(PermissionError, match=r"cannot stat /nonexistent/public-cert\.pem"):
                Config.load_from_dict({})

        assert called is True

    def test_sensitive_resolution_failure_masks_warning(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        secret_path = "/nonexistent/typed-default-warning"

        class Config(DotEnvConfig):
            log_dir: Path = Field(default=Path(secret_path), sensitive=True)

        def fail_resolve(_self: Path) -> Path:
            raise OSError(f"could not resolve {secret_path}")

        caplog.set_level(logging.WARNING, logger=LOGGER_NAME)

        # Keep the raising filesystem stub out of pytest's assertion reporting.
        with pytest.MonkeyPatch.context() as path_failure:
            path_failure.setattr(Path, "resolve", fail_resolve)
            config = Config.load_from_dict({})

        assert config.log_dir == Path(secret_path)
        assert secret_path not in caplog.text
        assert "could not resolve" not in caplog.text
        assert "**********" in caplog.text
        assert "OSError" in caplog.text


class TestRequireFile:
    """`require_file` accepts regular files and rejects every other entry."""

    def test_regular_file_loads(self, tmp_path: Path) -> None:
        target = tmp_path / "cert.pem"
        target.write_text("pem", encoding="utf-8")

        class Config(DotEnvConfig):
            cert: Path = Field(require_file=True)

        assert Config.load_from_dict({"CERT": str(target)}).cert == target

    def test_symlink_to_file_resolves_to_its_target(self, tmp_path: Path) -> None:
        target = tmp_path / "cert.pem"
        target.write_text("pem", encoding="utf-8")
        link = tmp_path / "cert-link.pem"
        make_symlink(link, target, directory=False)

        class Config(DotEnvConfig):
            cert: Path = Field(require_file=True)

        assert Config.load_from_dict({"CERT": str(link)}).cert == target.resolve()

    def test_resolve_path_false_keeps_the_linked_path(self, tmp_path: Path) -> None:
        target = tmp_path / "cert.pem"
        target.write_text("pem", encoding="utf-8")
        link = tmp_path / "cert-link.pem"
        make_symlink(link, target, directory=False)

        class Config(DotEnvConfig):
            cert: Path = Field(require_file=True, resolve_path=False)

        assert Config.load_from_dict({"CERT": str(link)}).cert == link

    def test_directory_is_rejected(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            cert: Path = Field(require_file=True)

        with pytest.raises(TypeCoercionError, match="is not a file"):
            Config.load_from_dict({"CERT": str(tmp_path)})

    def test_missing_path_is_rejected(self) -> None:
        class Config(DotEnvConfig):
            cert: Path = Field(require_file=True)

        with pytest.raises(TypeCoercionError, match="does not exist"):
            Config.load_from_dict({"CERT": "/nonexistent/required/cert.pem"})

    def test_broken_symlink_is_rejected(self, tmp_path: Path) -> None:
        link = tmp_path / "dangling.pem"
        make_symlink(link, tmp_path / "missing.pem", directory=False)

        class Config(DotEnvConfig):
            cert: Path = Field(require_file=True)

        with pytest.raises(TypeCoercionError, match="does not exist"):
            Config.load_from_dict({"CERT": str(link)})

    def test_special_file_is_rejected(self, tmp_path: Path) -> None:
        if not hasattr(os, "mkfifo"):
            pytest.skip("mkfifo is unavailable on this platform")
        fifo = tmp_path / "pipe"
        os.mkfifo(fifo)

        class Config(DotEnvConfig):
            cert: Path = Field(require_file=True)

        with pytest.raises(TypeCoercionError, match="is not a file"):
            Config.load_from_dict({"CERT": str(fifo)})

    def test_require_exists_may_accompany_a_kind_flag(self, tmp_path: Path) -> None:
        target = tmp_path / "cert.pem"
        target.write_text("pem", encoding="utf-8")

        class Config(DotEnvConfig):
            cert: Path = Field(require_file=True, require_exists=True)

        assert Config.load_from_dict({"CERT": str(target)}).cert == target

    def test_optional_path_may_stay_none(self) -> None:
        class Config(DotEnvConfig):
            cert: Path | None = Field(default=None, require_file=True)

        assert Config.load_from_dict({}).cert is None

    def test_environment_load_checks_the_file(self, tmp_path: Path, monkeypatch) -> None:
        target = tmp_path / "env-cert.pem"
        target.write_text("pem", encoding="utf-8")

        class Config(DotEnvConfig):
            env_prefix = "RF_ENV_"
            cert: Path = Field(require_file=True)

        monkeypatch.setenv("RF_ENV_CERT", str(target))
        config = Config.load(read_dotfiles=False)
        assert config.cert == target

        monkeypatch.setenv("RF_ENV_CERT", str(tmp_path))
        with pytest.raises(TypeCoercionError, match="is not a file"):
            config.reload()

    def test_reload_keeps_the_previous_value_when_the_check_fails(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        target = tmp_path / "reload-cert.pem"
        target.write_text("pem", encoding="utf-8")

        class Config(DotEnvConfig):
            env_prefix = "RF_RELOAD_"
            cert: Path = Field(require_file=True)

        monkeypatch.setenv("RF_RELOAD_CERT", str(target))
        config = Config.load(read_dotfiles=False)

        monkeypatch.setenv("RF_RELOAD_CERT", str(tmp_path))
        with pytest.raises(TypeCoercionError):
            config.reload()

        assert config.cert == target

    def test_override_is_checked(self, tmp_path: Path) -> None:
        target = tmp_path / "override-cert.pem"
        target.write_text("pem", encoding="utf-8")

        class Config(DotEnvConfig):
            env_prefix = "RF_OVERRIDE_"
            cert: Path = Field(default=target, require_file=True)

        config = Config.load_from_dict({})
        assert config.with_overrides(cert=target).cert == target
        with pytest.raises(TypeCoercionError, match="is not a file"):
            config.with_overrides(cert=tmp_path)

    def test_load_field_checks_the_file(self, tmp_path: Path, monkeypatch) -> None:
        target = tmp_path / "field-cert.pem"
        target.write_text("pem", encoding="utf-8")

        class Config(DotEnvConfig):
            env_prefix = "RF_FIELD_"
            cert: Path = Field(require_file=True)

        monkeypatch.setenv("RF_FIELD_CERT", str(target))
        assert Config.load_field("cert", read_dotfiles=False) == target

    def test_collection_elements_are_checked(self, tmp_path: Path) -> None:
        target = tmp_path / "in-list.pem"
        target.write_text("pem", encoding="utf-8")

        class Config(DotEnvConfig):
            certs: list[Path] = Field(default_factory=list, require_file=True)

        config = Config.load_from_dict({"CERTS": str(target)})
        assert config.certs == [target]

        with pytest.raises(TypeCoercionError, match="is not a file"):
            Config.load_from_dict({"CERTS": str(tmp_path)})

    def test_typed_default_is_checked_even_without_validation(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            cert: Path = Field(default=tmp_path, require_file=True)

        with pytest.raises(TypeCoercionError, match="is not a file"):
            Config.load_from_dict({}, validate=False)

    def test_sensitive_failure_masks_the_path_and_detaches_the_chain(self, tmp_path: Path) -> None:
        secret_path = str(tmp_path / "secret-dir")

        class Config(DotEnvConfig):
            cert: Path = Field(require_file=True, sensitive=True)

        try:
            raise RuntimeError(f"ambient failure containing {secret_path}")
        except RuntimeError:
            with pytest.raises(
                TypeCoercionError, match="value was redacted because the field is sensitive"
            ) as exc_info:
                Config.load_from_dict({"CERT": secret_path})

        assert_secret_absent_from_chain(exc_info.value, secret_path)
        assert exc_info.value.value == "**********"
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_non_sensitive_kind_check_failure_propagates_unchanged(self, tmp_path: Path) -> None:
        called = False

        class Config(DotEnvConfig):
            cert: Path = Field(require_file=True)

        def fail_stat(_self: Path) -> NoReturn:
            nonlocal called
            called = True
            raise PermissionError(f"cannot stat {tmp_path}")

        with pytest.MonkeyPatch.context() as kind_failure:
            kind_failure.setattr(Path, "stat", fail_stat)
            with pytest.raises(PermissionError, match="cannot stat"):
                Config.load_from_dict({"CERT": str(tmp_path)})

        assert called is True

    def test_typed_before_hook_result_is_checked(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            cert: Path = Field(require_file=True)

            @field_validator("cert", mode="before")
            def parse(self, value: str, ctx: ValidatorContext) -> Path:
                return tmp_path

        with pytest.raises(TypeCoercionError, match="is not a file"):
            Config.load_from_dict({"CERT": "ignored"})

    def test_typed_before_hook_collection_is_checked(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            certs: list[Path] = Field(require_file=True)

            @field_validator("certs", mode="before")
            def parse(self, value: str, ctx: ValidatorContext) -> list[Path]:
                return [tmp_path]

        with pytest.raises(TypeCoercionError, match="is not a file"):
            Config.load_from_dict({"CERTS": "ignored"})

    def test_direct_sensitive_failure_detaches_an_ambient_exception(self, tmp_path: Path) -> None:
        secret_path = str(tmp_path / "secret-dir")
        Path(secret_path).mkdir()
        options = Field(require_file=True, sensitive=True)

        try:
            raise RuntimeError(f"ambient failure containing {secret_path}")
        except RuntimeError:
            with pytest.raises(TypeCoercionError) as exc_info:
                coerce_value("cert", secret_path, Path, "CERT", options)

        assert_secret_absent_from_chain(exc_info.value, secret_path)
        assert exc_info.value.value == "**********"
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    @pytest.mark.parametrize(
        ("field_type", "raw_value"),
        [
            pytest.param(list[Path], "{path}", id="list"),
            pytest.param(set[Path], "{path}", id="set"),
            pytest.param(tuple[Path, ...], "{path}", id="tuple"),
            pytest.param(dict[str, Path], "key={path}", id="dict-value"),
            pytest.param(dict[Path, str], "{path}=value", id="dict-key"),
        ],
    )
    def test_direct_sensitive_collection_failure_masks_the_path_and_detaches_the_chain(
        self, tmp_path: Path, field_type: Any, raw_value: str
    ) -> None:
        secret_path = str(tmp_path / "secret-dir")
        Path(secret_path).mkdir()
        options = Field(require_file=True, sensitive=True)

        try:
            raise RuntimeError(f"ambient failure containing {secret_path}")
        except RuntimeError:
            with pytest.raises(TypeCoercionError) as exc_info:
                coerce_value(
                    "certs",
                    raw_value.format(path=secret_path),
                    field_type,
                    "CERTS",
                    options,
                )

        assert_secret_absent_from_chain(exc_info.value, secret_path)
        assert exc_info.value.value == "**********"
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    @pytest.mark.parametrize(
        ("field_type", "raw_value"),
        [
            pytest.param(dict[Path, SecretStr], "{path}=secret", id="path-key"),
            pytest.param(dict[SecretStr, Path], "secret={path}", id="path-value"),
        ],
    )
    def test_sensitive_sibling_masks_a_collection_path_failure(
        self, tmp_path: Path, field_type: Any, raw_value: str
    ) -> None:
        secret_path = str(tmp_path / "secret-dir")
        Path(secret_path).mkdir()

        config_cls = type(
            "Config",
            (DotEnvConfig,),
            {"__annotations__": {"certs": field_type}, "certs": Field(require_file=True)},
        )

        try:
            raise RuntimeError(f"ambient failure containing {secret_path}")
        except RuntimeError:
            with pytest.raises(TypeCoercionError) as exc_info:
                config_cls.load_from_dict({"CERTS": raw_value.format(path=secret_path)})

        assert_secret_absent_from_chain(exc_info.value, secret_path)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_sensitive_sibling_masks_a_path_filesystem_error(self, tmp_path: Path) -> None:
        secret_path = tmp_path / "secret-dir"
        secret_path.mkdir()
        called = False
        config_cls = type(
            "Config",
            (DotEnvConfig,),
            {
                "__annotations__": {"pair": tuple[Path, SecretStr]},
                "pair": Field(require_file=True),
            },
        )

        def fail_stat(_self: Path) -> NoReturn:
            nonlocal called
            called = True
            raise PermissionError(f"cannot stat {secret_path}")

        try:
            raise RuntimeError(f"ambient failure containing {secret_path}")
        except RuntimeError:
            with pytest.MonkeyPatch.context() as path_failure:
                path_failure.setattr(Path, "stat", fail_stat)
                with pytest.raises(TypeCoercionError, match="could not be verified") as exc_info:
                    config_cls.load_from_dict({"PAIR": f"{secret_path},secret"})

        assert called is True
        assert_secret_absent_from_chain(exc_info.value, str(secret_path), "cannot stat")
        assert exc_info.value.value == "**********"
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_sensitive_sibling_masks_a_path_resolution_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        secret_path = tmp_path / "secret-dir"

        class Config(DotEnvConfig):
            pair: tuple[Path, SecretStr] = Field()

        def fail_resolve(_self: Path) -> Path:
            raise OSError(f"cannot resolve {secret_path}")

        caplog.set_level(logging.WARNING, logger=LOGGER_NAME)
        with pytest.MonkeyPatch.context() as path_failure:
            path_failure.setattr(Path, "resolve", fail_resolve)
            config = Config.load_from_dict({"PAIR": f"{secret_path},secret"})

        assert config.pair[0] == secret_path
        assert str(secret_path) not in caplog.text
        assert "cannot resolve" not in caplog.text
        assert "**********" in caplog.text

    def test_direct_nested_sensitive_sibling_detaches_the_outer_collection_error(
        self, tmp_path: Path
    ) -> None:
        secret_path = str(tmp_path / "secret-dir")
        Path(secret_path).mkdir()

        try:
            raise RuntimeError(f"ambient failure containing {secret_path}")
        except RuntimeError:
            with pytest.raises(TypeCoercionError) as exc_info:
                coerce_value(
                    "certs",
                    f"{secret_path}=secret",
                    list[dict[Path, SecretStr]],
                    "CERTS",
                    Field(require_file=True),
                )

        assert_secret_absent_from_chain(exc_info.value, secret_path)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None


class TestRequireDir:
    """`require_dir` accepts directories and rejects every other entry."""

    def test_directory_loads(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            data_dir: Path = Field(require_dir=True)

        assert Config.load_from_dict({"DATA_DIR": str(tmp_path)}).data_dir == tmp_path

    def test_symlink_to_directory_resolves_to_its_target(self, tmp_path: Path) -> None:
        target = tmp_path / "target-dir"
        target.mkdir()
        link = tmp_path / "linked-dir"
        make_symlink(link, target, directory=True)

        class Config(DotEnvConfig):
            data_dir: Path = Field(require_dir=True)

        assert Config.load_from_dict({"DATA_DIR": str(link)}).data_dir == target.resolve()

    def test_file_is_rejected(self, tmp_path: Path) -> None:
        target = tmp_path / "not-a-dir.txt"
        target.write_text("content", encoding="utf-8")

        class Config(DotEnvConfig):
            data_dir: Path = Field(require_dir=True)

        with pytest.raises(TypeCoercionError, match="is not a directory"):
            Config.load_from_dict({"DATA_DIR": str(target)})

    def test_missing_path_is_rejected(self) -> None:
        class Config(DotEnvConfig):
            data_dir: Path = Field(require_dir=True)

        with pytest.raises(TypeCoercionError, match="does not exist"):
            Config.load_from_dict({"DATA_DIR": "/nonexistent/required/dir"})

    def test_broken_symlink_is_rejected(self, tmp_path: Path) -> None:
        link = tmp_path / "dangling-dir"
        make_symlink(link, tmp_path / "missing-dir", directory=True)

        class Config(DotEnvConfig):
            data_dir: Path = Field(require_dir=True)

        with pytest.raises(TypeCoercionError, match="does not exist"):
            Config.load_from_dict({"DATA_DIR": str(link)})

    def test_resolve_path_false_keeps_the_relative_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "data").mkdir()
        monkeypatch.chdir(tmp_path)

        class Config(DotEnvConfig):
            data_dir: Path = Field(require_dir=True, resolve_path=False)

        config = Config.load_from_dict({"DATA_DIR": "data"})
        assert config.data_dir == Path("data")

    def test_typed_default_is_checked_even_without_validation(self, tmp_path: Path) -> None:
        target = tmp_path / "default-file.txt"
        target.write_text("content", encoding="utf-8")

        class Config(DotEnvConfig):
            data_dir: Path = Field(default=target, require_dir=True)

        with pytest.raises(TypeCoercionError, match="is not a directory"):
            Config.load_from_dict({}, validate=False)

    def test_sensitive_failure_masks_the_path_and_detaches_the_chain(self, tmp_path: Path) -> None:
        secret_file = tmp_path / "secret-file.txt"
        secret_file.write_text("content", encoding="utf-8")
        secret_path = str(secret_file)

        class Config(DotEnvConfig):
            data_dir: Path = Field(require_dir=True, sensitive=True)

        try:
            raise RuntimeError(f"ambient failure containing {secret_path}")
        except RuntimeError:
            with pytest.raises(
                TypeCoercionError, match="value was redacted because the field is sensitive"
            ) as exc_info:
                Config.load_from_dict({"DATA_DIR": secret_path})

        assert_secret_absent_from_chain(exc_info.value, secret_path)
        assert exc_info.value.value == "**********"
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_sensitive_kind_check_failure_is_masked_and_detached(self, tmp_path: Path) -> None:
        secret_dir = tmp_path / "unreadable-dir"
        secret_dir.mkdir()
        secret_path = str(secret_dir)
        called = False

        class Config(DotEnvConfig):
            data_dir: Path = Field(default=secret_dir, require_dir=True, sensitive=True)

        def fail_stat(_self: Path) -> NoReturn:
            nonlocal called
            called = True
            raise PermissionError(f"cannot stat {secret_path}")

        try:
            raise RuntimeError(f"ambient failure containing {secret_path}")
        except RuntimeError:
            with pytest.MonkeyPatch.context() as kind_failure:
                kind_failure.setattr(Path, "stat", fail_stat)
                with pytest.raises(TypeCoercionError, match="could not be verified") as direct_exc:
                    coerce_value(
                        "data_dir",
                        secret_path,
                        Path,
                        "DATA_DIR",
                        Field(require_dir=True, sensitive=True),
                    )
                with pytest.raises(TypeCoercionError, match="could not be verified") as default_exc:
                    Config.load_from_dict({})
                with pytest.raises(
                    TypeCoercionError, match="value was redacted because the field is sensitive"
                ) as load_exc:
                    Config.load_from_dict({"DATA_DIR": secret_path})

        assert called is True
        for exc in (direct_exc.value, default_exc.value, load_exc.value):
            assert_secret_absent_from_chain(exc, secret_path, "cannot stat")
            assert exc.value == "**********"
            assert exc.__cause__ is None
            assert exc.__context__ is None


class TestRealFilesystemPathProbing:
    """Real filesystem probe semantics for single-`Path.stat()` checks."""

    @pytest.mark.parametrize(
        ("require_exists", "require_file", "require_dir"),
        [
            pytest.param(True, False, False, id="require_exists"),
            pytest.param(False, True, False, id="require_file"),
            pytest.param(False, False, True, id="require_dir"),
        ],
    )
    def test_unsearchable_directory_propagates_permission_error_for_non_sensitive(
        self,
        tmp_path: Path,
        require_exists: bool,
        require_file: bool,
        require_dir: bool,
    ) -> None:
        if sys.platform == "win32" or os.geteuid() == 0:
            pytest.skip("POSIX non-root directory permissions required")

        locked = tmp_path / "locked"
        locked.mkdir()
        child = locked / "target"
        child.write_text("data", encoding="utf-8")

        class Config(DotEnvConfig):
            target: Path = Field(
                require_exists=require_exists,
                require_file=require_file,
                require_dir=require_dir,
            )

        locked.chmod(0o000)
        try:
            with pytest.raises(PermissionError):
                coerce_value(
                    "target",
                    str(child),
                    Path,
                    "TARGET",
                    Field(
                        require_exists=require_exists,
                        require_file=require_file,
                        require_dir=require_dir,
                    ),
                )
            with pytest.raises(PermissionError):
                Config.load_from_dict({"TARGET": str(child)})
        finally:
            locked.chmod(0o700)

    @pytest.mark.parametrize(
        ("require_exists", "require_file", "require_dir"),
        [
            pytest.param(True, False, False, id="require_exists"),
            pytest.param(False, True, False, id="require_file"),
            pytest.param(False, False, True, id="require_dir"),
        ],
    )
    def test_unsearchable_directory_masks_and_detaches_for_sensitive(
        self,
        tmp_path: Path,
        require_exists: bool,
        require_file: bool,
        require_dir: bool,
    ) -> None:
        if sys.platform == "win32" or os.geteuid() == 0:
            pytest.skip("POSIX non-root directory permissions required")

        locked = tmp_path / "locked"
        locked.mkdir()
        child = locked / "secret-target"
        child.write_text("data", encoding="utf-8")
        secret_path = str(child)
        ambient_secret = "ambient-permission-secret"

        class Config(DotEnvConfig):
            target: Path = Field(
                default=child,
                sensitive=True,
                require_exists=require_exists,
                require_file=require_file,
                require_dir=require_dir,
            )

        class SiblingConfig(DotEnvConfig):
            pair: tuple[Path, SecretStr] = Field(
                require_exists=require_exists,
                require_file=require_file,
                require_dir=require_dir,
            )

        locked.chmod(0o000)
        try:
            try:
                raise RuntimeError(f"ambient failure containing {ambient_secret}")
            except RuntimeError:
                with pytest.raises(TypeCoercionError, match="could not be verified") as direct_exc:
                    coerce_value(
                        "target",
                        secret_path,
                        Path,
                        "TARGET",
                        Field(
                            sensitive=True,
                            require_exists=require_exists,
                            require_file=require_file,
                            require_dir=require_dir,
                        ),
                    )
                with pytest.raises(TypeCoercionError, match="could not be verified") as default_exc:
                    Config.load_from_dict({})
                with pytest.raises(TypeCoercionError, match="could not be verified") as sibling_exc:
                    SiblingConfig.load_from_dict({"PAIR": f"{secret_path},sibling-token"})
                with pytest.raises(
                    TypeCoercionError, match="value was redacted because the field is sensitive"
                ) as env_exc:
                    Config.load_from_dict({"TARGET": secret_path})
        finally:
            locked.chmod(0o700)

        for exc in (direct_exc.value, default_exc.value, sibling_exc.value, env_exc.value):
            assert "does not exist" not in str(exc)
            assert_secret_absent_from_chain(exc, secret_path, ambient_secret, "sibling-token")
            assert exc.value == "**********"
            assert exc.__cause__ is None
            assert exc.__context__ is None

    def test_file_as_directory_prefix_reports_does_not_exist(self, tmp_path: Path) -> None:
        regular = tmp_path / "regular.txt"
        regular.write_text("content", encoding="utf-8")
        impossible_child = regular / "child"

        class Config(DotEnvConfig):
            target: Path = Field(require_exists=True)

        with pytest.raises(TypeCoercionError, match="does not exist"):
            Config.load_from_dict({"TARGET": str(impossible_child)})

    @pytest.mark.parametrize("resolve_path", [False, True], ids=["raw", "resolved"])
    def test_symlink_loop_reports_does_not_exist(self, tmp_path: Path, resolve_path: bool) -> None:
        link_a = tmp_path / "loop_a"
        link_b = tmp_path / "loop_b"
        make_symlink(link_a, link_b, directory=False)
        make_symlink(link_b, link_a, directory=False)

        class Config(DotEnvConfig):
            target: Path = Field(require_exists=True, resolve_path=resolve_path)

        with pytest.raises(TypeCoercionError, match="does not exist"):
            Config.load_from_dict({"TARGET": str(link_a)})

    def test_embedded_nul_reports_does_not_exist(self) -> None:
        class Config(DotEnvConfig):
            target: Path = Field(resolve_path=False, require_exists=True)

        with pytest.raises(TypeCoercionError, match="does not exist"):
            Config.load_from_dict({"TARGET": "bad\x00path"})


class TestEnvDirRebasing:
    """`resolve_relative_to="env_dir"` anchors relative paths to the load's env_dir."""

    def test_a_dotfile_value_anchors_to_the_env_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("EDR_DATA_DIR=var/data\n")

        class Config(DotEnvConfig):
            env_prefix = "EDR_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        config = Config.load(env_dir=tmp_path, read_environ=False)

        assert config.data_dir == (tmp_path / "var/data").resolve()

    def test_a_process_value_anchors_without_reading_dotfiles(self, tmp_path: Path) -> None:
        unread_dir = tmp_path / "not-created"

        class Config(DotEnvConfig):
            env_prefix = "EDR_NODOT_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        with pytest.MonkeyPatch.context() as env:
            env.setenv("EDR_NODOT_DATA_DIR", "var/data")
            # A dotfile-free load never probes env_dir, so it may not exist,
            # yet it still anchors the relative value there.
            config = Config.load(env_dir=unread_dir, read_dotfiles=False, read_environ=True)

        assert config.data_dir == (unread_dir / "var/data").resolve()

    def test_a_nested_section_inherits_the_anchor(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("EDR_N_SEC_DATA_DIR=var/data\n")

        class Storage(DotEnvConfig):
            env_prefix = "EDR_N_SEC_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        class Config(DotEnvConfig):
            env_prefix = "EDR_N_"
            storage: Storage = Field(default_factory=Storage)

        config = Config.load(env_dir=tmp_path, read_environ=False)

        assert config.storage.data_dir == (tmp_path / "var/data").resolve()

    def test_a_collection_anchors_every_element(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("EDR_LIST_DIRS=var/data,var/cache\n")

        class Config(DotEnvConfig):
            env_prefix = "EDR_LIST_"
            dirs: list[Path] = Field(default_factory=list, resolve_relative_to="env_dir")

        config = Config.load(env_dir=tmp_path, read_environ=False)

        assert config.dirs == [
            (tmp_path / "var/data").resolve(),
            (tmp_path / "var/cache").resolve(),
        ]

    def test_a_typed_before_hook_collection_inherits_the_anchor(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("EDR_HOOK_DIRS=ignored\n")

        class Config(DotEnvConfig):
            env_prefix = "EDR_HOOK_"
            dirs: list[Path] = Field(default_factory=list, resolve_relative_to="env_dir")

            @field_validator("dirs", mode="before")
            def parse(self, value: str, ctx: ValidatorContext) -> list[Path]:
                return [Path("var/hooked")]

        config = Config.load(env_dir=tmp_path, read_environ=False)

        assert config.dirs == [(tmp_path / "var/hooked").resolve()]

    def test_reload_reanchors_to_the_new_env_dir(self, tmp_path: Path) -> None:
        first = tmp_path / "first"
        second = tmp_path / "second"
        first.mkdir()
        second.mkdir()
        (first / ".env").write_text("EDR_RELOAD_DATA_DIR=var/data\n")
        (second / ".env").write_text("EDR_RELOAD_DATA_DIR=var/data\n")

        class Config(DotEnvConfig):
            env_prefix = "EDR_RELOAD_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        config = Config.load(env_dir=first, read_environ=False)
        assert config.data_dir == (first / "var/data").resolve()

        config.reload(env_dir=second)

        assert config.data_dir == (second / "var/data").resolve()

    def test_a_typed_override_anchors_to_the_recorded_env_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("EDR_OVR_DATA_DIR=var/data\n")

        class Config(DotEnvConfig):
            env_prefix = "EDR_OVR_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        config = Config.load(env_dir=tmp_path, read_environ=False)

        assert (
            config.with_overrides(data_dir=Path("var/override")).data_dir
            == (tmp_path / "var/override").resolve()
        )

    def test_a_string_override_anchors_to_the_recorded_env_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("EDR_SOVR_DATA_DIR=var/data\n")

        class Config(DotEnvConfig):
            env_prefix = "EDR_SOVR_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        config = Config.load(env_dir=tmp_path, read_environ=False)

        assert (
            config.with_overrides(data_dir="var/override").data_dir
            == (tmp_path / "var/override").resolve()
        )

    def test_a_nested_override_anchors_to_the_recorded_env_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("EDR_NOVR_SEC_DATA_DIR=var/data\n")

        class Storage(DotEnvConfig):
            env_prefix = "EDR_NOVR_SEC_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        class Config(DotEnvConfig):
            env_prefix = "EDR_NOVR_"
            storage: Storage = Field(default_factory=Storage)

        config = Config.load(env_dir=tmp_path, read_environ=False)

        copy = config.with_overrides({"storage": {"data_dir": Path("var/override")}})

        assert copy.storage.data_dir == (tmp_path / "var/override").resolve()

    def test_a_nested_section_override_called_directly_keeps_the_root_anchor(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".env").write_text("EDR_DIRECT_SEC_DATA_DIR=var/base\n")

        class Storage(DotEnvConfig):
            env_prefix = "EDR_DIRECT_SEC_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        class Config(DotEnvConfig):
            env_prefix = "EDR_DIRECT_"
            storage: Storage = Field(default_factory=Storage)

        config = Config.load(env_dir=tmp_path, read_environ=False)

        copy = config.storage.with_overrides(data_dir=Path("var/override"))

        assert copy.data_dir == (tmp_path / "var/override").resolve()

    @pytest.mark.parametrize(
        "override_value",
        [pytest.param(Path("var/override"), id="typed"), pytest.param("var/override", id="str")],
    )
    def test_a_layered_load_override_anchors_to_the_env_dir(
        self, tmp_path: Path, override_value: object
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "EDR_LOAD_OVR_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        config = Config.load(
            env_dir=tmp_path,
            read_dotfiles=False,
            read_environ=False,
            overrides={"data_dir": override_value},
        )

        assert config.data_dir == (tmp_path / "var/override").resolve()

    def test_an_activated_optional_section_anchors_to_the_recorded_env_dir(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".env").write_text("EDR_ACT_ROOT_NAME=root\n")

        class Audit(DotEnvConfig):
            env_prefix = "EDR_ACT_AUDIT_"
            log_dir: Path = Field(default=Path("var/audit"), resolve_relative_to="env_dir")

        class Config(DotEnvConfig):
            env_prefix = "EDR_ACT_ROOT_"
            name: str = Field(default="root")
            audit: Audit | None = Field(default=None)

        config = Config.load(env_dir=tmp_path, read_environ=False)
        assert config.audit is None

        copy = config.with_overrides({"audit": {}})

        assert copy.audit is not None
        assert copy.audit.log_dir == (tmp_path / "var/audit").resolve()

    def test_load_field_anchors_to_the_resolved_env_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("EDR_FIELD_DATA_DIR=var/data\n")

        class Config(DotEnvConfig):
            env_prefix = "EDR_FIELD_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        value = Config.load_field("data_dir", env_dir=tmp_path, read_environ=False)
        from_source, source = Config.load_field_with_source(
            "data_dir", env_dir=tmp_path, read_environ=False
        )

        assert value == (tmp_path / "var/data").resolve()
        assert from_source == value
        assert source == "dotenv"

    def test_load_field_ignores_a_supplied_layer_base_dir(self, tmp_path: Path) -> None:
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()

        class Config(DotEnvConfig):
            env_prefix = "EDR_LAYER_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        layer = DotenvLayer(values={"EDR_LAYER_DATA_DIR": "var/data"}, base_dir=elsewhere, files=())

        value = Config.load_field(
            "data_dir",
            env_dir=tmp_path,
            dotenv_layer=layer,
            read_environ=False,
        )
        from_source, _source = Config.load_field_with_source(
            "data_dir",
            env_dir=tmp_path,
            dotenv_layer=layer,
            read_environ=False,
        )

        assert value == (tmp_path / "var/data").resolve()
        assert from_source == value

    def test_a_dict_load_keeps_the_working_directory_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)

        class Config(DotEnvConfig):
            env_prefix = "EDR_DICT_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        config = Config.load_from_dict({"EDR_DICT_DATA_DIR": "var/data"})

        assert config.data_dir == (tmp_path / "var/data").resolve()

    def test_a_dict_derived_override_keeps_the_working_directory_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)

        class Config(DotEnvConfig):
            env_prefix = "EDR_DICT_OVR_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        config = Config.load_from_dict({"EDR_DICT_OVR_DATA_DIR": "var/base"})

        assert (
            config.with_overrides(data_dir=Path("var/override")).data_dir
            == (tmp_path / "var/override").resolve()
        )

    def test_a_tilde_path_ignores_the_env_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("EDR_TILDE_DATA_DIR=~/edr-logs\n")

        class Config(DotEnvConfig):
            env_prefix = "EDR_TILDE_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        config = Config.load(env_dir=tmp_path, read_environ=False)

        assert config.data_dir == (Path.home() / "edr-logs").resolve()

    def test_an_absolute_path_ignores_the_env_dir(self, tmp_path: Path) -> None:
        absolute = tmp_path / "absolute/data"

        class Config(DotEnvConfig):
            env_prefix = "EDR_ABS_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        with pytest.MonkeyPatch.context() as env:
            env.setenv("EDR_ABS_DATA_DIR", str(absolute))
            config = Config.load(env_dir=tmp_path, read_dotfiles=False)

        assert config.data_dir == absolute.resolve()

    def test_a_typed_default_anchors_to_the_env_dir(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "EDR_DEF_"
            data_dir: Path = Field(default=Path("var/default"), resolve_relative_to="env_dir")

        config = Config.load(env_dir=tmp_path, read_dotfiles=False)

        assert config.data_dir == (tmp_path / "var/default").resolve()

    def test_a_string_default_anchors_to_the_env_dir(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "EDR_SDEF_"
            data_dir: Path = Field(default="var/string-default", resolve_relative_to="env_dir")

        config = Config.load(env_dir=tmp_path, read_dotfiles=False)

        assert config.data_dir == (tmp_path / "var/string-default").resolve()

    def test_a_factory_default_anchors_to_the_env_dir(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "EDR_FDEF_"
            data_dir: Path = Field(
                default_factory=lambda: Path("var/factory-default"),
                resolve_relative_to="env_dir",
            )

        config = Config.load(env_dir=tmp_path, read_dotfiles=False)

        assert config.data_dir == (tmp_path / "var/factory-default").resolve()

    @pytest.mark.parametrize("error_type", [OSError, RuntimeError])
    def test_a_failed_resolution_warns_and_keeps_the_anchored_path(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, error_type: type[Exception]
    ) -> None:
        (tmp_path / ".env").write_text("EDR_FAIL_DATA_DIR=var/data\n")

        class Config(DotEnvConfig):
            env_prefix = "EDR_FAIL_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        def fail_resolve(_self: Path) -> Path:
            raise error_type("resolution refused")

        caplog.set_level(logging.WARNING, logger=LOGGER_NAME)

        with pytest.MonkeyPatch.context() as path_failure:
            path_failure.setattr(Path, "resolve", fail_resolve)
            config = Config.load(env_dir=tmp_path, read_environ=False)

        assert config.data_dir == tmp_path / "var/data"
        assert "resolution refused" in caplog.text

    @pytest.mark.parametrize("error_type", [OSError, RuntimeError])
    def test_a_failed_tilde_expansion_warns_and_still_anchors(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, error_type: type[Exception]
    ) -> None:
        (tmp_path / ".env").write_text("EDR_EXPAND_DATA_DIR=~/data\n")
        expected = (tmp_path / "~/data").resolve()

        class Config(DotEnvConfig):
            env_prefix = "EDR_EXPAND_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        def fail_expanduser(_self: Path) -> Path:
            raise error_type("expansion refused")

        caplog.set_level(logging.WARNING, logger=LOGGER_NAME)

        with pytest.MonkeyPatch.context() as path_failure:
            path_failure.setattr(Path, "expanduser", fail_expanduser)
            config = Config.load(env_dir=tmp_path, read_environ=False)

        assert config.data_dir == expected
        assert "expansion refused" in caplog.text

    def test_a_failed_resolution_masks_a_sensitive_path(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        secret_dir = tmp_path / "secret-vault"
        (tmp_path / ".env").write_text("EDR_SECRET_DATA_DIR=secret-vault/data\n")

        class Config(DotEnvConfig):
            env_prefix = "EDR_SECRET_"
            data_dir: Path = Field(resolve_relative_to="env_dir", sensitive=True)

        def fail_resolve(_self: Path) -> Path:
            raise OSError(f"resolution refused for {secret_dir}")

        caplog.set_level(logging.WARNING, logger=LOGGER_NAME)

        with pytest.MonkeyPatch.context() as path_failure:
            path_failure.setattr(Path, "resolve", fail_resolve)
            config = Config.load(env_dir=tmp_path, read_environ=False)

        assert config.data_dir == tmp_path / "secret-vault/data"
        assert str(secret_dir) not in caplog.text
        assert str(tmp_path) not in caplog.text
        assert "resolution refused for" not in caplog.text
        assert "OSError" in caplog.text
        assert "**********" in caplog.text

    def test_the_anchor_decides_where_a_required_path_is_checked(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("EDR_CHECK_DATA_DIR=var/present\n")
        (tmp_path / "var/present").mkdir(parents=True)

        class Config(DotEnvConfig):
            env_prefix = "EDR_CHECK_"
            data_dir: Path = Field(require_dir=True, resolve_relative_to="env_dir")

        config = Config.load(env_dir=tmp_path, read_environ=False)

        assert config.data_dir == (tmp_path / "var/present").resolve()

        (tmp_path / ".env").write_text("EDR_CHECK_DATA_DIR=var/missing\n")
        with pytest.raises(TypeCoercionError, match="does not exist"):
            config.reload()


class _AssembledStorage(DotEnvConfig):
    """Nested section whose Path fields anchor to the load's `env_dir`."""

    env_prefix = "ASM_STORAGE_"
    data_dir: Path = Field(require_dir=True, resolve_relative_to="env_dir")
    mounts: list[Path] = Field(
        default_factory=list, require_dir=True, resolve_relative_to="env_dir"
    )
    certificate: Path = Field(require_file=True, resolve_relative_to="env_dir")
    loaded_env: str = Field(default="")

    def post_load(self) -> None:
        self.loaded_env = self.loaded_with().env


class _AssembledApp(DotEnvConfig):
    """Root config combining Path options, `SecretStr`, and a load-aware hook."""

    env_prefix = "ASM_"
    api_token: SecretStr = Field()
    webhook_secret: SecretStr = Field()
    audit_log: Path = Field(require_file=True)
    storage: _AssembledStorage = Field(default_factory=_AssembledStorage)
    workers: int = Field(default=1)

    def post_load(self) -> None:
        self.workers = 4 if self.loaded_with().env == "prod" else 1


def _write_assembled_tree(root: Path, *, mounts: tuple[str, ...] = ("var/a", "var/b")) -> None:
    """Create the dotfile, directories, and files the assembled config requires."""
    (root / "var/data").mkdir(parents=True, exist_ok=True)
    for mount in mounts:
        (root / mount).mkdir(parents=True, exist_ok=True)
    (root / "certs").mkdir(exist_ok=True)
    (root / "certs/service.pem").write_text("pem", encoding="utf-8")
    (root / "audit").mkdir(exist_ok=True)
    (root / "audit/audit.log").write_text("line", encoding="utf-8")
    (root / ".env").write_text(
        "\n".join(
            [
                "ASM_API_TOKEN=s3cr3t-token",
                # A whitespace-only secret stays preserved: truthy and blank.
                'ASM_WEBHOOK_SECRET="   "',
                f"ASM_AUDIT_LOG={root / 'audit/audit.log'}",
                "ASM_STORAGE_DATA_DIR=var/data",
                f"ASM_STORAGE_MOUNTS={','.join(mounts)}",
                "ASM_STORAGE_CERTIFICATE=certs/service.pem",
            ]
        )
        + "\n",
        encoding="utf-8",
    )


class TestAssembledPathSecretStrPostLoad:
    """Path options, SecretStr truthiness, and post_load() work as one system.

    One config is loaded through the real entry points: a nested section whose
    `Path` fields are anchored to the load's `env_dir` and checked for their
    kind, a required file checked in the working directory, `SecretStr`
    truthiness and blankness, and a `post_load()` hook that reads
    `loaded_with()`. The loaded instance then goes through `reload()`,
    `with_overrides()`, `describe()`, and `generate_env_example()`.
    """

    def test_a_real_load_assembles_every_feature(self, tmp_path: Path) -> None:
        _write_assembled_tree(tmp_path)

        config = _AssembledApp.load(env="prod", env_dir=tmp_path, read_environ=False)

        assert config.api_token.get_secret_value() == "s3cr3t-token"
        assert bool(config.api_token) is True
        assert config.api_token.is_blank() is False
        assert config.webhook_secret.get_secret_value() == "   "
        assert bool(config.webhook_secret) is True
        assert config.webhook_secret.is_blank() is True

        assert config.audit_log == (tmp_path / "audit/audit.log").resolve()
        assert config.storage.data_dir == (tmp_path / "var/data").resolve()
        assert config.storage.mounts == [
            (tmp_path / "var/a").resolve(),
            (tmp_path / "var/b").resolve(),
        ]
        assert config.storage.certificate == (tmp_path / "certs/service.pem").resolve()

        assert config.workers == 4
        assert config.loaded_with().env == "prod"
        assert config.loaded_with().env_dir == tmp_path
        assert config.storage.loaded_env == "prod"
        assert config.storage.loaded_with() is config.loaded_with()

        constraints = {row.field_name: row.constraints for row in config.describe_fields()}
        assert constraints["audit_log"] == "require_file=True"
        assert constraints["storage.data_dir"] == (
            "resolve_relative_to='env_dir', require_dir=True"
        )
        assert constraints["storage.mounts"] == ("resolve_relative_to='env_dir', require_dir=True")
        assert constraints["storage.certificate"] == (
            "resolve_relative_to='env_dir', require_file=True"
        )

        table = config.describe()
        example = config.generate_env_example()
        assert "resolve_relative_to='env_dir'" in table
        assert "resolve_relative_to='env_dir'" in example
        assert "require_file=True" in example
        assert "s3cr3t-token" not in table
        assert "s3cr3t-token" not in example

    def test_reload_reanchors_paths_and_reruns_the_hook(self, tmp_path: Path) -> None:
        first = tmp_path / "first"
        second = tmp_path / "second"
        _write_assembled_tree(first)
        _write_assembled_tree(second, mounts=("var/c",))

        config = _AssembledApp.load(env="prod", env_dir=first, read_environ=False)
        assert config.storage.mounts == [(first / "var/a").resolve(), (first / "var/b").resolve()]

        config.reload(env_dir=second)

        assert config.storage.data_dir == (second / "var/data").resolve()
        assert config.storage.mounts == [(second / "var/c").resolve()]
        assert config.storage.certificate == (second / "certs/service.pem").resolve()
        assert config.storage.loaded_env == "prod"
        assert config.loaded_with().env_dir == second

    def test_with_overrides_reanchors_typed_paths_without_touching_the_source(
        self, tmp_path: Path
    ) -> None:
        _write_assembled_tree(tmp_path)
        (tmp_path / "var/alt").mkdir()
        (tmp_path / "certs/alt.pem").write_text("pem", encoding="utf-8")

        config = _AssembledApp.load(env="prod", env_dir=tmp_path, read_environ=False)
        overridden = config.with_overrides(
            {
                "storage": {
                    "data_dir": Path("var/alt"),
                    "certificate": Path("certs/alt.pem"),
                }
            }
        )

        assert overridden.storage.data_dir == (tmp_path / "var/alt").resolve()
        assert overridden.storage.certificate == (tmp_path / "certs/alt.pem").resolve()
        assert config.storage.data_dir == (tmp_path / "var/data").resolve()
        assert config.storage.certificate == (tmp_path / "certs/service.pem").resolve()
        assert config.storage.field_env_vars["data_dir"] == "ASM_STORAGE_DATA_DIR"
        assert overridden.storage.field_env_vars["data_dir"] is None
        assert overridden.storage.loaded_env == "prod"
        assert overridden.workers == 4
