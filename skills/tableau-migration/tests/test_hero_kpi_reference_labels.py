"""Tests for Hero + stacked Reference Label KPI ``cardVisual`` layout (2.438.0).

A Tableau BAN KPI card with a large hero headline metric above smaller secondary delta/baseline
lines (e.g. ``890`` / ``▼ -9.6%`` / ``vs PY 984``) should emit as a single-hero Power BI
``cardVisual`` with stacked native ``referenceLabel`` rows — NOT 3 equal-sized horizontal callout
columns — while equal-peer KPI strips (e.g. ``[:Measure Names]`` / ``[Multiple Values]`` at equal
font size) and ``NativeVisualCalculation`` COALESCE cards remain unchanged.
"""
import json
import xml.etree.ElementTree as ET

import migrate_estate as M
import twb_to_pbir as R


def _twb_with_kpi(ws_xml, ds_cols_xml="", params_xml="", db_zones_xml=""):
    return f"""<?xml version='1.0' encoding='utf-8'?>
<workbook>
  <datasources>
    {params_xml}
    <datasource name='federated.ds1' caption='Service'>
      <column name='[Unit]' caption='Unit' datatype='string' role='dimension' type='nominal' />
      <column name='[CY Qty]' caption='Current Year Quantity' datatype='integer' role='measure' type='quantitative' />
      <column name='[PY Qty]' caption='Previous Year Quantity' datatype='integer' role='measure' type='quantitative' />
      <column name='[Delta Pct]' caption='Diff vs PY %' datatype='real' role='measure' type='quantitative'>
        <calculation class='tableau' formula='(SUM([CY Qty]) - SUM([PY Qty])) / SUM([PY Qty])' />
      </column>
      <column name='[Arrow Up]' caption='Arrow Up' datatype='string' role='measure' type='nominal'>
        <calculation class='tableau' formula='IF [Delta Pct] &gt; 0 THEN "▲" ELSE "" END' />
      </column>
      <column name='[Arrow Down]' caption='Arrow Down' datatype='string' role='measure' type='nominal'>
        <calculation class='tableau' formula='IF [Delta Pct] &lt; 0 THEN "▼" ELSE "" END' />
      </column>
      {ds_cols_xml}
    </datasource>
  </datasources>
  <worksheets>
    {ws_xml}
  </worksheets>
  <dashboards>
    <dashboard name='Service Delivery'>
      <size maxheight='800' maxwidth='1280' minheight='800' minwidth='1280' />
      <zones>
        <zone h='100000' w='100000' x='0' y='0'>
          {db_zones_xml}
        </zone>
      </zones>
    </dashboard>
  </dashboards>
</workbook>
"""


def _kpi_ws_xml(name="Qty vs PY KPI", prefix="vs PY", trailing_dim=True, suffix_only=False, equal_size=False):
    hero_sz = "24"
    sub_sz = "24" if equal_size else None
    sub_attr = f" fontsize='{sub_sz}'" if sub_sz else ""
    if suffix_only:
        body = (
            f"<run fontcolor='#ac145a' fontsize='{hero_sz}'>&lt;[federated.ds1].[sum:CY Qty:qk]&gt;</run>"
            "<run>&#xC6;\n</run>"
            "<run fontcolor='#898989'>&lt;[federated.ds1].[usr:Arrow Up:nk]&gt;&lt;[federated.ds1].[usr:Arrow Down:nk]&gt; </run>"
            f"<run{sub_attr}>&lt;[federated.ds1].[usr:Delta Pct:qk]&gt; vs. Goal </run>"
        )
        encs = (
            "<text column='[federated.ds1].[sum:CY Qty:qk]' />"
            "<text column='[federated.ds1].[usr:Delta Pct:qk]' />"
            "<text column='[federated.ds1].[usr:Arrow Up:nk]' />"
            "<text column='[federated.ds1].[usr:Arrow Down:nk]' />"
        )
    else:
        dim_tail = " &lt;[federated.ds1].[none:Unit:nk]&gt;" if trailing_dim else ""
        body = (
            "<run bold='true' fontsize='12'>&lt;[federated.ds1].[none:Unit:nk]&gt; Delivered</run>"
            "<run>&#xC6;\n</run>"
            f"<run fontcolor='#ac145a' fontsize='{hero_sz}'>&lt;[federated.ds1].[sum:CY Qty:qk]&gt;</run>"
            "<run>&#xC6;\n</run>"
            "<run fontcolor='#898989'>&lt;[federated.ds1].[usr:Arrow Up:nk]&gt;&lt;[federated.ds1].[usr:Arrow Down:nk]&gt; </run>"
            f"<run{sub_attr}>&lt;[federated.ds1].[usr:Delta Pct:qk]&gt;\n {prefix} &lt;[federated.ds1].[sum:PY Qty:qk]&gt;{dim_tail}</run>"
        )
        encs = (
            "<text column='[federated.ds1].[sum:CY Qty:qk]' />"
            "<text column='[federated.ds1].[usr:Delta Pct:qk]' />"
            "<text column='[federated.ds1].[sum:PY Qty:qk]' />"
            "<text column='[federated.ds1].[usr:Arrow Up:nk]' />"
            "<text column='[federated.ds1].[usr:Arrow Down:nk]' />"
            "<text column='[federated.ds1].[none:Unit:nk]' />"
        )
    return f"""
    <worksheet name='{name}'>
      <table>
        <view>
          <datasources><datasource name='federated.ds1' /></datasources>
          <datasource-dependencies datasource='federated.ds1'>
            <column name='[Unit]' caption='Unit' datatype='string' role='dimension' type='nominal' />
            <column name='[CY Qty]' caption='Current Year Quantity' datatype='integer' role='measure' type='quantitative' />
            <column name='[PY Qty]' caption='Previous Year Quantity' datatype='integer' role='measure' type='quantitative' />
            <column name='[Delta Pct]' caption='Diff vs PY %' datatype='real' role='measure' type='quantitative' default-format='p0.0%' />
            <column name='[Arrow Up]' caption='Arrow Up' datatype='string' role='measure' type='nominal'>
              <calculation class='tableau' formula='IF [Delta Pct] &gt; 0 THEN "▲" ELSE "" END' />
            </column>
            <column name='[Arrow Down]' caption='Arrow Down' datatype='string' role='measure' type='nominal'>
              <calculation class='tableau' formula='IF [Delta Pct] &lt; 0 THEN "▼" ELSE "" END' />
            </column>
            <column-instance column='[CY Qty]' derivation='Sum' name='[sum:CY Qty:qk]' pivot='key' type='quantitative' />
            <column-instance column='[PY Qty]' derivation='Sum' name='[sum:PY Qty:qk]' pivot='key' type='quantitative' />
            <column-instance column='[Delta Pct]' derivation='User' name='[usr:Delta Pct:qk]' pivot='key' type='quantitative' />
            <column-instance column='[Arrow Up]' derivation='User' name='[usr:Arrow Up:nk]' pivot='key' type='nominal' />
            <column-instance column='[Arrow Down]' derivation='User' name='[usr:Arrow Down:nk]' pivot='key' type='nominal' />
            <column-instance column='[Unit]' derivation='None' name='[none:Unit:nk]' pivot='key' type='nominal' />
          </datasource-dependencies>
          <aggregation value='true' />
        </view>
        <panes>
          <pane>
            <mark class='Text' />
            <encodings>{encs}</encodings>
            <customized-label><formatted-text>{body}</formatted-text></customized-label>
          </pane>
        </panes>
        <rows />
        <cols />
      </table>
    </worksheet>
    """


def _dashboard_card(twb_xml):
    measure_binding = {
        "measures": {
            "Delta Pct": {"entity": "_Measures", "measure": "Diff vs PY %", "status": "translated"},
            "Diff vs PY %": {"entity": "_Measures", "measure": "Diff vs PY %", "status": "translated"},
            "usr:Delta Pct:qk": {"entity": "_Measures", "measure": "Diff vs PY %", "status": "translated"},
        }
    }
    res = R.migrate_twb_to_pbir(twb_xml, report_name="Service", model_table="Service",
                                measure_binding=measure_binding)
    parts = res["parts"]
    cards = [
        json.loads(v) for k, v in parts.items()
        if k.endswith("visual.json") and json.loads(v).get("visual", {}).get("visualType") == "cardVisual"
    ]
    assert len(cards) == 1, f"expected 1 cardVisual, got {len(cards)}"
    return cards[0], res["ir"], parts


def test_hero_kpi_emits_single_hero_callout_and_stacked_reference_labels():
    twb = _twb_with_kpi(
        _kpi_ws_xml("Qty vs PY KPI", prefix="vs PY", trailing_dim=True),
        db_zones_xml="<zone h='20000' w='30000' x='1000' y='1000' name='Qty vs PY KPI' />",
    )
    card, _ir, _parts = _dashboard_card(twb)
    vis = card["visual"]
    data_projs = vis["query"]["queryState"]["Data"]["projections"]
    assert len(data_projs) == 1
    hero_qref = data_projs[0]["queryRef"]

    objs = vis["objects"]
    assert objs["label"][0]["properties"]["show"]["expr"]["Literal"]["Value"] == "false"
    assert objs["value"][0]["properties"]["fontSize"]["expr"]["Literal"]["Value"] == "28D"
    assert objs["divider"][0]["properties"]["show"]["expr"]["Literal"]["Value"] == "false"
    layout_props = objs["referenceLabelLayout"][0]["properties"]
    assert layout_props["position"]["expr"]["Literal"]["Value"] == "'below'"
    assert layout_props["arrangement"]["expr"]["Literal"]["Value"] == "'rows'"
    assert layout_props["style"]["expr"]["Literal"]["Value"] == "'sentence'"
    assert layout_props["horizontalAlignment"]["expr"]["Literal"]["Value"] == "'center'"

    ref_vals = [e for e in objs["referenceLabel"] if "value" in (e.get("properties") or {})]
    assert len(ref_vals) == 2
    assert [e["selector"]["metadata"] for e in ref_vals] == [hero_qref, hero_qref]
    assert [e["selector"]["id"] for e in ref_vals] == ["field-kpi-ref-0", "field-kpi-ref-1"]

    by_title = {e["selector"]["id"]: e["properties"] for e in objs["referenceLabelTitle"]
                if "id" in (e.get("selector") or {}) and e["selector"]["id"].startswith("field-")}
    assert by_title["field-kpi-ref-0"]["show"]["expr"]["Literal"]["Value"] == "false"
    assert by_title["field-kpi-ref-1"]["titleText"]["expr"]["Literal"]["Value"] == "'vs PY'"

    by_fmt = {e["selector"]["id"]: e["properties"] for e in objs["referenceLabelValue"]
              if "id" in (e.get("selector") or {}) and e["selector"]["id"].startswith("field-")}
    assert by_fmt["field-kpi-ref-0"]["valueDisplayUnits"]["expr"]["Literal"]["Value"] == "-1D"
    assert "\u25b2" in by_fmt["field-kpi-ref-0"]["customFormatString"]["expr"]["Literal"]["Value"]
    assert "\u25bc" in by_fmt["field-kpi-ref-0"]["customFormatString"]["expr"]["Literal"]["Value"]

    detail_entries = [e for e in objs["referenceLabelDetail"] if "detailValue" in (e.get("properties") or {})]
    assert len(detail_entries) == 1
    assert detail_entries[0]["selector"]["id"] == "field-kpi-ref-1"
    col = detail_entries[0]["properties"]["detailValue"]["expr"]["Aggregation"]["Expression"]["Column"]
    assert col["Property"] == "Unit"


def test_hero_kpi_with_trailing_suffix_quotes_suffix_in_format_and_hides_title():
    twb = _twb_with_kpi(
        _kpi_ws_xml("Days vs Goal", suffix_only=True),
        db_zones_xml="<zone h='20000' w='30000' x='1000' y='1000' name='Days vs Goal' />",
    )
    card, _ir, _parts = _dashboard_card(twb)
    objs = card["visual"]["objects"]
    by_title = {e["selector"]["id"]: e["properties"] for e in objs["referenceLabelTitle"]
                if "id" in (e.get("selector") or {}) and e["selector"]["id"].startswith("field-")}
    assert by_title["field-kpi-ref-0"]["show"]["expr"]["Literal"]["Value"] == "false"
    by_fmt = {e["selector"]["id"]: e["properties"] for e in objs["referenceLabelValue"]
              if "id" in (e.get("selector") or {}) and e["selector"]["id"].startswith("field-")}
    fmt_lit = by_fmt["field-kpi-ref-0"]["customFormatString"]["expr"]["Literal"]["Value"]
    assert '" vs. Goal"' in fmt_lit and "\u25b2" in fmt_lit and "\u25bc" in fmt_lit


def test_equal_font_size_peer_kpi_card_stays_multi_projection_without_reference_labels():
    twb = _twb_with_kpi(
        _kpi_ws_xml("Equal Peers", equal_size=True, trailing_dim=False),
        db_zones_xml="<zone h='20000' w='30000' x='1000' y='1000' name='Equal Peers' />",
    )
    card, _ir, _parts = _dashboard_card(twb)
    vis = card["visual"]
    assert len(vis["query"]["queryState"]["Data"]["projections"]) == 3
    assert "referenceLabel" not in (vis.get("objects") or {})


def test_row_predicate_wrapper_and_sheet_swap_cover_reference_labels():
    # Build a hero card with 2 referenceLabel entries and verify both row-predicate wrapping AND
    # sheet-swap merging rewrite referenceLabel values and dynamic vs PY <-> vs Goal labels.
    vpath = "definition/pages/p1/visuals/v-kpi/visual.json"
    hero_qref = "Sum(Service.CY Qty)"
    vis = {
        "name": "v-kpi",
        "visual": {
            "visualType": "cardVisual",
            "query": {
                "queryState": {
                    "Data": {
                        "projections": [{
                            "field": {
                                "Aggregation": {
                                    "Expression": {"Column": {"Expression": {"SourceRef": {"Entity": "Service"}}, "Property": "CY Qty"}},
                                    "Function": 0,
                                }
                            },
                            "queryRef": hero_qref,
                            "nativeQueryRef": "CY Qty",
                        }]
                    }
                }
            },
            "objects": {
                "referenceLabel": [
                    {"properties": {"backgroundShow": {"expr": {"Literal": {"Value": "false"}}}}, "selector": {"id": "default"}},
                    {
                        "properties": {"value": {"expr": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}}, "Property": "Delta PY"}}}},
                        "selector": {"data": [{"dataViewWildcard": {"matchingOption": 0}}], "metadata": hero_qref, "id": "field-kpi-ref-0", "order": 0},
                    },
                    {
                        "properties": {"value": {"expr": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}}, "Property": "PY Base"}}}},
                        "selector": {"data": [{"dataViewWildcard": {"matchingOption": 0}}], "metadata": hero_qref, "id": "field-kpi-ref-1", "order": 1},
                    },
                ],
                "referenceLabelTitle": [
                    {"properties": {"show": {"expr": {"Literal": {"Value": "false"}}}}, "selector": {"metadata": hero_qref, "id": "field-kpi-ref-0"}},
                    {
                        "properties": {
                            "show": {"expr": {"Literal": {"Value": "true"}}},
                            "titleContentType": {"expr": {"Literal": {"Value": "'custom'"}}},
                            "titleText": {"expr": {"Literal": {"Value": "'vs PY'"}}},
                        },
                        "selector": {"metadata": hero_qref, "id": "field-kpi-ref-1"},
                    },
                ],
            },
        },
    }
    report_parts = {vpath: json.dumps(vis)}
    model_parts = {
        "definition/tables/_Measures.tmdl": (
            "table _Measures\n"
            "\tmeasure 'Delta PY' = 1\n"
            "\tmeasure 'PY Base' = 2\n"
            "\tmeasure 'Delta Goal' = 3\n"
            "\tmeasure 'Goal Base' = 4\n"
            "\tpartition _Measures = calculated\n"
            "\t\tmode: import\n"
            "\t\tsource = ROW(\"x\", 1)\n"
        )
    }

    # 1. Row-predicate wrap covers both Data projection and both referenceLabel entries.
    rebuilt_wrap = {"candidate_records": [{"visual": "v-kpi", "worksheet": "KPI"}]}
    res_report = {
        "filter_bindings": {
            "Keep": {
                "status": "translated",
                "visuals": ["KPI"],
                "row_filter": {"table": "Service", "predicate_dax": "'Service'[Active] = TRUE()"},
            }
        }
    }
    wrapped_rep, wrapped_mod, row_wraps = M._apply_row_predicate_wrapped_measures(
        report_parts, model_parts, rebuilt_wrap, res_report)
    assert row_wraps and row_wraps[0]["wrapped"] == 3
    wj = json.loads(wrapped_rep[vpath])
    wrefs = [e for e in wj["visual"]["objects"]["referenceLabel"] if "value" in (e.get("properties") or {})]
    assert all("filtered" in e["properties"]["value"]["expr"]["Measure"]["Property"] for e in wrefs)

    # 2. Sheet swap merges all 3 slots (1 hero + 2 referenceLabels) and switches "vs PY" <-> "vs Goal".
    rebuilt_swap = {
        "ir": {
            "dashboard_swap_pairs": [{
                "dashboard": "Service Delivery",
                "page_name": "p1",
                "param_id": "Parameter 1",
                "param_caption": "Show vs",
                "active_ws": "KPI PY",
                "collapsed_ws": "KPI Goal",
                "active_val": "1",
                "collapsed_val": "2",
                "active_visuals": ["v-kpi"],
                "collapsed_visual_type": "card",
                "collapsed_kpi_prefixes": [None, "", "vs Goal"],
                "collapsed_state": {
                    "Values": {
                        "projections": [
                            vis["visual"]["query"]["queryState"]["Data"]["projections"][0],
                            {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}}, "Property": "Delta Goal"}}},
                            {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}}, "Property": "Goal Base"}}},
                        ]
                    }
                },
            }]
        }
    }
    param_binding = {
        "flags": {},
        "values": {
            "Parameter 1": {
                "table": "Show vs",
                "measure": "Show vs Value",
                "caption": "Show vs",
                "datatype": "integer",
            }
        },
    }
    swapped_rep, swapped_mod, merges = M._apply_parameter_sheet_swap_merges(
        report_parts, model_parts, rebuilt_swap, param_binding)
    assert len(merges) == 1
    sj = json.loads(swapped_rep[vpath])
    srefs = [e for e in sj["visual"]["objects"]["referenceLabel"] if "value" in (e.get("properties") or {})]
    assert all("(Swap)" in e["properties"]["value"]["expr"]["Measure"]["Property"] for e in srefs)
    stitle = next(
        e for e in sj["visual"]["objects"]["referenceLabelTitle"]
        if (e.get("selector") or {}).get("id") == "field-kpi-ref-1"
    )
    lbl_prop = stitle["properties"]["titleText"]["expr"]["Measure"]["Property"]
    assert "(Swap)" in lbl_prop
    tmdl = swapped_mod["definition/tables/_Measures.tmdl"]
    assert '"vs PY"' in tmdl and '"vs Goal"' in tmdl
