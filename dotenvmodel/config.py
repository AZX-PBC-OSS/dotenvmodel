"""DotEnvConfig base class for configuration management."""

import builtins
import gc
import inspect
import logging
import os
import sys
from collections import ChainMap
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from types import (
    CodeType,
    FrameType,
    FunctionType,
    MappingProxyType,
    MemberDescriptorType,
    ModuleType,
    TracebackType,
)
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self, cast, get_args, get_origin

from typing_extensions import TypeForm

from dotenvmodel._casefold import canonical_spelling, plain_str_members
from dotenvmodel._constants import LOGGER_NAME, SENSITIVE_MASK
from dotenvmodel._overrides import (
    _RecordedOverrides,
    merge_override_updates,
    merge_recorded_overrides,
    nested_section_class,
    partition_override_mapping,
    record_overrides,
    validated_overrides,
)
from dotenvmodel._schema import (
    ConfigEnvSchema,
    FieldSpec,
    SectionPolicies,
    env_schema,
    filter_unknown_env_vars,
    leaf_fields,
    real_environ_keys,
    resolve_nested_section,
    resolve_section_policies,
    validate_strict_policy_scope,
)
from dotenvmodel._sensitive_values import iter_secret_strings
from dotenvmodel._typing import (
    is_optional_type,
    resolve_type_aliases,
    unwrap_optional,
)
from dotenvmodel.caching import (
    acquire_cached,
    begin_override,
    clear_cached,
    end_override,
    get_cached,
    has_cached,
)
from dotenvmodel.coercion import (
    _adopt_override_value,
    _declared_type_name,
    _finalize_path,
    _is_sensitive_field,
    _is_unusable_json,
    _masked_report_value,
    apply_strip,
    coerce_value,
    is_date_type,
    is_literal_or_enum_type,
    is_non_string_scalar_type,
    is_string_like_type,
    matches_declared_member,
)
from dotenvmodel.exceptions import (
    ConstraintViolationError,
    MissingFieldError,
    MultipleValidationErrors,
    TypeAliasResolutionError,
    TypeCoercionError,
    UnknownFieldError,
    ValidationError,
    _has_empty_exception_chain,
    _raise_without_context,
)
from dotenvmodel.fields import FieldInfo, ValidatorContext, _validator_name, smart_deepcopy
from dotenvmodel.loading import (
    DotenvLayer,
    LoadParams,
    _resolve_env_value_with_source,
    _validate_dotenv_layer,
    _validate_dotenv_layer_conflict,
    _validate_load_params,
    get_field_env_var_names,
    interpolate_value,
    read_env_files,
    resolve_load_params,
)
from dotenvmodel.metaclass import ConfigMeta
from dotenvmodel.types import (
    BaseDsn,
    SecretStr,
    is_sensitive_type,
    is_sensitive_value,
)
from dotenvmodel.validation import validate_field

logger = logging.getLogger(LOGGER_NAME)

if TYPE_CHECKING:
    from dotenvmodel.describe.formatters import FieldDescription

# The layer that supplied a field's value. `"default"` covers every path where
# the field's own default (or `default_factory`) produced the value, including
# a blank external value falling back to it, so `fields_set` can exclude the
# fields no external source actually set.
FieldSource = Literal["environ", "dotenv", "dict", "override", "default"]


@dataclass(frozen=True, slots=True)
class _ProcessedField:
    """One processed field value and the layer that supplied it.

    ``source`` is `None` for a nested `DotEnvConfig` section: provenance is
    leaf-local, so the enclosing instance records nothing for the section
    container field and the section publishes its own `field_sources` and
    `field_env_vars`.
    """

    value: Any
    source: FieldSource | None


def _is_dsn_field(field_type: TypeForm[Any]) -> bool:
    """True when the declared type is a DSN (or ``Optional`` of one)."""
    unwrapped = unwrap_optional(field_type)
    return inspect.isclass(unwrapped) and issubclass(unwrapped, BaseDsn)


def _coerce_field_value(
    field_name: str,
    value: str,
    field_type: TypeForm[Any],
    env_var_name: str,
    field_info: FieldInfo,
) -> Any:
    """Coerce a raw value, masking any failure for a ``sensitive=True`` field.

    Coercion errors quote the offending text (``invalid literal for int()
    with base 10: 'supersecret'``), so a sensitive field replaces the reported
    value with the shared mask and the diagnostic with a generic message. The
    masked error is raised via ``_raise_without_context`` so neither the
    original coercion exception nor an ambient caller exception is attached as
    ``__context__`` and no plaintext survives in the chain.

    DSN fields are excluded: coercion already masks their reported value with
    a redacted ``SecretStr``, keeps credential-free scheme/host diagnostics for
    built-in DSN types, and uses a generic ``Invalid <Type> value`` diagnostic
    for custom ``BaseDsn`` subclasses.
    """
    if not field_info.sensitive or _is_dsn_field(field_type):
        return coerce_value(field_name, value, field_type, env_var_name, field_info)

    result: Any = None
    failed = False
    try:
        result = coerce_value(field_name, value, field_type, env_var_name, field_info)
    except TypeCoercionError:
        failed = True

    if failed:
        _raise_without_context(
            TypeCoercionError(
                field_name=field_name,
                value=SENSITIVE_MASK,
                error_msg="value was redacted because the field is sensitive",
                field_type=field_type,
                env_var_name=env_var_name,
            )
        )
    return result


def _blank_value_is_unset(raw_value: str, field_type: TypeForm[Any], field_info: FieldInfo) -> bool:
    """True when a blank external value means "unset" for this field type.

    Only ``Literal`` and ``Enum`` reach this question: every other non-string
    scalar normalizes a blank value to ``""`` before coercion, while these two
    coerce first so a declared ``""``/whitespace member still wins. When no
    member matched, a defaulted non-``Optional`` field resolves its default
    exactly like the scalars; a required field has no default to resolve and an
    ``Optional`` one keeps its own blank-value contract, so both surface the
    coercion error.
    """
    if field_info.required or is_optional_type(field_type):
        return False
    return (
        not raw_value.strip()
        and is_literal_or_enum_type(field_type)
        # A match that still failed coercion is an ambiguity, not an unset
        # value; never hide it behind a default.
        and not matches_declared_member(field_type, raw_value)
    )


@dataclass(frozen=True, slots=True)
class _ResolvedDictValue:
    """One dict load's per-field resolution, with the alias that matched.

    ``env_var_name`` is the name diagnostics report: the matched alias, or the
    primary name when no alias matched, so a missing-field error still names
    the variable to set. ``matched_env_var`` is the alias that actually
    supplied the value, and is `None` when the value came from the bare Python
    field-name fallback or from no key at all. In both cases an environment
    variable name never won, which is exactly what `field_env_vars` reports.
    """

    env_var_name: str
    matched_env_var: str | None
    raw_value: str | None


def _dict_field_value(
    env_source: Mapping[str, str], env_var_names: tuple[str, ...], field_name: str
) -> _ResolvedDictValue:
    """Resolve a dict load's value for one field: aliases first, then its field name.

    The declaration order of ``env_var_names`` is the alias priority order. A
    bare field-name fallback still yields its value (and stays in
    `fields_set`), but it is not an environment variable, so it reports no
    matched alias.

    Shared by `_load_fields` and the optional-section activation check, so both
    resolve a dict key identically — the activation decision and the load it
    gates can never disagree about which key supplied a leaf.
    """
    for env_var_name in env_var_names:
        if env_var_name in env_source:
            return _ResolvedDictValue(env_var_name, env_var_name, env_source[env_var_name])
    if field_name in env_source:
        return _ResolvedDictValue(env_var_names[0], None, env_source[field_name])
    return _ResolvedDictValue(env_var_names[0], None, None)


def _optional_section_is_active(
    section_cls: "type[DotEnvConfig]",
    *,
    env_source: Mapping[str, str] | None,
    dotenv_layer: DotenvLayer | None,
    override: bool,
    read_environ: bool,
    parent_policies: SectionPolicies,
) -> bool:
    """Whether an optional nested section has any value of its own to load.

    An optional section (`Nested | None`) is present exactly when at least one
    of its recursive leaf fields has a usable value in the load's sources;
    otherwise every leaf would resolve a default and the section would be a
    phantom. Each leaf's winning value is resolved through the load's own
    resolution rule — `_dict_field_value()` for a dict source,
    `_resolve_env_value_with_source()` for an environment load — so activation and
    the load it gates can never disagree about which source won.

    A missing value, an explicit `""`, or a whitespace-only value for a type
    where the loader treats whitespace as unset (non-string scalars, and
    defaulted non-`Optional` `Literal`/`Enum` leaves that match no declared
    member) leaves the section off. That is what lets a CI/Helm template
    emitting `OPTIONAL_FOO=""` skip validation errors, and lets
    `os.environ["DB_HOST"]=""` suppress a `.env` value under `override=False`.

    Args:
        section_cls: The optional section's class.
        env_source: The load's dict source, or None for an environment load.
        dotenv_layer: The load's merged dotfile layer, if any.
        override: Whether the dotfile layer outranks the process environment.
        read_environ: Whether the process environment is a value source.
        parent_policies: The enclosing section's resolved policies, inherited
            by leaves exactly as they are during the actual nested load.

    Returns:
        True when at least one leaf has a non-inactive winning value.

    Raises:
        ValueError: If the section's tree contains a cyclic nested section.
        TypeAliasResolutionError: If a leaf annotation contains a type alias
            that cannot be expanded.
    """
    for leaf in leaf_fields(section_cls, parent_policies=parent_policies):
        if env_source is not None:
            raw_value = _dict_field_value(env_source, leaf.env_vars, leaf.field_name).raw_value
        else:
            raw_value = _resolve_env_value_with_source(
                leaf.env_vars,
                dotenv_layer=dotenv_layer,
                override=override,
                read_environ=read_environ,
                interpolate=leaf.field_info.interpolate,
            ).raw_value
        if not _leaf_value_is_unset(raw_value, leaf.field_type, leaf.field_info):
            return True
    return False


def _leaf_value_is_unset(
    raw_value: str | None, field_type: TypeForm[Any], field_info: FieldInfo
) -> bool:
    """Whether a leaf's winning value leaves its optional section inactive.

    `None` and `""` never activate a section. A whitespace-only value leaves
    the section inactive for non-string scalars (where the loader normalizes
    whitespace to unset) and for `Literal`/`Enum` leaves only when the loader's
    own `_blank_value_is_unset()` classifies it as unset — i.e., a defaulted,
    non-`Optional` `Literal`/`Enum` that matches no declared member (so a
    `Literal`/`Enum` author who declared that exact whitespace string as a
    member still activates the section, and required or `Optional`
    `Literal`/`Enum` leaves activate it so `TypeCoercionError` surfaces).
    """
    if raw_value is None or raw_value == "":
        return True
    if not isinstance(raw_value, str) or raw_value.strip():
        return False
    return is_non_string_scalar_type(field_type) or _blank_value_is_unset(
        raw_value, field_type, field_info
    )


def _is_unloaded_section_instance(value: object, section_cls: "type[DotEnvConfig]") -> bool:
    """Whether *value* is a section instance whose fields were never populated.

    The metaclass resets every declared field attribute to ``None`` at
    class-definition time, so a bare `Section()` reports ``None`` for all of
    them until a load fills them in. Hydrating such an instance through the
    normal load path keeps a `default_factory` that merely constructs the
    class from handing callers a hollow all-``None`` section.

    Bare construction leaves declared fields as class attributes, whereas
    loading — or a factory populating the instance itself — binds their values
    on the instance. Instance bindings, rather than whether those values are
    all ``None``, distinguish legitimate loaded data from a hollow instance.
    The `_loaded` flag also protects an already loaded fieldless section.
    """
    return (
        isinstance(value, section_cls)
        and not value._loaded
        and all(field_name not in vars(value) for field_name in section_cls._fields)
    )


def _curated_sensitive_message(exc: Exception) -> str | None:
    """Return a sensitive-validator failure's opted-in message, or ``None``.

    A hook author may opt in with ``safe_message=True`` to surface a curated,
    actionable diagnostic for a sensitive field. The claim is honoured only
    for an *exact* built-in ``ValidationError``/``ConstraintViolationError``
    (never a subclass, whose extra semantics this policy cannot vouch for),
    with ``value=None`` and a non-blank message. Anything else may embed the
    plaintext secret or a URL password, so it stays masked.
    """
    if not isinstance(exc, (ValidationError, ConstraintViolationError)):
        return None
    if type(exc) not in (ValidationError, ConstraintViolationError):
        return None
    if exc.safe_message is not True or exc.value is not None:
        return None
    if not isinstance(exc.error_msg, str) or exc.error_msg.strip() == "":
        return None
    return exc.error_msg


def _run_sensitive_validator(
    field_name: str,
    value: Any,
    report_value: Any,
    unwrapped_type: TypeForm[Any],
    validator: Callable[[Any, ValidatorContext], Any],
    env_var_name: str,
    is_optional: bool,
    name: str,
    context: ValidatorContext,
    *,
    rewrap_result: bool = True,
) -> Any:
    """Run a validator hook under the sensitive-field error policy.

    Any hook failure is masked by default: the raised error uses a generic
    ``validator=<name>`` constraint and message, reports the shared mask as
    its ``value``, and is raised via ``_raise_without_context`` with
    ``__cause__``/``__context__`` cleared (an empty chain), so nothing from
    the hook exception — message, ``constraint``, or any other text, any of
    which may embed the plaintext secret or a URL password — reaches the
    caller. An exact built-in ``ValidationError``/``ConstraintViolationError``
    may opt in with ``safe_message=True`` to contribute its ``error_msg``, but
    only when it also carries ``value=None``; the message is re-attached to a
    freshly constructed error, so its ``constraint``, ``value``, and other
    attributes are still replaced with ``validator=<name>`` and the shared
    mask. ``report_value`` is what a ``None`` return on a non-Optional field
    reports — a self-masking wrapper, or the shared mask for a plain-typed
    sensitive field. For declared ``SecretStr``/DSN fields, a plain-``str``
    return value is re-wrapped so the secret stays masked in ``repr``; opt-in
    plain fields pass it through unchanged. ``rewrap_result`` is False for
    ``mode="before"`` decorator hooks whose raw-string result must flow on to
    strip/coercion.

    Note:
        Traceback frame locals across the load path still reference the live
        value (this frame's ``value``, caller frames' ``raw_value`` and
        ``value``), so locals-capturing error reporting must not be enabled
        for processes loading secrets — see SECURITY.md.
    """
    failed = False
    result: Any = None
    curated_error_msg: str | None = None
    try:
        result = validator(value, context)
        # Only declared SecretStr/DSN types re-wrap a bare str. Opt-in plain
        # types (including Literal strings) pass through unchanged; runtime
        # isinstance/constructor calls against those typing forms are invalid.
        # A ValueError from DSN reconstruction is caught below and masked.
        if rewrap_result and is_sensitive_type(unwrapped_type) and isinstance(result, str):
            # The predicate proves this is a constructible SecretStr/DSN class.
            sensitive_type = cast(type[Any], unwrapped_type)
            if not isinstance(result, sensitive_type):
                result = sensitive_type(result)
    except Exception as exc:
        # Carry nothing over from the hook exception by default — message,
        # constraint, or any other text may embed the plaintext secret. Raising
        # via _raise_without_context below clears __context__ (ambient included).
        curated_error_msg = _curated_sensitive_message(exc)
        failed = True

    if failed:
        _raise_without_context(
            ConstraintViolationError(
                field_name=field_name,
                value=SENSITIVE_MASK,
                constraint=f"validator={name}",
                error_msg=(
                    curated_error_msg
                    if curated_error_msg is not None
                    else f"validator={name} rejected the value"
                ),
                env_var_name=env_var_name,
            )
        )

    # A None return is only valid for Optional fields.
    if result is None and not is_optional:
        raise TypeCoercionError(
            field_name=field_name,
            value=report_value,
            error_msg=f"validator={name} returned None for non-optional field",
            field_type=unwrapped_type,
            env_var_name=env_var_name,
        )
    return result


def _run_plain_validator(
    field_name: str,
    value: Any,
    validator: Callable[[Any, ValidatorContext], Any],
    env_var_name: str,
    is_optional: bool,
    name: str,
    context: ValidatorContext,
    unwrapped_type: Any,
) -> Any:
    """Run a validator hook for a non-sensitive field.

    ``ConstraintViolationError`` passes through untouched;
    ``ValueError``/``TypeError`` are wrapped in ``ConstraintViolationError``
    (chained to the original) so they aggregate into ``MultipleValidationErrors``;
    other exceptions bubble up as programming errors. An empty hook message uses
    a fallback so the error never renders a bare ``"Error:"`` line.
    """
    constraint = f"validator={name}"
    hook_error: ValueError | TypeError | None = None
    result: Any = None
    try:
        result = validator(value, context)
    except ConstraintViolationError:
        raise  # Custom messages pass through untouched
    except (ValueError, TypeError) as e:
        hook_error = e

    if hook_error is not None:
        msg = str(hook_error) or "validator failed"
        raise ConstraintViolationError(
            field_name=field_name,
            value=value,
            constraint=constraint,
            error_msg=msg,
            env_var_name=env_var_name,
        ) from hook_error

    # A None return is only valid for Optional fields.
    if result is None and not is_optional:
        raise TypeCoercionError(
            field_name=field_name,
            value=value,
            error_msg=f"validator={name} returned None for non-optional field",
            field_type=unwrapped_type,
            env_var_name=env_var_name,
        )
    return result


def _run_field_validator(
    field_name: str,
    value: Any,
    field_type: TypeForm[Any],
    field_info: FieldInfo,
    validator: Callable[[Any, ValidatorContext], Any],
    env_var_name: str,
    *,
    rewrap_result: bool = True,
) -> Any:
    """Run one field validator hook (inline or decorator-attached) and return its result.

    The hook receives the value plus a ``ValidatorContext``; its return value
    replaces the value for the next pipeline stage. For the inline
    ``validator=`` hook and ``mode="after"`` decorator hooks the value is the
    coerced, built-in-constraint-validated one and a bare-``str`` result is
    re-wrapped in a declared sensitive type; ``mode="before"`` decorator hooks
    pass the raw external string with ``rewrap_result=False`` so their result
    stays raw for the strip/coerce pipeline.

    Masking is decided by the field's declared type and its ``sensitive`` flag,
    not by ``isinstance(value)``, so a default-path value that has not been
    wrapped cannot bypass redaction. For sensitive fields (``SecretStr``,
    ``BaseDsn``, a collection holding either, or ``sensitive=True``) any hook
    failure is masked generically with the secret appearing nowhere in the
    error or its chain; for non-sensitive
    fields ``ValueError``/``TypeError`` text is embedded and chained. An exact
    built-in validation error can opt into a curated sensitive-field message
    under the four-guard policy implemented by ``_curated_sensitive_message``.

    Raises:
        ConstraintViolationError: If the hook raises, or returns ``None`` for a
            non-optional field's type-coercion counterpart.
        TypeCoercionError: If the hook returns ``None`` for a non-optional field.
    """
    unwrapped_type = unwrap_optional(field_type)
    sensitive = _is_sensitive_field(field_info, field_type)
    is_optional = is_optional_type(field_type)
    name = _validator_name(validator)
    context = ValidatorContext(field_name=field_name, env_var_name=env_var_name)

    if sensitive:
        # Declared sensitive types and opt-in plain fields share the masked
        # error policy; only the former re-wrap string results inside.
        return _run_sensitive_validator(
            field_name,
            value,
            _masked_report_value(value, field_type),
            unwrapped_type,
            validator,
            env_var_name,
            is_optional,
            name,
            context,
            rewrap_result=rewrap_result,
        )
    return _run_plain_validator(
        field_name,
        value,
        validator,
        env_var_name,
        is_optional,
        name,
        context,
        unwrapped_type,
    )


def _typed_before_hook_result(
    field_name: str,
    value: Any,
    field_type: TypeForm[Any],
    field_info: FieldInfo,
    env_var_name: str,
) -> Any:
    """Adopt a non-``str`` raw value coming out of the before-hook pipeline.

    ``None`` keeps its Optional meaning. A value already of the field's
    Optional-unwrapped declared type is used as-is: parameterized generics
    such as ``list[str]`` match by their origin, and ``Literal`` members match
    by exact type. A ``datetime`` is never adopted by a ``date`` field even
    though ``datetime`` subclasses ``date``. Re-coercing a typed value would
    at best rebuild it and at worst die on a string-only method (``bool`` has
    no ``lower``, ``list`` no ``split``, ``UUID`` no ``replace``). ``Any``
    names no concrete type to instance-check against, so it adopts nothing
    either. Every other non-``str`` value is a hook-contract violation and
    fails with the library's coercion error, never a bare ``AttributeError``
    from inside a coercer.

    Raises:
        TypeCoercionError: If the value is neither ``None`` nor an instance
            of the declared type (a declared member for ``Literal``).
    """
    if value is None:
        # None returns were already gated to Optional fields by the hook
        # runner; coercion would only map None to None again.
        return None
    declared = unwrap_optional(field_type)
    origin = get_origin(declared)
    declared_name = _declared_type_name(declared)
    if origin is Literal and any(
        type(value) is type(member) and value == member for member in get_args(declared)
    ):
        # Literal has no runtime class for isinstance(); membership with
        # exact types keeps True distinct from 1 and IntEnum distinct from int.
        return value
    if inspect.isclass(origin):
        # list[str] and friends are not classes; an already-shaped
        # collection is accepted by its origin, elements untouched.
        declared = origin
    # datetime subclasses date, so a non-str date value must not be adopted by
    # a `date` field: coercing a date string can only ever produce a plain
    # date, and adopting a datetime would smuggle in a value the declared type
    # cannot express.
    if (
        inspect.isclass(declared)
        and declared is not Any
        and not (declared is date and isinstance(value, datetime))
    ):
        try:
            if isinstance(value, declared):
                return value
        except TypeError:
            # Special typing forms can pass inspect.isclass yet reject
            # isinstance (Any does); a non-match must reach the coercion
            # error below, never escape as a bare internal TypeError.
            pass
    raise TypeCoercionError(
        field_name=field_name,
        # Masking is decided by the field's declared type and sensitive flag,
        # like every other hook error path: a value returned for a sensitive
        # field may itself carry a secret even though it is the wrong type.
        value=_masked_report_value(value, field_type)
        if _is_sensitive_field(field_info, field_type)
        else value,
        error_msg=(
            f"non-str value of type {type(value).__name__} for a field declared "
            f"{declared_name}; a before-hook must return the raw str or a value "
            f"already typed as the declared type"
        ),
        field_type=field_type,
        env_var_name=env_var_name,
    )


def _iter_exception_graph(errors: list[ValidationError]) -> Generator[BaseException, None, None]:
    """Yield every distinct error reachable through cause/context links."""
    pending: list[BaseException] = [*errors]
    seen: set[int] = set()
    while pending:
        error = pending.pop()
        if id(error) in seen:
            continue
        seen.add(id(error))
        yield error
        if error.__cause__ is not None:
            pending.append(error.__cause__)
        if error.__context__ is not None:
            pending.append(error.__context__)


def _requires_detached_raise(error: BaseException) -> bool:
    """Whether propagation must not acquire the caller's ambient exception."""
    if _has_empty_exception_chain(error):
        return True
    if not isinstance(error, ValidationError):
        return False
    # Sensitive constraint/coercion paths already replace the value with a
    # self-masking object or the shared plain mask. Reuse that boundary signal
    # rather than reimplementing detachment at every constraint raise site.
    return is_sensitive_value(error.value) or (
        type(error.value) is str and error.value == SENSITIVE_MASK
    )


def _raise_collected(errors: list[ValidationError] | None) -> None:
    """Raise collected validation errors, preserving single-error types.

    Shared by the field-error loop and the `post_load` hook in
    `DotEnvConfig._load_fields`. A single error is raised unchanged so its
    specific type (e.g. `MissingFieldError`, `ConstraintViolationError`)
    reaches the caller; several are aggregated into
    `MultipleValidationErrors`. `None` and an empty list both mean success.

    Args:
        errors: Collected errors, or `None` when the source reports success.

    Raises:
        ValidationError: The single collected error, raised unchanged.
        MultipleValidationErrors: If two or more errors were collected.
    """
    if not errors:
        return
    if len(errors) == 1:
        error = errors[0]
        if any(_requires_detached_raise(item) for item in _iter_exception_graph([error])):
            # Re-raising would otherwise attach an exception active in the
            # caller, undoing the sensitive diagnostic's empty-chain policy.
            _raise_without_context(error)
        raise error
    aggregate = MultipleValidationErrors(errors)
    if any(_requires_detached_raise(item) for item in _iter_exception_graph(errors)):
        ambient = sys.exception()
        if ambient is not None:
            for error in _iter_exception_graph(errors):
                if error.__context__ is ambient:
                    # Ordinary siblings and their explicit causes can acquire
                    # the caller's exception. Do not let an aggregate entry
                    # reintroduce it beside a safe diagnostic.
                    error.__context__ = None
        _raise_without_context(aggregate)
    raise aggregate


def _layer_for(params: LoadParams) -> DotenvLayer:
    """Read the merged dotfile layer for *params*.

    Shared by ``load()``, ``reload()``, and ``load_field()``: all resolve the
    same layer from the same resolved parameters, differing only in their
    surrounding logging and bookkeeping. ``read_env_files()`` owns the
    ``read_dotfiles=False`` case, returning an empty layer without probing
    the filesystem.
    """
    return read_env_files(params=params)


def _resolve_environ_input(
    env_var_names: Sequence[str],
    field_info: FieldInfo,
    *,
    dotenv_layer: DotenvLayer | None,
    override: bool,
    read_environ: bool,
) -> tuple[str, str | None, FieldSource]:
    """Resolve one field's aliases from the environment layers, with provenance.

    Shared by ``_load_fields()`` and ``load_field()`` so both take the matched
    alias, raw value, and winning layer from the same call: the single
    precedence engine, reading the dotfile view *field_info* selects, and the
    one mapping from "unset in every layer" to the `"default"` source that
    ``_process_field()`` then acts on.

    Args:
        env_var_names: The field's env var names in priority order.
        field_info: The field's metadata, with the section's ``interpolate``
            policy already resolved into it.
        dotenv_layer: The merged dotfile layer for this load, or None when no
            file layer was read.
        override: Whether the dotfile layer beats the process environment.
        read_environ: Whether the process environment is a value source.

    Returns:
        The matched env var name (or primary name when unset), the raw value
        (``None`` when no layer carries any alias), and the `FieldSource` to
        record for it.
    """
    resolved = _resolve_env_value_with_source(
        env_var_names,
        dotenv_layer=dotenv_layer,
        override=override,
        read_environ=read_environ,
        interpolate=field_info.interpolate,
    )
    # An unset variable resolves from the field default, which is what
    # `_process_field` records either way.
    return resolved.env_var_name, resolved.raw_value, resolved.source or "default"


def _leaf_spec(
    cls: "type[DotEnvConfig]", field_name: str, *, method_name: str = "load_field"
) -> FieldSpec:
    """Resolve a Python field path to the schema leaf it names.

    The single-field engine's fail-fast lookup, backed by the one schema walk
    (`iter_fields(recursive=True)`) that describes the leaves `load()` reads.
    The path is resolved before any dotfile I/O, so a typo fails the same way
    whatever the environment or `env_dir` looks like.

    Args:
        cls: The config class whose schema is searched.
        field_name: A top-level leaf name (``"port"``) or an exact dotted
            nested leaf path (``"db.port"``).
        method_name: The public method the caller used, so a path error names
            the method that was actually called.

    Returns:
        The matching `FieldSpec`.

    Raises:
        ValueError: If *field_name* names no leaf of the schema, or if the
            config tree contains a cyclic nested section.
        TypeAliasResolutionError: If a field annotation contains a type
            alias that cannot be expanded.
    """
    specs = list(cls.iter_fields(recursive=True))
    for spec in specs:
        if spec.dotted_name == field_name:
            return spec
    raise _unknown_leaf_path_error(cls, field_name, specs, method_name=method_name)


def _unknown_leaf_path_error(
    cls: "type[DotEnvConfig]",
    field_name: str,
    specs: list[FieldSpec],
    *,
    method_name: str = "load_field",
) -> ValueError:
    """Build the actionable diagnostic for a path that names no leaf.

    Reports only field paths and environment variable names the caller could
    have written — never a value — and names the exact mistake when it is
    recognisable: a nested section container, which is not a value, or an
    environment variable name, which is not a Python field path.
    """
    if _names_section_container(cls, field_name):
        children = ", ".join(
            spec.dotted_name for spec in specs if spec.dotted_name.startswith(f"{field_name}.")
        )
        detail = (
            f"pass one of its leaf fields instead: {children}"
            if children
            else "it declares no fields"
        )
        return ValueError(
            f"{cls.__name__}.{method_name}() takes a leaf field path, but {field_name!r} is a "
            f"nested config section; {detail}"
        )
    for spec in specs:
        if field_name in spec.env_vars:
            return ValueError(
                f"{cls.__name__}.{method_name}() takes a Python field path, but {field_name!r} "
                f"is the environment variable name of {spec.dotted_name!r}; pass "
                f"{spec.dotted_name!r} instead"
            )
    if not specs:
        return ValueError(
            f"{cls.__name__}.{method_name}() found no leaf field path {field_name!r}; "
            "this schema declares no leaf fields"
        )
    available = ", ".join(spec.dotted_name for spec in specs)
    return ValueError(
        f"{cls.__name__}.{method_name}() found no leaf field path {field_name!r}; "
        f"available leaf field paths: {available}"
    )


def _names_section_container(cls: "type[DotEnvConfig]", field_name: str) -> bool:
    """Whether *field_name* is a dotted path of nested section containers.

    Depth-aware, so ``"a.b"`` is recognised when ``b`` is a section too, and
    `nested_section_class()` expands type aliases exactly as loading does. A
    fieldless section is a container as well: it has no leaves to name, but it
    still is not a value.
    """
    section_cls = cls
    for part in field_name.split("."):
        entry = section_cls._fields.get(part)
        if entry is None:
            return False
        nested = nested_section_class(entry[0])
        if nested is None:
            return False
        section_cls = nested
    return True


def _enclosing_section_chain(
    cls: "type[DotEnvConfig]", field_path: tuple[str, ...]
) -> "tuple[type[DotEnvConfig], ...]":
    """The section classes enclosing one leaf, outermost first.

    Mirrors the `parent_section_chain` a full load builds while it recurses:
    the root class followed by each section the leaf's path passes through,
    excluding the section that declares the leaf. `load_field()` hands it on
    so an inherited policy resolves exactly as it does for `load()`.
    """
    sections: list[type[DotEnvConfig]] = [cls]
    for name in field_path[:-1]:
        # A leaf's path intermediates are sections by construction: the schema
        # walk produces a dotted path only by descending into one.
        sections.append(
            cast("type[DotEnvConfig]", nested_section_class(sections[-1]._fields[name][0]))
        )
    return tuple(sections[:-1])


def _resolve_default_value(
    field_name: str,
    field_type: TypeForm[Any],
    field_info: FieldInfo,
    env_var_name: str,
    *,
    dotenv_layer: DotenvLayer | None,
    read_environ: bool,
) -> tuple[Any, str | None]:
    """Resolve a defaulted field's value: default / factory, interpolation, coercion.

    Shared by the missing-value path and the empty-external-value path — once
    layer selection has picked a present empty string ``""`` (which suppresses
    lower external layers rather than falling through), a non-Optional scalar
    resolves its field default exactly like an absent key. The caller validates
    the result afterwards and is responsible for rejecting required fields
    (they have no default).

    A literal str default is a template: its ${VAR} / ${VAR:-default}
    references resolve at load time through interpolate_value, the same entry
    point the .env file layer uses, against the fully merged dotfile layer over
    os.environ — every merged key visible to every reference, unlike the file
    layer's progressive merged-key order (with an empty layer when
    read_dotfiles=False, or os.environ alone on a dictionary load where
    dotenv_layer is None) — independent of the override knob.
    read_environ=False excludes os.environ from this base too: the merged
    dotfile values when a layer was read, an empty mapping when none was (so
    references resolve to "" or the :- default). String defaults, including
    factory results, are coerced below for non-str field types. Other
    default_factory results stay verbatim, except a scalar ``Path`` one:
    like a ``Path`` default value it finalizes through `_finalize_path()` so
    the field's `resolve_path` / `require_exists` options apply on this path
    too (unconditionally, even with ``validate=False``, matching string
    coercion and typed override adoption). The "${" membership
    check keeps ordinary defaults off the interpolation path entirely;
    resolution re-runs on every load()/reload(), so a changed environment
    re-resolves the template. When ``field_info.interpolate`` is False, literal
    string defaults stay verbatim.

    Args:
        field_name: Name of the field
        field_type: Type annotation for the field
        field_info: Field metadata
        env_var_name: Environment variable name for error messages
        dotenv_layer: The merged dotfile layer for this load, or None
        read_environ: Whether the process environment backs interpolation

    Returns:
        The resolved value, plus the unresolved template when the value came
        from an interpolated string default (None otherwise) so the caller can
        report the template in place of the resolution.

    Raises:
        TypeCoercionError: If a str default does not coerce to the field type,
            or a typed Path default fails its existence check.
    """
    template: str | None = None
    value = field_info.get_default()
    if (
        field_info.interpolate
        and field_info.default_factory is None
        and isinstance(value, str)
        and "${" in value
    ):
        # ChainMap gives the layer-over-environ lookup order without copying
        # the process environment.
        if read_environ:
            base: Mapping[str, str] = (
                ChainMap(dotenv_layer.values, os.environ)
                if dotenv_layer is not None
                else os.environ
            )
        else:
            base = dotenv_layer.values if dotenv_layer is not None else {}
        # Keep the unresolved template for error reporting: a reference can
        # pull secret material out of the layer or os.environ, and the resolved
        # value would otherwise reach the error text verbatim for a plainly
        # typed field (masking keys off the declared type, so it does not
        # engage for int/list/etc.). The template is also the better
        # diagnostic — it is what the caller wrote.
        template = value
        value = interpolate_value(value, base)
    # Route str defaults for non-str field types through coercion. Historically
    # the verbatim default bypassed coerce_value, so a SecretStr str-default
    # leaked as a plaintext str (repr exposed it, the pickle guard was
    # bypassed, get_secret_value raised), an int str-default skipped
    # constraints, a bool str-default stayed truthy, and DSN/UUID/Path/Json/list
    # str-defaults were type-confused. The unwrap gate (unwrapped type is
    # exactly ``str``) keeps str defaults for str-ish fields — including
    # Optional[str] default='' — untouched, preserving the Optional
    # empty-string -> None semantics. Non-str defaults (int 8000,
    # default_factory=list) are left alone. Validation runs afterwards on the
    # typed value, so constraints fire.
    if isinstance(value, str) and unwrap_optional(field_type) is not str:
        if template is None or (field_info.sensitive and not _is_dsn_field(field_type)):
            value = _coerce_field_value(field_name, value, field_type, env_var_name, field_info)
        else:
            # Report the template, never the resolved value — even for
            # sensitive types (e.g. BaseDsn subclasses), because prior to
            # successful wrapping ``value`` is still a plain str. Carry no
            # upstream coercion text (which can quote fragments or escaped
            # forms of the resolved secret), and raise via
            # ``_raise_without_context`` below so both ``__cause__`` and
            # ``__context__`` stay ``None`` even during caller error handling.
            coercion_failed = False
            try:
                value = coerce_value(field_name, value, field_type, env_var_name, field_info)
            except TypeCoercionError:
                coercion_failed = True
            if coercion_failed:
                _raise_without_context(
                    TypeCoercionError(
                        field_name=field_name,
                        value=template,
                        field_type=field_type,
                        env_var_name=env_var_name,
                        error_msg="resolved template value was redacted because coercion failed",
                    )
                )
    elif isinstance(value, Path) and unwrap_optional(field_type) is Path:
        # A typed Path default never reaches the coercion branch above, so
        # without this it skipped the resolve_path/require_exists options every
        # other Path surface (string coercion, typed overrides) applies. The
        # shared helper keeps masking and diagnostics identical; this branch
        # only sees Path-instance defaults because a str default for a Path
        # field was already coerced and finalized there, exactly once.
        value = _finalize_path(field_name, value, field_type, field_info, env_var_name)
    return value, template


def _unknown_env_var_names(
    schema: ConfigEnvSchema,
    *,
    env_source: Mapping[str, str] | None,
    dotenv_layer: DotenvLayer | None,
    read_environ: bool,
    extra_policy_scope: Literal["all", "dotenv"],
) -> list[str]:
    """Candidate keys in scope that no field in the tree recognises, sorted.

    Gathers this load's candidate keys, then hands them to the shared
    `filter_unknown_env_vars()` engine, so `extra_policy` applies exactly the
    scope, recognition, and exemption rules every other namespace inspection
    uses. A dict load's candidates are exactly its keys, before prefix-scope
    filtering; each leaf's Python name is also recognised there, matching
    `load_from_dict()`'s documented field-name fallback. An environment load
    inspects the merged dotfile values and, unless *extra_policy_scope* is
    `"dotenv"`, the process environment (only when *read_environ*) — even
    though `override` picks only one of them as the value source: a key that
    would be ignored today is still a typo worth reporting. That process
    environment is read through `real_environ_keys()`, so on Windows an
    OS-uppercased key is matched to the declared spelling `load()` itself
    resolves, while the dotfile layer and a dict load stay strictly
    case-sensitive.

    The scope only narrows which sources are *checked*; it never changes which
    sources supply field values, so a `"dotenv"` load still reads the process
    environment for a field with no dotfile value and for `${VAR}` references.

    A tree with no boundary of its own has no scope to filter by, so every
    candidate is in scope: either it declares no `env_prefix` anywhere, or its
    empty-prefix root keeps a leaf that reads an unprefixed variable next to
    prefixed child sections. Both cases are reachable for the application's
    own dotfiles with `read_environ=False`, for a `"dotenv"`-scoped load, and
    for validating dict loads (whose candidates the caller's dict bounds);
    loads that read the ambient process environment are gated by
    `_check_strict_policy_scope`.
    """
    if env_source is not None:
        candidates = set(env_source) - schema.dict_field_names
    else:
        include_environ = read_environ and extra_policy_scope == "all"
        candidates = real_environ_keys(schema) if include_environ else set()
        if dotenv_layer is not None:
            candidates.update(dotenv_layer.values)
    return filter_unknown_env_vars(candidates, schema)


def _check_unknown_env_vars(
    cls: "type[DotEnvConfig]",
    *,
    env_source: Mapping[str, str] | None,
    dotenv_layer: DotenvLayer | None,
    read_environ: bool,
    errors: list[ValidationError],
    schema: ConfigEnvSchema | None = None,
) -> None:
    """Apply the root class's `extra_policy` to one load.

    Called once per root load: the policy of the class named in `load()`,
    `reload()`, or `load_from_dict()` governs its whole nested tree, so
    nested loads never run it again — no duplicate warnings or errors.
    `warn` logs one names-only warning listing every unknown key, sorted;
    `forbid` appends one `UnknownFieldError` per key to *errors* so they
    aggregate with field errors like any other validation failure. Names and
    prefixes allowlisted through any class's `extra_ignored_vars` /
    `extra_ignored_prefixes` are recognised and never reported.

    Args:
        cls: The root config class whose policy and `extra_policy_scope` govern
            this load. The scope selects which layers are checked and never
            changes value loading.
        env_source: The mapping of a `load_from_dict()` call, else None.
        dotenv_layer: The merged dotfile layer, or None when the load has no
            file layer (a dict load).
        read_environ: Whether `os.environ` joins the candidate set — an
            environment load only; a dict load's candidates are its own keys.
        errors: The root load's collected errors; `forbid` appends to it.
        schema: The tree's already-computed `ConfigEnvSchema`, when the caller
            has one: `load()` / `reload()` compute it once for a strict policy
            and hand it on. `None` computes it here, as a dict load does (an
            ignored policy returns before either).
    """
    policy = cls.extra_policy
    if policy == "ignore":
        return
    if schema is None:
        try:
            schema = env_schema(cls)
        except TypeAliasResolutionError:
            # Field processing resolves the same annotation and reports a
            # field-scoped TypeCoercionError with its input masked. A partial
            # schema cannot support unknown-key classification, so defer to it.
            return
    unknown = _unknown_env_var_names(
        schema,
        env_source=env_source,
        dotenv_layer=dotenv_layer,
        read_environ=read_environ,
        extra_policy_scope=cls.extra_policy_scope,
    )
    if not unknown:
        return
    if policy == "warn":
        logger.warning(
            f"{cls.__name__} extra_policy='warn': unknown environment variable(s) in "
            f"scope: {', '.join(unknown)}. Remove them, add matching fields, list them "
            "in extra_ignored_vars or extra_ignored_prefixes, or set "
            "extra_policy='forbid' to raise instead."
        )
        return
    errors.extend(UnknownFieldError(env_var_name=name) for name in unknown)


def _check_strict_policy_scope(
    cls: "type[DotEnvConfig]", *, read_environ: bool
) -> ConfigEnvSchema | None:
    """Build a strict load's schema and reject an unscoped ambient scan.

    Only guards process-environment scans (`load()` / `reload()` with
    `read_environ=True` and `extra_policy_scope="all"`): `os.environ` is a
    shared, unbounded namespace, so without a prefix scope every unrelated
    variable would be reported as unknown. A dotfile-only load is config-owned
    and needs no prefix, a dict load's candidates are bounded by the caller's
    dict, and an `extra_policy_scope="dotenv"` load checks only the dotfiles
    while still reading the process environment for values.

    Args:
        cls: The root config class being loaded.
        read_environ: Whether this load reads the process environment.

    Returns:
        The tree's `ConfigEnvSchema` for every strict policy, so the caller can
        reuse it for unknown-key scanning without a second tree walk. `None`
        for an ignored policy.

    Raises:
        ValueError: If *cls* sets `extra_policy` to `warn`/`forbid`, the load
            reads the process environment, `extra_policy_scope` is `"all"`,
            and the tree has no prefix scope covering every leaf (see
            `validate_strict_policy_scope`).
    """
    if cls.extra_policy == "ignore":
        return None
    # Cyclic configs raise their existing ValueError from this walk, before
    # any dotfile I/O — the same fail-fast point as the scope check itself.
    try:
        schema = env_schema(cls)
    except TypeAliasResolutionError:
        # _load_fields() reports the bad annotation through _process_field(),
        # preserving the public TypeCoercionError and redacted field value.
        return None
    if read_environ and cls.extra_policy_scope == "all":
        validate_strict_policy_scope(
            cls,
            schema,
            subject=f"sets extra_policy={cls.extra_policy!r}",
            suggest_dotenv_scope=True,
        )
    return schema


def _iter_slot_names(cls: type) -> list[str]:
    """Instance attribute names declared in ``__slots__`` across *cls*'s MRO.

    The member descriptors created by ``type`` are the authoritative record:
    their keys already include private name mangling, and they remain available
    when ``__slots__`` was a one-shot iterable consumed during class creation.
    ``__dict__`` / ``__weakref__`` are storage plumbing rather than copyable
    values, and a name declared by more than one class in the hierarchy names
    one attribute — the most-derived declaration wins.
    """
    names: dict[str, None] = {}
    for klass in cls.__mro__:
        for name, descriptor in klass.__dict__.items():
            if name not in ("__dict__", "__weakref__") and isinstance(
                descriptor, MemberDescriptorType
            ):
                names.setdefault(name, None)
    return list(names)


def _clone_staging_instance(instance: "DotEnvConfig") -> "DotEnvConfig":
    """Allocate an isolated shallow clone of *instance* to stage work on.

    Used by `reload()` to stage a load before committing it, and by
    `with_overrides()` to build its result copy (`_clone_nested_sections()`
    adds the per-section isolation that copy needs).

    ``object.__new__`` allocates without running ``__init__``, so a subclass
    with required constructor arguments reloads like any other. The clone is
    never built through ``copy``, so a subclass's custom ``__copy__`` cannot
    change or reject reload semantics. Instance state is copied shallowly:
    ``__dict__`` (field values plus custom attributes a ``post_load()`` hook
    may read) and every populated MRO slot. The values themselves stay
    shared, exactly as a direct reload would observe them.
    """
    staging = object.__new__(type(instance))
    object.__setattr__(staging, "__dict__", instance.__dict__.copy())
    for name in _iter_slot_names(type(instance)):
        try:
            value = object.__getattribute__(instance, name)
        except AttributeError:
            continue  # Slot declared but never populated on the source instance.
        object.__setattr__(staging, name, value)
    return staging


def _commit_staged_state(target: "DotEnvConfig", staging: "DotEnvConfig") -> None:
    """Commit a fully staged reload state onto *target*, with bindings replaced together.

    ``__dict__`` is replaced wholesale, so field assignments, hook mutations,
    and attributes a ``post_load()`` hook deleted all land together. Each MRO
    slot is then set or deleted to match the staged bindings. Only call this
    after every load, validation, and ``post_load()`` step has succeeded.
    """
    object.__setattr__(target, "__dict__", staging.__dict__.copy())
    for name in _iter_slot_names(type(target)):
        try:
            staged_value = object.__getattribute__(staging, name)
        except AttributeError:
            # A slot unset on staging may already be unset on the target too.
            with suppress(AttributeError):
                object.__delattr__(target, name)
        else:
            object.__setattr__(target, name, staged_value)


def _resolve_parent_policies(
    chain: "tuple[type[DotEnvConfig], ...]",
) -> SectionPolicies | None:
    """Fold section policies across an ancestor class chain, outermost first.

    Returns ``None`` when *chain* is empty (a root or standalone instance).
    Re-folding on ``reload()`` rather than replaying a cached snapshot ensures
    direct nested reloads observe class-level policy changes on any ancestor,
    matching a root reload.
    """
    policies: SectionPolicies | None = None
    for ancestor in chain:
        policies = resolve_section_policies(ancestor, policies)
    return policies


def _clear_staging_instance(staging: "DotEnvConfig") -> None:
    """Detach all borrowed attributes from *staging* before finalization.

    A subclass implementing ``__del__`` could otherwise release or close
    resources borrowed during the shallow clone when *staging* is garbage
    collected. Clearing ``__dict__`` and every MRO slot leaves the caller's
    live instance as the sole owner of those attributes on both successful
    and failed reloads.
    """
    object.__getattribute__(staging, "__dict__").clear()
    for name in _iter_slot_names(type(staging)):
        with suppress(AttributeError):
            object.__delattr__(staging, name)


# Objects that never hold instance-owned references to a cloned nested section
# (or whose referents belong to global interpreter/module state rather than the
# returned copy).
_NON_TRAVERSED_REFERENT_TYPES = (
    type,
    ModuleType,
    FrameType,
    CodeType,
    TracebackType,
    str,
    bytes,
    bytearray,
    int,
    float,
    complex,
    bool,
    type(None),
)


def _bound_field_value(instance: "DotEnvConfig", field_name: str) -> object:
    """Read *field_name* from *instance* without triggering a custom ``__getattr__``."""
    try:
        return object.__getattribute__(instance, field_name)
    except AttributeError:
        return None


def _clone_nested_sections(
    instance: "DotEnvConfig",
    clones: list["DotEnvConfig"],
    cloned_bindings: list[tuple["DotEnvConfig", str, "DotEnvConfig"]],
) -> None:
    """Detach every declared field value and nested section from its source.

    `_clone_staging_instance()` copies attribute bindings shallowly. Override
    hooks may mutate field containers in place as well as assign to sections,
    so leaf values use the same smart deep copy as per-load defaults and every
    nested section is cloned in turn. *clones* records each allocation for
    failure cleanup without relying on attributes a hook may have changed, and
    *cloned_bindings* records each ``(parent, field_name, child_clone)`` edge
    in preorder so the success path can verify untouched trees without walking
    the object graph.
    """
    for field_name, (field_type, _field_info) in type(instance)._fields.items():
        if resolve_nested_section(field_type) is None:
            if hasattr(instance, field_name):
                setattr(instance, field_name, smart_deepcopy(getattr(instance, field_name)))
            continue
        section = getattr(instance, field_name, None)
        if not isinstance(section, DotEnvConfig):
            # An inactive Optional[NestedConfig] is None (or a hook may have
            # deleted or replaced the attribute); there is no section state to
            # clone.
            continue
        clone = _clone_staging_instance(section)
        clones.append(clone)
        cloned_bindings.append((instance, field_name, clone))
        _clone_nested_sections(clone, clones, cloned_bindings)
        setattr(instance, field_name, clone)


def _clear_detached_section_clones(
    instance: "DotEnvConfig",
    clones: list["DotEnvConfig"],
    cloned_bindings: list[tuple["DotEnvConfig", str, "DotEnvConfig"]],
) -> None:
    """Clear nested clones a successful override hook detached from the result.

    A clone still reachable from *instance* — through its declared fields,
    custom attributes, slots, closures, bound methods, built-in containers, or
    arbitrary wrapper objects (such as `SimpleNamespace` or slotted classes) —
    stays completely intact. Only a clone no longer reachable from *instance*
    is cleared, so its finalizer cannot release resources borrowed from the
    source config when the dropped clone is garbage collected.
    """
    if len(clones) <= 1:
        return

    # Fast path: when every cloned section is still bound to its original
    # parent field, no hook detached a section and no graph walk is needed.
    attached: set[int] = {id(instance)}
    for parent, field_name, child in cloned_bindings:
        if id(parent) in attached and _bound_field_value(parent, field_name) is child:
            attached.add(id(child))
    if len(attached) == len(clones):
        return

    # A hook deleted or replaced at least one section attribute. Walk outgoing
    # runtime references via `gc.get_referents` (CPython's `tp_traverse`, which
    # descends through any object's __dict__, __slots__, containers, closures,
    # and C-extension wrappers without invoking user properties or __getattr__),
    # skipping types, modules, frames/code, primitives, and function __globals__.
    target_ids = {id(staged) for staged in clones[1:]}
    seen: set[int] = set()
    retained: set[int] = set()
    pending: list[object] = [instance]
    while pending and len(retained) < len(target_ids):
        current = pending.pop()
        current_id = id(current)
        if current_id in seen:
            continue
        seen.add(current_id)
        if current_id in target_ids:
            retained.add(current_id)
        if isinstance(current, _NON_TRAVERSED_REFERENT_TYPES):
            continue
        if isinstance(current, FunctionType):
            if current.__closure__ is not None:
                pending.extend(current.__closure__)
            if current.__defaults__ is not None:
                pending.append(current.__defaults__)
            if current.__kwdefaults__ is not None:
                pending.append(current.__kwdefaults__)
            if current.__dict__:
                pending.append(current.__dict__)
            continue
        pending.extend(gc.get_referents(current))

    for staged in reversed(clones[1:]):
        if id(staged) not in retained:
            _clear_staging_instance(staged)


class DotEnvConfig(metaclass=ConfigMeta):
    """Base class for type-safe environment configuration.

    Subclass this to define your configuration schema using type annotations
    and `Field()` descriptors. The metaclass automatically discovers fields,
    and `load()` reads from environment variables and `.env` files.

    When to use:
        - When you need type-safe configuration from environment variables
        - When you want automatic `.env` file loading with cascading
        - When you need validation constraints on config values
        - When you want IDE autocomplete and type checker support for config

    When NOT to use:
        - If you need configuration from YAML/TOML/JSON files (this library
          is specifically for environment variables and `.env` files)
        - If you need non-optional Union types (e.g., `str | int`)

    Class attributes:
        env_prefix: Prefix prepended to every field's environment variable
            name (default `""`, no prefix). Fields with an `alias` ignore it.
        strip_strings: Default strip mode for string-like and date fields
            (default `False`). When `True`, raw values of `str`/`SecretStr`/`date`
            (and their Optional forms and `str` subclasses) are whitespace-stripped
            before coercion. Per-field `Field(strip=...)` overrides this setting. A
            nested config section inherits it unless the nested class declares
            its own.
        url_unquote_secrets: Whether `SecretStr` values are URL-unquoted
            (default `True`). When `False`, percent-encoded secrets reach the
            field byte-for-byte. Per-field `Field(url_unquote=...)` overrides
            this setting, and a nested config section inherits it unless the
            nested class declares its own.
        interpolate_values: Whether `${VAR}` / `${VAR:-default}` references
            are resolved in dotfile values and in literal string defaults
            (default `True`). When `False`, those fields receive the text as
            written. Per-field `Field(interpolate=...)` overrides this
            setting, and a nested config section inherits it unless the nested
            class declares its own. Values from the process environment and
            `load_from_dict()` are never interpolated either way.
        allow_non_finite: Whether `float` and `Decimal` fields accept `NaN`,
            `+inf`, and `-inf` when they declare no `ge`/`le`/`gt`/`lt` bound
            (default `True`, the 1.x behaviour). Set it to `False` to require
            finite values across the class; per-field `Field(finite=True)`
            opts one field in and `Field(finite=False)` opts an unbounded
            field back out. A nested config section inherits this setting
            unless the nested class declares its own. A bounded numeric field
            always requires a finite value, regardless of this policy.
        env_selector_var: Absolute name of the process environment variable
            that selects the environment when `load()` gets no explicit `env`
            (default `None`). It wins over `ENV`, an empty value falls through,
            and `env_prefix` is never applied — like an alias. The resolved
            name is recorded in `LoadParams`, so a bare `reload()` keeps it.
        extra_policy: What to do with candidate keys selected for this load's
            unknown-key scan that no field in the config tree recognises (default
            `"ignore"`). `"warn"` logs one names-only warning per load;
            `"forbid"` raises an `UnknownFieldError` per key, aggregated like
            any other validation error. The root class's setting governs its
            whole nested tree, and whenever the scan includes the process
            environment (the default `extra_policy_scope="all"`), `warn` /
            `forbid` require either a non-empty root `env_prefix`, or an
            empty-prefix root container with at least one prefixed child
            section where every leaf sits under a prefixed section or
            declares a non-empty `alias`. Candidate scope compares
            case-insensitively, so a key whose case differs from a declared
            prefix (`app_port` under `APP_`) is still checked; the exact and
            prefix exemptions below stay literal and case-sensitive. On
            Windows the implicit process environment is matched to declared
            spellings the way `load()` reads it; dotfiles and dictionary
            loads stay case-sensitive on every platform.
        extra_policy_scope: Which sources the `extra_policy` scan checks
            (default `"all"`). `"all"` checks the process environment (when
            the load reads it) and the merged `.env` values; `"dotenv"`
            checks only the `.env` values, leaving ambient process variables
            out of the scan. Dictionary loads (`load_from_dict()`) are
            unchanged and check the caller's dict keys under either scope.
            Values are unaffected either way: with `read_environ=True`,
            process environment values, `override`, `${VAR}` interpolation,
            and field provenance load exactly as they do under `"all"`. This is what lets an unprefixed config enforce
            `warn`/`forbid` on its own dotfiles without the prefix scope an
            ambient scan requires. The root class's setting governs its whole
            load; a nested section's own value is inert until that section is
            loaded directly. `find_unknown_env_vars()` deliberately ignores
            it — that scan's sources are its own `read_environ` /
            `read_dotfiles` arguments.
        extra_ignored_vars: Exact environment variable names to exempt from
            the `extra_policy` scan (default `frozenset()`, no exemptions).
            Entries are used exactly as written — full, exact, and
            case-sensitive, with no prefixing, globs, stripping, or case
            folding — and accumulate across the nested config tree, so a
            nested section can exempt a variable in its own prefix. A name a
            real field already reads is harmless. The declaration itself
            never becomes a field and never appears in `describe()` output;
            a non-`frozenset` container, a non-`str` entry, or an
            empty/whitespace-only entry fails at class-definition time.
        extra_ignored_prefixes: Environment variable name prefixes to exempt
            from the `extra_policy` scan (default `frozenset()`, no
            exemptions), for variables an application shares its namespace
            with but does not model — a runtime toggle namespace such as
            `APP_FEATURE_` or an observability SDK's `APP_OTEL_`. A candidate
            is exempt when it starts with any entry, compared literally and
            case-sensitively: no globbing, case folding, or composition with
            `env_prefix`, and a nested section's entries accumulate into the
            root scan. The most specific prefix wins: an entry exempts a
            candidate only when it is at least as long, measured case-folded,
            as the longest declared `env_prefix` the candidate also matches,
            so a broad `APP_` cannot shadow a more-specific `APP_DB_` section
            while `APP_OTEL_` still covers its own namespace. Because a prefix
            exemption is not a namespace declaration, it never appears in
            `env_prefixes()`, `describe()`, or `generate_env_example()`, and it
            never supplies the prefix scope a strict `extra_policy` requires.
            Validation matches `extra_ignored_vars`: a `frozenset` of
            non-empty, non-whitespace strings, checked at class-definition
            time.

        Every knob above is a class variable (`ClassVar[...]`), not a field
        and not an instance attribute. Override one in a subclass with an
        unannotated assignment (`strip_strings = True`) or a matching
        `ClassVar[...]` annotation. The instance-attribute spelling
        (`strip_strings: bool = True`) still loads at runtime, but static type
        checkers now reject it as an incompatible override.

    Example:
        ```python
        class AppConfig(DotEnvConfig):
            env_prefix = "APP_"
            strip_strings = True

            # Required fields
            database_url: str = Field()
            api_key: str = Required

            # Optional with defaults
            debug: bool = Field(default=False)
            port: int = Field(default=8000, ge=1, le=65535)

            # With validation
            pool_size: int = Field(default=10, ge=1, le=100)

            # Opt out of the class-level stripping for this field
            literal: str = Field(strip=False)

        # Load configuration
        config = AppConfig.load(env="dev")
        print(config.database_url)
        ```

    See Also:
        - [`Field`][dotenvmodel.fields.Field]: For defining field constraints and defaults.
        - [`load`][dotenvmodel.config.DotEnvConfig.load]: For loading from environment.
        - [`load_from_dict`][dotenvmodel.config.DotEnvConfig.load_from_dict]: For testing.
    """

    _fields: builtins.dict[str, tuple[Any, FieldInfo]]
    _loaded: bool = False
    # Load provenance: direct leaf field name -> the layer that supplied its
    # value. None until a load commits (bare instances and instances whose
    # load is still running). Replaced wholesale per load, never mutated, so
    # the read-only view and reload staging stay consistent, and so pickling
    # stays a plain dict copy.
    _field_sources: builtins.dict[str, FieldSource] | None = None
    # The environment variable name that supplied each leaf's value, mirroring
    # `_field_sources`: the exact alias that won for an externally sourced
    # value, or None when a default, an override, or a bare Python field-name
    # dict fallback produced it. Replaced wholesale per load beside
    # `_field_sources`, so both maps always carry the same keys. It stores
    # names only, never values, so it stays a plain picklable dict.
    _field_env_vars: builtins.dict[str, str | None] | None = None
    # Resolved load settings from the most recent load()/reload(); None
    # until an environment load succeeds. load_from_dict() records nothing
    # — a dict load has no environment parameters to record, so
    # loaded_with() raises for its instances.
    _load_params: LoadParams | None = None
    # The override tree the last successful load()/reload()/with_overrides()
    # applied, so a bare reload() replays it. None whenever no overrides (or an
    # empty mapping) were applied, which keeps override-free instances plain
    # picklable objects. See _RecordedOverrides for the secret-safety contract.
    _load_overrides: _RecordedOverrides | None = None
    # Whether the load that produced this instance read the process environment.
    # Every nested section records it too, so a direct with_overrides() call on
    # that section resolves blank-value default templates under the same policy.
    _read_environ: bool = True
    # Enclosing section class chain (outermost first) when this instance was
    # loaded as a nested section; empty for root/standalone instances. Re-folded
    # on reload() so direct nested reloads observe ancestor policy changes,
    # matching a root reload().
    _parent_section_chain: "tuple[type[DotEnvConfig], ...]" = ()
    # Bare annotation only — no assignment. An actual `= None` here would
    # place a real entry in DotEnvConfig.__dict__, making has_cached() treat
    # the base class as already-cached and letting reset_cached() delete the
    # class-body default (an irreversible process-wide mutation). The
    # annotation alone gives type checkers the declaration without a runtime
    # entry; per-subclass entries are set by the caching module.
    _cached_instance: ClassVar["DotEnvConfig | None"]
    # Class-level knobs: class state, never environment-backed fields. A
    # subclass overrides one with an unannotated assignment or a matching
    # `ClassVar[...]`; the metaclass's `_CLASS_SETTINGS` keeps both spellings
    # out of the field map.
    env_prefix: ClassVar[str] = ""
    strip_strings: ClassVar[bool] = False
    # Class-level defaults for the per-field value-fidelity options; resolved
    # per section at load time, with nested sections inheriting from their
    # enclosing section unless overridden on the nested class or an
    # intermediate base/mixin.
    url_unquote_secrets: ClassVar[bool] = True
    interpolate_values: ClassVar[bool] = True
    # Whether unbounded float/Decimal fields may hold NaN and signed
    # infinities. Inherited by nested sections like the other processing
    # policies; per-field Field(finite=...) wins.
    allow_non_finite: ClassVar[bool] = True
    # Absolute name of the variable that selects the environment (no prefix);
    # consulted only when load() receives no explicit env.
    env_selector_var: ClassVar[str | None] = None
    # Unknown-key policy for this class's load; the root class's value governs
    # its whole nested tree. Candidate scope compares case-insensitively while
    # the exact and prefix exemptions below stay literal.
    extra_policy: ClassVar[Literal["ignore", "warn", "forbid"]] = "ignore"
    # Which sources the extra_policy scan checks. "all" (the default) checks
    # the process environment and the dotfiles; "dotenv" checks only the
    # dotfiles, so an unprefixed config can keep read_environ=True and still
    # enforce a strict policy on its own .env files. The root class's setting
    # governs its whole load, and it never changes which sources supply values.
    extra_policy_scope: ClassVar[Literal["all", "dotenv"]] = "all"
    # Exact env var names exempted from the extra_policy scan. Used as written
    # (full, exact, case-sensitive) and accumulated across the nested tree;
    # the metaclass validates the declaration at class-definition time.
    extra_ignored_vars: ClassVar[frozenset[str]] = frozenset()
    # Env var name prefixes exempted from the extra_policy scan. Matching is a
    # literal, case-sensitive `startswith` accumulated across the nested tree,
    # resolved by the longest matching declared prefix (lengths compared
    # case-folded): a broad entry never hides a more-specific nested section.
    # An exemption only — it never supplies prefix scope and never advertises a
    # namespace through env_prefixes()/describe().
    extra_ignored_prefixes: ClassVar[frozenset[str]] = frozenset()

    def _process_field(
        self,
        field_name: str,
        field_type: type,
        field_info: FieldInfo,
        raw_value: str | None,
        env_var_name: str,
        *,
        raw_source: FieldSource,
        env_source: Mapping[str, str] | None = None,
        validate: bool = True,
        require_explicit: bool = False,
        dotenv_layer: DotenvLayer | None = None,
        override: bool = False,
        read_environ: bool,
        section_policies: SectionPolicies,
        parent_section_chain: "tuple[type[DotEnvConfig], ...]",
        section_ancestors: "tuple[type[DotEnvConfig], ...]",
        nested_overrides: Mapping[str, object] | None = None,
    ) -> _ProcessedField:
        """
        Process a single field: handle missing values, coerce, and validate.

        Args:
            field_name: Name of the field
            field_type: Type annotation for the field; type aliases are
                expanded before any other processing
            field_info: Field metadata, with the section's effective
                `url_unquote` / `interpolate` / `finite` values already
                resolved into it by `_load_fields`, `_apply_overrides`, or
                `load_field()`'s schema walk
            raw_value: Raw string value from environment (or None)
            env_var_name: Environment variable name that supplied the value (or
                primary alias when overridden or missing), used for coercion,
                constraint, and validator errors
            raw_source: The layer `raw_value` came from. Every default path
                records `"default"` instead, so pass the layer the value would
                otherwise have come from (`"default"` when there is none).
            env_source: The source passed to the enclosing `_load_fields` call
                (None for real env vars, or a dict for `load_from_dict`).
                Forwarded to nested `DotEnvConfig` fields so they resolve
                from the same source as their parent.
            validate: Whether to perform validation (default: True)
            require_explicit: Reject a value that would resolve from the
                field's own default rather than an external layer. Both
                `"default"` transition sites — an unset variable and a blank
                value that falls back for a non-`Optional` field — raise
                `MissingFieldError` before `default_factory`, a `${VAR}`
                template, or default validation runs. Only
                `load_field_with_source()` / `load_field()` set it; a
                whole-config load keeps the default fallback.
            dotenv_layer: The merged dotfile layer passed to the enclosing
                `_load_fields` call. Forwarded to nested `DotEnvConfig`
                fields so they resolve file values through the same layers
                as their parent.
            override: The override policy of the enclosing load, forwarded
                to nested `DotEnvConfig` fields alongside `dotenv_layer`.
            read_environ: Whether the process environment is consulted as a
                value source, forwarded to nested `DotEnvConfig` fields and
                gating the string-default interpolation base.
            section_policies: The policies resolved for the class being
                loaded. Supplies this field's own `strip` default — when
                `field_info.strip` is unset — and is forwarded as the parent
                policies of a nested `DotEnvConfig` section.
            parent_section_chain: Enclosing section classes (outermost first)
                above the current class, extended with `type(self)` when
                loading a nested `DotEnvConfig` section so direct nested
                `reload()` can re-resolve ancestor policies.
            section_ancestors: Classes on the active nested-section path,
                including the current class. Used to reject a cyclic section
                declaration before recursively loading it.
            nested_overrides: The override mapping for a nested section's own
                fields, forwarded to its `_load_fields()` call. Ignored for a
                leaf field, whose overrides `_load_fields()` has already
                adopted before calling this method.

        Returns:
            The processed and validated value, plus the `FieldSource` that
            supplied it (`None` source for a nested section container).

        Raises:
            MissingFieldError: If required field is missing
            TypeCoercionError: If the value cannot be coerced to the field type,
                if a custom validator returns None for a non-optional field,
                or if the field's declared type contains an alias that cannot
                be expanded
            ConstraintViolationError: If the value fails a built-in constraint
                or the custom validator hook rejects it
            ValidationError: If validation fails (umbrella; the specific
                subclasses above are the common cases)
        """
        try:
            field_type = resolve_type_aliases(field_type)
        except TypeAliasResolutionError as exc:
            # A cyclic or otherwise unexpandable alias is a defect in the
            # class declaration, reported through the same error path as any
            # other unusable field type. An unresolvable alias is treated as
            # sensitive, so the reported value never carries a secret.
            raise TypeCoercionError(
                field_name=field_name,
                value=_masked_report_value(raw_value, field_type)
                if _is_sensitive_field(field_info, field_type)
                else raw_value,
                error_msg=str(exc),
                field_type=field_type,
                env_var_name=env_var_name,
            ) from exc

        unwrapped_type = unwrap_optional(field_type)
        if _is_unusable_json(unwrapped_type):
            # Unlike a present value, a missing external value never reaches
            # coerce_value(). Reject the unusable declaration here as well so
            # a default cannot make it look valid. The unknown payload fails
            # closed as sensitive, matching coercion's error path.
            raise TypeCoercionError(
                field_name=field_name,
                value=SecretStr(SENSITIVE_MASK),
                error_msg=f"Unsupported type: {unwrapped_type}",
                field_type=unwrapped_type,
                env_var_name=env_var_name,
            )

        # A nested DotEnvConfig section (e.g. `oidc: OIDCSettings`, or an
        # optional `oidc: OIDCSettings | None`) is not a scalar to coerce — a
        # section resolves its own fields from the same env_source using its
        # own env_prefix, so it always goes through _load_fields() rather than
        # producing an unloaded instance whose fields never got populated.
        # `raw_value` (the value of an env var literally named after the field)
        # is ignored, exactly as for a plain section: no field reads that name.
        #
        # A plain section always loads. An optional section loads only when at
        # least one of its leaves has a usable value; otherwise it deactivates
        # to its declared default, or to None. `field_info.required` is
        # consulted only for the optional form: a plain section always resolves
        # through the nested class's own defaults, so its "Required" is
        # expressed on the nested class's fields instead. See
        # TestRequiredNestedConfigField below for that pinned behavior.
        section = resolve_nested_section(field_type)
        if section is not None:
            section_cls, optional = section
            if section_cls in section_ancestors:
                chain = " -> ".join(cls.__name__ for cls in (*section_ancestors, section_cls))
                raise ValueError(
                    f"cyclic nested configuration: {chain}; a DotEnvConfig class "
                    "cannot contain itself directly or indirectly"
                )

            def _load_section(
                *, empty: bool = False, instance: "DotEnvConfig | None" = None
            ) -> _ProcessedField:
                nested = section_cls() if instance is None else instance
                # Record this section's own override subtree before _load_fields()
                # runs, so direct nested `reload()` replays it and nested
                # `post_load()` observes the same load state as the root.
                nested._load_overrides = (
                    None if empty else record_overrides(section_cls, nested_overrides)
                )
                nested._load_fields(
                    {} if empty else env_source,
                    validate=validate,
                    dotenv_layer=None if empty else dotenv_layer,
                    override=override,
                    read_environ=read_environ,
                    # The root load already applied extra_policy across the whole
                    # tree; a nested load must not scan, warn, or raise again.
                    is_root=False,
                    parent_policies=section_policies,
                    parent_section_chain=(*parent_section_chain, type(self)),
                    section_ancestors=(*section_ancestors, type(nested)),
                    overrides=None if empty else nested_overrides,
                )
                return _ProcessedField(nested, None)

            if not optional:
                return _load_section()
            if nested_overrides is not None:
                active = True
            else:
                try:
                    active = _optional_section_is_active(
                        section_cls,
                        env_source=env_source,
                        dotenv_layer=dotenv_layer,
                        override=override,
                        read_environ=read_environ,
                        parent_policies=section_policies,
                    )
                except TypeAliasResolutionError:
                    # The normal nested load resolves the same annotation through
                    # `_process_field`, which owns the field-scoped coercion error
                    # and its redaction policy. Take that path rather than leaking
                    # the schema walker's lower-level exception.
                    active = True
            if active:
                return _load_section()

            if field_info.required:
                # `Field(...)` / `Required` / `...` on an optional section
                # means "this section must be populated": with no leaf value
                # there is nothing to fall back to, so it fails like any other
                # required field rather than resolving None. The section's own
                # env var is never read, and sibling leaves are NOT fallback
                # aliases for one another, so craft a section-specific hint
                # distinguishing required leaves from activation leaves.
                leaves = tuple(leaf_fields(section_cls))
                leaf_env_vars = tuple(name for leaf in leaves for name in leaf.env_vars)
                required_leaf_vars = tuple(leaf.env_var for leaf in leaves if leaf.required)
                if required_leaf_vars:
                    primary_var = required_leaf_vars[0]
                    required_list = ", ".join(required_leaf_vars)
                    all_list = ", ".join(leaf_env_vars)
                    section_hint = (
                        f"Section '{field_name}' is required: set its required variable(s) "
                        f"({required_list}) in your environment or .env file "
                        f"(setting any section leaf activates it: {all_list})"
                    )
                elif leaf_env_vars:
                    primary_var = leaf_env_vars[0]
                    all_list = ", ".join(leaf_env_vars)
                    section_hint = (
                        f"Section '{field_name}' is required: set any leaf of '{field_name}' "
                        f"({all_list}) in your environment or .env file to activate it"
                    )
                else:
                    primary_var = env_var_name
                    section_hint = (
                        f"Section '{field_name}' is required but declares no leaf fields "
                        "that can activate it"
                    )
                raise MissingFieldError(
                    field_name=field_name,
                    field_type=field_type,
                    env_var_name=primary_var,
                    hint=section_hint,
                )

            value, _template = _resolve_default_value(
                field_name,
                field_type,
                field_info,
                env_var_name,
                dotenv_layer=dotenv_layer,
                read_environ=read_environ,
            )
            if _is_unloaded_section_instance(value, section_cls):
                # `default_factory=Section` (or any factory that merely
                # constructs the class) means "build the section from its own
                # defaults". An empty in-memory load populates exactly those
                # defaults, without letting the blank external values that kept
                # the section inactive overwrite them.
                return _load_section(empty=True, instance=value)
            return _ProcessedField(value, None)

        # Missing-field errors always direct the caller to the primary name,
        # even when a present-but-empty fallback supplied the winning value.
        primary_env_var_name = field_info.aliases[0] if field_info.aliases else env_var_name

        # The unresolved ${VAR} template, when the value came from an
        # interpolated string default. Errors report it in place of the
        # resolution, which can carry secret material out of the dotfile
        # layer or os.environ. Stays None on every other path.
        template: str | None = None
        # The layer that supplied the value: the external winner until a
        # default path below replaces it.
        source: FieldSource = raw_source

        # Handle missing values
        if raw_value is None:
            # An unset field would resolve from `default`; `require_explicit`
            # rejects that before the default is built, so a factory never runs
            # and a `${VAR}` template never reads os.environ.
            if field_info.required or require_explicit:
                raise MissingFieldError(
                    field_name=field_name,
                    field_type=field_type,
                    env_var_name=primary_env_var_name,
                    fallback_env_var_names=field_info.fallback_aliases,
                )
            source = "default"
            value, template = _resolve_default_value(
                field_name,
                field_type,
                field_info,
                env_var_name,
                dotenv_layer=dotenv_layer,
                read_environ=read_environ,
            )
        else:
            # Decorator before-hooks run on the raw external value, ahead of
            # the built-in strip and coercion. A str result feeds the normal
            # strip/coerce path below; a non-str result is adopted directly
            # when it already matches the field's declared type (see
            # _typed_before_hook_result). They never see field defaults —
            # defaults are author-controlled values, not external input
            # needing normalization — and they run regardless of the
            # validate flag, like strip itself. Sensitive fields mask hook
            # failures here too: a before-hook sees the raw plaintext string.
            for hook in field_info.before_validators:
                raw_value = _run_field_validator(
                    field_name,
                    raw_value,
                    field_type,
                    field_info,
                    hook.resolve(self),
                    env_var_name,
                    rewrap_result=False,
                )

            if isinstance(raw_value, str):
                # Strip string-like raw values before coercion. This is value
                # processing, not validation — it runs regardless of the
                # validate flag, so min_length etc. see the final string. A
                # `date` joins the string-like branch explicitly: temporal
                # scalars are not string-like, and a calendar date string is
                # the only temporal field whose declared stripping applies.
                if is_string_like_type(field_type) or is_date_type(field_type):
                    strip_mode = field_info.strip
                    if strip_mode is None:
                        strip_mode = section_policies.strip_strings
                    # A value the declaration names verbatim is that member:
                    # member matching outranks normalization, so stripping
                    # never rewrites it.
                    if not matches_declared_member(field_type, raw_value):
                        raw_value = apply_strip(raw_value, strip_mode)

                # A whitespace-only external value is "unset" for a
                # non-string scalar, exactly like "". Normalizing here
                # (independently of strip_strings) reuses the empty-value
                # pipeline below: _coerce_bool would otherwise turn "   "
                # into False and silently invert a True default, and every
                # other scalar would raise instead of resolving its default.
                # Before-hooks above already saw the raw string and may have
                # replaced it. A date with stripping turned off keeps this
                # unset path: whitespace alone is not a date, it is a blank.
                if is_non_string_scalar_type(field_type) and raw_value and not raw_value.strip():
                    raw_value = ""

                # An empty external value means "unset" (None) for a bool
                # field, but _coerce_bool maps "" to False. Take the unset path
                # here instead of changing _coerce_bool, which also serves empty
                # items inside list[bool] and direct coerce_value() callers.
                if raw_value == "" and unwrap_optional(field_type) is bool:
                    value = None
                else:
                    try:
                        value = _coerce_field_value(
                            field_name, raw_value, field_type, env_var_name, field_info
                        )
                    except TypeCoercionError:
                        # A blank value that matched no Literal/Enum member is
                        # "unset" like the scalars above, so it joins the same
                        # default-resolution block below instead of surfacing a
                        # coercion error. An explicit "" or whitespace-only
                        # member never reaches here: matching runs first.
                        if not _blank_value_is_unset(raw_value, field_type, field_info):
                            raise
                        raw_value = ""
                        value = None
            else:
                value = _typed_before_hook_result(
                    field_name, raw_value, field_type, field_info, env_var_name
                )

            # Check if coercion resulted in None for a required field
            if value is None and field_info.required:
                raise MissingFieldError(
                    field_name=field_name,
                    field_type=field_type,
                    env_var_name=primary_env_var_name,
                    fallback_env_var_names=field_info.fallback_aliases,
                )

            # An empty external value that coerces to None is "unset" for a
            # non-Optional field, so a defaulted field resolves its default
            # rather than loading None — which would violate the declared type
            # and silently bypass the default, factory, string-default
            # coercion, constraints, and validators. Optional fields are
            # excluded: their empty value means None. str, collections, and
            # Json[list]/Json[dict] never coerce to None.
            if (
                value is None
                and isinstance(raw_value, str)
                and raw_value == ""
                and not is_optional_type(field_type)
            ):
                # The blank value lost to the field default: the one other
                # `"default"` transition `require_explicit` rejects. Raise
                # before the default is resolved, for the same reasons as the
                # unset path above.
                if require_explicit:
                    raise MissingFieldError(
                        field_name=field_name,
                        field_type=field_type,
                        env_var_name=primary_env_var_name,
                        fallback_env_var_names=field_info.fallback_aliases,
                    )
                logger.debug(
                    f"{env_var_name}: empty value in winning layer, using the field default"
                )
                source = "default"
                value, template = _resolve_default_value(
                    field_name,
                    field_type,
                    field_info,
                    env_var_name,
                    dotenv_layer=dotenv_layer,
                    read_environ=read_environ,
                )

        value = self._validate_and_apply_hooks(
            field_name,
            value,
            field_type,
            field_info,
            env_var_name,
            validate=validate,
            template=template,
        )
        return _ProcessedField(value, source)

    def _process_override(
        self,
        field_name: str,
        field_type: type,
        field_info: FieldInfo,
        value: object,
        env_var_name: str,
        *,
        validate: bool,
        dotenv_layer: DotenvLayer | None,
        override: bool,
        read_environ: bool,
        section_policies: SectionPolicies,
    ) -> _ProcessedField:
        """Adopt one caller-supplied override for a leaf field.

        The single value-adoption path shared by `load(..., overrides=...)`,
        `reload(..., overrides=...)`, and `with_overrides()`:

        - an exact `str` takes the raw-string pipeline in `_process_field()`
          (`mode="before"` hooks, strip, URL unquoting, coercion, the
          blank-value default fallback, then constraints and `mode="after"`
          hooks), recording `"override"` — or `"default"` when the blank value
          fell back to the field default. A `str` subclass (``StrEnum``, a DSN)
          is not an exact `str` and takes the typed path instead.
        - any other value must already match the declared type and is adopted
          strictly by `_adopt_override_value()` without unwrapping a
          ``SecretStr``/DSN, then run through the same constraints and hooks.

        Args:
            field_name: Name of the field being overridden.
            field_type: The field's declared type annotation.
            field_info: Field metadata, with the section's policies resolved.
            value: The caller's override value.
            env_var_name: Environment variable name for error messages.
            validate: Whether built-in constraints run. Custom hooks run either
                way, exactly as they do for a loaded value.
            dotenv_layer: The load's merged dotfile layer, used only to resolve
                a `${VAR}` template when a blank `str` falls back to the field
                default. None for `with_overrides()`, which reads no files.
            override: The enclosing load's override policy, forwarded to
                `_process_field()` so the call mirrors the load it belongs to.
                A leaf value never reaches the one branch that consults it
                (building a nested section), so it cannot change this value.
            read_environ: Whether the process environment backs that
                interpolation, inherited from the enclosing load.
            section_policies: The policies resolved for the owning section.

        Returns:
            The adopted value and the provenance it records.

        Raises:
            TypeCoercionError: If a typed value does not match the declared type.
            ConstraintViolationError: If a built-in constraint or hook fails.
        """
        if type(value) is str:
            return self._process_field(
                field_name,
                field_type,
                field_info,
                value,
                env_var_name,
                raw_source="override",
                validate=validate,
                dotenv_layer=dotenv_layer,
                override=override,
                read_environ=read_environ,
                section_policies=section_policies,
                parent_section_chain=self._parent_section_chain,
                section_ancestors=(*self._parent_section_chain, type(self)),
            )
        adopted = _adopt_override_value(field_name, value, field_type, field_info, env_var_name)
        adopted = self._validate_and_apply_hooks(
            field_name, adopted, field_type, field_info, env_var_name, validate=validate
        )
        return _ProcessedField(adopted, "override")

    def _process_overridden_field(
        self,
        field_name: str,
        field_type: type,
        field_info: FieldInfo,
        override_value: object,
        env_var_name: str,
        *,
        env_source: Mapping[str, str] | None,
        validate: bool,
        dotenv_layer: DotenvLayer | None,
        override: bool,
        read_environ: bool,
        section_policies: SectionPolicies,
        parent_section_chain: "tuple[type[DotEnvConfig], ...]",
        section_ancestors: "tuple[type[DotEnvConfig], ...]",
    ) -> _ProcessedField:
        """Process one field whose value a layered load override supplies.

        A nested section is not a value: its (validated) partial mapping is
        forwarded so the section still resolves every field the override does
        not name from this load's own cascade. Every other field hands the
        value to `_process_override()`.
        """
        section = resolve_nested_section(field_type)
        if section is not None:
            if override_value is None:
                # Validated ahead of I/O: None is accepted only for an optional
                # nested section and explicitly deactivates it regardless of
                # any environment or dotfile values.
                return _ProcessedField(None, None)
            # The value is a mapping: load()/reload() validate the whole tree
            # before any dotfile is read (`validated_overrides()`), and a
            # reload replay comes from a snapshot of that validated tree.
            nested_overrides = cast("Mapping[str, object]", override_value)
            return self._process_field(
                field_name,
                field_type,
                field_info,
                # A section is built field by field, so it has no raw value and
                # no provenance of its own; both are unused by that branch.
                None,
                env_var_name,
                raw_source="default",
                env_source=env_source,
                validate=validate,
                dotenv_layer=dotenv_layer,
                override=override,
                read_environ=read_environ,
                section_policies=section_policies,
                parent_section_chain=parent_section_chain,
                section_ancestors=section_ancestors,
                nested_overrides=nested_overrides,
            )
        return self._process_override(
            field_name,
            field_type,
            field_info,
            override_value,
            env_var_name,
            validate=validate,
            dotenv_layer=dotenv_layer,
            override=override,
            read_environ=read_environ,
            section_policies=section_policies,
        )

    def _validate_and_apply_hooks(
        self,
        field_name: str,
        value: Any,
        field_type: TypeForm[Any],
        field_info: FieldInfo,
        env_var_name: str,
        *,
        validate: bool,
        template: str | None = None,
    ) -> Any:
        """Apply built-in constraints and the custom hook chain to one value.

        Shared by the raw-string pipeline in `_process_field()` and typed
        override adoption, so both honour `validate`, sensitive masking, and
        the inline-then-decorator hook order identically.

        Args:
            field_name: Name of the field
            value: The coerced (or already-typed) value
            field_type: The field's declared type, for sensitive masking
            field_info: Field metadata
            env_var_name: Environment variable name for error messages
            validate: Whether to run built-in constraints. The custom hooks
                run either way — they may transform the value, and
                transformation is part of loading rather than validation.
            template: The unresolved ``${VAR}`` string default this value was
                resolved from, reported in place of the resolution when a
                constraint fails (see `_resolve_default_value`). None for
                every other path.

        Returns:
            The validated and hook-transformed value.

        Raises:
            ConstraintViolationError: If a built-in constraint or a hook fails.
            TypeCoercionError: If a hook returns ``None`` for a non-optional field.
        """
        # Case-insensitive choices: rewrite a value that matches a declared
        # choice only by casefolding, before validation, so `validate=False`
        # and `validate=True` return the same spelling. A non-match is left
        # untouched (validate=True rejects it, validate=False keeps the
        # caller's text). A declared Literal member is skipped: choices
        # validation still casefold-compares it, but re-spelling it to a
        # choices spelling could return a value outside the field's type.
        if (
            not field_info.case_sensitive
            and isinstance(value, str)
            and field_info.choices is not None
            and not matches_declared_member(field_type, value)
        ):
            canonical_choice = canonical_spelling(plain_str_members(field_info.choices), value)
            if canonical_choice is not None:
                value = canonical_choice

        # Validate the value (whether from default, coerced, or overridden)
        if validate:
            # One declared-type decision shared by both constraint paths below,
            # so an unwrapped collection default or before-hook result cannot
            # leak through a size/choice failure on a sensitive field.
            is_sensitive = _is_sensitive_field(field_info, field_type)
            # A sensitive field already masks its own value to
            # "**********" and that is the stronger guarantee, so the
            # template substitution defers to it rather than replacing it.
            if template is None or is_sensitive:
                validate_field(
                    field_name,
                    value,
                    field_info,
                    env_var_name,
                    sensitive=is_sensitive,
                    field_type=field_type,
                )
            else:
                # A str field skips the coercion route above, so the
                # constraint path needs the same template substitution
                # rather than inheriting it. Built-in constraints in
                # validation.py never embed the field value in constraint or
                # error_msg (see validation._reported_value), and raising
                # outside the ``except`` block keeps both ``__cause__`` and
                # ``__context__`` None.
                constraint_failure: tuple[str, str] | None = None
                try:
                    validate_field(
                        field_name,
                        value,
                        field_info,
                        env_var_name,
                        sensitive=is_sensitive,
                        field_type=field_type,
                    )
                except ConstraintViolationError as err:
                    constraint_failure = (err.constraint, err.error_msg)
                if constraint_failure is not None:
                    constraint, error_msg = constraint_failure
                    raise ConstraintViolationError(
                        field_name=field_name,
                        value=template,
                        constraint=constraint,
                        env_var_name=env_var_name,
                        error_msg=error_msg,
                    )

        # Custom validator hooks: runs even when validate=False (they may
        # transform the value — transformation is part of loading, not
        # validation), but never on None values. The inline
        # Field(validator=...) hook runs first, then @field_validator
        # decorator hooks in definition order; a hook returning None (valid
        # only for Optional fields) ends the chain.
        if field_info.validator is not None and value is not None:
            value = _run_field_validator(
                field_name, value, field_type, field_info, field_info.validator, env_var_name
            )
        for hook in field_info.after_validators:
            if value is None:
                break
            value = _run_field_validator(
                field_name, value, field_type, field_info, hook.resolve(self), env_var_name
            )
        return value

    def _load_fields(
        self,
        env_source: Mapping[str, str] | None,
        *,
        validate: bool = True,
        dotenv_layer: DotenvLayer | None = None,
        override: bool = False,
        read_environ: bool,
        is_root: bool,
        root_schema: ConfigEnvSchema | None = None,
        parent_policies: SectionPolicies | None = None,
        parent_section_chain: "tuple[type[DotEnvConfig], ...]" = (),
        section_ancestors: "tuple[type[DotEnvConfig], ...] | None" = None,
        overrides: Mapping[str, object] | None = None,
    ) -> None:
        """Process all fields from the given source, setting attributes on self.

        Args:
            env_source: If None, reads from environment variables. If a
                mapping (a dict, `MappingProxyType`, or any other `Mapping`),
                reads from it without copying or mutating it
                (for load_from_dict / testing).
            validate: Whether to perform validation (default True). Also
                gates `extra_policy` enforcement: a `validate=False` load
                neither warns about nor rejects unknown keys.
            dotenv_layer: The merged .env cascade for this load. A
                `read_dotfiles=False` load passes an empty layer rather than
                None, so a dotfile-free load takes the same resolution path
                with nothing to fall back to. None means no layer at all —
                only a dict load. Only consulted when env_source is None:
                each field resolves process env first unless `override`,
                falling back to the other layer. A field whose effective
                `interpolate` is False reads the layer's verbatim merged text
                instead of its interpolated values.
            override: Whether the dotfile layer beats the process
                environment (only meaningful alongside a dotenv_layer, with
                env_source None).
            read_environ: Whether the process environment is consulted as a
                value source (per-field lookup and the string-default
                interpolation base). `load_from_dict()` passes True — its
                dict is the field-value source, and its template defaults
                resolve against os.environ (documented behavior).
            is_root: True for the load the caller asked for, False for a
                nested config field. `extra_policy` is applied once, at the
                root, so it covers the whole nested tree without duplicate
                warnings or errors.
            root_schema: The root tree's `ConfigEnvSchema`, when `load()` /
                `reload()` already computed it for a strict policy. Reused for
                the unknown-key scan instead of walking
                the tree again; `None` (dict loads, ignored policy, nested
                calls) computes it only if the policy actually scans.
            parent_policies: The enclosing section's resolved policies, or
                None for the root of the load. A nested section inherits each
                setting it does not declare itself; see
                `resolve_section_policies`.
            parent_section_chain: Enclosing section classes (outermost first)
                when loading a nested section, or empty for a root load.
                Recorded on the instance so direct nested `reload()` re-folds
                live ancestor policies.
            section_ancestors: Classes on the active nested-section path,
                including the current class. None initializes the path for a
                root load; nested calls receive their parent's path.
            overrides: Caller-supplied overrides for this section's own fields,
                layered above the environment/dotfile cascade. Keys are Python
                field names; a nested section's entry is a mapping forwarded to
                that section. Already validated by `load()` / `reload()` before
                any dotfile I/O, so an invalid tree never reaches here.

        Raises:
            ValidationError: If any field fails validation. Collects all errors
                and raises them together.
        """
        cls = self.__class__
        if section_ancestors is None:
            section_ancestors = (cls,)
        prefix = cls.env_prefix
        policies = resolve_section_policies(cls, parent_policies)
        self._parent_section_chain = parent_section_chain
        errors: list[ValidationError] = []
        field_sources: dict[str, FieldSource] = {}
        field_env_vars: dict[str, str | None] = {}

        if is_root and validate:
            _check_unknown_env_vars(
                cls,
                schema=root_schema,
                env_source=env_source,
                dotenv_layer=dotenv_layer,
                read_environ=read_environ,
                errors=errors,
            )

        for field_name, (field_type, field_info) in cls._fields.items():
            # Resolve the tri-state field options against this section's
            # policies once per field, so every nested config and every
            # subclass uses the settings in force for the section it belongs
            # to — the same resolution `_process_field` uses for strip.
            resolved_info = field_info.with_class_defaults(
                url_unquote=policies.url_unquote_secrets,
                interpolate=policies.interpolate_values,
                allow_non_finite=policies.allow_non_finite,
            )
            env_var_names = get_field_env_var_names(field_name, resolved_info, prefix)

            try:
                # The env var name that supplied this field, when one did: the
                # matched alias for an external source, None for an override.
                # No default path keeps it, and every default path records
                # `"default"` as the source instead.
                matched_env_var: str | None = None
                if overrides is not None and field_name in overrides:
                    processed = self._process_overridden_field(
                        field_name,
                        field_type,
                        resolved_info,
                        overrides[field_name],
                        env_var_names[0],
                        env_source=env_source,
                        validate=validate,
                        dotenv_layer=dotenv_layer,
                        override=override,
                        read_environ=read_environ,
                        section_policies=policies,
                        parent_section_chain=parent_section_chain,
                        section_ancestors=section_ancestors,
                    )
                else:
                    raw_source: FieldSource
                    if env_source is not None:
                        # A dict load accepts every alias in declaration order, then
                        # the Python field name as a documented fallback. Only an
                        # alias is an env-var winner; the bare field name is not.
                        resolved = _dict_field_value(env_source, env_var_names, field_name)
                        env_var_name = resolved.env_var_name
                        matched_env_var = resolved.matched_env_var
                        raw_value = resolved.raw_value
                        raw_source = "dict" if raw_value is not None else "default"
                    else:
                        env_var_name, raw_value, raw_source = _resolve_environ_input(
                            env_var_names,
                            resolved_info,
                            dotenv_layer=dotenv_layer,
                            override=override,
                            read_environ=read_environ,
                        )
                        # The winning layer's matched alias (or the primary name
                        # when unset, which the source gate below excludes).
                        matched_env_var = env_var_name
                    processed = self._process_field(
                        field_name,
                        field_type,
                        resolved_info,
                        raw_value,
                        env_var_name,
                        raw_source=raw_source,
                        env_source=env_source,
                        validate=validate,
                        dotenv_layer=dotenv_layer,
                        override=override,
                        read_environ=read_environ,
                        section_policies=policies,
                        parent_section_chain=parent_section_chain,
                        section_ancestors=section_ancestors,
                    )
                setattr(self, field_name, processed.value)
            except ValidationError as e:
                errors.append(e)
            except MultipleValidationErrors as e:
                # Raised when a nested DotEnvConfig field (see
                # _process_field) has multiple invalid fields of its own —
                # flatten into this level's collection instead of letting
                # it escape uncaught past the aggregation loop.
                errors.extend(e.errors)
            else:
                if processed.source is not None:
                    field_sources[field_name] = processed.source
                    field_env_vars[field_name] = (
                        matched_env_var
                        if processed.source in ("environ", "dotenv", "dict")
                        else None
                    )

        _raise_collected(errors)
        # Commit load state before post_load() runs so a hook sees the current
        # load's provenance. Assigning freshly built dicts (never mutating one)
        # keeps a reload staging clone's failure from touching the live
        # instance, whose maps the shallow clone may still share.
        self._field_sources = field_sources
        self._field_env_vars = field_env_vars
        self._read_environ = read_environ
        self._loaded = True
        _raise_collected(self.post_load())

    @property
    def is_loaded(self) -> bool:
        """Whether this instance's fields were resolved from a load.

        `False` on a bare `Config()`, `True` after `load()`,
        `load_from_dict()`, a successful `reload()`, or `with_overrides()` —
        including a nested `DotEnvConfig` section instance, which reports its
        own load state rather than inheriting the root's.
        """
        return bool(self._loaded)

    @property
    def field_sources(self) -> Mapping[str, FieldSource]:
        """Read-only map of this instance's leaf field names to their source.

        Leaf-local: only the direct fields of this instance appear, never a
        nested section container field — a loaded section publishes its own
        map. Each source is the layer that supplied the value: `"environ"`,
        `"dotenv"`, or `"dict"`; `"override"` for an explicit override; or
        `"default"` when the field's own default (or `default_factory`) was
        used, including a blank external value that fell back to it. Empty
        on an unloaded instance.

        `field_env_vars` reports the exact env-var name behind each entry that
        had one, and always carries the same keys as this map.
        """
        return MappingProxyType(self._field_sources or {})

    @property
    def field_env_vars(self) -> Mapping[str, str | None]:
        """Read-only map of this instance's leaf field names to the winning env var.

        Leaf-local like `field_sources`: the keys are exactly the same, and a
        nested section container field never appears; the loaded section
        publishes its own map. Each value is the exact environment variable
        name that supplied the field: the matched alias in the winning layer
        for an `"environ"` or `"dotenv"` source, or the alias matched in the
        dict for a `"dict"` source. It is `None` whenever the value did not
        come from an environment variable name: `"default"` (including a
        blank external value that fell back to the default), `"override"`, and
        a `load_from_dict()` value matched by the bare Python field name rather
        than one of the field's aliases.

        Only names are recorded, never the values, so the map is safe to log
        and survives `pickle` alongside the rest of the instance state. Empty
        on an unloaded instance.

        This is runtime provenance for one loaded instance. The schema aliases
        a field, and therefore a future load, could read live on
        `FieldDescription.env_vars` (see `describe_fields()`).
        """
        return MappingProxyType(self._field_env_vars or {})

    @property
    def fields_set(self) -> frozenset[str]:
        """Leaf field names an external source supplied, derived from `field_sources`.

        Excludes fields whose source is `"default"`, so it names exactly the
        fields carrying a value someone else provided. Empty on an unloaded
        instance.
        """
        return frozenset(
            name for name, source in (self._field_sources or {}).items() if source != "default"
        )

    @classmethod
    def load(
        cls,
        env: str | None = None,
        *,
        override: bool | None = None,
        env_dir: Path | str | None = None,
        read_dotfiles: bool | None = None,
        read_environ: bool | None = None,
        load_local: bool | None = None,
        overrides: Mapping[str, object] | None = None,
    ) -> Self:
        """Load configuration from environment variables and .env files.

        Each field is resolved across three layers; the process environment
        is never written (and the first layer can be turned off entirely
        with `read_environ=False`, leaving the merged dotfile cascade and
        field defaults):

        - default (`override=False`): process environment -> merged dotfile cascade -> field default
        - `override=True` (opt-in): merged dotfile cascade -> process environment -> field default
        - `read_environ=False`: merged dotfile cascade -> field default
          (`override` becomes moot — there is no process-env layer to
          promote or demote)

        The dotfile cascade (`.env`, `.env.local`, `.env.{env}`,
        `.env.{env}.local`) is merged once per load with later files
        winning, then the override policy is applied once against the
        whole merged layer. Layer precedence is presence-based: a key present
        in the winning layer (even as `""` or whitespace-only) masks lower
        external layers rather than falling through to them, after which an
        empty or whitespace-only value on a non-`Optional` non-string scalar
        falls back to the field default (or raises `MissingFieldError` if
        required), and an `Optional` one resolves to `None`. `Enum`,
        `IntEnum`, and `Literal` fields match their members before any
        blank-value handling, so an explicitly declared `""` or
        whitespace-only member still wins; a value that matches no member is
        unset like the scalars above, so a defaulted non-`Optional` field
        resolves its default, a required one raises `TypeCoercionError`, and an
        `Optional` one keeps its own blank-value behaviour (empty becomes
        `None`, whitespace-only is rejected unless stripping empties it).
        String-like fields retain their configured stripping, collections
        retain their item/pair parsing, and `Json[list]`/`Json[dict]` keep
        their declared shape.

        Every parameter follows explicit argument > environment variable > default:

        | Parameter | Env var | Default |
        |---|---|---|
        | `env` | `ENV` | `"dev"` |
        | `env_dir` | `DOTENV_DIR` | `Path.cwd()` |
        | `override` | `DOTENV_OVERRIDE` | `False` |
        | `read_dotfiles` | `DOTENV_READ_DOTFILES` | `True` |
        | `read_environ` | `DOTENV_READ_ENVIRON` | `True` |
        | `load_local` | `DOTENV_LOAD_LOCAL` | `False` when the resolved env is `"test"`, else `True` |

        The environment name has one tier above `ENV`: when `env` is None and
        the class sets `env_selector_var`, that variable's non-empty value is
        used; an empty value falls through to `ENV`, then to `"dev"`. An
        explicit `env` always wins. The selector name is absolute
        (`env_prefix` is not applied) and is read from the process
        environment even with `read_environ=False` — it is load-control
        configuration, not a field value.

        `overrides` adds a layer above all three: `overrides > process
        environment / dotfile cascade > field default`, whatever `override`
        and `read_environ` resolve to. Keys are Python field names; a nested
        section takes a nested mapping and only the fields it names are
        overridden, so `{"db": {"port": 5433}}` leaves `db.host` resolving
        from the cascade with its own provenance. The override tree is
        validated before any dotfile is read, so an unknown key or wrong
        container type raises `ValueError` / `TypeError` even when `env_dir`
        does not exist. A value is either an exact `str`, which takes the full
        raw-string pipeline, or an already-typed value adopted strictly (see
        [`with_overrides()`][dotenvmodel.config.DotEnvConfig.with_overrides]
        for the value contract). The applied tree is recorded on the instance
        and replayed by a bare `reload()`;
        `reload(overrides={})` clears it.

        When to use:
            - In application startup to load config from the environment
            - When you want automatic `.env` file cascading
            - When you need validated, type-safe configuration

        When NOT to use:
            - In tests: use `load_from_dict()` instead for deterministic test data
            - If you already have values in a dict: use `load_from_dict()`

        Args:
            env: Environment name (e.g., "dev", "prod", "test"). If None, reads
                the class's `env_selector_var` (when set) and then the `ENV`
                environment variable, defaulting to "dev"
            override: If True, .env file values take precedence over existing
                environment variables. If False or None-without-`DOTENV_OVERRIDE`
                (the default), existing environment variables take precedence
                over .env files
            env_dir: Custom base directory for .env files — a `str` is
                accepted and converted to a `Path`. If None, uses
                the `DOTENV_DIR` environment variable or current working directory
            read_dotfiles: If False, skip the .env cascade entirely — no files
                are probed, no `No .env files found` message is logged, and a
                missing `env_dir` does not raise; fields resolve from the
                process environment and defaults only (`override` becomes moot)
            read_environ: If False, `os.environ` is excluded as a value source:
                per-field lookup resolves from the dotfile cascade and defaults
                only (in both override modes — `override` becomes moot), and
                `${VAR}` interpolation bases (file values and string defaults)
                resolve against the merged dotfile values alone. The knob
                channel itself (`ENV`, `env_selector_var`, `DOTENV_DIR`,
                `DOTENV_OVERRIDE`, `DOTENV_READ_DOTFILES`,
                `DOTENV_READ_ENVIRON`, `DOTENV_LOAD_LOCAL`) still resolves from
                `os.environ` — `read_environ` excludes it as a value source only
            load_local: If False, `.env.local` and `.env.{env}.local` are not
                read in any environment. If None, `DOTENV_LOAD_LOCAL` applies,
                else the default: skip `.local` files only when the resolved
                env is "test" (case-insensitive) — extending the
                Next.js/dotenv-flow rule, which skips only `.env.local` in
                test, to all `.local` files, because a gitignored
                `.env.test.local` must not decide test outcomes either;
                `.env.{env}` itself, e.g. `.env.test`, is still read
            overrides: Partial programmatic overrides layered above the
                environment/dotfile cascade and the field defaults. Keys are
                Python field names (never environment variable names or dotted
                paths); a nested section takes a nested mapping and only the
                fields it names are overridden. Validated before any dotfile is
                read, so a malformed tree fails even when `env_dir` is missing.
                Applied values record `"override"` as their source (or
                `"default"` when a blank value falls back to the field
                default) and carry no winning env-var name in
                `field_env_vars`. Recorded on the instance for a bare
                `reload()` to replay; `reload(overrides={})` clears them.

        Returns:
            Instance of the config class with all fields populated and validated

        Raises:
            TypeError: If `overrides` is not a mapping, or a nested section is
                overridden with a non-mapping.
            MissingFieldError: If a required field is not set in any source
            TypeCoercionError: If a value cannot be coerced to the field type
            ConstraintViolationError: If a value fails validation constraints
            UnknownFieldError: If `extra_policy="forbid"` finds an unknown key
            MultipleValidationErrors: If multiple validation errors are collected
            FileNotFoundError: If dotfiles are read (read_dotfiles is not
                False) and the resolved env_dir doesn't exist
            NotADirectoryError: If dotfiles are read and the resolved env_dir
                exists but is not a directory (e.g. pointed at a `.env` file
                rather than its parent directory)
            ValueError: If `env` contains invalid characters (path traversal
                protection), if an override key names no field of the section
                it applies to (an unknown name, a dotted path such as
                `"db.port"`, or an environment variable name), or if
                `extra_policy` is `"warn"`/`"forbid"`, the default
                `extra_policy_scope="all"` scans the process environment, and
                no prefix scope covers every leaf:
                the root class has no `env_prefix` and the tree declares no
                nested `env_prefix` (or some leaf would still read an
                unprefixed, unaliased variable).

        Note:
            `load()` never mutates `os.environ`. Code that wants dotfile
            values injected into the process environment can opt in with
            [`DotenvLayer.export_to_environ()`][dotenvmodel.loading.DotenvLayer.export_to_environ]
            on a layer from `read_env_files()`, or call python-dotenv's
            `load_dotenv()` directly.

            A config that recorded `overrides` refuses to be pickled until
            `reload(overrides={})` clears them, because the snapshot retains
            caller-supplied values that may hold secrets (see `SECURITY.md`).

        Example:
            ```python
            # Auto-detect environment from ENV variable
            config = Config.load()

            # Explicit environment
            config = Config.load(env="prod")

            # Opt in: dotfiles beat the process environment
            config = Config.load(override=True)

            # Custom .env file location
            from pathlib import Path
            config = Config.load(env_dir=Path("/app/config"))

            # Layer programmatic overrides above the environment cascade
            config = Config.load(overrides={"debug": True, "db": {"port": 5433}})
            ```

        See Also:
            - [`reload`][dotenvmodel.config.DotEnvConfig.reload]: Reload after env changes.
            - [`load_from_dict`][dotenvmodel.config.DotEnvConfig.load_from_dict]: For testing.
        """
        logger.info(f"Loading {cls.__name__} configuration")

        # Validate the override tree before resolve_load_params() and before any
        # dotfile is read, so a malformed tree fails the same way whatever the
        # environment looks like.
        overrides = validated_overrides(cls, overrides, subject="load()")

        params = resolve_load_params(
            env,
            env_selector_var=cls.env_selector_var,
            override=override,
            env_dir=env_dir,
            read_dotfiles=read_dotfiles,
            read_environ=read_environ,
            load_local=load_local,
        )
        # Build a strict load's schema before any file I/O, rejecting an
        # unscoped ambient scan before every process variable can look unknown.
        # The unknown-key scan below reuses the schema instead of walking again.
        root_schema = _check_strict_policy_scope(cls, read_environ=params.read_environ)
        dotenv_layer = _layer_for(params)

        instance = cls()
        logger.debug(f"Processing {len(cls._fields)} field(s)")
        # Record the applied overrides before the fields load, matching how
        # the provenance maps and `_loaded` are committed before post_load() runs.
        instance._load_overrides = record_overrides(cls, overrides)

        instance._load_fields(
            None,
            dotenv_layer=dotenv_layer,
            override=params.override,
            read_environ=params.read_environ,
            is_root=True,
            root_schema=root_schema,
            overrides=overrides,
        )

        logger.info(f"{cls.__name__} configuration loaded successfully")
        logger.debug(f"Loaded fields: {', '.join(cls._fields.keys())}")

        instance._load_params = params
        return instance

    def loaded_with(self) -> LoadParams:
        """The resolved `LoadParams` this instance was last loaded with.

        `reload()` uses it to repeat a load without restating its arguments — so a SIGHUP
        handler calling `reload()` with no arguments keeps the original precedence,
        file-discovery, and environ-reading settings rather than silently reverting to the
        defaults.
        `cached()`'s warm path uses it to tell a caller who agrees with how the cache was
        built from one who disagrees.

        Exposed rather than read field-by-field so there is one definition of "how was this
        loaded", and callers outside this class do not reach into private attributes.
        Values reflect the most recent `reload()`, not only the original `load()`; the
        recorded values are the *resolved* ones (booleans never `None`, `env_dir` the
        resolved base directory), so a bare `reload()` is stable across cwd changes.

        Raises:
            RuntimeError: If the instance was never loaded from the
                environment — instances from `load_from_dict()` or bare
                construction have no recorded parameters.
        """
        if self._load_params is None:
            raise RuntimeError(
                f"{type(self).__name__} instance was never loaded from the "
                "environment; loaded_with() is only available after "
                "load()/reload()/cached()."
            )
        return self._load_params

    def reload(
        self,
        env: str | None = None,
        *,
        override: bool | None = None,
        env_dir: Path | str | None = None,
        read_dotfiles: bool | None = None,
        read_environ: bool | None = None,
        load_local: bool | None = None,
        overrides: Mapping[str, object] | None = None,
    ) -> Self:
        """Reload configuration from environment variables and .env files.

        This method reloads all fields from the environment, allowing you to
        pick up changes to environment variables or .env files without creating
        a new instance.

        When to use:
            - After receiving a SIGHUP signal to hot-reload configuration
            - After programmatically changing environment variables
            - When switching environments at runtime (e.g., dev to prod)

        By default, this repeats the same six resolved parameters (env,
        override, env_dir, read_dotfiles, read_environ, load_local) recorded
        by the original `load()` — the recorded values win over the `DOTENV_*`
        env-var tier, so a bare `reload()` never silently changes behavior.
        You can override any of them by passing new values. An instance
        loaded via `load_from_dict()` has nothing recorded; its `reload()`
        resolves all six from the tiers.

        A bare `reload()` also replays the overrides recorded by the last
        successful `load(..., overrides=...)`, `reload(..., overrides=...)`,
        or `with_overrides()`, matching how it replays the six parameters — so
        a layered load stays layered across a hot reload. Passing `overrides`
        replaces that tree atomically on success;
        `reload(overrides={})` clears it and reloads strictly from the
        environment cascade and defaults (restoring pickleability), and a
        failed reload keeps the previously recorded overrides.

        Reloading instance state is exception-atomic: every field, nested
        section, `extra_policy` check, `@field_validator`, and `post_load()`
        runs against an isolated staging clone. Only after all of them
        succeed is this instance's attribute state (`__dict__` plus any
        `__slots__` bindings) replaced together with its `loaded_with()`
        parameters. A failed `reload()` therefore leaves the values, custom
        attributes, slots, and load parameters this instance already held
        exactly as they were — the raised error is the only effect on this
        instance's own bindings.

        Boundaries worth knowing. Both instance-bound `@field_validator`
        methods and `post_load()` execute against the temporary staging clone
        during `reload()`, not this instance, and the staging clone's
        attributes are cleared once `reload()` completes. Hooks must therefore
        not retain or publish `self` or bound methods of `self` in external
        registries, caches, or callbacks — register the instance after
        `load()`/`reload()` returns instead. The clone is shallow, so in-place
        mutation of a *shared* object made while a hook runs is not rolled
        back — that covers a shared custom attribute, a shared slot value, and
        a `default_factory` that deliberately returns a shared object (its
        identity is preserved). External side effects (I/O, registries, caches
        outside the config) are never rolled back either. And `reload()` is
        not thread-safe: other threads reading the instance concurrently are
        not synchronized with the state replacement.

        Args:
            env: Environment name (e.g., "dev", "prod", "test"). If None, uses
                the env from the original load() call
            override: If True, .env file values take precedence over existing
                environment variables. If None, uses the override value from
                the original load() call
            env_dir: Custom base directory for .env files — a `str` is
                accepted and converted to a `Path`. If None, uses the
                env_dir from the original load() call
            read_dotfiles: If False, skip the .env cascade entirely (see
                `load()`). If None, uses the value from the original load() call
            read_environ: If False, exclude `os.environ` as a value source
                (see `load()`). If None, uses the value from the original
                load() call
            load_local: Whether to include `.local` files (see `load()`).
                If None, uses the value from the original load() call
            overrides: Overrides for this reload, with the same contract as
                `load(overrides=...)`. None replays the overrides already
                recorded on the instance; `{}` clears them; any other mapping
                replaces the recorded tree once the reload succeeds. Validated
                before any dotfile is read.

        Returns:
            Self (the same instance with reloaded values, useful for method chaining)

        Raises:
            TypeError: If `overrides` is not a mapping, or a nested section is
                overridden with a non-mapping.
            MissingFieldError: If a required field is not set after reload
            TypeCoercionError: If a value cannot be coerced after reload
            ConstraintViolationError: If a value fails validation after reload
            UnknownFieldError: If `extra_policy="forbid"` finds an unknown key
            MultipleValidationErrors: If multiple validation errors are collected
            ValueError: If an override key names no field of the section it
                applies to (see `load()`), or if `extra_policy` is
                `"warn"`/`"forbid"`, the default `extra_policy_scope="all"`
                scans the process environment, and no prefix scope covers every
                leaf (see `load()`)

        Example:
            ```python
            config = AppConfig.load(env="dev", override=True)

            # ... later, environment variables change ...
            import os
            os.environ["PORT"] = "9000"

            # Reload picks up the new value, keeping env="dev" and override=True
            config.reload()
            print(config.port)  # 9000

            # Or reload with different parameters
            config.reload(env="prod")  # Switch to prod environment

            # Layer an override for this and every later bare reload
            config.reload(overrides={"debug": True})

            # Drop the recorded overrides and reload from the cascade alone
            config.reload(overrides={})
            ```

        See Also:
            - [`load`][dotenvmodel.config.DotEnvConfig.load]: Initial loading.
        """
        logger.info(f"Reloading {self.__class__.__name__} configuration")

        if overrides is None:
            # A bare reload replays what the last load applied, matching how the
            # six LoadParams are replayed. An explicit {} clears the record, so
            # check for None rather than for emptiness here.
            recorded_overrides = self._load_overrides
            applied_overrides = (
                recorded_overrides.values() if recorded_overrides is not None else None
            )
        else:
            # Validate before resolve_load_params() and any dotfile read, so a
            # malformed tree fails fast and leaves the recorded overrides as
            # they were.
            applied_overrides = validated_overrides(self.__class__, overrides, subject="reload()")
            recorded_overrides = record_overrides(self.__class__, applied_overrides)

        recorded = self._load_params
        if recorded is not None:
            env = recorded.env if env is None else env
            override = recorded.override if override is None else override
            env_dir = recorded.env_dir if env_dir is None else env_dir
            read_dotfiles = recorded.read_dotfiles if read_dotfiles is None else read_dotfiles
            read_environ = recorded.read_environ if read_environ is None else read_environ
            load_local = recorded.load_local if load_local is None else load_local

        params = resolve_load_params(
            env,
            env_selector_var=self.__class__.env_selector_var,
            override=override,
            env_dir=env_dir,
            read_dotfiles=read_dotfiles,
            read_environ=read_environ,
            load_local=load_local,
        )
        root_schema = _check_strict_policy_scope(self.__class__, read_environ=params.read_environ)
        dotenv_layer = _layer_for(params)

        logger.debug(f"Reloading {len(self._fields)} field(s)")
        staging = _clone_staging_instance(self)
        parent_policies = _resolve_parent_policies(self._parent_section_chain)
        try:
            # Commit the staged record before loading so post_load() sees the
            # same load state a successful reload will publish.
            staging._load_overrides = recorded_overrides
            staging._load_fields(
                None,
                dotenv_layer=dotenv_layer,
                override=params.override,
                read_environ=params.read_environ,
                is_root=True,
                root_schema=root_schema,
                parent_policies=parent_policies,
                parent_section_chain=self._parent_section_chain,
                overrides=applied_overrides,
            )
            # Loading, validation, and post_load() all ran against the staging
            # clone, which also carries the staged load state (`_loaded`, both
            # provenance maps, and the recorded overrides); any failure above
            # left this instance untouched.
            staging._load_params = params
            _commit_staged_state(self, staging)
        finally:
            _clear_staging_instance(staging)

        logger.info(f"{self.__class__.__name__} configuration reloaded successfully")
        logger.debug(f"Reloaded fields: {', '.join(self._fields.keys())}")

        return self

    def with_overrides(
        self,
        overrides: Mapping[str, object] | None = None,
        /,
        *,
        validate: bool = True,
        **updates: object,
    ) -> Self:
        """Return an independent copy of this loaded config with selective overrides.

        The copy is built the same way a load is: an overridden field goes
        through the normal coercion, constraint, validator, and sensitive-value
        handling, and its provenance becomes `"override"` with no env-var name
        in `field_env_vars`. Every field that was not overridden keeps the
        value, the `field_sources` entry, and the `field_env_vars` entry it
        already had, and its `after` hooks are not re-run. `self` and every
        nested section of `self` are never mutated — the copy owns its own
        sections, so a `post_load()` hook on the copy cannot write back into
        the source by assigning to it.

        When to use:
            - Building a derived config from an already-loaded one (a worker
              config with a different pool size, a test variant of production
              settings)
            - Producing an isolated copy a `cached_override()` block can install

        When NOT to use:
            - On an instance that is not loaded: a bare `Config()` has no
              values to copy, so this fails closed with `RuntimeError`.
            - To pick up changed environment variables or dotfiles: use
              `reload()`.

        Override keys are **Python field names**, never environment variable
        names or dotted paths. A nested `DotEnvConfig` section is overridden
        with a nested mapping, so a partial section override merges with the
        section's existing values::

            config.with_overrides({"db": {"port": 5433}}, debug=True)

        An override value is either an exact `str` or an already-typed value:

        - An exact `str` takes the raw-string pipeline: `mode="before"`
          hooks, the built-in strip, URL unquoting, coercion, the blank-value
          default fallback, built-in constraints (when *validate*), the inline
          `Field(validator=...)`, and `mode="after"` hooks — with the owning
          section's inherited policies applied and no dotfile read. A `str`
          subclass such as `StrEnum` or a DSN is **not** an exact `str`.
        - Any other value must already match the declared type. It is adopted
          strictly rather than re-parsed: a `SecretStr`/`BaseDsn` stays wrapped
          (never unwrapped to plaintext), a `bool` never satisfies an
          `int`/`float`/`Decimal` field, `None` is valid only for an
          `Optional[...]` field, a typed `Path` honours the field's
          `resolve_path`/`require_exists` options, and parameterized
          collections (`list`, `set`, `frozenset`, `tuple`, `dict`) are adopted
          element by element into fresh containers — so `list[SecretStr]`
          rejects unwrapped plaintext and the caller cannot mutate the config
          by mutating the containers it passed in.

        Both forms then run the inline `Field(validator=...)` and
        `mode="after"` hooks, even with `validate=False`, exactly like a load.
        Only overridden fields are validated; untouched fields are never
        re-validated. Sensitive fields mask their value in every coercion,
        path, constraint, and validator error and detach the exception chain.

        Provenance and load state are committed before `post_load()` runs, so
        the hook sees the updated `is_loaded`, `fields_set`, `field_sources`,
        and `field_env_vars`. `post_load()` runs bottom-up: first on every nested
        section with at least one applied override in its subtree, then on the
        root. A nested section with no override in its subtree does not re-run
        its hook. `loaded_with()` is preserved on the copy (and still raises
        for an instance created by `load_from_dict()`). A failed override — a
        coercion, constraint, or validator error, or errors a changed section's
        `post_load()` returns — discards the copy and leaves the source exactly
        as it was; as with `reload()`, external side effects a hook already
        performed are not rolled back.

        Note:
            The copy is independent for its declared fields and for every nested
            section, including mutable field containers that a `post_load()` hook
            changes in place. Custom attributes set outside the field schema are
            shared shallowly. A hook that mutates such an attribute in place
            therefore also changes the source; assign a new attribute value
            instead when the source must keep its own. Unlike `reload()`'s
            discarded temporary staging clone, a derived copy returned by
            `with_overrides()` remains live alongside the source (both at the
            root and on any retained nested sections), so avoid attaching
            resources owned by `__del__` or `weakref.finalize` to configs you
            derive via `with_overrides()` — collecting either instance can
            invoke the finalizer on the shared resource while the other is
            still in use.

            The copy also records the applied overrides (and each changed nested
            section records its own subtree), layered over any the source
            already recorded, so `copy.reload()` — or a direct
            `copy.<section>.reload()` — keeps them instead of dropping back to
            the environment cascade. Clear them with `reload(overrides={})`,
            which also restores pickleability — the recorded values may hold
            secrets, so a config holding them refuses to be pickled (see
            `SECURITY.md`).

            Because `post_load()` re-runs on the cloned copy (and on each
            changed nested section), hooks that delete or replace attributes on
            `self` should be idempotent if `with_overrides()` will be called on
            the loaded instance.

        Args:
            overrides: Positional-only mapping of field name to override value.
                Positional-only so fields literally named `overrides` or
                `validate` are set through the mapping instead of shadowing the
                method's own parameters.
            validate: Whether to run built-in constraints (default True).
                Custom hooks run either way, because they may transform the
                value rather than only reject it.
            **updates: Additional field overrides keyed by field name. A field
                named both in *overrides* and here raises `TypeError` rather
                than one silently winning.

        Returns:
            A new, loaded instance of the same class with the overrides applied.

        Raises:
            RuntimeError: If this instance was never loaded.
            TypeError: If *overrides* is not a mapping; if a nested section is
                overridden with a non-mapping (including a whole
                `DotEnvConfig` instance); or if a field is named both
                positionally and as a keyword argument.
            ValueError: If an override key is not a field name (an unknown
                field, a dotted path such as `"db.port"`, or an environment
                variable name), or if a targeted nested section was deleted,
                replaced with a non-section object, or left unloaded.
            TypeCoercionError: If an overridden value cannot be coerced or
                adopted, or fails a hook that returns `None` for a
                non-optional field.
            ConstraintViolationError: If an overridden value fails a built-in
                constraint or a validator hook.
            MultipleValidationErrors: If `post_load()` returns several errors.

        Example:
            ```python
            config = AppConfig.load()

            # One field, by keyword
            debug_config = config.with_overrides(debug=True)

            # A partial nested section plus a raw string through the full pipeline
            test_config = config.with_overrides({"db": {"port": "5433"}})

            assert config.db.port != test_config.db.port
            ```

        See Also:
            - [`reload`][dotenvmodel.config.DotEnvConfig.reload]: Re-read the environment.
            - [`load_from_dict`][dotenvmodel.config.DotEnvConfig.load_from_dict]: Build from scratch.
            - [`cached_override`][dotenvmodel.config.DotEnvConfig.cached_override]: Install a copy for a scoped block.
        """
        if not self._loaded:
            raise RuntimeError(
                f"{type(self).__name__} is not loaded; with_overrides() requires an "
                "instance produced by load(), load_from_dict(), reload(), or a loaded "
                "nested section"
            )
        merged = merge_override_updates(overrides, updates)

        clone = _clone_staging_instance(self)
        clones = [clone]
        cloned_bindings: list[tuple[DotEnvConfig, str, DotEnvConfig]] = []
        changed_sections: list[DotEnvConfig] = []
        try:
            _clone_nested_sections(clone, clones, cloned_bindings)
            clone._apply_overrides(
                merged,
                validate=validate,
                read_environ=self._read_environ,
                parent_policies=_resolve_parent_policies(clone._parent_section_chain),
                changed_sections=changed_sections,
            )
            # Bottom-up: each list entry is a changed section whose descendants
            # are already earlier in the list, and the root always runs last.
            for section in (*changed_sections, clone):
                _raise_collected(section.post_load())
            _clear_detached_section_clones(clone, clones, cloned_bindings)
        except BaseException as error:
            # Nothing here is visible to the caller yet. Clear the allocated
            # clones themselves: a failing hook may have deleted or replaced the
            # attributes through which a tree walk would otherwise find them.
            for staged in reversed(clones):
                _clear_staging_instance(staged)
            if isinstance(error, ValidationError):
                # Field overrides do not pass through _load_fields()'s error
                # collector. Reuse its single-error boundary so an already-masked
                # sensitive failure also sheds any ambient caller exception.
                _raise_collected([error])
            raise
        return cast(Self, clone)

    def _apply_overrides(
        self,
        overrides: Mapping[str, object],
        *,
        validate: bool,
        read_environ: bool,
        parent_policies: SectionPolicies | None,
        changed_sections: list["DotEnvConfig"],
        _path_prefix: str = "",
    ) -> bool:
        """Apply one section's override mapping, recursively, without committing hooks.

        Leaf overrides are adopted and stored on ``self`` first, then the
        section's own provenance maps are replaced (never mutated in place) and
        `_loaded` is set, so every hook this method runs afterwards — including
        a child's `post_load()` — observes the updated state. Nested sections
        are walked after the parent's leaves, and the caller records each
        changed child after the child's own changed descendants, so a bottom-up
        `post_load()` order falls out of the walk. Each changed section also
        records its own merged override subtree so direct nested `reload()`
        replays it.

        Args:
            overrides: Field name to override value for this section.
            validate: Whether built-in constraints run.
            read_environ: Interpolation base policy for a blank-value default
                fallback, inherited from the source load.
            parent_policies: The enclosing section's resolved policies, or None.
            changed_sections: Accumulates the sections whose `post_load()` must
                run, deepest first. The calling section records a changed child
                here; this method never records itself.
            _path_prefix: Dotted field path prefix leading to this section, for
                actionable errors when a nested section attribute is missing or
                replaced.

        Returns:
            Whether any value in this section's subtree changed.

        Raises:
            ValueError: If a key names no field of this section, or if a
                targeted nested section attribute was deleted, replaced with a
                non-section object, or is unloaded.
            TypeError: If a nested section is overridden with a non-mapping.
            ValidationError: If an override fails coercion or validation.
        """
        cls = self.__class__
        fields = cls._fields
        leaf_keys, nested = partition_override_mapping(cls, overrides)

        policies = resolve_section_policies(cls, parent_policies)
        sources: dict[str, FieldSource] = dict(self._field_sources or {})
        env_vars: dict[str, str | None] = dict(self._field_env_vars or {})
        for key in leaf_keys:
            field_type, field_info = fields[key]
            # Resolve the tri-state fidelity options against this section's
            # policies, exactly as _load_fields() does per field.
            resolved_info = field_info.with_class_defaults(
                url_unquote=policies.url_unquote_secrets,
                interpolate=policies.interpolate_values,
                allow_non_finite=policies.allow_non_finite,
            )
            env_var_name = get_field_env_var_names(key, resolved_info, cls.env_prefix)[0]
            # dotenv_layer=None and override=False: this copy reads no files, so
            # a blank-string fallback resolves its default against the source
            # load's environ policy alone, never an unrelated cascade.
            processed = self._process_override(
                key,
                field_type,
                resolved_info,
                overrides[key],
                env_var_name,
                validate=validate,
                dotenv_layer=None,
                override=False,
                read_environ=read_environ,
                section_policies=policies,
            )
            setattr(self, key, processed.value)
            # Only a nested section container processes to a None source, and
            # those fields are handed to the recursion below. An override value
            # is caller-supplied, so it has no winning env-var name.
            sources[key] = cast(FieldSource, processed.source)
            env_vars[key] = None

        # Always install fresh provenance dicts on the clone so the source and
        # derived copy never share them, even on nested-only or no-op overrides.
        self._field_sources = sources
        self._field_env_vars = env_vars
        changed = bool(leaf_keys)
        if changed:
            self._loaded = True

        for key, child_overrides in nested.items():
            section = resolve_nested_section(fields[key][0])
            if section is None:  # pragma: no cover - invariant guaranteed by partitioning
                continue
            child_cls, optional = section
            child = _bound_field_value(self, key)
            section_path = f"{_path_prefix}{key}"
            if child_overrides is None:
                # Partitioning permits None only for an optional nested section.
                setattr(self, key, None)
                changed = True
                continue
            if optional and child is None:
                # Activating an inactive optional section materialises a fresh
                # loaded instance from its inherited policies, defaults, and
                # supplied overrides — without touching the source config.
                activated = child_cls()
                activated._load_overrides = record_overrides(child_cls, child_overrides)
                activated._load_fields(
                    {},
                    validate=validate,
                    dotenv_layer=None,
                    override=False,
                    read_environ=read_environ,
                    is_root=False,
                    parent_policies=policies,
                    parent_section_chain=(*self._parent_section_chain, cls),
                    section_ancestors=(*self._parent_section_chain, cls, child_cls),
                    overrides=child_overrides,
                )
                setattr(self, key, activated)
                changed = True
                continue
            if not isinstance(child, child_cls):
                raise ValueError(
                    f"cannot apply overrides to nested section {section_path!r} on "
                    f"{cls.__name__}: expected a loaded {child_cls.__name__} instance, "
                    f"got {type(child).__name__}"
                )
            if not child._loaded:
                raise ValueError(
                    f"cannot apply overrides to nested section {section_path!r} on "
                    f"{cls.__name__}: section is not loaded"
                )
            if child._apply_overrides(
                child_overrides,
                validate=validate,
                read_environ=read_environ,
                parent_policies=policies,
                changed_sections=changed_sections,
                _path_prefix=f"{section_path}.",
            ):
                # Recorded after the child's own descendants, which keeps the
                # list ordered deepest-first for the caller's post_load() pass.
                changed_sections.append(child)
                changed = True

        if changed:
            # An applied leaf (or a section containing one) always makes
            # `overrides` non-empty. Merge over the source's snapshot by field
            # so a container-typed leaf replaces its recorded value while a
            # nested section layers its own leaves.
            recorded = self._load_overrides
            self._load_overrides = _RecordedOverrides(
                cls,
                merge_recorded_overrides(
                    cls,
                    recorded.values() if recorded is not None else {},
                    overrides,
                ),
            )

        return changed

    @classmethod
    def load_from_dict(
        cls,
        data: Mapping[str, str],
        *,
        validate: bool = True,
    ) -> Self:
        """Load configuration from a dictionary (useful for testing).

        When to use:
            - In unit tests for deterministic, isolated config loading
            - When you have config values from a non-env source (e.g., a database)
            - When you want to bypass .env file loading entirely

        When NOT to use:
            - In production: use `load()` to read from environment and .env files

        Note:
            `load_from_dict()` has no `read_dotfiles` / `read_environ`
            knobs: its values come from the mapping, and a string default's
            `${VAR}` template resolves against `os.environ` — the documented
            behavior, kept unchanged. Callers wanting a hermetic template
            load should use `load(read_dotfiles=False, read_environ=False)`
            instead. A field resolved from one of its declared aliases
            records that alias in `field_env_vars`; a value matched only by
            the bare Python field name is not an environment variable, so it
            records `None` there while still counting in `fields_set`.

        Args:
            data: Mapping of environment variable names (or field names) to
                string values. Any `Mapping` is accepted and is read in place,
                never copied or mutated. Keys can be either an env var name
                (e.g., "DATABASE_URL", including any declared fallback alias)
                or the field name (e.g., "database_url") — a field's declared
                aliases are consulted in declaration order before its field
                name. For a config with nested sections, key nested overrides
                by their emitted leaf env var names (e.g., "APP_OIDC_PORT");
                dotted identities such as "oidc.port" (as published in
                describe() output) and a nested section's own env var (e.g.,
                "APP_OIDC" as emitted by recursive=False describe output) are
                not accepted keys and are silently ignored. A bare field name
                ("port") resolves independently in the parent and every nested
                section, so it can set the same field name in more than one
                section
            validate: Whether to perform validation (default True). Set to False
                to skip validation for performance or testing edge cases

        Returns:
            Instance of the config class with all fields populated

        Raises:
            MissingFieldError: If a required field is missing from the mapping
            TypeCoercionError: If a value cannot be coerced to the field type
            ConstraintViolationError: If a value fails validation constraints
            UnknownFieldError: If `extra_policy="forbid"` finds an unknown key
            MultipleValidationErrors: If multiple validation errors are collected

        Example:
            ```python
            config = Config.load_from_dict({
                "DATABASE_URL": "postgresql://localhost/db",
                "DEBUG": "true",
                "PORT": "8000",
            })

            # Skip validation
            config = Config.load_from_dict(data, validate=False)
            ```

        See Also:
            - [`load`][dotenvmodel.config.DotEnvConfig.load]: For production loading.
        """
        instance = cls()
        # read_environ=True keeps the documented dict-load behavior: the dict
        # is the field-value source, and template defaults resolve against
        # os.environ (see the Note in this method's docstring). No prefix-scope
        # guard here: a dict load's unknown-key candidates are exactly
        # its own keys, never `os.environ`, so strict policies stay bounded
        # without a prefix.
        instance._load_fields(data, validate=validate, read_environ=True, is_root=True)
        return instance

    @classmethod
    def load_field(
        cls,
        field_name: str,
        *,
        env: str | None = None,
        override: bool | None = None,
        env_dir: Path | str | None = None,
        read_dotfiles: bool | None = None,
        read_environ: bool | None = None,
        load_local: bool | None = None,
        params: LoadParams | None = None,
        dotenv_layer: DotenvLayer | None = None,
        validate: bool = True,
        require_explicit: bool = False,
    ) -> Any:
        """Resolve one typed, validated leaf field without loading the config.

        Bootstrap scripts, CLI subcommands, health checks, and pre-startup
        hooks often need a single value — `AppConfig.load_field("db.port")` —
        and must not be blocked by an unrelated required field, by an
        `extra_policy` scan over the whole namespace, or by a `post_load()`
        cross-field hook. The field still resolves through the pipeline
        `load()` uses: the same knobs (`env`, `override`, `env_dir`,
        `read_dotfiles`, `read_environ`, `load_local`, and the class's
        `env_selector_var`), the same inherited section policies, and the same
        coercion, constraint, validator, and sensitive-value handling.

        `field_name` is a **Python field path**, never an environment
        variable name: a top-level leaf is its own name (`"port"`) and a
        nested leaf is its exact dotted path from this class (`"db.port"`,
        `"a.b.c"`). Only leaves resolve — a nested section container
        (`"db"`) is not a value, so ask for one of its fields instead. The
        path is checked against the schema before any dotfile is read, so a
        typo raises `ValueError` even when `env_dir` is missing.

        Only the named field is processed. Unrelated fields are never resolved
        or validated, so a missing required sibling does not matter;
        `extra_policy` never runs, because that policy governs a whole load's
        namespace; and no `post_load()` hook runs on this class or on any
        nested section, because the value is returned on its own rather than
        as part of a loaded instance.

        Because resolution is strictly leaf-only, optional-section activation
        (`Optional[NestedConfig]`) is NOT evaluated: resolving a leaf inside an
        optional nested section resolves that leaf as if its enclosing section
        were active — returning its default or raising `MissingFieldError`,
        even when full `load()` would leave the section `None`.

        `validate` controls the built-in constraints (`ge`/`le`, `choices`,
        `min_length`, and so on) exactly as it does in `load()`: with
        `validate=False` they are skipped, while coercion, the section's strip
        and URL-unquoting policies, and the custom hooks (`Field(validator=...)`
        and `@field_validator`, in both `mode="before"` and `"after"`) still
        run. A hook on a nested section binds to an instance of that section
        class, exactly as it does when the section loads — but that instance is
        bare, because no sibling field was loaded, so a sibling attribute is
        `None` and a hook must judge the value it is handed rather than other
        fields.

        Validate at the boundary before the schema walk or any I/O: a
        non-`LoadParams` *params* or non-`DotenvLayer` *dotenv_layer* raises a
        `TypeError` naming only the value's type, and an explicit
        `read_dotfiles=False` together with a *dotenv_layer* raises
        `ValueError` — that pair contradicts itself, because nothing would be
        read from the layer.

        With `require_explicit=True` the lookup refuses to fall back to the
        field's own default: an unset variable, or a blank value that would
        resolve the default for a non-`Optional` field, raises
        `MissingFieldError` before `default_factory`, a `${VAR}` default
        template, or default validation runs. Any external value still
        resolves — including a blank `""` that is the configured value for an
        `Optional[T]`, a `str`, a collection, or a declared blank
        `Literal`/`Enum` member — and the rule stays active with
        `validate=False`. Use `load_field_with_source()` when the provenance is
        part of the answer: it returns the same value together with the
        `FieldSource` that supplied it.

        Diagnostics carry the same sensitive-value protection as `load()`: a
        `SecretStr`, DSN, or `Field(sensitive=True)` field masks its value in
        coercion, constraint, and validator errors, and the exception chain is
        detached so an enclosing `except` block cannot reintroduce it.

        When to use:
            - To read one setting before the rest of the config can load
              (a port for a health check, a log level for early setup)
            - To validate a single field in a script or CLI subcommand

        When NOT to use:
            - When the whole config is needed: `load()` costs one cascade read
              and returns every field
            - When cross-field `post_load()` invariants matter: they are
              deliberately not run here
            - When optional-section activation (`Optional[NestedConfig]`)
              matters: `load_field()` resolves the leaf directly without
              evaluating whether its enclosing section is active

        Args:
            field_name: The leaf's Python field path — a top-level field name,
                or the exact dotted path to a nested section's field.
            env: Environment name (e.g., "dev", "prod", "test"). If None,
                reads the class's `env_selector_var` (when set) and then the
                `ENV` environment variable, defaulting to "dev".
            override: If True, .env file values take precedence over existing
                environment variables. If None, `DOTENV_OVERRIDE` applies, else
                False.
            env_dir: Custom base directory for .env files — a `str` is
                accepted and converted to a `Path`. If None, uses the
                `DOTENV_DIR` environment variable or current working directory.
            read_dotfiles: If False, skip the .env cascade entirely — no files
                are probed and a missing `env_dir` does not raise.
            read_environ: If False, `os.environ` is excluded as a value source,
                leaving the merged dotfile cascade and field defaults.
            load_local: Whether `.env.local` and `.env.{env}.local` are read.
                If None, `DOTENV_LOAD_LOCAL` applies, else the default: skip
                `.local` files only when the resolved env is "test".
            params: A resolved `LoadParams` record — either
                `config.loaded_with()` or
                `resolve_load_params(..., env_selector_var=cls.env_selector_var)`
                — supplying ``env``, ``override``, ``env_dir``,
                ``read_dotfiles``, ``read_environ``, and ``load_local`` for
                every keyword left as `None`. Pass `cls.env_selector_var` when
                calling `resolve_load_params()` without an explicit `env` so
                class-scoped environment selectors match `load()`. Each
                explicit keyword still wins over the record, which wins over
                the ambient `ENV` / `DOTENV_*` tier. Recorded `load()`
                overrides are never replayed.
            dotenv_layer: An already-read `DotenvLayer` snapshot — produced by
                passing that same *params* record into
                `read_env_files(params=params)` — to resolve the field from.
                Supplying it skips the cascade read entirely: no filesystem
                probe, no duplicate-key warning, and no re-interpolation, so
                one snapshot can serve any number of fields. The layer is
                consumed verbatim: later explicit lookup knobs (such as
                `read_environ=False` or `load_local=False`) affect only
                per-field process-environment lookup and string-default
                interpolation — they never re-read the cascade, drop `.local`
                keys already merged into the layer, or rewrite/undo `${VAR}`
                interpolation already applied when the layer was read. A
                supplied layer wins over a recorded or ambient
                `read_dotfiles=False`, because the snapshot is already in hand;
                only an explicit `read_dotfiles=False` conflicts with it.
            validate: Whether to enforce the field's built-in constraints
                (default True). Custom hooks run either way, because they may
                transform the value rather than only reject it.
            require_explicit: If True, guarantee that the returned value does
                not come from the field's own default, raising
                `MissingFieldError` for an unset variable or for a blank value
                that would fall back for a non-`Optional` field. The check runs
                before `default_factory`, a `${VAR}` default template, and
                default validation, and stays active with `validate=False`. A
                blank `""` that is itself the configured value for an
                `Optional[T]` field (`None` with external provenance), `str`,
                collection, or declared blank `Literal`/`Enum` member still
                passes. For an active leaf without overrides this matches
                `load()`'s `fields_set`, with two deliberate exceptions:
                (1) single-field lookups are leaf-only and do not evaluate
                optional-section activation (`Optional[NestedConfig]`), so a
                leaf inside an inactive or required optional section can pass
                with external provenance (for example `""` on a `str` leaf,
                which never activates a section) even when full `load()` leaves
                the section `None` or raises `MissingFieldError`; and
                (2) recorded `load(overrides=...)` entries count in the loaded
                instance's `fields_set` but are never replayed by
                `params=config.loaded_with()`.

        Returns:
            The coerced, validated value, as `load()` resolves it for that leaf
            when its enclosing section is active — before any `post_load()`
            hook on the class or a section rewrites it.

        Raises:
            TypeError: If *params* is not a `LoadParams` instance or None,
                *dotenv_layer* is not a `DotenvLayer` or None, or
                *require_explicit* is not a `bool`. The message names only the
                offending type, never the value, so a mistyped record, layer,
                or flag cannot leak a secret into a diagnostic.
            ValueError: If `field_name` is not a leaf field path of this schema
                (an unknown name, an environment variable name, or a nested
                section container), if `env` contains invalid characters, if
                the config tree contains a cyclic nested section, or if an
                explicit `read_dotfiles=False` is combined with a
                *dotenv_layer*. The path check runs before any dotfile is read.
            MissingFieldError: If the field is required and no source supplies
                it, or if `require_explicit=True` and the only available value
                is the field's own default.
            TypeAliasResolutionError: If a field annotation contains a type
                alias that cannot be expanded — the schema cannot be walked, so
                no field path can be resolved at all.
            TypeCoercionError: If the resolved value cannot be coerced to the
                field type, or a hook returns `None` for a non-optional field.
            ConstraintViolationError: If the value fails a built-in constraint
                or a validator hook (only reachable when `validate=True` for
                built-in constraints).
            FileNotFoundError: If dotfiles are read and the resolved `env_dir`
                does not exist.
            NotADirectoryError: If dotfiles are read and the resolved `env_dir`
                exists but is not a directory.

        Example:
            ```python
            class Database(DotEnvConfig):
                env_prefix = "APP_DB_"
                host: str = Field(default="localhost")
                port: int = Field(default=5432, ge=1, le=65535)


            class AppConfig(DotEnvConfig):
                env_prefix = "APP_"
                log_level: str = Field(default="INFO")
                db: Database = Field(default_factory=Database)


            # None of these calls depends on any other field in the schema.
            level = AppConfig.load_field("log_level")
            port = AppConfig.load_field("db.port")

            # One cascade snapshot, reused across every field.
            # Pass `env_selector_var=AppConfig.env_selector_var` when omitting `env`.
            from dotenvmodel import read_env_files, resolve_load_params

            params = resolve_load_params(env="prod", env_selector_var=AppConfig.env_selector_var)
            layer = read_env_files(params=params)
            level = AppConfig.load_field("log_level", params=params, dotenv_layer=layer)
            port = AppConfig.load_field("db.port", params=params, dotenv_layer=layer)
            ```

        See Also:
            - [`load`][dotenvmodel.config.DotEnvConfig.load]: Load every field.
            - [`load_field_with_source`][dotenvmodel.config.DotEnvConfig.load_field_with_source]:
              The same lookup, also returning the `FieldSource` that supplied the value.
            - [`iter_fields`][dotenvmodel.config.DotEnvConfig.iter_fields]:
              Enumerate the leaf paths this method accepts.
            - [`read_env_files`][dotenvmodel.loading.read_env_files]: Read the
              cascade snapshot a `dotenv_layer` argument carries.
        """
        # The engine also reports provenance; this entry point returns the value alone.
        value, _source = cls._load_field(
            field_name,
            env=env,
            override=override,
            env_dir=env_dir,
            read_dotfiles=read_dotfiles,
            read_environ=read_environ,
            load_local=load_local,
            params=params,
            dotenv_layer=dotenv_layer,
            validate=validate,
            require_explicit=require_explicit,
            method_name="load_field",
        )
        return value

    @classmethod
    def load_field_with_source(
        cls,
        field_name: str,
        *,
        env: str | None = None,
        override: bool | None = None,
        env_dir: Path | str | None = None,
        read_dotfiles: bool | None = None,
        read_environ: bool | None = None,
        load_local: bool | None = None,
        params: LoadParams | None = None,
        dotenv_layer: DotenvLayer | None = None,
        validate: bool = True,
        require_explicit: bool = False,
    ) -> tuple[Any, FieldSource]:
        """Resolve one leaf like `load_field()`, also reporting where it came from.

        Shares the exact lookup, validation, snapshot-pairing (`params` +
        `dotenv_layer`), and `require_explicit` contract of `load_field()`; see
        that method for full details (including the verbatim-layer rule and the
        two deliberate `fields_set` exceptions for leaf-only optional sections
        and non-replayed `load(overrides=...)`).

        The sole behavioral differences are the return value — `(value, source)`
        where `source` is `"environ"`, `"dotenv"`, or `"default"` (matching
        `load()`'s `field_sources` for an active leaf without overrides) — and
        that path errors name `load_field_with_source()`.

        Args:
            field_name: The leaf's Python field path. Path errors name this
                method.
            env: Same as `load_field()`.
            override: Same as `load_field()`.
            env_dir: Same as `load_field()`.
            read_dotfiles: Same as `load_field()`.
            read_environ: Same as `load_field()`.
            load_local: Same as `load_field()`.
            params: Same as `load_field()` — reuse `config.loaded_with()` or
                `resolve_load_params(..., env_selector_var=cls.env_selector_var)`.
            dotenv_layer: Same as `load_field()` — pair with `params` via
                `read_env_files(params=params)`; consumed verbatim.
            validate: Same as `load_field()`.
            require_explicit: Same as `load_field()` — guarantee the value does
                not come from the field's own default (`source != "default"`).

        Returns:
            The coerced, validated value and the `FieldSource` that supplied
            it: `"environ"`, `"dotenv"`, or `"default"`.

        Raises:
            TypeError: If *params*, *dotenv_layer*, or *require_explicit* has
                the wrong type; the message names only the offending type.
            ValueError: If `field_name` is not a leaf field path, `env`
                contains invalid characters, the config tree contains a cyclic
                nested section, or an explicit `read_dotfiles=False` is
                combined with *dotenv_layer*.
            MissingFieldError: If the field is required and unset, or if
                `require_explicit=True` and only the field's own default is
                available.
            TypeAliasResolutionError: If a field annotation contains a type
                alias that cannot be expanded.
            TypeCoercionError: If the resolved value cannot be coerced to the
                field type, or a hook returns `None` for a non-optional field.
            ConstraintViolationError: If the value fails a built-in constraint
                or a validator hook.
            FileNotFoundError: If dotfiles are read and the resolved `env_dir`
                does not exist.
            NotADirectoryError: If dotfiles are read and the resolved `env_dir`
                exists but is not a directory.

        Example:
            ```python
            value, source = AppConfig.load_field_with_source("db.port")
            if source == "default":
                print("APP_DB_PORT was not configured; using", value)

            # Fail fast instead of falling back to a default.
            port, _ = AppConfig.load_field_with_source("db.port", require_explicit=True)
            ```

        See Also:
            - [`load_field`][dotenvmodel.config.DotEnvConfig.load_field]: Full
              contract and value-only counterpart.
            - [`field_sources`][dotenvmodel.config.DotEnvConfig.field_sources]:
              Whole-config provenance map for active sections.
        """
        return cls._load_field(
            field_name,
            env=env,
            override=override,
            env_dir=env_dir,
            read_dotfiles=read_dotfiles,
            read_environ=read_environ,
            load_local=load_local,
            params=params,
            dotenv_layer=dotenv_layer,
            validate=validate,
            require_explicit=require_explicit,
            method_name="load_field_with_source",
        )

    @classmethod
    def _load_field(
        cls,
        field_name: str,
        *,
        env: str | None = None,
        override: bool | None = None,
        env_dir: Path | str | None = None,
        read_dotfiles: bool | None = None,
        read_environ: bool | None = None,
        load_local: bool | None = None,
        params: LoadParams | None = None,
        dotenv_layer: DotenvLayer | None = None,
        validate: bool = True,
        require_explicit: bool = False,
        method_name: str = "load_field",
    ) -> tuple[Any, FieldSource]:
        """Shared single-field engine behind `load_field()` and `load_field_with_source()`.

        Invariants:
            - Boundary validation (`params`, `dotenv_layer`, `require_explicit`,
              and explicit `read_dotfiles=False` vs `dotenv_layer`) runs before
              the schema walk and before any filesystem I/O, never echoing values.
            - Every knob merges across four tiers (explicit > `params` > ambient
              > default), always validating `env` via `resolve_load_params()`
              with `cls.env_selector_var`.
            - A supplied *dotenv_layer* bypasses `_layer_for()` completely and
              is consumed verbatim; a recorded or ambient `read_dotfiles=False`
              never suppresses it.
            - `_leaf_spec()` only returns leaf fields, so `processed.source` is
              always a concrete `FieldSource` (`"environ"`, `"dotenv"`, or
              `"default"`).
        """
        _validate_load_params(params)
        _validate_dotenv_layer(dotenv_layer)
        if not isinstance(require_explicit, bool):
            # Type name only: a mistyped flag could be a container holding real
            # values, so no `repr` of it may reach the message.
            raise TypeError(
                f"require_explicit must be a bool, got {type(require_explicit).__name__}"
            )
        _validate_dotenv_layer_conflict(read_dotfiles, dotenv_layer)

        spec = _leaf_spec(cls, field_name, method_name=method_name)
        # A record fills only the knobs left unset, so one explicit keyword can
        # override a single recorded setting while the rest are reused.
        if params is not None:
            env = params.env if env is None else env
            env_dir = params.env_dir if env_dir is None else env_dir
            override = params.override if override is None else override
            read_dotfiles = params.read_dotfiles if read_dotfiles is None else read_dotfiles
            read_environ = params.read_environ if read_environ is None else read_environ
            load_local = params.load_local if load_local is None else load_local
        if dotenv_layer is not None:
            # The snapshot is the whole file layer, so a recorded or ambient
            # `read_dotfiles=False` cannot switch it off: Tier 1 beats those
            # tiers. Only the explicit `False` above genuinely contradicts it.
            read_dotfiles = True
        resolved = resolve_load_params(
            env,
            env_selector_var=cls.env_selector_var,
            override=override,
            env_dir=env_dir,
            read_dotfiles=read_dotfiles,
            read_environ=read_environ,
            load_local=load_local,
        )
        # A supplied layer skips the cascade read entirely, so the snapshot is
        # reused verbatim: no probes, no duplicate-key warnings, and no
        # re-interpolation of values the reader already resolved.
        layer = dotenv_layer if dotenv_layer is not None else _layer_for(resolved)
        env_var_name, raw_value, raw_source = _resolve_environ_input(
            spec.env_vars,
            spec.field_info,
            dotenv_layer=layer,
            override=resolved.override,
            read_environ=resolved.read_environ,
        )
        chain = _enclosing_section_chain(cls, spec.field_path)
        # Process the field on a bare instance of the section that declares it,
        # so an instance-bound @field_validator receives the `self` a full load
        # would give it (the root class is the wrong receiver for a nested
        # leaf) and the section's own policy resolution applies unchanged.
        section = spec.section_cls()
        try:
            processed = section._process_field(
                spec.field_name,
                spec.field_type,
                spec.field_info,
                raw_value,
                env_var_name,
                raw_source=raw_source,
                validate=validate,
                require_explicit=require_explicit,
                dotenv_layer=layer,
                override=resolved.override,
                read_environ=resolved.read_environ,
                section_policies=resolve_section_policies(
                    spec.section_cls, _resolve_parent_policies(chain)
                ),
                parent_section_chain=chain,
                section_ancestors=(*chain, spec.section_cls),
            )
        except ValidationError as error:
            # Reuse the load pipeline's single-error boundary so an already
            # masked sensitive failure keeps its detached chain and the
            # specific error type reaches the caller unchanged.
            _raise_collected([error])
            # _raise_collected always raises for a non-empty list; this is the
            # terminal statement the type checker needs to see.
            raise  # pragma: no cover
        # `_leaf_spec()` only ever returns a leaf, and a leaf always records its
        # source; the `None` case belongs to section containers.
        if processed.source is None:  # pragma: no cover - leaf invariant
            raise RuntimeError(f"Leaf field {spec.dotted_name!r} resolved without provenance")
        return processed.value, processed.source

    @classmethod
    def cached(
        cls,
        env: str | None = None,
        *,
        override: bool | None = None,
        env_dir: Path | str | None = None,
        read_dotfiles: bool | None = None,
        read_environ: bool | None = None,
        load_local: bool | None = None,
    ) -> Self:
        """Return the process-wide cached instance for this exact config class, loading it on first call.

        Lazy and thread-safe: concurrent first callers race on a lock; only one
        calls `load()`, the rest block and receive the same instance. Subsequent
        calls (from any thread) return the cached instance immediately without
        re-reading the environment, ignoring any arguments passed after the first
        call (a warning is logged if the caller's arguments resolve differently
        from the `LoadParams` the cached instance holds).

        The cached instance is stored as a private class attribute on the config
        class itself (not in a module-level registry), so its lifetime is tied
        to the class object — when nothing else references the class, both the
        class and its cached instance become collectible together.

        Calling `.reload()` on the returned instance mutates it in place; since
        `cached()` always returns the same object, subsequent `cached()` calls
        see the reloaded values.

        This is the supported way to get a single shared instance in application
        code. Call `reset_cached()` to force the next `cached()` call to reload —
        this is the supported way to exercise more than one configuration in the
        same process (e.g. between tests).

        When to use:
            - In application code to obtain a single shared config instance
            - When you want lazy initialization that reads the environment only
              on first access
            - When you need thread-safe singleton initialization without
              hand-rolling your own lock

        When NOT to use:
            - In tests that need different configurations per test: use
              `cached_override()` for a scoped, self-restoring override, or call
              `reset_cached()` in a fixture between tests; otherwise use
              `load()` or `load_from_dict()` instead of `cached()`
            - When you need multiple instances with different parameters
            - From within a `post_load()` hook or field `validator` on the same
              class: a reentrant `cached()` call for the same class while its
              first load is still in flight raises `RuntimeError` (see below).
              Calling `cached()` for *other* classes from those hooks is
              supported.

        Args:
            env: Environment name (e.g., "dev", "prod", "test"). If None, reads
                the class's `env_selector_var` (when set) and then the `ENV`
                environment variable, defaulting to "dev". Only used on the
                first call; ignored once the cache is warm.
            override: If True, .env file values take precedence over existing
                environment variables. If False or None (the default),
                existing environment variables take precedence over .env
                files. Only used on the first call; ignored once the cache
                is warm.
            env_dir: Custom base directory for .env files — a `str` is
                accepted and converted to a `Path`. If None, uses
                the `DOTENV_DIR` environment variable or current working directory.
                Only used on the first call; ignored once the cache is warm.
            read_dotfiles: If False, skip the .env cascade entirely (see
                `load()`). Only used on the first call; ignored once the
                cache is warm.
            read_environ: If False, exclude `os.environ` as a value source
                (see `load()`). Only used on the first call; ignored once
                the cache is warm.
            load_local: Whether to include `.local` files (see `load()`).
                Only used on the first call; ignored once the cache is warm.

        Returns:
            The cached instance of this config class. On the first call, loads
            and caches a new instance; on subsequent calls, returns the
            existing cached instance.

        Raises:
            MissingFieldError: If a required field is not set in any source
                (only on first call)
            TypeCoercionError: If a value cannot be coerced to the field type
                (only on first call)
            ConstraintViolationError: If a value fails validation constraints
                (only on first call)
            UnknownFieldError: If `extra_policy="forbid"` finds an unknown key
                (only on first call)
            MultipleValidationErrors: If multiple validation errors are collected
                (only on first call)
            ValueError: If the resolved `env` contains invalid characters (path
                traversal protection), or if `extra_policy` is `warn`/`forbid`,
                the default `extra_policy_scope="all"` scans the process
                environment, and no prefix scope covers every leaf (see `load()`)
                (only on first call)
            RuntimeError: If `cached()` is called reentrantly for the same
                class from within that class's own `load()` / `post_load()` /
                field `validator` hooks. The internal lock is reentrant, so
                the nested call would not deadlock — it would see a cold
                cache and recurse into `load()` without bound; it is rejected
                instead. A circular cross-class hook chain (A's hook loads B,
                B's hook loads A) collapses back onto the first class and
                raises the same `RuntimeError`. Calling `cached()` for other
                classes from hooks is supported. Hooks that need the instance
                mid-load should use `self`, or call `cls.load()` directly with
                re-entry guarding (an unconditional `cls.load()` inside
                `post_load()` re-runs the hooks and recurses until
                `RecursionError`).

        Example:
            ```python
            # Application code — first call loads, rest reuse
            config = AppConfig.cached()
            config.port  # 8000

            # In tests, reset between configurations
            AppConfig.reset_cached()
            os.environ["PORT"] = "9000"
            config = AppConfig.cached()
            config.port  # 9000

            # reload() on the cached instance is visible to all holders
            config.reload(env="prod")
            AppConfig.cached().port  # prod value
            ```

        See Also:
            - [`load`][dotenvmodel.config.DotEnvConfig.load]: One-shot loading.
            - [`is_cached`][dotenvmodel.config.DotEnvConfig.is_cached]: Check
              the cache without loading it.
            - [`peek_cached`][dotenvmodel.config.DotEnvConfig.peek_cached]:
              Read the cached instance without loading it.
            - [`reset_cached`][dotenvmodel.config.DotEnvConfig.reset_cached]:
              Clear the cache for this class.
            - [`cached_override`][dotenvmodel.config.DotEnvConfig.cached_override]:
              Scoped, self-restoring override for tests.
        """
        return cast(
            Self,
            acquire_cached(cls, env, override, env_dir, read_dotfiles, read_environ, load_local),
        )

    @classmethod
    def is_cached(cls) -> bool:
        """Return whether this exact class has a cached `cached()` instance.

        A read-only probe: it inspects this class's own cache entry, performs
        no environment or file I/O, and never calls `load()`. Safe to call
        before startup to decide whether a config has already been loaded.
        Only the exact class is inspected — a subclass of a cached class
        reports `False` until it has been cached itself. Also returns `True`
        while a `cached_override()` block is active (the override instance is
        the cached instance for the block's duration). Both this probe and
        `peek_cached()` are deliberately lock-free, transient point-in-time
        observations — not for check-then-act synchronization.

        When to use:
            - Pre-startup checks that need to fail closed before a config is
              loaded (e.g. an allow-list check that must not trigger I/O)
            - Tests that assert on cache state without loading

        Returns:
            `True` if this class has its own cached instance, `False` otherwise.

        Example:
            ```python
            assert AppConfig.is_cached() is False
            config = AppConfig.cached()
            assert AppConfig.is_cached() is True
            ```

        See Also:
            - [`peek_cached`][dotenvmodel.config.DotEnvConfig.peek_cached]: Get
              the instance without loading it.
            - [`reset_cached`][dotenvmodel.config.DotEnvConfig.reset_cached]:
              Clear the cache for this class.
        """
        return has_cached(cls)

    @classmethod
    def peek_cached(cls) -> Self | None:
        """Return this class's cached instance without loading one.

        A read-only probe: it reads the instance `cached()` already stored,
        performs no environment or file I/O, and never calls `load()`. Returns
        `None` when this exact class has not been cached. While a
        `cached_override()` block is active, the override instance is
        returned. A subclass of a cached class gets `None` until it has been
        cached itself. Like `is_cached()`, this is a deliberately lock-free,
        transient point-in-time observation — not for check-then-act
        synchronization.

        When to use:
            - Reading an already-loaded config in pre-startup checks that must
              not trigger `load()` (e.g. an SSRF allow-list that fails closed)
            - Asserting on cache state in tests without loading

        Returns:
            The cached instance, or `None` if this class is not cached.

        Example:
            ```python
            cached = AppConfig.peek_cached()
            if cached is None:
                raise RuntimeError("AppConfig must be loaded before URL validation")
            check_url(cached.base_url)
            ```

        See Also:
            - [`is_cached`][dotenvmodel.config.DotEnvConfig.is_cached]: Boolean
              form of the same probe.
            - [`cached`][dotenvmodel.config.DotEnvConfig.cached]: Loads on
              first call.
        """
        return cast(Self | None, get_cached(cls))

    @classmethod
    def reset_cached(cls) -> None:
        """Clear this class's cached `cached()` instance, if any.

        The next call to `cached()` will call `load()` again. Use this in test
        teardown/fixtures when a test changes environment variables and needs
        `cached()` to observe the new values. For a single test that needs a
        different config, prefer `cached_override()` (scoped and self-restoring).
        Only affects this exact class — other `DotEnvConfig` subclasses' caches
        are unaffected.

        When to use:
            - In test fixtures to ensure each test gets a fresh config
            - After changing environment variables to force `cached()` to
              re-read the environment

        Raises:
            RuntimeError: If called for this class from within that same
                class's own in-flight `load()` / `post_load()` / field
                `validator` hook: the load installs its instance when it
                completes, which would silently undo the reset. Calling
                `reset_cached()` for *other* classes from hooks is fine.

        Example:
            ```python
            @pytest.fixture(autouse=True)
            def reset_config_cache():
                yield
                AppConfig.reset_cached()
            ```

        See Also:
            - [`cached`][dotenvmodel.config.DotEnvConfig.cached]: Get the
              cached instance.
        """
        clear_cached(cls)

    @classmethod
    @contextmanager
    def cached_override(cls, instance: Self) -> Generator[Self, None, None]:
        """Temporarily replace the cached() instance for this class inside a `with` block.

        On exit, restores whatever was cached before the `with` block started —
        the previous instance if one existed, or nothing (uncached) if `cached()`
        had never been called. Restoration happens even if the `with` block
        raises. This is a scoped, self-cleaning alternative to `reset_cached()`
        for tests: a forgotten `reset_cached()` call leaks state into the next
        test, whereas `cached_override()` cannot forget to clean up.

        Warning:
            ``cached_override()`` is not designed for use while other threads
            may concurrently call ``cached()`` on the same class. The override
            window (between the initial set and the final restore) is not
            synchronized against concurrent readers beyond the lock-protected
            set/restore operations themselves. Overlapping a
            ``cached_override()`` block with genuinely concurrent cross-thread
            ``cached()`` calls on the same class is unsupported and racy in
            terms of *which* threads observe the override vs. the restored
            value during the transition, even though no data corruption occurs.

        Args:
            instance: The instance `cached()` should return for the duration of
                the `with` block.

        Yields:
            `instance`, unchanged, for convenience in a `with ... as` binding.

        Raises:
            RuntimeError: If entered for this class from within that same
                class's own in-flight `load()` / `post_load()` / field
                `validator` hook: the load installs its instance when it
                completes, which would silently discard the override. Calling
                `cached_override()` for *other* classes from hooks is fine.

        Example:
            ```python
            test_config = AppConfig.load_from_dict({"PORT": "9000"})
            with AppConfig.cached_override(test_config):
                assert AppConfig.cached() is test_config
            # Previous cached() state (or absence of one) is restored here.
            ```

        See Also:
            - [`reset_cached`][dotenvmodel.config.DotEnvConfig.reset_cached]:
              Unconditional clear, not scoped/auto-restoring.
        """
        had_cached, previous = begin_override(cls, instance)
        try:
            yield instance
        finally:
            end_override(cls, had_cached, previous)

    def post_load(self) -> list[ValidationError] | None:
        """Normalize derived values and run cross-field validation after loading.

        Runs once after all fields are loaded and validated on `load()`,
        `load_from_dict()`, `reload()`, and nested config loading.
        `with_overrides()` runs it on changed nested sections and then on the
        root copy. Always runs, including with `validate=False` (consistent
        with the per-field `validator` hook: transformation is part of
        loading). The default implementation is a no-op.

        Usage modes (combinable in one body):

        - Fix / transform: mutate `self` (e.g. apply fallback values),
          return `None`.
        - Cross-validate: return a list of `ValidationError`. One error is
          raised directly; several are raised as `MultipleValidationErrors`.
        - Continue: log or swallow issues internally, return `None`.
        - Fatal: raise; an exception that is neither `ValidationError`
          nor `MultipleValidationErrors` propagates unchanged.

        Tag each returned error with the primary field name and reference
        other participating fields in `error_msg`. Do not embed secret
        values in `error_msg` — the library redacts the `value` attribute
        but cannot mask prose. The same applies to exceptions raised from
        the hook: they propagate unmasked, so never interpolate secrets
        into a raised exception's message. The hook runs only when every
        field loaded cleanly, and does not run on bare `Cls()` construction.

        On a successful `reload()`, its mutations are committed to the
        caller's instance together with the reloaded fields; when it returns
        errors or raises, the reload is discarded and the caller's instance
        keeps the state it held before the call. During `reload()`, both
        `post_load()` and instance-bound `@field_validator` methods execute
        against a temporary shallow staging clone whose attributes are cleared
        once `reload()` completes: hooks must not retain or publish `self` or
        bound methods of `self` in external registries, caches, or callbacks
        (register the instance after `load()`/`reload()` returns instead), and
        mutating a *shared* object in place — a custom attribute, a slot
        value, or a `default_factory` returning a shared object — is not
        rolled back on failure.

        Returns:
            `None` or an empty list on success; a list of `ValidationError`
            describing cross-field violations otherwise.

        Example:
            ```python
            class DatabaseConfig(DotEnvConfig):
                primary_dsn: str = Field()
                replica_dsn: str | None = Field(default=None)
                pool_min: int = Field(default=1)
                pool_max: int = Field(default=10)

                def post_load(self) -> list[ValidationError] | None:
                    # Fix / transform: fall back to the primary DSN.
                    if self.replica_dsn is None:
                        self.replica_dsn = self.primary_dsn

                    # Cross-validate: pool bounds must stay coherent.
                    if self.pool_min > self.pool_max:
                        return [
                            ValidationError(
                                field_name="pool_min",
                                value=self.pool_min,
                                error_msg="pool_min must be <= pool_max",
                            )
                        ]
                    return None
            ```

        See Also:
            - [`load`][dotenvmodel.config.DotEnvConfig.load]: Triggers this hook.
            - [`reload`][dotenvmodel.config.DotEnvConfig.reload]: Re-runs this hook.
            - [`Field`][dotenvmodel.fields.Field]: Per-field `validator` hook for
              single-field validation and transformation.
            - [`MultipleValidationErrors`][dotenvmodel.exceptions.MultipleValidationErrors]:
              Raised when this hook returns several errors.
        """
        return None

    def dict(self) -> dict[str, Any]:
        """Return configuration as a dictionary with actual values.

        Returns:
            Dictionary mapping field names to their current values

        Example:
            ```python
            config = Config.load()
            print(config.dict())
            # {'database_url': 'postgresql://...', 'debug': True, 'port': 8000}
            ```

        See Also:
            - [`get`][dotenvmodel.config.DotEnvConfig.get]: Get a single value with default.
        """
        result = {}
        for field_name in self._fields:
            if hasattr(self, field_name):
                result[field_name] = getattr(self, field_name)
        return result

    def get(self, key: str, default: Any = None) -> Any:
        """Get a configuration value by key with optional default.

        Args:
            key: Field name to look up
            default: Default value if field not found (default None)

        Returns:
            Field value if the field exists and is set, otherwise the default value

        Example:
            ```python
            timeout = config.get('timeout', 30)  # Returns 30 if timeout not set
            ```

        See Also:
            - [`dict`][dotenvmodel.config.DotEnvConfig.dict]: Get all values as dict.
        """
        return getattr(self, key, default)

    def __repr__(self) -> str:
        field_strs = []
        for field_name, (field_type, field_info) in self._fields.items():
            if hasattr(self, field_name):
                value = getattr(self, field_name)
                # A sensitive value that masks itself (SecretStr/BaseDsn) keeps
                # its own precise repr. A value that would render verbatim is
                # replaced by the plain mask string, never a SecretStr, so the
                # repr does not lie about the field's runtime type.
                if (
                    value is not None
                    and _is_sensitive_field(field_info, field_type)
                    and not is_sensitive_value(value)
                ):
                    field_strs.append(f"{field_name}='{SENSITIVE_MASK}'")
                else:
                    field_strs.append(f"{field_name}={value!r}")
        return f"{self.__class__.__name__}({', '.join(field_strs)})"

    @classmethod
    def get_fields(cls) -> builtins.dict[str, tuple[Any, FieldInfo]]:
        """Get all fields defined on this configuration class.

        Returns a copy of the fields dictionary to prevent external modification.

        This is an inspection helper only: `describe()`, `generate_env_example()`,
        `load()`, `load_from_dict()`, and `reload()` read the metaclass-assembled
        `_fields` registry directly, so overriding `get_fields()` affects its own
        callers only and does not alter schema rendering or loading.

        Returns:
            Dictionary mapping field names to tuples of (field type, FieldInfo).

        Example:
            ```python
            fields = AppConfig.get_fields()
            for name, (field_type, field_info) in fields.items():
                print(f"{name}: {field_type}, required={field_info.required}")
            ```

        See Also:
            - [`FieldInfo`][dotenvmodel.fields.FieldInfo]: Field metadata class.
        """
        return cls._fields.copy()

    @classmethod
    def iter_fields(cls, *, recursive: bool = True) -> Iterator[FieldSpec]:
        """Iterate the env-var-bearing leaves of this configuration schema.

        Each `FieldSpec` describes one leaf field `load()` would read: every env
        var name it resolves (the owning section's `env_prefix` plus the field
        name, or its absolute aliases in priority order), its dotted Python
        path, its declared type, its `FieldInfo`, and its owning section. The
        root class's `env_selector_var` is not a field and is never yielded.

        Args:
            recursive: Whether to descend into nested `DotEnvConfig` sections
                (default `True`). With `False`, nested fields are omitted
                entirely — unlike `describe(recursive=False)`, no opaque
                section row is fabricated, because a section class is not an
                environment variable `load()` ever reads.

        Yields:
            One `FieldSpec` per leaf, in declaration order.

        Raises:
            ValueError: If the config tree contains a cyclic nested section.
            TypeAliasResolutionError: If a field annotation contains a type
                alias that cannot be expanded.

        Example:
            ```python
            for spec in AppConfig.iter_fields():
                print(spec.env_var, spec.dotted_name, spec.required)
            ```

        See Also:
            - [`describe_fields()`][dotenvmodel.config.DotEnvConfig.describe_fields]:
              the same leaves as formatted, redacted documentation rows rather
              than raw declarations.
        """
        return leaf_fields(cls, recursive=recursive, include_nested_sections=False)

    @classmethod
    def env_var_names(cls, *, recursive: bool = True) -> frozenset[str]:
        """Return every environment variable name this schema's leaves read.

        Names come from `iter_fields()`: a nested section's leaves contribute
        their own prefixed names and an absolute `alias` appears unprefixed. A
        field declaring several aliases contributes every one of them. The
        root class's `env_selector_var` is excluded: it selects an
        environment and is not a value field.

        Args:
            recursive: Whether to include leaves of nested `DotEnvConfig`
                sections (default `True`). With `False`, nested sections are
                omitted, so no phantom section variable appears.

        Returns:
            The distinct env var names, as a frozenset.

        Raises:
            ValueError: If the config tree contains a cyclic nested section.
            TypeAliasResolutionError: If a field annotation contains a type
                alias that cannot be expanded.

        Example:
            ```python
            AppConfig.env_var_names()  # frozenset({'APP_PORT', 'APP_DEBUG'})
            ```
        """
        return frozenset(
            name for spec in cls.iter_fields(recursive=recursive) for name in spec.env_vars
        )

    @classmethod
    def env_prefixes(cls, *, recursive: bool = True) -> frozenset[str]:
        """Return the non-empty `env_prefix` values declared in this schema.

        With *recursive* true, every visited section contributes its own
        declared prefix, including a fieldless nested section — its prefix is
        still part of the tree's scope. The empty default prefix is never
        included, and this class's `env_selector_var` is not a prefix.

        Args:
            recursive: Whether to include prefixes declared by nested
                `DotEnvConfig` sections (default `True`). With `False`, only
                this class's own `env_prefix` is reported.

        Returns:
            The distinct non-empty prefixes, as a frozenset.

        Raises:
            ValueError: If the config tree contains a cyclic nested section.
            TypeAliasResolutionError: If a field annotation contains a type
                alias that cannot be expanded.

        Example:
            ```python
            class Section(DotEnvConfig):
                env_prefix = "APP_SECTION_"


            class AppConfig(DotEnvConfig):
                env_prefix = "APP_"
                section: Section = Field(default_factory=Section)


            AppConfig.env_prefixes()  # frozenset({'APP_', 'APP_SECTION_'})
            ```
        """
        if not recursive:
            return frozenset({cls.env_prefix}) if cls.env_prefix else frozenset()
        return frozenset(env_schema(cls).owned_prefixes)

    def iter_sensitive_values(self, *, recursive: bool = True) -> Iterator[str]:
        """Yield the plaintext secret values this instance currently holds.

        Walks the schema `iter_fields()` reports and extracts the actual secret
        material of each leaf, so a caller can seed a log scrubber or a
        redaction filter without hand-rolling a recursive walk. `SecretStr`
        values yield their plaintext, a DSN yields its userinfo password and
        any sensitive `;`-params, query, or fragment credentials (and, when the
        field is `sensitive=True`, the whole URL), a `sensitive=True` string or
        collection yields its strings, and `Enum` members and typed containers
        are descended into. Non-string scalars are skipped rather than passed
        through `str()`, and mapping keys are ignored unless their declared or
        runtime type is itself secret — a sensitive `dict[str, str]` yields its
        values without leaking ordinary key names.

        Each value is yielded once, in first-seen traversal order (for `set`
        and `frozenset` fields, element order follows Python iteration order).
        Empty strings are skipped; a whitespace-only secret is real secret
        material and is kept. The walk is pure — it logs nothing, performs no
        I/O, and coerces no values — and it is safe on a bare or partially
        populated instance: unset fields and absent nested sections are
        skipped. Only declared fields are inspected, never `post_load()`-computed
        attributes.

        !!! warning "The yielded values are plaintext"
            Feed them straight into your scrubber and never log, persist, or
            embed them in error messages. Scrubber ordering and length policy
            are yours: this method applies no length bound and does not sort by
            length, so a scrubber that replaces longer secrets first must sort
            these itself.

        Args:
            recursive: Whether to descend into nested `DotEnvConfig` sections
                (default `True`). With `False`, only this class's own leaf
                values are inspected.

        Yields:
            Each distinct non-empty plaintext secret string, in first-seen
            traversal order.

        Raises:
            ValueError: If the config tree contains a cyclic nested section.
            TypeAliasResolutionError: If a field annotation contains a type
                alias that cannot be expanded.

        Example:
            ```python
            config = AppConfig.load()
            secrets = list(config.iter_sensitive_values())
            # Hand `secrets` to your scrubber; never log the list itself.
            ```

        See Also:
            - [`iter_fields`][dotenvmodel.config.DotEnvConfig.iter_fields]: The
              schema this walk is driven by.
        """
        seen: set[str] = set()
        for spec in type(self).iter_fields(recursive=recursive):
            # A bare instance, or a partially populated one, has no attribute
            # for a field (or for an intermediate section): `getattr` defaults
            # to None and the `None` check below skips that leaf.
            value: object = self
            for attribute in spec.field_path:
                value = getattr(value, attribute, None)
            if value is None:
                continue
            for secret in iter_secret_strings(
                value,
                spec.field_type,
                in_sensitive_field=spec.field_info.sensitive,
            ):
                if secret not in seen:
                    seen.add(secret)
                    yield secret

    @classmethod
    def __get_pydantic_core_schema__(cls, source_type: Any, handler: Any) -> Any:
        """Embed this config as a Pydantic v2 field without a runtime dependency.

        A field may be validated from a config instance or from a field-name
        mapping. A mapping is resolved hermetically through
        ``load(overrides=...)`` with every load knob pinned, so ambient ``ENV``,
        ``DOTENV_DIR``, ``.env`` files, and class-level selectors never affect
        validation. The builder is imported inside the hook, which Pydantic
        calls only while assembling a model schema.
        """
        from dotenvmodel._pydantic import config_core_schema

        return config_core_schema(cls, handler)

    @classmethod
    def __get_pydantic_json_schema__(cls, schema: Any, handler: Any) -> Any:
        """Describe the validation or serialization JSON Schema of this config."""
        from dotenvmodel._pydantic import config_json_schema

        return config_json_schema(schema, handler)

    @classmethod
    def describe(
        cls,
        output_format: Literal["table", "markdown", "json", "html", "dotenv"] = "table",
        output: str | Path | None = None,
        line_ending: str | None = None,
        *,
        truncate: bool | None = None,
        recursive: bool = True,
        heading_level: int = 2,
        group_by_section: bool = False,
        include_validators: bool = True,
    ) -> str:
        """
        Generate documentation describing this configuration class.

        Shows all environment variables, their types, whether they're required,
        default values, descriptions, and validation constraints.

        Args:
            output_format: Output format - "table" (ASCII), "markdown", "json", "html", or "dotenv"
            output: Optional file path to save the output to
            line_ending: Line ending to use (e.g., "\\n", "\\r\\n", "\\r").
                If None, uses platform default (os.linesep)
            truncate: Whether to truncate long values, descriptions, and
                constraints. `None` (the default) truncates for `table` and
                `markdown` and renders full values for `json`, `dotenv`, and
                `html`; `True` forces truncation everywhere; `False` renders
                full values everywhere, including the table's column widths.
                A declared `Field(example=...)` is never truncated by this
                flag: only the ASCII table caps the example column at its
                width, and `False` removes even that cap.
            recursive: Whether to descend into nested `DotEnvConfig` fields
                (default `True`). Nested leaves are flattened with dotted
                `field_name` paths and each renders its own env var, computed
                with the nested class's own `env_prefix`. `False` preserves
                the shallow one-row-per-field output.
            heading_level: Root Markdown heading depth, 1-6 (default 2). Only
                affects `markdown` output; out-of-range or non-int values are
                rejected in every format.
            group_by_section: Group fields by their nested section, emitting a
                heading per section in `markdown` output and a
                `# Section: <dotted>` banner in `dotenv` output. Only changes
                output with `recursive=True`. Only supported for those two formats.
            include_validators: Whether `validator=<name>` entries appear in
                the constraints column. `False` hides internal hook names.

        Returns:
            Formatted string describing the configuration

        Raises:
            TypeError: If `heading_level` is not an `int`
            ValueError: If output_format is not recognized, `heading_level` is
                outside 1-6, `group_by_section` is requested for a format
                without section headings, or Markdown grouping would exceed
                level 6
            TypeAliasResolutionError: If a field annotation contains a type
                alias that cannot be expanded

        Example:
            ```python
            class AppConfig(DotEnvConfig):
                port: int = Field(default=8000, ge=1, le=65535, description="Server port")
                debug: bool = Field(default=False, description="Enable debug mode")

            # Print to console
            print(AppConfig.describe())

            # Save markdown to file
            AppConfig.describe(output_format="markdown", output="docs/config.md")

            # Embed in a larger docs page without competing with its `##` headings
            AppConfig.describe(output_format="markdown", heading_level=3)

            # Lossless dotenv view (documents every declaration without deduplicating;
            # use AppConfig.generate_env_example(output=".env.example") for templates)
            AppConfig.describe(output_format="dotenv")

            # Use Unix line endings regardless of platform
            AppConfig.describe(output_format="markdown", line_ending="\\n")

            # Use Windows line endings
            AppConfig.describe(output_format="markdown", line_ending="\\r\\n")

            # Render every value in full, even in the table format
            AppConfig.describe(truncate=False)
            ```
        """
        from dotenvmodel.describe import describe_single

        return describe_single(
            cls,
            output_format=output_format,
            output=output,
            line_ending=line_ending,
            truncate=truncate,
            recursive=recursive,
            heading_level=heading_level,
            group_by_section=group_by_section,
            include_validators=include_validators,
        )

    @classmethod
    def describe_fields(
        cls,
        *,
        recursive: bool = True,
        truncate: bool = False,
        dotenv: bool = False,
        include_validators: bool = True,
    ) -> "list[FieldDescription]":
        """Return this schema's fields as formatted, redacted documentation rows.

        The data form of `describe()`: the same rows every renderer receives,
        for tooling that builds its own document, table, or schema page instead
        of parsing rendered text. Values are display-ready, so a sensitive
        field's default, choices, and type members are already masked.

        Args:
            recursive: Whether to descend into nested `DotEnvConfig` fields
                (default `True`), emitting one row per nested leaf with a
                dotted `field_name`. With `False`, a nested section renders as
                one opaque row whose `type_name` names the section class,
                matching `describe(recursive=False)`. This differs from
                `iter_fields(recursive=False)`, which omits nested sections
                entirely because a section class is not an environment
                variable `load()` reads.
            truncate: Whether to cap long descriptions, defaults, and
                constraints (default `False`, so rows are complete). Only the
                ASCII table renders that cap as a column width; `example` is
                never truncated.
            dotenv: Render values in the form a `.env` file loads back rather
                than in display form, matching `describe(output_format="dotenv")`
                (default `False`).
            include_validators: Whether `validator=<name>` entries appear in
                `constraints` (default `True`). `False` keeps internal hook
                names out of a generated document.

        Returns:
            One immutable [`FieldDescription`][dotenvmodel.describe.formatters.FieldDescription]
            per rendered row, in declaration order.

        Raises:
            ValueError: If the config tree contains a cyclic nested section.
            TypeAliasResolutionError: If a field annotation contains a type
                alias that cannot be expanded.

        See Also:
            - [`iter_fields()`][dotenvmodel.config.DotEnvConfig.iter_fields]:
              the raw typed `FieldSpec` leaves, including the declaration
              itself, for callers that need more than rendered text.

        Example:
            ```python
            for row in AppConfig.describe_fields():
                print(row.env_var, row.type_name, row.required, row.env_vars)
            ```
        """
        # Function-local import, as describe() and generate_env_example() do:
        # the describe package is only needed by callers that ask for it.
        from dotenvmodel.describe.formatters import describe_class

        _, _, fields = describe_class(
            cls,
            truncate=truncate,
            recursive=recursive,
            dotenv=dotenv,
            include_validators=include_validators,
        )
        return fields

    @classmethod
    def generate_env_example(
        cls,
        output: str | Path | None = None,
        *,
        recursive: bool = True,
        line_ending: str | None = None,
        comment_required: bool = False,
        include_header: bool = True,
        include_descriptions: bool = True,
        include_examples: bool = True,
        include_validators: bool = True,
        group_by_section: bool = False,
    ) -> str:
        """
        Generate a .env.example file for onboarding new developers.

        This creates a template file showing all environment variables with:
        - Comments describing each field
        - Type and constraint information
        - Example values
        - Required vs optional fields

        A primary environment variable that several declarations share — a
        nested section and a root, two fields of one flattened config, or the
        same section reused twice — is written once. Compatible declarations
        reconcile into one entry with the safest sensitivity and requiredness,
        so copying the template to `.env` produces no duplicate keys;
        incompatible ones raise `ValueError` before anything is written.

        Args:
            output: Optional file path to save the .env.example to (e.g., ".env.example")
            recursive: Whether to descend into nested `DotEnvConfig` fields
                (default `True`) and emit each nested leaf's real env var.
            line_ending: Line ending to use. If None, uses platform default.
            comment_required: Render required fields' value lines commented out
                (`# VAR=`) instead of active (`VAR=`).
            include_header: Whether to emit the `# Configuration for ...` banner.
            include_descriptions: Whether field description comments appear
                above each variable. Type and constraint comments are always
                emitted.
            include_examples: Whether generic and author-declared `# Example:`
                hint lines appear. A sensitive field's masked placeholder
                value line (e.g. `# API_KEY=your_secret_here`) is kept either
                way, so disabling examples never reveals secret material.
            include_validators: Whether `validator=<name>` entries appear in the
                constraints comment.
            group_by_section: Emit a `# Section: <dotted>` banner before each
                nested section. Only has an effect with `recursive=True`.

        Returns:
            .env.example file content

        Raises:
            ValueError: If two declarations of one env var cannot be reconciled
            TypeAliasResolutionError: If a field annotation contains a type
                alias that cannot be expanded

        Example:
            ```python
            class AppConfig(DotEnvConfig):
                port: int = Field(default=8000, ge=1, le=65535, description="Server port")
                api_key: str = Field(description="API key for external service")
                debug: bool = Field(default=False, description="Enable debug mode")

            # Generate and save .env.example
            AppConfig.generate_env_example(output=".env.example")

            # Or print to console
            print(AppConfig.generate_env_example())

            # Keep required variables unset until real values are supplied
            AppConfig.generate_env_example(comment_required=True)

            # Output:
            # # Configuration for AppConfig
            #
            # # Server port
            # # Type: int | Constraints: ge=1, le=65535
            # # PORT=8000
            #
            # # API key for external service
            # # Type: str
            # # Example: API_KEY=your_value_here
            # # API_KEY=
            # ...
            ```
        """
        from dotenvmodel.describe import generate_env_example

        return generate_env_example(
            cls,
            output=output,
            recursive=recursive,
            line_ending=line_ending,
            comment_required=comment_required,
            include_header=include_header,
            include_descriptions=include_descriptions,
            include_examples=include_examples,
            include_validators=include_validators,
            group_by_section=group_by_section,
        )
