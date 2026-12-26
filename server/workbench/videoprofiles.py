"""Project video writing presets. Resolve once at kickoff, never during replay."""
import json
from . import outputtemplates

from .db import connect, dumps, new_id, transaction
from .errors import Rejected, row
from .videochannels import H3, FAL, catalog, connection_settings

FIELDS = ("maxSeconds", "maxImages", "maxVideos", "maxAudios", "maxTotal",
          "minSeconds", "maxChars", "maxVideoSeconds", "maxAudioSeconds")
MODES = ("soundMode", "nativeMusic", "ambience", "effects", "voices")
VIDEO_FIELDS = {"videoProfile", "videoProfileId", "videoChannel", "videoModel", "videoOutput", "skipVideoGeneration", "musicChannel"}


SECTION_NAMES = {"references":"参考素材", "scene":"本段画面", "shots":"逐镜画面与声音", "sound":"全段声音"}
# The writing formats have stable limits. Operator-edited accounts never change these.
FORMAT_LIMITS = {
    "h3": dict(maxSeconds=15,maxImages=9,maxVideos=1,maxAudios=3,maxTotal=12,maxVideoSeconds=15,maxAudioSeconds=15),
    "happywan": dict(maxSeconds=45,maxImages=50,maxVideos=10,maxAudios=10,maxTotal=70,maxVideoSeconds=45,maxAudioSeconds=45),
}


def defaults():
    from . import videoformats as vf
    common = {k: "off" if k=="nativeMusic" else "inherit" for k in MODES}
    return [
        dict(id="h3", name="H3 · 按原拍摄段", format="h3", language="en", grouping="original",
             instructions=vf.H3_GENERAL, sections=dict(vf.H3_SECTIONS), h3Example=vf.H3_EXAMPLE,
             outputTemplate=outputtemplates.default("h3"),
             **FORMAT_LIMITS["h3"], **common),
        dict(id="happywan", name="HappyWan · 自然合写", format="happywan", language="en", grouping="natural",
             instructions=vf.HAPPYWAN_GENERAL, sections=dict(vf.HAPPYWAN_SECTIONS),
             outputTemplate=outputtemplates.default("happywan"),
             **FORMAT_LIMITS["happywan"], **common),
    ]


def validate(raw):
    if not isinstance(raw,dict):
        raise Rejected("请填写视频提示词方案")
    out = {}
    for k in ("name","description","instructions","supplement"):
        if not isinstance(raw.get(k,""),str):
            raise Rejected("名称和写作要求请使用文字")
        out[k] = raw.get(k,"").strip()
    if "h3Example" in raw and raw.get("format")=="h3":
        if not isinstance(raw["h3Example"],str):
            raise Rejected("H3 格式示例请使用文字")
        out["h3Example"] = raw["h3Example"].strip()
    if "sections" in raw:
        sections = raw["sections"]
        if (not isinstance(sections,dict) or sections.keys() - SECTION_NAMES.keys()
                or any(not isinstance(v,str) for v in sections.values())):
            raise Rejected("请核对提示词模板的四个写作栏目")
        out["sections"] = {key:value.strip() for key,value in sections.items()}
    protected = ("省略身份原图","省略必需原图","改写固定原文","镜头内重写外观","固定使用图片1")
    requirements = [out["instructions"],out["supplement"],*out.get("sections",{}).values()]
    if any(line.strip().startswith(protected) for text in requirements for line in text.splitlines()):
        raise Rejected("模板不能代替本集绑定、改写固定外观或省略身份原图")
    if not out["name"] or not out["instructions"]:
        raise Rejected("请填写方案名称与写作模板")
    for k,choices in [("format",("h3","happywan")),("grouping",("original","natural")),("language",("en",)),
                      *((k,("inherit","on","off")) for k in MODES)]:
        if raw.get(k,choices[0]) not in choices:
            raise Rejected("仅支持 H3 或 HappyWan 英文描述，请核对方案选项")
        out[k] = raw.get(k,choices[0])
    for k in FIELDS:
        v = raw.get(k)
        if v in (None,"") and k!="maxSeconds":
            continue
        if type(v) is not int or v < (1 if k in ("maxSeconds","minSeconds","maxChars") else 0):
            raise Rejected("时长和字符上限须为正整数，参考数量和累计时长可为零")
        out[k] = v
    if out.get("minSeconds",0)>out["maxSeconds"]:
        raise Rejected("最短秒数不能大于最长秒数")
    if out.get("minSeconds",0)>FORMAT_LIMITS[out["format"]]["maxSeconds"]:
        raise Rejected("模板最短秒数超过该写作格式的最长秒数")
    out["outputTemplate"] = outputtemplates.validate(
        raw.get("outputTemplate", outputtemplates.default(out["format"])), out["format"])
    return out


def profiles(db,pid):
    rec = db.execute("SELECT value FROM app_setting WHERE key=?",("video-profiles:"+pid,)).fetchone()
    custom = json.loads(rec[0]) if rec else []
    style = outputtemplates.project_style(db, pid) if custom else {}
    for item in custom:
        if "outputTemplate" not in item:
            item["outputTemplate"] = outputtemplates.default(item["format"])
            # Import only the old, exact project copy. Never discard a director's own wording.
            if style.get("legacyInstruction") and item.get("supplement") == style["legacyInstruction"]+"\n"+style["en"]:
                item["supplement"] = ""
        else:
            item["outputTemplate"] = outputtemplates.library_layout(item["outputTemplate"], item["format"])
    return defaults() + custom


def options(wb):
    queue = getattr(wb,"video_queue",None)
    return catalog(queue) if queue else dict(channels=[connection_settings(c) for c in (H3,FAL)], defaultId="h3")


def freeze(wb,db,pid,spec,*,previous=None):
    spec = dict(spec)
    if type(spec.get("skipVideoGeneration",False)) is not bool:
        raise Rejected("请确认本集是否生成视频")
    manual = spec.get("skipVideoGeneration", False)
    music = spec.get("musicChannel")
    if music in (None, "default"):
        if previous is not None:
            music = previous.get("musicChannel", "suno")
        else:
            row = db.execute("SELECT value FROM app_setting WHERE key='music-channel'").fetchone()
            music = json.loads(row[0]) if row else "suno"
    if music not in ("suno", "sound"):
        raise Rejected("请选择独立配乐通道")
    if music == "sound" or "musicChannel" in spec:
        spec["musicChannel"] = music
    key = spec.get("videoChannel")
    if manual and not key and not spec.get("videoProfileId"):
        # Legacy text-only requests did not supply a template.
        return spec
    if manual and key in (None, "", "none", "default"):
        key = "none"
        channel = None
    else:
        data = options(wb)
        if not key or key == "default":
            key = data["defaultId"]
        if key == "h3" and not spec.get("videoProfileId") and not spec.get("videoChannel"):
            # Historical presets have no video fields. Keep their original input hashes.
            return spec
        channel = next((c for c in data["channels"] if c["id"]==key), None)
        if not channel:
            raise Rejected("请选择视频通道，或勾选不生成视频")
        if not manual and spec["aspectRatio"] not in channel["aspects"]:
            raise Rejected("所选视频通道不支持本集画幅")
    profile_id = spec.get("videoProfileId") or "h3"
    # Only the episode editor passes a server-side snapshot. A channel-only
    # change must never silently import subsequent edits to the library.
    previous = previous or {}
    same_template = previous.get("videoProfileId")==profile_id and previous.get("videoProfile")
    same_channel = previous.get("videoChannel")==key
    selected = same_template or next((p for p in profiles(db,pid) if p["id"]==profile_id),None)
    if not selected:
        raise Rejected("本项目没有所选视频提示词模板")
    p = dict(selected)
    p["limits"] = {k:p[k] for k in FIELDS if k in p}
    for k, ceiling in FORMAT_LIMITS[p["format"]].items():
        p[k] = min(ceiling, p.get(k,ceiling))
    if p.get("minSeconds",0)>p["maxSeconds"]:
        raise Rejected("模板最短秒数超过该写作格式的最长秒数")
    p["audio"] = p["soundMode"] != "off"
    # Output defaults belong to the selected connection, never to the writer.
    output = {} if manual else dict(resolution=channel["resolution"], audio=channel["audio"])
    model = channel["model"] if channel else None
    if same_channel:
        model = previous.get("videoModel",model)
        output = previous.get("videoOutput",output)
    return dict(spec, videoProfileId=p["id"], videoProfile=same_template or p,
                videoChannel=key, videoModel=model, videoOutput=output)


class VideoProfiles:
    def video_profiles(self,project_id="",templates_only=False):
        with connect(self.db_path) as db:
            result = dict(profiles=profiles(db,project_id),formatLimits=FORMAT_LIMITS)
        if not templates_only:
            result.update(options(self), musicDefault=self.get_setting("music-channel", "suno"))
        return result

    def save_video_profile(self,project_id,profile,command_id):
        with transaction(self.db_path) as db:
            def save():
                row(db,"SELECT id FROM project WHERE id=?",project_id)
                items = profiles(db,project_id)
                uid = profile.get("id") or new_id()
                if profile.get("id") and uid not in {p["id"] for p in items[2:]}:
                    raise Rejected("内置方案请复制后编辑")
                item = dict(validate(profile),id=uid)
                if any(p["name"]==item["name"] and p["id"]!=uid for p in items):
                    raise Rejected("方案名称已使用")
                saved = [p for p in items[2:] if p["id"]!=uid]+[item]
                db.execute("INSERT INTO app_setting VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           ("video-profiles:"+project_id,dumps(saved)))
                return item
            return self._command(db,command_id,"save_video_profile",dict(project=project_id,profile=profile),save)
