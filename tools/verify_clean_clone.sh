#!/usr/bin/env bash
# MDA-01 I01/I03/I04 install and smoke verification from a clean clone.
#
#   tools/verify_clean_clone.sh <repo-url-or-path> <ref> <workdir> [python]
#
# Creates <workdir> (must not exist) and, inside it:
#   clone/        git clone of <ref> (detached)
#   venv-core     pip install ".[dev]"
#   venv-mcp      pip install ".[dev,mcp]"
#   venv-ui       pip install ".[dev,mcp,ui]"
#   dist/         python -m build --wheel --sdist (build venv), sha256 recorded
#   venv-wheel    wheel only, installed from dist/ with the clone removed from sys.path
#   logs/         one log per step
# No model, no API key and no private data is used. Network: package indexes only.
# Exit status (MDA-01-R m3): 0 only when no step failed, every REQUIRED step ran and passed, and no
# step is BLOCKED. A BLOCKED step (for example the Inspector without npx) never counts as a pass:
# the script prints `blocked=<n>` and exits 3, unless the step name is listed in ALLOW_BLOCKED
# (comma separated, for example ALLOW_BLOCKED=inspector_demo). Allowed BLOCKED steps stay listed
# as `BLOCKED(allowed)` in the summary line. Exit 2 means the clone or checkout itself failed or
# did not land on the requested commit. Prints one line per step.
set -uo pipefail

REPO=${1:?repo url or path}
REF=${2:?ref}
WORK=${3:?work dir (must not exist)}
PY=${4:-python3.11}
[[ -e "$WORK" ]] && { echo "workdir exists: $WORK" >&2; exit 2; }
mkdir -p "$WORK/logs"
WORK=$(cd "$WORK" && pwd)
FAILED=0
PASSED=()
FAILED_NAMES=()
BLOCKED_NAMES=()
ALLOW_BLOCKED=${ALLOW_BLOCKED:-}
ok_step()   { echo "PASS  $1"; PASSED+=("$1"); }
fail_step() { echo "FAIL  $1${2:+ ($2)}"; FAILED=1; FAILED_NAMES+=("$1"); }
block_step() { echo "BLOCKED $1${2:+ ($2)}"; BLOCKED_NAMES+=("$1"); }
step() {  # step <name> <command...>
  local name=$1; shift
  if "$@" >"$WORK/logs/$name.log" 2>&1; then ok_step "$name"; else fail_step "$name" "see logs/$name.log"; fi
}

REQUIRED=(install_core install_mcp install_ui health_core health_ui mcp_absent_core mcp_present streamlit_pin deps_consistent
  create_build_env build_dist wheel_contents install_wheel wheel_not_from_clone wheel_health wheel_demo_bi wheel_demo_expl wheel_mcp_help wheel_values
  ui_health_bi ui_bind_bi ui_health_explorer ui_bind_explorer mcp_user_workspace sdk_fixture sdk_semantic_install sdk_demo
  legacy_gate_refuses_loose_workspace legacy_fixture_never_overwrites csv_ragged_is_refused)

summarize() {
  MISSING=()
  for required in "${REQUIRED[@]}"; do
    found=0; for done_step in "${PASSED[@]}"; do [[ "$done_step" == "$required" ]] && found=1 && break; done
    [[ $found == 1 ]] || MISSING+=("$required")
  done
  [[ ${#MISSING[@]} -eq 0 ]] || { FAILED=1; echo "FAIL  required steps that did not pass: ${MISSING[*]}"; }

  UNALLOWED=()
  for name in "${BLOCKED_NAMES[@]}"; do
    [[ ",$ALLOW_BLOCKED," == *",$name,"* ]] || UNALLOWED+=("$name")
  done
  echo "summary: sha=$SHA passed=${#PASSED[@]} failed=${#FAILED_NAMES[@]} blocked=${#BLOCKED_NAMES[@]} missing=${#MISSING[@]}${BLOCKED_NAMES:+ blocked_steps=${BLOCKED_NAMES[*]}}${ALLOW_BLOCKED:+ allow_blocked=$ALLOW_BLOCKED}"
  if [[ $FAILED != 0 ]]; then return 1; fi
  if [[ ${#UNALLOWED[@]} -gt 0 ]]; then echo "BLOCKED steps are not a pass: ${UNALLOWED[*]} (set ALLOW_BLOCKED to accept them explicitly)"; return 3; fi
  return 0
}

# Self-test of the summary rules only (used by tests/mda01): MDA_VERIFY_SELFTEST=pass|blocked|missing|fail
if [[ -n "${MDA_VERIFY_SELFTEST:-}" ]]; then
  SHA=selftest
  PASSED=("${REQUIRED[@]}")
  case "$MDA_VERIFY_SELFTEST" in
    blocked) block_step inspector_demo "simulated" ;;
    missing) PASSED=("${PASSED[@]:1}") ;;
    fail) fail_step simulated_failure ;;
  esac
  summarize
  exit $?
fi

git clone -q "$REPO" "$WORK/clone" || { echo "FAIL  clone (could not clone the repository)" >&2; exit 2; }
git -C "$WORK/clone" checkout -q --detach "$REF" || { echo "FAIL  checkout (ref not found)" >&2; exit 2; }
SHA=$(git -C "$WORK/clone" rev-parse HEAD)
WANT=$(git -C "$WORK/clone" rev-parse --verify --quiet "${REF}^{commit}") || { echo "FAIL  ref does not name a commit" >&2; exit 2; }
if [[ "$SHA" != "$WANT" ]]; then echo "FAIL  HEAD $SHA is not the requested commit $WANT" >&2; exit 2; fi
if [[ "$REF" =~ ^[0-9a-f]{40}$ && "$SHA" != "$REF" ]]; then echo "FAIL  HEAD $SHA differs from the full SHA $REF" >&2; exit 2; fi
echo "clone $SHA ($("$PY" --version)) matches the requested ref"
cd "$WORK/clone"
umask 022   # the shell umask is deliberately not private

mk() { "$PY" -m venv "$WORK/$1" && "$WORK/$1/bin/pip" install -q --disable-pip-version-check "${@:2}"; }
step install_core  mk venv-core ".[dev]"
step install_mcp   mk venv-mcp ".[dev,mcp]"
step install_ui    mk venv-ui ".[dev,mcp,ui]"

step health_core   "$WORK/venv-core/bin/mda" health --json
step health_ui     "$WORK/venv-ui/bin/mda" health --json
step mcp_absent_core bash -c "! '$WORK/venv-core/bin/python' -c 'import mcp'"
step mcp_present   "$WORK/venv-mcp/bin/python" -c "import mcp, importlib.metadata as m; assert m.version('mcp')=='2.3.0'"
step streamlit_pin "$WORK/venv-ui/bin/python" -c "import importlib.metadata as m; assert m.version('streamlit')=='1.67.0'"
step deps_consistent bash -c "'$WORK/venv-ui/bin/pip' check && '$WORK/venv-core/bin/python' -c \"import importlib.metadata as m; assert m.version('duckdb')=='2.0.1' and m.version('sqlglot')=='30.35.0'\""

echo "== build wheel and sdist"
step create_build_env bash -c "'$PY' -m venv '$WORK/venv-build' && '$WORK/venv-build/bin/pip' install -q --disable-pip-version-check build"
step build_dist "$WORK/venv-build/bin/python" -m build --outdir "$WORK/dist" .
( cd "$WORK/dist" 2>/dev/null && sha256sum * ) | tee "$WORK/logs/dist.sha256"
WHEEL=$(ls "$WORK"/dist/*.whl 2>/dev/null | head -1)
[[ -n "$WHEEL" ]] || { fail_step wheel_built "no wheel in dist/"; WHEEL=missing.whl; }
step wheel_contents "$WORK/venv-build/bin/python" - "$WHEEL" <<'EOF'
import sys, zipfile
names = zipfile.ZipFile(sys.argv[1]).namelist()
need = ["mini_data_agent/app/cli.py", "mini_data_agent/importer/worker.py", "mini_data_agent/app/ui/bi_page.py",
        "mini_data_agent/app/demo_data/saas_billing/accounts.csv", "mini_data_agent/app/demo_data/field_service/semantic.json",
        "mini_data_agent/secure_fs.py", "mini_data_agent/mcp_adapter/server.py"]
missing = [n for n in need if n not in names]
assert not missing, missing
assert not any(n.startswith("tests/") for n in names)
meta = zipfile.ZipFile(sys.argv[1]).read([n for n in names if n.endswith("METADATA")][0]).decode()
assert "Version: 0.3.0" in meta and 'Provides-Extra: ui' in meta and 'streamlit==1.67.0; extra == "ui"' in meta
ep = zipfile.ZipFile(sys.argv[1]).read([n for n in names if n.endswith("entry_points.txt")][0]).decode()
assert "mda = mini_data_agent.app.cli:main" in ep and "mini-data-agent-mcp" in ep
print("wheel ok:", len(names), "files")
EOF

echo "== isolated wheel install (clone not importable)"
step install_wheel bash -c "'$PY' -m venv '$WORK/venv-wheel' && '$WORK/venv-wheel/bin/pip' install -q --disable-pip-version-check '$WHEEL[ui]'"
mkdir -p "$WORK/iso" && cd "$WORK/iso"
step wheel_not_from_clone "$WORK/venv-wheel/bin/python" -c "import mini_data_agent, sys; assert 'site-packages' in mini_data_agent.__file__, mini_data_agent.__file__"
step wheel_health   "$WORK/venv-wheel/bin/mda" health --json
step wheel_demo_bi  "$WORK/venv-wheel/bin/mda" demo run bi --domain saas_billing --workdir "$WORK/iso/demo-bi" --json
step wheel_demo_expl "$WORK/venv-wheel/bin/mda" demo run explorer --domain field_service --workdir "$WORK/iso/demo-expl" --json
step wheel_mcp_help "$WORK/venv-wheel/bin/mini-data-agent-mcp" --help

echo "== numeric truth from the wheel demo (independent expectations)"
step wheel_values "$WORK/venv-wheel/bin/python" - "$WORK/logs/wheel_demo_bi.log" <<'EOF'
import json, sys
text = open(sys.argv[1]).read()
data = json.loads(text[text.index("{"):])
values = {r["arguments"]["metric_id"]: r["value"] for r in data["results"]}
assert values == {"active_commitment": 490000, "paid_invoice_total": 280000, "commitment_gap": 220000}, values
assert all(r["certified"] and r["evidence_verified"] and r["evidence_ids"] for r in data["results"])
print(values)
EOF

echo "== Streamlit health"
for app in bi explorer; do
  port=$((20000 + RANDOM % 20000))
  WS="$WORK/iso/demo-bi/workspace"
  [[ $app == explorer ]] && WS="$WORK/iso/demo-expl/workspace"
  "$WORK/venv-wheel/bin/mda" ui "$app" --workspace "$WS" --port "$port" >"$WORK/logs/ui_$app.log" 2>&1 &
  pid=$!
  ok=0
  for _ in $(seq 1 40); do
    if curl -fsS "http://127.0.0.1:$port/_stcore/health" 2>/dev/null | grep -q ok; then ok=1; break; fi
    sleep 0.5
  done
  if [[ $ok == 1 ]]; then ok_step "ui_health_$app"; else fail_step "ui_health_$app" "no /_stcore/health answer"; fi
  # the server must listen on loopback only (reads /proc/net/tcp and tcp6; no ss/netstat needed)
  if "$WORK/venv-wheel/bin/python" - "$port" <<'PYEOF'
import sys
number = int(sys.argv[1])
loopback = {"0100007F", "00000000000000000000000001000000"}
seen = []
for table in ("/proc/net/tcp", "/proc/net/tcp6"):
    try:
        rows = open(table).read().splitlines()[1:]
    except OSError:
        continue
    for row in rows:
        fields = row.split()
        address, state = fields[1], fields[3]
        host, hex_number = address.rsplit(":", 1)
        if state == "0A" and int(hex_number, 16) == number:
            seen.append(host)
assert seen, "no listening socket found"
assert all(h in loopback for h in seen), seen
print("listening on loopback only:", seen)
PYEOF
  then ok_step "ui_bind_$app"; else fail_step "ui_bind_$app" "not loopback only"; fi
  kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null
done

echo "== MCP SDK demo on an imported user-data workspace"
cd "$WORK/iso"
step mcp_user_workspace bash -c "
  '$WORK/venv-mcp/bin/mda' demo prepare --domain saas_billing --out '$WORK/iso/mcp-files' >/dev/null &&
  '$WORK/venv-mcp/bin/mda' import --workspace '$WORK/iso/mcp-ws' --config '$WORK/iso/mcp-files/import.json' >/dev/null &&
  '$WORK/venv-mcp/bin/mda' semantic install --workspace '$WORK/iso/mcp-ws' --document '$WORK/iso/mcp-files/semantic.json' >/dev/null &&
  '$WORK/venv-mcp/bin/python' - <<'PYEOF'
import anyio, json, sys
from mcp import Client, StdioServerParameters
async def main():
    params = StdioServerParameters(command='$WORK/venv-mcp/bin/mini-data-agent-mcp', args=['--workspace', '$WORK/iso/mcp-ws', '--semantic-config', 'semantic.json'])
    async with Client(params) as client:
        tools = (await client.list_tools()).tools
        assert len(tools) == 6, len(tools)
        r = (await client.call_tool('data_agent_compute_metric', {'metric_id': 'commitment_gap', 'version': '1'})).structured_content
        assert r['status'] == 'completed' and r['certified'] is True and r['result']['value'] == 220000, r['status']
        h = (await client.call_tool('data_agent_describe_asset', {'asset_id': 'main.billing_notes'})).structured_content
        assert h['status'] == 'rejected' and h['result'] is None
        print(json.dumps({'tools': len(tools), 'commitment_gap': r['result']['value'], 'hidden_asset': h['status']}))
anyio.run(main)
PYEOF
"

cd "$WORK/clone"
echo "== official SDK walkthrough (examples/p5_mcp)"
FIX="$WORK/iso/sdk-ws"
step sdk_fixture "$WORK/venv-mcp/bin/python" -m mini_data_agent fixture --workspace "$FIX" --dataset commerce
step sdk_semantic_install install -m 600 examples/semantic/commerce_v1.json "$FIX/semantic.json"
step sdk_demo "$WORK/venv-mcp/bin/python" examples/p5_mcp/sdk_demo.py --server "$WORK/venv-mcp/bin/mini-data-agent-mcp" --workspace "$FIX" --out "$WORK/iso/sdk_out" --check

echo "== MCP Inspector CLI (BLOCKED if npx or the registry is unavailable)"
if command -v npx >/dev/null 2>&1; then
  step inspector_demo examples/p5_mcp/inspector_demo.sh "$WORK/venv-mcp/bin/mini-data-agent-mcp" "$FIX" "$WORK/iso/inspector_out"
else
  block_step inspector_demo "npx is not installed"
fi

echo "== MDA-01-R M1/M2 smoke from the installed wheel"
cd "$WORK/iso"
SMOKE="$WORK/clone/tools/release_smoke.py"
step legacy_gate_refuses_loose_workspace "$WORK/venv-wheel/bin/python" "$SMOKE" legacy_gate "$WORK/iso/r-gate"
step legacy_fixture_never_overwrites "$WORK/venv-wheel/bin/python" "$SMOKE" fixture_no_overwrite "$WORK/iso/r-fixture"
step csv_ragged_is_refused "$WORK/venv-wheel/bin/python" "$SMOKE" csv_ragged "$WORK/iso/r-csv"

summarize
exit $?
