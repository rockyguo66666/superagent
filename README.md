# SuperAgent（本地多智能体控制台）

SuperAgent 是一个只在本机运行的 Web App：用组织图管理「老板 + 智能体」，把任务通过
A2A 协议派发给智能体，用 SSE 实时刷新任务状态，数据落在本地 SQLite。后端 FastAPI
监听 `127.0.0.1:7801`，同时托管构建好的 React 前端。

- 组织图：配置里的 agents / edges 会 seed 到 SQLite，可对 A2A 智能体做连通性发现。
  前端按 `parent_id` 和组织边推导层数（精简组织为决策/职能/项目/执行四层；完整 v9
  还会出现部门层与数据层）；`kind="group"` 的组件节点（看板、数据、×N 容器）以虚线框呈现，
  不可派发。同层调用画上方弧线，跨层调用画虚线，强调边用主题色；节点较多时组织图
  横向滚动，保持 100% 字号。
- 任务：创建、串行派发、follow-up、暂停、继续、放弃、取消、重启恢复；状态机为
  `queued → working → completed / failed / canceled / input_required`，另有本地的
  `paused`（可继续或放弃）。
- 实时：`GET /api/events` 提供 SSE，前端自动重连。
- 产物：智能体返回的 artifact 存在任务目录；外部 `fileWithUri` 只记录 URL，不代抓。

## 目录结构

```
superagent-app/
  backend/            FastAPI 应用、SQLite、A2A 客户端、pytest
  frontend/           React + Vite 源码；构建产物在 frontend/dist
  bridge/             角色桥（9901）与执行者桥（9902）
  deploy/             launchd plist 模板（安装时由 app.install 渲染）
  scripts/            bootstrap.sh 一键安装入口
  skills/             给智能体装的功能说明书（superagent 根技能 + 4 份分技能）
  Makefile            常用命令
  README.md           本文件
```

## 环境要求

- macOS（`sandbox-exec` 座椅沙箱与 launchd 是硬依赖）
- Python 3.12+（用 [uv](https://docs.astral.sh/uv/) 创建项目内 venv）
- Node.js 24 / npm 11（构建/测试前端；Vite 7 最低要求 Node 20.19+ / 22.12+）
- 角色桥需要 `claude` CLI（在 `PATH` 或 `~/.npm-global/bin`）；
  执行者桥需要 `dsh` / `codex` / `opencode` 中至少一个（缺谁就少谁）
- 可选：本机 Hermes（A2A peer，默认 `http://127.0.0.1:9900`）；
  没有它可以把 CEO 的 endpoint 改指角色桥
- 可选：Magpie 网关（执行器沙箱只放行 `localhost:3425` 一条出口）

## 一键安装（新机器从零开始）

```bash
scripts/bootstrap.sh check     # 只读：报告缺哪些外部依赖
scripts/bootstrap.sh prepare   # 生成 bridge-token 与 config.toml（均 0600）
scripts/bootstrap.sh build     # 装依赖（backend/.venv + frontend/node_modules）并构建前端
scripts/bootstrap.sh render    # 渲染 deploy/ 下的三个 launchd plist
scripts/bootstrap.sh verify    # 只读：探活 app 与两个桥（服务起来之后跑）
```

`bridge-token` 由 `prepare` 生成并回填到配置的 `[secrets].bridge_token`，
app 与两个桥必须用同一个值，否则调用一律 401。装成登录自启：

```bash
scripts/bootstrap.sh services install --yes   # 系统配置变更，需机器主人批准
```

（等价 `make bootstrap` / `make install`。）

## 配置 `~/.config/superagent/config.toml`

首次安装时 `scripts/bootstrap.sh prepare`（或首次启动后端）会把
`backend/config.example.toml` 复制过去：生成 `server.api_token` 与
`<data_dir>/bridge-token`，把 `[secrets].bridge_token` 回填为同一值，文件权限 `0600`。
后端每次启动都会读取它；`api_token` 为空时会重新生成并写回（仍是 `0600`）。

样例配置就是完整组织（19 个节点 / 23 条边）：老板、CEO、四个部门
（项目 / 战略咨询部 / 质量保障部 / 危险评定部）、三个项目负责人及其咨询官与核验员、
执行 Agent 应用池（DSH / Codex / OpenCode）。全部端点默认指向
`127.0.0.1` 上的角色桥与执行者桥；不想要哪个节点（例如没装某个 CLI）直接删掉对应块。

配置分五块：

```toml
[server]
host = "127.0.0.1"        # 只允许 loopback（127.0.0.1 / localhost / ::1），否则启动失败
port = 7801
api_token = ""            # 首次运行自动生成；不要提交真实 token

[storage]
# 数据库为 <data_dir>/app.db，产物在 <data_dir>/artifacts/
data_dir = "~/Library/Application Support/Superagent"

[[agents]]
id = "boss"
name = "老板"
kind = "human"            # human / agent / group（group = 只看不派发）
protocol = "none"         # none / a2a
auth_type = "none"

[[agents]]
id = "hermes"
name = "Hermes"
kind = "agent"
protocol = "a2a"
endpoint = "http://127.0.0.1:9900"
auth_type = "none"        # 可选 auth_ref 指向 [secrets] 里的键
timeout_seconds = 300

[[edges]]
from = "boss"
to = "hermes"
label = "派发"
variant = "solid"

[secrets]
# 由 `scripts/bootstrap.sh prepare` 生成并回填；两个 A2A 桥读同一个值
bridge_token = ""
```

字段说明：

- `[server]`：监听地址、端口、API token；`host` 必须是 loopback。
- `[storage]`：数据目录，支持 `~`。SQLite 使用 WAL。
- `[[agents]]`：必填 `id`、`name`、`kind`、`protocol`；可选 `endpoint`、`auth_type`、
  `auth_ref`、`parent_id`、`timeout_seconds`（默认 300 秒）、`position`（默认 `true`）、
  `bindable`（默认 `false`）、`default_agent`。`kind` 为 `human` / `agent` /
  `group`：只有 `agent` + `a2a` + `endpoint` 能被派发；`group` 用于看板、数据、×N 容器
  等结构节点，只参与组织图与组织关系。
  `position = false` 的智能体只进「可绑定智能体清单」，不出现在组织图与职位列表；
  `bindable = true` 让它出现在职位对话的负责智能体下拉框；`default_agent` 指定该职位
  对话的默认智能体（缺省为自身）；`chat_leads`（字符串数组，缺省为空）把该职位的对话
  按项目负责人拆成多条，各自独立 `contextId`；`models`（字符串数组，缺省为空）是
  该智能体的模型白名单，空表示模型固定、不能指定。
- `[[edges]]`：必填 `from`、`to`、`label`；可选 `variant`（默认 `solid`）。
- `[secrets]`：可选的键值表，只通过 `auth_ref` 间接使用。

## 运行

```bash
make build   # 构建前端，产出 frontend/dist/index.html
make run     # 前台启动后端（阻塞），访问 http://127.0.0.1:7801
```

`make run` 等价于：

```bash
cd backend && .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 7801
```

FastAPI 会托管 `frontend/dist`；如果还没构建，`GET /` 只返回一个占位页。

开发模式（后端在后台、Vite 在前台；退出时自动 kill 后端）：

```bash
make dev
```

Vite 开发服务器把 `/api` 与 `/session` 代理到 `127.0.0.1:7801`，并把 `Origin`
重写为后端 origin，以满足 cookie 变更请求的 Origin 校验。

测试：

```bash
make test    # 后端 cd backend && .venv/bin/pytest -q；前端 cd frontend && npm test
```

## 用 Bearer token 调 API

除 `GET /` 和 `GET /session` 外，所有 `/api/*` 都要认证。命令行推荐用 Bearer：

```bash
TOKEN=$(backend/.venv/bin/python - <<'PY'
import tomllib, pathlib
p = pathlib.Path.home() / ".config/superagent/config.toml"
print(tomllib.loads(p.read_text())["server"]["api_token"])
PY
)

curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:7801/api/healthz
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:7801/api/org
curl -s -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"title":"ping","description":"只回复 pong","assignee_id":"hermes"}' \
  http://127.0.0.1:7801/api/tasks
```

浏览器打开 `http://127.0.0.1:7801/` 会种下 `sa_session`（HttpOnly、SameSite=Strict）。
用 cookie 认证的 POST/PUT/PATCH/DELETE 必须带精确的
`Origin: http://127.0.0.1:7801`；Bearer 请求不受 Origin 限制。

常用端点：`/api/healthz`、`/api/system`、`/api/org`、`/api/agents`、
`/api/agents/{id}/discover`、`/api/tasks`（GET/POST）、`/api/tasks/{id}`、
`/api/tasks/{id}/messages`、`/api/tasks/{id}/cancel`、
`/api/tasks/{id}/pause`、`/api/tasks/{id}/resume`、`/api/tasks/{id}/abandon`、
`/api/tasks/{id}/subtasks`、`/api/tasks/{id}/plan-subtasks`、
`/api/tasks/{id}/artifacts/{artifact_id}`、`/api/positions`、
`/api/position-agents`、`/api/positions/{id}`、`/api/positions/{id}/messages`、
`/api/positions/{id}/agent`（PATCH）、`/api/events`。

## 指挥台（L1/L2/L3）

浏览器默认进入「指挥台」，保留浅色主题。侧栏主导航为「指挥台 / 项目 /
权限批复 / 智能体应用连接」（独立「组织」页已移除，组织图只保留在指挥台；
侧栏不再有独立的「任务」入口——新建任务与任务详情工作台改从指挥台 L3 段头
的「任务工作台」按钮进入，点任务行仍直接打开该任务详情）：

- **项目**：从上到下的卡片列表，一张卡一个具体项目（配置里的每个项目负责人
  自动成组：负责人 + 同字母咨询官 + 同字母核验员 + 负责人名下的执行 Agent）。
  卡片显示团队、进行中/暂停/已结束/总任务数，以及状态徽标「进行」或「停止」。
  点击卡片上的成员名字打开该职位的对话页（对话页有「返回项目」回到卡片列表）；
  卡片上的「展开 …」打开设置面板，可逐个职位选择「默认」或某个智能体应用，
  也可以填名称与职责直接「新建执行 Agent」。
  两个交互按钮同步操作项目内任务：**暂停**（暂停项目内所有可暂停任务，卡片变「继续」）、
  **取消**（放弃项目内所有非终态任务并标记项目已取消，卡片变「重新开始」）。
  重新开始只把项目置回进行，已放弃的任务不复活。暂停/取消的项目，其排队任务
  不会被调度器取走（`dispatch_once` 沿 `parent_id` 上溯跳过）。接口：
  `GET /api/projects`、`POST /api/projects/{id}/pause|resume|cancel|restart`
  （cancel 返回 202，因为它要走远端取消）。状态落在 `projects` 表，重新播种组织不会丢。
- **立项书（goal / reason / kpi / acceptance_criteria）**：项目开工前必须先立项——
  四项分别是目标、原因、KPI、验收标准，缺任何一项都算**待立项**（卡片上显示黄色「待立项」徽标）。
  待立项的项目由调度器在 `dispatch_once` 里拦截：
  - 派给负责人或上层（CEO）的任务不开工，转为 `input_required`，并带一条追问
    （列明四件事、网页卡片和 `PATCH /api/projects/{id}/mandate` 两个填入口，以及
    「目标：… 原因：… KPI：… 验收标准：…」四行回复格式）；填好后回复该任务即继续。
    在任务回复里按四行写立项书时，后端解析并写入项目（缺行会 400 `mandate_incomplete`，
    并回到任务里提示格式）。
  - 派给执行 Agent 的任务直接 `failed`（错误 `mandate_required`）——没有验收标准就没有
    「算做完」的定义，执行 Agent 的活不开始。
  - 接口：`PATCH /api/projects/{id}/mandate`（四项都必填，空白或超 2000 字的项返回 400
    `invalid_mandate`），`GET /api/projects` 的每个项目带四项原文与 `mandated` 布尔。
    立项书落在 `projects` 表（迁移 `010_project_mandate.sql`），`seed_projects` 只更新
    负责人与名字，立项书不会被重新播种冲掉。网页项目卡片的设置面板里有「立项书」表单，
    四项填齐才能点「保存立项书」。
- **项目卡片可点开**：卡片上的「展开」按钮打开设置面板，负责人、咨询官、核验员、
  执行 Agent 各有一排**应用卡片**，用来设置该职位对话使用哪个智能体应用。
  每排第一张是**默认**卡片，点它让职位回到配置的默认应用；其余卡片是
  `/api/position-agents` 里的可绑定应用，当前绑定高亮（`aria-pressed`）。
  接口是 `PATCH /api/positions/{id}/agent`：`{agent_id}` 指定具体应用，
  `{use_default: true}` 回到默认。`PositionOut` 带 `use_default` 与
  `default_agent_id`，前端据此显示当前状态。
- **执行 Agent**：执行 Agent 是接任务的职位。项目负责人可以在自己的对话里
  申请新建执行 Agent（结构化字段 `executor_request`，非结构化 peer 用
  `[SUPERAGENT-EXECUTOR] {json}` 行）。后端把它落成一个可派发的职位
  （`parent_id` 指向该负责人，`dynamic=1`），有独立对话、出现在项目卡片和组织图，
  **任务派给执行 Agent，实际由它绑定的应用执行**：调度器把 assignee 解析到
  `position_bindings.agent_id`（默认是负责人名下的应用池成员，如 `dsh`），
  endpoint 也随之取应用自己的；任务记录里 assignee 仍是执行 Agent。
  取消、续跑、重启回收同样走绑定应用。只有项目负责人的申请会生效。也可直接
  `POST /api/projects/{id}/executors`（name / purpose）创建。执行 Agent 不进
  `/api/assignable-agents`（那是给「直接派给应用」用的），但 API 和桥可以按 id
  或名字派给它们；负责人的计划里 `assignee_hint` 就写执行 Agent 的名字。

- **组织图**（指挥台内嵌，唯一一处）：按 `parent_id` + 组织边分层，显示实际层数与
  调用渠道；组件节点（看板、数据、项目/执行者容器）不可点击、不可派发，只用于表达
  结构。项目层由前端按 `projects` 生成具体项目节点（`project:<lead>`，「项目 A/B/C」），
  团队成员挂在项目节点下。只画正在运行的项目（`active` 且 `task_counts.active > 0`）
  及其成员，以及老板与 CEO 这条决策核心；暂停/取消/空闲的项目与部门一律不画，
  没有进行中任务时只剩老板与 CEO。
- **L1 · 智能体状态**：每个 agent 的在线状态、进行中/已完成/失败计数；点卡片按该 agent 过滤任务。
- **L2 · 权限给予**：列出 `input_required` 任务，显示 agent 的最新问题，提供
  「不同意（放弃）」「只同意一次」「同意且不再提醒（本次任务）」以及可选的自定义回复。
  三个动作分别走 abandon / messages 接口。
- **L3 · 任务详情**：按 全部 / 进行中 / 已完成 / 暂停 / 放弃 / 失败 筛选；排队中和待回答的任务
  可以「暂停」，暂停的任务可以「继续」或「放弃」，非终态任务可以「放弃」。
- **职位对话**：从项目卡片点击成员名字进入，每个 `kind="agent"` 的组织节点都有独立会话页，
  消息与 A2A `contextId` 按职位持久化。CEO（直接向人类汇报的智能体）固定由 Hermes
  担任，不能更换；其余职位可在页面内改绑「可绑定智能体清单」里的真实智能体
  （Hermes / Claude Code / DeepSeek Harness / Codex / OpenCode），换绑不清空历史。
  职位与该清单是两层：`lead-a/b/c` 和七个支持岗位都是职位，不是独立智能体；
  它们默认绑定到共享的 Claude Code 端点。该绑定只影响职位对话，任务派发仍按职位
  自身的 agent 配置执行。
- **按项目负责人拆分的部门对话**：配置了 `chat_leads` 的职位（当前是战略咨询部、
  危险评定部、质量保障部）不再只有一个会话，而是每个项目负责人一条，页面上用标签切换。
  每条线有自己的 A2A `contextId`，A 项目的咨询不会串到 B 项目；不同负责人可以同时
  提问，同一条线内仍是一问一答。`GET /api/positions/{id}?lead_id=lead-a` 读某条线，
  不带 `lead_id` 时读第一条；`POST /api/positions/{id}/messages` 必须带 `lead_id`
  （否则 `400 lead_required`，未知负责人 `404 unknown_lead`）。未配置 `chat_leads`
  的职位行为不变。配置增删负责人时，已有线程的 `contextId` 不变；把 `chat_leads`
  整个去掉时，历史会并回单会话。
- **按智能体选模型**：每个智能体在配置里有一条 `models` 白名单。新建任务、职位对话、
  新建子任务三个表单都有「模型」下拉，选项来自所选智能体的白名单，默认「不指定」
  （用智能体当前默认模型）。白名单为空的智能体（Hermes、DSH）显示「模型固定」且不可选。
  选中的值随请求落到任务/对话轮次上，并作为 A2A `message.metadata.model` 发给桥；
  不在该智能体白名单里的值直接拒绝（`400 invalid_model`），不会排队也不会产生模型调用。
  换执行 Agent/换绑智能体时，之前选的模型自动丢弃，不会带到新智能体上。
  子任务（含按 `plan.json` 批量建的）默认继承父任务的模型：子任务执行 Agent 也提供这个
  模型就继承，不提供（包括模型固定的执行 Agent）就不带模型、用它自己的默认，不会因此
  拒绝或跳过；在子任务表单里显式选了执行 Agent 不提供的模型，仍然拒绝。
  任务详情页显示任务和每个子任务用的模型（未指定时写「未指定（用执行 Agent 默认）」）；
  职位对话的模型选择只对下一条消息生效，发送成功后自动回到「不指定」，发送失败则保留，
  下拉下方显示最近一轮实际用的模型。
  桥侧再校验一遍：模型 id 不合法或不在桥的 `--models` 允许列表内时，任务在启动 CLI
  之前就失败（`errorCode=invalid_model`）；DSH 没有模型参数，带模型会被拒绝。
  Codex 用 `-c model=<id>`、OpenCode 用 `-m <id>`、Claude Code 用 `--model <id>`。

暂停的语义：只允许 `queued` 与 `input_required`。`working` 任务没有 A2A 暂停语义，
只能放弃（放弃会走 CancelTask 释放远端任务，避免继续计费）。`paused` 不计入
`queue_depth` / `in_flight`，只在 `/api/system` 的 `task_states.paused` 中计数。

任务派发受组织图约束：`created_by`（默认 `boss`）到 `assignee_id` 必须沿有向组织图
可达（直接边，或经中间部门/`group` 容器；`group` 的 `parent_id` 成员关系可双向通行），
否则返回 `400 unauthorized_dispatch`。子任务由父任务的 `assignee_id` 派发；
`plan-subtasks` 读取父任务最新的 `plan.json`，逐条创建并返回
`created` / `skipped`（`unassigned`、`unknown_assignee`、`not_assignable`、
`unauthorized_edge`、`invalid_entry`）。任务详情包含 `children`，可直接画任务树。

## 当前组织

组织图由 `~/.config/superagent/config.toml` 的真实 agents / edges 驱动，当前为
**15 个职位节点 / 23 条边**，另加 3 个不进组织图的智能体应用（DSH / Codex / OpenCode）。图上的部门与岗位都是常驻
职位，不是独立安装的智能体：它们的 A2A 端点由角色桥提供，底层都是同一个 Claude Code，
只是各自使用独立的 `CLAUDE_CONFIG_DIR`。**部门是职位但不可对话**（`chattable=false`）：
侧栏已不再列出职位与部门（都从项目卡片进入），部门本身不出现在 `/api/positions`。指挥台的组织图只画
正在运行的项目与在跑的职位，**部门从不出现、空闲岗位也不出现**：

- **决策层**：老板（human）。
- **职能层**：CEO · Hermes（A2A 9900）。
- **部门层**：项目、战略咨询部、质量保障部、危险评定部，直接挂在 CEO 下。
  - 项目（`admin`）没有桥端点和角色，`protocol="none"`，只作标题；
    配置里的三个项目负责人挂在它下面。
  - 战略咨询部（`/strategy`）、质量保障部（`/qa`）、危险评定部（`/risk`）仍可被派活。
  - 危险评定部同时是 **L2 权限批复入口**：侧栏主导航的「权限批复」按钮带待批角标。
- **岗位层**：
  - 项目负责人 A/B/C（9901/lead-a、/lead-b、/lead-c）挂在「项目」下，单一对话。
  - 咨询官 · 项目 A/B/C（9901/consultant-a/b/c）挂在战略咨询部下，单一对话。
  - 核验员 · 项目 A/B/C（9901/verifier-a/b/c）挂在质量保障部下，单一对话。
  - 六个对话岗位 `dispatchable=false`：不接受派活；绑定可换，默认是 Claude Code。
- **应用池**：DSH / Codex / OpenCode（9902），分别挂在 A/B/C 负责人下，`position=false`。
  它们是「智能体应用」，不进项目成员列表；执行 Agent 的对话与任务默认跑在它们上。

另有 1 个不进组织图的真实智能体 `claude`（9901/claude），供职位对话绑定使用；
职位对话与项目卡片的应用卡片清单是 `hermes`、`claude`、`dsh`、`codex`、`opencode`。默认绑定：
CEO 固定 Hermes；项目负责人与六个对话岗位默认 Claude Code（可改，可回默认）；
执行 Agent 默认跑在负责人名下的应用池成员（A→dsh、B→codex、C→opencode）。
派发对象由 `GET /api/assignable-agents` 提供（`kind=agent AND protocol=a2a AND
endpoint AND dispatchable=1`），组织图只画职位。

派发链为 `boss → hermes → lead-a/b/c → 执行 Agent（绑定应用池）`；CEO 可直接派发到
四个部门，项目（`admin`）也可派发到三个项目负责人（`admin → lead-a/b/c` 三条显式边）。
项目负责人还可把 `qa`、`risk`、`strategy` 写进 `plan-subtasks`
（与 lead 角色提示一致），对应组织边为 `lead-a/b/c → qa/risk/strategy`。
`group` 组件节点能力保留，当前配置未使用。

### 权限流程

职位对话里需要权限时，对话角色只在结构化输出里填 `permission_request`，不动手。
后端把它落成一条 `position_permissions` 记录，交给危险评定部（9901/risk）裁定一次：

- 低危且 `needs_human=false` → 自动批准，对话自动继续一轮，气泡前缀
  「危险评定部 · 低危自动批准」，L2 不出现卡片。
- 中高危 / 未知 → 生成 L2 卡片，写明**权限是什么、为什么需要、授予的风险**；
  老板批准或拒绝后，结果作为新消息回到原对话继续（桥按 `contextId` 自动 `--resume`）。
- 有 pending 权限时同一会话线不能再发消息（返回 busy），其它会话线不受影响。
- 卡片有 3 分钟时限（`[permissions] deadline_seconds` 可调，0 关闭）：卡片显示
  「剩 m:ss」倒计时；到期未批由后端扫到，状态转 `expired`，按不批准处理，
  以「[超时未批]」消息回到原对话要求替代方案或说明为何无法继续。
- 裁定期间重启后端：打断的裁定落「未知风险」，卡片仍可批。
- 批复送不回对话时卡片显示原因与「重发」，已做出的决定不回滚。

### 项目任务物理隔离（v9）

`[storage] task_shards = true` 时，每个项目的任务行写进自己的库
`<data_dir>/shards/<lead>.db`（任务是执行 Agent 的活；CEO 自己的活留在
`app.db`）。物理上 A/B/C 互不可见：一个项目的连接看不到另一个项目的任务表。
指挥台与系统看板对所有库只读汇总，一次列出全部任务。

- 路由：任务行按归属项目落库；主库 `task_shards` 表只记「任务 id → 项目」，
  读任务时据此打开对应文件。关闭开关（默认）时全部任务留在 `app.db`，
  与旧数据完全一致。
- 首次打开时，主库里已有的任务按归属一次性搬进各自项目的库（先写新库、
  再删主库行，中途崩溃不丢任务）。
- 暂停/继续/取消项目、恢复、关停清理都按任务实际所在库操作。
- 尚未实现：按读者的可见性过滤（v9 里「QA 与其他项目负责人不可见」）。
  现在隔离是文件级的——项目的执行进程与连接只能碰自己的库；指挥台/系统看板
  是有意保留的全量只读视图（老板看板需要）。按角色隐藏属于下一步的读权限规则。

## 执行策略与产物（执行者桥）

`POST /api/tasks` 可带执行策略字段，App 放进 A2A `message.metadata`：

| 字段 | 含义 | 缺省 |
| --- | --- | --- |
| `network` | `loopback`（只允许访问 magpie `localhost:3425`）或 `open`（允许出网） | `loopback` |
| `budget_credits` | Magpie `credits` 预算；执行期间每 2s 检查，超限杀进程组 | 不限 |
| `verify_command` | 验收命令；CLI 成功后在同一个沙箱内执行，120s 超时 | 不验收 |
| `model` | 模型 id；必须是执行 Agent `models` 白名单里的值 | 不指定，用智能体默认 |

执行者命令（DSH / Codex / OpenCode）一律由外层 `sandbox-exec` 包裹：读拒绝
`~/.ssh`、`~/.aws`、`~/.gnupg`、`~/.config/superagent`、bridge token、`~/.config/magpie`、
`~/.claude` 及后端各自的配置目录；桥的 state 目录整体读拒绝，执行 Agent 只能读自己的
runtime（读不到其它 agent 的 provider 凭据副本或桥的 `tasks.db`）。写只允许工作区、
该 agent 的 runtime 目录和系统临时目录（DSH 额外允许写自己的
`~/.dsh/{logs,sessions,tmp,cache}` 与 `.dshw-*.json` 状态文件）。Codex 的
`--output-schema` / `--output-last-message` 文件放在该 agent 自己的 runtime 目录内。
`loopback` 网络只放行到 magpie 与 mDNSResponder。

任务产物追加：

- `workspace-diff.json`：执行前后工作区文件清单差异（added/modified/deleted/truncated）。
- `usage.json`：按 Magpie 用量日志增量统计的 `requests/errors/in/out/cache_read/cache_write/credits/by_model/first_at/last_at`；归因是 client 级（同一后端并发任务会混算）。
- `verification.json`：`{command, exitCode, stdout, stderr, timedOut}`。

取消（CancelTask）或关停时，执行 Agent 收尾阶段已产生的 `usage.json` / `workspace-diff.json` /
`verification.json` 仍会合并进任务产物，不会因子任务先落终端态而丢失。

失败时任务元数据带 `errorCode`（如 `verification_failed`、`budget_exceeded`、
`invalid_output`、`invalid_metadata`），App 会把它落到任务的 `error` 字段。结构化输出
不合契约（非 JSON、status 非法、字段类型错误）按 `invalid_output` 失败，原始输出保留为
`result.md`。

## 部署（launchd 常驻）

本机部署由三个常驻进程组成，全部只绑 loopback：

| 组件 | 端口 | LaunchAgent Label | 日志（`~/Library/Logs/`） |
| --- | --- | --- | --- |
| App（FastAPI + React） | `7801` | `com.superagent.app` | `superagent-app.log` / `superagent-app.err.log` |
| 角色桥（role A2A） | `9901` | `com.superagent.role-bridge` | `superagent-role-bridge.log` / `superagent-role-bridge.err.log` |
| 执行者桥（CLI A2A） | `9902` | `com.superagent.cli-bridge` | `superagent-cli-bridge.log` / `superagent-cli-bridge.err.log` |

三个 plist 以模板形式存放在 `deploy/`（`deploy/*.plist.template`），
`scripts/bootstrap.sh render` 把 `@@REPO_DIR@@`、`@@TOKEN_FILE@@`、`@@PATH@@`
等占位符换成本机绝对路径，生成 `deploy/*.plist`（launchd 不展开 `~`）。
两个桥的 plist 还设置了 PATH（含 `~/.npm-global/bin`，`claude` 在那里）与
`NO_PROXY=127.0.0.1,localhost`。两个桥通过
`--token-file "<data_dir>/bridge-token"`
（权限 `0600`）读取 Bearer token，plist 内不保存 token；JSON-RPC 请求缺少或带错
token 返回 `401`，agent card 与 `/readyz` 保持只读公开。桥对每个角色/agent 持有一把
运行锁，同一角色同时只执行一个任务（并发请求返回 busy）。任务、历史与 messageId
幂等记录持久化在 `state/tasks.db`（SQLite WAL）；启动时对 state 目录加非阻塞
`flock`，重复启动直接退出，并按 PID/PGID 清理上次崩溃遗留的执行进程、把遗留活动
任务标为失败。清理前会校验进程启动时间与 `ps` 可见命令（记录的是 `sandbox-exec`
exec 后的内层命令），避免 PID 复用误杀。`messageId` 重复投递返回原任务而不重复执行。

安装/卸载会改动 `~/Library/LaunchAgents` 并调用 `launchctl`，属于系统配置变更：
**执行前必须先得到机器主人的明确确认**。本仓库的自动化流程不会主动执行它们。

```bash
scripts/bootstrap.sh services install --yes   # 安装三个服务（App + 两个桥）
scripts/bootstrap.sh services uninstall --yes # 卸载三个服务
make service-status                            # 只读：launchctl list/print + 端口检查
```

plist 由 `scripts/bootstrap.sh render` 从 `deploy/*.plist.template` 渲染，
渲染结果（含本机绝对路径）被 git 忽略、不进仓库。卸载不会删除
`~/Library/LaunchAgents` 里的 plist；如需彻底清理由人工删除对应文件。

App 服务信息：

- Label：`com.superagent.app`
- 命令：`<仓库目录>/backend/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 7801`
- WorkingDirectory：`<仓库目录>/backend`
- `RunAtLoad` + `KeepAlive`：登录即启动，退出后自动拉起
- 日志：`~/Library/Logs/superagent-app.log`（stdout）、
  `~/Library/Logs/superagent-app.err.log`（stderr）

桥服务信息：

- 角色桥：`backend/.venv/bin/python bridge/role_a2a.py --port 9901 --cwd <仓库目录> --add-dir /tmp/superagent-review-fixture --token-file ".../bridge-token"`
- 执行者桥：`backend/.venv/bin/python bridge/cli_a2a.py --port 9902 --workspace ~/superagent-workspace --token-file ".../bridge-token"`
- 两者的 WorkingDirectory 都是 `<仓库目录>`，`RunAtLoad` + `KeepAlive`。

角色桥当前提供 16 个只读角色（README 只列配置用到的 13 个；另有 executor-a/b/c 供项目内执行 Agent 使用）：

| 角色 | 用途 |
|---|---|
| `/lead-a`、`/lead-b`、`/lead-c` | 项目负责人：接收任务、拆解、`plan-subtasks` |
| `/strategy` | 战略咨询部：方向、取舍、风险（结构化任务角色） |
| `/qa` | 质量保障部：验收标准与核验（结构化任务角色） |
| `/risk` | 危险评定部：对权限申请做一次风险裁定，产出 `consequences` |
| `/consultant-a`、`/consultant-b`、`/consultant-c` | 咨询官：对话式给方向与取舍，只读 |
| `/verifier-a`、`/verifier-b`、`/verifier-c` | 核验员：对话式按标准核对产物给结论，只读 |
| `/claude` | 通用对话助手：项目负责人与 CEO 的职位对话走这里 |

已删除的四个角色：`/reviewer`、`/architect`、`/researcher`、`/coordinator`。
六个新对话角色**各自一个 slug**，因为桥的忙锁是按 slug 分的——共用 slug 会让两个
项目负责人的咨询互相阻塞。新角色默认使用独立的 `CLAUDE_CONFIG_DIR` 子目录
（例如 `role-agent/claude-config/consultant-a`）。

### 排错

```bash
launchctl print gui/$(id -u)/com.superagent.app   # 查看状态
launchctl kickstart -k gui/$(id -u)/com.superagent.app  # 重启
tail -f ~/Library/Logs/superagent-app.log ~/Library/Logs/superagent-app.err.log
lsof -nP -iTCP:7801 -sTCP:LISTEN                           # 确认端口占用
```

`launchctl print` 重点看 `state`、`last exit code`、`path`、`program`、
`working directory`：

- `last exit code` 非 0：多为 `backend/.venv` 不存在或依赖缺失，先 `make backend-install`。
- `state = spawn failed` / 日志出现 `Address already in use`：7801 被占用，
  停掉冲突进程或改配置端口（同时更新 plist 与 `Origin` 相关端口）。
- 日志里 `server.host must be loopback`：配置的 `[server].host` 不合法。
- 改了代码或配置后：`launchctl kickstart -k ...` 重启服务即可生效。

## 安全边界

- 只绑 `127.0.0.1`；配置里 `host` 不是 loopback 时启动直接失败。
- `~/.config/superagent/config.toml` 权限 `0600`；agent token 只存 config，
  DB 只存 `auth_ref`，API、日志、前端产物都不包含 token。
- 会话 cookie `sa_session` 为 `HttpOnly`、`SameSite=Strict`、`Path=/`；
  cookie 认证的变更请求校验完整 `Origin`，Bearer 请求免除该限制。
- 所有 `/api/*`（含 `/api/healthz`）都需要 Bearer 或 cookie；`GET /session`
  是唯一公开的 API 端点，只负责种 cookie。launchd 探活请用 Bearer。
- 两个 A2A 桥（9901/9902）默认启用 Bearer 鉴权：token 只从
  `~/Library/Application Support/Superagent/bridge-token`（`0600`）读取，不写入
  plist 或日志；agent card 与 `/readyz` 是公开只读端点。
- artifact 文件名会被清洗，只允许落在任务目录内；拒绝 `..`、绝对路径和符号链接；
  单文件上限 25MB。
- A2A 返回的 `fileWithUri` 只保存 URL 供前端显示外链，服务端绝不代抓，避免 SSRF。
- 后端不执行 shell / subprocess，只通过 HTTP 与智能体通信。
- 日志是逐行 JSON；Authorization 与 Cookie 不落日志。

## Hermes 冒烟测试（系统配置变更，必须先确认）

这一步会启用 Hermes 的 A2A 平台并重启 gateway，属于系统配置变更，
**必须先得到机器主人的明确确认后再做**；不在 `make test` 或任何自动化流程里执行。

1. 在 `~/.hermes/config.yaml` 的 `gateway.platforms.a2a` 启用 A2A（端口 9900），
   按 Hermes 的正常运维方式重启 gateway。
2. 确认 agent card 可访问：

   ```bash
   curl -s -o /dev/null -w '%{http_code}\n' \
     http://127.0.0.1:9900/.well-known/agent-card.json
   ```

   期望 `200`。
3. 打开 `http://127.0.0.1:7801/`，在组织图里对 Hermes 点「发现」，状态应变为 online。
4. 创建任务：标题 `ping`，描述 `只回复 pong`，指派 Hermes。
5. 轮询 `GET /api/tasks/{id}`（Bearer），期望 300 秒内进入 `completed`，
   消息或 artifact 中出现 `pong`。
6. 如果失败：记录 `error`、任务事件和 HTTP 状态，不要修改 Hermes 代码，
   把结果汇报给机器主人。是否保持 Hermes A2A 启用由其决定，不自动回滚。

Hermes A2A 未启用时，组织健康检查会把 Hermes 标为 offline，任务派发会失败；
这是预期行为，App 不应崩溃。

## 数据与备份

- SQLite：`~/Library/Application Support/Superagent/app.db`（WAL 模式）。
- artifact：`~/Library/Application Support/Superagent/artifacts/`。
- v1 不自动备份。需要备份时先停止服务，再手动复制上述目录，或对 `app.db`
  执行 `sqlite3 app.db ".backup ..."`。

## 许可证

MIT，见 [LICENSE](LICENSE)。
