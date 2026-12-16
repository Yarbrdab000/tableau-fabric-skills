"""Regression tests for #171 (parameter-driven measure-swap Field Parameters) and #186 (layout fit)."""

import glob
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import migrate_estate as E  # noqa: E402
import parameters as P  # noqa: E402
import pbir_lint as PL  # noqa: E402
import twb_to_pbir as T  # noqa: E402


_TWB_PARAM_MEASURE_SWAP = """<?xml version='1.0' encoding='utf-8' ?>
<workbook version='18.1'>
  <datasources>
    <datasource hasconnection='false' inline='true' name='Parameters' version='18.1'>
      <column caption='Select Measure' datatype='string' name='[Parameter 1]' param-domain-type='list' role='measure' type='nominal' value='&quot;Sales&quot;'>
        <calculation class='tableau' formula='&quot;Sales&quot;' />
        <members><member value='&quot;Sales&quot;' /><member value='&quot;Profit&quot;' /></members>
      </column>
    </datasource>
    <datasource caption='Orders' name='federated.ord1' version='18.1'>
      <connection class='federated'>
        <named-connections><named-connection caption='db' name='sqlserver.1'><connection class='sqlserver' dbname='SalesDB' server='srv' /></named-connection></named-connections>
        <relation connection='sqlserver.1' name='Orders' table='[dbo].[Orders]' type='table' />
        <metadata-records>
          <metadata-record class='column'><remote-name>Region</remote-name><local-name>[Region]</local-name><parent-name>[Orders]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>Sales</remote-name><local-name>[Sales]</local-name><parent-name>[Orders]</parent-name><local-type>real</local-type></metadata-record>
          <metadata-record class='column'><remote-name>Profit</remote-name><local-name>[Profit]</local-name><parent-name>[Orders]</parent-name><local-type>real</local-type></metadata-record>
        </metadata-records>
      </connection>
      <column caption='Total Sales' datatype='real' name='[Calculation_10]' role='measure' type='quantitative'><calculation class='tableau' formula='SUM([Sales])' /></column>
      <column caption='Total Profit' datatype='real' name='[Calculation_11]' role='measure' type='quantitative'><calculation class='tableau' formula='SUM([Profit])' /></column>
      <column caption='Selected Measure' datatype='real' name='[Calculation_100]' role='measure' type='quantitative'><calculation class='tableau' formula='CASE [Parameters].[Parameter 1] WHEN &quot;Sales&quot; THEN [Calculation_10] WHEN &quot;Profit&quot; THEN [Calculation_11] END' /></column>
    </datasource>
  </datasources>
  <worksheets>
    <worksheet name='Measure Swap Chart'>
      <table>
        <view>
          <datasources><datasource caption='Orders' name='federated.ord1' /><datasource name='Parameters' /></datasources>
          <datasource-dependencies datasource='federated.ord1'>
            <column caption='Total Sales' datatype='real' name='[Calculation_10]' role='dimension' type='quantitative'><calculation class='tableau' formula='SUM([Sales])' /></column>
            <column caption='Total Profit' datatype='real' name='[Calculation_11]' role='dimension' type='quantitative'><calculation class='tableau' formula='SUM([Profit])' /></column>
            <column caption='Selected Measure' datatype='real' name='[Calculation_100]' role='measure' type='quantitative'><calculation class='tableau' formula='CASE [Parameters].[Parameter 1] WHEN &quot;Sales&quot; THEN [Calculation_10] WHEN &quot;Profit&quot; THEN [Calculation_11] END' /></column>
            <column datatype='string' name='[Region]' role='dimension' type='nominal' />
            <column-instance column='[Region]' derivation='None' name='[none:Region:nk]' pivot='key' type='nominal' />
            <column-instance column='[Calculation_100]' derivation='User' name='[usr:Calculation_100:qk]' pivot='key' type='quantitative' />
          </datasource-dependencies>
          <filter class='categorical' column='[federated.ord1].[:Measure Names]'>
            <groupfilter function='member' level='[:Measure Names]' member='&quot;[federated.ord1].[usr:Calculation_100:qk]&quot;' />
          </filter>
        </view>
        <panes><pane><mark class='Bar' /></pane></panes>
        <rows>[federated.ord1].[Multiple Values]</rows>
        <cols>[federated.ord1].[none:Region:nk]</cols>
      </table>
    </worksheet>
  </worksheets>
  <dashboards>
    <dashboard name='Swap Dash'>
      <size maxheight='600' maxwidth='1000' minheight='600' minwidth='1000' />
      <zones>
        <zone h='100000' id='1' w='100000' x='0' y='0'>
          <zone h='80000' id='2' name='Measure Swap Chart' w='80000' x='0' y='0' />
          <zone h='20000' id='3' mode='compact' param='[Parameters].[Parameter 1]' type-v2='paramctrl' w='20000' x='80000' y='0' />
        </zone>
      </zones>
    </dashboard>
  </dashboards>
</workbook>
"""


def test_171_measure_swap_field_parameter_and_visual_binding(tmp_path):
    """Parameter-driven Measure Values swap referencing internal calc IDs emits NAMEOF Field
    Parameter + bound chart with valid _Measures seed Entity (no null Entity / no ref drops)."""
    in_d = tmp_path / "in"
    out_d = tmp_path / "out"
    in_d.mkdir()
    (in_d / "SwapMeasure.twb").write_text(_TWB_PARAM_MEASURE_SWAP, encoding="utf-8")

    rep = E.migrate_estate(E.LocalFilesSource(str(in_d)), str(out_d))
    wb = rep["workbooks"][0]
    assert wb.get("pbip_ref_drops") == []

    # Field parameter table emitted with NAMEOF references to the display measure captions.
    fp_files = glob.glob(str(out_d / "pbip" / "**" / "Selected Measure.tmdl"), recursive=True)
    assert fp_files, "Expected Selected Measure.tmdl Field Parameter table"
    fp_tmdl = open(fp_files[0], encoding="utf-8").read()
    assert "NAMEOF([Total Sales])" in fp_tmdl
    assert "NAMEOF([Total Profit])" in fp_tmdl

    # Both slicer and Field-Parameter-bound chart emitted, with non-null Entity on seed projection.
    visuals = []
    for vj in glob.glob(str(out_d / "pbip" / "**" / "visual.json"), recursive=True):
        visuals.append(json.loads(open(vj, encoding="utf-8-sig").read()))
    by_type = {v["visual"]["visualType"]: v for v in visuals}
    assert "slicer" in by_type
    assert "clusteredColumnChart" in by_type

    y_spec = by_type["clusteredColumnChart"]["visual"]["query"]["queryState"]["Y"]
    assert y_spec.get("fieldParameters"), "Chart Y role must carry fieldParameters binding"
    seed = y_spec["projections"][0]
    assert seed["field"]["Measure"]["Expression"]["SourceRef"]["Entity"] == "_Measures"
    assert seed["queryRef"] == "_Measures.Total Sales"


def test_171_field_locator_resolves_internal_measure_aliases():
    loc = P.field_locator_from_resolver(
        lambda _f: None,
        measure_names=["Total Sales", "Total Profit"],
        measure_aliases={"Calculation_10": "Total Sales", "[Calculation_11]": "Total Profit"},
    )
    assert loc("Calculation_10") == (None, "Total Sales", True)
    assert loc("Calculation_11") == (None, "Total Profit", True)
    assert loc("Total Sales") == (None, "Total Sales", True)
    assert loc("Unknown") is None


def test_186_lint_catches_tiny_orphan_chart_and_unreadable_narrow_table():
    tiny_chart = {
        "visual": {"visualType": "clusteredBarChart", "query": {"queryState": {"Y": {"projections": []}}}},
        "position": {"x": 0, "y": 0, "width": 250, "height": 12.26},
    }
    narrow_table = {
        "visual": {
            "visualType": "tableEx",
            "query": {
                "queryState": {
                    "Values": {
                        "projections": [
                            {"queryRef": f"T.C{i}", "nativeQueryRef": f"Col {i}"}
                            for i in range(10)
                        ]
                    }
                }
            },
        },
        "position": {"x": 0, "y": 0, "width": 137, "height": 400},
    }
    # Table with 3 visible columns + 3 hidden color-driver columns in 137px is readable (45.7px/col).
    hidden_color_table = {
        "visual": {
            "visualType": "tableEx",
            "query": {
                "queryState": {
                    "Values": {
                        "projections": [
                            {"queryRef": "T.A", "nativeQueryRef": "A"},
                            {"queryRef": "T.B", "nativeQueryRef": "B"},
                            {"queryRef": "T.C", "nativeQueryRef": "C"},
                            {"queryRef": "_Measures.A (Color)", "nativeQueryRef": "A (Color)"},
                            {"queryRef": "_Measures.BColorRule", "nativeQueryRef": "BColorRule"},
                            {"queryRef": "T.HiddenZero", "nativeQueryRef": "HiddenZero"},
                        ]
                    }
                }
            },
            "objects": {
                "columnWidth": [
                    {"selector": {"metadata": "T.HiddenZero"},
                     "properties": {"value": {"expr": {"Literal": {"Value": "0D"}}}}}
                ]
            },
        },
        "position": {"x": 0, "y": 0, "width": 137, "height": 400},
    }
    parts = {
        "definition/pages/p1/visuals/v_chart/visual.json": json.dumps(tiny_chart),
        "definition/pages/p1/visuals/v_narrow/visual.json": json.dumps(narrow_table),
        "definition/pages/p1/visuals/v_ok/visual.json": json.dumps(hidden_color_table),
    }
    probs = PL._lint_layout_fit(parts)
    assert any("PBIR_CHART_HEIGHT_BELOW_FLOOR" in p and "v_chart" in p for p in probs), probs
    assert any("PBIR_TABLE_WIDTH_BELOW_COLUMN_FLOOR" in p and "v_narrow" in p for p in probs), probs
    assert not any("v_ok" in p for p in probs), probs


def test_186_worksheet_visible_col_count_excludes_color_drivers():
    ws = {
        "visual_type": T.VT_TABLE,
        "rows": [
            {"entity": "T", "property": "A", "caption": "A"},
            {"entity": "T", "property": "B", "caption": "B"},
        ],
        "cols": [],
        "values": [
            {"entity": "_Measures", "property": "M1", "caption": "M1"},
            {"entity": "_Measures", "property": "M2", "caption": "M2"},
            {"entity": "_Measures", "property": "M1 (Color)", "caption": "M1 (Color)"},
        ],
        "text": [],
    }
    assert T._worksheet_visible_col_count(ws) == 4
