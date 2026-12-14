"""Assemble `.env.example` documents, reconciling shared environment variables.

``generate_env_example()`` renders one dotenv block per config class, but
several declarations can resolve to the same primary environment variable: the
same nested section reused by two roots (``[ApiConfig, WorkerConfig]`` both
nesting a shared section), two services that both declare ``DATABASE_URL``, or
two fields of one flattened config whose alias and field name collide. Writing
every occurrence into the template would produce a file whose duplicate keys
depend on parse order, warn when read back, and re-run a declaration's
``default_factory`` once per occurrence.

This module owns that normalization. Declarations are grouped by their exact,
case-sensitive primary env var: compatible ones collapse into one entry with
the safest sensitivity and requiredness, incompatible ones fail closed with a
names-only ``ValueError`` before anything is written, and the retained entry
carries the ownership and fallback-coupling notes a reader needs.
"""

from __future__ import annotations

import collections.abc
import functools
import operator
import re
import types
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Annotated, Any, Literal, Union, get_args, get_origin

from dotenvmodel._schema import FieldSpec, resolve_nested_section
from dotenvmodel._typing import (
    _is_runtime_json,
    is_optional_type,
    resolve_type_aliases,
    unwrap_type_alias,
)
from dotenvmodel.coercion import _is_empty_tuple_annotation
from dotenvmodel.describe.formatters import (
    FieldDescription,
    _describe_class_leaves,
    _describe_leaf,
    _DescribedLeaf,
    _format_constraint_entries,
)
from dotenvmodel.describe.renderers import render_dotenv
from dotenvmodel.exceptions import TypeAliasResolutionError
from dotenvmodel.loading import get_field_env_var_names
from dotenvmodel.validation import _matches_choice, _unwrap_secret

if TYPE_CHECKING:
    from dotenvmodel.config import DotEnvConfig

# The field-level dimensions two declarations must agree on before they can
# share one `.env.example` entry. The order is the order they are reported in.
_CONFLICT_DIMENSIONS = ("type", "default", "constraints", "separator", "fallback_aliases")

# Sentinel tags distinguishing canonicalized structural forms in `_canonical_type`.
_UNION_TAG = object()
_LITERAL_TAG = object()
_EMPTY_TUPLE_TAG = object()
_JSON_TAG = object()


@dataclass(frozen=True, slots=True, eq=False)
class _UnorderedMembers:
    """Order-insensitive comparison for union members carrying unhashable metadata.

    ``eq=False`` keeps dataclasses from generating an order-sensitive
    ``__hash__`` alongside the custom ``__eq__`` (leaving instances unhashable).
    """

    members: tuple[object, ...]

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _UnorderedMembers):
            return NotImplemented
        return all(member in other.members for member in self.members) and all(
            member in self.members for member in other.members
        )


def _strip_none_from_union(field_type: object) -> object:
    """Return *field_type* without a ``None`` arm, keeping every other arm.

    ``unwrap_optional()`` deliberately unwraps only single-member optionals.
    Reconciliation also has to compare and promote a multi-member union such as
    ``int | Literal["auto"] | None``, whose ``None`` is an optionality marker
    rather than a part of the loadable value.
    """
    resolved = resolve_type_aliases(field_type)
    origin = get_origin(resolved)
    if origin is types.UnionType or origin is Union:
        members = tuple(arg for arg in get_args(resolved) if arg is not type(None))
        if members:
            return functools.reduce(operator.or_, members)
    return resolved


def _canonical_literal_arm(members: list[tuple[type[Any], object]]) -> tuple[object, object]:
    """Canonicalise one coalesced ``Literal`` arm by exact ``(type, value)``."""
    try:
        return (_LITERAL_TAG, frozenset(members))
    except TypeError:
        return (_LITERAL_TAG, _UnorderedMembers(tuple(members)))


def _canonical_union(members: tuple[object, ...]) -> tuple[object, object]:
    """Canonicalise a union member set, tolerating unhashable metadata."""
    try:
        return (_UNION_TAG, frozenset(members))
    except TypeError:
        return (_UNION_TAG, _UnorderedMembers(members))


def _canonical_type(field_type: object, *, expand_aliases: bool = True) -> object:
    """Return a structural canonical key for *field_type*.

    Normalises equivalent annotation spellings (``typing.List[T]`` and
    ``list[T]``, ``typing.Dict[K, V]`` and ``dict[K, V]``,
    ``typing.Tuple[...]`` and ``tuple[...]``, ``typing.Set[T]`` and
    ``set[T]``, ``typing.FrozenSet[T]`` and ``frozenset[T]``,
    ``typing.Union[A, B]`` and ``A | B``, a combined ``Literal[...]`` and its
    split arms, ``Json[T]`` subclasses) while
    preserving genuine semantic distinctions (``Literal[1]`` vs
    ``Literal[True]``, ``tuple[()]`` vs bare ``tuple``, ``SecretStr`` vs
    ``str``, ``PostgresDsn`` vs ``RedisDsn``, ``Enum`` subclasses, and
    ``Annotated`` metadata). Never compares formatted display strings.
    """
    node = resolve_type_aliases(field_type) if expand_aliases else field_type

    if _is_runtime_json(node):
        raw_inner = getattr(node, "__inner_type__", None)
        if raw_inner is None:
            return (_JSON_TAG, type(None))
        unwrapped_inner = unwrap_type_alias(raw_inner)
        try:
            resolved_inner = resolve_type_aliases(unwrapped_inner)
        except TypeAliasResolutionError as exc:
            if not exc.is_cycle:
                raise
            return (_JSON_TAG, raw_inner)
        return (_JSON_TAG, _canonical_type(resolved_inner, expand_aliases=False))

    origin = get_origin(node)
    if origin is None:
        return node

    if _is_empty_tuple_annotation(node):
        return _EMPTY_TUPLE_TAG

    args = get_args(node)
    if not args:
        return origin

    if origin is types.UnionType or origin is Union:
        # Coalesce every ``Literal`` arm into one canonical member so a
        # combined declaration (``Literal["a", "b"] | int``) compares equal to
        # its split spelling (``Literal["a"] | Literal["b"] | int``), in any
        # arm order.
        literal_members: list[tuple[type, object]] = []
        non_literal_members: list[object] = []
        for arg in args:
            if get_origin(arg) is Literal:
                literal_members.extend((type(value), value) for value in get_args(arg))
            else:
                non_literal_members.append(_canonical_type(arg, expand_aliases=False))
        members = tuple(non_literal_members)
        if literal_members:
            members += (_canonical_literal_arm(literal_members),)
        return _canonical_union(members)

    if origin is Literal:
        # A single ``Literal`` is the one-arm form of the same canonical shape,
        # so ``Literal["a", "b"]`` compares equal to
        # ``Literal["a"] | Literal["b"]``.
        return _canonical_union((_canonical_literal_arm([(type(value), value) for value in args]),))

    if origin is Annotated:
        return (
            Annotated,
            _canonical_type(args[0], expand_aliases=False),
            tuple((type(meta), meta) for meta in args[1:]),
        )

    if origin is collections.abc.Callable:
        params, return_type = args
        canonical_params = (
            tuple(_canonical_type(param, expand_aliases=False) for param in params)
            if isinstance(params, list)
            else _canonical_type(params, expand_aliases=False)
        )
        return (
            collections.abc.Callable,
            canonical_params,
            _canonical_type(return_type, expand_aliases=False),
        )

    return (origin, tuple(_canonical_type(arg, expand_aliases=False) for arg in args))


@dataclass(slots=True)
class _ReconciledField:
    """One field retained in the generated template, with its comment notes.

    ``spec`` is the declaration the entry is presented from (the first required
    declaration when requiredness was promoted, else the first occurrence) and
    is what the fallback-alias pass reads; ``description`` is the final
    rendering, already carrying the first occurrence's prose and example.
    """

    spec: FieldSpec
    description: FieldDescription
    notes: list[str]


@dataclass(slots=True)
class _EnvExampleBlock:
    """One config class's originally extracted leaves and its retained fields."""

    config_cls: type[DotEnvConfig]
    class_name: str
    prefix: str
    leaves: list[_DescribedLeaf]
    fields: list[_ReconciledField]


def _explicitly_sensitive_env_vars(
    config_classes: Sequence[type[DotEnvConfig]], *, recursive: bool
) -> frozenset[str]:
    """Primary variables whose explicit sensitivity must cover alias failures.

    Reconciliation normally tightens presentation after extraction. An
    unresolvable alias fails during extraction, before that tightening can
    happen, so discover the same explicit flags while tolerating field-alias
    expansion failures. Unresolvable section aliases simply do not lead
    anywhere in this tolerant walk; the real schema walk still owns their
    diagnostic.

    Sensitivity is monotonic, so a section declared `sensitive=True` makes
    every descendant leaf sensitive: in recursive mode this records those
    leaves' own primary variables, never the section's non-existent container
    variable. A class is memoized by the sensitivity it was reached under, so
    mounting the same section both publicly and sensitively in different roots
    records both states instead of whichever came first.
    """
    sensitive: set[str] = set()
    seen: set[tuple[type[DotEnvConfig], bool]] = set()

    def visit(
        config_cls: type[DotEnvConfig],
        *,
        inherited_sensitive: bool,
        ancestors: tuple[type[DotEnvConfig], ...],
    ) -> None:
        if config_cls in ancestors or (config_cls, inherited_sensitive) in seen:
            return
        seen.add((config_cls, inherited_sensitive))
        for field_name, (field_type, field_info) in config_cls._fields.items():
            effective_sensitive = inherited_sensitive or field_info.sensitive
            section = resolve_nested_section(field_type) if recursive else None
            if section is not None:
                visit(
                    section[0],
                    inherited_sensitive=effective_sensitive,
                    ancestors=(*ancestors, config_cls),
                )
                continue
            if effective_sensitive:
                sensitive.add(
                    get_field_env_var_names(field_name, field_info, config_cls.env_prefix)[0]
                )

    for config_cls in config_classes:
        visit(config_cls, inherited_sensitive=False, ancestors=())
    return frozenset(sensitive)


def render_env_example(
    config_classes: Sequence[type[DotEnvConfig]],
    *,
    line_ending: str,
    recursive: bool,
    comment_required: bool,
    include_header: bool,
    include_descriptions: bool,
    include_examples: bool,
    include_validators: bool,
    group_by_section: bool,
) -> str:
    """Render one combined `.env.example` for *config_classes*.

    Every class renders as its own block, in order, with a shared primary
    environment variable emitted exactly once. ``config_classes`` must already
    be validated; repeated identical classes are rendered once. Blocks whose
    every field was deduplicated away are dropped entirely, while a class that
    declared no fields keeps its existing header-only rendering.

    Raises:
        ValueError: If two declarations of one env var are incompatible. The
            message names the variable, the declaring classes (or fields), and
            the differing dimensions only.
    """
    # One factory cache for the whole document: a default_factory reached
    # through two roots is invoked once, so its two renders agree.
    factory_cache: dict[tuple[type, str], object] = {}
    redact_alias_env_vars = _explicitly_sensitive_env_vars(config_classes, recursive=recursive)
    blocks = [
        _describe_block(
            config_cls,
            recursive=recursive,
            include_validators=include_validators,
            factory_cache=factory_cache,
            redact_alias_env_vars=redact_alias_env_vars,
        )
        for config_cls in dict.fromkeys(config_classes)
    ]
    _reconcile(
        blocks,
        include_validators=include_validators,
        factory_cache=factory_cache,
    )

    sections = [
        render_dotenv(
            block.class_name,
            block.prefix,
            [field.description for field in block.fields],
            line_ending,
            include_descriptions=include_descriptions,
            include_examples=include_examples,
            comment_required=comment_required,
            include_header=include_header,
            group_by_section=group_by_section,
            field_notes={field.description.env_var: field.notes for field in block.fields},
        )
        for block in blocks
        # A block whose every field was deduplicated away would render a bare
        # header, so it is dropped; a class that never declared a field keeps
        # its historical header-only rendering.
        if block.fields or not block.leaves
    ]
    return line_ending.join(section for section in sections if section)


def _describe_block(
    config_cls: type[DotEnvConfig],
    *,
    recursive: bool,
    include_validators: bool,
    factory_cache: dict[tuple[type, str], object],
    redact_alias_env_vars: collections.abc.Container[str],
) -> _EnvExampleBlock:
    """Extract one class's leaves exactly as `.env.example` renders them."""
    class_name, prefix, leaves = _describe_class_leaves(
        config_cls,
        truncate=False,
        recursive=recursive,
        dotenv=True,
        include_validators=include_validators,
        factory_cache=factory_cache,
        redact_alias_env_vars=redact_alias_env_vars,
    )
    return _EnvExampleBlock(
        config_cls=config_cls, class_name=class_name, prefix=prefix, leaves=leaves, fields=[]
    )


def _reconcile(
    blocks: Sequence[_EnvExampleBlock],
    *,
    include_validators: bool,
    factory_cache: dict[tuple[type, str], object],
) -> None:
    """Collapse compatible declarations that share a primary env var.

    Fills each block's retained ``fields`` in first-occurrence order and
    attaches the ownership and fallback-alias notes.
    """
    groups: dict[str, list[tuple[_EnvExampleBlock, _DescribedLeaf]]] = {}
    for block in blocks:
        for leaf in block.leaves:
            groups.setdefault(leaf.spec.env_var, []).append((block, leaf))

    labels = _class_labels(
        [block.config_cls for block in blocks]
        + [leaf.spec.section_cls for group in groups.values() for _, leaf in group]
    )

    for env_var, group in groups.items():
        first_block, first = group[0]
        leaves = [leaf for _, leaf in group]
        required_leaves = [leaf for leaf in leaves if leaf.spec.required]
        effective_required = bool(required_leaves)
        # A declaration that is sensitive by flag or by type makes its default
        # incomparable: the pass/fail result would be an equality oracle for a
        # value that must never be compared.
        comparable_defaults = (
            not effective_required
            and not any(leaf.spec.sensitive for leaf in leaves)
            # Before-hook-bearing defaults render as placeholders. A difference
            # against a concrete sibling default is already reported by the
            # hook-chain constraint comparison, not a second default conflict.
            and not any(leaf.spec.field_info.before_validators for leaf in leaves)
        )
        # Only the declared flag tightens the presentation. Type-derived
        # sensitivity already applies equally to every declaration of a shared
        # env var, and forcing the flag would replace the established redacted
        # DSN/SecretStr render.
        tightened_sensitivity = any(leaf.spec.field_info.sensitive for leaf in leaves)

        _reject_incompatible(
            env_var,
            group,
            compare_defaults=comparable_defaults,
            labels=labels,
        )

        # A required declaration presents the entry: its non-Optional type and
        # constraints describe the value the application must receive, and its
        # absent default replaces an optional sibling's. The entry keeps the
        # first occurrence's block, section path, prose, and example, so section
        # grouping never labels it with the promoter's path.
        source = required_leaves[0] if required_leaves else first
        presentation_spec = source.spec
        if effective_required and len(leaves) > 1 and is_optional_type(source.spec.field_type):
            presentation_spec = replace(
                source.spec, field_type=_strip_none_from_union(source.spec.field_type)
            )
        # Setting the retained variable activates every explicitly required
        # section any declaration sits under, so the merged entry names all of
        # them rather than only the presented declaration's: one assignment has
        # to be findable from each root that needs it.
        activations = tuple(
            dict.fromkeys(
                path for _, leaf in group for path in leaf.spec.required_section_activation
            )
        )
        if activations != presentation_spec.required_section_activation:
            presentation_spec = replace(presentation_spec, required_section_activation=activations)

        # Reuse an unchanged first rendering. Besides avoiding duplicate work,
        # this preserves one warning for a default that fails to render.
        if (
            source is first
            and presentation_spec is source.spec
            and tightened_sensitivity == first.spec.field_info.sensitive
        ):
            description = first.description
        else:
            description = _describe_leaf(
                presentation_spec,
                truncate=False,
                dotenv=True,
                include_validators=include_validators,
                factory_cache=factory_cache,
                sensitive=tightened_sensitivity,
            )
        description = replace(
            description,
            field_name=first.description.field_name,
            description=first.description.description,
            example=first.description.example,
        )

        notes: list[str] = []
        ownership = _ownership_note(first_block, first, group, labels)
        if ownership is not None:
            notes.append(ownership)
        first_block.fields.append(
            _ReconciledField(spec=source.spec, description=description, notes=notes)
        )

    _annotate_fallback_aliases(blocks, labels)


def _reject_incompatible(
    env_var: str,
    group: Sequence[tuple[_EnvExampleBlock, _DescribedLeaf]],
    *,
    compare_defaults: bool,
    labels: Mapping[type, str],
) -> None:
    """Raise a names-only ``ValueError`` when *group* cannot share one entry.

    Defaults are compared only when no declaration is required, none is
    sensitive, and none has before-hooks: a required declaration discards the
    siblings' defaults, comparing secret defaults would turn the pass/fail
    result into an equality oracle, and a before-hook placeholder differs from
    a concrete sibling only in the hook chain already compared as a constraint.
    """
    if len(group) <= 1:
        return
    baseline = group[0][1]
    baseline_type = _canonical_type(_strip_none_from_union(baseline.spec.field_type))
    baseline_constraints = _constraint_signature(baseline.spec)
    differences: set[str] = set()
    for _, leaf in group[1:]:
        if baseline_type != _canonical_type(_strip_none_from_union(leaf.spec.field_type)):
            differences.add("type")
        if baseline.spec.field_info.separator != leaf.spec.field_info.separator:
            differences.add("separator")
        if baseline.spec.field_info.fallback_aliases != leaf.spec.field_info.fallback_aliases:
            differences.add("fallback_aliases")
        if (
            baseline_constraints != _constraint_signature(leaf.spec)
            # Validators load the value differently even when their displayed
            # names match (or are hidden), so identity decides compatibility.
            or baseline.spec.field_info.validator is not leaf.spec.field_info.validator
            # Choice rendering deliberately redacts secret-typed values, so it
            # cannot be the compatibility check for the choices themselves.
            or not _choices_are_equivalent(
                baseline.spec.field_info.choices, leaf.spec.field_info.choices
            )
        ):
            differences.add("constraints")

    if compare_defaults and len({leaf.description.default for _, leaf in group}) > 1:
        differences.add("default")

    if not differences:
        return

    # Within one root, the dotted field is the actionable declaration even
    # when separate nested section classes declare it. Two roots can also reach
    # one shared section with different policies, so that shape needs each
    # root and dotted field too. Cross-root declarations from distinct section
    # classes are already unambiguous by class name. Deduplicate by declaration
    # identity (never by rendered string) so distinct classes that share a
    # `(module, qualname)` are never collapsed to a single member.
    classes = {leaf.spec.section_cls for _, leaf in group}
    roots = {block.config_cls for block, _ in group}
    if len(roots) == 1 or len(classes) == 1:
        member_map: dict[object, str] = {
            (block.config_cls, leaf.spec.dotted_name): (
                f"{labels[block.config_cls]}.{leaf.spec.dotted_name}"
            )
            for block, leaf in group
        }
    else:
        member_map = {leaf.spec.section_cls: labels[leaf.spec.section_cls] for _, leaf in group}
    members = list(member_map.values())
    dimensions = [dimension for dimension in _CONFLICT_DIMENSIONS if dimension in differences]

    raise ValueError(
        f"generate_env_example() cannot reconcile {env_var}: "
        f"{_join_names(members)} differ in {', '.join(dimensions)}"
    )


def _constraint_signature(spec: FieldSpec) -> tuple[object, ...]:
    """The declaration's load-relevant constraints, independent of display.

    Masking is off so two declarations that differ only in sensitivity still
    compare equal (and are tightened instead of rejected), while two that
    genuinely constrain the value differently compare unequal. Display choices
    never reach the comparison: inline validator identity is checked in
    ``_reject_incompatible``, decorator hook chains and path options are
    compared structurally here, and effective strip patterns include their flags.
    The path options compare in their load-behaviour form: `require_file` and
    `require_dir` imply existence, so an explicit `require_exists` beside either
    kind flag reconciles with a plain kind flag declaration, while any differing
    resolution or kind requirement still fails closed. Comparing them here also
    keeps an inert legacy option on a non-`Path` declaration a mismatch, because
    the rendered constraints only name path options on annotations that use them.
    Required-section activation compares by nesting depth only, so one section
    class mounted under different attribute names still merges. Nothing here
    reaches the output; the raised error names dimensions only.
    """
    strip = spec.field_info.strip
    effective_strip = spec.strip_strings if strip is None else strip
    strip_signature = (
        (effective_strip.pattern, effective_strip.flags)
        if isinstance(effective_strip, re.Pattern)
        else effective_strip
    )
    path_signature = (
        spec.field_info.resolve_path,
        spec.field_info.resolve_relative_to,
        spec.field_info.require_exists
        or spec.field_info.require_file
        or spec.field_info.require_dir,
        spec.field_info.require_file,
        spec.field_info.require_dir,
    )
    constraint_entries = _format_constraint_entries(
        spec.field_info,
        False,
        spec.field_type,
        spec.strip_strings,
        required_section_activation=(),
        include_validators=False,
        mask_sensitive=False,
    )
    return (
        len(spec.required_section_activation),
        *path_signature,
        tuple(spec.field_info.before_validators),
        tuple(spec.field_info.after_validators),
        strip_signature,
        # An Enum's automatic choices are derived from its annotation, which
        # `_canonical_type()` already compares. Their display order follows
        # Literal arm order and is not a load-relevant constraint difference.
        *(entry for entry in constraint_entries if not entry.startswith("choices: ")),
    )


def _choices_are_equivalent(first: list[Any] | None, second: list[Any] | None) -> bool:
    """Compare ordered choices with the loader's secret-unwrapping semantics.

    Redacted rendering hides genuine differences between secret choices, while
    direct list equality would reject a plain string and a ``SecretStr`` that
    the loader treats as the same choice. Only the comparison result is used;
    choice values never reach conflict diagnostics.
    """
    if first is None or second is None:
        return first is second
    return len(first) == len(second) and all(
        _matches_choice(_unwrap_secret(left), _unwrap_secret(right))
        for left, right in zip(first, second, strict=True)
    )


def _ownership_note(
    first_block: _EnvExampleBlock,
    first: _DescribedLeaf,
    group: Sequence[tuple[_EnvExampleBlock, _DescribedLeaf]],
    labels: Mapping[type, str],
) -> str | None:
    """Name the other classes or same-class fields that declare the retained variable.

    A later occurrence inside the retained entry's own block is named by the
    section class that declares it — or by ``ClassName.field_name`` when a
    distinct second field on the same section class resolves to the same env
    var. One reached through another config root is named by that root instead,
    because the variable then appears nowhere in the other root's block — the
    block may not list it at all, or may have been pruned once every one of its
    fields was deduplicated away — so the note is the reader's only trace of it.
    A repeated mount of the same declaration (same section class and field name)
    inside the same block adds nothing. A later declaration that made the entry
    required is marked as such, because that is why the retained entry has no
    commented default.
    """
    other_owners: dict[tuple[type[Any], str | None], bool] = {}
    for block, leaf in group[1:]:
        if block is first_block:
            if leaf.spec.section_cls is first.spec.section_cls:
                if leaf.spec.field_name == first.spec.field_name:
                    continue
                owner_key: tuple[type[Any], str | None] = (
                    leaf.spec.section_cls,
                    leaf.spec.field_name,
                )
            else:
                owner_key = (leaf.spec.section_cls, None)
        else:
            owner_key = (block.config_cls, None)
        promoted = not first.spec.required and leaf.spec.required
        other_owners[owner_key] = other_owners.get(owner_key, False) or promoted
    if not other_owners:
        return None
    others = []
    for (owner_cls, field_name), promoted in other_owners.items():
        name = labels[owner_cls] if field_name is None else f"{labels[owner_cls]}.{field_name}"
        others.append(f"{name} (required)" if promoted else name)
    return f"Also used by: {', '.join(others)}"


def _annotate_fallback_aliases(
    blocks: Sequence[_EnvExampleBlock], labels: Mapping[type, str]
) -> None:
    """Note where a retained primary variable is another entry's fallback alias.

    ``A`` may declare ``DB_URL`` with fallback ``DATABASE_URL`` while ``B``
    declares ``DATABASE_URL`` as its own primary. Both stay separate primary
    entries — one assignment each, so the file has no duplicate keys — and the
    second names the coupling so a reader knows why the two are related.
    """
    owners: dict[str, tuple[str, str]] = {}
    for block in blocks:
        for field in block.fields:
            for alias in field.spec.field_info.fallback_aliases:
                owners.setdefault(alias, (field.spec.env_var, labels[field.spec.section_cls]))

    for block in blocks:
        for field in block.fields:
            coupled = owners.get(field.spec.env_var)
            if coupled is not None:
                primary, owner = coupled
                field.notes.append(f"Fallback alias for {primary} in {owner}")


def _class_labels(classes: Iterable[type[Any]]) -> dict[type[Any], str]:
    """Map each declaring class to the name a note or error uses for it.

    Plain ``__name__`` is kept whenever it is unique across the rendered
    classes. Distinct classes that collide on ``__name__`` escalate to
    ``__qualname__``, and classes whose ``__qualname__`` still collides (such
    as module-level classes with the same name in different modules) qualify
    with ``__module__``.
    """
    distinct = list(dict.fromkeys(classes))
    name_counts = Counter(cls.__name__ for cls in distinct)
    qualname_counts = Counter(cls.__qualname__ for cls in distinct)
    result: dict[type[Any], str] = {}
    for cls in distinct:
        if name_counts[cls.__name__] == 1:
            result[cls] = cls.__name__
        elif qualname_counts[cls.__qualname__] == 1:
            result[cls] = cls.__qualname__
        else:
            result[cls] = (
                f"{cls.__module__}.{cls.__qualname__}" if cls.__module__ else cls.__qualname__
            )
    return result


def _join_names(names: Sequence[str]) -> str:
    """Join names as "A, B and C" for a human-readable conflict report."""
    if len(names) == 1:
        return names[0]
    return f"{', '.join(names[:-1])} and {names[-1]}"
