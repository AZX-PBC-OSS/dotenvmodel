"""Tests: literal string field defaults are ``${VAR}`` templates resolved at load.

A ``Field(default=...)`` string — or a bare class-attribute default —
resolves its ``${VAR}`` / ``${VAR:-default}`` references at load time
through the same interpolation the ``.env`` file layer uses: the merged
dotfile layer first, ``os.environ`` as the fallback, and plain
``os.environ`` when no dotfiles were read. ``default_factory`` results are
built programmatically and stay verbatim. Resolution re-runs on every
``load()`` / ``reload()``, and the resolved value then flows through the
unchanged default machinery — str-default coercion for non-str types,
validation, and secret masking.
"""

import traceback
from collections.abc import Mapping
from pathlib import Path

import pytest

import dotenvmodel.config as config_module
import dotenvmodel.loading as loading_module
from dotenvmodel import (
    BaseDsn,
    ConstraintViolationError,
    DotEnvConfig,
    Field,
    HttpUrl,
    PostgresDsn,
    RedisDsn,
    SecretStr,
    TypeCoercionError,
)
from dotenvmodel.fields import FieldInfo
from dotenvmodel.loading import read_env_files
from tests.conftest import assert_secret_absent_from_chain


class TestInterpolateValueContract:
    """The single-string entry point both .env values and string defaults resolve through."""

    def test_string_without_references_passes_through_as_the_same_object(self) -> None:
        """The "${" guard: a template-free string never enters the regex path."""
        plain = "no references here"

        assert loading_module.interpolate_value(plain, {"X": "1"}) is plain

    def test_references_resolve_against_the_base(self) -> None:
        base = {"HOST": "db.internal", "PORT": "5432"}

        resolved = loading_module.interpolate_value("postgres://${HOST}:${PORT}/app", base)

        assert resolved == "postgres://db.internal:5432/app"

    def test_doubled_brace_escapes_a_literal_reference(self) -> None:
        """`${{VAR}` yields a literal `${VAR}` — the form `.env.example` uses."""
        base = {"HOST": "db.internal"}

        assert loading_module.interpolate_value("${HOST}", base) == "db.internal"
        assert loading_module.interpolate_value("${{HOST}", base) == "${HOST}"
        assert loading_module.interpolate_value("/srv/${{HOST}/data", base) == "/srv/${HOST}/data"

    def test_dollar_before_a_reference_is_not_escaped(self) -> None:
        """`$${VAR}` still means a literal `$` followed by the resolved value."""
        base = {"AMOUNT": "5"}

        assert loading_module.interpolate_value("$${AMOUNT}", base) == "$5"
        assert loading_module.interpolate_value("PRICE=$${AMOUNT}", base) == "PRICE=$5"

    @pytest.mark.parametrize(
        "text",
        [
            "${HOST}",
            "${{HOST}",
            "$${HOST}",
            "/srv/${A}/${B}",
            "/srv/${{A}/${{B}",
            "pa$$word",
            "$$",
            "cost $5",
            "${",
            "${{",
            "no references here",
        ],
    )
    def test_escaping_is_the_exact_inverse_of_interpolation(self, text: str) -> None:
        """The encoder neutralises every reference, whatever the input shape."""
        base = {"HOST": "db.internal", "A": "1", "B": "2"}

        escaped = loading_module._escape_interpolation(text)

        assert loading_module.interpolate_value(escaped, base) == text


class TestDefaultInterpolationBase:
    """Where a default template's references resolve from."""

    def test_reference_defined_in_the_dotfile_layer(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("BASE_URL=http://files.internal\n")

        class Config(DotEnvConfig):
            api_url: str = Field(default="${BASE_URL}/api")

        config = Config.load(env_dir=tmp_path)

        assert config.api_url == "http://files.internal/api"

    def test_reference_defined_only_in_the_process_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".env").write_text("UNRELATED=1\n")
        monkeypatch.setenv("API_HOST", "api.internal")

        class Config(DotEnvConfig):
            api_url: str = Field(default="http://${API_HOST}/v1")

        config = Config.load(env_dir=tmp_path)

        assert config.api_url == "http://api.internal/v1"

    def test_merged_layer_beats_the_process_environment_in_the_default_base(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The lookup order matches the file layer's: merged dotfile values, then os.environ."""
        monkeypatch.setenv("BASE_URL", "http://from-env")
        (tmp_path / ".env").write_text("BASE_URL=http://from-file\n")

        class Config(DotEnvConfig):
            api_url: str = Field(default="${BASE_URL}/api")

        config = Config.load(env_dir=tmp_path)

        assert config.api_url == "http://from-file/api"

    def test_unset_reference_becomes_the_empty_string(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("MISSING", raising=False)

        class Config(DotEnvConfig):
            value: str = Field(default="prefix-${MISSING}-suffix")

        config = Config.load(env_dir=tmp_path)

        assert config.value == "prefix--suffix"

    def test_read_dotfiles_false_base_is_the_process_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With no dotfile layer, references resolve against os.environ alone."""
        (tmp_path / ".env").write_text("BASE_URL=http://from-file\n")
        monkeypatch.setenv("BASE_URL", "http://from-env")

        class Config(DotEnvConfig):
            api_url: str = Field(default="${BASE_URL}/api")

        config = Config.load(env_dir=tmp_path, read_dotfiles=False)

        assert config.api_url == "http://from-env/api"

    def test_read_environ_false_dotfile_reference_beats_the_same_named_env_var(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """read_environ=False drops os.environ from the default's interpolation base too."""
        monkeypatch.setenv("BASE_URL", "http://from-env")
        (tmp_path / ".env").write_text("BASE_URL=http://from-file\n")

        class Config(DotEnvConfig):
            api_url: str = Field(default="${BASE_URL}/api")

        config = Config.load(env_dir=tmp_path, read_environ=False)

        assert config.api_url == "http://from-file/api"

    def test_defaults_only_mode_leaves_the_interpolation_base_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """read_dotfiles=False + read_environ=False: hermetic defaults-only mode.

        With an empty base, ${MISSING} resolves to "" and ${MISSING:-fallback}
        to its default — no ambient value can reach a default template.
        """
        (tmp_path / ".env").write_text("BASE_URL=http://from-file\n")
        monkeypatch.setenv("BASE_URL", "http://from-env")
        monkeypatch.delenv("MISSING", raising=False)

        class Config(DotEnvConfig):
            empty: str = Field(default="prefix-${MISSING}-suffix")
            fallback: str = Field(default="${MISSING:-fallback}")

        config = Config.load(env_dir=tmp_path, read_dotfiles=False, read_environ=False)

        assert config.empty == "prefix--suffix"
        assert config.fallback == "fallback"

    def test_override_does_not_affect_default_resolution(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """override flips per-field precedence only, never the default's reference base."""
        monkeypatch.setenv("BASE_URL", "http://from-env")
        (tmp_path / ".env").write_text("BASE_URL=http://from-file\n")

        class Config(DotEnvConfig):
            base_url: str = Field(default="unset")
            api_url: str = Field(default="${BASE_URL}/api")

        default_mode = Config.load(env_dir=tmp_path)
        assert default_mode.base_url == "http://from-env"
        assert default_mode.api_url == "http://from-file/api"

        override_mode = Config.load(env_dir=tmp_path, override=True)
        assert override_mode.base_url == "http://from-file"
        assert override_mode.api_url == "http://from-file/api"


class TestReferencesAreAbsoluteNames:
    """A reference inside a default names an absolute environment variable."""

    def test_prefix_does_not_apply_inside_references(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """${HOST} resolves HOST, not APP_HOST, even on a class with env_prefix="APP_"."""
        monkeypatch.setenv("HOST", "unprefixed.internal")
        monkeypatch.setenv("APP_HOST", "prefixed.internal")

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            api_url: str = Field(default="http://${HOST}/v1")

        config = Config.load(env_dir=tmp_path)

        assert config.api_url == "http://unprefixed.internal/v1"

    def test_prefixed_reference_resolves_when_spelled_out(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """${APP_HOST} resolves APP_HOST — the prefix applies when the reference itself spells it."""
        monkeypatch.setenv("HOST", "unprefixed.internal")
        monkeypatch.setenv("APP_HOST", "prefixed.internal")

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            api_url: str = Field(default="http://${APP_HOST}/v1")

        config = Config.load(env_dir=tmp_path)

        assert config.api_url == "http://prefixed.internal/v1"

    def test_alias_does_not_apply_inside_references(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """${TOKEN} resolves TOKEN, not the field's alias name."""
        monkeypatch.setenv("TOKEN", "via-absolute-name")
        monkeypatch.delenv("SECRET_TOKEN", raising=False)

        class Config(DotEnvConfig):
            token: str = Field(alias="SECRET_TOKEN", default="${TOKEN}")

        config = Config.load(env_dir=tmp_path)

        assert config.token == "via-absolute-name"


class TestDefaultColonDashFallback:
    """The `:-` default applies only when the name is absent from the base."""

    def test_fallback_used_when_the_variable_is_unset(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("MISSING", raising=False)

        class Config(DotEnvConfig):
            value: str = Field(default="${MISSING:-fallback}")

        config = Config.load(env_dir=tmp_path)

        assert config.value == "fallback"

    def test_fallback_ignored_when_the_environment_sets_the_variable_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A present-but-empty value wins over the fallback — plain dict.get semantics."""
        monkeypatch.setenv("EMPTY", "")

        class Config(DotEnvConfig):
            value: str = Field(default="${EMPTY:-fallback}")

        config = Config.load(env_dir=tmp_path)

        assert config.value == ""

    def test_fallback_ignored_when_the_dotfile_layer_sets_the_variable_empty(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".env").write_text("EMPTY=\n")

        class Config(DotEnvConfig):
            value: str = Field(default="${EMPTY:-fallback}")

        config = Config.load(env_dir=tmp_path)

        assert config.value == ""

    def test_fallback_ignored_when_the_variable_is_set(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PRESENT", "real")

        class Config(DotEnvConfig):
            value: str = Field(default="${PRESENT:-fallback}")

        config = Config.load(env_dir=tmp_path)

        assert config.value == "real"


class TestNonReferenceSyntaxStaysLiteral:
    """Only the ${...} forms are references; everything else stays verbatim."""

    def test_bare_dollar_shorthand_and_unclosed_references_stay_literal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("HOST", raising=False)

        class Config(DotEnvConfig):
            price: str = Field(default="costs $5")
            shorthand: str = Field(default="$HOST not ${HOST}")
            unclosed: str = Field(default="unclosed ${VAR and ${VAR:-x")

        config = Config.load(env_dir=tmp_path)

        assert config.price == "costs $5"
        assert config.shorthand == "$HOST not "
        assert config.unclosed == "unclosed ${VAR and ${VAR:-x"


class TestResolvedDefaultsFlowThroughExistingMachinery:
    """Interpolation happens before the str-default coercion route, validation, and masking."""

    def test_list_field_default_interpolates_then_splits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("REGION", "eu")

        class Config(DotEnvConfig):
            regions: list[str] = Field(default="us,${REGION}")

        config = Config.load(env_dir=tmp_path)

        assert config.regions == ["us", "eu"]

    def test_secretstr_default_resolves_and_stays_masked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TOKEN", "tok")

        class Config(DotEnvConfig):
            password: SecretStr = Field(default="secret-${TOKEN}")

        config = Config.load(env_dir=tmp_path)

        assert config.password.get_secret_value() == "secret-tok"
        assert repr(config.password) == "SecretStr('**********')"
        assert "secret-tok" not in repr(config)

    def test_secretstr_constraint_failure_masks_the_resolved_plaintext(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TOKEN", "tok")

        class Config(DotEnvConfig):
            password: SecretStr = Field(default="short-${TOKEN}", min_length=32)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load(env_dir=tmp_path)

        assert "short-tok" not in str(exc_info.value)
        assert "**********" in str(exc_info.value)

    def test_coercion_failure_does_not_leak_a_secret_pulled_in_by_a_template(
        self, tmp_path: Path
    ) -> None:
        """A template resolving to secret material must not reach the error text.

        Masking is keyed to the field's declared type, so the sibling
        SecretStr case above is already covered. This is the mirror: a
        plainly-typed field whose template happens to reference a secret
        var. Before defaults were templates the reference was inert text
        that could never carry live secret material; now it resolves
        first, so the coercion failure reports the resolved value. The
        unresolved template is both the safe thing to print and the
        better diagnostic — it is what the developer actually wrote.
        """
        (tmp_path / ".env").write_text("SECRET_TOKEN=supersecret123\n")

        class Config(DotEnvConfig):
            port: int = Field(default="${SECRET_TOKEN}")

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load(env_dir=tmp_path)

        assert exc_info.value.value == "${SECRET_TOKEN}"
        assert "supersecret123" not in str(exc_info.value)
        assert "${SECRET_TOKEN}" in str(exc_info.value)
        assert "supersecret123" not in "".join(traceback.format_exception(exc_info.value))
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        assert_secret_absent_from_chain(exc_info.value, "supersecret123")

    def test_constraint_failure_does_not_leak_a_secret_pulled_in_by_a_template(
        self, tmp_path: Path
    ) -> None:
        """The constraint path reports the template too, not the resolution.

        Validation runs on the resolved default whether or not coercion
        did, and a str field skips the coercion route entirely — so this
        path needs the same treatment rather than inheriting it.
        """
        (tmp_path / ".env").write_text("SECRET_TOKEN=supersecret123\n")

        class Config(DotEnvConfig):
            name: str = Field(default="${SECRET_TOKEN}", min_length=99)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load(env_dir=tmp_path)

        assert exc_info.value.value == "${SECRET_TOKEN}"
        assert "supersecret123" not in str(exc_info.value)
        assert "${SECRET_TOKEN}" in str(exc_info.value)
        assert "supersecret123" not in "".join(traceback.format_exception(exc_info.value))
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        assert_secret_absent_from_chain(exc_info.value, "supersecret123")

    @pytest.mark.parametrize("external_data", [{}, {"DB": ""}], ids=["missing", "empty"])
    @pytest.mark.parametrize("dsn_kind", ["postgres", "http", "redis"])
    def test_sensitive_dsn_template_coercion_failure_masks_resolved_secret(
        self,
        monkeypatch: pytest.MonkeyPatch,
        external_data: dict[str, str],
        dsn_kind: str,
    ) -> None:
        """Interpolated DSN defaults mask the resolved secret when coercion fails."""
        secret = "supersecret-no-scheme"
        monkeypatch.setenv("DB_URL", secret)

        class PostgresConfig(DotEnvConfig):
            db: PostgresDsn = Field(default="${DB_URL}")

        class HttpConfig(DotEnvConfig):
            db: HttpUrl = Field(default="${DB_URL}")

        class RedisConfig(DotEnvConfig):
            db: RedisDsn = Field(default="${DB_URL}")

        config_cls: type[DotEnvConfig] = {
            "postgres": PostgresConfig,
            "http": HttpConfig,
            "redis": RedisConfig,
        }[dsn_kind]

        with pytest.raises(TypeCoercionError) as exc_info:
            config_cls.load_from_dict(external_data)

        assert exc_info.value.value == "${DB_URL}"
        assert "${DB_URL}" in str(exc_info.value)
        assert secret not in str(exc_info.value)
        assert secret not in "".join(traceback.format_exception(exc_info.value))
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        assert_secret_absent_from_chain(exc_info.value, secret)

    @pytest.mark.parametrize("dsn_kind", ["declarative-postgres", "declarative-base"])
    def test_declarative_dsn_template_failure_masks_resolved_secret(
        self, monkeypatch: pytest.MonkeyPatch, dsn_kind: str
    ) -> None:
        """A declarative DSN subclass keeps the outer redacted template failure."""
        secret = "postgresql+asyncpg://dbuser:template-s3cr3t@localhost/db"
        monkeypatch.setenv("DB_URL", secret)

        class LibpqOnlyDsn(PostgresDsn):
            allow_driver = False

        class GrpcDsn(BaseDsn):
            allowed_schemes = ("grpc",)

        class PostgresConfig(DotEnvConfig):
            db: LibpqOnlyDsn = Field(default="${DB_URL}")

        class BaseDsnConfig(DotEnvConfig):
            db: GrpcDsn = Field(default="${DB_URL}")

        config_cls: type[DotEnvConfig] = {
            "declarative-postgres": PostgresConfig,
            "declarative-base": BaseDsnConfig,
        }[dsn_kind]

        with pytest.raises(TypeCoercionError) as exc_info:
            config_cls.load_from_dict({})

        error = exc_info.value
        assert error.value == "${DB_URL}"
        assert "${DB_URL}" in str(error)
        assert "redacted" in error.error_msg
        assert "template-s3cr3t" not in str(error)
        assert "template-s3cr3t" not in error.error_msg
        assert "template-s3cr3t" not in "".join(traceback.format_exception(error))
        assert error.__cause__ is None
        assert error.__context__ is None
        assert_secret_absent_from_chain(error, "template-s3cr3t")

    @pytest.mark.parametrize(
        ("case", "env_value", "leaked_fragment", "expected_template"),
        [
            ("list_fragment", "supersecret123", "supersecret123", "1,${SECRET_TOKEN}"),
            ("dict_fragment", "supersecret123", "supersecret123", "ok=1,bad=${SECRET_TOKEN}"),
            ("escaped_newline", "super\nsecret", "super\\nsecret", "${SECRET_TOKEN}"),
            ("dsn_scheme_fragment", "supersecret://host", "supersecret", "${SECRET_TOKEN}"),
        ],
        ids=["list_fragment", "dict_fragment", "escaped_newline", "dsn_scheme_fragment"],
    )
    def test_template_coercion_failure_does_not_leak_fragments_or_escaped_values(
        self,
        monkeypatch: pytest.MonkeyPatch,
        case: str,
        env_value: str,
        leaked_fragment: str,
        expected_template: str,
    ) -> None:
        """Template coercion failures carry no upstream error text that could leak fragments."""
        monkeypatch.setenv("SECRET_TOKEN", env_value)

        class ListConfig(DotEnvConfig):
            ports: list[int] = Field(default="1,${SECRET_TOKEN}")

        class DictConfig(DotEnvConfig):
            limits: dict[str, int] = Field(default="ok=1,bad=${SECRET_TOKEN}")

        class EscapedIntConfig(DotEnvConfig):
            port: int = Field(default="${SECRET_TOKEN}")

        class DsnSchemeConfig(DotEnvConfig):
            db: PostgresDsn = Field(default="${SECRET_TOKEN}")

        config_cls: type[DotEnvConfig] = {
            "list_fragment": ListConfig,
            "dict_fragment": DictConfig,
            "escaped_newline": EscapedIntConfig,
            "dsn_scheme_fragment": DsnSchemeConfig,
        }[case]

        with pytest.raises(TypeCoercionError) as exc_info:
            config_cls.load_from_dict({})

        assert exc_info.value.value == expected_template
        assert expected_template in str(exc_info.value)
        assert leaked_fragment not in exc_info.value.error_msg
        assert leaked_fragment not in str(exc_info.value)
        assert leaked_fragment not in "".join(traceback.format_exception(exc_info.value))
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        assert_secret_absent_from_chain(exc_info.value, leaked_fragment)

    def test_list_template_coercion_failure_hides_resolved_elements(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A list template coercion error must not disclose resolved elements or retain __context__."""
        monkeypatch.setenv("TEMPLATE_LIST_SECRET", "secret_elem_a,secret_elem_b")

        class Config(DotEnvConfig):
            nums: list[int] = Field(default="${TEMPLATE_LIST_SECRET}")

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({})

        err = exc_info.value
        assert err.value == "${TEMPLATE_LIST_SECRET}"
        assert "${TEMPLATE_LIST_SECRET}" in str(err)
        assert "redacted" in err.error_msg
        assert "secret_elem_a" not in err.error_msg
        assert "secret_elem_b" not in err.error_msg
        assert "secret_elem_a" not in str(err)
        assert "secret_elem_b" not in str(err)
        assert err.__cause__ is None
        assert err.__context__ is None

    @pytest.mark.parametrize(
        ("raw_env", "leaked_fragment"),
        [
            pytest.param("k1=secret_val,k2=2", "secret_val", id="multi-pair-bad-value"),
            pytest.param("k1=secret_val", "secret_val", id="single-pair-bad-value"),
            pytest.param("secret_pair,k2=2", "secret_pair", id="missing-equals"),
        ],
    )
    def test_dict_template_coercion_failure_hides_resolved_pairs(
        self, monkeypatch: pytest.MonkeyPatch, raw_env: str, leaked_fragment: str
    ) -> None:
        """A dict template coercion error must not disclose resolved pairs/values or retain __context__."""
        monkeypatch.setenv("TEMPLATE_DICT_SECRET", raw_env)

        class Config(DotEnvConfig):
            mapping: dict[str, int] = Field(default="${TEMPLATE_DICT_SECRET}")

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({})

        err = exc_info.value
        assert err.value == "${TEMPLATE_DICT_SECRET}"
        assert "${TEMPLATE_DICT_SECRET}" in str(err)
        assert leaked_fragment not in err.error_msg
        assert leaked_fragment not in str(err)
        assert err.__cause__ is None
        assert err.__context__ is None

    def test_template_constraint_failure_clears_exception_chain(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A template constraint error must preserve the template and leave the exception chain empty."""
        monkeypatch.setenv("TEMPLATE_CONSTRAINT_SECRET", "supersecret123")

        class Config(DotEnvConfig):
            name: str = Field(default="${TEMPLATE_CONSTRAINT_SECRET}", min_length=99)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({})

        err = exc_info.value
        assert err.value == "${TEMPLATE_CONSTRAINT_SECRET}"
        assert "${TEMPLATE_CONSTRAINT_SECRET}" in str(err)
        assert err.constraint == "min_length=99"
        assert "String must be at least 99 characters long" in str(err)
        assert "supersecret123" not in str(err)
        assert err.__cause__ is None
        assert err.__context__ is None

    def test_template_constraint_text_survives_a_short_resolution(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A one-character resolution must not be scrubbed out of the constraint text."""
        monkeypatch.setenv("TEMPLATE_SHORT_VALUE", "1")

        class Config(DotEnvConfig):
            name: str = Field(default="${TEMPLATE_SHORT_VALUE}", min_length=10)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({})

        err = exc_info.value
        assert err.value == "${TEMPLATE_SHORT_VALUE}"
        assert err.constraint == "min_length=10"
        assert err.error_msg == "String must be at least 10 characters long"
        assert err.__cause__ is None
        assert err.__context__ is None


class TestDefaultFormsAndRefresh:
    """Which defaults are templates, and when they re-resolve."""

    def test_bare_class_attribute_default_interpolates(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("BASE_URL=http://files.internal\n")

        class Config(DotEnvConfig):
            api_url: str = "${BASE_URL}/api"

        config = Config.load(env_dir=tmp_path)

        assert config.api_url == "http://files.internal/api"

    def test_default_factory_results_are_not_interpolated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A factory builds its value programmatically; ${...} text in it is data, not a template."""
        monkeypatch.setenv("X", "from-env")

        class Config(DotEnvConfig):
            value: str = Field(default_factory=lambda: "${X}")

        config = Config.load(env_dir=tmp_path)

        assert config.value == "${X}"

    def test_nested_config_default_resolves_against_the_same_layer(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("BASE_URL=http://nested.internal\n")

        class Inner(DotEnvConfig):
            api_url: str = Field(default="${BASE_URL}/api")

        class Outer(DotEnvConfig):
            inner: Inner = Field()

        config = Outer.load(env_dir=tmp_path)

        assert config.inner.api_url == "http://nested.internal/api"

    def test_reload_reresolves_against_a_changed_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".env").write_text("OTHER=1\n")

        class Config(DotEnvConfig):
            api_url: str = Field(default="http://${API_HOST}/v1")

        monkeypatch.setenv("API_HOST", "one.internal")
        config = Config.load(env_dir=tmp_path)
        assert config.api_url == "http://one.internal/v1"

        monkeypatch.setenv("API_HOST", "two.internal")
        config.reload()

        assert config.api_url == "http://two.internal/v1"

    def test_reload_reresolves_against_a_changed_dotfile(self, tmp_path: Path) -> None:
        """A bare reload() re-reads the .env cascade, so a default re-resolves to a changed file value."""
        env_file = tmp_path / ".env"
        env_file.write_text("API_HOST=one.internal\n")

        class Config(DotEnvConfig):
            api_url: str = Field(default="http://${API_HOST}/v1")

        config = Config.load(env_dir=tmp_path)
        assert config.api_url == "http://one.internal/v1"

        env_file.write_text("API_HOST=two.internal\n")
        config.reload()

        assert config.api_url == "http://two.internal/v1"


class TestInterpolationGuard:
    """The "${" guard and the one shared interpolation implementation behind both paths."""

    def test_plain_default_never_reaches_the_interpolator(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []

        def never(text: str, base: Mapping[str, str]) -> str:
            calls.append(text)
            return text

        monkeypatch.setattr(config_module, "interpolate_value", never)

        class Config(DotEnvConfig):
            plain: str = Field(default="no references here")

        config = Config.load_from_dict({})

        assert config.plain == "no references here"
        assert calls == []

    def test_template_default_resolves_through_the_shared_entry_point(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[str] = []
        original = config_module.interpolate_value

        def recording(text: str, base: Mapping[str, str]) -> str:
            seen.append(text)
            return original(text, base)

        monkeypatch.setattr(config_module, "interpolate_value", recording)
        monkeypatch.setenv("HOST", "api.internal")

        class Config(DotEnvConfig):
            api_url: str = Field(default="http://${HOST}/v1")

        config = Config.load_from_dict({})

        assert config.api_url == "http://api.internal/v1"
        assert seen == ["http://${HOST}/v1"]

    def test_load_reload_and_single_field_read_the_live_interpolator(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("VALUE", raising=False)

        class Config(DotEnvConfig):
            value: str = Field(default="${VALUE}")

        def first(text: str, base: Mapping[str, str]) -> str:
            return "first"

        def second(text: str, base: Mapping[str, str]) -> str:
            return "second"

        def third(text: str, base: Mapping[str, str]) -> str:
            return "third"

        monkeypatch.setattr(config_module, "interpolate_value", first)
        config = Config.load(read_dotfiles=False)
        assert config.value == "first"

        monkeypatch.setattr(config_module, "interpolate_value", second)
        config.reload()
        assert config.value == "second"

        monkeypatch.setattr(config_module, "interpolate_value", third)
        assert Config.load_field("value", read_dotfiles=False) == "third"

    def test_blank_override_defaults_read_the_live_interpolator(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            value: int = Field(default="${VALUE}")

        def seven(text: str, base: Mapping[str, str]) -> str:
            return "7"

        def eight(text: str, base: Mapping[str, str]) -> str:
            return "8"

        monkeypatch.setattr(config_module, "interpolate_value", seven)
        config = Config.load(read_dotfiles=False, overrides={"value": ""})
        assert config.value == 7

        monkeypatch.setattr(config_module, "interpolate_value", eight)
        derived = config.with_overrides(value="")

        assert derived.value == 8
        assert config.value == 7

    def test_file_values_resolve_through_the_same_entry_point(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[str] = []
        original = loading_module.interpolate_value

        def recording(text: str, base: Mapping[str, str]) -> str:
            seen.append(text)
            return original(text, base)

        monkeypatch.setattr(loading_module, "interpolate_value", recording)

        (tmp_path / ".env").write_text("HOST=db.internal\nURL=postgres://${HOST}/app\n")
        layer = read_env_files(env="dev", env_dir=tmp_path)

        assert layer.values["URL"] == "postgres://db.internal/app"
        assert seen == ["db.internal", "postgres://${HOST}/app"]


class TestDocumentationRendering:
    """describe()/generate_env_example() show the unresolved template, which round-trips."""

    def test_describe_shows_the_unresolved_template(self) -> None:
        class Config(DotEnvConfig):
            api_url: str = Field(default="${BASE_URL}/api")

        assert "${BASE_URL}/api" in Config.describe()

    def test_generate_env_example_line_round_trips_through_the_file_layer(
        self, tmp_path: Path
    ) -> None:
        """Uncommenting the rendered default line into .env loads the same value the default resolves to."""

        class Config(DotEnvConfig):
            api_url: str = Field(default="${BASE_URL}/api")
            fallback_url: str = Field(default="${BASE_URL}/api")

        example = Config.generate_env_example()
        assert 'API_URL="${BASE_URL}/api"' in example

        line = next(line for line in example.splitlines() if line.startswith("# API_URL="))
        (tmp_path / ".env").write_text(f"BASE_URL=http://roundtrip.internal\n{line.lstrip('# ')}\n")

        config = Config.load(env_dir=tmp_path)

        # API_URL comes from the uncommented file line; FALLBACK_URL from its
        # default — both interpolate against the same base, so they agree.
        assert config.api_url == "http://roundtrip.internal/api"
        assert config.fallback_url == config.api_url


class TestInterpolationOptOut:
    """`interpolate=False` keeps `${VAR}` text exactly as the source wrote it."""

    def test_field_opt_out_keeps_the_dotfile_reference_literal(self, tmp_path: Path) -> None:
        """A sibling field still resolves from the same layer."""
        (tmp_path / ".env").write_text(
            "BASE=http://base.internal\nOPAQUE=${BASE}/v1\nPLAIN=${BASE}/v1\n"
        )

        class Config(DotEnvConfig):
            opaque: str = Field(interpolate=False)
            plain: str = Field()

        config = Config.load(env_dir=tmp_path)

        assert config.opaque == "${BASE}/v1"
        assert config.plain == "http://base.internal/v1"

    def test_class_level_opt_out_applies_to_every_field(self, tmp_path: Path) -> None:
        """interpolate_values=False is the class-wide default."""
        (tmp_path / ".env").write_text("BASE=http://base.internal\nOPAQUE=${BASE}/v1\n")

        class Config(DotEnvConfig):
            interpolate_values = False

            opaque: str = Field()

        config = Config.load(env_dir=tmp_path)

        assert config.opaque == "${BASE}/v1"

    def test_live_declaration_setter_pins_interpolation(self, tmp_path: Path) -> None:
        """Assigning through FieldInfo.interpolate pins before class definition."""
        (tmp_path / ".env").write_text("BASE=http://base.internal\nOPAQUE=${BASE}/v1\n")

        declaration = Field()
        declaration.interpolate = False

        class Config(DotEnvConfig):
            interpolate_values = True

            opaque: str = declaration

        config = Config.load(env_dir=tmp_path)

        assert config.opaque == "${BASE}/v1"

    def test_field_true_beats_class_level_false(self, tmp_path: Path) -> None:
        """Field(interpolate=True) resolves even when the class opted out."""
        (tmp_path / ".env").write_text("BASE=http://base.internal\nPINNED=${BASE}/v1\n")

        class Config(DotEnvConfig):
            interpolate_values = False

            pinned: str = Field(interpolate=True)

        config = Config.load(env_dir=tmp_path)

        assert config.pinned == "http://base.internal/v1"

    def test_field_false_beats_class_level_true(self, tmp_path: Path) -> None:
        """Field(interpolate=False) wins over the default class setting."""
        (tmp_path / ".env").write_text("BASE=http://base.internal\nOPAQUE=${BASE}/v1\n")

        class Config(DotEnvConfig):
            interpolate_values = True

            opaque: str = Field(interpolate=False)

        config = Config.load(env_dir=tmp_path)

        assert config.opaque == "${BASE}/v1"

    def test_string_default_template_stays_literal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The opt-out covers literal string defaults, not just dotfile values."""
        monkeypatch.setenv("HOST", "api.internal")

        class Config(DotEnvConfig):
            pinned: str = Field(default="http://${HOST}/v1", interpolate=True)
            opaque: str = Field(default="http://${HOST}/v1", interpolate=False)

        config = Config.load(env_dir=tmp_path)

        assert config.pinned == "http://api.internal/v1"
        assert config.opaque == "http://${HOST}/v1"

    def test_class_level_opt_out_covers_both_paths_for_a_field(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One setting suppresses the dotfile value's references and its own default's."""
        (tmp_path / ".env").write_text("BASE=http://base.internal\nOPAQUE=${BASE}/v1\n")
        monkeypatch.setenv("BASE", "http://from-env")

        class Config(DotEnvConfig):
            interpolate_values = False

            opaque: str = Field()
            from_default: str = Field(default="${BASE}/v1")

        config = Config.load(env_dir=tmp_path)

        assert config.opaque == "${BASE}/v1"
        assert config.from_default == "${BASE}/v1"

    def test_opting_out_does_not_change_which_layer_wins(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Precedence stays independent of interpolation."""
        (tmp_path / ".env").write_text("OPAQUE=from-file-${BASE}\n")
        monkeypatch.setenv("OPAQUE", "from-env")

        class Config(DotEnvConfig):
            opaque: str = Field(interpolate=False)

        assert Config.load(env_dir=tmp_path).opaque == "from-env"
        assert Config.load(env_dir=tmp_path, override=True).opaque == "from-file-${BASE}"

    def test_process_environment_and_dict_values_stay_verbatim(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only dotfile text and string defaults are ever templates."""
        monkeypatch.setenv("OPAQUE", "${BASE}/v1")

        class Interpolating(DotEnvConfig):
            opaque: str = Field()

        class OptedOut(DotEnvConfig):
            opaque: str = Field(interpolate=False)

        assert Interpolating.load(read_dotfiles=False).opaque == "${BASE}/v1"
        assert OptedOut.load(read_dotfiles=False).opaque == "${BASE}/v1"
        assert Interpolating.load_from_dict({"OPAQUE": "${BASE}/v1"}).opaque == "${BASE}/v1"
        assert OptedOut.load_from_dict({"OPAQUE": "${BASE}/v1"}).opaque == "${BASE}/v1"

    def test_subclass_setting_overrides_parent_for_inherited_field(self, tmp_path: Path) -> None:
        """An inherited field resolves against the subclass, not its defining class."""
        (tmp_path / ".env").write_text("BASE=value\nOPAQUE=${BASE}\n")

        class Base(DotEnvConfig):
            interpolate_values = False

            opaque: str = Field()

        class Child(Base):
            interpolate_values = True

        # Load Base before Child so resolving Base's False default against the
        # shared FieldInfo would corrupt Child if with_class_defaults() mutated in place.
        parent = Base.load(env_dir=tmp_path)
        config = Child.load(env_dir=tmp_path)

        assert parent.opaque == "${BASE}"
        assert config.opaque == "value"

    def test_parent_opt_out_reaches_a_silent_nested_section(self, tmp_path: Path) -> None:
        """A nested section with no setting of its own reads the file text verbatim."""
        (tmp_path / ".env").write_text(
            "BASE=http://base.internal\nOWN=${BASE}/v1\nINNER_OPAQUE=${BASE}/v1\n"
        )

        class Inner(DotEnvConfig):
            env_prefix = "INNER_"
            opaque: str = Field()

        class Outer(DotEnvConfig):
            interpolate_values = False
            own: str = Field()
            inner: Inner = Field()

        config = Outer.load(env_dir=tmp_path)

        assert config.own == "${BASE}/v1"
        assert config.inner.opaque == "${BASE}/v1"

    def test_parent_opt_out_covers_a_nested_default_template(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The inherited opt-out also keeps a nested field's string default literal."""
        monkeypatch.setenv("BASE", "http://from-env")

        class Inner(DotEnvConfig):
            env_prefix = "INNER_"
            from_default: str = Field(default="${BASE}/v1")

        class Outer(DotEnvConfig):
            interpolate_values = False
            inner: Inner = Field()

        assert Outer.load(env_dir=tmp_path).inner.from_default == "${BASE}/v1"

    def test_nested_override_interpolates_under_an_opted_out_root(self, tmp_path: Path) -> None:
        """A nested section declaring True resolves its references despite the root."""
        (tmp_path / ".env").write_text(
            "BASE=http://base.internal\n"
            "INHERITING_OPAQUE=${BASE}/v1\n"
            "OVERRIDING_OPAQUE=${BASE}/v1\n"
        )

        class Inheriting(DotEnvConfig):
            env_prefix = "INHERITING_"
            opaque: str = Field()

        class Overriding(DotEnvConfig):
            env_prefix = "OVERRIDING_"
            interpolate_values = True
            opaque: str = Field()

        class Root(DotEnvConfig):
            interpolate_values = False
            inheriting: Inheriting = Field()
            overriding: Overriding = Field()

        config = Root.load(env_dir=tmp_path)

        assert config.inheriting.opaque == "${BASE}/v1"
        assert config.overriding.opaque == "http://base.internal/v1"

    def test_nested_override_keeps_text_literal_under_a_default_root(self, tmp_path: Path) -> None:
        """A nested section declaring False keeps its references despite the root."""
        (tmp_path / ".env").write_text(
            "BASE=http://base.internal\nOWN=${BASE}/v1\nOPAQUE=${BASE}/v1\n"
        )

        class Inner(DotEnvConfig):
            interpolate_values = False
            opaque: str = Field()

        class Outer(DotEnvConfig):
            interpolate_values = True
            own: str = Field()
            inner: Inner = Field()

        config = Outer.load(env_dir=tmp_path)

        assert config.own == "http://base.internal/v1"
        assert config.inner.opaque == "${BASE}/v1"

    def test_parent_opt_out_reaches_three_levels(self, tmp_path: Path) -> None:
        """The setting propagates through sections that declare nothing."""
        (tmp_path / ".env").write_text("BASE=http://base.internal\nLEAF_OPAQUE=${BASE}/v1\n")

        class Leaf(DotEnvConfig):
            env_prefix = "LEAF_"
            opaque: str = Field()

        class Middle(DotEnvConfig):
            env_prefix = "MID_"
            leaf: Leaf = Field()

        class Root(DotEnvConfig):
            interpolate_values = False
            middle: Middle = Field()

        assert Root.load(env_dir=tmp_path).middle.leaf.opaque == "${BASE}/v1"

    def test_inherited_setting_still_yields_to_a_field_pin(self, tmp_path: Path) -> None:
        """Field(interpolate=True) resolves under an inherited opt-out."""
        (tmp_path / ".env").write_text(
            "BASE=http://base.internal\nINHERITED=${BASE}/v1\nPINNED=${BASE}/v1\n"
        )

        class Inner(DotEnvConfig):
            inherited: str = Field()
            pinned: str = Field(interpolate=True)

        class Outer(DotEnvConfig):
            interpolate_values = False
            inner: Inner = Field()

        config = Outer.load(env_dir=tmp_path)

        assert config.inner.inherited == "${BASE}/v1"
        assert config.inner.pinned == "http://base.internal/v1"

    def test_not_discovered_as_a_field(self) -> None:
        """The metaclass must not turn the class setting into an env-var field."""

        class Config(DotEnvConfig):
            interpolate_values = False

            opaque: str = Field()

        assert "interpolate_values" not in Config.get_fields()
        assert Config.interpolate_values is False

    def test_class_default_is_true(self) -> None:
        """Existing users keep interpolated values."""
        assert DotEnvConfig.interpolate_values is True

    def test_unset_keeps_a_public_bool_on_field_info(self) -> None:
        """FieldInfo.interpolate never reads None, so introspection stays typed."""
        assert FieldInfo(interpolate=None).interpolate is True
        assert FieldInfo().interpolate is True
        assert FieldInfo(interpolate=False).interpolate is False

    def test_assigning_the_public_bool_on_a_snapshot_does_not_change_load(
        self, tmp_path: Path
    ) -> None:
        """The setter validates a snapshot copy without pinning the declared field."""
        (tmp_path / ".env").write_text("BASE=value\nOPAQUE=${BASE}\n")

        class Config(DotEnvConfig):
            opaque: str = Field()

        snapshot = Config.get_fields()["opaque"][1]
        snapshot.interpolate = False

        assert snapshot.interpolate is False
        assert Config.get_fields()["opaque"][1].interpolate is True

        config = Config.load(env_dir=tmp_path)

        assert config.opaque == "value"

    @pytest.mark.parametrize(
        "bad_value",
        [None, "false", 0, 1],
        ids=["none", "truthy-str", "int-zero", "int-one"],
    )
    def test_setter_rejects_non_bool_and_preserves_inheritance(
        self, tmp_path: Path, bad_value: object
    ) -> None:
        """Runtime assignment via get_fields() rejects every non-bool without mutating state."""
        (tmp_path / ".env").write_text("BASE=value\nOPAQUE=${BASE}\n")

        class Config(DotEnvConfig):
            interpolate_values = False

            opaque: str = Field()

        field_info = Config.get_fields()["opaque"][1]

        with pytest.raises(TypeError) as exc_info:
            field_info.interpolate = bad_value  # type: ignore[assignment]  # ty: ignore[invalid-assignment]

        assert "interpolate" in str(exc_info.value)
        assert "bool" in str(exc_info.value).lower()
        # Failed assignment must neither alter the stored value nor break class inheritance.
        assert field_info.interpolate is True
        config = Config.load(env_dir=tmp_path)
        assert config.opaque == "${BASE}"

    @pytest.mark.parametrize("bad_value", ["false", 0], ids=["str", "int"])
    def test_non_bool_field_option_rejected(self, bad_value: object) -> None:
        """A non-bool option would read as truthy; reject it at Field() time."""
        with pytest.raises(TypeError) as exc_info:
            Field(interpolate=bad_value)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        assert "interpolate" in str(exc_info.value)
        assert "bool" in str(exc_info.value).lower()

    @pytest.mark.parametrize("bad_value", ["false", 0], ids=["str", "int"])
    def test_non_bool_class_setting_rejected(self, bad_value: object) -> None:
        """A non-bool class setting fails where it is written, not at load time."""
        with pytest.raises(TypeError) as exc_info:

            class Config(DotEnvConfig):
                interpolate_values = bad_value  # pyright: ignore[reportAssignmentType]  # ty: ignore[invalid-assignment]

        assert "interpolate_values" in str(exc_info.value)
        assert "bool" in str(exc_info.value).lower()
