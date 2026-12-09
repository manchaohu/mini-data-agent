#!/usr/bin/env bash
# End-to-end P5 MCP quickstart (P5-C cases C01-C05, C09).
#
# Run from the root of a fresh clone:
#   PYTHON=python3.11 examples/p5_mcp/quickstart.sh            # SDK demo only
#   PYTHON=python3.11 INSPECTOR=1 examples/p5_mcp/quickstart.sh  # also MCP Inspector CLI (needs npx + npm registry)
#
# Creates ./.qs/ (two virtualenvs, a synthetic workspace and all outputs).
# Uses pip from PyPI; no model, API key, private data or network service
# other than the package indexes is required.
set -euo pipefail

PY=${PYTHON:-python3}
ROOT=$(pwd)
QS="$ROOT/.qs"
rm -rf "$QS"
mkdir -p "$QS"
echo "== source $(git rev-parse HEAD 2>/dev/null || echo 'not a git checkout') with $("$PY" --version)"

echo "== C01a core install without the MCP SDK"
"$PY" -m venv "$QS/venv-core"
"$QS/venv-core/bin/pip" install -q --disable-pip-version-check .
"$QS/venv-core/bin/python" -c "import importlib.util as u; print('mcp importable:', u.find_spec('mcp') is not None)"
"$QS/venv-core/bin/python" -m mini_data_agent preflight >/dev/null && echo "core preflight: exit 0"
set +e
"$QS/venv-core/bin/mini-data-agent-mcp" --workspace "$QS/none" >"$QS/core_mcp.stdout" 2>"$QS/core_mcp.stderr"
code=$?
set -e
echo "core mini-data-agent-mcp exit=$code stdout_bytes=$(wc -c <"$QS/core_mcp.stdout")"
cat "$QS/core_mcp.stderr"

echo "== C01b install with the optional [mcp] extra"
"$PY" -m venv "$QS/venv"
"$QS/venv/bin/pip" install -q --disable-pip-version-check ".[mcp]"
"$QS/venv/bin/pip" show mcp | grep -E '^(Name|Version|License)'
"$QS/venv/bin/mini-data-agent-mcp" --help | head -3

echo "== C02 synthetic sealed workspace + confirmed semantic config"
umask 077  # workspace files private to this user (see quickstart section 7)
"$QS/venv/bin/python" -m mini_data_agent fixture --workspace "$QS/ws" --dataset commerce >"$QS/fixture.json"
install -m 600 examples/semantic/commerce_v1.json "$QS/ws/semantic.json"
ls "$QS/ws"

echo "== C03/C04 official Python SDK client"
"$QS/venv/bin/python" examples/p5_mcp/sdk_demo.py \
  --server "$QS/venv/bin/mini-data-agent-mcp" --workspace "$QS/ws" --out "$QS/sdk_out" --check

if [[ "${INSPECTOR:-0}" == "1" ]]; then
  echo "== C05 MCP Inspector CLI 2.17.0"
  examples/p5_mcp/inspector_demo.sh "$QS/venv/bin/mini-data-agent-mcp" "$QS/ws" "$QS/inspector_out"
fi

echo "== done; outputs under $QS"
