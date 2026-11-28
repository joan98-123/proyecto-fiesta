import io
import json
from decimal import Decimal

import openpyxl
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import Client, TestCase
from django.urls import reverse

from .models import LogAcceso, PadronMatriculado, Ticket
from .utils import generar_token_qr_firmado, verificar_token_qr_firmado

User = get_user_model()


class FiestaControlAccesoTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        self.staff = User.objects.create_user(username='staff1', password='PasswordSeguro123!')
        self.matriculado = PadronMatriculado.objects.create(
            codigo_alumno='2026100001',
            dni='71234561',
            apellidos_nombres='QUISPE MAMANI, CARLOS ALBERTO',
            carrera='Ingeniería de Sistemas',
        )

    def test_tarifa_backend_estricta_matriculado_vs_externo(self):
        # 1. Matriculado intenta enviar monto manipulado (S/ 1.00) -> Backend fuerza S/ 60.00
        res1 = self.client.post(
            reverse('acceso:api_crear_registro'),
            data=json.dumps({
                'dni': '71234561',
                'codigo_alumno': '2026100001',
                'apellidos_nombres': 'Quispe Mamani Carlos',
                'celular': '987654321',
                'metodo_pago': 'YAPE',
                'monto': '1.00',  # Intento de manipulación desde frontend
            }),
            content_type='application/json',
        )
        self.assertEqual(res1.status_code, 201)
        t1 = Ticket.objects.get(dni='71234561')
        self.assertTrue(t1.es_matriculado)
        self.assertEqual(t1.monto, Decimal('60.00'))

        # 2. Externo (no está en padrón) -> Backend fuerza S/ 40.00
        res2 = self.client.post(
            reverse('acceso:api_crear_registro'),
            data=json.dumps({
                'dni': '79999999',
                'codigo_alumno': '',
                'apellidos_nombres': 'Perez Gomez Juan',
                'celular': '912345678',
                'metodo_pago': 'EFECTIVO',
                'monto': '0.00',
            }),
            content_type='application/json',
        )
        self.assertEqual(res2.status_code, 201)
        t2 = Ticket.objects.get(dni='79999999')
        self.assertFalse(t2.es_matriculado)
        self.assertEqual(t2.monto, Decimal('40.00'))

    def test_dni_duplicado_activo_rechazado(self):
        payload = {
            'dni': '71234561',
            'codigo_alumno': '2026100001',
            'apellidos_nombres': 'Carlos Quispe',
            'celular': '987654321',
            'metodo_pago': 'YAPE',
        }
        r1 = self.client.post(reverse('acceso:api_crear_registro'), json.dumps(payload), content_type='application/json')
        r2 = self.client.post(reverse('acceso:api_crear_registro'), json.dumps(payload), content_type='application/json')
        self.assertEqual(r1.status_code, 201)
        self.assertEqual(r2.status_code, 409)

    def test_flujo_completo_pago_qr_y_antipassback(self):
        # Crear ticket
        res = self.client.post(
            reverse('acceso:api_crear_registro'),
            json.dumps({
                'dni': '71234561',
                'codigo_alumno': '2026100001',
                'apellidos_nombres': 'Carlos Quispe',
                'celular': '987654321',
                'metodo_pago': 'YAPE',
            }),
            content_type='application/json',
        )
        ticket = Ticket.objects.get(dni='71234561')
        self.assertIsNone(ticket.qr_payload)

        # Confirmar pago requiere login
        unauth = self.client.post(reverse('acceso:api_confirmar_pago', args=[ticket.id]))
        self.assertEqual(unauth.status_code, 302)

        # Login staff y confirmar pago
        self.client.force_login(self.staff)
        conf = self.client.post(
            reverse('acceso:api_confirmar_pago', args=[ticket.id]),
            json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(conf.status_code, 200)
        ticket.refresh_from_db()
        self.assertEqual(ticket.estado_pago, Ticket.EstadoPago.PAGADO)
        self.assertIsNotNone(ticket.qr_payload)
        self.assertEqual(ticket.aprobado_por, self.staff)

        scan_url = reverse('acceso:api_procesar_escaneo')

        # 1. Primer ingreso (FUERA -> INGRESADO) => PERMITIDO
        s1 = self.client.post(scan_url, json.dumps({'qr_data': ticket.qr_payload, 'modo': 'ENTRADA'}), content_type='application/json')
        self.assertEqual(s1.status_code, 200)
        self.assertEqual(s1.json()['estado_ui'], 'PERMITIDO')

        # 2. Segundo ingreso sin salida (Anti-Passback) => DENEGADO 409
        s2 = self.client.post(scan_url, json.dumps({'qr_data': ticket.qr_payload, 'modo': 'ENTRADA'}), content_type='application/json')
        self.assertEqual(s2.status_code, 409)
        self.assertEqual(s2.json()['estado_ui'], 'DENEGADO')

        # 3. Salida temporal (INGRESADO -> FUERA) => SALIDA
        s3 = self.client.post(scan_url, json.dumps({'qr_data': ticket.qr_payload, 'modo': 'SALIDA'}), content_type='application/json')
        self.assertEqual(s3.status_code, 200)
        self.assertEqual(s3.json()['estado_ui'], 'SALIDA')

        # 4. Segunda salida estando FUERA => ADVERTENCIA 409
        s4 = self.client.post(scan_url, json.dumps({'qr_data': ticket.qr_payload, 'modo': 'SALIDA'}), content_type='application/json')
        self.assertEqual(s4.status_code, 409)

        # 5. Reingreso (FUERA -> INGRESADO) => PERMITIDO + log REINGRESO
        s5 = self.client.post(scan_url, json.dumps({'qr_data': ticket.qr_payload, 'modo': 'ENTRADA'}), content_type='application/json')
        self.assertEqual(s5.status_code, 200)
        self.assertTrue(LogAcceso.objects.filter(ticket=ticket, tipo_evento=LogAcceso.TipoEvento.REINGRESO).exists())

        # 6. QR falsificado / alterado => DENEGADO 400
        tampered = ticket.qr_payload[:-4] + 'ffff'
        s6 = self.client.post(scan_url, json.dumps({'qr_data': tampered, 'modo': 'ENTRADA'}), content_type='application/json')
        self.assertEqual(s6.status_code, 400)

    def test_hmac_qr_firma_y_verificacion(self):
        t = Ticket.objects.create(
            apellidos_nombres='TEST USER',
            dni='70000001',
            celular='999999999',
        )
        token = generar_token_qr_firmado(t.token_uuid)
        self.assertEqual(verificar_token_qr_firmado(token), t.token_uuid)
        self.assertIsNone(verificar_token_qr_firmado('FUP1.invalid.signature'))

    def test_proteccion_fuerza_bruta_login(self):
        url = reverse('acceso:staff_login')
        for _ in range(5):
            r = self.client.post(url, {'username': 'staff1', 'password': 'incorrecta'})
            self.assertEqual(r.status_code, 200)
        # 6to intento bloqueado con HTTP 429
        r_blocked = self.client.post(url, {'username': 'staff1', 'password': 'PasswordSeguro123!'})
        self.assertEqual(r_blocked.status_code, 429)

    def test_exportar_excel_tres_hojas(self):
        self.client.force_login(self.staff)
        res = self.client.get(reverse('acceso:exportar_excel'))
        self.assertEqual(res.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(res.content))
        self.assertEqual(wb.sheetnames, ['Resumen Financiero', 'Listado General', 'Auditoria Accesos'])

    def test_sqlite_wal_configurado(self):
        if connection.vendor == 'sqlite':
            with connection.cursor() as cursor:
                cursor.execute('PRAGMA journal_mode;')
                mode = cursor.fetchone()[0].lower()
                # En BD en memoria (:memory:) SQLite usa 'memory', en archivo usa 'wal'
                self.assertIn(mode, ('wal', 'memory'))

    def test_importar_pagados_sin_celular_y_consulta_publica(self):
        from .utils import importar_pagados_desde_bytes

        csv_bytes = (
            'dni,codigo_alumno,apellidos_nombres,monto\n'
            '71234561,20210001,"QUISPE MAMANI, CARLOS ALBERTO",60\n'
            '78888888,,"LOPEZ DIAZ, ANA MARIA",40\n'
        ).encode('utf-8')

        res = importar_pagados_desde_bytes(csv_bytes, 'pagados.csv', operador=self.staff)
        self.assertEqual(res['creados'], 2)

        t_ext = Ticket.objects.get(dni='78888888')
        self.assertEqual(t_ext.estado_pago, Ticket.EstadoPago.PAGADO)
        self.assertEqual(t_ext.celular, '')
        self.assertIsNotNone(t_ext.qr_payload)

        # Consulta pública con un solo campo (DNI o Código de Alumno)
        c_res = self.client.post(
            reverse('acceso:api_consultar_ticket'),
            json.dumps({'identificador': '78888888'}),
            content_type='application/json',
        )
        self.assertEqual(c_res.status_code, 200)
        self.assertIsNotNone(c_res.json()['ticket']['qr_base64'])

        # También funciona consultando solo por Código de Alumno
        c_cod = self.client.post(
            reverse('acceso:api_consultar_ticket'),
            json.dumps({'identificador': '20210001'}),
            content_type='application/json',
        )
        self.assertEqual(c_cod.status_code, 200)
        self.assertEqual(c_cod.json()['ticket']['dni'], '71234561')

        # Pase digital compartible accesible por UUID
        p_res = self.client.get(reverse('acceso:pase_digital', args=[t_ext.token_uuid]))
        self.assertEqual(p_res.status_code, 200)

        # Descarga del Pase Digital completo en PNG (900x1260 para externo sin sorteo)
        from PIL import Image
        dl_res = self.client.get(reverse('acceso:descargar_qr_png', args=[t_ext.token_uuid]))
        self.assertEqual(dl_res.status_code, 200)
        self.assertEqual(dl_res['Content-Type'], 'image/png')
        self.assertIsNone(t_ext.numero_sorteo)
        im = Image.open(io.BytesIO(dl_res.content))
        self.assertEqual(im.size, (900, 1260))

        # Matriculado recibe número aleatorio único de 3 dígitos y PNG extendido (900x1370)
        t_mat = Ticket.objects.get(dni='71234561')
        self.assertIsNotNone(t_mat.numero_sorteo)
        self.assertRegex(t_mat.numero_sorteo, r'^\d{3}$')
        dl_mat = self.client.get(reverse('acceso:descargar_qr_png', args=[t_mat.token_uuid]))
        self.assertEqual(dl_mat.status_code, 200)
        im_mat = Image.open(io.BytesIO(dl_mat.content))
        self.assertEqual(im_mat.size, (900, 1370))

    def test_envio_automatico_whatsapp_waha_y_evolution(self):
        import os
        from unittest.mock import MagicMock, patch
        from .utils import enviar_qr_whatsapp_automatico

        t = Ticket.objects.create(
            apellidos_nombres='PRUEBA WSP',
            dni='70000099',
            celular='918622648',
            estado_pago=Ticket.EstadoPago.PAGADO,
        )
        t.qr_payload = generar_token_qr_firmado(t.token_uuid)
        t.save(update_fields=['qr_payload'])

        mock_resp = MagicMock()
        mock_resp.status = 201
        mock_resp.__enter__.return_value = mock_resp

        # 1. Probar WAHA
        with patch.dict(os.environ, {
            'WHATSAPP_PROVIDER': 'WAHA',
            'WHATSAPP_API_URL': 'http://127.0.0.1:3000',
            'WHATSAPP_API_KEY': 'testkey',
            'WHATSAPP_SESSION_NAME': 'default',
        }):
            with patch('urllib.request.urlopen', return_value=mock_resp) as m_open:
                res = enviar_qr_whatsapp_automatico(t, url_pase='https://fiesta.pe/pase/123')
                self.assertTrue(res['enviado'])
                self.assertEqual(res['provider'], 'WAHA')
                req = m_open.call_args[0][0]
                self.assertEqual(req.full_url, 'http://127.0.0.1:3000/api/sendImage')
                payload = json.loads(req.data.decode('utf-8'))
                self.assertEqual(payload['chatId'], '51918622648@c.us')
                self.assertEqual(payload['file']['mimetype'], 'image/png')
                self.assertTrue(len(payload['file']['data']) > 100)

        # 2. Probar EVOLUTION API
        with patch.dict(os.environ, {
            'WHATSAPP_PROVIDER': 'EVOLUTION',
            'WHATSAPP_API_URL': 'http://127.0.0.1:8080',
            'WHATSAPP_API_KEY': 'evokey',
            'WHATSAPP_SESSION_NAME': 'fiesta',
        }):
            with patch('urllib.request.urlopen', return_value=mock_resp) as m_open:
                res = enviar_qr_whatsapp_automatico(t, url_pase='https://fiesta.pe/pase/123')
                self.assertTrue(res['enviado'])
                self.assertEqual(res['provider'], 'EVOLUTION')
                req = m_open.call_args[0][0]
                self.assertEqual(req.full_url, 'http://127.0.0.1:8080/message/sendMedia/fiesta')
                payload = json.loads(req.data.decode('utf-8'))
                self.assertEqual(payload['number'], '51918622648')
                self.assertEqual(payload['mediatype'], 'image')


