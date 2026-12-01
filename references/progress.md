# 进度回填：把「做了什么」写回任务的子任务

新建任务只是开始。真正有用的是**每次运行时回头看一眼上一条任务进展到哪了**，把增量记进它的子任务里。

## 实测过的接口行为（2026-12-01，滴答 MCP）

| 验证项 | 结果 |
| --- | --- |
| `update_task` 传 `items` | **整体替换**，不是追加。只传新条目会把历史条目全部清空 |
| 回写时带上原条目的 `id` 与 `status` | 状态保留，不会重置 |
| 回写时漏掉 `id` | 视为新条目，`status` 归 0，历史勾选丢失 |
| `progress` 传整数 | 生效，0–100 |
| `progress` 传 `null` | **重置为 0**。不想改就别传这个字段 |
| `create_task` 传 `parentId` | 支持原生子任务（`parentId` 会回填） |
| `kind: CHECKLIST` 的正文位置 | `content` **不显示**，要写在 `desc` |

## 为什么用清单项，不用原生子任务

两种都能写进度，选 `items`（清单项）：

| | 清单项 `items` | 原生子任务 `parentId` |
| --- | --- | --- |
| 进度可见性 | 任务卡片直接显示 `2/5` 与进度条 | 要点进子任务列表才看到 |
| 任务列表污染 | 无，仍是 1 条任务 | 10 条进度 = 10 个任务 |
| 来源可挂载 | 标题里带来源摘要，够用 | 要单独写 content |
| 一致性 | 一条 `update_task` 写完 | 每条都要 `create_task` / `complete_task` |

原生子任务留给「把一件事拆成可并行的执行步骤」；**进度日志用清单项**。

## 任务台账（关键设计）

光有消息没法回填——必须知道「这条滴答任务是哪条聊天产生的」。台账就是这个映射，存在工作区：

`待办同步/任务台账.json`

```json
{
  "version": 1,
  "tasks": [
    {
      "task_id": "6b0ed1f6e4b01b8a8ab30dbb",
      "project_id": "[工作项目ID]",
      "title": "跟进B公司李工交透镜模型+报告",
      "platform": "微信",
      "chat_name": "示例透镜&示例照明",
      "assigner": "李工",
      "keywords": ["透镜", "模型", "报告", "模拟", "B公司"],
      "created_at": "2026-12-01T21:00:00+08:00",
      "last_progress_at": "2026-12-02T11:00:00+08:00",
      "status": 0,
      "item_count": 2
    }
  ]
}
```

| 字段 | 用途 |
| --- | --- |
| `task_id` / `project_id` | 回填时必须两个都给，`update_task` 缺 `projectId` 会路由错 |
| `platform` + `chat_name` | 只在同平台同会话里找增量，避免同名群/同名主题串台 |
| `assigner` | 谁交办的，判断「对方新要求」时优先看这个人 |
| `keywords` | 3–6 个核心词，用于消息匹配。太少会误命中，太多会漏 |
| `last_progress_at` | 上次回填到的时刻，只处理这之后的增量 |
| `status` | 0 进行中 / 2 已完成 / -1 已作废。已完成的从扫描集合里剔除 |
| `item_count` | 上次写完后的条目数，用于校验回写没把历史冲掉 |

台账是**追加式**的：任务完成后保留记录，便于回溯「这条任务当初怎么来的、中间发生了什么」，不要删。

## 每次运行的回填流程

```
读台账 → 过滤出 status==0 → 逐个任务：
  ① get_task_by_id  ← 拿现有 items（id + status）、progress、status
  ② 任务已 status==2 → 台账标 2，跳过
  ③ 在本次窗口的消息里按 platform+chat_name+keywords 找增量
  ④ 分三类归入条目 / 或判定无增量
  ⑤ 全量回写 items（旧条目带 id 原样带回 + 新条目追加）+ 算 progress
  ⑥ 更新台账 last_progress_at、item_count
```

### 第 ③ 步：怎么算「相关消息」

三个条件同时满足才算与该任务相关：

1. 同平台、同会话（`platform` + `chat_name`，私聊则比对对方名）
2. 命中至少一个 `keywords`
3. 时间在本轮窗口内，且晚于 `last_progress_at`

同一任务命中多条时，**按时间顺序逐条建条目**，不要合并成一条——合并后看不出进展节奏。

### 第 ④ 步：三类增量

| 类型 | 判定信号 | 条目状态 |
| --- | --- | --- |
| **我的动作** | 发送人是本人（微信 `sender: me` / QQ 导出 `is_self: true`），且含 `已发` `已做` `搞定了` `发你` `安排` `测完` `改好` | `status: 1`（做完的） |
| **对方新要求** | 发送人非本人，且含 `再` `还要` `补一份` `改成` `另外` `尽快` `顺便` `别忘了` | `status: 0`（待办的） |
| **对方进展/回应** | 发送人非本人，且含 `已发` `已安排` `好的` `收到` `在处理` `明天给你` | `status: 0`，标题标「待确认」 |

**无相关消息 → 不写任何条目**。不要写「12-02 无进展」这种条目，跑一个月就积 60 条垃圾。

### 第 ⑤ 步：回写（最容易出错的一步）

```python
existing = task["items"] or []
new_items = [
    {
        "id": it["id"],                 # 必须带，否则状态重置
        "title": it["title"],
        "status": it["status"],         # 必须带，否则勾选丢失
        "sortOrder": it.get("sortOrder", i + 1),
    }
    for i, it in enumerate(existing)
]
new_items += [
    {"title": f"{mmdd} {hh:mm} · 我：已把灯板图发李工", "status": 1, "sortOrder": len(new_items) + 1},
    {"title": f"{mmdd} {hh:mm} · 李工：补一份透镜对比报告", "status": 0, "sortOrder": len(new_items) + 2},
]
progress = round(sum(1 for it in new_items if it["status"] == 1) / len(new_items) * 100)

update_task(task_id, {
    "projectId": project_id,
    "items": new_items,
    "progress": progress,
})
```

### 条目标题格式

```
MM-DD HH:MM · 谁：干了什么
```

- `12-02 11:05 · 我：已把261132灯板图发李工`
- `12-02 14:20 · 李工：补一份透镜对比报告`
- `12-02 09:10 · 赵主管：要求周五前出结论`

约束：单条 30 字内；「谁」写显示名，本人写「我」；不带表情符号；**不改写事实**（「发了图」不要写成「已沟通协调」）。

### progress 怎么算

`progress = 已完成条目 / 总条目 × 100`，四舍五入取整。

全部条目都完成但任务本身还没关 → `progress` 给 90，不要给 100。100 留给真正 `complete_task` 的那次。

## 常见坑

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| `items` 只传新增条目 | 历史进度全被清空 | 先 `get_task_by_id` 读全量，再全量回写 |
| 回写漏 `id` | 勾选状态全归 0 | 旧条目必须原样带上 `id` 与 `status` |
| 传了 `progress: null` | 进度被重置为 0 | 不想改就不传该字段 |
| `kind: CHECKLIST` 把来源写进 `content` | 滴答里看不到来源 | 写 `desc` |
| 每个任务都建条目，哪怕没动静 | 条目爆炸，进度被稀释 | 无增量就不写 |
| 只扫对方消息，不看自己发的 | 把已做的事当成没做，进度永远 0 | 本人消息是一等信号 |
| 台账不记 `project_id` | `update_task` 路由错项目 | 台账里两个 id 都存 |
| 任务已完成还继续回填 | 往关闭的任务里塞条目 | `get_task_by_id` 先看 `status` |
