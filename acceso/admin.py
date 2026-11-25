from django.contrib import admin
from .models import LogAcceso, PadronMatriculado, Ticket


@admin.register(PadronMatriculado)
class PadronMatriculadoAdmin(admin.ModelAdmin):
    list_display = ('codigo_alumno', 'dni', 'apellidos_nombres', 'carrera', 'creado_en')
    search_fields = ('codigo_alumno', 'dni', 'apellidos_nombres', 'carrera')
    ordering = ('apellidos_nombres',)


@admin.register(Ticket)
class TicketAdmin(admin.ModelAdmin):
    list_display = (
        'dni', 'apellidos_nombres', 'codigo_alumno', 'es_matriculado',
        'monto', 'metodo_pago', 'estado_pago', 'estado_asistencia', 'pagado_en', 'aprobado_por',
    )
    list_filter = ('estado_pago', 'estado_asistencia', 'es_matriculado', 'metodo_pago')
    search_fields = ('dni', 'apellidos_nombres', 'codigo_alumno', 'celular')
    readonly_fields = ('token_uuid', 'qr_payload', 'creado_en', 'pagado_en', 'ultimo_acceso_en')


@admin.register(LogAcceso)
class LogAccesoAdmin(admin.ModelAdmin):
    list_display = ('fecha_hora', 'tipo_evento', 'ticket', 'operador', 'observacion')
    list_filter = ('tipo_evento',)
    search_fields = ('ticket__dni', 'ticket__apellidos_nombres', 'operador__username')
    readonly_fields = ('ticket', 'tipo_evento', 'operador', 'fecha_hora', 'observacion')
