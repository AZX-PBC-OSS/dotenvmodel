"""Configuration description and documentation utilities.

Public API:
    - describe_single: Generate docs for a single config class
    - describe_configs: Generate docs for multiple config classes
    - generate_env_example: Convenience wrapper for .env.example generation
    - FieldDescription: The immutable, formatted field row every renderer receives
    - OutputFormat: The literal set of supported output formats
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal, assert_never, get_args

from dotenvmodel.describe.env_example import render_env_example
from dotenvmodel.describe.formatters import FieldDescription as FieldDescription
from dotenvmodel.describe.formatters import _describe_class_leaves, describe_class
from dotenvmodel.describe.renderers import (
    build_json_data,
    render_dotenv,
    render_html,
    render_json,
    render_markdown,
    render_table,
    validate_heading_level,
    validate_markdown_layout,
)
from dotenvmodel.loading import _require_bool, _require_optional_bool

if TYPE_CHECKING:
    from dotenvmodel.config import DotEnvConfig

OutputFormat = Literal["table", "markdown", "json", "html", "dotenv"]

# Runtime membership set derived from the public literal so the guard cannot
# drift from the supported format annotation.
_SUPPORTED_FORMATS: frozenset[str] = frozenset(get_args(OutputFormat))

# Formats that render every value in full unless truncation is forced. Table
# and markdown get bounded rendering by default to keep prose readable.
_FULL_VALUE_FORMATS = ("json", "dotenv", "html")

# Formats that have somewhere to put grouped section headings.
_GROUPED_FORMATS = ("markdown", "dotenv")


def _validate_output_format(output_format: object) -> None:
    """Reject an unsupported output format before any schema walk or file I/O.

    A non-string value is reported by type name only, because a mistyped
    argument may be a mapping that holds real values.
    """
    if not isinstance(output_format, str):
        raise ValueError(f"Unknown output_format: {type(output_format).__name__}")
    if output_format not in _SUPPORTED_FORMATS:
        raise ValueError(f"Unknown output_format: {output_format!r}")


def _resolve_truncate(output_format: OutputFormat, truncate: bool | None) -> bool:
    """Resolve the ``truncate`` knob for *output_format*.

    ``None`` keeps the historical per-format default; an explicit value wins
    in every format.
    """
    if truncate is not None:
        return truncate
    return output_format not in _FULL_VALUE_FORMATS


def _validate_layout(
    output_format: OutputFormat, heading_level: int, group_by_section: bool
) -> None:
    """Reject layout options the requested format cannot honour.

    ``group_by_section`` is a real layout only where section headings exist
    (markdown and dotenv). Accepting it for, say, a table and silently
    ignoring it would make the option's effect depend on a sibling argument.
    Markdown's heading rules live in the renderer, so a direct
    ``render_markdown()`` call is validated identically.
    """
    if group_by_section and output_format not in _GROUPED_FORMATS:
        raise ValueError(
            "group_by_section is only supported for markdown and dotenv output, "
            f"not {output_format!r}"
        )
    if output_format == "markdown":
        validate_markdown_layout(heading_level, group_by_section)
    else:
        validate_heading_level(heading_level)


def _validate_config_class(entry: object, *, parameter: str, single: bool) -> type[DotEnvConfig]:
    """Validate one concrete ``DotEnvConfig`` subclass, naming only its type.

    ``parameter`` and ``single`` shape the message for the calling entry point.
    A mistyped entry may be a mapping that holds real values, so the message
    never includes the value or its repr.
    """
    # Function-local import: config.py imports this module lazily from its
    # describe methods, so a module-level config import here would be circular.
    from dotenvmodel.config import DotEnvConfig

    subject = parameter if single else f"{parameter} entries"
    if not isinstance(entry, type) or not issubclass(entry, DotEnvConfig):
        expected = "a DotEnvConfig subclass" if single else "DotEnvConfig subclasses"
        raise TypeError(f"{subject} must be {expected}, got {type(entry).__name__}")
    if entry is DotEnvConfig:
        concrete = (
            "a concrete DotEnvConfig subclass" if single else "concrete DotEnvConfig subclasses"
        )
        raise TypeError(
            f"{subject} must be {concrete}, not DotEnvConfig itself, which declares no fields"
        )
    return entry


def _resolve_config_classes(
    config_classes: object,
    *,
    parameter: str,
    allow_single: bool,
) -> tuple[type[DotEnvConfig], ...]:
    """Validate and normalise a config class or a sequence of them.

    Runs before any rendering or file I/O, so a bad entry can never leave a
    half-written file behind. ``parameter`` names the calling argument in error
    messages. Messages carry type names only: a mistyped entry may be a mapping
    that holds real values.
    """
    raw_entries: tuple[object, ...]
    if allow_single and isinstance(config_classes, type):
        raw_entries = (config_classes,)
    elif isinstance(config_classes, (str, bytes, bytearray)) or not isinstance(
        config_classes, Sequence
    ):
        expected = (
            "a DotEnvConfig subclass or a sequence of them"
            if allow_single
            else "a sequence of DotEnvConfig subclasses"
        )
        raise TypeError(f"{parameter} must be {expected}, got {type(config_classes).__name__}")
    else:
        raw_entries = tuple(config_classes)
    return tuple(
        _validate_config_class(entry, parameter=parameter, single=False) for entry in raw_entries
    )


def describe_single(
    config_cls: type[DotEnvConfig],
    output_format: OutputFormat = "table",
    output: str | Path | None = None,
    line_ending: str | None = None,
    *,
    truncate: bool | None = None,
    recursive: bool = True,
    heading_level: int = 2,
    group_by_section: bool = False,
    include_validators: bool = True,
) -> str:
    """Generate documentation for a single config class.

    Args:
        config_cls: The concrete DotEnvConfig subclass to describe
        output_format: Output format - "table" (default), "markdown", "json", "html", or "dotenv"
        output: Optional file path to save the output to
        line_ending: Line ending to use. If None, uses platform default (os.linesep)
        truncate: Whether to truncate long values, descriptions, and
            constraints. `None` (the default) preserves the per-format
            default (truncated for table/markdown, full for json/dotenv/html);
            `True` forces truncation; `False` renders full values everywhere.
            A declared `Field(example=...)` is never truncated by this flag:
            only the ASCII table caps the example column at its width, and
            `False` removes even that cap.
        recursive: Whether to descend into nested `DotEnvConfig` fields
            (default `True`), emitting one row per nested leaf.
        heading_level: Root Markdown heading depth, 1-6 (default 2). Only
            affects `markdown` output; out-of-range or non-int values are
            rejected in every format.
        group_by_section: Group rendered fields by their nested section,
            emitting a heading per section in `markdown` output and a
            `# Section: <dotted>` banner in `dotenv` output. Only changes
            output with `recursive=True`; with `recursive=False` there are no
            nested leaves to group. Only supported for those two formats.
        include_validators: Whether `validator=<name>` entries appear in the
            constraints column. `False` hides internal hook names from the
            generated documentation.

    Returns:
        Formatted string describing the configuration

    Raises:
        TypeError: If `config_cls` is not a concrete `DotEnvConfig` subclass,
            `heading_level` is not an `int`, or any boolean option
            (`truncate` when not None, `recursive`, `group_by_section`,
            `include_validators`) is not a `bool`. Boolean options are checked
            before format, layout, schema walk, factory calls, or output
            writes; `config_cls` is checked before the schema walk, factory
            calls, or output writes.
        ValueError: If output_format is not recognized, `heading_level` is
            outside 1-6, `group_by_section` is requested for a format without
            section headings, or a Markdown grouping would exceed level 6. An
            unrecognized format is rejected before layout validation, the
            schema walk, factory calls, or output writes.
        TypeAliasResolutionError: If a field annotation contains a type alias
            that cannot be expanded

    Example:
        ```python
        AppConfig.describe(output_format="markdown", output="docs/config.md")
        # Lossless dotenv view (documents every declaration without deduplicating);
        # use AppConfig.generate_env_example(output=".env.example") to generate a template.
        AppConfig.describe(output_format="dotenv")
        ```
    """
    truncate = _require_optional_bool(truncate, "truncate")
    recursive = _require_bool(recursive, "recursive")
    group_by_section = _require_bool(group_by_section, "group_by_section")
    include_validators = _require_bool(include_validators, "include_validators")
    _validate_output_format(output_format)
    _validate_layout(output_format, heading_level, group_by_section)
    config_cls = _validate_config_class(config_cls, parameter="config_cls", single=True)
    line_ending = line_ending if line_ending is not None else os.linesep

    resolved_truncate = _resolve_truncate(output_format, truncate)
    if output_format == "dotenv":
        # Dotenv extraction differs from display extraction (wire-form
        # defaults), so the shared block helper owns it. Extracting here too
        # would walk the schema twice and repeat factory side effects.
        result = _render_dotenv_block(
            config_cls,
            line_ending=line_ending,
            truncate=resolved_truncate,
            recursive=recursive,
            include_validators=include_validators,
            group_by_section=group_by_section,
        )
    else:
        class_name, prefix, fields = describe_class(
            config_cls,
            truncate=resolved_truncate,
            recursive=recursive,
            include_validators=include_validators,
        )
        if output_format == "table":
            result = render_table(
                class_name, prefix, fields, line_ending, truncate=resolved_truncate
            )
        elif output_format == "markdown":
            result = render_markdown(
                class_name,
                prefix,
                fields,
                line_ending,
                heading_level=heading_level,
                group_by_section=group_by_section,
            )
        elif output_format == "json":
            result = render_json(class_name, prefix, fields, line_ending)
        elif output_format == "html":
            result = render_html(class_name, prefix, fields, line_ending)
        else:
            assert_never(output_format)  # pragma: no cover - guarded by _validate_output_format

    if output:
        Path(output).write_text(result, encoding="utf-8", newline="")

    return result


def describe_configs(
    config_classes: Sequence[type[DotEnvConfig]],
    output_format: OutputFormat = "table",
    output: str | Path | None = None,
    line_ending: str | None = None,
    *,
    truncate: bool | None = None,
    recursive: bool = True,
    heading_level: int = 2,
    group_by_section: bool = False,
    include_validators: bool = True,
) -> str:
    """Generate documentation for multiple config classes.

    Args:
        config_classes: The concrete DotEnvConfig subclasses to describe, as
            any sequence (a list, tuple, or custom `Sequence`); entries are
            validated before rendering or file I/O, read in order, and the
            sequence is not modified
        output_format: Output format - "table", "markdown", "json", "html", or "dotenv"
        output: Optional file path to save the output to
        line_ending: Line ending to use. If None, uses platform default
        truncate: Whether to truncate long values, descriptions, and
            constraints (see `describe_single()`; a declared `Field(example=...)`
            stays full in every format and the ASCII table only caps the column
            it renders into)
        recursive: Whether to descend into nested `DotEnvConfig` fields
            (see `describe_single()`)
        heading_level: Root Markdown heading depth, 1-6 (see `describe_single()`)
        group_by_section: Group each configuration's fields by nested section
            (see `describe_single()`)
        include_validators: Whether `validator=<name>` entries appear in the
            constraints column (see `describe_single()`)

    Returns:
        Formatted string describing all configurations, or
        `"No configuration classes provided."` when validation passes and
        the sequence is empty

    Raises:
        TypeError: If `config_classes` is not a sequence of concrete
            `DotEnvConfig` subclasses, `heading_level` or any boolean option
            (`truncate` when not None, `recursive`, `group_by_section`,
            `include_validators`) has the wrong type. Boolean options are
            checked even for an empty `config_classes` sequence; boolean and
            class validation run before any rendering, factory calls, or
            output writes.
        ValueError: If output_format is not recognized or a layout option is
            not supported by it. An unrecognized format is rejected before
            layout validation, the empty-sequence shortcut, the schema walk,
            factory calls, or output writes.
        TypeAliasResolutionError: If a field annotation contains a type alias
            that cannot be expanded

    Example:
        ```python
        describe_configs([AppConfig, DatabaseConfig], output_format="markdown",
                         output="docs/configuration.md")
        ```
    """
    truncate = _require_optional_bool(truncate, "truncate")
    recursive = _require_bool(recursive, "recursive")
    group_by_section = _require_bool(group_by_section, "group_by_section")
    include_validators = _require_bool(include_validators, "include_validators")
    _validate_output_format(output_format)
    _validate_layout(output_format, heading_level, group_by_section)
    config_classes = _resolve_config_classes(
        config_classes, parameter="config_classes", allow_single=False
    )
    if not config_classes:
        return "No configuration classes provided."

    line_ending = line_ending if line_ending is not None else os.linesep

    if output_format == "json":
        resolved_truncate = _resolve_truncate(output_format, truncate)
        results = []
        for cls in config_classes:
            class_name, prefix, fields = describe_class(
                cls,
                truncate=resolved_truncate,
                recursive=recursive,
                include_validators=include_validators,
            )
            results.append(build_json_data(class_name, prefix, fields))
        result = json.dumps(results, indent=2)
        if line_ending != "\n":
            result = result.replace("\n", line_ending)
    else:
        sections = [
            describe_single(
                cls,
                output_format=output_format,
                line_ending=line_ending,
                truncate=truncate,
                recursive=recursive,
                heading_level=heading_level,
                group_by_section=group_by_section,
                include_validators=include_validators,
            )
            for cls in config_classes
        ]

        if output_format == "table":
            separator = line_ending + line_ending
        elif output_format in ("markdown", "html"):
            separator = line_ending + line_ending + "---" + line_ending + line_ending
        else:
            separator = line_ending + line_ending
        result = separator.join(sections)

    if output:
        Path(output).write_text(result, encoding="utf-8", newline="")

    return result


def generate_env_example(
    config_cls: type[DotEnvConfig] | Sequence[type[DotEnvConfig]],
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
    """Generate a .env.example file for one or more configuration classes.

    A single class renders like ``describe(output_format="dotenv")`` with the
    same defaults when every primary env var is declared once and no
    fallback-alias coupling annotations apply, so the two entry points cannot
    drift. The deliberate difference is reconciliation: duplicate primary
    declarations are merged here and primary keys that also act as another
    field's fallback alias are annotated with that coupling, while
    ``describe()`` stays lossless and documents every declaration without
    reconciliation notes. A sequence renders each class's block in order,
    separated by one blank line, which lets an application with several config
    roots ship one template.

    A primary environment variable that several declarations share is written
    once, wherever it first appears: the same nested section reused by two
    roots, two services that both declare `DATABASE_URL`, or two fields of one
    flattened config that resolve to the same name. Compatible declarations
    reconcile into one entry — the safest of their sensitivities and
    requirednesses wins, and an `# Also used by:` comment names every other
    class that declares it, a second config root included even when
    deduplication pruned its block — so copying the template to `.env` produces
    no duplicate keys. A variable that is another entry's fallback alias stays a
    separate primary entry and is annotated as that alias. Declarations that
    disagree on type, constraints, separator, fallback aliases, or a
    comparable default fail closed instead.

    Args:
        config_cls: One `DotEnvConfig` subclass, or a sequence of them.
            Every entry is validated before any rendering or file I/O; an
            empty sequence returns an empty string.
        output: Optional file path to save the .env.example to
        recursive: Whether to descend into nested `DotEnvConfig` fields
            (default `True`), emitting each nested leaf's real env var.
        line_ending: Line ending to use. If None, uses platform default.
        comment_required: Render required fields' value lines commented out
            (`# VAR=`) instead of active (`VAR=`).
        include_header: Whether to emit the `# Configuration for ...` banner.
        include_descriptions: Whether field description comments appear above
            each variable. Type and constraint comments are always emitted.
        include_examples: Whether generic and author-declared `# Example:`
            hint lines appear. A sensitive field's masked placeholder value
            line (e.g. `# API_KEY=your_secret_here`) is kept either way, so
            disabling examples never reveals secret material.
        include_validators: Whether `validator=<name>` entries appear in the
            constraints comment.
        group_by_section: Emit a `# Section: <dotted>` banner before each
            nested section. Only has an effect with `recursive=True`; with
            `recursive=False` there are no nested leaves to group.

    Returns:
        .env.example file content as a string

    Raises:
        TypeError: If `config_cls` is not a `DotEnvConfig` subclass or a
            sequence of them, an entry is not a concrete subclass, or any
            boolean option (`recursive`, `comment_required`, `include_header`,
            `include_descriptions`, `include_examples`, `include_validators`,
            `group_by_section`) is not a `bool`.
        ValueError: If two compatible-looking declarations of one env var
            disagree on a dimension that cannot be reconciled. Raised before
            `output` is written, and the message names only the variable, the
            declaring classes or fields, and the differing dimensions.
        TypeAliasResolutionError: If a field annotation contains a type alias
            that cannot be expanded

    Example:
        ```python
        AppConfig.generate_env_example(output=".env.example")
        generate_env_example([AppConfig, DatabaseConfig],
                             output=".env.example", comment_required=True)
        ```
    """
    config_classes = _resolve_config_classes(config_cls, parameter="config_cls", allow_single=True)
    recursive = _require_bool(recursive, "recursive")
    comment_required = _require_bool(comment_required, "comment_required")
    include_header = _require_bool(include_header, "include_header")
    include_descriptions = _require_bool(include_descriptions, "include_descriptions")
    include_examples = _require_bool(include_examples, "include_examples")
    include_validators = _require_bool(include_validators, "include_validators")
    group_by_section = _require_bool(group_by_section, "group_by_section")
    resolved_line_ending = line_ending if line_ending is not None else os.linesep

    result = render_env_example(
        config_classes,
        line_ending=resolved_line_ending,
        recursive=recursive,
        comment_required=comment_required,
        include_header=include_header,
        include_descriptions=include_descriptions,
        include_examples=include_examples,
        include_validators=include_validators,
        group_by_section=group_by_section,
    )

    if output:
        Path(output).write_text(result, encoding="utf-8", newline="")

    return result


def _render_dotenv_block(
    config_cls: type[DotEnvConfig],
    *,
    line_ending: str,
    truncate: bool,
    recursive: bool,
    include_validators: bool = True,
    group_by_section: bool = False,
) -> str:
    """Describe one class and render its `.env.example` dotenv block.

    The single extraction-plus-rendering primitive behind
    ``describe(output_format="dotenv")``, so the describe path renders each
    class through the same extraction `.env.example` generation uses. The
    describe path always keeps `render_dotenv()`'s defaults for the formatting
    controls `.env.example` generation can change.
    """
    class_name, prefix, leaves = _describe_class_leaves(
        config_cls,
        truncate=truncate,
        recursive=recursive,
        dotenv=True,
        include_validators=include_validators,
    )
    return render_dotenv(
        class_name,
        prefix,
        [leaf.description for leaf in leaves],
        line_ending,
        group_by_section=group_by_section,
    )
