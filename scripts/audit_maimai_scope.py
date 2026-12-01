#!/usr/bin/env python3
"""只读审计：舞萌直连（qqbot_maimai_dx）的开放范围与实际使用面。

检查内容
--------
1. 配置面：``MAIMAI_DX_GROUP_IDS`` 白名单、运行模式、实传开关、身份盐。
2. 暴露面：插件是否 ``type=library``（不进公共菜单）、帮助菜单是否有 gate、
   ``qqbot_group`` 的「科技」开关有没有在非白名单群里被打开。
3. 绑定面：``bindings.json`` / ``credentials.json`` 里的账号数量与游戏 userId。
4. 使用面：扫描 ``docker logs``，找出真正被舞萌插件处理过的事件的群/私聊，
   与白名单对比；任何非白名单群触发都是 FAIL。

只读：不写任何 data/ 文件，不改配置，不重启服务。

用法
----
    python3 scripts/audit_maimai_scope.py
    python3 scripts/audit_maimai_scope.py --days 30 --json
    python3 scripts/audit_maimai_scope.py --container qqbot-nonebot --quiet

退出码：0 通过；1 发现越界/配置漂移；2 运行环境不满足（docker/文件缺失）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
ENV_FILE = BASE / ".env.prod"
PLUGIN_DIR = BASE / "plugins" / "qqbot_maimai_dx"
HELP_MENU = BASE / "plugins" / "qqbot_help" / "menu.py"
HELP_CATALOG = BASE / "plugins" / "qqbot_help" / "catalog.py"
FEATURES_FILE = BASE / "data" / "qqbot_group" / "features.json"
BINDINGS_FILE = BASE / "data" / "qqbot_maimai_dx" / "bindings.json"
CREDENTIALS_FILE = BASE / "data" / "qqbot_maimai_dx" / "credentials.json"

CHAT_RE = re.compile(
    r"\[message\.(group|private)\.[^\]]+\].*?from ([0-9]+)(?:@\[群:([0-9]+)\])? "
)
HANDLED_RE = re.compile(
    r"Event will be handled by Matcher\(type='message', "
    r"module=plugins\.qqbot_maimai_dx, lineno=(\d+)"
)


def read_env() -> dict:
    values = {}
    if not ENV_FILE.exists():
        return values
    for line in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def parse_group_list(raw: str) -> list[int]:
    try:
        data = json.loads(raw or "[]")
    except ValueError:
        return []
    return [int(item) for item in data if str(item).lstrip("-").isdigit()]


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def container_logs(container: str, days: int):
    """逐行产出 docker logs；不把 128MB 日志一次读进内存。"""
    cmd = ["docker", "logs", "--since", f"{max(1, days) * 24}h", container]
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace"
        )
    except FileNotFoundError:
        raise SystemExit("找不到 docker 命令")
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            yield line
    finally:
        proc.stdout.close()
        proc.wait()


def scan_usage(container: str, days: int) -> dict:
    """按「收到消息 → 舞萌 matcher 接手」配对，统计触发范围。"""
    groups: dict[str, dict] = {}
    users: dict[str, dict] = {}
    last = None
    for line in container_logs(container, days):
        match = CHAT_RE.search(line)
        if match:
            last = {
                "kind": match.group(1),
                "uid": match.group(2),
                "gid": match.group(3),
            }
            continue
        handled = HANDLED_RE.search(line)
        if not handled or last is None:
            continue
        if last["kind"] == "group" and last["gid"]:
            item = groups.setdefault(last["gid"], {"count": 0, "users": set(), "lines": []})
            item["count"] += 1
            item["users"].add(last["uid"])
        else:
            item = users.setdefault(last["uid"], {"count": 0, "lines": []})
            item["count"] += 1
        last = None
    return {"groups": groups, "users": users}


def identity_for(qq: str, salt: str) -> str:
    raw = f"onebot11:{qq}"
    return "im:" + hashlib.sha256((salt + raw).encode("utf-8")).hexdigest()[:32]


def audit(container: str, days: int) -> dict:
    env = read_env()
    allowlist = parse_group_list(env.get("MAIMAI_DX_GROUP_IDS", ""))
    salt = env.get("MAIMAI_DX_IDENTITY_SALT", "")
    mode = env.get("MAIMAI_DX_MODE", "demo")
    allow_upload = env.get("MAIMAI_DX_ALLOW_UPLOAD", "false").lower() in ("1", "true", "yes")
    bindings = load_json(BINDINGS_FILE, {})
    credentials = load_json(CREDENTIALS_FILE, {})
    features = load_json(FEATURES_FILE, {})
    plugin_source = (PLUGIN_DIR / "__init__.py").read_text(encoding="utf-8", errors="replace")
    menu_source = HELP_MENU.read_text(encoding="utf-8", errors="replace") if HELP_MENU.exists() else ""
    catalog_source = (
        HELP_CATALOG.read_text(encoding="utf-8", errors="replace") if HELP_CATALOG.exists() else ""
    )
    usage = scan_usage(container, days)

    problems: list[str] = []
    warnings: list[str] = []

    if not allowlist:
        problems.append("MAIMAI_DX_GROUP_IDS 为空或无法解析：当前没有允许的群")
    if mode != "real":
        warnings.append(f"当前模式为 {mode}（非 real）")
    if allow_upload:
        warnings.append("MAIMAI_DX_ALLOW_UPLOAD=true：机器人会写查分器，请确认是预期")

    # 使用面：配置白名单之外出现群触发 = 越界
    outside = {gid: info for gid, info in usage["groups"].items() if int(gid) not in allowlist}
    for gid, info in sorted(outside.items()):
        problems.append(f"非白名单群 {gid} 触发过舞萌插件 {info['count']} 次")

    # 功能开关：白名单外的群开着「科技」只影响帮助可见性，不是越权，但要提示
    enabled_outside = [
        gid for gid, switches in features.items()
        if isinstance(switches, dict) and switches.get("keji") and int(gid) not in allowlist
    ]
    for gid in enabled_outside:
        warnings.append(f"非白名单群 {gid} 打开了「科技」开关（插件仍按白名单拒绝，建议关闭）")

    if 'type="library"' not in plugin_source:
        problems.append("qqbot_maimai_dx 未设置 type=library：可能出现在公共菜单里")
    if "def help_visible" not in plugin_source:
        problems.append("qqbot_maimai_dx 缺少 help_visible 门控，帮助菜单可能对所有人可见")
    if 'gate="maimai_dx"' not in menu_source:
        problems.append("qqbot_help 的「科技」功能没有 gate=maimai_dx，帮助菜单可能外泄")
    if "科技（qqbot_maimai_dx）" not in catalog_source:
        warnings.append("qqbot_help/catalog.py 里没有舞萌命令说明段，帮助可能不完整")

    bound_users = sorted({int(uid) for uid in bindings.values()})
    if not bindings:
        warnings.append("没有绑定账号（bindings.json 为空）")
    if set(credentials) - set(bindings):
        problems.append("credentials.json 里的身份在 bindings.json 中没有记录（状态不一致）")

    # 白名单群成员核对：私聊触发者里，未绑定的人只可能是发图被静默忽略的陌生人
    unbound_private = [uid for uid in usage["users"] if identity_for(uid, salt) not in bindings]

    return {
        "allowlist": allowlist,
        "mode": mode,
        "allow_upload": allow_upload,
        "organization": {
            "plugin_type_library": 'type="library"' in plugin_source,
            "help_visible_gate": "def help_visible" in plugin_source,
            "help_menu_gate": 'gate="maimai_dx"' in menu_source,
        },
        "bindings": {str(k): v for k, v in bindings.items()},
        "bound_user_ids": bound_users,
        "credentials_count": len(credentials),
        "features": features,
        "usage_days": days,
        "group_usage": {str(k): {"count": v["count"], "users": sorted(v["users"])}
                        for k, v in usage["groups"].items()},
        "private_usage": {str(k): {"count": v["count"]} for k, v in usage["users"].items()},
        "unbound_private_users": unbound_private,
        "problems": problems,
        "warnings": warnings,
    }


def render(result: dict, container: str) -> str:
    lines = [
        "舞萌直连 使用范围审计",
        "=" * 40,
        f"容器：{container}    扫描窗口：最近 {result['usage_days']} 天",
        "",
        "【配置】",
        f"  开通群白名单：{result['allowlist']}",
        f"  模式：{result['mode']}    实传开关：{'开' if result['allow_upload'] else '关'}",
        "",
        "【暴露面】",
        f"  插件 type=library：{'是' if result['organization']['plugin_type_library'] else '否'}",
        f"  插件 help_visible 门控：{'有' if result['organization']['help_visible_gate'] else '无'}",
        f"  帮助菜单 gate=maimai_dx：{'有' if result['organization']['help_menu_gate'] else '无'}",
        "",
        "【绑定】",
        f"  绑定身份数：{len(result['bindings'])}",
        f"  绑定游戏账号：{result['bound_user_ids']}",
        f"  凭证文件条数：{result['credentials_count']}",
        "",
        "【实际使用（按日志）】",
    ]
    groups = result["group_usage"]
    if groups:
        for gid, info in sorted(groups.items()):
            mark = "允许" if int(gid) in result["allowlist"] else "越界"
            lines.append(f"  群 {gid}：{info['count']} 次（{mark}），用户 {info['users']}")
    else:
        lines.append("  群聊：无")
    if result["private_usage"]:
        lines.append(
            "  私聊："
            + "，".join(f"{uid} {info['count']} 次" for uid, info in sorted(result["private_usage"].items()))
        )
    else:
        lines.append("  私聊：无")
    if result["unbound_private_users"]:
        lines.append(f"  未绑定身份的私聊触发者：{result['unbound_private_users']}（发图被静默忽略的可能）")
    lines += ["", "【结论】"]
    if result["problems"]:
        lines += [f"  ❌ {item}" for item in result["problems"]]
    else:
        lines.append("  ✅ 未发现越界使用：所有群触发都在白名单内")
    if result["warnings"]:
        lines += [f"  ⚠ {item}" for item in result["warnings"]]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="审计舞萌直连的开放范围与实际使用面（只读）")
    parser.add_argument("--container", default="qqbot-nonebot", help="NoneBot 容器名")
    parser.add_argument("--days", type=int, default=90, help="扫描最近多少天的日志（默认 90）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--quiet", action="store_true", help="只看问题（无问题时不输出报告）")
    args = parser.parse_args(argv)

    try:
        result = audit(args.container, args.days)
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    elif not (args.quiet and not result["problems"]):
        print(render(result, args.container))
    return 1 if result["problems"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
