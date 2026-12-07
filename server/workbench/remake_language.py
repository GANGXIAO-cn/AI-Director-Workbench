"""Language of director-facing remake observations and generation prompts."""
from copy import deepcopy
import json
import re

from .errors import Rejected
from .executors.base import ExecRequest

TIME_PREFIX = re.compile(r"^(?:At )?(\d+:\d{2}\.\d+-\d+:\d{2}\.\d+:)\s*")
HAN = re.compile(r"[\u3400-\u9fff]")


def needs_chinese(text):
    # Keep production codes, acronyms and character names such as S01, MILO and LEO.
    words = re.findall(r"[A-Za-z]*[a-z]{2,}[A-Za-z]*", text)
    return bool(words) and (not HAN.search(text) or len(words) > 1)


def split_timed_line(line):
    time = TIME_PREFIX.match(line)
    return (time[1] + " ", line[time.end():]) if time else ("", line)


def translate(store, state, texts, english=False):
    strings = list(dict.fromkeys(t for t in texts if (HAN.search(t) if english else needs_chinese(t))))
    if not strings:
        return {}
    executor, model = store._resolve_role(state, "writing")
    items = {f"t{i}": text for i, text in enumerate(strings)}
    instruction = ("Translate the generation instructions into English." if english else
                   "把每项完整翻成自然的简体中文。名称译成简短名词，不写成指令。")
    prompt = (instruction + " 这是文字翻译。逐项保留事实、动作顺序、全部时间点、数量、否定和方位；"
              "保留 MILO、LEO 等专名和段号。不得新增观察。按原键返回 JSON。\n"
              + json.dumps(items, ensure_ascii=False))
    schema = dict(type="object", properties={key:{"type":"string"} for key in items},
                  required=list(items), additionalProperties=False)
    request = ExecRequest("remake-language", "create", "draft", prompt, schema, "ephemeral",
                          store._dir(state["id"])/"language_runs", model=model, timeout=180)
    result = store._model_call(state, "writing", executor, request)
    if not result.ok:
        raise Rejected(result.diagnostic or "拉片文字翻译失败")
    out = result.structured or {}
    translated = {}
    for key, text in items.items():
        value = out.get(key)
        if not isinstance(value,str) or not value.strip() or (bool(HAN.search(value)) == english):
            raise Rejected("翻译回包缺少指定语言的文字，已保留原始识别结果")
        translated[text] = value.strip()
    return translated


def localize_display(store, state):
    """Translate only generated display fields. Keep original vision evidence and production choices."""
    texts = []
    names = {}
    for asset in state.get("assets", []):
        if asset.get("isAddedRole"):
            continue
        orig = asset["origName"]
        texts.append(orig)
        note = asset.get("boundAssetNote","")
        if note.startswith("差异化方案："):
            texts.append(note.removeprefix("差异化方案："))
        if not asset.get("boundLibraryId"):
            name = asset.get("boundAssetName","")
            # Older cards used the first 24 characters of a long design instruction as the name.
            design_body = note.removeprefix("差异化方案：") if note.startswith("差异化方案：") else ""
            if name and len(design_body) > 24 and name == design_body[:24]:
                names[asset["id"]] = orig
            elif name:
                texts.append(name)
                names[asset["id"]] = name
    observations = state.get("backgroundDescriptions",{}).values()
    for obs in observations:
        texts.append(obs.get("brief",""))
        texts.extend(split_timed_line(line)[1] for line in obs.get("lines",[]))
    localized = translate(store,state,texts)
    for asset in state.get("assets",[]):
        if asset.get("isAddedRole"):
            continue
        orig = asset["origName"]
        new = localized.get(orig,orig)
        if new != orig:
            asset["origName"] = new
            asset["title"] = asset.get("title","").replace(orig,new,1)
        if asset["id"] in names:
            name = names[asset["id"]]
            new_name = localized.get(name,name)
            asset["boundAssetName"] = new_name
            if asset["title"].endswith(" → " + name):
                asset["title"] = asset["title"][:-len(name)] + new_name
        note = asset.get("boundAssetNote","")
        if note.startswith("差异化方案："):
            design = note.removeprefix("差异化方案：")
            asset["boundAssetNote"] = "差异化方案：" + localized.get(design,design)
    for obs in observations:
        obs["brief"] = localized.get(obs.get("brief",""),obs.get("brief",""))
        lines = []
        for line in obs.get("lines",[]):
            prefix, content = split_timed_line(line)
            lines.append(prefix + localized.get(content,content))
        obs["lines"] = lines
        for interval in obs.get("intervals",[]):
            interval["tag"] = interval["tag"].removeprefix("At ")
        if obs.get("soundscape") == "Source has audio; frame-only analysis did not hear sound or dialogue.":
            obs["soundscape"] = "原片有音轨，本次仅观察画面，未分析声音或对白。"
        elif obs.get("soundscape") == "No source audio track.":
            obs["soundscape"] = "原片无音轨。"
    return state


def localize_saved(store, original):
    changed = localize_display(store,deepcopy(original))
    if changed == original:
        return original
    with store._get_state_lock():
        latest = store.load(original["id"])
        previous = {a["id"]:a for a in original["assets"]}
        current = {a["id"]:a for a in latest["assets"]}
        for asset in changed["assets"]:
            key = asset["id"]
            if key in current:
                for field in ("origName","title","boundAssetName","boundAssetNote"):
                    before = previous[key].get(field)
                    if before != asset.get(field) and current[key].get(field) == before:
                        current[key][field] = asset[field]
        for sid,obs in changed["backgroundDescriptions"].items():
            if latest["backgroundDescriptions"].get(sid)==original["backgroundDescriptions"][sid]:
                latest["backgroundDescriptions"][sid] = obs
        return store.save(latest)
