# superagent-app 的常用命令入口。
# `make install` 会写入 ~/Library/LaunchAgents 并执行 launchctl bootstrap，
# 属于系统配置变更，执行前必须先得到机器主人的明确确认（--yes 由人工加）。
# 首次安装用 `make bootstrap`，它不起任何服务。

.PHONY: bootstrap backend-install frontend-install dev test build run check prepare render verify install install-bridges uninstall uninstall-bridges service-status

# 一键：生成 token 与配置 → 装依赖 → 构建前端 → 渲染 plist（不起服务）。
bootstrap:
	scripts/bootstrap.sh all

backend-install:
	cd backend && uv venv --python 3.12 --allow-existing .venv && uv pip install --python .venv/bin/python -e '.[dev]'

frontend-install:
	cd frontend && npm install

dev:
	@cd backend && exec .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 7801 & \
	BACK_PID=$$!; \
	trap 'kill $$BACK_PID 2>/dev/null' EXIT INT TERM; \
	cd frontend && npm run dev

test:
	cd backend && .venv/bin/pytest -q
	cd frontend && npm test

build:
	cd frontend && npm run build

run:
	cd backend && .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 7801

# --- 安装相关（都走 backend/app/install.py，脚本幂等） ---

check:
	scripts/bootstrap.sh check

prepare:
	scripts/bootstrap.sh prepare

render:
	scripts/bootstrap.sh render

verify:
	scripts/bootstrap.sh verify

# 需要系统配置变更授权后再执行：安装三个 launchd 服务。
install:
	scripts/bootstrap.sh services install --yes

install-bridges:
	scripts/bootstrap.sh services install --yes

uninstall:
	scripts/bootstrap.sh services uninstall --yes

uninstall-bridges:
	scripts/bootstrap.sh services uninstall --yes

# 只读：查看 launchd 状态与端口占用，不修改任何配置。
service-status:
	@echo "== launchd jobs =="
	@launchctl list | grep -E 'com\.superagent\.(app|role-bridge|cli-bridge)' || echo "  (no matching jobs loaded)"
	@for label in com.superagent.app com.superagent.role-bridge com.superagent.cli-bridge; do \
		echo "== $$label =="; \
		launchctl print gui/$$(id -u)/$$label 2>/dev/null | grep -E 'state =|pid =|last exit code' || echo "  (not loaded)"; \
	done
	@echo "== ports =="
	@for port in 7801 9901 9902; do \
		if lsof -nP -iTCP:$$port -sTCP:LISTEN >/dev/null 2>&1; then \
			lsof -nP -iTCP:$$port -sTCP:LISTEN | tail -n +2; \
		else \
			echo "  $$port: not listening"; \
		fi; \
	done
