from django.urls import path
from . import views

app_name = 'acceso'

urlpatterns = [
    # Público (Estudiante / Asistente)
    path('', views.registro_pasos, name='registro_pasos'),
    path('api/verificar-padron/', views.api_verificar_padron, name='api_verificar_padron'),
    path('api/registro/', views.api_crear_registro, name='api_crear_registro'),
    path('api/consultar/', views.api_consultar_ticket, name='api_consultar_ticket'),
    path('api/ticket/<uuid:token_uuid>/estado/', views.api_estado_ticket, name='api_estado_ticket'),
    path('pase/<uuid:token_uuid>/', views.pase_digital_view, name='pase_digital'),
    path('ticket/<uuid:token_uuid>/qr.png', views.descargar_qr_png, name='descargar_qr_png'),

    # Autenticación Staff / Admin
    path('login/', views.staff_login, name='staff_login'),
    path('logout/', views.staff_logout, name='staff_logout'),

    # Panel Administrativo y Escáner QR (@login_required)
    path('panel/', views.dashboard, name='dashboard'),
    path('panel/api/datos/', views.api_dashboard_datos, name='api_dashboard_datos'),
    path('panel/api/confirmar-pago/<int:ticket_id>/', views.api_confirmar_pago, name='api_confirmar_pago'),
    path('panel/api/anular/<int:ticket_id>/', views.api_anular_ticket, name='api_anular_ticket'),
    path('panel/api/ticket/<int:ticket_id>/qr/', views.api_ver_qr_admin, name='api_ver_qr_admin'),

    path('panel/escaner/', views.escaner_view, name='escaner'),
    path('panel/api/escaner/procesar/', views.api_procesar_escaneo, name='api_procesar_escaneo'),

    path('panel/sorteo/', views.sorteo_view, name='sorteo'),
    path('panel/api/sorteo/tickets/', views.api_sorteo_tickets, name='api_sorteo_tickets'),

    path('panel/importar-padron/', views.importar_padron_view, name='importar_padron'),
    path('panel/importar-pagados/', views.importar_pagados_view, name='importar_pagados'),
    path('panel/api/sincronizar-sheet/', views.api_sincronizar_sheet, name='api_sincronizar_sheet'),
    path('panel/exportar-excel/', views.exportar_reporte_view, name='exportar_excel'),
]
