from django.apps import AppConfig
from django.db.backends.signals import connection_created


def configurar_sqlite_wal(sender, connection, **kwargs):
    """
    Activa el modo WAL (Write-Ahead Logging) y parámetros de concurrencia
    en cada nueva conexión SQLite para soportar escaneos simultáneos en puerta.
    """
    if connection.vendor == 'sqlite':
        with connection.cursor() as cursor:
            cursor.execute('PRAGMA journal_mode=WAL;')
            cursor.execute('PRAGMA synchronous=NORMAL;')
            cursor.execute('PRAGMA busy_timeout=15000;')
            cursor.execute('PRAGMA foreign_keys=ON;')


class AccesoConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'acceso'
    verbose_name = 'Control de Acceso y Entradas'

    def ready(self):
        connection_created.connect(configurar_sqlite_wal)
