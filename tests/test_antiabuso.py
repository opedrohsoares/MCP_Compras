"""Testes do middleware antiabuso (limite de taxa, fila e tetos do HTTP).

Os de unidade rodam contra um app ASGI falso, com relógio controlado; o de
integração sobe o app HTTP real do FastMCP em modo stateless, como o
`server.main()` sobe em produção.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from starlette.middleware import Middleware
from starlette.testclient import TestClient

from compras_mcp.antiabuso import (
    Antiabuso,
    JanelaFixa,
    Limites,
    chave_do_ip,
    ip_do_cliente,
    mascarar_ip,
)

_ACCEPT = {"accept": "application/json, text/event-stream"}


class _Relogio:
    def __init__(self) -> None:
        self.agora = 1_000.0

    def __call__(self) -> float:
        return self.agora


async def _app_eco(scope, receive, send) -> None:
    """App falso: devolve 200 com o corpo recebido."""
    corpo = b""
    while True:
        mensagem = await receive()
        corpo += mensagem.get("body", b"")
        if not mensagem.get("more_body"):
            break
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": corpo})


def _cliente(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("10.0.0.9", 1234)),
        base_url="http://teste",
    )


def _tool_call(id_=1) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "method": "tools/call", "params": {"name": "x"}}


# ----------------------------------------------------------------------------
# Peças
# ----------------------------------------------------------------------------


def test_janela_fixa_libera_na_janela_seguinte() -> None:
    relogio = _Relogio()
    janela = JanelaFixa(60, relogio=relogio)
    assert janela.consumir("a", 2) == 0
    assert janela.consumir("a", 2) == 0
    espera = janela.consumir("a", 2)
    assert 0 < espera <= 60
    assert janela.consumir("b", 2) == 0  # outra chave, outro balde
    relogio.agora += espera
    assert janela.consumir("a", 2) == 0


def test_janela_fixa_poda_quando_passa_do_maximo() -> None:
    relogio = _Relogio()
    janela = JanelaFixa(60, relogio=relogio, max_chaves=10)
    for i in range(10):
        janela.consumir(f"ip{i}", 5)
    relogio.agora += 60
    janela.consumir("novo", 5)  # 11ª chave: as vencidas saem
    assert len(janela._contagens) == 1


def test_ip_do_cliente_usa_o_ultimo_valor_do_cabecalho() -> None:
    scope = {
        "headers": [(b"x-forwarded-for", b"1.1.1.1, 203.0.113.7")],
        "client": ("10.0.0.1", 1),
    }
    # O 1.1.1.1 veio do cliente (forjável); o último foi a borda que pôs.
    assert ip_do_cliente(scope, "x-forwarded-for") == "203.0.113.7"
    assert (
        ip_do_cliente({"headers": [], "client": ("10.0.0.1", 1)}, "x-forwarded-for") == "10.0.0.1"
    )


def test_padrao_e_x_real_ip_do_railway() -> None:
    # O Railway manda o IP em X-Real-IP e não manda X-Forwarded-For; sem o
    # cabeçalho certo, a chave vira o IP do proxy, que muda a cada conexão.
    assert Limites().cabecalho_ip == "x-real-ip"
    scope = {
        "headers": [(b"x-real-ip", b"189.6.9.195"), (b"x-forwarded-for", b"6.6.6.6")],
        "client": ("100.64.0.3", 1),
    }
    assert ip_do_cliente(scope, Limites().cabecalho_ip) == "189.6.9.195"


def test_chave_agrupa_ipv6_por_64_e_mascara_para_o_log() -> None:
    assert chave_do_ip("2001:db8:1:2:aaaa::1") == chave_do_ip("2001:db8:1:2:bbbb::9")
    assert chave_do_ip("2001:db8:1:2::1") != chave_do_ip("2001:db8:1:3::1")
    assert mascarar_ip("187.123.22.145") == "187.123.22.0/24"
    assert mascarar_ip("lixo") == "invalido"


# ----------------------------------------------------------------------------
# Middleware
# ----------------------------------------------------------------------------


async def test_get_mcp_recebe_405_sem_chegar_no_app() -> None:
    async with _cliente(Antiabuso(_app_eco, Limites())) as cliente:
        resposta = await cliente.get("/mcp", headers={"accept": "text/event-stream"})
    assert resposta.status_code == 405
    assert resposta.headers["allow"] == "POST"


async def test_requisicoes_por_ip_viram_429_com_retry_after() -> None:
    app = Antiabuso(_app_eco, Limites(requisicoes_por_minuto_ip=3), relogio=_Relogio())
    async with _cliente(app) as cliente:
        codigos = [
            (
                await cliente.post("/mcp", json={"jsonrpc": "2.0", "id": i, "method": "ping"})
            ).status_code
            for i in range(4)
        ]
        ultima = await cliente.post("/mcp", json={"jsonrpc": "2.0", "id": 9, "method": "ping"})
    assert codigos == [200, 200, 200, 429]
    assert int(ultima.headers["retry-after"]) >= 1
    assert ultima.json()["error"]["code"] == -32000


async def test_limite_de_ip_nao_se_burla_forjando_x_forwarded_for() -> None:
    # Atrás de uma borda que acrescenta ao X-Forwarded-For (Caddy, Nginx).
    app = Antiabuso(
        _app_eco,
        Limites(requisicoes_por_minuto_ip=2, cabecalho_ip="x-forwarded-for"),
        relogio=_Relogio(),
    )
    async with _cliente(app) as cliente:
        codigos = [
            (
                await cliente.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": i, "method": "ping"},
                    headers={"x-forwarded-for": f"9.9.9.{i}, 198.51.100.4"},
                )
            ).status_code
            for i in range(3)
        ]
    assert codigos == [200, 200, 429]


async def test_tools_call_acima_do_limite_volta_como_erro_de_tool() -> None:
    app = Antiabuso(_app_eco, Limites(tools_por_minuto_ip=2), relogio=_Relogio())
    async with _cliente(app) as cliente:
        for i in range(2):
            assert (await cliente.post("/mcp", json=_tool_call(i))).status_code == 200
        resposta = await cliente.post("/mcp", json=_tool_call(7))
        # outros métodos seguem passando
        ping = await cliente.post("/mcp", json={"jsonrpc": "2.0", "id": 8, "method": "ping"})
    assert resposta.status_code == 200
    corpo = resposta.json()
    assert corpo["id"] == 7
    assert corpo["result"]["isError"] is True
    assert "por minuto" in corpo["result"]["content"][0]["text"]
    assert ping.status_code == 200


async def test_limite_por_hora_e_global() -> None:
    relogio = _Relogio()
    app = Antiabuso(
        _app_eco,
        Limites(tools_por_minuto_ip=100, tools_por_hora_ip=3, tools_por_minuto_global=1000),
        relogio=relogio,
    )
    async with _cliente(app) as cliente:
        for i in range(3):
            await cliente.post("/mcp", json=_tool_call(i))
            relogio.agora += 61  # muda o minuto, não a hora
        resposta = await cliente.post("/mcp", json=_tool_call(9))
    assert "por hora" in resposta.json()["result"]["content"][0]["text"]

    app = Antiabuso(_app_eco, Limites(tools_por_minuto_global=2), relogio=_Relogio())
    async with _cliente(app) as cliente:
        for i in range(2):
            await cliente.post("/mcp", json=_tool_call(i), headers={"x-real-ip": f"8.8.8.{i}"})
        resposta = await cliente.post("/mcp", json=_tool_call(9), headers={"x-real-ip": "8.8.4.4"})
    assert "limite total" in resposta.json()["result"]["content"][0]["text"]


async def test_rede_compartilhada_ganha_fator() -> None:
    app = Antiabuso(
        _app_eco,
        Limites(tools_por_minuto_ip=1, fator_rede_compartilhada=3),
        relogio=_Relogio(),
    )
    cabecalho = {"x-real-ip": "160.79.106.161"}  # faixa da Anthropic
    async with _cliente(app) as cliente:
        textos = [
            (await cliente.post("/mcp", json=_tool_call(i), headers=cabecalho)).content
            for i in range(4)
        ]
    assert [b"isError" in t for t in textos] == [False, False, False, True]


async def test_corpo_grande_demais_recebe_413() -> None:
    app = Antiabuso(_app_eco, Limites(corpo_max_bytes=100))
    async with _cliente(app) as cliente:
        resposta = await cliente.post("/mcp", content=b"x" * 101)
    assert resposta.status_code == 413


async def test_fila_de_tools_espera_e_depois_recusa() -> None:
    liberar = asyncio.Event()

    async def app_lento(scope, receive, send) -> None:
        await liberar.wait()
        await _app_eco(scope, receive, send)

    app = Antiabuso(app_lento, Limites(tools_simultaneas=1, espera_fila_s=0.05))
    async with _cliente(app) as cliente:
        primeira = asyncio.create_task(cliente.post("/mcp", json=_tool_call(1)))
        await asyncio.sleep(0.01)
        segunda = await cliente.post("/mcp", json=_tool_call(2))
        liberar.set()
        assert (await primeira).status_code == 200
        terceira = await cliente.post("/mcp", json=_tool_call(3))
    assert "ocupado" in segunda.json()["result"]["content"][0]["text"]
    # a vaga voltou depois da primeira terminar
    assert json.loads(terceira.content)["method"] == "tools/call"


async def test_desligado_por_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTIABUSO_ATIVO", "false")
    async with _cliente(Antiabuso(_app_eco)) as cliente:
        resposta = await cliente.get("/mcp")
    assert resposta.status_code == 200


def test_limites_lidos_do_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTIABUSO_TOOLS_POR_MINUTO_IP", "7")
    monkeypatch.setenv("ANTIABUSO_REDES_COMPARTILHADAS", "10.0.0.0/8, 2001:db8::/32")
    limites = Limites.from_env()
    assert limites.tools_por_minuto_ip == 7
    assert len(limites.redes_compartilhadas) == 2


# ----------------------------------------------------------------------------
# Integração com o app HTTP do FastMCP
# ----------------------------------------------------------------------------


def test_fastmcp_stateless_atras_do_middleware() -> None:
    from compras_mcp.server import mcp

    app = mcp.http_app(
        stateless_http=True,
        middleware=[Middleware(Antiabuso, limites=Limites(tools_por_minuto_ip=1))],
    )
    inicializar = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "teste", "version": "0"},
        },
    }
    versao = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "compras_versao", "arguments": {}},
    }

    with TestClient(app) as cliente:
        resposta = cliente.post("/mcp", json=inicializar, headers=_ACCEPT)
        assert resposta.status_code == 200
        assert "mcp-session-id" not in resposta.headers  # stateless

        assert cliente.get("/mcp", headers={"accept": "text/event-stream"}).status_code == 405

        primeira = cliente.post("/mcp", json=versao, headers=_ACCEPT)
        assert primeira.status_code == 200
        assert '"versao"' in primeira.text.replace('\\"', '"')

        segunda = cliente.post("/mcp", json=versao, headers=_ACCEPT)
        assert segunda.json()["result"]["isError"] is True
