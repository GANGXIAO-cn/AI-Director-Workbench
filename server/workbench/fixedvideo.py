"""Freeze fixed-role video instructions with the actual reference order, before review."""
import re

from . import fixedprose, officialh3, videoformats

# English video equivalents of the project's short video_zh blocks. Never use
# the long illustration descriptions or the appearance of a remake's source actor.
CATS = {
    "milo": "MILO, a fat orange tabby",
    "leo": "LEO, a lean brown-grey tabby",
}
PAIR = "When together, both cats are similar in height; MILO's torso is about twice as wide as LEO's."
MATCH = "Match the reference appearance and clothing exactly in every shot."
WRITER = (
    "For fixed roles use the supplied identity and actual image number. Give each dedicated identity "
    "a single short definition line with its name and shot scope. The system inserts the final fixed "
    "wording once. Do not copy it into the summary or action. Do not redesign or "
    "itemize faces, features, markings or clothes. Put actions, natural expressions, approved temporary "
    "states, required visible lettering and scene-specific outfits in the shots, not in the identity line. Preserve the reference "
    "appearance through expressions and motion. A multi-view sheet shows one character. "
    "Preserve every shot range, including nonconsecutive shots and photos within a shot. "
    "Keep separate reference uses, prop ownership, temporary changes and outfit sources in separate "
    "sentences after the identity. On a shared grid describe the shot states and props without "
    "repeating physical traits or inventing identity images. Describe what the eyes or cheeks do, "
    "without specifying their color or shape."
)
REVISION_WRITER = (
    "Keep the bound reference identities and clothing unchanged. Edit only the named action or "
    "expression. Keep every other shot, time window, prop relationship, dialogue and visible word. "
    "Do not restate facial features, markings, body proportions or the identity definition."
)


def description(key, standard):
    if standard.get("video_en"):
        return standard["video_en"].strip()
    short = standard.get("video_zh", "").strip()
    if short and short.isascii():
        return short
    if key in CATS:
        return (CATS[key] + " of normal house-cat size, walking upright on hind legs and "
                "handling objects with furry front paws.")
    if key == "woman":
        return "The female owner. Match her reference appearance exactly. Use the outfit specified for this scene."
    return ""


def rules(standards, labels, *, grid=False, scopes=None):
    """Use the episode's frozen role set. Never add an identity picture to a grid."""
    from . import roleassembly
    if roleassembly.paired(standards):
        return roleassembly.standards_for(standards, labels, scopes or {}, grid)
    result = []
    for key, label in labels.items():
        standard = standards.get("roles", {}).get(key, {})
        short = description(key, standard)
        if not short:
            continue
        text = short if key == "woman" else short + " " + MATCH
        result.append(dict(role=key, label=label, text=text, grid=grid,
                           source=standard.get("video_zh", "")))
    if set(CATS) <= labels.keys():
        pair = standards.get("pair_rules", {}).get("milo+leo", {})
        milo = next(r for r in result if r["role"] == "milo")
        milo["text"] += " " + (pair.get("video_en") or PAIR)
        milo["pairSource"] = pair.get("video_zh", "")
    return result


def remake_rules(standards, bindings):
    names = {k:k for k in (*CATS, "woman")}
    names["女主人"] = "woman"
    photos = {}
    for key, spec in standards.get("roles", {}).items():
        for alias in [key, spec.get("name"), *(spec.get("aliases") or [])]:
            if isinstance(alias, str) and alias:
                names[alias.casefold()] = key
        if spec.get("sha256"):
            photos[spec["sha256"]] = key
    labels, sources, repeated = {}, {}, []
    for n, item in enumerate(bindings, 1):
        if item.get("category") not in ("character", "added_role"):
            continue
        role = names.get(item["name"].strip().casefold())
        source = item.get("sha256") or (item.get("imageUrl") or "").removeprefix("/api/blob/")
        photo = photos.get(source)
        if photo and role and photo != role:
            raise ValueError(f"图片 {n} 的固定身份与角色名不符，请核对素材绑定")
        role = photo or role
        if role:
            if role in labels:
                if not source or source != sources[role]:
                    raise ValueError(f"固定角色 {role} 绑定了多张身份图，请核对本段引用")
                repeated.append((role, n))
                continue
            labels[role] = f"图片{n}"
            sources[role] = source
    fixed = rules(standards, labels)
    # The same source may play two distinct parts in a remake. Preserve both
    # subject slots and the actions attached to each, with one identity standard.
    for key, n in repeated:
        original = next((row for row in fixed if row["role"] == key), None)
        if original:
            name = "The female owner" if key == "woman" else key.upper()
            fixed.append(dict(role=key, label=f"图片{n}", grid=False, source="",
                              text=f"{name}. Keep the same reference identity and clothing for this part."))
    for item in fixed:
        item["subject"] = f"<Subject {item['label'][2:]}>"
    return fixed


def _reference_lines(text, heading, end):
    start = re.match(re.escape(heading) + r"[ \t]*", text)
    stop = re.search(r"(?m)^[ \t]*" + re.escape(end), text)
    if not start or not stop:
        raise ValueError(f"固定角色定义需要完整的 {heading} 和 {end} 栏")
    return text[start.end():stop.start()].strip().splitlines(), text[stop.start():]


def _happy(text, fixed):
    lines, rest = _reference_lines(text, "Reference media:", "Story and camera:")
    grids, dedicated = {}, []
    for role in fixed:
        label = videoformats.native_label(role["label"])
        matches = [i for i, line in enumerate(lines) if re.match(re.escape(label) + r"\b", line.strip())]
        if len(matches) != 1:
            raise ValueError(f"请为固定角色保留唯一的 {label} 参考行")
        i = matches[0]
        if role["grid"]:
            grids.setdefault(i, []).append(role)
        else:
            dedicated.append((i, label, role))
    # A writer can name the right actors but transpose the two identity
    # slots. Move their uses together only for a complete, unique permutation
    # of dedicated identity rows. Never move a grid, prop or costume row.
    named = {}
    for i, label, _ in dedicated:
        lead = lines[i].strip()[len(label):].strip()
        lead = re.sub(r"^(?:defines\s+|[^:]*:\s*)(?:only\s+)?(?:the\s+)?", "", lead, flags=re.I)
        for _, _, role in dedicated:
            name = _NAMES.get(role["role"], re.escape(role["role"]))
            if re.match(r"(?:" + name + r")\b(?!['’]s\s)", lead, re.I):
                named[role["role"]] = lines[i].strip()[len(label):]
    for i, label, role in dedicated:
        line = label + named[role["role"]] if len(named) == len(dedicated) else lines[i]
        lines[i] = fixedprose.happy_identity(line, label, role)
    for i, roles in grids.items():
        lines[i] = fixedprose.grid_identity(lines[i], roles)
    rest = _performance(rest, fixed, (), "Sound:")
    return "Reference media:\n" + "\n".join(lines) + "\n\n" + rest


_SUBJECT = re.compile(r"^\s*(<Subject \d+>)", re.I)
_NAMES = {
    "milo": r"MILO", "leo": r"LEO",
    "woman": r"(?:(?:cats['’]|(?:MILO|LEO)['’]s)\s+)?(?:female\s+)?owner|(?:young (?:adult )?)?woman",
}


def _performance(rest, fixed, subjects, sound):
    names = {r["role"] for r in fixed}
    if "woman" in names:
        names.add("owner")
    stop = re.search(r"(?m)^[ \t]*(?:" + sound + r")", rest)
    end = stop.start() if stop else len(rest)
    return fixedprose.motion(rest[:end], names.union(subjects)) + rest[end:]


def _identity_candidates(lines, key, label, *, grid=False):
    """Match a subject's own identity, not an object described by its owner."""
    name = re.compile(r"(?:" + _NAMES.get(key, re.escape(key)) + r")\b", re.I)
    named, bound = [], []
    for i, line in enumerate(lines):
        match = _SUBJECT.match(line)
        if not match:
            continue
        lead = line[match.end():].strip(" :.-")
        # Both the writer's "is MILO from ..." and our "from <Picture N>: MILO"
        # must resolve to the same subject on subsequent assembly.
        lead = re.sub(r"^(?:is\s+|from\s+<Picture \d+>\s*:\s*)?(?:the\s+)?", "", lead, flags=re.I)
        direct = name.match(lead)
        if (not direct and re.match(r"[\w-]+['’]s\b", lead, re.I)) or (
                direct and re.match(r"['’]s\b", lead[direct.end():], re.I)):
            continue
        named_role = direct or re.search(r"\bnamed\s+" + name.pattern, lead, re.I)
        if named_role:
            named.append(i)
        # An illustration or photo *on a prop* is not the actor. A picture
        # number alone may identify a nameless character, never a possession.
        head = re.split(r"\b(?:printed|depicting|showing|bearing|illustrated|held by|worn by|"
                        r"portrait of|photo of|image of|used by)\b", lead, 1, flags=re.I)[0]
        # The frozen identity outranks an unnamed actor's guessed species in
        # a remake draft. Do not count an attributive noun such as "cat toy".
        actor = re.search(r"\b(?:woman|owner|female|character|actor)\b|"
                          r"\b(?:cat|tabby|kitten)(?=[,.:;(<]|$|\s+(?:from|in|with|wearing|whose|named|as|defined|MILO|LEO)\b)",
                          head, re.I)
        if not named_role and any(re.match(r"(?:" + pattern + r")\b", lead, re.I)
                                  for other, pattern in _NAMES.items() if other != key):
            continue
        if label in line and (named_role or actor or key not in _NAMES or head.startswith(label)):
            bound.append(i)
    # Explicit names still disambiguate swapped or duplicated picture numbers
    # in remake drafts. Never let a prop's incidental image mention decide a tie.
    return [i for i in named if i in bound] or named or ([] if grid else bound)


def _h3(text, fixed):
    lines, rest = _reference_lines(text, "subject_definitions:", "summary:")
    if not re.search(r"(?m)^[ \t]*retention_analysis:", rest):
        rest = re.sub(r"(?m)^[ \t]*detailed_description:", "retention_analysis:\ndetailed_description:", rest, count=1)
    retention = re.search(r"(?ms)^[ \t]*retention_analysis:[ \t]*(.*?)^[ \t]*detailed_description:", rest)
    if not retention:
        raise ValueError("请补齐 H3 的角色保留栏和镜头正文")
    notes = retention[1].strip().splitlines()
    used = set()
    original = lines.copy()
    for role in fixed:
        label = officialh3.native_label(role["label"])
        key = role["role"]
        if role["grid"] and not any(label in line for line in lines):
            raise ValueError(f"九宫格引用缺少 {label}")
        indices = _identity_candidates(original, key, label, grid=role["grid"])
        if role["grid"] and not indices:
            note = "fully_preserved - " + role["text"]
            if note not in notes:
                notes.append(note)
            continue
        # Subject numbers are local to the text. Picture numbers come from the
        # ordered bindings. Never renumber actions to repair an image reference.
        if not indices:
            subject = role.get("subject")
            taken = set(re.findall(r"<Subject \d+>", text + "\n".join(lines)))
            if not subject:
                subject = next(f"<Subject {n}>" for n in range(1, len(taken)+2) if f"<Subject {n}>" not in taken)
            if not any(line.strip().startswith(subject) for line in lines):
                indices = [len(lines)]
                lines.append(subject)
        if len(indices) != 1:
            raise ValueError(f"{key} 的身份定义无法唯一对应 {label}，请单独列出这个主体")
        i = indices[0]
        subject = _SUBJECT.match(lines[i])[1]
        if subject in used:
            raise ValueError(f"{subject} 同时指定了不同固定角色，请分行说明")
        used.add(subject)
        if role["grid"]:
            # Older grid drafts put the short standard in retention even
            # when the grid already defined the actor as its own subject.
            notes = [line for line in notes if line.strip() != "fully_preserved - " + role["text"]]
        # An outfit/state image can appear in the same sentence as the identity.
        # Never infer a new binding or lose the other picture's use.
        media = set(officialh3.MEDIA.findall(lines[i]))
        if len(media) > 1 and label not in lines[i]:
            raise ValueError(f"{key} 的组合参考缺少身份图 {label}")
        lines[i] = fixedprose.h3_identity(lines[i], subject, label, role)
        note = "fully_preserved - Keep the reference identity and proportions throughout all motion."
        if key != "woman":
            note = "fully_preserved - Keep the reference appearance, clothing and proportions throughout all motion."
        for j, line in enumerate(notes):
            m = re.match(r"^(" + re.escape(subject) + r"(?:\s*\(appears in [^)]*\))?\s*:)\s*\w+_preserved\b", line)
            if m and line.count("<Subject ") == 1:
                extra = fixedprose.retained_use(line[m.end():], key, label)
                notes[j] = m[1] + " " + note + (" " + extra if extra else "")
                break
        else:
            notes.append(f"{subject}: {note}")
    intro = fixedprose.motion(rest[:retention.start(1)], used | {r["role"] for r in fixed})
    body = _performance(rest[retention.end(1):], fixed, used, "overall_soundscape:|non_diegetic_music:")
    rest = intro + "\n" + "\n".join(notes) + "\n\n" + body
    return "subject_definitions:\n" + "\n".join(lines) + "\n\n" + rest


def apply(text, fixed, fmt):
    if not fixed or not isinstance(text, str):
        return text
    return _happy(text, fixed) if fmt == "happywan" else _h3(text, fixed)


def revision(source, replacement, fixed=()):
    """A local edit owns only its replacement, never the surrounding shot.

    At 09 the workbench has the original scaffold. At 12 the actual submitted
    prompt is authoritative. Do not treat an incidental name as a fixed role.
    """
    if any(r.get("paired") for r in fixed):
        if any(r["text"] in replacement for r in fixed):
            raise ValueError("镜头只写事件，不能复制固定外观")
        return replacement
    if not fixedprose.has_features(replacement):
        return replacement
    happy = source.startswith(videoformats.HAPPY_HEADER)
    if not happy and not source.startswith("subject_definitions:"):
        return replacement
    header = source.partition("Story and camera:" if happy else "summary:")[0]
    lines = header.splitlines()
    actors = {role["role"] for role in fixed}
    if fixed and not happy:
        for role in fixed:
            indices = _identity_candidates(lines, role["role"], officialh3.native_label(role["label"]),
                                           grid=role["grid"])
            if len(indices) == 1:
                actors.add(_SUBJECT.match(lines[indices[0]])[1])
    if not fixed:
        definitions = lines
        if not happy:
            retained = source.partition("retention_analysis:")[2].partition("detailed_description:")[0]
            definitions = lines + [line for line in retained.splitlines() if line.startswith("fully_preserved - ")]
        for line in definitions:
            for key in (*CATS, "woman"):
                if description(key, {}) not in line or (key != "woman" and MATCH not in line):
                    continue
                actors.add(key)
                if subject := _SUBJECT.match(line):
                    actors.add(subject[1])
    if "woman" in actors:
        actors.add("owner")
    return fixedprose.motion(replacement, actors)
