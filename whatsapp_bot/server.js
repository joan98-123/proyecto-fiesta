/**
 * Motor WhatsApp Autoalojado (Baileys vía WebSockets — sin navegador)
 * Expone API REST compatible con WAHA (/api/sendImage) y un panel en /dashboard
 * para escanear el QR de "Dispositivos vinculados" una sola vez.
 */
const path = require('path');
const express = require('express');
const QRCode = require('qrcode');
const pino = require('pino');
const {
  default: makeWASocket,
  useMultiFileAuthState,
  DisconnectReason,
  fetchLatestBaileysVersion,
} = require('@whiskeysockets/baileys');

const PORT = Number(process.env.WAHA_PORT || 3000);
const API_KEY = process.env.WHATSAPP_API_KEY || 'fiesta_waha_key_2026';
const AUTH_DIR = path.join(__dirname, 'auth_info');

let sock = null;
let estado = 'INICIANDO'; // INICIANDO | ESPERANDO_QR | CONECTADO | DESCONECTADO
let ultimoQrDataUrl = null;
let numeroConectado = null;

async function iniciarBaileys() {
  const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
  const { version } = await fetchLatestBaileysVersion();

  sock = makeWASocket({
    version,
    auth: state,
    logger: pino({ level: 'silent' }),
    browser: ['Fiesta Universitaria', 'Chrome', '1.0.0'],
    syncFullHistory: false,
  });

  sock.ev.on('creds.update', saveCreds);

  sock.ev.on('connection.update', async (update) => {
    const { connection, lastDisconnect, qr } = update;

    if (qr) {
      estado = 'ESPERANDO_QR';
      numeroConectado = null;
      try {
        ultimoQrDataUrl = await QRCode.toDataURL(qr, { width: 320, margin: 2 });
        console.log('[BAILEYS] Nuevo QR generado. Escanea en http://127.0.0.1:' + PORT + '/dashboard');
      } catch (e) {
        console.error('[BAILEYS] Error generando imagen QR:', e.message);
      }
    }

    if (connection === 'open') {
      estado = 'CONECTADO';
      ultimoQrDataUrl = null;
      numeroConectado = sock.user?.id?.split(':')[0] || 'Vinculado';
      console.log('[BAILEYS] WhatsApp CONECTADO correctamente:', numeroConectado);
    }

    if (connection === 'close') {
      const statusCode = lastDisconnect?.error?.output?.statusCode;
      const debeReconectar = statusCode !== DisconnectReason.loggedOut;
      estado = 'DESCONECTADO';
      numeroConectado = null;
      console.log('[BAILEYS] Conexión cerrada (código:', statusCode, '). Reconectar:', debeReconectar);
      if (debeReconectar) {
        setTimeout(iniciarBaileys, 3000);
      } else {
        console.log('[BAILEYS] Sesión cerrada desde el celular. Borra whatsapp_bot/auth_info y reinicia para vincular de nuevo.');
      }
    }
  });
}

const app = express();
app.use(express.json({ limit: '10mb' }));

// Estado en vivo (JSON)
app.get('/api/status', (req, res) => {
  res.json({
    ok: true,
    estado,
    conectado: estado === 'CONECTADO',
    numero: numeroConectado,
    qrDataUrl: ultimoQrDataUrl,
  });
});

// Panel visual simple para escanear el QR de vinculación 1 sola vez
app.get(['/', '/dashboard'], (req, res) => {
  res.send(`<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>WhatsApp Bot (Baileys WebSocket) — Fiesta</title>
  <style>
    body { margin:0; font-family: system-ui, -apple-system, sans-serif; background:#05070d; color:#f8fafc; min-height:100vh; display:flex; align-items:center; justify-content:center; padding:20px; }
    .card { max-width:420px; width:100%; background:#101729; border:1px solid rgba(255,255,255,0.1); border-radius:24px; padding:28px; text-align:center; box-shadow:0 24px 60px rgba(0,0,0,0.5); }
    .badge { display:inline-block; padding:6px 14px; border-radius:999px; font-size:12px; font-weight:700; letter-spacing:.05em; margin-bottom:14px; }
    .ok { background:rgba(16,185,129,.18); color:#6ee7b7; border:1px solid rgba(16,185,129,.4); }
    .wait { background:rgba(245,196,81,.15); color:#fcd34d; border:1px solid rgba(245,196,81,.35); }
    .qr-box { background:#fff; padding:14px; border-radius:18px; display:inline-block; margin:16px 0; }
    img { width:260px; height:260px; display:block; }
    p { color:#94a3b8; font-size:13px; line-height:1.5; }
    strong { color:#fff; }
  </style>
</head>
<body>
  <div class="card">
    <div id="badge" class="badge wait">CONECTANDO...</div>
    <h2 style="margin:0 0 8px;">Motor WhatsApp (Baileys)</h2>
    <p id="desc">Esperando conexión WebSocket con WhatsApp...</p>
    <div id="qr-wrap" class="qr-box" style="display:none;">
      <img id="qr-img" src="" alt="QR de WhatsApp">
    </div>
    <p style="font-size:12px; margin-top:16px; color:#64748b;">
      Abre WhatsApp en tu celular → <strong>Dispositivos vinculados</strong> → <strong>Vincular dispositivo</strong> y escanea el código.
    </p>
  </div>
  <script>
    async function poll() {
      try {
        const r = await fetch('/api/status');
        const d = await r.json();
        const badge = document.getElementById('badge');
        const desc = document.getElementById('desc');
        const wrap = document.getElementById('qr-wrap');
        const img = document.getElementById('qr-img');
        if (d.conectado) {
          badge.className = 'badge ok';
          badge.textContent = '✓ WHATSAPP CONECTADO';
          desc.innerHTML = 'Número vinculado: <strong>' + (d.numero || 'Activo') + '</strong>.<br>Ya puedes confirmar pagos en Django y los QRs se enviarán automáticamente.';
          wrap.style.display = 'none';
        } else if (d.qrDataUrl) {
          badge.className = 'badge wait';
          badge.textContent = 'ESCANEA EL QR CON TU WHATSAPP';
          desc.textContent = 'Se actualiza automáticamente al vincular.';
          img.src = d.qrDataUrl;
          wrap.style.display = 'inline-block';
        } else {
          badge.className = 'badge wait';
          badge.textContent = d.estado || 'INICIANDO...';
          wrap.style.display = 'none';
        }
      } catch (_) {}
    }
    poll();
    setInterval(poll, 2500);
  </script>
</body>
</html>`);
});

// Endpoint compatible con WAHA: POST /api/sendImage
app.post('/api/sendImage', async (req, res) => {
  const key = req.header('X-Api-Key') || '';
  if (API_KEY && key !== API_KEY) {
    return res.status(401).json({ ok: false, error: 'API Key inválida' });
  }
  if (!sock || estado !== 'CONECTADO') {
    return res.status(503).json({ ok: false, error: 'WhatsApp aún no está vinculado. Escanea el QR en /dashboard.' });
  }

  try {
    const { chatId, file, caption } = req.body || {};
    if (!chatId || !file || !file.data) {
      return res.status(400).json({ ok: false, error: 'Faltan chatId o file.data (base64).' });
    }

    const numClean = String(chatId).replace(/@.*$/, '').replace(/\D/g, '');
    const jid = `${numClean}@s.whatsapp.net`;
    const buffer = Buffer.from(file.data, 'base64');

    const sent = await sock.sendMessage(jid, {
      image: buffer,
      mimetype: file.mimetype || 'image/png',
      caption: caption || '',
    });

    return res.status(201).json({ ok: true, id: sent?.key?.id || null, to: jid });
  } catch (err) {
    console.error('[BAILEYS] Error enviando imagen:', err.message);
    return res.status(500).json({ ok: false, error: err.message });
  }
});

app.listen(PORT, '127.0.0.1', () => {
  console.log(`[BAILEYS] Servidor listo en http://127.0.0.1:${PORT}/dashboard`);
  iniciarBaileys().catch((err) => console.error('[BAILEYS] Error inicial:', err));
});
