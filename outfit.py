"""穿搭快照：9 个固定槽位，靠聊天驱动更新。

槽位：内衣 / 外套 / 上衣 / 内裤 / 丝袜 / 装饰 / 下装（裤子·裙子）/ 袜子 / 鞋子。
没穿就写「无」，永远九格齐全。
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Any

LOCAL_TZ = timezone(timedelta(hours=8))

SLOTS = ("内衣", "外套", "上衣", "内裤", "丝袜", "装饰", "下装", "袜子", "鞋子")
PUBLIC_SLOTS = ("外套", "上衣", "装饰", "下装", "袜子", "鞋子")
PRIVATE_SLOTS = ("内衣", "内裤", "丝袜")
EMPTY = "无"
MAX_VALUE_CHARS = 40
MAX_HISTORY = 30

#: 口语说法 -> 标准槽位
ALIASES: dict[str, tuple[str, ...]] = {
    "内衣": ("内衣", "文胸", "胸罩", "bra", "BRA", "罩杯", "内搭"),
    "外套": ("外套", "大衣", "风衣", "开衫", "夹克", "羽绒服", "披肩"),
    "上衣": ("上衣", "衬衫", "衬衣", "T恤", "t恤", "毛衣", "卫衣", "吊带", "背心", "针织衫", "雪纺衫"),
    "内裤": ("内裤", "底裤", "三角裤", "安全裤"),
    "丝袜": ("丝袜", "连裤袜", "长筒袜", "过膝袜", "白丝", "黑丝", "网袜"),
    "装饰": ("装饰", "配饰", "首饰", "项链", "耳环", "耳钉", "发饰", "发卡", "帽子", "围巾", "蝴蝶结", "手链", "戒指", "眼镜"),
    "下装": ("下装", "裤子", "长裤", "短裤", "牛仔裤", "裙子", "短裙", "长裙", "百褶裙", "半身裙", "连衣裙"),
    "袜子": ("袜子", "短袜", "棉袜", "船袜", "中筒袜", "堆堆袜"),
    "鞋子": ("鞋子", "鞋", "高跟鞋", "高跟", "细跟", "靴子", "靴", "运动鞋", "小白鞋", "皮鞋", "凉鞋", "拖鞋"),
}


def now_local() -> datetime:
    return datetime.now(LOCAL_TZ)


def _empty_slots() -> dict[str, str]:
    return {slot: EMPTY for slot in SLOTS}


def default_snapshot() -> dict[str, Any]:
    return {
        "version": 2,
        "slots": _empty_slots(),
        "updated_at": "",
        "source_image": "",
        "history": [],
        "pending": None,
    }


def load(path: str) -> dict[str, Any]:
    data = default_snapshot()
    if not os.path.exists(path):
        return data
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            raw = json.load(handle)
    except Exception:
        try:
            stamp = now_local().strftime("%Y%m%d%H%M%S")
            os.replace(path, f"{path}.corrupt-{stamp}")
        except OSError:
            pass
        return data
    if not isinstance(raw, dict):
        return data
    slots = raw.get("slots") if isinstance(raw.get("slots"), dict) else {}
    for slot in SLOTS:
        value = str(slots.get(slot) or "").strip()
        data["slots"][slot] = value[:MAX_VALUE_CHARS] if value else EMPTY
    data["updated_at"] = str(raw.get("updated_at") or "")
    data["source_image"] = str(raw.get("source_image") or "")
    history = raw.get("history")
    data["history"] = [item for item in history if isinstance(item, dict)][-MAX_HISTORY:] if isinstance(history, list) else []
    # 旧版无图换装会沿用更早的参考图。仅当末条记录能证明关联已过时才清除。
    if raw.get("version", 1) == 1 and data["source_image"] and data["history"]:
        last = data["history"][-1]
        if last.get("at") == data["updated_at"] and not last.get("image"):
            data["source_image"] = ""
    pending = raw.get("pending")
    data["pending"] = pending if isinstance(pending, dict) and pending.get("slots") else None
    return data


def save(path: str, data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".outfit-", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def resolve_slot(name: str) -> str:
    """把口语/别名解析成标准槽位；认不出返回空串。"""
    text = str(name or "").strip()
    if not text:
        return ""
    if text in SLOTS:
        return text
    for slot, aliases in ALIASES.items():
        for alias in aliases:
            if alias == text or alias in text:
                return slot
    return ""


def normalize_changes(changes: Any) -> tuple[dict[str, str], list[str]]:
    """把 {槽位: 值} 整理成标准槽位；返回 (合法变更, 无法识别的槽位名)。"""
    mapped: dict[str, str] = {}
    unknown: list[str] = []
    if not isinstance(changes, dict):
        return mapped, unknown
    for raw_key, raw_value in changes.items():
        slot = resolve_slot(raw_key)
        if not slot:
            unknown.append(str(raw_key))
            continue
        value = str(raw_value if raw_value is not None else "").strip()
        value = value[:MAX_VALUE_CHARS] if value else EMPTY
        mapped[slot] = value
    return mapped, unknown


def apply(
    data: dict[str, Any],
    changes: dict[str, str],
    *,
    reason: str = "",
    source: str = "chat",
    image: str = "",
) -> dict[str, str]:
    """把变更写进快照；返回实际发生变化的 {槽位: 新值}。"""
    slots = data.setdefault("slots", _empty_slots())
    changed: dict[str, str] = {}
    detail: dict[str, dict[str, str]] = {}
    for slot, value in changes.items():
        if slot not in SLOTS:
            continue
        new_value = str(value or "").strip()[:MAX_VALUE_CHARS] or EMPTY
        old_value = str(slots.get(slot) or EMPTY)
        if new_value == old_value:
            continue
        slots[slot] = new_value
        changed[slot] = new_value
        detail[slot] = {"from": old_value, "to": new_value}
    # 文字换装后原图不再代表整套穿搭。确认新图时，即使九格相同也更新关联。
    if changed or image:
        data["source_image"] = str(image or "")
    if changed:
        now = now_local()
        data["updated_at"] = now.isoformat(timespec="seconds")
        history = list(data.get("history") or [])
        history.append({
            "at": now.isoformat(timespec="seconds"),
            "changes": detail,
            "reason": str(reason or "").strip(),
            "source": str(source or "chat"),
            "image": str(image or ""),
        })
        data["history"] = history[-MAX_HISTORY:]
    return changed


def public_text(data: dict[str, Any]) -> str:
    slots = data.get("slots") or {}
    return "｜".join(f"{slot} {slots.get(slot) or EMPTY}" for slot in PUBLIC_SLOTS)


def private_text(data: dict[str, Any]) -> str:
    slots = data.get("slots") or {}
    return "｜".join(f"{slot} {slots.get(slot) or EMPTY}" for slot in PRIVATE_SLOTS)


def full_text(data: dict[str, Any]) -> str:
    slots = data.get("slots") or {}
    return "\n".join(f"- {slot}：{slots.get(slot) or EMPTY}" for slot in SLOTS)


def changed_summary(changed: dict[str, str], limit: int = 4) -> str:
    # 回执优先念公开槽位（上衣/下装/鞋子…），私密槽位只在没有公开变化时才提
    ordered = [slot for slot in PUBLIC_SLOTS if slot in changed] + [slot for slot in PRIVATE_SLOTS if slot in changed]
    items = [f"{slot} {changed[slot]}" for slot in ordered]
    if len(items) > limit:
        rest = len(items) - limit
        items = items[:limit] + [f"等 {rest} 项"]
    return "、".join(items)


def memory_block(data: dict[str, Any]) -> str:
    """写入核心记忆的文本（只含公开槽位，不含内衣/内裤/丝袜）。"""
    stamp = str(data.get("updated_at") or "")[:16].replace("T", " ")
    when = f"（{stamp} 更新）" if stamp else ""
    return f"当前穿搭{when}：{public_text(data)}"
