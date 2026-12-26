"""Frozen video writing rules. The writer never receives supplier credentials or routing."""
import re
from decimal import Decimal
from .officialh3 import QUOTED_LITERAL, has_unquoted_chinese

H3_GENERAL = """Write in English. Preserve the adopted speaker, words, lyrics and visible lettering verbatim in their original language and quotation marks. Keep the agreed voice, timing, character identity, eyelines, screen direction and prop states. Never translate review comments into the shot.
For Ref2VA use six sections in this order: subject_definitions: → summary: → retention_analysis: → detailed_description: → overall_soundscape: → non_diegetic_music:
For text or keyframe modes follow the base guide's three sections, starting with integrated_multimodal_description. Respect the supplied first or last frame.
Before returning this segment, compare each window with the frozen board, media order and audio instructions. Correct omissions in place. Return no review or checklist."""
H3_SECTIONS = {
    "references": """subject_definitions: Define each <Subject N> and the actual <Picture N>, <Video N> and <Audio N> sources. Number each media type separately in upload order.
retention_analysis: Specify which views, identities, poses, motion or sound to retain and where each reference applies.""",
    "scene": """summary: State the visible goal, setting and final state. Describe the opening positions, what changes and the visible outcome in chronological order.""",
    "shots": """detailed_description: Start each shot on a new line. [Shot 1] establishes the opening. At each cut use [Shot 2] At 00:02.000, ... with the actual local cut time. Continue an unbroken shot without inventing cuts. Describe framing, camera movement, action, visible result, timed sound and speaker. Give each speaker a stable (S1), (S2) ID. Use <d>[Language] ...</d> for spoken or sung words.""",
    "sound": """overall_soundscape: Describe ambience and action-synced effects across the segment. Keep dialogue and the precise sound triggers in detailed_description. Use N/A for silence.
non_diegetic_music: When background music is off, write N/A. Only when enabled, describe the audience-only score, its instruments, tempo and changes. Keep speech, ambience and physical sound effects independent of the score.""",
}
H3_EXAMPLE = """Example of structure only, never reuse these facts:
subject_definitions:
<Subject 1>: The courier in a blue raincoat from <Picture 1>.
summary:
A courier discovers an envelope on a dark doorstep and reads the address.
retention_analysis:
<Subject 1> (appears in [Shot 1], [Shot 2]): fully_preserved - Keep the courier's face, silhouette and blue coat.
detailed_description:
[Shot 1] In a naturalistic low medium shot, <Subject 1> slows at the wet doorstep and looks down at a red envelope on the left. Her shoes scrape softly.
[Shot 2] At 00:03.000, cut along her gaze to an over-the-shoulder close-up. <Subject 1> turns the envelope toward the porch light. The letters “HOME” come into focus.
overall_soundscape:
Light rain continues under the cut. The paper rustles as the envelope turns.
non_diegetic_music:
N/A"""

HAPPYWAN_GENERAL = """Write only the current segment in English. Preserve the approved speaker, original words, lyrics and visible lettering in quotation marks, in the original language, with their timing, accent and delivery. Use these headings in order: Reference media: → Story and camera: → Shots: → Sound: → Music:
Do not describe export parameters, total duration, aspect ratio, feedback or review process. Check all windows, reference assignments, words, timing and transitions against the adopted board before returning the segment."""
HAPPYWAN_SECTIONS = {
    "references": """Reference media:
Start one line per actual input with Image 1, Video 1 or Audio 1. Number each kind independently from 1 in upload order. State who or what it defines, the state, applicable shots and limits. For audio, distinguish voice reference, spoken content and direct playback. Distinguish alternate states of the same prop. Never borrow an unwanted background, motion or audio track.""",
    "scene": """Story and camera:
Establish the goal and main event in one sentence. Set the location, opening pose, spatial relationships, screen direction, lighting, visual style and visible outcome. Keep subjects, wardrobe, props and layout consistent. Preserve the approved transitions between locations.""",
    "shots": """Shots:
Write one line per frozen window. Start from zero. Use [Shot 1] 0–2 s | ... and [Shot 2] 2–4 s | ... at actual cuts. For a continuing window in the same shot, start its new line directly with the next interval, e.g. 4–5 s | ... . Use the supplied times, never double-count simultaneous actions. Describe framing, angle, camera movement, action, visible result, eyeline, sound cues and exact lines. Link each trigger to its visible result and reaction. Carry the prior shot’s ending state into the next shot. Keep each original action separately locatable. End on the approved state.""",
    "sound": """Sound:
Explain continuous ambience, distance, effects at their triggers and dialogue priority. Restrict each character to their allowed sounds. Use Silent for a muted track.
Music: None
Replace None with a musical style and arc only when native music is enabled. With no score, retain the approved speech, ambience and action sounds.""",
}

# Keep the complete fallback for callers without a saved writing template.
H3_INSTRUCTIONS = "\n".join([H3_GENERAL, *H3_SECTIONS.values(), H3_EXAMPLE])
HAPPYWAN_INSTRUCTIONS = "\n".join([HAPPYWAN_GENERAL, *HAPPYWAN_SECTIONS.values()])

HAPPY_HEADER = "Reference media:"
HAPPY_HEADINGS = (HAPPY_HEADER, "Story and camera:", "Shots:", "Sound:", "Music:")
MEDIA = re.compile(r"\b(Image|Video|Audio) ([1-9]\d*)\b")
SPAN = re.compile(r"^(?:\[Shot ([1-9]\d*)\][ \t]+)?(\d+(?:\.\d{1,3})?)[ \t]*[–—-][ \t]*(\d+(?:\.\d{1,3})?)[ \t]*s[ \t]*\|[ \t]*(\S[^\n]*)$", re.M)
LABELS = {"图片": "Image", "视频": "Video", "音频": "Audio"}


def native_label(label):
    return re.sub(r"^(图片|视频|音频)(\d+)$", lambda m: LABELS[m[1]] + " " + m[2], label)


def media_labels(text):
    return [m[0] for m in MEDIA.finditer(QUOTED_LITERAL.sub("", text))]


def split_sections(text):
    heads = list(re.finditer(r"^(?:Reference media|Story and camera|Shots|Sound|Music):", text, re.M))
    if [m[0] for m in heads] != list(HAPPY_HEADINGS) or heads[0].start():
        raise ValueError("按顺序各写一次 " + " / ".join(HAPPY_HEADINGS))
    sections = [text[m.end():heads[i+1].start() if i+1<len(heads) else None].strip()
                for i,m in enumerate(heads)]
    if not all(sections):
        raise ValueError("素材、故事与拍法、逐镜动作、声音及音乐须有内容，关闭原生配乐时写 Music: None")
    return sections


def window_spans(text, *, numbering_errors=None):
    """Work in original string offsets so a local edit never rewrites adjacent prose."""
    left = re.search(r"^Shots:", text, re.M)
    right = re.search(r"^Sound:", text, re.M)
    if not left or not right or left.end() >= right.start():
        raise ValueError("缺少逐镜正文 Shots: 或声音栏目 Sound:")
    body = text[left.end():right.start()]
    matches = list(SPAN.finditer(body))
    if not matches or len(matches) != sum(bool(line.strip()) for line in body.splitlines()):
        raise ValueError("每个分镜窗口单独一行，例 [Shot 1] 0–2 s | The cat turns. 同镜延续只写下一时间段及动作")
    number = 0
    result = []
    for m in matches:
        if m[1]:
            if int(m[1]) != number+1:
                message = "按播放顺序从 [Shot 1] 连续编号"
                if numbering_errors is None:
                    raise ValueError(message)
                numbering_errors.append(f"第 {len(result)+1} 个窗口：{message}")
            number += 1
        if not number:
            if numbering_errors is None:
                raise ValueError("首镜须标明 [Shot 1]")
            numbering_errors.append("首镜须标明 [Shot 1]")
            number = 1
        result.append((number, Decimal(m[2])*1000, Decimal(m[3])*1000,
                       left.end()+m.start(4), left.end()+m.end(4)))
    return result


def happywan_problems(text, refs, duration_ms, windows=None, *, shared_cuts=None, checks=None):
    """Keep separate findings for the writer and for the scoped delivery repair."""
    problems = []
    try:
        definitions, story, _, sound, music = split_sections(text)
    except ValueError as exc:
        definitions = None
        problems.append(str(exc))
    else:
        if not all(re.search(r"[a-zA-Z]", QUOTED_LITERAL.sub("", v)) for v in (story, sound, music)):
            problems.append("请在引文外用英文说明故事、声音及音乐安排")
        for n, line in enumerate(definitions.splitlines(), 1):
            if line.strip() and not re.search(r"[a-zA-Z]", MEDIA.sub("", QUOTED_LITERAL.sub("", line))):
                problems.append(f"参考第 {n} 行：请用英文说明每份参考素材的用途")
    plain = QUOTED_LITERAL.sub("", text)
    if has_unquoted_chinese(text) or re.search(r"<(?:Picture|Subject|Video|Audio) \d+>|@(?:图|视频|音频)\d+", plain):
        problems.append("描述须用英文，素材按类别标为 Image 1、Video 1、Audio 1，原语言台词和画面文字保留引号")
    if refs is not None:
        ordered = [native_label(r["label"]) for r in refs]
        if definitions is not None:
            declared = [m[0] for line in definitions.splitlines() if (m := MEDIA.match(line.strip()))]
            for kind in LABELS.values():
                if [n for n in declared if n.startswith(kind)] != [n for n in ordered if n.startswith(kind)]:
                    problems.append(f"{kind} 的引用声明与实际素材不一致，每份素材按上传顺序另起一行写明编号及用途")
        unknown = set(media_labels(text)) - set(ordered)
        if unknown:
            problems.append("正文引用了不存在的参考 " + "、".join(sorted(unknown)))
    try:
        prior = len(problems)
        spans = window_spans(text, numbering_errors=problems)
        if checks is not None:
            checks["numbering"] = len(problems) == prior
            checks["windows"] = bool(not windows or len(spans) == len(windows))
    except ValueError as exc:
        if checks is not None:
            checks["windows"] = False
        if definitions is not None or ("Shots:" in text and "Sound:" in text):
            problems.append(str(exc))
        return problems
    board = sorted(windows or [], key=lambda s:s.get("order", 0))
    if board and len(spans) != len(board):
        problems.append("提示词时间段数量与冻结分镜窗口不符")
        board = []  # No trustworthy mapping for per-window cuts, durations or dialogue.
    previous = expected = 0
    shifted_end = None
    for i, (shot, start, end, a, b) in enumerate(spans):
        expected_end = expected + board[i]["duration_ms"] if board else None
        prior, shifted_end = shifted_end, None
        valid_time = start == previous and end > start and (not board or end-start == board[i]["duration_ms"])
        if checks is not None and board:
            checks[f"{i+1}.time"] = valid_time and start == expected
            checks[f"{i+1}.action"] = bool(re.search(r"[a-zA-Z]", QUOTED_LITERAL.sub("", text[a:b])))
            checks[f"{i+1}.dialogue"] = all(cue.get("text", "").strip() in text[a:b]
                                              for cue in board[i].get("dialogueCues", []))
        if not valid_time:
            # Only an unbroken pair with both outer edges on the frozen board
            # can be traced to one displaced cut. Keep both window diagnostics.
            if shared_cuts is not None and board and end > start:
                if prior is not None and start == previous and end == expected_end:
                    shared_cuts[prior] = shared_cuts[len(problems)] = i
                elif start == previous == expected and end != expected_end:
                    shifted_end = len(problems)
            problems.append(f"第 {i+1} 个分镜窗口的起止时间与本段时间线不符")
        if board and i and (board[i].get("continuation") == "same") != (shot == spans[i-1][0]):
            problems.append(f"第 {i+1} 个窗口须沿用分镜的切镜或同镜延续关系")
        if not re.search(r"[a-zA-Z]", QUOTED_LITERAL.sub("", text[a:b])):
            problems.append(f"第 {i+1} 个窗口缺少英文动作描述")
        if board:
            for cue in board[i].get("dialogueCues", []):
                words = cue.get("text", "").strip()
                if words and words not in text[a:b]:
                    problems.append(f"第 {i+1} 个窗口缺少已采用对白原话「{words}」")
        previous, expected = end, expected_end
    if previous != duration_ms:
        problems.append(f"本段时间线应在 {duration_ms / 1000:g} 秒结束")
    return problems


def validate_happywan(text, refs, duration_ms, windows=None):
    problems = happywan_problems(text, refs, duration_ms, windows)
    if problems:
        raise ValueError("；".join(problems))


def writing_contract(profile):
    happy = profile.get("format") == "happywan"
    default = HAPPYWAN_INSTRUCTIONS if happy else H3_INSTRUCTIONS
    instructions = profile.get("instructions", "").strip() or default
    from .videoprofiles import SECTION_NAMES
    sections = profile.get("sections") or {}
    blocks = [f"【{title}】{sections[key]}" for key,title in SECTION_NAMES.items() if sections.get(key)]
    if not happy and profile.get("h3Example"):
        blocks.append(profile["h3Example"])
    notes = ["本集已采用的剧本、分镜、项目必守设定和导演决定优先于以上模板及补充要求。冲突的模板指示不执行，保留相容部分。",
             "只用英文描述。原语言对白、歌词、画面文字逐字保留。不得变更说话人、声线、口音、发声权限及时间窗，不为展示模板新增台词。"]
    if profile.get("maxChars"):
        notes.append(f"含所有栏目与引用，实投正文最多 {profile['maxChars']} 个字符。")
    if profile.get("audio") is False or profile.get("soundMode") == "off":
        notes.append("无锁定原声或对白时关闭输出音轨，声音写为静音，不配置原生音乐。已锁定的原声和对白仍须保留。")
    elif profile.get("nativeMusic") == "off":
        notes.append("关闭原生音乐，其他声音按各自设置执行。")
    elif profile.get("nativeMusic") == "on":
        notes.append("开启原生音乐，写清风格与起落。")
    if profile.get("audio") is not False and profile.get("soundMode") != "off":
        for key, name in (("voices","角色发声"), ("ambience","环境声"), ("effects","动作音效")):
            if profile.get(key) in ("on", "off"):
                notes.append(name + ("开启" if profile[key] == "on" else "关闭") + "，保留项目已锁定的台词及角色发声权限。")
    return "\n".join([instructions, *blocks, profile.get("supplement",""), *notes])


def _frame_declaration(slot, shots, *, short=False):
    label = f"Image {slot}"
    relation = ": continuity for shots " if short else " supplies the visible continuity state for shot "
    return label + relation + ", ".join(shots) + "."


def compact_frame_declarations(text, slots):
    """Only replace exact system declarations, with the same image and ordered shot list."""
    if not slots or not text.startswith(HAPPY_HEADER):
        return text
    definitions = split_sections(text)[0]
    spans = window_spans(text)
    replacements = {}
    for slot in slots:
        shots = list(dict.fromkeys(str(n) for n, _, _, a, b in spans if f"Image {slot}" in media_labels(text[a:b])))
        if shots:
            full = _frame_declaration(slot, shots)
            if definitions.splitlines().count(full) == 1:
                replacements[full] = _frame_declaration(slot, shots, short=True)
    start = text.index(definitions)
    short = "\n".join(replacements.get(line, line) for line in definitions.split("\n"))
    return text[:start] + short + text[start+len(definitions):]


def frame_line(binding, label, shots):
    from .outputtemplates import fill
    return fill(binding["frameTemplate"], dict(label=label, shots=", ".join(shots)))


def sync_frames(text, bindings):
    """Bind actual continuity stills once, replacing stale declarations at the same slot."""
    if not bindings:
        return text
    definitions, _, _, _, _ = split_sections(text)
    lines = definitions.splitlines()
    spans = window_spans(text)
    for slot in sorted({item["slot"] for item in bindings}):
        label = f"Image {slot}"
        shots = list(dict.fromkeys(str(n) for n, _, _, a, b in spans if label in media_labels(text[a:b])))
        if not shots:
            raise ValueError(f"逐镜正文缺少承接图 {label} 的用途")
        binding = next(b for b in bindings if b["slot"] == slot)
        templated = bool(binding.get("frameTemplate"))
        definition = frame_line(binding, label, shots) if templated else _frame_declaration(slot, shots)
        old = next((i for i,line in enumerate(lines) if (m:=MEDIA.match(line.strip())) and m[0]==label),None)
        if templated:
            if old is not None:
                lines.pop(old)
            positions = [(i, int(m[2])) for i, row in enumerate(lines)
                         if (m := MEDIA.match(row.strip())) and m[1] == "Image"]
            offset = next((i for i, n in positions if n > slot), positions[-1][0]+1 if positions else 0)
            lines.insert(offset, definition)
        elif old is None:
            offset = next((i for i,line in enumerate(lines) if line.startswith(("Video ","Audio "))),len(lines))
            lines.insert(offset,definition)
        else:
            lines[old] = definition
    return text.replace(definitions, "\n".join(lines), 1)


def check_window_edits(source, candidate, board, allowed):
    """A playback shot may represent several individually addressable board windows."""
    before, after = window_spans(source), window_spans(candidate)
    if [s[:3] for s in before] != [s[:3] for s in after]:
        raise ValueError("局部改句不能改变原分镜窗口的时间与镜号")
    if not allowed:
        return
    ordered = sorted(enumerate(board, 1), key=lambda pair:pair[1].get("order",0))
    if len(ordered) != len(before):
        raise ValueError("实投正文与分镜窗口数量不符")
    changed = {i for (i,_), old, new in zip(ordered,before,after)
               if source[slice(*old[3:])] != candidate[slice(*new[3:])]}
    if changed != set(allowed):
        raise ValueError(f"只修改本轮点名窗口 {sorted(allowed)}，请核对遗漏或多改的原句")


# The editor stores the complete delivery template, sometimes with user additions
# inside a section. Remove only the built-in layout clauses, never the whole section.
_LAYOUT_CLAUSES = (
    H3_EXAMPLE,
    "For Ref2VA use six sections in this order: subject_definitions: → summary: → retention_analysis: → detailed_description: → overall_soundscape: → non_diegetic_music:",
    "For text or keyframe modes follow the base guide's three sections, starting with integrated_multimodal_description.",
    "Define each <Subject N> and the actual <Picture N>, <Video N> and <Audio N> sources.",
    "Number each media type separately in upload order.",
    "Start each shot on a new line.",
    "[Shot 1] establishes the opening.",
    "At each cut use [Shot 2] At 00:02.000, ... with the actual local cut time.",
    "Give each speaker a stable (S1), (S2) ID.",
    "Use <d>[Language] ...</d> for spoken or sung words.",
    "Use N/A for silence.",
    "When background music is off, write N/A.",
    "Use these headings in order: Reference media: → Story and camera: → Shots: → Sound: → Music:",
    "Start one line per actual input with Image 1, Video 1 or Audio 1.",
    "Number each kind independently from 1 in upload order.",
    "Write one line per frozen window. Start from zero.",
    "Use [Shot 1] 0–2 s | ... and [Shot 2] 2–4 s | ... at actual cuts.",
    "For a continuing window in the same shot, start its new line directly with the next interval, e.g. 4–5 s | ... .",
)
def _layout_clause(clause):
    pattern = r"\s+".join(map(re.escape, clause.split()))
    return pattern.replace("–", "[-–—]").replace(r"headings\s+in\s+order",r"headings\s+in\s+(?:this\s+)?order")


_LAYOUT = re.compile("(?P<quoted>" + QUOTED_LITERAL.pattern + ")|" +
                     "|".join(_layout_clause(clause) for clause in _LAYOUT_CLAUSES))
_HEADINGS = re.compile(
    r"(?m)^[ \t]*(?:Reference media|Story and camera|Shots|Sound|subject_definitions|summary|retention_analysis|"
    r"detailed_description|overall_soundscape|non_diegetic_music):[ \t]*|^[ \t]*Music:[ \t]*None[ \t]*$"
)


def creative_text(text, *, source="method", happy=None):
    """A short imperative in a director's cue is not a timecode instruction."""
    text = text.replace("\r\n", "\n")
    if source == "supplement":
        return text
    default = HAPPYWAN_SECTIONS if happy else H3_SECTIONS
    # Recognize archived full templates or a known section. Unlabelled creative
    # prose keeps its own headings unless a complete layout can be identified.
    plain = QUOTED_LITERAL.sub("", text)
    complete = ("Reference media:" in plain and re.search(
        r"Reference media:.*?Story and camera:.*?Shots:.*?Sound:.*?Music:",plain,re.S)
        or "subject_definitions:" in plain and "non_diegetic_music:" in plain)
    section = source in default and plain.lstrip().startswith(default[source].split(":")[0]+":")
    if complete or section:
        text = _HEADINGS.sub("", _LAYOUT.sub(lambda match: match["quoted"] or "",text))
    else:
        # A copied example can occur next to an unrelated cue. Only a complete
        # paired shot/time example or a known format paragraph identifies it.
        if not (re.search(r"\[Shot 1\].*?\[Shot 2\]",plain,re.S) or H3_EXAMPLE in text):
            return text.strip()
        text = _LAYOUT.sub(lambda match: match["quoted"] or "",text)
    text = text.replace("Keep dialogue and the precise sound triggers in detailed_description.",
                        "Keep dialogue and precise sound triggers with their actions.")
    text = text.replace("Replace None with a musical style and arc only when native music is enabled.",
                        "Describe the musical style and arc only when native music is enabled.")
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def event_contract(profile):
    """Project the frozen template into direction, independently of the requested reply."""
    happy = profile.get("format") == "happywan"
    default = HAPPYWAN_GENERAL if happy else H3_GENERAL
    defaults = HAPPYWAN_SECTIONS if happy else H3_SECTIONS
    general = profile.get("instructions", "").strip() or default
    # Older snapshots can contain a complete custom template in instructions.
    sections = profile.get("sections") or (defaults if general == default else {})
    sections = {k: creative_text(v,source=k,happy=happy) for k, v in sections.items()}
    direction = creative_text(general,source="instructions",happy=happy) or "沿用本集已采用的分镜。"
    return writing_contract(dict(profile, instructions=direction, sections=sections, h3Example="",
                                 supplement=creative_text(profile.get("supplement", ""),source="supplement",happy=happy)))
