"""Exception types for dotenvmodel."""

import types
from collections.abc import Sequence
from decimal import Decimal
from typing import Any, Literal, NoReturn, Union, get_args, get_origin

from typing_extensions import TypeForm

from dotenvmodel._redaction import redact_url_password


def _format_field_type(field_type: TypeForm[Any]) -> str:
    """Render *field_type* for diagnostics without dropping Optional members or leaking Literal values.

    ``getattr(typing.Optional[Sec], "__name__")`` returns bare ``"Optional"``
    on Python 3.12+, losing the constituent type. Conversely, calling ``str()``
    on ``Literal["secret"]`` would expose declared literal values (which may be
    secrets on a ``sensitive=True`` field). Plain classes render their
    ``__name__``, ``Literal[...]`` renders as ``"Literal"``, and unions
    (including ``typing.Optional[T]`` and ``T | None``) render their formatted
    members joined with ``" | "``.
    """
    # Runtime Json[T] classes carry T outside typing's origin/args protocol;
    # their __name__ embeds it, including any Literal values.
    if (
        isinstance(field_type, type)
        and field_type.__name__.startswith("Json[")
        and hasattr(field_type, "__inner_type__")
    ):
        return f"Json[{_format_field_type(field_type.__inner_type__)}]"
    origin = get_origin(field_type)
    if origin is Literal:
        return "Literal"
    if origin is types.UnionType or origin is Union:
        parts = [
            "None" if member is type(None) else _format_field_type(member)
            for member in get_args(field_type)
        ]
        return " | ".join(parts)
    return getattr(field_type, "__name__", str(field_type))


def _value_repr(value: Any) -> str:
    """Repr a field value for error messages, redacting URL passwords.

    A container too deeply nested for ``repr`` falls back to its type name so
    formatting the established validation error cannot raise ``RecursionError``
    and hide the failure.
    """
    if isinstance(value, str):
        return repr(redact_url_password(str.__str__(value)))
    if type(value) is int:
        # An int's repr is its decimal spelling; Decimal bypasses the int limit.
        return str(Decimal(value))
    try:
        return repr(value)
    except RecursionError:
        return f"<{type(value).__name__}>"


class DotEnvModelError(Exception):
    """Base exception for all dotenvmodel errors.

    All other dotenvmodel exceptions inherit from this. Catch this if you
    want to handle any dotenvmodel error in a single except block.

    When to catch:
        - When you want to handle all config errors uniformly
        - As a fallback when specific error handling isn't needed

    Example:
        ```python
        try:
            config = AppConfig.load()
        except DotEnvModelError as e:
            print(f"Configuration error: {e}")
            sys.exit(1)
        ```

    See Also:
        - [`ValidationError`][dotenvmodel.exceptions.ValidationError]: For validation failures.
        - [`MissingFieldError`][dotenvmodel.exceptions.MissingFieldError]: For missing required fields.
    """

    pass


class ValidationError(DotEnvModelError):
    """Raised when field validation fails.

    This is the base class for specific validation errors. It's raised
    when a field value fails type coercion or constraint validation.

    When to catch:
        - When you want to handle all validation errors (coercion + constraint)
        - As a parent class for `MissingFieldError`, `TypeCoercionError`,
          `ConstraintViolationError`, and `UnknownFieldError`

    Attributes:
        field_name: Name of the field that failed validation
        value: The value that failed validation
        error_msg: Human-readable error description
        field_type: The expected type (or None)
        env_var_name: The environment variable name for error messages
        safe_message: Whether ``error_msg`` is secret-free and may be shown
            verbatim when this error is raised from a validator on a sensitive
            field. Defaults to ``False``.

    Example:
        ```python
        try:
            config = Config.load_from_dict({"PORT": "abc"})
        except ValidationError as e:
            print(f"Field: {e.field_name}")
            print(f"Error: {e.error_msg}")
        ```

    See Also:
        - [`DotEnvModelError`][dotenvmodel.exceptions.DotEnvModelError]: Base exception.
        - [`TypeCoercionError`][dotenvmodel.exceptions.TypeCoercionError]: Type coercion failures.
        - [`ConstraintViolationError`][dotenvmodel.exceptions.ConstraintViolationError]: Constraint failures.
    """

    def __init__(
        self,
        field_name: str,
        value: Any,
        error_msg: str,
        field_type: TypeForm[Any] | None = None,
        env_var_name: str | None = None,
        *,
        safe_message: bool = False,
    ) -> None:
        """Create a validation error.

        Args:
            field_name: Name of the field that failed validation.
            value: The value that failed validation.
            error_msg: Human-readable error description.
            field_type: The expected type (or None).
            env_var_name: The environment variable name for error messages.
            safe_message: Opt-in claim that ``error_msg`` contains no secret and
                may therefore be shown verbatim for a sensitive field. The
                sensitive-validator policy honours it only for an exact
                ``ValidationError``/``ConstraintViolationError`` with
                ``value=None`` and a non-blank message; every other hook
                failure stays generically masked. Must be a strict ``bool``.

        Raises:
            TypeError: If ``safe_message`` is not a ``bool``.
        """
        # A truthy non-bool here would turn a security gate into a fail-open
        # check, so the flag is validated rather than read for truthiness.
        if not isinstance(safe_message, bool):
            raise TypeError(f"safe_message must be a bool, got {type(safe_message).__name__}")
        self.field_name = field_name
        self.value = value
        self.error_msg = error_msg
        self.field_type = field_type
        self.env_var_name = env_var_name or field_name.upper()
        self.safe_message = safe_message
        super().__init__(self._format_message())

    def _format_message(self) -> str:
        """Format a detailed error message."""
        msg = f"Field '{self.field_name}' validation failed:\n"
        msg += f"  Value: {_value_repr(self.value)}\n"
        if self.field_type:
            type_name = _format_field_type(self.field_type)
            msg += f"  Expected type: {type_name}\n"
        msg += f"  Error: {self.error_msg}\n"
        msg += f"  Environment variable: {self.env_var_name}"
        return msg


def _has_empty_exception_chain(error: BaseException) -> bool:
    """Whether *error* explicitly opted out of both exception-chain links."""
    return error.__suppress_context__ and error.__cause__ is None and error.__context__ is None


def _raise_without_context(error: BaseException) -> NoReturn:
    """Raise *error* without a cause or context, including an ambient caller exception.

    ``raise ... from None`` suppresses context display but still attaches an
    exception already being handled by the caller. Clearing the context in a
    ``finally`` block runs after Python has installed that ambient exception
    and before the new error leaves this frame.
    """
    try:
        raise error from None
    finally:
        error.__context__ = None


class MissingFieldError(ValidationError):
    """Raised when a required field is not set.

    This error occurs when a required field has no value in any source
    (environment variables, .env files, or dict).

    When to catch:
        - When you want to provide specific error messages for missing config
        - When you want to show which env vars need to be set

    Attributes:
        field_name: Name of the missing field
        env_var_name: The primary environment variable name that should be set
        fallback_env_var_names: Any fallback aliases of a leaf field, in
            priority order. Empty when the field declares no fallback aliases.
        hint: Optional custom operator hint replacing the default ``Hint:``
            line (used for required optional nested sections, where sibling
            leaves activate a section rather than acting as fallback aliases).
        field_type: The expected type (or None)

    Example:
        ```python
        try:
            config = AppConfig.load()
        except MissingFieldError as e:
            print(f"Missing: {e.env_var_name}")
            print(f"Hint: {e}")
        ```

    See Also:
        - [`ValidationError`][dotenvmodel.exceptions.ValidationError]: Parent class.
    """

    def __init__(
        self,
        field_name: str,
        field_type: TypeForm[Any] | None = None,
        env_var_name: str | None = None,
        *,
        fallback_env_var_names: Sequence[str] = (),
        hint: str | None = None,
    ) -> None:
        env_name = env_var_name or field_name.upper()
        self.fallback_env_var_names = tuple(fallback_env_var_names)
        self.hint = hint
        super().__init__(
            field_name=field_name,
            value=None,
            error_msg="Required field is not set",
            field_type=field_type,
            env_var_name=env_name,
        )

    def _format_message(self) -> str:
        """Format a detailed error message for missing fields."""
        msg = f"MissingFieldError: Required field '{self.field_name}' is not set.\n\n"
        msg += f"Environment variable name: {self.env_var_name}\n"
        if self.field_type:
            type_name = _format_field_type(self.field_type)
            msg += f"Field type: {type_name}\n"
        if self.hint is not None:
            msg += f"Hint: {self.hint}"
        elif self.fallback_env_var_names:
            fallbacks = ", ".join(self.fallback_env_var_names)
            msg += (
                f"Hint: Set {self.env_var_name} (or a fallback alias: {fallbacks}) "
                "in your environment or .env file"
            )
        else:
            msg += f"Hint: Set {self.env_var_name} in your environment or .env file"
        return msg


class TypeCoercionError(ValidationError):
    """Raised when type coercion fails.

    This error occurs when a string value from the environment cannot be
    converted to the field's target type (e.g., "abc" to int).

    When to catch:
        - When you want to show helpful messages for invalid config values
        - When you want to identify which env var has a formatting issue

    Attributes:
        field_name: Name of the field that failed coercion
        value: The string value that couldn't be coerced
        error_msg: Description of why coercion failed
        field_type: The target type
        env_var_name: The environment variable name

    Example:
        ```python
        try:
            config = Config.load_from_dict({"PORT": "abc"})
        except TypeCoercionError as e:
            print(f"{e.env_var_name}: {e.error_msg}")
            # PORT: invalid literal for int() with base 10: 'abc'
        ```

    See Also:
        - [`ValidationError`][dotenvmodel.exceptions.ValidationError]: Parent class.
    """

    def _format_message(self) -> str:
        """Format a detailed error message for type coercion failures."""
        type_name = "unknown"
        if self.field_type:
            type_name = _format_field_type(self.field_type)
        msg = f"TypeCoercionError: Failed to coerce field '{self.field_name}' to type {type_name}.\n\n"
        msg += f"Value: {_value_repr(self.value)}\n"
        msg += f"Environment variable: {self.env_var_name}\n"
        msg += f"Error: {self.error_msg}\n"
        msg += f"Hint: Ensure {self.env_var_name} contains a valid {type_name}"
        return msg


class ConstraintViolationError(ValidationError):
    """Raised when a validation constraint is violated.

    This error occurs when a value passes type coercion but fails a
    validation constraint (e.g., port > 65535, string too short).

    When to catch:
        - When you want to show which constraint was violated
        - When you want to help users fix invalid config values

    Attributes:
        field_name: Name of the field that violated a constraint
        value: The value that violated the constraint
        constraint: The constraint that was violated (e.g., "ge=1")
        error_msg: Human-readable constraint error
        env_var_name: The environment variable name
        safe_message: Whether ``error_msg`` is secret-free and may be shown
            verbatim when this error is raised from a validator on a sensitive
            field. Defaults to ``False``.

    Example:
        ```python
        try:
            config = Config.load_from_dict({"PORT": "99999"})
        except ConstraintViolationError as e:
            print(f"{e.field_name}: {e.constraint} - {e.error_msg}")
            # port: le=65535 - Value must be less than or equal to 65535
        ```

    See Also:
        - [`ValidationError`][dotenvmodel.exceptions.ValidationError]: Parent class.
        - [`Field`][dotenvmodel.fields.Field]: For defining constraints.
    """

    def __init__(
        self,
        field_name: str,
        value: Any,
        constraint: str,
        error_msg: str,
        env_var_name: str | None = None,
        *,
        safe_message: bool = False,
    ) -> None:
        """Create a constraint violation error.

        Args:
            field_name: Name of the field that violated a constraint.
            value: The value that violated the constraint.
            constraint: The constraint that was violated (e.g., ``"ge=1"``).
            error_msg: Human-readable constraint error.
            env_var_name: The environment variable name for error messages.
            safe_message: Opt-in claim that ``error_msg`` contains no secret and
                may therefore be shown verbatim for a sensitive field. Must be
                a strict ``bool``.

        Raises:
            TypeError: If ``safe_message`` is not a ``bool``.
        """
        self.constraint = constraint
        super().__init__(
            field_name=field_name,
            value=value,
            error_msg=error_msg,
            env_var_name=env_var_name,
            safe_message=safe_message,
        )

    def _format_message(self) -> str:
        """Format a detailed error message for constraint violations."""
        msg = f"ConstraintViolationError: Field '{self.field_name}' violates constraint.\n\n"
        msg += f"Value: {_value_repr(self.value)}\n"
        msg += f"Constraint: {self.constraint}\n"
        msg += f"Error: {self.error_msg}\n"
        msg += f"Hint: Set {self.env_var_name} to a value that satisfies the constraint"
        return msg


def _suggestion_names(suggestions: Sequence[str]) -> tuple[str, ...]:
    """Validate suggested names and freeze them, naming only types on failure.

    A bare string is rejected even though it is a `Sequence`: iterating it
    would yield one suggestion per character. Blank entries are rejected so
    rendered hints never contain empty items. Every rejection keeps a caller's
    malformed argument from putting value text into an error message.
    """
    if isinstance(suggestions, (str, bytes, bytearray)):
        raise TypeError(
            f"suggestions must be a sequence of str, got a single {type(suggestions).__name__}; "
            "wrap it in a tuple"
        )
    if not isinstance(suggestions, Sequence):
        raise TypeError(f"suggestions must be a sequence of str, got {type(suggestions).__name__}")
    for suggestion in suggestions:
        if not isinstance(suggestion, str):
            raise TypeError(f"suggestions entries must be str, got {type(suggestion).__name__}")
        if not suggestion.strip():
            raise ValueError("suggestions entries must be non-empty strings")
    return tuple(suggestions)


class UnknownFieldError(ValidationError):
    """Raised when `extra_policy="forbid"` finds an unrecognised env var.

    The load inspects the variables in the sources its `extra_policy_scope`
    selects — the process environment and the dotfiles by default, the dotfiles
    only under `"dotenv"`, plus the caller's keys for `load_from_dict()` under
    either scope — and reports every one that no field in the config tree reads
    and no `extra_ignored_vars` entry or `extra_ignored_prefixes` prefix exempts
    — typically a typo (`APP_PROT` instead of `APP_PORT`) or a leftover from a
    removed field.

    The error is **values-free**: `value` is always `None`, and the message
    carries only the variable name and, when the load found close declared
    names, the spellings it most likely meant, so a secret that happens to sit
    in an unknown variable never reaches logs or error reports. One error is
    raised per key; several aggregate into `MultipleValidationErrors` like any
    other validation failure.

    When to catch:
        - When you want to fail startup on misconfigured or stale env vars
        - When you want to report every unknown key at once

    Attributes:
        field_name: The unknown key (no field exists to name instead)
        env_var_name: The unknown key
        value: Always `None`
        suggestions: Close matches among the config tree's declared env-var
            names, nearest first, empty when the unknown key resembles no
            declared name. Filled by a load; construct the error yourself to
            report the same hint from your own inspection.

    Example:
        ```python
        class AppConfig(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            port: int = Field(default=8000)

        try:
            AppConfig.load_from_dict({"APP_PROT": "9000"})
        except UnknownFieldError as e:
            print(e.env_var_name)  # APP_PROT
        ```

    See Also:
        - [`ValidationError`][dotenvmodel.exceptions.ValidationError]: Parent class.
        - [`DotEnvConfig.extra_policy`][dotenvmodel.config.DotEnvConfig]: The setting that enables it.
        - [`DotEnvConfig.extra_ignored_vars`][dotenvmodel.config.DotEnvConfig]: Exempts known
          non-field variables from the scan.
        - [`DotEnvConfig.extra_ignored_prefixes`][dotenvmodel.config.DotEnvConfig]: Exempts
          known non-field variable namespaces from the scan.
    """

    def __init__(self, env_var_name: str, *, suggestions: Sequence[str] = ()) -> None:
        """Create an unknown-key error.

        Args:
            env_var_name: The unknown key, exactly as spelled in its source.
            suggestions: Close matches among the config tree's declared names,
                nearest first. Must be a sequence of non-empty strings; a bare
                string or bytes, any non-sequence iterable, or a non-string
                entry raises `TypeError` naming only the offending type, and a
                blank entry raises `ValueError`, so no value text can leak
                through a malformed call.

        Raises:
            TypeError: If *suggestions* is not a sequence of strings.
            ValueError: If any entry in *suggestions* is empty or whitespace-only.
        """
        self.suggestions: tuple[str, ...] = _suggestion_names(suggestions)
        error_msg = "Unknown environment variable: no field in the config tree reads it"
        if self.suggestions:
            error_msg += f". Did you mean: {', '.join(self.suggestions)}?"
        super().__init__(
            field_name=env_var_name,
            value=None,
            error_msg=error_msg,
            env_var_name=env_var_name,
        )

    def _format_message(self) -> str:
        """Format an actionable, values-free message for an unknown key."""
        msg = f"UnknownFieldError: Unknown environment variable '{self.env_var_name}'.\n\n"
        msg += f"Environment variable: {self.env_var_name}\n"
        if self.suggestions:
            msg += f"Did you mean: {', '.join(self.suggestions)}?\n"
        msg += (
            "Hint: Remove it, add a matching field, list it in extra_ignored_vars or "
            "extra_ignored_prefixes, or set extra_policy='ignore' to allow variables "
            "that no field reads"
        )
        return msg


class MultipleValidationErrors(DotEnvModelError):
    """Raised when multiple validation errors occur simultaneously.

    When loading a config produces multiple validation failures, all errors
    are collected and raised together in this exception rather than failing
    on the first error.

    When to catch:
        - When you want to show all config errors at once (better UX)
        - When you want to identify all missing/invalid fields in one pass

    Attributes:
        errors: List of `ValidationError` instances (one per validation failure)

    Example:
        ```python
        try:
            config = AppConfig.load()
        except MultipleValidationErrors as e:
            for error in e.errors:
                print(f"  - {error.field_name}: {error.error_msg}")
        ```

    See Also:
        - [`ValidationError`][dotenvmodel.exceptions.ValidationError]: Individual errors.
    """

    def __init__(self, errors: list[ValidationError]) -> None:
        self.errors = errors
        super().__init__(self._format_message())

    def _format_message(self) -> str:
        """Format a detailed error message for multiple validation errors."""
        msg = f"MultipleValidationErrors: Configuration validation failed with {len(self.errors)} error(s):\n\n"
        for i, error in enumerate(self.errors, 1):
            msg += f"{i}. {error.__class__.__name__}: {error.error_msg}\n"
            msg += f"   Field: {error.field_name}\n"
            if error.value is not None:
                msg += f"   Value: {_value_repr(error.value)}\n"
            msg += f"   Environment variable: {error.env_var_name}\n"
            constraint = getattr(error, "constraint", None)
            if constraint is not None:
                msg += f"   Constraint: {constraint}\n"
            msg += "\n"
        return msg.rstrip()


class TypeAliasResolutionError(DotEnvModelError, TypeError):
    """Raised when a type alias in a field annotation cannot be expanded.

    Inherits from both :class:`DotEnvModelError` and :class:`TypeError`, so
    callers catching either the package's base exception or Python's typing
    ``TypeError`` handle it uniformly.

    During ``load()`` / ``load_from_dict()`` / ``reload()``, field processing
    wraps this failure into a field-scoped :class:`TypeCoercionError`. During
    documentation and schema inspection (``describe()``, ``describe_configs()``,
    ``generate_env_example()``), it propagates directly.

    When to catch:
        - When generating docs or `.env.example` files from config classes that
          may declare cyclic, unparameterized, variadic, or unevaluable type
          aliases
        - Through :class:`DotEnvModelError` when handling all dotenvmodel errors
          uniformly

    Attributes:
        alias_chain: Alias names from the outermost applied alias to the
            application that failed, so a cycle or bad specialization names
            every alias involved.
        is_cycle: Whether the failure is a recursive alias rather than an
            evaluation, arity, depth, or rebuild error.

    Example:
        ```python
        try:
            AppConfig.describe()
        except TypeAliasResolutionError as e:
            print(f"Invalid type alias chain: {' -> '.join(e.alias_chain)}")
        ```

    See Also:
        - [`DotEnvModelError`][dotenvmodel.exceptions.DotEnvModelError]: Base exception.
        - [`TypeCoercionError`][dotenvmodel.exceptions.TypeCoercionError]: Wraps alias failures during loading.
    """

    def __init__(
        self, message: str, *, alias_chain: tuple[str, ...], is_cycle: bool = False
    ) -> None:
        """Create an alias-resolution error with a strict boolean cycle marker."""
        if not isinstance(is_cycle, bool):
            raise TypeError(f"is_cycle must be a bool, got {type(is_cycle).__name__}")
        self.alias_chain = alias_chain
        self.is_cycle = is_cycle
        chain = " -> ".join(alias_chain)
        super().__init__(f"{message}: {chain}" if chain else message)
