"""Tests for Path field options and the checks they enforce."""

import logging
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from dotenvmodel import DotEnvConfig, Field, SecretStr, ValidatorContext, field_validator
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

        class Config(DotEnvConfig):
            cert: Path = Field(default=Path(secret_path), require_exists=True, sensitive=True)

        def fail_exists(_self: Path) -> bool:
            raise OSError(f"permission denied for {secret_path}")

        try:
            raise RuntimeError(f"ambient failure containing {secret_path}")
        except RuntimeError:
            with pytest.MonkeyPatch.context() as existence_failure:
                existence_failure.setattr(Path, "exists", fail_exists)
                with pytest.raises(TypeCoercionError) as exc_info:
                    Config.load_from_dict({})

        assert_secret_absent_from_chain(exc_info.value, secret_path, "permission denied")
        assert exc_info.value.value == "**********"
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_non_sensitive_existence_failure_propagates_unchanged(self) -> None:
        class Config(DotEnvConfig):
            cert: Path = Field(default=Path("/nonexistent/public-cert.pem"), require_exists=True)

        def fail_exists(_self: Path) -> bool:
            raise PermissionError("cannot stat /nonexistent/public-cert.pem")

        with pytest.MonkeyPatch.context() as existence_failure:
            existence_failure.setattr(Path, "exists", fail_exists)
            with pytest.raises(PermissionError, match=r"cannot stat /nonexistent/public-cert\.pem"):
                Config.load_from_dict({})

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
        class Config(DotEnvConfig):
            cert: Path = Field(require_file=True)

        def fail_is_file(_self: Path) -> bool:
            raise PermissionError(f"cannot stat {tmp_path}")

        with pytest.MonkeyPatch.context() as kind_failure:
            kind_failure.setattr(Path, "is_file", fail_is_file)
            with pytest.raises(PermissionError, match="cannot stat"):
                Config.load_from_dict({"CERT": str(tmp_path)})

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
        secret_path = str(tmp_path / "unreadable-dir")

        class Config(DotEnvConfig):
            data_dir: Path = Field(require_dir=True, sensitive=True)

        def fail_is_dir(_self: Path) -> bool:
            raise PermissionError(f"cannot stat {secret_path}")

        try:
            raise RuntimeError(f"ambient failure containing {secret_path}")
        except RuntimeError:
            with pytest.MonkeyPatch.context() as kind_failure:
                kind_failure.setattr(Path, "is_dir", fail_is_dir)
                with pytest.raises(
                    TypeCoercionError, match="value was redacted because the field is sensitive"
                ) as exc_info:
                    Config.load_from_dict({"DATA_DIR": secret_path})

        assert_secret_absent_from_chain(exc_info.value, secret_path, "cannot stat")
        assert exc_info.value.value == "**********"
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
