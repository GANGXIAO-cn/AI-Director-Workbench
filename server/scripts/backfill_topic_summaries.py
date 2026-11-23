"""Install reviewed summaries once without starting production or changing old topics."""
import argparse
import json
from pathlib import Path

from workbench.db import SCHEMA, connect, transaction
from workbench.topicsummary import MAX_SUMMARY, comparison_topics, save, source


def backfill(data, project_id, supplied, apply=False):
    path = Path(data) / "workbench.sqlite"
    with connect(path) as db:
        topics = comparison_topics(db, project_id)
        has_table = db.execute("SELECT 1 FROM sqlite_master WHERE name='topic_summary'").fetchone()
        existing = dict(db.execute("SELECT topic_code,summary FROM topic_summary WHERE project_id=?", (project_id,))) if has_table else {}
    pending = {}
    for topic in topics:
        code = topic["code"]
        if code in existing:
            continue
        summary = supplied.get(code)
        if summary is None:
            concise = "\n".join(dict.fromkeys(v.strip() for v in source(topic).values() if v.strip()))
            if len(concise) <= 200:
                summary = concise
        if not isinstance(summary, str) or not summary.strip() or len(summary.strip()) > MAX_SUMMARY:
            raise ValueError(f"{code} 尚缺可用摘要；本次未写入")
        pending[code] = summary.strip()
    if apply:
        with transaction(path) as db:
            db.execute(next(s for s in SCHEMA.split(';') if 'CREATE TABLE IF NOT EXISTS topic_summary(' in s))
            allowed = {t['code'] for t in comparison_topics(db, project_id)}
            for code, summary in pending.items():
                if code in allowed:
                    save(db, project_id, code, summary)
    before = sum(len(v) for t in topics for v in source(t).values())
    after = sum(len(existing.get(t['code']) or pending[t['code']]) for t in topics)
    return dict(eligible=len(topics), existing=sum(t['code'] in existing for t in topics),
                prepared=len(pending), applied=apply, originalChars=before, summaryChars=after)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--data', required=True)
    parser.add_argument('--project', required=True)
    parser.add_argument('--summaries', type=Path, required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    print(json.dumps(backfill(args.data, args.project, json.loads(args.summaries.read_text()), args.apply), ensure_ascii=False))
