import json
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import login as auth_login, logout as auth_logout
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from .forms import (
    ConsultaTicketForm,
    ImportarPadronForm,
    RegistroTicketForm,
    StaffLoginForm,
)
from .models import LogAcceso, PadronMatriculado, Ticket
from .utils import (
    asignar_numero_sorteo_si_corresponde,
    calcular_tarifa,
    construir_link_whatsapp,
    enviar_qr_whatsapp_automatico,
    exportar_reporte_excel,
    generar_pase_png_bytes,
    generar_qr_base64,
    generar_qr_png_bytes,
    generar_token_qr_firmado,
    importar_padron_desde_bytes,
    importar_pagados_desde_bytes,
    normalizar_celular,
    normalizar_codigo,
    normalizar_dni,
    sincronizar_google_sheet_solo_lectura,
    verificar_token_qr_firmado,
)


# ==============================================================================
# HELPERS DE SEGURIDAD (RATE LIMITING / JSON PARSING)
# ==============================================================================
LOGIN_MAX_INTENTOS = 5
LOGIN_BLOQUEO_SEGUNDOS = 600  # 10 minutos


def _client_ip(request) -> str:
    xff = request.META.get('HTTP_X_FORWARDED_FOR')
    if xff:
        return xff.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR', '0.0.0.0')


def _rate_limit_excedido(key: str, limite: int, ventana_seg: int) -> bool:
    """Rate limiter ligero por IP para endpoints públicos (OWASP API4)."""
    actual = cache.get(key, 0)
    if actual >= limite:
        return True
    cache.set(key, actual + 1, timeout=ventana_seg)
    return False


def _parse_json_body(request) -> dict:
    try:
        return json.loads(request.body.decode('utf-8')) if request.body else {}
    except (ValueError, UnicodeDecodeError):
        return {}


def _serializar_ticket_publico(request, ticket: Ticket) -> dict:
    """Serializa la vista pública de un ticket (solo emite QR cuando está PAGADO)."""
    data = {
        'token_uuid': str(ticket.token_uuid),
        'apellidos_nombres': ticket.apellidos_nombres,
        'codigo_alumno': ticket.codigo_alumno,
        'dni': ticket.dni,
        'numero_sorteo': ticket.numero_sorteo,
        'es_matriculado': ticket.es_matriculado,
        'tarifa_etiqueta': 'Alumno Matriculado' if ticket.es_matriculado else 'Externo / No Matriculado',
        'monto': f'{ticket.monto:.2f}',
        'monto_pagado': f'{ticket.monto_pagado:.2f}',
        'saldo_pendiente': f'{max(ticket.monto - ticket.monto_pagado, Decimal("0.00")):.2f}',
        'metodo_pago': ticket.metodo_pago,
        'metodo_pago_display': ticket.get_metodo_pago_display(),
        'estado_pago': ticket.estado_pago,
        'estado_pago_display': ticket.get_estado_pago_display(),
        'estado_asistencia': ticket.estado_asistencia,
        'estado_asistencia_display': ticket.get_estado_asistencia_display(),
        'creado_en': timezone.localtime(ticket.creado_en).strftime('%d/%m/%Y %H:%M'),
        'pagado_en': timezone.localtime(ticket.pagado_en).strftime('%d/%m/%Y %H:%M:%S') if ticket.pagado_en else None,
        'qr_base64': None,
        'qr_download_url': None,
        'pase_url': None,
    }
    if ticket.estado_pago == Ticket.EstadoPago.PAGADO and ticket.qr_payload:
        download_path = reverse('acceso:descargar_qr_png', kwargs={'token_uuid': ticket.token_uuid})
        pase_path = reverse('acceso:pase_digital', kwargs={'token_uuid': ticket.token_uuid})
        data['qr_base64'] = generar_qr_base64(ticket.qr_payload)
        data['qr_download_url'] = download_path
        data['pase_url'] = request.build_absolute_uri(pase_path)
    return data


# ==============================================================================
# VISTAS PÚBLICAS (ESTUDIANTE / ASISTENTE — SIN LOGIN)
# ==============================================================================
@require_GET
def registro_pasos(request):
    """Vista pública principal con el flujo guiado de 4 pasos (Stepper UI)."""
    return render(request, 'registro_pasos.html')


@require_POST
def api_verificar_padron(request):
    """
    Consulta rápida en tiempo real para informar al estudiante su tarifa (S/ 60 o S/ 40).
    Por seguridad OWASP (evitar enumeración de PII), NO expone nombres de terceros.
    """
    data = _parse_json_body(request)
    dni = normalizar_dni(data.get('dni', ''))
    codigo = normalizar_codigo(data.get('codigo_alumno', ''))

    if len(dni) != 8 and not codigo:
        return JsonResponse({
            'ok': True,
            'consultado': False,
            'es_matriculado': False,
            'monto': settings.TARIFA_EXTERNO,
            'etiqueta': 'Ingresa tu DNI o Código para calcular tu tarifa',
        })

    es_matriculado, monto, _ = calcular_tarifa(dni=dni, codigo_alumno=codigo)
    return JsonResponse({
        'ok': True,
        'consultado': True,
        'es_matriculado': es_matriculado,
        'monto': f'{monto:.2f}',
        'etiqueta': 'Alumno Matriculado (Padrón Verificado)' if es_matriculado else 'Externo / No Matriculado',
    })


@require_POST
def api_crear_registro(request):
    """
    Crea el registro del Paso 1 en estado PENDIENTE_PAGO.
    El monto se calcula y fuerza estrictamente en el backend ignorando cualquier monto del cliente.
    """
    data = _parse_json_body(request)
    form = RegistroTicketForm(data)
    if not form.is_valid():
        return JsonResponse({'ok': False, 'errores': form.errors}, status=400)

    cd = form.cleaned_data
    dni = cd['dni']
    codigo = cd['codigo_alumno']

    # Recalcular tarifa estrictamente en el servidor (nunca confiar en el frontend)
    es_matriculado, monto_real, padron_obj = calcular_tarifa(dni=dni, codigo_alumno=codigo)

    # Si coincidió por DNI en padrón y el usuario no tipeó código, completarlo desde el padrón
    if padron_obj and not codigo:
        codigo = padron_obj.codigo_alumno

    try:
        with transaction.atomic():
            existente = Ticket.objects.filter(
                dni=dni,
                estado_pago__in=[Ticket.EstadoPago.PENDIENTE_PAGO, Ticket.EstadoPago.PAGADO],
            ).first()
            if existente:
                return JsonResponse(
                    {
                        'ok': False,
                        'codigo_error': 'DNI_DUPLICADO',
                        'mensaje': (
                            'Ya existe una entrada activa registrada con este DNI. '
                            'Usa la pestaña "Consultar mi Pase" con tu DNI y Código/Celular.'
                        ),
                    },
                    status=409,
                )

            ticket = Ticket.objects.create(
                apellidos_nombres=cd['apellidos_nombres'],
                codigo_alumno=codigo,
                dni=dni,
                celular='',
                tipo_asistente=Ticket.TipoAsistente.MATRICULADO if es_matriculado else Ticket.TipoAsistente.EXTERNO,
                es_matriculado=es_matriculado,
                padron_ref=padron_obj,
                monto=monto_real,
                metodo_pago=cd['metodo_pago'],
                estado_pago=Ticket.EstadoPago.PENDIENTE_PAGO,
                estado_asistencia=Ticket.EstadoAsistencia.FUERA,
            )
    except IntegrityError:
        return JsonResponse(
            {
                'ok': False,
                'codigo_error': 'DNI_DUPLICADO',
                'mensaje': 'Ya existe una entrada activa para este DNI.',
            },
            status=409,
        )

    return JsonResponse({'ok': True, 'ticket': _serializar_ticket_publico(request, ticket)}, status=201)


@require_GET
def api_estado_ticket(request, token_uuid):
    """
    Polling automático desde el Paso 2. Al ser confirmado por el admin,
    desbloquea el Paso 3/4 y entrega el QR firmado en base64.
    """
    ticket = get_object_or_404(Ticket, token_uuid=token_uuid)
    return JsonResponse({'ok': True, 'ticket': _serializar_ticket_publico(request, ticket)})


@require_POST
def api_consultar_ticket(request):
    """
    Permite al asistente consultar su pase y descargar su QR ingresando
    ÚNICAMENTE su DNI (8 dígitos) o su Código de Alumno (10 dígitos).
    """
    if _rate_limit_excedido(f'rl_consultar:{_client_ip(request)}', limite=30, ventana_seg=300):
        return JsonResponse(
            {'ok': False, 'mensaje': 'Demasiadas consultas seguidas. Espera unos minutos.'},
            status=429,
        )
    data = _parse_json_body(request)
    if 'identificador' not in data and 'dni' in data:
        data['identificador'] = data['dni']

    form = ConsultaTicketForm(data)
    if not form.is_valid():
        return JsonResponse(
            {'ok': False, 'mensaje': 'Ingresa tu DNI (8 dígitos) o tu Código de Alumno (10 dígitos).', 'errores': form.errors},
            status=400,
        )

    ident = form.cleaned_data['identificador']
    ident_num = normalizar_dni(ident)

    def _buscar():
        filtro = Q(dni__iexact=ident) | Q(codigo_alumno__iexact=ident)
        if ident_num:
            filtro |= Q(dni=ident_num) | Q(codigo_alumno=ident_num)
        return (
            Ticket.objects.filter(
                estado_pago__in=[Ticket.EstadoPago.PENDIENTE_PAGO, Ticket.EstadoPago.PAGADO],
            )
            .filter(filtro)
            .first()
        )

    ticket = _buscar()

    # Si aún no está en BD y hay Google Sheet configurado, sincronizar en solo lectura (máx 1 vez cada 20s)
    if not ticket and getattr(settings, 'GOOGLE_SHEET_CSV_URL', ''):
        if not cache.get('gsheet_autosync_lock'):
            cache.set('gsheet_autosync_lock', True, timeout=20)
            try:
                sincronizar_google_sheet_solo_lectura(operador=None)
                ticket = _buscar()
            except Exception:
                pass

    if not ticket:
        return JsonResponse(
            {
                'ok': False,
                'mensaje': 'No encontramos una entrada registrada con ese DNI o Código de Alumno. Verifica que esté bien escrito.',
            },
            status=404,
        )

    return JsonResponse({'ok': True, 'ticket': _serializar_ticket_publico(request, ticket)})


@require_GET
def pase_digital_view(request, token_uuid):
    """Página compartible (enlace enviado por WhatsApp) con el Pase Digital QR."""
    ticket = get_object_or_404(Ticket, token_uuid=token_uuid)
    if ticket.estado_pago != Ticket.EstadoPago.PAGADO or not ticket.qr_payload:
        return HttpResponse('Este pase aún no ha sido confirmado o fue anulado.', status=403)
    return render(
        request,
        'pase_digital.html',
        {
            'ticket': ticket,
            'qr_base64': generar_qr_base64(ticket.qr_payload),
        },
    )


@require_GET
def descargar_qr_png(request, token_uuid):
    """Descarga directa del Pase Digital completo en PNG (QR + Nombres, DNI y Código)."""
    ticket = get_object_or_404(Ticket, token_uuid=token_uuid)
    if ticket.estado_pago != Ticket.EstadoPago.PAGADO or not ticket.qr_payload:
        return HttpResponse('El pase aún no ha sido confirmado o fue anulado.', status=403)

    png_bytes = generar_pase_png_bytes(ticket)
    response = HttpResponse(png_bytes, content_type='image/png')
    response['Content-Disposition'] = f'attachment; filename="pase-paisi-{ticket.dni}.png"'
    response['Cache-Control'] = 'no-store'
    return response


# ==============================================================================
# AUTENTICACIÓN STAFF / ADMIN (CON PROTECCIÓN ANTI-FUERZA BRUTA)
# ==============================================================================
def staff_login(request):
    if request.user.is_authenticated:
        return redirect('acceso:dashboard')

    ip = _client_ip(request)
    error_bloqueo = None

    if request.method == 'POST':
        username_raw = (request.POST.get('username') or '').strip().lower()
        cache_key = f'login_fail:{ip}:{username_raw}'
        intentos = cache.get(cache_key, 0)

        if intentos >= LOGIN_MAX_INTENTOS:
            error_bloqueo = (
                'Demasiados intentos fallidos. Por seguridad, espera 10 minutos antes de volver a intentar.'
            )
            form = StaffLoginForm(request, data=request.POST)
            return render(
                request,
                'login.html',
                {'form': form, 'error_bloqueo': error_bloqueo},
                status=429,
            )

        form = StaffLoginForm(request, data=request.POST)
        if form.is_valid():
            cache.delete(cache_key)
            auth_login(request, form.get_user())
            next_url = request.POST.get('next') or request.GET.get('next') or ''
            if next_url.startswith('/') and not next_url.startswith('//'):
                return redirect(next_url)
            return redirect('acceso:dashboard')
        else:
            cache.set(cache_key, intentos + 1, timeout=LOGIN_BLOQUEO_SEGUNDOS)
    else:
        form = StaffLoginForm(request)

    return render(request, 'login.html', {'form': form, 'error_bloqueo': error_bloqueo})


@require_POST
@login_required
def staff_logout(request):
    auth_logout(request)
    return redirect('acceso:staff_login')


# ==============================================================================
# PANEL DE CONTROL ADMINISTRATIVO Y VALIDACIÓN DE PAGOS (@login_required)
# ==============================================================================
@login_required
@require_GET
def dashboard(request):
    total_padron = PadronMatriculado.objects.count()
    return render(request, 'dashboard.html', {'total_padron': total_padron})


@login_required
@require_GET
def api_dashboard_datos(request):
    """
    Devuelve KPIs en vivo, cola de pagos pendientes y listado filtrado de asistentes.
    Consumido por el Dashboard cada 5 segundos vía Fetch.
    """
    q = (request.GET.get('q') or '').strip()
    filtro_pago = (request.GET.get('estado_pago') or '').strip()
    filtro_presencia = (request.GET.get('estado_asistencia') or '').strip()
    try:
        page_num = max(1, int(request.GET.get('page') or 1))
    except ValueError:
        page_num = 1
    page_size = 25

    pagados_qs = Ticket.objects.filter(estado_pago=Ticket.EstadoPago.PAGADO)
    pendientes_qs = Ticket.objects.filter(estado_pago=Ticket.EstadoPago.PENDIENTE_PAGO).order_by('creado_en')
    activos_qs = Ticket.objects.filter(estado_pago__in=[Ticket.EstadoPago.PAGADO, Ticket.EstadoPago.PENDIENTE_PAGO])

    # Suma exacta de lo realmente recaudado (pagos completos + abonos parciales de S/ 20, S/ 50, etc.)
    total_recaudado = activos_qs.aggregate(s=Sum('monto_pagado'))['s'] or Decimal('0.00')
    cant_60 = pagados_qs.filter(tipo_asistente=Ticket.TipoAsistente.MATRICULADO).count()
    cant_40 = pagados_qs.filter(tipo_asistente=Ticket.TipoAsistente.EXTERNO).count()
    cant_docentes = pagados_qs.filter(tipo_asistente=Ticket.TipoAsistente.DOCENTE).count()
    aforo_actual = pagados_qs.filter(estado_asistencia=Ticket.EstadoAsistencia.INGRESADO).count()
    total_salidas = LogAcceso.objects.filter(tipo_evento=LogAcceso.TipoEvento.SALIDA).count()
    total_pendientes = pendientes_qs.count()

    # Cola de pendientes en tiempo real (incluyendo abonos parciales en rojo)
    pendientes_list = [
        {
            'id': t.id,
            'dni': t.dni,
            'codigo_alumno': t.codigo_alumno or 'Externo',
            'apellidos_nombres': t.apellidos_nombres,
            'numero_sorteo': t.numero_sorteo,
            'sin_almuerzo': t.sin_almuerzo,
            'es_matriculado': t.es_matriculado,
            'tipo_asistente': t.tipo_asistente,
            'tipo_asistente_display': t.get_tipo_asistente_display(),
            'monto': f'{t.monto:.2f}',
            'monto_pagado': f'{t.monto_pagado:.2f}',
            'saldo_pendiente': f'{max(t.monto - t.monto_pagado, Decimal("0.00")):.2f}',
            'nota_pago': t.nota_pago,
            'metodo_pago': t.metodo_pago,
            'metodo_pago_display': t.get_metodo_pago_display(),
            'creado_en': timezone.localtime(t.creado_en).strftime('%H:%M:%S'),
        }
        for t in pendientes_qs[:100]
    ]

    # Tabla general con búsqueda, filtros y paginación real
    qs = Ticket.objects.select_related('aprobado_por').order_by('-creado_en')
    if q:
        qs = qs.filter(
            Q(dni__icontains=q)
            | Q(apellidos_nombres__icontains=q)
            | Q(codigo_alumno__icontains=q)
            | Q(numero_sorteo__icontains=q.lstrip('#'))
        )
    if filtro_pago in dict(Ticket.EstadoPago.choices):
        qs = qs.filter(estado_pago=filtro_pago)
    if filtro_presencia in dict(Ticket.EstadoAsistencia.choices):
        qs = qs.filter(estado_asistencia=filtro_presencia)

    paginator = Paginator(qs, page_size)
    page_obj = paginator.get_page(page_num)
    start_index = page_obj.start_index() if paginator.count > 0 else 0

    asistentes_list = [
        {
            'numero': start_index + idx,
            'id': t.id,
            'token_uuid': str(t.token_uuid),
            'dni': t.dni,
            'codigo_alumno': t.codigo_alumno or '-',
            'apellidos_nombres': t.apellidos_nombres,
            'numero_sorteo': t.numero_sorteo,
            'sin_almuerzo': t.sin_almuerzo,
            'es_matriculado': t.es_matriculado,
            'tipo_asistente': t.tipo_asistente,
            'tipo_asistente_display': t.get_tipo_asistente_display(),
            'monto': f'{t.monto:.2f}',
            'monto_pagado': f'{t.monto_pagado:.2f}',
            'saldo_pendiente': f'{max(t.monto - t.monto_pagado, Decimal("0.00")):.2f}',
            'nota_pago': t.nota_pago,
            'metodo_pago': t.metodo_pago,
            'metodo_pago_display': t.get_metodo_pago_display(),
            'estado_pago': t.estado_pago,
            'estado_pago_display': t.get_estado_pago_display(),
            'estado_asistencia': t.estado_asistencia,
            'estado_asistencia_display': t.get_estado_asistencia_display(),
            'aprobado_por': t.aprobado_por.username if t.aprobado_por else '-',
            'pagado_en': timezone.localtime(t.pagado_en).strftime('%H:%M:%S') if t.pagado_en else '-',
            'total_ingresos': t.total_ingresos,
            'total_salidas': t.total_salidas,
        }
        for idx, t in enumerate(page_obj.object_list)
    ]

    return JsonResponse({
        'ok': True,
        'kpis': {
            'total_recaudado': f'{total_recaudado:.2f}',
            'cant_60': cant_60,
            'cant_40': cant_40,
            'cant_docentes': cant_docentes,
            'total_pagados': cant_60 + cant_40 + cant_docentes,
            'total_activos': activos_qs.count(),
            'aforo_actual': aforo_actual,
            'total_salidas': total_salidas,
            'total_pendientes': total_pendientes,
            'total_padron': PadronMatriculado.objects.count(),
        },
        'paginacion': {
            'page': page_obj.number,
            'total_pages': paginator.num_pages,
            'total_items': paginator.count,
            'start_index': start_index,
            'end_index': page_obj.end_index() if paginator.count > 0 else 0,
            'has_previous': page_obj.has_previous(),
            'has_next': page_obj.has_next(),
        },
        'pendientes': pendientes_list,
        'asistentes': asistentes_list,
    })


@login_required
@require_POST
def api_confirmar_pago(request, ticket_id):
    """
    Confirma el pago en una transacción atómica con select_for_update(),
    genera el token QR firmado con HMAC-SHA256 y cambia el estado a PAGADO.
    """
    body = _parse_json_body(request)
    metodo_nuevo = body.get('metodo_pago')

    with transaction.atomic():
        ticket = get_object_or_404(Ticket.objects.select_for_update(), pk=ticket_id)

        if ticket.estado_pago == Ticket.EstadoPago.PAGADO:
            return JsonResponse({'ok': False, 'mensaje': 'Este ticket ya fue confirmado anteriormente.'}, status=409)
        if ticket.estado_pago == Ticket.EstadoPago.ANULADO:
            return JsonResponse({'ok': False, 'mensaje': 'No se puede confirmar un ticket anulado.'}, status=400)

        if metodo_nuevo in dict(Ticket.MetodoPago.choices):
            ticket.metodo_pago = metodo_nuevo

        ticket.qr_payload = generar_token_qr_firmado(ticket.token_uuid)
        ticket.estado_pago = Ticket.EstadoPago.PAGADO
        ticket.monto_pagado = ticket.monto
        ticket.nota_pago = ''
        ticket.pagado_en = timezone.now()
        ticket.aprobado_por = request.user
        ticket.save(update_fields=['metodo_pago', 'qr_payload', 'estado_pago', 'monto_pagado', 'nota_pago', 'pagado_en', 'aprobado_por'])
        asignar_numero_sorteo_si_corresponde(ticket)

    return JsonResponse({
        'ok': True,
        'mensaje': f'Pago confirmado para {ticket.apellidos_nombres} (S/ {ticket.monto:.2f}). QR generado.',
        'ticket': _serializar_ticket_publico(request, ticket),
    })


@login_required
@require_POST
def api_anular_ticket(request, ticket_id):
    """Anula un ticket de forma atómica e invalida su token QR inmediatamente."""
    with transaction.atomic():
        ticket = get_object_or_404(Ticket.objects.select_for_update(), pk=ticket_id)
        if ticket.estado_pago == Ticket.EstadoPago.ANULADO:
            return JsonResponse({'ok': False, 'mensaje': 'El ticket ya estaba anulado.'}, status=409)

        ticket.estado_pago = Ticket.EstadoPago.ANULADO
        ticket.estado_asistencia = Ticket.EstadoAsistencia.FUERA
        ticket.qr_payload = None
        ticket.anulado_en = timezone.now()
        ticket.anulado_por = request.user
        ticket.save(update_fields=['estado_pago', 'estado_asistencia', 'qr_payload', 'anulado_en', 'anulado_por'])

    return JsonResponse({'ok': True, 'mensaje': f'Ticket de {ticket.apellidos_nombres} anulado correctamente.'})


@login_required
@require_GET
def api_ver_qr_admin(request, ticket_id):
    """Permite al administrador visualizar o reenviar por WhatsApp el QR de un ticket pagado."""
    ticket = get_object_or_404(Ticket, pk=ticket_id)
    if ticket.estado_pago != Ticket.EstadoPago.PAGADO or not ticket.qr_payload:
        return JsonResponse({'ok': False, 'mensaje': 'Este ticket no tiene un QR activo.'}, status=400)
    return JsonResponse({'ok': True, 'ticket': _serializar_ticket_publico(request, ticket)})


@login_required
@require_POST
def api_reenviar_whatsapp_admin(request, ticket_id):
    """Dispara manualmente el envío automático de la imagen QR vía WAHA / Evolution API."""
    ticket = get_object_or_404(Ticket, pk=ticket_id)
    if ticket.estado_pago != Ticket.EstadoPago.PAGADO or not ticket.qr_payload:
        return JsonResponse({'ok': False, 'mensaje': 'Este ticket no tiene un QR activo.'}, status=400)
    if not ticket.celular:
        return JsonResponse({'ok': False, 'mensaje': 'Este asistente no tiene celular registrado (preventa sin número).'}, status=400)

    pase_abs = request.build_absolute_uri(reverse('acceso:pase_digital', kwargs={'token_uuid': ticket.token_uuid}))
    qr_png_abs = request.build_absolute_uri(reverse('acceso:descargar_qr_png', kwargs={'token_uuid': ticket.token_uuid}))
    res = enviar_qr_whatsapp_automatico(ticket, url_pase=pase_abs, url_qr_png=qr_png_abs)
    if res.get('enviado'):
        return JsonResponse({'ok': True, 'mensaje': f'QR enviado automáticamente por WhatsApp ({res["provider"]}) a {ticket.celular}.', 'resultado': res})
    return JsonResponse(
        {'ok': False, 'mensaje': f'No se pudo enviar automáticamente ({res.get("motivo", "motor inactivo")}). Usa el botón Enviar WhatsApp (1 clic).', 'resultado': res},
        status=502 if not res.get('skipped') else 400,
    )


# ==============================================================================
# ESCÁNER QR EN PUERTA — MÁQUINA DE ESTADOS ANTI-PASSBACK (@login_required)
# ==============================================================================
@login_required
@require_GET
def escaner_view(request):
    recientes = LogAcceso.objects.select_related('ticket', 'operador')[:15]
    aforo_actual = Ticket.objects.filter(
        estado_pago=Ticket.EstadoPago.PAGADO,
        estado_asistencia=Ticket.EstadoAsistencia.INGRESADO,
    ).count()
    return render(request, 'escaner.html', {'recientes': recientes, 'aforo_actual': aforo_actual})


@login_required
@require_POST
def api_procesar_escaneo(request):
    """
    Procesa el escaneo QR con bloqueo transaccional (select_for_update) para evitar
    condiciones de carrera (race conditions) ante escaneos simultáneos en puerta.
    """
    data = _parse_json_body(request)
    qr_raw = (data.get('qr_data') or '').strip()
    modo = (data.get('modo') or 'ENTRADA').strip().upper()

    if modo not in ('ENTRADA', 'SALIDA'):
        return JsonResponse({'ok': False, 'estado_ui': 'ERROR', 'titulo': 'MODO INVÁLIDO', 'detalle': 'Selecciona Entrada o Salida.'}, status=400)

    # 1. Validar firma criptográfica HMAC-SHA256 antes de tocar la BD
    token_uuid = verificar_token_qr_firmado(qr_raw)
    if token_uuid is None:
        return JsonResponse({
            'ok': False,
            'estado_ui': 'DENEGADO',
            'titulo': 'QR INVÁLIDO O FALSIFICADO',
            'detalle': 'El código escaneado no pertenece al evento o fue alterado.',
            'asistente': None,
        }, status=400)

    with transaction.atomic():
        ticket = Ticket.objects.select_for_update().filter(token_uuid=token_uuid).first()

        if ticket is None or ticket.qr_payload != qr_raw:
            return JsonResponse({
                'ok': False,
                'estado_ui': 'DENEGADO',
                'titulo': 'QR INVÁLIDO O ANULADO',
                'detalle': 'No existe un pase activo vinculado a este código QR.',
                'asistente': None,
            }, status=404)

        info_asistente = {
            'apellidos_nombres': ticket.apellidos_nombres,
            'dni': ticket.dni,
            'codigo_alumno': ticket.codigo_alumno or ticket.get_tipo_asistente_display(),
            'tarifa': f'S/ {ticket.monto:.2f}',
            'es_matriculado': ticket.es_matriculado,
            'sin_almuerzo': ticket.sin_almuerzo,
            'estado_asistencia': ticket.estado_asistencia,
        }

        # Verificar estado de pago
        if ticket.estado_pago != Ticket.EstadoPago.PAGADO:
            LogAcceso.objects.create(
                ticket=ticket,
                tipo_evento=LogAcceso.TipoEvento.DENEGADO_NO_PAGADO,
                operador=request.user,
                observacion=f'Intento de {modo} con estado {ticket.estado_pago}',
            )
            return JsonResponse({
                'ok': False,
                'estado_ui': 'DENEGADO',
                'titulo': 'QR INVÁLIDO O PAGO PENDIENTE',
                'detalle': f'Estado actual del ticket: {ticket.get_estado_pago_display()}.',
                'asistente': info_asistente,
            }, status=403)

        ahora = timezone.now()

        # ---------------- MODO ENTRADA ----------------
        if modo == 'ENTRADA':
            if ticket.estado_asistencia == Ticket.EstadoAsistencia.FUERA:
                es_reingreso = ticket.total_ingresos > 0
                ticket.estado_asistencia = Ticket.EstadoAsistencia.INGRESADO
                ticket.total_ingresos += 1
                ticket.ultimo_acceso_en = ahora
                ticket.save(update_fields=['estado_asistencia', 'total_ingresos', 'ultimo_acceso_en'])

                tipo_log = LogAcceso.TipoEvento.REINGRESO if es_reingreso else LogAcceso.TipoEvento.ENTRADA
                LogAcceso.objects.create(
                    ticket=ticket,
                    tipo_evento=tipo_log,
                    operador=request.user,
                    observacion='Reingreso autorizado en puerta' if es_reingreso else 'Ingreso inicial en puerta',
                )
                info_asistente['estado_asistencia'] = ticket.estado_asistencia
                aforo = Ticket.objects.filter(
                    estado_pago=Ticket.EstadoPago.PAGADO,
                    estado_asistencia=Ticket.EstadoAsistencia.INGRESADO,
                ).count()
                return JsonResponse({
                    'ok': True,
                    'estado_ui': 'PERMITIDO',
                    'titulo': 'ACCESO PERMITIDO — REINGRESO REGISTRADO' if es_reingreso else 'ACCESO PERMITIDO — INGRESO REGISTRADO',
                    'detalle': f'Ingreso #{ticket.total_ingresos} registrado a las {timezone.localtime(ahora):%H:%M:%S}.',
                    'asistente': info_asistente,
                    'aforo_actual': aforo,
                })

            # Ya está INGRESADO -> Bloqueo Anti-Passback
            LogAcceso.objects.create(
                ticket=ticket,
                tipo_evento=LogAcceso.TipoEvento.DENEGADO_YA_DENTRO,
                operador=request.user,
                observacion='Alerta Anti-Passback: intento de doble ingreso sin salida previa',
            )
            return JsonResponse({
                'ok': False,
                'estado_ui': 'DENEGADO',
                'titulo': 'DENEGADO: ESTE QR YA SE ENCUENTRA DENTRO DE LA FIESTA',
                'detalle': 'Anti-Passback activo. El asistente ya ingresó y no ha registrado salida.',
                'asistente': info_asistente,
            }, status=409)

        # ---------------- MODO SALIDA ----------------
        if ticket.estado_asistencia == Ticket.EstadoAsistencia.INGRESADO:
            ticket.estado_asistencia = Ticket.EstadoAsistencia.FUERA
            ticket.total_salidas += 1
            ticket.ultimo_acceso_en = ahora
            ticket.save(update_fields=['estado_asistencia', 'total_salidas', 'ultimo_acceso_en'])

            LogAcceso.objects.create(
                ticket=ticket,
                tipo_evento=LogAcceso.TipoEvento.SALIDA,
                operador=request.user,
                observacion='Salida temporal registrada — QR reactivado para reingreso',
            )
            info_asistente['estado_asistencia'] = ticket.estado_asistencia
            aforo = Ticket.objects.filter(
                estado_pago=Ticket.EstadoPago.PAGADO,
                estado_asistencia=Ticket.EstadoAsistencia.INGRESADO,
            ).count()
            return JsonResponse({
                'ok': True,
                'estado_ui': 'SALIDA',
                'titulo': 'SALIDA REGISTRADA — QR REACTIVADO PARA REINGRESO',
                'detalle': f'Salida #{ticket.total_salidas} registrada a las {timezone.localtime(ahora):%H:%M:%S}. Podrá volver a entrar.',
                'asistente': info_asistente,
                'aforo_actual': aforo,
            })

        # Ya estaba FUERA
        LogAcceso.objects.create(
            ticket=ticket,
            tipo_evento=LogAcceso.TipoEvento.DENEGADO_YA_FUERA,
            operador=request.user,
            observacion='Intento de salida cuando el asistente ya figuraba FUERA',
        )
        return JsonResponse({
            'ok': False,
            'estado_ui': 'ADVERTENCIA',
            'titulo': 'ESTE ALUMNO YA FIGURA FUERA DEL LOCAL',
            'detalle': 'No tiene un ingreso activo en este momento.',
            'asistente': info_asistente,
        }, status=409)


# ==============================================================================
# IMPORTACIÓN DE PADRÓN Y EXPORTACIÓN EXCEL (@login_required)
# ==============================================================================
@login_required
@require_POST
def importar_padron_view(request):
    form = ImportarPadronForm(request.POST, request.FILES)
    if not form.is_valid():
        return JsonResponse({'ok': False, 'errores': form.errors}, status=400)

    archivo = form.cleaned_data['archivo']
    try:
        res = importar_padron_desde_bytes(archivo.read(), archivo.name)
    except ValueError as exc:
        return JsonResponse({'ok': False, 'mensaje': str(exc)}, status=400)
    except Exception:
        return JsonResponse({'ok': False, 'mensaje': 'Error inesperado procesando el archivo. Verifica el formato.'}, status=500)

    return JsonResponse({
        'ok': True,
        'mensaje': (
            f"Padrón actualizado: {res['creados']} nuevos, "
            f"{res['actualizados']} actualizados, {res['errores']} omitidos."
        ),
        'resumen': res,
        'total_padron': PadronMatriculado.objects.count(),
    })


@login_required
@require_POST
def importar_pagados_view(request):
    """Importa un Excel/CSV de personas que YA pagaron en preventa y genera sus QR firmados."""
    form = ImportarPadronForm(request.POST, request.FILES)
    if not form.is_valid():
        return JsonResponse({'ok': False, 'errores': form.errors}, status=400)

    archivo = form.cleaned_data['archivo']
    try:
        res = importar_pagados_desde_bytes(archivo.read(), archivo.name, operador=request.user)
    except ValueError as exc:
        return JsonResponse({'ok': False, 'mensaje': str(exc)}, status=400)
    except Exception:
        return JsonResponse({'ok': False, 'mensaje': 'Error inesperado procesando el Excel de pagados.'}, status=500)

    return JsonResponse({
        'ok': True,
        'mensaje': (
            f"Pagados cargados con QR: {res['creados']} nuevos, "
            f"{res['actualizados']} actualizados, {res['omitidos']} omitidos."
        ),
        'resumen': res,
    })


@login_required
@require_POST
def api_sincronizar_sheet(request):
    """Sincroniza en modo estrictamente SOLO LECTURA el Google Sheet configurado."""
    try:
        res = sincronizar_google_sheet_solo_lectura(operador=request.user)
    except ValueError as exc:
        return JsonResponse({'ok': False, 'mensaje': str(exc)}, status=400)
    except Exception:
        return JsonResponse({'ok': False, 'mensaje': 'No se pudo conectar al Google Sheet. Intenta nuevamente.'}, status=502)

    return JsonResponse({
        'ok': True,
        'mensaje': (
            f"Google Sheet sincronizado (solo lectura): {res['creados']} nuevos, "
            f"{res['actualizados']} actualizados, {res['pendientes_parciales']} pendientes, {res['omitidos']} omitidos."
        ),
        'resumen': res,
    })


@login_required
@require_GET
def exportar_reporte_view(request):
    excel_bytes = exportar_reporte_excel()
    ahora = timezone.localtime(timezone.now())
    filename = f'reporte-fiesta-{ahora:%Y%m%d-%H%M}.xlsx'
    response = HttpResponse(
        excel_bytes,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['Cache-Control'] = 'no-store'
    return response


# ==============================================================================
# RULETA DE SORTEO OFICIAL (SOLO MATRICULADOS CON N° DE TICKET)
# ==============================================================================
@login_required
@require_GET
def sorteo_view(request):
    """Vista dedicada para el Gran Sorteo en pantalla completa / proyector."""
    return render(request, 'sorteo.html')


@login_required
@require_GET
def api_sorteo_tickets(request):
    """Retorna todos los tickets de sorteo (matriculados pagados) para la ruleta."""
    solo_presentes = (request.GET.get('solo_presentes') or '').strip().lower() in ('1', 'true', 'si')
    qs = (
        Ticket.objects.filter(estado_pago=Ticket.EstadoPago.PAGADO)
        .exclude(numero_sorteo__isnull=True)
        .exclude(numero_sorteo='')
        .order_by('numero_sorteo')
    )
    if solo_presentes:
        qs = qs.filter(estado_asistencia=Ticket.EstadoAsistencia.INGRESADO)

    tickets = [
        {
            'id': t.id,
            'numero_sorteo': t.numero_sorteo,
            'apellidos_nombres': t.apellidos_nombres,
            'dni': t.dni,
            'codigo_alumno': t.codigo_alumno or '-',
            'presente': t.estado_asistencia == Ticket.EstadoAsistencia.INGRESADO,
        }
        for t in qs
    ]
    return JsonResponse({'ok': True, 'total': len(tickets), 'tickets': tickets})
