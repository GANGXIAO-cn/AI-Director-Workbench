"""Connection/model accounting. Money is stored in millionths of a US dollar."""
import fcntl
import json
from pathlib import Path
import time
from decimal import Decimal, InvalidOperation, ROUND_CEILING

from .db import connect, dumps, transaction
from .errors import Rejected


DEFAULT = dict(pricing=False, limited=False, input=None, audio=None, output=None,
               image=None, imageInput=None, videoInput=None, perImage1K=None, perImage2K=None, limit=None, maxOutput=8192)


def policy(db, provider, model):
    row = db.execute("SELECT policy FROM gemini_price WHERE provider=? AND model=?", (provider, model)).fetchone()
    return {**DEFAULT, **json.loads(row[0])} if row else DEFAULT.copy()


def balances(db, provider, model):
    return dict(db.execute("""SELECT coalesce(sum(settled),0) AS settled,
        coalesce(sum(CASE WHEN state IN ('reserved','unknown') THEN reserved ELSE 0 END),0) AS held,
        count(CASE WHEN state='unknown' THEN 1 END) AS pending
        FROM gemini_charge WHERE provider=? AND model=?""", (provider, model)).fetchone())


def configure(db_path, provider, model, values):
    if not model or not isinstance(values, dict):
        raise Rejected("请选择计价型号")
    result = dict(DEFAULT, **{k: v for k, v in values.items() if k in DEFAULT})
    for name in ("pricing", "limited"):
        if type(result[name]) is not bool:
            raise Rejected("费用开关值无效")
    for name in ("input", "audio", "imageInput", "videoInput", "output", "image", "perImage1K", "perImage2K", "limit"):
        val = result[name]
        if val in (None, ""):
            result[name] = None
            continue
        try:
            amount = Decimal(str(val))
            if not amount.is_finite() or amount < 0 or amount > 1000000:
                raise ValueError()
        except (ValueError, InvalidOperation):
            raise Rejected("金额须为有效的非负数") from None
        result[name] = str(amount)
    if type(result["maxOutput"]) is not int or not 1 <= result["maxOutput"] <= 1048576:
        raise Rejected("请填写有效的最大输出 Token 数")
    if result["limited"] and (result["limit"] is None or result["input"] is None or result["output"] is None):
        raise Rejected("启用限额需要填写限额、输入与文字输出单价")
    with transaction(db_path) as db:
        db.execute("INSERT INTO gemini_price VALUES(?,?,?) ON CONFLICT(provider,model) DO UPDATE SET policy=excluded.policy",
                   (provider, model, dumps(result)))
    return result


def cost(counts, prices):
    amount = Decimal(0)
    for kind, count in counts.items():
        if count:
            if kind == "image" and prices.get("fixedImage") is not None:
                amount += Decimal(prices["fixedImage"]) * 1000000
                continue
            rate = prices.get("output" if kind == "thinking" else kind)
            if kind in ("audio", "imageInput", "videoInput") and rate is None:
                rate = prices["input"]
            if rate is None:
                return None
            amount += Decimal(rate) * count
    return int(amount.to_integral_value(rounding=ROUND_CEILING))


def reserve(path, provider, model, request_id, input_tokens, image, max_output, marker=None, tier=None, expected_policy=None):
    with transaction(path) as db:
        prices = policy(db, provider, model)
        if expected_policy is not None and prices != expected_policy:
            raise Rejected("计价设置刚刚变更，请按最新设置重新提交")
        if image and tier and prices["image"] is None:
            prices["fixedImage"] = prices.get("perImage" + tier)
        reserved = 0
        if prices["limited"]:
            if input_tokens is None:
                raise Rejected("无法确定本次输入用量")
            if image and prices["image"] is None and prices.get("fixedImage") is None:
                raise Rejected("请填写图片输出 Token 单价或对应分辨率的单张价格")
            # countTokens may not split audio; use the larger configured input rate.
            input_rate = max(Decimal(prices[k] or prices["input"]) for k in ("input", "audio", "imageInput", "videoInput"))
            output_rate = max(Decimal(prices["output"]), Decimal(prices["image"] or 0) if image else Decimal(0))
            fixed = Decimal(prices.get("fixedImage") or 0) * 1000000
            reserved = int((fixed + input_tokens * input_rate + max_output * output_rate).to_integral_value(rounding=ROUND_CEILING))
            bal = balances(db, provider, model)
            if bal["settled"] + bal["held"] + reserved > Decimal(prices["limit"]) * 1000000:
                available = Decimal(prices["limit"]) - Decimal(bal["settled"] + bal["held"]) / 1000000
                raise Rejected(f"{model} 可用额度 ${available:.6f}，本次预计最多占用 ${reserved / 1000000:.6f}")
        db.execute("INSERT INTO gemini_charge VALUES(?,?,?,'reserved',?,NULL,?,NULL,?,?)",
                   (request_id, provider, model, reserved, dumps(prices), time.time(), str(marker) if marker else None))
    return reserved


def breakdown(metadata):
    modalities = {}
    for detail in metadata.get("promptTokensDetails") or []:
        name = {"AUDIO":"audio", "IMAGE":"imageInput", "VIDEO":"videoInput"}.get(detail.get("modality"))
        if name:
            modalities[name] = modalities.get(name, 0) + detail["tokenCount"]
    modalities.setdefault("audio", 0)
    img = sum(x["tokenCount"] for x in (metadata.get("candidatesTokensDetails") or []) if x.get("modality") == "IMAGE")
    thoughts = metadata.get("thoughtsTokenCount", 0)
    return dict(input=metadata["promptTokenCount"]-sum(modalities.values()), **modalities, image=img,
                output=metadata["candidatesTokenCount"]-img, thinking=thoughts)


def review_amount(db_path, provider, model, request_id, dollars):
    try:
        value = Decimal(str(dollars))
        if not value.is_finite() or not 0 <= value <= 1000000:
            raise ValueError
    except (ValueError, InvalidOperation):
        raise Rejected("请输入账单核实的非负美元金额") from None
    micros = int((value * 1000000).to_integral_value(rounding=ROUND_CEILING))
    with transaction(db_path) as db:
        updated = db.execute("""UPDATE gemini_charge SET state='verified',settled=?
            WHERE provider=? AND model=? AND request_id=? AND state='unknown'""", (micros,provider,model,request_id))
        if not updated.rowcount:
            raise Rejected("这笔请求已核对或仍在执行")
    return {"ok": True}


def account(db, provider, model):
    rows = db.execute("""SELECT request_id,created,state,reserved,settled,usage,policy FROM gemini_charge
        WHERE provider=? AND model=? ORDER BY created DESC LIMIT 30""", (provider, model))
    items = []
    for row in rows:
        metadata = json.loads(row["usage"] or "null") or {}
        prices = json.loads(row["policy"])
        counts = breakdown(metadata) if "promptTokenCount" in metadata and "candidatesTokenCount" in metadata else {}
        items.append(dict(id=row["request_id"], time=row["created"], state=row["state"], settled=row["settled"],
                          counts=counts, fees={k: cost({k:v},prices) for k,v in counts.items()}))
    return dict(policy=policy(db, provider, model), receipts=items, **balances(db, provider, model))


def settle(path, ident, metadata=None, not_sent=False, image=False):
    with transaction(path) as db:
        row = db.execute("SELECT * FROM gemini_charge WHERE request_id=?", (ident,)).fetchone()
        if not row or row["state"] in ("settled", "verified", "cancelled"):
            return
        prices = json.loads(row["policy"])
        amount = None
        state = "unknown"
        if not_sent:
            state, amount = "cancelled", 0
        elif isinstance(metadata, dict) and "promptTokenCount" in metadata and "candidatesTokenCount" in metadata:
            details = metadata.get("candidatesTokensDetails") or []
            counts = breakdown(metadata)
            if prices["pricing"] or prices["limited"]:
                if (not image or details) and all(x >= 0 for x in counts.values()):
                    amount = cost(counts, prices)
                if amount is not None:
                    state = "settled"
            else:
                state = "settled"  # Usage only. An unknown price is not zero dollars.
        db.execute("UPDATE gemini_charge SET state=?,settled=?,usage=? WHERE request_id=?",
                   (state, amount, dumps(metadata), ident))

def recover_charges(path):
    """A stopped generator releases its file lock even if the process was killed."""
    with connect(path) as db:
        rows = db.execute("SELECT request_id,marker FROM gemini_charge WHERE state='reserved' AND marker IS NOT NULL").fetchall()
    for row in rows:
        marker = Path(row["marker"])
        if not marker.parent.is_dir():
            settle(path, row["request_id"])
            continue
        with marker.with_suffix(".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            receipt = json.loads(marker.read_bytes()) if marker.exists() else {}
            if receipt.get("clientRequestId") == row["request_id"]:
                settle(path, row["request_id"], receipt.get("usageMetadata"),
                       not_sent=receipt.get("state")=="not_sent", image=receipt.get("image",False))
            else:
                settle(path, row["request_id"], not_sent=not receipt)
