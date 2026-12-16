import logging


class SinSaludNoDisponible(logging.Filter):
    """Mientras el despliegue vacía una instancia, Caddy consulta /salud/ cada
    2 s y recibe 503 a propósito. Ese 503 no es una falla: anotarlo llenaría
    la bitácora de errores falsos y escondería los reales."""

    def filter(self, record):
        request = getattr(record, 'request', None)
        return not (getattr(record, 'status_code', None) == 503
                    and getattr(request, 'path', '') == '/salud/')
