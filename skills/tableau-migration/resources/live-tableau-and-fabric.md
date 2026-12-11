# Live Tableau Pull, Reference Images & Fabric Upload (Opt-In)

The default `tableau-migration` flow is **local-first** (drop `.twbx`/`.twb`/`.tdsx`/`.tds` files
into chat → build an openable local `.pbip`). Open this runbook **only** when the user explicitly
asks to:

1. **Upload / publish** a locally migrated bundle to a **Microsoft Fabric workspace** (follow-up
   after STEP 2),
2. **Pull live** workbooks or datasources directly from **Tableau Server / Cloud**, or
3. **Acquire reference images** of original Tableau dashboards for visual comparison.

Never ask for PAT tokens, Connected App JWT, Key Vault, or a Fabric workspace up front on a local
migration.

---

## 1. Upload / Deploy to Microsoft Fabric (post-build follow-up)

After STEP 2 builds the local bundle, offer:

> *"Do you want to upload this semantic model / report to a Microsoft Fabric workspace?"*

Only if the user says yes, ask for:
1. **Target Fabric workspace** name or GUID (`FABRIC_WORKSPACE`) — plus optional Azure
   `SUBSCRIPTION_ID` only if their `az` CLI default subscription isn't the one holding the capacity.
2. **Conflict handling** if a model of the same name already exists in that workspace:
   **(A) overwrite**, **(B) skip**, or **(C) stop and ask** *(default C)*.

### Deploy commands (literal flags — do not alter)

Run from `$RUN` (where `.\out` was built):

```powershell
# Deploy standalone semantic models (one --model-dir per call):
Get-ChildItem .\out\semantic_models -Directory | ForEach-Object {
  py -3.11 "$SKILL\scripts\deploy_to_fabric.py" --model-dir $_.FullName --workspace $FABRIC_WORKSPACE --use-az
}

# Or deploy a rebuilt workbook (.pbip: deploys the semantic model, rebinds definition.pbir
# from byPath -> byConnection, and deploys the report):
py -3.11 "$SKILL\scripts\deploy_to_fabric.py" --pbip ".\out\pbip\<Workbook>\<Workbook>.pbip" --workspace $FABRIC_WORKSPACE --use-az
```

- **Model naming:** defaults to the `.SemanticModel` folder stem (or `.platform` display name when
  built with `--physical-names`). Pass `--model-name "<Real Name>"` to override or overwrite an
  existing model cleanly instead of spawning a duplicate.
- **Conflict handling:** `deploy_to_fabric.py` performs `createOrUpdate` (always overwrites a
  same-named model). For **skip** or **stop and ask**, list existing models in the workspace first
  and skip or halt before calling `deploy_to_fabric.py`.
- **On-prem gateway:** add `--gateway-id <id>` if the model binds an on-prem source.
- **ProcessRecalc:** each deploy triggers a credential-free `type: Calculate` ProcessRecalc by
  default (async, best-effort — clears benign "needs refresh" triangles without touching the
  upstream source). Pass `--no-recalc` to skip it.
- **Checkpoint 3:** each deploy completes its model-deploy LRO without error. Any deploy failure →
  **STOP and ask**; do not retry with altered flags. Delete `.\in` once verified unless the user
  asked to keep it.

### Post-deploy value reconciliation (STEP 4 — after human credential bind)

Deploy proves the model is **structurally** valid; proving the numbers match Tableau requires
**value reconciliation** (`ExecuteQuery` DAX vs Tableau VDS), which is blocked until the user binds
source credentials in Fabric (Settings → Data source credentials → Edit). Queue reconciliation as an
explicit follow-up per [`validation-reconciliation.md`](validation-reconciliation.md) and report
the model as **structurally migrated — numbers not yet verified** until then.

---

## 2. Live Pull from Tableau Server / Cloud (opt-in)

> **AUTH MODEL — live Tableau pull**
> **PAT (default, recommended).** Connected App (Direct Trust) **JWT only if the user explicitly
> requests JWT.** Never silently switch auth modes or downgrade. The bundled scripts default to
> `--auth pat`.

Only when the user asks to pull directly from Tableau Server/Cloud, collect:

- **Scope:** datasource and/or workbook names (or `all` for an estate survey).
- **Auth mode:** **PAT** *(default, recommended)* or **Connected App JWT (Direct Trust)**.
- **Credential access** *(never accept a secret pasted into chat)*:
  - **(A) Azure Key Vault** *(default)* — read into `$env:TABLEAU_PAT_VALUE` at run time.
  - **(B) Local secret file / OS keyring** *(no Key Vault; works when the agent drives the run)* —
    put PAT name + secret in a git-ignored `.env` (see `.env.example`) and pass
    `--env-file .env --no-prompt` (or `--keyring-service <name> --no-prompt`).
  - **(C) Interactive hidden terminal prompt** *(human-attended terminal ONLY; hangs agent runs)* —
    pass `--prompt-secret`.

| Variable | Meaning |
|---|---|
| `SITE_URL` | Tableau host, e.g. `10ay.online.tableau.com` (no `https://`) |
| `SITE_NAME` | site contentUrl (URL slug; empty string for Default) |
| `PAT_NAME` | Personal Access Token name (PAT auth) |
| `KV_NAME` | Azure Key Vault name (Key Vault credential access only) |
| `SECRET_NAME` | Key Vault secret holding the PAT / Connected-App secret (Key Vault only) |
| `SUBSCRIPTION_ID` | *(optional)* Azure subscription holding the Key Vault / Fabric capacity |

For Connected App JWT, collect `CLIENT_ID`, `SECRET_ID`, and `JWT_USERNAME` instead of `PAT_NAME`.
Store non-secret connection variables in a git-ignored `.\migration.vars.local.ps1` (copied from
`"$SKILL\migration.vars.example.ps1"`) and dot-source it in `$RUN`:

```powershell
Copy-Item "$SKILL\migration.vars.example.ps1" .\migration.vars.local.ps1
# fill migration.vars.local.ps1 with the real values (git-ignored), then:
. .\migration.vars.local.ps1
if ($SUBSCRIPTION_ID) { az account set --subscription $SUBSCRIPTION_ID }
```

### STEP 0.5 — Estate survey (live multi-asset / `all` scope only)

Before fetching an estate, run the read-only REST dependency survey (downloads nothing; exits
non-zero while any published-datasource dependency is unresolved):

```powershell
py -3.11 "$SKILL\scripts\estate_survey.py" --server $SITE_URL --site $SITE_NAME `
  --auth pat --pat-name $PAT_NAME --json .\out\survey.json
```

Feed `fetch_order` (published datasources before the workbooks that depend on them) into STEP 1.
Always join published-datasource dependencies by **name**, never by `datasource.id`.

### STEP 1 (live) — Download into `.\in` with `fetch_tds.py`

Run the Key Vault read and fetch loop in the **same** PowerShell call (env vars do not persist
across separate shell calls):

```powershell
$env:TABLEAU_PAT_VALUE = az keyvault secret show --vault-name $KV_NAME --name $SECRET_NAME --query value -o tsv   # Key Vault only; omit for .env/keyring or prompt
New-Item -ItemType Directory -Force -Path .\in | Out-Null
foreach ($name in @("<Datasource A>","<Published DS>")) {
  py -3.11 "$SKILL\scripts\fetch_tds.py" --server $SITE_URL --site $SITE_NAME `
    --datasource-name $name --include-extract --auth pat --pat-name $PAT_NAME --out .\in
}
foreach ($name in @("<Workbook A>")) {
  py -3.11 "$SKILL\scripts\fetch_tds.py" --server $SITE_URL --site $SITE_NAME `
    --workbook-name $name --include-extract --auth pat --pat-name $PAT_NAME --out .\in
}
```

- Always pass `--include-extract` (needed for extracts/flat files; harmless on live DB sources).
- For `.env`/keyring: omit the `az keyvault` line and add `--env-file .env --no-prompt` (or
  `--keyring-service <name> --no-prompt`).
- For JWT: replace `--auth pat --pat-name $PAT_NAME` with
  `--auth jwt --client-id $CA_CLIENT_ID --secret-id $CA_SECRET_ID --jwt-username $JWT_USERNAME`.
- `fetch_tds.py` is the sole downloader — never hand-roll Tableau REST calls or unzip `.twbx`/`.tdsx`.
- Continue directly into **STEP 1.5 (scan)** and **STEP 2 (build)** in `SKILL.md`. If STEP 1.5 names
  a missing published datasource, fetch it with `fetch_tds.py --datasource-name "<name>"` into
  `.\in` and re-scan until exit `0`.

---

## 3. Optional Reference Images (`reference_images.py`)

Only if the user asks to capture or attach original Tableau dashboard images for visual comparison
(optional; **always exits 0** and **never** blocks STEP 2):

```powershell
# Live Tableau Server/Cloud (server-rendered, RLS applied):
py -3.11 "$SKILL\scripts\reference_images.py" --mode rest --run $RUN `
  --workbook ".\in\<Workbook>.twbx" --server $SITE_URL --site $SITE_NAME --pat-name $PAT_NAME

# User-supplied PDF, PowerPoint (.pptx preferred — exact slide sheet names), or PNG folder:
py -3.11 "$SKILL\scripts\reference_images.py" --mode export --run $RUN `
  --workbook ".\in\<Workbook>.twbx" --source "<the .pdf / .pptx / folder>"

# Local Tableau Desktop capture (~20s, ~1.5s foreground takeover — preflight first & warn user):
py -3.11 "$SKILL\scripts\reference_images.py" --mode capture --preflight --workbook ".\in\<Workbook>.twbx"
py -3.11 "$SKILL\scripts\reference_images.py" --mode capture --run $RUN `
  --workbook ".\in\<Workbook>.twbx"
```

Join images to rebuilt report pages on `manifest["images"][n]["dashboard"]` (= `displayName`),
never by filename.
