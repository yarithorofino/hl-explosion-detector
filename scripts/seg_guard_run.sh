#!/usr/bin/env bash
# Un turno del vigilante (~5 h 45). Al salir encola el siguiente.
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")/.."
export PYTHONUNBUFFERED=1
export SEG_GUARD_BASE="${SEG_GUARD_BASE:-$PWD/seg_guard_state}"
export SEG_LIVE_STATE="${SEG_LIVE_STATE:-$PWD/seg_live_state/state.json}"

bash scripts/seg_guard_restore_state.sh

save() {
  if [[ "${GITHUB_ACTIONS:-}" == "true" ]]; then
    bash scripts/seg_guard_save_state.sh || echo "Aviso: el guardado de seg_guard falló; se reintenta al salir."
  fi
}

maybe_engine() {
  local flag="${SEG_GUARD_RUN_ENGINE:-1}"
  if [[ "$flag" == "0" || "$flag" == "false" || "$flag" == "no" ]]; then
    return 0
  fi
  local key
  key=$(python3 -c 'from seg_live.schedule import due_from_file; import os; print(due_from_file(os.environ["SEG_GUARD_BASE"] + "/engine_hours.json") or "")') || return 0
  if [[ -z "$key" ]]; then
    return 0
  fi
  python3 -c 'from seg_live.schedule import remember_hour; import os, sys; remember_hour(os.environ["SEG_GUARD_BASE"] + "/engine_hours.json", sys.argv[1])' "$key" || return 0
  echo "motor para la vela ${key}"
  # Sin caché la primera pasada puede pasar de 10 min (sigue en 840/min).
  # El cron del piloto tiene 25 min; aquí se usa el mismo techo.
  cache="${SEG_LIVE_BASE:-$PWD/seg_live_state}/market.json"
  limit=600
  if [[ ! -s "$cache" ]]; then
    limit=1500
  fi
  if timeout "$limit" bash scripts/seg_live_run.sh; then
    echo "motor de la vela ${key} terminó"
  else
    echo "motor de la vela ${key} terminó con error; la vela no se repite en este turno"
  fi
}

python3 -u -m seg_guard.watch &
pid=$!
cleanup() {
  if kill -0 "$pid" 2>/dev/null; then
    kill "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  fi
  save || true
}
trap cleanup EXIT INT TERM

py_start=$(date +%s)
alive_s=$py_start
while kill -0 "$pid" 2>/dev/null; do
  sleep 60
  if ! kill -0 "$pid" 2>/dev/null; then
    break
  fi
  alive_s=$(date +%s)
  maybe_engine || true
  now=$(date +%s)
  if [[ -z "${last_save:-}" || $((now - last_save)) -ge 600 ]]; then
    save || true
    last_save=$now
  fi
done
set +e
wait "$pid"
py_rc=$?
set -e
trap - EXIT
save || true

elapsed=$(( alive_s - py_start ))
chain_ok=$(python3 -c 'from seg_live.schedule import should_chain; import os, sys; print("si" if should_chain(int(sys.argv[1]), int(os.environ.get("SEG_GUARD_MIN_CHAIN", "600")), os.environ.get("SEG_GUARD_NO_CHAIN", "")) else "no")' "$elapsed") || chain_ok="no"
if [[ "$chain_ok" != "si" ]]; then
  echo "No se reencadena (turno de ${elapsed}s, mínimo ${SEG_GUARD_MIN_CHAIN:-600}s). El cron de 30 min es la red."
  exit "$py_rc"
fi
if [[ "${GITHUB_ACTIONS:-}" != "true" || -z "${GITHUB_TOKEN:-}" || -z "${GITHUB_REPOSITORY:-}" ]]; then
  echo "Sin dispatch: fuera de Actions o sin token."
  exit 0
fi

code=$(curl -sS -o /tmp/seg_guard_dispatch.json -w "%{http_code}" \
  -X POST \
  -H "Authorization: Bearer ${GITHUB_TOKEN}" \
  -H "Accept: application/vnd.github+json" \
  "https://api.github.com/repos/${GITHUB_REPOSITORY}/actions/workflows/seg_guard.yml/dispatches" \
  -d '{"ref":"main"}') || code="000"
if [[ "$code" == "204" ]]; then
  echo "Siguiente turno del vigilante encolado."
else
  echo "No se pudo encolar el siguiente turno (HTTP ${code}). El cron de 30 min es la red."
fi
exit "$py_rc"
