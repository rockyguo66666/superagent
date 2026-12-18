---
name: superagent-bridges
description: "Use when SuperAgent's two A2A bridges misbehave or must be understood: role bridge 9901 (/lead-a, /risk, /claude, consultants, verifiers), executor bridge 9902 (/dsh, /codex, /opencode), 401s, busy locks, sandbox denials, readyz checks, isolated CLAUDE_CONFIG_DIR / CODEX_HOME profiles."
version: 1.0.0
author: SuperAgent
license: MIT
platforms: [macos]
metadata:
  hermes:
    tags: [superagent, a2a, bridge, sandbox, executors]
    related_skills: [superagent, superagent-install, superagent-task-protocol]
---

# SuperAgent 的两个 A2A 桥

两个桥都是 JSON-RPC 服务，只绑 loopback，Bearer 鉴权，agent card 与 `/{slug}/readyz`
公开只读。**同一个 slug 同时只跑一个任务**（并发请求返回 busy）。

## 角色桥（9901，`bridge/role_a2a.py`）

每个角色 = 一次 `claude -p` 子进程，按角色给独立 `CLAUDE_CONFIG_DIR` 子目录
（`<data>/role-agent/claude-config/<slug>`），模型路由继承 `~/.claude/settings.json`
的 `env` 块。

| slug | 用途 | 工具 |
|---|---|---|
| `lead-a/b/c` | 项目负责人：拆解、plan-subtasks、executor_request | Read,Grep,Glob |
| `strategy` / `qa` / `risk` | 三个部门：咨询 / 验收 / 权限风险裁定 | 只读（strategy 多 WebFetch/WebSearch） |
| `consultant-a/b/c` | 咨询官：对话式给方向（dispatchable=false） | Read,Grep,Glob |
| `verifier-a/b/c` | 核验员：对话式按标准核对 | Read,Grep,Glob |
| `claude` | 通用对话助手（职位对话默认绑它） | Read,Grep,Glob |
| `executor-a/b/c` | 项目内执行 Agent 的对话壳 | Read,Grep,Glob |

- 桥的超时（默认 1020s）必须 ≥ app 侧最长 `timeout_seconds`（900s）+ 余量（120s），
  否则桥会先杀掉付费 CLI、app 却还在等。
- 崩后重启：state 目录用非阻塞 flock，重复启动直接退出；会按 PID/PGID 清理遗留
  执行进程并把活动任务标失败（先校验启动时间与命令，防 PID 复用误杀）。
- `risk` 是 L2 权限批复入口：对话角色的 `permission_request` 先经它裁定，
  中高危才出权限卡（卡片 3 分钟倒计时，超时按不批准处理）。

## 执行者桥（9902，`bridge/cli_a2a.py`）

三个执行 Agent 各自一个 slug：`dsh` / `codex` / `opencode`。每任务：

1. 生成隔离运行时（CODEX_HOME / XDG 四件套 / DSH_HOME），复制用户配置但剥掉 MCP；
2. 在 `sandbox-exec` 座椅沙箱里跑 CLI（读默认允许但拒绝 `~/.ssh`、`~/.aws`、
   `~/.config/magpie`、`~/.claude`、bridge-token 等；写只允许工作区+私有运行时+/tmp）；
3. 网络默认 `loopback`：**只放行 `localhost:3425`（Magpie 网关）**；
   任务 metadata `network: open` 才放开（安全决定，需主人批准）；
4. 输出必须是一个 JSON：`status`（done/blocked/rejected/input_required）、summary、
   actions、files_changed、tests、blockers、question/reason。非 JSON 记 `invalid_output`。

工作区：`~/superagent-workspace/<slug>/`（每 slug 独立）。产物写成 `*-result.json` artifact。

## 鉴权与 401

桥从 `--token-file` 读 token；app 用 `[secrets].bridge_token` 发 Bearer。
两者不一致 = 所有调用 401。修复：`scripts/bootstrap.sh prepare`（会回填配置）。

## readyz 怎么看

```bash
curl -s http://127.0.0.1:9901/lead-a/readyz
# {"agent":"lead-a","ready":true,"checks":{"role":true},...}
curl -s http://127.0.0.1:9902/dsh/readyz
# checks: binary / workspace / runtime / sandbox / dsh_home
```

- `binary:false` → PATH 或 `~/.npm-global/bin` 里没有对应 CLI；
- `sandbox:false` → `sandbox-exec` 跑 `--version` 探针失败（读日志找 deny 项）；
- `dsh_home:false` → `~/.dsh` 不存在；
- codex/opencode 的 `*_config`/`*_auth` false → 用户侧没配对应提供方。

## 排错顺序

1. `scripts/bootstrap.sh verify`；
2. `tail ~/Library/Logs/superagent-role-bridge.err.log`（或 cli-bridge）；
3. `launchctl print gui/$(id -u)/com.superagent.role-bridge` 看 `state` / `last exit code`；
4. 还不行就把 `/readyz` 的 JSON 与日志尾部交给主人，不要重启或改沙箱规则。
