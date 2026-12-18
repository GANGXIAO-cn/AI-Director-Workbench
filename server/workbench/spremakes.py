"""Two-step director CSV import. Never create or modify a remake state file."""
from contextlib import ExitStack
import csv
import io
import json
import re

from . import finecutmedia, spworks
from .db import connect, transaction
from .errors import Conflict, Rejected
from .storage import file_sha256

COLUMNS = ("publisher_project", "display_code", "session_id", "file_relation", "work_uid",
           "version_uid", "published_sha256", "published_bytes", "local_sha256_at_review")


def parse(text):
    if not isinstance(text, str):
        raise Rejected("请选择导演端拉片核对表")
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")), strict=True)
    if tuple(reader.fieldnames or ()) != COLUMNS:
        raise Rejected("只接收导演端专用九列核对表")
    rows = list(reader)
    if not rows or len(rows)>500:
        raise Rejected("请检查核对表行数")
    for i, r in enumerate(rows,2):
        if (None in r or not all(r.values()) or r["publisher_project"] != spworks.PROJECT
                or not re.fullmatch(r"R[0-9]+",r["display_code"])
                or not re.fullmatch(r"rmk_[A-Za-z0-9_-]{1,60}",r["session_id"])
                or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}",r[k])
                       for k in ("work_uid","version_uid"))
                or not re.fullmatch(r"[1-9][0-9]{0,17}",r["published_bytes"])
                or any(not re.fullmatch("[a-f0-9]{64}",r[k]) for k in ("published_sha256","local_sha256_at_review"))
                or r["file_relation"] not in ("同文件","转码","不同剪辑")
                or (r["file_relation"]=="同文件") != (r["published_sha256"]==r["local_sha256_at_review"])):
            raise Rejected(f"第 {i} 行作品、版本或文件关系不符")
    for key in ("session_id","display_code","work_uid","version_uid"):
        if len({r[key] for r in rows}) != len(rows):
            raise Rejected("核对表中会话、作品或版本重复")
    return sorted(rows,key=lambda r:r["session_id"])


def metadata(folder, pid, r):
    sid = r["session_id"]
    movie = folder/"finecut"/(sid+"_成片.mp4")
    path = folder/"state.json"
    if path.resolve()!=path or movie.resolve()!=movie or not movie.is_file():
        raise Rejected("成片缺失或位置异常")
    state = json.loads(path.read_bytes())
    cut = state.get("finecut") or {}
    if (state.get("id")!=sid or state.get("projectId")!=pid or state.get("code")!=r["display_code"]
            or state.get("publishingWork") not in (None,r["work_uid"])
            or cut.get("outputVideo")!=str(movie)):
        raise Rejected("本地会话、作品号或成片不一致")
    stat = movie.stat()
    return movie, [stat.st_ino,stat.st_size,stat.st_mtime_ns,cut.get("renderedAt"),state.get("publishingWork")]


def associate(wb,pid,text,stamp=None):
    try:
        rows = parse(text)
    except csv.Error:
        raise Rejected("核对表格式错误") from None
    batch = "remakes-" + spworks.digest([r["session_id"] for r in rows])
    digest = spworks.digest(rows)
    root = wb.store.root / "remake_sessions"
    checks, errors = {}, []
    with ExitStack() as locks:
        for r in rows:
            folder = root/r["session_id"]
            try:
                movie, meta = metadata(folder,pid,r)
                if stamp and not locks.enter_context(finecutmedia.exclusive(movie.parent)):
                    raise Conflict("精剪正在进行，请稍后重新预览")
                sha = file_sha256(movie)
                if (sha!=r["local_sha256_at_review"] or not meta[1]
                        or (r["file_relation"]=="同文件" and meta[1]!=int(r["published_bytes"]))):
                    raise Rejected("本地文件已变化，请核对版本")
                checks[r["session_id"]] = meta
            except (OSError,ValueError,Rejected) as exc:
                errors.append(r["display_code"]+" · "+(str(exc) if isinstance(exc,Rejected) else "会话或成片不可读"))
        with (transaction if stamp else connect)(wb.db_path) as db:
            if not spworks.bound(db,pid):
                raise Rejected("请先核对绑定项目")
            old = db.execute("SELECT digest FROM sp_import WHERE project_id=? AND batch=?", (pid,batch)).fetchone()
            if old and old[0]!=digest:
                errors.append("已登记的同批核对表内容有变化")
            counts = {name:dict(total=0,new=0,existing=0) for name in ("sp_work","sp_edition")}
            def count(table, exists):
                counts[table]["total"] += 1
                counts[table]["existing" if exists else "new"] += 1
            details, basis, pending = [], [], []
            for r in rows:
                sid, uid, code = r["session_id"],r["work_uid"],r["display_code"]
                if sid not in checks:
                    continue
                try:
                    if metadata(root/sid,pid,r)[1]!=checks[sid]:
                        raise Conflict("核对期间成片已更新")
                except (OSError,ValueError):
                    raise Conflict("成片已变化，请重新预览") from None
                source = "remake:"+sid
                work = list(map(tuple,db.execute("""SELECT uid,source FROM sp_work
                    WHERE project_id=? AND (uid=? OR source=?) ORDER BY uid""",(pid,uid,source))))
                if work and work!=[(uid,source)]:
                    errors.append(code+" · 作品号或会话已关联其他作品")
                count("sp_work",work)
                versions = list(map(tuple,db.execute("""SELECT work,uid,digest,size FROM sp_edition
                    WHERE project_id=? AND (work=? OR uid=?) ORDER BY work,uid""",(pid,uid,r["version_uid"]))))
                basis.append([work,versions])
                editions = [(r["version_uid"],r["published_sha256"],int(r["published_bytes"]))]
                if r["file_relation"]!="同文件":
                    editions.append((None,r["local_sha256_at_review"],checks[sid][1]))
                added = 0
                for vid,sha,size in editions:
                    found = [v for v in versions if v[1]==vid or (v[0]==uid and v[2:]==(sha,size))]
                    if found and (len(found)!=1 or found[0]!=(uid,vid or found[0][1],sha,size)):
                        errors.append(code+" · 已登记的文件版本不符")
                    count("sp_edition",found)
                    if not found:
                        pending.append((uid,vid,sha,size))
                        added += 1
                details.append(dict(code=code,relation=r["file_relation"],existing=bool(work),added=added))
            fingerprint = spworks.digest([pid,digest,checks,basis,old and old[0]])
            inserted = 0
            if stamp:
                if stamp!=fingerprint or errors:
                    raise Conflict("关联或文件有变化，请重新预览")
                for r in rows:
                    spworks.identity(db,pid,"remake:"+r["session_id"],saved=r["work_uid"])
                for uid,vid,sha,size in pending:
                    if vid:
                        db.execute("INSERT INTO sp_edition VALUES(?,?,?,?,?)",(pid,uid,vid,sha,size))
                    else:
                        spworks.edition(db,pid,uid,sha,size)
                if not old:
                    db.execute("INSERT INTO sp_import VALUES(?,?,?)",(pid,batch,digest))
                inserted = len(pending)+counts["sp_work"]["new"]
            return dict(fingerprint=fingerprint,counts=counts,details=details,conflicts=errors,inserted=inserted)
