"""#173: a per-visual status must say WHAT WAS CHECKED, not just that our code ran.

``status: "rebuilt"`` asserts only that the visual emitter completed without raising and without
attaching a warning. It is a claim about the ENGINE, not about the emitted artifact -- so a visual
can be reported ``rebuilt`` and still fail to render. Reported from the field as a scatter marked
``rebuilt`` while Desktop showed a live ``DataViewMappingError_ScatterGroupingValues``.

That is the same distinction recorded in migration-gotchas.md as *"read every confirmation at the
artifact, never at the mechanism"* -- and it is worse here than in the other instances, because this
one is PUBLISHED as a per-visual verdict that downstream consumers reasonably read as "this visual is
fine".

The honest answer was already computed and discarded: ``lint_pbir_parts`` runs on the SHIPPED report
bytes a few lines below where ``viz_fidelity`` is built. ``rebuilt`` could not see it purely because
of ORDERING.

Additive by design, in the same spirit as ``tier``: ``status`` is not narrowed and no existing key
changes. Narrowing ``rebuilt`` would be more honest still, but it is a breaking change to a field
other teams consume, so it is theirs to opt into rather than ours to impose.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from migrate_estate import _annotate_fidelity_evidence  # noqa: E402


def _rows():
    return [{"worksheet": "Scatter by Hour", "status": "rebuilt", "tier": "rebuilt"},
            {"worksheet": "Regular Sum", "status": "rebuilt", "tier": "rebuilt"}]


RECORDS = [{"worksheet": "Scatter by Hour", "page": "page-ws-Scatter",
            "visual": "v-ScatterbyHour1a2b"},
           {"worksheet": "Regular Sum", "page": "page-ws-Regular",
            "visual": "v-RegularSum9f8e"}]
PARTS = {f"definition/pages/{r['page']}/visuals/{r['visual']}/visual.json": "{}"
         for r in RECORDS}

PROBLEM = ("definition/pages/page-ws-Scatter/visuals/v-ScatterbyHour1a2b/visual.json: "
           "SelectRef names 'foo' which no projection declares")


def test_a_linted_clean_visual_says_so():
    rows = _annotate_fidelity_evidence(_rows(), [], RECORDS, PARTS)
    assert [r["evidence"] for r in rows] == ["emitted+linted", "emitted+linted"]


def test_a_visual_a_lint_finding_NAMES_is_flagged_even_though_status_stays_rebuilt():
    """The false-green case, which is the whole point of the issue.

    ``status`` deliberately still reads ``rebuilt`` -- narrowing it is a breaking change -- so the
    disclosure has to live in the new field, and the pair must be readable together.
    """
    rows = _annotate_fidelity_evidence(_rows(), [PROBLEM], RECORDS, PARTS)
    scatter = next(r for r in rows if r["worksheet"] == "Scatter by Hour")
    clean = next(r for r in rows if r["worksheet"] == "Regular Sum")
    assert scatter["status"] == "rebuilt"          # unchanged: additive, nothing breaks
    assert scatter["evidence"] == "lint_failed"    # ...but no longer a silent green
    assert scatter["lint_problems"] == [PROBLEM]
    assert clean["evidence"] == "emitted+linted"   # the sibling is unaffected
    assert "lint_problems" not in clean


def test_when_the_lint_did_not_run_nothing_claims_it_did():
    """THE LOAD-BEARING REFUSAL.

    Claiming ``emitted+linted`` because no problems were found -- when the reason no problems were
    found is that nothing looked -- would recreate the exact defect this fixes, one level up. An
    absent check and a passed check must never produce the same output.
    """
    rows = _annotate_fidelity_evidence(_rows(), None, RECORDS, PARTS)
    assert [r["evidence"] for r in rows] == ["emitted", "emitted"]


def test_an_unattributable_lint_problem_does_not_flag_an_innocent_worksheet():
    """A finding naming a visual we cannot map back to a worksheet must not be smeared across all of
    them: a wrong attribution is worse than none, because it sends someone to the wrong sheet."""
    # Re-use a real visual name on a different page and name a second one in the message.
    sibling = "definition/pages/page-x/visuals/v-ScatterbyHour1a2b/visual.json"
    rows = _annotate_fidelity_evidence(_rows(), [f"{sibling}: see v-RegularSum9f8e"],
                                       RECORDS, {**PARTS, sibling: "{}"})
    assert all(r["evidence"] == "emitted+linted" for r in rows)


def test_status_and_tier_are_never_modified():
    """Additive contract, asserted rather than assumed -- existing consumers read these."""
    before = _rows()
    after = _annotate_fidelity_evidence(_rows(), [PROBLEM], RECORDS, PARTS)
    for b, a in zip(before, after):
        assert a["status"] == b["status"]
        assert a["tier"] == b["tier"]


def test_missing_or_malformed_input_does_not_raise():
    assert _annotate_fidelity_evidence(None, [], RECORDS, PARTS) == []
    assert _annotate_fidelity_evidence([], [], None, PARTS) == []
    rows = _annotate_fidelity_evidence([{"worksheet": "W"}], [], None, PARTS)
    assert rows[0]["evidence"] == "emitted"


def test_a_candidate_missing_from_the_report_has_no_lint_evidence():
    rows = _annotate_fidelity_evidence(_rows(), [PROBLEM], RECORDS,
                                       {path: part for path, part in PARTS.items()
                                        if "v-RegularSum9f8e" in path})
    assert [row["evidence"] for row in rows] == ["emitted", "emitted+linted"]


def test_linter_skips_malformed_visuals_but_the_handover_cannot_call_them_linted():
    from pbir_lint import lint_pbir_parts

    bad_path = next(path for path in PARTS if "v-ScatterbyHour1a2b" in path)
    parts = {**PARTS, bad_path: "{"}
    findings = lint_pbir_parts(parts)
    assert findings == []  # This case exercises a skipped part, not a reported finding.
    rows = _annotate_fidelity_evidence(_rows(), findings, RECORDS, parts)
    assert [row["evidence"] for row in rows] == ["emitted", "emitted+linted"]


def test_lint_findings_do_not_survive_reannotation_with_no_completed_check():
    rows = _annotate_fidelity_evidence(_rows(), [PROBLEM], RECORDS, PARTS)
    assert rows[0]["lint_problems"] == [PROBLEM]
    _annotate_fidelity_evidence(rows, None, RECORDS, PARTS)
    assert rows[0]["evidence"] == "emitted"
    assert "lint_problems" not in rows[0]
