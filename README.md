# qq-wechat-todo-sync

把散在 QQ 和微信里的通知、交办、截止日期，收拢成一份可执行的待办清单，写进滴答清单。

这是谁都能用的公开版本：里面的客户名、同事名、路径、账号 ID 全部换成了示例值。你 clone 下来之后按自己的情况改就行。

## 它做什么

```
QQ 官方导出 TXT ─┐                  ┌→ 新建任务（三查去重后写入滴答）
                 ├→ 统一 JSON → AI 判定
微信（wechat-cli）┘                  └→ 进度回填（对已有任务追加子任务）
                                              │
                                              ↓
                            ① 当前会话摘要（主通道）
                                              │ 降级
                            ② 滴答任务提醒（手机兜底）
                                              │ 可选加推
                            ③ Server酱 / PushPlus
```

核心是四件事：

1. **采集**——QQ 读客户端导出的 TXT，微信读本地库
2. **判定**——按规则分出「新待办 / 已完成 / 作废 / 纯通知 / 闲聊」，本人发的消息也算判定素材
3. **去重**——三查（未来 14 天未完成 / 近 14 天已完成 / 关键词搜全库），不重复建任务
4. **回填**——对已有任务追加子任务，记录「我做了什么、对方又提了什么」

## 为什么不自动轮询 QQ

原方案用 [NapCat](https://github.com/NapNeko/NapCatQQ)（OneBot 11 协议端）主动拉取。这条路已经断了，以下都是实测：

| 探测项 | 结果 |
| --- | --- |
| `GET /repos/NapNeko/NapCatQQ/releases` | `[]`，空数组 |
| `GET /repos/NapNeko/NapCatQQ/releases/latest` | `404` |
| 直连 `NapCat.Shell.zip` | 连不上 |
| npm 上的 `napcat` | 0 个可安装版本 |

时间线：2026-11-09 SnowLuma 收到腾讯律师函转私有 → 11-10 NapCat 宣布 Ending → 11-12 清空仓库（releases 与 tags 全下架）→ 11-14 社区 fork SnowCatQQ 归档。

另外 QQ 9.9.37 已经超出 NapCat 最后版本的偏移表范围，就算拿到包也会报「不支持当前QQ版本架构」。

读本地库也不行：`nt_msg.db` 是 SQLCipher 加密的（文件头被改成 `SQLite header 3`，但改回标准魔术字后仍报 `file is not a database`），口令 16 字节、每账号固定、无法离线推导。

**所以改走客户端原生导出**：零风险、不封号、官方功能。代价是需要手动导一次。

> 想自动轮询的话，另一条合规路径是 [QQ 开放平台](https://q.qq.com) 的官方机器人——但要群主把机器人拉进群，且全量收群消息需要权限审核。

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
│   ├── common_config.py        # 配置读取 + 免打扰策略（两个采集脚本共用）
│   ├── fetch_qq_export.py      # 解析 QQ 官方导出的 TXT
│   ├── fetch_wechat.py         # 读微信本地库
│   ├── push_wechat.py          # Server酱 / PushPlus 可选加推
│   └── bootstrap.py            # 从本仓库拉取/更新工具（见下）
└── tests/fixtures/             # 三个导出样本，含 GBK 编码的那个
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

### 2. 配 QQ 导出

QQ 9.9.30+ 原生支持导出：

> 侧边栏 → **更多** → **聊天记录管理** → **导出** → 选时间段和对象 → 存成 **文本文件(.txt)**

选「文本文件」而不是「备份文件(.bak)」——后者只能给 QQ 自己恢复，读不了。

把导出目录填进 `config.json` 的 `qq_export_dir`，脚本会递归扫所有 `.txt` 自动合并去重。

### 3. 配微信（可选）

```bash
pip install git+https://github.com/maomao3334/wechat-cli-plus.git
wechat-cli init        # Windows 需管理员权限，保持微信运行
```

### 4. 填配置

复制 `config.example.json` 为 `config.json`：

```json
{
  "qq_export_dir": "D:/QQ导出",
  "qq_self_names": ["你的QQ昵称"],
  "include_muted": true,
  "muted_chats": [],
  "sct_sendkey": "",
  "wechat_cli": ""
}
```

`include_muted: true` 是安全默认——统计全部会话，宁可多看不漏。要跳过噪声群就改 `false` 并把群名填进 `muted_chats`（长度 ≥3 的名称按子串匹配）。

### 5. 跑一次

```bash
cd ~/.workbuddy/skills/qq-wechat-todo-sync

# 先看看导出文件里有什么
python scripts/fetch_qq_export.py --list-chats --self-name "你的QQ昵称"

# 采集
python scripts/fetch_qq_export.py --since 2026-12-01T11:00:00+08:00 --out qq.json
python scripts/fetch_wechat.py --since 2026-12-01T11:00:00+08:00 --out wx.json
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

## 一个已知限制

解析器靠「行首是完整时间戳」切分消息：

```
2026-12-01 09:12:33 王建国(10001234)
正文第一行
正文第二行
```

如果有人恰好发了一条以 `2026-12-01 08:00:00` 开头的消息，它会被切分成两条。这是导出格式本身的歧义，没法完美区分。现实中极少见，且不丢内容，只是拆开。

## 许可

自己用，随便改。
