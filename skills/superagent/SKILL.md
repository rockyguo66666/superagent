---
name: superagent
description: "Use when the task is to install, start, verify or explain the SuperAgent multi-agent facility on this Mac — the local org console (127.0.0.1:7801) plus the role bridge (9901) and executor bridge (9902). Installing it here should provision the whole facility; no step outside scripts/bootstrap.sh or backend/app/install.py is allowed."
version: 1.0.0
author: SuperAgent
license: MIT
platforms: [macos]
metadata:
  hermes:
    tags: [superagent, multi-agent, install, orchestration, a2a]
    related_skills: [superagent-install, superagent-bridges, superagent-config, superagent-task-protocol]
---

# SuperAgent（根技能，只装给 CEO 智能体）

SuperAgent 是一台机器上的完整多智能体设施：

| 组件 | 端口 | 作用 |
|---|---|---|
| App（FastAPI + React） | 7801 | 组织图、任务派发、职位对话、权限卡、SSE |
| 角色桥 role_a2a.py | 9901 | 16 个只读 Claude Code 角色（部门/负责人/岗位） |
| 执行者桥 cli_a2a.py | 9902 | dsh / codex / opencode 三个执行 Agent（沙箱内） |

数据落 `~/Library/Application Support/Superagent/`（app.db、artifacts、bridge-token）；
配置是 `~/.config/superagent/config.toml`。全部只绑 loopback。

**本技能的全部命令都在仓库里，不要自己发明安装步骤。**
REPO = 本仓库根目录（含 `scripts/bootstrap.sh` 的那个目录）。

## 安装（新机器，从零到可用）

按顺序执行，前一步失败就停下报告，不要跳过：

```bash
$REPO/scripts/bootstrap.sh check      # 只读：缺什么外部依赖（macOS / py3.12 / uv / node / claude / dsh|codex|opencode）
$REPO/scripts/bootstrap.sh prepare    # 生成 bridge-token 与 config.toml（0600，幂等）
$REPO/scripts/bootstrap.sh build      # backend/.venv + frontend/node_modules + 前端构建
$REPO/scripts/bootstrap.sh render     # 渲染 deploy/*.plist（本机绝对路径）
$REPO/scripts/bootstrap.sh services install --yes   # 装三个 launchd 服务——必须先得到机器主人批准
$REPO/scripts/bootstrap.sh verify     # 只读探活：app + 两个桥 + 各 readyz
```

- `services install` 是系统配置变更（写 `~/Library/LaunchAgents` 并 `launchctl bootstrap`）：
  **先用 dialog 请示机器主人，拿到明确同意后**才能加 `--yes`。没有同意就不装服务，
  可先用 `make run` 前台跑 backend 让 app 可用。
- `verify` 出现 `ok: false`：按 `superagent-bridges` 技能排错，不要重启或改配置。

## 缺件时的降级（如实声明，不许假装成功）

| 缺什么 | 后果 | 怎么说 |
|---|---|---|
| `claude` CLI | 9901 全部角色不可用 | 「只有 app + CEO，部门/项目/岗位智能体不可用」 |
| `dsh`/`codex`/`opencode` | 9902 只服务实际已有的 | 从 config 删掉缺的节点，或声明哪个执行池为空 |
| Magpie 网关 :3425 | 执行器沙箱只放行这一条出口，接不上模型 | 「执行 Agent 无模型出口，需配 magpie 或改 network=open（安全决定，需主人批准）」 |
| Hermes 9900 | CEO 无法通过 A2A 接活 | 把 CEO endpoint 改指 `http://127.0.0.1:9901/claude` |

## 首启清单（verify 全绿之后）

1. 浏览器打开 `http://127.0.0.1:7801/`：组织图应有 19 个节点（老板、CEO、四部门、
   三负责人、六个对话岗位、三个应用池），23 条边。
2. 给项目建立项书（goal / reason / kpi / acceptance_criteria）——没有立项书，
   派给执行 Agent 的任务会被 `mandate_required` 拒绝。
3. 需要新执行 Agent 时走 `POST /api/projects/{id}/executors`（动态创建），不要手改库。

## 给其它智能体装技能

本仓库 `skills/` 下的四份分技能（superagent-install / superagent-bridges /
superagent-config / superagent-task-protocol）按宿主放到对应目录：

- Hermes：`~/.hermes/skills/`
- Claude Code：`~/.claude/skills/`
- Codex / Gemini 等共用：`~/.agents/skills/`

执行 Agent 只需要 `superagent-task-protocol`（接活契约）。其余只给 CEO 与运维者。

## 红线

- 任何时候不打印、不写入消息：`api_token`、`bridge-token`、`MAGPIE_GATEWAY_KEY`。
- 不手改 `app.db`、不手写 `config.toml` 里的 token；一切走 `install.py prepare`。
- 装/卸 launchd、装系统软件、改 `network=open` 都要先经机器主人批准。
