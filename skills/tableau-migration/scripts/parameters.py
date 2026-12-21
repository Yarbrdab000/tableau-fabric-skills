"""Tableau parameter -> Power BI translation.

A Tableau *parameter* is a single-value control the user sets at runtime (`[Parameters].[X]`
in calcs). Power BI has no native scalar parameter object, so the faithful equivalent is the
community-standard **disconnected table + DAX measure** pattern (the same pattern Power BI
Desktop's own "What-if parameter" generates): a one-column calculated table the user filters
with a slicer, and a ``SELECTEDVALUE`` measure that reads the current selection (with the
Tableau default as the fallback). The tables are intentionally **disconnected** (never wired
into ``relationships.tmdl``) so they do not relate the data tables to each other.

This module handles the **value** parameters (a param used as a scalar inside a calc, e.g.
``[Sales] * (1 - [Parameters].[Churn Rate])`` or ``... = [Parameters].[New Quota]``):

* ``parse_parameters(xml)`` -> a list of parameter descriptors read from a workbook/datasource
  ``Parameters`` pseudo-datasource (every ``<column>`` carrying ``param-domain-type``).
* ``emit_value_parameters(params, *, existing_tables, existing_measures, calcs)`` -> the TMDL
  parts (one calculated table + its value measure per param), the new table/measure names, a
  ``param_resolver`` the calc translator consults to turn ``[Parameters].[X]`` into the value
  measure reference, and any migration warnings (e.g. a synthesized max for an open-ended
  Tableau range). Only the params actually referenced by ``calcs`` are emitted, keeping each
  model lean.

The value measure is named ``"<Param> Value"`` (never just ``"<Param>"``) so it never collides
with the same-named column in its own table -- Power BI requires a measure name to differ from
every column in the table that hosts it, and to be unique across the whole model.
"""
from __future__ import annotations

import re
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from decimal import Decimal, InvalidOperation, localcontext

try:
    from .tmdl_generate import q
except ImportError:  # flat-module import (scripts dir on sys.path)
    from tmdl_generate import q

# Tableau datatype -> (TMDL column dataType, the calc translator's static dtype vocab).
_TYPE_MAP = {
    "integer": ("int64", "number"),
    "real": ("double", "number"),
    "string": ("string", "text"),
    "boolean": ("boolean", "bool"),
    "date": ("dateTime", "date"),
    "datetime": ("dateTime", "date"),
}

_ROW_CAP = 10000  # guardrail: never emit a GENERATESERIES table wider than this many rows
_CALENDAR_ROW_CAP = 40000  # >109 years of daily CALENDAR() rows for native Before/After date pickers
_WHAT_IF_CAP = 1000  # Power BI samples larger native Single value slicers


def _localname(tag):
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _num(value):
    """Format a numeric literal cleanly for DAX (strip float noise, keep ints int-looking)."""
    f = float(value)
    if f == int(f):
        return str(int(f))
    # %.10g drops Tableau's float artefacts: 0.10000000000000001 -> 0.1, 18.3999999.. -> 18.4
    return "%.10g" % f


def _dec(value):
    """Like ``_num`` but ALWAYS decimal-typed (``20`` -> ``20.0``). A double what-if series must
    stay decimal so a ``UNION`` with an off-grid decimal default can't coerce an integer series and
    truncate the default (e.g. 19.47 -> 19)."""
    f = float(value)
    if f == int(f):
        return f"{int(f)}.0"
    return "%.10g" % f


def _dax_string(value):
    return '"' + str(value).replace('"', '""') + '"'


def _unescape_member(raw):
    """A Tableau member/value string: strip the surrounding quotes and any backslash escapes."""
    s = (raw or "").strip()
    if len(s) >= 2 and s[0] in "\"'" and s[-1] == s[0]:
        s = s[1:-1]
    return re.sub(r"\\(.)", r"\1", s)


def parse_parameters(xml):
    """Parse Tableau parameters from a workbook (or ``Parameters`` datasource) XML string.

    Returns a list of dicts: ``{caption, internal_name, datatype, domain (range|list),
    default, range:{min,max,step}|None, members:[...], aliases:{key:label}}``. ``internal_name``
    is the raw ``name`` attribute WITH brackets (e.g. ``"[Parameter 2]"``) -- both it and the
    caption are accepted by the resolver so a calc can reference the param either way.
    """
    root = ET.fromstring((xml or "").lstrip("\ufeff"))
    # Collect parameter references from visual annotations (<reference-line>, <reference-distribution>,
    # <reference-band>) and worksheet shelves (<rows>, <cols>) so a parameter driving a chart target
    # line or shelf baseline (e.g. a numeric placeholder parameter on Rows/Cols, never inside a calc
    # formula) is still modeled as a disconnected value parameter and resolves cleanly in PBIR.
    ann_refs = set()
    for el in root.iter():
        tag = _localname(el.tag)
        if tag in ("reference-line", "reference-distribution", "reference-band"):
            vc = el.get("value-column") or ""
            for m in re.findall(r"\[Parameters?\]\.\[([^\]]+)\]", vc, re.IGNORECASE):
                ann_refs.add(m.strip().lower())
        elif tag in ("rows", "cols"):
            st = el.text or ""
            for m in re.findall(r"\[Parameters?\]\.\[([^\]]+)\]", st, re.IGNORECASE):
                ann_refs.add(m.strip().lower())
    out, seen = [], set()
    for col in root.iter():
        if _localname(col.tag) != "column" or col.get("param-domain-type") is None:
            continue
        name = col.get("name")
        if name in seen:
            continue
        seen.add(name)

        rng, members, aliases = None, [], {}
        for ch in col:
            t = _localname(ch.tag)
            if t == "range":
                rng = {
                    "min": ch.get("min"),
                    "max": ch.get("max"),
                    "step": ch.get("granularity"),
                }
                if col.get("datatype") in ("date", "datetime"):
                    rng["extra_attributes"] = sorted(ch.attrib.keys() - {"min", "max", "granularity"})
            elif t == "members":
                for m in ch:
                    value = m.get("value")
                    if _localname(m.tag) != "member" or value is None:
                        continue
                    members.append(_unescape_member(value))
                    if m.get("alias"):
                        aliases[value] = m.get("alias")
            elif t == "aliases":
                for a in ch:
                    if _localname(a.tag) == "alias":
                        aliases[a.get("key")] = a.get("value")

        entry = {
            "caption": col.get("caption") or name,
            "internal_name": name,
            "datatype": (col.get("datatype") or "string").lower(),
            "domain": col.get("param-domain-type"),
            "default": col.get("value"),
            "format": col.get("default-format") or col.get("format"),
            "range": rng,
            "members": members,
            "aliases": aliases,
        }
        src_field = (col.get("source-field") or "").strip()
        if src_field:
            entry["source_field"] = src_field
        if ann_refs and (_param_keys(entry) & ann_refs):
            entry["referenced_in_annotations"] = True
        out.append(entry)
    return out


def _param_keys(param):
    """The lookup keys a calc may use to reference this param: caption + bracket-less name."""
    keys = set()
    cap = (param.get("caption") or "").strip().lower()
    if cap:
        keys.add(cap)
    raw = (param.get("internal_name") or "").strip()
    keys.add(raw.lower())
    keys.add(raw.strip("[]").strip().lower())
    return keys


def _parameter_reference_keys(formula):
    return {m.strip().lower() for m in re.findall(r"\[Parameters\]\.\[([^\]]+)\]", formula)}


def referenced_parameters(params, calcs):
    """The subset of ``params`` that any calc formula or reference-line annotation references."""
    formulas = " \n ".join((c.get("formula") or "") for c in (calcs or []))
    refs = _parameter_reference_keys(formulas)
    out = []
    for p in params:
        if p.get("referenced_in_annotations"):
            out.append(p)
            continue
        cap = (p.get("caption") or "").strip().lower()
        raw = (p.get("internal_name") or "").strip()
        if cap in refs or raw.strip("[]").strip().lower() in refs or raw.lower() in refs:
            out.append(p)
    return out


def _range_number(raw, fallback=None):
    if raw in (None, ""):
        return fallback
    try:
        value = Decimal(str(raw))
    except InvalidOperation as exc:
        raise ValueError("not a number") from exc
    # Beyond these limits the generated grid cannot be safely evaluated as a DAX double.
    if not value.is_finite() or not -100 <= value.adjusted() <= 15:
        raise ValueError("numeric value is outside supported picker precision")
    return value


def _range_literal(value, *, real):
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text + ".0" if real and "." not in text else text


def _format_string(param, tmdl_type):
    """A best-effort Power BI formatString. Percent ONLY when the Tableau format starts with
    'p' (a true 0..1 fraction); a number that merely *displays* a % suffix (e.g. 18.4) stays
    plain so it never renders as 1840%."""
    fmt = (param.get("format") or "").strip().lower()
    if fmt.startswith("p"):
        return "0.00%" if "00" in fmt else "0%"
    if tmdl_type == "int64":
        return "0"
    if tmdl_type in ("double", "decimal"):
        return "0.00"
    return None


def _synth_range(param):
    """Keep authored increments exact; disclose any finite substitute for unbounded input."""
    with localcontext() as ctx:
        ctx.prec = 150
        return _bounded_numeric_range(param)


def _format_is_whole_number(fmt):
    """True when an explicit Tableau number format displays whole integers with zero decimals
    (e.g. ``n#,##0;-#,##0`` or ``#,##0``)."""
    s = (fmt or "").strip()
    if not s or "%" in s or "." in s:
        return False
    return bool(re.search(r"[#0]", s))


def _bounded_numeric_range(param):
    rng = param.get("range") or {}
    caption = param.get("caption")
    real = param.get("datatype") == "real"
    free = param.get("domain") == "any"
    minv = _range_number(rng.get("min"), Decimal(0))
    default = _range_number(param.get("default"), minv)
    whole_real_free = (free and real and default == default.to_integral_value()
                       and _format_is_whole_number(param.get("format")))
    step = _range_number(rng.get("step"),
                         Decimal("0.01") if (free and real and not whole_real_free) else Decimal(1))
    maxv = _range_number(rng.get("max"))
    if not real and any(v is not None and v != v.to_integral_value()
                        for v in (minv, maxv, step, default)):
        raise ValueError("non-integer value in a whole-number picker")
    if step <= 0:
        raise ValueError("step must be positive")
    open_max = maxv is None
    if free:
        minv = min(default, Decimal(0)) - max(abs(default), Decimal(20))
        maxv = max(default * 4, default + 20, Decimal(20))
        if real and not whole_real_free:
            while (maxv - minv) / step >= _ROW_CAP - 1:
                step *= 10
        else:
            # For unrestricted whole-number goals (no authored step/bounds), pick a clean step
            # that keeps the saved default on-grid and fits Power BI's native Single input cap
            # (<= 1,000 values) instead of forcing a 2,500-row dropdown scrollbar.
            span = maxv - minv
            if span >= _WHAT_IF_CAP:
                cand = Decimal(1)
                for factor in (5, 2, 5, 2, 5, 2, 5, 2, 5, 2):
                    if span // cand + 1 <= _WHAT_IF_CAP:
                        break
                    cand *= factor
                if span // cand + 1 <= _WHAT_IF_CAP and default % cand == 0:
                    step = cand
                    minv = (minv // step) * step
                    maxv = ((maxv + step - 1) // step) * step
            if (maxv - minv) // step >= _ROW_CAP:
                minv = max(minv, min(Decimal(0), default)) if abs(default) < _ROW_CAP * step else (
                    default - (_ROW_CAP // 2) * step)
                maxv = max(default, min(maxv, minv + (_ROW_CAP - 1) * step))
    elif open_max:
        maxv = minv + step * max(20, round((max(default * 4, default) - minv) / step))
    if maxv < minv:
        raise ValueError("maximum is below minimum")

    count = int((maxv - minv) // step) + 1
    extra = not _on_grid(default, minv, maxv, step)
    warnings = []
    if count + extra > _ROW_CAP:
        # Reserve one row for the saved selection when lowering the maximum excludes it.
        cap = minv + step * (_ROW_CAP - 1)
        extra = not _on_grid(default, minv, cap, step)
        count = _ROW_CAP - extra
        maxv = minv + step * (count - 1)
        if not free:
            warnings.append(f"parameter '{caption}' range exceeded {_ROW_CAP} rows; "
                            f"capped max={maxv:f} (step preserved)")
    if free or open_max:
        source = "unrestricted Tableau input" if free else "an open-ended Tableau range"
        warnings.append(f"parameter '{caption}': {source} is approximated by a bounded "
                        f"Power BI picker ({minv:f} to {maxv:f}, step {step:f})")
    return minv, maxv, step, default, count + extra, warnings


def _uniquify(name, used_lower):
    final, i = name, 2
    while final.lower() in used_lower:
        final, i = f"{name} {i}", i + 1
    used_lower.add(final.lower())
    return final


def _value_table_tmdl(table_name, *, display_col, source_col, tmdl_type, fmt, source_expr,
                      measure_name, default_literal, measure_fmt, label_col=None,
                      label_source=None, numeric_input=False, value_reader="selectedvalue"):
    """One disconnected what-if table: a value column, a scalar reader measure, a calculated
    partition (GENERATESERIES / DATATABLE / CALENDAR), modelled on the existing _Measures/Date tables.

    The column's *display* name (``display_col``) may differ from the *physical* partition column
    it binds to (``source_col``): GENERATESERIES always names its column ``Value`` while the model
    column is named after the parameter, so ``sourceColumn`` must point at the physical name or the
    table will not load. The reader measure reads the column by its display (model) name:

    * ``"selectedvalue"`` (default): ``SELECTEDVALUE(col, default)`` — exact single-row pickers
      (dropdowns, lists, numeric Single slicers).
    * ``"min"``: ``IF(ISFILTERED(col), MIN(col), default)`` — native ``After`` calendar pickers on a
      contiguous daily date table (works for both ``>= D`` range slicers and exact ``= D`` probes).
    * ``"max"``: ``IF(ISFILTERED(col), MAX(col), default)`` — native ``Before`` calendar pickers on a
      contiguous daily date table (works for both ``< D+1`` range slicers and exact ``= D`` probes).

    When ``label_col`` is given (a discrete LIST param whose members carry display aliases) a second
    string column bound to ``label_source`` is emitted so a slicer can show the friendly labels while
    the value measure still reads the underlying value column.
    """
    def _column_block(name, col_type, col_fmt, src):
        lines = [f"\tcolumn {q(name)}", f"\t\tdataType: {col_type}"]
        if col_fmt:
            lines.append(f"\t\tformatString: {col_fmt}")
        lines += [
            f"\t\tlineageTag: {uuid.uuid4()}",
            "\t\tsummarizeBy: none",
            f"\t\tsourceColumn: [{src}]",
            "",
            "\t\tannotation SummarizationSetBy = Automatic",
        ]
        return "\n".join(lines)

    blocks = [_column_block(display_col, tmdl_type, fmt, source_col)]
    if numeric_input:
        blocks[0] += '\n\n\t\textendedProperty ParameterMetadata =\n\t\t\t\t{"version":0}'
    if label_col:
        blocks.append(_column_block(label_col, "string", None, label_source))
    col_block = "\n" + "\n\n".join(blocks) + "\n"

    col_ref = dax_ref(table_name, display_col)
    if value_reader == "min":
        reader_expr = f"IF(ISFILTERED({col_ref}), MIN({col_ref}), {default_literal})"
    elif value_reader == "max":
        reader_expr = f"IF(ISFILTERED({col_ref}), MAX({col_ref}), {default_literal})"
    else:
        reader_expr = f"SELECTEDVALUE({col_ref}, {default_literal})"
    measure = [f"\n\tmeasure {q(measure_name)} = {reader_expr}"]
    if measure_fmt:
        measure.append(f"\t\tformatString: {measure_fmt}")
    measure.append(f"\t\tlineageTag: {uuid.uuid4()}")
    measure.append("\t\tannotation SummarizationSetBy = Automatic")
    measure_block = "\n".join(measure) + "\n"

    partition = (
        f"\tpartition {q(table_name)} = calculated\n"
        f"\t\tmode: import\n"
        f"\t\tsource = {source_expr}\n"
    )
    return (
        f"table {q(table_name)}\n"
        f"\tlineageTag: {uuid.uuid4()}\n"
        f"{col_block}"
        f"{measure_block}\n"
        f"{partition}"
        f"\n\tannotation PBI_Id = {uuid.uuid4().hex}\n"
    )


def param_bucket_table_tmdl(table_name, column_name, labels):
    """Render a disconnected DATATABLE holding a dynamic parameter bucket's ordered labels.

    Uses ``sourceColumn: [Value]`` on the visible display column (matching Power BI's calculated
    table convention and ``migrate_estate._parse_tmdl_columns`` so ``column_binding`` picks it up
    automatically) plus a hidden ``Bucket Order`` column (``sourceColumn: [Order]``) as
    ``sortByColumn`` so visuals preserve the Tableau author's branch order rather than
    alphabetical order.
    """
    tq = q(table_name)
    cq = q(column_name)
    order_col = "Bucket Order" if column_name.lower() != "bucket order" else "Bucket Sort Order"
    oq = q(order_col)
    # Fail loudly if a direct caller passes case-colliding labels (default Analysis Services
    # collation is case-insensitive, so distinct sort keys on case-equal values break refresh).
    if len({str(lbl).casefold() for lbl in labels}) != len(labels):
        raise ValueError("param_bucket_table_tmdl: case-colliding bucket labels cannot use sortByColumn")
    rows = ", ".join(f"{{{_dax_string(lbl)}, {i}}}" for i, lbl in enumerate(labels))
    source_expr = f'DATATABLE("Value", STRING, "Order", INTEGER, {{{rows}}})'
    return (
        f"table {tq}\n"
        f"\tlineageTag: {uuid.uuid4()}\n\n"
        f"\tcolumn {cq}\n"
        f"\t\tdataType: string\n"
        f"\t\tlineageTag: {uuid.uuid4()}\n"
        f"\t\tsummarizeBy: none\n"
        f"\t\tsourceColumn: [Value]\n"
        f"\t\tsortByColumn: {oq}\n\n"
        f"\t\tannotation SummarizationSetBy = Automatic\n\n"
        f"\tcolumn {oq}\n"
        f"\t\tdataType: int64\n"
        f"\t\tisHidden\n"
        f"\t\tformatString: 0\n"
        f"\t\tlineageTag: {uuid.uuid4()}\n"
        f"\t\tsummarizeBy: none\n"
        f"\t\tsourceColumn: [Order]\n\n"
        f"\t\tannotation SummarizationSetBy = Automatic\n\n"
        f"\tpartition {tq} = calculated\n"
        f"\t\tmode: import\n"
        f"\t\tsource = {source_expr}\n\n"
        f"\tannotation PBI_Id = {uuid.uuid4().hex}\n"
    )


def _on_grid(value, minv, maxv, step):
    """An off-grid saved value needs its own row, even if it is close to a grid member."""
    if value is None:
        return True
    v, lo, hi, st = (Decimal(str(n)) for n in (value, minv, maxv, step))
    with localcontext() as ctx:
        ctx.prec = 150
        return lo <= v <= hi and (v - lo) % st == 0


def _numeric_grid(minv, maxv, step, *, real):
    if not real or all(v == v.to_integral_value() for v in (minv, maxv, step)):
        lo, hi, inc = (_range_literal(n, real=real) for n in (minv, maxv, step))
        return f"GENERATESERIES({lo}, {hi}, {inc})"

    # A DOUBLE series adds the step repeatedly: its 0.3 can miss the slicer's exact 0.3.
    # Generate integer grid coordinates, then divide exactly once per value.
    places = max(len(_range_literal(n, real=False).partition(".")[2]) for n in (minv, step))
    with localcontext() as ctx:
        ctx.prec = 150
        lo = int(minv.scaleb(places))
        inc = int(step.scaleb(places))
        hi = lo + inc * int((maxv - minv) // step)
    scale = 10 ** places
    if max(abs(lo), abs(hi), inc, scale) > 2 ** 53:
        raise ValueError("decimal grid exceeds exact numeric picker precision")
    return f'SELECTCOLUMNS(GENERATESERIES({lo}, {hi}, {inc}), "Value", [Value] / {scale})'


def _emit_numeric_list_value_param(param, table_name, value_col, measure_name, tmdl_type, dtype):
    """A discrete numeric (integer/real) LIST parameter -> a DATATABLE of its EXACT members, never
    a GENERATESERIES range (a range would offer every step in between, which is wrong for a picker
    of named choices). When the members carry display aliases (e.g. ``15.`` -> "Current Orders") a
    second string ``<value_col> Label`` column is emitted so a slicer shows the friendly names while
    the value measure still reads the underlying number. Returns the value-param 4-tuple
    ``(tmdl, dtype, warnings, picker_column)`` where ``picker_column`` is the Label column when
    aliases are present, else the value column itself."""
    members = param.get("members") or []
    aliases = {_canon_num_key(k): v for k, v in (param.get("aliases") or {}).items()}
    nfmt = _dec if tmdl_type == "double" else _num
    dax_type = "DOUBLE" if tmdl_type == "double" else "INTEGER"
    fmt = _format_string(param, tmdl_type)

    default_raw = param.get("default")
    try:
        default_literal = nfmt(default_raw)
    except (TypeError, ValueError):
        default_literal = nfmt(members[0])

    labels = [aliases.get(_canon_num_key(m)) for m in members]
    if any(lbl is not None for lbl in labels):
        rows = ", ".join(
            "{" + nfmt(m) + ", " + _dax_string(lbl if lbl is not None else _num(m)) + "}"
            for m, lbl in zip(members, labels))
        source = f'DATATABLE("Value", {dax_type}, "Label", STRING, {{{rows}}})'
        label_col = value_col + " Label"
        tmdl = _value_table_tmdl(
            table_name, display_col=value_col, source_col="Value", tmdl_type=tmdl_type,
            fmt=fmt, source_expr=source, measure_name=measure_name,
            default_literal=default_literal, measure_fmt=fmt,
            label_col=label_col, label_source="Label")
        return tmdl, dtype, [], label_col

    rows = ", ".join("{" + nfmt(m) + "}" for m in members)
    source = f'DATATABLE("Value", {dax_type}, {{{rows}}})'
    tmdl = _value_table_tmdl(
        table_name, display_col=value_col, source_col="Value", tmdl_type=tmdl_type,
        fmt=fmt, source_expr=source, measure_name=measure_name,
        default_literal=default_literal, measure_fmt=fmt)
    return tmdl, dtype, [], value_col


_DATE_DEFAULT_RE = re.compile(
    r"^#(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T](\d{1,2}):(\d{1,2}):(\d{1,2}))?#$")


def _picker_datetime(raw):
    m = _DATE_DEFAULT_RE.fullmatch((raw or "").strip())
    if not m:
        return None
    try:
        value = datetime(*(int(p or 0) for p in m.groups()))
    except ValueError:
        return None
    return value if value >= datetime(1900, 3, 1) else None


def _date_literal(value):
    if value.hour or value.minute or value.second:
        return f'dt"{value.isoformat(timespec="seconds")}"'
    return f"DATE({value.year}, {value.month}, {value.day})"


def _date_picker_source(param, default, date_domain):
    """Return the exact authored date domain where supported, otherwise a disclosed fallback."""
    default_literal = _date_literal(default)
    domain = param.get("domain")
    rng = param.get("range") or {}
    if domain == "list":
        dates = [_picker_datetime(raw) for raw in param.get("members") or []]
        if not dates or None in dates or default not in dates:
            raise ValueError("date list has invalid values or does not contain the saved value")
        if param["datatype"] == "date" and any(value.time() != datetime.min.time() for value in dates):
            raise ValueError("date-only list contains timestamps")
        values = ", ".join(_date_literal(value) for value in dict.fromkeys(dates))
        warnings = ([f"parameter '{param.get('caption')}': date choices use dates, not Tableau aliases"]
                    if param.get("aliases") else [])
        return f'SELECTCOLUMNS({{{values}}}, "Date", [Value])', warnings
    if domain == "range" and rng:
        lo, hi = (_picker_datetime(rng.get(k)) for k in ("min", "max"))
        step = str(rng.get("step") or "1")
        if (not lo or not hi or lo > hi or lo.time() != datetime.min.time()
                or hi.time() != datetime.min.time() or not step.isdecimal()
                or len(step) > 7 or int(step) == 0 or param["datatype"] != "date"
                or rng.get("extra_attributes")):
            raise ValueError("only date ranges with valid day bounds and increments are supported")
        step = int(step)
        if not lo <= default <= hi or default.time() != lo.time() or (default - lo).days % step:
            raise ValueError("saved date is outside the authored date grid")
        cap = _CALENDAR_ROW_CAP if step == 1 else _ROW_CAP
        if (hi - lo).days // step >= cap:
            raise ValueError(f"authored date range exceeds {cap} choices")
        if step == 1:
            return f"CALENDAR({_date_literal(lo)}, {_date_literal(hi)})", []
        series = f"GENERATESERIES(0, {(hi - lo).days}, {step})"
        return f'SELECTCOLUMNS({series}, "Date", DATE({lo.year}, {lo.month}, {lo.day} + [Value]))', []

    lo, hi = date_domain or (default_literal, default_literal)
    if date_domain:
        lo = f"MIN(COALESCE({lo}, {default_literal}), {default_literal})"
        hi = f"MAX(COALESCE({hi}, {default_literal}), {default_literal})"
    source = f"CALENDAR({lo}, {hi})"
    if default.time() != datetime.min.time():
        source = f'DISTINCT(UNION({source}, ROW("Date", {default_literal})))'
    detail = "data dates and the saved value" if date_domain else "the saved day (no date columns identified)"
    if param["datatype"] == "datetime":
        detail += "; only the saved timestamp can include a time of day"
    label = "date range without authored bounds" if domain == "range" else "unrestricted date picker"
    return source, [f"parameter '{param.get('caption')}': {label} is limited to {detail}"]


_FIELD_TOKEN_RE = re.compile(r"\[([^\]]+)\]")
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_PARAM_REF_TOKEN_RE = re.compile(r"\[Parameters?\]\.\[([^\]]+)\]", re.IGNORECASE)
_BEFORE_OP_RE = re.compile(r"(<=|>=|<|>)\s*$")
_AFTER_OP_RE = re.compile(r"^\s*(<=|>=|<|>)")
_TRAILING_PARAM_RE = re.compile(r"\[Parameters?\]\.\[[^\]]+\]\s*$", re.IGNORECASE)
_LEADING_PARAM_RE = re.compile(r"^\s*\[Parameters?\]\.\[[^\]]+\]", re.IGNORECASE)


def _date_param_bound_role(param, calcs):
    """Classify how ``calcs`` compare a date parameter against non-parameter expressions.

    Returns one of ``"lower"`` (only used as a minimum bound such as ``[Date] >= [P]`` or
    ``[P] <= [Date]``), ``"upper"`` (only used as a maximum bound such as ``[Date] <= [P]`` or
    ``[P] >= [Date]``), ``"both"`` (used on both sides across one or more calcs), ``"scalar"``
    (referenced in calcs such as ``DATEDIFF`` without directional bounds), or ``"unused"``.
    """
    keys = _param_keys(param)
    referenced = False
    has_lower = False
    has_upper = False
    for c in calcs or ():
        formula = _LINE_COMMENT_RE.sub("", (c.get("formula") or ""))
        if not formula:
            continue
        for m in _PARAM_REF_TOKEN_RE.finditer(formula):
            if m.group(1).strip().lower() not in keys:
                continue
            referenced = True
            prefix = formula[:m.start()]
            suffix = formula[m.end():]
            mb = _BEFORE_OP_RE.search(prefix)
            if mb:
                lhs = prefix[:mb.start()].rstrip()
                if lhs and not _TRAILING_PARAM_RE.search(lhs):
                    op = mb.group(1)
                    if op in (">=", ">"):
                        has_lower = True
                    elif op in ("<=", "<"):
                        has_upper = True
            ma = _AFTER_OP_RE.search(suffix)
            if ma:
                rhs = suffix[ma.end():].lstrip()
                if rhs and not _LEADING_PARAM_RE.match(rhs):
                    op = ma.group(1)
                    if op in ("<=", "<"):
                        has_lower = True
                    elif op in (">=", ">"):
                        has_upper = True
    if not referenced:
        return "unused"
    if has_lower and has_upper:
        return "both"
    if has_lower:
        return "lower"
    if has_upper:
        return "upper"
    return "scalar"


def classify_date_parameter(param, calcs, *, date_domain=None):
    """Deterministically classify a date/datetime parameter's safe Power BI calendar eligibility.

    A native ``Before``/``After`` calendar picker with ``MAX``/``MIN`` reader is semantically
    faithful ONLY when every calendar day between the table's min and max exists in the picker
    table. On a sparse discrete list (e.g. order dates with weekend/holiday gaps), typing a missing
    day displays that day in the slicer while DAX silently snaps to an adjacent date. On a
    ``datetime`` parameter, a day-level calendar picker cannot represent non-midnight timestamps.
    Those shapes stay on exact discrete ``SELECTEDVALUE`` + ``Dropdown`` controls.
    """
    datatype = (param.get("datatype") or "").lower()
    domain = (param.get("domain") or "").lower()
    bound_role = _date_param_bound_role(param, calcs)
    contiguous_daily = False
    reason = "non-contiguous or non-date"

    if datatype != "date":
        reason = "datetime parameter requires time precision"
    elif param.get("aliases"):
        reason = "aliased date list stays discrete"
    elif domain == "list":
        dates = [_picker_datetime(raw) for raw in (param.get("members") or [])]
        if dates and None not in dates and all(d.time() == datetime.min.time() for d in dates):
            uniq = sorted(set(dates))
            if len(uniq) >= 2 and (uniq[-1] - uniq[0]).days + 1 == len(uniq):
                contiguous_daily = True
                reason = "contiguous daily list"
            else:
                reason = "sparse or single-day discrete date list"
        else:
            reason = "invalid or timestamped date list"
    elif domain == "range" and (param.get("range") or {}):
        rng = param["range"]
        lo, hi = (_picker_datetime(rng.get(k)) for k in ("min", "max"))
        step = str(rng.get("step") or "1")
        if (lo and hi and lo < hi and lo.time() == datetime.min.time()
                and hi.time() == datetime.min.time() and step == "1"
                and not rng.get("extra_attributes")):
            contiguous_daily = True
            reason = "daily continuous date range"
        else:
            reason = "stepped or single-day date range"
    else:
        if date_domain:
            contiguous_daily = True
            reason = "unrestricted daily calendar"
        else:
            reason = "unrestricted date without model date span"

    if contiguous_daily:
        if bound_role == "lower":
            return {"contiguous_daily": True, "bound_role": bound_role,
                    "input_style": "date_after", "reader": "min", "reason": reason}
        return {"contiguous_daily": True, "bound_role": bound_role,
                "input_style": "date_before", "reader": "max", "reason": reason}
    return {"contiguous_daily": False, "bound_role": bound_role,
            "input_style": "choice", "reader": "selectedvalue", "reason": reason}


def _norm_field(name):
    """A comparable key for a field name across Tableau and model spellings: case/space/underscore
    insensitive, with a trailing disambiguating qualifier dropped so Tableau's ``CreatedDate (Intake)``
    matches the model's ``CreatedDate``."""
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\s*\([^)]*\)\s*$", "", name or "").lower())


def compared_date_fields(param, calcs):
    """Normalized names of the fields this parameter is COMPARED AGAINST in any calc.

    A date parameter exists to bracket specific date fields, and the calcs say which:
    ``[Created Date] >= [Parameters].[Start Date] AND ...``. Only formulas that reference this
    parameter are read, and the ``[Parameters].[...]`` references are stripped first so a parameter
    never counts itself or its partner endpoint as a compared field.
    """
    keys = _param_keys(param)
    out = set()
    for c in calcs or ():
        formula = c.get("formula") or ""
        refs = {m.strip().lower() for m in re.findall(r"\[Parameters\]\.\[([^\]]+)\]", formula)}
        if not (refs & keys):
            continue
        for tok in _FIELD_TOKEN_RE.findall(
                re.sub(r"\[Parameters\]\.\[[^\]]+\]", " ", formula)):
            key = _norm_field(tok)
            if key:
                out.add(key)
    return out


def date_picker_domain(date_cols, compared=None):
    """DAX ``(lo, hi)`` scalar expressions spanning a date parameter's domain, or ``None``.

    A Tableau date parameter is a free calendar picker with no data-derived domain at all, so the
    Power BI rebuild has to choose one. ``CALENDARAUTO()`` is the obvious choice and is WRONG: it
    scans *every* date column in the model, so one unrelated column -- a contact birthdate -- drags
    the picker back to 1941 and buries the business range under ~30,000 unusable rows. Restricting to
    the columns wired into the Date dimension does NOT fix it either; a birthdate is legitimately
    wired (measured on a real workbook).

    The honest domain is the date fields the parameter is actually COMPARED AGAINST -- exactly the
    dates it exists to bracket. Falls back to the full candidate set when nothing matches (a domain
    that is too wide is merely awkward; one that excludes the real dates would be wrong), and the
    caller uses the saved date when there are no candidates at all.
    """
    cols = sorted({(t, c) for t, c in (date_cols or ()) if t and c})
    if not cols:
        return None
    if compared:
        narrowed = [(t, c) for t, c in cols if _norm_field(c) in compared]
        if narrowed:
            cols = narrowed

    def _fold(fn, terms):
        return terms[0] if len(terms) == 1 else f"{fn}X({{{', '.join(terms)}}}, [Value])"

    lo = _fold("MIN", [f"MIN({dax_ref(t, c)})" for t, c in cols])
    hi = _fold("MAX", [f"MAX({dax_ref(t, c)})" for t, c in cols])
    return lo, hi


def _string_picker_labels(param):
    """A label may be used as a picker key only if it identifies one underlying value."""
    aliases = {_unescape_member(k): v for k, v in (param.get("aliases") or {}).items() if v}
    labels = {m: aliases.get(m, m) for m in (param.get("members") or [])}
    if all(value == label for value, label in labels.items()):
        return {}, []
    if len({label.casefold() for label in labels.values()}) != len(labels):
        return {}, [f"parameter '{param.get('caption')}': duplicate display aliases; "
                    "picker uses raw values to keep selections distinct"]
    return labels, []


def _emit_one_value_param(param, table_name, column_name, measure_name, date_domain=None,
                          string_labels=None, date_classification=None, source_col_target=None):
    """Build one scalar picker; the optional last item names its report control contract.
    ``picker_column`` is the table column a slicer should bind to (the friendly Label column for an
    aliased list, else the value column)."""
    datatype = param.get("datatype", "string")
    tmdl_type, dtype = _TYPE_MAP.get(datatype, ("string", "text"))

    if datatype in ("integer", "real"):
        # A discrete LIST parameter enumerates explicit members -> a DATATABLE of exactly those
        # values. Only a true 'range' parameter (a slider) keeps the GENERATESERIES path below.
        if param.get("domain") == "list":
            if not param.get("members"):
                raise ValueError("numeric list has no choices")
            return (*_emit_numeric_list_value_param(
                param, table_name, column_name, measure_name, tmdl_type, dtype), None)
        minv, maxv, step, default, count, warnings = _synth_range(param)
        real = datatype == "real"

        def nfmt(value):
            return _range_literal(value, real=real)

        series = _numeric_grid(minv, maxv, step, real=real)
        # Keep an off-grid Tableau default selectable by unioning it into the series.
        if not _on_grid(default, minv, maxv, step):
            series = f'DISTINCT(UNION({series}, ROW("Value", {nfmt(default)})))'
        fmt = _format_string(param, tmdl_type)
        if real and not fmt.endswith("%"):
            places = max(len(nfmt(v).partition(".")[2]) for v in (minv, step, default))
            fmt = "0." + "0" * max(2, min(places, 12))
        numeric_input = 1 < count <= _WHAT_IF_CAP
        default_literal = nfmt(default)
        # GENERATESERIES emits its column literally named "Value".
        tmdl = _value_table_tmdl(
            table_name, display_col=column_name, source_col="Value", tmdl_type=tmdl_type,
            fmt=fmt, source_expr=series, measure_name=measure_name,
            default_literal=default_literal, measure_fmt=fmt, numeric_input=numeric_input)
        return tmdl, dtype, warnings, column_name, "numeric" if numeric_input else "choice"

    if datatype == "string":
        members = param.get("members") or []
        if not members:
            if (param.get("domain") == "list" and source_col_target
                    and isinstance(source_col_target, tuple) and len(source_col_target) == 2):
                # Dynamic Tableau list parameter populated from a model column (`source-field`):
                # materialize a disconnected DISTINCT() picker table backed by that column so
                # parameter-driven flags & slicers stay live without freezing a static list.
                stbl, scol = source_col_target
                sref = f"'{stbl.replace(chr(39), chr(39)*2)}'[{scol.replace(']', ']]')}]"
                source = f'SELECTCOLUMNS(FILTER(DISTINCT({sref}), NOT ISBLANK({sref})), "Value", {sref})'
                default_literal = _dax_string(_unescape_member(param.get("default")))
                tmdl = _value_table_tmdl(
                    table_name, display_col=column_name, source_col="Value", tmdl_type="string",
                    fmt=None, source_expr=source, measure_name=measure_name,
                    default_literal=default_literal, measure_fmt=None)
                return tmdl, dtype, [], column_name, None
            raise ValueError("free-form text cannot drive a DAX scalar; no fixed text choices")
        label_col = column_name + " Label" if string_labels else None
        label_schema = ', "Label", STRING' if label_col else ""
        rows = ", ".join(
            "{" + _dax_string(m) + (", " + _dax_string(string_labels[m]) if label_col else "") + "}"
            for m in members)
        source = f'DATATABLE("Value", STRING{label_schema}, {{{rows}}})'
        default_literal = _dax_string(_unescape_member(param.get("default")))
        tmdl = _value_table_tmdl(
            table_name, display_col=column_name, source_col="Value", tmdl_type="string",
            fmt=None, source_expr=source, measure_name=measure_name,
            default_literal=default_literal, measure_fmt=None,
            label_col=label_col, label_source="Label")
        return tmdl, dtype, [], label_col or column_name, None

    if datatype in ("date", "datetime"):
        default = _picker_datetime(param.get("default"))
        if default is None or (datatype == "date" and default.time() != datetime.min.time()):
            raise ValueError("invalid saved date or timestamp")
        source_expr, warnings = _date_picker_source(param, default, date_domain)
        fmt = "yyyy-MM-dd HH:mm:ss" if datatype == "datetime" else "yyyy-MM-dd"
        cls = date_classification or classify_date_parameter(param, None, date_domain=date_domain)
        tmdl = _value_table_tmdl(
            table_name, display_col=column_name, source_col="Date", tmdl_type="dateTime",
            fmt=fmt, source_expr=source_expr, measure_name=measure_name,
            default_literal=_date_literal(default), measure_fmt=fmt,
            value_reader=cls["reader"])
        return tmdl, dtype, warnings, column_name, cls["input_style"]

    raise ValueError(f"unsupported datatype {datatype}")
# FIELD PARAMETERS  (Tableau dimension/measure *swap* calcs -> Power BI field parameter)
# =============================================================================
#
# When a Tableau calc is `CASE/IF [Parameters].[X] WHEN <lit> THEN [bareFieldA]
# WHEN <lit> THEN [bareFieldB] ... END` -- i.e. the parameter chooses *which field*
# to show -- the faithful Power BI construct is a **field parameter**: a 3-column
# calculated table (Display / Fields / Order) whose Fields column carries
# `extendedProperty ParameterMetadata = {"version":3,"kind":2}` and whose partition
# is a list of `("Display", NAMEOF('Table'[Field]), order)` tuples. The user picks a
# value with a slicer and every visual that uses the field-parameter column swaps the
# underlying field. The table is named after the **calc** it replaces (the user drops
# the calc on the shelf in Tableau), NOT the parameter. Field-parameter tables go in
# model.tmdl's table list but are NEVER wired into relationships.tmdl.

_FIELD_ONLY = re.compile(r"^\s*\[([^\]]+)\]\s*$")
_NUMERIC_LITERAL = re.compile(r"^-?\d+(?:\.\d+)?$")
_INVALID_FS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
# A swap branch's compared value must be a lone literal (quoted string or number); a
# compound/typed condition (``... AND ...``, another comparison) is NOT a clean swap.
_SIMPLE_MEMBER = re.compile(r"""^\s*("[^"]*"|'[^']*'|-?\d+(?:\.\d+)?)\s*$""")


def dax_ref(table, field, *, measure=False):
    """A DAX column/measure reference with DAX (not TMDL) escaping.

    DAX escapes a table name's `'` by doubling it and a column/measure name's `]` by
    doubling it -- this is DIFFERENT from TMDL identifier quoting (``q``), so a dedicated
    helper is required for the ``NAMEOF`` targets inside a field-parameter partition.
    A measure reference is model-global and carries no table qualifier.
    """
    fld = (field or "").replace("]", "]]")
    if measure:
        return f"[{fld}]"
    tbl = (table or "").replace("'", "''")
    return f"'{tbl}'[{fld}]"


def _is_numeric_literal(s):
    return bool(_NUMERIC_LITERAL.match((s or "").strip()))


def _canon_num_key(s):
    """Canonical key for matching a swap branch literal to a parameter alias key. Numeric values
    compare by value so a branch ``1`` matches an alias keyed ``1.`` or ``1.0`` (Tableau commonly
    serializes integer alias keys with a trailing dot); everything else compares case-insensitively.
    Uses ``float`` directly so trailing-dot forms like ``"1."`` (which a strict regex rejects) still
    canonicalize."""
    t = (s or "").strip()
    try:
        f = float(t)
    except (TypeError, ValueError):
        return t.lower()
    return str(int(f)) if f == int(f) else ("%.10g" % f)


def _safe_filename(name):
    """A filesystem-safe ``.tmdl`` part filename for a field-parameter table whose model
    name may contain `` / \\ : * ? " < > | `` (calc captions are user-authored)."""
    base = _INVALID_FS.sub("_", name or "").strip().rstrip(".") or "field_parameter"
    return base + ".tmdl"


def _canon_ws(s):
    return re.sub(r"\s+", " ", (s or "").strip().lower())


# A single null-relabel guard branch: ``ISNULL(<case-swap>) AND [Parameters].[X] = <lit>
# THEN <string-literal>`` -- the shape Tableau authors wrap around a clean swap to give NULL
# rows a per-selection caption. Both operand orders of the ``=`` are accepted.
_NULL_LABEL_BRANCH = re.compile(
    r"""(?isx)^\s*isnull\s*\(\s*(?P<case>case\s*\[Parameters\]\.\[[^\]]+\].*?\bend\b)\s*\)\s*
        and\s*(?:
            \[Parameters\]\.\[(?P<ctrlA>[^\]]+)\]\s*=\s*(?P<litA>"[^"]*"|'[^']*'|-?\d+(?:\.\d+)?)
          | (?P<litB>"[^"]*"|'[^']*'|-?\d+(?:\.\d+)?)\s*=\s*\[Parameters\]\.\[(?P<ctrlB>[^\]]+)\]
        )\s*\bthen\b\s*(?:"[^"]*"|'[^']*')\s*$""")

_CASE_SWAP_RE = re.compile(r"(?is)case\s*\[Parameters\]\.\[[^\]]+\].*?\bend\b")


def _reduce_null_labeled_swap(f):
    """Reduce a NULL-labeled dimension-swap calc to its core ``CASE`` swap, else return ``f``.

    Tableau users routinely wrap a clean field swap in per-selection NULL relabeling::

        IF ISNULL(CASE [Parameters].[X] WHEN 1 THEN [A] ... END) AND [Parameters].[X] = 1
            THEN "No A"
        ELSEIF ISNULL(CASE ... END) AND [Parameters].[X] = 2 THEN "No B"
        ...
        ELSE CASE [Parameters].[X] WHEN 1 THEN [A] ... END
        END

    The ELSE branch is the true swap; every earlier branch only substitutes a caption for the
    swapped field's NULL rows (cosmetic in Power BI, where a swapped column's blanks render as
    blank). When the shape matches EXACTLY -- an ELSE that is a clean ``[Parameters]``-driven
    ``CASE`` swap, and every earlier branch an ``ISNULL(<same swap>) AND [Parameters].[X] =
    <lit> THEN <string-literal>`` relabel over that SAME controller/swap -- return the ELSE
    swap so detection proceeds. Any deviation returns ``f`` unchanged (fail-closed)."""
    if not f:
        return f
    low = f.lower()
    if "isnull" not in low or "case" not in low or "then" not in low:
        return f
    norm = re.sub(r"(?is)\belse\s+if\b", "ELSEIF", f).strip()
    if not re.match(r"(?is)^if\b", norm):
        return f
    cases = _CASE_SWAP_RE.findall(norm)
    if not cases:
        return f
    cand = cases[0].strip()
    sw = _detect_case_swap(cand, "dimension")
    if not sw:
        return f  # inner CASE is not a clean bare-field swap
    ctrl = _canon_ws(sw["controller"])
    cand_c = _canon_ws(cand)
    if any(_canon_ws(c) != cand_c for c in cases):
        return f  # every embedded swap must be byte-identical to the ELSE swap
    body = re.sub(r"(?is)^if\b\s*", "", norm)
    body = re.sub(r"(?is)\bend\b\s*$", "", body).strip()  # drop the outer IF's trailing END
    segs = re.split(r"(?is)\belseif\b", body)
    last = segs[-1]
    else_parts = re.split(r"(?is)\belse\b", last)
    if len(else_parts) != 2:
        return f  # need exactly one ELSE (the true swap)
    if _canon_ws(else_parts[1]) != cand_c:
        return f  # ELSE body must be exactly the swap
    guard_branches = [s for s in segs[:-1]] + [else_parts[0]]
    for gb in guard_branches:
        m = _NULL_LABEL_BRANCH.match(gb.strip())
        if not m:
            return f  # a non-else branch is not a pure NULL relabel -> not this shape
        if _canon_ws(m.group("case")) != cand_c:
            return f  # its ISNULL guard must wrap the SAME swap
        gctrl = m.group("ctrlA") or m.group("ctrlB") or ""
        if _canon_ws(gctrl) != ctrl:
            return f  # relabel condition must test the SAME controller
    return cand


def detect_field_swap(formula, *, role="measure"):
    """Recognise a Tableau field-*swap* calc and return its structure, else ``None``.

    Returns ``{controller, branches:[{label, field, is_else?}], role, form}`` only when the
    formula is a clean ``[Parameters].[X]``-driven ``CASE`` or ``IF`` whose every branch is a
    BARE field reference (no arithmetic/extra tokens) and there are >= 2 branches. Keywords are
    case-insensitive and a glued ``]END`` is tolerated. A swap wrapped in per-selection NULL
    relabeling (``IF ISNULL(<swap>) AND [Parameters].[X]=k THEN "caption" ... ELSE <swap> END``)
    is reduced to its core swap first. Anything else (arithmetic, nested calls, a non-parameter
    controller) returns ``None`` so it falls through to normal calc translation.
    """
    if not formula or not formula.strip():
        return None
    f = _reduce_null_labeled_swap(formula.strip())
    low = f.lower()
    if low.startswith("case"):
        return _detect_case_swap(f, role)
    if low.startswith("if"):
        return _detect_if_swap(f, role)
    return None


def _detect_case_swap(f, role):
    head = re.match(r"(?is)^case\s*\[Parameters\]\.\[([^\]]+)\]\s*(.*)$", f)
    if not head:
        return None
    controller = head.group(1).strip()
    body = re.sub(r"(?is)\bend\b\s*$", "", head.group(2)).strip()
    chunks = re.split(r"(?is)\bwhen\b", body)
    if chunks and chunks[0].strip():
        return None  # content before the first WHEN -> not a clean swap
    clauses = chunks[1:]
    if len(clauses) < 2:
        return None
    branches, else_field = [], None
    for i, clause in enumerate(clauses):
        parts = re.split(r"(?is)\belse\b", clause)
        m = re.match(r"(?is)^\s*(.+?)\s*\bthen\b\s*\[([^\]]+)\]\s*$", parts[0])
        if not m or not _SIMPLE_MEMBER.fullmatch(m.group(1)):
            return None
        branches.append({"label": _unescape_member(m.group(1).strip()), "field": m.group(2).strip()})
        if len(parts) > 1:
            if i != len(clauses) - 1 or len(parts) > 2:
                return None
            em = _FIELD_ONLY.match(parts[1])
            if not em:
                return None
            else_field = em.group(1).strip()
    if else_field:
        branches.append({"label": None, "field": else_field, "is_else": True})
    if len(branches) < 2:
        return None
    return {"controller": controller, "branches": branches,
            "role": (role or "measure").lower(), "form": "case"}


def _parse_if_condition(cond):
    """Pull ``(controller, member_value)`` from a single IF-branch condition that compares
    ``[Parameters].[X]`` to a simple literal, accepting EITHER operand order
    (``[Parameters].[X] = "A"`` or ``"A" = [Parameters].[X]``). Returns ``None`` for
    compound/typed conditions (``AND``/``OR``, a non-literal value, a field-to-field
    comparison) so non-swap IFs fall through to normal translation."""
    c = cond.strip()
    m = re.match(r"(?is)^\[Parameters\]\.\[([^\]]+)\]\s*=\s*(.+)$", c)
    if m and _SIMPLE_MEMBER.match(m.group(2)):
        return m.group(1).strip(), m.group(2).strip()
    m = re.match(r"(?is)^(.+?)\s*=\s*\[Parameters\]\.\[([^\]]+)\]$", c)
    if m and _SIMPLE_MEMBER.match(m.group(1)):
        return m.group(2).strip(), m.group(1).strip()
    return None


def _detect_if_swap(f, role):
    # Tableau accepts both one-word ``ELSEIF`` and two-word ``ELSE IF`` (a nested IF, each
    # closed by its own END). Normalise ``ELSE IF`` -> ``ELSEIF`` and strip the resulting run
    # of trailing ENDs so both spellings parse identically.
    norm = re.sub(r"(?is)\belse\s+if\b", "ELSEIF", f)
    body = re.sub(r"(?is)(?:\s*\bend\b)+\s*$", "", norm).strip()
    body = re.sub(r"(?is)^if\b\s*", "", body)
    segs = re.split(r"(?is)\belseif\b", body)
    branches, else_field, controllers = [], None, []
    for i, seg in enumerate(segs):
        parts = re.split(r"(?is)\belse\b", seg)
        m = re.match(r"(?is)^\s*(.+?)\s*\bthen\b\s*\[([^\]]+)\]\s*$", parts[0])
        if not m:
            return None
        cond = _parse_if_condition(m.group(1))
        if not cond:
            return None
        controllers.append(cond[0])
        branches.append({"label": _unescape_member(cond[1]), "field": m.group(2).strip()})
        if len(parts) > 1:
            if i != len(segs) - 1 or len(parts) > 2:
                return None
            em = _FIELD_ONLY.match(parts[1])
            if not em:
                return None
            else_field = em.group(1).strip()
    if else_field:
        branches.append({"label": None, "field": else_field, "is_else": True})
    if len({c.lower() for c in controllers}) != 1 or len(branches) < 2:
        return None
    return {"controller": controllers[0], "branches": branches,
            "role": (role or "measure").lower(), "form": "if"}


def _uniquify_label(label, used_labels, owner, warnings):
    base, i, final = label, 2, label
    while final.lower() in used_labels:
        final, i = f"{base} ({i})", i + 1
    if final != label:
        warnings.append(
            f"field-swap '{owner}': duplicate option label '{label}' renamed to '{final}'")
    used_labels.add(final.lower())
    return final


def field_param_fields_column(table_name):
    """Name of a field-parameter table's hidden ``Fields`` column (its ``groupByColumn``).

    Single source of truth: the TMDL writer below and the report-side pre-selection both need this
    name, and a field parameter's SELECTABLE identity is this column -- not the visible display
    column. That was established by rendering four labelled variants of the same slicer side by
    side (display column / group-by column / composite of both / order column): only the group-by
    variant opened on the authored value; the other three read "All".
    """
    return f"{table_name} Fields"


def _field_param_table_tmdl(table_name, entries):
    """Render the canonical 3-column field-parameter table. ``entries`` is a list of
    ``(display_label, dax_ref_string, order_int)``; the Fields column carries the
    ``ParameterMetadata`` extended property that marks the table as a field parameter."""
    fields_col = field_param_fields_column(table_name)
    order_col = f"{table_name} Order"
    tq, fq, oq = q(table_name), q(fields_col), q(order_col)

    display = (
        f"\n\tcolumn {tq}\n"
        f"\t\tdataType: string\n"
        f"\t\tlineageTag: {uuid.uuid4()}\n"
        f"\t\tsummarizeBy: none\n"
        f"\t\tsourceColumn: [Value1]\n"
        f"\t\tsortByColumn: {oq}\n"
        f"\t\trelatedColumnDetails\n"
        f"\t\t\tgroupByColumn: {fq}\n"
        f"\n\t\tannotation SummarizationSetBy = Automatic\n"
    )
    fields = (
        f"\n\tcolumn {fq}\n"
        f"\t\tdataType: string\n"
        f"\t\tisHidden\n"
        f"\t\tlineageTag: {uuid.uuid4()}\n"
        f"\t\tsummarizeBy: none\n"
        f"\t\tsourceColumn: [Value2]\n"
        f"\t\tsortByColumn: {oq}\n"
        f"\t\textendedProperty ParameterMetadata =\n"
        f"\t\t\t\t{{\n"
        f'\t\t\t\t  "version": 3,\n'
        f'\t\t\t\t  "kind": 2\n'
        f"\t\t\t\t}}\n"
        f"\n\t\tannotation SummarizationSetBy = Automatic\n"
    )
    order = (
        f"\n\tcolumn {oq}\n"
        f"\t\tdataType: int64\n"
        f"\t\tisHidden\n"
        f"\t\tformatString: 0\n"
        f"\t\tlineageTag: {uuid.uuid4()}\n"
        f"\t\tsummarizeBy: sum\n"
        f"\t\tsourceColumn: [Value3]\n"
        f"\n\t\tannotation SummarizationSetBy = Automatic\n"
    )
    rows = ",\n".join(
        f"\t\t\t\t({_dax_string(label)}, NAMEOF({ref}), {order_i})"
        for (label, ref, order_i) in entries)
    partition = (
        f"\tpartition {tq} = calculated\n"
        f"\t\tmode: import\n"
        f"\t\tsource =\n"
        f"\t\t\t\t{{\n"
        f"{rows}\n"
        f"\t\t\t\t}}\n"
    )
    return (
        f"table {tq}\n"
        f"\tlineageTag: {uuid.uuid4()}\n"
        f"{display}"
        f"{fields}"
        f"{order}"
        f"\n{partition}"
        f"\n\tannotation PBI_Id = {uuid.uuid4().hex}\n"
    )


class MeasureSynthesizer:
    """Allocates aggregating measures for measure-swap candidates that resolve to raw columns.

    A field parameter can only ``NAMEOF`` a column or a measure, and a ``NAMEOF``'d *raw column* is
    consumed as a GROUP-BY (row-level detail) in the visual -- never aggregated -- so a measure-role
    swap pointed at a base column explodes the table to row grain instead of collapsing to the
    selected dimension. This allocates one default-``SUM`` measure per distinct ``(table, column)``
    (named ``Total <column>``) so every measure-swap option aggregates; identical candidates shared
    across several swaps reuse one measure. Collected ``definitions`` are emitted into ``_Measures``.
    """

    def __init__(self, measures_table="_Measures", *, reserved_names=None, agg="SUM"):
        self.measures_table = measures_table
        self.agg = agg
        self._used = reserved_names if reserved_names is not None else set()
        self._cache = {}
        self.definitions = []

    def aggregate(self, table, column):
        """Return ``(measures_table, measure_name)`` for an aggregating measure over
        ``table[column]`` -- creating and recording it on first request, reusing it after."""
        key = ((table or "").lower(), (column or "").lower())
        name = self._cache.get(key)
        if name is None:
            name = _uniquify(f"Total {column}", self._used)
            self._cache[key] = name
            self.definitions.append({
                "name": name,
                "dax": f"{self.agg}({dax_ref(table, column)})",
                "agg": self.agg,
                "source_table": table,
                "source_column": column,
                "tableau_formula": f"{self.agg}([{column}])",
            })
        return (self.measures_table, name)


def emit_field_parameter(display_name, swap, *, field_locator, used_names, label_aliases=None,
                         measure_synth=None, default_key=None, controller_type=None):
    """Build a Power BI field-parameter table for one Tableau swap calc.

    ``field_locator(field) -> (table, column, is_measure) | None`` resolves a bare Tableau field
    ref to its landed model home. Branches whose field does not resolve are dropped (fail-closed);
    if fewer than 2 survive the swap is NOT converted (``ok=False``) and the caller leaves the calc
    for normal translation (which stubs it). Display labels are de-duplicated.

    For a MEASURE-role swap, a candidate that resolves to a raw column is aggregated through a
    synthesized default-``SUM`` measure (via ``measure_synth``) so the swap collapses the visual to
    the selected grain instead of listing row-level values. Returns a dict
    ``{ok, table_name, part_filename, tmdl, role, display_col, entries, default_index, measures,
    warnings}`` where ``measures`` are the aggregating measures this swap created (to emit into
    ``_Measures``).

    ``default_key`` is the controlling Tableau parameter's DEFAULT value (e.g. ``"2"``). The branch
    it selects becomes ``default_index`` -- the slot a visual seeds with, so an unselected field
    parameter starts on the field Tableau started on instead of on whichever branch happened to be
    written first. Unmatched / absent -> ``0`` (the historical seed), so this is byte-neutral until
    a default is actually supplied.
    """
    warnings = []
    branches = swap.get("branches") or []
    role = swap.get("role", "measure")
    label_aliases = label_aliases or {}

    table_name = _uniquify(display_name, used_names)
    def selector_key(value):
        return value if controller_type == "string" else _canon_num_key(value)

    norm_aliases = {selector_key(_unescape_member(k)): v for k, v in label_aliases.items() if v}

    # phase 1 -- resolve each branch field to its model home (drop unresolved, fail-closed)
    resolved, used_labels = [], set()
    for br in branches:
        field = br.get("field")
        loc = field_locator(field) if field_locator else None
        if not loc:
            warnings.append(
                f"field-swap '{display_name}': branch field [{field}] did not resolve to a model "
                f"column; branch dropped")
            continue
        table, col, is_measure = loc
        raw = br.get("label")
        if br.get("is_else") or raw is None:
            label = col
        elif selector_key(raw) in norm_aliases:
            label = norm_aliases[selector_key(raw)]
        elif controller_type != "string" and _is_numeric_literal(raw):
            label = col  # numeric measure-swap selector -> use the field's own name
        else:
            label = raw
        label = _uniquify_label(label, used_labels, display_name, warnings)
        resolved.append((label, table, col, bool(is_measure), raw))

    if len(resolved) < 2:
        used_names.discard(table_name.lower())
        warnings.append(
            f"field-swap '{display_name}': fewer than 2 branches resolved; not converted to a "
            f"field parameter (left for normal translation)")
        return {"ok": False, "table_name": None, "part_filename": None, "tmdl": None,
                "role": role, "display_col": None, "entries": [], "default_index": 0,
                "measures": [], "warnings": warnings}

    # phase 2 -- build the NAMEOF refs; for a measure swap, point each raw-column candidate at a
    # synthesized aggregating measure (only now that the swap is confirmed convertible).
    synth = measure_synth if measure_synth is not None else MeasureSynthesizer()
    before = len(synth.definitions)
    entries, struct_entries = [], []
    default_index = 0
    default_norm = selector_key(_unescape_member(default_key)) if default_key is not None else None
    for order_i, (label, table, col, is_measure, raw) in enumerate(resolved):
        if default_norm is not None and raw is not None and selector_key(raw) == default_norm:
            default_index = order_i
        if role == "measure" and not is_measure:
            e_table, e_col = synth.aggregate(table, col)
            e_is_measure = True
        else:
            e_table = table or (synth.measures_table if is_measure else table)
            e_col, e_is_measure = col, is_measure
        ref = dax_ref(e_table, e_col, measure=e_is_measure)
        entries.append((label, ref, order_i))
        # ``ref`` is carried on the struct entry because it is the VALUE the hidden Fields column
        # holds: the partition writes ``NAMEOF(<ref>)`` and NAMEOF evaluates to that reference's
        # text. A report-side pre-selection has to match the Fields column (see
        # ``_field_param_selection``), and deriving the literal from the same string that built the
        # row makes the two identical by construction rather than by a second, driftable rule.
        struct_entries.append({"label": label, "table": e_table, "column": e_col,
                               "is_measure": e_is_measure, "order": order_i, "ref": ref})
    measures_created = synth.definitions[before:]

    if role == "measure":
        warnings.append(
            f"field-swap '{display_name}': measure swap aggregates each field with a synthesized "
            f"SUM measure; verify non-additive measures (AVG/COUNTD/ratios)")

    # ``display_col`` == ``table_name``: the canonical field-parameter table names its visible
    # display column after the table itself (see ``_field_param_table_tmdl``); the report-side
    # ``fieldParameters`` expansion binds each slot to '<table_name>'[<table_name>].
    return {"ok": True, "table_name": table_name,
            "part_filename": _safe_filename(table_name),
            "role": role, "display_col": table_name,
            "fields_col": field_param_fields_column(table_name),
            "order_col": f"{table_name} Order",
            "entries": struct_entries,
            "default_index": default_index,
            "measures": measures_created,
            "tmdl": _field_param_table_tmdl(table_name, entries), "warnings": warnings}


def emit_field_parameters(calcs, *, field_locator, used_names=None, existing_tables=None,
                          label_aliases_by_controller=None, field_locator_for=None,
                          defaults_by_controller=None, types_by_controller=None,
                          use_scalar_aggregate=None, parameters=None):
    """Detect every field-swap calc in ``calcs`` and emit a field-parameter table per swap.

    Returns ``{parts:[(filename, tmdl)], table_names:[...], consumed:set(names), warnings:[...]}``.
    ``consumed`` is the set of calc names that became field-parameter tables -- the caller must NOT
    also translate them as measures/columns. A non-swap calc that references a consumed swap calc
    cannot use it as a scalar; that dependency is reported as a warning (the dependent will stub).
    ``used_names`` (a shared lowercased set) keeps table names unique across the whole model.

    ``field_locator_for`` (optional, ``calc -> locator | None``) selects a PER-CALC locator, so a
    swap authored in one datasource island of a consolidated workbook resolves its branch fields
    against THAT island. It is the field-parameter peer of the ``resolve_for`` the measure and
    calculated-column paths already take: in a multi-datasource model the same caption (``Program
    Name``) is exposed by several island copies of a table, so the POOLED resolver fails closed on
    the collision and every branch is dropped -- silently demoting a whole swap to an untranslatable
    calc. Falls back to ``field_locator`` whenever the callback is absent or returns ``None``, so
    the single-datasource path is byte-for-byte unchanged.

    ``defaults_by_controller`` (optional, ``{controller_lower: default value}``) carries each
    controlling Tableau parameter's DEFAULT selection, so the emitted spec records which candidate
    a visual should seed with. Without it every swap seeds on its first branch, which is only the
    Tableau default by coincidence.

    ``use_scalar_aggregate(calc, swap)`` identifies a measure swap whose raw branches must stay
    available to the caller's scalar aggregate translator instead of receiving synthesized SUMs.
    A declared parameter shared by several calculations without a dimension swap also stays
    scalar: one value picker drives all its measures instead of separate field-parameter tables
    that only the first chart's slicer would control.
    """
    used = used_names if used_names is not None else set()
    if used_names is None and existing_tables:
        for t in existing_tables:
            used.add((t or "").lower())
    label_aliases_by_controller = label_aliases_by_controller or {}
    defaults_by_controller = defaults_by_controller or {}
    types_by_controller = types_by_controller or {}

    swaps = []
    for c in (calcs or []):
        name = c.get("name") or c.get("caption")
        sw = detect_field_swap(c.get("formula") or "", role=(c.get("role") or "measure"))
        if not sw or not name:
            continue
        scoped = field_locator_for(c) if field_locator_for is not None else None
        locator = scoped if scoped is not None else field_locator
        if sw["role"] == "measure" and locator and use_scalar_aggregate and use_scalar_aggregate(c, sw):
            targets = [locator(b["field"]) for b in sw["branches"]]
            if all(target and not target[2] for target in targets):
                # Keep the original row expression for the authored aggregate iterator, not SUM.
                continue
        swaps.append((name, sw, locator, c))
    if swaps and parameters:
        # Count distinct calc consumers, not references: a formula can use both the caption and
        # internal ID of the same parameter. A field parameter cannot also drive a scalar reader.
        used_by = {}
        for i, c in enumerate(calcs):
            for key in _parameter_reference_keys(c.get("formula") or ""):
                used_by.setdefault(key, set()).add(i)
        dimension_controllers = {sw["controller"].lower() for _, sw, _, _ in swaps
                                 if sw["role"] != "measure"}
        shared = set()
        for param in parameters:
            keys = _param_keys(param) - {""}
            consumers = {i for key in keys for i in used_by.get(key, ())}
            if keys.isdisjoint(dimension_controllers) and (
                    len(consumers) + bool(param.get("referenced_in_annotations")) > 1):
                shared.update(keys)
        swaps = [(name, sw, loc, c) for name, sw, loc, c in swaps
                 if sw["role"] != "measure" or sw["controller"].lower() not in shared]
    swap_names_lower = {name.lower() for name, _, _, _ in swaps}

    warnings = []
    for c in (calcs or []):
        name = c.get("name") or c.get("caption") or ""
        if name.lower() in swap_names_lower:
            continue
        refs = {r.strip().lower() for r in re.findall(r"\[([^\]]+)\]", c.get("formula") or "")}
        hit = swap_names_lower & refs
        if hit:
            warnings.append(
                f"calc '{name}' references field-swap calc(s) {sorted(hit)} which become report-only "
                f"field parameters; '{name}' cannot reference them as a scalar and will stub (=0)")

    # synthesized aggregating measures share one allocator across all swaps so a candidate offered by
    # several measure swaps (e.g. Sales) reuses one ``Total Sales`` measure. Reserve against model
    # table names and the non-swap calc names (which become their own measures) to avoid clashes.
    synth_reserved = set(used)
    for c in (calcs or []):
        nm = (c.get("name") or c.get("caption") or "").strip().lower()
        if nm and nm not in swap_names_lower:
            synth_reserved.add(nm)
    synth = MeasureSynthesizer(reserved_names=synth_reserved)

    parts, table_names, consumed, used_files, specs = [], [], set(), set(), []
    for name, sw, locator, src_calc in swaps:
        ctrl = (sw.get("controller") or "").lower()
        aliases = label_aliases_by_controller.get(ctrl, {})
        res = emit_field_parameter(name, sw, field_locator=locator, used_names=used,
                                   label_aliases=aliases, measure_synth=synth,
                                   default_key=defaults_by_controller.get(ctrl),
                                   controller_type=types_by_controller.get(ctrl))
        warnings.extend(res.get("warnings") or [])
        if not res.get("ok"):
            continue
        fn = res["part_filename"]
        base, ext = (fn[:-5], ".tmdl") if fn.endswith(".tmdl") else (fn, "")
        final, i = fn, 2
        while final.lower() in used_files:
            final, i = f"{base}_{i}{ext}", i + 1
        used_files.add(final.lower())
        parts.append((final, res["tmdl"]))
        table_names.append(res["table_name"])
        consumed.add(name)
        # report-side spec: lets a visual EXPAND this parameter (seed projection + fieldParameters
        # block). Kept in detection order so the self-service table's slot order is stable.
        specs.append({"calc_name": name, "table_name": res["table_name"],
                      "display_col": res["display_col"],
                      "fields_col": res.get("fields_col"),
                      "order_col": res.get("order_col"),
                      "internal_name": src_calc.get("internal_name"),
                      "datasource": src_calc.get("datasource"),
                      "role": res.get("role"),
                      "controller": sw.get("controller"),
                      "default_index": res.get("default_index") or 0,
                      "entries": res.get("entries") or []})
    return {"parts": parts, "table_names": table_names, "consumed": consumed,
            "specs": specs, "measures": synth.definitions, "warnings": warnings}


# =============================================================================
# VALUE PARAMETERS  (Tableau scalar param used inside a calc -> what-if table + measure)
# =============================================================================

def _uniquify_reserved(name, reserved_lower, *, prefer_suffix=None):
    """Pick a model-unique name against a shared lowercased ``reserved_lower`` set spanning every
    table/column/measure already in the model (Tabular forbids a measure name equal to ANY column
    name anywhere). Tries the bare ``name`` first; if it is taken and ``prefer_suffix`` is given,
    tries ``name + prefer_suffix`` next; then appends incrementing integers. The chosen name is
    added to ``reserved_lower``.
    """
    candidates = [name] + ([name + prefer_suffix] if prefer_suffix else [])
    for cand in candidates:
        if cand.lower() not in reserved_lower:
            reserved_lower.add(cand.lower())
            return cand
    base, final, i = candidates[-1], candidates[-1], 2
    while final.lower() in reserved_lower:
        final, i = f"{base} {i}", i + 1
    reserved_lower.add(final.lower())
    return final


def _resolve_dynamic_source_field(source_field, field_locator):
    """Resolve a Tableau parameter ``source-field`` (e.g. ``[federated...].[Calculation_123]``)
    through ``field_locator`` to ``(table, col)`` or ``None``."""
    if not (source_field and field_locator):
        return None
    parts = re.findall(r"\[([^\[\]]+)\]", str(source_field))
    if not parts:
        return None
    raw = parts[-1].strip()
    cands = [raw]
    if ":" in raw:
        segs = raw.split(":")
        if len(segs) >= 2 and segs[1].strip():
            cands.append(segs[1].strip())
    for c in cands:
        hit = field_locator(c)
        if hit and not hit[2] and hit[0] and hit[1]:
            return (hit[0], hit[1])
    return None


def emit_value_parameters(params, *, calcs, reserved_names=None, date_cols=None, field_locator=None):
    """Emit a disconnected what-if table + value measure for every scalar parameter that any
    ``calcs`` formula references via ``[Parameters].[X]``.

    Returns ``{parts:[(filename, tmdl)], table_names:[...], measure_names:[...], param_resolver,
    consumed_params:[...], warnings:[...]}``. ``param_resolver(name)`` maps a parameter reference
    (by caption or bracket-less internal name) to a ``(measure_ref, dtype)`` tuple -- the value
    measure ``[<Param> Value]`` plus the param's comparison dtype (the translator's canonical
    ``number``/``text``/``bool``/``date`` vocabulary) so a calc that compares the param against a
    typed column type-checks. The calc translator inlines the selection and deliberately registers
    NO table in ``tables_used`` so the
    host expression stays single-table (e.g. ``SUM('Orders'[Sales]) * [Sales Multiplier Value]`` does
    not trip the cross-table fallback). ``consumed_params`` lists the SOURCE parameters that became
    what-if tables (``{caption, internal_name, table, measure, picker_column}``) so the model manifest
    can tag them kind="value" (model-owned); ``picker_column`` is the table column a slicer should bind
    to (the friendly Label column for an aliased list, else the value column).
    ``reserved_names`` is a shared lowercased set of every existing
    table/column/measure name so emitted names never collide; the caller seeds it with the data
    table + its columns + the translated measure names BEFORE calling this.

    Pass only the NON-consumed calcs: a param referenced solely by a consumed field-swap (a swap
    *controller*) is correctly excluded, while a param behind a deferred/stubbed calc still gets its
    slicer table so the report can keep the control.
    """
    reserved = reserved_names if reserved_names is not None else set()
    wanted = referenced_parameters(params, calcs)

    parts, table_names, measure_names, warnings = [], [], [], []
    resolver_map, used_files, consumed_params, picker_domains, picker_domains_by_table = {}, set(), [], {}, {}
    for p in wanted:
        raw_caption = p.get("caption") or p.get("internal_name") or "Parameter"
        caption = raw_caption.strip() or raw_caption
        datatype = p.get("datatype", "string")
        # Reserve a globally-unique measure and a table whose display column shares its name.
        measure_name = _uniquify_reserved(caption + " Value", reserved)
        table_name = _uniquify_reserved(caption, reserved, prefer_suffix=" Parameter")
        column_name = table_name
        string_labels, label_warnings = (
            _string_picker_labels(p) if datatype == "string" and p.get("aliases") else ({}, []))
        date_domain = (date_picker_domain(date_cols, compared_date_fields(p, calcs))
                       if datatype in ("date", "datetime") else None)
        date_cls = (classify_date_parameter(p, calcs, date_domain=date_domain)
                    if datatype in ("date", "datetime") else None)
        src_target = (
            _resolve_dynamic_source_field(p.get("source_field"), field_locator)
            if (datatype == "string" and p.get("domain") == "list" and not (p.get("members") or []))
            else None
        )
        try:
            tmdl, _dtype, warn, picker_column, input_style = _emit_one_value_param(
                p, table_name, column_name, measure_name, date_domain=date_domain,
                string_labels=string_labels, date_classification=date_cls,
                source_col_target=src_target)
        except (ValueError, InvalidOperation) as exc:
            reserved.discard(measure_name.lower())
            reserved.discard(table_name.lower())
            warnings.append(
                f"parameter '{caption}' (datatype {datatype}) is not a representable value "
                f"control: {exc}; left unmodelled for review")
            continue
        warnings.extend(warn + label_warnings)
        fn = _safe_filename(table_name)
        base, ext = (fn[:-5], ".tmdl") if fn.endswith(".tmdl") else (fn, "")
        final, i = fn, 2
        while final.lower() in used_files:
            final, i = f"{base}_{i}{ext}", i + 1
        used_files.add(final.lower())
        parts.append((final, tmdl))
        table_names.append(table_name)
        measure_names.append(measure_name)
        # Record the SOURCE parameter that this what-if table consumed, so the model manifest can
        # tag it kind="value" (model-owned) and the report/viz layer never re-emits it as a slicer.
        consumed_params.append({"caption": p.get("caption"),
                                "internal_name": p.get("internal_name"),
                                "table": table_name, "measure": measure_name,
                                "picker_column": picker_column})
        _pdom = "display" if picker_column != column_name else "raw"
        picker_domains_by_table[table_name] = _pdom
        for k in _param_keys(p):
            picker_domains[k] = _pdom
        if input_style:
            consumed_params[-1]["input_style"] = input_style
        if date_cls:
            consumed_params[-1]["date_classification"] = dict(date_cls)
        if datatype == "string" and p.get("default") is not None:
            raw = _unescape_member(p["default"])
            # Tableau saves the selection but not the members of a source-field list. Carry
            # that saved selection to PBIR or strict single-select can pick an unrelated first
            # row. Keep the dynamic domain unchanged; never insert a synthetic choice.
            if (src_target and raw) or (p.get("aliases") and raw in (p.get("members") or [])):
                consumed_params[-1]["select"] = {
                    "column": picker_column, "value": string_labels.get(raw, raw)}
        ref = dax_ref(None, measure_name, measure=True)
        # Register the param's COMPARISON dtype alongside its measure ref. ``_dtype`` is already the
        # translator's canonical vocab (number/text/bool/date -- see _TYPE_MAP), so a calc that
        # compares the param against a typed column -- e.g. an inlined date-window filter comparing a
        # date column to a date parameter -- type-checks instead of failing "incomparable types".
        # The translator's tolerant reader accepts either this (ref, dtype) tuple or a bare string.
        for k in _param_keys(p):
            resolver_map[k] = (ref, _dtype)

    def param_resolver(name):
        return resolver_map.get((name or "").strip().lower())

    return {"parts": parts, "table_names": table_names, "measure_names": measure_names,
            "param_resolver": param_resolver, "consumed_params": consumed_params,
            "picker_domains": picker_domains, "picker_domains_by_table": picker_domains_by_table,
            "warnings": warnings}


def extract_field_swap_calcs(xml):
    """Pull *swap* calculated fields (ANY role) out of workbook/datasource XML, role-tagged.

    Returns ``[{name, formula, role}]`` for calcs whose formula is a ``[Parameters]``-driven
    CASE/IF field swap -- crucially INCLUDING dimension-role calcs, which ``extract_calculations``
    drops as "non-measure". Tolerant of a leading BOM and XML namespaces.
    """
    out, seen = [], set()
    try:
        root = ET.fromstring((xml or "").lstrip("\ufeff"))
    except ET.ParseError:
        return out
    for col in (e for e in root.iter() if _localname(e.tag) == "column"):
        if col.get("param-domain-type") is not None:
            continue  # a Tableau parameter, not a swap calc
        calc_el = next((c for c in list(col) if _localname(c.tag) == "calculation"), None)
        if calc_el is None:
            continue
        formula = calc_el.get("formula") or ""
        if not formula.strip():
            continue
        name = col.get("caption") or (col.get("name") or "").strip("[]")
        if not name or name in seen:
            continue
        role = (col.get("role") or "measure").lower()
        if detect_field_swap(formula, role=role):
            seen.add(name)
            out.append({"name": name, "formula": formula, "role": role})
    return out


def field_locator_from_resolver(resolve, *, measure_names=None, calc_column_homes=None,
                                measure_aliases=None):
    """Adapt a model field resolver into the ``field_locator`` ``emit_field_parameters`` expects.

    ``resolve(caption) -> (table, clean_col, tmdl_type) | None`` is the orchestrator's M field
    resolver (``connection_to_m.build_m_field_resolver``). The returned
    ``locate(field) -> (table, column, is_measure) | None`` binds a bare swap-branch field to its
    landed home so a ``NAMEOF`` target can be emitted:

    * a field whose name matches a known model **measure** (``measure_names``) resolves to that
      measure (model-global, ``is_measure=True``), preserving an explicit aggregation; otherwise
    * a field whose name matches a **calculated column** this build will emit
      (``calc_column_homes``) resolves to that column on its home table; otherwise
    * it binds to its base **column** (``is_measure=False``). Dropping a base column into a visual
      aggregates it by its ``summarizeBy`` (typically ``SUM``), matching Tableau's drop-and-aggregate
      for a bare measure-swap field. ``emit_field_parameter`` already warns about non-additive cases.

    ``calc_column_homes`` exists because the swap is built BEFORE the calcs are translated -- the
    caller has to reserve names first so nothing collides -- which means ``resolve`` knows only the
    PHYSICAL columns at this point. A branch pointing at a calculated column therefore found
    nothing and was dropped fail-closed, silently shortening the selector. Measured on an ATTI/ATTR
    dashboard whose ``Choose Date`` swap is Daily / Weekly / Monthly: ``completedatedt`` and
    ``FiscalMonth`` are physical and resolved, while ``Complete Date (Week numbers)`` is a
    calculated column (a Tableau week date-bin), so the reader's date selector offered only Daily
    and Monthly. Passing the planned calc-column homes closes that gap without reordering the build:
    the NAME and home table are known up front even though the DAX is not yet translated, which is
    all a ``NAMEOF`` target needs.

    A field that does not resolve returns ``None`` (the branch is dropped fail-closed).
    """
    by_name = {(m or "").strip().lower(): m for m in (measure_names or [])}
    for alias, target in (measure_aliases or {}).items():
        ak = (alias or "").strip().strip("[]").strip().lower()
        if ak and target and ak not in by_name:
            by_name[ak] = target
    by_col = {}
    for c, v in (calc_column_homes or {}).items():
        if not c:
            continue
        if isinstance(v, tuple) and len(v) == 2:
            by_col[c.strip().lower()] = (v[0], v[1])
        elif v:
            by_col[c.strip().lower()] = (v, c)

    def locate(field):
        key = (field or "").strip().lower()
        actual = by_name.get(key)
        if actual is not None:
            return (None, actual, True)
        hit = resolve(field) if resolve else None
        if not hit:
            # Not a physical column -- it may be a calculated column this build is about to emit.
            col = by_col.get(key)
            return (col[0], col[1], False) if col else None
        return (hit[0], hit[1], False)

    return locate
