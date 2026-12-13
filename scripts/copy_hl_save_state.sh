#!/usr/bin/env bash
# Fast-forward copy_hl/ on detector-state. Never force-pushes and never
# replaces files outside copy_hl/. Other workflows may move the branch;
# this script rebases onto the new tip and retries.
set -euo pipefail

if [[ "${GITHUB_ACTIONS:-}" != "true" ]]; then
  echo "copy_hl_save_state.sh solo hace push en GitHub Actions."
  exit 0
fi

cd "$(dirname "$(readlink -f "$0")")/.."
export GIT_TERMINAL_PROMPT=0

BASE="${COPY_HL_BASE:-$(pwd)/copy_hl_state}"
if [[ ! -s "$BASE/state.json" ]]; then
  echo "Falta state.json; no se guarda copy_hl." >&2
  exit 1
fi

python3 - "$BASE" <<'PY'
import os, sys
from pathlib import Path
base = Path(sys.argv[1])
names = ("COPYHL_WEBHOOK_TOKEN", "GITHUB_TOKEN", "EXPLOSION_WEBHOOK_AUTH", "EXPLOSION_WEBHOOK_URL")

def abort(text, label):
    for name in names:
        raw = os.environ.get(name) or ""
        if len(raw) >= 8 and raw in text:
            print(f"{label} contiene el valor de {name}; no se guarda", file=sys.stderr)
            sys.exit(1)

for path in base.rglob("*"):
    if not path.is_file() or path.name == ".lock":
        continue
    rel = path.relative_to(base).as_posix()
    if rel.startswith("."):
        continue
    abort(path.read_text(encoding="utf-8", errors="replace"), rel)
print("copy_hl sin secretos")
PY

export GIT_AUTHOR_NAME="github-actions[bot]"
export GIT_AUTHOR_EMAIL="41898282+github-actions[bot]@users.noreply.github.com"
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME"
export GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"

fetch_tip() {
  git fetch --no-tags --depth=1 origin "+refs/heads/detector-state:refs/remotes/origin/detector-state" >&2
  git rev-parse refs/remotes/origin/detector-state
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
    git update-index --add --cacheinfo "100644,${blob},copy_hl/${rel}"
  }
  add_one state.json "$BASE/state.json"
  add_one dropped.json "$BASE/dropped.json"
  add_one pool_changes.csv "$BASE/pool_changes.csv"
  add_one heartbeat.json "$BASE/heartbeat.json"
  add_one config.json "$BASE/config.json"
  add_one paper_books.jsonl "$BASE/paper_books.jsonl"
  add_one events.jsonl "$BASE/events.jsonl"
  local sub f base
  for sub in events outbox; do
    if [[ -d "$BASE/$sub" ]]; then
      while IFS= read -r f; do
        base=$(basename "$f")
        case "$base" in
          *.jsonl) add_one "$sub/$base" "$f" ;;
          *) echo "Fichero copy_hl no guardado: $f" ;;
        esac
      done < <(find "$BASE/$sub" -type f | sort)
    fi
  done
  local tree commit
  tree=$(git write-tree)
  unset GIT_INDEX_FILE
  rm -f "$index"
  local msg="chore: actualizar estado copy_hl"
  if [[ -n "${GITHUB_RUN_ID:-}" ]]; then
    msg="$msg (run ${GITHUB_RUN_ID})"
  fi
  commit=$(git commit-tree "$tree" -p "$parent" -m "$msg")
  if [[ ! "$commit" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Commit copy_hl inválido." >&2
    return 1
  fi
  printf '%s' "$commit"
}

pushed=0
for i in 1 2 3 4 5 6; do
  if ! parent=$(fetch_tip); then
    echo "No se pudo leer detector-state (intento ${i})." >&2
    sleep $((i * 2))
    continue
  fi
  commit=$(build_commit "$parent")
  if git push origin "${commit}:refs/heads/detector-state"; then
    echo "copy_hl guardado en detector-state (${commit})."
    pushed=1
    break
  fi
  echo "Push de copy_hl rechazado (intento ${i}). Se reintenta sobre el tip nuevo."
  sleep $((i * 2))
done

if [[ "$pushed" -ne 1 ]]; then
  echo "No se pudo guardar copy_hl en detector-state." >&2
  exit 1
fi
