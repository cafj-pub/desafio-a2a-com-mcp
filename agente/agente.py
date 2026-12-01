"""Agente Central de Salas: servidor A2A v1.0 (JSON-RPC) por fora, host MCP por dentro.

Nao ha LLM: o pedido chega em formato fixo e a decisao e por regra. Quem chama o
agente nao tem como saber disso, que e o ponto da opacidade do A2A.

    python agente/agente.py

A ponte fica em `Agente._avancar`: um input_required do MCP vira
TASK_STATE_INPUT_REQUIRED, e o requestState fica em `Agente._pausas`, ligado a
Task, ate o SendMessage de continuacao repetir o tools/call com id novo.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import mcp_types as types
import uvicorn
from mcp.shared.exceptions import MCPError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from host_mcp import HostMCP

PORTA = int(os.environ.get("AGENTE_PORT", "7300"))
HOST = os.environ.get("AGENTE_HOST", "127.0.0.1")
URL_PUBLICA = os.environ.get("AGENTE_URL_PUBLICA", f"http://localhost:{PORTA}").rstrip("/")
MCP_URL = os.environ.get("MCP_URL", "http://localhost:7301/mcp")

TOOL_RESERVA = "reservar_sala"
RESOURCE_POLITICA = "politica://uso"

SUBMITTED = "TASK_STATE_SUBMITTED"
WORKING = "TASK_STATE_WORKING"
INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
COMPLETED = "TASK_STATE_COMPLETED"
CANCELED = "TASK_STATE_CANCELED"
FAILED = "TASK_STATE_FAILED"
TERMINAIS = {COMPLETED, CANCELED, FAILED}

# Codigos de erro do A2A v1.0 sobre JSON-RPC.
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS = -32700, -32600, -32601, -32602
TASK_NOT_FOUND, UNSUPPORTED_OPERATION = -32001, -32004

FORMATO_PEDIDO = "reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"
CAMPOS_PEDIDO = ("sala", "inicio", "fim", "responsavel")
TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")

log = logging.getLogger("agente")

CARD = {
    "name": "Central de Salas",
    "description": "Reserva salas de reuniao da Hill Valley Tech.",
    "provider": {"organization": "Hill Valley Tech", "url": "https://hillvalley.example"},
    "version": "1.0.0",
    "supportedInterfaces": [{"url": f"{URL_PUBLICA}/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
    "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
    "defaultInputModes": ["text/plain"],
    "defaultOutputModes": ["text/plain"],
    "skills": [
        {
            "id": "reservar-sala",
            "name": "Reservar sala",
            "description": "Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
            "tags": ["salas", "agenda"],
            "inputModes": ["text/plain"],
            "outputModes": ["text/plain"],
            "examples": [
                "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
            ],
        }
    ],
}


class ErroA2A(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _id(prefixo: str) -> str:
    return f"{prefixo}-{secrets.token_hex(6)}"


def ler_pedido(texto: str) -> dict[str, str] | None:
    m = re.match(r"^\s*reservar\s+(.*)$", texto, re.DOTALL)
    if not m:
        return None
    pares = dict(re.findall(r"(\w+)=(.*?)(?=\s+\w+=|\s*$)", m.group(1)))
    if any(not pares.get(c) for c in CAMPOS_PEDIDO):
        return None
    return {c: pares[c] for c in CAMPOS_PEDIDO}


def ler_escolha(texto: str) -> str | None:
    m = re.match(r"^\s*escolha=(\S+)\s*$", texto)
    return m.group(1) if m else None


def novo_traceparent(cabecalho: str | None, anterior: str | None) -> str:
    """Mesmo trace-id do cliente A2A (ou o ja associado a Task), span-id novo por request MCP."""
    for candidato in (cabecalho, anterior):
        m = TRACEPARENT.match((candidato or "").strip().lower())
        if m:
            return f"00-{m.group(1)}-{secrets.token_hex(8)}-{m.group(3)}"
    return f"00-{secrets.token_hex(16)}-{secrets.token_hex(8)}-01"


@dataclass
class Pausa:
    """O que o agente guarda de uma Task interrompida. Nunca sai em resposta A2A.

    `request_state` e opaco: guardado e ecoado byte a byte, nunca aberto.
    """

    chave: str
    request_state: str
    opcoes: list[str]
    argumentos: dict[str, str]
    politica: str


class Agente:
    def __init__(self, host: HostMCP) -> None:
        self.host = host
        self._tasks: dict[str, dict[str, Any]] = {}
        self._pausas: dict[str, Pausa] = {}
        self._traces: dict[str, str] = {}
        self._travas: dict[str, asyncio.Lock] = {}

    # --- metodos A2A ------------------------------------------------------------

    async def send_message(self, params: dict[str, Any], traceparent: str | None) -> dict[str, Any]:
        mensagem = params.get("message")
        if not isinstance(mensagem, dict) or not isinstance(mensagem.get("parts"), list):
            raise ErroA2A(INVALID_PARAMS, "params.message com parts e obrigatorio")
        texto = " ".join(p.get("text", "") for p in mensagem["parts"] if isinstance(p, dict)).strip()
        task_id = mensagem.get("taskId")
        if task_id is None:
            return await self._abrir(mensagem, texto, traceparent)
        task = self._tasks.get(task_id)
        if task is None:
            raise ErroA2A(TASK_NOT_FOUND, f"Task nao encontrada: {task_id}")
        async with self._travas[task_id]:
            estado = task["status"]["state"]
            if estado in TERMINAIS:
                raise ErroA2A(UNSUPPORTED_OPERATION, f"Task {task_id} esta em estado terminal ({estado})")
            if estado != INPUT_REQUIRED:
                raise ErroA2A(UNSUPPORTED_OPERATION, f"Task {task_id} nao esta aguardando entrada ({estado})")
            task["history"].append(mensagem)
            await self._continuar(task, texto, traceparent)
        return {"task": task}

    def get_task(self, params: dict[str, Any]) -> dict[str, Any]:
        task = self._tasks.get(params.get("id", ""))
        if task is None:
            raise ErroA2A(TASK_NOT_FOUND, f"Task nao encontrada: {params.get('id')}")
        return {"task": task}

    # --- ciclo de vida da Task ----------------------------------------------------

    async def _abrir(self, mensagem: dict[str, Any], texto: str, traceparent: str | None) -> dict[str, Any]:
        task_id = _id("task")
        task = {
            "id": task_id,
            "contextId": mensagem.get("contextId") or _id("ctx"),
            "status": {"state": SUBMITTED},
            "history": [mensagem],
            "artifacts": [],
        }
        self._tasks[task_id] = task
        self._travas[task_id] = asyncio.Lock()
        self._traces[task_id] = novo_traceparent(traceparent, None)
        async with self._travas[task_id]:
            pedido = ler_pedido(texto)
            if pedido is None:
                self._status(task, FAILED, f"Pedido invalido. Use: {FORMATO_PEDIDO}")
                return {"task": task}
            self._status(task, WORKING)
            try:
                tp = self._trace(task_id, traceparent)
                # Descoberta em runtime: a tool de reserva tem de constar do tools/list.
                nomes = {t.name for t in await self.host.listar_tools(tp)}
                if TOOL_RESERVA not in nomes:
                    self._status(task, FAILED, f"O servidor MCP nao oferece a tool {TOOL_RESERVA}")
                    return {"task": task}
                politica = await self.host.ler_resource(RESOURCE_POLITICA, self._trace(task_id, traceparent))
                versao = politica.splitlines()[0].split(":", 1)[1].strip() if politica else ""
                resultado = await self.host.chamar_tool(TOOL_RESERVA, pedido, self._trace(task_id, traceparent))
            except MCPError as e:
                self._status(task, FAILED, f"Erro do servidor MCP ({e.error.code}): {e.error.message}")
                return {"task": task}
            self._avancar(task, resultado, pedido, versao)
        return {"task": task}

    async def _continuar(self, task: dict[str, Any], texto: str, traceparent: str | None) -> None:
        pausa = self._pausas[task["id"]]
        escolha = ler_escolha(texto)
        if escolha == "recusar":
            resposta = types.ElicitResult(action="decline")
        elif escolha in pausa.opcoes:
            resposta = types.ElicitResult(action="accept", content={"sala": escolha})
        else:
            # Fora do enum: a Task continua pausada e a lista e repetida.
            self._status(task, INPUT_REQUIRED, self._linha_alternativas(pausa.opcoes))
            return
        self._status(task, WORKING)
        try:
            # O retry: mesmo tools/call, id de JSON-RPC novo (gerado pelo SDK),
            # inputResponses com a chave que veio no inputRequests e o
            # requestState ecoado sem modificacao.
            resultado = await self.host.chamar_tool(
                TOOL_RESERVA,
                pausa.argumentos,
                self._trace(task["id"], traceparent),
                input_responses={pausa.chave: resposta},
                request_state=pausa.request_state,
            )
        except MCPError as e:
            self._pausas.pop(task["id"], None)
            self._status(task, FAILED, f"Erro do servidor MCP ({e.error.code}): {e.error.message}")
            return
        self._pausas.pop(task["id"], None)
        self._avancar(task, resultado, pausa.argumentos, pausa.politica, recusou=escolha == "recusar")

    def _avancar(
        self,
        task: dict[str, Any],
        resultado: types.CallToolResult | types.InputRequiredResult,
        argumentos: dict[str, str],
        politica: str,
        recusou: bool = False,
    ) -> None:
        """A ponte: traduz o resultado MCP no proximo estado da Task."""
        if isinstance(resultado, types.InputRequiredResult):
            pausa = self._pausa_de(resultado, argumentos, politica)
            if pausa is None:
                self._status(task, FAILED, "O servidor MCP pediu uma entrada que este agente nao sabe repassar")
                return
            self._pausas[task["id"]] = pausa
            self._status(task, INPUT_REQUIRED, self._linha_alternativas(pausa.opcoes))
            return
        texto = " ".join(c.text for c in resultado.content if isinstance(c, types.TextContent))
        if resultado.is_error:
            self._status(task, FAILED, texto)
            return
        dados = resultado.structured_content or {}
        if recusou or not dados.get("reservado"):
            self._status(task, CANCELED, "Reserva recusada: nenhuma sala foi reservada.")
            return
        reserva = {
            "reserva": dados.get("reserva"),
            "sala": dados.get("sala"),
            "inicio": dados.get("inicio"),
            "fim": dados.get("fim"),
            "responsavel": dados.get("responsavel"),
            "politica": politica,
        }
        task["artifacts"] = [{"artifactId": _id("art"), "name": "reserva", "parts": [{"text": json.dumps(reserva)}]}]
        self._status(task, COMPLETED, f"Reserva {reserva['reserva']} confirmada na {reserva['sala']}.")

    @staticmethod
    def _pausa_de(resultado: types.InputRequiredResult, argumentos: dict[str, str], politica: str) -> Pausa | None:
        pedidos = resultado.input_requests or {}
        if len(pedidos) != 1 or not resultado.request_state:
            return None
        chave, pedido = next(iter(pedidos.items()))
        if not isinstance(pedido, types.ElicitRequest) or not isinstance(pedido.params, types.ElicitRequestFormParams):
            return None
        campo = (pedido.params.requested_schema.get("properties") or {}).get("sala") or {}
        opcoes = list(campo.get("enum") or ([campo["const"]] if "const" in campo else []))
        if not opcoes:
            return None
        return Pausa(chave, resultado.request_state, opcoes, dict(argumentos), politica)

    @staticmethod
    def _linha_alternativas(opcoes: list[str]) -> str:
        return "alternativas: " + ", ".join(opcoes)

    def _trace(self, task_id: str, cabecalho: str | None) -> str:
        tp = novo_traceparent(cabecalho, self._traces.get(task_id))
        self._traces[task_id] = tp
        return tp

    @staticmethod
    def _status(task: dict[str, Any], estado: str, texto: str | None = None) -> None:
        status: dict[str, Any] = {"state": estado}
        if texto is not None:
            msg = {
                "messageId": _id("msg"),
                "role": "ROLE_AGENT",
                "parts": [{"text": texto}],
                "taskId": task["id"],
                "contextId": task["contextId"],
            }
            status["message"] = msg
            task["history"].append(msg)
        task["status"] = status
        log.info("task=%s estado=%s%s", task["id"], estado, f" msg={texto!r}" if texto else "")


# --- HTTP -----------------------------------------------------------------------


def _erro(id_: Any, code: int, message: str) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}})


def criar_app() -> Starlette:
    estado: dict[str, Agente] = {}

    @asynccontextmanager
    async def ciclo(_app: Starlette):  # type: ignore[no-untyped-def]
        async with HostMCP(MCP_URL) as host:
            estado["agente"] = Agente(host)
            log.info("agente A2A em %s/a2a, falando MCP com %s", URL_PUBLICA, MCP_URL)
            yield

    async def card(_request: Request) -> JSONResponse:
        return JSONResponse(CARD)

    async def rpc(request: Request) -> JSONResponse:
        try:
            corpo = json.loads(await request.body())
        except ValueError:
            return _erro(None, PARSE_ERROR, "JSON invalido")
        if not isinstance(corpo, dict) or corpo.get("jsonrpc") != "2.0" or not isinstance(corpo.get("method"), str):
            return _erro(corpo.get("id") if isinstance(corpo, dict) else None, INVALID_REQUEST, "Request JSON-RPC invalido")
        id_, metodo, params = corpo.get("id"), corpo["method"], corpo.get("params") or {}
        agente = estado["agente"]
        try:
            if metodo == "SendMessage":
                resultado = await agente.send_message(params, request.headers.get("traceparent"))
            elif metodo == "GetTask":
                resultado = agente.get_task(params)
            else:
                return _erro(id_, METHOD_NOT_FOUND, f"Metodo nao suportado: {metodo}")
        except ErroA2A as e:
            return _erro(id_, e.code, e.message)
        return JSONResponse({"jsonrpc": "2.0", "id": id_, "result": resultado})

    return Starlette(
        routes=[
            Route("/.well-known/agent-card.json", card, methods=["GET"]),
            Route("/a2a", rpc, methods=["POST"]),
        ],
        lifespan=ciclo,
    )


def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(name)s %(message)s", force=True)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    uvicorn.run(criar_app(), host=HOST, port=PORTA, log_level="warning")


if __name__ == "__main__":
    main()
