"""Project cards. Page the index before reading story text, plans and artwork."""
import re

from . import completion
from .errors import Rejected, loads, row


def validate(page, page_size, search, status, sort):
    if (type(page) is not int or page < 1 or type(page_size) is not int or page_size not in (20, 50, 100)
            or not isinstance(search, str) or status not in ("all", "producing", "finished", "archived")
            or sort not in ("newest", "oldest", "code_asc", "code_desc")):
        raise Rejected("请检查剧集页码、每页数量、筛选和排序方式")


def code_key(code):
    # Split the text first so a number in an imported title cannot change its prefix.
    return tuple(int(part) if i % 2 else part for i, part in enumerate(re.split(r"(\d+)", code.casefold())))


def matches(code, title, search):
    needle = search.strip().casefold()
    folded = code.casefold()
    if not needle or needle in folded or needle in (title or "").casefold():
        return True
    number = re.fullmatch(r"([er]?)(\d+)", needle)
    episode = re.fullmatch(r"([er])(\d+)", folded)
    return bool(number and episode and number[1] in ("", episode[1])
                and number[2].lstrip("0") == episode[2].lstrip("0"))


def project_header(db, project_id):
    project = loads(row(db, "SELECT id,name,spec_preset FROM project WHERE id=?", project_id), "spec_preset")
    project["reservedEpisodeCodes"] = [r[0] for r in db.execute(
        "SELECT display_code FROM episode WHERE project_id=?", (project_id,))]
    return project


def home_overview(wb, db, project_id):
    """Home needs an ordered list for 'continue previous' and the delivery picker."""
    project = project_header(db, project_id)
    episodes = [dict(r) for r in db.execute(
        "SELECT e.id,e.display_code,e.title,e.state,e.created_at,k.id AS kickoff_id FROM active_episodes e "
        "LEFT JOIN kickoff k ON k.episode_id=e.id WHERE e.project_id=?", (project_id,))]
    for ep in episodes:
        if not ep["title"] and ep["kickoff_id"]:
            prog = completion.episode_progress(wb, db, ep["id"])
            ep["label"] = completion.episode_status_badge(db, ep["id"], ep["kickoff_id"], prog)[0]
    episodes.sort(key=lambda ep: code_key(ep["display_code"]))
    return dict(project=project, episodes=episodes)


def running(wb, db, eid, prog):
    """Use the same check for the icon and the write, including active final renders."""
    if completion.episode_running_info(wb, db, eid, prog)[0]:
        return True
    if not prog["currentDeliveries"]:
        return False
    if prog["runState"] not in ("paused", "cancelled") and db.execute(
        "SELECT 1 FROM film_start WHERE episode_id=? AND publish=? AND state IN ('待开工','等待自动重试')",
        (eid, prog["adopted"].get("publish")),
    ).fetchone():
        return True
    from .filmedit import status
    return any(status(wb.store.root / "video-production" / did / "finecut").get("state") == "渲染中"
               for did in prog["currentDeliveries"])


def episode_page(wb, db, project_id, page, page_size, search, status, sort):
    validate(page, page_size, search, status, sort)
    project = project_header(db, project_id)
    settings = wb._settings(db, project_id)[1]
    required = sum(1 for s in settings if s["strength"] == "required")
    index = db.execute("""
        SELECT e.id,e.display_code,e.title,e.created_at,k.id AS kickoff_id,coalesce(a.archived,0) AS archived
        FROM episode e LEFT JOIN kickoff k ON k.episode_id=e.id
        LEFT JOIN episode_archive a ON a.episode_id=e.id
        WHERE e.project_id=? AND NOT EXISTS (SELECT 1 FROM project_archive p WHERE p.project_id=e.project_id AND p.archived)
        ORDER BY e.created_at DESC,e.rowid DESC
    """, (project_id,)).fetchall()
    # Text delivery alone never proves a completed film. Narrow to possible films,
    # then use the same version, media and review checks as the individual card.
    candidates = set()
    if (wb.store.root / "video-production" / "queue.sqlite").is_file():
        candidates = {r[0] for r in db.execute(
            "SELECT d.episode_id FROM delivery d JOIN episode e ON e.id=d.episode_id "
            "WHERE e.project_id=? AND d.scope='full' AND d.state='deliverable'", (project_id,))}
    candidates.update(r[0] for r in db.execute(
        "SELECT c.episode_id FROM director_movie_choice c JOIN episode e ON e.id=c.episode_id "
        "WHERE e.project_id=?", (project_id,)))
    progress = {}

    def progress_for(eid):
        if eid not in progress:
            progress[eid] = completion.episode_progress(wb, db, eid)
        return progress[eid]

    counts = dict(all=0, producing=0, finished=0, archived=0)
    selected = []
    active = None
    for ep in index:
        eid = ep["id"]
        group = None
        if ep["archived"]:
            group = "archived"
        else:
            counts["all"] += 1
            if ep["kickoff_id"]:
                group = "finished" if eid in candidates and progress_for(eid)["allCompleted"] else "producing"
                if group == "producing" and active is None:
                    active = dict(id=eid, display_code=ep["display_code"], currentStage=progress_for(eid)["currentStage"])
        if group:
            counts[group] += 1
        if (status == group or (status == "all" and not ep["archived"])) and matches(ep["display_code"], ep["title"], search):
            selected.append(ep)

    if sort == "oldest":
        selected.reverse()
    elif sort in ("code_asc", "code_desc"):
        selected.sort(key=lambda ep: code_key(ep["display_code"]), reverse=sort == "code_desc")
    total = len(selected)
    page = min(page, max(1, (total + page_size - 1) // page_size))
    from .spfeedback import received_sources
    received = received_sources(db, project_id)
    out = []
    for item in selected[(page - 1) * page_size:page * page_size]:
        eid = item["id"]
        ep = loads(row(db, "SELECT * FROM episode WHERE id=?", eid), "leftover_facts")
        ep["kickoff_id"] = item["kickoff_id"]
        prog = progress_for(eid)
        card = wb._project_episode_card(db, ep, prog)
        card.update(receivedFeedback="episode:"+eid in received, archived=bool(item["archived"]), running=running(wb, db, eid, prog))
        out.append(card)
    return dict(project=project, episodes=out, counts=counts, activeEpisode=active, page=page, total=total,
                settings=dict(total=len(settings), required=required, variable=len(settings)-required))
