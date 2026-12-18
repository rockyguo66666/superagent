#!/bin/bash
# superagent 一键安装入口。
# 给人和 CEO 智能体共用：每一步都幂等，不做任何「猜」的事。
#
#   scripts/bootstrap.sh check      只读：报告外部依赖
#   scripts/bootstrap.sh prepare    生成 bridge-token 与配置(0600)
#   scripts/bootstrap.sh build      安装依赖并构建前端
#   scripts/bootstrap.sh render     渲染三个 launchd plist 到 deploy/
#   scripts/bootstrap.sh verify     只读：探活 app 与两个桥
#   scripts/bootstrap.sh services install --yes   改系统配置，必须先经老板批准
#   scripts/bootstrap.sh services uninstall --yes
#   scripts/bootstrap.sh all        依次执行 prepare → build → render（不起服务）
#
# 安装服务（launchd）是系统配置变更：脚本永远不会在 --yes 之外执行它。

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$REPO_DIR/backend/.venv/bin/python"

die() { echo "错误：$*" >&2; exit 1; }

need_venv() {
  [ -x "$PY" ] || die "缺少 backend/.venv，先运行：scripts/bootstrap.sh build"
}

case "${1:-}" in
  check)
    need_venv
    exec "$PY" -m app.install check
    ;;
  prepare)
    need_venv
    cd "$REPO_DIR/backend"
    exec "$PY" -m app.install prepare
    ;;
  build)
    command -v uv >/dev/null || die "缺少 uv（https://docs.astral.sh/uv/）"
    command -v npm >/dev/null || die "缺少 node/npm"
    (cd "$REPO_DIR/backend" && uv venv --python 3.12 --allow-existing .venv \
      && uv pip install --python .venv/bin/python -e '.[dev]')
    (cd "$REPO_DIR/frontend" && npm install && npm run build)
    ;;
  render)
    need_venv
    cd "$REPO_DIR/backend"
    (cd "$REPO_DIR/frontend" && [ -d dist ] || die "还没有前端构建；先运行 build")
    exec "$PY" -m app.install render
    ;;
  verify)
    need_venv
    cd "$REPO_DIR/backend"
    exec "$PY" -m app.install verify
    ;;
  services)
    need_venv
    shift
    cd "$REPO_DIR/backend"
    exec "$PY" -m app.install services "$@"
    ;;
  all)
    "$0" prepare
    "$0" build
    "$0" render
    ;;
  *)
    die "用法：scripts/bootstrap.sh check|prepare|build|render|verify|services|all"
    ;;
esac
