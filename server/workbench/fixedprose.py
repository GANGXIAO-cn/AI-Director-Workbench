"""Keep reference uses and performances separate from the fixed identity text."""
import re

from .officialh3 import MEDIA, QUOTED_LITERAL


# The writer may put a list either side of the identity or in a separate
# "Use for ..." sentence. Keep the whole original expression, including e.g.
# "(and his captured photo in Shots 8–10)", never just the first interval.
_RANGE = r"\d+(?:\s*(?:[-–—]|to|through)\s*\d+)?"
_SEPARATOR = r"(?:,\s*(?:(?:and|or|&)\s+)?|\s+(?:and|or|&)\s+|\s*/\s*)"
_SHOT_LIST = (rf"\[?Shots?\s+{_RANGE}\b\]?"
              rf"(?:{_SEPARATOR}(?:\[?Shots?\s+)?{_RANGE}\b\]?)*")
_SCOPE = re.compile(
    rf"(?<!\w)(?:only\s+)?(?:(?:(?:across|in|for|throughout|during)\s+)?{_SHOT_LIST}"
    r"(?:\s*\([^()\n]*\))?|throughout(?: the (?:shot|segment|sequence))?\b)", re.I)
_PAIR = re.compile(r"\b(?:twice as wide|half as wide|similar standing height|same standing height)\b", re.I)
_DETAIL = re.compile(
    r"\b(?:temporarily|temporary|wet|soaked|dripping|waterlogged|mud|muddy|splattered|soaking|smudged|"
    r"stained|dusty|dusted|dirty|torn|painted|smeared|plastered|wedged|covered|"
    r"goggles|hat|helmet|sunglasses|scarf|apron|mask|gloves|jacket|headband|harness|boots|"
    r"eyepatch|honey|ribbon|stuck|tied|transient|wrapped|damp|coated|dust|hardhat|shawl|"
    r"no extra accessories|gripping the|"
    r"in this (?:shot|scene|segment)|shots?\s+\d+)\b", re.I)
_OUTFIT = re.compile(r"\b(?:wears?|wearing|dressed|outfit|costume|clothes|attire|clothing|"
                     r"top|shirt|blouse|dress|trousers|jeans|shoes|sneakers)\b", re.I)
_STATIC = re.compile(r"\b(?:tabby|house-cat|pear-shaped|amber eyes|green eyes|fair[- ]skin(?:ned)?|"
                     r"upright ears|copper[- ]red|slim build|ringed tail|lettering on the chest|"
                     r"pink nose|chubby cheeks)\b", re.I)
_SHOT = re.compile(r"\bShots?\s+\d+\b", re.I)
_ATTACHED_GLOSS = re.compile(r"(<Picture \d+>)\s+\(([^()]*)\)")
_BEFORE_STATIC = re.compile(r"(<Picture \d+>)(?::\s+|,\s+featuring\s+)(.+)", re.I)
_BASELINE = re.compile(
    r"\b(?:hoodie|T-shirt|hind legs|furry (?:front )?paws|reference sheet|background|"
    r"body proportions|appearance|fixed identity|facial features|standing height|"
    r"clothing|fur color|fur pattern|base identity|cropped hem)\b", re.I)


def _sentences(line):
    return re.split(r"(?<=[.!?])\s+(?=[A-Z<\[])", line)


def _lettering(original, result, key):
    """Only retain garment lettering already specified for this role."""
    if key not in ("milo", "leo") or not re.search(r"\b(?:chest|lettering|reading|printed)\b", original, re.I):
        return result
    for quote in dict.fromkeys(QUOTED_LITERAL.findall(original)):
        if quote[1:-1].rstrip(".") == key.upper() and original.count(quote) > result.count(quote):
            position = "chest " if re.search(r"\bchest\b", original, re.I) else ""
            result += f" Keep the {position}lettering {quote}" + ("" if quote[-2] == "." else ".")
    return result


def _scene_detail(clause, key):
    """Return the scene-specific tail of a definition, retaining its qualifiers."""
    # Parallel identity/outfit descriptions: the second clause belongs
    # to the other reference even if the outfit is completely unfamiliar.
    link = re.search(r"<Picture \d+>,?\s+(?:and whose|while her|and his|and her)\s+(.+)", clause)
    if link and MEDIA.search(link[1]):
        return link[1]
    if re.fullmatch(r".{0,80}\b(?:clothing|proportions|appearance)\b(?:,?\s+(?:and )?body proportions)?"
                    r",?\s+(?:defined by|comes? from) <Picture \d+>\.?", clause, re.I) and not _DETAIL.search(clause):
        return ""
    match = _DETAIL.search(clause)
    if key == "woman":
        outfit = _OUTFIT.search(clause)
        if outfit and (not match or outfit.start() < match.start()):
            match = outfit
    # The first name can be printed on the original shirt. A second print
    # can belong to a new garment or prop and must stay attached to it.
    for number, quote in enumerate(QUOTED_LITERAL.finditer(clause)):
        if number == 0 and quote[0][1:-1].rstrip(".") == key.upper():
            continue
        if not match or quote.start() < match.start():
            start = clause.rfind(",", 0, quote.start()) + 1
            if start:
                return clause[start:].strip()
    if not match:
        return ""
    if _SHOT.search(clause) and not _STATIC.search(clause):
        return clause
    if _PAIR.search(clause) and (action := re.search(r"\b(?:gripping|holding|carrying)\b.*", clause)):
        return action[0]
    exclusion = re.search(r"\b(?:without (?:any )?|no )(?:white )?headband\b", clause, re.I)
    if exclusion and match[0].lower() == "headband":
        return exclusion[0]
    if not _STATIC.search(clause[:match.start()]) and not clause.startswith("<Subject "):
        return clause
    # A list of physical features often ends with a costume or a prop.
    prefix = clause[:match.start()]
    starts = list(re.finditer(r"(?:,\s+|\bwhose\s+|\band\s+|\bwearing\s+|\bwith\s+|\bplus\s+)(?=[^,;]*$)", prefix))
    start = starts[-1].end() if starts else 0
    # A separate image may introduce the state before the costume itself.
    source = re.search(r"(?:,\s+|;\s+)((?:as )?(?:shown in|from) <Picture \d+>\s+[^,]*)$", prefix)
    if source:
        start = source.start(1)
    if prefix.rfind("(") > prefix.rfind(")"):
        before = prefix[:prefix.rfind("(")]
        start = max(before.rfind(",") + 1, before.rfind(" with ") + 6 if " with " in before else 0)
    if prefix.rfind(")") >= start:
        start = prefix.rfind(")") + 1
    if not start and clause.startswith("<Subject "):
        # The state may already precede the identity reference.
        return re.sub(r"^<Subject \d+>\s*(?:is\s+|:\s*)?", "", clause).strip()
    return clause[start:].strip()


def scene_details(line, key, label=None):
    """Keep explicitly scoped states, equipment, visible text and outfit changes."""
    def gloss(match):
        if not _STATIC.search(match[2]) or _DETAIL.search(match[2]) or MEDIA.search(match[2]):
            return match[0]
        return match[1]

    line = _ATTACHED_GLOSS.sub(gloss, line)
    parts = []
    for index, sentence in enumerate(_sentences(line)):
        # New writers put the uses in separate sentences. Preserve them even
        # for a new prop or action we have never encountered before.
        independent = (index and not _STATIC.search(sentence) and not _PAIR.search(sentence)
                       and not _BASELINE.search(sentence))
        if independent or (label and not sentence.startswith("<Subject ") and
                           any(m[0] != label for m in MEDIA.finditer(sentence)) and not _STATIC.search(sentence)):
            parts.append(sentence)
            continue
        fragments = []
        for clause in sentence.split("; "):
            cut = _BEFORE_STATIC.search(clause)
            if cut and _STATIC.search(cut[2]) and cut[1] != label:
                # "... whose costume comes from <Picture N>: [fixed body], [costume]".
                # Keep both the link and the scene part of the list after it.
                phase = _scene_detail(clause[:cut.end(1)], key)
                tail = _scene_detail(cut[2], key)
                value = ": ".join(v for v in (phase, tail) if v)
            elif (label and not clause.startswith("<Subject ") and
                  any(m[0] != label for m in MEDIA.finditer(clause)) and not _STATIC.search(clause)):
                value = clause
            else:
                value = _scene_detail(clause, key)
            if label and label in value:
                value = re.sub(r"(?:,?\s+(?:defined by|from|shown in|as depicted in))?\s*"
                               + re.escape(label), "", value).strip()
            value = re.sub(r"^<Subject \d+>\s*(?:is\s+|:\s*)?", "", value).strip()
            value = value.rstrip(".,;")
            if value and not re.fullmatch(r"clothing(?:,? and body proportions)?", value, re.I):
                fragments.append(value)
        if fragments:
            parts.append("; ".join(fragments) + ".")
    return motion(" ".join(parts), {key}, subject=key)


def h3_identity(line, subject, label, role):
    media = list(dict.fromkeys(m[0] for m in MEDIA.finditer(line)))
    if role["text"] in line:
        if len(media) == 1 and label != media[0]:
            return line.replace(media[0], label)
        if label in line:
            return line
    if len(media) > 1 and not _STATIC.search(line):
        return line + " " + role["text"]
    detail = scene_details(line, role["role"], media[0] if len(media) == 1 else label)
    # In a single-image draft an incorrect number is replaced by the frozen
    # binding. In a mixed reference preserve every other scene source.
    if len(media) > 1:
        missing = [item for item in media if item != label and item not in detail]
        if missing:
            if not detail:
                detail = "Also follow " + ", ".join(missing) + "."
            else:
                detail = "Scene reference " + ", ".join(missing) + ": " + detail
    result = f"{subject} from {label}: {role['text']}"
    if not role["grid"]:
        result += " Ignore the studio layout and static pose."
    if detail:
        result += (" Scene details: " if detail[0].islower() else " ") + detail
    return _lettering(line, result, role["role"])


def retained_use(note, key, label):
    """Preserve changes, temporal qualifications and other reference links in retention."""
    content = note.strip(" -–—")
    if content.startswith("Keep the reference ") and "throughout all motion." in content:
        return content.partition("throughout all motion.")[2].strip()
    return scene_details(content, key, label)


def happy_identity(line, label, role):
    if role["text"] in line:
        return line
    first, *more = _sentences(line)
    # Ignore/use instructions and subsequent scene-specific sentences belong
    # to this reference. Preserve them independently of the appearance.
    uses = [s for s in more if not (_PAIR.search(s) and not _SCOPE.search(s))]
    scope = _SCOPE.search(first)
    use = " " + scope[0] if scope else (" reference" if any(_SCOPE.search(s) for s in uses) else " wherever visible")
    if scope:
        first = first[:scope.start()] + first[scope.end():]
    extra = scene_details(first, role["role"])
    if extra:
        uses.insert(0, ("Scene details: " if extra[0].islower() else "") + extra)
    if not any(re.search(r"\bignore\b", item, re.I) for item in uses):
        uses.append("Ignore the studio layout and static pose.")
    result = " ".join([f"{label}{use}: {role['text']}", *uses])
    return _lettering(line, result, role["role"])


def grid_identity(line, roles):
    """Strip only static parenthetical role glosses. The grid is also the set and props."""
    original = line
    for role in roles:
        name = re.escape(role["role"])
        def replace(match):
            detail = match[2]
            if not _STATIC.search(detail):
                return match[0]
            scene = scene_details(detail, role["role"])
            return match[1] + (f" ({scene.rstrip('.')})" if scene else "")
        line = re.sub(rf"\b({name})\s+\(([^()]+)\)", replace, line, flags=re.I)
    if {"milo", "leo"} <= {r["role"] for r in roles}:
        line = " ".join(s for s in _sentences(line)
                        if not (s.startswith("Both cats ") and _PAIR.search(s) and not _DETAIL.search(s)))
    for role in roles:
        if role["text"] not in line:
            line += " " + role["text"]
        line = _lettering(original, line, role["role"])
    return line


_FEATURE = re.compile(
    r"\b(?:(?:amber|green|golden|hazel|emerald[- ]green)\s+(eyes?)|"
    r"(?:chubby(?: orange)?|round|plump|full|narrow|oval)\s+(cheeks?|jaw|(?:wet |damp )?face)|pink\s+(nose))\b"
    r"(?![- ](?:sticker|print|drawing|mask|poster|patch|button|logo|toy|paint|pattern)\b)", re.I)
_PROTECTED = re.compile(r"<d>.*?</d>|" + QUOTED_LITERAL.pattern, re.S)
_ACTOR = re.compile(r"<Subject \d+>|\b(?:MILO|LEO|woman|owner|dog|boy|girl|man|child|baker|neighbor)\b", re.I)
_OWNED = re.compile(
    r"(?:^['’]s|\b(?:his|her|its))\s+(?:[\w-]+,?\s+){0,3}"
    r"(?:(?:face|eyes?|cheeks?|nose|jaw|fur|ears?),?\s+and\s+)?$", re.I)
_EXPRESSION = re.compile(
    r"\s+(?:narrow|widen|wide|open|clos|quiver|trembl|shak|squint|blink|lock|fix|flash|dart|water|"
    r"twitch|glanc|stare|glare|look|filled|focused|tracking|bright|visible|squeez|half-|turn|"
    r"flying|blown|relaxed|lighting|flat|shrinking)", re.I)
_DESCRIBED = re.compile(r"(?:\bwith|,)\s+(?:wide|narrowed|focused|puffed|crinkled|drooped|sparkling|"
                        r"widened|half-lidded|alert|squinting)\b(?:,?\s+[\w-]+){0,3}\s+$", re.I)


def has_features(text):
    return bool(_FEATURE.search(text))


def motion(text, actors, *, subject=None):
    """Remove static qualifiers only when a fixed actor owns the feature.

    Keep each literal opaque and do not infer ownership across sentence/shot
    boundaries. A blink, a smile or a quivering jaw is still the same action.
    """
    if not actors or not _FEATURE.search(text):
        return text
    masked = _PROTECTED.sub(lambda m: " " * len(m[0]), text)
    actors = {name.casefold() for name in actors}
    chunks = []
    offset = 0
    for match in _FEATURE.finditer(masked):
        line = masked[masked.rfind("\n", 0, match.start())+1:match.start()]
        sentence = re.split(r"[.!?]\s+", line)[-1]
        # Only a leading pronoun may carry the subject across a sentence
        # boundary, and never across a shot/line boundary.
        pronoun = re.match(r"^(?:(?:(?:during|at|by|from)\b|\w+ing\b)[^,]+,\s*)?(?:his|her|its|it|he|she)\b",
                           sentence, re.I)
        context = line if pronoun else sentence
        people = list(_ACTOR.finditer(context))
        of_actor = re.match(r"\s+of\s+(" + _ACTOR.pattern + ")", masked[match.end():], re.I)
        if of_actor:
            if of_actor[1].casefold() in actors:
                chunks.extend((text[offset:match.start()], text[match.start(match.lastindex):match.end()]))
                offset = match.end()
            continue
        if not people and not subject:
            # "With his eyes narrowed, MILO ..." also identifies the actor.
            ahead = re.split(r"[.!?\n]", masked[match.end():match.end()+90])[0]
            actor = _ACTOR.search(ahead)
            if actor and actor[0].casefold() in actors and re.search(r",\s*$", ahead[:actor.start()]):
                chunks.extend((text[offset:match.start()], text[match.start(match.lastindex):match.end()]))
                offset = match.end()
            continue
        if people and people[-1][0].casefold() not in actors:
            continue
        link = context[people[-1].end():] if people else context
        expression = _EXPRESSION.match(masked[match.end():])
        if not (_OWNED.search(link) or _DESCRIBED.search(link) or
                (expression and re.search(r"(?:\b(?:with|and)|,)\s+(?:[\w-]+,?\s+){0,3}$", link, re.I))):
            continue
        chunks.extend((text[offset:match.start()], text[match.start(match.lastindex):match.end()]))
        offset = match.end()
    return "".join(chunks) + text[offset:]
