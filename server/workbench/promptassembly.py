"""Assemble model-authored sections with frozen, program-owned fixed text."""
from copy import deepcopy
from . import readable


def _inherits_reference_section(entry, scaffold, previous):
    # A named edit is applied to a copy of the original, including its exact
    # references and header. A fresh writer reply contains only the new text.
    if not previous or entry.get("refs") != scaffold["refs"] or previous.get("refs") != scaffold["refs"]:
        return False
    marker = "Shots:" if scaffold["prompt_format"] == "happywan" else "detailed_description:"
    old, found, _ = previous.get("txt", "").partition(marker)
    return bool(found and isinstance(entry["txt"], str) and entry["txt"].startswith(old + marker))


def assemble(entry, scaffold, *, previous=None):
    if scaffold.get("assembly"):
        from . import roleassembly
        if scaffold.get("restoredDigest") and entry.get("restored"):
            from .storage import canonical, sha256_bytes
            if sha256_bytes(canonical(entry)) != scaffold["restoredDigest"]:
                raise ValueError("已复核的原稿发生变化")
            roleassembly.check(entry)
            return entry
        if previous and entry.get("assembly") and entry.get("draft")==previous.get("draft"):
            roleassembly.check(entry,previous)
            return entry
        if "draft" not in entry:
            raise ValueError("本段请分开提交变化和逐镜事件")
        return roleassembly.render(entry,scaffold)
    if scaffold.get("prompt_format") in ("h3_official", "happywan"):
        if scaffold.get("fixedRoles") and "txt" in entry and not _inherits_reference_section(entry, scaffold, previous):
            from .fixedvideo import apply
            entry = dict(entry, txt=apply(entry["txt"], scaffold["fixedRoles"], scaffold["prompt_format"]))
        return dict(entry, prompt_format=scaffold["prompt_format"], refs=deepcopy(scaffold["refs"]),
                    materialUses=deepcopy(scaffold.get("materialUses", [])))
    if 'authoredBlocks' not in entry:return entry
    if 'txt' in entry:raise ValueError('authoredBlocks 与 txt 不可同时提交')
    fixed=scaffold.get('fixedSections')
    if not isinstance(fixed,dict):raise ValueError('本轮没有冻结固定栏目，须提交完整 txt')
    free=entry['authoredBlocks']
    headings=readable.GRID if set(scaffold['blocks'])==set(readable.GRID) else readable.FLEX
    if not isinstance(free,dict) or set(free)!=set(headings) or any(not isinstance(v,str) for v in free.values()):
        raise ValueError('authoredBlocks 须逐栏提供文字，栏目与冻结骨架一致')
    refs=deepcopy(entry.get('refs',scaffold['refs']))
    if not isinstance(refs,list) or any(not isinstance(r,dict) for r in refs):
        raise ValueError('refs 须为引用对象数组')
    original={r['assetVersionId']:r for r in scaffold['refs']}
    if len(refs)!=len(original) or {r.get('assetVersionId') for r in refs}!=set(original):
        raise ValueError('引用集合发生变化，请明确提交完整 txt 和 refs 以核验新引用')
    # Labels are deterministic; scope and role are retained, not copied over.
    for r in refs:
        if r.get('label',original[r['assetVersionId']]['label'])!=original[r['assetVersionId']]['label']:
            raise ValueError('引用标签须沿用本轮冻结标签')
        r['label']=original[r['assetVersionId']]['label']
    parts={}
    for title in headings:
        phrases=fixed.get(title,[])
        body=free[title]
        for phrase in phrases:
            if phrase in body:raise ValueError('authoredBlocks 不应重复程序固定文字：'+title)
        parts[title]='\n'.join([*phrases,body]).strip()
    result={k:deepcopy(v) for k,v in entry.items() if k!='authoredBlocks'}
    from .materialcontext import binding_context
    result.update(materialUses=[binding_context(ref) for ref in refs],refs=refs,txt=readable.render(parts),blocks=parts,prompt_format='readable_v3')
    return result


def assemble_revision(entry, scaffold, *, original=None, previous=None):
    """Assemble a 09 reply, keeping visual changes separate from the base's audio."""
    result = assemble(entry, scaffold, previous=previous)
    if not original or scaffold.get("prompt_format") not in ("happywan", "h3_official"):
        return result
    from .segmentintake import AUDIO, preserve_audio
    result = dict(result)
    preserve_audio(result, original)
    # Manual changes (including mute) can be newer than the draft. The accepted
    # audio suffix is authoritative, including for a subsequent assembly pass.
    # A local text patch inherits an archival draft, not a new set of events.
    # Changing that draft would make the next assembly re-render the old actions.
    inherited = previous and entry.get("assembly") and entry.get("draft")==previous.get("draft")
    if isinstance(result.get("draft"), dict) and not result.get("restored") and not inherited:
        draft = dict(result["draft"])
        text = original.get("txt", "")
        markers = list(AUDIO.finditer(text))
        for i,match in enumerate(markers):
            end = markers[i+1].start() if i+1 < len(markers) else len(text)
            value = text[match.end():end].strip()
            if match[1] in ("Music", "non_diegetic_music"):
                draft["music"] = "None" if value=="N/A" else value
            else:
                draft["soundscape"] = value
        result["draft"] = draft
    return result
