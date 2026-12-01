#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把待办摘要推送到微信（Server酱 / PushPlus / 自定义 webhook）。

用法:
  python push_wechat.py --title "12月1日 待办同步" --body-file today.txt
  python push_wechat.py --title "测试" --body "正文" --provider sct --key SCTxxxx
  python push_wechat.py --title "测试" --body "正文" --dry-run

密钥来源优先级: --key > 环境变量 > ~/.workbuddy/skills/qq-wechat-todo-sync/config.json

环境变量:
  SCT_SENDKEY       Server酱 SendKey（SCT 开头）
  PUSHPLUS_TOKEN    PushPlus token
  WECHAT_PUSH_PROVIDER  默认 sct
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

CONFIG_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.json")
SCT_BASE = os.environ.get("SCT_API_BASE", "https://sctapi.ftqq.com").rstrip("/")
SCT_URL = f"{SCT_BASE}/{{key}}.send"
PUSHPLUS_URL = "https://www.pushplus.plus/send"


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def load_config() -> dict:
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}


def resolve_key(provider: str, cli_key: str, config: dict) -> str:
    if cli_key:
        return cli_key.strip()
    if provider == "sct":
        return (os.environ.get("SCT_SENDKEY") or config.get("sct_sendkey") or "").strip()
    if provider == "pushplus":
        return (os.environ.get("PUSHPLUS_TOKEN") or config.get("pushplus_token") or "").strip()
    if provider == "webhook":
        return (os.environ.get("WECHAT_PUSH_WEBHOOK") or config.get("webhook") or "").strip()
    return ""


def post(url: str, data: bytes, headers: dict, timeout: float = 20.0) -> tuple[int, str]:
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except urllib.error.URLError as exc:
        raise RuntimeError(f"网络不可达: {exc.reason}") from exc


def send_sct(key: str, title: str, body: str) -> dict:
    payload = urllib.parse.urlencode({"title": title, "desp": body}).encode("utf-8")
    status, text = post(SCT_URL.format(key=key), payload,
                        {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"})
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        raise RuntimeError(f"返回非 JSON（HTTP {status}）: {text[:200]}")
    code = data.get("code")
    if status != 200 or code not in (0, "0"):
        detail = data.get("message") or data.get("info") or text[:200]
        raise RuntimeError(f"Server酱拒绝: HTTP {status} code={code} {detail}")
    inner = data.get("data") or {}
    return {"provider": "sct", "ok": True,
            "errno": inner.get("errno"), "error": inner.get("error"),
            "pushid": inner.get("pushid")}


def send_pushplus(key: str, title: str, body: str) -> dict:
    payload = json.dumps({"token": key, "title": title,
                          "content": body, "template": "markdown"},
                         ensure_ascii=False).encode("utf-8")
    status, text = post(PUSHPLUS_URL, payload,
                        {"Content-Type": "application/json; charset=utf-8"})
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        raise RuntimeError(f"返回非 JSON（HTTP {status}）: {text[:200]}")
    if status != 200 or data.get("code") not in (200, "200"):
        raise RuntimeError(f"PushPlus 拒绝: HTTP {status} code={data.get('code')} {data.get('msg')}")
    return {"provider": "pushplus", "ok": True, "msg": data.get("msg")}


def send_webhook(url: str, title: str, body: str) -> dict:
    payload = json.dumps({"msgtype": "text", "text": {"content": f"{title}\n{body}"}},
                         ensure_ascii=False).encode("utf-8")
    status, text = post(url, payload, {"Content-Type": "application/json; charset=utf-8"})
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = {"raw": text[:200]}
    if status != 200 or data.get("errcode") not in (0, None):
        raise RuntimeError(f"Webhook 拒绝: HTTP {status} {data}")
    return {"provider": "webhook", "ok": True}


def main() -> int:
    parser = argparse.ArgumentParser(description="推送消息到微信")
    parser.add_argument("--title", required=True, help="标题，不能含换行")
    parser.add_argument("--body", default="", help="正文")
    parser.add_argument("--body-file", help="从文件读取正文（优先于 --body）")
    parser.add_argument("--provider", default=os.environ.get("WECHAT_PUSH_PROVIDER", "sct"),
                        choices=["sct", "pushplus", "webhook"])
    parser.add_argument("--key", default="", help="覆盖配置文件中的密钥")
    parser.add_argument("--dry-run", action="store_true", help="只打印将要发送的内容，不实际请求")
    args = parser.parse_args()

    title = args.title.replace("\n", " ").replace("\r", " ").strip()
    if not title:
        raise SystemExit("标题不能为空")

    body = args.body
    if args.body_file:
        try:
            with open(args.body_file, "r", encoding="utf-8") as fh:
                body = fh.read()
        except OSError as exc:
            raise SystemExit(f"读取正文文件失败: {exc}")

    if args.dry_run:
        log("[DRY-RUN] 未实际发送")
        print(json.dumps({"provider": args.provider, "title": title,
                          "body_len": len(body)}, ensure_ascii=False, indent=2))
        return 0

    config = load_config()
    key = resolve_key(args.provider, args.key, config)
    if not key:
        hints = {
            "sct": "扫码登录 https://sct.ftqq.com 复制 SendKey，然后：\n"
                   "  python push_wechat.py --provider sct --key <SCT开头的一串>",
            "pushplus": "登录 https://www.pushplus.plus 复制 token",
            "webhook": "传入群机器人 webhook 地址（可选通道）",
        }
        log(f"[ERROR] 未配置 {args.provider} 的密钥/地址")
        log(hints[args.provider])
        return 2

    try:
        if args.provider == "sct":
            result = send_sct(key, title, body)
        elif args.provider == "pushplus":
            result = send_pushplus(key, title, body)
        else:
            result = send_webhook(key, title, body)
    except RuntimeError as exc:
        log(f"[ERROR] {exc}")
        if args.provider == "sct":
            log("排查：① SendKey 是否正确 ② 当天免费额度（5 条）是否用完 "
                "③ 是否被 429 限流 ④ 微信是否还关注着「方糖」服务号")
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    log(f"[OK] 已通过 {args.provider} 推送：{title}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
