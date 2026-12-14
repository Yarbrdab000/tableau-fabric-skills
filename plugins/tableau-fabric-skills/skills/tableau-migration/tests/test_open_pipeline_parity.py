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


# =============================================================================
# Pass 2 (2.442.0): Top-N table, hidden header, sort fallback, highlight fill,
# treemap palette, column Small Multiples, quick-filter titles, date slicer spacing,
# string banner card, Measure Names KPI strip aboveValue, style-clean outer aggs.
# =============================================================================
def test_pass2_topn_hidden_header_sort_highlight_treemap_small_multiples_and_slicers():
    import json
    import workbook_calc_usage as WCU

    twb = """<?xml version='1.0' encoding='utf-8'?>
<workbook>
  <datasources>
    <datasource name='ds1' caption='Opps'>
      <connection class='federated'>
        <named-connections><named-connection name='c1'><connection class='textscan' directory='D' filename='O.csv'/></named-connection></named-connections>
        <relation connection='c1' name='Opportunities' table='[O#csv]' type='table'/>
        <cols>
          <map key='[Opportunity ID]' value='[Opportunities].[Id]'/>
          <map key='[Name (Opportunities)]' value='[Opportunities].[Name]'/>
          <map key='[Expected Amount]' value='[Opportunities].[ExpectedRevenue]'/>
          <map key='[Stage]' value='[Opportunities].[StageName]'/>
          <map key='[Close Date]' value='[Opportunities].[CloseDate]'/>
          <map key='[Created Date]' value='[Opportunities].[CreatedDate]'/>
          <map key='[Name (User)]' value='[Manager].[Name]'/>
        </cols>
      </connection>
      <column name='[Opportunity ID]' datatype='string' role='dimension' type='nominal'/>
      <column name='[Name (Opportunities)]' datatype='string' role='dimension' type='nominal'/>
      <column name='[Expected Amount]' datatype='real' role='measure' type='quantitative'/>
      <column name='[Stage]' datatype='string' role='dimension' type='nominal'/>
      <column name='[Close Date]' datatype='date' role='dimension' type='ordinal'/>
      <column name='[Created Date]' datatype='datetime' role='dimension' type='ordinal'/>
      <column name='[Name (User)]' datatype='string' role='dimension' type='nominal'/>
      <column caption='Show Manager' name='[Calculation_100]' datatype='string' role='measure' type='nominal'>
        <calculation class='tableau' formula='&quot;All teams&quot;'/>
      </column>
      <column caption='Stage Days' name='[Calculation_200]' datatype='real' role='measure' type='quantitative'>
        <calculation class='tableau' formula='1'/>
      </column>
      <style>
        <style-rule element='mark'>
          <encoding attr='color' field='[none:Stage:nk]' type='palette'>
            <map to='#2cb5c0'><bucket>&quot;Prospecting&quot;</bucket></map>
            <map to='#f89217'><bucket>&quot;Negotiation/Review&quot;</bucket></map>
          </encoding>
          <encoding attr='color' field='[:Measure Names]' type='palette'>
            <map to='#1f77b4'><bucket>&quot;[ds1].[sum:Calculation_200:qk]&quot;</bucket></map>
          </encoding>
        </style-rule>
      </style>
    </datasource>
  </datasources>
  <worksheets>
    <worksheet name='Top 10 Opportunities'>
      <table>
        <view>
          <datasources><datasource name='ds1' caption='Opps'/></datasources>
          <datasource-dependencies datasource='ds1'>
            <column name='[Opportunity ID]' datatype='string' role='dimension' type='nominal'/>
            <column name='[Name (Opportunities)]' datatype='string' role='dimension' type='nominal'/>
            <column name='[Expected Amount]' datatype='real' role='measure' type='quantitative'/>
            <column name='[Stage]' datatype='string' role='dimension' type='nominal'/>
            <column-instance column='[Opportunity ID]' derivation='None' name='[none:Opportunity ID:nk]' pivot='key' type='nominal'/>
            <column-instance column='[Name (Opportunities)]' derivation='None' name='[none:Name (Opportunities):nk]' pivot='key' type='nominal'/>
            <column-instance column='[Expected Amount]' derivation='Sum' name='[sum:Expected Amount:qk]' pivot='key' type='quantitative'/>
            <column-instance column='[Expected Amount]' derivation='Max' name='[max:Expected Amount:qk]' pivot='key' type='quantitative'/>
            <column-instance column='[Stage]' derivation='None' name='[none:Stage:nk]' pivot='key' type='nominal'/>
          </datasource-dependencies>
          <filter class='categorical' column='[ds1].[none:Opportunity ID:nk]'>
            <groupfilter count='10' end='top' function='end' units='records'>
              <groupfilter direction='DESC' expression='MAX([Expected Amount])' function='order'>
                <groupfilter function='level-members' level='[none:Opportunity ID:nk]'/>
              </groupfilter>
            </groupfilter>
          </filter>
          <computed-sort column='[ds1].[none:Opportunity ID:nk]' direction='DESC' using='[ds1].[max:Expected Amount:qk]'/>
        </view>
        <style>
          <style-rule element='header'>
            <format attr='display' field='[ds1].[none:Opportunity ID:nk]' value='false'/>
          </style-rule>
        </style>
        <panes><pane><mark class='Square'/>
          <encodings>
            <color column='[ds1].[none:Stage:nk]'/>
            <text column='[ds1].[sum:Expected Amount:qk]'/>
          </encodings>
        </pane></panes>
        <rows>([ds1].[none:Opportunity ID:nk] / [ds1].[none:Name (Opportunities):nk])</rows>
        <cols/>
      </table>
    </worksheet>
    <worksheet name='Avg Days'>
      <table>
        <view>
          <datasources><datasource name='ds1' caption='Opps'/></datasources>
          <datasource-dependencies datasource='ds1'>
            <column name='[Stage]' datatype='string' role='dimension' type='nominal'/>
            <column caption='Stage Days' name='[Calculation_200]' datatype='real' role='measure' type='quantitative'>
              <calculation class='tableau' formula='1'/>
            </column>
            <column-instance column='[Stage]' derivation='None' name='[none:Stage:nk]' pivot='key' type='nominal'/>
            <column-instance column='[Calculation_200]' derivation='Avg' name='[avg:Calculation_200:qk]' pivot='key' type='quantitative'/>
          </datasource-dependencies>
        </view>
        <panes><pane><mark class='Automatic'/>
          <encodings>
            <size column='[ds1].[avg:Calculation_200:qk]'/>
            <color column='[ds1].[none:Stage:nk]'/>
            <text column='[ds1].[none:Stage:nk]'/>
          </encodings>
        </pane></panes>
        <rows/><cols/>
      </table>
    </worksheet>
    <worksheet name='Breakdown'>
      <table>
        <view>
          <datasources><datasource name='ds1' caption='Opps'/></datasources>
          <datasource-dependencies datasource='ds1'>
            <column name='[Stage]' datatype='string' role='dimension' type='nominal'/>
            <column name='[Opportunity ID]' datatype='string' role='dimension' type='nominal'/>
            <column name='[Close Date]' datatype='date' role='dimension' type='ordinal'/>
            <column name='[Created Date]' datatype='datetime' role='dimension' type='ordinal'/>
            <column name='[Name (User)]' datatype='string' role='dimension' type='nominal'/>
            <column-instance column='[Stage]' derivation='None' name='[none:Stage:nk]' pivot='key' type='nominal'/>
            <column-instance column='[Opportunity ID]' derivation='CountD' name='[ctd:Opportunity ID:qk]' pivot='key' type='quantitative'/>
            <column-instance column='[Close Date]' derivation='Day-Trunc' name='[tdy:Close Date:qk]' pivot='key' type='quantitative'/>
            <column-instance column='[Close Date]' derivation='None' name='[none:Close Date:qk]' pivot='key' type='quantitative'/>
            <column-instance column='[Created Date]' derivation='None' name='[none:Created Date:qk]' pivot='key' type='quantitative'/>
            <column-instance column='[Name (User)]' derivation='None' name='[none:Name (User):nk]' pivot='key' type='nominal'/>
          </datasource-dependencies>
          <filter class='quantitative' column='[ds1].[none:Close Date:qk]' included-values='in-range'><min>#2017-09-25#</min><max>#2018-01-09#</max></filter>
          <filter class='quantitative' column='[ds1].[none:Created Date:qk]' included-values='in-range'><min>#2017-11-08#</min><max>#2017-12-29#</max></filter>
          <filter class='categorical' column='[ds1].[none:Name (User):nk]'><groupfilter function='level-members' level='[none:Name (User):nk]'/></filter>
        </view>
        <style>
          <style-rule element='quick-filter'>
            <format attr='title' field='[ds1].[none:Name (User):nk]' value='Manager'/>
          </style-rule>
        </style>
        <panes><pane><mark class='Bar'/>
          <encodings><color column='[ds1].[none:Stage:nk]'/></encodings>
        </pane></panes>
        <rows>([ds1].[none:Stage:nk] * [ds1].[ctd:Opportunity ID:qk])</rows>
        <cols>[ds1].[tdy:Close Date:qk]</cols>
      </table>
    </worksheet>
    <worksheet name='Manager Banner'>
      <layout-options><title><formatted-text><run fontcolor='#9b9b9b'>&lt;[ds1].[usr:Calculation_100:nk]&gt;</run></formatted-text></title></layout-options>
      <table>
        <view>
          <datasources><datasource name='ds1' caption='Opps'/></datasources>
          <datasource-dependencies datasource='ds1'>
            <column caption='Show Manager' name='[Calculation_100]' datatype='string' role='measure' type='nominal'>
              <calculation class='tableau' formula='&quot;All teams&quot;'/>
            </column>
            <column-instance column='[Calculation_100]' derivation='User' name='[usr:Calculation_100:nk]' pivot='key' type='nominal'/>
          </datasource-dependencies>
        </view>
        <panes><pane><mark class='Text'/>
          <encodings><text column='[ds1].[usr:Calculation_100:nk]'/></encodings>
        </pane></panes>
        <rows/><cols/>
      </table>
    </worksheet>
  </worksheets>
  <dashboards>
    <dashboard name='Open Pipeline'>
      <size maxheight='900' maxwidth='1400' sizing-mode='fixed'/>
      <zones>
        <zone id='1' type='layout-basic' x='0' y='0' w='100000' h='100000'>
          <zone id='2' name='Manager Banner' show-title='false' x='35000' y='0' w='60000' h='8000'/>
          <zone id='3' name='Breakdown' param='[ds1].[none:Close Date:qk]' type='filter' x='1000' y='20000' w='18000' h='7000'/>
          <zone id='4' name='Breakdown' param='[ds1].[none:Created Date:qk]' type='filter' x='1000' y='27000' w='18000' h='7000'/>
          <zone id='5' mode='dropdown' name='Breakdown' param='[ds1].[none:Name (User):nk]' type='filter' x='1000' y='34000' w='18000' h='6000'/>
          <zone id='6' name='Breakdown' x='20000' y='20000' w='30000' h='75000'/>
          <zone id='7' name='Avg Days' x='52000' y='20000' w='45000' h='35000'/>
          <zone id='8' name='Top 10 Opportunities' x='52000' y='56000' w='45000' h='40000'/>
        </zone>
      </zones>
    </dashboard>
  </dashboards>
</workbook>"""

    # 1. extract_calc_outer_aggs ignores unused <datasource><style> buckets -> AVG (not ambiguous!)
    assert WCU.extract_calc_outer_aggs(twb) == {"calculation_200": "AVG"}

    res = T2P.migrate_twb_to_pbir(twb, model_table="Opportunities", field_map={
        "Opportunity ID": {"entity": "Opportunities", "property": "Id"},
        "Name (Opportunities)": {"entity": "Opportunities", "property": "Name"},
        "Expected Amount": {"entity": "Opportunities", "property": "ExpectedRevenue"},
        "Stage": {"entity": "Opportunities", "property": "StageName"},
        "Close Date": {"entity": "Opportunities", "property": "CloseDate"},
        "Created Date": {"entity": "Opportunities", "property": "CreatedDate"},
        "Name (User)": {"entity": "Manager", "property": "Name"},
    })
    parts = res["parts"]
    visuals = [json.loads(parts[p]) for p in parts if p.endswith("/visual.json")]

    # 2. Top 10 Opportunities tableEx: hidden Id dropped, TopN filter emitted, DESC sort on Sum(ExpectedRevenue), highlight backColor
    tbl = [v for v in visuals if v["visual"]["visualType"] == "tableEx"][0]
    qrefs = [p["queryRef"] for p in tbl["visual"]["query"]["queryState"]["Values"]["projections"]]
    assert qrefs == ["Opportunities.Name", "Sum(Opportunities.ExpectedRevenue)"]
    assert "Opportunities.Id" not in qrefs
    topn_flts = [f for f in tbl["filterConfig"]["filters"] if f.get("type") == "TopN"]
    assert len(topn_flts) == 1
    sub_q = topn_flts[0]["filter"]["From"][0]["Expression"]["Subquery"]["Query"]
    assert sub_q["Top"] == 10 and sub_q["OrderBy"][0]["Direction"] == 2
    assert tbl["visual"]["query"]["sortDefinition"]["sort"][0]["direction"] == "Descending"
    val_cf = tbl["visual"]["objects"]["values"]
    assert any("backColor" in e.get("properties", {}) and e.get("selector", {}).get("metadata") == "Sum(Opportunities.ExpectedRevenue)" for e in val_cf)

    # 3. Treemap carries exact per-member Stage dataPoint colors
    tm = [v for v in visuals if v["visual"]["visualType"] == "treemap"][0]
    assert len(tm["visual"]["objects"]["dataPoint"]) == 2

    # 4. Breakdown clusteredColumnChart: Rows Small Multiples (no duplicate in Series), custom 1-col layout, wildcard Conditional fill, hidden valueAxis title
    col = [v for v in visuals if v["visual"]["visualType"] == "clusteredColumnChart"][0]
    qs = col["visual"]["query"]["queryState"]
    assert "Rows" in qs and "Series" not in qs
    sml = col["visual"]["objects"]["smallMultiplesLayout"][0]["properties"]
    assert sml["layoutType"]["expr"]["Literal"]["Value"] == "'custom'"
    assert sml["columnCount"]["expr"]["Literal"]["Value"] == "1L"
    dp_col = col["visual"]["objects"]["dataPoint"][0]
    assert "Conditional" in dp_col["properties"]["fill"]["solid"]["color"]["expr"]
    assert dp_col["selector"]["data"][0]["dataViewWildcard"]["matchingOption"] == 1
    assert col["visual"]["objects"]["valueAxis"][0]["properties"]["showAxisTitle"]["expr"]["Literal"]["Value"] == "false"

    # 5. Slicers: Manager keeps Manager.Name binding (NOT Opportunities.Name) + custom title 'Manager', and date slicers do NOT overlap
    slicers = sorted([v for v in visuals if v["visual"]["visualType"] == "slicer"], key=lambda v: v["position"]["y"])
    assert len(slicers) == 3
    for a, b in zip(slicers, slicers[1:]):
        assert a["position"]["y"] + a["position"]["height"] <= b["position"]["y"] + 0.5
    mgr_slicer = slicers[2]
    assert mgr_slicer["visual"]["query"]["queryState"]["Values"]["projections"][0]["queryRef"] == "Manager.Name"
    assert mgr_slicer["visual"]["objects"]["header"][0]["properties"]["text"]["expr"]["Literal"]["Value"] == "'Manager'"

    # 6. Single-string show-title='false' banner card hides category label and inherits title color
    card = [v for v in visuals if v["visual"]["visualType"] == "cardVisual"][0]
    assert card["visual"]["objects"]["label"][0]["properties"]["show"]["expr"]["Literal"]["Value"] == "false"
    assert card["visual"]["objects"]["value"][0]["properties"]["fontColor"]["solid"]["color"]["expr"]["Literal"]["Value"] == "'#9b9b9b'"

