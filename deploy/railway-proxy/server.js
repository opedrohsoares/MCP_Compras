// O que ficou no serviço mcp-compras do Railway depois da migração para a VPS (2026-10-31).
//
// mcp-compras.up.railway.app segue em uso e não tem como mudar de uma vez: está fixo na
// extensão .mcpb v0.4.0 (mcpb/bridge.js), no server.json do registro MCP, nos conectores
// do claude.ai e de outros clientes, e no material do concurso da CGU. Este proxy repassa
// tudo (método, caminho, corpo, cabeçalhos, SSE) para a VPS.
// Proxy e não redirect: cliente MCP não segue redirect de POST de forma confiável.
//
// IP do cliente: a borda do Railway SOBRESCREVE o X-Real-IP com o IP real (conferido em
// 25/10/2026 com rajadas forjadas). Ele vai em X-Cliente-IP, junto do X-Proxy-Secret, que
// prova ao Caddy da VPS que o pedido passou por aqui; só então o Caddy usa esse IP no
// limite por cliente do antiabuso. Ver deploy/Caddyfile.mcp-compras.
//
// Healthcheck do Railway (Host healthcheck.railway.app): 200, sem tocar a VPS.
"use strict";
const http = require("http");
const https = require("https");

const DESTINO = process.env.DESTINO || "compras-publicas.dadosabertos.dev";
const SEGREDO = process.env.PROXY_SEGREDO || "";
if (SEGREDO.length < 32) {
  console.error("PROXY_SEGREDO ausente ou curto demais; recusando subir");
  process.exit(1);
}

const agente = new https.Agent({ keepAlive: true, maxSockets: 64 });
// Cabeçalhos de salto (RFC 9110 7.6.1) e os que este proxy controla.
const FORA = new Set([
  "connection", "keep-alive", "proxy-connection", "transfer-encoding", "upgrade", "te",
  "trailer", "host", "x-proxy-secret", "x-cliente-ip", "x-forwarded-for",
  "x-forwarded-host", "x-forwarded-proto", "x-real-ip",
]);

const servidor = http.createServer((req, res) => {
  const host = (req.headers.host || "").split(":")[0].toLowerCase();
  if (host === "healthcheck.railway.app") return res.writeHead(200).end("ok");

  const headers = {};
  for (const [nome, valor] of Object.entries(req.headers)) {
    if (!FORA.has(nome)) headers[nome] = valor;
  }
  headers.host = DESTINO;
  headers["x-proxy-secret"] = SEGREDO;
  // Sem X-Real-IP (não deveria acontecer atrás da borda do Railway), vai o IP do socket:
  // melhor um balde por conexão de borda do que todos no do gateway da VPS.
  const ip =
    String(req.headers["x-real-ip"] || "").split(",").pop().trim() ||
    String(req.socket.remoteAddress || "").replace(/^::ffff:/, "");
  if (ip) headers["x-cliente-ip"] = ip;

  const up = https.request(
    { host: DESTINO, port: 443, method: req.method, path: req.url, headers, agent: agente },
    (r) => {
      const resposta = { ...r.headers };
      delete resposta.connection;
      delete resposta["keep-alive"];
      delete resposta["transfer-encoding"];
      res.writeHead(r.statusCode, resposta);
      r.pipe(res);
    }
  );
  up.on("error", (e) => {
    console.error("proxy:", e.message);
    if (!res.headersSent) res.writeHead(502, { "content-type": "text/plain" }).end("bad gateway");
    else res.destroy();
  });
  req.pipe(up);
  res.on("close", () => up.destroy());
});

// Uma tool pode esperar na fila do antiabuso (20 s) e depois nas APIs do governo
// (60 s, com novas tentativas). O padrão do Node (300 s) basta; só não deixar a
// conexão ociosa presa.
servidor.requestTimeout = 600_000;
servidor.headersTimeout = 60_000;
servidor.keepAliveTimeout = 5_000;
servidor.listen(Number(process.env.PORT) || 8080, () => {
  console.log(`proxy mcp-compras -> https://${DESTINO}`);
});
