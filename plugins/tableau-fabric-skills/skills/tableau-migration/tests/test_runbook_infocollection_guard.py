"""Regression guard for the *info-collection* front matter of the runbook (SKILL.md).

The existing ``test_runbook_regression_guard`` pins the ASSISTED tiers (calc Tier-1 + dashboard
Tier-3) and the mechanical-span narration cap. It does NOT guard the very FIRST thing a run does:
the deterministic **information-collection** span — Gate Rules 1-6, the Phase 0A Decision Menu
(D1-D6), and the Phase 0C confirmation ledger. That span is what makes the opening of every run
*repeatable* instead of improvised; if its load-bearing anchors are silently eroded, the agent
starts varying how it collects source/scope/auth up front (asking differently, inferring defaults,
touching tools before the menu, or scavenging the filesystem for the input).

These tests lock those anchors so the beginning of the runbook cannot drift. They are doc-content
assertions only (no engine imports), tolerant to line-wrapping (whitespace collapsed, lowercased),
and pin *semantics* not exact prose, so legitimate edits stay free while the guarantees hold.
"""
import os
import re

_HERE = os.path.dirname(os.path.abspath(__file__))
_SKILL = os.path.normpath(os.path.join(_HERE, "..", "SKILL.md"))


def _read(path):
    with open(path, "r", encoding="utf-8-sig") as fh:
        return fh.read()


def _flat(path):
    """Lowercased, whitespace-collapsed body — matches regardless of wrapping/indent."""
    return re.sub(r"\s+", " ", _read(path).lower())


# --------------------------------------------------------------- (a) the six non-negotiable gates
def test_gate1_first_turn_is_one_plain_text_d1_to_d7_menu_no_tool_call():
    flat = _flat(_SKILL)
    # First turn prints ONE plain-text D1-D7 menu in chat — no tool/shell/file action and NO
    # interactive `ask_user` modal form popups.
    assert "first turn = one plain-text d1–d7 decision menu in chat" in flat
    assert "tool call, shell command, file read, or interactive `ask_user` modal form" in flat


def test_gate2_never_forces_na_answers_or_guesses_applicable_ones():
    flat = _flat(_SKILL)
    assert "never force n/a answers" in flat
    assert "stop and ask" in flat and "never guess" in flat
    # Local files (D1=B) must NEVER require D5 (Tableau Auth) or D6 (Key Vault / credential access).
    assert "never require or re-ask d5 or d6 for `d1 = b`" in flat
    # Local-only outputs (D3=C) skip D4 (Fabric workspace conflicts).
    assert "ignore/skip it for `d3 = c`" in flat


def test_gate3_answers_received_runs_immediately_without_extra_go_bounce():
    flat = _flat(_SKILL)
    # Once the user replies to D1-D7 (plus live creds when needed), run directly without an extra GO turn.
    assert "answers received = run immediately" in flat
    assert "proceed directly into local setup" in flat


def test_gate4_workbook_report_is_a_required_output():
    flat = _flat(_SKILL)
    assert "rebuilt report is a required output" in flat
    # The definition-of-done ledger fails loud when the report is missing.
    assert "definition-of-done" in flat or "definition_of_done" in flat


def test_gate5_no_deliberation_in_the_mechanical_span():
    flat = _flat(_SKILL)
    assert "no deliberation in the mechanical span" in flat
    # A checkpoint is a pass/fail glance; narration is capped to one line (mirrors the sibling guard).
    assert "one short status line per step" in flat
    assert "glance" in flat


def test_gate6_never_search_the_filesystem_for_the_input():
    flat = _flat(_SKILL)
    # (Emphasis markers ``*search*`` sit inside the phrase, so anchor on the unmarked spans.)
    assert "never" in flat and "the filesystem for a file" in flat
    assert "every path is pinned or handed to you" in flat
    # The attachment's surfaced absolute path IS the input; a disk-wide scan grabs a stale duplicate.
    assert "that attachment is the input" in flat
    assert "stale duplicate" in flat


# ---------------------------------------------------------------- (b) the Phase 0A Decision Menu
def test_phase0a_decision_menu_is_plain_text_and_never_uses_ask_user_forms():
    flat = _flat(_SKILL)
    assert "phase 0a" in flat and "decision menu" in flat
    assert "never use `ask_user` interactive forms" in flat
    # Phase 0B credentials form is explicitly skipped for local-only runs.
    assert "skip the credentials form and `migration.vars.local.ps1`" in flat


def test_decision_menu_has_all_seven_axes_with_explicit_skip_markers():
    flat = _flat(_SKILL)
    for axis in (
        "d1 — source",
        "d2 — scope",
        "d3 — outputs",
        "d4 — conflicts",
        "d5 — auth",
        "d6 — credential access",
        "d7 — reference images",
    ):
        assert axis in flat, f"Decision Menu is missing the {axis!r} axis"
    assert "skip if d3=c" in flat
    assert "skip if d1=b" in flat


def test_decision_menu_pins_the_load_bearing_defaults():
    flat = _flat(_SKILL)
    # PAT is the default/recommended auth; conflicts default to stop-and-ask (C); D6=A is Key Vault.
    assert "pat" in flat and "default, recommended" in flat
    assert "[default c]" in flat
    # Both local and live one-line reply examples are present.
    assert "d1=b, d2=all, d3=c, d7=s" in flat
    assert "d1=a, d2=all" in flat


# ----------------------------------------------------------------- (c) the Phase 0C run summary
def test_phase0c_run_summary_runs_immediately_and_omits_na_fields():
    flat = _flat(_SKILL)
    assert "phase 0c" in flat and "run summary" in flat
    assert "start step 1→3 immediately" in flat
    assert "(omit if d1=b)" in flat
    assert "(omit if d3=c)" in flat
