#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共享配置：config.json 读取 + 免打扰（muted）群策略。

fetch_qq_export.py 与 fetch_wechat.py 都从这里取策略，保证两端行为一致。

免打扰的判定依据是**用户确认过的名单**（config.json 的 muted_chats），
不是从微信/QQ 本地库里读标志位——详见 references/chat-sources.md「免打扰为什么靠名单」。
"""
from __future__ import annotations

import json
import os

SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(SKILL_ROOT, "config.json")

DEFAULT_CONFIG = {
    "sct_sendkey": "",
    "pushplus_token": "",
    "push_channel": "session",
    "include_muted": True,
    "muted_chats": [],
    "schedule": "11:00,16:30",
    # QQ 官方导出目录（QQ 9.9.30+ 侧边栏→更多→聊天记录管理→导出→文本文件）
    "qq_export_dir": "",
    # QQ NT 数据库直读：nt_qq 目录，留空则从「我的文档/Tencent Files/<QQ号>/nt_qq」自动找
    "qq_db_root": "",
    # qq-dump 取密钥生成的 keys.json，留空则在常见位置自动找
    "qq_key_cache": "",
    # 本人 QQ 昵称，用于把「我发的消息」「@我」识别出来（内置还认「我/本人/自己」）
    "qq_self_names": [],
    # wechat-cli 可执行文件路径，留空则走 PATH
    "wechat_cli": "",
}


def load_config(path: str = "") -> dict:
    """读 config.json，缺字段用默认值补齐；文件不存在也返回默认值（不报错）。"""
    cfg = dict(DEFAULT_CONFIG)
    target = path or CONFIG_PATH
    try:
        with open(target, encoding="utf-8") as fh:
            loaded = json.load(fh)
    except FileNotFoundError:
        return cfg
    except (json.JSONDecodeError, OSError):
        return cfg
    if isinstance(loaded, dict):
        for key, value in loaded.items():
            if value is not None:
                cfg[key] = value
    return cfg


def resolve_include_muted(cli_include: bool, cli_exclude: bool, cfg: dict) -> bool:
    """命令行开关优先于配置；都没给则取 include_muted（缺省 True=统计全部）。"""
    if cli_include and cli_exclude:
        raise SystemExit("--include-muted 与 --exclude-muted 不能同时使用")
    if cli_include:
        return True
    if cli_exclude:
        return False
    return bool(cfg.get("include_muted", True))


def is_muted(chat_name: str, chat_id: str, cfg: dict) -> bool:
    """名单命中即视为免打扰。支持全名、ID 精确匹配与长度≥3 的子串匹配。"""
    entries = [str(x).strip() for x in (cfg.get("muted_chats") or []) if str(x).strip()]
    if not entries:
        return False
    name = (chat_name or "").strip()
    ident = (chat_id or "").strip()
    for entry in entries:
        if entry in (name, ident):
            return True
        if len(entry) >= 3 and (entry in name or (ident and entry in ident)):
            return True
    return False


def add_mute_args(parser) -> None:
    """给采集脚本挂上统一的免打扰参数。"""
    group = parser.add_argument_group("免打扰群策略")
    group.add_argument("--include-muted", action="store_true",
                       help="统计消息免打扰的会话（覆盖 config.json 的 include_muted）")
    group.add_argument("--exclude-muted", action="store_true",
                       help="跳过 muted_chats 名单里的会话（覆盖 config.json）")
    group.add_argument("--config", default="", help="config.json 路径，默认 skill 根目录")
    group.add_argument("--list-muted", action="store_true",
                       help="只打印当前免打扰策略与名单，不采集")


def print_mute_policy(cfg: dict, include_muted: bool) -> None:
    entries = [str(x) for x in (cfg.get("muted_chats") or []) if str(x).strip()]
    print(f"include_muted = {str(include_muted).lower()}  "
          f"（{'统计免打扰会话' if include_muted else '跳过免打扰会话'}）")
    if include_muted:
        print("说明：当前统计全部会话，muted_chats 名单不生效。")
    elif not entries:
        print("警告：include_muted=false 但 muted_chats 为空——等于不跳过任何会话。")
    else:
        print(f"muted_chats（{len(entries)} 个）：")
        for item in entries:
            print(f"  - {item}")
