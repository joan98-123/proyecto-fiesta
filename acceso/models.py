import uuid
from decimal import Decimal

from django.conf import settings
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Q

dni_validator = RegexValidator(
    regex=r'^\d{8}$',
    message='El DNI debe contener exactamente 8 dígitos numéricos.',
)

celular_validator = RegexValidator(
    regex=r'^\d{9}$',
    message='El celular debe contener exactamente 9 dígitos numéricos.',
)


class PadronMatriculado(models.Model):
    """
    Padrón oficial de alumnos matriculados.
    Determina automáticamente la tarifa de S/ 60.00 (si está) vs S/ 40.00 (externo).
    """
    codigo_alumno = models.CharField(
        max_length=30,
        unique=True,
        db_index=True,
        verbose_name='Código de Alumno',
    )
    dni = models.CharField(
        max_length=8,
        unique=True,
        db_index=True,
        validators=[dni_validator],
        verbose_name='DNI',
    )
    apellidos_nombres = models.CharField(
        max_length=200,
        verbose_name='Apellidos y Nombres',
    )
    carrera = models.CharField(
        max_length=150,
        blank=True,
        default='',
        verbose_name='Escuela / Carrera',
    )
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Alumno Matriculado'
        verbose_name_plural = 'Padrón de Matriculados'
        ordering = ['apellidos_nombres']

    def __str__(self):
        return f'{self.codigo_alumno} - {self.apellidos_nombres} ({self.dni})'


class Ticket(models.Model):
    """
    Registro de entrada en puerta con máquina de estados Anti-Passback
    (FUERA <-> INGRESADO) y token QR firmado criptográficamente.
    """
    class MetodoPago(models.TextChoices):
        YAPE = 'YAPE', 'Yape'
        PLIN = 'PLIN', 'Plin'
        EFECTIVO = 'EFECTIVO', 'Efectivo en Caja'

    class EstadoPago(models.TextChoices):
        PENDIENTE_PAGO = 'PENDIENTE_PAGO', 'Pendiente de Pago'
        PAGADO = 'PAGADO', 'Pagado'
        ANULADO = 'ANULADO', 'Anulado'

    class EstadoAsistencia(models.TextChoices):
        FUERA = 'FUERA', 'Fuera del Local'
        INGRESADO = 'INGRESADO', 'Dentro de la Fiesta'

    class OrigenRegistro(models.TextChoices):
        PUERTA = 'PUERTA', 'Venta en Puerta'
        PREVENTA_EXCEL = 'PREVENTA_EXCEL', 'Preventa (Importado Excel)'

    class TipoAsistente(models.TextChoices):
        MATRICULADO = 'MATRICULADO', 'Matriculado'
        EXTERNO = 'EXTERNO', 'Invitado Externo'
        DOCENTE = 'DOCENTE', 'Docente'

    token_uuid = models.UUIDField(
        default=uuid.uuid4,
        unique=True,
        editable=False,
        db_index=True,
        verbose_name='UUID Público',
    )
    qr_payload = models.CharField(
        max_length=255,
        unique=True,
        null=True,
        blank=True,
        verbose_name='Token QR Firmado (HMAC)',
    )

    apellidos_nombres = models.CharField(max_length=200, verbose_name='Apellidos y Nombres')
    codigo_alumno = models.CharField(
        max_length=30,
        blank=True,
        default='',
        db_index=True,
        verbose_name='Código de Alumno',
    )
    dni = models.CharField(
        max_length=20,
        db_index=True,
        verbose_name='DNI / Identificador',
    )
    celular = models.CharField(
        max_length=9,
        blank=True,
        default='',
        verbose_name='Celular',
    )
    origen = models.CharField(
        max_length=20,
        choices=OrigenRegistro.choices,
        default=OrigenRegistro.PUERTA,
        db_index=True,
        verbose_name='Origen del Registro',
    )
    tipo_asistente = models.CharField(
        max_length=15,
        choices=TipoAsistente.choices,
        default=TipoAsistente.EXTERNO,
        db_index=True,
        verbose_name='Tipo de Asistente',
    )

    es_matriculado = models.BooleanField(default=False, verbose_name='Es Matriculado')
    padron_ref = models.ForeignKey(
        PadronMatriculado,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='tickets',
        verbose_name='Referencia Padrón',
    )
    monto = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=Decimal('40.00'),
        verbose_name='Monto Tarifa (S/)',
    )
    monto_pagado = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=Decimal('0.00'),
        verbose_name='Monto Abonado (S/)',
    )
    nota_pago = models.CharField(
        max_length=120,
        blank=True,
        default='',
        verbose_name='Nota de Pago',
    )
    metodo_pago = models.CharField(
        max_length=15,
        choices=MetodoPago.choices,
        default=MetodoPago.YAPE,
        verbose_name='Método de Pago',
    )

    estado_pago = models.CharField(
        max_length=20,
        choices=EstadoPago.choices,
        default=EstadoPago.PENDIENTE_PAGO,
        db_index=True,
        verbose_name='Estado de Pago',
    )
    estado_asistencia = models.CharField(
        max_length=15,
        choices=EstadoAsistencia.choices,
        default=EstadoAsistencia.FUERA,
        db_index=True,
        verbose_name='Estado de Presencia',
    )

    creado_en = models.DateTimeField(auto_now_add=True, db_index=True)
    pagado_en = models.DateTimeField(null=True, blank=True)
    aprobado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='tickets_aprobados',
        verbose_name='Aprobado por',
    )
    anulado_en = models.DateTimeField(null=True, blank=True)
    anulado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='tickets_anulados',
        verbose_name='Anulado por',
    )

    ultimo_acceso_en = models.DateTimeField(null=True, blank=True)
    total_ingresos = models.PositiveIntegerField(default=0)
    total_salidas = models.PositiveIntegerField(default=0)
    numero_sorteo = models.CharField(
        max_length=3,
        unique=True,
        null=True,
        blank=True,
        db_index=True,
        verbose_name='N° Ticket Sorteo',
    )
    sin_almuerzo = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name='Sin Almuerzo (Última Hora)',
    )

    class Meta:
        verbose_name = 'Entrada / Ticket'
        verbose_name_plural = 'Entradas / Tickets'
        ordering = ['-creado_en']
        constraints = [
            models.UniqueConstraint(
                fields=['dni'],
                condition=Q(estado_pago__in=['PENDIENTE_PAGO', 'PAGADO']),
                name='unique_active_ticket_per_dni',
            ),
        ]

    def __str__(self):
        return f'{self.apellidos_nombres} (DNI {self.dni}) - S/ {self.monto} [{self.estado_pago}]'


class LogAcceso(models.Model):
    """
    Auditoría cronológica inmutable de cada intento de entrada, salida,
    reingreso y bloqueo Anti-Passback en puerta.
    """
    class TipoEvento(models.TextChoices):
        ENTRADA = 'ENTRADA', 'Ingreso Inicial'
        REINGRESO = 'REINGRESO', 'Reingreso Autorizado'
        SALIDA = 'SALIDA', 'Salida Temporal'
        DENEGADO_YA_DENTRO = 'DENEGADO_YA_DENTRO', 'Denegado (Ya Dentro)'
        DENEGADO_YA_FUERA = 'DENEGADO_YA_FUERA', 'Denegado (Ya Fuera)'
        DENEGADO_NO_PAGADO = 'DENEGADO_NO_PAGADO', 'Denegado (No Pagado/Anulado)'

    ticket = models.ForeignKey(
        Ticket,
        on_delete=models.CASCADE,
        related_name='logs_acceso',
        verbose_name='Ticket',
    )
    tipo_evento = models.CharField(
        max_length=25,
        choices=TipoEvento.choices,
        db_index=True,
        verbose_name='Tipo de Evento',
    )
    operador = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='logs_escaneados',
        verbose_name='Staff / Operador',
    )
    fecha_hora = models.DateTimeField(auto_now_add=True, db_index=True)
    observacion = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        verbose_name = 'Log de Acceso'
        verbose_name_plural = 'Auditoría de Entradas y Salidas'
        ordering = ['-fecha_hora']

    def __str__(self):
        return f'[{self.tipo_evento}] {self.ticket.dni} @ {self.fecha_hora:%H:%M:%S}'
