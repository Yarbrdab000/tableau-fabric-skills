"""Unit + emitter-clean guard tests for :mod:`pbir_lint`.

Two layers:

  * UNIT -- hand-built ``{path: content}`` parts dicts exercise each of the two checks (visual-type
    validity R4, theme-name consistency R3) in isolation: a clean report yields ``[]`` and every
    distinct defect yields exactly one problem, with no false positives on a baseTheme-only report.
  * EMITTER-CLEAN GUARD -- the real :func:`twb_to_pbir.emit_pbir` output for a representative multi
    -visual workbook must lint clean, and the two regression locks (a colour-legend column emits the
    valid ``columnChart``, not ``stackedColumnChart``; every theme string matches and ends in
    ``.json``) hold. A final test corrupts an emitted visual type to prove the guard would CATCH a
    future regression rather than silently pass.
"""
import json

import pbir_lint
from pbir_lint import lint_pbir_parts, VALID_VISUAL_TYPES, lint_visual_model_bindings

import twb_to_pbir as R
from twb_to_pbir import emit_pbir, parse_twb

from test_twb_to_pbir import _workbook, _worksheet, _INST, _visual_parts


_THEME_DIR = "StaticResources/RegisteredResources/"


# -- unit fixtures -------------------------------------------------------------
def _report_json(ct_name="TableauPalette.json", item_name=None, item_path=None):
    """A report.json dict shaped exactly like ``report_json_part`` emits. ``ct_name=None`` -> a
    baseTheme-only report (no customTheme, no resource package)."""
    part = {
        "$schema": "https://.../report/1.0.0/schema.json",
        "layoutOptimization": "None",
        "themeCollection": {"baseTheme": {"name": "CY24SU10", "type": "SharedResources"}},
    }
    if ct_name is not None:
        part["themeCollection"]["customTheme"] = {"name": ct_name, "type": "RegisteredResources"}
        part["resourcePackages"] = [{
            "name": "RegisteredResources", "type": "RegisteredResources",
            "items": [{
                "name": ct_name if item_name is None else item_name,
                "path": ct_name if item_path is None else item_path,
                "type": "CustomTheme"}]}]
    return part


def _parts(ct_name="TableauPalette.json", item_name=None, item_path=None,
           theme_internal="__CT__", file_stored_as=None, visual_type="columnChart",
           include_theme_file=True):
    parts = {
        "definition/report.json": json.dumps(_report_json(ct_name, item_name, item_path)),
        "definition/pages/p/visuals/v/visual.json":
            json.dumps({"visual": {"visualType": visual_type}}),
    }
    if ct_name is not None and include_theme_file:
        internal = ct_name if theme_internal == "__CT__" else theme_internal
        stored = file_stored_as or (item_path if item_path is not None else ct_name)
        parts[_THEME_DIR + stored] = json.dumps({"name": internal, "dataColors": ["#4E79A7"]})
    return parts


# -- unit: clean ---------------------------------------------------------------
def test_clean_parts_lint_empty():
    assert lint_pbir_parts(_parts()) == []


def test_empty_parts_lint_empty():
    assert lint_pbir_parts({}) == []
    assert lint_pbir_parts(None) == []


def test_base_theme_only_no_false_positive():
    # no customTheme registered -> nothing to check, and a valid visual stays clean
    assert lint_pbir_parts(_parts(ct_name=None)) == []


# -- unit: visual-type validity (R4) -------------------------------------------
def test_invalid_visual_type_flagged():
    problems = lint_pbir_parts(_parts(visual_type="stackedColumnChart"))
    assert len(problems) == 1
    assert "stackedColumnChart" in problems[0]
    assert "visualType" in problems[0]


def test_invalid_bar_visual_type_flagged():
    problems = lint_pbir_parts(_parts(visual_type="stackedBarChart"))
    assert len(problems) == 1 and "stackedBarChart" in problems[0]


def test_valid_stacked_variants_are_clean():
    # the UNQUALIFIED column/bar ARE Power BI's stacked variants -> valid; so is stackedAreaChart
    for vt in ("columnChart", "barChart", "stackedAreaChart",
               "hundredPercentStackedColumnChart", "clusteredBarChart"):
        assert lint_pbir_parts(_parts(visual_type=vt)) == [], vt
        assert vt in VALID_VISUAL_TYPES


def test_visual_missing_type_is_ignored():
    parts = _parts()
    parts["definition/pages/p/visuals/v/visual.json"] = json.dumps({"visual": {}})
    assert lint_pbir_parts(parts) == []


# -- unit: theme-name consistency (R3) -----------------------------------------
def test_theme_name_missing_json_extension_flagged():
    problems = lint_pbir_parts(_parts(
        ct_name="Tableau", item_name="Tableau", item_path="Tableau",
        theme_internal="Tableau", file_stored_as="Tableau"))
    assert len(problems) == 1 and ".json" in problems[0]


def test_theme_resource_item_name_mismatch_flagged():
    problems = lint_pbir_parts(_parts(
        ct_name="TableauPalette.json", item_name="Other.json", item_path="Other.json"))
    assert len(problems) == 1
    assert "match its RegisteredResources item" in problems[0]


def test_theme_file_internal_name_mismatch_flagged():
    problems = lint_pbir_parts(_parts(theme_internal="Tableau"))
    assert len(problems) == 1
    assert "internal name" in problems[0]


def test_theme_file_not_bundled_flagged():
    problems = lint_pbir_parts(_parts(include_theme_file=False))
    assert len(problems) == 1
    assert "not bundled" in problems[0]


def test_no_custom_theme_item_flagged():
    # customTheme declared in themeCollection but no RegisteredResources CustomTheme item backs it
    report = _report_json()
    report.pop("resourcePackages", None)
    parts = {
        "definition/report.json": json.dumps(report),
        "definition/pages/p/visuals/v/visual.json":
            json.dumps({"visual": {"visualType": "columnChart"}}),
        _THEME_DIR + "TableauPalette.json":
            json.dumps({"name": "TableauPalette.json", "dataColors": ["#4E79A7"]}),
    }
    problems = lint_pbir_parts(parts)
    assert any("no RegisteredResources CustomTheme item" in p for p in problems)


# -- unit: card display units (R5) ---------------------------------------------
def _card_parts(units="1D", visual_type="card"):
    """A baseTheme-only report (no theme checks) + one card-family visual whose value object carries
    ``labelDisplayUnits`` = ``units`` (``None`` -> the property is omitted entirely). The value object
    is type-appropriate: ``labels`` for a ``card`` (its display-units channel), ``dataLabels`` for a
    ``multiRowCard`` (which has no display-units channel -- so R5 never applies to it)."""
    value_obj = "labels" if visual_type == "card" else "dataLabels"
    visual = {"visualType": visual_type}
    if units is not None:
        visual["objects"] = {value_obj: [{"properties": {
            "labelDisplayUnits": {"expr": {"Literal": {"Value": units}}}}}]}
    return {
        "definition/report.json": json.dumps(_report_json(ct_name=None)),
        "definition/pages/p/visuals/v/visual.json": json.dumps({"visual": visual}),
    }


def test_card_none_display_units_clean():
    assert lint_pbir_parts(_card_parts(units="1D")) == []
    assert lint_pbir_parts(_card_parts(units="1D", visual_type="multiRowCard")) == []


def test_card_missing_display_units_flagged():
    problems = lint_pbir_parts(_card_parts(units=None))
    assert len(problems) == 1 and "labelDisplayUnits" in problems[0]


def test_card_auto_display_units_flagged():
    # Auto is the enum 0 -- setting it does NOT disable abbreviation, so it is flagged like a miss
    problems = lint_pbir_parts(_card_parts(units="0D"))
    assert len(problems) == 1 and "Auto" in problems[0]


def test_multirowcard_display_units_not_applicable():
    # A ``multiRowCard``'s value object is ``dataLabels``, which has NO ``labelDisplayUnits`` channel
    # (verified against ``formatting describe-object multiRowCard dataLabels``), so display units cannot
    # be pinned there and R5 is inapplicable -- a multiRowCard without them stays clean, never flagged.
    assert lint_pbir_parts(_card_parts(units=None, visual_type="multiRowCard")) == []


def test_non_card_missing_display_units_clean():
    # the guard is scoped to the card family; a non-card visual without display units stays clean
    assert lint_pbir_parts(_card_parts(units=None, visual_type="columnChart")) == []


# -- emitter-clean guard -------------------------------------------------------
def _representative_workbook():
    """A workbook whose emit exercises multiple visual types + the always-on custom theme:
    a colour-legend stacked column, a plain clustered bar, and a line chart."""
    stacked_col = _worksheet(
        "Stacked Cols", "Bar",
        rows="[federated.abc].[sum:Sales:qk]",
        cols="[federated.abc].[none:Category:nk]",
        deps_extra=_INST,
        encodings="<encodings><color column='[federated.abc].[none:Region:nk]' /></encodings>")
    plain_bar = _worksheet(
        "Plain Cols", "Bar",
        rows="[federated.abc].[sum:Sales:qk]",
        cols="[federated.abc].[none:Category:nk]",
        deps_extra=_INST)
    line = _worksheet(
        "Sales Trend", "Line",
        rows="[federated.abc].[sum:Sales:qk]",
        cols="[federated.abc].[mn:Order Date:ok]",
        deps_extra=_INST)
    return _workbook(stacked_col + plain_bar + line)


def test_emitted_pbir_lints_clean():
    parts = emit_pbir(parse_twb(_representative_workbook()))
    assert lint_pbir_parts(parts) == []


def test_emitted_stacked_column_uses_valid_columnchart_type():
    # R4 lock: a colour-legend column must emit the valid stacked spelling "columnChart"
    parts = emit_pbir(parse_twb(_representative_workbook()))
    vtypes = {v["visual"]["visualType"] for v in _visual_parts(parts).values()}
    assert "columnChart" in vtypes
    assert "stackedColumnChart" not in vtypes and "stackedBarChart" not in vtypes
    assert vtypes <= VALID_VISUAL_TYPES


def test_emitted_theme_strings_all_match_and_end_json():
    # R3 lock: customTheme.name == item name == item path == theme file internal name, all *.json
    parts = emit_pbir(parse_twb(_representative_workbook()))
    report = json.loads(parts["definition/report.json"])
    ct_name = report["themeCollection"]["customTheme"]["name"]
    assert ct_name == R._TABLEAU_THEME_FILE and ct_name.lower().endswith(".json")

    item = report["resourcePackages"][0]["items"][0]
    assert item["type"] == "CustomTheme"
    assert item["name"] == ct_name and item["path"] == ct_name

    theme_file = json.loads(parts[_THEME_DIR + ct_name])
    assert theme_file["name"] == ct_name


def test_lint_catches_injected_regression():
    # prove the guard would FAIL (not silently pass) if the emitter regressed to an invalid type
    parts = dict(emit_pbir(parse_twb(_representative_workbook())))
    vkey = next(k for k in parts if k.endswith("visual.json"))
    doc = json.loads(parts[vkey])
    doc["visual"]["visualType"] = "stackedColumnChart"
    parts[vkey] = json.dumps(doc)
    problems = lint_pbir_parts(parts)
    assert any("stackedColumnChart" in p for p in problems)


def test_emitted_card_pins_display_units_and_lints_clean():
    # R5 lock: a rebuilt KPI card emits value display units None ('1D') and lints clean.
    ws = _worksheet("KPI", "Bar", rows="[federated.abc].[sum:Sales:qk]", cols="", deps_extra=_INST)
    parts = emit_pbir(parse_twb(_workbook(ws)))
    assert lint_pbir_parts(parts) == []
    vj = next(iter(_visual_parts(parts).values()))
    assert vj["visual"]["visualType"] == "cardVisual"
    units = vj["visual"]["objects"]["value"][0]["properties"]["labelDisplayUnits"]
    assert units["expr"]["Literal"]["Value"] == "1D"


def test_lint_catches_card_display_units_regression():
    # prove the R5 guard CATCHES a regression that drops the card's display-units pin
    ws = _worksheet("KPI", "Bar", rows="[federated.abc].[sum:Sales:qk]", cols="", deps_extra=_INST)
    parts = dict(emit_pbir(parse_twb(_workbook(ws))))
    vkey = next(k for k in parts if k.endswith("visual.json"))
    doc = json.loads(parts[vkey])
    # The literal still exists, but on an entry that doesn't apply to the actual callout.
    doc["visual"]["objects"]["value"][0].pop("selector")
    parts[vkey] = json.dumps(doc)
    problems = lint_pbir_parts(parts)
    assert any("labelDisplayUnits" in p for p in problems)


# -- R6: nativeQueryRef uniqueness within a visual -----------------------------
def _visual_parts_with_refs(*role_refs):
    """A minimal ``{path: visual.json}`` whose queryState roles carry the given nativeQueryRefs.
    ``role_refs`` is a sequence of ``(role, [nref, ...])`` pairs.

    A MEASURE-kind role (``Y`` on a barChart) gets its projection wrapped in an ``Aggregation``.
    R10 (#142) reports a bare ``Column`` there, and these tests are about R6 nativeQueryRef
    uniqueness -- an incidentally invalid fixture would fail them for an unrelated reason. The
    ``nativeQueryRef`` and ``queryRef`` each projection carries are untouched, so every R6
    assertion below means exactly what it meant before.
    """
    from pbir_lint import MEASURE_ROLES

    state = {}
    for i, (role, nrefs) in enumerate(role_refs):
        projections = []
        for j, n in enumerate(nrefs):
            col = {"Expression": {"SourceRef": {"Entity": "T"}}, "Property": n}
            field = ({"Aggregation": {"Expression": col, "Function": 0}}
                     if role in MEASURE_ROLES.get("barChart", ()) else {"Column": col})
            projections.append({"field": field, "queryRef": f"q{i}_{j}", "nativeQueryRef": n})
        state[role] = {"projections": projections}
    doc = {"visual": {"visualType": "barChart", "query": {"queryState": state}}}
    return {"definition/pages/p/visuals/v/visual.json": json.dumps(doc)}


def test_native_query_refs_unique_is_clean():
    parts = _visual_parts_with_refs(("Category", ["Name"]), ("Y", ["Sales"]))
    assert lint_pbir_parts(parts) == []


def test_native_query_refs_duplicate_across_roles_flagged():
    # Y carries a distinct nref so it adds no R6 problem; it is present only because a barChart
    # REQUIRES it and pbir_lint R9 (#144) reports a visual that omits a required role. The
    # assertion below is unchanged.
    parts = _visual_parts_with_refs(("Category", ["Name"]), ("Series", ["Name"]), ("Y", ["Sales"]))
    problems = lint_pbir_parts(parts)
    assert len(problems) == 1 and "duplicate nativeQueryRef 'Name'" in problems[0]


def test_native_query_refs_duplicate_flagged_once_per_name():
    # three "Name" projections -> exactly one problem for that name (not one per extra occurrence)
    parts = _visual_parts_with_refs(("Category", ["Name", "Name"]), ("Series", ["Name"]))
    problems = lint_pbir_parts(parts)
    assert len([p for p in problems if "'Name'" in p]) == 1


def test_lint_catches_native_query_ref_regression():
    # prove the R6 guard CATCHES a regression: force two projections back to the same native name.
    parts = dict(emit_pbir(parse_twb(_representative_workbook())))
    vkey = next(k for k in parts if k.endswith("visual.json")
                and "queryState" in _as_text_or_empty(parts[k]))
    doc = json.loads(parts[vkey])
    projs = [p for role in doc["visual"]["query"]["queryState"].values()
             for p in role.get("projections", [])]
    assert len(projs) >= 2
    projs[0]["nativeQueryRef"] = projs[1]["nativeQueryRef"] = "Collide"
    parts[vkey] = json.dumps(doc)
    problems = lint_pbir_parts(parts)
    assert any("duplicate nativeQueryRef 'Collide'" in p for p in problems)


def _as_text_or_empty(value):
    if isinstance(value, (bytes, bytearray)):
        try:
            return value.decode("utf-8-sig")
        except Exception:
            return ""
    return value or ""

# =================================================================================================
# Visual -> model binding references. reference_gate proves this invariant for the DAX the second
# compiler writes; these lock it for the PBIR side, where the same defect is WORSE -- a visual bound
# to a column the model does not contain neither errors nor fails validation, it just renders EMPTY.
# =================================================================================================
import reference_gate as _reference_gate


_BIND_TMDL = {
    "definition/tables/Orders.tmdl": "table Orders\n\tcolumn Sales\n\tcolumn Region\n",
    "definition/tables/_Measures.tmdl":
        "table _Measures\n\tmeasure 'Total Sales' = SUM('Orders'[Sales])\n",
}


def _bind_surface():
    return _reference_gate.build_model_surface(tmdl_parts=_BIND_TMDL)


def _visual_with(entity, prop, kind="Column"):
    field = {kind: {"Expression": {"SourceRef": {"Entity": entity}}, "Property": prop}}
    # The Y role holds a KNOWN-GOOD reference (Orders[Region] exists in _BIND_TMDL) so this fixture
    # is structurally valid PBIR: a clusteredColumnChart requires Category AND Y, and pbir_lint R9
    # (#144) rightly reports a visual missing one. The added projection resolves cleanly, so every
    # binding assertion below is unchanged -- only the incidental role-incompleteness is fixed.
    #
    # WRAPPED IN AN AGGREGATION for the same reason, one rule later: Y is a MEASURE-kind role and
    # R10 (#142) reports a bare Column there. The binding it names is identical -- the Aggregation's
    # inner expression is still Orders[Region] -- so what these tests assert about model-binding
    # resolution is untouched; only the incidental role-KIND invalidity is fixed.
    ok = {"Aggregation": {
        "Expression": {"Column": {"Expression": {"SourceRef": {"Entity": "Orders"}},
                                  "Property": "Region"}},
        "Function": 0}}
    doc = {"visual": {"visualType": "clusteredColumnChart",
                      "query": {"queryState": {
                          "Category": {"projections": [{"field": field}]},
                          "Y": {"projections": [{"field": ok}]}}}}}
    return {"pages/p/visuals/v/visual.json": json.dumps(doc)}


def test_visual_binding_to_a_real_column_lints_clean():
    assert lint_visual_model_bindings(_visual_with("Orders", "Sales"), _bind_surface()) == []


def test_visual_binding_to_a_missing_column_is_caught():
    # The defect this exists for: Power BI renders an EMPTY visual and `validate` reports 0 errors,
    # because a reference to a missing column is structurally well-formed JSON.
    problems = lint_visual_model_bindings(_visual_with("Orders", "CreatedDate"), _bind_surface())
    assert len(problems) == 1
    assert "PBIR_VISUAL_REF_MISSING" in problems[0]
    assert "CreatedDate" in problems[0] and "Orders" in problems[0]


def test_visual_binding_to_a_missing_table_is_caught():
    problems = lint_visual_model_bindings(_visual_with("NoSuchTable", "Sales"), _bind_surface())
    assert len(problems) == 1
    assert "PBIR_VISUAL_REF_TABLE_MISSING" in problems[0]


def test_a_measure_resolves_model_globally_not_per_table():
    # A measure is model-global in DAX, so a reference qualified by some other table still resolves.
    # Checking only the named table would flag a reference that works perfectly.
    parts = _visual_with("Orders", "Total Sales", kind="Measure")
    assert lint_visual_model_bindings(parts, _bind_surface()) == []


def test_binding_check_is_a_no_op_without_a_surface():
    # Callers with no model in scope must be completely unaffected.
    assert lint_visual_model_bindings(_visual_with("Nope", "Nope"), None) == []
    assert lint_pbir_parts(_visual_with("Nope", "Nope")) == []


# -- R8: a SelectRef must name a projection the same visual declares -----------------------------
def _selectref_visual(projections, objects):
    return {"definition/pages/p/visuals/v/visual.json": json.dumps(
        {"visual": {"visualType": "clusteredColumnChart",
                    "query": {"queryState": {"Y": {"projections": projections}}},
                    "objects": objects}})}


def test_a_selectref_with_no_matching_projection_is_flagged():
    # Found the hard way: a projection appended to a query state the emit path later rebuilt left
    # half a workbook's visuals pointing at a projection that did not exist, and every gate was
    # silent -- lint_visual_model_bindings proves MODEL refs, and a visual calc is not in the model.
    parts = _selectref_visual(
        [{"queryRef": "Sum(Orders.Sales)"}],
        {"dataPoint": [{"properties": {"fill": {"solid": {"color": {
            "expr": {"SelectRef": {"ExpressionName": "colourRule"}}}}}}}]})
    problems = [p for p in lint_pbir_parts(parts) if "SelectRef" in p]
    assert len(problems) == 1
    assert "'colourRule'" in problems[0]
    assert "renders with its defaults" in problems[0]


def test_a_selectref_that_matches_a_projection_is_clean():
    parts = _selectref_visual(
        [{"queryRef": "Sum(Orders.Sales)"},
         {"queryRef": "colourRule", "hidden": True,
          "field": {"NativeVisualCalculation": {"Language": "dax", "Expression": "1"}}}],
        {"dataPoint": [{"properties": {"fill": {"solid": {"color": {
            "expr": {"SelectRef": {"ExpressionName": "colourRule"}}}}}}}]})
    assert [p for p in lint_pbir_parts(parts) if "SelectRef" in p] == []


def test_a_visual_with_no_selectref_is_untouched():
    parts = _selectref_visual([{"queryRef": "Sum(Orders.Sales)"}], {})
    assert [p for p in lint_pbir_parts(parts) if "SelectRef" in p] == []


def test_the_emitted_corpus_shape_stays_clean():
    # the engine's own quick-table-calc path uses SelectRef legitimately; it must not trip this
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    parts = emit_pbir(parse_twb(_workbook(ws)))
    assert [p for p in lint_pbir_parts(parts) if "SelectRef" in p] == []