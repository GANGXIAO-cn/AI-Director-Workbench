"""Render frozen role and media bindings separately from the writer's editable content."""
from copy import deepcopy
import re

from . import officialh3, videoformats
from .errors import Rejected

GUIDE = """只交一个 JSON 对象，不写栏目头、主体号、素材号、镜号或时间码。按冻结分镜的窗口顺序交稿。
{"draft":{"summary":"英文故事和拍法","uses":["按实际附件顺序逐项说明英文用途，固定身份图留空字符串"],
"events":[{"action":[{"role":"从出镜名单选择"}," hands the key to ",{"role":"接收者"},"."],"changes":[]}],
"soundscape":"英文环境声及动作声音","music":"None"}}
每个窗口一个事件。role 从该窗口 visibleRoles 选择，包括实际出镜的配角和无独立身份图的群众角色。action 可用纯英文句，互动按发生顺序交文字与角色对象，也可用 {"asset":"已绑定素材的 assetVersionId"} 指定道具。
每个窗口的 changes 只列此时适用的临时外观，如 {"role":"角色键","text":"英文变化及触发条件","asset":"可选补充图的 assetVersionId"}。
连续窗口沿用同一变化就重复同一项，系统在开头合并范围。服装、伤痕、污渍和状态仅填 changes。
固定外观由工作台逐字提供，禁止改写、翻译或重复。动作、摘要、保留栏、风格、负面词及备注不得再描述外观。
保留动作、表情、机位、声音和原语言对白、价格及画面文字。素材用途只说明所用物件或用途。"""


def paired(standards):
    return standards.get("appearanceSchema") == 2 or any(
        "video_en" in r for r in standards.get("roles", {}).values())


def exact(record, name, language):
    text = record.get("video_" + language)
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"{name} 缺少{'英文' if language=='en' else '中文'}外观定稿")
    if record.get("video_en_version") and record["video_en_version"] != record.get("video_zh_version"):
        raise ValueError(f"{name} 中英文定稿版本不一致")
    return text


def standards_for(standards, labels, scopes, grid):
    rows = []
    for key,label in labels.items():
        role = standards.get("roles",{}).get(key,{})
        rows.append(dict(role=key, label=label, grid=grid, text=exact(role,key,"en"),
                         source=exact(role,key,"zh") if standards.get("appearanceSchema")==2 else role.get("video_zh",""), version=role.get("video_zh_version"),
                         imageSha=role.get("sha256"), shots=list(scopes.get(key,[])), paired=True))
    for key,pair in standards.get("pair_rules",{}).items():
        members = key.split("+")
        if len(members)<2 or not set(members)<=labels.keys():
            continue
        common = set.intersection(*(set(scopes.get(m,())) for m in members))
        if common:
            row = next(r for r in rows if r["role"] == members[0])
            row.setdefault("pairs",[]).append(dict(key=key,text=exact(pair,key,"en"),
                source=exact(pair,key,"zh"),shots=sorted(common),version=pair.get("video_zh_version")))
    return rows


def image_text(raw, records, *, english=False, pairs=()):
    lines = [r["en" if english else "text"] for r in records] + list(pairs)
    if any(not line for line in lines):
        raise Rejected("缺少出镜角色本次语言的外观定稿")
    prefix = "\n".join(dict.fromkeys(lines))+"\n"
    body = raw.removeprefix(prefix)
    if any(line in body for line in lines):
        raise Rejected("固定原文由系统放在开头，请只填写本图变化和动作")
    return prefix + body


def scaffold(roles, refs, windows):
    bindings = {r["label"]:r for r in refs}
    prepared = []
    for r in roles:
        ref = bindings.get(r["label"])
        if not ref or ref["kind"] != "image" or bool(ref.get("grid")) != bool(r["grid"]):
            raise ValueError(f'{r["role"]} 缺少对应的身份原图或格图')
        if not r["grid"] and r.get("imageSha") and ref.get("sha256") != r["imageSha"]:
            raise ValueError(f'{r["role"]} 的身份原图与本集基准不符')
        prepared.append(dict(r,asset=ref["assetVersionId"]))
    return dict(roles=prepared, windows=[{k:w[k] for k in ("id","duration_ms","continuation","gridCell","visibleRoles") if k in w}
               for w in windows], subjects=[r["assetVersionId"] for r in refs])


def with_cast(spec, shots):
    """Read missing cast from the same frozen board, never from the submitted draft."""
    contract = spec.get("assembly")
    if not contract or spec.get("restoredDigest"):
        return spec
    cast = {s["id"]:s["visibleRoles"] for s in shots if isinstance(s.get("visibleRoles"), list)}
    windows = [dict(w, visibleRoles=cast[w["id"]]) if w["id"] in cast and "visibleRoles" not in w else w
               for w in contract["windows"]]
    return dict(spec, assembly=dict(contract, windows=windows))


def _cast_by_window(roles, refs, names, windows):
    fixed = {r["role"].casefold():r for r in roles}
    identities = {}
    for ref in refs:
        if ref.get("kind") == "image" and not ref.get("grid") and "identity" in ref.get("usage", ()):
            for role in ref.get("subjectIds", ()):
                identities.setdefault(role.casefold(), []).append(ref)
    result = []
    for w in windows:
        actors = {}
        visible = w.get("visibleRoles")
        if visible is None:
            visible = [r["role"] for r in roles if w["id"] in r["shots"]]
        for key in visible:
            role = fixed.get(key.casefold())
            if role:
                if w["id"] in role["shots"]:
                    actors[key] = actors[role["role"]] = role["role"] if role["grid"] else names[role["asset"]]
                continue
            images = identities.get(key.casefold(), [])
            if not images:
                actors[key] = key.replace("_", " ")
                continue
            matches = [r for r in images if not r.get("shots") or w["id"] in r["shots"]]
            if len(matches) != 1:
                raise ValueError(f'{w["id"]} 的 {key} 身份图与出镜范围不一致')
            actors[key] = names[matches[0]["assetVersionId"]]
        result.append(actors)
    return result


def fragments(contract):
    for role in contract["roles"]:
        yield role["text"]
        for pair in role.get("pairs",[]):
            yield pair["text"]


def check(entry, original=None):
    contract = (original or entry).get("assembly")
    if not contract:
        return
    if entry.get("assembly") != contract:
        raise ValueError("固定角色依据只读")
    records = {r["assetVersionId"]:r for r in entry["refs"]}
    for role in contract["roles"]:
        ref = records.get(role["asset"])
        if not ref or ref.get("kind") != "image" or bool(ref.get("grid")) != role["grid"]:
            raise ValueError(f'{role["role"]} 必需原图不能省略或替换')
        if role["label"]!=ref["label"]:
            raise ValueError(f'{role["role"]} 的引用位置与原图不一致')
        if not role["grid"] and role.get("imageSha") and ref.get("sha256") != role["imageSha"]:
            raise ValueError(f'{role["role"]} 原图指纹不符')
    text = entry["txt"]
    head = (original or entry).get("lockedHeader","")
    if not head or not text.startswith(head) or entry.get("lockedHeader")!=head:
        raise ValueError("固定区只读，请在本次变化或镜头中修改")
    for phrase in fragments(contract):
        if head.count(phrase)!=1 or text.count(phrase)!=1:
            raise ValueError("固定外观须在开头逐字出现一次")
    from .fixedprose import motion
    roles=contract["roles"]
    actors={r["role"] for r in roles}
    actors.update(r["label"] for r in roles)
    if not entry.get("restored"):
        for w in contract["windows"]:
            actors.update(key.replace("_", " ") for key in w.get("visibleRoles") or ())
        for i,aid in enumerate(contract["subjects"],1):
            ref = records.get(aid, {})
            if "identity" in ref.get("usage", ()):
                actors.add(videoformats.native_label(ref["label"]) if entry.get("prompt_format")=="happywan"
                           else f"<Subject {i}>")
    for line in head.splitlines():
        if any(r["text"] in line for r in roles):
            actors.update(re.findall(r"<Subject [0-9]+>|Image [0-9]+",line))
    if "woman" in actors:
        actors.add("owner")
    body=text[len(head):]
    marker="Story and camera:" if entry.get("prompt_format")=="happywan" else "summary:"
    _,found,events=body.partition(marker)
    if not found:
        raise ValueError("可变区缺少故事和镜头栏目")
    if actors:
        plain=officialh3.QUOTED_LITERAL.sub("",events)
        owners="|".join(map(re.escape,sorted(actors,key=len,reverse=True)))
        if motion(plain,actors)!=plain or re.search(
                rf"(?<![\w])(?:{owners})(?![\w])(?:,? (?:is |still )?(?:wears?|wearing|dressed in)\b|"
                r"[, ]+(?:is )?(?:an? |the )?(?:fat orange tabby|(?:lean )?brown.grey tabby|normal house.cat size)\b)",
                plain,re.I):
            raise ValueError("镜头只写事件，外观和服装变化请移到开头")
    if original and [(r["assetVersionId"],r["label"]) for r in original["refs"]] != [
            (r["assetVersionId"],r["label"]) for r in entry["refs"]]:
        raise ValueError("请使用素材绑定操作调整顺序")


def _body(value, names, actors):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value,list):
        raise ValueError("每个镜头需要提供事件")
    out = []
    for part in value:
        if isinstance(part,str):
            if "\n" in part or re.search(r"<(?:Subject|Picture|Audio|Video) \d+>|\[Shot \d+\]|\b(?:Image|Video|Audio) \d+\b",
                                         officialh3.QUOTED_LITERAL.sub("",part)):
                raise ValueError("正文只交事件，素材和镜头引用由系统填写")
            out.append(part)
        elif isinstance(part,dict) and set(part)=={"role"} and isinstance(part["role"],str):
            if part["role"] not in actors:
                raise ValueError(f'角色 {part["role"]} 不在当前镜头的出镜名单中')
            out.append(actors[part["role"]])
        elif isinstance(part,dict) and set(part)=={"asset"} and part["asset"] in names:
            out.append(names[part["asset"]])
        else:
            raise ValueError("请使用当前镜头已绑定的出镜角色或道具")
    result = "".join(out).strip()
    if not result:
        raise ValueError("可写栏目不能留空")
    return result


DRAFT_TYPE_ERROR = ("draft 必须是分栏对象，不能把整篇稿件放进一个字符串。"
                    "请保留原稿内容，分成 summary、uses、events、soundscape 和 music，逐个窗口填写 action 与 changes。")


def event_shape_error(events):
    if not isinstance(events, list) or any(not isinstance(e,dict) or "action" not in e for e in events):
        return "events 必须是逐镜对象数组，每个窗口分别填写 action 与 changes"
    invalid = []
    for number, event in enumerate(events, 1):
        changes = event.get("changes", [])
        if not isinstance(changes, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("role"), str) or not item.get("text")
            for item in changes
        ):
            invalid.append(str(number))
    if invalid:
        return ("窗口 " + "、".join(invalid) + " 的 changes 格式错误。每项都须用对象填写 role 和 text，"
                "不能只填描述字符串。role 取该窗口实际角色键，text 写英文临时变化。无变化填空数组。")
    return ""


def render(entry, spec):
    contract = deepcopy(spec["assembly"])
    draft = deepcopy(entry["draft"])
    if isinstance(draft, str):
        from .intake import legacy_value
        draft = legacy_value(draft)
    if not isinstance(draft, dict):
        raise ValueError(DRAFT_TYPE_ERROR)
    fmt, refs = spec["prompt_format"], deepcopy(spec["refs"])
    happy = fmt=="happywan"
    windows = contract["windows"]
    events = draft.get("events",[])
    if problem := event_shape_error(events):
        raise ValueError(problem)
    if not windows or len(events)!=len(windows):
        raise ValueError("事件数量与本段分镜窗口不一致")
    uses = draft.get("uses", [])
    ids = contract["subjects"]
    if not isinstance(uses,list) or len(uses)!=len(ids):
        raise ValueError("请按附件顺序逐项填写素材用途")
    usage = dict(zip(ids,uses))
    media = {r["assetVersionId"]:(videoformats.native_label if happy else officialh3.native_label)(r["label"]) for r in refs}
    if set(ids) != media.keys():
        raise ValueError("引用与素材清单不一致")
    names = {aid:media[aid] if happy else f"<Subject {i}>" for i,aid in enumerate(ids,1)}
    roles = contract["roles"]
    casts = _cast_by_window(roles, refs, names, windows)
    actors = {key:name for cast in casts for key,name in cast.items()}
    # A same-shot continuation has its own window but no new shot number.
    numbers = []
    for w in windows:
        numbers.append(1 if not numbers else numbers[-1]+int(w.get("continuation")!="same"))
    def scope(shots):
        active = list(dict.fromkeys(n for n,w in zip(numbers,windows) if w["id"] in shots))
        return " in shots " + ", ".join(map(str,active)) if active else ""
    lines = []
    for ref in refs:
        key = ref["assetVersionId"]
        who = [r for r in roles if r["asset"]==key]
        lead = media[key] if happy else names[key]+" from "+media[key]
        details = []
        if ref.get("grid"):
            details.append("Nine-panel storyboard. Each panel is a separate visual reference.")
        for r in who:
            details.append("Identity"+scope(r["shots"])+". "+r["text"])
        if not who or ref.get("grid"):
            use = usage[key]
            if use:
                details.append(_body(use,names,actors))
            elif not ref.get("grid"):
                raise ValueError("未注明素材用途："+ref["label"])
        lines.append(lead+": "+" ".join(details))
    lines.extend(p["text"] for r in roles for p in r.get("pairs",[]))
    locked = ("Reference media:\n" if happy else "subject_definitions:\n")+"\n".join(lines)+"\n"
    changes, actions, clock = {}, [], 0
    for i,(event,w,n) in enumerate(zip(events,windows,numbers)):
        visible = casts[i]
        local = {r["assetVersionId"]:names[r["assetVersionId"]] for r in refs
                 if not r.get("shots") or w["id"] in r["shots"]}
        try:
            action = _body(event["action"], local, visible)
        except ValueError as exc:
            raise ValueError(f'第 {n} 镜（{w["id"]}）：{exc}') from exc
        for item in event.get("changes",[]):
            key = item["role"]
            if key not in visible:
                raise ValueError("临时外观须对应本镜实际出镜的角色")
            aid = item.get("asset")
            if aid and aid not in local:
                raise ValueError("临时变化引用的补充图未绑定")
            change = (key,visible[key],_body(item["text"],local,visible),aid)
            runs = changes.setdefault(change,[])
            if runs and runs[-1][1]+1==i:
                runs[-1][1]=i
            else:
                runs.append([i,i])
        stop = clock+w["duration_ms"]
        marker = f"[Shot {n}] " if not i or numbers[i-1]!=n else ""
        window = f"{clock/1000:g}–{stop/1000:g} s"
        cell = f"Panel {w['gridCell']}. " if w.get("gridCell") else ""
        actions.append(marker+window+" | "+cell+action)
        clock = stop
    extra = []
    for (key,actor,text,aid),runs in changes.items():
        for start,end in runs:
            left = sum(w["duration_ms"] for w in windows[:start])
            right = sum(w["duration_ms"] for w in windows[:end+1])
            source = " from "+media[aid] if aid else ""
            extra.append(f"Temporary change for {actor} ({left/1000:g}–{right/1000:g} s){source}: {text}")
    summary = _body(draft["summary"],names,actors)
    sound = _body(draft["soundscape"],names,actors)
    music = _body(draft.get("music") or "None",names,actors)
    if happy:
        body = ["Story and camera:",summary,"Shots:",*actions,"Sound:",sound,"Music: "+music]
    else:
        body = ["summary:",summary,"retention_analysis:","Preserve the defined identities and scoped changes.",
                "detailed_description:",*actions,"overall_soundscape:",sound,"non_diegetic_music:",
                "N/A" if music=="None" else music]
    result = dict(entry, txt=locked+"\n".join(extra+body), lockedHeader=locked, assembly=contract, draft=draft,
                  refs=refs, prompt_format=fmt, materialUses=deepcopy(spec.get("materialUses",[])))
    check(result)
    return result


def rebind(entry, refs, *, replace=None, purpose=None):
    """Media tags are typed tokens. They never share a namespace with dialogue or numbers."""
    from .stages import expected_labels
    from .materialcontext import binding_context
    spec = deepcopy(entry)
    contract = spec["assembly"]
    draft = spec.get("draft")
    ids = contract["subjects"]
    before = {r["assetVersionId"]:r for r in entry["refs"]}
    after = {r["assetVersionId"]:r for r in refs}
    old = next(iter(before.keys()-after.keys()),None)
    new = next(iter(after.keys()-before.keys()),None)
    if old and any(r["asset"]==old and not r["grid"] for r in contract["roles"]):
        raise Rejected("固定角色标准身份原图不能移除或替换")
    suffix = entry["txt"][len(entry["lockedHeader"]):]
    happy = entry["prompt_format"]=="happywan"
    if old:
        i = ids.index(old)
        if new:
            ids[i] = new
            for r in contract["roles"]:
                if r["asset"]==old:
                    r["asset"]=new
            def update(x):
                if isinstance(x,list):
                    return [update(v) for v in x]
                if isinstance(x,dict):
                    return {k:new if k=="asset" and v==old else update(v) for k,v in x.items()}
                return x
            spec["draft"] = update(draft)
        else:
            token = videoformats.native_label(before[old]["label"]) if happy else f"<Subject {i+1}>"
            if token in officialh3.QUOTED_LITERAL.sub("",suffix):
                raise Rejected("请先调整引用这份素材的事件或临时变化")
            ids.pop(i)
            if draft:
                draft["uses"].pop(i)
    elif new:
        ids.append(new)
        if draft:
            draft["uses"].append(purpose)
    mapping = {}
    for r,label in zip(refs,expected_labels(refs)):
        if r["assetVersionId"] in before:
            mapping[before[r["assetVersionId"]]["label"]] = label
        r["label"]=label
    if old and new:
        mapping[before[old]["label"]]=after[new]["label"]
    native = videoformats.native_label if happy else officialh3.native_label
    tags = {native(k):native(v) for k,v in mapping.items()}
    if not happy and old and not new and not entry.get("restored"):
        tags.update({f"<Subject {n+2}>":f"<Subject {n+1}>" for n in range(i,len(ids))})
    pattern = re.compile(officialh3.QUOTED_LITERAL.pattern+r"|\b(?:Image|Video|Audio) \d+\b|<(?:Picture|Video|Audio|Subject) \d+>")
    if entry.get("restored") and old and not new and native(before[old]["label"]) in suffix:
        raise Rejected("请先调整仍在使用的素材定义")
    suffix = pattern.sub(lambda m:tags.get(m[0],m[0]),suffix)
    for role in contract["roles"]:
        role["label"] = after[role["asset"]]["label"]
    spec.update(refs=refs,materialUses=[binding_context(r) for r in refs])
    try:
        if entry.get("restored"):
            result = spec
            result["lockedHeader"]=pattern.sub(lambda m:tags.get(m[0],m[0]),entry["lockedHeader"])
            if new and not old:
                suffix=native(after[new]["label"])+": "+_body(purpose,{}, {})+"\n"+suffix
        else:
            result = render(spec,spec)
        result["txt"]=result["lockedHeader"]+suffix
        check(result)
    except (ValueError,KeyError) as exc:
        raise Rejected(str(exc)) from exc
    return result, mapping


def restore(original, spec, reviewed):
    """Keep an existing H3 shot track. Its subject slots can differ from attachment order."""
    from .h3rework import shot_window_mapping
    contract=spec["assembly"]
    windows=contract["windows"]
    mapping=shot_window_mapping(original["txt"],windows)
    old_head,sep,old_body=original["txt"].partition("summary:")
    if not sep or not old_head.startswith("subject_definitions:\n"):
        raise ValueError("无法识别已存主体定义")
    lines=old_head.splitlines()[1:]
    locked=["subject_definitions:"]
    for role in contract["roles"]:
        token=reviewed["subjects"][role["role"]]
        photo=officialh3.native_label(role["label"])
        line,=[s for s in lines if s.startswith(token+" ") and photo in s]
        lines.remove(line)
        span=list(dict.fromkeys(mapping[i] for i,w in enumerate(windows,1) if w["id"] in role["shots"]))
        locked.append(f'{token} from {photo} in shots {", ".join(map(str,span))}: {role["text"]}')
    locked.extend(p["text"] for r in contract["roles"] for p in r.get("pairs",[]))
    head="\n".join(locked)+"\n"
    body="summary:"+old_body
    for before,after,count in reviewed["edits"]:
        if not before or body.count(before)!=count or count<1:
            raise ValueError("原句数量与复核记录不符："+before[:50])
        body=body.replace(before,after)
    suffix="\n".join([*reviewed["changes"],*lines,body])
    text=head+suffix
    if (original["txt"].partition("overall_soundscape:")[2]!=text.partition("overall_soundscape:")[2]
            or shot_window_mapping(text,windows)!=mapping):
        raise ValueError("原镜头或声音范围发生变化")
    entry=dict(original,txt=text,lockedHeader=head,assembly=deepcopy(contract),restored=True,
               refs=deepcopy(spec["refs"]),materialUses=deepcopy(spec.get("materialUses",[])),
               prompt_format=spec["prompt_format"])
    check(entry)
    return entry
