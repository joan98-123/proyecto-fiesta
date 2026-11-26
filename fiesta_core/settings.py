"""
Configuración principal de Django para el Sistema de Control de Acceso
y Venta de Entradas en Puerta — Fiesta Universitaria.
Endurecido bajo buenas prácticas OWASP y SQLite en modo WAL.
"""
import os
from pathlib import Path
import dj_database_url
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

# Cargar variables de entorno desde .env si existe (sin sobrescribir variables reales del servidor)
load_dotenv(BASE_DIR / '.env', override=False)

# ==============================================================================
# SEGURIDAD Y SECRETOS (Sin credenciales quemadas en código)
# ==============================================================================
SECRET_KEY = os.environ.get('DJANGO_SECRET_KEY')
if not SECRET_KEY:
    # Solo para arranque local si no se configuró .env aún
    import secrets
    SECRET_KEY = 'dev-insecure-' + secrets.token_urlsafe(48)

DEBUG = os.environ.get('DJANGO_DEBUG', 'True').strip().lower() in ('1', 'true', 'yes', 'on')

_raw_hosts = os.environ.get('DJANGO_ALLOWED_HOSTS', 'localhost,127.0.0.1,.vercel.app')
ALLOWED_HOSTS = [h.strip() for h in _raw_hosts.split(',') if h.strip()]
if os.environ.get('VERCEL') and '.vercel.app' not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append('.vercel.app')

_raw_csrf_origins = os.environ.get('DJANGO_CSRF_TRUSTED_ORIGINS', '')
CSRF_TRUSTED_ORIGINS = [o.strip() for o in _raw_csrf_origins.split(',') if o.strip()]
if os.environ.get('VERCEL') and 'https://*.vercel.app' not in CSRF_TRUSTED_ORIGINS:
    CSRF_TRUSTED_ORIGINS.append('https://*.vercel.app')

# Clave HMAC dedicada para firmar tokens QR (separada de SECRET_KEY si se define)
QR_SIGNING_KEY = os.environ.get('QR_SIGNING_KEY') or f'qr-hmac::{SECRET_KEY}'

# Configuración de datos del evento / pagos (personalizable vía .env)
EVENTO_NOMBRE = os.environ.get('EVENTO_NOMBRE', 'Almuerzo de Confraternidad PAISI')
EVENTO_SUBTITULO = os.environ.get('EVENTO_SUBTITULO', 'Control de Acceso & Entradas en Puerta')
YAPE_PLIN_NUMERO = os.environ.get('YAPE_PLIN_NUMERO', '918 622 648')
YAPE_PLIN_TITULAR = os.environ.get('YAPE_PLIN_TITULAR', 'Brigit Gallardo')
GOOGLE_SHEET_CSV_URL = os.environ.get('GOOGLE_SHEET_CSV_URL', '').strip()

# Tarifas oficiales (fuente única de verdad en el backend)
TARIFA_MATRICULADO = '60.00'
TARIFA_EXTERNO = '40.00'

# ==============================================================================
# APLICACIONES Y MIDDLEWARE
# ==============================================================================
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'acceso.apps.AccesoConfig',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'fiesta_core.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'acceso.context_processors.evento_context',
            ],
        },
    },
]

WSGI_APPLICATION = 'fiesta_core.wsgi.application'
ASGI_APPLICATION = 'fiesta_core.asgi.application'

# ==============================================================================
# BASE DE DATOS: Postgres en la nube (DATABASE_URL) o SQLite WAL en local
# ==============================================================================
_database_url = os.environ.get('DATABASE_URL', '').strip() or os.environ.get('POSTGRES_URL', '').strip()
if _database_url:
    DATABASES = {
        'default': dj_database_url.parse(
            _database_url,
            conn_max_age=0,
            ssl_require=True,
        )
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
            'OPTIONS': {
                'timeout': 20,  # Espera hasta 20s ante contención de escritura
            },
        }
    }

# ==============================================================================
# CACHÉ (Para control de fuerza bruta en /login/)
# ==============================================================================
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'fiesta-auth-ratelimit',
    }
}

# ==============================================================================
# VALIDACIÓN DE CONTRASEÑAS Y AUTENTICACIÓN
# ==============================================================================
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator', 'OPTIONS': {'min_length': 8}},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LOGIN_URL = '/login/'
LOGIN_REDIRECT_URL = '/panel/'
LOGOUT_REDIRECT_URL = '/login/'

# ==============================================================================
# ENDURECIMIENTO DE SESIONES, COOKIES Y CABECERAS HTTP (OWASP)
# ==============================================================================
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
SESSION_COOKIE_AGE = 60 * 60 * 12  # 12 horas (duración del evento)
SESSION_EXPIRE_AT_BROWSER_CLOSE = False

CSRF_COOKIE_HTTPONLY = False  # Necesario si JS lee csrftoken; también se inyecta vía meta/header
CSRF_COOKIE_SAMESITE = 'Lax'

SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'
SECURE_REFERRER_POLICY = 'same-origin'

if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_SSL_REDIRECT = os.environ.get('DJANGO_SECURE_SSL_REDIRECT', 'False').lower() == 'true'
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True

# Límite de carga de archivos (10 MB para padrón Excel/CSV/DB)
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024

# ==============================================================================
# INTERNACIONALIZACIÓN (Perú)
# ==============================================================================
LANGUAGE_CODE = 'es-pe'
TIME_ZONE = 'America/Lima'
USE_I18N = True
USE_TZ = True

# ==============================================================================
# ARCHIVOS ESTÁTICOS
# ==============================================================================
STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
