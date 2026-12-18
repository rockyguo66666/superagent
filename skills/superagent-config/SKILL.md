---
name: superagent-config
description: "Use when editing or explaining ~/.config/superagent/config.toml for SuperAgent: agents and edges, departments vs positions, projects and leads, executor pool, [secrets] and auth_ref, permissions deadline, task_shards, model whitelists. Covers the full default org shipped in backend/config.example.toml."
version: 1.0.0
author: SuperAgent
license: MIT
platforms: [macos]
metadata:
  hermes:
    tags: [superagent, config, org, toml, agents]
    related_skills: [superagent, superagent-install, superagent-bridges]
---

# SuperAgent 配置说明

文件：`~/.config/superagent/config.toml`（0600）。每次后端启动读取；agents/edges
每次启动 seed 进 SQLite（动态创建的 agent 不会被覆盖）。

## 五个块

| 块 | 内容 |
|---|---|
| `[server]` | `host`（必须 loopback）/ `port` / `api_token` |
| `[storage]` | `data_dir`（默认 `~/Library/Application Support/Superagent`）、可选 `task_shards`、`shard_dir` |
| `[permissions]` | `deadline_seconds`（权限卡时限，默认 180，0=关闭） |
| `[[agents]]` | 组织节点 |
| `[[edges]]` | 组织边 |
| `[secrets]` | 凭证键值表，只经 `auth_ref` 间接使用；`bridge_token` 由 prepare 回填 |

## agent 字段

- 必填：`id`、`name`、`kind`（`human`/`agent`/`group`）、`protocol`（`none`/`a2a`）。
- `endpoint`：只有 `kind=agent` + `protocol=a2a` + 有 endpoint 才能派发。
- `auth_type=bearer` + `auth_ref="bridge_token"`：调 9901/9902 的桥必须这样写。
- `parent_id`：组织图层级。`is_position`（默认 true）决定是否画进组织图；
  `position = false` 只进可绑定清单。
- `bindable`：能在职位对话里被选为负责智能体。
- `default_agent`：该职位对话默认绑谁（职位自己不一定是可对话的 Claude）。
- `chattable = false`：部门标记——侧栏只当标题，不可对话。
- `dispatchable = false`：只对话、不接派活（咨询官/核验员）。
- `fixed = true`：不能换绑智能体。
- `entry = "approvals"`：仅部门，声明它是 L2 权限批复入口（危险评定部）。
- `models`：模型白名单；空 = 固定模型、请求里带 model 会被拒。
- `timeout_seconds`：app 等该 agent 的上限（桥的超时须更长）。

## 默认组织（19 节点 / 23 边，见 `backend/config.example.toml`）

```
boss(human)
 └ hermes(CEO, 默认 9900 外部 Hermes；可改指 9901/claude)
    ├ admin(项目标题, chattable=false)
    │   ├ lead-a ─ dsh
    │   ├ lead-b ─ codex
    │   └ lead-c ─ opencode
    ├ strategy(战略咨询部) ─ consultant-a/b/c
    ├ qa(质量保障部) ─ verifier-a/b/c
    └ risk(危险评定部, entry=approvals)
claude(9901/claude, position=false, bindable)
```

lead-N 在启动时自动生成项目 `project-N`。部门之间的实线边 = 负责人送审/咨询/风险裁定。

## 常见改动

- **没有 Hermes**：把 `hermes.endpoint` 改成 `http://127.0.0.1:9901/claude`，
  `auth_type`/`auth_ref` 改成 bearer/bridge_token。
- **少一个执行 CLI**：删掉对应池节点（`dsh|codex|opencode`）及其 `lead-N → X` 边。
- **多一个项目**：复制 lead-X 三件套（lead / consultant / verifier）按字母往后排，
  `seed_projects` 会为新 lead 建项目。
- **打开物理隔离**：`[storage] task_shards = true`；现有任务会在启动时搬到
  `data_dir/shards/<lead>.db`（先写后删，幂等）。

## 不要做的事

- 不要手工填 `bridge_token` 或 `api_token`（用 `scripts/bootstrap.sh prepare`）。
- 不要把 `host` 改成非 loopback（启动直接失败，这是安全边界）。
- 不要在 `[secrets]` 里放会被打印的东西；token 从不进 DB、日志、API 响应。
