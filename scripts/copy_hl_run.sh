#!/usr/bin/env bash
# One paper copy_hl shift. Restores detector-state, runs the engine, and
# pushes copy_hl/ back without force. A dispatch queues the next shift.
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")/.."
export PYTHONUNBUFFERED=1
export COPY_HL_BASE="${COPY_HL_BASE:-$PWD/copy_hl_state}"

bash scripts/copy_hl_restore_state.sh

save() {
  if [[ "${GITHUB_ACTIONS:-}" == "true" ]]; then
    bash scripts/copy_hl_save_state.sh || echo "Aviso: el guardado de copy_hl falló; se reintenta al salir."
  fi
}

python3 -u copy_hl/copy_hl_live.py &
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
  # The engine flushes every minute; git push is every 10 minutes.
  now=$(date +%s)
  if [[ -z "${last_save:-}" || $((now - last_save)) -ge 600 ]]; then
    save || true
    last_save=$now
  fi
done
wait "$pid" || true
trap - EXIT
save

chain="${COPY_HL_NO_CHAIN:-}"
if [[ "$chain" == "1" || "$chain" == "true" ]]; then
  echo "Sin encadenar (turno de prueba)."
  exit 0
fi
if [[ "${GITHUB_ACTIONS:-}" != "true" || -z "${GITHUB_TOKEN:-}" || -z "${GITHUB_REPOSITORY:-}" ]]; then
  echo "Sin dispatch: fuera de Actions o sin token."
  exit 0
fi

code=$(curl -sS -o /tmp/copy_hl_dispatch.json -w "%{http_code}" \
  -X POST \
  -H "Authorization: Bearer ${GITHUB_TOKEN}" \
  -H "Accept: application/vnd.github+json" \
  "https://api.github.com/repos/${GITHUB_REPOSITORY}/actions/workflows/copy_hl_live.yml/dispatches" \
  -d '{"ref":"main"}') || code="000"
if [[ "$code" == "204" ]]; then
  echo "Siguiente turno de copy_hl encolado."
else
  echo "No se pudo encolar el siguiente turno (HTTP ${code}). El cron de 30 min es la red."
fi
exit 0
