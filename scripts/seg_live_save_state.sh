#!/usr/bin/env bash
# Añade un commit sobre detector-state que solo cambia seg_live/.
# No hace force-push y no sustituye copy_hl/ ni el paper. Si el tip se movió, reintenta.
set -euo pipefail

if [[ "${GITHUB_ACTIONS:-}" != "true" ]]; then
  echo "seg_live_save_state.sh solo hace push en GitHub Actions."
  exit 0
fi

cd "$(dirname "$(readlink -f "$0")")/.."
export GIT_TERMINAL_PROMPT=0
exec 9>/tmp/hl-detector-state.lock
flock -w 240 9

BASE="${SEG_LIVE_BASE:-$(pwd)/seg_live_state}"
if [[ ! -s "$BASE/state.json" ]]; then
  echo "Falta state.json; no se guarda seg_live." >&2
  exit 1
fi

python3 - "$BASE" <<'PY'
import json, os, sys
from pathlib import Path
base = Path(sys.argv[1])
names = ("WT_WEBHOOK_URL", "WT_ACTION_CODES", "SEG_NOTIFY_URL", "SEG_KILL_RESET", "COPYHL_WEBHOOK_TOKEN", "GITHUB_TOKEN")

def parts(name):
    raw = os.environ.get(name) or ""
    found = []
    if len(raw) >= 8:
        found.append(raw)
    if name == "WT_ACTION_CODES" and raw.strip():
        try:
            blob = json.loads(raw)
        except json.JSONDecodeError:
            return found
        stack = [blob]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)
            elif isinstance(cur, str) and len(cur) >= 8:
                found.append(cur)
    return found

secrets = []
for name in names:
    secrets.extend(parts(name))

def abort(text, label):
    for raw in secrets:
        if raw and raw in text:
            print(f"{label} contiene un secreto; no se guarda", file=sys.stderr)
            sys.exit(1)

for path in base.rglob("*"):
    if not path.is_file():
        continue
    if path.name not in {"state.json", "fills.jsonl", "events.jsonl", "market.json"}:
        continue
    abort(path.read_text(encoding="utf-8", errors="replace"), path.name)
print("seg_live sin secretos")
PY

export GIT_AUTHOR_NAME="github-actions[bot]"
export GIT_AUTHOR_EMAIL="41898282+github-actions[bot]@users.noreply.github.com"
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME"
export GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"

fetch_tip() {
  # El "+" actualiza el ref local aunque el paper haya reescrito la rama.
  # Git lo anuncia como "(forced update)": es ese ref, no un push forzado.
  # Si el fetch falla, no se devuelve el tip local viejo: eso fingiría
  # haber comprobado el remoto.
  git fetch --no-tags --depth=1 origin "+refs/heads/detector-state:refs/remotes/origin/detector-state" >&2 || return 1
  git rev-parse --verify refs/remotes/origin/detector-state
}

build_commit() {
  local parent="$1"
  local index
  index=$(mktemp)
  export GIT_INDEX_FILE="$index"
  git read-tree "$parent"
  add_one() {
    local rel="$1"
    local file="$2"
    [[ -f "$file" ]] || return 0
    local blob
    blob=$(git hash-object -w "$file")
    git update-index --add --cacheinfo "100644,${blob},seg_live/${rel}"
  }
  add_one state.json "$BASE/state.json"
  add_one fills.jsonl "$BASE/fills.jsonl"
  add_one events.jsonl "$BASE/events.jsonl"
  add_one market.json "$BASE/market.json"
  local tree commit
  tree=$(git write-tree)
  unset GIT_INDEX_FILE
  rm -f "$index"
  local msg="chore: actualizar estado seg_live"
  if [[ -n "${GITHUB_RUN_ID:-}" ]]; then
    msg="$msg (run ${GITHUB_RUN_ID})"
  fi
  commit=$(git commit-tree "$tree" -p "$parent" -m "$msg")
  if [[ ! "$commit" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Commit seg_live inválido." >&2
    return 1
  fi
  printf '%s' "$commit"
}

attempts="${SEG_LIVE_PUSH_ATTEMPTS:-6}"
pause="${SEG_LIVE_PUSH_SLEEP:-2}"
if ! [[ "$attempts" =~ ^[0-9]+$ ]]; then attempts=6; fi
if ! [[ "$pause" =~ ^[0-9]+$ ]]; then pause=2; fi
if (( attempts < 1 )); then attempts=1; fi
if (( attempts > 6 )); then attempts=6; fi
pushed=0
for ((i = 1; i <= attempts; i++)); do
  if ! parent=$(fetch_tip); then
    echo "No se pudo leer detector-state (intento ${i})." >&2
    sleep $((i * pause))
    continue
  fi
  python3 - "$BASE/state.json" "$parent" <<'PY'
import sys
from seg_live.state_io import merge_state_file
merge_state_file(sys.argv[1], sys.argv[2], "seg_live/state.json")
PY
  if [[ -f "$BASE/market.json" ]]; then
    python3 - "$BASE/market.json" "$parent" <<'PY'
import sys
from seg_live.market_cache import merge_market_file
merge_market_file(sys.argv[1], sys.argv[2])
PY
  fi
  commit=$(build_commit "$parent")
  ajeno=$(git diff-tree --name-only -r "$parent" "$commit" | grep -v '^seg_live/' || true)
  if [[ -n "$ajeno" ]]; then
    echo "El commit de seg_live tocaría otra carpeta; no se hace push." >&2
    echo "$ajeno" >&2
    exit 1
  fi
  if git push origin "${commit}:refs/heads/detector-state"; then
    echo "seg_live guardado en detector-state (${commit})."
    pushed=1
    break
  fi
  echo "Push de seg_live rechazado (intento ${i}). Se reintenta sobre el tip nuevo."
  sleep $((i * pause))
done

if [[ "$pushed" -ne 1 ]]; then
  echo "No se pudo guardar seg_live en detector-state." >&2
  exit 1
fi
