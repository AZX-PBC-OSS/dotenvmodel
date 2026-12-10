"""Configuration tree schema walking shared by describe and extra_policy.

Both `describe()` and `extra_policy` need to flatten a `DotEnvConfig` tree
into the leaf fields `load()` actually reads. A nested `DotEnvConfig` field
is not an environment variable itself — its own fields are — so this module
owns the single recursive tree walk, the single nested-section predicate
(`is_nested_config_type`), and the single resolution of the class-level
processing policies a section's fields are loaded with (`SectionPolicies`).

The walk mirrors runtime loading: a nested section resolves through its own
`env_prefix` (never a composed parent prefix), each field's type aliases are
expanded so aliased nested sections are recognised, and each leaf is typed
exactly as the class's field map records it. Field annotations are resolved (or
rejected with a clear error) when the class is created, so a leaf's recorded
type is always a live runtime object, exactly as `load()` treats it.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from typing_extensions import TypeIs

from dotenvmodel._typing import resolve_type_aliases
from dotenvmodel.fields import FieldInfo
from dotenvmodel.loading import get_env_var_name

if TYPE_CHECKING:
    from dotenvmodel.config import DotEnvConfig


@dataclass(frozen=True, slots=True, kw_only=True)
class SectionPolicies:
    """The class-level value-processing policies in force for one section.

    Each nested `DotEnvConfig` section resolves these once, inheriting from
    its parent any setting it does not declare itself. Runtime loading and
    schema walking both consume this one value, so the two can never disagree
    about how a section's fields are processed.

    Attributes:
        strip_strings: Whether string-like fields default to whitespace
            stripping.
        url_unquote_secrets: Whether `SecretStr` values are URL-unquoted.
        interpolate_values: Whether `${VAR}` references are resolved in
            dotfile values and literal string defaults.
    """

    strip_strings: bool
    url_unquote_secrets: bool
    interpolate_values: bool


# The class-level settings a section's fields are processed with. Adding one
# means adding it to `SectionPolicies` and to the resolution below.
_POLICY_SETTINGS = ("strip_strings", "url_unquote_secrets", "interpolate_values")


def resolve_section_policies(
    config_cls: type[DotEnvConfig],
    parent_policies: SectionPolicies | None = None,
) -> SectionPolicies:
    """Resolve the policies that apply to *config_cls*'s own fields.

    A class loaded on its own (a root load, or a section's standalone load)
    uses the settings its normal attribute lookup finds. A nested section
    inherits each setting from *parent_policies* unless the section — or an
    intermediate base such as a shared mixin — declares that setting itself.

    Args:
        config_cls: The class whose fields are about to be loaded or walked.
        parent_policies: The enclosing section's resolved policies, or None
            when *config_cls* is the root of what is being loaded.

    Returns:
        The policies in force for *config_cls*'s own fields.
    """
    if parent_policies is None:
        return SectionPolicies(
            strip_strings=config_cls.strip_strings,
            url_unquote_secrets=config_cls.url_unquote_secrets,
            interpolate_values=config_cls.interpolate_values,
        )

    # Function-local import: config.py imports this module at module scope,
    # so a module-level config import here would be circular. DotEnvConfig's
    # own declarations are the base defaults every section already starts
    # from, so they are not an override of the parent's resolved value.
    from dotenvmodel.config import DotEnvConfig

    declared: dict[str, bool] = {}
    for base in config_cls.__mro__:
        if base is DotEnvConfig:
            break
        for setting in _POLICY_SETTINGS:
            if setting in base.__dict__ and setting not in declared:
                declared[setting] = base.__dict__[setting]

    return SectionPolicies(
        strip_strings=declared.get("strip_strings", parent_policies.strip_strings),
        url_unquote_secrets=declared.get(
            "url_unquote_secrets", parent_policies.url_unquote_secrets
        ),
        interpolate_values=declared.get("interpolate_values", parent_policies.interpolate_values),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class LeafField:
    """One env-var-bearing field, flattened out of a configuration schema.

    Attributes:
        field_name: Dotted path from the described class to the leaf
            (e.g. `"nested.port"`).
        field_type: The field's declared type annotation, with type aliases
            expanded so it can be inspected directly.
        field_info: The field's metadata.
        env_var: The env var name, computed with the owning class's own
            `env_prefix`.
        policies: The policies in force for the owning section, needed to
            render the field's effective strip, URL-unquoting, and
            interpolation modes.
    """

    field_name: str
    field_type: Any
    field_info: FieldInfo
    env_var: str
    policies: SectionPolicies


@dataclass(frozen=True)
class ConfigEnvSchema:
    """The environment-variable surface of one config tree.

    Attributes:
        env_names: Every environment-variable name a leaf field in the tree
            resolves, including absolute aliases, plus the root class's
            selector variable.
        dict_field_names: Every leaf's Python field name, which
            `load_from_dict()` accepts as a fallback to its env-var name.
        prefixes: The distinct non-empty `env_prefix` values in the tree,
            sorted. Candidate keys are in scope when they start with one of
            them; an empty tuple means the tree declares no prefix anywhere,
            so every key of a config-owned source is in scope.
        ignored_vars: The exact, full environment-variable names every
            visited config class in the tree allowlists through
            `extra_ignored_vars`. They are recognised inputs even though no
            field reads them.
        unprefixed_field_names: The dotted Python paths of every leaf that
            resolves an unprefixed environment variable — its owning class
            has an empty `env_prefix` and it declares no alias (an empty
            `alias=""` counts as no alias, exactly as `get_env_var_name`
            treats it) — sorted. These are the leaves a strict `extra_policy`
            on an empty-prefix root cannot scope, so the tree has none when
            every leaf belongs to a prefixed nested section or names itself
            with an alias.
    """

    env_names: frozenset[str]
    dict_field_names: frozenset[str]
    prefixes: tuple[str, ...]
    ignored_vars: frozenset[str]
    unprefixed_field_names: tuple[str, ...]


def env_schema(config_cls: type[DotEnvConfig]) -> ConfigEnvSchema:
    """Walk a config tree and collect the environment variables it resolves.

    Shares `_walk` and `is_nested_config_type` with `leaf_fields()` and
    runtime loading, so unknown-key detection recognises the exact same tree
    and handles nested prefixes (and cyclic definitions) identically. The
    same walk accumulates each visited class's `extra_ignored_vars`, keeping
    the allowlist scoped to the tree that actually runs, and the dotted names
    of every leaf that would read an unprefixed variable, so a strict
    `extra_policy` on an empty-prefix root can reject exactly those leaves
    from the same pass.
    """
    names: set[str] = set()
    dict_field_names: set[str] = set()
    prefixes: set[str] = set()
    ignored_vars: set[str] = set()
    unprefixed_field_names: set[str] = set()

    # Only the root selector is read for this load. A nested class's selector
    # is inert until that class is loaded directly, so it is not recognised
    # as load-control configuration in this tree.
    if config_cls.env_selector_var:
        names.add(config_cls.env_selector_var)

    for leaf in _walk(
        config_cls,
        path=(),
        ancestors=(config_cls,),
        recursive=True,
        prefixes=prefixes,
        ignored_vars=ignored_vars,
        unprefixed_field_names=unprefixed_field_names,
    ):
        names.add(leaf.env_var)
        dict_field_names.add(leaf.field_name.rsplit(".", 1)[-1])

    return ConfigEnvSchema(
        env_names=frozenset(names),
        dict_field_names=frozenset(dict_field_names),
        prefixes=tuple(sorted(prefixes)),
        ignored_vars=frozenset(ignored_vars),
        unprefixed_field_names=tuple(sorted(unprefixed_field_names)),
    )


def leaf_fields(
    config_cls: type[DotEnvConfig],
    *,
    recursive: bool = True,
) -> Iterator[LeafField]:
    """Yield the leaf fields of *config_cls* in declaration order.

    With *recursive* false, a nested config field is yielded as one opaque
    leaf — the shallow, pre-recursion describe behaviour. With *recursive*
    true, nested sections are descended into and only their leaves are
    yielded; the nested field itself is not a row.

    Nested classes are detected by the same shared predicate runtime loading
    uses (`is_nested_config_type`), so `Optional[Nested]` stays a scalar leaf
    here just as it does in `load()`.

    Raises:
        ValueError: If recursion reaches a class already on the current path
            (a true `A -> B -> A` cycle). Sibling reuse of the same section
            class is fine: the guard tracks the path being walked, not every
            class ever visited.
        TypeAliasResolutionError: If a field's declared type contains a type
            alias that cannot be expanded (the same failure coercion reports
            for that field at load time).
    """
    yield from _walk(config_cls, path=(), ancestors=(config_cls,), recursive=recursive)


def is_nested_config_type(field_type: object) -> TypeIs[type[DotEnvConfig]]:
    """Return whether *field_type* is a plain nested `DotEnvConfig` section.

    The single nested-section predicate shared by the schema walk (describe /
    `.env.example` rendering) and runtime loading (`_process_field`). A Union
    such as `Optional[Nested]` is not a `type`, so it is not a section —
    callers treat it as a scalar leaf / coerced value instead.
    """
    # Function-local import: config.py imports this module at module scope,
    # so a module-level config import here would be circular.
    from dotenvmodel.config import DotEnvConfig

    return isinstance(field_type, type) and issubclass(field_type, DotEnvConfig)


def _walk(
    config_cls: type[DotEnvConfig],
    *,
    path: tuple[str, ...],
    ancestors: tuple[type[DotEnvConfig], ...],
    recursive: bool,
    prefixes: set[str] | None = None,
    ignored_vars: set[str] | None = None,
    unprefixed_field_names: set[str] | None = None,
    parent_policies: SectionPolicies | None = None,
) -> Iterator[LeafField]:
    """Yield leaves, descending into nested config sections when recursing."""
    # Read the metaclass-assembled `_fields` registry directly — the same
    # source `_load_fields` reads — so describe output never emits rows that
    # runtime loading would ignore (e.g. a `get_fields()` override's extras).
    prefix = config_cls.env_prefix
    if prefixes is not None and prefix:
        prefixes.add(prefix)
    if ignored_vars is not None:
        ignored_vars.update(config_cls.extra_ignored_vars)
    policies = resolve_section_policies(config_cls, parent_policies)
    for field_name, (field_type, field_info) in config_cls._fields.items():
        resolved_type = resolve_type_aliases(field_type)
        if recursive and is_nested_config_type(resolved_type):
            if resolved_type in ancestors:
                chain = " -> ".join(cls.__name__ for cls in (*ancestors, resolved_type))
                raise ValueError(
                    f"cyclic nested configuration: {chain}; a DotEnvConfig class "
                    "cannot contain itself directly or indirectly"
                )
            yield from _walk(
                resolved_type,
                path=(*path, field_name),
                ancestors=(*ancestors, resolved_type),
                recursive=recursive,
                prefixes=prefixes,
                ignored_vars=ignored_vars,
                unprefixed_field_names=unprefixed_field_names,
                parent_policies=policies,
            )
            continue
        dotted_name = ".".join((*path, field_name))
        # Matches `get_env_var_name`'s truthiness: a falsy alias (including
        # `alias=""`) leaves the field unprefixed.
        if unprefixed_field_names is not None and not prefix and not field_info.alias:
            unprefixed_field_names.add(dotted_name)
        yield LeafField(
            field_name=dotted_name,
            field_type=resolved_type,
            field_info=field_info,
            env_var=get_env_var_name(field_name, field_info.alias, prefix),
            policies=policies,
        )
