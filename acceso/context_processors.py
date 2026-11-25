from django.conf import settings


def evento_context(request):
    return {
        'EVENTO_NOMBRE': settings.EVENTO_NOMBRE,
        'EVENTO_SUBTITULO': settings.EVENTO_SUBTITULO,
        'YAPE_PLIN_NUMERO': settings.YAPE_PLIN_NUMERO,
        'YAPE_PLIN_TITULAR': settings.YAPE_PLIN_TITULAR,
        'TARIFA_MATRICULADO': settings.TARIFA_MATRICULADO,
        'TARIFA_EXTERNO': settings.TARIFA_EXTERNO,
    }
