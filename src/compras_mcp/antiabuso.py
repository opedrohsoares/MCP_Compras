"""Proteções antiabuso do transporte HTTP: limite de taxa, fila e tetos.

O servidor hospedado é gratuito e aberto, e a hospedagem tem recursos
contados. Este middleware ASGI fica na frente do FastMCP e põe
teto no que um cliente sozinho, ou todos juntos, conseguem consumir:

- requisições por IP por minuto (qualquer método);
- `tools/call` por IP por minuto e por hora, e um teto global por minuto;
- quantas tools rodam ao mesmo tempo (o resto espera numa fila curta);
- tamanho do corpo do POST e conexões abertas (o uvicorn devolve 503
  acima de `conexoes_max`);
- `GET /mcp` recusado com 405: em modo stateless o servidor não oferece o
  canal servidor → cliente, e sem isso o GET fica pendurado para sempre.

O IP do cliente vem de `X-Real-IP`, que a borda sobrescreve: o Caddy do
servidor oficial (deploy/Caddyfile.mcp-compras) e a borda do Railway
(conferido em produção: o valor mandado pelo cliente é descartado). Atrás de
outra borda, aponte `ANTIABUSO_CABECALHO_IP` para o cabeçalho que ela
controla; de cabeçalhos com lista, como `X-Forwarded-For`, vale o último
valor, o único que o cliente não forja. Sem o cabeçalho, vale o peer da
conexão — que atrás do proxy do Railway muda a cada conexão, e por isso o
padrão não pode ser `X-Forwarded-For`, que o Railway não manda. IPv6 é
agrupado por /64.

Redes compartilhadas por muitos usuários (o conector do claude.ai sai das
faixas da Anthropic) recebem os limites por IP multiplicados por um fator,
porque um IP ali não é uma pessoa.

Tudo é configurável por env (`ANTIABUSO_*`, ver `.env.example`) e o estado
fica em memória: o deploy roda uma réplica só.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import os
import time
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass, field
from typing import Any

import structlog

log = structlog.get_logger(__name__)

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

# Faixa de saída da Anthropic (conector do claude.ai e Claude Code remoto).
_REDES_COMPARTILHADAS_PADRAO = "160.79.104.0/21"


def _env_int(nome: str, padrao: int) -> int:
    valor = os.environ.get(nome, "").strip()
    return int(valor) if valor else padrao


def _env_float(nome: str, padrao: float) -> float:
    valor = os.environ.get(nome, "").strip()
    return float(valor) if valor else padrao


@dataclass(frozen=True, slots=True)
class Limites:
    ativo: bool = True
    requisicoes_por_minuto_ip: int = 120
    tools_por_minuto_ip: int = 30
    tools_por_hora_ip: int = 400
    tools_por_minuto_global: int = 300
    tools_simultaneas: int = 6
    espera_fila_s: float = 20.0
    corpo_max_bytes: int = 128 * 1024
    conexoes_max: int = 64
    fator_rede_compartilhada: int = 10
    redes_compartilhadas: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = field(
        default_factory=lambda: _parse_redes(_REDES_COMPARTILHADAS_PADRAO)
    )
    cabecalho_ip: str = "x-real-ip"

    @classmethod
    def from_env(cls) -> Limites:
        return cls(
            ativo=os.environ.get("ANTIABUSO_ATIVO", "true").strip().lower() != "false",
            requisicoes_por_minuto_ip=_env_int("ANTIABUSO_REQUISICOES_POR_MINUTO_IP", 120),
            tools_por_minuto_ip=_env_int("ANTIABUSO_TOOLS_POR_MINUTO_IP", 30),
            tools_por_hora_ip=_env_int("ANTIABUSO_TOOLS_POR_HORA_IP", 400),
            tools_por_minuto_global=_env_int("ANTIABUSO_TOOLS_POR_MINUTO_GLOBAL", 300),
            tools_simultaneas=_env_int("ANTIABUSO_TOOLS_SIMULTANEAS", 6),
            espera_fila_s=_env_float("ANTIABUSO_ESPERA_FILA_S", 20.0),
            corpo_max_bytes=_env_int("ANTIABUSO_CORPO_MAX_BYTES", 128 * 1024),
            conexoes_max=_env_int("ANTIABUSO_CONEXOES_MAX", 64),
            fator_rede_compartilhada=_env_int("ANTIABUSO_FATOR_REDE_COMPARTILHADA", 10),
            redes_compartilhadas=_parse_redes(
                os.environ.get("ANTIABUSO_REDES_COMPARTILHADAS", _REDES_COMPARTILHADAS_PADRAO)
            ),
            cabecalho_ip=os.environ.get("ANTIABUSO_CABECALHO_IP", "x-real-ip").strip().lower(),
        )


def _parse_redes(texto: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    return tuple(
        ipaddress.ip_network(parte.strip(), strict=False)
        for parte in texto.split(",")
        if parte.strip()
    )


class JanelaFixa:
    """Contador por chave em janelas fixas de `segundos`.

    Memória limitada: passando de `max_chaves`, descarta as janelas vencidas
    e, se ainda não bastar, zera tudo — melhor esquecer contagens do que
    deixar um varredor de IPs crescer o dicionário sem fim.
    """

    def __init__(
        self,
        segundos: float,
        *,
        relogio: Callable[[], float] = time.monotonic,
        max_chaves: int = 50_000,
    ) -> None:
        self.segundos = segundos
        self._relogio = relogio
        self._max_chaves = max_chaves
        self._contagens: dict[str, tuple[int, int]] = {}

    def consumir(self, chave: str, limite: int) -> float:
        """Conta um uso. Devolve 0 se permitido, ou os segundos até liberar."""
        agora = self._relogio()
        janela = int(agora // self.segundos)
        atual, contagem = self._contagens.get(chave, (janela, 0))
        if atual != janela:
            contagem = 0
        if contagem >= limite:
            return (janela + 1) * self.segundos - agora
        self._contagens[chave] = (janela, contagem + 1)
        if len(self._contagens) > self._max_chaves:
            self._podar(janela)
        return 0.0

    def _podar(self, janela: int) -> None:
        self._contagens = {k: v for k, v in self._contagens.items() if v[0] == janela}
        if len(self._contagens) > self._max_chaves:
            self._contagens.clear()


def ip_do_cliente(scope: Scope, cabecalho: str) -> str:
    """IP do cliente: último valor do cabeçalho da borda, ou o peer da conexão."""
    nome = cabecalho.encode("latin-1")
    for chave, valor in scope.get("headers") or []:
        if chave == nome:
            ultimo = valor.decode("latin-1").split(",")[-1].strip()
            if ultimo:
                return ultimo
    cliente = scope.get("client")
    return cliente[0] if cliente else "desconhecido"


def chave_do_ip(ip: str) -> str:
    """Normaliza o IP para chave de limite (IPv6 agrupado por /64)."""
    try:
        endereco = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if endereco.version == 6:
        return str(ipaddress.ip_network(f"{endereco}/64", strict=False))
    return str(endereco)


def mascarar_ip(ip: str) -> str:
    """Forma do IP que vai para o log (LGPD): IPv4 /24, IPv6 /48."""
    try:
        endereco = ipaddress.ip_address(ip)
    except ValueError:
        return "invalido"
    prefixo = 24 if endereco.version == 4 else 48
    return str(ipaddress.ip_network(f"{endereco}/{prefixo}", strict=False))


def _metodos_jsonrpc(corpo: bytes) -> tuple[list[str], list[Any]]:
    """Métodos e ids das mensagens JSON-RPC do corpo (aceita lote)."""
    try:
        dados = json.loads(corpo)
    except (ValueError, UnicodeDecodeError):
        return [], []
    mensagens = dados if isinstance(dados, list) else [dados]
    metodos: list[str] = []
    ids: list[Any] = []
    for mensagem in mensagens:
        if isinstance(mensagem, dict):
            metodos.append(str(mensagem.get("method", "")))
            ids.append(mensagem.get("id"))
    return metodos, ids


class Antiabuso:
    """Middleware ASGI. Ver docstring do módulo."""

    def __init__(
        self,
        app: ASGIApp,
        limites: Limites | None = None,
        *,
        relogio: Callable[[], float] = time.monotonic,
    ) -> None:
        self.app = app
        self.limites = limites or Limites.from_env()
        self._por_minuto = JanelaFixa(60, relogio=relogio)
        self._por_hora = JanelaFixa(3600, relogio=relogio)
        self._fila = asyncio.Semaphore(self.limites.tools_simultaneas)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self.limites.ativo:
            await self.app(scope, receive, send)
            return

        metodo = scope["method"]
        if metodo == "GET" and scope["path"].rstrip("/") == "/mcp":
            await _responder(
                send,
                405,
                {"erro": "este servidor não oferece o canal GET (modo stateless)"},
                extra=[(b"allow", b"POST")],
            )
            return

        ip = ip_do_cliente(scope, self.limites.cabecalho_ip)
        chave = chave_do_ip(ip)
        fator = self._fator(ip)

        espera = self._por_minuto.consumir(
            f"req:{chave}", self.limites.requisicoes_por_minuto_ip * fator
        )
        if espera:
            self._registrar("requisicoes_por_minuto_ip", ip)
            await _responder_429(send, espera, None)
            return

        if metodo != "POST":
            await self.app(scope, receive, send)
            return

        corpo = await _ler_corpo(receive, self.limites.corpo_max_bytes)
        if corpo is None:
            self._registrar("corpo_max_bytes", ip)
            await _responder(send, 413, {"erro": "corpo da requisição grande demais"})
            return

        metodos, ids = _metodos_jsonrpc(corpo)
        n_tools = metodos.count("tools/call")
        if n_tools:
            id_resposta = ids[metodos.index("tools/call")] if len(metodos) == 1 else None
            motivo, espera = self._consumir_tools(chave, fator, n_tools)
            if motivo:
                self._registrar(motivo, ip)
                await _responder_limite_tool(send, espera, id_resposta, motivo)
                return
            # `asyncio.timeout` em vez de `wait_for`: no 3.11 o `wait_for` pode
            # cancelar um acquire que já tinha conseguido a vaga, e a vaga some.
            try:
                async with asyncio.timeout(self.limites.espera_fila_s):
                    await self._fila.acquire()
            except TimeoutError:
                self._registrar("tools_simultaneas", ip)
                await _responder_limite_tool(send, 30.0, id_resposta, "tools_simultaneas")
                return
            try:
                await self.app(scope, _repetir_corpo(corpo, receive), send)
            finally:
                self._fila.release()
            return

        await self.app(scope, _repetir_corpo(corpo, receive), send)

    def _fator(self, ip: str) -> int:
        try:
            endereco = ipaddress.ip_address(ip)
        except ValueError:
            return 1
        for rede in self.limites.redes_compartilhadas:
            if endereco.version == rede.version and endereco in rede:
                return max(1, self.limites.fator_rede_compartilhada)
        return 1

    def _consumir_tools(self, chave: str, fator: int, n: int) -> tuple[str | None, float]:
        limites = self.limites
        verificacoes = (
            (
                "tools_por_minuto_global",
                self._por_minuto,
                "tools:global",
                limites.tools_por_minuto_global,
            ),
            (
                "tools_por_minuto_ip",
                self._por_minuto,
                f"tools:{chave}",
                limites.tools_por_minuto_ip * fator,
            ),
            (
                "tools_por_hora_ip",
                self._por_hora,
                f"tools:{chave}",
                limites.tools_por_hora_ip * fator,
            ),
        )
        for motivo, janela, chave_janela, limite in verificacoes:
            for _ in range(n):
                espera = janela.consumir(chave_janela, limite)
                if espera:
                    return motivo, espera
        return None, 0.0

    def _registrar(self, motivo: str, ip: str) -> None:
        log.warning("antiabuso.limite", motivo=motivo, rede=mascarar_ip(ip))


async def _ler_corpo(receive: Receive, maximo: int) -> bytes | None:
    """Lê o corpo inteiro; None se passar de `maximo` bytes."""
    partes: list[bytes] = []
    total = 0
    while True:
        mensagem = await receive()
        if mensagem["type"] == "http.disconnect":
            break
        pedaco = mensagem.get("body", b"")
        total += len(pedaco)
        if total > maximo:
            return None
        partes.append(pedaco)
        if not mensagem.get("more_body", False):
            break
    return b"".join(partes)


def _repetir_corpo(corpo: bytes, receive: Receive) -> Receive:
    """`receive` que entrega o corpo já lido e depois delega ao original."""
    entregue = False

    async def receber() -> Message:
        nonlocal entregue
        if not entregue:
            entregue = True
            return {"type": "http.request", "body": corpo, "more_body": False}
        return await receive()

    return receber


async def _responder(
    send: Send,
    status: int,
    corpo: Any,
    *,
    extra: list[tuple[bytes, bytes]] | None = None,
) -> None:
    dados = json.dumps(corpo, ensure_ascii=False).encode("utf-8")
    cabecalhos = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"content-length", str(len(dados)).encode()),
        *(extra or []),
    ]
    await send({"type": "http.response.start", "status": status, "headers": cabecalhos})
    await send({"type": "http.response.body", "body": dados})


async def _responder_429(send: Send, espera: float, id_jsonrpc: Any) -> None:
    segundos = max(1, math.ceil(espera))
    await _responder(
        send,
        429,
        {
            "jsonrpc": "2.0",
            "id": id_jsonrpc,
            "error": {
                "code": -32000,
                "message": f"Limite de requisições atingido. Tente de novo em {segundos} s.",
            },
        },
        extra=[(b"retry-after", str(segundos).encode())],
    )


_MENSAGENS_TOOL = {
    "tools_por_minuto_ip": "Limite de consultas por minuto deste cliente atingido.",
    "tools_por_hora_ip": "Limite de consultas por hora deste cliente atingido.",
    "tools_por_minuto_global": "O servidor atingiu o limite total de consultas por minuto.",
    "tools_simultaneas": "O servidor está ocupado com outras consultas.",
}


async def _responder_limite_tool(send: Send, espera: float, id_jsonrpc: Any, motivo: str) -> None:
    """Limite em `tools/call`: resposta de tool com `isError`, para o modelo ler.

    Um HTTP 429 vira "erro de transporte" na maioria dos clientes e o modelo
    não sabe o que fazer; um resultado com `isError` chega a ele como texto e
    ele pode avisar o usuário ou esperar. Em lote (id ambíguo), vai 429.
    """
    segundos = max(1, math.ceil(espera))
    if id_jsonrpc is None:
        await _responder_429(send, espera, None)
        return
    texto = (
        f"{_MENSAGENS_TOOL.get(motivo, 'Limite de uso atingido.')} "
        f"Tente de novo em {segundos} s. O servidor público é gratuito e tem "
        "limites de uso; para uso intenso, rode a sua própria instância "
        "(pip install compras-mcp)."
    )
    await _responder(
        send,
        200,
        {
            "jsonrpc": "2.0",
            "id": id_jsonrpc,
            "result": {"content": [{"type": "text", "text": texto}], "isError": True},
        },
        extra=[(b"retry-after", str(segundos).encode())],
    )
