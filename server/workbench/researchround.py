"""One durable owner and one outstanding generation per research round."""
import json
from dataclasses import replace

from . import intake, topicresearch
from .db import connect, dumps, transaction
from .errors import Conflict, Rejected
from .executors.base import ExecOutcome
from .executors.chat_api import UNKNOWN_REPLY


LOCAL_TIMEOUT = "本机 Codex 选题构思超时，任务已结束。点击「继续本轮」只补未完成的选题。"


def local_timeout(reason):
    # Older Codex processes appended a standalone timeout line on exit (return code 124).
    return reason == LOCAL_TIMEOUT or (reason or "").rstrip().split("\n")[-1].strip() == "timeout"


def _expired_writer(db, store, pending):
    if pending.get("provider") != "codex" or "body" in pending or pending.get("responseId"):
        return False
    attempt, number = pending["attempt"], pending["number"]
    prior = db.execute("SELECT reason FROM free_turn WHERE attempt=? AND provider='codex' AND status='failed'",
                       (attempt,)).fetchone()
    if not prior or not local_timeout(prior[0]):
        return False
    root = store.run_dir(attempt)
    return not any(path.exists() for path in (root / f"raw-response-{number}.txt",
                   root / "work" / f"intake-{number}.json", root / "work" / f"api-dispatch-{number}.json"))


def claim(db, pid, original, turn, header, store):
    key = original.get("roundId", original["runId"]) if original else turn
    header["roundId"] = key
    if original:
        old = original["runId"]
        active = db.execute("SELECT turn,pending FROM sp_round WHERE project_id=? AND id=?", (pid,key)).fetchone()
        if active and active[0] != old:
            raise Conflict("本轮已有更新的执行记录，请查看最新进度")
        if active:
            if active[1] and _expired_writer(db, store, json.loads(active[1])):
                db.execute("UPDATE sp_round SET pending=NULL WHERE id=? AND turn=?", (key,old))
            db.execute("UPDATE sp_round SET turn=? WHERE id=?", (turn,key))
        previous = (records(db,pid,old) if original.get("researchFormat")==2
                    else topicresearch.completed_cards(db,pid,old))
        if previous:
            db.execute("INSERT INTO sp_research_progress VALUES(?,?,?)",(pid,turn,dumps(previous)))
    db.execute("INSERT OR IGNORE INTO sp_round(project_id,id,turn) VALUES(?,?,?)",(pid,key,turn))


def active(db,turn,attempt):
    return db.execute("SELECT 1 FROM free_turn WHERE id=? AND attempt=? AND status='running'",
                      (turn,attempt)).fetchone()


def progress(wb,pid,turn):
    with connect(wb.db_path) as db:
        return topicresearch.completed_cards(db,pid,turn)


def records(db,pid,turn):
    row = db.execute("SELECT cards FROM sp_research_progress WHERE project_id=? AND turn=?", (pid,turn)).fetchone()
    return json.loads(row[0]) if row else []


def generate(wb,manifest,turn,request,dispatch,citations,sources,history,completed,count,batch=None):
    """Store the response before validating. Retry retrieves it using its original identity."""
    pid, key = manifest["projectId"], manifest.get("roundId",turn)
    for number in (1,2):
        with transaction(wb.db_path) as db:
            if not active(db,turn,request.run_id):
                raise Conflict("本次研究已停止")
            db.execute("INSERT OR IGNORE INTO sp_round(project_id,id,turn) VALUES(?,?,?)",(pid,key,turn))
            row = db.execute("SELECT pending FROM sp_round WHERE project_id=? AND id=? AND turn=?",
                             (pid,key,turn)).fetchone()
            if not row:
                raise Conflict("本轮已由其他执行记录接续")
            pending = json.loads(row[0]) if row[0] else None
            if pending and batch and pending.get("number")==2:
                # Consuming a late supplement still uses the original supplement slot.
                number = 2

        if pending:
            if "body" in pending:
                out = ExecOutcome(True,structured=pending["body"])
            else:
                old = pending["attempt"]
                original = replace(request,run_id=old,attempt=pending["number"],workdir=wb.store.run_dir(old)/"work")
                out = intake.recover(wb,original)
                if not out:
                    raise Conflict(UNKNOWN_REPLY)
        else:
            out = dispatch(request)
        if not out.ok:
            if not pending and out.error_class == "timeout":
                with connect(wb.db_path) as db:
                    current = db.execute("SELECT pending FROM sp_round WHERE id=? AND turn=?", (key,turn)).fetchone()
                saved = json.loads(current[0]) if current and current[0] else {}
                if saved.get("provider") == "codex" and local_timeout(out.diagnostic or "timeout"):
                    out = replace(out, diagnostic=LOCAL_TIMEOUT)
                else:
                    out = replace(out, diagnostic="选题构思请求超时，尚未确认结果。请沿原连接核对。")
            if out.error_class not in ("submission_unknown","pending","timeout","network","unknown"):
                with transaction(wb.db_path) as db:
                    db.execute("UPDATE sp_round SET pending=NULL WHERE id=? AND turn=?",(key,turn))
            return out, None
        with transaction(wb.db_path) as db:
            # A stopped request may return after the director has reopened the round.
            receipt = db.execute("SELECT pending FROM sp_round WHERE id=?", (key,)).fetchone()
            if not receipt or not receipt[0]:
                raise Conflict("本轮已由其他执行记录接续")
            saved = json.loads(receipt[0])
            expected = (pending["attempt"],pending["number"]) if pending else (request.run_id,number)
            if (saved["attempt"], saved["number"]) != expected:
                raise Conflict("本轮已由其他执行记录接续")
            saved["body"] = out.structured
            db.execute("""UPDATE sp_round SET pending=? WHERE id=? AND json_extract(pending,'$.attempt')=?
                       AND json_extract(pending,'$.number')=?""",(dumps(saved),key,saved["attempt"],saved["number"]))
            stopped = not active(db,turn,request.run_id)
        # Commit the late receipt before reporting a stop to the caller.
        if stopped:
            raise Conflict("本次研究已停止，已保留返回结果")
        try:
            if batch:
                batch.collect(out.structured, saved["sent"])
                count = batch.total - len(completed)
            else:
                raw = out.structured.get("candidates") if isinstance(out.structured,dict) else None
                if not isinstance(raw,list) or len(raw)>count:
                    raise Rejected("候选卡数量或格式不符")
                topicresearch.research_reply(out.structured,citations,len(raw),sources)
                raw = topicresearch.distinct_cards(completed+raw,[])[len(completed):]
                raw = topicresearch.distinct_cards(raw,history)
                valid = json.loads(topicresearch.research_reply(dict(candidates=raw),citations,len(raw),sources))
                completed = completed+valid
                count -= len(valid)
        except (Rejected,ValueError,TypeError):
            with transaction(wb.db_path) as db:
                db.execute("UPDATE sp_round SET pending=NULL WHERE id=? AND turn=?",(key,turn))
            raise
        with transaction(wb.db_path) as db:
            if not active(db,turn,request.run_id):
                raise Conflict("本次研究已停止")
            db.execute("UPDATE sp_round SET pending=NULL WHERE id=? AND turn=?",(key,turn))
            progress_cards = completed + (batch.repairs if batch else [])
            if batch and batch.repairs:
                issues = [dict(position=r["position"],error=r["error"]) for r in batch.repairs]
                db.execute("UPDATE sp_round SET search=json_set(search,'$.repairs',json(?)) WHERE id=? AND turn=?",
                           (dumps(issues),key,turn))
            if progress_cards:
                db.execute("INSERT OR REPLACE INTO sp_research_progress VALUES(?,?,?)",(pid,turn,dumps(progress_cards)))
        if not count:
            return out,dumps(completed)
        if number == 2:
            if batch and batch.repairs:
                raise Rejected("已保留有效卡片。" + "、".join(f"第{r['position']}张：{r['error']}" for r in batch.repairs))
            raise Rejected("补充的选题仍有重复或缺少，已保留有效卡片")
        if batch:
            request = replace(request,attempt=2)
            continue
        avoid = [{k:c[k] for k in ("title","premise")} for c in completed]
        request = replace(request,attempt=2,schema=topicresearch.result_schema(count,sources),
                          prompt=request.prompt+f"\n本次为补充，已有 {len(completed)} 个选题，只返回另外 {count} 个。避开这些标题和故事："+dumps(avoid))
