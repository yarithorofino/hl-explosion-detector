#!/usr/bin/env bash
# Restaura el piloto, hace una pasada y guarda solo seg_live/ en detector-state.
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")/.."
BASE="${SEG_LIVE_BASE:-$(pwd)/seg_live_state}"
export SEG_LIVE_BASE="$BASE"
export PYTHONUNBUFFERED=1

bash scripts/seg_live_restore_state.sh
python3 -m seg_live.run
bash scripts/seg_live_save_state.sh

# Aviso opcional. La URL es un secreto: no se imprime, y el cuerpo solo lleva el resumen.
if [[ -n "${SEG_NOTIFY_URL:-}" && -s "$BASE/summary.json" ]]; then
  if curl -sS -m 15 -o /dev/null -X POST -H "Content-Type: application/json" \
      --data-binary @"$BASE/summary.json" "$SEG_NOTIFY_URL" >/dev/null 2>&1; then
    echo "aviso enviado"
  else
    echo "aviso no enviado"
  fi
fi
