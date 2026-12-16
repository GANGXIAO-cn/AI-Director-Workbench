"""Translate only H3 media references at the package boundary."""
import re

FORMAT = "h3_official"
KINDS = {"Picture": "图片", "Video": "视频", "Audio": "音频"}
MEDIA = re.compile(r"<(Picture|Video|Audio) (\d+)>")
LABEL = re.compile(r"(图片|视频|音频)(\d+)")


# H3 preserves original spoken lines and visible lettering in quotes.
QUOTED_LITERAL = re.compile(r""""[^"\n]*"|“[^”\n]*”|‘[^’\n]*’|「[^」\n]*」|『[^』\n]*』|(?<!\w)'[^'\n]+'(?!\w)""")
HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")


def has_unquoted_chinese(text):
    return bool(HAN.search(QUOTED_LITERAL.sub("", text)))


def package_text(text):
    return MEDIA.sub(lambda match: KINDS[match[1]] + match[2], text)


def native_label(label):
    match = LABEL.fullmatch(label)
    if match:
        kind = next(kind for kind, prefix in KINDS.items() if prefix == match[1])
        return f"<{kind} {match[2]}>"
    return label


def audio_sections(text):
    """Return only the editable audio suffix, leaving all picture edits in place."""
    header = r"^Sound:" if text.startswith("Reference media:") else r"^overall_soundscape:"
    boundary = re.search(header, text, re.M)
    return text[boundary.start():] if boundary else ""


def restore_audio(text, previous):
    current = audio_sections(text)
    if not current:
        raise ValueError("请先补齐本段声音栏目")
    # Don't overwrite a new sound direction entered manually while muted.
    muted = (r"Sound:\s*Silent\s*Music:\s*None" if current.startswith("Sound:") else
             r"overall_soundscape:\s*(?:N/A|Silent)\s*non_diegetic_music:\s*N/A")
    if not re.fullmatch(muted, current.strip(), re.I):
        return text
    if (previous and previous.partition(":")[0] == current.partition(":")[0]
            and not re.fullmatch(muted, previous.strip(), re.I)):
        return text[:-len(current)] + previous
    # Originally silent drafts have no earlier take. Refer to the approved
    # shot directions without inventing new dialogue, music, or effects.
    cue = "Follow the approved shot-by-shot sound design."
    return text[:-len(current)] + ("Sound:\n" + cue + "\nMusic: None" if current.startswith("Sound:") else
                                   "overall_soundscape:\n" + cue + "\n\nnon_diegetic_music:\nN/A")


def set_audio(text, change, silent):
    if change.get("silent") is False and not silent:
        return restore_audio(text, None)
    if text.startswith("Reference media:"):
        if silent:
            text = re.sub(r"(?ms)^Sound:.*?(?=^Music:)", "Sound:\nSilent\n", text)
        if "bgm" in change or silent:
            music = (change.get("music_description") or "").strip() if change.get("bgm") and not silent else "None"
            if not music or has_unquoted_chinese(music):
                raise ValueError("请填写本段英文配乐描述")
            text = re.sub(r"(?ms)^Music:.*\Z", lambda _: "Music: " + music, text)
        return text
    if silent:
        text = re.sub(r"(?ms)^overall_soundscape:[^\n]*\n?.*?(?=^non_diegetic_music:)", "overall_soundscape:\nN/A\n\n", text)
    if "bgm" in change or silent:
        music = (change.get("music_description") or "").strip() if change.get("bgm") else "N/A"
        if not music:
            raise ValueError("请填写本段配乐描述")
        text = re.sub(r"(?ms)^non_diegetic_music:.*\Z", lambda _: "non_diegetic_music:\n" + music, text)
    return text
