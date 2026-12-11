---
name: tableau-migration
description: >-
  Migrate Tableau to Microsoft Fabric / Power BI. A .tds/.tdsx datasource rebuilds as a
  semantic model: TMDL data model (typed columns + relationships), safe-subset calculated
  fields translated to DAX (original formula kept as an annotation), storage mode
  auto-selected (Import or DirectQuery). A .twb/.twbx WORKBOOK migrates whole: that model
  PLUS its dashboards/worksheets rebuilt as a model-bound Power BI (PBIR) report — chart
  type, field bindings, layout, filters/parameters as slicers — packaged as an openable
  .pbip. Use to migrate Tableau datasources or whole workbooks, convert calculated fields
  to DAX, or rebuild Tableau dashboards/worksheets as Power BI reports.
  Triggers: "migrate from tableau", "tableau to fabric", "tableau to power bi",
  "migrate tableau workbook", "tableau workbook to power bi", "tableau dashboard to power bi",
  "rebuild tableau dashboard", "tableau report to pbir", "tableau datasource to semantic model",
  "convert tableau calculation to dax", "tableau migration troubleshooting".
---

## ▶ RUN CONTRACT — read before doing anything

This skill is a **local-first, deterministic runbook**, not a freeform task. Follow the gates in
order; do not improvise flags or ask unnecessary setup questions. The detailed reference body begins
after the "Run contract ends" marker further down.

### GATE RULES (non-negotiable)

1. **Turn 1 (no files attached or paths supplied yet) = END THE TURN with one declarative status
   statement — NEVER call `ask_user`.**
   `ask_user` only renders text/form inputs and **cannot accept file attachments** — calling it
   physically blocks drag-and-drop file uploads. Because no input files exist yet, this turn has no
   actionable file work: **do NOT ask an in-turn question and do NOT call `ask_user`**, shell, or
   file tools. Instead, **end the turn immediately** so the main chat composer (with file
   drag-and-drop) stays unlocked:
   - **In Autopilot mode:** call `task_complete` with this exact status statement as the summary.
   - **In Interactive mode:** reply with this exact status statement as plain text and **zero** tool calls.
   ```
   Ready — drop your Tableau workbook(s) or datasource(s) (.twbx, .twb, .tdsx, .tds) into your next message, or paste their file path(s).
   ```
   Do **not** print a D1–D7 menu and do **not** ask for PAT tokens, Connected App JWT, Key Vault,
   reference images, or a Fabric workspace up front. *(Only if the user explicitly asks to pull live
   from Tableau Server/Cloud instead of local files, open
   [`resources/live-tableau-and-fabric.md`](resources/live-tableau-and-fabric.md).)*
2. **Turn 2 (once files are dropped or paths are provided — or Turn 1 if the user already attached
   files in their opening message) = confirm receipt and ask to run.**
   Acknowledge the exact received file name(s) and ask:
   ```
   Workbooks received (<filename(s)>). Run the migration?
   ```
   Do not run `migrate_estate.py` until the user confirms (`yes` / `GO` / `run it`). Do **not** ask
   for Tableau auth, Key Vault, Fabric workspace, or conflict policies before running.
3. **Once confirmed = build locally + auto-run the second compiler immediately.**
   Pin `$SKILL` (verified once with `Test-Path`), mint a fresh `$RUN` via `new_run.py`, copy the
   exact attached/provided file(s) into `.\in`, run **STEP 1.5 (scan)** and **STEP 2 (build)**.
   Whenever `report.json` → `summary.needs_review_total > 0`, run **STEP 2.5 (the offline second
   compiler)** **automatically right after STEP 2 without pausing to ask for `GO`** — even if one
   or more workbooks reported `definition_of_done.status == "failed"`. Only after STEP 2.5 finishes,
   hand back every exact absolute `.pbip` path verbatim, report any failed workbook/remaining honest
   stubs, and offer the optional follow-ups (dashboard audit if visuals warned, and *"Do you want to
   upload this to Microsoft Fabric?"*).
4. **A workbook input's rebuilt report is a REQUIRED output.** For a `.twb`/`.twbx` source, an openable,
   model-bound `.pbip` report ships alongside the semantic model; the run's definition-of-done ledger
   (`report.json` → `definition_of_done` + a `summary.md` banner) **fails loud** if one is missing.
5. **No deliberation in the mechanical span.** Between confirmation and the second compiler you do
   exactly one thing: run STEP 1 → STEP 1.5 → STEP 2 in order and read their reports. The scripts
   determine **everything** — extract vs live, embedded vs published, storage mode, flat-file
   landing, binding — so you never classify a source, pick a per-source flag, add error-handling,
   tune timeouts, or reason about a "corrective action." A checkpoint that fails = **STOP and ask**,
   never self-correct. The **first** place you are permitted to reason is the second compiler
   (stubbed calcs). **Keep the narration boring: one short status line per step, never a reflective
   paragraph.** A checkpoint is a pass/fail *glance* at one named field (e.g.
   `STEP 2 ✅ — bundle built; DoD=warn`) — do not restate what a script does, re-derive why a number
   is what it is, or write a paragraph before/after confirming. If you catch yourself explaining an
   *expected* value to yourself, stop: the run is meant to be fast and uneventful.
6. **Never *search* the filesystem for a file — every path is pinned or handed to you.** Both the input
   and every artifact have a known location, so an editor/workspace/code *"search files"* call is the
   wrong tool here and will mislead you. **Inputs:** when the user attaches a Tableau file (or says
   *"I'll attach it"*), the harness writes it to disk and gives you its **absolute path in the message** —
   that attachment IS the input; copy **that exact path** into `$RUN\in` and move on. Never ask the user
   to re-type a path they already attached, and never run a recursive/disk-wide scan to "find" it — a
   broad scan grabs a **stale duplicate** from some other folder (OneDrive, an old run) instead of the
   bytes just attached. **Artifacts:** `scan.json`, `report.json`, `summary.md`, `input_manifest.json`
   (the path + `sha256` of every input file consumed — a clean-input audit trail), the second-compiler
   stub requests (`report.json` → `translation_handoff.requests`), `approved_dax.json`, and the built
   bundle all sit at **pinned** paths under `$RUN\out` (scripts under `$SKILL\scripts`) — **read them by
   their exact path.** `$RUN` (`C:\tfmig\runs\NNNN`) is **outside the editor workspace and git-ignored**,
   so a workspace/code search returns *"No matches — excluded by search.exclude / .ignore"* and you spin.
   A failed read means the path is wrong or the step didn't run: re-derive it from `$RUN`/`$SKILL`, never
   broaden a search.

### Local Runbook (literal flags — do not alter)

> **Default = local-only.** No PAT tokens, no Key Vault, no `migration.vars.local.ps1`, and no
> Fabric deploy happen during STEP 1→2. Every script runs from a fresh `$RUN` folder under
> `C:\tfmig` (short path near the drive root so nested PBIR paths stay within Windows Desktop
> limits) and calls `py -3.11 "$SKILL\scripts\<name>.py"`.

**STEP 1 — resolve `$SKILL`, mint `$RUN`, and stage `.\in`**

```powershell
# --- Resolve $SKILL and PROVE it. Never guess this. -------------------------------------------
# A machine with install history can hold DOZENS of `tableau-migration` folders (self-update
# backups, cloned repos, personal copies) spanning many versions. Only ONE is the live plugin.
$SKILL = "$env:USERPROFILE\.copilot\installed-plugins\tableau-collection\tableau-fabric-skills\skills\tableau-migration"
if (-not (Test-Path "$SKILL\scripts\new_run.py")) {
    # STOP and ask the user for the path -- do NOT search the filesystem and pick a match, and do
    # NOT fall back to a `.bak-*` sibling. Re-running .\install.ps1 prints the verified path.
    throw "SKILL path not verified: $SKILL (re-run .\install.ps1 to print the correct one)"
}
"$SKILL is tableau-migration $(Get-Content "$SKILL\VERSION" -Raw)".Trim()   # confirm the version you are about to run
# ----------------------------------------------------------------------------------------------

$RUN = (py -3.11 "$SKILL\scripts\new_run.py" --root C:\tfmig)   # auto-mints a clean C:\tfmig\runs\NNNN (empty in\+out\)
Set-Location $RUN
# Copy each attached / user-supplied Tableau file verbatim into .\in (NEVER unzip .twbx/.tdsx):
Copy-Item -LiteralPath "<exact attached or supplied path>" -Destination .\in\
```

> **One resolve, then no more asking.** `$SKILL` is established **once**, above, and verified by a
> `Test-Path`. Every later `py -3.11 "$SKILL\scripts\<name>.py"` runs without re-confirming it.
>
> **Stage every run into a FRESH, EMPTY `.\in` — never reuse a prior run's input folder.** Copy the
> files in **as-is** (`.twbx`/`.twb` **workbooks** or `.tdsx`/`.tds` **datasources**) — **never
> unzip** a packaged `.twbx`/`.tdsx`; STEP 2 ingests packaged files directly and preserves any
> embedded extract/flat-file data. The file extension alone decides the mode: `.twb`/`.twbx` →
> workbook (model + report rebuilt together); `.tds`/`.tdsx` → datasource (model only).
>
> **Checkpoint 1:** `.\in` holds exactly the file(s) the user provided — nothing missing, nothing
> extra. `migrate_estate.py` has no name filter and migrates everything in `-i`. If `summary.md`
> later prints `⚠️ INPUT IDENTITY WARNING`, treat it as a **STOP**, re-stage the intended file
> alone in a clean `.\in`, and re-run.

**STEP 1.5 — scan first: never build a workbook before its datasource is in scope**

Run the read-only scan (no creds, no build, no unzip). It auto-detects whether each workbook embeds
its datasource or connects to a **published** datasource, and **exits non-zero** while any published
datasource is missing:

```powershell
py -3.11 "$SKILL\scripts\migrate_estate.py" -i .\in -o .\out --scan
```

> **⛔ Hard gate — do not run STEP 2 until the scan exits `0`.** Datasource-only runs and
> embedded-datasource workbooks scan clean immediately (`[OK]`). If `.\out\scan.json` lists any
> `missing_published_datasources`, **STOP and ask** the user to drop those published datasource
> `.tdsx`/`.tds` files into chat (or open
> [`resources/live-tableau-and-fabric.md`](resources/live-tableau-and-fabric.md) if they want to
> pull them from Tableau Server/Cloud), copy them into `.\in`, and re-scan until exit `0`.

**Checkpoint 1.5:** `.\out\scan.json` shows `missing_published_datasources: []` and the command exited `0`.

**STEP 2 — build the local Power BI bundle**

```powershell
py -3.11 "$SKILL\scripts\migrate_estate.py" -i .\in -o .\out
```

**Checkpoint 2 — one glance at `.\out\report.json`, then move on (don't narrate a paragraph or re-derive why a number is what it is):**

- **Workbook run** → `definition_of_done.status` is the pass authority. `pass`/`warn` = the report
  rebuilt and bound into an openable `.\out\pbip\<Workbook>\<Workbook>.pbip`; **`warn` is the normal
  path (fidelity gaps to review later) — NOT a stop.** `summary.datasources_migrated == 0` is
  **expected when the workbook's datasource is *embedded*** — the model rides *inside* the `.pbip`, not
  in `semantic_models\` — so it is not a shortfall and needs no explanation.
- **Standalone-datasource run** → expect one `*.SemanticModel` in `.\out\semantic_models` per
  datasource and `summary.datasources_migrated > 0`.

**If `definition_of_done.status == "failed"`, a scoped standalone datasource is missing/errored, or a
workbook report is unbound:** record the failing workbook(s) and exact reason verbatim (never
self-edit or silently hide them), **do NOT halt before STEP 2.5** — still run the automatic second
compiler below whenever `summary.needs_review_total > 0`, then report the failure alongside every
openable `.pbip` path and the optional post-build follow-ups.

**STEP 2.5 — second compiler (AUTOMATIC whenever `report.json` → `summary.needs_review_total > 0` — do NOT ask for `GO`)**

If `summary.needs_review_total == 0`, skip straight to reporting results. Whenever
`summary.needs_review_total > 0`, **run the offline second compiler immediately** (the user already
authorized the migration at Turn 2 — **never pause to ask whether to run the second compiler**,
**never let a failed workbook `definition_of_done.status == "failed"` skip it**, and
**NEVER ask for or block on Tableau VDS, Fabric, or a local Power BI DAX runtime**, even on a
`.twbx`):

1. Read root stubs (`blocked_by == []`) from `.\out\repair-queue.json` (or `report.json` →
   `translation_handoff.requests` / `model_translation_handoff.requests`).
2. Author faithful DAX for each translatable root stub, gate each offline with
   `translation_router.check_candidate_dax` + `reference_gate.check_candidate_references`, and write
   `.\approved_dax.json` (`{"Calc Name": "<DAX>", ...}`).
3. Land immediately via:
   ```powershell
   py -3.11 "$SKILL\scripts\migrate_estate.py" -i .\in -o .\out --author .\approved_dax.json
   ```
   (or `--approved-dax .\approved_dax.json`). `--author` cascades dependents and runs the offline
   veto-only CSV `reconciliation_oracle.py` automatically. Anything with no faithful DAX form stays
   an honest inert stub with its original `TableauFormula` preserved. See
   [second-compiler.md](resources/second-compiler.md).

> **Hand the user the absolute path — don't make them ask.** Read `report.json` →
> `openable_outputs[].pbip` (also printed to stdout and at the top of `.\out\summary.md`) and give
> the user the **exact absolute `.pbip` path verbatim** so they can double-click it in Power BI
> Desktop. On Windows, a rebuilt workbook can use `model.SemanticModel` when shortening only that
> inner folder brings the project within Desktop Open/Save path limits; if still over budget,
> shorten the output root or pass `--physical-names` (see
> [short physical names](resources/migration-report.md#short-physical-names)).

**Post-build follow-ups (offer after STEP 2 / STEP 2.5 finishes — never up front):**

1. **Dashboard audit (only if `summary.visuals_warned > 0`):** list warned visual count/names and
   offer the Tier-3 dashboard audit (`GO` or skip) per
   [dashboard-audit.md](resources/dashboard-audit.md).
2. **Upload to Microsoft Fabric? (optional follow-up):** ask:
   > *"Do you want to upload this to Microsoft Fabric?"*
   If the user says yes, open
   [`resources/live-tableau-and-fabric.md`](resources/live-tableau-and-fabric.md) — ask only then for
   the target Fabric workspace and conflict policy, deploy via `deploy_to_fabric.py`, and queue
   post-bind value reconciliation (`validation-reconciliation.md`).
3. **Live Tableau pull or reference images (only if requested):** if the user asks to pull directly
   from Tableau Server/Cloud or capture original Tableau reference images (`reference_images.py`),
   open [`resources/live-tableau-and-fabric.md`](resources/live-tableau-and-fabric.md).

<!-- ===== Run contract ends; detailed reference body below ===== -->

---

> **Updating this skill — only when the user asks**
> There is **no** mandatory per-session update check. When the user asks to *check for updates / update / upgrade / refresh the `tableau-migration` skill* (or "update yourself"), follow [`resources/self-update.md`](resources/self-update.md). It is a **version-aware reinstaller**, not a guess:
> - **Source of truth:** repo `https://github.com/Yarbrdab000/tableau-fabric-skills`, skill subpath `skills/tableau-migration`, version stamp `skills/tableau-migration/VERSION`. **Install target:** the folder this `SKILL.md` was loaded from (canonical); `~/.copilot/skills/tableau-migration` is a manual-only fallback.
> - **Compare, then act:** read installed `VERSION` → read remote `VERSION` → only reinstall if remote is newer (or the user forces). Install is an **explicit wholesale overwrite** (`scripts/` + `resources/` + `SKILL.md` + `VERSION`), then a **fail-loud verification** (assert `migrate_datasource` / `extract_calcs` / `fetch_tds` exist + run `pytest`; on failure, restore the backup and stop). Finish by reporting the delta (e.g. `1.2.1 → 1.3.0`).
> - **Mid-session caveat:** skills load at session start, so the update is not live until a **new** session.

> **CRITICAL NOTES**
> 1. To find the workspace details (including its ID) from a workspace name: list all workspaces, then use JMESPath filtering.
> 2. To find the item details (including its ID) from workspace ID, item type, and item name: list all items of that type in that workspace, then use JMESPath filtering.
> 3. **Column types are driven by the source schema, never guessed.** The DirectLake path types columns from the landed Delta schema; the Import/DirectQuery path types them from the Tableau `.tds` `<metadata-records>`. A datasource with no resolvable column metadata falls back to the land-to-Delta path — it is never deployed with inferred types.
> 4. **Calculated-field translation is a deterministic safe subset, not full coverage.** Anything outside the subset stays an inert `= 0` stub; the original Tableau formula is ALWAYS preserved as a `TableauFormula` annotation so a human (or an optional validation-gated LLM pass) can finish it. Never claim full DAX parity.
> 5. **Credentials and on-premises gateways are a manual security boundary.** This skill emits the model, the connection parameters, and the structured **bind inputs** (`connection_details_for_bind`), and can deploy the model itself via the bundled `scripts/deploy_to_fabric.py` (or delegate to `semantic-model-authoring`) — but the user enters credentials and selects/sets up the gateway. On a credential error, stop and have the user configure the connection.

# Tableau → Microsoft Fabric Migration — semantic models + rebuilt dashboards

This skill packages a proven Tableau → Fabric toolkit as a reusable migration skill. The **north star
is estate-wide rebuild** — point at a Tableau deployment and rebuild its datasources, calculated fields,
and workbooks as equivalent Fabric / Power BI assets, with **executed reconciliation** verifying the
numbers actually match. **A datasource** rebuilds as a semantic model (data model + relationships,
calculated fields → DAX, connection wired). **A workbook** migrates as a whole: that semantic model
**plus** its dashboards/worksheets rebuilt as a model-bound Power BI (PBIR) report — Tier-1 *structure*
(chart type, exact field bindings, position/layout, filters/parameters → slicers, default cross-filter,
structural titles/axis names) — packaged as an openable, model-bound `.pbip`. This report rebuild is a
**default deliverable**, not an add-on: the run's definition-of-done fails loud if a workbook lands no
bound report. **Deferred to a later pass:** model-object enrichment (hierarchies / display folders / RLS)
and visual *formatting* (specific colors, fonts, legends, conditional formats). See
[§ Feature Parity](#feature-parity-reference) for current vs. in-progress coverage.

## Inputs — Locate the Datasource FIRST

> **The datasource to migrate is supplied by the user. Do NOT assume it lives in the current repo or working directory.** This skill is the migration *toolkit*, not a datasource — a fresh checkout contains no `.tds`. Do **not** search the working directory, find nothing, and stall. Before any other phase, establish the input by asking the user which route applies:
>
> - **(A) Local file** *(simplest — no Tableau credentials)* — the user has (almost always **already attached**) a Tableau file. Use the attached / named file **directly** — do **not** search the repo or working directory for it, and do **not** unzip a `.tdsx`/`.twbx`; the bundled scripts (`migrate_estate.py` / `migrate_workbook`) ingest packaged files as-is. The extension decides the mode: `.twb`/`.twbx` → **workbook** (report + model), `.tds`/`.tdsx` → **datasource** (model only) — never conflate the two. If you must *read* the inner XML for inspection, open the package in memory with `encoding="utf-8-sig"` (the files carry a UTF-8 BOM) — but that is never a required migration step.
> - **(B) Live published datasource** — the user names a datasource published on Tableau Server / Cloud (a *name*, not a file path). Pull it down first with the **`tableau-datasource-profiler`** skill (or the Tableau **Download Data Source** REST API + Metadata API) using a PAT or Connected-App JWT; that yields the `.tds` this skill consumes, plus field/lineage metadata and reconciliation values.
>
> If the user just says "migrate my Tableau datasource" without specifying, **ask which route** (file path vs. published-datasource name + Tableau connection) rather than guessing. Once you hold the `.tds`, continue to the Migration Phases below.
>
> **Workbooks may embed several datasources.** A `.twb`/`.twbx` can contain more than one datasource (worksheet reference stubs and the `Parameters` pseudo-datasource are ignored). Call `list_workbook_datasources(source)` (or `workbook_datasources(xml)`) to enumerate the real ones; if there's exactly one, it's used automatically, otherwise pass `datasource="<name>"` to `migrate_datasource` to pick. Selecting an ambiguous workbook without a `datasource=` raises `AmbiguousDatasourceError` listing the choices.
>
> **Migrating a whole workbook (model + report together).** `migrate_datasource` is datasource-scoped — it builds the *model* for one datasource and never rebuilds the workbook's report. To rebuild an entire workbook as an openable project — its embedded datasource(s) **and** the report bound to them — call **`migrate_workbook(source, write_to=…)`** (in `migrate_estate.py`). It is the single-workbook form of `migrate_estate` (the estate loops it per workbook), so one workbook and a whole estate share one code path; a multi-datasource workbook consolidates **all** its embedded datasources into one model (disconnected table islands, each bound to its own connection) with a single report bound to it. Prefer it over `migrate_datasource` whenever the input is a workbook and you want the report, not just a datasource model.

## Prerequisite Knowledge

This skill is **self-contained** — the bundled scripts cover the full migration (parse → TMDL → calc→DAX → connection → deploy). Fabric token audiences and the deploy REST flow are documented inline below and in `scripts/deploy_to_fabric.py`. When the optional peer skills (`semantic-model-authoring`, `semantic-model-consumption`) are installed alongside this one, they provide deeper general-Fabric REST / `az` references and best-practice analysis — but they are **not required**.

> **This skill can deploy the model itself via the bundled `scripts/deploy_to_fabric.py`, or delegate model deploy / edit / refresh / best-practice analysis and connection binding to the `semantic-model-authoring` skill, with DAX round-trip validation via `semantic-model-consumption` (FabricIQ `ExecuteQuery`).** It owns the Tableau-side reconstruction (datasource → TMDL, calc → DAX, connection → M).

---

## Table of Contents

| Topic | Reference |
|---|---|
| **Live Tableau Pull & Fabric Upload** (opt-in) | [live-tableau-and-fabric.md](resources/live-tableau-and-fabric.md) |
| **Migration Orchestrator** | [migration-orchestrator.md](resources/migration-orchestrator.md) |
| API-Driven Migration Workflow | [§ API-Driven Migration Workflow](#api-driven-migration-workflow) |
| Migration Phases (ordered) | [§ Migration Phases](#migration-phases-execute-in-order) |
| Migration Workload Map | [§ Migration Workload Map](#migration-workload-map) |
| Storage-Mode Selection (extract/live/custom-SQL) | [storage-mode-selection.md](resources/storage-mode-selection.md) |
| Semantic Model Rebuild (TMDL, types, relationships) | [semantic-model-rebuild.md](resources/semantic-model-rebuild.md) |
| Calculated Field → DAX | [calc-to-dax.md](resources/calc-to-dax.md) |
| Second Compiler (Tier-1 assisted translation) | [second-compiler.md](resources/second-compiler.md) |
| Tier-1 Charter (Tier-0 vs Tier-1 boundary) | [tier1-charter.md](resources/tier1-charter.md) |
| Connection → M Partition & Binding | [connection-binding.md](resources/connection-binding.md) |
| Validation & Reconciliation (ExecuteQuery vs VDS) | [validation-reconciliation.md](resources/validation-reconciliation.md) |
| Migration Gotchas | [migration-gotchas.md](resources/migration-gotchas.md) |
| PBIR Property Discovery (ask Desktop what JSON a feature writes) | [pbir-property-discovery.md](resources/pbir-property-discovery.md) |
| Desktop Bridge Reload (re-read an edited PBIP in ~1 s, no restart) | [desktop-bridge-reload.md](resources/desktop-bridge-reload.md) |
| Troubleshooting — "I need help" (guided menu) | [troubleshooting.md](resources/troubleshooting.md) |
| Security & Governance | [security-governance.md](resources/security-governance.md) |
| Migration Report | [migration-report.md](resources/migration-report.md) |
| Updating / upgrading this skill | [self-update.md](resources/self-update.md) |
| Feature Parity Reference | [§ Feature Parity Reference](#feature-parity-reference) + [feature-parity.md](resources/feature-parity.md) |
| Must / Prefer / Avoid | [§ Must / Prefer / Avoid](#must--prefer--avoid) |

### Context Loading Guide

> **IMPORTANT — Load only what you need.** Do NOT read all resource files upfront. Load the specific file for the phase you are executing:

| When | Read This File | Lines |
|---|---|---|
| User asks to upload to Fabric, pull live from Tableau Server/Cloud, or capture reference images | [live-tableau-and-fabric.md](resources/live-tableau-and-fabric.md) | ~160 |
| User asks to migrate a datasource (full orchestration) | [migration-orchestrator.md](resources/migration-orchestrator.md) | ~210 |
| Deciding storage mode for a datasource | [storage-mode-selection.md](resources/storage-mode-selection.md) | ~150 |
| Generating the TMDL model (types, columns, relationships) | [semantic-model-rebuild.md](resources/semantic-model-rebuild.md) | ~180 |
| Translating calculated fields | [calc-to-dax.md](resources/calc-to-dax.md) | ~200 |
| A calc fell back / handling the Tier-1 handoff | [second-compiler.md](resources/second-compiler.md) | ~200 |
| Why a construct is Tier-0 vs Tier-1 (the boundary) | [tier1-charter.md](resources/tier1-charter.md) | ~190 |
| Emitting M partitions / binding the connection | [connection-binding.md](resources/connection-binding.md) | ~170 |
| Validating the migrated model | [validation-reconciliation.md](resources/validation-reconciliation.md) | ~140 |
| Troubleshooting failures | [migration-gotchas.md](resources/migration-gotchas.md) | ~120 |
| User says **"I need help"** / "it's not working" (guided menu) | [troubleshooting.md](resources/troubleshooting.md) | ~200 |
| Production security setup | [security-governance.md](resources/security-governance.md) | ~110 |
| Generating the migration report | [migration-report.md](resources/migration-report.md) | ~90 |
| User asks to **update / upgrade this skill** | [self-update.md](resources/self-update.md) | ~110 |
| Feature parity / what is NOT migrated | [feature-parity.md](resources/feature-parity.md) | ~80 |

### Bundled Scripts

The pure-Python cores are offline, deterministic, and stdlib-only (no Spark / pandas required to run them):

| Script | Purpose |
|---|---|
| [`scripts/fetch_tds.py`](scripts/fetch_tds.py) | **Tableau-side download** (stdlib-only): REST sign-in (PAT **or** Connected-App JWT), find a published **datasource _or_ workbook** by name (or LUID), download it, and extract the inner `.tds` from a `.tdsx` (`inner_tds_from_zip`) **or** the inner `.tds`/`.twb` from any Tableau archive incl. `.twbx` (`inner_doc_from_zip`). CLI (`--datasource-name`/`--datasource-luid`/`--workbook-name`/`--workbook-luid`, `--include-extract`, `--out`) **and** importable (`sign_in`, `resolve_datasource_luid`, `download_datasource`, `resolve_workbook_luid`, `download_workbook`). Use this instead of hand-writing Tableau REST. |
| `calc_to_dax.py` | Deterministic, typed Tableau calc → DAX translator. Recursive-descent parser: single-field aggregations + arithmetic, `IF`/`ELSEIF`/`IIF` conditionals, comparison + `AND`/`OR`/`NOT`, and `ZN`/`IFNULL`/`ISNULL`; `None` on fallback. Plus `suggest_assisted_dax` — idiom suggestions (e.g. argmax-over-a-dimension) the second compiler validates and lands automatically, never silently live before validation. |
| [`scripts/translation_router.py`](scripts/translation_router.py) | **Tier-0 → Tier-1 support layer** (pure, dependency-free). `classify_fallback(reason, role, fields)` — the **router** — maps the deterministic engine's honest `fallback_reason` to a stable charter category (`model_object_parameter` / `missing_addressing_intent` / `missing_outer_aggregation` / `dax_language_gap` / `type_or_shape_mismatch` / `unresolved_reference` / `unsupported_other`) + agent guidance; drives `translation_handoff` (the second-compiler input). `check_candidate_dax(dax, request)` — the **syntactic gate** — vets a second-compiler candidate (balanced parens/brackets/quotes, not an inert stub, no leftover `{FIXED}`/`[Parameters]` idioms) before it may land. See [second-compiler.md](resources/second-compiler.md). |
| [`scripts/second_compiler.py`](scripts/second_compiler.py) | **Offline second-compiler landing driver (`--second-compile` / `--author <json>`).** Seeds keystone DAX (from your `--author` JSON and/or built-in idiom detectors), cascades dependent calcs to a fix-point, and runs `check_candidate_dax`, `reference_gate`, and the offline veto-only CSV `reconciliation_oracle` — **zero Fabric, Power BI Desktop, or Tableau VDS dependency**. |
| [`scripts/reference_gate.py`](scripts/reference_gate.py) | **Offline model-reference gate.** Parses the emitted TMDL surface and verifies every `'Table'[Column]` and `[Measure]` referenced by a second-compiler candidate actually exists in the model (catching sanitized column names and `(copy)_NNNN` collisions before landing). |
| [`scripts/reconciliation_oracle.py`](scripts/reconciliation_oracle.py) | **Offline local CSV reconciliation oracle (stdlib-only, veto-only on `FAIL`).** Evaluates supported single-table scalar candidates against materialized local CSVs from `.twbx`/`.tdsx` without Tableau VDS, Fabric, or Desktop; rejects proven divergence (`FAIL`) and lets `PASS` and `INCONCLUSIVE` land. |
| [`scripts/translation_reconcile.py`](scripts/translation_reconcile.py) | **Optional live-reconciliation comparison core (STEP 4).** Compares injected `fabric_oracle` (`ExecuteQuery`) values against Tableau VDS values at fixed grain within tolerance; advisory post-deploy verification, never a prerequisite to run the second compiler locally. |
| [`scripts/tmdl_generate.py`](scripts/tmdl_generate.py) | TMDL generators: typed columns, tables, measures, relationship inference, model files. |
| [`scripts/field_resolver.py`](scripts/field_resolver.py) | Unambiguous caption → column resolver for the DirectLake (landed-Delta) path. |
| [`scripts/storage_mode.py`](scripts/storage_mode.py) | Per-datasource storage-mode auto-selection (pure policy). |
| [`scripts/build_diff.py`](scripts/build_diff.py) | **Compare two migration output trees and report what SUBSTANTIVELY changed** — after an engine upgrade, when reproducing a defect, or to confirm a change did only what it claimed. Classifies the terms that differ between any two runs and carry no information (the build root embedded in each model's M `Source = ...`, in plain / POSIX / **JSON-escaped** spellings; `lineageTag` identity GUIDs; timestamps) and reports each **separately** rather than masking it — so `0 GUID differences` stays distinguishable from `GUIDs were masked`. CLI (`build_diff.py <tree-a> <tree-b> [--show N] [--strict]`) **and** importable (`compare`, `normalize`, `root_spellings`). Exit `0` clean / `1` substantive / `2` instrument error, so it is usable as a gate and a wrong path can never read as a clean run; `compare()` raises rather than returning a clean result on an empty tree. |
| [`scripts/connection_to_m.py`](scripts/connection_to_m.py) | Parse Tableau `.tds`/`.twb` → descriptor (`parse_tds(text, select=None)`); **`extract_calcs`** (calculated fields → `calcs=`); **`workbook_datasources`** (list selectable datasources, skipping `Parameters` + worksheet stubs); emit M partitions + bind details (`connection_details_for_bind`); M-path field resolver. |
| [`scripts/assemble_model.py`](scripts/assemble_model.py) | Tier-1 orchestrator: `.tds`/`.twb` → full Fabric SemanticModel definition (TMDL parts + `.platform` + `.pbism`), base64 deploy payload. **One-call `migrate_datasource(.tdsx/.tds/.twbx/.twb/text, datasource=None)` → `{parts, report, bind}`** (auto-extracts calcs; `datasource=` selects from a multi-datasource workbook; a genuine fallback returns `parts={}` + `report["landing_plan"]` via `directlake_landing_plan`); `list_workbook_datasources`, `write_model_folder` / **`write_local_pbip`** for local output. |
| [`scripts/migrate_estate.py`](scripts/migrate_estate.py) | **Estate + workbook orchestrator.** `migrate_estate(source, out)` migrates a whole folder / site (every datasource + workbook) in one run. **`--scan`** is a read-only pre-build gate: it writes `<out>/scan.json` naming each workbook's published datasource and whether it's in scope, and **exits non-zero** while any is missing (run it before building so a published-backed workbook is never rebuilt to an empty report — see STEP 1.5). **`migrate_workbook(source, write_to=…, name=None)`** is the single-workbook primitive the estate loops: it rebuilds the workbook's embedded datasource(s) into one semantic model **and** the workbook's report bound to it — an openable `pbip/<Name>/` (plus a bare `reports/<Name>.Report`); a multi-datasource workbook consolidates every embedded datasource into one model (disconnected table islands, each bound to its own connection) with a single report bound to it. Reach for it (over `migrate_datasource`) whenever the input is a **workbook** and you want the **report**, not just a datasource model. |
| [`scripts/reference_images.py`](scripts/reference_images.py) | **Reference-image acquisition (D7 / STEP 1.6) — optional, and NEVER blocks a build.** One seam that produces a PNG of every ORIGINAL Tableau dashboard, whatever the user has: `--mode rest` (server-rendered via `fidelity_reference`, RLS applied), `--mode export` (a Print-to-PDF, a **PowerPoint** export, or a folder of PNGs), `--mode capture` (drives Tableau Desktop here — vendored `scripts/capture/`, ~20s, ~1.5s foreground takeover; run `--preflight` first to see whether it can), `--mode drop` (hand-placed files) and `--mode skip`. Writes `<run>/out/reference_images/` + `manifest.json`. **Always exits 0** — coverage lives in the manifest, never the exit code, so nothing can gate a migration on it; `skip` and total failure still write a manifest so "no images" is explicit. **Join on `images[n].dashboard` (the exact Tableau name, = the report page's `displayName`), never on a filename** — three different sanitizers are in play and none derives from another. Each image carries a `confidence` (`named` from a PowerPoint's per-slide sheet name > `content` inferred from PDF page text > `content-weak` > `tab-order`). |
| [`scripts/estate_survey.py`](scripts/estate_survey.py) | **Estate planning surface (read-only, pre-fetch).** Surveys a live site's **published-datasource dependency graph from REST ground truth** (`/workbooks/{id}/connections` → `type: sqlproxy`), because sizing an estate from the Metadata API's `embeddedDatasources` scores published-backed workbooks as trivially simple — their calcs live in the *datasource*, and only a `sqlproxy` stub travels with the workbook (measured: 0 of 13 dependencies reported where REST shows 9 of 13). Emits `fetch_order` (every required datasource before the workbooks needing it), per-workbook `complexity_understated`, and `unresolved_dependencies`; **exits non-zero** while any is unresolved. Joins **by name, never by the connection's `datasource.id`** (that id is not the site LUID — an id-join matches nothing and reads as "no dependencies"); a name matching several projects is reported `ambiguous`, never guessed. Fully paginated. The offline core (`build_survey` / `resolve_dependency` / `fetch_order`) takes plain payloads and `survey_site(call, site_id)` takes an injected transport, so all of it is testable without a server. **The --json payload is a CONSUMED CONTRACT** (#114): a downstream assessment tier parses it for migration order, and a renamed key fails silently over there -- zero edges reads exactly like a site with no published datasources. It therefore carries schema_version, and SURVEY_CONTRACT_KEYS names every consumed path; 	ests/test_estate_survey_contract.py walks that list against a real payload, so a rename is a test failure rather than a review that looks harmless. Bump MINOR to add a key, MAJOR to rename/remove one. |
| [`scripts/fabric_oracle.py`](scripts/fabric_oracle.py) | **The `fabric_oracle` seam (opt-in, off by default).** `translation_reconcile` is the offline half of the Tier-1 empirical proof and executes nothing; the executing half is an injected `fabric_oracle(dax_query) -> result` callable that nothing used to pass, leaving the loop written, tested and **unreachable**. This module is the wiring — it still executes no DAX and adds no dependency. It defines the contract (`normalize_result` delegates to `translation_reconcile.extract_scalar`, so there is one parser, not two), lets any executor **self-certify offline** against it (`conforms`), adapts an external process into the callable shape (`subprocess_oracle`, and `persistent_oracle` for an executor whose startup is expensive — opening and refreshing a PBIP costs minutes), and drives the loop over an emitted model (`verify_model`). The measures come from the emitted **TMDL**, which already carries BOTH sides — the landed DAX and the original `annotation TableauFormula` — so no report-schema change is needed. **Nothing reads `verified` without both sides present**: no oracle, no ground truth, an oracle that errors, or one that raises all yield `not-evaluated` *by construction*. CLI sidecar `--model-dir … [--oracle-cmd … [--persistent]] [--ground-truth …]`; exits non-zero only on a proven `mismatch`. |
| [`scripts/deploy_to_fabric.py`](scripts/deploy_to_fabric.py) | Self-contained Fabric REST deploy (stdlib-only urllib): createOrUpdate / updateDefinition of the SemanticModel, 202 LRO polling, optional refresh + gateway bind. **Also deploys the workbook's REPORT** as a Fabric `reports` item — `deploy_pbip` / `deploy_report` + the fail-closed `rebind_report_byConnection` (rewrites `definition.pbir` to a **`byConnection`** `semanticmodelid=<id>` reference, required for REST deploy) via `--pbip` / `--report-dir`. Importable `acquire_token` (handles `az` on Windows) + `refresh_dataset` / **`recalc_dataset`** (a default, credential-free `type: Calculate` ProcessRecalc that processes the Import calc tables so a composite model opens without benign warning triangles; `--no-recalc` to skip) for post-deploy ops. Lets the skill finish **in Fabric** without depending on a peer skill. |
| [`scripts/remediation_worklist.py`](scripts/remediation_worklist.py) | **Assisted tier (opt-in), producer.** Folds the engine's `warnings` + `candidate_records` into ONE structured, machine-readable, per-visual **remediation worklist** that covers the ENTIRE dashboard (every rebuilt visual, `ok` or `needs_attention`), is a **superset of the warnings**, and tags each item with a deterministic category + severity + remediation hint. Emitted additively as the `worklist` key on `migrate_twb_to_pbir(...)` and via the `--worklist PATH` CLI sidecar. Read-only — never touches the emitted PBIR. |
| [`scripts/monotonic_gate.py`](scripts/monotonic_gate.py) | **Assisted tier (opt-in), safety net.** A deterministic selector that scores a deterministic-baseline visual and an assisted-candidate visual on the SAME axes — **structural** (reuses `fidelity_oracle`: type/fields/roles/position) + **feature** (continuous colour-fill richness, per-point colour, data labels, legend, title, read off the emitted objects) — and keeps the assisted visual ONLY when it regresses no scored component; otherwise reverts to the deterministic object by identity. Makes opting into the assisted tier **provably ≥ the deterministic tier, per visual**. Pure `decide()` core + batch `gate_changes()` + `verify_monotonic()`. |
| [`scripts/audit_tier.py`](scripts/audit_tier.py) | **Assisted tier (opt-in), Tier-3 orchestrator.** `build_dashboard_audit(...)` folds the worklist (coverage + priority + items) and the viz-advisor chart alternatives into ONE priority-ordered, **full-dashboard** audit request (every visual, highest-attention first; dashboard-scope items never dropped); `audit_prompt(...)` renders the out-of-band runbook. `land_dashboard_audit(...)` runs every proposed replacement through `monotonic_gate` and reports how many flagged visuals actually improved. Built on demand via the `--audit PATH` CLI sidecar; **not** on the default migrate path (byte-identical). |

For exact signatures and a copy-paste **download → migrate → deploy** snippet, see [public-api.md](resources/public-api.md).

Run the test suite with `pytest` from `skills/tableau-migration/` (2,600+ offline assertions).

### Optional: assisted chart-fidelity tier (opt-in, additive)

The default migrate path is unchanged and byte-identical. When a user wants higher chart fidelity than
the deterministic rebuild, three opt-in modules layer on top **without ever regressing** it:

1. **Worklist** — every run already exposes a per-visual `worklist` (also `--worklist PATH`): a
   full-dashboard, prioritised superset of the warnings naming exactly what each visual is missing.
2. **Audit** — `--audit PATH` (or `audit_tier.build_dashboard_audit`) turns that worklist + chart-type
   advice into ONE priority-ordered audit request covering **every** visual, plus a runbook prompt for
   the out-of-band LLM/vision pass to propose faithful improvements.
3. **Gate** — `audit_tier.land_dashboard_audit` runs each proposed visual through `monotonic_gate`, which
   keeps an assisted visual **only when it regresses nothing** vs the deterministic rebuild (else reverts
   to the deterministic object). So opting into the assisted tier is **provably ≥ deterministic, per
   visual** — "better no matter what". None of this touches the default emit.

```powershell
# deterministic rebuild + both opt-in sidecars (PBIR parts are identical with or without the flags)
py -3.11 scripts\twb_to_pbir.py "workbook.twb" -o out --report R --worklist out\worklist.json --audit out\audit.json
```

---

## API-Driven Migration Workflow

This skill rebuilds Tableau artifacts via REST APIs — no Tableau or Fabric UI required.

### Authentication

| Target | Token Audience |
|---|---|
| Tableau REST / Metadata / VizQL Data Service | Tableau PAT or Connected-App JWT (per the Tableau server) |
| Fabric REST API (deploy, bind) | `https://api.fabric.microsoft.com` |
| Power BI dataset refresh | `https://analysis.windows.net/powerbi/api` |

> The bundled `scripts/deploy_to_fabric.py` acquires the Fabric / Power BI token for you (`--token`, the `FABRIC_TOKEN` env var, or `--use-az` → `az account get-access-token`). Tableau tokens come from the source Tableau Server/Cloud.

> **Source extraction**: the Tableau **Download Data Source** REST API returns a `.tds` (or `.tdsx` zip) — the authoritative source for connection class, server, database, relations, and column types. The **Metadata API** (GraphQL) supplies datasource/field/lineage metadata. The **VizQL Data Service** supplies real values used for reconciliation. Treat all downloaded artifacts as **sensitive plaintext**.

### Migration Phases (Execute in Order)

| Phase | Tableau Source | Fabric Target | Resource |
|---|---|---|---|
| Phase 0 | Connectivity (REST/Metadata/VDS auth) | — | [migration-orchestrator.md](resources/migration-orchestrator.md) |
| Phase 1 | Datasource metadata + `.tds` connection | Normalized descriptor | [storage-mode-selection.md](resources/storage-mode-selection.md) |
| Phase 2 | Datasource shape → storage mode | Import / DirectQuery / DirectLake decision | [storage-mode-selection.md](resources/storage-mode-selection.md) |
| Phase 3 | Schema + fields | TMDL tables, typed columns, relationships | [semantic-model-rebuild.md](resources/semantic-model-rebuild.md) |
| Phase 4 | Calculated fields | DAX measures (+ preserved formula annotations) | [calc-to-dax.md](resources/calc-to-dax.md) |
| Phase 5 | Connection | M partitions + Fabric connection bind | [connection-binding.md](resources/connection-binding.md) |
| Phase 6 | Deploy & refresh | Semantic model **+ report** (bundled `scripts/deploy_to_fabric.py` — `--pbip` deploys the model then the report rebound `byConnection`; or delegate the model to `semantic-model-authoring`) | [migration-orchestrator.md](resources/migration-orchestrator.md) |
| Final | Validation & reconciliation | Verified model | [validation-reconciliation.md](resources/validation-reconciliation.md) |
| Optional | Security & Governance | — | [security-governance.md](resources/security-governance.md) |

> **Phase order matters**: the storage-mode decision (Phase 2) determines how columns are typed (Phase 3) and how the connection is wired (Phase 5). The DirectLake fallback path additionally requires the data to be landed as Delta first.

---

## Migration Workload Map

| Tableau Component | Fabric / Power BI Target | Notes |
|---|---|---|
| **Published Data Source** (`.tds` / `.tdsx`) | **Semantic Model** (TMDL) | The core migration unit. |
| **Physical table relation** | **Model table + partition** | One table per relation; storage mode per [storage-mode-selection.md](resources/storage-mode-selection.md). |
| **Extract** (`.hyper`) | **Import** model | Snapshot-to-snapshot; live DirectQuery offered as an alternative when the source is supported. |
| **Live connection** (SQL Server/Snowflake/Postgres/…) | **DirectQuery** model | Live-to-live via an M partition + Fabric Data Connection. |
| **Custom SQL** in a connection | **`Value.NativeQuery`** partition | Native query preserved with `[EnableFolding=true]`. SQL Server family folds against the database handle; Databricks folds against a drilled `Kind="Database"` catalog handle (never the `Catalogs()` root) and the output is aliased back to the model's `sourceColumn`s. Other connectors (e.g. Snowflake) emit a deploy-valid scaffold flagged `needs_review` for manual completion. |
| **Calculated field** (safe subset) | **DAX measure** | Aggregations (`SUM/AVG/MIN/MAX/MEDIAN/COUNT/COUNTD`) + arithmetic, `IF`/`ELSEIF`/`IIF`, comparisons + `AND`/`OR`/`NOT`, `ZN`/`IFNULL`/`ISNULL`; everything else → preserved-formula stub. |
| **Hidden join keys** (`<Base> (<Table>)`) | **Model relationship** | Direction inferred from real landed cardinality. |
| **Worksheet / Dashboard** | **Power BI report (PBIR)** | ✅ **Supported (preview)** — Tier-1 *structure* rebuilt (chart type, exact field bindings, position/layout, filters/parameters → slicers) into an openable, model-bound `.pbip`; visual *formatting* (colors, fonts, legends) is deferred to a later pass. |

### Decision Tree: Which storage mode?

```text
Tableau datasource
├── single relation that is a cross-engine join/union tree, OR a multi-connection table that
│     can't be routed to a specific upstream, OR no column metadata → FALL BACK: land-to-Delta + DirectLake
├── unknown/unmapped connector class                         → FALL BACK: land-to-Delta + DirectLake
├── flat file (Excel/CSV)                                    → Import (set file path)
├── extract enabled                                          → Import (snapshot); offer live DirectQuery if source supported
└── live relational (SQL Server/Azure SQL DB/Postgres/MySQL/Redshift) → DirectQuery (M fully emitted)
    ├── multiple named connections (each table → its own source) → DirectQuery rebuild + model relationships (DEFAULT, not a fallback)
    ├── Oracle / Snowflake / Databricks                       → DirectQuery mode; deploy-ready per-connector M emitted
    └── Teradata / BigQuery                                   → DirectQuery mode; flagged scaffold until a live navigator verifies the M
```

> **Default-direct policy.** Each table is rebuilt against its own source — **including** a federated
> datasource with several named connections, because Power BI relates the tables in the model layer.
> Land-to-Delta + DirectLake is an explicit **option**, auto-suggested only for the genuinely-undoable
> shapes above; when it triggers, `migrate_datasource` returns a `report["landing_plan"]` to act on.

> **Local-data POC (opt-in, no Fabric).** For a laptop demo — or a customer whose source connector
> has no live Power BI equivalent (S3 / MinIO, generic ODBC, Web Data Connector) and so would
> otherwise only get a `landing_plan` — pass `migrate_datasource(..., local_data=...)` to build a
> **clickable local Import model backed by real data in local CSV files**, with no Fabric workspace,
> lakehouse, or Azure Key Vault. `local_data` accepts a `{table: csv_path}` map, a directory of
> `*.csv`, a single `.csv`, a `.hyper`/`.tdsx`/`.twbx` file, or `True` (auto-extract the source's own
> `.hyper`). It reuses the proven `Csv.Document` Import generator (typed columns, calc→DAX, Date
> dimension, relationships, parameters) and reports under the additive `report["local_import"]` key.
> Auto-extracting a `.hyper` needs the optional `tableauhyperapi` wheel (`pip install tableauhyperapi`);
> bringing your own CSVs needs no extra dependency. **Limitation:** column types/renames line up only
> when the CSV headers match the `.tds` `<metadata-records>` remote names — otherwise the data still
> loads (headers promoted) but those columns stay untyped. When `local_data` is omitted the run is a
> byte-identical no-op.

See [storage-mode-selection.md](resources/storage-mode-selection.md) for the full policy and `scripts/storage_mode.py` for the executable version.

---

## Must / Prefer / Avoid

### MUST DO
- **Type every column from the source schema** (landed Delta for DirectLake, `.tds` `<metadata-records>` for Import/DirectQuery). Never deploy a model with inferred/guessed types — fall back instead.
- **Preserve every original Tableau formula** as a `TableauFormula` annotation on its measure, translated or not. This is the audit/repair safety net.
- **Default to a direct per-table rebuild** — each table binds to its own source, and Power BI relates multi-source tables in the model layer (so a federated, multi-connection datasource rebuilds direct, not via a lakehouse). Land-to-Delta + DirectLake is the explicit **option**, used only when a shape genuinely can't be rebuilt directly: a cross-engine join/union relation tree, a multi-connection table that can't be routed to a specific upstream, an unmapped connector, or missing column metadata. On that path `migrate_datasource` returns `report["landing_plan"]`.
- **Land data as Delta before generating a DirectLake model** — DirectLake binds to OneLake Delta, so the tables must exist first.
- **Deploy with the bundled `scripts/deploy_to_fabric.py`** (self-contained Fabric REST) so the migration finishes in Fabric without a peer-skill dependency; **or delegate deploy / bind / refresh / best-practice analysis** to `semantic-model-authoring` when that skill is available. Either way, do not hand-roll the `createItem` request inline.
- **Validate translated measures** by reconciling `ExecuteQuery` results against Tableau VDS values before declaring parity (see [validation-reconciliation.md](resources/validation-reconciliation.md)).

### PREFER
- **The lowest-friction storage mode per datasource** (extract→Import, live→DirectQuery) over forcing one mode across the estate.
- **`DIVIDE()` over `/`** and fully qualified `'Table'[Column]` references in generated DAX — the translator already emits these, aligning to standard Power BI DAX best practices (and `semantic-model-authoring`'s dax-guidelines when that peer skill is installed) so measures pass best-practice analysis.
- **DirectQuery native query with `[EnableFolding=true]`** for custom SQL so the query folds to the source.
- **A validation-gated LLM fallback (second compiler)** (opt-in) for stub measures — author faithful DAX grounded by the preserved formula + resolved model identifiers, gate offline with `check_candidate_dax` + `reference_gate` (plus automatic veto-only CSV `reconciliation_oracle.py` via `--author`), and land immediately; never block on live VDS/Fabric reconciliation (which is an optional post-deploy STEP 4 check).

### AVOID
- **Do not type Power BI columns from Tableau field roles or names** — use the physical source schema.
- **Do not claim a calculated field was "numerically verified"** unless live reconciliation (ExecuteQuery vs VDS) passed — a deterministic or offline-gated second-compiler candidate that has not been queried live is *translated / gate-passed (not yet reconciled)*, whereas an inert `= 0` / `BLANK()` stub is not a translation.
- **Do not emit a blind `(server, database)` call for Oracle/Teradata/Snowflake/BigQuery** — their signature/navigation differs; emit the verified per-connector M, or a flagged scaffold, but never a guessed 2-arg call.
- **Do not expand a Tableau join/union tree into independent Power BI tables** — that changes grain and breaks measures. Fall back.
- **Do not put credentials in the model, M code, `.tds` artifacts, or the migration report** — binding links IDs only; credentials are entered by the user on the connection.

---

## Examples

See the resource files for full walkthroughs. Key quick references:

**Calculated field → DAX (safe subset)**

```text
Tableau:  SUM([Profit]) / SUM([Sales])
DAX:      DIVIDE(SUM('Orders'[Profit]), SUM('Orders'[Sales]))
```

**Conditional + null handling → DAX (still inside the subset)**

```text
Tableau:  IF SUM([Sales]) > 0 THEN ZN(SUM([Profit])) / SUM([Sales]) ELSE 0 END
DAX:      IF(SUM('Orders'[Sales]) > 0, DIVIDE(COALESCE(SUM('Orders'[Profit]), 0), SUM('Orders'[Sales])), 0)
```

**Calculated field → preserved stub (outside the subset)**

```tmdl
measure 'Profit Bucket' = 0
    annotation TableauFormula = IF [Profit] > 0 THEN "Gain" ELSE "Loss" END
```

**Assisted translation → labeled suggestion → automatic validation-gated landing**

When a calc falls back to a stub, an **idiom registry** (`suggest_assisted_dax`) is consulted for
higher-level patterns whose faithful DAX is a *semantic* rewrite — e.g. **argmax-over-a-dimension**
("the city with the most sales", `IF [max city sales] = {FIXED [State],[City]:SUM([Sales])} THEN [City] END`).
A match is emitted as a **candidate** on the still-inert measure — never silently live before validation —
and surfaced in `report["assisted_suggestions"]`:

```tmdl
measure 'city with the most sales' = 0
    annotation TableauFormula = IF [Calculation_99] = {FIXED [State],[City]:SUM([Sales])} THEN [City] END
    annotation TranslationSuggestion = VAR __detail = CALCULATETABLE(ADDCOLUMNS(SUMMARIZE('Orders', 'Orders'[State], 'Orders'[City]), "@value", CALCULATE(SUM('Orders'[Sales]))), ALLEXCEPT('Orders', 'Orders'[State])) VAR __max = MAXX(__detail, [@value]) RETURN CONCATENATEX(FILTER(__detail, [@value] = __max), 'Orders'[City], ", ")
    annotation TranslationSuggestionPattern = argmax-dimension
```

Landing is **batch, not per-calc** — and once the user has authorized the second-compiler stage (see
*Post-Migration* step 3), it is **automatic** with no per-calc approval prompt: the second compiler
validates the `assisted_suggestions` list (the syntactic gate always; the reconciliation oracle when data
is landed), then re-runs with the validated subset to flip them into real measures in one pass (tagged
`TranslatedBy = assisted translation (human-approved)` — the historical provenance stamp for the assisted
tier). The deterministic safe-subset behavior is unchanged for everything else.

```python
from assemble_model import migrate_tds_to_semantic_model

# Pass 1 — see what the idiom registry can offer (nothing is live yet):
out = migrate_tds_to_semantic_model(tds_text, model_name="Superstore", calcs=calcs)
pending = out["report"]["assisted_suggestions"]   # [{measure, pattern, dax, confidence, caveats}, ...]

# The second compiler validates each candidate. Pass 2 — flip the validated ones into real measures:
approved = {s["measure"]: s["dax"] for s in pending}   # or filter by s["pattern"] == "argmax-dimension"
final = migrate_tds_to_semantic_model(tds_text, model_name="Superstore",
                                      calcs=calcs, approved_calc_dax=approved)
```

**Live SQL Server datasource → DirectQuery M partition**

```tmdl
expression Server = "myserver.database.windows.net" meta [IsParameterQuery=true, Type="Text", IsParameterQueryRequired=true]
expression Database = "Superstore" meta [IsParameterQuery=true, Type="Text", IsParameterQueryRequired=true]

table Orders
    column Sales
        dataType: double
        sourceColumn: Sales
    partition Orders = m
        mode: directQuery
        source =
            let
                Source = Sql.Database(#"Server", #"Database"),
                Data = Source{[Schema="dbo", Item="Orders"]}[Data]
            in
                Data
```

**Storage-mode decision (script)**

```python
from connection_to_m import parse_tds
from storage_mode import select_storage_mode

descriptor = parse_tds(open("datasource.tds", encoding="utf-8").read())
decision = select_storage_mode(descriptor)
# decision -> {'mode': 'DirectQuery', 'connector': 'Sql.Database', 'fully_supported': True, ...}
```

---

## Feature Parity Reference

Full matrix in [feature-parity.md](resources/feature-parity.md). Headline parity:

| Capability | Status |
|---|---|
| Datasource → semantic model (tables, typed columns) | ✅ High parity (types from source schema). |
| Relationship inference (hidden join keys) | ✅ Inferred from real landed cardinality (DirectLake path). |
| Calculated field → DAX | ⚠️ **Safe subset** — aggregations + arithmetic, `IF`/`ELSEIF`/`IIF`, comparisons + boolean logic, null handling (`ZN`/`IFNULL`/`ISNULL`), `CASE`→`SWITCH`, **FIXED / table-scoped LOD** (`CALCULATE(…, ALLEXCEPT/ALL)`), and row-level date/string functions (as calculated columns); `INCLUDE`/`EXCLUDE` LODs, non-additive re-aggregations, and view-context-dependent table calcs remain preserved stubs. |
| Storage mode / upstream connection | ✅ Auto-selected; `Sql.Database` family (SQL Server/Azure SQL DB/Postgres/MySQL/Redshift) plus Oracle, Snowflake, and Databricks emit deploy-ready per-connector M; Teradata/BigQuery are flagged scaffolds (live-navigator M not yet verified). |
| LOD expressions (FIXED/INCLUDE/EXCLUDE) | ⚠️ **FIXED translated** — single/multi-dim and table-scoped `{AGG(…)}` (`SUM`/`AVG`/`MIN`/`MAX`/`COUNT`; nested when each inner grain is a superset) → `CALCULATE(…, ALLEXCEPT/ALL)`, or `AGGX(SUMMARIZE(…), CALCULATE(…))` when re-aggregated. `INCLUDE`/`EXCLUDE`, non-additive `COUNTD` re-aggregation, and cross-table LODs → preserved stubs for manual/LLM completion. |
| View-only quick table calcs (running total, YTD (+growth), moving average, percentile, compound growth, percent difference, percent of total, year-over-year, difference) | ✅ **Rebuilt as Power BI Visual Calculations** on the report (`RUNNINGSUM`/`MOVINGAVERAGE`/`RANK`/`PREVIOUS`/`FIRST`/`ROWNUMBER`/`COLLAPSEALL` over the visual's own matrix axis), with the axis derived from the *view* and the original Tableau spec kept as provenance; a calc whose axis/offset/chain can't be pinned from the workbook routes to review, never a guess. |
| Worksheet / dashboard → Power BI report (PBIR) | ⚠️ **Supported (preview)** — Tier-1 *structure* (chart type, exact field bindings, position/layout, filters/parameters → slicers, default cross-filter, structural titles/axis names) rebuilt into an openable, model-bound `.pbip`; visual *formatting* (colors, fonts, legends, conditional formats) is not yet applied (deferred to a later pass). |
| Row-level security (wired user filters) | ⚠️ Translatable `USERNAME()` filters → TMDL `role`; group/compound logic fails closed (`FALSE()` + manual-review). |
| Parameters, sets, groups | ❌ Not migrated in v1 — flagged in the report. |

> **Key gaps**: calc coverage is a deterministic safe subset (not full); dashboard/worksheet rebuild is preview-level (Tier-1 *structure* only — chart type, exact field bindings, layout, slicers — with visual *formatting* such as colors/fonts/legends deferred to a later pass); parameters/sets/groups are **not rebuilt** as model objects (parameter-driven slicers are, however, surfaced on the rebuilt report). RLS is partially automated — wired `USERNAME()` filters become roles, while group/compound logic fails closed for deliberate review. The preserved `TableauFormula` annotations make every translated/stubbed measure auditable and repairable.

---

## Migration Gotchas — Quick Reference

Full guide in [migration-gotchas.md](resources/migration-gotchas.md).

| # | Flag ID | Issue | Blocks? | Resolution Summary |
|---|---|---|---|---|
| G1 | `TYPE_FROM_TABLEAU_METADATA` | Column typed from Tableau role/name instead of the physical schema → DirectLake bind fails | Yes | Type from landed Delta / `.tds` metadata; if absent, fall back. |
| G2 | `CALC_FALLBACK_STUB` | Calculated field outside the safe subset emitted as `= 0` | No | Expected — original formula preserved; repair manually or via gated LLM. |
| G3 | `JOIN_TREE_UNSUPPORTED` | Federated join/union tree treated as one logical table | Yes | Fall back to land-to-Delta + DirectLake; do not split into tables. |
| G4 | `CONNECTOR_NOT_EMITTED` | Teradata/BigQuery navigation not yet verified against a live navigator (Oracle/Snowflake/Databricks emit deploy-ready M) | Partial | Emit deploy-ready M where verified, else a flagged scaffold; never a guessed 2-arg call. |
| G5 | `NATIVE_QUERY_NO_FOLD` | Custom SQL native query won't fold in DirectQuery | Partial | Keep `[EnableFolding=true]`; if it still fails, switch that table to Import. |
| G6 | `CREDENTIALS_MANUAL` | Bind succeeds but refresh fails (no credentials) | Yes | User configures credentials on the connection; bind links IDs only. |
| G7 | `GATEWAY_REQUIRED` | DirectQuery to an on-premises source needs a data gateway | Yes | User sets up / selects a gateway for the connection. |

---

## Troubleshooting — "I need help"

When the user asks for help, says something isn't working, or describes a snag (a rejected PAT, a file that can't be found, an empty report, a deploy error) **and you are not mid-run in the mechanical span**, present the menu below **verbatim**, ask for a number, then open [troubleshooting.md](resources/troubleshooting.md) and work that branch. This is a **guided reference, not a run gate** — it issues no tool call by itself, reaches nothing external, and spends nothing. ("I need help" is honored only once this migration skill is already active; the frontmatter triggers are migration-scoped so an unrelated help request never hijacks the skill.)

```
What are you running into? Reply with a number and I'll walk you through it:

  1) The skill won't load or run          (install, /skills list empty, wrong Python, out of date)
  2) Tableau sign-in / credentials        (PAT not working, no Key Vault, no credentials at all)
  3) Can't pull from Tableau (online)     (server/site, a datasource or workbook not found)
  4) A local file or its data isn't found (tool can't find my .tds/.twb/.twbx, or a local dashboard's data)
  5) A step errored or the run stalled    (the happy path isn't completing; is WARN a failure?)
  6) Deploy to Fabric failed              (az login, workspace/capacity, refresh / credential wall)
  7) The output looks wrong               (.pbip "tiny/broken", calcs = 0, a visual missing, numbers off)
  8) Not sure / none of these             (describe it and I'll route you)
```

The headline branch is **§2 credentials**: a rejected PAT (name **and** secret both required; regenerate an expired token), no Key Vault (use a git-ignored `.env` with `--env-file --no-prompt`), or no online credentials at all (switch to **D1=B local files** and skip the pull entirely). Full detail for every branch is in [troubleshooting.md](resources/troubleshooting.md).

---

## Validation & Testing

See [validation-reconciliation.md](resources/validation-reconciliation.md). The migration is validated by:

1. **Structural** — model deploys and refreshes (DirectLake frames / Import loads / DirectQuery connects) without error.
2. **Translation self-tests** — `pytest` runs 900+ offline tests (translator subset + fallbacks + TMDL render + storage-mode policy + `.tds`/`.twb` parsing + workbook-datasource selection + landing-plan fallback + deploy payload builders).
3. **Value reconciliation (highest value)** — run each translated measure via `semantic-model-consumption` (`ExecuteQuery`) and compare to the Tableau VDS value pulled by the profiler. A measure is "verified" only when the numbers match.

---

## Security & Governance

See [security-governance.md](resources/security-governance.md). Key boundaries:

- **Credentials never leave the user.** Downloaded `.tds`/`.tdsx`/workbook artifacts are sensitive plaintext — do not commit them, embed them in the model/report, or include them in the migration report.
- **Binding links connection IDs only**; the user supplies credentials on the Fabric connection and sets up any on-prem gateway.
- **Never bind a source credential for the user — even via API.** A semantic model's TMDL has no password field; credentials live on a separate Fabric data connection the model binds to by ID. Setting them via REST still means transmitting the secret *and* requires the gateway's asymmetric (RSA-OAEP) credential flow — out of bounds. If a user pastes a secret in chat, do not write it anywhere and advise them to rotate it.
- **Least privilege** for the Tableau token (read/download scope) and the Fabric identity (`SemanticModel.ReadWrite.All` / `Item.ReadWrite.All`, model owner).

### After deploy: the credential-binding wall (expected)

A freshly deployed Import/DirectQuery model has **no credential bound**, so the first refresh fails with
`ModelRefreshFailed_CredentialsNotSpecified`. **This is success, not a bug** — the model is correct; the
human-owned bind is the only thing left. Hand off, then offer to re-trigger the refresh via API once bound:

1. Portal route — workspace → semantic model → **Settings → Data source credentials → Edit** (Basic auth + gateway if the source isn't publicly reachable).
2. **Licensing reality:** editing data-source credentials needs a **Pro / Fabric per-user** license — **F2 (or any capacity) alone is not enough**, and a trial may be expired. If the per-dataset Settings page is gated, try **Manage connections and gateways** (capacity-backed) to create a cloud connection and bind by ID, or have any Pro/Fabric-licensed colleague bind it once (it persists on the connection, not per-user).
3. Once bound by any route, re-run the refresh via the Power BI REST API (no portal needed for that step).

**Benign "needs refresh" triangles clear automatically.** A migrated model always carries two
self-contained Import calc tables — the auto `Date` table (`CALENDAR(...)`) and the `_Measures`
holder — alongside its (often DirectQuery) fact tables. A REST `createOrUpdate` deploy leaves those
Import tables *unprocessed*, so a composite model can open in the Fabric model view showing benign
limited-relationship / "column needs to be recalculated or refreshed" warning triangles until its
first refresh. `deploy_to_fabric.py` prevents this by running a **credential-free ProcessRecalc**
(`type: Calculate`) right after deploy: it processes only the calculated tables/columns, relationships
and hierarchies — **no `ProcessData`, so it needs no datasource credentials and never queries the
DirectQuery source** (verified even against an unreachable source) — mirroring how Power BI Desktop
recalculates a model when it is opened. This is **on by default**; pass `--no-recalc` to skip it. It
uses a Power BI token (`--use-az` or `POWERBI_TOKEN`) and is **best-effort and asynchronous** — it is
**started, not polled to completion** (a `202` is *accepted*, not *finished*), and if no token is available
the deploy still succeeds and simply logs that recalc was skipped.

**DirectQuery relationship cardinality (opt-in polish).** An authored Tableau object-graph join is
translated **many-to-many** by design — a wrong many-to-one on a non-unique target is rejected on
refresh and cancels the whole relationship batch (collateral-dropping the generated `Date` join). Once
the model is queryable (credentials bound + a first refresh done), `--upgrade-cardinality` reads the
deployed `relationships.tmdl` back, DAX-probes each many-to-many join's **target** column (`COUNTROWS`
vs `DISTINCTCOUNT` via `executeQueries`), and upgrades **only** the joins whose target is genuinely
unique to many-to-one — preserving each relationship's GUID and leaving any non-unique or unprobeable
join many-to-many. It is opt-in and best-effort (any doubt keeps the safe m:m), and it touches no
secret. `--finalize` runs the whole secret-free finish chain in one switch: bind (with `--gateway-id`)
→ recalc → refresh → upgrade-cardinality.

---

## Migration Report

See [migration-report.md](resources/migration-report.md). Every run produces an auditable report: per-datasource storage-mode decision + rationale, per-measure translation status (translated / stub + reason + preserved formula), **assisted-translation suggestions** (`report["assisted_suggestions"]` — labeled idiom matches the second compiler validates and lands automatically, never live before validation), inferred relationships, skipped tables, and the manual follow-ups (credentials, gateway, stub repair). This report is the trust artifact — it makes every gap explicit.

---

## Output: deploy to Fabric **or** write a local `.pbip`

The assemblers return `parts` (a TMDL `dict`). Three ways to land it — the agent should **not** improvise the layout (a prior pilot hand-rolled the `.pbip` and set the wrong `$schema`, which Power BI Desktop rejects):

- **Deploy to Fabric** — `fabric_definition_payload(parts)` → base64 parts for `scripts/deploy_to_fabric.py` (Fabric REST `createOrUpdate`).
- **Local semantic-model folder** — `write_model_folder(parts, "<Name>.SemanticModel")` writes a complete, valid **TMDL `.SemanticModel`** item (opens in Tabular Editor, git-reviewable, deployable). This alone is the model deliverable.
- **Openable Power BI project (`.pbip`)** — call the bundled helper; do **not** assemble the scaffold by hand:

```python
from assemble_model import write_local_pbip
write_local_pbip(parts, dest_dir, model_name="Superstore")   # → Superstore.pbip (double-click → Desktop)
```

It writes the proven layout with the **exact** schemas baked in (the part agents get wrong):

```
<Name>.pbip                  # $schema .../fabric/pbip/pbipProperties/1.0.0/schema.json ; artifacts→<Name>.Report
<Name>.SemanticModel/        # from write_model_folder(...) — the deliverable
<Name>.Report/               # thin one-page shell; definition.pbir datasetReference.byPath = ../<Name>.SemanticModel
```

> **⛔ A `.pbip` is a ~300-byte JSON *pointer*, NOT a ZIP — never repackage it.** The tiny `.pbip` is
> the **correct, complete, openable** output; the report and model live in the sibling `.Report/` and
> `.SemanticModel/` folders. Unlike its sibling formats (`.pbix`/`.twbx`/`.tdsx`, which *are* zips), a
> `.pbip` must stay plain-text JSON. **Do not** conclude a small `.pbip` is a "broken un-zipped stub"
> and zip it — that overwrites correct output and makes Power BI throw
> `Unable to translate bytes [XX] at index N` (its JSON parser choking on the ZIP's `PK` header). If
> unsure whether a produced bundle is healthy, **check, don't guess**:
> `py -3.11 scripts/deploy_to_fabric.py --verify-pbip <bundle-dir-or-.pbip>` (exit 0 = openable; exit 1
> = a real, named problem). A `WARN`/degraded run is a legitimate result to report — never hand-rebuild
> or re-zip artifacts to "fix" it. See [migration-gotchas.md](resources/migration-gotchas.md).

The `.pbir` **`datasetReference.byPath`** is the report→model link. The default `.Report` is a thin
shell — the dataset is fully functional on its own — but the estate orchestrator now passes
`report_parts=` (from `twb_to_pbir`) to supply a **real rebuilt report** per workbook (see the note
below), and `project_name=` to name the project after the source asset. See
[semantic-model-rebuild.md](resources/semantic-model-rebuild.md).

> **Deploying the report to Fabric rebinds `byPath` → `byConnection`.** `byPath` is for opening the
> project locally; the Fabric REST API does **not** resolve it on deploy. `scripts/deploy_to_fabric.py`
> (`--pbip` / `--report-dir`, or `deploy_pbip` / `rebind_report_byConnection`) deploys the model first,
> then rewrites `definition.pbir` to a `byConnection` `semanticmodelid=<deployed-model-id>` reference
> before creating the `reports` item — fail-closed (report skipped, never half-bound) if there is no
> rebindable `definition.pbir`. See [public-api.md](resources/public-api.md) §3a.

> **Estate / local runs emit `.pbip` by default.** The one-button estate orchestrator
> (`scripts/migrate_estate.py`) writes an openable `pbip/<Name>/<Name>.pbip` for **every** migrated
> datasource — alongside (never replacing) the canonical `semantic_models/<Name>.SemanticModel/` — so a
> user can double-click straight into Power BI Desktop to explore and test each datasource. Pass
> `pbip=False` (CLI `--no-pbip`) to emit only the `semantic_models/` folders.

> **Workbooks emit an openable, model-bound `.pbip` too.** For every workbook with a rebuildable
> embedded datasource, the estate also writes a self-contained `pbip/<Workbook>/<Workbook>.pbip` — the
> Tier-1 rebuilt report (`twb_to_pbir`) bound *by path* to a sibling model rebuilt from the workbook's
> **own embedded datasource** — so the dashboard opens directly in Power BI Desktop. The per-workbook
> `viz_fidelity` list reports each visual as `rebuilt` or `warned`; anything that can't be faithfully
> bound (a lakehouse-fallback datasource, secondary datasources a single PBIR report can't bind) is
> recorded in `pbip_warnings` rather than mis-bound. The `semantic_models/` folders remain the
> canonical deploy target; the workbook `pbip/` is a self-contained local-open copy (by design).

---

## Post-Migration: What's Next

> **⛔ Completion gate — read `report["pending_gates"]` before you say "done."** Every run now emits a
> first-class **`pending_gates`** list on `report.json` (and a loud **`⏳ PENDING REVIEW GATES`** banner
> at the top of `summary.md`) enumerating the user-gated offers the deterministic pass still owes — the
> **second compiler** for any stubbed calc (`summary.needs_review_total > 0`, step 3) and the **Tier-3
> dashboard audit** for any warned visual (`summary.visuals_warned > 0`, step 5). **While that list is
> non-empty, the migration is NOT complete: you must present and *offer* each gate first.** The user may
> decline any offer — that ships the deterministic result as-is, a complete and honest outcome — but the
> offer is owed. Do not narrate "✅ Migration Complete" while `pending_gates` is non-empty and unoffered.

1. **Deploy** with the bundled `scripts/deploy_to_fabric.py` (self-contained Fabric REST), or **deploy & manage** with `semantic-model-authoring` when available (best-practice analysis, refresh, edits).
2. **Query & explore** with `semantic-model-consumption` and `fabriciq` (natural-language analysis over the migrated model).
3. **Run the second compiler automatically on every stubbed calc — immediately after STEP 2 (no separate `GO` prompt).** _Guard first: this step applies **only** when `report["summary"]["needs_review_total"] > 0`. If it is `0`, nothing is stubbed — skip without re-reading the report._ Whenever the deterministic pass leaves any calc stubbed (`report["summary"]["needs_review_total"] > 0`, also in `repair-queue.json`, `summary.md`'s **Next step** section, and each `translation_handoff` / `model_translation_handoff`), **run the full second-compiler pass immediately and 100% offline — do NOT pause to ask the user for `GO`, and NEVER require Tableau VDS, Fabric, or a local Power BI DAX runtime:** work the Tier-1 loop per [second-compiler.md](resources/second-compiler.md): author the leanest *faithful* candidate DAX for root stubs (`blocked_by == []`) → `check_candidate_dax` (syntactic gate) + `reference_gate` → write `approved_dax.json` → **land automatically via `--author approved_dax.json` (or `--approved-dax approved_dax.json`)**, which also runs the offline veto-only CSV `reconciliation_oracle.py` when CSVs exist (`PASS` and `INCONCLUSIVE` both land; only proven `FAIL` is rejected). Anything with no faithful DAX form stays an honest inert stub (original `TableauFormula` preserved). Live Fabric `ExecuteQuery` vs Tableau VDS reconciliation is an optional post-deploy STEP 4 check — **never refuse to run or land the second compiler because VDS or a live DAX runtime isn't connected.** **You ARE the second compiler — there is no script that authors the DAX for you; you write it, the offline gates validate it, and `--author` / `--approved-dax` (estate CLI) or `approved_calc_dax=` (in-process) lands it.** See [second-compiler.md](resources/second-compiler.md) §"Run this now" and §"The estate-CLI loop, exactly" for the verbatim author→gate→`approved_dax.json`→re-run sequence and the exact JSON shape.
   > **Author ROOTS first, and read `blocked_by` before you read `fallback_reason`.** A calc that fell back only because a calc it *references* is unmigrated reports the **dependency's** error as its own — so its `fallback_reason` describes a different calc, and authoring against it means solving a problem that calc does not have. Each entry carries `blocked_by` (the referenced calcs that are themselves needs-review); work only the entries whose `blocked_by` is empty, then re-run — the native `measure_refs` cascade usually clears the dependents for free, so `needs_review_total` drops by **more** than the count you landed. Note also that `category_guidance` / `fields` / `formula` ship on `translation_handoff.requests` only, **not** on the concise `needs_review` list. See [second-compiler.md](resources/second-compiler.md) §"Two ways this manifest will mislead you".
4. **Open the rebuilt reports (preview)** — each workbook with a rebuildable embedded datasource already ships as an openable `pbip/<Workbook>/<Workbook>.pbip` (Tier-1 *structure* — chart type, exact field bindings, layout, slicers — bound to the model). Open it in Power BI Desktop to review the rebuilt pages; check the per-workbook `viz_fidelity` for any `warned` visuals and apply visual *formatting* (colors, fonts, legends) by hand for now — that styling layer is a later pass.
5. **Offer the dashboard audit (Tier 3) on every warned visual — an explicit, user-gated opt-in, the same procedure as the second compiler.** _Guard first: this step applies **only** when the deterministic viz rebuild flagged something — a workbook with a `viz_fidelity` entry whose `status == "warned"`, or a per-workbook remediation worklist with `summary.visuals_flagged > 0` (equivalently the audit bundle's `summary.needs_attention > 0`). If nothing is warned/flagged, there is nothing to adjudicate; move on._ When there are warned visuals, **present them and ask whether to run the LLM-assisted dashboard audit — do not proceed on your own.** Always *offer* when visuals are warned; *run* it **only** on an explicit `GO`. If the user declines, the deterministic rebuilt reports ship as-is (every faithfully-bound visual intact) — a complete, honest outcome. **Once the user replies `GO`, run the full pass and auto-keep every gate-validated improvement (no per-visual approval):** work the Tier-3 loop per [dashboard-audit.md](resources/dashboard-audit.md): build the per-visual audit bundle (`audit_tier.build_dashboard_audit`, or `twb_to_pbir --audit`) → adjudicate each warned visual (choose a chart type **only** from that visual's listed `alternatives`; never drop, add, or re-role a field) → **run every proposal through `land_dashboard_audit`, which monotonic-gates each visual and keeps the assisted rebuild only when it regresses nothing** (match-or-beat). **You ARE the dashboard-audit compiler — there is no script that redesigns the visual for you; you adjudicate, the monotonic gate validates.** (The first-class on-disk `--approved-viz` re-emit seam — the viz twin of `--approved-dax` — lands in a later version; today the gate-validated result is produced in-process and the deterministic PBIR is the shipped baseline.) The vision/image oracle (next step) is the evidence this adjudication draws on.
   > _Ask, then run only on `GO` (do not proceed unprompted):_ "P of Q visuals rebuilt faithfully; R warned: `<Visual A>` on `<Sheet>`, … — run the LLM-assisted dashboard audit to attempt these? Reply `GO` to run it, or skip to ship the deterministic rebuild as-is."
6. **(Optional) Run the image oracle to settle ambiguous chart types** — for a workbook with non-standard / "hacky" views (a dual-axis pie that renders as a donut, a running-total Gantt that reads as a waterfall, an INDEX()/RANK() bump, a donut with a KPI floating in its hole), an opt-in **agent-driven vision pass** can confirm or correct each visual's *chart type* against the original Tableau rendering — **without ever touching field bindings**. It consumes the additive per-visual `candidate_records` `twb_to_pbir` already emits, resolves an offline-first image (caller-provided file → embedded `.twb`/`.twbx` thumbnail → none), and re-binds a visual's type **only** to a type in its candidate list. Follow the numbered runbook in [image-oracle.md](resources/image-oracle.md). Sheet swaps and field bindings stay deterministic; the Tier-1 report stands on its own if you skip this.

## Related skills

- [`tableau-datasource-profiler`](../tableau-datasource-profiler/SKILL.md) — run FIRST to inventory
  fields and assess migration readiness (calculated-field count, unsupported custom SQL, RLS/user
  references) before rebuilding the datasource here.
- [`tableau-mcp-landing-zone`](../tableau-mcp-landing-zone/SKILL.md) — after migrating, stand up the
  official Tableau MCP server so business users can natural-language-query Tableau from Copilot /
  Copilot Studio.
