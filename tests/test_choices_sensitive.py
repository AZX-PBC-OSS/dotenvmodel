"""Tests for choices validation on sensitive (secret-typed) fields."""

import json
from collections import OrderedDict
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, ForwardRef, cast

import pytest

from dotenvmodel import (
    ConstraintViolationError,
    DotEnvConfig,
    Field,
    HttpUrl,
    Json,
    MultipleValidationErrors,
    SecretStr,
    TypeAliasResolutionError,
)
from dotenvmodel.describe.formatters import format_constraints, generate_constraint_examples
from dotenvmodel.fields import FieldInfo
from dotenvmodel.types import contains_sensitive_type, is_sensitive_type
from dotenvmodel.validation import validate_field
from tests.conftest import assert_secret_absent_from_chain


class TestSecretStrChoices:
    """Choices validation on SecretStr fields."""

    def test_valid_choice_loads_as_secretstr(self) -> None:
        """A SecretStr field accepts a value matching a plain-string choice."""

        class Config(DotEnvConfig):
            tier: SecretStr = Field(choices=["free", "pro"])

        config = Config.load_from_dict({"TIER": "pro"})

        assert isinstance(config.tier, SecretStr)
        assert config.tier.get_secret_value() == "pro"
        assert config.tier == SecretStr("pro")

    def test_invalid_choice_lists_allowed_choices(self) -> None:
        """An invalid choice raises and lists the allowed (non-secret) choices."""

        class Config(DotEnvConfig):
            tier: SecretStr = Field(choices=["free", "pro"])

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"TIER": "enterprise"})

        assert "Value must be one of: ['free', 'pro']" in str(exc_info.value)

    def test_attempted_secret_not_in_error_message(self) -> None:
        """The attempted value stays masked in the single-error message."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(choices=["alpha", "beta"])

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"API_KEY": "hunter2-top-secret"})

        assert "hunter2-top-secret" not in str(exc_info.value)

    def test_attempted_secret_not_in_aggregated_error_message(self) -> None:
        """The attempted values stay masked in MultipleValidationErrors output."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(choices=["alpha"])
            db_password: SecretStr = Field(choices=["gamma"])

        with pytest.raises(MultipleValidationErrors) as exc_info:
            Config.load_from_dict(
                {"API_KEY": "hunter2-top-secret", "DB_PASSWORD": "correct-horse-battery"}
            )

        message = str(exc_info.value)
        assert "hunter2-top-secret" not in message
        assert "correct-horse-battery" not in message

    def test_secretstr_instance_choices_round_trip(self) -> None:
        """SecretStr entries in choices compare by their plaintext."""

        class Config(DotEnvConfig):
            tier: SecretStr = Field(choices=[SecretStr("gold"), SecretStr("platinum")])

        config = Config.load_from_dict({"TIER": "gold"})

        assert isinstance(config.tier, SecretStr)
        assert config.tier.get_secret_value() == "gold"
        assert config.tier == SecretStr("gold")

    def test_secretstr_instance_choices_stay_masked_in_error(self) -> None:
        """SecretStr-wrapped choices render masked in the violation message."""

        class Config(DotEnvConfig):
            tier: SecretStr = Field(choices=[SecretStr("gold"), SecretStr("platinum")])

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"TIER": "enterprise"})

        message = str(exc_info.value)
        assert "gold" not in message
        assert "platinum" not in message
        assert "enterprise" not in message


class TestSecretCollectionChoices:
    """Choices validation on secret-bearing collection fields."""

    @pytest.mark.parametrize(
        ("field_type", "env_value", "choice", "expected"),
        [
            pytest.param(
                list[SecretStr],
                "alpha,beta",
                ["alpha", "beta"],
                [SecretStr("alpha"), SecretStr("beta")],
                id="list",
            ),
            pytest.param(
                tuple[SecretStr, ...],
                "alpha,beta",
                ("alpha", "beta"),
                (SecretStr("alpha"), SecretStr("beta")),
                id="tuple",
            ),
            pytest.param(
                set[SecretStr],
                "alpha,beta",
                {"alpha", "beta"},
                {SecretStr("alpha"), SecretStr("beta")},
                id="set",
            ),
            pytest.param(
                dict[str, SecretStr],
                "alpha=one,beta=two",
                {"alpha": "one", "beta": "two"},
                {"alpha": SecretStr("one"), "beta": SecretStr("two")},
                id="mapping-values",
            ),
            pytest.param(
                dict[SecretStr, str],
                "alpha=one,beta=two",
                {"alpha": "one", "beta": "two"},
                {SecretStr("alpha"): "one", SecretStr("beta"): "two"},
                id="mapping-keys",
            ),
            pytest.param(
                dict[SecretStr, SecretStr],
                "alpha=one,beta=two",
                {"alpha": "one", "beta": "two"},
                {SecretStr("alpha"): SecretStr("one"), SecretStr("beta"): SecretStr("two")},
                id="mapping-keys-and-values",
            ),
            pytest.param(
                list[list[SecretStr]],
                "alpha,beta",
                [["alpha"], ["beta"]],
                [[SecretStr("alpha")], [SecretStr("beta")]],
                id="nested-list",
            ),
            pytest.param(
                list[SecretStr] | None,
                "alpha,beta",
                ["alpha", "beta"],
                [SecretStr("alpha"), SecretStr("beta")],
                id="optional-list",
            ),
        ],
    )
    def test_plain_string_choice_matches_loaded_secret_collection(
        self,
        field_type: Any,
        env_value: str,
        choice: Any,
        expected: Any,
    ) -> None:
        """A plain-string choice matches the coerced secret collection at any depth."""
        config_cls = type(
            "Config",
            (DotEnvConfig,),
            {
                "__annotations__": {"items": field_type},
                "items": Field(choices=[choice]),
            },
        )

        config = config_cls.load_from_dict({"ITEMS": env_value})

        assert cast(Any, config).items == expected

    def test_wrapped_secret_choices_match_nested_plaintexts(self) -> None:
        """SecretStr-wrapped nested choices compare by their plaintext."""

        class Config(DotEnvConfig):
            items: list[SecretStr] = Field(choices=[[SecretStr("alpha"), SecretStr("beta")]])

        config = Config.load_from_dict({"ITEMS": "alpha,beta"})

        assert config.items == [SecretStr("alpha"), SecretStr("beta")]

    def test_container_kind_still_decides_choice_membership(self) -> None:
        """A list value does not match a tuple choice even when plaintexts agree."""

        class Config(DotEnvConfig):
            items: list[SecretStr] = Field(choices=[("alpha", "beta")])

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"ITEMS": "alpha,beta"})

        err = exc_info.value
        assert err.constraint == "choices=['<secret>']"
        for secret in ("alpha", "beta"):
            assert secret not in str(err)
            assert secret not in err.constraint
            assert secret not in err.error_msg

    def test_ordered_secret_mapping_choice_still_compares_entry_order(self) -> None:
        """Unwrapping secrets does not make an ordered mapping unordered."""
        default = OrderedDict(
            [("first", SecretStr("alpha-secret")), ("second", SecretStr("beta-secret"))]
        )
        choice = OrderedDict([("second", "beta-secret"), ("first", "alpha-secret")])

        class Config(DotEnvConfig):
            items: object = Field(default=default, choices=[choice], sensitive=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({})

        assert_secret_absent_from_chain(exc_info.value, "alpha-secret", "beta-secret")

    @pytest.mark.parametrize(
        ("default", "choice"),
        [
            pytest.param(
                OrderedDict([("first", SecretStr("alpha")), ("second", SecretStr("beta"))]),
                OrderedDict([("first", "alpha"), ("second", "beta")]),
                id="wrapped-default-plain-choice",
            ),
            pytest.param(
                OrderedDict([("first", "alpha"), ("second", "beta")]),
                OrderedDict([("first", SecretStr("alpha")), ("second", SecretStr("beta"))]),
                id="plain-default-wrapped-choice",
            ),
        ],
    )
    def test_ordered_mapping_choice_matches_same_order_secret_members(
        self, default: Any, choice: Any
    ) -> None:
        """Same-order OrderedDict choices match across SecretStr wrappers both ways."""

        class Config(DotEnvConfig):
            items: object = Field(default=default, choices=[choice], sensitive=True)

        config = Config.load_from_dict({})

        assert isinstance(config.items, OrderedDict)
        assert config.items == default

    def test_ordered_secret_key_collision_preserves_cardinality_and_rejects_larger_mixture(
        self,
    ) -> None:
        """Colliding wrapped and plain OrderedDict keys keep both entries and reject fewer."""
        default = OrderedDict(
            [
                (SecretStr("shared-key"), "wrapped-value"),
                ("shared-key", "plain-value"),
            ]
        )
        choice = OrderedDict([("shared-key", "plain-value")])

        class Config(DotEnvConfig):
            items: object = Field(default=default, choices=[choice], sensitive=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({})

        assert_secret_absent_from_chain(
            exc_info.value, "shared-key", "wrapped-value", "plain-value"
        )

    def test_ordered_mapping_collision_still_unwraps_other_keys_and_values(self) -> None:
        """Colliding OrderedDict keys keep cardinality while other entries still unwrap."""
        default = OrderedDict(
            [
                (SecretStr("shared-key"), "wrapped-value"),
                ("shared-key", "plain-value"),
                (SecretStr("other-key"), SecretStr("other-secret")),
            ]
        )
        choice = OrderedDict(
            [
                (SecretStr("shared-key"), "wrapped-value"),
                ("shared-key", "plain-value"),
                ("other-key", "other-secret"),
            ]
        )

        class Config(DotEnvConfig):
            items: object = Field(default=default, choices=[choice], sensitive=True)

        config = Config.load_from_dict({})

        assert isinstance(config.items, OrderedDict)
        assert len(config.items) == 3
        assert config.items == default

    def test_secret_key_normalization_does_not_collapse_mapping_entries(self) -> None:
        """Plaintext-equivalent keys cannot make a larger mapping match a smaller choice."""
        default = {SecretStr("shared-key"): "wrapped-value", "shared-key": "plain-value"}

        class Config(DotEnvConfig):
            items: dict[SecretStr, str] = Field(
                default=default,
                choices=[{"shared-key": "plain-value"}],
            )

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({})

        assert_secret_absent_from_chain(
            exc_info.value, "shared-key", "wrapped-value", "plain-value"
        )

    def test_mapping_key_collision_still_unwraps_other_keys_and_values(self) -> None:
        """A key collision does not block secret matching in unaffected entries."""
        default = {
            SecretStr("shared-key"): "wrapped-value",
            "shared-key": "plain-value",
            SecretStr("other-key"): SecretStr("other-secret"),
        }
        choice = {
            SecretStr("shared-key"): "wrapped-value",
            "shared-key": "plain-value",
            "other-key": "other-secret",
        }

        class Config(DotEnvConfig):
            items: dict[SecretStr, SecretStr] = Field(default=default, choices=[choice])

        config = Config.load_from_dict({})

        assert config.items == default

    @pytest.mark.parametrize(
        ("field_type", "container_type"),
        [
            pytest.param(set[SecretStr], set, id="set"),
            pytest.param(frozenset[SecretStr], frozenset, id="frozenset"),
        ],
    )
    def test_secret_normalization_does_not_collapse_set_entries(
        self, field_type: Any, container_type: Any
    ) -> None:
        """Plaintext-equivalent members cannot make a larger set match a smaller choice."""
        default = container_type({SecretStr("shared-value"), "shared-value"})
        choice = container_type({"shared-value"})
        config_cls = type(
            "Config",
            (DotEnvConfig,),
            {
                "__annotations__": {"items": field_type},
                "items": Field(default=default, choices=[choice]),
            },
        )

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({})

        assert_secret_absent_from_chain(exc_info.value, "shared-value")

    @pytest.mark.parametrize(
        ("field_type", "container_type"),
        [
            pytest.param(set[SecretStr], set, id="set"),
            pytest.param(frozenset[SecretStr], frozenset, id="frozenset"),
        ],
    )
    def test_set_collision_still_unwraps_other_members(
        self, field_type: Any, container_type: Any
    ) -> None:
        """A member collision does not block secret matching in unaffected members."""
        default = container_type(
            {SecretStr("shared-value"), "shared-value", SecretStr("other-secret")}
        )
        choice = container_type({SecretStr("shared-value"), "shared-value", "other-secret"})
        config_cls = type(
            "Config",
            (DotEnvConfig,),
            {
                "__annotations__": {"items": field_type},
                "items": Field(default=default, choices=[choice]),
            },
        )

        config = config_cls.load_from_dict({})

        assert cast(Any, config).items == default

    def test_invalid_nested_choice_keeps_secret_values_masked(self) -> None:
        """A mismatched secret collection choice masks choices and value in the error."""

        class Config(DotEnvConfig):
            items: list[SecretStr] = Field(choices=[["alpha", "beta"]])

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"ITEMS": "alpha,gamma"})

        err = exc_info.value
        message = str(err)
        for secret in ("alpha", "beta", "gamma"):
            assert secret not in message
            assert secret not in err.constraint
            assert secret not in err.error_msg
        assert err.constraint == "choices=['<secret>']"
        assert_secret_absent_from_chain(err, "alpha", "beta", "gamma")


class TestDeepAndCyclicChoiceComparison:
    """Deep and cyclic values fail choice validation instead of leaking RecursionError."""

    def test_deep_json_value_not_matching_a_choice_raises_constraint_violation(self) -> None:
        """A deeply nested JSON value raises the established violation without recursing."""

        class Config(DotEnvConfig):
            items: Json[object] = Field(choices=[["leaf"]])

        deep_json = "[" * 1100 + '"leaf"' + "]" * 1100

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"ITEMS": deep_json})

        err = exc_info.value
        assert err.constraint == "choices=[['leaf']]"
        assert "ITEMS" in str(err)

    @pytest.mark.parametrize("case", ["cyclic-default", "cyclic-choice", "both-cyclic"])
    def test_cyclic_default_or_choice_raises_constraint_violation(self, case: str) -> None:
        """A cyclic default or choice reports a choice violation instead of recursing."""
        cyclic: list[object] = []
        cyclic.append(cyclic)
        default: object = cyclic if case in ("cyclic-default", "both-cyclic") else ["leaf"]
        choice: object = cyclic if case in ("cyclic-choice", "both-cyclic") else ["leaf"]

        class Config(DotEnvConfig):
            items: Json[object] = Field(default=default, choices=[choice])

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({})

        err = exc_info.value
        assert "choices=" in err.constraint
        assert "Value must be one of" in str(err)


class TestDsnChoices:
    """Choices validation on DSN fields (BaseDsn is a str subclass)."""

    def test_valid_dsn_choice_loads(self) -> None:
        """A DSN field accepts a value matching a plain-string choice."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field(
                choices=["https://api.example.com", "https://backup.example.com"]
            )

        config = Config.load_from_dict({"API_URL": "https://api.example.com"})

        assert isinstance(config.api_url, HttpUrl)
        assert config.api_url == "https://api.example.com"

    def test_invalid_dsn_choice_masks_password_in_error(self) -> None:
        """An invalid DSN choice lists the choices and redacts the URL password."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field(
                choices=["https://api.example.com", "https://backup.example.com"]
            )

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"API_URL": "https://user:hunter2@evil.example.com"})

        message = str(exc_info.value)
        assert "Value must be one of" in message
        assert "hunter2" not in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")


class TestPlainStrChoices:
    """Regression guard: plain str fields keep plaintext value reporting."""

    def test_invalid_choice_still_reports_plaintext_value(self) -> None:
        """A non-sensitive field's attempted value stays visible in the error."""

        class Config(DotEnvConfig):
            environment: str = Field(choices=["dev", "test", "prod"])

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"ENVIRONMENT": "staging"})

        message = str(exc_info.value)
        assert "Value must be one of: ['dev', 'test', 'prod']" in message
        assert "'staging'" in message


class TestSecretStrDefaultChoices:
    """Choices validation on the str-default coercion path of SecretStr fields."""

    def test_valid_default_loads_as_secretstr(self) -> None:
        """A str default matching a choice is coerced to a SecretStr that passes choices."""

        class Config(DotEnvConfig):
            tier: SecretStr = Field(default="free", choices=["free", "pro"])

        config = Config.load_from_dict({})

        assert isinstance(config.tier, SecretStr)
        assert config.tier.get_secret_value() == "free"
        assert config.tier == SecretStr("free")

    def test_invalid_default_raises_masked(self) -> None:
        """A str default outside the choices raises without echoing the default's plaintext."""

        class Config(DotEnvConfig):
            tier: SecretStr = Field(default="enterprise", choices=["free", "pro"])

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({})

        message = str(exc_info.value)
        assert "Value must be one of: ['free', 'pro']" in message
        assert "enterprise" not in message


class TestSecretStrChoicesFromEnvFile:
    """Choices validation on SecretStr values loaded from .env files."""

    def test_valid_choice_loads_from_env_file(self, tmp_path: Path, monkeypatch) -> None:
        """A .env file value matching a choice loads as a SecretStr via load()."""

        (tmp_path / ".env").write_text("API_KEY=alpha\n")
        monkeypatch.delenv("API_KEY", raising=False)
        monkeypatch.delenv("ENV", raising=False)

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(choices=["alpha", "beta"])

        config = Config.load(env_dir=tmp_path)

        assert isinstance(config.api_key, SecretStr)
        assert config.api_key.get_secret_value() == "alpha"

    def test_invalid_choice_from_env_file_raises_masked(self, tmp_path: Path, monkeypatch) -> None:
        """An invalid .env file value raises without echoing the file's plaintext."""

        (tmp_path / ".env").write_text("API_KEY=hunter2-file-secret\n")
        monkeypatch.delenv("API_KEY", raising=False)
        monkeypatch.delenv("ENV", raising=False)

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(choices=["alpha", "beta"])

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load(env_dir=tmp_path)

        message = str(exc_info.value)
        assert "Value must be one of: ['alpha', 'beta']" in message
        assert "hunter2-file-secret" not in message


class TestOptionalSecretStrChoices:
    """Choices validation on Optional[SecretStr] fields; None skips choices entirely."""

    def test_provided_valid_choice_loads(self) -> None:
        """A provided value matching a choice loads as a SecretStr on an Optional field."""

        class Config(DotEnvConfig):
            api_key: SecretStr | None = Field(choices=["alpha", "beta"])

        config = Config.load_from_dict({"API_KEY": "alpha"})

        assert isinstance(config.api_key, SecretStr)
        assert config.api_key.get_secret_value() == "alpha"

    def test_missing_value_yields_none(self) -> None:
        """A missing value yields None, which never reaches choices validation."""

        class Config(DotEnvConfig):
            api_key: SecretStr | None = Field(choices=["alpha", "beta"])

        config = Config.load_from_dict({})

        assert config.api_key is None

    def test_empty_value_yields_none(self) -> None:
        """An empty value coerces to None and never reaches choices validation."""

        class Config(DotEnvConfig):
            api_key: SecretStr | None = Field(choices=["alpha", "beta"])

        config = Config.load_from_dict({"API_KEY": ""})

        assert config.api_key is None


class TestMixedWrappedChoices:
    """Mixed plain-str and SecretStr-wrapped entries in a choices list."""

    def test_plain_string_entry_matches(self) -> None:
        """A value matching the plain-string entry of a mixed choices list loads."""

        class Config(DotEnvConfig):
            tier: SecretStr = Field(choices=["free", SecretStr("gold")])

        config = Config.load_from_dict({"TIER": "free"})

        assert isinstance(config.tier, SecretStr)
        assert config.tier.get_secret_value() == "free"

    def test_wrapped_entry_matches_by_plaintext(self) -> None:
        """A value matching the wrapped entry's plaintext of a mixed choices list loads."""

        class Config(DotEnvConfig):
            tier: SecretStr = Field(choices=["free", SecretStr("gold")])

        config = Config.load_from_dict({"TIER": "gold"})

        assert isinstance(config.tier, SecretStr)
        assert config.tier.get_secret_value() == "gold"

    def test_error_masks_wrapped_entry_plaintext(self) -> None:
        """A violation on a mixed choices list renders the wrapped choice masked."""

        class Config(DotEnvConfig):
            tier: SecretStr = Field(choices=["free", SecretStr("gold")])

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"TIER": "enterprise"})

        message = str(exc_info.value)
        assert "Value must be one of: ['free', SecretStr('**********')]" in message
        assert "gold" not in message
        assert "enterprise" not in message

    def test_plain_str_field_matches_wrapped_choice(self) -> None:
        """A plain str field accepts the plaintext of a SecretStr-wrapped choice."""

        class Config(DotEnvConfig):
            plan: str = Field(choices=[SecretStr("gold")])

        config = Config.load_from_dict({"PLAN": "gold"})

        assert isinstance(config.plan, str)
        assert config.plan == "gold"


class TestCaseInsensitiveSensitiveChoices:
    """Case-insensitive canonicalization keeps a sensitive field masked."""

    def test_matching_input_normalizes_to_the_declared_choice(self) -> None:
        class Config(DotEnvConfig):
            token: str = Field(choices=["Alpha", "Beta"], case_sensitive=False, sensitive=True)

        config = Config.load_from_dict({"TOKEN": "alpha"})

        assert config.token == "Alpha"
        assert type(config.token) is str

    def test_non_matching_input_stays_masked_in_the_error(self) -> None:
        class Config(DotEnvConfig):
            token: str = Field(choices=["Alpha", "Beta"], case_sensitive=False, sensitive=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"TOKEN": "hunter2-top-secret"})

        err = exc_info.value
        assert "hunter2-top-secret" not in str(err)
        assert "Alpha" not in str(err)
        assert err.constraint == "choices=['<secret>', '<secret>']"


class TestSensitiveChoicesDescribeRedaction:
    """Sensitive choices stay redacted across describe, dotenv, and constraint examples."""

    @pytest.mark.parametrize(
        "choice",
        [
            HttpUrl("https://user:pw@api.example.com"),
            "https://user:pw@api.example.com",
        ],
        ids=["httpurl-instance", "plain-string"],
    )
    def test_dsn_choices_redact_password_across_outputs(self, choice: object) -> None:
        class Config(DotEnvConfig):
            api_url: HttpUrl = Field(choices=[choice])

        table = Config.describe(output_format="table", truncate=False)
        described_json = Config.describe(output_format="json")
        env_example = Config.generate_env_example()
        _, field_info = Config.get_fields()["api_url"]
        valid_examples = generate_constraint_examples(HttpUrl, field_info)["valid"]

        for output in (table, described_json, env_example):
            assert "pw" not in output
            assert "***" in output

        payload = json.loads(described_json)
        assert "pw" not in payload["fields"][0]["constraints"]
        assert "***" in payload["fields"][0]["constraints"]

        assert valid_examples == ["https://user:***@api.example.com"]
        assert all("pw" not in item and "***" in item for item in valid_examples)

    def test_secretstr_instance_choice_masks_across_outputs(self) -> None:
        class Config(DotEnvConfig):
            tier: SecretStr = Field(choices=[SecretStr("gold")])

        table = Config.describe(output_format="table")
        env_example = Config.generate_env_example()
        _, field_info = Config.get_fields()["tier"]
        valid_examples = generate_constraint_examples(SecretStr, field_info)["valid"]

        for output in (table, env_example):
            assert "gold" not in output
            assert "**********" not in output
            assert "<secret>" in output

        assert valid_examples == ["<secret>"]

    def test_sensitive_plain_choices_stay_masked_in_constraint_examples(self) -> None:
        """A sensitive field's plain-string choices mask in constraint examples."""

        class Config(DotEnvConfig):
            token: str = Field(default="hunter2", choices=["hunter2"], sensitive=True)

        config = Config.load_from_dict({})
        assert list(config.iter_sensitive_values()) == ["hunter2"]
        _, field_info = Config.get_fields()["token"]

        examples = generate_constraint_examples(str, field_info)

        assert examples["valid"] == ["<secret>"]
        assert all("hunter2" not in item for item in [*examples["valid"], *examples["invalid"]])

    def test_mixed_secret_enum_choices_stay_masked_in_constraint_examples(self) -> None:
        """A secret-bearing enum's plain member masks in constraint examples too."""

        class Credential(Enum):
            PRIMARY = SecretStr("wrapped-secret")
            FALLBACK = "plain-fallback-secret"

        class Config(DotEnvConfig):
            credential: Credential = Field(
                default=Credential.FALLBACK, choices=[Credential.FALLBACK]
            )

        config = Config.load_from_dict({})
        assert list(config.iter_sensitive_values()) == ["plain-fallback-secret"]
        _, field_info = Config.get_fields()["credential"]

        examples = generate_constraint_examples(Credential, field_info)

        assert examples["valid"] == ["<secret>"]
        assert all(
            "plain-fallback-secret" not in item and "wrapped-secret" not in item
            for item in [*examples["valid"], *examples["invalid"]]
        )

    def test_sensitive_collection_choices_never_render_nested_plaintext(self) -> None:
        """Choices on secret-bearing collections mask their nested string values."""

        class Config(DotEnvConfig):
            tokens: list[SecretStr] = Field(default=["hunter2"], choices=[["hunter2"]])
            credentials: dict[str, SecretStr] = Field(
                default={"key": "hunter2"}, choices=[{"key": "hunter2"}]
            )

        config = Config.load_from_dict({})
        assert list(config.iter_sensitive_values()) == ["hunter2"]
        documents = {
            f"describe {output_format}": Config.describe(output_format=output_format)
            for output_format in ("table", "markdown", "json", "html", "dotenv")
        }
        documents["env example"] = Config.generate_env_example()
        for field_name, field_type in (
            ("tokens", list[SecretStr]),
            ("credentials", dict[str, SecretStr]),
        ):
            field_info = Config.get_fields()[field_name][1]
            documents[f"{field_name} constraint examples"] = repr(
                generate_constraint_examples(field_type, field_info)
            )

        for surface, text in documents.items():
            assert "hunter2" not in text, surface

    def test_secretstr_plain_string_choices_mask_across_all_outputs(self) -> None:
        """Plain-string choices on SecretStr fields mask across describe and examples."""

        class Config(DotEnvConfig):
            token: SecretStr = Field(choices=["hunter2"])
            optional_token: SecretStr | None = Field(choices=["opt-hunter2"])

        documents = {
            f"describe {output_format}": Config.describe(
                output_format=output_format, truncate=False
            )
            for output_format in ("table", "markdown", "json", "html", "dotenv")
        }
        documents["env example"] = Config.generate_env_example()
        for field_name in ("token", "optional_token"):
            field_type, field_info = Config.get_fields()[field_name]
            examples = generate_constraint_examples(field_type, field_info)
            assert examples["valid"] == ["<secret>"], field_name
            documents[f"{field_name} constraint examples"] = repr(examples)

        for surface, text in documents.items():
            assert "hunter2" not in text, surface
            assert "opt-hunter2" not in text, surface
            expected_mask = "&lt;secret&gt;" if surface == "describe html" else "<secret>"
            assert expected_mask in text, surface

    def test_scalar_choice_on_secretstr_collection_masks_across_all_outputs(self) -> None:
        """Scalar string choices on list[SecretStr] mask across describe and examples."""

        class Config(DotEnvConfig):
            tokens: list[SecretStr] = Field(choices=["hunter2"])

        documents = {
            f"describe {output_format}": Config.describe(
                output_format=output_format, truncate=False
            )
            for output_format in ("table", "markdown", "json", "html", "dotenv")
        }
        documents["env example"] = Config.generate_env_example()
        _, field_info = Config.get_fields()["tokens"]
        examples = generate_constraint_examples(list[SecretStr], field_info)
        assert examples["valid"] == ["<secret>"]
        documents["constraint examples"] = repr(examples)

        for surface, text in documents.items():
            assert "hunter2" not in text, surface
            expected_mask = "&lt;secret&gt;" if surface == "describe html" else "<secret>"
            assert expected_mask in text, surface


class TestSensitiveChoicesErrorRedaction:
    """ConstraintViolationError redacts sensitive and DSN choices in constraint and message."""

    def test_dsn_choice_credential_never_reaches_the_error_message(self) -> None:
        """A plain-string DSN choice redacts its password in constraint and error message."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field(choices=["https://user:pw-secret@api.example.com"])

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"API_URL": "https://example.com"})

        err = exc_info.value
        message = str(err)
        assert "pw-secret" not in message
        assert "pw-secret" not in err.constraint
        assert "pw-secret" not in err.error_msg
        assert err.constraint == "choices=['https://user:***@api.example.com']"
        assert "choices=['https://user:***@api.example.com']" in message

    def test_sensitive_field_choices_never_reach_the_error_message(self) -> None:
        """A sensitive=True field masks declared choices in constraint and error message."""

        class Config(DotEnvConfig):
            token: str = Field(sensitive=True, choices=["s3cret-one", "s3cret-two"])

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"TOKEN": "wrong"})

        err = exc_info.value
        message = str(err)
        for secret in ("s3cret-one", "s3cret-two", "wrong"):
            assert secret not in message
            assert secret not in err.constraint
            assert secret not in err.error_msg
        assert err.constraint == "choices=['<secret>', '<secret>']"

    @pytest.mark.parametrize(
        ("field_type", "choices", "bad_default", "secret"),
        [
            pytest.param(
                list[SecretStr],
                [["list-secret"]],
                ["wrong"],
                "list-secret",
                id="list-secretstr",
            ),
            pytest.param(
                dict[str, SecretStr],
                [{"key": "dict-secret"}],
                {"key": "wrong"},
                "dict-secret",
                id="dict-secretstr",
            ),
            pytest.param(
                list[HttpUrl],
                [["https://user:url-secret@api.example.com"]],
                ["https://other.example.com"],
                "url-secret",
                id="list-httpurl",
            ),
        ],
    )
    def test_sensitive_collection_choices_never_reach_the_error_message(
        self,
        field_type: object,
        choices: list[object],
        bad_default: object,
        secret: str,
    ) -> None:
        """Collection choices on sensitive-typed fields mask nested secrets in errors."""
        config_cls = type(
            "Config",
            (DotEnvConfig,),
            {
                "__annotations__": {"items": field_type},
                "items": Field(default=bad_default, choices=choices),
            },
        )

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({})

        err = exc_info.value
        message = str(err)
        assert secret not in message
        assert secret not in err.constraint
        assert secret not in err.error_msg
        assert err.constraint == "choices=['<secret>']"

    def test_scalar_url_choice_on_dsn_list_redacts_in_error_and_masks_in_docs(
        self,
    ) -> None:
        """A scalar URL string choice on list[HttpUrl] redacts passwords in errors and masks in docs."""

        class Config(DotEnvConfig):
            urls: list[HttpUrl] = Field(choices=["https://user:list-url-secret@api.example.com"])

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"URLS": "https://other.example.com"})

        err = exc_info.value
        assert "list-url-secret" not in str(err)
        assert err.constraint == "choices=['https://user:***@api.example.com']"

        table = Config.describe(output_format="table", truncate=False)
        assert "list-url-secret" not in table
        assert "<secret>" in table

    def test_secret_bearing_enum_choice_masks_plain_member_in_error(self) -> None:
        """A secret-bearing enum's plain-string member does not leak in ConstraintViolationError."""

        class Credential(Enum):
            PRIMARY = SecretStr("wrapped-secret")
            FALLBACK = "plain-enum-secret"

        class Config(DotEnvConfig):
            credential: Credential = Field(choices=[Credential.FALLBACK])

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"CREDENTIAL": "PRIMARY"})

        err = exc_info.value
        assert "plain-enum-secret" not in str(err)
        assert err.constraint == "choices=['<secret>']"

    def test_validate_field_rejects_non_bool_sensitive_before_none_return(self) -> None:
        invalid: Any = ["hunter2"]

        with pytest.raises(TypeError) as exc_info:
            validate_field("value", None, FieldInfo(), "VALUE", sensitive=invalid)

        message = str(exc_info.value)
        assert "sensitive" in message
        assert "list" in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")


def _build_unresolved_aliases() -> dict[str, Any]:
    """Build string-bodied and cyclic PEP 695 aliases from source.

    Type checkers reject intentionally cyclic or string-bodied alias bodies, so
    constructing them in a local namespace keeps the runtime contract tested
    without silencing real checker diagnostics elsewhere.
    """
    namespace: dict[str, Any] = {"Annotated": Annotated, "HttpUrl": HttpUrl, "Json": Json}
    exec(
        'type Cyc = "Cyc | HttpUrl"\n'
        "type Ann = \"Annotated[HttpUrl, 'm']\"\n"
        "type DirectCycle = DirectCycle\n"
        "json_Cyc = Json[Cyc]\n"
        "json_Ann = Json[Ann]\n",
        namespace,
    )
    return namespace


_UNRESOLVED_ALIASES = _build_unresolved_aliases()


class TestUnresolvedAliasChoiceRedaction:
    """String-bodied and unresolvable type aliases fail closed across every surface."""

    @pytest.mark.parametrize(
        "alias_name", ["Cyc", "Ann"], ids=["string-cyclic", "string-annotated"]
    )
    def test_string_bodied_alias_fails_closed_across_docs_examples_and_errors(
        self, alias_name: str
    ) -> None:
        alias = _UNRESOLVED_ALIASES[alias_name]
        secret_choice = "https://user:pw-secret@api.example.com"

        assert contains_sensitive_type(alias) is True
        assert is_sensitive_type(alias) is True
        assert contains_sensitive_type(_UNRESOLVED_ALIASES[f"json_{alias_name}"]) is True

        config_cls = type(
            "Config",
            (DotEnvConfig,),
            {
                "__annotations__": {"endpoint": alias},
                "endpoint": Field(choices=[secret_choice]),
            },
        )
        _, field_info = config_cls.get_fields()["endpoint"]

        for output_format in ("table", "markdown", "json", "html", "dotenv"):
            with pytest.raises(TypeAliasResolutionError) as desc_exc:
                config_cls.describe(output_format=output_format)
            assert "pw-secret" not in str(desc_exc.value)

        with pytest.raises(TypeAliasResolutionError) as example_exc:
            config_cls.generate_env_example()
        assert "pw-secret" not in str(example_exc.value)

        with pytest.raises(TypeAliasResolutionError) as constraint_ex_exc:
            generate_constraint_examples(alias, field_info)
        assert "pw-secret" not in str(constraint_ex_exc.value)

        with pytest.raises(ConstraintViolationError) as err_exc:
            validate_field(
                "endpoint",
                "https://other.example.com",
                field_info,
                "ENDPOINT",
                field_type=alias,
            )

        err = err_exc.value
        assert "pw-secret" not in str(err)
        assert "pw-secret" not in err.constraint
        assert "pw-secret" not in err.error_msg
        assert err.constraint == "choices=['<secret>']"

    def test_cyclic_alias_resolution_error_fails_closed_in_constraint_violation_error(
        self,
    ) -> None:
        direct_cycle = _UNRESOLVED_ALIASES["DirectCycle"]
        field_info = FieldInfo(choices=["https://user:pw-secret@api.example.com"])

        with pytest.raises(ConstraintViolationError) as exc_info:
            validate_field(
                "endpoint",
                "https://other.example.com",
                field_info,
                "ENDPOINT",
                field_type=direct_cycle,
            )

        err = exc_info.value
        assert "pw-secret" not in str(err)
        assert "pw-secret" not in err.constraint
        assert "pw-secret" not in err.error_msg
        assert err.constraint == "choices=['<secret>']"

    @pytest.mark.parametrize(
        "annotation",
        [
            pytest.param(ForwardRef("HttpUrl"), id="forward-ref"),
            pytest.param("Annotated[HttpUrl, 'm']", id="raw-string"),
        ],
    )
    def test_bare_unresolved_forward_reference_fails_closed(self, annotation: Any) -> None:
        field_info = FieldInfo(choices=["https://user:pw-secret@api.example.com"])

        assert contains_sensitive_type(annotation) is True
        assert is_sensitive_type(annotation) is True

        constraints = format_constraints(field_info, field_type=annotation)
        assert constraints == "choices=[<secret>]"
        assert "pw-secret" not in constraints

        examples = generate_constraint_examples(annotation, field_info)
        assert examples["valid"] == ["<secret>"]
        assert all("pw-secret" not in item for item in examples["valid"])

        with pytest.raises(ConstraintViolationError) as exc_info:
            validate_field(
                "endpoint",
                "https://other.example.com",
                field_info,
                "ENDPOINT",
                field_type=annotation,
            )
        assert "pw-secret" not in str(exc_info.value)
        assert exc_info.value.constraint == "choices=['<secret>']"

    def test_annotated_non_sensitive_string_metadata_stays_non_sensitive(self) -> None:
        annotation = Annotated[str, "plain-metadata"]
        field_info = FieldInfo(choices=["dev", "prod"])

        assert contains_sensitive_type(annotation) is False
        assert format_constraints(field_info, field_type=annotation) == "choices=[dev, prod]"
        assert generate_constraint_examples(annotation, field_info)["valid"] == ["dev", "prod"]
