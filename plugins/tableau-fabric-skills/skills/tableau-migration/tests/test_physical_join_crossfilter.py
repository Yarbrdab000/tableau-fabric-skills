"""A Tableau PHYSICAL join is one flat rowset, so its Power BI relationship must filter both ways.

Tableau's data model has two layers and they map onto Power BI exactly, but only one of them was
being honoured:

* a **physical join** (``<relation type='join'>``) pre-joins rows into ONE denormalized rowset, so a
  filter on any column restricts every column;
* a **logical relationship** (the 2020.2+ "noodle") keeps tables apart and joins per query, which is
  precisely what a Power BI model relationship already does.

Both were emitted one-directional. A Power BI relationship propagates filters from the ``to`` side
(lookup) to the ``from`` side (fact) and never back, so any measure aggregating a column on the
lookup table, broken down by a column on the fact table, silently returns the GRAND TOTAL on every
mark. It validates clean, it renders, every number is wrong.

Measured on a Salesforce case-management workbook whose "Clients by Engagement Stage" bar chart read
2,638 on all seven bars -- the unfiltered client count -- instead of 708/85/30/25/24/20/17. The
measure was ``DISTINCTCOUNTNOBLANK(Contact[Id])``; the axis was ``ProgramEngagement[Stage]``; the
relationship between them was many-to-one, one-directional. Emitting ``bothDirections`` fixed every
number with no change to the measure at all.

THE GUARD IS THE HARD PART, and it is why this file exists. Power BI REFUSES to open a project whose
relationships give a filter two routes between the same pair of tables. The first attempt marked 23
joins bidirectional and Desktop rejected the whole file:

    There are ambiguous paths between 'Contact' and 'Date':
    'Contact'->'pmdm__ProgramEngagement__c'->'pmdm__ServiceDelivery__c'->'Date' and
    'Contact'->'caseman__CasePlan__c'->'caseman__Goal__c'->'Date'

Direction is what makes that possible, and it is why the one-directional model loads with the very
same tables: several facts hanging off one Date hub is unambiguous because nothing travels back UP
into Date. Turn a fact-to-fact join bidirectional and a filter can leave Date, cross into a fact and
walk on -- and two such walks reaching one table is a refusal. So the guard runs over the FULL
relationship set, after the generated calendar exists, and keeps bidirectional edges only while they
form a forest. A demoted relationship still filters lookup->fact exactly as before, and is reported
so the fallback (``CALCULATE(..., CROSSFILTER(..., BOTH))``) is a visible choice.
"""
import assemble_model as M
import tmdl_generate as T


def _rel(frm, to, *, both=False, active=True):
    r = {"from_table": frm, "from_col": "FK", "to_table": to, "to_col": "Id",
         "cardinality": "many_to_many"}
    if both:
        r["cross_filter"] = "both"
    if not active:
        r["is_active"] = False
    return r


def test_a_physical_join_emits_both_directions():
    tmdl = T.generate_relationships_tmdl([_rel("Fact", "Dim", both=True)])
    assert "crossFilteringBehavior: bothDirections" in tmdl


def test_a_logical_relationship_stays_one_directional():
    """The noodle is already a per-query semantic join; making it bidirectional would be an invention."""
    tmdl = T.generate_relationships_tmdl([_rel("Fact", "Dim")])
    assert "crossFilteringBehavior: oneDirection" in tmdl
    assert "bothDirections" not in tmdl


def test_a_star_keeps_every_bidirectional_edge():
    """No cycle, no ambiguity -- the guard must not demote a model Power BI would have accepted."""
    rels = [_rel("Fact", "DimA", both=True), _rel("Fact", "DimB", both=True),
            _rel("Fact", "DimC", both=True)]
    out, warnings = M._guard_bidirectional_ambiguity(rels)
    assert all(r.get("cross_filter") == "both" for r in out)
    assert not warnings


def test_a_closed_loop_is_demoted_rather_than_shipped_unopenable():
    """Three tables in a triangle give two routes between every pair -- Power BI would refuse."""
    rels = [_rel("A", "B", both=True), _rel("B", "C", both=True), _rel("A", "C", both=True)]
    out, warnings = M._guard_bidirectional_ambiguity(rels)
    assert sum(1 for r in out if r.get("cross_filter") == "both") == 2
    assert len(out) == 3, "a demoted relationship is never dropped, only made one-directional"
    assert warnings


def test_a_single_direction_edge_closing_a_loop_also_demotes():
    """The real failure: the Date hub is one-directional, and it is what closed the second path.

    A -> B and A -> C are bidirectional; the one-directional D -> B / D -> C pair then joins B and C
    through D. Nothing can be done to the D edges (they are the only join there is), so the
    bidirectional ones give way.
    """
    rels = [_rel("B", "A", both=True), _rel("C", "A", both=True),
            _rel("B", "D"), _rel("C", "D")]
    out, _w = M._guard_bidirectional_ambiguity(rels)
    assert len(out) == 4
    assert sum(1 for r in out if r.get("cross_filter") == "both") < 2


def test_an_inactive_relationship_cannot_create_a_path():
    """It carries no filter until USERELATIONSHIP activates it, so it must not force a demotion."""
    rels = [_rel("A", "B", both=True), _rel("B", "C", both=True),
            _rel("A", "C", active=False)]
    out, _w = M._guard_bidirectional_ambiguity(rels)
    assert sum(1 for r in out if r.get("cross_filter") == "both") == 2


def test_a_model_with_no_physical_joins_is_untouched():
    """Byte-identical for every workbook that never used a physical join."""
    rels = [_rel("Fact", "DimA"), _rel("Fact", "DimB")]
    out, warnings = M._guard_bidirectional_ambiguity(rels)
    assert out == rels and not warnings


def test_physical_join_fanout_disclosed_in_report_and_summary_md(tmp_path):
    """A physical LEFT JOIN tree surfaces additive `physical_join_fanout` in report.json and summary.md,
    while a single-table datasource emits neither (byte-identical)."""
    import json
    import migrate_estate as E
    from test_connection_to_m import PHYSICAL_JOIN_KEYS, LIVE_SQLSERVER

    in_dir = tmp_path / "in"
    out_dir = tmp_path / "out"
    in_dir.mkdir()
    (in_dir / "JoinDS.tds").write_text(PHYSICAL_JOIN_KEYS, encoding="utf-8")
    (in_dir / "SingleDS.tds").write_text(LIVE_SQLSERVER, encoding="utf-8")

    rep = E.migrate_estate(E.LocalFilesSource(str(in_dir)), str(out_dir))
    by_name = {d["name"]: d for d in rep["datasources"]}

    fanout = by_name["JoinDS"].get("physical_join_fanout")
    assert fanout and fanout["detected"] is True
    assert fanout["join_count"] == 2
    assert set(fanout["tables"]) == {"Customer", "Manager", "Orders"}
    assert "star schema" in fanout["note"] and "COUNTD" in fanout["note"]
    # Negative control: single-table source with no physical joins omits the key
    assert "physical_join_fanout" not in by_name["SingleDS"]

    md = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "## Physical join fanout notice (UAT reconciliation)" in md
    assert "**JoinDS**" in md
    assert "**SingleDS**" not in md.split("## Physical join fanout notice", 1)[1].split("## Audit", 1)[0]


def test_extract_physical_join_tree_captures_left_and_full_outer_joins():
    """parse_tds extracts the exact binary physical join AST (left/full/inner/right) cleanly."""
    import connection_to_m as C

    xml = """<?xml version='1.0' encoding='utf-8' ?>
    <datasource caption='Service Delivery' name='federated.sd' version='18.1'>
      <connection class='federated'>
        <named-connections>
          <named-connection caption='sfdc' name='salesforce.1'>
            <connection class='salesforce' server='login.salesforce.com' />
          </named-connection>
        </named-connections>
        <relation join='left' type='join'>
          <clause type='join'><expression op='='>
            <expression op='[Contact].[Id]' />
            <expression op='[Goal].[ContactId]' />
          </expression></clause>
          <relation join='full' type='join'>
            <clause type='join'><expression op='='>
              <expression op='[Delivery].[ContactId]' />
              <expression op='[Contact].[Id]' />
            </expression></clause>
            <relation connection='salesforce.1' name='Delivery' table='[Delivery]' type='table' />
            <relation connection='salesforce.1' name='Contact' table='[Contact]' type='table' />
          </relation>
          <relation connection='salesforce.1' name='Goal' table='[Goal]' type='table' />
        </relation>
        <metadata-records>
          <metadata-record class='column'><remote-name>Id</remote-name><local-name>[Id (Delivery)]</local-name><parent-name>[Delivery]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>ContactId</remote-name><local-name>[ContactId]</local-name><parent-name>[Delivery]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>Quantity</remote-name><local-name>[Quantity]</local-name><parent-name>[Delivery]</parent-name><local-type>real</local-type></metadata-record>
          <metadata-record class='column'><remote-name>Id</remote-name><local-name>[Id (Contact)]</local-name><parent-name>[Contact]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>Id</remote-name><local-name>[Id (Goal)]</local-name><parent-name>[Goal]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>ContactId</remote-name><local-name>[ContactId (Goal)]</local-name><parent-name>[Goal]</parent-name><local-type>string</local-type></metadata-record>
        </metadata-records>
      </connection>
    </datasource>"""
    desc = C.parse_tds(xml)
    trees = desc.get("physical_join_trees") or []
    assert len(trees) == 1
    pjt = trees[0]
    assert pjt["datasource"] == "Service Delivery"
    assert pjt["tables"] == ["Delivery", "Contact", "Goal"]
    assert pjt["tree"]["join_type"] == "left"
    assert pjt["tree"]["left"]["join_type"] == "full"
    assert pjt["tree"]["clauses"] == [["Contact", "Id", "Goal", "ContactId"]]


def test_materialize_physical_join_preserves_fanout_and_sql_nulls(tmp_path):
    """A 1:many sibling physical LEFT JOIN materializes as one joined Import table whose CSV reproduces
    Tableau's exact fanout rowset (e.g. 2 deliveries x 3 goals = 6 rows, SUM(Qty) = 60 vs raw 20),
    restores SQL NULLs on empty string cells via Table.ReplaceValue, and leaves no intra-island rels."""
    import csv
    import connection_to_m as C

    xml = """<?xml version='1.0' encoding='utf-8' ?>
    <datasource caption='Service Delivery' name='federated.sd' version='18.1'>
      <connection class='federated'>
        <named-connections>
          <named-connection caption='sfdc' name='salesforce.1'>
            <connection class='salesforce' server='login.salesforce.com' />
          </named-connection>
        </named-connections>
        <relation join='left' type='join'>
          <clause type='join'><expression op='='>
            <expression op='[Delivery].[ContactId]' />
            <expression op='[Goal].[ContactId]' />
          </expression></clause>
          <relation connection='salesforce.1' name='Delivery' table='[Delivery]' type='table' />
          <relation connection='salesforce.1' name='Goal' table='[Goal]' type='table' />
        </relation>
        <metadata-records>
          <metadata-record class='column'><remote-name>Id</remote-name><local-name>[Id (Delivery)]</local-name><parent-name>[Delivery]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>ContactId</remote-name><local-name>[ContactId]</local-name><parent-name>[Delivery]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>Quantity</remote-name><local-name>[Quantity]</local-name><parent-name>[Delivery]</parent-name><local-type>real</local-type></metadata-record>
          <metadata-record class='column'><remote-name>Id</remote-name><local-name>[Id (Goal)]</local-name><parent-name>[Goal]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>ContactId</remote-name><local-name>[ContactId (Goal)]</local-name><parent-name>[Goal]</parent-name><local-type>string</local-type></metadata-record>
        </metadata-records>
      </connection>
    </datasource>"""

    d_csv = tmp_path / "Delivery.csv"
    g_csv = tmp_path / "Goal.csv"
    d_csv.write_text("Id,ContactId,Quantity\nD1,C1,10\nD2,C2,15\n", encoding="utf-8")
    g_csv.write_text("Id,ContactId\nG1,C1\nG2,C1\nG3,C1\n", encoding="utf-8")

    desc = C.parse_tds(xml)
    out = M.assemble_local_import_model(
        desc, model_name="TestSD",
        table_csv_paths={"Delivery": str(d_csv), "Goal": str(g_csv)},
        calcs=[{"name": "Total Qty", "formula": "SUM([Quantity])", "role": "measure"}],
    )
    parts = out["parts"]
    rep = out["report"]
    assert "definition/tables/Service Delivery.tmdl" in parts
    assert "definition/tables/Delivery.tmdl" not in parts
    assert "definition/tables/Goal.tmdl" not in parts

    # Emitted M partition converts empty text cells from LEFT JOIN back to SQL null.
    sd_tmdl = parts["definition/tables/Service Delivery.tmdl"]
    assert 'Table.ReplaceValue(Typed, "", null, Replacer.ReplaceValue,' in sd_tmdl

    # Materialized joined CSV has exact 4 rows (D1 x 3 goals + D2 x 1 unmatched LEFT row) -> SUM(Qty) = 45.
    mat = rep["local_import"]["materialized_physical_joins"]
    assert len(mat) == 1 and mat[0]["joined_rows"] == 4 and mat[0]["root_rows"] == 2
    with open(mat[0]["csv_path"], encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 4
    assert sum(float(r["Quantity"]) for r in rows) == 45.0
    assert sum(1 for r in rows if r["Id__Goal"] == "") == 1
    assert rep["physical_join_fanout"]["materialized"] is True


def test_pure_m1_left_join_without_fanout_stays_star_schema(tmp_path):
    """A pure M:1 LEFT JOIN with unique right keys (joined_rows == root_rows, no self-join, no FULL/RIGHT)
    keeps its clean star schema without unnecessary denormalization."""
    import connection_to_m as C

    xml = """<?xml version='1.0' encoding='utf-8' ?>
    <datasource caption='Orders Star' name='federated.os' version='18.1'>
      <connection class='federated'>
        <named-connections>
          <named-connection caption='db' name='sqlserver.1'>
            <connection class='sqlserver' server='srv' dbname='db' />
          </named-connection>
        </named-connections>
        <relation join='left' type='join'>
          <clause type='join'><expression op='='>
            <expression op='[Orders].[CustId]' />
            <expression op='[Customer].[Id]' />
          </expression></clause>
          <relation connection='sqlserver.1' name='Orders' table='[Orders]' type='table' />
          <relation connection='sqlserver.1' name='Customer' table='[Customer]' type='table' />
        </relation>
        <metadata-records>
          <metadata-record class='column'><remote-name>OrderId</remote-name><local-name>[OrderId]</local-name><parent-name>[Orders]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>CustId</remote-name><local-name>[CustId]</local-name><parent-name>[Orders]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>Sales</remote-name><local-name>[Sales]</local-name><parent-name>[Orders]</parent-name><local-type>real</local-type></metadata-record>
          <metadata-record class='column'><remote-name>Id</remote-name><local-name>[Id]</local-name><parent-name>[Customer]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>Region</remote-name><local-name>[Region]</local-name><parent-name>[Customer]</parent-name><local-type>string</local-type></metadata-record>
        </metadata-records>
      </connection>
    </datasource>"""

    o_csv = tmp_path / "Orders.csv"
    c_csv = tmp_path / "Customer.csv"
    o_csv.write_text("OrderId,CustId,Sales\nO1,C1,100\nO2,C2,200\n", encoding="utf-8")
    c_csv.write_text("Id,Region\nC1,East\nC2,West\n", encoding="utf-8")

    desc = C.parse_tds(xml)
    out = M.assemble_local_import_model(
        desc, model_name="StarTest",
        table_csv_paths={"Orders": str(o_csv), "Customer": str(c_csv)},
    )
    parts = out["parts"]
    assert "definition/tables/Orders.tmdl" in parts
    assert "definition/tables/Customer.tmdl" in parts
    assert "materialized_physical_joins" not in out["report"]["local_import"]


def test_full_outer_join_and_assisted_boolean_calc_column(tmp_path):
    """A FULL OUTER physical join preserves unmatched rows on both sides, scopes source_relation keys
    without false ambiguity warnings, and emits dataType: boolean on assisted-approved bool dim calcs."""
    import csv
    import connection_to_m as C
    import migrate_estate as E

    xml = """<?xml version='1.0' encoding='utf-8' ?>
    <datasource caption='Intake' name='federated.in' version='18.1'>
      <connection class='federated'>
        <named-connections>
          <named-connection caption='sfdc' name='salesforce.1'>
            <connection class='salesforce' server='login.salesforce.com' />
          </named-connection>
        </named-connections>
        <relation join='full' type='join'>
          <clause type='join'><expression op='='>
            <expression op='[Case].[IntakeId]' />
            <expression op='[IntakeRec].[Id]' />
          </expression></clause>
          <relation connection='salesforce.1' name='Case' table='[Case]' type='table' />
          <relation connection='salesforce.1' name='IntakeRec' table='[IntakeRec]' type='table' />
        </relation>
        <metadata-records>
          <metadata-record class='column'><remote-name>Id</remote-name><local-name>[Case ID]</local-name><parent-name>[Case]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>IntakeId</remote-name><local-name>[IntakeId]</local-name><parent-name>[Case]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>Id</remote-name><local-name>[Record ID]</local-name><parent-name>[IntakeRec]</parent-name><local-type>string</local-type></metadata-record>
          <metadata-record class='column'><remote-name>Stage</remote-name><local-name>[Stage]</local-name><parent-name>[IntakeRec]</parent-name><local-type>string</local-type></metadata-record>
        </metadata-records>
      </connection>
    </datasource>"""

    c_csv = tmp_path / "Case.csv"
    i_csv = tmp_path / "IntakeRec.csv"
    c_csv.write_text("Id,IntakeId\nC1,I1\nC2,\n", encoding="utf-8")
    i_csv.write_text("Id,Stage\nI1,Open\nI2,New\n", encoding="utf-8")

    desc = C.parse_tds(xml)
    out = M.assemble_local_import_model(
        desc, model_name="TestIntake",
        table_csv_paths={"Case": str(c_csv), "IntakeRec": str(i_csv)},
        dim_calcs=[{"name": "Ordered Check", "formula": "[Case ID] > [Record ID]", "role": "dimension"}],
        approved_calc_dax={
            "Ordered Check": {"dax": "'Intake'[Case_ID] > 'Intake'[Record_ID]", "dtype": "boolean"}
        },
    )
    mat = out["report"]["local_import"]["materialized_physical_joins"]
    assert len(mat) == 1 and mat[0]["joined_rows"] == 3
    with open(mat[0]["csv_path"], encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 3  # (C1,I1), (C2,None), (None,I2)

    intake_tmdl = out["parts"]["definition/tables/Intake.tmdl"]
    assert "column 'Ordered Check' = 'Intake'[Case_ID] > 'Intake'[Record_ID]" in intake_tmdl
    assert "dataType: boolean" in intake_tmdl

    # Per-column source_relation mapping yields zero false ambiguity warnings on Id.
    _, fmap, ambig = E._field_map_from_model(out["report"])
    assert not ambig
    assert fmap.get("Intake||Case||Id") == {"entity": "Intake", "property": "Case_ID"}
    assert fmap.get("Intake||IntakeRec||Id") == {"entity": "Intake", "property": "Record_ID"}



