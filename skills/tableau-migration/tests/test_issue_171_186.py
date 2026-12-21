"""Regression tests for #171 (parameter-driven measure-swap Field Parameters) and #186 (layout fit)."""

import copy
import glob
import json
import os
import sys
import xml.etree.ElementTree as ET

import pytest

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


@pytest.mark.parametrize("member_at_datasource", [False, True], ids=["worksheet-member", "datasource-member"])
def test_171_measure_swap_field_parameter_and_visual_binding(tmp_path, member_at_datasource):
    """Parameter-driven Measure Values swap referencing internal calc IDs emits NAMEOF Field
    Parameter + bound chart with valid _Measures seed Entity (no null Entity / no ref drops)."""
    in_d = tmp_path / "in"
    out_d = tmp_path / "out"
    in_d.mkdir()
    root = ET.fromstring(_TWB_PARAM_MEASURE_SWAP)
    if member_at_datasource:
        dep = root.find(".//worksheet/table/view/datasource-dependencies")
        dep.remove(dep.find("column[@name='[Calculation_100]']"))
        member = dep.find("column-instance[@column='[Calculation_100]']")
        dep.remove(member)
        root.find("./datasources/datasource[@name='federated.ord1']").append(member)
    ET.ElementTree(root).write(in_d / "SwapMeasure.twb", encoding="utf-8")

    rep = E.migrate_estate(E.LocalFilesSource(str(in_d)), str(out_d))
    wb = rep["workbooks"][0]
    assert wb.get("pbip_ref_drops") == []

    # Field parameter table emitted with NAMEOF references to the display measure captions.
    fp_files = glob.glob(str(out_d / "pbip" / "**" / "Selected Measure.tmdl"), recursive=True)
    assert fp_files, "Expected Selected Measure.tmdl Field Parameter table"
    fp_tmdl = open(fp_files[0], encoding="utf-8").read()
    assert "NAMEOF([Total Sales])" in fp_tmdl
    assert "NAMEOF([Total Profit])" in fp_tmdl
    assert all(f"sourceColumn: [Value{i}]" in fp_tmdl for i in (1, 2, 3))

    # Both slicer and Field-Parameter-bound chart emitted, with non-null Entity on seed projection.
    visuals = []
    for vj in glob.glob(str(out_d / "pbip" / "**" / "visual.json"), recursive=True):
        visuals.append(json.loads(open(vj, encoding="utf-8-sig").read()))
    by_type = {v["visual"]["visualType"]: v for v in visuals}
    assert "slicer" in by_type
    assert "clusteredColumnChart" in by_type

    y_spec = by_type["clusteredColumnChart"]["visual"]["query"]["queryState"]["Y"]
    [binding] = y_spec["fieldParameters"]
    assert binding["parameterExpr"]["Column"] == {
        "Expression": {"SourceRef": {"Entity": "Selected Measure"}},
        "Property": "Selected Measure"}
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


def _build_swap(xml, tmp_path, *, with_data=False):
    source = tmp_path / "in"
    source.mkdir()
    if with_data:
        csv = source / "Orders.csv"
        csv.write_text("Region,Sales,Profit\nNorth,100,10\nNorth,20,3\n"
                       "South,30,8\nSouth,170,2\n", encoding="utf-8")
        connection = xml.find("./datasources/datasource[@name='federated.ord1']/connection")
        entry = connection.find("named-connections/named-connection")
        entry.set("name", "textscan.1")
        connection_def = entry.find("connection")
        connection_def.attrib.clear()
        connection_def.attrib.update({"class": "textscan", "directory": str(source), "filename": csv.name})
        connection.find("relation").attrib.update({"connection": "textscan.1", "table": "[Orders#csv]"})
    ET.ElementTree(xml).write(source / "Swap.twb", encoding="utf-8")
    out = tmp_path / "out"
    [wb] = E.migrate_estate(E.LocalFilesSource(str(source)), str(out))["workbooks"]
    assert wb["pbip_status"] == "built"
    project = (out / wb["pbip_folder"]).parent
    [report] = project.glob("*.Report")
    [model] = project.glob("*.SemanticModel")
    visuals = [json.loads(p.read_bytes())["visual"]
               for p in report.glob("definition/pages/*/visuals/*/visual.json")]
    tables = {p.stem: p.read_text(encoding="utf-8-sig")
              for p in (model / "definition" / "tables").glob("*.tmdl")}
    return wb, visuals, tables


def _swap_calc(root, calc_id, formula):
    columns = root.findall(f".//column[@name='[Calculation_{calc_id}]']/calculation")
    assert columns
    for column in columns:
        column.set("formula", formula)


def _replace_with_plain_picker(monkeypatch):
    monkeypatch.setattr(E, "_param_slicers_from_workbook", lambda *_: {
        "[Parameter 1]": {"table": "Orders", "column": "Region", "single_select": True},
    })


@pytest.mark.parametrize(("second_uses_existing_measures", "override_picker"),
                         [(True, False), (False, False), (True, True)],
                         ids=["two-swaps", "swap-and-dispatcher", "disconnected-scalar-picker"])
def test_171_one_picker_controls_both_charts(tmp_path, monkeypatch, second_uses_existing_measures, override_picker):
    root = ET.fromstring(_TWB_PARAM_MEASURE_SWAP)
    root.find("./datasources/datasource[@name='Parameters']/column").set("value", '"Profit"')
    ds = root.find("./datasources/datasource[@name='federated.ord1']")
    for calc_id, caption, field in ((20, "Average Sales", "Sales"), (21, "Average Profit", "Profit")):
        col = ET.SubElement(ds, "column", name=f"[Calculation_{calc_id}]", caption=caption,
                            datatype="real", role="measure", type="quantitative")
        ET.SubElement(col, "calculation", {"class": "tableau", "formula": f"AVG([{field}])"})

    worksheet = copy.deepcopy(root.find("./worksheets/worksheet"))
    worksheet.set("name", "Average Measure Swap Chart")
    root.find("worksheets").append(worksheet)
    dep = worksheet.find("table/view/datasource-dependencies")
    source_calc = copy.deepcopy(ds.find("column[@name='[Calculation_100]']"))
    source_calc.set("name", "[Calculation_200]")
    source_calc.set("caption", "Selected Average")
    sales, profit = ("[Calculation_20]", "[Calculation_21]") if second_uses_existing_measures else (
        "AVG([Sales])", "AVG([Profit])")
    source_calc.find("calculation").set(
        "formula", f'CASE [Parameters].[Select Measure] WHEN "Sales" THEN {sales} '
                   f'WHEN "Profit" THEN {profit} END')
    ds.append(source_calc)
    dep.remove(dep.find("column[@name='[Calculation_100]']"))
    dep.append(copy.deepcopy(source_calc))
    instance = dep.find("column-instance[@column='[Calculation_100]']")
    instance.set("column", "[Calculation_200]")
    instance.set("name", "[usr:Calculation_200:qk]")
    worksheet.find("table/view/filter/groupfilter").set(
        "member", '"[federated.ord1].[usr:Calculation_200:qk]"')
    zones = root.find("./dashboards/dashboard/zones/zone")
    zones.find("zone[@id='2']").set("w", "40000")
    ET.SubElement(zones, "zone", id="4", name=worksheet.get("name"),
                  w="40000", h="80000", x="40000", y="0")

    if override_picker:
        _replace_with_plain_picker(monkeypatch)
    wb, visuals, tables = _build_swap(root, tmp_path, with_data=True)
    assert not wb["pbip_ref_drops"]
    assert not wb.get("visuals_projecting_stub_measures")
    [slicer] = [v for v in visuals if v["visualType"] == "slicer"]
    [picker] = slicer["query"]["queryState"]["Values"]["projections"]
    assert """SELECTEDVALUE('Select Measure'[Select Measure], "Profit")""" in tables["Select Measure"]
    assert not any("ParameterMetadata" in t for t in tables.values())
    if override_picker:
        assert picker["queryRef"] == "Orders.Region"
        assert visuals == [slicer]
        items = [i for i in wb["remediation_worklist"]["items"] if i["category"] == "measure_selector"]
        assert len(items) == 2 and all(i["visual"] is None for i in items)
        assert {i["worksheet"] for i in items} == {"Measure Swap Chart", "Average Measure Swap Chart"}
        return
    assert picker["queryRef"] == "Select Measure.Select Measure"
    [selection] = slicer["objects"]["selection"]
    assert selection["properties"]["strictSingleSelect"]["expr"]["Literal"]["Value"] == "true"
    charts = [v for v in visuals if v["visualType"] == "clusteredColumnChart"]
    assert len(charts) == 2
    y = [v["query"]["queryState"]["Y"] for v in charts]
    assert all(not spec.get("fieldParameters") for spec in y)
    assert {p["queryRef"] for spec in y for p in spec["projections"]} == {
        "_Measures.Selected Measure", "_Measures.Selected Average"}
    expected = {
        "Selected Measure": ("[Total Sales]", "[Total Profit]"),
        "Selected Average": ("[Average Sales]", "[Average Profit]") if second_uses_existing_measures else (
            "AVERAGE('Orders'[Sales])", "AVERAGE('Orders'[Profit])"),
    }
    for measure, (sales, profit) in expected.items():
        [line] = [line.strip() for line in tables["_Measures"].splitlines()
                  if line.strip().startswith(f"measure '{measure}' = ")]
        assert line.split(" = ", 1)[1] == (
            f'IF(EXACT([Select Measure Value], "Sales"), {sales}, '
            f'IF(EXACT([Select Measure Value], "Profit"), {profit}))')
    assert not wb["remediation_worklist"]["items"]


def test_171_static_measure_names_does_not_infer_a_parameter_link(tmp_path):
    root = ET.fromstring(_TWB_PARAM_MEASURE_SWAP)
    ds = root.find("./datasources/datasource[@name='federated.ord1']")
    view = root.find("./worksheets/worksheet/table/view")
    view.remove(view.find("datasource-dependencies"))
    for name in ("Sales", "Profit"):
        ET.SubElement(ds, "column", name=f"[{name}]", datatype="real", role="measure")
        ET.SubElement(ds, "column-instance", name=f"[sum:{name}:qk]", column=f"[{name}]", derivation="Sum")
    flt = view.find("filter")
    flt.set("column", "[:Measure Names]")
    flt[:] = [ET.Element("groupfilter", function="member", member=f'"[federated.ord1].[sum:{n}:qk]"')
              for n in ("Sales", "Profit")]
    root.find("./worksheets/worksheet/table/cols").text = "[federated.ord1].[:Measure Names]"
    _swap_calc(root, 100, 'CASE [Parameters].[Parameter 1] WHEN "Sales" THEN SUM([Sales]) '
                          'WHEN "Profit" THEN SUM([Profit]) END')

    wb, visuals, tables = _build_swap(root, tmp_path)
    assert [v["visualType"] for v in visuals] == ["slicer"]
    assert "measure 'Selected Measure' = IF(" in tables["_Measures"]
    assert not any("ParameterMetadata" in t for t in tables.values())
    items = [i for i in wb["remediation_worklist"]["items"] if i["worksheet"] == "Measure Swap Chart"]
    [item] = items
    assert item["visual"] is None
    assert "small multiples" in item["reason"]
    assert "Field Parameter" in item["remediation"] and "SELECTEDVALUE" in item["remediation"]


def test_171_untranslated_member_is_not_emitted_as_a_working_selector(tmp_path):
    root = ET.fromstring(_TWB_PARAM_MEASURE_SWAP)
    _swap_calc(root, 100, 'CASE [Parameters].[Parameter 1] WHEN "Sales" THEN SUM([MissingSales]) '
                          'WHEN "Profit" THEN SUM([MissingProfit]) END')

    wb, visuals, tables = _build_swap(root, tmp_path)
    assert [v["visualType"] for v in visuals] == ["slicer"]
    assert "measure 'Selected Measure' = BLANK()" in tables["_Measures"]
    [item] = [i for i in wb["remediation_worklist"]["items"] if i["category"] == "measure_selector"]
    assert item["worksheet"] == "Measure Swap Chart" and item["visual"] is None
    assert "Selected Measure" in item["reason"] and "worksheet not emitted" in item["reason"]
    assert "SELECTEDVALUE" in item["remediation"]


def test_171_native_field_parameter_requires_its_own_picker(tmp_path, monkeypatch):
    root = ET.fromstring(_TWB_PARAM_MEASURE_SWAP)
    # Exercise the report override for a parameter also used as a plain column filter:
    # the model still emits the swap table, but the only reported picker no longer reads it.
    _replace_with_plain_picker(monkeypatch)
    wb, visuals, tables = _build_swap(root, tmp_path)
    assert "ParameterMetadata" in tables["Selected Measure"]
    [slicer] = visuals
    [picker] = slicer["query"]["queryState"]["Values"]["projections"]
    assert slicer["visualType"] == "slicer" and picker["queryRef"] == "Orders.Region"
    [item] = [i for i in wb["remediation_worklist"]["items"] if i["category"] == "measure_selector"]
    assert item["visual"] is None and "worksheet not emitted" in item["reason"]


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
