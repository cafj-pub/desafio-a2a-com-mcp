"""O lado de dentro do agente: host MCP falando Streamable HTTP com o servidor de salas.

Usa o cliente do SDK oficial, com duas escolhas deliberadas:

- `allow_input_required=True` em toda chamada: o agente recebe o input_required cru
  e decide o que fazer com ele (pausar a Task). Nenhum callback responde a
  elicitation por conta propria, entao o ciclo nunca fecha sem passar pelo cliente A2A.
- capability declarada exatamente como `{"elicitation": {"form": {}}}`, sem callback de
  elicitation registrado (o SDK, com callback, declararia form e url).

O SDK carimba em todo request o `_meta` obrigatorio (protocolVersion, clientInfo,
clientCapabilities) e os headers espelhados (MCP-Protocol-Version, Mcp-Method,
Mcp-Name), e gera um id de JSON-RPC novo por request. O traceparent entra pelo
`_meta` de cada chamada.
"""

from __future__ import annotations

from contextlib import AsyncExitStack
from typing import Any

import mcp_types as types
from mcp.client.client import Client
from mcp.client.session import ClientSession

PROTOCOLO = "2026-07-28"
INFO_CLIENTE = types.Implementation(name="agente-central-de-salas", version="1.0.0")


FORM_ONLY = types.ClientCapabilities(elicitation=types.ElicitationCapability(form=types.FormElicitationCapability()))


class _ClienteFormOnly(Client):
    async def _build_session(self, exit_stack: AsyncExitStack) -> ClientSession:
        sessao = await super()._build_session(exit_stack)
        sessao._build_capabilities = lambda _versao: FORM_ONLY  # type: ignore[method-assign]
        return sessao


class HostMCP:
    def __init__(self, url: str) -> None:
        self._cliente = _ClienteFormOnly(
            url,
            mode=PROTOCOLO,
            client_info=INFO_CLIENTE,
            cache=None,
        )

    async def __aenter__(self) -> HostMCP:
        await self._cliente.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._cliente.__aexit__(*exc)

    @property
    def _sessao(self) -> ClientSession:
        return self._cliente.session

    async def listar_tools(self, traceparent: str) -> list[types.Tool]:
        resultado = await self._sessao.send_request(
            types.ListToolsRequest(params=types.PaginatedRequestParams(_meta={"traceparent": traceparent})),
            types.ListToolsResult,
        )
        # Registra os outputSchemas na sessao, para a validacao do resultado do
        # tools/call nao disparar um tools/list proprio, sem o traceparent da Task.
        self._sessao._absorb_tool_listing(resultado, complete=True)
        return resultado.tools

    async def ler_resource(self, uri: str, traceparent: str) -> str:
        resultado = await self._sessao.read_resource(uri, meta={"traceparent": traceparent})
        assert isinstance(resultado, types.ReadResourceResult)
        return "".join(getattr(c, "text", "") for c in resultado.contents)

    async def chamar_tool(
        self,
        nome: str,
        argumentos: dict[str, Any],
        traceparent: str,
        input_responses: types.InputResponses | None = None,
        request_state: str | None = None,
    ) -> types.CallToolResult | types.InputRequiredResult:
        resultado = await self._sessao.call_tool(
            nome,
            argumentos,
            input_responses=input_responses,
            request_state=request_state,
            meta={"traceparent": traceparent},
            allow_input_required=True,
        )
        assert isinstance(resultado, types.CallToolResult | types.InputRequiredResult)
        return resultado
