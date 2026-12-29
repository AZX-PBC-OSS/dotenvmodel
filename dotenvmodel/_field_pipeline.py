"""Field resolution: layer precedence, coercion, defaults, and overrides.

One load resolves every declared field from up to three external value sources
(the process environment, the merged dotfile layer, and a dictionary or
override mapping) and then runs the same post-resolution pipeline: type-alias
expansion, declared-type checks (including ``Literal``-union loadability),
optional-section activation, string stripping, coercion, default and
``${VAR}`` default-template resolution, built-in constraints, and the custom
validator hooks.

This module owns that pipeline:

- `_resolve_environ_input()` is the single precedence lookup for an environment
  load and `_dict_field_value()` its dictionary counterpart, so the winning
  value and its provenance always come from one call.
- `_process_field()` resolves one field end to end, with
  `_resolve_default_value()` owning the default/factory, interpolation, and
  coercion path.
- `_load_fields()` drives every field of one section and collects its
  failures; `_process_override()` and `_process_overridden_field()` adopt
  caller-supplied overrides; `_validate_override_targets()` rejects an override
  tree that names an unusable nested section before anything is cloned, and
  `_apply_overrides()` walks a loaded instance's override tree, collecting every
  validation failure for one aggregated report.
- `_optional_section_is_active()` and its leaf helpers decide whether an
  optional nested section has any value of its own to load.

The load's resolved `env_dir` travels beside the other load context as
`path_base_dir`, so a field that opts in with `resolve_relative_to="env_dir"`
can anchor its relative `Path` values to the directory the configuration was
loaded from. It is threaded explicitly rather than read from
`DotenvLayer.base_dir`: a supplied layer is a value snapshot whose base
directory may belong to another process, while `LoadParams.env_dir` is this
load's own resolved answer.

The interpolator is an explicit argument on `_process_field()` and
`_resolve_default_value()`: `DotEnvConfig._process_field()` passes this
package's live `interpolate_value`, which keeps
`dotenvmodel.config.interpolate_value` the single patch point for
default-template resolution without this module importing
`dotenvmodel.config` at runtime. `DotEnvConfig` and `FieldSource` are imported
only under ``TYPE_CHECKING`` for the same reason.
"""

from __future__ import annotations

import copy
import inspect
import logging
import os
from collections import ChainMap
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, get_args, get_origin

from typing_extensions import TypeForm

from dotenvmodel._constants import LOGGER_NAME, SENSITIVE_MASK
from dotenvmodel._constants import (
    SENSITIVE_ALIAS_RESOLUTION_ERROR as _SENSITIVE_ALIAS_RESOLUTION_ERROR,
)
from dotenvmodel._declared_members import (
    InvalidLiteralUnionError,
    declared_disjoint_union,
    resolve_literal_union,
)
from dotenvmodel._extra_policy import _check_unknown_env_vars
from dotenvmodel._hooks import (
    _raise_collected,
    _run_field_validator,
    _typed_before_hook_result,
    _validate_and_apply_hooks,
)
from dotenvmodel._overrides import (
    _RecordedOverrides,
    merge_recorded_overrides,
    partition_override_mapping,
    record_overrides,
)
from dotenvmodel._schema import (
    ConfigEnvSchema,
    SectionPolicies,
    _reject_cycle,
    leaf_fields,
    resolve_nested_section,
    resolve_section_policies,
)
from dotenvmodel._staging import (
    _bound_field_value,
    _clone_sensitive_section_tree,
)
from dotenvmodel._typing import (
    is_optional_type,
    resolve_type_aliases,
    unwrap_optional,
)
from dotenvmodel.coercion import (
    _adopt_override_value,
    _contains_path_resolved,
    _finalize_path,
    _is_sensitive_field,
    _is_unusable_json,
    _masked_report_value,
    _raise_declaration_rejection,
    _strip_external_value,
    apply_strip,
    coerce_value,
    is_bool_scalar_type,
    is_literal_or_enum_type,
    is_non_string_scalar_type,
    is_strip_applicable_type,
    matches_declared_member,
)
from dotenvmodel.exceptions import (
    MissingFieldError,
    MultipleValidationErrors,
    TypeAliasResolutionError,
    TypeCoercionError,
    ValidationError,
    _raise_without_context,
)
from dotenvmodel.fields import FieldInfo
from dotenvmodel.loading import (
    DotenvLayer,
    _resolve_env_value_with_source,
    get_field_env_var_names,
)
from dotenvmodel.metaclass import _reject_deferred_declaration
from dotenvmodel.types import BaseDsn, SecretStr

if TYPE_CHECKING:
    from dotenvmodel.config import DotEnvConfig, FieldSource

logger = logging.getLogger(LOGGER_NAME)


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
    *,
    path_base_dir: Path | None,
) -> Any:
    """Coerce a raw value, masking any failure for a ``sensitive=True`` field.

    Coercion errors quote the offending text (``invalid literal for int()
    with base 10: 'supersecret'``), so a sensitive field replaces the reported
    value with the shared mask and the diagnostic with a generic message. The
    masked error is raised via ``_raise_without_context`` so neither the
    original coercion exception nor an ambient caller exception is attached as
    ``__context__`` and no plaintext survives in the chain.

    DSN fields are excluded: coercion already masks their reported value with
    a redacted ``SecretStr``, keeps the built-in credential-free ``ValueError``
    diagnostics for a ``BaseDsn`` subclass that inherits a single built-in
    family's construction, parsing, and validation hooks unchanged (under the
    plain ``type`` metaclass) and sets declarative knobs with valid plain
    shapes (an exact ``tuple`` of canonical lowercase RFC 3986 scheme names
    ``[a-z][a-z0-9+.-]*``, a real ``bool`` for ``require_host``, ``int | None``
    for ``default_port``, and for ``PostgresDsn`` a real ``bool`` for
    ``allow_driver``), and uses a generic ``Invalid <Type> value`` diagnostic
    for any other subclass or failure (including a post-definition non-``bool``
    ``allow_driver`` mutation; setting a non-``bool`` ``allow_driver`` in a
    ``PostgresDsn`` class body raises ``TypeError`` at class definition).

    Args:
        field_name: Name of the field
        value: Raw string value to coerce
        field_type: Field type annotation
        env_var_name: Environment variable name for error messages
        field_info: Field metadata carrying the field's options
        path_base_dir: The load's resolved ``env_dir``, used by
            ``resolve_relative_to="env_dir"``
    """
    if not field_info.sensitive or _is_dsn_field(field_type):
        return coerce_value(
            field_name, value, field_type, env_var_name, field_info, base_dir=path_base_dir
        )

    result: Any = None
    failed = False
    try:
        result = coerce_value(
            field_name, value, field_type, env_var_name, field_info, base_dir=path_base_dir
        )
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


def _reject_invalid_declaration(
    cls: type[DotEnvConfig],
    field_name: str,
    field_type: TypeForm[Any],
    raw_value: str | None,
    field_info: FieldInfo,
    env_var_name: str,
) -> None:
    """Fail closed on a declaration no load can honour.

    Two declaration checks live here because both belong to every load rather
    than to a value:

    - The ``Literal | ...`` grammar. Class definition already rejects an
      invalid or overlapping union, but a PEP 695 alias is evaluated lazily: an
      alias whose body was not yet resolvable when the class was created can
      resolve to an unloadable union by the time a load runs. A present value
      meets the same rejection in `coerce_value`; this check owns the paths
      that never reach coercion — a missing variable, a blank value, and a
      typed default — so the declaration fails instead of quietly resolving
      its default.
    - Every other declaration guard, for a field the class could not check at
      all because its aliases did not expand then (`cls._deferred_declaration_fields`).
      Bounds, an explicit ``finite``, ``case_sensitive=False``, Path options and
      the union's constraint compatibility are all judged against the live
      annotation, and class definition is the only other place they run, so
      without this a deferred declaration would carry silently inert
      constraints and policies.

    Called from the ordinary per-field pipeline, from typed override adoption,
    and from optional-section activation, which otherwise never reaches either
    check.

    Args:
        cls: The class declaring the field; supplies the deferred-declaration
            set and the declared annotation the guards must judge.
        field_name: Name of the field being processed.
        field_type: The field's annotation; the union analysis expands any
            aliases before the deferred guards inspect the declared form.
        raw_value: The raw external value, used only for the rejection
            diagnostic.
        field_info: The field's metadata, with section policies resolved.
        env_var_name: Environment variable name for the diagnostic.

    Raises:
        TypeCoercionError: If the declared union is not loadable, or a guard
            rejects a deferred declaration; masked and detached when the field
            is sensitive.
    """
    sensitive = _is_sensitive_field(field_info, field_type)
    reported_value = _masked_report_value(raw_value, field_type) if sensitive else raw_value
    try:
        resolve_literal_union(
            field_type, case_sensitive=field_info.case_sensitive, sensitive=sensitive
        )
    except InvalidLiteralUnionError as exc:
        _raise_declaration_rejection(
            field_name,
            field_type,
            env_var_name,
            exc,
            reported_value=reported_value,
            sensitive=sensitive,
        )
    except TypeAliasResolutionError:
        # Still unresolvable: the caller's alias-resolution error path owns
        # that diagnostic (field-scoped, masked), so there is no live
        # declaration to judge here.
        return
    if field_name not in cls._deferred_declaration_fields:
        return
    declared_type, declared_info = cls._fields[field_name]
    if field_info.sensitive and not declared_info.sensitive:
        # The guards render declared option values (a `starts_with` prefix, a
        # `Literal` member of a union's scalar arm). On a leaf inside a
        # sensitive section those are secret, so judge a sensitive copy while
        # preserving every declared option, including a tri-state `finite=None`
        # that only an explicit override may resolve.
        declared_info = copy.copy(declared_info)
        declared_info.sensitive = True
    try:
        _reject_deferred_declaration(cls.__name__, field_name, declared_type, declared_info)
    except (TypeError, ValueError) as exc:
        _raise_declaration_rejection(
            field_name,
            field_type,
            env_var_name,
            exc,
            reported_value=reported_value,
            sensitive=sensitive,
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
    section_cls: type[DotEnvConfig],
    *,
    env_source: Mapping[str, str] | None,
    dotenv_layer: DotenvLayer | None,
    override: bool,
    read_environ: bool,
    parent_policies: SectionPolicies,
    inherited_sensitive: bool = False,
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
        inherited_sensitive: Whether the mount being activated is declared
            `sensitive=True`. The activation checks judge each leaf's
            declaration, and a sensitive mount must keep their diagnostics
            masked even though the section itself stays inactive.

    Returns:
        True when at least one leaf has a non-inactive winning value.

    Raises:
        ValueError: If the section's tree contains a cyclic nested section.
        TypeAliasResolutionError: If a leaf annotation contains a type alias
            that cannot be expanded.
        TypeCoercionError: If a leaf declares an unloadable Literal-bearing
            annotation, or a declaration the metaclass deferred to load time
            that the declaration guards reject, even when the section would
            otherwise stay inactive.
    """
    for leaf in leaf_fields(
        section_cls, parent_policies=parent_policies, inherited_sensitive=inherited_sensitive
    ):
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
        # An inactive section must not hide a declaration no value could load:
        # its leaves would otherwise resolve defaults without reaching coercion.
        _reject_invalid_declaration(
            leaf.section_cls,
            leaf.field_name,
            leaf.field_type,
            raw_value,
            leaf.field_info,
            leaf.env_var,
        )
        if not _leaf_value_is_unset(raw_value, leaf.field_type, leaf.field_info):
            return True
    # Leaves were already checked above, but nested section container fields
    # inside an inactive section are not yielded by `leaf_fields()`; check them
    # here so an inactive section cannot hide a deferred section declaration.
    _check_deactivated_section_declarations(
        section_cls, parent_policies=parent_policies, inherited_sensitive=inherited_sensitive
    )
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
    `Literal`/`Enum` leaves activate it so `TypeCoercionError` surfaces). The
    same membership check preserves a declared whitespace member on a disjoint
    union whose scalar arm would otherwise treat it as unset.
    """
    if raw_value is None or raw_value == "":
        return True
    if not isinstance(raw_value, str) or raw_value.strip():
        return False
    if matches_declared_member(field_type, raw_value):
        return False
    return is_non_string_scalar_type(field_type) or _blank_value_is_unset(
        raw_value, field_type, field_info
    )


def _is_unloaded_section_instance(value: object, section_cls: type[DotEnvConfig]) -> bool:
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


def _resolve_environ_input(
    env_var_names: Sequence[str],
    field_info: FieldInfo,
    *,
    dotenv_layer: DotenvLayer | None,
    override: bool,
    read_environ: bool,
    environ: Mapping[str, str] | None = None,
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
        environ: Mapping to read instead of ``os.environ`` (an explicit
            single-field lookup mapping), or None for the process environment.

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
        environ=environ,
        interpolate=field_info.interpolate,
    )
    # An unset variable resolves from the field default, which is what
    # `_process_field` records either way.
    return resolved.env_var_name, resolved.raw_value, resolved.source or "default"


def _resolve_default_value(
    field_name: str,
    field_type: TypeForm[Any],
    field_info: FieldInfo,
    env_var_name: str,
    *,
    interpolate: Callable[[str, Mapping[str, str]], str],
    dotenv_layer: DotenvLayer | None,
    read_environ: bool,
    environ: Mapping[str, str] | None = None,
    path_base_dir: Path | None,
) -> tuple[Any, str | None]:
    """Resolve a defaulted field's value: default / factory, interpolation, coercion.

    Shared by the missing-value path and the empty-external-value path — once
    layer selection has picked a present empty string ``""`` (which suppresses
    lower external layers rather than falling through), a non-Optional scalar
    resolves its field default exactly like an absent key. The caller validates
    the result afterwards and is responsible for rejecting required fields
    (they have no default).

    A literal str default is a template: its ${VAR} / ${VAR:-default}
    references resolve at load time through *interpolate*, the same entry
    point the .env file layer uses, against the fully merged dotfile layer over
    the environment mapping — every merged key visible to every reference,
    unlike the file layer's progressive merged-key order (with an empty layer
    when read_dotfiles=False, or the environment alone on a dictionary load
    where dotenv_layer is None) — independent of the override knob.
    read_environ=False excludes the environment from this base too: the merged
    dotfile values when a layer was read, an empty mapping when none was (so
    references resolve to "" or the :- default). String defaults, including
    factory results, are coerced below for non-str field types. Other
    default_factory results stay verbatim, except a scalar ``Path`` one and a
    collection holding ``Path`` elements: like a ``Path`` default value they
    finalize through `_finalize_path()` / `_finalize_default_paths()` so the
    field's path options apply on this path too (unconditionally, even with
    ``validate=False``, matching string coercion and typed override adoption).
    A relative ``Path`` anchors to *path_base_dir*, the load's resolved
    ``env_dir``, when the field declares
    ``resolve_relative_to="env_dir"``.
    The ``"${"`` membership check keeps ordinary defaults off the interpolation
    path entirely;
    resolution re-runs on every load()/reload(), so a changed environment
    re-resolves the template. When ``field_info.interpolate`` is False, literal
    string defaults stay verbatim.

    Args:
        field_name: Name of the field
        field_type: Type annotation for the field
        field_info: Field metadata
        env_var_name: Environment variable name for error messages
        interpolate: The ``${VAR}`` interpolator the load resolves templates
            with (`dotenvmodel.loading.interpolate_value` in production).
        dotenv_layer: The merged dotfile layer for this load, or None
        read_environ: Whether the environment mapping backs interpolation
        environ: Mapping that stands in for ``os.environ``: an explicit
            single-field lookup mapping, or None for the process environment.
            Read for `${VAR}` references and layered under the dotfile values
            exactly as ``os.environ`` is.
        path_base_dir: The load's resolved ``env_dir``, forwarded to string
            coercion and to the typed ``Path`` finalization so a
            ``resolve_relative_to="env_dir"`` default anchors there too.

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
        # ChainMap gives the layer-over-environment lookup order without
        # copying the merged dotfile values, and the process environment is
        # already mutable. An explicit mapping may be read-only (such as
        # `types.MappingProxyType`), so only that mapping is copied to serve
        # as the fallback.
        if read_environ:
            env_base: MutableMapping[str, str] = os.environ if environ is None else dict(environ)
            base: Mapping[str, str] = (
                ChainMap(dotenv_layer.values, env_base) if dotenv_layer is not None else env_base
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
        value = interpolate(value, base)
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
        default_text = value
        if template is None or (field_info.sensitive and not _is_dsn_field(field_type)):
            value = _coerce_field_value(
                field_name,
                value,
                field_type,
                env_var_name,
                field_info,
                path_base_dir=path_base_dir,
            )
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
                value = coerce_value(
                    field_name,
                    value,
                    field_type,
                    env_var_name,
                    field_info,
                    base_dir=path_base_dir,
                )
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
        if value is None and not is_optional_type(field_type):
            # An empty string default (literal, factory-produced, or a
            # template that resolved to "") coerces to None, which a
            # non-Optional field must never load: None would violate the
            # declared type and silently bypass every constraint and validator
            # hook. Sensitive and template-backed fields keep their masking
            # policies (mask the value / report the template) and detach the
            # exception chain, matching the coercion-failure paths above.
            if _is_sensitive_field(field_info, field_type):
                reported_value, detached = _masked_report_value(default_text, field_type), True
            elif template is not None:
                reported_value, detached = template, True
            else:
                reported_value, detached = default_text, False
            error = TypeCoercionError(
                field_name=field_name,
                value=reported_value,
                field_type=field_type,
                env_var_name=env_var_name,
                error_msg="default coerced to None, which a non-Optional field cannot load",
            )
            if detached:
                _raise_without_context(error)
            raise error
    else:
        # Typed defaults never reach the string-coercion branch above. Apply
        # the same finalization to scalar Paths and Paths inside collections,
        # exactly once, rebuilding collection containers rather than mutating
        # the declared or factory-returned object.
        value = _finalize_typed_path_value(
            field_name,
            value,
            field_type,
            field_info,
            env_var_name,
            path_base_dir=path_base_dir,
        )
    return value, template


def _path_options_are_active(field_info: FieldInfo) -> bool:
    """True when a path option would finalize a value for this field.

    With every path option off (``resolve_path=False`` and none of the
    existence or kind checks set) a typed default needs no finalization at
    all, so its container is handed out untouched.
    """
    return (
        field_info.resolve_path
        or field_info.require_exists
        or field_info.require_file
        or field_info.require_dir
    )


def _finalize_default_paths(
    field_name: str,
    value: Any,
    field_type: TypeForm[Any],
    field_info: FieldInfo,
    env_var_name: str,
    *,
    sensitive: bool,
    base_dir: Path | None,
    locator: tuple[str, ...] = (),
) -> Any:
    """Finalize the typed ``Path`` leaves of a default or before-hook result.

    A literal, factory default, or typed hook result is author-supplied data,
    so the walk is lenient where coercion of external input is strict: a
    non-``Path`` leaf, a ``None``, or a value whose runtime shape does not
    match the declared container is passed through untouched instead of
    raising. Whenever an active path option applies to a ``Path``-containing
    annotation, every container on the way to a ``Path`` leaf is rebuilt, so
    finalizing an element never writes into ``FieldInfo.default`` or into an object a shared
    ``default_factory`` handed out. ``set`` and ``frozenset`` deduplicate the
    finalized targets, and ``dict`` entries finalize key then value, so a
    later entry replaces an earlier one whose key resolves to the same target.

    A leaf failure is re-reported with a value-free position locator
    (``list element at index 2 -> dict value at entry 0``) so the caller can
    find the offending value. A sensitive field masks the path and detaches
    the exception chain; a non-sensitive field keeps the underlying cause
    attached, and a non-sensitive filesystem error (``PermissionError`` in
    particular) propagates unchanged.

    Args:
        field_name: Name of the field (for the diagnostic)
        value: The typed value being finalized
        field_type: The field's declared type, aliases already expanded
        field_info: Field metadata carrying the path options
        env_var_name: Environment variable name for error messages
        sensitive: Whether the owning field must never report a path
        base_dir: The load's resolved ``env_dir``, forwarded to every leaf so
            ``resolve_relative_to="env_dir"`` anchors collection elements too
        locator: Position of *value* inside the root value, built up by recursion

    Returns:
        The finalized value. Containers on declared Path-bearing branches are
        rebuilt; non-Path subtrees and lenient mismatches may be shared.

    Raises:
        TypeCoercionError: If a ``Path`` leaf fails a path check.
        OSError: If a non-sensitive filesystem check cannot be evaluated.
    """
    if value is None or not _contains_path_resolved(field_type):
        return value
    unwrapped = unwrap_optional(field_type)
    if unwrapped is Path:
        if not isinstance(value, Path):
            return value
        try:
            return _finalize_path(
                field_name,
                value,
                unwrapped,
                field_info,
                env_var_name,
                sensitive=sensitive,
                base_dir=base_dir,
            )
        except TypeCoercionError as exc:
            location = " -> ".join(locator)
            located = TypeCoercionError(
                field_name=field_name,
                value=SENSITIVE_MASK if sensitive else value,
                error_msg=(
                    f"Failed to finalize Path value at {location}: {exc.error_msg}"
                    if location
                    else exc.error_msg
                ),
                field_type=unwrapped,
                env_var_name=env_var_name,
            )
            if sensitive:
                _raise_without_context(located)
            raise located from exc

    origin = get_origin(unwrapped)
    args = get_args(unwrapped)
    if origin is list:
        if not isinstance(value, list):
            return value
        element_type = args[0]
        return [
            _finalize_default_paths(
                field_name,
                item,
                element_type,
                field_info,
                env_var_name,
                sensitive=sensitive,
                base_dir=base_dir,
                locator=(*locator, f"list element at index {index}"),
            )
            for index, item in enumerate(value)
        ]
    if origin is set or origin is frozenset:
        if not isinstance(value, origin):
            return value
        element_type = args[0]
        # Set iteration order is hash order, so the locator names the slot's
        # kind instead of an index nobody could act on. The set itself also
        # deduplicates two elements that finalize to the same target.
        finalized = {
            _finalize_default_paths(
                field_name,
                item,
                element_type,
                field_info,
                env_var_name,
                sensitive=sensitive,
                base_dir=base_dir,
                locator=(*locator, f"{origin.__name__} element"),
            )
            for item in value
        }
        return finalized if origin is set else frozenset(finalized)
    if origin is tuple:
        if not isinstance(value, tuple):
            return value
        if args and args[-1] is Ellipsis:
            element_types: tuple[Any, ...] = (args[0],) * len(value)
        elif len(args) == len(value):
            element_types = args
        else:
            return value
        return tuple(
            _finalize_default_paths(
                field_name,
                item,
                element_type,
                field_info,
                env_var_name,
                sensitive=sensitive,
                base_dir=base_dir,
                locator=(*locator, f"tuple element at index {index}"),
            )
            for index, (item, element_type) in enumerate(zip(value, element_types, strict=True))
        )
    if origin is dict:
        if not isinstance(value, dict) or len(args) != 2:
            return value
        key_type, value_type = args
        finalized_default: dict[Any, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            finalized_key = _finalize_default_paths(
                field_name,
                key,
                key_type,
                field_info,
                env_var_name,
                sensitive=sensitive,
                base_dir=base_dir,
                locator=(*locator, f"dict key at entry {index}"),
            )
            finalized_default[finalized_key] = _finalize_default_paths(
                field_name,
                item,
                value_type,
                field_info,
                env_var_name,
                sensitive=sensitive,
                base_dir=base_dir,
                locator=(*locator, f"dict value at entry {index}"),
            )
        return finalized_default
    return value


def _finalize_typed_path_value(
    field_name: str,
    value: Any,
    field_type: TypeForm[Any],
    field_info: FieldInfo,
    env_var_name: str,
    *,
    path_base_dir: Path | None,
) -> Any:
    """Apply path options to an already-typed default or before-hook result.

    Scalar ``Path`` values use the shared finalizer directly. Collections use
    the lenient recursive walk, which leaves mismatched author/hook data alone
    and rebuilds only containers on a declared path to a ``Path`` leaf. With
    every path option off, collection identity is preserved.

    Args:
        field_name: Name of the field (for the diagnostic)
        value: The typed value being finalized
        field_type: The field's declared type
        field_info: Field metadata carrying the path options
        env_var_name: Environment variable name for error messages
        path_base_dir: The load's resolved ``env_dir``, used by
            ``resolve_relative_to="env_dir"``
    """
    if isinstance(value, Path) and unwrap_optional(field_type) is Path:
        return _finalize_path(
            field_name,
            value,
            field_type,
            field_info,
            env_var_name,
            base_dir=path_base_dir,
        )
    if _path_options_are_active(field_info) and _contains_path_resolved(field_type):
        return _finalize_default_paths(
            field_name,
            value,
            field_type,
            field_info,
            env_var_name,
            sensitive=_is_sensitive_field(field_info, field_type),
            base_dir=path_base_dir,
        )
    return value


def _process_field(
    instance: DotEnvConfig,
    field_name: str,
    field_type: type,
    field_info: FieldInfo,
    raw_value: str | None,
    env_var_name: str,
    *,
    interpolate: Callable[[str, Mapping[str, str]], str],
    raw_source: FieldSource,
    env_source: Mapping[str, str] | None = None,
    validate: bool = True,
    require_explicit: bool = False,
    dotenv_layer: DotenvLayer | None = None,
    override: bool = False,
    read_environ: bool,
    environ: Mapping[str, str] | None = None,
    section_policies: SectionPolicies,
    parent_section_chain: tuple[type[DotEnvConfig], ...],
    section_ancestors: tuple[type[DotEnvConfig], ...],
    nested_overrides: Mapping[str, object] | None = None,
    path_base_dir: Path | None,
) -> _ProcessedField:
    """
    Process a single field: handle missing values, coerce, and validate.

    Args:
        instance: The config instance whose fields are being resolved.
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
        environ: Mapping that stands in for ``os.environ``: the explicit
            mapping a single-field lookup was given, or None for the process
            environment. Only string-default templates read it here; nested
            sections never receive it, because a single-field lookup resolves
            a leaf of an already-selected section.
        section_policies: The policies resolved for the class being
            loaded. Supplies this field's own `strip` default — when
            `field_info.strip` is unset — and is forwarded as the parent
            policies of a nested `DotEnvConfig` section.
        parent_section_chain: Enclosing section classes (outermost first)
            above the current class, extended with `type(instance)` when
            loading a nested `DotEnvConfig` section so direct nested
            `reload()` can re-resolve ancestor policies.
        section_ancestors: Classes on the active nested-section path,
            including the current class. Used to reject a cyclic section
            declaration before recursively loading it.
        nested_overrides: The override mapping for a nested section's own
            fields, forwarded to its `_load_fields()` call. Ignored for a
            leaf field, whose overrides `_load_fields()` has already
            adopted before calling this method.
        path_base_dir: The load's resolved ``env_dir``, threaded to every
            coercion and typed-default finalization so a
            ``resolve_relative_to="env_dir"`` field anchors there, and
            forwarded unchanged to nested sections. None keeps the working
            directory as the anchor.

    Returns:
        The processed and validated value, plus the `FieldSource` that
        supplied it (`None` source for a nested section container).

    Raises:
        MissingFieldError: If required field is missing
        TypeCoercionError: If the value cannot be coerced to the field type,
            if a custom validator returns None for a non-optional field,
            if the field's declared type contains an alias that cannot
            be expanded, if it declares a ``Literal`` union no value can
            be loaded through, or if a deferred declaration violates one
            of the field's declaration guards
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
        sensitive = _is_sensitive_field(field_info, field_type)
        error = TypeCoercionError(
            field_name=field_name,
            value=_masked_report_value(raw_value, field_type) if sensitive else raw_value,
            error_msg=(_SENSITIVE_ALIAS_RESOLUTION_ERROR if field_info.sensitive else str(exc)),
            field_type=field_type,
            env_var_name=env_var_name,
        )
        if field_info.sensitive:
            _raise_without_context(error)
        raise error from exc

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

    # A deferred alias can resolve to a declaration no value could load
    # through; reject it before nested-section handling or missing-value /
    # default paths can bypass the guards.
    _reject_invalid_declaration(
        type(instance), field_name, field_type, raw_value, field_info, env_var_name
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
    # TestRequiredNestedConfigField for that pinned behavior.
    section = resolve_nested_section(field_type)
    if section is not None:
        section_cls, optional = section
        if section_cls in section_ancestors:
            _reject_cycle(section_ancestors, section_cls)

        def _load_section(
            *, empty: bool = False, existing: DotEnvConfig | None = None
        ) -> _ProcessedField:
            nested = section_cls() if existing is None else existing
            # Record this section's own override subtree and the enclosing
            # load's resolved parameters before _load_fields() runs, so direct
            # nested `reload()` replays them and nested `post_load()` observes
            # the same load state as the root.
            nested._load_overrides = (
                None if empty else record_overrides(section_cls, nested_overrides)
            )
            nested._load_params = instance._load_params
            _load_fields(
                nested,
                {} if empty else env_source,
                validate=validate,
                dotenv_layer=None if empty else dotenv_layer,
                override=override,
                read_environ=read_environ,
                # The root load already applied extra_policy across the whole
                # tree; a nested load must not scan, warn, or raise again.
                is_root=False,
                parent_policies=section_policies,
                parent_section_chain=(*parent_section_chain, type(instance)),
                section_ancestors=(*section_ancestors, type(nested)),
                overrides=None if empty else nested_overrides,
                inherited_sensitive=field_info.sensitive,
                path_base_dir=path_base_dir,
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
                    inherited_sensitive=field_info.sensitive,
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
            leaves = tuple(
                leaf_fields(
                    section_cls,
                    parent_policies=section_policies,
                    inherited_sensitive=field_info.sensitive,
                )
            )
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

        if (
            field_info.sensitive
            and field_info.default_factory is None
            and isinstance(field_info.default, section_cls)
        ):
            # Clone a literal sensitive section default directly into a
            # schema-only owned copy instead of letting `FieldInfo.get_default()`
            # run `smart_deepcopy()` on custom resource wrappers outside the
            # schema.
            value = _clone_sensitive_section_tree(field_info.default)
            if _is_unloaded_section_instance(value, section_cls):
                return _load_section(empty=True, existing=value)
            return _ProcessedField(value, None)

        value, _template = _resolve_default_value(
            field_name,
            field_type,
            field_info,
            env_var_name,
            dotenv_layer=dotenv_layer,
            read_environ=read_environ,
            environ=environ,
            interpolate=interpolate,
            path_base_dir=path_base_dir,
        )
        if _is_unloaded_section_instance(value, section_cls):
            # An empty in-memory load populates a bare section from its own
            # defaults without letting the blank external values that kept the
            # section inactive overwrite them. On a sensitive mount, bare class
            # factories (`default_factory=Section` or a subclass) hydrate the
            # fresh instance directly; any other `default=` literal (handled
            # above) or custom `default_factory=` callable produces a
            # schema-only owned copy first.
            if not field_info.sensitive or (
                isinstance(field_info.default_factory, type)
                and issubclass(field_info.default_factory, section_cls)
            ):
                return _load_section(empty=True, existing=value)
            value = _clone_sensitive_section_tree(value)
            return _load_section(empty=True, existing=value)
        if field_info.sensitive and isinstance(value, section_cls):
            # A custom `default_factory` may hand back an instance this mount
            # does not own (a module-level singleton, or one a public sibling
            # mounts too). Mark sensitivity on a schema-only owned copy so the
            # shared instance and every other holder keep their own visibility
            # and resource ownership.
            value = _clone_sensitive_section_tree(value)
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
            environ=environ,
            interpolate=interpolate,
            path_base_dir=path_base_dir,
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
                hook.resolve(instance),
                env_var_name,
                rewrap_result=False,
            )

        if isinstance(raw_value, str):
            strip_mode = field_info.strip
            if strip_mode is None:
                strip_mode = section_policies.strip_strings
            union = declared_disjoint_union(field_type)
            if union is not None:
                # A union's two arms accept different spellings, so strip is
                # decided per value rather than per field; see
                # `_strip_external_value`.
                raw_value = _strip_external_value(
                    raw_value,
                    union,
                    strip_mode,
                    case_sensitive=field_info.case_sensitive,
                )
            elif (
                # Strip string-like raw values before coercion. This is value
                # processing, not validation — it runs regardless of the
                # validate flag, so min_length etc. see the final string.
                # `is_strip_applicable_type` also covers a calendar `date`,
                # which is not string-like: only that temporal field takes
                # declared stripping. A value the declaration names verbatim is
                # that member, so stripping never rewrites it.
                is_strip_applicable_type(field_type)
                and not matches_declared_member(field_type, raw_value)
            ):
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
            # A declared whitespace member stays verbatim: it is a value the
            # author asked for, not a blank.
            if (
                is_non_string_scalar_type(field_type)
                and raw_value
                and not raw_value.strip()
                and not matches_declared_member(field_type, raw_value)
            ):
                raw_value = ""

            # An empty external value means "unset" (None) for a bool
            # field, but _coerce_bool maps "" to False. Take the unset path
            # here instead of changing _coerce_bool, which also serves empty
            # items inside list[bool] and direct coerce_value() callers.
            # A union with a bool arm follows it, unless it declares "" as a
            # member; an optional union keeps its own blank-value contract.
            if (
                raw_value == ""
                and is_bool_scalar_type(field_type)
                and not is_optional_type(field_type)
                and not matches_declared_member(field_type, "")
            ):
                value = None
            else:
                try:
                    value = _coerce_field_value(
                        field_name,
                        raw_value,
                        field_type,
                        env_var_name,
                        field_info,
                        path_base_dir=path_base_dir,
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
            value = _finalize_typed_path_value(
                field_name,
                value,
                field_type,
                field_info,
                env_var_name,
                path_base_dir=path_base_dir,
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
            logger.debug(f"{env_var_name}: empty value in winning layer, using the field default")
            source = "default"
            value, template = _resolve_default_value(
                field_name,
                field_type,
                field_info,
                env_var_name,
                dotenv_layer=dotenv_layer,
                read_environ=read_environ,
                environ=environ,
                interpolate=interpolate,
                path_base_dir=path_base_dir,
            )

    value = _validate_and_apply_hooks(
        instance,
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
    instance: DotEnvConfig,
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
    path_base_dir: Path | None,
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
        instance: The config instance the overridden field belongs to.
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
        path_base_dir: The load's resolved ``env_dir``, used by
            ``resolve_relative_to="env_dir"`` on a typed ``Path`` override.

    Returns:
        The adopted value and the provenance it records.

    Raises:
        TypeCoercionError: If a typed value does not match the declared type, or
            the declaration itself is not loadable (`_reject_invalid_declaration`).
        ConstraintViolationError: If a built-in constraint or hook fails.
    """
    if type(value) is str:
        return instance._process_field(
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
            parent_section_chain=instance._parent_section_chain,
            section_ancestors=(*instance._parent_section_chain, type(instance)),
            path_base_dir=path_base_dir,
        )
    # A typed override never reaches the raw-string pipeline, so the
    # declaration checks that own a field's load must run here too: an
    # unloadable union grammar or a deferred declaration would otherwise be
    # adopted without ever being judged.
    _reject_invalid_declaration(
        type(instance), field_name, field_type, None, field_info, env_var_name
    )
    adopted = _adopt_override_value(
        field_name,
        value,
        field_type,
        field_info,
        env_var_name,
        base_dir=path_base_dir,
    )
    adopted = _validate_and_apply_hooks(
        instance, field_name, adopted, field_type, field_info, env_var_name, validate=validate
    )
    return _ProcessedField(adopted, "override")


def _check_deactivated_section_declarations(
    section_cls: type[DotEnvConfig],
    *,
    parent_policies: SectionPolicies,
    inherited_sensitive: bool = False,
    _seen: set[tuple[type[DotEnvConfig], bool]] | None = None,
) -> None:
    """Check declarations hidden by an explicitly deactivated optional section.

    Clearing a section needs no leaf values, but it must not hide a deferred
    declaration that the ordinary inactive-section path rejects. Each field
    expands its own aliases independently so one still-unresolvable annotation
    skips only itself rather than aborting sibling or nested checks. The visited
    set is keyed by section class and sensitivity, so a class mounted twice is
    judged once per visibility, keeping the walk finite through a cycle.
    """
    state = (section_cls, inherited_sensitive)
    seen = {state} if _seen is None else _seen
    policies = resolve_section_policies(section_cls, parent_policies)
    prefix = section_cls.env_prefix
    for field_name, (field_type, field_info) in section_cls._fields.items():
        try:
            resolved_type = resolve_type_aliases(field_type)
        except TypeAliasResolutionError:
            continue
        resolved_info = field_info.with_class_defaults(
            url_unquote=policies.url_unquote_secrets,
            interpolate=policies.interpolate_values,
            allow_non_finite=policies.allow_non_finite,
            inherited_sensitive=inherited_sensitive,
        )
        env_var_name = get_field_env_var_names(field_name, resolved_info, prefix)[0]
        _reject_invalid_declaration(
            section_cls,
            field_name,
            resolved_type,
            None,
            resolved_info,
            env_var_name,
        )
        section = resolve_nested_section(resolved_type)
        if section is not None:
            section_state = (section[0], resolved_info.sensitive)
            if section_state not in seen:
                seen.add(section_state)
                _check_deactivated_section_declarations(
                    section[0],
                    parent_policies=policies,
                    inherited_sensitive=resolved_info.sensitive,
                    _seen=seen,
                )


def _process_overridden_field(
    instance: DotEnvConfig,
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
    parent_section_chain: tuple[type[DotEnvConfig], ...],
    section_ancestors: tuple[type[DotEnvConfig], ...],
    path_base_dir: Path | None,
) -> _ProcessedField:
    """Process one field whose value a layered load override supplies.

    Args:
        instance: The config instance the overridden field belongs to.
        field_name: Name of the field the override supplies.
        field_type: The field's declared type annotation.
        field_info: Field metadata, with the section's policies resolved.
        override_value: The caller's override value for this field.
        env_var_name: Environment variable name for error messages.
        env_source: The enclosing load's dict source, if any.
        validate: Whether built-in constraints run.
        dotenv_layer: The load's merged dotfile layer, if any.
        override: The enclosing load's override policy.
        read_environ: Whether the process environment backs template defaults.
        section_policies: The policies resolved for the owning section.
        parent_section_chain: Enclosing section classes, outermost first.
        section_ancestors: Classes on the active nested-section path.
        path_base_dir: The load's resolved ``env_dir``, used by
            ``resolve_relative_to="env_dir"``.

    Returns:
        The processed value and the provenance it records.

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
            resolved_field_type = resolve_type_aliases(field_type)
            _reject_invalid_declaration(
                type(instance), field_name, resolved_field_type, None, field_info, env_var_name
            )
            _check_deactivated_section_declarations(
                section[0],
                parent_policies=section_policies,
                inherited_sensitive=field_info.sensitive,
            )
            return _ProcessedField(None, None)
        # The value is a mapping: load()/reload() validate the whole tree
        # before any dotfile is read (`validated_overrides()`), and a
        # reload replay comes from a snapshot of that validated tree.
        nested_overrides = cast("Mapping[str, object]", override_value)
        return instance._process_field(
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
            path_base_dir=path_base_dir,
        )
    return _process_override(
        instance,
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
        path_base_dir=path_base_dir,
    )


def _propagate_loaded_section_sensitivity(
    instance: DotEnvConfig,
    *,
    inherited_sensitive: bool,
    _seen: set[tuple[int, bool]] | None = None,
) -> None:
    """Reapply mount provenance after hooks replace or graft nested sections.

    ``post_load()`` may replace a section with an independently loaded instance.
    That instance carries its own mount's provenance, not the destination's, so
    the completed tree needs one monotonic pass before it becomes observable.
    Public intermediate sections must be walked too: a root hook can replace a
    sensitive mount below them. Visits are keyed by effective sensitivity as
    well as identity so a shared instance first seen publicly is revisited when
    a sensitive mount reaches it later.
    """
    seen = set() if _seen is None else _seen
    effective_sensitive = inherited_sensitive or instance._inherited_sensitive
    state = (id(instance), effective_sensitive)
    if state in seen:
        return
    seen.add(state)
    instance._inherited_sensitive = effective_sensitive
    for field_name, (field_type, field_info) in type(instance)._fields.items():
        section = resolve_nested_section(field_type)
        if section is None:
            continue
        child = _bound_field_value(instance, field_name)
        if not isinstance(child, section[0]):
            continue
        _propagate_loaded_section_sensitivity(
            child,
            inherited_sensitive=effective_sensitive or field_info.sensitive,
            _seen=seen,
        )


def _load_fields(
    instance: DotEnvConfig,
    env_source: Mapping[str, str] | None,
    *,
    validate: bool = True,
    dotenv_layer: DotenvLayer | None = None,
    override: bool = False,
    read_environ: bool,
    is_root: bool,
    root_schema: ConfigEnvSchema | None = None,
    parent_policies: SectionPolicies | None = None,
    parent_section_chain: tuple[type[DotEnvConfig], ...] = (),
    section_ancestors: tuple[type[DotEnvConfig], ...] | None = None,
    overrides: Mapping[str, object] | None = None,
    inherited_sensitive: bool = False,
    path_base_dir: Path | None,
) -> None:
    """Process all fields from the given source, setting attributes on *instance*.

    Args:
        instance: The config instance to populate.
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
        inherited_sensitive: Whether the mount that loads this section is
            declared `sensitive=True`. Recorded on the instance and resolved
            into every field, so nested loads, leaf error masking, and direct
            operations on the section all inherit it monotonically.
        path_base_dir: The load's resolved ``env_dir``, threaded to every
            field so ``resolve_relative_to="env_dir"`` anchors relative
            ``Path`` values there. None keeps the working directory as the
            anchor, which is the documented `load_from_dict()` behaviour.

    Raises:
        ValidationError: If any field fails validation. Collects all errors
            and raises them together.
    """
    cls = type(instance)
    if section_ancestors is None:
        section_ancestors = (cls,)
    prefix = cls.env_prefix
    policies = resolve_section_policies(cls, parent_policies)
    instance._parent_section_chain = parent_section_chain
    instance._inherited_sensitive = inherited_sensitive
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
            inherited_sensitive=inherited_sensitive,
        )
        env_var_names = get_field_env_var_names(field_name, resolved_info, prefix)

        try:
            # The env var name that supplied this field, when one did: the
            # matched alias for an external source, None for an override.
            # No default path keeps it, and every default path records
            # `"default"` as the source instead.
            matched_env_var: str | None = None
            if overrides is not None and field_name in overrides:
                processed = _process_overridden_field(
                    instance,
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
                    path_base_dir=path_base_dir,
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
                processed = instance._process_field(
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
                    path_base_dir=path_base_dir,
                )
            setattr(instance, field_name, processed.value)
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
                    matched_env_var if processed.source in ("environ", "dotenv", "dict") else None
                )

    _raise_collected(errors)
    # Commit load state before post_load() runs so a hook sees the current
    # load's provenance. Assigning freshly built dicts (never mutating one)
    # keeps a reload staging clone's failure from touching the live
    # instance, whose maps the shallow clone may still share.
    instance._field_sources = field_sources
    instance._field_env_vars = field_env_vars
    instance._read_environ = read_environ
    instance._loaded = True
    _raise_collected(instance.post_load())
    _propagate_loaded_section_sensitivity(instance, inherited_sensitive=inherited_sensitive)


def _resolve_nested_override_target(
    parent: DotEnvConfig,
    field_name: str,
    child_cls: type[DotEnvConfig],
    *,
    optional: bool,
    section_path: str,
    expected_children: Mapping[tuple[int, str], DotEnvConfig] | None = None,
) -> DotEnvConfig | None:
    """Resolve a nested override target, or return ``None`` for optional activation.

    Shared by the structural preflight and the override walk, so deleted,
    replaced, unloaded, or hook-mutated sections are reported consistently at
    every depth.

    Args:
        parent: The section instance the overridden field belongs to.
        field_name: The nested-section field the override targets.
        child_cls: The section class the field's annotation names.
        optional: Whether the field's annotation permits ``None``.
        section_path: Dotted field path to *field_name* from the root.
        expected_children: Pre-hook ``(id(parent), field_name) -> child_clone``
            bindings captured right after staging clones were built, or
            ``None`` during preflight before cloning.

    Returns:
        The loaded nested section to recurse into, or ``None`` when
        *field_name* names an inactive optional section that should be
        activated fresh.

    Raises:
        ValueError: If the value is not a loaded *child_cls* instance, or if
            *expected_children* is supplied and the binding no longer refers
            to the pre-hook staged clone. Messages name types only, never
            contents, so a replaced sensitive value stays masked.
    """
    child = _bound_field_value(parent, field_name)
    if (
        optional
        and child is None
        and field_name in vars(parent)
        and (expected_children is None or expected_children.get((id(parent), field_name)) is None)
    ):
        # An explicit None binding on an initially inactive optional section
        # activates a fresh instance. A deleted binding or an active section
        # overwritten with None by a hook falls through to the structural error.
        return None
    if not isinstance(child, child_cls):
        raise ValueError(
            f"cannot apply overrides to nested section {section_path!r} on "
            f"{type(parent).__name__}: expected a loaded {child_cls.__name__} instance, "
            f"got {type(child).__name__}"
        )
    if not child._loaded:
        raise ValueError(
            f"cannot apply overrides to nested section {section_path!r} on "
            f"{type(parent).__name__}: section is not loaded"
        )
    if expected_children is not None and child is not expected_children.get(
        (id(parent), field_name)
    ):
        raise ValueError(
            f"cannot apply overrides to nested section {section_path!r} on "
            f"{type(parent).__name__}: section was replaced while applying overrides"
        )
    return child


def _validate_override_targets(
    instance: DotEnvConfig,
    overrides: Mapping[str, object],
    *,
    _path_prefix: str = "",
) -> None:
    """Reject overrides that target a nested section *instance* cannot accept.

    The structural half of `with_overrides()`'s preflight, run before the copy is
    cloned or any override is coerced. A `post_load()` hook may have deleted a
    section, replaced it with another value, or left a bare instance unloaded;
    reporting that in the middle of the walk would make the failure depend on
    which leaves happened to be adopted first. The caller rejects an invalid
    tree shape with `validated_overrides()` before this runs, and target
    checks skip the two transitions that have no existing section to inspect:
    activating an inactive optional section from `None` and deactivating one
    with `None`.

    Args:
        instance: The loaded instance the overrides will be applied to.
        overrides: Field name to override value for this section.
        _path_prefix: Dotted field path prefix leading to this section, for
            actionable errors on a nested target.

    Raises:
        ValueError: If a targeted nested section was deleted, replaced with a
            non-section object, or is unloaded.
    """
    cls = type(instance)
    _leaf_keys, nested = partition_override_mapping(cls, overrides)
    for key, child_overrides in nested.items():
        section = resolve_nested_section(cls._fields[key][0])
        if section is None:  # pragma: no cover - invariant guaranteed by partitioning
            continue
        child_cls, optional = section
        if child_overrides is None:
            # Partitioning permits None only for an optional nested section.
            continue
        section_path = f"{_path_prefix}{key}"
        loaded_child = _resolve_nested_override_target(
            instance,
            key,
            child_cls,
            optional=optional,
            section_path=section_path,
        )
        if loaded_child is None:
            continue
        _validate_override_targets(loaded_child, child_overrides, _path_prefix=f"{section_path}.")


def _apply_overrides(
    instance: DotEnvConfig,
    overrides: Mapping[str, object],
    *,
    validate: bool,
    read_environ: bool,
    parent_policies: SectionPolicies | None,
    errors: list[ValidationError],
    expected_children: Mapping[tuple[int, str], DotEnvConfig],
    is_root: bool = False,
    inherited_sensitive: bool = False,
    path_base_dir: Path | None,
    _path_prefix: str = "",
) -> bool:
    """Apply one section's override mapping, recursively, collecting failures.

    Leaf overrides are adopted and stored on *instance* first, then the
    section's own provenance maps are replaced (never mutated in place) and
    `_loaded` is set, so every hook this method runs afterwards, including
    the section's own `post_load()`, observes the updated state. Nested
    sections are walked after the parent's leaves, and each section runs its
    `post_load()` once its own subtree is complete, so a bottom-up order falls
    out of the walk. Each changed section also records its own merged override
    subtree so direct nested `reload()` replays it.

    A leaf, optional-activation, or `post_load()` failure is appended to
    *errors* instead of being raised, so one call reports every override
    mistake together, exactly as `load()` builds its collection. A section runs
    its `post_load()` only when neither it nor its subtree reported a failure,
    so a cross-field check sees a section that loaded cleanly.

    Args:
        instance: The config instance whose override tree is applied.
        overrides: Field name to override value for this section.
        validate: Whether built-in constraints run.
        read_environ: Interpolation base policy for a blank-value default
            fallback, inherited from the source load.
        parent_policies: The enclosing section's resolved policies, or None.
        errors: The caller's shared failure list. Entries are appended in
            deterministic traversal order: leaves in mapping order, then each
            nested section depth first.
        expected_children: Pre-hook ``(id(parent), field_name) -> child_clone``
            bindings captured right after staging clones were built, enforced
            before recursing into any nested section.
        is_root: Whether *instance* is the section `with_overrides()` was called
            on. The root runs `post_load()` even when no override changed
            anything, which is what `with_overrides({})` guarantees; a nested
            section runs it only when its subtree changed.
        inherited_sensitive: Whether this section is mounted under a
            `sensitive=True` edge, either on the source config or on the
            instance being descended into. Overridden leaves resolve with the
            effective sensitivity, and a section activated or descended into
            keeps it monotonically.
        path_base_dir: The source load's resolved ``env_dir`` (None for a
            dict-loaded instance), threaded to every adopted leaf, to each
            activated optional section, and to the nested recursion so
            ``resolve_relative_to="env_dir"`` keeps its anchor.
        _path_prefix: Dotted field path prefix leading to this section, for
            actionable errors when a nested section attribute is missing or
            replaced.

    Returns:
        Whether any value in this section's subtree changed.

    Raises:
        ValueError: If a key names no field of this section, or if a
            targeted nested section attribute was deleted, replaced with a
            non-section object, replaced with a different section, or is
            unloaded.
        TypeError: If a nested section is overridden with a non-mapping.
    """
    cls = type(instance)
    fields = cls._fields
    leaf_keys, nested = partition_override_mapping(cls, overrides)

    policies = resolve_section_policies(cls, parent_policies)
    sources: dict[str, FieldSource] = dict(instance._field_sources or {})
    env_vars: dict[str, str | None] = dict(instance._field_env_vars or {})
    errors_before = len(errors)
    changed = False
    for key in leaf_keys:
        field_type, field_info = fields[key]
        # Resolve the tri-state fidelity options against this section's
        # policies, exactly as _load_fields() does per field.
        resolved_info = field_info.with_class_defaults(
            url_unquote=policies.url_unquote_secrets,
            interpolate=policies.interpolate_values,
            allow_non_finite=policies.allow_non_finite,
            inherited_sensitive=inherited_sensitive,
        )
        env_var_name = get_field_env_var_names(key, resolved_info, cls.env_prefix)[0]
        # dotenv_layer=None and override=False: this copy reads no files, so
        # a blank-string fallback resolves its default against the source
        # load's environ policy alone, never an unrelated cascade.
        try:
            processed = _process_override(
                instance,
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
                path_base_dir=path_base_dir,
            )
        except ValidationError as err:
            errors.append(err)
        except MultipleValidationErrors as err:
            errors.extend(err.errors)
        else:
            setattr(instance, key, processed.value)
            # Only a nested section container processes to a None source, and
            # those fields are handed to the recursion below. An override value
            # is caller-supplied, so it has no winning env-var name.
            sources[key] = cast("FieldSource", processed.source)
            env_vars[key] = None
            changed = True

    # Always install fresh provenance dicts on the clone so the source and
    # derived copy never share them, even on nested-only or no-op overrides.
    instance._field_sources = sources
    instance._field_env_vars = env_vars
    if changed:
        instance._loaded = True

    for key, child_overrides in nested.items():
        section = resolve_nested_section(fields[key][0])
        if section is None:  # pragma: no cover - invariant guaranteed by partitioning
            continue
        child_cls, optional = section
        edge_sensitive = inherited_sensitive or fields[key][1].sensitive
        if child_overrides is None:
            # Partitioning permits None only for an optional nested section.
            # This copy path does not go through `_process_overridden_field`,
            # so run the same declaration scan before clearing the section.
            try:
                _check_deactivated_section_declarations(
                    child_cls, parent_policies=policies, inherited_sensitive=edge_sensitive
                )
            except ValidationError as err:
                errors.append(err)
            except MultipleValidationErrors as err:
                errors.extend(err.errors)
            else:
                setattr(instance, key, None)
                changed = True
            continue
        section_path = f"{_path_prefix}{key}"
        loaded_child = _resolve_nested_override_target(
            instance,
            key,
            child_cls,
            optional=optional,
            section_path=section_path,
            expected_children=expected_children,
        )
        if loaded_child is None:
            # Activating an inactive optional section materialises a fresh
            # loaded instance from its inherited policies, defaults, and
            # supplied overrides, without touching the source config. Its
            # `post_load()` runs inside `_load_fields()`, so give it the
            # enclosing load's parameters first for the same reason a nested
            # section gets them.
            activated = child_cls()
            activated._load_overrides = record_overrides(child_cls, child_overrides)
            activated._load_params = instance._load_params
            try:
                _load_fields(
                    activated,
                    {},
                    validate=validate,
                    dotenv_layer=None,
                    override=False,
                    read_environ=read_environ,
                    is_root=False,
                    parent_policies=policies,
                    parent_section_chain=(*instance._parent_section_chain, cls),
                    section_ancestors=(*instance._parent_section_chain, cls, child_cls),
                    overrides=child_overrides,
                    inherited_sensitive=edge_sensitive,
                    path_base_dir=path_base_dir,
                )
            except ValidationError as err:
                errors.append(err)
            except MultipleValidationErrors as err:
                errors.extend(err.errors)
            else:
                setattr(instance, key, activated)
                changed = True
            continue
        # A grafted section may already carry the sensitivity of the mount it
        # was extracted from, so the two combine monotonically; the clone is
        # already this call's own copy.
        child_sensitive = edge_sensitive or loaded_child._inherited_sensitive
        loaded_child._inherited_sensitive = child_sensitive
        if _apply_overrides(
            loaded_child,
            child_overrides,
            validate=validate,
            read_environ=read_environ,
            parent_policies=policies,
            errors=errors,
            expected_children=expected_children,
            inherited_sensitive=child_sensitive,
            path_base_dir=path_base_dir,
            _path_prefix=f"{section_path}.",
        ):
            changed = True

    if changed:
        # An applied leaf (or a section containing one) always makes
        # `overrides` non-empty. Merge over the source's snapshot by field
        # so a container-typed leaf replaces its recorded value while a
        # nested section layers its own leaves.
        recorded = instance._load_overrides
        instance._load_overrides = _RecordedOverrides(
            cls,
            merge_recorded_overrides(
                cls,
                recorded.values() if recorded is not None else {},
                overrides,
            ),
        )

    if (changed or is_root) and len(errors) == errors_before:
        # This section's subtree is complete, so its hook runs before its
        # parent's. A failure here or anywhere below skips it, and propagates
        # the skip to every ancestor: the aggregate is raised at the boundary
        # anyway, so cross-field checks never run on a partly failed change.
        try:
            hook_errors = instance.post_load()
        except ValidationError as err:
            errors.append(err)
        except MultipleValidationErrors as err:
            errors.extend(err.errors)
        else:
            if hook_errors:
                errors.extend(hook_errors)
            else:
                _propagate_loaded_section_sensitivity(
                    instance, inherited_sensitive=inherited_sensitive
                )

    return changed
