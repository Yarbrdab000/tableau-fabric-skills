"""Map a recovered :class:`TableCalcUsage` to faithful DAX, or to a structured Tier-1 handoff.

Translate the **intent, not the function**. A Tableau table calculation is an
addressing/partitioning expression over the viz rows; its faithfulness hinges entirely on
its *Compute Using* (partition + order), which :mod:`workbook_table_calcs` recovers from the
worksheet. This module is the consumer of that record. It emits DAX **only** when the
addressing is deterministically and unambiguously recoverable *and* the existing window seam
(:func:`calc_to_dax.translate_tableau_table_calc_to_dax`) can honor it faithfully. Everything
else becomes a **structured handoff** carrying every recovered fact plus an inferred-intent
label, for the agent-as-second-compiler (Tier 1) to resolve against real usage.

Why so conservative? A running total / moving window / rank's *value* depends on the
addressing **direction** (Tableau's "across" vs "down"), and most scope-relative ``ordering-type``
tokens (``Table`` / ``Pane`` / ``Cell`` / ``Columns`` and the compound ``ColumnInPane`` /
``PaneCol`` / ``CellInPane``) do **not** encode that direction in a way this code can pin from the
workbook alone. Emitting DAX for those would be a guess masquerading as a translation -- exactly
what the faithful-or-stub contract forbids. So the deterministic path is taken only for addressing
this code can pin: the **explicit ``Field`` scope** (Tableau "Specific Dimensions"), where the
dimensions and sort are stated outright, and the **``Rows`` pane scope**, whose across/down
direction *is* recoverable from the shelves (VERIFIED against real Tableau output: the calc restarts
at each Rows-shelf row -- partition = the Rows dims -- and runs across the Cols-shelf dims -- order =
the Cols dims). The remaining scope-relative tokens are handed off with their facts intact. Two
further always-handoff cases:  a **secondary (stacked) calculation** (only the
primary pass is synthesized in Tier 0) and an **order-sensitive** Field calc addressed by **more
than one dimension** (the slowest->fastest order among them is not recoverable from the workbook).

Stdlib-only, offline, deterministic. The ``usage`` argument is duck-typed (any object with the
:class:`TableCalcUsage` attributes), so this module does not hard-depend on the extractor.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from calc_to_dax import (
    translate_tableau_table_calc_to_dax,
    translate_percent_diff_to_dax,
    translate_difference_to_dax,
    translate_percent_of_total_to_dax,
    _AGG_MAP,
    _TABLE_CALCS,
)
from workbook_table_calcs import AGG_DERIVATIONS

# Field references are blinded FIRST: a Tableau field name may itself contain parentheses
# (``[New Inbound Referrals (copy)_3899]``), which a naive ``NAME(`` scan reads as a call.
_BRACKETED = re.compile(r"\[[^\[\]]*\]")
_CALL = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_LOD = re.compile(r"\{\s*(FIXED|INCLUDE|EXCLUDE)\b", re.I)
# Any aggregate, plus the table calcs (a table calc is an aggregate result by construction).
_MEASURE_FNS = {n.upper() for n in _AGG_MAP} | {n.upper() for n in _TABLE_CALCS}


def _formula_is_aggregate(formula):
    """True iff ``formula`` provably defines a MEASURE (so it cannot be a partition dimension).

    Fail-closed on two shapes. A formula with no aggregate at all is row-level -- it may well be a
    dimension (``[Region] + " - " + [Segment]``), so we cannot skip it. And a level-of-detail
    expression returns False even though it aggregates: a FIXED LOD is routinely used AS a dimension
    (``{FIXED [Customer] : SUM([Sales])}`` to bin customers), so treating it as a measure could drop
    a genuine partition and emit a confidently wrong window.
    """
    f = formula or ""
    if not f.strip() or _LOD.search(f):
        return False
    blind = _BRACKETED.sub(" ", f)
    return any(m.group(1).upper() in _MEASURE_FNS for m in _CALL.finditer(blind))


# -- intent classification -----------------------------------------------------
# QTC type / leading table-calc function -> the business INTENT it encodes. The intent is what
# a Power BI modeler reasons about; it is carried on every result (translated or handoff) so the
# second compiler can pick the leanest faithful idiom.
_QTC_INTENT = {
    "CumTotal": "running total (cumulative)",
    "WindowTotal": "window aggregate (partition or moving)",
    "Rank": "rank within partition",
    "RunningTotal": "running total (cumulative)",
    "Difference": "difference from a prior row",
    "PercentDifference": "percent difference from a prior row",
    "PctDiff": "percent difference from a prior row",
    "PercentDifferenceFrom": "percent difference from a prior row",
    "PercentOfTotal": "percent-of-scope ratio",
    "Movingcalculation": "moving window",
}
_FORMULA_INTENT = [
    ("RUNNING_", "running total (cumulative)"),
    ("WINDOW_", "window aggregate (partition or moving)"),
    ("INDEX", "row number within partition"),
    ("SIZE", "partition size"),
    ("RANK", "rank within partition"),
    ("FIRST", "offset to first row"),
    ("LAST", "offset to last row"),
    ("LOOKUP", "offset / value at another row"),
    ("PREVIOUS_VALUE", "prior-row value"),
    ("TOTAL", "scope total"),
]

# Tableau aggregation (as it appears in the QTC ``aggregation`` attr / pill derivation) ->
# the RUNNING_* / WINDOW_* function and the inner Tableau aggregate function name.
_RUNNING_FN = {"Sum": "RUNNING_SUM", "Avg": "RUNNING_AVG",
               "Min": "RUNNING_MIN", "Max": "RUNNING_MAX"}
_WINDOW_FN = {"Sum": "WINDOW_SUM", "Avg": "WINDOW_AVG",
              "Min": "WINDOW_MIN", "Max": "WINDOW_MAX"}
_AGG_FN = {"Sum": "SUM", "Avg": "AVG", "Min": "MIN", "Max": "MAX"}

# Rank quick-table-calc ``rank-options`` tie-mode token -> the Tableau RANK* function the window
# seam translates to RANKX. Unlike CumTotal/WindowTotal a Rank QTC carries NO ``aggregation`` attr
# (it lives on the pill), so the inner aggregate is taken from the pill's own ``derivation``.
#   Competition          -> RANK          (1, 2, 2, 4 -- standard competition ranking; Tableau default)
#   Dense                -> RANK_DENSE    (1, 2, 2, 3)
#   ModifiedCompetition  -> RANK_MODIFIED (1, 3, 3, 4 -- ties take the HIGHEST ordinal)
# "Unique" is intentionally ABSENT: Tableau's unique ranking breaks ties by ADDRESSING ORDER, which
# the window seam cannot reproduce faithfully (RANK_UNIQUE falls back), so it stays a handoff.
_RANK_TIE_FN = {
    "competition": "RANK",
    "dense": "RANK_DENSE",
    "modifiedcompetition": "RANK_MODIFIED",
}

# QTC ``calc_type`` values that encode "percent difference from the previous row" -- a COMPOSITE
# ``(X - LOOKUP(X,-1)) / ABS(LOOKUP(X,-1))`` the single-head window seam cannot parse, so it routes
# to the dedicated :func:`calc_to_dax.translate_percent_diff_to_dax` emitter. Tableau writes the
# type as ``PctDiff`` in the .twb; the older/internal spelling ``PercentDifference`` is accepted too.
_PCT_DIFF_TYPES = {"PctDiff", "PercentDifference", "PercentDifferenceFrom"}
# QTC ``calc_type`` for "difference from the previous row" -- the ADDITIVE composite
# ``X - LOOKUP(X,-1)`` (the percent-difference's un-normalised sibling), routed to the dedicated
# :func:`calc_to_dax.translate_difference_to_dax` emitter (single-head seam cannot parse a composite).
_DIFF_TYPES = {"Difference", "DifferenceFrom"}
# QTC ``calc_type`` for "percent of total" -- the composite ``X / TOTAL(X)`` (the current mark's
# share of its addressing-scope total), routed to :func:`calc_to_dax.translate_percent_of_total_to_dax`.
_PCT_TOTAL_TYPES = {"PercentOfTotal", "PctOfTotal"}
# A short human label for the derived measure name so the percent-difference measure reads distinctly
# from the untransformed base measure it is computed over (the two are bound by DIFFERENT tokens).
_PCT_DIFF_LABEL = "% Difference"

# Leading table-calc functions whose value is INDEPENDENT of the addressing order: a window
# aggregate over the entire partition (no relative bounds). For these the order spec only frames
# the partition, so any order yields the same result and multiple addressing dims stay faithful.
# Everything else (RUNNING_* / INDEX / RANK / LOOKUP / FIRST / LAST / PREVIOUS_VALUE) is
# order-SENSITIVE: its value changes with the slowest->fastest order among addressing dims.
_ORDER_INSENSITIVE_HEADS = (
    "WINDOW_SUM", "WINDOW_AVG", "WINDOW_MIN", "WINDOW_MAX", "WINDOW_COUNT",
    "WINDOW_MEDIAN", "WINDOW_STDEV", "WINDOW_STDEVP", "WINDOW_VAR", "WINDOW_VARP",
)

# The RANK family and TOTAL are order-independent too, but for a DIFFERENT reason, so they are
# tracked separately rather than folded into the window set above.
#
# A window aggregate is order-independent because it covers the whole partition. A rank is
# order-independent because of what it MEASURES: each mark's rank is the count of marks holding a
# better value, and counting cannot depend on the sequence the marks are visited in. The direction
# argument that does affect it (``'asc'`` / ``'desc'``) is written in the FORMULA, not in the
# addressing. ``calc_to_dax`` -- the module that actually emits the DAX -- already states this
# ("unlike the WINDOW/RUNNING family the rank value is independent of the addressing SORT") and
# emits ``RANKX`` over the mark set accordingly; classifying rank as order-sensitive HERE made the
# two modules contradict each other, and the gate won: every rank in a scope-relative view was
# handed off and stubbed to ``= 0``. Measured on a real workbook, that emptied three ranked columns
# and, because the row sort read one of them, also destroyed the row order.
#
# ``TOTAL`` re-aggregates its whole partition, so it is order-independent on the window argument.
#
# ``RANK_UNIQUE`` is deliberately ABSENT: it breaks ties by Tableau's internal traversal order, so
# it is genuinely order-sensitive and must keep handing off. That is why this test matches the head
# EXACTLY rather than by prefix -- a ``startswith`` on ``"RANK"`` would silently capture it.
_ORDER_INDEPENDENT_VALUE_HEADS = frozenset(
    {"RANK", "RANK_DENSE", "RANK_MODIFIED", "RANK_PERCENTILE", "TOTAL"})

_LEADING_HEAD_RE = re.compile(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(")


def _leading_head(formula):
    """The EXACT leading function name of a formula (upper-cased), or ``""``."""
    m = _LEADING_HEAD_RE.match(formula or "")
    return m.group(1).upper() if m else ""

# Pill derivations that mean "an aggregated measure", not a partition dimension. Shared with the
# view-layer path: the canonical set now lives in :mod:`workbook_table_calcs` (next to the ``Pill``
# both paths import); this alias keeps the local references below behaviour-identical. An equality
# test guards the two from drifting apart.
_AGG_DERIVATIONS = AGG_DERIVATIONS

# Tableau writes a calculated field's shelf reference as its INTERNAL token -- the auto-generated
# ``Calculation_<digits>`` / legacy ``Calculation<n>`` form -- whereas a physical field appears by its
# caption. A calc pill can carry derivation ``None`` (a calc is not an aggregation), so derivation
# alone does NOT distinguish it from a plain dimension; this pattern (plus a known-calc set) does.
_CALC_TOKEN_RE = re.compile(r"^Calculation_?\d+$")


def _is_calc_token(column, calc_tokens=()):
    """True iff ``column`` names a calculated field rather than a physical dimension -- it is in the
    known-calc set ``calc_tokens`` OR matches Tableau's internal ``Calculation_<digits>`` token. Used
    to keep a calc pill out of an INHERITED partition/order (a calc is not a faithful physical axis)."""
    if not column:
        return False
    if column in calc_tokens:
        return True
    return bool(_CALC_TOKEN_RE.match(column))


def _intent_for(usage) -> str:
    if usage.kind == "quick" and usage.calc_type:
        if usage.calc_type == "WindowTotal" and (
                usage.window_from is not None or usage.window_to is not None):
            return "moving window"
        return _QTC_INTENT.get(usage.calc_type, f"table calc ({usage.calc_type})")
    head = (usage.formula or "").lstrip().upper()
    for prefix, intent in _FORMULA_INTENT:
        if head.startswith(prefix):
            return intent
    return "table calculation"


def _has_moving_bounds(formula: str) -> bool:
    """True iff a WINDOW_* call carries explicit ``, start, end`` moving bounds (>1 top-level arg).

    The whole-partition form ``WINDOW_AVG(AVG([x]))`` has no top-level comma inside its outermost
    parens; the moving form ``WINDOW_AVG(AVG([x]), -2, 0)`` has two. Commas nested inside the inner
    aggregate's own parens sit at a deeper paren depth and are not counted.
    """
    f = (formula or "").strip()
    i = f.find("(")
    if i < 0:
        return False
    depth = 0
    for ch in f[i:]:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                break
        elif ch == "," and depth == 1:
            return True
    return False


def _table_calc_heads(formula):
    """Every table-calculation function called anywhere in ``formula`` (upper-cased)."""
    blind = _BRACKETED.sub(" ", formula or "")
    return {m.group(1).upper() for m in _CALL.finditer(blind)
            if m.group(1).upper() in _TABLE_CALCS}


def _is_order_sensitive(formula: str) -> bool:
    """True unless the formula's value is INDEPENDENT of the addressing order.

    Judged over EVERY table-calc head in the expression, not just the leading one. A composite
    such as ``101 - (RANK(a) * .15 + RANK(b) * .25)`` has no table-calc head in leading position at
    all, yet its value cannot depend on traversal order because each component rank is
    order-independent and arithmetic preserves that. Reading only the head classified such an
    expression as order-sensitive and handed it off -- which, measured on a real workbook, stubbed
    the composite score that the whole table sorts by.

    Two disjoint reasons a head can be order-independent:

    * a **full-partition window aggregate** (``WINDOW_SUM``/``AVG``/``MIN``/``MAX``) -- it covers the
      whole partition, so traversal order cannot change the total. The SAME head WITH explicit
      moving ``(start, end)`` bounds is a sliding frame and IS order-sensitive, which the bounds
      check preserves;
    * a **rank / TOTAL** head -- see ``_ORDER_INDEPENDENT_VALUE_HEADS``. Matched on the exact head
      name, so ``RANK_UNIQUE`` (which breaks ties by traversal order) stays order-sensitive.

    Fail-closed: an expression with no recognisable table-calc head is treated as order-sensitive,
    exactly as before.
    """
    heads = _table_calc_heads(formula)
    if not heads:
        return True
    moving = _has_moving_bounds(formula)
    for head in heads:
        if head in _ORDER_INDEPENDENT_VALUE_HEADS:
            continue
        if head in _ORDER_INSENSITIVE_HEADS and not moving:
            continue
        return True
    return False


# -- result --------------------------------------------------------------------
@dataclass
class TableCalcTranslation:
    """The outcome of mapping one :class:`TableCalcUsage` to DAX (or to a handoff)."""
    worksheet: str
    field: str                              # the field caption
    intent: str
    status: str                             # "translated" | "handoff"
    dax: Optional[str] = None
    partition_by: Tuple[str, ...] = ()
    order_by: Tuple = ()                    # captions or (caption, "ASC"|"DESC") pairs
    translated_by: Optional[str] = None     # provenance stamp when translated
    reason: Optional[str] = None            # why it was handed off
    handoff: Optional[dict] = None          # structured Tier-1 request (when status="handoff")

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        d["partition_by"] = list(self.partition_by)
        d["order_by"] = [list(o) if isinstance(o, (tuple, list)) else o
                         for o in self.order_by]
        return d


# -- helpers -------------------------------------------------------------------
def _dim_pills(usage):
    """Shelf pills that are real partition dimensions (not aggregated measures / calc instances)."""
    out = []
    for pill in list(usage.rows) + list(usage.cols):
        if pill.derivation in _AGG_DERIVATIONS or pill.derivation == "User":
            continue
        out.append(pill)
    return out


def _is_plain_dim_column(usage, column: str) -> bool:
    """True iff ``column`` appears on a shelf as a plain (non-derived) dimension pill."""
    for pill in list(usage.rows) + list(usage.cols):
        if pill.column == column:
            return pill.derivation == "None"
    return False


def _handoff(usage, intent, reason) -> TableCalcTranslation:
    base = usage.formula if usage.kind == "field" else None
    request = {
        "worksheet": usage.worksheet,
        "field": usage.caption,
        "kind": usage.kind,
        "calc_type": usage.calc_type,
        "formula": base,
        "base_column": usage.column,
        "intent": intent,
        "aggregation": usage.aggregation,
        "window_from": usage.window_from,
        "window_to": usage.window_to,
        "window_options": usage.window_options,
        "rank_options": usage.rank_options,
        "ordering_type": usage.ordering_type,
        "ordering_fields": list(usage.ordering_fields),
        "sort_field": usage.sort_field,
        "sort_direction": usage.sort_direction,
        "secondary": bool(getattr(usage, "secondary", False)),
        "shelf_rows": [[p.column, p.derivation] for p in usage.rows],
        "shelf_cols": [[p.column, p.derivation] for p in usage.cols],
        "reason": reason,
    }
    return TableCalcTranslation(
        worksheet=usage.worksheet, field=usage.caption, intent=intent,
        status="handoff", reason=reason, handoff=request)


def _rank_formula(usage, col) -> Tuple[Optional[str], Optional[str]]:
    """Synthesize the Tableau ``RANK*`` formula for a Rank quick table calc from its ``rank-options``.

    A Rank QTC has no ``aggregation`` attr (it sits on the pill), so the inner aggregate is the
    pill's ``derivation`` (e.g. ``Sum`` -> ``SUM([col])``). ``rank-options`` is a comma-joined
    ``"<tie-mode>,<direction>"`` (e.g. ``"Competition,Descending"``); a missing token defaults to
    Tableau's own default (competition ranking, descending). Fail-closed: the 'Unique' tie mode (its
    addressing-order tiebreak is not faithfully expressible in DAX) and any unrecognized ranking
    token hand off rather than emit an unfaithful rank.
    """
    agg = usage.aggregation or getattr(usage, "derivation", None)
    if agg not in _AGG_FN:
        return None, f"Rank over unsupported aggregation {agg!r}"
    tokens = [t.strip().lower() for t in (usage.rank_options or "").split(",") if t.strip()]
    direction = "asc" if any(t.startswith("asc") for t in tokens) else "desc"
    tie_tokens = [t for t in tokens if not (t.startswith("asc") or t.startswith("desc"))]
    if "unique" in tie_tokens:
        return None, ("Rank with 'Unique' ranking breaks ties by addressing order, which is not "
                      "faithfully expressible in DAX (RANK_UNIQUE falls back)")
    unknown = [t for t in tie_tokens if t not in _RANK_TIE_FN]
    if unknown:
        return None, f"Rank with unsupported ranking option {unknown[0]!r}"
    tie = tie_tokens[0] if tie_tokens else "competition"
    return f"{_RANK_TIE_FN[tie]}({_AGG_FN[agg]}([{col}]), '{direction}')", None


def _synthesize_formula(usage) -> Tuple[Optional[str], Optional[str]]:
    """For a Quick Table Calc, build the equivalent Tableau table-calc formula.

    Returns ``(formula, None)`` or ``(None, reason)``. User-defined calc fields already carry a
    formula and skip this path.
    """
    ct = usage.calc_type
    agg = usage.aggregation
    col = usage.column or ""
    # The workbook extractor emits bare field ids, but this is a public entry point that
    # orchestrators / agents may also call directly -- tolerate a bracketed id rather than
    # double-wrapping it into "[[col]]" and degrading to a misleading parser handoff.
    if col.startswith("[") and col.endswith("]"):
        col = col[1:-1]
    if ct == "CumTotal":
        if agg not in _RUNNING_FN:
            return None, f"CumTotal with unsupported aggregation {agg!r}"
        return f"{_RUNNING_FN[agg]}({_AGG_FN[agg]}([{col}]))", None
    if ct == "WindowTotal":
        if agg not in _WINDOW_FN:
            return None, f"WindowTotal with unsupported aggregation {agg!r}"
        if usage.window_from is not None or usage.window_to is not None:
            # A moving window with relative bounds: faithful only when BOTH bounds are integer
            # literals (the seam's WINDOW(start, REL, end, REL) form, oracle-certified for
            # SUM/AVG/MIN/MAX). A one-sided / non-integer bound is not a complete moving frame, so
            # fall back rather than guess.
            if not (isinstance(usage.window_from, int) and isinstance(usage.window_to, int)):
                return None, ("moving window needs both integer-literal bounds (got "
                              f"from={usage.window_from!r}, to={usage.window_to!r})")
            return (f"{_WINDOW_FN[agg]}({_AGG_FN[agg]}([{col}]), "
                    f"{usage.window_from}, {usage.window_to})", None)
        return f"{_WINDOW_FN[agg]}({_AGG_FN[agg]}([{col}]))", None
    if ct == "Rank":
        return _rank_formula(usage, col)
    return None, f"Quick Table Calc type {ct!r} not yet supported in Tier 0"


def _field_scope_addressing(usage, order_sensitive: bool):
    """Derive ``(order_by, partition_by, None)`` for an explicit ``Field`` scope, else a reason.

    Tableau "Specific Dimensions": the checked dimensions (``ordering_fields``) are the
    **addressing** direction; the remaining viz dimensions are the **partition**; an explicit
    ``<sort>`` (or the addressed dimension's natural order) defines the order within. We only take
    this path when every dimension involved is a *plain* dimension -- a sort by an aggregate
    measure, or a partition at a date grain (Year/Month/...), is not faithfully expressible
    through the window seam and is handed off instead.

    For an **order-sensitive** calc (running / index / rank / lookup) the order must be
    unambiguous: a single addressing dimension, or an explicit sort by one plain dimension.
    Two or more addressing dimensions leave the slowest->fastest order unrecoverable from the
    workbook, so we hand off rather than guess. For an **order-insensitive** full-partition
    window aggregate the value does not depend on order, so any number of addressing dimensions
    is faithful (the order spec merely frames the partition).
    """
    if not usage.ordering_fields:
        return None, None, "Field scope without an explicit ordering field"

    # partition = shelf dimensions not in the addressing set; require all to be plain dims.
    addressing = set(usage.ordering_fields)
    partition = []
    for pill in _dim_pills(usage):
        if pill.column in addressing:
            continue
        if pill.derivation != "None":
            return None, None, (f"partition includes a date-grain dimension "
                                f"[{pill.column}]/{pill.derivation} (needs date-table modeling)")
        if pill.column not in partition:
            partition.append(pill.column)

    if not order_sensitive:
        # full-partition window aggregate: value is order-independent, so address by the checked
        # dims in any order (the seam still needs a non-empty order spec to frame the window).
        order_by = tuple((f, "ASC") for f in usage.ordering_fields)
        return order_by, tuple(partition), None

    # order-sensitive: the order must be unambiguous.
    if len(usage.ordering_fields) > 1:
        return None, None, (
            "order-sensitive table calc addressed by multiple dimensions "
            f"{list(usage.ordering_fields)}: the slowest->fastest order among them is not "
            "recoverable from the workbook encoding")
    if usage.sort_field:
        if not _is_plain_dim_column(usage, usage.sort_field):
            return None, None, ("orders by an aggregate/derived field "
                                f"[{usage.sort_field}] (window seam orders by base columns only)")
        direction = (usage.sort_direction or "ASC").upper()
        order_by = ((usage.sort_field, direction),)
    else:
        order_by = tuple((f, "ASC") for f in usage.ordering_fields)
    return order_by, tuple(partition), None


def _scope_relative_rows_addressing(usage, order_sensitive):
    """Recover ``(order_by, partition_by, None)`` for the scope-relative ``Rows`` pane scope from
    the worksheet shelves, or ``(None, None, reason)``.

    VERIFIED against real Tableau output (a day-grain DoD heat grid and an unpartitioned line
    chart): under the ``Rows`` scope the calc **restarts at each Rows-shelf row** (so the Rows-shelf
    dimensions are the **partition**) and **runs across the Cols-shelf dimensions** (so the Cols
    dimensions are the **order**, the "across" axis). This is the one scope-relative token whose
    across/down direction is pinned -- every other token (``Pane`` / ``Columns`` / ``Cell`` /
    ``Table`` / the compound ones) still hands off, because its direction is not recoverable from
    the workbook alone.

    Gates (fail-closed): a partition (Rows) pill must be a **plain** dimension -- a date-grain
    partition is not faithfully expressible through the window seam. An **aggregated** Rows pill is
    not a blocker and is SKIPPED: aggregation makes a pill a measure (the mark's value / the axis of
    a line chart), and Tableau partitions only by DIMENSIONS, so it contributes no partitioning --
    with SUM([Sales]) alone on Rows the calc addresses across the whole table, which is exactly
    Tableau's "Table (Across)". A ``User`` calc pill is skipped on the SAME proof, but only when its
    own formula provably aggregates (:func:`_formula_is_aggregate`); a row-level or LOD calc pill
    still hands off, because it may genuinely BE a dimension and silently dropping a real partition
    would emit a confidently wrong window. The order (Cols) axis must carry at least one dimension
    and no aggregate; a **date-grain** order pill IS allowed (it is the natural chronological
    order). An order-sensitive calc addressed across more than one Cols dimension hands off (their
    slowest->fastest order is ambiguous), mirroring the Field-scope rule.
    """
    scope = getattr(usage, "scope_formulas", None) or {}
    partition = []
    for pill in usage.rows:
        if pill.derivation in _AGG_DERIVATIONS:
            continue  # an aggregated pill is a measure, not an addressing dimension
        if pill.derivation == "User":
            if _formula_is_aggregate(scope.get(pill.column)):
                continue  # a calc pill whose own formula aggregates is likewise a measure
            return None, None, ("Rows-shelf partition carries an aggregate/calc pill "
                                f"[{pill.column}]/{pill.derivation} (not a plain dimension)")
        if pill.derivation != "None":
            return None, None, (f"partition includes a date-grain dimension "
                                f"[{pill.column}]/{pill.derivation} (needs date-table modeling)")
        if pill.column not in partition:
            partition.append(pill.column)

    order_dims = []
    for pill in usage.cols:
        if pill.derivation in _AGG_DERIVATIONS or pill.derivation == "User":
            return None, None, ("order (Cols) axis carries an aggregate/calc pill "
                                f"[{pill.column}]/{pill.derivation}, not a dimension to order across")
        if pill.column not in order_dims:
            order_dims.append(pill.column)
    if not order_dims:
        return None, None, ("scope-relative 'Rows' addressing with no Cols dimension to order "
                            "across: the across direction is not recoverable")
    if order_sensitive and len(order_dims) > 1:
        return None, None, ("order-sensitive 'Rows' table calc addressed across multiple Cols "
                            f"dimensions {order_dims}: their slowest->fastest order is ambiguous")
    order_by = tuple((c, "ASC") for c in order_dims)
    return order_by, tuple(partition), None


_CONST_LITERAL_RE = re.compile(
    r'^\s*(?:"[^"]*"|\'[^\']*\'|[+-]?\d+(?:\.\d+)?)\s*$'
)
_ROW_AGG_PREFIX_RE = re.compile(
    r"\b(?:SUM|AVG|MIN|MAX|MEDIAN|COUNT|COUNTD|STDEV|STDEVP|VAR|VARP)\s*\(\s*$",
    re.IGNORECASE,
)


def _match_field_param_spec(col_name, usage_ds, field_param_specs):
    """Return the unique dimension-role field-parameter spec matching *col_name* (preferring the
    usage's own datasource island), or ``None`` when none/ambiguous."""
    if not col_name or not field_param_specs:
        return None
    key = str(col_name).strip().strip("[]").lower()
    if not key:
        return None
    ds_low = str(usage_ds).strip().lower() if usage_ds else None
    island_hits, global_hits = [], []
    for sp in field_param_specs:
        if not isinstance(sp, dict) or (sp.get("role") or "").lower() != "dimension":
            continue
        entries = sp.get("entries") or []
        if len(entries) < 2 or not all(
            e.get("table") and e.get("column") and not e.get("is_measure")
            for e in entries
        ):
            continue
        sp_keys = {
            str(sp.get("calc_name") or "").strip().strip("[]").lower(),
            str(sp.get("internal_name") or "").strip().strip("[]").lower(),
        }
        sp_keys.discard("")
        if key not in sp_keys:
            continue
        sp_ds = str(sp.get("datasource") or "").strip().lower() or None
        if ds_low and sp_ds == ds_low:
            island_hits.append(sp)
        global_hits.append(sp)
    if len(island_hits) == 1:
        return island_hits[0]
    if not island_hits and len(global_hits) == 1:
        # When the usage carries an explicit datasource island, NEVER fall back to a field
        # parameter belonging to a DIFFERENT known datasource island. Only allow an unscoped
        # spec (datasource is None) or an unscoped usage (ds_low is None).
        g_ds = str(global_hits[0].get("datasource") or "").strip().lower() or None
        if not ds_low or g_ds is None:
            return global_hits[0]
    return None


def _scope_relative_columns_addressing(usage, order_sensitive, *,
                                       base_formula_lookup=None, measure_refs=None):
    """Recover ``(order_by, partition_by, None)`` for the scope-relative ``Columns`` pane scope, or
    ``(None, None, reason)``.

    ``Columns`` is the MIRROR of the verified ``Rows`` rule -- Tableau's "Table (across)": the
    Cols-shelf dimensions partition and the calc addresses over the Rows-shelf dimensions. Only the
    ADDRESSING half of that mirror is evidenced (a live-verified percent-of-total whose denominator
    is ``ALLSELECTED(<the two Rows dims>)`` in a view whose Cols shelf holds only ``SUM(Sales)``);
    the PARTITION half is not, because that specimen had no Cols dimension to partition by. So this
    deliberately handles only the slice where the unevidenced half cannot matter:

    * an **order-sensitive** calc hands off -- the slowest->fastest direction over the Rows dims is
      not pinned, and getting it wrong silently reorders a running/offset calc.
    * a surviving **Cols dimension** hands off -- that is exactly the unevidenced partition half.
      With no Cols dimension the partition is empty under either reading, so it is forced, not
      guessed. Aggregated and provably-aggregating ``User`` pills are measures (the mark's value),
      not partitioning dimensions, and are skipped on the same proof as the ``Rows`` path.

    Within that slice the answer is fully determined: partition = (), addressing = the Rows dims.
    An order-INSENSITIVE window covers its whole partition, so the order among several Rows dims is
    immaterial (unlike the ``Rows`` path, which must hand off on multiple order dims) -- but DAX
    still requires an ORDERBY for a relation-less window, so the Rows dims are emitted as the order.
    """
    if order_sensitive:
        return None, None, ("scope-relative 'Columns' addressing on an order-sensitive table calc: "
                            "the slowest->fastest direction over the Rows dimensions is not pinned")

    scope = getattr(usage, "scope_formulas", None) or {}
    base_lu = base_formula_lookup or {}
    mrefs = {str(k).strip().lower() for k in (measure_refs or ())}

    def _pill_formula(col):
        return scope.get(col) or base_lu.get(str(col or "").strip().lower())

    def _is_measure(pill):
        if pill.derivation in _AGG_DERIVATIONS:
            return True
        if pill.derivation == "User":
            if str(pill.column or "").strip().lower() in mrefs:
                return True
            return _formula_is_aggregate(_pill_formula(pill.column))
        return False

    for pill in usage.cols:
        if _is_measure(pill):
            continue
        return None, None, ("scope-relative 'Columns' addressing with a Cols-shelf dimension "
                            f"[{pill.column}]/{pill.derivation}: whether it partitions is not "
                            "recoverable from the workbook encoding")

    order_dims = []
    for pill in usage.rows:
        if _is_measure(pill):
            continue  # a measure on Rows is the mark's value, not an addressing dimension
        if pill.derivation == "User":
            return None, None, ("addressing (Rows) axis carries a calc pill "
                                f"[{pill.column}]/{pill.derivation} that does not provably aggregate")
        pf = _pill_formula(pill.column)
        if pf and _CONST_LITERAL_RE.match(pf):
            continue
        if pill.column not in order_dims:
            order_dims.append(pill.column)
    if not order_dims:
        return None, None, ("scope-relative 'Columns' addressing with no Rows dimension to address "
                            "over: the calc's scope is not recoverable")
    return tuple((c, "ASC") for c in order_dims), (), None


# -- public API ----------------------------------------------------------------
def _addressing_for(usage, order_sensitive, *, base_formula_lookup=None, measure_refs=None):
    """Recover ``(order_by, partition_by, reason)`` for a usage from its addressing scope.

    The explicit ``Field`` scope ("Specific Dimensions") is recovered from the stated ordering
    fields; the ``Rows`` pane scope is recovered from the worksheet shelves (VERIFIED: partition =
    the Rows-shelf dims, order = across the Cols-shelf dims). ``Columns`` is that rule's mirror and
    is recovered only where its unevidenced half cannot matter (see
    :func:`_scope_relative_columns_addressing`). Every other scope-relative token stays a handoff --
    its across/down direction is not recoverable from the workbook encoding here.
    """
    if usage.ordering_type == "Field":
        return _field_scope_addressing(usage, order_sensitive)
    if usage.ordering_type == "Rows":
        return _scope_relative_rows_addressing(usage, order_sensitive)
    if usage.ordering_type == "Columns":
        return _scope_relative_columns_addressing(
            usage, order_sensitive,
            base_formula_lookup=base_formula_lookup, measure_refs=measure_refs)
    return (None, None,
            f"scope-relative addressing {usage.ordering_type!r}: the across/down direction that "
            "fixes the partition is not recoverable from the workbook encoding")


def _inline_calc_formula(key, base_formula_lookup, seen):
    """Resolve a calc id/caption to its formula, recursively inlining nested calc references so the
    result is a self-contained aggregate expression. Returns ``None`` when ``key`` is not a known
    calc. Cycle-guarded (a reference chain that loops fails closed -> ``None``); a bracketed
    reference that is NOT itself a known calc (a raw field, or the ``__tableau_internal_object_id__``
    token) is left verbatim so the downstream measure parser resolves it normally.
    """
    k = (key or "").strip().lower()
    formula = base_formula_lookup.get(k)
    if formula is None:
        return None
    if k in seen:
        return None
    seen = seen | {k}

    def _sub(m):
        # Same qualified-reference guard as :func:`_inline_scope_calcs`: the NAME half of
        # ``[Parameters].[X]`` is half of one token, not a calc reference. A Tableau parameter
        # column's "formula" IS its current value, so without this the recursion rewrites
        # ``[Parameters].[Start Date]`` into ``[Parameters].(#2020-01-01#)`` -- a reference that
        # names no parameter and can never resolve. Both inliners must agree, or a mangling simply
        # moves one level down and looks fixed.
        if _PARAM_QUALIFIER_RE.search(formula[:m.start()]):
            return m.group(0)
        inner = _inline_calc_formula(m.group(1), base_formula_lookup, seen)
        return f"({inner})" if inner is not None else m.group(0)

    return re.sub(r"\[([^\[\]]+)\]", _sub, formula)


def _pct_diff_base_formula(usage, base_formula_lookup):
    """Return ``(base_formula, None)`` -- the pure Tableau aggregate a percent-difference QTC is
    computed over -- or ``(None, reason)`` when the base cannot be recovered as a single aggregate.

    Two shapes are faithful: (a) the QTC sits over a NAMED calc (the pilot's ``[count orders] + 100``)
    whose formula is inlined (recursively) to a self-contained aggregate; (b) the QTC sits directly
    over an aggregated pill (``pcdf`` of ``SUM([Sales])``), rebuilt as ``{AGG}([{col}])``. Anything
    else (an unknown base, or a non-aggregated pill) hands off honestly.
    """
    col = (usage.column or "").strip()
    if col.startswith("[") and col.endswith("]"):
        col = col[1:-1]
    if base_formula_lookup:
        inlined = _inline_calc_formula(col, base_formula_lookup, set())
        if inlined is not None:
            return inlined, None
    agg = getattr(usage, "aggregation", None)
    if agg in _AGG_FN:
        return f"{_AGG_FN[agg]}([{col}])", None
    return None, (f"table-calc base [{col}] is neither a known calc nor a directly "
                  f"aggregated pill (aggregation={agg!r})")


_WS_RE = re.compile(r"\s+")


def extract_percent_diff_base(formula):
    """If ``formula`` is EXACTLY a percent-difference-from-the-previous-row composite
    ``(X - LOOKUP(X, -1)) / ABS(LOOKUP(X, -1))``, return the inner aggregate ``X`` (whitespace
    collapsed); otherwise return ``None``.

    This recognizes the hand-written form a user authors as a NAMED calc field (the pilot's
    ``Percent Difference``) -- distinct from the quick-table-calc ``PctDiff`` pill, which carries a
    ``calc_type`` and is handled by :func:`_pct_diff_base_formula`. The three ``X`` occurrences must
    be byte-identical after whitespace collapse, so a structurally different composite (a percent
    difference over a DIFFERENT base in the numerator vs denominator, say) never matches -- the
    detector is fail-closed by construction. ``X`` itself is validated as a numeric aggregate later,
    by :func:`calc_to_dax.translate_percent_diff_to_dax`.
    """
    if not formula:
        return None
    s = _WS_RE.sub("", formula)
    if not (s.startswith("(") and s.endswith(")")):
        return None
    # Find the top-level ``-LOOKUP(`` (at paren depth 1) that separates X from the first LOOKUP.
    depth = 0
    cut = -1
    for i, ch in enumerate(s):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "-" and depth == 1 and s[i + 1:i + 8] == "LOOKUP(":
            cut = i
            break
    if cut < 1:
        return None
    x = s[1:cut]
    if not x:
        return None
    expected = "({x}-LOOKUP({x},-1))/ABS(LOOKUP({x},-1))".format(x=x)
    return x if s == expected else None


def inherited_addressing(usage, calc_tokens=()):
    """Recover ``(order_by, partition_by, reason)`` to LEND to an UNPLACED calc from a PLACED
    consumer ``usage`` whose formula references it.

    An unplaced table calc (one that is never dropped on a shelf -- e.g. a percent-difference measure
    used only inside a Grey/Red colour rule and a tooltip) has no addressing of its own. When a
    PLACED consumer references it, the consumer's worksheet supplies a faithful default window: the
    order runs across the consumer's plain/date **Cols** axis (the natural "across" direction) and the
    partition is the consumer's plain **Rows** dimensions only. Unlike the strict scope-relative
    recovery, a non-plain Rows pill is **excluded** from the inherited partition rather than rejected
    -- the unplaced calc inherits only the clean categorical context, never a window the seam cannot
    express. A CALC pill (``calc_tokens`` / a ``Calculation_*`` token) is excluded from BOTH axes: a
    calculated field is not a faithful physical partition or order column (on a line chart its Rows
    pill is the plotted measure, not a categorical partition -> the percent difference is unpartitioned).
    Fail-closed (``reason``) when, after exclusions, the consumer carries no plain/date Cols axis to
    order across.
    """
    order_dims = []
    for pill in usage.cols:
        if pill.derivation in _AGG_DERIVATIONS or pill.derivation == "User":
            continue
        if _is_calc_token(pill.column, calc_tokens):
            continue
        if pill.column not in order_dims:
            order_dims.append(pill.column)
    if not order_dims:
        return None, None, ("consumer worksheet carries no plain Cols dimension to order across: "
                            "the prior-row direction is not recoverable")
    partition = []
    for pill in usage.rows:
        if pill.derivation != "None":
            continue
        if _is_calc_token(pill.column, calc_tokens):
            continue
        if pill.column not in partition:
            partition.append(pill.column)
    order_by = tuple((c, "ASC") for c in order_dims)
    return order_by, tuple(partition), None


def _inline_refs_in_expr(expr, base_formula_lookup):
    """Inline every ``[calc]`` reference inside an arbitrary expression to a self-contained aggregate.
    A bracketed token that is NOT a known calc (a raw field, or the ``__tableau_internal_object_id__``
    token) is left verbatim so the downstream measure parser resolves it normally.
    """
    if not base_formula_lookup:
        return expr

    def _sub(m):
        inner = _inline_calc_formula(m.group(1), base_formula_lookup, set())
        return f"({inner})" if inner is not None else m.group(0)

    return re.sub(r"\[([^\[\]]+)\]", _sub, expr)


def translate_unplaced_percent_diff(calc_formula, consumer_usage, resolver,
                                    known_tables=None, base_formula_lookup=None, calc_tokens=(),
                                    order_resolver=None):
    """Force-translate an UNPLACED percent-difference measure calc by inheriting addressing from a
    PLACED consumer usage that references it.

    A percent-difference measure authored as a named calc but never dropped on a shelf (the pilot's
    ``Percent Difference``, used only inside a Grey/Red colour rule and a tooltip) has no addressing
    of its own, so the plain measure path can only stub it (``LOOKUP`` needs a window). When a placed
    consumer references it, that consumer's worksheet lends a faithful window via
    :func:`inherited_addressing` (``calc_tokens`` keeps the consumer's calc pills out of that window).
    Returns ``(dax, reason, order_by, partition_by)``: ``dax`` is ``None`` (with ``reason``) --
    fail-closed -- when the formula is not an exact percent-difference composite, the consumer carries
    no orderable axis, or the inlined base aggregate does not translate; the recovered
    ``order_by``/``partition_by`` are returned for provenance either way.
    """
    base = extract_percent_diff_base(calc_formula)
    if base is None:
        return (None,
                "not a (X - LOOKUP(X,-1)) / ABS(LOOKUP(X,-1)) percent-difference composite",
                (), ())
    base = _inline_refs_in_expr(base, base_formula_lookup or {})
    order_by, partition_by, reason = inherited_addressing(consumer_usage, calc_tokens=calc_tokens)
    if reason is not None:
        return None, reason, (), ()
    dax, seam_reason, _tables = translate_percent_diff_to_dax(
        base, resolver, partition_by=partition_by, order_by=order_by, known_tables=known_tables,
        order_resolver=order_resolver)
    if dax is None:
        return None, f"percent-difference seam fallback: {seam_reason}", order_by, partition_by
    return dax, None, order_by, partition_by


def _translate_composite_over_base(usage, intent, resolver, *, base_formula_lookup, known_tables,
                                   order_resolver, order_sensitive, emitter, fallback_label):
    """Shared driver for the composite over-a-base QTCs (percent-difference / difference /
    percent-of-total): recover the base aggregate, recover the worksheet addressing, then hand both
    to the dedicated faithful ``emitter``. Each is a scalar composite the single-head window seam
    cannot parse, so each gets its own emitter; the base recovery + addressing recovery + result
    shaping are identical, and fail-closed at every step (an unrecoverable base, an un-pinnable
    addressing, or an emitter fallback all hand off with the recovered facts intact)."""
    base, base_reason = _pct_diff_base_formula(usage, base_formula_lookup or {})
    if base is None:
        return _handoff(usage, intent, base_reason)
    order_by, partition_by, reason = _addressing_for(usage, order_sensitive=order_sensitive)
    if reason is not None:
        return _handoff(usage, intent, reason)
    dax, seam_reason, _tables = emitter(
        base, resolver, partition_by=partition_by, order_by=order_by,
        known_tables=known_tables, order_resolver=order_resolver)
    if dax is None:
        return _handoff(usage, intent, f"{fallback_label} seam fallback: {seam_reason}")
    return TableCalcTranslation(
        worksheet=usage.worksheet, field=usage.caption, intent=intent,
        status="translated", dax=dax, partition_by=partition_by, order_by=order_by,
        translated_by="deterministic (workbook addressing)")


_PARAM_REF = re.compile(r"\[Parameters\]\s*\.")
# The parameter NAME inside a qualified reference: ``[Parameters].[Top N?]`` -> ``Top N?``. The
# measure path resolves exactly this token (``calc_to_dax._Parser._resolve_param(parts[1])``), so
# matching its shape here keeps one definition of "which parameter is this".
_PARAM_NAME_RE = re.compile(r"\[Parameters\]\s*\.\s*\[([^\[\]]*)\]")
# A ``[Parameters].`` qualifier ending exactly where the next bracketed token begins. Used to tell
# the NAME half of a qualified parameter reference from an ordinary ``[calc]`` reference, which
# look identical to a bracket-level regex.
_PARAM_QUALIFIER_RE = re.compile(r"\[Parameters\]\s*\.\s*\Z")


def _unresolved_params(formula, param_resolver):
    """Parameter names in ``formula`` that ``param_resolver`` cannot answer.

    Returns every ``[Parameters].[X]`` the resolver declines, so the caller can proceed ONLY when
    the whole formula is modellable. Partial resolution is deliberately not attempted: leaving one
    ``[Parameters].`` behind hands the lexer a bare ``.`` and produces a stray-character complaint
    about a syntax error that does not exist -- the exact misdiagnosis the handoff text at the two
    call sites was written to avoid.

    With no resolver every parameter is unresolved, so both guards behave exactly as before.
    """
    names = _PARAM_NAME_RE.findall(formula or "")
    # A ``[Parameters].`` that is not a plain ``[Parameters].[Name]`` (an aggregate wrapper, a
    # malformed reference) has no name to look up -- report it so the caller still declines rather
    # than silently treating an unnamed reference as fully resolved.
    if _PARAM_REF.search(formula or "") and not names:
        return ["<unnamed>"]
    if not param_resolver:
        return list(names)
    out = []
    for n in names:
        try:
            if param_resolver(n) is None:
                out.append(n)
        except Exception:
            out.append(n)
    return out


def _has_table_calc_head(formula):
    """True iff ``formula`` calls a table-calculation function (field refs blinded first)."""
    blind = _BRACKETED.sub(" ", formula or "")
    return any(m.group(1).upper() in _TABLE_CALCS for m in _CALL.finditer(blind))


_BARE_NUM_RE = re.compile(r"^\s*-?(?:\d+(?:\.\d+)?|\.\d+)\s*$")


def _inline_scope_calcs(formula, scope_formulas, scope_addressing=None, own_addressing=None,
                        param_resolver=None, measure_refs=None, base_formula_lookup=None,
                        skip_inline_keys=None):
    """Inline references to OTHER calc fields on the same worksheet.

    A table calc is routinely written over a NAMED calc (``Total([New Inbound Referrals])``). The
    seam parses in measure context, where a bare ``[calc]`` reference is just an unaggregated field
    and falls back -- but the referenced calc's own formula supplies the aggregate. Inlining it
    makes the formula self-contained without changing its meaning.

    A referenced calc that is ITSELF a table calculation is the LAYERED case, and whether it can be
    inlined turns on ONE fact: the addressing each is evaluated at.

    * SAME addressing -> one evaluation pass. Tableau computes the inner value per mark and the
      outer over those values, which is exactly what nested window functions do; the seam already
      renders a table-calc head nested inside another (verified: ``RANK(101 - RANK(x))`` emits
      nested ``RANKX``). Inlining is faithful, not a flattening.
    * DIFFERENT addressing -> a genuine second addressing pass. Flattening would silently compute
      the wrong thing, so it still declines.

    Tableau records the per-nested-calc addressing on the consuming pill, so this is read from the
    workbook rather than assumed (see ``workbook_table_calcs._scope_addressing``). When that record
    is absent the old conservative behaviour stands: any nested table calc declines.

    Returns ``(formula, None)`` or ``(None, reason)``. It likewise declines when the expansion would
    drag in an unmodeled ``[Parameters].`` reference -- the calc is genuinely untranslatable either
    way, and reporting the parameter is truthful, whereas inlining it lets the lexer trip on the
    ``.`` and blame a stray character.
    """
    if not formula or (not scope_formulas and not base_formula_lookup):
        return formula, None
    lookup = {}
    if base_formula_lookup:
        for k, v in base_formula_lookup.items():
            if v:
                lookup[str(k).strip().lower()] = v
    if scope_formulas:
        for k, v in scope_formulas.items():
            if v:
                lookup[str(k).strip().lower()] = v
    if not lookup:
        return formula, None
    mrefs = {str(k).strip().lower() for k in (measure_refs or ())}
    skip_keys = {str(k).strip().lower() for k in (skip_inline_keys or ())}
    addressing = {str(k).strip().lower(): v
                  for k, v in (scope_addressing or {}).items()}
    stacked = []
    parameterised = []

    def _same_addressing(ref):
        nested = addressing.get(str(ref).strip().lower())
        return nested is not None and own_addressing is not None and nested == own_addressing

    def _sub(m):
        # The NAME half of a qualified ``[Parameters].[X]`` reference is not a scope calc to
        # inline -- it is half of one token. A Tableau parameter column carries its CURRENT VALUE
        # as its formula (``<calculation formula='#2020-01-01#'/>``), so inlining it here rewrote
        # ``[Parameters].[Start Date]`` into ``[Parameters].(#2020-01-01#)``: a reference no longer
        # naming any parameter, which then failed the parameter guard as "unmodeled" and, left to
        # the lexer, would blame a stray ``.``. Measured on the corpus, this mangling accounted for
        # every remaining declined parameter reference -- 34 occurrences, and ZERO of that shape
        # exist in any source workbook, so the engine produced all of them.
        if _PARAM_QUALIFIER_RE.search(formula[:m.start()]):
            return m.group(0)
        ref_low = m.group(1).strip().lower()
        # Never expand a field-parameter swap calc into its raw `CASE [Parameters]...` text; each
        # branch resolves it directly to that branch's physical column.
        if ref_low in skip_keys:
            return m.group(0)
        # Leave already-translated named measures verbatim so calc_to_dax references them cleanly
        # as `[Measure Name]` via measure_refs instead of re-expanding raw cross-table formulas --
        # EXCEPT when directly wrapped in a row-level aggregation (`AVG([RowCalc])`), where DAX
        # cannot aggregate a measure and the inner row expression must be expanded into an iterator.
        if ref_low in mrefs and not _ROW_AGG_PREFIX_RE.search(formula[:m.start()]):
            return m.group(0)
        inner = _inline_calc_formula(m.group(1), lookup, set())
        if inner is None:
            return m.group(0)           # a raw field / parameter -- leave verbatim
        # Never inline a bare numeric constant calc (e.g. `Number of Records = 1`) into SUM(1),
        # which destroys table attribution; leave it verbatim so calc_to_dax lowers SUM([Number of
        # Records]) cleanly to COUNTROWS('<Table>').
        if _BARE_NUM_RE.match(inner):
            return m.group(0)
        if _has_table_calc_head(inner) and not _same_addressing(m.group(1)):
            stacked.append(m.group(1))
            return m.group(0)
        if _PARAM_REF.search(inner):
            # Only decline when the parameter is genuinely unmodeled. With a ``param_resolver`` the
            # inlined body resolves to the ``[<Param> Value]`` picker measure downstream, so the
            # expansion is safe and the reference is not "unmodeled" at all.
            if _unresolved_params(inner, param_resolver):
                parameterised.append(m.group(1))
                return m.group(0)
        # The NEWLINE before the closing paren is load-bearing. A Tableau formula may end with a
        # ``//`` line comment (authors routinely leave a commented-out branch at the end), and
        # splicing that inline would comment out whatever the CALLER wrote after the reference --
        # measured on a real workbook as a trailing ``//END`` swallowing the ``), 'desc')`` that
        # closed the enclosing RANK, which surfaced only as a bare "expected ')'" parse error.
        # Terminating the inlined text with a newline bounds any such comment to its own line.
        return f"({inner}\n)"

    out = re.sub(r"\[([^\[\]]+)\]", _sub, formula)
    if stacked:
        return None, (f"references calc field [{stacked[0]}], itself a table calculation at a "
                      "DIFFERENT addressing: that is a stacked second addressing pass Tier 0 does "
                      "not model")
    if parameterised:
        return None, (f"references calc field [{parameterised[0]}], whose formula uses an unmodeled "
                      "parameter reference ([Parameters]. ...)")
    return out, None


def translate_table_calc_usage(usage, resolver, known_tables=None,
                               base_formula_lookup=None, order_resolver=None,
                               param_resolver=None, measure_refs=None,
                               related_tables=None, conformed_hubs=None,
                               inline_calcs=None,
                               field_param_specs=None, filter_graph=None,
                               measure_tables=None) -> TableCalcTranslation:
    """Map one :class:`TableCalcUsage` to faithful DAX or a structured Tier-1 handoff.

    ``resolver(caption) -> (table, column, type) | None`` is the same field resolver the rest of
    the translator uses. ``known_tables`` (an optional set of model table names) is threaded to the
    window seam so an object-id aggregate inside the formula (e.g. ``COUNT([__tableau_internal…]))``)
    resolves to ``COUNTROWS('<Table>')`` only when ``<Table>`` is a real model table.
    ``base_formula_lookup`` (``{calc-id/caption(lower) -> formula}``) lets a percent-difference quick
    table calc inline the formula of the NAMED calc it is computed over (e.g. ``[count orders]+100``).
    ``order_resolver`` (optional) is a TRUSTED ORDERBY-only addressing redirect (e.g. a continuous
    date axis -> the marked-calendar key ``Date[Date]`` on a related Date dimension); it only
    affects the addressing sort, never the inner aggregate or partition, and defaults to None for
    byte-identical output.
    ``param_resolver`` (``name -> "[Measure]" | (ref, dtype) | None``) is the SAME resolver the
    measure path already receives (``emit_value_parameters``'s), threaded so a table calc over a
    Tableau parameter resolves it to the ``[<Param> Value]`` picker measure emitted into this same
    model. ``None`` (the default, and every caller that does not pass one) keeps both parameter
    guards declining exactly as before, so output is byte-identical.
    """
    intent = _intent_for(usage)

    # 0) a stacked secondary calculation adds a second addressing pass Tier 0 does not model.
    if getattr(usage, "secondary", False):
        return _handoff(
            usage, intent,
            "secondary (stacked) table calculation: only the primary pass is synthesized in "
            "Tier 0, so the second addressing pass would be silently dropped")

    # 1) composite over-a-base QTCs the single-head window seam cannot parse, each routed to its own
    #    faithful emitter. Their base may be a named calc (inlined) or an aggregated pill.
    ct = (getattr(usage, "calc_type", "") or "")
    if usage.kind == "quick" and ct in _PCT_DIFF_TYPES:
        # (X - LOOKUP(X,-1)) / ABS(LOOKUP(X,-1)) -- order-sensitive (looks back one row).
        return _translate_composite_over_base(
            usage, intent, resolver, base_formula_lookup=base_formula_lookup,
            known_tables=known_tables, order_resolver=order_resolver, order_sensitive=True,
            emitter=translate_percent_diff_to_dax, fallback_label="percent-difference")
    if usage.kind == "quick" and ct in _DIFF_TYPES:
        # X - LOOKUP(X,-1) -- order-sensitive (looks back one row); null on the first row.
        return _translate_composite_over_base(
            usage, intent, resolver, base_formula_lookup=base_formula_lookup,
            known_tables=known_tables, order_resolver=order_resolver, order_sensitive=True,
            emitter=translate_difference_to_dax, fallback_label="difference")
    if usage.kind == "quick" and ct in _PCT_TOTAL_TYPES:
        # X / TOTAL(X) -- order-INSENSITIVE (a whole-scope re-aggregation), so multi-dim is faithful.
        return _translate_composite_over_base(
            usage, intent, resolver, base_formula_lookup=base_formula_lookup,
            known_tables=known_tables, order_resolver=order_resolver, order_sensitive=False,
            emitter=translate_percent_of_total_to_dax, fallback_label="percent-of-total")

    # Collect any dimension-role field-parameter identifiers belonging to this usage's island so
    # `_inline_scope_calcs` keeps them intact for per-branch resolution instead of pasting their
    # `CASE [Parameters]...` definition into the formula (e.g. `COUNTD([Swap Calc])`).
    usage_ds = getattr(usage, "datasource", None)
    fp_skip_keys = set()
    if field_param_specs:
        for _cand_col in (
            list(getattr(usage, "ordering_fields", None) or ())
            + [p.column for p in (getattr(usage, "rows", None) or ())]
            + [p.column for p in (getattr(usage, "cols", None) or ())]
        ):
            _sp = _match_field_param_spec(_cand_col, usage_ds, field_param_specs)
            if _sp is not None:
                for _k in (_cand_col, _sp.get("calc_name"), _sp.get("internal_name")):
                    if _k:
                        fp_skip_keys.add(str(_k).strip().strip("[]").lower())

    # 2) the table-calc formula (synthesized for a QTC; given for a user calc field).
    if usage.kind == "quick":
        formula, reason = _synthesize_formula(usage)
        if formula is None:
            return _handoff(usage, intent, reason)
    else:
        formula = (usage.formula or "").strip()
        if not formula:
            return _handoff(usage, intent, "user calc field carries no formula")
        # A table calc written over a NAMED calc needs that calc's formula inlined to become a
        # self-contained aggregate the measure-context seam can parse.
        formula, reason = _inline_scope_calcs(
            formula, getattr(usage, "scope_formulas", None),
            scope_addressing=getattr(usage, "scope_addressing", None),
            own_addressing=getattr(usage, "ordering_type", None),
            param_resolver=param_resolver,
            measure_refs=measure_refs,
            base_formula_lookup=base_formula_lookup,
            skip_inline_keys=fp_skip_keys)
        if formula is None:
            return _handoff(usage, intent, reason)
        # A parameter reference the table-calc seam cannot model: report it as the parameter
        # reference it is. The seam parses no ``[Parameters].`` form, so left alone the lexer trips
        # on the ``.`` and blames a stray character -- a reason that sends a reader hunting for a
        # syntax error that does not exist. Mirrors the identical guard on the INLINED path.
        #
        # With a ``param_resolver`` the seam CAN read it: the parameter resolves to the
        # ``[<Param> Value]`` picker measure ``emit_value_parameters`` already emits into this same
        # model, which is what the measure path has always done. Measured on the 34-workbook corpus,
        # this reason was 23 of 54 table-calc handoffs -- the single largest cause -- for parameters
        # that were modeled a few files away. Still declines when the resolver cannot answer, so an
        # unmodeled parameter keeps its truthful reason instead of a stray-character complaint.
        if _unresolved_params(formula, param_resolver):
            return _handoff(usage, intent,
                            "formula uses an unmodeled parameter reference ([Parameters]. ...): a "
                            "table calc's addressing seam cannot read a slicer selection")

    # 3) addressing -- recovered from the explicit Field scope or the Rows-shelf layout (never
    #    hard-coded); every other scope-relative token hands off.
    order_sensitive = _is_order_sensitive(formula)
    order_by, partition_by, reason = _addressing_for(
        usage, order_sensitive,
        base_formula_lookup=base_formula_lookup, measure_refs=measure_refs)
    if reason is not None:
        return _handoff(usage, intent, reason)

    # 3b) Field-parameter addressing: when exactly ONE addressing column is a dimension-role
    #     Field Parameter table (`Swap Calc`, `Show by Dimension`, etc.), compile the table calc
    #     once per branch column and wrap in `SWITCH(SELECTEDVALUE('<FP>'[<FP Order>], <default>), ...)`
    #     — fail-closed if ANY branch fails to translate.
    if field_param_specs:
        fp_matched = {}
        for _ac in [c for c, _ in order_by] + list(partition_by):
            _sp = _match_field_param_spec(_ac, usage_ds, field_param_specs)
            if _sp is not None:
                fp_matched[_ac] = _sp
        if len(fp_matched) > 1:
            return _handoff(usage, intent,
                            "addressing references multiple field parameters; cartesian branch "
                            "expansion is not modeled")
        if len(fp_matched) == 1:
            fp_col, spec = next(iter(fp_matched.items()))
            fp_keys = {
                str(fp_col).strip().strip("[]").lower(),
                str(spec.get("calc_name") or "").strip().strip("[]").lower(),
                str(spec.get("internal_name") or "").strip().strip("[]").lower(),
            }
            fp_keys.discard("")
            entries = sorted(spec["entries"], key=lambda e: int(e.get("order", 0)))
            branch_pairs = []
            for entry in entries:
                b_tbl, b_col = entry["table"], entry["column"]
                b_order = int(entry.get("order", 0))

                def _branch_resolve(name, _keys=fp_keys, _t=b_tbl, _c=b_col):
                    if str(name or "").strip().strip("[]").lower() in _keys:
                        return (_t, _c, "string")
                    return resolver(name)

                b_dax, b_reason, _bt = translate_tableau_table_calc_to_dax(
                    formula, _branch_resolve, partition_by=partition_by, order_by=order_by,
                    known_tables=known_tables, order_resolver=order_resolver,
                    param_resolver=param_resolver, measure_refs=measure_refs,
                    related_tables=related_tables, conformed_hubs=conformed_hubs,
                    inline_calcs=inline_calcs, filter_graph=filter_graph,
                    measure_tables=measure_tables)
                if b_dax is None:
                    return _handoff(
                        usage, intent,
                        f"field-parameter branch '{entry.get('label', b_col)}': {b_reason}")
                branch_pairs.append((b_order, b_dax))
            t_quoted = "'" + str(spec["table_name"]).replace("'", "''") + "'"
            o_col = spec.get("order_col") or f"{spec['table_name']} Order"
            o_quoted = "[" + str(o_col).replace("]", "]]") + "]"
            default_idx = int(spec.get("default_index") or 0)
            cases = ", ".join(f"{idx}, {bd}" for idx, bd in branch_pairs)
            sw_dax = f"SWITCH(SELECTEDVALUE({t_quoted}{o_quoted}, {default_idx}), {cases})"
            return TableCalcTranslation(
                worksheet=usage.worksheet, field=usage.caption, intent=intent,
                status="translated", dax=sw_dax, partition_by=partition_by, order_by=order_by,
                translated_by="deterministic (workbook addressing)")

    # 4) hand the synthesized formula + explicit addressing to the trusted window seam.
    dax, seam_reason, _tables = translate_tableau_table_calc_to_dax(
        formula, resolver, partition_by=partition_by, order_by=order_by,
        known_tables=known_tables, order_resolver=order_resolver,
        param_resolver=param_resolver, measure_refs=measure_refs,
        related_tables=related_tables, conformed_hubs=conformed_hubs,
        inline_calcs=inline_calcs, filter_graph=filter_graph,
        measure_tables=measure_tables)
    if dax is None:
        return _handoff(usage, intent, f"window seam fallback: {seam_reason}")
    return TableCalcTranslation(
        worksheet=usage.worksheet, field=usage.caption, intent=intent,
        status="translated", dax=dax, partition_by=partition_by, order_by=order_by,
        translated_by="deterministic (workbook addressing)")


def translate_table_calc_usages(usages, resolver, known_tables=None,
                                base_formula_lookup=None, order_resolver=None,
                                param_resolver=None) -> List[TableCalcTranslation]:
    """Batch :func:`translate_table_calc_usage` over an iterable of usages."""
    return [translate_table_calc_usage(u, resolver, known_tables=known_tables,
                                       base_formula_lookup=base_formula_lookup,
                                       order_resolver=order_resolver,
                                       param_resolver=param_resolver) for u in usages]
