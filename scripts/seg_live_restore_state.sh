#!/usr/bin/env bash
# Copia seg_live/ desde detector-state. No toca copy_hl/ ni el paper.
# Si la rama no se puede leer, aborta: un estado vacío no debe pisar el real.
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")/.."
export GIT_TERMINAL_PROMPT=0
exec 9>/tmp/hl-detector-state.lock
flock -w 240 9

BASE="${SEG_LIVE_BASE:-$(pwd)/seg_live_state}"
mkdir -p "$BASE"

set +e
REMOTE=$(git ls-remote --heads origin detector-state)
ls_rc=$?
set -e
if [[ $ls_rc -ne 0 ]]; then
  echo "No se pudo consultar detector-state (rc=$ls_rc). Se aborta." >&2
  exit 1
fi
if [[ -z "${REMOTE//[[:space:]]/}" ]]; then
  echo "No existe detector-state. Se aborta para no inventar un estado." >&2
  exit 1
fi

git fetch --no-tags --depth=1 origin "+refs/heads/detector-state:refs/remotes/origin/detector-state"

python3 - "$BASE" <<'PY'
import pathlib, subprocess, sys
base = pathlib.Path(sys.argv[1])
allowed = {"state.json", "fills.jsonl", "events.jsonl", "market.json"}

def show(path):
    p = subprocess.run(["git", "show", f"origin/detector-state:{path}"], capture_output=True)
    if p.returncode != 0:
        return None
    return p.stdout

listing = subprocess.run(
    ["git", "ls-tree", "-r", "--name-only", "origin/detector-state"],
    capture_output=True, text=True,
)
if listing.returncode != 0:
    print("No se pudo listar detector-state.", file=sys.stderr)
    sys.exit(1)

n = 0
for rel in listing.stdout.splitlines():
    if not rel.startswith("seg_live/"):
        continue
    name = rel[len("seg_live/"):]
    if name not in allowed or ".." in pathlib.PurePosixPath(name).parts:
        print(f"seg_live remoto ignorado: {rel}")
        continue
    blob = show(rel)
    if blob is None:
        continue
    dest = base / name
    dest.write_bytes(blob)
    n += 1
print(f"seg_live restaurado: {n} ficheros en {base}")
PY

if [[ ! -s "$BASE/state.json" ]]; then
  echo "detector-state no tiene seg_live/state.json. Se usa la semilla."
  cp seg_live/state.seed.json "$BASE/state.json"
fi
echo "Estado seg_live listo en $BASE"
