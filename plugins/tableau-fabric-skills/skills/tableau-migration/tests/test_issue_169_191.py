"""Regression tests for #169 (column-scoped slicer reflow & split-tile placement) and #191 (multi-field Category)."""

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import fidelity_oracle as FO  # noqa: E402
import twb_to_pbir as T  # noqa: E402


def _vis(name, vtype, x, y, w, h, z):
    return {
        "name": name,
        "position": {"x": float(x), "y": float(y), "width": float(w), "height": float(h), "z": z},
        "visual": {"visualType": vtype},
    }


def test_169_reflow_below_slicers_does_not_push_non_overlapping_side_column():
    """A left-column-only mid-page slicer colliding with left-column charts must reflow only
    the left column, leaving an unrelated right-column chart at its exact solved Y."""
    visuals = [
        _vis("slicer_left", "slicer", 600, 517, 185, 57, T._Z_SLICER),
        _vis("cap_left", "textbox", 24, 517, 750, 35, T._Z_CAPTION),
        _vis("left_a", "clusteredColumnChart", 24, 559, 217, 333, T._Z_CONTENT),
        _vis("left_b", "azureMap", 261, 559, 513, 333, T._Z_CONTENT),
        _vis("right_col", "clusteredBarChart", 792, 515, 792, 377, T._Z_CONTENT),
    ]
    T._reflow_worksheets_below_slicers(visuals, page_h=893.0)
    by_name = {v["name"]: v["position"] for v in visuals}
    # Right column has zero horizontal overlap with slicer_left / left column -> untouched!
    assert by_name["right_col"]["y"] == 515.0
    assert by_name["right_col"]["height"] == 377.0
    # Left column charts stay aligned together and clear of slicer_left (517 + 57 + 8 = 582).
    assert by_name["left_a"]["y"] >= 582.0
    assert by_name["left_b"]["y"] == by_name["left_a"]["y"]


def test_169_sandeep_1900x5000_sidebar_repro_has_zero_vertical_dead_gap():
    """Customer #169 Comment 3 zone tree (1900x5000, 15 stacked sidebar filters + header + content)
    must place Chart 1 right under content_header at y ~= 183.15px (no 623px/851px dead gap)."""
    filters_xml = "\n".join(
        f"          <zone h='1264' id='{10+i}' mode='dropdown' name='Chart 1' "
        f"param='[federated.1].[none:F{i}:nk]' type-v2='filter' w='9831' x='89725' y='{3663 + i*1264}' />"
        for i in range(15)
    )
    twb = f"""<?xml version='1.0' encoding='utf-8'?>
<workbook version='18.1'>
  <datasources>
    <datasource caption='DS' name='federated.1' version='18.1'>
      <connection class='federated'>
        <named-connections><named-connection caption='db' name='sqlserver.1'><connection class='sqlserver' dbname='D' server='S' /></named-connection></named-connections>
        <relation connection='sqlserver.1' name='T' table='[dbo].[T]' type='table' />
        <metadata-records>
          <metadata-record class='column'><remote-name>Cat</remote-name><local-name>[Cat]</local-name><parent-name>[T]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>Val</remote-name><local-name>[Val]</local-name><parent-name>[T]</parent-name><local-type>real</local-type></metadata-record>
        </metadata-records>
      </connection>
    </datasource>
  </datasources>
  <worksheets>
    <worksheet name='Header Table'><table><view><datasources><datasource caption='DS' name='federated.1'/></datasources><datasource-dependencies datasource='federated.1'><column datatype='string' name='[Cat]' role='dimension' type='nominal'/><column datatype='real' name='[Val]' role='measure' type='quantitative'/><column-instance column='[Cat]' derivation='None' name='[none:Cat:nk]' pivot='key' type='nominal'/><column-instance column='[Val]' derivation='Sum' name='[sum:Val:qk]' pivot='key' type='quantitative'/></datasource-dependencies></view><panes><pane><mark class='Text'/><encodings><text column='[federated.1].[sum:Val:qk]'/></encodings></pane></panes><rows>[federated.1].[none:Cat:nk]</rows><cols/></table></worksheet>
    <worksheet name='Chart 1'><table><view><datasources><datasource caption='DS' name='federated.1'/></datasources><datasource-dependencies datasource='federated.1'><column datatype='string' name='[Cat]' role='dimension' type='nominal'/><column datatype='real' name='[Val]' role='measure' type='quantitative'/><column-instance column='[Cat]' derivation='None' name='[none:Cat:nk]' pivot='key' type='nominal'/><column-instance column='[Val]' derivation='Sum' name='[sum:Val:qk]' pivot='key' type='quantitative'/></datasource-dependencies></view><panes><pane><mark class='Bar'/></pane></panes><rows>[federated.1].[sum:Val:qk]</rows><cols>[federated.1].[none:Cat:nk]</cols></table></worksheet>
  </worksheets>
  <dashboards>
    <dashboard name='Y Drift Repro'>
      <size sizing-mode='range' minheight='0' maxheight='5000' minwidth='0' maxwidth='1900' />
      <zones>
        <zone h='100000' id='1' type-v2='layout-basic' w='100000' x='0' y='0'>
          <zone h='99578' id='2' type-v2='layout-basic' w='99112' x='444' y='211'>
            <zone h='96126' id='3' type-v2='layout-flow' param='vert' w='9831' x='89725' y='3663'>
{filters_xml}
            </zone>
            <zone h='3452' id='40' type-v2='layout-flow' param='vert' w='89281' x='444' y='211'>
              <zone h='1764' id='41' type-v2='text' w='89281' x='444' y='211'><formatted-text><run>Title</run></formatted-text></zone>
              <zone h='1688' id='42' name='Header Table' w='89281' x='444' y='1975' />
            </zone>
            <zone h='96126' id='50' type-v2='layout-flow' param='vert' w='89281' x='444' y='3663'>
              <zone h='20000' id='51' name='Chart 1' w='89281' x='444' y='3663' />
            </zone>
          </zone>
        </zone>
      </zones>
    </dashboard>
  </dashboards>
</workbook>"""
    parts = T.emit_pbir(T.parse_twb(twb))
    charts = [
        json.loads(c) for p, c in parts.items()
        if p.endswith("visual.json") and json.loads(c)["visual"]["visualType"] == "clusteredColumnChart"
    ]
    assert len(charts) == 1
    assert abs(charts[0]["position"]["y"] - 183.15) <= 1.0


def test_169_fidelity_oracle_unions_split_sibling_tiles():
    """A 3-tile horizontal split occupying 100% of one Tableau zone scores 0.0px drift,
    not 450px ghost drift from measuring only the first tile."""
    twb = {
        "worksheets": {
            "Strip": {
                "name": "Strip", "family": "bar",
                "fields": [{"norm": "cat", "role": "category"}],
                "dims": [{"norm": "cat"}], "measures": [],
            }
        },
        "dashboards": [
            {
                "name": "D1",
                "zones": [{
                    "worksheet": "Strip", "x": 0.0, "y": 50000.0, "w": 60000.0, "h": 50000.0,
                    "nposition": {"x": 0.0, "y": 0.5, "w": 0.6, "h": 0.5},
                }],
            }
        ],
    }
    pbir = {
        "pages": [{
            "name": "p1", "display": "D1", "width": 1000.0, "height": 800.0,
            "visuals": [
                {
                    "name": "v1", "visual_type": "clusteredBarChart", "family": "bar",
                    "is_slicer": False,
                    "position": {"x": 0.0, "y": 400.0, "w": 200.0, "h": 400.0},
                    "nposition": {"x": 0.0, "y": 0.5, "w": 0.2, "h": 0.5},
                    "roles": {"Category": ["cat"]}, "fields": [{"norm": "cat", "role": "category", "is_measure": False}],
                    "filter_fields": [],
                },
                {
                    "name": "v2", "visual_type": "clusteredBarChart", "family": "bar",
                    "is_slicer": False,
                    "position": {"x": 200.0, "y": 400.0, "w": 200.0, "h": 400.0},
                    "nposition": {"x": 0.2, "y": 0.5, "w": 0.2, "h": 0.5},
                    "roles": {"Category": ["cat"]}, "fields": [{"norm": "cat", "role": "category", "is_measure": False}],
                    "filter_fields": [],
                },
                {
                    "name": "v3", "visual_type": "clusteredBarChart", "family": "bar",
                    "is_slicer": False,
                    "position": {"x": 400.0, "y": 400.0, "w": 200.0, "h": 400.0},
                    "nposition": {"x": 0.4, "y": 0.5, "w": 0.2, "h": 0.5},
                    "roles": {"Category": ["cat"]}, "fields": [{"norm": "cat", "role": "category", "is_measure": False}],
                    "filter_fields": [],
                },
            ],
        }]
    }
    sc = FO.score_report(twb, pbir)
    pl = sc["visuals"][0]["placement"]
    assert pl["max_edge_px"] == 0.0
    assert pl["pixel_exact"] is True
    assert pl["split_siblings"] == 2


def test_191_multi_field_category_expands_and_disables_concatenate_on_standalone_bar_and_line():
    """Multi-field discrete Category on both standalone bar and line worksheets emits
    active=True on every level AND categoryAxis.concatenateLabels=false."""
    twb = """<?xml version='1.0' encoding='utf-8'?>
<workbook version='18.1'>
  <datasources>
    <datasource caption='Orders' name='federated.1' version='18.1'>
      <connection class='federated'>
        <named-connections><named-connection caption='db' name='sqlserver.1'><connection class='sqlserver' dbname='D' server='S' /></named-connection></named-connections>
        <relation connection='sqlserver.1' name='Orders' table='[dbo].[Orders]' type='table' />
        <metadata-records>
          <metadata-record class='column'><remote-name>Category</remote-name><local-name>[Category]</local-name><parent-name>[Orders]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>SubCat</remote-name><local-name>[SubCat]</local-name><parent-name>[Orders]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>Sales</remote-name><local-name>[Sales]</local-name><parent-name>[Orders]</parent-name><local-type>real</local-type></metadata-record>
        </metadata-records>
      </connection>
    </datasource>
  </datasources>
  <worksheets>
    <worksheet name='Nested Bar'>
      <table><view><datasources><datasource caption='Orders' name='federated.1'/></datasources>
        <datasource-dependencies datasource='federated.1'>
          <column datatype='string' name='[Category]' role='dimension' type='nominal'/>
          <column datatype='string' name='[SubCat]' role='dimension' type='nominal'/>
          <column datatype='real' name='[Sales]' role='measure' type='quantitative'/>
          <column-instance column='[Category]' derivation='None' name='[none:Category:nk]' pivot='key' type='nominal'/>
          <column-instance column='[SubCat]' derivation='None' name='[none:SubCat:nk]' pivot='key' type='nominal'/>
          <column-instance column='[Sales]' derivation='Sum' name='[sum:Sales:qk]' pivot='key' type='quantitative'/>
        </datasource-dependencies></view>
        <panes><pane><mark class='Bar'/></pane></panes>
        <rows>([federated.1].[none:Category:nk] / [federated.1].[none:SubCat:nk])</rows>
        <cols>[federated.1].[sum:Sales:qk]</cols>
      </table>
    </worksheet>
    <worksheet name='Nested Line'>
      <table><view><datasources><datasource caption='Orders' name='federated.1'/></datasources>
        <datasource-dependencies datasource='federated.1'>
          <column datatype='string' name='[Category]' role='dimension' type='nominal'/>
          <column datatype='string' name='[SubCat]' role='dimension' type='nominal'/>
          <column datatype='real' name='[Sales]' role='measure' type='quantitative'/>
          <column-instance column='[Category]' derivation='None' name='[none:Category:nk]' pivot='key' type='nominal'/>
          <column-instance column='[SubCat]' derivation='None' name='[none:SubCat:nk]' pivot='key' type='nominal'/>
          <column-instance column='[Sales]' derivation='Sum' name='[sum:Sales:qk]' pivot='key' type='quantitative'/>
        </datasource-dependencies></view>
        <panes><pane><mark class='Line'/></pane></panes>
        <rows>[federated.1].[sum:Sales:qk]</rows>
        <cols>([federated.1].[none:Category:nk] / [federated.1].[none:SubCat:nk])</cols>
      </table>
    </worksheet>
  </worksheets>
</workbook>"""
    parts = T.emit_pbir(T.parse_twb(twb))
    by_type = {}
    for p, c in parts.items():
        if p.endswith("visual.json"):
            vj = json.loads(c)
            by_type[vj["visual"]["visualType"]] = vj["visual"]
    assert "clusteredBarChart" in by_type
    assert "lineChart" in by_type
    for vt in ("clusteredBarChart", "lineChart"):
        vis = by_type[vt]
        projs = vis["query"]["queryState"]["Category"]["projections"]
        assert len(projs) == 2
        assert all(p.get("active") is True for p in projs), f"{vt} Category not expanded: {projs}"
        ca_props = vis["objects"]["categoryAxis"][0]["properties"]
        assert ca_props["concatenateLabels"] == {"expr": {"Literal": {"Value": "false"}}}, ca_props
