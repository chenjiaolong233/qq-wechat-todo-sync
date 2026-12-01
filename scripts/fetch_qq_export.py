#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""解析 QQ 官方导出的聊天记录 TXT，输出与 fetch_wechat.py 一致的 JSON。

为什么要走「官方导出」而不是协议端：
NapCat 已于 2026-11-10 停止维护、2026-11-12 清空仓库，发布物全部下架；
SnowLuma 收到律师函转私有；社区 fork SnowCatQQ 已归档。
本机 QQ 9.9.37-54395 也超出了 NapCat 4.18.28 的偏移表范围。
详见 references/chat-sources.md「QQ 采集为什么改走官方导出」。

导出路径（QQ 9.9.30+ 原生支持）：
    侧边栏 → 更多 → 聊天记录管理 → 导出 → 文本文件(.txt)

用法:
  python fetch_qq_export.py --since 2026-12-01T11:00:00+08:00 --out qq.json
  python fetch_qq_export.py --dir "D:/QQ导出" --hours 24
  python fetch_qq_export.py --list-chats --dir "D:/QQ导出"
  python fetch_qq_export.py --file one.txt --self-name 张三
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import common_config as cc

CST = timezone(timedelta(hours=8))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

# ---------------------------------------------------------------- 正则

# 分隔线：64 个等号（实际 32~80 都出现过），必须独占一行
RE_SEP = re.compile(r"^[=\-]{10,}\s*$")

# 会话元数据。半角/全角冒号都出现过，尾随空格要吃掉
RE_GROUP = re.compile(r"^消息分组\s*[:：]\s*(.*)$")
RE_TARGET = re.compile(r"^消息对象\s*[:：]\s*(.*)$")

# 时间戳行：2024-03-20 10:15:30 张三(10001)
# 兼容 2024/3/20、2024年3月20日、秒可省略
RE_MSG = re.compile(
    r"^(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?\s+"
    r"(\d{1,2}):(\d{2})(?::(\d{2}))?"
    r"(?:\s+(.*))?$"
)

# 会话名尾部的号码：(12345678) 或 （12345678）
RE_TAIL_ID = re.compile(r"^(.*?)\s*[（(](\d{5,12})[)）]\s*$")

# 本人消息里常见的前缀（QQ 导出有时把本人标成「我」）
DEFAULT_SELF_NAMES = ["我", "本人", "自己"]

# 附件占位符 → 归一到 attachments。
# 用正则是因为 QQ 会写出带参数的形式：[文件:规格书.pdf]、[图片:picture.jpg]
PLACEHOLDER_RE = re.compile(
    r"\[(图片|表情|动画表情|语音|视频|文件|位置|链接|红包|转账|名片|闪照|音乐|卡片)"
    r"(?:[:：][^\]]{0,80})?\]")

# 系统事件文案：撤回、入群、禁言、红包领取…对找待办无用，标 is_system 后压掉
# [系统消息] 后缀是 qq_db_export.py 给数据库直读模式加的标记（灰条提示统一带这个前缀）
SYSTEM_RE = re.compile(
    r"(\[系统消息\]|撤回了一条消息|加入了群聊|加入了本群|邀请.{0,20}加入|移出了群聊|"
    r"退出了群聊|修改了群名|拍了拍|戳了戳|抱了你|开启了全员禁言|解除了全员禁言|"
    r"领取了.{0,10}红包|上传了群文件|成为群管理员|"
    r"以上是历史消息|以下为新消息)")

# 无意义行（导出器自己写的说明），跳过
NOISE_PREFIXES = (
    "消息记录（此消息记录为文本格式",
    "消息记录(此消息记录为文本格式",
    "消息记录",
)

ENCODINGS = ("utf-8-sig", "utf-8", "gb18030", "gbk", "utf-16")


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


# ---------------------------------------------------------------- 编码


def open_text(path: str):
    """按顺序试编码，返回 (文件对象, 命中的编码)。中文导出常见 GBK。"""
    raw = open(path, "rb").read()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return open(path, encoding="utf-16", errors="replace"), "utf-16"
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            raw.decode(enc)
            return open(path, encoding=enc, errors="replace"), enc
        except UnicodeDecodeError:
            continue
    # 兜底：gb18030 几乎能解码任何字节序列，用 replace 保命
    return open(path, encoding="gb18030", errors="replace"), "gb18030(replace)"


# ---------------------------------------------------------------- 解析


def split_name(raw: str) -> tuple[str, str]:
    """'测试群(12345678)' → ('测试群', '12345678')。无尾部号码则第二项为空。"""
    name = (raw or "").strip()
    m = RE_TAIL_ID.match(name)
    if m:
        return m.group(1).strip(), m.group(2)
    return name, ""


def guess_chat_type(group_name: str, chat_name: str, default: str) -> str:
    """从「消息分组」名推断群聊/私聊，判不出就用 default。"""
    blob = f"{group_name} {chat_name}"
    if re.search(r"群", group_name):
        return "group"
    if re.search(r"好友|联系人|朋友", group_name):
        return "private"
    if default != "auto":
        return default
    return "unknown"


def parse_file(path: str, self_names: list[str], default_type: str,
               warnings: list[str]) -> tuple[dict, dict]:
    """解析单个导出文件。

    返回 ({chat_name: chat_dict}, meta)，chat_dict 里 messages 未按时间窗过滤。

    self_names 这里会补上 DEFAULT_SELF_NAMES——QQ 导出和数据库渲染都把本人写成
    「我(QQ号)」，拆分后 sender 就是「我」。让函数自己兜住，别指望调用方记得拼。
    """
    self_names = list(dict.fromkeys([str(n) for n in self_names if str(n).strip()]
                                    + DEFAULT_SELF_NAMES))
    chats: dict[str, dict] = {}
    meta = {"file": os.path.basename(path), "encoding": "", "lines": 0,
            "raw_messages": 0, "unparsed": 0}

    fh, enc = open_text(path)
    meta["encoding"] = enc

    group_name = ""
    cur_chat: dict | None = None
    cur_msg: dict | None = None
    seen: set[str] = set()

    def close_msg() -> None:
        """收尾当前消息：拼正文、判本人、判 @我。"""
        nonlocal cur_msg
        if cur_msg is None or cur_chat is None:
            cur_msg = None
            return
        body = "\n".join(cur_msg.pop("_body")).strip()
        text, attachments = cur_msg.pop("_text_parts", (None, []))

        # 正文里的占位符提取成附件，同时保留在原位（方便 AI 判断上下文）
        for m in PLACEHOLDER_RE.finditer(body):
            label = m.group(1)
            label = "表情" if label == "动画表情" else label
            if label not in attachments:
                attachments.append(label)

        if not body and not attachments:
            cur_msg = None
            return

        sender = cur_msg.get("sender") or ""
        is_self = sender in self_names
        cur_msg["text"] = body or (f"[{attachments[0]}]" if attachments else "")
        cur_msg["is_self"] = is_self
        cur_msg["is_at_me"] = (not is_self) and any(
            f"@{n}" in body for n in self_names if n and n not in DEFAULT_SELF_NAMES
        )
        cur_msg["attachments"] = attachments
        # 群系统事件（撤回/入群/禁言…）：留着会导致误判成"交代的事"，单独标记
        cur_msg["is_system"] = bool(SYSTEM_RE.search(body)) and len(body) < 120

        # 同一条消息在多次导出里重复出现 → 去重
        key = f"{cur_chat['chat_name']}|{cur_msg['ts']}|{sender}|{cur_msg['text'][:80]}"
        digest = hashlib.md5(key.encode("utf-8", "replace")).hexdigest()
        if digest in seen:
            cur_msg = None
            return
        seen.add(digest)

        cur_chat["messages"].append(cur_msg)
        meta["raw_messages"] += 1
        cur_msg = None

    for line in fh:
        meta["lines"] += 1
        raw = line.rstrip("\r\n")
        stripped = raw.strip()

        # 空行：正文内部的空行保留，但别把空行当消息
        if not stripped:
            if cur_msg is not None:
                cur_msg["_body"].append("")
            continue

        if RE_SEP.match(stripped):
            continue

        m = RE_GROUP.match(stripped)
        if m:
            close_msg()
            group_name = m.group(1).strip()
            continue

        m = RE_TARGET.match(stripped)
        if m:
            close_msg()
            name, ident = split_name(m.group(1))
            if not name:
                continue
            if name not in chats:
                chats[name] = {
                    "chat_id": f"q_{ident}" if ident else
                               "q_" + hashlib.md5(name.encode("utf-8")).hexdigest()[:10],
                    "chat_name": name,
                    "chat_type": guess_chat_type(group_name, name, default_type),
                    "group_tag": group_name,
                    "raw_id": ident,
                    "messages": [],
                }
            cur_chat = chats[name]
            continue

        if stripped.startswith(NOISE_PREFIXES):
            continue

        m = RE_MSG.match(stripped)
        if m and _valid_date(m):
            close_msg()
            if cur_chat is None:
                # 文件没写「消息对象」头，兜一个占位会话，别丢数据
                fallback = "未命名会话"
                if fallback not in chats:
                    chats[fallback] = {
                        "chat_id": "q_unheadered", "chat_name": fallback,
                        "chat_type": default_type if default_type != "auto" else "unknown",
                        "group_tag": "", "raw_id": "", "messages": [],
                    }
                cur_chat = chats[fallback]

            y, mo, d, hh, mi, ss = (int(m.group(i) or 0) for i in range(1, 7))
            sender, _ = split_name((m.group(7) or "").strip())
            stamp = datetime(y, mo, d, hh, mi, ss, tzinfo=CST)
            cur_msg = {
                "time": stamp.isoformat(),
                "ts": int(stamp.timestamp()),
                "sender": sender,
                "sender_id": "",
                "_body": [],
                "_text_parts": (None, []),
            }
            continue

        # 普通正文行
        if cur_msg is not None:
            cur_msg["_body"].append(stripped)
            meta["unparsed"] += 0
        else:
            # 会话头之前/消息头之前的杂行
            if not stripped.startswith(("消息", "导出", "===")):
                meta["unparsed"] += 1
                if meta["unparsed"] <= 5:
                    warnings.append(f"{meta['file']}: 无法归类的行 → {stripped[:60]}")

    close_msg()
    fh.close()
    return chats, meta


def _valid_date(m: re.Match) -> bool:
    """时间戳行必须能构成真实日期，防正文里恰好长得像时间的行。"""
    try:
        y, mo, d, hh, mi, ss = (int(m.group(i) or 0) for i in range(1, 7))
        datetime(y, mo, d, hh, mi, ss)
        return 2000 <= y <= 2100
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------- 文件收集


def collect_files(directory: str, single: str = "") -> list[str]:
    """返回待解析的 txt 列表，按 mtime 升序（旧的先处理，去重保留最早命中的那条）。"""
    if single:
        return [single] if os.path.isfile(single) else []
    if not directory or not os.path.isdir(directory):
        return []
    found = []
    for root, _dirs, files in os.walk(directory):
        for name in files:
            low = name.lower()
            if low.endswith(".txt") or low.endswith(".log"):
                found.append(os.path.join(root, name))
    found.sort(key=lambda p: os.path.getmtime(p))
    return found


def parse_since(value: str | None, hours: float | None) -> datetime:
    if value:
        text = value.strip().replace("Z", "+00:00")
        if len(text) >= 5 and text[-5] in "+-" and text[-3] != ":":
            text = f"{text[:-2]}:{text[-2:]}"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise SystemExit(f"--since 格式不合法: {value}") from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CST)
        return dt.astimezone(CST)
    return datetime.now(CST) - timedelta(hours=hours or 48)


# ---------------------------------------------------------------- 主流程


def main() -> int:
    parser = argparse.ArgumentParser(
        description="解析 QQ 官方导出的聊天记录 TXT（QQ 9.9.30+ 侧边栏→更多→聊天记录管理→导出）")
    parser.add_argument("--since", help="断点时间，ISO 8601，如 2026-12-01T11:00:00+08:00")
    parser.add_argument("--hours", type=float, default=48, help="未给 --since 时回溯小时数，默认 48")
    parser.add_argument("--out", help="输出 JSON 路径；省略则打印到 stdout")
    parser.add_argument("--dir", default="", help="导出文件所在目录（含子目录），默认读 config.json 的 qq_export_dir")
    parser.add_argument("--file", default="", help="只解析单个文件")
    parser.add_argument("--self-name", action="append", default=[],
                        help="本人的昵称，可多次给。用于标记 is_self / 判断 @我")
    parser.add_argument("--default-type", default="auto",
                        choices=["auto", "group", "private", "unknown"],
                        help="判不出群/私聊时的默认类型，默认 auto（推断不出则 unknown）")
    parser.add_argument("--max-chats", type=int, default=0, help="最多输出多少个会话，0 不限")
    parser.add_argument("--list-chats", action="store_true",
                        help="只列出导出文件里有哪些会话与时间范围，不输出 JSON")
    parser.add_argument("--strict-window", action="store_true",
                        help="导出数据整体早于 --since 时以退出码 4 明确报告「导出过期」")
    cc.add_mute_args(parser)
    args = parser.parse_args()

    cfg = cc.load_config(args.config or "")
    include_muted = cc.resolve_include_muted(args.include_muted, args.exclude_muted, cfg)
    if args.list_muted:
        cc.print_mute_policy(cfg, include_muted)
        return 0

    directory = args.dir or str(cfg.get("qq_export_dir") or "")
    files = collect_files(directory, args.file)
    if not files:
        hint = (f"目录不存在或没有 .txt：{directory}" if directory
                else "未指定 --dir，且 config.json 的 qq_export_dir 为空")
        log(f"[提示] 没有可解析的 QQ 导出文件。{hint}")
        log("导出方式：QQ 侧边栏 → 更多 → 聊天记录管理 → 导出 → 文本文件(.txt)")
        if args.out:
            empty = {
                "source": "qq_export", "fetched_at": datetime.now(CST).isoformat(),
                "since": parse_since(args.since, args.hours).isoformat(),
                "export_dir": directory, "chats": [],
                "stats": {"files": 0, "chat_total": 0, "message_total": 0,
                          "no_export": True, "hint": hint, "errors": [hint]},
            }
            os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
            with open(args.out, "w", encoding="utf-8") as fh:
                json.dump(empty, fh, ensure_ascii=False, indent=2)
            log(f"已写入空结果 {args.out}")
        return 3

    since = parse_since(args.since, args.hours)
    cutoff_ts = since.timestamp()
    self_names = list(dict.fromkeys(
        [n.strip() for n in (args.self_name or []) if n.strip()]
        + [str(n) for n in (cfg.get("qq_self_names") or []) if str(n).strip()]
        + DEFAULT_SELF_NAMES))

    warnings: list[str] = []
    merged: dict[str, dict] = {}
    metas: list[dict] = []

    for path in files:
        try:
            chats, meta = parse_file(path, self_names, args.default_type, warnings)
        except Exception as exc:  # 单个文件坏掉不拖垮整轮
            warnings.append(f"{os.path.basename(path)}: 解析失败 {exc}")
            continue
        metas.append(meta)
        for name, chat in chats.items():
            if name not in merged:
                merged[name] = chat
            else:
                # 同一会话出现在多个导出文件里 → 合并，靠 close_msg 的 md5 去重
                existing = {(m["ts"], m["sender"], m["text"][:80]) for m in merged[name]["messages"]}
                for msg in chat["messages"]:
                    if (msg["ts"], msg["sender"], msg["text"][:80]) not in existing:
                        merged[name]["messages"].append(msg)

    # ---- 时间窗过滤 + 免打扰
    muted_skipped: list[str] = []
    out_of_window = 0
    newest_ts = 0
    collected: list[dict] = []

    for name, chat in merged.items():
        kept = []
        for msg in chat["messages"]:
            newest_ts = max(newest_ts, msg["ts"])
            if msg["ts"] < cutoff_ts:
                out_of_window += 1
                continue
            kept.append(msg)
        if not kept:
            continue
        if not include_muted and cc.is_muted(name, chat["chat_id"], cfg):
            muted_skipped.append(name)
            continue
        kept.sort(key=lambda m: m["ts"])
        collected.append({
            "chat_id": chat["chat_id"],
            "chat_name": chat["chat_name"],
            "chat_type": chat["chat_type"],
            "group_tag": chat.get("group_tag", ""),
            "raw_id": chat.get("raw_id", ""),
            "message_count": len(kept),
            "messages": kept,
        })

    # ---- --list-chats：给人看的清单
    if args.list_chats:
        print(f"导出目录：{directory or '(未指定)'}")
        print(f"文件数：{len(files)}   会话数：{len(collected) or len(merged)}")
        print()
        rows = collected or [dict(c, message_count=len(c["messages"])) for c in merged.values()]
        rows.sort(key=lambda c: c["message_count"], reverse=True)
        for c in rows:
            msgs = c["messages"]
            span = ""
            if msgs:
                span = (f"{datetime.fromtimestamp(min(m['ts'] for m in msgs), CST):%m-%d %H:%M}"
                        f" ~ {datetime.fromtimestamp(max(m['ts'] for m in msgs), CST):%m-%d %H:%M}")
            mine = sum(1 for m in msgs if m.get("is_self"))
            print(f"  {c['chat_type']:<8} {c['chat_name'][:28]:<30} "
                  f"{c['message_count']:>5} 条  我发 {mine:>3}  {span}")
        if metas:
            print()
            print("文件明细：")
            for m in metas:
                print(f"  {m['file'][:50]:<52} {m['encoding']:<16} "
                      f"{m['lines']:>7} 行  {m['raw_messages']:>6} 条")
        return 0

    collected.sort(key=lambda c: (any(m.get("is_at_me") for m in c["messages"]),
                                  c["message_count"]), reverse=True)
    if args.max_chats > 0:
        collected = collected[:args.max_chats]

    message_total = sum(c["message_count"] for c in collected)
    self_total = sum(1 for c in collected for m in c["messages"] if m.get("is_self"))
    at_me_total = sum(1 for c in collected for m in c["messages"] if m.get("is_at_me"))
    system_total = sum(1 for c in collected for m in c["messages"] if m.get("is_system"))

    stale = bool(newest_ts and newest_ts < cutoff_ts)
    result = {
        "source": "qq_export",
        "fetched_at": datetime.now(CST).isoformat(),
        "since": since.isoformat(),
        "export_dir": directory,
        "chats": collected,
        "stats": {
            "files": len(files),
            "chat_total": len(collected),
            "message_total": message_total,
            "self_messages": self_total,
            "at_me_messages": at_me_total,
            "system_messages": system_total,
            "out_of_window": out_of_window,
            "export_stale": stale,
            "newest_message": (datetime.fromtimestamp(newest_ts, CST).isoformat()
                               if newest_ts else ""),
            "include_muted": include_muted,
            "muted_skipped": muted_skipped,
            "self_names": self_names,
            "warnings": warnings[:20],
        },
    }

    payload = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(payload)
        log(f"已写入 {args.out}（{len(collected)} 会话 / {message_total} 条，"
            f"我发 {self_total}，@我 {at_me_total}）")
    else:
        print(payload)

    if stale:
        log(f"[重要] 导出数据最新只到 {result['stats']['newest_message']}，"
            f"早于断点 {since.isoformat()} —— 请在 QQ 里重新导出后再跑。")
        if args.strict_window:
            return 4
    if out_of_window:
        log(f"按时间窗丢弃 {out_of_window} 条历史消息")
    if muted_skipped:
        log(f"按免打扰名单跳过 {len(muted_skipped)} 个：{'、'.join(muted_skipped[:8])}")
    if warnings:
        log(f"警告 {len(warnings)} 条，详见 stats.warnings")
    return 0


if __name__ == "__main__":
    sys.exit(main())
