"""TMDL generators for Tableau -> Fabric semantic models.

Ported from the Tableau-Fabric-AI-Bridge project's TMDL-generation logic.
The logic is unchanged; only the module-level imports were added so the generators
run as a standalone, offline-testable module.

Two families of generators live here:

* **Type mapping + column / table / measure / model / relationship TMDL** — the
  DirectLake-over-Delta path (types driven by the ACTUAL landed Delta schema).
* **Relationship inference** from Tableau's hidden disambiguated join keys.

The ``generate_measure_tmdl`` renderer is storage-mode agnostic: it preserves the
original Tableau formula as a ``TableauFormula`` annotation whether or not a DAX
translation was produced, and tags translated measures with ``TranslatedBy``.
"""
from __future__ import annotations

import base64
import json
import re
import uuid
import xml.etree.ElementTree as ET

# -- TYPE MAPPING --------------------------------------------------------------
# Types are driven by the ACTUAL Delta schema (authoritative), NOT Tableau metadata.
# This is the core DirectLake fix: a DirectLake column's dataType must match the physical
# Parquet/Delta column, or the model fails to bind (the prior dateTime-over-varchar bug).
# The model compatibility level we emit. Must be at least what the local Power BI Desktop uses: a
# LOWER level is silently upgraded in memory, a refresh then persists ``.pbi/cache.abf`` at the
# upgraded level, and the next COLD open fails hard with "Tabular databases do not support
# CompatibilityLevel downgrade". 1606 is what Desktop 2.157 (Aug 2026) writes.
MODEL_COMPATIBILITY_LEVEL = 1606

def spark_type_to_tmdl(t):
    """Map a Spark/Delta simpleString type to a TMDL column dataType (or None to skip)."""
    t = (t or "").lower().strip()
    if t.startswith("decimal"):
        return "decimal"
    base = {
        "string": "string", "varchar": "string", "char": "string",
        "byte": "int64", "short": "int64", "integer": "int64", "int": "int64",
        "long": "int64", "bigint": "int64",
        "float": "double", "double": "double",
        "boolean": "boolean",
        "date": "dateTime", "timestamp": "dateTime", "timestamp_ntz": "dateTime",
    }
    if t in base:
        return base[t]
    if t in ("binary", "null", "void") or t.startswith(("array", "map", "struct")):
        return None  # unsupported as a DirectLake model column
    return "string"

def slugify(s):
    s = s.lower().strip()
    s = re.sub(r'[^a-z0-9]+', '_', s)
    return s.strip('_')

def make_delta_table_name(datasource_name, table_name):
    """Match the land-to-Delta naming convention."""
    return f"{slugify(datasource_name)}_{slugify(table_name)}"

def clean_col(name):
    for ch in ["(", ")", " ", ",", ";", "{", "}", "/", "\\", "\n", "\t", "="]:
        name = name.replace(ch, "_")
    return name.strip("_")

# -- TMDL identifier quoting ---------------------------------------------------
# Quote any name with a char outside [A-Za-z0-9_-] or a leading digit (hyphens are
# valid unquoted, e.g. `Sub-Category`). Single-quote and escape embedded quotes.
_UNQUOTED = re.compile(r"^[A-Za-z_][A-Za-z0-9_\-]*$")

def q(name):
    if _UNQUOTED.match(name):
        return name
    return "'" + name.replace("'", "''") + "'"

def _source_column_value(name):
    """Serialize a ``sourceColumn`` property value the way TOM's TMDL serializer does: bare when the
    name is a simple identifier, else DOUBLE-quoted -- e.g. ``ProductKey`` stays bare but
    ``Net Price`` becomes ``"Net Price"`` (see the official TMDL example). ``sourceColumn`` is NOT a
    rest-of-line property, so a name with a space/slash/other special MUST be quoted or the model
    won't bind. Reuses the identifier rule from ``q`` (hyphens allowed bare), so a name Power Query
    already emits bare -- like ``Sub-Category`` -- is unchanged; embedded double-quotes are doubled.
    """
    if _UNQUOTED.match(name):
        return name
    return '"' + name.replace('"', '""') + '"'

def _format_string(tmdl_type, summarize):
    if tmdl_type == "dateTime":
        return "Short Date"
    if tmdl_type == "int64":
        return "#,0"
    if tmdl_type in ("double", "decimal") and summarize == "sum":
        return "#,0.00"
    return None

# -- Tableau default-format decode --------------------------------------------
# An author's explicit per-field number format is persisted by Tableau as a
# ``default-format`` code on the logical ``<column>`` element, e.g.
# ``default-format='c"$"#,##0;("$"#,##0)'``. These are Excel/.NET custom-format strings
# carrying a 1-char type prefix. We decode them to a Power BI ``formatString`` so an
# author's currency / percent / precision survives instead of degrading to the generic
# type-derived format. Grounded in a corpus decode table (11 distinct codes / 461
# occurrences across 29 .twb). An unrecognized code returns ``None`` so the caller keeps
# its type-derived floor -- the format is additive and never regresses.
_DEFAULT_FORMAT_PREFIXES = ("c", "n", "p", "*")
_UPPER_LCID_PERCENT_RE = re.compile(r"^C\d+%$")
_PBI_SCALED_SUFFIX_RE = re.compile(r'([#0],+(?:\.[#0]+)?)([A-Za-z]+)(?![A-Za-z"])')


def normalize_pbi_format_string(fmt):
    """Quote unquoted alphabetic scaling suffixes immediately following trailing-comma numeric
    scaling (e.g. ``#,##0,K`` -> ``#,##0,"K"``).

    Verified live in Power BI Desktop ``2.161.602.0``: Power BI's JavaScript visual formatter
    ignores trailing-comma 1,000x scaling when followed by an unquoted suffix letter, silently
    displaying unscaled numbers 1,000x too large (e.g. ``77,079`` -> ``$ 77,079K`` = $77M instead
    of ``$ 77K``, and ``5,148,107`` -> ``5,148,107K`` = $5.1B instead of ``5,148K``). Quoting the
    suffix makes BOTH VertiPaq ``FORMAT()`` and Power BI Desktop visuals scale accurately.
    """
    if not fmt or "," not in fmt:
        return fmt
    return _PBI_SCALED_SUFFIX_RE.sub(r'\1"\2"', fmt)

def tableau_default_format_to_pbi(code):
    """Decode a Tableau ``<column @default-format>`` code to a Power BI ``formatString``.

    Returns the formatString, or ``None`` when the code is empty/whitespace or
    unrecognized (the caller then keeps its type-derived format so a field never
    regresses).

    * A lowercase type prefix -- ``c`` (currency) / ``n`` (number) / ``p`` (percent) --
      or the ``*`` zero-pad prefix is stripped and the remainder is passed through
      verbatim: the remainder is already a valid .NET custom-format string (Excel
      grammar: ``;`` splits positive;negative sections, ``"..."`` is a literal, a comma
      before a suffix scales by 1000, ``#,##0`` is grouped). Verbatim pass-through
      preserves the distinction between a quoted-literal percent glyph (the ``n...``
      codes, value NOT scaled) and the percent operator (the ``p...`` codes, value
      scaled x100) without any special-casing.
    * The uppercase type+LCID percent form ``C<lcid>%`` (e.g. ``C1033%``, 1033 = en-US)
      decodes to ``0%`` (locale percent). Any OTHER uppercase ``C...`` shape returns
      ``None`` (fall back to the floor) rather than guessing a currency symbol.
    """
    if not code:
        return None
    code = code.strip()
    if not code:
        return None
    if code[0] in _DEFAULT_FORMAT_PREFIXES:
        return code[1:] or None
    if _UPPER_LCID_PERCENT_RE.match(code):
        return "0%"
    return None


def tableau_measure_format_to_pbi(code):
    """A MEASURE-only, conservative decode of a Tableau ``default-format`` code.

    A measure (an aggregate calculated field) carries no physical ``<metadata-record>`` type,
    so -- unlike a physical column -- there is no independent signal to sanity-check an ambiguous
    format against. We therefore accept ONLY the author's *explicit* custom-format codes: the
    lowercase type prefixes ``c`` (currency) / ``n`` (number) / ``p`` (percent) and the ``*``
    zero-pad prefix, whose remainder is a literal .NET custom-format string (delegated verbatim to
    ``tableau_default_format_to_pbi``). The uppercase built-in/automatic form ``C<lcid>%`` is
    DELIBERATELY declined here (it returns None): in the wild that single code appears on both
    currency measures (e.g. Sales-per-Customer) AND percent measures, so decoding it to ``0%``
    would silently mis-render a dollar figure as a percentage. Declining it keeps the measure's
    type-derived floor -- additive, never a regression. Returns the Power BI ``formatString`` or
    ``None``.
    """
    if not code:
        return None
    c = code.strip()
    if not c or c[0] not in _DEFAULT_FORMAT_PREFIXES:
        return None
    return tableau_default_format_to_pbi(c)

# Power BI geographic data categories keyed by the Tableau geo-role area token (the first bracketed
# token of a column's ``semantic-role``, e.g. ``[State].[Name]`` -> ``state``). Only areas with a
# faithful Power BI data category are listed; any other geo area (Area Code, CBSA, Congressional
# District, ...) maps to None so the column simply carries NO dataCategory rather than a guessed one.
# Setting the category lets Power BI's map visuals geocode the column unambiguously (e.g. a filledMap
# of states renders reliably instead of mis-resolving "Washington" the city vs the state).
_GEO_ROLE_DATA_CATEGORY = {
    "country": "Country", "country/region": "Country",
    "state": "StateOrProvince", "state/province": "StateOrProvince", "province": "StateOrProvince",
    "county": "County",
    "city": "City",
    "zipcode": "PostalCode", "zip code": "PostalCode",
    "postalcode": "PostalCode", "postal code": "PostalCode", "postcode": "PostalCode",
}
_GEO_ROLE_TOKEN_RE = re.compile(r"\[([^\]]+)\]")


def tableau_geo_role_to_data_category(semantic_role):
    """Map a Tableau geographic ``semantic-role`` to a Power BI column ``dataCategory``, or None.

    Tableau tags a geographic column with ``semantic-role='[State].[Name]'`` /
    ``[Country].[ISO3166_2]`` / ``[City].[Name]`` etc.; the area is the first bracketed token. Only
    areas with a faithful Power BI data category are mapped (Country / StateOrProvince / County /
    City / PostalCode); the generated Latitude/Longitude point roles and any unmapped area return
    None, so the column keeps no dataCategory rather than a guessed one (never a regression).
    """
    if not semantic_role:
        return None
    m = _GEO_ROLE_TOKEN_RE.match(semantic_role.strip())
    if not m:
        return None
    return _GEO_ROLE_DATA_CATEGORY.get(m.group(1).strip().lower())

def generate_column_tmdl(col_name, tmdl_type, summarize, is_hidden, format_string=None,
                         data_category=None, source_column=None):
    """One column. col_name is the model column NAME.

    ``source_column`` is an OPTIONAL raw source name to bind to (the Power Query output column /
    physical remote name, e.g. ``Order Date``). When provided, ``sourceColumn:`` is emitted for THAT
    name (double-quoted per TMDL rules when it contains a space/special) while the column NAME stays
    ``col_name`` -- so an M-path model column ``Order_Date`` binds fold-safely to the raw ``Order
    Date`` the query returns, with no ``Table.RenameColumns`` in the partition. When None the binding
    falls back to ``col_name`` and the emitted TMDL is byte-for-byte unchanged from before this
    parameter existed (additive; the DirectLake path, where ``sourceColumn`` must equal the Delta
    column name, keeps passing None).

    ``format_string`` is an OPTIONAL explicit Power BI formatString (e.g. decoded from a
    Tableau ``<column @default-format>`` code via ``tableau_default_format_to_pbi``). When
    truthy it takes precedence over the generic type-derived format so an author's
    currency / percent / precision survives; when None the column keeps the type-derived
    floor, so the emitted TMDL is byte-for-byte unchanged from before this parameter
    existed (additive, never a regression).

    ``data_category`` is an OPTIONAL Power BI geographic ``dataCategory`` (e.g. ``StateOrProvince``,
    decoded from a Tableau geo ``semantic-role`` via ``tableau_geo_role_to_data_category``). When
    truthy a ``dataCategory:`` line is emitted so map visuals geocode the column unambiguously; when
    None the line is absent and the TMDL is byte-for-byte unchanged (additive, never a regression).
    """
    lines = [f"\tcolumn {q(col_name)}", f"\t\tdataType: {tmdl_type}"]
    if is_hidden:
        lines.append("\t\tisHidden")
    fmt = normalize_pbi_format_string(format_string) if format_string else _format_string(tmdl_type, summarize)
    if fmt:
        lines.append(f"\t\tformatString: {fmt}")
    lines.append(f"\t\tlineageTag: {uuid.uuid4()}")
    # Deliberately NO sourceLineageTag here. This emitter feeds the M (Import / DirectQuery)
    # table path, whose columns are bound by Power Query via ``sourceColumn`` -- they are NOT
    # backed by a physical source-system schema. Emitting a sourceLineageTag makes Power BI
    # treat the column binding as speculative, so it DROPS relationships into the table on the
    # first refresh (verified in Power BI Desktop). DirectLake columns, which legitimately carry
    # source lineage, are emitted by a separate path (generate_table_tmdl), so this omission does
    # not affect them.
    lines.append(f"\t\tsummarizeBy: {summarize}")
    if source_column is not None:
        lines.append(f"\t\tsourceColumn: {_source_column_value(source_column)}")
    else:
        lines.append(f"\t\tsourceColumn: {col_name}")
    if data_category:
        lines.append(f"\t\tdataCategory: {data_category}")
    lines.append("")
    lines.append("\t\tannotation SummarizationSetBy = Automatic")
    return "\n" + "\n".join(lines) + "\n"

def generate_table_tmdl(table_display_name, delta_table_name, columns_tmdl, expression_source,
                        schema_name="dbo"):
    """Emit a DirectLake table entity bound to an already-landed Delta table.

    ``schema_name`` is the TARGET LAKEHOUSE schema the Delta table lives under (NOT the
    Tableau source-system schema). It governs how the entity is addressed:

    * a non-empty schema (default ``"dbo"``) -- a SCHEMA-ENABLED lakehouse / warehouse: the
      source lineage and the partition source are schema-qualified
      (``sourceLineageTag: [<schema>].[<delta>]`` + ``schemaName: <schema>``). The ``"dbo"``
      default keeps every existing caller byte-for-byte identical, and a custom schema
      (e.g. a named schema on a schema-enabled lakehouse) is emitted verbatim.
    * ``None`` / ``""`` -- a NON-SCHEMA (classic) lakehouse whose tables are flat: the
      ``schemaName`` line is OMITTED and the lineage tag is unqualified
      (``sourceLineageTag: [<delta>]``). Emitting ``schemaName: dbo`` against such a
      lakehouse silently breaks the DirectLake binding (AAR#3 G3 -- the entity resolves to a
      ``dbo``-qualified name that does not exist), so the qualifier must be elided.
    """
    schema = (schema_name or "").strip()
    if schema:
        source_lineage = f"[{schema}].[{delta_table_name}]"
        schema_line = f"\t\t\tschemaName: {schema}\n"
    else:
        source_lineage = f"[{delta_table_name}]"
        schema_line = ""
    return (
        f"table {q(table_display_name)}\n"
        f"\tlineageTag: {uuid.uuid4()}\n"
        f"\tsourceLineageTag: {source_lineage}\n"
        f"{columns_tmdl}\n"
        f"\tpartition {delta_table_name} = entity\n"
        f"\t\tmode: directLake\n"
        f"\t\tsource\n"
        f"\t\t\tentityName: {delta_table_name}\n"
        f"{schema_line}"
        f"\t\t\texpressionSource: {q(expression_source)}\n\n"
    )

def tmdl_annotation_value(name, value, indent="\t\t"):
    """Render an `annotation <name> = <value>` line. TMDL reads annotation values
    verbatim to end-of-line, so the formula text is preserved literally (quotes,
    brackets and braces are fine unquoted). Internal line breaks / whitespace runs
    are collapsed to single spaces so the value always stays on one physical line --
    guaranteed-valid TMDL. Translated measures are single-line and round-trip
    byte-for-byte; only multi-line fallback formulas (inert stubs) are normalized.

    An EMPTY value renders nothing (the annotation is elided): TMDL has no valid
    empty-value annotation form -- `annotation Name = ` with no value fails to parse
    and would block the whole model from opening. Eliding loses nothing, since there
    is no formula text to preserve in that case."""
    v = " ".join((value or "").split())
    if not v:
        return ""
    return f"{indent}annotation {name} = {v}\n"

def _tmdl_assignment(decl, expr, body_indent="\t\t\t"):
    """Render a TMDL ``<decl> = <expr>`` assignment for a measure or calculated column.

    A SINGLE-LINE expression stays inline (``<decl> = <expr>``) and round-trips
    byte-for-byte -- the deterministic translator and the collapsed approved channel
    both emit single-line DAX, so their output is unchanged.

    A MULTI-LINE expression (e.g. a deterministic ``VAR ... RETURN ...`` body) is emitted
    as a BLOCK: ``<decl> =`` alone on its line (no trailing space), then every body line
    indented one level DEEPER (3 tabs) than the 2-tab measure/column property level. TMDL
    reads the whole indented block as the expression and ends it at the first shallower
    (property) line. Without this, continuation lines land at column 0 and the model fails
    to open (TOM BLOCKED)."""
    if "\n" not in expr:
        return f"{decl} = {expr}\n"
    body = "".join(f"{body_indent}{line}\n" for line in expr.split("\n"))
    return f"{decl} =\n{body}"

def generate_measure_tmdl(field_name, formula, dax=None, *, suggestion=None,
                          translated_by="deterministic", format_string=None, reason=None):
    """One measure for the _Measures table. When `dax` is provided the measure carries
    the translated DAX expression; otherwise it stays an inert `= 0` stub. EITHER WAY
    the original Tableau formula is ALWAYS preserved as a TableauFormula annotation --
    the unconditional audit/repair safety net for any mistranslation.

    `translated_by` tags the provenance of a translated measure (default: the deterministic
    translator; the orchestrator passes an assisted/approved tag when a human-approved
    suggestion is flipped into the live expression).

    `format_string` is an OPTIONAL Power BI ``formatString`` (e.g. ``0.0%`` / ``"$"#,##0``)
    decoded from the source calc's Tableau ``default-format`` (see
    ``tableau_measure_format_to_pbi``). When present it is emitted so the author's declared
    currency / percent / precision survives on the measure; when None (the default) NO
    formatString line is written -- byte-for-byte identical to prior output.

    `suggestion` is an OPTIONAL assisted-translation suggestion dict (``{"pattern", "dax"}``)
    attached ONLY to a stub (`dax` is None): the measure stays inert `= BLANK()` but carries
    `TranslationSuggestion` + `TranslationSuggestionPattern` annotations so a human can review
    and approve it. The suggestion is NEVER the live expression until approved.

    An untranslated measure is ``BLANK()``, never ``0``. ``0`` is a MEASUREMENT -- it renders on a
    card as a confident number, and nothing about "CSAT 0%" says "this calculation was never
    migrated". Measured 2026-08-06: it was the first thing every downstream agent chased on a real
    workbook, on a dashboard whose true value was 96%. It also poisons dependents, because a
    year-over-year built on a zero denominator yields an infinity or a divide error rather than an
    absence. ``BLANK()`` renders as empty, propagates as absence through arithmetic, and cannot be
    mistaken for data. This is what a stubbed calculated COLUMN has always emitted
    (:func:`generate_calc_column_tmdl`); measures were the lone inconsistency. Provenance is
    unaffected -- the Tableau formula is still on the ``TableauFormula`` annotation.

    ``reason`` is the translator's OWN diagnosis -- the second element of
    ``translate_tableau_calc_to_dax``'s ``(dax, reason, tables_used)`` -- emitted as a
    ``TranslationStubReason`` annotation on a stub ONLY (#167). It was computed and then discarded
    at emission for a long time, so a stub reached the reader as a formula and a ``BLANK()`` with
    the cause dropped: tracing one required opening the TMDL, reading a 15-branch ``CASE``,
    cross-checking every referenced measure against the model, and noticing that a sibling
    dispatcher in the same file had translated fine. Hours of work to recover a string the engine
    already had. The reasons are specific enough to end the search on sight -- *"CASE results return
    inconsistent types"*, *"unresolved/ambiguous field [Modem Availability]"*, *"parameter reference
    [Parameters].[Y-Axis] (unmodeled)"*.

    Deliberately stub-only and additive: a TRANSLATED measure carries ``TranslatedBy`` and gains
    nothing here, and when ``reason`` is None (the default) NO line is written, so existing output
    is byte-for-byte unchanged. Note the known scope limit recorded against the translator: a
    formula with several unsupported constructs reports only the FIRST one, so this annotation is a
    starting point rather than an exhaustive list."""
    expr = dax if dax else "BLANK()"
    out = _tmdl_assignment(f"\n\tmeasure {q(field_name)}", expr)
    if format_string:
        out += f"\t\tformatString: {normalize_pbi_format_string(format_string)}\n"
    out += f"\t\tlineageTag: {uuid.uuid4()}\n"
    out += tmdl_annotation_value("TableauFormula", formula)
    if dax:
        out += tmdl_annotation_value("TranslatedBy", translated_by)
    else:
        # Stub only: the translator's own diagnosis, next to the stub, where a debugger looks
        # first (#167). Emitted BEFORE any suggestion so the cause reads before the proposal.
        if reason:
            out += tmdl_annotation_value("TranslationStubReason", str(reason))
        if suggestion:
            out += tmdl_annotation_value("TranslationSuggestion", suggestion.get("dax", ""))
            out += tmdl_annotation_value("TranslationSuggestionPattern", suggestion.get("pattern", ""))
    out += "\t\tannotation SummarizationSetBy = Automatic\n"
    return out

def generate_calc_column_tmdl(field_name, formula, dax=None, *, tmdl_type=None,
                              summarize="none", is_hidden=False, suggestion=None,
                              translated_by="deterministic", reason=None,
                              format_string=None):
    """One calculated column for a row-level (dimension) calc -- the column-mode peer of
    ``generate_measure_tmdl``. The block is meant to be spliced onto an existing data table
    (via ``enrich_table_tmdl(..., calc_columns=...)``), so its DAX must resolve in that table's
    row context.

    Same annotation contract as the measure renderer: the original Tableau formula is ALWAYS
    preserved as a ``TableauFormula`` annotation, whether or not a DAX translation was produced.
    When ``dax`` is provided the column carries that expression and a ``TranslatedBy`` tag;
    otherwise it stays an inert ``= BLANK()`` stub (type-neutral, unlike a measure's ``= 0``)
    so an untranslated dimension calc never silently emits wrong values.

    ``translated_by`` tags provenance of a translated column (default ``deterministic``; the
    orchestrator passes an assisted tag when a human-approved suggestion is flipped live).

    ``suggestion`` is an OPTIONAL assisted-translation suggestion dict (``{"pattern", "dax"}``)
    attached ONLY to a stub: the column stays inert ``= BLANK()`` but carries
    ``TranslationSuggestion`` + ``TranslationSuggestionPattern`` annotations for human review.
    The suggestion is NEVER the live expression until approved.

    ``tmdl_type`` optionally pins the column ``dataType`` (e.g. ``string``/``int64``); when
    omitted the engine infers it from the expression (matching the Date table's calc columns).

    ``reason`` is the translator's own diagnosis, emitted as a ``TranslationStubReason``
    annotation on a stub ONLY -- the column-mode peer of the same contract on
    :func:`generate_measure_tmdl` (#167). Additive: None writes nothing."""
    expr = dax if dax else "BLANK()"
    out = _tmdl_assignment(f"\n\tcolumn {q(field_name)}", expr)
    if is_hidden:
        out += "\t\tisHidden\n"
    if tmdl_type:
        out += f"\t\tdataType: {tmdl_type}\n"
        fmt = format_string if format_string is not None else _format_string(tmdl_type, summarize)
        if fmt:
            out += f"\t\tformatString: {fmt}\n"
    elif format_string:
        out += f"\t\tformatString: {format_string}\n"
    out += f"\t\tlineageTag: {uuid.uuid4()}\n"
    out += f"\t\tsummarizeBy: {summarize}\n"
    out += tmdl_annotation_value("TableauFormula", formula)
    if dax:
        out += tmdl_annotation_value("TranslatedBy", translated_by)
    else:
        if reason:
            out += tmdl_annotation_value("TranslationStubReason", str(reason))
        if suggestion:
            out += tmdl_annotation_value("TranslationSuggestion", suggestion.get("dax", ""))
            out += tmdl_annotation_value("TranslationSuggestionPattern", suggestion.get("pattern", ""))
    out += "\t\tannotation SummarizationSetBy = Automatic\n"
    return out

def generate_measures_table_tmdl(measures_tmdl):
    # Canonical measures-holder: a single-row calculated table with one hidden column.
    # The calculated partition (NOT a DirectLake entity) is what made the prior model
    # valid -- measure stubs need a home table that doesn't require a Delta binding.
    column = (
        "\n\tcolumn Value\n"
        "\t\tdataType: string\n"
        "\t\tisHidden\n"
        f"\t\tlineageTag: {uuid.uuid4()}\n"
        "\t\tsummarizeBy: none\n"
        "\t\tsourceColumn: [Value]\n"
        "\t\ttype: calculatedTableColumn\n"
    )
    partition = (
        "\tpartition _Measures = calculated\n"
        "\t\tmode: import\n"
        '\t\tsource = Row("Value", BLANK())\n'
    )
    return (
        f"table _Measures\n"
        f"\tlineageTag: {uuid.uuid4()}\n"
        f"{column}"
        f"{measures_tmdl}\n"
        f"{partition}\n"
        f"\tannotation PBI_Id = _Measures\n\n"
    )

# -- DATE DIMENSION ------------------------------------------------------------
# A generated calendar dimension so date fields support Year/Quarter/Month/Week/Day
# drilldown and time intelligence. A plain dateTime column alone only groups at the daily
# grain once auto date/time is disabled (__PBI_TimeIntelligenceEnabled = 0), so we attach a
# shared Date table instead. It is a calculated CALENDARAUTO() table, which ALWAYS spans
# Jan 1 of the earliest year through Dec 31 of the latest year across the model's date
# columns -- i.e. full, contiguous years, which is exactly what "Mark as Date Table"
# requires. Derived parts are calculated columns; Month/Quarter sort by a numeric helper so
# they order chronologically rather than alphabetically.
_DATE_INT_FMT = "0"  # no thousands separator (years/days/weeks must not render as "2,025")
# A continuous-truncation grain column holds a real DATE (the first instant of the period), so it is
# explicitly typed and date-formatted -- an inferred type would let Desktop treat it as text and the
# Scalar axis that depends on it would silently fall back to categorical.
_TRUNC_COL = {"dtype": "dateTime", "fmt": "Short Date"}

def _date_calc_column(name, dax, *, hidden=False, fmt=None, sort_by=None, dtype=None):
    """One calculated column on the Date table (``column <name> = <dax>``)."""
    lines = [f"\tcolumn {q(name)} = {dax}"]
    if dtype is not None:
        lines.append(f"\t\tdataType: {dtype}")
    if hidden:
        lines.append("\t\tisHidden")
    if fmt is not None:
        lines.append(f"\t\tformatString: {fmt}")
    lines.append(f"\t\tlineageTag: {uuid.uuid4()}")
    lines.append("\t\tsummarizeBy: none")
    if sort_by is not None:
        lines.append(f"\t\tsortByColumn: {q(sort_by)}")
    lines.append("")
    lines.append("\t\tannotation SummarizationSetBy = Automatic")
    return "\n" + "\n".join(lines) + "\n"

def generate_date_table_tmdl(table_name="Date", *, mark_as_date=True,
                             hierarchy_name="Calendar", source_expr="CALENDARAUTO()"):
    """Render a calculated calendar Date dimension as TMDL.

    A CALENDARAUTO() calculated table (full contiguous years) with derived Year / Quarter /
    Month / Week-of-month / Day calculated columns, an ISO Week-of-Year column, ISO attributes
    (Weekday No, Day Name, ISO Year), and a single drill ``hierarchy``
    Year->Quarter->Month->Week->Day. When ``mark_as_date`` is True the table is marked as a
    Power BI date table (table ``dataCategory: Time`` + an ``isKey`` date column), enabling time
    intelligence.

    ``table_name`` is referenced verbatim (single-quoted) inside the derived-column DAX, so a
    de-duplicated name (e.g. ``"Date Dimension"``) stays self-consistent.
    """
    d = "'" + table_name.replace("'", "''") + "'[Date]"  # DAX ref to the key column

    base = ["\tcolumn Date", "\t\tdataType: dateTime"]
    if mark_as_date:
        base.append("\t\tisKey")
    base += [
        "\t\tformatString: Short Date",
        f"\t\tlineageTag: {uuid.uuid4()}",
        "\t\tsummarizeBy: none",
        "\t\tisNameInferred",
        "\t\tsourceColumn: [Date]",
        "",
        "\t\tannotation SummarizationSetBy = Automatic",
    ]
    cols = "\n" + "\n".join(base) + "\n"
    cols += _date_calc_column("Year", f"YEAR({d})", fmt=_DATE_INT_FMT)
    cols += _date_calc_column("Quarter No", f"QUARTER({d})", hidden=True, fmt=_DATE_INT_FMT)
    cols += _date_calc_column("Quarter", f'"Q" & QUARTER({d})', sort_by="Quarter No")
    cols += _date_calc_column("Month No", f"MONTH({d})", hidden=True, fmt=_DATE_INT_FMT)
    cols += _date_calc_column("Month", f'FORMAT({d}, "MMM")', sort_by="Month No")
    # CONTINUOUS-truncation grain columns: Tableau's green ``t*:`` date pill is DATETRUNC -- one
    # DATE VALUE per period, plotted on a CONTINUOUS axis. Power BI can only express that as a
    # scalar date column; a Calendar drill level is categorical by construction, so an axis bound to
    # the hierarchy gets Year x Month category slots, cannot be a Scalar axis, and Power BI pages it
    # behind a scrollbar (measured: HALF the months hidden on a 45-month series). These columns give
    # the truncation an honest scalar landing spot, one per grain the binder supports. Day-Trunc
    # needs none -- it IS the key column. Emitted unconditionally: they are cheap derived columns and
    # a date dimension legitimately carries them, which keeps the model free of a "which grains did
    # the report use" dependency on the viz stage.
    cols += _date_calc_column("Year Start", f"DATE(YEAR({d}), 1, 1)", **_TRUNC_COL)
    cols += _date_calc_column(
        "Quarter Start", f"DATE(YEAR({d}), (QUARTER({d}) - 1) * 3 + 1, 1)", **_TRUNC_COL)
    cols += _date_calc_column(
        "Month Start", f"DATE(YEAR({d}), MONTH({d}), 1)", **_TRUNC_COL)
    # ISO week start (Monday), matching the ISO convention the Weekday No / ISO Year columns use.
    cols += _date_calc_column(
        "Week Start", f"{d} - WEEKDAY({d}, 2) + 1", **_TRUNC_COL)
    cols += _date_calc_column(
        "Week of Month",
        f"WEEKNUM({d}) - WEEKNUM(DATE(YEAR({d}), MONTH({d}), 1)) + 1",
        fmt=_DATE_INT_FMT)
    cols += _date_calc_column("Week of Year", f"WEEKNUM({d}, 21)", fmt=_DATE_INT_FMT)
    cols += _date_calc_column("Day", f"DAY({d})", fmt=_DATE_INT_FMT)
    # ISO weekday (Mon=1..Sun=7) doubles as the Day Name sort key; ISO Year is the year of the
    # Thursday in the date's ISO week (d + 4 - ISO weekday). These back the Tableau date-attribute
    # calcs ISOWEEKDAY / DATENAME('weekday') / ISOYEAR when they bind to the date dimension.
    cols += _date_calc_column("Weekday No", f"WEEKDAY({d}, 2)", hidden=True, fmt=_DATE_INT_FMT)
    cols += _date_calc_column("Day Name", f'FORMAT({d}, "dddd")', sort_by="Weekday No")
    cols += _date_calc_column("ISO Year", f"YEAR({d} + 4 - WEEKDAY({d}, 2))", fmt=_DATE_INT_FMT)

    hier = generate_hierarchy_tmdl(hierarchy_name, [
        ("Year", "Year"), ("Quarter", "Quarter"), ("Month", "Month"),
        ("Week", "Week of Month"), ("Day", "Day"),
    ])

    header = [f"table {q(table_name)}", f"\tlineageTag: {uuid.uuid4()}"]
    if mark_as_date:
        header.append("\tdataCategory: Time")
    partition = (
        f"\tpartition {q(table_name)} = calculated\n"
        f"\t\tmode: import\n"
        f"\t\tsource = {source_expr}\n"
    )
    return (
        "\n".join(header) + "\n"
        + cols
        + hier
        + "\n"
        + partition
        + f"\n\tannotation PBI_Id = {q(table_name)}\n"
    )

def generate_expressions_tmdl(expression_name, directlake_url):
    return (
        f"expression {q(expression_name)} =\n"
        f"\t\tlet\n"
        f'\t\t    Source = AzureStorage.DataLake("{directlake_url}", [HierarchicalNavigation=true])\n'
        f"\t\tin\n"
        f"\t\t    Source\n"
        f"\tlineageTag: {uuid.uuid4()}\n\n"
        f"\tannotation PBI_IncludeFutureArtifacts = False\n\n"
    )

def generate_model_tmdl(table_names, expression_source_name, role_names=None):
    refs = "\n".join([f"ref table {q(t)}" for t in table_names])
    if role_names:
        refs += "\n" + "\n".join(f"ref role {q(r)}" for r in role_names)
    return (
        f"model Model\n"
        f"\tculture: en-US\n"
        f"\tdefaultPowerBIDataSourceVersion: powerBI_V3\n"
        f"\tsourceQueryCulture: en-US\n"
        f"\tdataAccessOptions\n"
        f"\t\tlegacyRedirects\n"
        f"\t\treturnErrorValuesAsNull\n\n"
        f'annotation PBI_QueryOrder = ["{expression_source_name}"]\n\n'
        f"annotation __PBI_TimeIntelligenceEnabled = 0\n\n"
        f'annotation PBI_ProTooling = ["DirectLakeOnOneLakeInWeb","WebModelingEdit"]\n\n'
        f"{refs}\n"
    )

def generate_database_tmdl():
    """``database.tmdl`` -- the model's compatibility level.

    Emitted at ``MODEL_COMPATIBILITY_LEVEL`` rather than the older 1604 because a level BELOW what
    the local Desktop uses is a trap that only springs after a refresh. Desktop silently upgrades an
    older model in memory, and a refresh then persists ``.pbi/cache.abf`` at the UPGRADED level; on
    the next cold open the definition asks for the old level against a newer database and Tabular
    refuses outright:

        There's a problem with the definition content in your Power BI Project.
        Tabular databases do not support CompatibilityLevel downgrade.
        Current CompatibilityLevel: '1606'. Requested CompatibilityLevel: '1604'.

    The report does not open at all. It is invisible until someone closes Desktop and reopens from
    disk -- every check against the still-loaded session passes, which is exactly how it shipped.
    Matching the level Desktop writes means there is no upgrade, so there is no mismatch to hit.
    """
    return "database\n\tcompatibilityLevel: %d\n" % MODEL_COMPATIBILITY_LEVEL

# -- RELATIONSHIP INFERENCE ----------------------------------------------------
# Tableau encodes cross-table joins as HIDDEN, disambiguated key fields named
# "<Base> (<Table>)" (e.g. "Region (People)", "Order ID (Returns)"). The matching
# base field "<Base>" lives in the partner table. We pair them, then use the ACTUAL
# landed data to decide which side is unique (the "one" side), so the relationship
# direction (many -> one) is correct regardless of how the join was authored.
_JOINKEY_RE = re.compile(r"^(?P<base>.+) \((?P<tbl>[^()]+)\)$")

def infer_relationships(meta_fields, landed_tables, count_fn):
    """
    meta_fields   : list of dicts with field_name, source_table, field_type, is_hidden
    landed_tables : {table_name: {clean_col: tmdl_type}} actually present in Delta
    count_fn(table_name, clean_col) -> (total, distinct) or None
    Returns list of {from_table, from_col, to_table, to_col, kind}.
    Guards: requires hidden disambiguated key; suffix table must match the key's own
    table; both columns must have landed with COMPATIBLE dtypes; skips self-joins; and
    emits at most ONE relationship per unordered table pair (Fabric allows one active
    path) -- extra candidate keys for an already-linked pair are dropped.
    """
    def _s(v):  # normalize pandas NaN / blanks to None
        if v is None or (isinstance(v, float) and v != v):
            return None
        s = str(v).strip()
        return s or None

    def _truthy(v):
        if v is None or (isinstance(v, float) and v != v):
            return False
        if isinstance(v, str):
            return v.strip().lower() in ("true", "1", "yes")
        return bool(v)

    base_index = {}  # non-disambiguated caption -> set(tables exposing it)
    for f in meta_fields:
        if _s(f.get("field_type") or f.get("__typename")) != "ColumnField":
            continue
        nm, st = _s(f.get("field_name") or f.get("name")), _s(f.get("source_table"))
        if not nm or not st or _JOINKEY_RE.match(nm):
            continue
        base_index.setdefault(nm, set()).add(st)

    candidates = []
    for f in meta_fields:
        if _s(f.get("field_type") or f.get("__typename")) != "ColumnField":
            continue
        nm, owner = _s(f.get("field_name") or f.get("name")), _s(f.get("source_table"))
        if not nm or not owner or not _truthy(f.get("is_hidden")):
            continue  # cross-table join keys are always hidden
        m = _JOINKEY_RE.match(nm)
        if not m:
            continue
        base = m.group("base").strip()
        tbl_suffix = _s(m.group("tbl"))
        if tbl_suffix and tbl_suffix.lower() != owner.lower():
            continue  # the "(<Table>)" suffix names the key's own table
        partners = base_index.get(base, set()) - {owner}
        if len(partners) != 1:
            continue  # ambiguous or no partner -> skip
        partner = next(iter(partners))
        if partner == owner:
            continue  # self-join guard
        owner_cols, partner_cols = landed_tables.get(owner, {}), landed_tables.get(partner, {})
        owner_col, base_col = clean_col(nm), clean_col(base)
        if owner_col not in owner_cols or base_col not in partner_cols:
            continue
        if owner_cols.get(owner_col) != partner_cols.get(base_col):
            continue  # dtype mismatch would fail the model deploy
        oc, pc = count_fn(owner, owner_col), count_fn(partner, base_col)
        owner_unique = bool(oc) and oc[0] > 0 and oc[0] == oc[1]
        partner_unique = bool(pc) and pc[0] > 0 and pc[0] == pc[1]
        if owner_unique and not partner_unique:
            frm, frmc, to, toc, kind = partner, base_col, owner, owner_col, "many_to_one"
        elif partner_unique and not owner_unique:
            frm, frmc, to, toc, kind = owner, owner_col, partner, base_col, "many_to_one"
        elif owner_unique and partner_unique:
            frm, frmc, to, toc, kind = partner, base_col, owner, owner_col, "one_to_one"
        else:
            continue  # neither side unique -> many-to-many, skip (avoid a bad model)
        candidates.append({"from_table": frm, "from_col": frmc, "to_table": to,
                           "to_col": toc, "kind": kind})

    # one active relationship per unordered table pair (first wins); drop extras
    rels, used_pairs, seen = [], set(), set()
    for r in candidates:
        key = (r["from_table"], r["from_col"], r["to_table"], r["to_col"])
        pair = frozenset((r["from_table"], r["to_table"]))
        if key in seen or pair in used_pairs:
            continue
        seen.add(key)
        used_pairs.add(pair)
        rels.append(r)
    return rels

def generate_relationships_tmdl(rels):
    """One TMDL relationship per join. Default cardinality is many-to-one (omitted props),
    which matches from=many -> to=one.

    Optional per-relationship keys (default off, so existing callers are byte-identical):
    ``is_active`` -- when explicitly ``False`` the relationship is emitted ``isActive: false``
    (a role-playing/secondary join activated via ``USERELATIONSHIP``); ``join_on_date_behavior``
    -- e.g. ``"datePartOnly"`` so a Date-dimension join ignores any time component on the fact
    column (otherwise a timestamp at 13:45 silently fails to match a midnight calendar key);
    ``cardinality`` -- when ``"many_to_many"`` the relationship is emitted with ``toCardinality:
    many`` + ``crossFilteringBehavior: oneDirection``. An authored Tableau object-graph
    relationship is an ad-hoc, uniqueness-agnostic join, so it is translated many-to-many: Power
    BI never applies its unique-key requirement to an m:m join, so a non-unique target can't
    reject the relationship and cancel the batch (which would collateral-drop the generated Date
    join on first refresh). Filter propagates ONE way, from the ``toColumn`` (dimension/lookup)
    side to the ``fromColumn`` (fact) side -- the same dim->fact direction as the default
    many-to-one, but without the uniqueness constraint. The generated Date-dimension relationships
    carry no ``cardinality`` key and so stay the default many-to-one (Date[Date] is unique by
    construction).

    ``cross_filter`` -- when ``"both"`` the relationship is emitted
    ``crossFilteringBehavior: bothDirections``. Set ONLY for a relationship recovered from a Tableau
    PHYSICAL join (``<relation type='join'>``), and it is what makes those numbers right. A physical
    join hands Tableau ONE denormalized rowset, so a filter on any column restricts every column; a
    Power BI relationship propagates one way only, so a measure aggregating the ``to`` (lookup) side
    and broken down by the ``from`` (fact) side silently returns the GRAND TOTAL on every mark --
    validating clean and rendering fine. Measured on a Salesforce case-management workbook: all seven
    Engagement Stage bars read 2,638 (the unfiltered client count) rather than 708/30/17/85/24/25/20.

    Deliberately NOT set for a Tableau LOGICAL relationship (the 2020.2+ "noodle"), which is already
    a per-query semantic join exactly like Power BI's own and must stay one-directional, nor for the
    generated Date dimension -- a shared Date bridges several datasources, and making it
    bidirectional would let one datasource's filters reach another's tables, silently fusing islands
    the workbook keeps separate.
    """
    if not rels:
        return None
    blocks = []
    for r in rels:
        lines = [f"relationship {uuid.uuid4()}"]
        if r.get("is_active") is False:
            lines.append("\tisActive: false")
        if r.get("join_on_date_behavior"):
            lines.append(f"\tjoinOnDateBehavior: {r['join_on_date_behavior']}")
        if r.get("cardinality") == "many_to_many":
            lines.append("\ttoCardinality: many")
            lines.append("\tcrossFilteringBehavior: %s"
                         % ("bothDirections" if r.get("cross_filter") == "both" else "oneDirection"))
        elif r.get("cross_filter") == "both":
            lines.append("\tcrossFilteringBehavior: bothDirections")
        lines.append(f"\tfromColumn: {q(r['from_table'])}.{q(r['from_col'])}")
        lines.append(f"\ttoColumn: {q(r['to_table'])}.{q(r['to_col'])}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n"


# -- relationships.tmdl round-trip (post-deploy cardinality upgrade) -----------
# These read a DEPLOYED ``definition/relationships.tmdl`` back (getDefinition), let a data probe
# decide which many-to-many joins have a unique target, and re-emit -- PRESERVING each relationship's
# identifier (GUID) and every property line, changing only the cardinality of the joins being
# upgraded. Distinct from ``generate_relationships_tmdl`` (which mints a fresh ``uuid4()`` per call
# and only knows the from/to dict shape): a post-deploy rewrite must keep the existing relationship
# identities and pass through any property the service serialized that the generator never emits.

_REL_HEADER = re.compile(r"^relationship\s+(.+?)\s*$")
_REL_PROP = re.compile(r"^(\w+):\s*(.*)$")


def _unq_ident(token):
    """Reverse :func:`q`: a single-quoted TMDL identifier -> its raw name (``''`` -> ``'``); a bare
    identifier is returned unchanged."""
    token = token.strip()
    if len(token) >= 2 and token.startswith("'") and token.endswith("'"):
        return token[1:-1].replace("''", "'")
    return token


def _split_col_ref(value):
    """Split a ``Table.Column`` TMDL reference into ``(table, column)`` raw names, honoring the
    single-quote quoting :func:`q` applies (so a dotted or spaced name inside quotes is not split on
    its interior ``.``). Returns ``(None, None)`` when a table/column pair can't be recovered."""
    value = value.strip()
    parts, buf, in_q, i = [], "", False, 0
    while i < len(value):
        ch = value[i]
        if ch == "'":
            if in_q and i + 1 < len(value) and value[i + 1] == "'":
                buf += "''"
                i += 2
                continue
            in_q = not in_q
            buf += ch
        elif ch == "." and not in_q:
            parts.append(buf)
            buf = ""
        else:
            buf += ch
        i += 1
    parts.append(buf)
    if len(parts) < 2:
        return None, None
    return _unq_ident(parts[0]), _unq_ident(parts[-1])


def parse_relationships_tmdl(text):
    """Parse a ``relationships.tmdl`` body into an ordered list of relationship dicts.

    Tolerant of the service's own re-serialization (arbitrary indentation, property order, and
    properties this skill never emits): each block starts at a column-0 ``relationship <name>`` line;
    every following indented ``key: value`` line is captured in order in ``_props`` (non key/value
    lines are kept verbatim as ``(None, rawline)``) so :func:`render_relationships_tmdl` can round-trip
    it without dropping anything. The semantic fields used by the cardinality decision are lifted out
    alongside: ``name`` (the identifier/GUID), ``from_table``/``from_col``, ``to_table``/``to_col``,
    ``to_cardinality``, ``cross_filter``, ``is_active``, ``join_on_date_behavior``.
    """
    if not text:
        return []
    raw_blocks, cur = [], None
    for line in text.splitlines():
        if _REL_HEADER.match(line) and not line[:1].isspace():
            if cur is not None:
                raw_blocks.append(cur)
            cur = [line]
        elif cur is not None:
            cur.append(line)
    if cur is not None:
        raw_blocks.append(cur)

    rels = []
    for block in raw_blocks:
        name = _REL_HEADER.match(block[0]).group(1)
        props = []
        for line in block[1:]:
            stripped = line.strip()
            if not stripped:
                continue
            m = _REL_PROP.match(stripped)
            if m:
                props.append((m.group(1), m.group(2).strip()))
            else:
                props.append((None, stripped))
        rel = {"name": name, "_props": props, "from_table": None, "from_col": None,
               "to_table": None, "to_col": None, "to_cardinality": None, "cross_filter": None,
               "is_active": None, "join_on_date_behavior": None}
        for key, val in props:
            if key == "fromColumn":
                rel["from_table"], rel["from_col"] = _split_col_ref(val)
            elif key == "toColumn":
                rel["to_table"], rel["to_col"] = _split_col_ref(val)
            elif key == "toCardinality":
                rel["to_cardinality"] = val
            elif key == "crossFilteringBehavior":
                rel["cross_filter"] = val
            elif key == "isActive":
                rel["is_active"] = (val == "true")
            elif key == "joinOnDateBehavior":
                rel["join_on_date_behavior"] = val
        rels.append(rel)
    return rels


def render_relationships_tmdl(rels):
    """Re-emit parsed relationship dicts, PRESERVING each ``name`` (GUID) and its ``_props`` order.

    The inverse of :func:`parse_relationships_tmdl`: ``parse -> render`` normalizes only whitespace
    (tab indentation, single blank line between blocks) -- never the identifiers or the set of
    properties. Property lines are re-tab-indented; a captured non key/value line is re-emitted
    verbatim. Returns ``None`` for an empty list (matching ``generate_relationships_tmdl``).
    """
    if not rels:
        return None
    blocks = []
    for r in rels:
        lines = [f"relationship {r['name']}"]
        for key, val in r.get("_props", []):
            lines.append(f"\t{val}" if key is None else f"\t{key}: {val}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n"


def upgrade_relationship_cardinality(rels, unique_fn):
    """Upgrade the cardinality of many-to-many relationships whose TARGET column is unique.

    ``unique_fn(table, column) -> True | False | None`` reports whether ``column`` is a candidate key
    of ``table`` (``None`` = unknown/could-not-probe). For every relationship currently emitted
    ``toCardinality: many`` (the marker :func:`generate_relationships_tmdl` writes for an
    uniqueness-agnostic Tableau object-graph join), the ``toColumn`` side is probed; when -- and only
    when -- it is definitively unique (``True``) the join is upgraded to the default many-to-one by
    dropping its ``toCardinality: many`` and companion ``crossFilteringBehavior: oneDirection`` lines.

    Deliberately conservative -- this runs unattended against a live model, and a wrong m:1 on a
    non-unique target would be rejected on refresh and cancel the whole relationship batch:
      * only the ``toColumn`` (dimension/lookup) side is tested; the direction is never flipped and
        one-to-one is never inferred, so an authored join's orientation is preserved;
      * ``False`` or ``None`` (probe failed, empty table, or genuinely non-unique) keeps m:m;
      * relationships not currently m:m are passed through untouched.
    Returns ``(new_rels, changed_names)`` -- a fresh list (inputs untouched) and the identifiers of
    the relationships that were upgraded.
    """
    new_rels, changed = [], []
    for r in rels:
        if r.get("to_cardinality") != "many":
            new_rels.append(r)
            continue
        verdict = None
        try:
            verdict = unique_fn(r.get("to_table"), r.get("to_col"))
        except Exception:
            verdict = None
        if verdict is not True:
            new_rels.append(r)
            continue
        upgraded = dict(r)
        upgraded["_props"] = [
            (k, v) for (k, v) in r.get("_props", [])
            if not (k == "toCardinality" and v.strip() == "many")
            and not (k == "crossFilteringBehavior" and v.strip() == "oneDirection")
        ]
        upgraded["to_cardinality"] = None
        upgraded["cross_filter"] = None
        new_rels.append(upgraded)
        changed.append(r["name"])
    return new_rels, changed


def generate_pbism():
    return json.dumps({
        "$schema": "https://developer.microsoft.com/json-schemas/fabric/item/semanticModel/definitionProperties/1.0.0/schema.json",
        "version": "4.2",
        "settings": {}
    }, indent=2)

def generate_platform(display_name):
    return json.dumps({
        "$schema": "https://developer.microsoft.com/json-schemas/fabric/gitIntegration/platformProperties/2.0.0/schema.json",
        "metadata": {"type": "SemanticModel", "displayName": display_name},
        "config": {"version": "2.0", "logicalId": "00000000-0000-0000-0000-000000000000"}
    }, indent=2)

def encode(text):
    return base64.b64encode(text.encode("utf-8") if isinstance(text, str) else text).decode("ascii")


# == MODEL OBJECT ENRICHMENT ===================================================
# Hierarchies, display folders, and row-level-security (RLS) roles are first-class
# Tabular model objects that the core table/column/measure rebuild does not emit.
# This section parses them out of the Tableau ``.tds`` XML, resolves their field
# references against the rebuilt model, and renders the corresponding TMDL:
#
#   * drill paths  -> table ``hierarchy`` blocks (ordered ``level``/``column`` refs)
#   * field folders -> the ``displayFolder`` property on columns and measures
#   * user filters  -> ``role`` blocks with ``tablePermission`` DAX filters
#
# TMDL grammar follows Microsoft's official Tabular Model Definition Language docs.
# Everything here is additive and OPTIONAL: with no model objects present the output
# is byte-for-byte identical to the un-enriched model.

_USER_FUNC_RE = re.compile(
    r"\b(USERNAME|USERDOMAIN|ISMEMBEROF|ISUSERNAME|FULLNAME)\s*\(", re.IGNORECASE)

# A Tableau bracketed name. A literal ``]`` inside a name is escaped by DOUBLING it
# (``]]``), so a name segment is "non-bracket chars, or a doubled ``]``". The shared
# resolver (connection_to_m) strips only the OUTER brackets and PRESERVES the doubled
# ``]]``, so the patterns below must NOT un-double either -- the captured token has to match
# the resolver's caption byte-for-byte (e.g. ``[A]]B]`` -> ``A]]B``).
_NAME_INNER = r"(?:[^\]]|\]\])*"
_NAME_INNER1 = r"(?:[^\]]|\]\])+"
_BRACKETED_NAME = re.compile(r"\[(" + _NAME_INNER + r")\]")


def _ns_local(tag):
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _iter_local(root, name):
    return [e for e in root.iter() if _ns_local(e.tag) == name]


def _children_local(elem, name):
    return [c for c in list(elem) if _ns_local(c.tag) == name]


def _field_token(s):
    """Normalize a Tableau field reference to its bare local token.

    Tableau references a field as ``[Name]`` and frequently QUALIFIES it with one or more
    leading segments (``[connection].[Name]``, ``[Orders].[Category]``) in real ``.tds``
    documents. The trailing bracketed segment is the field's local name, so this returns the
    inner text of the LAST bracketed segment -- which also leaves a simple ``[Name]`` or a
    bare ``Name`` untouched. A literal ``]`` inside a name is kept doubled (``]]``) to match
    the shared resolver's caption. Applying it uniformly to drill-path levels, folder items,
    calc column names, and filter columns keeps wiring consistent across qualified/unqualified
    forms.
    """
    s = (s or "").strip()
    if not s:
        return ""
    segments = _BRACKETED_NAME.findall(s)
    if segments:
        return segments[-1].strip()
    return s


def _tab_str(literal):
    """Unwrap a Tableau quoted string literal to its plain value.

    Tableau serializes a group member label / source value as a double-quoted literal
    (``&quot;3M&quot;`` -> ``"3M"``). Strip one layer of surrounding double quotes and
    unescape backslash escapes in a single left-to-right pass. A non-quoted token is
    returned stripped (defensive)."""
    s = (literal or "").strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1]
    return re.sub(r"\\(.)", r"\1", s)


def _parse_group_object(col, calc):
    """Parse a ``categorical-bin`` (Tableau Group) ``<column>`` into a raw group dict, or
    ``None`` when it carries no usable ``(label, values)`` member. A value-less catch-all
    ``<bin default-name='true'>`` is naturally excluded by the ``label and vals`` guard."""
    base = _field_token(calc.get("column"))
    if not base:
        return None
    members = []
    for b in _children_local(calc, "bin"):
        label = _tab_str(b.get("value"))
        vals = [_tab_str(v.text) for v in _children_local(b, "value") if (v.text or "").strip()]
        vals = [v for v in vals if v]
        if label and vals:
            members.append((label, vals))
    if not members:
        return None
    return {
        "name": col.get("caption") or _field_token(col.get("name")),
        "base": base,
        "include_others_as_self": (calc.get("new-bin") == "true"),
        "members": members,
    }


def _parse_bin_object(col, calc):
    """Parse a numeric ``bin`` ``<column>`` into a raw bin dict, or ``None`` when it has no
    base formula. Width is resolved later (literal ``size`` or a ``size-parameter`` default)."""
    formula = (calc.get("formula") or "").strip()
    if not formula:
        return None
    return {
        "name": col.get("caption") or _field_token(col.get("name")),
        "base": _field_token(formula),
        "base_formula": formula,
        "peg": (calc.get("peg") or "").strip(),
        "size_literal": (calc.get("size") or "").strip(),
        "size_parameter": _field_token(calc.get("size-parameter")),
    }


# -- Tableau SETS --------------------------------------------------------------------------------
#
# A Tableau *set* is a named, reusable membership test over one dimension. It is serialised as a
# ``<group name='[Set 1]'>`` holding a nested ``<groupfilter>`` tree -- NOT a ``<column>``, so
# ``extract_calcs`` skips it (it has no ``formula``) and every reference to it fails field
# resolution. Measured on the corpus, that is not theoretical: ``0078_top_n_and_other`` uses one
# inside a calculation --
#
#     IF [Set 1] THEN [Customer Name] ELSE ... "Other" END
#
# -- and the whole column stubbed to ``BLANK()`` with ``unresolved/ambiguous field [Set 1]``, in the
# workbook whose entire subject is that idiom.
#
# The fix is to give the set a home the rest of the pipeline already understands: emit it as a
# BOOLEAN calculated column named after the set. Nothing in the calc translator needs to change --
# ``[Set 1]`` then resolves like any other column, and ``IF [Set 1] THEN ...`` translates itself.
#
# Scope is deliberately narrow and fail-CLOSED. Only a Top-N set whose ordering expression is a
# SIMPLE aggregate over a single field, and whose count resolves to an integer, is emitted. Anything
# else returns a reason and is disclosed rather than guessed at -- a wrong membership test is worse
# than an unresolved one, because it renders a plausible chart.
_SET_AGG_RE = re.compile(
    r"^\s*(SUM|AVG|MIN|MAX|COUNT|COUNTD)\s*\(\s*\[([^\]]+)\]\s*\)\s*$", re.I)

_SET_AGG_DAX = {"SUM": "SUM", "AVG": "AVERAGE", "MIN": "MIN", "MAX": "MAX",
                "COUNT": "COUNT", "COUNTD": "DISTINCTCOUNT"}


def _parse_set_object(group):
    """Parse a ``<group>`` set definition into a raw dict, or ``None`` when it is not a set.

    Mirrors :func:`_parse_group_object`. ``auto`` marks Tableau's own dashboard machinery --
    ``Action (...)`` / ``Tooltip (...)`` / ``Highlight (...)`` -- which is generated for dashboard
    actions rather than authored, and is correctly NOT translated: those are Power BI's native
    cross-filtering, not a model object. Measured: 33 of 65 groups in the corpus are these.
    """
    raw = (group.get("name") or "").strip()
    name = raw.strip("[]")
    if not name:
        return None
    gfs = list(_iter_local(group, "groupfilter"))
    if not gfs:
        return None
    funcs = [gf.get("function") for gf in gfs]
    kind = None
    for fn, label in (("end", "top-n"), ("range", "range"),
                      ("crossjoin", "crossjoin"), ("filter", "condition"),
                      ("union", "member-list"), ("member", "member-list")):
        if fn in funcs:
            kind = label
            break
    detail = {}
    level = None
    members = []
    negated = "except" in funcs
    for gf in gfs:
        if gf.get("level") and level is None:
            level = gf.get("level")
        if gf.get("function") == "member" and gf.get("member") is not None:
            members.append(gf.get("member"))
        for attr in ("from", "to", "count", "units", "end", "direction", "expression"):
            if gf.get(attr) is not None and attr not in detail:
                detail[attr] = gf.get(attr)
    if members:
        detail["members"] = members
    if negated:
        detail["negated"] = True
    return {
        "name": name,
        "caption": (group.get("caption") or "").strip() or name,
        "kind": kind or "other",
        "level": _field_token(level) if level else None,
        "auto": bool(re.match(r"^(?:Action|Tooltip|Highlight)\s*\(", name)),
        "detail": detail,
    }


def _set_count_value(raw, parameters):
    """The integer N for a Top-N set, or ``(None, reason)``.

    Tableau commonly drives N from a parameter (all 3 referenced Top-N sets in the corpus do). A
    Power BI CALCULATED COLUMN is evaluated at refresh and **cannot** depend on a slicer selection,
    so an interactive parameter cannot stay interactive here. The honest deterministic choice is the
    parameter's CURRENT value, disclosed -- not a silent default, and not a refusal that loses the
    whole calc.
    """
    s = str(raw or "").strip()
    if not s:
        return None, "the set has no count"
    if s.lstrip("-").isdigit():
        return int(s), None
    m = re.match(r"^\[Parameters?\]\.\[([^\]]+)\]$", s)
    if not m:
        return None, "count is not a literal or a parameter reference: %s" % s
    want = m.group(1).strip().lower()
    for p in parameters or []:
        if not isinstance(p, dict):
            continue
        names = {str(p.get(k) or "").strip().strip("[]").lower()
                 for k in ("internal", "internal_name", "name", "caption")}
        if want in names:
            for k in ("current_value", "value", "default", "current"):
                v = p.get(k)
                if v is None:
                    continue
                try:
                    return int(float(str(v).strip().strip('"'))), None
                except (TypeError, ValueError):
                    continue
            return None, "parameter '%s' has no usable current value" % m.group(1)
    return None, "parameter '%s' not found" % m.group(1)


def resolve_set_object(s, resolve, parameters=None):
    """Resolve a parsed set into ``(table, calc-column TMDL)`` or ``(None, {"name", "reason"})``.

    Emits a BOOLEAN column: ``TRUE`` for members of the set, ``FALSE`` otherwise -- which is exactly
    what ``IF [Set 1] THEN ...`` expects, so the existing calc translator needs no change.

    The DAX uses ``RANKX`` with an explicit value argument rather than relying on the calculated
    column's row context, and computes that value with ``ALLEXCEPT`` on the ranked column. Both are
    deliberate: a bare ``RANKX(ALL(...), <expr>)`` in a calculated column ranks the wrong thing when
    the table has repeated rows per member, which is the normal case for a fact table.
    """
    name = s.get("name")
    if s.get("auto"):
        return None, {"name": name, "reason": "dashboard action/tooltip machinery, not an authored set"}
    kind = s.get("kind")
    if kind not in ("top-n", "member-list", "condition"):
        return None, {"name": name,
                      "reason": "only Top-N, member-list, and condition sets are translated so far (this is '%s')" % kind}
    level = s.get("level")
    if not level:
        return None, {"name": name, "reason": "the set names no dimension"}
    placed = resolve(level)
    if not placed:
        return None, {"name": name, "reason": "could not resolve the set's dimension '%s'" % level}
    table, column = placed[0], placed[1]
    col_type = placed[2] if len(placed) >= 3 else "string"
    d = s.get("detail") or {}
    t, c = q(table), q(column)

    if kind == "member-list":
        raw_members = list(d.get("members") or [])
        if not raw_members:
            return None, {"name": name, "reason": "member-list set has no members"}
        is_num = col_type in ("int64", "double", "decimal")
        parsed_vals = []
        for raw_m in raw_members:
            txt = str(raw_m).strip()
            if txt.lower() in ("%null%", "null"):
                parsed_vals.append(None)
                continue
            if txt.startswith('"') and txt.endswith('"') and len(txt) >= 2:
                txt = txt[1:-1].replace('\\"', '"')
            if is_num:
                try:
                    float(txt)
                    parsed_vals.append(txt)
                except ValueError:
                    return None, {"name": name, "reason": "non-numeric member %r for numeric column" % raw_m}
            else:
                parsed_vals.append(txt)
        col_ref = "%s[%s]" % (t, c)
        terms = []
        has_null = any(v is None for v in parsed_vals)
        non_null = [v for v in parsed_vals if v is not None]
        if is_num and non_null:
            terms.append("%s IN {%s}" % (col_ref, ", ".join(non_null)))
        elif non_null:
            for v in non_null:
                terms.append('EXACT(%s, "%s")' % (col_ref, v.replace('"', '""')))
        if has_null:
            terms.append("ISBLANK(%s)" % col_ref)
        if not terms:
            return None, {"name": name, "reason": "member-list set has no usable members"}
        expr = " || ".join(terms)
        if d.get("negated"):
            expr = "NOT(%s)" % expr
        block = (
            "\tcolumn %s = %s\n"
            "\t\tdataType: boolean\n"
            "\t\tlineageTag: %s\n"
            "\t\tsummarizeBy: none\n"
            "\t\tannotation TableauSet = %s\n"
            "\t\tannotation TranslatedBy = deterministic\n"
            % (q(name), expr, uuid.uuid4(),
               "member-list (%d member%s%s)" % (
                   len(parsed_vals), "s" if len(parsed_vals) != 1 else "",
                   ", negated" if d.get("negated") else ""))
        )
        return (table, block), {
            "name": name, "table": table, "column": column, "kind": "member-list",
            "member_count": len(parsed_vals), "negated": bool(d.get("negated")),
            "count_source": "member-list",
        }

    if kind == "condition":
        expr_str = str(d.get("expression") or "").strip()
        if not expr_str:
            return None, {"name": name, "reason": "condition set carries no expression"}
        try:
            from . import calc_to_dax as _c2d
        except ImportError:
            import calc_to_dax as _c2d
        # Normalize resolver to 3-tuple (table, column, tmdl_type) expected by calc_to_dax.
        def _res3(cap, default_type="string"):
            hit = resolve(cap)
            if not hit:
                return None
            if len(hit) >= 3:
                return (hit[0], hit[1], hit[2])
            return (hit[0], hit[1], default_type)
        # 1) Try row-level boolean condition (e.g. [TECHNOLOGY] != "NC")
        cdax, _creason, ctabs, cdt = _c2d.translate_tableau_calc_to_column_dax_typed(
            expr_str, lambda cap: _res3(cap, "string"), known_tables={table})
        if cdax and cdt == "bool" and (not ctabs or ctabs == {table}):
            dax_body = cdax
        else:
            # 2) Try aggregate boolean condition scoped to the set's dimension (e.g. SUM([Sales]) > 400)
            mdax, _mreason, mtabs, mdt = _c2d.translate_tableau_calc_to_dax_typed(
                expr_str, lambda cap: _res3(cap, "double"), known_tables={table})
            if not (mdax and mdt == "bool" and (not mtabs or mtabs == {table})):
                return None, {"name": name, "reason": "condition set expression could not be translated faithfully: %s" % expr_str}
            dax_body = "CALCULATE(%s, ALLEXCEPT(%s, %s[%s]))" % (mdax, t, t, c)
        block = (
            "\tcolumn %s = %s\n"
            "\t\tdataType: boolean\n"
            "\t\tlineageTag: %s\n"
            "\t\tsummarizeBy: none\n"
            "\t\tannotation TableauSet = condition: %s\n"
            "\t\tannotation TranslatedBy = deterministic\n"
            % (q(name), dax_body, uuid.uuid4(), " ".join(expr_str.split()))
        )
        return (table, block), {
            "name": name, "table": table, "column": column, "kind": "condition",
            "expression": expr_str, "count_source": "condition",
        }

    m = _SET_AGG_RE.match(str(d.get("expression") or ""))
    if not m:
        return None, {"name": name,
                      "reason": "ordering expression is not a simple aggregate: %s"
                                % (d.get("expression") or "(none)")}
    agg_dax = _SET_AGG_DAX[m.group(1).upper()]
    measure_field = m.group(2).strip()
    placed_measure = resolve(measure_field)
    if not placed_measure:
        return None, {"name": name,
                      "reason": "could not resolve the ordering field '%s'" % measure_field}
    if placed_measure[0] != table:
        return None, {"name": name,
                      "reason": "the set's dimension and ordering field are on different tables "
                                "(%s vs %s)" % (table, placed_measure[0])}
    n, why = _set_count_value(d.get("count"), parameters)
    if n is None:
        return None, {"name": name, "reason": why}
    if n <= 0:
        return None, {"name": name, "reason": "count is not positive: %s" % n}

    end = (d.get("end") or "top").strip().lower()
    direction = (d.get("direction") or "DESC").strip().upper()
    if direction not in ("ASC", "DESC"):
        direction = "DESC"
    # "bottom N" is the same rank test with the order flipped.
    if end == "bottom":
        direction = "ASC" if direction == "DESC" else "DESC"

    t, c, mcol = q(table), q(column), q(placed_measure[1])
    agg = "%s(%s[%s])" % (agg_dax, t, mcol)
    dax = (
        "\n\t\t\tVAR __self = CALCULATE(%s, ALLEXCEPT(%s, %s[%s]))"
        "\n\t\t\tVAR __rank = RANKX(ALL(%s[%s]), CALCULATE(%s), __self, %s)"
        "\n\t\t\tRETURN __rank <= %d" % (agg, t, t, c, t, c, agg, direction, n)
    )
    block = (
        "\tcolumn %s = %s\n"
        "\t\tdataType: boolean\n"
        "\t\tlineageTag: %s\n"
        "\t\tsummarizeBy: none\n"
        "\t\tannotation TableauSet = %s\n"
        "\t\tannotation TranslatedBy = deterministic\n"
        % (q(name), dax, uuid.uuid4(),
           " ".join(("%s %s %d by %s %s" % (end, d.get("units") or "records", n,
                                            direction, d.get("expression"))).split()))
    )
    return (table, block), {"name": name, "table": table, "column": column,
                            "n": n, "end": end, "direction": direction,
                            "count_source": ("literal" if str(d.get("count") or "").strip().lstrip("-").isdigit()
                                             else "parameter current value (%s)" % d.get("count"))}


_CALC_COL_NAME_RE = re.compile(r"^\tcolumn\s+('(?:[^']|'')*'|[^\s=]+)\s*=", re.M)
_CALC_COL_DTYPE_RE = re.compile(r"^\t\tdataType:\s*(\S+)\s*$", re.M)


def synthetic_column_refs(calc_columns):
    """``{name_lower: (table, name, tmdl_type)}`` for every SYNTHETIC calc column being emitted.

    Groups, Bins and Sets are all spliced onto their home table AFTER the model is assembled, via
    ``calc_columns`` -> ``enrich_table_tmdl``. They are therefore absent from the datasource-metadata
    resolver, so a calc referencing one stubs with ``unresolved/ambiguous field`` -- measured on
    ``0078_top_n_and_other``, whose ``Names`` column stubbed to ``BLANK()`` on ``[Set 1]`` in the
    workbook whose entire subject is that idiom.

    This is exactly the problem ``assemble_model._build_column_refs`` already solves for SIBLING
    calcs ("the sibling is being CREATED and so is absent from the datasource-metadata resolver"),
    so the fix is to seed that map rather than to add a resolver. Nothing here touches the
    descriptor, which is what feeds the M query -- so a synthetic column can never leak into the
    partition and ask the source for a column it does not have.

    The type is read from the emitted block's OWN ``dataType:`` line rather than assumed per kind.
    That is authoritative (it is what the model will declare), and it keeps Groups, Bins and Sets on
    one code path. A block that declares no ``dataType`` is skipped rather than defaulted: guessing
    ``string`` for a boolean set would let ``IF [Set 1] THEN ...`` translate with the wrong type,
    which is a silently wrong result rather than an honest stub.
    """
    out = {}
    for table, blocks in (calc_columns or {}).items():
        for block in (blocks if isinstance(blocks, (list, tuple)) else [blocks]):
            if not isinstance(block, str):
                continue
            m = _CALC_COL_NAME_RE.search(block)
            if not m:
                continue
            name = m.group(1)
            if name.startswith("'") and name.endswith("'"):
                name = name[1:-1].replace("''", "'")
            d = _CALC_COL_DTYPE_RE.search(block)
            if not d:
                continue
            out[name.strip().lower()] = (table, name, d.group(1).strip())
    return out


def parse_model_objects(tds_text):
    """Parse hierarchies, display folders, and user filters out of a Tableau ``.tds``.

    Returns a credential-free dict of RAW (caption/internal-name) structures::

        {
          "hierarchies":    [{"name": str, "levels": [field_token, ...]}],
          "display_folders": {field_token: folder_name},
          "field_index":     {internal_name: caption},   # for calc/internal-name lookups
          "user_filters":    {"wired": [calc, ...], "unwired": [calc, ...]},
        }

    ``field_token`` is the bracket-stripped Tableau field reference (a database column's
    local name, or a calculation's internal ``Calculation_xxx`` name). The caller resolves
    those tokens to rebuilt model columns/measures via :func:`resolve_model_objects`.
    A ``calc`` is ``{"internal", "name", "formula"}``; it is ``wired`` when a datasource
    ``<filter>`` references it (an enforced row filter) and ``unwired`` otherwise.
    """
    empty = {"hierarchies": [], "display_folders": {}, "field_index": {},
             "user_filters": {"wired": [], "unwired": []}, "groups": [], "bins": [], "sets": []}
    try:
        root = ET.fromstring(tds_text)
    except ET.ParseError:
        return empty

    hierarchies = []
    for dp in _iter_local(root, "drill-path"):
        name = dp.get("name")
        levels = [_field_token(f.text) for f in _children_local(dp, "field")
                  if (f.text or "").strip()]
        if name and levels:
            hierarchies.append({"name": name, "levels": levels})

    folders = {}
    for fld in _iter_local(root, "folder"):
        fname = (fld.get("name") or "").strip()
        if not fname:
            continue
        for item in _children_local(fld, "folder-item"):
            member = _field_token(item.get("name"))
            if member:
                folders[member] = fname

    field_index = {}
    user_calcs = []
    groups = []
    bins = []
    for col in _iter_local(root, "column"):
        internal = _field_token(col.get("name"))
        if not internal:
            continue
        field_index.setdefault(internal, col.get("caption") or internal)
        calc = _children_local(col, "calculation")
        if calc:
            cls = (calc[0].get("class") or "").strip().lower()
            formula = calc[0].get("formula") or ""
            if _USER_FUNC_RE.search(formula):
                user_calcs.append({"internal": internal,
                                   "name": col.get("caption") or internal,
                                   "formula": formula})
            if cls == "categorical-bin":
                g = _parse_group_object(col, calc[0])
                if g:
                    groups.append(g)
            elif cls == "bin":
                b = _parse_bin_object(col, calc[0])
                if b:
                    bins.append(b)

    wired_cols = {_field_token(f.get("column"))
                  for f in _iter_local(root, "filter") if f.get("column")}
    wired = [c for c in user_calcs if c["internal"] in wired_cols]
    unwired = [c for c in user_calcs if c["internal"] not in wired_cols]

    # Sets are <group> elements at datasource level, not <column>s, so they are collected here
    # rather than in the column loop above. Only sets REFERENCED somewhere are worth emitting -- a
    # workbook can define many and use none (measured: 25 of 28 authored Top-N sets in the corpus
    # are never referenced), and emitting an unused boolean column per set would add noise to every
    # model for no fidelity gain.
    sets = []
    for group in _iter_local(root, "group"):
        s = _parse_set_object(group)
        if not s or s["auto"]:
            continue
        token = "[%s]" % s["name"]
        # The definition itself contains the name once; anything beyond that is a real usage
        # (including column-instance tokens like [io:Set 1:nk]).
        if tds_text.count(token) <= 1 and (":%s:" % s["name"]) not in tds_text:
            continue
        sets.append(s)

    return {"hierarchies": hierarchies, "display_folders": folders,
            "field_index": field_index,
            "user_filters": {"wired": wired, "unwired": unwired},
            "groups": groups, "bins": bins, "sets": sets}


# -- RLS DAX translation -------------------------------------------------------
# Tableau row-level user filters are most commonly a boolean calc of the shape
# ``[Field] = USERNAME()`` wired as a data-source filter. That maps cleanly to a DAX
# table-permission filter ``'Table'[Column] = USERPRINCIPALNAME()``. Anything richer
# (ISMEMBEROF group logic, USERDOMAIN, compound boolean, an unresolvable field) has no
# safe deterministic DAX equivalent and is deliberately NOT guessed -- it becomes a
# fail-closed manual-review scaffold instead (see :func:`resolve_model_objects`).
# A field reference may be qualified (``[connection].[Field]``); the trailing bracketed
# segment is the local field name, so the capture group always lands on that segment. Names
# keep doubled ``]]`` (see ``_NAME_INNER1``) to match the resolver's caption.
_UF_FIELD = r"(?:\[" + _NAME_INNER1 + r"\]\.)*\[(?P<f>" + _NAME_INNER1 + r")\]"
_UF_EQ_LEFT = re.compile(r"^" + _UF_FIELD + r"\s*=\s*USERNAME\s*\(\s*\)$", re.IGNORECASE)
_UF_EQ_RIGHT = re.compile(r"^USERNAME\s*\(\s*\)\s*=\s*" + _UF_FIELD + r"$", re.IGNORECASE)
# Field references inside a formula, qualifier-aware: a leading ``[seg].`` chain (a
# datasource caption or an INTERNAL federated id like ``federated.<hash>``) is consumed so
# only the trailing LOCAL field token is captured -- a qualifier segment is never mistaken
# for a field.
_QUALIFIED_FIELD_RE = re.compile(
    r"(?:\[" + _NAME_INNER1 + r"\]\.)*\[(?P<f>" + _NAME_INNER1 + r")\]")

# A numeric bin's base must be a SINGLE (optionally qualified) field reference so it binds to
# one numeric column; a compound formula (e.g. ``[a] + [b]``) has no single home column and
# fails closed to a stub rather than mis-binding to a stray bracketed token.
_BIN_SIMPLE_BASE = re.compile(r"^\s*" + _UF_FIELD + r"\s*$")


def _dax_table_ref(name):
    """A DAX table reference: single-quoted, embedded single quotes doubled."""
    return "'" + str(name).replace("'", "''") + "'"


def _dax_column_ref(name):
    """A DAX column reference: bracketed, embedded closing brackets doubled."""
    return "[" + str(name).replace("]", "]]") + "]"


def _dax_str_literal(value):
    """A DAX string literal: double-quoted, embedded double quotes doubled."""
    return '"' + str(value).replace('"', '""') + '"'


def _dax_string_set(values):
    """A DAX value set ``{ "a", "b" }`` of string literals (for ``<col> IN {...}``)."""
    return "{ " + ", ".join(_dax_str_literal(v) for v in values) + " }"


def _num_or_none(s):
    """``float(s)`` or ``None`` -- never raises."""
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _fmt_num(n):
    """Render a number without a trailing ``.0`` for whole values (200 not 200.0)."""
    f = float(n)
    return str(int(f)) if f.is_integer() else repr(f)


def translate_user_filter_to_dax(formula, resolve_field):
    """Translate a Tableau user-filter formula to a DAX table-permission expression.

    Returns ``(dax | None, table | None, reason)``. Only the safe ``[Field] = USERNAME()``
    equality (either operand order) is translated; everything else returns ``None`` with a
    human-readable reason so the caller emits a manual-review scaffold rather than a guess.
    """
    norm = " ".join((formula or "").split())
    m = _UF_EQ_LEFT.match(norm) or _UF_EQ_RIGHT.match(norm)
    if not m:
        return None, None, "unsupported user-filter expression (no safe DAX equivalent)"
    caption = m.group("f")
    resolved = resolve_field(caption)
    if not resolved:
        return None, None, f"could not unambiguously resolve field [{caption}]"
    table, col = resolved[0], resolved[1]
    dax = f"{_dax_table_ref(table)}{_dax_column_ref(col)} = USERPRINCIPALNAME()"
    return dax, table, "translated"


def _tables_from_formula(formula, resolve_field):
    """Distinct rebuilt tables referenced by field tokens in a formula (ordered).

    Qualifier-aware: ``[ds].[Field]`` contributes the table behind ``Field``, never one
    behind the qualifier segment.
    """
    out = []
    for m in _QUALIFIED_FIELD_RE.finditer(formula or ""):
        resolved = resolve_field(m.group("f"))
        if resolved and resolved[0] not in out:
            out.append(resolved[0])
    return out


def make_case_insensitive_resolver(resolve_field, ci_index):
    """Wrap ``resolve_field`` with an UNAMBIGUOUS case-insensitive fallback.

    Real Tableau workbooks reference one physical field with drifting case across sheets and
    blends (``[Order_ID]`` vs ``[ORDER_ID]``). The exact resolver is always tried first, so
    existing resolution is byte-for-byte unchanged; only on an exact miss does the fallback
    look the token up case-insensitively, and ONLY when exactly one column matches -- two
    columns whose names differ only by case stay unresolved (fail-closed) rather than being
    guessed between. ``ci_index`` maps ``lower(caption) -> [(table, column, type), ...]``.
    """
    def resolve(token):
        hit = resolve_field(token)
        if hit:
            return hit
        bucket = ci_index.get((token or "").strip().lower())
        if bucket and len(bucket) == 1:
            return bucket[0]
        return None
    return resolve


# -- field-token resolution ----------------------------------------------------
def _resolve_member(token, resolve_field, field_index):
    """Resolve a Tableau field token to a rebuilt ``(table, column)`` or ``None``.

    Tries the token directly (a database column's local name resolves as-is), then its
    caption via ``field_index`` (calculations are referenced by an internal name whose
    caption is the user-facing field name).
    """
    resolved = resolve_field(token)
    if resolved:
        return resolved[0], resolved[1]
    caption = field_index.get(token)
    if caption and caption != token:
        resolved = resolve_field(caption)
        if resolved:
            return resolved[0], resolved[1]
    return None


def _unique(name, used, fallback="Object"):
    base = name or fallback
    final, i = base, 2
    while final in used:
        final, i = f"{base} {i}", i + 1
    used.add(final)
    return final


def _append_hierarchy(bucket, name, levels):
    """Append a hierarchy to a table bucket, de-duplicating hierarchy and level names."""
    used_names = {h["name"] for h in bucket}
    final = _unique(name, set(used_names), "Hierarchy")
    seen, out = set(), []
    for level_name, col in levels:
        out.append((_unique(level_name, seen, "Level"), col))
    bucket.append({"name": final, "levels": out})


def _build_role(user_filter, resolve_field, data_tables, used_names):
    """Build a role descriptor for one wired user filter (translated or manual-review).

    A translatable filter yields a single ``tablePermission`` on the referenced table.
    Anything else fails CLOSED: ``FALSE()`` on every emitted data table (never an
    unrestricted, annotation-only role), annotated with the original Tableau formula and a
    ``RequiresManualReview`` flag so the intent is preserved and obvious, never dropped.
    """
    name = _unique(user_filter["name"], used_names, "Role")
    formula = user_filter["formula"]
    dax, table, reason = translate_user_filter_to_dax(formula, resolve_field)
    if dax and table:
        return {
            "name": name,
            "table_permissions": [(table, dax)],
            "annotations": [
                ("TableauUserFilter", formula),
                ("TableauIdentityFunction",
                 "USERNAME() mapped to USERPRINCIPALNAME(); verify the column holds the UPN"),
            ],
            "requires_manual_review": False,
            "reason": "translated",
        }
    fail_closed_tables = list(data_tables) or _tables_from_formula(formula, resolve_field)
    if not fail_closed_tables:
        # A manual-review role with no table permissions reads as UNRESTRICTED in TMDL,
        # which would defeat the fail-closed guarantee. Refuse rather than emit a role that
        # silently grants full access; the caller must supply the emitted data-table set.
        raise ValueError(
            f"cannot emit fail-closed RLS role '{name}': no data tables are known to "
            f"restrict (pass the emitted data-table list via data_tables); refusing to "
            f"emit an unrestricted role for untranslatable filter: {formula}"
        )
    return {
        "name": name,
        "table_permissions": [(t, "FALSE()") for t in fail_closed_tables],
        "annotations": [
            ("TableauUserFilter", formula),
            ("RequiresManualReview", "true"),
            ("ManualReviewReason", reason),
        ],
        "requires_manual_review": True,
        "reason": reason,
    }


def _group_calc_column(group, resolve_field, field_index):
    """Resolve a parsed Tableau Group into a ``(table, calc-column TMDL)`` placement plus a
    report entry, or ``(None, skip-report)`` when the base column does not resolve.

    Emits a faithful ``SWITCH(TRUE(), <col> IN {members}, "label", ..., <tail>)`` calc column:
    the tail is the base column itself when Tableau folds unlisted values into their own group
    (``new-bin='true'``), otherwise ``BLANK()``. Never guesses a home when the base is unknown."""
    name = group["name"]
    target = _resolve_member(group["base"], resolve_field, field_index)
    if not target:
        return None, {"name": name, "reason": "base column did not resolve"}
    table, column = target
    ref = _dax_table_ref(table) + _dax_column_ref(column)
    branches = [f"{ref} IN {_dax_string_set(vals)}, {_dax_str_literal(label)}"
                for label, vals in group["members"]]
    tail = ref if group.get("include_others_as_self") else "BLANK()"
    dax = "SWITCH(\n    TRUE(),\n    " + ",\n    ".join(branches) + ",\n    " + tail + "\n)"
    labels = ", ".join(label for label, _ in group["members"])
    formula = f"GROUP([{group['base']}] -> {{{labels}}})"
    tmdl = generate_calc_column_tmdl(name, formula, dax=dax, tmdl_type="string")
    entry = {"name": name, "table": table, "reason": "translated"}
    member_count = sum(len(vals) for _, vals in group["members"])
    if member_count > 200:
        entry["note"] = (f"group maps {member_count} source values; the SWITCH is valid but a "
                         "P2 mapping table (LOOKUPVALUE) scales better")
    return (table, tmdl), entry


def _bin_size(bin_obj, params_by_name):
    """Resolve a bin width to ``(size_float, source_desc)`` or ``(None, reason)``.

    A literal ``size=`` attribute wins; otherwise a ``size-parameter`` is resolved to the
    referenced parameter's DEFAULT value. A width is NEVER assumed."""
    lit = bin_obj.get("size_literal") or ""
    if lit:
        n = _num_or_none(lit)
        return (n, "literal") if n is not None else (None, "size literal is not numeric")
    ref = bin_obj.get("size_parameter") or ""
    if ref:
        p = params_by_name.get(ref.strip().lower())
        if p is not None:
            n = _num_or_none(p.get("default"))
            if n is not None:
                return n, f"parameter default ({ref})"
            return None, f"parameter {ref} has no numeric default"
        return None, f"size parameter {ref} not found"
    return None, "no bin size"


def _bin_calc_column(bin_obj, resolve_field, field_index, params_by_name):
    """Resolve a parsed numeric bin into a ``(table, calc-column TMDL)`` placement plus a
    report entry.

    Faithful width available -> a live ``INT((<col> - peg) / size) * size + peg`` calc column
    (``INT`` floors toward negative infinity, matching Tableau's bin flooring). Base resolves
    but the width does not -> an inert STUB column (preserves intent, never assumes a width) +
    a skip reason. Base does not resolve / is a compound formula -> ``(None, skip-report)``."""
    name = bin_obj["name"]
    if not _BIN_SIMPLE_BASE.match(bin_obj.get("base_formula") or ""):
        return None, {"name": name, "reason": "bin base is not a single numeric column"}
    target = _resolve_member(bin_obj["base"], resolve_field, field_index)
    if not target:
        return None, {"name": name, "reason": "base column did not resolve"}
    table, column = target
    peg = _num_or_none(bin_obj.get("peg"))
    peg = 0.0 if peg is None else peg
    peg_s = _fmt_num(peg)
    size, size_reason = _bin_size(bin_obj, params_by_name)
    if size is None or size == 0:
        formula = f"BIN([{bin_obj['base']}], size=?, peg={peg_s})"
        tmdl = generate_calc_column_tmdl(name, formula, dax=None)
        return (table, tmdl), {"name": name, "table": table,
                               "reason": size_reason, "stub": True}
    ref = _dax_table_ref(table) + _dax_column_ref(column)
    size_s = _fmt_num(size)
    int_type = float(peg).is_integer() and float(size).is_integer()
    dax = f"INT(({ref} - {peg_s}) / {size_s}) * {size_s} + {peg_s}"
    formula = f"BIN([{bin_obj['base']}], size={size_s} ({size_reason}), peg={peg_s})"
    tmdl = generate_calc_column_tmdl(name, formula, dax=dax,
                                     tmdl_type="int64" if int_type else "double")
    entry = {"name": name, "table": table, "reason": "translated"}
    if size_reason.startswith("parameter default"):
        entry["note"] = (f"bin width {size_s} taken from {size_reason}; a live what-if width "
                         "(numeric range parameter + SELECTEDVALUE) is P2")
    return (table, tmdl), entry


def resolve_model_objects(parsed, resolve_field, *, calcs=None, data_tables=None,
                          parameters=None):
    """Resolve RAW parsed model objects against the rebuilt model.

    ``parsed`` is the output of :func:`parse_model_objects`; ``resolve_field`` is the
    descriptor field resolver (caption -> ``(table, column, type)``); ``calcs`` are the
    measures being emitted (so calc fields can land in display folders); ``data_tables``
    are the emitted data-table display names (the fail-closed target set for RLS).

    Returns RESOLVED structures ready for emission plus an audit ``report``::

        {
          "display_folders": {table: {member_name: folder}},
          "hierarchies":     {table: [{"name", "levels": [(level_name, column)]}]},
          "roles":           [role_descriptor, ...],
          "report": {"display_folders": {...}, "hierarchies": {...}, "rls": {...}},
        }
    """
    field_index = parsed.get("field_index") or {}
    measure_names = {c.get("name") for c in (calcs or []) if c.get("name")}
    data_tables = list(data_tables or [])

    resolved_folders = {}
    folder_report = {"resolved": [], "unresolved": []}
    for member, folder in (parsed.get("display_folders") or {}).items():
        target = _resolve_member(member, resolve_field, field_index)
        if target:
            resolved_folders.setdefault(target[0], {})[target[1]] = folder
            folder_report["resolved"].append(member)
            continue
        caption = field_index.get(member, member)
        measure = caption if caption in measure_names else (
            member if member in measure_names else None)
        if measure is not None:
            resolved_folders.setdefault("_Measures", {})[measure] = folder
            folder_report["resolved"].append(member)
        else:
            folder_report["unresolved"].append(member)

    resolved_hier = {}
    hier_report = {"emitted": [], "skipped": []}
    for h in (parsed.get("hierarchies") or []):
        levels, tables, ok = [], set(), True
        for token in h["levels"]:
            target = _resolve_member(token, resolve_field, field_index)
            if not target:
                ok = False
                break
            tables.add(target[0])
            levels.append((field_index.get(token, token), target[1]))
        if ok and len(tables) == 1 and levels:
            _append_hierarchy(resolved_hier.setdefault(next(iter(tables)), []),
                              h["name"], levels)
            hier_report["emitted"].append(h["name"])
        else:
            reason = ("level resolves to more than one table" if len(tables) > 1
                      else "no resolvable levels" if not levels
                      else "a level could not be resolved to a model column")
            hier_report["skipped"].append({"name": h["name"], "reason": reason})

    roles = []
    used_role_names = set()
    rls_report = {"translated": [], "manual_review": [],
                  "unwired": [c["name"]
                              for c in (parsed.get("user_filters") or {}).get("unwired", [])]}
    for uf in (parsed.get("user_filters") or {}).get("wired", []):
        role = _build_role(uf, resolve_field, data_tables, used_role_names)
        roles.append(role)
        if role["requires_manual_review"]:
            rls_report["manual_review"].append({"name": role["name"], "reason": role["reason"]})
        else:
            rls_report["translated"].append(role["name"])

    params_by_name = {}
    for p in (parameters or []):
        raw = (p.get("internal_name") or "").strip()
        for key in ((p.get("caption") or "").strip().lower(),
                    raw.lower(), raw.strip("[]").strip().lower()):
            if key:
                params_by_name.setdefault(key, p)

    calc_columns = {}
    # A TMDL table must never declare the same column NAME twice (Power BI refuses to merge two
    # ``Column`` objects that both declare ``expression``). A federated ``layered='true'`` twin
    # yields two identically-named bins, and a Group and a Bin could share a display name; dedup by
    # ``(table, name)`` across BOTH loops so each home table gets each calc column exactly once.
    seen_calc_cols = set()
    groups_report = {"emitted": [], "skipped": [], "notes": []}
    for g in (parsed.get("groups") or []):
        placement, entry = _group_calc_column(g, resolve_field, field_index)
        if placement is not None:
            _key = (placement[0], (entry.get("name") or "").casefold())
            if _key in seen_calc_cols:
                groups_report["notes"].append(
                    {"name": entry.get("name"),
                     "note": "duplicate column name collapsed (already emitted on this table)"})
                continue
            seen_calc_cols.add(_key)
            calc_columns.setdefault(placement[0], []).append(placement[1])
        if entry.get("reason") == "translated":
            groups_report["emitted"].append(entry["name"])
            if entry.get("note"):
                groups_report["notes"].append({"name": entry["name"], "note": entry["note"]})
        else:
            groups_report["skipped"].append({"name": entry["name"], "reason": entry["reason"]})

    bins_report = {"emitted": [], "skipped": [], "notes": []}
    for b in (parsed.get("bins") or []):
        placement, entry = _bin_calc_column(b, resolve_field, field_index, params_by_name)
        if placement is not None:
            _key = (placement[0], (entry.get("name") or "").casefold())
            if _key in seen_calc_cols:
                bins_report["notes"].append(
                    {"name": entry.get("name"),
                     "note": "duplicate column name collapsed (already emitted on this table)"})
                continue
            seen_calc_cols.add(_key)
            calc_columns.setdefault(placement[0], []).append(placement[1])
        if entry.get("reason") == "translated":
            bins_report["emitted"].append(entry["name"])
            if entry.get("note"):
                bins_report["notes"].append({"name": entry["name"], "note": entry["note"]})
        else:
            bins_report["skipped"].append({"name": entry["name"], "reason": entry["reason"]})

    sets_report = {"emitted": [], "skipped": [], "notes": []}
    for s in (parsed.get("sets") or []):
        placement, entry = resolve_set_object(s, resolve_field, parameters)
        if placement is not None:
            _key = (placement[0], (entry.get("name") or "").casefold())
            if _key in seen_calc_cols:
                sets_report["notes"].append(
                    {"name": entry.get("name"),
                     "note": "duplicate column name collapsed (already emitted on this table)"})
                continue
            seen_calc_cols.add(_key)
            calc_columns.setdefault(placement[0], []).append(placement[1])
            # The count source is disclosed, never assumed: a Power BI calculated column is
            # evaluated at REFRESH, so a Tableau parameter driving N cannot stay interactive. The
            # emitted set is fixed at that parameter's current value, and a reader has to be told.
            set_info = {"name": entry["name"], "table": entry["table"], "on": entry["column"],
                        "kind": entry.get("kind") or "top-n",
                        "count_source": entry.get("count_source") or ""}
            if set_info["kind"] == "top-n":
                set_info.update(n=entry["n"], end=entry["end"], direction=entry["direction"])
            elif set_info["kind"] == "member-list":
                set_info.update(member_count=entry.get("member_count", 0),
                                negated=bool(entry.get("negated")))
            elif set_info["kind"] == "condition":
                set_info["expression"] = entry.get("expression", "")
            sets_report["emitted"].append(set_info)
            if str(entry.get("count_source") or "").startswith("parameter"):
                sets_report["notes"].append(
                    {"name": entry["name"],
                     "note": "N is fixed at the parameter's CURRENT value (%d). A Power BI "
                             "calculated column is evaluated at refresh, so it cannot follow an "
                             "interactive parameter; changing the parameter in the report will not "
                             "re-rank this set." % entry["n"]})
        else:
            sets_report["skipped"].append({"name": entry["name"], "reason": entry["reason"]})

    return {
        "display_folders": resolved_folders,
        "hierarchies": resolved_hier,
        "roles": roles,
        "calc_columns": calc_columns,
        "synthetic_column_refs": synthetic_column_refs(calc_columns),
        "report": {"display_folders": folder_report,
                   "hierarchies": hier_report,
                   "rls": rls_report,
                   "groups": groups_report,
                   "bins": bins_report,
                   "sets": sets_report},
    }


# -- TMDL emission for model objects -------------------------------------------
def _quote_text_value(value):
    """A TMDL text property value, always double-quoted with embedded quotes doubled.

    Always quoting is valid for every text value and side-steps the leading/trailing
    whitespace and special-character rules entirely (TMDL strips the wrapping quotes).
    """
    return '"' + str(value).replace('"', '""') + '"'


def _read_identifier(text):
    """Read the leading TMDL identifier from ``text`` (a single-quoted name or bare token)."""
    text = text.lstrip()
    if not text:
        return None
    if text[0] == "'":
        i, buf = 1, []
        while i < len(text):
            ch = text[i]
            if ch == "'":
                if i + 1 < len(text) and text[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                return "".join(buf)
            buf.append(ch)
            i += 1
        return "".join(buf)
    token = []
    for ch in text:
        if ch.isspace():
            break
        token.append(ch)
    return "".join(token) or None


def _decl_name(line, keyword):
    """Return the declared object name if ``line`` is a ``<keyword> <name>`` declaration."""
    prefix = "\t" + keyword + " "
    if not line.startswith(prefix):
        return None
    return _read_identifier(line[len(prefix):])


# -- deterministic object identity (lineageTag stability) ----------------------
# Power BI and Fabric Git integration match a semantic-model object across deploys by its
# ``lineageTag``. Minting a fresh ``uuid4()`` on every run therefore makes each rebuild look like
# "every object was deleted and recreated": a no-op re-migration rewrites ~48 model files, review
# diffs drown in GUID noise, and a redeploy can drop and recreate objects rather than update them
# -- taking with them the report bindings, refresh history and per-object settings that hang off
# the old identity.
#
# So the tags are RE-DERIVED after assembly from each object's own identity PATH in the model
# (``table:Orders/column:Sales``) via UUIDv5. The same model always yields the same tags, and a
# renamed or added object perturbs only its OWN tag -- the property a seeded sequential stream
# cannot offer, since inserting one table there renumbers every object after it.
#
# This runs as a post-pass over the assembled parts rather than at the ~20 emit sites because the
# owning TABLE name is not in scope inside the column / measure / hierarchy renderers, and a tag
# keyed on the column name alone would COLLIDE the moment two tables share a column name (every
# model with two ``Date`` columns), which is an invalid model.
LINEAGE_NAMESPACE = uuid.uuid5(
    uuid.NAMESPACE_URL, "https://github.com/Yarbrdab000/tableau-fabric-skills#lineage")

# A declaration never sits deeper than two tabs in the TMDL this skill emits (``table`` at 0;
# ``column`` / ``measure`` / ``hierarchy`` / ``partition`` at 1; ``level`` / ``calculationItem``
# at 2), whereas a multi-line DAX or M body is indented THREE or more. Bounding the match by
# indent is what keeps an expression body line from ever being mistaken for a declaration.
_MAX_DECL_INDENT = 2
_DECL_KINDS = ("table", "column", "measure", "hierarchy", "level", "role", "expression",
               "partition", "calculationGroup", "calculationItem")
_DECL_RE = re.compile(r"^(\t*)(" + "|".join(_DECL_KINDS) + r")[ \t]+(\S.*)$")
_LINEAGE_RE = re.compile(r"^(\t*)lineageTag:[ \t]*\S.*$")
_PBI_ID_RE = re.compile(r"^(\t*)annotation PBI_Id = ([0-9a-fA-F]{32})[ \t]*$")
_RELATION_DECL_RE = re.compile(r"^relationship[ \t]+\S+[ \t]*$")
_RELATION_END_RE = re.compile(r"^\t(?:from|to)Column:[ \t]*(\S.*?)[ \t]*$")


def _lineage_uuid(identity, taken):
    """A stable UUIDv5 for an object identity path.

    Paths are unique by construction (TMDL forbids two sibling objects sharing a name), but a
    duplicate is disambiguated rather than trusted: emitting the same lineageTag twice produces a
    model Power BI refuses to open, which is a far worse failure than a suffixed identity."""
    candidate, n = identity, 1
    while candidate in taken:
        n += 1
        candidate = "{0}#{1}".format(identity, n)
    taken.add(candidate)
    return uuid.uuid5(LINEAGE_NAMESPACE, candidate)


def _stabilize_tmdl_text(text, taken):
    """Rewrite one TMDL part's identity GUIDs deterministically -> ``(text, rewritten_count)``."""
    lines = text.split("\n")
    stack = []          # ancestor declarations as (indent, "kind:name"), outermost first
    rel_header = [None]  # index of the pending ``relationship <guid>`` line
    rel_ends = []
    count = [0]

    def ancestors(indent):
        # The owner of a property at depth N is the declaration chain down to depth N-1.
        return [tok for depth, tok in stack if depth <= indent - 1]

    def close_relationship():
        if rel_header[0] is None:
            return
        # A relationship's identity is the pair of columns it joins, not its position in the file.
        identity = "relationship:" + "->".join(rel_ends) if rel_ends else "relationship:unbound"
        lines[rel_header[0]] = "relationship {0}".format(_lineage_uuid(identity, taken))
        rel_header[0] = None
        count[0] += 1

    for i, line in enumerate(lines):
        if _RELATION_DECL_RE.match(line):
            close_relationship()
            rel_header[0] = i
            del rel_ends[:]
            continue
        if rel_header[0] is not None:
            end = _RELATION_END_RE.match(line)
            if end:
                rel_ends.append(end.group(1))
            continue

        decl = _DECL_RE.match(line)
        if decl and len(decl.group(1)) <= _MAX_DECL_INDENT:
            indent = len(decl.group(1))
            name = _read_identifier(decl.group(3)) or ""
            while stack and stack[-1][0] >= indent:
                stack.pop()
            stack.append((indent, "{0}:{1}".format(decl.group(2), name)))
            continue

        tag = _LINEAGE_RE.match(line)
        if tag:
            indent = len(tag.group(1))
            identity = "/".join(ancestors(indent)) or "model"
            lines[i] = "\t" * indent + "lineageTag: {0}".format(_lineage_uuid(identity, taken))
            count[0] += 1
            continue

        pbi_id = _PBI_ID_RE.match(line)
        if pbi_id:
            indent = len(pbi_id.group(1))
            identity = ("/".join(ancestors(indent)) or "model") + "#PBI_Id"
            lines[i] = "\t" * indent + "annotation PBI_Id = {0}".format(
                _lineage_uuid(identity, taken).hex)
            count[0] += 1

    close_relationship()
    return "\n".join(lines), count[0]


def stabilize_lineage_tags(parts):
    """Re-derive every ``lineageTag`` in an assembled parts dict from its object identity path.

    Mutates ``parts`` in place (only ``.tmdl`` text parts are touched) and returns how many
    identity GUIDs were rewritten. Parts are visited in sorted order so the collision-suffix
    fallback -- and therefore the whole output -- is reproducible regardless of dict ordering."""
    taken = set()
    rewritten = 0
    for path in sorted(p for p, text in (parts or {}).items()
                       if isinstance(text, str) and p.endswith(".tmdl")):
        parts[path], n = _stabilize_tmdl_text(parts[path], taken)
        rewritten += n
    return rewritten



def generate_hierarchy_tmdl(name, levels):
    """Render one TMDL ``hierarchy`` block (a table child object).

    ``levels`` is an ordered list of ``(level_name, column_name)``; the emitted
    indentation matches the table-child style used by the column/measure generators.
    Returns an empty string when there are no levels (a hierarchy needs at least one).
    """
    if not levels:
        return ""
    out = [f"\thierarchy {q(name)}", f"\t\tlineageTag: {uuid.uuid4()}"]
    for level_name, column_name in levels:
        out.append("")
        out.append(f"\t\tlevel {q(level_name)}")
        out.append(f"\t\t\tlineageTag: {uuid.uuid4()}")
        out.append(f"\t\t\tcolumn: {q(column_name)}")
    return "\n" + "\n".join(out) + "\n"


def generate_role_tmdl(role):
    """Render one TMDL ``role`` block (a model-level object written to its own file).

    ``role`` is a descriptor from :func:`resolve_model_objects`: a ``name``, a list of
    ``(table, dax_filter)`` table permissions, and ``(name, value)`` annotations (the
    original Tableau formula and, for manual-review scaffolds, the review flag).
    """
    lines = [f"role {q(role['name'])}",
             "\tmodelPermission: read",
             f"\tlineageTag: {uuid.uuid4()}"]
    for table, expr in role.get("table_permissions") or []:
        lines.append("")
        lines.append(f"\ttablePermission {q(table)} = {expr}")
    for ann_name, ann_value in role.get("annotations") or []:
        lines.append("")
        lines.append(f"\tannotation {ann_name} = {' '.join(str(ann_value).split())}")
    return "\n".join(lines) + "\n"


def _inject_display_folders(table_tmdl, folders):
    """Add a ``displayFolder`` property to each matching column/measure declaration."""
    out = []
    for line in table_tmdl.split("\n"):
        out.append(line)
        name = _decl_name(line, "column")
        if name is None:
            name = _decl_name(line, "measure")
        if name is not None and name in folders:
            out.append(f"\t\tdisplayFolder: {_quote_text_value(folders[name])}")
    return "\n".join(out)


def _inject_hierarchies(table_tmdl, hierarchies):
    """Insert hierarchy blocks just before the table's first ``partition`` declaration."""
    used = set()
    for line in table_tmdl.splitlines():
        for kind in ("column", "hierarchy"):
            name = _decl_name(line, kind)
            if name is not None:
                used.add(name.casefold())
    blocks = []
    for h in hierarchies:
        if not h["levels"]:
            continue
        name = h["name"]
        final = name
        if final.casefold() in used:
            base = f"{name} Hierarchy"
            final, n = base, 2
            while final.casefold() in used:
                final, n = f"{base} {n}", n + 1
        used.add(final.casefold())
        rendered = generate_hierarchy_tmdl(final, h["levels"])
        if final != name:
            rendered += tmdl_annotation_value("TableauHierarchyName", name)
        blocks.append(rendered)
    block = "".join(blocks)
    if not block:
        return table_tmdl
    idx = table_tmdl.find("\tpartition ")
    if idx == -1:
        return table_tmdl + block
    line_start = table_tmdl.rfind("\n", 0, idx) + 1
    return table_tmdl[:line_start] + block + table_tmdl[line_start:]


def _inject_calc_columns(table_tmdl, calc_columns):
    """Splice pre-rendered calculated-column block(s) into an existing ``table`` TMDL string,
    just before its first ``partition`` declaration (where regular columns live). ``calc_columns``
    is a single rendered block or an iterable of them (see ``generate_calc_column_tmdl``).

    A TMDL ``table`` must never declare the same column NAME twice: Power BI refuses to merge two
    ``Column`` objects that both declare an ``expression`` ("TMDL objects cannot be merged because
    both declare the same property: expression"), so the model will not open. This guard therefore
    drops any column sub-block whose name is ALREADY declared on the table (case-insensitive) or was
    already spliced in this call -- keep-first. It makes the splice idempotent across BOTH injection
    paths (row-level ``dim_calcs`` and harvested Group/Bin calc columns) and within a single call,
    so a federated ``layered='true'`` twin or a base/calc name clash can never emit a duplicate.
    With no duplicate the split-and-rejoin reproduces the input byte-for-byte (additive)."""
    blocks = [calc_columns] if isinstance(calc_columns, str) else list(calc_columns)
    if not blocks:
        return table_tmdl
    existing = set()
    for line in table_tmdl.splitlines():
        nm = _decl_name(line, "column")
        if nm:
            existing.add(nm.casefold())
    kept = []
    for blk in blocks:
        if not blk:
            continue
        # A per-table block may concatenate several ``column`` sub-blocks (the dim_calcs path builds
        # ``by_table[t] = "" + generate_calc_column_tmdl(...)``); split on the top-level boundary so
        # each column is deduped independently. The lossless lookahead split rejoins byte-for-byte.
        for part in re.split(r"(?=\n\tcolumn )", blk):
            if not part:
                continue
            name = None
            for line in part.splitlines():
                nm = _decl_name(line, "column")
                if nm:
                    name = nm
                    break
            if name is not None:
                key = name.casefold()
                if key in existing:
                    continue
                existing.add(key)
            kept.append(part)
    block = "".join(kept)
    if not block:
        return table_tmdl
    idx = table_tmdl.find("\tpartition ")
    if idx == -1:
        return table_tmdl + block
    line_start = table_tmdl.rfind("\n", 0, idx) + 1
    return table_tmdl[:line_start] + block + table_tmdl[line_start:]


def enrich_table_tmdl(table_tmdl, *, display_folders=None, hierarchies=None, calc_columns=None):
    """Enrich an already-rendered ``table`` TMDL string with model objects.

    ``calc_columns`` is a rendered calc-column block (or iterable of them) to splice onto the
    table; ``display_folders`` is ``{member_name: folder}`` for columns/measures in this table;
    ``hierarchies`` is a list of ``{"name", "levels": [(level_name, column)]}``. All are
    optional -- with none supplied the string is returned unchanged, so callers can enrich
    unconditionally without altering un-enriched output. Calc columns are injected first so a
    display folder may also land on a calc column.
    """
    if calc_columns:
        table_tmdl = _inject_calc_columns(table_tmdl, calc_columns)
    if display_folders:
        table_tmdl = _inject_display_folders(table_tmdl, display_folders)
    if hierarchies:
        table_tmdl = _inject_hierarchies(table_tmdl, hierarchies)
    return table_tmdl
