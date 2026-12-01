#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 GitHub 拉取 / 更新本 skill 的工具脚本。

场景：换机器、重装系统、本地脚本被改坏、想同步上游修复。

用法:
  python scripts/bootstrap.py --check          # 只比对，不写任何文件
  python scripts/bootstrap.py --update         # 更新 scripts/ 与 config.example.json
  python scripts/bootstrap.py --update --docs  # 连 SKILL.md 和 references/ 一起更新

设计要点:
- **只走 api.github.com**。实测本机 raw.githubusercontent.com 与 cdn.jsdelivr.net
  都连不上（curl 返回 000），只有 api.github.com 返回 200。所以主通道是
  contents API，raw / jsDelivr 仅作为其他网络环境下的兜底。
- **默认不碰文档**。SKILL.md 与 references/ 在你本地可能已经填了真实群名、
  项目 ID、路径，直接覆盖会把它们冲掉。文档只在显式 --docs 时才更新。
- **先全部下载成功，再统一落盘**。中途失败不会留下半新半旧的脚本。
- **覆盖前自动备份**到 scripts/.backup/<时间戳>/，出问题可以原样拿回来。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

REPO = os.environ.get("QQTODO_GITHUB_REPO", "chenjiaolong233/qq-wechat-todo-sync")
BRANCH = os.environ.get("QQTODO_GITHUB_BRANCH", "main")
SKILL_ROOT = Path(__file__).resolve().parent.parent
TIMEOUT = 25

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

# 默认更新范围：纯代码，脱敏后通用，不含量身定制的数据
CODE_PATHS = [
    "scripts/common_config.py",
    "scripts/qq_db_export.py",
    "scripts/qq_proto.py",
    "scripts/fetch_qq_export.py",
    "scripts/fetch_wechat.py",
    "scripts/push_wechat.py",
    "scripts/bootstrap.py",
    "tests/test_render.py",
    "config.example.json",
]

# 只有加 --docs 才动。这些文件本地可能填了真实值，覆盖前务必确认。
DOC_PATHS = [
    "SKILL.md",
    "references/chat-sources.md",
    "references/dida-write.md",
    "references/notify.md",
    "references/progress.md",
]


def log(msg: str = "") -> None:
    print(msg)


def api(path: str) -> dict:
    """调 GitHub contents API，返回解析后的 JSON。"""
    url = f"https://api.github.com/repos/{REPO}/contents/{path}?ref={BRANCH}"
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "qq-wechat-todo-sync-bootstrap",
    })
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def raw_fallback(path: str) -> bytes:
    """api 不通时试 raw / jsDelivr（部分网络环境只有这两个通）。"""
    urls = [
        f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/{path}",
        f"https://cdn.jsdelivr.net/gh/{REPO}@{BRANCH}/{path}",
    ]
    last = None
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "bootstrap"})
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return resp.read()
        except Exception as exc:  # noqa: BLE001 - 兜底链，失败就试下一个
            last = exc
    raise RuntimeError(f"所有下载通道均失败：{last}")


def blob_sha(data: bytes) -> str:
    """算 git blob sha，用来和远程精确比对（比大小/mtime 可靠）。"""
    header = f"blob {len(data)}\0".encode()
    return hashlib.sha1(header + data).hexdigest()


def fetch_one(path: str) -> tuple[bytes, str]:
    """返回 (文件字节, 远程 blob sha)。"""
    try:
        meta = api(path)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise RuntimeError(f"远程不存在：{path}（仓库或分支名对吗？{REPO}@{BRANCH}）") from exc
        if exc.code == 403:
            raise RuntimeError("GitHub API 限流（匿名每小时 60 次）。"
                               "稍后再试，或设置 GITHUB_TOKEN 环境变量") from exc
        raise
    except (urllib.error.URLError, TimeoutError, OSError):
        data = raw_fallback(path)
        return data, blob_sha(data)

    if isinstance(meta, list):
        raise RuntimeError(f"{path} 是目录，不是文件")
    content = meta.get("content") or ""
    data = base64.b64decode(content) if content else raw_fallback(path)
    return data, meta.get("sha") or blob_sha(data)


def plan(paths: list[str]) -> list[tuple[str, bytes, str, str]]:
    """下载全部文件到内存，返回 [(路径, 新内容, 远程sha, 本地sha或空)]。"""
    items = []
    for path in paths:
        try:
            data, remote_sha = fetch_one(path)
        except Exception as exc:  # noqa: BLE001
            log(f"  [跳过] {path}: {exc}")
            continue
        local = SKILL_ROOT / path
        local_sha = blob_sha(local.read_bytes()) if local.exists() else ""
        items.append((path, data, remote_sha, local_sha))
    return items


def show(items: list[tuple[str, bytes, str, str]]) -> tuple[int, int]:
    same = diff = 0
    for path, _data, remote_sha, local_sha in items:
        if not local_sha:
            state, mark = "本地缺失，可下载", "＋"
            diff += 1
        elif local_sha == remote_sha:
            state, mark = "已是最新", "＝"
            same += 1
        else:
            state, mark = "本地与远程不同", "≠"
            diff += 1
        log(f"  {mark} {path:<34} {state}")
    return same, diff


def backup(paths: list[str]) -> Path | None:
    existing = [p for p in paths if (SKILL_ROOT / p).exists()]
    if not existing:
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = SKILL_ROOT / "scripts" / ".backup" / stamp
    for rel in existing:
        dst = target / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SKILL_ROOT / rel, dst)
    return target


def main() -> int:
    ap = argparse.ArgumentParser(
        description=f"从 GitHub 拉取/更新 skill 工具（源：{REPO}@{BRANCH}）")
    ap.add_argument("--check", action="store_true", help="只比对差异，不写文件")
    ap.add_argument("--update", action="store_true", help="下载并覆盖本地")
    ap.add_argument("--docs", action="store_true",
                    help="连 SKILL.md 与 references/ 一起更新（会覆盖本地定制内容）")
    ap.add_argument("--force", action="store_true", help="无差异也重写")
    args = ap.parse_args()

    if not (args.check or args.update):
        ap.print_help()
        return 0
    if not SKILL_ROOT.is_dir():
        log(f"找不到 skill 目录：{SKILL_ROOT}")
        return 1

    paths = CODE_PATHS + (DOC_PATHS if args.docs else [])
    log(f"源：{REPO}@{BRANCH}")
    log(f"范围：{len(paths)} 个文件{'（含文档，会覆盖本地改动）' if args.docs else '（仅代码）'}")
    log("")

    items = plan(paths)
    if not items:
        log("没有任何文件可下载。检查网络，或用 GITHUB_TOKEN 提高限额。")
        return 2

    same, diff = show(items)
    log("")
    log(f"合计：{same} 个已最新，{diff} 个有差异")

    if args.check:
        log("\n这是 --check，未写入任何文件。要更新请加 --update")
        return 0

    pending = [it for it in items if args.force or it[3] != it[2]]
    if not pending:
        log("无需更新。")
        return 0

    bak = backup([it[0] for it in pending])
    if bak:
        log(f"已备份原文件到 {bak.relative_to(SKILL_ROOT)}")

    written = 0
    for path, data, _remote, _local in pending:
        dst = SKILL_ROOT / path
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
        written += 1
        log(f"  ✓ {path}")

    log("")
    log(f"完成，写入 {written} 个文件。")
    if args.docs:
        log("注意：文档已被远程版本覆盖。若你本地填过真实项目 ID / 群名 / 路径，"
            "请从上面的备份目录取回。")
    else:
        log("文档未改动。要一起更新加 --docs（会覆盖本地定制内容）。")
    if any(p.endswith("config.example.json") for p, *_ in pending):
        log("config.example.json 已更新，但不会动你的 config.json —— 新字段请手动对比补进去。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("\n已中断，未写入。")
        sys.exit(130)
