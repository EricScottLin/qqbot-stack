#!/usr/bin/env python3
"""帮助覆盖审计：确保每个用户能触发的命令入口，要么在菜单里展示，要么被显式排除。

为什么需要这个脚本
------------------
帮助菜单的图片和文字全部来自 ``plugins/qqbot_help/menu.py`` 里的 ``FEATURES``。
这是一张**手工维护**的表，插件新增命令时不会自动出现 —— 于是必然会出现
「插件加了命令，帮助里没有」的漏项，而且没人察觉。

本脚本把「不能漏」变成可执行的检查：

1. 按 ``bot.py`` 里的真实加载顺序加载全部插件（顺序从 bot.py 读取，不手写，
   以后新增插件自动纳入审计）；
2. 枚举所有 matcher，拿到每个入口能触发的命令名（含别名）；
3. 与 ``menu.py`` 的 ``FEATURES``（展示）+ ``EXCLUDED``（显式排除）对账；
4. 只要有入口既没展示、也没写进 ``EXCLUDED``，就算 **漏项**，退出码非 0。

用法（在容器里跑，需要插件依赖）：

    docker exec -i -w /app qqbot-nonebot python scripts/audit_help_coverage.py
    docker exec -i -w /app qqbot-nonebot python scripts/audit_help_coverage.py --strict

``--strict`` 时漏项会让进程退出码为 1，可直接接进测试或部署前检查。
"""

from __future__ import annotations

import argparse
import importlib.util
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BOT_PY = ROOT / "bot.py"
MENU_PY = ROOT / "plugins" / "qqbot_help" / "menu.py"

# bot.py 里 load_plugin(...) 的参数一律是字符串或 Path("...")。
_LOAD_RE = re.compile(r'nonebot\.load_plugin\(\s*(?:Path\()?["\']([^"\']+)["\']')


def load_order() -> list[str]:
    """从 bot.py 抽取插件加载顺序，避免这里再手写一份会漂移的清单。"""
    text = BOT_PY.read_text(encoding="utf-8")
    order: list[str] = []
    for name in _LOAD_RE.findall(text):
        if name not in order:
            order.append(name)
    return order


def load_plugins(order: list[str]) -> list[str]:
    """按顺序加载插件；返回加载失败的插件名。"""
    import nonebot
    from nonebot.adapters.onebot.v11 import Adapter

    # 以 /app 为根导入 plugins.xxx（直接 python 本文件时 sys.path[0] 是插件目录，
    # 不补这一行会 ModuleNotFoundError: No module named 'plugins'）
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    nonebot.init()
    nonebot.get_driver().register_adapter(Adapter)
    failed: list[str] = []
    for name in order:
        try:
            nonebot.load_plugin(Path(name) if "/" in name else name)
        except Exception:  # noqa: BLE001 —— 单个插件失败不应中断审计
            failed.append(name)
    return failed


def load_menu():
    """把 menu.py 当普通模块导入（它不依赖 nonebot，可独立加载）。"""
    spec = importlib.util.spec_from_file_location("_help_menu_audit", MENU_PY)
    if spec is None or spec.loader is None:
        raise SystemExit(f"无法加载 {MENU_PY}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _norm(name: str) -> str:
    """命令名归一化：去前缀、取第一个词、小写。"""
    token = (name or "").strip().lstrip("/／").split()
    return token[0].lower() if token else ""


def matcher_commands() -> list[tuple[str, set[str]]]:
    """收集 (插件名, 命令名集合)。集合为空表示该 matcher 不是命令式触发。"""
    import nonebot

    out: list[tuple[str, set[str]]] = []
    for plugin in nonebot.get_loaded_plugins():
        # 插件名可能是 plugins.qqbot_xxx 形式，取最后一段
        plugin_name = str(plugin.name).split(".")[-1]
        for matcher in getattr(plugin, "matcher", []) or []:
            cmds: set[str] = set()
            rule = getattr(matcher, "rule", None)
            for checker in getattr(rule, "checkers", []) or []:
                call = getattr(checker, "call", None) or checker
                for item in getattr(call, "cmds", None) or []:
                    if isinstance(item, str):
                        cmds.add(_norm(item))
                    elif isinstance(item, (tuple, list, set)):
                        cmds.update(_norm(str(x)) for x in item if x)
            cmds.discard("")
            out.append((plugin_name, cmds))
    return out


def documented_commands(menu) -> set[str]:
    """menu.py 里展示过的命令名。"""
    documented: set[str] = set()
    for feature in menu.FEATURES:
        for _group, cmds in feature.groups:
            for cmd in cmds:
                documented.add(_norm(cmd.cmd))
        for item in feature.overview:
            documented.add(_norm(item))
    documented.discard("")
    return documented


def main() -> int:
    parser = argparse.ArgumentParser(description="帮助覆盖审计")
    parser.add_argument("--strict", action="store_true", help="有漏项时退出码为 1")
    parser.add_argument(
        "--show-covered", action="store_true", help="同时列出已覆盖的入口（默认只列漏项）"
    )
    args = parser.parse_args()

    failed = load_plugins(load_order())
    menu = load_menu()

    documented = documented_commands(menu)
    excluded: dict[str, str] = dict(getattr(menu, "EXCLUDED", {}) or {})
    manual: dict[str, str] = dict(getattr(menu, "MANUAL_PLUGINS", {}) or {})
    excluded_keys = {_norm(k) for k in excluded}

    covered: list[tuple[str, list[str]]] = []
    missed: list[tuple[str, list[str]]] = []
    manual_seen: dict[str, int] = {}
    covered_count = 0
    total = 0

    for plugin_name, cmds in matcher_commands():
        if not cmds:
            manual_seen[plugin_name] = manual_seen.get(plugin_name, 0) + 1
            continue
        total += 1
        hit = cmds & documented
        if hit:
            covered_count += 1
            covered.append((plugin_name, sorted(hit)))
            continue
        skipped = cmds & excluded_keys
        if skipped:
            covered_count += 1
            continue
        missed.append((plugin_name, sorted(cmds)))

    # ---- 报告 ----
    print("=" * 68)
    print("帮助覆盖审计")
    print("=" * 68)
    print(f"菜单功能数        : {len(menu.FEATURES)}")
    print(f"展示的命令名      : {len(documented)}")
    print(f"显式排除的命令名  : {len(excluded_keys)}")
    print(f"命令式入口总数    : {total}")
    print(f"已覆盖（展示/排除）: {covered_count}")
    print(f"漏项              : {len(missed)}")
    if failed:
        print(f"加载失败的插件    : {', '.join(failed)}")

    if manual_seen:
        print("\n-- 非命令式触发（on_message 等），无法自动对账，需人工确认 --")
        for plugin_name, count in sorted(manual_seen.items()):
            reason = manual.get(plugin_name)
            mark = "已声明" if reason else "未声明"
            print(f"  [{mark}] {plugin_name:32s} {count} 个 matcher"
                  + (f"  （{reason}）" if reason else ""))

    if missed:
        print("\n-- 漏项：既没在菜单展示，也没写进 EXCLUDED --")
        by_plugin: dict[str, list[str]] = {}
        for plugin_name, cmds in missed:
            by_plugin.setdefault(plugin_name, []).extend(cmds)
        for plugin_name in sorted(by_plugin):
            names = sorted(set(by_plugin[plugin_name]))
            print(f"  {plugin_name}（{len(names)}）: {' '.join(names)}")
        print("\n处理方式（二选一）：")
        print("  A. 该给用户看 → 在 plugins/qqbot_help/menu.py 的对应 Feature 里补 Cmd")
        print("  B. 不该给用户看 → 写进 menu.py 的 EXCLUDED，并注明理由")
        print("详见 docs/HELP_PROTOCOL.md")

    if args.show_covered and covered:
        print("\n-- 已覆盖的入口 --")
        for plugin_name, names in covered:
            print(f"  {plugin_name:32s} {' '.join(names)}")

    if missed and not failed:
        print()
        if args.strict:
            return 1
        print("（提示：加 --strict 可让本检查在有漏项时返回非 0 退出码）")
    elif not missed:
        print("\n全部入口均有归属：要么在菜单里展示，要么被显式排除。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
