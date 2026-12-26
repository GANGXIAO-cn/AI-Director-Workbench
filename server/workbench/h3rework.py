"""Apply stage-local review decisions to the actual H3 shot prose."""
from collections import Counter
import json
import re

from jsonschema import ValidationError, validate

from .executors.base import supports_images, ExecRequest
from .officialh3 import QUOTED_LITERAL, has_unquoted_chinese
from .readable import WINDOW
from . import fixedvideo, videochannels, videoformats, reworkwindows
from .storage import canonical, sha256_bytes, write_atomic


def shot_ranges(text):
    if text.startswith(videoformats.HAPPY_HEADER):
        ranges = {}
        for number, _, _, a, b in videoformats.window_spans(text):
            ranges[number] = (ranges.get(number,(a,b))[0], b)
        return ranges
    official = text.startswith("subject_definitions:")
    if official:
        start, ends = "detailed_description:", ("overall_soundscape:", "non_diegetic_music:")
        marker = r"^\[Shot (\d+)\]"
    else:
        start, end = ("【镜头与动作】", "【声音与文字】") if "【镜头与动作】" in text else ("镜头描述：", "运镜边界：")
        ends = (end,)
        marker = "^" + WINDOW.pattern
    if start not in text:
        raise ValueError(f"本段提示词缺少镜头正文标题 {start}")
    left = text.index(start) + len(start)
    positions = [pos for marker_end in ends if (pos := text.find(marker_end, left)) != -1]
    right = min(positions) if positions else len(text)
    marks = list(re.finditer(marker, text[left:right], re.M))
    if not marks:
        raise ValueError("原稿没有可对应的镜头")
    ranges = {}
    for i, mark in enumerate(marks):
        number = int(mark[1]) if official else i + 1
        stop = left + marks[i + 1].start() if i + 1 < len(marks) else right
        if number in ranges:
            raise ValueError(f"提示词镜头编号重复：{number}")
        if official and number != i + 1:
            raise ValueError(f"本段按播放顺序应为第 {i + 1} 镜，实收第 {number} 镜")
        if not text[left + mark.end():stop].strip():
            raise ValueError(f"提示词第 {number} 镜缺少正文")
        ranges[number] = (left + mark.end(), stop)
    return ranges


def displaced_links(text, bindings):
    """Find removable H3 source clauses, never rewrite a subject or a shot.

    A slot may have been replaced with another view of the same subject.
    Disjoint shot scopes are the only automatic case. Retention still identifies
    the old scope when the writer has replaced a subject tag with descriptive prose.
    """
    slots = {b["slot"] for b in bindings if b.get("replaced")}
    if not slots or not text.startswith("subject_definitions:"):
        return {}
    header = text.split("detailed_description:", 1)[0]
    definitions = re.split(r"(?m)^(?:summary|retention_analysis):", header, 1)[0]
    shots = {n: QUOTED_LITERAL.sub("", text[a:b]) for n, (a, b) in shot_ranges(text).items()}
    links = {}
    for line in re.finditer(r"^(<Subject \d+>)[^\n]+", definitions, re.M):
        subject = line[1]
        clause = re.search(r" from <Picture (\d+)>(?=[,.;:]|\s*$)", line[0])
        if not clause or line[0].count("<Picture ") != 1 or int(clause[1]) not in slots:
            continue
        if clause[0] not in QUOTED_LITERAL.sub("", line[0]) or definitions.count(subject) != 1:
            continue
        picture = f"<Picture {clause[1]}>"
        used = {n for n, body in shots.items() if picture in body}
        if not used:
            continue
        appears = {n for n, body in shots.items() if subject in body}
        for entry in re.findall(rf"^{re.escape(subject)} \(appears in ([^)]+)\)", header, re.M):
            appears.update(int(n) for n in re.findall(r"\[Shot (\d+)\]", entry))
        span = (line.start() + clause.start(), line.start() + clause.end())
        links[f"{subject} from {picture}"] = (span, bool(appears and appears <= shots.keys() and appears.isdisjoint(used)))
    return links


def _h3_frames(text, bindings):
    """Preserve existing subject numbers. Added stills have no independent character identity."""
    frames = sorted((b for b in bindings if b.get("frameTemplate")), key=lambda b:b["slot"])
    if not frames or not text.startswith("subject_definitions:"):
        return text
    intro, marker, body = text.partition("\nsummary:")
    if not marker:
        raise ValueError("缺少 H3 主体定义后的摘要")
    lines = intro.split("\n")
    windows = frame_windows(text)
    picture = re.compile(r"^(?:(<Subject \d+> from ))?<Picture (\d+)>:")
    for binding in frames:
        slot = binding["slot"]
        tag = f"<Picture {slot}>"
        shots = [str(n) for n, a, b in windows if tag in official_tokens(text[a:b])]
        if not shots:
            raise ValueError("逐镜正文缺少承接图 " + tag + " 的用途")
        prior = next(((i, m) for i, row in enumerate(lines)
                      if (m := picture.match(row)) and int(m[2]) == slot), None)
        prefix = ""
        if prior:
            lines.pop(prior[0])
            prefix = prior[1][1] or ""
        positions = [(i, int(m[2])) for i, row in enumerate(lines) if (m := picture.match(row))]
        offset = next((i for i, n in positions if n > slot), positions[-1][0]+1 if positions else 1)
        lines.insert(offset, prefix + videoformats.frame_line(binding, tag, shots))
    return "\n".join(lines) + marker + body


def sync_replaced_refs(text, bindings, *, detach=()):
    if text.startswith(videoformats.HAPPY_HEADER):
        return videoformats.sync_frames(text, bindings)
    links = displaced_links(text, bindings)
    if set(detach) - links.keys():
        raise ValueError("只能解除本段已换图且仍在镜头中使用的主体引用")
    spans = [span for key, (span, displaced) in links.items() if displaced or key in detach]
    for a, b in sorted(spans, reverse=True):
        text = text[:a] + text[b:]
    return _h3_frames(text, bindings)


review_prefix = re.compile(r"^(?:\[Shot \d+\]\s*)+")


class WriterRevisionError(ValueError):
    """The writer must correct its reply before this round can be submitted."""


class ManualFrameRetryError(WriterRevisionError):
    """A requested extra correction failed after the normal recheck already ran."""


def authorize_frame_retry(directory):
    """Cover only failures already present on this segment when the director clicked."""
    revisions = directory / "prompt-revisions"
    failures = {}
    for path in revisions.glob("*/frame-correction.json"):
        if not (path.parent / "edits.json").is_file():
            raw = path.read_bytes()
            if json.loads(raw).get("failed"):
                failures[path.parent.name] = sha256_bytes(raw)
    if failures:
        # The active input is known only after binding the frames in prepare().
        write_atomic(revisions / "frame-retry.json", canonical(failures))


def shot_window_mapping(source, windows):
    # Review numbers follow the frozen board array. H3 numbers follow playback order.
    numbers = list(shot_ranges(source))
    ordered = sorted(enumerate(windows, 1), key=lambda pair: pair[1].get("order", 0))
    mapping = {}
    group = -1
    for index, window in ordered:
        if len(numbers) == len(windows) or group < 0 or window.get("continuation") != "same":
            group += 1
        if group >= len(numbers):
            raise ValueError("交付提示词的镜头与分镜窗口无法对应")
        mapping[index] = numbers[group]
    if group + 1 != len(numbers):
        raise ValueError("交付提示词的镜头与分镜窗口无法对应")
    return mapping


def writer_changes(source, windows, changes):
    mapping = shot_window_mapping(source, windows)
    result = []
    for change in changes:
        prefix = review_prefix.match(change)
        if not prefix:
            result.append(change)
            continue
        indices = [int(n) for n in re.findall(r"\d+", prefix[0])]
        if not all(i in mapping for i in indices):
            raise ValueError("审片点名的镜号不在本段采用分镜内")
        if all(i == mapping[i] and list(mapping.values()).count(i) == 1 for i in indices):
            result.append(change)
            continue
        targets = " ".join(f"[Shot {n}]" for n in dict.fromkeys(mapping[i] for i in indices))
        links = "、".join(f"{windows[i-1]['id']} 对应提示词第 {mapping[i]} 镜" for i in indices)
        result.append(f"{targets} 依照交付分镜对应关系：{links}。只修点名窗口的动作，保留同镜其余内容。原审片意见：" + change[prefix.end():])
    return result


def literal_text(content):
    return QUOTED_LITERAL.findall(content) + re.findall(r"<d>.*?</d>", content)


# Only unambiguous, adjacent prop names can justify a change of mention order.
# Unknown constructions, speech, lyrics and repeated labels stay ordered.
_PROP = r"(sign|map|poster|label|banner|billboard|badge|ticket|box|crate|card|placard|sticker|shirt|bottle|menu)"
_AFTER = re.compile(r"^[ \t]+" + _PROP + r"\b", re.I)
_BEFORE = re.compile(r"\b" + _PROP + r"[ \t]+(?:reads|says|marked|labeled|labelled|bearing)[ \t]*$", re.I)
_SPEAKER = re.compile(r"(\(S\d+\)|<Subject \d+>|\b[A-Z][A-Z0-9_]+)\s+"
                      r"(?:says|asks|sings|whispers|shouts|replies|yells|calls)\s*[:,]?\s*$")


def _owners(text):
    for match in QUOTED_LITERAL.finditer(text):
        prefix = text[:match.start()]
        speaker = _SPEAKER.search(prefix)
        noun = _BEFORE.search(prefix) or _AFTER.match(text[match.end():])
        owner = noun[1].lower() if noun else None
        yield (match[0], speaker[1] if speaker else owner)


def literal_error(before, after, *, allow_props=False):
    old, new = literal_text(before), literal_text(after)
    if old == new and (not allow_props or not old):
        return ""
    removed, added = Counter(old) - Counter(new), Counter(new) - Counter(old)
    if removed or added:
        return "，".join([*(f"缺少 {s} ×{n}" for s, n in removed.items()),
                          *(f"{'重复' if s in old else '新增'} {s} ×{n}" for s, n in added.items())])
    left, right = list(_owners(before)), list(_owners(after))
    if old == new:
        for (word, noun), (_, target) in zip(left, right):
            if noun and noun != target:
                return f"{word} 原属 {noun}，请保留原说话人或所属道具"
        return ""
    if allow_props and Counter(left) == Counter(right):
        # A spoken line elsewhere in the same window must stay at its own
        # position. Only uniquely identified props may trade positions.
        owners = Counter(owner for _, owner in left)
        words = Counter(old)
        if all(a == b or (a[1] and re.fullmatch(_PROP, a[1])
                          and owners[a[1]] == words[a[0]] == 1)
               for a, b in zip(left, right)) and old[len(left):] == new[len(right):]:
            return ""
    i = next(i for i, (a, b) in enumerate(zip(old, new)) if a != b)
    return f"第 {i+1} 处应为 {old[i]}，收到 {new[i]}。保留原顺序和所属道具"


def _find_unique_shot_span(shot_text, old_snippet):
    if not isinstance(old_snippet,str) or not old_snippet.strip():return None
    count=shot_text.count(old_snippet)
    if count==1:
        start=shot_text.index(old_snippet)
        return start,start+len(old_snippet)
    if count>1:return None
    def token_pattern(token):
        return ''.join('["“”]' if c in '"“”' else "['‘’]" if c in "'‘’" else re.escape(c) for c in token)
    matches=list(re.finditer(r'\s+'.join(token_pattern(t) for t in old_snippet.split()),shot_text))
    return matches[0].span() if len(matches)==1 else None


def apply_shot_edits(text, edits, notes=(), slots=(), *, bounds=None, revised_quotes=None):
    ranges = shot_ranges(text)
    original = text
    happy = text.startswith(videoformats.HAPPY_HEADER)
    media = set(videoformats.media_labels(text)) | {f"Image {n}" for n in slots} if happy else set()
    replacements = []
    refs = set(re.findall(r"<(?:Picture|Subject|Video|Audio) \d+>", text))
    refs.update(f"<Picture {n}>" for n in slots)
    markers = []
    for edit in edits:
        labels = list(dict.fromkeys(re.findall(r"\[Shot \d+\]", edit["after"])))
        if labels:
            markers.append(f"第 {edit['shot']} 镜含 {'、'.join(labels)}")
    if markers:
        raise ValueError("镜头正文引用了镜号：" + "；".join(markers) + "。承接应写为本镜可见的动作或状态。")
    for edit in edits:
        if edit["shot"] not in ranges:
            raise ValueError("改写指定的镜头不存在")
        a, b = ranges[edit["shot"]]
        old, new = edit["before"], edit["after"]
        span = _find_unique_shot_span(text[a:b], old)
        if (
            not old.strip()
            or not new.strip()
            or new.strip() == old.strip()
            or span is None
        ):
            raise ValueError("修改必须对应镜头内唯一的原句和新的画面描述")
        if re.search(r"[\r\n]", new):
            raise ValueError(f"第 {edit['shot']} 镜的新正文含换行，镜头局部替换需要单段文字")
        if happy:
            if set(videoformats.media_labels(new)) - media or re.search(r"<(?:Picture|Video|Subject|Audio) \d+>",new):
                raise ValueError("改句只能使用实际绑定的 Image、Video、Audio 编号")
            error = literal_error(text[a+span[0]:a+span[1]], new, allow_props=True)
            if error:
                raise ValueError(f"第 {edit['shot']} 镜须保留原对白、歌词及画面文字：{error}")
        if (happy or text.startswith("subject_definitions:")) and has_unquoted_chinese(new):
            raise ValueError(f"第 {edit['shot']} 镜的英文正文含引文以外的中文")
        if (
            any(n and n.strip() in new for n in notes)
            or re.search(
                r"\b(?:reviewer|review feedback|previous (?:attempt|version)|(?:replace|revise|rewrite|fix) (?:only |the |this )*(?:shot|prompt|sentence))\b",
                new,
                re.I,
            )
        ):
            raise ValueError(f"第 {edit['shot']} 镜的正文含审片意见或修改指令")
        if set(re.findall(r"<(?:Picture|Subject|Video|Audio) \d+>", new)) - refs:
            raise ValueError("修改引用了未绑定的素材")
        if re.findall(r"\b\d\d:\d\d(?:\.\d+)?\b", text[a+span[0]:a+span[1]]) != re.findall(
            r"\b\d\d:\d\d(?:\.\d+)?\b", new
        ):
            raise ValueError(f"第 {edit['shot']} 镜局部返工不能改变既有镜头时间码。after 逐字保留 before 中的时间码，原句没有就不要新增。")
        new = fixedvideo.revision(text, new)
        if new.strip() == text[a+span[0]:a+span[1]].strip():
            raise ValueError("修改必须对应镜头内唯一的原句和新的画面描述")
        replacements.append((a + span[0], a + span[1], new))
    for slot in slots:
        if happy:
            if not any(f"Image {slot}" in videoformats.media_labels(edit["after"]) for edit in edits):
                raise ValueError(f"修改后的镜头正文缺少承接图引用 Image {slot}")
            continue
        if not any(f"<Picture {slot}>" in edit["after"] for edit in edits):
            raise ValueError(f"修改后的镜头正文缺少承接图引用 <Picture {slot}>，请在对应镜头的 after 中写出该图号和实际画面状态")
    if not replacements:
        raise ValueError("没有落实修改的镜头")
    last = len(text)
    for a, b, new in sorted(replacements, reverse=True):
        if b > last:
            raise ValueError("同一处镜头修改重叠")
        text = text[:a] + new + text[b:]
        last = a
    missing = []
    if happy:
        videoformats.check_window_edits(original, text, [], [])
        for old, new in zip(videoformats.window_spans(original), videoformats.window_spans(text)):
            before, after = original[slice(*old[3:])], text[slice(*new[3:])]
            if before != after and (error := literal_error(before, after, allow_props=True)):
                raise ValueError(f"第 {old[0]} 镜须保留原对白、歌词及画面文字：{error}")
    revised_ranges = shot_ranges(text)
    edited = {edit["shot"] for edit in edits}
    if ranges.keys() != revised_ranges.keys() or any(
        original[slice(*ranges[n])] != text[slice(*revised_ranges[n])] for n in ranges.keys() - edited
    ):
        raise ValueError("局部返工不能改变镜头边界或未点名镜头的正文")
    for shot in sorted(edited):
        before = original[slice(*ranges[shot])]
        after = text[slice(*revised_ranges[shot])]
        if not happy and original.startswith("subject_definitions:"):
            error = literal_error(before, after, allow_props=True)
            if error:
                missing.append(f"第 {shot} 镜{error}")
            continue
        lost = Counter(literal_text(before)) - Counter(literal_text(after))
        if lost:
            missing.append(f"第 {shot} 镜缺少 " + "、".join(lost.elements()))
    if missing:
        raise ValueError("原对白或画面文字未保留：" + "；".join(missing))
    if bounds:
        updated = reworkwindows.changed_quotes(original, bounds, replacements)
        if revised_quotes is not None:
            revised_quotes[:] = updated
    return text


FIELDS = dict(
    shot={"type": "integer"}, before={"type": "string"}, after={"type": "string"}
)
SCHEMA = dict(
    type="object",
    additionalProperties=False,
    required=["edits"],
    properties={
        "edits": dict(
            type="array",
            items=dict(
                type="object",
                properties=FIELDS,
                required=list(FIELDS),
                additionalProperties=False,
            ),
        )
    },
)


def frame_uses(bindings):
    """The writer selects visible states. Slots and shot numbers stay local."""
    notes = Counter(b["note"] for b in bindings)
    uses = [b["note"] if notes[b["note"]] == 1 else
            f"{b['note']}（{b['source']}，{b.get('seconds')} 秒）" for b in bindings]
    if len(set(uses)) != len(uses):
        raise ValueError("承接用途和来源帧相同，无法区分，请核对承接决定")
    return uses


def edit_schema(bindings, *, located=False):
    fields = dict(FIELDS)
    if not located:
        fields.pop("shot")
    if bindings:
        fields["frameUses"] = dict(type="array", items=dict(type="string", enum=frame_uses(bindings)))
    return dict(type="object",required=["edits"],additionalProperties=False,properties=dict(
        edits=dict(type="array",items=dict(type="object",additionalProperties=False,
            properties=fields,required=[k for k in fields if k!="frameUses"]))))


def locate_edits(source, edits):
    if not isinstance(edits, list) or not all(isinstance(e, dict) for e in edits):
        raise ValueError("请在 edits 中逐条列出要改的原句和新句")
    ranges = shot_ranges(source)
    for item in edits:
        if "shot" in item:
            continue
        hits = [n for n,(a,b) in ranges.items() if _find_unique_shot_span(source[a:b],item.get("before"))]
        if len(hits)!=1:
            raise ValueError("返工原句未能唯一对应本段镜头")
        item["shot"]=hits[0]


def frame_windows(source):
    if source.startswith(videoformats.HAPPY_HEADER):
        return [(n, a, b) for n, _, _, a, b in videoformats.window_spans(source)]
    return [(n, a, b) for n, (a, b) in shot_ranges(source).items()]


def _frame_tags(text, happy):
    return videoformats.media_labels(text) if happy else official_tokens(text)


def check_frame_locations(source, candidate, bindings):
    """A later local repair cannot silently drop or move a continuity reference."""
    if not bindings:
        return
    happy = source.startswith(videoformats.HAPPY_HEADER)
    def positions(text):
        return [set(_frame_tags(text[a:b], happy)) for _, a, b in frame_windows(text)]
    old, new = positions(source), positions(candidate)
    for binding in bindings:
        tag = f"Image {binding['slot']}" if happy else f"<Picture {binding['slot']}>"
        if [i for i, tags in enumerate(old) if tag in tags] != [i for i, tags in enumerate(new) if tag in tags]:
            raise ValueError(f"承接图 {tag} 必须保留在原动作窗口")


def attach_frames(source, edits, bindings):
    result = [dict(e) for e in edits]
    happy = source.startswith(videoformats.HAPPY_HEADER)
    uses = frame_uses(bindings)
    windows = frame_windows(source)
    prefixes = [[] for _ in result]
    locations = []
    for e in result:
        hits = [i for i, (n, a, b) in enumerate(windows, 1)
                if n == e["shot"] and _find_unique_shot_span(source[a:b], e["before"])]
        if len(hits) != 1:
            raise ValueError(f"第 {e['shot']} 镜的承接原句须对应唯一动作窗口")
        locations.append(hits[0])
        if any(u not in uses for u in e.get("frameUses", [])):
            raise ValueError("承接用途不在本次实际取到的画面中")
    if bindings and all(b.get("targetWindows") for b in bindings):
        approved = {w for b in bindings for w in b["targetWindows"]}
        if not set(locations) <= approved:
            raise ValueError(f"承接改句超出已确认的动作窗口 {sorted(approved)}")
    for binding, use in zip(bindings, uses):
        tag = f"Image {binding['slot']}" if happy else f"<Picture {binding['slot']}>"
        allowed = binding.get("targetWindows")
        eligible = {i for i, loc in enumerate(locations) if not allowed or loc in allowed}
        explicit = {i for i, e in enumerate(result) if tag in _frame_tags(e["after"], happy)}
        selected = {i for i, e in enumerate(result) if use in e.get("frameUses", [])}
        if selected and not explicit <= selected:
            raise ValueError(f"承接图 {tag} 与所选用途冲突：{use}")
        chosen = selected or explicit
        # Legacy replies can identify one unique source, never several stills from it.
        if not chosen and sum(b["source"] == binding["source"] for b in bindings) == 1:
            chosen = {i for i, e in enumerate(result) if e.get("frameSource") == binding["source"]}
        if not chosen and len(eligible) == 1 and (len(bindings) == 1 or allowed):
            chosen = eligible
        if not chosen or not chosen <= eligible:
            raise ValueError(f"承接用途须对应实际动作：{use}。可选窗口 {allowed or '本段'}，请在对应原句选择 frameUses")
        for i in chosen - explicit:
            if binding.get("cueTemplate"):
                from .outputtemplates import fill
                prefixes[i].append(fill(binding["cueTemplate"], {"label": tag}) + " ")
            else:
                prefixes[i].append(f"Continue from {tag}. ")
    for edit, prefix in zip(result, prefixes):
        edit["after"] = "".join(prefix) + edit["after"]
    return result


def official_tokens(text):
    return re.findall(r"<Picture [0-9]+>",QUOTED_LITERAL.sub("",text))


def revision_inputs(source, changes, bindings):
    return dict(
        source=source,
        reviews=list(changes),
        frames=[{k: b[k] for k in ("slot", "note", "imageHash")} for b in bindings],
    )


def compile_revision(data, delivery, source, changes, bindings, directory, *, assignment=None, frame_paths=None,
                     revised_quotes=None):
    from .videosegment import episode_expert

    happy = source.startswith(videoformats.HAPPY_HEADER)
    def reference(n):
        return f"Image {n}" if happy else f"<Picture {n}>"
    if (not happy and assignment and assignment.get("shots") and assignment.get("allowedWindows")
            and not assignment.get("windowQuotes")):
        # A retained, pre-window continuity decision. Resolve only its missing
        # anchors on the draft actually being edited, never repeat the decision.
        quotes = reworkwindows.resolve(data, delivery, directory/"window-scope"/sha256_bytes(canonical(
            [source, assignment["allowedWindows"]])), source, assignment["shots"],
            assignment["allowedWindows"], changes, {})
        assignment = dict(assignment, windowQuotes=quotes)
    materials = revision_inputs(source, changes, bindings)
    if any(b.get("frameTemplate") for b in bindings):
        materials["frameLayout"] = [[b["frameTemplate"], b["cueTemplate"]] for b in bindings]
    # Complete workbench bindings have a source segment. Archived, unscoped
    # receipts keep their original protocol and request key.
    automatic = all(b.get("source") for b in bindings)
    if automatic and bindings:
        materials["frameSources"] = [b["source"] for b in bindings]
    if assignment is not None:
        materials["本轮返工任务"] = assignment
    key = sha256_bytes(canonical(materials))
    folder = directory / "prompt-revisions" / key
    legacy_frames = None
    if not changes and automatic and bindings:
        # Keep unresolved dispatches and valid pre-upgrade work at their original location.
        legacy_frames = folder / "edits.json"
        materials["frameUses"] = frame_uses(bindings)
        materials["targetWindows"] = [b.get("targetWindows", []) for b in bindings]
        key = sha256_bytes(canonical(materials))
        folder = directory / "prompt-revisions" / key
    record = folder / "edits.json"
    notes = [*changes, *(b["note"] for b in bindings)]
    # Continuity frames were already bound in the previous H3 request.
    slots = [] if changes else [b["slot"] for b in bindings]
    targets = {int(n) for change in changes if (prefix := review_prefix.match(change))
               for n in re.findall(r"\d+", prefix[0])}
    bounds = None
    if not happy and assignment and assignment.get("allowedWindows"):
        board = assignment.get("board") or assignment.get("shots")
        allowed = assignment["allowedWindows"]
        quotes = assignment.get("windowQuotes") or reworkwindows.evidence(
            source, board, allowed, assignment.get("diagnosis", {}))
        bounds = reworkwindows.bounds(source, board, allowed, quotes)

    def checked(edits):
        edited = {e["shot"] for e in edits}
        if targets and edited != targets:
            raise ValueError(f"只改评审点名的镜号：{sorted(targets)}。本次漏改 {sorted(targets-edited)}，多改 {sorted(edited-targets)}")
        if automatic and slots:
            edits = attach_frames(source,edits,bindings)
        revised = apply_shot_edits(source, edits, notes, slots, bounds=bounds, revised_quotes=revised_quotes)
        if changes:
            check_frame_locations(source, revised, bindings)
        for b in bindings:
            ref = reference(b["slot"])
            if happy:
                if (ref in videoformats.media_labels(videoformats.split_sections(source)[2]) and
                        ref not in videoformats.media_labels(videoformats.split_sections(revised)[2])):
                    raise ValueError("没有保留已绑定的承接图 " + ref)
                continue
            if ref in source and ref not in revised:
                raise ValueError("没有保留已绑定的承接图 " + ref)
        if happy:
            if assignment:
                videoformats.check_window_edits(source, revised, assignment.get("board") or assignment.get("shots"),
                                                 assignment.get("allowedWindows"))
            if slots:
                revised = videoformats.sync_frames(revised, bindings)
        return revised

    if record.is_file():
        edits = json.loads(record.read_bytes())["edits"]
        return checked(edits)
    if legacy_frames and legacy_frames.is_file():
        try:
            return checked(json.loads(legacy_frames.read_bytes())["edits"])
        except ValueError:
            # In particular, a source-only edit cannot distinguish two stills.
            # Leave it untouched and resolve the incomplete binding in its own scope.
            pass
    if bounds:
        legacy = dict(materials)
        legacy["本轮返工任务"] = {k: v for k, v in assignment.items() if k not in ("windowQuotes", "allowedWindows")}
        prior = directory / "prompt-revisions" / sha256_bytes(canonical(legacy)) / "edits.json"
        if prior.is_file():
            return checked(json.loads(prior.read_bytes())["edits"])
    work = folder / "work"
    if legacy_frames and not legacy_frames.is_file():
        old_work = legacy_frames.parent / "work"
        # Never bypass an unresolved request by changing the cache key.
        if old_work.is_dir() and any(old_work.glob("api-dispatch-*.json")):
            work = old_work
    work.mkdir(parents=True, exist_ok=True)
    protected = {number: words for number, (a, b) in shot_ranges(source).items()
                 if (words := literal_text(source[a:b]))}
    request = (
        "你是本集镜头提示词编辑。reviews 和 frames.note 是给你的内部意见。先确定意见指向的镜头，再把要求落实为人物、动作、道具位置和镜头结束时可见的状态。"
        "返工先对照本轮实投原句、专家指出的可见偏差和原因。按改法解决问题，优先简化冲突动作、明确先后与落点。"
        "previousTakes 只记录过去的尝试，不能扩大本轮范围。已写清却未拍出的动作要换可执行的表达，不能只加长或反复强调。"
        "每处只返回 shot 镜号、before 原镜头内逐字引用的短句、after 可直接拍摄的新句，沿用原稿语言。英文稿写英文。"
        "固定角色外观和服装完全遵照绑定原图。只写点名的动作、自然表情与已定临时状态，不重新描述或设计五官、花纹和服装。"
        "after 为单段镜头正文，跨镜承接直接描述本镜可见的起始位置和动作，不在正文中引用 [Shot N]。"
        "不要翻译、附加或转述评语，不写修改过程。保留其余剧情、机位、时间码、对白与引用。首版新绑定的参考图需写清图号和实际状态。返工时沿用已有承接，只改本轮点名镜头，同镜未点名窗口保留。"
        "before 和 after 的数字时间码须逐字相同。意见中的秒数只用来定位，不往没有时间码的句子里加时间码。"
        "每镜须逐字保留的对白和画面文字见下表。改到包含它们的句子时，在同镜保留原文、引号和出现次数。\n"
        + json.dumps(protected, ensure_ascii=False) + "\n以下为原稿及工作台记录。\n" + canonical(materials).decode()
    )
    if happy:
        request += "\n沿用英文正文和 Image N、Video N、Audio N。每次只替换点名时间窗口内的原句，不把秒数、镜号、中文评语写进动作。保留原说话人、声音权限、引号及引文。对白和歌词保持原顺序。道具文字紧邻原道具名称，只有归属清楚的不同道具可调换描述顺序。"
    if bounds:
        request += "\n只改 windowQuotes 内本轮允许的原句，每条都要落实。before 不得包含同镜其他动作。"
    if automatic:
        request = request.replace("每处只返回 shot 镜号、before", "每处返回 before")
        request = request.replace("首版新绑定的参考图需写清图号和实际状态。","工作台按已绑定的承接来源填写图号。只写承接的状态和动作。")
        if slots:
            request += ("每条改句的 frameUses 只选择该动作实际承接的可见状态，逐字选用下列用途。"
                        "同一来源的不同画面分开对应，不能把所有用途放在首句。无关动作填 []。"
                        "图号由工作台填入，不在新句中自行编号。用途与可用播放窗口（从 1 起，空列表表示未限定）："
                        + json.dumps(list(zip(materials["frameUses"], materials["targetWindows"])), ensure_ascii=False))
    elif slots:
        request += "\n新绑定的承接图必须在对应镜头的 after 中逐字写出这些图号：" + "、".join(reference(n) for n in slots)
    from .mediarequests import request_lock, run_call
    from .production_steps import step
    with request_lock(work, "revise"):
        if record.is_file():
            return checked(json.loads(record.read_bytes())["edits"])
        checkpoint = folder / "frame-correction.json"
        raw = checkpoint.read_bytes() if slots and checkpoint.is_file() else b""
        progress = json.loads(raw) if raw else {}
        grant = folder.parent / "frame-retry.json"
        pending = json.loads(grant.read_bytes()) if slots and grant.is_file() else {}
        manual = bool(pending) and pending.get(key) == sha256_bytes(raw)
        correction = progress.get("correction", "")
        for attempt in range(int(bool(correction)), 2):
            executor, slot, connection, _ = episode_expert(data, delivery, "create", "package")
            writer_key = sha256_bytes(canonical(slot))
            if progress.get("failed") and progress["writer"] == writer_key and not manual:
                raise ValueError("承接改稿未完成，可手动重试本段。" + progress["failed"])
            attachments = sorted((frame_paths or {}).items()) if supports_images(executor, slot.get("model")) else []
            legend = "\n".join(f"附件 {i} 对应 " + ("" if happy else "H3 ") + "图号 " + reference(n)
                               for i,(n,_) in enumerate(attachments, 1))
            if frame_paths and not attachments:
                legend = "本次连接仅支持文字，按所附承接帧说明写作。"
            req = ExecRequest(
                "h3-edit-" + key[:16],
                "revise",
                "draft",
                request + "\n" + legend + correction,
                edit_schema(bindings if slots else []) if automatic else SCHEMA,
                "ephemeral",
                work,
                slot.get("model"),
                slot.get("effort"),
                images=[path for _,path in attachments], connection=connection,
            )
            step("写稿 AI 正在局部修改镜头提示词")
            if pending:
                # A pause before the dispatch check must not spend the director's retry.
                write_atomic(grant, canonical({}))
                pending = {}
            number = attempt + 1
            if progress.get("failed"):
                # Track the new attempt before calling the writer, even after a model change.
                number = progress.get("attempt", 2) + 1
                write_atomic(checkpoint, canonical(dict(progress, writer=writer_key, attempt=number)))
            result, _ = run_call(
                executor,
                req,
                base_attempt=number,
                error_prefix="本段提示词改写未完成：",
                unknown_message="本段提示词局部改写请求结果未知，已停止自动重试；手动恢复可重新提交未完成改写",
            )
            try:
                from .structure import bind_edit_shots
                if isinstance(result.structured,dict):
                    bind_edit_shots(result.structured.get('edits'),targets)
                    if automatic:
                        locate_edits(source,result.structured.get("edits",[]))
                validate(result.structured, edit_schema(bindings if slots else [],located=True) if automatic else SCHEMA)
                edits = result.structured["edits"]
                revised = checked(edits)
                break
            except (ValueError, ValidationError) as exc:
                reason = str(exc)
                if isinstance(exc, ValidationError) and "frameUses" in exc.absolute_path:
                    reason = f"第 {exc.absolute_path[1]+1} 条改句的承接用途无效，请从本次实际用途逐字选择，未用图时填 []"
                correction = "\n上次答复：" + json.dumps(result.structured, ensure_ascii=False) + "\n仅纠正以下校验问题：" + reason
                message = "写稿人补修后仍未通过：" + reason
                if slots:
                    write_atomic(checkpoint, canonical(dict(correction=correction, writer=writer_key, attempt=number,
                                                            failed=message if attempt else "")))
                    if manual and attempt:
                        raise ManualFrameRetryError(message) from exc
                if attempt:
                    raise WriterRevisionError(message) from exc
        write_atomic(record, canonical(dict(edits=edits, writer=slot)))
    return revised


def submitted_prompt(receipt):
    prompt = receipt.get("prompt")
    if isinstance(prompt, str) and prompt.startswith(videoformats.HAPPY_HEADER):
        videoformats.split_sections(prompt)
        return prompt
    if (receipt.get("binding",{}).get("protocol")=="fal-queue" and isinstance(prompt,str)
            and prompt.startswith("subject_definitions:")):
        return prompt
    texts = [n.get("fieldValue") for n in receipt.get("nodeInfoList", [])
             if str(n.get("nodeId")) == "263" and n.get("fieldName") == "text"]
    if len(texts) != 1 or not isinstance(texts[0], str) or not texts[0].strip():
        raise ValueError(f"{videochannels.receipt_service(receipt)} 提交记录缺少唯一的提示词正文")
    return texts[0]


def feedback_shots(data, delivery, out, last, allowed):
    """Read the expert's H3 shot numbers. Older receipts sometimes contain only prose."""
    from .videoreview import MediaCallError, media_verdict

    prefix = review_prefix.match(last["reason"])
    if prefix:
        shots = list(dict.fromkeys(int(n) for n in re.findall(r"\d+", prefix[0])))
        if set(shots) <= set(allowed):
            return shots
    if len(allowed) == 1:
        return allowed
    schema = dict(type="object", additionalProperties=False, required=["shots"],
                  properties=dict(shots=dict(type="array", minItems=1,
                                             items=dict(type="integer", enum=allowed))))
    prompt = ("只将这条已作出的退回意见中仍需改写的镜头登记为提示词镜号。"
              "已认可、要求保留或仅作对照的镜头不列入。沿用现有意见，不重新审稿。\n"
              + json.dumps(dict(allowedShots=allowed, feedback=last["reason"],
                                reviewedPrompt=last["candidate"]), ensure_ascii=False))
    folder = out / "rework-confirmation" / f"feedback-{last['attempt']}"
    try:
        result = media_verdict(data, delivery, "expert", "prompt_scope", folder, prompt, schema)
    except ValueError as exc:
        raise MediaCallError("补修镜头定位回包无效：" + str(exc)) from exc
    return list(dict.fromkeys(result["result"]["shots"]))


def confirmed_rework(data, delivery, segment, out, change, bindings, *, frame_paths=None):
    from .videosegment import frozen_delivery
    from .videoreview import decision_schema, media_verdict, MediaCallError
    from .storage import file_sha256

    number = int(out.name.removeprefix("round-"))
    previous = out.parent / f"round-{number-1}"
    path = previous / "trial.json"
    receipt = json.loads(path.read_bytes()) if path.is_file() else {}
    if not receipt.get("task"):
        service = videochannels.receipt_service(receipt)
        # An older receipt can identify the service, never supply a missing draft.
        first = out.parent / "round-0" / "trial.json"
        if service == "视频服务" and number > 1 and first.is_file():
            service = videochannels.receipt_service(json.loads(first.read_bytes()))
        raise ValueError(f"找不到上一版 {service} 已接单的提交记录，无法确定返工底稿")
    source = submitted_prompt(receipt)
    review_path = previous / "expert/visual-review.json"
    review = json.loads(review_path.read_bytes()) if review_path.is_file() else {}
    decision = review.get("visualReview") or {}
    change = change or decision.get("localChange")
    if not change:
        raise ValueError("上一版缺少本轮返工意见，无法确定要改的镜头")
    root, manifest = frozen_delivery(data, delivery)
    board_path = "交接来源/制作方案.json"
    if file_sha256(root / board_path) != manifest["files"][board_path]:
        raise ValueError("返修所用分镜与交付版本不一致")
    windows = [s for s in json.loads((root / board_path).read_bytes())["shots"] if s["segment"] == segment]
    from .reviewinputs import history
    evidence = {}
    if decision.get("diagnosis"):
        evidence["diagnosis"] = decision["diagnosis"]
    earlier = history(previous, number-1, source)
    if earlier:
        evidence["previousTakes"] = earlier
    work = dict(segment=segment, round=number, board=windows, expertReason=decision.get("reason",""), **evidence)
    if not review_prefix.match(change):
        # Older decisions can contain a local instruction without a numbered prefix.
        indices = decision.get("affectedShots") or (review.get("independentReview") or {}).get("affectedShots")
        if not indices:
            shot = dict(type="integer", enum=list(range(1, len(windows)+1)))
            schema = dict(type="object", additionalProperties=False, required=["shots"],
                          properties=dict(shots=dict(type="array", minItems=1, items=shot)))
            try:
                scope = media_verdict(data, delivery, "expert", "prompt_scope", out,
                    "从本轮返工意见定位需修的分镜窗口，按 board 数组从1编号，只返回涉及的窗口。"
                    + json.dumps([work, change], ensure_ascii=False), schema)["result"]
            except ValueError as exc:
                raise MediaCallError("专家定位镜头回包无效，将自动重试：" + str(exc)) from exc
            indices = scope["shots"]
        change = " ".join(f"[Shot {i}]" for i in indices) + " " + change
    instructions = writer_changes(source, windows, [change])
    happy = source.startswith(videoformats.HAPPY_HEADER)
    allowed_windows = list(dict.fromkeys(int(n) for n in re.findall(r"\d+", review_prefix.match(change)[0])))
    original_quotes = [] if happy else reworkwindows.resolve(
        data, delivery, out/"window-scope", source, windows, allowed_windows, change, decision.get("diagnosis") or {})
    current_quotes = original_quotes
    basis = sha256_bytes(canonical([work, source, instructions, bindings]))
    feedback_path = out / "prompt-feedback.json"
    last = json.loads(feedback_path.read_bytes()) if feedback_path.is_file() else {}
    allowed = list(dict.fromkeys(int(n) for n in re.findall(r"\d+", review_prefix.match(instructions[0])[0])))
    attempt = 1
    if last.get("basis") == basis:
        check_frame_locations(source, last["candidate"], bindings)
        if original_quotes:
            current_quotes = last.get("candidateQuotes") or []
            current_quotes = reworkwindows.verify_candidate(source, last["candidate"], windows, original_quotes, current_quotes)
        elif happy:
            videoformats.check_window_edits(source, last["candidate"], windows, allowed_windows)
        if last["attempt"] >= 3:
            shot_window_mapping(last["candidate"], windows)
            return last["candidate"]
        attempt = last["attempt"] + 1
        if "repairShots" not in last:
            last["repairShots"] = feedback_shots(data, delivery, out, last, last.get("allowedShots", allowed))
            write_atomic(feedback_path, canonical(last))
        allowed = last["repairShots"]
        work.update(submittedReference=source, expertFeedback=last["reason"])
        source = last["candidate"]
        reason = review_prefix.sub("", last["reason"], count=1).strip()
        instructions = [" ".join(f"[Shot {n}]" for n in allowed) + " " + reason]
    if happy or original_quotes:
        if last.get("basis")==basis:
            remaining = last.get("repairWindows") or allowed_windows
            if not set(remaining) <= set(allowed_windows):
                raise ValueError("退回补修的窗口超出本轮范围")
            allowed_windows = remaining
        mapping = shot_window_mapping(source, windows)
        work["allowedWindows"] = [i for i in allowed_windows if mapping[i] in allowed]
        if {mapping[i] for i in work["allowedWindows"]} != set(allowed):
            raise ValueError("退回补修的镜号和窗口不一致")
    revised_quotes = []
    if original_quotes:
        work["windowQuotes"] = [r for r in current_quotes if r["window"] in work["allowedWindows"]]
    work["attempt"] = attempt
    candidate = compile_revision(data, delivery, source, instructions, bindings, out.parent, assignment=work,
        frame_paths=frame_paths, **({"revised_quotes": revised_quotes} if original_quotes else {}))
    if original_quotes:
        updates = {r["window"]: r for r in revised_quotes}
        current_quotes = [updates.get(r["window"], r) for r in current_quotes]
        reworkwindows.verify_candidate(work.get("submittedReference", source), candidate, windows,
                                       original_quotes, current_quotes)
    from . import expertrules
    item = expertrules.register_media(data, delivery, 'package', f'{delivery}:{segment}:round-{number}:prompt',
                                     sha256_bytes(canonical([basis, attempt, candidate])), f'12 {segment} 第{number}轮返工词稿',
                                     minimum=attempt)
    choices = ["确认提交","退回补修"]
    version_note = ""
    if item:
        expertrules.check_media_hold(data, delivery)
        version_note = f"当前成果为{item['label']} R{item['number']:02d}。"
    if attempt >= 3:
        shot_window_mapping(candidate, windows)
        write_atomic(feedback_path, canonical(dict(basis=basis, attempt=attempt, candidate=candidate,
                     reason="第三份有效返工词稿按上限采用", allowedShots=allowed, candidateQuotes=current_quotes)))
        return candidate
    review_base = "上一版实际提交稿" if attempt == 1 else "你上次退回的词稿"
    prompt = (f"你是本集专家。提交视频前，对照{review_base}、本轮点名窗口和你的返工决定，"
              "以实际投递原句和画面偏差为依据，说清改了哪里、为何更容易拍出来。分镜只定位和保留锁定要求。"
              "上一轮失败的写法若只加长、换同义词或重复强调，仍未解决原问题，选退回补修。历史意见不得扩大本轮范围。"
              "用中文说明裁决理由和退回要求。核对说话人、原话、画面字样、声音权限与素材用途。原句保持原文。"
              "核对新稿是否落实具体动作、保留未点名镜头和同镜内其余窗口。按本次提供的选项裁决；"
              "选退回补修时，必须在 repairShots 从本轮允许镜头中勾选仍需补修的镜号，并在 shotEdits 逐镜写清要改的动作或窗口；"
              "选确认提交时无需填写 repairShots 与 shotEdits。\n" +
              json.dumps(dict(segment=segment, round=number, board=windows, allowedShots=allowed,
                              instruction=instructions[0], expertReason=decision.get("reason",""),
                              lastFeedback=work.get("expertFeedback"),
                              source=source, candidate=candidate, **evidence,
                              **({"submittedReference":work["submittedReference"]} if "submittedReference" in work else {})), ensure_ascii=False))
    prompt = version_note + prompt
    confirm_schema = dict(
        type="object",
        properties=dict(
            action={"enum": choices},
            reason={"type": "string", "minLength": 1},
            repairShots={"type": "array", "items": {"type": "integer", "enum": allowed}},
            shotEdits={"type": "array", "items": dict(
                type="object",
                properties=dict(shot={"type": "integer", "enum": allowed}, change={"type": "string", "minLength": 1}),
                required=["shot", "change"],
                additionalProperties=False,
            )},
        ),
        required=["action", "reason"],
        additionalProperties=False,
    )
    if happy or (original_quotes and reworkwindows.shared(source, windows, work["allowedWindows"])):
        confirm_schema["properties"]["repairWindows"] = dict(type="array", items=dict(
            type="integer", enum=work["allowedWindows"]))
        prompt += ("\n若需补修，在 repairWindows 只列仍未落实的分镜窗口（board 从 1 起算），"
                   "repairShots 仍按正文镜号填写。允许的分镜窗口为 " + str(work["allowedWindows"]))
    try:
        verdict = media_verdict(data, delivery, "expert", "prompt_confirmation", out/"prompt-checks"/str(attempt),
                                prompt, confirm_schema)["result"]
    except ValueError as exc:
        raise MediaCallError("专家确认回包无效，将自动重试：" + str(exc)) from exc
    if item:
        expertrules.record_media_decision(data, delivery, item, verdict, prompt)
    if verdict["action"] == "退回补修":
        shot_edits = verdict.get("shotEdits") or []
        raw_shots = verdict.get("repairShots") or [e["shot"] for e in shot_edits]
        remaining = verdict.get("repairWindows")
        if remaining:
            if not set(remaining) <= set(work["allowedWindows"]):
                raise MediaCallError("退回补修的窗口超出本轮范围")
            windows_shots = list(dict.fromkeys(mapping[i] for i in remaining))
            if raw_shots and set(raw_shots) != set(windows_shots):
                raise MediaCallError("退回窗口与正文镜号不对应")
            raw_shots = windows_shots
        if raw_shots:
            repair_shots = list(dict.fromkeys(int(n) for n in raw_shots))
            if not (set(repair_shots) <= set(allowed)):
                raise MediaCallError("专家退回补修的镜号超出本轮允许范围")
        else:
            prefix = review_prefix.match(verdict["reason"])
            if prefix:
                repair_shots = list(dict.fromkeys(int(n) for n in re.findall(r"\d+", prefix[0])))
                if not (set(repair_shots) <= set(allowed)):
                    raise MediaCallError("专家退回补修的镜号超出本轮允许范围")
            elif len(allowed) == 1:
                repair_shots = list(allowed)
            else:
                repair_shots = None
        feedback_reason = verdict["reason"]
        if shot_edits:
            detail_text = "；".join(f"第{e['shot']}镜：{e['change']}" for e in shot_edits)
            if detail_text not in feedback_reason:
                feedback_reason = f"{feedback_reason}（{detail_text}）"
        record = dict(
            basis=basis, attempt=attempt, reason=feedback_reason, candidate=candidate,
            allowedShots=allowed,
            **({"repairShots": repair_shots} if repair_shots else {}),
            **({"repairWindows": remaining or work["allowedWindows"]} if happy or original_quotes else {}),
            **({"candidateQuotes": current_quotes} if original_quotes else {}),
            **({"shotEdits": shot_edits} if shot_edits else {}),
        )
        write_atomic(feedback_path, canonical(record))
        raise WriterRevisionError("专家退回本轮提示词，写稿 AI 将自动补修：" + feedback_reason)
    return candidate
