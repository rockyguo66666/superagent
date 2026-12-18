---
name: superagent-install
description: "Use when SuperAgent must be installed, upgraded, moved or removed on a Mac: dependency bootstrap, credentials (api_token + bridge-token), config creation, launchd services, uninstall. Every action is one of the repository's bootstrap.sh subcommands; never improvise package installs or plist edits."
version: 1.0.0
author: SuperAgent
license: MIT
platforms: [macos]
metadata:
  hermes:
    tags: [superagent, install, launchd, bootstrap, uninstall]
    related_skills: [superagent, superagent-bridges]
---

# SuperAgent 安装 / 升级 / 卸载

REPO = 仓库根目录。所有命令都幂等，重复执行安全。

## 前置检查

```bash
$REPO/scripts/bootstrap.sh check
```

输出 8 个布尔：`python3.12`、`uv`、`node`、`claude`、`dsh`、`codex`、`opencode`、
`sandbox-exec`。`sandbox-exec` 恒在 macOS 上；其余缺失时：

- 装 `uv` / `node` / 某个 CLI = **安装系统软件，必须先经机器主人批准**；
- `claude` 缺 → 角色桥不可用（见 `superagent` 技能的降级表）。

## 凭据与配置（prepare 做什么）

```bash
$REPO/scripts/bootstrap.sh prepare
```

1. 若 `<data>/bridge-token` 不存在，生成 32-byte `token_urlsafe`，写 0600；
2. 若 `~/.config/superagent/config.toml` 不存在，从 `backend/config.example.toml`
   复制并生成 `server.api_token`（0600）；
3. 把配置的 `[secrets].bridge_token` 回填成 token 文件里的同一个值。

这三步必须一起：app 用 `[secrets].bridge_token` 调桥，桥用 token 文件校验，
两边不一致就是所有调用 401。**不要手工改 token、不要打印 token。**

已有的 token / 配置会被保留（不会轮换掉正在跑的桥使用的 token）。

## 构建

```bash
$REPO/scripts/bootstrap.sh build
```

= `uv venv --python 3.12` + `uv pip install -e '.[dev]'`（backend/.venv）
+ `npm install && npm run build`（frontend，产出 dist/ 给后端托管）。

## 渲染 plist

```bash
$REPO/scripts/bootstrap.sh render
```

从 `deploy/*.plist.template` 替换 `@@REPO_DIR@@`、`@@PYTHON_BIN@@`、
`@@TOKEN_FILE@@`、`@@PATH@@`（含 `~/.npm-global/bin`，claude 在那里）、
`@@LOG_DIR@@`、`@@WORKSPACE@@`、`@@REVIEW_FIXTURE@@`，
生成 `deploy/*.plist`（被 git 忽略）。有残留占位符会直接报错。

## 装服务（系统配置变更）

```bash
$REPO/scripts/bootstrap.sh services install --yes
```

三个 LaunchAgent：`com.superagent.app`、`com.superagent.role-bridge`、
`com.superagent.cli-bridge`，`RunAtLoad` + `KeepAlive`，日志在 `~/Library/Logs/`。

**没有机器主人的明确批准不要加 `--yes`。** 没批准时可以先 `make run` 前台跑 app、
手动 `backend/.venv/bin/python bridge/role_a2a.py ...` 跑桥。

## 校验

```bash
$REPO/scripts/bootstrap.sh verify
```

探活：`/api/healthz`（Bearer api_token）、9901 的 `/lead-a/readyz` 与 `/risk/readyz`、
9902 的 `/dsh|codex|opencode/readyz`。全 `ok` 才算装完。

## 升级 / 移动仓库

1. `git pull`（或挪仓库目录）；
2. `scripts/bootstrap.sh build`；
3. `scripts/bootstrap.sh render`（新路径会重新写进 plist）；
4. `scripts/bootstrap.sh services install --yes`（重新 bootstrap 服务）。

配置与数据（`~/.config/superagent/`、`~/Library/Application Support/Superagent/`）
与仓库位置无关，不迁移。

## 卸载

```bash
$REPO/scripts/bootstrap.sh services uninstall --yes   # 只卸载服务
```

不会删除 `~/Library/LaunchAgents/*.plist` 与数据目录；要彻底清理由主人手动删除。
数据备份：停服务后复制 `~/Library/Application Support/Superagent/`
或 `sqlite3 app.db ".backup ..."`。

## 排错

- `last exit code` 非 0 → 多为 `backend/.venv` 缺依赖，重跑 `build`；
- `Address already in use` → 端口被占（`make service-status` 看 7801/9901/9902）；
- 桥全部 401 → 配置 `[secrets].bridge_token` 与 bridge-token 文件不一致，重跑 `prepare`；
- 角色桥起不来但手动能跑 → plist 的 PATH 里找不到 `claude`，检查 render 后的 `@@PATH@@` 段。
