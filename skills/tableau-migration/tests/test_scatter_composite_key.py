"""A Tableau scatter grained by several Detail dimensions needs ONE composite key, not N pills.

A Power BI ``scatterChart`` accepts exactly one field in its Values/Details role
(PBIR ``Category``, ``maxPerRole = 1``). Tableau has no such limit: it grains marks by the distinct
COMBINATION of every dimension on Detail. Handing the rebuilt visual two Category projections is
not a cosmetic overflow -- the report fails to open with ``PBIR_ROLE_MAX_EXCEEDED``, so the whole
page is lost.

The obvious repair is worse than the failure. Keeping one pill and dropping the rest VALIDATES
CLEAN and renders a chart -- with the wrong number of marks. Measured on the reporter's workbook,
capping ``[Order ID, Segment]`` to ``[Segment]`` collapsed ~5,000 marks into 3. A silently wrong
chart is a worse outcome than one that refuses to open, so no capping rule is acceptable.

Nor is any positional rule safe. "Keep the first pill" is right on the reporter's workbook, where
the identifying dimension is ``Order ID`` at index 0, and wrong on corpus fixtures
``0081_correlation_r_squared`` and ``0090_small_multiples``, where it is LAST. There is no ordering
the source guarantees.

So the grain is preserved rather than chosen: the dimensions are concatenated into one hidden key
column, which is Microsoft's own documented answer -- *"If your data doesn't include a specific row
number or ID, you can create a field to concatenate your x and y values together. The field must be
unique for each point you want to plot."*

Two implementation choices are load-bearing and are asserted here:

* **The key is emitted directly, NOT through the calc translator.** ``[A] + " | " + [B]`` does
  translate, but the translator wraps string concatenation in ``ISBLANK`` guards that collapse the
  WHOLE key to BLANK when any single component is blank -- merging exactly the marks the key exists
  to separate. Components are coerced with ``FORMAT(..., "")`` instead, so a numeric or date
  component concatenates without a type error and a blank component costs only itself.

* **Report and model derive the same name from the same function.** Neither side looks the other's
  choice up, so there is no handshake table to drift; a rename is a one-place change.
"""
import json

import pytest

import assemble_model as M
import migrate_estate as E
import twb_to_pbir as R


def _dim(name, entity="Orders"):
    return {"kind": "category", "entity": entity, "property": name, "caption": name,
            "field": "[Orders].[%s:nk]" % name}


def _scatter(dims):
    return {"name": "Scatter", "visual_type": R.VT_SCATTER, "rows": [], "cols": [],
            "encodings": {"detail_dims": [_dim(d) for d in dims]}}


def test_key_name_is_derived_identically_on_both_sides():
    dims = [_dim("Order_ID"), _dim("Segment")]
    name = R.scatter_composite_key_name(dims)
    assert name.startswith(R.SCATTER_KEY_PREFIX)
    assert R.scatter_composite_key_name(dims) == name


def test_key_name_is_order_sensitive():
    """The key IS the grain, so a different pill order is a different key, not the same one."""
    assert R.scatter_composite_key_name([_dim("A"), _dim("B")]) != \
        R.scatter_composite_key_name([_dim("B"), _dim("A")])


def test_tmdl_concatenates_every_component_with_no_isblank_guard():
    tmdl = M._composite_key_columns_tmdl(
        [{"table": "Orders", "name": "_ScatterKey (A + B)", "columns": ["A", "B"]}], {"Orders"})
    assert "Orders" in tmdl
    body = tmdl["Orders"]
    assert "FORMAT('Orders'[A]" in body and "FORMAT('Orders'[B]" in body
    # the guard that would merge exactly the marks this key exists to separate
    assert "ISBLANK" not in body
    # the key is machinery, not a field a report author should be shown
    assert "isHidden" in body


def test_tmdl_fails_closed_rather_than_emitting_bad_dax():
    assert M._composite_key_columns_tmdl(
        [{"table": "Nope", "name": "k", "columns": ["A", "B"]}], {"Orders"}) == {}
    assert M._composite_key_columns_tmdl(
        [{"table": "Orders", "name": "k", "columns": ["A"]}], {"Orders"}) == {}
    assert M._composite_key_columns_tmdl([], {"Orders"}) == {}
    assert M._composite_key_columns_tmdl(None, {"Orders"}) == {}


def test_a_single_dimension_scatter_asks_for_no_key():
    """Byte-identical output for the common case: one Detail pill already fits the role."""
    assert R.scatter_composite_keys({"worksheets": [_scatter(["Segment"])]}) == []


def test_a_multi_dimension_scatter_asks_for_exactly_one_key():
    keys = R.scatter_composite_keys({"worksheets": [_scatter(["Order_ID", "Segment"])]})
    assert len(keys) == 1
    assert keys[0]["table"] == "Orders"
    assert keys[0]["columns"] == ["Order_ID", "Segment"]
    assert keys[0]["name"] == R.scatter_composite_key_name(
        [_dim("Order_ID"), _dim("Segment")])


def test_two_scatters_on_the_same_grain_share_one_key():
    ir = {"worksheets": [_scatter(["Order_ID", "Segment"]), _scatter(["Order_ID", "Segment"])]}
    assert len(R.scatter_composite_keys(ir)) == 1


def test_a_key_spanning_two_tables_is_refused():
    """A calculated COLUMN lives on one table, so a cross-table grain cannot be expressed as one."""
    ws = _scatter(["Order_ID"])
    ws["encodings"]["detail_dims"].append(_dim("Region", entity="Geography"))
    assert R.scatter_composite_keys({"worksheets": [ws]}) == []


def test_a_non_scatter_worksheet_is_ignored():
    ws = _scatter(["Order_ID", "Segment"])
    ws["visual_type"] = R.VT_BAR
    assert R.scatter_composite_keys({"worksheets": [ws]}) == []


def test_no_ir_asks_for_nothing():
    assert R.scatter_composite_keys(None) == []
    assert R.scatter_composite_keys({}) == []


@pytest.mark.parametrize("missing_model_column", [False, True])
def test_bound_extract_scatter_requires_both_columns_on_its_materialized_table(
        tmp_path, monkeypatch, missing_model_column):
    # The Tableau view names the snapshot's Extract relation, while model assembly uses
    # the datasource caption for that same materialized table.
    fields = [
        ("Shipment", "string", "dimension", "nominal", "None", "none:Shipment:nk"),
        ("Segment", "string", "dimension", "nominal", "None", "none:Segment:nk"),
        ("Delay", "real", "measure", "quantitative", "Avg", "avg:Delay:qk"),
        ("Cost", "real", "measure", "quantitative", "Sum", "sum:Cost:qk"),
    ]
    dependencies = "".join(
        f"<column name='[{n}]' datatype='{d}' role='{r}' type='{t}' />"
        f"<column-instance name='[{i}]' column='[{n}]' derivation='{a}' pivot='key' type='{t}' />"
        for n, d, r, t, a, i in fields
    )
    metadata = "".join(
        f"<metadata-record class='column'><remote-name>{n}</remote-name>"
        f"<local-name>[{n}]</local-name><parent-name>[Extract]</parent-name>"
        f"<local-type>{d}</local-type></metadata-record>"
        for n, d in (("Shipment", "string"), ("Segment", "string"), ("Delay", "real"), ("Cost", "real"))
    )
    workbook = f"""<workbook version='18.1'>
      <datasources><datasource name='shipping' caption='Shipments'>
        <connection class='excel' filename='Shipments.xlsx'>
          <relation name='Sheet1$' table='[Sheet1$]' type='table' />
        </connection>
        <extract enabled='true'><connection class='hyper' dbname='Data/Shipments.hyper'>
          <relation name='Extract' table='[Extract].[Extract]' type='table' />
          <metadata-records>{metadata}</metadata-records>
        </connection></extract>
      </datasource></datasources>
      <worksheets><worksheet name='Delay vs Cost'><table><view>
        <datasource-dependencies datasource='shipping'>{dependencies}</datasource-dependencies>
      </view><panes><pane><mark class='Circle' /><encodings>
        <lod column='[shipping].[none:Shipment:nk]' />
        <lod column='[shipping].[none:Segment:nk]' />
      </encodings></pane></panes>
      <cols>[shipping].[avg:Delay:qk]</cols><rows>[shipping].[sum:Cost:qk]</rows>
      </table></worksheet></worksheets></workbook>"""
    key = "_ScatterKey (Shipment + Segment)"
    specs = R.scatter_composite_keys(R.parse_twb(workbook))
    assert specs == [{"table": "Extract", "name": key, "columns": ["Shipment", "Segment"]}]
    if missing_model_column:
        # Keep the report's snapshot metadata intact, but remove a column from the model build.
        migrate_model = E.migrate_datasource
        def build_without_segment(source, **kwargs):
            assert kwargs["scatter_keys"] == specs
            assert metadata.count("<remote-name>Segment</remote-name>") == 1
            from xml.etree import ElementTree as ET
            root = ET.fromstring(source)
            records = root.find(".//extract/connection/metadata-records")
            [record] = [r for r in records if r.findtext("remote-name") == "Segment"]
            records.remove(record)
            return migrate_model(ET.tostring(root, encoding="unicode"), **kwargs)
        monkeypatch.setattr(E, "migrate_datasource", build_without_segment)
    result = E.migrate_workbook(workbook, name="Shipping", write_to=str(tmp_path))
    assert result["pbip_status"] == "built"
    project = (tmp_path / result["pbip_folder"]).parent
    [report] = project.glob("*.Report")
    ref = json.loads((report / "definition.pbir").read_bytes())
    model = report / ref["datasetReference"]["byPath"]["path"]
    table = (model / "definition" / "tables" / "Shipments.tmdl").read_text(encoding="utf-8-sig")
    [part] = report.glob("definition/pages/*/visuals/*/visual.json")
    visual = json.loads(part.read_bytes())["visual"]
    if missing_model_column:
        assert "\tcolumn Segment\n" not in table
        assert key not in table
        # Since 2.447.0 (#173/#195), a scatterChart whose sole grouping column was dropped is
        # demoted to a queryless placeholder textbox rather than shipped broken to Desktop.
        assert visual["visualType"] == "textbox"
        assert "query" not in visual
        drops = result.get("pbip_ref_drops") or []
        assert any(d.get("emptied") and d.get("severity") == "blocking" for d in drops)
        wl = result["remediation_worklist"]
        [record] = wl["visuals"]
        assert record["visual_type"] == "textbox"
        assert record["binding_status"] == "placeholder"
        assert record["original_visual_type"] == "scatterChart"
        [blocked] = [item for item in wl["items"] if item["severity"] == "blocking"]
        assert blocked["visual"] == record["visual"] and blocked["category"] == "emptied_visual"
        [row] = [row for row in result["viz_fidelity"] if row["worksheet"] == "Delay vs Cost"]
        assert row["tier"] == "empty" and row["binding_status"] == "placeholder"
    else:
        assert visual["visualType"] == "scatterChart"
        roles = visual["query"]["queryState"]
        assert {"X", "Y"} <= roles.keys()
        assert f"column '{key}' =" in table
        assert "FORMAT('Shipments'[Shipment]" in table and "FORMAT('Shipments'[Segment]" in table
        [binding] = roles["Category"]["projections"]
        assert binding["field"]["Column"] == {
            "Expression": {"SourceRef": {"Entity": "Shipments"}}, "Property": key}
        assert not result.get("pbip_ref_drops")
        assert not result.get("viz_lint")


def test_extract_scatter_uses_the_lod_rollup_authored_on_each_shelf(tmp_path, monkeypatch):
    fields = [("Parcel", "string", "string", "dimension", "nominal"),
              ("Market", "string", "string", "dimension", "nominal"),
              ("Net", "real", "real", "measure", "quantitative"),
              ("Charge", "string", "real", "measure", "quantitative")]
    declarations = "".join(
        f"<column name='[{n}]' datatype='{d}' role='{r}' type='{t}' />"
        for n, _p, d, r, t in fields)
    metric = """<column name='[Calculation_271]' caption='Margin rate' datatype='real' role='measure'
                       type='quantitative'>
      <calculation class='tableau' formula='{FIXED [Parcel]: SUM([Net]) / SUM([Charge])}' />
    </column>"""
    meta = "".join(
        f"<metadata-record class='column'><remote-name>{n}</remote-name><local-name>[{n}]</local-name>"
        f"<parent-name>[Extract]</parent-name><local-type>{p}</local-type></metadata-record>"
        for n, p, *_ in fields)

    def worksheet(name, mark, code, agg, cols, lod=""):
        dims = ("<column-instance name='[none:Parcel:nk]' column='[Parcel]' derivation='None' />"
                "<column-instance name='[none:Market:nk]' column='[Market]' derivation='None' />"
                "<column-instance name='[sum:Net:qk]' column='[Net]' derivation='Sum' />")
        return f"""<worksheet name='{name}'><table><view>
          <datasource-dependencies datasource='sample'>{declarations}{metric}{dims}
            <column-instance name='[{code}:Calculation_271:qk]' column='[Calculation_271]' derivation='{agg}' />
          </datasource-dependencies></view>
          <panes><pane><mark class='{mark}' /><encodings>{lod}</encodings></pane></panes>
          <rows>[sample].[{code}:Calculation_271:qk]</rows><cols>[sample].[{cols}]</cols>
        </table></worksheet>"""

    piecelod = "<lod column='[sample].[none:Parcel:nk]' />"
    workbook = f"""<workbook version='18.1'><datasources><datasource name='sample' caption='Consignments'>
      <connection class='excel' filename='Input.xlsx'>
        <relation name='Sheet$' table='[Sheet$]' type='table' />
      </connection>
      <extract enabled='true'><connection class='hyper' dbname='Data/Consignments.hyper'>
        <relation name='Extract' table='[Extract].[Extract]' type='table' />
        <metadata-records>{meta}</metadata-records>
      </connection></extract>{declarations}{metric}</datasource></datasources>
      <worksheets>
        {worksheet('By parcel', 'Circle', 'sum', 'Sum', 'sum:Net:qk', piecelod)}
        {worksheet('By market', 'Bar', 'avg', 'Avg', 'none:Market:nk')}
      </worksheets></workbook>"""
    csv = tmp_path / "Extract.csv"
    csv.write_text("Parcel,Market,Net,Charge\nA,West,9,10.5\nA,West,1,1.5\n"
                   "B,West,2,6.0\nC,East,0,\n", encoding="utf-8")
    migrate = E.migrate_datasource
    monkeypatch.setattr(E, "migrate_datasource", lambda source, **kw: migrate(
        source, **{**kw, "local_data": {"Extract": str(csv)}}))
    out = tmp_path / "out"
    result = E.migrate_workbook(workbook, name="Parcel check", write_to=str(out))
    assert result["pbip_status"] == "built" and not result["pbip_ref_drops"]
    assert not result.get("viz_dangling_bindings")
    [record] = result["extract_numeric_text"]["recovered"]
    assert record["source_column"] == "Charge"
    project = (out / result["pbip_folder"]).parent
    [model] = project.glob("*.SemanticModel")
    [report] = project.glob("*.Report")
    docs = [json.loads(p.read_bytes())["visual"]
            for p in report.glob("definition/pages/*/visuals/*/visual.json")]
    [scatter] = [v for v in docs if v["visualType"] == "scatterChart"]
    [column] = [v for v in docs if v["visualType"] == "clusteredColumnChart"]
    query = scatter["query"]["queryState"]
    assert set(query) == {"X", "Y", "Category"}
    assert query["Category"]["projections"][0]["field"]["Column"]["Property"] == "Parcel"
    assert query["Y"]["projections"][0]["queryRef"] == "_Measures.Margin rate (Sum)"
    assert column["query"]["queryState"]["Y"]["projections"][0]["queryRef"] == "_Measures.Margin rate (Avg)"
    tables = model / "definition" / "tables"
    measures = (tables / "_Measures.tmdl").read_text(encoding="utf-8-sig")
    assert "measure 'Margin rate (Sum)' = SUMX(SUMMARIZE(" in measures
    assert "measure 'Margin rate (Avg)' = AVERAGEX(SUMMARIZE(" in measures
    source = (tables / "Consignments.tmdl").read_text(encoding="utf-8-sig")
    assert "\tcolumn Charge\n\t\tdataType: double" in source
    assert 'else Number.FromText(_, "en-US")' in source
