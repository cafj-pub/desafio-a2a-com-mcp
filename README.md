# A Ponte: um agente A2A com MCP por dentro

Entrega do desafio do módulo **Desenvolvimento de Agentes com IA**. São dois processos Python separados:

| Processo | Porta | Endpoint | Papel |
|---|---|---|---|
| `servidor-mcp/servidor.py` | 7301 | `POST /mcp` (Streamable HTTP, MCP 2026-07-28) | Servidor MCP: 3 tools, 1 resource, MRTR na reserva |
| `agente/agente.py` | 7300 | `POST /a2a` (A2A v1.0, JSON-RPC 2.0) e `GET /.well-known/agent-card.json` | Agente: servidor A2A por fora, host MCP por dentro |

Stack: Python 3.10+, SDK oficial `mcp==2.3.0` (v2, revisão 2026-07-28 da spec) nos dois lados, Starlette e Uvicorn no agente. As versões estão travadas no [pyproject.toml](pyproject.toml). Não há LLM nem SDK de provedor de LLM: o agente interpreta o pedido em formato fixo e decide por regra.

## Como rodar

A partir de um clone limpo, com Python 3.10 ou superior:

```bash
git clone https://github.com/cafj-pub/desafio-a2a-com-mcp.git
cd desafio-a2a-com-mcp

python3 -m venv .venv
.venv/bin/pip install .
```

A chave de integridade do `requestState` vem **só** da variável de ambiente `REQUEST_STATE_SECRET` e precisa ter pelo menos 32 bytes aleatórios. O servidor MCP se recusa a subir sem ela. Gere a sua e exporte no shell que vai subir o servidor. Não use um valor fixo, nem o versione:

```bash
export REQUEST_STATE_SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))")
```

Suba cada processo em um terminal (o stderr do servidor MCP fica visível no terminal 1):

```bash
# terminal 1: servidor MCP em http://localhost:7301/mcp
export REQUEST_STATE_SECRET=...   # o valor gerado acima
.venv/bin/python servidor-mcp/servidor.py

# terminal 2: agente A2A em http://localhost:7300/a2a
.venv/bin/python agente/agente.py
```

Se preferir, `./subir.sh` sobe os dois em segundo plano, com o stderr em `logs/servidor-mcp.log` e `logs/agente.log`. Para encerrar, use `./subir.sh parar`.

Com os dois processos recém-iniciados, rode o validador:

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

Variáveis opcionais, todas com os valores padrão do enunciado: `MCP_PORT` (7301), `MCP_HOST` (127.0.0.1), `AGENTE_PORT` (7300), `AGENTE_HOST` (127.0.0.1), `MCP_URL` (`http://localhost:7301/mcp`) e `AGENTE_URL_PUBLICA` (`http://localhost:7300`, usada no card).

### O que procurar no stderr do servidor MCP

Cada request recebido gera uma linha com método, id, alvo, traceparent e capabilities declaradas:

```
central-de-salas method=tools/list id=1 name=- traceparent=00-<trace-id do validador>-0c85401e3b9479f4-01 clientCapabilities={"elicitation":{"form":{}}}
central-de-salas method=resources/read id=2 name=politica://uso traceparent=00-<trace-id do validador>-58457d8f632c5bd0-01 ...
central-de-salas method=tools/call id=3 name=reservar_sala traceparent=00-<trace-id do validador>-e42317d4c20705d4-01 ...
central-de-salas method=tools/call id=6 name=reservar_sala ...   <- pedido que recebeu input_required
central-de-salas method=tools/call id=7 name=reservar_sala ...   <- retry da mesma Task, com id novo
```

O log fica na borda HTTP (`LogDeRequests` em [servidor-mcp/servidor.py](servidor-mcp/servidor.py)), antes do SDK, para registrar também os requests que o transporte recusa, como os que chegam sem `_meta`.

## Onde a ponte acontece

A ponte está em [agente/agente.py](agente/agente.py), no método `Agente._avancar` (linha 239). O agente chama o MCP pelo `HostMCP.chamar_tool` ([agente/host_mcp.py:75](agente/host_mcp.py#L75)) sempre com `allow_input_required=True` e sem callback de elicitation, então o `input_required` chega cru até ele. Quando o resultado é um `InputRequiredResult`, `_avancar` (linha 248) extrai a única entrada de `inputRequests`, sua chave e o `enum` do `requestedSchema`. Com isso monta uma `Pausa` (chave, `requestState` opaco, opções, argumentos originais e versão da política) e a guarda em `self._pausas[task_id]` (linha 253). Em seguida coloca a Task em `TASK_STATE_INPUT_REQUIRED` com a mensagem `alternativas: <ids>`. O `requestState` nunca sai do agente: não vai para a Task, o histórico, o artifact nem o card. A volta acontece em `Agente._continuar` (linha 209). O `SendMessage` com `taskId` e `escolha=<id>` vira um `ElicitResult` `accept` (ou `decline`, para `escolha=recusar`). O agente então repete o `tools/call` original com `inputResponses` sob a mesma chave e o `requestState` ecoado byte a byte (linha 230). O SDK gera um id de JSON-RPC novo para esse request. Uma escolha fora do `enum` não chega ao servidor: a Task continua pausada e a lista é repetida.

No servidor, o outro lado da costura é o resolver `escolha_de_sala` ([servidor-mcp/servidor.py:206](servidor-mcp/servidor.py#L206)), injetado em `reservar_sala` via `Annotated[ElicitationResult[Escolha], Resolve(escolha_de_sala)]`. Sem conflito ele devolve `None` e a reserva segue direto. Com conflito devolve `Elicit(...)`, e o SDK transforma isso em `resultType: "input_required"`. No retry, o SDK verifica o `requestState` antes de qualquer handler, roda o resolver de novo e entrega a resposta ao corpo da tool, que reserva a sala escolhida ou conclui com `reservado: false` na recusa.

## Decisões técnicas

**Proteção do `requestState`.** Usei o utilitário do próprio SDK, `RequestStateSecurity(keys=[REQUEST_STATE_SECRET], ttl=600)`, instalado pelo `MCPServer` como middleware `RequestStateBoundary`. Cada `requestState` emitido é um envelope de claims cifrado e autenticado com **AES-256-GCM** (AEAD), sob chave derivada do segredo por HKDF-SHA256. Assinar já bastaria; cifrar foi um bônus do utilitário. O envelope carrega:

- `iat` e `exp`, para expiração;
- o método e o nome da tool;
- um digest dos argumentos originais, para amarrar o estado ao request;
- a audiência (`central-de-salas`);
- o progresso do resolver, com o digest da pergunta feita.

Qualquer caractere trocado falha na tag GCM e recebe `-32602 Invalid or expired requestState`. O motivo real (`seal`, `expired`, `request binding`) vai só para o log do servidor. Argumentos adulterados no retry também recebem `-32602`, porque o digest selado não bate. Escolhi rejeitar o estado, um dos dois caminhos aceitos pelo enunciado. O servidor não guarda nada entre o `input_required` e o retry, e a chave vem do ambiente, não do processo. Por isso um retry funciona depois de reiniciar o servidor MCP, desde que ele volte com o mesmo `REQUEST_STATE_SECRET`. O segredo é validado na subida: são exigidos 32 bytes depois de decodificar o hex, ou 32 bytes brutos se o valor não for hex. Nenhum segredo existe no código.

**Validade.** São 10 minutos (`TTL_REQUEST_STATE = 600.0`), dentro da faixa de 5 a 30 minutos.

**Como o SDK reconstrói o pedido.** O cliente reenvia os mesmos `arguments` no retry, como manda a spec. O envelope selado garante que eles são os originais, e o resolver recalcula as alternativas e confere que a pergunta é a mesma que foi feita. Se as alternativas mudaram no meio do caminho (outra Task pegou a sala), o servidor pergunta de novo em vez de aceitar uma resposta velha. O agente trata esse caso como uma nova pausa.

**Estado das Tasks.** Fica em memória no processo do agente: `Agente._tasks` guarda a Task pública (id, contextId, status, histórico e artifacts) e `Agente._pausas` guarda o estado privado da pausa, por `task_id`. `Agente._traces` guarda o traceparent corrente de cada Task, e cada Task tem um `asyncio.Lock` próprio. Por isso duas Tasks pausadas ao mesmo tempo nunca trocam de `requestState`. Estado terminal (`COMPLETED`, `CANCELED`, `FAILED`) é definitivo: um `SendMessage` para uma Task nesse estado recebe erro JSON-RPC `-32004`, e `taskId` desconhecido recebe `-32001`.

**Agente como host MCP.** Uso o `Client` do SDK em modo `2026-07-28`, sem sessão e sem handshake. O próprio SDK carimba em todo request o `_meta` obrigatório e os headers espelhados (`MCP-Protocol-Version`, `Mcp-Method`, `Mcp-Name`). A capability é declarada exatamente como `{"elicitation": {"form": {}}}`. Ajustei isso porque, com callback, o SDK declararia também `url` ([agente/host_mcp.py:36](agente/host_mcp.py#L36)). Em cada Task nova o agente faz, nesta ordem:

1. `tools/list`, para descobrir em runtime que `reservar_sala` existe;
2. `resources/read politica://uso`, para extrair a versão da primeira linha, que vai no campo `politica` do artifact;
3. `tools/call`.

**Trace context.** O `traceparent` do header A2A é propagado no `_meta` de todos os requests MCP daquela Task, com o mesmo trace-id e um span-id novo por request. Ele fica associado à Task, então as continuações sem header mantêm o trace-id. Se o cliente não envia `traceparent`, o agente inicia um trace novo para a Task.

**Erros de execução.** `isError: true` termina a Task em `TASK_STATE_FAILED`, e o texto da tool vai literal para a mensagem de status e para o histórico. Por exemplo: `Error executing tool reservar_sala: Sala inexistente: sala-inexistente`. O prefixo é do SDK.

**Domínio.** Não há ORM nem banco. Salas, reservas e política são lidos de `dados/` na subida, e as reservas novas ficam numa lista em memória. As regras de política, conflito e alternativas vivem só no servidor MCP. O agente não conhece salas: ele só repassa o `enum` que o servidor mandou.

## Saída do validador

Última execução, com os dois processos recém-iniciados (`./subir.sh`) e um `REQUEST_STATE_SECRET` novo:

```
trace-id desta execucao: ca3867b5684480e65dd49bf85f220957
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```
