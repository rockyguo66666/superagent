---
name: superagent-task-protocol
description: "Use when acting as an agent inside SuperAgent: taking a dispatched task, replying to a position, asking for permission, returning the result JSON, or reporting blocked/input_required. This is the contract every executor and role agent follows — install it on any agent that receives SuperAgent work (executors, CEO, departments)."
version: 1.0.0
author: SuperAgent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [superagent, a2a, task, protocol, executor, permission]
    related_skills: [superagent, superagent-bridges]
---

# SuperAgent 任务契约（接活方必读）

你是 SuperAgent 的某个 agent（执行 Agent、CEO、部门、负责人或对话岗位）。
任务通过 A2A 派给你；你只负责把这一次任务处理好并返回结构化结果。

## 两种活

1. **任务（task）**：有状态机，派发 → 执行 → 结果作为 artifact 回传。
2. **职位对话（position chat）**：对话式，一问一答，可以续上一轮（桥按 contextId 自动 resume）。

## 任务状态机

`queued → working → completed | failed | canceled | input_required`，本地还有
`paused`（可继续/放弃）。app 侧串行派发；同一 slug 的桥同时只跑一个任务。

## 执行 Agent的结果 JSON（必须严格遵守）

只输出**一个 JSON 对象**，不要 Markdown 围栏：

```json
{
  "status": "done | blocked | rejected | input_required",
  "summary": "中文摘要",
  "actions": ["关键动作"],
  "files_changed": ["路径"],
  "tests": ["跑过的测试"],
  "blockers": ["阻塞项"],
  "question": "仅 status=input_required 时填",
  "reason": "仅 status=rejected/blocked 时填"
}
```

规则：能完成就完成；缺信息用 `input_required` 并写 `question`；超出工作区边界用
`rejected`；失败用 `blocked`。非 JSON 或字段不合契约 = `invalid_output`，原始输出留存。

## 边界（执行 Agent）

- 只在你的工作区（`~/superagent-workspace/<slug>/`）读写；不要碰工作区外的路径。
- 沙箱默认只放行 `localhost:3425`（模型网关）；要外网需派发者在任务 metadata 写
  `network: open`，那是安全决定，不自己放开。
- 不能提权、不能读别人的凭证（`~/.ssh`、`~/.aws`、bridge-token 等都被 deny）。

## 立项书门槛

派给执行 Agent 的任务必须属于一个已建立项书的项目（goal / reason / kpi /
acceptance_criteria 四项齐全），否则 app 直接拒绝（`mandate_required`）。
你收到任务即代表门槛已过，不要再自己要求立项书。

## 权限请求（对话岗位）

只读做不到的操作（改文件、联网、花钱、提权）不要偷做，在结构化输出里填
`permission_request`（要什么、为什么、风险）。app 会先交危险评定部裁定：
低危自动批准；中高危变成权限卡给老板，3 分钟不批按不批准处理，以「[超时未批]」
回到你的对话，要求替代方案。你永远不直接执行被拒的操作。

## 回复格式

- 语言：中文。
- 结构化角色（负责人/部门/核验员）按各自 JSON Schema 输出，`summary` 写完整回复。
- 对话岗位：正常说话即可，但需要权限时附上 `permission_request`。

## 不该做的事

- 不重新拆解或转派别人给你的任务（拆解是负责人的事）。
- 不假装做过；没有证据的「完成」会被核验员和老板打回。
- 不在回复里贴 token、密钥、本机私有路径之外的凭证。
