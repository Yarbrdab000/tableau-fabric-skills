"""Regression guard for the local-first front door of the runbook (SKILL.md).

The existing ``test_runbook_regression_guard`` pins the ASSISTED tiers (calc Tier-1 + dashboard
Tier-3) and the mechanical-span narration cap. This module pins the opening of every run —
Gate Rules 1-6 and the local-first two-turn intake flow:

  1. Turn 1 (no files attached yet): ONE plain-chat prompt asking the user to drop their Tableau
     workbook(s) / datasource(s) or paste file path(s) — NO tool calls, NO ``ask_user`` modal
     (which blocks drag-and-drop), NO D1-D7 menu, and NO upfront PAT/JWT/Key Vault/Fabric prompts.
  2. Turn 2 (once files arrive): confirm receipt (``Workbooks received (...). Run the migration?``)
     and run locally immediately upon confirmation.
  3. Post-build follow-ups: offer Fabric upload (``resources/live-tableau-and-fabric.md``) only
     after STEP 2 produces the local ``.pbip``.

Doc-content assertions only (no engine imports), tolerant to line-wrapping.
"""
import os
import re

_HERE = os.path.dirname(os.path.abspath(__file__))
_SKILL = os.path.normpath(os.path.join(_HERE, "..", "SKILL.md"))
_LIVE_DOC = os.path.normpath(os.path.join(_HERE, "..", "resources", "live-tableau-and-fabric.md"))


def _read(path):
    with open(path, "r", encoding="utf-8-sig") as fh:
        return fh.read()


def _flat(path):
    """Lowercased, whitespace-collapsed body — matches regardless of wrapping/indent."""
    return re.sub(r"\s+", " ", _read(path).lower())


def _run_contract_flat():
    text = _read(_SKILL)
    end = text.find("<!-- ===== Run contract ends")
    assert end != -1, "SKILL.md is missing the Run contract end marker"
    return re.sub(r"\s+", " ", text[:end].lower())


# --------------------------------------------------------------- (a) the six non-negotiable gates
def test_gate1_turn1_asks_for_files_in_plain_chat_without_ask_user_or_d1_d7_menu():
    rc = _run_contract_flat()
    assert "ready — drop your tableau workbook(s) or datasource(s)" in rc
    assert "never call `ask_user`" in rc
    assert "cannot accept file attachments" in rc
    assert "blocks drag-and-drop file uploads" in rc
    assert "call `task_complete`" in rc
    # Front door must stay purely local-first: no D1-D7 menu or upfront PAT/Key Vault prompts.
    assert "phase 0a" not in rc
    assert "d1 — source" not in rc
    assert "d5 — auth" not in rc
    assert "d6 — credential access" not in rc


def test_gate2_turn2_confirms_receipt_and_asks_to_run_without_auth_or_fabric_prompts():
    rc = _run_contract_flat()
    assert "workbooks received (<filename(s)>). run the migration?" in rc
    assert "do **not** ask for tableau auth, key vault, fabric workspace" in rc


def test_gate3_builds_locally_first_and_offers_fabric_upload_only_as_followup():
    rc = _run_contract_flat()
    assert "once confirmed = build locally + auto-run the second compiler immediately" in rc
    assert "do you want to upload this to microsoft fabric?" in rc
    assert "resources/live-tableau-and-fabric.md" in rc


def test_gate4_workbook_report_is_a_required_output():
    flat = _flat(_SKILL)
    assert "rebuilt report is a required output" in flat
    assert "definition-of-done" in flat or "definition_of_done" in flat


def test_gate5_no_deliberation_in_the_mechanical_span():
    flat = _flat(_SKILL)
    assert "no deliberation in the mechanical span" in flat
    assert "one short status line per step" in flat
    assert "glance" in flat


def test_gate6_never_search_the_filesystem_for_the_input():
    flat = _flat(_SKILL)
    assert "never" in flat and "the filesystem for a file" in flat
    assert "every path is pinned or handed to you" in flat
    assert "that attachment is the input" in flat
    assert "stale duplicate" in flat


# --------------------------------------------------- (b) opt-in live pull & Fabric deploy runbook
def test_live_tableau_and_fabric_opt_in_runbook_exists_and_preserves_capabilities():
    assert os.path.isfile(_LIVE_DOC), "resources/live-tableau-and-fabric.md must exist"
    flat = _flat(_LIVE_DOC)
    assert "deploy_to_fabric.py" in flat
    assert "fetch_tds.py" in flat
    assert "estate_survey.py" in flat
    assert "reference_images.py" in flat
    assert "pat (default, recommended)" in flat
    assert "never ask for pat tokens" in flat


def test_turn1_never_asks_for_pat_jwt_key_vault_or_fabric_up_front():
    rc = _run_contract_flat()
    assert "do **not** print a d1–d7 menu" in rc
    assert "pat tokens, connected app jwt, key vault" in rc
    assert "no pat tokens, no key vault, no `migration.vars.local.ps1`" in rc


def test_step1_mints_fresh_run_dir_and_never_unzips_packaged_files():
    rc = _run_contract_flat()
    assert 'new_run.py" --root c:\\tfmig' in rc
    assert "never unzip" in rc
    assert "fresh, empty `.\\in`" in rc


def test_step15_hard_gate_requires_scan_before_build():
    rc = _run_contract_flat()
    assert "migrate_estate.py\" -i .\\in -o .\\out --scan" in rc
    assert "missing_published_datasources: []" in rc
    assert "hard gate — do not run step 2 until the scan exits `0`" in rc


def test_live_tableau_opt_in_runbook_preserves_secret_hygiene_and_rebind_contract():
    flat = _flat(_LIVE_DOC)
    assert "never accept a secret pasted into chat" in flat
    assert "--include-extract" in flat
    assert "bypath -> byconnection" in flat
    assert "do you want to upload this semantic model / report to a microsoft fabric workspace?" in flat


def test_second_compiler_runs_automatically_after_step2_without_asking_go():
    rc = _run_contract_flat()
    assert "offer only after step 2 succeeds" not in rc
    assert "stop and ask only if `definition_of_done.status == \"failed\"`" not in rc
    assert "step 2.5 — second compiler (automatic whenever" in rc
    assert "never pause to ask whether to run the second compiler" in rc
    assert "do not halt before step 2.5" in rc
    # Verify resources/second-compiler.md and scripts/migrate_estate.py agree (no conflicting GO ask).
    sc_doc = _flat(os.path.normpath(os.path.join(_HERE, "..", "resources", "second-compiler.md")))
    assert "runs automatically immediately after step 2" in sc_doc
    assert "do not pause to ask the user for a separate `go`" in sc_doc
    me_src = _flat(os.path.normpath(os.path.join(_HERE, "..", "scripts", "migrate_estate.py")))
    assert "run the second-compiler pass automatically (no separate go prompt)" in me_src
    assert "offer the second-compiler pass" not in me_src




