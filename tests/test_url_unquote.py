"""Tests for the url_unquote SecretStr option and url_unquote_secrets setting."""

import pytest

from dotenvmodel import DotEnvConfig, Field, Required
from dotenvmodel.fields import FieldInfo
from dotenvmodel.types import SecretStr


class TestUrlUnquote:
    """Test url_unquote parameter functionality."""

    def test_secretstr_url_unquote_default_true(self) -> None:
        """Test that url_unquote defaults to True for SecretStr."""

        class Config(DotEnvConfig):
            password: SecretStr = Field()

        # Password with percent-encoded special chars: "my@pass:word"
        config = Config.load_from_dict({"PASSWORD": "my%40pass%3Aword"})

        assert config.password.get_secret_value() == "my@pass:word"

    def test_secretstr_url_unquote_explicit_true(self) -> None:
        """Test that url_unquote=True decodes percent-encoded values."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(url_unquote=True)

        # API key with special chars: "key@123:456/789"
        config = Config.load_from_dict({"API_KEY": "key%40123%3A456%2F789"})

        assert config.api_key.get_secret_value() == "key@123:456/789"

    def test_secretstr_url_unquote_false(self) -> None:
        """Test that url_unquote=False preserves percent-encoded values."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(url_unquote=False)

        # API key should remain encoded
        config = Config.load_from_dict({"API_KEY": "key%40123%3A456"})

        assert config.api_key.get_secret_value() == "key%40123%3A456"

    def test_secretstr_url_unquote_with_slash(self) -> None:
        """Test decoding slash character in SecretStr."""

        class Config(DotEnvConfig):
            token: SecretStr = Field()

        # Token with slash: "abc/def/ghi"
        config = Config.load_from_dict({"TOKEN": "abc%2Fdef%2Fghi"})

        assert config.token.get_secret_value() == "abc/def/ghi"

    def test_secretstr_url_unquote_with_plus(self) -> None:
        """Test that plus sign is preserved (unquote doesn't convert + to space)."""

        class Config(DotEnvConfig):
            password: SecretStr = Field()

        # Plus signs are not converted to spaces by unquote()
        config = Config.load_from_dict({"PASSWORD": "my+password"})

        # unquote() preserves + as-is (use unquote_plus() for space conversion)
        assert config.password.get_secret_value() == "my+password"

    def test_secretstr_url_unquote_with_equals(self) -> None:
        """Test decoding equals sign in SecretStr."""

        class Config(DotEnvConfig):
            token: SecretStr = Field()

        # Token with equals: "key=value"
        config = Config.load_from_dict({"TOKEN": "key%3Dvalue"})

        assert config.token.get_secret_value() == "key=value"

    def test_secretstr_url_unquote_already_decoded(self) -> None:
        """Test that already-decoded values work fine."""

        class Config(DotEnvConfig):
            password: SecretStr = Field()

        # Password without encoding
        config = Config.load_from_dict({"PASSWORD": "plain-password-123"})

        assert config.password.get_secret_value() == "plain-password-123"

    def test_secretstr_url_unquote_mixed_encoded_decoded(self) -> None:
        """Test mix of encoded and plain characters."""

        class Config(DotEnvConfig):
            token: SecretStr = Field()

        # Mix: "user@example.com"
        config = Config.load_from_dict({"TOKEN": "user%40example.com"})

        assert config.token.get_secret_value() == "user@example.com"

    def test_secretstr_url_unquote_false_preserves_literal(self) -> None:
        """Test that url_unquote=False preserves literal values unchanged."""

        class Config(DotEnvConfig):
            raw_value: SecretStr = Field(url_unquote=False)

        # Should be stored exactly as provided
        config = Config.load_from_dict({"RAW_VALUE": "literal@value"})

        assert config.raw_value.get_secret_value() == "literal@value"

    def test_secretstr_url_unquote_unicode(self) -> None:
        """Test decoding unicode characters."""

        class Config(DotEnvConfig):
            password: SecretStr = Field()

        # Password with unicode: "café"
        config = Config.load_from_dict({"PASSWORD": "caf%C3%A9"})

        assert config.password.get_secret_value() == "café"

    def test_secretstr_url_unquote_empty_string_optional(self) -> None:
        """Test that empty string returns None for optional SecretStr."""

        class Config(DotEnvConfig):
            token: SecretStr | None = Field()

        config = Config.load_from_dict({"TOKEN": ""})

        # Empty string for non-str types (including SecretStr) returns None
        assert config.token is None

    def test_secretstr_url_unquote_special_chars_combination(self) -> None:
        """Test combination of multiple special characters."""

        class Config(DotEnvConfig):
            password: SecretStr = Field()

        # Password: "p@ss:w/rd!#$"
        config = Config.load_from_dict({"PASSWORD": "p%40ss%3Aw%2Frd%21%23%24"})

        assert config.password.get_secret_value() == "p@ss:w/rd!#$"


class TestUrlUnquoteClassLevelDefault:
    """`url_unquote_secrets` sets the default for every SecretStr field on a class."""

    def test_class_level_false_leaves_percent_encoded_secret_untouched(self) -> None:
        """url_unquote_secrets=False stops decoding for fields that do not opt in."""

        class Config(DotEnvConfig):
            url_unquote_secrets = False

            api_key: SecretStr = Field()

        config = Config.load_from_dict({"API_KEY": "key%40123%3A456"})

        assert config.api_key.get_secret_value() == "key%40123%3A456"

    def test_class_level_false_applies_to_required_fields(self) -> None:
        """A required SecretStr field with no Field() arguments inherits the setting."""

        class Config(DotEnvConfig):
            url_unquote_secrets = False

            api_key: SecretStr = Required

        config = Config.load_from_dict({"API_KEY": "key%40123"})

        assert config.api_key.get_secret_value() == "key%40123"

    def test_class_level_true_decodes(self) -> None:
        """url_unquote_secrets=True is the documented default behaviour."""

        class Config(DotEnvConfig):
            url_unquote_secrets = True

            api_key: SecretStr = Field()

        config = Config.load_from_dict({"API_KEY": "key%40123"})

        assert config.api_key.get_secret_value() == "key@123"

    def test_class_default_is_true(self) -> None:
        """The base class keeps URL-unquoting on, so existing users see no change."""
        assert DotEnvConfig.url_unquote_secrets is True

    def test_field_true_beats_class_level_false(self) -> None:
        """Field(url_unquote=True) decodes even when the class opted out."""

        class Config(DotEnvConfig):
            url_unquote_secrets = False

            pinned: SecretStr = Field(url_unquote=True)
            inherited: SecretStr = Field()

        config = Config.load_from_dict({"PINNED": "a%2Fb", "INHERITED": "a%2Fb"})

        assert config.pinned.get_secret_value() == "a/b"
        assert config.inherited.get_secret_value() == "a%2Fb"

    def test_field_false_beats_class_level_true(self) -> None:
        """Field(url_unquote=False) preserves encoding despite a class-level True."""

        class Config(DotEnvConfig):
            url_unquote_secrets = True

            opaque: SecretStr = Field(url_unquote=False)
            inherited: SecretStr = Field()

        config = Config.load_from_dict({"OPAQUE": "a%2Fb", "INHERITED": "a%2Fb"})

        assert config.opaque.get_secret_value() == "a%2Fb"
        assert config.inherited.get_secret_value() == "a/b"

    def test_setting_is_inherited_by_a_subclass(self) -> None:
        """A subclass keeps its parent's setting without restating it."""

        class Base(DotEnvConfig):
            url_unquote_secrets = False

        class Child(Base):
            api_key: SecretStr = Field()

        config = Child.load_from_dict({"API_KEY": "a%2Fb"})

        assert config.api_key.get_secret_value() == "a%2Fb"

    def test_subclass_setting_overrides_parent_for_inherited_field(self) -> None:
        """An inherited field resolves against the subclass, not its defining class."""

        class Base(DotEnvConfig):
            url_unquote_secrets = False

            api_key: SecretStr = Field()

        class Child(Base):
            url_unquote_secrets = True

        # Load Base before Child so resolving Base's False default against the
        # shared FieldInfo would corrupt Child if with_class_defaults() mutated in place.
        parent = Base.load_from_dict({"API_KEY": "a%2Fb"})
        config = Child.load_from_dict({"API_KEY": "a%2Fb"})

        assert parent.api_key.get_secret_value() == "a%2Fb"
        assert config.api_key.get_secret_value() == "a/b"

    def test_parent_setting_reaches_nested_fields_unless_overridden(self) -> None:
        """A nested section inherits the parent setting unless it declares its own."""

        class Inheriting(DotEnvConfig):
            env_prefix = "INHERITING_"
            api_key: SecretStr = Field()

        class Overriding(DotEnvConfig):
            env_prefix = "OVERRIDING_"
            url_unquote_secrets = True
            api_key: SecretStr = Field()

        class Outer(DotEnvConfig):
            url_unquote_secrets = False

            own: SecretStr = Field()
            inheriting: Inheriting = Field()
            overriding: Overriding = Field()

        config = Outer.load_from_dict(
            {
                "OWN": "a%2Fb",
                "INHERITING_API_KEY": "a%2Fb",
                "OVERRIDING_API_KEY": "a%2Fb",
            }
        )

        assert config.own.get_secret_value() == "a%2Fb"
        assert config.inheriting.api_key.get_secret_value() == "a%2Fb"
        assert config.overriding.api_key.get_secret_value() == "a/b"

    def test_nested_declaration_overrides_parent_true(self) -> None:
        """A nested class declaring False keeps its secrets percent-encoded."""

        class Inner(DotEnvConfig):
            env_prefix = "INNER_"
            url_unquote_secrets = False
            api_key: SecretStr = Field()

        class Outer(DotEnvConfig):
            url_unquote_secrets = True
            inner: Inner = Field()

        config = Outer.load_from_dict({"INNER_API_KEY": "a%2Fb"})

        assert config.inner.api_key.get_secret_value() == "a%2Fb"

    def test_parent_setting_reaches_three_levels(self) -> None:
        """The setting propagates through nested sections that declare nothing."""

        class Leaf(DotEnvConfig):
            env_prefix = "LEAF_"
            api_key: SecretStr = Field()

        class Middle(DotEnvConfig):
            env_prefix = "MID_"
            leaf: Leaf = Field()

        class Root(DotEnvConfig):
            url_unquote_secrets = False
            middle: Middle = Field()

        config = Root.load_from_dict({"LEAF_API_KEY": "a%2Fb"})

        assert config.middle.leaf.api_key.get_secret_value() == "a%2Fb"

    def test_inherited_setting_still_yields_to_a_field_pin(self) -> None:
        """Field(url_unquote=True) decodes despite the inherited opt-out."""

        class Inner(DotEnvConfig):
            env_prefix = "INNER_"
            inherited: SecretStr = Field()
            pinned: SecretStr = Field(url_unquote=True)

        class Outer(DotEnvConfig):
            url_unquote_secrets = False
            inner: Inner = Field()

        config = Outer.load_from_dict({"INNER_INHERITED": "a%2Fb", "INNER_PINNED": "a%2Fb"})

        assert config.inner.inherited.get_secret_value() == "a%2Fb"
        assert config.inner.pinned.get_secret_value() == "a/b"

    def test_applies_through_the_process_environment_load_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The setting reaches a real `load()`, not just `load_from_dict()`."""

        class Config(DotEnvConfig):
            url_unquote_secrets = False

            api_key: SecretStr = Field()

        monkeypatch.setenv("API_KEY", "key%40123")
        config = Config.load()

        assert config.api_key.get_secret_value() == "key%40123"

    def test_not_discovered_as_a_field(self) -> None:
        """The metaclass must not turn the class setting into an env-var field."""

        class Config(DotEnvConfig):
            url_unquote_secrets = False

            api_key: SecretStr = Field()

        assert "url_unquote_secrets" not in Config.get_fields()
        assert Config.url_unquote_secrets is False


@pytest.mark.parametrize("bad_value", ["false", 0], ids=["str", "int"])
def test_url_unquote_secrets_rejects_non_bool_at_class_definition(bad_value: object) -> None:
    """A non-bool class setting fails where it is written, not at load time."""
    with pytest.raises(TypeError) as exc_info:

        class Config(DotEnvConfig):
            url_unquote_secrets = bad_value  # pyright: ignore[reportAssignmentType]  # ty: ignore[invalid-assignment]

    assert "url_unquote_secrets" in str(exc_info.value)
    assert "bool" in str(exc_info.value).lower()


class TestUrlUnquoteFieldOption:
    """The `Field(url_unquote=...)` tri-state option."""

    def test_unset_keeps_a_public_bool_on_field_info(self) -> None:
        """FieldInfo.url_unquote never reads None, so introspection stays typed."""

        assert FieldInfo(url_unquote=None).url_unquote is True
        assert FieldInfo().url_unquote is True
        assert FieldInfo(url_unquote=False).url_unquote is False

    def test_assigning_the_public_bool_on_a_snapshot_does_not_change_load(self) -> None:
        """The setter validates a snapshot copy without pinning the declared field."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field()

        snapshot = Config.get_fields()["api_key"][1]
        snapshot.url_unquote = False

        assert snapshot.url_unquote is False
        assert Config.get_fields()["api_key"][1].url_unquote is True

        config = Config.load_from_dict({"API_KEY": "a%2Fb"})

        assert config.api_key.get_secret_value() == "a/b"

    def test_assigning_the_public_bool_on_a_live_declaration_pins_the_field(self) -> None:
        """The setter pins a declaration before it is used as a class field."""
        declaration = Field()
        declaration.url_unquote = False

        class Config(DotEnvConfig):
            url_unquote_secrets = True

            api_key: SecretStr = declaration

        config = Config.load_from_dict({"API_KEY": "a%2Fb"})

        assert config.api_key.get_secret_value() == "a%2Fb"

    @pytest.mark.parametrize(
        "bad_value",
        [None, "false", 0, 1],
        ids=["none", "truthy-str", "int-zero", "int-one"],
    )
    def test_setter_rejects_non_bool_and_preserves_inheritance(self, bad_value: object) -> None:
        """Runtime assignment via get_fields() rejects every non-bool without mutating state."""

        class Config(DotEnvConfig):
            url_unquote_secrets = False

            api_key: SecretStr = Field()

        field_info = Config.get_fields()["api_key"][1]

        with pytest.raises(TypeError) as exc_info:
            field_info.url_unquote = bad_value  # type: ignore[assignment]  # ty: ignore[invalid-assignment]

        assert "url_unquote" in str(exc_info.value)
        assert "bool" in str(exc_info.value).lower()
        # Failed assignment must neither alter the stored value nor break class inheritance.
        assert field_info.url_unquote is True
        config = Config.load_from_dict({"API_KEY": "a%2Fb"})
        assert config.api_key.get_secret_value() == "a%2Fb"

    @pytest.mark.parametrize("bad_value", ["false", 0], ids=["str", "int"])
    def test_non_bool_rejected(self, bad_value: object) -> None:
        """A non-bool option would read as truthy; reject it at Field() time."""
        with pytest.raises(TypeError) as exc_info:
            Field(url_unquote=bad_value)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        assert "url_unquote" in str(exc_info.value)
        assert "bool" in str(exc_info.value).lower()
