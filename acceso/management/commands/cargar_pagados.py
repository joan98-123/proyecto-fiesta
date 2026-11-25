import os
from django.core.management.base import BaseCommand, CommandError
from acceso.utils import importar_pagados_desde_bytes


class Command(BaseCommand):
    help = 'Importa un Excel (.xlsx) o CSV (.csv) de asistentes que YA PAGARON y genera sus QR firmados.'

    def add_arguments(self, parser):
        parser.add_argument('archivo', type=str, help='Ruta al archivo .xlsx o .csv de pagados.')

    def handle(self, *args, **options):
        ruta = options['archivo']
        if not os.path.exists(ruta):
            raise CommandError(f'El archivo no existe: {ruta}')

        with open(ruta, 'rb') as f:
            contenido = f.read()

        try:
            res = importar_pagados_desde_bytes(contenido, os.path.basename(ruta))
        except Exception as exc:
            raise CommandError(f'Error al importar pagados: {exc}')

        self.stdout.write(
            self.style.SUCCESS(
                f"Pagados importados — Nuevos: {res['creados']} | Actualizados: {res['actualizados']} | "
                f"En Pendiente (pago incompleto/falta): {res['pendientes_parciales']} | Omitidos: {res['omitidos']}"
            )
        )
        for obs in res.get('detalle_omitidos', []):
            self.stdout.write(self.style.WARNING(f'  ⚠ {obs}'))
