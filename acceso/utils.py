import base64
import csv
import hashlib
import hmac
import io
import os
import re
import secrets
import sqlite3
import tempfile
import unicodedata
import uuid
from decimal import Decimal
from urllib.parse import quote

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
import qrcode
from qrcode.constants import ERROR_CORRECT_H

from django.conf import settings
from django.db.models import Count, Q, Sum
from django.utils import timezone

from .models import LogAcceso, PadronMatriculado, Ticket


# ==============================================================================
# 1. LÓGICA DE PADRÓN Y CÁLCULO ESTRICTO DE TARIFAS (SOLO BACKEND)
# ==============================================================================
def normalizar_codigo(codigo: str) -> str:
    return re.sub(r'\s+', '', (codigo or '').strip().upper())


def normalizar_dni(dni: str) -> str:
    return re.sub(r'\D', '', (dni or '').strip())


def normalizar_celular(celular: str) -> str:
    return re.sub(r'\D', '', (celular or '').strip())


def buscar_en_padron(dni: str = '', codigo_alumno: str = ''):
    """
    Busca al estudiante en PadronMatriculado por DNI o por Código de Alumno.
    Retorna la instancia de PadronMatriculado o None.
    """
    dni_clean = normalizar_dni(dni)
    cod_clean = normalizar_codigo(codigo_alumno)

    filtro = Q()
    if len(dni_clean) == 8:
        filtro |= Q(dni=dni_clean)
    if cod_clean:
        filtro |= Q(codigo_alumno__iexact=cod_clean)

    if not filtro:
        return None
    return PadronMatriculado.objects.filter(filtro).first()


def calcular_tarifa(dni: str = '', codigo_alumno: str = ''):
    """
    Regla de negocio inmutable en el backend:
    - SI ESTÁ en PadronMatriculado -> S/ 60.00
    - SI NO ESTÁ en PadronMatriculado -> S/ 40.00
    """
    padron = buscar_en_padron(dni=dni, codigo_alumno=codigo_alumno)
    if padron is not None:
        return True, Decimal(settings.TARIFA_MATRICULADO), padron
    return False, Decimal(settings.TARIFA_EXTERNO), None


# ==============================================================================
# 2. TOKENS QR FIRMADOS CRIPTOGRÁFICAMENTE (HMAC-SHA256 + UUIDv4)
# ==============================================================================
QR_PREFIX = 'FUP1'


def generar_token_qr_firmado(token_uuid: uuid.UUID) -> str:
    """
    Genera un payload QR no enumerable y resistente a falsificación:
    FUP1.<uuid4_hex>.<hmac_sha256_32hex>
    """
    uuid_hex = token_uuid.hex
    clave = settings.QR_SIGNING_KEY.encode('utf-8')
    firma = hmac.new(clave, uuid_hex.encode('utf-8'), hashlib.sha256).hexdigest()[:32]
    return f'{QR_PREFIX}.{uuid_hex}.{firma}'


def verificar_token_qr_firmado(payload: str):
    """
    Valida formato y firma HMAC-SHA256 en tiempo constante.
    Soporta clave principal (QR_SIGNING_KEY) y clave adicional de transición
    (QR_LEGACY_SIGNING_KEY) para no invalidar QRs ya descargados por los asistentes.
    Retorna uuid.UUID si es auténtico, o None si fue alterado o es inválido.
    """
    if not payload or not isinstance(payload, str):
        return None
    partes = payload.strip().split('.')
    if len(partes) != 3:
        return None
    prefijo, uuid_hex, firma_recibida = partes
    if prefijo != QR_PREFIX or len(uuid_hex) != 32 or len(firma_recibida) != 32:
        return None

    claves_validas = [settings.QR_SIGNING_KEY]
    legacy = os.environ.get('QR_LEGACY_SIGNING_KEY', '').strip()
    if legacy and legacy not in claves_validas:
        claves_validas.append(legacy)

    firma_ok = False
    for clave_str in claves_validas:
        firma_esperada = hmac.new(
            clave_str.encode('utf-8'),
            uuid_hex.encode('utf-8'),
            hashlib.sha256,
        ).hexdigest()[:32]
        if hmac.compare_digest(firma_recibida.lower(), firma_esperada.lower()):
            firma_ok = True
            break

    if not firma_ok:
        return None

    try:
        return uuid.UUID(hex=uuid_hex)
    except ValueError:
        return None


def generar_qr_png_bytes(payload: str) -> bytes:
    """
    Genera la imagen PNG del código QR en memoria con corrección de errores alta (H).
    """
    qr = qrcode.QRCode(
        version=None,
        error_correction=ERROR_CORRECT_H,
        box_size=10,
        border=3,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(fill_color='#0B0F19', back_color='#FFFFFF')
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return buf.getvalue()


def generar_qr_base64(payload: str) -> str:
    """Retorna data URI base64 listo para incrustar en <img src="...">."""
    raw = generar_qr_png_bytes(payload)
    b64 = base64.b64encode(raw).decode('ascii')
    return f'data:image/png;base64,{b64}'


def _cargar_fuente(size: int, bold: bool = False):
    """Carga fuente TrueType legible en Linux (Vercel) o Windows con fallback vectorial seguro."""
    from PIL import ImageFont

    candidatos = (
        [
            '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
            '/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf',
            'C:/Windows/Fonts/arialbd.ttf',
            'C:/Windows/Fonts/segoeuib.ttf',
        ]
        if bold
        else [
            '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
            '/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf',
            'C:/Windows/Fonts/arial.ttf',
            'C:/Windows/Fonts/segoeui.ttf',
        ]
    )
    for ruta in candidatos:
        if os.path.exists(ruta):
            try:
                return ImageFont.truetype(ruta, size=size)
            except Exception:
                pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def asignar_numero_sorteo_si_corresponde(ticket: Ticket) -> str:
    """
    Asigna un número aleatorio único de 3 dígitos ('001'..'999') SOLO a
    alumnos MATRICULADOS con pago confirmado (PAGADO).
    Si ya tiene número asignado, lo conserva intacto.
    """
    es_mat = (ticket.tipo_asistente == Ticket.TipoAsistente.MATRICULADO) or (
        ticket.es_matriculado and ticket.tipo_asistente != Ticket.TipoAsistente.DOCENTE
    )
    if not es_mat or ticket.estado_pago != Ticket.EstadoPago.PAGADO:
        return ''
    if ticket.numero_sorteo:
        return ticket.numero_sorteo

    usados = set(
        Ticket.objects.exclude(numero_sorteo__isnull=True)
        .exclude(numero_sorteo='')
        .values_list('numero_sorteo', flat=True)
    )
    disponibles = [f'{n:03d}' for n in range(1, 1000) if f'{n:03d}' not in usados]
    if not disponibles:
        return ''

    elegido = secrets.choice(disponibles)
    ticket.numero_sorteo = elegido
    ticket.save(update_fields=['numero_sorteo'])
    return elegido


def generar_pase_png_bytes(ticket: Ticket) -> bytes:
    """
    Genera una tarjeta PNG HD descargable con el QR firmado + Nombres y Apellidos,
    DNI, Código de Estudiante, N° de Ticket de Sorteo (si es matriculado) y estado PAGADO.
    """
    import textwrap
    from PIL import Image, ImageDraw

    tiene_sorteo = bool(ticket.numero_sorteo)
    W, H = 900, (1370 if tiene_sorteo else 1260)
    img = Image.new('RGB', (W, H), '#070B14')
    draw = ImageDraw.Draw(img)

    # Tarjeta interior con borde elegante
    draw.rounded_rectangle([32, 32, W - 32, H - 32], radius=36, fill='#0F172A', outline='#334155', width=3)
    # Franja superior de acento
    draw.rounded_rectangle([32, 32, W - 32, 52], radius=16, fill='#7C3AED')

    f_badge = _cargar_fuente(22, bold=True)
    f_title = _cargar_fuente(34, bold=True)
    f_name = _cargar_fuente(34, bold=True)
    f_label = _cargar_fuente(20, bold=False)
    f_value = _cargar_fuente(30, bold=True)
    f_sorteo = _cargar_fuente(42, bold=True)
    f_footer = _cargar_fuente(20, bold=False)

    def draw_centered(y, text, font, fill):
        bbox = draw.textbbox((0, 0), text, font=font)
        tw = bbox[2] - bbox[0]
        draw.text(((W - tw) // 2, y), text, font=font, fill=fill)

    # Encabezado
    draw.rounded_rectangle([290, 80, W - 290, 124], radius=22, fill='#1E1B4B', outline='#8B5CF6', width=2)
    draw_centered(89, 'PASE DIGITAL OFICIAL', f_badge, '#F5C451')

    titulo_evento = (settings.EVENTO_NOMBRE or 'Almuerzo de Confraternidad PAISI').upper()
    lineas_titulo = textwrap.wrap(titulo_evento, width=28)[:2]
    y_t = 144
    for linea in lineas_titulo:
        draw_centered(y_t, linea, f_title, '#F8FAFC')
        y_t += 44

    # Contenedor blanco para el código QR
    qr_size = 500
    qr_box_pad = 28
    qr_box_w = qr_size + qr_box_pad * 2
    qr_x0 = (W - qr_box_w) // 2
    qr_y0 = 250
    draw.rounded_rectangle(
        [qr_x0, qr_y0, qr_x0 + qr_box_w, qr_y0 + qr_box_w],
        radius=28,
        fill='#FFFFFF',
    )

    qr = qrcode.QRCode(version=None, error_correction=ERROR_CORRECT_H, box_size=12, border=2)
    qr.add_data(ticket.qr_payload)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color='#0B0F19', back_color='#FFFFFF').convert('RGB')
    qr_img = qr_img.resize((qr_size, qr_size), Image.Resampling.NEAREST)
    img.paste(qr_img, (qr_x0 + qr_box_pad, qr_y0 + qr_box_pad))

    # Datos del asistente
    y_info = qr_y0 + qr_box_w + 36
    draw_centered(y_info, 'ASISTENTE', f_label, '#94A3B8')
    y_info += 28

    nombre_lineas = textwrap.wrap(ticket.apellidos_nombres.upper(), width=28)[:2]
    for linea in nombre_lineas:
        draw_centered(y_info, linea, f_name, '#FFFFFF')
        y_info += 42

    # Cuadros de DNI y Código de Estudiante
    y_cards = y_info + 22
    card_h = 112
    # DNI
    draw.rounded_rectangle([72, y_cards, 434, y_cards + card_h], radius=20, fill='#1E293B', outline='#334155', width=2)
    draw.text((98, y_cards + 18), 'DNI', font=f_label, fill='#94A3B8')
    draw.text((98, y_cards + 52), str(ticket.dni or '-'), font=f_value, fill='#F8FAFC')

    # Código de Estudiante / Tipo
    cod_texto = ticket.codigo_alumno if ticket.codigo_alumno else ticket.get_tipo_asistente_display().upper()
    draw.rounded_rectangle([466, y_cards, W - 72, y_cards + card_h], radius=20, fill='#1E293B', outline='#334155', width=2)
    draw.text((492, y_cards + 18), 'CÓDIGO DE ALUMNO', font=f_label, fill='#94A3B8')
    draw.text((492, y_cards + 52), str(cod_texto)[:16], font=f_value, fill='#F5C451')

    y_next = y_cards + card_h + 24

    # Cuadro destacado del N° de Ticket para el Sorteo (solo Matriculados)
    if tiene_sorteo:
        draw.rounded_rectangle([72, y_next, W - 72, y_next + 104], radius=22, fill='#291D0A', outline='#F5C451', width=3)
        draw_centered(y_next + 12, 'N° DE TICKET PARA EL SORTEO', f_label, '#FDE68A')
        draw_centered(y_next + 42, f'#{ticket.numero_sorteo}', f_sorteo, '#F5C451')
        y_next += 126

    # Pill inferior de estado PAGADO
    tipo_lbl = ticket.get_tipo_asistente_display().upper()
    estado_txt = f'PAGADO  ·  S/ {ticket.monto:.2f}  ·  {tipo_lbl}'
    draw.rounded_rectangle([140, y_next, W - 140, y_next + 54], radius=27, fill='#064E3B', outline='#10B981', width=2)
    draw_centered(y_next + 14, estado_txt, f_badge, '#6EE7B7')

    # Pie de página
    draw_centered(H - 76, 'Presenta este pase en puerta · Control de Acceso Anti-Passback', f_footer, '#64748B')

    buf = io.BytesIO()
    img.save(buf, format='PNG', optimize=True)
    return buf.getvalue()


def construir_link_whatsapp(ticket: Ticket, url_pase: str = '') -> str:
    """
    Genera enlace directo de WhatsApp (https://wa.me/51<celular>?text=...)
    con los datos del pase digital y el enlace directo al QR del asistente.
    """
    if not ticket.celular:
        return ''
    tipo = 'Matriculado' if ticket.es_matriculado else 'Externo'
    lineas = [
        f'🎟️ *PASE DIGITAL — {settings.EVENTO_NOMBRE}*',
        f'👤 *Asistente:* {ticket.apellidos_nombres}',
        f'🪪 *DNI:* {ticket.dni}',
        f'🏷️ *Tarifa:* S/ {ticket.monto:.2f} ({tipo})',
        f'✅ *Estado:* PAGADO',
    ]
    if url_pase:
        lineas.append(f'📲 *Abre y descarga tu QR aquí:* {url_pase}')
    lineas.append('⚠️ Presenta este código QR en puerta. Si sales temporalmente, solicita escaneo de SALIDA para poder reingresar.')
    texto = quote('\n'.join(lineas))
    return f'https://wa.me/51{ticket.celular}?text={texto}'


def enviar_qr_whatsapp_automatico(ticket: Ticket, url_pase: str = '', url_qr_png: str = '') -> dict:
    """
    Envío automático de la imagen QR (PNG en Base64) por WhatsApp usando motores
    WebSocket autoalojados y gratuitos:
      - WAHA (WhatsApp HTTP API sobre Baileys/NOWEB): POST /api/sendImage
      - EVOLUTION (Evolution API sobre Baileys):      POST /message/sendMedia/{session}
      - CLOUD (Meta WhatsApp Cloud API):              POST graph.facebook.com/...
      - NONE (desactivado, usa botón manual wa.me)

    Configuración vía .env:
      WHATSAPP_PROVIDER=WAHA | EVOLUTION | CLOUD | NONE
      WHATSAPP_API_URL=http://127.0.0.1:3000
      WHATSAPP_API_KEY=...
      WHATSAPP_SESSION_NAME=default
    """
    if not ticket.celular or not ticket.qr_payload:
        return {'enviado': False, 'skipped': True, 'provider': 'NONE', 'motivo': 'Sin celular o sin QR activo.'}

    provider = os.environ.get('WHATSAPP_PROVIDER', 'NONE').strip().upper()
    if provider in ('', 'NONE', 'OFF', 'FALSE'):
        return {'enviado': False, 'skipped': True, 'provider': 'NONE', 'motivo': 'Motor WhatsApp en modo manual (wa.me).'}

    import json as _json
    import urllib.error
    import urllib.request

    tipo = 'Matriculado' if ticket.es_matriculado else 'Externo'
    lineas_caption = [
        f'🎟️ *PASE DIGITAL — {settings.EVENTO_NOMBRE}*',
        f'👤 *Asistente:* {ticket.apellidos_nombres}',
        f'🪪 *DNI:* {ticket.dni}',
        f'🏷️ *Tarifa:* S/ {ticket.monto:.2f} ({tipo})',
        '✅ *Estado:* PAGADO',
    ]
    if url_pase:
        lineas_caption.append(f'📲 *Ver pase online:* {url_pase}')
    lineas_caption.append('⚠️ Presenta este QR en puerta. Si sales temporalmente, solicita escaneo de SALIDA para poder reingresar.')
    caption = '\n'.join(lineas_caption)

    numero_pe = f'51{normalizar_celular(ticket.celular)}'
    qr_b64_raw = base64.b64encode(generar_qr_png_bytes(ticket.qr_payload)).decode('ascii')
    filename = f'pase-fiesta-{ticket.dni}.png'

    api_url = os.environ.get('WHATSAPP_API_URL', 'http://127.0.0.1:3000').strip().rstrip('/')
    api_key = os.environ.get('WHATSAPP_API_KEY', '').strip()
    session_name = os.environ.get('WHATSAPP_SESSION_NAME', 'default').strip() or 'default'

    if provider == 'WAHA':
        endpoint = f'{api_url}/api/sendImage'
        headers = {'Content-Type': 'application/json'}
        if api_key:
            headers['X-Api-Key'] = api_key
        body = {
            'chatId': f'{numero_pe}@c.us',
            'file': {
                'mimetype': 'image/png',
                'filename': filename,
                'data': qr_b64_raw,
            },
            'caption': caption,
            'session': session_name,
        }
    elif provider == 'EVOLUTION':
        endpoint = f'{api_url}/message/sendMedia/{session_name}'
        headers = {'Content-Type': 'application/json'}
        if api_key:
            headers['apikey'] = api_key
        body = {
            'number': numero_pe,
            'mediatype': 'image',
            'mimetype': 'image/png',
            'caption': caption,
            'media': qr_b64_raw,
            'fileName': filename,
        }
    elif provider == 'CLOUD':
        token = os.environ.get('WHATSAPP_CLOUD_TOKEN', '').strip()
        phone_id = os.environ.get('WHATSAPP_PHONE_NUMBER_ID', '').strip()
        if not token or not phone_id:
            return {'enviado': False, 'skipped': True, 'provider': 'CLOUD', 'motivo': 'Faltan credenciales de Cloud API.'}
        endpoint = f'https://graph.facebook.com/v20.0/{phone_id}/messages'
        headers = {
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json',
        }
        body = {
            'messaging_product': 'whatsapp',
            'to': numero_pe,
            'type': 'image',
            'image': {'link': url_qr_png, 'caption': caption},
        }
    else:
        return {'enviado': False, 'skipped': True, 'provider': provider, 'motivo': f'Proveedor no soportado: {provider}'}

    req = urllib.request.Request(
        endpoint,
        data=_json.dumps(body).encode('utf-8'),
        headers=headers,
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            ok = 200 <= resp.status < 300
            return {'enviado': ok, 'skipped': False, 'provider': provider, 'status': resp.status}
    except urllib.error.HTTPError as exc:
        return {'enviado': False, 'skipped': False, 'provider': provider, 'motivo': f'HTTP {exc.code}: {exc.reason}'}
    except Exception as exc:
        return {'enviado': False, 'skipped': False, 'provider': provider, 'motivo': str(exc)}


# ==============================================================================
# 3. IMPORTACIÓN MASIVA DE PADRÓN (.csv, .xlsx, .db)
# ==============================================================================
def _normalizar_header(h) -> str:
    txt = unicodedata.normalize('NFKD', str(h or '')).encode('ascii', 'ignore').decode('ascii').lower()
    return re.sub(r'[^a-z0-9]', '', txt)


def _mapear_columnas(headers):
    """Detecta automáticamente las columnas de código, DNI, nombres y carrera."""
    norm = [_normalizar_header(h) for h in headers]
    idx = {'codigo': None, 'dni': None, 'nombre': None, 'apellidos': None, 'carrera': None}

    for i, col in enumerate(norm):
        if idx['codigo'] is None and any(k in col for k in ('codigo', 'codalumno', 'cod', 'matricula', 'carnet')):
            idx['codigo'] = i
        elif idx['dni'] is None and any(k in col for k in ('dni', 'documento', 'doc', 'numdoc')):
            idx['dni'] = i
        elif idx['apellidos'] is None and 'apellido' in col and 'nombre' not in col:
            idx['apellidos'] = i
        elif idx['nombre'] is None and any(k in col for k in ('apellidosnombres', 'nombrecompleto', 'alumno', 'estudiante', 'nombre')):
            idx['nombre'] = i
        elif idx['carrera'] is None and any(k in col for k in ('carrera', 'escuela', 'facultad', 'especialidad')):
            idx['carrera'] = i
    return idx


def _procesar_filas_padron(filas, idx):
    creados = 0
    actualizados = 0
    errores = 0

    for row in filas:
        try:
            codigo = normalizar_codigo(str(row[idx['codigo']] if idx['codigo'] is not None and idx['codigo'] < len(row) else ''))
            dni = normalizar_dni(str(row[idx['dni']] if idx['dni'] is not None and idx['dni'] < len(row) else ''))

            nombre_val = str(row[idx['nombre']] if idx['nombre'] is not None and idx['nombre'] < len(row) else '').strip()
            if idx['apellidos'] is not None and idx['apellidos'] < len(row):
                ap_val = str(row[idx['apellidos']] or '').strip()
                nombre_completo = f'{ap_val} {nombre_val}'.strip()
            else:
                nombre_completo = nombre_val

            carrera = ''
            if idx['carrera'] is not None and idx['carrera'] < len(row) and row[idx['carrera']] is not None:
                carrera = str(row[idx['carrera']]).strip()[:150]

            if len(dni) != 8 or not codigo or not nombre_completo:
                errores += 1
                continue

            obj = PadronMatriculado.objects.filter(Q(dni=dni) | Q(codigo_alumno=codigo)).first()
            if obj:
                obj.codigo_alumno = codigo
                obj.dni = dni
                obj.apellidos_nombres = nombre_completo[:200]
                if carrera:
                    obj.carrera = carrera
                obj.save()
                actualizados += 1
            else:
                PadronMatriculado.objects.create(
                    codigo_alumno=codigo,
                    dni=dni,
                    apellidos_nombres=nombre_completo[:200],
                    carrera=carrera,
                )
                creados += 1
        except Exception:
            errores += 1

    return {'creados': creados, 'actualizados': actualizados, 'errores': errores}


def importar_padron_desde_bytes(contenido_bytes: bytes, filename: str) -> dict:
    """
    Importa registros al PadronMatriculado desde archivos .csv, .xlsx o .db (SQLite).
    """
    ext = os.path.splitext(filename or '')[1].lower()

    if ext == '.csv':
        texto = contenido_bytes.decode('utf-8-sig', errors='replace')
        muestra = texto[:2048]
        try:
            dialect = csv.Sniffer().sniff(muestra, delimiters=',;\t|')
        except csv.Error:
            dialect = csv.excel
        reader = list(csv.reader(io.StringIO(texto), dialect))
        if len(reader) < 2:
            raise ValueError('El archivo CSV no contiene filas de datos.')
        idx = _mapear_columnas(reader[0])
        if idx['dni'] is None or idx['codigo'] is None or idx['nombre'] is None:
            raise ValueError('El CSV debe incluir columnas de Código de Alumno, DNI y Apellidos/Nombres.')
        return _procesar_filas_padron(reader[1:], idx)

    if ext == '.xlsx':
        wb = openpyxl.load_workbook(io.BytesIO(contenido_bytes), read_only=True, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        wb.close()
        if len(rows) < 2:
            raise ValueError('El archivo Excel no contiene filas de datos.')
        idx = _mapear_columnas(rows[0])
        if idx['dni'] is None or idx['codigo'] is None or idx['nombre'] is None:
            raise ValueError('El Excel debe incluir columnas de Código de Alumno, DNI y Apellidos/Nombres.')
        return _procesar_filas_padron(rows[1:], idx)

    if ext in ('.db', '.sqlite', '.sqlite3'):
        with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as tmp:
            tmp.write(contenido_bytes)
            tmp_path = tmp.name
        try:
            conn = sqlite3.connect(f'file:{tmp_path}?mode=ro', uri=True)
            cur = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';")
            tablas = [r[0] for r in cur.fetchall()]
            if not tablas:
                raise ValueError('La base de datos SQLite no contiene tablas.')

            for tabla in tablas:
                if not re.match(r'^[A-Za-z0-9_]+$', tabla):
                    continue
                cur.execute(f'PRAGMA table_info("{tabla}")')
                cols = [c[1] for c in cur.fetchall()]
                idx = _mapear_columnas(cols)
                if idx['dni'] is not None and idx['codigo'] is not None and idx['nombre'] is not None:
                    cur.execute(f'SELECT * FROM "{tabla}"')
                    filas = cur.fetchall()
                    conn.close()
                    return _procesar_filas_padron(filas, idx)
            conn.close()
            raise ValueError('No se encontró una tabla con columnas de Código, DNI y Nombres en el archivo .db.')
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    raise ValueError('Formato no soportado. Usa archivos .csv, .xlsx o .db.')


def _mapear_columnas_pagados(headers):
    """Detecta columnas flexibles para el Excel de personas que ya pagaron (preventa)."""
    norm = [_normalizar_header(h) for h in headers]
    idx = {
        'codigo': None, 'dni': None, 'nombre': None, 'apellidos': None,
        'celular': None, 'monto': None, 'metodo': None,
    }
    for i, col in enumerate(norm):
        if idx['dni'] is None and any(k in col for k in ('dni', 'documento', 'doc', 'numdoc')):
            idx['dni'] = i
        elif idx['codigo'] is None and any(k in col for k in ('codigo', 'codalumno', 'cod', 'matricula', 'carnet')):
            idx['codigo'] = i
        elif idx['apellidos'] is None and 'apellido' in col and 'nombre' not in col:
            idx['apellidos'] = i
        elif idx['nombre'] is None and any(k in col for k in ('apellidosnombres', 'nombresyapellidos', 'nombrecompleto', 'alumno', 'estudiante', 'asistente', 'nombre', 'persona')):
            idx['nombre'] = i
        elif idx['celular'] is None and any(k in col for k in ('celular', 'telefono', 'whatsapp', 'wsp', 'fono')):
            idx['celular'] = i
        elif idx['monto'] is None and any(k in col for k in ('monto', 'pago', 'pagado', 'tarifa', 'importe', 'precio', 'total')):
            idx['monto'] = i
        elif idx['metodo'] is None and any(k in col for k in ('metodo', 'medio', 'modalidad')):
            idx['metodo'] = i
    return idx


def _encontrar_fila_encabezado(rows, mapper_fn, max_scan=25):
    """Busca automáticamente la fila real de encabezados aunque haya títulos o KPIs arriba."""
    for i, row in enumerate(rows[:max_scan]):
        idx = mapper_fn(row)
        if idx['dni'] is not None and (idx['nombre'] is not None or idx['apellidos'] is not None):
            return i, idx
    return None, None


def importar_pagados_desde_bytes(contenido_bytes: bytes, filename: str, operador=None) -> dict:
    """
    Importa un Excel (.xlsx) o CSV (.csv) de personas que YA PAGARON (preventa),
    generando automáticamente su Ticket en estado PAGADO con QR firmado HMAC-SHA256.
    - Detecta encabezados aunque haya filas de título/resumen arriba.
    - Detecta 'INVITADO EXTERNO' en código de estudiante (tarifa S/ 40).
    - Detecta pagos incompletos ('FALTA CANCELAR', 'Falta pagar' o monto vacío/parcial)
      y los carga como PENDIENTE_PAGO (sin QR) para completar el cobro en puerta.
    """
    ext = os.path.splitext(filename or '')[1].lower()
    if ext == '.csv':
        texto = contenido_bytes.decode('utf-8-sig', errors='replace')
        rows = list(csv.reader(io.StringIO(texto)))
    elif ext == '.xlsx':
        wb = openpyxl.load_workbook(io.BytesIO(contenido_bytes), read_only=True, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        wb.close()
    else:
        raise ValueError('Para importar pagados usa un archivo .xlsx o .csv.')

    header_row_idx, idx = _encontrar_fila_encabezado(rows, _mapear_columnas_pagados)
    if header_row_idx is None:
        raise ValueError('El archivo debe contener al menos las columnas de DNI y Nombres/Apellidos.')

    creados = 0
    actualizados = 0
    pendientes_parciales = 0
    omitidos = 0
    detalle_omitidos = []
    ahora = timezone.now()

    for row_num, row in enumerate(rows[header_row_idx + 1:], start=header_row_idx + 2):
        # Ignorar filas completamente vacías o solo con número de orden
        valores_texto = [str(c or '').strip() for c in row]
        if not any(v for v in valores_texto):
            continue

        try:
            nom = str(row[idx['nombre']] if idx['nombre'] is not None and idx['nombre'] < len(row) and row[idx['nombre']] is not None else '').strip()
            ap = str(row[idx['apellidos']] if idx['apellidos'] is not None and idx['apellidos'] < len(row) and row[idx['apellidos']] is not None else '').strip()
            nombre_completo = re.sub(r'\s+', ' ', f'{ap} {nom}'.strip() if ap and nom else (ap or nom)).upper()

            dni_raw = str(row[idx['dni']] if idx['dni'] < len(row) and row[idx['dni']] is not None else '').strip()
            dni = normalizar_dni(dni_raw)

            if not nombre_completo and not dni_raw:
                continue

            if len(nombre_completo) < 2:
                omitidos += 1
                detalle_omitidos.append(f'Fila {row_num}: DNI {dni_raw} — falta nombre')
                continue

            fila_completa_upper = ' '.join(valores_texto).upper()
            tiene_marca_falta = 'FALTA' in fila_completa_upper

            codigo_raw = str(row[idx['codigo']] if idx['codigo'] is not None and idx['codigo'] < len(row) and row[idx['codigo']] is not None else '').strip()
            codigo_upper = codigo_raw.upper()
            dni_upper = dni_raw.upper()

            es_docente = ('DOCENTE' in dni_upper) or ('DOCENTE' in codigo_upper)
            es_aparte = 'APARTE' in codigo_upper
            es_invitado_externo = (not es_docente) and (es_aparte or 'EXTERNO' in codigo_upper or 'INVITADO' in codigo_upper)

            if es_docente or es_invitado_externo or es_aparte or 'FALTA' in codigo_upper:
                codigo = ''
            else:
                codigo = normalizar_codigo(codigo_raw)

            # Resolver identificador DNI (soporta 8 dígitos, 7 dígitos, DOCENTE sin DNI o alumno con código sin DNI)
            if len(dni) == 8:
                dni_final = dni
            elif es_docente:
                # Identificador estable para docentes sin DNI numérico (no duplica al re-sincronizar)
                h = hashlib.sha256(nombre_completo.encode('utf-8')).hexdigest()[:6].upper()
                dni_final = f'DOC-{h}'
            elif len(dni) == 7:
                dni_final = dni
            elif codigo:
                dni_final = f'COD-{codigo[:15]}'
            else:
                omitidos += 1
                detalle_omitidos.append(f'Fila {row_num}: {nombre_completo} — sin DNI ni código ({dni_raw or "vacío"})')
                continue

            celular = ''
            if idx['celular'] is not None and idx['celular'] < len(row) and row[idx['celular']] is not None:
                cel_clean = normalizar_celular(str(row[idx['celular']]))
                if len(cel_clean) == 9:
                    celular = cel_clean

            # Determinar monto y tipo de asistente (DOCENTE tiene precio variable según el Excel)
            monto_excel = None
            if idx['monto'] is not None and idx['monto'] < len(row) and row[idx['monto']] is not None:
                m_str = re.sub(r'[^\d.,]', '', str(row[idx['monto']])).replace(',', '.')
                if m_str:
                    try:
                        monto_excel = Decimal(m_str)
                    except Exception:
                        monto_excel = None

            es_padron, monto_padron, padron_obj = calcular_tarifa(dni=dni, codigo_alumno=codigo)
            if es_docente:
                tipo_asistente = Ticket.TipoAsistente.DOCENTE
                es_matriculado = False
                tarifa_esperada = monto_excel if (monto_excel is not None and monto_excel > 0) else Decimal('50.00')
            elif es_invitado_externo:
                tipo_asistente = Ticket.TipoAsistente.EXTERNO
                es_matriculado = False
                tarifa_esperada = Decimal(settings.TARIFA_EXTERNO)
            elif codigo or es_padron or (monto_excel is not None and monto_excel >= Decimal('50.00')):
                tipo_asistente = Ticket.TipoAsistente.MATRICULADO
                es_matriculado = True
                tarifa_esperada = Decimal(settings.TARIFA_MATRICULADO)
            else:
                tipo_asistente = Ticket.TipoAsistente.EXTERNO
                es_matriculado = False
                tarifa_esperada = Decimal(settings.TARIFA_EXTERNO)

            # Si es DOCENTE con precio variable > 0 y no dice FALTA, se considera PAGADO completo
            if es_docente:
                pago_incompleto = tiene_marca_falta or (monto_excel is None or monto_excel <= 0)
            else:
                pago_incompleto = tiene_marca_falta or (monto_excel is None or monto_excel <= 0) or (monto_excel < tarifa_esperada)

            monto_final = tarifa_esperada if pago_incompleto else monto_excel
            monto_abonado = (monto_excel if (monto_excel is not None and monto_excel > 0) else Decimal('0.00')) if pago_incompleto else monto_final
            saldo_restante = max(monto_final - monto_abonado, Decimal('0.00'))
            nota_pago_val = f'Abonó S/ {monto_abonado:.2f} · Falta S/ {saldo_restante:.2f}' if pago_incompleto else ''
            estado_pago_final = Ticket.EstadoPago.PENDIENTE_PAGO if pago_incompleto else Ticket.EstadoPago.PAGADO

            if pago_incompleto:
                pendientes_parciales += 1

            metodo = Ticket.MetodoPago.YAPE
            if idx['metodo'] is not None and idx['metodo'] < len(row) and row[idx['metodo']] is not None:
                m_txt = str(row[idx['metodo']]).upper()
                if 'PLIN' in m_txt:
                    metodo = Ticket.MetodoPago.PLIN
                elif 'EFECT' in m_txt or 'CAJA' in m_txt:
                    metodo = Ticket.MetodoPago.EFECTIVO

            filtro_existente = Q(dni=dni_final)
            if codigo:
                filtro_existente |= Q(codigo_alumno__iexact=codigo)

            existente = Ticket.objects.filter(
                estado_pago__in=[Ticket.EstadoPago.PENDIENTE_PAGO, Ticket.EstadoPago.PAGADO],
            ).filter(filtro_existente).first()

            if existente:
                existente.dni = dni_final
                existente.apellidos_nombres = nombre_completo[:200]
                if codigo:
                    existente.codigo_alumno = codigo
                elif es_aparte or es_invitado_externo or es_docente:
                    existente.codigo_alumno = ''
                if celular:
                    existente.celular = celular
                existente.es_matriculado = es_matriculado
                existente.tipo_asistente = tipo_asistente
                existente.sin_almuerzo = es_aparte
                existente.padron_ref = padron_obj
                existente.monto = monto_final
                existente.metodo_pago = metodo
                # Nunca degradar a PENDIENTE un ticket que ya fue confirmado como PAGADO en puerta
                if existente.estado_pago != Ticket.EstadoPago.PAGADO:
                    existente.estado_pago = estado_pago_final
                    existente.monto_pagado = monto_abonado
                    existente.nota_pago = nota_pago_val
                else:
                    existente.monto_pagado = existente.monto
                    existente.nota_pago = ''
                if existente.estado_pago == Ticket.EstadoPago.PAGADO:
                    existente.qr_payload = existente.qr_payload or generar_token_qr_firmado(existente.token_uuid)
                    existente.pagado_en = existente.pagado_en or ahora
                    existente.aprobado_por = existente.aprobado_por or operador
                else:
                    existente.qr_payload = None
                existente.save()
                if existente.estado_pago == Ticket.EstadoPago.PAGADO:
                    asignar_numero_sorteo_si_corresponde(existente)
                actualizados += 1
            else:
                ticket = Ticket.objects.create(
                    apellidos_nombres=nombre_completo[:200],
                    codigo_alumno=codigo,
                    dni=dni_final,
                    celular=celular,
                    origen=Ticket.OrigenRegistro.PREVENTA_EXCEL,
                    tipo_asistente=tipo_asistente,
                    es_matriculado=es_matriculado,
                    sin_almuerzo=es_aparte,
                    padron_ref=padron_obj,
                    monto=monto_final,
                    monto_pagado=monto_abonado,
                    nota_pago=nota_pago_val,
                    metodo_pago=metodo,
                    estado_pago=estado_pago_final,
                    estado_asistencia=Ticket.EstadoAsistencia.FUERA,
                    pagado_en=ahora if estado_pago_final == Ticket.EstadoPago.PAGADO else None,
                    aprobado_por=operador if estado_pago_final == Ticket.EstadoPago.PAGADO else None,
                )
                if estado_pago_final == Ticket.EstadoPago.PAGADO:
                    ticket.qr_payload = generar_token_qr_firmado(ticket.token_uuid)
                    ticket.save(update_fields=['qr_payload'])
                    asignar_numero_sorteo_si_corresponde(ticket)
                creados += 1
        except Exception as exc:
            omitidos += 1
            detalle_omitidos.append(f'Fila {row_num}: error ({exc})')

    return {
        'creados': creados,
        'actualizados': actualizados,
        'pendientes_parciales': pendientes_parciales,
        'omitidos': omitidos,
        'detalle_omitidos': detalle_omitidos,
    }


def sincronizar_google_sheet_solo_lectura(operador=None, url_override: str = '') -> dict:
    """
    Descarga el Google Sheet estrictamente en modo SOLO LECTURA (HTTP GET a /export?format=csv)
    e importa nuevos pagados/pendientes sin tocar ni modificar jamás el documento original.
    """
    import urllib.request

    url = (url_override or getattr(settings, 'GOOGLE_SHEET_CSV_URL', '') or '').strip()
    if not url:
        raise ValueError('GOOGLE_SHEET_CSV_URL no está configurada.')

    if not url.startswith('https://docs.google.com/spreadsheets/'):
        raise ValueError('URL de Google Sheets inválida.')

    req = urllib.request.Request(
        url,
        headers={'User-Agent': 'PAISI-Acceso-ReadOnlySync/1.0'},
        method='GET',
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        ctype = (resp.headers.get('Content-Type') or '').lower()
        contenido = resp.read()

    if 'text/html' in ctype:
        raise ValueError('El Google Sheet no está compartido en modo lectura pública ("Cualquier persona con el enlace: Lector").')

    return importar_pagados_desde_bytes(contenido, 'google_sheet_sync.csv', operador=operador)


# ==============================================================================
# 4. EXPORTACIÓN DE REPORTES EN EXCEL (.xlsx) CON 3 HOJAS
# ==============================================================================
def exportar_reporte_excel() -> bytes:
    """
    Genera un reporte Excel profesional de 3 hojas:
    1. Resumen Financiero
    2. Listado General de Asistentes
    3. Auditoría de Entradas y Salidas
    """
    wb = openpyxl.Workbook()

    # Estilos reutilizables
    header_fill = PatternFill('solid', fgColor='111827')
    accent_fill = PatternFill('solid', fgColor='1E293B')
    zebra_fill = PatternFill('solid', fgColor='F8FAFC')
    header_font = Font(name='Calibri', size=11, bold=True, color='FFFFFF')
    title_font = Font(name='Calibri', size=15, bold=True, color='0F172A')
    bold_font = Font(name='Calibri', size=11, bold=True, color='0F172A')
    thin_border = Border(
        left=Side(style='thin', color='CBD5E1'),
        right=Side(style='thin', color='CBD5E1'),
        top=Side(style='thin', color='CBD5E1'),
        bottom=Side(style='thin', color='CBD5E1'),
    )

    def estilizar_tabla(ws, start_row, col_count):
        for col in range(1, col_count + 1):
            cell = ws.cell(row=start_row, column=col)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal='center', vertical='center')
            cell.border = thin_border
        ws.row_dimensions[start_row].height = 24

    def auto_ajustar_columnas(ws):
        for col in ws.columns:
            max_len = 0
            col_letter = get_column_letter(col[0].column)
            for cell in col:
                val = str(cell.value or '')
                if len(val) > max_len:
                    max_len = len(val)
            ws.column_dimensions[col_letter].width = min(max(max_len + 4, 14), 42)

    # ------------------------------------------------------------------
    # HOJA 1: RESUMEN FINANCIERO
    # ------------------------------------------------------------------
    ws1 = wb.active
    ws1.title = 'Resumen Financiero'
    ahora = timezone.localtime(timezone.now())

    ws1['A1'] = f'REPORTE FINANCIERO Y DE AFORO — {settings.EVENTO_NOMBRE}'
    ws1['A1'].font = title_font
    ws1['A2'] = f'Generado el: {ahora:%d/%m/%Y %H:%M:%S}'
    ws1['A2'].font = Font(name='Calibri', size=10, italic=True, color='475569')

    pagados = Ticket.objects.filter(estado_pago=Ticket.EstadoPago.PAGADO)
    pendientes = Ticket.objects.filter(estado_pago=Ticket.EstadoPago.PENDIENTE_PAGO)
    anulados = Ticket.objects.filter(estado_pago=Ticket.EstadoPago.ANULADO)

    total_recaudado = pagados.aggregate(s=Sum('monto'))['s'] or Decimal('0.00')
    cant_60 = pagados.filter(es_matriculado=True).count()
    recaudado_60 = pagados.filter(es_matriculado=True).aggregate(s=Sum('monto'))['s'] or Decimal('0.00')
    cant_40 = pagados.filter(es_matriculado=False).count()
    recaudado_40 = pagados.filter(es_matriculado=False).aggregate(s=Sum('monto'))['s'] or Decimal('0.00')
    aforo_actual = pagados.filter(estado_asistencia=Ticket.EstadoAsistencia.INGRESADO).count()
    total_salidas = LogAcceso.objects.filter(tipo_evento=LogAcceso.TipoEvento.SALIDA).count()
    total_reingresos = LogAcceso.objects.filter(tipo_evento=LogAcceso.TipoEvento.REINGRESO).count()

    ws1.append([])
    ws1.append(['Indicador', 'Cantidad', 'Monto (S/)'])
    estilizar_tabla(ws1, 4, 3)

    resumen_rows = [
        ('Entradas Matriculados (S/ 60.00)', cant_60, float(recaudado_60)),
        ('Entradas Externos (S/ 40.00)', cant_40, float(recaudado_40)),
        ('TOTAL RECAUDADO (PAGADOS)', cant_60 + cant_40, float(total_recaudado)),
        ('Solicitudes Pendientes de Pago', pendientes.count(), float(pendientes.aggregate(s=Sum('monto'))['s'] or 0)),
        ('Entradas Anuladas', anulados.count(), 0.0),
        ('Aforo Actual Dentro del Local', aforo_actual, '-'),
        ('Salidas Temporales Registradas', total_salidas, '-'),
        ('Reingresos Registrados', total_reingresos, '-'),
    ]
    for r_idx, fila in enumerate(resumen_rows, start=5):
        ws1.append(list(fila))
        for c in range(1, 4):
            cell = ws1.cell(row=r_idx, column=c)
            cell.border = thin_border
            if r_idx == 7:
                cell.font = bold_font
                cell.fill = PatternFill('solid', fgColor='E2E8F0')
            if c == 3 and isinstance(fila[2], float):
                cell.number_format = '"S/ "#,##0.00'

    # Desglose por método de pago
    ws1.append([])
    start_m = ws1.max_row + 1
    ws1.append(['Método de Pago (Solo Pagados)', 'Entradas', 'Subtotal (S/)'])
    estilizar_tabla(ws1, start_m, 3)

    metodos = pagados.values('metodo_pago').annotate(c=Count('id'), s=Sum('monto')).order_by('-s')
    for m in metodos:
        ws1.append([m['metodo_pago'], m['c'], float(m['s'] or 0)])
        r = ws1.max_row
        for c in range(1, 4):
            cell = ws1.cell(row=r, column=c)
            cell.border = thin_border
            if c == 3:
                cell.number_format = '"S/ "#,##0.00'

    auto_ajustar_columnas(ws1)

    # ------------------------------------------------------------------
    # HOJA 2: LISTADO GENERAL DE ASISTENTES
    # ------------------------------------------------------------------
    ws2 = wb.create_sheet(title='Listado General')
    headers_2 = [
        'DNI', 'Código Alumno', 'Apellidos y Nombres', 'N° Ticket Sorteo',
        'Tipo', 'Tarifa (S/)', 'Abonado (S/)', 'Método Pago', 'Estado Pago',
        'Estado Presencia', 'Ingresos', 'Salidas',
        'Aprobado Por', 'Fecha Registro', 'Fecha Pago',
    ]
    ws2.append(headers_2)
    estilizar_tabla(ws2, 1, len(headers_2))

    def limpiar_celda_excel(val):
        """Previene Excel/CSV Formula Injection (CWE-1236) en campos de texto."""
        if isinstance(val, str) and val and val[0] in ('=', '+', '-', '@', '\t', '\r'):
            return "'" + val
        return val

    tickets = Ticket.objects.select_related('aprobado_por').order_by('-creado_en')
    for i, t in enumerate(tickets, start=2):
        creado_local = timezone.localtime(t.creado_en).strftime('%d/%m/%Y %H:%M:%S')
        pagado_local = timezone.localtime(t.pagado_en).strftime('%d/%m/%Y %H:%M:%S') if t.pagado_en else '-'
        ws2.append([
            limpiar_celda_excel(t.dni),
            limpiar_celda_excel(t.codigo_alumno or '-'),
            limpiar_celda_excel(t.apellidos_nombres),
            f'#{t.numero_sorteo}' if t.numero_sorteo else '-',
            t.get_tipo_asistente_display(),
            float(t.monto),
            float(t.monto_pagado),
            t.get_metodo_pago_display(),
            t.get_estado_pago_display(),
            t.get_estado_asistencia_display(),
            t.total_ingresos,
            t.total_salidas,
            limpiar_celda_excel(t.aprobado_por.username if t.aprobado_por else '-'),
            creado_local,
            pagado_local,
        ])
        for c in range(1, len(headers_2) + 1):
            cell = ws2.cell(row=i, column=c)
            cell.border = thin_border
            if i % 2 == 0:
                cell.fill = zebra_fill
            if c in (6, 7):
                cell.number_format = '"S/ "#,##0.00'

    auto_ajustar_columnas(ws2)

    # ------------------------------------------------------------------
    # HOJA 3: AUDITORÍA DE ENTRADAS Y SALIDAS
    # ------------------------------------------------------------------
    ws3 = wb.create_sheet(title='Auditoria Accesos')
    headers_3 = [
        'Fecha y Hora', 'Evento', 'DNI', 'Código Alumno',
        'Asistente', 'Staff / Operador', 'Observación',
    ]
    ws3.append(headers_3)
    estilizar_tabla(ws3, 1, len(headers_3))

    logs = LogAcceso.objects.select_related('ticket', 'operador').order_by('-fecha_hora')
    for i, log in enumerate(logs, start=2):
        fh = timezone.localtime(log.fecha_hora).strftime('%d/%m/%Y %H:%M:%S')
        ws3.append([
            fh,
            log.get_tipo_evento_display(),
            log.ticket.dni,
            log.ticket.codigo_alumno or '-',
            log.ticket.apellidos_nombres,
            log.operador.username if log.operador else 'Sistema',
            log.observacion,
        ])
        for c in range(1, len(headers_3) + 1):
            cell = ws3.cell(row=i, column=c)
            cell.border = thin_border
            if i % 2 == 0:
                cell.fill = zebra_fill

    auto_ajustar_columnas(ws3)

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
