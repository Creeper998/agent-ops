#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"

echo "Installing agent-ops from ${SCRIPT_DIR}..."

if command -v uv >/dev/null 2>&1; then
  echo "Detected uv — installing via 'uv tool install --editable'..."
  uv tool install --force --editable "${SCRIPT_DIR}"
elif command -v pipx >/dev/null 2>&1; then
  echo "Detected pipx — installing via 'pipx install --editable'..."
  pipx install --force --editable "${SCRIPT_DIR}"
else
  PY_BIN=""
  for cand in python3.13 python3.12 python3.11 python3; do
    if command -v "${cand}" >/dev/null 2>&1; then
      if "${cand}" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
        PY_BIN="$(command -v "${cand}")"
        break
      fi
    fi
  done
  if [ -z "${PY_BIN}" ]; then
    echo "Error: Python >= 3.11 is required (or install uv/pipx first)." >&2
    exit 1
  fi
  chmod +x "${SCRIPT_DIR}/bin/agent-ops"
  mkdir -p "${BIN_DIR}"
  ln -sf "${SCRIPT_DIR}/bin/agent-ops" "${BIN_DIR}/agent-ops"
  echo "Linked ${BIN_DIR}/agent-ops -> ${SCRIPT_DIR}/bin/agent-ops"
fi

echo ""
echo "Done! Next steps:"
echo "  cd /path/to/your-workspace"
echo "  agent-ops init --link-global-skills   # 初始化配置并将 Skills 同步至 Claude / Codex / Antigravity"
echo "  agent-ops doctor                      # 检查本机引擎 CLI、登录态与实时额度"
