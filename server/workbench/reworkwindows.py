"""Bind a rework decision to text in the actual submitted prompt, not to a shot label alone."""
import json
from collections import Counter

from . import videoformats

GUIDANCE = ("多个窗口须在 windowQuotes 每个点名 window 各填一条逐字 quote，promptQuote 取其中一条。"
            "只摘录对应动作，不含镜号与相邻动作。未返工时 windowQuotes 填空数组。")
JOIN_GUIDANCE = ("本段有同镜连续动作。局部调整时在 windowQuotes 给每个点名窗口各填一条 window 和该动作"
                 "在本次 prompt 中的唯一原句 quote，不含镜号与相邻动作。沿用输入则填 []。")


def quote_schema(indices):
    return dict(type="array", items=dict(type="object", additionalProperties=False,
        properties=dict(window=dict(type="integer", enum=list(indices)), quote=dict(type="string", minLength=1)),
        required=["window", "quote"]))


def ranges(source, board):
    from .h3rework import shot_ranges, shot_window_mapping
    if source.startswith(videoformats.HAPPY_HEADER):
        ordered = sorted(enumerate(board, 1), key=lambda p: p[1].get("order", 0))
        spans = videoformats.window_spans(source)
        if len(ordered) != len(spans):
            raise ValueError("本轮实投正文与分镜窗口数量不一致")
        return {i: s[3:] for (i, _), s in zip(ordered, spans)}
    shots = shot_ranges(source)
    try:
        mapping = shot_window_mapping(source, board)
    except ValueError:
        # Some historical review packets only recorded the first window.
        # Never invent a mapping for a continuation or another shot.
        if len(board) == 1 and 1 in shots:
            return {1: shots[1]}
        raise
    return {i: shots[n] for i, n in mapping.items()}


def bounds(source, board, allowed, quotes):
    """Locate each approved quote exactly once in its shot, in playback order."""
    spans = ranges(source, board)
    if not allowed or not set(allowed) <= spans.keys():
        raise ValueError("须在本段明确指定返工窗口")
    result = {}
    for item in quotes:
        i, text = item["window"], item["quote"].strip()
        if i not in allowed or i in result or not text:
            raise ValueError("每条原句须对应本轮唯一的点名窗口")
        a, b = spans[i]
        start = source.find(text, a, b)
        if start < 0 or source.find(text, start+1, b) >= 0:
            raise ValueError(f"第 {i} 窗口的引文未唯一对应到本轮实投镜头原句")
        result[i] = (start, start + len(text))
    if result.keys() != set(allowed):
        raise ValueError("请在 windowQuotes 逐项摘录所有点名窗口的原句")
    end = -1
    for i in sorted(result, key=lambda i: board[i-1].get("order", i)):
        left, right = result[i]
        if left < end:
            raise ValueError("点名窗口的实投引文重叠或次序不符")
        end = right
    return result


def evidence(source, board, allowed, diagnosis):
    """Validate the expert's evidence while the original decision is still correctable."""
    quote = diagnosis.get("promptQuote", "").strip()
    quotes = diagnosis.get("windowQuotes") or []
    if not quotes and len(allowed) == 1 and quote:
        quotes = [dict(window=allowed[0], quote=quote)]
    located = bounds(source, board, allowed, quotes)
    if quote and not any(quote in source[a:b] for a, b in located.values()):
        raise ValueError("实投引文须来自本次点名的窗口")
    spans = ranges(source, board)
    for i, (a, b) in located.items():
        left, right = spans[i]
        for j, span in spans.items():
            anchor = board[j-1].get("txtAnchor")
            if span != spans[i] or not anchor or source.count(anchor, left, right) != 1:
                continue
            start = source.index(anchor, left, right)
            stop = start + len(anchor)
            if (i == j and not (start <= a < b <= stop)) or (i != j and a < stop and b > start):
                raise ValueError(f"第 {i} 窗口的引文与本轮实投原句位置不一致")
    return quotes


def shared(source, board, allowed):
    spans = ranges(source, board)
    counts = Counter(spans.values())
    return any(counts[spans[i]] > 1 for i in allowed)


def partially_named(source, board, allowed):
    """A legacy shot number alone is precise if none of its windows are protected."""
    spans = ranges(source, board)
    selected = {spans[i] for i in allowed}
    return any(span in selected for i, span in spans.items() if i not in allowed)


def resolve(data, delivery, folder, source, board, allowed, instruction, diagnosis):
    """Retain archived unambiguous assignments. Ask only for missing locations, never a fresh review."""
    if diagnosis.get("windowQuotes") or (diagnosis.get("promptQuote") and len(allowed) == 1):
        return evidence(source, board, allowed, diagnosis)
    if not diagnosis.get("promptQuote") and not partially_named(source, board, allowed):
        return []
    quotes = [dict(window=i, quote=board[i-1].get("txtAnchor")) for i in allowed]
    if all(row["quote"] for row in quotes):
        return evidence(source, board, allowed, dict(diagnosis, windowQuotes=quotes))
    from .videoreview import media_verdict
    schema = dict(type="object", additionalProperties=False, required=["windowQuotes"],
                  properties=dict(windowQuotes=quote_schema(allowed)))
    prompt = ("沿用本次已定的修改范围。只定位各窗口在本轮实际底稿中的唯一原句，不重新审片，不改稿。"
              "每个点名窗口各填一条 window 和 quote，连续动作内不含相邻窗口。"
              + json.dumps(dict(source=source, board=board, allowedWindows=allowed,
                                instruction=instruction, diagnosis=diagnosis), ensure_ascii=False))
    result = media_verdict(data, delivery, "expert", "prompt_scope", folder, prompt, schema)["result"]
    return evidence(source, board, allowed, dict(diagnosis, **result))


def changed_quotes(source, located, replacements):
    edits = {i: [] for i in located}
    for a, b, value in replacements:
        owner = [i for i, (left, right) in located.items() if left <= a < b <= right]
        if len(owner) != 1:
            raise ValueError("只能修改专家点名窗口内的实投原句，不能连改同镜其他动作")
        edits[owner[0]].append((a, b, value))
    result = []
    for i, (left, right) in located.items():
        text = source[left:right]
        for a, b, value in sorted(edits[i], reverse=True):
            text = text[:a-left] + value + text[b-left:]
        if text.strip() == source[left:right].strip():
            raise ValueError(f"第 {i} 窗口没有实际修改")
        result.append(dict(window=i, quote=text))
    return result


def verify_candidate(source, candidate, board, original, current):
    ids = [r["window"] for r in original]
    old = bounds(source, board, ids, original)
    if not current and len(ids) == 1:
        # A pre-upgrade feedback record has no quote map. Both protected sides
        # must still match exactly; never search a different draft for an anchor.
        a, b = old[ids[0]]
        if candidate.startswith(source[:a]) and candidate.endswith(source[b:]):
            current = [dict(window=ids[0], quote=candidate[a:len(candidate)-(len(source)-b)])]
    new = bounds(candidate, board, ids, current)
    for i in sorted(old, key=old.get, reverse=True):
        a, b = old[i]
        source = source[:a] + candidate[slice(*new[i])] + source[b:]
    if candidate != source:
        raise ValueError("留存返工稿改动了点名窗口之外的内容")
    return current
