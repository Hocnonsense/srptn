"""Rendering helpers used by generated post-analysis figure rules.

The generated rule embeds the editor's declarative spec and calls
``render(spec, output)``.  Input rows are read from the bound table and
injected into ``spec["data"]``; the spec itself never contains user data.

The table wrapper included by ``post_analysis.smk`` returns a Polars frame, so
``render`` converts frame values to JSON-safe records before rendering.
SVG/PNG/PDF output needs ``vl-convert-python``.
"""

import json
import math
from pathlib import Path

import polars as pl

VL_CONVERT_VERSION = "6.4"
"""Vega-Lite version bundled with vl-convert-python 1.9 (6.5 is not yet available)."""

SUPPORTED_FORMATS = (".json", ".svg", ".png", ".pdf")


def preview_records(frame: pl.DataFrame, limit: int | None = None) -> list[dict]:
    """Return JSON-safe records for an in-browser preview."""
    frame = frame.head(limit) if limit is not None else frame
    casts = []
    for name, dtype in frame.schema.items():
        if dtype == pl.Decimal:
            casts.append(pl.col(name).cast(pl.Float64))
        elif not dtype.is_numeric() and dtype != pl.Boolean:
            casts.append(pl.col(name).cast(pl.String))
    if casts:
        frame = frame.with_columns(casts)
    records = frame.to_dicts()
    for record in records:
        for name, value in record.items():
            if isinstance(value, float) and not math.isfinite(value):
                record[name] = None
    return records


def render(spec: dict, output: str | Path):
    """Write the figure to ``output`` according to its suffix."""
    spec = _records_spec(spec)
    output = Path(output)
    suffix = output.suffix.lower()
    if suffix not in SUPPORTED_FORMATS:
        raise ValueError(
            f"Unsupported figure format {suffix!r}; "
            f"use one of {', '.join(SUPPORTED_FORMATS)}."
        )
    output.parent.mkdir(parents=True, exist_ok=True)
    if suffix == ".json":
        text = (json.dumps(spec, indent=2, ensure_ascii=False) + "\n").encode()
    else:
        try:
            import vl_convert
        except ImportError as error:
            raise RuntimeError(
                f"Rendering {suffix} requires the optional dependency 'vl-convert-python'."
            ) from error
        if suffix == ".svg":
            text = vl_convert.vegalite_to_svg(
                spec, vl_version=VL_CONVERT_VERSION
            ).encode()
        elif suffix == ".png":
            text = vl_convert.vegalite_to_png(spec, vl_version=VL_CONVERT_VERSION)
        elif suffix == ".pdf":
            text = vl_convert.vegalite_to_pdf(spec, vl_version=VL_CONVERT_VERSION)
        else:
            raise ValueError(f"Unsupported figure format {suffix!r}.")
    output.write_bytes(text)


def _records_spec(spec: dict) -> dict:
    """Replace a DataFrame in ``data.values`` with JSON-safe records."""
    data = spec.get("data")
    if not isinstance(data, dict):
        return spec
    values = data.get("values")
    if isinstance(values, pl.DataFrame):
        return {**spec, "data": {**data, "values": preview_records(values)}}
    return spec
