import json
import re

from . import workflow
from .db import connect, transaction, new_id, dumps
from .errors import Conflict, Rejected, row
from .storage import canonical

STAGES = ("script","asset_design","acting","plan","prompts")
CONTRACT = ("权威来源是已采用的上游成果和开工资料。supplements 只写本稿新增的可见事实，无新增填空数组。已登记的补充在正文遵守，禁止在输出中重复登记。"
            "subject 写涉及的对象和属性，statement 写一句可见事实，scenes 写真实场号。已有明确出处时无需重复解释原因。不同场次的合理变化分别说明。"
            "按上游采用稿的目标与结果，在当前稿的具体场、镜或段把动作和因果理顺。")


def subject_name(value):
    """Read the public name from an old plain key or a scope-qualified storage key."""
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s*\.\s*", ".", value.partition("\x1f")[0].strip())


def only_spelling_changed(before, after):
    """Allow identical ordered source rows with only whitespace around the attribute separator changed."""
    left, right = before.get("supplements"), after.get("supplements")
    if not isinstance(left, list) or not isinstance(right, list) or not left or left == right:
        return False
    if not all(isinstance(r,dict) and isinstance(r.get("subject"),str)
               and "\x1f" not in r["subject"] for r in [*left,*right]):
        return False
    def normalized(doc):
        return dict(doc, supplements=[dict(r,subject=subject_name(r["subject"])) for r in doc["supplements"]])
    return normalized(before) == normalized(after)


def _record(r):
    return dict(r, subject=subject_name(r["subject"]), scenes=json.loads(r["scenes"]))


def active(db,eid):
    return [_record(r) for r in db.execute(
        "SELECT * FROM production_supplement WHERE episode_id=? AND state IN ('confirmed','proposed') ORDER BY rowid",(eid,))]


def fact(item):
    """The statement and its scope belong together. The wording of a reason does not identify a fact."""
    return (subject_name(item.get("subject")), item.get("statement"), tuple(sorted(set(item["scenes"]))))


def registry_item(item):
    """Keep incomplete legacy claims pending without inventing a subject, fact or scope."""
    if not isinstance(item, dict):
        item = {"statement": item} if isinstance(item, str) else {}
    def text(key):
        return item[key] if isinstance(item.get(key), str) else ""
    scenes = item.get("scenes")
    if not isinstance(scenes, list) or not all(isinstance(s, str) for s in scenes):
        scenes = []
    return dict(subject=subject_name(text("subject")), statement=text("statement"),
                scenes=scenes, reason=text("reason"))


def prepare_draft(updates):
    rows = updates.get("supplements")
    if not isinstance(rows, list):
        return
    kept = []
    for item in rows:
        if isinstance(item, dict) and isinstance(item.get("subject"), str):
            item = dict(item, subject=re.sub(r"\s*\.\s*", ".", item["subject"].strip()))
        if item not in kept:
            kept.append(item)
    updates["supplements"] = kept


def overlaps(existing, item):
    return (subject_name(existing["subject"]) == subject_name(item.get("subject"))
            and existing["statement"] != item.get("statement")
            and not set(existing["scenes"]).isdisjoint(item.get("scenes", [])))


def ruling(db, eid, version_id, existing, item):
    if not version_id:
        return None
    for r in db.execute("""SELECT detail FROM ai_decision
           WHERE episode_id=? AND kind='confirm_supplement' AND reverted_at IS NULL
           AND json_extract(detail,'$.versionId')=? ORDER BY rowid DESC""",
           (eid,version_id)):
        detail = json.loads(r[0])
        if not detail.get("judgment"):
            continue
        pair = (fact(detail["existing"]), fact(detail["new"]))
        if pair == (fact(existing), fact(item)) or (
                detail["judgment"].get("keep") == "both" and pair == (fact(item), fact(existing))):
            return detail["judgment"]
    return None


def entries(db,eid,scenes=None):
    values=[{k:r[k] for k in ("code","subject","statement","scenes","reason","state")} for r in active(db,eid)
            if scenes is None or scenes.intersection(r["scenes"])]
    return [dict(role="production_supplements",name="制作补充.json",text=canonical(values).decode())] if values else []


def errors(db,eid,content,check_registered=True,*,version_id=None):
    rows = content.get("supplements", [])
    if not isinstance(rows, list):
        return ["supplements 须为数组"]
    if not rows:
        return []
    known = active(db,eid)
    script = db.execute("""SELECT v.content FROM artifact a JOIN version v ON a.adopted_version_id=v.id
                         WHERE a.episode_id=? AND a.stage='script'""",(eid,)).fetchone()
    scene_rows = content.get("scenes") or (json.loads(script[0]).get("scenes") if script else [])
    scene_ids = {s.get("id") for s in scene_rows or [] if isinstance(s,dict)}
    problems = []
    for index, item in enumerate(rows, 1):
        if not isinstance(item,dict):
            problems.append(f"制作补充第 {index} 条：须填写完整条目")
            continue
        label = item.get("code") or f"第 {index} 条"
        invalid = []
        name = item.get("subject")
        if not isinstance(name,str) or not name.strip() or "\x1f" in name:
            invalid.append("涉及对象")
        if not isinstance(item.get("statement"),str) or not item["statement"].strip():
            invalid.append("说法")
        scenes = item.get("scenes")
        if not isinstance(scenes,list) or not scenes or not all(isinstance(s,str) and s.strip() for s in scenes):
            invalid.append("涉及场号")
        elif not set(scenes) <= scene_ids:
            invalid.append("本稿或采用剧本中可核对的场号")
        if invalid:
            problems.append(f"制作补充 {label}（{name or '对象未填写'}）：请补全{'、'.join(invalid)}")
            continue
        if check_registered and not any(fact(item) == fact(r) and r.get("state") == "confirmed" for r in known):
            for existing in known:
                if not overlaps(existing, item):
                    continue
                judgment = ruling(db,eid,version_id,existing,item)
                if not judgment or judgment.get("keep") != "both":
                    problems.append(f"与已登记的制作补充 {existing['code']}（{name}：{existing['statement']}）说法不同")
        known.append(dict(item,code="本稿"))
    return problems


class SupplementMixin:
    def production_supplements(self,episode_id):
        with connect(self.db_path) as db:
            return [_record(r) for r in db.execute(
                "SELECT s.*,v.display_no FROM production_supplement s LEFT JOIN version v ON s.origin_version_id=v.id WHERE s.episode_id=? ORDER BY s.rowid",(episode_id,))]

    def _insert_supplement(self,db,eid,item,stage,vid,state="proposed",replaces=None):
        code="S%02d" % (1+db.execute("SELECT count(*) FROM production_supplement WHERE episode_id=?",(eid,)).fetchone()[0])
        # The installed database has a partial unique index on (episode, subject).
        # Preserve old rows and the index. A reserved separator never reaches readers.
        subject = subject_name(item["subject"])
        if state in ("proposed", "confirmed") and db.execute(
                "SELECT 1 FROM production_supplement WHERE episode_id=? AND subject=? AND state IN ('proposed','confirmed')",
                (eid,subject)).fetchone():
            subject += "\x1f" + code
        reason = item.get("reason") if isinstance(item.get("reason"), str) else ""
        fields=(new_id(),eid,code,subject,item["statement"],dumps(item["scenes"]),reason,stage,vid,state,replaces,self.clock(),self.clock() if replaces else None)
        db.execute("INSERT INTO production_supplement VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",fields)
        return dict(id=fields[0],code=code)

    def _register_supplements(self,db,art,vid):
        content=json.loads(row(db,"SELECT content FROM version WHERE id=?",vid)["content"])
        items = content.get("supplements",[])
        if not items:
            return
        known = {fact(r) for r in active(db,art["episode_id"])}
        rejected = {fact(_record(r)) for r in db.execute(
            "SELECT * FROM production_supplement WHERE episode_id=? AND origin_version_id=? AND state='rejected'",
            (art["episode_id"],vid))}
        for raw in items if isinstance(items, list) else [items]:
            item = registry_item(raw)
            identity = fact(item)
            if identity not in known and identity not in rejected:
                self._insert_supplement(db,art["episode_id"],item,art["stage"],vid)
                known.add(identity)

    def decide_supplement(self,supplement_id,action,statement="",command_id=None):
        with transaction(self.db_path) as db:
            def run():
                r=dict(row(db,"SELECT * FROM production_supplement WHERE id=?",supplement_id))
                if r["state"] not in ("proposed","confirmed"):
                    raise Conflict("这条制作补充已失效")
                states={"confirm":"confirmed","replace":"superseded","reject":"rejected"}
                if action not in states or (action=="replace" and not statement.strip()):
                    raise Rejected("请选择确认、拒绝或填写替代说法")
                if action in ("confirm", "replace"):
                    item = _record(r)
                    if action == "replace":
                        item["statement"] = statement.strip()
                    problems = errors(db, r["episode_id"], dict(supplements=[item]), check_registered=False)
                    if problems:
                        raise Rejected("；".join(problems))
                db.execute("UPDATE production_supplement SET state=?,decided_at=? WHERE id=?",(states[action],self.clock(),r["id"]))
                result=dict(id=r["id"])
                if action=="replace":
                    result=self._insert_supplement(db,r["episode_id"],dict(r,statement=statement.strip(),scenes=json.loads(r["scenes"])),r["origin_stage"],r["origin_version_id"],"confirmed",r["id"])
                if states[action] != r["state"]:
                    self._mark_deliveries_stale(db, r["episode_id"], "制作补充 " + r["code"] + " 已变更")
                if action!="confirm":
                    stages=workflow.ORDER[workflow.ORDER.index(r["origin_stage"]):]
                    eid=r["episode_id"]
                    versions={v[0] for v in db.execute("SELECT stage FROM artifact WHERE episode_id=? AND adopted_version_id IS NOT NULL",(eid,))}
                    target=next((s for s in reversed(stages) if s in versions),None)
                    changes=[dict(target="workflow:"+target,reason="制作补充 "+r["code"]+" 已变更，须核对")] if target else []
                    self._record_impacts(db,dict(episode_id=eid,project_id=self._episode_in(db,eid)["project_id"]),changes,"supplement_change",r["id"])
                return result
            return self._command(db,command_id,"decide_supplement",[supplement_id,action,statement],run)
