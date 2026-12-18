"""Build a single image order for review and for the provider, then guard its paid send."""
from contextlib import contextmanager
import json
import re

from . import enhancements, fixedimage
from .db import connect, transaction
from .errors import Conflict, Rejected
from .palette_inputs import SCOPE, stage_card


class StaleProof(Conflict):
    def __init__(self, key, batch_id=None):
        super().__init__("本图的下单全文或依据已变，请按当前内容核对",
                         current=dict(staleImageProof=True, key=key, batchId=batch_id))


def guidance(wb, eid):
    """Keep the original sources on the receipt. Apply any exceptions only to this card."""
    metadata, parts = {}, []
    cards = wb.episode_palettes(eid, "assets")["cards"]
    if cards:
        metadata["palettes"] = [stage_card(card, "assets") for card in cards]
        parts.extend([SCOPE, "\n".join(card["visual"] for card in metadata["palettes"])])
    config = wb.step_config(eid, "assets")
    if config.get("references"):
        refs = metadata["citations"] = [{k: v for k, v in ref.items() if k != "metadata"}
                                         for ref in config["references"]]
        parts.extend(["本批选用的知识库段落",
                      "\n\n".join(f"《{ref['title']}》 · {ref['reason']}\n{ref['text']}" for ref in refs)])
    form = config.get("form")
    if form:
        notes = [f"{label}：{config[key]}" for key, label in form["fields"].items() if config.get(key)]
        if notes:
            metadata["stepRequirements"] = dict(revision=config["revision"], form=form, notes=notes)
            parts.extend(["本批画面要求", "\n".join(notes)])
    methods = enhancements.entries(config.get("enhancements", []))
    if methods:
        metadata["enhancements"] = [entry["methodSource"] for entry in methods]
        parts.extend(["本次选用的美术参考方法，服从本项目设定和当前画面要求。",
                      "\n".join(entry["name"] + "\n" + entry["text"] for entry in methods)])
    return metadata, "".join("\n" + part for part in parts)


# Only standalone blanket bans. Preserve quoted lettering, character descriptions and
# local restrictions ("衣袖无字", "除胸口外无字"). Ambiguous prose belongs to the reviewer.
_BLANKET = re.compile(
    r"((?:^|[。；;，,：:！!.\n])[ \t]*)"
    r"(?:(?:(?:全图|整张图|画面|图像|图)(?:中|内|上)?)?"
    r"(?:无|没有|禁止|不得|不要|不许|不允许)(?:出现|添加|包含|有)?(?:任何)?(?:可读|可见)?(?:文字|字样|字)"
    r"|no (?:visible |readable )?(?:text|lettering))(?=[ \t]*(?:[。；;，,！!.\n]|$))", re.I)


def assemble(raw, suffix, *, lettering="", limits="", context=None):
    standard = fixedimage.from_context(context or {})
    body = raw if standard and standard.get("paired") else fixedimage.render(raw, standard)
    text = body + ("\n底图使用条件：" + limits if limits else "") + suffix
    if lettering.startswith("指定字样"):
        text = _BLANKET.sub(r"\g<1>仅保留本图指定字样，其余位置无字", text)
    if lettering and text != lettering and not text.endswith("\n" + lettering):
        text += "\n" + lettering
    return fixedimage.render(text,standard) if standard and standard.get("paired") else text


def render(wb, eid, raw, *, lettering="", limits="", context=None):
    return assemble(raw, guidance(wb, eid)[1], lettering=lettering, limits=limits, context=context)


def _check(wb, db, eid, key, raw, full, proof, batch_id=None):
    from . import imageproof
    if not (proof and key and proof.get("key") == key and proof.get("eid") == eid
            and proof.get("raw") == raw and proof.get("full") == full and proof.get("lettering")
            and imageproof.valid(wb, db, proof)):
        raise StaleProof(key, batch_id)


def prepare(wb, db, eid, spec, proofs, *, manual_letters=None):
    metadata, suffix = guidance(wb, eid)
    spec.update(metadata)
    for index, item in enumerate(spec["items"]):
        if "imageProof" in item:
            raise Rejected("审词记录只由工作台根据已保存的专家结论登记")
        key = item.get("target", {}).get("needKey")
        if proofs is not None and not key and len(proofs) == len(spec["items"]) == 1:
            key = next(iter(proofs))  # Repairs use a direct asset target, not a worksheet landing.
        proof = (proofs or {}).get(key)
        limits = spec.get("librarySources", {}).get(item.get("libraryEntryId"), {}).get("limits")
        lettering = (proof or {}).get("lettering", "")
        if proofs is None and manual_letters:
            lettering = manual_letters.get(key or item.get("target", {}).get("assetId"), "")
        full = assemble(item["prompt"], suffix, lettering=lettering, limits=limits,
                        context=(proof or {}).get("context"))
        prepared = dict(item, prompt=full)
        if proofs is not None:
            _check(wb, db, eid, key, item["prompt"], full, proof)
            prepared["imageProof"] = proof
        spec["items"][index] = prepared


def can_send(wb, db, batch, item, automatic):
    """Called under the same write lock that changes pending to submitted, including retries."""
    proof = item.get("imageProof")
    target = item.get("target", {})
    if not proof and (not automatic or target.get("grid")):
        return True
    command = json.loads(batch["authorization"]).get("command") or ""
    cid = proof["cid"] if proof else command.partition(":")[0]
    eid, bid = batch["episode_id"], batch["id"]
    key = target.get("needKey") or (proof or {}).get("key")
    run = db.execute("SELECT state,cursor,pause_requested FROM continuous_run WHERE id=? AND episode_id=?",
                     (cid, eid)).fetchone()
    if not proof:
        from .continuous import PROGRESS, production_position
        if not run or command not in (f"{cid}:authorize:{bid}", f"{cid}:repair-auth:{bid}"):
            return True
        cursor = json.loads(run["cursor"])
        position, assets = production_position(cursor), PROGRESS.index("asset_design")
        # Older 07 workers wrote the stage alias without advancing progressStage.
        # A later stage can use the same image worker to supply a missing image.
        legacy_assets = (position < assets and cursor.get("stage") == "assets"
                         and cursor.get("phase") in ("images", "image_review"))
        if position != assets and not legacy_assets:
            return True
    if run and (run["pause_requested"] or run["state"] not in ("running", "waiting_external")):
        return False
    if not proof or not run or (automatic and cid != command.partition(":")[0]):
        raise StaleProof(key, bid)
    if target.get("needKey"):
        need = db.execute("SELECT image_prompt,decision,generation_requested FROM asset_need "
                          "WHERE episode_id=? AND need_key=? AND removed=0", (eid, key)).fetchone()
        if not need or need["image_prompt"] != proof["raw"] or need["decision"] != "generate" or not need["generation_requested"]:
            raise StaleProof(key, bid)
    limits = ""
    if item.get("libraryEntryId"):
        entry = db.execute("SELECT limits FROM library_entry WHERE id=? AND status IN ('approved','limited')",
                           (item["libraryEntryId"],)).fetchone()
        if not entry:
            raise StaleProof(key, bid)
        limits = entry["limits"]
    full = render(wb, eid, proof["raw"], lettering=proof["lettering"], limits=limits, context=proof.get("context"))
    if full != item["prompt"]:
        raise StaleProof(key, bid)
    _check(wb, db, eid, key, proof["raw"], full, proof, bid)
    return True


def retire_pending(wb, db, batch_id, key):
    batch = db.execute("SELECT spec,state FROM image_batch WHERE id=?", (batch_id,)).fetchone()
    if not batch or batch["state"] == "cancelled":
        return False
    items = json.loads(batch["spec"])["items"]
    cancelled = False
    for req in db.execute("SELECT * FROM image_request WHERE batch_id=? AND state='pending'", (batch_id,)).fetchall():
        item = items[wb._original_ordinal(req) - 1]
        target = item.get("target", {})
        card = target.get("needKey") or item.get("imageProof", {}).get("key")
        if target.get("grid") or (card != key and (card or len(items) != 1)):
            continue
        db.execute("UPDATE image_request SET state='cancelled',ended_at=?,error=? WHERE id=? AND state='pending'",
                   (wb.clock(), "未派发，等待核对当前出图全文", req["id"]))
        cancelled = True
    if cancelled:
        wb._batch_state(db, batch_id)
        if batch["state"] == "awaiting_authorization":
            db.execute("UPDATE image_batch SET state='awaiting_authorization' WHERE id=? AND state='partial'", (batch_id,))
    return cancelled


def retire(wb, batch_id, key):
    """Release an obsolete pending card without changing receipts for any work already sent."""
    with transaction(wb.db_path) as db:
        return retire_pending(wb, db, batch_id, key)


def repair_receipt(wb, command):
    """Follow only retired, never-sent repair requests, including across a restart."""
    current, previous = command, None
    with connect(wb.db_path) as db:
        while True:
            saved = db.execute("SELECT result FROM command WHERE command_id=?", (current,)).fetchone()
            if not saved:
                return current, None, previous
            job = json.loads(saved["result"])
            retired = db.execute(
                "SELECT b.spec FROM image_batch b JOIN image_request r ON r.batch_id=b.id "
                "WHERE b.id=? AND b.state='cancelled' AND r.state='cancelled'", (job["batchId"],)).fetchone()
            if not retired:
                return current, job, None
            previous = json.loads(retired["spec"])
            current = command + ":refresh:" + job["batchId"]


def repair_body(wb, eid, previous, need, prefix, inputs):
    """Only strip a known, byte-identical wrapper. Otherwise recover the original writer task."""
    if not previous:
        return None
    item = previous["items"][0]
    if item.get("inputs", []) != inputs:
        return None
    proof = item.get("imageProof")
    if proof:
        if proof["source"] != need["image_prompt"]:
            return None
        raw = proof["raw"]
    else:
        raw = item["prompt"]
        if any(name in previous for name in ("palettes", "citations", "stepRequirements", "enhancements")):
            suffix = guidance(wb, eid)[1]
            if not suffix or not raw.endswith(suffix):
                return None
            raw = raw[:-len(suffix)]
    return raw[len(prefix):] if raw.startswith(prefix) else None


@contextmanager
def dispatch_transaction(wb, batch_id):
    stale = None
    with transaction(wb.db_path) as db:
        try:
            yield db
        except StaleProof as exc:
            retire_pending(wb, db, batch_id, exc.current["key"])
            stale = exc
    if stale:
        raise stale
