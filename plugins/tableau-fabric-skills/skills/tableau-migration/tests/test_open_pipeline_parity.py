"""Regression tests for Open Pipeline parity pass 1 (2.441.0):

1. Bare dimensioned ``{FIXED [Id]: AGG(...)}`` wraps with an unambiguous outer shelf aggregation
   from ``calc_outer_aggs`` (e.g. SUM / AVG -> SUMX / AVERAGEX over SUMMARIZE) instead of evaluating
   bare ALLEXCEPT MAX across all rows on KPI cards.
2. Bar / column charts whose Color encoding equals their SOLE Category dimension keep the dimension
   on Category (and apply per-member mark colors via dataPoint fills) instead of emptying Category
   into Series and dropping the visual.
3. ``zone_tree`` handles legacy ``type='layout-flow'`` / ``type='layout-basic'`` attributes and
   orders tiled flow children by coordinate rather than XML document order.
4. Dashboard ``type='text'`` zones resolve ``<Sheet Name>`` / ``<Dashboard Name>`` to the dashboard
   name rather than emitting literal ``<Sheet Name>``.
"""
import xml.etree.ElementTree as ET

import assemble_model as AM
import twb_to_pbir as T2P
import zone_tree as ZT


_FIXED_TDS = """<?xml version='1.0' encoding='utf-8'?>
<datasource formatted-name='Opps'>
  <connection class='federated'>
    <named-connections>
      <named-connection name='textscan.1'>
        <connection class='textscan' directory='Data' filename='Opps.csv' />
      </named-connection>
    </named-connections>
    <relation connection='textscan.1' name='Opportunities' table='[Opps#csv]' type='table' />
    <metadata-records>
      <metadata-record class='column'>
        <remote-name>Id</remote-name><local-name>[Opportunity ID]</local-name>
        <parent-name>[Opportunities]</parent-name><local-type>string</local-type>
      </metadata-record>
      <metadata-record class='column'>
        <remote-name>ExpectedRevenue</remote-name><local-name>[Expected Amount]</local-name>
        <parent-name>[Opportunities]</parent-name><local-type>real</local-type>
      </metadata-record>
      <metadata-record class='column'>
        <remote-name>CreatedDate</remote-name><local-name>[CreatedDate]</local-name>
        <parent-name>[Opportunities]</parent-name><local-type>datetime</local-type>
      </metadata-record>
    </metadata-records>
  </connection>
</datasource>"""


def test_bare_dimensioned_fixed_lod_wraps_with_unambiguous_shelf_outer_agg():
    calcs = [
        {
            "name": "Total Expected Amount",
            "internal_name": "Calculation_1",
            "formula": "// comment\r\n{ FIXED [Opportunity ID]: MAX([Expected Amount]) }",
            "role": "measure",
        },
        {
            "name": "Age of Opportunity",
            "internal_name": "Calculation_2",
            "formula": "{FIXED [Opportunity ID]: MAX(DATEDIFF('day', [CreatedDate], TODAY()))}",
            "role": "measure",
        },
    ]
    out = AM.migrate_tds_to_semantic_model(
        _FIXED_TDS, model_name="Opps", calcs=calcs,
        calc_outer_aggs={"calculation_1": "SUM", "calculation_2": "AVG"})
    mtmdl = out["parts"]["definition/tables/_Measures.tmdl"]
    assert (
        "measure 'Total Expected Amount' = "
        "SUMX(SUMMARIZE('Opportunities', 'Opportunities'[Id]), CALCULATE(MAX('Opportunities'[ExpectedRevenue])))"
    ) in mtmdl
    assert (
        "measure 'Age of Opportunity' = "
        "AVERAGEX(SUMMARIZE('Opportunities', 'Opportunities'[Id]), "
        "CALCULATE(MAXX('Opportunities', DATEDIFF('Opportunities'[CreatedDate], TODAY(), DAY))))"
    ) in mtmdl


def test_bar_chart_colored_by_sole_category_keeps_category_and_applies_palette():
    twb = """<?xml version='1.0' encoding='utf-8'?>
<workbook>
  <datasources>
    <datasource name='ds1' caption='Opps'>
      <connection class='federated'>
        <named-connections><named-connection name='c1'><connection class='textscan' directory='D' filename='O.csv'/></named-connection></named-connections>
        <relation connection='c1' name='Opportunities' table='[O#csv]' type='table'/>
      </connection>
      <column name='[Stage]' datatype='string' role='dimension' type='nominal'/>
      <column name='[Id]' datatype='string' role='dimension' type='nominal'/>
      <style>
        <style-rule element='mark'>
          <encoding attr='color' field='[none:Stage:nk]' type='palette'>
            <map to='#2cb5c0'><bucket>&quot;Prospecting&quot;</bucket></map>
            <map to='#f89217'><bucket>&quot;Negotiation/Review&quot;</bucket></map>
          </encoding>
        </style-rule>
      </style>
    </datasource>
  </datasources>
  <worksheets>
    <worksheet name='Open Opportunities by Stage'>
      <table>
        <view>
          <datasources><datasource name='ds1' caption='Opps'/></datasources>
          <datasource-dependencies datasource='ds1'>
            <column name='[Stage]' datatype='string' role='dimension' type='nominal'/>
            <column name='[Id]' datatype='string' role='dimension' type='nominal'/>
            <column-instance column='[Stage]' derivation='None' name='[none:Stage:nk]' pivot='key' type='nominal'/>
            <column-instance column='[Id]' derivation='CountD' name='[ctd:Id:qk]' pivot='key' type='quantitative'/>
          </datasource-dependencies>
        </view>
        <panes>
          <pane>
            <mark class='Bar'/>
            <encodings><color column='[ds1].[none:Stage:nk]'/></encodings>
          </pane>
        </panes>
        <rows>[ds1].[none:Stage:nk]</rows>
        <cols>[ds1].[ctd:Id:qk]</cols>
      </table>
    </worksheet>
  </worksheets>
  <dashboards>
    <dashboard name='Open Pipeline'>
      <size maxheight='800' maxwidth='1200' sizing-mode='fixed'/>
      <zones>
        <zone id='1' type='layout-basic' x='0' y='0' w='100000' h='100000'>
          <zone id='2' type='text' x='0' y='0' w='40000' h='10000'>
            <formatted-text><run>&lt;Sheet Name&gt;</run></formatted-text>
          </zone>
          <zone id='3' name='Open Opportunities by Stage' x='0' y='15000' w='50000' h='80000'/>
        </zone>
      </zones>
    </dashboard>
  </dashboards>
</workbook>"""
    res = T2P.migrate_twb_to_pbir(twb, model_table="Opportunities")
    parts = res["parts"]
    vfiles = [p for p in parts if p.endswith("/visual.json")]
    import json
    visuals = [json.loads(parts[p]) for p in vfiles]
    bars = [v for v in visuals if v["visual"]["visualType"] == "clusteredBarChart"]
    assert len(bars) == 1
    qstate = bars[0]["visual"]["query"]["queryState"]
    assert "Category" in qstate and "Y" in qstate and "Series" not in qstate
    dp = bars[0]["visual"]["objects"]["dataPoint"]
    assert len(dp) == 2
    # Dashboard text zone <Sheet Name> resolves to the dashboard name ('Open Pipeline')
    tbs = [v for v in visuals if v["visual"]["visualType"] == "textbox"]
    tb_texts = [
        "".join(r.get("value", "") for p in v["visual"]["objects"]["general"][0]["properties"]["paragraphs"] for r in p.get("textRuns", []))
        for v in tbs
    ]
    assert "Open Pipeline" in tb_texts
    assert "<Sheet Name>" not in tb_texts


def test_zone_tree_legacy_type_and_coordinate_sorted_vstack():
    db_xml = """<dashboard name='Open Pipeline'>
      <zones>
        <zone id='1' type='layout-basic' x='0' y='0' w='100000' h='100000'>
          <zone id='45' type='layout-flow' param='vert' x='18000' y='24000' w='32000' h='75000'>
            <zone id='44' name='Bottom Chart' x='18000' y='45000' w='32000' h='54000'/>
            <zone id='40' name='Top Chart' x='18000' y='24000' w='32000' h='21000'/>
          </zone>
        </zone>
      </zones>
    </dashboard>"""
    tree = ZT.parse_zone_tree(ET.fromstring(db_xml))
    assert tree is not None
    root = tree["root"]
    assert root["kind"] == ZT.K_FRAME
    vstack = root["children"][0]
    assert vstack["kind"] == ZT.K_VSTACK
    # Coordinate order (y=24000 before y=45000), NOT XML order
    assert [c["zone_id"] for c in vstack["children"]] == ["40", "44"]
