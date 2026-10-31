# Deploy do servidor público (VPS)

Desde 2026-10-31 o servidor público roda na VPS Hostinger KVM4, e não mais no Railway:

- **Endereço:** `https://compras-publicas.dadosabertos.dev/mcp`
- **Endereço antigo:** `https://mcp-compras.up.railway.app/mcp` continua funcionando. O
  serviço `mcp-compras` do Railway virou um proxy ([railway-proxy/](railway-proxy/)) que
  repassa tudo para a VPS, porque esse endereço está fixo na extensão `.mcpb` v0.4.0, no
  `server.json` do registro MCP e nos conectores já cadastrados.

## Arranjo na VPS

| O quê | Onde |
|---|---|
| Usuário | `mcpcompras` (sistema, grupo `docker`, sem shell) |
| Pasta | `/srv/mcp-compras/{app,app.anterior,deploy,env}` |
| Segredos | `/srv/mcp-compras/env/app.env` (`TRANSPARENCIA_API_KEY`, `REDIS_URL`) e `env/redis.env` (`REDIS_PASSWORD`), 600 |
| Compose | projeto `mcp-compras`: `app` em `127.0.0.1:8200` (512 MB) e `redis` só na rede interna (cache, 128 MB LRU, com senha, sem persistência) |
| Borda | Caddy, bloco em [Caddyfile.mcp-compras](Caddyfile.mcp-compras); matcher com o segredo do proxy em `/etc/caddy/segredos/mcp-compras-proxy.caddy` (640 root:caddy) |
| DNS | Cloudflare, zona `dadosabertos.dev`: `compras-publicas` A 187.127.54.251, sem proxy |

Sem banco, sem volume e sem backup: o servidor é stateless e o Redis é só cache.

## Publicar uma versão

Na VPS, como root, depois do commit em `/home/lab/MCP_Compras`:

```bash
/srv/mcp-compras/deploy/deploy.sh          # HEAD
/srv/mcp-compras/deploy/deploy.sh v0.4.2   # ou um commit/tag
```

Se o build falhar, nada muda. A imagem anterior fica como `mcp-compras-app:anterior`, e o
script imprime o comando de volta. Conferir a versão no ar pela tool `compras_versao`.

O `release.yml` (PyPI, GitHub Release, registro) continua independente do deploy.

## Proxy do Railway

```bash
railway up deploy/railway-proxy --path-as-root \
  -p 738fafdf-b6a8-4b0e-9de6-ff7bfcf62c16 -e production -s mcp-compras --ci
```

Variável do serviço: `PROXY_SEGREDO` (o mesmo valor do matcher do Caddy). O serviço está
**sem repositório conectado** de propósito: um push no `main` não pode trocar o proxy pelo
app de novo.

Para trocar o segredo: gerar um novo, gravar no matcher do Caddy e na variável do Railway,
e dar `systemctl restart caddy`. Durante a troca, os clientes do endereço antigo dividem
por instantes o limite do IP de saída do Railway.
