"""Output renderers for describe: table, markdown, json, html, dotenv."""

from __future__ import annotations

import html
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from dotenvmodel.describe.formatters import (
    MAX_WIDTHS,
    FieldDescription,
)
from dotenvmodel.loading import _require_bool


def build_json_data(class_name: str, prefix: str, fields: list[FieldDescription]) -> dict[str, Any]:
    """Build JSON data structure for a config class.

    Each field is written from an explicit allowlist so the documented JSON
    schema changes only when this function does, never because
    `FieldDescription` gained an attribute. The ``example`` key is emitted only
    on fields that declare one, so a schema with no declared examples keeps its
    historical eight-key field shape byte for byte.
    """
    field_entries: list[dict[str, Any]] = []
    for field in fields:
        entry: dict[str, Any] = {
            "env_var": field.env_var,
            "field_name": field.field_name,
            "type_name": field.type_name,
            "required": field.required,
            "default": field.default,
            "description": field.description,
            "constraints": field.constraints,
            "separator": field.separator,
        }
        if field.example is not None:
            entry["example"] = field.example
        field_entries.append(entry)

    return {"class_name": class_name, "env_prefix": prefix, "fields": field_entries}


def _shows_example_column(fields: list[FieldDescription]) -> bool:
    """Whether any rendered field declares an example.

    The display renderers add one conditional ``Example`` column only when
    this is true, keeping their output byte-identical to 1.x when no field
    declares `Field(example=...)`.
    """
    return any(field.example is not None for field in fields)


def _section_groups(fields: list[FieldDescription]) -> list[tuple[str, list[FieldDescription]]]:
    """Group rendered fields by the parent of their dotted ``field_name``.

    Grouping derives from the already-flattened field list, so no second
    schema walk happens here. A root group (``""``) holds top-level fields; a
    nested section's group is named for its dotted path (``"oidc"``,
    ``"oidc.advanced"``). The root group comes first whenever it exists, so
    its fields stay under the root heading; nested sections then appear once,
    in first-declaration order. Fields keep their declaration order within
    their section, so an opt-in group is never split by a later field.
    """
    groups: dict[str, list[FieldDescription]] = {}
    for field in fields:
        groups.setdefault(field.field_name.rpartition(".")[0], []).append(field)

    root_fields = groups.pop("", None)
    ordered = list(groups.items())
    if root_fields is not None:
        ordered.insert(0, ("", root_fields))
    return ordered


def validate_heading_level(heading_level: object) -> int:
    """Return *heading_level* when it is a usable Markdown heading depth.

    ``bool`` is rejected explicitly: it is an ``int`` subclass, and
    ``heading_level=True`` would silently render an ``#`` heading. The bound is
    Markdown's own: only ``1`` through ``6`` have a defined meaning.
    """
    if isinstance(heading_level, bool) or not isinstance(heading_level, int):
        raise TypeError(f"heading_level must be an int, got {type(heading_level).__name__}")
    if not 1 <= heading_level <= 6:
        raise ValueError(f"heading_level must be between 1 and 6, got {heading_level}")
    return heading_level


def validate_markdown_layout(heading_level: object, group_by_section: bool) -> int:
    """Validate the Markdown heading layout and return the root heading level.

    Grouped sections render one level below the root heading, so depth 6 has
    no room for them; rejecting that combination keeps the emitted document
    hierarchy from collapsing section titles onto the root level.

    Raises:
        TypeError: If `group_by_section` is not a `bool`, or `heading_level`
            is not an `int`. `group_by_section` is checked first.
        ValueError: If `heading_level` is outside 1-6, or grouping is requested
            at depth 6.
    """
    group_by_section = _require_bool(group_by_section, "group_by_section")
    level = validate_heading_level(heading_level)
    if group_by_section and level == 6:
        raise ValueError(
            "group_by_section renders section headings at heading_level + 1, so "
            "heading_level=6 would collapse them onto the root level; use a level from 1 to 5"
        )
    return level


def _display_example(example: str | None) -> str:
    """Render a declared example for a display table cell.

    ``None`` renders as the shared "not declared" placeholder. An explicitly
    empty example renders as ``""`` so it stays distinguishable from no
    example at all.
    """
    if example is None:
        return "-"
    return '""' if example == "" else example


def _sanitize_for_table(value: str) -> str:
    """Replace newlines/carriage returns/tabs to prevent table formatting breaks."""
    return value.replace("\n", " ").replace("\r", "").replace("\t", " ")


def _format_table_example(example: str | None) -> str:
    """Format an example for an ASCII table cell."""
    return _sanitize_for_table(_display_example(example))


def _format_markdown_code_span(value: str, *, escape_pipes: bool) -> str:
    """Format *value* as a CommonMark code span.

    CommonMark does not interpret backslash escapes inside code spans, so
    ordinary punctuation stays verbatim. Control whitespace is sanitized so a
    multi-line value cannot break the surrounding line, the backtick fence is
    strictly longer than any contiguous backtick run in the content, and a
    single space of edge padding is added when required by CommonMark §6.1.

    ``escape_pipes`` selects the escaping rule by context: GFM table cells
    escape ``|`` as ``\\|`` so table parsers do not split the cell, while
    headings (outside any table) leave pipes verbatim.
    """
    content = _sanitize_for_table(value)
    if escape_pipes:
        content = content.replace("|", r"\|")
    longest_run = max((len(match.group(0)) for match in re.finditer(r"`+", content)), default=0)
    fence = "`" * (longest_run + 1)
    needs_padding = (
        content.startswith("`")
        or content.endswith("`")
        or (content.startswith(" ") and content.endswith(" ") and bool(content.strip(" ")))
    )
    if needs_padding:
        return f"{fence} {content} {fence}"
    return f"{fence}{content}{fence}"


def _truncate(value: str, max_width: int) -> str:
    """Truncate a string to max_width with ellipsis."""
    if len(value) > max_width:
        return value[: max_width - 3] + "..."
    return value


def render_table(
    class_name: str,
    prefix: str,
    fields: list[FieldDescription],
    line_ending: str,
    *,
    truncate: bool = True,
) -> str:
    """Render fields as ASCII table with dynamic column widths.

    With ``truncate`` true (the default) prose and value columns are capped at
    their ``MAX_WIDTHS`` entry while column 0 (``ENV Variable``) stays full
    width so variable names remain copyable and unambiguous. With ``truncate``
    false every column grows to fit its content.

    Raises:
        TypeError: If `truncate` is not a `bool`. Validated even when `fields`
            is empty.
    """
    truncate = _require_bool(truncate, "truncate")
    if not fields:
        return f"{class_name}{line_ending}{'=' * len(class_name)}{line_ending}{line_ending}No fields defined.{line_ending}"

    headers = ["ENV Variable", "Type", "Required", "Default", "Description", "Constraints"]
    show_example = _shows_example_column(fields)
    if show_example:
        headers.append("Example")

    widths = [len(h) for h in headers]
    for f in fields:
        widths[0] = max(widths[0], len(_sanitize_for_table(f.env_var)))
        widths[1] = max(widths[1], len(_sanitize_for_table(f.type_name)))
        widths[2] = max(widths[2], 3)
        widths[3] = max(widths[3], len(_sanitize_for_table(f.default)))
        widths[4] = max(widths[4], len(_sanitize_for_table(f.description)))
        widths[5] = max(widths[5], len(_sanitize_for_table(f.constraints)))
        if show_example:
            widths[6] = max(widths[6], len(_format_table_example(f.example)))

    if truncate:
        for i, max_width in MAX_WIDTHS.items():
            if i < len(widths):
                widths[i] = min(widths[i], max_width)

    lines: list[str] = []

    title = class_name
    if prefix:
        title += f" (prefix: {prefix})"
    lines.append(title)
    lines.append("=" * len(title))
    lines.append("")

    sep = "+" + "+".join("-" * (w + 2) for w in widths) + "+"

    lines.append(sep)
    header_row = "|"
    for i, h in enumerate(headers):
        header_row += f" {h:<{widths[i]}} |"
    lines.append(header_row)
    lines.append(sep)

    for f in fields:
        required_str = "Yes" if f.required else "No"

        env_var = _sanitize_for_table(f.env_var)
        type_name = _truncate(_sanitize_for_table(f.type_name), widths[1])
        default = _truncate(_sanitize_for_table(f.default), widths[3])
        description = _truncate(_sanitize_for_table(f.description), widths[4])
        constraints = _truncate(_sanitize_for_table(f.constraints), widths[5])

        row = "|"
        row += f" {env_var:<{widths[0]}} |"
        row += f" {type_name:<{widths[1]}} |"
        row += f" {required_str:<{widths[2]}} |"
        row += f" {default:<{widths[3]}} |"
        row += f" {description:<{widths[4]}} |"
        row += f" {constraints:<{widths[5]}} |"
        if show_example:
            example = _truncate(_format_table_example(f.example), widths[6])
            row += f" {example:<{widths[6]}} |"
        lines.append(row)

    lines.append(sep)

    return line_ending.join(lines)


def escape_markdown(text: str) -> str:
    """Escape markdown special characters."""
    for char in ["\\", "`", "*", "_", "{", "}", "[", "]", "(", ")", "#", "+", "-", ".", "!", "|"]:
        text = text.replace(char, "\\" + char)
    return text


def _markdown_table_lines(fields: list[FieldDescription]) -> list[str]:
    """Render one Markdown table, header included, for *fields*."""
    header = "| ENV Variable | Type | Required | Default | Description | Constraints |"
    divider = "|--------------|------|----------|---------|-------------|-------------|"
    show_example = _shows_example_column(fields)
    if show_example:
        header += " Example |"
        divider += "---------|"
    lines = [header, divider]

    for f in fields:
        required_str = "Yes" if f.required else "No"

        env_var = escape_markdown(_sanitize_for_table(f.env_var))
        type_name = _format_markdown_code_span(f.type_name, escape_pipes=True)
        default = (
            _format_markdown_code_span(f.default, escape_pipes=True) if f.default != "-" else "-"
        )
        description = escape_markdown(_sanitize_for_table(f.description))
        constraints = (
            _format_markdown_code_span(f.constraints, escape_pipes=True)
            if f.constraints != "-"
            else "-"
        )

        row = f"| {env_var} | {type_name} | {required_str} | {default} | {description} | {constraints} |"
        if show_example:
            example = (
                _format_markdown_code_span(_display_example(f.example), escape_pipes=True)
                if f.example is not None
                else "-"
            )
            row += f" {example} |"
        lines.append(row)

    return lines


def render_markdown(
    class_name: str,
    prefix: str,
    fields: list[FieldDescription],
    line_ending: str,
    *,
    heading_level: int = 2,
    group_by_section: bool = False,
) -> str:
    """Render fields as one or more Markdown tables.

    ``heading_level`` sets the root heading depth (default the historical
    ``##``). With ``group_by_section`` true, top-level fields render under the
    root heading and each nested section gets a subheading one level deeper,
    followed by its own table, so the generated document can be embedded in a
    larger Markdown hierarchy. Sections derive from the already-flattened
    ``field_name`` paths.

    Raises:
        TypeError: If `group_by_section` is not a `bool`, or `heading_level`
            is not an `int`.
        ValueError: If `heading_level` is outside 1-6, or grouping is requested
            at depth 6.
    """
    level = validate_markdown_layout(heading_level, group_by_section)
    hashes = "#" * level
    if not fields:
        return f"{hashes} {class_name}{line_ending}{line_ending}No fields defined.{line_ending}"

    title = class_name
    if prefix:
        title += f" (prefix: {_format_markdown_code_span(prefix, escape_pipes=False)})"

    lines: list[str] = [f"{hashes} {title}", ""]
    groups = _section_groups(fields) if group_by_section else [("", fields)]
    for index, (section, section_fields) in enumerate(groups):
        if index:
            lines.append("")
        if section:
            lines.append(f"{'#' * (level + 1)} Section: {escape_markdown(section)}")
            lines.append("")
        lines.extend(_markdown_table_lines(section_fields))

    return line_ending.join(lines)


def render_json(
    class_name: str,
    prefix: str,
    fields: list[FieldDescription],
    line_ending: str,
) -> str:
    """Render fields as JSON."""
    data = build_json_data(class_name, prefix, fields)
    result = json.dumps(data, indent=2)
    if line_ending != "\n":
        result = result.replace("\n", line_ending)
    return result


def render_dotenv(
    class_name: str,
    prefix: str,
    fields: list[FieldDescription],
    line_ending: str,
    include_descriptions: bool = True,
    include_examples: bool = True,
    *,
    comment_required: bool = False,
    include_header: bool = True,
    group_by_section: bool = False,
    field_notes: Mapping[str, Sequence[str]] | None = None,
) -> str:
    """Render fields as a .env.example file.

    An author-declared `Field(example=...)` is public documentation, never a
    runtime or default secret value, so it is always written on a comment
    line: ``# Example: VAR=<example>`` for a required or defaulted non-secret
    field, and ``# VAR=<example>`` in place of ``your_secret_here`` for a
    sensitive field whose default is masked. A required field's active
    ``VAR=`` line is never pre-filled. ``include_examples=False`` suppresses
    the generic and declared ``# Example:`` hint lines, but not the masked
    sensitive placeholder value line.

    ``comment_required`` renders a required field's value line commented out
    (``# VAR=``), leaving it unset rather than supplying an empty string.
    ``include_header=False`` omits the ``# Configuration for ...`` banner.
    ``group_by_section`` emits a ``# Section: <dotted>`` banner before each
    nested section, derived from the already-flattened ``field_name`` paths.
    ``field_notes`` attaches extra comment lines to named fields, keyed by the
    fully resolved env var name. `.env.example` generation uses it to record
    which other config classes share a reconciled variable and which primary
    variable a name is a fallback alias for. Notes render after the type and
    example comments and before the value line, so they stay attached to their
    field through section grouping and are independent of
    ``include_descriptions``/``include_examples``.

    Raises:
        TypeError: If `include_descriptions`, `include_examples`,
            `comment_required`, `include_header`, or `group_by_section` is not
            a `bool`.
    """
    include_descriptions = _require_bool(include_descriptions, "include_descriptions")
    include_examples = _require_bool(include_examples, "include_examples")
    comment_required = _require_bool(comment_required, "comment_required")
    include_header = _require_bool(include_header, "include_header")
    group_by_section = _require_bool(group_by_section, "group_by_section")
    lines: list[str] = []

    if include_header:
        lines.append(f"# Configuration for {class_name}")
        if prefix:
            if all(field.env_var.startswith(prefix) for field in fields):
                lines.append(f"# All variables prefixed with: {prefix}")
            else:
                lines.append(f"# Top-level env_prefix: {prefix}")
        lines.append("")

    groups = _section_groups(fields) if group_by_section else [("", fields)]
    for section, section_fields in groups:
        if section:
            lines.append(f"# Section: {section}")
            lines.append("")
        for field in section_fields:
            _append_dotenv_field_lines(
                lines,
                field,
                include_descriptions=include_descriptions,
                include_examples=include_examples,
                comment_required=comment_required,
                notes=field_notes.get(field.env_var, ()) if field_notes else (),
            )

    return line_ending.join(lines)


def _append_comment_lines(lines: list[str], text: str) -> None:
    """Append *text* to *lines* with every physical line prefixed by ``#``."""
    physical_lines = text.splitlines()
    if not physical_lines:
        lines.append("#")
        return
    for line in physical_lines:
        lines.append(f"# {line}" if line else "#")


def _append_dotenv_field_lines(
    lines: list[str],
    field: FieldDescription,
    *,
    include_descriptions: bool,
    include_examples: bool,
    comment_required: bool,
    notes: Sequence[str] = (),
) -> None:
    """Append one field's comment block and value line to *lines*."""
    if include_descriptions and field.description and field.description != "-":
        _append_comment_lines(lines, field.description)

    type_info = f"Type: {field.type_name}"
    if field.constraints and field.constraints != "-":
        type_info += f" | Constraints: {field.constraints}"
    _append_comment_lines(lines, type_info)

    # Type-based Example lines cover only the cases where the value line
    # below shows nothing useful: required fields (default "-") and empty
    # defaults (""). Any other default is already shown on the value
    # line, so an Example line would be a duplicate. An author-declared
    # example replaces the type-based hint and is written for every
    # non-sensitive-placeholder field. Unknowable defaults (a raising
    # factory renders SET_PER_ENVIRONMENT), secrets, and None defaults get
    # no type-based Example line.
    secret_default = not field.required and field.default == "<secret>"
    if field.example is not None:
        if include_examples and not secret_default:
            _append_comment_lines(lines, f"Example: {field.env_var}={field.example}")
    elif include_examples and field.default in ("", "-"):
        if field.type_name.startswith("list["):
            sep = field.separator
            _append_comment_lines(lines, f"Example: {field.env_var}=value1{sep}value2{sep}value3")
        elif field.type_name == "int":
            _append_comment_lines(lines, f"Example: {field.env_var}=8000")
        elif field.type_name == "bool":
            _append_comment_lines(lines, f"Example: {field.env_var}=true")
        elif field.type_name == "str":
            _append_comment_lines(lines, f"Example: {field.env_var}=your_value_here")

    for note in notes:
        _append_comment_lines(lines, note)

    if field.required:
        if comment_required:
            _append_comment_lines(lines, f"{field.env_var}=")
        else:
            lines.append(f"{field.env_var}=")
    elif secret_default:
        # A masked default never reaches the file; the public placeholder
        # (author-declared or generic) stands in for it.
        placeholder = "your_secret_here" if field.example is None else field.example
        _append_comment_lines(lines, f"{field.env_var}={placeholder}")
    elif field.default and field.default not in ("-", "None"):
        _append_comment_lines(lines, f"{field.env_var}={field.default}")
    else:
        # A "None" default lands here on purpose: "KEY=None" fails
        # coercion for non-str fields when uncommented, and env
        # files cannot express None — the empty value (which
        # Optional fields map back to None) is the honest render.
        _append_comment_lines(lines, f"{field.env_var}=")

    lines.append("")


def render_html(
    class_name: str,
    prefix: str,
    fields: list[FieldDescription],
    line_ending: str,
) -> str:
    """Render fields as an HTML table with styling."""
    show_example = _shows_example_column(fields)
    lines: list[str] = []

    html_class_name = html.escape(class_name)
    lines.append("<!DOCTYPE html>")
    lines.append("<html>")
    lines.append("<head>")
    lines.append(f"<title>{html_class_name} Configuration</title>")
    lines.append("<style>")
    lines.append(
        "  body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Arial, sans-serif; margin: 40px; }"
    )
    lines.append("  h1 { color: #333; }")
    lines.append("  .subtitle { color: #666; margin-top: -10px; }")
    lines.append("  table { border-collapse: collapse; width: 100%; margin-top: 20px; }")
    lines.append(
        "  th { background: #f6f8fa; border: 1px solid #d0d7de; padding: 12px; text-align: left; font-weight: 600; }"
    )
    lines.append("  td { border: 1px solid #d0d7de; padding: 12px; }")
    lines.append("  tr:nth-child(even) { background: #f6f8fa; }")
    lines.append("  .required-yes { color: #cf222e; font-weight: 600; }")
    lines.append("  .required-no { color: #1a7f37; }")
    lines.append(
        "  .type { font-family: 'Monaco', 'Courier New', monospace; background: #f6f8fa; padding: 2px 6px; border-radius: 3px; }"
    )
    lines.append("  .default { font-family: 'Monaco', 'Courier New', monospace; }")
    if show_example:
        lines.append("  .example { font-family: 'Monaco', 'Courier New', monospace; }")
    lines.append("  .secret { color: #cf222e; font-style: italic; }")
    lines.append("  .constraints { font-size: 0.9em; color: #666; }")
    lines.append("</style>")
    lines.append("</head>")
    lines.append("<body>")

    title = html_class_name
    if prefix:
        title += f" <span class='subtitle'>(prefix: <code>{html.escape(prefix)}</code>)</span>"
    lines.append(f"<h1>{title}</h1>")

    if not fields:
        lines.append("<p>No fields defined.</p>")
    else:
        lines.append("<table>")
        lines.append("  <thead>")
        lines.append("    <tr>")
        headers = ["ENV Variable", "Type", "Required", "Default", "Description", "Constraints"]
        if show_example:
            headers.append("Example")
        for header in headers:
            lines.append(f"      <th>{header}</th>")
        lines.append("    </tr>")
        lines.append("  </thead>")
        lines.append("  <tbody>")

        for field in fields:
            env_var = html.escape(field.env_var)
            type_name = html.escape(field.type_name)
            default = html.escape(field.default)
            description = html.escape(field.description)
            constraints = html.escape(field.constraints)

            required_class = "required-yes" if field.required else "required-no"
            required_text = "Yes" if field.required else "No"

            default_class = "default"
            if default == "&lt;secret&gt;":
                default_class += " secret"

            lines.append("    <tr>")
            lines.append(f"      <td><strong>{env_var}</strong></td>")
            lines.append(f"      <td><span class='type'>{type_name}</span></td>")
            lines.append(f"      <td><span class='{required_class}'>{required_text}</span></td>")
            lines.append(f"      <td><span class='{default_class}'>{default}</span></td>")
            lines.append(f"      <td>{description}</td>")
            lines.append(f"      <td><span class='constraints'>{constraints}</span></td>")
            if show_example:
                example = html.escape(_display_example(field.example))
                lines.append(f"      <td><span class='example'>{example}</span></td>")
            lines.append("    </tr>")

        lines.append("  </tbody>")
        lines.append("</table>")

    lines.append("</body>")
    lines.append("</html>")

    return line_ending.join(lines)
