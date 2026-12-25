# Public API + end-to-end snippet

Every bundled script is **stdlib-only and importable**. This is the copy-paste reference so an
agent never has to grep `^def ` to learn signatures. The whole migration is three calls:
**download → migrate → deploy**. None of this touches credentials except where noted (the user
owns those).

```python
import sys; sys.path.insert(0, "scripts")   # or run from skills/tableau-migration/
```

---

## 1. Download from Tableau — `fetch_tds.py`

REST sign-in (PAT **or** Connected-App JWT), find a published datasource by name, download it, and
unzip the inner `.tds` from a `.tdsx`. Stdlib-only; works against Tableau Cloud and Server.

```python
from fetch_tds import sign_in, resolve_datasource_luid, download_datasource, is_zip, inner_tds_from_zip

server, ver, site = "https://10ay.online.tableau.com", "3.24", "<site-content-url>"
token, site_id = sign_in(server, ver, site, pat_name="<PAT name>", pat_secret="<PAT secret>")
luid          = resolve_datasource_luid(server, ver, site_id, token, "Snowflake-Superstore")
fname, raw, _ = download_datasource(server, ver, site_id, token, luid)   # includeExtract=False
tds_text      = inner_tds_from_zip(raw) if is_zip(raw) else raw.decode("utf-8-sig")
```

> **Packaged workbooks (`.twbx`) and bare workbooks (`.twb`)** are also accepted: use
> `inner_doc_from_zip(raw)` instead of `inner_tds_from_zip(raw)` to pull the inner `.tds` **or** `.twb`
> out of any Tableau archive (a `.tds` is preferred when both are present). `migrate_datasource`
> (below) does this for you when handed a path/bytes, so you rarely call it directly.

CLI equivalent: `py scripts\fetch_tds.py --server ... --site ... --datasource-name "..." --auth pat`.
Credentials come from `--pat-name/--pat-secret` or env vars; the script never logs the secret.
(The companion **tableau-datasource-profiler** skill can pull field-level stats first if you want to
size or scope the migration.)

---

## 2. Migrate — `assemble_model.py`

### One call: `migrate_datasource`

```python
from assemble_model import migrate_datasource

out = migrate_datasource(
    tds_text,                 # .tdsx/.tds/.twbx/.twb PATH, raw bytes, or .tds/.twb XML text
    model_name="Snowflake-Superstore",
    datasource=None,          # pick a datasource by caption/name from a multi-datasource workbook
    write_to=r"C:\out",       # optional: also persist to disk
    as_pbip=True,             # optional: write an openable .pbip (else a .SemanticModel folder)
)
# out = {"parts": {path: tmdl}, "report": {...}, "bind": {...connection target...},
#        "pbip": r"C:\out\Snowflake-Superstore.pbip"}      # or "model_dir" when as_pbip=False
```

- **Workbook inputs.** A `.twbx`/`.twb` is accepted directly. When the workbook has **more than one**
  real datasource (the `Parameters` pseudo-datasource and per-worksheet reference stubs are always
  skipped), pass `datasource="<caption or name>"` to choose one; with several present and none chosen
  the call raises `AmbiguousDatasourceError` listing the options. Enumerate them first with
  `list_workbook_datasources(source)` → `[{"label", "caption", "name", "connection_class",
  "named_connection_count", "table_count"}]` and pass a `label` back as `datasource=`.
- **Default is a direct rebuild** — each table bound to its own source, **including** a multi-connection
  federation (the join keys become model relationships). Only a genuinely-undoable shape routes to the
  lakehouse **option**: the call then returns `parts={}` with `report["fallback"]=True` and a
  `report["landing_plan"]` (see §2.4) instead of raising, and writes `<model_name>.landing_plan.json`
  when `write_to` is given.
- **Calculated fields are auto-extracted** (`extract_calcs`); pass `calcs=[...]` to override, or
  `calcs=[]` to emit no measures. The deterministic translator turns the safe subset into DAX and
  leaves everything else an inert `= 0` stub with the original formula preserved as a
  `TableauFormula` annotation.
- **`out["report"]`** is the audit artifact — storage-mode decision + rationale, per-measure status,
  inferred relationships, skipped tables, manual follow-ups, and `assisted_suggestions` (see §2.3).
- **`out["bind"]`** is the credential-free connection target (server/database/warehouse) the user
  needs to bind in Fabric.
- **DirectQuery Date table** uses a self-contained fixed-range `CALENDAR(...)` (override with
  `date_range=(start_year, end_year)`, e.g. from the profiler's date MIN/MAX); Import uses
  `CALENDARAUTO()`.

### Lower-level entry points

| Function | Use |
|---|---|
| `migrate_tds_to_semantic_model(tds_text, *, model_name, calcs=None, relationships=None, select=None, date_range=None, approved_calc_dax=None, ...)` | Parse + assemble from `.tds`/`.twb` **text** (no download/unzip, no `bind`). `select=` picks a datasource from a multi-datasource workbook. **Raises** on a genuine fallback. |
| `list_workbook_datasources(source)` / `workbook_datasources(xml_text)` | Enumerate the real datasources in a `.tdsx`/`.twbx`/`.tds`/`.twb` (Parameters + worksheet stubs excluded) so a user can choose one. |
| `directlake_landing_plan(descriptor, *, calcs=None, target_lakehouse=..., datasource_name=None)` | The credential-free land-to-Delta + DirectLake plan (see §2.4); the explicit lakehouse option. |
| `assemble_import_model(descriptor, *, model_name, ...)` | Assemble from an already-parsed descriptor (Import/DirectQuery). |
| `assemble_directlake_model(...)` | The landed-Delta / DirectLake fallback assembler. |
| `fabric_definition_payload(parts)` | `parts` → base64 Fabric `updateDefinition` body. |
| `write_model_folder(parts, "<Name>.SemanticModel")` | Write just the TMDL model item. |
| `write_local_pbip(parts, dest, *, model_name, report_name=None, report_parts=None)` | Write an **openable** `.pbip` (model + thin report + correct-schema pointer). |

### 2.3 Assisted-translation approval (opt-in, batch)

When a calc matches a known idiom (e.g. argmax-over-a-dimension) it is surfaced as a **non-binding
suggestion** — the measure stays `= 0` until a human approves it:

```python
pending  = out["report"]["assisted_suggestions"]          # [{measure, pattern, dax, ...}, ...]
approved = {s["measure"]: s["dax"] for s in pending}        # approve all / by pattern / a subset
final    = migrate_datasource(tds_text, model_name="...", approved_calc_dax=approved)
```

### 2.4 Fallback landing plan (the explicit lakehouse option)

When a datasource can't be rebuilt directly (a cross-engine `join`/`union`, a multi-connection table
that can't be routed upstream, unfoldable custom SQL, an unknown connector, or no typable columns),
`migrate_datasource` returns `parts={}` with a credential-free **landing plan** instead of raising:

```python
out = migrate_datasource(tds_text, model_name="Federated3Way")
if out["report"]["fallback"]:
    plan = out["report"]["landing_plan"]
    # plan = {
    #   "target_lakehouse": "h1_ultrastore",
    #   "tables": [{ "source_table", "delta_table": "<datasource>_<table>", "connection_class",
    #                "server","database","schema","warehouse","http_path",
    #                "columns": [{"name","source_column","type"}], "bind_target": {...} }, ...],
    #   "relationships": [{from_table, from_col, to_table, to_col}, ...],   # rebuilt as model rels
    #   "native_cutover": [{"connection_class", "guidance"}],  # UC shortcut / CDC mirror per engine
    #   "landing_mechanism": "VDS snapshot pull on the Tableau PAT ...",
    #   "calc_inventory": [{"name","formula","role"}],         # calcs to re-author as DAX
    # }
```

You can also build it directly from any descriptor as the deliberate lakehouse alternative:
`directlake_landing_plan(parse_tds(tds_text), calcs=extract_calcs(tds_text))`. Column `type`s are
Tableau-derived hints — **reconcile them against the landed Delta schema**. Execution (landing the
Delta, building the DirectLake model) stays bridge-side; this plan emits no credentials.

---

## 3. Deploy + refresh — `deploy_to_fabric.py`

```python
from deploy_to_fabric import acquire_token, deploy_model, refresh_dataset, recalc_dataset, upgrade_cardinality, FABRIC_BASE, POWERBI_BASE

fabric = acquire_token("https://api.fabric.microsoft.com", use_az=True)   # handles az.cmd on Windows
summary = deploy_model(out["parts"], model_name="Snowflake-Superstore",
                       workspace="<workspace name or GUID>", token=fabric)

pbi = acquire_token("https://analysis.windows.net/powerbi/api", use_az=True)

# Credential-free ProcessRecalc (type: Calculate) -- processes the self-contained Import calc
# tables (auto Date table, _Measures) so a composite/DirectQuery model opens without benign
# "needs refresh" warning triangles. No ProcessData, so it needs no datasource credentials.
# The CLI runs this automatically at deploy (pass --no-recalc to skip).
recalc_dataset(summary["workspace_id"], summary["item_id"], pbi)

# A fresh model has NO credential bound -> the first (full) refresh fails with
# ModelRefreshFailed_CredentialsNotSpecified. That's expected: the user binds the Snowflake
# credential in Fabric (Settings -> Data source credentials, or Manage connections and gateways).
status, body = refresh_dataset(summary["workspace_id"], summary["item_id"], pbi)

# Opt-in, run AFTER credentials are bound + a first refresh (needs the model queryable): probe each
# DirectQuery many-to-many join's target column and upgrade only the unique ones to many-to-one --
# GUID-preserving + best-effort (a non-unique/unprobeable target stays m:m). The CLI exposes this as
# --upgrade-cardinality; --finalize runs bind -> recalc -> refresh -> upgrade-cardinality in one switch.
upgrade_cardinality(summary["workspace_id"], summary["item_id"], fabric, pbi)
```

CLI: `py scripts\deploy_to_fabric.py --model-dir <...>.SemanticModel --workspace <ws> --use-az [--refresh] [--no-recalc] [--upgrade-cardinality] [--finalize]`
(supports `--dry-run`). Token sources: `--token` / `FABRIC_TOKEN` env / `--use-az`.

### 3a. Deploy the REPORT too (workbook migrations) — `deploy_report` / `deploy_pbip`

A migrated **workbook** produces a PBIP bundle (`<Model>.SemanticModel` + `<Report>.Report` bound
`byPath`). Deploying the report over REST requires a **`byConnection`** reference — a `byPath`
reference does not bind in the service — so the deploy order is: model first → capture its item id →
rebind the report `byConnection` to it → create/update the report.

```python
from deploy_to_fabric import acquire_token, deploy_pbip, discover_pbip, rebind_report_byConnection

model_dir, report_dir = discover_pbip(r"out\pbip\Superstore")   # dir or its .pbip file
fabric = acquire_token("https://api.fabric.microsoft.com", use_az=True)
summary = deploy_pbip(model_dir, report_dir, workspace="<ws name or GUID>", token=fabric)
# -> {"model": {..., "item_id": <id>}, "report": {..., "item_id": <id>} | {"status": "skipped", ...}}
```

`rebind_report_byConnection(parts, semantic_model_id)` is the deterministic seam — it swaps only
`definition.pbir`'s `datasetReference` to `{"byConnection": {"connectionString":
"semanticmodelid=<id>"}}` (preserving `$schema` / `version`) and is **fail-closed**: it returns
`None` (report skipped, never emitted half-bound) when there is no `definition.pbir`, it is not valid
JSON, or the model id is empty. `deploy_report(parts, report_name=..., workspace=..., token=...)`
mirrors `deploy_model` for the `reports` item (create `POST .../reports` / update
`POST .../reports/{id}/updateDefinition`, LRO-polled, find-by-name idempotent).

CLI:

```
# deploy a produced PBIP bundle: model AND its report (report rebound byConnection)
py scripts\deploy_to_fabric.py --pbip out\pbip\Superstore --workspace <ws> --use-az

# deploy just a report, rebound to an already-deployed model (by GUID or by name)
py scripts\deploy_to_fabric.py --report-dir out\reports\Superstore.Report \
    --semantic-model-name Superstore --workspace <ws> --use-az
```

Both support `--dry-run`. Refresh / gateway bind stay **model-only** (a report has no credentials).
`--pbip` follows the exact project's report and local model links; it does not choose whichever
folder happens to be nearby. If a folder contains multiple `.pbip` pointers, pass the one to
deploy. A missing or mismatched local definition stops a paired upload before Fabric is called.
Use `--report-dir` with a specific existing model ID to intentionally rebind a report instead.

Uploads preserve the report's `StaticResources` bytes, including images and custom themes.
`--dry-run` lists the definition parts and rejects missing registered assets before sign-in or
upload. Desktop-only `.pbi` settings and caches are not sent. See the
[Fabric report definition](https://learn.microsoft.com/en-us/rest/api/fabric/articles/item-management/definitions/report-definition).

> **Credential boundary (do not cross):** never write a source password into the model, M, the
> report, or any file, and never bind it via API on the user's behalf — credentials live on a Fabric
> data connection, not in the model. Editing those credentials needs a **Pro / Fabric per-user**
> license (F2 capacity alone is not enough). See [security-governance.md](security-governance.md).

---

## Estate scale — `migrate_estate.py`

For **many** datasources/workbooks at once, see [orchestration.md](orchestration.md):
`migrate_estate(LocalFilesSource(root), out_dir)` runs the per-datasource flow across a folder and
writes a bundle + `report.json`.
