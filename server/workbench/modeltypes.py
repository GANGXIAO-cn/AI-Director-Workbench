"""Workbench model types and controls, shared by the catalog and dispatch."""
import re

EFFORTS = ("low", "medium", "high", "xhigh", "max")
USES = ("language", "image", "vision", "video", "audio")
# 'video' as a use means reading a video. Dedicated video generators are a separate type.
SPECIAL = (
    (r"^(?:(?:chatgpt|gpt)-image-|dall-e-|imagen-|(?:gemini-)?nano-banana|flux[.-]|stable-diffusion-|qwen-image(?:-|$))|^gemini-.*-image(?:-|$)", "生图", ("image",)),
    (r"^(?:veo|sora|genie|gemini-omni)(?:-|$)", "视频生成", ()),
    (r"^(?:lyria|musicgen)(?:-|$)", "音乐生成", ("audio",)),
    (r"(?:^|-)(?:tts|speech-synthesis)(?:-|$)", "语音合成", ("audio",)),
    (r"(?:^|-)(?:transcribe|whisper|asr)(?:-|$)", "语音转写", ("audio",)),
    (r"(?:^|-)(?:live|realtime|native-audio|audio)(?:-|$)", "音频与实时交互", ("audio",)),
    (r"(?:^|-)(?:embeddings?|bge-m3)(?:-|$)", "向量化", ()),
    (r"(?:^|-)(?:rerank(?:er)?)(?:-|$)", "重排", ()),
    (r"(?:^|-)moderation(?:-|$)", "内容审核", ()),
    (r"^gemini-decision-", "分类与评分", ()),
    (r"^aqa$", "有据问答", ()),
    (r"(?:^|-)(?:deep-research|computer-use|robotics|search-api)(?:-|$)|^antigravity-preview", "专项工具", ()),
)
SPECIAL = [(re.compile(pattern), kind, uses) for pattern, kind, uses in SPECIAL]


def profile(model, labels=(), metadata=None):
    name = (model or "").lower().removeprefix("models/").split("/")[-1]
    metadata = metadata or {}
    for pattern, kind, uses in SPECIAL:
        if pattern.search(name):
            return dict(kind=kind, uses=list(uses), role=False, manual=False, levels=[])
    outputs = set(metadata.get("outputs", []))
    if "embedContent" in metadata.get("methods", []) or "embedding" in outputs:
        return dict(kind="向量化", uses=[], role=False, manual=False, levels=[])
    if outputs and "text" not in outputs:
        for modality, kind, uses in (("image","生图",["image"]), ("audio","音频生成",["audio"]), ("video","视频生成",[])):
            if modality in outputs:
                return dict(kind=kind, uses=uses, role=False, manual=False, levels=[])

    if name == "chat-latest":
        return dict(kind="对话", uses=["language"], role=True, manual=False, levels=[])
    if name in ("gemma-4-26b-a4b-it", "gemma-4-31b-it"):
        return dict(kind="多模态对话", uses=["language","vision"], role=True, manual=False, levels=[])
    if re.match(r"^deepseek-(?:flash|v4-pro)(?:-|$)", name):
        if name == "deepseek-flash":
            return dict(kind="多模态对话", uses=["language","vision"], role=True, manual=False, levels=["low","high","max"])
        return dict(kind="语言推理", uses=["language"], role=True, manual=False, levels=["low","high","max"])
    if re.match(r"^gemini-(?:[0-9.]+-(?:flash|pro|argon|carbon|hydrogen|neon)|(?:flash|pro)-latest|flash-lite-latest)",name):
        levels = []
        if name in ("gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.5-flash-lite"):
            levels = list(EFFORTS)
        elif name == "gemini-3-pro-preview":
            levels = ["low","high"]
        elif name in ("gemini-3-flash-preview","gemini-3.1-pro-preview","gemini-3.1-flash-lite",
                      "gemini-3.5-flash-lite","gemini-3.6-flash","gemini-3.8-flash","gemini-4-carbon",
                      "gemini-4-argon","gemini-4-neon","gemini-4-hydrogen"):
            levels = ["low","medium","high"]
            if name in ("gemini-4-neon","gemini-4-hydrogen"):
                levels.append("xhigh")
        return dict(kind="多模态对话", uses=["language","vision","video","audio"], role=True, manual=False, levels=levels)
    if re.match(r"^(?:gpt-4(?:o|\.1)(?:-|$)|gpt-[56](?:[.-]|$)|o[134](?:-|$))", name):
        levels = [] if name.startswith(("gpt-4o","gpt-4.1")) else ["low","medium","high"]
        if name.startswith(("gpt-5.4","gpt-5.5","gpt-5.6","gpt-6")):
            levels.append("xhigh")
        return dict(kind="通用对话", uses=["language","vision"], role=True, manual=False, levels=levels)
    if "text" in outputs:
        uses = ["language", *[use for mod,use in (("image","vision"),("audio","audio"),("video","video"))
                               if mod in metadata.get("inputs", [])]]
        if "image" in outputs:
            uses.append("image")
        return dict(kind="多模态对话" if len(uses)>1 else "语言对话", uses=uses, role=True,
                    manual=False, levels=list(EFFORTS) if "reasoning" in metadata.get("parameters",[]) else [])
    uses = [u for u in USES if u in labels]
    role = not uses or any(u in uses for u in ("language","vision","video"))
    manual_types = {"language":"语言对话", "image":"生图", "vision":"识图", "video":"视频理解", "audio":"音频"}
    kind = "用途待确认" if not uses else manual_types[uses[0]] if len(uses)==1 else "多用途"
    has_efforts = any(c.startswith("effort:") for c in labels)
    return dict(kind=kind, uses=uses, role=role, manual=True,
                levels=list(EFFORTS) if role and (uses or has_efforts) else [])
