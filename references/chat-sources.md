# 消息源接入：QQ（官方导出 TXT）与微信（wechat-cli）

两个采集脚本输出**同一套 JSON 结构**，下游判定逻辑不需要区分来源。

## 统一输出格式

```json
{
  "source": "qq_export | wechat",
  "fetched_at": "2026-12-01T21:00:00+08:00",
  "since": "2026-11-29T21:00:00+08:00",
  "chats": [
    {
      "chat_id": "q_884812345 | 张三",
      "chat_name": "泰国路灯项目群",
      "chat_type": "group | private | unknown",
      "message_count": 12,
      "messages": [
        {
          "time": "2026-12-01T09:12:00+08:00",
          "ts": 1764551520,
          "sender": "李工",
          "sender_id": "10086",
          "text": "周五前把 IES 文件发我",
          "is_self": false,
          "is_at_me": true,
          "is_system": false,
          "attachments": ["文件"]
        }
      ]
    }
  ],
  "stats": { "chat_total": 12, "message_total": 86, "errors": [] }
}
```

三个布尔标记的用途：

| 字段 | 含义 | 判定时怎么用 |
| --- | --- | --- |
| `is_self` | 这条是本人发出的 | **必看**。它把「别人交代的事」标成已承接，也是进度回填里「我做了什么」的证据 |
| `is_at_me` | 别人 @ 了本人 | 优先级最高的信号，直接建任务 |
| `is_system` | 群系统事件（撤回/入群/禁言/拍一拍） | **跳过**。这类文案长得像「交代」，实际是噪声 |

采集失败时脚本以非 0 退出码结束，`stderr` 打印原因；**不要把它当成「0 条消息」继续跑**。

---

## QQ：客户端官方导出的 TXT

### 为什么不用 NapCat

原实现用 NapCat（OneBot 11 协议端）主动拉取，2026-11 之后这条路彻底断了。实测证据：

| 探测项 | 结果（2026-12-01 实测） |
| --- | --- |
| `GET /repos/NapNeko/NapCatQQ/releases` | 返回 `[]`，空数组 |
| `GET /repos/NapNeko/NapCatQQ/releases/latest` | `404 Not Found` |
| 直连 `NapCat.Shell.zip` 下载地址 | `000`，连不上 |
| npm 上的 `napcat` 包 | 0 个可安装版本 |
| `NapNeko/NapCatQQ` 仓库本身 | 未归档，最后 push 2026-11-12 |

时间线：

- **2026-11-09** SnowLuma 收到腾讯律师函，转私有，公开仓库删除
- **2026-11-10** NapCat 在 README 写下 "Ending"，宣告停止维护
- **2026-11-12** NapCat 仓库被清空，releases 与 tags 全下架
- **2026-11-14** 社区接力 fork `SnowCatQQ`（350 star）转为 archived

第三个障碍是版本。本机 QQ 是 **9.9.37-54395**（当前最新版），而 NapCat 最后版本 4.18.28 的 `napi2native.json` 偏移表里没有这个条目——启动即报「不支持当前QQ版本架构」。SnowCat 的攻关联调文档写明，要给 9.9.37 补表得用 IDA / x64dbg 在 `QQNT.dll` 里手工定位 send/recv 函数的十六进制偏移。

**结论**：包下不到、版本不匹配、腾讯正在发律师函。**不要为了自动化去第三方网盘找包或降级 QQ**——包来源不可信（登录态等于全部聊天记录 + 好友列表），主号挂协议端有封号风险。改走官方导出，零风险。

> 顺带排除的另一条路：本机 `nt_msg.db` 确实是明文 SQLite 文件头改成了 `SQLite header 3`，但把魔术字改回 `SQLite format 3` 后仍报 `file is not a database`——它是 SQLCipher 加密库，口令 16 字节 ASCII、每账号固定、无法从文件离线推导，只能调试器附加 QQ 进程抓寄存器。不值得为省几步手动导出冒这个险。

### 导出操作

QQ 9.9.30+ 原生支持：

> 侧边栏 → **更多** → **聊天记录管理** → **导出** → 选时间段和对象 → 存成 **文本文件(.txt)**

选「文本文件」而不是「备份文件(.bak)」——后者只能给 QQ 自己恢复，读不了。

一次导出可以覆盖多个会话，建议按天或按周导，存到固定目录（`config.json` 的 `qq_export_dir`），脚本会递归扫所有 `.txt` 自动合并去重。

### 导出文件格式

QQ 写出来的结构是固定的三段式：

```
消息记录（此消息记录为文本格式，不支持重新导入）

================================================================
消息分组:我的群聊
================================================================
消息对象:泰国路灯项目群(884812345)
================================================================
2026-12-01 09:12:33 周经理(10001234)
小陈，泰国那批 150W 三模组的，客户又催了，明天中午前把 IES 发我
2026-12-01 09:15:02 我
好的王总，我今天下午出
```

解析规则：

| 元素 | 特征 | 处理 |
| --- | --- | --- |
| 分隔线 | 一行 10 个以上 `=` 或 `-` | 跳过 |
| 消息分组 | `消息分组:` / `消息分组：` 开头 | 记录当前分组名，用于推断群/私聊 |
| 消息对象 | `消息对象:` / `消息对象：` 开头 | **新会话开始**。尾部 `(884812345)` 拆成 `raw_id` |
| 消息头 | `YYYY-MM-DD HH:MM:SS 发送人` | 新消息开始。日期必须合法（防正文里恰好长得像时间的行） |
| 其他行 | — | 追加到当前消息正文，支持多行 |

编码：QQ 在中文 Windows 上**可能写 GBK**。脚本按 `utf-16`（看 BOM）→ `utf-8-sig` → `utf-8` → `gb18030` 顺序试解码，全失败则用 `gb18030` + `replace` 保命。

### 命令

```bash
# 先看有什么（不输出 JSON）
python scripts/fetch_qq_export.py --list-chats --self-name "张三"

# 正常采集
python scripts/fetch_qq_export.py --since "2026-12-01T11:00:00+08:00" \
    --self-name "张三" \
    --out "待办同步/原始消息/qq-2026-12-01.json"

# 强制把判不出类型的会话当群聊
python scripts/fetch_qq_export.py --dir "D:/QQ导出" --default-type group
```

| 参数 | 作用 |
| --- | --- |
| `--dir` | 导出目录，省略则读 `config.json` 的 `qq_export_dir` |
| `--file` | 只解析单个文件 |
| `--self-name` | 本人昵称，可多次给。内置还认「我/本人/自己」 |
| `--default-type` | 判不出群/私聊时的兜底，`auto`/`group`/`private`/`unknown` |
| `--list-chats` | 列会话清单 + 每会话的时间跨度 + 我发了几条 |
| `--strict-window` | 导出数据早于断点时返回退出码 4 |
| `--max-chats` | 限制输出会话数 |

退出码：

| 码 | 含义 | 该怎么办 |
| --- | --- | --- |
| 0 | 正常 | — |
| 3 | 没有可用导出文件 | 报告写「QQ 未导出」，贴导出路径 |
| 4 | 导出过期（`--strict-window` 下） | 报告写「导出已过期，请重新导出」 |

### 已知坑

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 会话类型是 `unknown` | 「消息分组」名不含「群/好友」等关键词 | 加 `--default-type group`，或忽略（不影响抽取） |
| 一条消息被拆成两条 | 正文里恰好有一行是 `2026-12-01 08:00:00 xxx` 这种完整时间戳 | 格式固有限制，无法完美区分。现实里极少见，不丢内容只是拆分 |
| 全是乱码 | 编码识别没命中 | 确认原文件编码，`iconv -f gbk -t utf-8` 转一次再跑 |
| 同一会话重复出现 | 多个导出文件时间范围重叠 | 脚本按 `(时间, 发送人, 正文前80字)` 去重，无需手动清理 |
| 会话名带不认识的号码后缀 | 群号或 QQ 号，格式统一为 `名称(数字)` | 已自动拆分，`chat_name` 干净、`raw_id` 留号 |
| 图片/语音无文字 | 导出只留占位符 | 记入 `attachments`，`text` 保留原占位符供上下文判断 |

---

## 微信：wechat-cli（wechat-cli-plus）

### 部署前提

```bash
# Python >= 3.10
pip install git+https://github.com/maomao3334/wechat-cli-plus.git

# Windows 需管理员权限；保持微信正在运行
wechat-cli init
```

`init` 会从本机微信进程内存提取 SQLCipher 密钥，写入 `~/.wechat-cli/`。数据全程本地解密，不出本机。

> 也兼容 `syskuku/wechat-todo` 随包分发的 `wxcli`（`~/.wechat-cli/wxcli.cmd`）。脚本按 `wechat-cli` → `wxcli` 顺序探测。

### 用到的命令

| 命令 | 用途 |
| --- | --- |
| `wechat-cli sessions --limit 50` | 最近会话列表（含最后消息时间） |
| `wechat-cli history "<会话名>" --limit 200 --format json` | 单会话消息 |
| `wechat-cli search "<关键词>" --chat "<会话名>"` | 关键词补盲 |
| `wechat-cli new-messages` | 增量新消息 |
| `wechat-cli unread` | 未读会话 |

### 已知坑

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 密钥错误 / 输出乱码 | 微信重启或升级后密钥变化 | 保持微信运行，重新 `wechat-cli init`（管理员权限） |
| `zstandard has no attribute ZstdDecompressor` | 依赖版本不匹配 | 按 README 把 `~/.wechat-cli/deps/zstandard/*` 复制到临时依赖目录 |
| 会话名有重名 | 两个同名群 | 用 `history` 返回的 `chat_id` 区分，不要用名称做主键 |
| 公众号会话噪声大 | 推送类消息 | 会话名以「公众号/服务号/订阅号/订阅通知」结尾的直接跳过 |

### 字段兼容

不同版本 `wechat-cli` 的 JSON 字段名不完全一致，脚本按以下顺序回退取值：

- 会话名：`chat` → `name` → `chat_name` → `nickname` → `title` → `display_name`
- 会话 ID：`username`（群聊形如 `xxx@chatroom`）
- 最后时间：`last_time` → `update_time` → `timestamp` → `time` → `last_msg_time`
- 消息正文：`content` → `text` → `message` → `msg`
- 发送人：`sender` → `from` → `nickname` → `talker`

首次接入时建议先跑一次 `--raw-debug`，确认实际字段名后再固化。

本机实测（wechat-cli 0.2.4）：

- `sessions` 返回 JSON 数组，元素字段为 `chat` / `username` / `is_group` / `unread` / `last_message` / `msg_type` / `sender` / `timestamp` / `time`
- `history` 返回 `{"chat": ..., "messages": [...]}`，但 `messages` 是**纯文本行** `[2026-12-01 19:39] 张三: 内容`，不是对象数组——脚本用 `LINE_RE` 解析
- `sender` 为 `me` 表示本人发出，可用于判断某件事是否已回复

## 免打扰：为什么靠名单，不靠自动识别

首配置会问「消息免打扰的群要不要统计」，答案存进 `config.json` 的 `include_muted` 与 `muted_chats`。这里记录为什么名单要人工确认。

**微信侧**：`wechat-cli sessions` 的返回里没有免打扰字段。直接查本地库也不行——

- `session/session.db` 的 `SessionTable` 只有 19 列（`username` / `type` / `unread_count` / `is_hidden` / `summary` / `status` / 各类时间戳与最后消息字段），**没有免打扰位**
- `contact/contact.db` 的 `contact` 表有 `flag` 位掩码。`0x800` 位曾被视为候选，但实测带这一位的会话包括「文件传输助手」「爸」「妈」以及**示例透镜&示例照明**这种当时正有交办事项的工作群——按它过滤会把该看的工作群静默丢掉，因此**弃用自动判定**

**QQ 侧**：官方导出的 TXT 里**根本没有免打扰字段**。一个群是否被设成免打扰，在导出文件里毫无痕迹——导出器只写分组名、消息对象、时间和正文。之前用 OneBot 时 `get_group_list` 也只返回群号/群名/成员数，同样没有这个信息。

**结论**：`muted_chats` 由用户在首次配置时确认，支持群名或 ID，长度 ≥3 的名称按子串匹配（群名常带后缀，全名匹配容易漏）。

```json
{
  "include_muted": false,
  "muted_chats": ["招聘交流群示例", "56645186391@chatroom", "单片机派单群"]
}
```

复核与临时覆盖：

```bash
python scripts/fetch_wechat.py --list-muted
python scripts/fetch_qq_export.py --list-muted
python scripts/fetch_wechat.py --include-muted     # 本次强制统计全部
python scripts/fetch_wechat.py --exclude-muted     # 本次强制按名单跳过
```

跳过结果记入 JSON 的 `stats.muted_skipped`，必须出现在当日报告里——不能让用户以为全都查过了。
