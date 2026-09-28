"""Datos que TODAS las plantillas necesitan, resueltos en un solo lugar.

`niveles` da los permisos de acceso ({{ niveles.consultar }}, {{ niveles.crear }},
etc.) y `usuario` los datos de identidad que el layout pinta en la barra y el
menú. Ambos salen de la misma consulta por petición que hace _contexto_sesion.

Antes, 17 de las 23 vistas repetían el mismo bloque de seis claves a mano; una
pantalla nueva que lo olvidara mostraba la barra vacía. Los nombres de las
claves se conservan tal cual para no tocar ninguna plantilla.
"""


def niveles_usuario(request):
    from backend.views import _niveles_sesion
    sesion = request.session
    return {
        'niveles':      _niveles_sesion(request),
        'username':     sesion.get('usuario_username', ''),
        'nombre':       sesion.get('usuario_nombre', ''),
        'apellido':     sesion.get('usuario_paterno', ''),
        'rol':          sesion.get('usuario_rol', 'Usuario'),
        'rol_id':       sesion.get('usuario_rol_id', ''),
        'usuario_area': sesion.get('usuario_area', ''),
    }
