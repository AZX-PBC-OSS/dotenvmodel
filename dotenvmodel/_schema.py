"""Configuration tree schema walking shared by describe, introspection, and extra_policy.

`describe()`, the public `DotEnvConfig.iter_fields()` / `env_var_names()` /
`env_prefixes()` introspection methods, and `extra_policy` all need to flatten
a `DotEnvConfig` tree into the leaf fields `load()` actually reads. A nested
`DotEnvConfig` field is not an environment variable itself — its own fields are —
so this module owns the single recursive tree walk, the single nested-section
predicate (`is_nested_config_type`), and the single resolution of the
class-level processing policies a section's fields are loaded with
(`SectionPolicies`).

The walk mirrors runtime loading: a nested section resolves through its own
`env_prefix` (never a composed parent prefix), each field's type aliases are
expanded so aliased nested sections are recognised, and each leaf is typed
exactly as the class's field map records it. Field annotations are resolved (or
rejected with a clear error) when the class is created, so a leaf's recorded
type is always a live runtime object, exactly as `load()` treats it.

The same walk's `ConfigEnvSchema` is what `filter_unknown_env_vars()` and
`validate_strict_policy_scope()` classify candidate keys against. Those two are
the single unknown-key engine and the single per-root scope predicate, so an
`extra_policy` load and any namespace inspection apply the same rules rather
than drifting apart. `merge_env_schemas()` unions several trees' schemas into
the one surface a multi-config namespace scan needs.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from typing_extensions import TypeIs

from dotenvmodel._typing import resolve_type_aliases
from dotenvmodel.exceptions import TypeAliasResolutionError
from dotenvmodel.fields import FieldInfo
from dotenvmodel.loading import get_field_env_var_names
from dotenvmodel.types import is_field_sensitive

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


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class FieldSpec:
    """One env-var-bearing field, flattened out of a configuration schema.

    Instances are yielded by `DotEnvConfig.iter_fields()` and describe the
    exact leaves `load()` reads: a nested `DotEnvConfig` field is not itself
    an environment variable, so its own leaves appear instead.

    Attributes:
        env_vars: Every env var name the field reads, in priority order,
            computed with the owning class's own `env_prefix` (aliases are
            absolute and never prefixed).
        field_path: Python attribute names from the described class down to
            the leaf field, outermost first.
        field_type: The field's declared type annotation, with type aliases
            expanded so it can be inspected directly.
        field_info: A snapshot of the field's metadata, with `url_unquote` and
            `interpolate` already resolved against the owning section's
            policies. Mutating it does not affect the class's declared schema.
        section_cls: The class that declares the field — the root class for a
            top-level leaf, or the nested section that owns it.
        strip_strings: The effective `strip_strings` policy of the owning
            section.
    """

    env_vars: tuple[str, ...]
    field_path: tuple[str, ...]
    field_type: Any
    field_info: FieldInfo
    section_cls: type[DotEnvConfig]
    strip_strings: bool

    @property
    def env_var(self) -> str:
        """The primary env var name — the first alias, or the prefixed field name."""
        return self.env_vars[0]

    @property
    def field_name(self) -> str:
        """The leaf's Python attribute name, without its enclosing path."""
        return self.field_path[-1]

    @property
    def dotted_name(self) -> str:
        """The leaf's dotted Python path from the described class."""
        return ".".join(self.field_path)

    @property
    def required(self) -> bool:
        """Whether the field has neither a default nor a default factory."""
        return self.field_info.required

    @property
    def has_default(self) -> bool:
        """Whether the field supplies a default or a default factory."""
        return self.field_info.has_default

    @property
    def sensitive(self) -> bool:
        """Whether the field is masked on display/docs and runtime error surfaces.

        True when the field is declared `sensitive=True` or its type holds a
        `SecretStr`/DSN value at any nesting depth. This describes the field's
        value and supported display, documentation, and runtime error surfaces;
        `repr(spec.field_info)` only masks based on the explicit
        `sensitive=True` flag because `FieldInfo` carries no declared type.
        """
        return is_field_sensitive(sensitive=self.field_info.sensitive, field_type=self.field_type)

    @property
    def metadata(self) -> Mapping[str, Any]:
        """The field's read-only user metadata, exactly as declared."""
        return self.field_info.metadata

    def __repr__(self) -> str:
        # Deliberately omits field_info, metadata, defaults, and field_type so
        # a literal default on a SecretStr/DSN field, sensitive Literal members,
        # or caller-supplied metadata can never leak through repr(spec).
        return (
            f"FieldSpec(field_path={self.field_path!r}, "
            f"env_var={self.env_var!r}, "
            f"section_cls={self.section_cls.__name__}, "
            f"required={self.required!r}, "
            f"sensitive={self.sensitive!r})"
        )


@dataclass(frozen=True)
class ConfigEnvSchema:
    """The environment-variable surface of one config tree.

    `merge_env_schemas()` produces the same shape for several trees at once,
    so a multi-config scan classifies candidates against their combined
    surface.

    Attributes:
        env_names: Every environment-variable name a leaf field in the tree
            resolves, including every absolute alias, plus the root class's
            selector variable.
        dict_field_names: Every leaf's Python field name, which
            `load_from_dict()` accepts as a fallback to its env-var names.
        prefixes: The distinct non-empty `env_prefix` values in the tree,
            sorted. Candidate keys are in scope when they start with one of
            them; an empty tuple means the tree declares no prefix anywhere,
            so every key of a config-owned source is in scope.
        ignored_vars: The exact, full environment-variable names every
            visited config class in the tree allowlists through
            `extra_ignored_vars`. They are recognised inputs even though no
            field reads them.
        ignored_prefixes: The distinct `extra_ignored_prefixes` values every
            visited config class in the tree allowlists, sorted. A candidate
            starting with one of them is a recognised input even though no
            field reads it; matching is literal and case-sensitive. These are
            exemptions only — they never join `prefixes`, so they cannot
            supply the prefix scope a strict `extra_policy` requires.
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
    ignored_prefixes: tuple[str, ...]
    unprefixed_field_names: tuple[str, ...]


def merge_env_schemas(schemas: Sequence[ConfigEnvSchema]) -> ConfigEnvSchema:
    """Union several trees' schemas into the surface a joint namespace scan uses.

    An application that composes sibling config classes over one `.env` fetch
    or one process environment needs the union of what all of them recognise:
    a variable read by any sibling is known, so only a key no sibling reads is
    unknown.

    Scope is merged conservatively. If **any** input tree declares no
    `env_prefix` anywhere, the merged schema has no scope either (`prefixes` is
    empty), which puts every candidate in scope: a prefixed sibling must never
    narrow the scan and hide the unprefixed sibling's unknown keys. Only when
    every input tree brings a prefix does the merged scope become the sorted
    union of them.

    Args:
        schemas: The trees' schemas, in any order. An empty sequence merges to
            an empty schema rather than raising.

    Returns:
        One `ConfigEnvSchema` holding the union of every name, distinction, and
        exemption. `prefixes` is `()` when any input is unscoped.
    """
    env_names: set[str] = set()
    dict_field_names: set[str] = set()
    prefixes: set[str] = set()
    ignored_vars: set[str] = set()
    ignored_prefixes: set[str] = set()
    unprefixed_field_names: set[str] = set()
    unscoped = False

    for schema in schemas:
        env_names.update(schema.env_names)
        dict_field_names.update(schema.dict_field_names)
        ignored_vars.update(schema.ignored_vars)
        ignored_prefixes.update(schema.ignored_prefixes)
        unprefixed_field_names.update(schema.unprefixed_field_names)
        prefixes.update(schema.prefixes)
        # A tree with no prefix anywhere has no boundary of its own, so a
        # merged scan cannot use its siblings' prefixes to hide its keys.
        if not schema.prefixes:
            unscoped = True

    return ConfigEnvSchema(
        env_names=frozenset(env_names),
        dict_field_names=frozenset(dict_field_names),
        prefixes=() if unscoped else tuple(sorted(prefixes)),
        ignored_vars=frozenset(ignored_vars),
        ignored_prefixes=tuple(sorted(ignored_prefixes)),
        unprefixed_field_names=tuple(sorted(unprefixed_field_names)),
    )


def env_schema(config_cls: type[DotEnvConfig]) -> ConfigEnvSchema:
    """Walk a config tree and collect the environment variables it resolves.

    Shares `_walk` and `is_nested_config_type` with `leaf_fields()` and
    runtime loading, so unknown-key detection recognises the exact same tree
    and handles nested prefixes (and cyclic definitions) identically. The
    same walk accumulates each visited class's `extra_ignored_vars`, keeping
    the allowlist scoped to the tree that actually runs, and the dotted names
    of every leaf that would read an unprefixed variable, so a strict
    `extra_policy` on an empty-prefix root can reject exactly those leaves
    from the same pass. Each class's `extra_ignored_prefixes` joins the tree's
    exemptions alongside its `extra_ignored_vars` names.
    """
    names: set[str] = set()
    dict_field_names: set[str] = set()
    prefixes: set[str] = set()
    ignored_vars: set[str] = set()
    ignored_prefixes: set[str] = set()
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
        ignored_prefixes=ignored_prefixes,
        unprefixed_field_names=unprefixed_field_names,
    ):
        names.update(leaf.env_vars)
        dict_field_names.add(leaf.field_name)

    return ConfigEnvSchema(
        env_names=frozenset(names),
        dict_field_names=frozenset(dict_field_names),
        prefixes=tuple(sorted(prefixes)),
        ignored_vars=frozenset(ignored_vars),
        ignored_prefixes=tuple(sorted(ignored_prefixes)),
        unprefixed_field_names=tuple(sorted(unprefixed_field_names)),
    )


def filter_unknown_env_vars(
    candidates: Iterable[str],
    schema: ConfigEnvSchema,
    *,
    extra_ignored_vars: Iterable[str] = (),
    extra_ignored_prefixes: Iterable[str] = (),
) -> list[str]:
    """Return the candidate keys no field in *schema*'s tree recognises, sorted.

    The single unknown-key filter. A candidate survives when it is inside the
    tree's prefix scope and is neither a variable some leaf reads nor a name or
    prefix the tree exempts. Scope is the union of the tree's non-empty
    `env_prefix` values; a tree with none has no scope to filter by, so every
    candidate is in scope (callers operating on the shared, unbounded process
    environment gate that case with `validate_strict_policy_scope()`).

    Exemptions match literally and case-sensitively: a name is recognised by
    exact equality, a prefix by `str.startswith`, with no case folding,
    stripping, or globbing. The *extra* arguments add exemptions from the
    caller on top of the tree's own declarations — they never widen the scope
    prefixes, so they cannot make a strict `extra_policy` look scoped, and
    they cannot exempt a key from being read by the field that owns it.

    Keys only: no value is ever read, so a secret sitting in an unknown
    variable cannot reach a log line or an exception.

    Args:
        candidates: The keys to classify, in any order and possibly with
            duplicates.
        schema: The tree's `ConfigEnvSchema`, already walked.
        extra_ignored_vars: Additional exact names to recognise, on top of the
            tree's `ignored_vars`.
        extra_ignored_prefixes: Additional prefixes to recognise, on top of the
            tree's `ignored_prefixes`.

    Returns:
        The unknown keys, sorted for a deterministic report.
    """
    scope = schema.prefixes
    recognized = schema.env_names | schema.ignored_vars | frozenset(extra_ignored_vars)
    exempt_prefixes = tuple(sorted({*schema.ignored_prefixes, *extra_ignored_prefixes}))
    return sorted(
        name
        for name in set(candidates)
        if (not scope or name.startswith(scope))
        and name not in recognized
        and not name.startswith(exempt_prefixes)
    )


def validate_strict_policy_scope(
    cls: type[DotEnvConfig],
    schema: ConfigEnvSchema,
    *,
    subject: str,
) -> None:
    """Reject a tree whose namespace check has no prefix scope to bound it.

    Checking a tree's namespace only means something against a bounded scope:
    the process environment is a shared, unbounded namespace, so without a
    prefix every unrelated variable would be reported as unknown. The scope
    may come from the root class's own `env_prefix`, or from the nested
    sections that hold its leaves: an empty-prefix container is valid when at
    least one nested section declares an `env_prefix` and no leaf anywhere in
    the tree would read an unprefixed variable (every leaf sits under a
    prefixed section or declares a non-empty alias).

    Callers decide *whether* the check applies — a dotfile-only load and a
    dict load have caller-bounded candidates — and pass *subject* to say why
    the scope is required in their own terms, so one predicate serves both a
    strict `extra_policy` load and a namespace inspection without either
    misreporting the other's reason.

    Args:
        cls: The root config class whose tree is being loaded or inspected.
        schema: The tree's `ConfigEnvSchema`, already walked.
        subject: The predicate clause that follows the class name, explaining
            why the tree needs scope — for example
            `"sets extra_policy='forbid'"`.

    Raises:
        ValueError: If *cls* has no `env_prefix` and the tree declares either
            no `env_prefix` at all, or an unprefixed, unaliased leaf field.
    """
    if cls.env_prefix:
        return
    if not schema.prefixes:
        raise ValueError(
            f"{cls.__name__} {subject} but has no env_prefix. Unknown-key handling "
            "needs a non-empty env_prefix somewhere in the config tree whenever "
            f"read_environ=True: set it on {cls.__name__} itself (for example "
            "env_prefix='APP_') or on the nested config sections that hold its "
            "fields; only caller-bounded candidates (a dict load, or "
            "read_environ=False) can be checked without one."
        )
    if schema.unprefixed_field_names:
        unprefixed = ", ".join(schema.unprefixed_field_names)
        raise ValueError(
            f"{cls.__name__} {subject} with an empty env_prefix and read_environ=True, "
            "but these fields would read unprefixed environment variables, so there is "
            f"no prefix scope for them: {unprefixed}. Give each one an explicit alias, "
            "move them into a nested config section with its own env_prefix, or set a "
            "root env_prefix."
        )


def leaf_fields(
    config_cls: type[DotEnvConfig],
    *,
    recursive: bool = True,
    include_nested_sections: bool = True,
) -> Iterator[FieldSpec]:
    """Yield the leaf fields of *config_cls* in declaration order.

    With *recursive* false, a nested config field is yielded as one opaque
    leaf when *include_nested_sections* is true — the shallow, pre-recursion
    describe behaviour — and skipped when false, so schema introspection never
    reports a section class as if it were an env var. With *recursive* true,
    nested sections are always descended into and only their leaves are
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
    yield from _walk(
        config_cls,
        path=(),
        ancestors=(config_cls,),
        recursive=recursive,
        include_nested_sections=include_nested_sections,
    )


def is_nested_config_type(field_type: object) -> TypeIs[type[DotEnvConfig]]:
    """Return whether *field_type* is a plain nested `DotEnvConfig` section.

    The single nested-section predicate shared by the schema walk (describe /
    `.env.example` rendering), runtime loading (`_process_field`), and the
    override/clone walks. Type aliases are expanded first, so
    `type DbAlias = Database` names a section exactly like `Database` — the
    same expansion loading performs before it loads one. A Union such as
    `Optional[Nested]` is not a `type`, so it is not a section — callers treat
    it as a scalar leaf / coerced value instead. An annotation whose aliases
    cannot be expanded is reported as not-a-section here; that field's own load
    raises the alias error.
    """
    try:
        resolved = resolve_type_aliases(field_type)
    except TypeAliasResolutionError:
        return False
    # Function-local import: config.py imports this module at module scope,
    # so a module-level config import here would be circular.
    from dotenvmodel.config import DotEnvConfig

    return isinstance(resolved, type) and issubclass(resolved, DotEnvConfig)


def _walk(
    config_cls: type[DotEnvConfig],
    *,
    path: tuple[str, ...],
    ancestors: tuple[type[DotEnvConfig], ...],
    recursive: bool,
    include_nested_sections: bool = False,
    prefixes: set[str] | None = None,
    ignored_vars: set[str] | None = None,
    ignored_prefixes: set[str] | None = None,
    unprefixed_field_names: set[str] | None = None,
    parent_policies: SectionPolicies | None = None,
) -> Iterator[FieldSpec]:
    """Yield leaves, descending into nested config sections when recursing."""
    # Read the metaclass-assembled `_fields` registry directly — the same
    # source `_load_fields` reads — so describe output never emits rows that
    # runtime loading would ignore (e.g. a `get_fields()` override's extras).
    prefix = config_cls.env_prefix
    if prefixes is not None and prefix:
        prefixes.add(prefix)
    if ignored_vars is not None:
        ignored_vars.update(config_cls.extra_ignored_vars)
    if ignored_prefixes is not None:
        ignored_prefixes.update(config_cls.extra_ignored_prefixes)
    policies = resolve_section_policies(config_cls, parent_policies)
    for field_name, (field_type, field_info) in config_cls._fields.items():
        resolved_type = resolve_type_aliases(field_type)
        nested_section = is_nested_config_type(resolved_type)
        if nested_section and recursive:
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
                include_nested_sections=include_nested_sections,
                prefixes=prefixes,
                ignored_vars=ignored_vars,
                ignored_prefixes=ignored_prefixes,
                unprefixed_field_names=unprefixed_field_names,
                parent_policies=policies,
            )
            continue
        if nested_section and not include_nested_sections:
            continue
        dotted_name = ".".join((*path, field_name))
        # A field with no alias (including the legacy `alias=""`, which
        # normalizes to `()`) leaves it unprefixed.
        if unprefixed_field_names is not None and not prefix and not field_info.aliases:
            unprefixed_field_names.add(dotted_name)
        yield FieldSpec(
            env_vars=get_field_env_var_names(field_name, field_info, prefix),
            field_path=(*path, field_name),
            field_type=resolved_type,
            field_info=field_info.with_class_defaults(
                url_unquote=policies.url_unquote_secrets,
                interpolate=policies.interpolate_values,
                always_copy=True,
            ),
            section_cls=config_cls,
            strip_strings=policies.strip_strings,
        )
