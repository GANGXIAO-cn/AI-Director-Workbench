"""Keep story lettering anchored to the scene that established it.

The existing writers and reviewers decide what the audience must read.  The
workbench checks verbatim citations, never infers signs from dialogue or names.
"""
import json
import re
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar

from . import supplements
from .db import dumps
from .expertrules import delegated


_WRITE = (
    "05 剧情文字和对白一样由编剧写定。门牌、票据、标签、屏幕等若需要观众读懂，"
    "在对应场次的 action 自然写清物件、位置、出现时的状态，用引号标明完整英文原文。"
    "导演给过的原文逐字沿用，大小写、标点和换行不改。导演没定措辞而剧情需要时由你在本场写定，"
    "不能只说有字、只写中文大意或留给美术、专家和提示词阶段再编。无叙事用途的背景留白。"
    "固定服装字样沿用项目及已采用角色设定，不用逐场重写或另交文字表。"
)
_LOCKED = (
    "导演锁定的剧本按原文保留。道具等剧情文字不得补写或翻译，另给的字样只认已确认的制作补充。"
    "需要文字却缺英文原文时只指出缺口，不修改锁定原稿，不把猜测登记成事实。"
)
_CHECK = (
    "核对剧情文字。凡观众必须读到的道具、标牌、屏幕等，逐项看对应场次动作有没有具体英文原文，"
    "是否写清物件、位置、出现状态，是否符合导演要求。只说写有字、只有中文大意、漏字或前后不符，"
    "都是本场剧本问题，指出场号与原句，不得转成制作提醒或留给 07 编写。"
    "普通背景无字、既定服装字样未逐场重述都不是缺项。"
)
_ASSETS = (
    "07 只按本图用途传递剧情文字。只认对应剧本场次 action 和该场已确认（confirmed）的制作补充。"
    "同场不同物件、正反面或不同状态分开用。需要新出图且有剧情文字时，"
    "工作台按本卡适用范围和字样原文确定场次，仅同一字样在多场出现时用 sceneId 区分出处。"
    "在这张素材卡的 imageText 数组中逐项引用 object（物件）、position（位置和可见状态）、"
    "text（逐字照录完整英文原文，含大小写、标点和换行）。图上字样由工作台组装，"
    "imagePrompt 用中文写画面，返修也只在这里修改画面要求。full 是系统组装的只读预览，不提交。"
    "不另写一套字样或互相冲突的全图禁字指令。"
    "不涉及剧情文字的图不填 imageText，不把对白、角色名或其他图的字样带进来。"
    "缺原文时指出缺口，不得另拟、翻译或用制作补充自创文字。无叙事用途的背景留白。"
    "固定角色原文由系统放在开头。只在开头另列本图适用的临时变化和服装来源，随后只写动作和构图，不复述外观。非固定角色保留本集外观原文。"
    "固定服装字样依据项目与已采用角色设定，不要求剧本重写，不填入剧情字样。"
    "直接复用固定身份图、库图、上传商品原图仍按原件处理，不补写出图词。"
)


def instructions(db, task, purpose, header, *, locked, discussion):
    """Freeze only the applicable contract, including scoped repairs, at dispatch."""
    stage, eid = task["stage"], task["episode_id"]
    repair = (header.get("repairStep") or {}).get("action")
    if stage not in ("script", "stress", "asset_design") or purpose not in ("create", "revise", "parallel", "review"):
        return []
    if (discussion and repair != "verify") or header.get("locateManuscript") or not delegated(db, eid):
        return []
    if stage == "asset_design":
        if purpose == "review" or header.get("localEdit", {}).get("field", "assets") != "assets":
            return []
        text = _ASSETS
    elif stage == "stress" or purpose == "review":
        text = _CHECK
        if stage == "stress" and repair != "verify":
            text += "缺少剧情必需的原文列入 issues，标明 stage=script、blocking 和本场处理方案，多场剧本才用 sceneIds 区分。"
        if locked:
            text += _LOCKED
    else:
        text = _LOCKED if locked else _WRITE
    if purpose == "revise" or header.get("firstReviewId") or repair:
        text = "只对本次点名的问题和位置适用，不扩写、不重审其他内容。" + text
    entries = [dict(role="stage_contract", name="剧情文字与出处", text=text)]
    if (stage == "stress" or locked and stage == "script") and not header.get("firstReviewId"):
        scope = header.get("repairSceneIds") or (header.get("manuscriptScope") or {}).get("scenes")
        facts = _confirmed(db, eid, set(scope) if scope else None)
        if facts:
            entries.append(dict(role="production_supplements", name="已确认的制作补充", text=dumps(facts)))
    return entries


def _confirmed(db, eid, scope):
    return [dict(code=r["code"], subject=r["subject"], statement=r["statement"], scenes=r["scenes"])
            for r in supplements.active(db, eid)
            if r["state"] == "confirmed" and (scope is None or scope.intersection(r["scenes"]))]


_reading = ContextVar("script_evidence", default=None)


@contextmanager
def shared_evidence():
    """One DB snapshot per checklist, including all cards with different scene scopes."""
    token = _reading.set({})
    try:
        yield
    finally:
        _reading.reset(token)


def evidence(db, eid, card):
    """Let the expert compare even a missing citation with the actual script."""
    reading = _reading.get()
    key = db, eid
    if reading is not None and key in reading:
        script, confirmed = reading[key]
    else:
        row = db.execute("""SELECT v.content FROM artifact a JOIN version v ON v.id=a.adopted_version_id
                            WHERE a.episode_id=? AND a.stage='script'""", (eid,)).fetchone()
        script = json.loads(row[0]) if row else {}
        confirmed = _confirmed(db, eid, None)
        if reading is not None:
            reading[key] = script, confirmed
    scope = card.get("sceneIds") or card.get("sceneId")
    if scope and not isinstance(scope, list):
        scope = [scope]
    scenes = [dict(id=s["id"], action=s["action"]) for s in script.get("scenes", [])
              if not scope or s["id"] in scope]
    ids = {s["id"] for s in scenes}
    return dict(scenes=scenes, supplements=[item for item in confirmed if ids.intersection(item["scenes"])])


_QUOTED = re.compile(
    r'“([^”]*)”|「([^」]*)」|『([^』]*)』|"([^"]*)"|`([^`]*)`|‘([^’]*)’'
    r"|(?<![a-zA-Z])'(.+?)'(?![a-zA-Z])", re.DOTALL)


def _verbatim(text, source):
    # For a quoted sign, the entire inscription including punctuation must match.
    if any(m.group(m.lastindex) == text for m in _QUOTED.finditer(source)):
        return True
    # Legacy scripts may show the words without quotation marks. Match a
    # complete run, never a substring of another word or quoted sentence.
    plain = _QUOTED.sub("。", source)
    for match in re.finditer(re.escape(text), plain):
        before = plain[:match.start()].rstrip()[-1:]
        after = plain[match.end():].lstrip()[:1]
        if not re.search(r"[a-zA-Z0-9_$!?-]", before + after):
            return True
    return False


def inspect_text(db, eid, card):
    """Resolve each usable row independently. The index belongs to this receipt only."""
    rows = card.get("imageText", [])
    if not isinstance(rows, list):
        return {}, [dict(fields=["imageText"], message="素材卡的 imageText 必须是逐项引用的数组")]
    if not rows:
        return {}, []
    basis = evidence(db, eid, card)
    sources = {s["id"]: [s["action"], *(p["statement"] for p in basis["supplements"] if s["id"] in p["scenes"])]
               for s in basis["scenes"]}
    resolved, problems = {}, []
    for index, row in enumerate(rows, 1):
        item = row if isinstance(row, dict) else {}
        missing = [k for k in ("object", "position", "text")
                   if not isinstance(item.get(k), str) or not item[k].strip()]
        if missing:
            problems.append(dict(index=index, fields=missing, message="剧情文字引用须写明物件、位置和完整英文原文，缺少"
                                 + "、".join(missing)))
        if "text" in missing:
            continue
        scene, text = item.get("sceneId"), item["text"]
        matched = {sid: [s for s in quotes if _verbatim(text, s)] for sid, quotes in sources.items()}
        matched = {sid: facts for sid, facts in matched.items() if facts}
        label = f"{item.get('object', '')}（{item.get('position', '')}）字样“{text}”"
        if not matched or any(c.isalpha() and "LATIN" not in unicodedata.name(c, "") for c in text):
            problems.append(dict(index=index, fields=["text", "sceneId"], evidence=sources,
                                 message=label + "与本图适用场次的剧本及已确认补充的英文原文不符，请逐字引用，不得另拟"))
        elif len(matched) > 1 and (not isinstance(scene, str) or scene not in matched):
            problems.append(dict(index=index, fields=["sceneId"], evidence=matched,
                                 message=label + "在多场出现，请区分实际出处：" + "、".join(matched)))
        elif not missing:
            resolved[index] = dict(item, sceneId=next(iter(matched)) if len(matched) == 1 else scene)
    return resolved, problems


def card_text(db, eid, card):
    """Only a fully verified set may enter an image order."""
    resolved, problems = inspect_text(db, eid, card)
    if problems:
        raise ValueError("；".join(f"第 {p['index']} 条字样：{p['message']}" if "index" in p
                                   else p["message"] for p in problems))
    return list(resolved.values())
