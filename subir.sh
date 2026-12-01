#!/usr/bin/env bash
# Sobe o servidor MCP (7301) e o agente A2A (7300) em segundo plano, com logs em logs/.
# Uso: export REQUEST_STATE_SECRET=...; ./subir.sh     (encerrar: ./subir.sh parar)
set -euo pipefail
cd "$(dirname "$0")"
PY=.venv/bin/python
if [[ "${1:-}" == "parar" ]]; then
  pkill -f "servidor-mcp/servidor.py" || true
  pkill -f "agente/agente.py" || true
  exit 0
fi
: "${REQUEST_STATE_SECRET:?exporte REQUEST_STATE_SECRET antes (veja o README)}"
mkdir -p logs
"$PY" servidor-mcp/servidor.py 2> logs/servidor-mcp.log &
"$PY" agente/agente.py 2> logs/agente.log &
sleep 3
echo "servidor MCP: http://localhost:7301/mcp   (stderr em logs/servidor-mcp.log)"
echo "agente A2A:   http://localhost:7300/a2a   (stderr em logs/agente.log)"
