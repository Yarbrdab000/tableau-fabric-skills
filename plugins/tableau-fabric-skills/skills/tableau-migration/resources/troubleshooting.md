# Troubleshooting — "I need help"

A **guided menu** to run when the user is stuck: they said *"I need help"* / *"it's not working"* /
*"troubleshoot this"*, or they described a snag. This is the **user-facing** recovery guide — the
practical "the tool can't do X, now what" flow. (The deep, agent-facing failure catalog is
[migration-gotchas.md](migration-gotchas.md); this guide *routes into* it.)

> **How to use it.** Present the **top-level menu below verbatim** and ask the user to reply with a
> number. Then jump to that section, work the symptom table top-to-bottom (**Do this now**), and only
> open the linked deep resource if the quick fix doesn't clear it. Ask one clarifying question at a
> time; never guess a credential, a path, or a fix. If nothing fits, use **§8 Not sure**.

```
What are you running into? Reply with a number and I'll walk you through it:

  1) The skill won't load or run          (install, /skills list empty, wrong Python, out of date)
  2) Tableau sign-in / credentials        (PAT not working, no Key Vault, no credentials at all)
  3) Can't pull from Tableau (online)     (server/site, a datasource or workbook not found on Server/Cloud)
  4) A local file or its data isn't found (tool can't find my .tds/.twb/.twbx, or a local dashboard's
                                           data/extract/flat-file is missing)
  5) A step errored or the run stalled    (the happy path isn't completing; is WARN a failure?)
  6) Deploy to Fabric failed              (az login, workspace/capacity, refresh / credential wall)
  7) The output looks wrong               (.pbip won't OPEN at all, the RUN says not openable,
                                           .pbip "tiny/broken", calcs = 0, a visual missing,
                                           a table with no data, numbers off)
  8) Not sure / none of these             (describe it and I'll route you)
```

---

## 1) The skill won't load or run

| Symptom | Likely cause | Do this now |
|---|---|---|
| `/skills list` is empty, or the skill never triggers | The skill folder was **copied** into a skills dir — current clients don't auto-scan that | Register the **plugin** instead, then start a **new** session: `/plugin marketplace add Yarbrdab000/tableau-fabric-skills` then `/plugin install tableau-fabric-skills@tableau-collection`. Verify with `/plugin list` (expect `tableau-fabric-skills`) and `/skills list`. See `INSTALL.md` at the repo root. |
| `/plugin list` doesn't show `tableau-fabric-skills` after install | The install ran in the **current** session; plugins load at session start | Start a brand-new session and re-check `/plugin list`. |
| A bundled script errors with a syntax / "pytest not found" / f-string error | Wrong Python — a bare `py` resolves to 3.14 here and lacks pytest | Run every script and the tests with **`py -3.11`** (e.g. `py -3.11 scripts\fetch_tds.py …`). |
| A resource or script parses with garbled first characters | UTF-8 **BOM** on the file | Read it as `utf-8-sig` — Tableau (and some of these files) write a BOM. |
| "This worked in a different version" / seems out of date | The installed copy is behind `main` | Follow [self-update.md](self-update.md) — it compares the installed `VERSION` to the remote and only reinstalls when `main` is newer. |

---

## 2) Tableau sign-in / credentials  ·  *headline*

**First branch the user:** *is the PAT being rejected, or can you not supply credentials at all?*

### 2a — The PAT isn't working / sign-in is rejected
| Symptom | Likely cause | Do this now |
|---|---|---|
| Sign-in fails / "invalid credentials" with a PAT | Only the token **name** or only the **secret** was supplied — sign-in needs **both** | Provide **both** `TABLEAU_PAT_NAME` (the token's name — *not* a secret) **and** `TABLEAU_PAT_VALUE` (the secret). An empty secret is rejected on purpose (no anonymous sign-in). |
| Sign-in fails and the PAT is definitely correct | Tableau PATs **expire** — after a period of inactivity, or at the tenant lifetime limit — and are one-secret-per-name | **Regenerate** the PAT in Tableau (*My Account Settings → Personal Access Tokens*), then update the secret you pass in. |
| "site not found" / signs in but sees nothing | Wrong `--site` (it's the site's **content-URL** name, not its display name; Tableau Server's default site is blank) or wrong `--server` host | Confirm the exact `--server` host and `--site` content-URL from the browser address bar. |
| You deliberately want Connected-App JWT and it fails | JWT (D5=B) needs the Connected App **client id + secret**, on purpose | Only use JWT if you chose **D5=B**; otherwise stay on **PAT (D5=A)**. Never silently switch auth modes. |

Deeper: [security-governance.md](security-governance.md) (**Tokens**).

### 2b — You don't have Azure Key Vault
Key Vault is only the **default** way to fetch the secret — it is **not required**.

| Situation | Do this now |
|---|---|
| No Key Vault, run is agent-driven | Use **D6=B** (a non-interactive local secret). Put `TABLEAU_PAT_NAME` + `TABLEAU_PAT_VALUE` in a **git-ignored `.env`** (see `.env.example`), then pass `--env-file .env --no-prompt`. The file survives across the agent's fresh per-command processes; a `$env:` variable would not. |
| You prefer the OS secret store | Store it once, then pass `--keyring-service <name>` (needs `pip install keyring`). |

Deeper: [security-governance.md](security-governance.md) (**Local credentials without Azure Key Vault**).

### 2c — You can't get online credentials **at all**
There's an escape hatch: **you don't need Tableau credentials to migrate.**

| Situation | Do this now |
|---|---|
| No PAT, no Connected App, no access to the Tableau REST API | Switch **D1 → B (Local files)**. Export the `.tds` / `.tdsx` / `.twb` / `.twbx` from Tableau yourself (Server/Desktop → *Download*), drop them in `.\in`, and migrate those. The **live pull and every Tableau credential are skipped entirely** — the whole flow runs offline from the files. |

Deeper: the **D1** option in the Decision Menu (`SKILL.md`).

### 2d — The tool tried to prompt me / it hung / I couldn't paste
| Symptom | Likely cause | Do this now |
|---|---|---|
| A secret prompt appeared in a process you can't see, or blocked paste | An **agent-driven** run has no shared interactive TTY, so the hidden `getpass` prompt (**D6=C**) is unanswerable | Never use **D6=C** when an agent drives the run. Resolve the secret from a file/keyring (**2b**) and add `--no-prompt` so it can never fall back to a prompt. |

Deeper: [security-governance.md](security-governance.md) (**⚠️ Agent-driven / non-interactive runs**).

---

## 3) Can't pull from Tableau Server/Cloud (online)

| Symptom | Likely cause | Do this now |
|---|---|---|
| "datasource/workbook not found" on a live pull | Name mismatch, or it's on a different site/project | Use the **exact** published name; confirm `--server`/`--site`. Sign-in first (see **§2**) — a "not found" often masks an auth/site problem. |
| A pulled **workbook** rebuilds to an **empty** report | The workbook connects to a **published** datasource; only a `sqlproxy` stub travels with it | The STEP 1.5 scan names that datasource **before** building — fetch it by name **into scope** and re-scan so it migrates first, then the report binds to it. |
| Not sure whether it's embedded or published | — | Read `scan.json` → `workbooks[].published_dependencies`. The scan checks every published dependency, including secondary ones in an otherwise embedded workbook. A renamed export can still match by its Tableau caption or internal name. |
| The scan says a published datasource is ambiguous | More than one staged export matches its name | Check the candidate paths in `scan.json` and keep only the export from the intended Tableau project in the input folder. Re-scan; the build does not choose a winner. |
| An estate size/complexity estimate says the big workbooks are trivial (0 calcs) | It was sized from the Metadata API's `embeddedDatasources`. A **published**-backed workbook keeps its calcs in the *datasource* — only a `sqlproxy` stub travels with it, so the hardest workbooks score as the easiest | Run **`estate_survey.py`** (STEP 0.5) before sizing. It resolves the `sqlproxy` edges from REST, flags every `complexity_understated` workbook, and emits a `fetch_order` that puts each datasource ahead of the workbooks needing it. |
| An estate dependency graph shows **no** dependencies at all | Dependencies were joined on the connection's `datasource.id`. That id is **not** the published datasource's site LUID, so the join matches nothing — and "nothing" reads as "no dependencies" rather than as an error | Join **by name** (`estate_survey.py` does). Because names can repeat across projects, a duplicate is reported `ambiguous` and never guessed — pick the project yourself. |
| Reference images (D7 / STEP 1.6) didn't appear, or a route failed | By design this **never** blocks a build — it always exits `0` and records the gap | Read `.\out\reference_images\manifest.json`: `summary.acquired` vs `summary.declared`, plus `missing` and `warnings`. The migration itself is unaffected. Re-run with a different `--mode`, or accept the gap. **Never gate STEP 2 on it.** |
| `--mode capture` won't run / can't find Tableau | The route needs Tableau Desktop on **this** machine, Windows PowerShell 5.1 with `-STA`, and the vendored `scripts/capture/` | Run `reference_images.py --mode capture --preflight --workbook <file>` — it names the blocker and changes nothing. If Tableau isn't installed, use `--mode export` with a Print-to-PDF or PowerPoint export instead. |
| An image is paired with the wrong dashboard | A PDF page is matched to a dashboard by **text content**; a dashboard that hides its chart titles offers little text to match on | Check `confidence` in the manifest — `named` (a PowerPoint's own per-slide sheet name) needs no inference at all, so **prefer a PowerPoint export** when the pairing matters. `content-weak` / `tab-order` are flagged `[VERIFY]` in the printed summary: confirm those by eye. |
| Reference images don't line up with the report pages | Something is pairing by **filename** | Pair on `manifest["images"][n]["dashboard"]` (the exact Tableau name) against the page's `displayName`. This script, the REST path and the PBIR emitter all sanitize names differently, and none can be derived from another. |

Deeper: [connection-binding.md](connection-binding.md); the STEP 1.5 scan in `SKILL.md`.

The scan exits nonzero and writes `status: "blocked"` with actionable `issues` for empty input,
unreadable exports, or missing or ambiguous published dependencies. `status: "ready"` means intake
passed, not that the eventual model will build, open, or refresh.

---

## 4) A local file or its data isn't found

> When you **attach** a file, the harness writes it to disk and gives you its **absolute path in the
> message** — *that attachment IS the input*. Copy that exact path into `.\in` and move on. **Never**
> re-type a path the user already gave, and **never** run a recursive/disk-wide "search files" scan to
> "find" it — a broad scan grabs a **stale duplicate** from another folder (OneDrive, an old run).

| Symptom | Likely cause | Do this now |
|---|---|---|
| "Can't find my `.tds` / `.twb` / `.twbx`" | The pinned input path is wrong, or the file was never placed in scope | Use the **absolute path from the attachment message**, or place the file under `.\in` and name it in **D2** scope. Confirm the exact filename (spaces, extension) — don't scan the disk for it. |
| `.tdsx` / `.twbx` "won't open" or "can't find data" | It's a **ZIP**, not XML — the datasource **and any extract** live *inside* it | Nothing to fix: the parser unzips it (the `.tds` is at the root or under `Data/`). If you hand-extract, unzip first. |
| A local **dashboard rebuilds empty / "no data"** | A bare `.twb` connected to a **published** datasource carries only a `sqlproxy` stub — the data isn't local | Use the **`.twbx`** (it packages the extract), or bring the datasource into scope (**§3**). A live-connection `.tds` has **no local data by design**. |
| A **flat-file** (Excel/CSV) model has no data / no path | The `.tds` doesn't carry the workbook-relative file path | Supply the file path on the **M partition** so the model can find the source. |
| A `.hyper` extract "can't be found" | The extract must be **in scope** — inside the `.twbx`/`.tdsx` or provided alongside | Migrate the packaged `.twbx`/`.tdsx` (which contains the `.hyper`), or provide the extract. |

Deeper: [migration-gotchas.md](migration-gotchas.md) (**Parsing the `.tds`**, **Storage mode → flat file**); the "never search the filesystem / attachment path" gate in `SKILL.md`.

---

## 5) A step errored or the run stalled

| Symptom | Likely cause | Do this now |
|---|---|---|
| A STEP checkpoint failed | This is a **gated runbook** — a failed checkpoint is a **STOP-and-ask**, not a self-fix | Read `.\out\summary.md`, report what failed, and ask the user. Do **not** self-diagnose, re-fetch, or re-run to "fix" it. |
| The run finished **WARN** / "degraded" | **WARN is the normal, healthy finish** — some calcs need review or a visual was approximated | Read the **"Next step"** sections in `summary.md` and report the gaps. A shortfall is a STOP-and-ask, **never** a hand-rebuild or re-run. |
| `.tds` won't parse | UTF-8 BOM, or a `.tdsx`/`.twbx` (a zip) was passed as XML | Open with `encoding="utf-8-sig"`; unzip a `.tdsx`/`.twbx` first (see **§4**). |
| `storage mode = None`, or a connector emits a "scaffold" | Expected for a join/union tree, >1 named connection, an unmapped connector, or no column metadata | Route to land-to-Delta + DirectLake; review the scaffolded M before refresh. The mode is right; the navigation needs a glance. |

Deeper: [migration-gotchas.md](migration-gotchas.md) (**Parsing**, **Storage mode**, **Deploy & validate**).

---

## 6) Deploy to Fabric failed

| Symptom | Likely cause | Do this now |
|---|---|---|
| Deploy can't get a token / "az" errors | No Fabric token in the environment | Sign in with `az login`, then let `scripts/deploy_to_fabric.py --use-az` acquire the token (or pass `--token` / `FABRIC_TOKEN`). |
| "unauthorized" / workspace or capacity error | The identity isn't scoped to the **target workspace**, or the capacity is paused | Use a Fabric identity scoped to that workspace only (no tenant-admin needed); confirm the capacity is running. |
| A model of the same name already exists | Conflict policy | Honor **D4** — overwrite / skip / stop-and-ask (default **stop**). Don't hand-roll `createItem`; delegate deploy to the bundled script / `semantic-model-authoring`. |
| Deployed, but tables show **warning triangles** or refresh fails on credentials | The **credential-binding wall** — the model deploys with IDs only; the connection still needs credentials | Have the user **configure credentials** on the Fabric connection; never enter database credentials for them. A benign "needs refresh" triangle clears after a credential-free **recalc** (see the credential-wall section in `SKILL.md`). |
| DirectQuery to an on-prem source fails | No **on-premises data gateway** | The user selects/sets up a gateway; the skill flags it in `manual_followups` but can't provision one. |

Deeper: [migration-gotchas.md](migration-gotchas.md) (**Deploy & validate**); the credential-wall section in `SKILL.md`.

---

## 7) The output looks wrong

| Symptom | Likely cause | Do this now |
|---|---|---|
| Power BI Desktop: **`Method not found: 'Void Newtonsoft.Json.JsonSerializerSettings..ctor'`** on opening *any* `.pbip` — **including a brand-new blank one** | **Not our output.** An old `Newtonsoft.Json` is registered in the machine's **GAC** and Desktop binds to it. Nothing about the migration is involved | **The run already checks for this**: `report.json` → `environment.findings`, plus a loud `summary.md` banner. Check on demand with `py -3.11 scripts/environment_preflight.py`. Confirm independently by opening a **blank** `.pbip` — if that fails too, it is the machine. **Remedy, in an elevated PowerShell — no Windows SDK required:**<br>`Add-Type -AssemblyName System.EnterpriseServices`<br>`(New-Object System.EnterpriseServices.Internal.Publish).GacInstall('C:\Windows\Microsoft.NET\assembly\GAC_MSIL\Newtonsoft.Json\13.0.3__30ad4fe6b2a6aeed\Newtonsoft.Json.dll')`<br>then re-run the check. **Offer to run it; never run it unasked** — the GAC is machine-wide and this needs elevation, so it is the user's call. (`gacutil.exe -i <dll>` does the same thing but ships with the **Windows SDK**, which most analyst machines do not have — prefer the PowerShell form.) Background: [Fabric community thread](https://community.fabric.microsoft.com/t5/Desktop/Method-not-found-Void-Newtonsoft-Json-JsonSerializerSettings/m-p/5139648). **Reported by 2 of 3 users in one customer trial.** |
| The `.pbip` is "only ~300 bytes / a tiny JSON stub" | That is **exactly** what a correct `.pbip` is — a JSON **pointer** to its sibling folders | **Nothing is wrong. Do NOT zip, repackage, or "fix" it.** Double-click it in Power BI Desktop. Verify with `py -3.11 scripts/deploy_to_fabric.py --verify-pbip <bundle-or-.pbip>`. |
| I re-ran the migration and **hundreds of files differ** — is the engine non-deterministic? | Almost certainly not. A few terms differ between any two runs and carry no information: the **build root** embedded in each model's M `Source = Excel.Workbook(File.Contents("<root>\data\..."))` (so building to two directories changes every model file), `lineageTag` identity GUIDs, and timestamps | **Do not hand-roll the comparison** — five independent probes got this wrong in one day, variously reporting 85, 82 and "1 unexplained" phantom differences, including one that missed only the **JSON-escaped** spelling of the root. Run `py -3.11 scripts/build_diff.py <tree-a> <tree-b>`. It classifies each term and reports them **separately** — so `0 GUID differences` stays distinguishable from `GUIDs were masked` — and lists only what genuinely changed. Exit `1` means substantive differences, `2` means a bad path (never a clean run). Add `--strict` to treat identity-GUID churn as a failure too. |
| I compared against an **archived/copied baseline** and hundreds of **model** files differ | A build names the root it was **built at** inside every model's M `Source =` line. Copying or moving the tree does not rewrite that, so the embedded root no longer matches where the tree now lives | **Nothing is wrong with the build.** `build_diff.py` infers the build root from the artifacts themselves, so a relocated tree compares correctly with no extra flags — a byte-identical copy that previously read as **82 substantive differences** now reports **0**. If a tree's model layer was stripped, so there is nothing left to infer from, pass `--root-a` / `--root-b` with the path it was *built* at. The report prints the build roots it used for each tree, and warns when one tree's root matched nothing while the other's matched. |
| `powerbi-report-author validate` reports **`PBIR_SLICER_HEIGHT_BELOW_FLOOR`** on our output — *"Dropdown slicer height 57px < 76px minimum (header 28 + selector 32 + padding 8/8)"* | **A known false positive, and the only first-party rule this engine knowingly fails.** That rule computes the chrome of Power BI's **default (~12pt)** face. This emitter stamps the **authored** point size as `textSize` on the slicer's `header` and `items` wells (measured: **94 of 94** corpus slicers carry both, mostly `9D`), and the rule cannot see it — so it costs a card sized for a face we do not emit | **Do not "fix" it, and do not re-argue it from the validator.** The floor *was* 76.0, which is exactly that arithmetic; it was calibrated before the point-size stamp existed and then overrode the authored size on every dashboard — a 57px Tableau card silently grown to 76px, a third taller than the author drew it. Reverting this line has already shipped once (#180) and regressed **every** dropdown card in the corpus by 19px. The render is the authority over the rule: if the trade is ever revisited, **re-render** and judge it there. Expect roughly **11 of 68** corpus reports to carry this code; a report whose only errors are this one is a clean report. Rationale lives at `SLICER_DROPDOWN_MIN_H` in `scripts/twb_to_pbir.py`. |
| Power BI: `Unable to translate bytes [XX] at index N` on open | The `.pbip` was overwritten with a **ZIP** (a `PK..` header fed to a JSON parser) | Someone zipped the pointer. **Restore it** (re-run the migration). Every *sibling* format (`.pbix`/`.twbx`/`.tdsx`) is a zip — the `.pbip` is **not**. |
| A table's query is `= #table(type table [], {})` and it has no data | The relation emitted a **scaffold partition** — the connector had no offline translation. Common for a **published/shared Tableau datasource** (`sqlproxy`), which carries no query of its own | Expected and disclosed, not silent: the run reports it under `needs_review` / `stubbed_partitions`. Complete the partition by hand, or supply the underlying source. See §4 and [connection-binding.md](connection-binding.md). |
| An ODBC table won't load until the connection string is edited | The connection came across with **Tableau's own driver string**; the Power BI side needs a DSN it can resolve | Replace the first `Odbc.Query` parameter with your own DSN (e.g. `DSN=QueryFabric`). The **SQL text is carried over intact** — only the connection changes. |
| A calculated field shows **`= 0`** | A calc outside the safe subset was emitted as an inert stub (its original formula is preserved) | Offer the **second-compiler** pass to author the DAX ([second-compiler.md](second-compiler.md)); don't hand back silent `= 0` stubs. |
| A visual is missing / a placeholder | A disclosed `warned` rebuild (unsupported visual or no usable bindings) | It's reported, not lost — read the worksheet's `viz_fidelity` / warnings row; offer the assisted dashboard-audit tier. |
| A number doesn't match Tableau | Different **filter context** on the two sides, or cross-engine rounding | Match the filter context first; compare with a **relative epsilon**, not exact equality. A genuine gap is a real mismatch to investigate. |
| Edited a `.tmdl`/`.m` file but Desktop still runs the old query | Desktop compiles the `.pbip` **once at open** and doesn't watch files | **Close and reopen** the `.pbip` to force a fresh read from disk. |
| **The run itself says the model is not openable** — `definition_of_done` is `failed`, or `report.json` → `openability_selfcheck.ok` is `false` | The engine's own **pre-emission gate** found a TMDL-level defect that would make Power BI Desktop refuse the model or open it broken. This is **our output**, not the machine (contrast the Newtonsoft row above) | **Read `report.json` → `openability_selfcheck.issues[]` first — it already names the cause.** Each issue carries `check`, `part` and a `detail` that states the mechanism *and* the exact Desktop error, e.g. *"compatibilityLevel 1550 is below the 1606 Power BI Desktop writes … the next COLD open will fail with 'Tabular databases do not support CompatibilityLevel downgrade'"*. Do **not** hand-edit the TMDL to silence it. The usual root cause is **stubbed calcs whose dangling references break the model** → run the **second compiler** (below). |
| Stubbed calcs left the model non-openable (`needs_review_total > 0` **and** `openability_selfcheck.ok == false`) | A stub is a valid outcome, but a *referenced* stub can leave a dangling DAX reference that the model will not load with | **Offer the assisted pass and run it on the user's `GO`** — this is the documented remedy and it is not optional to *mention*: see [second-compiler.md](second-compiler.md) §*When to start*. Author the DAX into `approved_dax.json`, then re-run with `--approved-dax approved_dax.json`. A real run went 70.9% → 96.4% coverage and `FAILED` → openable this way. Shipping stubs **without telling the user the pass exists** is a process failure. |

Deeper: [migration-gotchas.md](migration-gotchas.md) (**the `.pbip` is a pointer**, **Editing the output**), [second-compiler.md](second-compiler.md), [validation-reconciliation.md](validation-reconciliation.md).

---

## 8) Not sure / none of these

Ask 1–2 clarifying questions to place the problem, then route to the section above. If it's a **finished
run**, the fastest ground truth is the run's own report: read `.\out\summary.md` (human) and
`.\out\report.json` (machine) — they name every gap, stub, warning, and "Next step" already. If it's a
genuine failure, **STOP and ask the user** with what `summary.md` shows; never self-diagnose past a failed
checkpoint or re-run to "fix" a disclosed shortfall.
