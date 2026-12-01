# 消息源接入：QQ（NT 数据库直读）与微信（wechat-cli）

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

## QQ：直读 NT 本地数据库

### 为什么走这条路

三条路都试过了，只有第三条走得通：

| 路线 | 结果 |
| --- | --- |
| NapCat 等协议端主动拉取 | 生态 2026-11 终止，且本机 QQ 9.9.37 版本不受支持（详见下节） |
| QQ 客户端「导出聊天记录」 | **只有 `.bak` 加密备份包，没有文本选项**。.bak 只能给 QQ 自己恢复，读不了 |
| **直读 `nt_msg.db`（SQLCipher 本地解密）** | **可行**。不联网、不注入 QQ 网络层、不碰账号，只做本地文件解密 |

密码从哪来：QQ 启动后把 SQLCipher 密钥放在进程内存里，`qq-dump` 的 `get_keys.py` 用 `ReadProcessMemory` 读出来，仅此一次。之后解密纯本地，密钥可长期复用。

> 相比挂协议端，这条路的暴露面小得多：协议端等于用你的账号身份登录一台陌生服务器（登录态 = 全部聊天记录 + 好友列表），而读库只是本机进程内存只读 + 本地文件解密。

### 数据库结构（实测 QQ 9.9.37-54395）

```
C:/Users/<用户>/Documents/Tencent Files/<QQ号>/nt_qq/
└─ nt_db/
   ├─ nt_msg.db        1.12 MB   消息主库（我们只读这个）
   ├─ nt_msg.db-wal              预写日志，必须一起复制才能读到最新消息
   ├─ profile_info.db  4 MB      昵称/备注（用来把 uid 换成名字和 QQ 号）
   └─ …（共 19 MB）
```

**关键结构：`nt_msg.db` 不是标准 SQLCipher 布局。** 前 **1024 字节是明文头**（offset 0 起是 `53 51 4c 69 74 65 20 68 65 61 64 65 72 20 33 00`，字面量是 `SQLite header 3`），真正的加密库从 **offset 1024** 开始。

| 项 | 值 | 说明 |
| --- | --- | --- |
| `HEADER_SIZE` | 1024 | 明文头长度，读之前要 `seek` 过去 |
| `PAGE_SIZE` | 4096 | `PRAGMA cipher_page_size` |
| `KDF_ITER` | 4000 | `PRAGMA kdf_iter` |
| HMAC | `HMAC_SHA1` | `PRAGMA cipher_hmac_algorithm` |

> **`-wal` 文件没有那 1024 字节前缀**，是标准 SQLite WAL（魔术字 `37 7f 06 82`），必须原样复制成 `<body>.db-wal` 才能被识别。漏了它就会丢掉最近几分钟的消息。

### 表与字段

| 表 | 行数（本机） | 用途 |
| --- | --- | --- |
| `group_msg_table` | 749 | 群聊消息 |
| `c2c_msg_table` | 63 | 私聊消息 |
| `group_at_me_msg` | 5 | @我 的消息 ID 索引 |
| `recent_contact_v3_table` | 20 | 会话名/备注（群名从这来），63 列 |
| `profile_info_v6` | — | 昵称与备注，44 列 |

消息表字段（**列名就是纯数字，SQL 里必须加双引号**）：

| 字段 | 含义 | 备注 |
| --- | --- | --- |
| `"40001"` | 消息 ID | 去重主键，分页会重复 |
| `"40020"` | 发送者 uid | `u_xxxx` 形式；为空说明是系统消息 |
| `"40021"` | 群号 / 私聊对端 uid | 群聊是纯数字群号，私聊是 uid |
| `"40050"` | 秒级时间戳 | **`ORDER BY "40050"`**，不加引号会被当成列序号报错 |
| `"40800"` | 消息体 | 嵌套 protobuf，用 `qq_proto.decode_message()` 拆 |
| `"40094"` | 会话名 | 在 `recent_contact_v3_table` |
| `"40095"` | 会话备注 | 优先级高于 `40094` |

`profile_info_v6`：`"1000"` = uid、`"1002"` = QQ 号、`"20002"` = 昵称、`"20009"` = 备注（备注优先）。

### 消息段（40800 拆开后）

| 字段 | 含义 |
| --- | --- |
| `45002` | 段类型 |
| `45001` | 段 ID |
| `45101` | 文本内容（UTF-8 bytes） |
| `45102` | 是否 @ 提及（1 = 是） |
| `45402` / `45405` | 文件名 / 文件大小 |
| `45923` | 语音转文字结果 |
| `47713` | 系统灰条的提示文案 |
| `47901` | Ark 卡片 JSON |

段类型实测分布（本机 1077 段）：

| `45002` | 含义 | 段数 | 渲染成 |
| --- | --- | --- | --- |
| 1 | 文本 | 636 | 原文 |
| 2 | 图片 | 234 | `[图片]` |
| 3 | 文件 | 83 | `[文件:xxx.pdf]` |
| 4 | 语音 | 40 | `[语音:转文字内容]` |
| 5 | 视频 | 37 | `[视频]` |
| 6 | 表情 | 30 | `[表情]` |
| 7 | 引用 | 12 | `[引用]` |
| 8 | 系统灰条 | 3+ | `[系统消息] 文案`（无文案则整段丢弃） |
| 10 | Ark 卡片 | 1 | `[卡片]` |

### 两个必须踩对的渲染细节

**① 相邻文本段要首尾相接。** QQ 会把一条消息拆成多个文本段，相邻文本段是**同一行的碎片**：

```
段1: "@全体成员"
段2: " \r【新品上市】示例产品现已开售。\r示例品牌爆款产品全新升级…"
```

正确渲染是 `@全体成员` 紧跟换行再进正文；如果拿 `\n` 去 join 所有段，`@全体成员` 会被单独拆成一行，正文再断一次——`@我` 判定和段落语义都会坏掉。

**② 段内的 `\r` 才是换行。** 渲染前必须 `\r\n`→`\n`、`\r`→`\n` 归一化。不处理的话，解析器按行读文件时会把 `\r` 当行分隔，消息边界错位。

### 命令

```bash
# 一次性准备
pip install sqlcipher3                  # 有 cp313 Windows wheel，自带 SQLCipher 4.20.0
git clone https://github.com/miniyu157/qq-dump
cd qq-dump && python main.py key -a <你的QQ号>     # QQ 必须正在登录

# 先看有什么（不写文件）
python scripts/qq_db_export.py --list-chats --since 2026-11-20

# 导出成官方格式 TXT
python scripts/qq_db_export.py --since 2026-11-25 --out "待办同步/QQ导出/qq-db-12-01.txt"

# 再解析成统一 JSON（和官方导出文件共用同一套解析器）
python scripts/fetch_qq_export.py --file "待办同步/QQ导出/qq-db-12-01.txt" \
    --since "2026-12-01T11:00:00+08:00" --out "待办同步/原始消息/qq-2026-12-01.json"
```

| `qq_db_export.py` 参数 | 作用 |
| --- | --- |
| `--since YYYY-MM-DD` | 起始**日期**（注意不是 ISO 时间），优先于 `--days` |
| `--days N` | 回溯 N 天，默认 3 |
| `--out` | 输出 TXT 路径 |
| `--list-chats` | 只列会话，不写文件 |
| `--key` | 直接给密钥，跳过 keys.json（也可用环境变量 `QQ_DB_KEY`） |
| `--config` | 指定 config.json |

密钥与路径都自动探测，也可显式配置：`qq_db_root`（nt_qq 目录）、`qq_key_cache`（keys.json 路径）。

### 已知坑

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `file is not a database` | 密钥过期（换设备/重装/大版本升级），或没跳过 1024 字节明文头 | 先确认已 `seek(1024)`；仍失败则重跑 `main.py key` |
| `no such table` | 密钥对了但头没剥干净，读到的是一堆随机字节 | 同上 |
| `near "xxx": syntax error` | 密钥里含单引号（如 `*:cfY'aBDKBw]F:G`） | `PRAGMA key='%s'` 前把 `'` 转义成 `''` |
| `1st ORDER BY term out of range` | `ORDER BY 40050` 被当成列序号 | 列名加双引号：`ORDER BY "40050"` |
| 少最近几分钟消息 | 没复制 `nt_msg.db-wal` | 复制成 `<body>.db-wal`，注意 WAL **不带** 1024 头 |
| 私聊 ID 变成 md5 串 | 私聊 `40021` 是 uid 不是 QQ 号 | 导出时用 `profile_info_v6` 换成 QQ 号写进「消息对象」 |
| `@我` 一直是 0 | `qq_self_names` 没配，或 @ 的是「@全体成员」 | 群昵称填进 `qq_self_names`；@全体成员不算针对个人的 @ |
| 表名读不到 / 表为空 | 读的是另一个账号的库 | 检查 `qq_db_root` 里的 QQ 号与密钥对应的账号一致 |

### 为什么不用 NapCat（协议端已死）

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

第三个障碍是版本。本机 QQ 是 **9.9.37-54395**，而 NapCat 最后版本 4.18.28 的 `napi2native.json` 偏移表里没有这个条目——启动即报「不支持当前QQ版本架构」。要给 9.9.37 补表得用 IDA / x64dbg 在 `QQNT.dll` 里手工定位 send/recv 函数的十六进制偏移。

**结论**：包下不到、版本不匹配、腾讯正在发律师函。**不要为了自动化去第三方网盘找包或降级 QQ**——包来源不可信，主号挂协议端有封号风险。**读本地库是替代方案，而且不需要协议端。**

### 官方导出仍可兜底

老版本 QQ 有「导出 → 文本文件(.txt)」选项，`fetch_qq_export.py --dir <目录>` 照样能读，和数据库通道共用解析器。

导出文件是固定三段式：

```
消息记录（此消息记录为文本格式，不支持重新导入）

================================================================
消息分组:我的群聊
================================================================
消息对象:泰国路灯项目群(884812345)
================================================================
2026-12-01 09:12:33 周经理(10001234)
小陈，泰国那批 150W 三模组的，客户又催了，明天中午前把 IES 发我
2026-12-01 09:15:02 我(10001)
好的王总，我今天下午出
```

解析规则：

| 元素 | 特征 | 处理 |
| --- | --- | --- |
| 分隔线 | 一行 10 个以上 `=` 或 `-` | 跳过 |
| 消息分组 | `消息分组:` / `消息分组：` 开头 | 记录当前分组名，用于推断群/私聊（含「群」→ group，含「好友/联系人」→ private） |
| 消息对象 | `消息对象:` / `消息对象：` 开头 | **新会话开始**。尾部 `(884812345)` 拆成 `raw_id` |
| 消息头 | `YYYY-MM-DD HH:MM:SS 发送人` | 新消息开始。日期必须合法（防正文里恰好长得像时间的行） |
| 其他行 | — | 追加到当前消息正文，支持多行 |

编码：QQ 在中文 Windows 上**可能写 GBK**。脚本按 `utf-16`（看 BOM）→ `utf-8-sig` → `utf-8` → `gb18030` 顺序试解码，全失败则用 `gb18030` + `replace` 保命。数据库直读出来的是 UTF-8，不涉及这个问题。

### 解析器参数（`fetch_qq_export.py`）

| 参数 | 作用 |
| --- | --- |
| `--dir` | 导出目录，省略则读 `config.json` 的 `qq_export_dir` |
| `--file` | 只解析单个文件（数据库通道用这个） |
| `--since` | 断点，**带时区的 ISO 时间** |
| `--hours` | 未给 `--since` 时回溯小时数，默认 48 |
| `--self-name` | 本人昵称，可多次给。内置还认「我/本人/自己」 |
| `--default-type` | 判不出群/私聊时的兜底，`auto`/`group`/`private`/`unknown` |
| `--list-chats` | 列会话清单 + 每会话的时间跨度 + 我发了几条 |
| `--strict-window` | 数据早于断点时返回退出码 4 |
| `--max-chats` | 限制输出会话数 |

退出码：`0` 正常 / `3` 没有可用导出文件 / `4` 数据过期（仅 `--strict-window`）。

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

**QQ 侧**：`recent_contact_v3_table` 有 63 个纯数字列名，没有任何公开文档说明哪个是免打扰位；猜错就是静默漏群。之前用 OneBot 时 `get_group_list` 也只返回群号/群名/成员数。所以同样不采信自动判定。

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
