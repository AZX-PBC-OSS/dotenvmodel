"""Lazy Pydantic v2 core-schema hooks for dotenvmodel's public types.

Pydantic is an optional integration, never a runtime dependency. Nothing in
this module imports :mod:`pydantic` or :mod:`pydantic_core` at module import
time: the imports live inside the builders, and the builders run only from the
``__get_pydantic_core_schema__`` / ``__get_pydantic_json_schema__`` hooks that
Pydantic itself calls while assembling a ``BaseModel``. Importing
``dotenvmodel``, ``SecretStr``, ``BaseDsn``, or ``DotEnvConfig`` therefore never
pulls Pydantic into the process.

The hooks keep dotenvmodel's runtime contracts intact while making the types
first-class Pydantic fields: Python-mode dumps keep the live wrapper instances,
JSON-mode dumps mask secrets and round-trip DSNs losslessly, and validation
errors raised inside these hooks never carry a secret or DSN password in their
message, echoed input, or chained cause. A validator the host model composes
after the type runs on the input Pydantic itself received, which is why such a
model owns that echo: ``ConfigDict(hide_input_in_errors=True)`` keeps it out of
the rendered message and ``errors(include_input=False)`` out of the structured
form (see the Pydantic integration notes in ``docs/guides/types.md``).
"""

from __future__ import annotations

import traceback
from collections.abc import Mapping
from decimal import Decimal
from enum import Enum
from functools import partial
from pathlib import Path
from types import UnionType
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal, Union, cast, get_args, get_origin

from dotenvmodel._constants import SENSITIVE_MASK
from dotenvmodel._overrides import validated_overrides
from dotenvmodel._redaction import redact_url_password
from dotenvmodel._schema import resolve_nested_section
from dotenvmodel._typing import is_optional_type, resolve_type_aliases
from dotenvmodel.coercion import _is_empty_tuple_annotation
from dotenvmodel.exceptions import (
    ConstraintViolationError,
    DotEnvModelError,
    MissingFieldError,
    MultipleValidationErrors,
    TypeAliasResolutionError,
    TypeCoercionError,
    UnknownFieldError,
    ValidationError,
    _format_field_type,
    _raise_without_context,
)
from dotenvmodel.fields import FieldInfo
from dotenvmodel.types import (
    _NOT_JSON,
    BaseDsn,
    SecretStr,
    _json_inner_type,
    _uses_builtin_dsn_validation,
    contains_sensitive_type,
    is_field_sensitive,
)

if TYPE_CHECKING:
    from pydantic import (
        GetCoreSchemaHandler,
        GetJsonSchemaHandler,
        SerializationInfo,
        SerializerFunctionWrapHandler,
    )
    from pydantic.json_schema import JsonSchemaValue
    from pydantic_core import CoreSchema

    from dotenvmodel.config import DotEnvConfig

# Sentinel for a field whose attribute is absent on a bare or partial instance.
_MISSING = object()
_SERIALIZATION_JSON_SCHEMA_KEY: Final = "_dotenvmodel_serialization_schema"


class _RedactedTextInput(str):
    """Input to a text-based secret type whose displayed form is the shared mask.

    Pydantic echoes rejected input in a ``ValidationError``. Validation runs on
    this wrapper rather than the original value, so a password or API key cannot
    surface through Pydantic's ``input_value`` even when the value has the wrong
    type or a ``SecretStr`` subclass or DSN constructor rejects it. ``raw`` keeps
    the untouched input for construction or type rejection. This covers every
    error these hooks raise; a validator composed outside the type runs after the
    hook succeeds and reports its own failure against the model input instead.
    """

    __slots__ = ("raw",)

    def __new__(cls, raw: object) -> _RedactedTextInput:
        instance = str.__new__(cls, SENSITIVE_MASK)
        instance.raw = raw
        return instance


class _RedactedConfigInput:
    """A config mapping or instance whose displayed form hides every field value.

    A failed config validation is reported by Pydantic with the ``input`` it
    received. Either shape can hold plaintext secrets (a ``str`` field declared
    ``sensitive=True``, or any field a caller assigned before loading), so
    validation runs on this wrapper and Pydantic echoes a value-free placeholder
    instead of the mapping or the instance's ``repr``. ``raw`` holds the real
    input only for the duration of one validation.
    """

    __slots__ = ("_label", "raw")

    def __init__(self, raw: object, *, label: str = "<redacted config mapping>") -> None:
        self.raw = raw
        self._label = label

    def __repr__(self) -> str:
        return self._label


def _construct_secret_str(cls: type[SecretStr], value: object) -> SecretStr:
    """Validate *value* into an instance of *cls*, keeping errors secret-free."""
    if isinstance(value, cls):
        return value
    if isinstance(value, _RedactedTextInput):
        raw = value.raw
        # Detach the original before any branch can raise into Pydantic's
        # structured error input, including the wrong-type rejection below.
        del value.raw
    else:
        raw = value
    if not isinstance(raw, str):
        _raise_without_context(ValueError(f"{cls.__name__} must be constructed from str"))
    try:
        return cls(raw)
    except (TypeError, ValueError):
        # A subclass constructor may quote the secret in its failure
        # diagnostic. The value is secret by contract, so drop both the
        # message and the chained cause.
        _raise_without_context(ValueError(f"{cls.__name__} rejected the supplied value"))


def secret_str_core_schema(cls: type[SecretStr]) -> CoreSchema:
    """Build the Pydantic core schema for ``SecretStr`` and its subclasses.

    Accepts an instance of ``cls`` or a ``str`` (constructed through ``cls``)
    and preserves the wrapper in Python mode. JSON serialization always emits
    the shared mask, in both a ``model_dump(mode="json")`` dict and
    ``model_dump_json()``. Wrapping in ``lax_or_strict_schema`` lets Pydantic
    apply ``Field(strict=True)`` / ``StringConstraints(strict=True)`` cleanly,
    while ``SecretStr.__len__`` enables ``min_length`` and ``max_length``.
    """
    from pydantic_core import core_schema

    def redact_input(value: object) -> object:
        if isinstance(value, cls):
            return value
        return _RedactedTextInput(value)

    chain = core_schema.chain_schema(
        [
            core_schema.no_info_plain_validator_function(
                redact_input,
                json_schema_input_schema=core_schema.str_schema(),
            ),
            core_schema.no_info_after_validator_function(
                partial(_construct_secret_str, cls),
                core_schema.any_schema(),
                serialization=core_schema.plain_serializer_function_ser_schema(
                    lambda _value: SENSITIVE_MASK,
                    when_used="json-unless-none",
                    return_schema=core_schema.str_schema(),
                ),
            ),
        ]
    )
    return core_schema.lax_or_strict_schema(lax_schema=chain, strict_schema=chain)


def secret_str_json_schema() -> dict[str, Any]:
    """Return the JSON Schema describing a serialized ``SecretStr`` field."""
    return {"type": "string", "format": "password", "writeOnly": True}


def dsn_core_schema(cls: type[BaseDsn]) -> CoreSchema:
    """Build the Pydantic core schema for ``BaseDsn`` and its subclasses.

    Validation constructs the concrete ``cls`` so ``HttpUrl``, ``PostgresDsn``,
    ``RedisDsn``, and custom subclasses all enforce their own rules. The parsed
    wrapper is preserved in Python mode and serialized as its raw, usable string
    in JSON mode, matching Pydantic's URL types and ``BaseDsn``'s own
    ``str`` semantics.
    """
    from pydantic_core import core_schema

    def redact_input(value: object) -> object:
        if isinstance(value, cls):
            return value
        return _RedactedTextInput(value)

    chain = core_schema.chain_schema(
        [
            core_schema.no_info_plain_validator_function(
                redact_input,
                json_schema_input_schema=core_schema.str_schema(),
            ),
            core_schema.no_info_after_validator_function(
                partial(_construct_dsn, cls),
                core_schema.any_schema(),
                serialization=core_schema.plain_serializer_function_ser_schema(
                    _dsn_as_string,
                    when_used="json-unless-none",
                    return_schema=core_schema.str_schema(),
                ),
            ),
        ]
    )
    return core_schema.lax_or_strict_schema(lax_schema=chain, strict_schema=chain)


def _dsn_as_string(value: BaseDsn) -> str:
    """Serialize a DSN to the raw connection string, without its ``repr`` redaction."""
    return str.__str__(value)


def _construct_dsn(cls: type[BaseDsn], value: object) -> BaseDsn:
    """Validate *value* into an instance of *cls*, keeping the cause secret-free."""
    if isinstance(value, cls):
        return value
    if isinstance(value, _RedactedTextInput):
        raw = value.raw
        # The wrong-type rejection below must release the original just as a
        # constructor failure does: Pydantic retains the wrapper as error input.
        del value.raw
    else:
        raw = value
    if not isinstance(raw, str):
        _raise_without_context(
            ValueError(f"{cls.__name__} must be validated from a string or instance")
        )
    # Classify before construction so a hook that deletes itself before raising
    # cannot change the answer. Only an exact `str` input and an exact
    # `ValueError` from a subclass that leaves the built-in validation path
    # untouched may surface its fixed, credential-free message; every other
    # rejection stays generic and its chain is detached.
    preserve_diagnostic = type(raw) is str and _uses_builtin_dsn_validation(cls)
    try:
        return cls(raw)
    except (TypeError, ValueError) as exc:
        message = (
            redact_url_password(str(exc))
            if preserve_diagnostic and type(exc) is ValueError
            else f"Invalid {cls.__name__} value"
        )
        _raise_without_context(ValueError(message))


def dsn_json_schema() -> dict[str, Any]:
    """Return the JSON Schema describing a serialized DSN field."""
    return {"type": "string", "format": "uri"}


def _is_missing_section_error(exc: MissingFieldError) -> bool:
    """True when *exc* reports an absent required optional nested section."""
    if exc.field_type is None:
        return False
    try:
        return resolve_nested_section(exc.field_type) is not None
    except TypeAliasResolutionError:
        return False


def _validate_loaded_instance(
    instance: DotEnvConfig,
    *,
    root_cls: type[DotEnvConfig],
    path: tuple[str, ...],
    seen: set[int],
) -> None:
    """Reject an unloaded config instance or an unloaded declared nested section.

    Only the internal ``_loaded`` flag is consulted: a subclass may declare a
    schema field named ``is_loaded``, which shadows the public property.

    The walk follows the class's declared nested sections rather than the
    instance's attributes, so ``None`` for an optional section and any other
    non-section value are simply not descended into. ``seen`` holds the ids of
    the instances already visited, so a section graph that references itself
    terminates instead of recursing without bound.
    """
    child: object = _MISSING
    try:
        instance_id = id(instance)
        if instance_id in seen:
            return
        seen.add(instance_id)
        if not instance._loaded:
            if not path:
                name = type(instance).__name__
                _raise_without_context(
                    ValueError(
                        f"{name} instance is not loaded; load it with {name}.load() or "
                        f"{name}.load_from_dict(), or pass a configuration mapping"
                    )
                )
            _raise_without_context(
                ValueError(
                    f"{root_cls.__name__} nested section {'.'.join(path)!r} is not loaded; "
                    "load it before passing it to Pydantic"
                )
            )
        for field_name, (field_type, _field_info) in type(instance)._fields.items():
            section = resolve_nested_section(field_type)
            if section is None:
                continue
            section_cls, _optional = section
            child = getattr(instance, field_name, _MISSING)
            if isinstance(child, section_cls):
                _validate_loaded_instance(
                    child,
                    root_cls=root_cls,
                    path=(*path, field_name),
                    seen=seen,
                )
    finally:
        # Pydantic retains these traceback frames in its structured error.
        del instance, child


def _format_mapping_load_error(exc: DotEnvModelError) -> str:
    """Translate a hermetic ``load(overrides=...)`` failure into a mapping diagnostic.

    Pydantic mapping validation pins ``read_environ=False`` and
    ``read_dotfiles=False``, so dotenvmodel's ordinary environment/``.env``
    remedy hints cannot resolve the failure. This boundary translator names the
    Python field key and keeps every existing secret redaction intact.
    """
    if isinstance(exc, MultipleValidationErrors):
        details = "\n".join(
            f"{idx}. {_format_mapping_load_error(err)}" for idx, err in enumerate(exc.errors, 1)
        )
        return (
            f"Configuration mapping validation failed with {len(exc.errors)} error(s):\n{details}"
        )
    if isinstance(exc, MissingFieldError):
        if _is_missing_section_error(exc):
            return f"Missing required section '{exc.field_name}' in configuration mapping"
        if exc.field_type is not None:
            type_name = _format_field_type(exc.field_type)
            return f"Missing required field '{exc.field_name}' (type {type_name}) in configuration mapping"
        return f"Missing required field '{exc.field_name}' in configuration mapping"
    if isinstance(exc, TypeCoercionError):
        type_name = _format_field_type(exc.field_type) if exc.field_type is not None else "unknown"
        return f"Invalid value for field '{exc.field_name}' (expected {type_name}): {exc.error_msg}"
    if isinstance(exc, ConstraintViolationError):
        return f"Field '{exc.field_name}' violates constraint ({exc.constraint}): {exc.error_msg}"
    if isinstance(exc, UnknownFieldError):
        return f"Unknown field '{exc.field_name}' in configuration mapping"
    if isinstance(exc, ValidationError):
        return f"Field '{exc.field_name}' validation failed: {exc.error_msg}"
    return str(exc)


def _unwrap_annotated_and_aliases(field_type: Any) -> Any:
    """Resolve type aliases and strip outer ``Annotated`` wrappers."""
    node: Any = resolve_type_aliases(field_type)
    while get_origin(node) is Annotated:
        args = get_args(node)
        if not args:
            return node
        node = resolve_type_aliases(args[0])
    return node


def _unwrap_leaf_type(field_type: Any) -> Any:
    """Return the underlying non-``None`` leaf type, expanding aliases and ``Annotated``."""
    node = _unwrap_annotated_and_aliases(field_type)
    if is_optional_type(node):
        origin = get_origin(node)
        if origin is Union or origin is UnionType:
            non_none = [arg for arg in get_args(node) if arg is not type(None)]
            if len(non_none) == 1:
                return _unwrap_annotated_and_aliases(non_none[0])
    return node


def _normalize_field_value(value: object, field_type: Any, *, is_element: bool = False) -> object:
    """Normalize Pydantic/JSON-decoded container and element shapes before ``load()``.

    Top-level ``str`` values pass through untouched so ``load(overrides=...)``
    continues to coerce raw strings via dotenvmodel's standard pipeline. Inside
    collections, JSON-decoded ``list`` values normalize to declared ``set`` /
    ``frozenset`` / ``tuple`` containers, and ``SecretStr`` / ``BaseDsn``
    elements construct through the same secret-safe helpers used by the scalar
    hooks so invalid elements never leak secrets or retain exception context.
    """
    try:
        declared = _unwrap_leaf_type(field_type)
    except TypeAliasResolutionError:
        return value

    if value is None:
        return None
    if not is_element and type(value) is str:
        return value
    if _json_inner_type(declared) is not _NOT_JSON:
        return value

    if is_element and isinstance(declared, type):
        if issubclass(declared, SecretStr):
            return _construct_secret_str(declared, value)
        if issubclass(declared, BaseDsn):
            return _construct_dsn(declared, value)
        if declared in (int, float, Decimal) and type(value) is bool:
            _raise_without_context(
                ValueError(
                    f"a bool is not a valid element for {declared.__name__}; "
                    f"pass {declared.__name__}(value) to convert it explicitly"
                )
            )

    origin = get_origin(declared)
    container = origin if origin is not None else declared
    args = get_args(declared)

    if container is list and isinstance(value, list):
        if not args:
            return list(value)
        return [_normalize_field_value(item, args[0], is_element=True) for item in value]

    if container in (set, frozenset) and isinstance(value, (list, container)):
        items = (
            [_normalize_field_value(item, args[0], is_element=True) for item in value]
            if args
            else value
        )
        try:
            return container(items)
        except TypeError:
            _raise_without_context(ValueError(f"Elements of {container.__name__} must be hashable"))

    if container is tuple and isinstance(value, (list, tuple)):
        if _is_empty_tuple_annotation(declared):
            return tuple(value)
        if args and args[-1] is not Ellipsis:
            if len(value) != len(args):
                # Hand the mismatched tuple to load() so the canonical
                # fixed-length tuple diagnostic is emitted.
                return tuple(value)
            return tuple(
                _normalize_field_value(item, arg_type, is_element=True)
                for item, arg_type in zip(value, args, strict=True)
            )
        if args:
            return tuple(_normalize_field_value(item, args[0], is_element=True) for item in value)
        return tuple(value)

    if container is dict and isinstance(value, dict):
        if len(args) != 2:
            return dict(value)
        key_type, val_type = args
        return {
            _normalize_field_value(k, key_type, is_element=True): _normalize_field_value(
                v, val_type, is_element=True
            )
            for k, v in value.items()
        }

    return value


def _normalize_mapping_for_load(
    cls: type[DotEnvConfig], data: Mapping[str, object]
) -> dict[str, object]:
    """Recursively normalize a validated Pydantic mapping for ``cls.load(overrides=...)``."""
    normalized: dict[str, object] = {}
    for key, value in data.items():
        field_type, _field_info = cls._fields[key]
        section = resolve_nested_section(field_type)
        if section is not None:
            nested_cls, _optional = section
            if isinstance(value, Mapping):
                normalized[key] = _normalize_mapping_for_load(nested_cls, value)
            else:
                normalized[key] = value
        else:
            normalized[key] = _normalize_field_value(value, field_type)
    return normalized


def config_core_schema(cls: type[DotEnvConfig], handler: GetCoreSchemaHandler) -> CoreSchema:
    """Build the Pydantic core schema for a ``DotEnvConfig`` subclass.

    A mapping input is validated hermetically through ``cls.load(overrides=...)``
    with every load knob pinned, so ambient ``ENV``, ``DOTENV_DIR``,
    ``.env`` files, and class-level selectors cannot influence the result. A
    ``DotEnvModelError`` becomes a ``ValueError`` (and therefore a
    ``pydantic.ValidationError``) with a mapping-oriented, already-redacted
    diagnostic; other exceptions, including programming errors in
    ``post_load()``, propagate.

    A ``cls`` instance is accepted by identity, without reloading it or re-running
    ``post_load()``, once it and every present declared nested section are loaded.
    An unloaded instance is rejected with a secret-free diagnostic naming the
    instance or the dotted path of the unloaded nested section, because a bare
    instance's fields are unpopulated placeholders rather than configuration.
    """
    from pydantic_core import core_schema

    from dotenvmodel.config import DotEnvConfig

    input_schema, output_schema, ser_schema, _has_required = _config_typed_dict_schemas(
        cls, handler, ancestors=(cls,), inherited_sensitive=False
    )

    def redact_input(value: object) -> object:
        # Another config class's union branch must not echo this instance either.
        if isinstance(value, DotEnvConfig):
            return _RedactedConfigInput(value, label="<redacted config instance>")
        if isinstance(value, Mapping):
            return _RedactedConfigInput(value)
        return value

    def validate(input_value: object) -> DotEnvConfig:
        data = input_value.raw if isinstance(input_value, _RedactedConfigInput) else input_value
        normalized: dict[str, object] | None = None
        try:
            if isinstance(data, cls):
                _validate_loaded_instance(data, root_cls=type(data), path=(), seen=set())
                return data
            if not isinstance(data, Mapping):
                _raise_without_context(
                    ValueError(
                        f"{cls.__name__} must be validated from an instance or a "
                        f"mapping of field names, got {type(data).__name__}"
                    )
                )
            # Surface a non-mapping nested section as a pydantic validation error
            # instead of the raw TypeError load() raises for the same input, while
            # leaving every exception raised later (post_load and validators) alone.
            try:
                validated_overrides(cls, data, subject="pydantic validation")
            except (TypeError, ValueError) as exc:
                _raise_without_context(ValueError(str(exc)))
            try:
                normalized = _normalize_mapping_for_load(cls, data)
            except Exception as exc:
                # The first traceback frame is this still-executing validator.
                # Clear every unwound normalization frame, including hidden
                # comprehension frames, before Pydantic retains the error.
                traceback.clear_frames(exc.__traceback__.tb_next if exc.__traceback__ else None)
                raise
            try:
                return cls.load(
                    env="dev",
                    env_dir=Path.cwd(),
                    override=False,
                    read_dotfiles=False,
                    read_environ=False,
                    load_local=False,
                    overrides=normalized,
                )
            except DotEnvModelError as exc:
                _raise_without_context(ValueError(_format_mapping_load_error(exc)))
        finally:
            if isinstance(input_value, _RedactedConfigInput):
                del input_value.raw
            # The wrapper and derived mapping are traceback locals too.
            del data, normalized

    return core_schema.chain_schema(
        [
            core_schema.no_info_plain_validator_function(
                redact_input,
                json_schema_input_schema=input_schema,
            ),
            core_schema.no_info_after_validator_function(
                validate,
                core_schema.any_schema(),
                serialization=core_schema.wrap_serializer_function_ser_schema(
                    _serialize_config,
                    when_used="unless-none",
                    info_arg=True,
                    schema=output_schema,
                ),
            ),
        ],
        metadata={_SERIALIZATION_JSON_SCHEMA_KEY: ser_schema},
    )


def config_json_schema(schema: CoreSchema, handler: GetJsonSchemaHandler) -> JsonSchemaValue:
    """Return the validation or serialization JSON Schema for an embedded config."""
    if handler.mode == "serialization":
        metadata = schema.get("metadata")
        if isinstance(metadata, Mapping):
            ser_schema = metadata.get(_SERIALIZATION_JSON_SCHEMA_KEY)
            if ser_schema is not None:
                return handler(cast("CoreSchema", ser_schema))
    return handler(schema)


def _is_nullable_leaf(field_type: Any) -> bool:
    """True when a leaf annotation permits ``None`` (expanding aliases and ``Annotated``)."""
    try:
        node: Any = resolve_type_aliases(field_type)
    except TypeAliasResolutionError:
        return False
    while get_origin(node) is Annotated:
        args = get_args(node)
        if not args:
            return False
        node = args[0]
    return is_optional_type(node)


def _config_typed_dict_schemas(
    cls: type[DotEnvConfig],
    handler: GetCoreSchemaHandler,
    *,
    ancestors: tuple[type[DotEnvConfig], ...],
    inherited_sensitive: bool,
) -> tuple[CoreSchema, CoreSchema, CoreSchema, bool]:
    """Build input, runtime-output, and serialization-JSON typed-dict schemas.

    - ``input_schema`` documents what mapping validation accepts: required leaf
      fields and sections appear in ``required``, and ``extra_behavior="forbid"``
      publishes ``additionalProperties: false`` matching ``validated_overrides()``.
    - ``output_schema`` drives runtime ``model_dump(mode="python"|"json")`` so
      Python mode keeps live wrappers without serializer warnings while JSON
      mode accepts whole-value string masks.
    - ``ser_schema`` drives ``model_json_schema(mode="serialization")``,
      reporting every declared field as required with its serialized JSON shape
      (including string masks for whole-value sensitive fields).

    ``ancestors`` carries the classes already on the walk so a cyclically
    declared nested section (which ``load()`` rejects) cannot recurse forever
    while the model schema is built. ``inherited_sensitive`` carries the
    enclosing mount's ``sensitive=True``, so a leaf inside such a section does
    not publish its ``Literal``/``Enum`` member values through the validation
    schema either.
    """
    from pydantic_core import core_schema

    input_fields: dict[str, Any] = {}
    output_fields: dict[str, Any] = {}
    ser_fields: dict[str, Any] = {}
    any_input_required = False
    for field_name, (field_type, field_info) in cls._fields.items():
        section = resolve_nested_section(field_type)
        if section is not None:
            nested_cls, optional = section
            if nested_cls in ancestors:
                # A recursive section can never load; describe it as an opaque
                # object rather than recursing without bound.
                input_field = output_field = ser_field = core_schema.dict_schema(
                    core_schema.str_schema(), core_schema.any_schema()
                )
                input_required = field_info.required
            else:
                input_field, output_field, ser_field, nested_has_required = (
                    _config_typed_dict_schemas(
                        nested_cls,
                        handler,
                        ancestors=(*ancestors, nested_cls),
                        inherited_sensitive=inherited_sensitive or field_info.sensitive,
                    )
                )
                # An optional section is required in the mapping only when
                # explicitly marked required; a non-optional section is
                # required whenever any of its own inputs is required.
                input_required = field_info.required if optional else nested_has_required
            if field_info.sensitive:
                output_field = _json_masked_field_schema(output_field)
                ser_field = core_schema.str_schema()
            if optional:
                input_field = core_schema.nullable_schema(input_field)
                output_field = core_schema.nullable_schema(output_field)
                ser_field = core_schema.nullable_schema(ser_field)
        else:
            input_field = _input_field_schema(
                handler, field_type, field_info, inherited_sensitive=inherited_sensitive
            )
            input_required = field_info.required
            if _masks_whole_json_value(field_type, field_info):
                output_field = _json_masked_field_schema(input_field)
                ser_field = (
                    core_schema.nullable_schema(core_schema.str_schema())
                    if _is_nullable_leaf(field_type)
                    else core_schema.str_schema()
                )
            else:
                output_field = input_field
                # Output and serialization schemas keep the declared shape:
                # a section declared sensitive replaces this whole object with
                # a mask at its mounting edge, so no inherited-sensitive leaf
                # is ever published through them.
                ser_field = input_field
        any_input_required = any_input_required or input_required
        input_fields[field_name] = core_schema.typed_dict_field(
            input_field, required=input_required
        )
        output_fields[field_name] = core_schema.typed_dict_field(output_field, required=False)
        ser_fields[field_name] = core_schema.typed_dict_field(ser_field, required=True)
    return (
        core_schema.typed_dict_schema(input_fields, extra_behavior="forbid"),
        core_schema.typed_dict_schema(output_fields, extra_behavior="forbid"),
        core_schema.typed_dict_schema(ser_fields, extra_behavior="forbid"),
        any_input_required,
    )


def _json_masked_field_schema(declared_schema: CoreSchema) -> CoreSchema:
    """Accept either the declared value or the shared mask during serialization.

    The declared branch preserves live values in Python mode, while the
    additional string branch accepts the whole-value mask emitted in JSON mode.
    """
    from pydantic_core import core_schema

    return core_schema.union_schema([declared_schema, core_schema.str_schema()])


def _masks_whole_json_value(
    field_type: Any, field_info: FieldInfo, *, inherited_sensitive: bool = False
) -> bool:
    """Whether a field's entire JSON value becomes the shared mask.

    An explicit ``Field(sensitive=True)`` or an enclosing section declared
    sensitive always replaces the entire value with the shared mask. When
    sensitivity comes only from the field's declared type, a scalar
    ``SecretStr`` masks itself through its own serializer and a scalar
    ``BaseDsn`` deliberately round-trips as a connection string, so those two
    keep their own serialization; every other type-derived sensitive field
    (such as a collection holding a secret or a secret-bearing
    ``Enum``/``Literal``) is replaced as a whole.
    """
    if field_info.sensitive or inherited_sensitive:
        return True
    try:
        resolved = resolve_type_aliases(field_type)
    except TypeAliasResolutionError:
        # An annotation whose aliases cannot be expanded has unknown contents:
        # masking is the only safe rendering.
        return True
    if _is_scalar_self_masking_type(resolved):
        return False
    return is_field_sensitive(sensitive=False, field_type=resolved)


def _is_scalar_self_masking_type(node: object) -> bool:
    """True for a single ``SecretStr``/``BaseDsn`` annotation, ignoring ``Annotated``/``None``."""
    while get_origin(node) is Annotated:
        args = get_args(node)
        if not args:
            return False
        node = args[0]
    origin = get_origin(node)
    if origin is Union or origin is UnionType:
        members = [argument for argument in get_args(node) if argument is not type(None)]
        return len(members) == 1 and _is_scalar_self_masking_type(members[0])
    return isinstance(node, type) and issubclass(node, (SecretStr, BaseDsn))


def _input_field_schema(
    handler: GetCoreSchemaHandler,
    field_type: Any,
    field_info: FieldInfo,
    *,
    inherited_sensitive: bool = False,
) -> CoreSchema:
    """Describe a leaf field's accepted input.

    A sensitive ``Enum``/``Literal`` input is opaque to Pydantic's JSON schema
    generator, which tries to make its secret member values JSON-serializable.
    The field is masked on output, so an unconstrained input schema keeps the
    host model's schema generation working without pretending to describe a
    value the config still validates itself. A leaf inside an enclosing section
    declared sensitive inherits that opacity, because the validation schema is
    published independently of the whole-section JSON mask.
    """
    from pydantic_core import core_schema

    if _masks_whole_json_value(
        field_type, field_info, inherited_sensitive=inherited_sensitive
    ) and _is_sensitive_enum_input(field_type, field_info, inherited_sensitive=inherited_sensitive):
        return core_schema.any_schema()
    return _field_core_schema(handler, field_type)


def _is_sensitive_enum_input(
    field_type: Any, field_info: FieldInfo, *, inherited_sensitive: bool = False
) -> bool:
    """True when an annotation's ``Enum``/``Literal`` members must stay out of schema."""
    sensitive = field_info.sensitive or inherited_sensitive
    try:
        node = resolve_type_aliases(field_type)
    except TypeAliasResolutionError:
        # Pydantic may still resolve a recursive alias and publish its members.
        # A sensitive field cannot safely expose that fallback schema.
        return sensitive
    if isinstance(node, type) and issubclass(node, Enum):
        return sensitive or contains_sensitive_type(node)
    origin = get_origin(node)
    if origin is Literal:
        return sensitive or any(
            isinstance(argument, Enum) and contains_sensitive_type(type(argument))
            for argument in get_args(node)
        )
    if origin is Annotated:
        args = get_args(node)
        return bool(args) and _is_sensitive_enum_input(
            args[0], field_info, inherited_sensitive=inherited_sensitive
        )
    return any(
        _is_sensitive_enum_input(argument, field_info, inherited_sensitive=inherited_sensitive)
        for argument in get_args(node)
    )


def _field_core_schema(handler: GetCoreSchemaHandler, field_type: Any) -> CoreSchema:
    """Generate the schema for one leaf field, degrading for unrepresentable types.

    ``DotEnvConfig`` coerces types Pydantic has no schema for (``Json[...]``
    payloads, for example). Validation still goes through ``load()``, so an
    unrepresentable annotation only needs a serialization passthrough rather
    than failing the host model's schema generation.
    """
    from pydantic import PydanticSchemaGenerationError
    from pydantic_core import core_schema

    try:
        return handler.generate_schema(field_type)
    except PydanticSchemaGenerationError:
        return core_schema.any_schema()


def _serialize_config(
    instance: DotEnvConfig,
    handler: SerializerFunctionWrapHandler,
    info: SerializationInfo,
) -> Any:
    """Serialize a config through its typed-dict schema, masking JSON secrets."""
    try:
        return handler(_field_values(instance, mask_json=info.mode == "json"))
    finally:
        # Pydantic chains this frame on model_dump(mode="json") failures,
        # and `handler` holds a reference to the enclosing host model.
        del instance, handler, info


def _field_values(instance: DotEnvConfig, *, mask_json: bool) -> dict[str, object]:
    """Return field values as plain dicts, applying JSON masking at every depth.

    A nested section declared ``sensitive=True`` becomes the shared mask as a
    whole, so its own fields are never walked: neither a throwaway child dict
    nor the child's extraction guard is needed to keep its values out of JSON.

    An instance loaded inside a ``sensitive=True`` mount (at any nesting depth)
    carries ``_inherited_sensitive`` and fails closed here when serialized on
    its own or through a non-sensitive field of another config. JSON
    serialization cannot know whether an outer config still needs to mask it,
    and emitting a masked object would misreport that it never held a secret.
    Serializing through a field declared ``sensitive=True`` (such as the
    original root config) still produces the whole-section mask, and Python
    mode keeps returning live values.
    """
    # Bind locals deleted in finally before try so cleanup cannot raise UnboundLocalError.
    values: dict[str, object] = {}
    value: object = _MISSING
    try:
        if mask_json and instance._inherited_sensitive:
            name = type(instance).__name__
            _raise_without_context(
                ValueError(
                    f"{name} inherited sensitive=True from an enclosing section and cannot be "
                    f"serialized to JSON on its own or through a non-sensitive field. Serialize "
                    f"it through a field declared sensitive=True (such as the original root "
                    f"config), or dump it in Python mode."
                )
            )
        for field_name, (field_type, field_info) in type(instance)._fields.items():
            value = getattr(instance, field_name, _MISSING)
            if value is _MISSING:
                continue
            if mask_json and field_info.sensitive and value is not None:
                values[field_name] = SENSITIVE_MASK
                continue
            if value is not None and resolve_nested_section(field_type) is not None:
                # The declared annotation is a section, and load() only ever
                # stores a loaded section instance (or None for an optional
                # section) in that slot.
                value = _field_values(cast("DotEnvConfig", value), mask_json=mask_json)
            values[field_name] = value
        if mask_json:
            _mask_whole_json_values(values, instance)
        return values
    finally:
        # Pydantic retains these frames in its structured serialization error.
        del instance, value, values


def _mask_whole_json_values(values: dict[str, object], instance: DotEnvConfig) -> None:
    """Mask the fields whose declared type holds a secret.

    A field declared ``sensitive=True`` was already replaced whole in
    ``_field_values()``, before the walk descended, so masking again there is
    idempotent; this pass covers the type-derived cases (a collection of
    ``SecretStr``, a secret-bearing ``Enum``, and so on).
    """
    for field_name, (field_type, field_info) in type(instance)._fields.items():
        if (
            field_name in values
            and values[field_name] is not None
            and _masks_whole_json_value(field_type, field_info)
        ):
            values[field_name] = SENSITIVE_MASK
