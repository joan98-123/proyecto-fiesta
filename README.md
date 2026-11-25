# Fiesta Universitaria — Sistema de Control de Acceso y Venta en Puerta

Sistema web completo en **Python 3 + Django + SQLite (modo WAL)** para control de acceso Anti-Passback, venta de entradas en puerta con flujo guiado de 4 pasos, importación de padrón/preventa Excel y envío automático de códigos QR por WhatsApp (vía WebSockets con **Baileys / WAHA / Evolution API**).

## Características Principales
- **Flujo público de 4 pasos (Mobile-First, Dark Mode):** Registro de datos con cálculo automático de tarifa en backend (**S/ 60.00** matriculado vs **S/ 40.00** externo), verificación de pago en tiempo real, generación de QR firmado (`UUIDv4` + `HMAC-SHA256`) y entrega digital (descarga PNG + WhatsApp).
- **Consulta pública de QR:** Los asistentes de preventa o puerta pueden consultar y descargar su QR en cualquier momento con su DNI y Código de Alumno / Celular / Apellido.
- **Panel de Control Administrativo (`/panel/`):** KPIs en vivo, cola de pagos pendientes con auto-refresco cada 5s, importador de Padrón (`.csv`, `.xlsx`, `.db`), importador de Pagados de Preventa (`.xlsx`, `.csv`) y exportación de reportes Excel de 3 hojas (`Resumen Financiero`, `Listado General`, `Auditoria Accesos`).
- **Escáner QR Anti-Passback (`/panel/escaner/`):** Exclusivo para staff/admin (`@login_required`) con cámara web (`html5-qrcode`), selector **MODO ENTRADA / MODO SALIDA**, control reversible `FUERA ↔ INGRESADO` y transacciones atómicas (`select_for_update`).
- **Envío automático de QR por WhatsApp (`whatsapp_bot/`):** Motor ligero autoalojado con **Baileys (WebSockets)** sin navegador y compatible con `WAHA` / `Evolution API` / `docker-compose.whatsapp.yml`.

## Instalación en Servidor / Local

```bash
# 1. Crear entorno virtual e instalar dependencias
python3 -m venv venv
source venv/bin/activate   # En Windows: venv\Scripts\activate
pip install -r requirements.txt

# 2. Configurar variables de entorno
cp .env.example .env
# Editar .env con DJANGO_SECRET_KEY, QR_SIGNING_KEY, DJANGO_ALLOWED_HOSTS, etc.

# 3. Crear base de datos vacía y superusuario
python manage.py migrate
python manage.py createsuperuser
python manage.py collectstatic --noinput

# 4. Levantar servidor Django (Producción)
gunicorn fiesta_core.wsgi:application --bind 0.0.0.0:8000 --workers 2 --threads 4
```

## Bot de WhatsApp Automático (Baileys WebSocket)

```bash
cd whatsapp_bot
npm install
node server.js
```
Luego abre `http://127.0.0.1:3000/dashboard` y escanea el QR una sola vez desde **WhatsApp → Dispositivos vinculados**.
