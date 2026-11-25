import os
from django.core.management.base import BaseCommand, CommandError
from acceso.models import PadronMatriculado
from acceso.utils import importar_padron_desde_bytes


ALUMNOS_EJEMPLO = [
    ('20210001', '71234561', 'QUISPE MAMANI, CARLOS ALBERTO', 'Ingeniería de Sistemas'),
    ('20210002', '71234562', 'GARCIA TORRES, MARIA FERNANDA', 'Administración de Empresas'),
    ('20220115', '72345678', 'RODRIGUEZ SILVA, LUIS MIGUEL', 'Ingeniería Industrial'),
    ('20220220', '73456789', 'MENDOZA VARGAS, VALERIA SOFIA', 'Arquitectura'),
    ('20230310', '74567890', 'CHAVEZ FLORES, DIEGO ANDRES', 'Derecho'),
    ('20230445', '75678901', 'RAMIREZ CASTILLO, CAMILA LUCIA', 'Contabilidad'),
    ('20240501', '76789012', 'SALAZAR PAREDES, SEBASTIAN JOSE', 'Ingeniería Civil'),
    ('20240612', '77890123', 'DELGADO RIOS, ARIANA NICOLE', 'Medicina Humana'),
]


class Command(BaseCommand):
    help = 'Importa el padrón de alumnos matriculados desde un archivo .csv, .xlsx o .db, o carga datos de ejemplo.'

    def add_arguments(self, parser):
        parser.add_argument(
            'archivo',
            nargs='?',
            type=str,
            help='Ruta al archivo .csv, .xlsx o .db con columnas de Código, DNI y Apellidos/Nombres.',
        )
        parser.add_argument(
            '--ejemplo',
            action='store_true',
            help='Carga 8 alumnos matriculados de prueba para verificar el sistema inmediatamente.',
        )

    def handle(self, *args, **options):
        if options['ejemplo']:
            creados = 0
            for codigo, dni, nombre, carrera in ALUMNOS_EJEMPLO:
                _, created = PadronMatriculado.objects.update_or_create(
                    dni=dni,
                    defaults={
                        'codigo_alumno': codigo,
                        'apellidos_nombres': nombre,
                        'carrera': carrera,
                    },
                )
                if created:
                    creados += 1
            self.stdout.write(
                self.style.SUCCESS(
                    f'Padrón de ejemplo cargado correctamente. Nuevos: {creados}, Total en padrón: {PadronMatriculado.objects.count()}.'
                )
            )
            return

        ruta = options.get('archivo')
        if not ruta:
            raise CommandError('Debes indicar la ruta de un archivo (.csv, .xlsx, .db) o usar --ejemplo.')

        if not os.path.exists(ruta):
            raise CommandError(f'El archivo no existe: {ruta}')

        with open(ruta, 'rb') as f:
            contenido = f.read()

        try:
            res = importar_padron_desde_bytes(contenido, os.path.basename(ruta))
        except Exception as exc:
            raise CommandError(f'Error al importar padrón: {exc}')

        self.stdout.write(
            self.style.SUCCESS(
                f"Importación finalizada — Creados: {res['creados']} | Actualizados: {res['actualizados']} | Omitidos/Errores: {res['errores']}"
            )
        )
