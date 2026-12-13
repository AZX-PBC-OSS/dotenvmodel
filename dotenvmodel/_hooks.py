"""Custom validator hook execution and sensitive-field error policy.

Every value `DotEnvConfig` loads passes through built-in field constraints and
the custom validator chain: `mode="before"` decorator hooks run on the raw
external string, then the inline `Field(validator=...)` hook, then
`mode="after"` decorator hooks in definition order. This module owns that
chain and the error policy around it:

- `_run_field_validator()` is the single hook runner. It decides from the
  field's declared type and `sensitive` flag whether a failure is masked, so a
  secret can never leak through an error, its message, or its
  ``__cause__``/``__context__`` chain.
- `_curated_sensitive_message()` is the narrow opt-in that lets an exact
  built-in validation error contribute a curated sensitive-field message.
- `_typed_before_hook_result()` adopts a non-``str`` value returned by a
  before-hook, rejecting anything that is not already the declared type.
- `_iter_exception_graph()`, `_requires_detached_raise()`, and
  `_raise_collected()` collect failures into the public single-or-aggregate
  shape while preserving the empty-chain guarantee of sensitive diagnostics.

`_validate_and_apply_hooks()` is the single entry point shared by the
raw-string field pipeline and typed override adoption, so constraints,
masking, and hook order stay identical across every value path.

`DotEnvConfig` is imported only under ``TYPE_CHECKING``; this module never
imports `dotenvmodel.config` at runtime.
"""

from __future__ import annotations

import inspect
import sys
from collections.abc import Callable, Generator
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Literal, cast, get_args, get_origin

from typing_extensions import TypeForm

from dotenvmodel._casefold import canonical_spelling, plain_str_members
from dotenvmodel._constants import SENSITIVE_MASK
from dotenvmodel._declared_members import (
    declared_disjoint_union,
    flatten_literal_union,
    match_exact_members,
)
from dotenvmodel._typing import is_optional_type, unwrap_optional
from dotenvmodel.coercion import (
    _declared_type_name,
    _is_sensitive_field,
    _masked_report_value,
    matches_declared_member,
)
from dotenvmodel.exceptions import (
    ConstraintViolationError,
    MultipleValidationErrors,
    TypeCoercionError,
    ValidationError,
    _has_empty_exception_chain,
    _raise_without_context,
)
from dotenvmodel.fields import FieldInfo, ValidatorContext, _validator_name
from dotenvmodel.types import is_sensitive_type, is_sensitive_value
from dotenvmodel.validation import validate_field

if TYPE_CHECKING:
    from dotenvmodel.config import DotEnvConfig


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


def _is_declared_literal_member(field_type: TypeForm[Any], value: Any) -> bool:
    """Whether *value* is exactly one of the type's declared ``Literal`` members.

    Covers every form that declares members: a bare ``Literal[...]``, a split
    multi-``Literal`` union (``Literal["a"] | Literal["b"]``), and a disjoint
    ``Scalar | Literal[...]`` union's sentinels. Exact runtime types keep
    ``True`` distinct from ``1`` and an ``IntEnum`` member distinct from the
    ``int`` it compares equal to.

    Args:
        field_type: The Optional-unwrapped field annotation
        value: The value a before-hook returned

    Returns:
        True when the value is one of the declared members
    """
    if get_origin(field_type) is Literal:
        members: tuple[Any, ...] = get_args(field_type)
    else:
        union = declared_disjoint_union(field_type)
        if union is None:
            flattened = flatten_literal_union(field_type)
            members = () if flattened is None else flattened.literal_values
        else:
            members = union.literal_values
    return bool(match_exact_members(members, value))


def _typed_before_hook_result(
    field_name: str,
    value: Any,
    field_type: TypeForm[Any],
    field_info: FieldInfo,
    env_var_name: str,
) -> Any:
    """Adopt a non-``str`` raw value coming out of the before-hook pipeline.

    ``None`` keeps its Optional meaning. A value already of the field's
    Optional-unwrapped declared type is accepted: parameterized generics
    such as ``list[str]`` match by their origin, and ``Literal`` members match
    by exact type. That applies to every form that declares ``Literal``
    members — a bare ``Literal[...]``, a split multi-``Literal`` union, and a
    disjoint ``Scalar | Literal[...]`` union, whose other values are checked
    against the scalar arm. The caller then applies any declared Path options.
    A ``datetime`` is never adopted by a ``date`` field or a union with a
    ``date`` scalar arm, even though ``datetime`` subclasses ``date``.
    Re-coercing a typed value would at best rebuild it and at worst die on a
    string-only method (``bool`` has no ``lower``, ``list`` no ``split``,
    ``UUID`` no ``replace``). ``Any`` names no concrete type to
    instance-check against, so it adopts nothing either. Every other non-``str``
    value is a hook-contract violation and fails with the library's coercion
    error, never a bare ``AttributeError`` from inside a coercer.

    Raises:
        TypeCoercionError: If the value is neither ``None`` nor an instance
            of the declared type (a declared member for ``Literal``).
    """
    if value is None:
        # None returns were already gated to Optional fields by the hook
        # runner; coercion would only map None to None again.
        return None
    declared = unwrap_optional(field_type)
    declared_name = _declared_type_name(declared)
    # Literal has no runtime class for isinstance(); membership with exact
    # types keeps True distinct from 1 and IntEnum distinct from int.
    if _is_declared_literal_member(declared, value):
        return value
    union = declared_disjoint_union(declared)
    scalar_type: Any = declared if union is None else union.scalar_type
    if union is None and flatten_literal_union(declared) is not None:
        # A pure Literal union has no scalar arm to instance-check.
        scalar_type = None
    origin = get_origin(scalar_type)
    if inspect.isclass(origin):
        # list[str] and friends are not classes; an already-shaped
        # collection is accepted by its origin, elements untouched.
        scalar_type = origin
    # datetime subclasses date, so a non-str date value must not be adopted by
    # a `date` field: coercing a date string can only ever produce a plain
    # date, and adopting a datetime would smuggle in a value the declared type
    # cannot express.
    if (
        inspect.isclass(scalar_type)
        and scalar_type is not Any
        and not (scalar_type is date and isinstance(value, datetime))
    ):
        try:
            if isinstance(value, scalar_type):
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
    `_field_pipeline._load_fields()`. A single error is raised unchanged so its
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


def _validate_and_apply_hooks(
    instance: DotEnvConfig,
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

    Shared by the raw-string pipeline in `_field_pipeline._process_field()` and
    typed override adoption, so both honour `validate`, sensitive masking, and
    the inline-then-decorator hook order identically.

    Args:
        instance: The config instance the decorator hooks resolve against.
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
            field_name, value, field_type, field_info, hook.resolve(instance), env_var_name
        )
    return value
