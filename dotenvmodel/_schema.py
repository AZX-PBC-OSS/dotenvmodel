"""Configuration tree schema walking shared by describe, introspection, and extra_policy.

`describe()`, the public `DotEnvConfig.iter_fields()` / `env_var_names()` /
`env_prefixes()` introspection methods, and `extra_policy` all need to flatten
a `DotEnvConfig` tree into the leaf fields `load()` actually reads. A nested
`DotEnvConfig` field is not an environment variable itself — its own fields are —
so this module owns the single recursive tree walk, the single nested-section
predicate (`resolve_nested_section`), and the single resolution of the
class-level processing and validation policies a section's fields are loaded
with (`SectionPolicies`).

A nested section may be declared plain (`nested: Section`) or optional
(`nested: Section | None`). Both resolve through the same predicate, so the
walk, the unknown-key engine, and runtime loading always agree on which
fields are leaves and which are sections.

The walk mirrors runtime loading: a nested section resolves through its own
`env_prefix` (never a composed parent prefix), each field's type aliases are
expanded so aliased nested sections are recognised, and each leaf is typed
exactly as the class's field map records it. Field annotations are resolved (or
rejected with a clear error) when the class is created, so a leaf's recorded
type is always a live runtime object, exactly as `load()` treats it.
`iter_section_classes()` walks the same tree one level up, reporting the
classes a config contains rather than their leaves.

The same walk's `ConfigEnvSchema` is what `filter_unknown_env_vars()` and
`validate_strict_policy_scope()` classify candidate keys against. Those two are
the single unknown-key engine and the single per-root scope predicate, so an
`extra_policy` load and any namespace inspection apply the same rules rather
than drifting apart. `merge_env_schemas()` unions several trees' schemas into
the one surface a multi-config namespace scan needs.
"""

from __future__ import annotations

import types
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, NoReturn, Union, get_args, get_origin

from typing_extensions import TypeForm

from dotenvmodel._typing import resolve_type_aliases
from dotenvmodel.exceptions import TypeAliasResolutionError
from dotenvmodel.fields import FieldInfo
from dotenvmodel.loading import get_field_env_var_names
from dotenvmodel.types import is_field_sensitive

if TYPE_CHECKING:
    from dotenvmodel.config import DotEnvConfig


@dataclass(frozen=True, slots=True, kw_only=True)
class SectionPolicies:
    """The class-level processing and validation policies in force for one section.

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
        allow_non_finite: Whether `float` and `Decimal` fields accept `NaN`
            and signed infinities unless they opt in with `Field(finite=True)`.
    """

    strip_strings: bool
    url_unquote_secrets: bool
    interpolate_values: bool
    allow_non_finite: bool


# The class-level settings a section's fields are processed and validated with.
# Adding one means adding it to `SectionPolicies` and to the resolution below.
_POLICY_SETTINGS = (
    "strip_strings",
    "url_unquote_secrets",
    "interpolate_values",
    "allow_non_finite",
)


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
            allow_non_finite=config_cls.allow_non_finite,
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
        allow_non_finite=declared.get("allow_non_finite", parent_policies.allow_non_finite),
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
        field_info: A snapshot of the field's metadata, with `url_unquote`,
            `interpolate`, and `finite` already resolved against the owning
            section's policies. Mutating it does not affect the class's
            declared schema.
        section_cls: The class that declares the field — the root class for a
            top-level leaf, or the nested section that owns it.
        strip_strings: The effective `strip_strings` policy of the owning
            section.
        optional_sections: The names of the fields on this leaf's path whose
            section is declared optional (`Nested | None`) and may legitimately
            be absent (not explicitly required with `Field(...)` / `Required` /
            `...`), outermost first. A leaf below such a field is never
            unconditionally required: the enclosing section may stay inactive
            at load time.
        required_section_activation: Dotted paths of explicitly required
            optional sections (`Nested | None = Field(...)`) on this leaf's
            path that declare no individually required leaf and sit under no
            absentable enclosing section, outermost first. Setting at least one
            leaf carrying a given section path is required to activate that
            section at load time.
    """

    env_vars: tuple[str, ...]
    field_path: tuple[str, ...]
    field_type: Any
    field_info: FieldInfo
    section_cls: type[DotEnvConfig]
    strip_strings: bool
    optional_sections: tuple[str, ...] = ()
    required_section_activation: tuple[str, ...] = ()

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
        """Whether the leaf must always resolve a value.

        True when the field declares neither a default nor a default factory
        *and* no enclosing optional section on its path may be absent. Leaves
        inside an absentable `Nested | None` are never required because the
        section itself may legitimately stay inactive; leaves inside an
        explicitly required optional section (`Nested | None = Field(...)`)
        follow their own requiredness unless an outer section may be absent.
        """
        return self.field_info.required and not self.optional_sections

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
        prefixes: The distinct non-empty `env_prefix` values the tree's
            candidate scope covers, sorted. Candidate keys are in scope when
            they start with one of them, or when `unscoped` is set. For a
            single tree, an empty tuple means it declares no prefix anywhere,
            so every key of a config-owned source is in scope.
            `merge_env_schemas()` also collapses this to `()` when any merged
            tree is unscoped, even though `owned_prefixes` retains its sections.
        owned_prefixes: Every non-empty `env_prefix` declared anywhere in the
            tree(s), sorted, independent of `unscoped`. Exemptions compare
            against these so a broad `extra_ignored_prefixes` entry cannot
            shadow a more-specific declared section, and merging never erases
            them.
        unscoped: Whether the tree has no usable candidate boundary of its own,
            so every candidate is in scope. True when the tree declares no
            prefix at all, or when the root has an empty `env_prefix` and also
            keeps at least one leaf that reads an unprefixed variable — a
            mixed root whose bare leaves and prefixed children both need
            scanning. A purely prefixed container of prefixed child sections
            stays scoped.
        ignored_vars: The exact, full environment-variable names every
            visited config class in the tree allowlists through
            `extra_ignored_vars`. They are recognised inputs even though no
            field reads them.
        ignored_prefixes: The distinct `extra_ignored_prefixes` values every
            visited config class in the tree allowlists, sorted. A candidate
            starting with one of them is a recognised input even though no
            field reads it; matching is literal and case-sensitive, and the
            longest match against `owned_prefixes` decides, so a broad entry
            never shadows a more-specific declared section. These are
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
    owned_prefixes: tuple[str, ...]
    unscoped: bool
    ignored_vars: frozenset[str]
    ignored_prefixes: tuple[str, ...]
    unprefixed_field_names: tuple[str, ...]


def merge_env_schemas(schemas: Sequence[ConfigEnvSchema]) -> ConfigEnvSchema:
    """Union several trees' schemas into the surface a joint namespace scan uses.

    An application that composes sibling config classes over one `.env` fetch
    or one process environment needs the union of what all of them recognise:
    a variable read by any sibling is known, so only a key no sibling reads is
    unknown.

    Scope is merged conservatively. If **any** input tree is unscoped — it
    declares no `env_prefix` anywhere, or mixes a bare leaf with prefixed
    children — the merged schema is unscoped too (`prefixes` is empty), which
    puts every candidate in scope: a prefixed sibling must never narrow the
    scan and hide the unscoped sibling's unknown keys. Only when every input
    tree brings a scope does the merged scope become the sorted union of their
    prefixes. `owned_prefixes` is always the union of every input's declared
    prefixes, so exemptions still compare against the most specific section any
    sibling declares.

    Args:
        schemas: The trees' schemas, in any order. An empty sequence merges to
            an empty schema rather than raising.

    Returns:
        One `ConfigEnvSchema` holding the union of every name, distinction, and
        exemption. `prefixes` is `()` when any input is unscoped;
        `owned_prefixes` always keeps every declared prefix.
    """
    env_names: set[str] = set()
    dict_field_names: set[str] = set()
    owned_prefixes: set[str] = set()
    ignored_vars: set[str] = set()
    ignored_prefixes: set[str] = set()
    unprefixed_field_names: set[str] = set()
    unscoped = False

    for schema in schemas:
        env_names.update(schema.env_names)
        dict_field_names.update(schema.dict_field_names)
        owned_prefixes.update(schema.owned_prefixes)
        ignored_vars.update(schema.ignored_vars)
        ignored_prefixes.update(schema.ignored_prefixes)
        unprefixed_field_names.update(schema.unprefixed_field_names)
        # A tree with no boundary of its own cannot borrow its siblings'
        # prefixes to hide its keys, so the merged scan is unscoped too.
        if schema.unscoped or not schema.prefixes:
            unscoped = True

    # `prefixes` is derived from `owned_prefixes`: a scoped merge uses every
    # declared prefix, an unscoped one advertises no boundary at all.
    owned = tuple(sorted(owned_prefixes))
    return ConfigEnvSchema(
        env_names=frozenset(env_names),
        dict_field_names=frozenset(dict_field_names),
        prefixes=() if unscoped else owned,
        owned_prefixes=owned,
        unscoped=unscoped,
        ignored_vars=frozenset(ignored_vars),
        ignored_prefixes=tuple(sorted(ignored_prefixes)),
        unprefixed_field_names=tuple(sorted(unprefixed_field_names)),
    )


def env_schema(config_cls: type[DotEnvConfig]) -> ConfigEnvSchema:
    """Walk a config tree and collect the environment variables it resolves.

    Shares `_walk` and `resolve_nested_section` with `leaf_fields()` and
    runtime loading, so unknown-key detection recognises the exact same tree
    and handles nested prefixes (and cyclic definitions) identically. The
    same walk accumulates each visited class's `extra_ignored_vars`, keeping
    the allowlist scoped to the tree that actually runs, and the dotted names
    of every leaf that would read an unprefixed variable, so a strict
    `extra_policy` on an empty-prefix root can reject exactly those leaves
    from the same pass. Each class's `extra_ignored_prefixes` joins the tree's
    exemptions alongside its `extra_ignored_vars` names. One pass therefore
    yields both the tree's candidate scope and every prefix it declares, so
    exemption specificity never needs a second walk.
    """
    names: set[str] = set()
    dict_field_names: set[str] = set()
    declared_prefixes: set[str] = set()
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
        declared_prefixes=declared_prefixes,
        ignored_vars=ignored_vars,
        ignored_prefixes=ignored_prefixes,
        unprefixed_field_names=unprefixed_field_names,
    ):
        names.update(leaf.env_vars)
        dict_field_names.add(leaf.field_name)

    owned = tuple(sorted(declared_prefixes))
    return ConfigEnvSchema(
        env_names=frozenset(names),
        dict_field_names=frozenset(dict_field_names),
        prefixes=owned,
        owned_prefixes=owned,
        # A tree has no boundary of its own when it declares no prefix
        # anywhere, or when an empty-prefix root keeps bare leaves next to its
        # prefixed children, so those bare names are in scope too.
        unscoped=not owned or (not config_cls.env_prefix and bool(unprefixed_field_names)),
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
    tree's candidate scope and is neither a variable some leaf reads nor a name
    or prefix the tree exempts. Scope is the union of the tree's non-empty
    `env_prefix` values, or an `unscoped` tree; a tree with none has no scope to
    filter by, so every candidate is in scope (callers operating on the shared,
    unbounded process environment gate that case with
    `validate_strict_policy_scope()`).

    Exemptions match literally and case-sensitively: a name is recognised by
    exact equality, a prefix by `str.startswith`, with no case folding,
    stripping, or globbing. A name exemption is unconditional. A prefix
    exemption is not: it follows Longest-Prefix-Wins specificity, so a broad
    entry cannot shadow a more-specific section the tree declares. A candidate
    is exempt when the longest `extra_ignored_prefixes` entry it starts with
    (from the class or the caller) is at least as long as the longest declared
    `env_prefix` it starts with. A tie exempts, so an entry equal to the
    matching section's prefix still covers that section's own variables (an SDK
    namespace under `APP_OTEL_` wins over `APP_`, while `APP_` does not win over
    `APP_DB_`). An entry shorter than the section it sits under exempts
    nothing, which is what stops `CLOUD_` from hiding typos under a declared
    `CLOUD_AI_` section. The *extra* arguments add exemptions from the caller
    on top of the tree's own declarations and follow the same rule — they never
    widen the scope prefixes, so they cannot make a strict `extra_policy` look
    scoped, and they cannot exempt a key from being read by the field that owns
    it.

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
    unscoped = schema.unscoped or not scope
    recognized = schema.env_names | schema.ignored_vars | frozenset(extra_ignored_vars)
    # Longest first, so the first match is the most specific declaration. Both
    # sides are ordered once for the whole call rather than per candidate.
    owned_desc = _longest_first(schema.owned_prefixes)
    exempt_desc = _longest_first((*schema.ignored_prefixes, *extra_ignored_prefixes))

    unknown: set[str] = set()
    for name in set(candidates) - recognized:
        if not unscoped and not name.startswith(scope):
            continue
        exempt_length = _longest_match(name, exempt_desc)
        if exempt_length and exempt_length >= _longest_match(name, owned_desc):
            continue
        unknown.add(name)
    return sorted(unknown)


def _longest_first(prefixes: Iterable[str]) -> tuple[str, ...]:
    """Order *prefixes* longest-first so the first match is the most specific."""
    return tuple(sorted(set(prefixes), key=lambda prefix: (-len(prefix), prefix)))


def _longest_match(name: str, prefixes: tuple[str, ...]) -> int:
    """Return the length of the longest prefix in *prefixes* that *name* starts with.

    Zero when none matches, which reads as "no declaration at this length" so
    callers can compare lengths directly.
    """
    return next((len(prefix) for prefix in prefixes if name.startswith(prefix)), 0)


def validate_strict_policy_scope(
    cls: type[DotEnvConfig],
    schema: ConfigEnvSchema,
    *,
    subject: str,
    suggest_dotenv_scope: bool = False,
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
    dict load have caller-bounded candidates, and an `extra_policy_scope`
    restricted to dotfiles excludes the unbounded ambient layer — and pass
    *subject* to say why the scope is required in their own terms, so one
    predicate serves both a strict `extra_policy` load and a namespace
    inspection without either misreporting the other's reason.

    Args:
        cls: The root config class whose tree is being loaded or inspected.
        schema: The tree's `ConfigEnvSchema`, already walked.
        subject: The predicate clause that follows the class name, explaining
            why the tree needs scope — for example
            `"sets extra_policy='forbid'"`.
        suggest_dotenv_scope: Whether to append a hint naming
            `extra_policy_scope='dotenv'` as the way to keep reading the
            process environment for values while checking only the config's
            own dotfiles. A namespace inspection never sets it, because that
            scan is controlled by its own arguments rather than by the class.

    Raises:
        ValueError: If *cls* has no `env_prefix` and the tree declares either
            no `env_prefix` at all, or an unprefixed, unaliased leaf field.
    """
    if cls.env_prefix:
        return
    hint = (
        " To check only the config's own .env files while still reading the process "
        "environment for values, set extra_policy_scope='dotenv'."
        if suggest_dotenv_scope
        else ""
    )
    if not schema.prefixes:
        raise ValueError(
            f"{cls.__name__} {subject} but has no env_prefix. Unknown-key handling "
            "needs a non-empty env_prefix somewhere in the config tree whenever "
            f"read_environ=True: set it on {cls.__name__} itself (for example "
            "env_prefix='APP_') or on the nested config sections that hold its "
            "fields; caller-bounded candidates (a dict load, or "
            f"read_environ=False) can be checked without one.{hint}"
        )
    if schema.unprefixed_field_names:
        unprefixed = ", ".join(schema.unprefixed_field_names)
        raise ValueError(
            f"{cls.__name__} {subject} with an empty env_prefix and read_environ=True, "
            "but these fields would read unprefixed environment variables, so there is "
            f"no prefix scope for them: {unprefixed}. Give each one an explicit alias, "
            "move them into a nested config section with its own env_prefix, or set a "
            f"root env_prefix.{hint}"
        )


def leaf_fields(
    config_cls: type[DotEnvConfig],
    *,
    recursive: bool = True,
    include_nested_sections: bool = True,
    parent_policies: SectionPolicies | None = None,
) -> Iterator[FieldSpec]:
    """Yield the leaf fields of *config_cls* in declaration order.

    With *recursive* false, a nested config field is yielded as one opaque
    leaf when *include_nested_sections* is true — the shallow, pre-recursion
    describe behaviour — and skipped when false, so schema introspection never
    reports a section class as if it were an env var. With *recursive* true,
    nested sections are always descended into and only their leaves are
    yielded; the nested field itself is not a row.

    Nested classes — plain and optional alike — are detected by the same
    shared predicate runtime loading uses (`resolve_nested_section`), so the
    walk, `describe()`, `extra_policy`, and `load()` never disagree about
    which fields are sections.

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
        parent_policies=parent_policies,
    )


def iter_section_classes(config_cls: type[DotEnvConfig]) -> Iterator[type[DotEnvConfig]]:
    """Yield *config_cls* and every nested config section class it contains.

    Nested sections are recognised by `resolve_nested_section()` — the same
    predicate `leaf_fields()` uses — so both plain nested sections and
    `Optional[Nested]` sections (including PEP 695 type aliases of either) are
    descended into. Each class is yielded once, in depth-first field
    declaration order, even when several sections reuse it; a true
    `A -> B -> A` cycle is rejected exactly as the field walk rejects it.

    Use this to reason about every class a config tree loads — clearing or
    snapshotting process-wide cache state for a root must cover the sections
    nested inside it, not just the class the caller named.

    Args:
        config_cls: The root class whose tree is walked.

    Yields:
        The root class first, then each distinct nested section class.

    Raises:
        ValueError: If recursion reaches a class already on the current path
            (a true `A -> B -> A` cycle).
        TypeAliasResolutionError: If a field's declared type contains a type
            alias that cannot be expanded (the same failure `leaf_fields()`
            reports for that field).

    Example:
        ```python
        class Database(DotEnvConfig):
            host: str = Field(default="localhost")


        class AppConfig(DotEnvConfig):
            db: Database = Field(default_factory=Database)


        [cls.__name__ for cls in iter_section_classes(AppConfig)]
        # ['AppConfig', 'Database']
        ```
    """
    yield from _walk_sections(config_cls, ancestors=(config_cls,), seen=set())


def _walk_sections(
    config_cls: type[DotEnvConfig],
    *,
    ancestors: tuple[type[DotEnvConfig], ...],
    seen: set[type[DotEnvConfig]],
) -> Iterator[type[DotEnvConfig]]:
    """Yield *config_cls* and its unseen nested sections, depth-first."""
    seen.add(config_cls)
    yield config_cls
    for field_type, _ in config_cls._fields.values():
        resolved_type = resolve_type_aliases(field_type)
        section = resolve_nested_section(resolved_type)
        if section is None:
            continue
        section_cls, _ = section
        if section_cls in ancestors:
            _reject_cycle(ancestors, section_cls)
        if section_cls in seen:
            continue
        yield from _walk_sections(
            section_cls,
            ancestors=(*ancestors, section_cls),
            seen=seen,
        )


def _reject_cycle(
    ancestors: tuple[type[DotEnvConfig], ...],
    repeated: type[DotEnvConfig],
) -> NoReturn:
    """Raise the shared cyclic-section error naming the full chain."""
    chain = " -> ".join(cls.__name__ for cls in (*ancestors, repeated))
    raise ValueError(
        f"cyclic nested configuration: {chain}; a DotEnvConfig class "
        "cannot contain itself directly or indirectly"
    )


def resolve_nested_section(
    field_type: TypeForm[Any],
) -> tuple[type[DotEnvConfig], bool] | None:
    """Resolve *field_type* to a nested `DotEnvConfig` section, when it is one.

    The single nested-section predicate, shared by the schema walk (describe,
    `.env.example` rendering, introspection, unknown-key detection), runtime
    loading (`_process_field`), and the override/clone walks, so every path
    always recognises the same tree. Two spellings declare a section: the plain
    class (`nested: Section`) and an exactly-optional one (`nested: Section |
    None`, `Optional[Section]`, or a type alias standing for either).

    Every other annotation is not a section and is left to scalar coercion —
    except a union that mixes a section with a second non-`None` member, which
    cannot describe a loadable section and is rejected here rather than
    silently resolving to its default. An annotation whose aliases cannot be
    expanded is reported as not-a-section here; that field's own load or
    schema walk raises the alias error.

    Args:
        field_type: The field's declared annotation. Type aliases are expanded
            first, so `type MaybeSection = Section | None` resolves like the
            union it stands for.

    Returns:
        `(section_cls, False)` for a plain nested section, `(section_cls,
        True)` for an optional one, and `None` when the annotation is not a
        section.

    Raises:
        TypeError: If the annotation is a union that mixes a nested section
            with any other type besides `None`.
    """
    try:
        resolved_type = resolve_type_aliases(field_type)
    except TypeAliasResolutionError:
        return None
    # Function-local import: config.py imports this module at module scope,
    # so a module-level config import here would be circular.
    from dotenvmodel.config import DotEnvConfig

    if isinstance(resolved_type, type) and issubclass(resolved_type, DotEnvConfig):
        return resolved_type, False

    origin = get_origin(resolved_type)
    if origin is not types.UnionType and origin is not Union:
        return None
    members = get_args(resolved_type)
    section_cls = next(
        (
            member
            for member in members
            if isinstance(member, type) and issubclass(member, DotEnvConfig)
        ),
        None,
    )
    if section_cls is None:
        return None
    if len(members) == 2 and type(None) in members:
        return section_cls, True
    names = ", ".join(getattr(member, "__name__", str(member)) for member in members)
    raise TypeError(
        f"a DotEnvConfig section cannot be combined with other types in a union ({names}); "
        f"declare the field as {section_cls.__name__} or Optional[{section_cls.__name__}] instead"
    )


def _walk(
    config_cls: type[DotEnvConfig],
    *,
    path: tuple[str, ...],
    ancestors: tuple[type[DotEnvConfig], ...],
    recursive: bool,
    include_nested_sections: bool = False,
    declared_prefixes: set[str] | None = None,
    ignored_vars: set[str] | None = None,
    ignored_prefixes: set[str] | None = None,
    unprefixed_field_names: set[str] | None = None,
    optional_sections: tuple[str, ...] = (),
    parent_policies: SectionPolicies | None = None,
) -> Iterator[FieldSpec]:
    """Yield leaves, descending into nested config sections when recursing."""
    # Read the metaclass-assembled `_fields` registry directly — the same
    # source `_load_fields` reads — so describe output never emits rows that
    # runtime loading would ignore (e.g. a `get_fields()` override's extras).
    prefix = config_cls.env_prefix
    if declared_prefixes is not None and prefix:
        declared_prefixes.add(prefix)
    if ignored_vars is not None:
        ignored_vars.update(config_cls.extra_ignored_vars)
    if ignored_prefixes is not None:
        ignored_prefixes.update(config_cls.extra_ignored_prefixes)
    policies = resolve_section_policies(config_cls, parent_policies)
    for field_name, (field_type, field_info) in config_cls._fields.items():
        resolved_type = resolve_type_aliases(field_type)
        section = resolve_nested_section(resolved_type)
        if section is not None and recursive:
            section_cls, optional = section
            if section_cls in ancestors:
                _reject_cycle(ancestors, section_cls)
            section_path = (*path, field_name)
            # Only optional sections that may legitimately stay absent suppress
            # leaf requiredness. An explicitly required optional section
            # (`Field(...)` / `Required` / `...`) must load, so its required
            # leaves stay required (unless an outer section may be absent).
            absentable = optional and not field_info.required
            next_optional_sections = (
                (*optional_sections, field_name) if absentable else optional_sections
            )
            sub_walk = _walk(
                section_cls,
                path=section_path,
                ancestors=(*ancestors, section_cls),
                recursive=recursive,
                include_nested_sections=include_nested_sections,
                declared_prefixes=declared_prefixes,
                ignored_vars=ignored_vars,
                ignored_prefixes=ignored_prefixes,
                unprefixed_field_names=unprefixed_field_names,
                optional_sections=next_optional_sections,
                parent_policies=policies,
            )
            if optional and field_info.required and not optional_sections:
                sub_leaves = list(sub_walk)
                # When every leaf in a required optional section has a default,
                # no individual leaf is required yet at least one leaf must be
                # set to activate the section; mark those leaves explicitly.
                if sub_leaves and not any(leaf.required for leaf in sub_leaves):
                    section_dotted = ".".join(section_path)
                    for leaf in sub_leaves:
                        yield replace(
                            leaf,
                            required_section_activation=(
                                section_dotted,
                                *leaf.required_section_activation,
                            ),
                        )
                else:
                    yield from sub_leaves
            else:
                yield from sub_walk
            continue
        if section is not None and not include_nested_sections:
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
                allow_non_finite=policies.allow_non_finite,
                always_copy=True,
            ),
            section_cls=config_cls,
            strip_strings=policies.strip_strings,
            optional_sections=optional_sections,
        )
