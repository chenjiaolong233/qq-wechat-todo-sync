# qq-wechat-todo-sync

把散在 QQ 和微信里的通知、交办、截止日期，收拢成一份可执行的待办清单，写进滴答清单。

这是谁都能用的公开版本：里面的客户名、同事名、路径、账号 ID 全部换成了示例值。你 clone 下来之后按自己的情况改就行。

## 它做什么

```
QQ NT 本地库（SQLCipher 解密）─┐      ┌→ 新建任务（三查去重后写入滴答）
                               ├→ 统一 JSON → AI 判定
微信（wechat-cli）─────────────┘      └→ 进度回填（对已有任务追加子任务）
                                              │
                                              ↓
                            ① 当前会话摘要（主通道）
                                              │ 降级
                            ② 滴答任务提醒（手机兜底）
                                              │ 可选加推
                            ③ Server酱 / PushPlus
```

核心是四件事：

1. **采集**——QQ 解密本地库直读消息，微信读本地库。两端都是全自动
2. **判定**——按规则分出「新待办 / 已完成 / 作废 / 纯通知 / 闲聊」，本人发的消息也算判定素材
3. **去重**——三查（未来 14 天未完成 / 近 14 天已完成 / 关键词搜全库），不重复建任务
4. **回填**——对已有任务追加子任务，记录「我做了什么、对方又提了什么」

## QQ 侧怎么拿数据

三条路都试过了，只有第三条走得通：

| 路线 | 结果 |
| --- | --- |
| [NapCat](https://github.com/NapNeko/NapCatQQ) 等协议端 | 生态已终止，且 QQ 9.9.37 超出其偏移表范围 |
| 客户端「导出聊天记录」 | **只有 `.bak` 加密备份包，没有文本选项**，读不了 |
| **直读 `nt_msg.db`（SQLCipher 本地解密）** | **可行**，本仓库采用 |

关于 NapCat 断供的实测证据：

| 探测项 | 结果 |
| --- | --- |
| `GET /repos/NapNeko/NapCatQQ/releases` | `[]`，空数组 |
| `GET /repos/NapNeko/NapCatQQ/releases/latest` | `404` |
| 直连 `NapCat.Shell.zip` | 连不上 |
| npm 上的 `napcat` | 0 个可安装版本 |

时间线：2026-11-09 SnowLuma 收到腾讯律师函转私有 → 11-10 NapCat 宣布 Ending → 11-12 清空仓库（releases 与 tags 全下架）→ 11-14 社区 fork SnowCatQQ 归档。

### 读本地库这条路

QQ NT 把消息落在 `nt_db/nt_msg.db`，它是 SQLCipher 加密库，但**前 1024 字节是明文头**，真正的加密库从 offset 1024 开始。参数固定：

| 项 | 值 |
| --- | --- |
| `HEADER_SIZE` | 1024 |
| `PAGE_SIZE` | 4096 |
| `kdf_iter` | 4000 |
| HMAC | `HMAC_SHA1` |

密钥从 QQ 进程内存里读一次（[qq-dump](https://github.com/miniyu157/qq-dump) 的 `get_keys.py` 做这件事），之后解密纯本地：**不联网、不注入 QQ 网络层、不碰账号登录态**。相比挂协议端（等于把登录态交给一台陌生服务器），暴露面小得多。

`qq_db_export.py` 负责把库里的消息渲染成和服务端官方 TXT **完全一样的格式**，于是 `fetch_qq_export.py` 一行不改就能读。

> 附带的好处：官方导出仍可兜底。老版本 QQ 有「导出文本文件」的话，`fetch_qq_export.py --dir <目录>` 照样能用，两条通道共用同一套解析器。

## 目录

```
.
├── SKILL.md                    # 执行流程、判定规则、报告模板
├── config.example.json         # 配置模板（复制成 config.json 再改）
├── references/
│   ├── chat-sources.md         # 两个采集源的格式、字段、已知坑
│   ├── dida-write.md           # 滴答清单字段规范、去重查询
│   ├── progress.md             # 进度回填机制（items 替换语义、台账、算法）
│   └── notify.md               # 送达优先级与摘要格式
├── scripts/
│   ├── common_config.py        # 配置读取 + 免打扰策略（各脚本共用）
│   ├── qq_db_export.py         # QQ NT 数据库 → 官方格式 TXT（SQLCipher 解密）
│   ├── qq_proto.py             # protobuf 线格式解析（拆 40800 消息体）
│   ├── fetch_qq_export.py      # TXT → 统一 JSON
│   ├── fetch_wechat.py         # 读微信本地库
│   ├── push_wechat.py          # Server酱 / PushPlus 可选加推
│   └── bootstrap.py            # 从本仓库拉取/更新工具（见下）
└── tests/
    ├── test_render.py          # 渲染规则与 TXT 格式契约自测（不碰 QQ）
    └── fixtures/               # 三个导出样本，含 GBK 编码的那个
```

## 快速开始

### 1. 拿脚本

```bash
git clone https://github.com/chenjiaolong233/qq-wechat-todo-sync.git
```

放到 WorkBuddy 的 skill 目录（Windows）：

```
%USERPROFILE%\.workbuddy\skills\qq-wechat-todo-sync\
```

### 2. 配 QQ（一次性）

```bash
pip install sqlcipher3                    # 自带 SQLCipher 4.20.0，有 CPython 3.13 wheel

git clone https://github.com/miniyu157/qq-dump
cd qq-dump
python main.py key -a <你的QQ号>           # QQ 要保持登录，取完就可以关
```

产物 `qq-dump/.cache/keys.json` 里是密钥，`qq_db_export.py` 会自动去常见位置找。也可以把路径写进 `config.json` 的 `qq_key_cache`。

> 密钥在换设备、重装、QQ 大版本升级后可能失效，表现是解密报 `file is not a database`——重跑一次 `main.py key` 即可。

### 3. 配微信（可选）

```bash
pip install git+https://github.com/maomao3334/wechat-cli-plus.git
wechat-cli init        # Windows 需管理员权限，保持微信运行
```

### 4. 填配置

复制 `config.example.json` 为 `config.json`：

```json
{
  "qq_db_root": "",
  "qq_key_cache": "",
  "qq_self_names": ["你的QQ群昵称"],
  "include_muted": true,
  "muted_chats": [],
  "sct_sendkey": "",
  "wechat_cli": ""
}
```

`qq_db_root` 和 `qq_key_cache` 留空就会自动探测（`~/Documents/Tencent Files/<QQ号>/nt_qq` 与 `~/qq-dump/.cache/keys.json`）。
`qq_self_names` 要填**群昵称**——别人 @ 你时写的就是它。

`include_muted: true` 是安全默认——统计全部会话，宁可多看不漏。要跳过噪声群就改 `false` 并把群名填进 `muted_chats`（长度 ≥3 的名称按子串匹配）。

### 5. 跑一次

```bash
cd ~/.workbuddy/skills/qq-wechat-todo-sync

# 先看看 QQ 里有哪些会话（不写文件）
python scripts/qq_db_export.py --list-chats --since 2026-11-25

# QQ：数据库 → TXT → JSON
python scripts/qq_db_export.py --since 2026-11-25 --out qq-db.txt
python scripts/fetch_qq_export.py --file qq-db.txt \
    --since 2026-12-01T11:00:00+08:00 --out qq.json

# 微信
python scripts/fetch_wechat.py --since 2026-12-01T11:00:00+08:00 --out wx.json

# 自测（不碰 QQ，只验渲染规则和格式契约）
python tests/test_render.py
```

剩下的判定、去重、写滴答、回填进度，按 `SKILL.md` 走。

## bootstrap.py：从本仓库更新工具

以后脚本有修复，不用重新 clone，直接拉：

```bash
python scripts/bootstrap.py --check           # 只比对，不写文件
python scripts/bootstrap.py --update          # 更新 scripts/ 和 config.example.json
python scripts/bootstrap.py --update --docs   # 连 SKILL.md 和 references/ 一起更新
```

几个设计取舍：

- **只走 `api.github.com`**。实测 `raw.githubusercontent.com` 和 `cdn.jsdelivr.net` 在某些网络下返回 000（连不上），只有 API 稳定。raw 和 jsDelivr 作为兜底保留。
- **默认不动文档**。你的 `SKILL.md` 和 `references/` 里可能有真实群名、项目 ID、本地路径，直接覆盖会冲掉。文档只在显式 `--docs` 时才更新，且更新前会备份。
- **先全部下载成功再落盘**，中途失败不会留下半新半旧的脚本。
- **覆盖前自动备份**到 `scripts/.backup/<时间戳>/`。
- 匿名访问 API 限 60 次/小时，够用；不够就设 `GITHUB_TOKEN` 环境变量。

## 两个已知限制

**① 解析器靠「行首是完整时间戳」切分消息**：

```
2026-12-01 09:12:33 王建国(10001234)
正文第一行
正文第二行
```

如果有人恰好发了一条以 `2026-12-01 08:00:00` 开头的消息，它会被切分成两条。这是文本格式本身的歧义，没法完美区分。现实中极少见，且不丢内容，只是拆开。

**② `@我` 只认文本里的昵称**：QQ 把「@某人」存成 `@昵称` 文本，所以 `qq_self_names` 必须和群里显示的昵称一致。另外「@全体成员」不算针对个人的 @，脚本不会把它当高优先级信号。

## 许可

自己用，随便改。
