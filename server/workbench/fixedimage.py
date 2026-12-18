"""07 fixed-role images. Only a role card can request a portrait, never a name in prose."""
import json
import re

from .errors import Rejected
from .officialh3 import QUOTED_LITERAL


GUIDE = (
    "07 固定角色的状态图、服装图按 roleId 关联本人，dependsOn 引用本人身份图。"
    "严格遵守身份原图，只描述本集需要变化的部分及必要的视角、构图。"
    "原图未变的五官、毛色花纹、体型、服装均不复述，不抄项目长短外观段落，"
    "系统把完整定稿放在开头。先另列本图变化和范围，再写事件，保留指定服装字样。"
    "仅关联角色的独立物件及其状态只引用道具本身，不画入角色。非固定角色仍保留本集外观原文。"
)


def object_states(cards):
    """A state derived solely from objects inherits the object, not its owner."""
    objects = {c["id"] for c in cards if c.get("id") and c.get("kind") in ("prop", "product")}
    pending = {c["id"]: c["dependsOn"] for c in cards
               if c.get("id") and c.get("kind") == "state" and c.get("dependsOn")}
    derived = set()
    while pending:
        ready = {key for key, deps in pending.items() if all(dep in objects for dep in deps)}
        if not ready:
            break
        objects.update(ready)
        derived.update(ready)
        for key in ready:
            pending.pop(key)
    return derived


def worksheet_objects(db, eid, card):
    # Unchanged cards can retain an older source_version_id. Resolve their
    # parents against the same live worksheet that supplies the input images.
    if card.get("kind") != "state" or not card.get("dependsOn"):
        return ()
    rows = db.execute("""SELECT need_key,kind,depends_on FROM asset_need WHERE episode_id=? AND removed=0
                         AND kind IN ('state','prop','product')""", (eid,))
    return object_states([dict(id=k, kind=kind, dependsOn=json.loads(deps) if kind == "state" else [])
                          for k, kind, deps in rows])


def role(standards, card, objects=()):
    kind = card.get("kind")
    if card.get("id") in objects:
        return None
    selected = standards.get(str(card.get("roleId") or "").strip().casefold())
    if selected and selected.get("paired") and kind in ("character","identity","state","costume"):
        return selected
    if kind not in ("state", "costume") and not (
            kind in ("character", "identity") and card.get("stateId") not in (None, "", "base", "default")):
        return None
    return standards.get(str(card.get("roleId") or "").strip().casefold())


def for_need(wb, db, eid, key, raw=""):
    row = db.execute("SELECT kind,role_id,state_id,depends_on FROM asset_need WHERE episode_id=? AND need_key=? AND removed=0",
                     (eid, key)).fetchone()
    if row and row["role_id"]:
        card = dict(id=key, kind=row["kind"], roleId=row["role_id"], stateId=row["state_id"],
                    dependsOn=json.loads(row["depends_on"]))
        if key not in worksheet_objects(db, eid, card):
            return role(wb._fixed_standards(db, eid, image_prompt=raw), card)


def _unchanged(detail):
    """Only shorten descriptions supported by this role's own original."""
    terms = {}
    for color, part in re.findall(r"(?:^|[，；、：。])([\u4e00-\u9fff]{1,4}色)(眼睛|鼻头|口鼻)", detail):
        terms[color + part] = part
        if part == "眼睛":
            terms[color + "双眼"] = "双眼"
    if marking := re.search(r"额头有([^，；、。\s]{1,12}纹)", detail):
        terms["额头" + marking[1]] = "额头花纹"
    if "圆脸" in detail:
        terms["圆润脸颊"] = "脸颊"
    if "下腹圆鼓" in detail:
        terms["圆鼓鼓的肚子"] = "肚子"
    for color in re.findall(r"([橘棕灰黑白黄]{1,3}色)虎斑猫", detail):
        for part in ("猫爪", "毛发"):
            terms[color + part] = part
    for color, garment in re.findall(r"穿([\u4e00-\u9fff]{1,3}色)[^，。；]{0,8}?(卫衣|T恤)", detail):
        terms[color + garment] = garment
    return terms


def changes(raw, standard):
    if standard.get("paired"):
        return raw.removeprefix(standard["text"]+"\n")
    # Old cards may quote a whole baseline as well as repeat one feature
    # inside an action. Keep the action, occlusion and location intact.
    detail = standard.get("detail") or ""
    for key in ("detail", "detailEn", "text"):
        paragraph = standard.get(key)
        if paragraph and paragraph in raw:
            pattern = re.compile(QUOTED_LITERAL.pattern + r"|(?:固定外观逐字保持[：:]|先严格继承输入\w+身份[：:])?"
                                 + re.escape(paragraph) + r"[ \t]*")
            raw = pattern.sub(lambda m: m[0] if QUOTED_LITERAL.fullmatch(m[0]) else "", raw)
    # Alternate punctuation is common in costume briefs. Only remove complete
    # lists of two or more verbatim traits, never a changed or attached clause.
    traits = [re.escape(t) for t in re.split(r"[，、。；：]", detail)
              if t in raw and re.search(r".+(?:皮肤|卷发|脸|眼睛|鼻头|口鼻|花纹)|(?:腮帮|下巴|身材).+", t)]
    if len(traits) >= 2:
        trait = "(?:" + "|".join(traits) + ")"
        sequence = re.compile(QUOTED_LITERAL.pattern + rf"|(^|[，、。；：（]){trait}(?:[，、]{trait})+([，、]|(?=[。；]|$))")
        raw = sequence.sub(lambda m: m[0] if m[1] is None else (m[1] if m[2] or m[1] == "。" else ""), raw)
    terms = _unchanged(detail)
    if not terms:
        return raw.strip()
    pattern = re.compile(QUOTED_LITERAL.pattern + r"|(?<![浅深])(?<!染成)(?<!涂成)(?<!换成)(?<!变成)(?<!改成)("
                         + "|".join(map(re.escape, terms)) + r")(?!贴纸|图案|标志|玩偶|模型|印花|字样)")
    return pattern.sub(lambda m: terms.get(m[0], m[0]), raw).strip()


def from_context(context):
    return context.get("roles", {}).get(context.get("fixedRole"))


def render(raw, standard):
    if not standard:
        return raw
    if standard.get("paired"):
        from .roleassembly import image_text
        return image_text(raw,[standard])
    name = standard["id"]
    prefix = (f"{name} 的外观严格遵守随附的身份原图。只改变本次明确指定的部分，"
              "其余外观、比例、服装及原有服装字样保持原图一致。多视角均为同一角色。")
    body = changes(raw, standard)
    return body if prefix in body else prefix + "\n" + body


def bind(wb, db, eid, item, proofs, *, manual_letters=None):
    """Keep an edit's first image and all existing reference positions intact."""
    target = item.get("target", {})
    if target.get("grid") or (target.get("roles") and not target.get("needKey") and not proofs):
        from .roleassembly import image_text
        standards = wb._fixed_standards(db,eid)
        selected = {s["id"]:s for name in target.get("roles",[]) if isinstance(name,str)
                    and (s:=standards.get(name.casefold())) and s.get("paired")}
        if not selected:
            return item
        plan = wb._adopted_content(db,eid,"plan") or {}
        frames = [{standards[name.casefold()]["id"] for name in shot.get("visibleRoles",[])
                   if isinstance(name,str) and name.casefold() in standards}
                  for shot in plan.get("shots",[]) if shot.get("segment") in item.get("segments",[])]
        pairs = [r["video_zh"] for key,r in next(iter(selected.values()))["pairs"].items()
                 if set(key.split("+"))<=selected.keys() and any(set(key.split("+"))<=f for f in frames)]
        inputs = list(item.get("inputs",[]))
        if not target.get("grid"):
            for rid,record in selected.items():
                portrait = wb.asset_version_for_identity(db,eid,rid,record)
                if portrait not in inputs:
                    inputs.append(portrait)
        from .imageproof import costume_inscriptions
        from .imageorder import _BLANKET
        raw=item["prompt"]
        if any(costume_inscriptions(r) for r in selected.values()):
            raw=_BLANKET.sub(r"\g<1>保留开头定稿中的服装字样，其余位置无字",raw)
        return dict(item,inputs=inputs,prompt=image_text(raw,selected.values(),pairs=pairs))
    key = target.get("needKey")
    if not key and proofs and len(proofs) == 1:
        key = next(iter(proofs))
    if not key and target.get("assetId") and target.get("category") in ("state", "costume"):
        rows = db.execute("SELECT need_key FROM asset_need WHERE episode_id=? AND asset_id=? AND removed=0",
                          (eid, target["assetId"])).fetchall()
        if len(rows) == 1:
            key = rows[0][0]
    if not key or target.get("category") not in ("state", "costume", "identity"):
        return item
    standard = for_need(wb, db, eid, key, item["prompt"])
    if not standard:
        return item
    rid = standard["id"]
    portrait = db.execute("SELECT asset_version_id FROM episode_role_baseline WHERE episode_id=? AND role=?",
                          (eid, rid)).fetchone()
    if not portrait:
        portrait = db.execute("SELECT asset_version_id FROM fixed_role_asset WHERE episode_id=? AND role=? "
                              "ORDER BY rowid DESC LIMIT 1", (eid, rid)).fetchone()
    if not portrait:
        raise Rejected(f"请为 {rid} 关联本集固定身份原图")
    if standard.get("paired") and wb.asset_version(portrait[0],db)["sha256"] != standard["imageSha"]:
        raise Rejected(f"{rid} 的身份原图与本集标准不一致")
    inputs = list(item.get("inputs", []))
    if portrait[0] not in inputs:
        inputs.append(portrait[0])
    # Reviewed orders are rendered from the same raw text at review, batch
    # preparation and dispatch. Manual orders have no approval envelope.
    prompt = item["prompt"]
    if proofs is None:
        from .imageproof import costume_inscriptions
        prompt = render(prompt, standard)
        inscriptions = costume_inscriptions(standard)
        if manual_letters is not None and inscriptions:
            # Preserve the director's own prop lettering as well. Apply this
            # after combining the brief with the selected style instructions.
            manual_letters[target.get("needKey") or target.get("assetId")] = "指定字样：" + "；".join(inscriptions) + "。"
    return dict(item, inputs=inputs, prompt=prompt)
