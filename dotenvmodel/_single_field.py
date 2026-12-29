"""Single-field lookup: resolve one leaf of a schema without a full load.

`load_field()` and `load_field_with_source()` resolve exactly one leaf, and both
run through the engine here:

- `_leaf_spec()` is the fail-fast path lookup, backed by the one schema walk
  (`leaf_fields(recursive=True)`) that describes the leaves `load()` reads, so a
  typo fails the same way whatever the environment or `env_dir` looks like.
  `_unknown_leaf_path_error()` turns a miss into an actionable diagnostic that
  names the public method the caller used.
- `_names_section_container()` and `_enclosing_section_chain()` supply the
  context the lookup needs: whether a path names a nested section rather than a
  value, and the ancestor class chain an inherited section policy resolves
  against.
- `_load_field()` validates its boundary arguments, reads the dotfile layer,
  resolves the winning external value, and processes the leaf on the section
  that declares it.

`read_layer()` is an explicit argument rather than a module import:
`DotEnvConfig._load_field()` passes this package's live `_layer_for`, which
keeps `dotenvmodel.config.read_env_files` the single patch point for dotfile
reads without this module importing `dotenvmodel.config` at runtime. It also
receives the caller's `environ` mapping, so a layer's `${VAR}` references
resolve against that mapping instead of the process environment.
`DotEnvConfig` and `FieldSource` are imported only under ``TYPE_CHECKING`` for
the same reason.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

from dotenvmodel._field_pipeline import _resolve_environ_input
from dotenvmodel._hooks import _raise_collected
from dotenvmodel._overrides import nested_section_class
from dotenvmodel._schema import (
    FieldSpec,
    _resolve_parent_policies,
    leaf_fields,
    resolve_section_policies,
)
from dotenvmodel.exceptions import MultipleValidationErrors, ValidationError
from dotenvmodel.loading import (
    DotenvLayer,
    LoadParams,
    _require_bool,
    _require_optional_bool,
    _validate_dotenv_layer,
    _validate_dotenv_layer_conflict,
    _validate_environ,
    _validate_environ_conflict,
    _validate_load_params,
    resolve_env_dir,
    resolve_env_name,
    resolve_load_params,
)

if TYPE_CHECKING:
    from dotenvmodel.config import DotEnvConfig, FieldSource


class _LayerReader(Protocol):
    """Reads the merged dotfile layer for one resolved set of parameters.

    `DotEnvConfig._load_field()` passes this package's live `_layer_for`, which
    keeps `dotenvmodel.config.read_env_files` the single patch point for
    dotfile reads. When *environ* is not None the reader must resolve the
    layer's `${VAR}` references against it instead of the process environment.
    """

    def __call__(
        self, params: LoadParams, environ: Mapping[str, str] | None = None, /
    ) -> DotenvLayer: ...


def _leaf_spec(
    cls: type[DotEnvConfig], field_name: str, *, method_name: str = "load_field"
) -> FieldSpec:
    """Resolve a Python field path to the schema leaf it names.

    The single-field engine's fail-fast lookup, backed by the one schema walk
    (`leaf_fields(recursive=True)`) that describes the leaves `load()` reads.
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
    specs = list(leaf_fields(cls, recursive=True, include_nested_sections=False))
    for spec in specs:
        if spec.dotted_name == field_name:
            return spec
    raise _unknown_leaf_path_error(cls, field_name, specs, method_name=method_name)


def _unknown_leaf_path_error(
    cls: type[DotEnvConfig],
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


def _names_section_container(cls: type[DotEnvConfig], field_name: str) -> bool:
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
    cls: type[DotEnvConfig], field_path: tuple[str, ...]
) -> tuple[type[DotEnvConfig], ...]:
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


def _load_field(
    cls: type[DotEnvConfig],
    field_name: str,
    *,
    read_layer: _LayerReader,
    env: str | None = None,
    override: bool | None = None,
    env_dir: Path | str | None = None,
    read_dotfiles: bool | None = None,
    read_environ: bool | None = None,
    load_local: bool | None = None,
    params: LoadParams | None = None,
    dotenv_layer: DotenvLayer | None = None,
    environ: Mapping[str, str] | None = None,
    validate: bool = True,
    require_explicit: bool = False,
    method_name: str = "load_field",
) -> tuple[Any, FieldSource]:
    """Shared single-field engine behind `load_field()` and `load_field_with_source()`.

    Args:
        cls: The config class whose leaf is resolved.
        field_name: The leaf's Python field path; see `_leaf_spec()`.
        read_layer: Reads the merged dotfile layer for resolved parameters.
            Injected so the facade keeps `dotenvmodel.config.read_env_files`
            the single patch point for dotfile reads.
        env: Same as `DotEnvConfig.load_field()`.
        override: Same as `DotEnvConfig.load_field()`.
        env_dir: Same as `DotEnvConfig.load_field()`.
        read_dotfiles: Same as `DotEnvConfig.load_field()`.
        read_environ: Same as `DotEnvConfig.load_field()`.
        load_local: Same as `DotEnvConfig.load_field()`.
        params: Same as `DotEnvConfig.load_field()`.
        dotenv_layer: Same as `DotEnvConfig.load_field()`.
        environ: Same as `DotEnvConfig.load_field()`.
        validate: Same as `DotEnvConfig.load_field()`.
        require_explicit: Same as `DotEnvConfig.load_field()`.
        method_name: The public method the caller used, so a path error names
            the method that was actually called.

    Returns:
        The coerced, validated value and the `FieldSource` that supplied it.

    Invariants:
        - Boundary validation (`params`, `dotenv_layer`, `environ`,
          `require_explicit`, explicit `read_dotfiles=False` vs
          `dotenv_layer`, and explicit `read_environ=False` vs `environ`) runs
          before the schema walk and before any filesystem I/O, never echoing
          values.
        - Every knob merges across four tiers (explicit > `params` > ambient
          > default), always validating `env` via `resolve_load_params()`
          with `cls.env_selector_var`. One combination is fully hermetic
          instead: with no *params* record, an explicit `read_dotfiles=False`,
          and a supplied *environ* mapping the caller has named every source
          the lookup reads, so the ambient control knobs (`ENV`, the class's
          `env_selector_var`, `DOTENV_DIR`, `DOTENV_OVERRIDE`,
          `DOTENV_LOAD_LOCAL`, `DOTENV_READ_DOTFILES`, `DOTENV_READ_ENVIRON`)
          are never consulted. Explicit `env` and `env_dir` still validate,
          and the unset knobs take their documented defaults (`env="dev"`,
          `env_dir=Path.cwd()`, `override=False`, `read_environ=True`,
          `load_local` off in the `"test"` environment).
        - A supplied *dotenv_layer* bypasses *read_layer* completely and is
          consumed verbatim; a recorded or ambient `read_dotfiles=False`
          never suppresses it. A supplied *environ* is a value source in its
          own right: it beats a recorded or ambient `read_environ=False`, and
          only an explicit `read_environ=False` contradicts it.
        - `_leaf_spec()` only returns leaf fields, so `processed.source` is
          always a concrete `FieldSource` (`"environ"`, `"dotenv"`, or
          `"default"`).
    """
    _validate_load_params(params)
    _validate_dotenv_layer(dotenv_layer)
    # The mapping's values are read here, so they are checked too; every guard
    # reports type names only, because the mapping may hold real secrets.
    _validate_environ(environ, check_values=True)
    _require_optional_bool(override, "override")
    _require_optional_bool(read_dotfiles, "read_dotfiles")
    _require_optional_bool(read_environ, "read_environ")
    _require_optional_bool(load_local, "load_local")
    _require_bool(validate, "validate")
    _require_bool(require_explicit, "require_explicit")
    _validate_dotenv_layer_conflict(read_dotfiles, dotenv_layer)
    _validate_environ_conflict(read_environ, environ)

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
    if environ is not None:
        # Likewise an explicit mapping is its own source: it beats a recorded
        # or ambient `read_environ=False` (including an empty mapping, which
        # supplies nothing and must never fall back to the process
        # environment). Only the explicit `False` above contradicts it.
        read_environ = True
    if params is None and read_dotfiles is False and environ is not None:
        # Hermetic lookup: the caller named every source the field reads —
        # no dotfiles, one explicit mapping — so the ambient control knobs
        # are never consulted: a hostile `ENV` or `DOTENV_DIR` cannot break,
        # warn on, or steer the resolution. Strict `is None` checks keep an
        # explicit argument (including `env=""` and `env_dir=""`) on its
        # validating resolver, and unset knobs take their documented
        # defaults. A *params* record must not take this branch: it is
        # merged into the keywords above, and `resolve_load_params()` then
        # sees only fully resolved, already-hermetic values.
        resolved_env = resolve_env_name(env) if env is not None else "dev"
        resolved = LoadParams(
            env=resolved_env,
            override=False if override is None else override,
            env_dir=resolve_env_dir(env_dir) if env_dir is not None else Path.cwd(),
            read_dotfiles=False,
            read_environ=True,
            load_local=(resolved_env.lower() != "test") if load_local is None else load_local,
        )
    else:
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
    layer = dotenv_layer if dotenv_layer is not None else read_layer(resolved, environ)
    env_var_name, raw_value, raw_source = _resolve_environ_input(
        spec.env_vars,
        spec.field_info,
        dotenv_layer=layer,
        override=resolved.override,
        read_environ=resolved.read_environ,
        environ=environ,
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
            environ=environ,
            section_policies=resolve_section_policies(
                spec.section_cls, _resolve_parent_policies(chain)
            ),
            parent_section_chain=chain,
            section_ancestors=(*chain, spec.section_cls),
            # A relative Path anchors to the parameters this lookup resolved,
            # never to the base directory of a supplied layer: a snapshot may
            # have been read from another directory in another process.
            path_base_dir=resolved.env_dir,
        )
    except ValidationError as error:
        # Reuse the load pipeline's single-error boundary so an already
        # masked sensitive failure keeps its detached chain and the
        # specific error type reaches the caller unchanged.
        _raise_collected([error])
        # _raise_collected always raises for a non-empty list; this is the
        # terminal statement the type checker needs to see.
        raise  # pragma: no cover
    except MultipleValidationErrors as error:
        if error.errors:
            _raise_collected(error.errors)
        raise
    # `_leaf_spec()` only ever returns a leaf, and a leaf always records its
    # source; the `None` case belongs to section containers.
    if processed.source is None:  # pragma: no cover - leaf invariant
        raise RuntimeError(f"Leaf field {spec.dotted_name!r} resolved without provenance")
    return processed.value, processed.source
