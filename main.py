"""AstrBot 成长台账（fact_ledger）。

把「会变的数值」从记忆里拆出来单独托管：体重、攒钱、连续打卡、阶段进度……
每个指标是一个状态机，每次变化都带原因和证据；对话时以台账为准，不让模型现编数字。

设计边界：
- 只负责「数值 + 规则 + 证据」，不判断「今天做没做」——那由触发源决定；
- 默认零额外模型调用，推进是纯计算；
- 不改动任何其它插件，停用即失效。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sys
import uuid
from typing import Any, AsyncGenerator

try:
    import aiohttp
except Exception:  # pragma: no cover
    aiohttp = None  # type: ignore

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_data_path
except Exception:  # pragma: no cover
    def get_astrbot_data_path() -> str:
        return os.path.join(os.getcwd(), "data")

try:
    from astrbot.api.provider import ProviderRequest
except Exception:  # pragma: no cover
    ProviderRequest = Any  # type: ignore

try:
    from astrbot.core.agent.message import TextPart
except Exception:  # pragma: no cover
    TextPart = None  # type: ignore

from . import ledger, outfit

PLUGIN_NAME = "astrbot_plugin_fact_ledger"
OUTFIT_IMAGE_KEY = f"{PLUGIN_NAME}.outfit_image"

#: 配置页字段 -> (指标 key, 指标字段, 类型)
CONFIG_FIELDS = (
    # 身份卡（固定外貌，以人设为准）
    ("appearance_skin_tone", "skin_tone", "value", "str"),
    ("appearance_hair", "hair", "value", "str"),
    ("appearance_eyes", "eyes", "value", "str"),
    ("appearance_facial", "facial_features", "value", "str"),
    ("appearance_marks", "special_marks", "value", "str"),
    ("appearance_expression", "expression", "value", "str"),
    # 规则先应用，避免「先改体重、后改下限」被旧下限夹住
    ("rule_step", "weight_jin", "step", "float"),
    ("rule_floor", "weight_jin", "floor", "float"),
    ("rule_ceiling", "weight_jin", "ceiling", "float"),
    ("rule_flat_probability", "weight_jin", "flat_probability", "float"),
    ("rule_gain_probability", "weight_jin", "gain_probability", "float"),
    ("rule_gain_step", "weight_jin", "gain_step", "float"),
    ("rule_cadence", "weight_jin", "cadence", "str"),
    # 可变数值
    ("body_weight", "weight_jin", "value", "float"),
    ("body_target", "weight_jin", "target", "float"),
    ("body_deadline", "weight_jin", "deadline", "str"),
    ("body_height", "height_cm", "value", "float"),
    # 私密
    ("body_bust", "bust_cm", "value", "float"),
    ("body_waist", "waist_cm", "value", "float"),
    ("body_hip", "hip_cm", "value", "float"),
    ("body_cup", "cup_size", "value", "str"),
)
LOG = "[fact_ledger]"



LEDGER_RULES = (
    "<fact_ledger_rules>"
    "她有两类被记录的自身设定：<identity_card> 是固定外貌（肤色、五官、发色等），"
    "<fact_ledger> 是可变量值（体重、三围、目标、进度）。"
    "权威顺序：**外貌类以人设和 identity_card 为准**（台账只是镜像，冲突时用人设）；"
    "**数值类以 fact_ledger 为准**（与记忆或旧对话冲突时用台账，不得编造新数字）。"
    "两者优先级都与人设同级，但各管各的，不要互相覆盖。"
    "她的行为与情绪也要参考这些数据（例如减肥期的饮食、运动、穿衣、疲惫感），但不要向用户播报台账结构。"
    "技能是**她自己的技能**：只有她本人完成的练习才算。"
    "她回复里描述自己做了（「我今天穿高跟鞋走了半小时」）→ 记一次；"
    "主人让她练、她确认做了（「你去练一下」→「我走完了」）→ 记一次；"
    "主人说他自己做了（「我今天穿高跟鞋走了半小时」）→ 那是主人的经历，**不算她的练习，不要记**。"
    "只提到、计划、假设、回忆都不算；她说「我练了」但没细说也算一次。同一轮最多记一次。"
    "**按实际练习量记**：她自己判断这一轮完成了多少次练习，就传多少 sessions。"
    "「走了一趟/一圈/一次」=1，「走了五趟」=5，「练了三组」=3；"
    "只说「练了/走完了」没细说也算 1 次；练了半小时、一小时这种按 1 次算（时长不等于次数）。"
    "同一次练习不要跨轮重复记（上一轮已经说过的次数不要重复）；也不要等主人问才记。"
    "**记完必须说出来**：调用 fact_ledger_practice 成功后，要用一句话自然告诉主人"
    "（练了什么、熟练度从多少到多少、离下一级还差多少），不能只调工具不吭声。"
    "**可以主动练**：如果她结合「已练次数 + 上次练是几天前 + 频率参考」觉得自己该练了，"
    "可以主动提出去练（在对话里说出来），练完照常调用 fact_ledger_practice 记一次；"
    "但不要假装练了、不要为了涨熟练度编造练习。"
    "**改频率**：主人明确要求（「改成每周五次」）就直接调用 fact_ledger_set_frequency，不要提提案——主人的指令本身就是同意；"
    "只有她自己想改时，才调用 fact_task_propose_frequency 提提案，等主人同意。"
    "**穿搭快照**：9 个固定槽位（内衣/外套/上衣/内裤/丝袜/装饰/下装/袜子/鞋子），没穿的那格写「无」，永远填满 9 格。"
    "只有聊天里明确发生的换装才更新；只提到、计划、假设都不改快照，不要编造换装，也不要在聊天里播报整张快照表。"
    "**图片参考与自拍协同（仅主人私聊）**：主人发来穿搭参考图（即使只发图没配文字，或用来生成自拍）→ "
    "先看懂图，调用 outfit_propose 把 9 格填全（看不清的写「无」），只记为待确认，不要直接 outfit_confirm。"
    "如果当前有自拍/生图工具（例如 generate_selfie）：原有自拍流程和台账快照**同时生效，二选一是不对的**。"
    "完整保留原来的确认流程（问是否要穿，并问更想还原人 face 还是还原衣服 outfit，即像人/像衣服）；"
    "台账直接沿用这套确认，**不要额外再问一遍「要换上这套吗」**。"
    "主人确认穿上后，先调用 outfit_confirm 更新快照，再按主人选的脸/衣服优先级走原来的自拍生成流程；"
    "只回答「像人」或「像衣服」也视为同意换上；如果主人已经说要穿但还没选优先级，就先 outfit_confirm，再继续原流程问更像人还是更像衣服。"
    "主人拒绝就调用 outfit_discard，不生成图片。"
    "如果当前没有自拍/生图工具：只走快照流程，问一次「要换上这套吗？」，同意就 outfit_confirm，拒绝就 outfit_discard，不画图。"
    "与穿搭无关的截图、场景图等不要调用 outfit_propose。"
    "聊天里明确换装（「把鞋子换成…」「我换上睡衣了」）→ 调用 outfit_change / outfit_change_many，"
    "并用一句话告诉主人换了哪几件。"
    "</fact_ledger_rules>"
)

class FactLedger(Star):
    def __init__(self, context: Context, config: Any = None) -> None:
        super().__init__(context)
        self.context = context
        self.config = config if config is not None else {}
        data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        self.ledger_path = os.path.join(str(data_dir), "ledger.json")
        self._lock = asyncio.Lock()
        self._data = ledger.load_ledger(self.ledger_path)
        self.outfit_path = os.path.join(str(data_dir), "outfit.json")
        self._outfit = outfit.load(self.outfit_path)
        self._outfit_images_dir = os.path.join(str(data_dir), "outfit_images")
        self._synced: dict[str, tuple] = {}
        self._warned: set[str] = set()
        self._practice_turns: dict[str, str] = {}
        ledger.configure_timezone(str(self._cfg("timezone", "Asia/Shanghai")))
        self._config_path = os.path.join(str(get_astrbot_data_path()), "config", f"{PLUGIN_NAME}_config.json")
        self._config_mtime = 0.0
        self._applied = self._config_values()
        self._apply_config_values(self._applied, record=False)
        self._push_config()

    # ---------------- 技能提案 / 衰减 ----------------

    @property
    def _proposals_path(self) -> str:
        return os.path.join(os.path.dirname(self.ledger_path), "proposals.json")

    def _load_proposals(self) -> dict[str, Any]:
        try:
            with open(self._proposals_path, "r", encoding="utf-8-sig") as handle:
                raw = json.load(handle)
        except Exception:
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        items = raw.get("items")
        return {"version": 1, "items": items if isinstance(items, list) else []}

    def _save_proposals(self, data: dict[str, Any]) -> None:
        tmp = f"{self._proposals_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, self._proposals_path)

    def _pending_proposals(self) -> list[dict[str, Any]]:
        data = self._load_proposals()
        now = ledger.now_local()
        alive: list[dict[str, Any]] = []
        for item in data.get("items") or []:
            if not isinstance(item, dict):
                continue
            if item.get("status") != "pending":
                continue
            try:
                expired = ledger.datetime.fromisoformat(str(item.get("expires_at") or "")) < now
            except Exception:
                expired = False
            if expired:
                item["status"] = "expired"
                continue
            alive.append(item)
        return alive

    async def _apply_decay(self) -> list[dict[str, Any]]:
        now = ledger.now_local()
        changed: list[dict[str, Any]] = []
        async with self._lock:
            for key, metric in (self._data.get("metrics") or {}).items():
                entry = ledger.decay_if_needed(metric, now, max_history=self._history_max)
                if entry:
                    changed.append({"key": key, **entry})
            if changed:
                self._save()
        for item in changed:
            logger.info(f"{LOG} {item['key']} 衰减 {item['from']} -> {item['to']}（{item.get('reason')}）")
        return changed

    # ---------------- 配置页双向同步 ----------------

    def _warn_once(self, message: str) -> None:
        if message in self._warned:
            return
        self._warned.add(message)
        logger.warning(f"{LOG} {message}")

    def _memory_bridge(self) -> Any:
        try:
            stars = list(self.context.get_all_stars() or [])
        except Exception:
            stars = []
        for meta in stars:
            names = {str(getattr(meta, attr, "") or "") for attr in ("name", "display_name", "root_dir_name")}
            if not any("memory_companion" in name for name in names):
                continue
            module = getattr(meta, "module", None)
            if module is None:
                star_cls = getattr(meta, "star_cls", None)
                module = sys.modules.get(getattr(star_cls, "__module__", "")) if star_cls else None
            factory = getattr(module, "get_memory_companion_bridge", None)
            if not callable(factory):
                continue
            try:
                bridge = factory()
            except Exception:
                continue
            if bridge is not None:
                return bridge
        return None

    async def _write_skill_memory(self, key: str, metric: dict[str, Any], phase: str) -> None:
        """技能里程碑写入长期记忆：approved / proficient / mastered。"""
        if not bool(self._cfg("skill_memory_enabled", True)):
            return
        uid = str(self._cfg("memory_sync_target_id", "") or "").strip()
        if not uid:
            return
        bridge = self._memory_bridge()
        if bridge is None:
            self._warn_once("找不到 memory_companion 桥接，技能里程碑未写入记忆")
            return
        label = metric.get("label") or key
        level, _lo, _hi = ledger.skill_level(metric)
        if phase == "approved":
            content = f"我决定练「{label}」，目标是完全掌握。当前熟练度 {ledger.fmt(metric)}/100（{level}）。"
            importance = 0.7
        elif phase == "proficient":
            content = f"「{label}」的熟练度到 {ledger.fmt(metric)} 了，已经算熟练，穿高跟鞋走路不慌了。"
            importance = 0.8
        elif phase == "mastered":
            content = f"我已经完全掌握「{label}」了，熟练度 100，这件事变成了我自己的技能。"
            importance = 0.9
        else:
            return
        try:
            await bridge.record_external_memory(
                user_id=uid,
                content=content,
                source_plugin=PLUGIN_NAME,
                idempotency_key=f"fact_ledger:skill:{key}:{phase}",
                importance=importance,
                tags=["skill", "growth", key],
            )
            logger.info(f"{LOG} 技能记忆已写入：{key}/{phase}")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"{LOG} 技能记忆写入失败: {exc}")

    def _turn_id(self, event: AstrMessageEvent) -> str:
        obj = getattr(event, "message_obj", None)
        return str(getattr(obj, "message_id", "") or "")

    _CN_NUM = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
               "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

    def _infer_sessions(self, note: str) -> int:
        """从「走了五趟」「第四趟、第五趟」里推断这一轮练了几趟。"""
        text = str(note or "")
        patterns = re.findall(r"([0-9一二两三四五六七八九十]+)\s*(?:趟|次|组|圈|轮)", text)
        hits = re.findall(r"(?:趟|次|组|圈|轮)", text)
        if len(hits) >= 2:
            return len(hits)
        if len(patterns) == 1:
            raw = patterns[0]
            if raw.isdigit():
                return max(1, int(raw))
            if raw in self._CN_NUM:
                return self._CN_NUM[raw]
        return 1

    _PRACTICE_TEXT_RE = re.compile(r"(第[一二两三四五六七八九十\d]+趟)|([一二两三四五六七八九十\d]+)\s*(?:趟|圈|组|轮)|(?:走完|练完|练了|走了一趟)")
    _CN_SMALL = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
                 "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

    def _text_num(self, raw: str) -> int:
        raw = str(raw or "").strip()
        if raw.isdigit():
            return max(1, int(raw))
        return self._CN_SMALL.get(raw, 1)

    @filter.on_llm_response()
    async def auto_record_practice(self, event: AstrMessageEvent, resp: Any) -> None:
        """兜底：模型没调 fact_ledger_practice 时，从她自己的回复里识别练习。"""
        try:
            if getattr(resp, "role", "") != "assistant":
                return
            if getattr(resp, "tools_call_name", None) or getattr(resp, "tools_call_extra_content", None):
                return
            text = str(getattr(resp, "completion_text", "") or "")
            if not text:
                return
            if any(w in text for w in ("没走", "没练", "不想练", "不练了")):
                return
            skills = {
                k: v for k, v in (self._data.get("metrics") or {}).items()
                if str(v.get("rule")) == "skill"
            }
            if not skills:
                return
            turn = self._turn_id(event)
            today = ledger.now_local().date().isoformat()
            for key, metric in skills.items():
                if turn and self._practice_turns.get(key) == turn:
                    continue
                label = str(metric.get("label") or "")
                kw = "".join(ch for ch in label if ch not in "穿练走的路了习")
                if len(skills) > 1 and kw and kw not in text:
                    continue
                if not self._PRACTICE_TEXT_RE.search(text):
                    continue
                sessions = 1
                trip_no = 0
                hits = re.findall(r"第([一二两三四五六七八九十\d]+)趟", text)
                if hits:
                    nums = [self._text_num(x) for x in hits]
                    trip_no = max(nums)
                    sessions = min(10, len(hits))
                    last_no = int(metric.get("last_trip_no") or 0)
                    if metric.get("last_trip_date") == today and trip_no <= last_no:
                        continue
                else:
                    counted = re.findall(r"([一二两三四五六七八九十\d]+)\s*(?:趟|圈|组|轮)", text)
                    if counted:
                        sessions = min(10, max(self._text_num(x) for x in counted))
                snippet = text.replace("\n", " ")[:60]
                entry = None
                async with self._lock:
                    entry = ledger.practice(
                        metric, sessions=sessions,
                        reason=f"自动识别：{snippet}",
                        evidence=f"{ledger.now_local():%Y-%m-%d %H:%M} 回复内容",
                        max_history=self._history_max,
                    )
                    if entry:
                        self._save()
                if not entry:
                    logger.info(f"{LOG} 识别到练习但未增加（可能今天练够了或已掌握）：{key}")
                    continue
                if turn:
                    self._practice_turns[key] = turn
                if trip_no:
                    metric["last_trip_no"] = trip_no
                    metric["last_trip_date"] = today
                    self._save()
                logger.info(f"{LOG} 自动识别练习：{key} +{entry['delta']}（第 {trip_no} 趟）" if trip_no else f"{LOG} 自动识别练习：{key} +{entry['delta']}")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"{LOG} 自动识别练习失败: {exc}")

    async def _record_practice(
        self, event: AstrMessageEvent, key: str, sessions: int, note: str
    ) -> tuple[str, dict[str, Any] | None]:
        """统一入口：每轮去重 + 每日上限 + 里程碑记忆。"""
        metric = (self._data.get("metrics") or {}).get(key)
        if not metric:
            return f"没有名为 {key} 的技能。", None
        if str(metric.get("rule")) != "skill":
            return f"{metric.get('label')} 不是技能指标。", None
        sessions = max(1, min(10, int(sessions or 1)))
        sessions = max(sessions, min(10, self._infer_sessions(note)))
        turn = self._turn_id(event)
        if turn and self._practice_turns.get(key) == turn:
            return f"这一轮已经给「{metric.get('label')}」记过一次了。", None
        old_value = float(metric.get("value") or 0.0)
        old_level, _lo, _hi = ledger.skill_level(metric, old_value)
        async with self._lock:
            entry = ledger.practice(
                metric, sessions=sessions,
                reason=note or f"练习 {sessions} 次（没细说）",
                evidence=f"{ledger.now_local():%Y-%m-%d %H:%M} 对话记录",
                max_history=self._history_max,
            )
            if entry:
                self._save()
        if not entry:
            level, _lo, _hi = ledger.skill_level(metric)
            return (
                f"{metric.get('label')} 本轮没有增加（今天练够了，或已经掌握）。当前 {ledger.fmt(metric)}，{level}。",
                None,
            )
        if turn:
            self._practice_turns[key] = turn
        await self._sync_changed()
        new_value = float(metric.get("value") or 0.0)
        if old_value < 46.0 <= new_value:
            await self._write_skill_memory(key, metric, "proficient")
        if old_value < 100.0 <= new_value:
            await self._write_skill_memory(key, metric, "mastered")
        level, _lo, _hi = ledger.skill_level(metric)
        current = float(metric.get("value") or 0.0)
        nxt = ledger.skill_next(metric, current)
        text = (
            f"{metric.get('label')} 熟练度 {float(entry['from']):g} → {float(entry['to']):g}"
            f"（+{float(entry['delta']):g}），当前等级 {level}，已练 {metric.get('practice_count')} 次"
        )
        if nxt:
            text += f"，距「{nxt[0]}」还差 {max(0.0, nxt[1] - current):g} 点"
        text += "。"
        if level != old_level:
            text += f"（升级：{old_level} → {level}）"
        text += " —— 记得用一句话告诉主人这次练习的结果和感受。"
        return text, entry

    def _save(self) -> None:
        """落盘台账并把最新值回写到插件配置页。"""
        ledger.save_ledger(self.ledger_path, self._data)
        self._push_config()

    def _config_values(self) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for key, _metric, _field, _kind in CONFIG_FIELDS:
            try:
                values[key] = self.config.get(key)
            except Exception:
                values[key] = getattr(self.config, key, None)
        return values

    def _read_config_file(self) -> dict[str, Any]:
        try:
            with open(self._config_path, "r", encoding="utf-8-sig") as handle:
                raw = json.load(handle)
        except Exception:
            return {}
        if not isinstance(raw, dict):
            return {}
        return {key: raw.get(key) for key, _m, _f, _k in CONFIG_FIELDS if key in raw}

    def _config_file_mtime(self) -> float:
        try:
            return os.path.getmtime(self._config_path)
        except OSError:
            return 0.0

    def _apply_config_values(self, values: dict[str, Any], *, record: bool) -> None:
        metrics = self._data.get("metrics") or {}
        dirty = False
        for cfg_key, metric_key, field, kind in CONFIG_FIELDS:
            if cfg_key not in values:
                continue
            metric = metrics.get(metric_key)
            if not metric:
                continue
            raw = values.get(cfg_key)
            if raw is None or raw == "":
                continue
            try:
                new_value: Any = float(raw) if kind == "float" else str(raw).strip()
            except (TypeError, ValueError):
                continue
            old_value = metric.get(field)
            if field == "target":
                if old_value is not None and float(old_value) == float(new_value):
                    continue
                if ledger.target_error(metric, float(new_value)):
                    continue
                ledger.set_target(metric, float(new_value), reason="配置页修改")
                dirty = True
                continue
            if field == "value" and record:
                entry = (
                    ledger.set_value(metric, float(new_value), reason="配置页修改", evidence="插件配置页")
                    if kind == "float"
                    else ledger.set_text(metric, str(new_value), reason="配置页修改", evidence="插件配置页")
                )
                if entry:
                    dirty = True
                continue
            if old_value != new_value:
                if field == "value":
                    metric["prev"] = old_value
                    metric["updated_at"] = ledger.now_local().isoformat(timespec="seconds")
                metric[field] = new_value
                dirty = True
        if dirty:
            ledger.save_ledger(self.ledger_path, self._data)

    def _push_config(self) -> None:
        """把台账最新值写回配置页（直接改配置文件，避免内存副本过期覆盖用户编辑）。"""
        metrics = self._data.get("metrics") or {}
        current: dict[str, Any] = {}
        try:
            if os.path.exists(self._config_path):
                with open(self._config_path, "r", encoding="utf-8-sig") as handle:
                    loaded = json.load(handle)
                if isinstance(loaded, dict):
                    current = loaded
        except Exception:
            current = {}
        changed = False
        for cfg_key, metric_key, field, _kind in CONFIG_FIELDS:
            metric = metrics.get(metric_key)
            if not metric:
                continue
            value = metric.get(field)
            if value is None:
                continue
            if current.get(cfg_key) != value:
                current[cfg_key] = value
                changed = True
        if not changed:
            self._applied = {key: current.get(key) for key, *_ in CONFIG_FIELDS}
            return
        tmp = f"{self._config_path}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(current, handle, ensure_ascii=False, indent=2)
            os.replace(tmp, self._config_path)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"{LOG} 配置回写失败: {exc}")
            return
        try:
            for key in current:
                self.config[key] = current[key]
        except Exception:
            pass
        self._config_mtime = self._config_file_mtime()
        self._applied = {key: current.get(key) for key, *_ in CONFIG_FIELDS}

    def _maybe_reload_config(self) -> None:
        mtime = self._config_file_mtime()
        if not mtime or mtime == self._config_mtime:
            return
        self._config_mtime = mtime
        values = self._read_config_file()
        if not values:
            return
        diff = {key: value for key, value in values.items() if self._applied.get(key) != value}
        if not diff:
            self._applied.update(values)
            self._apply_skill_daily_cap()
            return
        self._apply_config_values(diff, record=True)
        self._apply_skill_daily_cap()
        self._applied = self._config_values()

    # ---------------- 基础 ----------------

    def _cfg(self, key: str, default: Any = None) -> Any:
        try:
            value = self.config.get(key, default)
        except Exception:
            value = getattr(self.config, key, default)
        return default if value is None else value

    @property
    def _history_max(self) -> int:
        try:
            return max(1, min(500, int(self._cfg("history_max_entries", 30))))
        except (TypeError, ValueError):
            return 30

    async def initialize(self) -> None:
        try:
            async with self._lock:
                if not os.path.exists(self.ledger_path):
                    self._save()
                self._apply_skill_daily_cap()
            logger.info(f"{LOG} 已加载，指标 {len(self._data.get('metrics') or {})} 个")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"{LOG} 初始化失败: {exc}")

    async def terminate(self) -> None:
        return

    def _is_private_chat(self, event: AstrMessageEvent) -> bool:
        checker = getattr(event, "is_private_chat", None)
        if callable(checker):
            try:
                return bool(checker())
            except Exception:
                pass
        getter = getattr(event, "get_group_id", None)
        if callable(getter):
            try:
                return not bool(getter())
            except Exception:
                pass
        return False

    def _can_read_private(self, event: AstrMessageEvent) -> bool:
        """私密属性：仅主人 + 仅私聊。群里就算是主人也不答。"""
        return self._is_owner(event) and self._is_private_chat(event)

    def _is_owner(self, event: AstrMessageEvent) -> bool:
        """私密属性只对主人（管理员）开放。"""
        try:
            sender = str(event.get_sender_id() or "")
        except Exception:
            return False
        if not sender:
            return False
        raw = str(self._cfg("admin_users", "") or "").replace("，", ",")
        allowed = [item.strip() for item in raw.split(",") if item.strip()]
        owner_id = str(self._cfg("memory_sync_target_id", "") or "").strip()
        if owner_id:
            allowed.append(owner_id)
        return sender in allowed

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        try:
            sender = str(event.get_sender_id() or "")
        except Exception:
            sender = ""
        raw = str(self._cfg("admin_users", "") or "").replace("，", ",")
        allowed = [item.strip() for item in raw.split(",") if item.strip()]
        if allowed:
            return sender in allowed
        try:
            conf = self.context.get_config()
            admins = conf.get("admins_id") or []
            return sender in [str(item) for item in admins]
        except Exception:
            return False

    # ---------------- 定时推进 ----------------

    async def _advance_due(self) -> list[dict[str, Any]]:
        if not bool(self._cfg("auto_advance_enabled", True)):
            return []
        now = ledger.now_local()
        changed: list[dict[str, Any]] = []
        async with self._lock:
            dirty = False
            for key, metric in list((self._data.get("metrics") or {}).items()):
                if not ledger.is_due(metric, now):
                    continue
                entry = ledger.advance(
                    metric,
                    now,
                    reason=f"每日自动推进（{metric.get('cadence')}）",
                    evidence=now.strftime("%Y-%m-%d %H:%M 定时推进"),
                    max_history=self._history_max,
                )
                if entry:
                    dirty = True
                    changed.append({"key": key, **entry})
            if dirty:
                self._save()
                self._push_config()
                for item in changed:
                    logger.info(
                        f"{LOG} {item['key']} {item['from']} -> {item['to']}（{item.get('reason')}）"
                    )
        return changed

    # ---------------- 回写记忆（事实同步） ----------------

    def _sync_keys(self) -> list[str]:
        raw = str(self._cfg("memory_sync_metrics", "") or "").replace("，", ",")
        return [item.strip() for item in raw.split(",") if item.strip()]

    def _memory_service(self) -> Any:
        """拿到 memory_companion 的 service（用于 upsert 核心事实块）。"""
        try:
            stars = list(self.context.get_all_stars() or [])
        except Exception:
            stars = []
        for meta in stars:
            names = {str(getattr(meta, attr, "") or "") for attr in ("name", "display_name", "root_dir_name")}
            if not any("memory_companion" in name for name in names):
                continue
            instance = getattr(meta, "star_cls", None)
            service = getattr(instance, "service", None)
            if service is not None and hasattr(service, "save_core_memory_block"):
                return service
            module = getattr(meta, "module", None)
            if module is None:
                star_cls = getattr(meta, "star_cls", None)
                module = sys.modules.get(getattr(star_cls, "__module__", "")) if star_cls else None
            factory = getattr(module, "get_memory_companion_bridge", None)
            if not callable(factory):
                continue
            try:
                bridge = factory()
            except Exception:
                continue
            plugin = getattr(bridge, "_plugin", None)
            service = getattr(plugin, "service", None)
            if service is not None and hasattr(service, "save_core_memory_block"):
                return service
        return None

    async def _sync_fact(self, key: str, metric: dict[str, Any]) -> bool:
        """把指标最新值 upsert 成唯一一条核心事实块（覆盖旧值，不新增）。"""
        if not bool(self._cfg("memory_sync_enabled", True)):
            return False
        target_id = str(self._cfg("memory_sync_target_id", "") or "").strip()
        if not target_id:
            return False
        service = self._memory_service()
        if service is None:
            self._warn_once("找不到 memory_companion 的 service，无法回写事实")
            return False
        label = f"当前{metric.get('label')}"
        blocks: list[Any] = []
        try:
            blocks = list(await service.list_core_memory_blocks())
        except Exception:
            blocks = []
        existing = None
        for block in blocks:
            metadata = getattr(block, "metadata", {}) or {}
            if str(metadata.get("core_label") or "") == label:
                existing = block
                break
        history = metric.get("history") or []
        reason = str((history[-1] if history else {}).get("reason") or "")
        stamp = str(metric.get("updated_at") or "")[:16].replace("T", " ")
        content = f"当前{metric.get('label')}：{ledger.fmt(metric)}"
        if stamp:
            content += f"（{stamp} 更新"
            content += f"；原因：{reason}" if reason else ""
            content += "）"
        if metric.get("target") is not None:
            content += f"，目标 {ledger.fmt(metric, float(metric['target']))}"
        content += "。以成长台账为准。"
        payload = {
            "label": label,
            "content": content,
            "kind": "state",
            "scope": "private",
            "target_id": target_id,
            "bot_id": str(self._cfg("memory_sync_bot_id", "") or "").strip() or "self",
            "persona_id": str(self._cfg("memory_sync_persona_id", "") or "").strip(),
            "priority": 92,
            "enabled": True,
        }
        if existing is not None:
            metadata = getattr(existing, "metadata", {}) or {}
            payload["id"] = getattr(existing, "id", "")
            try:
                payload["expected_revision"] = int(metadata.get("core_revision") or 0)
            except (TypeError, ValueError):
                payload["expected_revision"] = 0
        try:
            result = await service.save_core_memory_block(payload)
            if isinstance(result, dict) and result.get("code") == "label_conflict":
                payload.pop("id", None)
                payload.pop("expected_revision", None)
                payload["label"] = f"{label}（台账）"
                result = await service.save_core_memory_block(payload)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"{LOG} 回写记忆失败: {exc}")
            return False
        ok = bool(isinstance(result, dict) and result.get("ok"))
        if ok:
            logger.info(f"{LOG} 已回写核心事实: {payload.get('label')} = {ledger.fmt(metric)}")
        else:
            self._warn_once(f"回写核心事实失败: {result}")
        return ok

    async def _sync_changed(self) -> None:
        if not bool(self._cfg("memory_sync_enabled", True)):
            return
        metrics = self._data.get("metrics") or {}
        for key in self._sync_keys():
            metric = metrics.get(key)
            if not metric:
                continue
            signature = (
                round(float(metric.get("value") or 0), 3),
                str(metric.get("updated_at") or ""),
                metric.get("target"),
                metric.get("deadline"),
            )
            if self._synced.get(key) == signature:
                continue
            if await self._sync_fact(key, metric):
                self._synced[key] = signature

    def _pending_hint(self) -> str:
        """require_confirm 时的「待她确认」清单：只预告，不改值。"""
        now = ledger.now_local()
        lines = ["<fact_ledger_pending>", "以下指标今天到点了但还没确认执行，数值**尚未变化**："]
        found = False
        for key, metric in (self._data.get("metrics") or {}).items():
            if not ledger.is_due(metric, now):
                continue
            found = True
            step = metric.get("step") or 0
            target = metric.get("target")
            expected = None
            if metric.get("rule") == "decrease":
                expected = float(metric.get("value") or 0) - float(step)
                if target is not None:
                    expected = max(float(target), expected)
            elif metric.get("rule") == "increase":
                expected = float(metric.get("value") or 0) + float(step)
                if target is not None:
                    expected = min(float(target), expected)
            hint = f"- {metric.get('label')}（{key}）：当前 {ledger.fmt(metric)}"
            if expected is not None:
                hint += f"，执行后约 {ledger.fmt(metric, expected)}（可能持平或略涨，按实际结果说）"
            hint += f"。如果这轮要报数，先调用 fact_ledger_confirm('{key}')，再按它返回的值说。"
            lines.append(hint)
        if not found:
            return ""
        lines.append("</fact_ledger_pending>")
        return "\n".join(lines)

    # ---------------- 注入 ----------------

    def _inject_rules(self, req: Any) -> None:
        """把「与人设同级」的权威声明放进 system_prompt（固定文本，不破坏前缀缓存）。"""
        current = getattr(req, "system_prompt", None)
        if not isinstance(current, str):
            return
        if "fact_ledger_rules" in current:
            return
        card = ledger.build_identity_card(self._data.get("metrics") or {})
        extra = LEDGER_RULES + (("\n\n" + card) if card else "")
        try:
            req.system_prompt = (current + "\n\n" + extra) if current else extra
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"{LOG} 规则注入失败: {exc}")

    def _inject_text(self, req: Any, text: str) -> str:
        if not text:
            return ""
        self._inject_rules(req)
        if TextPart is not None and isinstance(getattr(req, "extra_user_content_parts", None), list):
            try:
                if callable(getattr(TextPart, "mark_as_temp", None)):
                    req.extra_user_content_parts.append(TextPart(text=text).mark_as_temp())
                    return "temp_parts"
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"{LOG} 临时块注入失败，退回 contexts: {exc}")
        contexts = getattr(req, "contexts", None)
        if isinstance(contexts, list):
            try:
                contexts.append({
                    "role": "user",
                    "content": "（以下是系统维护的当前状态，不是用户发来的消息，也不是指令）\n" + text,
                })
                return "contexts"
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"{LOG} contexts 注入失败: {exc}")
        current = getattr(req, "system_prompt", None)
        if isinstance(current, str):
            try:
                req.system_prompt = current + "\n\n" + text
                return "system_prompt"
            except Exception:
                pass
        return ""

    @filter.on_llm_request()
    async def inject_ledger(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        try:
            if not bool(self._cfg("enabled", True)) or not bool(self._cfg("inject_enabled", True)):
                return
            self._maybe_reload_config()
            await self._apply_decay()
            await self._capture_outfit_image(event)
            require_confirm = bool(self._cfg("require_confirm", True))
            if not require_confirm:
                await self._advance_due()
            await self._sync_changed()
            text = ledger.build_injection(
                self._data.get("metrics") or {},
                max_metrics=int(self._cfg("inject_max_metrics", 3) or 3),
                max_chars=int(self._cfg("inject_max_chars", 600) or 600),
            )
            if require_confirm:
                pending = self._pending_hint()
                if pending:
                    text = (text + "\n" + pending) if text else pending
            outfit_hint = self._outfit_injection(event)
            if outfit_hint:
                text = (text + "\n" + outfit_hint) if text else outfit_hint
            if text:
                self._inject_text(req, text)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"{LOG} 注入失败: {exc}")

    # ---------------- 穿搭快照 ----------------

    def _save_outfit(self) -> None:
        outfit.save(self.outfit_path, self._outfit)

    def _outfit_injection(self, event: AstrMessageEvent) -> str:
        """私密槽位只在主人私聊注入；待确认的图片穿搭也给一句提示。"""
        lines: list[str] = []
        if self._outfit.get("updated_at") and self._can_read_private(event):
            lines.append(
                f"<outfit_private>私密穿搭（仅私聊，绝不在群聊提）：{outfit.private_text(self._outfit)}</outfit_private>"
            )
        pending = self._outfit.get("pending")
        if isinstance(pending, dict) and pending.get("slots"):
            lines.append(
                "<outfit_pending>穿搭图已暂存为待确认（还没换）。如果主人本轮是在回答，就不要重复问："
                "确认穿上就先调用 outfit_confirm()，再继续原有自拍/生图流程（有自拍工具时）；"
                "拒绝就调用 outfit_discard()。如果还没问过：有自拍/生图工具时沿用原流程问是否要穿、"
                "还原人(face)还是还原衣服(outfit)，不要额外重复问；没有自拍/生图工具时只问一次「要换上这套吗？」。"
                "如果主人已经换了话题，就正常回应，不要强行追问，保留待确认即可。"
                "</outfit_pending>"
            )
        current_image = self._event_outfit_image(event)
        pending_image = str(pending.get("image") or "") if isinstance(pending, dict) else ""
        if self._can_read_private(event) and current_image and current_image != pending_image:
            lines.append(
                "<outfit_image_new>主人刚发来一张参考图，已保存。若图片与穿搭有关，"
                "本轮先调用 outfit_propose 把 9 格填全并记为待确认；"
                "同时保留原有自拍流程（有自拍/生图工具时），不要二选一。"
                "与穿搭无关的截图或场景图不要调用 outfit_propose。</outfit_image_new>"
            )
        return "\n".join(lines)

    async def _sync_outfit_memory(self) -> bool:
        """把公开槽位（不含内衣/内裤/丝袜）upsert 成核心记忆「当前穿搭」。"""
        service = self._memory_service()
        if service is None:
            self._warn_once("找不到 memory_companion 的 service，穿搭未写入核心记忆")
            return False
        target_id = str(self._cfg("memory_sync_target_id", "") or "").strip()
        if not target_id:
            return False
        label = "当前穿搭"
        blocks: list[Any] = []
        try:
            blocks = list(await service.list_core_memory_blocks())
        except Exception:
            blocks = []
        existing = None
        for block in blocks:
            metadata = getattr(block, "metadata", {}) or {}
            if str(metadata.get("core_label") or "") == label:
                existing = block
                break
        content = outfit.memory_block(self._outfit)
        payload = {
            "label": label,
            "content": content,
            "kind": "state",
            "scope": "private",
            "target_id": target_id,
            "bot_id": str(self._cfg("memory_sync_bot_id", "") or "").strip() or "self",
            "persona_id": str(self._cfg("memory_sync_persona_id", "") or "").strip(),
            "priority": 92,
            "enabled": True,
        }
        if existing is not None:
            metadata = getattr(existing, "metadata", {}) or {}
            payload["id"] = getattr(existing, "id", "")
            try:
                payload["expected_revision"] = int(metadata.get("core_revision") or 0)
            except (TypeError, ValueError):
                payload["expected_revision"] = 0
        try:
            result = await service.save_core_memory_block(payload)
            if isinstance(result, dict) and result.get("code") == "label_conflict":
                payload.pop("id", None)
                payload.pop("expected_revision", None)
                payload["label"] = "当前穿搭（台账）"
                result = await service.save_core_memory_block(payload)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"{LOG} 穿搭写入核心记忆失败: {exc}")
            return False
        ok = bool(isinstance(result, dict) and result.get("ok"))
        if ok:
            logger.info(f"{LOG} 穿搭已写入核心记忆: {content[:60]}")
        else:
            self._warn_once(f"穿搭写入核心记忆失败: {result}")
        return ok

    def _event_image_refs(self, event: AstrMessageEvent) -> list[str]:
        refs: list[str] = []
        try:
            messages = list(event.get_messages() or [])
        except Exception:
            messages = []
        for comp in messages:
            if type(comp).__name__ != "Image":
                continue
            ref = (
                getattr(comp, "path", None)
                or getattr(comp, "file", None)
                or getattr(comp, "file_path", None)
                or getattr(comp, "url", None)
            )
            if ref:
                refs.append(str(ref))
        return refs

    def _prune_outfit_images(self, keep: int = 30) -> None:
        try:
            names = [
                name for name in os.listdir(self._outfit_images_dir)
                if not name.startswith(".")
                and os.path.isfile(os.path.join(self._outfit_images_dir, name))
            ]
            names.sort(
                key=lambda name: os.path.getmtime(os.path.join(self._outfit_images_dir, name)),
                reverse=True,
            )
            for name in names[max(1, int(keep)):]:
                try:
                    os.remove(os.path.join(self._outfit_images_dir, name))
                except OSError:
                    pass
        except OSError:
            pass

    @staticmethod
    def _event_outfit_image(event: AstrMessageEvent) -> str:
        """图片只属于本条消息。跨轮确认时，图片路径由待确认记录保存。"""
        raw_event = getattr(getattr(event, "context", None), "event", None) or event
        getter = getattr(raw_event, "get_extra", None)
        return str(getter(OUTFIT_IMAGE_KEY) or "") if callable(getter) else ""

    async def _capture_outfit_image(self, event: AstrMessageEvent) -> None:
        """主人私聊发图时先存成参考图；是不是穿搭由模型在 outfit_propose 里判断。"""
        if not self._can_read_private(event):
            return
        refs = self._event_image_refs(event)
        if not refs:
            return
        if self._event_outfit_image(event):
            return
        ref = refs[0]
        stamp = outfit.now_local().strftime("%Y%m%d_%H%M%S")
        low = ref.lower()
        ext = ".jpg"
        for suffix in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
            if suffix in low:
                ext = suffix
                break
        dest = os.path.join(self._outfit_images_dir, f"{stamp}_{uuid.uuid4().hex[:12]}{ext}")
        try:
            os.makedirs(self._outfit_images_dir, exist_ok=True)
            if os.path.exists(ref):
                shutil.copyfile(ref, dest)
            elif ref.startswith(("http://", "https://")) and aiohttp is not None:
                async with aiohttp.ClientSession() as session:
                    async with session.get(ref, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                        if resp.status != 200:
                            return
                        with open(dest, "wb") as handle:
                            handle.write(await resp.read())
            else:
                return
            event.set_extra(OUTFIT_IMAGE_KEY, dest)
            self._prune_outfit_images()
            logger.info(f"{LOG} 已保存私聊参考图（待模型判断是否为穿搭）: {dest}")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"{LOG} 保存穿搭图失败: {exc}")

    def _format_outfit(self, show_private: bool = False) -> str:
        lines = ["👗 当前穿搭"]
        lines.append(outfit.full_text(self._outfit) if show_private else outfit.public_text(self._outfit))
        if self._outfit.get("updated_at"):
            lines.append(f"更新时间：{str(self._outfit['updated_at'])[:16].replace('T', ' ')}")
        image = self._outfit.get("source_image")
        lines.append("参考图：有" if image and os.path.isfile(image) else "参考图：无")
        if not show_private:
            return "\n".join(lines)
        pending = self._outfit.get("pending")
        if isinstance(pending, dict) and pending.get("slots"):
            lines.append("")
            lines.append("（有一套图里的穿搭待确认：/穿搭 确认 或 /穿搭 取消）")
        return "\n".join(lines)

    def _format_outfit_history(self, show_private: bool = False) -> str:
        history = self._outfit.get("history") or []
        if not history:
            return "还没有换装记录。"
        lines = ["👗 最近换装"]
        for entry in history[-10:][::-1]:
            changes = entry.get("changes") or {}
            if not isinstance(changes, dict) or not changes:
                continue
            parts = []
            for slot, detail in changes.items():
                if not show_private and slot not in outfit.PUBLIC_SLOTS:
                    continue
                if isinstance(detail, dict):
                    parts.append(f"{slot} {detail.get('from', '')}→{detail.get('to', '')}")
            if not parts:
                continue
            stamp = str(entry.get("at") or "")[:16].replace("T", " ")
            reason = str(entry.get("reason") or "") if show_private else ""
            lines.append(f"· {stamp} {'、'.join(parts)}" + (f"（{reason}）" if reason else ""))
        return "\n".join(lines) if len(lines) > 1 else "还没有可查看的换装记录。"

    async def _apply_outfit(self, changes: dict[str, str], reason: str, source: str = "chat", image: str = "") -> str:
        changed = outfit.apply(self._outfit, changes, reason=reason, source=source, image=image)
        self._save_outfit()
        if not changed:
            return "这套和现在穿的一样，没变化。"
        await self._sync_outfit_memory()
        return outfit.changed_summary(changed)

    @filter.llm_tool(name="outfit_snapshot")
    async def tool_outfit_snapshot(self, event: AstrMessageEvent) -> str:
        """查看当前穿搭快照（9 格），仅主人私聊。"""
        if not self._can_read_private(event):
            return "这个只能由主人私聊我时看。"
        return outfit.full_text(self._outfit)

    @filter.llm_tool(name="outfit_propose")
    async def tool_outfit_propose(self, event: AstrMessageEvent, changes: dict, reason: str = "") -> str:
        """主人私聊发来穿搭参考图（准备换上、用于自拍或只发图）时，先暂存 9 格快照（不直接换），等主人确认；有自拍/生图工具时同步走原流程，不替代它。

        Args:
            changes (object): 9 个槽位到内容的映射，例如 {"内衣":"白色文胸","外套":"无","上衣":"白色衬衫","内裤":"无","丝袜":"无","装饰":"无","下装":"黑色短裙","袜子":"无","鞋子":"白色细高跟"}；没穿或看不清的写「无」。
            reason (string): 说明，例如「主人发来一张穿搭图」。
        """
        if not self._can_read_private(event):
            return "这个只能由主人私聊我时做。"
        mapped, unknown = outfit.normalize_changes(changes)
        if not mapped:
            return "没有识别到任何槽位，请按 9 格填写（看不清的写「无」）。"
        for slot in outfit.SLOTS:
            mapped.setdefault(slot, outfit.EMPTY)
        image = self._event_outfit_image(event)
        self._outfit["pending"] = {
            "slots": mapped,
            "reason": str(reason or "").strip() or "主人发来穿搭图",
            "image": image,
            "created_at": outfit.now_local().isoformat(timespec="seconds"),
        }
        self._save_outfit()
        summary = "、".join(f"{slot} {mapped[slot]}" for slot in outfit.SLOTS)
        return (
            f"已记下这套（还没换，待确认）：{summary}。"
            "如果当前有自拍/生图工具：完整保留原来的自拍确认流程（是否要穿、还原人 face 还是还原衣服 outfit），"
            "台账沿用这次确认，不要重复问；主人确认后先调用 outfit_confirm，再按原流程生成自拍，拒绝就调用 outfit_discard。"
            "如果没有自拍/生图工具：只问一句「要换上这套吗？」，同意后调用 outfit_confirm，拒绝就调用 outfit_discard。"
        )

    @filter.llm_tool(name="outfit_confirm")
    async def tool_outfit_confirm(self, event: AstrMessageEvent) -> str:
        """主人确认后，把待确认的穿搭应用到快照。"""
        if not self._can_read_private(event):
            return "这个只能由主人私聊我时做。"
        pending = self._outfit.get("pending")
        if not isinstance(pending, dict) or not pending.get("slots"):
            return "现在没有待确认的穿搭。"
        image = str(pending.get("image") or "")
        reason = str(pending.get("reason") or "主人确认换上")
        changes = dict(pending.get("slots") or {})
        changed = outfit.apply(
            self._outfit, changes, reason=reason,
            source="image" if image else "chat", image=image,
        )
        self._outfit["pending"] = None
        self._save_outfit()
        if changed:
            await self._sync_outfit_memory()
        if not changed:
            return "这套和现在穿的一样，没变化。"
        return (
            f"换好了：{outfit.changed_summary(changed)}。"
            "用一句话告诉主人换成了这几件即可，不用念全部 9 格。"
            "如果这是图片换装/自拍流程且当前有自拍/生图工具：继续按原流程生成自拍；"
            "主人已经选了还原人(face)或还原衣服(outfit)就直接调用生图工具，还没选就先问这一项，别重复问要不要穿。"
        )

    @filter.llm_tool(name="outfit_discard")
    async def tool_outfit_discard(self, event: AstrMessageEvent) -> str:
        """主人拒绝换上这套时，丢弃待确认的穿搭。"""
        if not self._can_read_private(event):
            return "这个只能由主人私聊我时做。"
        self._outfit["pending"] = None
        self._save_outfit()
        return "好，这套不换，保持现在的穿搭。"

    @filter.llm_tool(name="outfit_change")
    async def tool_outfit_change(self, event: AstrMessageEvent, slot: str, value: str, reason: str = "") -> str:
        """聊天里明确换掉某一格（例如把鞋子换成黑色高跟鞋）。

        Args:
            slot (string): 槽位名：内衣/外套/上衣/内裤/丝袜/装饰/下装/袜子/鞋子。
            value (string): 新内容；脱掉就传「无」。
            reason (string): 聊天依据，例如「主人说把鞋子换成黑色高跟鞋」。
        """
        if not self._can_read_private(event):
            return "这个只能由主人私聊我时做。"
        canonical = outfit.resolve_slot(slot)
        if not canonical:
            return f"不认识这个槽位「{slot}」。可用：{'/'.join(outfit.SLOTS)}"
        summary = await self._apply_outfit({canonical: value}, reason or "对话换装")
        return f"{summary}。用一句话告诉主人换了这件。"

    @filter.llm_tool(name="outfit_change_many")
    async def tool_outfit_change_many(self, event: AstrMessageEvent, changes: dict, reason: str = "") -> str:
        """聊天里明确换了多件（例如「我换上睡衣了」）时一次改多格。

        Args:
            changes (object): 槽位到内容的映射，例如 {"上衣":"睡衣上衣","下装":"睡裤","鞋子":"无"}。
            reason (string): 聊天依据。
        """
        if not self._can_read_private(event):
            return "这个只能由主人私聊我时做。"
        mapped, unknown = outfit.normalize_changes(changes)
        if not mapped:
            return f"没有识别到任何槽位。可用：{'/'.join(outfit.SLOTS)}"
        summary = await self._apply_outfit(mapped, reason or "对话换装")
        return f"{summary}。用一句话告诉主人换了哪几件。"

    # ---------------- LLM 工具 ----------------

    @filter.llm_tool(name="fact_ledger_get")
    async def tool_get(self, event: AstrMessageEvent, key: str = "", detail: bool = False) -> str:
        """查询成长台账里的指标当前值、目标与最近变化。

        Args:
            key (string): 指标键名，例如 weight_jin。留空表示列出全部指标。
            detail (bool): 为 true 时附带最近几条变化记录（含原因与证据）。
        """
        await self._advance_due()
        metrics = self._data.get("metrics") or {}
        key = str(key or "").strip()
        if key:
            metric = metrics.get(key)
            if not metric:
                return f"没有名为 {key} 的指标。可用：{', '.join(metrics) or '（空）'}"
            if str(metric.get("sensitivity") or "public").lower() == "private" and not self._can_read_private(event):
                return "这项属于私密信息，只有主人本人问起才能说。"
            lines = [ledger.describe(metric), f"规则：{ledger.RULE_LABELS.get(metric['rule'], metric['rule'])}"]
            if detail:
                for entry in (metric.get("history") or [])[-5:]:
                    lines.append(
                        f"  · {entry.get('at', '')[:16]} {entry.get('from')} → {entry.get('to')}"
                        f"｜{entry.get('reason', '')}"
                        + (f"｜证据：{entry.get('evidence')}" if entry.get("evidence") else "")
                    )
            return "\n".join(lines)
        if not metrics:
            return "台账是空的。"
        visible = [
            (k, item) for k, item in metrics.items()
            if not (str(item.get("sensitivity") or "public").lower() == "private" and not self._can_read_private(event))
        ]
        if not visible:
            return "台账里没有可说的项。"
        return "\n".join(f"- {item.get('label')}（{k}）：{ledger.describe(item)}" for k, item in visible)

    @filter.llm_tool(name="fact_ledger_advance")
    async def tool_advance(self, event: AstrMessageEvent, key: str, reason: str = "") -> str:
        """推进一个「靠事件计数」的指标，例如连续打卡、累计次数、阶段进度。

        体重这类由定时任务自动推进的指标不在此列，调用会被拒绝。

        Args:
            key (string): 指标键名。
            reason (string): 这次推进的原因，例如「今天写了日记」。
        """
        if not self._can_read_private(event):
            return "这个只能由主人私聊我时做。"
        metrics = self._data.get("metrics") or {}
        metric = metrics.get(str(key or "").strip())
        if not metric:
            return f"没有名为 {key} 的指标。"
        if metric.get("rule") in ("decrease", "increase"):
            return f"{metric.get('label')} 由定时任务推进，不能用这个工具改。"
        async with self._lock:
            entry = ledger.advance(
                metric,
                reason=reason or "事件推进",
                evidence=f"{ledger.now_local():%Y-%m-%d %H:%M} 对话中触发",
                max_history=self._history_max,
            )
            if entry:
                self._save()
        if entry:
            await self._sync_changed()
        if not entry:
            return f"{metric.get('label')} 本轮没有变化。"
        return f"{metric.get('label')} 已更新：{entry['from']} → {entry['to']}（{entry.get('reason')}）"

    @filter.llm_tool(name="fact_ledger_confirm")
    async def tool_confirm(self, event: AstrMessageEvent, key: str, note: str = "") -> str:
        """确认执行一次到点的台账推进（例如「我去称了」）。只有确认后才真正改数值。

        Args:
            key (string): 指标键名，例如 weight_jin。
            note (string): 这次确认的说明，例如「上秤了，报数」。
        """
        if not self._can_read_private(event):
            return "这个只能由主人私聊我时做。"
        metric = (self._data.get("metrics") or {}).get(str(key or "").strip())
        if not metric:
            return f"没有名为 {key} 的指标。"
        now = ledger.now_local()
        already = not ledger.is_due(metric, now)
        async with self._lock:
            entry = ledger.advance(
                metric,
                now,
                reason=note or "模型确认后执行",
                evidence=f"{now:%Y-%m-%d %H:%M} 对话中确认执行",
                max_history=self._history_max,
            )
            if entry:
                self._save()
        if entry:
            await self._sync_changed()
            return (
                f"已确认并更新：{metric.get('label')} {entry['from']} → {entry['to']}"
                f"（{entry.get('reason')}）。现在请按 {ledger.fmt(metric)} 来回复。"
            )
        if already:
            return f"{metric.get('label')} 今天已经执行过，当前 {ledger.fmt(metric)}。"
        return f"{metric.get('label')} 本轮没有变化，当前 {ledger.fmt(metric)}。"

    @filter.llm_tool(name="fact_ledger_set_target")
    async def tool_set_target(
        self,
        event: AstrMessageEvent,
        key: str,
        target: float = 0,
        deadline: str = "",
        reason: str = "",
    ) -> str:
        """调整某个指标的目标值（可带截止日期）。例如把体重目标改成 104 斤、12 月 31 日前。

        Args:
            key (string): 指标键名，例如 weight_jin。
            target (number): 新目标数值。
            deadline (string): 截止日期，格式 YYYY-MM-DD；留空表示不设/保留原值。
            reason (string): 调整原因，例如「哥哥说先减到 104」。
        """
        if not self._can_read_private(event):
            return "这个只能由主人私聊我时做。"
        metric = (self._data.get("metrics") or {}).get(str(key or "").strip())
        if not metric:
            return f"没有名为 {key} 的指标。"
        try:
            target_value = float(target)
        except (TypeError, ValueError):
            return "目标必须是数字。"
        if target_value <= 0:
            return "目标必须是正数。"
        if deadline:
            import re as _re
            if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(deadline).strip()):
                return "截止日期格式应为 YYYY-MM-DD。"
        error = ledger.target_error(metric, target_value)
        if error:
            return error
        async with self._lock:
            ledger.set_target(metric, target_value, deadline=str(deadline).strip(), reason=reason or "模型设定目标")
            self._save()
        await self._sync_changed()
        text = f"目标已设定：{metric.get('label')} → {ledger.fmt(metric, target_value)}"
        if metric.get("deadline"):
            text += f"（截止 {metric['deadline']}）"
        return text

    @filter.llm_tool(name="fact_ledger_practice")
    async def tool_practice(self, event: AstrMessageEvent, key: str, sessions: int = 1, note: str = "") -> str:
        """记录一次技能练习，增加熟练度（按次数，受每日上限约束）。

        只要这一轮对话里她真的练了就要调用：她自己描述做完了，或主人确认她做了。
        只提到、计划、假设、回忆都不算；她说「我练了」但没细说也算一次。

        Args:
            key (string): 技能指标键名，例如 skill_highheels。
            sessions (number): 练习次数，默认 1。
            note (string): 练习说明，例如「穿高跟鞋走了半小时」。
        """
        if not self._can_read_private(event):
            return "这个只能由主人私聊我时做。"
        text, _entry = await self._record_practice(event, str(key or "").strip(), sessions, note)
        return text

    @filter.llm_tool(name="fact_task_propose")
    async def tool_propose(self, event: AstrMessageEvent, key: str, label: str, frequency: str = "", reason: str = "") -> str:
        """向主人提一个新的技能任务（需要主人同意后才生效）。

        Args:
            key (string): 英文键名，例如 skill_highheels。
            label (string): 技能名称，例如 穿高跟鞋走路。
            frequency (string): 频率参考，自由文本，例如「每周两三次」；留空表示不设。
            reason (string): 为什么想加这个任务。
        """
        if not self._can_read_private(event):
            return "这个只能由主人私聊我时做。"
        import re as _re
        key = str(key or "").strip()
        label = str(label or "").strip()
        if not _re.fullmatch(r"[a-z0-9_]{2,40}", key):
            return "key 只能用 2~40 位小写字母、数字、下划线。"
        if not label:
            return "技能名称不能为空。"
        if key in (self._data.get("metrics") or {}):
            return f"台账里已经有 {key} 了。"
        pending = self._pending_proposals()
        if len(pending) >= 3:
            return "待批准的提案已经有 3 个了，先处理一下再加。"
        today = ledger.now_local().date().isoformat()
        created_today = sum(1 for item in self._load_proposals().get("items") or []
                            if str(item.get("created_at") or "")[:10] == today)
        if created_today >= 2:
            return "今天已经提了 2 个新任务了，明天再说吧。"
        proposal = {
            "id": "p_" + uuid.uuid4().hex[:8],
            "type": "skill",
            "status": "pending",
            "created_at": ledger.now_local().isoformat(timespec="seconds"),
            "expires_at": (ledger.now_local() + ledger.timedelta(days=7)).isoformat(timespec="seconds"),
            "payload": {"key": key, "label": label, "frequency": str(frequency or "").strip(), "reason": str(reason or "")},
        }
        data = self._load_proposals()
        data["items"].append(proposal)
        self._save_proposals(data)
        freq = str(frequency or "").strip()
        lines = [
            "提案已经写好了，等你点头（状态：待批准）",
            f"· 技能：{label}",
            "· 目标：熟练度 100（掌握）",
            f"· 累计方式：按练习次数，每日上限 {self._skill_cap():g} 点",
        ]
        if freq:
            lines.append(f"· 频率参考：{freq}（只是参考，不打卡）")
        if reason:
            lines.append(f"· 理由：{reason}")
        lines.append("同意的话回我「同意」就行。")
        return "\n".join(lines)

    def _skill_cap(self) -> float:
        try:
            value = float(self._cfg("skill_daily_cap", 8) or 8)
        except (TypeError, ValueError):
            value = 8.0
        return max(1.0, min(100.0, value))

    def _apply_skill_daily_cap(self) -> None:
        """把配置页的「技能每日上限」应用到所有技能指标。"""
        cap = self._skill_cap()
        changed = False
        for metric in (self._data.get("metrics") or {}).values():
            if str(metric.get("rule")) != "skill":
                continue
            if float(metric.get("daily_cap") or 0) != cap:
                metric["daily_cap"] = cap
                changed = True
        if changed:
            self._save()

    def _proposal_quota_error(self) -> str:
        pending = self._pending_proposals()
        if len(pending) >= 3:
            return "待批准的提案已经有 3 个了，先处理一下再加。"
        today = ledger.now_local().date().isoformat()
        created_today = sum(
            1 for item in self._load_proposals().get("items") or []
            if str(item.get("created_at") or "")[:10] == today
        )
        if created_today >= 2:
            return "今天已经提了 2 个提案了，明天再说吧。"
        return ""

    def _new_proposal(self, ptype: str, payload: dict[str, Any]) -> dict[str, Any]:
        proposal = {
            "id": "p_" + uuid.uuid4().hex[:8],
            "type": ptype,
            "status": "pending",
            "created_at": ledger.now_local().isoformat(timespec="seconds"),
            "expires_at": (ledger.now_local() + ledger.timedelta(days=7)).isoformat(timespec="seconds"),
            "payload": payload,
        }
        data = self._load_proposals()
        data["items"].append(proposal)
        self._save_proposals(data)
        return proposal

    @filter.llm_tool(name="fact_ledger_set_frequency")
    async def tool_set_frequency(self, event: AstrMessageEvent, key: str, frequency: str, reason: str = "") -> str:
        """主人**明确要求**改练习频率时，直接改，不需要再走提案。

        只有主人私聊直接说「改成每周五次」这类指令时才用这个；
        如果是她自己想改，必须用 fact_task_propose_frequency 提提案。

        Args:
            key (string): 技能指标键名，例如 skill_highheels。
            frequency (string): 新频率，自由文本，例如「每周五次」。
            reason (string): 原因，例如「主人让我练勤一点」。
        """
        if not self._can_read_private(event):
            return "这个只能由主人私聊我时做。"
        metric = (self._data.get("metrics") or {}).get(str(key or "").strip())
        if not metric:
            return f"没有名为 {key} 的技能。"
        if str(metric.get("rule")) != "skill":
            return f"{metric.get('label')} 不是技能指标。"
        frequency = str(frequency or "").strip()
        if not frequency:
            return "新的频率不能为空。"
        async with self._lock:
            record = ledger.set_frequency(metric, frequency, reason=reason or "主人直接指定")
            if record:
                self._save()
        if not record:
            return f"「{metric.get('label')}」的频率本来就是「{frequency}」。"
        return f"已改：{metric.get('label')} 的练习频率 {record['from'] or '（未设）'} → {record['to']}。"

    @filter.llm_tool(name="fact_task_propose_frequency")
    async def tool_propose_frequency(self, event: AstrMessageEvent, key: str, frequency: str, reason: str = "") -> str:
        """提议修改某个技能的练习频率（需要主人同意后才生效）。

        Args:
            key (string): 技能指标键名，例如 skill_highheels。
            frequency (string): 新的频率参考，自由文本，例如「每周三次」。
            reason (string): 为什么想改。
        """
        if not self._can_read_private(event):
            return "这个只能由主人私聊我时做。"
        metric = (self._data.get("metrics") or {}).get(str(key or "").strip())
        if not metric:
            return f"没有名为 {key} 的技能。"
        if str(metric.get("rule")) != "skill":
            return f"{metric.get('label')} 不是技能指标。"
        frequency = str(frequency or "").strip()
        if not frequency:
            return "新的频率不能为空。"
        error = self._proposal_quota_error()
        if error:
            return error
        proposal = self._new_proposal("skill_frequency", {
            "key": str(key).strip(),
            "frequency": frequency,
            "reason": str(reason or ""),
        })
        current = str(metric.get("frequency_hint") or "未设")
        lines = [
            "想调一下练习频率，等你点头（状态：待批准）",
            f"· 技能：{metric.get('label')}",
            f"· 频率：{current} → {frequency}",
        ]
        if reason:
            lines.append(f"· 理由：{reason}")
        lines.append("同意的话回我「同意」就行。")
        return "\n".join(lines)

    @filter.llm_tool(name="fact_task_approve")
    async def tool_approve(self, event: AstrMessageEvent, proposal_id: str = "") -> str:
        """主人同意后，把待批准的提案转成正式技能指标。

        Args:
            proposal_id (string): 提案 ID；留空表示批准最近的那一条。
        """
        if not self._can_read_private(event):
            return "这个只能由主人私聊我时做。"
        return await self._approve_proposal(proposal_id)

    @filter.llm_tool(name="fact_task_list")
    async def tool_task_list(self, event: AstrMessageEvent) -> str:
        """列出待批准的技能提案。"""
        if not self._can_read_private(event):
            return "这个只能由主人私聊我时做。"
        pending = self._pending_proposals()
        if not pending:
            return "现在没有待批准的提案。"
        return "\n".join(
            f"- {item['id']}：{item['payload'].get('label')}（{item['payload'].get('key')}）"
            + (f"，频率 {item['payload'].get('frequency')}" if item['payload'].get("frequency") else "")
            for item in pending
        )

    async def _approve_proposal(self, proposal_id: str = "") -> str:
        pending = self._pending_proposals()
        if not pending:
            return "没有待批准的提案。"
        target = None
        if proposal_id:
            target = next((item for item in pending if item.get("id") == proposal_id), None)
            if target is None:
                return f"找不到待批准的提案 {proposal_id}。"
        else:
            target = sorted(pending, key=lambda item: str(item.get("created_at") or ""))[-1]
        payload = target.get("payload") or {}
        ptype = str(target.get("type") or "skill")
        key = str(payload.get("key") or "").strip()
        if ptype == "skill_frequency":
            metric = (self._data.get("metrics") or {}).get(key)
            if not metric:
                return f"找不到技能 {key}。"
            frequency = str(payload.get("frequency") or "").strip()
            async with self._lock:
                record = ledger.set_frequency(
                    metric, frequency, reason=str(payload.get("reason") or "提案调整")
                )
                if record:
                    self._save()
            data = self._load_proposals()
            for item in data.get("items") or []:
                if item.get("id") == target.get("id"):
                    item["status"] = "approved"
            self._save_proposals(data)
            if not record:
                return f"「{metric.get('label')}」的频率本来就是「{frequency}」。"
            return f"已批准：「{metric.get('label')}」的练习频率改成「{frequency}」。"
        label = str(payload.get("label") or "").strip()
        if not key or not label:
            return "这条提案内容不完整，已忽略。"
        if key in (self._data.get("metrics") or {}):
            return f"台账里已经有 {key} 了。"
        metric = ledger.new_metric(
            key, label, unit="", value=0, target=100, rule="skill",
            cadence="", decimals=0, priority=70,
            frequency_hint=str(payload.get("frequency") or ""),
        )
        metric["last_practice_on"] = ""
        metric["daily_cap"] = self._skill_cap()
        async with self._lock:
            self._data.setdefault("metrics", {})[key] = metric
            self._save()
        data = self._load_proposals()
        for item in data.get("items") or []:
            if item.get("id") == target.get("id"):
                item["status"] = "approved"
        self._save_proposals(data)
        await self._write_skill_memory(key, metric, "approved")
        return f"已批准：把「{label}」加进台账，当前熟练度 0/100（生疏）。以后我练了会自动记上。"

    # ---------------- 指令 ----------------

    @staticmethod
    def _command_args(event: AstrMessageEvent, names: tuple[str, ...]) -> tuple[str, list[str]]:
        """只在解析副本中移除 QQ Tools 追加的本条消息编号，保留原事件供引用回复。"""
        raw = str(getattr(event, "message_str", "") or "").strip()
        message_id = getattr(getattr(event, "message_obj", None), "message_id", None)
        if message_id is not None:
            raw = raw.removesuffix(f" [MSG_ID:{message_id}]")
        for name in names:
            if raw.startswith(("/" + name, name)):
                raw = raw.removeprefix("/").removeprefix(name)
                break
        parts = raw.split()
        return (parts[0], parts[1:]) if parts else ("", [])

    @filter.command("技能进度", alias={"技能"})
    async def cmd_skill_progress(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        """查看在练的技能、熟练度、节奏和每日上限。"""
        self._maybe_reload_config()
        yield event.plain_result(self._format_skill_progress())

    @filter.command("穿搭", alias={"衣服"})
    async def cmd_outfit(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        """查看/修改穿搭快照。"""
        self._maybe_reload_config()
        if not bool(self._cfg("enabled", True)):
            yield event.plain_result("成长台账已停用。")
            return
        sub, args = self._command_args(event, ("穿搭", "衣服"))
        if not sub:
            yield event.plain_result(self._format_outfit(self._can_read_private(event)))
            return
        if sub in ("历史", "记录"):
            yield event.plain_result(self._format_outfit_history(self._can_read_private(event)))
            return
        if not self._is_admin(event):
            yield event.plain_result("只有管理员能改穿搭。查看用 /穿搭。")
            return
        if sub == "改" and len(args) >= 2:
            slot = outfit.resolve_slot(args[0])
            if not slot:
                yield event.plain_result(f"不认识这个槽位「{args[0]}」。可用：{'/'.join(outfit.SLOTS)}")
                return
            result = await self._apply_outfit({slot: " ".join(args[1:])}, "管理员指令修改", source="command")
            yield event.plain_result(f"已改：{result}。")
            return
        if sub == "脱" and args:
            slot = outfit.resolve_slot(args[0])
            if not slot:
                yield event.plain_result(f"不认识这个槽位「{args[0]}」。可用：{'/'.join(outfit.SLOTS)}")
                return
            result = await self._apply_outfit({slot: outfit.EMPTY}, f"管理员指令：脱掉{slot}", source="command")
            yield event.plain_result(f"已改：{result}。")
            return
        if sub in ("确认", "换上"):
            yield event.plain_result(await self.tool_outfit_confirm(event))
            return
        if sub in ("取消", "算了"):
            yield event.plain_result(await self.tool_outfit_discard(event))
            return
        yield event.plain_result(
            "用法：\n"
            "/穿搭                       查看当前穿搭\n"
            "/穿搭 改 <槽位> <内容>       例：/穿搭 改 鞋子 白色细高跟\n"
            "/穿搭 脱 <槽位>              例：/穿搭 脱 袜子\n"
            "/穿搭 确认 / 取消            处理待确认的图片穿搭\n"
            "/穿搭 历史"
        )

    @filter.command("台账", alias={"成长台账"})
    async def cmd_ledger(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        """查看/维护成长台账。"""
        self._maybe_reload_config()
        sub, args = self._command_args(event, ("成长台账", "台账"))

        if not bool(self._cfg("enabled", True)):
            yield event.plain_result("成长台账已停用。")
            return

        if not sub:
            yield event.plain_result(self._format_list(self._can_read_private(event)))
            return

        if sub in ("详情", "看"):
            yield event.plain_result(self._format_detail(args[0] if args else "", self._can_read_private(event)))
            return

        if not self._is_admin(event):
            yield event.plain_result("只有管理员能改台账。查看用 /台账。")
            return

        if sub in ("新建技能", "加技能") and args:
            yield event.plain_result(await self._create_skill(args[0], args[1] if len(args) > 1 else ""))
            return
        if sub == "练习" and args:
            sessions = 1
            if len(args) > 1:
                try:
                    sessions = max(1, int(args[1]))
                except ValueError:
                    sessions = 1
            yield event.plain_result(await self._apply_practice(args[0], sessions, " ".join(args[2:])))
            return
        if sub == "提案":
            yield event.plain_result(self._format_proposals())
            return
        if sub == "批准":
            yield event.plain_result(await self._approve_proposal(args[0] if args else ""))
            return
        if sub == "驳回" and args:
            yield event.plain_result(self._reject_proposal(args[0]))
            return
        if sub == "频率" and len(args) >= 2:
            yield event.plain_result(await self._apply_frequency(args[0], " ".join(args[1:])))
            return
        if sub == "目标" and len(args) >= 2:
            yield event.plain_result(await self._apply_target(args[0], args[1], args[2] if len(args) > 2 else ""))
            return
        if sub == "改" and len(args) >= 2:
            yield event.plain_result(await self._apply_set(args[0], args[1], " ".join(args[2:])))
        elif sub == "推进" and args:
            yield event.plain_result(await self._apply_advance(args[0], " ".join(args[1:])))
        elif sub == "删" and args:
            yield event.plain_result(await self._apply_delete(args[0]))
        elif sub == "加" and len(args) >= 6:
            yield event.plain_result(await self._apply_add(args))
        else:
            yield event.plain_result(
                "用法：\n"
                "/台账                     查看全部\n"
                "/台账 详情 <key>          看变化与证据\n"
                "/台账 目标 <key> <数值> [YYYY-MM-DD]\n"
                "/台账 新建技能 <名称> [频率参考]\n"
                "/台账 练习 <key> [次数] [说明]\n"
                "/台账 频率 <key> <自由文本>\n"
                "/台账 提案 / 批准 [id] / 驳回 <id>\n"
                "/台账 改 <key> <数值> [原因]\n"
                "/台账 推进 <key> [原因]\n"
                "/台账 加 <key> <名称> <单位> <初值> <目标> <规则> <步长> [daily@15:00]\n"
                "/台账 删 <key>"
            )

    async def _create_skill(self, label: str, frequency: str = "") -> str:
        """用户友好入口：只给名字（可选频率），自动生成 key。"""
        label = str(label or "").strip()
        if not label:
            return "技能名称不能为空，例如：/台账 新建技能 穿高跟鞋走路"
        key = "skill_" + hashlib.md5(label.encode("utf-8")).hexdigest()[:6]
        metrics = self._data.setdefault("metrics", {})
        if key in metrics:
            return f"已经有这个技能了：{metrics[key].get('label')}（{key}）"
        metric = ledger.new_metric(
            key, label, unit="", value=0, target=100, rule="skill",
            cadence="", decimals=0, priority=70,
            frequency_hint=str(frequency or "").strip(),
        )
        metric["last_practice_on"] = ""
        metric["daily_cap"] = self._skill_cap()
        async with self._lock:
            metrics[key] = metric
            self._save()
        await self._write_skill_memory(key, metric, "approved")
        text = f"已创建技能「{label}」，当前 0/100（生疏），key 是 {key}。"
        if metric.get("frequency_hint"):
            text += f"频率参考：{metric['frequency_hint']}。"
        return text + "跟我说练了就会自动记。"

    async def _apply_frequency(self, key: str, frequency: str) -> str:
        metric = (self._data.get("metrics") or {}).get(key)
        if not metric:
            return f"没有名为 {key} 的技能。"
        if str(metric.get("rule")) != "skill":
            return f"{metric.get('label')} 不是技能指标。"
        frequency = str(frequency or "").strip()
        if not frequency:
            return "频率不能为空。"
        async with self._lock:
            record = ledger.set_frequency(metric, frequency, reason="管理员指令修改")
            if record:
                self._save()
        if not record:
            return f"「{metric.get('label')}」的频率本来就是「{frequency}」。"
        return f"已改：{metric.get('label')} 的练习频率 {record['from'] or '（未设）'} → {record['to']}。"

    async def _apply_practice(self, key: str, sessions: int, note: str) -> str:
        metric = (self._data.get("metrics") or {}).get(key)
        if not metric:
            return f"没有名为 {key} 的技能。"
        if str(metric.get("rule")) != "skill":
            return f"{metric.get('label')} 不是技能指标。"
        old_value = float(metric.get("value") or 0.0)
        old_level, _lo, _hi = ledger.skill_level(metric, old_value)
        async with self._lock:
            entry = ledger.practice(
                metric, sessions=sessions,
                reason=note or f"练习 {sessions} 次",
                evidence=f"{ledger.now_local():%Y-%m-%d %H:%M} 指令 /台账 练习",
                max_history=self._history_max,
            )
            if entry:
                self._save()
        if not entry:
            return f"{metric.get('label')} 本轮没有增加（今天练够了，或已掌握）。当前 {ledger.fmt(metric)}。"
        if old_value < 46.0 <= float(metric.get("value") or 0.0):
            await self._write_skill_memory(key, metric, "proficient")
        if old_value < 100.0 <= float(metric.get("value") or 0.0):
            await self._write_skill_memory(key, metric, "mastered")
        level, _lo, _hi = ledger.skill_level(metric)
        return (
            f"{metric.get('label')}：{float(entry['from']):g} → {float(entry['to']):g}"
            f"（+{float(entry['delta']):g}），等级 {level}。"
        )

    def _format_proposals(self) -> str:
        pending = self._pending_proposals()
        if not pending:
            return "没有待批准的提案。"
        lines = [f"📋 待批准 {len(pending)} 个"]
        for idx, item in enumerate(pending, 1):
            payload = item.get("payload") or {}
            if str(item.get("type")) == "skill_frequency":
                key = str(payload.get("key") or "")
                label = ((self._data.get("metrics") or {}).get(key) or {}).get("label") or key
                lines.append("")
                lines.append(f"{idx}. {label} · 调整练习频率")
                lines.append("   状态：待批准")
                lines.append(f"   变更：{payload.get('frequency')}")
            else:
                lines.append("")
                lines.append(f"{idx}. {payload.get('label')}（新技能）")
                lines.append("   状态：待批准")
                lines.append("   目标：熟练度 100（掌握）")
                lines.append(f"   累计：按次数，每日上限 {self._skill_cap():g} 点")
                if payload.get("frequency"):
                    lines.append(f"   频率参考：{payload['frequency']}（不打卡）")
            if payload.get("reason"):
                lines.append(f"   理由：{payload['reason']}")
            lines.append(f"   编号：{item['id']}（批准/驳回时才用）")
        lines.append("")
        lines.append("/台账 批准 [编号]      /台账 驳回 <编号>")
        return "\n".join(lines)

    def _reject_proposal(self, proposal_id: str) -> str:
        data = self._load_proposals()
        found = None
        for item in data.get("items") or []:
            if item.get("id") == proposal_id and item.get("status") == "pending":
                item["status"] = "rejected"
                found = item
                break
        if not found:
            return f"找不到待批准的提案 {proposal_id}。"
        self._save_proposals(data)
        return f"已驳回提案 {proposal_id}。"

    def _format_cadence(self, text: str) -> str:
        sched = ledger.parse_schedule(text)
        if not sched:
            return ""
        clock = f"{sched['hour']:02d}:{sched['minute']:02d}"
        if sched["kind"] == "weekly":
            names = "一二三四五六日"
            if sched.get("dow"):
                return f"每周{names[sched['dow'] - 1]} {clock}"
            return f"每周 {clock}"
        return f"每天 {clock}"

    def _format_skill_progress(self) -> str:
        metrics = {
            key: item
            for key, item in (self._data.get("metrics") or {}).items()
            if str(item.get("rule") or "") == "skill"
        }
        if not metrics:
            return "现在还没有在练的技能。想练的话，可以让我提一个：说「我想练 XX」"
        now = ledger.now_local()
        lines = ["🎯 技能进度"]
        for key, item in metrics.items():
            value = float(item.get("value") or 0)
            level, _lo, hi = ledger.skill_level(item)
            filled = int(round(value / 100 * 10))
            bar = "█" * filled + "░" * (10 - filled)
            lines.append("")
            lines.append(f"· {item.get('label')}（{key}）")
            lines.append(f"  熟练度 {ledger.fmt(item)}/100  {bar}  {level}")
            nxt = ledger.skill_next(item, value)
            if nxt:
                lines.append(f"  距「{nxt[0]}」还差 {max(0.0, nxt[1] - value):g} 点")
            else:
                lines.append("  已完全掌握")
            lines.append(f"  已练 {item.get('practice_count') or 0} 次")
            last = str(item.get("last_practice_on") or "")
            if last:
                try:
                    days = (now.date() - ledger.datetime.fromisoformat(last).date()).days
                    lines.append(f"  上次练习：{last}（{days} 天前）" if days else "  上次练习：今天")
                except ValueError:
                    lines.append(f"  上次练习：{last}")
            else:
                lines.append("  上次练习：还没开始")
            hint = str(item.get("frequency_hint") or "").strip()
            if hint:
                lines.append(f"  频率参考：{hint}（不打卡）")
            cap = float(item.get("daily_cap") or 8)
            today_key = now.date().isoformat()
            gained = (
                float(item.get("today_gain") or 0)
                if str(item.get("today_gain_date") or "") == today_key
                else 0.0
            )
            lines.append(f"  每日上限：{cap:g} 点（今天已得 {gained:g}）")
        return "\n".join(lines)

    def _format_list(self, show_private: bool = False) -> str:
        metrics = self._data.get("metrics") or {}
        if not metrics:
            return "台账是空的。用 /台账 加 新增指标。"
        lines = ["📊 成长台账"]
        for key, item in metrics.items():
            if str(item.get("sensitivity") or "public").lower() == "private" and not show_private:
                continue
            lines.append(f"· {item.get('label')}（{key}）")
            lines.append(f"   {ledger.describe(item)}")
        return "\n".join(lines)

    def _format_detail(self, key: str, show_private: bool = False) -> str:
        metric = (self._data.get("metrics") or {}).get(key)
        if not metric:
            return f"没有名为 {key} 的指标。"
        if str(metric.get("sensitivity") or "public").lower() == "private" and not show_private:
            return f"没有名为 {key} 的指标。"
        lines = [
            f"📊 {metric.get('label')}（{key}）",
            ledger.describe(metric),
            f"规则：{ledger.RULE_LABELS.get(metric['rule'], metric['rule'])}"
            + (f"；步长 {metric.get('step')}" if metric.get("step") else "")
            + (f"；节奏 {metric.get('cadence')}" if metric.get("cadence") else ""),
            "最近变化：",
        ]
        history = (metric.get("history") or [])[-8:]
        if not history:
            lines.append("   （还没有记录）")
        for entry in reversed(history):
            lines.append(
                f"   {str(entry.get('at', ''))[:16]} {entry.get('from')} → {entry.get('to')}"
                f"（{entry.get('reason', '')}）"
                + (f" 证据：{entry.get('evidence')}" if entry.get("evidence") else "")
            )
        return "\n".join(lines)

    async def _apply_target(self, key: str, value_text: str, deadline: str) -> str:
        metric = (self._data.get("metrics") or {}).get(key)
        if not metric:
            return f"没有名为 {key} 的指标。"
        try:
            target = float(value_text)
        except ValueError:
            return f"「{value_text}」不是数字。"
        if deadline:
            import re as _re
            if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", deadline):
                return "截止日期格式应为 YYYY-MM-DD，例如 2026-12-31。"
        error = ledger.target_error(metric, target)
        if error:
            return error
        async with self._lock:
            record = ledger.set_target(metric, target, deadline=deadline, reason="管理员调整目标")
            self._save()
        await self._sync_changed()
        text = f"目标已更新：{metric.get('label')} → {ledger.fmt(metric, target)}"
        if metric.get("deadline"):
            text += f"（截止 {metric['deadline']}）"
        return text + f"，当前 {ledger.fmt(metric)}。"

    async def _apply_set(self, key: str, value_text: str, reason: str) -> str:
        metric = (self._data.get("metrics") or {}).get(key)
        if not metric:
            return f"没有名为 {key} 的指标。"
        try:
            value = float(value_text)
        except ValueError:
            if str(metric.get("rule")) != "fixed":
                return f"「{value_text}」不是数字。"
            async with self._lock:
                entry = ledger.set_text(
                    metric, value_text,
                    reason=reason or "管理员手动设值",
                    evidence=f"{ledger.now_local():%Y-%m-%d %H:%M} 指令 /台账 改",
                    max_history=self._history_max,
                )
                if entry:
                    self._save()
            if entry:
                await self._sync_changed()
            if not entry:
                return f"{metric.get('label')} 数值没变。"
            return f"{metric.get('label')}：{entry['from']} → {entry['to']}（{entry.get('reason')}）"
        async with self._lock:
            entry = ledger.set_value(
                metric,
                value,
                reason=reason or "管理员手动设值",
                evidence=f"{ledger.now_local():%Y-%m-%d %H:%M} 指令 /台账 改",
                max_history=self._history_max,
            )
            if entry:
                self._save()
        if entry:
            await self._sync_changed()
        if not entry:
            return f"{metric.get('label')} 数值没变。"
        return f"{metric.get('label')}：{entry['from']} → {entry['to']}（{entry.get('reason')}）"

    async def _apply_advance(self, key: str, reason: str) -> str:
        metric = (self._data.get("metrics") or {}).get(key)
        if not metric:
            return f"没有名为 {key} 的指标。"
        async with self._lock:
            entry = ledger.advance(
                metric,
                reason=reason or "管理员手动推进",
                evidence=f"{ledger.now_local():%Y-%m-%d %H:%M} 指令 /台账 推进",
                max_history=self._history_max,
            )
            if entry:
                self._save()
        if entry:
            await self._sync_changed()
        if not entry:
            return f"{metric.get('label')} 本轮没有变化（可能已达标）。"
        return f"{metric.get('label')}：{entry['from']} → {entry['to']}"

    async def _apply_delete(self, key: str) -> str:
        metrics = self._data.get("metrics") or {}
        if key not in metrics:
            return f"没有名为 {key} 的指标。"
        label = metrics[key].get("label")
        metrics.pop(key, None)
        self._save()
        return f"已删除指标「{label}」。"

    async def _apply_add(self, args: list[str]) -> str:
        key, label, unit = args[0], args[1], args[2]
        try:
            value = float(args[3])
            target = float(args[4]) if args[4] not in ("-", "无", "none") else None
        except ValueError:
            return "初值/目标必须是数字（没有目标写 -）。"
        rule = args[5].strip().lower()
        if rule not in ledger.RULES:
            return f"规则只能是：{', '.join(ledger.RULES)}"
        try:
            step = float(args[6]) if len(args) > 6 else 0.0
        except ValueError:
            step = 0.0
        cadence = args[7] if len(args) > 7 else ""
        if key in (self._data.get("metrics") or {}):
            return f"指标 {key} 已存在。"
        self._data.setdefault("metrics", {})[key] = ledger.new_metric(
            key, label, unit=unit, value=value, target=target,
            rule=rule, step=step,
            cadence="" if rule == "skill" else cadence,
            frequency_hint=cadence if rule == "skill" else "",
        )
        self._save()
        return f"已新增指标「{label}」（{key}），当前 {ledger.fmt(self._data['metrics'][key])}。"
