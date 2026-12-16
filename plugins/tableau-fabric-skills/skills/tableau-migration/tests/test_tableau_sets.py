"""A Tableau SET becomes a boolean model column, so it stops being an unresolvable reference.

A set is a named, reusable membership test over one dimension, serialised as a ``<group>`` holding
a nested ``<groupfilter>`` tree. It is NOT a ``<column>`` and carries no ``formula``, so
``extract_calcs`` skips it by design and every reference to it fails field resolution.

Measured on the corpus, that is not theoretical:

    0078_top_n_and_other   column Names = BLANK()
      annotation TableauFormula = IF [Set 1] THEN [Customer Name] ELSE ... "Other" END
      fallback_reason        unresolved/ambiguous field [Set 1]

-- in the workbook whose entire subject is that idiom.

WHAT THIS RELEASE DOES AND DOES NOT DO. It emits the set as a boolean calculated column, which
makes it a usable Power BI model object (sliceable, filterable, referenceable in DAX). It does NOT
yet make the CALC TRANSLATOR resolve ``[Set 1]``: that resolver is built from the descriptor's
physical columns, and registering a synthetic column there also feeds the M query that selects from
the source. So ``Names`` above still stubs. Tracked separately rather than claimed here.

SCOPE IS FAIL-CLOSED, deliberately. Only a Top-N set whose ordering expression is a simple
aggregate over a single field and whose count resolves to an integer is emitted. A wrong membership
test is worse than an unresolved one, because it renders a plausible chart.

POPULATION (34-workbook corpus): 65 groups, of which 33 are Tableau's own dashboard
Action/Tooltip/Highlight machinery -- correctly NOT translated, since that is Power BI's native
cross-filtering rather than a model object. Of the 32 authored, 28 are Top-N and only 3 are
referenced anywhere at all, which is why emission is gated on being referenced.
"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import tmdl_generate as T  # noqa: E402


TOPN_XML = """
<group name='[Set 1]' caption='Top N?'>
  <groupfilter count='[Parameters].[Parameter 3]' end='top' function='end' units='records'>
    <groupfilter direction='DESC' expression='AVG([Sales])' function='order'>
      <groupfilter function='level-members' level='[Customer Name]' />
    </groupfilter>
  </groupfilter>
</group>
"""

PARAMS = [{"caption": "Top N?", "internal_name": "[Parameter 3]",
           "datatype": "integer", "default": "10"}]


def _group(xml=TOPN_XML):
    import xml.etree.ElementTree as ET
    return ET.fromstring(xml)


def _resolve(token):
    """A field resolver in the shape the model builder passes: token -> (table, column)."""
    return {"Customer Name": ("Orders$", "Customer_Name"),
            "Sales": ("Orders$", "Sales")}.get(str(token).strip().strip("[]"))


# ------------------------------------------------------------------------------ parsing

def test_a_top_n_set_parses_with_everything_needed_to_translate_it():
    s = T._parse_set_object(_group())
    assert s["kind"] == "top-n"
    assert s["level"] == "Customer Name"
    assert s["detail"]["expression"] == "AVG([Sales])"
    assert s["detail"]["direction"] == "DESC"
    assert s["detail"]["end"] == "top"
    assert s["detail"]["count"] == "[Parameters].[Parameter 3]"


def test_dashboard_machinery_is_recognised_as_auto():
    """``Action (...)`` / ``Tooltip (...)`` groups are generated for dashboard actions.

    They are Power BI's native cross-filtering, not a model object, so translating them would
    invent a column no author asked for. 33 of 65 groups in the corpus are these.
    """
    for name in ("Action (Region)", "Tooltip (True,False)", "Highlight (Segment)"):
        s = T._parse_set_object(_group(TOPN_XML.replace("[Set 1]", "[%s]" % name)))
        assert s["auto"] is True, name
    assert T._parse_set_object(_group())["auto"] is False


# ---------------------------------------------------------------------------- the count

def test_the_count_resolves_from_a_parameters_current_value():
    assert T._set_count_value("[Parameters].[Parameter 3]", PARAMS) == (10, None)


def test_a_literal_count_resolves():
    assert T._set_count_value("25", PARAMS) == (25, None)


def test_an_unknown_parameter_is_refused_with_a_reason_not_a_default():
    n, why = T._set_count_value("[Parameters].[Nope]", PARAMS)
    assert n is None and "not found" in why


def test_a_non_numeric_count_is_refused():
    n, why = T._set_count_value("[Customer Name]", PARAMS)
    assert n is None and why


# ------------------------------------------------------------------------- the emitted DAX

def test_a_top_n_set_emits_a_boolean_column():
    placement, entry = T.resolve_set_object(T._parse_set_object(_group()), _resolve, PARAMS)
    assert placement is not None, entry
    table, block = placement
    assert table == "Orders$"
    assert "dataType: boolean" in block
    assert "RANKX" in block and "__rank <= 10" in block
    assert "AVERAGE('Orders$'[Sales])" in block
    assert entry["n"] == 10 and entry["end"] == "top" and entry["direction"] == "DESC"


def test_the_rank_uses_an_explicit_value_and_allexcept():
    """Both are load-bearing on a FACT table, which has many rows per member.

    A bare ``RANKX(ALL(T[Col]), <expr>)`` in a calculated column ranks the row's own context rather
    than the member's aggregate, so it would silently produce a wrong membership test -- the exact
    failure mode that is worse than not translating at all.
    """
    _p, _e = T.resolve_set_object(T._parse_set_object(_group()), _resolve, PARAMS)
    block = _p[1]
    assert "ALLEXCEPT('Orders$', 'Orders$'[Customer_Name])" in block
    assert re.search(r"RANKX\(ALL\('Orders\$'\[Customer_Name\]\).*__self, DESC\)", block)


def test_bottom_n_flips_the_order():
    xml = TOPN_XML.replace("end='top'", "end='bottom'")
    _p, e = T.resolve_set_object(T._parse_set_object(_group(xml)), _resolve, PARAMS)
    assert e["end"] == "bottom" and e["direction"] == "ASC"


def test_the_count_source_is_disclosed():
    """A calculated column is evaluated at REFRESH, so it cannot follow an interactive parameter.

    The emitted set is fixed at that parameter's current value, and a reader has to be told rather
    than left to discover that changing the parameter does nothing.
    """
    _p, e = T.resolve_set_object(T._parse_set_object(_group()), _resolve, PARAMS)
    assert e["count_source"].startswith("parameter"), e["count_source"]
    _p2, e2 = T.resolve_set_object(
        T._parse_set_object(_group(TOPN_XML.replace("[Parameters].[Parameter 3]", "7"))),
        _resolve, PARAMS)
    assert e2["count_source"] == "literal" and e2["n"] == 7


# ------------------------------------------------------------------- what it must REFUSE

def test_an_auto_set_is_refused():
    s = T._parse_set_object(_group(TOPN_XML.replace("[Set 1]", "[Action (Region)]")))
    placement, entry = T.resolve_set_object(s, _resolve, PARAMS)
    assert placement is None and "machinery" in entry["reason"]


def test_a_non_top_n_set_is_refused_by_name():
    s = T._parse_set_object(_group())
    s["kind"] = "range"
    placement, entry = T.resolve_set_object(s, _resolve, PARAMS)
    assert placement is None and "range" in entry["reason"]


def test_a_complex_ordering_expression_is_refused_rather_than_guessed():
    xml = TOPN_XML.replace("AVG([Sales])", "SUM([Sales]) - SUM([Profit])")
    placement, entry = T.resolve_set_object(T._parse_set_object(_group(xml)), _resolve, PARAMS)
    assert placement is None and "simple aggregate" in entry["reason"]


def test_an_unresolvable_dimension_is_refused():
    placement, entry = T.resolve_set_object(
        T._parse_set_object(_group()), lambda tok: None, PARAMS)
    assert placement is None and "resolve" in entry["reason"]


def test_a_cross_table_set_is_refused():
    """The dimension and the ordering field must live on one table, or the DAX is wrong."""
    def split(token):
        return {"Customer Name": ("Orders$", "Customer_Name"),
                "Sales": ("Other$", "Sales")}.get(str(token).strip().strip("[]"))
    placement, entry = T.resolve_set_object(T._parse_set_object(_group()), split, PARAMS)
    assert placement is None and "different tables" in entry["reason"]


# ------------------------------------------------------------------------ only USED sets

def test_only_referenced_sets_are_collected():
    """A workbook may define many sets and use none -- 25 of 28 authored Top-N sets in the corpus.

    Emitting an unused boolean column per set would add a column to every model for no fidelity
    gain, so collection is gated on the set being referenced beyond its own definition.
    """
    defined_only = "<datasource><group name='[Unused]'>%s</group></datasource>" % (
        "<groupfilter function='end' count='5' end='top'>"
        "<groupfilter function='order' direction='DESC' expression='SUM([Sales])'>"
        "<groupfilter function='level-members' level='[Customer Name]'/></groupfilter></groupfilter>")
    assert T.parse_model_objects(defined_only)["sets"] == []

    used = defined_only.replace("</datasource>",
                                "<column name='X'><calculation class='tableau' "
                                "formula='IF [Unused] THEN 1 ELSE 0 END'/></column></datasource>")
    names = [s["name"] for s in T.parse_model_objects(used)["sets"]]
    assert names == ["Unused"], names


def test_member_list_and_condition_sets_translate_to_boolean_columns():
    """#185: member-list (fixed & negated) and condition (row-level & aggregate) Tableau sets
    emit faithful boolean calculated columns."""
    member_xml = """
    <group name='[East West Set]'>
      <groupfilter function='union'>
        <groupfilter function='member' level='[Customer Name]' member='&quot;Alice&quot;' />
        <groupfilter function='member' level='[Customer Name]' member='&quot;Bob&quot;' />
      </groupfilter>
    </group>"""
    s_m = T._parse_set_object(_group(member_xml))
    assert s_m["kind"] == "member-list"
    p_m, e_m = T.resolve_set_object(s_m, _resolve)
    assert p_m is not None and p_m[0] == "Orders$"
    assert "dataType: boolean" in p_m[1]
    assert 'EXACT(\'Orders$\'[Customer_Name], "Alice") || EXACT(\'Orders$\'[Customer_Name], "Bob")' in p_m[1]
    assert e_m["kind"] == "member-list" and e_m["member_count"] == 2

    cond_row_xml = """
    <group name='[Set 2]'>
      <groupfilter function='filter' expression='[Customer Name] != &quot;NC&quot;'>
        <groupfilter function='level-members' level='[Customer Name]' />
      </groupfilter>
    </group>"""
    s_cr = T._parse_set_object(_group(cond_row_xml))
    assert s_cr["kind"] == "condition"
    p_cr, e_cr = T.resolve_set_object(s_cr, _resolve)
    assert p_cr is not None and "dataType: boolean" in p_cr[1]
    assert 'NOT(EXACT(\'Orders$\'[Customer_Name], "NC"))' in p_cr[1]
    assert e_cr["kind"] == "condition"

    cond_agg_xml = """
    <group name='[High Sales Set]'>
      <groupfilter function='filter' expression='SUM([Sales]) &gt; 400'>
        <groupfilter function='level-members' level='[Customer Name]' />
      </groupfilter>
    </group>"""
    p_ca, _ = T.resolve_set_object(T._parse_set_object(_group(cond_agg_xml)), _resolve)
    assert p_ca is not None and "ALLEXCEPT('Orders$', 'Orders$'[Customer_Name])" in p_ca[1]
    assert "SUM('Orders$'[Sales]) > 400" in p_ca[1]


def test_resolved_set_filter_binds_in_pbir_and_bar_mark_fallback_works(tmp_path):
    """#185 end-to-end: condition set filter binds as a real PBIR boolean filter (no dropped_set_filter
    warning) and Bar mark with measure-only / color-dim routes cleanly to bar/column."""
    import json
    import migrate_estate as E
    import twb_to_pbir as R

    twb = """<?xml version='1.0' encoding='utf-8' ?>
    <workbook version='18.1'>
      <datasources>
        <datasource caption='Aircraft' name='federated.a1' version='18.1'>
          <connection class='federated'>
            <named-connections><named-connection caption='db' name='sqlserver.1'>
              <connection class='sqlserver' dbname='DB' server='srv' />
            </named-connection></named-connections>
            <relation connection='sqlserver.1' name='Installs' table='[dbo].[Installs]' type='table' />
            <metadata-records>
              <metadata-record class='column'><remote-name>TAIL</remote-name><local-name>[TAIL]</local-name><parent-name>[Installs]</parent-name><local-type>string</local-type></metadata-record>
              <metadata-record class='column'><remote-name>TECHNOLOGY</remote-name><local-name>[TECHNOLOGY]</local-name><parent-name>[Installs]</parent-name><local-type>string</local-type></metadata-record>
            </metadata-records>
          </connection>
          <group name='[Set 2]'>
            <groupfilter function='filter' expression='[TECHNOLOGY] != &quot;NC&quot;'>
              <groupfilter function='level-members' level='[TECHNOLOGY]' />
            </groupfilter>
          </group>
        </datasource>
      </datasources>
      <worksheets>
        <worksheet name='Availability Summary by Tail'>
          <table>
            <view>
              <datasources><datasource caption='Aircraft' name='federated.a1' /></datasources>
              <datasource-dependencies datasource='federated.a1'>
                <column datatype='string' name='[TAIL]' role='dimension' type='nominal' />
                <column datatype='string' name='[TECHNOLOGY]' role='dimension' type='nominal' />
                <column-instance column='[TECHNOLOGY]' derivation='None' name='[none:TECHNOLOGY:nk]' pivot='key' type='nominal' />
                <column-instance column='[TAIL]' derivation='CountD' name='[ctd:TAIL:qk]' pivot='key' type='quantitative' />
              </datasource-dependencies>
              <filter class='categorical' column='[federated.a1].[Set 2]'>
                <groupfilter function='member' level='[Set 2]' member='true' />
              </filter>
            </view>
            <panes><pane><mark class='Bar' /></pane></panes>
            <rows>[federated.a1].[none:TECHNOLOGY:nk]</rows>
            <cols>[federated.a1].[ctd:TAIL:qk]</cols>
          </table>
        </worksheet>
      </worksheets>
      <dashboards>
        <dashboard name='Summary'>
          <size maxheight='600' maxwidth='1000' minheight='600' minwidth='1000' />
          <zones><zone h='100000' id='1' w='100000' x='0' y='0'>
            <zone h='100000' id='2' name='Availability Summary by Tail' w='100000' x='0' y='0' />
          </zone></zones>
        </dashboard>
      </dashboards>
    </workbook>"""
    in_d = tmp_path / "in"
    out_d = tmp_path / "out"
    in_d.mkdir()
    (in_d / "SetFilterTest.twb").write_text(twb, encoding="utf-8")
    rep = E.migrate_estate(E.LocalFilesSource(str(in_d)), str(out_d))
    wb = rep["workbooks"][0]
    assert not any("FILTER DROPPED" in w for w in (wb.get("pbip_warnings") or []))
    vjs = list((out_d / "pbip").rglob("visual.json"))
    assert len(vjs) == 1
    doc = json.loads(vjs[0].read_text(encoding="utf-8-sig"))
    flts = (doc.get("filterConfig") or {}).get("filters") or []
    assert any(((f.get("field") or {}).get("Column") or {}).get("Property") == "Set 2" for f in flts)

    # Bar mark with encoding dim (Color/Detail) + measure axis routes to VT_BAR / VT_COLUMN instead of VT_UNSUPPORTED
    assert R._visual_type("bar", [], [], [], [{"kind": "value"}], [{"kind": "category"}], []) == R.VT_BAR
    assert R._visual_type("bar", [], [], [{"kind": "value"}], [], [{"kind": "category"}], []) == R.VT_COLUMN


def test_local_csv_import_harvests_sets_and_resolves_calc_refs_issue_192(tmp_path):
    """#192: extract-backed local-CSV models also harvest Tableau Sets and expose synthetic_refs to calcs."""
    import assemble_model as M
    import connection_to_m as C

    xml = """<?xml version='1.0' encoding='utf-8' ?>
    <datasource caption='Orders' name='federated.o1' version='18.1'>
      <connection class='federated'>
        <named-connections><named-connection caption='db' name='sqlserver.1'>
          <connection class='sqlserver' dbname='DB' server='srv' />
        </named-connection></named-connections>
        <relation connection='sqlserver.1' name='Orders' table='[Orders]' type='table' />
        <metadata-records>
          <metadata-record class='column'><remote-name>Customer</remote-name><local-name>[Customer]</local-name><parent-name>[Orders]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>Sales</remote-name><local-name>[Sales]</local-name><parent-name>[Orders]</parent-name><local-type>real</local-type></metadata-record>
        </metadata-records>
      </connection>
      <group name='[Top Cust]'>
        <groupfilter count='2' end='top' function='end' units='records'>
          <groupfilter direction='DESC' expression='SUM([Sales])' function='order'>
            <groupfilter function='level-members' level='[Customer]' />
          </groupfilter>
        </groupfilter>
      </group>
      <column caption='Tier' datatype='string' name='[Calculation_1]' role='dimension' type='nominal'>
        <calculation class='tableau' formula='IF [Top Cust] THEN &quot;VIP&quot; ELSE &quot;Std&quot; END' />
      </column>
    </datasource>"""
    csv_p = tmp_path / "Orders.csv"
    csv_p.write_text("Customer,Sales\nAlice,500\nBob,300\nCara,100\n", encoding="utf-8")
    desc = C.parse_tds(xml)
    out = M.assemble_local_import_model(
        desc, model_name="SetLocal",
        table_csv_paths={"Orders": str(csv_p)},
        dim_calcs=[{"name": "Tier", "formula": 'IF [Top Cust] THEN "VIP" ELSE "Std" END', "role": "dimension"}],
        source_xml=xml,
    )
    tmdl = out["parts"]["definition/tables/Orders.tmdl"]
    assert "column 'Top Cust' =" in tmdl
    assert "column Tier = IF('Orders'[Top Cust], \"VIP\", \"Std\")" in tmdl
    assert out["report"]["openability_selfcheck"]["checks"]["no_duplicate_columns"] is True

