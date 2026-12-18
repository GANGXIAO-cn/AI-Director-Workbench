"""Number an entire frozen generation cut. Keys in tasks, prompts and URLs never change."""
import json
import re
import sqlite3
from pathlib import Path

from .officialh3 import QUOTED_LITERAL


def index(plan):
    parts = (plan or {}).get("generationMap") or {}
    if not parts or not any(len(group) > 1 for group in parts.values()):
        return {}
    if (plan.get("videoProfile") or {}).get("format", "happywan") != "happywan":
        return {}
    rows = (plan.get("layout") or {}).get("segments") or plan.get("segments", [])
    ids = [row["id"] for row in sorted(rows, key=lambda row: row.get("order", 0))]
    if set(ids) != set(parts) or len(ids) != len(parts):
        return {}
    return {sid: f"seg-{n:02d}" for n, sid in enumerate(ids, 1)}


def task_plan(wb, db, rid):
    """The cut can be chosen at dispatch, during grouping, or on a resumed split."""
    from .videogroups import snapshot
    if not rid:
        return None
    try:
        digest = snapshot(wb,db,rid).get("plan_layout")
        if not digest:
            # A previously grouped episode has no separate grouping file.
            row = db.execute("SELECT r.manifest_relpath,r.input_hash FROM run r JOIN task t ON t.id=r.task_id "
                             "WHERE r.id=? AND t.stage='prompts'", (rid,)).fetchone()
            if not row:
                return None
            manifest, fingerprint = wb.store.load_manifest(row[0])
            if manifest.get("runId") != rid or fingerprint != row[1]:
                return {}
            digest = next((e["sha256"] for e in manifest["inputs"] if e["role"]=="plan_layout"),None)
        if not digest:
            return None
        saved = json.loads(wb.store.read_blob(digest))
        return saved if isinstance(saved,dict) else {}
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        return None
    except (OSError,ValueError,KeyError,TypeError):
        # An unreadable frozen record is not evidence for using another cut.
        return {}


def _inherited(db, child, parent):
    # A version without an assignment may inherit an unchanged set of shot windows.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='version_plan_basis'").fetchone():
        return True  # legacy indexes only have the explicit version link
    from .promptbasis import basis
    previous = basis(db,parent)
    current = basis(db,child)
    if current or previous:
        return bool(current) and current==previous
    pair = db.execute("SELECT json_extract(content,'$.segments') FROM version WHERE id IN (?,?)",
                      (child,parent)).fetchall()
    return len(pair)==2 and bool(pair[0][0]) and pair[0][0]==pair[1][0]


def for_version(wb, db, version):
    """Use this version's cut, its own effective dispatch or a proven parent."""
    seen = set()
    while version and version not in seen:
        seen.add(version)
        frozen = db.execute("SELECT value FROM app_setting WHERE key=?", ("generation-order:"+version,)).fetchone()
        row = db.execute("SELECT source_run_id,base_id FROM version WHERE id=?", (version,)).fetchone()
        plan = task_plan(wb,db,row[0]) if row and row[0] else None
        if frozen:
            try:
                stored = json.loads(frozen[0])
            except (ValueError,TypeError):
                return {}
            if not isinstance(stored,dict):
                return {}
            if plan is not None and (index(plan)!=index(stored) or
                                     plan.get("generationMap")!=stored.get("generationMap")):
                return {}
            return stored
        if plan is not None:
            return plan
        if not row or not row[1] or not _inherited(db,version,row[1]):
            break
        version = row[1]
    return {}


def for_run(wb, db, run):
    plan = task_plan(wb,db,run["id"])
    if plan is None and run["base_version_id"]:
        plan = for_version(wb,db,run["base_version_id"])
    return index(plan)


def source_index(plan):
    return {part["segment"]:gid for gid,parts in plan.get("generationMap",{}).items() for part in parts}


def rows(plan):
    return [dict(id=sid,displayId=label,sources=plan["generationMap"][sid])
            for sid,label in index(plan).items()]


def delivery_rows(root, delivery):
    dbpath = Path(root) / "workbench.sqlite"
    if not dbpath.is_file():
        return []
    with sqlite3.connect(dbpath.resolve().as_uri() + "?mode=ro", uri=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='delivery'").fetchone():
            return []
        row = db.execute("SELECT * FROM delivery WHERE id=?", (delivery,)).fetchone()
        if not row:
            return []
        fields=[c[1] for c in db.execute("PRAGMA table_info(delivery)")]
        record=dict(zip(fields,row))
        row=record["relpath"],record["scope"]
        labels={}
        if row[1]!="full" and record.get("versions"):
            from types import SimpleNamespace
            from .storage import Store
            version=json.loads(record["versions"]).get("prompts")
            if version:
                labels=index(for_version(SimpleNamespace(store=Store(Path(root))),db,version))
    if not row or not row[0]:
        return []
    path = Path(root) / row[0] / "episode.json"
    if not path.is_file():
        return []
    data = json.loads(path.read_bytes())
    rows = data.get("segments", [])
    if labels and all(r["id"] in labels for r in rows):
        return [dict(s,displayId=s.get("displayId") or labels[s["id"]]) for s in rows]
    if row[1] == "full" and not any(s.get("displayId") for s in rows):
        labels = index(dict(segments=rows, generationMap={s["id"]:s.get("sources", []) for s in rows},
                            videoProfile=data.get("videoProfile")))
        return [dict(s, displayId=labels[s["id"]]) for s in rows] if labels else rows
    return rows


POINT = re.compile(r"(?P<source>原拍摄段|来源拍摄段|原段)?\s*(?:\bseg-(\d+)(?![\w-])|第\s*(\d+|[一二三四五六七八九十])\s*段)", re.I | re.ASCII)


_SOURCE_LIST = re.compile(
    r"(?:原拍摄段|来源拍摄段|原段)\s*(?:seg-)?\d+"
    r"(?:\s*(?:、|和|及)\s*(?:seg-)?\d+(?![\d.秒帧镜]))+", re.I)


def _point_text(text):
    """Expand only a list explicitly introduced as shooting segments, never bare numbers."""
    text = QUOTED_LITERAL.sub("",text)
    text = _SOURCE_LIST.sub(lambda m:"、".join("原拍摄段 seg-"+n for n in re.findall(r"\d+",m[0])),text)
    text = re.sub(r"(原拍摄段|来源拍摄段|原段)\s*(\d+)(?!\d)",r"\1 seg-\2",text)
    return re.sub(r"(第\s*(?:\d+|[一二三四五六七八九十])\s*)条(?:视频)?",r"\1段",text)


def clauses(text):
    """Keep the role of each mention. Ignore quoted dialogue and appended task evidence."""
    text = re.split(r"\{|\[(?!Shot\s+\d+\])", QUOTED_LITERAL.sub("", text), 1, flags=re.I)[0]
    for part in re.split(r"[,，。；;\n]|(?=只(?:改|修|调)|仅(?:改|修|调))", text):
        if not part.strip():
            continue
        exclude = re.search(r"(?:不要|不用|不再|别|不)(?:修改|调整|修|改|动|变)|保持(?:原样|不变)|不动", part)
        reference = re.search(r"(?:参考|参照|对照|仿照|作为参照|仅供参考)", part)
        yield part.strip(), bool(exclude or reference)


def revision_targets(text, rows):
    named, excluded = [], []
    for clause, skip in clauses(text):
        destination = excluded if skip else named
        for item in locate(clause, rows):
            if item not in destination:
                destination.append(item)
    return named, excluded


def note_targets(text, plan):
    """A named note needs evidence from its own manuscript, even without a new storyboard."""
    groups = rows(plan)
    if groups:
        named, excluded = revision_targets(text,groups)
        if excluded and not named:
            raise ValueError("仅有参考或排除范围，尚未指定要改的备注")
        return named, excluded
    slots = (plan.get("layout") or {}).get("segments") or plan.get("segments",[])
    ids = [s["id"] for s in sorted(slots,key=lambda s:s.get("order",0))]
    named, excluded = [], []
    for part,skip in clauses(text):
        for match in POINT.finditer(_point_text(part)):
            word = match[2] or match[3]
            n = int(word) if word.isdecimal() else "一二三四五六七八九十".index(word)+1
            sid = f"seg-{n:02d}" if match[2] or match["source"] else (ids[n-1] if 1<=n<=len(ids) else None)
            if not sid or sid not in ids:
                raise ValueError("无法从原稿分组确认指定备注的原拍摄段")
            dest = excluded if skip else named
            if dict(segment=sid) not in dest:
                dest.append(dict(segment=sid))
    if excluded and not named:
        raise ValueError("仅有参考或排除范围，尚未指定要改的备注")
    return named, excluded


def notes_request(text):
    text = QUOTED_LITERAL.sub("",text)
    return bool(re.search(r"(?:只|仅)(?:修改|修正|调整|更新|改|修|写|补)[^，。；?？\n]{0,40}备注", text)
                and not re.search(r"(?:和|及|并|同时)(?:修改|改)?(?:正文|画面|镜头)",text))


def discussion(text):
    text = QUOTED_LITERAL.sub("",text)
    return bool(re.search(r"(?:只|仅)(?:讨论|登记|记录|提问)|先不改稿|为什么|要不要|该怎么改|如何修改|是否|能否|[?？]",text))


def direct_revision(text):
    """Uncertain conversational requests still use the existing discussion/locator."""
    if discussion(text):
        return False
    return any(not skip and re.search(r"修改|修正|调整|替换|改|重写|换成|补充", part)
               for part, skip in clauses(text))


def locate(text, rows):
    """Only director text is translated. Explicit sources retain their interval."""
    lookup = {s["displayId"]:s["id"] for s in rows if s.get("displayId")}
    if not lookup:
        return []
    sources = {p["segment"]:(s["id"],p) for s in rows for p in s.get("sources", [])}
    found = []
    for match in POINT.finditer(_point_text(text)):
        word = match[2] or match[3]
        n = int(word) if word.isdecimal() else "一二三四五六七八九十".index(word)+1
        key = f"seg-{n:02d}"
        if match["source"]:
            if key not in sources:
                raise ValueError(f"本版没有原拍摄段 {key}")
            sid, part = sources[key]
            item = dict(segment=sid, source=key, startMs=part["startMs"], endMs=part["endMs"])
        else:
            if key not in lookup:
                raise ValueError(f"本版没有生成段 {key}，可选 " + "、".join(lookup))
            item = dict(segment=lookup[key])
        if item not in found:
            found.append(item)
    return found


def feedback_scope(plan, task, text, segment_ids):
    """A classifier names 08 sources. Linked images already carry 09 keys."""
    groups = rows(plan)
    sources = source_index(plan)
    keys = set(task["segments"]) | (set(task.get("targets",[])) & (segment_ids | sources.keys()))
    if not groups:
        if keys - segment_ids:
            raise ValueError("无法从本稿确认反馈对应的生成段")
        return sorted(keys), [], []
    if task["type"] in ("prompt","other"):
        named, excluded = revision_targets(text,groups)
        if not named:
            named = [dict(segment=gid,source=part["segment"],startMs=part["startMs"],endMs=part["endMs"])
                     for gid,parts in plan["generationMap"].items() for part in parts if part["segment"] in keys]
        selected = {item["segment"] for item in named}
        if keys and not selected or selected - segment_ids:
            raise ValueError("无法从本稿确认反馈对应的原拍摄段")
        return sorted(selected), named, excluded
    selected = {sid if sid in segment_ids else sources.get(sid) for sid in keys}
    if selected - segment_ids:
        raise ValueError("无法从本稿确认关联图片对应的生成段")
    return sorted(selected), [], []


def check_cuts(before, after, windows):
    """Changes inside an interval cannot trim or retime either adjoining section."""
    for sid in {w["segment"] for w in windows}:
        limits = sorted((w["startMs"]/1000,w["endMs"]/1000) for w in windows if w["segment"]==sid)
        def outside(plan):
            result = []
            for cut in plan["cuts"]:
                if cut["segment"] != sid:
                    continue
                left = cut["start"]
                for a,b in limits:
                    if left < min(a,cut["end"]):
                        result.append((left,min(a,cut["end"]),cut["speed"]))
                    left = max(left,b)
                if left < cut["end"]:
                    result.append((left,cut["end"],cut["speed"]))
            return result
        if outside(before) != outside(after):
            raise ValueError("改动超出点名原拍摄段的时间范围")
