"""关键词规则引擎：命中关键词 → 发文案 + 一张来源图片。

这是从 ``qqbot_pigverse`` 里拆出来的通用能力：触发逻辑不再属于某个玩法插件，
而是「规则表 + 素材来源」的组合。

规则文件：``data/qqbot_meme/keywords.json``::

    {"rules": [
      {"id": "pig_pig", "keywords": ["小猪小猪"], "match": "contains",
       "source": "pigverse", "texts": ["哼哼～", ...],
       "cooldown": 30, "switch": "pig_pig", "enabled": true}
    ]}

- ``source`` 是 :mod:`providers` 里注册的图片来源（如 ``pigverse`` / ``local``），
  留空表示只发文字；
- ``switch`` 是 qqbot_group 的功能开关 key，留空表示常开；
- ``match`` 支持 ``exact``（整句相等）与 ``contains``（包含即触发）。

「小猪小猪」现在只是规则表里的一条数据，猪猪插件只提供素材，不再注册任何触发器。
"""

from __future__ import annotations

import json
import random
import time
from typing import Any

from nonebot import on_message
from nonebot.adapters.onebot.v11 import GroupMessageEvent, MessageSegment
from nonebot.log import logger

from . import providers
from .feature_gate import is_enabled
from .meme_library import DATA_DIR

RULES_FILE = DATA_DIR / "keywords.json"

# 首次启动时的默认规则（小猪小猪：猪叫 + 猪猪表情）
DEFAULT_RULES: list[dict[str, Any]] = [
    {
        "id": "pig_pig",
        "keywords": ["小猪小猪"],
        "match": "contains",
        "source": "pigverse",
        "texts": [
            "哼哼～",
            "哼唧哼唧～",
            "噗噜噗噜～",
            "吭哧吭哧…",
            "咕噜咕噜噜～",
            "哼！（猪鼻子喷气）",
            "嗅嗅～",
            "嗷哼！",
            "哼嗤哼嗤",
            "噜噜噜～",
        ],
        "cooldown": 30,
        "switch": "pig_pig",
        "enabled": True,
    },
]

_cd: dict[tuple[str, str], float] = {}


def _load() -> list[dict[str, Any]]:
    if not RULES_FILE.is_file():
        _save(DEFAULT_RULES)
        return [dict(r) for r in DEFAULT_RULES]
    try:
        raw = json.loads(RULES_FILE.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[qqbot_meme] 读取关键词规则失败：{e}")
        return []
    rules = raw.get("rules") if isinstance(raw, dict) else raw
    if not isinstance(rules, list):
        return []
    return [r for r in rules if isinstance(r, dict) and r.get("keywords")]


def _save(rules: list[dict[str, Any]]) -> None:
    RULES_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = RULES_FILE.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({"rules": rules}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    tmp.replace(RULES_FILE)


def match_rule(text: str, group_id: int | None = None) -> dict[str, Any] | None:
    """按规则表匹配一条消息；同一条消息命中多条时取第一条。"""
    text = (text or "").strip()
    if not text:
        return None
    for rule in _load():
        if not rule.get("enabled", True):
            continue
        switch = str(rule.get("switch") or "")
        if switch and not is_enabled(group_id, switch):
            continue
        mode = rule.get("match", "exact")
        for kw in rule.get("keywords") or []:
            kw = str(kw)
            if not kw:
                continue
            if (mode == "contains" and kw in text) or (mode == "exact" and text == kw):
                return rule
    return None


def _cooled(rule_id: str, user_id: str, cooldown: float) -> bool:
    """用户是否还在冷却中；返回 True 表示应跳过。"""
    if cooldown <= 0:
        return False
    key = (rule_id, str(user_id))
    now = time.time()
    if now - _cd.get(key, 0.0) < cooldown:
        return True
    _cd[key] = now
    return False


async def _keywords_rule(event: GroupMessageEvent) -> bool:
    return match_rule(event.get_plaintext(), event.group_id) is not None


# priority 7、block=False：与原来 pigverse 的「小猪小猪」行为一致，不影响其他响应器
keyword_reply = on_message(rule=_keywords_rule, priority=7, block=False)


@keyword_reply.handle()
async def handle_keyword(event: GroupMessageEvent) -> None:
    rule = match_rule(event.get_plaintext(), event.group_id)
    if rule is None:
        return
    if _cooled(str(rule.get("id") or "rule"), event.get_user_id(), float(rule.get("cooldown") or 0)):
        return

    texts = [str(t) for t in rule.get("texts") or [] if str(t).strip()]
    text = random.choice(texts) if texts else ""

    image: bytes | None = None
    source = str(rule.get("source") or "")
    if source:
        item = await providers.pick_image_from(
            source, providers.ProviderContext(group_id=event.group_id)
        )
        if item is not None and item.kind == "image":
            image = item.value  # type: ignore[assignment]

    if not text and image is None:
        return
    msg = MessageSegment.text(text) if text else None
    if image is not None:
        block = MessageSegment.image(image)
        await keyword_reply.finish((msg + block) if msg is not None else block)
    await keyword_reply.finish(msg)
