#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自测：不碰 QQ 数据库，只验证渲染规则与 TXT 格式契约。

跑法：
    python tests/test_render.py

为什么要有它：QQ 侧的坑几乎全在「渲染成 TXT 后解析器读不懂」这一层。
用假数据把契约钉住，改渲染逻辑时能立刻发现破坏。
"""
from __future__ import annotations

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import qq_db_export as qe          # noqa: E402
import fetch_qq_export as fq       # noqa: E402

FAILED: list[str] = []


def check(name: str, got, want) -> None:
    if got == want:
        print(f"  [OK]   {name}")
    else:
        print(f"  [FAIL] {name}\n         期望: {want!r}\n         实际: {got!r}")
        FAILED.append(name)


def seg(kind: int, **fields) -> dict:
    """造一个消息段（字段号照 QQ 的来）。"""
    out = {"45002": kind}
    out.update({k: v for k, v in fields.items()})
    return out


def b(text: str) -> bytes:
    return text.encode("utf-8")


def test_render() -> None:
    print("渲染规则")

    # 相邻文本段必须首尾相接（QQ 把一行拆成多段的场景）
    got = qe.render_segments([
        seg(1, **{"45101": b("@全体成员")}),
        seg(1, **{"45101": b(" \r【新品上市】DP200 开售。")}),
    ])
    check("相邻文本段直接拼接", got, "@全体成员 \n【新品上市】DP200 开售。")

    # 文本与非文本之间要换行
    got = qe.render_segments([
        seg(1, **{"45101": b("看这个")}),
        seg(2, **{"45402": b("a.jpg")}),
    ])
    check("文本后接图片换行", got, "看这个\n[图片]")

    # \r 归一化成 \n
    got = qe.render_segments([seg(1, **{"45101": b("第一行\r第二行")})])
    check("\\r 归一化为换行", got, "第一行\n第二行")

    # 文件段带文件名（解析器要靠它抽 attachments）
    got = qe.render_segments([seg(3, **{"45402": b("规格书.pdf")})])
    check("文件段保留文件名", got, "[文件:规格书.pdf]")

    # 语音段优先用转文字
    got = qe.render_segments([seg(4, **{"45923": b("明天发你")})])
    check("语音段用转文字", got, "[语音:明天发你]")

    # 系统灰条：有文案加标记，没文案整段丢弃
    got = qe.render_segments([seg(8, **{"47713": b("因为有错别字。")})])
    check("系统灰条带标记", got, "[系统消息] 因为有错别字。")
    got = qe.render_segments([seg(8, **{"47713": b("")}), seg(8)])
    check("空灰条不产生占位", got, "")

    # 全空的消息应被判为空（调用方据此丢弃整条）
    check("全空消息渲染为空", qe.render_segments([seg(8), seg(8)]), "")


def test_txt_contract() -> None:
    print("TXT 格式契约")

    chats = {
        "884812345": [
            {"kind": "群聊", "ts": 1764551520,
             "when": "2026-12-01 09:12:33", "sender": "周经理(10001234)",
             "body": "小陈，泰国那批 150W 三模组的，明天中午前把 IES 发我"},
            {"kind": "群聊", "ts": 1764551702,
             "when": "2026-12-01 09:15:02", "sender": "我(10001)",
             "body": "好的王总，我今天下午出"},
        ],
        "u_abcDEF123": [
            {"kind": "好友", "ts": 1764552000,
             "when": "2026-12-01 09:20:00", "sender": "示例好友(20002)",
             "body": "[文件:确认单.xlsx]"},
        ],
    }
    names = {"884812345": "泰国路灯项目群", "u_abcDEF123": "示例好友"}
    idents = {"884812345": "884812345", "u_abcDEF123": "20002"}

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "t.txt")
        n_chats, n_msgs = qe.write_txt(chats, names, idents, path)
        check("导出计数", (n_chats, n_msgs), (2, 3))

        parsed, meta = fq.parse_file(path, ["张三"], "auto", [])
        check("解析会话数", len(parsed), 2)
        check("解析消息数", meta["raw_messages"], 3)
        check("无告警", meta["unparsed"], 0)

        group = parsed["泰国路灯项目群"]
        check("群聊类型", group["chat_type"], "group")
        check("群聊 raw_id", group["raw_id"], "884812345")
        check("群聊 chat_id", group["chat_id"], "q_884812345")

        private = parsed["示例好友"]
        check("私聊类型", private["chat_type"], "private")
        check("私聊 raw_id（应为QQ号不是uid）", private["raw_id"], "20002")

        first, mine = group["messages"]
        check("他人消息 is_self", first["is_self"], False)
        check("本人消息 is_self", mine["is_self"], True)
        check("本人消息 sender", mine["sender"], "我")
        check("正文完整", first["text"],
              "小陈，泰国那批 150W 三模组的，明天中午前把 IES 发我")

        check("附件抽取", private["messages"][0]["attachments"], ["文件"])


def test_system_flag() -> None:
    print("系统消息标记")

    chats = {"884812345": [
        {"kind": "群聊", "ts": 1764551520, "when": "2026-12-01 09:12:33",
         "sender": "耿飚(1835035648)", "body": "[系统消息] 因为有错别字。"},
        {"kind": "群聊", "ts": 1764551521, "when": "2026-12-01 09:12:34",
         "sender": "耿飚(1835035648)", "body": "周五前把 IES 发我"},
    ]}
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "t.txt")
        qe.write_txt(chats, {"884812345": "测试群"}, {"884812345": "884812345"}, path)
        parsed, _ = fq.parse_file(path, [], "auto", [])
        msgs = parsed["测试群"]["messages"]
        check("撤回原因标 is_system", msgs[0]["is_system"], True)
        check("正文不误标 is_system", msgs[1]["is_system"], False)


def main() -> int:
    print(f"Python {sys.version.split()[0]}\n")
    test_render()
    test_txt_contract()
    test_system_flag()
    print()
    if FAILED:
        print(f"失败 {len(FAILED)} 项：{', '.join(FAILED)}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
