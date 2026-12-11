"""Translate direct manuscript fields to the existing internal result contract."""
import json


def scoped_changes(changes, fields):
    """Keep the authorized fields and leave malformed entries for contract validation."""
    return [
        change for change in changes
        if not isinstance(change, dict) or not isinstance(change.get("field"), str)
        or change["field"] in fields
    ]


def document_to_internal(run, task, reply, dialogue=None, writable=()):
    """新稿（非对话）也接受“裸稿件”：顶层直接是字段（实测 153：Antigravity 两次 09 回复都是这种写法）。
    不在可写范围的键原样交给 _precheck 报越界。跨阶段核对也可交裸稿，其余对话须明确回复类型。"""
    repair_check = dialogue and not dialogue.get("readOnly") and dialogue.get("repair", {}).get("action") == "check"
    if repair_check and isinstance(reply, dict) and reply.get("kind", "draft") == "draft" and not (
            {"fields", "reply", "directorRequest", "removedIds"} & reply.keys()):
        fields = {k: v for k, v in reply.items() if k != "kind"}
        if any(k in writable for k in fields):
            reply = dict(kind="draft", fields=fields, directorRequest=dialogue["request"])
    if isinstance(reply, dict) and "fields" not in reply and not dialogue:
        bare = {k: v for k, v in reply.items() if k != "kind"}
        if bare and any(k in writable for k in bare):
            reply = dict(kind=reply.get("kind", "draft"), fields=bare)
    if not isinstance(reply, dict) or not isinstance(reply.get("fields"), dict):
        raise ValueError("回复须为 JSON 对象：新稿直接写要修改的字段，对话写 {kind, reply, directorRequest, fields}")
    result = dict(schemaVersion=1, runId=run["id"], inputFingerprint=run["input_hash"],
                  kind=reply.get("kind", "draft"), baseVersionId=run["base_version_id"],
                  changes=[dict(targetId=task["artifact_id"], field=k,
                                value=v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))
                           for k, v in reply["fields"].items()])
    if dialogue:
        is_draft = result.get("kind") == "draft"
        result.update(
            reply=reply.get("reply", ""),
            directorRequest=(reply.get("directorRequest") or dialogue.get("request", "")) if is_draft else "",
        )
        if dialogue.get("auto"):
            result["removedIds"] = reply.get("removedIds", [])
    return result


def bind_writing_reply(run, task, reply, *, selectable_kind=False):
    """Bind the result of this executor invocation to the frozen draft target."""
    if not isinstance(reply, dict):
        return reply
    if list(reply)==["result"] and isinstance(reply["result"],dict):
        reply = reply["result"]
    result = dict(reply, schemaVersion=1, runId=run["id"], inputFingerprint=run["input_hash"])
    if not selectable_kind:
        result.setdefault("kind", "draft")
    if result.get("kind") in ("draft", "discussion"):
        result["baseVersionId"] = run["base_version_id"]
        if isinstance(result.get("changes"), list):
            def bind(change):
                if not isinstance(change,dict):
                    return change
                change = dict(change, targetId=task["artifact_id"])
                if isinstance(change.get("value"), (dict,list)):
                    from .stages import JSON_FIELDS
                    if (task["stage"],change.get("field")) in JSON_FIELDS or change.get("field")=="notes":
                        change["value"] = json.dumps(change["value"],ensure_ascii=False)
                return change
            result["changes"] = [bind(change) for change in result["changes"]]
    return result


def bind_review_reply(run, reply, pass_name, segment):
    if not isinstance(reply, dict):
        return reply
    version = run["target_version_id"]
    result = dict(reply, kind="review", schemaVersion=1, runId=run["id"],
                  inputFingerprint=run["input_hash"], reviewedVersionId=version)
    result["pass"] = pass_name

    def locate(location, observation):
        if not isinstance(location, dict):
            return location
        location = dict(location, versionId=version)
        if pass_name == "story":
            if not observation or location.get("objectId") in ("全文", None):
                location["objectId"] = version
        elif pass_name == "cold_read" or (pass_name == "comparison" and not observation):
            location["objectId"] = segment
        return location

    if isinstance(result.get("observations"), list):
        result["observations"] = [locate(item, True) for item in result["observations"]]
    if isinstance(result.get("issues"), list):
        result["issues"] = [dict(item, location=locate(item["location"], False))
                            if isinstance(item, dict) and "location" in item else item for item in result["issues"]]
    return result
