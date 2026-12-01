#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""protobuf 线格式最小解析器 —— 只为拆 QQ NT 的 40800 消息体。

协议出处：miniyu157/qq-dump 的 lib/wire.py + legacy-cli/cli/legacy_protobuf.py
（MIT，逻辑等价重写，去掉了对 qq-dump 目录的依赖，让本 skill 自带就能跑）。

约定：
  - 键一律是**字符串形式的字段号**，例如 "45002"、"45101"；
  - 重复字段收成 list，单值就是裸值（不是 list）；
  - 只展开已知容器（消息段 / 段内引用），其余 bytes 原样保留。
"""
from __future__ import annotations

MAX_DEPTH = 32

# 容器字段：context -> {字段号: 子上下文}
CONTAINERS = {
    "message": {40800: "segment"},
    "segment": {47423: "segment", 48403: "leaf"},
    "leaf": {},
}


def _read_varint(buf: bytes, i: int) -> tuple[int, int]:
    """读一个 varint，返回 (值, 新下标)。超过 10 字节视为非法。"""
    result = shift = 0
    while True:
        byte = buf[i]
        i += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, i
        shift += 7
        if shift > 63:
            raise ValueError("varint 过长")


def parse_fields(buf: bytes) -> list[tuple[int, str, object]] | None:
    """按线格式扫完整段，返回 [(字段号, 线型, 值)]；非法或截断返回 None。"""
    fields: list[tuple[int, str, object]] = []
    i, n = 0, len(buf)
    while i < n:
        try:
            key, i = _read_varint(buf, i)
        except (IndexError, ValueError):
            return None
        num, wire_type = key >> 3, key & 7
        if num == 0:
            return None
        if wire_type == 0:
            try:
                val, i = _read_varint(buf, i)
            except (IndexError, ValueError):
                return None
            fields.append((num, "varint", val))
        elif wire_type == 1:
            if i + 8 > n:
                return None
            fields.append((num, "fixed64", buf[i:i + 8]))
            i += 8
        elif wire_type == 2:
            try:
                ln, i = _read_varint(buf, i)
            except (IndexError, ValueError):
                return None
            if i + ln > n:
                return None
            fields.append((num, "bytes", buf[i:i + ln]))
            i += ln
        elif wire_type == 5:
            if i + 4 > n:
                return None
            fields.append((num, "fixed32", buf[i:i + 4]))
            i += 4
        else:
            return None
    return fields


def _put(out: dict, num: int, value: object) -> None:
    key = str(num)
    if key not in out:
        out[key] = value
    elif isinstance(out[key], list):
        out[key].append(value)
    else:
        out[key] = [out[key], value]


def _scalar(kind: str, raw) -> object:
    if kind in ("fixed32", "fixed64"):
        return int.from_bytes(raw, "little")
    return raw


def _decode(data: bytes, context: str, depth: int) -> dict:
    if depth >= MAX_DEPTH:
        raise ValueError("protobuf 嵌套超过 32 层")
    fields = parse_fields(data)
    if fields is None:
        raise ValueError("protobuf 线格式无效")
    containers = CONTAINERS[context]
    out: dict = {}
    for num, kind, raw in fields:
        if num in containers:
            if kind != "bytes":
                raise ValueError(f"字段 {num} 不是 bytes 容器")
            value = _decode(raw, containers[num], depth + 1)
        else:
            value = _scalar(kind, raw)
        _put(out, num, value)
    return out


def decode_message(data: bytes) -> dict:
    """把消息体（40800 的内容）拆成 {"40800": [段, 段, ...]} 这样的树。"""
    return _decode(data, "message", 0)
