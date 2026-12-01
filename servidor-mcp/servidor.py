"""Servidor MCP da Central de Salas (Streamable HTTP, revisao 2026-07-28).

Tres tools (listar_salas, consultar_disponibilidade, reservar_sala), um resource
(politica://uso) e o ciclo de MRTR na reserva. O conflito de horario vira um
resolver que devolve Elicit: o SDK transforma isso em resultType input_required,
sela o requestState com AES-256-GCM (chave de REQUEST_STATE_SECRET) e, no retry,
verifica a integridade antes de qualquer handler rodar.

    REQUEST_STATE_SECRET=... python servidor-mcp/servidor.py
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Literal

import uvicorn
from pydantic import BaseModel, Field, create_model

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resolve import Elicit, ElicitationResult, Resolve
from mcp.server.elicitation import AcceptedElicitation
from mcp.server.request_state import RequestStateSecurity

RAIZ = Path(__file__).resolve().parent.parent
DADOS = RAIZ / "dados"

PORTA = int(os.environ.get("MCP_PORT", "7301"))
HOST = os.environ.get("MCP_HOST", "127.0.0.1")
TTL_REQUEST_STATE = 600.0  # 10 minutos, dentro da faixa de 5 a 30 exigida

FUSO_SP = timezone(timedelta(hours=-3))
ABERTURA = time(8, 0)
FECHAMENTO = time(20, 0)
DURACAO_MAXIMA = timedelta(hours=2)
MAX_ALTERNATIVAS = 3

ERRO_SALA = "Sala inexistente: {}"
ERRO_JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
ERRO_DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"
ERRO_INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"
ERRO_SEM_ALTERNATIVA = "Sem alternativas disponiveis no intervalo"

log = logging.getLogger("central-de-salas")


# --- dominio ------------------------------------------------------------------

SALAS: list[dict[str, Any]] = json.loads((DADOS / "salas.json").read_text(encoding="utf-8"))
SALAS_POR_ID = {s["id"]: s for s in SALAS}
# Persistencia em memoria: reservas criadas valem ate o processo terminar.
RESERVAS: list[dict[str, Any]] = json.loads((DADOS / "reservas.json").read_text(encoding="utf-8"))
POLITICA_TEXTO = (DADOS / "politica-de-uso.md").read_text(encoding="utf-8")
POLITICA_VERSAO = POLITICA_TEXTO.splitlines()[0].split(":", 1)[1].strip()


def _instante(valor: str) -> datetime:
    try:
        dt = datetime.fromisoformat(valor)
    except ValueError:
        raise ToolError(f"Data/hora invalida: {valor}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=FUSO_SP)
    return dt


def validar_pedido(sala: str, inicio: str, fim: str) -> tuple[datetime, datetime]:
    """Aplica as regras da politica. Levanta ToolError com a mensagem exata do contrato."""
    if sala not in SALAS_POR_ID:
        raise ToolError(ERRO_SALA.format(sala))
    ini, fi = _instante(inicio), _instante(fim)
    if fi <= ini:
        raise ToolError(ERRO_INTERVALO)
    ini_sp, fim_sp = ini.astimezone(FUSO_SP), fi.astimezone(FUSO_SP)
    dentro = lambda d: ABERTURA <= d.timetz().replace(tzinfo=None) <= FECHAMENTO  # noqa: E731
    if not (dentro(ini_sp) and dentro(fim_sp) and ini_sp.date() == fim_sp.date()):
        raise ToolError(ERRO_JANELA)
    if fi - ini > DURACAO_MAXIMA:
        raise ToolError(ERRO_DURACAO)
    return ini, fi


def conflitos(sala: str, ini: datetime, fi: datetime) -> list[dict[str, Any]]:
    return [
        r
        for r in RESERVAS
        if r["sala"] == sala and _instante(r["inicio"]) < fi and ini < _instante(r["fim"])
    ]


def alternativas(sala: str, ini: datetime, fi: datetime) -> list[str]:
    """Salas livres no intervalo, capacidade >= a pedida, por capacidade e id, no maximo tres."""
    minimo = SALAS_POR_ID[sala]["capacidade"]
    livres = [
        s
        for s in SALAS
        if s["id"] != sala and s["capacidade"] >= minimo and not conflitos(s["id"], ini, fi)
    ]
    livres.sort(key=lambda s: (s["capacidade"], s["id"]))
    return [s["id"] for s in livres[:MAX_ALTERNATIVAS]]


def criar_reserva(sala: str, inicio: str, fim: str, responsavel: str) -> dict[str, Any]:
    maior = max((int(r["id"].split("-")[1]) for r in RESERVAS), default=0)
    reserva = {"id": f"res-{maior + 1:04d}", "sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel}
    RESERVAS.append(reserva)
    return reserva


# --- contratos de saida ---------------------------------------------------------


class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


class Escolha(BaseModel):
    """Base da elicitation. O schema real restringe `sala` as alternativas calculadas."""

    sala: str


def schema_de_escolha(opcoes: list[str]) -> type[Escolha]:
    # Literal vira enum (ou const, com uma unica opcao) no requestedSchema.
    tipo = Literal[tuple(opcoes)]  # type: ignore[valid-type]
    return create_model(
        "Escolha",
        __base__=Escolha,
        sala=(tipo, Field(title="Sala", description="Sala alternativa escolhida")),
    )


# --- servidor -------------------------------------------------------------------


def _segredo() -> str:
    segredo = os.environ.get("REQUEST_STATE_SECRET", "")
    try:
        tamanho = len(bytes.fromhex(segredo))
    except ValueError:
        tamanho = len(segredo.encode())
    if tamanho < 32:
        sys.exit(
            "REQUEST_STATE_SECRET ausente ou com menos de 32 bytes. Gere com:\n"
            '  export REQUEST_STATE_SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))")'
        )
    return segredo


mcp = MCPServer(
    name="central-de-salas",
    version="1.0.0",
    request_state_security=RequestStateSecurity(keys=[_segredo()], ttl=TTL_REQUEST_STATE),
)


@mcp.tool(description="Lista todas as salas com capacidade e recursos.")
def listar_salas() -> ListaDeSalas:
    return ListaDeSalas(salas=[SalaOut(**s) for s in SALAS])


@mcp.tool(description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam.")
def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
    ini, fi = validar_pedido(sala, inicio, fim)
    em_conflito = [ConflitoOut(**{k: r[k] for k in ("id", "inicio", "fim", "responsavel")}) for r in conflitos(sala, ini, fi)]
    return Disponibilidade(sala=sala, livre=not em_conflito, conflitos=em_conflito)


def escolha_de_sala(sala: str, inicio: str, fim: str) -> Elicit[Escolha] | None:
    """Resolver do MRTR: so pergunta quando ha conflito.

    Roda antes do corpo da tool em toda rodada. Sem conflito devolve None e a
    reserva segue direto; com conflito devolve Elicit, que o SDK entrega ao
    cliente como input_required. No retry ele roda de novo e a resposta do
    cliente so e aceita se a pergunta recalculada for identica a que foi feita.
    """
    ini, fi = validar_pedido(sala, inicio, fim)
    if not conflitos(sala, ini, fi):
        return None
    opcoes = alternativas(sala, ini, fi)
    if not opcoes:
        raise ToolError(ERRO_SEM_ALTERNATIVA)
    return Elicit("A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.", schema_de_escolha(opcoes))


@mcp.tool(description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar.")
def reservar_sala(
    sala: str,
    inicio: str,
    fim: str,
    responsavel: str,
    escolha: Annotated[ElicitationResult[Escolha], Resolve(escolha_de_sala)],
) -> ReservaOut:
    if not isinstance(escolha, AcceptedElicitation):
        # decline ou cancel: conclui normalmente, sem reservar e sem isError.
        return ReservaOut(reservado=False, motivo="recusado")
    destino = sala if escolha.data is None else escolha.data.sala
    ini, fi = validar_pedido(destino, inicio, fim)
    if conflitos(destino, ini, fi):
        raise ToolError(ERRO_SEM_ALTERNATIVA)
    reserva = criar_reserva(destino, inicio, fim, responsavel)
    return ReservaOut(
        reserva=reserva["id"],
        sala=destino,
        inicio=inicio,
        fim=fim,
        responsavel=responsavel,
        politica=POLITICA_VERSAO,
    )


@mcp.resource("politica://uso", name="politica-de-uso", mime_type="text/markdown",
              description="Politica de uso das salas. A primeira linha declara a versao.")
def politica_de_uso() -> str:
    return POLITICA_TEXTO


# --- log de cada request no stderr ----------------------------------------------


class LogDeRequests:
    """ASGI: registra metodo, id e traceparent de todo POST antes do SDK processar.

    Fica na borda HTTP para cobrir tambem os requests que o transporte recusa
    (como os sem _meta obrigatorio), que nunca chegam aos handlers.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        mensagens = []
        corpo = b""
        while True:
            msg = await receive()
            mensagens.append(msg)
            corpo += msg.get("body", b"")
            if not msg.get("more_body"):
                break
        self._registrar(corpo)
        fila = iter(mensagens)

        async def replay() -> dict[str, Any]:
            return next(fila, None) or await receive()

        await self.app(scope, replay, send)

    @staticmethod
    def _registrar(corpo: bytes) -> None:
        try:
            dados = json.loads(corpo)
        except ValueError:
            log.info("request invalido: corpo nao e JSON")
            return
        for item in dados if isinstance(dados, list) else [dados]:
            if not isinstance(item, dict):
                continue
            params = item.get("params") if isinstance(item.get("params"), dict) else {}
            meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
            alvo = params.get("name") or params.get("uri") or "-"
            capacidades = meta.get("io.modelcontextprotocol/clientCapabilities", "-")
            log.info(
                "method=%s id=%s name=%s traceparent=%s clientCapabilities=%s",
                item.get("method"), json.dumps(item.get("id")), alvo, meta.get("traceparent", "-"),
                json.dumps(capacidades, separators=(",", ":")),
            )


def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(name)s %(message)s", force=True)
    app = mcp.streamable_http_app(streamable_http_path="/mcp", json_response=True, stateless_http=True, host=HOST)
    log.info("servidor MCP em http://%s:%d/mcp (politica %s)", HOST, PORTA, POLITICA_VERSAO)
    uvicorn.run(LogDeRequests(app), host=HOST, port=PORTA, log_level="warning")


if __name__ == "__main__":
    main()
