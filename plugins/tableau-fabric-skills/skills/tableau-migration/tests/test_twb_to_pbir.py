"""Tableau ``.twb`` viz-grammar -> PBIR wireframe tests (offline, inline XML fixtures).

Every fixture is a structurally faithful (but trimmed) Tableau workbook string; no files are
touched and no network is used. The asserts validate (a) the normalized IR a worksheet/
dashboard parses into, (b) the emitted PBIR JSON structure + field bindings per supported
visual, and (c) that unsupported marks/derivations/filters degrade to ``warnings`` instead of
producing a wrong visual.
"""
import json
import os
import xml.etree.ElementTree as ET

import pytest

import geometry_audit

from twb_to_pbir import (
    _row_count_column_target,
    _resolve_measure_values,
    _resolve_slicer_visual_overlaps,
    _visual_json,
    MEASURES_TABLE,    PAGE_HEIGHT,
    PAGE_WIDTH,
    SCHEMA_VISUAL,
    SCHEMA_VISUAL_FP,
    SCHEMA_VISUAL_SM,
    _DATE_EXACT_DERIVATIONS,
    _INTEGER_DATE_PART_COLUMNS,
    _SORT_TOOLTIP_VTYPES,
    _Z_BACKDROP,
    _Z_CAPTION,
    _Z_CONTENT,
    _Z_OVERLAY,
    _Z_SLICER,
    _apply_grow_to_fit,
    _apply_formula_table_calc_chain,
    _apply_override,
    _automatic_canvas_dims,
    _bind_sort_field,
    _candidate_plan,
    _card_latent_candidates,
    _dedupe_native_query_refs,
    _deoverlap_captions,
    _drop_resolved_flag_warnings,
    _expr_entity,
    _field_expression,
    _flag_filter_container,
    _demote_occluding_overlays,
    _slicer_preselection_object,
    _color_card_instances,
    _row_header_sort,
    VT_SCATTER,
    VT_TABLE,
    VT_MATRIX,
    VT_BAR,
    _Z_BACKDROP,
    _Z_CONTENT,
    _Z_OVERLAY,
    _image_item_name,
    _image_visual,
    _norm_param_key,
    _position,
    _reconcile_caption_fallback,
    _resolve_parameter_controls,
    _resolve_resource_bytes,
    _resolve_visual_flags,
    _resource_basename,
    _role_projections,
    _scrub_sentinels,
    _semantic_string_literal,
    _tableau_filter_mode_to_pbi,
    _tableau_param_control_mode_to_pbi,
    _text_object_textbox_visual,
    _view_only_field_chain_index,
    _visual_json,
    _zone_background_fill2,
    _zone_run_font,
    build_field_parameter_page,
    emit_pbir,
    field_parameter_slicer,
    field_parameter_table_visual,
    migrate_twb_to_pbir,
    parse_twb,
    report_json_part,
    report_json_part_fp,
)

# -- shared datasource (the workbook embeds the full relation + metadata tree) --
_DATASOURCE = """
  <datasources>
    <datasource caption='Superstore' inline='true' name='federated.abc' version='18.1'>
      <connection class='federated'>
        <relation name='Orders' table='[dbo].[Orders]' type='table' />
        <metadata-records>
          <metadata-record class='column'>
            <remote-name>Category</remote-name><local-name>[Category]</local-name>
            <parent-name>[Orders]</parent-name><local-type>string</local-type>
          </metadata-record>
          <metadata-record class='column'>
            <remote-name>Region</remote-name><local-name>[Region]</local-name>
            <parent-name>[Orders]</parent-name><local-type>string</local-type>
          </metadata-record>
          <metadata-record class='column'>
            <remote-name>Sales Amount</remote-name><local-name>[Sales]</local-name>
            <parent-name>[Orders]</parent-name><local-type>real</local-type>
          </metadata-record>
          <metadata-record class='column'>
            <remote-name>Profit</remote-name><local-name>[Profit]</local-name>
            <parent-name>[Orders]</parent-name><local-type>real</local-type>
          </metadata-record>
          <metadata-record class='column'>
            <remote-name>Order Date</remote-name><local-name>[Order Date]</local-name>
            <parent-name>[Orders]</parent-name><local-type>datetime</local-type>
          </metadata-record>
          <metadata-record class='column'>
            <remote-name>State</remote-name><local-name>[State]</local-name>
            <parent-name>[Orders]</parent-name><local-type>string</local-type>
          </metadata-record>
        </metadata-records>
      </connection>
    </datasource>
  </datasources>"""

# column declarations reused inside worksheet datasource-dependencies
_DEPS_COLUMNS = """
            <column caption='Category' datatype='string' name='[Category]' role='dimension' type='nominal' />
            <column caption='Region' datatype='string' name='[Region]' role='dimension' type='nominal' />
            <column caption='Sales' datatype='real' name='[Sales]' role='measure' type='quantitative' />
            <column caption='Profit' datatype='real' name='[Profit]' role='measure' type='quantitative' />
            <column caption='Order Date' datatype='datetime' name='[Order Date]' role='dimension' type='ordinal' />
            <column caption='State' datatype='string' name='[State]' role='dimension' semantic-role='[State].[Name]' type='nominal' />"""


def _workbook(worksheets, dashboards=""):
    return (
        "<?xml version='1.0' encoding='utf-8' ?>\n<workbook>"
        + _DATASOURCE
        + "<worksheets>" + worksheets + "</worksheets>"
        + ("<dashboards>" + dashboards + "</dashboards>" if dashboards else "")
        + "</workbook>"
    )


def _worksheet(name, mark, rows, cols, deps_extra="", encodings="", filters="", title="", style="", pane_extra=""):
    title_xml = (f"<layout-options><title><formatted-text>{title}</formatted-text>"
                 f"</title></layout-options>") if title else ""
    return f"""
    <worksheet name='{name}'>
      {title_xml}<table>
        <view>
          <datasources>
            <datasource caption='Superstore' name='federated.abc' />
          </datasources>
          <datasource-dependencies datasource='federated.abc'>{_DEPS_COLUMNS}{deps_extra}
          </datasource-dependencies>
          {filters}
        </view>
        {style}<panes><pane><mark class='{mark}' />{encodings}{pane_extra}</pane></panes>
        <rows>{rows}</rows>
        <cols>{cols}</cols>
      </table>
    </worksheet>"""


# common column-instances
_CI_CAT = "<column-instance column='[Category]' derivation='None' name='[none:Category:nk]' pivot='key' type='nominal' />"
_CI_REGION = "<column-instance column='[Region]' derivation='None' name='[none:Region:nk]' pivot='key' type='nominal' />"
_CI_SUM_SALES = "<column-instance column='[Sales]' derivation='Sum' name='[sum:Sales:qk]' pivot='key' type='quantitative' />"
_CI_SUM_PROFIT = "<column-instance column='[Profit]' derivation='Sum' name='[sum:Profit:qk]' pivot='key' type='quantitative' />"
# AVG of the SAME field as _CI_SUM_SALES. A sum and an average of one column differ by roughly the
# row count, so the pair is on two magnitude scales BY CONSTRUCTION -- which is the shape that makes
# a same-family dual axis a genuine two-axis combo rather than an overlapping-bar overlay.
_CI_AVG_SALES = "<column-instance column='[Sales]' derivation='Avg' name='[avg:Sales:qk]' pivot='key' type='quantitative' />"
_CI_MONTH_DATE = "<column-instance column='[Order Date]' derivation='Month' name='[mn:Order Date:ok]' pivot='key' type='ordinal' />"
_CI_STATE = "<column-instance column='[State]' derivation='None' name='[none:State:nk]' pivot='key' type='nominal' />"
_INST = _CI_CAT + _CI_REGION + _CI_SUM_SALES + _CI_SUM_PROFIT + _CI_MONTH_DATE + _CI_STATE
_INST_AVG = _INST + _CI_AVG_SALES


def _visual_parts(parts):
    return {k: json.loads(v) for k, v in parts.items() if k.endswith("visual.json")}


def _query_state(visual_json):
    return visual_json["visual"]["query"]["queryState"]


# -- IR: clustered column ------------------------------------------------------
def test_bar_mark_dim_on_cols_is_column_chart_with_exact_bindings():
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "column"
    cat = w["cols"][0]
    val = w["rows"][0]
    # entity == relation name, property == clean_col(remote source name)
    assert (cat["entity"], cat["property"], cat["binding"]) == ("Orders", "Category", "column")
    assert (val["entity"], val["property"], val["binding"]) == ("Orders", "Sales_Amount", "aggregation")
    assert val["aggregation"] == "Sum"
    assert ir["warnings"] == []


def test_renamed_caption_still_binds_to_remote_source_column():
    # caption "Sales" but the remote source column is "Sales Amount" -> clean_col -> Sales_Amount
    ws = _worksheet("S", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["rows"][0]["property"] == "Sales_Amount"


# -- IR: horizontal bar --------------------------------------------------------
def test_bar_mark_dim_on_rows_is_bar_chart():
    ws = _worksheet("Profit by Region", "Bar",
                    rows="[federated.abc].[none:Region:nk]",
                    cols="[federated.abc].[sum:Profit:qk]",
                    deps_extra=_INST)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["visual_type"] == "bar"


# -- IR + emit: line -----------------------------------------------------------
def test_line_chart_date_part_is_category_with_grain_warning():
    ws = _worksheet("Sales Trend", "Line",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[mn:Order Date:ok]",
                    deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "line"
    assert w["cols"][0]["kind"] == "category"
    assert w["cols"][0]["property"] == "Order_Date"
    assert any("date part" in x["reason"].lower() for x in ir["warnings"])

    parts = emit_pbir(ir)
    vis = list(_visual_parts(parts).values())
    state = _query_state(vis[0])
    assert vis[0]["visual"]["visualType"] == "lineChart"
    assert "Category" in state and "Y" in state


def test_line_chart_truncated_date_stays_on_x_axis_region_to_series():
    # Sheet-2 shape: a continuous truncated date on Columns (the x-axis) and a discrete
    # dimension paning the lines on Rows alongside the measures. The date must stay on the
    # x-axis; the paning dimension becomes the legend/Series -- it must never replace the date
    # on the category axis. Tableau serialises the month truncation as 'Month-Trunc'.
    tmonth = ("<column-instance column='[Order Date]' derivation='Month-Trunc' "
              "name='[tmn:Order Date:qk]' pivot='key' type='quantitative' />")
    ws = _worksheet("Trend by Region", "Line",
                    rows="([federated.abc].[none:Region:nk] * "
                         "([federated.abc].[sum:Sales:qk] + [federated.abc].[sum:Profit:qk]))",
                    cols="[federated.abc].[tmn:Order Date:qk]",
                    deps_extra=_INST + tmonth)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "line"
    # the truncated date resolved (was previously dropped as an "unsupported derivation")
    assert any("grain not applied" in x["reason"].lower() for x in ir["warnings"])
    state = _query_state(list(_visual_parts(emit_pbir(ir)).values())[0])
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "Order_Date"
    assert {p["field"]["Aggregation"]["Expression"]["Column"]["Property"]
            for p in state["Y"]["projections"]} == {"Sales_Amount", "Profit"}
    # the Rows paning dimension lands on Small multiples (Tableau trellis), not the x-axis.
    # The PBIR role is "Rows" (displayName "Small multiples"); this test asserted the invented
    # name "SmallMultiple", which the installed capabilities reject as PBIR_ROLE_UNKNOWN -- so the
    # paning dimension was lost on every trellis we emitted (issue #100).
    assert state["Rows"]["projections"][0]["field"]["Column"]["Property"] == "Region"
    assert "Series" not in state


def test_small_multiples_visual_uses_newer_schema_others_stay_1_0_0():
    # A visual that binds the small-multiples role ("Rows") must be stamped at the newer
    # visualContainer schema -- Power BI Desktop silently DROPS the small-multiples role on the
    # legacy 1.0.0 stamp (the chart collapses to a single aggregated panel). The bump is gated to
    # ONLY trellis visuals so the verified non-trellis gates keep their proven 1.0.0 stamp.
    tmonth = ("<column-instance column='[Order Date]' derivation='Month-Trunc' "
              "name='[tmn:Order Date:qk]' pivot='key' type='quantitative' />")
    trellis = _worksheet("Trend by Region", "Line",
                         rows="([federated.abc].[none:Region:nk] * "
                              "[federated.abc].[sum:Sales:qk])",
                         cols="[federated.abc].[tmn:Order Date:qk]",
                         deps_extra=_INST + tmonth)
    vis = list(_visual_parts(emit_pbir(parse_twb(_workbook(trellis)))).values())[0]
    assert "Rows" in vis["visual"]["query"]["queryState"]
    assert vis["$schema"] == SCHEMA_VISUAL_SM
    # the data-plane formatting card that actually lays the panes out (without it the role binds
    # but no trellis renders). The object is "smallMultiplesLayout" and its properties are
    # layoutType / rowCount / columnCount -- confirmed against the installed capabilities. The
    # previously asserted "smallMultiple" card with layoutMode / maxItemsPerRow / showEmptyItems
    # is rejected wholesale as PBIR_FORMATTING_OBJECT_UNKNOWN.
    sm = vis["visual"]["objects"]["smallMultiplesLayout"][0]["properties"]
    assert sm["layoutType"]["expr"]["Literal"]["Value"] == "'auto'"

    # a plain bar (no paning dimension -> no SmallMultiple role) keeps the proven 1.0.0 stamp
    plain = _worksheet("Sales by Region", "Bar",
                       rows="[federated.abc].[sum:Sales:qk]",
                       cols="[federated.abc].[none:Region:nk]",
                       deps_extra=_INST)
    bar = list(_visual_parts(emit_pbir(parse_twb(_workbook(plain)))).values())[0]
    assert "SmallMultiple" not in bar["visual"]["query"]["queryState"]
    assert bar["$schema"] == SCHEMA_VISUAL
    assert "smallMultiple" not in bar["visual"].get("objects", {})


# -- IR: Automatic mark + continuous date -> line (Tableau's default chart type) ----
# An Automatic mark over a CONTINUOUS (green) date axis is Tableau's default LINE chart; a discrete
# date PART (blue) stays bars, and an explicit bar mark always stays bars. Only the chart TYPE
# changes -- the field bindings are identical to a line over the same shelves.
def test_automatic_mark_with_continuous_date_axis_is_a_line_not_column():
    tmonth = ("<column-instance column='[Order Date]' derivation='Month-Trunc' "
              "name='[tmn:Order Date:qk]' pivot='key' type='quantitative' />")
    ws = _worksheet("Sales Trend", "Automatic",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[tmn:Order Date:qk]",
                    deps_extra=_INST + tmonth)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "line"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "lineChart"
    state = _query_state(vis)
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "Order_Date"
    assert (state["Y"]["projections"][0]["field"]["Aggregation"]["Expression"]
            ["Column"]["Property"]) == "Sales_Amount"


def test_automatic_mark_with_discrete_date_part_is_a_line():
    # CORRECTED at 2.351.0 (#184). This test previously asserted `column`, on the premise that "a
    # discrete date PART is Tableau's default BARS, not a line". That premise is contradicted by
    # Tableau's own product documentation, which gates the Automatic mark on DATE-NESS and not on
    # continuity -- *Change the Type of Marks in the View*, stated twice:
    #     "The Line mark type is selected when there is A DATE FIELD and a measure as the inner
    #      fields on the Rows and Columns shelves."
    #     "[Bar] ... IF THE DIMENSION IS A DATE DIMENSION, THE LINE MARK IS USED INSTEAD."
    # The old behaviour emitted a columnChart; with a colour dimension also present that is Power
    # BI's STACKED column, so the rebuild SUMMED the series rather than merely picking the wrong
    # glyph. An EXPLICIT `bar` mark still stays a column -- see the test below.
    ws = _worksheet("Sales by Month", "Automatic",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[mn:Order Date:ok]",
                    deps_extra=_INST)
    assert parse_twb(_workbook(ws))["worksheets"][0]["visual_type"] == "line"


def test_explicit_bar_mark_with_discrete_date_part_stays_column():
    """The carve-out that keeps the correction narrow (#184).

    Tableau stacks bars by default, so an EXPLICIT ``bar`` mark over a date really is a column
    chart and that rebuild is faithful. Only the *automatic* mark was ever wrong. Without this the
    correction above would silently turn every authored bar-over-date into a line.
    """
    ws = _worksheet("Sales by Month", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[mn:Order Date:ok]",
                    deps_extra=_INST)
    assert parse_twb(_workbook(ws))["worksheets"][0]["visual_type"] == "column"


def test_explicit_bar_mark_with_continuous_date_stays_column():
    # the continuous-date -> line default applies ONLY to the Automatic mark; an explicit Bar mark
    # means the author chose bars, so it stays a column chart even over a continuous date.
    tmonth = ("<column-instance column='[Order Date]' derivation='Month-Trunc' "
              "name='[tmn:Order Date:qk]' pivot='key' type='quantitative' />")
    ws = _worksheet("Bars over time", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[tmn:Order Date:qk]",
                    deps_extra=_INST + tmonth)
    assert parse_twb(_workbook(ws))["worksheets"][0]["visual_type"] == "column"


# -- IR + emit: dual-axis combo ------------------------------------------------
def _combo_worksheet(name, rows, cols, panes, deps_extra="", style=""):
    # like _worksheet but with an explicit multi-pane <panes> block (dual axis) and, optionally,
    # the worksheet <style> block that carries Tableau's dual-axis marker (fold='true')
    return f"""
    <worksheet name='{name}'>
      <table>
        <view>
          <datasources>
            <datasource caption='Superstore' name='federated.abc' />
          </datasources>
          <datasource-dependencies datasource='federated.abc'>{_DEPS_COLUMNS}{deps_extra}
          </datasource-dependencies>
        </view>
        {style}
        {panes}
        <rows>{rows}</rows>
        <cols>{cols}</cols>
      </table>
    </worksheet>"""


def test_dual_axis_bar_plus_line_is_combo_chart_y_and_y2():
    # Tableau dual axis: two measures on Rows -- one drawn as Bar (primary), the other as Line
    # (secondary, y-index=1). Each axis pane names its measure via y-axis-name. Faithful target is
    # a combo: the bar measure on Y, the line measure on Y2, the date on the shared Category axis.
    panes = (
        "<panes>"
        "<pane><mark class='Bar' /></pane>"
        "<pane id='1' y-axis-name='[federated.abc].[sum:Sales:qk]'>"
        "<mark class='Bar' /></pane>"
        "<pane id='2' y-index='1' y-axis-name='[federated.abc].[sum:Profit:qk]'>"
        "<mark class='Line' /></pane>"
        "</panes>")
    ws = _combo_worksheet(
        "Sales and Profit Trend",
        rows="([federated.abc].[sum:Sales:qk] + [federated.abc].[sum:Profit:qk])",
        cols="[federated.abc].[mn:Order Date:ok]",
        panes=panes, deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "combo"

    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "lineClusteredColumnComboChart"
    state = _query_state(vis)
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "Order_Date"
    assert {p["field"]["Aggregation"]["Expression"]["Column"]["Property"]
            for p in state["Y"]["projections"]} == {"Sales_Amount"}
    assert {p["field"]["Aggregation"]["Expression"]["Column"]["Property"]
            for p in state["Y2"]["projections"]} == {"Profit"}


def test_two_measures_same_mark_stay_clustered_not_combo():
    # Two Bar measures on a DUAL AXIS is a combo, because the whole point of the source's second
    # axis is its own SCALE. This test previously asserted a plain clustered chart (both measures in
    # Y). That was DISPROVEN BY RENDER: on a `SUM(Sales)` + `AVG(Sales)` sheet the average is ~1/40th
    # of the sum, so on one shared axis it drew as an invisible sliver where Tableau shows it at a
    # third of the plot height. An invisible series is the same failure as an error tile, so the
    # secondary-axis measure goes to Y2 and keeps its scale -- trading one mark type (Power BI draws
    # a Y2 series as a line) for both series actually being visible.
    #
    # The fixture carries the FOLD marker rather than an index, because that is how the real sheet it
    # was derived from (0085 "Small Bar (2)") spells it. Checked across every available workbook:
    # every DIFFERENT-measure dual axis carries a fold and no index, and the single real sheet that
    # pairs an index with 2+ distinct axis names is a side-by-side TRELLIS, not a dual axis. The
    # earlier index-only spelling here was therefore a shape Tableau does not emit for this case, and
    # relying on it is what let a trellis whose first column is internally dual collapse into one
    # combo chart.
    #
    # THE MEASURE PAIR IS SUM(Sales) + AVG(Sales), matching the real sheet named above. It used to be
    # SUM(Sales) + SUM(Profit), which is a DIFFERENT shape from the one this test's own comment cites
    # as its evidence: two aggregations of ONE field are two scales by construction, whereas two
    # different fields are the overlapping-bar ("lipstick") idiom and must stay a clustered chart
    # (see test_dual_axis_over_different_fields_is_an_overlay_not_a_combo). Verified at the artifact
    # rather than the fixture -- 0085 "Small Bar (2)" and 0062 "Solution" (a Pareto) both still parse
    # to `combo`, so the render-verified behaviour this test protects is unchanged.
    style = (
        "<style><style-rule element='axis'>"
        "<encoding attr='space' class='0' field='[federated.abc].[avg:Sales:qk]' "
        "field-type='quantitative' fold='true' scope='rows' synchronized='true' type='space' />"
        "</style-rule></style>")
    panes = (
        "<panes>"
        "<pane><mark class='Bar' /></pane>"
        "<pane id='1' y-axis-name='[federated.abc].[sum:Sales:qk]'>"
        "<mark class='Bar' /></pane>"
        "<pane id='2' y-axis-name='[federated.abc].[avg:Sales:qk]'>"
        "<mark class='Bar' /></pane>"
        "</panes>")
    ws = _combo_worksheet(
        "Both Bars",
        rows="([federated.abc].[sum:Sales:qk] + [federated.abc].[avg:Sales:qk])",
        cols="[federated.abc].[mn:Order Date:ok]",
        panes=panes, deps_extra=_INST_AVG, style=style)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["visual_type"] == "combo"
    # shelf order decides which axis is secondary: Tableau writes the primary first. Both captions
    # are "Sales" here (one field, two aggregations), so assert on the INSTANCE token.
    assert [f["instance"] for f in w["combo_split"]["Y"]] == ["sum:Sales:qk"]
    assert [f["instance"] for f in w["combo_split"]["Y2"]] == ["avg:Sales:qk"]


def test_a_trellis_whose_column_is_internally_dual_still_splits():
    # REGRESSION ON THE REGRESSION. 2.105.0 fixed the FOLD spelling but left the INDEX spelling
    # ungated, so this shape still collapsed: a five-measure trellis whose FIRST column is itself
    # drawn on two axes. One `x-index='1'` pane was enough to rebuild the whole block as ONE combo
    # chart spanning the dashboard. Measured on "Engagements by Dimension" (the Staff Capacity
    # dashboard of the Salesforce Nonprofit workbook), whose Tableau render is four side-by-side
    # charts -- the same failure the previous fix was supposed to have ended.
    #
    # Tableau writes "another axis in the same rectangle" TWO ways and BOTH occur inside a trellis,
    # so neither can mean "dual axis" on its own. The rule counts RECTANGLES: an axis overlaid on
    # another -- folded OR indexed -- does not occupy one of its own. Here that is
    # 3 distinct names - 1 indexed = 2 rectangles -> a trellis.
    panes = (
        "<panes>"
        "<pane><mark class='Bar' /></pane>"
        "<pane id='1' x-axis-name='[federated.abc].[sum:Sales:qk]'>"
        "<mark class='Bar' /></pane>"
        # the first column's SECOND axis: same measure, overlaid via the index
        "<pane id='2' x-index='1' x-axis-name='[federated.abc].[sum:Sales:qk]'>"
        "<mark class='Bar' /></pane>"
        "<pane id='3' x-axis-name='[federated.abc].[sum:Profit:qk]'>"
        "<mark class='Bar' /></pane>"
        "</panes>")
    ws = _combo_worksheet(
        "Trellis With A Dual Column",
        rows="[federated.abc].[none:Category:nk]",
        cols="([federated.abc].[sum:Sales:qk] + [federated.abc].[sum:Profit:qk])",
        panes=panes, deps_extra=_INST)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["combo_split"] is None
    assert w["visual_type"] != "combo"


def test_two_axes_over_the_same_measure_are_still_one_dual_axis():
    # The other side of the same rule, so the fix above cannot be satisfied by simply never
    # detecting a dual axis: two axes over the SAME measure (a lollipop's stick + head, a line and
    # its area fill) are one rectangle and stay a dual axis. 1 distinct name - 1 indexed = 0.
    panes = (
        "<panes>"
        "<pane><mark class='Bar' /></pane>"
        "<pane id='1' y-axis-name='[federated.abc].[sum:Sales:qk]'>"
        "<mark class='Bar' /></pane>"
        "<pane id='2' y-index='1' y-axis-name='[federated.abc].[sum:Sales:qk]'>"
        "<mark class='Line' /></pane>"
        "</panes>")
    ws = _combo_worksheet(
        "Same Measure Dual Axis",
        rows="([federated.abc].[sum:Sales:qk] + [federated.abc].[sum:Sales:qk])",
        cols="[federated.abc].[mn:Order Date:ok]",
        panes=panes, deps_extra=_INST)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["dual_axis"] is True


def test_side_by_side_measure_trellis_is_not_a_dual_axis():
    # REGRESSION (shipped in 2.103.0, caught on the "Intake Details" sheet of the Salesforce
    # Nonprofit workbook). Distinct *-axis-name values across panes were read as "a second measure
    # axis". They are ALSO exactly how Tableau spells a SIDE-BY-SIDE measure trellis, and the two
    # are otherwise byte-identical: a leading blank pane, one named pane per measure, no index on
    # any of them. The engine rebuilt a 5-measure trellis as ONE combo chart spanning the whole
    # dashboard where Tableau (and our own 2.102.0 output) draws five separate bar charts.
    #
    # The separator is the worksheet <style> axis rule: Tableau writes NO "dual-axis" attribute
    # anywhere in a .twb (verified across the whole corpus), only fold='true' on the secondary
    # axis's <encoding attr='space'>. No fold => the axes keep their own rectangles => trellis.
    panes = (
        "<panes>"
        "<pane><mark class='Automatic' /></pane>"
        "<pane id='1' x-axis-name='[federated.abc].[sum:Sales:qk]'>"
        "<mark class='Automatic' /></pane>"
        "<pane id='2' x-axis-name='[federated.abc].[sum:Profit:qk]'>"
        "<mark class='Automatic' /></pane>"
        "</panes>")
    ws = _combo_worksheet(
        "Trellis No Fold",
        rows="[federated.abc].[none:Category:nk]",
        cols="([federated.abc].[sum:Sales:qk] + [federated.abc].[sum:Profit:qk])",
        panes=panes, deps_extra=_INST)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["combo_split"] is None
    assert w["visual_type"] != "combo"


def test_folded_axis_is_the_dual_axis_marker_when_no_index_is_written():
    # The positive half of the same rule, and the reason 2.99.0's SUM+AVG finding still stands: two
    # DIFFERENT measures with no index ARE a dual axis when the secondary axis is folded onto the
    # primary's rectangle. Shape taken from a real workbook (0085 'Small Bar (2)'):
    #   <style-rule element='axis'>
    #     <encoding attr='space' field='[...avg:Sales...]' fold='true' scope='rows'
    #               synchronized='true' type='space' />
    #
    # The fixture now uses that sheet's actual measure pair (SUM + AVG of ONE field). It previously
    # wrote sum:Sales + sum:Profit, contradicting the `avg:Sales` in this very comment -- and two
    # different fields is the overlapping-bar shape, which is deliberately NOT a combo.
    style = (
        "<style><style-rule element='axis'>"
        "<encoding attr='space' class='0' field='[federated.abc].[avg:Sales:qk]' "
        "field-type='quantitative' fold='true' scope='rows' synchronized='true' type='space' />"
        "</style-rule></style>")
    panes = (
        "<panes>"
        "<pane><mark class='Bar' /></pane>"
        "<pane id='1' y-axis-name='[federated.abc].[sum:Sales:qk]'>"
        "<mark class='Bar' /></pane>"
        "<pane id='2' y-axis-name='[federated.abc].[avg:Sales:qk]'>"
        "<mark class='Bar' /></pane>"
        "</panes>")
    ws = _combo_worksheet(
        "Folded Dual Axis",
        rows="([federated.abc].[sum:Sales:qk] + [federated.abc].[avg:Sales:qk])",
        cols="[federated.abc].[mn:Order Date:ok]",
        panes=panes, deps_extra=_INST_AVG, style=style)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["visual_type"] == "combo"
    assert [f["instance"] for f in w["combo_split"]["Y"]] == ["sum:Sales:qk"]
    assert [f["instance"] for f in w["combo_split"]["Y2"]] == ["avg:Sales:qk"]


def test_two_measures_same_mark_WITHOUT_a_dual_axis_stay_clustered():
    # The guard against FALSE combos still holds: with no second measure axis in the source there is
    # no second scale to preserve, so two same-mark measures keep the ordinary clustered chart with
    # both in Y. Only the dual-axis spelling promotes one of them to Y2.
    panes = ("<panes><pane><mark class='Bar' /></pane></panes>")
    ws = _combo_worksheet(
        "Both Bars Flat",
        rows="([federated.abc].[sum:Sales:qk] + [federated.abc].[sum:Profit:qk])",
        cols="[federated.abc].[mn:Order Date:ok]",
        panes=panes, deps_extra=_INST)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["visual_type"] == "column"
    assert not w.get("combo_split")
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["visual_type"] == "column"
    assert w["combo_split"] is None


# -- IR + emit: dual-axis lollipop (Bar stick + Circle head, same measure) -----
def _lollipop_panes(head_mark="Circle", color="#00bceb"):
    # a dual-axis worksheet with a head pane (Circle/Shape/Point) and a Bar stick pane, both drawing
    # the SAME measure; the head pane carries the constant mark colour the sticks/dots inherit.
    color_style = (f"<style><style-rule element='mark'>"
                   f"<format attr='mark-color' value='{color}' /></style-rule></style>") if color else ""
    return (
        "<panes>"
        "<pane><mark class='Automatic' /></pane>"
        f"<pane id='1' y-axis-name='[federated.abc].[sum:Sales:qk]'><mark class='{head_mark}' />"
        f"{color_style}</pane>"
        "<pane id='2' y-index='1' y-axis-name='[federated.abc].[sum:Sales:qk]'>"
        "<mark class='Bar' /></pane>"
        "</panes>")


def test_dual_axis_lollipop_same_measure_is_combo_with_marker_line_and_thin_columns():
    # Tableau lollipop: the SAME measure plotted twice on a dual axis -- a Circle head pane + a Bar
    # stick pane -- against a shared date. Power BI has no native lollipop, so the faithful build is a
    # lineClusteredColumnComboChart with that one measure on BOTH Y and Y2: thin columns (the sticks)
    # via categoryAxis.innerPadding + a marker-only hidden line (the dots) via lineStyles, one shared
    # scale, legend off. The stick/dot colour is the worksheet's own constant mark colour.
    ws = _combo_worksheet(
        "Lolipop",
        rows="([federated.abc].[sum:Sales:qk] + [federated.abc].[sum:Sales:qk])",
        cols="[federated.abc].[mn:Order Date:ok]",
        panes=_lollipop_panes(), deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "combo"
    assert w["lollipop"] is True
    assert w["lollipop_color"] == "#00bceb"
    # both wells bind the SAME measure (Y == Y2)
    assert [f["property"] for f in w["combo_split"]["Y"]] == ["Sales_Amount"]
    assert [f["property"] for f in w["combo_split"]["Y2"]] == ["Sales_Amount"]

    vis = list(_visual_parts(emit_pbir(ir)).values())[0]["visual"]
    assert vis["visualType"] == "lineClusteredColumnComboChart"
    state = vis["query"]["queryState"]
    y = {p["field"]["Aggregation"]["Expression"]["Column"]["Property"]
         for p in state["Y"]["projections"]}
    y2 = {p["field"]["Aggregation"]["Expression"]["Column"]["Property"]
          for p in state["Y2"]["projections"]}
    assert y == y2 == {"Sales_Amount"}
    # the marker line + thin columns + shared axis + off legend that make it read as a lollipop
    objs = vis["objects"]
    ls = objs["lineStyles"][0]["properties"]
    assert ls["strokeShow"]["expr"]["Literal"]["Value"] == "false"
    assert ls["showMarker"]["expr"]["Literal"]["Value"] == "true"
    assert ls["markerShape"]["expr"]["Literal"]["Value"] == "'circle'"
    assert ls["markerColor"]["solid"]["color"]["expr"]["Literal"]["Value"] == "'#00bceb'"
    assert objs["categoryAxis"][0]["properties"]["innerPadding"]["expr"]["Literal"]["Value"] == "60L"
    va = objs["valueAxis"][0]["properties"]
    assert va["secShow"]["expr"]["Literal"]["Value"] == "false"
    assert va["sharedAxis"]["expr"]["Literal"]["Value"] == "true"
    assert objs["dataPoint"][0]["properties"]["defaultColor"]["solid"]["color"]["expr"]["Literal"]["Value"] == "'#00bceb'"
    assert objs["legend"][0]["properties"]["show"]["expr"]["Literal"]["Value"] == "false"


def test_lollipop_without_constant_mark_colour_omits_datapoint_and_marker_colour():
    # No <format mark-color> on the worksheet -> the theme's first data colour drives the marks; the
    # lollipop still fires (combo + marker line + thin columns) but emits no explicit colour objects.
    ws = _combo_worksheet(
        "Lolipop No Colour",
        rows="([federated.abc].[sum:Sales:qk] + [federated.abc].[sum:Sales:qk])",
        cols="[federated.abc].[mn:Order Date:ok]",
        panes=_lollipop_panes(color=None), deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "combo"
    assert w["lollipop"] is True
    assert w["lollipop_color"] is None
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]["visual"]
    objs = vis["objects"]
    assert "dataPoint" not in objs
    assert "markerColor" not in objs["lineStyles"][0]["properties"]
    # the colour-independent lollipop objects still emit
    assert objs["lineStyles"][0]["properties"]["showMarker"]["expr"]["Literal"]["Value"] == "true"


def test_single_area_pane_is_not_a_lollipop():
    # "Lolipop (2)" in the wild is a plain single-pane Area chart (leftover name). One pane, no Bar
    # stick and no Circle head -> stays an areaChart, never a lollipop combo.
    ws = _worksheet("Lolipop (2)", "Area",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[mn:Order Date:ok]", deps_extra=_INST)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["visual_type"] == "area"
    assert w["lollipop"] is False
    assert w["combo_split"] is None


def test_dual_scale_combo_different_measures_is_not_a_lollipop():
    # A genuine dual-scale combo (Sales Bar + Profit Line, DIFFERENT measures) must route via the
    # combo detector, NOT the lollipop -- the lollipop requires a SINGLE measure identity, so it never
    # hijacks a real two-measure combo.
    panes = (
        "<panes>"
        "<pane><mark class='Bar' /></pane>"
        "<pane id='1' y-axis-name='[federated.abc].[sum:Sales:qk]'><mark class='Bar' /></pane>"
        "<pane id='2' y-index='1' y-axis-name='[federated.abc].[sum:Profit:qk]'><mark class='Line' /></pane>"
        "</panes>")
    ws = _combo_worksheet(
        "Dual Scale",
        rows="([federated.abc].[sum:Sales:qk] + [federated.abc].[sum:Profit:qk])",
        cols="[federated.abc].[mn:Order Date:ok]", panes=panes, deps_extra=_INST)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["visual_type"] == "combo"
    assert w["lollipop"] is False
    # the real combo split keeps the two DISTINCT measures (Sales on Y, Profit on Y2)
    assert [f["property"] for f in w["combo_split"]["Y"]] == ["Sales_Amount"]
    assert [f["property"] for f in w["combo_split"]["Y2"]] == ["Profit"]


def test_size_encoded_shape_strip_plot_is_not_a_lollipop():
    # A size-encoded Shape strip-plot (the Frequency / Area-Squared idiom) has a head-family mark but
    # NO Bar stick pane -> it must not misfire as a lollipop. (It stays the deterministic default; the
    # scatter uplift is a separate rule.)
    enc = "<encodings><size column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    ws = _worksheet("Frequency", "Shape",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[mn:Order Date:ok]", deps_extra=_INST, encodings=enc)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["lollipop"] is False
    assert w["combo_split"] is None


# -- IR: text table & matrix ---------------------------------------------------
def test_text_mark_one_axis_is_table():
    ws = _worksheet("Detail", "Text",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="[federated.abc].[sum:Sales:qk]",
                    deps_extra=_INST)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["visual_type"] == "table"


def test_text_mark_both_axes_is_matrix_with_rows_columns_values():
    enc = "<encodings><text column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    ws = _worksheet("Cross", "Text",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="[federated.abc].[none:Region:nk]",
                    deps_extra=_INST, encodings=enc)
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "matrix"

    parts = emit_pbir(ir)
    state = _query_state(list(_visual_parts(parts).values())[0])
    assert set(state) == {"Rows", "Columns", "Values"}
    assert state["Rows"]["projections"][0]["field"]["Column"]["Property"] == "Category"
    assert state["Columns"]["projections"][0]["field"]["Column"]["Property"] == "Region"
    assert state["Values"]["projections"][0]["field"]["Aggregation"]["Function"] == 0


# -- IR + emit: highlight table (Square mark) ----------------------------------
def test_square_mark_both_axes_with_colour_measure_is_highlight_table_matrix():
    # A Tableau highlight table uses the Square mark with dimensions on both axes and the measure
    # on the colour (saturation) encoding. Faithful Tier-1 target is a matrix -- the measure on
    # colour becomes the displayed Values; the colour styling itself is a later (Tier-2) pass.
    enc = "<encodings><color column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    ws = _worksheet("Heat", "Square",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="[federated.abc].[none:Region:nk]",
                    deps_extra=_INST, encodings=enc)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "matrix"
    state = _query_state(list(_visual_parts(emit_pbir(ir)).values())[0])
    assert set(state) == {"Rows", "Columns", "Values"}
    assert state["Rows"]["projections"][0]["field"]["Column"]["Property"] == "Category"
    assert state["Columns"]["projections"][0]["field"]["Column"]["Property"] == "Region"
    assert (state["Values"]["projections"][0]["field"]["Aggregation"]
            ["Expression"]["Column"]["Property"]) == "Sales_Amount"


def test_square_mark_both_axes_with_size_measure_is_highlight_table_matrix():
    # Tableau also drives a heat/highlight grid by putting the measure on the SIZE encoding (e.g. a
    # "days to ship" grid: Rows x Cols dimensions, the measure on Size). That measure is the matrix's
    # displayed Values -- if it is not promoted the matrix has NO Values, fails the completeness
    # check, and is dropped; when it is the only supported sheet the WHOLE dashboard page silently
    # vanishes (the Superstore "Shipping" dashboard's DaystoShip grid).
    enc = "<encodings><size column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    ws = _worksheet("Grid", "Square",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="[federated.abc].[none:Region:nk]",
                    deps_extra=_INST, encodings=enc)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "matrix"
    state = _query_state(list(_visual_parts(emit_pbir(ir)).values())[0])
    assert set(state) == {"Rows", "Columns", "Values"}
    assert (state["Values"]["projections"][0]["field"]["Aggregation"]
            ["Expression"]["Column"]["Property"]) == "Sales_Amount"


def test_square_mark_without_axis_dims_stays_unsupported():
    # A Square mark with NO axis dimensions (treemap / packed-bubble / heatmap layout: the
    # dimension is on detail, the measure on colour) is deferred -> warn, not guessed as a chart.
    enc = ("<encodings><color column='[federated.abc].[sum:Sales:qk]' />"
           "<lod column='[federated.abc].[none:Category:nk]' /></encodings>")
    ws = _worksheet("Packed", "Square", rows="", cols="",
                    deps_extra=_INST, encodings=enc)
    assert parse_twb(_workbook(ws))["worksheets"][0]["visual_type"] == "unsupported"


# -- IR + emit: computed-sort (sort a dimension by a measure) ------------------
def _sort_definition(visual_json):
    return visual_json["visual"]["query"].get("sortDefinition")


def test_computed_sort_on_bound_measure_emits_sort_definition():
    # Tableau sorts a dimension by a measure via <computed-sort>. When that measure is bound in the
    # visual (here SUM(Sales) on Y), the faithful Power BI equivalent is a visual.query.sortDefinition
    # referencing the same field expression with direction Descending.
    sort = ("<computed-sort column='[federated.abc].[none:Category:nk]' direction='DESC' "
            "using='[federated.abc].[sum:Sales:qk]' />")
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, filters=sort)
    ir = parse_twb(_workbook(ws))
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    sd = _sort_definition(vis)
    assert sd is not None
    assert sd["isDefaultSort"] is False
    assert len(sd["sort"]) == 1
    assert sd["sort"][0]["direction"] == "Descending"
    # the sort field is the very same expression bound in the Y role (no dangling reference)
    sort_field = sd["sort"][0]["field"]
    assert sort_field["Aggregation"]["Expression"]["Column"]["Property"] == "Sales_Amount"
    assert sort_field == _query_state(vis)["Y"]["projections"][0]["field"]


def test_shelf_sort_v2_is_the_same_directive_as_computed_sort():
    # A RECENT TABLEAU WRITES THE SORT DIFFERENTLY. Newer builds serialise an axis sort as
    # <shelf-sorts><shelf-sort-v2 dimension-to-sort=... measure-to-sort-by=... direction=... /></>
    # instead of <computed-sort using=...>. Reading only the older spelling shipped those sheets in
    # the model's own order with no warning -- nothing was missing from the file, it was only unread.
    # Measured on a real ranked bar chart whose members came back scrambled.
    sort = ("<shelf-sorts><shelf-sort-v2 "
            "dimension-to-sort='[federated.abc].[none:Category:nk]' direction='DESC' "
            "is-on-innermost-dimension='true' "
            "measure-to-sort-by='[federated.abc].[sum:Sales:qk]' shelf='cols' /></shelf-sorts>")
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, filters=sort)
    ir = parse_twb(_workbook(ws))
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    sd = _sort_definition(vis)
    assert sd is not None
    assert sd["sort"][0]["direction"] == "Descending"
    # the sort names exactly the expression bound in the Y role (no dangling reference)
    assert sd["sort"][0]["field"] == _query_state(vis)["Y"]["projections"][0]["field"]


def test_computed_sort_on_unbound_measure_binds_it_to_tooltips():    # The dimension is sorted by SUM(Profit) -- Tableau's ordinary idiom -- but Profit is not on
    # any shelf. Power BI only sorts by a field the visual actually QUERIES: a sortDefinition on an
    # unprojected field is accepted silently, ignored, AND suppresses Power BI's own default sort,
    # leaving the axis in natural/alphabetical order (render-verified against Desktop). So the
    # sort-by measure is routed into the Tooltips well -- it joins the query and the tooltip
    # without drawing -- and the sort is emitted against it.
    sort = ("<computed-sort column='[federated.abc].[none:Category:nk]' direction='DESC' "
            "using='[federated.abc].[sum:Profit:qk]' />")
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, filters=sort)
    ir = parse_twb(_workbook(ws))
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    sd = _sort_definition(vis)
    assert sd is not None
    assert sd["sort"][0]["direction"] == "Descending"
    state = _query_state(vis)
    tips = state["Tooltips"]["projections"]
    assert len(tips) == 1
    assert tips[0]["field"]["Aggregation"]["Expression"]["Column"]["Property"] == "Profit"
    # the sort names exactly the tooltip-bound expression (no dangling reference)
    assert sd["sort"][0]["field"] == tips[0]["field"]
    assert tips[0]["queryRef"] and tips[0]["nativeQueryRef"]


def test_computed_sort_tooltip_rescue_leaves_the_drawn_encoding_untouched():
    # The rescue must not change what the chart DRAWS -- the sort-by measure would otherwise become
    # a second series of bars. Y keeps its single authored measure; Category is unchanged.
    sort = ("<computed-sort column='[federated.abc].[none:Category:nk]' direction='ASC' "
            "using='[federated.abc].[sum:Profit:qk]' />")
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, filters=sort)
    state = _query_state(list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0])
    assert len(state["Y"]["projections"]) == 1
    assert (state["Y"]["projections"][0]["field"]["Aggregation"]["Expression"]
            ["Column"]["Property"]) == "Sales_Amount"
    assert len(state["Category"]["projections"]) == 1
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "Category"


def test_computed_sort_declined_when_visual_type_has_no_tooltips_well():
    # A tableEx has no Tooltips well, so an unprojected sort-by measure cannot be made part of the
    # query. Emitting the sort anyway would suppress the default order for nothing, so it is
    # dropped entirely -- fail closed, exactly as before the rescue existed.
    sort = ("<computed-sort column='[federated.abc].[none:Category:nk]' direction='DESC' "
            "using='[federated.abc].[sum:Profit:qk]' />")
    ws = _worksheet("Detail", "Text",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="[federated.abc].[sum:Sales:qk]",
                    deps_extra=_INST, filters=sort)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "table"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert _sort_definition(vis) is None
    assert "Tooltips" not in _query_state(vis)


def test_manual_sort_still_emits_no_sort_definition():
    # <manual-sort> is an explicit frozen member order with no faithful Power BI sort expression;
    # the rescue must not tempt it into one.
    sort = ("<manual-sort column='[federated.abc].[none:Category:nk]'>"
            "<dictionary><bucket>&quot;Furniture&quot;</bucket></dictionary></manual-sort>")
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, filters=sort)
    vis = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0]
    assert _sort_definition(vis) is None
    assert "Tooltips" not in _query_state(vis)


# -- _bind_sort_field unit surface --------------------------------------------
_SORT_EXPR = {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}},
                          "Property": "Profit"}}


def test_bind_sort_field_is_a_noop_when_the_field_is_already_projected():
    state = {"Y": {"projections": [{"field": _SORT_EXPR, "queryRef": "_Measures.Profit"}]}}
    assert _bind_sort_field(state, _SORT_EXPR, "_Measures.Profit", "Profit", "bar") is True
    assert "Tooltips" not in state          # the fast path adds nothing


def test_bind_sort_field_adds_a_tooltip_projection_when_unbound():
    other = {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}},
                         "Property": "Sales"}}
    state = {"Y": {"projections": [{"field": other, "queryRef": "_Measures.Sales"}]}}
    assert _bind_sort_field(state, _SORT_EXPR, "_Measures.Profit", "Profit", "bar") is True
    assert state["Tooltips"]["projections"] == [
        {"field": _SORT_EXPR, "queryRef": "_Measures.Profit", "nativeQueryRef": "Profit"}]
    assert len(state["Y"]["projections"]) == 1   # the drawn encoding is untouched


def test_bind_sort_field_declines_for_a_visual_type_without_a_tooltips_well():
    for vt in ("table", "matrix", "card", "scatter", "map", "filled_map", "shape_map"):
        state = {"Values": {"projections": []}}
        assert _bind_sort_field(state, _SORT_EXPR, "_Measures.Profit", "Profit", vt) is False
        assert state == {"Values": {"projections": []}}
    assert "table" not in _SORT_TOOLTIP_VTYPES
    assert {"bar", "column", "line", "area"} <= set(_SORT_TOOLTIP_VTYPES)


def test_bind_sort_field_is_copy_on_write_so_shallow_state_copies_stay_isolated():
    # The measure-trellis fan-out takes dict(state) per band. Mutating a shared Tooltips list in
    # place would leak one band's rescue into its siblings and the parent.
    parent = {"Y": {"projections": []},
              "Tooltips": {"projections": [{"field": {"Measure": {"Property": "Existing"}},
                                            "queryRef": "_Measures.Existing"}]}}
    band = dict(parent)
    assert _bind_sort_field(band, _SORT_EXPR, "_Measures.Profit", "Profit", "bar") is True
    assert len(band["Tooltips"]["projections"]) == 2      # existing kept + the sort field appended
    assert len(parent["Tooltips"]["projections"]) == 1    # parent untouched
    assert band["Tooltips"] is not parent["Tooltips"]


def test_bind_sort_field_uniquifies_a_colliding_query_ref():
    clash = {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}},
                         "Property": "Other"}}
    state = {"Y": {"projections": [{"field": clash, "queryRef": "_Measures.Profit"}]}}
    assert _bind_sort_field(state, _SORT_EXPR, "_Measures.Profit", "Profit", "bar") is True
    assert state["Tooltips"]["projections"][0]["queryRef"] == "_Measures.Profit 2"


def test_measure_trellis_binds_the_sort_in_every_band():
    # Each band replaces Y with its own single measure, so a sort by one of the trellis measures is
    # bound in only ONE band. An unhonoured sort still suppresses the default order, which would
    # break the row alignment the strip depends on -- so every band re-binds it for itself.
    sort = ("<computed-sort column='[federated.abc].[none:Category:nk]' direction='DESC' "
            "using='[federated.abc].[sum:Profit:qk]' />")
    ws = _worksheet("Trellis", "Bar",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="([federated.abc].[sum:Sales:qk] + [federated.abc].[sum:Profit:qk])",
                    deps_extra=_INST, filters=sort)
    vis = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())
    assert len(vis) == 2
    for v in vis:
        sd = _sort_definition(v)
        assert sd is not None
        bound = [p["field"] for role in _query_state(v).values()
                 for p in role.get("projections", [])]
        assert sd["sort"][0]["field"] in bound


# -- IR: calculated field -> measure ------------------------------------------
def test_calculated_field_binds_to_measures_table_by_caption():
    calc_col = ("<column caption='Profit Ratio' datatype='real' name='[Calculation_1]' "
                "role='measure' type='quantitative'>"
                "<calculation class='tableau' formula='SUM([Profit])/SUM([Sales])' />"
                "</column>")
    calc_inst = ("<column-instance column='[Calculation_1]' derivation='None' "
                 "name='[none:Calculation_1:qk]' pivot='key' type='quantitative' />")
    ws = _worksheet("Ratio by Cat", "Bar",
                    rows="[federated.abc].[none:Calculation_1:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + calc_col + calc_inst)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    measure = w["rows"][0]
    assert measure["is_calc"] is True
    assert measure["binding"] == "measure"
    assert (measure["entity"], measure["property"]) == (MEASURES_TABLE, "Profit Ratio")

    parts = emit_pbir(parse_twb(_workbook(ws)))
    state = _query_state(list(_visual_parts(parts).values())[0])
    yexpr = state["Y"]["projections"][0]["field"]
    assert yexpr["Measure"]["Expression"]["SourceRef"]["Entity"] == MEASURES_TABLE
    assert yexpr["Measure"]["Property"] == "Profit Ratio"


# -- unsupported handling ------------------------------------------------------
def test_unsupported_mark_produces_warning_and_no_visual():
    ws = _worksheet("Gantt Chart", "Gantt",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "unsupported"
    assert any(x["scope"] == "worksheet" and "Gantt" in x["reason"] for x in ir["warnings"])
    parts = emit_pbir(ir)
    assert _visual_parts(parts) == {}  # no visual emitted for the unsupported mark


def test_empty_worksheet_is_classified_as_empty_not_unsupported_mark():
    # A structurally bare sheet (no fields on any shelf or encoding) is a blank/text placeholder,
    # not an unsupported visual -> a precise "empty worksheet" note, not a "mark not supported".
    ws = _worksheet("Spacer", "Automatic", rows="", cols="", deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "unsupported"
    reasons = [x["reason"] for x in ir["warnings"] if x["scope"] == "worksheet"]
    assert any("empty worksheet" in r for r in reasons)
    assert not any("not supported" in r for r in reasons)


def test_unresolved_pills_are_not_misclassified_as_empty():
    # A sheet whose pills exist but fail to resolve is a real binding gap, NOT an empty sheet:
    # it must keep the generic "not supported" warning (plus its resolve warning), never "empty".
    ws = _worksheet("Broken", "Bar",
                    rows="[federated.abc].[none:Nonexistent:nk]",
                    cols="", deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    reasons = [x["reason"] for x in ir["warnings"] if x["scope"] == "worksheet"]
    assert not any("empty worksheet" in r for r in reasons)
    assert any("could not resolve" in r for r in reasons)


def test_single_dimension_on_label_is_one_column_table():
    # An "Automatic" sheet with a lone categorical field on the Label encoding (no axis pills,
    # no measure) is Tableau's text-list display of that field -> a faithful one-column table.
    enc = "<encodings><label column='[federated.abc].[none:Category:nk]' /></encodings>"
    ws = _worksheet("Genre", "Automatic", rows="", cols="", deps_extra=_INST, encodings=enc)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "table"
    state = _query_state(list(_visual_parts(emit_pbir(ir)).values())[0])
    assert set(state) == {"Values"}
    projs = state["Values"]["projections"]
    assert len(projs) == 1
    assert projs[0]["field"]["Column"]["Property"] == "Category"


def test_single_dimension_color_and_label_same_field_is_one_column():
    # Tableau routinely drops the same field on both Colour and Label; the one-column table must
    # list it exactly once (deduped by model binding), never twice.
    enc = ("<encodings><color column='[federated.abc].[none:Category:nk]' />"
           "<label column='[federated.abc].[none:Category:nk]' /></encodings>")
    ws = _worksheet("Job Class", "Automatic", rows="", cols="",
                    deps_extra=_INST, encodings=enc)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "table"
    state = _query_state(list(_visual_parts(emit_pbir(ir)).values())[0])
    assert len(state["Values"]["projections"]) == 1


def test_single_calc_dimension_on_label_is_one_column_table():
    # A calculated DIMENSION (e.g. an IF(...) "Ship Status" column) placed only on Label/Colour is
    # Tableau's text-list of that calc field. It binds to a REAL calc column in the model
    # (binding="column"), so it must render as a one-column table -- NOT be dropped merely because it
    # is calculated. Dropping it leaves the sheet with no Values and silently removes the whole
    # dashboard page when it is the only supported sheet (the Superstore "Shipping" ShipSummary).
    calc_col = ("<column caption='Ship Status' datatype='string' name='[Calc Dim]' "
                "role='dimension' type='nominal'>"
                "<calculation class='tableau' formula='IF [Profit] &gt; 0 THEN &quot;Won&quot; "
                "ELSE &quot;Lost&quot; END' /></column>")
    calc_inst = ("<column-instance column='[Calc Dim]' derivation='None' "
                 "name='[none:Calc Dim:nk]' pivot='key' type='nominal' />")
    enc = "<encodings><label column='[federated.abc].[none:Calc Dim:nk]' /></encodings>"
    ws = _worksheet("Ship Status", "Automatic", rows="", cols="",
                    deps_extra=_INST + calc_col + calc_inst, encodings=enc)
    ir = parse_twb(_workbook(ws))
    field = ir["worksheets"][0]["encodings"]["label"]
    assert field["is_calc"] is True
    assert field["binding"] == "column"
    assert ir["worksheets"][0]["visual_type"] == "table"
    state = _query_state(list(_visual_parts(emit_pbir(ir)).values())[0])
    assert set(state) == {"Values"}
    projs = state["Values"]["projections"]
    assert len(projs) == 1
    # a calc DIMENSION binds as a Column projection (not an Aggregation/Measure) -- it was kept.
    assert "Column" in projs[0]["field"]


def test_single_calc_measure_only_on_label_is_a_card_not_a_one_column_table():
    # Guard the boundary: a lone calc MEASURE (binding="measure") on Label is a single aggregate
    # value -> a faithful card, NOT flattened into a one-column text table. Confirms the calc-
    # dimension fallback relaxation is scoped to dimensions and does not sweep measures into a table.
    calc_col = ("<column caption='Profit Ratio' datatype='real' name='[Calc Meas]' "
                "role='measure' type='quantitative'>"
                "<calculation class='tableau' formula='SUM([Profit])/SUM([Sales])' /></column>")
    calc_inst = ("<column-instance column='[Calc Meas]' derivation='None' "
                 "name='[none:Calc Meas:qk]' pivot='key' type='quantitative' />")
    enc = "<encodings><label column='[federated.abc].[none:Calc Meas:qk]' /></encodings>"
    ws = _worksheet("Ratio", "Automatic", rows="", cols="",
                    deps_extra=_INST + calc_col + calc_inst, encodings=enc)
    ir = parse_twb(_workbook(ws))
    field = ir["worksheets"][0]["encodings"]["label"]
    assert field["is_calc"] is True
    assert field["binding"] == "measure"
    assert ir["worksheets"][0]["visual_type"] == "card"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "cardVisual"  # a single value, never a one-column tableEx


def test_geo_dimension_on_detail_only_is_location_only_filled_map():
    # A geographic dimension alone on Detail with no measure is Tableau's default map of that
    # geography -> a faithful location-only filledMap (Category = the location, no saturation
    # measure); it must NOT be flattened into a one-column text list.
    enc = "<encodings><lod column='[federated.abc].[none:State:nk]' /></encodings>"
    ws = _worksheet("State Map", "Automatic", rows="", cols="",
                    deps_extra=_INST, encodings=enc)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "filled_map"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "azureMap"
    state = _query_state(vis)
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "State"
    assert "Tooltips" not in state


def test_area_mark_maps_to_area_chart():
    # Power BI has a native areaChart, so an ``area`` mark binds to areaChart (its own chart type)
    # with the same axes/encodings a line would use -- getting the chart TYPE right (Tier-1). The
    # stacked-vs-overlapping fill is a deferred Tier-2 property.
    ws = _worksheet("Sales Trend", "Area",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "area"
    parts = emit_pbir(ir)
    vis = list(_visual_parts(parts).values())[0]
    assert vis["visual"]["visualType"] == "areaChart"


def test_unsupported_derivation_is_skipped_with_warning():
    bad_inst = ("<column-instance column='[Sales]' derivation='WindowSum' "
                "name='[tablecalc:Sales:qk]' pivot='key' type='quantitative' />")
    ws = _worksheet("Tablecalc", "Bar",
                    rows="[federated.abc].[tablecalc:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + bad_inst)
    ir = parse_twb(_workbook(ws))
    assert any("WindowSum" in x["reason"] for x in ir["warnings"])
    # the bad pill is dropped from the rows shelf
    assert all(f["aggregation"] != "WindowSum" for f in ir["worksheets"][0]["rows"])


def test_sum_on_string_column_is_skipped_with_warning():
    bad_inst = ("<column-instance column='[Category]' derivation='Sum' "
                "name='[sum:Category:qk]' pivot='key' type='quantitative' />")
    ws = _worksheet("BadAgg", "Bar",
                    rows="[federated.abc].[sum:Category:qk]",
                    cols="[federated.abc].[none:Region:nk]",
                    deps_extra=_INST + bad_inst)
    ir = parse_twb(_workbook(ws))
    assert any("non-numeric" in x["reason"] for x in ir["warnings"])
    assert ir["worksheets"][0]["rows"] == []


# -- filters -> slicers --------------------------------------------------------
def test_categorical_filter_becomes_slicer_visual():
    filt = ("<filter class='categorical' column='[federated.abc].[none:Region:nk]'>"
            "<groupfilter function='member' level='[none:Region:nk]' /></filter>")
    ws = _worksheet("Filtered", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, filters=filt)
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert len(w["filters"]) == 1
    assert w["filters"][0]["filter_kind"] == "categorical"

    parts = emit_pbir(ir)
    slicers = [v for v in _visual_parts(parts).values()
               if v["visual"]["visualType"] == "slicer"]
    assert len(slicers) == 1
    prop = (slicers[0]["visual"]["query"]["queryState"]["Values"]["projections"][0]
            ["field"]["Column"]["Property"])
    assert prop == "Region"


def test_quantitative_filter_on_date_is_date_range():
    filt = "<filter class='quantitative' column='[federated.abc].[none:Order Date:ok]' />"
    inst = "<column-instance column='[Order Date]' derivation='None' name='[none:Order Date:ok]' pivot='key' type='ordinal' />"
    ws = _worksheet("DateFilter", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + inst, filters=filt)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["filters"][0]["filter_kind"] == "date_range"


# -- applied filter selection -> slicer filterConfig ---------------------------
# A worksheet filter that narrows a field to specific members (or a numeric range) carries that
# selection onto the rebuilt slicer's ``filterConfig`` so the report opens on the SAME filtered
# view. Only faithfully bindable, JSON-verified shapes are emitted (categorical include/exclude on
# a STRING dimension; numeric range); date-part members, the %null% sentinel, and fixed date ranges
# stay at the slicer's "show all" default with a fidelity note (warn-never-wrong).
_CI_SALES_RAW = ("<column-instance column='[Sales]' derivation='None' "
                 "name='[none:Sales:qk]' pivot='key' type='quantitative' />")


def _slicer_filter_configs(parts):
    return [v["filterConfig"] for v in _visual_parts(parts).values()
            if v["visual"]["visualType"] == "slicer" and v.get("filterConfig")]


def _slicer_preselections(parts):
    """Every slicer's OPEN-ON selection -- the inner ``objects.general[].properties.filter.filter``.

    This is where an applied Tableau selection lands. It is NOT ``filterConfig``: that slot only
    limits which members a slicer OFFERS and never filters the page, so a selection written there
    left the slicer reading "All" while the rest of the report showed unfiltered numbers.
    """
    out = []
    for v in _visual_parts(parts).values():
        if v["visual"]["visualType"] != "slicer":
            continue
        for obj in ((v["visual"].get("objects") or {}).get("general") or []):
            f = ((obj.get("properties") or {}).get("filter") or {}).get("filter")
            if f:
                out.append(f)
    return out


def _slicer_preselect_in(parts, i=0):
    return _slicer_preselections(parts)[i]["Where"][0]["Condition"]["In"]


def _filter_scope_warnings(ir):
    return [w["reason"] for w in ir["warnings"] if w["scope"] == "filter"]


def test_categorical_include_selection_emits_in_filter_on_slicer():
    filt = ("<filter class='categorical' column='[federated.abc].[none:Region:nk]'>"
            "<groupfilter function='union' op='manual'>"
            "<groupfilter function='member' member='&quot;South&quot;' />"
            "<groupfilter function='member' member='&quot;East&quot;' />"
            "</groupfilter></filter>")
    ws = _worksheet("Inc", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, filters=filt)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["filters"][0]["selection"] == {
        "mode": "include", "values": ["South", "East"]}

    parts = emit_pbir(ir)
    # The applied selection lands in the slicer's OPEN-ON slot, and the slicer carries NO
    # filterConfig: the two are alternatives. filterConfig would restrict the offered member list
    # to South/East while leaving the page unfiltered -- the opposite of what Tableau does, which
    # is to offer every region with South and East checked.
    pres = _slicer_preselections(parts)
    assert len(pres) == 1
    assert _slicer_filter_configs(parts) == []
    assert pres[0]["From"][0]["Entity"] == "Orders"
    in_expr = pres[0]["Where"][0]["Condition"]["In"]
    assert in_expr["Expressions"][0]["Column"]["Property"] == "Region"
    vals = [row[0]["Literal"]["Value"] for row in in_expr["Values"]]
    assert vals == ["'South'", "'East'"]
    assert "Not" not in pres[0]["Where"][0]["Condition"]  # an include is not an inverted selection


def test_categorical_exclude_selection_emits_inverted_not_in_filter():
    filt = ("<filter class='categorical' column='[federated.abc].[none:Region:nk]'>"
            "<groupfilter function='except'>"
            "<groupfilter function='level-members' level='[none:Region:nk]' />"
            "<groupfilter function='member' member='&quot;West&quot;' />"
            "</groupfilter></filter>")
    ws = _worksheet("Exc", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, filters=filt)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["filters"][0]["selection"] == {
        "mode": "exclude", "values": ["West"]}

    cont = _slicer_filter_configs(emit_pbir(ir))[0]["filters"][0]
    assert cont["type"] == "Categorical"
    not_in = cont["filter"]["Where"][0]["Condition"]["Not"]["Expression"]["In"]
    assert [row[0]["Literal"]["Value"] for row in not_in["Values"]] == ["'West'"]
    inverted = cont["objects"]["general"][0]["properties"]["isInvertedSelectionMode"]
    assert inverted["expr"]["Literal"]["Value"] == "true"


def test_apostrophe_member_is_sql_escaped_in_literal():
    filt = ("<filter class='categorical' column='[federated.abc].[none:Region:nk]'>"
            "<groupfilter function='member' member='&quot;O&apos;Brien&quot;' /></filter>")
    ws = _worksheet("Apos", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, filters=filt)
    val = (_slicer_preselect_in(emit_pbir(parse_twb(_workbook(ws))))
           ["Values"][0][0]["Literal"]["Value"])
    assert val == "'O''Brien'"


def test_numeric_range_selection_emits_advanced_comparison_filter():
    filt = ("<filter class='quantitative' column='[federated.abc].[none:Sales:qk]'>"
            "<min>10</min><max>500</max></filter>")
    ws = _worksheet("Rng", "Bar",
                    rows="[federated.abc].[none:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + _CI_SALES_RAW, filters=filt)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["filters"][0]["range"] == {"min": "10", "max": "500"}

    cont = _slicer_filter_configs(emit_pbir(ir))[0]["filters"][0]
    assert cont["type"] == "Advanced"
    both = cont["filter"]["Where"][0]["Condition"]["And"]
    assert both["Left"]["Comparison"]["ComparisonKind"] == 2
    assert both["Left"]["Comparison"]["Right"]["Literal"]["Value"] == "10L"
    assert both["Right"]["Comparison"]["ComparisonKind"] == 4
    assert both["Right"]["Comparison"]["Right"]["Literal"]["Value"] == "500L"


def test_date_part_categorical_selection_defers_to_default_with_warning():
    # A categorical filter on a DATE field is a date-part filter (month '4'); binding the part
    # value to the raw date column would be wrong -> no filterConfig, fidelity note instead.
    filt = ("<filter class='categorical' column='[federated.abc].[mn:Order Date:ok]'>"
            "<groupfilter function='member' member='&quot;4&quot;' /></filter>")
    ws = _worksheet("DPart", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, filters=filt)
    ir = parse_twb(_workbook(ws))
    assert _slicer_filter_configs(emit_pbir(ir)) == []
    assert any("date-part" in r for r in _filter_scope_warnings(ir))


def test_null_only_selection_defers_to_default_with_warning():
    filt = ("<filter class='categorical' column='[federated.abc].[none:Region:nk]'>"
            "<groupfilter function='member' member='&quot;%null%&quot;' /></filter>")
    ws = _worksheet("NullF", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, filters=filt)
    ir = parse_twb(_workbook(ws))
    assert _slicer_filter_configs(emit_pbir(ir)) == []
    assert any("sentinel" in r for r in _filter_scope_warnings(ir))


def test_fixed_date_range_selection_emits_native_between_slicer():
    filt = ("<filter class='quantitative' column='[federated.abc].[none:Order Date:ok]'>"
            "<min>#2020-01-01#</min><max>#2020-12-31#</max></filter>")
    inst = ("<column-instance column='[Order Date]' derivation='None' "
            "name='[none:Order Date:ok]' pivot='key' type='ordinal' />")
    ws = _worksheet("DRange", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + inst, filters=filt)
    ir = parse_twb(_workbook(ws))
    parts = emit_pbir(ir)
    assert _slicer_filter_configs(parts) == []
    slicers = [v for v in _visual_parts(parts).values()
               if v["visual"]["visualType"] == "slicer"]
    assert len(slicers) == 1
    objs = slicers[0]["visual"]["objects"]
    dprops = objs["data"][0]["properties"]
    assert dprops["mode"]["expr"]["Literal"]["Value"] == "'Between'"
    assert dprops["startDate"]["expr"]["Literal"]["Value"] == "datetime'2020-01-01T00:00:00'"
    assert dprops["endDate"]["expr"]["Literal"]["Value"] == "datetime'2020-12-31T00:00:00'"
    cond = objs["general"][0]["properties"]["filter"]["filter"]["Where"][0]["Condition"]["And"]
    assert cond["Left"]["Comparison"]["ComparisonKind"] == 2
    assert cond["Left"]["Comparison"]["Right"]["Literal"]["Value"] == "datetime'2020-01-01T00:00:00'"
    assert cond["Right"]["Comparison"]["ComparisonKind"] == 3
    assert cond["Right"]["Comparison"]["Right"]["Literal"]["Value"] == "datetime'2021-01-01T00:00:00'"


def test_open_ended_date_range_filter_emits_after_and_before_slicers():
    inst = ("<column-instance column='[Order Date]' derivation='None' "
            "name='[none:Order Date:qk]' pivot='key' type='quantitative' />")
    ws_start = _worksheet(
        "StartOnly", "Bar",
        rows="[federated.abc].[sum:Sales:qk]", cols="[federated.abc].[none:Category:nk]",
        deps_extra=_INST + inst,
        filters=("<filter class='quantitative' column='[federated.abc].[none:Order Date:qk]'>"
                 "<min>#2024-01-19#</min></filter>"))
    ws_between = _worksheet(
        "BetweenSheet", "Bar",
        rows="[federated.abc].[sum:Sales:qk]", cols="[federated.abc].[none:Category:nk]",
        deps_extra=_INST + inst,
        filters=("<filter class='quantitative' column='[federated.abc].[none:Order Date:qk]'>"
                 "<min>#2024-01-19#</min><max>#2026-04-08#</max></filter>"))
    dash = ("<dashboard name='Dash'><zones>"
            "<zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='80000' w='50000' x='0' y='20000' name='StartOnly' id='2' />"
            "<zone h='80000' w='50000' x='50000' y='20000' name='BetweenSheet' id='3' />"
            "<zone h='15000' w='25000' x='0' y='0' id='4' type-v2='filter' "
            "name='StartOnly' param='[federated.abc].[none:Order Date:qk]' />"
            "<zone h='15000' w='25000' x='25000' y='0' id='5' type-v2='filter' "
            "name='BetweenSheet' param='[federated.abc].[none:Order Date:qk]' />"
            "</zone></zones></dashboard>")
    parts = emit_pbir(parse_twb(_workbook(ws_start + ws_between, dash)))
    slicers = [v for v in _visual_parts(parts).values()
               if v["visual"]["visualType"] == "slicer"]
    modes = sorted(v["visual"]["objects"]["data"][0]["properties"]["mode"]["expr"]["Literal"]["Value"]
                   for v in slicers)
    assert modes == ["'After'", "'Between'"]


def test_native_date_parameter_calendar_respects_width_and_falls_back_when_narrow():
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    # Wide zone (~300px) gets native After calendar with >=64px height; narrow zone (~150px)
    # falls back cleanly to Dropdown so Desktop never collapses it to a funnel icon.
    dash = ("<dashboard name='Dash'><zones>"
            "<zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='80000' w='100000' x='0' y='20000' name='Sales by Category' id='2' />"
            "<zone h='8000' w='25000' x='0' y='0' id='10' type-v2='paramctrl' "
            "param='[Parameters].[Start Param]' mode='datetime' />"
            "<zone h='8000' w='12000' x='30000' y='0' id='11' type-v2='paramctrl' "
            "param='[Parameters].[End Param]' mode='datetime' />"
            "</zone></zones></dashboard>")
    params = (
        "<datasource hasconnection='false' inline='true' name='Parameters'>"
        "<column caption='Start Date' name='[Start Param]' datatype='date' role='measure' "
        "type='quantitative' param-domain-type='any' value='#2020-01-01#'>"
        "<calculation class='tableau' formula='#2020-01-01#' /></column>"
        "<column caption='End Date' name='[End Param]' datatype='date' role='measure' "
        "type='quantitative' param-domain-type='any' value='#2021-03-31#'>"
        "<calculation class='tableau' formula='#2021-03-31#' /></column>"
        "</datasource>"
    )
    pb = {"slicers": {
        "[Start Param]": {"table": "Start Date", "column": "Start Date",
                          "single_select": True, "caption": "Start Date",
                          "input_style": "date_after"},
        "[End Param]": {"table": "End Date", "column": "End Date",
                        "single_select": True, "caption": "End Date",
                        "input_style": "date_before"},
    }}
    res = migrate_twb_to_pbir(_workbook_with_custom_params(ws, params, dash), param_binding=pb)
    by_col = {}
    for k, raw in res["parts"].items():
        if "/paramslicer-" in k:
            v = json.loads(raw)
            col = v["visual"]["query"]["queryState"]["Values"]["projections"][0]["nativeQueryRef"]
            by_col[col] = v
    assert set(by_col) == {"Start Date", "End Date"}
    sd = by_col["Start Date"]
    assert _slicer_show_mode(sd) == "'After'"
    assert sd["position"]["height"] >= 64.0
    assert sd["visual"]["objects"]["data"][0]["properties"]["startDate"]["expr"]["Literal"]["Value"] == "datetime'2020-01-01T00:00:00'"
    assert sd["visual"]["objects"]["slider"][0]["properties"]["show"]["expr"]["Literal"]["Value"] == "false"
    assert sd["visual"]["objects"]["general"][0]["properties"]["filter"]["filter"]["Where"][0]["Condition"]["Comparison"]["ComparisonKind"] == 2
    ed = by_col["End Date"]
    assert _slicer_show_mode(ed) == "'Dropdown'"
    assert ed["visual"]["objects"]["general"][0]["properties"]["filter"]["filter"]["Where"][0]["Condition"]["Comparison"]["ComparisonKind"] == 0
    assert any("too narrow" in w["reason"] for w in res["warnings"])


def test_worksheet_only_parameter_cards_emit_on_standalone_pages():
    ws = _worksheet("Date Calc", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    params = (
        "<datasource hasconnection='false' inline='true' name='Parameters'>"
        "<column caption='Date Param' name='[DateP]' datatype='date' role='measure' "
        "type='quantitative' param-domain-type='any' value='#2026-04-06#'>"
        "<calculation class='tableau' formula='#2026-04-06#' /></column>"
        "</datasource>"
    )
    windows = (
        "<windows><window name='Date Calc'><cards><edge name='right'>"
        "<strip size='160'><card mode='datetime' param='[Parameters].[DateP]' type='parameter' />"
        "</strip></edge></cards></window></windows>"
    )
    wb = _workbook_with_custom_params(ws, params, "").replace("</workbook>", windows + "</workbook>")
    pb = {"slicers": {
        "[DateP]": {"table": "Date Param", "column": "Date Param",
                    "single_select": True, "caption": "Date Param",
                    "input_style": "date_before"},
    }}
    res = migrate_twb_to_pbir(wb, param_binding=pb)
    slicers = [json.loads(raw) for k, raw in res["parts"].items() if "/paramslicer-" in k]
    assert len(slicers) == 1
    assert _slicer_show_mode(slicers[0]) == "'Before'"
    objs = slicers[0]["visual"]["objects"]
    assert objs["data"][0]["properties"]["endDate"]["expr"]["Literal"]["Value"] == "datetime'2026-04-06T00:00:00'"
    cmp_ = objs["general"][0]["properties"]["filter"]["filter"]["Where"][0]["Condition"]["Comparison"]
    assert cmp_["ComparisonKind"] == 3
    assert cmp_["Right"]["Literal"]["Value"] == "datetime'2026-04-07T00:00:00'"


def test_integer_list_parameter_emits_typed_numeric_literal_not_string():
    ws = _worksheet("Year Sheet", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    dash = ("<dashboard name='Dash'><zones>"
            "<zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='90000' w='60000' x='0' y='0' name='Year Sheet' id='2' />"
            + _paramctrl_zone("YearP", mode="compact") +
            "</zone></zones></dashboard>")
    params = (
        "<datasource hasconnection='false' inline='true' name='Parameters'>"
        "<column caption='year' name='[YearP]' datatype='integer' role='measure' "
        "type='quantitative' param-domain-type='list' value='2023'>"
        "<calculation class='tableau' formula='2023' />"
        "<members><member value='2023' /><member value='2024' /></members>"
        "</column></datasource>"
    )
    pb = {"slicers": {"[YearP]": {"table": "year", "column": "year",
                                  "single_select": True, "caption": "year"}}}
    res = migrate_twb_to_pbir(_workbook_with_custom_params(ws, params, dash), param_binding=pb)
    [slicer] = [json.loads(raw) for k, raw in res["parts"].items() if "/paramslicer-" in k]
    cmp_ = slicer["visual"]["objects"]["general"][0]["properties"]["filter"]["filter"]["Where"][0]["Condition"]["Comparison"]
    assert cmp_["ComparisonKind"] == 0
    assert cmp_["Right"]["Literal"]["Value"] == "2023L"


def test_unselected_filter_emits_slicer_without_filter_config():
    # A filter that does not narrow to specific members (just exposes the field) -> a plain slicer
    # with no pre-selection (shows all), exactly as before applied-selection support.
    filt = ("<filter class='categorical' column='[federated.abc].[none:Region:nk]'>"
            "<groupfilter function='member' level='[none:Region:nk]' /></filter>")
    ws = _worksheet("Plain", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, filters=filt)
    parts = emit_pbir(parse_twb(_workbook(ws)))
    slicers = [v for v in _visual_parts(parts).values()
               if v["visual"]["visualType"] == "slicer"]
    assert len(slicers) == 1
    assert "filterConfig" not in slicers[0]


# -- Tableau internal / auto-generated pseudo-fields are silenced --------------
# Tableau auto-adds helper fields the user never created: dashboard filter/set *action* groups
# (``user:auto-column='sheet_link'``) and the ``__tableau_internal_object_id__`` row-count
# internal. They surface as worksheet filter/shelf refs but have no user model binding, so they
# are dropped SILENTLY (never a false "could not resolve" warning), not routed to a slicer.
_USER_NS = "xmlns:user='http://www.tableausoftware.com/xml/user'"
_ACTION_DATASOURCE = """
  <datasources>
    <datasource caption='Superstore' inline='true' name='federated.abc' version='18.1'>
      <connection class='federated'>
        <relation name='Orders' table='[dbo].[Orders]' type='table' />
        <metadata-records>
          <metadata-record class='column'>
            <remote-name>Region</remote-name><local-name>[Region]</local-name>
            <parent-name>[Orders]</parent-name><local-type>string</local-type>
          </metadata-record>
          <metadata-record class='column'>
            <remote-name>Category</remote-name><local-name>[Category]</local-name>
            <parent-name>[Orders]</parent-name><local-type>string</local-type>
          </metadata-record>
          <metadata-record class='column'>
            <remote-name>Sales Amount</remote-name><local-name>[Sales]</local-name>
            <parent-name>[Orders]</parent-name><local-type>real</local-type>
          </metadata-record>
        </metadata-records>
      </connection>
      <group caption='Action (Region)' hidden='true' name='[Action (Region)]' name-style='unqualified' user:auto-column='sheet_link'>
        <groupfilter function='crossjoin'>
          <groupfilter function='level-members' level='[Region]' />
        </groupfilter>
      </group>
    </datasource>
  </datasources>"""


def _ns_workbook(datasource, worksheets):
    return (
        "<?xml version='1.0' encoding='utf-8' ?>\n"
        f"<workbook {_USER_NS}>" + datasource
        + "<worksheets>" + worksheets + "</worksheets></workbook>"
    )


def test_action_auto_column_filter_is_dropped_silently():
    filt = ("<filter class='categorical' column='[federated.abc].[Action (Region)]'>"
            "<groupfilter function='member' member='&quot;East&quot;' /></filter>")
    ws = _worksheet("Act", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, filters=filt)
    ir = parse_twb(_ns_workbook(_ACTION_DATASOURCE, ws))
    w = ir["worksheets"][0]
    blob = json.dumps(ir["warnings"])
    # the action pseudo-field never becomes a filter and never raises a false warning ...
    assert w["filters"] == []
    assert "Action (Region)" not in blob
    assert "could not resolve" not in blob
    # ... while the genuine fields still build the real visual.
    assert w["visual_type"] == "column"


def test_internal_object_id_filter_is_dropped_silently():
    filt = ("<filter class='categorical' "
            "column='[federated.abc].[__tableau_internal_object_id__]'>"
            "<groupfilter function='member' member='&quot;1&quot;' /></filter>")
    ws = _worksheet("Obj", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, filters=filt)
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    blob = json.dumps(ir["warnings"])
    assert w["filters"] == []
    assert "__tableau_internal_object_id__" not in blob
    assert "could not resolve" not in blob
    assert w["visual_type"] == "column"


def test_unknown_field_still_warns_after_internal_silencing():
    # The silencing is TARGETED: a real (non-internal) field that cannot be resolved must still
    # warn, so the noise fix never masks a genuine missing binding.
    filt = ("<filter class='categorical' column='[federated.abc].[Mystery]'>"
            "<groupfilter function='member' member='&quot;X&quot;' /></filter>")
    ws = _worksheet("Unk", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, filters=filt)
    ir = parse_twb(_workbook(ws))
    blob = json.dumps(ir["warnings"])
    assert "could not resolve" in blob and "Mystery" in blob


# -- implicit row count (object-id COUNT(*) / legacy [Number of Records]) ------
# Tableau computes "count the rows of a table" two ways, neither naming a real model column: an
# aggregation over __tableau_internal_object_id__ (a Count column-instance encoding the table) and
# the legacy auto-generated [Number of Records] (the constant 1 summed). Both mean COUNTROWS of a
# table -> the faithful Power BI target is a COUNTROWS measure. Unrecognised, the first is silently
# dropped (empty visual) and the second emits a dangling SUM([Number of Records]). The recognizer
# binds when a row_count_binding target is supplied and otherwise warns precisely (never dangling).
_OID = "__tableau_internal_object_id__"
_HEX = "ECFCA1FB690A41FE803BC071773BA862"
_HEX2 = "D73023733B004CC1B3CB1ACF62F4A965"
_COL_OID_ORDERS = (f"<column caption='Orders' datatype='integer' "
                   f"name='[{_OID}].[Orders_{_HEX}]' role='measure' type='quantitative' />")
_CI_CNT_ORDERS = (f"<column-instance column='[{_OID}].[Orders_{_HEX}]' derivation='Count' "
                  f"name='[cnt:Orders_{_HEX}:qk]' pivot='key' type='quantitative' />")
_CI_CNT_PEOPLE = (f"<column-instance column='[{_OID}].[People_{_HEX2}]' derivation='Count' "
                  f"name='[cnt:People_{_HEX2}:qk]' pivot='key' type='quantitative' />")
_OID_COUNT_PILL = f"[federated.abc].[{_OID}].[cnt:Orders_{_HEX}:qk]"

_COL_NUMREC = ("<column caption='Number of Records' datatype='integer' "
               "name='[Number of Records]' role='measure' type='quantitative' />")
_CI_SUM_NUMREC = ("<column-instance column='[Number of Records]' derivation='Sum' "
                  "name='[sum:Number of Records:qk]' pivot='key' type='quantitative' />")
_NUMREC_PILL = "[federated.abc].[sum:Number of Records:qk]"


def _count_warns(ir):
    return [w["reason"] for w in ir["warnings"] if "implicit row count" in w["reason"]]


def test_object_id_row_count_warns_when_unbound_and_never_dangles():
    # object-id COUNT(*) with no binding target -> precise warning naming the table (resolved from
    # the object-id column caption), the count dropped, and NO object-id ref leaking into the report.
    ws = _worksheet("Cnt", "Bar",
                    rows=_OID_COUNT_PILL,
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + _COL_OID_ORDERS + _CI_CNT_ORDERS)
    res = migrate_twb_to_pbir(_workbook(ws), dataset_name="M", report_name="R")
    warns = _count_warns(res["ir"])
    assert any("COUNT('Orders')" in r and "COUNTROWS" in r for r in warns)
    assert _OID not in json.dumps(res["parts"])
    # the count pill is dropped, never bound to a fabricated column.
    assert res["ir"]["worksheets"][0]["rows"] == []


def test_object_id_row_count_binds_when_target_supplied():
    ws = _worksheet("Cnt", "Bar",
                    rows=_OID_COUNT_PILL,
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + _COL_OID_ORDERS + _CI_CNT_ORDERS)
    rcb = {"measures": {"Orders": {"entity": "Orders", "measure": "Rows"}}}
    ir = parse_twb(_workbook(ws), row_count_binding=rcb)
    rows = ir["worksheets"][0]["rows"]
    assert len(rows) == 1
    f = rows[0]
    assert f["binding"] == "measure" and f["entity"] == "Orders" and f["property"] == "Rows"
    assert _count_warns(ir) == []


def test_pilot_line_chart_object_id_count_over_continuous_date_is_a_line():
    # The Acme pilot "Line chart" shape: an Automatic mark plotting the implicit object-id COUNT
    # (rows) over a CONTINUOUS truncated date (cols). With a row_count_binding the COUNT binds to a
    # model measure AND the continuous date makes it a LINE (not a column) -- the chart type Tableau
    # actually renders. Ties the row-count binding and the continuous-date routing together.
    tday = ("<column-instance column='[Order Date]' derivation='Day-Trunc' "
            "name='[tdy:Order Date:qk]' pivot='key' type='quantitative' />")
    ws = _worksheet("Line chart", "Automatic",
                    rows=_OID_COUNT_PILL,
                    cols="[federated.abc].[tdy:Order Date:qk]",
                    deps_extra=_INST + _COL_OID_ORDERS + _CI_CNT_ORDERS + tday)
    rcb = {"measures": {"Orders": {"entity": "_Measures", "measure": "count orders"}}}
    ir = parse_twb(_workbook(ws), row_count_binding=rcb)
    assert ir["worksheets"][0]["visual_type"] == "line"
    assert _count_warns(ir) == []
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "lineChart"
    state = _query_state(vis)
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "Order_Date"
    ymeas = state["Y"]["projections"][0]["field"]
    assert ymeas["Measure"]["Property"] == "count orders"
    assert ymeas["Measure"]["Expression"]["SourceRef"]["Entity"] == "_Measures"


def test_object_id_row_count_ambiguous_multi_table_warns_generic():
    # two distinct count instances in the worksheet's dependencies -> the binder cannot know which
    # fact to count, so it defers with a generic warning listing the candidates (never guesses).
    ws = _worksheet("Cnt", "Bar",
                    rows=_OID_COUNT_PILL,
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + _CI_CNT_ORDERS + _CI_CNT_PEOPLE)
    ir = parse_twb(_workbook(ws))
    warns = _count_warns(ir)
    assert any("ambiguous across tables" in r and "Orders" in r and "People" in r for r in warns)


def test_numrec_row_count_warns_not_dangling():
    # legacy [Number of Records] summed -> recognised as a row count and warned, NOT emitted as a
    # dangling SUM('Orders'[Number of Records]) against a column the model never had.
    ws = _worksheet("Recs", "Bar",
                    rows=_NUMREC_PILL,
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + _COL_NUMREC + _CI_SUM_NUMREC)
    res = migrate_twb_to_pbir(_workbook(ws), dataset_name="M", report_name="R")
    warns = _count_warns(res["ir"])
    assert any("[Number of Records]" in r and "COUNTROWS" in r for r in warns)
    assert "Number of Records" not in json.dumps(res["parts"])
    assert res["ir"]["worksheets"][0]["rows"] == []


def test_numrec_row_count_binds_via_default():
    ws = _worksheet("Recs", "Bar",
                    rows=_NUMREC_PILL,
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + _COL_NUMREC + _CI_SUM_NUMREC)
    rcb = {"measures": {}, "default": {"entity": "Orders", "measure": "Rows"}}
    ir = parse_twb(_workbook(ws), row_count_binding=rcb)
    rows = ir["worksheets"][0]["rows"]
    assert len(rows) == 1 and rows[0]["binding"] == "measure"
    assert rows[0]["entity"] == "Orders" and rows[0]["property"] == "Rows"
    assert _count_warns(ir) == []


def test_numrec_row_count_binds_to_a_constant_COLUMN_when_the_model_landed_one():
    # A row-level constant lands more faithfully as a calculated COLUMN of 1s (summarizeBy sum) than
    # as a COUNTROWS measure -- aggregating it reproduces EVERY Tableau aggregation (SUM -> n*k,
    # AVG -> k, CNT -> n), which one COUNTROWS measure cannot. But the implicit-row-count channel
    # only knew how to find a MEASURE, so it warned "left unbound" and DROPPED the pill; on
    # 0068_market_basket that took the matrix visual's last binding with it and the report shipped
    # with ZERO pages. The column target closes that.
    ws = _worksheet("Recs", "Bar",
                    rows=_NUMREC_PILL,
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + _COL_NUMREC + _CI_SUM_NUMREC)
    rcb = {"default_column": {"entity": "Orders", "column": "Number of Records"}}
    ir = parse_twb(_workbook(ws), row_count_binding=rcb)
    rows = ir["worksheets"][0]["rows"]
    assert len(rows) == 1 and rows[0]["binding"] == "column"
    assert rows[0]["entity"] == "Orders" and rows[0]["property"] == "Number of Records"
    # the pill carries its own shelf aggregation, so SUM([Number of Records]) is a real row count
    assert rows[0]["aggregation"] == "Sum"
    assert _count_warns(ir) == []


def test_a_countrows_measure_still_wins_over_a_constant_column():
    # Purely additive: where the model supplies a real COUNTROWS measure the binding is unchanged,
    # so no existing output moves.
    ws = _worksheet("Recs", "Bar",
                    rows=_NUMREC_PILL,
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + _COL_NUMREC + _CI_SUM_NUMREC)
    rcb = {"default": {"entity": "_Measures", "measure": "Rows"},
           "default_column": {"entity": "Orders", "column": "Number of Records"}}
    rows = parse_twb(_workbook(ws), row_count_binding=rcb)["worksheets"][0]["rows"]
    assert rows[0]["binding"] == "measure" and rows[0]["property"] == "Rows"


def test_an_object_id_count_never_binds_to_a_constant_column():
    # An object-id COUNT names a SPECIFIC fact table, so it is answered by that fact's own COUNTROWS
    # measure -- never by a constant column that may live on another table. Fail-closed: it keeps
    # its precise warning.
    rc = {"kind": "object_id", "table": "Orders", "candidates": ["Orders"]}
    assert _row_count_column_target(
        rc, {"default_column": {"entity": "People", "column": "Number of Records"}}) is None


def test_measure_values_members_receive_the_model_binding_channels():
    # The Measure Values path resolved its members WITHOUT measure_binding, so every member fell back
    # to the standing caption resolution instead of the authoritative model measure. Two pills over
    # one calc at different derivations therefore produced the SAME reference and the second
    # projection was de-duplicated away -- measured on Superstore (issue #103), Tableau's "Avg. OTE"
    # column vanished entirely and the survivor reported the wrong grain.
    import inspect
    sig = inspect.signature(_resolve_measure_values)
    for chan in ("measure_binding", "row_count_binding", "column_binding", "date_binding"):
        assert chan in sig.parameters, chan
    src = inspect.getsource(_resolve_measure_values)
    assert "measure_binding=measure_binding" in src


def test_real_countd_on_column_is_not_a_row_count():
    # A genuine COUNT/COUNTD on a real column (here CountD of Category) is distinct values, NOT a
    # table row count -> it must keep its ordinary aggregation binding and never be swept up.
    cntd = ("<column-instance column='[Category]' derivation='CountD' "
            "name='[ctd:Category:nk]' pivot='key' type='quantitative' />")
    ws = _worksheet("Distinct", "Bar",
                    rows="[federated.abc].[ctd:Category:nk]",
                    cols="[federated.abc].[none:Region:nk]",
                    deps_extra=_INST + cntd)
    ir = parse_twb(_workbook(ws))
    assert _count_warns(ir) == []
    rows = ir["worksheets"][0]["rows"]
    assert len(rows) == 1
    assert rows[0]["binding"] == "aggregation" and rows[0]["aggregation"] == "CountD"
    assert rows[0]["property"] == "Category"


# -- implicit row count across a Tableau join-order prefix (AAR #1 Issue E) -----
# When a physical table is added to a join Tableau stamps an order prefix on its name ("1. Login-
# History"); the migrated model declares the clean table ("LoginHistory") and keys its COUNTROWS
# measure clean. The implicit object-id COUNT (from the workbook) still carries the prefixed name,
# so an exact-only match blanked the KPI card. The binding now normalises the prefix on either side.
_HEX3 = "A1B2C3D4E5F607182930415263748596"
_COL_OID_LOGIN = (f"<column caption='1. LoginHistory' datatype='integer' "
                  f"name='[{_OID}].[LoginHistory_{_HEX3}]' role='measure' type='quantitative' />")
_CI_CNT_LOGIN = (f"<column-instance column='[{_OID}].[LoginHistory_{_HEX3}]' derivation='Count' "
                 f"name='[cnt:LoginHistory_{_HEX3}:qk]' pivot='key' type='quantitative' />")
_OID_COUNT_PILL_LOGIN = f"[federated.abc].[{_OID}].[cnt:LoginHistory_{_HEX3}:qk]"


def test_object_id_row_count_binds_across_tableau_order_prefix():
    # workbook count names the prefixed physical table "1. LoginHistory"; the model measure is keyed
    # by the clean table "LoginHistory" -> the KPI card binds (no silent blank, no warning).
    ws = _worksheet("KPI", "Bar",
                    rows=_OID_COUNT_PILL_LOGIN,
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + _COL_OID_LOGIN + _CI_CNT_LOGIN)
    rcb = {"measures": {"LoginHistory": {"entity": "_Measures", "measure": "count logins"}}}
    ir = parse_twb(_workbook(ws), row_count_binding=rcb)
    rows = ir["worksheets"][0]["rows"]
    assert len(rows) == 1
    f = rows[0]
    assert f["binding"] == "measure" and f["entity"] == "_Measures" and f["property"] == "count logins"
    assert _count_warns(ir) == []


def test_strip_table_order_prefix_only_strips_the_tableau_shape():
    from twb_to_pbir import _strip_table_order_prefix
    assert _strip_table_order_prefix("1. LoginHistory") == "LoginHistory"
    assert _strip_table_order_prefix("12.  Orders") == "Orders"      # multi-digit + extra space
    assert _strip_table_order_prefix("LoginHistory") == "LoginHistory"
    assert _strip_table_order_prefix("2024.Q1") == "2024.Q1"          # dot, no space -> untouched
    assert _strip_table_order_prefix("3D Models") == "3D Models"      # no dot -> untouched
    assert _strip_table_order_prefix("") == ""


def test_row_count_measure_target_prefix_tolerant_both_directions():
    from twb_to_pbir import _row_count_measure_target
    # prefix on the workbook side, clean model key
    rc_pref = {"kind": "object_id", "table": "1. LoginHistory", "candidates": ["1. LoginHistory"]}
    clean = {"measures": {"LoginHistory": {"entity": "_Measures", "measure": "count logins"}}}
    assert _row_count_measure_target(rc_pref, clean) == ("_Measures", "count logins")
    # clean workbook side, prefixed model key (symmetric)
    rc_clean = {"kind": "object_id", "table": "LoginHistory", "candidates": ["LoginHistory"]}
    pref = {"measures": {"1. LoginHistory": {"entity": "_Measures", "measure": "count logins"}}}
    assert _row_count_measure_target(rc_clean, pref) == ("_Measures", "count logins")


def test_row_count_measure_target_prefix_match_must_be_unambiguous():
    from twb_to_pbir import _row_count_measure_target
    rc = {"kind": "object_id", "table": "LoginHistory", "candidates": ["LoginHistory"]}
    # two model measures normalise to the same physical table -> ambiguous -> no bind (warn later)
    ambiguous = {"measures": {"1. LoginHistory": {"entity": "_Measures", "measure": "A"},
                              "2. LoginHistory": {"entity": "_Measures", "measure": "B"}}}
    assert _row_count_measure_target(rc, ambiguous) is None
    # an exact key still wins even when a normalised collision also exists
    exact_wins = {"measures": {"LoginHistory": {"entity": "_Measures", "measure": "X"},
                               "1. LoginHistory": {"entity": "_Measures", "measure": "Y"}}}
    assert _row_count_measure_target(rc, exact_wins) == ("_Measures", "X")


# -- caption fallback (no embedded metadata) -----------------------------------
def test_caption_fallback_when_no_datasource_metadata_warns():
    # workbook WITHOUT a <datasources> metadata tree -> binding falls back to caption
    wb = ("<?xml version='1.0' encoding='utf-8' ?>\n<workbook><worksheets>"
          + _worksheet("Bare", "Bar",
                       rows="[federated.abc].[sum:Sales:qk]",
                       cols="[federated.abc].[none:Category:nk]",
                       deps_extra=_INST)
          + "</worksheets></workbook>")
    ir = parse_twb(wb)
    w = ir["worksheets"][0]
    # with no embedded metadata, binding falls back to the datasource id + clean_col(caption)
    assert w["cols"][0]["entity"] == "federated.abc"
    assert w["cols"][0]["property"] == "Category"
    assert any("caption fallback" in x["reason"] for x in ir["warnings"])


def test_reconcile_caption_fallback_drops_model_confirmed_keeps_unverified():
    # the model build's field_map confirms 'Sales' but not 'Widget'
    covered = {"scope": "worksheet", "name": "S1",
               "reason": "manual attention required: field 'Sales' bound by caption fallback "
                         "(no datasource metadata); verify it matches model table/column names",
               "caption_fallback": "Sales"}
    uncovered = {"scope": "worksheet", "name": "S2",
                 "reason": "manual attention required: field 'Widget' bound by caption fallback "
                           "(no datasource metadata); verify it matches model table/column names",
                 "caption_fallback": "Widget"}
    other = {"scope": "worksheet", "name": "S3",
             "reason": "manual attention required: something unrelated"}
    out = _reconcile_caption_fallback([covered, uncovered, other],
                                      {"Sales": {"entity": "Orders", "property": "Sales"}})
    reasons = [w["reason"] for w in out]
    # the model-confirmed caption's advisory is dropped (it is no longer true)
    assert not any("'Sales' bound by caption fallback" in r for r in reasons)
    # the unverified caption's advisory is kept (genuinely unconfirmed)
    assert any("'Widget' bound by caption fallback" in r for r in reasons)
    # an unrelated warning is untouched
    assert any("something unrelated" in r for r in reasons)
    # the internal marker never leaks into the surfaced warnings
    assert all("caption_fallback" not in w for w in out)


# -- _apply_override: rebind a mis-roled ref to its real column (never a dangling measure) ------
def _ir_field(caption, binding, *, entity="sqlproxy", prop=None, aggregation=None):
    """Minimal IR field dict for the ``_apply_override`` / ``_field_expression`` seam."""
    return {"caption": caption, "entity": entity, "property": prop or caption,
            "binding": binding, "aggregation": aggregation}


def test_apply_override_rebinds_measure_kind_ref_to_the_resolved_column():
    # a ``measure``-kind pill whose caption the (columns-only) field_map resolves to a real model
    # column must be rebound TO that column -- a ``{"Measure"}`` expr pointing at a column is invalid
    fld = _ir_field("Region", "measure")
    fm = {"Region": {"entity": "Orders", "property": "Region"}}  # real producer: no "binding" key
    entity, prop, binding = _apply_override(fld, "Orders", fm)
    assert (entity, prop, binding) == ("Orders", "Region", "column")
    expr, qref, _ = _field_expression(fld, "Orders", fm)
    assert "Column" in expr and "Measure" not in expr
    assert qref == "Orders.Region"


def test_apply_override_keeps_aggregation_pill_aggregation():
    # a SUM([Sales]) pill in the field_map keeps its aggregation (entity corrected only) -- the
    # documented invariant the change must not disturb
    fld = _ir_field("Sales", "aggregation", aggregation="Sum")
    fm = {"Sales": {"entity": "Orders", "property": "Sales"}}
    entity, prop, binding = _apply_override(fld, "Orders", fm)
    assert (entity, prop, binding) == ("Orders", "Sales", "aggregation")
    expr, _, _ = _field_expression(fld, "Orders", fm)
    assert "Aggregation" in expr


def test_field_expression_recovers_derivation_aggregation_on_column_rebind():
    # A VALUE pill carrying a Tableau aggregation in ``derivation`` (a calc measure materialised as a
    # model column, so ``_apply_override`` flips measure->column) must still AGGREGATE -- a bare column
    # in a card/KPI value well with ``summarizeBy: none`` renders a Power BI error visual. The source
    # AVG must survive as AVERAGE(column), not collapse to an un-aggregated column. (sf-npo Intake:
    # "Avg. Days to Close Inbound Referrals" KPI card broke exactly this way.)
    fld = {"caption": "Days to Close", "kind": "value", "role": "measure", "is_calc": True,
           "derivation": "Avg", "aggregation": None, "datatype": "integer",
           "entity": "_Measures", "property": "Days to Close", "binding": "measure"}
    fm = {"Days to Close": {"entity": "Case", "property": "Days to Close"}}
    entity, prop, binding = _apply_override(fld, "Sheet1", fm)
    assert (entity, prop, binding) == ("Case", "Days to Close", "column")
    expr, qref, nref = _field_expression(fld, "Sheet1", fm)
    assert "Aggregation" in expr and "Column" in expr["Aggregation"]["Expression"]
    assert expr["Aggregation"]["Function"] == 1  # Average
    assert qref == "Avg(Case.Days to Close)"
    assert nref == "Avg of Days to Close"


def test_field_expression_skips_derivation_aggregation_on_non_numeric_column():
    # Guard: a non-numeric column must NOT be wrapped in a numeric aggregation (that itself errors) --
    # mirror the resolve-time numeric guard so the recovery stays fail-closed.
    fld = {"caption": "Segment", "kind": "value", "role": "measure", "is_calc": True,
           "derivation": "Sum", "aggregation": None, "datatype": "string",
           "entity": "_Measures", "property": "Segment", "binding": "measure"}
    fm = {"Segment": {"entity": "Orders", "property": "Segment"}}
    expr, qref, _ = _field_expression(fld, "Orders", fm)
    assert "Column" in expr and "Aggregation" not in expr
    assert qref == "Orders.Segment"


def test_apply_override_keeps_plain_column_pill_column():
    fld = _ir_field("Category", "column")
    fm = {"Category": {"entity": "Orders", "property": "Category"}}
    _, _, binding = _apply_override(fld, "Orders", fm)
    assert binding == "column"


def test_apply_override_measure_ref_not_in_field_map_stays_measure():
    # the zero-regression guard: a genuine _Measures ref (row-count / measure_binding) whose caption
    # is NOT in the columns-only field_map is untouched -- it must still emit a {"Measure"} expr
    fld = _ir_field("count orders", "measure", entity="_Measures")
    fm = {"Sales": {"entity": "Orders", "property": "Sales"}}
    entity, prop, binding = _apply_override(fld, "Orders", fm)
    assert (entity, prop, binding) == ("_Measures", "count orders", "measure")
    expr, _, _ = _field_expression(fld, "Orders", fm)
    assert "Measure" in expr and "Column" not in expr


def test_apply_override_explicit_field_map_binding_wins():
    # a producer that DOES stamp an explicit binding is honoured verbatim (guards the ``or`` path)
    fld = _ir_field("Region", "measure")
    fm = {"Region": {"entity": "Orders", "property": "Region", "binding": "column"}}
    _, _, binding = _apply_override(fld, "Orders", fm)
    assert binding == "column"


def test_apply_override_column_rebound_survives_model_table_clobber():
    # THE Choose-Date regression: a calc DIMENSION the model materialised into its OWN table (a
    # field-parameter axis lands in 'Choose Date'[Choose Date]) is stamped ``column_rebound`` by
    # ``_resolve_field``. The ``model_table`` fallback must NOT re-pin it onto the sheet's fact and
    # dangle Sheet1[Choose Date] -- the stamp makes the manifest binding authoritative.
    fld = _ir_field("Choose Date", "column", entity="Choose Date")
    fld["column_rebound"] = True
    entity, prop, binding = _apply_override(fld, "Sheet1", {})
    assert (entity, prop, binding) == ("Choose Date", "Choose Date", "column")
    # even a field_map entry for the caption cannot pull it back (guard returns before field_map)
    fm = {"Choose Date": {"entity": "Sheet1", "property": "Choose Date"}}
    assert _apply_override(fld, "Sheet1", fm) == ("Choose Date", "Choose Date", "column")


def test_apply_override_unstamped_column_still_takes_model_table_fallback():
    # zero-regression companion: an ordinary column pill NOT stamped ``column_rebound`` still takes
    # the ``model_table`` fallback (entity corrected to the sheet's model table) exactly as before,
    # so the fail-closed stamp changes nothing for a field with no manifest hit.
    fld = _ir_field("Widget", "column", entity="sqlproxy")
    assert _apply_override(fld, "Sheet1", {}) == ("Sheet1", "Widget", "column")


def test_role_projections_skips_empty_and_quotes_only_spacer_fields():
    # R2 render fix: a Tableau degenerate spacer calc named "" (formula "") resolves to an EMPTY
    # property and could only form a dangling ``Entity[""]`` reference, which errors the whole
    # visual at render. ``_role_projections`` skips such a field; real fields are unaffected.
    used = set()
    fields = [
        _ir_field("Category", "column", prop="Category"),  # real column -> keeps its projection
        _ir_field("", "column", prop=""),                  # empty-property spacer -> skipped
        _ir_field("spacer", "column", prop='""'),          # quotes-only property -> skipped
    ]
    out = _role_projections(fields, "Orders", {}, used)
    assert len(out) == 1
    assert out[0]["queryRef"] == "Orders.Category"


def test_role_projections_keeps_all_real_fields():
    # zero-regression: a field list with no degenerate spacer emits one projection per field.
    used = set()
    fields = [
        _ir_field("Category", "column", prop="Category"),
        _ir_field("Region", "column", prop="Region"),
    ]
    out = _role_projections(fields, "Orders", {}, used)
    assert [p["queryRef"] for p in out] == ["Orders.Category", "Orders.Region"]


def test_caption_fallback_warning_cleared_when_field_map_confirms_binding():
    # workbook WITHOUT a <datasources> metadata tree -> Sales + Category fall back to caption
    wb = ("<?xml version='1.0' encoding='utf-8' ?>\n<workbook><worksheets>"
          + _worksheet("Bare", "Bar",
                       rows="[federated.abc].[sum:Sales:qk]",
                       cols="[federated.abc].[none:Category:nk]",
                       deps_extra=_INST)
          + "</worksheets></workbook>")
    # the model build's metadata-confirmed naming (field_map) covers Sales but not Category
    fm = {"Sales": {"entity": "Orders", "property": "Sales", "binding": "aggregation"}}
    res = migrate_twb_to_pbir(wb, dataset_name="Superstore", field_map=fm)
    reasons = [w["reason"] for w in res["warnings"]]
    # Sales is model-confirmed -> its stale caption-fallback advisory is gone
    assert not any("'Sales' bound by caption fallback" in r for r in reasons)
    # Category is NOT in field_map -> its caption-fallback advisory persists (warn-never-wrong)
    assert any("'Category' bound by caption fallback" in r for r in reasons)
    # the emitted Sales projection is bound to the model table the field_map named
    blob = "\n".join(res["parts"].values())
    assert '"Entity": "Orders"' in blob and '"Property": "Sales"' in blob


# -- calc-dimension crosstab: stays a matrix, binds to the model column (Fix 1 + column_binding) --
# Two calculated fields used as discrete DIMENSIONS on both axes of a Text crosstab. Before the fix
# every calc pill was forced into the measure well, so ``_visual_type`` saw zero dimensions and
# collapsed the crosstab into a single ``card`` (axes dropped). Now a calc dimension binds to its
# real model column and lands in the category well, so the crosstab rebuilds as a matrix.
_CALC_DIM_COHORT = (
    "<column caption='Cohort' datatype='string' name='[Calculation_CO]' role='dimension' type='nominal'>"
    "<calculation class='tableau' formula='IF [Sales] &gt; 100 THEN &quot;Hi&quot; ELSE &quot;Lo&quot; END' />"
    "</column>"
    "<column-instance column='[Calculation_CO]' derivation='None' name='[none:Calculation_CO:nk]' pivot='key' type='nominal' />"
)
_CALC_DIM_SEGMENT = (
    "<column caption='Segment' datatype='string' name='[Calculation_SG]' role='dimension' type='nominal'>"
    "<calculation class='tableau' formula='IF [Profit] &gt; 0 THEN &quot;Win&quot; ELSE &quot;Loss&quot; END' />"
    "</column>"
    "<column-instance column='[Calculation_SG]' derivation='None' name='[none:Calculation_SG:nk]' pivot='key' type='nominal' />"
)


def _calc_dim_crosstab_workbook():
    enc = "<encodings><text column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    ws = _worksheet("Cross", "Text",
                    rows="[federated.abc].[none:Calculation_CO:nk]",
                    cols="[federated.abc].[none:Calculation_SG:nk]",
                    deps_extra=_INST + _CALC_DIM_COHORT + _CALC_DIM_SEGMENT, encodings=enc)
    return _workbook(ws)


def _matrix_state(res):
    vparts = {k: json.loads(v) for k, v in res["parts"].items() if k.endswith("visual.json")}
    return list(vparts.values())[0]["visual"]["query"]["queryState"]


def test_calc_dimension_crosstab_binds_to_model_columns_and_survives_model_table():
    # WITH the model-confirmed manifest each calc dim binds to its OWN model table+column; passing a
    # distinct fact ``model_table`` proves the ``column_rebound`` stamp protects the binding from the
    # clobber end-to-end (Cohort stays DimCohort[Cohort], never Sheet1[Cohort]).
    wb = _calc_dim_crosstab_workbook()
    cb = {"columns": {
        "Cohort": {"table": "DimCohort", "column": "Cohort"},
        "Segment": {"table": "DimSegment", "column": "Segment"},
    }}
    res = migrate_twb_to_pbir(wb, dataset_name="Superstore", model_table="Sheet1", column_binding=cb)
    assert res["ir"]["worksheets"][0]["visual_type"] == "matrix"
    state = _matrix_state(res)
    assert set(state) == {"Rows", "Columns", "Values"}
    rows_field = state["Rows"]["projections"][0]["field"]["Column"]
    cols_field = state["Columns"]["projections"][0]["field"]["Column"]
    assert rows_field["Property"] == "Cohort"
    assert rows_field["Expression"]["SourceRef"]["Entity"] == "DimCohort"
    assert cols_field["Property"] == "Segment"
    assert cols_field["Expression"]["SourceRef"]["Entity"] == "DimSegment"
    # the SUM(Sales) pill is the matrix value (aggregation over the fact) -- the calc dims are the
    # axes, so nothing collapsed into the value well and neither dim was clobbered onto the fact
    val_field = state["Values"]["projections"][0]["field"]
    assert val_field["Aggregation"]["Expression"]["Column"]["Property"] == "Sales_Amount"


def test_calc_dimension_crosstab_stays_matrix_without_column_binding():
    # Fix 1 is robust WITHOUT the manifest: a calc dimension still resolves as a category (caption
    # fallback + warning), so the crosstab is a matrix -- never a card -- even when no column_binding
    # is supplied. Binding to the real column is the manifest's job; keeping the axes is the fix's.
    wb = _calc_dim_crosstab_workbook()
    res = migrate_twb_to_pbir(wb, dataset_name="Superstore")
    assert res["ir"]["worksheets"][0]["visual_type"] == "matrix"
    state = _matrix_state(res)
    assert set(state) == {"Rows", "Columns", "Values"}
    # the axes carry the calc dimensions (as categories), not a single collapsed value well
    assert state["Rows"]["projections"][0]["field"]["Column"]["Property"] == "Cohort"
    assert state["Columns"]["projections"][0]["field"]["Column"]["Property"] == "Segment"


# -- PBIR report structure -----------------------------------------------------
def test_emitted_pbir_has_required_report_scaffold():
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    parts = migrate_twb_to_pbir(_workbook(ws), dataset_name="Superstore",
                                report_name="Superstore Report")["parts"]
    assert "definition.pbir" in parts
    pbir = json.loads(parts["definition.pbir"])
    assert pbir["datasetReference"]["byPath"]["path"] == "../Superstore.SemanticModel"
    for required in ("definition/version.json", "definition/report.json",
                     "definition/pages/pages.json", ".platform"):
        assert required in parts
    report = json.loads(parts["definition/report.json"])
    assert {"layoutOptimization", "themeCollection"} <= set(report)
    pages = json.loads(parts["definition/pages/pages.json"])
    assert len(pages["pageOrder"]) == 1
    assert pages["activePageName"] == pages["pageOrder"][0]


def test_dashboard_zone_scales_within_page_bounds_and_one_page_per_dashboard():
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    dash = """
    <dashboard name='Overview'>
      <size maxheight='800' maxwidth='1200' />
      <zones>
        <zone h='100000' w='100000' x='0' y='0'>
          <zone h='90000' w='90000' x='5000' y='5000' name='Sales by Category' id='4' />
        </zone>
      </zones>
    </dashboard>"""
    parts = emit_pbir(parse_twb(_workbook(ws, dash)))
    page_jsons = [k for k in parts if k.endswith("page.json")]
    assert len(page_jsons) == 1
    # §13 geometry: the page adopts the dashboard's real <size> (1200x800), not the fixed
    # 1280x720 default; the placed zone scales within those real page bounds.
    page = json.loads(parts[page_jsons[0]])
    assert (page["width"], page["height"]) == (1200, 800)
    pos = list(_visual_parts(parts).values())[0]["position"]
    assert 0 <= pos["x"] and pos["x"] + pos["width"] <= page["width"]
    assert 0 <= pos["y"] and pos["y"] + pos["height"] <= page["height"]


def test_orphan_worksheet_gets_its_own_page():
    # two worksheets, a dashboard that places only one of them
    ws1 = _worksheet("Placed", "Bar", "[federated.abc].[sum:Sales:qk]",
                     "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    ws2 = _worksheet("Orphan", "Bar", "[federated.abc].[sum:Profit:qk]",
                     "[federated.abc].[none:Region:nk]", deps_extra=_INST)
    dash = ("<dashboard name='D'><zones>"
            "<zone h='1000' w='1000' x='0' y='0'>"
            "<zone h='900' w='900' x='50' y='50' name='Placed' id='2' /></zone>"
            "</zones></dashboard>")
    parts = emit_pbir(parse_twb(_workbook(ws1 + ws2, dash)))
    display_names = {json.loads(v)["displayName"]
                     for k, v in parts.items() if k.endswith("page.json")}
    assert "D" in display_names         # dashboard page
    assert "Orphan" in display_names    # orphan worksheet page
    assert "Placed" not in display_names  # placed worksheet is NOT given its own page


def test_dashboard_device_layouts_do_not_duplicate_worksheet_visuals():
    # A <devicelayouts> section holds phone/tablet re-arrangements of the SAME worksheet zones.
    # Walking every <zone> would emit each worksheet twice (overlapping); only the primary layout
    # is faithful, so device-layout zones must be ignored.
    ws1 = _worksheet("WsA", "Bar", "[federated.abc].[sum:Sales:qk]",
                     "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    ws2 = _worksheet("WsB", "Bar", "[federated.abc].[sum:Profit:qk]",
                     "[federated.abc].[none:Region:nk]", deps_extra=_INST)
    inner = ("<zone h='100000' w='100000' x='0' y='0'>"
             "<zone h='45000' w='90000' x='5000' y='5000' name='WsA' id='2' />"
             "<zone h='45000' w='90000' x='5000' y='55000' name='WsB' id='3' /></zone>")
    dash = ("<dashboard name='D'>"
            "<size maxheight='800' maxwidth='1200' />"
            "<zones>" + inner + "</zones>"
            "<devicelayouts><devicelayout name='Phone'>"
            "<size sizing-mode='vscroll' maxheight='700' maxwidth='350' />"
            "<zones>" + inner + "</zones>"
            "</devicelayout></devicelayouts>"
            "</dashboard>")
    parts = emit_pbir(parse_twb(_workbook(ws1 + ws2, dash)))
    mains = [v for v in _visual_parts(parts).values()
             if v["visual"]["visualType"] != "slicer"]
    assert len(mains) == 2  # one per worksheet, NOT four (no device-layout duplicates)
    refs = sorted(p["queryRef"]
                  for v in mains
                  for st in _query_state(v).values()
                  for p in st["projections"])
    assert refs == ["Orders.Category", "Orders.Region",
                    "Sum(Orders.Profit)", "Sum(Orders.Sales_Amount)"]


def test_dashboard_page_surfaces_worksheet_filter_slicers_deduped():
    # a dashboard page carries a slicer for each filter the author SHOWED as a dashboard filter card
    # (a <zone type-v2='filter'>), deduped across worksheets: Region + State are both shown on the
    # dashboard (two sheets reference Region, one also State) -> exactly two distinct slicers (Region
    # once, State once), alongside the two chart visuals.
    f_region = ("<filter class='categorical' column='[federated.abc].[none:Region:nk]'>"
                "<groupfilter function='member' level='[none:Region:nk]' /></filter>")
    f_state = ("<filter class='categorical' column='[federated.abc].[none:State:nk]'>"
               "<groupfilter function='member' level='[none:State:nk]' /></filter>")
    ws1 = _worksheet("SalesWs", "Bar", "[federated.abc].[sum:Sales:qk]",
                     "[federated.abc].[none:Category:nk]",
                     deps_extra=_INST, filters=f_region + f_state)
    ws2 = _worksheet("ProfitWs", "Bar", "[federated.abc].[sum:Profit:qk]",
                     "[federated.abc].[none:Region:nk]",
                     deps_extra=_INST, filters=f_region)
    inner = ("<zone h='100000' w='100000' x='0' y='0'>"
             "<zone h='45000' w='90000' x='5000' y='5000' name='SalesWs' id='2' />"
             "<zone h='45000' w='90000' x='5000' y='55000' name='ProfitWs' id='3' />"
             "<zone name='SalesWs' param='[federated.abc].[none:Region:nk]' type-v2='filter' "
             "h='6000' w='20000' x='5000' y='92000' id='20' />"
             "<zone name='SalesWs' param='[federated.abc].[none:State:nk]' type-v2='filter' "
             "h='6000' w='20000' x='30000' y='92000' id='21' /></zone>")
    dash = ("<dashboard name='D'><size maxheight='800' maxwidth='1200' />"
            "<zones>" + inner + "</zones></dashboard>")
    parts = emit_pbir(parse_twb(_workbook(ws1 + ws2, dash)))
    # all visuals land on the single dashboard page
    assert len([k for k in parts if k.endswith("page.json")]) == 1
    slicer_props = sorted(
        v["visual"]["query"]["queryState"]["Values"]["projections"][0]["field"]["Column"]["Property"]
        for v in _visual_parts(parts).values() if v["visual"]["visualType"] == "slicer")
    assert slicer_props == ["Region", "State"]  # deduped: Region once despite two sheets


def test_unshown_dashboard_filter_does_not_fabricate_a_slicer():
    # Faithful contract (warn-never-wrong): a worksheet filter the author did NOT expose as a
    # dashboard filter card -- e.g. a single-member scope include that merely narrows one sheet to a
    # region -- must NOT fabricate a page slicer the dashboard never had. With no <zone
    # type-v2='filter'> on the dashboard, the page carries zero slicers (the chart visuals remain).
    filt = ("<filter class='categorical' column='[federated.abc].[none:Region:nk]'>"
            "<groupfilter function='member' member='&quot;West&quot;' /></filter>")
    ws1 = _worksheet("MapWs", "Bar", "[federated.abc].[sum:Sales:qk]",
                     "[federated.abc].[none:Category:nk]", deps_extra=_INST, filters=filt)
    ws2 = _worksheet("TrendWs", "Bar", "[federated.abc].[sum:Profit:qk]",
                     "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    inner = ("<zone h='100000' w='100000' x='0' y='0'>"
             "<zone h='45000' w='90000' x='5000' y='5000' name='MapWs' id='2' />"
             "<zone h='45000' w='90000' x='5000' y='55000' name='TrendWs' id='3' /></zone>")
    dash = ("<dashboard name='D'><size maxheight='800' maxwidth='1200' />"
            "<zones>" + inner + "</zones></dashboard>")
    parts = emit_pbir(parse_twb(_workbook(ws1 + ws2, dash)))
    slicers = [v for v in _visual_parts(parts).values()
               if v["visual"]["visualType"] == "slicer"]
    assert slicers == []
    mains = [v for v in _visual_parts(parts).values()
             if v["visual"]["visualType"] != "slicer"]
    assert len(mains) == 2  # the charts are still emitted -- only the fabricated slicer is gone
    # ...but NOT surfacing the filter must never mean DROPPING it. Tableau applies a worksheet
    # filter to that worksheet whether or not a card is shown, so the restriction moves onto the
    # visual itself. Without this the chart silently widens to every region and reports a number
    # the source workbook never showed. Only MapWs is filtered; TrendWs has no filter of its own.
    by_prop = {}
    for v in mains:
        conts = (v.get("filterConfig") or {}).get("filters") or []
        for c in conts:
            in_expr = c["filter"]["Where"][0]["Condition"]["In"]
            by_prop[c["field"]["Column"]["Property"]] = [
                r[0]["Literal"]["Value"] for r in in_expr["Values"]]
    assert by_prop == {"Region": ["'West'"]}
    assert sum(1 for v in mains if v.get("filterConfig")) == 1


def test_dashboard_filter_card_in_nested_container_is_still_surfaced_as_slicer():
    # A shown filter card can live INSIDE a (collapsible) layout container rather than at the top
    # level; the zone walk recurses, so a nested <zone type-v2='filter'> is still recognised and the
    # field becomes a slicer.
    f_region = ("<filter class='categorical' column='[federated.abc].[none:Region:nk]'>"
                "<groupfilter function='member' level='[none:Region:nk]' /></filter>")
    ws = _worksheet("Ws", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST, filters=f_region)
    inner = ("<zone h='100000' w='100000' x='0' y='0' type-v2='layout-basic'>"
             "<zone h='98000' w='98000' x='1000' y='1000' type-v2='layout-flow' param='vert'>"
             "<zone h='80000' w='90000' x='5000' y='5000' name='Ws' id='2' />"
             "<zone name='Ws' param='[federated.abc].[none:Region:nk]' type-v2='filter' "
             "h='6000' w='20000' x='5000' y='90000' id='20' /></zone></zone>")
    dash = ("<dashboard name='D'><size maxheight='800' maxwidth='1200' />"
            "<zones>" + inner + "</zones></dashboard>")
    parts = emit_pbir(parse_twb(_workbook(ws, dash)))
    slicer_props = sorted(
        v["visual"]["query"]["queryState"]["Values"]["projections"][0]["field"]["Column"]["Property"]
        for v in _visual_parts(parts).values() if v["visual"]["visualType"] == "slicer")
    assert slicer_props == ["Region"]



def test_duplicate_field_queryrefs_are_unique_per_visual():
    # same measure used as a value AND on color encoding
    enc = "<encodings><color column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    ws = _worksheet("Dup", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, encodings=enc)
    parts = emit_pbir(parse_twb(_workbook(ws)))
    state = _query_state(list(_visual_parts(parts).values())[0])
    refs = [p["queryRef"] for role in state.values() for p in role["projections"]]
    assert len(refs) == len(set(refs))  # all queryRefs unique within the visual


def test_dashboard_page_relies_on_default_cross_filter_no_interaction_overrides():
    # Tier-1 default cross-filter: Power BI cross-highlights/cross-filters every visual on a page
    # out of the box. The default is IMPLICIT in PBIR -- a page.json with no `visualInteractions`
    # override (and a report.json with no `defaultFilterActionIsDataFilter` flag) leaves every
    # source->target pair at its default, so the two charts + slicer interact automatically. This
    # locks that we never emit an interaction-disabling config that would silently break it.
    f_region = ("<filter class='categorical' column='[federated.abc].[none:Region:nk]'>"
                "<groupfilter function='member' level='[none:Region:nk]' /></filter>")
    ws1 = _worksheet("SalesWs", "Bar", "[federated.abc].[sum:Sales:qk]",
                     "[federated.abc].[none:Category:nk]", deps_extra=_INST, filters=f_region)
    ws2 = _worksheet("ProfitWs", "Bar", "[federated.abc].[sum:Profit:qk]",
                     "[federated.abc].[none:Region:nk]", deps_extra=_INST)
    # Region is shown as a dashboard filter card -> it surfaces as a slicer that cross-filters both charts.
    inner = ("<zone h='100000' w='100000' x='0' y='0'>"
             "<zone h='45000' w='90000' x='5000' y='5000' name='SalesWs' id='2' />"
             "<zone h='45000' w='90000' x='5000' y='55000' name='ProfitWs' id='3' />"
             "<zone name='SalesWs' param='[federated.abc].[none:Region:nk]' type-v2='filter' "
             "h='6000' w='20000' x='5000' y='92000' id='20' /></zone>")
    dash = ("<dashboard name='D'><size maxheight='800' maxwidth='1200' />"
            "<zones>" + inner + "</zones></dashboard>")
    parts = emit_pbir(parse_twb(_workbook(ws1 + ws2, dash)))
    page_keys = [k for k in parts if k.endswith("page.json")]
    assert len(page_keys) == 1
    page = json.loads(parts[page_keys[0]])
    # no interaction override on the page -> default cross-highlight/cross-filter stays ON
    assert "visualInteractions" not in page
    # at least two main visuals (+ a slicer) coexist, so cross-filtering is meaningful
    vts = [v["visual"]["visualType"] for v in _visual_parts(parts).values()]
    assert len([t for t in vts if t != "slicer"]) >= 2
    assert "slicer" in vts
    # report-wide default is untouched (no forced data-filter flag)
    report = json.loads(parts["definition/report.json"])
    assert "defaultFilterActionIsDataFilter" not in report.get("settings", {})


def test_candidate_records_emitted_per_main_visual_with_fields_position_and_orientation_alt():
    # the image-oracle seam: every main visual gets an additive decision record carrying the
    # ranked Tier-1 candidate types (chosen first), a confidence, the read-only bound-field truth,
    # and the faithful position (incl. z / tabOrder for overlap / z-order analysis).
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    res = migrate_twb_to_pbir(_workbook(ws))
    recs = res["candidate_records"]
    assert len(recs) == 1
    r = recs[0]
    assert r["worksheet"] == "Sales by Category"
    assert r["visual_type"] == "clusteredColumnChart"
    assert r["candidates"] == ["clusteredColumnChart", "clusteredBarChart"]  # orientation alt
    assert r["confidence"] == "high" and r["hack"] is None
    assert r["fields"]["Category"] == ["Orders.Category"]
    assert r["fields"]["Y"] == ["Sum(Orders.Sales_Amount)"]
    assert {"x", "y", "z", "width", "height", "tabOrder"} <= set(r["position"])


def test_candidate_record_carries_hack_flag_and_alternatives_on_donut():
    # a non-standard composition (dual-axis pie/donut hack) is flagged + offered an alternative
    # type the oracle may switch to, at medium confidence -- the field truth is still read-only.
    res = migrate_twb_to_pbir(_workbook(_donut_worksheet()))
    rec = [r for r in res["candidate_records"] if r["visual_type"] == "donutChart"][0]
    assert rec["candidates"] == ["donutChart", "pieChart"]
    assert rec["confidence"] == "medium"
    assert rec["hack"] == "dual-axis pie/donut"
    assert "Category" in rec["fields"] and "Y" in rec["fields"]


def test_candidate_records_are_additive_and_do_not_alter_pbir_parts():
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    res = migrate_twb_to_pbir(_workbook(ws))
    assert res["candidate_records"]  # present on the return / IR
    # ... but nothing about the record is written into the PBIR definition itself
    blob = "\n".join(res["parts"].values())
    assert "candidate_records" not in blob
    assert not any("candidate" in path.lower() for path in res["parts"])
    assert res["ir"]["candidate_records"] == res["candidate_records"]


def test_candidate_record_field_aliases_map_emitted_ref_to_source_tableau_caption():
    # star-schema-remodel rename guard: per emitted ref the oracle reads in ``fields``, carry the
    # SOURCE Tableau caption so a NAME-based structural compare can see through the remodel
    # (Tableau ``Sales`` lands as the emitted ``Sum(Orders.Sales_Amount)``; ``Category`` as the
    # table-qualified ``Orders.Category``).
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    res = migrate_twb_to_pbir(_workbook(ws))
    r = res["candidate_records"][0]
    aliases = r["field_aliases"]
    assert aliases["Sum(Orders.Sales_Amount)"] == "Sales"
    assert aliases["Orders.Category"] == "Category"
    # keyed EXACTLY by the refs the oracle reads in ``fields`` (1:1 alignment, no stray keys)
    refs = {ref for role in r["fields"].values() for ref in role}
    assert set(aliases) <= refs


def test_field_aliases_never_written_into_emitted_pbir_parts():
    # the alias sidecar lives only on the candidate record, never in the emitted PBIR definition
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    res = migrate_twb_to_pbir(_workbook(ws))
    assert res["candidate_records"][0].get("field_aliases")  # present on the record
    blob = "\n".join(res["parts"].values())
    assert "field_aliases" not in blob


def test_field_alias_map_unit_maps_ref_to_caption_and_tolerates_no_model_table():
    # the helper maps every bound field's emitted ref -> its Tableau caption; with no model_table /
    # field_map it falls back to the field's own entity but still records the caption alias.
    from twb_to_pbir import _field_alias_map
    ws = {"name": "W",
          "rows": [{"caption": "Sales", "entity": "Q", "property": "Sales_Amount",
                    "binding": "aggregation", "aggregation": "Sum"}],
          "cols": [{"caption": "Order Date", "entity": "Q", "property": "Order_Date",
                    "binding": "column"}],
          "encodings": {"color": {"caption": "Segment", "entity": "Q", "property": "Segment",
                                  "binding": "column"}}}
    amap = _field_alias_map(ws, "Orders", None)
    assert amap["Sum(Orders.Sales_Amount)"] == "Sales"
    assert amap["Orders.Order_Date"] == "Order Date"
    assert amap["Orders.Segment"] == "Segment"


def test_field_alias_map_maps_star_schema_date_rebind_back_to_source_caption():
    # the headline ACME remodel: a continuous-date axis rebound to the marked Date dimension
    # emits ``Date.Date`` but the Tableau source is ``Order Date`` -- the alias resolves that exact
    # field-NAME divergence so a name-based structural compare reads the visual as faithful.
    from twb_to_pbir import _field_alias_map
    ws = {"name": "Line chart", "rows": [],
          "cols": [{"caption": "Order Date", "entity": "Date", "property": "Date",
                    "binding": "column", "date_rebound": True}],
          "encodings": {}}
    assert _field_alias_map(ws, "Orders", None) == {"Date.Date": "Order Date"}


# -- Spec 9a: card-collapse latent-dimension candidate rescue ------------------
def _mv_card(name, members, encodings_body=""):
    """A Measure-Values card (measure names on cols, Text marks) -- the exact path the six real
    ``multiRowCard`` collapses take. ``encodings_body`` adds the latent marks-card pills that survive
    the MV route (a <color> legend dim, a <lod> detail dim)."""
    text = "<text column='[federated.abc].[Multiple Values]' />"
    return _worksheet(name, "Text", rows="", cols="[federated.abc].[:Measure Names]",
                      deps_extra=_INST,
                      encodings=f"<encodings>{text}{encodings_body}</encodings>",
                      filters=_mv_filter(members))


def test_card_collapse_with_latent_legend_offers_pie_at_medium_confidence():
    # A pie whose slice category was demoted to Colour goes through the Measure-Values path and
    # card-collapses to a single big number; the latent legend dimension survives on the colour
    # encoding, so Spec 9a widens the candidate list to pie/donut at MEDIUM confidence -- the image
    # oracle can then rescue it. The DETERMINISTIC emit is unchanged (still a card).
    ws = _mv_card("Engagements by Stage", ["sum:Sales:qk"],
                  "<color column='[federated.abc].[none:Region:nk]' />")
    res = migrate_twb_to_pbir(_workbook(ws))
    rec = [r for r in res["candidate_records"] if r["worksheet"] == "Engagements by Stage"][0]
    assert rec["candidates"] == ["cardVisual", "pieChart", "donutChart"]
    assert rec["confidence"] == "medium"
    assert rec["hack"] == "latent-legend pie card-collapse"
    # deterministic emit untouched: the visual still renders as the collapsed card
    vt = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0]["visual"]["visualType"]
    assert vt == "cardVisual"


def test_card_collapse_with_latent_detail_and_two_measures_offers_scatter():
    # A scatter (two measures against each other, granularity dim on Detail) card-collapses; the
    # latent detail dimension + two real measures make it recoverable as a scatterChart at medium.
    ws = _mv_card("Score Distribution", ["sum:Sales:qk", "sum:Profit:qk"],
                  "<lod column='[federated.abc].[none:State:nk]' />")
    res = migrate_twb_to_pbir(_workbook(ws))
    rec = [r for r in res["candidate_records"] if r["worksheet"] == "Score Distribution"][0]
    assert rec["candidates"] == ["multiRowCard", "scatterChart"]
    assert rec["confidence"] == "medium"
    assert rec["hack"] == "latent-detail scatter card-collapse"


def test_genuine_kpi_card_keeps_single_high_confidence_candidate():
    # A real KPI tile row (measures only, NO latent dimension) must NOT be offered an alternate -- it
    # stays a single high-confidence multiRowCard so the oracle never second-guesses a true card.
    ws = _mv_card("KPIs", ["sum:Sales:qk", "sum:Profit:qk"])
    res = migrate_twb_to_pbir(_workbook(ws))
    rec = [r for r in res["candidate_records"] if r["worksheet"] == "KPIs"][0]
    assert rec["candidates"] == ["multiRowCard"]
    assert rec["confidence"] == "high"
    assert rec["hack"] is None


def test_card_latent_candidates_binned_calc_offers_histogram():
    # a continuous binned calc demoted into the value well (caption keeps the Tableau spelling
    # "Age Bins Label"; the emitted ref is underscore-sanitised) -> a histogram column/bar.
    ws = {"rows": [], "cols": [{"caption": "Age Bins Label", "kind": "value"}],
          "encodings": {}, "swap_controls": []}
    state = {"Values": {"projections": [{"queryRef": "Sum(Orders.Age_Bins_Label)"}]}}
    cands, hack = _card_latent_candidates(ws, state)
    assert cands == ["clusteredColumnChart", "clusteredBarChart"]
    assert hack == "binned-calc card-collapse"


def test_card_latent_candidates_field_param_dimension_swap_offers_bar():
    # the field-parameter dimension swap ("... by Dimension"): detected either from swap_controls or
    # the bound field caption -> a swapped-category column/bar.
    state = {"Values": {"projections": [{"queryRef": "Sum(Orders.Sales_Amount)"}]}}
    by_swap = {"rows": [], "cols": [], "encodings": {}, "swap_controls": [{"param_id": "p"}]}
    c1, h1 = _card_latent_candidates(by_swap, state)
    assert c1 == ["clusteredColumnChart", "clusteredBarChart"]
    assert h1 == "field-param dimension-swap card-collapse"
    by_caption = {"rows": [], "cols": [{"caption": "Show by Dimension", "kind": "value"}],
                  "encodings": {}, "swap_controls": []}
    c2, _ = _card_latent_candidates(by_caption, state)
    assert c2 == ["clusteredColumnChart", "clusteredBarChart"]


def test_card_latent_candidates_ignores_constant_spacer_measure():
    # a Tableau donut-ring "1" is a spacer constant, not a real measure -- excluding it leaves ONE
    # real measure beside a latent detail category, so the shape is a pie, NOT a two-measure scatter.
    ws = {"rows": [], "cols": [],
          "encodings": {"detail": {"caption": "Stage", "kind": "category"}}, "swap_controls": []}
    state = {"Values": {"projections": [{"queryRef": "Count(Orders.Engagements)"},
                                        {"queryRef": "_Measures.1"}]}}
    cands, hack = _card_latent_candidates(ws, state)
    assert cands == ["pieChart", "donutChart"]
    assert hack == "latent-legend pie card-collapse"


def test_card_latent_candidates_no_signal_returns_empty():
    ws = {"rows": [], "cols": [], "encodings": {}, "swap_controls": []}
    state = {"Values": {"projections": [{"queryRef": "Sum(Orders.Sales_Amount)"}]}}
    assert _card_latent_candidates(ws, state) == ([], None)
    assert _card_latent_candidates(None, state) == ([], None)


def test_candidate_plan_card_medium_only_with_latent_signal_and_non_card_unchanged():
    from twb_to_pbir import VT_CARD
    with_latent = {"rows": [], "cols": [],
                   "encodings": {"color": {"caption": "R", "kind": "category"}}, "swap_controls": []}
    one_meas = {"Values": {"projections": [{"queryRef": "Sum(Orders.X)"}]}}
    cands, conf, hack = _candidate_plan(VT_CARD, "card", ws=with_latent, state=one_meas)
    assert cands == ["card", "pieChart", "donutChart"] and conf == "medium"
    assert hack == "latent-legend pie card-collapse"
    no_latent = {"rows": [], "cols": [], "encodings": {}, "swap_controls": []}
    cands2, conf2, hack2 = _candidate_plan(VT_CARD, "card", ws=no_latent, state=one_meas)
    assert cands2 == ["card"] and conf2 == "high" and hack2 is None
    # a non-card visual is unaffected by ws/state (existing orientation-alt behaviour preserved)
    cands3, conf3, _ = _candidate_plan("bar", "clusteredColumnChart", ws=None, state=None)
    assert cands3 == ["clusteredColumnChart", "clusteredBarChart"] and conf3 == "high"


def test_parse_accepts_utf8_bom_bytes():
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    raw = ("\ufeff" + _workbook(ws)).encode("utf-8-sig")
    ir = parse_twb(raw)
    assert ir["worksheets"][0]["visual_type"] == "column"


def test_visual_containers_have_required_pbir_fields():
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    parts = emit_pbir(parse_twb(_workbook(ws)))
    for vj in _visual_parts(parts).values():
        assert {"$schema", "name", "position"} <= set(vj)
        assert {"x", "y", "width", "height"} <= set(vj["position"])
        assert "visualType" in vj["visual"]


# -- conservative heuristic: ambiguous / non-bar marks -> unsupported ----------
def test_gantt_mark_is_unsupported():
    ws = _worksheet("Timeline", "Gantt",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="[federated.abc].[sum:Sales:qk]",
                    deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "unsupported"
    assert any("Gantt" in x["reason"] for x in ir["warnings"])
    assert _visual_parts(emit_pbir(ir)) == {}


def test_bar_with_measures_on_both_axes_and_no_dimension_is_card():
    # measure on rows AND cols, no dimension -> a multi-row card (two big numbers), not a chart
    ws = _worksheet("KPIs", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[sum:Profit:qk]",
                    deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "card"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "multiRowCard"
    assert len(_query_state(vis)["Values"]["projections"]) == 2


def test_color_dimension_encoding_populates_series_role():
    enc = "<encodings><color column='[federated.abc].[none:Region:nk]' /></encodings>"
    ws = _worksheet("Stacked", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, encodings=enc)
    state = _query_state(list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0])
    assert "Series" in state
    assert (state["Series"]["projections"][0]["field"]["Column"]["Property"]) == "Region"
    assert (state["Category"]["projections"][0]["field"]["Column"]["Property"]) == "Category"


def test_color_dimension_on_bar_emits_stacked_not_clustered():
    # Tableau stacks a colour-legend bar/column by default ("Stack marks" on); the rebuild must
    # emit Power BI's STACKED variant -- the unqualified columnChart / barChart -- not the
    # side-by-side clusteredColumnChart / clusteredBarChart. (stacked{Column,Bar}Chart are NOT
    # valid PBIR types; Power BI spells stacked as the unqualified name.)
    enc = "<encodings><color column='[federated.abc].[none:Region:nk]' /></encodings>"
    # dimension on COLUMNS, measure on rows -> vertical column chart, stacked by the colour legend
    col_ws = _worksheet("Stacked Cols", "Bar",
                        rows="[federated.abc].[sum:Sales:qk]",
                        cols="[federated.abc].[none:Category:nk]",
                        deps_extra=_INST, encodings=enc)
    cv = list(_visual_parts(emit_pbir(parse_twb(_workbook(col_ws)))).values())[0]
    assert cv["visual"]["visualType"] == "columnChart"
    assert "Series" in _query_state(cv)
    # dimension on ROWS, measure on cols -> horizontal bar chart, stacked
    bar_ws = _worksheet("Stacked Bars", "Bar",
                        rows="[federated.abc].[none:Category:nk]",
                        cols="[federated.abc].[sum:Sales:qk]",
                        deps_extra=_INST, encodings=enc)
    bv = list(_visual_parts(emit_pbir(parse_twb(_workbook(bar_ws)))).values())[0]
    assert bv["visual"]["visualType"] == "barChart"


def test_bar_without_series_stays_clustered():
    # no colour-legend dimension -> nothing to stack -> the default clustered* chart is kept
    ws = _worksheet("Plain Cols", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    vis = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0]
    assert vis["visual"]["visualType"] == "clusteredColumnChart"
    assert "Series" not in _query_state(vis)


def test_color_dimension_on_area_emits_stacked_area():
    # Tableau stacks a colour-legend AREA chart by default (the same "Stack marks" default as bars);
    # Power BI's plain areaChart OVERLAPS the bands, so the faithful rebuild is stackedAreaChart.
    enc = "<encodings><color column='[federated.abc].[none:Region:nk]' /></encodings>"
    ws = _worksheet("Stacked Area", "Area",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, encodings=enc)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "area"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "stackedAreaChart"
    state = _query_state(vis)
    assert state["Series"]["projections"][0]["field"]["Column"]["Property"] == "Region"


def test_area_without_series_stays_plain_area():
    # no colour-legend dimension -> nothing to stack -> the plain overlapping areaChart is kept
    ws = _worksheet("Plain Area", "Area",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    vis = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0]
    assert vis["visual"]["visualType"] == "areaChart"
    assert "Series" not in _query_state(vis)


def test_color_dimension_on_combo_emits_stacked_column_combo():
    # A dual-axis combo whose COLUMN family carries a colour-legend dimension stacks those columns
    # by default in Tableau -> the faithful Power BI target is lineStackedColumnComboChart. The
    # colour encoding lives on the primary (first) pane, which drives the worksheet's Series role.
    panes = (
        "<panes>"
        "<pane><mark class='Bar' />"
        "<encodings><color column='[federated.abc].[none:Region:nk]' /></encodings></pane>"
        "<pane id='1' y-axis-name='[federated.abc].[sum:Sales:qk]'>"
        "<mark class='Bar' /></pane>"
        "<pane id='2' y-index='1' y-axis-name='[federated.abc].[sum:Profit:qk]'>"
        "<mark class='Line' /></pane>"
        "</panes>")
    ws = _combo_worksheet(
        "Combo Stacked",
        rows="([federated.abc].[sum:Sales:qk] + [federated.abc].[sum:Profit:qk])",
        cols="[federated.abc].[mn:Order Date:ok]",
        panes=panes, deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "combo"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "lineStackedColumnComboChart"
    state = _query_state(vis)
    assert state["Series"]["projections"][0]["field"]["Column"]["Property"] == "Region"
    assert "Y" in state and "Y2" in state


# -- native 100%-stacked (colour-legend percent-of-total) ----------------------
# A colour-legend bar/column whose measure carries a "Percent of Total" quick table
# calc addressed across the category axis is a within-bar percent (each bar spans
# 0-100%). Power BI has a native chart type for exactly this -- emit it with the RAW
# aggregate on Y (no Visual Calculation) and let PBI normalise each bar's series to
# 100%, matching Tableau by documented behaviour.
_PCTO_INST = (
    "<column-instance column='[Profit]' derivation='Sum' name='[pcto:sum:Profit:qk]' "
    "pivot='key' type='quantitative'>"
    "<table-calc ordering-type='{ordering}' type='PctTotal' /></column-instance>")
_COLOR_CAT = "<encodings><color column='[federated.abc].[none:Category:nk]' /></encodings>"


def _emit_with_table_calcs(ws):
    from workbook_table_calcs import extract_table_calc_usages
    wb = _workbook(ws)
    ir = parse_twb(wb)
    return ir, emit_pbir(ir, table_calc_usages=extract_table_calc_usages(wb))


def test_pct_of_total_color_bar_emits_native_hundred_percent_stacked():
    # dimension on ROWS, percent-of-total measure on cols, colour legend -> horizontal
    # 100%-stacked bar. Addressing runs down the Rows (category) axis.
    ws = _worksheet("Pct Bar", "Bar",
                    rows="[federated.abc].[none:Region:nk]",
                    cols="[federated.abc].[pcto:sum:Profit:qk]",
                    deps_extra=_INST + _PCTO_INST.format(ordering="Rows"),
                    encodings=_COLOR_CAT)
    _ir, parts = _emit_with_table_calcs(ws)
    vis = list(_visual_parts(parts).values())[0]
    assert vis["visual"]["visualType"] == "hundredPercentStackedBarChart"
    state = _query_state(vis)
    assert state["Series"]["projections"][0]["field"]["Column"]["Property"] == "Category"
    # RAW aggregate stays on Y -- exactly one projection, no NativeVisualCalculation, not hidden
    yproj = state["Y"]["projections"]
    assert len(yproj) == 1
    assert "NativeVisualCalculation" not in yproj[0]["field"]
    assert not yproj[0].get("hidden")


def test_pct_of_total_color_column_emits_native_hundred_percent_stacked():
    # dimension on COLS, percent-of-total measure on rows, colour legend -> vertical
    # 100%-stacked column. Addressing runs across the Columns (category) axis.
    ws = _worksheet("Pct Col", "Bar",
                    rows="[federated.abc].[pcto:sum:Profit:qk]",
                    cols="[federated.abc].[none:Region:nk]",
                    deps_extra=_INST + _PCTO_INST.format(ordering="Columns"),
                    encodings=_COLOR_CAT)
    _ir, parts = _emit_with_table_calcs(ws)
    vis = list(_visual_parts(parts).values())[0]
    assert vis["visual"]["visualType"] == "hundredPercentStackedColumnChart"
    yproj = _query_state(vis)["Y"]["projections"]
    assert len(yproj) == 1 and "NativeVisualCalculation" not in yproj[0]["field"]


def test_non_pcttotal_table_calc_with_color_stays_stacked():
    # a colour-legend bar whose table calc is NOT percent-of-total (e.g. running sum)
    # must NOT be reinterpreted as a 100%-stacked chart -> plain stacked barChart.
    run_inst = (
        "<column-instance column='[Profit]' derivation='Sum' name='[rsum:sum:Profit:qk]' "
        "pivot='key' type='quantitative'>"
        "<table-calc ordering-type='Rows' type='RunningSum' /></column-instance>")
    ws = _worksheet("Run Bar", "Bar",
                    rows="[federated.abc].[none:Region:nk]",
                    cols="[federated.abc].[rsum:sum:Profit:qk]",
                    deps_extra=_INST + run_inst, encodings=_COLOR_CAT)
    _ir, parts = _emit_with_table_calcs(ws)
    vis = list(_visual_parts(parts).values())[0]
    assert vis["visual"]["visualType"] == "barChart"


def test_pct_of_total_without_series_not_native():
    # percent-of-total measure but NO colour legend -> nothing to stack -> the native
    # 100%-stacked type requires a Series, so it stays the default clustered chart.
    ws = _worksheet("Pct NoColor", "Bar",
                    rows="[federated.abc].[none:Region:nk]",
                    cols="[federated.abc].[pcto:sum:Profit:qk]",
                    deps_extra=_INST + _PCTO_INST.format(ordering="Rows"))
    _ir, parts = _emit_with_table_calcs(ws)
    vis = list(_visual_parts(parts).values())[0]
    assert vis["visual"]["visualType"] == "clusteredBarChart"
    assert "Series" not in _query_state(vis)


# -- measure-trellis fan-out (N '+'-concatenated distinct measures) ------------
# Tableau lays several measures side by side by concatenating separate pills with
# '+' on one shelf, drawing one pane per measure. Power BI has no native
# multi-measure trellis (a clustered chart with 2+ Y renders GROUPED bars on one
# axis), so the faithful rebuild is N side-by-side single-measure charts sharing
# a category axis. See _detect_measure_trellis / _emit_measure_trellis.
def _bool_show(objs, key):
    return objs[key][0]["properties"]["show"]["expr"]["Literal"]["Value"]


def test_measure_trellis_fans_out_into_side_by_side_charts():
    # two DISTINCT measures '+'-concatenated on cols + a dimension on rows, no
    # colour legend -> fan into 2 side-by-side bar charts on a shared category axis.
    ws = _worksheet("Trellis", "Bar",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="([federated.abc].[sum:Sales:qk] + [federated.abc].[sum:Profit:qk])",
                    deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["uses_measure_values"] is False
    vis = list(_visual_parts(emit_pbir(ir)).values())
    assert len(vis) == 2  # one chart per measure, not a single grouped clustered bar
    # each fanned chart carries exactly ONE (distinct) measure on Y
    ys = []
    for v in vis:
        yq = _query_state(v)["Y"]["projections"]
        assert len(yq) == 1
        ys.append(yq[0]["field"]["Aggregation"]["Expression"]["Column"]["Property"])
    assert ys == ["Sales_Amount", "Profit"]
    first, rest = vis[0], vis[1:]
    # the FIRST chart shows the category axis (row labels appear once, on the left);
    # the value axis is hidden on ALL (data labels carry the numbers -> compact strip)
    assert _bool_show(first["visual"]["objects"], "categoryAxis") == "true"
    assert _bool_show(first["visual"]["objects"], "valueAxis") == "false"
    for v in rest:
        assert _bool_show(v["visual"]["objects"], "categoryAxis") == "false"
        assert _bool_show(v["visual"]["objects"], "valueAxis") == "false"
    # geometry: N+1 logical columns (label gutter + one band per measure); chart 0
    # spans gutter+first band (width 2u), later charts a single band (width u),
    # laid left-to-right with no overlap and a shared height.
    xs = [v["position"]["x"] for v in vis]
    assert xs == sorted(xs)
    assert first["position"]["width"] > rest[0]["position"]["width"]
    assert abs(first["position"]["width"] - 2 * rest[0]["position"]["width"]) < 1.0
    assert rest[0]["position"]["x"] >= first["position"]["x"] + first["position"]["width"] - 1.0
    assert all(v["position"]["height"] == first["position"]["height"] for v in rest)
    # the fan-out is disclosed (Power BI has no native multi-measure trellis)
    assert any("measure-trellis" in w["reason"] for w in ir["warnings"])


def test_single_measure_bar_is_not_a_trellis():
    # exactly one measure -> no fan-out; the existing single clustered chart is kept.
    ws = _worksheet("One Measure", "Bar",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="[federated.abc].[sum:Sales:qk]",
                    deps_extra=_INST)
    vis = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())
    assert len(vis) == 1
    assert vis[0]["visual"]["visualType"] == "clusteredBarChart"


def test_detect_measure_trellis_guards():
    from twb_to_pbir import _detect_measure_trellis
    p = {"field": {"Measure": {"Property": "X"}}}
    c = {"field": {"Column": {"Property": "D"}}}
    fires = {"visual_type": "bar", "uses_measure_values": False}
    state = {"Y": {"projections": [p, p]}, "Category": {"projections": [c]}}
    # fires on the canonical shape: bar, 2+ Y, 1+ Category, no series/MV/small-multiple
    assert _detect_measure_trellis(fires, state) == [p, p]
    assert _detect_measure_trellis({"visual_type": "column", "uses_measure_values": False},
                                   state) == [p, p]
    # a single Y is not a trellis
    assert _detect_measure_trellis(fires, {"Y": {"projections": [p]},
                                           "Category": {"projections": [c]}}) is None
    # no Category axis -> not a trellis
    assert _detect_measure_trellis(fires, {"Y": {"projections": [p, p]}}) is None
    # Measure Values shelf is the grouped/series idiom (one shared axis), never a fan-out
    assert _detect_measure_trellis({"visual_type": "bar", "uses_measure_values": True},
                                   state) is None
    # a colour-legend Series is a genuine grouped/stacked chart
    ser = dict(state, Series={"projections": [c]})
    assert _detect_measure_trellis(fires, ser) is None
    # an existing native small-multiples trellis (the "Rows" role) is left alone
    sm = dict(state, Rows={"projections": [c]})
    assert _detect_measure_trellis(fires, sm) is None
    # non-bar/column marks never fan out
    assert _detect_measure_trellis({"visual_type": "line", "uses_measure_values": False},
                                   state) is None


# -- degenerate visuals are skipped (not emitted as empty shells) --------------
def test_chart_missing_required_role_is_skipped_by_emit_gate():
    # a column visual whose shelves resolved to nothing must not emit an empty shell
    ir = {
        "worksheets": [{
            "name": "Empty", "visual_type": "column", "rows": [], "cols": [],
            "encodings": {"color": None, "size": None, "label": None, "detail": None},
            "filters": [],
        }],
        "dashboards": [], "warnings": [],
    }
    parts = emit_pbir(ir)
    assert _visual_parts(parts) == {}
    assert any("no usable field bindings" in w["reason"] for w in ir["warnings"])


# -- card / KPI (single measure, no dimension) ---------------------------------
def test_single_measure_no_dimension_is_card():
    ws = _worksheet("Total Sales", "Text",
                    rows="[federated.abc].[sum:Sales:qk]", cols="",
                    deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "card"
    result = migrate_twb_to_pbir(_workbook(ws))
    vis = list(_visual_parts(result["parts"]).values())[0]
    assert vis["visual"]["visualType"] == "cardVisual"
    state = _query_state(vis)
    assert set(state) == {"Data"}
    proj = state["Data"]["projections"][0]
    assert proj["field"]["Aggregation"]["Function"] == 0  # Sum
    assert proj["field"]["Aggregation"]["Expression"]["Column"]["Property"] == "Sales_Amount"
    [record] = result["candidate_records"]
    assert record["visual_type"] == "cardVisual"
    assert record["fields"] == {"Values": [proj["queryRef"]]}


def test_measure_on_label_encoding_with_empty_shelves_is_card():
    enc = "<encodings><text column='[federated.abc].[sum:Profit:qk]' /></encodings>"
    ws = _worksheet("Profit KPI", "Text", rows="", cols="",
                    deps_extra=_INST, encodings=enc)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "card"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "cardVisual"
    assert _query_state(vis)["Data"]["projections"][0]["field"]["Aggregation"]["Function"] == 0


# -- scatter (two axis measures + a disaggregating dimension) -------------------
def test_circle_mark_two_measures_with_detail_dimension_is_scatter():
    enc = "<encodings><lod column='[federated.abc].[none:Category:nk]' /></encodings>"
    ws = _worksheet("Sales vs Profit", "Circle",
                    rows="[federated.abc].[sum:Profit:qk]",
                    cols="[federated.abc].[sum:Sales:qk]",
                    deps_extra=_INST, encodings=enc)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "scatter"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "scatterChart"
    state = _query_state(vis)
    assert set(state) >= {"X", "Y", "Category"}
    # X = measure on columns (Sales), Y = measure on rows (Profit), Category = detail dim
    assert state["X"]["projections"][0]["field"]["Aggregation"]["Expression"]["Column"]["Property"] == "Sales_Amount"
    assert state["Y"]["projections"][0]["field"]["Aggregation"]["Expression"]["Column"]["Property"] == "Profit"
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "Category"


def test_automatic_mark_two_measures_with_dimension_is_scatter():
    enc = "<encodings><color column='[federated.abc].[none:Region:nk]' /></encodings>"
    ws = _worksheet("Auto Scatter", "Automatic",
                    rows="[federated.abc].[sum:Profit:qk]",
                    cols="[federated.abc].[sum:Sales:qk]",
                    deps_extra=_INST, encodings=enc)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "scatter"
    state = _query_state(list(_visual_parts(emit_pbir(ir)).values())[0])
    # the color dimension lands on Series, not Category
    assert state["Series"]["projections"][0]["field"]["Column"]["Property"] == "Region"


def test_scatter_layout_without_dimension_falls_back_to_card():
    # two measures, no disaggregating dimension -> a multi-row card, not a scatter
    ws = _worksheet("No Detail", "Circle",
                    rows="[federated.abc].[sum:Profit:qk]",
                    cols="[federated.abc].[sum:Sales:qk]",
                    deps_extra=_INST)
    assert parse_twb(_workbook(ws))["worksheets"][0]["visual_type"] == "card"


def _raw_scatter_sheet(rows="[federated.abc].[none:Profit:qk]",
                       cols="[federated.abc].[none:Sales:qk]", encodings=""):
    raw_instances = "".join(
        f"<column-instance column='[{name}]' derivation='None' name='[none:{name}:qk]' "
        "pivot='key' type='quantitative' />" for name in ("Sales", "Profit")
    )
    return _worksheet("Raw Scatter", "Circle", rows, cols,
                      deps_extra=_INST + raw_instances, encodings=encodings,
                      filters="<aggregation value='false' />")


def test_scatter_with_two_raw_numeric_axes_and_no_detail_uses_columns():
    ir = parse_twb(_workbook(_raw_scatter_sheet()))
    (vis,) = _visual_parts(emit_pbir(
        ir, model_table="Fact",
        field_map={"Sales": {"entity": "Fact", "property": "sales_amount"}})).values()
    assert vis["visual"]["visualType"] == "scatterChart"
    state = _query_state(vis)
    assert set(state) == {"X", "Y"}
    for role, prop in (("X", "sales_amount"), ("Y", "Profit")):
        (projection,) = state[role]["projections"]
        assert set(projection["field"]) == {"Column"}
        assert projection["field"]["Column"]["Property"] == prop
    filters = {f["field"]["Column"]["Property"]: f for f in vis["filterConfig"]["filters"]}
    assert set(filters) == {"sales_amount", "Profit"}
    assert filters["sales_amount"]["field"] == state["X"]["projections"][0]["field"]
    assert filters["sales_amount"]["filter"]["From"][0]["Entity"] == "Fact"
    for prop, container in filters.items():
        query = container["filter"]
        expr = query["Where"][0]["Condition"]["Not"]["Expression"]["In"]
        (col,) = expr["Expressions"]
        assert col["Column"]["Property"] == prop
        assert col["Column"]["Expression"]["SourceRef"]["Source"] == query["From"][0]["Name"]
        assert expr["Values"] == [[{"Literal": {"Value": "null"}}]]
    assert not any("rebuilt as SUM" in w["reason"] for w in ir["warnings"])
    assert any("Power BI can sample dense plots" in w["reason"] for w in ir["warnings"])


def test_raw_scatter_does_not_change_an_authored_sum_or_existing_detail_grain():
    authored = parse_twb(_workbook(_raw_scatter_sheet(rows="[federated.abc].[sum:Profit:qk]")))
    (card,) = _visual_parts(emit_pbir(authored)).values()
    assert card["visual"]["visualType"] == "multiRowCard"
    assert any("rebuilt as SUM" in w["reason"] for w in authored["warnings"])

    detail = parse_twb(_workbook(_raw_scatter_sheet(
        encodings="<encodings><lod column='[federated.abc].[none:Category:nk]' /></encodings>")))
    (scatter,) = _visual_parts(emit_pbir(detail)).values()
    state = _query_state(scatter)
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "Category"
    for role in ("X", "Y"):
        assert state[role]["projections"][0]["field"]["Aggregation"]["Function"] == 0


@pytest.mark.parametrize("location", ["standalone", "dashboard-fixed", "dashboard-slicer"])
def test_raw_scatter_excludes_blanks_without_pinning_slicer_ranges(location):
    sheet = _raw_scatter_sheet().replace(
        "</view>",
        "<filter class='quantitative' column='[federated.abc].[none:Sales:qk]'>"
        "<min>10</min><max>500</max></filter></view>")
    dashboards = ""
    if location != "standalone":
        card = ("<zone name='Raw Scatter' param='[federated.abc].[none:Sales:qk]' "
                "type-v2='filter' h='12000' w='20000' x='75000' y='10000' id='3' />"
                if location == "dashboard-slicer" else "")
        dashboards = "".join(
            f"<dashboard name='Scatter Board {i}'><zones>"
            "<zone h='100000' w='100000' x='0' y='0'>"
            "<zone name='Raw Scatter' h='90000' w='65000' x='5000' y='5000' id='2' />"
            + card + "</zone></zones></dashboard>" for i in (1, 2))
    visuals = _visual_parts(emit_pbir(parse_twb(_workbook(sheet, dashboards))))
    charts = [v for v in visuals.values() if v["visual"]["visualType"] == "scatterChart"]
    pages = 2 if dashboards else 1
    assert len(charts) == pages
    assert len({f["name"] for v in charts for f in v["filterConfig"]["filters"]}) == 2 * pages
    chart = charts[0]
    filters = {f["field"]["Column"]["Property"]: f for f in chart["filterConfig"]["filters"]}
    assert len(chart["filterConfig"]["filters"]) == 2
    assert set(filters) == {"Sales_Amount", "Profit"}
    condition = filters["Sales_Amount"]["filter"]["Where"][0]["Condition"]
    slicers = [v for v in visuals.values() if v["visual"]["visualType"] == "slicer"]
    if location == "dashboard-fixed":
        assert not slicers
        bounds = condition["And"]["Left"]["And"]
        nonblank = condition["And"]["Right"]
    else:
        assert len(slicers) == pages
        (slicer_filter,) = slicers[0]["filterConfig"]["filters"]
        bounds = slicer_filter["filter"]["Where"][0]["Condition"]["And"]
        nonblank = condition
    assert bounds["Left"]["Comparison"]["Right"]["Literal"]["Value"] == "10L"
    assert bounds["Right"]["Comparison"]["Right"]["Literal"]["Value"] == "500L"
    assert nonblank["Not"]["Expression"]["In"]["Values"] == [[{"Literal": {"Value": "null"}}]]


def test_scatter_size_measure_already_on_axis_is_not_double_bound():
    enc = ("<encodings>"
           "<lod column='[federated.abc].[none:Category:nk]' />"
           "<size column='[federated.abc].[sum:Sales:qk]' />"
           "</encodings>")
    ws = _worksheet("Sized Scatter", "Circle",
                    rows="[federated.abc].[sum:Profit:qk]",
                    cols="[federated.abc].[sum:Sales:qk]",
                    deps_extra=_INST, encodings=enc)
    ir = parse_twb(_workbook(ws))
    state = _query_state(list(_visual_parts(emit_pbir(ir)).values())[0])
    assert "Size" not in state  # Sales is already on X, not re-bound to Size
    assert state["X"]["projections"][0]["field"]["Aggregation"]["Expression"]["Column"]["Property"] == "Sales_Amount"


def test_scatter_detail_measures_before_dimension_still_scatter():
    # Tableau's Detail shelf holds MANY pills: tooltip MEASURES are serialised BEFORE the real
    # disaggregating DIMENSION(s). enc["detail"] keeps only the FIRST (a measure), which used to
    # drop the dimensions and misclassify the scatter as a card -- the Twitter "Scatter Plot" bug.
    # Every category Detail pill must survive onto Category/Details so the shape stays a scatter.
    enc = ("<encodings>"
           "<lod column='[federated.abc].[sum:Sales:qk]' />"
           "<lod column='[federated.abc].[none:Category:nk]' />"
           "<lod column='[federated.abc].[none:Region:nk]' />"
           "<lod column='[federated.abc].[none:Region:nk]' />"
           "</encodings>")
    ws = _worksheet("Detail Scatter", "Circle",
                    rows="[federated.abc].[sum:Profit:qk]",
                    cols="[federated.abc].[sum:Sales:qk]",
                    deps_extra=_INST, encodings=enc)
    ir = parse_twb(_workbook(ws))
    parsed = ir["worksheets"][0]
    assert parsed["visual_type"] == "scatter"
    # the single detail slot still keeps the first (measure) pill; the dimensions live in detail_dims
    assert parsed["encodings"]["detail"]["kind"] == "value"
    assert [f["caption"] for f in parsed["encodings"]["detail_dims"]] == ["Category", "Region"]
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "scatterChart"
    state = _query_state(vis)
    assert set(state) >= {"X", "Y", "Category"}
    assert state["X"]["projections"][0]["field"]["Aggregation"]["Expression"]["Column"]["Property"] == "Sales_Amount"
    assert state["Y"]["projections"][0]["field"]["Aggregation"]["Expression"]["Column"]["Property"] == "Profit"
    # Both detail dimensions still determine the grain -- but as ONE composite key, not two
    # projections. This assertion used to read ``["Category", "Region"]``, which was PBIR the report
    # could not open: ``scatterChart``'s Category role is ``maxPerRole = 1``, so a second projection
    # is a hard ``PBIR_ROLE_MAX_EXCEEDED``. Dropping one pill instead would validate and render while
    # silently collapsing the marks, so the grain is preserved in a concatenated key (see
    # ``tests/test_scatter_composite_key.py`` for why, in full).
    cats = [p["field"]["Column"]["Property"] for p in state["Category"]["projections"]]
    assert len(cats) == 1
    assert cats[0] == scatter_composite_key_name(parsed["encodings"]["detail_dims"])
    assert "Category" in cats[0] and "Region" in cats[0]


def test_circle_dot_plot_one_dim_one_measure_is_column():
    # A Circle dot/strip plot with one category axis + one measure axis carries the SAME binding
    # as a column chart; only the dot glyph differs (Tier-2 styling, cf. an area mark -> areaChart).
    ws = _worksheet("Dot", "Circle",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "column"
    assert ir["warnings"] == []
    state = _query_state(list(_visual_parts(emit_pbir(ir)).values())[0])
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "Category"
    assert (state["Y"]["projections"][0]["field"]["Aggregation"]["Expression"]["Column"]["Property"]
            == "Sales_Amount")


def test_shape_dot_plot_with_colour_is_column_with_series():
    enc = "<encodings><color column='[federated.abc].[none:Region:nk]' /></encodings>"
    ws = _worksheet("ShapeDot", "Shape",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, encodings=enc)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "column"
    state = _query_state(list(_visual_parts(emit_pbir(ir)).values())[0])
    # the colour dimension lands on Series; nothing is dropped.
    assert state["Series"]["projections"][0]["field"]["Column"]["Property"] == "Region"


def test_circle_multi_axis_layout_stays_unsupported():
    # Two axis dimensions + a measure (a complex circle crosstab): routing it to a column/bar
    # would silently drop the second axis dimension -> stays unsupported (ambiguous, warn).
    ws = _worksheet("MultiAxis", "Circle",
                    rows="[federated.abc].[none:Category:nk][federated.abc].[none:Region:nk]",
                    cols="[federated.abc].[sum:Sales:qk]",
                    deps_extra=_INST)
    assert parse_twb(_workbook(ws))["worksheets"][0]["visual_type"] == "unsupported"


def test_circle_packed_bubble_without_axes_stays_unsupported():
    # No axis fields (size = measure, colour = dimension): a packed-bubble layout with no faithful
    # Power BI native -> stays unsupported rather than guessing a column.
    enc = ("<encodings>"
           "<size column='[federated.abc].[sum:Sales:qk]' />"
           "<color column='[federated.abc].[none:Region:nk]' />"
           "</encodings>")
    ws = _worksheet("Bubble", "Circle", rows="", cols="",
                    deps_extra=_INST, encodings=enc)
    assert parse_twb(_workbook(ws))["worksheets"][0]["visual_type"] == "unsupported"


# -- pie -----------------------------------------------------------------------
def test_pie_mark_is_pie_chart_with_category_and_value():
    ws = _worksheet("Sales Share", "Pie",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "pie"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "pieChart"
    state = _query_state(vis)
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "Category"
    assert state["Y"]["projections"][0]["field"]["Aggregation"]["Function"] == 0


# -- waterfall (running-total Gantt hack) --------------------------------------
# A running-total quick table calc (token prefix ``cum:``) on a GanttBar value axis renders as a
# floating waterfall. The column-instance carries derivation='Sum' (the engine reads the base
# aggregation); the ``cum:`` running total lives only in the instance NAME -> the gate signal.
_CI_CUM_PROFIT = ("<column-instance column='[Profit]' derivation='Sum' "
                  "name='[cum:sum:Profit:qk]' pivot='key' type='quantitative' />")


def test_running_total_gantt_is_waterfall_chart():
    ws = _worksheet("Cumulative Profit", "GanttBar",
                    rows="[federated.abc].[cum:sum:Profit:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + _CI_CUM_PROFIT)
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "waterfall"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "waterfallChart"
    state = _query_state(vis)
    # Category = the dimension axis; Y = the BASE measure (Power BI recomputes the running total)
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "Category"
    assert state["Y"]["projections"][0]["field"]["Aggregation"]["Function"] == 0  # Sum(Profit)
    assert "Breakdown" not in state


def test_plain_gantt_without_running_total_is_not_a_waterfall():
    # an ordinary Gantt timeline (no running-total signal) must NOT be reinterpreted as a
    # waterfall -- it stays unsupported (warned), never a wrong visual.
    ws = _worksheet("Timeline", "GanttBar",
                    rows="[federated.abc].[sum:Profit:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["visual_type"] == "unsupported"


# -- donut (dual-axis pie/donut space hack) ------------------------------------
# Faking a donut with a Pie mark stacked behind MIN(0) spacer axes: the real slices live on a
# NON-primary Pie pane's colour (legend) + wedge-size (angle) encodings, which the engine must
# read off that pane rather than the empty spacer pane.
def _donut_worksheet(name="Donut", extra_pane=True):
    enc = ("<encodings>"
           "<color column='[federated.abc].[none:Region:nk]' />"
           "<wedge-size column='[federated.abc].[sum:Sales:qk]' />"
           "</encodings>")
    spacer = "<pane><mark class='Circle' /></pane>" if extra_pane else ""
    pie = f"<pane id='1'><mark class='Pie' />{enc}</pane>"
    return f"""
    <worksheet name='{name}'>
      <table>
        <view>
          <datasources><datasource caption='Superstore' name='federated.abc' /></datasources>
          <datasource-dependencies datasource='federated.abc'>{_DEPS_COLUMNS}{_INST}
          </datasource-dependencies>
        </view>
        <panes>{spacer}{pie}</panes>
        <rows></rows>
        <cols></cols>
      </table>
    </worksheet>"""


def test_dual_axis_pie_donut_hack_is_donut_chart():
    ir = parse_twb(_workbook(_donut_worksheet()))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "donut"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "donutChart"
    state = _query_state(vis)
    # legend (colour) -> Category; angle (wedge-size) -> Y; the spacer axes are dropped
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "Region"
    assert state["Y"]["projections"][0]["field"]["Aggregation"]["Function"] == 0  # Sum(Sales)


def test_single_pane_pie_with_wedge_size_stays_pie_chart():
    # a genuine single-pane Pie (no spacer) is NOT a donut hack -> pieChart; the wedge-size
    # angle measure is still bound to Y.
    ir = parse_twb(_workbook(_donut_worksheet(extra_pane=False)))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "pie"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "pieChart"
    state = _query_state(vis)
    assert state["Y"]["projections"][0]["field"]["Aggregation"]["Function"] == 0


# -- ribbon (bump / manual-rank table-calc hack) -------------------------------
# A bump chart manually ranks members with an INDEX()/RANK() table calc plotted on an axis (here a
# doubled dual-axis spacer), the real ranked measure on a marks-card encoding, and a legend
# dimension. Power BI's native ribbonChart recomputes the rank from the base measure, so the
# table-calc artifact is dropped and Category/Series/Y bind to real model fields.
_RANK_CALC = ("<column caption='index' datatype='integer' name='[Calculation_idx]' "
              "role='measure' type='quantitative'>"
              "<calculation class='tableau' formula='INDEX()' /></column>"
              "<column-instance column='[Calculation_idx]' derivation='None' "
              "name='[usr:Calculation_idx:qk]' pivot='key' type='quantitative' />")

_RIBBON_ENC = ("<encodings>"
               "<color column='[federated.abc].[none:Region:nk]' />"
               "<lod column='[federated.abc].[sum:Sales:qk]' />"
               "</encodings>")


def test_bump_rank_index_hack_is_ribbon_chart():
    ws = _worksheet("Bump Chart", "Automatic",
                    rows="[federated.abc].[usr:Calculation_idx:qk]",
                    cols="[federated.abc].[mn:Order Date:ok]",
                    deps_extra=_INST + _RANK_CALC, encodings=_RIBBON_ENC)
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "ribbon"
    parts = emit_pbir(ir)
    vis = list(_visual_parts(parts).values())[0]
    assert vis["visual"]["visualType"] == "ribbonChart"
    state = _query_state(vis)
    # Category = the ordinal axis dim; Series = the legend dim; Y = the BASE measure (rank dropped)
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "Order_Date"
    assert state["Series"]["projections"][0]["field"]["Column"]["Property"] == "Region"
    assert state["Y"]["projections"][0]["field"]["Aggregation"]["Function"] == 0  # Sum(Sales)
    # the INDEX() rank table calc must NOT leak as a binding anywhere in the report
    blob = json.dumps(parts)
    assert "_Measures.index" not in blob
    assert '"index"' not in blob


def test_chart_without_rank_calc_is_not_a_ribbon():
    # the same layout but with a REAL measure (not an INDEX/RANK table calc) on the axis must
    # stay an ordinary chart -- the ribbon gate fires only on the rank-table-calc signal.
    ws = _worksheet("Sales by Year", "Automatic",
                    rows="[federated.abc].[sum:Profit:qk]",
                    cols="[federated.abc].[mn:Order Date:ok]",
                    deps_extra=_INST, encodings=_RIBBON_ENC)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    # The PURPOSE of this test is the ribbon gate, so assert that directly rather than via a
    # specific chart type. The old `== "column"` was incidental to that purpose and became wrong at
    # 2.351.0 (#184), when an Automatic mark over a discrete date started routing to a line -- this
    # fixture uses `mn:Order Date:ok`, a discrete Month part. Asserting `!= ribbon` AND the new
    # expected type keeps the original guarantee and adds one, rather than relaxing it.
    assert w["visual_type"] != "ribbon"
    assert w["visual_type"] == "line"


# -- date-table rebinding (consume the model build's date facts) ---------------
# When the datasource-migration build emits a shared marked Date table, a date axis pill on the
# ACTIVE business date rebinds to that calendar (Month -> Date[Month]) so time intelligence runs
# through it instead of degrading to the fact's raw date column. The grain_columns map defaults to
# the standard calendar columns, so the binding need only name the table + the active date. Active
# keys match case/space/underscore-insensitively. Secondary/inactive dates, continuous TRUNCs and
# parts with no calendar column are NEVER silently rebound (warn-never-wrong).
_DATE_BINDING = {"date_table": "Date", "active_keys": ["Order Date"], "key_column": "Date"}


def test_ambiguous_date_key_declines_the_rebind():
    # REGRESSION (sf-npo Intake): active dates were matched by column NAME alone, so a fact with NO
    # active date relationship still had its axis rebound to the calendar as soon as some OTHER
    # table's active date shared the name (``CreatedDate`` is near-universal). The calendar cannot
    # filter that fact, so every bucket returned the grand total and the chart rendered as a FLAT
    # solid block -- confidently wrong, no warning. A contested name declines instead.
    ws = _worksheet("Sales Trend", "Line",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[mn:Order Date:ok]",
                    deps_extra=_INST)
    binding = dict(_DATE_BINDING, ambiguous_keys=["Order Date"])
    col = parse_twb(_workbook(ws), date_binding=binding)["worksheets"][0]["cols"][0]
    assert col["entity"] == "Orders"          # never pulled onto the calendar
    assert not col.get("date_rebound")


def test_uncontested_active_date_still_rebinds():
    # The other half: a date column active everywhere it appears is NOT ambiguous, so it rebinds.
    # This is the common single-fact case and must stay working -- gating it on (table, column)
    # instead would break it, because the field's entity here is the WORKBOOK relation name (a
    # Tableau extract emits ``Orders_<hex32>``), not the model's table display name.
    ws = _worksheet("Sales Trend", "Line",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[mn:Order Date:ok]",
                    deps_extra=_INST)
    binding = dict(_DATE_BINDING, ambiguous_keys=["Ship Date"])
    col = parse_twb(_workbook(ws), date_binding=binding)["worksheets"][0]["cols"][0]
    assert (col["entity"], col["property"]) == ("Date", "Month")


def test_active_keys_only_binding_stays_name_matched():
    # Back-compat: a binding that supplies no ``ambiguous_keys`` keeps the original name-only match,
    # so every existing caller is byte-for-byte unchanged.
    ws = _worksheet("Sales Trend", "Line",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[mn:Order Date:ok]",
                    deps_extra=_INST)
    col = parse_twb(_workbook(ws), date_binding=_DATE_BINDING)["worksheets"][0]["cols"][0]
    assert (col["entity"], col["property"]) == ("Date", "Month")


def test_date_part_on_active_date_rebinds_to_date_table():
    ws = _worksheet("Sales Trend", "Line",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[mn:Order Date:ok]",
                    deps_extra=_INST)
    ir = parse_twb(_workbook(ws), date_binding=_DATE_BINDING)
    col = ir["worksheets"][0]["cols"][0]
    assert (col["entity"], col["property"], col["binding"], col["kind"]) == \
        ("Date", "Month", "column", "category")
    # the grain is now applied (rebound to the calendar) -> the "date part approximated" warning is
    # gone, which is the fidelity win
    assert not any("date part" in x["reason"].lower() for x in ir["warnings"])
    # emits a clean Column projection against the Date table
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    cat = _query_state(vis)["Category"]["projections"][0]["field"]["Column"]
    assert cat["Expression"]["SourceRef"]["Entity"] == "Date"
    assert cat["Property"] == "Month"


def test_plain_active_date_rebinds_to_calendar_key():
    inst = ("<column-instance column='[Order Date]' derivation='None' "
            "name='[none:Order Date:ok]' pivot='key' type='ordinal' />")
    ws = _worksheet("Daily Sales", "Line",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Order Date:ok]",
                    deps_extra=_INST + inst)
    col = parse_twb(_workbook(ws), date_binding=_DATE_BINDING)["worksheets"][0]["cols"][0]
    # a plain/continuous exact date rebinds to the marked calendar key column Date[Date]
    assert (col["entity"], col["property"]) == ("Date", "Date")


def test_secondary_date_is_never_rebound():
    # the active business date is Ship Date; an Order Date pill must NOT be bound to the calendar
    # (it would silently show Ship Date's values) -- it stays on the fact column + warns.
    binding = dict(_DATE_BINDING, active_keys=["Ship Date"])
    ws = _worksheet("Sales Trend", "Line",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[mn:Order Date:ok]",
                    deps_extra=_INST)
    ir = parse_twb(_workbook(ws), date_binding=binding)
    col = ir["worksheets"][0]["cols"][0]
    assert (col["entity"], col["property"]) == ("Orders", "Order_Date")
    assert any("date part" in x["reason"].lower() for x in ir["warnings"])


def test_continuous_trunc_on_active_date_rebinds_to_the_scalar_grain_column():
    # A month truncation (`tmn:` pill) on the ACTIVE business date is DATETRUNC -- ONE DATE VALUE per
    # month -> the Date table's scalar grain column ``Date[Month Start]``, NOT the Calendar drill.
    #
    # This test previously asserted the Calendar Year + Month hierarchy. That expectation was
    # DISPROVEN BY RENDER, not by preference: a hierarchy binding is categorical by construction, so
    # Power BI builds Year x Month category slots, refuses a Scalar axis, and PAGES the surplus
    # behind a scrollbar. Measured on a 45-month dashboard: 21 months drawn, 24 silently hidden, on
    # every one of nine tiles. It also renders nested Year/Month headers that Tableau never shows for
    # a single truncation pill. The Calendar hierarchy is still correct for date PARTS (covered by
    # its own tests) -- those really are drill levels.
    tmonth = ("<column-instance column='[Order Date]' derivation='Month-Trunc' "
              "name='[tmn:Order Date:qk]' pivot='key' type='quantitative' />")
    ws = _worksheet("Monthly Trend", "Line",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[tmn:Order Date:qk]",
                    deps_extra=_INST + tmonth)
    ir = parse_twb(_workbook(ws), date_binding=_DATE_BINDING)
    col = ir["worksheets"][0]["cols"][0]
    assert col["entity"] == "Date"
    assert col["property"] == "Month Start"
    assert not col.get("hierarchy")
    # rebound to the calendar -> the "grain not applied" degrade warning is gone
    assert not any("grain not applied" in x["reason"].lower() for x in ir["warnings"])
    # ONE scalar Column projection, not a level-per-grain drill
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    cats = _query_state(vis)["Category"]["projections"]
    assert len(cats) == 1
    assert cats[0]["field"]["Column"]["Property"] == "Month Start"
    assert cats[0]["queryRef"] == "Date.Month Start"
    assert cats[0]["field"]["Column"]["Expression"]["SourceRef"]["Entity"] == "Date"


def test_a_continuous_pill_asks_for_a_scalar_axis_a_discrete_one_does_not():
    # Both spellings bind to the same scalar grain column; the pill's own continuity decides only how
    # the axis is DRAWN. Tableau stamps it as the trailing role code on the instance -- `:qk` is
    # continuous (green), `:ok` is discrete (blue) -- and the derivation is `Month-Trunc` for both,
    # so nothing except that suffix can tell them apart.
    def _axis_type(role):
        inst = ("<column-instance column='[Order Date]' derivation='Month-Trunc' "
                f"name='[tmn:Order Date:{role}]' pivot='key' type='quantitative' />")
        ws = _worksheet("Monthly", "Bar",
                        rows="[federated.abc].[sum:Sales:qk]",
                        cols=f"[federated.abc].[tmn:Order Date:{role}]",
                        deps_extra=_INST + inst)
        ir = parse_twb(_workbook(ws), date_binding=_DATE_BINDING)
        vis = list(_visual_parts(emit_pbir(ir)).values())[0]
        props = vis["visual"]["objects"]["categoryAxis"][0]["properties"]
        assert vis["visual"]["query"]["queryState"]["Category"]["projections"][0][
            "field"]["Column"]["Property"] == "Month Start"
        return props.get("axisType", {}).get("expr", {}).get("Literal", {}).get("Value")

    assert _axis_type("qk") == "'Scalar'"
    assert _axis_type("ok") is None


def test_subday_trunc_on_active_date_is_deferred():
    # An HOUR truncation can't be represented by the day-grain calendar, so it stays on the fact
    # column + warns (warn-never-wrong) -- never silently rebound to a day-grain key that would
    # drop the time component.
    thour = ("<column-instance column='[Order Date]' derivation='Hour-Trunc' "
             "name='[thr:Order Date:qk]' pivot='key' type='quantitative' />")
    ws = _worksheet("Hourly Trend", "Line",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[thr:Order Date:qk]",
                    deps_extra=_INST + thour)
    col = parse_twb(_workbook(ws), date_binding=_DATE_BINDING)["worksheets"][0]["cols"][0]
    assert (col["entity"], col["property"]) == ("Orders", "Order_Date")


def test_no_date_binding_leaves_date_on_fact_column():
    ws = _worksheet("Sales Trend", "Line",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[mn:Order Date:ok]",
                    deps_extra=_INST)
    ir = parse_twb(_workbook(ws))  # no date_binding -> the standalone path is unchanged
    col = ir["worksheets"][0]["cols"][0]
    assert (col["entity"], col["property"]) == ("Orders", "Order_Date")
    assert any("date part" in x["reason"].lower() for x in ir["warnings"])


# -- date-part FILTER selection rebinds to the calendar (consume the date facts) -----------------
# A worksheet quick-filter that keeps specific date PART members (e.g. "Month in {4}", "Year in
# {2020, 2021}") on the ACTIVE business date previously bound to the fact's raw datetime column and
# then DROPPED the applied selection (an integer member can't bind to a datetime column) -- so the
# rebuilt report opened on ALL months/years, silently over-including. With the model's date_binding
# the filter field rebinds to the marked calendar's integer part column (Date[Month]/[Year]) and the
# selection re-emits as an integer categorical filterConfig, so the report opens on the SAME filtered
# view. Standalone (no date_binding) stays byte-identical: deferred + a fidelity note.
def test_date_part_month_filter_rebinds_and_emits_integer_selection():
    filt = ("<filter class='categorical' column='[federated.abc].[mn:Order Date:ok]'>"
            "<groupfilter function='member' member='&quot;4&quot;' /></filter>")
    ws = _worksheet("MonthFilter", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, filters=filt)
    ir = parse_twb(_workbook(ws), date_binding=_DATE_BINDING)
    f0 = ir["worksheets"][0]["filters"][0]
    assert (f0["entity"], f0["property"], f0.get("date_rebound")) == ("Date", "Month", True)
    # the applied Month=4 selection is faithfully bound (no longer deferred) -> no fidelity note
    assert _filter_scope_warnings(ir) == []
    pre = _slicer_preselections(emit_pbir(ir))[0]
    assert pre["From"][0]["Entity"] == "Date"
    in_expr = pre["Where"][0]["Condition"]["In"]
    assert in_expr["Expressions"][0]["Column"]["Property"] == "Month"
    # INTEGER literal (4L), not a string ('4') -- a string would match no row on the integer column
    assert [row[0]["Literal"]["Value"] for row in in_expr["Values"]] == ["4L"]


def test_date_part_year_filter_multi_member_rebinds_to_integer_in_list():
    yr = ("<column-instance column='[Order Date]' derivation='Year' "
          "name='[yr:Order Date:ok]' pivot='key' type='ordinal' />")
    filt = ("<filter class='categorical' column='[federated.abc].[yr:Order Date:ok]'>"
            "<groupfilter function='union' op='manual'>"
            "<groupfilter function='member' member='&quot;2020&quot;' />"
            "<groupfilter function='member' member='&quot;2021&quot;' />"
            "</groupfilter></filter>")
    ws = _worksheet("YearFilter", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + yr, filters=filt)
    ir = parse_twb(_workbook(ws), date_binding=_DATE_BINDING)
    f0 = ir["worksheets"][0]["filters"][0]
    assert (f0["entity"], f0["property"]) == ("Date", "Year")
    in_expr = _slicer_preselect_in(emit_pbir(ir))
    assert [row[0]["Literal"]["Value"] for row in in_expr["Values"]] == ["2020L", "2021L"]


def test_date_part_filter_without_date_binding_is_byte_identical_defer():
    # The exact same Month=4 filter with NO date_binding stays on the fact column and DEFERS the
    # applied selection with a fidelity note -- the standalone path is untouched by the date fix.
    filt = ("<filter class='categorical' column='[federated.abc].[mn:Order Date:ok]'>"
            "<groupfilter function='member' member='&quot;4&quot;' /></filter>")
    ws = _worksheet("MonthFilter", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, filters=filt)
    ir = parse_twb(_workbook(ws))  # no date_binding
    f0 = ir["worksheets"][0]["filters"][0]
    assert (f0["entity"], f0["property"]) == ("Orders", "Order_Date")
    assert _slicer_filter_configs(emit_pbir(ir)) == []
    assert any("not faithfully bindable" in r for r in _filter_scope_warnings(ir))


def test_string_date_part_filter_stays_deferred_even_when_rebound():
    # A Weekday part rebinds to the STRING "Day Name" column, whose members are weekday numbers in
    # Tableau -- NOT faithfully bindable -- so even rebound it defers with a note (warn-never-wrong).
    wd = ("<column-instance column='[Order Date]' derivation='Weekday' "
          "name='[dw:Order Date:ok]' pivot='key' type='ordinal' />")
    filt = ("<filter class='categorical' column='[federated.abc].[dw:Order Date:ok]'>"
            "<groupfilter function='member' member='&quot;2&quot;' /></filter>")
    ws = _worksheet("WeekdayFilter", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + wd, filters=filt)
    ir = parse_twb(_workbook(ws), date_binding=_DATE_BINDING)
    f0 = ir["worksheets"][0]["filters"][0]
    # it DID rebind to the calendar column (Day Name), but the selection is not emitted
    assert f0["entity"] == "Date"
    assert f0["property"] not in _INTEGER_DATE_PART_COLUMNS
    assert _slicer_filter_configs(emit_pbir(ir)) == []
    assert any("not faithfully bindable" in r for r in _filter_scope_warnings(ir))


# -- geographic maps (filled + symbol; basics only) ----------------------------
# Latitude/Longitude (generated) on the axes is the realistic spatial signal; the geo-role
# dimension (State, semantic-role='[State].[Name]') sits on the Detail (lod) encoding.
_LATLON = ("rows=\"[federated.abc].[Latitude (generated)]\" "
           "cols=\"[federated.abc].[Longitude (generated)]\"")


def _geo_ws(name, mark, encodings, rows="[federated.abc].[Latitude (generated)]",
            cols="[federated.abc].[Longitude (generated)]"):
    return _worksheet(name, mark, rows=rows, cols=cols,
                      deps_extra=_INST, encodings=encodings)


def test_shape_map_from_geo_detail_and_color_measure():
    enc = ("<encodings>"
           "<color column='[federated.abc].[sum:Sales:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "</encodings>")
    ir = parse_twb(_workbook(_geo_ws("Sales by State", "Automatic", enc)))
    assert ir["worksheets"][0]["visual_type"] == "shape_map"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "azureMap"
    state = _query_state(vis)
    # Category = the geographic dimension; the shading measure binds ``Tooltips`` -- azureMap has NO
    # ``Value`` and no ``Gradient`` role, and Tooltips IS a real measure role, so the measure is
    # genuinely in the dataview and the referenceLayer FillRule's Input resolves against it.
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "State"
    assert state["Tooltips"]["projections"][0]["field"]["Aggregation"]["Function"] == 0
    assert "Value" not in state and "Gradient" not in state
    # generated lat/lon are dropped quietly, not bound as fields
    assert "no model binding" not in json.dumps(ir["warnings"])


def test_shape_map_measure_binds_value_color_saturation_well():
    # A Tableau measure on the Color shelf of a filled map is the choropleth's saturation driver.
    # Its faithful Power BI home is azureMap's ``Tooltips`` role: `catalog describe azureMap` gives
    # Category/Y/X/Series/Size/Tooltips/PathID/PointOrder -- there is NO Value and NO Gradient -- and
    # Tooltips is a real MEASURE role, so the referenceLayer's FillRule Input resolves against it.
    enc = ("<encodings>"
           "<color column='[federated.abc].[sum:Profit:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "</encodings>")
    ir = parse_twb(_workbook(_geo_ws("Profit by State", "Automatic", enc)))
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "azureMap"
    state = _query_state(vis)
    # the shading measure lands on Tooltips, and there is no Value/Gradient well to land on
    assert "Tooltips" in state
    assert "Gradient" not in state and "Value" not in state
    assert state["Tooltips"]["projections"][0]["field"]["Aggregation"]["Function"] == 0  # Sum(Profit)
    # the geo dimension is still the Location/Category at the finest level
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "State"


def test_azure_map_objects_bind_a_data_driven_reference_layer_choropleth():
    # REPLACES the shapeMap "usa.states.topo" test. That built-in SHARED map was believed to render a
    # US-state choropleth offline; a render control disproved it -- a byte-identical shapeMap drew
    # COMPLETELY BLANK in Desktop while an azureMap with a data-bound referenceLayer, same machine
    # and same data, drew a real choropleth. So the topology block is gone and this locks the
    # encoding that was proven to render (issues #106 / #112).
    enc = ("<encodings>"
           "<color column='[federated.abc].[sum:Profit:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "</encodings>")
    ir = parse_twb(_workbook(_geo_ws("Profit by State", "Automatic", enc)))
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "azureMap"
    objs = vis["visual"]["objects"]
    assert "shape" not in objs        # the dead shapeMap topology block is not emitted

    # referenceLayer is a TWO-entry array: [0] the layer, [1] the data-bound fill under a
    # dataViewWildcard selector. One merged entry does not shade.
    ref = objs["referenceLayer"]
    assert len(ref) == 2
    layer = ref[0]["properties"]
    assert layer["datasourceType"]["expr"]["Literal"]["Value"] == "'url'"
    assert "us-states.json" in layer["referenceLayerUrl"]["expr"]["Literal"]["Value"]
    assert layer["unmappedObjectVisibility"]["expr"]["Literal"]["Value"] == "false"
    fill = ref[1]
    assert fill["selector"] == {"data": [{"dataViewWildcard": {"matchingOption": 1}}]}
    rule = fill["properties"]["polygonFillColor"]["solid"]["color"]["expr"]["FillRule"]
    # the FillRule Input is the SAME field expression the Tooltips projection carries, so the two
    # cannot drift apart
    state = _query_state(vis)
    assert rule["Input"] == state["Tooltips"]["projections"][0]["field"]

    # bubbleLayer OFF is REQUIRED: without it Azure Maps draws a bubble on every state centroid on
    # top of the shaded polygons (observed in the render control).
    assert objs["bubbleLayer"][0]["properties"]["show"]["expr"]["Literal"]["Value"] == "false"

    # chrome: Tableau's map has a plain white background and no controls. blank_accessible + a soft
    # grey stroke was the closest of four rendered variants; plain `blank` lost the borders entirely
    # (white on white) and grayscale_light drew a grey basemap with Canada/Mexico.
    ctl = objs["mapControls"][0]["properties"]
    assert ctl["defaultStyle"]["expr"]["Literal"]["Value"] == "'blank_accessible'"
    assert ctl["showStylePicker"]["expr"]["Literal"]["Value"] == "false"
    assert ctl["showNavigationControls"]["expr"]["Literal"]["Value"] == "false"


def test_a_symbol_map_gets_no_reference_layer():
    # A symbol/bubble map's geography is the POINT, not an area -- a polygon overlay would be an
    # invention -- and its bubbles must stay visible.
    enc = ("<encodings><size column='[federated.abc].[sum:Sales:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' /></encodings>")
    ir = parse_twb(_workbook(_geo_ws("Sales by State", "Circle", enc)))
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "azureMap"
    objs = vis["visual"]["objects"]
    assert "referenceLayer" not in objs
    assert "bubbleLayer" not in objs          # left ON (the default)
    assert objs["mapControls"][0]["properties"]["defaultStyle"]["expr"]["Literal"]["Value"] \
        == "'blank_accessible'"


def test_a_public_geojson_choropleth_warns_that_an_offline_tenant_must_re_point_it():
    # The choropleth depends on a PUBLIC boundary URL. A locked-down tenant cannot reach it, and a
    # map that silently draws no polygons is the failure mode this whole change exists to remove.
    enc = ("<encodings><color column='[federated.abc].[sum:Profit:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' /></encodings>")
    ir = parse_twb(_workbook(_geo_ws("Profit by State", "Automatic", enc)))
    emit_pbir(ir)
    text = json.dumps(ir["warnings"])
    assert "referenceLayerUrl" in text and "offline" in text

def test_azure_map_choropleth_gradient_is_diverging_and_centred_at_zero():
    # Same palette and the same pinned centre the shapeMap path used -- orange (loss) -> white (0)
    # -> blue (high) -- but it now rides the referenceLayer's polygonFillColor FillRule instead of
    # objects.dataPoint, because the fill is a polygon property on azureMap. Power BI does NOT
    # default the centre to 0 (it auto-centres on the DATA midpoint), so the mid stop is PINNED;
    # otherwise break-even states paint orange on a mostly-positive measure. Each stop is an
    # UNWRAPPED literal -- the ``expr`` form fails to load (PBIR_FILLRULE_STOP_DOUBLE_WRAP) and the
    # choropleth reverts to a flat fill.
    enc = ("<encodings>"
           "<color column='[federated.abc].[sum:Profit:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "</encodings>")
    ir = parse_twb(_workbook(_geo_ws("Profit by State", "Automatic", enc)))
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "azureMap"
    ref = vis["visual"]["objects"]["referenceLayer"][1]["properties"]
    grad = ref["polygonFillColor"]["solid"]["color"]["expr"]["FillRule"]["FillRule"]["linearGradient3"]
    assert grad["min"]["color"]["Literal"]["Value"] == "'#FEA043'"
    assert grad["mid"]["color"]["Literal"]["Value"] == "'#FFFFFF'"
    assert grad["max"]["color"]["Literal"]["Value"] == "'#4A88C2'"
    assert grad["mid"]["value"]["Literal"]["Value"] == "0D"
    assert "expr" not in grad["min"]["color"]
def test_grid_font_objects_tableex_uses_total_not_rowheaders_or_subtotals():
    # A flat tableEx exposes NO rowHeaders / subTotals objects (only columnHeaders / values / total).
    # Emitting rowHeaders/subTotals on a tableEx trips PBIR_FORMATTING_OBJECT_UNKNOWN and Power BI
    # silently drops the styling, so the total-row style must land on the ``total`` object instead.
    from twb_to_pbir import _grid_font_objects, VT_TABLE
    ws = {
        "visual_type": VT_TABLE,
        "grid_styles": {
            "header": {"font_size": "11D", "bold": True},
            "header_fill": {"fill": "#DDDDDD"},
            "body": {"font_size": "9D"},
            "total": {"font_size": "10D", "bold": True},
            "subtotal_fill": {"fill": "#EEEEEE"},
        },
    }
    fo = _grid_font_objects(ws)
    assert "rowHeaders" not in fo          # invalid on tableEx
    assert "subTotals" not in fo           # invalid on tableEx
    assert "columnHeaders" in fo
    assert "values" in fo
    assert "total" in fo                   # total-row style routed to the valid ``total`` object
    tot = fo["total"][0]["properties"]
    assert tot["fontSize"]["expr"]["Literal"]["Value"] == "10D"
    assert tot["backColor"]["solid"]["color"]["expr"]["Literal"]["Value"] == "'#EEEEEE'"


def test_grid_font_objects_matrix_keeps_rowheaders_and_subtotals():
    # A matrix (pivotTable) DOES expose rowHeaders + per-group subTotals -- both valid there -- so the
    # type-aware split must leave the matrix path unchanged (no regression from the tableEx fix).
    from twb_to_pbir import _grid_font_objects, VT_MATRIX
    ws = {
        "visual_type": VT_MATRIX,
        "grid_styles": {
            "header": {"font_size": "11D", "bold": True},
            "body": {"font_size": "9D"},
            "total": {"font_size": "10D"},
        },
    }
    fo = _grid_font_objects(ws)
    assert "rowHeaders" in fo
    assert "subTotals" in fo
    assert "columnHeaders" in fo
    assert "values" in fo
    assert "total" not in fo               # matrix uses subTotals for the total-row style


# Country/Region declared with its own geo semantic-role, so both it AND State carry a geo_area and
# both land on the Detail (lod) shelf -- the exact Superstore Sheet-3 shape (a Country -> State drill).
_CI_COUNTRY_DECL = ("<column caption='Country/Region' datatype='string' name='[Country/Region]' "
                    "role='dimension' semantic-role='[Country].[ISO3166_2]' type='nominal' />")
_CI_COUNTRY = ("<column-instance column='[Country/Region]' derivation='None' "
               "name='[none:Country/Region:nk]' pivot='key' type='nominal' />")


def test_shape_map_binds_finest_geo_level_not_coarsest():
    # Tableau serialises a geo drill hierarchy coarse->fine: Country/Region BEFORE State/Province.
    # The map renders at the FINEST level (each state is its own fill), so the faithful Power BI
    # Location is State, not the first-serialised Country. Without finest-geo selection the old
    # first-wins logic would (wrongly) bind Country here -- this locks the fix.
    enc = ("<encodings>"
           "<color column='[federated.abc].[sum:Profit:qk]' />"
           "<lod column='[federated.abc].[none:Country/Region:nk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "</encodings>")
    ws = _worksheet("Profit by State", "Automatic",
                    rows="[federated.abc].[Latitude (generated)]",
                    cols="[federated.abc].[Longitude (generated)]",
                    deps_extra=_INST + _CI_COUNTRY_DECL + _CI_COUNTRY, encodings=enc)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "shape_map"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "azureMap"
    state = _query_state(vis)
    cat = [p["field"]["Column"]["Property"] for p in state["Category"]["projections"]]
    assert cat == ["State"]   # finest level only, NOT the coarser Country/Region
    assert state["Tooltips"]["projections"][0]["field"]["Aggregation"]["Function"] == 0


def test_shape_map_explicit_map_mark_needs_no_latlon_signal():
    enc = ("<encodings>"
           "<color column='[federated.abc].[sum:Profit:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "</encodings>")
    # explicit Map mark is self-signaling: no generated lat/lon on the (empty) axes
    ir = parse_twb(_workbook(_geo_ws("Profit Map", "Map", enc, rows="", cols="")))
    assert ir["worksheets"][0]["visual_type"] == "shape_map"
    state = _query_state(list(_visual_parts(emit_pbir(ir)).values())[0])
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "State"


# -- v2-6: Multipolygon/Polygon standard-geography choropleth recovery -------------------------
# A Tableau FILLED map of a recognized geography (State/Country/...) serialises with a
# `Multipolygon` (sometimes `Polygon`) mark + Tableau's generated lat/lon and/or a `<geometry>`
# encoding. That is an ordinary choropleth, whose faithful Power BI home is a shapeMap -- NOT a
# custom polygon with no built-in topology. Before v2-6 the blanket `_DEFER_MAP_MARKS` gate
# short-circuited every polygon mark to `unsupported`, silently dropping these standard maps (the
# Salesforce MailingState / Superstore "Sale Map" class). v2-6 recovers them when the geo-role +
# measure + a spatial signal all confirm a real geography, while density/heatmap and signal-less
# (truly-custom) polygons still defer.
def test_v2_6_multipolygon_standard_geography_recovers_to_shape_map():
    # Multipolygon + geo-role State on Detail + a colour measure + generated lat/lon (the default
    # `_geo_ws` axes) -> a standard-geography choropleth, recovered to a shapeMap instead of deferring.
    enc = ("<encodings>"
           "<color column='[federated.abc].[sum:Sales:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "</encodings>")
    ir = parse_twb(_workbook(_geo_ws("Sale Map", "Multipolygon", enc)))
    assert ir["worksheets"][0]["visual_type"] == "shape_map"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "azureMap"
    state = _query_state(vis)
    # geo dimension on Category (finest level); colour measure shades via the "Value" saturation well
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "State"
    assert state["Tooltips"]["projections"][0]["field"]["Aggregation"]["Function"] == 0  # Sum(Sales)
    # the recovered map is a real visual, NOT a deferred warning
    assert not any("deferred" in w["reason"] and w["name"] == "Sale Map" for w in ir["warnings"])


def test_v2_6_multipolygon_geometry_signal_recovers_to_shape_map():
    # The <geometry> (generated) encoding ALONE is a sufficient spatial signal -- with the axes
    # empty (no generated lat/lon), a Multipolygon fill over a recognized geography still recovers
    # to a shapeMap, and emit tolerates the leftover geometry encoding (dropped quietly, like lat/lon).
    enc = ("<encodings>"
           "<color column='[federated.abc].[sum:Sales:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "<geometry column='[federated.abc].[Geometry (generated)]' />"
           "</encodings>")
    ir = parse_twb(_workbook(_geo_ws("Spatial", "Multipolygon", enc, rows="", cols="")))
    assert ir["worksheets"][0]["visual_type"] == "shape_map"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "azureMap"
    assert _query_state(vis)["Category"]["projections"][0]["field"]["Column"]["Property"] == "State"


def test_v2_6_polygon_without_spatial_signal_still_defers():
    # A polygon mark over a geo-role dimension + measure but with NO spatial signal (no generated
    # lat/lon on the axes, no <geometry> encoding) is a truly-custom polygon with no built-in
    # topology -> it must still defer, never be guessed into a shapeMap.
    enc = ("<encodings>"
           "<color column='[federated.abc].[sum:Sales:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "</encodings>")
    ir = parse_twb(_workbook(_geo_ws("Custom Polygon", "Polygon", enc, rows="", cols="")))
    assert ir["worksheets"][0]["visual_type"] == "unsupported"
    assert _visual_parts(emit_pbir(ir)) == {}
    assert any("deferred" in w["reason"] and w["name"] == "Custom Polygon" for w in ir["warnings"])


def test_density_and_heatmap_marks_over_geography_rebuild_as_an_azure_heat_layer():
    # REPLACES "...still_defer". The old contract said density/heatmap have "no faithful offline
    # Power BI home" and deferred them -- which produced NO PAGE AT ALL for the worksheet (issue
    # #112: Tableau's own 6-1 Maps sample lost its entire Density Map sheet). azureMap has a native
    # ``heatMapLayer``, which is exactly this mark, so the worksheet is rebuilt instead of dropped.
    enc = ("<encodings>"
           "<color column='[federated.abc].[sum:Sales:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "</encodings>")
    for mark in ("Density", "Heatmap"):
        ir = parse_twb(_workbook(_geo_ws(f"{mark} Map", mark, enc)))
        assert ir["worksheets"][0]["visual_type"] == "density_map", mark
        parts = _visual_parts(emit_pbir(ir))
        assert parts != {}, mark                       # the page is no longer dropped
        vis = list(parts.values())[0]
        assert vis["visual"]["visualType"] == "azureMap", mark
        objs = vis["visual"]["objects"]
        assert objs["heatMapLayer"][0]["properties"]["show"]["expr"]["Literal"]["Value"] == "true"
        # bubbles OFF so the points do not double-draw over the heat surface
        assert objs["bubbleLayer"][0]["properties"]["show"]["expr"]["Literal"]["Value"] == "false"
        state = _query_state(vis)
        assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "State"
        # the weighting measure is the heat layer's intensity field
        assert state["Size"]["projections"][0]["field"]["Aggregation"]["Function"] == 0


def test_a_pie_on_a_map_keeps_its_geography_instead_of_becoming_a_plain_pie():
    # A Pie mark over a geography used to fall through to the chart heuristics and emit a plain
    # pieChart -- the geography SILENTLY dropped, and the output looks finished, which is worse than
    # a degraded map (issue #112). azureMap has no per-point pie, so the faithful degrade is a bubble
    # map, and the lost per-slice split is stated rather than hidden.
    enc = ("<encodings>"
           "<size column='[federated.abc].[sum:Sales:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "</encodings>")
    ir = parse_twb(_workbook(_geo_ws("Pie Chart Map", "Pie", enc)))
    assert ir["worksheets"][0]["visual_type"] == "map"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "azureMap"
    assert _query_state(vis)["Category"]["projections"][0]["field"]["Column"]["Property"] == "State"
    assert any("pie-on-a-map" in w["reason"] for w in ir["warnings"])
def test_symbol_map_circle_mark_with_size_measure():
    enc = ("<encodings>"
           "<size column='[federated.abc].[sum:Sales:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "</encodings>")
    ir = parse_twb(_workbook(_geo_ws("Bubble Map", "Circle", enc)))
    assert ir["worksheets"][0]["visual_type"] == "map"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "azureMap"
    state = _query_state(vis)
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "State"
    assert state["Size"]["projections"][0]["field"]["Aggregation"]["Function"] == 0


def test_symbol_map_color_measure_binds_gradient_not_color_well():
    # A distinct colour MEASURE on a symbol/bubble map binds the PBIR "Gradient" role -- the Bing
    # map "Color saturation" well (a measure), the SAME role the filled map uses. The classic map
    # visual has NO "Color" role, so a colour measure must land on Gradient to shade the bubbles.
    enc = ("<encodings>"
           "<size column='[federated.abc].[sum:Sales:qk]' />"
           "<color column='[federated.abc].[sum:Profit:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "</encodings>")
    ir = parse_twb(_workbook(_geo_ws("Bubble Map", "Circle", enc)))
    assert ir["worksheets"][0]["visual_type"] == "map"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "azureMap"
    state = _query_state(vis)
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "State"
    # size keeps its own measure; the distinct colour measure shades via Gradient, never "Color"
    assert state["Size"]["projections"][0]["queryRef"] == "Sum(Orders.Sales_Amount)"
    assert state["Tooltips"]["projections"][0]["queryRef"] == "Sum(Orders.Profit)"
    assert "Color" not in state


def test_filled_map_categorical_color_binds_series_legend():
    # A categorical (dimension) colour on a filled map is the map LEGEND -> the "Series" role
    # (each area shaded by its legend member), NOT the Gradient saturation well (that is only for
    # a colour MEASURE). Geo stays on Category at the finest level; no measure -> no Gradient.
    enc = ("<encodings>"
           "<color column='[federated.abc].[none:Region:nk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "</encodings>")
    ir = parse_twb(_workbook(_geo_ws("Region Map", "Automatic", enc, rows="", cols="")))
    assert ir["worksheets"][0]["visual_type"] == "filled_map"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "azureMap"
    state = _query_state(vis)
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "State"
    assert state["Series"]["projections"][0]["field"]["Column"]["Property"] == "Region"
    assert "Gradient" not in state and "Value" not in state   # a dimension colour is a legend, not a saturation measure


def test_symbol_map_categorical_color_binds_series_legend():
    # A categorical (dimension) colour on a symbol/bubble map binds the "Series" legend role
    # (bubbles coloured by member), distinct from a colour MEASURE (which would bind Gradient).
    enc = ("<encodings>"
           "<size column='[federated.abc].[sum:Sales:qk]' />"
           "<color column='[federated.abc].[none:Region:nk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "</encodings>")
    ir = parse_twb(_workbook(_geo_ws("Bubble Legend Map", "Circle", enc)))
    assert ir["worksheets"][0]["visual_type"] == "map"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "azureMap"
    state = _query_state(vis)
    assert state["Category"]["projections"][0]["field"]["Column"]["Property"] == "State"
    assert state["Size"]["projections"][0]["field"]["Aggregation"]["Function"] == 0
    assert state["Series"]["projections"][0]["field"]["Column"]["Property"] == "Region"
    assert "Gradient" not in state and "Value" not in state


# -- sf-npo Lesson 8: symbol-map bubble-size legibility caveat ----------------------------------
_CI_AVG_SALES = ("<column-instance column='[Sales]' derivation='Avg' "
                 "name='[avg:Sales:qk]' pivot='key' type='quantitative' />")


def test_symbol_map_average_size_measure_emits_bubble_legibility_caveat():
    # sf-npo Lesson 8: a symbol map whose bubble Size is an AVERAGE renders near-uniform radii --
    # undifferentiated dots. The author's measure is kept (faithful: it still binds Size), but a
    # caveat flags it so the migrator can suggest a count/sum measure for legible bubbles.
    enc = ("<encodings>"
           "<size column='[federated.abc].[avg:Sales:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "</encodings>")
    ws = _worksheet("Bubble Map", "Circle", encodings=enc,
                    rows="[federated.abc].[Latitude (generated)]",
                    cols="[federated.abc].[Longitude (generated)]",
                    deps_extra=_INST + _CI_AVG_SALES)
    res = migrate_twb_to_pbir(_workbook(ws))
    assert res["ir"]["worksheets"][0]["visual_type"] == "map"
    # faithful: the average measure still binds the Size role (Aggregation Function 1 == Avg)
    state = _query_state(list(_visual_parts(res["parts"]).values())[0])
    assert state["Size"]["projections"][0]["field"]["Aggregation"]["Function"] == 1
    caveats = [w for w in res["warnings"]
               if w["name"] == "Bubble Map" and "differentiable" in w["reason"]]
    assert len(caveats) == 1
    assert "average" in caveats[0]["reason"]


def test_symbol_map_sum_size_measure_emits_no_size_caveat():
    # Control: a sum-sized symbol map produces differentiable bubbles, so no legibility caveat.
    enc = ("<encodings>"
           "<size column='[federated.abc].[sum:Sales:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "</encodings>")
    ws = _worksheet("Bubble Map", "Circle", encodings=enc,
                    rows="[federated.abc].[Latitude (generated)]",
                    cols="[federated.abc].[Longitude (generated)]",
                    deps_extra=_INST)
    res = migrate_twb_to_pbir(_workbook(ws))
    assert res["ir"]["worksheets"][0]["visual_type"] == "map"
    assert not any("differentiable" in w["reason"] for w in res["warnings"])


def test_geo_dimension_on_axis_is_not_a_map():
    # State on a column AXIS (not Detail) with a measure -> an ordinary bar/column chart, not
    # a map. This is the anti-hijack guard: a geographic dimension alone must not force a map.
    ws = _worksheet("Sales by State Bars", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:State:nk]",
                    deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "column"
    assert _visual_parts(emit_pbir(ir))  # a real chart is emitted


def test_geo_detail_without_spatial_signal_does_not_force_map():
    # geo dim on Detail but mark is automatic and there is NO generated lat/lon and no
    # geometry -> not enough signal to call it a map; it must not emit a filledMap.
    enc = ("<encodings>"
           "<color column='[federated.abc].[sum:Sales:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "</encodings>")
    ws = _worksheet("Ambiguous Geo", "Automatic", rows="", cols="", deps_extra=_INST,
                    encodings=enc)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] != "filled_map"



def test_aggregate_filter_is_not_emitted_as_a_slicer():
    filt = "<filter class='quantitative' column='[federated.abc].[sum:Sales:qk]' />"
    ws = _worksheet("AggFilter", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, filters=filt)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["filters"] == []
    assert any("aggregate/measure filter" in x["reason"] for x in ir["warnings"])
    slicers = [v for v in _visual_parts(emit_pbir(ir)).values()
               if v["visual"]["visualType"] == "slicer"]
    assert slicers == []


# -- parameter-driven sheet swap (deterministic recognition) -------------------
_PARAMS_DS = """
    <datasource caption='Parameters' name='Parameters'>
      <column caption='view swap' datatype='string' name='[Parameter 1]' role='measure' type='nominal' value='&quot;1&quot;'>
        <members>
          <member value='&quot;1&quot;' alias='line' />
          <member value='&quot;2&quot;' alias='waterfall' />
        </members>
      </column>
    </datasource>"""
_DATE_PARAM_DS = """
    <datasource caption='Parameters' name='Parameters'>
      <column caption='Start Date' datatype='date' name='[Start Param]' role='measure'
              type='quantitative' value='#2020-01-01#'>
        <calculation class='tableau' formula='#2020-01-01#' />
      </column>
    </datasource>"""

# a pure passthrough control calc ([Parameters].[id]) + its column-instance, added to a worksheet's
# datasource-dependencies; a categorical filter pinned to one of its members gates the whole sheet.
_SWAP_CTRL_CALC = """
            <column caption='Ctrl' datatype='string' name='[CalcCtrl]' role='dimension' type='nominal'>
              <calculation class='tableau' formula='[Parameters].[Parameter 1]' />
            </column>
            <column-instance column='[CalcCtrl]' derivation='None' name='[none:CalcCtrl:nk]' pivot='key' type='nominal' />"""


def _workbook_with_params(worksheets, dashboards=""):
    datasources = _DATASOURCE.replace("</datasources>", _PARAMS_DS + "\n  </datasources>")
    return (
        "<?xml version='1.0' encoding='utf-8' ?>\n<workbook>"
        + datasources
        + "<worksheets>" + worksheets + "</worksheets>"
        + ("<dashboards>" + dashboards + "</dashboards>" if dashboards else "")
        + "</workbook>"
    )


def _workbook_with_custom_params(worksheets, param_ds, dashboards=""):
    datasources = _DATASOURCE.replace("</datasources>", param_ds + "\n  </datasources>")
    return (
        "<?xml version='1.0' encoding='utf-8' ?>\n<workbook>"
        + datasources
        + "<worksheets>" + worksheets + "</worksheets>"
        + ("<dashboards>" + dashboards + "</dashboards>" if dashboards else "")
        + "</workbook>"
    )


def _swap_filter(member):
    return ("<filter class='categorical' column='[federated.abc].[none:CalcCtrl:nk]'>"
            "<groupfilter function='member' member='&quot;" + member + "&quot;' "
            "level='[none:CalcCtrl:nk]' /></filter>")


def _swap_filter_quant(value):
    """Tableau's NUMERIC swap pin: a quantitative range degenerated to a single value."""
    return ("<filter class='quantitative' column='[federated.abc].[none:CalcCtrl:nk]' "
            "included-values='in-range'>"
            f"<min>{value}</min><max>{value}</max></filter>")


def test_numeric_sheet_swap_pin_is_recognised_not_warned_as_measure_filter():
    # Tableau writes a swap pin two ways: a discrete control emits a CATEGORICAL member list, a
    # NUMERIC one emits a quantitative range degenerated to a single value (min == max, "show this
    # sheet when the parameter equals N"). Only the categorical form was recognised, so every numeric
    # swap fell through to the aggregate/measure-filter warning and the worksheet lost its control --
    # 8 identical warnings on one real workbook for a single pair of PY-vs-Goal KPI sheets.
    ws1 = _worksheet("GoalSheet", "Bar",
                     rows="[federated.abc].[sum:Sales:qk]",
                     cols="[federated.abc].[none:Category:nk]",
                     deps_extra=_INST + _SWAP_CTRL_CALC, filters=_swap_filter_quant("2"))
    ws2 = _worksheet("PYSheet", "Bar",
                     rows="[federated.abc].[sum:Profit:qk]",
                     cols="[federated.abc].[none:Category:nk]",
                     deps_extra=_INST + _SWAP_CTRL_CALC, filters=_swap_filter_quant("1"))
    ir = parse_twb(_workbook_with_params(ws1 + ws2))

    # recognised as a swap control on each sheet, pinned to its own value ...
    by_ws = {w["name"]: w["swap_controls"] for w in ir["worksheets"]}
    assert by_ws["GoalSheet"][0]["param_id"] == "Parameter 1"
    assert by_ws["GoalSheet"][0]["members"] == ["2"]
    assert by_ws["PYSheet"][0]["members"] == ["1"]
    # ... never mis-warned as an unmappable aggregate/measure filter ...
    assert not any("aggregate/measure filter" in x["reason"] for x in ir["warnings"])
    # ... and it is NOT emitted as a real data filter on the sheet.
    for w in ir["worksheets"]:
        assert w["filters"] == []


def test_open_or_spanning_range_on_a_passthrough_is_still_a_real_filter():
    # Fail-closed guard: only a CLOSED, DEGENERATE range (min == max) is a swap pin. A genuine
    # spanning range on the same passthrough calc is a real data restriction and must NOT be
    # silently reclassified as a visibility control.
    span = ("<filter class='quantitative' column='[federated.abc].[none:CalcCtrl:nk]' "
            "included-values='in-range'><min>1</min><max>3</max></filter>")
    ws = _worksheet("Spanning", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + _SWAP_CTRL_CALC, filters=span)
    ir = parse_twb(_workbook_with_params(ws))
    assert ir["worksheets"][0]["swap_controls"] == []


@pytest.mark.parametrize("bounds, label", [
    ("<min>5</min>", "half-open low"),
    ("<max>5</max>", "half-open high"),
    ("", "unbounded"),
])
def test_half_open_range_on_a_passthrough_is_never_a_swap_pin(bounds, label):
    # An absent bound is NOT equality. Both bounds must be PRESENT before comparing them -- comparing
    # two missing bounds stringwise ("None" == "None") reads as degenerate and would pin the control
    # to the literal member "None", inventing a swap out of an open-ended range. Tableau writes
    # genuinely half-open ranges ("at least 5"), so this is a reachable shape, not a theoretical one.
    filt = ("<filter class='quantitative' column='[federated.abc].[none:CalcCtrl:nk]' "
            f"included-values='in-range'>{bounds}</filter>")
    ws = _worksheet("HalfOpen", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + _SWAP_CTRL_CALC, filters=filt)
    ir = parse_twb(_workbook_with_params(ws))
    assert ir["worksheets"][0]["swap_controls"] == [], label


def test_parameter_sheet_swap_is_grouped_and_not_warned_as_measure_filter():
    ws1 = _worksheet("LineSheet", "Bar",
                     rows="[federated.abc].[sum:Sales:qk]",
                     cols="[federated.abc].[none:Category:nk]",
                     deps_extra=_INST + _SWAP_CTRL_CALC, filters=_swap_filter("1"))
    ws2 = _worksheet("WaterfallSheet", "Bar",
                     rows="[federated.abc].[sum:Profit:qk]",
                     cols="[federated.abc].[none:Category:nk]",
                     deps_extra=_INST + _SWAP_CTRL_CALC, filters=_swap_filter("2"))
    dash = ("<dashboard name='Dash'><zones>"
            "<zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='90000' w='90000' x='5000' y='5000' name='LineSheet' id='2' />"
            "<zone h='90000' w='90000' x='5000' y='5000' name='WaterfallSheet' id='3' />"
            "</zone></zones></dashboard>")
    ir = parse_twb(_workbook_with_params(ws1 + ws2, dash))

    swaps = ir["sheet_swaps"]
    assert len(swaps) == 1
    g = swaps[0]
    assert g["param_caption"] == "view swap"
    assert g["dashboard"] == "Dash"
    by_ws = {a["worksheet"]: a["shown_for"] for a in g["assignments"]}
    assert set(by_ws) == {"LineSheet", "WaterfallSheet"}
    assert by_ws["LineSheet"][0]["value"] == "1" and by_ws["LineSheet"][0]["alias"] == "line"
    assert by_ws["WaterfallSheet"][0]["alias"] == "waterfall"

    # the passthrough control is NOT mis-warned as an unmappable measure filter, and is not
    # emitted as a real data filter / slicer ...
    assert not any("aggregate/measure filter" in x["reason"] for x in ir["warnings"])
    for w in ir["worksheets"]:
        assert w["filters"] == []
    # ... it surfaces ONE precise swap note instead ...
    assert sum("parameter-driven sheet swap" in x["reason"] for x in ir["warnings"]) == 1
    # ... and both underlying worksheets still rebuild as their own (non-slicer) visuals.
    parts = _visual_parts(emit_pbir(ir))
    assert len([v for v in parts.values() if v["visual"]["visualType"] != "slicer"]) >= 2
    assert [v for v in parts.values() if v["visual"]["visualType"] == "slicer"] == []


def test_real_param_comparison_filter_still_warns_and_is_not_a_swap():
    # a calc that genuinely COMPARES against a parameter is not a passthrough control -> it keeps
    # its ordinary (warned) measure-filter handling; the narrow guard must not swallow it.
    calc = ("<column caption='Cmp' datatype='boolean' name='[Cmp]' role='dimension' type='nominal'>"
            "<calculation class='tableau' formula='[Sales] &gt; [Parameters].[Parameter 1]' />"
            "</column>"
            "<column-instance column='[Cmp]' derivation='None' name='[none:Cmp:nk]' "
            "pivot='key' type='nominal' />")
    filt = ("<filter class='categorical' column='[federated.abc].[none:Cmp:nk]'>"
            "<groupfilter function='member' member='true' level='[none:Cmp:nk]' /></filter>")
    ws = _worksheet("Cmp", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + calc, filters=filt)
    ir = parse_twb(_workbook_with_params(ws))
    assert ir["sheet_swaps"] == []
    assert any("aggregate/measure filter" in x["reason"] for x in ir["warnings"])


def test_lone_param_gated_sheet_is_not_a_swap_group():
    ws = _worksheet("Solo", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + _SWAP_CTRL_CALC, filters=_swap_filter("1"))
    ir = parse_twb(_workbook_with_params(ws))
    # one gated sheet alone is a visibility toggle, not a swap pair -> no group, no swap note ...
    assert ir["sheet_swaps"] == []
    assert not any("parameter-driven sheet swap" in x["reason"] for x in ir["warnings"])
    # ... but the control is still recognised (not mis-warned) and recorded for a later rebuild.
    assert not any("aggregate/measure filter" in x["reason"] for x in ir["warnings"])
    assert ir["worksheets"][0]["swap_controls"][0]["param_id"] == "Parameter 1"


# -- dashboard parameter controls (hamburger filters): structural capture + honest warning ----
def _paramctrl_zone(pid, x=78833, y=9500, mode=None):
    mode_attr = f"mode='{mode}' " if mode else ""
    return (f"<zone h='9333' w='16000' x='{x}' y='{y}' {mode_attr}type-v2='paramctrl' "
            f"param='[Parameters].[{pid}]' id='9' />")


def test_parameter_control_zone_captured_with_caption_and_warned():
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    dash = ("<dashboard name='Dash'><zones>"
            "<zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='90000' w='60000' x='0' y='0' name='Sales by Category' id='2' />"
            + _paramctrl_zone("Parameter 1") +
            "</zone></zones></dashboard>")
    ir = parse_twb(_workbook_with_params(ws, dash))

    pcs = ir["parameter_controls"]
    assert len(pcs) == 1
    rec = pcs[0]
    assert rec["caption"] == "view swap"          # resolved from the Parameters datasource
    assert rec["param_id"] == "Parameter 1"
    assert rec["datatype"] == "string"
    assert rec["dashboard"] == "Dash"
    assert rec["position"]["x"] == 78833 and rec["position"]["w"] == 16000
    # one honest per-control warning, warn-never-wrong (never silently dropped) ...
    pc_warns = [w for w in ir["warnings"] if "parameter control 'view swap'" in w["reason"]]
    assert len(pc_warns) == 1
    assert pc_warns[0]["scope"] == "dashboard"
    # ... and the control is NOT rebuilt as a slicer yet (no target column identified) while the
    # real worksheet visual still emits, and the paramctrl zone is not mistaken for a worksheet zone.
    parts = _visual_parts(emit_pbir(ir))
    assert [v for v in parts.values() if v["visual"]["visualType"] == "slicer"] == []
    mains = [v for v in parts.values() if v["visual"]["visualType"] != "slicer"]
    assert len(mains) == 1


def test_parameter_control_in_device_layout_not_double_counted():
    # The pilot's paramctrl zones appear once in the primary layout AND again in the phone
    # devicelayout; the control must be captured + warned exactly once (no phone-scale duplicate).
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    primary = ("<zone h='100000' w='100000' x='0' y='0'>"
               "<zone h='90000' w='60000' x='0' y='0' name='Sales by Category' id='2' />"
               + _paramctrl_zone("Parameter 1") + "</zone>")
    dash = ("<dashboard name='Dash'>"
            "<zones>" + primary + "</zones>"
            "<devicelayouts><devicelayout name='Phone'>"
            "<zones>" + primary + "</zones>"
            "</devicelayout></devicelayouts></dashboard>")
    ir = parse_twb(_workbook_with_params(ws, dash))
    assert len(ir["parameter_controls"]) == 1
    assert sum("parameter control" in w["reason"] for w in ir["warnings"]) == 1


def test_parameter_control_unknown_param_falls_back_to_id():
    # An unresolved parameter id is never dropped: caption falls back to the id, datatype is None.
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    dash = ("<dashboard name='Dash'><zones>"
            "<zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='90000' w='60000' x='0' y='0' name='Sales by Category' id='2' />"
            + _paramctrl_zone("Parameter 9999 Missing") +
            "</zone></zones></dashboard>")
    ir = parse_twb(_workbook_with_params(ws, dash))
    pcs = ir["parameter_controls"]
    assert len(pcs) == 1
    assert pcs[0]["caption"] == "Parameter 9999 Missing"
    assert pcs[0]["datatype"] is None
    assert any("parameter control 'Parameter 9999 Missing'" in w["reason"]
               for w in ir["warnings"])


def test_norm_param_key_strips_brackets_space_and_casefolds():
    # The model build keys param_binding slicers WITH brackets ([Parameter 001...]); a dashboard
    # paramctrl zone yields the bracket-stripped id. Normalization must bridge the two forms.
    assert _norm_param_key("[Parameter 0014172372426784]") == "parameter 0014172372426784"
    assert _norm_param_key("Parameter 0014172372426784") == "parameter 0014172372426784"
    assert _norm_param_key("  [ParaM 1] ") == "param 1"
    assert _norm_param_key(None) == ""


def _goal_label_workbook():
    goal = ("<column caption='Goal' datatype='integer' name='[Parameter 3]' role='measure' "
            "type='quantitative' param-domain-type='any' value='7'>"
            "<calculation class='tableau' formula='7' /></column>")
    ws = _worksheet(
        "Sales and Goal", "Text", rows="", cols="", deps_extra=_INST,
        encodings=("<encodings><text column='[federated.abc].[sum:Sales:qk]' />"
                   "<text column='[Parameters].[Parameter 3]' /></encodings>"),
    ).replace("</view>", f"<datasource-dependencies datasource='Parameters'>{goal}"
                         "</datasource-dependencies></view>")
    return _workbook_with_custom_params(ws, f"<datasource name='Parameters'>{goal}</datasource>")


def test_direct_parameter_label_binds_to_the_models_scalar_reader_by_id():
    xml = _goal_label_workbook().replace(
        "<text column='[Parameters].[Parameter 3]' />",
        "<text column='[federated.abc].[sum:Parameter 3:qk]' />"
        "<label column='[Parameters].[Parameter 3]' />",
    ).replace(
        "<datasource-dependencies datasource='federated.abc'>",
        "<datasource-dependencies datasource='federated.abc'>"
        "<column caption='Goal' datatype='integer' name='[Parameter 3]' role='measure' />"
        "<column-instance column='[Parameter 3]' derivation='Sum' name='[sum:Parameter 3:qk]' />",
    )
    result = migrate_twb_to_pbir(
        xml,
        param_binding={"values": {
            "[Other]": {"table": "Other Picker", "measure": "Other Reader", "caption": "Goal"},
            "[parameter 3]": {"table": "Goal Picker", "measure": "Selected Goal", "caption": "Goal"},
        }},
        field_map={"Goal": {"entity": "Orders", "property": "Wrong Goal"}},
    )
    [visual] = _visual_parts(result["parts"]).values()
    sales, fact_goal, goal = _query_state(visual)["Values"]["projections"]
    assert sales["field"]["Aggregation"]["Expression"]["Column"]["Property"] == "Sales_Amount"
    assert fact_goal["field"]["Aggregation"]["Expression"]["Column"] == {
        "Expression": {"SourceRef": {"Entity": "Orders"}}, "Property": "Wrong Goal",
    }
    assert goal["field"] == {"Measure": {
        "Expression": {"SourceRef": {"Entity": "Goal Picker"}},
        "Property": "Selected Goal",
    }}
    assert goal["nativeQueryRef"] == "Goal"


def test_direct_parameter_label_without_scalar_reader_does_not_guess_by_caption():
    result = migrate_twb_to_pbir(
        _goal_label_workbook(),
        param_binding={"values": {
            "[Other]": {"table": "Other Picker", "measure": "Other Reader", "caption": "Goal"},
        }},
    )
    [visual] = _visual_parts(result["parts"]).values()
    [sales] = _query_state(visual)["Data"]["projections"]
    assert sales["field"]["Aggregation"]["Expression"]["Column"]["Property"] == "Sales_Amount"
    assert any("parameter 'Goal' has no model scalar measure" in w["reason"]
               for w in result["warnings"])


def test_parameter_control_resolved_by_param_binding_emits_slicer_and_clears_warning():
    # When the model build identifies the parameter's target column (param_binding["slicers"]), the
    # dashboard parameter control is rebuilt as a single-select slicer at its OWN zone and its
    # "not rebuilt as a slicer yet" warning is cleared -- even though the model keys the slicer WITH
    # brackets ([Parameter 1]) while the control id is bracket-stripped (Parameter 1).
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    dash = ("<dashboard name='Dash'><zones>"
            "<zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='90000' w='60000' x='0' y='0' name='Sales by Category' id='2' />"
            + _paramctrl_zone("Parameter 1") +
            "</zone></zones></dashboard>")
    pb = {"slicers": {"[Parameter 1]": {"table": "Orders", "column": "Segment",
                                        "single_select": True, "caption": "view swap"}},
          "flags": {}}
    ir = parse_twb(_workbook_with_params(ws, dash), param_binding=pb)

    rec = ir["parameter_controls"][0]
    assert rec["resolved"] == {"table": "Orders", "column": "Segment",
                               "single_select": True, "caption": "view swap"}
    # the standing per-control warning is cleared for a resolved control (no longer "not rebuilt")
    assert not [w for w in ir["warnings"] if "parameter control 'view swap'" in w["reason"]]

    parts = _visual_parts(emit_pbir(ir))
    slicers = [v for v in parts.values() if v["visual"]["visualType"] == "slicer"]
    assert len(slicers) == 1
    proj = slicers[0]["visual"]["query"]["queryState"]["Values"]["projections"][0]
    assert proj["queryRef"] == "Orders.Segment"


def test_parameter_control_not_in_binding_still_warns_and_emits_no_slicer():
    # A control the model did NOT resolve keeps its honest warning and is not rebuilt (warn-never-wrong):
    # an unrelated slicer binding must never bind a different control.
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    dash = ("<dashboard name='Dash'><zones>"
            "<zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='90000' w='60000' x='0' y='0' name='Sales by Category' id='2' />"
            + _paramctrl_zone("Parameter 1") +
            "</zone></zones></dashboard>")
    pb = {"slicers": {"[Parameter 9999]": {"table": "Orders", "column": "Region",
                                           "single_select": True}}, "flags": {}}
    ir = parse_twb(_workbook_with_params(ws, dash), param_binding=pb)

    assert "resolved" not in ir["parameter_controls"][0]
    assert [w for w in ir["warnings"] if "parameter control 'view swap'" in w["reason"]]
    parts = _visual_parts(emit_pbir(ir))
    assert [v for v in parts.values() if v["visual"]["visualType"] == "slicer"] == []


def test_migrate_twb_to_pbir_accepts_param_binding_and_places_slicer_in_dashboard_zone():
    # End-to-end through the one-call entry: a resolved control's slicer lands on the dashboard page
    # scaled into the page frame (so it sits where the Tableau control was, not off-canvas).
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    dash = ("<dashboard name='Dash'><zones>"
            "<zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='90000' w='60000' x='0' y='0' name='Sales by Category' id='2' />"
            + _paramctrl_zone("Parameter 1", x=80000, y=10000) +
            "</zone></zones></dashboard>")
    pb = {"slicers": {"[Parameter 1]": {"table": "Orders", "column": "Segment",
                                        "single_select": True, "caption": "view swap"}}}
    res = migrate_twb_to_pbir(_workbook_with_params(ws, dash), param_binding=pb)
    slicer_parts = [k for k in res["parts"] if "/paramslicer-" in k]
    assert len(slicer_parts) == 1
    v = json.loads(res["parts"][slicer_parts[0]])
    assert v["visual"]["visualType"] == "slicer"
    # placed within the page frame (x scaled from the ~0.8 fractional zone position)
    pos = v["position"]
    assert 0 <= pos["x"] <= PAGE_WIDTH and 0 <= pos["y"] <= PAGE_HEIGHT
    assert pos["x"] > PAGE_WIDTH / 2  # the control was on the right (x=80000 of 100000)


def test_date_parameter_control_emits_saved_date_preselection():
    # A resolved date/datetime parameter control must open on the saved scalar date instead of
    # Power BI's default "All". The fix is generic: it keys on datatype + saved value + resolved
    # picker column, not on any parameter caption.
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    dash = ("<dashboard name='Dash'><zones>"
            "<zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='90000' w='60000' x='0' y='0' name='Sales by Category' id='2' />"
            + _paramctrl_zone("Start Param", mode="datetime") +
            "</zone></zones></dashboard>")
    pb = {"slicers": {"[Start Param]": {"table": "Start Date", "column": "Start Date",
                                        "single_select": True, "caption": "Start Date",
                                        "input_style": "choice"}}}
    res = migrate_twb_to_pbir(
        _workbook_with_custom_params(ws, _DATE_PARAM_DS, dash), param_binding=pb)
    slicer_parts = [k for k in res["parts"] if "/paramslicer-" in k]
    assert len(slicer_parts) == 1
    v = json.loads(res["parts"][slicer_parts[0]])
    gen = (v["visual"].get("objects") or {}).get("general") or []
    pre = gen[0]["properties"]["filter"]["filter"]
    cmp_ = pre["Where"][0]["Condition"]["Comparison"]
    assert cmp_["ComparisonKind"] == 0
    assert cmp_["Left"]["Column"]["Property"] == "Start Date"
    assert cmp_["Right"]["Literal"]["Value"] == "datetime'2020-01-01T00:00:00'"
    assert _slicer_show_mode(v) == "'Dropdown'"
    assert v["visual"]["objects"]["selection"][0]["properties"]["strictSingleSelect"] == (
        {"expr": {"Literal": {"Value": "true"}}})


@pytest.mark.parametrize("domain, expected", [
    ("raw", "'1'"), ("display", "'line'"), ("unknown", None),
])
def test_parameter_control_selection_uses_its_bound_domain(domain, expected):
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    dash = ("<dashboard name='Dash'><zones>"
            "<zone h='100000' w='100000' x='0' y='0'>"
            + _paramctrl_zone("Parameter 1") + "</zone></zones></dashboard>")
    pb = {"slicers": {"[Parameter 1]": {"table": "Orders", "column": "Segment",
                                      "selection_domain": domain}}}
    if expected is None:
        with pytest.raises(ValueError, match="selection_domain"):
            migrate_twb_to_pbir(_workbook_with_params(ws, dash), param_binding=pb)
        return
    result = migrate_twb_to_pbir(_workbook_with_params(ws, dash), param_binding=pb)
    slicers = [json.loads(text) for path, text in result["parts"].items()
               if "/paramslicer-" in path]
    assert len(slicers) == 1
    saved = slicers[0]["visual"]["objects"]["general"][0]["properties"]["filter"]["filter"]
    assert saved["From"][0]["Entity"] == "Orders"
    assert saved["Where"][0]["Condition"]["In"]["Values"][0][0]["Literal"]["Value"] == expected


def test_raw_numeric_parameter_selection_keeps_a_numeric_literal():
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    dash = ("<dashboard name='Dash'><zones>"
            "<zone h='100000' w='100000' x='0' y='0'>"
            + _paramctrl_zone("Parameter 1") + "</zone></zones></dashboard>")
    params = _PARAMS_DS.replace("datatype='string'", "datatype='integer'")
    pb = {"slicers": {"[Parameter 1]": {"table": "Orders", "column": "Units",
                                      "selection_domain": "raw"}}}
    result = migrate_twb_to_pbir(
        _workbook_with_custom_params(ws, params, dash), param_binding=pb)
    slicers = [json.loads(text) for path, text in result["parts"].items()
               if "/paramslicer-" in path]
    assert len(slicers) == 1
    saved = slicers[0]["visual"]["objects"]["general"][0]["properties"]["filter"]["filter"]
    comparison = saved["Where"][0]["Condition"]["Comparison"]
    assert comparison["Left"]["Column"]["Property"] == "Units"
    assert comparison["Right"]["Literal"]["Value"] == "1L"


def test_tableau_param_control_mode_maps_to_pbi_slicer_mode():
    # A Tableau parameter control's ``mode`` decides the slicer face: ``compact`` (Tableau's default
    # single-select presentation) and type-in pickers are DROPDOWNS; ``radio`` / ``slider`` are the
    # in-place List. An absent mode defaults to Dropdown -- compact is Tableau's own default, so an
    # unread control still rebuilds as a dropdown rather than Power BI's default vertical button list.
    assert _tableau_param_control_mode_to_pbi("compact") == "Dropdown"
    assert _tableau_param_control_mode_to_pbi("typein") == "Dropdown"
    assert _tableau_param_control_mode_to_pbi("radio") == "Basic"
    assert _tableau_param_control_mode_to_pbi("slider") == "Basic"
    assert _tableau_param_control_mode_to_pbi(None) == "Dropdown"


def test_compact_parameter_control_slicer_emits_dropdown_mode():
    # A resolved parameter control authored ``mode='compact'`` (a dropdown in Tableau) must emit a
    # slicer with an explicit ``objects.data`` mode of 'Dropdown' -- without it Power BI renders its
    # default vertical List (a stack of buttons), which is exactly the regression this guards.
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    dash = ("<dashboard name='Dash'><zones>"
            "<zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='90000' w='60000' x='0' y='0' name='Sales by Category' id='2' />"
            + _paramctrl_zone("Parameter 1", mode="compact") +
            "</zone></zones></dashboard>")
    pb = {"slicers": {"[Parameter 1]": {"table": "Orders", "column": "Segment",
                                        "single_select": True, "caption": "view swap"}},
          "flags": {}}
    parts = _visual_parts(emit_pbir(parse_twb(_workbook_with_params(ws, dash), param_binding=pb)))
    slicers = [v for v in parts.values() if v["visual"]["visualType"] == "slicer"]
    assert len(slicers) == 1
    assert _slicer_show_mode(slicers[0]) == "'Dropdown'"


def test_radio_parameter_control_slicer_emits_basic_list_mode():
    # A parameter control authored ``mode='radio'`` is an in-place radio LIST -> the slicer's List
    # ('Basic') rendering, not a dropdown (faithful to the source control style).
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    dash = ("<dashboard name='Dash'><zones>"
            "<zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='90000' w='60000' x='0' y='0' name='Sales by Category' id='2' />"
            + _paramctrl_zone("Parameter 1", mode="radio") +
            "</zone></zones></dashboard>")
    pb = {"slicers": {"[Parameter 1]": {"table": "Orders", "column": "Segment",
                                        "single_select": True, "caption": "view swap"}},
          "flags": {}}
    parts = _visual_parts(emit_pbir(parse_twb(_workbook_with_params(ws, dash), param_binding=pb)))
    slicers = [v for v in parts.values() if v["visual"]["visualType"] == "slicer"]
    assert len(slicers) == 1
    assert _slicer_show_mode(slicers[0]) == "'Basic'"



# -- model keep-flag -> visual-level measure filter (param_binding["flags"]) ---
# A translated parameter-driven keep calc (e.g. a relative-date window selector) comes back from the
# model build as a measure in ``param_binding["flags"][<token>] = {entity, measure, value, visuals}``;
# each scoped worksheet's rebuilt visual then carries a visual-level ``[measure] == value`` measure
# filter so it opens on the SAME windowed rows, and the now-obsolete parse-time "aggregate/measure
# filter on '<token>'" warning is dropped for that worksheet. Warn-never-wrong governs the edges: a
# non-numeric value, an empty/absent scope, or a worksheet the workbook lacks leaves the filter
# UNAPPLIED with a warning -- never applied to a guessed set of visuals.
_DATE_FILTER_CALC = (
    "<column caption='Date Filter' datatype='boolean' name='[DateFilterCalc]' "
    "role='measure' type='quantitative'>"
    "<calculation class='tableau' formula='IF LAST()&lt;=15 THEN 1 END' />"
    "</column>"
    "<column-instance column='[DateFilterCalc]' derivation='None' "
    "name='[none:DateFilterCalc:qk]' pivot='key' type='quantitative' />")
_DATE_FILTER_FILT = ("<filter class='quantitative' "
                     "column='[federated.abc].[none:DateFilterCalc:qk]' />")


def _flag_pb(visuals, *, measure="Date Filter", entity="_Measures", value=1, token="Date Filter"):
    return {"flags": {token: {"entity": entity, "measure": measure,
                              "status": "translated", "value": value, "visuals": visuals}}}


def _flagged_line_worksheet(name="Line chart"):
    # a faithful line chart that ALSO carries an aggregate/measure filter on a "Date Filter" calc --
    # so the bare parse warns "aggregate/measure filter on 'Date Filter'" and a flag can supersede it.
    return _worksheet(name, "Line",
                      rows="[federated.abc].[sum:Sales:qk]",
                      cols="[federated.abc].[mn:Order Date:ok]",
                      deps_extra=_INST + _DATE_FILTER_CALC, filters=_DATE_FILTER_FILT)


def _measure_filter_containers(parts):
    out = []
    for v in _visual_parts(parts).values():
        for cont in (v.get("filterConfig") or {}).get("filters", []):
            if "Measure" in cont.get("field", {}):
                out.append(cont)
    return out


def test_flag_filter_container_is_advanced_measure_equals_filter():
    cont = _flag_filter_container("_Measures", "Date Filter", "1L", "flag-x")
    # the top-level field references the measure by its home Entity ...
    assert cont["field"]["Measure"]["Property"] == "Date Filter"
    assert cont["field"]["Measure"]["Expression"]["SourceRef"] == {"Entity": "_Measures"}
    assert cont["type"] == "Advanced"
    assert cont["howCreated"] == "User"
    assert cont["filter"]["From"][0] == {"Name": "f", "Entity": "_Measures", "Type": 0}
    cmp_ = cont["filter"]["Where"][0]["Condition"]["Comparison"]
    assert cmp_["ComparisonKind"] == 0  # Equal
    # ... but the Where comparison reaches it through the From SOURCE alias, never the Entity (an
    # Entity inside Where is a silent filter failure)
    assert cmp_["Left"]["Measure"]["Expression"]["SourceRef"] == {"Source": "f"}
    assert cmp_["Left"]["Measure"]["Property"] == "Date Filter"
    assert cmp_["Right"]["Literal"]["Value"] == "1L"


def test_resolve_visual_flags_maps_each_scoped_worksheet():
    warnings = []
    by_ws = _resolve_visual_flags(_flag_pb(["A", "B"]), {"A": {}, "B": {}}, warnings)
    assert set(by_ws) == {"A", "B"}
    assert len(by_ws["A"]) == 1 and len(by_ws["B"]) == 1
    assert by_ws["A"][0]["field"]["Measure"]["Property"] == "Date Filter"
    lit = by_ws["A"][0]["filter"]["Where"][0]["Condition"]["Comparison"]["Right"]["Literal"]["Value"]
    assert lit == "1L"
    assert warnings == []


def test_resolve_visual_flags_decimal_value_emits_double_literal():
    by_ws = _resolve_visual_flags(_flag_pb(["A"], value=1.5), {"A": {}}, [])
    lit = by_ws["A"][0]["filter"]["Where"][0]["Condition"]["Comparison"]["Right"]["Literal"]["Value"]
    assert lit == "1.5D"


def test_datasource_qualified_flag_clears_only_the_authored_caption_on_its_own_sheet():
    token = "Date Filter (Enrollment)"
    binding = _flag_pb(["Enrollment KPIs"], token=token, measure=token + " Flag")
    binding["flags"][token]["source_caption"] = "Date Filter"
    warnings = [{"scope": "worksheet", "name": sheet,
                 "reason": "aggregate/measure filter on 'Date Filter' is not mapped"}
                for sheet in ("Enrollment KPIs", "Intake KPIs")]
    flags = _resolve_visual_flags(binding, {"Enrollment KPIs": {}, "Intake KPIs": {}}, warnings)
    assert set(flags) == {"Enrollment KPIs"}
    assert flags["Enrollment KPIs"][0]["field"]["Measure"]["Property"] == token + " Flag"
    assert [w["name"] for w in warnings] == ["Intake KPIs"]


def test_resolve_visual_flags_non_numeric_value_warns_and_skips():
    warnings = []
    by_ws = _resolve_visual_flags(_flag_pb(["A"], value="abc"), {"A": {}}, warnings)
    assert by_ws == {}
    assert any("non-numeric keep-value" in w["reason"] for w in warnings)


def test_resolve_visual_flags_empty_visuals_warns_and_skips():
    warnings = []
    by_ws = _resolve_visual_flags(_flag_pb([]), {"A": {}}, warnings)
    assert by_ws == {}
    assert any("no worksheet scope" in w["reason"] for w in warnings)


def test_resolve_visual_flags_unknown_worksheet_warns_and_skips():
    warnings = []
    by_ws = _resolve_visual_flags(_flag_pb(["Ghost"]), {"A": {}}, warnings)
    assert by_ws == {}
    assert any("not in the workbook" in w["reason"] for w in warnings)


def test_drop_resolved_flag_warnings_prunes_only_matching_worksheet_token():
    warnings = [
        {"scope": "worksheet", "name": "Line chart",
         "reason": "manual attention required: aggregate/measure filter on 'Date Filter' (...)"},
        {"scope": "worksheet", "name": "Other",
         "reason": "manual attention required: aggregate/measure filter on 'Date Filter' (...)"},
        {"scope": "worksheet", "name": "Line chart",
         "reason": "manual attention required: date part 'Month' on 'Order Date' (...)"},
    ]
    _drop_resolved_flag_warnings(warnings, [("Line chart", "Date Filter")])
    assert len(warnings) == 2  # only the (Line chart, Date Filter) aggregate warning is removed
    tags = {(w["name"], "aggregate" in w["reason"], "date part" in w["reason"]) for w in warnings}
    assert ("Other", True, False) in tags          # a different worksheet is untouched
    assert ("Line chart", False, True) in tags      # an unrelated warning on the same ws survives


def test_param_binding_flag_applies_measure_filter_to_scoped_visual():
    ws = _flagged_line_worksheet("Line chart")
    ir = parse_twb(_workbook(ws), param_binding=_flag_pb(["Line chart"]))
    assert len(ir["visual_flags"]["Line chart"]) == 1

    conts = _measure_filter_containers(emit_pbir(ir))
    assert len(conts) == 1
    cont = conts[0]
    assert cont["type"] == "Advanced"
    assert cont["field"]["Measure"]["Property"] == "Date Filter"
    cmp_ = cont["filter"]["Where"][0]["Condition"]["Comparison"]
    assert cmp_["ComparisonKind"] == 0
    assert cmp_["Left"]["Measure"]["Expression"]["SourceRef"] == {"Source": "f"}
    assert cmp_["Right"]["Literal"]["Value"] == "1L"


def test_param_binding_flag_clears_aggregate_measure_filter_warning():
    ws = _flagged_line_worksheet("Line chart")
    # The calc is `IF LAST()<=15 THEN 1 END`, so without the flag the worksheet keeps its honest
    # table-calc-filter warning (the class is named now -- the old wording framed it as a missing
    # slicer, which mis-describes the consequence).
    bare = parse_twb(_workbook(ws))
    assert any("table-calc filter on 'Date Filter'" in w["reason"] for w in bare["warnings"])
    # ... and the model keep-flag supersedes it (the visual filters on the measure instead). This
    # sheet carries no other table calc, so hide and exclude are indistinguishable here -- the safe
    # branch of the cascade.
    ir = parse_twb(_workbook(ws), param_binding=_flag_pb(["Line chart"]))
    assert not any("table-calc filter on 'Date Filter'" in w["reason"]
                   for w in ir["warnings"])


def test_param_binding_flag_scoped_to_absent_worksheet_applies_nothing():
    ws = _flagged_line_worksheet("Line chart")
    ir = parse_twb(_workbook(ws), param_binding=_flag_pb(["Ghost sheet"]))
    assert ir["visual_flags"] == {}
    assert any("not in the workbook" in w["reason"] for w in ir["warnings"])
    # warn-never-wrong: the real visual gets NO measure filter (the scope is never guessed) ...
    assert _measure_filter_containers(emit_pbir(ir)) == []
    # ... and the worksheet keeps its own honest table-calc-filter warning
    assert any("table-calc filter on 'Date Filter'" in w["reason"] for w in ir["warnings"])


def test_table_calc_filter_flag_is_declined_when_table_calcs_share_the_view():
    """The cascade guard: hide-vs-exclude only matters when something else spans the boundary.

    ``Date Filter`` is ``IF LAST()<=15 THEN 1 END`` -- a table calc on the Filters shelf, which in
    Tableau HIDES marks after aggregation and leaves the view's other table calcs untouched. The
    visual-level filter this path builds genuinely REMOVES rows, so on a sheet that also carries a
    table calc it would silently re-scope it: same row count, different numbers. That is the one
    failure a row-count check cannot catch, so the flag is declined and the reason is stated.
    """
    ws = _flagged_line_worksheet("Line chart").replace(
        "</rows>", "</rows><table-calc ordering-type='Rows' />", 1)
    ir = parse_twb(_workbook(ws), param_binding=_flag_pb(["Line chart"]))
    assert _measure_filter_containers(emit_pbir(ir)) == []
    assert any("left UNAPPLIED" in w["reason"] and "re-scope" in w["reason"]
               for w in ir["warnings"])


def test_no_flags_leaves_visuals_and_records_untouched():
    ws = _worksheet("Plain", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    res = migrate_twb_to_pbir(_workbook(ws))
    assert res["ir"]["visual_flags"] == {}
    assert _measure_filter_containers(res["parts"]) == []
    assert all("flag_filters" not in r for r in res["candidate_records"])


def test_every_visual_split_out_of_a_worksheet_inherits_its_keep_flag():
    # Measured on a real migration: a worksheet that rebuilds as SEVERAL visuals had its filter
    # applied to only ONE of them. Tableau applies a worksheet filter to the whole worksheet, so an
    # unfiltered sibling silently widens to the entire table -- a KPI card read 1354 against the
    # source's date-ranged 820, shown confidently with no warning. Every derived piece inherits.
    ws = _worksheet("Trellis", "Bar",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="([federated.abc].[sum:Sales:qk] + [federated.abc].[sum:Profit:qk])",
                    deps_extra=_INST + _DATE_FILTER_CALC, filters=_DATE_FILTER_FILT)
    ir = parse_twb(_workbook(ws), param_binding=_flag_pb(["Trellis"]))
    vis = list(_visual_parts(emit_pbir(ir)).values())
    assert len(vis) == 2  # the worksheet fans into one chart per measure ...
    for v in vis:         # ... and NEITHER piece is left unfiltered
        conts = [c for c in (v.get("filterConfig") or {}).get("filters", [])
                 if "Measure" in c.get("field", {})]
        assert len(conts) == 1
        assert conts[0]["field"]["Measure"]["Property"] == "Date Filter"


def test_inherit_flag_filters_never_overwrites_and_is_inert_without_flags():
    from twb_to_pbir import _inherit_flag_filters
    fc = {"filters": [{"name": "flag-x"}]}
    own = {"filters": [{"name": "its-own-narrower-scope"}]}
    a, b = {}, {"filterConfig": own}
    _inherit_flag_filters([a, b], fc)
    assert a["filterConfig"] == fc
    assert b["filterConfig"] is own          # a piece with its own scope keeps it
    assert a["filterConfig"] is not fc       # copied, so pieces never share mutable state
    bare = {}
    _inherit_flag_filters([bare], None)
    assert bare == {}                        # no flags -> byte-for-byte the prior output


def test_migrate_twb_to_pbir_flag_filter_lands_on_part_and_candidate_record():
    ws = _flagged_line_worksheet("Line chart")
    res = migrate_twb_to_pbir(_workbook(ws), param_binding=_flag_pb(["Line chart"]))
    # the emitted visual part carries the measure filter ...
    conts = _measure_filter_containers(res["parts"])
    assert len(conts) == 1
    assert conts[0]["field"]["Measure"]["Property"] == "Date Filter"
    # ... and the candidate record names the applied keep-flag measure (additive fact)
    rec = [r for r in res["candidate_records"] if r["worksheet"] == "Line chart"][0]
    assert rec["flag_filters"] == ["Date Filter"]


# -- multi-datasource: each field binds to its own relation --------------------
def test_multiple_datasources_bind_to_their_own_entities():
    wb = """<?xml version='1.0' encoding='utf-8' ?>
<workbook>
  <datasources>
    <datasource caption='Orders DS' name='ds.orders'>
      <connection class='federated'>
        <relation name='Orders' table='[dbo].[Orders]' type='table' />
        <metadata-records>
          <metadata-record class='column'>
            <remote-name>Category</remote-name><local-name>[Category]</local-name>
            <parent-name>[Orders]</parent-name><local-type>string</local-type>
          </metadata-record>
        </metadata-records>
      </connection>
    </datasource>
    <datasource caption='Returns DS' name='ds.returns'>
      <connection class='federated'>
        <relation name='Returns' table='[dbo].[Returns]' type='table' />
        <metadata-records>
          <metadata-record class='column'>
            <remote-name>Return Reason</remote-name><local-name>[Category]</local-name>
            <parent-name>[Returns]</parent-name><local-type>string</local-type>
          </metadata-record>
          <metadata-record class='column'>
            <remote-name>Qty</remote-name><local-name>[Qty]</local-name>
            <parent-name>[Returns]</parent-name><local-type>integer</local-type>
          </metadata-record>
        </metadata-records>
      </connection>
    </datasource>
  </datasources>
  <worksheets>
    <worksheet name='Returns View'>
      <table>
        <view>
          <datasources><datasource caption='Returns DS' name='ds.returns' /></datasources>
          <datasource-dependencies datasource='ds.returns'>
            <column caption='Category' datatype='string' name='[Category]' role='dimension' type='nominal' />
            <column caption='Qty' datatype='integer' name='[Qty]' role='measure' type='quantitative' />
            <column-instance column='[Category]' derivation='None' name='[none:Category:nk]' pivot='key' type='nominal' />
            <column-instance column='[Qty]' derivation='Sum' name='[sum:Qty:qk]' pivot='key' type='quantitative' />
          </datasource-dependencies>
        </view>
        <panes><pane><mark class='Bar' /></pane></panes>
        <rows>[ds.returns].[sum:Qty:qk]</rows>
        <cols>[ds.returns].[none:Category:nk]</cols>
      </table>
    </worksheet>
  </worksheets>
</workbook>"""
    w = parse_twb(wb)["worksheets"][0]
    cat = w["cols"][0]
    # the SAME local id [Category] resolves to the Returns relation + its remote source column
    assert (cat["entity"], cat["property"]) == ("Returns", "Return_Reason")
    assert (w["rows"][0]["entity"], w["rows"][0]["property"]) == ("Returns", "Qty")


# -- CLI (live-validatable, but tested offline via stdin/stdout, no disk) -------
def test_cli_dry_run_prints_manifest_to_stdout(monkeypatch, capsys):
    import io
    import sys as _sys

    from twb_to_pbir import main

    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    monkeypatch.setattr(_sys, "stdin", io.StringIO(_workbook(ws)))
    rc = main(["-", "--dataset", "Superstore", "--report", "Superstore Report"])
    assert rc == 0

    out = json.loads(capsys.readouterr().out)
    assert "definition.pbir" in out["parts"]
    assert any(p.endswith("visual.json") for p in out["parts"])
    # dataset name flows through to the dataset reference part
    pbir = json.loads(emit_pbir(parse_twb(_workbook(ws)), dataset_name="Superstore")
                      ["definition.pbir"])
    assert pbir["datasetReference"]["byPath"]["path"] == "../Superstore.SemanticModel"


def test_cli_audit_flag_writes_dashboard_audit_sidecar(tmp_path):
    # The opt-in --audit flag writes a Tier-3 dashboard audit request alongside the PBIR, without
    # changing the emitted parts (additive). Mirrors the --worklist sidecar contract.
    from twb_to_pbir import main

    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    twb = tmp_path / "wb.twb"
    twb.write_text(_workbook(ws), encoding="utf-8")
    out_dir = tmp_path / "out"
    audit_path = tmp_path / "audit.json"

    rc = main([str(twb), "-o", str(out_dir), "--report", "R", "--audit", str(audit_path)])
    assert rc == 0
    assert audit_path.exists()
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    assert audit["kind"] == "tableau-fabric-dashboard-audit-request"
    assert audit["summary"]["visuals"] >= 1
    # every audited visual is a real rebuilt visual with a priority and a status
    assert all("priority" in v and "status" in v for v in audit["visuals"])


def test_cli_without_audit_flag_writes_no_sidecar(tmp_path):
    # Additivity: no --audit flag -> the audit is never built and nothing extra is written.
    from twb_to_pbir import main

    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    twb = tmp_path / "wb.twb"
    twb.write_text(_workbook(ws), encoding="utf-8")
    out_dir = tmp_path / "out"

    rc = main([str(twb), "-o", str(out_dir), "--report", "R"])
    assert rc == 0
    assert not (tmp_path / "audit.json").exists()


# -- field-parameter (swap) self-service report --------------------------------
def _fp_specs():
    """Two swap specs (one dimension, one measure) -> a 2-slot self-service table."""
    return [
        {"table_name": "Dim Swap Calc", "display_col": "Dim Swap Calc", "role": "dimension",
         "entries": [
             {"label": "Region", "table": "Orders.csv", "column": "Region",
              "is_measure": False, "order": 0},
             {"label": "Category", "table": "Orders.csv", "column": "Category",
              "is_measure": False, "order": 1}]},
        {"table_name": "Measure Swap", "display_col": "Measure Swap", "role": "measure",
         "entries": [
             {"label": "sales", "table": MEASURES_TABLE, "column": "Total Sales",
              "is_measure": True, "order": 0},
             {"label": "profit", "table": MEASURES_TABLE, "column": "Total Profit",
              "is_measure": True, "order": 1}]},
    ]


def test_field_parameter_table_visual_expands_each_slot():
    specs = _fp_specs()
    vis = field_parameter_table_visual("t", specs, {"x": 0, "y": 0, "width": 100, "height": 100})
    # the swap visual pins the field-parameter schema (the expansion only renders there)
    assert vis["$schema"] == SCHEMA_VISUAL_FP
    well = vis["visual"]["query"]["queryState"]["Values"]
    # one seed projection + one fieldParameters entry per slot, indices sequential, length 1
    assert len(well["projections"]) == len(specs)
    assert [fp["index"] for fp in well["fieldParameters"]] == [0, 1]
    assert all(fp["length"] == 1 for fp in well["fieldParameters"])
    # each fieldParameters entry binds its slot to the parameter's display column
    binds = [(fp["parameterExpr"]["Column"]["Expression"]["SourceRef"]["Entity"],
              fp["parameterExpr"]["Column"]["Property"]) for fp in well["fieldParameters"]]
    assert binds == [("Dim Swap Calc", "Dim Swap Calc"), ("Measure Swap", "Measure Swap")]
    # the dimension seed is a Column ref; the measure seed is a Measure ref
    assert well["projections"][0]["field"]["Column"]["Expression"]["SourceRef"]["Entity"] == "Orders.csv"
    assert well["projections"][1]["field"]["Measure"]["Expression"]["SourceRef"]["Entity"] == MEASURES_TABLE
    # the seed carries the option label (what Desktop writes), queryRef the concrete field
    assert well["projections"][0]["nativeQueryRef"] == "Region"
    assert well["projections"][1]["queryRef"] == f"{MEASURES_TABLE}.Total Sales"


def test_field_parameter_table_visual_skips_specs_with_no_entries():
    specs = _fp_specs() + [{"table_name": "Empty", "display_col": "Empty", "entries": []}]
    well = field_parameter_table_visual("t", specs, {})["visual"]["query"]["queryState"]["Values"]
    assert len(well["projections"]) == 2  # the entry-less spec contributes no slot


def test_field_parameter_slicer_binds_display_column():
    sl = field_parameter_slicer("s", _fp_specs()[0], {"x": 0, "y": 0})
    assert sl["$schema"] == SCHEMA_VISUAL_FP
    assert sl["visual"]["visualType"] == "listSlicer"
    proj = sl["visual"]["query"]["queryState"]["Values"]["projections"][0]
    assert proj["queryRef"] == "Dim Swap Calc.Dim Swap Calc"
    assert proj["nativeQueryRef"] == "Dim Swap Calc"
    assert proj["active"] is True
    assert proj["field"]["Column"]["Expression"]["SourceRef"]["Entity"] == "Dim Swap Calc"


# -- "Grow to fit" column auto-size: the table/matrix column-width DEFAULT --------------------------
def _auto_size_value(vis):
    """Pull columnHeaders[0].autoSizeColumnWidth's literal ('true'/None) from a built visual."""
    ch = (vis["visual"].get("objects") or {}).get("columnHeaders")
    if not ch:
        return None
    return (ch[0].get("properties", {}).get("autoSizeColumnWidth", {})
            .get("expr", {}).get("Literal", {}).get("Value"))


def _col_adjustment_value(vis):
    """Pull columnHeaders[0].columnAdjustment's literal ("'growToFit'"/None) from a built visual."""
    ch = (vis["visual"].get("objects") or {}).get("columnHeaders")
    if not ch:
        return None
    return (ch[0].get("properties", {}).get("columnAdjustment", {})
            .get("expr", {}).get("Literal", {}).get("Value"))


def test_grid_visuals_default_to_grow_to_fit():
    # Every rebuilt table (tableEx) and matrix (pivotTable) opens "Grow to fit": columnAdjustment is
    # the enum the modern "Auto-size behavior" dropdown reads (autoSizeColumnWidth alone resolves to
    # "Fit to content"); the boolean rides along so Power BI never falls back to fixed "Custom" widths.
    for vtype in ("tableEx", "pivotTable"):
        vis = _visual_json("g", vtype, {"x": 0, "y": 0}, {"Values": {"projections": []}})
        assert _col_adjustment_value(vis) == "'growToFit'"
        assert _auto_size_value(vis) == "true"


def test_grid_visuals_emit_no_custom_width_selectors():
    # The per-column columnWidth[] "Custom widths" scaffolding is deliberately NOT emitted -- adding
    # it (even empty) is what flips a grid toward fixed widths.
    for vtype in ("tableEx", "pivotTable"):
        vis = _visual_json("g", vtype, {"x": 0, "y": 0}, {"Values": {"projections": []}})
        assert "columnWidth" not in (vis["visual"].get("objects") or {})


def test_non_grid_visuals_have_no_column_headers_object():
    # Grow-to-fit is a table/matrix-only control; a bar/line/pie/card/slicer stays byte-unchanged
    # (no columnHeaders object at all) -- neither the columnAdjustment enum nor the boolean.
    for vtype in ("clusteredColumnChart", "lineChart", "pieChart", "card", "slicer"):
        vis = _visual_json("n", vtype, {"x": 0, "y": 0}, {"Category": {}})
        assert "columnHeaders" not in (vis["visual"].get("objects") or {})
        assert _col_adjustment_value(vis) is None
        assert _auto_size_value(vis) is None


def test_grow_to_fit_is_merge_safe_with_a_background_gradient():
    # A table that also carries a values background gradient keeps it AND gains grow-to-fit.
    vis = _visual_json("g", "tableEx", {"x": 0, "y": 0}, {"Values": {"projections": []}},
                       value_objects=[{"properties": {"__grad": 1}}])
    assert "values" in vis["visual"]["objects"]
    assert _auto_size_value(vis) == "true"


def test_field_parameter_table_defaults_to_grow_to_fit():
    # The self-service field-parameter table is a real grid the user sees -- same default, no
    # custom-width selectors.
    vis = field_parameter_table_visual(
        "fp", _fp_specs(), {"x": 0, "y": 0, "width": 100, "height": 100})
    assert _auto_size_value(vis) == "true"
    assert "columnWidth" not in (vis["visual"].get("objects") or {})


def test_grow_to_fit_preserves_existing_column_headers_props():
    # setdefault twice: a columnHeaders object a later formatting pass added (header font/colour)
    # keeps its props and merely GAINS autoSizeColumnWidth.
    vis = {"visualType": "tableEx",
           "objects": {"columnHeaders": [{"properties": {"fontColor": "kept"}}]}}
    _apply_grow_to_fit(vis, "tableEx")
    props = vis["objects"]["columnHeaders"][0]["properties"]
    assert props["fontColor"] == "kept"
    assert props["autoSizeColumnWidth"]["expr"]["Literal"]["Value"] == "true"


def test_grow_to_fit_does_not_overwrite_an_explicit_auto_size():
    # A future Tier-2 pass pinning fixed widths (autoSizeColumnWidth=false) is respected, not clobbered.
    vis = {"visualType": "pivotTable",
           "objects": {"columnHeaders": [{"properties": {
               "autoSizeColumnWidth": {"expr": {"Literal": {"Value": "false"}}}}}]}}
    _apply_grow_to_fit(vis, "pivotTable")
    assert (vis["objects"]["columnHeaders"][0]["properties"]
            ["autoSizeColumnWidth"]["expr"]["Literal"]["Value"] == "false")


def test_build_field_parameter_page_writes_table_and_one_slicer_per_spec():
    parts = {}
    page = build_field_parameter_page(parts, _fp_specs(), page_name="pageSS",
                                      display_name="Self-Service Table")
    assert page == "pageSS"
    assert "definition/pages/pageSS/page.json" in parts
    visuals = [json.loads(v) for k, v in parts.items() if k.endswith("visual.json")]
    types = sorted(v["visual"]["visualType"] for v in visuals)
    # one tableEx + one listSlicer per spec (2)
    assert types == ["listSlicer", "listSlicer", "tableEx"]
    table = next(v for v in visuals if v["visual"]["visualType"] == "tableEx")
    assert "fieldParameters" in table["visual"]["query"]["queryState"]["Values"]
    # every emitted part is valid JSON and uses the field-parameter page/visual schemas
    page_json = json.loads(parts["definition/pages/pageSS/page.json"])
    assert page_json["$schema"].endswith("page/2.1.0/schema.json")
    assert all(v["$schema"] == SCHEMA_VISUAL_FP for v in visuals)


def test_build_field_parameter_page_no_specs_returns_none():
    parts = {}
    assert build_field_parameter_page(parts, []) is None
    assert build_field_parameter_page(parts, [{"table_name": "X", "display_col": "X",
                                               "entries": []}]) is None
    assert parts == {}


def test_report_json_part_fp_has_base_theme_and_newer_schema():
    rep = report_json_part_fp()
    # baseTheme is still required (NRE-on-open regression), schema is the swap-report version
    assert rep["themeCollection"]["baseTheme"]["name"]
    assert rep["$schema"].endswith("report/3.3.0/schema.json")


# -- Measure Values / Measure Names expansion (M1.0) --------------------------
# Power BI has no "Measure Names" field: dropping N measures in one value well auto-produces
# the series/column headers, and the implicit "Measure Names" pill must never be bound (a bound
# [Measure Names] would be a dangling ref). The ordered member list comes from the worksheet's
# categorical filter on [:Measure Names] (document = shelf order), with the <manual-sort>
# dictionary as a fallback. These fixtures exercise each routed branch + the deferred ones.

def _mv_filter(members):
    """A categorical [:Measure Names] keep-list: a union+manual group whose member entries fix
    the value-well order (matches real .twb structure; ``user:op`` is plain ``op`` here because
    the test root declares no ``user`` namespace -- the namespaced path is covered by the live
    corpus validation)."""
    gfs = "".join(
        f"<groupfilter function='member' level='[:Measure Names]' "
        f"member='[federated.abc].[{m}]' />" for m in members)
    return ("<filter class='categorical' column='[federated.abc].[:Measure Names]'>"
            "<groupfilter function='union' op='manual'>" + gfs + "</groupfilter>"
            "</filter>")


def _mv_manual_sort(members):
    """The fallback ordering source: a <manual-sort> dictionary of quoted member tokens."""
    bks = "".join(f"<bucket>&quot;[federated.abc].[{m}]&quot;</bucket>" for m in members)
    return ("<manual-sort column='[federated.abc].[:Measure Names]'>"
            "<dictionary>" + bks + "</dictionary></manual-sort>")


def _mv_exclude_filter(excluded):
    """An Exclude action on Measure Names: the listed members are the REMOVED set, not the keep
    list (wrapped in except > level-members + a manual union of the excluded measures)."""
    gfs = "".join(
        f"<groupfilter function='member' member='[federated.abc].[{m}]' />" for m in excluded)
    return ("<filter class='categorical' column='[federated.abc].[:Measure Names]'>"
            "<groupfilter function='except'>"
            "<groupfilter function='level-members' level='[:Measure Names]' />"
            "<groupfilter function='union' op='manual'>" + gfs + "</groupfilter>"
            "</groupfilter></filter>")


# a path-hack spacer: a calculated field whose formula is the constant 0
_DUMMY_CALC = ("<column caption='Path' datatype='integer' name='[Calculation_d]' "
               "role='measure' type='quantitative'>"
               "<calculation class='tableau' formula='0' /></column>"
               "<column-instance column='[Calculation_d]' derivation='None' "
               "name='[none:Calculation_d:qk]' pivot='key' type='quantitative' />")

# a parameter-driven swap calc (a field-parameter pattern, deferred to M1.3)
_SWAP_CALC = ("<column caption='Metric Swap' datatype='real' name='[Calculation_s]' "
              "role='measure' type='quantitative'>"
              "<calculation class='tableau' "
              "formula='CASE [Parameters].[Metric] WHEN 1 THEN SUM([Sales]) END' />"
              "</column>"
              "<column-instance column='[Calculation_s]' derivation='None' "
              "name='[none:Calculation_s:qk]' pivot='key' type='quantitative' />")


def test_measure_values_with_names_on_color_binds_all_measures_no_dangling_ref():
    # [Measure Values]={SUM(Sales),SUM(Profit)} + [Measure Names] on Color -> clustered column
    # with both measures in the value well; the implicit Measure Names pill is never bound.
    enc = "<encodings><color column='[federated.abc].[:Measure Names]' /></encodings>"
    ws = _worksheet("MV Series", "Bar",
                    rows="[federated.abc].[Multiple Values]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, encodings=enc,
                    filters=_mv_filter(["sum:Sales:qk", "sum:Profit:qk"]))
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "column"
    assert w["fidelity_note"] and "implicit" in w["fidelity_note"].lower()
    # a faithful rebuild raises no "no model binding" / caption-fallback noise
    assert ir["warnings"] == []

    state = _query_state(list(_visual_parts(emit_pbir(ir)).values())[0])
    yrefs = [p["queryRef"] for p in state["Y"]["projections"]]
    assert yrefs == ["Sum(Orders.Sales_Amount)", "Sum(Orders.Profit)"]
    assert state["Category"]["projections"][0]["queryRef"] == "Orders.Category"
    blob = json.dumps(state)
    assert "Measure Names" not in blob and "Multiple Values" not in blob


def test_measure_values_path_hack_keeps_line_drops_dummy_defers_bar_reinterpretation():
    # Line mark + Measure Names on Path + a dummy 0 constant member: Tier-1 stays mark-faithful
    # -> drop the constant spacer, bind the one real measure, KEEP the line; line->bar
    # reinterpretation is surfaced in the note and deferred to a styling pass (not silently done).
    enc = "<encodings><path column='[federated.abc].[:Measure Names]' /></encodings>"
    ws = _worksheet("Path Hack", "Line",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="[federated.abc].[Multiple Values]",
                    deps_extra=_INST + _DUMMY_CALC, encodings=enc,
                    filters=_mv_filter(["none:Calculation_d:qk", "sum:Sales:qk"]))
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "line"
    note = w["fidelity_note"].lower()
    assert "path-mark hack" in note and "dummy" in note and "line->bar" in note
    state = _query_state(list(_visual_parts(emit_pbir(ir)).values())[0])
    yrefs = [p["queryRef"] for p in state["Y"]["projections"]]
    assert yrefs == ["Sum(Orders.Sales_Amount)"]
    assert state["Category"]["projections"][0]["queryRef"] == "Orders.Category"
    assert "Calculation_d" not in json.dumps(state)


def test_measure_values_multi_measure_text_table_is_matrix_with_value_columns():
    # measures-as-columns in a crosstab is native in Power BI: a matrix with N value columns.
    enc = "<encodings><text column='[federated.abc].[Multiple Values]' /></encodings>"
    ws = _worksheet("Crosstab", "Text",
                    rows="[federated.abc].[none:Region:nk]",
                    cols="[federated.abc].[:Measure Names]",
                    deps_extra=_INST, encodings=enc,
                    filters=_mv_filter(["sum:Sales:qk", "sum:Profit:qk"]))
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "matrix"
    assert "implicit" in w["fidelity_note"].lower()
    state = _query_state(list(_visual_parts(emit_pbir(ir)).values())[0])
    assert state["Rows"]["projections"][0]["queryRef"] == "Orders.Region"
    vrefs = [p["queryRef"] for p in state["Values"]["projections"]]
    assert vrefs == ["Sum(Orders.Sales_Amount)", "Sum(Orders.Profit)"]
    assert "Measure Names" not in json.dumps(state)


# -- worksheet structural titles (Tier-1: text only, no styling) ---------------
def _only_visual(res):
    vis = list(_visual_parts(res["parts"]).values())
    assert len(vis) == 1
    return vis[0]


def _axis_title_props(vis):
    """The AXIS-TITLE properties a visual carries, keyed ``<axis>.<prop>``.

    Every cartesian visual unconditionally carries a scrollbar-suppression block, so ``objects`` is
    never empty and "no axis styling" can only be asserted on the title keys themselves.
    """
    objs = vis["visual"].get("objects") or {}
    out = {}
    for axis in ("categoryAxis", "valueAxis"):
        props = (objs.get(axis) or [{}])[0].get("properties", {})
        for k, v in props.items():
            if "title" in k.lower():
                out[f"{axis}.{k}"] = v
    return out


def test_static_worksheet_title_emitted_on_visual_container():
    # an authored static caption -> the visual's visualContainerObjects.title.text (single-quoted
    # semantic-query literal), show=true, and the auto field-name subtitle suppressed.
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST,
                    title="<run fontsize='14'>Quarterly Sales</run>")
    res = migrate_twb_to_pbir(_workbook(ws), dataset_name="M", report_name="R")
    assert res["ir"]["worksheets"][0]["title"] == "Quarterly Sales"
    vco = _only_visual(res)["visual"]["visualContainerObjects"]
    assert vco["title"][0]["properties"]["text"]["expr"]["Literal"]["Value"] == "'Quarterly Sales'"
    assert vco["title"][0]["properties"]["show"]["expr"]["Literal"]["Value"] == "true"
    assert vco["subTitle"][0]["properties"]["show"]["expr"]["Literal"]["Value"] == "false"
    assert res["warnings"] == []


# -- Tableau's "Show Title" toggle -------------------------------------------------------------
# Tableau serialises show-title='false' on a dashboard zone ONLY when the author unticks the box,
# so absent means shown. The rule the toggle encodes is unconditional: a hidden title stays hidden
# even when the sheet carries a carefully authored custom caption (authors routinely leave an old
# title in place and just untick the box). And "hidden" has to be SAID -- a Power BI visual with no
# title object renders an auto-generated field-name caption, not a blank.
def _dash_with_zone(ws_name, zone_attrs=""):
    return f"""
    <dashboard name='Overview'>
      <size maxheight='800' maxwidth='1200' />
      <zones>
        <zone h='100000' w='100000' x='0' y='0'>
          <zone h='90000' w='90000' x='5000' y='5000' name='{ws_name}' id='4' {zone_attrs}/>
        </zone>
      </zones>
    </dashboard>"""


def _dash_title_props(res, page_hint="Overview"):
    """The container-title properties of the single worksheet visual on the dashboard page."""
    vis = [v for v in _visual_parts(res["parts"]).values()
           if v["visual"]["visualType"] not in ("slicer", "image", "textbox")]
    assert len(vis) == 1, [v["visual"]["visualType"] for v in vis]
    vco = vis[0]["visual"].get("visualContainerObjects") or {}
    assert "title" in vco, "a worksheet visual must always state its title, shown or hidden"
    return vco["title"][0]["properties"]


def test_zone_show_title_false_hides_the_container_title():
    ws = _worksheet("Trend ATTI", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    res = migrate_twb_to_pbir(
        _workbook(ws, _dash_with_zone("Trend ATTI", "show-title='false' ")),
        dataset_name="M", report_name="R")
    props = _dash_title_props(res)
    assert props["show"]["expr"]["Literal"]["Value"] == "false"
    # hidden means hidden: no caption text rides along to be revealed by a later edit
    assert "text" not in props


def test_zone_show_title_false_beats_a_custom_authored_title():
    # the toggle is unconditional -- an authored caption does NOT override an unticked "Show Title".
    ws = _worksheet("Days to Close Inbound Referrals", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST,
                    title="<run>Days to Close</run>")
    res = migrate_twb_to_pbir(
        _workbook(ws, _dash_with_zone("Days to Close Inbound Referrals", "show-title='false' ")),
        dataset_name="M", report_name="R")
    # the custom title IS parsed -- it is the ZONE that suppresses it, not a failure to read it
    assert res["ir"]["worksheets"][0]["title"] == "Days to Close"
    props = _dash_title_props(res)
    assert props["show"]["expr"]["Literal"]["Value"] == "false"
    assert "Days to Close" not in json.dumps(props)


def test_zone_without_show_title_shows_the_sheet_name_when_uncaptioned():
    # absent show-title == shown, and Tableau's implicit caption is the SHEET NAME.
    ws = _worksheet("Quantity by Location", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    res = migrate_twb_to_pbir(_workbook(ws, _dash_with_zone("Quantity by Location")),
                              dataset_name="M", report_name="R")
    props = _dash_title_props(res)
    assert props["show"]["expr"]["Literal"]["Value"] == "true"
    assert props["text"]["expr"]["Literal"]["Value"] == "'Quantity by Location'"


def test_zone_show_title_true_keeps_the_authored_caption():
    ws = _worksheet("Program Mix", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST,
                    title="<run>Client Program Mix</run>")
    res = migrate_twb_to_pbir(_workbook(ws, _dash_with_zone("Program Mix", "show-title='true' ")),
                              dataset_name="M", report_name="R")
    props = _dash_title_props(res)
    assert props["show"]["expr"]["Literal"]["Value"] == "true"
    assert props["text"]["expr"]["Literal"]["Value"] == "'Client Program Mix'"


def test_zone_shows_title_parser_reads_the_attribute_as_a_disable_flag():
    import xml.etree.ElementTree as _ET
    from twb_to_pbir import _zone_shows_title as shows
    assert shows(_ET.fromstring("<zone name='A'/>")) is True          # absent == shown
    assert shows(_ET.fromstring("<zone name='A' show-title='true'/>")) is True
    assert shows(_ET.fromstring("<zone name='A' show-title='false'/>")) is False
    assert shows(_ET.fromstring("<zone name='A' show-title='FALSE'/>")) is False
    # anything unrecognised falls back to Tableau's own default rather than guessing "hidden"
    assert shows(_ET.fromstring("<zone name='A' show-title='wat'/>")) is True


def test_no_worksheet_visual_ever_leaves_its_title_unstated():
    # The whole point: silence is not neutral. Every worksheet-backed visual must carry an explicit
    # title object, because Power BI's default for a missing one is a shown, auto-generated
    # field-name caption that matches neither the author's title nor a blank.
    ws_a = _worksheet("Shown Sheet", "Bar",
                      rows="[federated.abc].[sum:Sales:qk]",
                      cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    ws_b = _worksheet("Hidden Sheet", "Bar",
                      rows="[federated.abc].[sum:Profit:qk]",
                      cols="[federated.abc].[none:Region:nk]", deps_extra=_INST + _CI_SUM_PROFIT + _CI_REGION)
    dash = """
    <dashboard name='Overview'>
      <size maxheight='800' maxwidth='1200' />
      <zones>
        <zone h='100000' w='100000' x='0' y='0'>
          <zone h='45000' w='90000' x='5000' y='5000' name='Shown Sheet' id='4' />
          <zone h='45000' w='90000' x='5000' y='50000' name='Hidden Sheet' id='5' show-title='false' />
        </zone>
      </zones>
    </dashboard>"""
    res = migrate_twb_to_pbir(_workbook(ws_a + ws_b, dash), dataset_name="M", report_name="R")
    states = {}
    for v in _visual_parts(res["parts"]).values():
        vt = v["visual"]["visualType"]
        vco = v["visual"].get("visualContainerObjects") or {}
        # TOTAL guarantee -- no visual type is exempt. The earlier version of this test skipped
        # slicer/image/textbox, which is exactly how a real gap shipped while this test stayed
        # green: any visual reaching the emitter without a resolvable caption fell through both
        # branches and inherited Power BI's auto-generated field-name title.
        assert "title" in vco, f"{vt} visual left its title unstated"
        shown = vco["title"][0]["properties"]["show"]["expr"]["Literal"]["Value"]
        assert shown in ("true", "false"), f"{vt} title show={shown!r} is not an explicit state"
        if vt in ("slicer", "image", "textbox"):
            continue
        p = vco["title"][0]["properties"]
        states[shown] = p.get("text", {}).get("expr", {}).get("Literal", {}).get("Value")
    assert states == {"true": "'Shown Sheet'", "false": None}


def test_untitled_visual_states_hidden_rather_than_inheriting_pbi_caption():
    # The third case the show/hide fix originally missed: NOT an explicit hide (show_title is not
    # False) and no resolvable caption. Emitting nothing lets Power BI invent "Sum of X by Y", which
    # is neither the author's title nor a blank -- and doubles up with a caption textbox when one was
    # emitted for the zone. The only true statement left is "no title", so say it.
    vis = _visual_json("v1", "clusteredBarChart", {"x": 0, "y": 0},
                       {"Values": {"projections": []}}, title=None)
    props = vis["visual"]["visualContainerObjects"]["title"][0]["properties"]
    assert props["show"]["expr"]["Literal"]["Value"] == "false"
    assert "text" not in props
    # ... and the auto subtitle is suppressed on this path too, exactly as on the explicit-hide path.
    sub = vis["visual"]["visualContainerObjects"]["subTitle"][0]["properties"]
    assert sub["show"]["expr"]["Literal"]["Value"] == "false"
    # An explicit show_title=None must behave identically to omitting it -- None is the default, and
    # the whole point is that a caller who never thought about titles still gets a stated one.
    assert _visual_json("v2", "clusteredBarChart", {"x": 0, "y": 0},
                        {"Values": {"projections": []}}, title=None, show_title=None)[
        "visual"]["visualContainerObjects"] == vis["visual"]["visualContainerObjects"]


def test_dynamic_worksheet_title_deferred_and_warned():
    # a templated title (an escaped <[field]> token) cannot be a static Power BI title -> defer +
    # warn, never emit the broken literal; no token leaks into the report.
    runs = ("<run>Days to Ship for </run><run>&lt;</run>"
            "<run>[federated.abc].[none:Category:nk]</run><run>&gt;</run>")
    ws = _worksheet("DaystoShip", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, title=runs)
    res = migrate_twb_to_pbir(_workbook(ws), dataset_name="M", report_name="R")
    assert res["ir"]["worksheets"][0]["title"] is None
    # Deferred means the TEMPLATE is not emitted -- not that the visual goes uncaptioned. Tableau
    # falls back to the sheet name; leaving the title object off would instead let Power BI invent a
    # field-name caption, which is neither the author's title nor a blank.
    _t = _only_visual(res)["visual"]["visualContainerObjects"]["title"][0]["properties"]
    assert _t["show"]["expr"]["Literal"]["Value"] == "true"
    assert _t["text"]["expr"]["Literal"]["Value"] == "'DaystoShip'"
    assert any("dynamic title" in (w.get("reason") or "") for w in res["warnings"])
    blob = json.dumps(res["parts"])
    assert "Days to Ship for <" not in blob and "&lt;" not in blob


# v2-4: a SUPPORTED visual's DYNAMIC title is resolved (not dropped) when it becomes fully static
# after parameter substitution. A ``Parameters`` datasource carrying p1 -> display 'Program Name'
# is injected alongside the standard one (the parser scans every <datasources> block at root).
_V2_4_PARAM_DS = (
    "<datasources><datasource name='Parameters'>"
    "<column caption='Show by Dimension' name='[p1]' datatype='string' "
    "value='&quot;prog&quot;' alias='Program Name' /></datasource></datasources>")


def _workbook_with_param(ws):
    return _workbook(ws).replace("<worksheets>", _V2_4_PARAM_DS + "<worksheets>", 1)


def test_v2_4_param_dynamic_title_resolved_to_display_value():
    # the core v2-4 win: a title weaving a parameter token resolves to the parameter's CURRENT
    # display value and is KEPT as a static Power BI title (pre-v2-4 it was dropped entirely).
    ws = _worksheet("SalesBy", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST,
                    title="<run>Sales by </run><run>&lt;[Parameters].[p1]&gt;</run>")
    res = migrate_twb_to_pbir(_workbook_with_param(ws), dataset_name="M", report_name="R")
    assert res["ir"]["worksheets"][0]["title"] == "Sales by Program Name"
    vco = _only_visual(res)["visual"]["visualContainerObjects"]
    assert vco["title"][0]["properties"]["text"]["expr"]["Literal"]["Value"] == "'Sales by Program Name'"
    assert any("resolved to its current parameter display value" in (w.get("reason") or "")
               for w in res["warnings"])
    blob = json.dumps(res["parts"])
    assert "[Parameters]" not in blob and "&lt;" not in blob


def test_v2_4_mixed_param_and_field_ref_title_still_dropped():
    # v2-4 is conservative: when a field-ref (or runtime special) REMAINS after parameter
    # substitution, the title is dropped -- stripping it would leave a dangling partial label -- so
    # neither a partial resolve nor a raw token ever reaches the report.
    ws = _worksheet("Mixed", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST,
                    title=("<run>&lt;[Parameters].[p1]&gt;</run><run> for </run>"
                           "<run>&lt;[federated.abc].[none:Category:nk]&gt;</run>"))
    res = migrate_twb_to_pbir(_workbook_with_param(ws), dataset_name="M", report_name="R")
    assert res["ir"]["worksheets"][0]["title"] is None
    # The unresolvable CUSTOM title is dropped, but the visual is still titled -- Tableau falls back
    # to the sheet name, and emitting no title object at all would hand Power BI's auto-generated
    # field-name caption to the reader instead.
    _t = _only_visual(res)["visual"]["visualContainerObjects"]["title"][0]["properties"]
    assert _t["show"]["expr"]["Literal"]["Value"] == "true"
    assert _t["text"]["expr"]["Literal"]["Value"] == "'Mixed'"
    blob = json.dumps(res["parts"])
    assert "Program Name" not in blob and "&lt;" not in blob


def test_v2_4_resolved_param_title_keeps_its_parsed_style():
    # a resolved dynamic title carries the title's authored font styling (title_style is computed
    # whenever a dynamic title is captured, and survives resolution).
    ws = _worksheet("Styled", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST,
                    title="<run fontsize='18'>Sales by </run><run>&lt;[Parameters].[p1]&gt;</run>")
    ir = parse_twb(_workbook_with_param(ws))
    w = ir["worksheets"][0]
    assert w["title"] == "Sales by Program Name"
    assert w["title_style"] is not None
    # the common case (no authored title): Tableau's implicit title is the SHEET NAME, so the visual
    # is titled with it rather than left for Power BI to auto-caption from the field names.
    ws = _worksheet("Plain", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    res = migrate_twb_to_pbir(_workbook(ws))
    assert res["ir"]["worksheets"][0]["title"] is None
    _t = _only_visual(res)["visual"]["visualContainerObjects"]["title"][0]["properties"]
    assert _t["show"]["expr"]["Literal"]["Value"] == "true"
    assert _t["text"]["expr"]["Literal"]["Value"] == "'Plain'"


def test_multi_run_static_title_is_joined():
    # a title split across styled runs joins to the structural text; per-run styling is dropped.
    ws = _worksheet("Split", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST,
                    title="<run fontsize='15'>Sales </run><run fontsize='9'>by Region</run>")
    res = migrate_twb_to_pbir(_workbook(ws))
    assert res["ir"]["worksheets"][0]["title"] == "Sales by Region"
    val = _only_visual(res)["visual"]["visualContainerObjects"]["title"][0]
    assert val["properties"]["text"]["expr"]["Literal"]["Value"] == "'Sales by Region'"


def test_title_apostrophe_is_doubled_in_literal():
    # semantic-query string literal escaping: an apostrophe doubles so the title text stays valid.
    ws = _worksheet("Quoted", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST,
                    title="<run>O'Brien's Q1</run>")
    res = migrate_twb_to_pbir(_workbook(ws))
    val = _only_visual(res)["visual"]["visualContainerObjects"]["title"][0]
    assert val["properties"]["text"]["expr"]["Literal"]["Value"] == "'O''Brien''s Q1'"


def test_title_dropped_for_unsupported_worksheet():
    # an unsupported layout emits no visual, so its authored title is dropped (nothing to title).
    ws = _worksheet("MultiAxis", "Circle",
                    rows="[federated.abc].[none:Category:nk][federated.abc].[none:Region:nk]",
                    cols="[federated.abc].[sum:Sales:qk]",
                    deps_extra=_INST, title="<run>My Title</run>")
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "unsupported"
    assert w["title"] is None


# -- axis-title captions (structural) ------------------------------------------
def _axis_style(*rules):
    # one <style-rule element='axis'> wrapping the given <format attr='title' .../> elements
    return "<style><style-rule element='axis'>" + "".join(rules) + "</style-rule></style>"


@pytest.mark.parametrize("extra, range_type, minimum, expected", [
    ("", "fixed", "-12.75", ("-12.75D", "33.5D")),
    ("", "automatic", "-12.75", None),
    ("", "fixed", "NaN", None),
    ("<encoding attr='space' scope='cols' field='[federated.abc].[avg:Sales:qk]' "
     "field-type='quantitative' range-type='fixed' min='0' max='5'/>", "fixed", "-12.75", None),
])
def test_scatter_fixed_axis_is_display_only(extra, range_type, minimum, expected):
    ws = _worksheet(
        "Scatter with range", "Circle", "[federated.abc].[sum:Profit:qk]",
        "[federated.abc].[avg:Sales:qk]", deps_extra=_INST_AVG,
        encodings="<encodings><lod column='[federated.abc].[none:Category:nk]'/></encodings>",
        style=_axis_style(
            "<format attr='title' scope='cols' field='[federated.abc].[avg:Sales:qk]' "
            "value='Sales per mark'/>",
            f"<encoding attr='space' scope='cols' field='[federated.abc].[avg:Sales:qk]' "
            f"field-type='quantitative' range-type='{range_type}' min='{minimum}' max='33.5'/>",
            "<encoding attr='space' scope='rows' field='[other].[sum:Profit:qk]' "
            "field-type='quantitative' range-type='fixed' min='0' max='1'/>", extra))
    [v] = _visual_parts(migrate_twb_to_pbir(_workbook(ws))["parts"]).values()
    assert v["visual"]["visualType"] == "scatterChart"
    axes = v["visual"]["objects"]
    x = axes["categoryAxis"][0]["properties"]
    assert x["titleText"]["expr"]["Literal"]["Value"] == "'Sales per mark'"
    assert [x[k]["expr"]["Literal"]["Value"] for k in ("start", "end") if k in x] == list(expected or ())
    assert "start" not in axes["valueAxis"][0]["properties"]
    assert "filterConfig" not in v
    assert _query_state(v)["X"]["projections"][0]["field"]["Aggregation"]["Function"] == 1


def _axis_objects_of(res):
    return _only_visual(res)["visual"].get("objects") or {}


def test_custom_category_axis_title_emitted_on_objects():
    # a column chart (dim on cols) with an author-set cols-axis title -> visual.objects.categoryAxis
    # titleText (single-quoted literal) + showAxisTitle:true.
    style = _axis_style("<format attr='title' scope='cols' "
                        "field='[federated.abc].[none:Category:nk]' value='Product Category' />")
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, style=style)
    res = migrate_twb_to_pbir(_workbook(ws), dataset_name="M", report_name="R")
    assert res["ir"]["worksheets"][0]["axis_titles"] == {
        "categoryAxis": {"text": "Product Category", "hide": False}}
    cat = _axis_objects_of(res)["categoryAxis"][0]["properties"]
    assert cat["titleText"]["expr"]["Literal"]["Value"] == "'Product Category'"
    assert cat["showAxisTitle"]["expr"]["Literal"]["Value"] == "true"
    assert "valueAxis" not in _axis_objects_of(res)


@pytest.mark.parametrize("role,override,axis_type,title", [
    ("ok", None, "'Categorical'", "'Product Number'"),
    ("nk", "Catalog ID", "'Categorical'", "'Catalog ID'"),
    ("ok", "", "'Categorical'", None),
    ("qk", None, "'Scalar'", None),
])
def test_integer_category_uses_tableau_continuity_and_caption(role, override, axis_type, title):
    field = ("<column caption='Product Number' datatype='integer' name='[product_id]' "
             "role='dimension' type='ordinal' />")
    pill = (f"<column-instance column='[product_id]' derivation='None' "
            f"name='[none:product_id:{role}]' pivot='key' type='ordinal' />")
    style = (_axis_style(f"<format attr='title' scope='cols' value='{override}' />")
             if override is not None else "")
    ws = _worksheet("Sales by Product ID", "Bar", rows="[federated.abc].[sum:Sales:qk]",
                    cols=f"[federated.abc].[none:product_id:{role}]",
                    deps_extra=_INST + field + pill, style=style)
    res = migrate_twb_to_pbir(
        _workbook(ws), model_table="Orders",
        field_map={"Product Number": {"entity": "Orders", "property": "product_id"}})
    props = _axis_objects_of(res)["categoryAxis"][0]["properties"]
    assert props["axisType"]["expr"]["Literal"]["Value"] == axis_type
    assert props.get("titleText", {}).get("expr", {}).get("Literal", {}).get("Value") == title
    if override == "":
        assert props["showAxisTitle"]["expr"]["Literal"]["Value"] == "false"
    [cat] = _query_state(_only_visual(res))["Category"]["projections"]
    assert cat["field"] == {"Column": {"Expression": {"SourceRef": {"Entity": "Orders"}},
                                      "Property": "product_id"}}


def test_custom_value_axis_title_emitted_on_objects():
    # the measure shelf (rows on a column chart) drives the valueAxis title.
    style = _axis_style("<format attr='title' scope='rows' "
                        "field='[federated.abc].[sum:Sales:qk]' value='Total Sales ($)' />")
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, style=style)
    res = migrate_twb_to_pbir(_workbook(ws), dataset_name="M", report_name="R")
    val = _axis_objects_of(res)["valueAxis"][0]["properties"]
    assert val["titleText"]["expr"]["Literal"]["Value"] == "'Total Sales ($)'"
    assert val["showAxisTitle"]["expr"]["Literal"]["Value"] == "true"


def test_blanked_axis_title_hides_only_the_title():
    # value='' means the author hid the axis title -> showAxisTitle:false, and NO titleText and NO
    # whole-axis show toggle (hiding the title must not hide the whole axis).
    style = _axis_style("<format attr='title' scope='cols' "
                        "field='[federated.abc].[none:Category:nk]' value='' />")
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, style=style)
    res = migrate_twb_to_pbir(_workbook(ws), dataset_name="M", report_name="R")
    assert res["ir"]["worksheets"][0]["axis_titles"] == {
        "categoryAxis": {"text": None, "hide": True}}
    cat = _axis_objects_of(res)["categoryAxis"][0]["properties"]
    assert cat["showAxisTitle"]["expr"]["Literal"]["Value"] == "false"
    assert "titleText" not in cat
    assert "show" not in cat


def test_bar_orientation_maps_dimension_shelf_to_category_axis():
    # a bar chart puts the dimension on ROWS; a rows-axis title must still resolve to categoryAxis
    # (the mapping is by shelf ROLE, not a fixed rows/cols->axis rule).
    style = _axis_style("<format attr='title' scope='rows' "
                        "field='[federated.abc].[none:Category:nk]' value='Category' />")
    ws = _worksheet("Bars", "Bar",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="[federated.abc].[sum:Sales:qk]",
                    deps_extra=_INST, style=style)
    res = migrate_twb_to_pbir(_workbook(ws), dataset_name="M", report_name="R")
    assert res["ir"]["worksheets"][0]["visual_type"] == "bar"
    cat = _axis_objects_of(res)["categoryAxis"][0]["properties"]
    assert cat["titleText"]["expr"]["Literal"]["Value"] == "'Category'"


def test_axis_title_apostrophe_is_doubled_in_literal():
    style = _axis_style("<format attr='title' scope='cols' "
                        "field='[federated.abc].[none:Category:nk]' value=\"Q1 '24\" />")
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, style=style)
    res = migrate_twb_to_pbir(_workbook(ws), dataset_name="M", report_name="R")
    cat = _axis_objects_of(res)["categoryAxis"][0]["properties"]
    assert cat["titleText"]["expr"]["Literal"]["Value"] == "'Q1 ''24'"


def test_no_axis_style_means_no_axis_objects():
    ws = _worksheet("Plain", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    res = migrate_twb_to_pbir(_workbook(ws))
    assert res["ir"]["worksheets"][0]["axis_titles"] == {}
    # Asserted on the AXIS-TITLE keys specifically. Every cartesian visual now carries an unavoidable
    # scrollbar-suppression block (zoom / general / categoryAxis.preferredCategoryWidth), so a blanket
    # "no objects at all" would only be re-testing that block's existence, not this rule.
    assert _axis_title_props(_only_visual(res)) == {}


def test_quick_filter_title_rule_is_not_an_axis_title():
    # a quick-filter caption rule (element='quick-filter', no scope) must NOT leak into axis objects.
    style = ("<style><style-rule element='quick-filter'>"
             "<format attr='title' field='[federated.abc].[none:Category:nk]' value='Pick one' />"
             "</style-rule></style>")
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, style=style)
    res = migrate_twb_to_pbir(_workbook(ws))
    assert res["ir"]["worksheets"][0]["axis_titles"] == {}
    assert _axis_title_props(_only_visual(res)) == {}


def test_non_cartesian_visual_ignores_axis_titles():
    # a matrix has no category-vs-value axis pair, so an axis style-rule is not reproduced.
    enc = "<encodings><text column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    style = _axis_style("<format attr='title' scope='cols' "
                        "field='[federated.abc].[none:Region:nk]' value='Region' />")
    ws = _worksheet("Cross", "Text",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="[federated.abc].[none:Region:nk]",
                    deps_extra=_INST, encodings=enc, style=style)
    res = migrate_twb_to_pbir(_workbook(ws))
    assert res["ir"]["worksheets"][0]["visual_type"] == "matrix"
    assert res["ir"]["worksheets"][0]["axis_titles"] == {}
    # A matrix now always carries a grow-to-fit columnHeaders object; it must still emit NO
    # axis-title objects (categoryAxis / valueAxis) -- the axis style-rule is not reproduced on a grid.
    objects = _only_visual(res)["visual"].get("objects", {})
    assert "categoryAxis" not in objects and "valueAxis" not in objects


# -- sf-npo Lesson 3 regression lock: a bar/column category axis is never suppressed ----------------
# The lesson: on a horizontal barChart the service-name labels live on the CATEGORY axis. A bug that
# confused "hide the axis TITLE" with "hide the whole axis" set categoryAxis.show=false and produced an
# unlabeled "bar cloud". Rule: the emitter emits ONLY axis-TITLE props (showAxisTitle) and NEVER the
# whole-axis `show` toggle, so Power BI's default (show=true) keeps the category labels on. These lock
# that invariant for the exact bar orientation (dimension on ROWS) the lesson came from.
def test_horizontal_bar_renders_category_labels_by_default():
    # No axis override: a horizontal barChart must not suppress its category axis. The emitter writes
    # no categoryAxis.show toggle at all -> defaults to visible; in particular, never show:false.
    ws = _worksheet("Service Bars", "Bar",
                    rows="[federated.abc].[none:Category:nk]",   # dimension on ROWS -> horizontal bar
                    cols="[federated.abc].[sum:Sales:qk]",
                    deps_extra=_INST)
    res = migrate_twb_to_pbir(_workbook(ws))
    assert res["ir"]["worksheets"][0]["visual_type"] == "bar"
    cat = (_axis_objects_of(res).get("categoryAxis") or [{}])[0].get("properties", {})
    assert "show" not in cat


def test_horizontal_bar_category_axis_object_never_carries_show_toggle():
    # Even when a categoryAxis object DOES exist (author set a visible category-axis title), it carries
    # only the title props -- showAxisTitle:true + titleText -- and no whole-axis show toggle.
    style = _axis_style("<format attr='title' scope='rows' "
                        "field='[federated.abc].[none:Category:nk]' value='Service' />")
    ws = _worksheet("Service Bars", "Bar",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="[federated.abc].[sum:Sales:qk]",
                    deps_extra=_INST, style=style)
    res = migrate_twb_to_pbir(_workbook(ws), dataset_name="M", report_name="R")
    cat = _axis_objects_of(res)["categoryAxis"][0]["properties"]
    assert cat["showAxisTitle"]["expr"]["Literal"]["Value"] == "true"
    assert "show" not in cat


def test_horizontal_bar_blanked_category_title_keeps_category_axis_visible():
    # The exact L3 confusion, locked for the bar orientation: blanking the category-axis TITLE (value='')
    # emits showAxisTitle:false but must NEVER set the whole-axis `show` -- the service-name labels stay.
    style = _axis_style("<format attr='title' scope='rows' "
                        "field='[federated.abc].[none:Category:nk]' value='' />")
    ws = _worksheet("Service Bars", "Bar",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="[federated.abc].[sum:Sales:qk]",
                    deps_extra=_INST, style=style)
    res = migrate_twb_to_pbir(_workbook(ws), dataset_name="M", report_name="R")
    assert res["ir"]["worksheets"][0]["visual_type"] == "bar"
    cat = _axis_objects_of(res)["categoryAxis"][0]["properties"]
    assert cat["showAxisTitle"]["expr"]["Literal"]["Value"] == "false"
    assert "show" not in cat


def _ref_line(value_column, formula="average", label="", label_type="none"):
    lbl = f"label='{label}' " if label else ""
    return (f"<reference-line {lbl}label-type='{label_type}' formula='{formula}' "
            f"value-column='{value_column}' scope='per-cell' />")


def test_reference_line_on_card_warns_kpi_target():
    # a single-value card carrying a reference line is a KPI goal/target; Power BI's plain card
    # cannot draw the target, so we keep the faithful value and disclose the deferred overlay.
    ref = _ref_line("[federated.abc].[sum:Profit:qk]", formula="max",
                    label="Goal &lt;Value&gt;", label_type="custom")
    ws = _worksheet("Profit vs Goal", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]", cols="",
                    deps_extra=_INST, pane_extra=ref)
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "card"
    assert w["reference_lines"] == [{"kind": "reference_line", "label": "Goal", "formula": "max"}]
    kpi = [x for x in ir["warnings"]
           if x["name"] == "Profit vs Goal" and "KPI target/goal" in x["reason"]]
    assert len(kpi) == 1 and "Goal" in kpi[0]["reason"]
    # the card itself still emits faithfully
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "cardVisual"


def test_reference_line_on_chart_warns_generic_not_kpi():
    ref = _ref_line("[federated.abc].[sum:Profit:qk]", formula="average")
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, pane_extra=ref)
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "column"
    assert w["reference_lines"] == [
        {"kind": "reference_line", "label": "average of Profit", "formula": "average"}]
    rl = [x for x in ir["warnings"] if x["name"] == "Sales by Category"
          and "reference/target/trend line" in x["reason"]]
    assert len(rl) == 1 and "average of Profit" in rl[0]["reason"]
    assert "KPI target/goal" not in rl[0]["reason"]


def test_reference_line_on_unsupported_worksheet_is_not_warned():
    # an unsupported worksheet is already wholly deferred; its reference line adds no extra noise.
    enc = ("<encodings><color column='[federated.abc].[sum:Sales:qk]' />"
           "<lod column='[federated.abc].[none:Category:nk]' /></encodings>")
    ref = _ref_line("[federated.abc].[sum:Sales:qk]")
    ws = _worksheet("Weird", "Square", rows="", cols="",
                    deps_extra=_INST, encodings=enc, pane_extra=ref)
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "unsupported"
    assert w["reference_lines"] == []
    assert not any("deferred (Tier-2 analytics)" in x["reason"] for x in ir["warnings"])


def test_trend_line_is_deferred_with_warning():
    trend = "<trend-line model-type='linear' />"
    ws = _worksheet("Trend", "Line",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[mn:Order Date:ok]",
                    deps_extra=_INST, pane_extra=trend)
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert {"kind": "trend_line", "label": "trend line", "formula": None} in w["reference_lines"]
    assert any("trend line" in x["reason"] and "deferred (Tier-2 analytics)" in x["reason"]
               for x in ir["warnings"] if x["name"] == "Trend")


def test_no_reference_line_means_empty_list_and_no_warning():
    ws = _worksheet("Plain", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["reference_lines"] == []
    assert not any("deferred (Tier-2 analytics)" in x["reason"] for x in ir["warnings"])


# -- constant reference lines -> Power BI analytics y1AxisReferenceLine (additive, Tier-2 lift) ----
def _const_ref_line(value, label=None, label_type="none", extra_attrs="", child=""):
    """A Tableau ``formula='constant'`` reference line at a fixed numeric ``value`` (the shape a user
    gets by dropping a constant line on a value axis)."""
    lbl = f"label='{label}' " if label else ""
    head = (f"<reference-line {lbl}label-type='{label_type}' formula='constant' "
            f"value='{value}' scope='per-pane' {extra_attrs}")
    return f"{head}>{child}</reference-line>" if child else f"{head}/>"


def _visual_objects_of(res):
    return _only_visual(res)["visual"].get("objects", {})


def test_constant_reference_line_emits_y1_axis_object():
    # a constant target on a value-axis column chart is faithfully rebuilt as a Power BI analytics
    # reference line (y1AxisReferenceLine) carrying the value + custom caption; no Tier-2 defer.
    ref = _const_ref_line(50000, label="Target", label_type="custom")
    ws = _worksheet("Sales vs Target", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, pane_extra=ref)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["visual_type"] == "column"
    assert w["reference_line_constants"] == [{"value": 50000.0, "display_name": "Target"}]
    # the emittable constant does NOT trigger the deferral warning
    assert not any(x["name"] == "Sales vs Target" and "deferred (Tier-2 analytics)" in x["reason"]
                   for x in parse_twb(_workbook(ws))["warnings"])
    res = migrate_twb_to_pbir(_workbook(ws), dataset_name="M", report_name="R")
    rl = _visual_objects_of(res)["y1AxisReferenceLine"]
    assert len(rl) == 1
    props = rl[0]["properties"]
    assert props["value"]["expr"]["Literal"]["Value"] == "50000D"
    assert props["displayName"]["expr"]["Literal"]["Value"] == "'Target'"
    assert props["show"]["expr"]["Literal"]["Value"] == "true"
    assert rl[0]["selector"]["id"] == "Ref0"


def test_constant_reference_line_without_custom_label_omits_display_name():
    # value-only constant (automatic/none label) -> line with a value but no displayName override.
    ref = _const_ref_line(0, label_type="none")
    ws = _worksheet("Break-even", "Line",
                    rows="[federated.abc].[sum:Profit:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, pane_extra=ref)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["reference_line_constants"] == [{"value": 0.0, "display_name": None}]
    res = migrate_twb_to_pbir(_workbook(ws), dataset_name="M", report_name="R")
    rl = _visual_objects_of(res)["y1AxisReferenceLine"]
    assert len(rl) == 1
    assert rl[0]["properties"]["value"]["expr"]["Literal"]["Value"] == "0D"
    assert "displayName" not in rl[0]["properties"]


def test_computed_reference_line_defers_and_emits_no_axis_object():
    # a computed (average) line has no fixed value to place -> stays a Tier-2 defer, and NO
    # approximate analytics object is emitted (warn-never-wrong).
    ref = _ref_line("[federated.abc].[sum:Profit:qk]", formula="average")
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, pane_extra=ref)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["reference_line_constants"] == []
    res = migrate_twb_to_pbir(_workbook(ws), dataset_name="M", report_name="R")
    assert "y1AxisReferenceLine" not in _visual_objects_of(res)
    assert any(x["name"] == "Sales by Category" and "deferred (Tier-2 analytics)" in x["reason"]
               and "average of Profit" in x["reason"]
               for x in res["ir"]["warnings"])


def test_percentage_band_reference_line_defers():
    # a percentage-band distribution is not a single constant line -> defer, no analytics object.
    ref = _const_ref_line(25, extra_attrs="percentage-bands='true'",
                          child="<reference-line-value percentage='60' />")
    ws = _worksheet("Banded", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, pane_extra=ref)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["reference_line_constants"] == []
    res = migrate_twb_to_pbir(_workbook(ws), dataset_name="M", report_name="R")
    assert "y1AxisReferenceLine" not in _visual_objects_of(res)
    assert any(x["name"] == "Banded" and "deferred (Tier-2 analytics)" in x["reason"]
               for x in res["ir"]["warnings"])


def test_constant_reference_line_on_horizontal_bar_emits_y1_axis_object():
    # Verified live in Power BI Desktop 2.161: clusteredBarChart uses y1AxisReferenceLine for its
    # numeric value axis (draws a vertical dashed line at the value).
    ref = _const_ref_line(50000, label="Target", label_type="custom")
    ws = _worksheet("Sales by Cat H", "Bar",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="[federated.abc].[sum:Sales:qk]",
                    deps_extra=_INST, pane_extra=ref)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["visual_type"] == "bar"
    assert w["reference_line_constants"] == [{"value": 50000.0, "display_name": "Target"}]
    res = migrate_twb_to_pbir(_workbook(ws), dataset_name="M", report_name="R")
    rl = _visual_objects_of(res)["y1AxisReferenceLine"]
    assert len(rl) == 1
    assert rl[0]["properties"]["value"]["expr"]["Literal"]["Value"] == "50000D"
    assert rl[0]["properties"]["displayName"]["expr"]["Literal"]["Value"] == "'Target'"


def test_parameter_driven_reference_line_emits_live_measure_binding_on_bar_and_trellis():
    # A <reference-line value-column='[Parameters].[GoalP]' axis-column='...'> binds to the
    # parameter's DAX scalar measure on both single-measure charts and the exact matching band of
    # a measure-trellis (never leaking onto sibling trellis bands).
    inst2 = (
        _INST
        + "<column-instance column='[Profit]' derivation='Sum' name='[sum:Profit:qk]' "
          "pivot='key' type='quantitative' />"
    )
    ref_profit = (
        "<reference-line axis-column='[federated.abc].[sum:Profit:qk]' formula='average' "
        "label-type='none' scope='per-pane' value-column='[Parameters].[GoalP]' />"
    )
    ws = _worksheet("Trellis Goal", "Bar",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="([federated.abc].[sum:Sales:qk] + [federated.abc].[sum:Profit:qk])",
                    deps_extra=inst2, pane_extra=ref_profit)
    pb = {"values": {"[GoalP]": {"table": "Goal", "measure": "Goal Value", "caption": "Profit Goal"}}}
    res = migrate_twb_to_pbir(_workbook(ws), dataset_name="M", report_name="R", param_binding=pb)
    charts = [json.loads(raw) for k, raw in res["parts"].items()
              if "/visuals/" in k and k.endswith("/visual.json")]
    by_y = {}
    for ch in charts:
        y = ch["visual"]["query"]["queryState"]["Y"]["projections"][0]["nativeQueryRef"]
        by_y[y] = ch["visual"].get("objects", {})
    assert set(by_y) == {"Sum of Sales_Amount", "Sum of Profit"}
    assert "y1AxisReferenceLine" not in by_y["Sum of Sales_Amount"]
    rl = by_y["Sum of Profit"]["y1AxisReferenceLine"]
    assert len(rl) == 1
    assert rl[0]["properties"]["value"] == {"expr": {"Measure": {
        "Expression": {"SourceRef": {"Entity": "Goal"}}, "Property": "Goal Value"}}}
    assert rl[0]["properties"]["dataLabelShow"] == {"expr": {"Literal": {"Value": "true"}}}
    assert not any("deferred (Tier-2 analytics)" in w["reason"] for w in res["ir"]["warnings"])


def test_narrow_single_numeric_parameter_slicer_sets_responsive_false_and_hides_slider():
    ws = _worksheet("Sales by Category", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    dash = ("<dashboard name='Dash'><zones>"
            "<zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='80000' w='100000' x='0' y='20000' name='Sales by Category' id='2' />"
            "<zone h='8000' w='10000' x='0' y='0' id='10' type-v2='paramctrl' "
            "param='[Parameters].[GoalP]' mode='type_in' />"
            "</zone></zones></dashboard>")
    params = (
        "<datasource hasconnection='false' inline='true' name='Parameters'>"
        "<column caption='Goal' name='[GoalP]' datatype='integer' role='measure' "
        "type='quantitative' param-domain-type='any' value='7'>"
        "<calculation class='tableau' formula='7' /></column></datasource>"
    )
    pb = {"slicers": {"[GoalP]": {"table": "Goal", "column": "Goal",
                                  "single_select": True, "caption": "Goal",
                                  "input_style": "numeric"}}}
    res = migrate_twb_to_pbir(_workbook_with_custom_params(ws, params, dash), param_binding=pb)
    [slicer] = [json.loads(raw) for k, raw in res["parts"].items() if "/paramslicer-" in k]
    objs = slicer["visual"]["objects"]
    assert objs["data"][0]["properties"]["mode"]["expr"]["Literal"]["Value"] == "'Single'"
    assert objs["data"][0]["properties"]["numericStart"]["expr"]["Literal"]["Value"] == "7D"
    assert objs["slider"][0]["properties"]["show"]["expr"]["Literal"]["Value"] == "false"
    assert objs["general"][0]["properties"]["responsive"]["expr"]["Literal"]["Value"] == "false"


def test_dashboard_scoped_filter_emits_nofilter_visual_interactions():
    # When a dashboard filter card targets >= 2 same-datasource worksheets (Apply to Selected
    # Worksheets) while excluding another same-datasource worksheet on the same dashboard,
    # page.json emits explicit PBIR NoFilter visualInteractions so the excluded sheet is not
    # collapsed by Power BI's default page-wide slicer filtering.
    f_reg = ("<filter class='categorical' column='[federated.abc].[none:Region:nk]'>"
             "<groupfilter function='member' level='[none:Region:nk]' member='\"East\"' /></filter>")
    ws1 = _worksheet("DetailA", "Bar", "[federated.abc].[sum:Sales:qk]",
                     "[federated.abc].[none:Category:nk]", deps_extra=_INST, filters=f_reg)
    ws2 = _worksheet("DetailB", "Bar", "[federated.abc].[sum:Profit:qk]",
                     "[federated.abc].[none:Category:nk]", deps_extra=_INST, filters=f_reg)
    ws3 = _worksheet("AllSummary", "Bar", "[federated.abc].[sum:Sales:qk]",
                     "[federated.abc].[none:Region:nk]", deps_extra=_INST)
    inner = ("<zone h='100000' w='100000' x='0' y='0'>"
             "<zone h='90000' w='30000' x='0' y='10000' name='AllSummary' id='1' />"
             "<zone h='45000' w='70000' x='30000' y='10000' name='DetailA' id='2' />"
             "<zone h='45000' w='70000' x='30000' y='55000' name='DetailB' id='3' />"
             "<zone name='DetailA' param='[federated.abc].[none:Region:nk]' type-v2='filter' "
             "h='8000' w='20000' x='30000' y='0' id='20' /></zone>")
    dash = ("<dashboard name='Dash'><size maxheight='800' maxwidth='1200' />"
            "<zones>" + inner + "</zones></dashboard>")
    parts = emit_pbir(parse_twb(_workbook(ws1 + ws2 + ws3, dash)))
    [page_key] = [k for k in parts if k.endswith("page.json")]
    page = json.loads(parts[page_key])
    vis_by_name = {v["name"]: v for v in _visual_parts(parts).values()}
    [slicer_id] = [n for n, v in vis_by_name.items() if v["visual"]["visualType"] == "slicer"]
    [summary_id] = [
        n for n, v in vis_by_name.items()
        if v["visual"]["visualType"] != "slicer"
        and any(p["queryRef"].endswith(".Region")
                for p in v["visual"]["query"]["queryState"].get("Category", {}).get("projections", []))
    ]
    assert page["visualInteractions"] == [{
        "source": slicer_id,
        "target": summary_id,
        "type": "NoFilter",
    }]


def test_automatic_size_only_map_routes_to_bubble_map_not_choropleth():
    # Tableau's Automatic mark over a geo Detail dimension with a Size measure and no Color shading
    # measure renders a proportional symbol (bubble) map, not a filled choropleth.
    enc = ("<encodings>"
           "<size column='[federated.abc].[sum:Sales:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' />"
           "</encodings>")
    ir = parse_twb(_workbook(_geo_ws("Sales Bubble Map", "Automatic", enc)))
    assert ir["worksheets"][0]["visual_type"] == "map"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "azureMap"
    state = _query_state(vis)
    assert "Size" in state
    assert "referenceLayer" not in (vis["visual"].get("objects") or {})


def test_multi_measure_dashboard_chart_hides_legend_when_no_legend_zone():
    # A dual-axis multi-measure chart on a dashboard with no <zone type='color'> for it emits
    # legend.show=false so Power BI's default multi-series legend does not consume compact charts.
    inst2 = (
        _INST
        + "<column-instance column='[Profit]' derivation='Sum' name='[sum:Profit:qk]' "
          "pivot='key' type='quantitative' />"
    )
    # Dual-axis overlaid pair (two measures on rows with fold='1' on the second pane).
    ws = (
        "<worksheet name='DualBar'><table><view>"
        "<datasources><datasource caption='Orders' name='federated.abc' /></datasources>"
        "<datasource-dependencies datasource='federated.abc'>"
        + inst2
        + "</datasource-dependencies><aggregation value='true' /></view>"
        "<panes>"
        "<pane><mark class='Bar' /></pane>"
        "<pane y-axis-name='[federated.abc].[sum:Sales:qk]'><mark class='Bar' /></pane>"
        "<pane y-axis-name='[federated.abc].[sum:Profit:qk]'><mark class='Bar' /></pane>"
        "</panes>"
        "<rows>([federated.abc].[sum:Sales:qk] + [federated.abc].[sum:Profit:qk])</rows>"
        "<cols>[federated.abc].[none:Category:nk]</cols>"
        "<style><style-rule element='axis'>"
        "<format attr='dual-axis' value='true' />"
        "</style-rule></style></table></worksheet>"
    )
    # Also exercise _legend_objects directly with a 2-measure Y state and no legend_zones.
    from twb_to_pbir import _legend_objects
    leg, fact = _legend_objects(
        {"name": "DualBar", "encodings": {}, "visual_type": "column"},
        {"x": 0, "y": 0, "w": 50000, "h": 50000},
        [],
        "column",
        state={"Y": {"projections": [{"queryRef": "A"}, {"queryRef": "B"}]}},
    )
    assert leg == [{"properties": {"show": {"expr": {"Literal": {"Value": "false"}}}}}]
    assert fact == {"kind": "legend", "status": "hidden"}


def test_dummy_spacer_kpi_card_and_slicer_overlap_nudge():
    # A KPI worksheet whose only row/detail pills are constant spacers (" " or TRUE/FALSE)
    # classifies as VT_CARD with numeric measures ordered headline-first from customized-label,
    # and _resolve_slicer_visual_overlaps eliminates small slicer bottom intrusions cleanly.
    deps = (
        _INST
        + "<column caption='Spacer' datatype='string' name='[Calc_Sp]' role='dimension' type='nominal'>"
          "<calculation class='tableau' formula='&quot; &quot;' /></column>"
        + "<column-instance column='[Calc_Sp]' derivation='None' name='[none:Calc_Sp:nk]' pivot='key' type='nominal' />"
        + "<column-instance column='[Profit]' derivation='Sum' name='[sum:Profit:qk]' pivot='key' type='quantitative' />"
    )
    enc = ("<encodings>"
           "<text column='[federated.abc].[sum:Profit:qk]' />"
           "<text column='[federated.abc].[sum:Sales:qk]' />"
           "</encodings>"
           "<customized-label><formatted-text>"
           "<run bold='true' fontsize='12'>Total Sales</run>"
           "<run fontsize='24'>&lt;[federated.abc].[sum:Sales:qk]&gt;</run>"
           "<run>&lt;[federated.abc].[sum:Profit:qk]&gt;</run>"
           "</formatted-text></customized-label>")
    ws = _worksheet("KPI", "Automatic", rows="[federated.abc].[none:Calc_Sp:nk]", cols="",
                    deps_extra=deps, pane_extra=enc)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "card"
    assert ir["worksheets"][0]["card_label_title"] == "Total Sales"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "multiRowCard"
    refs = [p["queryRef"] for p in _query_state(vis)["Values"]["projections"]]
    assert refs == ["Sum(Orders.Sales_Amount)", "Sum(Orders.Profit)"]

    # Slicer overlap nudge clears a 4px intrusion cleanly while keeping the chart's bottom edge fixed.
    slicer = {"visual": {"visualType": "slicer"}, "position": {"x": 460.0, "y": 281.0, "width": 138.0, "height": 57.0}}
    chart = {"visual": {"visualType": "clusteredColumnChart"}, "position": {"x": 460.0, "y": 334.0, "width": 267.0, "height": 136.0}}
    _resolve_slicer_visual_overlaps([slicer, chart])
    assert chart["position"]["y"] == 340.0
    assert chart["position"]["height"] == 130.0



def test_mixed_constant_and_computed_reference_lines():
    # a column chart with BOTH a constant target and an average line: the constant is rebuilt, the
    # average is deferred, and the warning names only the dropped (computed) line.
    ref = (_const_ref_line(50000, label="Target", label_type="custom")
           + _ref_line("[federated.abc].[sum:Profit:qk]", formula="average"))
    ws = _worksheet("Sales mixed", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, pane_extra=ref)
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["reference_line_constants"] == [{"value": 50000.0, "display_name": "Target"}]
    res = migrate_twb_to_pbir(_workbook(ws), dataset_name="M", report_name="R")
    rl = _visual_objects_of(res)["y1AxisReferenceLine"]
    assert len(rl) == 1
    assert rl[0]["properties"]["value"]["expr"]["Literal"]["Value"] == "50000D"
    warn = [x for x in res["ir"]["warnings"]
            if x["name"] == "Sales mixed" and "deferred (Tier-2 analytics)" in x["reason"]]
    assert len(warn) == 1
    assert "average of Profit" in warn[0]["reason"]
    assert "Target" not in warn[0]["reason"]


def test_measure_values_no_dimension_is_table():
    # A Measure Values text table with NO real dimension is Tableau's "measure table" (the measure
    # names listed down the side with their values) -> a faithful tableEx of the member measures,
    # NOT a multiRowCard of standalone value tiles. The implicit Measure Names pill is never bound
    # (Power BI's column headers are the measure names); the member measures fill the Values well.
    ws = _worksheet("KPIs", "Text",
                    rows="[federated.abc].[Multiple Values]",
                    cols="",
                    deps_extra=_INST,
                    filters=_mv_filter(["sum:Sales:qk", "sum:Profit:qk"]))
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "table"
    assert w["fidelity_note"] and "implicit" in w["fidelity_note"].lower()
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "tableEx"
    vrefs = [p["queryRef"] for p in _query_state(vis)["Values"]["projections"]]
    assert vrefs == ["Sum(Orders.Sales_Amount)", "Sum(Orders.Profit)"]


@pytest.mark.parametrize("placed", [True, False])
def test_text_measure_values_uses_only_the_placed_percent_of_total_pill(placed):
    pct = "<column-instance column='[Profit]' derivation='Sum' name='[pcto:sum:Profit:qk]' " \
          "pivot='key' type='quantitative'><table-calc type='PctTotal' ordering-type='Columns'/>" \
          "</column-instance>"
    sort = ("<sort class='computed' column='[federated.abc].[none:Category:nk]' "
            "using='[federated.abc].[sum:Profit:qk]' direction='DESC'/>")
    ws = _worksheet(
        "Profit Share", "Text", "[federated.abc].[none:Category:nk]",
        "[federated.abc].[:Measure Names]", deps_extra=_INST_AVG + pct,
        encodings="<encodings><text column='[federated.abc].[Multiple Values]'/></encodings>",
        filters=_mv_filter(["pcto:sum:Profit:qk" if placed else "sum:Profit:qk", "avg:Sales:qk"]) + sort,
        style="<style><style-rule element='cell'><format attr='text-format' "
              "field='[federated.abc].[pcto:sum:Profit:qk]' value='p0.0%'/></style-rule></style>")
    aliases = ("<column name='[:Measure Names]'><aliases>"
               "<alias key='&quot;[federated.abc].[pcto:sum:Profit:qk]&quot;' value='Profit Share'/>"
               "<alias key='&quot;[federated.abc].[avg:Sales:qk]&quot;' value='Mean Sales'/>"
               "</aliases></column>")
    wb = _workbook(ws).replace("</datasource>", aliases + "</datasource>", 1)
    result = migrate_twb_to_pbir(wb)
    [v] = _visual_parts(result["parts"]).values()
    values = _query_state(v)["Values"]["projections"]
    assert values[-1]["displayName"] == "Mean Sales"
    assert values[-1]["field"]["Aggregation"]["Function"] == 1
    [sort_by] = _sort_definition(v)["sort"]
    assert sort_by["direction"] == "Descending"
    if placed:
        base, percentage, _ = values
        assert base["hidden"] and base["field"]["Aggregation"]["Function"] == 0
        assert percentage["displayName"] == "Profit Share" and percentage["format"] == "0.0%"
        assert percentage["field"]["NativeVisualCalculation"]["Expression"] == (
            "DIVIDE([Sum of Profit], COLLAPSEALL([Sum of Profit], ROWS))")
        assert sort_by["field"] == percentage["field"]
        assert any("negative total" in w["reason"] for w in result["warnings"])
    else:
        assert len(values) == 2 and not values[0].get("hidden")
        assert sort_by["field"] == values[0]["field"]


def test_grid_fit_is_saved_per_dashboard_and_budgets_every_visible_column():
    ws = _worksheet(
        "Customer grid", "Text", "[federated.abc].[none:Category:nk]", "",
        deps_extra=_INST_AVG,
        encodings="<encodings><text column='[federated.abc].[avg:Sales:qk]'/></encodings>")
    dashboards = "".join(f"""<dashboard name='{name}'><size maxwidth='260' maxheight='320'/>
      <zones><zone id='1' name='Customer grid' x='0' y='0' w='100000' h='100000'/></zones>
      </dashboard>""" for name in ("Fit", "Default"))
    aliases = ("<column name='[:Measure Names]'><aliases>"
               "<alias key='&quot;[federated.abc].[avg:Sales:qk]&quot;' value='Mean Sales'/>"
               "</aliases></column>")
    wb = _workbook(ws, dashboards).replace("</datasource>", aliases + "</datasource>", 1).replace(
        "</workbook>", "<windows><window class='dashboard' name='Fit'><viewpoints>"
        "<viewpoint name='Customer grid'><zoom type='entire-view'/></viewpoint>"
        "</viewpoints></window></windows></workbook>")
    parts = migrate_twb_to_pbir(wb)["parts"]
    by_page = {json.loads(parts[p.split("/visuals/")[0] + "/page.json"])["displayName"]: v
               for p, v in _visual_parts(parts).items()}
    fitted = by_page["Fit"]
    widths = fitted["visual"]["objects"]["columnWidth"]
    assert [w["selector"]["metadata"] for w in widths] == [
        p["queryRef"] for p in _query_state(fitted)["Values"]["projections"]]
    assert sum(int(w["properties"]["value"]["expr"]["Literal"]["Value"][:-1])
               for w in widths) <= fitted["position"]["width"] - 20
    assert _query_state(fitted)["Values"]["projections"][1]["displayName"] == "Mean Sales"
    assert "columnWidth" not in by_page["Default"]["visual"]["objects"]


def test_measure_values_no_dimension_names_on_cols_is_card():
    # A Measure Values "BAN strip": Measure Names on COLUMNS with the values shown as Text marks
    # (each measure its own labelled big number across a horizontal band) is Tableau's KPI tile row
    # -> a multiRowCard (Power BI's native row of labelled big numbers), NOT a single-column tableEx.
    # The implicit Measure Names pill stays unbound; the member measures fill the Values well in order.
    ws = _worksheet("KPIs", "Text",
                    rows="",
                    cols="[federated.abc].[:Measure Names]",
                    deps_extra=_INST,
                    encodings="<encodings><text column='[federated.abc].[Multiple Values]' /></encodings>",
                    filters=_mv_filter(["sum:Sales:qk", "sum:Profit:qk"]))
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "card"
    assert w["fidelity_note"] and "implicit" in w["fidelity_note"].lower()
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "multiRowCard"
    vrefs = [p["queryRef"] for p in _query_state(vis)["Values"]["projections"]]
    assert vrefs == ["Sum(Orders.Sales_Amount)", "Sum(Orders.Profit)"]


@pytest.mark.parametrize("member_list", ["absent", "explicit", "exclude"])
def test_measure_values_preserves_dashboard_without_inventing_members(member_list):
    filters = {
        "absent": "",
        "explicit": _mv_filter(["sum:Sales:qk", "sum:Profit:qk"]),
        "exclude": """<filter class='categorical' column='[federated.abc].[:Measure Names]'>
          <groupfilter function='except' /></filter>""",
    }
    ws = _worksheet(
        "KPI strip", "Text", rows="", cols="[federated.abc].[:Measure Names]",
        deps_extra=_INST,
        encodings="<encodings><text column='[federated.abc].[Multiple Values]' /></encodings>",
        filters=filters[member_list],
    )
    dashboard = """<dashboard name='KPI Overview'>
      <size maxheight='600' maxwidth='900' />
      <zones><zone h='100000' w='100000' x='0' y='0'>
        <zone h='90000' w='90000' x='5000' y='5000' name='KPI strip' id='2' />
      </zone></zones>
    </dashboard>"""
    result = migrate_twb_to_pbir(_workbook(ws, dashboard))
    parts = result["parts"]
    pages = json.loads(parts["definition/pages/pages.json"])["pageOrder"]
    displays = [json.loads(parts[f"definition/pages/{p}/page.json"])["displayName"]
                for p in pages]
    if member_list == "exclude":
        assert displays == ["No visuals rebuilt"]
        assert _visual_parts(parts) == {}
        assert any("Exclude" in w["reason"] for w in result["warnings"])
        return
    assert displays == ["KPI Overview"]
    [visual] = [v["visual"] for v in _visual_parts(parts).values()]
    if member_list == "explicit":
        assert visual["visualType"] == "multiRowCard"
        projections = visual["query"]["queryState"]["Values"]["projections"]
        assert [p["queryRef"] for p in projections] == ["Sum(Orders.Sales_Amount)",
                                                         "Sum(Orders.Profit)"]
    else:
        assert visual["visualType"] == "textbox"
        assert "query" not in visual
        assert "explicit Measure Names" in json.dumps(visual["objects"])
        assert result["ir"]["worksheets"][0]["visual_type"] == "unsupported"
        assert not result["candidate_records"]
        assert any("could not be enumerated" in w["reason"] for w in result["warnings"])


def test_measure_values_parameter_swap_members_are_deferred_with_warning():
    ws = _worksheet("Param Swap", "Bar",
                    rows="[federated.abc].[Multiple Values]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + _SWAP_CALC,
                    filters=_mv_filter(["none:Calculation_s:qk"]))
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "unsupported"
    assert w["fidelity_note"] is None
    assert any(x["scope"] == "worksheet" and "parameter-driven" in x["reason"]
               for x in ir["warnings"])
    assert _visual_parts(emit_pbir(ir)) == {}


def test_measure_values_names_on_rows_with_chart_mark_defers_to_small_multiples():
    # Measure Names on rows against a real chart mark = one pane per measure (trellis) = M1.2.
    ws = _worksheet("Trellis", "Bar",
                    rows="[federated.abc].[:Measure Names]",
                    cols="[federated.abc].[Multiple Values]",
                    deps_extra=_INST,
                    filters=_mv_filter(["sum:Sales:qk", "sum:Profit:qk"]))
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "unsupported"
    assert w["fidelity_note"] is None
    assert any("small multiples" in x["reason"] for x in ir["warnings"])


_MV_BOTH = _mv_filter(["sum:Sales:qk", "sum:Profit:qk"])
_MV_NAMES_ON_COLOR = "<encodings><color column='[federated.abc].[:Measure Names]' /></encodings>"


@pytest.mark.parametrize("names_shelf, op, encodings, visual_type, pbir_type", [
    ("cols", "/", _MV_NAMES_ON_COLOR, "column", "clusteredColumnChart"),
    ("rows", "/", "", "bar", "clusteredBarChart"),
    ("cols", "/", "<encodings><tooltip column='[federated.abc].[sum:Profit:qk]' />"
                  "<text column='[federated.abc].[sum:Sales:qk]' /></encodings>",
     "column", "clusteredColumnChart"),
    ("cols", "/", "<encodings><text column='[federated.abc].[Multiple Values]' /></encodings>",
     "column", "clusteredColumnChart"),
    ("cols", "*", "", "column", "clusteredColumnChart"),
], ids=["vertical-names-on-colour", "horizontal", "measures-on-tooltip-and-label",
        "values-on-label", "crossed-with-names"])
def test_measure_values_alone_against_dimension_then_names_is_grouped_bars(
        names_shelf, op, encodings, visual_type, pbir_type):
    # Tableau "side-by-side bars": Measure Values ALONE on one shelf is ONE shared axis, and
    # (Category / Measure Names) on the other groups one bar per member inside each category. That
    # is a clustered chart, not a trellis (a trellis needs one axis per pane). An aggregated measure
    # (or Measure Values itself) on Tooltip or Label adds no level of detail, so it does not split
    # the bars.
    grouped = f"([federated.abc].[none:Category:nk] {op} [federated.abc].[:Measure Names])"
    shelves = {names_shelf: grouped,
               ("rows" if names_shelf == "cols" else "cols"): "[federated.abc].[Multiple Values]"}
    ws = _worksheet("Side By Side", "Bar", deps_extra=_INST, encodings=encodings,
                    filters=_MV_BOTH, **shelves)
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == visual_type
    assert "side-by-side bars" in w["fidelity_note"]
    assert w["measure_names_axis_series"] is True
    assert not any("small multiples" in x["reason"] for x in ir["warnings"])
    [visual] = _visual_parts(emit_pbir(ir)).values()
    assert visual["visual"]["visualType"] == pbir_type
    state = _query_state(visual)
    assert [p["queryRef"] for p in state["Category"]["projections"]] == ["Orders.Category"]
    assert [p["queryRef"] for p in state["Y"]["projections"]] == [
        "Sum(Orders.Sales_Amount)", "Sum(Orders.Profit)"]


def test_measure_names_axis_series_keeps_a_top_legend_without_a_dashboard_colour_legend():
    # Tableau names each side-by-side bar with a Measure Names header; Power BI turns the members
    # into series, so hiding the legend (no dashboard colour-legend zone) would leave coloured bars
    # that nothing names. Plain multi-measure charts keep the existing hide.
    from twb_to_pbir import _legend_objects, VT_COLUMN

    y = {"Y": {"projections": [{"queryRef": "Sum(Orders.Sales_Amount)"},
                               {"queryRef": "Sum(Orders.Profit)"}]}}
    zone = {"x": 0, "y": 0, "w": 400, "h": 200}
    leg, fact = _legend_objects({"name": "S", "encodings": {}, "measure_names_axis_series": True},
                                zone, [], VT_COLUMN, state=y)
    assert fact["status"] == "emitted_axis_series_legend"
    assert leg[0]["properties"]["show"]["expr"]["Literal"]["Value"] == "true"
    assert leg[0]["properties"]["position"]["expr"]["Literal"]["Value"] == "'Top'"
    leg, fact = _legend_objects({"name": "S", "encodings": {}}, zone, [], VT_COLUMN, state=y)
    assert fact["status"] == "hidden"
    assert leg[0]["properties"]["show"]["expr"]["Literal"]["Value"] == "false"


_TMN_QK = ("<column-instance column='[Order Date]' derivation='Month-Trunc' "
           "name='[tmn:Order Date:qk]' pivot='key' type='quantitative' />")
_NONE_SALES_QK = ("<column-instance column='[Sales]' derivation='None' name='[none:Sales:qk]' "
                  "pivot='key' type='quantitative' />")
_SBS_ROWS = "[federated.abc].[Multiple Values]"
_SBS_COLS = "([federated.abc].[none:Category:nk] / [federated.abc].[:Measure Names])"


@pytest.mark.parametrize("mark, rows, cols, encodings", [
    ("Bar", _SBS_ROWS,
     "([federated.abc].[:Measure Names] / [federated.abc].[none:Category:nk])", ""),
    ("Bar", _SBS_ROWS,
     "([federated.abc].[none:Region:nk] / [federated.abc].[none:Category:nk] / "
     "[federated.abc].[:Measure Names])", ""),
    ("Bar", _SBS_ROWS,
     "([federated.abc].[tmn:Order Date:qk] / [federated.abc].[:Measure Names])", ""),
    ("Bar", _SBS_ROWS,
     "([federated.abc].[sum:Profit:qk] / [federated.abc].[:Measure Names])", ""),
    ("Bar", _SBS_ROWS,
     "([federated.abc].[none:Category:nk] / [federated.abc].[sum:Profit:qk] / "
     "[federated.abc].[:Measure Names])", ""),
    ("Bar", _SBS_ROWS,
     "([federated.abc].[none:Category:nk] + [federated.abc].[:Measure Names])", ""),
    ("Bar", "([federated.abc].[none:Region:nk] / [federated.abc].[Multiple Values])", _SBS_COLS, ""),
    ("Bar", "([federated.abc].[Multiple Values] / [federated.abc].[none:Region:nk])", _SBS_COLS, ""),
    ("Bar", _SBS_ROWS, _SBS_COLS,
     "<encodings><color column='[federated.abc].[none:Region:nk]' /></encodings>"),
    ("Bar", _SBS_ROWS, _SBS_COLS,
     "<encodings><lod column='[federated.abc].[none:Region:nk]' /></encodings>"),
    ("Bar", _SBS_ROWS, _SBS_COLS,
     "<encodings><tooltip column='[federated.abc].[none:Region:nk]' /></encodings>"),
    ("Bar", _SBS_ROWS, _SBS_COLS,
     "<encodings><text column='[federated.abc].[none:Region:nk]' /></encodings>"),
    ("Bar", _SBS_ROWS, _SBS_COLS,
     "<encodings><size column='[federated.abc].[sum:Profit:qk]' /></encodings>"),
    ("Bar", _SBS_ROWS, _SBS_COLS,
     "<encodings><color column='[federated.abc].[sum:Profit:qk]' /></encodings>"),
    ("Bar", _SBS_ROWS, _SBS_COLS,
     "<encodings><tooltip column='[federated.abc].[none:Sales:qk]' /></encodings>"),
    ("Bar", _SBS_ROWS, _SBS_COLS,
     "<encodings><tooltip column='[federated.abc].[mn:Order Date:ok]' /></encodings>"),
    ("Bar", _SBS_ROWS, _SBS_COLS,
     "<encodings><tooltip column='[federated.abc].[none:Unknown:nk]' /></encodings>"),
    ("Bar", _SBS_ROWS, _SBS_COLS,
     "</pane><pane id='1'><mark class='Bar' />"
     "<encodings><lod column='[federated.abc].[none:Region:nk]' /></encodings>"),
    ("Bar", _SBS_ROWS, _SBS_COLS,
     "<encodings><color column='[federated.abc].[Multiple Values]' /></encodings>"),
    ("Line", _SBS_ROWS, _SBS_COLS, ""),
], ids=["names-outermost", "two-grouping-dims", "continuous-pill-before-names",
        "measure-before-names", "measure-between-dimension-and-names",
        "dimension-concatenated-with-names", "dimension-before-values",
        "dimension-after-values", "dimension-on-colour", "dimension-on-detail",
        "dimension-on-tooltip", "dimension-on-label", "measure-on-size", "measure-on-colour",
        "disaggregated-measure-on-tooltip", "date-part-on-tooltip", "unresolved-pill-on-tooltip",
        "dimension-on-detail-in-second-pane", "values-on-colour", "line-mark"])
def test_measure_values_names_shapes_that_pane_or_split_stay_deferred(mark, rows, cols, encodings):
    # Each shape adds panes or axes, splits or restyles every bar on the Marks card, or uses a
    # non-bar mark, so it is not the shared-axis grouped bar chart and keeps the deferral.
    ws = _worksheet("Panes", mark, rows=rows, cols=cols,
                    deps_extra=_INST + _TMN_QK + _NONE_SALES_QK,
                    encodings=encodings, filters=_MV_BOTH)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["visual_type"] == "unsupported"
    assert "measure_names_axis_series" not in ir["worksheets"][0]
    assert any("small multiples" in x["reason"] for x in ir["warnings"])


def test_measure_values_member_order_follows_filter_document_order():
    # the filter lists Profit before Sales -> the value well must honour that order
    enc = "<encodings><text column='[federated.abc].[Multiple Values]' /></encodings>"
    ws = _worksheet("Ordered", "Text",
                    rows="[federated.abc].[none:Region:nk]",
                    cols="[federated.abc].[:Measure Names]",
                    deps_extra=_INST, encodings=enc,
                    filters=_mv_filter(["sum:Profit:qk", "sum:Sales:qk"]))
    ir = parse_twb(_workbook(ws))
    state = _query_state(list(_visual_parts(emit_pbir(ir)).values())[0])
    vrefs = [p["queryRef"] for p in state["Values"]["projections"]]
    assert vrefs == ["Sum(Orders.Profit)", "Sum(Orders.Sales_Amount)"]


def test_measure_values_falls_back_to_manual_sort_when_no_filter():
    enc = "<encodings><text column='[federated.abc].[Multiple Values]' /></encodings>"
    ws = _worksheet("Fallback", "Text",
                    rows="[federated.abc].[none:Region:nk]",
                    cols="[federated.abc].[:Measure Names]",
                    deps_extra=_INST, encodings=enc,
                    filters=_mv_manual_sort(["sum:Profit:qk", "sum:Sales:qk"]))
    ir = parse_twb(_workbook(ws))
    state = _query_state(list(_visual_parts(emit_pbir(ir)).values())[0])
    vrefs = [p["queryRef"] for p in state["Values"]["projections"]]
    assert vrefs == ["Sum(Orders.Profit)", "Sum(Orders.Sales_Amount)"]


def test_measure_values_exclude_filter_defers_instead_of_showing_wrong_measures():
    # an Exclude filter lists the REMOVED measure; reading it as a keep-list would bind exactly
    # the wrong set, so the worksheet must warn + defer rather than guess the displayed measures.
    enc = "<encodings><text column='[federated.abc].[Multiple Values]' /></encodings>"
    ws = _worksheet("Excluded", "Text",
                    rows="[federated.abc].[none:Region:nk]",
                    cols="[federated.abc].[:Measure Names]",
                    deps_extra=_INST, encodings=enc,
                    filters=_mv_exclude_filter(["sum:Profit:qk"]))
    ir = parse_twb(_workbook(ws))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "unsupported"
    assert w["fidelity_note"] is None
    assert any(x["scope"] == "worksheet" and "exclude" in x["reason"].lower()
               for x in ir["warnings"])
    assert _visual_parts(emit_pbir(ir)) == {}


# -- M1.1 golden regression: lock the full (visualType, role -> queryRefs) contract -----------
def _main_visuals_by_worksheet(parts):
    """Map each orphan worksheet's display name to its single non-slicer ('main') visual."""
    display_by_folder = {}
    for path, raw in parts.items():
        if path.endswith("page.json"):
            display_by_folder[path.split("/")[-2]] = json.loads(raw)["displayName"]
    out = {}
    for path, raw in parts.items():
        if not path.endswith("visual.json"):
            continue
        vj = json.loads(raw)
        if vj["visual"]["visualType"] == "slicer":
            continue
        out[display_by_folder[path.split("/")[-4]]] = vj
    return out


def test_golden_visual_types_lock_full_bindings():
    """Golden regression: one workbook, one worksheet per supported Tier-1 visual type (plus the
    Measure Values expansion), emitted end-to-end. Locks the (PBIR ``visualType``, role -> exact
    model ``queryRef``) contract so any drift in ``_resolve_shelf`` / ``_resolve_field`` / routing /
    the emitter rebaselines visibly. A Measure Values case is included so the M1.0 expansion is part
    of the locked baseline (every member exact-bound; the implicit Measure Names pill never bound).
    """
    geo, geo2 = "[federated.abc].[Latitude (generated)]", "[federated.abc].[Longitude (generated)]"
    text_sales = "<encodings><text column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    mv_text = "<encodings><text column='[federated.abc].[Multiple Values]' /></encodings>"
    fmap_enc = ("<encodings><color column='[federated.abc].[sum:Sales:qk]' />"
                "<lod column='[federated.abc].[none:State:nk]' /></encodings>")
    smap_enc = ("<encodings><size column='[federated.abc].[sum:Sales:qk]' />"
                "<lod column='[federated.abc].[none:State:nk]' /></encodings>")
    scatter_enc = "<encodings><lod column='[federated.abc].[none:Category:nk]' /></encodings>"

    # name -> (mark, rows, cols, encodings, filters)
    specs = {
        "Golden Column": ("Bar", "[federated.abc].[sum:Sales:qk]",
                          "[federated.abc].[none:Category:nk]", "", ""),
        "Golden Bar": ("Bar", "[federated.abc].[none:Region:nk]",
                       "[federated.abc].[sum:Profit:qk]", "", ""),
        "Golden Line": ("Line", "[federated.abc].[sum:Sales:qk]",
                        "[federated.abc].[mn:Order Date:ok]", "", ""),
        "Golden Area": ("Area", "[federated.abc].[sum:Sales:qk]",
                        "[federated.abc].[mn:Order Date:ok]", "", ""),
        "Golden Table": ("Text", "[federated.abc].[none:Category:nk]",
                         "[federated.abc].[sum:Sales:qk]", "", ""),
        "Golden Matrix": ("Text", "[federated.abc].[none:Category:nk]",
                          "[federated.abc].[none:Region:nk]", text_sales, ""),
        "Golden Scatter": ("Circle", "[federated.abc].[sum:Profit:qk]",
                           "[federated.abc].[sum:Sales:qk]", scatter_enc, ""),
        "Golden Pie": ("Pie", "[federated.abc].[sum:Sales:qk]",
                       "[federated.abc].[none:Category:nk]", "", ""),
        "Golden Card": ("Text", "[federated.abc].[sum:Sales:qk]", "", "", ""),
        "Golden MultiCard": ("Bar", "[federated.abc].[sum:Sales:qk]",
                             "[federated.abc].[sum:Profit:qk]", "", ""),
        "Golden ShapeMap": ("Automatic", geo, geo2, fmap_enc, ""),
        "Golden SymbolMap": ("Circle", geo, geo2, smap_enc, ""),
        "Golden MeasureValues": ("Text", "[federated.abc].[none:Region:nk]",
                                 "[federated.abc].[:Measure Names]", mv_text,
                                 _mv_filter(["sum:Sales:qk", "sum:Profit:qk"])),
    }
    expect = {
        "Golden Column": ("clusteredColumnChart",
                          {"Category": ["Orders.Category"], "Y": ["Sum(Orders.Sales_Amount)"]}),
        "Golden Bar": ("clusteredBarChart",
                       {"Category": ["Orders.Region"], "Y": ["Sum(Orders.Profit)"]}),
        "Golden Line": ("lineChart",
                        {"Category": ["Orders.Order_Date"], "Y": ["Sum(Orders.Sales_Amount)"]}),
        "Golden Area": ("areaChart",
                        {"Category": ["Orders.Order_Date"], "Y": ["Sum(Orders.Sales_Amount)"]}),
        "Golden Table": ("tableEx",
                         {"Values": ["Orders.Category", "Sum(Orders.Sales_Amount)"]}),
        "Golden Matrix": ("pivotTable",
                          {"Rows": ["Orders.Category"], "Columns": ["Orders.Region"],
                           "Values": ["Sum(Orders.Sales_Amount)"]}),
        "Golden Scatter": ("scatterChart",
                           {"X": ["Sum(Orders.Sales_Amount)"], "Y": ["Sum(Orders.Profit)"],
                            "Category": ["Orders.Category"]}),
        "Golden Pie": ("pieChart",
                       {"Category": ["Orders.Category"], "Y": ["Sum(Orders.Sales_Amount)"]}),
        "Golden Card": ("cardVisual", {"Data": ["Sum(Orders.Sales_Amount)"]}),
        "Golden MultiCard": ("multiRowCard",
                             {"Values": ["Sum(Orders.Sales_Amount)", "Sum(Orders.Profit)"]}),
        # Every map is an azureMap: shapeMap rendered BLANK in a Desktop control, and the Bing
        # map/filledMap are deprecated with a modal in Desktop. azureMap has no Value/Gradient role,
        # so the shading measure rides Tooltips (a real measure role).
        "Golden ShapeMap": ("azureMap",
                            {"Category": ["Orders.State"],
                             "Tooltips": ["Sum(Orders.Sales_Amount)"]}),
        "Golden SymbolMap": ("azureMap",
                             {"Category": ["Orders.State"], "Size": ["Sum(Orders.Sales_Amount)"]}),
        "Golden MeasureValues": ("pivotTable",
                                 {"Rows": ["Orders.Region"],
                                  "Values": ["Sum(Orders.Sales_Amount)", "Sum(Orders.Profit)"]}),
    }

    ws_xml = "".join(
        _worksheet(name, mark, rows, cols, deps_extra=_INST, encodings=enc, filters=filt)
        for name, (mark, rows, cols, enc, filt) in specs.items())
    result = migrate_twb_to_pbir(_workbook(ws_xml), dataset_name="Superstore")
    visuals = _main_visuals_by_worksheet(result["parts"])

    assert set(visuals) == set(expect)  # every type emitted; none dropped, none duplicated
    for name, (vtype, roles) in expect.items():
        vj = visuals[name]
        assert vj["visual"]["visualType"] == vtype, name
        state = _query_state(vj)
        assert set(state) == set(roles), (name, sorted(state), sorted(roles))
        for role, refs in roles.items():
            got = [p["queryRef"] for p in state[role]["projections"]]
            assert got == refs, (name, role, got)
    # the implicit Measure Names pseudo-field must never appear anywhere in the emitted report
    assert "Measure Names" not in json.dumps(result["parts"])


# -- Property invariants: structural robustness over a wide synthetic sweep ----
# The committable analogue of an equivalence/regression harness: emit a broad matrix of worksheet
# shapes (every supported chart type plus deliberately degenerate/unsupported ones) and assert the
# engine's standing guarantees hold for EVERY one -- never crash, never silently drop a worksheet
# (routed-or-warned), never emit a dangling field/sort reference, never leak a Measure Names/Values
# pseudo-field, and always produce well-formed semantic-query field expressions. This locks the
# warn-never-wrong contract structurally, so a future routing/emitter change cannot regress it
# unnoticed (rather than checking one shape at a time).
_PSEUDO_TOKENS = ("[Measure Names]", "[Measure Values]", "Multiple Values",
                  ":Measure Names", "Measure Names", "Measure Values")


def _field_entity_property(field):
    """Return (Entity, Property) for any semantic-query field expression, else (None, None)."""
    if "Column" in field:
        c = field["Column"]
        return c["Expression"]["SourceRef"]["Entity"], c["Property"]
    if "Measure" in field:
        mm = field["Measure"]
        return mm["Expression"]["SourceRef"]["Entity"], mm["Property"]
    if "Aggregation" in field:
        col = field["Aggregation"]["Expression"]["Column"]
        return col["Expression"]["SourceRef"]["Entity"], col["Property"]
    return None, None


def test_property_invariants_hold_across_a_wide_worksheet_sweep():
    geo, geo2 = "[federated.abc].[Latitude (generated)]", "[federated.abc].[Longitude (generated)]"
    text_sales = "<encodings><text column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    color_sales = "<encodings><color column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    color_region = "<encodings><color column='[federated.abc].[none:Region:nk]' /></encodings>"
    lod_cat = "<encodings><lod column='[federated.abc].[none:Category:nk]' /></encodings>"
    fmap = ("<encodings><color column='[federated.abc].[sum:Sales:qk]' />"
            "<lod column='[federated.abc].[none:State:nk]' /></encodings>")
    smap = ("<encodings><size column='[federated.abc].[sum:Sales:qk]' />"
            "<lod column='[federated.abc].[none:State:nk]' /></encodings>")
    packed = ("<encodings><color column='[federated.abc].[sum:Sales:qk]' />"
              "<lod column='[federated.abc].[none:Category:nk]' /></encodings>")
    mv_text = "<encodings><text column='[federated.abc].[Multiple Values]' /></encodings>"
    sortd = ("<computed-sort column='[federated.abc].[none:Category:nk]' direction='DESC' "
             "using='[federated.abc].[sum:Sales:qk]' />")
    s, c, r = "[federated.abc].[sum:Sales:qk]", "[federated.abc].[none:Category:nk]", \
        "[federated.abc].[none:Region:nk]"
    p, d = "[federated.abc].[sum:Profit:qk]", "[federated.abc].[mn:Order Date:ok]"

    # name -> (mark, rows, cols, encodings, filters): a deliberately broad/degenerate mix
    specs = {
        "P Column": ("Bar", s, c, "", ""),
        "P Column Sorted": ("Bar", s, c, "", sortd),
        "P Column Stacked": ("Bar", s, c, color_region, ""),
        "P Bar": ("Bar", r, p, "", ""),
        "P Line": ("Line", s, d, "", ""),
        "P Area": ("Area", s, d, "", ""),
        "P Table": ("Text", c, s, "", ""),
        "P Matrix": ("Text", c, r, text_sales, ""),
        "P Highlight": ("Square", c, r, color_sales, ""),
        "P Packed Unsupported": ("Square", "", "", packed, ""),
        "P Pie": ("Pie", s, c, "", ""),
        "P Scatter": ("Circle", p, s, lod_cat, ""),
        "P Card": ("Text", s, "", "", ""),
        "P MultiCard": ("Bar", s, p, "", ""),
        "P FilledMap": ("Automatic", geo, geo2, fmap, ""),
        "P SymbolMap": ("Circle", geo, geo2, smap, ""),
        "P Gantt Unsupported": ("Gantt", s, c, "", ""),
        "P Empty Unsupported": ("Bar", "", "", "", ""),
        "P MeasureValues": ("Text", r, "[federated.abc].[:Measure Names]", mv_text,
                            _mv_filter(["sum:Sales:qk", "sum:Profit:qk"])),
    }
    ws_xml = "".join(
        _worksheet(name, mark, rows, cols, deps_extra=_INST, encodings=enc, filters=filt)
        for name, (mark, rows, cols, enc, filt) in specs.items())

    ir = parse_twb(_workbook(ws_xml))
    parts = emit_pbir(ir)  # invariant: never raises across the whole sweep
    warned = {w["name"] for w in ir.get("warnings", [])}
    main = _main_visuals_by_worksheet(parts)

    # (1) routed-or-warned: no worksheet is ever silently dropped
    for name in specs:
        assert name in main or name in warned, f"silently dropped: {name}"

    # (2) no Measure Names / Measure Values pseudo-field literal survives into the emitted report
    blob = json.dumps(parts)
    for tok in _PSEUDO_TOKENS:
        assert tok not in blob, f"pseudo-field leaked: {tok}"

    # (3) per emitted visual: well-formed field expressions, unique queryRefs, and a sort (if any)
    #     that references only a field already bound in the same visual (no dangling sort)
    for name, vj in main.items():
        query = vj["visual"].get("query")
        if not query:
            continue
        state = query["queryState"]
        refs = []
        for role, payload in state.items():
            for proj in payload.get("projections", []):
                entity, prop = _field_entity_property(proj["field"])
                assert entity and prop, f"malformed field in {name}/{role}"
                if "Aggregation" in proj["field"]:
                    assert isinstance(proj["field"]["Aggregation"]["Function"], int)
                refs.append(proj["queryRef"])
        assert len(refs) == len(set(refs)), f"duplicate queryRef in {name}"
        sd = query.get("sortDefinition")
        if sd:
            bound = [proj["field"] for payload in state.values()
                     for proj in payload.get("projections", [])]
            for entry in sd["sort"]:
                assert entry["field"] in bound, f"dangling sort in {name}"
                assert entry["direction"] in ("Ascending", "Descending")


# -- table / matrix background colour scale (conditional formatting) -----------
# A continuous colour scale on a highlight table / matrix becomes a PBIR ``visual.objects.values``
# ``backColor`` FillRule gradient. WARN-NEVER-WRONG: the fill emits only when the colour driver is
# a clean model measure projected in the visual and NOT a quick table calc; otherwise the visual
# emits with no fill, a warning, and the raw palette preserved on the candidate record.
def _mark_color_style(field_token, palette_type, colors, center=None, enc_type="interpolated"):
    center_attr = f" center='{center}'" if center is not None else ""
    color_xml = "".join(f"<color>{c}</color>" for c in colors)
    return (f"<style><style-rule element='mark'>"
            f"<encoding attr='color'{center_attr} type='{enc_type}' field='{field_token}'>"
            f"<color-palette type='{palette_type}'>{color_xml}</color-palette>"
            f"</encoding></style-rule></style>")


def _heat_ws(name, *, color_field, encodings, style, deps_extra=_INST):
    # Square mark + dims on both axes -> a highlight-table matrix; the colour scale rides the
    # worksheet <style>. ``encodings`` carries the marks-card colour/text pills.
    return _worksheet(name, "Square",
                      rows="[federated.abc].[none:Category:nk]",
                      cols="[federated.abc].[none:Region:nk]",
                      deps_extra=deps_extra, encodings=encodings, style=style)


def _values_objects(visual_json):
    return visual_json["visual"].get("objects", {}).get("values")


def _values_backcolor(visual_json):
    # The conditional-format FILL only: a matrix/table now always carries an additive compact-grid
    # font on ``values`` (documented 9pt), so presence of a ``values`` object no longer implies a
    # fill. Assert on the ``backColor`` heat rule specifically.
    vo = _values_objects(visual_json)
    if not vo:
        return None
    return vo[0].get("properties", {}).get("backColor")


def _fill_rule(values_objects):
    return (values_objects[0]["properties"]["backColor"]["solid"]["color"]
            ["expr"]["FillRule"])


def _cf_fact(records, worksheet):
    rec = next(r for r in records if r["worksheet"] == worksheet)
    return rec.get("conditional_format")


def test_color_gradient_palette_parsed_into_ir():
    # The mark colour encoding's interpolated palette is parsed (additive ``color_gradient`` IR
    # key) preserving the centre, the author colour order, and the table-calc flag.
    style = _mark_color_style("[federated.abc].[sum:Sales:qk]", "ordered-diverging",
                              ["#f28e2b", "#d9d9d9", "#e6e6e6"], center="0.0",
                              enc_type="custom-interpolated")
    enc = "<encodings><color column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    ir = parse_twb(_workbook(_heat_ws("Heat", color_field="sum:Sales:qk",
                                      encodings=enc, style=style)))
    cg = ir["worksheets"][0]["color_gradient"]
    assert cg is not None
    assert cg["palette_type"] == "ordered-diverging"
    assert cg["center"] == 0.0
    assert cg["colors"] == ["#f28e2b", "#d9d9d9", "#e6e6e6"]   # first -> min, last -> max
    assert cg["is_table_calc"] is False


def test_highlight_table_sequential_scale_emits_backcolor_lineargradient2():
    style = _mark_color_style("[federated.abc].[sum:Sales:qk]", "ordered-sequential",
                              ["#f7fbff", "#08306b"])
    enc = "<encodings><color column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    parts = emit_pbir(parse_twb(_workbook(
        _heat_ws("Heat", color_field="sum:Sales:qk", encodings=enc, style=style))))
    vj = list(_visual_parts(parts).values())[0]
    vo = _values_objects(vj)
    assert vo, "expected a conditional-format values object"
    fr = _fill_rule(vo)
    # Input mirrors the colour-driver projection (SUM of Sales); gradient is a 2-stop linear scale
    assert fr["Input"]["Aggregation"]["Expression"]["Column"]["Property"] == "Sales_Amount"
    grad = fr["FillRule"]["linearGradient2"]
    assert grad["min"]["color"]["Literal"]["Value"] == "'#f7fbff'"
    assert grad["max"]["color"]["Literal"]["Value"] == "'#08306b'"
    assert grad["nullColoringStrategy"]["strategy"]["Literal"]["Value"] == "'asZero'"
    # the selector targets a real Values projection by queryRef (self-colour)
    qs = _query_state(vj)
    metadata = vo[0]["selector"]["metadata"]
    assert metadata in {p["queryRef"] for p in qs["Values"]["projections"]}
    assert vo[0]["selector"]["data"][0]["dataViewWildcard"]["matchingOption"] == 1


def test_diverging_scale_with_center_emits_lineargradient3_mid_pinned():
    style = _mark_color_style("[federated.abc].[sum:Profit:qk]", "ordered-diverging",
                              ["#f28e2b", "#d9d9d9", "#e6e6e6"], center="0.0",
                              enc_type="custom-interpolated")
    enc = "<encodings><color column='[federated.abc].[sum:Profit:qk]' /></encodings>"
    parts = emit_pbir(parse_twb(_workbook(
        _heat_ws("Heat", color_field="sum:Profit:qk", encodings=enc, style=style))))
    fr = _fill_rule(_values_objects(list(_visual_parts(parts).values())[0]))
    grad = fr["FillRule"]["linearGradient3"]
    assert grad["min"]["color"]["Literal"]["Value"] == "'#f28e2b'"
    assert grad["mid"]["color"]["Literal"]["Value"] == "'#d9d9d9'"
    assert grad["mid"]["value"]["Literal"]["Value"] == "0.0D"    # centre pinned as a double literal
    assert grad["max"]["color"]["Literal"]["Value"] == "'#e6e6e6'"
    assert "value" not in grad["min"] and "value" not in grad["max"]  # auto min/max


def test_color_by_different_measure_targets_displayed_value():
    # Tableau "colour by a different field": text shows SUM(Sales), colour driven by SUM(Profit).
    # The FillRule Input is Profit; the selector targets the displayed Sales column. The driver is
    # NOT projected at all -- a pivotTable has no Tooltips well, and parking it there made the
    # visual invalid so it did not render (adjudicated det-rule defect). Power BI resolves a
    # FillRule ``Input`` against the MODEL, so only ``selector.metadata`` has to name a projected
    # column. Confirmed on the adjudicated ground-truth `.pbip` for 0069_multiple_kpi: roles are
    # ['Values'] only, and the fills reference measures that appear in no projection.
    style = _mark_color_style("[federated.abc].[sum:Profit:qk]", "ordered-sequential",
                              ["#ffffff", "#1f77b4"])
    enc = ("<encodings><color column='[federated.abc].[sum:Profit:qk]' />"
           "<text column='[federated.abc].[sum:Sales:qk]' /></encodings>")
    parts = emit_pbir(parse_twb(_workbook(
        _heat_ws("Heat", color_field="sum:Profit:qk", encodings=enc, style=style))))
    vj = list(_visual_parts(parts).values())[0]
    vo = _values_objects(vj)
    fr = _fill_rule(vo)
    assert fr["Input"]["Aggregation"]["Expression"]["Column"]["Property"] == "Profit"
    assert vo[0]["selector"]["metadata"] == "Sum(Orders.Sales_Amount)"
    qs = _query_state(vj)
    val_refs = {p["queryRef"] for p in qs["Values"]["projections"]}
    assert val_refs == {"Sum(Orders.Sales_Amount)"}       # only the displayed value is a column
    assert "Tooltips" not in qs                            # a pivotTable has no Tooltips well


def test_table_calc_colour_driver_defers_with_palette_preserved():
    # A quick-table-calc colour driver (e.g. "Percent Difference From" -> pcdf:) has no equivalent
    # model measure yet, so colouring by the mis-resolved base would be wrong: defer + warn + keep
    # the raw palette on the candidate record (no fill emitted).
    calc_col = ("<column caption='DoD %' datatype='real' name='[Calculation_1]' role='measure' "
                "type='quantitative'><calculation class='tableau' formula='[Sales]' /></column>")
    calc_inst = ("<column-instance column='[Calculation_1]' derivation='User' "
                 "name='[pcdf:Calculation_1:qk]' pivot='key' type='quantitative' />")
    style = _mark_color_style("[federated.abc].[pcdf:Calculation_1:qk]", "ordered-diverging",
                              ["#f28e2b", "#d9d9d9", "#e6e6e6"], center="0.0",
                              enc_type="custom-interpolated")
    enc = ("<encodings><color column='[federated.abc].[pcdf:Calculation_1:qk]' />"
           "<text column='[federated.abc].[sum:Sales:qk]' /></encodings>")
    res = migrate_twb_to_pbir(_workbook(
        _heat_ws("Heat", color_field="pcdf:Calculation_1:qk", encodings=enc, style=style,
                 deps_extra=_INST + calc_col + calc_inst)))
    # no conditional-format fill emitted on the visual (the additive compact-grid font may ride
    # ``values`` but no backColor heat rule)
    vj = list(_visual_parts(res["parts"]).values())[0]
    assert _values_backcolor(vj) is None
    # candidate record keeps the palette + a deferred status
    fact = _cf_fact(res["candidate_records"], "Heat")
    assert fact["status"] == "deferred"
    assert "quick table calc" in fact["reason"]
    assert fact["colors"] == ["#f28e2b", "#d9d9d9", "#e6e6e6"]
    assert fact["center"] == 0.0
    assert any("background colour scale deferred" in w["reason"] for w in res["warnings"])


def test_emitted_conditional_format_fact_recorded_on_candidate_record():
    style = _mark_color_style("[federated.abc].[sum:Sales:qk]", "ordered-sequential",
                              ["#f7fbff", "#08306b"])
    enc = "<encodings><color column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    res = migrate_twb_to_pbir(_workbook(
        _heat_ws("Heat", color_field="sum:Sales:qk", encodings=enc, style=style)))
    fact = _cf_fact(res["candidate_records"], "Heat")
    assert fact["status"] == "emitted"
    assert fact["bound_measure"] == "Sum(Orders.Sales_Amount)"
    assert fact["target"] == "Sum(Orders.Sales_Amount)"


def test_matrix_bare_continuous_colour_emits_automatic_default_heat_scale():
    # A highlight-table matrix whose Color shelf holds a continuous MEASURE but whose FORMAT <style>
    # carries no explicit <color-palette> uses Tableau's AUTOMATIC default continuous ramp. It is now
    # reconstructed as a DISCLOSED default diverging heat scale (orange .. grey@0 .. blue) instead of
    # being silently dropped -- the fact is recorded with default_palette True and a disclosure warns.
    enc = "<encodings><color column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    res = migrate_twb_to_pbir(_workbook(
        _heat_ws("Heat", color_field="sum:Sales:qk", encodings=enc, style="")))
    vj = list(_visual_parts(res["parts"]).values())[0]
    bc = _values_backcolor(vj)
    assert bc is not None
    grad = bc["solid"]["color"]["expr"]["FillRule"]["FillRule"]["linearGradient3"]
    assert grad["min"]["color"]["Literal"]["Value"] == "'#f28e2b'"
    assert grad["mid"]["value"]["Literal"]["Value"] == "0.0D"
    assert grad["max"]["color"]["Literal"]["Value"] == "'#4e79a7'"
    fact = _cf_fact(res["candidate_records"], "Heat")
    assert fact["status"] == "emitted"
    assert fact["default_palette"] is True
    assert any("default continuous palette" in w["reason"] for w in res["warnings"])


def test_categorical_colour_legend_is_not_a_gradient():
    # A discrete (categorical) colour legend is Tier-2 legend styling, not a cell heat scale:
    # no color_gradient is parsed and no fill is emitted.
    style = ("<style><style-rule element='mark'><encoding attr='color' type='palette' "
             "field='[federated.abc].[none:Region:nk]'>"
             "<color-palette type='regular'><color>#111111</color><color>#222222</color>"
             "</color-palette></encoding></style-rule></style>")
    enc = ("<encodings><color column='[federated.abc].[none:Region:nk]' />"
           "<text column='[federated.abc].[sum:Sales:qk]' /></encodings>")
    ir = parse_twb(_workbook(_heat_ws("Heat", color_field="none:Region:nk",
                                      encodings=enc, style=style)))
    assert ir["worksheets"][0]["color_gradient"] is None


# -- default (automatic) continuous colour ramp -- Tableau serialises NO <color-palette> -----------
# When the author keeps Tableau's default automatic colour ramp on a continuous measure, Tableau
# writes the colour encoding (``type='interpolated'``) but NO ``<color-palette>``. The exact colours
# are unrecoverable, so a standard ColorBrewer stand-in is SYNTHESISED (faithful direction) and
# DISCLOSED via a warning, rather than silently dropping the heat scale (the prior behaviour).
def _mark_color_style_no_palette(field_token, enc_type="interpolated", center=None):
    center_attr = f" center='{center}'" if center is not None else ""
    return (f"<style><style-rule element='mark'>"
            f"<encoding attr='color'{center_attr} type='{enc_type}' field='{field_token}'>"
            f"</encoding></style-rule></style>")


def test_default_continuous_palette_synthesised_when_no_explicit_stops():
    # A continuous (interpolated) colour encoding with NO <color-palette> -> a synthesised sequential
    # default gradient flagged ``default_palette`` (was ``None`` = a silent drop before the fix).
    style = _mark_color_style_no_palette("[federated.abc].[sum:Sales:qk]")
    enc = "<encodings><color column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    ir = parse_twb(_workbook(_heat_ws("Heat", color_field="sum:Sales:qk",
                                      encodings=enc, style=style)))
    cg = ir["worksheets"][0]["color_gradient"]
    assert cg is not None
    assert cg["default_palette"] is True
    assert cg["palette_type"] == "ordered-sequential"
    assert cg["center"] is None
    assert len(cg["colors"]) >= 2          # a usable min -> max ramp
    assert cg["interpolated"] is True
    assert cg["is_table_calc"] is False


def test_default_continuous_palette_emits_backcolor_and_discloses():
    # The synthesised default ramp emits a real backColor FillRule (linearGradient2) AND a disclosure
    # warning naming the default palette -- warn-never-wrong (emit the scale, flag the approximation).
    style = _mark_color_style_no_palette("[federated.abc].[sum:Sales:qk]")
    enc = "<encodings><color column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    res = migrate_twb_to_pbir(_workbook(
        _heat_ws("Heat", color_field="sum:Sales:qk", encodings=enc, style=style)))
    vj = list(_visual_parts(res["parts"]).values())[0]
    vo = _values_objects(vj)
    assert vo, "expected a default-palette conditional-format fill"
    assert "linearGradient2" in _fill_rule(vo)["FillRule"]
    fact = _cf_fact(res["candidate_records"], "Heat")
    assert fact["status"] == "emitted"
    assert fact["default_palette"] is True
    disclosures = [w for w in res["warnings"] if "default continuous palette" in w["reason"]]
    assert len(disclosures) == 1           # exactly one warning, no double-warn
    assert "sequential" in disclosures[0]["reason"]


def test_default_diverging_palette_when_center_present():
    # A continuous encoding with a ``center`` but no palette -> a synthesised DIVERGING default
    # (linearGradient3, centre pinned) with a matching disclosure.
    style = _mark_color_style_no_palette("[federated.abc].[sum:Profit:qk]", center="0.0")
    enc = "<encodings><color column='[federated.abc].[sum:Profit:qk]' /></encodings>"
    res = migrate_twb_to_pbir(_workbook(
        _heat_ws("Heat", color_field="sum:Profit:qk", encodings=enc, style=style)))
    vj = list(_visual_parts(res["parts"]).values())[0]
    vo = _values_objects(vj)
    assert vo, "expected a default diverging fill"
    grad = _fill_rule(vo)["FillRule"]["linearGradient3"]
    assert grad["mid"]["value"]["Literal"]["Value"] == "0.0D"   # centre pinned
    assert any("diverging" in w["reason"] and "default continuous palette" in w["reason"]
               for w in res["warnings"])


def test_explicit_palette_not_flagged_default_and_no_disclosure():
    # Guard: an EXPLICIT palette is byte-unchanged by the default-synthesis path -- no
    # ``default_palette`` flag on the IR or the fact, and no default-palette disclosure warning.
    style = _mark_color_style("[federated.abc].[sum:Sales:qk]", "ordered-sequential",
                              ["#f7fbff", "#08306b"])
    enc = "<encodings><color column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    wb = _workbook(_heat_ws("Heat", color_field="sum:Sales:qk", encodings=enc, style=style))
    cg = parse_twb(wb)["worksheets"][0]["color_gradient"]
    assert "default_palette" not in cg
    res = migrate_twb_to_pbir(wb)
    fact = _cf_fact(res["candidate_records"], "Heat")
    assert fact["status"] == "emitted"
    assert "default_palette" not in fact
    assert not any("default continuous palette" in w["reason"] for w in res["warnings"])


# -- named built-in continuous palettes (name-only, no explicit stops) ---------
# Tableau serialises a built-in NAMED continuous palette (e.g. ``orange_blue_diverging_10_0``) by
# NAME + ``min`` / ``max`` / ``reverse`` with NO ``<color-palette>`` stops. The name's hue tokens
# name the two ends and ``diverging`` (or a domain straddling zero) marks a diverging scale centred
# at zero; ``reverse='true'`` flips min <-> max. A DISCLOSED stand-in is reconstructed (warn-never-
# wrong) rather than falling back to a generic sequential ramp that loses the author's intent.
def _mark_color_style_named(field_token, palette, min_v=None, max_v=None, reverse=None):
    attrs = f" palette='{palette}'"
    if min_v is not None:
        attrs += f" min='{min_v}'"
    if max_v is not None:
        attrs += f" max='{max_v}'"
    if reverse is not None:
        attrs += f" reverse='{reverse}'"
    return (f"<style><style-rule element='mark'>"
            f"<encoding attr='color'{attrs} type='interpolated' field='{field_token}'>"
            f"</encoding></style-rule></style>")


def _named_cg(palette, min_v=None, max_v=None, reverse=None):
    style = _mark_color_style_named("[federated.abc].[sum:Sent:qk]", palette,
                                    min_v=min_v, max_v=max_v, reverse=reverse)
    enc = "<encodings><color column='[federated.abc].[sum:Sent:qk]' /></encodings>"
    ir = parse_twb(_workbook(_heat_ws("Heat", color_field="sum:Sent:qk",
                                      encodings=enc, style=style)))
    return ir["worksheets"][0]["color_gradient"]


def test_named_diverging_palette_reconstructs_centered_family_ramp():
    # ``orange_blue_diverging_10_0`` (min<0<max, no explicit stops) -> a diverging (3-stop) ramp
    # pinned at zero whose ends are the named hues (orange .. blue), flagged default_palette.
    cg = _named_cg("orange_blue_diverging_10_0", min_v="-1.0", max_v="1.0")
    assert cg is not None
    assert cg["default_palette"] is True
    assert cg["palette_type"] == "ordered-diverging"
    assert cg["center"] == 0.0
    assert len(cg["colors"]) == 3
    assert cg["colors"][0].lower() == "#f28e2b"     # orange -> min
    assert cg["colors"][-1].lower() == "#4e79a7"    # blue -> max


def test_named_diverging_palette_reverse_flips_ends():
    # ``reverse='true'`` flips the domain ends: blue -> min, orange -> max (matches the source
    # dashboard where negative sentiment reads blue and positive reads orange). Centre unchanged.
    cg = _named_cg("orange_blue_diverging_10_0", min_v="-1.0", max_v="1.0", reverse="true")
    assert cg["palette_type"] == "ordered-diverging"
    assert cg["center"] == 0.0
    assert cg["colors"][0].lower() == "#4e79a7"     # blue -> min after reverse
    assert cg["colors"][-1].lower() == "#f28e2b"    # orange -> max after reverse


def test_named_palette_domain_straddling_zero_is_diverging_without_name():
    # A domain that straddles zero marks a diverging scale centred at zero even when the name lacks
    # the word "diverging".
    cg = _named_cg("red_green_10_0", min_v="-5", max_v="5")
    assert cg["palette_type"] == "ordered-diverging"
    assert cg["center"] == 0.0
    assert len(cg["colors"]) == 3


def test_named_sequential_single_hue_stays_sequential():
    # A single-hue named palette with a non-straddling domain stays sequential (2-stop, no centre).
    cg = _named_cg("blue_10_0", min_v="0", max_v="10")
    assert cg["palette_type"] == "ordered-sequential"
    assert cg["center"] is None
    assert len(cg["colors"]) == 2
    assert cg["colors"][-1].lower() == "#4e79a7"    # blue -> max


def test_named_diverging_unrecognised_hue_falls_back_to_generic():
    # An unrecognised hue family still gets a diverging generic ColorBrewer stand-in (3 stops,
    # centred) -- never a silent drop, never a guessed hue.
    from twb_to_pbir import _DEFAULT_DIVERGING_COLORS
    cg = _named_cg("mystery_diverging_10_0", min_v="-1", max_v="1")
    assert cg["palette_type"] == "ordered-diverging"
    assert cg["center"] == 0.0
    assert len(cg["colors"]) == 3
    assert cg["colors"] == list(_DEFAULT_DIVERGING_COLORS)


# -- categorical mark colours (explicit author member -> hex palette) ----------
# An explicit per-member colour map (``<map to='#hex'><bucket>"Member"</bucket></map>``) is
# unambiguous author intent. On the discrete categorical charts (column / bar / pie / donut) it
# becomes a PBIR ``visual.objects.dataPoint`` per-member ``fill`` targeted by a ``scopeId`` data
# selector. WARN-NEVER-WRONG: a palette on an unsupported visual type, or whose coloured dimension
# is not projected, defers (no dataPoint, a warning, the raw palette kept on the candidate record).
def _palette_style(field_token, members):
    # members: list of (member_value, hex); a string bucket is wrapped in literal double quotes.
    maps = "".join(
        "<map to='{0}'><bucket>&quot;{1}&quot;</bucket></map>".format(hexv, val)
        for val, hexv in members)
    return ("<style><style-rule element='mark'>"
            "<encoding attr='color' type='palette' field='{0}'>{1}</encoding>"
            "</style-rule></style>".format(field_token, maps))


def _data_point_objects(visual_json):
    return visual_json["visual"].get("objects", {}).get("dataPoint")


def _mc_fact(records, worksheet):
    rec = next(r for r in records if r["worksheet"] == worksheet)
    return rec.get("mark_colors")


_REGION_PALETTE = [("Central", "#4e79a7"), ("West", "#76b7b2"), ("South", "#e15759")]


def _stacked_palette_ws(name="Stacked"):
    enc = "<encodings><color column='[federated.abc].[none:Region:nk]' /></encodings>"
    return _worksheet(name, "Bar",
                      rows="[federated.abc].[sum:Sales:qk]",
                      cols="[federated.abc].[none:Category:nk]",
                      deps_extra=_INST, encodings=enc,
                      style=_palette_style("[federated.abc].[none:Region:nk]", _REGION_PALETTE))


def test_categorical_palette_parsed_into_ir():
    ir = parse_twb(_workbook(_stacked_palette_ws()))
    mc = ir["worksheets"][0]["mark_colors"]
    assert mc is not None
    # author order is preserved; each member carries its explicit hex
    assert [(m["value"], m["color"]) for m in mc["members"]] == _REGION_PALETTE
    assert "Region" in mc["field_token"]


def test_categorical_palette_emits_datapoint_fills_with_scope_selectors():
    parts = emit_pbir(parse_twb(_workbook(_stacked_palette_ws())))
    vj = list(_visual_parts(parts).values())[0]
    assert vj["visual"]["visualType"] == "columnChart"
    dp = _data_point_objects(vj)
    assert dp and len(dp) == len(_REGION_PALETTE)
    series_field = _query_state(vj)["Series"]["projections"][0]["field"]
    for entry, (member, hexv) in zip(dp, _REGION_PALETTE):
        fill = entry["properties"]["fill"]["solid"]["color"]["expr"]["Literal"]["Value"]
        assert fill == "'{0}'".format(hexv)
        comp = entry["selector"]["data"][0]["scopeId"]["Comparison"]
        assert comp["ComparisonKind"] == 0                 # Equal
        assert comp["Left"] == series_field                # reuse the projected column expr
        assert comp["Right"]["Literal"]["Value"] == "'{0}'".format(member)


def test_categorical_palette_fact_recorded_emitted():
    res = migrate_twb_to_pbir(_workbook(_stacked_palette_ws()))
    fact = _mc_fact(res["candidate_records"], "Stacked")
    assert fact["status"] == "emitted"
    assert fact["kind"] == "categorical_palette"
    assert [(m["value"], m["color"]) for m in fact["members"]] == _REGION_PALETTE


def test_categorical_palette_on_a_line_is_APPLIED_not_deferred():
    # A colour dimension's member palette applies to LINE and AREA, not just the discrete
    # categorical charts. The old rule deferred here on the belief that an explicit dataPoint
    # override "can drop the line" -- disproven by the adjudicated rebuild of the time-series
    # corpus workbook, whose orange line and cyan area BOTH carry a dataPoint fill (the line
    # additionally needs lineStyles.strokeColor, which is what was actually missing). Deferring
    # meant a three-series green line rebuilt in one flat colour, which is the most visible
    # per-visual colour defect there is.
    enc = "<encodings><color column='[federated.abc].[none:Region:nk]' /></encodings>"
    ws = _worksheet("Trend", "Line",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[mn:Order Date:ok]",
                    deps_extra=_INST, encodings=enc,
                    style=_palette_style("[federated.abc].[none:Region:nk]", _REGION_PALETTE))
    res = migrate_twb_to_pbir(_workbook(ws))
    vj = list(_visual_parts(res["parts"]).values())[0]
    assert vj["visual"]["visualType"] == "lineChart"
    objs = _data_point_objects(vj)
    assert objs, "a line chart must carry its authored member colours"
    emitted = [o["properties"]["fill"]["solid"]["color"]["expr"]["Literal"]["Value"].strip("'")
               for o in objs if "fill" in o.get("properties", {})]
    assert [c for _v, c in _REGION_PALETTE] == emitted
    fact = _mc_fact(res["candidate_records"], "Trend")
    assert fact["status"] == "emitted"
    assert [(m["value"], m["color"]) for m in fact["members"]] == _REGION_PALETTE


def test_categorical_palette_unprojected_dimension_defers():
    # The style palette names Region, but no colour pill is on the marks card, so Region is not a
    # projection -> the per-member selector could not resolve -> defer (no dataPoint).
    ws = _worksheet("Plain Cols", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST,
                    style=_palette_style("[federated.abc].[none:Region:nk]", _REGION_PALETTE))
    res = migrate_twb_to_pbir(_workbook(ws))
    vj = list(_visual_parts(res["parts"]).values())[0]
    assert _data_point_objects(vj) is None
    fact = _mc_fact(res["candidate_records"], "Plain Cols")
    assert fact["status"] == "deferred"
    assert "not bound" in fact["reason"]


def test_chart_without_palette_emits_no_datapoint():
    # Additivity: a stacked column with a colour legend but NO explicit palette carries neither a
    # dataPoint object nor a mark_colors fact -- the report is byte-unchanged from before.
    enc = "<encodings><color column='[federated.abc].[none:Region:nk]' /></encodings>"
    ws = _worksheet("Stacked", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, encodings=enc)
    res = migrate_twb_to_pbir(_workbook(ws))
    vj = list(_visual_parts(res["parts"]).values())[0]
    assert _data_point_objects(vj) is None
    assert _mc_fact(res["candidate_records"], "Stacked") is None


def test_single_default_mark_color_is_not_emitted():
    # Tableau writes a ``mark-color`` rule on EVERY worksheet, including the inert default it emits
    # when the author chose nothing. Once a field sits on the Color shelf the marks are coloured PER
    # MEMBER and that flat value is dead metadata -- applying it would repaint the whole segmented
    # chart one colour (here Tableau's default #b4b4b4, flattening a Region-coloured bar to grey).
    # ``mark_colors`` alone cannot guard this: it holds only an EXPLICIT member palette, so a Color
    # encoding with no authored palette leaves it empty while still owning the colour.
    style = ("<style><style-rule element='mark'><format attr='mark-color' value='#b4b4b4' />"
             "</style-rule></style>")
    enc = "<encodings><color column='[federated.abc].[none:Region:nk]' /></encodings>"
    ws = _worksheet("Stacked", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, encodings=enc, style=style)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["mark_colors"] is None
    vj = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert _data_point_objects(vj) is None


def test_a_constant_mark_color_lands_on_a_standalone_worksheet_page_too():
    # A worksheet is emitted by TWO paths -- one per dashboard zone, one per standalone worksheet
    # page -- and this step existed on the dashboard path only. A workbook of LOOSE worksheets
    # therefore rebuilt every chart in Power BI's default blue while the SAME sheet on a dashboard
    # came out correct. Measured on a nine-sheet workbook: three orange charts all rendered blue.
    style = ("<style><style-rule element='mark'><format attr='mark-color' value='#F28E2B' />"
             "</style-rule></style>")
    ws = _worksheet("Small Bar", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, style=style)
    vj = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0]
    dp = _data_point_objects(vj)
    assert dp[0]["properties"]["defaultColor"]["solid"]["color"]["expr"][
        "Literal"]["Value"] == "'#f28e2b'"


def test_a_constant_mark_color_on_a_standalone_line_page_colours_the_stroke():
    # A line's colour IS its stroke: ``dataPoint`` alone leaves the line on the theme colour. The
    # standalone path was dropping the stroke half as well as the fill.
    style = ("<style><style-rule element='mark'><format attr='mark-color' value='#F28E2B' />"
             "</style-rule></style>")
    tmonth = ("<column-instance column='[Order Date]' derivation='Month-Trunc' "
              "name='[tmn:Order Date:qk]' pivot='key' type='quantitative' />")
    ws = _worksheet("Moving Avg", "Line",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[tmn:Order Date:qk]",
                    deps_extra=_INST + tmonth, style=style)
    vj = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0]
    stroke = vj["visual"]["objects"]["lineStyles"][0]["properties"]["strokeColor"]
    assert stroke["solid"]["color"]["expr"]["Literal"]["Value"] == "'#f28e2b'"


# -- measure-series colours (datasource "Measure Names" palette) ---------------
# When a chart colours its marks by MEASURE IDENTITY -- either a [:Measure Names] colour pill or a
# measure VALUE on Color -- each member measure renders in its own colour drawn from the workbook's
# datasource-level "Measure Names" palette (the author's Sales-orange / Profit-blue convention). The
# faithful PBIR home is a per-measure ``dataPoint`` fill targeted by a ``metadata`` selector (the
# measure's queryRef). A chart coloured by a DIMENSION keeps its own categorical palette instead.
_PROFIT_HEX = "#4e79a7"   # blue
_SALES_HEX = "#f28e2b"    # orange


def _measure_palette_ds():
    # the shared datasource with Sales un-renamed (remote-name == logical name, as in the real
    # target workbook, so BOTH measure series resolve) + the global Measure-Names colour palette
    # (stored once on ``<datasource><style>``, shared by every Measure-Names-coloured sheet).
    ds = _DATASOURCE.replace("<remote-name>Sales Amount</remote-name>",
                             "<remote-name>Sales</remote-name>")
    style = (
        "<style><style-rule element='mark'>"
        "<encoding attr='color' field='[:Measure Names]' type='palette'>"
        f"<map to='{_PROFIT_HEX}'><bucket>&quot;[federated.abc].[sum:Profit:qk]&quot;</bucket></map>"
        f"<map to='{_SALES_HEX}'><bucket>&quot;[federated.abc].[sum:Sales:qk]&quot;</bucket></map>"
        "</encoding></style-rule></style>")
    return ds.replace("</datasource>", style + "</datasource>", 1)


def _measure_palette_workbook(worksheets):
    return ("<?xml version='1.0' encoding='utf-8' ?>\n<workbook>"
            + _measure_palette_ds()
            + "<worksheets>" + worksheets + "</worksheets></workbook>")


def _metadata_fills(visual_json):
    # {queryRef -> literal hex value} for every dataPoint fill targeted by a metadata (measure)
    # selector (the per-measure series fills); ignores categorical scopeId / gradient fills.
    dp = visual_json["visual"].get("objects", {}).get("dataPoint") or []
    return {e["selector"]["metadata"]:
            e["properties"]["fill"]["solid"]["color"]["expr"]["Literal"]["Value"]
            for e in dp if "metadata" in e.get("selector", {})}


def _ms_line_ws(name="MN Line"):
    # two measures on Rows + a date on Cols, coloured by Measure Names -> a line measure series.
    enc = "<encodings><color column='[federated.abc].[:Measure Names]' /></encodings>"
    return _worksheet(name, "Line",
                      rows="[federated.abc].[Multiple Values]",
                      cols="[federated.abc].[mn:Order Date:ok]",
                      deps_extra=_INST, encodings=enc,
                      filters=_mv_filter(["sum:Sales:qk", "sum:Profit:qk"]))


def _ms_bar_ws(name="MV Bar"):
    # two measures on Rows + a dimension on Cols, coloured by a measure VALUE (sum:Profit) -- the
    # broadened "colour by measure identity" path (the Sheet-1 case), not Measure Names.
    enc = "<encodings><color column='[federated.abc].[sum:Profit:qk]' /></encodings>"
    return _worksheet(name, "Bar",
                      rows="[federated.abc].[Multiple Values]",
                      cols="[federated.abc].[none:Category:nk]",
                      deps_extra=_INST, encodings=enc,
                      filters=_mv_filter(["sum:Sales:qk", "sum:Profit:qk"]))


def test_measure_names_palette_parsed_into_ir():
    ir = parse_twb(_measure_palette_workbook(_ms_line_ws()))
    assert ir["worksheets"][0]["measure_colors"] == {"profit": _PROFIT_HEX, "sales": _SALES_HEX}


def test_measure_series_line_emits_per_measure_metadata_fills():
    parts = emit_pbir(parse_twb(_measure_palette_workbook(_ms_line_ws())))
    vj = list(_visual_parts(parts).values())[0]
    assert vj["visual"]["visualType"] == "lineChart"
    assert _metadata_fills(vj) == {
        "Sum(Orders.Sales)": "'{0}'".format(_SALES_HEX),
        "Sum(Orders.Profit)": "'{0}'".format(_PROFIT_HEX)}


def test_measure_value_colour_attaches_palette_detection():
    # The broadened detection branch: colouring by a measure VALUE (kind == "value"), not only by
    # Measure Names, still attaches the datasource measure palette to the worksheet (the Sheet-1
    # case). Emit of the per-measure fills is exercised by the Measure-Names line test above -- the
    # two paths share ``_measure_series_colors``, which only depends on ``measure_colors`` being set.
    ir = parse_twb(_measure_palette_workbook(_ms_bar_ws()))
    assert ir["worksheets"][0]["measure_colors"] == {"profit": _PROFIT_HEX, "sales": _SALES_HEX}


def test_measure_series_fact_recorded_emitted():
    res = migrate_twb_to_pbir(_measure_palette_workbook(_ms_line_ws()))
    rec = next(r for r in res["candidate_records"] if r["worksheet"] == "MN Line")
    fact = rec["measure_colors"]
    assert fact["status"] == "emitted"
    assert fact["kind"] == "measure_series_palette"
    assert fact["count"] == 2


def test_dimension_coloured_chart_skips_measure_series_palette():
    # A chart coloured by a DIMENSION (Region) must NOT pick up the measure palette even though the
    # datasource declares one -- measure_colors stays None and no metadata fill is emitted.
    enc = "<encodings><color column='[federated.abc].[none:Region:nk]' /></encodings>"
    ws = _worksheet("Dim Bar", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, encodings=enc)
    ir = parse_twb(_measure_palette_workbook(ws))
    assert ir["worksheets"][0]["measure_colors"] is None
    vj = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert _metadata_fills(vj) == {}


def test_measure_palette_does_not_leak_into_map():
    # A measure-coloured choropleth carries measure_colors (its colour pill IS a measure value) but
    # is NOT a per-measure series -> no metadata fill and no deferral warning (silent skip).
    enc = ("<encodings><color column='[federated.abc].[sum:Profit:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' /></encodings>")
    res = migrate_twb_to_pbir(_measure_palette_workbook(
        _geo_ws("Profit by State", "Automatic", enc)))
    vj = list(_visual_parts(res["parts"]).values())[0]
    assert vj["visual"]["visualType"] == "azureMap"
    assert _metadata_fills(vj) == {}
    assert not any("measure series colours deferred" in w["reason"] for w in res["warnings"])


def test_no_datasource_palette_emits_no_measure_series():
    # Additivity: the same Measure-Names line WITHOUT a datasource palette emits no metadata fill
    # and carries no measure_colors fact (the report is byte-unchanged from before).
    ir = parse_twb(_workbook(_ms_line_ws()))
    assert ir["worksheets"][0]["measure_colors"] is None
    vj = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert _metadata_fills(vj) == {}


# -- continuous mark colour on a CARTESIAN chart -> dataPoint.fill FillRule ---------------------------
# A measure on Tableau's Color shelf with an interpolated ramp (e.g. a diverging blue -> grey -> orange
# scale on Sum(Profit)) colours a chart's marks continuously. Unlike a highlight table (backColor bound
# to a projected queryRef), a chart carries the colour measure on neither the Category nor the value
# axis, so the FillRule ``Input`` is built directly from the colour field's aggregation and the
# selector is a data-plane wildcard (matchingOption 0, no metadata). Verified against a Desktop render.
_CONT_STOPS = ["#4E79A7", "#BAB0AC", "#F28E2B"]


def _cont_color_chart_ws(name="Cont Bar", mark="Bar", center="0.0", palette_type="ordered-diverging",
                         stops=None, color_field="[federated.abc].[sum:Profit:qk]"):
    stops = stops if stops is not None else _CONT_STOPS
    style = _mark_color_style(color_field, palette_type, stops, center=center,
                              enc_type="custom-interpolated")
    enc = f"<encodings><color column='{color_field}' /></encodings>"
    return _worksheet(name, mark,
                      rows="[federated.abc].[sum:Sales:qk]",
                      cols="[federated.abc].[none:Category:nk]",
                      deps_extra=_INST, encodings=enc, style=style)


def _chart_fill_rule(visual_json):
    dp = visual_json["visual"].get("objects", {}).get("dataPoint") or []
    grad = next((e for e in dp
                 if "FillRule" in e["properties"]["fill"]["solid"]["color"].get("expr", {})), None)
    return grad


def test_continuous_colour_bar_emits_datapoint_lineargradient3_wildcard_selector():
    vj = list(_visual_parts(emit_pbir(parse_twb(_workbook(_cont_color_chart_ws())))).values())[0]
    assert vj["visual"]["visualType"] == "clusteredColumnChart"
    entry = _chart_fill_rule(vj)
    assert entry is not None, "expected a continuous dataPoint fill on the chart"
    # a data-plane wildcard selector (per-mark), NOT a metadata (measure-series) or scopeId selector
    assert entry["selector"]["data"][0]["dataViewWildcard"]["matchingOption"] == 0
    assert "metadata" not in entry["selector"]
    fr = entry["properties"]["fill"]["solid"]["color"]["expr"]["FillRule"]
    # Input is the colour measure's aggregation (Sum of Profit), built directly (no projection needed)
    assert fr["Input"]["Aggregation"]["Function"] == 0
    assert fr["Input"]["Aggregation"]["Expression"]["Column"]["Property"] == "Profit"
    grad = fr["FillRule"]["linearGradient3"]
    assert grad["min"]["color"]["Literal"]["Value"] == "'#4E79A7'"
    assert grad["mid"]["color"]["Literal"]["Value"] == "'#BAB0AC'"
    assert grad["mid"]["value"]["Literal"]["Value"] == "0.0D"     # centre pinned as a double literal
    assert grad["max"]["color"]["Literal"]["Value"] == "'#F28E2B'"


def test_continuous_colour_scatter_emits_datapoint_fill():
    # The scatter case (the Twitter dashboard headline): a diverging measure on Color -> a per-mark
    # continuous fill on the scatterChart, same shape as the bar. A scatter needs a detail (lod)
    # dimension to disaggregate its marks.
    enc = ("<encodings><lod column='[federated.abc].[none:Category:nk]' />"
           "<color column='[federated.abc].[sum:Sales:qk]' /></encodings>")
    ws = _worksheet("Cont Scatter", "Circle",
                    rows="[federated.abc].[sum:Profit:qk]",
                    cols="[federated.abc].[sum:Sales:qk]",
                    deps_extra=_INST, encodings=enc,
                    style=_mark_color_style("[federated.abc].[sum:Sales:qk]", "ordered-diverging",
                                            _CONT_STOPS, center="0.0", enc_type="custom-interpolated"))
    vj = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0]
    assert vj["visual"]["visualType"] == "scatterChart"
    assert _chart_fill_rule(vj) is not None


def test_scatter_bare_continuous_colour_emits_automatic_default_fill():
    # The Test Dashboard 2 headline: a scatter whose Color shelf holds a continuous measure but whose
    # worksheet <style> is empty (Tableau's AUTOMATIC default palette). It now emits a DISCLOSED default
    # diverging dataPoint fill (orange .. grey@0 .. blue) instead of dropping the colour channel.
    enc = ("<encodings><lod column='[federated.abc].[none:Category:nk]' />"
           "<color column='[federated.abc].[sum:Sales:qk]' /></encodings>")
    ws = _worksheet("Auto Scatter", "Circle",
                    rows="[federated.abc].[sum:Profit:qk]",
                    cols="[federated.abc].[sum:Sales:qk]",
                    deps_extra=_INST, encodings=enc, style="")
    res = migrate_twb_to_pbir(_workbook(ws))
    vj = list(_visual_parts(res["parts"]).values())[0]
    assert vj["visual"]["visualType"] == "scatterChart"
    fr = _chart_fill_rule(vj)
    assert fr is not None
    grad = fr["properties"]["fill"]["solid"]["color"]["expr"]["FillRule"]["FillRule"]["linearGradient3"]
    assert grad["min"]["color"]["Literal"]["Value"] == "'#f28e2b'"
    assert grad["mid"]["value"]["Literal"]["Value"] == "0.0D"
    assert grad["max"]["color"]["Literal"]["Value"] == "'#4e79a7'"
    rec = next(r for r in res["candidate_records"] if r["worksheet"] == "Auto Scatter")
    assert rec["chart_continuous_fill"]["default_palette"] is True


# -- treemap (marks-card dimension tiled by a measure; no axis pills) ---------------------------------
# A Tableau treemap is an Automatic/Square mark with a dimension on Text (the tiles) sized by a measure
# on Size, optionally shaded by a continuous measure on Colour -- and NO axis pills. Power BI has a
# native treemap (Group + Values), and the continuous colour reuses the cartesian dataPoint.fill path.
def _treemap_worksheet(name="Tree Map", mark="Automatic",
                       text_col="[federated.abc].[none:Category:nk]",
                       size_col="[federated.abc].[sum:Sales:qk]",
                       color_col="[federated.abc].[sum:Sales:qk]",
                       deps_extra=_INST, style=""):
    enc = "<encodings>"
    if text_col:
        enc += f"<text column='{text_col}' />"
    if size_col:
        enc += f"<size column='{size_col}' />"
    if color_col:
        enc += f"<color column='{color_col}' />"
    enc += "</encodings>"
    return _worksheet(name, mark, rows="", cols="", deps_extra=deps_extra, encodings=enc, style=style)


def test_marks_card_dim_sized_by_measure_is_treemap():
    ir = parse_twb(_workbook(_treemap_worksheet()))
    w = ir["worksheets"][0]
    assert w["visual_type"] == "treemap"
    vis = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vis["visual"]["visualType"] == "treemap"
    state = _query_state(vis)
    assert "Group" in state and "Values" in state
    assert state["Group"]["projections"][0]["field"]["Column"]["Property"] == "Category"
    assert state["Values"]["projections"][0]["field"]["Aggregation"]["Function"] == 0  # Sum(Sales)


def test_vt_treemap_maps_to_pbir_treemap():
    from twb_to_pbir import _VT_TO_PBIR, VT_TREEMAP
    assert _VT_TO_PBIR[VT_TREEMAP] == "treemap"


def test_treemap_continuous_colour_measure_shades_tiles():
    # A continuous measure on Colour shades the tiles via a dataPoint.fill FillRule -- the SAME per-mark
    # fill the cartesian charts emit, NOT a second Values well. Size = Sales, Colour = Profit: Values
    # sizes the tiles by Sales while the fill shades them by Profit -- both bind faithfully.
    ws = _treemap_worksheet(
        color_col="[federated.abc].[sum:Profit:qk]",
        style=_mark_color_style("[federated.abc].[sum:Profit:qk]", "ordered-diverging",
                                _CONT_STOPS, center="0.0", enc_type="custom-interpolated"))
    vj = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0]
    assert vj["visual"]["visualType"] == "treemap"
    fr = _chart_fill_rule(vj)
    assert fr is not None, "expected a continuous dataPoint fill on the treemap tiles"
    inp = fr["properties"]["fill"]["solid"]["color"]["expr"]["FillRule"]["Input"]
    assert inp["Aggregation"]["Expression"]["Column"]["Property"] == "Profit"
    state = _query_state(vj)
    val_col = state["Values"]["projections"][0]["field"]["Aggregation"]["Expression"]["Column"]["Property"]
    assert val_col == "Sales_Amount"                 # the colour measure did not displace the size Values


def test_packed_bubble_circle_marks_card_is_not_a_treemap():
    # A Circle (packed-bubble) marks-card layout is excluded from the treemap rescue by the mark gate
    # and keeps its own path -- the treemap must never hijack it.
    ir = parse_twb(_workbook(_treemap_worksheet(mark="Circle")))
    assert ir["worksheets"][0]["visual_type"] != "treemap"


def test_square_mark_with_axis_dims_stays_matrix_not_treemap():
    # A Square mark WITH dims on both rows and cols (a heat grid / "Measure Swap Heat Map") is already a
    # matrix; the treemap rescue is gated on EMPTY rows/cols so it never reaches this worksheet.
    enc = "<encodings><size column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    ws = _worksheet("Heat Grid", "Square",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="[federated.abc].[none:Region:nk]",
                    deps_extra=_INST, encodings=enc)
    assert parse_twb(_workbook(ws))["worksheets"][0]["visual_type"] == "matrix"


def test_dimension_only_marks_card_stays_text_list_table_not_treemap():
    # A dimension-only marks card (no measure anywhere) is Tableau's text list -> a one-column table,
    # NOT a treemap (the treemap rescue requires a marks-card measure via tm_value).
    ir = parse_twb(_workbook(_treemap_worksheet(size_col=None, color_col=None)))
    assert ir["worksheets"][0]["visual_type"] == "table"


def test_continuous_colour_sequential_emits_lineargradient2():
    ws = _cont_color_chart_ws(center=None, palette_type="ordered-sequential",
                              stops=["#f7fbff", "#08306b"])
    vj = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0]
    fr = _chart_fill_rule(vj)["properties"]["fill"]["solid"]["color"]["expr"]["FillRule"]
    grad = fr["FillRule"]["linearGradient2"]
    assert grad["min"]["color"]["Literal"]["Value"] == "'#f7fbff'"
    assert grad["max"]["color"]["Literal"]["Value"] == "'#08306b'"
    assert "linearGradient3" not in fr["FillRule"]


def test_continuous_colour_chart_fact_recorded_emitted():
    res = migrate_twb_to_pbir(_workbook(_cont_color_chart_ws()))
    rec = next(r for r in res["candidate_records"] if r["worksheet"] == "Cont Bar")
    fact = rec["chart_continuous_fill"]
    assert fact["status"] == "emitted"
    assert fact["kind"] == "chart_continuous_fill"
    assert fact["colors"] == _CONT_STOPS
    assert fact["center"] == 0.0
    assert fact["bound_measure"] == "Sum(Orders.Profit)"


def test_continuous_colour_chart_does_not_emit_measure_series_deferral():
    # With a datasource measure palette present, a continuous-coloured chart must NOT also fire the
    # spurious "measure series colours deferred" warning -- the continuous fill owns the mark colour.
    res = migrate_twb_to_pbir(_measure_palette_workbook(_cont_color_chart_ws()))
    assert not any("measure series colours deferred" in w["reason"] for w in res["warnings"])
    assert not any("continuous mark colours deferred" in w["reason"] for w in res["warnings"])


def test_chart_without_gradient_emits_no_continuous_fill():
    # Additivity: a plain bar chart (no interpolated colour <style>) carries no chart_continuous_fill
    # fact and no gradient dataPoint fill (byte-unchanged from before).
    ws = _worksheet("Plain Bar", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    res = migrate_twb_to_pbir(_workbook(ws))
    rec = next(r for r in res["candidate_records"] if r["worksheet"] == "Plain Bar")
    assert "chart_continuous_fill" not in rec
    vj = list(_visual_parts(res["parts"]).values())[0]
    assert _chart_fill_rule(vj) is None


def test_matrix_gradient_still_uses_backcolor_not_chart_fill():
    # A highlight-table matrix with an interpolated colour keeps its backColor conditional format and
    # does NOT pick up a chart dataPoint continuous fill (the new emitter is gated to cartesian charts).
    style = _mark_color_style("[federated.abc].[sum:Sales:qk]", "ordered-sequential",
                              ["#f7fbff", "#08306b"])
    enc = "<encodings><color column='[federated.abc].[sum:Sales:qk]' /></encodings>"
    res = migrate_twb_to_pbir(_workbook(
        _heat_ws("Heat", color_field="sum:Sales:qk", encodings=enc, style=style)))
    rec = next(r for r in res["candidate_records"] if r["worksheet"] == "Heat")
    assert "chart_continuous_fill" not in rec       # silent skip on a matrix
    vj = list(_visual_parts(res["parts"]).values())[0]
    assert _values_backcolor(vj) is not None        # backColor path still owns the gradient


# -- KPI / card label colours --------------------------------------------------
# A recoloured Tableau KPI card writes the category-label colour on its Measure-Names run and the
# value (big-number) colour + size on its value run, inside a ``customized-label``. These map to the
# card formatting objects ``categoryLabels`` (label) and ``dataLabels`` (value); bold is not emitted.
def _card_label_xml():
    return ("<customized-label><formatted-text>"
            f"<run fontcolor='{_SALES_HEX}'><![CDATA[<[federated.abc].[:Measure Names]>]]></run>"
            f"<run bold='true' fontcolor='{_PROFIT_HEX}' fontsize='14'>"
            "<![CDATA[<[federated.abc].[Multiple Values]>]]></run>"
            "</formatted-text></customized-label>")


def _kpi_card_ws(name="KPIs"):
    # two measures, no dimension -> a multiRowCard, with a recoloured customized-label.
    return _worksheet(name, "Bar",
                      rows="[federated.abc].[sum:Sales:qk]",
                      cols="[federated.abc].[sum:Profit:qk]",
                      deps_extra=_INST, pane_extra=_card_label_xml())


def test_card_label_colours_parsed_into_ir():
    ir = parse_twb(_workbook(_kpi_card_ws()))
    cc = ir["worksheets"][0]["card_label_colors"]
    assert cc["category_color"] == _SALES_HEX
    assert cc["value_color"] == _PROFIT_HEX
    assert cc["value_size"] == "14D"


def test_card_label_colours_emit_category_and_data_label_objects():
    vj = list(_visual_parts(emit_pbir(parse_twb(_workbook(_kpi_card_ws())))).values())[0]
    assert vj["visual"]["visualType"] == "multiRowCard"
    objs = vj["visual"]["objects"]
    cat = objs["categoryLabels"][0]["properties"]["color"]["solid"]["color"]["expr"]["Literal"]["Value"]
    val = objs["dataLabels"][0]["properties"]["color"]["solid"]["color"]["expr"]["Literal"]["Value"]
    size = objs["dataLabels"][0]["properties"]["fontSize"]["expr"]["Literal"]["Value"]
    assert cat == "'{0}'".format(_SALES_HEX)
    assert val == "'{0}'".format(_PROFIT_HEX)
    assert size == "14D"
    # A multiRowCard's value object is ``dataLabels`` (verified against ``formatting list-objects``),
    # which -- unlike a ``card``'s ``labels`` -- has NO ``labelDisplayUnits`` channel, so display units
    # are not (and cannot be) pinned on it. (A ``card`` pins them under ``labels`` -- see below.)
    assert "labelDisplayUnits" not in objs["dataLabels"][0]["properties"]


def test_multirow_card_without_recoloured_label_has_no_display_units():
    # A plain two-measure KPI (no customized-label) -> a multiRowCard with no card_label_colors and no
    # categoryLabels. Its value object ``dataLabels`` has no ``labelDisplayUnits`` channel, so none is
    # pinned (a ``card``'s ``labels`` is where display units live -- see the single-measure test).
    ws = _worksheet("Plain KPIs", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[sum:Profit:qk]",
                    deps_extra=_INST)
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["card_label_colors"] is None
    vj = list(_visual_parts(emit_pbir(ir)).values())[0]
    assert vj["visual"]["visualType"] == "multiRowCard"
    objs = vj["visual"].get("objects", {})
    assert "categoryLabels" not in objs
    for entry in objs.get("dataLabels", []):
        assert "labelDisplayUnits" not in entry.get("properties", {})
    assert "labels" not in objs


def test_single_measure_card_pins_display_units_none():
    ws = _worksheet("One KPI", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]", cols="", deps_extra=_INST)
    vj = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0]
    assert vj["visual"]["visualType"] == "cardVisual"
    objs = vj["visual"]["objects"]
    assert objs["value"][0]["selector"] == {"id": "default"}
    assert objs["value"][0]["properties"]["labelDisplayUnits"]["expr"]["Literal"]["Value"] == "1D"
    assert not {"dataLabels", "labels", "categoryLabels"} & objs.keys()


def test_title_kpi_keeps_its_caption_and_styles_only_the_callout():
    from twb_to_pbir import _emit_kpi_title_card

    source = _worksheet("Headline", "Text", rows="[federated.abc].[sum:Sales:qk]",
                        cols="", deps_extra=_INST)
    [ws] = parse_twb(_workbook(source))["worksheets"]
    kpi = {"caption": "Closed Inbound\nReferrals",
           "measure_fields": [dict(ws["rows"][0], number_format="$#,##0")],
           "value_size": "24D", "value_color": "#ac145a"}
    vis, rec = _emit_kpi_title_card(ws, kpi, 0, 0, 221, 77, 0, "page", "Page",
                                   "Orders", None, "headline")
    visual = vis["visual"]
    assert visual["visualType"] == rec["visual_type"] == "cardVisual"
    assert _query_state(vis)["Data"]["projections"][0]["format"] == "$#,##0"
    [label] = visual["objects"]["label"]
    assert label["selector"] == {"id": "default"}
    assert label["properties"]["show"]["expr"]["Literal"]["Value"] == "false"
    [value] = visual["objects"]["value"]
    assert value["selector"] == {"id": "default"}
    assert value["properties"]["fontSize"]["expr"]["Literal"]["Value"] == "24D"
    assert value["properties"]["fontColor"]["solid"]["color"]["expr"]["Literal"]["Value"] == "'#ac145a'"
    [padding] = visual["objects"]["padding"]
    assert padding["selector"] == {"id": "default"}
    assert padding["properties"]["paddingSelection"]["expr"]["Literal"]["Value"] == "'Custom'"
    assert padding["properties"]["paddingUniform"]["expr"]["Literal"]["Value"] == "0L"
    chrome = visual["visualContainerObjects"]
    for name in ("padding", "spacing"):
        container, default = chrome[name]
        assert "selector" not in container
        assert default["selector"] == {"id": "default"}
        assert container["properties"] == default["properties"]
    assert chrome["padding"][0]["properties"]["top"]["expr"]["Literal"]["Value"] == "0D"
    assert chrome["spacing"][0]["properties"]["spaceBelowTitle"]["expr"]["Literal"]["Value"] == "0D"
    assert vis["position"]["height"] == 77
    title = chrome["title"][0]["properties"]
    assert title["text"]["expr"]["Literal"]["Value"] == "'Closed Inbound\nReferrals'"


def test_non_card_visual_gets_no_card_display_units():
    # Additivity: display-units pinning is scoped to the card family; a bar/column visual with a real
    # dimension never gains a card ``labels.labelDisplayUnits`` (nor a ``dataLabels`` one).
    ws = _worksheet("Sales by Cat", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    vj = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0]
    assert vj["visual"]["visualType"] not in ("card", "cardVisual", "multiRowCard")
    objs = vj["visual"].get("objects", {})
    for key in ("dataLabels", "labels"):
        for entry in objs.get(key, []):
            assert "labelDisplayUnits" not in entry.get("properties", {})


# -- slicer header/items font -> textSize (not fontSize) -----------------------
# A slicer ``header``/``items`` object's SIZE channel is ``textSize`` -- NOT the ``fontSize`` every
# title/axis/grid channel uses. Emitting ``fontSize`` there is rejected by the PBIR validator
# (``PBIR_FORMATTING_PROP_UNKNOWN``) and the caption silently clips. ``_slicer_font_props`` renames the
# one divergent key while keeping every other font key identical to the shared builder.
def test_slicer_font_props_renames_font_size_to_text_size():
    from twb_to_pbir import _slicer_font_props
    props = _slicer_font_props({"font_size": "10D", "font_color": "#203040",
                                "bold": True, "font_family": "Segoe UI"})
    assert "fontSize" not in props
    assert props["textSize"]["expr"]["Literal"]["Value"] == "10D"
    # every non-size key is unchanged from the shared font builder
    assert props["fontColor"]["solid"]["color"]["expr"]["Literal"]["Value"] == "'#203040'"
    assert props["bold"]["expr"]["Literal"]["Value"] == "true"
    assert props["fontFamily"]["expr"]["Literal"]["Value"] == "'Segoe UI'"


def test_apply_slicer_format_emits_text_size_and_header_caption():
    from twb_to_pbir import _apply_slicer_format
    visual = {}
    _apply_slicer_format(visual, hdr_style={"font_size": "9D"}, itm_style={"font_size": "8D"},
                         header_text="Program Issue Area")
    hdr = visual["objects"]["header"][0]["properties"]
    itm = visual["objects"]["items"][0]["properties"]
    # SIZE key is textSize on both header and items; fontSize must NEVER appear on a slicer object
    assert hdr["textSize"]["expr"]["Literal"]["Value"] == "9D"
    assert itm["textSize"]["expr"]["Literal"]["Value"] == "8D"
    assert "fontSize" not in hdr and "fontSize" not in itm
    # the authored Tableau caption overrides the header Title text (shown, faithful name)
    assert hdr["text"]["expr"]["Literal"]["Value"] == "'Program Issue Area'"
    assert hdr["show"]["expr"]["Literal"]["Value"] == "true"


# -- nativeQueryRef collision guard (sf-npo Lesson 2) --------------------------
# Two projections in ONE visual that would serialize the SAME ``nativeQueryRef`` (e.g. two columns
# named "Name" from different model tables) collide in the visual query and render "Error fetching
# data". ``_dedupe_native_query_refs`` keeps the first native name clean and qualifies each later
# collision with its source entity, then a counter. ``queryRef`` (the DAX alias) is untouched.
def _col_proj(entity, prop, qref, nref):
    return {"field": {"Column": {"Expression": {"SourceRef": {"Entity": entity}}, "Property": prop}},
            "queryRef": qref, "nativeQueryRef": nref}


def test_dedupe_native_query_refs_qualifies_collision_with_entity():
    state = {"Category": {"projections": [
        _col_proj("Program", "Name", "Program.Name", "Name"),
        _col_proj("Service", "Name", "Service.Name", "Name"),
    ]}}
    _dedupe_native_query_refs(state)
    nrefs = [p["nativeQueryRef"] for p in state["Category"]["projections"]]
    assert nrefs == ["Name", "Name (Service)"]
    # queryRefs (the DAX SELECT aliases) are never rewritten by the native-ref de-dup
    assert [p["queryRef"] for p in state["Category"]["projections"]] == ["Program.Name", "Service.Name"]


def test_dedupe_native_query_refs_is_noop_when_all_unique():
    state = {"Category": {"projections": [
        _col_proj("Superstore", "Category", "Superstore.Category", "Category"),
        _col_proj("Superstore", "Region", "Superstore.Region", "Region"),
    ]}}
    _dedupe_native_query_refs(state)
    assert [p["nativeQueryRef"] for p in state["Category"]["projections"]] == ["Category", "Region"]


def test_dedupe_native_query_refs_spans_roles_and_counters():
    # A collision across DIFFERENT roles is caught; a third clash on the same entity falls back to a
    # numeric counter so every native name in the visual is unique.
    state = {
        "Category": {"projections": [_col_proj("Program", "Name", "Program.Name", "Name")]},
        "Series": {"projections": [_col_proj("Service", "Name", "Service.Name", "Name")]},
        "Details": {"projections": [_col_proj("Service", "Name", "Service.Name 3", "Name")]},
    }
    _dedupe_native_query_refs(state)
    got = [state["Category"]["projections"][0]["nativeQueryRef"],
           state["Series"]["projections"][0]["nativeQueryRef"],
           state["Details"]["projections"][0]["nativeQueryRef"]]
    assert got == ["Name", "Name (Service)", "Name (Service) 2"]
    assert len(set(got)) == 3


def test_dedupe_native_query_refs_counter_when_entity_unreadable():
    # A projection whose field carries no readable Entity (e.g. a literal) still gets uniquified via
    # a bare counter rather than being left to collide.
    state = {"Category": {"projections": [
        {"field": {"Literal": {"Value": "1L"}}, "queryRef": "a", "nativeQueryRef": "Name"},
        {"field": {"Literal": {"Value": "2L"}}, "queryRef": "b", "nativeQueryRef": "Name"},
    ]}}
    _dedupe_native_query_refs(state)
    assert [p["nativeQueryRef"] for p in state["Category"]["projections"]] == ["Name", "Name 2"]


def test_expr_entity_reads_every_projection_shape():
    assert _expr_entity({"Column": {"Expression": {"SourceRef": {"Entity": "T"}}, "Property": "c"}}) == "T"
    assert _expr_entity({"Measure": {"Expression": {"SourceRef": {"Entity": "M"}}, "Property": "m"}}) == "M"
    assert _expr_entity({"Aggregation": {"Expression": {"Column": {
        "Expression": {"SourceRef": {"Entity": "A"}}, "Property": "c"}}, "Function": 0}}) == "A"
    assert _expr_entity({"HierarchyLevel": {"Expression": {"Hierarchy": {
        "Expression": {"SourceRef": {"Entity": "H"}}, "Hierarchy": "h"}}, "Level": "Year"}}) == "H"
    assert _expr_entity({"Literal": {"Value": "1L"}}) is None
    assert _expr_entity(None) is None


def test_build_query_state_uniquifies_native_refs_end_to_end():
    # Whole-emitter proof: the de-dup post-pass runs inside _build_query_state, so a real worksheet's
    # emitted queryState never carries a duplicate native name across its projections.
    ws = _worksheet("By Region", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Region:nk]", deps_extra=_INST)
    vj = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0]
    refs = [p["nativeQueryRef"]
            for role in vj["visual"]["query"]["queryState"].values()
            for p in role.get("projections", []) if p.get("nativeQueryRef")]
    assert len(refs) == len(set(refs))


# -- data labels (Tableau "Show Mark Labels" toggle) ---------------------------
# Tableau writes the mark-label show/hide as ``<format attr='mark-labels-show' value='..'/>`` in a
# ``<style-rule element='mark'>`` (at the worksheet ``table/style`` and/or per ``pane``). It maps to
# the PBIR data-plane ``visual.objects.labels`` ``show`` toggle, applied uniformly (no selector).
# WARN-NEVER-WRONG: show=true is emitted whenever the toggle is unambiguously ON; show=false is
# emitted ONLY for pie/donut (whose Power BI default is ON); other types default OFF so an OFF toggle
# is a no-op; a dual-axis worksheet whose panes disagree defers (keeps the default) with a warning;
# a table/matrix/card already displays its values so no label object is produced.
def _label_style(show):
    return ("<style><style-rule element='mark'>"
            "<format attr='mark-labels-show' value='{0}' />"
            "</style-rule></style>".format("true" if show else "false"))


def _labels_objects(visual_json):
    return visual_json["visual"].get("objects", {}).get("labels")


def _dl_fact(records, worksheet):
    rec = next(r for r in records if r["worksheet"] == worksheet)
    return rec.get("data_labels")


def test_data_labels_pane_toggle_parsed_into_ir():
    ws = _worksheet("Cols", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, pane_extra=_label_style(True))
    dl = parse_twb(_workbook(ws))["worksheets"][0]["data_labels"]
    assert dl == {"show": True, "uniform": True, "raw_values": [True]}


def test_data_labels_table_style_toggle_parsed_into_ir():
    # the worksheet-level table/style toggle is read too (not only the per-pane one)
    ws = _worksheet("Cols", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, style=_label_style(True))
    dl = parse_twb(_workbook(ws))["worksheets"][0]["data_labels"]
    assert dl["show"] is True and dl["uniform"] is True


def test_data_labels_show_emits_labels_object_and_fact():
    ws = _worksheet("Cols", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, pane_extra=_label_style(True))
    res = migrate_twb_to_pbir(_workbook(ws))
    vj = list(_visual_parts(res["parts"]).values())[0]
    assert _labels_objects(vj) == [
        {"properties": {"show": {"expr": {"Literal": {"Value": "true"}}}}}]
    fact = _dl_fact(res["candidate_records"], "Cols")
    assert fact["kind"] == "data_labels"
    assert fact["status"] == "emitted" and fact["show"] is True


def test_data_labels_off_on_cartesian_is_noop():
    # Power BI defaults data labels OFF on column/bar/line/area, so an OFF Tableau toggle needs no
    # object -- the record still discloses the (default_off) fact, additively.
    ws = _worksheet("Cols", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, pane_extra=_label_style(False))
    res = migrate_twb_to_pbir(_workbook(ws))
    vj = list(_visual_parts(res["parts"]).values())[0]
    assert _labels_objects(vj) is None
    fact = _dl_fact(res["candidate_records"], "Cols")
    assert fact["status"] == "default_off" and fact["show"] is False


def test_data_labels_off_on_pie_emits_show_false():
    # Pie/donut default labels ON in Power BI, so an OFF Tableau toggle must be emitted as show=false
    # to faithfully hide them.
    ws = _worksheet("Share", "Pie",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, pane_extra=_label_style(False))
    res = migrate_twb_to_pbir(_workbook(ws))
    vj = list(_visual_parts(res["parts"]).values())[0]
    assert vj["visual"]["visualType"] == "pieChart"
    assert _labels_objects(vj) == [
        {"properties": {"show": {"expr": {"Literal": {"Value": "false"}}}}}]
    assert _dl_fact(res["candidate_records"], "Share")["status"] == "emitted"


def test_data_labels_disagreeing_panes_defer_with_warning():
    # table/style says ON, the pane says OFF -> the toggle is ambiguous (a dual-axis per-series
    # difference) -> no global toggle is guessed; the visual keeps its default + a warning discloses.
    ws = _worksheet("Cols", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST, style=_label_style(True),
                    pane_extra=_label_style(False))
    res = migrate_twb_to_pbir(_workbook(ws))
    vj = list(_visual_parts(res["parts"]).values())[0]
    assert _labels_objects(vj) is None
    fact = _dl_fact(res["candidate_records"], "Cols")
    assert fact["status"] == "deferred"
    assert any("data labels deferred" in w["reason"] for w in res["warnings"])


def test_data_labels_absent_emits_nothing():
    # Additivity: a chart with no mark-labels-show toggle carries neither a labels object nor a fact.
    ws = _worksheet("Cols", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    res = migrate_twb_to_pbir(_workbook(ws))
    assert parse_twb(_workbook(ws))["worksheets"][0]["data_labels"] is None
    vj = list(_visual_parts(res["parts"]).values())[0]
    assert _labels_objects(vj) is None
    assert _dl_fact(res["candidate_records"], "Cols") is None


def test_data_labels_on_card_not_applicable():
    # A card already displays its value, so the data-label TOGGLE does not apply to a card: it emits no
    # data-labels fact and no label-toggle ``show`` (the label types exclude card/table/matrix/map).
    # (A card DOES carry a ``labels`` object, but only to pin display units to None -- a separate R5
    # fidelity concern -- never a ``show`` toggle.)
    ws = _worksheet("KPI", "Text",
                    rows="[federated.abc].[sum:Sales:qk]", cols="",
                    deps_extra=_INST, pane_extra=_label_style(True))
    res = migrate_twb_to_pbir(_workbook(ws))
    vj = list(_visual_parts(res["parts"]).values())[0]
    for entry in (_labels_objects(vj) or []):
        assert "show" not in entry.get("properties", {})
    assert _dl_fact(res["candidate_records"], "KPI") is None


# -- legend (Tableau dashboard colour-legend zone) -----------------------------
# Tableau writes a SHOWN colour-Series legend as a dashboard ``<zone type='color' name='<ws>'>``;
# its geometry vs the worksheet's own zone reproduces the legend side, and a worksheet that carries a
# categorical colour Series but has NO colour zone means the author hid the legend. Maps to the PBIR
# data-plane ``visual.objects.legend`` ``show`` / ``position`` (applied uniformly, no selector).
# WARN-NEVER-WRONG: a ``position`` is emitted only when the zone sits clearly on one side; an
# overlapping zone keeps Power BI's default position; ``show:false`` only when a real colour Series
# has no zone; the standalone (non-dashboard) emit path is untouched (PBI's default legend matches
# Tableau's default).
def _legend_series_ws(name="Sales by Region"):
    enc = "<encodings><color column='[federated.abc].[none:Region:nk]' /></encodings>"
    return _worksheet(name, "Bar",
                      rows="[federated.abc].[sum:Sales:qk]",
                      cols="[federated.abc].[none:Category:nk]",
                      deps_extra=_INST, encodings=enc)


def _color_zone(ws_name, x, y, w, h):
    return ("<zone type='color' name='{0}' param='[federated.abc].[none:Region:nk]' "
            "x='{1}' y='{2}' w='{3}' h='{4}' id='9' />".format(ws_name, x, y, w, h))


def _legend_dash(ws_name, color_zone="", ws_geom=(0, 0, 80000, 100000)):
    wx, wy, ww, wh = ws_geom
    inner = ("<zone h='100000' w='100000' x='0' y='0'>"
             "<zone h='{0}' w='{1}' x='{2}' y='{3}' name='{4}' id='2' />".format(wh, ww, wx, wy, ws_name)
             + color_zone + "</zone>")
    return "<dashboard name='D'><zones>" + inner + "</zones></dashboard>"


def _legend_objects_of(visual_json):
    return visual_json["visual"].get("objects", {}).get("legend")


def _dash_main_visual(parts):
    mains = [v for v in _visual_parts(parts).values()
             if v["visual"]["visualType"] != "slicer"]
    assert len(mains) == 1
    return mains[0]


def _lg_fact(records, worksheet):
    rec = next(r for r in records if r["worksheet"] == worksheet)
    return rec.get("legend")


def test_legend_color_zone_parsed_into_dashboard_ir():
    cz = _color_zone("Sales by Region", 85000, 0, 15000, 100000)
    ir = parse_twb(_workbook(_legend_series_ws(), _legend_dash("Sales by Region", cz)))
    lz = ir["dashboards"][0]["legend_zones"]
    assert len(lz) == 1
    assert lz[0]["worksheet"] == "Sales by Region"
    assert (lz[0]["x"], lz[0]["w"]) == (85000.0, 15000.0)


def test_legend_right_zone_emits_position_right():
    cz = _color_zone("Sales by Region", 85000, 0, 15000, 100000)
    res = migrate_twb_to_pbir(_workbook(_legend_series_ws(), _legend_dash("Sales by Region", cz)))
    vj = _dash_main_visual(res["parts"])
    assert _legend_objects_of(vj) == [{"properties": {
        "show": {"expr": {"Literal": {"Value": "true"}}},
        "position": {"expr": {"Literal": {"Value": "'Right'"}}}}}]
    fact = _lg_fact(res["candidate_records"], "Sales by Region")
    assert fact == {"kind": "legend", "status": "emitted", "position": "Right"}


def test_legend_bottom_zone_emits_position_bottom():
    cz = _color_zone("Sales by Region", 0, 85000, 100000, 15000)
    res = migrate_twb_to_pbir(_workbook(
        _legend_series_ws(), _legend_dash("Sales by Region", cz, ws_geom=(0, 0, 100000, 80000))))
    vj = _dash_main_visual(res["parts"])
    pos = _legend_objects_of(vj)[0]["properties"]["position"]["expr"]["Literal"]["Value"]
    assert pos == "'Bottom'"
    assert _lg_fact(res["candidate_records"], "Sales by Region")["position"] == "Bottom"


def test_legend_overlapping_zone_defers_position():
    # A colour zone that overlaps the chart (no clear side) keeps Power BI's default legend position:
    # no position is guessed, but the (position_deferred) fact still discloses the legend.
    cz = _color_zone("Sales by Region", 20000, 40000, 20000, 15000)
    res = migrate_twb_to_pbir(_workbook(
        _legend_series_ws(), _legend_dash("Sales by Region", cz, ws_geom=(0, 0, 100000, 100000))))
    vj = _dash_main_visual(res["parts"])
    assert _legend_objects_of(vj) is None
    assert _lg_fact(res["candidate_records"], "Sales by Region")["status"] == "position_deferred"


def test_legend_absent_zone_hides_legend():
    # A worksheet with a categorical colour Series but NO colour zone on the dashboard = the author
    # hid the legend -> emit show=false to faithfully suppress Power BI's default legend.
    res = migrate_twb_to_pbir(_workbook(_legend_series_ws(), _legend_dash("Sales by Region")))
    vj = _dash_main_visual(res["parts"])
    assert _legend_objects_of(vj) == [
        {"properties": {"show": {"expr": {"Literal": {"Value": "false"}}}}}]
    assert _lg_fact(res["candidate_records"], "Sales by Region")["status"] == "hidden"


def test_legend_no_color_series_emits_nothing():
    # Additivity: a chart with no colour Series has no legend in either tool -> no legend object and
    # no fact, even on a dashboard.
    ws = _worksheet("Plain", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]", deps_extra=_INST)
    res = migrate_twb_to_pbir(_workbook(ws, _legend_dash("Plain")))
    vj = _dash_main_visual(res["parts"])
    assert _legend_objects_of(vj) is None
    assert _lg_fact(res["candidate_records"], "Plain") is None


def test_legend_matrix_type_ignored():
    # A highlight-table matrix has no cartesian legend object; even with a categorical colour Series
    # and a colour zone, no legend object/fact is produced (the legend types exclude matrix/table).
    enc = ("<encodings><color column='[federated.abc].[none:Region:nk]' />"
           "<text column='[federated.abc].[sum:Sales:qk]' /></encodings>")
    ws = _heat_ws("Grid", color_field="none:Region:nk", encodings=enc, style="")
    cz = _color_zone("Grid", 85000, 0, 15000, 100000)
    res = migrate_twb_to_pbir(_workbook(ws, _legend_dash("Grid", cz)))
    vj = _dash_main_visual(res["parts"])
    assert vj["visual"]["visualType"] == "pivotTable"
    assert _legend_objects_of(vj) is None
    assert _lg_fact(res["candidate_records"], "Grid") is None


def test_legend_standalone_worksheet_unaffected():
    # The legend signal is dashboard-scoped; a standalone worksheet page (no dashboard) is byte-
    # unchanged -- Power BI's default legend already matches Tableau's default for a colour Series.
    res = migrate_twb_to_pbir(_workbook(_legend_series_ws()))
    vj = _dash_main_visual(res["parts"])
    assert _legend_objects_of(vj) is None
    assert _lg_fact(res["candidate_records"], "Sales by Region") is None


# -- title font styling (Tier-2) ----------------------------------------------
# A worksheet title's per-run font attributes -> the visual container title's font. Only the two
# unambiguous, schema-grounded properties are emitted (fontSize as a "Nd" literal, fontColor as a
# solid single-quoted hex literal), and ONLY when every text-bearing run agrees (Power BI applies
# one font to the whole title). Disagreeing / partial runs, plus bold / family / alignment, are
# deferred (recorded on the additive ``title_style`` fact, never emitted) -- warn-never-wrong.
def _titled_ws(title):
    return _workbook(_worksheet("Sales by Category", "Bar",
                                rows="[federated.abc].[sum:Sales:qk]",
                                cols="[federated.abc].[none:Category:nk]",
                                deps_extra=_INST, title=title))


def _title_props(res):
    return _only_visual(res)["visual"]["visualContainerObjects"]["title"][0]["properties"]


def _title_fact(res, ws_name):
    for rec in res["candidate_records"]:
        if rec["worksheet"] == ws_name:
            return rec.get("title_style")
    return None


def test_title_style_uniform_fontsize_emits_literal():
    res = migrate_twb_to_pbir(_titled_ws("<run fontsize='15'>Quarterly Sales</run>"))
    assert res["ir"]["worksheets"][0]["title_style"] == {"font_size": "15D"}
    props = _title_props(res)
    assert props["fontSize"]["expr"]["Literal"]["Value"] == "15D"
    assert "fontColor" not in props
    assert _title_fact(res, "Sales by Category") == {"font_size": "15D"}
    assert res["warnings"] == []


def test_title_style_uniform_fontcolor_emits_solid_literal():
    res = migrate_twb_to_pbir(_titled_ws("<run fontcolor='#d3872a'>Quarterly Sales</run>"))
    assert res["ir"]["worksheets"][0]["title_style"] == {"font_color": "#d3872a"}
    props = _title_props(res)
    color = props["fontColor"]["solid"]["color"]["expr"]["Literal"]["Value"]
    assert color == "'#d3872a'"
    assert "fontSize" not in props


def test_title_style_size_and_color_both_emit():
    res = migrate_twb_to_pbir(
        _titled_ws("<run fontcolor='#1f77b4' fontsize='18'>Quarterly Sales</run>"))
    props = _title_props(res)
    assert props["fontSize"]["expr"]["Literal"]["Value"] == "18D"
    assert props["fontColor"]["solid"]["color"]["expr"]["Literal"]["Value"] == "'#1f77b4'"


def test_title_style_multi_run_agree_emits_once():
    res = migrate_twb_to_pbir(
        _titled_ws("<run fontsize='13'>Sales </run><run fontsize='13'>by Region</run>"))
    assert _title_props(res)["fontSize"]["expr"]["Literal"]["Value"] == "13D"


def test_title_style_disagreeing_runs_defer_property():
    # runs disagree on size -> defer fontSize (no font emitted), keep the structural title text.
    res = migrate_twb_to_pbir(
        _titled_ws("<run fontsize='15'>Big</run><run fontsize='9'>small</run>"))
    props = _title_props(res)
    assert "fontSize" not in props
    assert props["text"]["expr"]["Literal"]["Value"] == "'Bigsmall'"
    assert res["ir"]["worksheets"][0]["title_style"] == {"deferred": ["fontsize"]}
    assert _title_fact(res, "Sales by Category") == {"deferred": ["fontsize"]}


def test_title_style_uniform_bold_emits_weight():
    # every text run is bold -> the container title carries bold=true.
    res = migrate_twb_to_pbir(_titled_ws("<run bold='true' fontsize='14'>Sales</run>"))
    props = _title_props(res)
    assert props["bold"]["expr"]["Literal"]["Value"] == "true"
    assert props["fontSize"]["expr"]["Literal"]["Value"] == "14D"
    assert res["ir"]["worksheets"][0]["title_style"]["bold"] is True


def test_title_style_mixed_bold_is_deferred():
    # one run bold, one not -> mixed weight defers (Power BI applies one font to the whole title).
    res = migrate_twb_to_pbir(_titled_ws("<run bold='true'>Big</run><run>plain</run>"))
    assert "bold" not in _title_props(res)
    assert res["ir"]["worksheets"][0]["title_style"] == {"deferred": ["bold"]}


def test_title_style_real_font_family_emits():
    # a real (non-Tableau-internal) uniform font family -> fontFamily literal.
    res = migrate_twb_to_pbir(_titled_ws("<run fontname='Georgia' fontsize='12'>Sales</run>"))
    props = _title_props(res)
    assert props["fontFamily"]["expr"]["Literal"]["Value"] == "'Georgia'"
    assert res["ir"]["worksheets"][0]["title_style"]["font_family"] == "Georgia"


def test_title_style_internal_font_and_alignment_deferred_bold_emitted():
    # Tableau-internal family ('Tableau Bold') + alignment defer; an explicit uniform bold emits.
    res = migrate_twb_to_pbir(_titled_ws(
        "<run bold='true' fontname='Tableau Bold' fontalignment='1' fontsize='14'>Sales</run>"))
    props = _title_props(res)
    assert props["fontSize"]["expr"]["Literal"]["Value"] == "14D"
    assert props["bold"]["expr"]["Literal"]["Value"] == "true"
    assert "fontFamily" not in props  # Tableau-internal font has no Power BI equivalent
    assert set(res["ir"]["worksheets"][0]["title_style"]["deferred"]) == {"fontname", "fontalignment"}


def test_title_style_non_hex_color_is_deferred():
    res = migrate_twb_to_pbir(_titled_ws("<run fontcolor='#11223344'>Sales</run>"))
    assert "fontColor" not in _title_props(res)
    assert res["ir"]["worksheets"][0]["title_style"] == {"deferred": ["fontcolor"]}


# -- nested formula table-calc chain -> nested Visual Calculations (Feature A) --
# The Acme use case: a displayed calc ``Rank = RANK([composit])`` over a composite
# ``composit = RUNNING_SUM(SUM([Sales]))*.15 + RUNNING_SUM(SUM([Quantity]))*15`` is a calc that
# references another calc (a nested chain). It rebuilds as nested Power BI Visual Calculations --
# hidden base measures + a hidden inner ``composit Calc`` VC + the shown outer ``Rank`` VC -- rather
# than dropping the composite and emitting a bare ``Rank`` measure. The path is additive and
# fail-closed: a blend / secondary-source base or an out-of-subset function routes to review and
# leaves the base visual untouched.
from workbook_table_calcs import TableCalcUsage as _TCU  # noqa: E402

_CID_COMPOSIT = "Calculation_composit"
_CID_RANK = "Calculation_rank"


def _agg_value(caption, prop, agg="Sum", entity="Orders", nref=None):
    return {"kind": "value", "binding": "aggregation", "aggregation": agg,
            "entity": entity, "property": prop, "caption": caption}


def _nested_chain_usage(composit_formula):
    return _TCU(
        worksheet="Sheet3", instance="[rank_inst]", column=_CID_RANK, caption="Rank",
        kind="field", formula="RANK([{0}])".format(_CID_COMPOSIT),
        scope_formulas={_CID_COMPOSIT: composit_formula,
                        _CID_RANK: "RANK([{0}])".format(_CID_COMPOSIT)},
        scope_captions={_CID_COMPOSIT: "composit Calc", _CID_RANK: "Rank"})


def _nested_chain_ws_state(composit_formula):
    ws = {"name": "Sheet3", "visual_type": "table",
          "rows": [{"kind": "category", "binding": "column", "aggregation": None,
                    "entity": "Orders", "property": "Order_ID", "caption": "Order ID"}],
          "cols": [],
          "encodings": {"detail": [_agg_value("Sales", "Sales"),
                                   _agg_value("Quantity", "Quantity")]}}
    # The shown value pill is the displayed calc, already projected as a plain measure named "Rank".
    # Sales is ALSO already projected (exercises reuse -> hide); Quantity is NOT (exercises the
    # synthesize-a-hidden-base path).
    state = {"Values": {"projections": [
        {"field": {"Aggregation": {"Expression": {"Column": {
            "Expression": {"SourceRef": {"Entity": "Orders"}}, "Property": "Sales"}},
            "Function": 0}}, "queryRef": "Sum(Orders.Sales)", "nativeQueryRef": "Sum of Sales"},
        {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}},
                               "Property": "Rank"}}, "queryRef": "_Measures.Rank",
         "nativeQueryRef": "Rank"}]},
        "Rows": {"projections": [{"field": {"Column": {
            "Expression": {"SourceRef": {"Entity": "Orders"}}, "Property": "Order_ID"}},
            "queryRef": "Orders.Order_ID", "nativeQueryRef": "Order ID"}]}}
    return ws, state


def test_nested_formula_chain_rebuilds_as_nested_visual_calculations():
    composit = "RUNNING_SUM(SUM([Sales])) * .15 + RUNNING_SUM(SUM([Quantity])) *15"
    ws, state = _nested_chain_ws_state(composit)
    chain_index = _view_only_field_chain_index([_nested_chain_usage(composit)])
    assert "Sheet3" in chain_index   # the chain is recognised as nested

    warnings = []
    handled, fact = _apply_formula_table_calc_chain(
        ws, state, chain_index, "Orders", {}, warnings)
    assert handled is True
    assert warnings == []

    projs = state["Values"]["projections"]
    by_nref = {p["nativeQueryRef"]: p for p in projs}
    # The plain "Rank" measure projection is gone (the outer VC replaces it as the shown value).
    assert not any(p.get("field", {}).get("Measure", {}).get("Property") == "Rank"
                   for p in projs if "Measure" in p.get("field", {}))
    # Both base aggregates are now hidden projections the inner VC references.
    assert by_nref["Sum of Sales"].get("hidden") is True
    assert by_nref["Sum of Quantity"].get("hidden") is True
    # Hidden inner composite VC with the exact translated DAX (weights OUTSIDE the running function).
    inner = by_nref["composit Calc"]
    assert inner.get("hidden") is True
    assert inner["field"]["NativeVisualCalculation"]["Expression"] == (
        "RUNNINGSUM([Sum of Sales], ROWS) * 0.15 + RUNNINGSUM([Sum of Quantity], ROWS) * 15")
    # Shown outer Rank VC referencing the inner calc by its human name.
    outer = by_nref["Rank"]
    assert not outer.get("hidden")
    assert outer["field"]["NativeVisualCalculation"]["Expression"] == (
        "RANK(SKIP, ORDERBY([composit Calc], DESC))")
    # The shown VC is projected last (inner -> outer order).
    assert projs[-1] is outer
    assert fact["status"] == "emitted" and fact["family"] == "FORMULA_TABLE_CALC"
    assert fact["entry"] == "Rank"
    assert sorted(fact["base_measures"]) == ["Sum of Quantity", "Sum of Sales"]


def test_nested_formula_chain_blend_secondary_base_routes_to_review():
    # A running sum over a blended SECONDARY source ([copy].[Sales]) cannot resolve a base measure
    # from this visual's fields (that is Feature B / a model relationship) -> fail closed, base visual
    # untouched, a review disclosure raised.
    composit = ("RUNNING_SUM(SUM([Sample - Superstore (copy)].[Sales])) * .15 "
                "+ RUNNING_SUM(SUM([Quantity])) *15")
    ws, state = _nested_chain_ws_state(composit)
    before = json.dumps(state, sort_keys=True)
    chain_index = _view_only_field_chain_index([_nested_chain_usage(composit)])
    warnings = []
    handled, fact = _apply_formula_table_calc_chain(
        ws, state, chain_index, "Orders", {}, warnings)
    assert handled is False
    assert fact["status"] == "review"
    assert json.dumps(state, sort_keys=True) == before   # base visual is byte-identical
    assert any("routed to review" in w["reason"] for w in warnings)


def test_single_level_formula_table_calc_now_takes_the_visual_calc_path():
    # A single-level formula table calc (references no other calc) is admitted alongside the nested
    # chains. The model tier works from the .tds and stubbed it to an inert BLANK(), so the chart
    # rendered EMPTY; a Visual Calculation's axis reproduces the worksheet's addressing structurally.
    usage = _TCU(
        worksheet="Sheet1", instance="[i]", column="Calculation_x", caption="Run Sales",
        kind="field", formula="RUNNING_SUM(SUM([Sales]))",
        scope_formulas={"Calculation_x": "RUNNING_SUM(SUM([Sales]))"},
        scope_captions={"Calculation_x": "Run Sales"})
    assert list(_view_only_field_chain_index([usage])) == ["Sheet1"]


def test_plain_field_calc_without_a_table_calc_head_is_not_admitted():
    # The widening is scoped to TABLE calcs; an ordinary calculated field is untouched.
    usage = _TCU(
        worksheet="Sheet1", instance="[i]", column="Calculation_y", caption="Ratio",
        kind="field", formula="SUM([Profit]) / SUM([Sales])",
        scope_formulas={"Calculation_y": "SUM([Profit]) / SUM([Sales])"},
        scope_captions={"Calculation_y": "Ratio"})
    assert _view_only_field_chain_index([usage]) == {}


def test_quick_table_calc_usage_is_never_a_nested_chain():
    usage = _TCU(worksheet="S", instance="[i]", column="[Profit]", caption="Profit",
                 kind="quick", calc_type="RunningSum")
    assert _view_only_field_chain_index([usage]) == {}


# -- single-level formula table calcs on the visual-calc path (control-chart shape) ----------------
# Corpus 0074: a control chart whose Upper and Lower bands are BOTH formula table calcs over the
# same plotted line, each scaled by a what-if parameter. Before this path they were inert BLANK()
# model stubs -- the report validated clean and the bands rendered EMPTY.
_CID_UPPER, _CID_LOWER = "Calculation_upper", "Calculation_lower"
_BAND_SCOPE = {
    _CID_UPPER: "WINDOW_AVG(SUM([Sales])) + ( WINDOW_STDEV(SUM([Sales])) * [Parameters].[P4] )",
    _CID_LOWER: "WINDOW_AVG(SUM([Sales])) - ( WINDOW_STDEV(SUM([Sales])) * [Parameters].[P4] )",
}
_BAND_CAPS = {_CID_UPPER: "Upper", _CID_LOWER: "Lower"}


def _band_usage(cid):
    return _TCU(worksheet="Bands", instance="[i_%s]" % cid, column=cid, caption=_BAND_CAPS[cid],
                kind="field", formula=_BAND_SCOPE[cid],
                scope_formulas=dict(_BAND_SCOPE), scope_captions=dict(_BAND_CAPS))


def _band_ws_state():
    ws = {"name": "Bands", "visual_type": "table",
          "rows": [_agg_value("Sales", "Sales")],
          "cols": [{"kind": "category", "binding": "column", "aggregation": None,
                    "entity": "Orders", "property": "Month", "caption": "Month"}],
          "encodings": {}}
    state = {"Values": {"projections": [
        {"field": {"Aggregation": {"Expression": {"Column": {
            "Expression": {"SourceRef": {"Entity": "Orders"}}, "Property": "Sales"}},
            "Function": 0}}, "queryRef": "Sum(Orders.Sales)", "nativeQueryRef": "Sum of Sales"},
        {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}},
                               "Property": "Upper"}}, "queryRef": "_Measures.Upper",
         "nativeQueryRef": "Upper"},
        {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}},
                               "Property": "Lower"}}, "queryRef": "_Measures.Lower",
         "nativeQueryRef": "Lower"}]}}
    return ws, state


_BAND_PARAMS = {"p4": {"table": "Std Devs", "measure": "Std Devs Value"}}


def test_two_single_level_band_calcs_both_rebuild_as_visual_calculations():
    ws, state = _band_ws_state()
    chain_index = _view_only_field_chain_index([_band_usage(_CID_UPPER), _band_usage(_CID_LOWER)])
    assert len(chain_index["Bands"]) == 2       # BOTH usages are admitted, not just the first

    warnings = []
    handled, fact = _apply_formula_table_calc_chain(
        ws, state, chain_index, "Orders", {}, warnings, _BAND_PARAMS)
    assert handled is True

    projs = state["Values"]["projections"]
    by_nref = {p["nativeQueryRef"]: p for p in projs}
    # Both bands are now Visual Calculations, and neither plain BLANK() measure is projected.
    for name, op in (("Upper", "+"), ("Lower", "-")):
        vc = by_nref[name]["field"]["NativeVisualCalculation"]
        assert vc["Expression"] == (
            "AVERAGEX(WINDOW(1, ABS, -1, ABS, ROWS), [Sum of Sales]) {0} "
            "(STDEVX.S(WINDOW(1, ABS, -1, ABS, ROWS), [Sum of Sales]) * [Std Devs Value])".format(op))
        assert not by_nref[name].get("hidden")
    assert not any("Measure" in p.get("field", {}) and
                   p["field"]["Measure"]["Property"] in ("Upper", "Lower") for p in projs)
    # The plotted line stays VISIBLE -- it is an axis series, not a feeder for the bands.
    assert not by_nref["Sum of Sales"].get("hidden")
    # The what-if parameter rides along as a HIDDEN projection so the Visual Calculation can read it.
    assert by_nref["Std Devs Value"]["hidden"] is True
    assert by_nref["Std Devs Value"]["field"]["Measure"] == {
        "Expression": {"SourceRef": {"Entity": "Std Devs"}}, "Property": "Std Devs Value"}
    # queryRefs stay unique across the two independently-rebuilt usages.
    qrefs = [p["queryRef"] for p in projs]
    assert len(qrefs) == len(set(qrefs))
    assert fact["status"] == "emitted"
    assert sorted(fact["entries"]) == ["Lower", "Upper"]


def test_band_calc_without_a_resolvable_parameter_routes_to_review():
    # No what-if table for the parameter -> no object in the model holds that value -> fail closed,
    # base visual byte-identical.
    ws, state = _band_ws_state()
    before = json.dumps(state, sort_keys=True)
    chain_index = _view_only_field_chain_index([_band_usage(_CID_UPPER)])
    warnings = []
    handled, fact = _apply_formula_table_calc_chain(
        ws, state, chain_index, "Orders", {}, warnings, {})
    assert handled is False
    assert fact["status"] == "review"
    assert json.dumps(state, sort_keys=True) == before


def test_non_table_calc_dependency_binds_to_its_projected_measure():
    # ``WINDOW_MAX([Count of Engagements]) * 1.2`` over a dependency that is NOT a table calc
    # (``COUNTD(IF ... END)``): the dependency must bind to the measure the visual already projects
    # rather than recurse as a nested Visual Calculation, which would fail the whole chain.
    cid_band, cid_dep = "Calculation_band", "Calculation_dep"
    scope = {cid_band: "WINDOW_MAX([%s]) * 1.2" % cid_dep,
             cid_dep: 'COUNTD(IF [Status] = "Open" THEN [Case ID] END)'}
    caps = {cid_band: "Band", cid_dep: "Count of Engagements"}
    usage = _TCU(worksheet="W", instance="[i]", column=cid_band, caption="Band", kind="field",
                 formula=scope[cid_band], scope_formulas=scope, scope_captions=caps)
    ws = {"name": "W", "visual_type": "table", "rows": [], "cols": [], "encodings": {}}
    state = {"Values": {"projections": [
        {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}},
                               "Property": "Count of Engagements"}},
         "queryRef": "_Measures.Count of Engagements",
         "nativeQueryRef": "Count of Engagements"},
        {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}},
                               "Property": "Band"}}, "queryRef": "_Measures.Band",
         "nativeQueryRef": "Band"}]}}
    warnings = []
    handled, fact = _apply_formula_table_calc_chain(
        ws, state, _view_only_field_chain_index([usage]), "Orders", {}, warnings)
    assert handled is True
    by_nref = {p["nativeQueryRef"]: p for p in state["Values"]["projections"]}
    assert by_nref["Band"]["field"]["NativeVisualCalculation"]["Expression"] == (
        "MAXX(WINDOW(1, ABS, -1, ABS, ROWS), [Count of Engagements]) * 1.2")
    # The dependency is NOT rebuilt as a nested Visual Calculation.
    assert "NativeVisualCalculation" not in by_nref["Count of Engagements"]["field"]
    assert fact["base_measures"] == ["Count of Engagements"]



def test_title_without_styling_emits_no_font_and_no_fact():
    res = migrate_twb_to_pbir(_titled_ws("<run>Plain Title</run>"))
    props = _title_props(res)
    assert set(props) == {"show", "text"}
    assert res["ir"]["worksheets"][0]["title_style"] is None
    assert _title_fact(res, "Sales by Category") is None


def test_title_style_dynamic_title_has_no_style():
    # a dynamic title is deferred entirely (no static text) -> no title_style computed.
    ws = _worksheet("Dyn", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST,
                    title="<run fontsize='15'>Sales for </run><run>&lt;Region&gt;</run>")
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["title"] is None
    assert ir["worksheets"][0]["title_style"] is None


def test_title_style_standalone_path_emits_font():
    # the standalone (non-dashboard) worksheet page carries the same title font styling.
    res = migrate_twb_to_pbir(_titled_ws("<run fontsize='20'>Big Title</run>"))
    vj = _only_visual(res)
    props = vj["visual"]["visualContainerObjects"]["title"][0]["properties"]
    assert props["fontSize"]["expr"]["Literal"]["Value"] == "20D"


# -- cross-layer measure binding (model<->viz contract consumer) ---------------
# The datasource-migration (model) build hands back a token-keyed calc->measure manifest; the
# dashboard (viz) build rebinds the matching workbook-local / quick-table-calc pills to those real
# ``_Measures`` measures. Binding is DETERMINISTIC (token-keyed) and only for translated /
# assisted-approved measures (warn-never-wrong). Default (no binding) -> byte-unchanged.
def _pcdf_heat_workbook():
    # The Acme pilot heat grid: a percent-difference quick-table-calc (``pcdf:``) drives the cell
    # colour; the displayed value is SUM(Sales). Without a measure binding this DEFERS (no model
    # measure for the table calc); with one it lights up.
    calc_col = ("<column caption='Percent Difference' datatype='real' name='[Calculation_1]' "
                "role='measure' type='quantitative'>"
                "<calculation class='tableau' formula='[Sales]' /></column>")
    calc_inst = ("<column-instance column='[Calculation_1]' derivation='User' "
                 "name='[pcdf:Calculation_1:qk]' pivot='key' type='quantitative' />")
    style = _mark_color_style("[federated.abc].[pcdf:Calculation_1:qk]", "ordered-diverging",
                              ["#f28e2b", "#d9d9d9", "#e6e6e6"], center="0.0",
                              enc_type="custom-interpolated")
    enc = ("<encodings><color column='[federated.abc].[pcdf:Calculation_1:qk]' />"
           "<text column='[federated.abc].[sum:Sales:qk]' /></encodings>")
    return _workbook(_heat_ws("Heat", color_field="pcdf:Calculation_1:qk", encodings=enc,
                              style=style, deps_extra=_INST + calc_col + calc_inst))


def test_measure_binding_lights_up_heat_grid_via_pcdf_instance_token():
    # The model build translated the pcdf table calc into a named _Measures measure and reports it
    # under the pill INSTANCE token. The colour driver now binds: Sales is the only displayed value,
    # the Percent Difference measure rides the Tooltips, and the backColor FillRule references it.
    mb = {"pcdf:Calculation_1:qk": {"entity": "_Measures",
                                    "measure": "Percent Difference", "status": "translated"}}
    res = migrate_twb_to_pbir(_pcdf_heat_workbook(), measure_binding=mb)
    vj = list(_visual_parts(res["parts"]).values())[0]
    qs = _query_state(vj)
    val_refs = {p["queryRef"] for p in qs["Values"]["projections"]}
    assert val_refs == {"Sum(Orders.Sales_Amount)"}            # displayed value only
    assert "Tooltips" not in qs                                # pivotTable has no Tooltips well
    # the conditional-format fill lights up against the contracted measure
    fr = _fill_rule(_values_objects(vj))
    assert fr["Input"]["Measure"]["Property"] == "Percent Difference"
    fact = _cf_fact(res["candidate_records"], "Heat")
    assert fact["status"] == "emitted"
    assert fact["bound_measure"] == "_Measures.Percent Difference"
    assert fact["target"] == "Sum(Orders.Sales_Amount)"
    # no dangling Calculation_1 / pcdf reference leaks anywhere in the report
    blob = "".join(res["parts"].values())
    assert "Calculation_1" not in blob and "pcdf:" not in blob


def test_measure_binding_keyed_by_bare_calc_id_and_wrapper_form():
    # Join priority allows the bare Calculation_* id (not just the instance token); the wrapper
    # ``{"measures": {...}}`` shape is accepted too (mirrors row_count_binding).
    mb = {"measures": {"Calculation_1": {"model_table": "_Measures",
                                         "measure_name": "Percent Difference",
                                         "status": "assisted-approved"}}}
    res = migrate_twb_to_pbir(_pcdf_heat_workbook(), measure_binding=mb)
    vj = list(_visual_parts(res["parts"]).values())[0]
    # The bound measure drives the fill WITHOUT being projected: a pivotTable has no Tooltips well
    # (see test_color_by_different_measure_targets_displayed_value), and Power BI resolves a
    # FillRule ``Input`` against the model.
    assert "Tooltips" not in _query_state(vj)
    assert _fill_rule(_values_objects(vj))["Input"]["Measure"]["Property"] == "Percent Difference"
    assert _cf_fact(res["candidate_records"], "Heat")["status"] == "emitted"


def test_measure_binding_non_bindable_status_still_defers():
    # A measure the model only SUGGESTED (or stubbed / handed off) is NOT bound -- warn-never-wrong.
    for status in ("assisted-suggested", "stub", "handoff"):
        mb = {"pcdf:Calculation_1:qk": {"entity": "_Measures",
                                        "measure": "Percent Difference", "status": status}}
        res = migrate_twb_to_pbir(_pcdf_heat_workbook(), measure_binding=mb)
        vj = list(_visual_parts(res["parts"]).values())[0]
        assert _values_backcolor(vj) is None, f"{status} should not emit a fill"
        fact = _cf_fact(res["candidate_records"], "Heat")
        assert fact["status"] == "deferred"
        assert "quick table calc" in fact["reason"]


def test_measure_binding_records_whether_it_bound_the_pill_calc_or_only_its_base():
    # The discriminator that keeps a view-only quick table calc alive through the model-fact rebind.
    # Binding by the pill INSTANCE token means the model translated this pill's own table calc (the
    # transform is embodied in the measure); binding by the bare calc id means it translated only the
    # BASE the calc runs over. Consumers must be able to tell the two apart -- reading a bare
    # ``measure_rebound`` as "the model owns the transform" silently deleted every running total /
    # moving average / percent-of-total from every shipped report.
    def _color_field(mb):
        res = migrate_twb_to_pbir(_pcdf_heat_workbook(), measure_binding=mb)
        ws = next(w for w in res["ir"]["worksheets"] if w["name"] == "Heat")
        return ws["encodings"]["color"]

    by_instance = _color_field({"pcdf:Calculation_1:qk": {
        "entity": "_Measures", "measure": "Percent Difference", "status": "translated"}})
    assert by_instance["measure_rebound"] is True
    assert by_instance["rebound_to_instance"] is True

    by_base = _color_field({"Calculation_1": {
        "entity": "_Measures", "measure": "Percent Difference", "status": "translated"}})
    assert by_base["measure_rebound"] is True
    assert by_base["rebound_to_instance"] is False


def test_measure_binding_default_none_is_byte_unchanged():
    # Additivity: omitting the binding == passing None == passing an empty map -> the prior deferred
    # output, byte-for-byte.
    wb = _pcdf_heat_workbook()
    base = migrate_twb_to_pbir(wb)["parts"]
    assert migrate_twb_to_pbir(wb, measure_binding=None)["parts"] == base
    assert migrate_twb_to_pbir(wb, measure_binding={})["parts"] == base
    assert migrate_twb_to_pbir(wb, measure_binding={"measures": {}})["parts"] == base
    # and a binding for an UNRELATED token leaves this workbook untouched
    other = {"some:Other:qk": {"entity": "_Measures", "measure": "Nope", "status": "translated"}}
    assert migrate_twb_to_pbir(wb, measure_binding=other)["parts"] == base


def _pcdf_pilot_heat_workbook():
    # The Acme pilot's heat-grid colour pill carries the FULL extractor instance token -- INCLUDING
    # the ``usr:`` addressing segment AND the ``:qk`` suffix (pcdf:usr:Calculation_*:qk). The model
    # build stamps ``calc_instance_token`` = the extractor's ``TableCalcUsage.instance`` VERBATIM, so
    # the join must be byte-identical on that token; the bare calc id alone resolves to the BASE value
    # ([count orders]+100), a DIFFERENT measure, so it must NOT be what lights the colour.
    cid = "Calculation_0014172369735704"
    tok = "pcdf:usr:Calculation_0014172369735704:qk"
    calc_col = (f"<column caption='[count orders] + 100' datatype='integer' name='[{cid}]' "
                "role='measure' type='quantitative'>"
                "<calculation class='tableau' formula='[Calculation_0014172369248279] + 100' />"
                "</column>")
    calc_inst = (f"<column-instance column='[{cid}]' derivation='User' "
                 f"name='[{tok}]' pivot='key' type='quantitative' />")
    style = _mark_color_style(f"[federated.abc].[{tok}]", "ordered-diverging",
                              ["#f28e2b", "#d9d9d9", "#e6e6e6"], center="0.0",
                              enc_type="custom-interpolated")
    enc = (f"<encodings><color column='[federated.abc].[{tok}]' />"
           "<text column='[federated.abc].[sum:Sales:qk]' /></encodings>")
    return _workbook(_heat_ws("Heat", color_field=tok, encodings=enc,
                              style=style, deps_extra=_INST + calc_col + calc_inst))


def test_measure_binding_binds_pilot_pcdf_usr_instance_token_verbatim():
    # THE PILOT LINCHPIN regression guard: bind on the extractor's verbatim instance token (with the
    # ``usr:`` segment). The heat grid lights against the contracted measure and the token never leaks.
    tok = "pcdf:usr:Calculation_0014172369735704:qk"
    mb = {tok: {"entity": "_Measures", "measure": "Percent Difference (DoD)", "status": "translated"}}
    res = migrate_twb_to_pbir(_pcdf_pilot_heat_workbook(), measure_binding=mb)
    vj = list(_visual_parts(res["parts"]).values())[0]
    fr = _fill_rule(_values_objects(vj))
    assert fr["Input"]["Measure"]["Property"] == "Percent Difference (DoD)"
    fact = _cf_fact(res["candidate_records"], "Heat")
    assert fact["status"] == "emitted"
    assert fact["bound_measure"] == "_Measures.Percent Difference (DoD)"
    blob = "".join(res["parts"].values())
    assert tok not in blob and "Calculation_0014172369735704" not in blob


def test_measure_binding_same_base_pcdf_and_plain_pills_disambiguate():
    # Pilot integration lock (verified live against the real .twb): on the heat grid two pills share
    # the SAME base calc (Calculation_0014172369735704). The COLOUR pill is the pcdf quick-table-calc
    # instance and the LABEL pill is the plain pill. The token-first join must resolve them to
    # DIFFERENT measures -- the pcdf instance -> the %-difference measure, the plain pill (no pcdf
    # entry) falling through to the bare calc id -> the untransformed base -- so the grid is coloured
    # by the %-diff and the label shows the base, never mis-coloured by the base value.
    cid = "Calculation_0014172369735704"
    pcdf = "pcdf:usr:Calculation_0014172369735704:qk"
    plain = "usr:Calculation_0014172369735704:qk"
    calc_col = (f"<column caption='[count orders] + 100' datatype='integer' name='[{cid}]' "
                "role='measure' type='quantitative'>"
                "<calculation class='tableau' formula='[Calculation_0014172369248279] + 100' />"
                "</column>")
    insts = (f"<column-instance column='[{cid}]' derivation='User' name='[{pcdf}]' "
             "pivot='key' type='quantitative' />"
             f"<column-instance column='[{cid}]' derivation='User' name='[{plain}]' "
             "pivot='key' type='quantitative' />")
    enc = (f"<encodings><color column='[federated.abc].[{pcdf}]' />"
           f"<text column='[federated.abc].[{plain}]' /></encodings>")
    ws = _worksheet("Seg", "Square",
                    rows="[federated.abc].[none:Segment:nk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + calc_col + insts, encodings=enc)
    # the model build's calc_bindings handback: the pcdf instance + the bare base id (NOT the plain
    # instance token), exactly as the model stamps them.
    mb = {"measures": {
        pcdf: {"model_table": "_Measures", "status": "translated",
               "measure_name": "[count orders] + 100 (percent difference from a prior row)"},
        cid: {"model_table": "_Measures", "status": "translated",
              "measure_name": "[count orders] + 100"},
    }}
    enc_ir = parse_twb(_workbook(ws), measure_binding=mb)["worksheets"][0]["encodings"]
    assert enc_ir["color"]["measure_rebound"] is True
    assert enc_ir["color"]["entity"] == "_Measures"
    assert enc_ir["color"]["property"] == "[count orders] + 100 (percent difference from a prior row)"
    # plain pill: its own instance token is absent from the binding, so it resolves on the bare calc
    # id to the BASE measure -- a different measure than the colour, no mis-colour.
    assert enc_ir["label"]["measure_rebound"] is True
    assert enc_ir["label"]["property"] == "[count orders] + 100"


# =============================================================================
# Regression: dashboard filter-card -> Power BI slicer fidelity.
#   (1) a full top filter BAND rebuilds one slicer per card at its authored grid
#       position + show mode, with no five-deep synthetic-stack cap;
#   (2) a row-level DIMENSION calc ("Job Type") is kept as a sliceable column,
#       while measure-role / parameter-comparing calcs stay warned-and-dropped;
#   (3) a discrete exact-date VALUE derivation ("Fiscal Month" shown MDY) binds
#       as an ordinary date column instead of being dropped as unsupported.
# Locks the filter/slicer fidelity fixes; the report schema stays additive.
# =============================================================================

# -- a wide datasource with >= 6 filterable dimensions. The shared _DATASOURCE
#    has only three plain dimensions -- too few to prove a filter band of more
#    than five cards is NOT truncated to five by the old synthetic-stack guard.
_WIDE_DIMS = ["Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot"]


def _wide_datasource():
    recs = "".join(
        f"<metadata-record class='column'><remote-name>{d}</remote-name>"
        f"<local-name>[{d}]</local-name><parent-name>[T]</parent-name>"
        f"<local-type>string</local-type></metadata-record>" for d in _WIDE_DIMS)
    recs += ("<metadata-record class='column'><remote-name>Amount</remote-name>"
             "<local-name>[Amount]</local-name><parent-name>[T]</parent-name>"
             "<local-type>real</local-type></metadata-record>")
    return (
        "<datasources><datasource caption='Wide' inline='true' "
        "name='federated.wide' version='18.1'><connection class='federated'>"
        "<relation name='T' table='[dbo].[T]' type='table' />"
        "<metadata-records>" + recs + "</metadata-records>"
        "</connection></datasource></datasources>")


def _wide_deps():
    cols = "".join(
        f"<column caption='{d}' datatype='string' name='[{d}]' role='dimension' "
        "type='nominal' />" for d in _WIDE_DIMS)
    cols += ("<column caption='Amount' datatype='real' name='[Amount]' role='measure' "
             "type='quantitative' />")
    insts = "".join(
        f"<column-instance column='[{d}]' derivation='None' name='[none:{d}:nk]' "
        "pivot='key' type='nominal' />" for d in _WIDE_DIMS)
    insts += ("<column-instance column='[Amount]' derivation='Sum' name='[sum:Amount:qk]' "
              "pivot='key' type='quantitative' />")
    return cols + insts


def _wide_worksheet(name, dims):
    filters = "".join(
        f"<filter class='categorical' column='[federated.wide].[none:{d}:nk]'>"
        f"<groupfilter function='member' level='[none:{d}:nk]' /></filter>" for d in dims)
    return (
        f"<worksheet name='{name}'><table><view>"
        "<datasources><datasource caption='Wide' name='federated.wide' /></datasources>"
        f"<datasource-dependencies datasource='federated.wide'>{_wide_deps()}"
        "</datasource-dependencies>"
        f"{filters}</view>"
        "<panes><pane><mark class='Bar' /></pane></panes>"
        "<rows>[federated.wide].[sum:Amount:qk]</rows>"
        "<cols>[federated.wide].[none:Alpha:nk]</cols>"
        "</table></worksheet>")


def _wide_workbook(worksheets, dashboards=""):
    return (
        "<?xml version='1.0' encoding='utf-8' ?>\n<workbook>"
        + _wide_datasource()
        + "<worksheets>" + worksheets + "</worksheets>"
        + ("<dashboards>" + dashboards + "</dashboards>" if dashboards else "")
        + "</workbook>")


def _wide_filter_cards(ws_name, dims, mode=None, hidden=False):
    attrs = (f" mode='{mode}'" if mode else "") + (" hidden-by-user='true'" if hidden else "")
    # each card at its own authored x (5000, 20000, ...) -> distinct scaled positions, never the
    # single x == PAGE_WIDTH-220 the synthetic right-rail stack uses.
    return "".join(
        f"<zone name='{ws_name}' param='[federated.wide].[none:{d}:nk]' type-v2='filter' "
        f"h='6000' w='15000' x='{5000 + i * 15000}' y='2000' id='{30 + i}'{attrs} />"
        for i, d in enumerate(dims))


def _wide_dashboard(ws_name, dims, mode=None, hidden=False):
    inner = (
        "<zone h='100000' w='100000' x='0' y='0'>"
        f"<zone h='80000' w='90000' x='5000' y='15000' name='{ws_name}' id='2' />"
        + _wide_filter_cards(ws_name, dims, mode=mode, hidden=hidden)
        + "</zone>")
    return (
        "<dashboard name='Dash'><size maxheight='800' maxwidth='1200' />"
        f"<zones>{inner}</zones></dashboard>")


def _page_slicers(parts):
    return [v for v in _visual_parts(parts).values()
            if v["visual"]["visualType"] == "slicer"]


def _slicer_prop(v):
    return (v["visual"]["query"]["queryState"]["Values"]["projections"][0]
            ["field"]["Column"]["Property"])


def _slicer_show_mode(v):
    return v["visual"]["objects"]["data"][0]["properties"]["mode"]["expr"]["Literal"]["Value"]


def test_dashboard_filter_band_emits_a_slicer_per_card_not_capped_at_five():
    dims = _WIDE_DIMS  # six distinct filter cards
    ws = _wide_worksheet("W", dims)
    parts = emit_pbir(parse_twb(_wide_workbook(ws, _wide_dashboard("W", dims))))
    slicers = _page_slicers(parts)
    assert len(slicers) == len(dims)  # all six -- NOT truncated to five by a page-height guard
    assert sorted(_slicer_prop(s) for s in slicers) == sorted(dims)
    xs = [s["position"]["x"] for s in slicers]
    assert all(x != PAGE_WIDTH - 220 for x in xs)      # not the synthetic right-rail stack (x==1060)
    assert len({round(x, 3) for x in xs}) == len(slicers)  # each card at its own authored position


def test_tableau_filter_show_mode_maps_to_pbi_slicer_mode():
    # dropdown-family -> compact 'Dropdown'; list/radio -> 'Basic' (List); unknown/absent defaults to
    # 'Dropdown' (the overwhelmingly common quick-filter style a top filter band uses).
    assert _tableau_filter_mode_to_pbi("checkdropdown") == "Dropdown"
    assert _tableau_filter_mode_to_pbi("typeindropdown") == "Dropdown"
    assert _tableau_filter_mode_to_pbi("checklist") == "Basic"
    assert _tableau_filter_mode_to_pbi("radiolist") == "Basic"
    assert _tableau_filter_mode_to_pbi(None) == "Dropdown"


def test_dashboard_filter_card_show_mode_lands_on_the_slicer():
    dims = _WIDE_DIMS[:2]
    ws = _wide_worksheet("W", dims)
    dd = emit_pbir(parse_twb(_wide_workbook(ws, _wide_dashboard("W", dims, mode="checkdropdown"))))
    assert _page_slicers(dd) and all(_slicer_show_mode(s) == "'Dropdown'" for s in _page_slicers(dd))
    lst = emit_pbir(parse_twb(_wide_workbook(ws, _wide_dashboard("W", dims, mode="checklist"))))
    assert _page_slicers(lst) and all(_slicer_show_mode(s) == "'Basic'" for s in _page_slicers(lst))


def test_hidden_by_user_filter_band_still_rebuilds_its_slicers():
    # ``hidden-by-user`` is a Tableau show/hide TOGGLE on a collapsible filter container, not a
    # delete; Power BI has no Tier-1 collapse equivalent, so the faithful rebuild surfaces every
    # filter (usable) regardless -- a fully-toggled-hidden band is never silently dropped.
    dims = _WIDE_DIMS
    ws = _wide_worksheet("W", dims)
    parts = emit_pbir(parse_twb(_wide_workbook(ws, _wide_dashboard("W", dims, hidden=True))))
    assert len(_page_slicers(parts)) == len(dims)


def test_non_slicer_visual_carries_no_slicer_mode_object():
    # the slicer show-mode block lives ONLY under a slicer's ``objects.data``; every other visual
    # stays byte-identical (no fabricated mode card), so the fix never regresses a chart.
    ws = _worksheet("Bars", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    mains = [v for v in _visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values()
             if v["visual"]["visualType"] != "slicer"]
    assert mains and all("data" not in v["visual"].get("objects", {}) for v in mains)


def test_worksheet_page_filter_slicer_keeps_the_synthetic_right_rail_stack():
    # a STANDALONE worksheet page has no dashboard card geometry, so the original synthetic
    # right-rail slicer stack (x == PAGE_WIDTH-220, no show-mode object) is kept byte-for-byte --
    # the new dashboard-band path only engages when filter cards are present.
    filt = ("<filter class='categorical' column='[federated.abc].[none:Region:nk]'>"
            "<groupfilter function='member' level='[none:Region:nk]' /></filter>")
    ws = _worksheet("Solo", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST, filters=filt)
    slicers = _page_slicers(emit_pbir(parse_twb(_workbook(ws))))
    assert len(slicers) == 1
    assert slicers[0]["position"]["x"] == PAGE_WIDTH - 220
    assert "data" not in slicers[0]["visual"].get("objects", {})


# -- row-level dimension calc kept as a slicer ("Job Type") --------------------
_JOBTYPE_CALC = (
    "<column caption='Job Type' datatype='string' name='[JobType]' role='dimension' "
    "type='nominal'><calculation class='tableau' "
    "formula='IF [Sales] &gt; 100 THEN &quot;High&quot; ELSE &quot;Low&quot; END' /></column>"
    "<column-instance column='[JobType]' derivation='None' name='[none:JobType:nk]' "
    "pivot='key' type='nominal' />")

_MEASURE_CALC = (
    "<column caption='Big Sales' datatype='real' name='[BigSales]' role='measure' "
    "type='quantitative'><calculation class='tableau' formula='SUM([Sales]) * 2' /></column>"
    "<column-instance column='[BigSales]' derivation='None' name='[none:BigSales:qk]' "
    "pivot='key' type='quantitative' />")


def _calc_filter(inst):
    return (f"<filter class='categorical' column='[federated.abc].[{inst}]'>"
            f"<groupfilter function='member' level='[{inst}]' /></filter>")


def test_row_level_dimension_calc_filter_is_kept_as_a_slicer():
    # "Job Type" is a row-level IF/CASE dimension bucket -> a real sliceable model column, so a
    # dashboard filter card on it must surface as a slicer, not be dropped as an unmappable calc.
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + _JOBTYPE_CALC, filters=_calc_filter("none:JobType:nk"))
    card = ("<zone name='W' param='[federated.abc].[none:JobType:nk]' type-v2='filter' "
            "h='6000' w='20000' x='5000' y='2000' id='30' />")
    inner = ("<zone h='100000' w='100000' x='0' y='0'>"
             "<zone h='80000' w='90000' x='5000' y='15000' name='W' id='2' />" + card + "</zone>")
    dash = ("<dashboard name='D'><size maxheight='800' maxwidth='1200' />"
            "<zones>" + inner + "</zones></dashboard>")
    ir = parse_twb(_workbook(ws, dash))
    kept = [f for f in ir["worksheets"][0]["filters"] if f["caption"] == "Job Type"]
    assert len(kept) == 1 and kept[0]["binding"] == "column"
    assert not any("aggregate/measure filter on 'Job Type'" in w["reason"] for w in ir["warnings"])
    assert "Job Type" in [_slicer_prop(s) for s in _page_slicers(emit_pbir(ir))]


def test_measure_role_calc_filter_is_still_warned_and_dropped():
    # the guard is narrow: a calc that ROLLS UP to a measure has no faithful slicer mapping and
    # stays warned-and-dropped -- only row-level dimension calcs are kept.
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + _MEASURE_CALC, filters=_calc_filter("none:BigSales:qk"))
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["filters"] == []
    assert any("aggregate/measure filter on 'Big Sales'" in w["reason"] for w in ir["warnings"])


def test_parameter_comparing_calc_filter_is_still_warned_and_dropped():
    # a DIMENSION calc that COMPARES against a parameter ([Parameters] in its formula) exposes no
    # column a slicer can bind, so it stays warned-and-dropped despite its dimension role.
    calc = ("<column caption='Over Target' datatype='boolean' name='[OverTgt]' role='dimension' "
            "type='nominal'><calculation class='tableau' "
            "formula='[Sales] &gt; [Parameters].[Parameter 1]' /></column>"
            "<column-instance column='[OverTgt]' derivation='None' name='[none:OverTgt:nk]' "
            "pivot='key' type='nominal' />")
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + calc, filters=_calc_filter("none:OverTgt:nk"))
    ir = parse_twb(_workbook(ws))
    assert ir["worksheets"][0]["filters"] == []
    assert any("aggregate/measure filter on 'Over Target'" in w["reason"] for w in ir["warnings"])


# -- discrete exact-date VALUE derivation binds as a plain date ("Fiscal Month") --
_MDY_INST = ("<column-instance column='[Order Date]' derivation='MDY' "
             "name='[md:Order Date:ok]' pivot='key' type='ordinal' />")


def test_mdy_exact_date_derivation_filter_is_kept_as_a_date_slicer():
    # "Fiscal Month" is an ordinary date column merely SHOWN in Month/Day/Year (MDY) discrete
    # format -- the same underlying date as a plain pill -- so a filter card on it is a faithful
    # date slicer; a display-format choice must never drop the field.
    filt = ("<filter class='categorical' column='[federated.abc].[md:Order Date:ok]'>"
            "<groupfilter function='member' level='[md:Order Date:ok]' /></filter>")
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]",
                    deps_extra=_INST + _MDY_INST, filters=filt)
    card = ("<zone name='W' param='[federated.abc].[md:Order Date:ok]' type-v2='filter' "
            "h='6000' w='20000' x='5000' y='2000' id='30' />")
    inner = ("<zone h='100000' w='100000' x='0' y='0'>"
             "<zone h='80000' w='90000' x='5000' y='15000' name='W' id='2' />" + card + "</zone>")
    dash = ("<dashboard name='D'><size maxheight='800' maxwidth='1200' />"
            "<zones>" + inner + "</zones></dashboard>")
    ir = parse_twb(_workbook(ws, dash))
    kept = ir["worksheets"][0]["filters"]
    assert len(kept) == 1 and kept[0]["caption"] == "Order Date" and kept[0]["binding"] == "column"
    assert not any("unsupported derivation" in w["reason"] for w in ir["warnings"])
    assert len(_page_slicers(emit_pbir(ir))) == 1


def test_mdy_exact_date_derivation_on_axis_binds_as_a_plain_date_column():
    # MDY on a shelf is the exact date VALUE at day grain -> a plain date category axis, bound (not
    # dropped): the visual keeps both the measure and the date pill.
    ws = _worksheet("Trend", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[md:Order Date:ok]", deps_extra=_INST + _MDY_INST)
    ir = parse_twb(_workbook(ws))
    assert not any("unsupported derivation" in w["reason"] for w in ir["warnings"])
    main = [v for v in _visual_parts(emit_pbir(ir)).values()
            if v["visual"]["visualType"] != "slicer"][0]
    refs = [p["queryRef"] for st in _query_state(main).values() for p in st["projections"]]
    assert len(refs) == 2  # the Sales measure AND the MDY date axis are both bound (date not dropped)


def test_exact_date_derivation_set_is_scoped_and_unknown_derivations_still_warn():
    # the exact-date allowance is scoped to the MDY value family; a coarser / unknown derivation is
    # NOT silently accepted -- it stays fail-closed (warn+skip) until verified against a real artifact.
    assert "MDY" in _DATE_EXACT_DERIVATIONS and "MDYHMS" in _DATE_EXACT_DERIVATIONS
    assert "MY" not in _DATE_EXACT_DERIVATIONS and "Xyz" not in _DATE_EXACT_DERIVATIONS
    inst = ("<column-instance column='[Order Date]' derivation='Xyz' "
            "name='[xyz:Order Date:ok]' pivot='key' type='ordinal' />")
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[xyz:Order Date:ok]", deps_extra=_INST + inst)
    ir = parse_twb(_workbook(ws))
    assert any("unsupported derivation" in w["reason"] for w in ir["warnings"])


# == §13 geometry fidelity acceptance ==========================================
# Per-dashboard page size (from <size maxwidth/maxheight>), dropdown-slicer height
# floor, and the shown-state worksheet reflow. All fixtures are the same inline-XML
# helpers the rest of the suite uses; assertions are hand-derived from _scale_zone
# (sx=page_w/ref_w, sy=page_h/ref_h; the outer 100000x100000 zone is the ref frame).

def _page_dims(parts):
    """displayName -> (width, height) for every emitted page.json."""
    out = {}
    for k, v in parts.items():
        if k.endswith("page.json"):
            pj = json.loads(v)
            out[pj["displayName"]] = (pj["width"], pj["height"])
    return out


def _content_visual(parts):
    return [v for v in _visual_parts(parts).values()
            if v["visual"]["visualType"] != "slicer"][0]


def _one_card_dashboard(ws_name, token, card_h, card_y, mode=None):
    """A single-worksheet, single-filter-card dashboard on a 1200x800 canvas.

    The outer 100000x100000 zone is the scaling frame (sx=0.012, sy=0.008), matching
    the MDY single-card idiom already used above. ``card_h``/``card_y`` are Tableau's
    normalized zone units; ``mode`` (absent -> Dropdown) drives the slicer show mode."""
    attr = f" mode='{mode}'" if mode else ""
    card = (f"<zone name='{ws_name}' param='[federated.abc].[{token}]' type-v2='filter' "
            f"h='{card_h}' w='20000' x='5000' y='{card_y}' id='30'{attr} />")
    inner = ("<zone h='100000' w='100000' x='0' y='0'>"
             f"<zone h='80000' w='90000' x='5000' y='15000' name='{ws_name}' id='2' />"
             + card + "</zone>")
    return ("<dashboard name='D'><size maxheight='800' maxwidth='1200' />"
            "<zones>" + inner + "</zones></dashboard>")


def test_dashboard_page_adopts_declared_size_1400x1000():
    # §13.2: the PBIR page is emitted at the dashboard's OWN fixed pixel canvas -- a
    # 1400x1000 Tableau <size> becomes a 1400x1000 page (not the 1280x720 default).
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    dash = ("<dashboard name='Big'><size maxheight='1000' maxwidth='1400' />"
            "<zones><zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='90000' w='90000' x='5000' y='5000' name='W' id='2' /></zone>"
            "</zones></dashboard>")
    parts = emit_pbir(parse_twb(_workbook(ws, dash)))
    assert _page_dims(parts)["Big"] == (1400, 1000)


def test_sizeless_dashboard_page_falls_back_to_1000x800_default():
    # §13.2: a dashboard that declares no <size> (automatic/range canvas) falls back to
    # Tableau's own 1000x800 default (DASH_DEFAULT_W/H), NOT the 1280x720 module default.
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    dash = ("<dashboard name='Auto'><zones>"
            "<zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='90000' w='90000' x='5000' y='5000' name='W' id='2' /></zone>"
            "</zones></dashboard>")
    parts = emit_pbir(parse_twb(_workbook(ws, dash)))
    assert _page_dims(parts)["Auto"] == (1000, 800)


def test_orphan_page_stays_1280x720_after_a_sized_dashboard():
    # §13.2 reset: the per-dashboard override is cleared after the dashboard loop, so a
    # standalone (orphan) worksheet page keeps the 1280x720 default even when a sized
    # dashboard (1400x1000) was emitted just before it -- the override never leaks.
    ws1 = _worksheet("Placed", "Bar", "[federated.abc].[sum:Sales:qk]",
                     "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    ws2 = _worksheet("Orphan", "Bar", "[federated.abc].[sum:Profit:qk]",
                     "[federated.abc].[none:Region:nk]", deps_extra=_INST)
    dash = ("<dashboard name='D'><size maxheight='1000' maxwidth='1400' />"
            "<zones><zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='90000' w='90000' x='5000' y='5000' name='Placed' id='2' /></zone>"
            "</zones></dashboard>")
    dims = _page_dims(emit_pbir(parse_twb(_workbook(ws1 + ws2, dash))))
    assert dims["D"] == (1400, 1000)       # dashboard page adopts <size>
    assert dims["Orphan"] == (1280, 720)   # orphan page keeps the default (no leak)


def test_automatic_dashboard_scales_up_min_aspect_to_screen():
    # §13.2: an "automatic" dashboard (no fixed maxwidth/maxheight -- only minwidth/minheight) renders
    # fit-to-window, usually LARGER than its authored minimum. We keep the authored ASPECT (1000:620,
    # landscape) but scale it UP to cover the 1280x720 screen frame, so it becomes 1280x794 -- larger
    # than the old 1000x800 default and NOT squashed into a near-square (which stretched it ~1.3x).
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    dash = ("<dashboard name='Auto'><size minheight='620' minwidth='1000' />"
            "<zones><zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='90000' w='90000' x='5000' y='5000' name='W' id='2' /></zone>"
            "</zones></dashboard>")
    parts = emit_pbir(parse_twb(_workbook(ws, dash)))
    w, h = _page_dims(parts)["Auto"]
    assert (w, h) == (1280, 794)
    assert w >= PAGE_WIDTH and h >= PAGE_HEIGHT      # covers the screen frame (max-cover, never smaller)
    assert abs(w / h - 1000 / 620) < 0.01            # authored landscape aspect preserved


def test_automatic_dashboard_800x600_min_scales_up_preserving_4x3():
    # §13.2: a second authored aspect (800x600, 4:3) scales up to 1280x960 -- 4:3 preserved, larger.
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    dash = ("<dashboard name='Auto2'><size minheight='600' minwidth='800' />"
            "<zones><zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='90000' w='90000' x='5000' y='5000' name='W' id='2' /></zone>"
            "</zones></dashboard>")
    parts = emit_pbir(parse_twb(_workbook(ws, dash)))
    assert _page_dims(parts)["Auto2"] == (1280, 960)


def test_fixed_size_dashboard_ignores_min_when_max_present():
    # §13.2: a fixed dashboard that carries BOTH max and min still uses the fixed max canvas --
    # the automatic scale-up only fills an ABSENT axis, so existing fixed-size behavior is unchanged.
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    dash = ("<dashboard name='Fixed'>"
            "<size maxheight='1000' maxwidth='1400' minheight='500' minwidth='500' />"
            "<zones><zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='90000' w='90000' x='5000' y='5000' name='W' id='2' /></zone>"
            "</zones></dashboard>")
    parts = emit_pbir(parse_twb(_workbook(ws, dash)))
    assert _page_dims(parts)["Fixed"] == (1400, 1000)


def test_dimensionless_size_element_falls_back_to_1000x800_default():
    # §13.2: a <size> that declares NEITHER max NOR min dims (e.g. sizing-mode only) still falls
    # back to Tableau's own 1000x800 default -- there is no authored aspect signal to adopt.
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    dash = ("<dashboard name='Modeless'><size sizing-mode='automatic' />"
            "<zones><zone h='100000' w='100000' x='0' y='0'>"
            "<zone h='90000' w='90000' x='5000' y='5000' name='W' id='2' /></zone>"
            "</zones></dashboard>")
    parts = emit_pbir(parse_twb(_workbook(ws, dash)))
    assert _page_dims(parts)["Modeless"] == (1000, 800)


def test_automatic_canvas_dims_unit():
    # §13.2: the scale-up helper keeps aspect and covers the frame; degenerate/missing -> (None, None).
    assert _automatic_canvas_dims(1000, 620) == (1280, 794)    # landscape, height floats
    assert _automatic_canvas_dims(800, 600) == (1280, 960)     # 4:3, width binds
    assert _automatic_canvas_dims(620, 1000) == (1280, 2065)   # portrait, width binds (max-cover)
    assert _automatic_canvas_dims(2000, 1200) == (2000, 1200)  # already >= frame -> k=1.0, unchanged
    assert _automatic_canvas_dims(None, 620) == (None, None)
    assert _automatic_canvas_dims(1000, 0) == (None, None)


def test_every_dropdown_slicer_is_floored_including_parameter_controls():
    # THE REGRESSION GUARD FOR THE SECOND DOOR. The floor originally lived in the filter-card layout
    # only, so raising it fixed the filter slicers and left the PARAMETER-CONTROL slicers -- a
    # different emitter that calls _slicer_json directly -- still emitting 44px to 75px boxes
    # (issue #100: nine of them, every one clipped). The floor now lives at the single point every
    # slicer is built, so no caller can miss it.
    #
    # Asserted over EVERY dropdown slicer on the page rather than a chosen one, so a future third
    # emitter is covered by this test the day it is written.
    from twb_to_pbir import SLICER_DROPDOWN_MIN_H, _slicer_json

    field = {"entity": "T", "property": "C", "binding": "column", "caption": "C",
             "aggregation": None, "selection": None, "range": None, "preselect_only": True}
    tiny = {"x": 0.0, "y": 0.0, "width": 120.0, "height": 44.0, "z": 0, "tabOrder": 0}
    out = _slicer_json("s", field, dict(tiny), None, None, mode="Dropdown")
    assert out["position"]["height"] == SLICER_DROPDOWN_MIN_H

    # a slicer already tall enough is left exactly as the source sized it
    tall = dict(tiny, height=300.0)
    assert _slicer_json("s", field, tall, None, None,
                        mode="Dropdown")["position"]["height"] == 300.0

    # and a LIST-mode slicer is not a dropdown, so the dropdown chrome floor does not apply
    assert _slicer_json("s", field, dict(tiny), None, None,
                        mode="List")["position"]["height"] == 44.0


def test_dropdown_filter_card_height_is_floored_at_the_chrome_minimum():
    # §13.3: a scaled filter card (h=6000 -> 6000*0.008 = 48px) in Dropdown mode is
    # floored at SLICER_DROPDOWN_MIN_H so Power BI never clips the control.
    #
    # Asserts the CONSTANT, not a literal. A literal here has gone stale twice -- 64 -> 76 -> 57 --
    # each time because the floor was deliberately RE-MEASURED, and each time the literal turned
    # that re-measurement into a failure that says nothing about behaviour. What this test is FOR
    # is that a too-short card gets grown; the exact target is the constant's business.
    #
    # Moved to 57.0 on 2026-08-25: 76 was the arithmetic of Power BI's DEFAULT ~12pt chrome and
    # predates this emitter stamping the source's 9pt face. At 9pt a 57px card renders its full
    # label AND selector (render-verified on the Salesforce NPSP 'Staff Capacity' band), so the old
    # floor was silently growing every authored Tableau filter card by a third. 64 was an ESTIMATE of where Power
    # BI starts clipping; 76 is the arithmetic of the chrome itself -- header 28 + selector 32 +
    # padding 8/8 -- and below it the header or the selector is clipped and the control is unusable
    # (issue #100). The failure is validation-invisible: the JSON is well-formed and the report
    # opens, so only rendering or the PBIR validator shows it.
    filt = ("<filter class='categorical' column='[federated.abc].[none:Region:nk]'>"
            "<groupfilter function='member' level='[none:Region:nk]' /></filter>")
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST, filters=filt)
    dash = _one_card_dashboard("W", "none:Region:nk", card_h=6000, card_y=90000)
    slicers = _page_slicers(emit_pbir(parse_twb(_workbook(ws, dash), layout="legacy")))
    assert len(slicers) == 1
    from twb_to_pbir import SLICER_DROPDOWN_MIN_H as _FLOOR
    assert slicers[0]["position"]["height"] == _FLOOR
    assert slicers[0]["position"]["height"] > 48.0, "the floor must have bound on a 48px card"


def test_checklist_filter_card_height_tracks_the_scaled_zone():
    # §13.3: a NON-dropdown (checklist -> Basic/List) card takes its own scaled height
    # (48px), floored only at the smaller SLICER_CTRL_H (40) -- so it stays 48, NOT 64.
    filt = ("<filter class='categorical' column='[federated.abc].[none:Region:nk]'>"
            "<groupfilter function='member' level='[none:Region:nk]' /></filter>")
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST, filters=filt)
    dash = _one_card_dashboard("W", "none:Region:nk", card_h=6000, card_y=90000,
                               mode="checklist")
    slicers = _page_slicers(emit_pbir(parse_twb(_workbook(ws, dash))))
    assert len(slicers) == 1
    assert slicers[0]["position"]["height"] == 48.0


def test_reflow_is_a_noop_when_the_slicer_band_clears_content():
    # §13.4: a worksheet authored well ABOVE the slicer band (no overlap) is untouched
    # -- content stays at its scaled top and never runs into the slicer band below it.
    filt = ("<filter class='categorical' column='[federated.abc].[none:Region:nk]'>"
            "<groupfilter function='member' level='[none:Region:nk]' /></filter>")
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST, filters=filt)
    # worksheet zone h=60000 y=2000 -> [16, 496]; filter card y=90000 -> band ~[720, 784]
    card = ("<zone name='W' param='[federated.abc].[none:Region:nk]' type-v2='filter' "
            "h='6000' w='20000' x='5000' y='90000' id='30' />")
    inner = ("<zone h='100000' w='100000' x='0' y='0'>"
             "<zone h='60000' w='90000' x='5000' y='2000' name='W' id='2' />" + card + "</zone>")
    dash = ("<dashboard name='D'><size maxheight='800' maxwidth='1200' />"
            "<zones>" + inner + "</zones></dashboard>")
    parts = emit_pbir(parse_twb(_workbook(ws, dash)))
    content = _content_visual(parts)
    slicer = _page_slicers(parts)[0]
    assert content["position"]["y"] < 100  # stayed at its authored top (not pushed down)
    assert (content["position"]["y"] + content["position"]["height"]
            <= slicer["position"]["y"])    # clears the band entirely


def test_reflow_pushes_content_below_an_overlapping_slicer_band():
    # §13.4: a worksheet authored at its hidden-state position that now OVERLAPS the
    # shown slicer band is pushed below the band bottom (Tableau's "Show Filters" reflow).
    filt = ("<filter class='categorical' column='[federated.abc].[none:Region:nk]'>"
            "<groupfilter function='member' level='[none:Region:nk]' /></filter>")
    ws = _worksheet("W", "Bar", "[federated.abc].[sum:Sales:qk]",
                    "[federated.abc].[none:Category:nk]", deps_extra=_INST, filters=filt)
    # worksheet zone h=90000 y=10000 -> [80, 800]; filter card y=20000 -> band ~[160, 224]
    card = ("<zone name='W' param='[federated.abc].[none:Region:nk]' type-v2='filter' "
            "h='6000' w='20000' x='5000' y='20000' id='30' />")
    inner = ("<zone h='100000' w='100000' x='0' y='0'>"
             "<zone h='90000' w='90000' x='5000' y='10000' name='W' id='2' />" + card + "</zone>")
    dash = ("<dashboard name='D'><size maxheight='800' maxwidth='1200' />"
            "<zones>" + inner + "</zones></dashboard>")
    parts = emit_pbir(parse_twb(_workbook(ws, dash)))
    content = _content_visual(parts)
    slicer = _page_slicers(parts)[0]
    assert (content["position"]["y"]
            >= slicer["position"]["y"] + slicer["position"]["height"])  # below the band


# -- dashboard text objects (§12) ----------------------------------------------
# The §12 tests pass a bare ``<zone …>…</zone>`` XML string straight to the parse-side readers, so a
# tiny helper turns that string into the ElementTree node those readers expect. The three fixtures are
# structurally faithful (but trimmed) Tableau dashboards: a wide+top filled banner (the header the
# selector picks), narrower/lower section-header caption bars with 8-digit ``#rrggbbaa`` fills, and a
# fill-less instruction line -- every text zone the rebuild must capture as its own textbox.
def _zone_from_xml(xml):
    return ET.fromstring(xml)


def _text_object_zone(text, fill=None, color="#ffffff", bold=True, size=12,
                      x=0, y=0, w=100000, h=6000, zid="9"):
    """A dashboard ``type='text'`` zone: an author-titled caption/banner/instruction box.

    ``fill`` optional -- a section-header bar carries an ``#rrggbb`` / 8-digit ``#rrggbbaa`` fill; a
    fill-less instruction line omits the ``<zone-style>`` entirely (transparent)."""
    run = (f"<run bold='{'true' if bold else 'false'}' fontcolor='{color}' "
           f"fontsize='{size}'>{text}</run>")
    style = (f"<zone-style><format attr='background-color' value='{fill}' /></zone-style>"
             if fill else "")
    return (f"<zone type-v2='text' h='{h}' w='{w}' x='{x}' y='{y}' id='{zid}'>"
            f"<formatted-text>{run}</formatted-text>{style}</zone>")


def _text_object_ws_zone(name, x=0, y=40000, w=100000, h=50000, zid="2"):
    return f"<zone h='{h}' w='{w}' x='{x}' y='{y}' name='{name}' id='{zid}' />"


def _text_object_container(*inner):
    return "<zone h='100000' w='100000' x='0' y='0'>" + "".join(inner) + "</zone>"


# Tech Hierarchy -- a top banner (wide+top, picked as the header) plus four role caption bars that are
# narrower AND lower, so the selector never mistakes them for the header. Director/Supervisor carry the
# two 8-digit fills (#5a23b9c1 -> transparency 24; #5a23b981 -> 49); the <size> fixes the pixel canvas.
TECH_HIERARCHY_TWB = _workbook(
    _worksheet("Placeholder", "Bar", "[federated.abc].[sum:Sales:qk]",
               "[federated.abc].[none:Category:nk]", deps_extra=_INST),
    "<dashboard name='Tech Hierarchy'><size maxwidth='1400' maxheight='1000' /><zones>"
    + _text_object_container(
        _text_object_ws_zone("Placeholder"),
        _text_object_zone("Sample Tech Hierarchy", fill="#5a23b9", color="#ffffff",
                          x=0, y=0, w=100000, h=9245, zid="99"),
        _text_object_zone("Director", fill="#5a23b9c1", color="#ffffff",
                          x=0, y=25000, w=25000, h=5000, zid="10"),
        _text_object_zone("Manager", fill="#5a23b9c1", color="#ffffff",
                          x=25000, y=25000, w=25000, h=5000, zid="11"),
        _text_object_zone("Supervisor", fill="#5a23b981", color="#ffffff",
                          x=50000, y=25000, w=25000, h=5000, zid="12"),
        _text_object_zone("Technician", fill="#5a23b9c1", color="#ffffff",
                          x=75000, y=25000, w=25000, h=5000, zid="13"),
    )
    + "</zones></dashboard>",
)


# Hierarchy Trending -- a fill-less instruction line (no <zone-style>, so fill is None) placed low over
# the trend worksheet; there is no filled top band, so this dashboard has no banner.
HIERARCHY_TRENDING_TWB = _workbook(
    _worksheet("Trend", "Line", "[federated.abc].[sum:Sales:qk]",
               "[federated.abc].[mn:Order Date:ok]", deps_extra=_INST),
    "<dashboard name='Hierarchy Trending'><size maxwidth='1400' maxheight='1000' /><zones>"
    + _text_object_container(
        _text_object_ws_zone("Trend"),
        _text_object_zone("Click on Director Name to Expand", fill=None, color="#000000",
                          bold=False, size=10, x=0, y=30000, w=40000, h=4000, zid="20"),
    )
    + "</zones></dashboard>",
)


# Banner Only -- the single text zone is the wide+top banner, so after de-dupe text_objects is empty.
BANNER_ONLY_TWB = _workbook(
    _worksheet("Solo", "Bar", "[federated.abc].[sum:Sales:qk]",
               "[federated.abc].[none:Category:nk]", deps_extra=_INST),
    "<dashboard name='Banner Only'><zones>"
    + _text_object_container(
        _text_object_ws_zone("Solo"),
        _text_object_zone("Sample Tech Hierarchy", fill="#5a23b9", color="#ffffff",
                          x=0, y=0, w=100000, h=9245, zid="99"),
    )
    + "</zones></dashboard>",
)


def test_hex8_fill_reader_splits_alpha():
    # #5a23b9c1 (alpha c1) -> ("#5a23b9", 24); #5a23b981 -> ("#5a23b9", 49);
    # 6-digit -> (hex, None); name/rgba -> (None, None)
    z_c1 = _zone_from_xml("<zone type-v2='text'><zone-style>"
                          "<format attr='background-color' value='#5a23b9c1'/></zone-style></zone>")
    assert _zone_background_fill2(z_c1) == ("#5a23b9", 24)
    z_81 = _zone_from_xml("<zone type-v2='text'><zone-style>"
                          "<format attr='background-color' value='#5a23b981'/></zone-style></zone>")
    assert _zone_background_fill2(z_81) == ("#5a23b9", 49)
    z6 = _zone_from_xml("<zone type-v2='text'><zone-style>"
                        "<format attr='background-color' value='#5a23b9'/></zone-style></zone>")
    assert _zone_background_fill2(z6) == ("#5a23b9", None)
    z_named = _zone_from_xml("<zone type-v2='text'><zone-style>"
                             "<format attr='background-color' value='red'/></zone-style></zone>")
    assert _zone_background_fill2(z_named) == (None, None)


def test_run_font_reads_weight_and_size():
    z = _zone_from_xml("<zone type-v2='text'><formatted-text>"
                       "<run bold='true' fontcolor='#ffffff' fontsize='12'>Director</run>"
                       "</formatted-text></zone>")
    assert _zone_run_font(z) == ("#ffffff", True, 12.0)


def test_all_text_objects_captured_tech_hierarchy():
    ir = parse_twb(TECH_HIERARCHY_TWB)
    db = next(d for d in ir["dashboards"] if d["name"] == "Tech Hierarchy")
    texts = {t["text"] for t in db["text_objects"]}
    assert {"Director", "Manager", "Supervisor", "Technician"} <= texts
    # banner is kept as title_banner and NOT duplicated in text_objects
    assert db["title_banner"]["text"] == "Sample Tech Hierarchy"
    assert not any(t["text"] == "Sample Tech Hierarchy" for t in db["text_objects"])
    # 8-digit fills split into rgb + transparency
    director = next(t for t in db["text_objects"] if t["text"] == "Director")
    assert director["fill"] == "#5a23b9" and director["transparency"] == 24
    supervisor = next(t for t in db["text_objects"] if t["text"] == "Supervisor")
    assert supervisor["transparency"] == 49


def test_fill_less_text_captured():
    ir = parse_twb(HIERARCHY_TRENDING_TWB)
    db = next(d for d in ir["dashboards"] if d["name"] == "Hierarchy Trending")
    instr = [t for t in db["text_objects"] if t["text"].startswith("Click on Director Name")]
    assert instr and any(t["fill"] is None or t["fill"] == "#5a23b9" for t in instr)


def test_text_object_emits_faithful_textbox():
    tob = {"text": "Director", "fill": "#5a23b9", "transparency": 24,
           "text_color": "#ffffff", "bold": True, "font_size": 12.0}
    vis = _text_object_textbox_visual("v-x-text-0", _position(0, 0, 100, 20, z=900, tab=1), tob)
    v = vis["visual"]
    assert v["visualType"] == "textbox"
    run = v["objects"]["general"][0]["properties"]["paragraphs"][0]["textRuns"][0]
    assert run["value"] == "Director"
    assert run["textStyle"] == {"fontSize": "12pt", "color": "#ffffff", "fontWeight": "bold"}
    bg = v["visualContainerObjects"]["background"][0]["properties"]
    assert bg["show"]["expr"]["Literal"]["Value"] == "true"
    assert bg["color"]["solid"]["color"]["expr"]["Literal"]["Value"] == "'#5a23b9'"
    assert bg["transparency"]["expr"]["Literal"]["Value"] == "24D"


def test_fill_less_textbox_is_transparent():
    tob = {"text": "Click on Director Name to Expand", "fill": None, "transparency": None,
           "text_color": "#000000", "bold": False, "font_size": 10.0}
    vis = _text_object_textbox_visual("v-x-text-1", _position(0, 0, 100, 20, z=900, tab=1), tob)
    bg = vis["visual"]["visualContainerObjects"]["background"][0]["properties"]
    assert bg["show"]["expr"]["Literal"]["Value"] == "false"
    run = vis["visual"]["objects"]["general"][0]["properties"]["paragraphs"][0]["textRuns"][0]
    assert "fontWeight" not in run["textStyle"]   # not bold
    assert run["textStyle"]["fontSize"] == "10pt"


# Zone Geometry v2 slice 1: a thin caption/text zone sizes to one line of its OWN font instead of the
# blanket 40px chart floor -- so a squashed caption band (Tableau authors them ~24-34px) renders its
# text without being inflated into an overlap-inducing block. Charts/tables keep the 40px floor.
_V2_MIN_SIZE_TWB = _workbook(
    _worksheet("Trend", "Line", "[federated.abc].[sum:Sales:qk]",
               "[federated.abc].[mn:Order Date:ok]", deps_extra=_INST),
    "<dashboard name='Tidy'><size maxwidth='1400' maxheight='1000' /><zones>"
    + _text_object_container(
        # a worksheet (chart) zone authored thin (24px scaled) -- must STILL floor to 40
        _text_object_ws_zone("Trend", x=0, y=40000, w=100000, h=2400, zid="2"),
        # a caption authored equally thin (24px scaled) -- must size to content, NOT inflate to 40
        _text_object_zone("Section Header", fill=None, color="#000000", bold=False,
                          size=10, x=0, y=3000, w=40000, h=2400, zid="20"),
    )
    + "</zones></dashboard>",
)


def test_thin_caption_sizes_to_content_not_inflated_to_floor():
    # Both the chart zone and the caption are authored at the same thin height (24px scaled). Before
    # v2-1 both were floored to 40. Now the caption keeps its content height while the chart still
    # floors -- proving the content-aware floor is caption-scoped and never lowers the chart floor.
    # Pinned to the legacy engine: this asserts a legacy REPAIR PASS. The solver seats the caption by
    # solving the zone tree instead, so it never reaches the floor this test is about.
    res = migrate_twb_to_pbir(_V2_MIN_SIZE_TWB, layout="legacy")
    by_type = {}
    for k, v in res["parts"].items():
        if not k.endswith("visual.json"):
            continue
        vj = json.loads(v)
        by_type.setdefault(vj["visual"]["visualType"], []).append(vj["position"]["height"])
    caption_h = by_type["textbox"][0]
    chart_h = by_type["lineChart"][0]
    # caption is no longer inflated: sits at its authored/content height, strictly below the chart floor
    assert caption_h < 40.0
    assert caption_h == 24.0
    # the generic chart/worksheet floor is unchanged (a thin chart zone still clamps up to 40)
    assert chart_h == 40.0


# v2-2 de-overlap fixtures: a caption Tableau floated ON TOP of the chart it labels (overlapping in
# 100000-space, so overlapping in emitted px) vs. a caption already sitting in a clear band above it.
_V2_DEOVERLAP_TWB = _workbook(
    _worksheet("Trend", "Line", "[federated.abc].[sum:Sales:qk]",
               "[federated.abc].[mn:Order Date:ok]", deps_extra=_INST),
    "<dashboard name='Messy'><size maxwidth='1000' maxheight='1000' /><zones>"
    + _text_object_container(
        # chart fills the lower canvas (px y 400..900)
        _text_object_ws_zone("Trend", x=0, y=40000, w=100000, h=50000, zid="2"),
        # a narrow caption floated mid-chart (px y 450) -- must be lifted clear of the chart
        _text_object_zone("Chart Label", fill=None, color="#000000", bold=False,
                          size=10, x=10000, y=45000, w=30000, h=4000, zid="20"),
    )
    + "</zones></dashboard>",
)

_V2_CLEAR_CAPTION_TWB = _workbook(
    _worksheet("Trend", "Line", "[federated.abc].[sum:Sales:qk]",
               "[federated.abc].[mn:Order Date:ok]", deps_extra=_INST),
    "<dashboard name='Clean'><size maxwidth='1000' maxheight='1000' /><zones>"
    + _text_object_container(
        _text_object_ws_zone("Trend", x=0, y=40000, w=100000, h=50000, zid="2"),
        # caption sits in a CLEAR band above the chart (px y 100) -- the gate must leave it untouched
        _text_object_zone("Header", fill=None, color="#000000", bold=False,
                          size=10, x=0, y=10000, w=30000, h=4000, zid="20"),
    )
    + "</zones></dashboard>",
)


def _rect(vj):
    p = vj["position"]
    return (p["x"], p["y"], p["width"], p["height"])


def _inter_area(a, b):
    ix = max(0.0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    return ix * iy


def test_caption_overlapping_chart_is_lifted_clear():
    # A caption Tableau floated on top of its chart overlaps in the source; after the v2-2 tidy pass
    # it is relocated OFF the chart (into the clear band directly above the anchor it labels).
    res = migrate_twb_to_pbir(_V2_DEOVERLAP_TWB)
    vis = [json.loads(v) for k, v in res["parts"].items() if k.endswith("visual.json")]
    cap = next(v for v in vis if v["visual"]["visualType"] == "textbox")
    chart = next(v for v in vis if v["visual"]["visualType"] == "lineChart")
    cr, hr = _rect(cap), _rect(chart)
    # caption no longer sits on the chart, and specifically was lifted ABOVE it
    assert _inter_area(cr, hr) <= 1.0
    assert cr[1] + cr[3] <= hr[1] + 1.0


def test_clear_caption_is_untouched_by_deoverlap():
    # A caption already in a clear band must be byte-identical: the never-regress gate returns early
    # on a page with no caption<->anchor overlap, so the caption keeps its exact scaled position.
    # Pinned to the legacy engine: the de-overlap gate is a legacy repair pass. Under the solver the
    # caption is placed by the solve, so there is no "scaled position" to preserve.
    res = migrate_twb_to_pbir(_V2_CLEAR_CAPTION_TWB, layout="legacy")
    vis = [json.loads(v) for k, v in res["parts"].items() if k.endswith("visual.json")]
    cap = next(v for v in vis if v["visual"]["visualType"] == "textbox")
    chart = next(v for v in vis if v["visual"]["visualType"] == "lineChart")
    # authored (x=0, y=10000) in 100000-space on a 1000px canvas -> exactly (0.0, 100.0), unmoved
    assert cap["position"]["x"] == 0.0
    assert cap["position"]["y"] == 100.0
    # and it never overlapped the chart to begin with (so the gate had nothing to do)
    assert _inter_area(_rect(cap), _rect(chart)) <= 1.0


# -- Zone Geometry v2 slice 3: caption-only worksheet -> textbox --------------------------------
# A dashboard-placed worksheet whose ONLY content is its title (a thin status / refresh /
# filter-breadcrumb bar: no rows, no cols, no plottable mark channel) classifies as VT_UNSUPPORTED.
# Before v2-3 it was dropped, leaving the labelled band empty (the "a thin view doesn't generate at
# all" defect). Now it is rebuilt as a textbox at its authored zone. The fixture pairs one such
# caption-only worksheet with a real line chart on the same dashboard, so the same run proves BOTH
# the rebuild AND that a genuine chart is never mistaken for a caption (gate precision).
_V2_CAPTION_ONLY_STATIC = _workbook(
    _worksheet("data update", "Text", rows="", cols="",
               title="<run>Data as of 2024 | Rows =</run>")
    + _worksheet("Trend", "Line", "[federated.abc].[sum:Sales:qk]",
                 "[federated.abc].[mn:Order Date:ok]", deps_extra=_INST),
    "<dashboard name='Board'><size maxwidth='1400' maxheight='1000' /><zones>"
    + _text_object_container(
        _text_object_ws_zone("data update", x=0, y=0, w=100000, h=4000, zid="2"),
        _text_object_ws_zone("Trend", x=0, y=40000, w=100000, h=50000, zid="3"),
    )
    + "</zones></dashboard>",
)

# A caption whose text carries a dynamic Tableau field-reference token (an escaped &lt;...&gt; run):
# the value cannot be reproduced statically, so it renders BLANK while the static label scaffold is
# kept -- and the run discloses that honestly rather than pretending the live value was reproduced.
_V2_CAPTION_ONLY_DYNAMIC = _workbook(
    _worksheet("status bar", "Text", rows="", cols="",
               title="<run>Region : &lt;[federated.abc].[none:Region:nk]&gt; | Count =</run>")
    + _worksheet("Trend", "Line", "[federated.abc].[sum:Sales:qk]",
                 "[federated.abc].[mn:Order Date:ok]", deps_extra=_INST),
    "<dashboard name='Board2'><size maxwidth='1400' maxheight='1000' /><zones>"
    + _text_object_container(
        _text_object_ws_zone("status bar", x=0, y=0, w=100000, h=4000, zid="2"),
        _text_object_ws_zone("Trend", x=0, y=40000, w=100000, h=50000, zid="3"),
    )
    + "</zones></dashboard>",
)


def _textbox_text(vj):
    paras = vj["visual"]["objects"]["general"][0]["properties"]["paragraphs"]
    runs = []
    for para in paras:
        for r in para.get("textRuns", []):
            val = r.get("value")
            runs.append(val if isinstance(val, str) else "")
    return "".join(runs)


def test_caption_only_worksheet_flagged_in_ir():
    # The caption-only worksheet is classed unsupported yet carries a resolved caption; the real
    # chart worksheet is NOT flagged (the gate keys on "no plottable mark", not merely on the title).
    ir = parse_twb(_V2_CAPTION_ONLY_STATIC)
    by = {w["name"]: w for w in ir["worksheets"]}
    assert by["data update"]["visual_type"] == "unsupported"
    assert by["data update"]["caption_only_text"] == "Data as of 2024 | Rows ="
    assert by["Trend"]["visual_type"] == "line"
    assert not by["Trend"].get("caption_only_text")


def test_caption_only_worksheet_emits_textbox_at_its_zone():
    # The dashboard band is rebuilt as a textbox carrying the caption, at the caption zone (top,
    # y=0), sized by the caption-content floor (never the 40px chart floor inflating a thin bar).
    res = migrate_twb_to_pbir(_V2_CAPTION_ONLY_STATIC)
    vis = [json.loads(v) for k, v in res["parts"].items() if k.endswith("visual.json")]
    caps = [v for v in vis if v["visual"]["visualType"] == "textbox"
            and "Data as of 2024" in _textbox_text(v)]
    assert len(caps) == 1
    cap = caps[0]
    # placed at the authored caption zone: top of canvas, full width (4000/100000*1000 -> 40px tall)
    assert cap["position"]["y"] == 0.0
    assert cap["position"]["x"] == 0.0
    assert cap["position"]["width"] == 1400.0
    # a positive, honest rebuild disclosure is surfaced (static caption -> no "render blank" caveat)
    reasons = [w["reason"] for w in res["warnings"]
               if w.get("name") == "data update" and "caption-only worksheet rebuilt" in w["reason"]]
    assert len(reasons) == 1
    assert "static caption" in reasons[0]


def test_chart_worksheet_never_rebuilt_as_caption_textbox():
    # Gate precision: the genuine line chart on the same dashboard stays a lineChart -- it is never
    # collapsed into a caption textbox (which would silently drop a real visual).
    res = migrate_twb_to_pbir(_V2_CAPTION_ONLY_STATIC)
    vis = [json.loads(v) for k, v in res["parts"].items() if k.endswith("visual.json")]
    assert any(v["visual"]["visualType"] == "lineChart" for v in vis)
    # and no textbox accidentally carries the chart's own data
    charts_as_text = [v for v in vis if v["visual"]["visualType"] == "textbox"
                      and "Trend" == v.get("name")]
    assert charts_as_text == []


def test_dynamic_caption_resolves_values_with_honest_disclosure():
    # A caption built from live tokens keeps its static labels and now resolves every token the view
    # PINS; anything genuinely unknowable is still blanked (never leaked as raw <...> markup). The
    # rebuild warning states the real residual limit: the text is static, so it does not re-resolve.
    res = migrate_twb_to_pbir(_V2_CAPTION_ONLY_DYNAMIC)
    vis = [json.loads(v) for k, v in res["parts"].items() if k.endswith("visual.json")]
    caps = [v for v in vis if v["visual"]["visualType"] == "textbox"
            and _textbox_text(v).startswith("Region :")]
    assert len(caps) == 1
    text = _textbox_text(caps[0])
    # the label scaffold survives; no raw <...> token leaks
    assert "Region :" in text and "Count =" in text
    assert "<" not in text and ">" not in text
    assert "federated" not in text
    reasons = [w["reason"] for w in res["warnings"]
               if w.get("name") == "status bar" and "caption-only worksheet rebuilt" in w["reason"]]
    assert len(reasons) == 1
    assert "does not re-resolve" in reasons[0]


# --- Zone Geometry v2 slice 5: emit-boundary sentinel / mojibake scrub ---------------------------
_SENT = "\u00c6"       # Tableau's soft/hard line-break sentinel (a reused Latin 'Æ')
_FFFD = "\ufffd"       # Unicode replacement char (undecodable-byte mojibake)


def test_v2_5_scrub_sentinels_contract():
    # Pin the helper contract: the sentinel is scrubbed ONLY where it marks a break (immediately
    # before a newline, or at end of text); a legitimate 'Æ' letter is preserved mid-word / leading;
    # U+FFFD mojibake is always dropped; non-strings and clean strings pass through untouched.
    assert _scrub_sentinels("New Inbound" + _SENT + "\nReferrals") == "New Inbound\nReferrals"
    assert _scrub_sentinels("Referrals" + _SENT) == "Referrals"
    assert _scrub_sentinels("A" + _SENT + "\nB" + _SENT) == "A\nB"
    # the crucial over-scrub guard: a real 'Æ' letter (Danish/Norwegian) is never touched
    assert _scrub_sentinels("\u00c6r\u00f8 Municipality") == "\u00c6r\u00f8 Municipality"
    assert _scrub_sentinels("visited " + _SENT + "R zone") == "visited " + _SENT + "R zone"
    assert _scrub_sentinels("Total" + _FFFD + "Sales") == "TotalSales"
    assert _scrub_sentinels("clean title") == "clean title"
    assert _scrub_sentinels(123) == 123  # non-string passthrough


def test_v2_5_semantic_string_literal_scrubs_sentinels():
    # every Literal-bound string flows through _semantic_string_literal, so a stray sentinel / mojibake
    # can never reach an emitted Literal Value -- while a legitimate 'Æ' letter survives verbatim.
    assert _semantic_string_literal("New Inbound" + _SENT + "\nReferrals") == "'New Inbound\nReferrals'"
    assert _semantic_string_literal("Total" + _FFFD + "Sales") == "'TotalSales'"
    assert _semantic_string_literal("\u00c6r\u00f8 Region") == "'\u00c6r\u00f8 Region'"


def _caption_only_sentinel_workbook(title):
    # a caption-only worksheet (thin band, no plottable mark) whose title carries the sentinel, above a
    # real chart -- mirrors the multiline-caption case that leaked a literal 'Æ' onto the page (D5).
    return _workbook(
        _worksheet("hdr bar", "Text", rows="", cols="", title="<run>" + title + "</run>")
        + _worksheet("Trend", "Line", "[federated.abc].[sum:Sales:qk]",
                     "[federated.abc].[mn:Order Date:ok]", deps_extra=_INST),
        "<dashboard name='Board'><size maxwidth='1400' maxheight='1000' /><zones>"
        + _text_object_container(
            _text_object_ws_zone("hdr bar", x=0, y=0, w=100000, h=4000, zid="2"),
            _text_object_ws_zone("Trend", x=0, y=40000, w=100000, h=50000, zid="3"),
        )
        + "</zones></dashboard>",
    )


def test_v2_5_caption_only_multiline_sentinel_scrubbed_at_emit():
    # the D5 fix end-to-end: a two-line caption "New Inbound<Æ>\nReferrals" rebuilds as a textbox whose
    # hard break survives as two paragraphs, with NO literal 'Æ' anywhere in the emitted report.
    res = migrate_twb_to_pbir(_caption_only_sentinel_workbook("New Inbound" + _SENT + "\nReferrals"))
    vis = [json.loads(v) for k, v in res["parts"].items() if k.endswith("visual.json")]
    caps = [v for v in vis if v["visual"]["visualType"] == "textbox"
            and "New Inbound" in _textbox_text(v)]
    assert len(caps) == 1
    paras = caps[0]["visual"]["objects"]["general"][0]["properties"]["paragraphs"]
    assert len(paras) == 2                     # the hard break is preserved as two paragraphs
    assert _textbox_text(caps[0]) == "New InboundReferrals"
    assert _SENT not in json.dumps(res["parts"], ensure_ascii=False)  # never leaks into the report


def test_v2_5_supported_visual_title_sentinel_scrubbed():
    # the sentinel-scrub also covers the container-title path (via _semantic_string_literal): a static
    # worksheet title carrying mojibake emits a clean title Literal with no U+FFFD.
    ws = _worksheet("Titled", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST,
                    title="<run>Total" + _FFFD + " Sales</run>")
    res = migrate_twb_to_pbir(_workbook(ws))
    val = _only_visual(res)["visual"]["visualContainerObjects"]["title"][0]["properties"]["text"]["expr"]["Literal"]["Value"]
    assert val == "'Total Sales'"
    assert _FFFD not in json.dumps(res["parts"], ensure_ascii=False)


def test_v2_5_legitimate_ae_letter_survives_in_title():
    # over-scrub guard end-to-end: a title with a real 'Æ' letter (not a break sentinel) is emitted
    # verbatim -- the scrub must never corrupt legitimate Danish/Norwegian text.
    ws = _worksheet("Nordic", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST,
                    title="<run>\u00c6r\u00f8 Sales</run>")
    res = migrate_twb_to_pbir(_workbook(ws))
    val = _only_visual(res)["visual"]["visualContainerObjects"]["title"][0]["properties"]["text"]["expr"]["Literal"]["Value"]
    assert val == "'\u00c6r\u00f8 Sales'"


def test_banner_only_dashboard_never_regresses():
    # a dashboard whose only text zone is the top banner keeps text_objects empty after de-dupe,
    # so emit_pbir adds exactly one banner textbox and nothing else.
    ir = parse_twb(BANNER_ONLY_TWB)
    db = ir["dashboards"][0]
    assert db["text_objects"] == []


def test_dashboard_size_dict_survives_capture():
    # regression guard for the variable-name trap: capturing text objects must NOT clobber db["size"].
    ir = parse_twb(TECH_HIERARCHY_TWB)
    db = next(d for d in ir["dashboards"] if d["name"] == "Tech Hierarchy")
    assert isinstance(db["size"], dict) and "w" in db["size"] and "h" in db["size"]


# -- §13 dashboard image & button objects --------------------------------------------------------
_IMAGE_ZONE = ("<zone type-v2='bitmap' param='Image/Logo.png' h='9245' w='20000' "
               "x='0' y='0' id='40' />")
_BUTTON_ZONE = ("<zone type-v2='dashboard-object' id='41' x='30000' y='0' w='20000' h='9245'>"
                "<image-path>Image/Icon.png</image-path></zone>")

IMAGE_BUTTON_TWB = _workbook(
    _worksheet("Sheet1", "Bar", "[federated.abc].[sum:Sales:qk]",
               "[federated.abc].[none:Category:nk]", deps_extra=_INST),
    "<dashboard name='Cover'><size maxwidth='1200' maxheight='800' /><zones>"
    + _text_object_container(_text_object_ws_zone("Sheet1"), _IMAGE_ZONE, _BUTTON_ZONE, _IMAGE_ZONE)
    + "</zones></dashboard>",
)

_PNG = b"\x89PNG\r\n\x1a\nFAKE"
_PNG2 = b"\x89PNG\r\n\x1a\nICON"


def _fullpage_image_zone(zid="60"):
    """A full-canvas background PLATE, written where paint order reads it as an overlay."""
    return (f"<zone type-v2='bitmap' param='Image/Backdrop.png' h='100000' w='100000' "
            f"x='0' y='0' id='{zid}' />")


BACKDROP_LAST_TWB = _workbook(
    _worksheet("Sheet1", "Bar", "[federated.abc].[sum:Sales:qk]",
               "[federated.abc].[none:Category:nk]", deps_extra=_INST),
    "<dashboard name='Designed'><size maxwidth='1200' maxheight='800' /><zones>"
    + _text_object_container(_text_object_ws_zone("Sheet1"), _fullpage_image_zone())
    + "</zones></dashboard>",
)


def test_full_canvas_image_never_occludes_rebuilt_visuals():
    # The single most destructive layering failure this rebuild has: a full-canvas plate painted
    # ON TOP of every chart renders the page completely blank while each visual underneath is
    # correctly built, bound and populated -- and a fully-occluded page validates with ZERO
    # schema errors, so nothing else catches it. Here document paint order says "overlay"
    # (the plate is written AFTER the worksheet), which is exactly the case the ordering
    # heuristic gets wrong; geometry has to override it.
    result = migrate_twb_to_pbir(
        BACKDROP_LAST_TWB, resources={"Image/Backdrop.png": _PNG})
    vis = [json.loads(v) for k, v in result["parts"].items() if k.endswith("visual.json")]
    img = next(v for v in vis if v["visual"]["visualType"] == "image")
    data = [v for v in vis if v["visual"]["visualType"] != "image"]
    assert data, "expected the worksheet to be rebuilt"

    def _rect(v):
        p = v["position"]
        return (p["x"], p["y"], p["x"] + p["width"], p["y"] + p["height"])

    ir, dr = _rect(img), _rect(data[0])
    assert ir[0] <= dr[0] and ir[1] <= dr[1] and ir[2] >= dr[2] and ir[3] >= dr[3], (
        "test is only meaningful if the image really does cover the visual")
    assert img["position"]["z"] < data[0]["position"]["z"]


def test_small_overlay_image_is_left_on_top():
    # The counterpart guard the fix must not break: a corner logo or icon is LEGITIMATELY above
    # the content. Containment is what separates them -- a small overlay cannot contain a chart,
    # so only a plate big enough to erase content is ever moved.
    result = migrate_twb_to_pbir(
        IMAGE_BUTTON_TWB, resources={"Image/Logo.png": _PNG, "Image/Icon.png": _PNG2})
    vis = [json.loads(v) for k, v in result["parts"].items() if k.endswith("visual.json")]
    imgs = [v for v in vis if v["visual"]["visualType"] == "image"]
    assert imgs, "expected the logo image to be emitted"
    assert all(v["position"]["z"] > 100 for v in imgs)


def test_demote_occluding_overlays_is_a_noop_without_containment():
    # Pure unit guard on the predicate: an overlay that merely OVERLAPS content is not demoted,
    # only one that would cover it whole.
    def _v(name, z, x, y, w, h, kind):
        return {"name": name, "position": {"x": x, "y": y, "z": z, "width": w, "height": h},
                "visual": {"visualType": kind}}

    partial = [_v("img", _Z_OVERLAY, 0, 0, 100, 100, "image"),
               _v("chart", _Z_CONTENT, 50, 50, 100, 100, "barChart")]
    assert _demote_occluding_overlays(partial) == []
    assert partial[0]["position"]["z"] == _Z_OVERLAY

    # An image offset DOWN-RIGHT of the content overlaps it heavily but starts inside it, so it
    # cannot be covering it. Every edge has to be compared against the matching edge -- a predicate
    # that compares a left edge against a right one calls this containment and buries a legitimate
    # overlay.
    offset = [_v("img", _Z_OVERLAY, 60, 60, 500, 500, "image"),
              _v("chart", _Z_CONTENT, 50, 50, 100, 100, "barChart")]
    assert _demote_occluding_overlays(offset) == []
    assert offset[0]["position"]["z"] == _Z_OVERLAY

    covering = [_v("img", _Z_OVERLAY, 0, 0, 500, 500, "image"),
                _v("chart", _Z_CONTENT, 50, 50, 100, 100, "barChart")]
    assert len(_demote_occluding_overlays(covering)) == 1
    assert covering[0]["position"]["z"] == _Z_BACKDROP

    # An image the paint order ALREADY placed correctly is not this pass's business: it must
    # report nothing, so the warning stays a real signal that document order was overridden
    # rather than firing on every well-formed designed dashboard.
    already = [_v("img", _Z_BACKDROP, 0, 0, 500, 500, "image"),
               _v("chart", _Z_CONTENT, 50, 50, 100, 100, "barChart")]
    assert _demote_occluding_overlays(already) == []


def test_resource_basename_handles_slashes_and_none():
    assert _resource_basename("Image/Logo.png") == "Logo.png"
    assert _resource_basename("Image\\Sub\\Logo.png") == "Logo.png"
    assert _resource_basename("Logo.png") == "Logo.png"
    assert _resource_basename(None) == ""


def test_image_item_name_is_deterministic_collision_safe_and_fs_safe():
    n1 = _image_item_name("Image/EBI Logo Black.png", set())
    assert n1 == _image_item_name("Image/EBI Logo Black.png", set())
    assert " " not in n1 and n1.endswith(".png")
    assert n1 != _image_item_name("Image/EBI Logo Black.png", {n1})
    assert _image_item_name("Image/logo", set()).endswith(".png")


def test_resolve_resource_bytes_exact_ci_and_misses():
    res = {"Image/Logo.png": _PNG}
    assert _resolve_resource_bytes(res, "Image/Logo.png") == _PNG
    assert _resolve_resource_bytes(res, "other/logo.PNG") == _PNG
    assert _resolve_resource_bytes(res, None) is None
    assert _resolve_resource_bytes(None, "Image/Logo.png") is None
    assert _resolve_resource_bytes(res, "Image/Missing.png") is None


def test_image_visual_shape_has_resource_package_item_and_no_data_binding():
    vis = _image_visual("v-cover-img-40", _position(0, 0, 200, 100), "Logo0123.png")
    assert vis["$schema"] == SCHEMA_VISUAL
    v = vis["visual"]
    assert v["visualType"] == "image"
    assert v["drillFilterOtherVisuals"] is True
    rp = v["objects"]["general"][0]["properties"]["imageUrl"]["expr"]["ResourcePackageItem"]
    assert rp["PackageName"] == "RegisteredResources"
    assert rp["PackageType"] == 1
    assert rp["ItemName"] == "Logo0123.png"
    assert "query" not in v


def test_report_json_part_registers_image_items_else_none():
    part = report_json_part(image_items=[{"name": "x.png", "path": "x.png", "type": "Image"}])
    pkg = part["resourcePackages"][0]
    assert pkg["name"] == "RegisteredResources"
    assert "x.png" in [it["name"] for it in pkg["items"]]
    assert part["themeCollection"]["baseTheme"]["name"] == "CY24SU10"
    plain = report_json_part()
    assert "resourcePackages" not in plain
    assert plain["themeCollection"]["baseTheme"]["name"] == "CY24SU10"


def test_parse_captures_image_and_button_zones_deduped():
    ir = parse_twb(IMAGE_BUTTON_TWB)
    db = next(d for d in ir["dashboards"] if d["name"] == "Cover")
    zones = db["image_zones"]
    assert sorted(z["kind"] for z in zones) == ["button", "image"]
    img = next(z for z in zones if z["kind"] == "image")
    assert img["image"] == "Image/Logo.png"
    assert img["w"] > 0 and img["h"] > 0
    assert all(k in img for k in ("x", "y", "w", "h"))
    assert next(z for z in zones if z["kind"] == "button")["image"] == "Image/Icon.png"


def test_migrate_emits_image_visual_and_packages_bytes():
    result = migrate_twb_to_pbir(
        IMAGE_BUTTON_TWB, resources={"Image/Logo.png": _PNG, "Image/Icon.png": _PNG2})
    parts = result["parts"]
    image_vis = [v for v in _visual_parts(parts).values()
                 if v["visual"]["visualType"] == "image"]
    assert len(image_vis) == 2
    png_parts = {k: v for k, v in parts.items()
                 if k.startswith("StaticResources/RegisteredResources/")
                 and isinstance(v, (bytes, bytearray))}
    assert set(png_parts.values()) == {_PNG, _PNG2}
    report = json.loads(parts["definition/report.json"])
    image_items = [it for it in report["resourcePackages"][0]["items"] if it["type"] == "Image"]
    assert len(image_items) == 2


def test_image_object_fail_closed_when_bytes_missing():
    result = migrate_twb_to_pbir(IMAGE_BUTTON_TWB, resources={"Image/Nope.png": _PNG})
    assert not any(v["visual"]["visualType"] == "image"
                   for v in _visual_parts(result["parts"]).values())
    assert any("image object" in str(w)
               and "not rebuilt (image bytes not packaged with the workbook)" in str(w)
               for w in result["warnings"])


def test_image_objects_never_regress_when_resources_none():
    result = migrate_twb_to_pbir(IMAGE_BUTTON_TWB)
    assert not any(v["visual"]["visualType"] == "image"
                   for v in _visual_parts(result["parts"]).values())
    assert not any("image object" in str(w) for w in result["warnings"])
    report = json.loads(result["parts"]["definition/report.json"])
    pkgs = report.get("resourcePackages", [])
    image_items = [it for pkg in pkgs for it in pkg.get("items", []) if it.get("type") == "Image"]
    assert image_items == []


# == Zone Geometry v2 slice 7: geometry lock-in golden tests ==================================
# A committed regression net for LAYOUT QUALITY. Every prior geometry slice (v2-1 overlaps 29->23,
# v2-2 23->0) was measured by an UNTRACKED scratch audit -- so nothing stopped a future change from
# silently re-introducing overlaps or squashed zones. This section formalises that audit's exact
# defect algorithm (TOL=1.0; a pair counts as an overlap when the intersection covers >2% of the
# smaller rect; full nesting is a `contain`; a zone <=41px on either axis is `floor`; a rect past the
# canvas edge is `oob`) and runs it through the REAL emit pipeline on synthetic workbooks.
#
# These are METRIC snapshots, NOT pixel snapshots: we lock the quality invariants (0 overlaps /
# contain / oob on a clean page) but deliberately never freeze x/y coordinates -- arrangement stays
# flexible so future tidy passes can improve a layout without tripping a test.
#
# COMPOSITE-GROUP CONTRACT (donut safety): a faithful donut becomes two stacked Power BI visuals --
# a donutChart ring plus a `card` in the hole -- whose rects overlap BY DESIGN. When the engine emits
# such a composite it stamps both pieces with a shared PBIR ``parentGroupName``; the auditor treats an
# overlap BETWEEN two same-group members as intentional and never counts it, while every cross-group
# or ungrouped collision is still a defect. No emitter sets the marker today (donut is a single native
# donutChart), so the exemption is proven here on synthetic dicts and stands ready for that feature.
# The v2.7.0 geometry auditor was PROMOTED to ``scripts/geometry_audit.py`` in Zone Geometry v3
# slice 3 so the A/B harness can score both engines from outside the test suite. Re-import the exact
# same functions here under their original private names, so every golden below runs byte-for-byte
# unchanged against the single shared implementation (a pure move -- no thresholds changed).
_V27_TOL = geometry_audit.TOL
_v27_rect = geometry_audit.rect
_v27_inter = geometry_audit.intersection_area
_v27_contains = geometry_audit.contains
_v27_composite_group_of = geometry_audit.composite_group_of
_v27_geometry_defects = geometry_audit.geometry_defects
_v27_pages = geometry_audit.pages_from_parts


def _v27_defects_for(parts, display):
    pages = _v27_pages(parts)
    pg = next(p for p in pages.values() if p["display"] == display)
    return _v27_geometry_defects(pg["visuals"], pg["w"], pg["h"]), pg


# A clean, well-formed dashboard: two worksheets tiled side-by-side with a gutter -- the canonical
# "good layout" a tidy migration should always produce (0 of every defect, charts full-size).
_V27_CLEAN_TILED = _workbook(
    _worksheet("Left", "Bar", "[federated.abc].[sum:Sales:qk]",
               "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    + _worksheet("Right", "Line", "[federated.abc].[sum:Sales:qk]",
                 "[federated.abc].[mn:Order Date:ok]", deps_extra=_INST),
    "<dashboard name='Tiled'><size maxwidth='1200' maxheight='800' /><zones>"
    + _text_object_container(
        _text_object_ws_zone("Left", x=0, y=10000, w=48000, h=80000, zid="2"),
        _text_object_ws_zone("Right", x=52000, y=10000, w=48000, h=80000, zid="3"),
    )
    + "</zones></dashboard>",
)

# A deliberately thin worksheet band paired with a full chart -- guards that a thin view still
# GENERATES (the "a thin view doesn't render at all" defect) rather than being dropped.
_V27_THIN_WS = _workbook(
    _worksheet("Skinny", "Bar", "[federated.abc].[sum:Sales:qk]",
               "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    + _worksheet("Main", "Line", "[federated.abc].[sum:Sales:qk]",
                 "[federated.abc].[mn:Order Date:ok]", deps_extra=_INST),
    "<dashboard name='Thin'><size maxwidth='1200' maxheight='800' /><zones>"
    + _text_object_container(
        _text_object_ws_zone("Skinny", x=0, y=0, w=100000, h=3000, zid="2"),
        _text_object_ws_zone("Main", x=0, y=5000, w=100000, h=85000, zid="3"),
    )
    + "</zones></dashboard>",
)


def _v27_stack(vt, x, y, w, h, group=None):
    d = {"position": {"x": x, "y": y, "width": w, "height": h, "z": 0},
         "visual": {"visualType": vt}}
    if group:
        d["parentGroupName"] = group
    return d


def test_v2_7_auditor_thresholds_contract():
    # A clear overlap (>2% of the smaller rect) counts; a hairline touch (<=4px^2) does not; full
    # nesting is a `contain`, not an `overlap`; a rect past the canvas edge is `oob`.
    big = _v27_stack("clusteredColumnChart", 0, 0, 400, 400)
    over = _v27_stack("lineChart", 200, 200, 400, 400)          # ~5% overlap of each
    touch = _v27_stack("card", 400, 400, 100, 100)              # shares only a corner point
    inside = _v27_stack("card", 50, 50, 60, 60)                 # fully inside `big`
    oob = _v27_stack("card", 1260, 700, 100, 100)               # spills past a 1280x720 canvas
    assert _v27_geometry_defects([big, over], 1280, 720)["overlaps"] == 1
    assert _v27_geometry_defects([big, touch], 1280, 720)["overlaps"] == 0
    d = _v27_geometry_defects([big, inside], 1280, 720)
    assert d["contain"] == 1 and d["overlaps"] == 0
    assert _v27_geometry_defects([oob], 1280, 720)["oob"] == 1


def test_v2_7_clean_tiled_dashboard_is_defect_free():
    # The golden clean page: a well-tiled two-chart dashboard has zero of every geometry defect
    # (no overlap, no containment, in-bounds, and no chart squashed to the floor).
    res = migrate_twb_to_pbir(_V27_CLEAN_TILED)
    d, pg = _v27_defects_for(res["parts"], "Tiled")
    assert len(pg["visuals"]) == 2
    assert d["overlaps"] == 0 and d["contain"] == 0 and d["oob"] == 0 and d["floor"] == 0


def test_v2_7_deoverlap_drives_messy_page_clean():
    # Regression guard on the v2-2 tidy pass: a caption Tableau floated ON its chart must leave the
    # emitted dashboard page with zero overlap / containment / out-of-bounds.
    res = migrate_twb_to_pbir(_V2_DEOVERLAP_TWB)
    d, _ = _v27_defects_for(res["parts"], "Messy")
    assert d["overlaps"] == 0 and d["contain"] == 0 and d["oob"] == 0


def test_v2_7_clear_caption_page_has_no_overlap():
    # A page that was already tidy stays tidy: 0 overlaps, and the never-regress gate leaves it clean.
    res = migrate_twb_to_pbir(_V2_CLEAR_CAPTION_TWB)
    d, _ = _v27_defects_for(res["parts"], "Clean")
    assert d["overlaps"] == 0 and d["contain"] == 0 and d["oob"] == 0


def test_v2_7_caption_only_page_has_no_overlap():
    # The v2-3 caption-only rebuild lands its textbox without colliding with the sibling chart.
    res = migrate_twb_to_pbir(_V2_CAPTION_ONLY_STATIC)
    d, _ = _v27_defects_for(res["parts"], "Board")
    assert d["overlaps"] == 0 and d["contain"] == 0 and d["oob"] == 0


def test_v2_7_thin_worksheet_still_emits():
    # A thin worksheet band must still GENERATE a visual (not be dropped for being short); the full
    # sibling chart is present too. Both marks reach the dashboard page.
    res = migrate_twb_to_pbir(_V27_THIN_WS)
    _, pg = _v27_defects_for(res["parts"], "Thin")
    kinds = sorted(v["visual"]["visualType"] for v in pg["visuals"])
    assert kinds == ["clusteredColumnChart", "lineChart"]


def test_v2_7_composite_group_exempts_intragroup_stack():
    # Donut safety: a ring + a centre card sharing a parentGroupName overlap BY DESIGN -> exempt.
    ring = _v27_stack("donutChart", 100, 100, 200, 200, group="donut_1")
    card = _v27_stack("card", 150, 150, 100, 100, group="donut_1")
    d = _v27_geometry_defects([ring, card], 1280, 720)
    assert d["overlaps"] == 0 and d["contain"] == 0


def test_v2_7_ungrouped_stack_is_counted():
    # The SAME two rects without the shared group are a real defect -- proving the exemption is what
    # suppresses it, not a hole in the detector.
    ring = _v27_stack("donutChart", 100, 100, 200, 200)
    card = _v27_stack("card", 150, 150, 100, 100)
    d = _v27_geometry_defects([ring, card], 1280, 720)
    assert d["contain"] == 1


def test_v2_7_composite_exemption_is_scoped_not_blanket():
    # An ungrouped stray overlapping a grouped member is STILL counted: exemption is per-group, never
    # a page-wide amnesty. (Ring+card grouped = exempt; a third ungrouped card on the ring = defect.)
    ring = _v27_stack("donutChart", 100, 100, 200, 200, group="donut_1")
    card = _v27_stack("card", 150, 150, 100, 100, group="donut_1")
    stray = _v27_stack("card", 120, 120, 90, 90)               # overlaps the ring, no group
    d = _v27_geometry_defects([ring, card, stray], 1280, 720)
    assert d["overlaps"] + d["contain"] >= 1


@pytest.mark.skipif(not os.environ.get("TFMIG_GEOM_GOLDEN_TWB"),
                    reason="opt-in: set TFMIG_GEOM_GOLDEN_TWB to a real .twb to run the geometry golden")
def test_v2_7_real_workbook_dashboards_have_zero_overlaps():
    # Opt-in guard honouring "Superstore MUST stay 0 overlaps" without committing any workbook: point
    # TFMIG_GEOM_GOLDEN_TWB at a real .twb locally and every emitted DASHBOARD page must be overlap-free.
    with open(os.environ["TFMIG_GEOM_GOLDEN_TWB"], "r", encoding="utf-8-sig") as fh:
        twb = fh.read()
    res = migrate_twb_to_pbir(twb)
    for name, pg in _v27_pages(res["parts"]).items():
        if len(pg["visuals"]) < 2:
            continue
        d = _v27_geometry_defects(pg["visuals"], pg["w"], pg["h"])
        assert d["overlaps"] == 0, f"page {pg['display']!r} has {d['overlaps']} overlap(s)"


# -- Zone Geometry v2 slice 8: robust caption de-overlap (band-insertion fallback) --------------
# The v2-2 relocation pass only lifts a floating caption when a clear horizontal strip already
# exists. On a PACKED dashboard (every band occupied) no strip is free, so the caption stays stuck on
# the content it labels -- empirically the dominant real-workbook overlap defect (a z=900 caption on a
# slicer row or buried in a table). v2-8 adds a fallback: when no clear strip exists, OPEN one by
# pushing the labelled content (and everything below) straight down by the caption height + gap, seat
# the caption in the cleared strip, and grow the FitToPage canvas so nothing spills out of bounds.
# Side-by-side captions that head the same band share ONE inserted band instead of stacking. These
# tests drive the fallback through the REAL emit pipeline (synthetic packed workbooks) AND lock the
# never-regress contract: a clean / already-clear page never grows and is left untouched.

# Two full-width worksheets stacked with NO gap + a caption floated onto the lower one. Every
# relocation candidate (above/below/nearest-strip) collides with a chart, so the fallback MUST open a
# band -- the page grows and the caption is seated clear.
_V28_PACKED_TWB = _workbook(
    _worksheet("TopChart", "Bar", "[federated.abc].[sum:Sales:qk]",
               "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    + _worksheet("BottomChart", "Line", "[federated.abc].[sum:Sales:qk]",
                 "[federated.abc].[mn:Order Date:ok]", deps_extra=_INST),
    "<dashboard name='Packed'><size maxwidth='1000' maxheight='1000' /><zones>"
    + _text_object_container(
        _text_object_ws_zone("TopChart", x=0, y=0, w=100000, h=50000, zid="2"),
        _text_object_ws_zone("BottomChart", x=0, y=50000, w=100000, h=50000, zid="3"),
        # a section header Tableau floated INSIDE the lower chart, with no clear strip anywhere
        _text_object_zone("Section Header", fill="#333333", color="#ffffff", bold=True,
                          size=11, x=0, y=52000, w=100000, h=4000, zid="20"),
    )
    + "</zones></dashboard>",
)

# A full-width top chart + two half-width bottom charts, each with its OWN header floated on it at the
# SAME insertion line. The two headers do not overlap in x, so they must share a single opened band.
_V28_SIDEBYSIDE_TWB = _workbook(
    _worksheet("TopChart", "Bar", "[federated.abc].[sum:Sales:qk]",
               "[federated.abc].[none:Category:nk]", deps_extra=_INST)
    + _worksheet("LeftGrid", "Line", "[federated.abc].[sum:Sales:qk]",
                 "[federated.abc].[mn:Order Date:ok]", deps_extra=_INST)
    + _worksheet("RightGrid", "Bar", "[federated.abc].[sum:Profit:qk]",
                 "[federated.abc].[none:Region:nk]", deps_extra=_INST),
    "<dashboard name='TwoUp'><size maxwidth='1000' maxheight='1000' /><zones>"
    + _text_object_container(
        _text_object_ws_zone("TopChart", x=0, y=0, w=100000, h=50000, zid="2"),
        _text_object_ws_zone("LeftGrid", x=0, y=50000, w=49000, h=50000, zid="3"),
        _text_object_ws_zone("RightGrid", x=51000, y=50000, w=49000, h=50000, zid="4"),
        _text_object_zone("Left Header", fill="#333333", color="#ffffff", bold=True,
                          size=11, x=0, y=52000, w=49000, h=4000, zid="20"),
        _text_object_zone("Right Header", fill="#333333", color="#ffffff", bold=True,
                          size=11, x=51000, y=52000, w=49000, h=4000, zid="21"),
    )
    + "</zones></dashboard>",
)


def _v28_page(parts, display):
    pg = next(p for p in _v27_pages(parts).values() if p["display"] == display)
    return pg


def test_v2_8_packed_page_opens_band_and_clears():
    # The headline v2-8 case: a caption stuck on a packed page (no clear strip) is resolved by opening
    # a band -- the emitted page ends with zero geometry defects AND the page grew past its authored
    # canvas (proof a band was inserted, not merely relocated within the original height).
    res = migrate_twb_to_pbir(_V28_PACKED_TWB)
    pg = _v28_page(res["parts"], "Packed")
    d = _v27_geometry_defects(pg["visuals"], pg["w"], pg["h"])
    assert d["overlaps"] == 0 and d["contain"] == 0 and d["oob"] == 0
    assert pg["h"] > 1000.0  # authored maxheight was 1000; the inserted band grew it
    cap = next(v for v in pg["visuals"] if v["visual"]["visualType"] == "textbox")
    charts = [v for v in pg["visuals"] if v["visual"]["visualType"] != "textbox"]
    for ch in charts:
        assert _inter_area(_rect(cap), _rect(ch)) <= 1.0


def test_v2_8_side_by_side_headers_share_one_band():
    # Two headers heading two side-by-side grids at the same insertion line must open ONE shared band:
    # both captions land at the SAME y (a single row) at DIFFERENT x, and the page stays clean. If the
    # fallback stacked them it would seat them at different y's and grow the page by two bands.
    res = migrate_twb_to_pbir(_V28_SIDEBYSIDE_TWB)
    pg = _v28_page(res["parts"], "TwoUp")
    d = _v27_geometry_defects(pg["visuals"], pg["w"], pg["h"])
    assert d["overlaps"] == 0 and d["contain"] == 0 and d["oob"] == 0
    caps = [v for v in pg["visuals"] if v["visual"]["visualType"] == "textbox"]
    assert len(caps) == 2
    ys = {round(c["position"]["y"], 1) for c in caps}
    xs = {round(c["position"]["x"], 1) for c in caps}
    assert len(ys) == 1  # one shared band (same y), not stacked
    assert len(xs) == 2  # genuinely side by side (distinct x)


def test_v2_8_clean_page_never_grows():
    # Never-regress: a page with no caption<->content overlap must NOT trigger the fallback -- its
    # emitted height equals the authored canvas exactly (a cleanly tiled page and an already-clear
    # caption page both stay put). Guards Superstore-style clean dashboards against spurious growth.
    tiled = _v28_page(migrate_twb_to_pbir(_V27_CLEAN_TILED)["parts"], "Tiled")
    assert tiled["h"] == 800.0  # authored maxheight, unchanged
    clear = _v28_page(migrate_twb_to_pbir(_V2_CLEAR_CAPTION_TWB)["parts"], "Clean")
    assert clear["h"] == 1000.0  # authored maxheight, unchanged


def _v28_stack(z, x, y, w, h, vt="clusteredColumnChart"):
    return {"position": {"x": x, "y": y, "width": w, "height": h, "z": z},
            "visual": {"visualType": vt}}


def test_v2_8_deoverlap_return_contract():
    # The de-overlap pass now RETURNS the (possibly grown) page height so the caller can grow the
    # FitToPage canvas. Contract: (a) anchors-only -> page_h unchanged, nothing moved; (b) a caption
    # already in a clear band -> page_h unchanged, caption unmoved; (c) a caption stuck on a packed
    # page -> a grown height AND the caption lifted clear of the content.

    # (a) no caption at all -> early return page_h, positions byte-identical
    a1 = _v28_stack(_Z_CONTENT, 0, 0, 1000, 500)
    a2 = _v28_stack(_Z_CONTENT, 0, 500, 1000, 500)
    assert _deoverlap_captions([a1, a2], 1000, 1000) == 1000
    assert (a1["position"]["y"], a2["position"]["y"]) == (0, 500)

    # (b) a caption in a clear band (no overlap) -> gate returns page_h, caption unmoved
    anchor = _v28_stack(_Z_CONTENT, 0, 0, 1000, 500)
    clear_cap = _v28_stack(_Z_CAPTION, 0, 600, 200, 30, vt="textbox")
    assert _deoverlap_captions([anchor, clear_cap], 1000, 1000) == 1000
    assert clear_cap["position"]["y"] == 600

    # (c) a caption stuck on the lower of two stacked charts, no free strip -> grow + lift clear
    top = _v28_stack(_Z_CONTENT, 0, 0, 1000, 500)
    bot = _v28_stack(_Z_CONTENT, 0, 500, 1000, 500)
    stuck_cap = _v28_stack(_Z_CAPTION, 0, 520, 1000, 30, vt="textbox")

    def _r(v):
        p = v["position"]
        return (p["x"], p["y"], p["width"], p["height"])

    grown = _deoverlap_captions([top, bot, stuck_cap], 1000, 1000)
    assert grown > 1000
    assert _inter_area(_r(stuck_cap), _r(top)) <= 1.0
    assert _inter_area(_r(stuck_cap), _r(bot)) <= 1.0



# -- highlight-table colour cards, name normalisation, row-header sort (2.61.0) ------------------

def test_colour_cards_are_the_authoritative_list_of_coloured_measures():
    # Tableau records the Colour shelf as <card type='color'> under windows/window, NOT in the
    # worksheet element and NOT alongside the <style> palettes. The cards say WHICH measures are
    # coloured; an <encoding attr='color'> only supplies a palette for the ones explicitly styled.
    # Reading only the encodings under-counts a highlight table -- measured on a real workbook,
    # 8 measures sat on Colour but only 5 carried palettes, so three visibly-shaded columns
    # rebuilt with no fill at all.
    xml = """<?xml version='1.0' encoding='utf-8'?>
<workbook>
  <windows>
    <window name='Sheet1'>
      <cards><edge name='right'><strip>
        <card param='[ds].[usr:Calc_A:qk]' type='color' />
        <card param='[ds].[usr:Calc_B:qk]' type='color' />
        <card param='[ds].[usr:Calc_C:qk]' type='size' />
      </strip></edge></cards>
    </window>
    <window name='Other'>
      <cards><edge name='right'><strip>
        <card param='[ds].[usr:Calc_Z:qk]' type='color' />
      </strip></edge></cards>
    </window>
  </windows>
</workbook>
"""
    root = ET.fromstring(xml)
    got = _color_card_instances(root, "Sheet1")
    assert got == {"usr:Calc_A:qk", "usr:Calc_B:qk"}          # size card excluded
    assert _color_card_instances(root, "Other") == {"usr:Calc_Z:qk"}   # scoped per worksheet
    assert _color_card_instances(root, "Missing") == set()
    assert _color_card_instances(None, "Sheet1") == set()      # fail-safe


def test_reference_property_is_normalised_to_the_model_object_name():
    # A model object is named from its Tableau caption STRIPPED, so a caption carrying stray
    # whitespace -- which authors leave constantly and Tableau renders no differently -- would emit
    # a reference naming an object that does not exist. Measured on a real workbook: the caption
    # 'Weighted Rank Score ' produced a reference the model-vs-report crosscheck could not match,
    # so the whole column was dropped while its correctly-translated measure sat unused.
    field = {"entity": "_Measures", "property": "Weighted Rank Score ",
             "binding": "measure", "caption": "Weighted Rank Score ", "kind": "value"}
    expr, qref, nref = _field_expression(field, None, None)
    # all THREE must agree -- a Property/queryRef mismatch renders an error tile, not a blank cell
    assert expr["Measure"]["Property"] == "Weighted Rank Score"
    assert qref == "_Measures.Weighted Rank Score"
    assert nref == "Weighted Rank Score"


def test_row_header_sort_only_applies_to_a_table_or_matrix():
    # A leading discrete measure on Rows is a text-table ROW HEADER, which orders the rows. The same
    # pill on a cartesian chart is an axis and carries no ordering role -- the corpus caught a
    # scatter chart picking up a spurious sort before this gate existed.
    rows = [{"kind": "value", "caption": "Sort by"}, {"kind": "category", "caption": "Region"}]
    assert _row_header_sort({"visual_type": VT_MATRIX, "rows": rows})["direction"] == "Ascending"
    assert _row_header_sort({"visual_type": VT_TABLE, "rows": rows}) is not None
    assert _row_header_sort({"visual_type": VT_SCATTER, "rows": rows}) is None
    assert _row_header_sort({"visual_type": VT_BAR, "rows": rows}) is None
    # a dimension-first shelf is an ordinary row header, not a sort pin
    assert _row_header_sort({"visual_type": VT_MATRIX, "rows": list(reversed(rows))}) is None
    # a measure with no dimension after it has nothing to order
    assert _row_header_sort({"visual_type": VT_MATRIX, "rows": rows[:1]}) is None


def test_applied_date_selection_preselects_the_slicer():
    # An applied DATE filter must bind: the gate accepted only strings, so a date-scoped worksheet
    # rebuilt with its slicer reading "All" and NOTHING filtered -- every number on the page then
    # computed over the full history the source workbook had excluded. Measured on a real workbook
    # as an entire ranked table drifting off its oracle because one month filter never applied.
    field = {"entity": "Date", "property": "Date", "binding": "column", "caption": "Fiscal Month",
             "kind": "category", "datatype": "date",
             "selection": {"mode": "include", "values": ["#2026-06-21#"]}}
    obj = _slicer_preselection_object(field, None, None)
    assert obj is not None, "an applied date selection must produce an open-on selection"
    vals = obj["properties"]["filter"]["filter"]["Where"][0]["Condition"]["In"]["Values"]
    # emitted as a semantic-query datetime literal, never a quoted string (which matches no row)
    assert vals[0][0]["Literal"]["Value"] == "datetime'2026-06-21T00:00:00'"


def test_unparseable_date_member_declines_rather_than_binding_a_partial_set():
    # Fail-closed: every member must parse as a date literal, or the selection declines. Binding a
    # subset would silently filter to fewer rows than the author asked for.
    field = {"entity": "Date", "property": "Date", "binding": "column", "caption": "Fiscal Month",
             "kind": "category", "datatype": "date",
             "selection": {"mode": "include", "values": ["#2026-06-21#", "not-a-date"]}}
    assert _slicer_preselection_object(field, None, None) is None


_HL_STYLE = """<style><style-rule element='mark'>
  <encoding attr='color' field='[federated.abc].[sum:Sales:qk]' type='custom-interpolated'>
    <color-palette custom='true' name='' type='ordered-sequential'>
      <color>#f7f7f7</color><color>#00ff00</color>
    </color-palette>
  </encoding>
</style-rule></style>"""

_HL_WINDOWS = """  <windows>
    <window name='Heat'><cards><edge name='right'><strip>
      <card param='[federated.abc].[sum:Sales:qk]' type='color' />
      <card param='[federated.abc].[sum:Profit:qk]' type='color' />
    </strip></edge></cards></window>
  </windows>
</workbook>"""


def _highlight_twb():
    """A highlight table: Measure Values on BOTH colour and text, two carded measures, one styled."""
    encodings = ("<encodings>"
                 "<color column='[federated.abc].[Multiple Values]' separate-domains='true' />"
                 "<text column='[federated.abc].[Multiple Values]' />"
                 "</encodings>")
    ws = _worksheet("Heat", "Square",
                    rows="[federated.abc].[none:Category:nk]",
                    cols="[federated.abc].[:Measure Names]",
                    deps_extra=_INST, encodings=encodings,
                    filters=_mv_filter(["[federated.abc].[sum:Sales:qk]",
                                        "[federated.abc].[sum:Profit:qk]"]),
                    style=_HL_STYLE)
    return _workbook(ws).replace("</workbook>", _HL_WINDOWS)


def test_highlight_table_colours_every_carded_measure_end_to_end():
    # Integration guard on the WIRING, not just the card reader: a measure with a colour card but no
    # explicit <style> palette must still get a fill (Tableau's automatic default ramp), or a
    # highlight table rebuilds with visibly-shaded columns unshaded. Sales carries an explicit green
    # palette, Profit carries none -- BOTH must end up with a gradient.
    ir = parse_twb(_highlight_twb())
    ws = next(w for w in ir["worksheets"] if w["name"] == "Heat")
    scales = {s["caption"]: s["gradient"] for s in (ws.get("mv_color_scales") or [])}
    assert set(scales) == {"Sales", "Profit"}, scales
    assert scales["Sales"]["colors"][-1] == "#00ff00"          # the author's explicit palette
    assert scales["Profit"].get("default_palette") is True     # synthesised + disclosed


# ============================================================================================
# Background / canvas colour -- the whole-surface layer
# ============================================================================================
# Tableau spells "the background of this whole container" ONE way -- a style-rule whose element is
# `table` -- and the container it hangs from decides what gets painted. One reader, two surfaces.
import xml.etree.ElementTree as _BET
from twb_to_pbir import (_container_background_fill as _cbf, _page_json as _pj,
                         _visual_json as _vj)

_DASH_DARK = """
<dashboard name='D'>
  <style><style-rule element='table'><format attr='background-color' value='#1b1b1b'/></style-rule></style>
</dashboard>"""

_WS_DARK = """
<table>
  <style><style-rule element='table'><format attr='background-color' value='#333333'/></style-rule></style>
</table>"""


def test_a_dashboard_canvas_colour_is_read():
    """Measured on the corpus's dark workbook: the page came out white because nothing read this."""
    assert _cbf(_BET.fromstring(_DASH_DARK)) == "#1b1b1b"


def test_a_worksheet_canvas_colour_is_read_by_the_same_reader():
    """Same Tableau spelling, different container -- which is why one function serves both."""
    assert _cbf(_BET.fromstring(_WS_DARK)) == "#333333"


def test_a_container_with_no_authored_background_reads_none():
    assert _cbf(_BET.fromstring("<dashboard name='D'/>")) is None
    assert _cbf(None) is None


def test_only_the_table_element_is_the_container_background():
    """`header` / `pane` / `quick-filter` paint PARTS of a worksheet and are already routed to their
    own PBIR channels. Reading one of those as the canvas would paint the whole surface with a
    colour the author meant for the header row."""
    for element in ("header", "pane", "cell", "quick-filter", "parameter-ctrl"):
        xml = (f"<dashboard name='D'><style><style-rule element='{element}'>"
               "<format attr='background-color' value='#ff0000'/></style-rule></style></dashboard>")
        assert _cbf(_BET.fromstring(xml)) is None, element


def test_an_opaque_8_digit_hex_is_accepted_and_a_partial_alpha_is_refused():
    """A partial-alpha canvas has no faithful single-hex form. Inventing a blend would silently
    shift every colour composited over it, so it is declined rather than guessed."""
    def dash(v):
        return _BET.fromstring(f"<dashboard name='D'><style><style-rule element='table'>"
                               f"<format attr='background-color' value='{v}'/>"
                               "</style-rule></style></dashboard>")
    assert _cbf(dash("#1b1b1bff")) == "#1b1b1b"      # opaque alpha -> strip and use
    assert _cbf(dash("#1b1b1b80")) is None            # half transparent -> refuse
    assert _cbf(dash("#00000000")) is None            # fully transparent -> not an authored canvas
    assert _cbf(dash("nonsense")) is None


# -- page emit -------------------------------------------------------------------------------
def test_a_page_with_no_canvas_colour_is_byte_identical():
    """The overwhelming case. Every workbook that authored nothing must emit exactly what it did
    before this feature existed."""
    assert "objects" not in _pj("p1", "Page 1")


def test_a_page_canvas_paints_BOTH_background_and_outspace():
    """Tableau has one dashboard background; Power BI has a canvas AND the margin shown around it
    whenever the viewport aspect differs. Painting only the canvas leaves a dark dashboard sitting
    in a bright white surround, which reads as broken. Matches the adjudicated rebuild."""
    objs = _pj("p1", "Page 1", canvas_fill="#1b1b1b")["objects"]
    assert sorted(objs) == ["background", "outspace"]
    for key in ("background", "outspace"):
        lit = objs[key][0]["properties"]["color"]["solid"]["color"]["expr"]["Literal"]["Value"]
        assert lit == "'#1b1b1b'", key


def test_the_page_colour_literal_is_quoted_and_transparency_is_an_unquoted_0D():
    """Both fail SILENTLY when wrong -- the file validates and the colour simply never appears.
    Power BI's page background is transparent by default, so the 0D is what makes it visible."""
    props = _pj("p1", "P", canvas_fill="#1b1b1b")["objects"]["background"][0]["properties"]
    assert props["color"]["solid"]["color"]["expr"]["Literal"]["Value"].startswith("'")
    assert props["transparency"]["expr"]["Literal"]["Value"] == "0D"


# -- visual emit -----------------------------------------------------------------------------
def _one_visual(**kw):
    return _vj("v1", "columnChart", {"x": 0, "y": 0, "width": 10, "height": 10}, None, **kw)


def test_a_visual_with_no_canvas_colour_is_byte_identical():
    v = _one_visual()["visual"]
    assert "background" not in (v.get("visualContainerObjects") or {})


def test_a_visual_canvas_lands_on_visualContainerObjects_with_an_explicit_show():
    """Two traps the corpus records costing whole runs: this is a visualCONTAINERObject rather than
    a data-plane `objects` entry, and a colour with no `show: true` is simply not shown."""
    vco = _one_visual(container_fill="#333333")["visual"]["visualContainerObjects"]
    props = vco["background"][0]["properties"]
    assert props["show"]["expr"]["Literal"]["Value"] == "true"     # UNQUOTED bool
    assert props["color"]["solid"]["color"]["expr"]["Literal"]["Value"] == "'#333333'"
    assert props["transparency"]["expr"]["Literal"]["Value"] == "0D"


def test_the_visual_canvas_composes_with_the_title_instead_of_clobbering_it():
    """The title branch assigns `visualContainerObjects` wholesale, so a background merged the wrong
    way would silently delete the title state -- and Power BI would then auto-generate a caption the
    source never authored."""
    vco = _one_visual(title="Sales by Month", container_fill="#333333")["visual"]["visualContainerObjects"]
    assert sorted(vco) == ["background", "subTitle", "title"]
    assert vco["title"][0]["properties"]["show"]["expr"]["Literal"]["Value"] == "true"


def test_a_hidden_title_still_keeps_its_hidden_state_alongside_a_background():
    vco = _one_visual(show_title=False, container_fill="#333333")["visual"]["visualContainerObjects"]
    assert vco["title"][0]["properties"]["show"]["expr"]["Literal"]["Value"] == "false"
    assert vco["background"][0]["properties"]["color"]["solid"]["color"]["expr"]["Literal"]["Value"] \
        == "'#333333'"


from twb_to_pbir import _apply_override, _field_expression
from twb_to_pbir import scatter_composite_key_name


# -- a model-measure rebind is authoritative over the caption-keyed field_map -----
def test_a_measure_rebind_is_not_overwritten_by_the_caption_field_map():
    """The estate runs the viz stage twice and only the SECOND (model-bound) pass ships. ``field_map``
    is keyed by CAPTION and its targets are always model COLUMNS, so a calc whose caption matches a
    physical column -- the normal case, since a quick table calc over ``[Sales]`` is captioned
    ``Sales`` -- was retargeted off its own measure onto that raw column and flipped measure->column,
    after which the value-pill aggregation recovery re-emitted it as a plain ``Sum(Orders.Sales)``.

    Measured 2026-08-07: the model held a real ``Sales (running total (cumulative))`` measure and NO
    visual referenced it; the chart showed the raw un-accumulated value and nothing warned, because
    every layer believed it had succeeded."""
    field = {"caption": "Sales", "entity": "_Measures",
             "property": "Sales (running total (cumulative))", "binding": "measure",
             "kind": "value", "measure_rebound": True, "aggregation": None}
    field_map = {"Sales": {"entity": "Orders", "property": "Sales"}}
    entity, prop, binding = _apply_override(field, "Orders", field_map)
    assert (entity, prop, binding) == ("_Measures", "Sales (running total (cumulative))", "measure")


def test_the_rebound_measure_survives_into_the_emitted_projection():
    """Tests the OUTCOME, not just the resolver: a correct ``_apply_override`` whose result is then
    re-aggregated downstream looks identical in a unit test and still ships the wrong number."""
    field = {"caption": "Sales", "entity": "_Measures",
             "property": "Sales (running total (cumulative))", "binding": "measure",
             "kind": "value", "measure_rebound": True, "aggregation": None}
    expr, qref, nref = _field_expression(field, "Orders", {"Sales": {"entity": "Orders",
                                                                    "property": "Sales"}})
    assert "Measure" in expr
    assert nref == "Sales (running total (cumulative))"
    assert "Sum(" not in qref


def test_a_field_map_still_retargets_an_ORDINARY_column_pill():
    """The guard must not disable field_map generally -- only defend an explicit measure rebind."""
    field = {"caption": "Sales", "entity": "Sheet1", "property": "Sales", "binding": "column",
             "kind": "dimension"}
    entity, prop, binding = _apply_override(field, "Orders", {"Sales": {"entity": "Orders",
                                                                       "property": "Sales_Amt"}})
    assert (entity, prop, binding) == ("Orders", "Sales_Amt", "column")


def test_every_cartesian_visual_defeats_the_axis_paging_scrollbar():
    # Tableau draws EVERY mark in its pane -- the axis compresses until they fit, and there is no
    # scrollbar because there is nothing to scroll to. Power BI reserves a minimum width per category
    # and pages the surplus behind one, HIDING DATA: measured on a 45-month dashboard, 21 months drawn
    # and 24 silently missing on every tile. Nothing in the source can ask for this, so the emitter
    # turns it off unconditionally. Three properties are required -- a build carrying only `zoom` and
    # only `zoom` + `general.responsive` was rendered and kept every scrollbar.
    ws = _worksheet("Plain", "Bar",
                    rows="[federated.abc].[sum:Sales:qk]",
                    cols="[federated.abc].[none:Category:nk]",
                    deps_extra=_INST)
    objs = _only_visual(migrate_twb_to_pbir(_workbook(ws)))["visual"]["objects"]

    def _lit(obj, prop):
        return obj[0]["properties"][prop]["expr"]["Literal"]["Value"]

    # UNQUOTED booleans -- a quoted 'false' validates clean and silently no-ops.
    for prop in ("show", "showOnCategoryAxis", "showOnValueAxis"):
        assert _lit(objs["zoom"], prop) == "false"
    assert _lit(objs["general"], "responsive") == "false"
    # ...and a TYPED DOUBLE for the width (not "1", not "'1'").
    assert _lit(objs["categoryAxis"], "preferredCategoryWidth") == "1D"


def test_a_non_cartesian_visual_is_left_alone_by_the_scrollbar_suppression():
    # A card / pie / table has no category axis and no zoom control, so touching it would only add
    # dead properties. The gate is the visual type, asserted here directly against the suppressor so
    # the negative case is unambiguous.
    from twb_to_pbir import _suppress_zoom_sliders as _szs
    for vtype in ("card", "pieChart", "donutChart", "tableEx", "pivotTable", "slicer"):
        visual = {"visualType": vtype}
        _szs(visual, vtype, continuous_axis=True)
        assert "objects" not in visual, vtype

def test_a_visual_calculation_is_not_an_extra_measure_for_the_legend_limit():
    # The legend/measure rule is about how many measure COLUMNS the legend has to cross-join. A
    # Visual Calculation is an expression evaluated INSIDE the visual over a projection that is
    # already there, so it adds no column. Counting it as one was silently fatal: a running total
    # over a colour-split chart projects its base HIDDEN and the calc VISIBLE, so dropping
    # ``projections[1:]`` deleted exactly the visible half -- a legend plus one hidden measure, i.e.
    # an empty chart. Measured on two colour-split running-total sheets that both rendered blank.
    from twb_to_pbir import _enforce_legend_measure_limit as _limit
    base = {"field": {"Measure": {"Property": "Sum of Sales"}},
            "queryRef": "Sum(Orders.Sales)", "hidden": True}
    calc = {"field": {"NativeVisualCalculation": {
                "Language": "dax", "Expression": "RUNNINGSUM([Sum of Sales], ROWS)",
                "Name": "Running Total"}},
            "queryRef": "select"}
    qs = {"Y": {"projections": [base, calc]},
          "Series": {"projections": [{"queryRef": "Orders.Segment"}]}}
    assert _limit(qs, "columnChart") == []
    assert qs["Y"]["projections"] == [base, calc]


def test_two_real_measures_with_a_legend_still_drop_to_one_and_keep_the_calc():
    # The rule itself is unchanged for real measure columns -- and when a calc rides along it is
    # kept, in source order, behind the surviving base.
    from twb_to_pbir import _enforce_legend_measure_limit as _limit
    warnings = []
    m1 = {"field": {"Measure": {"Property": "Sum of Sales"}}, "queryRef": "Sum(Orders.Sales)"}
    m2 = {"field": {"Measure": {"Property": "Avg of Sales"}}, "queryRef": "Avg(Orders.Sales)",
          "nativeQueryRef": "Avg of Sales"}
    calc = {"field": {"NativeVisualCalculation": {
                "Language": "dax", "Expression": "RUNNINGSUM([Sum of Sales], ROWS)",
                "Name": "Running Total"}}, "queryRef": "select"}
    qs = {"Y": {"projections": [m1, m2, calc]},
          "Series": {"projections": [{"queryRef": "Orders.Segment"}]}}
    assert _limit(qs, "columnChart", warnings, "WS") == ["Avg of Sales"]
    assert qs["Y"]["projections"] == [m1, calc]
    assert warnings and "colour legend" in warnings[0]["reason"]


def test_a_view_only_quick_calc_takes_the_transform_back_from_the_model_measure():
    # A model-side table-calc measure freezes its ordering at BUILD time
    # (``ORDERBY('Orders'[Order_Date])``) and only reproduces Tableau while the DRAWN axis still
    # contains that column. The report binds a month truncation to ``Date[Month Start]``, so the
    # window orders by a column that is not in the group-by and NOTHING accumulates -- the chart
    # shows raw values under a name that promises a running total. A view-only quick calc therefore
    # declines to trust the model measure...
    from twb_to_pbir import _axis_orders_by, _reclaim_transform
    for token in ("cum", "rsum", "movavg", "win", "pcto"):
        assert not _axis_orders_by(
            {}, {"instance": f"{token}:sum:Sales:qk"}, None, {}), token
    # ...while anything that is not a view-only transform keeps the existing precedence.
    for instance in ("sum:Sales:qk", "avg:Sales:qk", "usr:Calculation_1:qk", ""):
        assert _axis_orders_by({}, {"instance": instance}, None, {}), instance

    # Taking it back re-points the base projection at the RAW measure, IN PLACE, so the Visual
    # Calculation runs over unaccumulated values instead of double-applying over the model's
    # already-accumulated one.
    base_field = {"caption": "Sales", "instance": "cum:sum:Sales:qk", "property": "Sales",
                  "entity": "Orders", "binding": "measure", "aggregation": "Sum",
                  "measure_rebound": True, "rebound_to_instance": True, "kind": "value"}
    _, rebound_qref, _ = _field_expression(base_field, "Orders", {})
    projections = [{"field": {}, "queryRef": rebound_qref, "nativeQueryRef": "x"}]
    raw = _reclaim_transform({}, base_field, projections, "Orders", {})
    assert raw is not None
    assert not raw.get("measure_rebound")
    assert projections[0]["queryRef"] != rebound_qref
    assert "running total" not in projections[0]["queryRef"].lower()
    # The worksheet IR is shared with other emit paths, so the original pill is never mutated.
    assert base_field["measure_rebound"] is True


def test_reclaiming_the_transform_is_all_or_nothing():
    # A half-applied rewrite is what blanks a visual, so every step is verified before the swap:
    # when the rebound projection is not present, nothing is touched and the caller keeps the safe
    # yield-to-the-model behaviour.
    from twb_to_pbir import _reclaim_transform
    base_field = {"caption": "Sales", "instance": "cum:sum:Sales:qk", "property": "Sales",
                  "entity": "Orders", "binding": "measure", "aggregation": "Sum", "kind": "value"}
    projections = [{"field": {}, "queryRef": "something.else", "nativeQueryRef": "x"}]
    assert _reclaim_transform({}, base_field, projections, "Orders", {}) is None
    assert projections == [{"field": {}, "queryRef": "something.else", "nativeQueryRef": "x"}]
    # ...and a pill with no caption has no untransformed identity to fall back to.
    assert _reclaim_transform({}, {"instance": "cum:sum:Sales:qk"}, [], "Orders", {}) is None

# The SAME measure aggregated two ways is as ordinary a Tableau trellis as two different measures --
# `SUM(Sales) + AVG(Sales)` on one shelf draws two panes exactly like `SUM(Sales) + SUM(Profit)`.
_CI_AVG_SALES = ("<column-instance column='[Sales]' derivation='Avg' name='[avg:Sales:qk]' "
                 "pivot='key' type='quantitative' />")


def _trellis_boxes(ws_xml):
    """(x, y, w, h, category-axis-shown, Y-queryRef) per measure-trellis band, in emit order."""
    out = []
    for vis in _visual_parts(emit_pbir(parse_twb(_workbook(ws_xml)))).values():
        p = vis["position"]
        ca = (vis["visual"].get("objects", {}).get("categoryAxis") or [{}])[0].get("properties", {})
        ys = _query_state(vis)["Y"]["projections"]
        out.append((p["x"], p["y"], p["width"], p["height"],
                    ca.get("show", {}).get("expr", {}).get("Literal", {}).get("Value"),
                    ys[0]["queryRef"] if len(ys) == 1 else [q["queryRef"] for q in ys]))
    return out


def test_a_measure_trellis_fans_along_the_shelf_its_measures_sit_on():
    # Tableau splits the pane along the shelf the measures are concatenated on. Measures on ROWS
    # (vertical bars) draw one pane ABOVE the other sharing the category axis at the bottom; measures
    # on COLUMNS (horizontal bars) draw them left and right sharing the labels down the left. The
    # emitter fanned horizontally for BOTH, so a two-measure column sheet came out as two unrelated
    # charts side by side instead of the stacked pair the source draws.
    boxes = _trellis_boxes(_worksheet(
        "Two Measures", "Bar",
        rows="([federated.abc].[sum:Sales:qk] + [federated.abc].[sum:Profit:qk])",
        cols="[federated.abc].[none:Category:nk]", deps_extra=_INST))
    assert len(boxes) == 2
    # stacked: same x and width, increasing y, EQUAL heights (a row of category labels is drawn
    # inside the band that shows them -- it does not need a slot of its own)
    assert boxes[0][0] == boxes[1][0] and boxes[0][2] == boxes[1][2]
    assert boxes[1][1] > boxes[0][1]
    assert abs(boxes[0][3] - boxes[1][3]) < 1.0
    # the category labels live at the BOTTOM, so the LAST band carries them
    assert boxes[0][4] == "false" and boxes[1][4] == "true"


def test_a_horizontal_measure_trellis_still_fans_side_by_side():
    # Measures on COLUMNS keep the original left-to-right strip, labels down the left on the FIRST
    # band, which keeps its double-width slot -- member names need real WIDTH, unlike the single row
    # of text an X axis draws. Unchanged, so every horizontal trellis that worked before still does.
    boxes = _trellis_boxes(_worksheet(
        "Two Measures", "Bar",
        rows="[federated.abc].[none:Category:nk]",
        cols="([federated.abc].[sum:Sales:qk] + [federated.abc].[sum:Profit:qk])",
        deps_extra=_INST))
    assert len(boxes) == 2
    assert boxes[0][1] == boxes[1][1] and boxes[0][3] == boxes[1][3]
    assert boxes[1][0] > boxes[0][0]
    assert boxes[0][4] == "true" and boxes[1][4] == "false"
    assert abs(boxes[0][2] - 2 * boxes[1][2]) < 1.0


def test_a_trellis_of_ONE_measure_aggregated_two_ways_fans_like_any_other():
    # `SUM(Sales) + AVG(Sales)` is the same field twice under different aggregations. Tableau draws
    # two panes for it exactly as it does for two different fields, and the rebuild must too -- the
    # trellis signature is "two measure PILLS on one shelf", not "two distinct columns". Verified in
    # BOTH orientations, and each band must carry its OWN aggregation (a rebuild that collapsed them
    # to one projection would silently show the same number twice).
    stacked = _trellis_boxes(_worksheet(
        "Sum vs Avg", "Bar",
        rows="([federated.abc].[sum:Sales:qk] + [federated.abc].[avg:Sales:qk])",
        cols="[federated.abc].[none:Category:nk]", deps_extra=_INST + _CI_AVG_SALES))
    assert len(stacked) == 2
    assert [b[5] for b in stacked] == ["Sum(Orders.Sales_Amount)", "Avg(Orders.Sales_Amount)"]
    assert stacked[0][0] == stacked[1][0] and stacked[1][1] > stacked[0][1]
    assert stacked[0][4] == "false" and stacked[1][4] == "true"

    fanned = _trellis_boxes(_worksheet(
        "Sum vs Avg", "Bar",
        rows="[federated.abc].[none:Category:nk]",
        cols="([federated.abc].[sum:Sales:qk] + [federated.abc].[avg:Sales:qk])",
        deps_extra=_INST + _CI_AVG_SALES))
    assert len(fanned) == 2
    assert [b[5] for b in fanned] == ["Sum(Orders.Sales_Amount)", "Avg(Orders.Sales_Amount)"]
    assert fanned[0][1] == fanned[1][1] and fanned[1][0] > fanned[0][0]
    assert fanned[0][4] == "true" and fanned[1][4] == "false"

# -- a dual-axis map's layer collapse is the finding, not the palette (issue #111) --------------

def test_a_multi_mark_map_names_the_LAYER_COLLAPSE_and_ranks_it_first():
    # A Tableau dual-axis map stacks several mark layers -- measured on Tableau's own 6-1 Maps
    # sample: a Multipolygon state choropleth coloured by SUM(Profit) PLUS Pie marks at City LOD
    # sized by SUM(Sales), three panes, two LODs, two colour encodings. A single Power BI map has ONE
    # Location well and ONE Legend well, so it structurally cannot host that and the extra layers are
    # DROPPED. The only thing said about it used to be "categorical mark colours deferred" -- true,
    # but a palette detail that reads like a nit, so a reader would never guess two of three layers
    # were gone. It is also not repairable downstream, which is why it is ranked FIRST.
    from twb_to_pbir import _azure_map_objects_for, VT_SHAPE_MAP
    ws = {"name": "Combined Map", "visual_type": VT_SHAPE_MAP, "mark_class": "Multipolygon",
          "pane_marks": ["multipolygon", "pie", "pie"],
          "encodings": {"geo_levels": [], "detail": None}}
    warnings = [{"scope": "worksheet", "name": "Combined Map",
                 "reason": "categorical mark colours deferred"}]
    _azure_map_objects_for(ws, {}, warnings)
    first = warnings[0]["reason"]
    assert "mark layer" in first and "DROPPED" in first
    assert "multipolygon" in first and "pie" in first
    assert "structural loss" in first
    # the pre-existing palette note is kept, just no longer the headline
    assert any("categorical mark colours" in w["reason"] for w in warnings)


def test_a_single_mark_map_does_not_claim_a_layer_collapse():
    # A check that always fires says nothing. Repeated mark classes are ONE layer, not many.
    from twb_to_pbir import _azure_map_objects_for, VT_SHAPE_MAP
    for marks in ([], ["automatic"], ["pie", "pie", "pie"]):
        ws = {"name": "Solo", "visual_type": VT_SHAPE_MAP, "mark_class": "Automatic",
              "pane_marks": marks, "encodings": {"geo_levels": [], "detail": None}}
        warnings = []
        _azure_map_objects_for(ws, {}, warnings)
        assert not any("mark layer" in w["reason"] for w in warnings), marks
def test_a_single_mark_map_does_not_claim_a_layer_collapse():
    # A check that always fires says nothing.
    enc = ("<encodings><color column='[federated.abc].[sum:Profit:qk]' />"
           "<lod column='[federated.abc].[none:State:nk]' /></encodings>")
    ir = parse_twb(_workbook(_geo_ws("Profit by State", "Automatic", enc)))
    emit_pbir(ir)
    assert not any("mark layer" in w["reason"] for w in ir["warnings"])


# ---------------------------------------------------------------------------------------------
# Tableau's overlapping-bar ("lipstick") idiom -> a clustered chart with the layout Overlap card
# and a front-series transparency. See _lipstick_overlap_objects / _is_scale_pair.
# ---------------------------------------------------------------------------------------------

_LIP_STYLE = (
    "<style><style-rule element='axis'>"
    "<encoding attr='space' class='0' field='[federated.abc].[{fold}]' "
    "field-type='quantitative' fold='true' scope='{scope}' synchronized='true' type='space' />"
    "</style-rule></style>")


def _lipstick_ws(name, horizontal=False, first="sum:Sales:qk", second="sum:Profit:qk",
                 deps=None):
    """A dual-axis Bar+Bar sheet. ``horizontal`` puts the measures on Cols (a bar chart).

    The fold NAMES THE SECOND measure -- that is what makes it the secondary axis. An earlier
    version of this helper hardcoded ``sum:Profit`` there, so any fixture overriding ``second``
    folded a field that was not on the shelf and silently stopped being a dual axis at all.
    """
    pair = "([federated.abc].[{0}] + [federated.abc].[{1}])".format(first, second)
    cat = "[federated.abc].[none:Category:nk]"
    axis = "x" if horizontal else "y"
    panes = (
        "<panes>"
        "<pane><mark class='Bar' /></pane>"
        "<pane id='1' {a}-axis-name='[federated.abc].[{f}]'><mark class='Bar' /></pane>"
        "<pane id='2' {a}-axis-name='[federated.abc].[{s}]'><mark class='Bar' /></pane>"
        "</panes>").format(a=axis, f=first, s=second)
    return _combo_worksheet(
        name,
        rows=(cat if horizontal else pair),
        cols=(pair if horizontal else cat),
        panes=panes,
        deps_extra=(deps if deps is not None else _INST),
        style=_LIP_STYLE.format(fold=second, scope=("cols" if horizontal else "rows")))


def test_dual_axis_over_different_fields_is_an_overlay_not_a_combo():
    # THE HEADLINE BEHAVIOUR. Two different measures on one folded axis, both drawn as Bars, is
    # Tableau's overlapping-bar idiom -- not a two-scale combo. Before this it was promoted to
    # lineClusteredColumnComboChart, which cost the second measure its mark type entirely.
    w = parse_twb(_workbook(_lipstick_ws("Lipstick")))["worksheets"][0]
    assert w["visual_type"] == "column"
    assert w["lipstick_overlap"] is True
    assert w["combo_split"] is None
    assert "overlapping bars" in (w["fidelity_note"] or "")


def test_a_horizontal_overlay_keeps_its_orientation():
    # Measures on COLS is a horizontal bar chart. The combo route would have rotated it, because
    # Power BI's only combo draws its columns vertically -- so this lost the orientation as well as
    # the mark type. Also the regression guard for the ws-dict ``dual_axis`` field, which used to be
    # read on the y axis only and so reported False for every horizontal dual axis.
    w = parse_twb(_workbook(_lipstick_ws("Lipstick H", horizontal=True)))["worksheets"][0]
    assert w["visual_type"] == "bar"
    assert w["dual_axis"] is True, "the ws-dict dual_axis field must be read on the measure shelf"
    assert w["lipstick_overlap"] is True


def test_two_aggregations_of_one_field_stay_a_two_scale_combo():
    # The other side of the discriminator, and the case the overlay must never swallow: SUM and AVG
    # of the SAME field are on different magnitude scales by construction, so they keep the combo.
    w = parse_twb(_workbook(_lipstick_ws(
        "Sum vs Avg", second="avg:Sales:qk", deps=_INST_AVG)))["worksheets"][0]
    assert w["visual_type"] == "combo"
    assert w["lipstick_overlap"] is False


def test_a_single_measure_dual_axis_is_not_an_overlay():
    # Nothing to overlap: one measure drawn on two axes is the lollipop / filled-line family, which
    # has its own routes. A guard that fires here would hijack them.
    w = parse_twb(_workbook(_lipstick_ws(
        "Same Measure", second="sum:Sales:qk")))["worksheets"][0]
    assert w["lipstick_overlap"] is False


def test_a_non_dual_two_measure_bar_chart_is_not_an_overlay():
    # No fold => no second axis => an ordinary clustered chart. Overlapping THAT would silently hide
    # one series behind the other.
    pair = "([federated.abc].[sum:Sales:qk] + [federated.abc].[sum:Profit:qk])"
    panes = ("<panes>"
             "<pane><mark class='Bar' /></pane>"
             "<pane id='1' y-axis-name='[federated.abc].[sum:Sales:qk]'><mark class='Bar' /></pane>"
             "<pane id='2' y-axis-name='[federated.abc].[sum:Profit:qk]'><mark class='Bar' /></pane>"
             "</panes>")
    ws = _combo_worksheet("No Fold", rows=pair, cols="[federated.abc].[none:Category:nk]",
                          panes=panes, deps_extra=_INST, style="")
    w = parse_twb(_workbook(ws))["worksheets"][0]
    assert w["lipstick_overlap"] is False
    assert w["visual_type"] == "column"


def test_the_overlay_emits_the_overlap_card():
    # THE EMITTED ARTIFACT, not just the parse flag: the layout Overlap card at 100% series spacing,
    # both measures on ONE shelf, and the source's shelf order preserved as the z-order.
    ir = parse_twb(_workbook(_lipstick_ws("Lipstick")))
    parts = emit_pbir(ir)
    vis = list(_visual_parts(parts).values())
    assert len(vis) == 1, "expected ONE overlaid visual, got %d" % len(vis)
    v = vis[0]["visual"]
    assert v["visualType"] == "clusteredColumnChart"

    layout = v["objects"]["layout"][0]["properties"]
    assert layout["clusteredGapOverlaps"]["expr"]["Literal"]["Value"] == "true"
    assert layout["clusteredGapSize"]["expr"]["Literal"]["Value"] == "100D"

    projs = v["query"]["queryState"]["Y"]["projections"]
    assert len(projs) == 2, "both measures must stay on ONE shelf"
    assert [p["queryRef"] for p in projs] == [
        "Sum(Orders.Sales_Amount)", "Sum(Orders.Profit)"], "shelf order IS the z-order"


def test_the_overlay_invents_no_transparency():
    # NO ENGINE-CHOSEN TRANSPARENCY. An earlier version made the FRONT series translucent on the
    # argument that nothing is ever drawn on top of it, so the back series could never be hidden.
    # Sound, and it lost at the render: a translucent series over an opaque one does not REVEAL the
    # one beneath, it BLENDS with it into a third colour that reads as a series which does not
    # exist. It also contradicted the source -- measured on a 16-sheet workbook, HALF the overlaid
    # sheets are fully opaque by the author's own choice.
    ir = parse_twb(_workbook(_lipstick_ws("NoAlpha")))
    v = list(_visual_parts(emit_pbir(ir)).values())[0]["visual"]
    bad = [o for o in v["objects"].get("dataPoint", [])
           if "fillTransparency" in (o.get("properties") or {})]
    assert not bad, "the source set no mark-transparency, so none may be emitted: %s" % bad


def test_the_overlay_carries_the_authors_own_transparency():
    # Tableau HAS this setting and the author already used it, so there is nothing for the engine to
    # choose. ``mark-transparency`` is an ALPHA BYTE, so 147/255 opacity is 42% transparency -- and
    # it lands on whichever series the author set it on, which is NOT always the front one.
    ws = _lipstick_ws("Authored").replace(
        "<pane id='1' y-axis-name='[federated.abc].[sum:Sales:qk]'><mark class='Bar' /></pane>",
        "<pane id='1' y-axis-name='[federated.abc].[sum:Sales:qk]'><mark class='Bar' />"
        "<style><style-rule element='mark'>"
        "<format attr='mark-transparency' value='147' /></style-rule></style></pane>")
    v = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0]["visual"]
    scoped = [(o["selector"]["metadata"],
               o["properties"]["fillTransparency"]["expr"]["Literal"]["Value"])
              for o in v["objects"]["dataPoint"]
              if o.get("selector") and "fillTransparency" in (o.get("properties") or {})]
    assert scoped == [("Sum(Orders.Sales_Amount)", "42D")], (
        "the author set 147/255 on the BACK series; expected 42%% there, got %s" % scoped)


def test_a_fully_opaque_source_pane_emits_no_transparency():
    # ``mark-transparency`` 255 is the attribute PRESENT and the mark OPAQUE. Treating "carries the
    # attribute" as "is translucent" would paint a 0% transparency card onto a chart the author drew
    # solid -- and it is how a sibling probe miscounted this very corpus.
    ws = _lipstick_ws("Opaque255").replace(
        "<pane id='1' y-axis-name='[federated.abc].[sum:Sales:qk]'><mark class='Bar' /></pane>",
        "<pane id='1' y-axis-name='[federated.abc].[sum:Sales:qk]'><mark class='Bar' />"
        "<style><style-rule element='mark'>"
        "<format attr='mark-transparency' value='255' /></style-rule></style></pane>")
    v = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0]["visual"]
    bad = [o for o in v["objects"].get("dataPoint", [])
           if "fillTransparency" in (o.get("properties") or {})]
    assert not bad, "alpha 255 is opaque, so nothing should be emitted: %s" % bad


def test_the_overlay_z_order_follows_shelf_order():
    # Z-ORDER IS PROJECTION ORDER. The two source variations differ ONLY in that order, so a rebuild
    # that normalised it would collapse them into one chart and silently reverse one of the two.
    ir = parse_twb(_workbook(_lipstick_ws(
        "Reversed", first="sum:Profit:qk", second="sum:Sales:qk")))
    v = list(_visual_parts(emit_pbir(ir)).values())[0]["visual"]
    projs = v["query"]["queryState"]["Y"]["projections"]
    assert [p["queryRef"] for p in projs] == ["Sum(Orders.Profit)", "Sum(Orders.Sales_Amount)"]


def test_the_overlay_entries_are_appended_to_dataPoint_not_assigned_over_it():
    # The lipstick entries are APPENDED to dataPoint, never assigned over it -- otherwise any richer
    # colour source that already populated it (an explicit member palette, a Measure-Names series)
    # is silently dropped, and the report still validates and still renders.
    #
    # Exercised at _visual_json directly rather than through a `.twb` fixture, deliberately: the flat
    # mark colour is the obvious co-producer and it is SUPPRESSED for a lipstick (per-pane colours
    # replace it), so no whole-workbook fixture can put two producers on this path any more. A test
    # that cannot observe its property is worse than no test -- it reports green forever.
    state = {
        "Category": {"projections": [{"queryRef": "Orders.Sub", "nativeQueryRef": "Sub"}]},
        "Y": {"projections": [
            {"queryRef": "Sum(Orders.A)", "nativeQueryRef": "A"},
            {"queryRef": "Sum(Orders.B)", "nativeQueryRef": "B"}]},
    }
    prior = [{"properties": {"fill": {"solid": {"color": {"expr": {
        "Literal": {"Value": "'#123456'"}}}}}}, "selector": {"metadata": "Sum(Orders.A)"}}]
    out = _visual_json(
        "v", "clusteredColumnChart", {"x": 0, "y": 0, "z": 0, "width": 10, "height": 10},
        state, data_point_objects=[dict(prior[0])],
        lipstick_overlap=True, lipstick_series_transparency=[None, 42])
    dp = out["visual"]["objects"]["dataPoint"]
    assert any((o.get("properties") or {}).get("fill") for o in dp), (
        "the pre-existing dataPoint entry was assigned over: %s" % dp)
    assert any("fillTransparency" in (o.get("properties") or {}) for o in dp), (
        "the overlay entry never landed: %s" % dp)
    assert len(dp) == 2, "expected the prior entry PLUS the overlay entry, got %s" % dp


def test_an_overlay_is_not_fanned_into_a_measure_trellis():
    # A dual axis is ONE overlaid pane. The trellis guard reads the ws-dict ``dual_axis`` field, so a
    # horizontal overlay whose field was mis-read came back as N side-by-side charts: measured, 8
    # horizontal sheets became 16 visuals.
    ir = parse_twb(_workbook(_lipstick_ws("H Overlay", horizontal=True)))
    vis = _visual_parts(emit_pbir(ir))
    assert len(vis) == 1, "a dual axis must stay ONE visual, got %d" % len(vis)
    assert list(vis.values())[0]["visual"]["visualType"] == "clusteredBarChart"

def test_an_overlay_colours_each_series_from_its_own_pane():
    # Tableau colours each overlaid series on ITS OWN PANE. Collapsing that to one worksheet-wide
    # colour painted both bars the same orange, leaving transparency as the only separator -- caught
    # at the render, invisible to every structural check.
    ws = _lipstick_ws("Two Colours")
    ws = ws.replace(
        "<pane id='2' y-axis-name='[federated.abc].[sum:Profit:qk]'><mark class='Bar' /></pane>",
        "<pane id='2' y-axis-name='[federated.abc].[sum:Profit:qk]'><mark class='Bar' />"
        "<style><style-rule element='mark'>"
        "<format attr='mark-color' value='#f28e2b' /></style-rule></style></pane>")
    v = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0]["visual"]
    fills = {}
    for o in v["objects"]["dataPoint"]:
        sel = (o.get("selector") or {}).get("metadata")
        f = (o.get("properties") or {}).get("fill")
        if sel and f:
            fills[sel] = f["solid"]["color"]["expr"]["Literal"]["Value"]
    assert fills.get("Sum(Orders.Profit)") == "'#f28e2b'", (
        "the pane's own mark colour must reach that series: %s" % fills)
    assert len(set(fills.values())) == len(fills), (
        "two overlaid series must not share a colour: %s" % fills)


def test_an_overlay_never_leaves_two_series_the_same_colour():
    # THE PALETTE COLLISION. Power BI colours an unset series by its POSITION in the theme palette,
    # and the emitted Tableau palette is the same list the author picked from -- so setting series 0
    # to #F28E2B (the palette's SECOND entry) made series 1 default to that exact colour and both
    # overlapping bars rendered orange. Every series is therefore coloured explicitly once any of
    # them is, filling gaps from the palette skipping colours already taken.
    ws = _lipstick_ws("Collision").replace(
        "<pane id='1' y-axis-name='[federated.abc].[sum:Sales:qk]'><mark class='Bar' /></pane>",
        "<pane id='1' y-axis-name='[federated.abc].[sum:Sales:qk]'><mark class='Bar' />"
        "<style><style-rule element='mark'>"
        "<format attr='mark-color' value='#f28e2b' /></style-rule></style></pane>")
    v = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0]["visual"]
    fills = [(o["selector"]["metadata"],
              o["properties"]["fill"]["solid"]["color"]["expr"]["Literal"]["Value"])
             for o in v["objects"]["dataPoint"]
             if o.get("selector") and "fill" in (o.get("properties") or {})]
    assert len(fills) == 2, "both series must carry an explicit fill, got %s" % fills
    assert fills[0][1] == "'#f28e2b'"
    assert fills[1][1] != fills[0][1], "series 1 collided with the explicit colour: %s" % fills


def test_an_uncoloured_overlay_keeps_the_theme_colours():
    # No pane colour anywhere => nothing is forced, so the theme still supplies BOTH series. Emitting
    # explicit fills here would silently override a report theme nobody asked us to override.
    v = list(_visual_parts(emit_pbir(parse_twb(_workbook(_lipstick_ws("Plain"))))).values())[0]["visual"]
    dp = v["objects"].get("dataPoint", [])
    fills = [o for o in dp if "fill" in (o.get("properties") or {})]
    assert not fills, "no pane colour was set, so no fill should be emitted: %s" % fills
    layout = v["objects"]["layout"][0]["properties"]
    assert layout["clusteredGapOverlaps"]["expr"]["Literal"]["Value"] == "true", (
        "the overlap card must not depend on any colour being present")

def test_a_horizontal_overlay_carries_the_authors_transparency():
    # The per-pane readers must look at the shelf the measures ACTUALLY sit on. A measures-on-Cols
    # sheet writes ``x-axis-name`` panes, so a y-only read finds nothing and silently drops both the
    # author's colour and the author's transparency on every horizontal overlay -- the same blind
    # spot that made the ws-dict ``dual_axis`` field report False for all 8 horizontal sheets.
    ws = _lipstick_ws("H Alpha", horizontal=True).replace(
        "<pane id='1' x-axis-name='[federated.abc].[sum:Sales:qk]'><mark class='Bar' /></pane>",
        "<pane id='1' x-axis-name='[federated.abc].[sum:Sales:qk]'><mark class='Bar' />"
        "<style><style-rule element='mark'>"
        "<format attr='mark-transparency' value='147' />"
        "<format attr='mark-color' value='#f28e2b' /></style-rule></style></pane>")
    v = list(_visual_parts(emit_pbir(parse_twb(_workbook(ws)))).values())[0]["visual"]
    assert v["visualType"] == "clusteredBarChart"
    got = {}
    for o in v["objects"].get("dataPoint", []):
        sel = (o.get("selector") or {}).get("metadata")
        props = o.get("properties") or {}
        if sel and "fillTransparency" in props:
            got[sel] = props["fillTransparency"]["expr"]["Literal"]["Value"]
    assert got == {"Sum(Orders.Sales_Amount)": "42D"}, (
        "the author's alpha must survive on a HORIZONTAL overlay: %s" % got)

# --- width substitution: Power BI has no per-series bar width, so a source that separated its
# --- overlaid series by mark SIZE loses its entire separation mechanism in translation.

def _sized_lipstick(name, back_size=None, front_size=None, back_alpha=None, front_alpha=None):
    """A dual-axis Bar+Bar sheet with per-pane size/alpha on either overlaid series."""
    def style(size, alpha):
        parts = []
        if size is not None:
            parts.append("<format attr='size' value='%s' />" % size)
        if alpha is not None:
            parts.append("<format attr='mark-transparency' value='%s' />" % alpha)
        if not parts:
            return ""
        return ("<style><style-rule element='mark'>" + "".join(parts) + "</style-rule></style>")
    ws = _lipstick_ws(name)
    ws = ws.replace(
        "<pane id='1' y-axis-name='[federated.abc].[sum:Sales:qk]'><mark class='Bar' /></pane>",
        "<pane id='1' y-axis-name='[federated.abc].[sum:Sales:qk]'><mark class='Bar' />"
        + style(back_size, back_alpha) + "</pane>")
    ws = ws.replace(
        "<pane id='2' y-axis-name='[federated.abc].[sum:Profit:qk]'><mark class='Bar' /></pane>",
        "<pane id='2' y-axis-name='[federated.abc].[sum:Profit:qk]'><mark class='Bar' />"
        + style(front_size, front_alpha) + "</pane>")
    return parse_twb(_workbook(ws))["worksheets"][0]


def test_a_width_difference_lightens_the_WIDER_series():
    # The classic lipstick: a broad bar with a narrow one inside it, both opaque. Power BI draws
    # both at the same width, so the front simply covers the back and the author's whole separation
    # mechanism is gone. Lightening the wider one is the closest available stand-in.
    w = _sized_lipstick("Wide back", back_size=1.74, front_size=0.83)
    assert w["lipstick_series_transparency"] == [42, None], w["lipstick_series_transparency"]


def test_the_width_substitute_follows_the_WIDTH_not_the_position():
    # It is the WIDER series that gets lightened, wherever it sits. Keying on front/back instead
    # would lighten the narrow bar and leave the broad one solid -- the inverse of the source.
    w = _sized_lipstick("Wide front", back_size=0.81, front_size=1.38)
    assert w["lipstick_series_transparency"] == [None, 42], w["lipstick_series_transparency"]


def test_the_authors_own_transparency_beats_the_width_substitute():
    # Precedence. The author set BOTH a width difference and a transparency; the transparency is an
    # explicit choice and the substitute exists only to stand in for what cannot be drawn.
    w = _sized_lipstick("Both", back_size=1.67, front_size=1.32, back_alpha=162)
    assert w["lipstick_series_transparency"] == [36, None], w["lipstick_series_transparency"]


def test_equal_widths_are_not_a_width_difference():
    # Nothing to substitute for -- the source drew both series the same width on purpose.
    w = _sized_lipstick("Equal", back_size=1.38, front_size=1.38)
    assert w["lipstick_series_transparency"] == [], w["lipstick_series_transparency"]


def test_one_declared_size_is_not_a_width_difference():
    # An UNDECLARED size is Tableau's default and says nothing about intent, so comparing it
    # against a declared one would manufacture a width gap the author never expressed. Same rule
    # _has_oversized_second_pane already applies to the lollipop's head-vs-stick signal.
    w = _sized_lipstick("Half", back_size=0.93)
    assert w["lipstick_series_transparency"] == [], w["lipstick_series_transparency"]


def test_the_width_substitution_is_disclosed_as_the_engines_own():
    # The substitute is drawn from the range the author used elsewhere, so a derived 42 is
    # INDISTINGUISHABLE in the artifact from an authored 42 (alpha 147). Which of the two it is
    # changes what a reader should do about it, so the note has to say.
    sub = _sized_lipstick("Derived", back_size=1.74, front_size=0.83)
    assert "engine's substitution" in (sub["fidelity_note"] or ""), sub["fidelity_note"]

    authored = _sized_lipstick("Authored", back_alpha=147)
    assert authored["lipstick_series_transparency"] == [42, None]
    assert "engine's substitution" not in (authored["fidelity_note"] or ""), (
        "an authored transparency must NOT be reported as the engine's: %s"
        % authored["fidelity_note"])

# --- N dual-axis PAIRS on one shelf: a trellis of OVERLAYS, not a fan of single measures -------

def _multi_pair_ws(name, pairs=3, fold_all=True):
    """A measures-on-Cols sheet with `pairs` folded Bar+Bar pairs -- Tableau's "several overlaid
    panes side by side" shape, e.g. 0088 'Service Provider Details' (6 pills, 3 folds)."""
    insts, deps, panes, folds = [], "", "", ""
    for p in range(pairs):
        a, b = "sum:M%dA:qk" % p, "sum:M%dB:qk" % p
        insts += [a, b]
        for col, inst in (("M%dA" % p, a), ("M%dB" % p, b)):
            # BOTH halves are needed: the <column> declares the field to the datasource (without it
            # the pill cannot resolve and the whole sheet comes back "unsupported"), the
            # <column-instance> names the aggregated pill the shelf references.
            deps += ("<column caption='%s' datatype='real' name='[%s]' role='measure' "
                     "type='quantitative' />" % (col, col))
            deps += ("<column-instance column='[%s]' derivation='Sum' name='[%s]' pivot='key' "
                     "type='quantitative' />" % (col, inst))
        panes += ("<pane x-axis-name='[federated.abc].[%s]'><mark class='Bar' /></pane>"
                  "<pane x-axis-name='[federated.abc].[%s]'><mark class='Bar' /></pane>" % (a, b))
        if fold_all:
            folds += ("<style-rule element='axis'><encoding attr='space' class='0' "
                      "field='[federated.abc].[%s]' field-type='quantitative' fold='true' "
                      "scope='cols' synchronized='true' type='space' /></style-rule>" % b)
    cols = "(" + " + ".join("[federated.abc].[%s]" % i for i in insts) + ")"
    return _combo_worksheet(
        name,
        rows="[federated.abc].[none:Category:nk]",
        cols=cols,
        panes="<panes><pane><mark class='Bar' /></pane>" + panes + "</panes>",
        deps_extra=_INST + deps,
        style="<style>" + folds + "</style>")


def test_several_dual_axis_pairs_become_one_overlay_per_PAIR():
    # THE 0088 DEFECT. `_pane_mark_map` reduces the fold structure to "is the whole sheet ONE
    # overlaid pane", which is binary: six pills with three folds gives rectangles=3, the `<= 1`
    # gate says "not a dual axis", and the measure trellis then fans one chart per MEASURE. Measured
    # on 'Service Provider Details': SIX single-measure charts where Tableau draws THREE overlaid
    # pairs.
    ir = parse_twb(_workbook(_multi_pair_ws("Three Pairs")))
    w = ir["worksheets"][0]
    assert w["fold_groups"] == [[0, 1], [2, 3], [4, 5]], w["fold_groups"]

    vis = list(_visual_parts(emit_pbir(ir)).values())
    charts = [v for v in vis if v["visual"]["visualType"] in
              ("clusteredBarChart", "clusteredColumnChart")]
    assert len(charts) == 3, "expected 3 overlaid bands, got %d" % len(charts)
    for c in charts:
        ys = [p["nativeQueryRef"] for p in c["visual"]["query"]["queryState"]["Y"]["projections"]
              if not p.get("hidden")]
        assert len(ys) == 2, "each band must keep its PAIR on one shelf: %s" % ys
        layout = c["visual"]["objects"]["layout"][0]["properties"]
        assert layout["clusteredGapOverlaps"]["expr"]["Literal"]["Value"] == "true", (
            "an overlaid band must carry the Overlap card")


def test_an_unfolded_multi_measure_shelf_still_fans_per_measure():
    # The guard against over-collapsing. No fold => every pill is its own rectangle => the trellis
    # behaves exactly as it did, one band per measure.
    ir = parse_twb(_workbook(_multi_pair_ws("No Folds", pairs=3, fold_all=False)))
    w = ir["worksheets"][0]
    assert w["fold_groups"] == [], "no fold means no grouping: %s" % w["fold_groups"]
    charts = [v for v in _visual_parts(emit_pbir(ir)).values()
              if v["visual"]["visualType"] in ("clusteredBarChart", "clusteredColumnChart")]
    assert len(charts) == 6, "expected 6 single-measure bands, got %d" % len(charts)


def test_a_fold_group_pairs_with_the_pill_BEFORE_it():
    # Tableau folds a secondary axis onto the one preceding it, so the grouping is positional. A
    # rule that paired forwards would put every measure in the wrong band while still producing the
    # right NUMBER of bands -- the count would look correct and every chart would be wrong.
    ir = parse_twb(_workbook(_multi_pair_ws("Two Pairs", pairs=2)))
    charts = [v for v in _visual_parts(emit_pbir(ir)).values()
              if v["visual"]["visualType"] in ("clusteredBarChart", "clusteredColumnChart")]
    got = [[p["nativeQueryRef"] for p in c["visual"]["query"]["queryState"]["Y"]["projections"]
            if not p.get("hidden")] for c in charts]
    got.sort()
    assert got == [["Sum of M0A", "Sum of M0B"], ["Sum of M1A", "Sum of M1B"]], got


def test_the_trellis_band_count_drives_the_geometry():
    # Bands are RECTANGLES, so the strip is divided into 3 slots (+1 gutter), not 6. Fanning per
    # measure while grouping per pair would overlap the bands on top of each other.
    ir = parse_twb(_workbook(_multi_pair_ws("Geometry")))
    parts = _visual_parts(emit_pbir(ir))
    charts = [(k, v) for k, v in parts.items() if v["visual"]["visualType"] in
              ("clusteredBarChart", "clusteredColumnChart")]
    xs = sorted(round(v["position"]["x"]) for _k, v in charts)
    assert len(set(xs)) == 3, "three bands must occupy three distinct x slots: %s" % xs
    widths = [round(v["position"]["width"]) for _k, v in charts]
    assert all(wd > 0 for wd in widths), widths


def test_grouped_series_on_axis_emits_clustered_bar_and_nonnull_measure_filter():
    from twb_to_pbir import _applied_filter_config_for, _is_grouped_series_bar, _pbir_vtype
    # Nested rows [Category] / [Region] with Color = [Region] renders side-by-side grouped bars
    # in Tableau -> clusteredBarChart (not stacked barChart). Color-only Series stays stacked.
    ws_grouped = {
        "visual_type": "bar",
        "rows": [
            {"kind": "category", "entity": "Orders", "property": "Category", "caption": "Category", "binding": "column"},
            {"kind": "category", "entity": "Orders", "property": "Region", "caption": "Region", "binding": "column"},
        ],
        "cols": [],
    }
    ws_stacked = {
        "visual_type": "bar",
        "rows": [{"kind": "category", "entity": "Orders", "property": "Category", "caption": "Category", "binding": "column"}],
        "cols": [],
    }
    state = {
        "Category": {"projections": [{"field": {"Column": {"Expression": {"SourceRef": {"Entity": "Orders"}}, "Property": "Category"}}}]},
        "Series": {"projections": [{"field": {"Column": {"Expression": {"SourceRef": {"Entity": "Orders"}}, "Property": "Region"}}}]},
        "Y": {"projections": [{"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}}, "Property": "Sales"}}}]},
    }
    assert _pbir_vtype("bar", state, grouped_series=_is_grouped_series_bar(ws_grouped, state, None, None)) == "clusteredBarChart"
    assert _pbir_vtype("bar", state, grouped_series=_is_grouped_series_bar(ws_stacked, state, None, None)) == "barChart"
    # Non-null measure filter emits an Advanced Not(Equal(Measure, null)) container.
    fc = _applied_filter_config_for(
        {"name": "Efficacy", "filters": [], "non_null_measure_filters": [
            {"entity": "_Measures", "property": "% Change in Score", "caption": "% Change in Score"}]},
        set(), None, None, [],
    )
    assert fc and len(fc["filters"]) == 1
    f0 = fc["filters"][0]
    assert f0["name"].startswith("wsfilter-nonnull")
    assert f0["type"] == "Advanced"
    assert f0["field"]["Measure"]["Property"] == "% Change in Score"
    assert f0["filter"]["Where"][0]["Condition"]["Not"]["Expression"]["Comparison"]["Right"]["Literal"]["Value"] == "null"


def test_collapsed_zero_width_swap_partner_is_paired_not_leaked_as_standalone_tab():
    from twb_to_pbir import _collect_dashboard_swap_pairs
    # A w=0 sheet-swap partner inside a dashboard layout container pairs with its adjacent visible
    # partner (producing a dashboard_swap_pairs descriptor) and is marked placed so it never leaks
    # as an orphaned standalone tab.
    db = {
        "name": "Service Delivery",
        "zones": [{"worksheet": "Qty vs PY KPI", "zone_id": "1", "x": 1000, "y": 2000, "w": 20000, "h": 14000}],
        "collapsed_zones": [{"worksheet": "Qty vs Goal KPI", "zone_id": "2", "x": 21000, "y": 2000, "w": 0, "h": 14000}],
    }
    swaps = [{
        "param_id": "Parameter 8",
        "param_caption": "Show vs PY or Goal",
        "dashboard": "Service Delivery",
        "assignments": [
            {"worksheet": "Qty vs PY KPI", "shown_for": [{"value": "1", "alias": "PY"}]},
            {"worksheet": "Qty vs Goal KPI", "shown_for": [{"value": "2", "alias": "Goal"}]},
        ],
    }]
    ws_by_name = {
        "Qty vs PY KPI": {
            "name": "Qty vs PY KPI", "visual_type": "card", "rows": [], "cols": [],
            "encodings": {"color": None, "label": None, "detail": None, "size": None, "tooltip": None,
                          "label_fields": [{"caption": "CY", "entity": "_Measures", "property": "CY", "binding": "measure", "aggregation": None, "kind": "value"}]},
            "filters": [],
        },
        "Qty vs Goal KPI": {
            "name": "Qty vs Goal KPI", "visual_type": "card", "rows": [], "cols": [],
            "encodings": {"color": None, "label": None, "detail": None, "size": None, "tooltip": None,
                          "label_fields": [{"caption": "Goal", "entity": "_Measures", "property": "Goal", "binding": "measure", "aggregation": None, "kind": "value"}]},
            "filters": [],
        },
    }
    # Without param_values -> collapsed sheet is NOT silently discarded (remains unplaced).
    placed_unbound = {"Qty vs PY KPI"}
    assert _collect_dashboard_swap_pairs(
        db, "page-sd", swaps, ws_by_name, {"Qty vs PY KPI": ["v-kpi"]},
        placed_unbound, set(), None, None, None) == []
    assert "Qty vs Goal KPI" not in placed_unbound

    # With bound param_values and matching equal-slot card shape -> paired and placed.
    placed = {"Qty vs PY KPI"}
    pairs = _collect_dashboard_swap_pairs(
        db, "page-sd", swaps, ws_by_name, {"Qty vs PY KPI": ["v-kpi"]},
        placed, set(), None, None, None,
        param_values={"parameter 8": {"table": "Show", "measure": "Show Value"}})
    assert len(pairs) == 1
    assert pairs[0]["active_ws"] == "Qty vs PY KPI"
    assert pairs[0]["collapsed_ws"] == "Qty vs Goal KPI"
    assert pairs[0]["active_val"] == "1" and pairs[0]["collapsed_val"] == "2"
    assert pairs[0]["active_label"] == "PY" and pairs[0]["collapsed_label"] == "Goal"
    assert "Qty vs Goal KPI" in placed


def test_dense_dashboard_plan_scales_uniformly_preserving_fixed_vs_flex_ratios():
    from twb_to_pbir import _dense_dash_scale, _scale_layout_plan
    assert _dense_dash_scale({"w": 1366, "h": 768}, density=5) == 1.0
    assert 1.1 <= _dense_dash_scale({"w": 1366, "h": 768}, density=12) <= 1.25
    assert _dense_dash_scale({"w": 1920, "h": 1080}, density=20) == 1.0
    plan = {"page": (1366.0, 768.0), "rects": {"a": (0.0, 0.0, 200.0, 100.0), "b": (200.0, 0.0, 400.0, 100.0)}}
    scaled = _scale_layout_plan(plan, 1.16)
    assert scaled["page"] == (round(1366.0 * 1.16, 2), round(768.0 * 1.16, 2))
    # Relative proportions between fixed and flex siblings stay exact (1:2).
    assert abs((scaled["rects"]["b"][2] / scaled["rects"]["a"][2]) - 2.0) < 1e-3


def test_customized_kpi_uses_horizontal_card_visual_and_coastline_map_bounds_bubbles():
    from twb_to_pbir import (
        VT_CARD, VT_MAP, _azure_map_objects, _compact_card_chrome,
        _pbir_vtype, _worksheet_map_style_raw,
    )
    import xml.etree.ElementTree as ET
    state = {"Values": {"projections": [
        {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}}, "Property": "Current Year Quantity"}}, "nativeQueryRef": "Sum of Current Year Quantity"},
        {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}}, "Property": "Diff%"}}, "nativeQueryRef": "Quantity Difference vs Previous Year%"},
        {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}}, "Property": "PY"}}, "nativeQueryRef": "Sum of Previous Year Quantity"},
    ]}}
    assert _pbir_vtype(VT_CARD, state) == "multiRowCard"
    assert _pbir_vtype(VT_CARD, state, customized_kpi=True) == "cardVisual"
    vis = {
        "visualType": "cardVisual",
        "query": {"queryState": {"Data": state["Values"]}},
        "objects": {}, "visualContainerObjects": {},
    }
    _compact_card_chrome(vis)
    assert vis["objects"]["layout"][0]["properties"]["orientation"]["expr"]["Literal"]["Value"] == "'0'"
    assert [p.get("displayName") for p in vis["query"]["queryState"]["Data"]["projections"]] == [
        "Current Year", "vs PY %", "Previous Year"]
    ws_el = ET.fromstring(
        "<worksheet name='M'><table><style><style-rule element='map-layer'>"
        "<format attr='enabled' id='Coastline' value='true' /></style-rule></style></table></worksheet>"
    )
    assert _worksheet_map_style_raw(ws_el) == "light"
    objs = _azure_map_objects({"name": "M", "map_style_raw": "light"}, VT_MAP)
    assert objs["mapControls"][0]["properties"]["defaultStyle"]["expr"]["Literal"]["Value"] == "'grayscale_light'"
    assert objs["bubbleLayer"][0]["properties"]["minBubbleRadius"]["expr"]["Literal"]["Value"] == "4L"
    assert objs["bubbleLayer"][0]["properties"]["maxRadius"]["expr"]["Literal"]["Value"] == "14L"


def test_exclude_null_worksheet_filter_emits_nonblank_visual_filter():
    from twb_to_pbir import _applied_filter_config_for
    ws = {
        "name": "Counts",
        "filters": [{
            "entity": "Services", "property": "ServiceName", "binding": "column",
            "caption": "ServiceName", "datatype": "string",
            "selection": {"mode": "exclude", "values": ["%null%"]},
        }],
    }
    fc = _applied_filter_config_for(ws, set(), None, None, [])
    assert fc and len(fc["filters"]) == 1
    cond = fc["filters"][0]["filter"]["Where"][0]["Condition"]
    assert cond["Not"]["Expression"]["In"]["Values"] == [[{"Literal": {"Value": "null"}}]]


def test_wave5_kpi_white_fill_and_trellis_unrounded_labels():
    from twb_to_pbir import _card_label_objects, _compact_card_chrome
    objs = _card_label_objects({"card_label_colors": {"value_color": "#ac145a"}}, "cardVisual", multi_kpi_count=3)
    assert objs["value"][0]["properties"]["fontSize"]["expr"]["Literal"]["Value"] == "20D"
    assert objs["label"][0]["properties"]["fontSize"]["expr"]["Literal"]["Value"] == "10D"
    vis = {
        "visualType": "cardVisual",
        "query": {"queryState": {"Data": {"projections": [
            {"nativeQueryRef": "A"}, {"nativeQueryRef": "B"},
        ]}}},
        "objects": {}, "visualContainerObjects": {},
    }
    _compact_card_chrome(vis)
    fc = vis["objects"]["fillCustom"][0]["properties"]
    assert fc["show"]["expr"]["Literal"]["Value"] == "true"
    assert fc["transparency"]["expr"]["Literal"]["Value"] == "100D"
    assert vis["objects"]["cardCalloutArea"][0]["properties"]["show"]["expr"]["Literal"]["Value"] == "false"


def test_2404_trellis_pane_series_row_sync_and_hidden_tooltip_pages():
    from twb_to_pbir import _emit_measure_trellis, parse_twb, emit_pbir, VT_BAR

    # 1. Per-pane categorical color encoding turns Band 0 into a stacked barChart with Series +
    # totalLabels, while all horizontal trellis bands share sibling measures in Tooltips +
    # deterministic Category ASC secondary sort tie-breaker.
    ws = {
        "name": "Engagements by Dimension",
        "visual_type": VT_BAR,
        "rows": [], "cols": [],
        "encodings": {},
        "pane_color_by_key": {
            "count of engagements": {
                "entity": "PE", "property": "Stage", "binding": "column",
                "caption": "Stage", "kind": "category",
            },
        },
        "color_map": {"Active": "#00A39A", "Completed": "#6F2B8B"},
        "sort": {
            "field": {"entity": "_Measures", "property": "SortBy", "binding": "measure", "caption": "SortBy"},
            "direction": "Descending",
        },
        "data_labels": {"raw_values": [True]},
    }
    measures = [
        {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}}, "Property": "Count of Engagements"}},
         "queryRef": "_Measures.Count of Engagements", "nativeQueryRef": "Count of Engagements"},
        {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}}, "Property": "Avg Days"}},
         "queryRef": "_Measures.Avg Days", "nativeQueryRef": "Avg Days"},
    ]
    state = {
        "Category": {"projections": [{
            "field": {"Column": {"Expression": {"SourceRef": {"Entity": "User"}}, "Property": "Name"}},
            "queryRef": "User.Name", "nativeQueryRef": "Name",
        }]},
        "Y": {"projections": measures},
    }
    sort_def = {"sort": [{
        "field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}}, "Property": "SortBy"}},
        "direction": "Descending",
    }], "isDefaultSort": False}
    visuals, _ = _emit_measure_trellis(
        ws, state, measures, 0, 0, 900, 300, 0, "p1", "Staff Capacity",
        None, None, "v-eng", sort_def, None, None, [],
    )
    assert len(visuals) == 2
    v0, v1 = visuals[0]["visual"], visuals[1]["visual"]
    assert v0["visualType"] == "barChart"
    assert v0["query"]["queryState"]["Series"]["projections"][0]["queryRef"] == "PE.Stage"
    assert v0["objects"]["totals"][0]["properties"]["show"]["expr"]["Literal"]["Value"] == "true"
    assert v1["visualType"] == "clusteredBarChart"
    # Sibling measures synced into Tooltips on both bands; single-key sortDefinition preserved
    # (multi-key sort breaks Power BI bar charts and Field Parameter Category axes).
    tt0 = {p["queryRef"] for p in v0["query"]["queryState"]["Tooltips"]["projections"]}
    tt1 = {p["queryRef"] for p in v1["query"]["queryState"]["Tooltips"]["projections"]}
    assert "_Measures.Avg Days" in tt0
    assert "_Measures.Count of Engagements" in tt1
    assert len(v0["query"]["sortDefinition"]["sort"]) == 1

    # 2. Standalone viz-in-tooltip helper sheets emit HiddenInViewMode on page.json while
    # dashboard pages remain visible.
    twb = """<workbook>
      <datasources>
        <datasource name="fed.1" caption="Sales">
          <column name="[Region]" datatype="string" role="dimension"/>
          <column name="[Sales]" datatype="real" role="measure"/>
        </datasource>
      </datasources>
      <worksheets>
        <worksheet name="Main">
          <table>
            <view>
              <datasource-dependencies datasource="fed.1">
                <column datatype="string" name="[Region]" role="dimension"/>
                <column datatype="real" name="[Sales]" role="measure"/>
                <column-instance column="[Region]" derivation="None" name="[none:Region:nk]"/>
                <column-instance column="[Sales]" derivation="Sum" name="[sum:Sales:qk]"/>
              </datasource-dependencies>
            </view>
            <panes><pane>
              <mark class="Bar"/>
              <customized-tooltip><formatted-text><run>&lt;Sheet name="Popup Helper" maxwidth="300" maxheight="300"&gt;</run></formatted-text></customized-tooltip>
            </pane></panes>
            <rows>[fed.1].[none:Region:nk]</rows>
            <cols>[fed.1].[sum:Sales:qk]</cols>
          </table>
        </worksheet>
        <worksheet name="Popup Helper">
          <table>
            <view>
              <datasource-dependencies datasource="fed.1">
                <column datatype="string" name="[Region]" role="dimension"/>
                <column datatype="real" name="[Sales]" role="measure"/>
                <column-instance column="[Region]" derivation="None" name="[none:Region:nk]"/>
                <column-instance column="[Sales]" derivation="Sum" name="[sum:Sales:qk]"/>
              </datasource-dependencies>
            </view>
            <panes><pane><mark class="Bar"/></pane></panes>
            <rows>[fed.1].[none:Region:nk]</rows>
            <cols>[fed.1].[sum:Sales:qk]</cols>
          </table>
        </worksheet>
      </worksheets>
      <dashboards>
        <dashboard name="Exec">
          <size maxheight="800" maxwidth="1200" minheight="800" minwidth="1200"/>
          <zones><zone id="1" x="0" y="0" w="100000" h="100000"><zone id="2" name="Main" x="0" y="0" w="100000" h="100000"/></zone></zones>
        </dashboard>
      </dashboards>
    </workbook>"""
    ir = parse_twb(twb)
    assert "Popup Helper" in ir["viz_in_tooltip_sheets"]
    parts = emit_pbir(ir)
    pages = {json.loads(v)["displayName"]: json.loads(v)
             for k, v in parts.items() if k.endswith("/page.json")}
    assert pages["Exec"].get("visibility") is None
    assert pages["Popup Helper"].get("visibility") == "HiddenInViewMode"


def test_2405_matrix_subtotals_contrast_lipstick_labels_deoverlap_and_legend_strip():
    from twb_to_pbir import (
        _grid_font_objects, _conditional_format, _deoverlap_captions,
        _visual_json, _text_object_textbox_visual, _legend_only_textbox_visual,
        _compact_card_chrome, VT_MATRIX, _Z_CAPTION,
    )

    # 1. pivotTable explicitly disables rowSubtotals/columnSubtotals when Tableau has none.
    fo = _grid_font_objects({"visual_type": VT_MATRIX, "shelf_totals": {"rows": False, "cols": False}})
    st = fo["subTotals"][0]["properties"]
    assert st["rowSubtotals"]["expr"]["Literal"]["Value"] == "false"
    assert st["columnSubtotals"]["expr"]["Literal"]["Value"] == "false"

    # 2. Dark sequential heatmap pairs a contrasting white-at-max fontColor FillRule.
    ws_hm = {
        "name": "Program Mix", "visual_type": VT_MATRIX,
        "color_gradient": {"palette_type": "ordered-sequential", "center": None, "colors": ["#f8f0f4", "#ac145a"], "is_table_calc": False},
        "encodings": {
            "color": {"entity": "T", "property": "C", "binding": "aggregation", "aggregation": "CountD", "kind": "value", "caption": "Clients"},
            "label": None,
        },
    }
    proj = {"field": {"Aggregation": {"Expression": {"Column": {"Expression": {"SourceRef": {"Entity": "T"}}, "Property": "C"}}, "Function": 2}},
            "queryRef": "CountD(T.C)", "nativeQueryRef": "Clients"}
    vo, fact = _conditional_format(ws_hm, {"Values": {"projections": [proj]}}, None, None, [])
    assert fact["status"] == "emitted"
    assert "fontColor" in vo[0]["properties"]

    # 3. _deoverlap_captions never teleports a caption hundreds of pixels across unrelated charts.
    top_chart = {"name": "top", "position": {"x": 200.0, "y": 220.0, "width": 300.0, "height": 240.0, "z": 0}}
    bottom_mat = {"name": "mat", "position": {"x": 0.0, "y": 540.0, "width": 800.0, "height": 300.0, "z": 0}}
    cap = {"name": "cap", "position": {"x": 240.0, "y": 580.0, "width": 220.0, "height": 35.0, "z": _Z_CAPTION}}
    _deoverlap_captions([top_chart, bottom_mat, cap], 1000.0, 900.0)
    assert cap["position"]["y"] >= 460.0  # stays near bottom_mat, never jumps above top_chart (y~178)

    # 4. Lipstick dual-axis bars hide the background series' data label and put foreground OutsideEnd.
    lip_state = {
        "Category": {"projections": [{"field": {"Column": {"Expression": {"SourceRef": {"Entity": "T"}}, "Property": "Name"}}, "queryRef": "T.Name", "nativeQueryRef": "Name"}]},
        "Y": {"projections": [
            {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}}, "Property": "PY"}}, "queryRef": "_Measures.PY", "nativeQueryRef": "PY"},
            {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}}, "Property": "CY"}}, "queryRef": "_Measures.CY", "nativeQueryRef": "CY"},
        ]},
    }
    v_lip = _visual_json(
        "v-lip", "clusteredBarChart", {"x": 0, "y": 0, "width": 300, "height": 200, "z": 0},
        lip_state, None,
        label_objects=[{"properties": {"show": {"expr": {"Literal": {"Value": "true"}}}}}],
        lipstick_overlap=True,
    )
    lbls = v_lip["visual"]["objects"]["labels"]
    assert lbls[0]["properties"]["labelPosition"]["expr"]["Literal"]["Value"] == "'OutsideEnd'"
    assert any(e.get("selector", {}).get("metadata") == "_Measures.PY"
               and e["properties"]["show"]["expr"]["Literal"]["Value"] == "false" for e in lbls[1:])

    # 5. Narrow single-line bold header auto-fits font size so it never clips line 2.
    tb = _text_object_textbox_visual(
        "hdr", {"x": 419.0, "y": 517.0, "width": 218.7, "height": 39.5, "z": 0},
        {"text": "Program Engagement Stage\n", "font_size": 12, "bold": True},
    )
    fs = tb["visual"]["objects"]["general"][0]["properties"]["paragraphs"][0]["textRuns"][0]["textStyle"]["fontSize"]
    assert float(fs.replace("pt", "")) < 12.0

    # 6. Legend-only worksheet emits a horizontal colored bullet strip skipping %null%.
    ws_leg = {
        "name": "Stage Legend",
        "mark_colors": {"members": [
            {"value": "Active", "color": "#00b2a9"},
            {"value": "Completed", "color": "#751b89"},
            {"value": "%null%", "color": "#59a14f"},
        ]},
        "encodings": {"color": {"kind": "category"}, "label": {"kind": "category"}},
    }
    leg = _legend_only_textbox_visual(ws_leg, {"x": 0, "y": 90000, "w": 100000, "h": 5000}, 1000, 800, "v-leg")
    assert leg is not None
    runs = leg["visual"]["objects"]["general"][0]["properties"]["paragraphs"][0]["textRuns"]
    txt = "".join(r["value"] for r in runs)
    assert "Active" in txt and "Completed" in txt and "%null%" not in txt

    # 7. Vertical multi-KPI cardVisual uses orientation '1' (Single Column).
    v_card = {
        "visualType": "cardVisual",
        "query": {"queryState": {"Data": {"projections": [
            {"nativeQueryRef": "Clients"}, {"nativeQueryRef": "Avg Programs"}, {"nativeQueryRef": "Avg Days"},
        ]}}},
        "objects": {}, "visualContainerObjects": {},
    }
    _compact_card_chrome(v_card, vertical_kpi=True)
    assert v_card["objects"]["layout"][0]["properties"]["orientation"]["expr"]["Literal"]["Value"] == "'1'"


def test_2406_fill_rule_literal_strategy_lint_refit_after_trim_and_param_single_select():
    from twb_to_pbir import (
        _conditional_format, _refit_bold_header_textbox, _text_object_textbox_visual,
        VT_MATRIX,
    )
    import pbir_lint

    # 1. Dark heatmap fontColor FillRule uses {'Literal': {'Value': "'asZero'"}} and passes pbir_lint.
    ws_hm = {
        "name": "Program Mix", "visual_type": VT_MATRIX,
        "color_gradient": {"palette_type": "ordered-sequential", "center": None,
                           "colors": ["#f8f0f4", "#ac145a"], "is_table_calc": False},
        "encodings": {
            "color": {"entity": "T", "property": "C", "binding": "aggregation",
                      "aggregation": "CountD", "kind": "value", "caption": "Clients"},
            "label": None,
        },
    }
    proj = {"field": {"Aggregation": {"Expression": {"Column": {"Expression": {"SourceRef": {"Entity": "T"}}, "Property": "C"}}, "Function": 2}},
            "queryRef": "CountD(T.C)", "nativeQueryRef": "Clients"}
    vo, _ = _conditional_format(ws_hm, {"Values": {"projections": [proj]}}, None, None, [])
    fc_strat = vo[0]["properties"]["fontColor"]["solid"]["color"]["expr"]["FillRule"]["FillRule"]["linearGradient3"]["nullColoringStrategy"]["strategy"]
    assert fc_strat == {"Literal": {"Value": "'asZero'"}}

    # Positive control: pbir_lint._lint_fill_rules catches a bare string strategy.
    bad_parts = {"definition/pages/p1/visuals/v1/visual.json": json.dumps({
        "visual": {"objects": {"values": [{"properties": {"fontColor": {"solid": {"color": {"expr": {
            "FillRule": {"FillRule": {"linearGradient3": {"nullColoringStrategy": {"strategy": "asZero"}}}}
        }}}}}}]}}
    })}
    assert len(pbir_lint._lint_fill_rules(bad_parts)) == 1
    good_parts = {"definition/pages/p1/visuals/v1/visual.json": json.dumps({"visual": {"objects": {"values": vo}}})}
    assert pbir_lint._lint_fill_rules(good_parts) == []

    # 2. Post-trim header textbox refit steps 12pt bold down when width narrows after creation.
    tb = _text_object_textbox_visual(
        "hdr", {"x": 300.0, "y": 517.0, "width": 304.6, "height": 39.5, "z": 900},
        {"text": "Program Engagement Stage", "font_size": 12.0, "bold": True},
    )
    assert tb["visual"]["objects"]["general"][0]["properties"]["paragraphs"][0]["textRuns"][0]["textStyle"]["fontSize"] == "12pt"
    tb["position"]["width"] = 218.7
    _refit_bold_header_textbox(tb["visual"], tb["position"])
    fs = tb["visual"]["objects"]["general"][0]["properties"]["paragraphs"][0]["textRuns"][0]["textStyle"]["fontSize"]
    assert float(fs.replace("pt", "")) < 12.0


def test_2408_axis_promoted_series_restores_compact_top_legend_and_preserves_single_axis_hide():
    from twb_to_pbir import _legend_objects, VT_BAR

    # Two dimensions on rows; 2nd dimension also on Color and moved out of Category into Series ->
    # with no dashboard legend zone, _legend_objects restores a compact top legend so the colored
    # bars remain labeled.
    ws_promoted = {
        "name": "Service Efficacy",
        "rows": [
            {"kind": "category", "property": "Name", "caption": "Service Name"},
            {"kind": "category", "property": "Goal Status", "caption": "Goal Status"},
        ],
        "cols": [{"kind": "value", "property": "Qty", "caption": "Qty"}],
        "encodings": {"color": {"kind": "category", "binding": "column", "property": "Goal Status", "caption": "Goal Status"}},
    }
    state_promoted = {
        "Category": {"projections": [{"field": {"Column": {"Expression": {"SourceRef": {"Entity": "Svc"}}, "Property": "Name"}}, "nativeQueryRef": "Name"}]},
        "Series": {"projections": [{"field": {"Column": {"Expression": {"SourceRef": {"Entity": "Goal"}}, "Property": "Goal Status"}}, "nativeQueryRef": "Goal Status"}]},
        "Y": {"projections": [{"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}}, "Property": "Avg Qty"}}}]},
    }
    leg, fact = _legend_objects(ws_promoted, {"x": 0, "y": 0, "w": 400, "h": 200}, [], VT_BAR, state=state_promoted)
    assert fact["status"] == "emitted_axis_series_legend"
    props = leg[0]["properties"]
    assert props["show"]["expr"]["Literal"]["Value"] == "true"
    assert props["position"]["expr"]["Literal"]["Value"] == "'Top'"
    assert props["showTitle"]["expr"]["Literal"]["Value"] == "false"

    # Negative control: color dim NOT on rows/cols (e.g. stacked bar with separate Stage Legend
    # strip) stays hidden when legend_zones is empty.
    ws_color_only = {
        "name": "Stage by Start Month",
        "rows": [{"kind": "value", "property": "Count"}],
        "cols": [{"kind": "category", "property": "Month", "caption": "Month"}],
        "encodings": {"color": {"kind": "category", "binding": "column", "property": "Stage", "caption": "Stage"}},
    }
    state_color_only = {
        "Category": {"projections": [{"field": {"Column": {"Expression": {"SourceRef": {"Entity": "Date"}}, "Property": "Month"}}, "nativeQueryRef": "Month"}]},
        "Series": {"projections": [{"field": {"Column": {"Expression": {"SourceRef": {"Entity": "Eng"}}, "Property": "Stage"}}, "nativeQueryRef": "Stage"}]},
        "Y": {"projections": [{"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}}, "Property": "Count"}}}]},
    }
    leg2, fact2 = _legend_objects(ws_color_only, {"x": 0, "y": 0, "w": 400, "h": 200}, [], VT_BAR, state=state_color_only)
    assert fact2["status"] == "hidden"
    assert leg2[0]["properties"]["show"]["expr"]["Literal"]["Value"] == "false"


def test_2410_prune_stale_resolved_flag_and_model_measure_table_calc_warnings():
    from types import SimpleNamespace
    from twb_to_pbir import _drop_resolved_flag_warnings, _apply_one_formula_table_calc

    # 1. _drop_resolved_flag_warnings clears caption-fallback warnings ONLY for the resolved
    #    (worksheet, token) pair while keeping unrelated caption-fallback warnings untouched.
    warnings = [
        {"scope": "worksheet", "name": "Clients KPI",
         "reason": "field 'Date FIlter' bound by caption fallback (no datasource metadata); verify it matches model table/column names"},
        {"scope": "worksheet", "name": "Clients KPI",
         "reason": "field 'Unresolved Mystery' bound by caption fallback (no datasource metadata); verify it matches model table/column names"},
        {"scope": "worksheet", "name": "Other Sheet",
         "reason": "field 'Date FIlter' bound by caption fallback (no datasource metadata); verify it matches model table/column names"},
    ]
    _drop_resolved_flag_warnings(warnings, [("Clients KPI", "Date FIlter")])
    assert len(warnings) == 2
    assert all(not (w["name"] == "Clients KPI" and "'Date FIlter'" in w["reason"]) for w in warnings)

    # 2. _apply_one_formula_table_calc does not emit a stale "nested formula table calc routed to
    #    review" warning when the calc was already translated as a live model measure in
    #    translated_measure_keys, while still warning when it was NOT translated.
    usage = SimpleNamespace(
        caption="Total(Open Intakes)",
        calc_id="Calculation_total_open",
        scope_captions={"Calculation_total_open": "Total(Open Intakes)"},
        scope_formulas={"Calculation_total_open": "TOTAL([Open Intakes])"},
    )
    ws = {"name": "Open Intakes", "visual_type": "column", "rows": [], "cols": [], "encodings": {}}
    state = {"Y": {"projections": [{"nativeQueryRef": "Open Intakes", "queryRef": "_Measures.Open Intakes"}]}}

    w_translated = []
    handled_t, fact_t = _apply_one_formula_table_calc(
        ws, state, usage, "Y", None, None, w_translated,
        translated_measure_keys={"calculation_total_open"})
    assert handled_t is False
    assert fact_t["status"] == "model_measure"
    assert w_translated == []

    # Negative control: stubbed / unmodeled calc still emits the review warning.
    w_stub = []
    handled_s, fact_s = _apply_one_formula_table_calc(
        ws, state, usage, "Y", None, None, w_stub,
        translated_measure_keys=set())
    assert handled_s is False
    assert fact_s["status"] == "review"
    assert len(w_stub) == 1 and "nested formula table calc routed to review" in w_stub[0]["reason"]


def test_2412_customized_kpi_preserves_real_text_measure_and_filters_only_glyph_arrows():
    from twb_to_pbir import _build_query_state, VT_CARD
    ws = {
        "name": "Status KPI", "visual_type": VT_CARD, "rows": [], "cols": [],
        "custom_label_meta": {
            "has_customized_label": True,
            "tokens_in_order": ["CY", "ArrowUp", "Status"],
            "headline_token": "CY",
        },
        "encodings": {
            "color": None, "label": None, "detail": None, "size": None, "tooltip": None,
            "label_fields": [
                {"caption": "CY", "entity": "_Measures", "property": "CY", "binding": "measure",
                 "aggregation": None, "kind": "value", "datatype": "real", "label_token": "CY"},
                {"caption": "ArrowUp", "entity": "_Measures", "property": "ArrowUp", "binding": "measure",
                 "aggregation": None, "kind": "value", "datatype": "string", "label_token": "ArrowUp",
                 "formula": 'IF [CY] > 0 THEN "\u25b2" ELSE "" END'},
                {"caption": "Status", "entity": "_Measures", "property": "Status", "binding": "measure",
                 "aggregation": None, "kind": "value", "datatype": "string", "label_token": "Status",
                 "formula": 'IF [CY] > 0 THEN "On Track" ELSE "Behind" END'},
            ],
        },
    }
    st = _build_query_state(ws, None, None, [])
    names = [p["nativeQueryRef"] for p in st["Values"]["projections"]]
    assert "CY" in names and "Status" in names and "ArrowUp" not in names


def test_2413_one_series_active_chart_swap_not_marked_placed_or_merged():
    """2.413.0: _collect_dashboard_swap_pairs must NOT swallow a collapsed chart when the active
    chart has only 1 Y series (Case 2 merger only merges 2-series active charts)."""
    from twb_to_pbir import _collect_dashboard_swap_pairs, VT_COLUMN

    db = {
        "name": "Dash",
        "zones": [{"worksheet": "Active1", "x": 0, "y": 0, "w": 500, "h": 400}],
        "collapsed_zones": [{"worksheet": "Collapsed1", "x": 500, "y": 0, "w": 0, "h": 400}],
    }
    ws_by_name = {
        "Active1": {
            "name": "Active1", "visual_type": VT_COLUMN,
            "rows": [{"caption": "Sales", "entity": "_Measures", "property": "Sales", "binding": "measure", "aggregation": None, "kind": "value"}],
            "cols": [{"caption": "Month", "entity": "Date", "property": "Month", "binding": "column", "aggregation": None, "kind": "dimension"}],
            "encodings": {"color": None, "label": None, "detail": None, "size": None, "tooltip": None}, "filters": [],
        },
        "Collapsed1": {
            "name": "Collapsed1", "visual_type": VT_COLUMN,
            "rows": [{"caption": "Profit", "entity": "_Measures", "property": "Profit", "binding": "measure", "aggregation": None, "kind": "value"}],
            "cols": [{"caption": "Month", "entity": "Date", "property": "Month", "binding": "column", "aggregation": None, "kind": "dimension"}],
            "encodings": {"color": None, "label": None, "detail": None, "size": None, "tooltip": None}, "filters": [],
            "reference_line_constants": [{"value": 100.0, "display_name": "Target"}],
        },
    }
    swaps = [{
        "dashboard": "Dash", "param_id": "P", "param_caption": "View",
        "assignments": [
            {"worksheet": "Active1", "shown_for": [{"value": "A"}]},
            {"worksheet": "Collapsed1", "shown_for": [{"value": "B"}]},
        ],
    }]
    placed = {"Active1"}
    pairs = _collect_dashboard_swap_pairs(
        db, "p1", swaps, ws_by_name, {"Active1": ["v1"]},
        placed, set(), None, None, {},
        param_values={"p": {"table": "View", "measure": "View Value"}},
    )
    assert pairs == []
    assert "Collapsed1" not in placed

    # Positive control: adding a 2nd Y series on Active1 makes the exact same swap mergeable.
    ws_by_name["Active1"]["rows"].append(
        {"caption": "Prior", "entity": "_Measures", "property": "Prior", "binding": "measure", "aggregation": None, "kind": "value"}
    )
    pairs_ok = _collect_dashboard_swap_pairs(
        db, "p1", swaps, ws_by_name, {"Active1": ["v1"]},
        placed, set(), None, None, {},
        param_values={"p": {"table": "View", "measure": "View Value"}},
    )
    assert len(pairs_ok) == 1 and pairs_ok[0]["collapsed_ws"] == "Collapsed1"
    assert "Collapsed1" in placed


def test_2423_static_sheet_name_title_warns_nothing_and_param_title_still_warns():
    twb = """<workbook>
  <datasources>
    <datasource name="Parameters">
      <column name="[Parameter 1]" caption="Metric" datatype="string" param-domain-type="list" value="&quot;Sales&quot;">
        <aliases><alias key="&quot;Sales&quot;" value="Total Sales"/></aliases>
      </column>
    </datasource>
    <datasource name="ds1" caption="Orders">
      <column name="[Region]" caption="Region" datatype="string" role="dimension"/>
      <column name="[Sales]" caption="Sales" datatype="real" role="measure"/>
    </datasource>
  </datasources>
  <worksheets>
    <worksheet name="StaticSheet">
      <layout-options><title><formatted-text><run>&lt;Sheet Name&gt;</run></formatted-text></title></layout-options>
      <table><view>
        <datasource-dependencies datasource="ds1">
          <column name="[Region]" caption="Region" datatype="string" role="dimension"/>
          <column name="[Sales]" caption="Sales" datatype="real" role="measure"/>
          <column-instance column="[Region]" derivation="None" name="[none:Region:nk]" pivot="key" type="nominal"/>
          <column-instance column="[Sales]" derivation="Sum" name="[sum:Sales:qk]" pivot="key" type="quantitative"/>
        </datasource-dependencies>
      </view><panes><pane><mark class="Bar"/></pane></panes>
      <rows>[ds1].[sum:Sales:qk]</rows><cols>[ds1].[none:Region:nk]</cols></table>
    </worksheet>
    <worksheet name="ParamSheet">
      <layout-options><title><formatted-text><run>&lt;[Parameters].[Parameter 1]&gt; by Region</run></formatted-text></title></layout-options>
      <table><view>
        <datasource-dependencies datasource="ds1">
          <column name="[Region]" caption="Region" datatype="string" role="dimension"/>
          <column name="[Sales]" caption="Sales" datatype="real" role="measure"/>
          <column-instance column="[Region]" derivation="None" name="[none:Region:nk]" pivot="key" type="nominal"/>
          <column-instance column="[Sales]" derivation="Sum" name="[sum:Sales:qk]" pivot="key" type="quantitative"/>
        </datasource-dependencies>
      </view><panes><pane><mark class="Bar"/></pane></panes>
      <rows>[ds1].[sum:Sales:qk]</rows><cols>[ds1].[none:Region:nk]</cols></table>
    </worksheet>
  </worksheets>
</workbook>"""
    ir = parse_twb(twb)
    ws_by = {w["name"]: w for w in ir["worksheets"]}
    assert ws_by["StaticSheet"]["title"] == "StaticSheet"
    assert ws_by["ParamSheet"]["title"] == "Total Sales by Region"
    dyn_warns = [w for w in ir["warnings"] if "live re-selection at view time" in (w.get("reason") or "")]
    assert [w["name"] for w in dyn_warns] == ["ParamSheet"]


def test_2423_stitched_table_emits_only_single_visual_disclosure():
    twb = """<workbook>
  <datasources>
    <datasource name="ds1" caption="Orders">
      <column name="[Category]" caption="Category" datatype="string" role="dimension"/>
      <column name="[Sales]" caption="Sales" datatype="real" role="measure"/>
      <column name="[Profit]" caption="Profit" datatype="real" role="measure"/>
    </datasource>
  </datasources>
  <worksheets>
    <worksheet name="S1">
      <table><view>
        <datasource-dependencies datasource="ds1">
          <column name="[Category]" caption="Category" datatype="string" role="dimension"/>
          <column name="[Sales]" caption="Sales" datatype="real" role="measure"/>
          <column-instance column="[Category]" derivation="None" name="[none:Category:nk]" pivot="key" type="nominal"/>
          <column-instance column="[Sales]" derivation="Sum" name="[sum:Sales:qk]" pivot="key" type="quantitative"/>
        </datasource-dependencies>
      </view><panes><pane><mark class="Text"/><encodings><text column="[ds1].[sum:Sales:qk]"/></encodings></pane></panes>
      <rows>[ds1].[none:Category:nk]</rows><cols/></table>
    </worksheet>
    <worksheet name="S2">
      <table><view>
        <datasource-dependencies datasource="ds1">
          <column name="[Category]" caption="Category" datatype="string" role="dimension"/>
          <column name="[Profit]" caption="Profit" datatype="real" role="measure"/>
          <column-instance column="[Category]" derivation="None" name="[none:Category:nk]" pivot="key" type="nominal"/>
          <column-instance column="[Profit]" derivation="Sum" name="[sum:Profit:qk]" pivot="key" type="quantitative"/>
        </datasource-dependencies>
      </view><style><style-rule element="label"><format attr="display" field="[ds1].[none:Category:nk]" value="false"/></style-rule></style>
      <panes><pane><mark class="Text"/><encodings><text column="[ds1].[sum:Profit:qk]"/></encodings></pane></panes>
      <rows>[ds1].[none:Category:nk]</rows><cols/></table>
    </worksheet>
  </worksheets>
  <dashboards>
    <dashboard name="D1">
      <size maxwidth="1000" maxheight="600"/>
      <zones>
        <zone id="1" name="S1" x="0" y="0" w="50000" h="80000"/>
        <zone id="2" name="S2" x="50000" y="0" w="50000" h="80000"/>
      </zones>
    </dashboard>
  </dashboards>
</workbook>"""
    res = migrate_twb_to_pbir(twb)
    stitched = [w["reason"] for w in res["warnings"] if "container-stitched table:" in (w.get("reason") or "")]
    assert len(stitched) == 1
    assert "Rebuilt as a SINGLE visual" in stitched[0]
    assert "separate tables" not in stitched[0]


def test_2424_single_param_dynamic_title_emits_binding_and_raw_aliased_fails_closed():
    twb = """<workbook>
  <datasources>
    <datasource name="Parameters">
      <column name="[Parameter 1]" caption="Metric" datatype="integer" param-domain-type="list" value="1">
        <aliases><alias key="1" value="Avg. Score"/></aliases>
      </column>
      <column name="[Parameter 2]" caption="RawOnly" datatype="integer" param-domain-type="list" value="1">
        <aliases><alias key="1" value="Display Label"/></aliases>
      </column>
    </datasource>
    <datasource name="ds1" caption="Orders">
      <column name="[Region]" caption="Region" datatype="string" role="dimension"/>
      <column name="[Sales]" caption="Sales" datatype="real" role="measure"/>
    </datasource>
  </datasources>
  <worksheets>
    <worksheet name="ByRegion">
      <layout-options><title><formatted-text><run>&lt;[Parameters].[Parameter 1]&gt; by Region</run></formatted-text></title></layout-options>
      <table><view>
        <datasource-dependencies datasource="ds1">
          <column name="[Region]" caption="Region" datatype="string" role="dimension"/>
          <column name="[Sales]" caption="Sales" datatype="real" role="measure"/>
          <column-instance column="[Region]" derivation="None" name="[none:Region:nk]" pivot="key" type="nominal"/>
          <column-instance column="[Sales]" derivation="Sum" name="[sum:Sales:qk]" pivot="key" type="quantitative"/>
        </datasource-dependencies>
      </view><panes><pane><mark class="Bar"/></pane></panes>
      <rows>[ds1].[sum:Sales:qk]</rows><cols>[ds1].[none:Region:nk]</cols></table>
    </worksheet>
    <worksheet name="RawTitle">
      <layout-options><title><formatted-text><run>&lt;[Parameters].[Parameter 2]&gt; Details</run></formatted-text></title></layout-options>
      <table><view>
        <datasource-dependencies datasource="ds1">
          <column name="[Region]" caption="Region" datatype="string" role="dimension"/>
          <column name="[Sales]" caption="Sales" datatype="real" role="measure"/>
          <column-instance column="[Region]" derivation="None" name="[none:Region:nk]" pivot="key" type="nominal"/>
          <column-instance column="[Sales]" derivation="Sum" name="[sum:Sales:qk]" pivot="key" type="quantitative"/>
        </datasource-dependencies>
      </view><panes><pane><mark class="Bar"/></pane></panes>
      <rows>[ds1].[sum:Sales:qk]</rows><cols>[ds1].[none:Region:nk]</cols></table>
    </worksheet>
  </worksheets>
  <dashboards>
    <dashboard name="D1">
      <size maxwidth="1000" maxheight="600"/>
      <zones>
        <zone id="1" name="ByRegion" x="0" y="0" w="50000" h="80000"/>
        <zone id="2" name="RawTitle" x="50000" y="0" w="50000" h="80000"/>
      </zones>
    </dashboard>
  </dashboards>
</workbook>"""
    pb = {"slicers": {
        "Parameter 1": {"table": "Metric Param", "column": "Metric Param Label", "selection_domain": "display"},
        "Parameter 2": {"table": "Raw Param", "column": "Raw Param", "selection_domain": "raw"},
    }}
    res = migrate_twb_to_pbir(twb, param_binding=pb)
    binds = res["ir"].get("dynamic_title_bindings") or []
    assert len(binds) == 1
    assert binds[0]["worksheet"] == "ByRegion"
    assert binds[0]["entity"] == "Metric Param"
    assert binds[0]["property"] == "Metric Param Label"
    assert binds[0]["prefix"] == ""
    assert binds[0]["suffix"] == " by Region"
    assert binds[0]["fallback"] == "Avg. Score by Region"


def test_2425_dynamic_param_title_guards_inline_alias_format_daterange_hidden_and_standalone():
    twb = """<workbook>
  <datasources>
    <datasource name="Parameters">
      <column name="[Parameter 1]" caption="InlineAlias" datatype="integer" param-domain-type="list" value="1" alias="One"/>
      <column name="[Parameter 2]" caption="Pct" datatype="real" param-domain-type="range" value="0.5" default-format="0%"/>
      <column name="[Parameter 3]" caption="StartDate" datatype="date" param-domain-type="all" value="#2024-01-01#"/>
      <column name="[Parameter 4]" caption="Metric" datatype="string" param-domain-type="list" value="&quot;Sales&quot;"/>
    </datasource>
    <datasource name="ds1" caption="Orders">
      <column name="[Region]" caption="Region" datatype="string" role="dimension"/>
      <column name="[Sales]" caption="Sales" datatype="real" role="measure"/>
    </datasource>
  </datasources>
  <worksheets>
    <worksheet name="InlineAliasWS">
      <layout-options><title><formatted-text><run>&lt;[Parameters].[Parameter 1]&gt; View</run></formatted-text></title></layout-options>
      <table><view><datasource-dependencies datasource="ds1">
        <column name="[Region]" caption="Region" datatype="string" role="dimension"/>
        <column name="[Sales]" caption="Sales" datatype="real" role="measure"/>
        <column-instance column="[Region]" derivation="None" name="[none:Region:nk]" pivot="key" type="nominal"/>
        <column-instance column="[Sales]" derivation="Sum" name="[sum:Sales:qk]" pivot="key" type="quantitative"/>
      </datasource-dependencies></view><panes><pane><mark class="Bar"/></pane></panes>
      <rows>[ds1].[sum:Sales:qk]</rows><cols>[ds1].[none:Region:nk]</cols></table>
    </worksheet>
    <worksheet name="FmtWS">
      <layout-options><title><formatted-text><run>&lt;[Parameters].[Parameter 2]&gt; Goal</run></formatted-text></title></layout-options>
      <table><view><datasource-dependencies datasource="ds1">
        <column name="[Region]" caption="Region" datatype="string" role="dimension"/>
        <column name="[Sales]" caption="Sales" datatype="real" role="measure"/>
        <column-instance column="[Region]" derivation="None" name="[none:Region:nk]" pivot="key" type="nominal"/>
        <column-instance column="[Sales]" derivation="Sum" name="[sum:Sales:qk]" pivot="key" type="quantitative"/>
      </datasource-dependencies></view><panes><pane><mark class="Bar"/></pane></panes>
      <rows>[ds1].[sum:Sales:qk]</rows><cols>[ds1].[none:Region:nk]</cols></table>
    </worksheet>
    <worksheet name="DateRangeWS">
      <layout-options><title><formatted-text><run>Since &lt;[Parameters].[Parameter 3]&gt;</run></formatted-text></title></layout-options>
      <table><view><datasource-dependencies datasource="ds1">
        <column name="[Region]" caption="Region" datatype="string" role="dimension"/>
        <column name="[Sales]" caption="Sales" datatype="real" role="measure"/>
        <column-instance column="[Region]" derivation="None" name="[none:Region:nk]" pivot="key" type="nominal"/>
        <column-instance column="[Sales]" derivation="Sum" name="[sum:Sales:qk]" pivot="key" type="quantitative"/>
      </datasource-dependencies></view><panes><pane><mark class="Bar"/></pane></panes>
      <rows>[ds1].[sum:Sales:qk]</rows><cols>[ds1].[none:Region:nk]</cols></table>
    </worksheet>
    <worksheet name="HiddenTitleWS">
      <layout-options><title><formatted-text><run>&lt;[Parameters].[Parameter 4]&gt; Hidden</run></formatted-text></title></layout-options>
      <table><view><datasource-dependencies datasource="ds1">
        <column name="[Region]" caption="Region" datatype="string" role="dimension"/>
        <column name="[Sales]" caption="Sales" datatype="real" role="measure"/>
        <column-instance column="[Region]" derivation="None" name="[none:Region:nk]" pivot="key" type="nominal"/>
        <column-instance column="[Sales]" derivation="Sum" name="[sum:Sales:qk]" pivot="key" type="quantitative"/>
      </datasource-dependencies></view><panes><pane><mark class="Bar"/></pane></panes>
      <rows>[ds1].[sum:Sales:qk]</rows><cols>[ds1].[none:Region:nk]</cols></table>
    </worksheet>
    <worksheet name="StandaloneWS">
      <layout-options><title><formatted-text><run>&lt;[Parameters].[Parameter 4]&gt; Standalone</run></formatted-text></title></layout-options>
      <table><view><datasource-dependencies datasource="ds1">
        <column name="[Region]" caption="Region" datatype="string" role="dimension"/>
        <column name="[Sales]" caption="Sales" datatype="real" role="measure"/>
        <column-instance column="[Region]" derivation="None" name="[none:Region:nk]" pivot="key" type="nominal"/>
        <column-instance column="[Sales]" derivation="Sum" name="[sum:Sales:qk]" pivot="key" type="quantitative"/>
      </datasource-dependencies></view><panes><pane><mark class="Bar"/></pane></panes>
      <rows>[ds1].[sum:Sales:qk]</rows><cols>[ds1].[none:Region:nk]</cols></table>
    </worksheet>
  </worksheets>
  <dashboards>
    <dashboard name="D1">
      <size maxwidth="1000" maxheight="600"/>
      <zones>
        <zone id="1" name="InlineAliasWS" x="0" y="0" w="25000" h="80000"/>
        <zone id="2" name="FmtWS" x="25000" y="0" w="25000" h="80000"/>
        <zone id="3" name="DateRangeWS" x="50000" y="0" w="25000" h="80000"/>
        <zone id="4" name="HiddenTitleWS" show-title="false" x="75000" y="0" w="25000" h="80000"/>
      </zones>
    </dashboard>
  </dashboards>
</workbook>"""
    pb = {"slicers": {
        "Parameter 1": {"table": "InlineAlias", "column": "InlineAlias Label"},
        "Parameter 2": {"table": "Pct", "column": "Pct", "input_style": "numeric", "select": {"column": "Pct", "value": "0.5"}},
        "Parameter 3": {"table": "StartDate", "column": "StartDate", "input_style": "date_after"},
        "Parameter 4": {"table": "Metric", "column": "Metric"},
    }, "domains": {"Parameter 4": "display"}}
    res = migrate_twb_to_pbir(twb, param_binding=pb)
    binds = res["ir"].get("dynamic_title_bindings") or []
    assert [b["worksheet"] for b in binds] == ["StandaloneWS"]


def test_2426_hidden_title_still_preserves_dynamic_kpi_mark_label_header():
    twb = """<workbook>
  <datasources>
    <datasource name="ds1" caption="Orders">
      <column name="[Unit]" caption="Unit" datatype="string" role="dimension"/>
      <column name="[Sales]" caption="Sales" datatype="real" role="measure"/>
    </datasource>
  </datasources>
  <worksheets>
    <worksheet name="KpiCard">
      <table><view><datasource-dependencies datasource="ds1">
        <column name="[Unit]" caption="Unit" datatype="string" role="dimension"/>
        <column name="[Sales]" caption="Sales" datatype="real" role="measure"/>
        <column-instance column="[Unit]" derivation="None" name="[none:Unit:nk]" pivot="key" type="nominal"/>
        <column-instance column="[Sales]" derivation="Sum" name="[sum:Sales:qk]" pivot="key" type="quantitative"/>
      </datasource-dependencies></view>
      <panes><pane><mark class="Text"/>
        <encodings><text column="[ds1].[none:Unit:nk]"/><text column="[ds1].[sum:Sales:qk]"/></encodings>
        <customized-label><formatted-text>
          <run>&lt;[ds1].[none:Unit:nk]&gt; Delivered&#10;&#10;</run>
          <run fontsize="20">&lt;[ds1].[sum:Sales:qk]&gt;</run>
        </formatted-text></customized-label>
      </pane></panes>
      <rows/><cols/></table>
    </worksheet>
  </worksheets>
  <dashboards>
    <dashboard name="D1">
      <size maxwidth="1000" maxheight="600"/>
      <zones><zone id="1" name="KpiCard" show-title="false" x="0" y="0" w="50000" h="50000"/></zones>
    </dashboard>
  </dashboards>
</workbook>"""
    res = migrate_twb_to_pbir(twb)
    binds = res["ir"].get("dynamic_title_bindings") or []
    assert len(binds) == 1
    assert binds[0]["worksheet"] == "KpiCard"
    assert binds[0]["target"] == "title"
    assert binds[0]["suffix"] == " Delivered"

    # When the KPI card also has a VISIBLE authored worksheet title (static or dynamic), preserve
    # the authored title and emit an honest deferral warning for the KPI mark-label header.
    twb_vis = twb.replace(
        '<worksheet name="KpiCard">',
        '<worksheet name="KpiCard"><layout-options><title><formatted-text><run>Authored KPI</run></formatted-text></title></layout-options>',
    ).replace('show-title="false"', 'show-title="true"')
    res_vis = migrate_twb_to_pbir(twb_vis)
    assert (res_vis["ir"].get("dynamic_title_bindings") or []) == []
    assert any("dynamic KPI mark-label header deferred" in (w.get("reason") or "") for w in res_vis["warnings"])

    twb_dyn = twb.replace(
        '<worksheet name="KpiCard">',
        '<worksheet name="KpiCard"><layout-options><title><formatted-text><run>&lt;[ds1].[none:Unit:nk]&gt; Overview</run></formatted-text></title></layout-options>',
    ).replace('show-title="false"', 'show-title="true"')
    res_dyn = migrate_twb_to_pbir(twb_dyn)
    dyn_binds = res_dyn["ir"].get("dynamic_title_bindings") or []
    assert len(dyn_binds) == 1
    assert dyn_binds[0]["origin"] == "title"
    assert dyn_binds[0]["suffix"] == " Overview"
    assert any("dynamic KPI mark-label header deferred" in (w.get("reason") or "") for w in res_dyn["warnings"])


def test_v2443_backdrop_demote_title_banner_guard_scatter_label_and_scaled_axis_units():
    from twb_to_pbir import (
        _select_title_banner,
        _apply_scaled_format_display_units,
        _apply_card_display_units,
    )
    # 1. _select_title_banner rejects a full-page backdrop (h > 25% of canvas).
    backdrop = {"text": "Brand | Title", "fill": "#f5f5f5", "x": 0, "y": 14401, "w": 100000, "h": 85599}
    strip = {"text": "Header", "fill": "#2b5c8a", "x": 0, "y": 0, "w": 100000, "h": 10000}
    assert _select_title_banner([backdrop], 100000, 100000) is None
    assert _select_title_banner([backdrop, strip], 100000, 100000)["text"] == "Header"

    # 2. _demote_occluding_overlays demotes full-page backdrop & nested white section-card textboxes
    #    below _Z_CONTENT ordered by descending area, keeping data visuals on top at z=100.
    vis = [
        {"name": "page-bg", "position": {"x": 0, "y": 100, "z": 1000, "width": 1600, "height": 900},
         "visual": {"visualType": "textbox"}},
        {"name": "card-bg", "position": {"x": 20, "y": 200, "z": 900, "width": 400, "height": 400},
         "visual": {"visualType": "textbox"}},
        {"name": "chart", "position": {"x": 30, "y": 250, "z": 100, "width": 350, "height": 300},
         "visual": {"visualType": "clusteredBarChart"}},
    ]
    demoted = _demote_occluding_overlays(vis)
    assert len(demoted) == 2
    assert vis[0]["position"]["z"] == 1     # largest backdrop behind section card
    assert vis[1]["position"]["z"] == 2     # section card above backdrop, below chart
    assert vis[2]["position"]["z"] == 100   # data chart stays on top

    # 3. _apply_scaled_format_display_units pins labelDisplayUnits=1D on scaled `,K` axes so
    #    Power BI does not double-scale to `0MK`, and is a no-op when no projection is scaled.
    sc_vis = {"visualType": "scatterChart", "objects": {}}
    sc_qs = {"X": {"projections": [{"format": "#,##0,K;-#,##0,K"}]}}
    _apply_scaled_format_display_units(sc_vis, "scatterChart", sc_qs)
    assert sc_vis["objects"]["categoryAxis"][0]["properties"]["labelDisplayUnits"]["expr"]["Literal"]["Value"] == "1D"
    plain_vis = {"visualType": "clusteredBarChart"}
    _apply_scaled_format_display_units(plain_vis, "clusteredBarChart", {"Y": {"projections": [{"format": "#,##0"}]}})
    assert "objects" not in plain_vis

    # 4. Narrow single-value cardVisual caps default callout fontSize to avoid `$ 9,8...` truncation.
    card_vis = {"query": {"queryState": {"Data": {"projections": [{"queryRef": "_Measures.Pipeline"}]}}}}
    _apply_card_display_units(card_vis, "cardVisual", position={"width": 137.0, "height": 74.0})
    assert card_vis["objects"]["value"][0]["properties"]["fontSize"]["expr"]["Literal"]["Value"] == "16D"


def test_v2444_title_zone_shape_backdrop_action_button_fold_cap_null_palette_and_card_contrast():
    from twb_to_pbir import (
        _folded_measure_groups,
        _title_zone_textbox_visual,
        _shape_zone_visual,
        _nav_button_visual,
        _apply_card_display_units,
    )
    import pbir_lint as PL
    # 1. _folded_measure_groups caps each dual-axis pair at 2 pills (4 Trend pairs stay 4 bands).
    pills = [{"instance": f"m{k}"} for k in (1, 1, 2, 2, 3, 4, 5, 5)]
    assert _folded_measure_groups(pills, {"m1", "m2", "m4", "m5"}) == [[0, 1], [2, 3], [4, 5], [6, 7]]

    # 2. Title zone textbox, shape rectangle backdrop, and PageNavigation actionButton emit valid PBIR.
    tz = _title_zone_textbox_visual(
        "v-title", {"x": 0, "y": 0, "z": 50, "width": 1000, "height": 100, "tabOrder": 0},
        {"paragraphs": [[{"text": "Sales Pipeline", "color": "#2b5c8a", "font_size": 10.0, "bold": False}],
                        [{"text": "Executive Summary", "color": "#555555", "font_size": 24.0, "bold": True}]],
         "fill": "#ffffff", "transparency": 0},
    )
    assert len(tz["visual"]["objects"]["general"][0]["properties"]["paragraphs"]) == 2
    sh = _shape_zone_visual(
        "v-shape", {"x": 0, "y": 0, "z": 0, "width": 200, "height": 800, "tabOrder": 1},
        {"fill": "#2b5c8a", "transparency": 0},
    )
    assert sh["visual"]["visualType"] == "shape"
    assert not PL._lint_visual_types(sh)
    btn = _nav_button_visual(
        "v-nav", {"x": 10, "y": 10, "z": 105, "width": 160, "height": 30, "tabOrder": 2},
        {"caption": "Start >>", "text_color": "#ffffff", "fill": "#2b5c8a", "transparency": 0},
        target_page="page-ExecutiveSu57faafc2",
    )
    assert btn["visual"]["visualType"] == "actionButton"
    vl = btn["visual"]["visualContainerObjects"]["visualLink"][0]["properties"]
    assert vl["type"]["expr"]["Literal"]["Value"] == "'PageNavigation'"
    assert vl["navigationSection"]["expr"]["Literal"]["Value"] == "'page-ExecutiveSu57faafc2'"
    assert not PL._lint_visual_types(btn)

    # 3. White-on-white cardVisual fontColor is stripped so KPI value stays visible on light canvas.
    white_card = {
        "query": {"queryState": {"Data": {"projections": [{"queryRef": "_Measures.WonRate"}]}}},
        "objects": {
            "value": [{"properties": {
                "fontColor": {"solid": {"color": {"expr": {"Literal": {"Value": "'#ffffff'"}}}}},
            }, "selector": {"id": "default"}}],
        },
    }
    _apply_card_display_units(white_card, "cardVisual", position={"width": 178.0, "height": 108.0})
    assert "fontColor" not in white_card["objects"]["value"][0]["properties"]
    assert white_card["objects"]["value"][0]["properties"]["fontSize"]["expr"]["Literal"]["Value"] == "18D"


def test_v2445_year_month_pair_rebinds_to_month_trunc_companion():
    from twb_to_pbir import month_trunc_fields, _rebind_month_trunc_fields
    yr = {"entity": "Opportunities", "property": "Opportunity Close Date", "caption": "Opportunity Close Date",
          "binding": "column", "derivation": "Year", "date_rebound": False, "datasource": "ds"}
    mn = dict(yr, derivation="Month")
    ir = {"worksheets": [{"name": "Trend", "rows": [], "cols": [yr, mn]}]}
    specs = month_trunc_fields(ir)
    assert len(specs) == 1 and specs[0]["property"] == "Opportunity Close Date"
    rebound = _rebind_month_trunc_fields(
        [yr, mn], None, None,
        {"Opportunities": {"opportunity close date": "Opportunity Close Date (Month)"}},
    )
    assert len(rebound) == 1
    assert rebound[0]["property"] == "Opportunity Close Date (Month)"
    assert rebound[0]["derivation"] is None














