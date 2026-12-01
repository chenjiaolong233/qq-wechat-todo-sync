#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 wechat-cli（wechat-cli-plus）读取本地微信消息，输出统一 JSON。

用法:
  python fetch_wechat.py --since 2026-11-29T21:00:00+08:00 --out wx.json
  python fetch_wechat.py --hours 24 --limit 40 --raw-debug

前置:
  pip install git+https://github.com/maomao3334/wechat-cli-plus.git
  wechat-cli init      # 需管理员权限，保持微信运行

也兼容 syskuku/wechat-todo 随包的 wxcli（~/.wechat-cli/wxcli.cmd）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

import common_config as cc

CST = timezone(timedelta(hours=8))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

NOISE_SUFFIX = ("公众号", "服务号", "订阅号", "订阅通知", "微信团队", "微信支付", "折叠的群聊")
SKIP_USERNAMES = {"brandsessionholder", "brandservicesessionholder", "weixin",
                  "notifymessage", "floatbottle", "medianote", "newsapp",
                  "fmessage", "qqmail", "weibo", "filehelper"}
LINE_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\]\s*(.*?):\s?(.*)$", re.S)


def parse_text_line(line: str) -> tuple[float, str, str] | None:
    """解析 wechat-cli history 的文本行：[2026-12-01 19:39] 张三: 内容"""
    matched = LINE_RE.match((line or "").strip())
    if not matched:
        return None
    return to_ts(matched.group(1)), matched.group(2).strip(), matched.group(3).strip()


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def find_cli(configured: str = "") -> str | None:
    """找 wechat-cli 可执行文件。

    顺序：配置里的绝对路径 → PATH → 脚本目录 → ~/.wechat-cli/。
    之前漏了「配置里的绝对路径」这一环，导致 config.json 填了 wechat_cli
    但 PATH 里没有时仍然报「未找到」——这是最容易踩的一次性配置坑。
    """
    if configured:
        path = os.path.expanduser(configured)
        if os.path.isfile(path):
            return path
        log(f"[WARN] config.json 的 wechat_cli 不存在：{path}，改为自动探测")

    for name in ("wechat-cli", "wxcli"):
        path = shutil.which(name)
        if path:
            return path

    home = os.path.expanduser("~")
    candidates = [
        # Windows 上 pip 默认把入口脚本装到这，但常常不在 PATH 里
        os.path.join(home, "AppData", "Roaming", "Python",
                     f"Python{sys.version_info.major}{sys.version_info.minor}",
                     "Scripts", "wechat-cli.exe"),
        os.path.join(home, ".local", "bin", "wechat-cli"),
        os.path.join(home, ".wechat-cli", "wxcli.cmd"),
        os.path.join(home, ".wechat-cli", "wxcli"),
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def run(cli: str, args: list[str], timeout: int = 90) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            [cli, *args],
            capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"命令超时: {' '.join(args)}"
    except OSError as exc:
        return 127, "", f"无法执行 {cli}: {exc}"
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def extract_json(text: str) -> Any:
    """从输出里取 JSON：整体解析失败时，截取首个 { 或 [ 到末尾再试。"""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        return None
    start = min(starts)
    for end in (text.rfind("}"), text.rfind("]")):
        if end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                continue
    return None


def pick_list(obj: Any) -> list[dict]:
    if isinstance(obj, list):
        return [x for x in obj if isinstance(x, dict)]
    if isinstance(obj, dict):
        for key in ("sessions", "chats", "data", "list", "items", "result", "messages"):
            value = obj.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)]
            if isinstance(value, dict):
                nested = pick_list(value)
                if nested:
                    return nested
    return []


def first_of(obj: dict, keys: tuple[str, ...], default: str = "") -> Any:
    for key in keys:
        value = obj.get(key)
        if value not in (None, "", []):
            return value
    return default


def to_ts(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        ts = float(value)
        return ts / 1000.0 if ts > 1e11 else ts
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0.0
        try:
            return float(text)
        except ValueError:
            pass
        normalized = text.replace("Z", "+00:00").replace("/", "-")
        if len(normalized) >= 5 and normalized[-5] in "+-" and normalized[-3] != ":":
            normalized = f"{normalized[:-2]}:{normalized[-2:]}"
        for fmt in (None, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                if fmt is None:
                    dt = datetime.fromisoformat(normalized)
                else:
                    dt = datetime.strptime(normalized, fmt)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=CST)
                return dt.timestamp()
            except ValueError:
                continue
    return 0.0


def message_text(msg: dict) -> tuple[str, list[str]]:
    raw = first_of(msg, ("content", "text", "message", "msg", "body"), "")
    attachments: list[str] = []
    if isinstance(raw, dict):
        raw = first_of(raw, ("text", "content", "title"), "") or json.dumps(raw, ensure_ascii=False)
    text = str(raw).strip()
    lowered = text.lower()
    for marker, label in (("[图片]", "图片"), ("[文件]", "文件"), ("[语音]", "语音"),
                          ("[视频]", "视频"), ("[链接]", "链接")):
        if marker in text:
            attachments.append(f"[{label}]")
    if lowered.endswith((".jpg", ".png", ".pdf", ".docx", ".xlsx", ".zip")):
        attachments.append(f"[文件:{os.path.basename(text)}]")
    return text, attachments


def main() -> int:
    parser = argparse.ArgumentParser(description="读取本地微信消息（wechat-cli）")
    parser.add_argument("--since", help="断点时间，ISO 8601")
    parser.add_argument("--hours", type=float, default=48, help="未给 --since 时回溯小时数")
    parser.add_argument("--out", help="输出 JSON 路径；省略则打印到 stdout")
    parser.add_argument("--limit", type=int, default=50, help="最多扫描多少个会话")
    parser.add_argument("--per-chat", type=int, default=200, help="单会话最多消息条数")
    parser.add_argument("--cli", default="", help="wechat-cli 可执行路径，默认自动探测")
    parser.add_argument("--include", default="", help="逗号分隔的会话名关键词，只采集命中的会话")
    parser.add_argument("--raw-debug", action="store_true", help="打印 sessions 原始输出，便于核对字段")
    cc.add_mute_args(parser)
    args = parser.parse_args()

    cfg = cc.load_config(args.config or "")
    include_muted = cc.resolve_include_muted(args.include_muted, args.exclude_muted, cfg)
    if args.list_muted:
        cc.print_mute_policy(cfg, include_muted)
        return 0

    cli = args.cli or find_cli(str(cfg.get("wechat_cli") or ""))
    if not cli:
        log("[ERROR] 未找到 wechat-cli / wxcli。安装："
            "pip install git+https://github.com/maomao3334/wechat-cli-plus.git "
            "然后 wechat-cli init（管理员权限，保持微信运行）")
        return 2

    since = datetime.now(CST) - timedelta(hours=args.hours or 48)
    if args.since:
        text = args.since.strip().replace("Z", "+00:00")
        if len(text) >= 5 and text[-5] in "+-" and text[-3] != ":":
            text = f"{text[:-2]}:{text[-2:]}"
        try:
            since = datetime.fromisoformat(text)
        except ValueError:
            raise SystemExit(f"--since 格式不合法: {args.since}")
        if since.tzinfo is None:
            since = since.replace(tzinfo=CST)
    since = since.astimezone(CST)
    cutoff = since.timestamp()

    code, out, err = run(cli, ["sessions", "--limit", str(args.limit)])
    if code != 0:
        log(f"[ERROR] sessions 失败（退出码 {code}）：{(err or out).strip()[:500]}")
        log("若提示密钥错误：保持微信运行后重新执行 wechat-cli init（管理员权限）")
        return 2
    if args.raw_debug:
        log("---- sessions 原始输出 ----")
        log(out[:4000])
        log("--------------------------")

    sessions = pick_list(extract_json(out))
    if not sessions:
        log("[WARN] sessions 未解析出会话，可能是输出格式变化。加 --raw-debug 查看原始结构。")
        sessions = []

    keywords = [k.strip() for k in args.include.split(",") if k.strip()]
    candidates: list[tuple[str, str, float]] = []
    muted_skipped: list[str] = []
    for item in sessions:
        name = str(first_of(item, ("chat", "name", "chat_name", "nickname", "title", "display_name"), "")).strip()
        username = str(item.get("username") or "")
        if not name or name.endswith(NOISE_SUFFIX):
            continue
        if username in SKIP_USERNAMES or username.startswith("gh_"):
            continue
        if keywords and not any(k in name for k in keywords):
            continue
        if not include_muted and cc.is_muted(name, username, cfg):
            muted_skipped.append(name)
            continue
        last_ts = to_ts(first_of(item, ("last_time", "update_time", "timestamp", "time",
                                        "last_msg_time", "last_active_time"), 0))
        if last_ts and last_ts < cutoff:
            continue
        candidates.append((name, username, last_ts))

    candidates.sort(key=lambda x: x[2], reverse=True)
    log(f"候选会话 {len(candidates)} 个，断点 {since.isoformat()}，"
        f"免打扰策略 {'统计' if include_muted else '跳过'}")
    if muted_skipped:
        log(f"按免打扰名单跳过 {len(muted_skipped)} 个：{'、'.join(muted_skipped[:8])}")

    errors: list[str] = []
    chats: list[dict] = []
    for name, username, _ in candidates:
        code, out, err = run(cli, ["history", name, "--limit", str(args.per_chat)])
        if code != 0:
            errors.append(f"{name}: {(err or out).strip()[:200]}")
            continue
        payload = extract_json(out)
        if isinstance(payload, dict):
            messages_raw = payload.get("messages") or []
        elif isinstance(payload, list):
            messages_raw = payload
        else:
            messages_raw = []

        messages: list[dict] = []
        for raw_msg in messages_raw:
            attachments: list[str] = []
            if isinstance(raw_msg, str):
                parsed = parse_text_line(raw_msg)
                if not parsed:
                    continue
                ts, sender, text = parsed
            elif isinstance(raw_msg, dict):
                ts = to_ts(first_of(raw_msg, ("time", "create_time", "timestamp", "ts", "msg_time"), 0))
                text, attachments = message_text(raw_msg)
                sender = first_of(raw_msg, ("sender", "from", "nickname", "talker", "sender_name", "display_name"), "")
                if isinstance(sender, dict):
                    sender = first_of(sender, ("name", "nickname", "display_name"), "")
                sender = str(sender) or name
            else:
                continue
            if ts and ts < cutoff:
                continue
            if not text:
                continue
            messages.append({
                "time": datetime.fromtimestamp(ts, CST).isoformat() if ts else "",
                "ts": int(ts),
                "sender": sender,
                "sender_id": "",
                "text": text,
                "is_at_me": "@我" in text or "@所有人" in text,
                "attachments": attachments,
            })

        if not messages:
            continue
        messages.sort(key=lambda m: m["ts"])
        chats.append({
            "chat_id": username or name,
            "chat_name": name,
            "chat_type": "group" if (username.endswith("@chatroom") or "群" in name) else "private",
            "message_count": len(messages),
            "messages": messages,
        })

    chats.sort(key=lambda c: c["message_count"], reverse=True)
    result = {
        "source": "wechat",
        "fetched_at": datetime.now(CST).isoformat(),
        "since": since.isoformat(),
        "cli": os.path.basename(cli),
        "chats": chats,
        "stats": {
            "chat_total": len(chats),
            "message_total": sum(c["message_count"] for c in chats),
            "include_muted": include_muted,
            "muted_skipped": muted_skipped,
            "errors": errors,
        },
    }

    payload_text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(payload_text)
        log(f"已写入 {args.out}（{len(chats)} 会话 / {result['stats']['message_total']} 条）")
    else:
        print(payload_text)

    if errors:
        log(f"警告：{len(errors)} 个会话读取失败，详见 stats.errors")
    return 0 if chats or not errors else 3


if __name__ == "__main__":
    sys.exit(main())
