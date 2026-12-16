"""#143 -- a visual that loses a REQUIRED role must not ship as structurally invalid PBIR.

The reported symptom is real: `powerbi-report-author validate` fails pristine engine output with
``PBIR_ROLE_REQUIRED_MISSING`` for a clusteredColumnChart that carries ``Category`` and no ``Y``.

THE REPORTED CAUSE IS NOT THE MECHANISM, and that matters for the fix. The issue states the rule as
*"when a calc falls back to a stub, the engine drops its projection from the visual instead of
binding it"*. Measured against ``_crosscheck_report_refs``: a stub measure that IS emitted --
``measure 'Regional Revenue (FIXED)' = BLANK()`` -- binds normally and is NOT dropped. Only a
reference the model did not emit at all is dropped. So the reporter's preferred fix ("bind the stub
measure into the required role") cannot apply on this path: a projection only reaches the drop
branch when there is nothing in the model to bind it to.

What IS general, and is fixed here, is the OUTCOME rather than the cause. Dropping a projection
deleted its role, and a visual was emptied to a placeholder only when it lost EVERY role. Losing
just one required role left a partial ``queryState`` -- valid JSON, invalid PBIR, broken in Desktop.
This is the reporter's own second option ("drop the whole visual and record it as dropped -- lossier,
but still valid PBIR"), applied wherever a required role goes missing regardless of why.

``_REQUIRED_ROLES`` is HARVESTED from ``powerbi-report-author catalog describe`` (v0.1.4), the same
tool that raises the diagnostic, so it encodes what the validator enforces rather than what we
believe it enforces.
"""

import copy
import json

import pytest

import migrate_estate as M

MODEL = {
    "definition/tables/_Measures.tmdl": (
        "table _Measures\n"
        "\tmeasure Revenue = SUM('FACT_ORDERS'[Amount])\n"
        "\tmeasure 'Regional Revenue (FIXED)' = BLANK()\n"
    ),
    "definition/tables/FACT_ORDERS.tmdl": (
        "table FACT_ORDERS\n"
        "\tcolumn Nation\n"
        "\t\tdataType: string\n"
        "\tcolumn Amount\n"
        "\t\tdataType: double\n"
    ),
}


def _visual(measure_name, visual_type="clusteredColumnChart"):
    return {
        "name": "v-RegionalShare",
        "visual": {
            "visualType": visual_type,
            "query": {"queryState": {
                "Category": {"projections": [
                    {"field": {"Column": {"Expression": {"SourceRef": {"Entity": "FACT_ORDERS"}},
                                          "Property": "Nation"}},
                     "queryRef": "FACT_ORDERS.Nation"}]},
                "Y": {"projections": [
                    {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}},
                                           "Property": measure_name}},
                     "queryRef": "_Measures.%s" % measure_name}]},
            }},
        },
    }


def _run(vis):
    parts = {"definition/pages/p1/visuals/v1/visual.json": json.dumps(vis)}
    out, drops, rebinds = M._crosscheck_report_refs(copy.deepcopy(parts), MODEL)
    after = json.loads(out["definition/pages/p1/visuals/v1/visual.json"])
    return after, drops, rebinds


def test_losing_a_required_role_empties_the_visual_instead_of_shipping_invalid_pbir():
    after, drops, _ = _run(_visual("Definitely Not Emitted"))
    assert len(drops) == 1
    assert drops[0]["emptied"] is True, (
        "a clusteredColumnChart that lost its required Y must be emptied, not shipped role-less")
    assert "query" not in after["visual"], "the partial queryState must not survive"


def test_a_stub_measure_still_binds_and_is_never_dropped():
    """Disproves the reported cause, and pins it so the fix cannot drift into over-dropping.

    An emitted ``= BLANK()`` stub is a real model object. Dropping it would lose a projection the
    author asked for, and the preserved TableauFormula annotation is what tells them what to restore.
    """
    after, drops, _ = _run(_visual("Regional Revenue (FIXED)"))
    assert drops == []
    y = after["visual"]["query"]["queryState"]["Y"]
    assert len(y["projections"]) == 1
    assert y["projections"][0]["field"]["Measure"]["Property"] == "Regional Revenue (FIXED)"


def test_a_translated_measure_is_unaffected():
    after, drops, _ = _run(_visual("Revenue"))
    assert drops == []
    assert after["visual"]["query"]["queryState"]["Y"]["projections"]


def test_losing_a_non_required_role_does_not_empty_the_visual():
    """Only REQUIRED roles force the empty -- otherwise this would be wildly over-broad.

    ``Tooltips`` is optional on a clusteredColumnChart, so losing it leaves a perfectly valid visual
    that must keep rendering.
    """
    vis = _visual("Revenue")
    vis["visual"]["query"]["queryState"]["Tooltips"] = {"projections": [
        {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}},
                               "Property": "Nope Not Here"}},
         "queryRef": "_Measures.Nope Not Here"}]}
    after, drops, _ = _run(vis)
    assert len(drops) == 1
    assert drops[0]["emptied"] is False, "an optional role going missing must not empty the visual"
    assert "query" in after["visual"]
    assert after["visual"]["query"]["queryState"]["Y"]["projections"]


def test_an_unknown_visual_type_is_never_emptied_on_this_account():
    """Fail-safe: 'we cannot judge' must not become 'delete it'."""
    after, drops, _ = _run(_visual("Definitely Not Emitted", visual_type="someFutureVisual"))
    assert len(drops) == 1
    assert drops[0]["emptied"] is False
    assert "query" in after["visual"]


@pytest.mark.parametrize("visual_type,role", [
    ("clusteredColumnChart", "Y"),
    ("lineChart", "Y"),
    ("pieChart", "Y"),
    ("scatterChart", "Y"),
    ("gauge", "Y"),
])
def test_required_roles_are_enforced_across_visual_types(visual_type, role):
    vis = _visual("Definitely Not Emitted", visual_type=visual_type)
    if visual_type in ("scatterChart", "gauge"):
        # these do not require Category; keep the fixture honest about what they need
        vis["visual"]["query"]["queryState"].pop("Category", None)
        if visual_type == "scatterChart":
            vis["visual"]["query"]["queryState"]["X"] = {"projections": [
                {"field": {"Column": {"Expression": {"SourceRef": {"Entity": "FACT_ORDERS"}},
                                      "Property": "Amount"}},
                 "queryRef": "FACT_ORDERS.Amount"}]}
    after, drops, _ = _run(vis)
    assert drops and drops[0]["emptied"] is True, visual_type
    assert "query" not in after["visual"], visual_type


def test_a_visual_that_arrived_already_incomplete_is_left_alone():
    """Only a role THIS pass empties is ours to act on.

    A visual can arrive without a required role for reasons that have nothing to do with reference
    dropping -- a field-parameter axis expansion builds exactly that shape. Emptying those would be
    an unrelated behaviour change smuggled in under this fix, and it regressed
    ``test_field_parameter_on_a_chart_axis_is_expanded`` when the guard was written the broad way.
    """
    vis = _visual("Definitely Not Emitted")
    # arrives with NO Category at all -> already missing a required role before any drop, and keeps
    # an optional role so the drop cannot empty it via the pre-existing "lost every role" path.
    vis["visual"]["query"]["queryState"].pop("Category")
    vis["visual"]["query"]["queryState"]["Tooltips"] = {"projections": [
        {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}},
                               "Property": "Revenue"}},
         "queryRef": "_Measures.Revenue"}]}
    after, drops, _ = _run(vis)
    assert len(drops) == 1
    assert drops[0]["emptied"] is False, (
        "a visual that was already incomplete on arrival must not be emptied by this pass")
    assert "query" in after["visual"]


def test_the_required_role_table_matches_the_validator_that_enforces_it():
    """Spot-checks against `powerbi-report-author catalog describe` v0.1.4 output.

    Harvested, not authored. If the catalog ever disagrees, this table is the thing that is wrong.
    """
    import pbir_lint

    table = pbir_lint.REQUIRED_ROLES
    assert table["clusteredColumnChart"] == ("Category", "Y")
    assert table["scatterChart"] == ("X", "Y")
    assert table["kpi"] == ("Indicator",)
    assert table["pivotTable"] == ("Values",)
    assert table["cardVisual"] == ("Data",)
    assert table["decompositionTreeVisual"] == ("Analyze",)
    assert "someFutureVisual" not in table


def test_the_emitter_and_the_linter_read_the_same_table():
    """One table, two consumers -- the emitter that must not produce an invalid visual and the
    linter that must not let one through. Two copies would drift, and a gate drifting away from the
    emitter it guards is exactly what #137 was."""
    import pbir_lint

    assert M._required_roles_table() is pbir_lint.REQUIRED_ROLES


def test_a_field_parameter_binding_satisfies_a_required_role():
    """A role occupied only by a fieldParameters binding is still occupied.

    The rescue path rebinds a dangling measure to a field parameter; treating that role as empty
    would empty a visual the engine had just successfully repaired.
    """
    qs = {"Y": {"projections": [], "fieldParameters": [{"index": 0, "length": 1}]},
          "Category": {"projections": [{"queryRef": "x"}]}}
    assert M._missing_required_role({"visualType": "clusteredColumnChart"}, qs) is None


def test_emptied_visual_converts_to_valid_textbox_placeholder_no_query_state_missing():
    """#195: an emptied data visual must convert to a queryless placeholder textbox so
    powerbi-report-author validate and pbir_lint R12 never fail with PBIR_QUERY_STATE_MISSING."""
    import pbir_lint

    vis = _visual("Definitely Not Emitted", visual_type="clusteredBarChart")
    vis["$schema"] = "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/visualContainer/2.7.0/schema.json"
    vis["position"] = {"x": 0, "y": 0, "width": 300, "height": 200}
    parts = {"definition/pages/p1/visuals/v1/visual.json": json.dumps(vis)}
    out, drops, _ = M._crosscheck_report_refs(parts, MODEL)
    after = json.loads(out["definition/pages/p1/visuals/v1/visual.json"])
    assert drops and drops[0]["emptied"] is True and drops[0]["severity"] == "blocking"
    assert drops[0]["original_visual_type"] == "clusteredBarChart"
    assert after["visual"]["visualType"] == "textbox"
    assert "query" not in after["visual"]
    assert pbir_lint.lint_pbir_parts(out) == []


def test_pbir_lint_flags_pbir_query_state_missing_on_real_data_visual():
    """#195: pbir_lint R12 flags a data visual missing queryState while accepting placeholder textboxes."""
    import pbir_lint

    broken = {"definition/pages/p1/visuals/v1/visual.json": json.dumps({
        "$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/visualContainer/2.7.0/schema.json",
        "name": "v1",
        "position": {"x": 0, "y": 0, "width": 300, "height": 200},
        "visual": {"visualType": "clusteredBarChart"},
    })}
    probs = pbir_lint.lint_pbir_parts(broken)
    assert any("PBIR_QUERY_STATE_MISSING" in p for p in probs), probs


def test_scatter_losing_sole_grouping_role_empties_to_placeholder_not_r11_error():
    """#173: an aggregated scatterChart whose Category drops must demote to a placeholder textbox
    instead of shipping an ungrouped scatter that triggers DataViewMappingError_ScatterGroupingValues."""
    import pbir_lint

    vis = {
        "$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/visualContainer/2.7.0/schema.json",
        "name": "v-Scatter",
        "position": {"x": 0, "y": 0, "width": 400, "height": 300},
        "visual": {
            "visualType": "scatterChart",
            "query": {"queryState": {
                "Category": {"projections": [
                    {"field": {"Column": {"Expression": {"SourceRef": {"Entity": "FACT_ORDERS"}},
                                          "Property": "MissingDim"}},
                     "queryRef": "FACT_ORDERS.MissingDim"}]},
                "X": {"projections": [
                    {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}},
                                           "Property": "Revenue"}},
                     "queryRef": "_Measures.Revenue"}]},
                "Y": {"projections": [
                    {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": "_Measures"}},
                                           "Property": "Revenue"}},
                     "queryRef": "_Measures.Revenue"}]},
            }},
        },
    }
    out, drops, _ = M._crosscheck_report_refs(
        {"definition/pages/p1/visuals/v1/visual.json": json.dumps(vis)}, MODEL)
    after = json.loads(out["definition/pages/p1/visuals/v1/visual.json"])
    assert drops and drops[0]["emptied"] is True and drops[0]["severity"] == "blocking"
    assert after["visual"]["visualType"] == "textbox"
    assert pbir_lint.lint_pbir_parts(out) == []


def test_captioned_and_consolidated_custom_sql_bind_disambiguated_table_issue_166(tmp_path):
    """#166: both captioned Custom SQL siblings and multi-datasource consolidated Custom SQL Query
    tables bind slicers and charts to the disambiguated table with 0 entity binding mismatches."""
    twb = """<?xml version='1.0' encoding='utf-8' ?>
<workbook version='18.1'>
  <datasources>
    <datasource caption='Aircraft Installs' name='federated.ac1' version='18.1'>
      <connection class='federated'>
        <named-connections><named-connection caption='sf1' name='snowflake.1'><connection class='snowflake' dbname='DB' schema='PUB' warehouse='WH' server='acme.snowflakecomputing.com' /></named-connection></named-connections>
        <relation connection='snowflake.1' name='Custom SQL Query' type='text'>SELECT TAIL, TECHNOLOGY FROM PUB.INSTALLS</relation>
        <metadata-records>
          <metadata-record class='column'><remote-name>TAIL</remote-name><local-name>[TAIL]</local-name><parent-name>[Custom SQL Query]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>TECHNOLOGY</remote-name><local-name>[TECHNOLOGY]</local-name><parent-name>[Custom SQL Query]</parent-name><local-type>string</local-type></metadata-record>
        </metadata-records>
      </connection>
    </datasource>
    <datasource caption='Upgrade Aircraft Installs' name='federated.ac2' version='18.1'>
      <connection class='federated'>
        <named-connections><named-connection caption='sf2' name='snowflake.2'><connection class='snowflake' dbname='DB' schema='PUB' warehouse='WH' server='acme.snowflakecomputing.com' /></named-connection></named-connections>
        <relation connection='snowflake.2' name='Custom SQL Query' type='text'>SELECT A1.TAIL, A1.TECHNOLOGY AS NEW_TECHNOLOGY, A2.TECHNOLOGY AS OLD_TECHNOLOGY FROM PUB.UPG A1 JOIN PUB.UPG A2 ON A1.TAIL = A2.TAIL</relation>
        <metadata-records>
          <metadata-record class='column'><remote-name>TAIL</remote-name><local-name>[TAIL]</local-name><parent-name>[Custom SQL Query]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>NEW_TECHNOLOGY</remote-name><local-name>[NEW_TECHNOLOGY]</local-name><parent-name>[Custom SQL Query]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>OLD_TECHNOLOGY</remote-name><local-name>[OLD_TECHNOLOGY]</local-name><parent-name>[Custom SQL Query]</parent-name><local-type>string</local-type></metadata-record>
        </metadata-records>
      </connection>
    </datasource>
  </datasources>
  <worksheets>
    <worksheet name='Base Chart'>
      <table>
        <view>
          <datasources><datasource caption='Aircraft Installs' name='federated.ac1' /></datasources>
          <datasource-dependencies datasource='federated.ac1'>
            <column datatype='string' name='[TECHNOLOGY]' role='dimension' type='nominal' />
            <column datatype='string' name='[TAIL]' role='dimension' type='nominal' />
            <column-instance column='[TECHNOLOGY]' derivation='None' name='[none:TECHNOLOGY:nk]' pivot='key' type='nominal' />
            <column-instance column='[TAIL]' derivation='CountD' name='[ctd:TAIL:qk]' pivot='key' type='quantitative' />
          </datasource-dependencies>
        </view>
        <panes><pane><mark class='Bar' /></pane></panes>
        <rows>[federated.ac1].[none:TECHNOLOGY:nk]</rows>
        <cols>[federated.ac1].[ctd:TAIL:qk]</cols>
      </table>
    </worksheet>
    <worksheet name='Base Chart 2'>
      <table>
        <view>
          <datasources><datasource caption='Aircraft Installs' name='federated.ac1' /></datasources>
          <datasource-dependencies datasource='federated.ac1'>
            <column datatype='string' name='[TECHNOLOGY]' role='dimension' type='nominal' />
            <column datatype='string' name='[TAIL]' role='dimension' type='nominal' />
            <column-instance column='[TECHNOLOGY]' derivation='None' name='[none:TECHNOLOGY:nk]' pivot='key' type='nominal' />
            <column-instance column='[TAIL]' derivation='CountD' name='[ctd:TAIL:qk]' pivot='key' type='quantitative' />
          </datasource-dependencies>
        </view>
        <panes><pane><mark class='Bar' /></pane></panes>
        <rows>[federated.ac1].[none:TECHNOLOGY:nk]</rows>
        <cols>[federated.ac1].[ctd:TAIL:qk]</cols>
      </table>
    </worksheet>
    <worksheet name='Upgrade Chart'>
      <table>
        <view>
          <datasources><datasource caption='Upgrade Aircraft Installs' name='federated.ac2' /></datasources>
          <datasource-dependencies datasource='federated.ac2'>
            <column datatype='string' name='[NEW_TECHNOLOGY]' role='dimension' type='nominal' />
            <column datatype='string' name='[OLD_TECHNOLOGY]' role='dimension' type='nominal' />
            <column-instance column='[NEW_TECHNOLOGY]' derivation='None' name='[none:NEW_TECHNOLOGY:nk]' pivot='key' type='nominal' />
            <column-instance column='[OLD_TECHNOLOGY]' derivation='CountD' name='[ctd:OLD_TECHNOLOGY:qk]' pivot='key' type='quantitative' />
          </datasource-dependencies>
          <filter class='categorical' column='[federated.ac2].[none:NEW_TECHNOLOGY:nk]'>
            <groupfilter function='level-members' level='[none:NEW_TECHNOLOGY:nk]' />
          </filter>
        </view>
        <panes><pane><mark class='Bar' /></pane></panes>
        <rows>[federated.ac2].[none:NEW_TECHNOLOGY:nk]</rows>
        <cols>[federated.ac2].[ctd:OLD_TECHNOLOGY:qk]</cols>
      </table>
    </worksheet>
  </worksheets>
  <dashboards>
    <dashboard name='Upgrade - Aircraft Installs Aircraft'>
      <size maxheight='800' maxwidth='1200' minheight='800' minwidth='1200' />
      <zones>
        <zone h='100000' id='1' w='100000' x='0' y='0'>
          <zone h='40000' id='2' name='Base Chart' w='80000' x='0' y='0' />
          <zone h='40000' id='3' name='Upgrade Chart' w='80000' x='0' y='40000' />
          <zone h='20000' id='4' name='Upgrade Chart' param='[federated.ac2].[none:NEW_TECHNOLOGY:nk]' type-v2='filter' w='20000' x='80000' y='0' />
        </zone>
      </zones>
    </dashboard>
  </dashboards>
</workbook>"""
    in_d = tmp_path / "in"
    out_d = tmp_path / "out"
    in_d.mkdir()
    (in_d / "IA_Aircraft_Installs.twb").write_text(twb, encoding="utf-8")
    rep = M.migrate_estate(M.LocalFilesSource(str(in_d)), str(out_d))
    wb = rep["workbooks"][0]
    assert not wb.get("pbip_entity_binding_mismatches")
    assert not wb.get("pbip_ref_drops")
    vjs = list((out_d / "pbip").rglob("visual.json"))
    assert len(vjs) >= 3
    by_prop = {}
    for vp in vjs:
        doc = json.loads(vp.read_text(encoding="utf-8-sig"))
        for role in ((doc.get("visual") or {}).get("query") or {}).get("queryState", {}).values():
            for pr in role.get("projections", []):
                fld = pr.get("field") or {}
                col = fld.get("Column") or (fld.get("Aggregation") or {}).get("Expression", {}).get("Column") or {}
                ent = ((col.get("Expression") or {}).get("SourceRef") or {}).get("Entity")
                prop = col.get("Property")
                if ent and prop:
                    by_prop.setdefault(prop, set()).add(ent)
    assert by_prop["TECHNOLOGY"] == {"Custom SQL Query"}
    assert by_prop["NEW_TECHNOLOGY"] == {"Custom SQL Query (Upgrade Aircraft Installs)"}
    assert by_prop["OLD_TECHNOLOGY"] == {"Custom SQL Query (Upgrade Aircraft Installs)"}

