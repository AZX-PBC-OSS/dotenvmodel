"""Expansion of PEP 695 and ``typing_extensions`` type aliases.

A ``type X = ...`` statement (or an equivalent ``typing_extensions.TypeAliasType``)
creates a ``TypeAliasType`` object. ``get_origin``/``get_args`` introspection,
``isinstance`` and ``issubclass`` cannot see through one, so every dotenvmodel
path that inspects a field annotation — coercion, sensitive-type detection,
optionality, the schema walk, and describe rendering — expands aliases through
this module first. An aliased annotation then behaves exactly like the
annotation it stands for.

Expansion uses only public typing APIs (``__value__``, ``__type_params__``,
subscription, ``get_origin``/``get_args``) and imports only
:class:`dotenvmodel.exceptions.TypeAliasResolutionError` from the package.
That keeps it usable from ``types.py`` without the circular import that
previously forced a function-local import there.

``Json[...]`` is a runtime class rather than a typing alias: it has no typing
origin, so it is never fully expanded here. Its payload is still substituted
when it appears in an alias body (``type JsonShape[T] = Json[T]``), keeping
the payload opaque so a recursive payload alias remains usable;
``types._json_inner_type`` unwraps that payload shallowly with
:func:`unwrap_type_alias`.
"""

import collections.abc
import types
from collections.abc import Callable
from functools import reduce
from operator import or_
from typing import (
    Annotated,
    Any,
    Concatenate,
    Final,
    ForwardRef,
    Literal,
    TypeAliasType,
    TypeVarTuple,
    Union,
    get_args,
    get_origin,
)

# The ``typing_extensions`` class is a distinct type from ``typing.TypeAliasType``
# on Python 3.12-3.14, so both must be imported; UP035 assumes they are aliases.
from typing_extensions import TypeAliasType as _TypingExtensionsTypeAliasType  # noqa: UP035
from typing_extensions import TypeForm

from dotenvmodel.exceptions import TypeAliasResolutionError as TypeAliasResolutionError

# ``typing.TypeAliasType`` (3.12+) and the ``typing_extensions`` backport are
# distinct classes, so an annotation may be an instance of either. Deduplicate
# in case a future typing_extensions re-exports the stdlib class.
_TYPE_ALIAS_TYPES: Final[tuple[type, ...]] = tuple(
    dict.fromkeys((TypeAliasType, _TypingExtensionsTypeAliasType))
)

# Bound on nested alias applications. A polymorphic alias such as
# ``type Grow[T] = Grow[list[T]]`` never repeats an application key, so only a
# depth bound stops it.
_MAX_ALIAS_DEPTH: Final = 32

# One alias application on the active expansion path:
# (id(alias), alias name, hashable specialization arguments).
type _AliasKey = tuple[int, str, object]

# Element types of an annotation node. ``Any`` is deliberate: these are typing
# objects whose concrete forms (TypeVar, ParamSpec, TypeAliasType, generic
# alias, forward reference string) are handled dynamically below.
type _AnnotationNode = Any


def resolve_type_aliases(field_type: object) -> Any:
    """Expand every type alias in *field_type* into its underlying annotation.

    Recurses through unions, containers, ``Annotated`` metadata wrappers, and
    ``Callable`` signatures, substituting generic alias parameters by position
    (declaration order, so reordered and repeated parameters work) and
    normalising an annotation-node ``None`` to ``NoneType``. ``Literal[...]``
    values are data and never interpreted as annotations, and a runtime
    ``Json[...]`` class keeps its payload opaque (an alias argument that lands
    in a JSON payload is substituted but not fully expanded, so a recursive
    payload alias keeps working).

    The returned type is identity-equal to *field_type* when nothing inside it
    was an alias, preserving the original ``types.UnionType`` vs
    ``typing.Union`` form.

    Args:
        field_type: The annotation to expand

    Returns:
        The annotation with every alias replaced by what it stands for.
    """
    return _resolve(field_type, ())


def unwrap_type_alias(field_type: object) -> Any:
    """Expand only the top-level alias of *field_type*, without descending.

    Chained aliases (``type A = B``) are followed to the first non-alias
    annotation, but an alias body's container arguments are left untouched.
    Callers that only need the outer shape — ``types._json_inner_type`` does —
    use this so a recursive alias such as
    ``type JsonValue = str | list[JsonValue]`` is readable without tripping the
    cycle guard that :func:`resolve_type_aliases` applies.

    Args:
        field_type: The annotation to unwrap

    Returns:
        The first non-alias annotation, or *field_type* itself.
    """
    node: _AnnotationNode = field_type
    active: tuple[_AliasKey, ...] = ()
    while True:
        application = _as_alias_application(node)
        if application is None:
            if active and isinstance(node, (str, ForwardRef)):
                raise TypeAliasResolutionError(
                    f"type alias '{active[-1][1]}' contains an unresolved forward reference {node!r}",
                    alias_chain=_chain(active),
                )
            return node
        alias, raw_args = application
        key, body, mapping = _prepare_expansion(alias, raw_args, active)
        node = _substitute(body, mapping)
        active = (*active, key)


def is_optional_type(field_type: TypeForm[Any]) -> bool:
    """True when *field_type* is a Union containing ``None``.

    Aliases are expanded first, so ``type MaybeInt = int | None`` and
    ``type MultiOpt = PostgresDsn | RedisDsn | None`` are optional while
    ``type Port = int`` and non-union generics such as
    ``Callable[[str], None]`` are not. A type whose aliases cannot be
    resolved is reported as non-optional: field discovery, validator
    ``None``-return checks, the empty-value default fallback, and collection
    empty-item handling all use this predicate, and they must never crash at
    class-definition time. Coercion reports the resolution failure itself when
    the field is loaded.
    """
    try:
        resolved = resolve_type_aliases(field_type)
    except TypeAliasResolutionError:
        return False
    origin = get_origin(resolved)
    return (origin is types.UnionType or origin is Union) and type(None) in get_args(resolved)


def unwrap_optional(field_type: TypeForm[Any]) -> Any:
    """Return the non-None member of an ``Optional[T]`` / ``T | None`` type.

    Aliases are expanded first, so ``Optional[MaybeInt]`` and
    ``type MaybeInt = int | None`` both unwrap to ``int``. Any other type is
    returned as its expanded form: only the exact ``T | None`` shape unwraps, so
    a union with no ``None`` arm — or with ``None`` next to several others —
    keeps all of its arms for the caller to interpret.

    Args:
        field_type: The field's type annotation

    Returns:
        The Optional-unwrapped type, or the expanded ``field_type`` when it is
        not a single-member Optional.

    Raises:
        TypeAliasResolutionError: If a type alias in the annotation cannot be
            expanded.
    """
    resolved = resolve_type_aliases(field_type)
    if _is_single_optional(resolved):
        return next(arg for arg in get_args(resolved) if arg is not type(None))
    return resolved


def _is_single_optional(field_type: _AnnotationNode) -> bool:
    """True for exactly ``T | None`` / ``Optional[T]``."""
    origin = get_origin(field_type)
    if origin is not types.UnionType and origin is not Union:
        return False
    args = get_args(field_type)
    return type(None) in args and sum(arg is not type(None) for arg in args) == 1


def _resolve(node: _AnnotationNode, active: tuple[_AliasKey, ...]) -> _AnnotationNode:
    """Expand every alias in *node*, carrying the aliases active on this path."""
    if node is None:
        # An alias body may be the bare ``None`` annotation node
        # (``type JustNone = None``), which means NoneType.
        return type(None)
    if active and isinstance(node, (str, ForwardRef)):
        raise TypeAliasResolutionError(
            f"type alias '{active[-1][1]}' contains an unresolved forward reference {node!r}",
            alias_chain=_chain(active),
        )
    application = _as_alias_application(node)
    if application is not None:
        alias, raw_args = application
        # Arguments are substituted into the body as written and resolved with
        # it, rather than expanded up front: an argument can be an opaque JSON
        # payload (``JsonShape[JsonValue]``) whose recursive alias must never
        # be fully expanded, and a body may ignore an argument entirely.
        key, body, mapping = _prepare_expansion(alias, raw_args, active)
        return _resolve(_substitute(body, mapping), (*active, key))

    origin = get_origin(node)
    if origin is None or origin is Literal:
        # Not an alias, not a parameterized node, or a Literal whose arguments
        # are values rather than annotations.
        return node
    args = get_args(node)
    new_args = _map_annotation_args(origin, args, lambda arg: _resolve(arg, active))
    if new_args == args:
        return node
    return _rebuild(node, origin, new_args)


def _as_alias_application(
    node: _AnnotationNode,
) -> tuple[_AnnotationNode, tuple[_AnnotationNode, ...]] | None:
    """Return ``(alias, args)`` when *node* applies a type alias, else ``None``."""
    if isinstance(node, _TYPE_ALIAS_TYPES):
        return node, ()
    origin = get_origin(node)
    if isinstance(origin, _TYPE_ALIAS_TYPES):
        return origin, get_args(node)
    return None


def _param_default(
    param: _AnnotationNode, alias_name: str, chain: tuple[str, ...]
) -> _AnnotationNode:
    """Read a PEP 696 parameter default, wrapping lazy evaluation failures."""
    try:
        return param.__default__
    except Exception as exc:
        param_name = getattr(param, "__name__", repr(param))
        raise TypeAliasResolutionError(
            f"could not evaluate default for type parameter '{param_name}' of '{alias_name}'",
            alias_chain=chain,
        ) from exc


def _prepare_expansion(
    alias: _AnnotationNode,
    args: tuple[_AnnotationNode, ...],
    active: tuple[_AliasKey, ...],
) -> tuple[_AliasKey, _AnnotationNode, dict[_AnnotationNode, _AnnotationNode]]:
    """Validate one alias application and return its key, body, and parameter map.

    Missing trailing arguments are filled from each parameter's PEP 696 default
    (``has_default()`` / ``__default__`` on Python 3.13+ and
    ``typing_extensions``), substituting earlier bound parameters into later
    defaults before binding them.

    Raises:
        TypeAliasResolutionError: If the alias is not fully parameterized, uses
            a variadic parameter, is already active on this path (a cycle), or
            exceeds :data:`_MAX_ALIAS_DEPTH`.
    """
    name = alias.__name__
    chain = (*_chain(active), name)
    params = alias.__type_params__
    if any(isinstance(param, TypeVarTuple) for param in params):
        # A variadic parameter consumes a variable number of arguments and its
        # ``Unpack[Ts]`` occurrences expand into them; rejecting it here keeps
        # that gap unmistakable instead of failing later with an arity or
        # rebuild error that names no actionable cause.
        raise TypeAliasResolutionError(
            f"variadic type alias '{name}' is not supported",
            alias_chain=chain,
        )
    if len(args) > len(params):
        raise TypeAliasResolutionError(
            f"type alias '{name}' takes {len(params)} type argument(s), got {len(args)}",
            alias_chain=chain,
        )
    bindings: dict[_AnnotationNode, _AnnotationNode] = {}
    resolved_args: list[_AnnotationNode] = []
    for index, param in enumerate(params):
        if index < len(args):
            arg = args[index]
        else:
            has_default = getattr(param, "has_default", None)
            if not (callable(has_default) and has_default()):
                if not args:
                    raise TypeAliasResolutionError(
                        f"generic type alias '{name}' must be parameterized",
                        alias_chain=chain,
                    )
                raise TypeAliasResolutionError(
                    f"type alias '{name}' takes {len(params)} type argument(s), got {len(args)}",
                    alias_chain=chain,
                )
            default_value = _param_default(param, name, chain)
            # A PEP 696 default may reference an earlier type parameter
            # (e.g. ``type Pair[A, B = A] = tuple[A, B]`` or a ParamSpec
            # default list such as ``[T, str]``).
            arg = (
                [_substitute(item, bindings) for item in default_value]
                if isinstance(default_value, list)
                else _substitute(default_value, bindings)
            )
        bindings[param] = arg
        resolved_args.append(arg)
    key: _AliasKey = (id(alias), name, _hashable_args(tuple(resolved_args)))
    if key in active:
        raise TypeAliasResolutionError(
            f"cyclic type alias '{name}'", alias_chain=chain, is_cycle=True
        )
    if len(chain) > _MAX_ALIAS_DEPTH:
        raise TypeAliasResolutionError(
            f"type alias nesting exceeds {_MAX_ALIAS_DEPTH} levels",
            alias_chain=chain,
        )
    return key, _alias_value(alias, chain), bindings


def _alias_value(alias: _AnnotationNode, chain: tuple[str, ...]) -> _AnnotationNode:
    """Read an alias's lazily evaluated body, wrapping any evaluation failure."""
    try:
        return alias.__value__
    except Exception as exc:
        # Lazy evaluation runs arbitrary author code, which may raise anything
        # (NameError for an unknown forward reference, RecursionError for a
        # pathological alias). Report it as a resolution failure for this
        # alias and keep the cause attached.
        raise TypeAliasResolutionError(
            f"could not evaluate type alias '{alias.__name__}'",
            alias_chain=chain,
        ) from exc


def _substitute(
    node: _AnnotationNode, mapping: dict[_AnnotationNode, _AnnotationNode]
) -> _AnnotationNode:
    """Replace type parameters in *node* with their specialization arguments."""
    if not mapping:
        return type(None) if node is None else node
    for param, replacement in mapping.items():
        if node is param:
            # ``None`` is a valid argument (``Maybe[None]``) and must become
            # NoneType before it is embedded in a rebuilt container.
            return type(None) if replacement is None else replacement
    if _is_runtime_json(node):
        inner_type = node.__inner_type__
        new_inner = _substitute(inner_type, mapping)
        if new_inner is inner_type:
            return node
        # ``_JsonMeta.__getitem__`` is the only way to rebuild one of these
        # classes; the result carries the substituted ``__inner_type__``.
        return node[new_inner]
    origin = get_origin(node)
    if origin is None or origin is Literal:
        return node
    args = get_args(node)
    new_args = _map_annotation_args(origin, args, lambda arg: _substitute(arg, mapping))
    if origin is Concatenate and isinstance(new_args[-1], list):
        # Specializing the ParamSpec to a parameter list flattens it into the
        # Callable's parameters; Concatenate itself cannot hold that list.
        return [*new_args[:-1], *new_args[-1]]
    if new_args == args:
        return node
    return _rebuild(node, origin, new_args)


def _is_runtime_json(node: _AnnotationNode) -> bool:
    """True for a runtime ``Json[...]`` class (see ``types._JsonMeta``).

    ``Json[T]`` is a class carrying its payload in ``__inner_type__`` and has
    no typing origin, so it needs its own substitution branch. Detected by the
    same name prefix and attribute the rest of the package uses, keeping this
    module independent of ``dotenvmodel.types``.
    """
    return (
        isinstance(node, type)
        and node.__name__.startswith("Json[")
        and hasattr(node, "__inner_type__")
    )


def _map_annotation_args(
    origin: Any, args: tuple[Any, ...], transform: Callable[[Any], Any]
) -> tuple[Any, ...]:
    """Apply *transform* to the annotation arguments of *args*, leaving data alone.

    ``Annotated`` metadata and ``Literal`` values are data. ``Callable``'s
    first argument is a parameter list (or a ``ParamSpec``/``Ellipsis``)
    rather than a single annotation, so its members are transformed
    individually.
    """
    if not args:
        return args
    if origin is Annotated:
        return (transform(args[0]), *args[1:])
    if origin is collections.abc.Callable:
        return (_map_callable_params(args[0], transform), transform(args[-1]))
    return tuple(transform(arg) for arg in args)


def _map_callable_params(
    params: _AnnotationNode, transform: Callable[[Any], Any]
) -> _AnnotationNode:
    """Transform a ``Callable`` parameter list element-wise."""
    if isinstance(params, list):
        return [transform(param) for param in params]
    return transform(params)


def _rebuild(node: _AnnotationNode, origin: Any, args: tuple[Any, ...]) -> _AnnotationNode:
    """Rebuild a parameterized annotation node with new arguments."""
    if origin is types.UnionType:
        return reduce(or_, args)
    try:
        # Dynamic rebuild of a typing/special form; ``Union[args]`` is the
        # runtime subscription form and cannot be written as ``args | ...``.
        return Union[args] if origin is Union else origin[args]  # noqa: UP007
    except TypeError as exc:
        raise TypeAliasResolutionError(
            f"cannot rebuild annotation {node!r} after resolving its type aliases",
            alias_chain=(),
        ) from exc


def _chain(active: tuple[_AliasKey, ...]) -> tuple[str, ...]:
    """Alias names on the active path, outermost first."""
    return tuple(key[1] for key in active)


def _hashable_args(args: tuple[_AnnotationNode, ...]) -> object:
    """A hashable identity for specialization arguments.

    An unhashable argument (a ``ParamSpec`` parameter list, for example) falls
    back to object identity. A pathological alias that repeats such an
    application with a freshly built equal-but-distinct argument is still
    stopped by :data:`_MAX_ALIAS_DEPTH`.
    """
    try:
        hash(args)
    except TypeError:
        return tuple(id(arg) for arg in args)
    return args
