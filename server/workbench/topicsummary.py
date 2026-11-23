"""Write-once topic summaries shared by all model transports."""
from dataclasses import replace
import json

from jsonschema import Draft202012Validator

from .db import connect, dumps, transaction
from .prompts import prompt_from
from .storage import canonical, sha256_bytes

MAX_SUMMARY = 260
SUMMARY_FIELD = {"type": "string", "minLength": 1, "maxLength": MAX_SUMMARY}
HISTORY_PREFIXES = ("已发布作品 · ", "已拍作品 · ", "正式候选 · ")
COMPARISON_RULE = (
    "旧题仅依据查重摘要比较核心创意与主要情节走向。只有两者高度重合才判重复；"
    "题材、道具、场景、个别桥段相同，或同属一种叙事结构、同类结局，均不能单独作为重复依据。"
    "摘要未写出的细节不要推断为重复，也不要索取旧题全文。"
)
SUMMARY_GUIDANCE = (
    "为每条选题生成供以后选题查重复用的简短摘要，不创作、不评审、不判断重复。"
    "仅概括核心处境与目标、主要冲突与推进方式、大致结局或核心反转。"
    "通常100～200字，简单故事更短，不凑字数，最多260字。"
    "省略道具细节、动作过程、镜头安排和小转折；不要逐个保留关键事件。"
    "依据整条资料概括，不能只截取开头；原资料没有交代的结局不要编造。"
    "按给定键返回 summaries，每个键对应原来那一条，不能合并选题。"
)


class SummaryFailure(Exception):
    def __init__(self, outcome):
        self.outcome = outcome
        super().__init__(outcome.diagnostic or outcome.error_class or "旧题摘要暂未完成")


def source(card):
    card = dict(card)
    return {key: card.get(key, "") for key in ("premise", "mechanism", "motivation")}


def comparison_topics(db, project_id):
    """Only wanted pool entries and filmed/published works; discarded/parked never qualify."""
    return list(db.execute("""
        SELECT t.*,t.id IN (SELECT id FROM expert_filmed_topics) AS filmed,
               EXISTS(SELECT 1 FROM topic_publication p WHERE p.topic_id=t.id) AS published
        FROM topic_comparisons t LEFT JOIN topic_intent i ON i.topic_id=t.id
        WHERE t.project_id=? AND t.status NOT IN ('弃用','搁置')
          AND coalesce(i.intent,'') NOT IN ('弃用','搁置')
          AND (t.status!='已制作' OR t.id IN (SELECT id FROM expert_filmed_topics)
               OR EXISTS(SELECT 1 FROM topic_publication p WHERE p.topic_id=t.id))
        ORDER BY t.code
    """, (project_id,)))


def save(db, project_id, code, summary):
    if not isinstance(summary, str) or not summary.strip() or len(summary.strip()) > MAX_SUMMARY:
        raise ValueError("选题摘要须为不超过260字的非空文字")
    db.execute("INSERT INTO topic_summary(project_id,topic_code,summary) VALUES(?,?,?) "
               "ON CONFLICT(project_id,topic_code) DO NOTHING",
               (project_id, code, summary.strip()))


def summaries(wb, project_id, cards, request, dispatch):
    """Summarize each topic once; no content comparison or regeneration."""
    result, missing = {}, {}
    with transaction(wb.db_path) as db:
        for card in cards:
            key = card["code"]
            cached = db.execute("SELECT summary FROM topic_summary WHERE project_id=? AND topic_code=?",
                                (project_id, key)).fetchone()
            if cached:
                result[key] = cached[0]
                continue
            # Already concise records need no model call and no lossy truncation.
            concise = "\n".join(dict.fromkeys(v.strip() for v in source(card).values() if v.strip()))
            if concise and len(concise) <= 200:
                save(db, project_id, key, concise)
                result[key] = concise
            else:
                missing[key] = card
    pending = list(missing.items())
    while pending:
        batch, size = [], 0
        while pending and len(batch) < 8:
            item = pending[0]
            length = len(dumps(source(item[1])))
            if batch and size + length > 12000:
                break
            batch.append(pending.pop(0))
            size += length
        properties = {f"s{i}": SUMMARY_FIELD for i in range(len(batch))}
        schema = {"type": "object", "additionalProperties": False, "required": ["summaries"],
                  "properties": {"summaries": {"type": "object", "additionalProperties": False,
                                  "required": list(properties), "properties": properties}}}
        entries = [dict(role="summary_source", name=f"s{i}", text=dumps(source(card)))
                   for i, (_, card) in enumerate(batch)]
        batch_key = sha256_bytes(canonical([key for key, _ in batch]))[:20]
        work = request.workdir / ("topic-summary-" + batch_key) / "work"
        work.mkdir(parents=True, exist_ok=True)
        outcome = dispatch(replace(request, purpose="topic_summary", kind="topic_summary",
                                   prompt=prompt_from(entries, SUMMARY_GUIDANCE, "topic_summary"),
                                   schema=schema, session_mode="ephemeral", images=[], workdir=work, attempt=1))
        if not outcome.ok:
            raise SummaryFailure(outcome)
        if not Draft202012Validator(schema).is_valid(outcome.structured):
            raise ValueError("旧题摘要回包缺项或篇幅不符，请重试；已完成的摘要会复用")
        with transaction(wb.db_path) as db:
            for i, (key, card) in enumerate(batch):
                summary = outcome.structured["summaries"][f"s{i}"]
                save(db, project_id, key, summary)
                result[key] = summary.strip()
    return [result[card["code"]] for card in cards]


def filter_history(wb, project_id, entries):
    with connect(wb.db_path) as db:
        allowed = {t["code"] for t in comparison_topics(db, project_id)}
    return [e for e in entries if not (e["role"] == "research_source" and e["name"].startswith(HISTORY_PREFIXES))
            or e["name"].split(" · ", 1)[1] in allowed]


def research_entries(wb, project_id, entries, request, dispatch):
    """Convert frozen history, including requests queued before this change, before dispatch."""
    old = [e for e in entries if e["role"] == "research_source" and e["name"].startswith(HISTORY_PREFIXES)]
    cards = [dict(json.loads(e["text"]), code=e["name"].split(" · ", 1)[1]) for e in old]
    compact = summaries(wb, project_id, cards, request, dispatch)
    replacements = {id(e): dict(role="topic_history", name=e["name"], text=summary)
                    for e, summary in zip(old, compact)}
    return [replacements.get(id(e), e) for e in entries]
