"""Generate downstream figure rules for an analysis workflow.

Saving from the Compose figure page appends one rule to the
``post_analysis.smk`` wrapper next to the deployed workflow Snakefile.  The
wrapper includes the base workflow and the copied ``table_utils.py``; the rule
embeds the declarative spec, binds the selected table as its input and writes
the figure output.  Editing a saved rule belongs to the separate rule editor;
this module only appends new rules.

The generated rule is intentionally plain Snakemake.  It does not depend on
Streamlit or on the editor's component state:

    rule <rule_name>:
        input:
            data="results/table.tsv"
        output:
            figure="figures/figure.svg"
        run:
            ...

Generated rule outputs are stored separately from the curated workflow default
target so only new rules appear in ``new_targets.txt``.
"""

from __future__ import annotations

import json
import keyword

from pathlib import Path
from typing import TYPE_CHECKING

from . import render

if TYPE_CHECKING:
    from ..data.entities.analysis import Analysis

RULE_MARKER = "# srptn-figure:"
RULE_END = "# srptn-figure-end"


class FigureRuleError(ValueError):
    """A figure rule cannot be generated from the given input."""


def save_figure(
    analysis: "Analysis",
    *,
    rule_name: str,
    input: str,
    output: str,
    spec: dict,
):
    """Append a figure rule to the analysis workflow and persist the change.

    ``rule_name`` is used verbatim after ``rule``; it must be a valid Python
    identifier.  ``input`` and ``output`` are logical paths relative to the
    analysis data root.  The output must be new: if the current workflow can
    already produce it, saving is refused.
    """
    output = _safe_relative(output, "output figure")
    suffix = Path(output).suffix.lower()
    if suffix not in render.SUPPORTED_FORMATS:
        raise FigureRuleError(
            f"Unsupported figure format {suffix!r}; "
            f"use one of {', '.join(render.SUPPORTED_FORMATS)}."
        )
    manager = analysis.workflow_manager
    rule_name = _rule_name(rule_name, manager.list_rules())
    if manager.check_output(output):
        raise FigureRuleError(f"Output {output!r} is already producible.")
    with manager.workspace:
        if not (manager.workspace.data_path / input).is_file():
            raise FigureRuleError(f"Input table {input!r} does not exist.")
        post_analysis_path = manager.post_analysis_path
        text = _rule_block(rule_name, input, output, spec)
        _write_text(post_analysis_path, text)
        manager.add_new_target(output)


def _rule_name(value: str, exists: list[str]):
    rule_name = value.strip()
    if not rule_name:
        raise FigureRuleError("A rule name is required.")
    if not rule_name.isidentifier() or keyword.iskeyword(rule_name):
        raise FigureRuleError(
            f"Rule name {rule_name!r} must be a valid Python identifier."
        )
    if rule_name in exists:
        raise FigureRuleError(f"The rule name {rule_name!r} already exists.")
    return rule_name


def _safe_relative(value: str, label: str) -> str:
    value = value.strip()
    if not value:
        raise FigureRuleError(f"The {label} path is empty.")
    path = Path(value)
    if path.is_absolute() or ".." in path.parts:
        raise FigureRuleError(
            f"The {label} must be a relative path inside the analysis."
        )
    return path.as_posix()


def _write_text(path: Path, text: str):
    prev = path.read_text() if path.exists() else ""
    if prev and not prev.endswith("\n"):
        prev += "\n"
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(f"{prev}\n\n{text}")
    temporary.replace(path)


def _rule_block(rule_name: str, table: str, output: str, spec: dict) -> str:
    spec_json = json.dumps(spec, ensure_ascii=False, sort_keys=True)
    import textwrap

    inject_render = textwrap.indent(Path(render.__file__).read_text(), " " * 8)
    return (
        f"{RULE_MARKER} {rule_name}\n"
        f"rule {rule_name}:\n"
        f"    input:\n"
        f"        data={json.dumps(table)}\n"
        f"    output:\n"
        f"        figure={json.dumps(output)}\n"
        f"    run:\n"
        f"        import json\n"
        f"\n"
        f"{inject_render}\n"
        f"\n"
        f"        spec = json.loads({spec_json!r})\n"
        f'        spec["data"] = {{"values": read_table(Path(input.data))}}\n'
        f"        render(spec, output.figure)\n"
        f"{RULE_END}\n"
    )
