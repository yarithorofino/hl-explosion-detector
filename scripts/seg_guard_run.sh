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

while kill -0 "$pid" 2>/dev/null; do
  sleep 60
  if ! kill -0 "$pid" 2>/dev/null; then
    break
  fi
  now=$(date +%s)
  if [[ -z "${last_save:-}" || $((now - last_save)) -ge 600 ]]; then
    save || true
    last_save=$now
  fi
done
wait "$pid" || true
trap - EXIT
save

chain="${SEG_GUARD_NO_CHAIN:-}"
if [[ "$chain" == "1" || "$chain" == "true" ]]; then
  echo "Sin encadenar (turno de prueba)."
  exit 0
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
exit 0
