#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 QQ NT 本地数据库直读聊天记录，输出与 QQ 官方「导出文本文件」一致的 TXT。

为什么要有它：
  QQ 9.9.30+ 的聊天记录导出只给 .bak 加密包，没有「导出文本」选项。
  这个脚本用 SQLCipher 打开 nt_msg.db，把消息渲染成官方 TXT 的同一套格式，
  于是 fetch_qq_export.py 不用改任何一行就能读——QQ 侧从「手动导出」变成全自动。

前置条件（三步，只做一次）：
  1. pip install sqlcipher3
  2. 下载 qq-dump 并取一次密钥：
       https://github.com/miniyu157/qq-dump
       python main.py key -a <你的QQ号>
     产物默认在 qq-dump/.cache/keys.json，本脚本会自动去找。
  3. QQ 正在运行时取密钥，取完就可以随便关。

用法：
    python qq_db_export.py                        # 近 3 天，写到本目录 qq_db_export.txt
    python qq_db_export.py --days 7
    python qq_db_export.py --since 2026-11-01 --out D:/x/qq.txt
    python qq_db_export.py --list-chats           # 只看有哪些会话，不写文件
    python qq_db_export.py --key "*:xxxx"         # 直接给密钥，跳过 keys.json

设计边界：
  - 只读库，绝不写回；先复制再打开，QQ 正在跑也不会锁冲突
  - 解密只在本地内存/临时目录完成，密钥不落盘、不联网
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

try:
    import common_config
except ImportError:  # 独立运行（没跟 common_config.py 放一起）时的兜底
    common_config = None

try:
    import qq_proto
except ImportError:
    qq_proto = None

# ---------------------------------------------------------------- 常量

HEADER_SIZE = 1024      # QQ 在真正的 SQLCipher 库前面塞的明文头长度
PAGE_SIZE = 4096
KDF_ITER = 4000
HMAC_ALGO = "HMAC_SHA1"

SEG_TEXT = 1
SEG_IMAGE = 2
SEG_FILE = 3
SEG_VOICE = 4
SEG_VIDEO = 5
SEG_FACE = 6
SEG_REPLY = 7
SEG_SYSTEM = 8
SEG_ARK = 10

# 消息表 -> 导出时的「消息分组」名。
# 这里必须用解析器 guess_chat_type() 认得的词：含「群」判群聊，含「好友」判私聊。
TABLE_KIND = (("group_msg_table", "群聊"), ("c2c_msg_table", "好友"))

KEY_CACHE_CANDIDATES = (
    "~/.qq-dump/.cache/keys.json",
    "~/qq-dump/.cache/keys.json",
    "~/Documents/qq-dump/.cache/keys.json",
    "~/Downloads/qq-dump/.cache/keys.json",
    "~/WorkBuddy/qq-dump/.cache/keys.json",
)


def log(msg: str = "") -> None:
    print(msg, file=sys.stderr)


def die(msg: str) -> "NoReturn":  # type: ignore[valid-type]
    log(f"[错误] {msg}")
    raise SystemExit(2)


# ---------------------------------------------------------------- 配置与路径


def cfg() -> dict:
    return common_config.load_config() if common_config else {}


def resolve_db_root(c: dict) -> str:
    """定位 nt_qq 目录：配置优先，否则从「我的文档」里按 QQ 号猜。"""
    configured = str(c.get("qq_db_root") or "").strip()
    if configured:
        path = os.path.expanduser(configured)
        if os.path.isdir(path):
            return path
        die(f"config.json 里的 qq_db_root 不存在：{path}")

    bases = [
        os.path.expanduser("~/Documents/Tencent Files"),
        os.path.expanduser("~/文档/Tencent Files"),
        os.path.expanduser("~/Tencent Files"),
    ]
    hits: list[str] = []
    for base in bases:
        hits.extend(glob.glob(os.path.join(base, "*", "nt_qq")))
    if not hits:
        die("找不到 QQ 数据目录。请确认 QQ 已登录过一次，"
            "或在 config.json 里手动填 qq_db_root（形如 "
            "C:/Users/你/Documents/Tencent Files/<QQ号>/nt_qq）")
    if len(hits) > 1:
        log(f"[提示] 找到多个 QQ 账号目录，用第一个：{hits[0]}")
        for h in hits[1:]:
            log(f"       忽略：{h}")
    return hits[0]


def uin_of(db_root: str) -> str:
    """从 .../Tencent Files/<QQ号>/nt_qq 里取出 QQ 号。"""
    parts = os.path.normpath(db_root).split(os.sep)
    for part in reversed(parts):
        if part.isdigit():
            return part
    return ""


def resolve_key_cache(c: dict) -> str:
    """找 qq-dump 生成的 keys.json。"""
    configured = str(c.get("qq_key_cache") or "").strip()
    if configured:
        path = os.path.expanduser(configured)
        if os.path.isfile(path):
            return path
        die(f"config.json 里的 qq_key_cache 不存在：{path}")

    # 在 WorkBuddy 工作区的 tools/ 下也找一遍，方便本机开发时直接跑
    extra = sorted(glob.glob(os.path.expanduser(
        "~/WorkBuddy/*/tools/qq-dump/.cache/keys.json")), reverse=True)

    for cand in list(KEY_CACHE_CANDIDATES) + extra:
        path = os.path.expanduser(cand)
        if os.path.isfile(path):
            return path
    die("找不到 qq-dump 的密钥缓存 keys.json。\n"
        "       先跑一次取密钥（QQ 要保持登录）：\n"
        "         git clone https://github.com/miniyu157/qq-dump\n"
        "         cd qq-dump && pip install -r requirements.txt\n"
        "         python main.py key -a <你的QQ号>\n"
        "       或在 config.json 里填 qq_key_cache 指向现成的 keys.json。")
    return ""


def load_key(path: str, uin: str) -> str:
    """从 keys.json 里挑出该账号的密钥。"""
    try:
        data = json.load(open(path, encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        die(f"读不了密钥缓存 {path}：{exc}")

    entries = data if isinstance(data, list) else [data]
    picked = None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if uin and str(entry.get("uin") or "") == uin:
            picked = entry
            break
        if picked is None:
            picked = entry
    if not picked:
        die(f"{path} 里没有可用的账号条目")

    for item in picked.get("keys") or []:
        if isinstance(item, dict) and item.get("key"):
            key = str(item["key"])
            log(f"[密钥] 账号 {picked.get('uin', '?')} 来自 {os.path.basename(path)}")
            return key
    die(f"{path} 里的 keys 字段是空的，重新跑一次 python main.py key")


# ---------------------------------------------------------------- 解密


def open_cipher(db_path: str, key: str, workdir: str):
    """剥掉 1024 字节明文头后，用 SQLCipher 打开库。

    QQ 有的库带明文头、有的不带（尤其 -wal 文件），所以先探魔术字再决定。
    """
    if not os.path.isfile(db_path):
        return None

    raw = os.path.join(workdir, os.path.basename(db_path).replace(".db", "") + ".body.db")
    with open(db_path, "rb") as src:
        head = src.read(HEADER_SIZE)
        if head[:16] == b"SQLite format 3\x00":
            body = db_path          # 没有前缀头，直接用原库
        else:
            src.seek(HEADER_SIZE)
            with open(raw, "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
            body = raw
            wal_src = db_path + "-wal"
            if os.path.exists(wal_src):
                # WAL 本身没有明文头，原样复制
                shutil.copyfile(wal_src, raw + "-wal")

    try:
        import sqlcipher3
    except ImportError:
        die("缺少 sqlcipher3。先执行：pip install sqlcipher3")

    conn = sqlcipher3.connect(body)
    cur = conn.cursor()
    cur.execute("PRAGMA key = '%s'" % key.replace("'", "''"))
    cur.execute(f"PRAGMA kdf_iter = {KDF_ITER}")
    cur.execute(f"PRAGMA cipher_hmac_algorithm = {HMAC_ALGO}")
    cur.execute(f"PRAGMA cipher_page_size = {PAGE_SIZE}")
    try:
        cur.execute("SELECT count(*) FROM sqlite_master;").fetchone()
    except Exception as exc:  # noqa: BLE001 —— SQLCipher 的错类型不统一
        die(f"解密失败（{os.path.basename(db_path)}）：{exc}\n"
            "       多半是密钥过期了，重新跑 python main.py key -a <QQ号>")
    return conn


# ---------------------------------------------------------------- 取值


def as_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def normalize_text(text: str) -> str:
    """QQ 文本段用 \\r 表示换行，统一成 \\n，避免解析器按 \\r 拆行时错位。"""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def load_profiles(cur) -> dict:
    """uid -> (QQ号, 显示名)。显示名优先群名片/备注。"""
    out: dict = {}
    if cur is None:
        return out
    try:
        rows = cur.execute(
            'SELECT "1000","1002","20002","20009" FROM profile_info_v6')
    except Exception:  # noqa: BLE001
        return out
    for uid, uin, nick, remark in rows:
        if not uid:
            continue
        out[as_text(uid)] = (as_text(uin), as_text(remark) or as_text(nick))
    return out


def load_chat_names(cur) -> dict:
    """会话 ID -> 名称，取自最近会话表（群名/备注都在这里）。"""
    out: dict = {}
    if cur is None:
        return out
    try:
        rows = cur.execute(
            'SELECT "40021","40094","40095","40093" FROM recent_contact_v3_table')
    except Exception:  # noqa: BLE001
        return out
    for cid, disp, remark, nick in rows:
        cid = as_text(cid)
        if cid:
            out[cid] = as_text(remark) or as_text(disp) or as_text(nick)
    return out


def decode_segments(blob) -> list:
    """把 40800 拆成段列表；解析失败就当空消息。"""
    if qq_proto is None or not isinstance(blob, (bytes, bytearray)):
        return []
    try:
        tree = qq_proto.decode_message(bytes(blob))
    except ValueError:
        return []
    items = tree.get("40800")
    if isinstance(items, dict):
        items = [items]
    return [x for x in (items or []) if isinstance(x, dict)]


def render_segments(segs: list) -> str:
    """消息段 -> 文本。

    相邻的「文本段」是同一行的碎片（例如 "@全体成员" + " 【双11…"），
    必须首尾相接；只有文本与占位符之间才换行。段落结构由段内的 \\r 表达。
    """
    atoms: list = []        # [(是否文本段, 内容)]
    for seg in segs:
        kind = seg.get("45002")
        if kind == SEG_TEXT:
            t = normalize_text(as_text(seg.get("45101")))
            if t:
                atoms.append((True, t))
        elif kind == SEG_IMAGE:
            atoms.append((False, "[图片]"))
        elif kind == SEG_FILE:
            name = as_text(seg.get("45402"))
            atoms.append((False, f"[文件:{name}]" if name else "[文件]"))
        elif kind == SEG_VOICE:
            inner = as_text(seg.get("45923"))
            atoms.append((False, f"[语音:{inner}]" if inner else "[语音]"))
        elif kind == SEG_VIDEO:
            atoms.append((False, "[视频]"))
        elif kind == SEG_FACE:
            atoms.append((False, "[表情]"))
        elif kind == SEG_REPLY:
            atoms.append((False, "[引用]"))
        elif kind == SEG_SYSTEM:
            # 8 = 灰条提示（撤回原因、戳一戳、入群…）。
            # 47713 是提示文案，可能为空；空的话整段丢掉，
            # 别写空占位污染待办提取。有文案就加 [系统消息] 前缀，
            # 让解析器的 SYSTEM_RE 标记 is_system。
            tip = normalize_text(as_text(seg.get("47713"))).strip()
            if tip:
                atoms.append((False, f"[系统消息] {tip}"))
        elif kind == SEG_ARK:
            atoms.append((False, "[卡片]"))
        else:
            t = normalize_text(as_text(seg.get("45101")))
            if t:
                atoms.append((True, t))

    out: list = []
    for i, (is_text, chunk) in enumerate(atoms):
        if i and not (is_text and atoms[i - 1][0]):
            out.append("\n")
        out.append(chunk)
    return "".join(out).strip()


def sender_label(uid: str, self_uid: str, self_uin: str, profiles: dict) -> str:
    """自己发的写成「我(QQ号)」，别人写成「名字(QQ号)」。"""
    if uid and uid == self_uid:
        return f"我({self_uin})" if self_uin else "我"
    uin, name = profiles.get(uid, ("", ""))
    if name and uin:
        return f"{name}({uin})"
    if name:
        return name
    return uid or "未知"


def collect(conn_msg, conn_info, since_ts: int, self_uin: str) -> tuple:
    """扫消息表，返回 (chats, chat_names, chat_idents)。"""
    cur_info = conn_info.cursor() if conn_info is not None else None
    profiles = load_profiles(cur_info)
    self_uid = ""
    for uid, (uin, _name) in profiles.items():
        if uin and uin == self_uin:
            self_uid = uid
            break

    cur_msg = conn_msg.cursor()
    chat_names = load_chat_names(cur_msg)

    chats: dict = {}
    chat_idents: dict = {}
    for table, kind in TABLE_KIND:
        try:
            rows = list(cur_msg.execute(
                f'SELECT "40001","40020","40021","40050","40800" FROM {table} '
                f'WHERE "40050" >= ? AND "40800" IS NOT NULL', (since_ts,)))
        except Exception as exc:  # noqa: BLE001
            log(f"[跳过] {table} 读不了：{exc}")
            continue

        seen: set = set()
        for msg_id, sender_uid, chat_id, ts, blob in rows:
            if msg_id in seen:      # 分页/重发会重复，按消息 ID 去重
                continue
            seen.add(msg_id)
            chat_id = as_text(chat_id)
            body = render_segments(decode_segments(blob))
            if not body:
                continue
            chats.setdefault(chat_id, []).append({
                "kind": kind,
                "ts": ts,
                "when": dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
                "sender": sender_label(as_text(sender_uid), self_uid, self_uin, profiles),
                "body": body,
            })
            if kind == "群聊":
                chat_idents[chat_id] = chat_id
            else:
                # 私聊的 chat_id 是 uid，官方格式要的是对方 QQ 号
                chat_idents.setdefault(chat_id, profiles.get(chat_id, ("", ""))[0] or "")

    for msgs in chats.values():
        msgs.sort(key=lambda m: m["ts"])
    return chats, chat_names, chat_idents


def write_txt(chats: dict, chat_names: dict, chat_idents: dict,
              out_path: str) -> tuple:
    """严格按 QQ 官方 TXT 的三段式写：分隔线 / 消息分组 / 消息对象 / 消息。"""
    lines = ["消息记录（此消息记录为文本格式，不支持重新导入）", "=" * 40]
    total = 0
    for chat_id, msgs in sorted(chats.items(), key=lambda kv: -len(kv[1])):
        name = chat_names.get(chat_id) or chat_id
        ident = chat_idents.get(chat_id) or ""
        lines.append("=" * 40)
        lines.append(f"消息分组: {msgs[0]['kind']}")
        lines.append("=" * 40)
        lines.append(f"消息对象: {f'{name}({ident})' if ident else name}")
        for m in msgs:
            lines.append(f"{m['when']} {m['sender']}")
            lines.append(m["body"])
        total += len(msgs)

    parent = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(parent or ".", exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    return len(chats), total


# ---------------------------------------------------------------- 入口


def main() -> None:
    ap = argparse.ArgumentParser(
        description="从 QQ NT 数据库直读聊天记录，导出成 QQ 官方 TXT 格式")
    ap.add_argument("--days", type=int, default=3, help="回溯天数（默认 3）")
    ap.add_argument("--since", help="起始日期 YYYY-MM-DD，优先于 --days")
    ap.add_argument("--out", default=os.path.join(HERE, "qq_db_export.txt"),
                    help="输出 TXT 路径")
    ap.add_argument("--key", default=os.environ.get("QQ_DB_KEY", ""),
                    help="直接给 SQLCipher 密钥，跳过 keys.json")
    ap.add_argument("--list-chats", action="store_true", help="只列会话，不写文件")
    ap.add_argument("--config", default="", help="config.json 路径")
    args = ap.parse_args()

    if qq_proto is None:
        die("缺少同目录的 qq_proto.py（protobuf 解析器），请把它和本脚本放在一起")

    c = common_config.load_config(args.config) if common_config else {}
    db_root = resolve_db_root(c)
    uin = uin_of(db_root)
    db_dir = os.path.join(db_root, "nt_db")
    msg_db = os.path.join(db_dir, "nt_msg.db")
    if not os.path.isfile(msg_db):
        die(f"没找到消息库：{msg_db}")

    key = args.key.strip() or load_key(resolve_key_cache(c), uin)

    if args.since:
        since = dt.datetime.strptime(args.since, "%Y-%m-%d")
    else:
        since = dt.datetime.now() - dt.timedelta(days=args.days)
    since_ts = int(since.timestamp())

    workdir = tempfile.mkdtemp(prefix="qqdb_")
    try:
        conn_msg = open_cipher(msg_db, key, workdir)
        conn_info = open_cipher(os.path.join(db_dir, "profile_info.db"), key, workdir)
        chats, chat_names, chat_idents = collect(conn_msg, conn_info, since_ts, uin)

        if args.list_chats:
            log(f"{'会话':<40}{'消息数':>6}  类型")
            for cid, msgs in sorted(chats.items(), key=lambda kv: -len(kv[1])):
                name = chat_names.get(cid) or "(未命名)"
                ident = chat_idents.get(cid) or ""
                label = f"{name}({ident})" if ident else name
                log(f"{label[:38]:<40}{len(msgs):>6}  {msgs[0]['kind']}")
            log(f"\n合计 {len(chats)} 个会话 / "
                f"{sum(len(v) for v in chats.values())} 条消息")
            return

        n_chats, n_msgs = write_txt(chats, chat_names, chat_idents, args.out)
        log(f"已导出 {n_chats} 个会话 / {n_msgs} 条消息")
        log(f"输出：{args.out}")
        if n_msgs == 0:
            log("[提示] 时间窗内没有消息，试试 --days 7 或 --since YYYY-MM-DD")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    main()
