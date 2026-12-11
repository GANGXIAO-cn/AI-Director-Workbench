"""Revision records replace old evidence; fresh batches still combine evidence."""
from copy import deepcopy
import json

import pytest

from workbench.planwriting import assemble_full_plan, normalize_and_validate_batch, _scoped_entries


def plan_fixture():
    return dict(
        segments=[dict(id=f"seg-{i:02d}", order=i, strategy="flex") for i in range(1, 8)],
        shots=[dict(id=f"seg-{i:02d}_S01", segment=f"seg-{i:02d}", order=i,
                    action=f"第{i}段已完成的动作") for i in range(1, 8)],
    )


def response(key="P02", **extra):
    return dict(id=key, reportVersionId="report", owner="plan", status="applied",
                whereIds=["seg-03_S01"], reason="新的准确落实说明", **extra)


def saved(plan, sid, **meta):
    return dict(segment=next(s for s in plan["segments"] if s["id"] == sid),
                shots=[s for s in plan["shots"] if s["segment"] == sid], meta=meta)


@pytest.mark.parametrize("replacement", [
    response(),
    dict(id="P02", reportVersionId="report", owner="prompts", status="reassign", reason="交后续落实"),
])
def test_revision_replaces_entire_reminder_including_wrong_out_of_scope_locations(replacement):
    base = plan_fixture()
    old = dict(response(), whereIds=["seg-06", "seg-07", "seg-03_S01", "seg-04", "seg-05"],
               reason="旧的错误说明")
    untouched = dict(response("P01"), whereIds=["seg-01_S01"])
    base["productionNoteResponses"] = [untouched, old]
    checkpoint = {"seg-03": saved(base, "seg-03", productionNoteResponses=[replacement])}
    before, checkpoint_before = deepcopy(base), deepcopy(checkpoint)

    result = assemble_full_plan(base["segments"], checkpoint, base)

    assert result["productionNoteResponses"] == [untouched, replacement]
    assert result["shots"] == base["shots"]
    assert result["segments"] == base["segments"]
    assert base == before and checkpoint == checkpoint_before
    # Reassembly of an already saved checkpoint is idempotent, with no generator.
    assert assemble_full_plan(base["segments"], checkpoint, result) == result


def test_revised_reminder_still_combines_all_current_batches():
    base = plan_fixture()
    base["productionNoteResponses"] = [dict(response(), whereIds=["seg-07"], reason="旧错落点")]
    first = response()
    second = dict(response(), whereIds=["seg-04_S01"], reason="第二批落实说明")
    checkpoint = {"seg-03": saved(base, "seg-03", productionNoteResponses=[first]),
                  "seg-04": saved(base, "seg-04", productionNoteResponses=[second])}
    result = assemble_full_plan(base["segments"], checkpoint, base)
    assert result["productionNoteResponses"] == [dict(first,
        whereIds=["seg-03_S01", "seg-04_S01"], reason=first["reason"] + "\n" + second["reason"])]


@pytest.mark.parametrize("submitted", [None, []])
def test_omitted_or_empty_records_preserve_other_reminders_and_decisions(submitted):
    base = plan_fixture()
    base["productionNoteResponses"] = [response()]
    base["decisionNotes"] = [dict(decision="D01", status="applied", where="seg-01_S01", quote="原引文")]
    meta = {} if submitted is None else dict(productionNoteResponses=submitted, decisionNotes=submitted)
    result = assemble_full_plan(base["segments"], {"seg-03": saved(base, "seg-03", **meta)}, base)
    assert result == base


@pytest.mark.parametrize("replacement", [
    dict(decision="D01", status="applied", where="seg-03_S01", quote="新的准确引文"),
    dict(decision="D01", status="not_applicable", reason="本阶段不适用"),
])
def test_revised_decision_does_not_keep_old_quote_or_override_new_status(replacement):
    base = plan_fixture()
    untouched = dict(decision="D02", status="applied", where="seg-02_S01", quote="未改引文")
    base["decisionNotes"] = [dict(decision="D01", status="applied", where="seg-07", quote="旧错引文"), untouched]
    result = assemble_full_plan(base["segments"],
        {"seg-03": saved(base, "seg-03", decisionNotes=[replacement])}, base)
    assert result["decisionNotes"] == [untouched, replacement]


def test_initial_generation_keeps_cross_batch_evidence():
    plan = plan_fixture()
    checkpoint = {s["id"]: saved(plan, s["id"], productionNoteResponses=[
        dict(response(), whereIds=[s["id"]], reason=s["id"])]) for s in plan["segments"]}
    result = assemble_full_plan(plan["segments"], checkpoint)
    assert result["productionNoteResponses"][0]["whereIds"] == [s["id"] for s in plan["segments"]]


@pytest.mark.parametrize("locations", [["seg-05"], ["seg-06", "seg-07"], ["missing-shot"]])
def test_normalization_never_invents_current_batch_evidence(locations):
    spec = dict(id="seg-03", order=3, duration_ms=6000)
    original = dict(response(), whereIds=locations)
    fields = dict(segments=[dict(id="seg-03", strategy="flex")],
                  shots=[dict(segment="seg-03", duration_ms=3000, camera="中景", action="按住杂志",
                              attention="杂志", txtAnchor="按住杂志", continuity="接前镜",
                              visibleRoles=[], propStates={}) for _ in range(2)], productionNoteResponses=[original])
    _, meta = normalize_and_validate_batch(fields, [spec], set(), report_version_id="report")
    # Outside-batch references must survive; invalid IDs remain visible to validation,
    # rather than being silently turned into a fabricated valid location.
    assert meta["productionNoteResponses"] == [original]


def test_scoped_writer_gets_only_requested_segment_while_system_keeps_full_records():
    base = plan_fixture()
    base["productionNoteResponses"] = [dict(response(), whereIds=["seg-03_S01", "seg-07"])]
    base["decisionNotes"] = [dict(decision="D01", status="applied", where="seg-07", quote="原引文")]
    specs = [dict(s, duration_ms=3000) for s in base["segments"]]
    entries = _scoped_entries([dict(role="base_version", name="base.json", text=json.dumps(base))],
        {}, specs, [specs[2]], 1, 1, None, [], base, [], [], None, None)
    scoped = json.loads(next(e["text"] for e in entries if e["role"] == "base_version"))
    assert "productionNoteResponses" not in scoped and "decisionNotes" not in scoped
    assert "原引文" not in str(scoped) and "seg-07" not in str(scoped)
    assembled=assemble_full_plan(specs,{"seg-03":saved(base,"seg-03")},base)
    for field in ("productionNoteResponses","decisionNotes"):
        assert assembled[field]==base[field]
    assert [s["id"] for s in scoped["segments"]] == ["seg-03"]
    assert [s["segment"] for s in scoped["shots"]] == ["seg-03"]
