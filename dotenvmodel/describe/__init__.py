"""Configuration description and documentation utilities.

Public API:
    - describe_single: Generate docs for a single config class
    - describe_configs: Generate docs for multiple config classes
    - generate_env_example: Convenience wrapper for .env.example generation
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from dotenvmodel.describe.formatters import FieldDescription as FieldDescription
from dotenvmodel.describe.formatters import describe_class
from dotenvmodel.describe.renderers import (
    build_json_data,
    render_dotenv,
    render_html,
    render_json,
    render_markdown,
    render_table,
)

if TYPE_CHECKING:
    from dotenvmodel.config import DotEnvConfig

OutputFormat = Literal["table", "markdown", "json", "html", "dotenv"]

# Formats that render every value in full unless truncation is forced. Table
# and markdown get bounded rendering by default to keep prose readable.
_FULL_VALUE_FORMATS = ("json", "dotenv", "html")


def _resolve_truncate(output_format: OutputFormat, truncate: bool | None) -> bool:
    """Resolve the ``truncate`` knob for *output_format*.

    ``None`` keeps the historical per-format default; an explicit value wins
    in every format.
    """
    if truncate is not None:
        return truncate
    return output_format not in _FULL_VALUE_FORMATS


def describe_single(
    config_cls: type[DotEnvConfig],
    output_format: OutputFormat = "table",
    output: str | Path | None = None,
    line_ending: str | None = None,
    *,
    truncate: bool | None = None,
    recursive: bool = True,
) -> str:
    """Generate documentation for a single config class.

    Args:
        config_cls: The DotEnvConfig subclass to describe
        output_format: Output format - "table" (default), "markdown", "json", "html", or "dotenv"
        output: Optional file path to save the output to
        line_ending: Line ending to use. If None, uses platform default (os.linesep)
        truncate: Whether to truncate long values, descriptions, and
            constraints. `None` (the default) preserves the per-format
            default (truncated for table/markdown, full for json/dotenv/html);
            `True` forces truncation; `False` renders full values everywhere.
        recursive: Whether to descend into nested `DotEnvConfig` fields
            (default `True`), emitting one row per nested leaf.

    Returns:
        Formatted string describing the configuration

    Raises:
        ValueError: If output_format is not recognized
        TypeAliasResolutionError: If a field annotation contains a type alias
            that cannot be expanded

    Example:
        ```python
        AppConfig.describe(output_format="markdown", output="docs/config.md")
        AppConfig.describe(output_format="dotenv", output=".env.example")
        ```
    """
    line_ending = line_ending if line_ending is not None else os.linesep

    resolved_truncate = _resolve_truncate(output_format, truncate)
    class_name, prefix, fields = describe_class(
        config_cls,
        truncate=resolved_truncate,
        recursive=recursive,
        dotenv=output_format == "dotenv",
    )

    if output_format == "table":
        result = render_table(class_name, prefix, fields, line_ending, truncate=resolved_truncate)
    elif output_format == "markdown":
        result = render_markdown(class_name, prefix, fields, line_ending)
    elif output_format == "json":
        result = render_json(class_name, prefix, fields, line_ending)
    elif output_format == "html":
        result = render_html(class_name, prefix, fields, line_ending)
    elif output_format == "dotenv":
        result = render_dotenv(class_name, prefix, fields, line_ending)
    else:
        raise ValueError(f"Unknown output_format: {output_format}")

    if output:
        Path(output).write_text(result, encoding="utf-8")

    return result


def describe_configs(
    config_classes: list[type[DotEnvConfig]],
    output_format: OutputFormat = "table",
    output: str | Path | None = None,
    line_ending: str | None = None,
    *,
    truncate: bool | None = None,
    recursive: bool = True,
) -> str:
    """Generate documentation for multiple config classes.

    Args:
        config_classes: List of DotEnvConfig subclasses to describe
        output_format: Output format - "table", "markdown", "json", "html", or "dotenv"
        output: Optional file path to save the output to
        line_ending: Line ending to use. If None, uses platform default
        truncate: Whether to truncate long values, descriptions, and
            constraints (see `describe_single()`)
        recursive: Whether to descend into nested `DotEnvConfig` fields
            (see `describe_single()`)

    Returns:
        Formatted string describing all configurations

    Raises:
        ValueError: If output_format is not recognized
        TypeAliasResolutionError: If a field annotation contains a type alias
            that cannot be expanded

    Example:
        ```python
        describe_configs([AppConfig, DatabaseConfig], output_format="markdown",
                         output="docs/configuration.md")
        ```
    """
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
        Path(output).write_text(result, encoding="utf-8")

    return result


def generate_env_example(
    config_cls: type[DotEnvConfig],
    output: str | Path | None = None,
    *,
    recursive: bool = True,
) -> str:
    """Generate a .env.example file for onboarding.

    Convenience wrapper around describe_single with output_format="dotenv".

    Args:
        config_cls: The DotEnvConfig subclass to generate example for
        output: Optional file path to save the .env.example to
        recursive: Whether to descend into nested `DotEnvConfig` fields
            (default `True`), emitting each nested leaf's real env var.

    Returns:
        .env.example file content as a string

    Raises:
        TypeAliasResolutionError: If a field annotation contains a type alias
            that cannot be expanded

    Example:
        ```python
        AppConfig.generate_env_example(output=".env.example")
        ```
    """
    return describe_single(config_cls, output_format="dotenv", output=output, recursive=recursive)
