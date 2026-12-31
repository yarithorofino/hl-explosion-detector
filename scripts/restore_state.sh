#!/usr/bin/env bash
# Copy detector memory from the detector-state branch into this workspace.
# If that branch does not exist yet, leave the workspace empty (first run).
# If the branch exists but cannot be read, abort. A later step must not
# replace a real state file with an empty one.
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")/.."
export GIT_TERMINAL_PROMPT=0

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 no está instalado" >&2
  exit 1
fi

mkdir -p data signals

set +e
REMOTE=$(git ls-remote --heads origin detector-state)
ls_rc=$?
set -e
if [[ $ls_rc -ne 0 ]]; then
  echo "No se pudo consultar la rama detector-state (rc=$ls_rc). Se aborta para no pisar el estado." >&2
  exit 1
fi

if [[ -z "${REMOTE//[[:space:]]/}" ]]; then
  echo "No existe la rama detector-state. Primera ejecución: se empieza sin memoria."
  exit 0
fi

git fetch --no-tags --depth=1 origin "+refs/heads/detector-state:refs/remotes/origin/detector-state"

python3 - <<'PY'
import json, pathlib, subprocess, sys

def show(path):
    p = subprocess.run(["git", "show", f"origin/detector-state:{path}"], capture_output=True)
    if p.returncode != 0:
        return None
    return p.stdout

raw = show("data/detector_state.json")
if not raw:
    print("La rama detector-state no tiene data/detector_state.json. Se aborta; el remoto no se toca.", file=sys.stderr)
    sys.exit(1)
try:
    d = json.loads(raw.decode("utf-8"))
except json.JSONDecodeError:
    print("data/detector_state.json remoto no es JSON válido. Se aborta; el remoto no se toca.", file=sys.stderr)
    sys.exit(1)
if not isinstance(d, dict) or not isinstance(d.get("marks"), list):
    print("Estado remoto con forma inesperada. Se aborta; el remoto no se toca.", file=sys.stderr)
    sys.exit(1)
if not isinstance(d.get("last_fire", {}), dict) or not isinstance(d.get("wakes", {}), dict):
    print("Estado remoto con forma inesperada. Se aborta; el remoto no se toca.", file=sys.stderr)
    sys.exit(1)
path = pathlib.Path("data/detector_state.json")
path.write_bytes(raw)
print(f"Estado restaurado: marcas={len(d['marks'])} cooldowns={len(d.get('last_fire') or {})} dias={len(d.get('wakes') or {})}")

listing = subprocess.run(
    ["git", "ls-tree", "-r", "--name-only", "origin/detector-state"],
    capture_output=True, text=True,
)
if listing.returncode != 0:
    print("No se pudo listar detector-state. Se aborta; el remoto no se toca.", file=sys.stderr)
    sys.exit(1)
n_scans = 0
for rel in listing.stdout.splitlines():
    name = rel.rsplit("/", 1)[-1]
    def day_csv(prefix):
        return rel.startswith(prefix) and len(name) == 14 and name.endswith(".csv") and name[4] == "-" and name[7] == "-"

    ok_scan = rel == "data/scans/latest.md" or day_csv("data/scans/") or day_csv("data/shadow/") or day_csv("data/setups/") or day_csv("data/confluence/") or day_csv("data/market_log/") or day_csv("data/orderbook_log/") or day_csv("data/liq_proxy_log/") or day_csv("data/liq_trades_log/") or day_csv("data/liq_tape_log/") or rel in {
        "data/trend4h/open.json",
        "data/trend4h/trades.csv",
        "data/squeeze4h/open.json",
        "data/squeeze4h/trades.csv",
        "data/trapped_shorts1h/open.json",
        "data/trapped_shorts1h/trades.csv",
        "data/c1_maker/open.json",
        "data/c1_maker/trades.csv",
        "data/bb_upper_short/open.json",
        "data/bb_upper_short/trades.csv",
        "data/bb_delta_majors/open.json",
        "data/bb_delta_majors/trades.csv",
        "data/bb_delta_pool/open.json",
        "data/bb_delta_pool/trades.csv",
        "data/bb_delta_adx_memes/open.json",
        "data/bb_delta_adx_memes/trades.csv",
        "data/paper/runner.json",
        "data/listings_log.csv",
        "data/listings_snapshot.json",
    }
    if not ok_scan:
        continue
    blob = show(rel)
    if blob is None:
        continue
    dest = pathlib.Path(rel)
    if ".." in dest.parts:
        continue
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(blob)
    n_scans += 1
print(f"Scans restaurados: {n_scans}")

alerts = show("signals/explosion_alerts.jsonl")
if alerts:
    lines = [ln for ln in alerts.decode("utf-8", "replace").splitlines() if ln.strip()]
    if len(lines) > 300:
        lines = lines[-300:]
    pathlib.Path("signals/explosion_alerts.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Historial de alertas restaurado: {len(lines)} lineas")
else:
    print("Sin historial de alertas previo.")
PY
