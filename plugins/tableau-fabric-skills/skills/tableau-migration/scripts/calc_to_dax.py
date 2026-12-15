"""Deterministic Tableau calculated-field -> DAX measure translator (no LLM).

Originated in the Tableau-Fabric-AI-Bridge project as an
aggregation+arithmetic-only safe subset, then extended in-place into a typed
recursive-descent parser that also covers conditional and null-handling logic.

Translates a SAFE subset of Tableau calculated fields into working DAX measures:
  * aggregations over a single bare field: SUM, AVG, MIN, MAX, COUNT, COUNTD, MEDIAN,
    STDEV/STDEVP (-> STDEV.S/STDEV.P), VAR/VARP (-> VAR.S/VAR.P), PERCENTILE([f], n)
    (-> PERCENTILE.INC)
  * arithmetic between those terms / numeric literals: + - * /, parentheses, unary minus
  * conditional logic: IF/THEN/ELSEIF/ELSE/END and IIF(cond, a, b)
  * CASE/WHEN -> SWITCH: searched form CASE WHEN c THEN r ... [ELSE z] END ->
    SWITCH(TRUE(), c, r, ..., z) and simple form CASE e WHEN v THEN r ... [ELSE z] END ->
    SWITCH(e, v, r, ..., z); measure-context-safe only (the comparand, values, and a single
    consistent result type must be aggregations or literals)
  * scalar math over NUMERIC (aggregated) operands: ABS, ROUND (1-arg -> ROUND(x, 0)),
    CEILING(x) -> CEILING(x, 1), FLOOR(x) -> FLOOR(x, 1), POWER, SQRT, SQUARE(x) ->
    POWER(x, 2), SIGN, EXP, LOG (base-10, or 2-arg LOG(x, base)), LN, DIV(a, b) ->
    QUOTIENT(a, b), PI(), the trig family SIN/COS/TAN/ASIN/ACOS/ATAN/COT, and
    DEGREES/RADIANS (radian<->degree conversion)
  * comparison operators: = == <> != > >= < <=  (== -> = ; != -> <>). Booleans are equatable
    (= / <>) but not ordered (< > <= >=).
  * boolean literals: true / false -> TRUE() / FALSE()
  * set membership: x IN (a, b, ...) -> numeric/date x IN { a, b, ... }; text uses a
    case-sensitive EXACT chain (EXACT(x, a) || EXACT(x, b) ...); one consistent element type
  * boolean logic: AND -> && , OR -> || , NOT(x)
  * null handling: ZN(x) -> COALESCE(x, 0) ; IFNULL(a, b) -> COALESCE(a, b) ;
    ISNULL(x) -> ISBLANK(x)
  * string literals "..." / '...'
  * FIXED / INCLUDE level-of-detail expressions wrapped in an outer aggregation:
    AGG({FIXED d1,d2,...: inner}) -> AGG_X(SUMMARIZE('T', 'T'[d1], ...), CALCULATE(inner))
    with SUM->SUMX, AVG->AVERAGEX, MIN->MINX, MAX->MAXX, MEDIAN->MEDIANX, COUNT->COUNTAX. An
    INCLUDE re-aggregation emits the same context-respecting SUMMARIZE form: it ADDS its
    dimensions to the live view grain and rolls up, which is exactly a SUMMARIZE over the current
    context folded with a context-transition inner. Nested FIXED LODs translate only when each
    inner FIXED's dimension set is a SUPERSET of the enclosing FIXED's dimensions (otherwise the
    context-transition emit could silently compute the wrong number, so it falls back).
  * Bare EXCLUDE level-of-detail expressions -- {EXCLUDE d1,...: AGG(...)} -- which DROP the listed
    dimensions from the CURRENT view grain: emitted as CALCULATE(inner, REMOVEFILTERS('T'[d1], ...)),
    view-adaptive and in the same per-mark fidelity class as a bare FIXED value.
  * Table-scoped LODs with no dimensions -- {AGG(...)}, equivalently {FIXED : AGG(...)} -- which
    evaluate the inner aggregate across the ENTIRE source table (whatever the aggregate is: MAX,
    MIN, AVG, SUM, ...), ignoring filter/row context. Emitted as CALCULATE(inner, ALL('T')).
    A bare INCLUDE (no outer aggregation), a re-aggregated EXCLUDE, any INCLUDE/EXCLUDE nested in
    another LOD (or any LOD nested inside an INCLUDE/EXCLUDE), COUNTD over an LOD, re-aggregating a
    table-scoped LOD, and a dimensioned bare FIXED not wrapped in an outer aggregation all fall back.

MEASURE-CONTEXT INVARIANT: the default entry point (translate_tableau_calc_to_dax) emits a
DAX *measure*, so every leaf operand must be an aggregation or a literal. A bare row-level field
(e.g. ``[Sales]`` outside an aggregation) is invalid in a measure and deterministically FALLS
BACK. The parser also tracks a static data type per node (number / text / date / bool) and falls
back on any type mismatch (e.g. an IF whose branches return different types, an arithmetic op on
a non-numeric term, or a comparison between incomparable types) so it never emits DAX that would
error or silently coerce.

ROW-LEVEL (CALCULATED-COLUMN) COMPANION: translate_tableau_calc_to_column_dax shares the same
public shape but parses in row context (mode="column"): a bare ``[field]`` resolves to
``'Table'[Col]`` and the row-level string / date / numeric-cast functions become available
(LEN/LEFT/RIGHT/MID/UPPER/LOWER/REPLACE/CONTAINS/STARTSWITH/ENDSWITH/FIND; YEAR/MONTH/DAY/TODAY/
NOW/DATEPART/DATEADD/DATEDIFF/DATETRUNC/DATE/MAKEDATE; INT/FLOAT; string ``+`` -> null-preserving
concatenation; and date arithmetic -- ``[date] +/- N`` shifts by N days, ``[date] - [date]`` yields
the day difference, since DAX stores dates as day-serial numbers). A bare ``{FIXED d1,...: AGG(...)}``
or table-scoped ``{AGG(...)}`` also translates here: the level-of-detail value is row-invariant within
its declared grain, so it emits the same CALCULATE(inner, ALLEXCEPT/ALL('T')) scalar as measure mode
(a calculated column carries no viz filter context, so this is exactly Tableau FIXED). Non-LOD
aggregations, PERCENTILE, and a TOP-LEVEL re-aggregation of an LOD (``SUM({FIXED ...})``) are viz-grain
aggregates -- invalid in a column, so they fall back. Mappings whose
DAX equivalent is NOT faithful are deliberately left to fall back: TRIM/LTRIM/RTRIM (DAX TRIM also
collapses internal whitespace), SPLIT (no general DAX form), STR and DATE(text) (culture-sensitive
formatting/parsing), and the start-of-week-dependent DATEPART('week'/'weekday')/DATEDIFF('week').

Anything outside this subset (the unsupported LOD forms noted above, table calcs WINDOW_/RUNNING_/RANK/LOOKUP/
INDEX/TOTAL, scalar date/string/regex functions, row-level operands inside a scalar math
function or CASE, nested arithmetic inside an aggregation, 4-arg IIF, references to other
calcs, unresolved or ambiguous fields, cross-table terms) deterministically FALLS BACK by
returning ``None`` so the caller keeps an inert ``= 0`` stub.
A qualified bracket reference ``[A].[B]`` (Tableau parameter ``[Parameters].[X]``, a
datasource-qualified field, or a data-blend ``[federated.<hash>].[field]`` token) is tokenized
as a single reference and falls back with a SPECIFIC reason ("parameter reference ...
(unmodeled)" or "qualified reference ... (unmodeled)") rather than choking on the dot, so the
orchestrator can model parameters / cross-source fields later and revisit.
The original Tableau formula is preserved as a ``TableauFormula`` annotation by the renderer
either way.

Table calculations are translated by a SEPARATE seam, translate_tableau_table_calc_to_dax, because
their result depends on the worksheet's Compute-Using / addressing / sort, which lives in the
workbook (``.twb``), not the datasource (``.tds``) this module parses. That entry point therefore
takes the partition/order spec explicitly and emits the modern-DAX window-function pattern
(INDEX -> ROWNUMBER; RUNNING_*/WINDOW_* -> WINDOW; LOOKUP -> OFFSET); the orchestrator/viz layer
supplies the real addressing once worksheets are parsed. FIXED LODs, by contrast, are
datasource-level semantics and are translated inline by the measure path above.

Known semantic notes:
  * Emitted comparison/arithmetic operators follow DAX's BLANK coercion (an empty aggregation
    behaves as 0/"" in an operator), which differs from Tableau's three-valued NULL logic in the
    edge case of a fully-empty aggregation.
  * A FIXED LOD's SUMMARIZE/CALCULATE form respects ALL current Power BI filter context, whereas
    Tableau FIXED ignores view dimension filters (it respects only context filters). The two
    agree at a measure total and under context filters, but can diverge under a viz dimension
    filter. This matches the universal Tableau->DAX FIXED mapping.
These translated measures are flagged (TranslatedBy) and are exactly what the live
value-reconciliation step verifies.

Prior art: the breadth of Tableau->DAX construct mappings was informed by surveying the
MIT-licensed ``cyphou/Tableau-To-PowerBI`` project. No third-party code is vendored here; only
the (non-copyrightable) language-to-language equivalences were used. This module is an
independent recursive-descent implementation. See THIRD_PARTY_NOTICES.md.
"""
from __future__ import annotations

import re

_AGG_MAP = {
    "SUM": "SUM", "AVG": "AVERAGE", "MIN": "MIN", "MAX": "MAX",
    "MEDIAN": "MEDIAN", "COUNT": "COUNTA", "COUNTD": "DISTINCTCOUNTNOBLANK",
    "STDEV": "STDEV.S", "STDEVP": "STDEV.P", "VAR": "VAR.S", "VARP": "VAR.P",
}
# COUNT  -> COUNTA               (Tableau COUNT = non-null of ANY type; DAX COUNT errors on text)
# COUNTD -> DISTINCTCOUNTNOBLANK (plain DISTINCTCOUNT counts BLANK -> off-by-one vs Tableau)
# STDEV/VAR  -> STDEV.S/VAR.S    (Tableau STDEV/VAR are the SAMPLE statistics)
# STDEVP/VARP-> STDEV.P/VAR.P    (the POPULATION statistics)

# Aggregations that require a NUMERIC column (emit DAX that errors on text/date otherwise).
_NUMERIC_ONLY_AGGS = {"SUM", "AVG", "MEDIAN", "STDEV", "STDEVP", "VAR", "VARP"}

# A Tableau parameter is a single scalar. Wrapping it in a value-preserving aggregate --
# MIN/MAX/AVG/MEDIAN/SUM([Parameters].[P]) -- is a Tableau formality (a bare scalar can't sit in a
# measure/aggregate context, so authors wrap it), and over a singleton each of these returns that
# scalar value. Such a wrapper therefore collapses to the SAME scalar SELECTEDVALUE param measure
# the bare position emits. COUNT/COUNTD (count of one = 1) and STDEV/VAR (spread of one = 0/blank)
# are deliberately EXCLUDED -- they do NOT return the parameter's value, so they stay honest stubs.
_PARAM_SCALAR_COLLAPSE_AGGS = {"SUM", "AVG", "MIN", "MAX", "MEDIAN"}

# CORR / COVAR / COVARP are two-argument statistical aggregates with no native DAX function; they
# are synthesized from the standard SUMX covariance/correlation identities (see _corr_covar).
_CORR_COVAR_FNS = {"CORR", "COVAR", "COVARP"}

# -- Object-model row identity (implicit row count) ---------------------------
# A COUNT/COUNTD over Tableau's internal row identity
# ``[__tableau_internal_object_id__].[<relation>_<hex32>]`` means "count the rows of <relation>"
# (COUNT(*)); the faithful DAX target is ``COUNTROWS('<table>')`` -- the object id names no real
# model column, so a column aggregate would dangle. The marker name and the trailing 32-hex
# relation suffix are unprotectable Tableau<->Power BI interoperability facts (verified against our
# own corpus XML); the recognizer/emitter here are authored independently against this parser's IR.
_INTERNAL_OBJECT_ID = "__tableau_internal_object_id__"
_OID_HASH_RE = re.compile(r"_[0-9A-Fa-f]{32}$")
_OID_COUNT_AGGS = {"COUNT", "COUNTD"}


def _is_object_id_ref(parts):
    return any(_INTERNAL_OBJECT_ID in (p or "") for p in (parts or ()))


def _oid_relation_tail(parts):
    # The table-encoding relation is the qualifier part that is NOT the object-id marker (the
    # marker may lead or trail); fall back to the last part.
    for p in (parts or ()):
        if _INTERNAL_OBJECT_ID not in (p or ""):
            return p or ""
    return (parts[-1] if parts else "") or ""

# -- Stock row-count field [Number of Records] --------------------------------
# Tableau adds a synthetic 1-per-row field named "Number of Records" to every datasource (renamed
# to the per-table auto-field "Count of <Table>" in 2020.2+). It maps to no real model column, so
# an aggregate of it (SUM/COUNT) is the table's row count -> COUNTROWS('<table>') and a bare
# row-level reference is the constant 1. Matched narrowly to the reserved legacy caption -- the
# modern per-table count already arrives via the object-id COUNT path above, and a broader match
# would collide with a user calc named "Count of <x>". The name is an unprotectable Tableau fact;
# the emit is gated on the caption NOT resolving to a real column (a genuine same-named column
# always wins) and on the counted table being unambiguous, so it is fail-safe by construction.
_ROW_COUNT_AGGS = {"SUM", "COUNT"}


def _is_number_of_records(caption):
    return (caption or "").strip().casefold() == "number of records"

# Outer aggregation -> DAX iterator used to RE-AGGREGATE a FIXED LOD over its own grain:
# SUMMARIZE materializes the LOD grain, CALCULATE re-enters row context for the inner measure.
# COUNT -> COUNTAX (counts non-blank scalars of any type, parity with Tableau COUNT). COUNTD is
# intentionally absent so a distinct re-aggregation of an LOD falls back rather than mis-emit.
_AGG_X = {
    "SUM": "SUMX", "AVG": "AVERAGEX", "MIN": "MINX", "MAX": "MAXX",
    "MEDIAN": "MEDIANX", "COUNT": "COUNTAX",
}
_NUMERIC_TYPES = {"int64", "double", "decimal"}

# Cross-table COUNTD(IF ...) multi-hop TREATAS bounds (see _unique_countd_path). A unique simple
# path longer than _COUNTD_MAX_HOPS edges is left a stub (a deep chain is faithful in theory but
# fragile/unreadable in practice); the DFS bails to a stub after _COUNTD_MAX_EXPLORE node
# expansions so a pathologically dense graph fails closed rather than hanging. Real datasource
# relationship graphs are tiny and sparse, so neither bound triggers in practice.
_COUNTD_MAX_HOPS = 4
_COUNTD_MAX_EXPLORE = 20000

# Scalar math functions that wrap a NUMERIC (aggregated) operand and stay valid in a measure
# (they compose with the existing arithmetic). Operand(s) must be numeric or the whole calc
# falls back. Most Tableau math names map identically to DAX, so we re-emit the (uppercased)
# name; the handful that don't are listed explicitly below.
#   _MATH_1     : single numeric operand -> FN(x). Includes the trig family; LN is natural log.
#   _MATH_1_SIG : single numeric operand -> FN(x, <significance>). Tableau CEILING/FLOOR take
#                 one argument (round to the nearest integer); DAX requires a significance step.
#   _MATH_2     : two numeric operands -> DAXNAME(a, b). Tableau DIV (integer division) maps to
#                 DAX QUOTIENT; POWER and MOD are identical.
# Functions with their own arity/shape are handled directly in _scalar_fn: ROUND (1-or-2 arg),
# LOG (1-arg base-10 or 2-arg LOG(x, base)), SQUARE(x) -> POWER(x, 2), and PI() (nullary).
_MATH_1 = {
    "ABS", "SQRT", "SIGN", "EXP", "LN",
    "SIN", "COS", "TAN", "ASIN", "ACOS", "ATAN", "COT",
    "DEGREES", "RADIANS",
}
_MATH_1_SIG = {"CEILING": "1", "FLOOR": "1"}
_MATH_2 = {"POWER": "POWER", "DIV": "QUOTIENT", "MOD": "MOD"}
_SCALAR_MATH = _MATH_1 | set(_MATH_1_SIG) | set(_MATH_2) | {"ROUND", "LOG", "LOG2", "SQUARE", "PI", "ATAN2"}

# ---------------------------------------------------------------------------
# Row-level (calculated-COLUMN) context. The functions below are NOT valid in a
# measure: they operate on a bare row-level field, so they are reachable only via
# translate_tableau_calc_to_column_dax (mode="column"), where a [field] token
# resolves to 'Table'[Col] instead of falling back. Mappings are built from the
# Tableau function reference and the DAX function reference; anything whose DAX
# equivalent is not faithful (collapses internal spaces, is culture-sensitive, or
# depends on a workbook start-of-week setting) is deliberately left to fall back.
# ---------------------------------------------------------------------------
# Map a TMDL/storage data type to this parser's static dtype.
_DTYPE_BY_TMDL = {
    "string": "text",
    "int64": "number", "double": "number", "decimal": "number",
    "dateTime": "date", "date": "date",
    "boolean": "bool",
}
# Sentinel home-table for a ROW-INVARIANT foundation calc (zero physical tables -- TODAY()/NOW()/
# literals) whose already-rendered DAX body should be INLINED into a dependent's row context instead
# of resolved to a 'Table'[Column] reference. Stored as the first slot of a column_refs entry
# ``(_INLINE_REF_SENTINEL, <rendered_dax>, <tmdl_type>)`` by assemble_model._build_column_refs; the
# NUL byte can never be a real table display name, so the marker is collision-proof. Intercepted in
# _row_field (below) before the normal (table, col, type) unpack.
_INLINE_REF_SENTINEL = "\x00__inline_row_invariant__"
_STRING_FNS = {
    "LEN", "UPPER", "LOWER", "LEFT", "RIGHT", "MID",
    "REPLACE", "CONTAINS", "STARTSWITH", "ENDSWITH", "FIND",
    "SPACE", "PROPER", "ASCII", "CHAR", "SPLIT",
}
_DATE_FNS = {
    "YEAR", "MONTH", "DAY", "TODAY", "NOW", "QUARTER", "WEEK",
    "DATEPART", "DATEADD", "DATEDIFF", "DATETRUNC", "DATE", "MAKEDATE",
    "ISOWEEK", "ISOWEEKDAY", "ISOYEAR", "DATENAME", "DATETIME", "DATEPARSE",
}
_DATEPARSE_FIXED_FORMATS = {
    # Deterministic fixed-width format -> 1-based (year_pos, month_pos, day_pos) for MID().
    "yyyymmdd": (1, 5, 7),
    "yyyy-mm-dd": (1, 6, 9),
    "yyyy/mm/dd": (1, 6, 9),
    "yyyy.mm.dd": (1, 6, 9),
    "mm/dd/yyyy": (7, 1, 4),
    "mm-dd-yyyy": (7, 1, 4),
    "dd/mm/yyyy": (7, 4, 1),
    "dd-mm-yyyy": (7, 4, 1),
    "dd.mm.yyyy": (7, 4, 1),
}
_CAST_FNS = {"INT", "FLOAT", "STR"}
# Scalar ROW-LEVEL functions (string / date / numeric-cast). Available in BOTH measure and column
# mode: in a measure the argument must itself be measure-valid (an aggregate, an LOD result, a
# constant, or a parameter) -- a bare row-level [field] argument still raises via the row-field
# guard, so a genuine row-level use in a measure correctly falls back. This lets scalar-date/-string
# MEASURES translate, e.g. DATEADD('day', 7, MAX([Order Date])), YEAR(MAX([Order Date])), TODAY().
_ROW_LEVEL_FNS = _STRING_FNS | _DATE_FNS | _CAST_FNS
# DATEPART(part, d) -> scalar DAX extractor. 'week'/'weekday' omitted on purpose:
# their result depends on the workbook's start-of-week, so they fall back.
_DATEPART_FN = {
    "year": "YEAR", "month": "MONTH", "day": "DAY",
    "hour": "HOUR", "minute": "MINUTE", "second": "SECOND", "quarter": "QUARTER",
}
# DATEDIFF('part', d1, d2) -> DAX DATEDIFF(d1, d2, UNIT). 'week' omitted (start-of-week).
_DATEDIFF_UNITS = {
    "day": "DAY", "month": "MONTH", "year": "YEAR", "quarter": "QUARTER",
    "hour": "HOUR", "minute": "MINUTE", "second": "SECOND",
}
# DATENAME('part', d) -> the part rendered as TEXT via DAX FORMAT. Only parts whose *name* is
# independent of the workbook start-of-week are mapped: a month/weekday NAME (and the 4-digit year)
# is culture-dependent but NOT start-of-week-dependent, unlike the numeric DATEPART('week'/'weekday')
# that is deliberately excluded above. 'quarter'/'day'/time parts (ambiguous single-char FORMAT
# tokens) and an explicit start_of_week argument fall back to the Tier-1 handoff.
_DATENAME_FORMAT = {"year": "yyyy", "month": "mmmm", "weekday": "dddd"}

# ---------------------------------------------------------------------------
# Table calculations (translate_tableau_table_calc_to_dax). These depend on the
# worksheet's addressing (Compute-Using partition + sort), which lives in the .twb,
# NOT the .tds. So this is a SEAM: the caller passes the partition/order spec
# explicitly and we emit the modern-DAX window-function pattern. Each window/offset
# function omits its <relation> argument, which per the DAX spec defaults to
# ALLSELECTED() of the ORDERBY()/PARTITIONBY() columns -- the standard measure form.
# A RUNNING_/WINDOW_ aggregate is re-evaluated per addressed row via CALCULATE (context
# transition) and folded with the matching iterator, mirroring the FIXED-LOD pattern.
# ---------------------------------------------------------------------------
_TABLECALC_X = {            # RUNNING_*: partition start -> current row
    "RUNNING_SUM": "SUMX", "RUNNING_AVG": "AVERAGEX",
    "RUNNING_MIN": "MINX", "RUNNING_MAX": "MAXX",
}
_TABLECALC_WINDOW_X = {     # WINDOW_*: entire partition (first -> last row)
    "WINDOW_SUM": "SUMX", "WINDOW_AVG": "AVERAGEX",
    "WINDOW_MIN": "MINX", "WINDOW_MAX": "MAXX",
}
# COUNT iterates non-blank marks: RUNNING_COUNT over the partition-start->current frame,
# WINDOW_COUNT over the whole partition. COUNTX accepts any inner type (it counts rows).
_TABLECALC_COUNT_X = {
    "RUNNING_COUNT": "1, ABS, 0, REL",
    "WINDOW_COUNT": "1, ABS, -1, ABS",
}
# WINDOW_* statistical aggregates over the WHOLE partition. Each maps to the matching DAX
# row-iterator stat function; all require a numeric inner. STDEV/VAR are the SAMPLE estimators
# (Tableau's default, ddof=1 -> DAX *.S); the population forms map to *.P. Verified faithful to
# ~1e-15 against an independent pandas ground truth on the live engine (Phase 3 boundary map).
_TABLECALC_STAT_X = {
    "WINDOW_MEDIAN": "MEDIANX",
    "WINDOW_STDEV": "STDEVX.S", "WINDOW_STDEVP": "STDEVX.P",
    "WINDOW_VAR": "VARX.S", "WINDOW_VARP": "VARX.P",
}
# No-argument positional table calcs (value derived purely from the addressing): INDEX is the
# 1-based row position; SIZE the partition row count; FIRST/LAST the signed offset to the
# partition's first/last row (FIRST() == 0 on the first row, LAST() == 0 on the last).
_TABLECALC_POSITION = {"INDEX", "SIZE", "FIRST", "LAST"}
# RANK family: rank each mark's measure value WITHIN its partition. RANK is competition ranking
# (ties share a rank, the next rank skips: 1,2,2,4) -> RANKX(..., Skip); RANK_DENSE is dense
# ranking (no gap after ties: 1,2,2,3) -> RANKX(..., Dense). Default direction is DESC (highest
# value -> rank 1); an optional 'asc'/'desc' second argument overrides it. Unlike the WINDOW/
# RUNNING family the rank value is independent of the addressing SORT, so RANK consumes the raw
# partition/addressing COLUMNS (to enumerate marks + restrict to the current partition) rather
# than the ORDERBY/PARTITIONBY window spec. Both tie modes + directions were oracle-certified
# faithful (0 mismatches) against an independent pandas ranking on the live engine.
_TABLECALC_RANK = {"RANK", "RANK_DENSE"}
# RANK_MODIFIED / RANK_PERCENTILE: modified-competition ranking (ties share the HIGHEST ordinal --
# Tableau ranks the set (6,9,9,14) as (4,3,3,1) descending) and its percentile normalisation
# (rank - 1) / (N - 1). DAX RANKX has no modified mode, so these emit a count of the marks on the
# "better-or-equal" side of the current mark over the SAME oracle-certified relation RANK uses
# (faithful by construction from Tableau's documented definitions). RANK_UNIQUE is deliberately
# EXCLUDED: it breaks ties by Tableau's internal addressing/row order ((6,9,9,14) -> (4,2,3,1)),
# which has no faithful DAX equivalent, so it stays fail-closed.
_TABLECALC_MODRANK = {"RANK_MODIFIED", "RANK_PERCENTILE"}
# TOTAL re-aggregates the inner expression across the whole partition (Tableau's "compute total"):
# CALCULATE(<inner>, <partition relation>) -- the standard percent-of-total denominator pattern.
_TABLECALC_RANKLIKE = _TABLECALC_RANK | _TABLECALC_MODRANK | {"TOTAL"}
_TABLE_CALCS = (
    _TABLECALC_POSITION | _TABLECALC_RANKLIKE | {"LOOKUP", "WINDOW_PERCENTILE"}
    | set(_TABLECALC_X) | set(_TABLECALC_WINDOW_X)
    | set(_TABLECALC_COUNT_X) | set(_TABLECALC_STAT_X)
)


class _CalcError(Exception):
    """Raised on any construct outside the supported subset -> caller falls back."""


def _dax_table(name):
    # DAX table reference: single-quoted, embedded single quotes doubled.
    return "'" + name.replace("'", "''") + "'"


def _dax_col(name):
    # DAX column reference: [bracketed], embedded ] doubled.
    return "[" + name.replace("]", "]]") + "]"


def _norm_number(tok):
    # .5 -> 0.5 ; 1. -> 1.0 (DAX dislikes a bare leading/trailing dot)
    if tok.startswith("."):
        tok = "0" + tok
    if tok.endswith("."):
        tok = tok + "0"
    return tok


_NUM_RE = re.compile(r"\d+\.?\d*|\.\d+")
_ID_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# Comparison operators, longest first so '<=' wins over '<'. '==' and '!=' are
# normalized to their DAX spellings ('=' and '<>').
_CMP_2 = {"<=": "<=", ">=": ">=", "<>": "<>", "==": "=", "!=": "<>"}
_CMP_1 = {"<": "<", ">": ">", "=": "="}

# Date-literal parsing. Tableau writes a literal date/datetime as ``#...#``. Only the two
# *unambiguous* spellings Tableau documents are accepted here: ISO ``#YYYY-MM-DD#`` (optionally
# with ``HH:MM[:SS]``) and the long English form ``#August 22, 2005#``. Locale-ambiguous forms
# such as ``#01-02-2000#`` (MM-DD vs DD-MM depends on the workbook's locale) are deliberately
# NOT parsed -- guessing an order could silently emit the wrong day, so they fail closed to a
# stub instead. Faithfulness over coverage.
_DATELIT_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8,
    "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}
_DATELIT_ISO = re.compile(
    r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?$"
)
_DATELIT_LONG = re.compile(r"^([A-Za-z]+)\.?\s+(\d{1,2}),?\s+(\d{4})$")


def _date_literal_to_dax(text):
    """Convert the inside of a Tableau ``#...#`` date literal to faithful DAX, or None.

    Returns ``DATE(y, m, d)`` for a pure date, ``(DATE(y, m, d) + TIME(h, mi, s))`` for a
    datetime, or ``None`` when *text* is not one of the two unambiguous forms Tableau documents
    (ISO or long English). The caller stubs on ``None`` rather than guessing an ambiguous
    day/month order.
    """
    hh = mm = ss = None
    m = _DATELIT_ISO.match(text)
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if m.group(4) is not None:
            hh, mm, ss = int(m.group(4)), int(m.group(5)), int(m.group(6) or 0)
    else:
        m = _DATELIT_LONG.match(text)
        if not m:
            return None
        month = _DATELIT_MONTHS.get(m.group(1).lower())
        if month is None:
            return None
        day, year = int(m.group(2)), int(m.group(3))
    if not (1 <= month <= 12 and 1 <= day <= 31 and 1 <= year <= 9999):
        return None
    date_dax = f"DATE({year}, {month}, {day})"
    if hh is None:
        return date_dax
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
        return None
    return f"({date_dax} + TIME({hh}, {mm}, {ss}))"


def _dax_string(value):
    # DAX string literal: double-quoted, embedded double quotes doubled.
    return '"' + value.replace('"', '""') + '"'


def _tokenize(formula):
    s = formula or ""
    i, n = 0, len(s)
    toks = []
    while i < n:
        c = s[i]
        if c in " \t\r\n":
            i += 1
            continue
        if c == "[":
            j = s.find("]", i + 1)
            if j == -1:
                raise _CalcError("unterminated field reference")
            parts = [s[i + 1:j]]
            i = j + 1
            # Qualified references: [A].[B] (and longer chains). Tableau uses this shape for
            # parameters ([Parameters].[X]), datasource-qualified fields, and blend fields
            # ([federated.<hash>].[field]). Fold the whole dotted chain into ONE token so the
            # '.' never trips the scanner; the parser decides how to handle it.
            while i + 1 < n and s[i] == "." and s[i + 1] == "[":
                k = s.find("]", i + 2)
                if k == -1:
                    raise _CalcError("unterminated field reference")
                parts.append(s[i + 2:k])
                i = k + 1
            if len(parts) == 1:
                toks.append(("field", parts[0]))
            else:
                toks.append(("qfield", parts))
            continue
        if c == '"' or c == "'":
            j = s.find(c, i + 1)
            if j == -1:
                raise _CalcError("unterminated string literal")
            inner = s[i + 1:j]
            if "\\" in inner:
                # Backslash escapes are ambiguous to map safely -> fall back.
                raise _CalcError("string literal with escape not supported")
            toks.append(("str", inner))
            i = j + 1
            continue
        if c == "#":
            # Tableau date/datetime literal: #August 22, 2005#, #2020-01-01#, #2004-04-15 10:30:00#
            # (functions_operators.htm "Date Literals"). Placed AFTER the string branch so a '#'
            # inside a quoted string stays literal text.
            j = s.find("#", i + 1)
            if j == -1:
                raise _CalcError("unterminated date literal")
            toks.append(("datelit", s[i + 1:j].strip()))
            i = j + 1
            continue
        # Comments (Tableau): '//' to end of line, '/* ... */' block (may span newlines). They are
        # documentation only and never affect the result, so they are stripped (emit no tokens).
        # Placed AFTER the string-literal branch so a // or /* inside a quoted string is preserved,
        # and BEFORE the operator scan so '/' is not first tokenized as division.
        if c == "/" and i + 1 < n and s[i + 1] == "/":
            j = i + 2
            while j < n and s[j] not in "\r\n":
                j += 1
            i = j
            continue
        if c == "/" and i + 1 < n and s[i + 1] == "*":
            j = s.find("*/", i + 2)
            if j == -1:
                raise _CalcError("unterminated block comment")
            i = j + 2
            continue
        two = s[i:i + 2]
        if two in _CMP_2:
            toks.append(("cmp", _CMP_2[two]))
            i += 2
            continue
        if c in _CMP_1:
            toks.append(("cmp", _CMP_1[c]))
            i += 1
            continue
        if c in "+-*/(),{}:%^":
            toks.append(("op", c))
            i += 1
            continue
        m = _NUM_RE.match(s, i)
        if m and (c.isdigit() or c == "."):
            toks.append(("num", m.group(0)))
            i = m.end()
            continue
        m = _ID_RE.match(s, i)
        if m:
            toks.append(("id", m.group(0)))
            i = m.end()
            continue
        raise _CalcError(f"unsupported character {c!r}")
    return toks


# Recursive-descent parser. Each production returns a (text, dtype) node where dtype
# is one of: "number", "text", "date", "bool". Precedence (low -> high):
#   expr   := if | or
#   if     := IF or THEN expr (ELSEIF or THEN expr)* [ELSE expr] END
#   or     := and (OR and)*            ; and := not (AND not)*
#   not    := NOT not | cmp
#   cmp    := add (CMP add)?           ; add := mul (('+'|'-') mul)*
#   mul    := power (('*'|'/'|'%') power)*   ; power := unary ('^' power)?   ('%'->MOD, '^'->POWER)
#   unary  := '-' unary | primary
#   primary:= agg | number | string | IIF(...) | ZN(...) | IFNULL(...) | ISNULL(...) | '(' expr ')'
#   agg    := AGGFUNC '(' ( '[' fieldref ']' | '{' FIXED-lod '}' | rowexpr ) ')'
# A bare [field] is legal only inside an aggregate -- either directly, or within an
# aggregate's row-level expression argument (parsed in column context and folded with the
# matching X-iterator, e.g. SUM(IF c THEN v END) -> SUMX('T', IF(c, v))). A row-level field
# at measure top level is therefore a parse error (-> fallback).
class _Parser:
    def __init__(self, toks, resolver, tables_used, mode="measure", param_resolver=None,
                 measure_refs=None, known_tables=None, inline_calcs=None, related_tables=None,
                 conformed_hubs=None, related_wrap=None, related_m2o=None, tablecalc=None,
                 nullable_measures=(), scalar_measure_refs=None, null_safe_comparisons=False,
                 nullable_columns=(), filter_graph=None, measure_tables=None, column_ref_keys=None,
                 inline_measure_calcs=None, relationships=None):
        self.toks = toks
        self.pos = 0
        self.resolver = resolver
        self.column_ref_keys = set(column_ref_keys) if column_ref_keys else set()
        self.related_m2o = set(related_m2o) if related_m2o else set()
        self.relationships = list(relationships) if relationships else []
        self.inline_measure_calcs = (
            {(k or "").strip().lower(): v for k, v in inline_measure_calcs.items()}
            if inline_measure_calcs else {}
        )
        self.tables_used = tables_used
        self.cols_used = set()
        self.measure_ref_tables = set()
        self.non_idempotent_agg = False
        self.mode = mode          # "measure" (default) or "column" (row-level)
        self.null_safe_comparisons = bool(null_safe_comparisons)
        self.nullable_columns = {
            (str(t).strip().lower(), str(c).strip().lower())
            for t, c in (nullable_columns or ())
        }
        # tablecalc: when set (ONLY by translate_tableau_table_calc_to_dax), a table-calculation
        # head is a legal PRIMARY anywhere an expression is legal, so a composite such as
        # ``WINDOW_AVG(SUM([Sales])) + WINDOW_STDEV(SUM([Sales])) * [Param]`` or ``INDEX()/SIZE()``
        # translates instead of falling back. Every head in one formula shares the SAME addressing
        # (it comes from the one worksheet usage), which is what makes composing them well-defined.
        # None (the default) keeps the measure/column paths byte-identical: a table calc there is
        # still an "unsupported function", because those paths have no addressing to compile against.
        #   {"spec": "ORDERBY(..)[, PARTITIONBY(..)]" | None,   # window-function heads
        #    "all_refs": [...], "part_refs": [...]}             # RANK*/TOTAL heads
        self.tablecalc = tablecalc
        self.tablecalc_heads = 0  # how many heads were consumed -> "is this really a table calc?"
        self._tc_inner_type = "number"  # dtype of the last table-calc head's inner expression
        self.param_resolver = param_resolver
        # measure_refs: {normalized-key -> (measure_name, dtype)} for cross-calc references.
        # A bare ``[X]`` in a MEASURE that names another already-translated measure becomes a
        # DAX measure reference ``[X]`` of the referenced measure's real dtype (so downstream
        # type checks stay fail-closed). Empty -> the prior "bare field not valid" fallback.
        self.measure_refs = measure_refs or {}
        # scalar_measure_refs: subset of measure_refs whose Tableau source is a pure scalar
        # parameter wrapper (e.g. ``Service Goal = [Parameters].[Parameter 1]``). Tableau requires
        # authors to wrap such a calc in MIN/MAX/AVG/SUM inside an aggregate expression; over a
        # singleton scalar those value-preserving aggregates collapse to the measure itself.
        self.scalar_measure_refs = scalar_measure_refs or {}
        self.nullable_values = {f"[{name.replace(']', ']]')}]" for name in nullable_measures}
        # known_tables: the model's table display names, enabling object-id COUNT -> COUNTROWS('T')
        # with validation. Empty -> trust the hash-stripped relation token.
        self.known_tables = set(known_tables) if known_tables else set()
        # inline_calcs: {normalized-key -> tableau-formula} of dimension calcs (keyed by BOTH caption
        # and internal id, lowercased) that a MEASURE may reference row-level -- e.g. a stubbed
        # parameter-driven date-window boolean dimension inside a COUNTD(IF ...). When a bare
        # row-level reference in a measure resolves to no model column, ``_try_inline_calc`` inlines
        # the referenced calc's body (parsed in column mode, pure-boolean, fully-consumed) so the
        # consuming measure translates. Empty -> the prior "bare field not valid" fallback (byte-
        # identical when no inline_calcs are supplied).
        self.inline_calcs = inline_calcs or {}
        # related_tables: an undirected table-adjacency graph built from the model's relationships
        # (build_table_adjacency) -- {table_display_name: [(neighbor, this_col, neighbor_col), ...]}.
        # It lets a cross-table COUNTD(IF cond THEN [F.field] END), whose condition table C is
        # DIRECTLY related to the counted table F, translate via a direction-independent TREATAS on
        # the join keys instead of stubbing on the single-table guard. Empty -> the prior
        # single-table-only behaviour (byte-identical when no graph is supplied).
        self.related_tables = related_tables or {}
        # filter_graph: DIRECTED active filter-propagation graph ``{src_table: set(dst_tables)}``
        # built by ``build_filter_propagation_graph``. An edge ``src -> dst`` holds iff filter
        # context on ``src`` actively propagates to ``dst`` in Tabular DAX (to->from always;
        # from->to iff cross_filter='both'). Required by 2-table MIN/MAX GENERATE and star-schema
        # WINDOW addressing so two fact tables sharing a one-directional dimension can never
        # silently form a Cartesian domain or unfiltered window.
        self.filter_graph = filter_graph or {}
        self.measure_tables = measure_tables or {}
        self.conformed_hubs = set(conformed_hubs) if conformed_hubs else set()
        # related_wrap: {foreign_table_display: (foreign_pk_col, home_table_display, home_fk_col)} --
        # in COLUMN (row-level) mode, a resolved field whose table is a KEY here is a foreign reference
        # that ``_row_field`` rewrites as ``LOOKUPVALUE('F'[col], 'F'[pk], 'H'[fk])`` (a faithful
        # single-valued FK->PK lookup into the home row) and records the HOME table -- not F -- in
        # ``tables_used``, so a cross-table row-level calc collapses onto one home table instead of
        # stubbing on the single-table guard. Built by ``find_related_home``; empty -> byte-identical
        # prior behaviour (every field emits its own ``'T'[col]`` and adds its own table).
        self.related_wrap = related_wrap or {}
        # Cycle guard: the set of inline-calc keys currently being expanded up the call stack, so a
        # calc that (transitively) references itself fails closed instead of recursing forever.
        self._inline_stack = frozenset()
        self._lod_dim_stack = []
        # Depth counter: >0 while parsing the inner expression of an INCLUDE/EXCLUDE LOD. Any LOD
        # opened while this is non-zero falls back (a compound view-relative context transition
        # cannot be proven faithful).
        self._relative_lod_depth = 0
        # True only while parsing a COLUMN-mode bare FIXED LOD (set around the _fixed_lod_bare() call
        # in the ``{``-dispatch below). It gates BOTH the cross-table grain DEFERRAL in _lod_core and
        # the cross-table VAR-capture EMIT in _fixed_lod_bare. It is NOT self.mode, because column mode
        # flips self.mode to "measure" before calling _fixed_lod_bare (so the inner aggregate is legal),
        # so gating on self.mode would also (wrongly) fire in genuine measure mode -- which must stay a
        # stub for a cross-table FIXED LOD (no row context to capture the grain).
        self._lod_column_context = False

    def _resolve_param(self, name):
        """Return ``(measure_ref, dtype)`` for a parameter, tolerating either resolver shape.

        ``emit_value_parameters`` registers ``(ref, dtype)`` tuples (Option D) so a param compared
        against a typed column type-checks. External/lambda resolvers (tests, callers) may still
        return a bare-string ref; those default to ``"number"`` for back-compatibility. Returns
        ``(None, None)`` when there is no resolver or the parameter is unmodeled.
        """
        if not self.param_resolver:
            return None, None
        raw = self.param_resolver(name)
        if raw is None:
            return None, None
        if isinstance(raw, (list, tuple)):
            ref = raw[0] if len(raw) >= 1 else None
            dtype = raw[1] if len(raw) >= 2 and raw[1] else "number"
            return (ref, dtype) if ref else (None, None)
        return raw, "number"

    def _peek(self):
        return self.toks[self.pos] if self.pos < len(self.toks) else (None, None)

    def _next(self):
        t = self._peek()
        self.pos += 1
        return t

    def _peek_at(self, n):
        i = self.pos + n
        return self.toks[i] if i < len(self.toks) else (None, None)

    def _expect_op(self, ch):
        k, v = self._peek()
        if k != "op" or v != ch:
            raise _CalcError(f"expected {ch!r}")
        self.pos += 1

    def _is_kw(self, kw):
        k, v = self._peek()
        return k == "id" and v.upper() == kw

    def _expect_kw(self, kw):
        if not self._is_kw(kw):
            raise _CalcError(f"expected {kw}")
        self._next()

    def _table_calc_head(self, name):
        """Translate ONE table-calculation head as a primary, inside a larger expression.

        Only reachable when ``self.tablecalc`` is set. Consumes ``name (`` and delegates to the
        same emitters the single-head seam uses, so a head nested in arithmetic emits byte-identical
        DAX to that head standing alone.
        """
        if self.mode == "column":
            raise _CalcError(f"table calculation {name} not valid in a row-level column calc")
        tc = self.tablecalc
        self._next()             # the table-calc name
        self._expect_op("(")
        self.tablecalc_heads += 1
        self._tc_inner_type = "number"   # emitters overwrite this with the real inner dtype
        if name in _TABLECALC_RANKLIKE:
            # RANK*/TOTAL need the raw addressing/partition COLUMNS (to enumerate marks and restrict
            # to the current partition), not the ORDERBY/PARTITIONBY window spec.
            part_refs, addr_refs = tc["rank_refs"]()
            if not addr_refs:
                raise _CalcError("table calc requires an explicit order-by spec")
            dax = _emit_rank(name, self, part_refs + addr_refs, part_refs)
        else:
            spec = tc["spec"]()
            if spec is None:
                raise _CalcError("table calc requires an explicit order-by spec")
            dax = _emit_table_calc(name, self, spec)
        return (dax, _table_calc_result_type(name, self._tc_inner_type))

    @staticmethod
    def _expect_bool(node):
        if node[1] != "bool":
            raise _CalcError("expected a boolean expression")
        return node

    @staticmethod
    def _expect_number(node):
        if node[1] != "number":
            raise _CalcError("expected a numeric expression")
        return node

    @staticmethod
    def _expect_text(node):
        if node[1] != "text":
            raise _CalcError("expected a text expression")
        return node

    @staticmethod
    def _expect_date(node):
        if node[1] != "date":
            raise _CalcError("expected a date expression")
        return node

    def parse(self):
        node = self._expr()
        if self.pos != len(self.toks):
            raise _CalcError("unexpected trailing tokens")
        return node

    def _expr(self):
        if self._is_kw("IF"):
            return self._if()
        if self._is_kw("CASE"):
            return self._case()
        return self._or()

    def _if(self):
        self._next()  # IF
        branches = []
        cond = self._expect_bool(self._or())
        self._expect_kw("THEN")
        branches.append((cond, self._expr()))
        while self._is_kw("ELSEIF"):
            self._next()
            c = self._expect_bool(self._or())
            self._expect_kw("THEN")
            branches.append((c, self._expr()))
        else_node = None
        if self._is_kw("ELSE"):
            self._next()
            else_node = self._expr()
        self._expect_kw("END")
        # All THEN/ELSE branches must return the same data type (DAX requires a single
        # return type; mixed number/text/bool would error or silently coerce).
        dtype = branches[0][1][1]
        for _, then in branches:
            if then[1] != dtype:
                raise _CalcError("IF branches return inconsistent types")
        if else_node is not None and else_node[1] != dtype:
            raise _CalcError("IF/ELSE branches return inconsistent types")
        # Fold ELSEIF chain into nested DAX IF, inside-out. No ELSE -> 2-arg IF (BLANK
        # when unmatched), matching Tableau's null result for an unmatched IF.
        inner = else_node
        for cond, then in reversed(branches):
            text = f"IF({cond[0]}, {then[0]})" if inner is None else f"IF({cond[0]}, {then[0]}, {inner[0]})"
            inner = (text, dtype)
        return inner

    def _or(self):
        left = self._and()
        while self._is_kw("OR"):
            self._next()
            right = self._and()
            self._expect_bool(left)
            self._expect_bool(right)
            left = (f"{left[0]} || {right[0]}", "bool")
        return left

    def _and(self):
        left = self._not()
        while self._is_kw("AND"):
            self._next()
            right = self._not()
            self._expect_bool(left)
            self._expect_bool(right)
            left = (f"{left[0]} && {right[0]}", "bool")
        return left

    def _not(self):
        if self._is_kw("NOT"):
            self._next()
            operand = self._expect_bool(self._not())
            if self.null_safe_comparisons:
                expr_s = operand[0].strip()
                if not (expr_s.startswith("ISBLANK(") or expr_s.startswith("EXACT(")):
                    raise _CalcError("NOT over nullable comparison in bucket condition")
            return (f"NOT({operand[0]})", "bool")
        return self._cmp()

    def _cmp(self):
        left = self._add()
        if self._is_kw("IN"):
            return self._in_list(left)
        k, v = self._peek()
        if k == "cmp":
            self._next()
            right = self._add()
            if left[1] != right[1]:
                raise _CalcError("incomparable types in comparison")
            # Booleans are equatable (= / <>) but not ordered (< > <= >=): `flag = true` is
            # meaningful, `flag < true` is not.
            if left[1] == "bool" and v not in ("=", "<>"):
                raise _CalcError("booleans support only = and <> comparison")
            if left[1] == "text":
                # Tableau text comparison is case-SENSITIVE; DAX '='/'<>' follow the model's
                # (usually case-INSENSITIVE) collation -- the same reason IN uses EXACT above.
                # EXACT is also null-safe: EXACT(BLANK(), "x") is FALSE, matching Tableau's
                # unmatched-null. Ordered text comparisons (< > <= >=) have no case-sensitive
                # DAX form, so fall back rather than emit a case-insensitive ordering.
                if v == "=":
                    return (f"EXACT({left[0]}, {right[0]})", "bool")
                if v == "<>":
                    return (f"NOT(EXACT({left[0]}, {right[0]}))", "bool")
                raise _CalcError("ordered text comparison is case-sensitive in Tableau; no faithful DAX form")
            if self.null_safe_comparisons:
                # Tableau SQL three-valued logic treats NULL <op> x as UNKNOWN (falsy in IF),
                # whereas DAX coerces BLANK() to 0 (making BLANK() >= 0 and BLANK() <= 10 TRUE).
                # Guard non-literal operands with NOT ISBLANK(...) so blanks fall cleanly to ELSE.
                guards = [f"NOT ISBLANK({x})" for x in dict.fromkeys((left[0], right[0]))
                          if not _is_dax_scalar_literal(x)]
                if guards:
                    return (f"({' && '.join(guards)} && {left[0]} {v} {right[0]})", "bool")
            return (self._null_propagating_binary(left[0], v, right[0]), "bool")
        return left

    def _null_propagating_binary(self, left, op, right):
        dax = f"{left} {op} {right}"
        nullable = list(dict.fromkeys(x for x in (left, right) if x in self.nullable_values))
        if nullable:
            # DAX would read a missing FIXED value as zero in subtraction or an equality test.
            guard = " && ".join(f"NOT ISBLANK({x})" for x in nullable)
            dax = f"IF({guard}, {dax})"
            self.nullable_values.add(dax)
        return dax

    def _in_list(self, left):
        # Tableau `x IN (a, b, ...)` set membership. Every list element must share the operand's
        # type; a boolean operand or a mixed-type list falls back. In a measure a bare row-level
        # operand already fails before reaching IN.
        #
        # Numeric/date operands -> DAX `x IN { a, b, ... }`. TEXT operands cannot use `IN { ... }`
        # because DAX set membership follows the model's (usually case-INSENSITIVE) collation,
        # whereas Tableau string comparison is case-SENSITIVE; we instead emit a parenthesised
        # `EXACT(x, a) || EXACT(x, b) || ...` chain (EXACT is the case-sensitive form, matching the
        # CONTAINS/STARTSWITH mappings). The wrapping parens are required because DAX `&&` binds
        # tighter than `||`, so an unparenthesised chain would mis-group inside a surrounding `&&`.
        self._next()  # IN
        self._expect_op("(")
        if left[1] == "bool":
            raise _CalcError("IN requires a non-boolean operand")
        items = [self._expr()]
        while self._peek() == ("op", ","):
            self._next()
            items.append(self._expr())
        self._expect_op(")")
        for it in items:
            if it[1] != left[1]:
                raise _CalcError("IN list element type does not match the operand")
        if left[1] == "text":
            chain = " || ".join(f"EXACT({left[0]}, {it[0]})" for it in items)
            return (f"({chain})", "bool")
        joined = ", ".join(it[0] for it in items)
        return (f"{left[0]} IN {{{joined}}}", "bool")

    def _add(self):
        left = self._mul()
        while self._peek() == ("op", "+") or self._peek() == ("op", "-"):
            op = self._next()[1]
            right = self._mul()
            if op == "+" and left[1] == "text" and right[1] == "text":
                # Tableau '+' concatenates strings and PROPAGATES null; DAX '&' coerces a
                # BLANK operand to "", so wrap to keep Tableau's null-propagating semantics.
                # Valid in a measure too: only aggregated/scalar text (e.g. MIN([str]) or a
                # literal) can reach here -- a bare row-level text field already rejects upstream.
                left = (
                    f"IF(ISBLANK({left[0]}) || ISBLANK({right[0]}), BLANK(), {left[0]} & {right[0]})",
                    "text",
                )
                continue
            # Date arithmetic. DAX stores dates as day-serial floats, so these are exact and
            # faithful (and already emitted internally by DATEADD/ISOYEAR):
            #   date - date       -> number of days   (Tableau `date - date`)
            #   date +/- number   -> date shifted by N days
            #   number + date     -> date             ('+' commutes)
            # The disallowed combinations (number - date, date + date, text +/- x) are NOT
            # matched here and fall through to the numeric check below -> fail closed, matching
            # Tableau (which rejects them).
            if op == "-" and left[1] == "date" and right[1] == "date":
                left = (f"{left[0]} - {right[0]}", "number")
                continue
            if left[1] == "date" and right[1] == "number":
                left = (f"{left[0]} {op} {right[0]}", "date")
                continue
            if op == "+" and left[1] == "number" and right[1] == "date":
                left = (f"{left[0]} + {right[0]}", "date")
                continue
            self._expect_number(left)
            self._expect_number(right)
            left = (self._null_propagating_binary(left[0], op, right[0]), "number")
        return left

    def _mul(self):
        left = self._power()
        while self._peek() in (("op", "*"), ("op", "/"), ("op", "%")):
            op = self._next()[1]
            right = self._power()
            self._expect_number(left)
            self._expect_number(right)
            if op == "/":
                left = (f"DIVIDE({left[0]}, {right[0]})", "number")
            elif op == "%":
                # Tableau '%' (integer remainder, sign of the divisor -- functions_operators.htm)
                # is exactly DAX MOD(number, divisor). Integer-only in Tableau; MOD tolerates reals.
                left = (f"MOD({left[0]}, {right[0]})", "number")
            else:
                left = (f"{left[0]} * {right[0]}", "number")
        return left

    def _power(self):
        # Tableau '^' "is equivalent to the POWER function" (functions_operators.htm).
        # Precedence (functions_operators.htm): 1=negate, 2=power, 3=*/%, so negate binds TIGHTER
        # than power -- ``-3^2`` == ``(-3)^2`` because the leading '-' is consumed by the _unary
        # base BEFORE '^' is seen. Right-associative (``2^3^2`` == ``2^(3^2)``).
        base = self._unary()
        if self._peek() == ("op", "^"):
            self._next()
            exp = self._power()
            self._expect_number(base)
            self._expect_number(exp)
            return (f"POWER({base[0]}, {exp[0]})", "number")
        return base

    def _unary(self):
        if self._peek() == ("op", "-"):
            self._next()
            operand = self._expect_number(self._unary())
            return (f"-({operand[0]})", "number")  # parenthesize so '--' never forms a DAX comment
        return self._primary()

    def _primary(self):
        k, v = self._peek()
        if k == "num":
            self._next()
            return (_norm_number(v), "number")
        if k == "str":
            self._next()
            return (_dax_string(v), "text")
        if k == "datelit":
            self._next()
            emitted = _date_literal_to_dax(v)
            if emitted is None:
                raise _CalcError(
                    f"unrecognized date literal '#{v}#' (only ISO #YYYY-MM-DD# and long "
                    "'#Month DD, YYYY#' forms are supported; ambiguous forms are not guessed)"
                )
            return (emitted, "date")
        if k == "op" and v == "(":
            self._next()
            inner = self._expr()
            self._expect_op(")")
            return (f"({inner[0]})", inner[1])
        if k == "op" and v == "{":
            if self.mode == "column":
                # Only a datasource-absolute FIXED (or the {inner} table-scoped shorthand) has a
                # faithful row-level column form. INCLUDE/EXCLUDE are view-relative -- their grain
                # is the worksheet's dimensionality, which a calc column has no access to -> fall
                # back rather than emit a context transition against a grain that does not exist here.
                nxt = self._peek_at(1)
                if nxt[0] == "id" and nxt[1].upper() in ("INCLUDE", "EXCLUDE"):
                    raise _CalcError("INCLUDE/EXCLUDE LOD is view-relative; no row-level column form")
                # A FIXED LOD is a datasource-level value (constant within its declared grain), so it
                # is faithful inside a row-level calculated column: CALCULATE(inner, ALLEXCEPT/ALL)
                # re-aggregates at the LOD grain under the current row's context transition -- exactly
                # Tableau FIXED. (A calc column carries no viz filter context, so it avoids even the
                # measure-mode divergence-under-a-dimension-filter caveat: the column form is the more
                # faithful home.) Parse the whole LOD -- including its inner aggregate -- in measure
                # context so the aggregate is legal; the emitted scalar is mode-independent, then
                # row-level parsing resumes for the rest of the column calc. A top-level aggregate
                # (incl. a top-level re-aggregated LOD like SUM({FIXED ...})) is NOT reached here and
                # still falls back -- only a bare {FIXED ...}/{AGG(...)} value is row-level-valid.
                saved_mode = self.mode
                self.mode = "measure"
                saved_lod_ctx = self._lod_column_context
                self._lod_column_context = True
                try:
                    return self._fixed_lod_bare()
                finally:
                    self.mode = saved_mode
                    self._lod_column_context = saved_lod_ctx
            return self._fixed_lod_bare()
        if k == "id":
            u = v.upper()
            if u == "TRUE" or u == "FALSE":
                # Tableau boolean literals -> DAX TRUE()/FALSE() (so `flag = true`, IIF/IF/CASE
                # branches, and AND/OR operands carrying a literal all translate).
                self._next()
                return (f"{u}()", "bool")
            if u in _AGG_MAP:
                if self.mode == "column":
                    raise _CalcError(f"aggregation {u} not valid in a row-level column calc")
                return self._agg()
            if u == "PERCENTILE":
                if self.mode == "column":
                    raise _CalcError("PERCENTILE not valid in a row-level column calc")
                return self._percentile()
            if u == "ATTR":
                if self.mode == "column":
                    raise _CalcError("ATTR not valid in a row-level column calc")
                return self._attr()
            if u == "GROUP_CONCAT":
                if self.mode == "column":
                    raise _CalcError("GROUP_CONCAT not valid in a row-level column calc")
                return self._group_concat()
            if u in _CORR_COVAR_FNS:
                if self.mode == "column":
                    raise _CalcError(f"{u} not valid in a row-level column calc")
                return self._corr_covar(u)
            if u == "IIF":
                return self._iif()
            if u == "ZN":
                return self._zn()
            if u == "IFNULL":
                return self._ifnull()
            if u == "ISNULL":
                return self._isnull()
            if u in _SCALAR_MATH:
                return self._scalar_fn(u)
            if u in _ROW_LEVEL_FNS:
                return self._row_fn(u)
            if self.tablecalc is not None and u in _TABLE_CALCS:
                return self._table_calc_head(u)
            # Tableau permits unbracketed single-word field identifiers (e.g. `IF Stage = "Completed"`
            # or `AVG(Sales)`) when not followed by `(`. Resolve fail-closed only when uniquely
            # matched by the field resolver (column mode) or measure_refs (measure mode).
            if self._peek_at(1) != ("op", "("):
                if self.mode == "column":
                    if (self.resolver(v) is not None
                            or (v or "").strip().lower() in self.inline_calcs):
                        return self._row_field()
                else:
                    ref = self.measure_refs.get((v or "").strip().lower())
                    if ref is not None:
                        self._next()
                        self.non_idempotent_agg = True
                        ref_name, ref_dtype = ref
                        mt = self.measure_tables.get(ref_name.lower())
                        if mt:
                            self.measure_ref_tables.update(mt)
                        return (f"[{ref_name.replace(']', ']]')}]", ref_dtype)
            raise _CalcError(f"unsupported function {v}")
        if k == "field":
            if self.mode == "column":
                return self._row_field()
            ref = self.measure_refs.get((v or "").strip().lower())
            if ref is not None:
                self._next()  # consume the field token
                self.non_idempotent_agg = True
                # Cross-calc reference: another calc became a named measure -> reference it by
                # name (DAX measures are referenced bare, no table qualifier). Carry the
                # referenced measure's real dtype so the enclosing expression's type checks
                # stay fail-closed (e.g. a text measure used in arithmetic still raises).
                ref_name, ref_dtype = ref
                mt = self.measure_tables.get(ref_name.lower())
                if mt:
                    self.measure_ref_tables.update(mt)
                return (f"[{ref_name.replace(']', ']]')}]", ref_dtype)
            # Inside a column-mode FIXED LOD (e.g. ``{FIXED [Account]: [Nb of Won Opportunities]}``),
            # expand a referenced non-parameter measure's raw Tableau formula in measure mode so
            # row-level calculated columns can depend on pure aggregate calcs without freezing any
            # parameter selection (`param_resolver=None`).
            if self._lod_column_context and self.inline_measure_calcs:
                mkey = (v or "").strip().lower()
                mformula = self.inline_measure_calcs.get(mkey)
                if mformula and mkey not in self._inline_stack:
                    try:
                        mtoks = _tokenize(mformula)
                    except _CalcError:
                        mtoks = None
                    if mtoks:
                        sub_tables = set()
                        sub = _Parser(
                            mtoks, self.resolver, sub_tables, mode="measure",
                            param_resolver=None, measure_refs=self.measure_refs,
                            known_tables=self.known_tables, inline_calcs=self.inline_calcs,
                            related_tables=self.related_tables, conformed_hubs=self.conformed_hubs,
                            column_ref_keys=self.column_ref_keys,
                            inline_measure_calcs=self.inline_measure_calcs,
                        )
                        sub._inline_stack = self._inline_stack | {mkey}
                        sub._lod_column_context = True
                        try:
                            mnode = sub._expr()
                            if sub.pos == len(sub.toks):
                                self._next()
                                self.non_idempotent_agg = True
                                self.tables_used.update(sub_tables)
                                return (f"({mnode[0]})", mnode[1])
                        except _CalcError:
                            pass
            raise _CalcError("bare row-level field [..] not valid in a measure")
        if k == "qfield":
            self._next()
            return self._qualified_ref(v, allow_param=True)
        raise _CalcError("expected a value")

    def _resolve_bool_column_atom(self, tok):
        """Resolve a single boolean column token for 3-valued 4-arg ``IIF`` in column mode."""
        k, v = tok
        if k not in ("field", "id"):
            return None
        resolved = self.resolver(v)
        if resolved is None or (isinstance(resolved, tuple) and resolved[0] == _INLINE_REF_SENTINEL):
            return None
        table, col, tmdl_type = resolved
        if _DTYPE_BY_TMDL.get(tmdl_type) != "bool":
            return None
        wrap = self.related_wrap.get(table)
        if wrap is not None:
            f_pk, home, h_fk = wrap
            if table in self.related_m2o:
                return f"RELATED({_dax_table(table)}{_dax_col(col)})"
            return (
                f"LOOKUPVALUE({_dax_table(table)}{_dax_col(col)}, "
                f"{_dax_table(table)}{_dax_col(f_pk)}, {_dax_table(home)}{_dax_col(h_fk)})"
            )
        return f"{_dax_table(table)}{_dax_col(col)}"

    def _iif_4arg_column(self, cond_toks, cond_dax, a, b, u):
        """Exact SQL/Tableau 3-valued logic for column-mode 4-arg ``IIF(cond, t, f, unknown)``
        over nullable boolean column(s) (atomic, ``NOT``, ``AND``-chain, or ``OR``-chain)."""
        # Strip outer redundant parentheses around cond_toks.
        while (len(cond_toks) >= 2 and cond_toks[0] == ("op", "(")
               and cond_toks[-1] == ("op", ")")):
            depth = 0
            wraps = True
            for idx, tk in enumerate(cond_toks[:-1]):
                if tk == ("op", "("):
                    depth += 1
                elif tk == ("op", ")"):
                    depth -= 1
                    if depth == 0:
                        wraps = False
                        break
            if not wraps:
                break
            cond_toks = cond_toks[1:-1]
        if len(cond_toks) == 1:
            col = self._resolve_bool_column_atom(cond_toks[0])
            if col:
                return f"IF(ISBLANK({col}), {u[0]}, IF({col}, {a[0]}, {b[0]}))"
        if (len(cond_toks) == 2 and cond_toks[0][0] == "id"
                and cond_toks[0][1].upper() == "NOT"):
            col = self._resolve_bool_column_atom(cond_toks[1])
            if col:
                return f"IF(ISBLANK({col}), {u[0]}, IF(NOT ({col}), {a[0]}, {b[0]}))"
        # Pure AND-chain or OR-chain of boolean column atoms (e.g. `[Closed] AND [Won]`):
        # DAX `&&` / `||` coerce BLANK() -> FALSE(), so known-TRUE is exact, while known-FALSE
        # must guard each operand with `NOT ISBLANK(x) && NOT x`.
        if len(cond_toks) >= 3 and len(cond_toks) % 2 == 1:
            ops = {
                cond_toks[i][1].upper()
                for i in range(1, len(cond_toks), 2)
                if cond_toks[i][0] == "id"
            }
            if len(ops) == 1 and ops <= {"AND", "OR"}:
                op = next(iter(ops))
                cols = [self._resolve_bool_column_atom(cond_toks[i])
                        for i in range(0, len(cond_toks), 2)]
                if all(cols):
                    kf_terms = [f"(NOT ISBLANK({c}) && NOT {c})" for c in cols]
                    kf_join = " || " if op == "AND" else " && "
                    known_false = kf_join.join(kf_terms)
                    return f"IF({cond_dax}, {a[0]}, IF({known_false}, {b[0]}, {u[0]}))"
        return None

    def _iif(self):
        self._next()  # IIF
        self._expect_op("(")
        cond_start = self.pos
        cond = self._expect_bool(self._expr())
        cond_end = self.pos
        self._expect_op(",")
        a = self._expr()
        self._expect_op(",")
        b = self._expr()
        if self._peek() == ("op", ","):
            if self.mode != "column":
                raise _CalcError("4-arg IIF (unknown branch) not supported")
            self._next()
            u = self._expr()
            self._expect_op(")")
            if a[1] != b[1] or a[1] != u[1]:
                raise _CalcError("IIF branches return inconsistent types")
            dax4 = self._iif_4arg_column(self.toks[cond_start:cond_end], cond[0], a, b, u)
            if dax4 is None:
                raise _CalcError("4-arg IIF (unknown branch) not supported")
            return (dax4, a[1])
        self._expect_op(")")
        if a[1] != b[1]:
            raise _CalcError("IIF branches return inconsistent types")
        return (f"IF({cond[0]}, {a[0]}, {b[0]})", a[1])

    def _zn(self):
        self._next()  # ZN
        self._expect_op("(")
        x = self._expect_number(self._expr())
        self._expect_op(")")
        return (f"COALESCE({x[0]}, 0)", "number")

    def _ifnull(self):
        self._next()  # IFNULL
        self._expect_op("(")
        a = self._expr()
        self._expect_op(",")
        b = self._expr()
        self._expect_op(")")
        if a[1] != b[1]:
            raise _CalcError("IFNULL arguments return inconsistent types")
        return (f"COALESCE({a[0]}, {b[0]})", a[1])

    def _isnull(self):
        self._next()  # ISNULL
        self._expect_op("(")
        x = self._expr()
        self._expect_op(")")
        return (f"ISBLANK({x[0]})", "bool")

    def _scalar_fn(self, name):
        # Scalar math over a NUMERIC (aggregated) operand. Each operand is parsed as a full
        # expression but must be numeric: a bare row-level [field] (parse error in a measure),
        # a text/date operand, or wrong arity all raise -> the whole calc falls back.
        self._next()  # function name
        self._expect_op("(")
        if name == "PI":
            # Nullary numeric constant; PI() composes with aggregates (e.g. SUM([x]) * PI()).
            self._expect_op(")")
            return ("PI()", "number")
        x = self._expect_number(self._expr())
        if name in _MATH_1:
            self._expect_op(")")
            return (f"{name}({x[0]})", "number")
        if name in _MATH_1_SIG:
            # DAX CEILING/FLOOR need a significance; Tableau's 1-arg form rounds to the integer.
            self._expect_op(")")
            return (f"{name}({x[0]}, {_MATH_1_SIG[name]})", "number")
        if name == "SQUARE":
            # DAX has no SQUARE; x squared is POWER(x, 2).
            self._expect_op(")")
            return (f"POWER({x[0]}, 2)", "number")
        if name == "ROUND":
            # Tableau ROUND(x) -> DAX ROUND(x, 0); ROUND(x, n) passes the digit count through.
            if self._peek() == ("op", ","):
                self._next()
                digits = self._expect_number(self._expr())
                self._expect_op(")")
                return (f"ROUND({x[0]}, {digits[0]})", "number")
            self._expect_op(")")
            return (f"ROUND({x[0]}, 0)", "number")
        if name == "LOG":
            # Tableau LOG(x) is base 10 (so is DAX LOG(x)); LOG(x, base) passes the base through.
            if self._peek() == ("op", ","):
                self._next()
                base = self._expect_number(self._expr())
                self._expect_op(")")
                return (f"LOG({x[0]}, {base[0]})", "number")
            self._expect_op(")")
            return (f"LOG({x[0]})", "number")
        if name == "LOG2":
            # Tableau LOG2(x) is the base-2 logarithm -> DAX LOG(x, 2).
            self._expect_op(")")
            return (f"LOG({x[0]}, 2)", "number")
        if name == "ATAN2":
            # Tableau ATAN2(y, x) (y is the FIRST argument) -> the quadrant-correct angle in
            # (-pi, pi]. DAX has ATAN but no ATAN2, so the quadrant is reconstructed explicitly.
            # SWITCH evaluates only the matched result expression, so ATAN(y / x) is never computed
            # in the x = 0 branches -- no division by zero. (x here is the already-parsed first
            # operand y; the second operand is x.)
            self._expect_op(",")
            second = self._expect_number(self._expr())
            self._expect_op(")")
            y, xx = x[0], second[0]
            atan = f"ATAN({y} / {xx})"
            return (
                "SWITCH(TRUE(), "
                f"{xx} > 0, {atan}, "
                f"AND({xx} < 0, {y} >= 0), {atan} + PI(), "
                f"AND({xx} < 0, {y} < 0), {atan} - PI(), "
                f"AND({xx} = 0, {y} > 0), PI() / 2, "
                f"AND({xx} = 0, {y} < 0), -PI() / 2, "
                "0)",
                "number",
            )
        # Two-operand numeric functions: POWER(x, n) and DIV(a, b) -> QUOTIENT(a, b).
        self._expect_op(",")
        second = self._expect_number(self._expr())
        self._expect_op(")")
        return (f"{_MATH_2[name]}({x[0]}, {second[0]})", "number")

    def _case(self):
        # CASE/WHEN -> DAX SWITCH. Parsed at expression-statement level (like IF) so the END
        # self-terminates the construct and it never composes into arithmetic (which would
        # otherwise expose DAX's BLANK coercion on an unmatched no-ELSE CASE).
        self._next()  # CASE
        if self._is_kw("WHEN"):
            return self._case_searched()
        return self._case_simple()

    def _case_searched(self):
        # CASE WHEN c1 THEN r1 ... [ELSE z] END  ->  SWITCH(TRUE(), c1, r1, ..., z)
        pairs = []
        while self._is_kw("WHEN"):
            self._next()
            cond = self._expect_bool(self._or())
            self._expect_kw("THEN")
            pairs.append((cond[0], self._expr()))
        return self._switch_emit("TRUE()", pairs)

    def _case_simple(self):
        # CASE e WHEN v1 THEN r1 ... [ELSE z] END
        #   numeric/date/bool comparand -> SWITCH(e, v1, r1, ..., z)
        #   text comparand            -> nested IF(EXACT(e, v), r, ...) chain
        # e and every v must be aggregations/literals of one consistent type (a bare row-level
        # comparand like CASE [Region] WHEN ... is a parse error in measure mode -> falls back).
        comparand = self._or()
        pairs = []
        while self._is_kw("WHEN"):
            self._next()
            value = self._or()
            if value[1] != comparand[1]:
                raise _CalcError("CASE WHEN value type does not match the CASE expression")
            self._expect_kw("THEN")
            pairs.append((value[0], self._expr()))
        # Tableau CASE string matching is case-SENSITIVE; DAX SWITCH compares its keys with '='
        # which is case-INSENSITIVE. For a text comparand emit a nested IF(EXACT(...)) chain (the
        # same form the IF/ELSEIF path uses) so matching stays case-sensitive. Numeric/date/bool
        # keys compare exactly, so SWITCH is faithful there.
        return self._switch_emit(comparand[0], pairs, text_comparand=comparand[1] == "text")

    def _switch_emit(self, head, pairs, text_comparand=False):
        # Shared tail for both CASE forms: require >=1 WHEN, then a single consistent return type
        # across every THEN branch and the optional ELSE (DAX SWITCH needs one return type; mixed
        # number/text/etc. would error or silently coerce, so fall back instead).
        if not pairs:
            raise _CalcError("CASE requires at least one WHEN")
        else_node = None
        if self._is_kw("ELSE"):
            self._next()
            else_node = self._expr()
        self._expect_kw("END")
        rtype = pairs[0][1][1]
        for _, result in pairs:
            if result[1] != rtype:
                raise _CalcError("CASE results return inconsistent types")
        if else_node is not None and else_node[1] != rtype:
            raise _CalcError("CASE/ELSE results return inconsistent types")
        if text_comparand:
            # Fold inside-out into nested IF(EXACT(head, key), result[, inner]). No ELSE -> the
            # innermost IF is 2-arg (BLANK when unmatched), matching Tableau's null for no match.
            inner = else_node[0] if else_node is not None else None
            for key, result in reversed(pairs):
                cond = f"EXACT({head}, {key})"
                inner = f"IF({cond}, {result[0]})" if inner is None else f"IF({cond}, {result[0]}, {inner})"
            return (inner, rtype)
        args = [head]
        for key, result in pairs:
            args.append(key)
            args.append(result[0])
        if else_node is not None:
            args.append(else_node[0])
        return (f"SWITCH({', '.join(args)})", rtype)

    def _oid_table(self, parts):
        # Resolve the model table an object-id COUNT refers to: strip the trailing _<hex32> from
        # the relation id; when the caller supplied the model's table names require an exact or
        # case-insensitive match (else None -> caller falls back). With no table list, trust the
        # hash-stripped relation token (the authoritative Tableau source-relation name).
        tail = _oid_relation_tail(parts)
        m = _OID_HASH_RE.search(tail)
        table = (tail[:m.start()] if m else tail) or None
        if table is None or not self.known_tables:
            return table
        if table in self.known_tables:
            return table
        return {t.lower(): t for t in self.known_tables}.get(table.lower())

    def _row_count_table(self):
        # The table whose rows Tableau's [Number of Records] counts: the single table already in
        # play (e.g. an enclosing FIXED LOD's dimension table lands in tables_used before the inner
        # aggregate is parsed), else the model's sole known table. 0 or >1 candidates -> None so the
        # caller fails closed (ambiguous which table to count).
        if len(self.tables_used) == 1:
            return next(iter(self.tables_used))
        if len(self.known_tables) == 1:
            return next(iter(self.known_tables))
        return None

    def _agg(self):
        name = self._next()[1].upper()
        if name not in _AGG_MAP:
            raise _CalcError(f"unsupported function {name}")
        if name not in ("MIN", "MAX"):
            self.non_idempotent_agg = True
        self._expect_op("(")
        if self._peek() == ("op", "{"):
            node = self._fixed_lod_reagg(name)
            self._expect_op(")")
            return node
        k, v = self._peek()
        if k == "qfield":
            # Object-model row count: COUNT/COUNTD over the internal row identity
            # [__tableau_internal_object_id__].[<relation>_<hex32>] is Tableau's COUNT(*) of
            # <relation> -> COUNTROWS('<table>'). Emit only when the hash-stripped relation
            # resolves to a known model table; otherwise fall through to the "(unmodeled)" raise.
            if (name in _OID_COUNT_AGGS and _is_object_id_ref(v)
                    and self._peek_at(1) == ("op", ")")):
                table = self._oid_table(v)
                if table is not None:
                    self._next()            # consume the object-id qfield
                    self._expect_op(")")
                    self.tables_used.add(table)
                    return (f"COUNTROWS({_dax_table(table)})", "number")
            # AGG([Parameters].[P]) for a value-preserving aggregate (MIN/MAX/AVG/MEDIAN/SUM):
            # a Tableau parameter is a single scalar, wrapped in an aggregate only to satisfy
            # Tableau's "aggregate in a measure" rule, so over that singleton the aggregate equals
            # the scalar. Collapse to the SAME SELECTEDVALUE param measure the bare scalar position
            # emits (deliberately NOT added to tables_used -- a param measure has no fact home).
            # Gated on a pure [Parameters].[P] the resolver models, with no other aggregate argument;
            # anything else (COUNT/COUNTD/STDEV/VAR, an unmodeled param, extra args) falls through to
            # the "(unmodeled)" raise and stays an honest stub.
            if (name in _PARAM_SCALAR_COLLAPSE_AGGS and self.param_resolver
                    and isinstance(v, (list, tuple)) and len(v) >= 2
                    and str(v[0]).strip().lower() == "parameters"
                    and self._peek_at(1) == ("op", ")")):
                ref, _pdtype = self._resolve_param(v[1])
                if ref:
                    self._next()            # consume the [Parameters].[P] qfield
                    self._expect_op(")")
                    return (ref, "number")
            self._qualified_ref(v)  # specific "(unmodeled)" reason instead of the generic one
        # Scalar numeric-literal placeholder (e.g. MIN(1), MIN(0), FLOAT(Min(1)) used as a
        # constant axis or dot-plot baseline): a value-preserving aggregate of a constant equals
        # that constant.
        if (name in ("MIN", "MAX", "AVG", "MEDIAN")
                and k == "num" and self._peek_at(1) == ("op", ")")):
            self._next()
            self._expect_op(")")
            return (v, "number")
        # Fast path: AGG([field]) or AGG(field) over a single bare field -> AGG('T'[Col]).
        if (k == "field" or (k == "id" and self.resolver(v) is not None)) and self._peek_at(1) == ("op", ")"):
            self._next()
            self._expect_op(")")
            resolved = self.resolver(v)
            if resolved is not None and resolved[0] == _INLINE_REF_SENTINEL:
                # A row-invariant constant dim calc (e.g. `Number of Records = 1`) carries the
                # inline sentinel for row-level splicing; inside an aggregate it is not a real
                # physical table column, so clear it to let the COUNTROWS fallback run cleanly.
                resolved = None
            if resolved is None:
                # Tableau's stock row-count field [Number of Records] resolves to no real column;
                # SUM/COUNT of it is the table's row count -> COUNTROWS('T'). Fail-safe: reached
                # only because the caption did not resolve above (a genuine same-named column wins),
                # and gated on an unambiguous single counted table (else fall closed).
                if name in _ROW_COUNT_AGGS and _is_number_of_records(v):
                    rc_table = self._row_count_table()
                    if rc_table is not None:
                        self.tables_used.add(rc_table)
                        return (f"COUNTROWS({_dax_table(rc_table)})", "number")
                # Value-preserving aggregate around a pure parameter-wrapper measure
                # (e.g. MIN([Service Goal]) where Service Goal = [Parameters].[Parameter 1]).
                if name in _PARAM_SCALAR_COLLAPSE_AGGS and self.scalar_measure_refs:
                    sref = self.scalar_measure_refs.get((v or "").strip().lower())
                    if sref is not None:
                        ref_name, ref_dtype = sref
                        return (f"[{ref_name.replace(']', ']]')}]", ref_dtype)
                raise _CalcError(f"unresolved/ambiguous field [{v}]")
            table, col, tmdl_type = resolved
            # Reject aggregates invalid for the column's data type (would emit DAX that errors).
            if name in _NUMERIC_ONLY_AGGS and tmdl_type not in _NUMERIC_TYPES:
                raise _CalcError(f"{name} requires a numeric field, got {tmdl_type} for [{v}]")
            if name in ("MIN", "MAX"):
                # DAX single-column MIN/MAX accept number, text (alphabetical order) and date --
                # matching Tableau MIN/MAX on those field types -- but NOT a boolean (that is MINA/
                # MAXA). Text stays text so the result can feed a string concat (the MIN()-wrapped
                # tooltip idiom).
                dtype = _DTYPE_BY_TMDL.get(tmdl_type)
                if dtype == "bool":
                    # Tableau MAX(bool) = OR-aggregation (FALSE < TRUE -> TRUE iff ANY row TRUE);
                    # MIN(bool) = AND (TRUE iff ALL rows TRUE). DAX MIN/MAX reject a boolean column,
                    # so fold each row to 1/0 and iterate: MAXX/MINX(..IF([col],1,0)..) = 1. The
                    # explicit IF(...,1,0) (not a blank-else) is required for MIN's AND-semantics.
                    # Result is boolean-typed, so it can feed an IF condition -- e.g. the flagship
                    # `ZN(IF MAX([bool]) THEN [agg] END)` root shape.
                    self.tables_used.add(table)
                    tref = _dax_table(table)
                    iterfn = "MAXX" if name == "MAX" else "MINX"
                    return (
                        f"({iterfn}({tref}, IF({tref}{_dax_col(col)}, 1, 0)) = 1)", "bool")
                if dtype not in ("number", "text", "date"):
                    raise _CalcError(
                        f"{name} requires a number/text/date field, got {tmdl_type} for [{v}]")
            else:
                dtype = "number"  # SUM/AVG/MEDIAN/COUNT/COUNTD
            self.tables_used.add(table)
            agg_dax = f"{_AGG_MAP[name]}({_dax_table(table)}{_dax_col(col)})"
            if (name in ("AVG", "SUM", "MIN", "MAX", "MEDIAN")
                    and (table.strip().lower(), col.strip().lower()) in self.nullable_columns):
                self.nullable_values.add(agg_dax)
            return (agg_dax, dtype)
        # Otherwise the argument is a conditional/arithmetic ROW-level expression
        # (e.g. SUM(IF c THEN v END), SUM([x] * [y])) -> fold with the X-iterator.
        return self._agg_iterator(name)

    def _in_row_context(self, parse_fn):
        # Run *parse_fn* in ROW (column) context, isolating the tables and columns it references so
        # the caller can infer a single iteration table (or, for idempotent 2-table MIN/MAX, build a
        # GENERATE domain over the exact referenced columns). The instance's table/column sets are
        # swapped for fresh ones during the sub-parse, then merged back. Aggregations and LOD braces
        # are illegal in column mode, so a nested aggregate inside the expression argument falls back
        # cleanly.
        saved_mode = self.mode
        saved_tables = self.tables_used
        saved_cols = self.cols_used
        inner_tables = set()
        inner_cols = set()
        self.mode = "column"
        self.tables_used = inner_tables
        self.cols_used = inner_cols
        try:
            node = parse_fn()
        finally:
            self.mode = saved_mode
            self.tables_used = saved_tables
            self.cols_used = saved_cols
        self.tables_used |= inner_tables
        self.cols_used |= inner_cols
        self._last_row_cols = inner_cols
        return node, inner_tables

    def _can_filter(self, src_t, dst_t):
        """True iff filter context on ``src_t`` actively propagates to ``dst_t`` through
        ``self.filter_graph`` (directed BFS, excluding ``conformed_hubs`` as transit nodes).
        Fail-closed when ``self.filter_graph`` is empty."""
        if src_t == dst_t:
            return True
        if not self.filter_graph:
            return False
        seen = {src_t}
        queue = [src_t]
        while queue:
            cur = queue.pop(0)
            for nb in (self.filter_graph.get(cur) or ()):
                if nb == dst_t:
                    return True
                if nb not in seen and nb not in self.conformed_hubs:
                    seen.add(nb)
                    queue.append(nb)
        return False

    def _agg_iterator(self, name):
        # AGG(<row expression>) -> AGGX('T', <expr>). The argument is parsed at row level so a
        # bare [field] resolves to 'T'[Col] and IF/arithmetic become a row-level expression; the
        # matching X-iterator re-aggregates it. A no-ELSE IF yields a 2-arg DAX IF (BLANK when
        # unmatched), which SUMX/AVERAGEX/MINX/MAXX/MEDIANX/COUNTAX all skip -- reproducing
        # Tableau's "SUM(IF c THEN v END)" = sum over the rows where c holds.
        if name == "COUNTD":
            return self._countd_if()  # no DISTINCTCOUNTX exists -> CALCULATE + FILTER form
        if name not in _AGG_X:
            raise _CalcError(f"{name} does not support an expression argument")
        inner, inner_tables = self._in_row_context(self._expr)
        inner_cols = getattr(self, "_last_row_cols", set())
        self._expect_op(")")
        if name in ("SUM", "AVG", "MEDIAN") and inner[1] != "number":
            raise _CalcError(f"{name}(expr) requires a numeric expression")
        if name in ("MIN", "MAX") and inner[1] not in ("number", "date", "text"):
            raise _CalcError(f"{name}(expr) requires a numeric/date/text expression")
        if len(inner_tables) == 2 and name in ("MIN", "MAX"):
            a, b = sorted(inner_tables)
            # Pick outer -> inner strictly along an ACTIVE directed filter-propagation path so
            # ``CALCULATETABLE(VALUES(inner))`` receives context transition from ``outer``. If
            # neither table can filter the other (e.g. two facts joined via a one-directional
            # dimension), fail closed rather than silently emitting a Cartesian domain.
            if self._can_filter(a, b):
                outer_t, inner_t = a, b
            elif self._can_filter(b, a):
                outer_t, inner_t = b, a
            else:
                outer_t, inner_t = None, None
            if outer_t is not None:
                c1 = sorted({c for t, c in inner_cols if t == outer_t})
                c2 = sorted({c for t, c in inner_cols if t == inner_t})
                if c1 and c2:
                    def _dom(tbl, cols):
                        tq = _dax_table(tbl)
                        if len(cols) == 1:
                            return f"VALUES({tq}{_dax_col(cols[0])})"
                        col_args = ", ".join(f"{tq}{_dax_col(c)}" for c in cols)
                        return f"SUMMARIZE({tq}, {col_args})"
                    gen = f"GENERATE({_dom(outer_t, c1)}, CALCULATETABLE({_dom(inner_t, c2)}))"
                    return (f"{_AGG_X[name]}({gen}, {inner[0]})", inner[1])
        if len(inner_tables) != 1:
            raise _CalcError(f"{name}(expr) must reference exactly one table")
        table = next(iter(inner_tables))
        out_dtype = inner[1] if name in ("MIN", "MAX") else "number"
        return (f"{_AGG_X[name]}({_dax_table(table)}, {inner[0]})", out_dtype)

    def _countd_if(self):
        # COUNTD(IF cond THEN [field] END) ->
        #   COALESCE(CALCULATE(DISTINCTCOUNTNOBLANK('T'[field]), FILTER('T', cond)), 0).
        # DAX has no DISTINCTCOUNTX, so a distinct count under a row-level condition is expressed as
        # a CALCULATE with a FILTER. When the FILTER matches no rows, DISTINCTCOUNTNOBLANK returns
        # BLANK, but Tableau COUNTD of an empty set is 0 (verified live), so COALESCE(..., 0) keeps
        # the count numeric. Only this exact shape (a bare-field value, single THEN, no ELSE) is
        # supported; anything else falls back. A CROSS-table shape (condition table C != counted
        # table F) is relaxed below via a direct-relationship TREATAS when C and F are directly
        # related; ``tables_before`` is the pre-COUNTD table set (any sibling tables the OUTER
        # formula already referenced), preserved across the tables_used reset in that branch.
        tables_before = set(self.tables_used)
        if not self._is_kw("IF"):
            raise _CalcError("COUNTD(...) supports only COUNTD(IF cond THEN [field] END)")
        self._next()  # IF
        cond_start = self.pos
        cond, cond_tables = self._in_row_context(self._or)
        cond_end = self.pos
        self._expect_bool(cond)
        self._expect_kw("THEN")
        k, v = self._peek()
        if k == "qfield":
            self._qualified_ref(v)  # specific "(unmodeled)" reason instead of the generic one
        if k != "field":
            raise _CalcError("COUNTD(IF ...) value must be a single bare [field]")
        self._next()
        if self._is_kw("ELSEIF") or self._is_kw("ELSE"):
            raise _CalcError("COUNTD(IF ...) supports only a single THEN with no ELSE")
        self._expect_kw("END")
        self._expect_op(")")
        resolved = self.resolver(v)
        if resolved is None:
            raise _CalcError(f"unresolved/ambiguous field [{v}]")
        table, col, _tmdl_type = resolved
        self.tables_used.add(table)
        span = set(cond_tables) | {table}
        if len(span) == 1:
            return (
                f"COALESCE(CALCULATE(DISTINCTCOUNTNOBLANK({_dax_table(table)}{_dax_col(col)}), "
                f"FILTER({_dax_table(table)}, {cond[0]})), 0)",
                "number",
            )
        # Cross-table: the condition references a DIFFERENT table (C) than the counted field's
        # table (F). DISTINCTCOUNT is idempotent to join fan-out, so when C is connected to F by a
        # single unambiguous join path we filter F to exactly the qualifying C-key set via a chain
        # of direction-independent TREATAS on the join columns -- one hop per edge (immune to the
        # emitted relationships' cross-filter direction). Anything the gate can't prove (multi-table
        # condition, disconnected, or an ambiguous/too-deep path) stubs.
        cross = self._countd_if_cross_table(table, col, cond, cond_tables, tables_before)
        if cross is not None:
            return cross
        # Multi-table condition over a fact home table H + direct active M:1 parent table(s) F
        # (e.g. ``COUNTD(IF STARTSWITH([Opp.Cat], "Overdue") AND [Account.Type]="Prospects" THEN [Account.Name] END)``):
        # rewrite foreign condition references as ``RELATED('F'[col])`` inside ``FILTER('H', ...)``,
        # and push qualifying FK values onto ``F`` via ``TREATAS`` when the counted field lives on ``F``.
        rel_home = self._countd_if_related_home(table, col, cond_start, cond_end, span, tables_before)
        if rel_home is not None:
            return rel_home
        raise _CalcError("COUNTD(IF ...) must reference exactly one table")

    def _countd_if_related_home(self, f_table, f_col, cond_start, cond_end, span, tables_before):
        """Translate ``COUNTD(IF cond THEN [F.col] END)`` whose condition spans a child fact table H
        plus direct active ``many_to_one`` parent table(s) using ``RELATED()`` inside ``FILTER('H')``."""
        if not self.relationships or len(span) < 2:
            return None
        hw = find_related_home(span, self.relationships)
        if hw is None:
            return None
        home, wrap = hw
        # Require EVERY foreign table in `wrap` to be backed by an active many_to_one relationship
        # from `home` -> `ft` so `RELATED()` is guaranteed valid in VertiPaq row context on `home`.
        related_wrap = {}
        related_m2o = set()
        for ft, (f_pk, h_fk) in wrap.items():
            is_m2o = any(
                r.get("from_table") == home and r.get("to_table") == ft
                and r.get("from_col") == h_fk and r.get("to_col") == f_pk
                and r.get("cardinality") == "many_to_one"
                and r.get("is_active", True) is not False
                for r in self.relationships
            )
            if not is_m2o:
                return None
            related_wrap[ft] = (f_pk, home, h_fk)
            related_m2o.add(ft)
        cond_toks = self.toks[cond_start:cond_end]
        if not cond_toks:
            return None
        sub_tables = set()
        sub = _Parser(
            cond_toks, self.resolver, sub_tables, mode="column",
            param_resolver=self.param_resolver, measure_refs=self.measure_refs,
            known_tables=self.known_tables, inline_calcs=self.inline_calcs,
            related_tables=self.related_tables, conformed_hubs=self.conformed_hubs,
            related_wrap=related_wrap, related_m2o=related_m2o,
            column_ref_keys=self.column_ref_keys,
        )
        try:
            cnode = sub._or()
            if sub.pos != len(sub.toks) or cnode[1] != "bool":
                return None
        except _CalcError:
            return None
        if sub_tables != {home}:
            return None
        self.tables_used.clear()
        self.tables_used.update(tables_before)
        self.tables_used.add(f_table)
        h_dax = _dax_table(home)
        flt = f"FILTER({h_dax}, {cnode[0]})"
        if f_table == home:
            return (
                f"COALESCE(CALCULATE(DISTINCTCOUNTNOBLANK({h_dax}{_dax_col(f_col)}), {flt}), 0)",
                "number",
            )
        f_pk, h_fk = wrap[f_table]
        f_dax = _dax_table(f_table)
        return (
            f"COALESCE(CALCULATE(DISTINCTCOUNTNOBLANK({f_dax}{_dax_col(f_col)}), "
            f"TREATAS(SUMMARIZE({flt}, {h_dax}{_dax_col(h_fk)}), {f_dax}{_dax_col(f_pk)})), 0)",
            "number",
        )

    def _direct_relationships(self, c_table, f_table):
        """Return the ``(key_on_C, key_on_F)`` pairs of every DIRECT relationship between C and F.

        Reads the undirected ``related_tables`` adjacency (build_table_adjacency): each entry for
        ``c_table`` is ``(neighbor, this_col, neighbor_col)`` where ``this_col`` sits on C and
        ``neighbor_col`` on the neighbor.
        """
        out = []
        for neighbor, this_col, neighbor_col in self.related_tables.get(c_table, ()):  # undirected
            if neighbor == f_table:
                out.append((this_col, neighbor_col))
        return out

    def _countd_if_cross_table(self, f_table, f_col, cond, cond_tables, tables_before):
        """Cross-table TREATAS emit for a COUNTD(IF cond THEN [F.field] END).

        The condition references exactly ONE table C != F. When C and F are connected by a single
        unambiguous join path, the qualifying-C key set is pushed onto F through a chain of TREATAS
        -- one hop per edge -- so the aggregate is a self-contained scalar whose only free table is F.

        Path selection (else -> ``None`` -> the caller keeps the honest stub):
          * a UNIQUE DIRECT relationship C<->F -> the single-hop path ``[C, F]`` (the v1.43.0 form,
            byte-identical); ``>=2`` direct rels -> stub (ambiguous multi-key join, never guessed);
          * otherwise a UNIQUE simple multi-hop path C..F (``_unique_countd_path``) -- a Case-hub-style
            bridge. 0 paths (disconnected islands) or ``>=2`` simple paths (ambiguous) -> stub.

        On success ``tables_used`` is reset IN PLACE (to keep the alias the entry points read after
        parse) to ``tables_before | {F}``: every intermediate hop table lives only inside the filter
        arguments, so F is the sole free table -- the top-level cross-table guard passes for this
        isolated term while a genuinely cross-table OUTER combination still stubs.
        """
        if len(cond_tables) != 1:
            return None
        c_table = next(iter(cond_tables))
        if c_table == f_table:
            return None
        direct = self._direct_relationships(c_table, f_table)
        if len(direct) == 1:
            path, edges = [c_table, f_table], [direct[0]]
        elif len(direct) >= 2:
            return None  # ambiguous multi-key direct join -- never guess the key pair
        else:
            found = self._unique_countd_path(c_table, f_table)
            if found is None:
                return None
            path, edges = found
        # Mutate in place (do NOT rebind): the *_typed entry point reads this same set object after
        # parse to run the len(tables_used) > 1 guard; rebinding would break the alias and stub.
        self.tables_used.clear()
        self.tables_used.update(tables_before)
        self.tables_used.add(f_table)
        return (self._chained_treatas_countd(path, edges, f_col, cond[0]), "number")

    def _unique_countd_path(self, c_table, f_table):
        """Return ``(path, edges)`` for the UNIQUE simple join path C..F, else ``None`` (stub).

        ``path`` is ``[C, ..., F]`` (distinct tables); ``edges[i]`` is the ``(key_on_path[i],
        key_on_path[i+1])`` pair of the single relationship joining consecutive tables. Reads the
        undirected ``related_tables`` adjacency (build_table_adjacency).

        Fail-closed gates (any -> ``None``):
          * enumerates simple paths (no repeated table) and returns ``None`` the instant a SECOND
            path is found -- 2+ paths mean the join is ambiguous;
          * a ``conformed_hubs`` table (e.g. the generated ``Date`` calendar) is skipped as a TRANSIT
            node, so a spurious same-calendar-date co-occurrence path (SD -> Date -> PE) never counts
            toward ambiguity nor is ever emitted (C and F are entities, never a hub, so a real FK path
            is never removed);
          * a visit budget (``_COUNTD_MAX_EXPLORE`` node expansions) so a pathological graph fails
            closed instead of hanging;
          * the unique path must be at most ``_COUNTD_MAX_HOPS`` edges (a deeper chain is left a stub);
          * every edge on the path must have EXACTLY ONE relationship key-pair (a parallel/multi-key
            edge is ambiguous).

        The ambiguity search itself is NOT depth-capped (only the emitted path is), so a second
        simple path beyond the hop cap is still detected and correctly forces a stub.
        """
        return _unique_relationship_path(c_table, f_table, self.related_tables, self.conformed_hubs)

    def _chained_treatas_countd(self, path, edges, f_col, cond_dax):
        """Fold a chain of TREATAS along ``path`` (>=1 edge) for a cross-table COUNTD(IF ...).

        ``edges[i] = (a_i, b_i)`` where ``a_i`` is the join key on ``path[i]`` and ``b_i`` the key on
        ``path[i+1]``. Innermost is the qualifying-C key set (``FILTER(C, cond)``); each intermediate
        table bridges its incoming key set onto its outgoing key via TREATAS; the last set is treated
        onto F's join key and DISTINCTCOUNTNOBLANK counts the field. The single-edge fold is
        byte-identical to the v1.43.0 direct-relationship form.
        """
        c_table, f_table = path[0], path[-1]
        a0 = edges[0][0]
        # innermost: the C keys whose rows satisfy the condition
        keyset = (f"CALCULATETABLE(VALUES({_dax_table(c_table)}{_dax_col(a0)}), "
                  f"FILTER({_dax_table(c_table)}, {cond_dax}))")
        # each intermediate hub: push the incoming key set onto this table, read its outgoing key
        for i in range(1, len(path) - 1):
            hub = path[i]
            in_key = edges[i - 1][1]       # key on hub joining the previous table
            out_key = edges[i][0]          # key on hub joining the next table
            keyset = (f"CALCULATETABLE(VALUES({_dax_table(hub)}{_dax_col(out_key)}), "
                      f"TREATAS({keyset}, {_dax_table(hub)}{_dax_col(in_key)}))")
        f_key = edges[-1][1]               # key on F joining the last hub (or C, single hop)
        return (f"COALESCE(CALCULATE(DISTINCTCOUNTNOBLANK({_dax_table(f_table)}{_dax_col(f_col)}), "
                f"TREATAS({keyset}, {_dax_table(f_table)}{_dax_col(f_key)})), 0)")

    def _reachable_grain_tables(self, f_table):
        # The set of tables reachable from ``f_table`` by a UNIQUE directed child->parent (M:1)
        # FK->PK path (plus ``f_table`` itself). A cross-table FIXED-LOD grain dimension is only
        # resolvable/faithful when it lives on such a table -- each fact row maps to exactly one
        # parent row, so RELATED(parent[col]) is single-valued. Used to fact-anchor an otherwise
        # ambiguous grain caption (e.g. [Contact ID]) via the resolver's resolve_in_tables primitive.
        reachable = {f_table}
        for d in (self.related_tables or {}):
            if d != f_table and self._related_grain_path(f_table, d) is not None:
                reachable.add(d)
        return reachable

    def _related_grain_path(self, f_table, d_table):
        # The UNIQUE directed child->parent (M:1) key path from fact ``f_table`` up to ``d_table``, as
        # [f_table, ..., d_table], or None when there is no such path, MORE than one (ambiguous), or it
        # exceeds _COUNTD_MAX_HOPS. Only edges whose NEIGHBOR side is PK-like and whose CURRENT side is
        # NOT (a genuine FK->PK child->parent) are walked, so the search climbs the many-to-one chain
        # and each RELATED() hop is single-valued. The destination is captured but NOT pushed, so every
        # simple path ending at d_table is enumerated and a SECOND one forces None (fail closed). A
        # dense/cyclic graph bails to None after _COUNTD_MAX_EXPLORE node expansions.
        if f_table == d_table:
            return None
        adj = self.related_tables or {}
        found = None
        budget = _COUNTD_MAX_EXPLORE
        stack = [(f_table, (f_table,), frozenset((f_table,)))]
        while stack:
            node, tpath, visited = stack.pop()
            budget -= 1
            if budget <= 0:
                return None
            for neighbor, this_col, neighbor_col in adj.get(node, ()):
                if not (_is_pk_like(neighbor, neighbor_col) and not _is_pk_like(node, this_col)):
                    continue  # keep ONLY a child->parent FK->PK edge (climb the M:1 chain)
                if neighbor == d_table:
                    if found is not None:
                        return None  # a 2nd distinct path -> ambiguous grain, fail closed
                    found = tpath + (d_table,)
                elif neighbor not in visited:
                    stack.append((neighbor, tpath + (neighbor,), visited | {neighbor}))
        if found is None:
            return None
        if len(found) - 1 > _COUNTD_MAX_HOPS:
            return None
        return list(found)

    def _resolve_xgrain(self, raw_caps, f_table):
        # Resolve each cross-table FIXED-LOD grain caption to a (kind, table, col) triple for the emit:
        # 'local' when it resolves onto the fact itself, 'related' when it resolves onto a table reached
        # by a unique M:1 path from the fact (so RELATED is single-valued). A caption that resolves
        # nowhere -- even via the fact-anchored resolve_in_tables over the reachable set -- or onto an
        # unreachable/non-M:1 table fails closed, so the caller keeps the honest stub.
        reachable = self._reachable_grain_tables(f_table)
        resolve_in = getattr(self.resolver, "resolve_in_tables", None)
        out = []
        for v in raw_caps:
            r = self.resolver(v)
            if r is None:
                if resolve_in is None:
                    raise _CalcError(f"unresolved/ambiguous LOD dimension [{v}]")
                r = resolve_in(v, reachable)
                if r is None:
                    raise _CalcError(f"unresolved/ambiguous LOD dimension [{v}]")
            d_table, d_col = r[0], r[1]
            if d_table == f_table:
                out.append(("local", d_table, d_col))
            else:
                path = self._related_grain_path(f_table, d_table)
                if path is None:
                    raise _CalcError("cross-table LOD dimensions not supported")
                out.append(("related", d_table, d_col))
        return out

    def _percentile(self):
        # PERCENTILE([field], n) -> PERCENTILE.INC('T'[field], n). Aggregation over a single
        # numeric field; n (the 0..1 fraction) must be numeric. A non-numeric field or a bare
        # row-level / aggregated first argument falls back.
        self._next()  # PERCENTILE
        self._expect_op("(")
        k, v = self._peek()
        if k == "qfield":
            self._qualified_ref(v)  # specific "(unmodeled)" reason instead of the generic one
        if k != "field":
            raise _CalcError("PERCENTILE first argument must be a single bare [field]")
        self._next()
        self._expect_op(",")
        n = self._expect_number(self._expr())
        self._expect_op(")")
        resolved = self.resolver(v)
        if resolved is None:
            raise _CalcError(f"unresolved/ambiguous field [{v}]")
        table, col, tmdl_type = resolved
        if tmdl_type not in _NUMERIC_TYPES:
            raise _CalcError(f"PERCENTILE requires a numeric field, got {tmdl_type} for [{v}]")
        self.tables_used.add(table)
        return (f"PERCENTILE.INC({_dax_table(table)}{_dax_col(col)}, {n[0]})", "number")

    def _attr(self):
        # ATTR([field]) -> IF(HASONEVALUE('T'[col]), VALUES('T'[col]), "*"). Tableau ATTR returns
        # the field's value when it is unique within the partition, otherwise the literal "*"
        # sentinel -- exactly the HASONEVALUE/VALUES idiom. Only a single bare [field] is supported;
        # an expression or qualified/parameter reference falls back.
        self._next()  # ATTR
        self._expect_op("(")
        k, v = self._peek()
        if k == "op" and v == "{":
            # ATTR({ EXCLUDE ... }): an EXCLUDE LOD is strictly coarser than the view grain, so it
            # is constant within every mark's group; Tableau wraps it in ATTR() solely to satisfy
            # its aggregate-mixing rule (`AVG(Sales) - ATTR({ EXCLUDE ... })`). If the inner LOD
            # cannot translate, preserve the standing ATTR refusal reason.
            nxt = self._peek_at(1)
            if nxt[0] == "id" and nxt[1].upper() == "EXCLUDE":
                try:
                    node = self._fixed_lod_bare()
                    self._expect_op(")")
                    return node
                except _CalcError:
                    raise _CalcError("ATTR supports only a single bare [field]")
        if k == "qfield":
            self._qualified_ref(v)  # specific "(unmodeled)" reason instead of the generic one
        if k != "field":
            raise _CalcError("ATTR supports only a single bare [field]")
        self._next()
        self._expect_op(")")
        resolved = self.resolver(v)
        if resolved is None:
            raise _CalcError(f"unresolved/ambiguous field [{v}]")
        table, col, tmdl_type = resolved
        self.tables_used.add(table)
        ref = f"{_dax_table(table)}{_dax_col(col)}"
        dtype = _DTYPE_BY_TMDL.get(tmdl_type, "text")
        return (f'IF(HASONEVALUE({ref}), VALUES({ref}), "*")', dtype)

    def _group_concat(self):
        # GROUP_CONCAT([field][, sep]) -> CONCATENATEX('T', 'T'[col], sep). Tableau's GROUP_CONCAT
        # (an "Additional" pass-through to the source's GROUP_CONCAT/STRING_AGG) concatenates EVERY
        # value in the partition -- duplicates INCLUDED -- comma-joined by default, in an order that
        # is unspecified in BOTH engines. CONCATENATEX over the base table reproduces that exact
        # contract (dup-inclusive, order not guaranteed). Only a single bare [field] first argument
        # is supported; an optional second argument overrides the separator.
        self._next()  # GROUP_CONCAT
        self._expect_op("(")
        k, v = self._peek()
        if k == "qfield":
            self._qualified_ref(v)  # specific "(unmodeled)" reason instead of the generic one
        if k != "field":
            raise _CalcError("GROUP_CONCAT supports only a single bare [field]")
        self._next()
        sep = _dax_string(",")
        if self._peek() == ("op", ","):
            self._next()
            sep = self._expect_text(self._expr())[0]
        self._expect_op(")")
        resolved = self.resolver(v)
        if resolved is None:
            raise _CalcError(f"unresolved/ambiguous field [{v}]")
        table, col, _tmdl_type = resolved
        self.tables_used.add(table)
        ref = f"{_dax_table(table)}{_dax_col(col)}"
        return (f"CONCATENATEX({_dax_table(table)}, {ref}, {sep})", "text")

    def _corr_covar(self, name):
        # CORR / COVAR / COVARP ([x], [y]) -> the standard SUMX covariance/correlation identities
        # over the two columns' shared base table, excluding rows where EITHER value is BLANK
        # (Tableau drops a pair when either side is NULL); the means are taken over the same
        # surviving pairs. With s = SUMX(_t, (x - mean_x) * (y - mean_y)) and n = COUNTROWS(_t):
        #   COVARP = s / n            (population covariance)
        #   COVAR  = s / (n - 1)      (sample covariance)
        #   CORR   = s / SQRT(SUMX(_t,(x-mean_x)^2) * SUMX(_t,(y-mean_y)^2))   (Pearson r)
        # DIVIDE makes the degenerate frames (n<=1 sample, zero-variance r) return BLANK, matching
        # Tableau's NULL there. Only two bare NUMERIC [field] arguments on the SAME model table are
        # supported; an expression / qualified ref / parameter / cross-table pair falls back.
        self._next()  # CORR / COVAR / COVARP
        self._expect_op("(")
        cols = []
        for i in range(2):
            if i:
                self._expect_op(",")
            k, v = self._peek()
            if k == "qfield":
                self._qualified_ref(v)  # specific "(unmodeled)" reason instead of the generic one
            if k != "field":
                raise _CalcError(f"{name} supports only two bare [field] arguments")
            self._next()
            resolved = self.resolver(v)
            if resolved is None:
                raise _CalcError(f"unresolved/ambiguous field [{v}]")
            t, c, tmdl_type = resolved
            if tmdl_type not in _NUMERIC_TYPES:
                raise _CalcError(f"{name} requires numeric fields, got {tmdl_type} for [{v}]")
            cols.append((t, c))
        self._expect_op(")")
        (tx, cx), (ty, cy) = cols
        if tx != ty:
            raise _CalcError(f"{name} requires both fields on the same table")
        self.tables_used.add(tx)
        tbl = _dax_table(tx)
        xd = f"{tbl}{_dax_col(cx)}"
        yd = f"{tbl}{_dax_col(cy)}"
        prefix = (
            f"VAR _t = FILTER({tbl}, NOT ISBLANK({xd}) && NOT ISBLANK({yd})) "
            f"VAR _mx = AVERAGEX(_t, {xd}) "
            f"VAR _my = AVERAGEX(_t, {yd}) "
            f"VAR _sxy = SUMX(_t, ({xd} - _mx) * ({yd} - _my)) "
        )
        if name == "CORR":
            body = (
                f"VAR _sxx = SUMX(_t, ({xd} - _mx) * ({xd} - _mx)) "
                f"VAR _syy = SUMX(_t, ({yd} - _my) * ({yd} - _my)) "
                f"RETURN DIVIDE(_sxy, SQRT(_sxx * _syy))"
            )
        elif name == "COVAR":
            body = "VAR _n = COUNTROWS(_t) RETURN DIVIDE(_sxy, _n - 1)"
        else:  # COVARP
            body = "VAR _n = COUNTROWS(_t) RETURN DIVIDE(_sxy, _n)"
        return (f"({prefix}{body})", "number")

    # ----- Row-level (calculated-column) constructs; reachable only in mode="column" -----

    def _row_field(self):
        # A bare [field] in column context resolves to 'Table'[Col] (in measure context this
        # token raises -> fallback). The single table is tracked so the caller can bind the
        # calculated column to it; a row-level calc spanning >1 table falls back upstream.
        _, cap = self._next()
        resolved = self.resolver(cap)
        if resolved is None:
            # Tableau's stock [Number of Records] is a synthetic 1-per-row field -> the constant 1
            # at row level (fail-safe: reached only when it names no real model column above).
            if _is_number_of_records(cap):
                return ("1", "number")
            # A bare reference to a dimension calc the model did NOT emit as a real column -- e.g. a
            # parameter-driven date-window boolean the column path stubbed, or a parameter-only date
            # anchor (no param_resolver in column mode, by design). Inline its body here (parsed
            # row-level) so the consuming measure can translate; fail closed to the original raise
            # when it can't be inlined faithfully.
            inlined = self._try_inline_calc(cap)
            if inlined is not None:
                return inlined
            raise _CalcError(f"unresolved/ambiguous field [{cap}]")
        if (isinstance(resolved, tuple) and len(resolved) == 3
                and resolved[0] == _INLINE_REF_SENTINEL):
            # A ROW-INVARIANT foundation calc (zero physical tables) referenced by this row-level
            # calc: inline its already-rendered body instead of a 'Table'[Column] reference. The
            # value is constant per row, so the parenthesized body is faithful in this row context;
            # it adds NO table to tables_used (a row-invariant calc has no home table), so the
            # dependent's home collapses to its OTHER field's table -- letting a calc like
            # ``DATEDIFF('year',[Birthdate],[Today])`` register as a single-home column.
            _, inline_dax, tmdl_type = resolved
            dtype = _DTYPE_BY_TMDL.get(tmdl_type)
            if dtype is None:
                raise _CalcError(f"unsupported field type {tmdl_type} for [{cap}]")
            return (f"({inline_dax})", dtype)
        table, col, tmdl_type = resolved
        dtype = _DTYPE_BY_TMDL.get(tmdl_type)
        if dtype is None:
            raise _CalcError(f"unsupported field type {tmdl_type} for [{cap}]")
        wrap = self.related_wrap.get(table)
        if wrap is not None:
            # This field lives on a FOREIGN table related to the calc's home table by a direct
            # FK->PK edge. When the relationship is an active M:1 (`related_m2o`), emit RELATED()
            # which never triggers implicit context transition on the home table (preventing
            # VertiPaq circular dependency errors when >=2 calculated columns on the same table
            # look up related columns). Otherwise fall back to LOOKUPVALUE().
            f_pk, home, h_fk = wrap
            self.tables_used.add(home)
            if table in self.related_m2o:
                return (f"RELATED({_dax_table(table)}{_dax_col(col)})", dtype)
            return (
                f"LOOKUPVALUE({_dax_table(table)}{_dax_col(col)}, "
                f"{_dax_table(table)}{_dax_col(f_pk)}, {_dax_table(home)}{_dax_col(h_fk)})",
                dtype,
            )
        self.tables_used.add(table)
        self.cols_used.add((table, col))
        return (f"{_dax_table(table)}{_dax_col(col)}", dtype)

    def _try_inline_calc(self, cap):
        # Inline a referenced dimension calc's BODY at row level so a MEASURE consuming a stubbed
        # dimension calc -- e.g. a parameter-driven date-window filter used inside a COUNTD(IF ...),
        # or a parameter-only date anchor compared against a date column -- can translate. Returns
        # (dax, dtype) only when the referenced calc parses in COLUMN mode as a single, fully-consumed
        # expression that is EITHER a pure boolean (safe as a filter predicate) OR row-invariant
        # (constant per row, so faithful anywhere); None otherwise (fail closed).
        key = (cap or "").strip().lower()
        formula = self.inline_calcs.get(key)
        if not formula:
            return None
        if key in self._inline_stack:
            return None  # cycle: the calc (transitively) references itself
        try:
            toks = _tokenize(formula)
        except _CalcError:
            return None
        # Nested parser sharing this parser's resolvers/param_resolver. Its tables land in a FRESH
        # set so row-invariance is measurable in ISOLATION -- comparing against the caller's set
        # cannot detect it, because the referenced table is usually already in use by the consuming
        # formula. The set is merged back unconditionally in the ``finally`` below, which reproduces
        # the historical shared-set behavior exactly (a cross-table inline still trips the consumer's
        # single-table guard, e.g. _countd_if, and a partial parse still contributes what it touched).
        sub_tables = set()
        sub = _Parser(toks, self.resolver, sub_tables, mode="column",
                      param_resolver=self.param_resolver, measure_refs=self.measure_refs,
                      known_tables=self.known_tables, inline_calcs=self.inline_calcs,
                      column_ref_keys=self.column_ref_keys)
        sub._inline_stack = self._inline_stack | {key}
        try:
            try:
                node = sub._expr()
            except _CalcError:
                return None
            if sub.pos != len(sub.toks):
                return None  # trailing tokens -> not a single clean expression
            if node[1] == "bool":
                return (f"({node[0]})", "bool")
            # Non-boolean body: safe to inline when (a) ROW-INVARIANT (zero physical tables, e.g.
            # MAKEDATE constants or parameter-only anchors) OR (b) we are already inside a live
            # parameter-aware query-time context (e.g. a MEASURE's FILTER/SUMX iterator where
            # `self.param_resolver` is active) and the referenced dim calc stays on <=1 table
            # (e.g. `Pipeline Review - DONE - Cat 1` splitting a parameter-driven key column).
            if not sub_tables or (self.param_resolver is not None and len(sub_tables) <= 1 and node[1] == "text"):
                return (f"({node[0]})", node[1])
            return None
        finally:
            self.tables_used.update(sub_tables)

    def _qualified_ref(self, parts, *, allow_param=False):
        # Tableau qualified reference [A].[B] (parameter, datasource-qualified, or blend field).
        # A value/what-if PARAMETER resolves to its SELECTEDVALUE measure -- a scalar, model-global
        # ref deliberately NOT registered in tables_used so the host expression stays single-table.
        # Only the SCALAR position (``_primary``) passes ``allow_param``; the other call sites
        # invoke this purely for its specific "(unmodeled)" raise (a param can't be aggregated or
        # used row-level), so they must keep failing even when a param_resolver is present.
        # Everything else stays an explicit "(unmodeled)" fallback so the caller keeps the stub.
        pretty = ".".join(f"[{p}]" for p in parts)
        if parts and parts[0].strip().lower() == "parameters":
            if allow_param and self.param_resolver and len(parts) >= 2:
                ref, pdtype = self._resolve_param(parts[1])
                if ref:
                    return ref, pdtype
            raise _CalcError(f"parameter reference {pretty} (unmodeled)")
        # A DATASOURCE-qualified reference -- ``[federated.<hash>].[Sales Target]`` -- names a field
        # in ANOTHER Tableau datasource, i.e. a data BLEND. Say so, and say whether the field
        # actually landed, because "(unmodeled)" is wrong when it did: reported on Superstore against
        # a field sitting in the model as ``Sheet1[Sales_Target]`` with 4,603 rows (issue #101). The
        # calc still stubs -- a blend is a composite-key link across two tables Power BI has no
        # relationship between, so translating it would return one table's grand total, which renders
        # perfectly and is wrong -- but the reason now names the remedy instead of denying the data.
        if len(parts) >= 2 and self.resolver:
            try:
                hit = self.resolver(parts[-1])
            except Exception:
                hit = None
            if hit:
                raise _CalcError(
                    f"blended reference {pretty} -> '{hit[0]}'[{hit[1]}]: the field IS modelled, but "
                    f"it lives in a datasource Tableau BLENDS with this one, and the two tables have "
                    f"no relationship -- add one (or a COMBINEVALUES key on both) and re-run")
        raise _CalcError(f"qualified reference {pretty} (unmodeled)")

    def _row_fn(self, name):
        if name in _STRING_FNS:
            return self._string_fn(name)
        if name in _CAST_FNS:
            return self._cast_fn(name)
        return self._date_fn(name)

    def _string_fn(self, name):
        self._next()  # function name
        self._expect_op("(")
        if name == "SPLIT":
            # Fast-path delimiter check BEFORE parsing arg 1 so non-pipe SPLIT (e.g.
            # `SPLIT([City], '-', 1)` in measure or column mode) fails closed with the
            # canonical `unsupported function SPLIT` reason rather than a mode error on arg 1.
            depth = 0
            comma_idx = None
            for i in range(self.pos, len(self.toks)):
                tk = self.toks[i]
                if tk == ("op", "("):
                    depth += 1
                elif tk == ("op", ")"):
                    if depth == 0:
                        break
                    depth -= 1
                elif tk == ("op", ",") and depth == 0:
                    comma_idx = i
                    break
            if (comma_idx is None or comma_idx + 1 >= len(self.toks)
                    or self.toks[comma_idx + 1] != ("str", "|")):
                raise _CalcError("unsupported function SPLIT")
        if name == "SPACE":
            # Tableau SPACE(n) = n spaces -> DAX REPT(" ", n) (its operand is numeric, not text).
            n = self._expect_number(self._expr())
            self._expect_op(")")
            return ('REPT(" ", ' + n[0] + ")", "text")
        if name == "CHAR":
            # Tableau CHAR(n) returns the character for code point n -> DAX UNICHAR(n) (matches
            # over the ASCII range Tableau's CHAR covers; operand is numeric).
            n = self._expect_number(self._expr())
            self._expect_op(")")
            return (f"UNICHAR({n[0]})", "text")
        s = self._expect_text(self._expr())
        if name == "LEN":
            self._expect_op(")")
            return (f"LEN({s[0]})", "number")
        if name in ("UPPER", "LOWER"):
            self._expect_op(")")
            return (f"{name}({s[0]})", "text")
        if name == "PROPER":
            # Title-case each word; DAX PROPER matches Tableau PROPER exactly.
            self._expect_op(")")
            return (f"PROPER({s[0]})", "text")
        if name == "ASCII":
            # Tableau ASCII(s) = code of the first character -> DAX UNICODE(s) (identical over the
            # ASCII range; UNICODE returns the code point of the first char).
            self._expect_op(")")
            return (f"UNICODE({s[0]})", "number")
        if name in ("LEFT", "RIGHT"):
            self._expect_op(",")
            n = self._expect_number(self._expr())
            self._expect_op(")")
            return (f"{name}({s[0]}, {n[0]})", "text")
        if name == "MID":
            self._expect_op(",")
            start = self._expect_number(self._expr())
            if self._peek() == ("op", ","):
                self._next()
                length = self._expect_number(self._expr())
                self._expect_op(")")
                return (f"MID({s[0]}, {start[0]}, {length[0]})", "text")
            self._expect_op(")")
            # Tableau 2-arg MID runs to the end of the string; DAX MID needs a length.
            return (f"MID({s[0]}, {start[0]}, LEN({s[0]}))", "text")
        if name == "REPLACE":
            self._expect_op(",")
            old = self._expect_text(self._expr())
            self._expect_op(",")
            new = self._expect_text(self._expr())
            self._expect_op(")")
            return (f"SUBSTITUTE({s[0]}, {old[0]}, {new[0]})", "text")
        if name == "CONTAINS":
            self._expect_op(",")
            sub = self._expect_text(self._expr())
            self._expect_op(")")
            # CONTAINSSTRINGEXACT is the case-SENSITIVE form (Tableau CONTAINS is case-sensitive;
            # plain CONTAINSSTRING is case-insensitive and would change results).
            return (f"CONTAINSSTRINGEXACT({s[0]}, {sub[0]})", "bool")
        if name in ("STARTSWITH", "ENDSWITH"):
            self._expect_op(",")
            sub = self._expect_text(self._expr())
            self._expect_op(")")
            side = "LEFT" if name == "STARTSWITH" else "RIGHT"
            # EXACT keeps the prefix/suffix test case-sensitive, matching Tableau.
            return (f"EXACT({side}({s[0]}, LEN({sub[0]})), {sub[0]})", "bool")
        if name == "FIND":
            self._expect_op(",")
            sub = self._expect_text(self._expr())
            start = ("1", "number")
            if self._peek() == ("op", ","):
                self._next()
                start = self._expect_number(self._expr())
            self._expect_op(")")
            # DAX FIND(find, within, start, NotFound) is case-sensitive and returns 0 when the
            # substring is absent -- matching Tableau FIND's case-sensitivity and 0 sentinel.
            return (f"FIND({sub[0]}, {s[0]}, {start[0]}, 0)", "number")
        if name == "SPLIT":
            # Pipe-delimited SPLIT(s, "|", k) with constant non-zero integer token number k.
            # Non-pipe delimiters (e.g. ",", "-") fail closed with `unsupported function SPLIT`
            # because arbitrary strings may contain unescaped delimiters or pipes; pipe ("|") is
            # Tableau's canonical "key|label" delimiter (and DAX's native path delimiter), and
            # padding each "|" to MAX(LEN(s), 1) spaces guarantees every token k lies strictly
            # inside [(k-1)*n + 1, k*n] without failing on empty tokens ("a||b") or out-of-range k.
            self._expect_op(",")
            dk, dv = self._peek()
            if dk != "str" or dv != "|":
                raise _CalcError("unsupported function SPLIT")
            self._next()
            self._expect_op(",")
            neg = False
            if self._peek() == ("op", "-"):
                neg = True
                self._next()
            tk, tv = self._peek()
            if tk != "num" or "." in str(tv):
                raise _CalcError("unsupported function SPLIT")
            self._next()
            self._expect_op(")")
            k_val = -int(tv) if neg else int(tv)
            if k_val == 0:
                raise _CalcError("unsupported function SPLIT")
            if k_val > 0:
                start_expr = "1" if k_val == 1 else f"{k_val - 1} * __n + 1"
                return (
                    f'(VAR __s = {s[0]} VAR __n = MAX(LEN(__s), 1) '
                    f'RETURN IF(ISBLANK(__s), BLANK(), '
                    f'TRIM(MID(SUBSTITUTE(__s, "|", REPT(" ", __n)), {start_expr}, __n))))',
                    "text",
                )
            return (
                f'(VAR __s = {s[0]} VAR __n = MAX(LEN(__s), 1) '
                f'VAR __cnt = LEN(__s) - LEN(SUBSTITUTE(__s, "|", "")) + 1 '
                f'VAR __pos = __cnt + ({k_val}) + 1 '
                f'RETURN IF(ISBLANK(__s), BLANK(), IF(__pos < 1, "", '
                f'TRIM(MID(SUBSTITUTE(__s, "|", REPT(" ", __n)), (__pos - 1) * __n + 1, __n)))))',
                "text",
            )
        raise _CalcError(f"unsupported string function {name}")

    def _cast_fn(self, name):
        self._next()  # INT / FLOAT / STR
        self._expect_op("(")
        if name == "STR":
            x = self._expr()
            self._expect_op(")")
            if x[1] == "text":
                return x
            # CONVERT(x, STRING) preserves BLANK() (verified on Analysis Services) and converts
            # numbers, dates, and booleans to text without coercing BLANK() to "0" or "".
            return (f"CONVERT({x[0]}, STRING)", "text")
        arg_start = self.pos
        raw_x = self._expr()
        arg_end = self.pos
        self._expect_op(")")
        if raw_x[1] == "text":
            # Allow INT/FLOAT over computed numeric-text expressions (SPLIT, parameter readers,
            # string literals, or calculated columns like `"1".."5"`), while keeping bare raw
            # physical text columns (e.g. `INT([Region])`) fail-closed.
            is_raw_physical = (
                arg_end == arg_start + 1
                and self.toks[arg_start][0] in ("field", "id")
                and (self.toks[arg_start][1] or "").strip().lower() not in self.column_ref_keys
                and (self.toks[arg_start][1] or "").strip().lower() not in self.inline_calcs
            )
            if not is_raw_physical:
                inner = "TRUNC(VALUE(__t))" if name == "INT" else "VALUE(__t)"
                return (
                    f'(VAR __t = {raw_x[0]} RETURN IF(ISBLANK(__t) || __t = "", BLANK(), '
                    f'IFERROR({inner}, BLANK())))',
                    "number",
                )
        x = self._expect_number(raw_x)
        if name == "INT":
            # Tableau INT truncates toward zero; DAX INT() floors toward -inf, so TRUNC is the
            # faithful mapping (they differ for negative values).
            return (f"TRUNC({x[0]})", "number")
        return (f"CONVERT({x[0]}, DOUBLE)", "number")  # FLOAT

    def _part_literal(self):
        k, v = self._peek()
        if k != "str":
            raise _CalcError("date part must be a string literal")
        self._next()
        return v.lower()

    def _date_fn(self, name):
        self._next()  # function name
        self._expect_op("(")
        if name in ("TODAY", "NOW"):
            self._expect_op(")")
            return (f"{name}()", "date")
        if name in ("YEAR", "MONTH", "DAY", "QUARTER"):
            d = self._expect_date(self._expr())
            self._expect_op(")")
            return (f"{name}({d[0]})", "number")
        if name == "WEEK":
            # Tableau WEEK(date) = week-of-year using the datasource's week-start (default Sunday)
            # -> DAX WEEKNUM(d, 1) (return-type 1 = week begins Sunday, week 1 contains Jan 1): the
            # faithful default mapping (mirrors ISOWEEK -> WEEKNUM(d, 21) for the Monday/ISO case).
            d = self._expect_date(self._expr())
            self._expect_op(")")
            return (f"WEEKNUM({d[0]}, 1)", "number")
        if name == "ISOWEEK":
            # ISO-8601 week number -> DAX WEEKNUM(d, 21) (return-type 21 = ISO, Monday-start).
            d = self._expect_date(self._expr())
            self._expect_op(")")
            return (f"WEEKNUM({d[0]}, 21)", "number")
        if name == "ISOWEEKDAY":
            # ISO weekday (Monday=1 .. Sunday=7) -> DAX WEEKDAY(d, 2).
            d = self._expect_date(self._expr())
            self._expect_op(")")
            return (f"WEEKDAY({d[0]}, 2)", "number")
        # MAKETIME / MAKEDATETIME deliberately fall back: DAX TIME uses a different epoch date than
        # Tableau's, and MAKEDATETIME's argument forms vary across Tableau versions -- neither is
        # provably faithful here, so they route to the Tier-1 handoff instead of emitting risky DAX.
        if name == "DATE":
            # Tableau DATE(x) casts to a date and strips any time-of-day component.
            x = self._expect_date(self._expr())
            self._expect_op(")")
            return (f"DATE(YEAR({x[0]}), MONTH({x[0]}), DAY({x[0]}))", "date")
        if name == "MAKEDATE":
            # Tableau MAKEDATE(year, month, day) -> DAX DATE(year, month, day): an exact,
            # culture-independent mapping (all three operands must be numeric).
            y = self._expect_number(self._expr())
            self._expect_op(",")
            m = self._expect_number(self._expr())
            self._expect_op(",")
            d = self._expect_number(self._expr())
            self._expect_op(")")
            return (f"DATE({y[0]}, {m[0]}, {d[0]})", "date")
        if name == "DATEPARSE":
            # Tableau DATEPARSE(format_literal, string_expr) for deterministic fixed-width
            # patterns -> validated DAX date parse returning BLANK() on malformed strings,
            # non-numeric components, wrong delimiters, or calendar rollovers (e.g. Feb 31).
            fk, fv = self._peek()
            if fk != "str":
                raise _CalcError("DATEPARSE format must be a string literal")
            self._next()
            fmt_norm = (fv or "").strip().lower()
            offsets = _DATEPARSE_FIXED_FORMATS.get(fmt_norm)
            if offsets is None:
                raise _CalcError(f"unsupported function DATEPARSE (format {fv!r})")
            self._expect_op(",")
            s = self._expect_text(self._expr())
            self._expect_op(")")
            yp, mp, dp = offsets
            exp_len = len(fmt_norm)
            sep_checks = [
                f'MID(__s, {idx + 1}, 1) = "{ch}"'
                for idx, ch in enumerate(fmt_norm)
                if ch not in ("y", "m", "d")
            ]
            cond_parts = [f"LEN(__s) = {exp_len}"] + sep_checks + [
                "__y >= 1", "__y = INT(__y)",
                "__m >= 1", "__m <= 12", "__m = INT(__m)",
                "__d >= 1", "__d <= 31", "__d = INT(__d)",
            ]
            cond_expr = " && ".join(cond_parts)
            return (
                f"VAR __s = {s[0]} "
                f"VAR __y = IFERROR(VALUE(MID(__s, {yp}, 4)), -1) "
                f"VAR __m = IFERROR(VALUE(MID(__s, {mp}, 2)), -1) "
                f"VAR __d = IFERROR(VALUE(MID(__s, {dp}, 2)), -1) "
                f"VAR __dt = IF({cond_expr}, DATE(__y, __m, __d), BLANK()) "
                f"RETURN IF(NOT ISBLANK(__dt) && YEAR(__dt) = __y && MONTH(__dt) = __m && DAY(__dt) = __d, __dt, BLANK())",
                "date",
            )
        if name == "DATEPART":
            part = self._part_literal()
            self._expect_op(",")
            d = self._expect_date(self._expr())
            self._expect_op(")")
            fn = _DATEPART_FN.get(part)
            if fn is None:
                raise _CalcError(f"unsupported DATEPART part {part!r}")
            return (f"{fn}({d[0]})", "number")
        if name == "DATEADD":
            part = self._part_literal()
            self._expect_op(",")
            n = self._expect_number(self._expr())
            self._expect_op(",")
            d = self._expect_date(self._expr())
            self._expect_op(")")
            return (self._dateadd_emit(part, n[0], d[0]), "date")
        if name == "DATEDIFF":
            part = self._part_literal()
            self._expect_op(",")
            d1 = self._expect_date(self._expr())
            self._expect_op(",")
            d2 = self._expect_date(self._expr())
            self._expect_op(")")
            unit = _DATEDIFF_UNITS.get(part)
            if unit is None:
                raise _CalcError(f"unsupported DATEDIFF part {part!r}")
            # Tableau DATEDIFF('part', start, end) -> DAX DATEDIFF(start, end, UNIT) (args reorder).
            return (f"DATEDIFF({d1[0]}, {d2[0]}, {unit})", "number")
        if name == "DATETRUNC":
            part = self._part_literal()
            self._expect_op(",")
            d = self._expect_date(self._expr())
            self._expect_op(")")
            return (self._datetrunc_emit(part, d[0]), "date")
        if name == "DATENAME":
            # DATENAME('part', d[, start_of_week]) -> FORMAT(d, <token>) for the name-valued parts.
            part = self._part_literal()
            self._expect_op(",")
            d = self._expect_date(self._expr())
            if self._peek() == ("op", ","):
                # An explicit start_of_week argument cannot be honored faithfully -> fall back.
                raise _CalcError("DATENAME with a start_of_week argument is not supported")
            self._expect_op(")")
            fmt = _DATENAME_FORMAT.get(part)
            if fmt is None:
                raise _CalcError(f"unsupported DATENAME part {part!r}")
            return (f'FORMAT({d[0]}, "{fmt}")', "text")
        if name == "ISOYEAR":
            # ISO-8601 week-numbering year: the calendar year of the Thursday of d's ISO week,
            # YEAR(d + 4 - ISOWEEKDAY(d)) with ISOWEEKDAY = WEEKDAY(d, 2) (Mon=1 .. Sun=7).
            d = self._expect_date(self._expr())
            self._expect_op(")")
            return (f"YEAR({d[0]} + 4 - WEEKDAY({d[0]}, 2))", "number")
        if name == "DATETIME":
            # Tableau DATETIME(expr) casts to datetime. A date/datetime argument is already a DAX
            # dateTime, so the cast is the identity; a string/number argument (a locale-dependent
            # parse) has no faithful form and falls back via _expect_date.
            d = self._expect_date(self._expr())
            self._expect_op(")")
            return (d[0], "date")
        raise _CalcError(f"unsupported date function {name}")

    @staticmethod
    def _dateadd_emit(part, n, d):
        # DAX has no scalar DATEADD (the DATEADD function is time-intelligence over a column),
        # so add an interval directly. EDATE handles calendar months; MOD(d, 1) restores the
        # time-of-day that EDATE drops, so a dateTime keeps its time. Result is parenthesized so
        # it composes safely inside a larger expression.
        if part == "day":
            expr = f"{d} + ({n})"
        elif part == "week":
            expr = f"{d} + ({n}) * 7"
        elif part == "hour":
            expr = f"{d} + ({n}) / 24"
        elif part == "minute":
            expr = f"{d} + ({n}) / 1440"
        elif part == "second":
            expr = f"{d} + ({n}) / 86400"
        elif part == "month":
            expr = f"EDATE({d}, {n}) + MOD({d}, 1)"
        elif part == "quarter":
            expr = f"EDATE({d}, ({n}) * 3) + MOD({d}, 1)"
        elif part == "year":
            expr = f"EDATE({d}, ({n}) * 12) + MOD({d}, 1)"
        else:
            raise _CalcError(f"unsupported DATEADD part {part!r}")
        return f"({expr})"

    @staticmethod
    def _datetrunc_emit(part, d):
        # No scalar DATETRUNC in DAX; rebuild the date at the start of the period.
        if part == "day":
            return f"DATE(YEAR({d}), MONTH({d}), DAY({d}))"
        if part == "month":
            return f"DATE(YEAR({d}), MONTH({d}), 1)"
        if part == "year":
            return f"DATE(YEAR({d}), 1, 1)"
        # Sub-day truncation: rebuild the calendar date at midnight and add back the time-of-day up
        # to the requested unit. DAX stores a dateTime as (day serial + fractional day), and
        # ``TIME(h, m, s)`` is that fraction, so ``DATE(...) + TIME(...)`` is the exact truncation.
        # Parenthesized so it composes safely inside a larger expression (e.g. nested in DATEADD).
        if part == "hour":
            return (f"(DATE(YEAR({d}), MONTH({d}), DAY({d})) "
                    f"+ TIME(HOUR({d}), 0, 0))")
        if part == "minute":
            return (f"(DATE(YEAR({d}), MONTH({d}), DAY({d})) "
                    f"+ TIME(HOUR({d}), MINUTE({d}), 0))")
        if part == "second":
            return (f"(DATE(YEAR({d}), MONTH({d}), DAY({d})) "
                    f"+ TIME(HOUR({d}), MINUTE({d}), SECOND({d})))")
        if part == "week":
            # Tableau truncates to the START OF THE WEEK, and its default start day is SUNDAY
            # (Analysis > Date Properties > Week start day; Sunday unless the author changed it).
            # DAX has no DATETRUNC, so subtract the day-of-week offset: WEEKDAY(d, 1) numbers
            # Sunday=1..Saturday=7, so ``d - (WEEKDAY(d, 1) - 1)`` lands on that week's Sunday.
            # Date-only by construction -- the subtraction drops any time component, which matches
            # DATETRUNC returning midnight.
            #
            # This was previously refused with "unsupported DATETRUNC part 'week'", which is not a
            # cosmetic gap: Tableau's date-bin builder emits exactly this for a "Week numbers" bin
            # (``user:agg-type='Week-Trunc'``), so the whole column stubbed to BLANK(). On an
            # ATTI/ATTR dashboard that column was one branch of a Daily/Weekly/Monthly field
            # parameter, and a branch pointing at a blank column is dropped -- so the reader's date
            # selector silently lost its Weekly option and offered only Daily and Monthly.
            return f"({d} - (WEEKDAY({d}, 1) - 1))"
        # 'quarter' needs extra arithmetic -> fall back.
        raise _CalcError(f"unsupported DATETRUNC part {part!r}")

    def _lod_core(self):
        self.non_idempotent_agg = True
        # Parse an LOD body. Returns (kind, table, [clean_cols], inner_node, xgrain) where kind is one of
        # "FIXED" / "INCLUDE" / "EXCLUDE" and xgrain is None EXCEPT for a deferred cross-table FIXED LOD
        # in column mode, where it is a list of (kind, table, col) grain triples ("local"/"related") the
        # caller (_fixed_lod_bare) broadcasts as a RELATED grouping over the fact. Accepted shapes:
        #   {FIXED d1, d2, ... : inner}    -- dimensioned FIXED (>=1 [field] dimension)
        #   {FIXED : inner}                -- table-scoped FIXED (explicit empty dimension list)
        #   {inner}                        -- table-scoped shorthand: no keyword == "FIXED to nothing"
        #   {INCLUDE d1, ... : inner}      -- view-relative: ADD d... to the view grain (>=1 dim)
        #   {EXCLUDE d1, ... : inner}      -- view-relative: DROP d... from the view grain (>=1 dim)
        # A table-scoped FIXED (no dimensions) evaluates the inner aggregate across the ENTIRE table
        # -- whatever that aggregate is (MAX, MIN, AVG, SUM, ...), not necessarily a sum -- ignoring
        # filter/row context, so it emits CALCULATE(inner, ALL('T')) instead of ALLEXCEPT. FIXED is
        # datasource-absolute; INCLUDE/EXCLUDE are view-RELATIVE (their grain is the worksheet's
        # dimensionality, not a .tds fact) and key off the live filter context, so they are parsed
        # here only at the OUTERMOST LOD level: an INCLUDE/EXCLUDE nested inside another LOD, or any
        # LOD nested inside an INCLUDE/EXCLUDE inner, falls back rather than emit a compound context
        # transition we cannot prove faithful. The nested-superset rule still guards FIXED-in-FIXED:
        # a nested FIXED must fix at least every dimension of the LOD enclosing it; otherwise the
        # emitted context transition could compute a value Tableau never would, so we fall back.
        self._expect_op("{")
        if self._relative_lod_depth:
            raise _CalcError("LOD nested inside an INCLUDE/EXCLUDE is not supported")
        cols = []
        table = None
        kind = "FIXED"  # {inner} shorthand and {FIXED ...} both fix; overwritten for INCLUDE/EXCLUDE
        xgrain = None
        defer_xgrain = False
        raw_caps = []
        if self._is_kw("FIXED") or self._is_kw("INCLUDE") or self._is_kw("EXCLUDE"):
            kind = self._next()[1].upper()
            # Only FIXED accepts the explicit table-scoped {FIXED : inner} (no dimensions); an
            # INCLUDE/EXCLUDE with no dimension is a no-op the view can't interpret -> fall back
            # (the dimension loop's "requires at least one [dimension]" guard rejects it).
            if not (kind == "FIXED" and self._peek() == ("op", ":")):
                # Token-consume the grain captions into raw_caps WITHOUT resolving yet, so a cross-table
                # FIXED grain in column mode can be DEFERRED (resolved later against the fact-anchored
                # reachable M:1 set) instead of raising mid-parse.
                while True:
                    k, v = self._peek()
                    if k == "qfield":
                        self._qualified_ref(v)  # specific "(unmodeled)" reason instead of the generic one
                    if k != "field":
                        raise _CalcError(f"{kind} LOD requires at least one [dimension]")
                    self._next()
                    raw_caps.append(v)
                    if self._peek() == ("op", ","):
                        self._next()
                        continue
                    break
                # DRY-resolve each caption WITHOUT mutating tables_used, so a failure can be DEFERRED
                # (column-mode FIXED) or RAISED (everything else) before any commit. When every caption
                # resolves onto ONE table this commits byte-identically to the old inline loop.
                fail = None
                dry = []
                dry_table = None
                for v in raw_caps:
                    resolved = self.resolver(v)
                    if resolved is None:
                        fail = _CalcError(f"unresolved/ambiguous LOD dimension [{v}]")
                        break
                    t, c, _ty = resolved
                    if dry_table is None:
                        dry_table = t
                    elif t != dry_table:
                        fail = _CalcError("cross-table LOD dimensions not supported")
                        break
                    dry.append((t, c))
                if fail is None:
                    table = dry_table
                    for t, c in dry:
                        self.tables_used.add(t)
                        cols.append(c)
                elif kind == "FIXED" and self._lod_column_context:
                    # A cross-table / fact-anchored FIXED grain in a row-level column: defer grain
                    # resolution to _resolve_xgrain (over the reachable M:1 set) AFTER the inner parses,
                    # so a genuine cross-table FIXED LOD emits a RELATED grouping instead of stubbing.
                    # tables_used/cols stay untouched so the inner's fact is the only free table.
                    defer_xgrain = True
                else:
                    raise fail
            self._expect_op(":")
        # else: {inner} shorthand -- no keyword == FIXED to nothing (table-scoped)
        if kind in ("INCLUDE", "EXCLUDE") and self._lod_dim_stack:
            # A view-relative LOD inside another LOD would compute against a synthetic grain rather
            # than the worksheet's -> fall back.
            raise _CalcError(f"{kind} LOD may not be nested inside another LOD")
        dim_set = frozenset(cols)
        if self._lod_dim_stack and not (dim_set >= self._lod_dim_stack[-1]):
            raise _CalcError("nested FIXED LOD does not fix a superset of the enclosing LOD")
        before = frozenset(self.tables_used)
        self._lod_dim_stack.append(dim_set)
        if kind in ("INCLUDE", "EXCLUDE"):
            self._relative_lod_depth += 1
        inner = self._expr()
        if kind in ("INCLUDE", "EXCLUDE"):
            self._relative_lod_depth -= 1
        self._lod_dim_stack.pop()
        self._expect_op("}")
        if table is None and not defer_xgrain:
            # table-scoped LOD (no dimensions): derive the single source table from the inner
            # aggregate's field references. A constant or cross-table inner has no single table
            # to scope ALL() over, so it falls back.
            new_tables = self.tables_used - before
            if len(new_tables) == 1:
                table = next(iter(new_tables))
            elif len(self.tables_used) == 1:
                table = next(iter(self.tables_used))
            else:
                raise _CalcError("table-scoped LOD must reference exactly one table")
        if defer_xgrain:
            # Cross-table FIXED grain in column mode: the inner aggregate must live on exactly ONE fact
            # table; resolve each deferred grain caption against that fact's reachable M:1 set. The fact
            # becomes the LOD's home table (the RELATED grouping in _fixed_lod_bare broadcasts over it).
            inner_tables = self.tables_used - before
            if not inner_tables:
                # The inner aggregate added NO NEW table because its fact was already pulled into
                # scope by the OUTER expression wrapping this LOD -- e.g. the keystone shape
                # ``IF [factcol] = [factcol] THEN {FIXED xgrain: MIN(IF ... THEN [factnum] END)} END``,
                # where the outer conditional references the same fact the inner aggregate does. Since
                # ``defer_xgrain`` kept the grain dims OUT of ``tables_used`` (line ~2156), the set here
                # is exactly {outer tables} u {inner tables}; fall back to it (still requiring a single
                # fact) so a conditional-wrapped cross-table FIXED LOD resolves instead of stubbing.
                # ``tables_used`` is monotonic, so an inner reference to an already-scoped fact is
                # invisible to the subtraction -- this recovers it. Fails closed at ``len != 1`` below
                # when the outer and inner genuinely span two different tables.
                inner_tables = frozenset(self.tables_used)
            if len(inner_tables) != 1:
                raise _CalcError("cross-table FIXED LOD requires a single-table inner aggregate")
            f_table = next(iter(inner_tables))
            xgrain = self._resolve_xgrain(raw_caps, f_table)
            table = f_table
        # Nested {FIXED [PK]: AGG(child_col)} in column mode when the grain table is the ONE-side
        # parent of a direct M:1 relationship from the child table: in a calculated column on the
        # parent table, DAX context transition via ``CALCULATE(<inner>)`` automatically filters the
        # child table to the current parent row, keeping the expression single-table on ``table``.
        parent_context_transition = False
        if (self._lod_column_context and kind == "FIXED" and table is not None
                and len(cols) == 1 and not defer_xgrain):
            extra_tables = (self.tables_used - before) - {table}
            if len(extra_tables) == 1:
                child_tbl = next(iter(extra_tables))
                if self._related_grain_path(child_tbl, table) is not None:
                    self.tables_used.discard(child_tbl)
                    parent_context_transition = True
        return kind, table, cols, inner, xgrain, parent_context_transition

    def _lod_cols_dax(self, table, cols):
        return ", ".join(_dax_table(table) + _dax_col(c) for c in cols)

    def _fixed_lod_bare(self):
        # {FIXED d : AGG(...)}        -> CALCULATE(AGG(...), ALLEXCEPT('T', 'T'[d], ...))
        # {AGG(...)} / {FIXED : AGG(...)} (table-scoped, no dims) -> CALCULATE(AGG(...), ALL('T'))
        # {EXCLUDE d : AGG(...)}      -> CALCULATE(AGG(...), REMOVEFILTERS('T'[d], ...))
        kind, table, cols, inner, xgrain, parent_ct = self._lod_core()
        if parent_ct:
            return (f"CALCULATE({inner[0]})", inner[1])
        if xgrain is not None:
            # Deferred cross-table FIXED LOD (column mode): broadcast the inner aggregate over the fact,
            # grouped so each fact row sees the value for ITS own grain tuple. Capture the current row's
            # grain into VARs, then FILTER(ALL(fact)) down to the rows sharing that tuple and aggregate.
            # A "related" grain hops to a parent table via RELATED; a "local" grain reads the fact column.
            var_lines, conj = [], []
            for i, (gk, gtable, gcol) in enumerate(xgrain, start=1):
                expr = (f"RELATED({_dax_table(gtable)}{_dax_col(gcol)})" if gk == "related"
                        else f"{_dax_table(table)}{_dax_col(gcol)}")
                var_lines.append(f"VAR __g{i} = {expr}")
                conj.append(f"{expr} = __g{i}")
            body = f"CALCULATE({inner[0]}, FILTER(ALL({_dax_table(table)}), {' && '.join(conj)}))"
            return (f"({' '.join(var_lines)} RETURN {body})", inner[1])
        if kind == "INCLUDE":
            # A bare INCLUDE has no enclosing aggregation to roll its added dimension back up to the
            # view grain, so its value is not determined by the .tds alone -> fall back.
            raise _CalcError("bare INCLUDE LOD requires an enclosing aggregation")
        if kind == "EXCLUDE":
            # EXCLUDE drops its dimensions from the CURRENT filter context (the live view grain),
            # which DAX models exactly as REMOVEFILTERS on those columns: view-adaptive and faithful,
            # the same per-mark fidelity class as the bare FIXED value. >=1 dim is guaranteed by core.
            cols_dax = self._lod_cols_dax(table, cols)
            return (f"CALCULATE({inner[0]}, REMOVEFILTERS({cols_dax}))", inner[1])
        if not cols:
            return (f"CALCULATE({inner[0]}, ALL({_dax_table(table)}))", inner[1])
        cols_dax = self._lod_cols_dax(table, cols)
        return (f"CALCULATE({inner[0]}, ALLEXCEPT({_dax_table(table)}, {cols_dax}))", inner[1])

    def _fixed_lod_reagg(self, outer_agg):
        # AGG_outer({FIXED d : inner})   -> AGGX_outer(SUMMARIZE('T', 'T'[d], ...), CALCULATE(inner))
        # AGG_outer({INCLUDE d : inner}) -> AGGX_outer(SUMMARIZE('T', 'T'[d], ...), CALCULATE(inner))
        #   INCLUDE shares the FIXED re-aggregation emit: the context-respecting SUMMARIZE materializes
        #   the d-values present in the CURRENT view context and CALCULATE re-enters row context for
        #   the inner -- exactly "add d to the view grain, then roll up", which is INCLUDE.
        if outer_agg not in _AGG_X:
            raise _CalcError(f"{outer_agg} cannot re-aggregate a FIXED LOD")
        kind, table, cols, inner, xgrain, parent_ct = self._lod_core()
        if parent_ct:
            return (f"CALCULATE({inner[0]})", inner[1])
        if xgrain is not None:
            # A cross-table FIXED grain broadcast is already a per-fact-row scalar; re-aggregating it
            # would need a SUMMARIZE over a synthetic cross-table grain we cannot prove faithful.
            raise _CalcError("cross-table FIXED LOD cannot be re-aggregated")
        if kind == "EXCLUDE":
            # An EXCLUDE is already a view-relative value with no grain to iterate for a second
            # aggregation -> fall back rather than emit a window Tableau never computes.
            raise _CalcError("re-aggregating an EXCLUDE LOD is not supported")
        if not cols:
            # A TABLE-SCOPED LOD is one value for the WHOLE table, so it is coarser than every
            # possible view grain -- and Tableau documents that the outer aggregation is then simply
            # discarded: *"When no aggregation is needed (because the expression's level of detail is
            # coarser than the view's), the aggregation you specified is still shown when the
            # expression is on a shelf, but it is IGNORED."* (Tableau Help, "How Level of Detail
            # Expressions Work"). The same page explains why the wrapper is there at all: Tableau
            # *"always automatically wraps LOD expressions in an aggregate"* to satisfy its
            # aggregate/non-aggregate mixing rule, so `SUM({MAX({FIXED [Sub-Category] : SUM([Profit])})})`
            # is an inert SUM around a scalar, NOT an instruction to add anything up.
            #
            # This is the one case where the collapse is unconditionally safe. The notorious "SUM of a
            # FIXED LOD multiplies by the row count" gotcha needs a grain BETWEEN row level and the
            # view -- a partly-replicated value that a real SUM then double-counts. A table-scoped LOD
            # has no such middle grain: it is the coarsest value there is, identical on every row, so
            # no view can make the wrapper meaningful. Which outer aggregate was written is therefore
            # irrelevant, and it is dropped rather than modelled.
            #
            # DAX needs no equivalent wrapper -- a measure is already scalar in its filter context --
            # so this emits exactly the bare table-scoped form, `CALCULATE(inner, ALL('T'))`. ALL (not
            # ALLSELECTED) is what makes it faithful: FIXED *"ignores all the filters in the view other
            # than context filters, data source filters, and extract filters"*, because it is evaluated
            # BEFORE dimension filters in Tableau's order of operations. The sibling table-calc idiom
            # (`WINDOW_MAX`) is the one that follows the visible marks, and it maps to ALLSELECTED --
            # see ``table_calc_to_dax``. Two Tableau constructs, two DIFFERENT DAX functions.
            if kind != "FIXED":
                raise _CalcError("re-aggregating a table-scoped %s LOD is not supported" % kind)
            return (f"CALCULATE({inner[0]}, ALL({_dax_table(table)}))", inner[1])
        if outer_agg in ("SUM", "AVG", "MEDIAN") and inner[1] != "number":
            raise _CalcError(f"{outer_agg} over an LOD requires a numeric inner expression")
        if outer_agg in ("MIN", "MAX") and inner[1] not in ("number", "date"):
            raise _CalcError(f"{outer_agg} over an LOD requires a numeric/date inner expression")
        cols_dax = self._lod_cols_dax(table, cols)
        out_dtype = "date" if (outer_agg in ("MIN", "MAX") and inner[1] == "date") else "number"
        return (
            f"{_AGG_X[outer_agg]}(SUMMARIZE({_dax_table(table)}, {cols_dax}), CALCULATE({inner[0]}))",
            out_dtype,
        )


def validate_dax(text):
    """Lightweight guardrail on emitted DAX. Returns an error string, or "" if clean.

    Not a full DAX parser -- a defense-in-depth check that the emit is structurally
    sound (balanced parentheses and string quotes) before it ships. The
    recursive-descent emitter already guarantees this; the check backstops future
    edits. It deliberately does NOT scan for keyword "leakage" because legitimate
    column names / string literals (e.g. a column named [END]) would false-positive.
    """
    depth = 0
    in_str = False
    for ch in text:
        if ch == '"':
            in_str = not in_str
        elif not in_str and ch == "(":
            depth += 1
        elif not in_str and ch == ")":
            depth -= 1
            if depth < 0:
                return "unbalanced parentheses"
    if depth != 0:
        return "unbalanced parentheses"
    if in_str:
        return "unbalanced string quotes"
    return ""


def field_references(formula):
    """Distinct field references in a Tableau ``formula``, in first-appearance order.

    Each entry is ``{"caption", "qualified", "parts"}``: a bare ``[X]`` is an unqualified caption
    (``qualified=False``, ``parts=["X"]``); a dotted ``[A].[B]`` chain -- Tableau's shape for
    parameters (``[Parameters].[X]``), datasource-qualified fields, and blend fields -- keeps its
    ``parts`` (``qualified=True``) and a display ``caption`` like ``[A].[B]``. This is a read-only
    helper for the Tier-0 -> Tier-1 handoff (so a second compiler/oracle gets the resolved field
    list for a calc the deterministic translator could not faithfully render); it emits no DAX.
    Tolerant: a formula that cannot be tokenized yields ``[]``.
    """
    try:
        toks = _tokenize(formula or "")
    except _CalcError:
        return []
    return _field_reference_entries(toks)


def row_filter_field_references(formula):
    """Return field refs only for a tokenizable predicate with known row-local constructs."""
    try:
        toks = _tokenize(formula or "")
    except _CalcError:
        return None
    for i, (kind, val) in enumerate(toks):
        if (kind == "op" and val in ("{", "}")) or (
            kind == "id" and toks[i + 1:i + 2] == [("op", "(")]
            and val.upper() not in {"ISNULL", "IFNULL", "ZN", "IIF", "NOT", "AND", "OR", "IN"}
        ):
            return None
    return _field_reference_entries(toks) if toks else None


def _field_reference_entries(toks):
    seen, out = set(), []
    for kind, val in toks:
        if kind == "field":
            key = ("f", val)
            if key not in seen:
                seen.add(key)
                out.append({"caption": val, "qualified": False, "parts": [val]})
        elif kind == "qfield":
            key = ("q", tuple(val))
            if key not in seen:
                seen.add(key)
                out.append({"caption": ".".join(f"[{p}]" for p in val),
                            "qualified": True, "parts": list(val)})
    return out


# Tableau date-attribute functions whose value is a calendar attribute of a single date field,
# and the matching column on the engine's generated Date dimension (see
# ``tmdl_generate.generate_date_table_tmdl``). Tableau's numeric extractors return the NUMBER, so
# MONTH/QUARTER bind to the hidden numeric helper ([Month No]/[Quarter No]), never the display
# text column ([Month]="Jan" / [Quarter]="Q1"). ISOWEEK is the ISO week-of-year (WEEKNUM ...,21);
# ISOWEEKDAY is the ISO weekday Mon=1..Sun=7 (WEEKDAY ...,2 = [Weekday No]); ISOYEAR is the ISO
# week-numbering year ([ISO Year]).
_DATE_ATTR_COLUMN = {
    "YEAR": "Year",
    "QUARTER": "Quarter No",
    "MONTH": "Month No",
    "DAY": "Day",
    "ISOWEEK": "Week of Year",
    "ISOWEEKDAY": "Weekday No",
    "ISOYEAR": "ISO Year",
}
# DATEPART('<part>', d) numeric parts that map to the same Date-dimension columns. The
# start-of-week-dependent parts ('week'/'weekday') are deliberately excluded -- their value
# depends on a culture/first-day-of-week setting, so they are not a faithful 1:1 bind.
_DATEPART_ATTR_COLUMN = {
    "year": "Year",
    "quarter": "Quarter No",
    "month": "Month No",
    "day": "Day",
}


def date_attribute_binding(formula):
    """If ``formula`` is EXACTLY a calendar attribute of a single bare date field, return
    ``(field_caption, date_column)``; otherwise ``None``.

    Recognized shapes (and nothing more complex)::

        YEAR([f]) QUARTER([f]) MONTH([f]) DAY([f]) ISOWEEK([f]) ISOWEEKDAY([f]) ISOYEAR([f])
        DATEPART('year'|'quarter'|'month'|'day', [f])
        DATENAME('weekday', [f])

    ``date_column`` is the matching column on the generated Date dimension. This is a read-only
    recognizer the orchestrator uses to OPTIONALLY bind such a calc to the shared Date table via
    ``RELATED('Date'[<date_column>])`` -- but only when ``[f]`` is the ACTIVE date relationship
    (a role-playing date can't use RELATED safely). It is intentionally strict: a qualified /
    parameter field, any extra argument (e.g. a start-of-week argument), or anything beyond the
    bare single-field shapes returns ``None`` so only the unambiguous, culture-independent
    attributes ever bind. Emits no DAX; a formula that cannot be tokenized yields ``None``.
    """
    try:
        toks = _tokenize(formula or "")
    except _CalcError:
        return None
    # FN ( [field] )
    if (len(toks) == 4 and toks[0][0] == "id" and toks[1] == ("op", "(")
            and toks[2][0] == "field" and toks[3] == ("op", ")")):
        col = _DATE_ATTR_COLUMN.get(toks[0][1].upper())
        return (toks[2][1], col) if col else None
    # FN ( 'part' , [field] )
    if (len(toks) == 6 and toks[0][0] == "id" and toks[1] == ("op", "(")
            and toks[2][0] == "str" and toks[3] == ("op", ",")
            and toks[4][0] == "field" and toks[5] == ("op", ")")):
        fn, part = toks[0][1].upper(), toks[2][1].strip().lower()
        if fn == "DATEPART":
            col = _DATEPART_ATTR_COLUMN.get(part)
            return (toks[4][1], col) if col else None
        if fn == "DATENAME" and part == "weekday":
            return (toks[4][1], "Day Name")
    return None


def build_table_adjacency(relationships):
    """Build an undirected table-adjacency graph from a model's relationship list.

    ``relationships`` is an iterable of ``{from_table, from_col, to_table, to_col, ...}`` dicts (the
    shape ``tmdl_generate`` emits and ``descriptor["relationships"]`` carries). Returns
    ``{table_display_name: [(neighbor, this_col, neighbor_col), ...]}`` -- one entry per endpoint of
    every relationship, so a lookup from EITHER table yields the join columns oriented
    ``(key_on_this_table, key_on_neighbor)``. A relationship missing any of the four keys is skipped.

    Threaded (as ``related_tables=``) into the calc translator so a cross-table COUNTD(IF cond THEN
    [F.field] END) whose condition table C is DIRECTLY related to the counted table F can emit a
    faithful TREATAS instead of stubbing. Connector-agnostic: it reads only the relationship shape,
    so it works for any source. Building it from the FULL model's relationships keeps within-island
    pairs connected and cross-island pairs disconnected.
    """
    adj = {}
    for rel in relationships or ():
        ft, fc = (rel or {}).get("from_table"), (rel or {}).get("from_col")
        tt, tc = (rel or {}).get("to_table"), (rel or {}).get("to_col")
        if not (ft and fc and tt and tc):
            continue
        adj.setdefault(ft, []).append((tt, fc, tc))
        adj.setdefault(tt, []).append((ft, tc, fc))
    return adj


def build_filter_propagation_graph(relationships):
    """Build a DIRECTED active filter-propagation graph ``{src_table: set(dst_tables)}``.

    An edge ``src -> dst`` holds iff filter context on ``src`` actively propagates to ``dst`` in
    Tabular DAX:
      * Inactive relationships (``is_active is False``) are skipped.
      * Every active relationship ``from_table -> to_table`` propagates ``to_table -> from_table``
        (one-side filters many-side).
      * When ``cross_filter`` / ``crossFilteringBehavior`` is ``"both"`` / ``"bothDirections"``,
        filters also propagate ``from_table -> to_table``.
    """
    graph = {}
    for rel in relationships or ():
        if not isinstance(rel, dict) or rel.get("is_active") is False:
            continue
        ft, tt = rel.get("from_table"), rel.get("to_table")
        if not (ft and tt) or ft == tt:
            continue
        graph.setdefault(tt, set()).add(ft)
        cf = str(rel.get("cross_filter") or rel.get("crossFilteringBehavior") or "").strip().lower()
        if cf in ("both", "bothdirections"):
            graph.setdefault(ft, set()).add(tt)
    return graph


def _pk_base(table):
    # The casefolded, separator-stripped base ENTITY name of a table: a trailing island/role suffix
    # `` (…)`` (Tableau's object-copy disambiguator, e.g. ``Contact (Intake)``) is removed first, so a
    # disambiguated copy keys off its base entity (``contact``). Spaces and underscores are dropped so
    # ``caseman__Assessment__c`` -> ``casemanassessmentc``.
    name = table or ""
    m = re.match(r"^(.*?)\s*\([^()]*\)\s*$", name)
    if m:
        name = m.group(1)
    return re.sub(r"[\s_]+", "", name).casefold()


def _is_pk_like(table, col):
    # True when ``col`` is PRIMARY-KEY-like on ``table``: the bare ``Id``, or the table's own
    # ``<Entity>Id`` / ``<Entity>Key`` / ``<Entity>Pk`` (separators + case ignored). Deliberately high
    # precision / low recall: a FOREIGN key such as ``Case.ContactId`` ends in ``id`` but is neither
    # bare ``id`` nor ``Case``'s own ``caseid``, so it is correctly NOT a PK. Home-finding therefore
    # under-fires to an honest stub rather than ever inferring the wrong parent/child direction.
    c = (col or "").strip().casefold()
    if not c:
        return False
    if c == "id":
        return True
    squashed = c.replace("_", "")
    base = _pk_base(table)
    return squashed in (base + "id", base + "key", base + "pk")


def find_related_home(tables_used, relationships):
    """Resolve the single HOME table for a cross-table row-level calc + its foreign-field wrap map.

    Given the tables a row-level (calculated-column) calc references and the model's raw
    ``relationships`` list, decide whether the calc can be faithfully materialized as ONE calculated
    column on a single home table H by rewriting each foreign field reference as a ``LOOKUPVALUE``.

    Returns ``(home_table, {foreign_table: (foreign_pk_col, home_fk_col)})`` -- H plus, for every
    OTHER referenced table F, the key pair that looks a value up from F into H's row -- or ``None``
    when no unique, single-hop, unambiguous home exists (fail-closed: the caller keeps the honest
    cross-table stub).

    H is the child that sits at the many end of a direct FK->PK edge to EVERY other referenced table:
    H carries an FK column pointing at F's own primary key, so exactly one F row matches each H row and
    ``LOOKUPVALUE('F'[field], 'F'[pk], 'H'[fk])`` is a faithful single-valued lookup. Direction comes
    from ``_is_pk_like`` (PK detection), NOT relationship orientation -- the ``from``/``to`` order in a
    relationship dict follows Tableau's arbitrary authored operand order and is unreliable.

    Fail-closed by construction: an edge without exactly one PK side (0 or 2) is unusable; a second
    relationship between the same pair (parallel / multi-key) is ambiguous; the home must be the direct
    child of every other referenced table (single-hop, no intermediates); anything else -> ``None``.
    """
    tset = {t for t in (tables_used or set()) if t}
    if len(tset) < 2:
        return None
    # Directed child->parent edges among the referenced tables: (child, parent) -> (child_fk, parent_pk).
    # A pair seen twice (parallel / multi-key) is marked ambiguous (value None) and can never anchor a home.
    edges = {}
    seen_pairs = set()
    for rel in relationships or ():
        r = rel or {}
        ft, fc = r.get("from_table"), r.get("from_col")
        tt, tc = r.get("to_table"), r.get("to_col")
        if not (ft and fc and tt and tc):
            continue
        if ft not in tset or tt not in tset or ft == tt:
            continue
        a_pk = _is_pk_like(ft, fc)
        b_pk = _is_pk_like(tt, tc)
        if a_pk == b_pk:
            continue  # need EXACTLY one PK side to know parent (PK) from child (FK)
        if b_pk:
            child, child_fk, parent, parent_pk = ft, fc, tt, tc
        else:
            child, child_fk, parent, parent_pk = tt, tc, ft, fc
        pair = frozenset((child, parent))
        if pair in seen_pairs:
            edges[(child, parent)] = None  # parallel / multi-key edge -> ambiguous
            continue
        seen_pairs.add(pair)
        edges[(child, parent)] = (child_fk, parent_pk)
    homes = [h for h in tset if all(edges.get((h, f)) for f in (tset - {h}))]
    if len(homes) != 1:
        return None
    home = homes[0]
    wrap = {}
    for f in tset - {home}:
        child_fk, parent_pk = edges[(home, f)]
        wrap[f] = (parent_pk, child_fk)  # (foreign PK col on F, home FK col on H)
    return home, wrap


def translate_tableau_calc_to_dax(formula, resolver, param_resolver=None, measure_refs=None,
                                  known_tables=None, inline_calcs=None, related_tables=None,
                                  conformed_hubs=None, filter_graph=None, measure_tables=None,
                                  relationships=None):
    """Translate a SAFE-subset Tableau calc to DAX. Returns (dax|None, reason, tables_used).

    dax is None on any unsupported construct -> caller keeps the inert `= 0` stub.
    resolver(caption) -> (table_display_name, clean_col, tmdl_type) | None.
    param_resolver(name) -> "[Measure]" | None: turns a value/what-if ``[Parameters].[X]`` into
    its SELECTEDVALUE measure reference (measure-translation path only; omit it for calculated
    columns, where a slicer selection cannot be read and the calc should stub).
    measure_refs({normalized-name: (measure_name, dtype)}) | None: lets a bare ``[X]`` that names
    another *already-translated* measure resolve to a DAX measure reference instead of falling back
    (cross-calc references such as ``[count orders] + 100``). Default None -> identical prior output.
    known_tables(iterable of table display names) | None: enables object-model row-count
    translation -- ``COUNT``/``COUNTD`` over ``[__tableau_internal_object_id__].[<relation>_<hex32>]``
    emits ``COUNTROWS('<table>')`` when the hash-stripped relation matches one of these tables (or,
    when omitted, trusts the relation token). Also supplies the counted table for Tableau's stock
    ``[Number of Records]`` field (``SUM``/``COUNT`` of it -> ``COUNTROWS('<table>')``) when no
    single-table context is otherwise in play. Default None -> still emits for a clean relation id.
    inline_calcs({normalized-name: tableau-formula}) | None: dimension-calc bodies (keyed by BOTH
    caption and internal id, lowercased) a MEASURE may reference row-level -- e.g. a stubbed
    parameter-driven date-window boolean inside a ``COUNTD(IF ...)``. When a bare row-level reference
    resolves to no model column, its body is inlined (parsed column-mode, pure-boolean, fully
    consumed) so the consuming measure translates. Default None -> byte-identical prior output.
    related_tables({table: [(neighbor, this_col, neighbor_col), ...]}) | None: an undirected
    table-adjacency graph (build_table_adjacency) enabling a cross-table COUNTD(IF ...) whose
    condition table is directly related to the counted table to emit a TREATAS. Default None ->
    the single-table-only behaviour (byte-identical prior output).
    conformed_hubs(iterable of table display names) | None: conformed/degenerate hub dimensions (the
    generated ``Date`` calendar) excluded as TRANSIT nodes in the cross-table COUNTD-IF path search,
    so a spurious same-calendar-date co-occurrence path never masks the single faithful FK path.
    Default None -> byte-identical prior output.
    filter_graph({src_table: set(dst_tables)}) | None: directed active filter-propagation graph
    (build_filter_propagation_graph) enabling connected 2-table idempotent MIN/MAX iterators over
    ``GENERATE(VALUES(...), CALCULATETABLE(...))``. Default None -> single-table-only MIN/MAX.
    measure_tables({measure_name_lower: set(tables)}) | None: transitive source-table lineage of
    referenced measures, propagated into ``_Parser.measure_ref_tables``.
    """
    dax, reason, tables_used, _dtype = translate_tableau_calc_to_dax_typed(
        formula, resolver, param_resolver=param_resolver, measure_refs=measure_refs,
        known_tables=known_tables, inline_calcs=inline_calcs, related_tables=related_tables,
        conformed_hubs=conformed_hubs, filter_graph=filter_graph,
        measure_tables=measure_tables, relationships=relationships)
    return dax, reason, tables_used


def translate_tableau_calc_to_dax_typed(formula, resolver, param_resolver=None, measure_refs=None,
                                        known_tables=None, inline_calcs=None, related_tables=None,
                                        conformed_hubs=None, nullable_measures=(),
                                        scalar_measure_refs=None, nullable_columns=(),
                                        filter_graph=None, measure_tables=None,
                                        relationships=None):
    """Like ``translate_tableau_calc_to_dax`` but also returns the result dtype as a 4th item.

    Returns ``(dax|None, reason, tables_used, dtype|None)``. The extra ``dtype`` ("number" /
    "text" / "date" / "bool") lets callers that chain cross-calc references (``_measures_part``)
    record a translated measure's type so a later calc referencing it stays type-checked and
    fail-closed. The 3-item ``translate_tableau_calc_to_dax`` wraps this and drops ``dtype``.
    """
    tables_used = set()
    f = (formula or "").strip()
    if not f:
        return None, "empty formula", tables_used, None
    try:
        toks = _tokenize(f)
    except _CalcError as e:
        return None, str(e), tables_used, None
    return _translate_measure_toks(
        toks, resolver, param_resolver=param_resolver, measure_refs=measure_refs,
        known_tables=known_tables, inline_calcs=inline_calcs,
        related_tables=related_tables, conformed_hubs=conformed_hubs,
        nullable_measures=nullable_measures, scalar_measure_refs=scalar_measure_refs,
        nullable_columns=nullable_columns, filter_graph=filter_graph,
        measure_tables=measure_tables, relationships=relationships)


def _translate_measure_toks(toks, resolver, param_resolver=None, measure_refs=None,
                            known_tables=None, inline_calcs=None, related_tables=None,
                            conformed_hubs=None, nullable_measures=(),
                            scalar_measure_refs=None, nullable_columns=(),
                            filter_graph=None, measure_tables=None, relationships=None):
    """Measure-mode parse + the shared post-parse guards, over an ALREADY-tokenized formula.

    Lifted verbatim out of ``translate_tableau_calc_to_dax_typed`` (which now delegates here, so
    there is exactly one measure-mode emit path) purely so a caller that rewrites a calc at the
    TOKEN level -- ``translate_param_dispatcher_calc`` -- runs the identical parser, single-table
    guard and emit guardrail instead of re-implementing any of them. Returns the same 4-tuple
    ``(dax|None, reason, tables_used, dtype|None)``.
    """
    tables_used = set()
    if not toks:
        return None, "empty formula", tables_used, None
    try:
        parser = _Parser(
            toks, resolver, tables_used, param_resolver=param_resolver,
            measure_refs=measure_refs, known_tables=known_tables,
            inline_calcs=inline_calcs, related_tables=related_tables,
            conformed_hubs=conformed_hubs, nullable_measures=nullable_measures,
            scalar_measure_refs=scalar_measure_refs,
            nullable_columns=nullable_columns, filter_graph=filter_graph,
            measure_tables=measure_tables, relationships=relationships)
        dax, dtype = parser.parse()
        # Single-table only for multiplicity-sensitive aggregations (SUM/AVG/COUNT/COUNTD/LOD).
        # Pure idempotent MIN/MAX measures spanning >1 table are allowed strictly when every pair
        # has an active directional filter-propagation path in ``filter_graph`` (fail-closed when
        # ``filter_graph`` is absent or tables are unrelated / disconnected one-directional facts).
        if len(tables_used) > 1:
            if not (
                not parser.non_idempotent_agg
                and filter_graph
                and all(parser._can_filter(a, b) or parser._can_filter(b, a)
                        for a in tables_used for b in tables_used if a < b)
            ):
                return None, "cross-table terms (fields span multiple tables)", tables_used, None
        leak = validate_dax(dax)
        if leak:
            return None, f"emit guardrail: {leak}", tables_used, None
        return dax, "ok", tables_used, dtype
    except _CalcError as e:
        return None, str(e), tables_used, None


def translate_tableau_calc_to_column_dax(formula, resolver, known_tables=None, column_refs=None,
                                         relationships=None, param_resolver=None, inline_calcs=None,
                                         prefer_related=False):
    """Translate a ROW-LEVEL Tableau calc to a DAX *calculated-column* expression.

    Companion to translate_tableau_calc_to_dax with the SAME public shape --
    (dax|None, reason, tables_used) -- but it parses in row (calculated-column) context:
      * a bare ``[field]`` resolves to ``'Table'[Col]`` (in a measure this falls back), and
      * the row-level string / date / numeric-cast functions become available
        (LEN/LEFT/RIGHT/MID/UPPER/LOWER/REPLACE/CONTAINS/STARTSWITH/ENDSWITH/FIND;
        YEAR/MONTH/DAY/TODAY/NOW/DATEPART/DATEADD/DATEDIFF/DATETRUNC/DATE/MAKEDATE; INT/FLOAT),
        plus string ``+`` -> null-preserving concatenation and date arithmetic
        (``[date] +/- N`` days, ``[date] - [date]`` day difference).
    A bare ``{FIXED d1,...: AGG(...)}`` / table-scoped ``{AGG(...)}`` LOD ALSO translates here
    (v1.34.0): the LOD value is row-invariant within its grain, so it emits the same
    ``CALCULATE(inner, ALLEXCEPT/ALL('T'))`` scalar as the measure entry point. Non-LOD
    aggregations, PERCENTILE, and a top-level re-aggregation of an LOD (``SUM({FIXED ...})``)
    are viz-grain aggregates and fall back here (use the measure entry point for those).

    Caller binding contract (the orchestrator/renderer owns the actual binding): when
    ``tables_used`` is a single ``{T}``, the emitted expression must be materialized as a
    calculated column on table ``T``. Empty ``tables_used`` -> no field references, bindable
    anywhere. More than one table -> falls back here (a row-level column cannot span tables).

    ``column_refs`` lets a bare ``[X]`` that names a *sibling calculated column* (one being
    created on this datasource, absent from the datasource metadata ``resolver``) resolve to
    ``'Table'[X]`` -- the column-mode peer of ``measure_refs``. Default None -> byte-identical.
    See ``translate_tableau_calc_to_column_dax_typed`` for the full contract.

    ``relationships`` (the model's raw relationship list) enables the cross-table LOOKUPVALUE rewrite:
    a row-level calc referencing a foreign field is materialized on one home table when a unique,
    single-hop FK->PK home exists. Default None -> the prior cross-table stub.

    ``param_resolver`` (name -> "[Measure]"|(ref,dtype)|None) | None: inlines a value/what-if
    ``[Parameters].[X]`` as its ``[<Param> Value]`` picker measure -- valid HERE because a measure
    reference inside row/iterator context reads the slicer selection under context transition. Default
    None (every existing caller, incl. the row-level pre-router) -> ``[Parameters].[X]`` stays
    "(unmodeled)" and the calc stubs, so output is byte-for-byte identical. This entry point is a
    calculated-COLUMN emitter, so a param-referencing body it translates must be consumed by an
    iterator wrapper (see ``translate_aggregated_param_row_calc``), never materialized as a static
    calc column (a column's SELECTEDVALUE would freeze at refresh and ignore the slicer).
    """
    dax, reason, tables_used, _dtype = translate_tableau_calc_to_column_dax_typed(
        formula, resolver, known_tables=known_tables, column_refs=column_refs,
        relationships=relationships, param_resolver=param_resolver, inline_calcs=inline_calcs,
        prefer_related=prefer_related)
    return dax, reason, tables_used


_DAX_SCALAR_LITERAL_RE = re.compile(
    r"^(?:-?(?:\d+\.?\d*|\.\d+)|TRUE\(\)|FALSE\(\)|DATE\(\d+,\s*\d+,\s*\d+\)|\"(?:[^\"]|\"\")*\")$"
)


def _is_dax_scalar_literal(expr):
    return bool(_DAX_SCALAR_LITERAL_RE.match((expr or "").strip()))


def extract_literal_string_buckets(formula):
    """Return the ordered distinct string labels of a branching literal-bucket calc, or ``None``.

    Recognizes top-level ``IF ... THEN "A" [ELSEIF ... THEN "B"] [ELSE "C"] END``, 3-arg
    ``IIF(cond, "A", "B")``, and ``CASE ... WHEN ... THEN "A" ... [ELSE "C"] END`` (including
    nested branching where every leaf returns a non-empty string literal). Returns ``None``
    (fail-closed) if any branch returns a non-literal expression (e.g. a field or string
    concatenation), if fewer than 2 distinct labels exist, or if parsing encounters trailing
    tokens. Used by the parameter-driven dynamic bucket table emitter.
    """
    try:
        toks = _tokenize((formula or "").strip())
    except _CalcError:
        return None
    if not toks:
        return None

    def _kw(i, word):
        return i < len(toks) and toks[i][0] == "id" and toks[i][1].upper() == word

    def _skip_expr_until(i, stop_kws=(), stop_ops=()):
        """Advance past an arbitrary condition/value expression at nesting depth 0."""
        paren = brace = block = 0
        start = i
        while i < len(toks):
            k, v = toks[i]
            u = v.upper() if k == "id" else ""
            if paren == 0 and brace == 0 and block == 0:
                if k == "id" and u in stop_kws:
                    return i if i > start else -1
                if k == "op" and v in stop_ops:
                    return i if i > start else -1
            if k == "op" and v == "(":
                paren += 1
            elif k == "op" and v == ")":
                if paren == 0:
                    return -1
                paren -= 1
            elif k == "op" and v == "{":
                brace += 1
            elif k == "op" and v == "}":
                if brace == 0:
                    return -1
                brace -= 1
            elif k == "id" and u in ("IF", "CASE"):
                block += 1
            elif k == "id" and u == "END":
                if block == 0:
                    return -1
                block -= 1
            i += 1
        return -1

    def _parse_leaf(i, labels):
        if i >= len(toks):
            return -1
        if toks[i] == ("op", "("):
            j = _parse_leaf(i + 1, labels)
            if j < 0 or j >= len(toks) or toks[j] != ("op", ")"):
                return -1
            return j + 1
        if toks[i][0] == "str":
            val = toks[i][1]
            if not val or not val.strip():
                return -1
            labels.append(val)
            return i + 1
        if _kw(i, "IF") or _kw(i, "IIF") or _kw(i, "CASE"):
            return _parse_branch(i, labels)
        return -1

    def _parse_branch(i, labels):
        if _kw(i, "IF"):
            i = _skip_expr_until(i + 1, stop_kws=("THEN",))
            if i < 0 or not _kw(i, "THEN"):
                return -1
            i = _parse_leaf(i + 1, labels)
            if i < 0:
                return -1
            while _kw(i, "ELSEIF"):
                i = _skip_expr_until(i + 1, stop_kws=("THEN",))
                if i < 0 or not _kw(i, "THEN"):
                    return -1
                i = _parse_leaf(i + 1, labels)
                if i < 0:
                    return -1
            if not _kw(i, "ELSE"):
                # Fail closed on missing ELSE: unmatched rows evaluate to BLANK(), which would
                # silently drop null marks against a literal-only disconnected bucket DATATABLE.
                return -1
            i = _parse_leaf(i + 1, labels)
            if i < 0:
                return -1
            if not _kw(i, "END"):
                return -1
            return i + 1
        if _kw(i, "IIF"):
            if i + 1 >= len(toks) or toks[i + 1] != ("op", "("):
                return -1
            i = _skip_expr_until(i + 2, stop_ops=(",",))
            if i < 0 or toks[i] != ("op", ","):
                return -1
            i = _parse_leaf(i + 1, labels)
            if i < 0 or i >= len(toks) or toks[i] != ("op", ","):
                return -1
            i = _parse_leaf(i + 1, labels)
            if i < 0 or i >= len(toks) or toks[i] != ("op", ")"):
                return -1
            return i + 1
        if _kw(i, "CASE"):
            i += 1
            if not _kw(i, "WHEN"):
                i = _skip_expr_until(i, stop_kws=("WHEN",))
                if i < 0:
                    return -1
            whens = 0
            while _kw(i, "WHEN"):
                whens += 1
                i = _skip_expr_until(i + 1, stop_kws=("THEN",))
                if i < 0 or not _kw(i, "THEN"):
                    return -1
                i = _parse_leaf(i + 1, labels)
                if i < 0:
                    return -1
            if whens == 0:
                return -1
            if not _kw(i, "ELSE"):
                return -1
            i = _parse_leaf(i + 1, labels)
            if i < 0:
                return -1
            if not _kw(i, "END"):
                return -1
            return i + 1
        return -1

    # Strip optional outer parens around the top-level branching expression.
    start, end = 0, len(toks)
    while start < end and toks[start] == ("op", "(") and toks[end - 1] == ("op", ")"):
        # Verify the opening paren matches the closing paren at end - 1.
        depth = 0
        matched = True
        for k in range(start, end - 1):
            if toks[k] == ("op", "("):
                depth += 1
            elif toks[k] == ("op", ")"):
                depth -= 1
                if depth == 0:
                    matched = False
                    break
        if not matched:
            break
        start += 1
        end -= 1
    toks = toks[start:end]
    if not toks or not (_kw(0, "IF") or _kw(0, "IIF") or _kw(0, "CASE")):
        return None
    raw_labels = []
    pos = _parse_branch(0, raw_labels)
    if pos != len(toks):
        return None
    deduped = list(dict.fromkeys(raw_labels))
    # Reject case-colliding labels (e.g. "A" and "a"): default Analysis Services collation is
    # case-insensitive, so distinct sort keys on case-equal values fail sortByColumn validation.
    if len({lbl.casefold() for lbl in deduped}) != len(deduped):
        return None
    return deduped if len(deduped) >= 2 else None


def translate_tableau_calc_to_column_dax_typed(formula, resolver, known_tables=None,
                                               column_refs=None, relationships=None,
                                               param_resolver=None, inline_calcs=None,
                                               null_safe_comparisons=False,
                                               prefer_related=False,
                                               inline_measure_calcs=None):
    """Like ``translate_tableau_calc_to_column_dax`` but also returns the result dtype as a 4th item.

    Returns ``(dax|None, reason, tables_used, dtype|None)``. The extra ``dtype`` ("number" /
    "text" / "date" / "bool") lets the calc-column cascade (``_calc_columns_part``) record a
    translated calculated column's type so a SIBLING calc that references it stays type-checked and
    fail-closed -- the column-mode peer of the measures' ``measure_refs`` fix-point.

    ``column_refs`` ({normalized-name: (table_display, column_name, tmdl_type)}) | None: lets a bare
    ``[X]`` that names another *already-translated calculated column on this datasource* resolve to
    ``'Table'[X]`` (with its recorded type) instead of falling back. Consulted ONLY when the base
    ``resolver`` (datasource metadata) does not know the caption, so a real source column is never
    shadowed. Because a resolved sibling adds ITS table to ``tables_used``, the single-table guard
    still fails a calc that would reference a sibling on another table (faithful: a row-level column
    cannot span tables). Default None -> byte-identical prior output.
    """
    tables_used = set()
    f = (formula or "").strip()
    if not f:
        return None, "empty formula", tables_used, None
    _col_ref_keys = set()
    if column_refs:
        _base_resolver = resolver
        _cr = {(k or "").strip().lower(): v for k, v in column_refs.items()}
        _col_ref_keys = set(_cr)

        def _augmented(cap, _b=_base_resolver, _c=_cr):
            hit = _b(cap)
            if hit is not None:
                return hit
            return _c.get((cap or "").strip().lower())

        resolver = _augmented
        # GAP #1: a cross-table FIXED-LOD grain dimension (e.g. [Contact ID]) resolves via the BASE
        # resolver's fact-anchored disambiguation primitive (resolve_in_tables), so the column_refs
        # wrapper must carry it forward or a keystone that supplies column_refs loses grain resolution
        # and falls back. getattr -> None when the base resolver has none (fail-closed at every use).
        _augmented.resolve_in_tables = getattr(_base_resolver, "resolve_in_tables", None)
    try:
        toks = _tokenize(f)
        if not toks:
            return None, "empty formula", tables_used, None
        # GAP #2: the cross-table FIXED-LOD emit needs the model's table adjacency to walk M:1 grain
        # paths (RELATED chains) and to compute which grain tables are reachable from the fact. Built
        # once and threaded into BOTH the initial parse and the LOOKUPVALUE re-parse below.
        adj = build_table_adjacency(relationships) if relationships else None
        dax, dtype = _Parser(toks, resolver, tables_used, mode="column",
                             known_tables=known_tables, related_tables=adj,
                             param_resolver=param_resolver, inline_calcs=inline_calcs,
                             null_safe_comparisons=null_safe_comparisons,
                             column_ref_keys=_col_ref_keys,
                             inline_measure_calcs=inline_measure_calcs).parse()
        if len(tables_used) > 1:
            # Cross-table row-level calc. Try to materialize it as ONE calculated column on a single
            # home table by rewriting each foreign field as a LOOKUPVALUE (a faithful single-valued
            # FK->PK lookup): requires the model relationships + a unique, single-hop, unambiguous
            # home. On success the calc collapses to {home}; otherwise keep the honest cross-table stub.
            hw = find_related_home(tables_used, relationships) if relationships else None
            if hw is not None:
                home, wrap = hw
                related_wrap = {ft: (f_pk, home, h_fk) for ft, (f_pk, h_fk) in wrap.items()}
                # When prefer_related=True (model-assembly path), prefer RELATED() over LOOKUPVALUE()
                # for verified active M:1 edges so >=2 cross-table calculated columns on `home`
                # never trigger a VertiPaq context-transition circular dependency.
                related_m2o = set()
                if prefer_related:
                    for ft, (f_pk, h_fk) in wrap.items():
                        if any(
                            r.get("from_table") == home and r.get("to_table") == ft
                            and r.get("from_col") == h_fk and r.get("to_col") == f_pk
                            and r.get("cardinality") == "many_to_one"
                            and r.get("is_active", True) is not False
                            for r in (relationships or ())
                        ):
                            related_m2o.add(ft)
                tables2 = set()
                try:
                    dax2, dtype2 = _Parser(_tokenize(f), resolver, tables2, mode="column",
                                           known_tables=known_tables,
                                           related_tables=adj,
                                           related_wrap=related_wrap,
                                           related_m2o=related_m2o,
                                           param_resolver=param_resolver,
                                           inline_calcs=inline_calcs,
                                           null_safe_comparisons=null_safe_comparisons,
                                           column_ref_keys=_col_ref_keys,
                                           inline_measure_calcs=inline_measure_calcs).parse()
                except _CalcError:
                    dax2 = None
                if dax2 is not None and tables2 == {home} and not validate_dax(dax2):
                    return dax2, "ok", tables2, dtype2
            return None, "cross-table terms (fields span multiple tables)", tables_used, None
        leak = validate_dax(dax)
        if leak:
            return None, f"emit guardrail: {leak}", tables_used, None
        return dax, "ok", tables_used, dtype
    except _CalcError as e:
        return None, str(e), tables_used, None


def translate_aggregated_param_row_calc(formula, agg, resolver, param_resolver=None,
                                        known_tables=None, relationships=None, inline_calcs=None):
    """Translate a PARAMETER-driven ROW-LEVEL calc consumed under one outer aggregation to a MEASURE.

    The gap this closes: a Tableau calc that mixes a value/what-if ``[Parameters].[P]`` with a bare
    row-level data column -- e.g. ``DATEDIFF('day', [Parameters].[Date Parameter], [Order Date])`` --
    placed on a shelf with an aggregation (``[max:Calculation_..:qk]``). It stubs on BOTH existing
    paths: measure mode rejects the bare ``[Order Date]`` ("not valid in a measure"); the row-level
    pre-router refuses it because a parameter has no faithful *static calculated column* form
    (``SELECTEDVALUE`` freezes at refresh). The faithful form is a measure that pushes the per-row
    expression through the pill's aggregation as an X-iterator over the single fact table::

        <AGG>X('<table>', <row-level-dax with [Parameters].[P] inlined as its [P Value] measure>)

    The inlined ``[P Value]`` picker measure is constant across the iteration (its disconnected
    slicer table ignores the fact's row context) yet slicer-reactive (it is read in the measure's
    filter context), so every fact row sees the picked value and the whole measure recomputes on a
    slicer change -- exactly the Tableau semantics.

    ``inline_calcs`` extends this to a row calc that reaches a parameter INDIRECTLY -- an
    ``IF <conds incl [Date Filter boolean]> THEN {FIXED [key]:MIN(<expr>)} END`` where ``[Date Filter
    boolean]`` is a stubbed parameter-driven date-window dimension calc. The column translator inlines
    that boolean's body (a ``[Parameters].[Start]<=[date]<=[Parameters].[End]`` predicate) row-level and
    the whole IF becomes a per-row scalar that is BLANK for non-qualifying rows, so ``SUMX('T', <that
    scalar>)`` faithfully reproduces Tableau's ``SUM(IF ... THEN {FIXED ...} END)`` -- the embedded
    FIXED-LOD keeps its own ``CALCULATE(..., ALLEXCEPT('T','T'[key]))`` grain, so the row-invariance is
    preserved with or without a unique key.

    Returns ``(dax|None, reason, tables_used)``. ``None`` (caller keeps the inert stub) unless ALL
    hold, so it is strictly additive and fail-closed:
      * ``agg`` maps to an X-iterator in ``_AGG_X`` (SUM/AVG/MIN/MAX/MEDIAN/COUNT); COUNTD/PERCENTILE
        have no faithful single-column iterator here -> fall back;
      * a ``param_resolver`` is supplied AND the formula reaches a parameter -- directly (``[Parameters].``
        in the text) OR indirectly through an ``inline_calcs`` boolean it references (a param-free calc
        is out of scope and left to the existing measure/column routing, so output is byte-identical);
      * the body translates in COLUMN mode (param + boolean inlined) to a SINGLE-table row expression
        (0 or >1 tables -> nothing faithful to iterate -> fall back).
    """
    tables_used = set()
    a = (agg or "").strip().upper()
    itr = _AGG_X.get(a)
    if not itr:
        return None, f"outer aggregation {agg!r} has no faithful iterator", tables_used
    low = (formula or "").lower()
    reaches_param = "[parameters]" in low
    if not reaches_param and inline_calcs:
        reaches_param = any(("[" + str(k).lower() + "]") in low for k in inline_calcs)
    if not param_resolver or not reaches_param:
        return None, "not a parameter-driven row calc", tables_used
    inner, reason, tables, dtype = translate_tableau_calc_to_column_dax_typed(
        formula, resolver, known_tables=known_tables, relationships=relationships,
        param_resolver=param_resolver, inline_calcs=inline_calcs)
    if inner is None:
        return None, reason, tables
    if a in ("SUM", "AVG", "MEDIAN") and dtype != "number":
        return None, f"{a}X requires a numeric expression, got {dtype}", tables
    if len(tables) != 1:
        return None, "aggregated param row calc must reference exactly one fact table", tables
    table = next(iter(tables))
    dax = f"{itr}({_dax_table(table)}, {inner})"
    leak = validate_dax(dax)
    if leak:
        return None, f"emit guardrail: {leak}", tables
    return dax, "ok", tables


# --- Parameter dispatchers -------------------------------------------------------------------
# A Tableau "control surface" calc: CASE [Parameters].[P] WHEN 1 THEN <metric a> WHEN 2 THEN
# <metric b> ... END, driven by a slicer and projected by the visuals the dashboard is built
# around. It already translates to a DAX SWITCH -- but ALL-OR-NOTHING: a single branch the
# translator cannot render stubs the WHOLE measure to BLANK(), so every selection goes blank,
# including the n-1 whose DAX was already in hand. Measured on corpus workbook 0088
# (salesforce_nonprofit_case_mgmt): ``Sort By`` had 3 of 4 branches translated and ``Select
# Metric`` 3 of 4, yet both emitted BLANK() and between them blanked 5 visuals -- the largest
# single cause of empty charts in the corpus. See ``translate_param_dispatcher_calc``.

def _dispatcher_branch_label(val_toks):
    """Render a WHEN value back to readable Tableau text for the report (never re-parsed)."""
    out = []
    for kind, v in val_toks or ():
        if kind == "str":
            out.append('"%s"' % v)
        elif kind == "field":
            out.append("[%s]" % v)
        elif kind == "qfield":
            out.append(".".join("[%s]" % p for p in v))
        elif kind == "datelit":
            out.append("#%s#" % v)
        else:
            out.append(str(v))
    return " ".join(out)


def _split_param_dispatcher(toks):
    """Slice ``CASE [Parameters].[P] WHEN v THEN r ... [ELSE z] END`` into its parts.

    Returns ``{"head": <qfield tok>, "branches": [(value_toks, body_toks)], "else_toks": [...]|None}``
    -- or ``None`` for anything that is not EXACTLY that shape, which is the fail-closed gate for
    the whole partial-dispatcher rescue. Deliberately strict: the comparand must be a single
    ``[Parameters].[X]`` token (a dispatcher is a parameter switch by definition; a CASE over a
    data field is a different construct with different semantics, and the searched form
    ``CASE WHEN <cond> THEN`` has no comparand at all).

    Scanning is token-level, so a nested ``IF``/``CASE`` (which carries its own ``END``), a
    parenthesised sub-expression, and a ``{FIXED ...}`` LOD in a branch body are all traversed
    without their keywords being mistaken for the dispatcher's own: ``kwdepth`` tracks nested
    IF/CASE...END pairs and ``depth`` tracks ``(``/``{`` nesting, and only a WHEN/THEN/ELSE/END
    seen at depth 0 AND kwdepth 0 terminates a slice.
    """
    if not toks or len(toks) < 6:
        return None
    if toks[0][0] != "id" or str(toks[0][1]).upper() != "CASE":
        return None
    head = toks[1]
    if head[0] != "qfield" or not head[1] or str(head[1][0]).strip().lower() != "parameters":
        return None
    if not (toks[2][0] == "id" and str(toks[2][1]).upper() == "WHEN"):
        return None
    branches, else_toks = [], None
    val, body = [], []
    mode = "val"
    depth = kwdepth = 0
    saw_end = False
    i = 3
    while i < len(toks):
        kind, v = toks[i]
        up = str(v).upper() if kind == "id" else ""
        if kind == "id" and up in ("IF", "CASE") and depth == 0:
            kwdepth += 1
        elif kind == "id" and up == "END" and depth == 0 and kwdepth > 0:
            kwdepth -= 1
        elif kind == "op" and v in "({":
            depth += 1
        elif kind == "op" and v in ")}":
            depth -= 1
            if depth < 0:
                return None
        elif depth == 0 and kwdepth == 0 and kind == "id" and up in ("WHEN", "THEN", "ELSE", "END"):
            if up == "THEN":
                if mode != "val" or not val:
                    return None
                mode, body = "body", []
            elif up == "WHEN":
                if mode != "body" or not body:
                    return None
                branches.append((val, body))
                val, mode = [], "val"
            elif up == "ELSE":
                if mode != "body" or not body:
                    return None
                branches.append((val, body))
                else_toks, mode = [], "else"
            else:  # our END
                if mode == "body" and body:
                    branches.append((val, body))
                elif not (mode == "else" and else_toks):
                    return None
                saw_end = True
                i += 1
                break
            i += 1
            continue
        (val if mode == "val" else (body if mode == "body" else else_toks)).append(toks[i])
        i += 1
    if not saw_end or i != len(toks) or not branches:
        return None
    return {"head": head, "branches": branches, "else_toks": else_toks}


def is_param_dispatcher_calc(formula):
    """True when ``formula`` is a parameter dispatcher (``CASE [Parameters].[P] WHEN ... END``).

    Used by the caller to keep a dispatcher out of the stub-reference pool it offers to OTHER
    dispatchers: a rescued dispatcher's DAX is real, so letting one point at another could close a
    measure-reference cycle. A plain stub is always ``BLANK()`` and can never do that.
    """
    try:
        toks = _tokenize((formula or "").strip())
    except _CalcError:
        return False
    if not toks:
        return False
    return _split_param_dispatcher(toks) is not None


def translate_param_dispatcher_calc(formula, resolver, param_resolver=None, measure_refs=None,
                                    known_tables=None, inline_calcs=None, related_tables=None,
                                    conformed_hubs=None, stub_measure_refs=None,
                                    exclude_keys=None, filter_graph=None, measure_tables=None):
    """Rescue a PARAMETER DISPATCHER that stubs wholesale because ONE branch will not translate.

    ``CASE [Parameters].[P] WHEN 1 THEN <a> WHEN 2 THEN <b> WHEN 3 THEN <c> END`` is a dashboard's
    control surface. Today one bad branch takes the entire measure to ``BLANK()`` and every
    selection renders empty. Here each branch is probed INDEPENDENTLY through the real translator
    and the dispatcher is rebuilt from the branches that survive, so the n-1 good selections work.

    A failing branch is handled one of two ways:

      * **self-healing reference** -- when its body is a bare ``[X]`` naming a SIBLING calc this
        model emits as its own measure (``stub_measure_refs``), the branch KEEPS its slot and
        references that measure. It reads blank today (the sibling is itself a ``BLANK()`` stub)
        -- exactly what the whole dispatcher did before -- and becomes correct for free the moment
        that sibling's own translation lands, with no change here. This is why the structure is
        preserved rather than pruned wherever it can be.
      * **pruned** -- anything else (an unresolved field, an unsupported construct) is dropped from
        the rebuilt SWITCH, so that one selection returns BLANK while the others work.

    Fail-closed, and additive -- ``None`` (caller keeps the existing inert stub) unless ALL hold:

      * a ``param_resolver`` is supplied and the formula is exactly the dispatcher shape
        (``_split_param_dispatcher``) with >= 2 WHEN branches;
      * at least ONE branch translates on its own merits -- otherwise the rebuild would be a SWITCH
        of nothing but blanks, which is no more faithful than the stub but WOULD be counted as
        translated, i.e. precisely the "structurally valid, semantically absent" failure this
        rescue exists to remove (corpus ``Select Metric Decimal``, whose only branch is a blank,
        correctly stays a stub);
      * at least one branch actually needed repair (otherwise the plain translator already had it);
      * the rebuilt token stream translates through ``_translate_measure_toks`` -- the SAME parser,
        single-table guard, type check and emit guardrail as any other measure. No DAX is composed
        here; this function only prunes and re-points branches.

    ``exclude_keys`` pins the calc's own names out of the self-healing pool (no self-reference).

    Returns ``(dax|None, reason, detail)`` where ``detail`` is
    ``{"live": [<branch>], "blank": [{branch, measure, reason}], "dropped": [{branch, reason}]}``
    -- the record that keeps a partially-rebuilt dispatcher from going silent once it leaves the
    needs-review list.
    """
    detail = {"live": [], "blank": [], "dropped": []}
    if not param_resolver:
        return None, "no parameter resolver", detail
    try:
        toks = _tokenize((formula or "").strip())
    except _CalcError as e:
        return None, str(e), detail
    parts = _split_param_dispatcher(toks)
    if parts is None:
        return None, "not a parameter dispatcher", detail
    head = (parts["head"][0], list(parts["head"][1]))
    branches, else_toks = parts["branches"], parts["else_toks"]
    if len(branches) < 2:
        return None, "parameter dispatcher has a single branch", detail

    def _run(stream, refs):
        return _translate_measure_toks(
            stream, resolver, param_resolver=param_resolver, measure_refs=refs,
            known_tables=known_tables, inline_calcs=inline_calcs,
            related_tables=related_tables, conformed_hubs=conformed_hubs,
            filter_graph=filter_graph, measure_tables=measure_tables)

    skip = {str(k or "").strip().lower() for k in (exclude_keys or ())}
    pool = {str(k or "").strip().lower(): v for k, v in (stub_measure_refs or {}).items()}
    slots, extra = [], {}
    for val, body in branches:
        label = _dispatcher_branch_label(val)
        probe = [("id", "CASE"), head, ("id", "WHEN")] + list(val) + [("id", "THEN")] \
            + list(body) + [("id", "END")]
        bdax, why, _bt, _bd = _run(probe, measure_refs)
        if bdax is not None:
            slots.append((val, body, "live"))
            detail["live"].append(label)
            continue
        target = None
        if len(body) == 1 and body[0][0] == "field":
            key = str(body[0][1] or "").strip().lower()
            if key and key not in skip:
                target = pool.get(key)
        if target is not None:
            slots.append((val, body, "healed"))
            extra[str(body[0][1] or "").strip().lower()] = target
            detail["blank"].append({"branch": label, "measure": target[0], "reason": why})
        else:
            detail["dropped"].append({"branch": label, "reason": why})
    if not detail["live"]:
        return None, "no parameter-dispatcher branch translates", detail
    if not detail["blank"] and not detail["dropped"]:
        # Every WHEN branch translates on its own, so the only thing left that can be wrong is the
        # ELSE. Confirm against the INTACT formula: a dispatcher the plain translator already
        # handles must never be re-emitted through this path (there is one emit path per calc).
        whole, _wwhy, _wt, _wd = _run(list(toks), measure_refs)
        if whole is not None or not else_toks:
            return None, "parameter dispatcher needs no branch repair", detail

    refs = dict(measure_refs or {})
    refs.update(extra)
    healed_any = bool(detail["blank"])

    def _rebuild(include_healed, with_else):
        out = [("id", "CASE"), head]
        for val, body, kind in slots:
            if kind == "healed" and not include_healed:
                continue
            out += [("id", "WHEN")] + list(val) + [("id", "THEN")] + list(body)
        if with_else:
            out += [("id", "ELSE")] + list(else_toks)
        out.append(("id", "END"))
        return out

    # Candidate rebuilds, MOST FAITHFUL FIRST, each handed to the same translator; the first that
    # survives its parse, type check and emit guardrail wins. The descent is what keeps a
    # mistyped sibling out of the model: a stub whose declared type cannot share a SWITCH with the
    # live branches is rejected by the parser's own return-type check, and the branch is pruned on
    # the next candidate instead of being emitted as mistyped DAX.
    options = [(h, e)
               for h in ([True, False] if healed_any else [True])
               for e in ([True, False] if else_toks else [False])]
    last = "parameter dispatcher did not translate after branch repair"
    for include_healed, with_else in options:
        dax, why, _t, _d = _run(_rebuild(include_healed, with_else), refs)
        if dax is None:
            last = why
            continue
        if not include_healed:
            detail["dropped"].extend(
                {"branch": b["branch"], "reason": b["reason"]} for b in detail["blank"])
            detail["blank"] = []
        if else_toks and not with_else:
            detail["dropped"].append({"branch": "ELSE", "reason": last})
        return dax, "ok", detail
    return None, last, detail


def _addressing_fact_guard(tables_used, required_facts):
    # When a TRUSTED order_resolver redirected the ORDERBY to a related Date dimension (collecting
    # the fact its relationship requires into ``required_facts``), the redirect is faithful ONLY if
    # every aggregate/partition table is that fact -- otherwise sorting an aggregate of an UNRELATED
    # table by the calendar key would not propagate through any relationship and the window would be
    # wrong. Returns a fallback reason when the aggregate strays outside the required fact(s); ""
    # (falsy) when there was no redirect or the aggregate lives on the fact (the common case).
    if not required_facts:
        return ""
    if any(t not in required_facts for t in tables_used):
        return ("cross-table terms (the date-axis addressing dimension is unrelated to the "
                "aggregate's table)")
    return ""


def _orderby_clause(order_by, resolver, tables_used, order_resolver=None, required_facts=None):
    # order_by items are a caption or a (caption, "ASC"|"DESC") pair. An explicit order is
    # REQUIRED for every table calc (the window functions omit <relation>, so DAX requires an
    # ORDERBY). Returns None when no order is supplied -> the caller falls back.
    #
    # ``order_resolver`` (optional) is a TRUSTED addressing redirect consulted before the normal
    # resolver: when it resolves a caption (e.g. a continuous-date axis pill -> the marked-calendar
    # key ``Date[Date]`` on a RELATED Date dimension), that column is emitted but its home table is
    # deliberately NOT recorded in ``tables_used`` -- it is a related addressing dimension, not a
    # cross-table aggregate term, so it must not trip the single-table guard. A redirect MAY carry a
    # 4th tuple element, the FACT table its date relationship requires the aggregate to live on;
    # that fact is collected into ``required_facts`` so the caller can fail-closed when the inner
    # aggregate is on an UNRELATED table (ordering it by the calendar would not propagate). Defaults
    # to None, in which case every caption flows through ``resolver`` exactly as before (byte-identical).
    parts = []
    for item in order_by:
        if isinstance(item, (tuple, list)):
            cap = item[0]
            direction = str(item[1]).upper() if len(item) > 1 and item[1] else "ASC"
        else:
            cap, direction = item, "ASC"
        if direction not in ("ASC", "DESC"):
            raise _CalcError(f"invalid sort direction {direction!r}")
        redirected = order_resolver(cap) if order_resolver else None
        if redirected is not None:
            table, col = redirected[0], redirected[1]  # trusted redirect: do NOT add to tables_used
            if required_facts is not None and len(redirected) > 3 and redirected[3]:
                required_facts.add(redirected[3])
        else:
            resolved = resolver(cap)
            if resolved is None:
                raise _CalcError(f"unresolved/ambiguous order-by field [{cap}]")
            table, col, _ty = resolved
            tables_used.add(table)
        parts.append(f"{_dax_table(table)}{_dax_col(col)}, {direction}")
    if not parts:
        return None
    return "ORDERBY(" + ", ".join(parts) + ")"


def _order_captions(order_by):
    # The bare field captions from an order_by spec (each item is a caption or a
    # (caption, "ASC"|"DESC") pair); the sort DIRECTION is dropped -- callers that need the raw
    # addressing columns (RANK) don't depend on it.
    return [item[0] if isinstance(item, (tuple, list)) else item for item in order_by]


def _resolve_refs(captions, resolver, tables_used, order_resolver=None, required_facts=None):
    # Resolve a list of field captions to raw ``'Table'[Column]`` DAX references (recording each
    # home table in ``tables_used``); raises on any unresolved/ambiguous caption. ``order_resolver``
    # (optional) is the same TRUSTED addressing redirect as in ``_orderby_clause``: a redirected
    # column is emitted but its table is NOT recorded in ``tables_used`` (a related addressing
    # dimension, not a cross-table term), and its required FACT (4th tuple element) is collected into
    # ``required_facts``. Defaults to None -> byte-identical resolver-only behavior.
    refs = []
    for cap in captions:
        redirected = order_resolver(cap) if order_resolver else None
        if redirected is not None:
            table, col = redirected[0], redirected[1]  # trusted redirect: do NOT add to tables_used
            if required_facts is not None and len(redirected) > 3 and redirected[3]:
                required_facts.add(redirected[3])
        else:
            resolved = resolver(cap)
            if resolved is None:
                raise _CalcError(f"unresolved/ambiguous field [{cap}]")
            table, col, _ty = resolved
            tables_used.add(table)
        refs.append(f"{_dax_table(table)}{_dax_col(col)}")
    return refs


def _emit_rank(name, p, mark_refs, part_refs):
    # name in _TABLECALC_RANKLIKE; p is a measure-context _Parser positioned just after the '('.
    # mark_refs enumerate the marks (partition + addressing columns); part_refs are the partition
    # subset. Computes the current mark's rank (or partition total) among all marks in its partition.
    inner = p._expr()  # measure-context inner; an aggregate (a bare row-level field falls back)
    p._tc_inner_type = inner[1]
    is_total = name == "TOTAL"
    if not is_total and inner[1] != "number":
        # The RANK family ranks a numeric measure; TOTAL re-aggregates any supported inner
        # aggregate, including a date one (e.g. TOTAL(MIN([Order Date]))).
        raise _CalcError(f"{name} requires a numeric expression")
    # RANK/RANK_DENSE/RANK_MODIFIED default DESC (highest value -> rank 1); RANK_PERCENTILE defaults
    # ASC (lowest value -> 0.0). TOTAL takes no direction argument.
    direction = "ASC" if name == "RANK_PERCENTILE" else "DESC"
    if not is_total:
        k, v = p._peek()
        if k == "op" and v == ",":
            p._next()
            dk, dv = p._peek()
            if dk != "str" or str(dv).lower() not in ("asc", "desc"):
                raise _CalcError(f"{name} direction must be 'asc' or 'desc'")
            direction = str(dv).upper()
            p._next()
    p._expect_op(")")
    marks = "ALLSELECTED(" + ", ".join(mark_refs) + ")"
    if part_refs:
        # Restrict to the current partition: each partition column pinned to its mark value.
        pred = " && ".join(f"{c} = SELECTEDVALUE({c})" for c in part_refs)
        relation = f"FILTER({marks}, {pred})"
    else:
        relation = marks
    # SUBTOTAL / GRAND TOTAL ROW. A Tableau table calc is evaluated inside its own window, and on a
    # total row that window collapses to a SINGLE mark -- so every rank there is 1 (and a percentile
    # 0.0), which is what the source renders. In DAX the addressing column is simply out of scope on
    # that row, so `CALCULATE(<inner>)` yields the TOTAL's value and RANKX happily ranks that total
    # against the individual marks -- returning a middle ordinal that corresponds to nothing. Measured
    # against a customer render: a rank total came out 9 where the source shows 1, and because a
    # composite score was built from three such ranks the error propagated into a headline number
    # (96.30 against the source's 100.5 = 101 - (0.15 + 0.20 + 0.20) * 1 -- an identity that only
    # holds when each constituent rank is 1). Guarding on ISINSCOPE of the ADDRESSING columns
    # reproduces the single-mark window; a calc with no addressing column keeps its previous shape.
    addr_refs = [c for c in mark_refs if c not in set(part_refs or ())]
    in_window = " && ".join(f"ISINSCOPE({c})" for c in addr_refs) if addr_refs else None
    if name in _TABLECALC_RANK:
        ties = "Skip" if name == "RANK" else "Dense"  # competition vs dense ranking
        ranked = f"RANKX({relation}, CALCULATE({inner[0]}), , {direction}, {ties})"
        return ranked if in_window is None else f"IF({in_window}, {ranked}, 1)"
    if is_total:
        # Recompute the inner aggregate over every addressing mark in the current partition. On a
        # total row the single-mark window IS that re-aggregation, so this needs no guard.
        return f"CALCULATE({inner[0]}, {relation})"
    # RANK_MODIFIED / RANK_PERCENTILE: modified-competition rank by counting marks on the
    # "better-or-equal" side of the current mark (DESC counts values >= the current value, ASC
    # counts values <=), so tied marks all take the HIGHEST ordinal. RANK_PERCENTILE normalises
    # that to (rank - 1) / (N - 1) -- 0.0 for the lowest mark, 1.0 for the highest, 0.0 if N == 1.
    op = ">=" if direction == "DESC" else "<="
    prefix = (
        f"VAR _rel = {relation} "
        f"VAR _cur = CALCULATE({inner[0]}) "
        f"VAR _rank = COUNTROWS(FILTER(_rel, CALCULATE({inner[0]}) {op} _cur)) "
    )
    if name == "RANK_MODIFIED":
        body = "_rank"
        collapsed = "1"
    else:
        body = "DIVIDE(_rank - 1, COUNTROWS(_rel) - 1, 0)"
        collapsed = "0"  # a one-mark window is the degenerate N == 1 case
    if in_window is None:
        return prefix + f"RETURN {body}"
    return prefix + f"RETURN IF({in_window}, {body}, {collapsed})"


def _partitionby_clause(partition_by, resolver, tables_used):
    cols = []
    for cap in partition_by:
        resolved = resolver(cap)
        if resolved is None:
            raise _CalcError(f"unresolved/ambiguous partition field [{cap}]")
        table, col, _ty = resolved
        tables_used.add(table)
        cols.append(f"{_dax_table(table)}{_dax_col(col)}")
    if not cols:
        return None
    return "PARTITIONBY(" + ", ".join(cols) + ")"


# Tableau's two documented partition ANCHORS for a window bound. Every WINDOW_* entry in the
# reference repeats the same sentence: "The window is defined by means of offsets from the current
# row. Use FIRST()+n and LAST()-n for offsets from the first or last row in the partition."
# The values are DAX ABS positions: 1 is the partition's first row, -1 its last.
_WINDOW_ANCHORS = {"FIRST": 1, "LAST": -1}


def _parse_window_bound(p):
    """Parse one Tableau ``WINDOW_*`` bound -> ``(value, "REL"|"ABS")``.

    Two documented forms, and only those:

      * an (optionally signed) INTEGER literal -- an offset RELATIVE to the current row (``-2`` is
        two rows back, ``0`` the current row) -> ``REL``;
      * a partition ANCHOR -- ``FIRST()``, ``FIRST()+n``, ``LAST()``, ``LAST()-n`` -> ``ABS``, DAX's
        absolute position within the partition (``1`` first row, ``-1`` last row).

    The anchor arithmetic is Tableau's own: ``FIRST()`` is the first row (ABS ``1``), so ``FIRST()+n``
    is the (n+1)-th row (ABS ``1 + n``) -- which is exactly the reference's worked example, where
    ``WINDOW_SUM(SUM([Profit]), FIRST()+1, 0)`` sums "from the **second** row to the current row".
    Symmetrically ``LAST()`` is the last row (ABS ``-1``) and ``LAST()-n`` is ABS ``-(1 + n)``.

    A useful consistency check falls out of this and is locked by tests: ``WINDOW_SUM(x, FIRST(), 0)``
    emits ``WINDOW(1, ABS, 0, REL, ...)``, byte-identical to the already oracle-certified frame that
    ``RUNNING_SUM(x)`` emits -- which is what those two Tableau forms mean.

    ``FIRST()-n`` and ``LAST()+n`` point OUTSIDE the partition. Tableau documents neither form, so how
    it clamps them is unverified: they raise, and the caller falls back to a faithful stub rather than
    guess. Any other bound (a parameter, a nested expression, a float) raises for the same reason.
    """
    k, v = p._peek()
    if k == "id" and v.upper() in _WINDOW_ANCHORS:
        anchor = v.upper()
        base = _WINDOW_ANCHORS[anchor]
        p._next()
        p._expect_op("(")
        p._expect_op(")")
        k, v = p._peek()
        if not (k == "op" and v in "+-"):
            return base, "ABS"
        # Only the documented direction moves INTO the partition: FIRST()+n, LAST()-n.
        inward = "+" if anchor == "FIRST" else "-"
        if v != inward:
            raise _CalcError(
                f"WINDOW bound {anchor}(){v}n points outside the partition; Tableau documents only "
                f"{anchor}(){inward}n")
        p._next()
        k, v = p._peek()
        if k != "num" or "." in v:
            raise _CalcError(f"WINDOW bound {anchor}(){inward} must be offset by an integer literal")
        p._next()
        offset = int(v)
        if offset < 0:
            raise _CalcError(f"WINDOW bound {anchor}() offset must not be negative")
        # FIRST()+n -> ABS 1+n (n rows INTO the partition); LAST()-n -> ABS -(1+n).
        return (base + offset if anchor == "FIRST" else base - offset), "ABS"

    sign = ""
    if k == "op" and v in "+-":
        if v == "-":
            sign = "-"
        p._next()
        k, v = p._peek()
    if k != "num" or "." in v:
        raise _CalcError("WINDOW bound must be an integer literal or a FIRST()/LAST() anchor")
    p._next()
    return int(sign + v), "REL"


def _window_frame(p, spec, default):
    """Optional Tableau moving-window bounds on a WINDOW_* call: ``WINDOW_*(expr, start, end)``.

    With no ``, start, end`` tail the frame is ``default`` (the whole partition). With one, each bound
    is parsed by :func:`_parse_window_bound` into a value plus its DAX positioning mode:

      * integer literals -> ``WINDOW(start, REL, end, REL, spec)`` -- a moving frame relative to the
        current row (oracle-certified faithful for SUM/AVG/MIN/MAX/COUNT to ~1e-15, edge-clamped
        exactly as Tableau clamps a moving window at the partition boundary);
      * ``FIRST()``/``LAST()`` anchors -> ``ABS`` positions, so the two modes MIX in one frame:
        ``WINDOW_MAX(x, FIRST(), 0)`` -> ``WINDOW(1, ABS, 0, REL, spec)``.

    An unparseable bound raises, and the caller falls back to a faithful stub.
    """
    k, v = p._peek()
    if not (k == "op" and v == ","):
        return default
    p._next()
    start, start_mode = _parse_window_bound(p)
    p._expect_op(",")
    end, end_mode = _parse_window_bound(p)
    return f"WINDOW({start}, {start_mode}, {end}, {end_mode}, {spec})"


def _table_calc_result_type(name, inner_type):
    """The dtype a table-calc head yields, given its inner expression's dtype.

    Most heads are numeric: they count, position, rank, or sum/average. Three families are
    VALUE-PRESERVING and must carry the inner type through -- MIN/MAX windows re-pick an existing
    value, LOOKUP re-evaluates the same expression at another row, and TOTAL re-aggregates the same
    inner aggregate over a wider scope. Typing those ``number`` would make a legitimate date
    comparison (``ATTR([Order Date]) = WINDOW_MAX(MAX([Order Date]))``) look like incomparable types.
    """
    aggx = _TABLECALC_X.get(name) or _TABLECALC_WINDOW_X.get(name)
    if aggx in ("MINX", "MAXX") or name in ("LOOKUP", "TOTAL"):
        return inner_type
    return "number"


def _emit_table_calc(name, p, spec):
    # p is a measure-context _Parser positioned just after the table-calc's '('. spec is the
    # "ORDERBY(...)[, PARTITIONBY(...)]" addressing tail shared by every window function.
    whole = f"WINDOW(1, ABS, -1, ABS, {spec})"  # first -> last row of the partition
    if name in _TABLECALC_POSITION:
        p._expect_op(")")
        if name == "INDEX":
            # Tableau INDEX() is the 1-based row position within the partition.
            return f"ROWNUMBER({spec})"
        if name == "SIZE":
            return f"COUNTROWS({whole})"
        if name == "FIRST":
            # offset to the first row: 0 on the first row, -1 on the second, ...
            return f"1 - ROWNUMBER({spec})"
        # LAST: offset to the last row: 0 on the last row, 1 on the previous, ...
        return f"COUNTROWS({whole}) - ROWNUMBER({spec})"
    inner = p._expr()  # measure-context inner (must be an aggregate, else it falls back)
    p._tc_inner_type = inner[1]
    if name in _TABLECALC_X or name in _TABLECALC_WINDOW_X:
        aggx = _TABLECALC_X.get(name) or _TABLECALC_WINDOW_X[name]
        if aggx in ("SUMX", "AVERAGEX") and inner[1] != "number":
            raise _CalcError(f"{name} requires a numeric expression")
        if aggx in ("MINX", "MAXX") and inner[1] not in ("number", "date"):
            raise _CalcError(f"{name} requires a numeric/date expression")
        if name in _TABLECALC_X:
            # RUNNING_*: the partition's first row (1, ABS) to the current row (0, REL). No bounds.
            frame = f"WINDOW(1, ABS, 0, REL, {spec})"
        else:
            # WINDOW_*: the whole partition by default, or an explicit moving (start, end) frame.
            frame = _window_frame(p, spec, whole)
        p._expect_op(")")
        return f"{aggx}({frame}, CALCULATE({inner[0]}))"
    if name in _TABLECALC_COUNT_X:
        # COUNT counts non-blank marks; any inner type is valid (it counts, not sums). RUNNING_COUNT
        # frames partition-start -> current; WINDOW_COUNT defaults to the whole partition but, like
        # the other WINDOW_* aggregates, accepts an explicit moving (start, end) frame.
        if name == "RUNNING_COUNT":
            frame = f"WINDOW({_TABLECALC_COUNT_X[name]}, {spec})"
        else:
            frame = _window_frame(p, spec, whole)
        p._expect_op(")")
        return f"COUNTX({frame}, CALCULATE({inner[0]}))"
    if name in _TABLECALC_STAT_X:
        # Whole-partition statistical aggregates. Explicit moving bounds are intentionally NOT
        # enabled here (sample STDEV/VAR are undefined on a 1-row edge frame, so the moving form is
        # not oracle-certified); a trailing bounds argument trips the ')' below -> faithful fallback.
        if inner[1] != "number":
            raise _CalcError(f"{name} requires a numeric expression")
        p._expect_op(")")
        return f"{_TABLECALC_STAT_X[name]}({whole}, CALCULATE({inner[0]}))"
    if name == "WINDOW_PERCENTILE":
        # WINDOW_PERCENTILE(<agg>, k): the k-th percentile (k in 0..1) over the whole partition.
        # PERCENTILEX.INC uses linear interpolation, matching Tableau's WINDOW_PERCENTILE (verified
        # faithful against an independent pandas quantile on the live engine). Moving bounds are not
        # certified here -> a trailing bounds argument trips the ')' below and falls back.
        if inner[1] != "number":
            raise _CalcError("WINDOW_PERCENTILE requires a numeric expression")
        p._expect_op(",")
        k = p._expect_number(p._expr())
        p._expect_op(")")
        return f"PERCENTILEX.INC({whole}, CALCULATE({inner[0]}), {k[0]})"
    if name == "LOOKUP":
        p._expect_op(",")
        offset = p._expect_number(p._expr())
        p._expect_op(")")
        # Tableau LOOKUP(expr, offset): value of expr at a row offset (signed) from the current
        # row along the addressing -> OFFSET picks that row, CALCULATE re-evaluates expr there.
        return f"CALCULATE({inner[0]}, OFFSET({offset[0]}, {spec}))"
    raise _CalcError(f"unsupported table calculation {name}")


def translate_tableau_table_calc_to_dax(formula, resolver, partition_by=(), order_by=(),
                                        known_tables=None, order_resolver=None,
                                        param_resolver=None, measure_refs=None,
                                        related_tables=None, conformed_hubs=None,
                                        inline_calcs=None, filter_graph=None,
                                        measure_tables=None):
    """Translate a Tableau TABLE CALCULATION to a modern-DAX window-function measure.

    Same (dax|None, reason, tables_used) shape as the other entry points, plus the explicit
    addressing a table calc needs (and which the .tds does not carry): ``partition_by`` is an
    iterable of field captions (Tableau's Compute-Using partition) and ``order_by`` is an
    iterable of captions or ``(caption, "ASC"|"DESC")`` pairs (the addressing sort). An order
    spec is REQUIRED; without one the calc falls back.

    ``param_resolver`` (name -> "[Measure]" | (ref, dtype) | None) | None: the SAME resolver the
    measure path already receives, threaded here so a table calc written over a Tableau parameter
    (``WINDOW_MAX([Parameters].[Top N?])``) resolves it to the ``[<Param> Value]`` picker measure
    ``emit_value_parameters`` emits alongside. ``None`` (the historical default, and every caller
    that does not pass one) leaves the parameter unmodeled and keeps output byte-identical.

    Supported (the inner expression is translated in measure context, so it must be an
    aggregation):
      * ``INDEX()`` -> ``ROWNUMBER(ORDERBY(...)[, PARTITIONBY(...)])``
      * ``SIZE()``  -> ``COUNTROWS(WINDOW(1, ABS, -1, ABS, <spec>))``
      * ``FIRST()`` -> ``1 - ROWNUMBER(<spec>)``    ``LAST()`` -> ``COUNTROWS(WINDOW(...)) - ROWNUMBER(<spec>)``
      * ``RUNNING_SUM/AVG/MIN/MAX/COUNT(<agg>)`` -> ``<X>(WINDOW(1, ABS, 0, REL, <spec>), CALCULATE(<agg>))``
      * ``WINDOW_SUM/AVG/MIN/MAX/COUNT(<agg>)``  -> ``<X>(WINDOW(1, ABS, -1, ABS, <spec>), CALCULATE(<agg>))``
      * ``WINDOW_SUM/AVG/MIN/MAX/COUNT(<agg>, start, end)`` (integer-literal moving bounds) ->
        ``<X>(WINDOW(start, REL, end, REL, <spec>), CALCULATE(<agg>))`` (e.g. a trailing-3 mean
        ``WINDOW_AVG(SUM([Sales]), -2, 0)``); FIRST()/LAST()/expression bounds fall back.
      * ``WINDOW_MEDIAN/STDEV/STDEVP/VAR/VARP(<agg>)`` -> ``<X>(WINDOW(1, ABS, -1, ABS, <spec>), CALCULATE(<agg>))``
      * ``WINDOW_PERCENTILE(<agg>, k)`` -> ``PERCENTILEX.INC(WINDOW(1, ABS, -1, ABS, <spec>), CALCULATE(<agg>), k)``
      * ``LOOKUP(<agg>, offset)`` -> ``CALCULATE(<agg>, OFFSET(offset, <spec>))``
      * ``RANK(<agg>[, 'asc'|'desc'])`` / ``RANK_DENSE(<agg>[, 'asc'|'desc'])`` ->
        ``RANKX(FILTER(ALLSELECTED(<mark cols>), <partition col> = SELECTEDVALUE(<partition col>)),
        CALCULATE(<agg>), , <DESC|ASC>, <Skip|Dense>)`` -- competition vs dense ranking of each
        mark's value within its partition (the FILTER is dropped when there is no partition).
      * ``RANK_MODIFIED/RANK_PERCENTILE(<agg>[, 'asc'|'desc'])`` -> a count of the marks on the
        better-or-equal side of the current mark over that same relation (modified-competition
        rank; percentile normalises it to ``(rank - 1) / (N - 1)``).
      * ``TOTAL(<agg>)`` -> ``CALCULATE(<agg>, <partition relation>)`` (re-aggregate over the partition).
    Each window function omits its <relation> argument; per the DAX spec that defaults to
    ``ALLSELECTED()`` of the ORDERBY/PARTITIONBY columns, so the result is correct when the
    measure is evaluated against the marks the addressing describes. Moving-window
    STDEV/VAR/MEDIAN/PERCENTILE and RANK_UNIQUE (addressing-order tiebreak) fall back for now.

    This is the DAX-pattern side of the seam; the orchestrator/viz layer supplies the real
    addressing once worksheets are parsed. Cross-table terms (inner + addressing spanning more
    than one table) fall back, consistent with the measure path.
    """
    tables_used = set()
    required_facts = set()
    f = (formula or "").strip()
    if not f:
        return None, "empty formula", tables_used
    try:
        toks = _tokenize(f)
        # Does this formula contain a table-calc head ANYWHERE (not just at position 0)? Answering
        # structurally, before parsing, keeps the historical fallback reasons byte-identical for
        # formulas that are not table calcs at all.
        heads = {t[1].upper() for i, t in enumerate(toks)
                 if t[0] == "id" and toks[i + 1:i + 2] == [("op", "(")]}
        if not (heads & _TABLE_CALCS):
            if len(toks) < 3 or toks[0][0] != "id" or toks[1] != ("op", "("):
                return None, "not a table calculation", tables_used
            return None, f"unsupported table calculation {toks[0][1]}", tables_used

        # Compile the addressing LAZILY, and separately per head family: RANK*/TOTAL consume raw
        # column refs while the window heads consume the ORDERBY/PARTITIONBY spec. Deferring means a
        # formula does exactly the resolution its heads actually need -- so an unresolvable order
        # field surfaces the same fallback reason it always did, rather than a reason borrowed from
        # the other family. Results are cached: every head in one formula shares one addressing.
        _cache = {}
        addr_tables = set()

        def _spec():
            if "spec" not in _cache:
                order_clause = _orderby_clause(order_by, resolver, addr_tables,
                                               order_resolver=order_resolver,
                                               required_facts=required_facts)
                if order_clause is None:
                    _cache["spec"] = None
                else:
                    part_clause = _partitionby_clause(partition_by, resolver, addr_tables)
                    _cache["spec"] = (order_clause if part_clause is None
                                      else f"{order_clause}, {part_clause}")
            return _cache["spec"]

        def _rank_refs():
            if "rank" not in _cache:
                part_refs = _resolve_refs(partition_by, resolver, addr_tables)
                addr_refs = _resolve_refs(_order_captions(order_by), resolver, addr_tables,
                                          order_resolver=order_resolver,
                                          required_facts=required_facts)
                _cache["rank"] = (part_refs, addr_refs)
            return _cache["rank"]

        p = _Parser(toks, resolver, tables_used, mode="measure", known_tables=known_tables,
                    param_resolver=param_resolver, measure_refs=measure_refs,
                    related_tables=related_tables, conformed_hubs=conformed_hubs,
                    inline_calcs=inline_calcs, filter_graph=filter_graph,
                    measure_tables=measure_tables,
                    tablecalc={"spec": _spec, "rank_refs": _rank_refs})
        result = p._expr()
        if p.pos != len(toks):
            raise _CalcError("unexpected trailing tokens after table calculation")
        if p.tablecalc_heads == 0:  # defensive: the structural pre-check said there was one
            return None, "not a table calculation", tables_used
        inner_tables = set(tables_used) | set(p.measure_ref_tables)
        tables_used |= addr_tables
        all_involved = tables_used | p.measure_ref_tables
        dax = result[0]
        if len(all_involved) > 1:
            # Allow star-schema addressing strictly when all ORDERBY/PARTITIONBY columns sit on
            # ONE table ``src_t`` AND an ACTIVE directed filter-propagation path ``src_t -> dst_t``
            # exists in ``filter_graph`` for every table in ``inner_tables`` (excluding conformed
            # hubs as transit nodes). Two facts sharing a one-directional dimension cannot filter
            # each other and therefore fail closed.
            _star_ok = False
            if (filter_graph and len(addr_tables) == 1 and inner_tables
                    and not required_facts):
                src_t = next(iter(addr_tables))
                _star_ok = all(p._can_filter(src_t, dst_t) for dst_t in inner_tables)
            if not _star_ok:
                return None, "cross-table terms (fields span multiple tables)", tables_used
        guard = _addressing_fact_guard(tables_used, required_facts)
        if guard:
            return None, guard, tables_used
        leak = validate_dax(dax)
        if leak:
            return None, f"emit guardrail: {leak}", tables_used
        return dax, "ok", tables_used
    except _CalcError as e:
        return None, str(e), tables_used


def translate_percent_diff_to_dax(base_formula, resolver, partition_by=(), order_by=(),
                                  known_tables=None, order_resolver=None):
    """Translate a *percent-difference-from-the-previous-row* quick table calc to faithful DAX.

    Tableau's percent-difference-from-prior over a base aggregate ``X`` is
    ``(X - LOOKUP(X, -1)) / ABS(LOOKUP(X, -1))``. The prior-row value reuses the very same OFFSET
    picker as :func:`translate_tableau_table_calc_to_dax`'s ``LOOKUP`` handler, so the result is::

        DIVIDE((X) - CALCULATE(X, OFFSET(-1, <spec>)), ABS(CALCULATE(X, OFFSET(-1, <spec>))))

    where ``<spec>`` is the ``ORDERBY(...)[, PARTITIONBY(...)]`` addressing. On the FIRST row of each
    partition ``OFFSET(-1, ...)`` yields blank, so ``prev`` is BLANK and ``DIVIDE`` returns BLANK --
    matching Tableau's null first row (no prior to compare against). Division by a zero prior is
    likewise BLANK via ``DIVIDE``.

    ``base_formula`` is the Tableau aggregate the calc is computed over -- a directly aggregated pill
    (``SUM([Sales])``) or an already-inlined calc base (``ZN(COUNT(<object-id>)) + 100``). It is
    translated in measure context and must be a single numeric aggregate spanning one table. Same
    ``(dax|None, reason, tables_used)`` shape as the other entry points; an order spec is REQUIRED.
    """
    tables_used = set()
    required_facts = set()
    f = (base_formula or "").strip()
    if not f:
        return None, "empty base formula", tables_used
    try:
        toks = _tokenize(f)
        p = _Parser(toks, resolver, tables_used, mode="measure", known_tables=known_tables)
        inner = p._expr()
        if p.pos != len(toks):
            raise _CalcError("unexpected trailing tokens after percent-difference base aggregate")
        if inner[1] != "number":
            return None, "percent difference requires a numeric base aggregate", tables_used
        order_clause = _orderby_clause(order_by, resolver, tables_used,
                                       order_resolver=order_resolver, required_facts=required_facts)
        if order_clause is None:
            return None, "percent difference requires an explicit order-by spec", tables_used
        part_clause = _partitionby_clause(partition_by, resolver, tables_used)
        spec = order_clause if part_clause is None else f"{order_clause}, {part_clause}"
        if len(tables_used) > 1:
            return None, "cross-table terms (fields span multiple tables)", tables_used
        guard = _addressing_fact_guard(tables_used, required_facts)
        if guard:
            return None, guard, tables_used
        prev = f"CALCULATE({inner[0]}, OFFSET(-1, {spec}))"
        dax = f"DIVIDE(({inner[0]}) - {prev}, ABS({prev}))"
        leak = validate_dax(dax)
        if leak:
            return None, f"emit guardrail: {leak}", tables_used
        return dax, "ok", tables_used
    except _CalcError as e:
        return None, str(e), tables_used


def translate_difference_to_dax(base_formula, resolver, partition_by=(), order_by=(),
                                known_tables=None, order_resolver=None):
    """Translate a *difference-from-the-previous-row* quick table calc to faithful DAX.

    Tableau's difference-from-prior over a base aggregate ``X`` is ``X - LOOKUP(X, -1)``. The
    prior-row value reuses the very same OFFSET picker as :func:`translate_tableau_table_calc_to_dax`'s
    ``LOOKUP`` handler, so the result is::

        VAR _prev = CALCULATE(X, OFFSET(-1, <spec>))
        RETURN IF(ISBLANK(_prev), BLANK(), (X) - _prev)

    where ``<spec>`` is the ``ORDERBY(...)[, PARTITIONBY(...)]`` addressing. On the FIRST row of each
    partition ``OFFSET(-1, ...)`` yields blank, and Tableau shows that first row as NULL (no prior to
    compare against); the ISBLANK guard returns BLANK rather than letting DAX coerce the missing prior
    into ``(X) - 0``. ``base_formula`` is the Tableau aggregate the calc is computed over -- a directly
    aggregated pill (``SUM([Sales])``) or an already-inlined calc base. Same
    ``(dax|None, reason, tables_used)`` shape as the other entry points; an order spec is REQUIRED.
    """
    tables_used = set()
    required_facts = set()
    f = (base_formula or "").strip()
    if not f:
        return None, "empty base formula", tables_used
    try:
        toks = _tokenize(f)
        p = _Parser(toks, resolver, tables_used, mode="measure", known_tables=known_tables)
        inner = p._expr()
        if p.pos != len(toks):
            raise _CalcError("unexpected trailing tokens after difference base aggregate")
        if inner[1] != "number":
            return None, "difference requires a numeric base aggregate", tables_used
        order_clause = _orderby_clause(order_by, resolver, tables_used,
                                       order_resolver=order_resolver, required_facts=required_facts)
        if order_clause is None:
            return None, "difference requires an explicit order-by spec", tables_used
        part_clause = _partitionby_clause(partition_by, resolver, tables_used)
        spec = order_clause if part_clause is None else f"{order_clause}, {part_clause}"
        if len(tables_used) > 1:
            return None, "cross-table terms (fields span multiple tables)", tables_used
        guard = _addressing_fact_guard(tables_used, required_facts)
        if guard:
            return None, guard, tables_used
        prev = f"CALCULATE({inner[0]}, OFFSET(-1, {spec}))"
        dax = f"VAR _prev = {prev} RETURN IF(ISBLANK(_prev), BLANK(), ({inner[0]}) - _prev)"
        leak = validate_dax(dax)
        if leak:
            return None, f"emit guardrail: {leak}", tables_used
        return dax, "ok", tables_used
    except _CalcError as e:
        return None, str(e), tables_used


def translate_percent_of_total_to_dax(base_formula, resolver, partition_by=(), order_by=(),
                                      known_tables=None, order_resolver=None):
    """Translate a *percent-of-total* quick table calc to faithful DAX.

    Tableau's percent-of-total over a base aggregate ``X`` is ``X / TOTAL(X)``, where ``TOTAL``
    re-aggregates ``X`` over the addressing (Compute-Using) scope, restarting at each partition. The
    denominator reuses the trusted ``TOTAL`` handler of :func:`translate_tableau_table_calc_to_dax`
    -- ``CALCULATE(X, FILTER(ALLSELECTED(<marks>), <partition pinned>))`` -- so the result is::

        DIVIDE(X, CALCULATE(X, <partition scope>))

    On a zero / blank scope total ``DIVIDE`` returns BLANK. The value is order-INDEPENDENT (a whole-
    scope re-aggregation), so multiple addressing dimensions stay faithful. ``base_formula`` is the
    Tableau aggregate the calc is computed over. Same ``(dax|None, reason, tables_used)`` shape as the
    other entry points; an addressing spec is REQUIRED (it names the scope the total spans).
    """
    tables_used = set()
    f = (base_formula or "").strip()
    if not f:
        return None, "empty base formula", tables_used
    try:
        toks = _tokenize(f)
        p = _Parser(toks, resolver, tables_used, mode="measure", known_tables=known_tables)
        inner = p._expr()
        if p.pos != len(toks):
            raise _CalcError("unexpected trailing tokens after percent-of-total base aggregate")
        if inner[1] != "number":
            return None, "percent of total requires a numeric base aggregate", tables_used
    except _CalcError as e:
        return None, str(e), tables_used
    # The denominator is TOTAL(X) over the addressing scope -- delegate to the trusted seam rather
    # than rebuild the ALLSELECTED/partition relation here. It re-tokenizes X in its own parser and
    # carries the same tables, which we fold in for the single-table guard.
    denom, denom_reason, denom_tables = translate_tableau_table_calc_to_dax(
        f"TOTAL({f})", resolver, partition_by=partition_by, order_by=order_by,
        known_tables=known_tables, order_resolver=order_resolver)
    if denom is None:
        return None, f"percent-of-total denominator fallback: {denom_reason}", tables_used
    tables_used |= denom_tables
    if len(tables_used) > 1:
        return None, "cross-table terms (fields span multiple tables)", tables_used
    dax = f"DIVIDE({inner[0]}, {denom})"
    leak = validate_dax(dax)
    if leak:
        return None, f"emit guardrail: {leak}", tables_used
    return dax, "ok", tables_used


#
# translate_tableau_calc_to_dax only emits DAX when the mapping is provably 1:1;
# everything else FALLS BACK to an inert `= 0` stub. That contract is unchanged.
# This layer runs ONLY on those fallbacks and recognizes a small registry of
# higher-level Tableau IDIOMS whose faithful DAX is a *semantic* rewrite (not a
# syntax swap) -- e.g. argmax-over-a-dimension ("the city with the most sales").
# Because the rewrite has real correctness forks (ties, filter context), the
# result is a clearly-labeled SUGGESTION a human approves, NEVER silently emitted
# as the live measure. The orchestrator records every suggestion in
# report["assisted_suggestions"] and emits it as a `TranslationSuggestion`
# annotation on the (still inert) measure; on bulk approval it flips into the real
# expression tagged `TranslatedBy = assisted translation (human-approved)`.
# ===========================================================================

# AGG token -> scalar DAX aggregation used inside the argmax detail table.
_ASSISTED_AGG_DAX = {
    "SUM": "SUM", "AVG": "AVERAGE", "MIN": "MIN", "MAX": "MAX",
    "COUNT": "COUNTA", "COUNTD": "DISTINCTCOUNTNOBLANK", "MEDIAN": "MEDIAN",
}


def _tok_is_kw(tok, kw):
    return tok[0] == "id" and tok[1].upper() == kw.upper()


def _split_top_level(toks, sep_kw):
    """Split ``toks`` at the FIRST top-level (paren/brace depth 0) keyword ``sep_kw``.
    Returns ``(before, after)`` or ``None`` when the keyword is absent at depth 0."""
    depth = 0
    for i, t in enumerate(toks):
        if t[0] == "op" and t[1] in "({":
            depth += 1
        elif t[0] == "op" and t[1] in ")}":
            depth -= 1
        elif depth == 0 and _tok_is_kw(t, sep_kw):
            return toks[:i], toks[i + 1:]
    return None


def _split_top_level_eq(toks):
    """Split on the SINGLE top-level ``=`` comparison. Returns ``(left, right)`` or
    ``None`` (no top-level ``=``, or more than one -> ambiguous)."""
    depth = 0
    found = None
    for i, t in enumerate(toks):
        if t[0] == "op" and t[1] in "({":
            depth += 1
        elif t[0] == "op" and t[1] in ")}":
            depth -= 1
        elif depth == 0 and t[0] == "cmp" and t[1] == "=":
            if found is not None:
                return None
            found = i
    return None if found is None else (toks[:found], toks[found + 1:])


def _strip_outer_parens(toks):
    """Remove a fully-wrapping outer ``( ... )`` pair (repeatedly), leaving inner unchanged."""
    while len(toks) >= 2 and toks[0] == ("op", "(") and toks[-1] == ("op", ")"):
        depth, ok = 0, True
        for i, t in enumerate(toks):
            if t == ("op", "("):
                depth += 1
            elif t == ("op", ")"):
                depth -= 1
                if depth == 0 and i != len(toks) - 1:
                    ok = False
                    break
        if not ok:
            break
        toks = toks[1:-1]
    return toks


def _parse_simple_field(toks):
    """``[Field]`` -> the caption string, else ``None``."""
    toks = _strip_outer_parens(toks)
    if len(toks) == 1 and toks[0][0] == "field":
        return toks[0][1]
    return None


def _parse_simple_agg(toks):
    """``AGG([Field])`` -> ``(AGG_upper, field_caption)`` for one bare field, else ``None``."""
    toks = _strip_outer_parens(toks)
    if (len(toks) == 4 and toks[0][0] == "id" and toks[1] == ("op", "(")
            and toks[2][0] == "field" and toks[3] == ("op", ")")):
        return toks[0][1].upper(), toks[2][1]
    return None


def _parse_fixed_lod(toks):
    """``{FIXED [d1], [d2], ... : <inner>}`` -> ``(dims, inner_toks)``; else ``None``.
    Only FIXED is recognized and every dimension must be a bare ``[field]`` reference."""
    toks = _strip_outer_parens(toks)
    if len(toks) < 2 or toks[0] != ("op", "{") or toks[-1] != ("op", "}"):
        return None
    body = toks[1:-1]
    if not body or not _tok_is_kw(body[0], "FIXED"):
        return None
    body = body[1:]
    depth, split = 0, None
    for i, t in enumerate(body):
        if t[0] == "op" and t[1] in "({":
            depth += 1
        elif t[0] == "op" and t[1] in ")}":
            depth -= 1
        elif depth == 0 and t == ("op", ":"):
            split = i
            break
    if split is None:
        return None
    dim_toks, inner = body[:split], body[split + 1:]
    dims, expect_field = [], True
    for t in dim_toks:
        if expect_field:
            if t[0] != "field":
                return None
            dims.append(t[1])
            expect_field = False
        elif t != ("op", ","):
            return None
        else:
            expect_field = True
    if not dims or expect_field:  # empty or trailing comma
        return None
    return dims, inner


def _unique_relationship_path(start, end, adjacency, hubs=None):
    found = None
    budget = _COUNTD_MAX_EXPLORE
    stack = [(start,)]
    while stack:
        path = stack.pop()
        budget -= 1
        if budget <= 0:
            return None
        for neighbor, _, _ in (adjacency or {}).get(path[-1], ()):
            if neighbor == end:
                if found is not None:
                    return None
                found = path + (end,)
            elif neighbor not in path and neighbor not in (hubs or ()):
                stack.append(path + (neighbor,))
    if found is None or len(found) - 1 > _COUNTD_MAX_HOPS:
        return None
    edges = []
    for a, b in zip(found, found[1:]):
        pairs = [(tc, nc) for nb, tc, nc in adjacency[a] if nb == b]
        if len(pairs) != 1:
            return None
        edges.append(pairs[0])
    return list(found), edges


def _fixed_call_args(toks, name):
    toks = _strip_outer_parens(toks)
    if (len(toks) < 3 or not _tok_is_kw(toks[0], name)
            or toks[1] != ("op", "(") or toks[-1] != ("op", ")")):
        return None
    depth, args, start = 0, [], 2
    for i, tok in enumerate(toks[2:-1], 2):
        if tok[0] == "op" and tok[1] in "({":
            depth += 1
        elif tok[0] == "op" and tok[1] in ")}":
            depth -= 1
            if depth < 0:
                return None
        elif not depth and tok == ("op", ","):
            args.append(toks[start:i])
            start = i + 1
    return None if depth else args + [toks[start:-1]]


def related_fixed_lod_shape(formula):
    """Recognize the two supported relationship-backed FIXED rollups without binding fields."""
    try:
        toks = _tokenize(formula)
    except _CalcError:
        return None
    avg = _fixed_call_args(toks, "AVG")
    lod = _parse_fixed_lod(avg[0] if avg and len(avg) == 1 else toks)
    if not lod or len(lod[0]) != 1:
        return None
    (grain,), inner = lod
    agg = _parse_simple_agg(inner)
    if avg and agg and agg[0] == "COUNTD":
        return "countd", grain, agg[1], None, False
    maximum = _fixed_call_args(inner, "MAX")
    diff = _fixed_call_args(maximum[0], "DATEDIFF") if maximum and len(maximum) == 1 else None
    if not diff or len(diff) != 3 or diff[0] != [("str", "day")]:
        return None
    end = _parse_simple_field(diff[2])
    if not end and _fixed_call_args(diff[2], "TODAY") != [[]]:
        return None
    inner_lod = _parse_fixed_lod(diff[1])
    while inner_lod and [d.casefold() for d in inner_lod[0]] == [grain.casefold()]:
        agg = _parse_simple_agg(inner_lod[1])
        if agg and agg[0] == "MAX":
            return "days", grain, agg[1], end, not avg
        maximum = _fixed_call_args(inner_lod[1], "MAX")
        inner_lod = _parse_fixed_lod(maximum[0]) if maximum and len(maximum) == 1 else None
    return None


def translate_related_fixed_lod(shape, resolve, relationships, *, context_fields,
                                shelf_avg=False, today_fields=()):
    """Return typed DAX for supported workbook FIXED shapes, or a specific refusal."""
    kind, grain_cap, value_cap, end, bare = shape
    grain, value = resolve(grain_cap), resolve(value_cap)
    if not grain or not value or grain[0] == value[0]:
        return None, "related FIXED requires two distinct, datasource-scoped fields", set(), None
    gt, gc, _ = grain
    vt, vc, value_type = value
    g, v = _dax_table(gt) + _dax_col(gc), _dax_table(vt) + _dax_col(vc)
    relationships = [r for r in relationships if r.get("is_active") is not False]
    graph = build_table_adjacency(relationships)
    found = _unique_relationship_path(gt, vt, graph)
    path, edges = found or ([], [])

    def many_to_one(child, fk, parent, pk):
        return any(r.get("cardinality") == "many_to_one"
                   and (r["from_table"], r["from_col"], r["to_table"], r["to_col"])
                   == (child, fk, parent, pk) for r in relationships)

    if kind == "days":
        if (value_type != "dateTime" or (bare and not shelf_avg)
                or (end and (resolve(end) or end.casefold() not in today_fields))):
            return None, "related FIXED days requires a date, TODAY(), and an authored AVG rollup", set(), None
        if any((resolve(f) or (None,))[0] != gt for f in context_fields):
            return None, "related FIXED days cannot discard a context filter below its key", set(), None
        if len(edges) != 1:
            return None, "related FIXED days needs one unambiguous detail-to-key join", set(), None
        pk, fk = edges[0]
        if gc != pk or not many_to_one(vt, fk, gt, pk):
            return None, "related FIXED days grain must be the one-side relationship key", set(), None
        fk_ref = _dax_table(vt) + _dax_col(fk)
        # Context predicates proven constant per key are represented by membership. Re-read all
        # deliveries for each surviving key, ignoring later view filters on the delivery rows.
        dax = (f"AVERAGEX(FILTER(SUMMARIZE({_dax_table(vt)}, {g}), NOT ISBLANK({g})), VAR __key = {g} "
               f"VAR __latest = CALCULATE(MAX({v}), REMOVEFILTERS(), TREATAS({{__key}}, {fk_ref})) "
               "RETURN IF(NOT ISBLANK(__latest), DATEDIFF(__latest, TODAY(), DAY)))")
        return dax, "ok", {gt, vt}, "number"

    if context_fields:
        return None, "related FIXED COUNTD cannot discard a context filter", set(), None
    if len(edges) == 1:
        # Direct 1-hop many-to-one (e.g. caseman__Assessment__c[Client] -> Contact[Id] for
        # AVG({FIXED [Contact ID]: COUNTD([Record ID])})): the value table IS the detail table.
        pk, fk = edges[0]
        if gc != pk or not many_to_one(vt, fk, gt, pk):
            return None, "related FIXED COUNTD grain must be the one-side relationship key", set(), None
        fk_ref = _dax_table(vt) + _dax_col(fk)
        dax = (f"AVERAGEX(FILTER(SUMMARIZE({_dax_table(vt)}, {g}), NOT ISBLANK({g})), VAR __key = {g} "
               f"RETURN COALESCE(CALCULATE(DISTINCTCOUNTNOBLANK({v}), REMOVEFILTERS(), "
               f"TREATAS({{__key}}, {fk_ref})), 0))")
        return dax, "ok", {gt, vt}, "number"
    if len(edges) != 2:
        return None, "related FIXED COUNTD needs one unambiguous shared detail table", set(), None
    detail = path[1]
    (gpk, gfk), (vfk, vpk) = edges
    if not (many_to_one(detail, gfk, gt, gpk) and many_to_one(detail, vfk, vt, vpk)):
        return None, "related FIXED COUNTD requires two many-to-one joins from its detail table", set(), None
    detail_ref = _dax_table(detail)
    dax = (f"AVERAGEX(SUMMARIZE({detail_ref}, {g}), VAR __key = {g} "
           f"VAR __targets = CALCULATETABLE(VALUES({detail_ref}{_dax_col(vfk)}), "
           f"REMOVEFILTERS(), TREATAS({{__key}}, {g})) "
           f"RETURN COALESCE(CALCULATE(DISTINCTCOUNTNOBLANK({v}), REMOVEFILTERS(), "
           f"TREATAS(__targets, {_dax_table(vt)}{_dax_col(vpk)})), 0))")
    return dax, "ok", {gt, detail, vt}, "number"


def _parse_max_of_fixed(toks):
    """``{FIXED P : MAX|MIN({FIXED Q : AGG([f])})}`` -> ``(P, Q, AGG, f, extreme)``; else ``None``.

    ``extreme`` is ``"MAX"`` (argmax) or ``"MIN"`` (argmin) -- the per-partition selector the detail
    member's aggregate must equal. The two read identically ("the member with the most / least
    AGG([f]) per P") and differ only in the windowing function the emitter picks (MAXX vs MINX)."""
    outer = _parse_fixed_lod(toks)
    if outer is None:
        return None
    p_dims, inner = outer
    inner = _strip_outer_parens(inner)
    if (len(inner) < 4 or inner[0][0] != "id" or inner[0][1].upper() not in ("MAX", "MIN")
            or inner[1] != ("op", "(") or inner[-1] != ("op", ")")):
        return None
    extreme = inner[0][1].upper()
    fl = _parse_fixed_lod(inner[2:-1])
    if fl is None:
        return None
    q_dims, agg_inner = fl
    agg = _parse_simple_agg(agg_inner)
    if agg is None:
        return None
    return p_dims, q_dims, agg[0], agg[1], extreme


def _resolve_detail_lod(toks, calc_lookup):
    """Return a detail FIXED LOD ``(dims, inner)`` with a SIMPLE-agg inner, accepting either an
    inline ``{FIXED dims : AGG([f])}`` or a bare reference to a calc that is one (the real
    "Highest Selling City By State Sales" shape names BOTH the per-partition max and the per-member
    detail as separate calcs). Narrowly gated: the reference must resolve, via ``calc_lookup``, to a
    FIXED LOD whose inner is a simple aggregation. Returns ``None`` otherwise."""
    fl = _parse_fixed_lod(toks)
    if fl is None:
        ref = _parse_simple_field(toks)
        if ref is None or not calc_lookup:
            return None
        ref_formula = calc_lookup.get(ref.lower())
        if not ref_formula:
            return None
        try:
            fl = _parse_fixed_lod(_tokenize(ref_formula))
        except _CalcError:
            return None
        if fl is None:
            return None
    if _parse_simple_agg(fl[1]) is None:
        return None
    return fl


def _detect_argmax_dimension(formula, resolver, calc_lookup):
    """Detect Tableau's argmax / argmin-over-a-dimension idiom and emit faithful, tie-aware DAX.

    Shape:  ``IF <A> = {FIXED P, C : AGG([f])} THEN [C] END``  where ``<A>`` -- inline or
    via another calc -- is ``{FIXED P : MAX({FIXED P, C : AGG([f])})}`` (or ``MIN`` for argmin).
    Reads as "the member of dimension C whose AGG([f]) equals the per-P maximum/minimum" (e.g. the
    city with the most -- or least -- sales in each state). Returns a suggestion dict or ``None``.
    """
    try:
        toks = _tokenize(formula)
    except _CalcError:
        return None
    if not toks or not _tok_is_kw(toks[0], "IF"):
        return None
    cond_then = _split_top_level(toks[1:], "THEN")
    if cond_then is None:
        return None
    cond, after_then = cond_then
    then_end = _split_top_level(after_then, "END")
    if then_end is None:
        return None
    result, tail = then_end
    if tail:  # nothing may follow END (a single IF/THEN/END only)
        return None
    # the THEN branch must be exactly one bare dimension C (this also rejects ELSEIF/ELSE,
    # which would leave extra tokens in `result`).
    c = _parse_simple_field(result)
    if c is None:
        return None
    eq = _split_top_level_eq(cond)
    if eq is None:
        return None
    left, right = eq
    # Identify which side is the detail FIXED LOD B = {FIXED dims : AGG([f])} (a SIMPLE-agg
    # inner) and which is A (the per-partition max). Try both orders -- the equality may be
    # written either way round -- and resolve a bare calc reference on the detail side too.
    b = a_side = None
    for cand_b, cand_a in ((left, right), (right, left)):
        fl = _resolve_detail_lod(cand_b, calc_lookup)
        if fl is not None:
            b, a_side = fl, cand_a
            break
    if b is None:
        return None
    b_dims, b_inner = b
    b_aggname, b_field = _parse_simple_agg(b_inner)
    # resolve A: an inline max-of-fixed, OR a reference to a calc that is one.
    a = _parse_max_of_fixed(a_side)
    if a is None:
        ref = _parse_simple_field(a_side)
        if ref is None or not calc_lookup:
            return None
        ref_formula = calc_lookup.get(ref.lower())
        if not ref_formula:
            return None
        try:
            a = _parse_max_of_fixed(_tokenize(ref_formula))
        except _CalcError:
            return None
        if a is None:
            return None
    p_dims, q_dims, a_aggname, a_field, extreme = a

    # ---- structural validation on RESOLVED (table, col) identities --------
    def rid(cap):
        r = resolver(cap)
        return None if r is None else (r[0], r[1])

    def dim_ids(dims):
        out = []
        for d in dims:
            r = rid(d)
            if r is None:
                return None
            out.append(r)
        return out

    b_field_id, a_field_id = rid(b_field), rid(a_field)
    if not b_field_id or not a_field_id or a_field_id != b_field_id:
        return None
    if a_aggname != b_aggname:
        return None
    b_ids, q_ids, p_ids, c_id = dim_ids(b_dims), dim_ids(q_dims), dim_ids(p_dims), rid(c)
    if b_ids is None or q_ids is None or p_ids is None or c_id is None:
        return None
    if set(q_ids) != set(b_ids):            # A's inner grain must equal B's grain
        return None
    if not (set(p_ids) < set(b_ids)):        # P must be a STRICT subset of the grain
        return None
    if set(b_ids) - set(p_ids) != {c_id}:    # exactly one dim argmax'd over, == the THEN dim
        return None
    if c_id in set(p_ids):
        return None
    tables = {t for (t, _c) in b_ids} | {b_field_id[0]}
    if len(tables) != 1:                      # single-table only
        return None
    table = next(iter(tables))
    agg_dax = _ASSISTED_AGG_DAX.get(b_aggname)
    if agg_dax is None:
        return None

    # ---- emit faithful, tie-aware DAX -------------------------------------
    p_cols = [col for (_t, col) in p_ids]
    c_col, field_col = c_id[1], b_field_id[1]
    tdax = _dax_table(table)
    summarize_cols = ", ".join(tdax + _dax_col(col) for col in p_cols + [c_col])
    allexcept_cols = ", ".join(tdax + _dax_col(col) for col in p_cols)
    detail_measure = f"{agg_dax}({tdax}{_dax_col(field_col)})"
    # argmax -> MAXX/__max; argmin -> MINX/__min. Detail table + tie handling are identical.
    is_min = extreme == "MIN"
    ext_fn, ext_var = ("MINX", "__min") if is_min else ("MAXX", "__max")
    word = "minimum" if is_min else "maximum"
    arg_word = "argmin" if is_min else "argmax"
    tie_fn = "BOTTOMN" if is_min else "TOPN"
    dax = (
        "VAR __detail =\n"
        "    CALCULATETABLE(\n"
        "        ADDCOLUMNS(\n"
        f"            SUMMARIZE({tdax}, {summarize_cols}),\n"
        f'            "@value", CALCULATE({detail_measure})\n'
        "        ),\n"
        f"        ALLEXCEPT({tdax}, {allexcept_cols})\n"
        "    )\n"
        f"VAR {ext_var} = {ext_fn}(__detail, [@value])\n"
        "RETURN\n"
        f'    CONCATENATEX(FILTER(__detail, [@value] = {ext_var}), {tdax}{_dax_col(c_col)}, ", ")'
    )
    caveats = [
        "Emitted as a MEASURE (text), not the row-level dimension Tableau modeled -- "
        f"the faithful Power BI shape for an {arg_word}.",
        f"Ties: every {c_col} sharing the {word} is returned, comma-joined. Confirm this "
        f"matches your intended tie handling (a single-value form uses {tie_fn}/SELECTEDVALUE).",
        f"FIXED semantics mapped via ALLEXCEPT({table}, {', '.join(p_cols)}): respects current "
        f"filter context on the partition but ignores filters on {c_col}. Matches Tableau FIXED "
        "at totals/context filters; can differ under a viz dimension filter.",
    ]
    return {
        "pattern": "argmin-dimension" if is_min else "argmax-dimension",
        "dax": dax,
        "confidence": "medium",
        "requires_approval": True,
        "caveats": caveats,
    }


def _parse_if_single(toks):
    """``IF <cond> THEN <result> END`` with nothing after END -> ``(cond, result)`` else ``None``.

    A single unconditional IF/THEN/END only -- an ELSEIF/ELSE leaves extra tokens in ``result``
    (the END split stops at the first top-level END), so those shapes are rejected by the caller
    when it fails to parse ``result`` as the one construct it expects."""
    if not toks or not _tok_is_kw(toks[0], "IF"):
        return None
    ct = _split_top_level(toks[1:], "THEN")
    if ct is None:
        return None
    cond, after = ct
    te = _split_top_level(after, "END")
    if te is None:
        return None
    result, tail = te
    if tail:
        return None
    return cond, result


def _cap_numeric(resolver, cap):
    """The caption resolves to a numeric column (tolerant across resolver type vocabularies)."""
    r = resolver(cap)
    if not r:
        return False
    t = str(r[2] or "").lower()
    return t in _NUMERIC_TYPES or any(
        k in t for k in ("int", "decimal", "double", "number", "real", "float",
                         "money", "currency"))


def _cap_date(resolver, cap):
    """The caption resolves to a date / datetime column (tolerant)."""
    r = resolver(cap)
    if not r:
        return False
    t = str(r[2] or "").lower()
    return "date" in t or "time" in t


def _detect_first_last_by_date(formula, resolver, calc_lookup):
    """Detect the "value on the latest / earliest date" idiom and emit a faithful whole-table measure.

    Shape:  ``IF [d] = WINDOW_MAX([d]) THEN [s] END``  (last / most-recent) or ``WINDOW_MIN``
    (first / earliest), where ``[d]`` is a date column and ``[s]`` a numeric column in the same
    table. Tableau's WINDOW_* is a table calc addressed over the viz; with no addressing available
    at the model layer the faithful, honest reduction is the whole-table extreme date. Returns a
    suggestion dict or ``None``.
    """
    try:
        toks = _tokenize(formula)
    except _CalcError:
        return None
    parsed = _parse_if_single(toks)
    if parsed is None:
        return None
    cond, result = parsed
    s = _parse_simple_field(result)
    if s is None:
        return None
    eq = _split_top_level_eq(cond)
    if eq is None:
        return None
    left, right = eq
    # One side must be a bare date field [d]; the other WINDOW_MAX([d]) / WINDOW_MIN([d]) on the
    # SAME field. Accept either order.
    win = date_field = None
    for cand_d, cand_w in ((left, right), (right, left)):
        d = _parse_simple_field(cand_d)
        w = _parse_simple_agg(cand_w)
        if d is not None and w is not None and w[0] in ("WINDOW_MAX", "WINDOW_MIN") and w[1] == d:
            win, date_field = w[0], d
            break
    if win is None:
        return None
    if not _cap_date(resolver, date_field) or not _cap_numeric(resolver, s):
        return None
    rd, rs = resolver(date_field), resolver(s)
    if rd[0] != rs[0]:                      # single-table only
        return None
    table, d_col, s_col = rd[0], rd[1], rs[1]
    tdax = _dax_table(table)
    is_last = win == "WINDOW_MAX"
    ext_fn = "MAX" if is_last else "MIN"
    word = "latest" if is_last else "earliest"
    other = "WINDOW_MIN (earliest)" if is_last else "WINDOW_MAX (latest)"
    dax = (
        f"VAR __d = {ext_fn}({tdax}{_dax_col(d_col)})\n"
        "RETURN\n"
        f"    CALCULATE(AVERAGE({tdax}{_dax_col(s_col)}), {tdax}{_dax_col(d_col)} = __d)"
    )
    caveats = [
        f"Returns the {word} {s_col} by {d_col} across the WHOLE table. Tableau's WINDOW_"
        f"{'MAX' if is_last else 'MIN'} is addressed over the viz partition; if the source "
        "partitions (e.g. per customer), wrap in the partition context or emit as a Visual "
        "Calculation on that axis instead.",
        f"Ties on the {word} date are AVERAGEd. Use MAX/MIN/SELECTEDVALUE for a single-value form.",
        f"Emitted as a MEASURE. Swap MAX<->MIN to switch {other}.",
    ]
    return {
        "pattern": "last-value-by-date" if is_last else "first-value-by-date",
        "dax": dax,
        "confidence": "medium",
        "requires_approval": True,
        "caveats": caveats,
    }


def _is_current_year_signal(toks, d_field, calc_lookup, _depth=0):
    """``toks`` denotes the CURRENT year -- ``YEAR(TODAY())`` / ``YEAR(NOW())`` / ``YEAR(MAX([d]))``
    on the gate's date field, or a bare calc reference resolving to one of those. Per Spec 8 rule 6
    there is no "today" in landed data, so a max-of-date signal is the faithful "current year"."""
    toks = _strip_outer_parens(toks)
    if (len(toks) >= 3 and toks[0][0] == "id" and toks[0][1].upper() == "YEAR"
            and toks[1] == ("op", "(") and toks[-1] == ("op", ")")):
        inner = _strip_outer_parens(toks[2:-1])
        if (len(inner) == 3 and inner[0][0] == "id" and inner[0][1].upper() in ("TODAY", "NOW")
                and inner[1] == ("op", "(") and inner[2] == ("op", ")")):
            return True
        agg = _parse_simple_agg(inner)
        if agg is not None and agg[0] in ("MAX", "MIN") and agg[1] == d_field:
            return True
    if _depth == 0 and calc_lookup:
        ref = _parse_simple_field(toks)
        if ref is not None:
            rf = calc_lookup.get(ref.lower())
            if rf:
                try:
                    return _is_current_year_signal(_tokenize(rf), d_field, calc_lookup, _depth=1)
                except _CalcError:
                    return False
    return False


def _detect_year_gated(formula, resolver, calc_lookup):
    """Detect a year-gated measure ``IF YEAR([d]) = <Y> THEN [x] END`` and emit faithful DAX.

    ``<Y>`` is either a numeric literal year (emit a literal filter) or a "current year" signal --
    ``YEAR(TODAY())`` / ``YEAR(MAX([d]))`` / a calc resolving to one -- in which case a grand-max
    anchor (``_maxyr``, the max year in the fact) supplies "current year" (Spec 8 rule 6). ``[x]``
    is a numeric column defaulted to SUM (Tableau's default measure aggregation). Returns a
    suggestion dict or ``None``.
    """
    try:
        toks = _tokenize(formula)
    except _CalcError:
        return None
    parsed = _parse_if_single(toks)
    if parsed is None:
        return None
    cond, result = parsed
    x = _parse_simple_field(result)
    if x is None or not _cap_numeric(resolver, x):
        return None
    eq = _split_top_level_eq(cond)
    if eq is None:
        return None
    left, right = eq
    # One side must be YEAR([d]) on a date field; capture the other as <Y>.
    d_field = y_side = None
    for cand_year, cand_y in ((left, right), (right, left)):
        yr = _parse_simple_agg(cand_year)
        if yr is not None and yr[0] == "YEAR" and _cap_date(resolver, yr[1]):
            d_field, y_side = yr[1], cand_y
            break
    if d_field is None:
        return None
    rd, rx = resolver(d_field), resolver(x)
    if rd[0] != rx[0]:                      # single-table only
        return None
    table, d_col, x_col = rd[0], rd[1], rx[1]
    tdax = _dax_table(table)
    detail = f"SUM({tdax}{_dax_col(x_col)})"
    ycol = f"YEAR({tdax}{_dax_col(d_col)})"

    y_toks = _strip_outer_parens(y_side)
    literal = None
    if len(y_toks) == 1 and y_toks[0][0] == "num" and "." not in y_toks[0][1]:
        literal = y_toks[0][1]
    if literal is not None:
        dax = f"CALCULATE({detail}, KEEPFILTERS({ycol} = {literal}))"
        anchor_note = f"Fixed year {literal}."
    elif _is_current_year_signal(y_side, d_field, calc_lookup):
        dax = (
            f"VAR __y = YEAR(CALCULATE(MAX({tdax}{_dax_col(d_col)}), REMOVEFILTERS({tdax}{_dax_col(d_col)})))\n"
            "RETURN\n"
            f"    CALCULATE({detail}, KEEPFILTERS({ycol} = __y))"
        )
        anchor_note = ('"Current year" = the MAX year in the fact (no "today" exists in landed '
                       "data); use __y - 1 for the prior year.")
    else:
        return None
    caveats = [
        f"{x_col} defaulted to SUM (Tableau's default measure aggregation) -- change the "
        "aggregation if the field is averaged / counted.",
        anchor_note,
        "Emitted as a MEASURE; KEEPFILTERS preserves any existing year filter on the visual.",
    ]
    return {
        "pattern": "year-gated-measure",
        "dax": dax,
        "confidence": "medium",
        "requires_approval": True,
        "caveats": caveats,
    }


# Idiom registry. Each detector takes (formula, resolver, calc_lookup) and returns a
# suggestion dict or None. First match wins. Add new idioms here.
_ASSISTED_DETECTORS = (
    _detect_argmax_dimension,
    _detect_first_last_by_date,
    _detect_year_gated,
)


def suggest_assisted_dax(formula, resolver, *, calc_lookup=None):
    """Second-opinion idiom matcher for a calc the deterministic translator FELL BACK on.

    Returns a SUGGESTION dict (``pattern``, ``dax``, ``confidence``, ``requires_approval``,
    ``caveats``) for a human to approve, or ``None`` when no idiom matches. This is a
    fallback-only helper -- never call it in place of ``translate_tableau_calc_to_dax``; its
    output requires explicit human sign-off before it becomes a live measure.

    ``calc_lookup`` maps a lowercased calc reference (caption AND the internal ``Calculation_*``
    name) to its Tableau formula, so an idiom that references a SEPARATE calc (argmax pointing at
    a standalone "max" calc) can resolve it. Optional; omit it for self-contained formulas.
    """
    f = (formula or "").strip()
    if not f:
        return None
    lookup = {(k or "").lower(): v for k, v in (calc_lookup or {}).items()}
    for detector in _ASSISTED_DETECTORS:
        try:
            sugg = detector(f, resolver, lookup)
        except Exception:
            sugg = None
        if sugg:
            return sugg
    return None


if __name__ == "__main__":
    _demo = {
        "Profit": ("Orders", "Profit", "decimal"),
        "Sales": ("Orders", "Sales", "decimal"),
        "Order Date": ("Orders", "Order_Date", "dateTime"),
        "State": ("Orders", "State", "string"),
        "City": ("Orders", "City", "string"),
    }
    _r = lambda cap: _demo.get(cap)
    for _f in (
        "SUM([Profit])/SUM([Sales])",
        "IF SUM([Sales]) > 0 THEN SUM([Profit]) ELSE 0 END",
        "ZN(SUM([Sales]))",
        "IIF(SUM([Sales]) >= 100, SUM([Profit]), 0)",
        "{FIXED [State] : SUM([Sales])}",
        "AVG({FIXED [State] : MAX({FIXED [State], [City] : SUM([Sales])})})",
    ):
        print(_f, "->", translate_tableau_calc_to_dax(_f, _r))
