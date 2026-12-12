"""07 paid requests must use the exact text of a current review."""
import inspect

import pytest

from test_asset_worksheet import prepare
from test_batch2_local_revision import episode, note_setup
from test_continuous_wake import run_record
from workbench.app import check_call_args
from workbench.errors import Rejected


def order(env, eid, cid, proof=None):
    wb = env.wb
    needs = {"platform": wb._need(eid, "platform")["revision"]}
    kwargs = {} if proof is None else {"prompt_proofs": {"platform": proof}}
    job = wb.prepare_asset_batch(eid, needs, "fake-image", "64x64",
                                 cid + ":batch:platform:0:1", **kwargs)
    bid = job["batchId"]
    wb.authorize_batches(eid, {bid: job["summaryHash"]}, cid + ":authorize:" + bid)
    return bid


def test_legacy_pending_paused_then_must_review_before_send(tmp_path):
    env, eid, _, _ = prepare(tmp_path)
    wb = env.wb
    cid = run_record(env, eid, stage="assets")
    bid = order(env, eid, cid)
    wb._continuous_update(cid, state="paused")
    wb.execute_batch(bid)
    assert env.images.sent == 0
    assert wb.batch_view(bid)["requests"][0]["state"] == "pending"
    wb._continuous_update(cid, state="running")
    from workbench import imageorder
    with pytest.raises(imageorder.StaleProof) as exc:
        wb.execute_batch(bid)
    assert exc.value.current == dict(staleImageProof=True, key="platform", batchId=bid)
    assert wb.batch_view(bid)["state"] == "cancelled"
    assert wb._need(eid, "platform")["request"] is None and env.images.sent == 0


@pytest.mark.parametrize("progress,phase,protected", [
    ("stress", "images", True), ("stress", "image_review", True), ("plan", "images", False),
])
def test_legacy_asset_phase_recognizes_07_even_with_lagging_progress(tmp_path, progress, phase, protected):
    from workbench import imageorder
    env, eid, _, _ = prepare(tmp_path)
    cid = run_record(env, eid, stage="assets", phase=phase, progressStage=progress)
    bid = order(env, eid, cid)
    if protected:
        with pytest.raises(imageorder.StaleProof):
            env.wb.execute_batch(bid)
        assert env.images.sent == 0 and env.wb.batch_view(bid)["state"] == "cancelled"
    else:
        assert env.wb.execute_batch(bid)["state"] == "completed" and env.images.sent == 1


@pytest.mark.parametrize("state", ["pending", "submitted", "unknown", "other_card"])
def test_legacy_reminder_recovery_only_touches_its_own_unsent_repair(episode, state):
    from workbench import imagenotes, productionnotes
    from workbench.continuous import Halt
    from workbench.images import png_bytes
    from test_revision_review import discussion
    env, pid, eid = episode
    wb = env.wb
    _, _, record = note_setup(env, eid)
    key = record["whereIds"][0]
    env.save_adopt(eid, "asset_design", dict(productionNoteResponses=[
        dict(record, status="pending", reason="核验盘沿")]), "legacy-repair-note")
    cid = run_record(env, eid, stage="asset_design")
    original = wb.register_asset(pid, "烤盘", png_bytes(16, 16), "prop", episode_id=eid)["versionId"]
    need = wb._need(eid, key)
    with env.db() as db:
        db.execute("INSERT INTO asset_need_candidate VALUES(?,?)", (need["id"], original))
    wb.adopt_asset_needs(eid, {key: dict(versionId=original, revision=need["revision"])}, "first", continuous_id=cid)
    with env.db() as db:
        signature = productionnotes.context(db, eid)["imageChecks"][0]["signature"]
    old = dict(action="repair", cardId=key, reason="修正原卡边沿")
    wb._continuous_cursor(cid, judgmentReceipts={"素材提醒实图核验:" + signature: dict(result=old)})
    target = dict(assetId=wb.asset_version(original)["asset_id"], category="prop", name="烤盘")
    card = key if state != "other_card" else "another"
    job = wb.create_batch(eid, "fake-image", "edit", [dict(prompt="修正盘沿", inputs=[original], target=target)],
                          "64x64", command_id=f"{cid}:repair-image:{original}:edit:{signature}:{card}")
    bid = job["batchId"]
    wb.authorize_batches(eid, {bid: job["summaryHash"]}, f"{cid}:repair-auth:{bid}")
    waiting = state in ("submitted", "unknown")
    if waiting:
        with env.db() as db:
            db.execute("UPDATE image_request SET state=?,submitted_at=? WHERE batch_id=?", (state, wb.clock(), bid))
    before = len(env.codex.calls)
    env.codex.script = [lambda req: discussion(req, action="verified", reason="盘沿支撑可见")]
    if waiting:
        with pytest.raises(Halt):
            imagenotes.verify(wb, cid, eid)
        run = wb._continuous_record(cid)
        assert run["state"] == "waiting_external" and run["cursor"]["blocks"][0]["batchIds"] == [bid]
    else:
        imagenotes.verify(wb, cid, eid)
    expected = "cancelled" if state == "pending" else "pending" if state == "other_card" else state
    assert wb.batch_view(bid)["requests"][0]["state"] == expected
    assert len(env.codex.calls) == before + (0 if waiting else 1)
    assert not env.images.sent and wb._need(eid, key)["adopted_version_id"] == original


def test_final_text_applies_only_to_selected_card_and_preserves_role(tmp_path, monkeypatch):
    from workbench import imageorder, enhancements
    from workbench.palette_inputs import SCOPE
    env, eid, _, _ = prepare(tmp_path)
    wb = env.wb
    role = 'MILO 胸前保留 “MILO”，黄色上衣。衣袖无字。'
    raw = role + '全图无字。'
    lettering = '指定字样：胸前 MILO，门牌 CLOSED，其余位置无字。'
    config = dict(form=dict(fields=dict(goal='画面要求')), revision=3, goal='画面无任何文字。',
                  references=[dict(title='拍摄', reason='构图', text='No text. No watermark.')],
                  enhancements=['method'])
    monkeypatch.setattr(wb, "step_config", lambda *a: config)
    monkeypatch.setattr(wb, "episode_palettes", lambda *a: dict(cards=[dict(projectionVersion=3, styleParameters={})]))
    monkeypatch.setattr(enhancements, "entries", lambda codes: [dict(name='方法', text='冷暖对比。', methodSource={})])
    args = dict(limits='不得改变构图')
    legacy = imageorder.render(wb, eid, raw, **args)
    assert legacy.startswith(raw + '\n底图使用条件：不得改变构图\n' + SCOPE)
    assert '画面要求：画面无任何文字。' in legacy and 'No text. No watermark.' in legacy
    full = imageorder.render(wb, eid, raw, lettering=lettering, **args)
    assert full.startswith(role) and full.endswith('方法\n冷暖对比。\n' + lettering)
    assert full.count('仅保留本图指定字样，其余位置无字') == 3
    assert '全图无字' not in full and '画面无任何文字' not in full and 'No text.' not in full
    assert imageorder.render(wb, eid, raw, **args) == legacy


def test_client_cannot_provide_review_credential(tmp_path):
    env, eid, _, _ = prepare(tmp_path)
    wb = env.wb
    args = dict(episode_id=eid, provider="fake-image", operation="generate",
                items=[dict(prompt="站台", target=dict(name="站台", category="scene"))], size="64x64")
    with pytest.raises(Rejected):
        check_call_args(inspect.signature(wb.create_batch), dict(args, prompt_proofs={}))
    with pytest.raises(Rejected):
        wb.create_batch(**dict(args, items=[dict(args["items"][0], imageProof={})]))
    assert not wb.episode_batches(eid) and not env.images.sent


def reviewed(tmp_path, monkeypatch, raw=None):
    """Simulate the expert's saved decision independently of the dispatch worker."""
    from workbench import imageorder, imageproof
    env, eid, _, _ = prepare(tmp_path)
    wb = env.wb
    cid = run_record(env, eid, stage="asset_design")
    raw = raw or wb._need(eid, "platform")["image_prompt"]
    lettering = "全图无字。"
    proof = dict(eid=eid, cid=cid, key="platform", raw=raw, lettering=lettering, basis="a"*64,
                 full=imageorder.render(wb, eid, raw, lettering=lettering))
    saved = proof.copy()
    monkeypatch.setattr(imageproof, "valid", lambda wb, db, item: item == saved)
    return env, eid, cid, proof


@pytest.mark.parametrize("change", ["prompt", "guidance", "receipt", "tamper"])
def test_recheck_after_authorization_before_first_paid_send(tmp_path, monkeypatch, change):
    from workbench import imageorder, imageproof
    env, eid, cid, proof = reviewed(tmp_path, monkeypatch)
    wb = env.wb
    bid = order(env, eid, cid, proof)
    if change == "prompt":
        wb.set_asset_need(eid, "platform", wb._need(eid, "platform")["revision"],
                          "edit_prompt", "new-brief", prompt="站台半景")
    elif change == "guidance":
        wb.put_setting(f"step:{eid}:assets", dict(form=dict(fields=dict(goal="画面")), revision=1, goal="蓝色调"))
    elif change == "receipt":
        monkeypatch.setattr(imageproof, "valid", lambda *args: False)
    else:
        with env.db() as db:
            db.execute("UPDATE image_batch SET spec=json_set(spec,'$.items[0].prompt','漏掉限制') WHERE id=?", (bid,))
    with pytest.raises(imageorder.StaleProof):
        wb.execute_batch(bid)
    assert env.images.sent == 0
    assert wb.batch_view(bid)["state"] == "cancelled"
    assert not wb._need(eid, "platform")["candidates"]
    assert not imageorder.retire(wb, bid, "platform")


@pytest.mark.parametrize("changed", [False, True])
def test_technical_replacement_checks_original_card_again(tmp_path, monkeypatch, changed):
    from workbench import imageorder
    env, eid, cid, proof = reviewed(tmp_path, monkeypatch)
    wb = env.wb
    bid = order(env, eid, cid, proof)
    env.images.script = ["insufficient"]
    old = wb.execute_batch(bid)["requests"][0]
    assert old["state"] == "failed" and env.images.sent == 1
    wb.resubmit_request(old["id"], "retry")
    wb._continuous_update(cid, pause_requested=1)
    wb.execute_batch(bid)
    assert env.images.sent == 1
    wb._continuous_update(cid, pause_requested=0)
    if changed:
        wb.set_asset_need(eid, "platform", wb._need(eid, "platform")["revision"],
                          "edit_prompt", "director-change", prompt="近景")
        with pytest.raises(imageorder.StaleProof):
            wb.execute_batch(bid)
    else:
        wb.execute_batch(bid)
    first, replacement = wb.batch_view(bid)["requests"]
    assert first["state"] == "failed" and replacement["replaces_id"] == first["id"]
    assert replacement["state"] == ("cancelled" if changed else "succeeded")
    assert env.images.sent == (1 if changed else 2)


def test_income_unknown_keeps_its_receipt_even_if_card_changes(tmp_path, monkeypatch):
    from workbench import imageorder
    env, eid, cid, proof = reviewed(tmp_path, monkeypatch)
    wb = env.wb
    bid = order(env, eid, cid, proof)
    env.images.script = ["timeout"]
    receipt = wb.execute_batch(bid)["requests"][0]
    assert receipt["state"] == "unknown"
    wb.set_asset_need(eid, "platform", wb._need(eid, "platform")["revision"],
                      "edit_prompt", "director-change", prompt="近景")
    assert not imageorder.retire(wb, bid, "platform")
    wb.settle_unknown_requests([bid])
    assert wb.batch_view(bid)["requests"] == [receipt] and env.images.sent == 1


def test_repair_proof_binds_final_base_instructions(tmp_path, monkeypatch):
    from workbench import imageorder
    raw = "以第一张为底图。修正站台结构。"
    env, eid, cid, proof = reviewed(tmp_path, monkeypatch, raw)
    wb = env.wb
    version = wb._need(eid, "milo")["adopted_version_id"]
    item = dict(prompt=raw, inputs=[version], target=dict(category="scene", name="站台"))
    def create(item):
        return wb.create_batch(eid, "fake-image", "edit", [item], "64x64",
                               command_id=cid + ":repair", prompt_proofs={"platform": proof})
    with pytest.raises(imageorder.StaleProof):
        create(dict(item, prompt=raw + "再加车站名"))
    assert env.images.sent == 0 and not wb.episode_batches(eid)
    job = create(item)
    bid = job["batchId"]
    wb.authorize_batches(eid, {bid: job["summaryHash"]}, cid + ":repair-auth:" + bid)
    submit = env.images.submit
    sent = []
    def capture(request):
        sent.append(request["prompt"])
        return submit(request)
    monkeypatch.setattr(env.images, "submit", capture)
    wb.execute_batch(bid)
    assert sent == [proof["full"]] and not wb._need(eid, "platform")["candidates"]


def legacy_repair(tmp_path, monkeypatch, outcome=None, *, text_only=False):
    from test_image_assess import fixture
    from workbench import imageproof
    env, eid, vid = fixture(tmp_path)
    wb = env.wb
    cid = run_record(env, eid, stage="asset_design")
    need = wb._need(eid, "bell")
    with env.db() as db:
        db.execute("INSERT INTO asset_need_candidate VALUES(?,?)", (need["id"], vid))
    wb.adopt_asset_needs(eid, {"bell": dict(versionId=vid, revision=need["revision"])},
                         "first-bell", continuous_id=cid)
    raw = "以第一张为底图。门铃底座固定在木门上。"
    item = dict(prompt=raw, inputs=[vid], target=dict(category="prop", name="门铃",
                                                      assetId=wb.asset_version(vid)["asset_id"]))
    command = f"{cid}:repair-image:{vid}:edit"
    job = wb.create_batch(eid, "fake-image", "edit", [item], "64x64", command_id=command)
    bid = job["batchId"]
    if outcome:
        # Simulate an already submitted pre-upgrade request, independently of the new 07 guard.
        wb.authorize_batch(bid, job["summaryHash"], "previous-authorization")
        env.images.script = [outcome]
        wb.execute_batch(bid)
    review = dict(selected={"bell": vid}, actionProtocol=1,
                  decisions={vid: dict(action="repair", reason="按旧核验结果局部修图")})
    entry = ("bell", [dict(where="门铃", text="门牌文字拼写错误" if text_only else "底座悬空")])
    checked = []
    def approve(wb, cid, proof):
        checked.append(proof["full"])
        return dict(action="approve", reason="已核对完整提示词"), "simulated"
    monkeypatch.setattr(imageproof, "_ask", approve)
    return env, (cid, eid, review, entry), bid, checked


@pytest.mark.parametrize("text_only", [True, False])
def test_repair_recovers_unsent_legacy_order_without_duplicate_revision(tmp_path, monkeypatch, text_only):
    env, args, bid, checked = legacy_repair(tmp_path, monkeypatch, text_only=text_only)
    wb = env.wb
    monkeypatch.setattr(wb, "_reviewed_image_prompt", lambda *_: pytest.fail("已保存修图创作稿"))
    for _ in range(2):
        wb._repair_review_image(*args)
    assert wb.batch_view(bid)["state"] == "cancelled"
    assert len(checked) == env.images.sent == (0 if text_only else 1)
    if checked:
        assert checked[0].count("以第一张为底图。门铃底座固定在木门上。") == 1
        sent = [b for b in wb.episode_batches(args[1]) if b["state"] == "completed"]
        assert len(sent) == 1 and sent[0]["spec"]["items"][0]["prompt"] == checked[0]
        assert wb._need(args[1], "bell")["adopted_version_id"] == sent[0]["requests"][0]["asset_version_id"]


@pytest.mark.parametrize("outcome", ["timeout", "ok"])
def test_legacy_repair_already_sent_is_never_resubmitted_or_rereviewed(tmp_path, monkeypatch, outcome):
    from workbench.continuous_images import MaterialWait
    env, args, bid, checked = legacy_repair(tmp_path, monkeypatch, outcome)
    for _ in range(2):
        if outcome == "timeout":
            with pytest.raises(MaterialWait) as wait:
                env.wb._repair_review_image(*args)
            assert wait.value.batchIds == [bid]
        else:
            env.wb._repair_review_image(*args)
    assert env.images.sent == 1 and checked == []
    assert len(env.wb.episode_batches(args[1])) == 1


def test_old_repair_failed_then_explicit_quota_resume_reviews_before_new_charge(tmp_path, monkeypatch):
    from workbench.continuous_images import MaterialWait
    env, args, bid, checked = legacy_repair(tmp_path, monkeypatch, "insufficient")
    wb = env.wb
    with pytest.raises(MaterialWait) as wait:
        wb._repair_review_image(*args)
    assert env.images.sent == 1 and not checked and wait.value.kind == "quota"
    block = wb._recovery_block("need:bell", **wait.value.waiting())
    wb._continuous_cursor(args[0], autoScope=[block["id"]])
    for _ in range(2):
        wb._repair_review_image(*args)
    assert len(checked) == 1 and env.images.sent == 2
    old, replacement = wb.batch_view(bid)["requests"]
    assert old["state"] == "failed" and replacement["state"] == "cancelled"
    assert replacement["submitted_at"] is None


def test_recheck_repair_after_guidance_change_and_interruption(tmp_path, monkeypatch):
    from workbench import imageorder
    env, args, original, checked = legacy_repair(tmp_path, monkeypatch)
    wb, eid = env.wb, args[1]
    assert imageorder.retire(wb, original, "bell")
    execute = wb.execute_batch
    revised = []
    def change_once(bid):
        if not revised:
            wb.put_setting(f"step:{eid}:assets", dict(form=dict(fields=dict(goal="画面")), revision=1, goal="暖色"))
        revised.append(bid)
        return execute(bid)
    monkeypatch.setattr(wb, "execute_batch", change_once)
    monkeypatch.setattr(wb, "_reviewed_image_prompt", lambda *_: pytest.fail("修图创作稿没有变"))
    for _ in range(2):
        wb._repair_review_image(*args)
    assert env.images.sent == 1 and len(checked) == len(revised) == 2
    assert "暖色" not in checked[0] and "暖色" in checked[1]
    assert wb.batch_view(revised[0])["state"] == "cancelled"
    assert wb.batch_view(revised[1])["spec"]["items"][0]["prompt"] == checked[1]
