#!/usr/bin/env bash
# Copy copy_hl state from branch detector-state into COPY_HL_BASE.
# Other files on that branch are left untouched. A missing branch aborts
# so a later step cannot replace a real state file with the seed.
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")/.."
export GIT_TERMINAL_PROMPT=0

BASE="${COPY_HL_BASE:-$(pwd)/copy_hl_state}"
mkdir -p "$BASE/events" "$BASE/outbox"

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 no está instalado" >&2
  exit 1
fi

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
    if not rel.startswith("copy_hl/"):
        continue
    name = rel[len("copy_hl/"):]
    if not name or ".." in pathlib.PurePosixPath(name).parts:
        continue
    ok = name in {
        "state.json", "dropped.json", "pool_changes.csv", "heartbeat.json",
        "config.json", "paper_books.jsonl", "events.jsonl",
    } or (
        (name.startswith("events/") or name.startswith("outbox/")) and name.endswith(".jsonl")
    )
    if not ok:
        print(f"copy_hl remoto ignorado: {rel}")
        continue
    blob = show(rel)
    if blob is None:
        continue
    dest = base / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(blob)
    n += 1
print(f"copy_hl restaurado: {n} ficheros en {base}")
PY

if [[ ! -s "$BASE/state.json" ]]; then
  echo "detector-state no tiene copy_hl/state.json. Se usa la semilla del repositorio."
  cp copy_hl/state.seed.json "$BASE/state.json"
fi
if [[ ! -s "$BASE/config.json" ]]; then
  cp copy_hl/config.json "$BASE/config.json"
fi
echo "Estado copy_hl listo en $BASE"
