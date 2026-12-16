import hashlib
import io
import ipaddress
import logging
import os
import subprocess
import threading
from collections import OrderedDict
from functools import wraps
from datetime import datetime, date as date_type, timedelta
import json as json_lib
import re
import secrets
from django.shortcuts import render, redirect
from django.contrib import messages
from django.http import JsonResponse, HttpResponse, Http404
from django.template.loader import render_to_string
from django.urls import reverse
from django.db import connection, transaction, IntegrityError, DatabaseError

CLAVES_NIVEL = ('consultar', 'crear', 'modificar', 'eliminar', 'exportar', 'importar')
NIVEL_MINIMO = {'consultar': 1, 'crear': 0, 'modificar': 0,
                'eliminar': 0, 'exportar': 0, 'importar': 0}
ESTATUS_VALIDOS = ('ACT', 'INA')
TIPOS_EQUIPO = ('Laptop', 'PC', 'Servidor', 'Impresora')
TIPOS_ASIGNABLES = ('Laptop', 'PC')
PREFIJOS_EQUIPO = ('CECSA', 'MONITOREO', 'SERVIDOR')
NOMBRE_EQUIPO_VALIDO = re.compile(rf"(?:{'|'.join(PREFIJOS_EQUIPO)})-[0-9]{{1,3}}")
SERVICIOS_TICKET = ('es_mantenimiento', 'es_respaldo', 'es_cambio_pieza')
CATEGORIAS_FALLA = (
    {'clave': 'EQUIPO', 'nombre': 'Mi equipo de cómputo', 'equipo': 'propio',
     'servicios': SERVICIOS_TICKET,
     'ayuda': 'No enciende, lentitud, pantalla, teclado o batería de tu laptop o PC.'},
    {'clave': 'IMPRESORA', 'nombre': 'Impresora / Escáner', 'equipo': 'impresora',
     'servicios': ('es_mantenimiento', 'es_cambio_pieza'),
     'ayuda': 'No imprime, atasco de papel, tóner o no escanea.'},
    {'clave': 'RED', 'nombre': 'Red / Internet / Wi-Fi', 'equipo': None, 'servicios': (),
     'ayuda': 'Sin internet, el Wi-Fi no conecta o falla el cable de red.'},
    {'clave': 'CORREO', 'nombre': 'Correo electrónico', 'equipo': None, 'servicios': (),
     'ayuda': 'No llegan correos, Outlook no abre o el buzón está lleno.'},
    {'clave': 'CUENTAS', 'nombre': 'Cuentas y contraseñas', 'equipo': None, 'servicios': (),
     'ayuda': 'Olvidé mi contraseña, cuenta bloqueada o acceso a carpetas.'},
    {'clave': 'SISTEMAS', 'nombre': 'Sistemas y programas', 'equipo': None, 'servicios': (),
     'ayuda': 'Office, licencias, instalar un programa o error en un sistema.'},
    {'clave': 'ARCHIVOS', 'nombre': 'Carpetas compartidas / Archivos', 'equipo': None, 'servicios': (),
     'ayuda': 'No veo la unidad de red o necesito recuperar un archivo.'},
    {'clave': 'TELEFONIA', 'nombre': 'Telefonía / Extensiones', 'equipo': None, 'servicios': (),
     'ayuda': 'Teléfono sin tono o cambio de extensión.'},
    {'clave': 'CELULAR', 'nombre': 'Celular corporativo', 'equipo': None, 'servicios': (),
     'ayuda': 'Configurar correo o aplicaciones, o falla del celular.'},
    {'clave': 'PROYECTOR', 'nombre': 'Proyector / Sala de juntas', 'equipo': None, 'servicios': (),
     'ayuda': 'No proyecta, cable HDMI o videollamada en sala.'},
    {'clave': 'CAMARAS', 'nombre': 'Cámaras de seguridad', 'equipo': None, 'servicios': (),
     'ayuda': 'Cámara sin imagen o falla del grabador.'},
    {'clave': 'PERIFERICOS', 'nombre': 'Periféricos', 'equipo': None, 'servicios': (),
     'ayuda': 'Mouse, teclado, monitor, diadema o cargador.'},
    {'clave': 'SOLICITUD', 'nombre': 'Solicitud de equipo o accesorio', 'equipo': None, 'servicios': (),
     'ayuda': 'Necesitas una laptop, monitor, mouse u otro accesorio nuevo.'},
    {'clave': 'OTRO', 'nombre': 'Otro', 'equipo': None, 'servicios': (),
     'ayuda': 'Describe con detalle lo que necesitas.'},
)
CATEGORIA_FALLA = {c['clave']: c for c in CATEGORIAS_FALLA}
CAMPOS_OBLIGATORIOS_TICKET = ('titulo', 'area', 'dirigido_personal', 'categoria', 'descripcion')
MAX_INTENTOS = 5
BLOQUEO_MINUTOS = 15
AVISO_CONFIDENCIALIDAD = {
    'version': 1,
    'titulo': 'Aviso General de Confidencialidad y Uso de Credenciales',
    'parrafos': (
        'Las credenciales de acceso entregadas para el uso del Sistema de Tickets y Servicios de TI '
        'son de carácter personal e intransferible. Cada usuario es responsable de la custodia, '
        'resguardo y uso adecuado de las mismas, quedando prohibida su divulgación, préstamo o '
        'compartición con terceros.',
        'El acceso a los sistemas institucionales deberá utilizarse exclusivamente para actividades '
        'relacionadas con las funciones autorizadas por la organización y conforme a las políticas '
        'internas vigentes.',
        'Cualquier incidente relacionado con la pérdida, divulgación, uso indebido o posible compromiso '
        'de las credenciales asignadas deberá ser reportado de manera inmediata al Área de Tecnologías '
        'de la Información para su atención y seguimiento correspondiente.',
        'La firma de recepción en el presente documento confirma la entrega de las credenciales de '
        'acceso, la validación de acceso al sistema y la aceptación de las responsabilidades '
        'anteriormente descritas.',
    ),
    'responsable': 'Área de Tecnologías de la Información',
}


def _contexto_sesion(request):
    """Vigencia de la sesión y niveles de acceso en una sola consulta.

    El token se compara contra la BD en cada petición: así cerrar sesión o
    desactivar al usuario invalida al instante todas las copias de la cookie,
    que por sí sola no se puede revocar. Los niveles siguen releyéndose para
    que un cambio en Configuración aplique sin cerrar sesión. Va junto para
    no gastar dos consultas por petición donde antes había una.
    """
    memoria = getattr(request, '_ctx_sesion', None)
    if memoria is not None:
        return memoria
    ctx = {'valida': False, 'aviso_aceptado': False, 'niveles': dict(NIVEL_MINIMO)}
    usuario_id = request.session.get('usuario_id')
    if usuario_id:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT u.session_token, u.estatus,
                       n.consultar, n.crear, n.modificar,
                       n.eliminar, n.exportar, n.importar,
                       EXISTS (SELECT 1 FROM aceptacion_aviso a
                               WHERE a.fk_usuario = u.id_usuario AND a.version_aviso = %s)
                FROM usuarios u
                LEFT JOIN cat_roles r    ON r.id_rol = u.fk_rol AND r.estatus = 'ACT'
                LEFT JOIN cat_permisos p ON p.id_permiso = r.fk_permisos AND p.estatus = 'ACT'
                LEFT JOIN cat_nivel n    ON n.id_nivel = p.id_nivel AND n.estatus = 'ACT'
                WHERE u.id_usuario = %s
            """, [AVISO_CONFIDENCIALIDAD['version'], usuario_id])
            row = cursor.fetchone()
        guardado = request.session.get('session_token')
        if row and row[0] and guardado and secrets.compare_digest(row[0], guardado):
            ctx['valida'] = row[1] != 'INA'
            ctx['aviso_aceptado'] = bool(row[8])
            if ctx['valida'] and row[2] is not None:
                ctx['niveles'] = {c: int(v or 0) for c, v in zip(CLAVES_NIVEL, row[2:8])}
    request._ctx_sesion = ctx
    return ctx


def _pide_json(request):
    return (request.headers.get('X-Requested-With') == 'XMLHttpRequest'
            or 'application/json' in request.headers.get('Accept', ''))


def _rechazo_de_sesion(request, exigir_aviso):
    """Respuesta para la petición que no puede continuar, o None si puede."""
    if not request.session.get('usuario_id'):
        return redirect('login')
    ctx = _contexto_sesion(request)
    if not ctx['valida']:
        request.session.flush()
        if _pide_json(request):
            return JsonResponse({'error': 'Tu sesión terminó.'}, status=401)
        messages.error(request, 'Tu sesión terminó. Vuelve a iniciar sesión.')
        return redirect('login')
    if exigir_aviso and not ctx['aviso_aceptado']:
        if _pide_json(request):
            return JsonResponse({'error': 'Debes aceptar el aviso de confidencialidad.'}, status=403)
        return redirect('aviso_confidencialidad')
    return None


def login_requerido(view_func):
    """Sesión vigente y aviso de confidencialidad aceptado."""
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        return _rechazo_de_sesion(request, True) or view_func(request, *args, **kwargs)
    return wrapper


def sesion_requerida(view_func):
    """Sesión vigente sin exigir el aviso: solo para las vistas del propio aviso."""
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        return _rechazo_de_sesion(request, False) or view_func(request, *args, **kwargs)
    return wrapper

def rol_requerido(*roles_permitidos):
    def decorator(view_func):
        @wraps(view_func)
        def wrapper(request, *args, **kwargs):
            if request.session.get('usuario_rol_id') not in roles_permitidos:
                messages.error(request, 'No tienes permiso para acceder a esta sección.')
                return redirect('tickets_lista')
            return view_func(request, *args, **kwargs)
        return wrapper
    return decorator

def _ticket_es_propio(request, id_ticket):
    with connection.cursor() as cursor:
        cursor.execute("SELECT fk_usuario FROM ticket_usuario WHERE id_ticket = %s", [id_ticket])
        row = cursor.fetchone()
    return row is not None and row[0] == request.session.get('usuario_id')

def _niveles_sesion(request):
    """Niveles de acceso del usuario. Los resuelve _contexto_sesion junto con
    la vigencia de la sesión, en una sola consulta por petición; si la cadena
    rol-permiso-nivel está rota o inactiva, por seguridad queda en solo
    consultar."""
    return _contexto_sesion(request)['niveles']

def nivel_requerido(nivel):
    """Candado del servidor: la acción solo corre si el nivel lo permite."""
    def decorator(view_func):
        @wraps(view_func)
        def wrapper(request, *args, **kwargs):
            if _niveles_sesion(request).get(nivel):
                return view_func(request, *args, **kwargs)
            if 'text/html' in request.headers.get('Accept', ''):
                messages.error(request, 'Sin nivel de acceso.')
                return redirect(request.META.get('HTTP_REFERER') or 'dashboard')
            return JsonResponse({'error': 'Sin nivel de acceso.'}, status=403)
        return wrapper
    return decorator

ULTIMA_ATENCION = """
    LEFT JOIN LATERAL (
        SELECT s2.estatus_firmas, s2.numero_atencion, s2.fk_usuario_ti,
               s2.es_mantenimiento, s2.es_respaldo, s2.es_cambio_pieza
        FROM seguimiento_ticket s2
        WHERE s2.fk_ticket = t.id_ticket
        ORDER BY s2.numero_atencion DESC
        LIMIT 1
    ) s ON TRUE
"""


def _ip(request):
    reenviada = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if reenviada:
        return reenviada.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR', '')


def _bitacora(cursor, request, accion, tabla, registro, detalle=None):
    cursor.execute("""
        INSERT INTO bitacora (fk_usuario, accion, tabla_afectada, registro_afectado,
                              detalle, ip, fecha)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
    """, [request.session.get('usuario_id'), accion[:30], tabla[:50], str(registro)[:50],
          (detalle or '')[:300], _ip(request)[:45], datetime.now()])


def _atencion_actual(cursor, id_ticket):
    cursor.execute("""
        SELECT id_atencion, numero_atencion, estatus_firmas, fk_usuario_ti
        FROM seguimiento_ticket
        WHERE fk_ticket = %s
        ORDER BY numero_atencion DESC
        LIMIT 1
    """, [id_ticket])
    return cursor.fetchone()


def _firma_pendiente(cursor, usuario_id):
    """Lo que el usuario debe firmar antes de poder crear otro ticket:
    (mensaje, vista donde se firma) o None si no debe nada."""
    cursor.execute("""
        SELECT t.id_ticket
        FROM seguimiento_ticket s
        JOIN ticket_usuario t ON t.id_ticket = s.fk_ticket
        WHERE t.fk_usuario = %s AND t.estatus != 'CAN' AND s.estatus_firmas = 'PTI'
        ORDER BY s.fecha_creacion_atencion
        LIMIT 1
    """, [usuario_id])
    ticket = cursor.fetchone()
    if ticket:
        return (f'Tienes el ticket #{ticket[0]} pendiente de tu firma. '
                'Fírmalo en Seguimiento para poder crear uno nuevo.', 'tickets_seguimiento')
    ids_equipo = [e[0] for e in _equipos_de_usuario(cursor, usuario_id)]
    if not ids_equipo:
        return None
    cursor.execute("""
        SELECT id_respaldo, fk_nombre_equipo
        FROM atencion_respaldo
        WHERE fk_ticket IS NULL AND estatus_firmas = 'PTI' AND fk_equipo = ANY(%s)
        ORDER BY fecha_creacion
        LIMIT 1
    """, [ids_equipo])
    respaldo = cursor.fetchone()
    if respaldo:
        return (f'Tienes el respaldo #{respaldo[0]} de tu equipo {respaldo[1] or ""} pendiente de tu firma. '
                'Fírmalo en Mi equipo para poder crear un ticket nuevo.', 'historial_mi_equipo')
    return None


def _tecnicos_ti(cursor):
    cursor.execute("""
        SELECT id_usuario, nombre, apellido_paterno, apellido_materno
        FROM usuarios
        WHERE fk_rol = 'ti1' AND estatus = 'ACT'
        ORDER BY nombre, apellido_paterno
    """)
    return [{'id_usuario': r[0], 'nombre_completo': ' '.join(p for p in r[1:4] if p)}
            for r in cursor.fetchall()]


def propietario_requerido(comprobar):
    """Deja la autorización por registro en la firma de la vista, no en que
    alguien se acuerde de llamar al helper dentro. Así se coló #005: la vista
    validaba el tipo pero nunca al dueño. Responde 404 y no 403 para no
    confirmar que el registro existe."""
    def decorator(view_func):
        @wraps(view_func)
        def wrapper(request, *args, **kwargs):
            if not comprobar(request, **kwargs):
                if 'text/html' in request.headers.get('Accept', ''):
                    messages.error(request, 'No tienes acceso a ese registro.')
                    return redirect('dashboard')
                return JsonResponse({'error': 'No encontrado'}, status=404)
            return view_func(request, *args, **kwargs)
        return wrapper
    return decorator


def _es_ticket_propio(request, id_ticket, **_):
    return _ticket_es_propio(request, id_ticket)


def _ve_atencion(request, id_ticket, **_):
    return _puede_ver_atencion(request, id_ticket)


def _ve_servicio(request, tipo, id_registro, **_):
    if tipo not in _TABLA_SERVICIO:
        return False
    tabla, campo_id, _campo = _TABLA_SERVICIO[tipo]
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT fk_equipo FROM {tabla} WHERE {campo_id} = %s", [id_registro])
        fila = cursor.fetchone()
    return bool(fila) and _puede_ver_servicio_independiente(request, fila[0])


def _crear_notificacion(cursor, fk_usuario, fk_ticket, tipo, mensaje):
    cursor.execute("""
        INSERT INTO notificaciones (fk_usuario, fk_ticket, tipo, mensaje, leida, fecha_creacion)
        VALUES (%s, %s, %s, %s, FALSE, %s)
    """, [fk_usuario, fk_ticket, tipo, mensaje, datetime.now()])

def _firma_obj(cursor, usuario_id, trazos_json):
    """Arma el objeto de firma enriquecido: trazos + identidad/rol/permiso/nivel
    de quien firmó en ese momento — igual para T.I y para el usuario."""
    cursor.execute("""
        SELECT u.nombre, u.apellido_paterno, u.apellido_materno,
               r.descripcion, p.descripcion, n.descripcion
        FROM usuarios u
        LEFT JOIN cat_roles r ON r.id_rol = u.fk_rol
        LEFT JOIN cat_permisos p ON p.id_permiso = r.fk_permisos
        LEFT JOIN cat_nivel n ON n.id_nivel = p.id_nivel
        WHERE u.id_usuario = %s
    """, [usuario_id])
    firmante = cursor.fetchone()
    return {
        'fecha':      datetime.now().isoformat(),
        'usuario_id': usuario_id,
        'nombre':     ' '.join(p for p in firmante[0:3] if p) if firmante else '',
        'rol':        firmante[3] if firmante else None,
        'permiso':    firmante[4] if firmante else None,
        'nivel':      firmante[5] if firmante else None,
        'firma':      json_lib.loads(trazos_json),
    }

def _registrar_actividad(cursor, actividad, descripcion, fecha_actividad, observaciones,
                          fk_usuario_ti, origen_tipo, origen_id):
    """Bitácora automática (F-CECSA-TI-05): una fila por cada servicio que se
    completa, sin captura manual aparte — alimenta el Reporte de Actividades."""
    cursor.execute("""
        INSERT INTO reporte_actividades
          (actividad, descripcion, fecha_actividad, observaciones, fk_usuario_ti,
           origen_tipo, origen_id, fecha_creacion)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    """, [actividad[:200], (descripcion or '')[:500], fecha_actividad, (observaciones or '')[:300],
          fk_usuario_ti, origen_tipo, origen_id, datetime.now()])

def _piezas_del_cambio(cursor, id_cambio):
    """Piezas de un refaccionamiento, ya separadas en dañadas y nuevas.
    Mismo bloque que antes estaba repetido en atencion_datos,
    historial_mi_equipo_datos y refaccionamiento_datos."""
    cursor.execute("""
        SELECT tipo, cantidad, descripcion, marca, modelo, numero_serie
        FROM atencion_cambio_pieza_detalle WHERE fk_cambio = %s
    """, [id_cambio])
    danadas, nuevas = [], []
    for tipo, cantidad, desc, marca, modelo, serie in cursor.fetchall():
        item = {'cantidad': cantidad, 'descripcion': desc,
                'marca': marca, 'modelo': modelo, 'numero_serie': serie}
        (danadas if tipo == 'DANADA' else nuevas).append(item)
    return danadas, nuevas


def _guardar_cambio_pieza(cursor, fk_ticket, fk_usuario_ti, fk_equipo, fk_nombre_equipo, fecha_cambio,
                           origen, piezas_danadas, piezas_nuevas, firma_ti_obj=None, estatus_inicial=None):
    """Crea la cabecera + el detalle de piezas de un Cambio de Pieza (F-CECSA-TI-08).
    Puede nacer de un ticket, de forma independiente, o automático desde un
    hallazgo de Mantenimiento (en ese caso queda 'ABIERTO' sin piezas nuevas)."""
    estatus = estatus_inicial or ('PTI' if firma_ti_obj else 'PEN')
    cursor.execute("""
        INSERT INTO atencion_cambio_pieza
          (fk_ticket, fk_usuario_ti, fk_equipo, fk_nombre_equipo, fecha_cambio,
           origen, estatus, firma_ti, fecha_creacion)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id_cambio
    """, [fk_ticket, fk_usuario_ti, fk_equipo, fk_nombre_equipo, fecha_cambio, origen, estatus,
          json_lib.dumps(firma_ti_obj) if firma_ti_obj else None, datetime.now()])
    id_cambio = cursor.fetchone()[0]
    for tipo, lista in (('DANADA', piezas_danadas or []), ('NUEVA', piezas_nuevas or [])):
        for pieza in lista:
            cursor.execute("""
                INSERT INTO atencion_cambio_pieza_detalle
                  (fk_cambio, tipo, cantidad, descripcion, marca, modelo, numero_serie)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, [id_cambio, tipo, pieza.get('cantidad') or 1, (pieza.get('descripcion') or '')[:200],
                  (pieza.get('marca') or '')[:100], (pieza.get('modelo') or '')[:100],
                  (pieza.get('numero_serie') or '')[:100]])
    return id_cambio

log = logging.getLogger('backend')

_FIRMAS_IMAGEN = ((b'\xff\xd8\xff', 'image/jpeg'), (b'\x89PNG\r\n\x1a\n', 'image/png'))
MAX_FOTO = 5 * 1024 * 1024


def _leer_foto(archivo):
    """Devuelve (bytes, error). Comprueba peso y firma binaria real: la
    extensión y el content-type los pone el navegador y se falsean solos.
    Antes entraba cualquier archivo del tamaño que fuera, directo a memoria."""
    if not archivo:
        return None, None
    if archivo.size > MAX_FOTO:
        return None, f'"{archivo.name}" pesa más de 5 MB.'
    datos = archivo.read()
    if not any(datos.startswith(f) for f, _ in _FIRMAS_IMAGEN):
        return None, f'"{archivo.name}" no es una imagen JPG o PNG válida.'
    return datos, None


def _tipo_imagen(datos):
    for firma, mime in _FIRMAS_IMAGEN:
        if datos and datos.startswith(firma):
            return mime
    return 'application/octet-stream'


def _texto(request, campo, maximo):
    """Recorta al tamaño real de la columna. El maxlength del formulario solo
    vive en el navegador y se quita desde la consola: sin este corte, un texto
    largo revienta el INSERT con un error 500."""
    return (request.POST.get(campo, '') or '').strip()[:maximo]


def _opcion(valor, permitidos, por_omision=None):
    """Solo deja pasar valores de una lista cerrada. Los desplegables la
    limitan en pantalla, pero un POST directo manda lo que sea: sin esto un
    estatus inventado cabe en la columna y deja al registro fuera de los
    filtros, pero todavía funcional."""
    valor = (valor or '').strip()
    return valor if valor in permitidos else por_omision


def _palabras(texto):
    return {p for p in re.split(r'[^0-9A-ZÁÉÍÓÚÜÑ]+', (texto or '').upper()) if p}


def _coincide_nombre(asignado, partes):
    """Respaldo para los equipos que todavía no tienen fk_usuario_asignado.
    Compara palabras completas, no fragmentos: con `in` sobre la cadena,
    "ANA" coincidía dentro de "MARIANA" y autorizaba a la persona equivocada."""
    if not partes:
        return False
    return partes <= _palabras(asignado)


def _equipos_de_usuario(cursor, usuario_id):
    """Equipos de este usuario. Manda la relación real; el nombre solo se usa
    para los equipos que aún no la tienen, y ahí se exige que ninguna otra
    persona encaje igual."""
    cursor.execute("""
        SELECT id_equipo, nombre_equipo FROM cat_equipos
        WHERE fk_usuario_asignado = %s
    """, [usuario_id])
    equipos = list(cursor.fetchall())

    cursor.execute("""
        SELECT nombre, apellido_paterno, apellido_materno FROM usuarios
        WHERE id_usuario = %s
    """, [usuario_id])
    fila = cursor.fetchone()
    partes = _palabras(' '.join(p for p in fila if p)) if fila else set()
    if not partes:
        return equipos

    cursor.execute("""
        SELECT id_equipo, nombre_equipo, usuario_asignado FROM cat_equipos
        WHERE fk_usuario_asignado IS NULL AND usuario_asignado IS NOT NULL
    """)
    pendientes = cursor.fetchall()
    if not pendientes:
        return equipos

    cursor.execute("""
        SELECT id_usuario, nombre, apellido_paterno, apellido_materno FROM usuarios
        WHERE estatus != 'INA'
    """)
    personas = [(uid, _palabras(' '.join(p for p in resto if p)))
                for uid, *resto in cursor.fetchall()]
    for id_eq, nombre_eq, asignado in pendientes:
        candidatos = [uid for uid, pal in personas if pal and pal <= _palabras(asignado)]
        if candidatos == [usuario_id]:
            equipos.append((id_eq, nombre_eq))
    return equipos


def _puede_ver_servicio_independiente(request, fk_equipo):
    """T.I siempre puede; el usuario solo si ese equipo está asignado a él."""
    if request.session.get('usuario_rol_id') == 'ti1':
        return True
    with connection.cursor() as cursor:
        return _equipo_usuario_asignado_id(cursor, fk_equipo) == request.session.get('usuario_id')


def _equipo_usuario_asignado_id(cursor, fk_equipo):
    """Resguardante de un equipo. Usa la relación real cuando existe; si el
    equipo todavía no la tiene, cae al nombre exigiendo palabras completas y
    una única coincidencia: ante dos candidatos no autoriza a ninguno."""
    if not fk_equipo:
        return None
    cursor.execute("""
        SELECT fk_usuario_asignado, usuario_asignado FROM cat_equipos
        WHERE id_equipo = %s
    """, [fk_equipo])
    row = cursor.fetchone()
    if not row:
        return None
    if row[0]:
        return row[0]
    if not row[1]:
        return None
    asignado = _palabras(row[1])
    cursor.execute("""
        SELECT id_usuario, nombre, apellido_paterno, apellido_materno FROM usuarios
        WHERE estatus != 'INA'
    """)
    candidatos = []
    for uid, *resto in cursor.fetchall():
        partes = _palabras(' '.join(p for p in resto if p))
        if partes and partes <= asignado:
            candidatos.append(uid)
    return candidatos[0] if len(candidatos) == 1 else None

def _intentos_recientes(cursor, username, ip):
    cursor.execute("""
        SELECT COUNT(*) FROM intentos_login
        WHERE exito = FALSE AND fecha > %s AND (username = %s OR ip = %s)
    """, [datetime.now() - timedelta(minutes=BLOQUEO_MINUTOS), username, ip])
    return cursor.fetchone()[0]


def _registrar_intento(cursor, username, ip, exito):
    cursor.execute("""
        INSERT INTO intentos_login (username, ip, exito, fecha) VALUES (%s, %s, %s, %s)
    """, [username, ip, exito, datetime.now()])


def login_view(request):
    if request.session.get('usuario_id') and _contexto_sesion(request)['valida']:
        return redirect('dashboard')
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()[:100]
        password = request.POST.get('password', '')
        ip = _ip(request)[:45]
        with connection.cursor() as cursor:
            if _intentos_recientes(cursor, username, ip) >= MAX_INTENTOS:
                _bitacora(cursor, request, 'BLOQUEO', 'usuarios', username,
                          'Demasiados intentos fallidos')
                messages.error(
                    request,
                    f'Demasiados intentos fallidos. Espera {BLOQUEO_MINUTOS} minutos '
                    'o solicita apoyo al área de Sistemas.')
                return render(request, 'login.html')
            cursor.execute("""
                SELECT u.id_usuario, u.nombre, u.apellido_paterno, u.apellido_materno,
                       u.fk_rol, u.estatus, r.descripcion, u.area, p.nombre_puesto
                FROM usuarios u
                LEFT JOIN cat_roles r ON u.fk_rol = r.id_rol
                LEFT JOIN cat_puestos p ON u.fk_puesto = p.id_puesto
                WHERE u.username = %s AND u.password = %s
            """, [username, password])
            row = cursor.fetchone()
            if not row:
                _registrar_intento(cursor, username, ip, False)
                messages.error(request, 'Usuario o contraseña incorrectos.')
                return render(request, 'login.html')
            if row[5] == 'INA':
                _registrar_intento(cursor, username, ip, False)
                messages.error(request, 'Usuario deshabilitado. Contacta al administrador.')
                return render(request, 'login.html')
            token = secrets.token_urlsafe(32)[:64]
            cursor.execute("UPDATE usuarios SET session_token = %s WHERE id_usuario = %s",
                           [token, row[0]])
            _registrar_intento(cursor, username, ip, True)

        request.session.cycle_key()
        request.session['usuario_id']       = row[0]
        request.session['usuario_nombre']   = row[1]
        request.session['usuario_paterno']  = row[2]
        request.session['usuario_materno']  = row[3]
        request.session['usuario_rol_id']   = row[4]
        request.session['usuario_rol']      = row[6] or 'Usuario'
        request.session['usuario_username'] = username
        request.session['usuario_area']     = row[7] or ''
        request.session['usuario_puesto']   = row[8] or ''
        request.session['session_token']    = token
        with connection.cursor() as cursor:
            _bitacora(cursor, request, 'LOGIN', 'usuarios', row[0], 'Inicio de sesión')
        return redirect('dashboard')
    return render(request, 'login.html')

@login_requerido
def dashboard_view(request):
    context = {
        'apellidoPaterno':  request.session.get('usuario_paterno', ''),
        'apellidoMaterno':  request.session.get('usuario_materno', ''),
    }
    return render(request, 'dashboard.html', context)

def logout_view(request):
    usuario_id = request.session.get('usuario_id')
    if usuario_id:
        with connection.cursor() as cursor:
            cursor.execute("UPDATE usuarios SET session_token = NULL WHERE id_usuario = %s",
                           [usuario_id])
            _bitacora(cursor, request, 'LOGOUT', 'usuarios', usuario_id, 'Cierre de sesión')
    request.session.flush()
    return redirect('login')

# --- Aviso de confidencialidad: se firma una vez por versión antes de usar el sistema ---

NBTSTAT = r'C:\Windows\System32\nbtstat.exe'
NBTSTAT_ESPERA = 3
MAX_FIRMA_JSON = 200_000
MAX_DATOS_EQUIPO = 4000
CAMPOS_DATOS_EQUIPO = ('sistema', 'version_sistema', 'arquitectura', 'bits', 'modelo', 'navegador',
                       'movil', 'nucleos', 'memoria_gb', 'pantalla', 'idioma', 'zona_horaria', 'tactil')


def _texto_aviso():
    aviso = AVISO_CONFIDENCIALIDAD
    return '\n\n'.join((aviso['titulo'], *aviso['parrafos'], aviso['responsable']))


def _equipo_en_red(ip):
    """(nombre, MAC) que la propia máquina anuncia por NetBIOS. Solo para
    direcciones de la red interna; None cuando no contesta (celulares,
    equipos con el servicio bloqueado o servidor que no es Windows)."""
    try:
        direccion = ipaddress.ip_address(ip)
    except ValueError:
        return None, None
    if os.name != 'nt' or not direccion.is_private or direccion.is_loopback:
        return None, None
    try:
        salida = subprocess.run([NBTSTAT, '-A', str(direccion)], capture_output=True,
                                timeout=NBTSTAT_ESPERA).stdout.decode('oem', 'replace')
    except (OSError, subprocess.SubprocessError):
        return None, None
    nombre = (re.search(r'^\s*(\S+)\s+<20>', salida, re.M)
              or re.search(r'^\s*(\S+)\s+<00>', salida, re.M))
    mac = re.search(r'\b([0-9A-F]{2}(?:-[0-9A-F]{2}){5})\b', salida)
    mac = mac.group(1) if mac and mac.group(1) != '00-00-00-00-00-00' else None
    return (nombre.group(1)[:64] if nombre else None), mac


def _datos_equipo(crudo):
    """Lo que el navegador reporta de la máquina, limitado a campos conocidos."""
    try:
        datos = json_lib.loads((crudo or '{}')[:MAX_DATOS_EQUIPO])
    except ValueError:
        return {}
    if not isinstance(datos, dict):
        return {}
    return {campo: str(datos[campo])[:120] for campo in CAMPOS_DATOS_EQUIPO
            if datos.get(campo) not in (None, '')}


def _firma_trazada(firma_json):
    if not firma_json or len(firma_json) > MAX_FIRMA_JSON:
        return False
    try:
        trazos = json_lib.loads(firma_json)
    except ValueError:
        return False
    return isinstance(trazos, list) and any(isinstance(t, list) and t for t in trazos)


def _aceptar_aviso(request):
    firma_json = request.POST.get('firma_json', '').strip()
    if request.POST.get('acepto') != '1' or not _firma_trazada(firma_json):
        messages.error(request, 'Para continuar marca la casilla de aceptación y traza tu firma.')
        return redirect('aviso_confidencialidad')
    usuario_id = request.session.get('usuario_id')
    ip = _ip(request)
    nombre_equipo, mac_equipo = _equipo_en_red(ip)
    texto = _texto_aviso()
    with transaction.atomic(), connection.cursor() as cursor:
        firma = json_lib.dumps(_firma_obj(cursor, usuario_id, firma_json))
        cursor.execute("""
            INSERT INTO aceptacion_aviso
              (fk_usuario, version_aviso, huella_texto, texto_aceptado, firma, ip,
               nombre_equipo, mac_equipo, navegador, datos_equipo, fecha)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (fk_usuario, version_aviso) DO NOTHING
        """, [usuario_id, AVISO_CONFIDENCIALIDAD['version'],
              hashlib.sha256(texto.encode('utf-8')).hexdigest(), texto, firma, ip[:45],
              nombre_equipo, mac_equipo, request.headers.get('User-Agent', '')[:500],
              json_lib.dumps(_datos_equipo(request.POST.get('datos_equipo'))), datetime.now()])
        if cursor.rowcount:
            _bitacora(cursor, request, 'ACEPTA_AVISO', 'aceptacion_aviso', usuario_id,
                      f'Versión {AVISO_CONFIDENCIALIDAD["version"]} desde {ip} {nombre_equipo or ""}')
    return redirect('dashboard')


@sesion_requerida
def aviso_confidencialidad(request):
    if _contexto_sesion(request)['aviso_aceptado']:
        return redirect('dashboard')
    if request.method == 'POST':
        return _aceptar_aviso(request)
    return render(request, 'aviso_confidencialidad.html', {
        'aviso': AVISO_CONFIDENCIALIDAD,
        'nombre_usuario': _nombre_completo(request.session.get('usuario_nombre'),
                                           request.session.get('usuario_paterno'),
                                           request.session.get('usuario_materno')),
    })


def _json_de_bd(valor):
    """Las columnas jsonb llegan como texto por el cursor de Django."""
    if isinstance(valor, str):
        valor = json_lib.loads(valor)
    return valor if isinstance(valor, dict) else {}


def _sistema_legible(datos):
    """Windows 11 se reporta como Windows con platformVersion 13 o mayor."""
    sistema, version = datos.get('sistema', ''), datos.get('version_sistema', '')
    if sistema == 'Windows' and version.split('.')[0].isdigit():
        return 'Windows 11' if int(version.split('.')[0]) >= 13 else 'Windows 10 o anterior'
    return ' '.join(p for p in (sistema, version) if p)


def _constancia_aviso(id_usuario):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT a.id_aceptacion, a.version_aviso, a.huella_texto, a.texto_aceptado, a.firma,
                   a.ip, a.nombre_equipo, a.mac_equipo, a.navegador, a.datos_equipo, a.fecha,
                   u.username, u.nombre, u.apellido_paterno, u.apellido_materno, u.area,
                   p.nombre_puesto
            FROM aceptacion_aviso a
            JOIN usuarios u ON u.id_usuario = a.fk_usuario
            LEFT JOIN cat_puestos p ON p.id_puesto = u.fk_puesto
            WHERE a.fk_usuario = %s
            ORDER BY a.version_aviso DESC
            LIMIT 1
        """, [id_usuario])
        return cursor.fetchone()


@login_requerido
@rol_requerido('ti1')
@nivel_requerido('consultar')
def usuario_constancia_aviso(request, id_usuario):
    fila = _constancia_aviso(id_usuario)
    if not fila:
        messages.error(request, 'Este usuario todavía no ha firmado el aviso de confidencialidad.')
        return redirect('usuarios_lista')
    (id_aceptacion, version, huella, texto, firma, ip, nombre_equipo, mac, navegador,
     datos, fecha, username, nombre, paterno, materno, area, puesto) = fila
    datos = _json_de_bd(datos)
    parrafos = texto.split('\n\n')
    return render(request, 'usuarios/constancia_aviso.html', {
        'id_usuario': id_usuario,
        'id_aceptacion': id_aceptacion,
        'titulo': parrafos[0],
        'parrafos': parrafos[1:-1],
        'responsable': parrafos[-1],
        'version': version,
        'huella': huella,
        'fecha': fecha,
        'usuario': {'nombre': _nombre_completo(nombre, paterno, materno), 'username': username,
                    'area': area, 'puesto': puesto},
        'equipo': {**datos, 'ip': ip, 'nombre': nombre_equipo, 'mac': mac,
                   'navegador_completo': navegador, 'sistema': _sistema_legible(datos)},
        'firma_json': json_lib.dumps(_json_de_bd(firma).get('firma', [])),
    })


@login_requerido
@rol_requerido('ti1')
@nivel_requerido('exportar')
def usuario_constancia_aviso_pdf(request, id_usuario):
    from django.conf import settings
    from django.template.loader import get_template
    fila = _constancia_aviso(id_usuario)
    if not fila:
        messages.error(request, 'Este usuario todavía no ha firmado el aviso de confidencialidad.')
        return redirect('usuarios_lista')
    mtime = os.path.getmtime(get_template('usuarios/constancia_aviso.html').origin.name)
    clave = ('aviso', str(id_usuario), fila[0], mtime)
    pdf_bytes = _pdf_leer(clave)
    if pdf_bytes is None:
        origen = request.build_absolute_uri('/')
        url = request.build_absolute_uri(reverse('usuario_constancia_aviso', args=[id_usuario]))
        try:
            pdf_bytes = _generar_pdf(url, settings.SESSION_COOKIE_NAME,
                                      request.COOKIES.get(settings.SESSION_COOKIE_NAME), origen)
        except Exception:
            log.exception('fallo al generar el PDF')
            messages.error(request, 'No se pudo generar el PDF, inténtalo de nuevo.')
            return redirect('usuario_constancia_aviso', id_usuario=id_usuario)
        _pdf_guardar(clave, pdf_bytes)
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="constancia-aviso-{fila[11]}.pdf"'
    response['Cache-Control'] = 'no-store'
    return response

DIAS_VENTANA = 90
TOPE_FILAS = 1000


def _ventana(request):
    """Rango de fechas que se consulta. Por omisión los últimos 90 días: sin
    esto las listas traían todas las filas y el navegador las filtraba, lo que
    deja de funcionar con años de historia. `desde=` y `hasta=` permiten mirar
    más atrás sin cambiar cómo se busca dentro de lo cargado."""
    hoy = date_type.today()
    try:
        hasta = datetime.strptime(request.GET['hasta'], '%Y-%m-%d').date()
    except (KeyError, ValueError):
        hasta = hoy
    try:
        desde = datetime.strptime(request.GET['desde'], '%Y-%m-%d').date()
    except (KeyError, ValueError):
        desde = hasta - timedelta(days=DIAS_VENTANA)
    if desde > hasta:
        desde, hasta = hasta, desde
    return desde, hasta


def _ctx_ventana(desde, hasta, total):
    return {
        'filtro_desde': desde.strftime('%Y-%m-%d'),
        'filtro_hasta': hasta.strftime('%Y-%m-%d'),
        'filtro_dias': DIAS_VENTANA,
        'filtro_total': total,
        'filtro_topado': total >= TOPE_FILAS,
    }


def _respuesta_filas(request, plantilla, contexto, stats=None):
    """Respuesta del sondeo de un listado: las filas armadas con el mismo
    parcial que usa la pagina, y los contadores cuando la pantalla los tiene.
    El cliente compara ese html con el que ya tiene y solo repinta si cambio."""
    carga = {'tbody_html': render_to_string(plantilla, contexto, request=request)}
    if stats is not None:
        carga['stats'] = stats
    return JsonResponse(carga)


def _tickets_y_stats(request):
    if not _niveles_sesion(request).get('consultar'):
        return [], {'total': 0, 'pendiente': 0, 'proceso': 0, 'finalizado': 0}
    usuario_id = request.session.get('usuario_id')
    desde, hasta = _ventana(request)
    filtro_where = """WHERE t.fk_usuario = %s
                        AND t.fecha_creacion >= %s AND t.fecha_creacion < %s"""
    filtro_params = [usuario_id, desde, hasta + timedelta(days=1)]
    with connection.cursor() as cursor:
        cursor.execute(f"""
            SELECT t.id_ticket, t.titulo, t.area, t.dirigido_personal,
                   t.estatus, t.fecha_creacion, t.fk_equipo, t.fk_nombre_equipo,
                   t.estatus_usuario, t.descripcion,
                   u.nombre, u.apellido_paterno, u.apellido_materno,
                   t.motivo_cancelacion, t.categoria
            FROM ticket_usuario t
            LEFT JOIN usuarios u ON u.id_usuario = t.fk_usuario
            {filtro_where}
            ORDER BY CASE t.estatus WHEN 'PEN' THEN 1 WHEN 'PRO' THEN 2 WHEN 'FIN' THEN 3 ELSE 4 END,
                     t.fecha_creacion DESC
            LIMIT %s
        """, filtro_params + [TOPE_FILAS])
        cols = ['id_ticket','titulo','area','dirigido_personal',
                'estatus','fecha_creacion','fk_equipo','fk_nombre_equipo','estatus_usuario','descripcion',
                'creador_nombre','creador_apellido','creador_materno','motivo_cancelacion','categoria']
        tickets = _con_nombre_categoria([dict(zip(cols, r)) for r in cursor.fetchall()])
        # Sin JOIN a usuarios: no se usa ninguna de sus columnas y, al ser
        # LEFT JOIN, tampoco filtraba filas. El resultado es idéntico.
        cursor.execute(f"""
            SELECT COUNT(*),
                   SUM(CASE WHEN t.estatus='PEN' THEN 1 ELSE 0 END),
                   SUM(CASE WHEN t.estatus='PRO' THEN 1 ELSE 0 END),
                   SUM(CASE WHEN t.estatus='FIN' THEN 1 ELSE 0 END)
            FROM ticket_usuario t
            {filtro_where}
        """, filtro_params)
        s = cursor.fetchone()
        stats = {'total': s[0] or 0, 'pendiente': s[1] or 0, 'proceso': s[2] or 0, 'finalizado': s[3] or 0}
    return tickets, stats

def _equipos_seleccionables(cursor, request):
    if request.session.get('usuario_rol_id') == 'ti1':
        cursor.execute("SELECT id_equipo, nombre_equipo FROM cat_equipos")
        filas = cursor.fetchall()
    else:
        filas = _equipos_de_usuario(cursor, request.session.get('usuario_id'))
    return [{'id_equipo': r[0], 'nombre_equipo': r[1]}
            for r in sorted(filas, key=lambda f: f[1] or '')]


def _equipo_para_ticket(cursor, request, fk_equipo):
    if not fk_equipo:
        return None, None
    cursor.execute("SELECT id_equipo, nombre_equipo FROM cat_equipos WHERE id_equipo = %s",
                   [fk_equipo])
    row = cursor.fetchone()
    if not row:
        return None, None
    if request.session.get('usuario_rol_id') == 'ti1':
        return row[0], row[1]
    if _equipo_usuario_asignado_id(cursor, fk_equipo) != request.session.get('usuario_id'):
        return None, None
    return row[0], row[1]


def _nombre_categoria(clave):
    categoria = CATEGORIA_FALLA.get(clave)
    return categoria['nombre'] if categoria else ''


def _con_nombre_categoria(tickets):
    for ticket in tickets:
        ticket['categoria_nombre'] = _nombre_categoria(ticket['categoria'])
    return tickets


def _servicios_permitidos(categoria, fk_equipo):
    """Servicios que puede generar la atención: todos necesitan un equipo
    registrado, y el tipo de falla acota cuáles aplican."""
    if not fk_equipo or categoria not in CATEGORIA_FALLA:
        return ()
    return CATEGORIA_FALLA[categoria]['servicios']


def _impresoras_activas(cursor):
    cursor.execute("""
        SELECT id_equipo, nombre_equipo FROM cat_equipos
        WHERE tipo_equipo = 'Impresora' AND estatus != 'INA'
        ORDER BY nombre_equipo
    """)
    return [{'id_equipo': r[0], 'nombre_equipo': r[1]} for r in cursor.fetchall()]


def _campos_ticket(request):
    return {
        'titulo':            _texto(request, 'titulo', 200),
        'area':              _texto(request, 'id_area', 100),
        'dirigido_personal': _texto(request, 'id_dirigido', 100),
        'categoria':         _opcion(request.POST.get('categoria'), CATEGORIA_FALLA),
        'fk_equipo':         _texto(request, 'fk_equipo', 6) or None,
        'descripcion':       _texto(request, 'descripcion', 1000),
        'observacion':       _texto(request, 'observaciones', 1000) or None,
    }


def _equipo_del_ticket(cursor, request, categoria, fk_equipo):
    """Devuelve (id, nombre, error) del equipo según el tipo de falla: el
    propio es obligatorio, la impresora lo es en cuanto haya alguna
    registrada, y las demás categorías no se ligan a ningún equipo."""
    tipo_equipo = CATEGORIA_FALLA[categoria]['equipo']
    if tipo_equipo == 'propio':
        if not fk_equipo:
            return None, None, 'Selecciona el equipo de cómputo que presenta la falla.'
        id_equipo, nombre = _equipo_para_ticket(cursor, request, fk_equipo)
        if not id_equipo:
            return None, None, 'El equipo seleccionado no está asignado a ti.'
        return id_equipo, nombre, None
    if tipo_equipo == 'impresora':
        impresoras = {i['id_equipo']: i['nombre_equipo'] for i in _impresoras_activas(cursor)}
        if not impresoras:
            return None, None, None
        if fk_equipo not in impresoras:
            return None, None, 'Selecciona la impresora que presenta la falla.'
        return fk_equipo, impresoras[fk_equipo], None
    return None, None, None


@transaction.non_atomic_requests
def salud(request):
    """Lo consulta Caddy cada pocos segundos para decidir a qué instancia
    manda las peticiones. Responde 503 mientras el despliegue la está
    vaciando (marca con el PID de este proceso) o si no hay base de datos."""
    from django.conf import settings
    if (settings.DIR_DESPLIEGUE / f'drenar-{os.getpid()}').exists():
        return HttpResponse('drenando', status=503, content_type='text/plain')
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
    except DatabaseError:
        return HttpResponse('sin base de datos', status=503, content_type='text/plain')
    return HttpResponse('ok', content_type='text/plain')


@login_requerido
def tickets_lista(request):
    tickets, stats = _tickets_y_stats(request)
    desde, hasta = _ventana(request)
    with connection.cursor() as cursor:
        equipos = _equipos_seleccionables(cursor, request)
        impresoras = _impresoras_activas(cursor)
        firma_pendiente = _firma_pendiente(cursor, request.session.get('usuario_id'))
    ctx = {
        'tickets':    tickets,
        'equipos':    equipos,
        'impresoras': impresoras,
        'firma_pendiente': firma_pendiente,
        'categorias': CATEGORIAS_FALLA,
        'stats':      stats,
        **_ctx_ventana(desde, hasta, len(tickets)),
    }
    return render(request, 'tickets/lista.html', ctx)

@login_requerido
@nivel_requerido('consultar')
def tickets_actualizacion(request):
    tickets, stats = _tickets_y_stats(request)
    return _respuesta_filas(request, 'tickets/_filas.html', {'tickets': tickets}, stats)

@login_requerido
@nivel_requerido('crear')
def ticket_guardar(request):
    if request.method != 'POST':
        return redirect('tickets_lista')
    datos = _campos_ticket(request)
    if not all(datos[campo] for campo in CAMPOS_OBLIGATORIOS_TICKET):
        messages.error(request, 'Faltan campos obligatorios.')
        return redirect('tickets_lista')
    fotos = []
    for i in range(1, 5):
        foto, error = _leer_foto(request.FILES.get(f'foto{i}'))
        if error:
            messages.error(request, error)
            return redirect('tickets_lista')
        fotos.append(foto)
    with connection.cursor() as cursor:
        pendiente = _firma_pendiente(cursor, request.session.get('usuario_id'))
        if pendiente:
            messages.error(request, pendiente[0])
            return redirect(pendiente[1])
        fk_equipo, fk_nombre_equipo, error = _equipo_del_ticket(
            cursor, request, datos['categoria'], datos['fk_equipo'])
        if error:
            messages.error(request, error)
            return redirect('tickets_lista')
        cursor.execute("""
            INSERT INTO ticket_usuario
              (titulo, area, dirigido_personal, categoria, descripcion, observacion_opcional,
               estatus_usuario, fk_usuario, fecha_creacion,
               fk_equipo, fk_nombre_equipo, estatus,
               foto1, foto2, foto3, foto4)
            VALUES (%s,%s,%s,%s,%s,%s, FALSE,%s,%s, %s,%s,'PEN', %s,%s,%s,%s)
        """, [
            datos['titulo'], datos['area'], datos['dirigido_personal'], datos['categoria'],
            datos['descripcion'], datos['observacion'],
            request.session.get('usuario_id'), datetime.now(),
            fk_equipo, fk_nombre_equipo,
            fotos[0], fotos[1], fotos[2], fotos[3],
        ])
    messages.success(request, f'Ticket "{datos["titulo"]}" creado correctamente.')
    return redirect('tickets_lista')

@login_requerido
@nivel_requerido('consultar')
@propietario_requerido(_es_ticket_propio)
def ticket_datos(request, id_ticket):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT id_ticket, titulo, area, dirigido_personal, descripcion,
                   observacion_opcional, estatus, fk_equipo, fk_nombre_equipo,
                   estatus_usuario,
                   foto1 IS NOT NULL, foto2 IS NOT NULL, foto3 IS NOT NULL, foto4 IS NOT NULL,
                   categoria
            FROM ticket_usuario WHERE id_ticket = %s
        """, [id_ticket])
        row = cursor.fetchone()
    if not row:
        return JsonResponse({'error': 'No encontrado'}, status=404)
    return JsonResponse({
        'id_ticket':         str(row[0]),
        'titulo':            row[1] or '',
        'area':              row[2] or '',
        'dirigido_personal': row[3] or '',
        'descripcion':       row[4] or '',
        'observacion':       row[5] or '',
        'estatus':           row[6] or '',
        'fk_equipo':         row[7] or '',
        'fk_nombre_equipo':  row[8] or '',
        'estatus_usuario':   row[9],
        'tiene_foto1':       bool(row[10]),
        'tiene_foto2':       bool(row[11]),
        'tiene_foto3':       bool(row[12]),
        'tiene_foto4':       bool(row[13]),
        'categoria':         row[14] or '',
    })

@login_requerido
@nivel_requerido('consultar')
@propietario_requerido(_ve_atencion)
def ticket_foto(request, id_ticket, n):
    from django.http import HttpResponse, Http404
    col = f'foto{n}'
    if col not in ('foto1', 'foto2', 'foto3', 'foto4'):
        raise Http404
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT {col} FROM ticket_usuario WHERE id_ticket = %s", [id_ticket])
        row = cursor.fetchone()
    if not row or row[0] is None:
        raise Http404
    datos = bytes(row[0])
    return HttpResponse(datos, content_type=_tipo_imagen(datos))

@login_requerido
@nivel_requerido('modificar')
def ticket_actualizar(request, id_ticket):
    if request.method != 'POST':
        return redirect('tickets_lista')
    if not _ticket_es_propio(request, id_ticket):
        messages.error(request, 'No puedes modificar un ticket que no es tuyo.')
        return redirect('tickets_lista')
    datos = _campos_ticket(request)
    if not all(datos[campo] for campo in CAMPOS_OBLIGATORIOS_TICKET):
        messages.error(request, 'Faltan campos obligatorios.')
        return redirect('tickets_lista')
    foto_sets, foto_vals = [], []
    for i in range(1, 5):
        foto, error = _leer_foto(request.FILES.get(f'foto{i}'))
        if error:
            messages.error(request, error)
            return redirect('tickets_lista')
        if foto:
            foto_sets.append(f'foto{i}=%s')
            foto_vals.append(foto)
        elif request.POST.get(f'quitar_foto{i}') == '1':
            foto_sets.append(f'foto{i}=NULL')
    extra = (', ' + ', '.join(foto_sets)) if foto_sets else ''
    with connection.cursor() as cursor:
        fk_equipo, fk_nombre, error = _equipo_del_ticket(
            cursor, request, datos['categoria'], datos['fk_equipo'])
        if error:
            messages.error(request, error)
            return redirect('tickets_lista')
        cursor.execute(f"""
            UPDATE ticket_usuario
            SET titulo=%s, area=%s, dirigido_personal=%s, categoria=%s,
                descripcion=%s, observacion_opcional=%s,
                fk_equipo=%s, fk_nombre_equipo=%s{extra}
            WHERE id_ticket=%s AND estatus_usuario IS NOT TRUE
        """, [datos['titulo'], datos['area'], datos['dirigido_personal'], datos['categoria'],
              datos['descripcion'], datos['observacion'],
              fk_equipo, fk_nombre] + foto_vals + [id_ticket])
        if cursor.rowcount == 0:
            messages.error(request, 'No se pudo actualizar el ticket (ya cerrado o no encontrado).')
            return redirect('tickets_lista')
    messages.success(request, 'Ticket actualizado correctamente.')
    return redirect('tickets_lista')

@login_requerido
@nivel_requerido('modificar')
def ticket_cerrar(request, id_ticket):
    if request.method != 'POST':
        return redirect('tickets_lista')
    if not _ticket_es_propio(request, id_ticket):
        messages.error(request, 'No puedes cerrar un ticket que no es tuyo.')
        return redirect('tickets_lista')
    with connection.cursor() as cursor:
        cursor.execute("""
            UPDATE ticket_usuario
            SET estatus_usuario=TRUE, fecha_cierre=%s
            WHERE id_ticket=%s AND estatus_usuario=FALSE
        """, [datetime.now(), id_ticket])
        if cursor.rowcount:
            cursor.execute("SELECT titulo FROM ticket_usuario WHERE id_ticket = %s", [id_ticket])
            titulo = cursor.fetchone()[0]
            cursor.execute("SELECT id_usuario FROM usuarios WHERE fk_rol = 'ti1' AND estatus = 'ACT'")
            for (ti_id,) in cursor.fetchall():
                _crear_notificacion(cursor, ti_id, id_ticket, 'NUEVO_TICKET',
                                     f'Nuevo ticket #{id_ticket} enviado: "{titulo}".')
    messages.success(request, 'Ticket cerrado y enviado a T.I correctamente.')
    return redirect('tickets_lista')

def _seguimiento_tickets(request):
    if not _niveles_sesion(request).get('consultar'):
        return []
    rol_id = request.session.get('usuario_rol_id')
    usuario_id = request.session.get('usuario_id')
    desde, hasta = _ventana(request)
    filtro_rol = "" if rol_id == 'ti1' else "AND u.fk_rol != 'ti1'"
    with connection.cursor() as cursor:
        cursor.execute(f"""
            SELECT t.id_ticket, t.titulo, t.area, t.dirigido_personal,
                   t.estatus, t.fecha_creacion, t.fecha_cierre, t.descripcion,
                   u.nombre, u.apellido_paterno, u.apellido_materno,
                   s.estatus_firmas, (t.fk_usuario = %s) AS es_propio,
                   s.es_mantenimiento, s.es_respaldo, s.es_cambio_pieza,
                   (SELECT id_respaldo FROM atencion_respaldo r WHERE r.fk_ticket = t.id_ticket
                      ORDER BY r.fecha_creacion DESC LIMIT 1) AS id_respaldo,
                   (SELECT id_cambio FROM atencion_cambio_pieza c WHERE c.fk_ticket = t.id_ticket
                      ORDER BY c.fecha_creacion DESC LIMIT 1) AS id_cambio,
                   s.numero_atencion, s.fk_usuario_ti,
                   ti.nombre, ti.apellido_paterno,
                   t.motivo_cancelacion, t.categoria
            FROM ticket_usuario t
            LEFT JOIN usuarios u ON u.id_usuario = t.fk_usuario
            {ULTIMA_ATENCION}
            LEFT JOIN usuarios ti ON ti.id_usuario = s.fk_usuario_ti
            WHERE t.estatus_usuario = TRUE
              AND t.fecha_cierre >= %s AND t.fecha_cierre < %s
            {filtro_rol}
            ORDER BY CASE t.estatus WHEN 'PEN' THEN 1 WHEN 'PRO' THEN 2
                                    WHEN 'FIN' THEN 3 WHEN 'CAN' THEN 5 ELSE 4 END,
                     t.fecha_cierre DESC
            LIMIT %s
        """, [usuario_id, desde, hasta + timedelta(days=1), TOPE_FILAS])
        cols = ['id_ticket','titulo','area','dirigido_personal',
                'estatus','fecha_creacion','fecha_cierre','descripcion',
                'creador_nombre','creador_apellido','creador_materno','estatus_firmas','es_propio',
                'es_mantenimiento','es_respaldo','es_cambio_pieza','id_respaldo','id_cambio',
                'numero_atencion','fk_usuario_ti','tecnico_nombre','tecnico_apellido',
                'motivo_cancelacion','categoria']
        return _con_nombre_categoria([dict(zip(cols, r)) for r in cursor.fetchall()])

@login_requerido
def tickets_seguimiento(request):
    desde, hasta = _ventana(request)
    tecnicos = []
    if request.session.get('usuario_rol_id') == 'ti1':
        with connection.cursor() as cursor:
            tecnicos = _tecnicos_ti(cursor)
    tickets = _seguimiento_tickets(request)
    ctx = {
        'tickets':    tickets,
        'tecnicos':   tecnicos,
        'categorias': CATEGORIAS_FALLA,
        **_ctx_ventana(desde, hasta, len(tickets)),
    }
    return render(request, 'tickets/seguimiento.html', ctx)

@login_requerido
@nivel_requerido('consultar')
def tickets_seguimiento_actualizacion(request):
    from django.template.loader import render_to_string
    tickets = _seguimiento_tickets(request)
    tbody_html = render_to_string('tickets/_filas_seguimiento.html', {
        'tickets': tickets,
    }, request=request)
    return JsonResponse({'tbody_html': tbody_html})

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('modificar')
def ticket_atender(request, id_ticket):
    if request.method != 'POST':
        return redirect('tickets_seguimiento')
    with connection.cursor() as cursor:
        cursor.execute("""
            UPDATE ticket_usuario SET estatus='PRO'
            WHERE id_ticket=%s AND estatus_usuario=TRUE AND estatus='PEN'
        """, [id_ticket])
        if cursor.rowcount:
            cursor.execute("""
                INSERT INTO seguimiento_ticket
                  (fk_ticket, fk_usuario_ti, estatus_firmas, fecha_creacion_atencion,
                   fk_equipo, fk_nombre_equipo)
                SELECT %s, %s, 'PEN', %s, fk_equipo, fk_nombre_equipo
                FROM ticket_usuario WHERE id_ticket = %s
            """, [id_ticket, request.session.get('usuario_id'), datetime.now(), id_ticket])
            cursor.execute("SELECT fk_usuario FROM ticket_usuario WHERE id_ticket = %s", [id_ticket])
            creador_id = cursor.fetchone()[0]
            _crear_notificacion(cursor, creador_id, id_ticket, 'PROCESO',
                                 f'Tu ticket #{id_ticket} pasó a En Proceso.')
    messages.success(request, f'Ticket #{id_ticket} marcado como en atención.')
    return redirect('tickets_seguimiento')

@login_requerido
@nivel_requerido('eliminar')
def ticket_cancelar(request, id_ticket):
    origen = 'tickets_seguimiento' if request.POST.get('origen') == 'seguimiento' else 'tickets_lista'
    if request.method != 'POST':
        return redirect(origen)
    motivo = (request.POST.get('motivo', '') or '').strip()[:300]
    if not motivo:
        messages.error(request, 'Escribe el motivo de la cancelación.')
        return redirect(origen)
    usuario_id = request.session.get('usuario_id')
    es_ti = request.session.get('usuario_rol_id') == 'ti1'
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("""
            SELECT fk_usuario, estatus, titulo FROM ticket_usuario WHERE id_ticket = %s
        """, [id_ticket])
        row = cursor.fetchone()
        if not row:
            messages.error(request, 'El ticket no existe.')
            return redirect(origen)
        creador_id, estatus, titulo = row
        if not es_ti and creador_id != usuario_id:
            messages.error(request, 'No puedes cancelar un ticket que no es tuyo.')
            return redirect(origen)
        estados_permitidos = ('PEN', 'PRO') if es_ti else ('PEN',)
        if estatus not in estados_permitidos:
            messages.error(
                request,
                'Este ticket ya fue atendido y firmado, no se puede cancelar.' if estatus == 'FIN'
                else 'Este ticket ya está cancelado.' if estatus == 'CAN'
                else 'Este ticket ya está en atención; pide al área de T.I que lo cancele.')
            return redirect(origen)
        cursor.execute("""
            UPDATE ticket_usuario
            SET estatus='CAN', motivo_cancelacion=%s, fecha_cancelacion=%s,
                fk_usuario_cancelo=%s, fecha_cierre=COALESCE(fecha_cierre, %s)
            WHERE id_ticket=%s AND estatus=%s
        """, [motivo, datetime.now(), usuario_id, datetime.now(), id_ticket, estatus])
        if cursor.rowcount == 0:
            messages.error(request, 'No se pudo cancelar: el ticket cambió de estado.')
            return redirect(origen)
        _bitacora(cursor, request, 'CANCELA', 'ticket_usuario', id_ticket, motivo)
        if es_ti and creador_id != usuario_id:
            _crear_notificacion(cursor, creador_id, id_ticket, 'CANCELADO',
                                 f'T.I canceló tu ticket #{id_ticket}: {motivo}'[:200])
        elif not es_ti:
            cursor.execute("SELECT id_usuario FROM usuarios WHERE fk_rol='ti1' AND estatus='ACT'")
            for (ti_id,) in cursor.fetchall():
                _crear_notificacion(cursor, ti_id, id_ticket, 'CANCELADO',
                                     f'El usuario canceló el ticket #{id_ticket}: {motivo}'[:200])
    messages.success(request, f'Ticket #{id_ticket} cancelado.')
    return redirect(origen)


@login_requerido
@rol_requerido('ti1')
@nivel_requerido('modificar')
def ticket_reabrir(request, id_ticket):
    if request.method != 'POST':
        return redirect('tickets_seguimiento')
    motivo = (request.POST.get('motivo', '') or '').strip()[:300]
    if not motivo:
        messages.error(request, 'Escribe el motivo de la reapertura.')
        return redirect('tickets_seguimiento')
    usuario_ti_id = request.session.get('usuario_id')
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("""
            SELECT estatus, fk_usuario, fk_equipo, fk_nombre_equipo
            FROM ticket_usuario WHERE id_ticket = %s
        """, [id_ticket])
        row = cursor.fetchone()
        if not row:
            messages.error(request, 'El ticket no existe.')
            return redirect('tickets_seguimiento')
        estatus, creador_id, fk_equipo, fk_nombre_equipo = row
        if estatus != 'FIN':
            messages.error(request, 'Solo se puede reabrir un ticket ya cerrado y firmado.')
            return redirect('tickets_seguimiento')
        actual = _atencion_actual(cursor, id_ticket)
        if not actual or actual[2] != 'FIN':
            messages.error(request, 'La atención de este ticket no está cerrada.')
            return redirect('tickets_seguimiento')
        siguiente = (actual[1] or 1) + 1
        cursor.execute("""
            UPDATE ticket_usuario SET estatus='PRO', fecha_cierre=NULL
            WHERE id_ticket=%s AND estatus='FIN'
        """, [id_ticket])
        if cursor.rowcount == 0:
            messages.error(request, 'No se pudo reabrir: el ticket cambió de estado.')
            return redirect('tickets_seguimiento')
        cursor.execute("""
            INSERT INTO seguimiento_ticket
              (fk_ticket, fk_usuario_ti, estatus_firmas, fecha_creacion_atencion,
               fk_equipo, fk_nombre_equipo, numero_atencion, motivo_reapertura,
               fk_usuario_reabrio, fecha_reapertura)
            VALUES (%s, %s, 'PEN', %s, %s, %s, %s, %s, %s, %s)
        """, [id_ticket, usuario_ti_id, datetime.now(), fk_equipo, fk_nombre_equipo,
              siguiente, motivo, usuario_ti_id, datetime.now()])
        _bitacora(cursor, request, 'REABRE', 'ticket_usuario', id_ticket,
                  f'Atención {siguiente}: {motivo}')
        _crear_notificacion(cursor, creador_id, id_ticket, 'PROCESO',
                             f'Tu ticket #{id_ticket} se reabrió: {motivo}'[:200])
    messages.success(request, f'Ticket #{id_ticket} reabierto. Se registró la atención {siguiente}.')
    return redirect('tickets_seguimiento')


@login_requerido
@rol_requerido('ti1')
@nivel_requerido('modificar')
def ticket_reasignar(request, id_ticket):
    if request.method != 'POST':
        return redirect('tickets_seguimiento')
    nuevo_ti = (request.POST.get('fk_usuario_ti', '') or '').strip()[:5]
    if not nuevo_ti:
        messages.error(request, 'Selecciona al técnico que se hará cargo.')
        return redirect('tickets_seguimiento')
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("""
            SELECT id_usuario, nombre, apellido_paterno FROM usuarios
            WHERE id_usuario = %s AND fk_rol = 'ti1' AND estatus = 'ACT'
        """, [nuevo_ti])
        tecnico = cursor.fetchone()
        if not tecnico:
            messages.error(request, 'El técnico seleccionado no está disponible.')
            return redirect('tickets_seguimiento')
        actual = _atencion_actual(cursor, id_ticket)
        if not actual:
            messages.error(request, 'Este ticket todavía no está en atención.')
            return redirect('tickets_seguimiento')
        if actual[2] != 'PEN':
            messages.error(request, 'No se puede reasignar: la atención ya fue firmada.')
            return redirect('tickets_seguimiento')
        anterior = actual[3]
        if anterior == nuevo_ti:
            messages.error(request, 'Ese técnico ya tiene asignado el ticket.')
            return redirect('tickets_seguimiento')
        cursor.execute("""
            UPDATE seguimiento_ticket SET fk_usuario_ti=%s
            WHERE fk_ticket=%s AND id_atencion=%s AND estatus_firmas='PEN'
        """, [nuevo_ti, id_ticket, actual[0]])
        if cursor.rowcount == 0:
            messages.error(request, 'No se pudo reasignar: la atención cambió de estado.')
            return redirect('tickets_seguimiento')
        nombre_nuevo = ' '.join(p for p in tecnico[1:3] if p)
        _bitacora(cursor, request, 'REASIGNA', 'seguimiento_ticket', id_ticket,
                  f'De {anterior} a {nuevo_ti}')
        _crear_notificacion(cursor, nuevo_ti, id_ticket, 'PROCESO',
                             f'Se te asignó la atención del ticket #{id_ticket}.')
        if anterior and anterior != request.session.get('usuario_id'):
            _crear_notificacion(cursor, anterior, id_ticket, 'PROCESO',
                                 f'El ticket #{id_ticket} se reasignó a {nombre_nuevo}.'[:200])
    messages.success(request, f'Ticket #{id_ticket} reasignado a {nombre_nuevo}.')
    return redirect('tickets_seguimiento')


def _puede_ver_atencion(request, id_ticket):
    if request.session.get('usuario_rol_id') == 'ti1':
        return True
    with connection.cursor() as cursor:
        cursor.execute("SELECT fk_usuario FROM ticket_usuario WHERE id_ticket = %s", [id_ticket])
        row = cursor.fetchone()
    return row is not None and row[0] == request.session.get('usuario_id')

@login_requerido
@nivel_requerido('consultar')
@propietario_requerido(_ve_atencion)
def atencion_datos(request, id_ticket):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT s.diagnostico, s.solucion, s.observacion, s.tipo_ticket, s.lugar_actividad,
                   s.estatus_firmas,
                   s.imagen_1 IS NOT NULL, s.imagen_2 IS NOT NULL,
                   s.imagen_3 IS NOT NULL, s.imagen_4 IS NOT NULL,
                   s.firma_ti IS NOT NULL,
                   t.titulo, t.descripcion, t.fk_nombre_equipo,
                   u.nombre, u.apellido_paterno, u.apellido_materno,
                   s.es_mantenimiento, s.es_respaldo, s.es_cambio_pieza,
                   s.numero_atencion, s.motivo_reapertura,
                   t.categoria, t.fk_equipo
            FROM seguimiento_ticket s
            JOIN ticket_usuario t ON t.id_ticket = s.fk_ticket
            LEFT JOIN usuarios u ON u.id_usuario = t.fk_usuario
            WHERE s.fk_ticket = %s
            ORDER BY s.numero_atencion DESC
            LIMIT 1
        """, [id_ticket])
        row = cursor.fetchone()
        if not row:
            return JsonResponse({'error': 'No encontrado'}, status=404)
        data = {
            'diagnostico':     row[0] or '',
            'solucion':        row[1] or '',
            'observacion':     row[2] or '',
            'tipo_ticket':     row[3] or '',
            'lugar_actividad': row[4] or '',
            'estatus_firmas':  row[5] or '',
            'tiene_imagen_1':  bool(row[6]),
            'tiene_imagen_2':  bool(row[7]),
            'tiene_imagen_3':  bool(row[8]),
            'tiene_imagen_4':  bool(row[9]),
            'tiene_firma_ti':  bool(row[10]),
            'ticket_titulo':      row[11] or '',
            'ticket_descripcion': row[12] or '',
            'ticket_equipo':      row[13] or '',
            'ticket_creador':     ' '.join(p for p in row[14:17] if p),
            'es_mantenimiento':   bool(row[17]),
            'es_respaldo':        bool(row[18]),
            'es_cambio_pieza':    bool(row[19]),
            'numero_atencion':    row[20] or 1,
            'motivo_reapertura':  row[21] or '',
            'ticket_categoria':   _nombre_categoria(row[22]),
            'servicios_permitidos': list(_servicios_permitidos(row[22], row[23])),
        }
        if data['es_respaldo']:
            cursor.execute("""
                SELECT tipo_solicitud, tipo_fuente_datos, ruta_unidad_compartida, archivos_respaldar,
                       nombre_servidor, sistema_operativo, ip_servidor, tipo_backup,
                       observaciones_politica, total_gb_respaldar, total_gb_crecimiento,
                       periodicidad, nivel_backup, agenda, horario, retencion_dias
                FROM atencion_respaldo WHERE fk_ticket = %s ORDER BY fecha_creacion DESC LIMIT 1
            """, [id_ticket])
            r = cursor.fetchone()
            if r:
                cols = ['tipo_solicitud','tipo_fuente_datos','ruta_unidad_compartida','archivos_respaldar',
                        'nombre_servidor','sistema_operativo','ip_servidor','tipo_backup',
                        'observaciones_politica','total_gb_respaldar','total_gb_crecimiento',
                        'periodicidad','nivel_backup','agenda','horario','retencion_dias']
                data['respaldo'] = dict(zip(cols, r))
        if data['es_cambio_pieza']:
            cursor.execute("""
                SELECT id_cambio, fecha_cambio FROM atencion_cambio_pieza
                WHERE fk_ticket = %s AND origen = 'TICKET' ORDER BY fecha_creacion DESC LIMIT 1
            """, [id_ticket])
            c = cursor.fetchone()
            if c:
                id_cambio, fecha_cambio = c
                danadas, nuevas = _piezas_del_cambio(cursor, id_cambio)
                data['cambio_pieza'] = {
                    'fecha_cambio': fecha_cambio.strftime('%Y-%m-%d') if fecha_cambio else '',
                    'danadas': danadas, 'nuevas': nuevas,
                }
    return JsonResponse(data)

@login_requerido
@nivel_requerido('consultar')
@propietario_requerido(_ve_atencion)
def atencion_imagen(request, id_ticket, n):
    from django.http import HttpResponse, Http404
    col = f'imagen_{n}'
    if col not in ('imagen_1', 'imagen_2', 'imagen_3', 'imagen_4'):
        raise Http404
    with connection.cursor() as cursor:
        cursor.execute(f"""
            SELECT {col} FROM seguimiento_ticket
            WHERE fk_ticket = %s
            ORDER BY numero_atencion DESC
            LIMIT 1
        """, [id_ticket])
        row = cursor.fetchone()
    if not row or row[0] is None:
        raise Http404
    datos = bytes(row[0])
    return HttpResponse(datos, content_type=_tipo_imagen(datos))

def _fecha_texto(valor):
    return valor.strftime('%d/%m/%Y %H:%M') if valor else ''


@login_requerido
@rol_requerido('ti1')
@nivel_requerido('consultar')
def ticket_detalle(request, id_ticket):
    """Vista de solo lectura para T.I: lo que reportó el usuario y, si ya
    existe, la última atención con sus servicios, evidencias y firmas."""
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT t.titulo, t.area, t.descripcion, t.observacion_opcional, t.categoria,
                   t.fk_nombre_equipo, t.estatus, t.fecha_creacion, t.fecha_cierre,
                   t.motivo_cancelacion, t.fecha_cancelacion,
                   uc.nombre, uc.apellido_paterno, uc.apellido_materno,
                   ucan.nombre, ucan.apellido_paterno,
                   t.foto1 IS NOT NULL, t.foto2 IS NOT NULL, t.foto3 IS NOT NULL, t.foto4 IS NOT NULL
            FROM ticket_usuario t
            LEFT JOIN usuarios uc   ON uc.id_usuario   = t.fk_usuario
            LEFT JOIN usuarios ucan ON ucan.id_usuario = t.fk_usuario_cancelo
            WHERE t.id_ticket = %s
        """, [id_ticket])
        ticket = cursor.fetchone()
        if not ticket:
            return JsonResponse({'error': 'No encontrado'}, status=404)
        cursor.execute("""
            SELECT s.numero_atencion, s.estatus_firmas, s.diagnostico, s.solucion, s.observacion,
                   s.tipo_ticket, s.lugar_actividad, s.es_mantenimiento, s.es_respaldo,
                   s.es_cambio_pieza, s.motivo_reapertura, s.fecha_creacion_atencion,
                   s.fecha_cierre_atencion, s.firma_ti IS NOT NULL, s.firma_usuario IS NOT NULL,
                   ti.nombre, ti.apellido_paterno, ti.apellido_materno,
                   s.imagen_1 IS NOT NULL, s.imagen_2 IS NOT NULL,
                   s.imagen_3 IS NOT NULL, s.imagen_4 IS NOT NULL
            FROM seguimiento_ticket s
            LEFT JOIN usuarios ti ON ti.id_usuario = s.fk_usuario_ti
            WHERE s.fk_ticket = %s
            ORDER BY s.numero_atencion DESC
            LIMIT 1
        """, [id_ticket])
        atencion = cursor.fetchone()
    datos = {
        'id_ticket':          id_ticket,
        'titulo':             ticket[0] or '',
        'area':               ticket[1] or '',
        'descripcion':        ticket[2] or '',
        'observacion':        ticket[3] or '',
        'categoria':          _nombre_categoria(ticket[4]),
        'equipo':             ticket[5] or '',
        'estatus':            ticket[6] or '',
        'fecha_creacion':     _fecha_texto(ticket[7]),
        'fecha_envio':        _fecha_texto(ticket[8]),
        'motivo_cancelacion': ticket[9] or '',
        'fecha_cancelacion':  _fecha_texto(ticket[10]),
        'creador':            _nombre_completo(*ticket[11:14]),
        'cancelo':            _nombre_completo(ticket[14], ticket[15], None),
        'fotos':              [reverse('ticket_foto', args=[id_ticket, n])
                               for n, tiene in enumerate(ticket[16:20], start=1) if tiene],
        'atencion':           None,
    }
    if atencion:
        datos['atencion'] = {
            'numero':            atencion[0] or 1,
            'estatus_firmas':    atencion[1] or '',
            'diagnostico':       atencion[2] or '',
            'solucion':          atencion[3] or '',
            'observacion':       atencion[4] or '',
            'tipo_ticket':       atencion[5] or '',
            'lugar_actividad':   atencion[6] or '',
            'servicios':         [nombre for nombre, marcado in
                                  zip(('Mantenimiento', 'Respaldo', 'Cambio de Pieza'), atencion[7:10])
                                  if marcado],
            'motivo_reapertura': atencion[10] or '',
            'fecha_inicio':      _fecha_texto(atencion[11]),
            'fecha_cierre':      _fecha_texto(atencion[12]),
            'firmo_ti':          bool(atencion[13]),
            'firmo_usuario':     bool(atencion[14]),
            'tecnico':           _nombre_completo(*atencion[15:18]),
            'evidencias':        [reverse('atencion_imagen', args=[id_ticket, n])
                                  for n, tiene in enumerate(atencion[18:22], start=1) if tiene],
        }
    return JsonResponse(datos)


@login_requerido
@rol_requerido('ti1')
@nivel_requerido('modificar')
def atencion_guardar(request, id_ticket):
    if request.method != 'POST':
        return redirect('tickets_seguimiento')
    diagnostico     = _texto(request, 'diagnostico', 1000)
    solucion        = _texto(request, 'solucion', 1000)
    observacion     = _texto(request, 'observacion', 1000) or None
    tipo_ticket     = _texto(request, 'tipo_ticket', 20)
    lugar_actividad = _texto(request, 'lugar_actividad', 20)
    firma_ti_json   = request.POST.get('firma_ti_json', '').strip()
    servicios_marcados = {s for s in SERVICIOS_TICKET if request.POST.get(s) == '1'}
    if not diagnostico or not solucion or not tipo_ticket or not lugar_actividad:
        messages.error(request, 'Diagnóstico, Solución, Tipo de Ticket y Lugar de Actividad son obligatorios.')
        return redirect('tickets_seguimiento')
    sets, vals = [
        'diagnostico=%s', 'solucion=%s', 'observacion=%s',
        'tipo_ticket=%s', 'lugar_actividad=%s',
    ], [diagnostico, solucion, observacion, tipo_ticket, lugar_actividad]
    for i in range(1, 5):
        datos, error = _leer_foto(request.FILES.get(f'imagen_{i}'))
        if error:
            messages.error(request, error)
            return redirect('tickets_seguimiento')
        if datos:
            sets.append(f'imagen_{i}=%s')
            vals.append(datos)
    with transaction.atomic(), connection.cursor() as cursor:
        usuario_ti_id = request.session.get('usuario_id')
        firma_obj = None
        if firma_ti_json:
            firma_obj = _firma_obj(cursor, usuario_ti_id, firma_ti_json)
            sets.append('firma_ti=%s')
            vals.append(json_lib.dumps(firma_obj))
            sets.append("estatus_firmas='PTI'")
        actual = _atencion_actual(cursor, id_ticket)
        if not actual:
            messages.error(request, 'No se pudo guardar (el ticket no está en atención).')
            return redirect('tickets_seguimiento')
        cursor.execute("""
            SELECT fk_usuario, fk_equipo, fk_nombre_equipo, categoria
            FROM ticket_usuario WHERE id_ticket = %s
        """, [id_ticket])
        creador_id, fk_equipo, fk_nombre_equipo, categoria = cursor.fetchone()
        servicios = servicios_marcados.intersection(_servicios_permitidos(categoria, fk_equipo))
        es_respaldo = 'es_respaldo' in servicios
        es_cambio_pieza = 'es_cambio_pieza' in servicios
        for servicio in SERVICIOS_TICKET:
            sets.append(f'{servicio}=%s')
            vals.append(servicio in servicios)
        cursor.execute(f"""
            UPDATE seguimiento_ticket SET {', '.join(sets)}
            WHERE fk_ticket=%s AND id_atencion=%s AND estatus_firmas='PEN'
        """, vals + [id_ticket, actual[0]])
        if cursor.rowcount == 0:
            messages.error(request, 'No se pudo guardar (el registro ya fue firmado o no existe).')
            return redirect('tickets_seguimiento')

        # --- Respaldo, si se marcó: solo crea el registro pendiente (una sola vez;
        # si ya existe no se duplica). El detalle se completa después desde el
        # acceso de Respaldos. Si se desmarca y el registro sigue vacío, se borra ---
        if es_respaldo:
            cursor.execute("SELECT id_respaldo FROM atencion_respaldo WHERE fk_ticket=%s", [id_ticket])
            if not cursor.fetchone():
                cursor.execute("""
                    INSERT INTO atencion_respaldo
                      (fk_ticket, fk_usuario_ti, fk_equipo, fk_nombre_equipo, tipo_solicitud,
                       estatus_firmas, fecha_creacion)
                    VALUES (%s, %s, %s, %s, %s, 'ABIERTO', %s)
                """, [id_ticket, usuario_ti_id, fk_equipo, fk_nombre_equipo, 'ESPORADICO', datetime.now()])
        else:
            cursor.execute("""
                DELETE FROM atencion_respaldo
                WHERE fk_ticket=%s AND ruta_unidad_compartida IS NULL AND archivos_respaldar IS NULL
            """, [id_ticket])

        # --- Cambio de Pieza, si se marcó: solo crea el registro pendiente (una
        # sola vez; si ya existe no se duplica); las piezas se completan después
        # desde el acceso de Cambios de Pieza. Si se desmarca y sigue vacío, se borra ---
        if es_cambio_pieza:
            cursor.execute("SELECT id_cambio FROM atencion_cambio_pieza WHERE fk_ticket=%s AND origen='TICKET'", [id_ticket])
            if not cursor.fetchone():
                _guardar_cambio_pieza(cursor, id_ticket, usuario_ti_id, fk_equipo, fk_nombre_equipo,
                                       date_type.today(), 'TICKET', piezas_danadas=[], piezas_nuevas=[],
                                       estatus_inicial='ABIERTO')
        else:
            cursor.execute("""
                DELETE FROM atencion_cambio_pieza
                WHERE fk_ticket=%s AND origen='TICKET'
                  AND id_cambio NOT IN (SELECT fk_cambio FROM atencion_cambio_pieza_detalle)
            """, [id_ticket])

        if firma_ti_json:
            _crear_notificacion(cursor, creador_id, id_ticket, 'FIRMA_PENDIENTE',
                                 f'T.I ya firmó el ticket #{id_ticket} — Falta tu firma de conformidad.')
    messages.success(request, f'Atención del ticket #{id_ticket} guardada correctamente.')
    return redirect('tickets_seguimiento')

@login_requerido
@nivel_requerido('modificar')
def firma_usuario_guardar(request, id_ticket):
    if request.method != 'POST':
        return redirect('tickets_seguimiento')
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT fk_usuario, titulo FROM ticket_usuario WHERE id_ticket = %s", [id_ticket])
        row = cursor.fetchone()
        if not row or row[0] != request.session.get('usuario_id'):
            messages.error(request, 'No puedes firmar un ticket que no es tuyo.')
            return redirect('tickets_seguimiento')
        titulo_ticket = row[1]
        firma_usuario_json = request.POST.get('firma_usuario_json', '').strip()
        if not firma_usuario_json:
            messages.error(request, 'Debes dibujar tu firma para dar conformidad.')
            return redirect('tickets_seguimiento')
        usuario_id = request.session.get('usuario_id')
        firma_obj = _firma_obj(cursor, usuario_id, firma_usuario_json)
        firma_json = json_lib.dumps(firma_obj)
        actual = _atencion_actual(cursor, id_ticket)
        if not actual:
            messages.error(request, 'No se pudo firmar (el ticket no está listo para tu firma).')
            return redirect('tickets_seguimiento')
        cursor.execute("""
            UPDATE seguimiento_ticket
            SET firma_usuario=%s, estatus_firmas='FIN', fecha_cierre_atencion=%s
            WHERE fk_ticket=%s AND id_atencion=%s AND estatus_firmas='PTI'
            RETURNING fk_usuario_ti, es_mantenimiento, es_respaldo, es_cambio_pieza,
                      diagnostico, solucion, lugar_actividad
        """, [firma_json, datetime.now(), id_ticket, actual[0]])
        resultado = cursor.fetchone()
        if not resultado:
            messages.error(request, 'No se pudo firmar (el ticket no está listo para tu firma).')
            return redirect('tickets_seguimiento')
        (fk_usuario_ti, es_mantenimiento, es_respaldo, es_cambio_pieza,
         diagnostico, solucion, lugar_actividad) = resultado
        cursor.execute("UPDATE ticket_usuario SET estatus='FIN' WHERE id_ticket=%s", [id_ticket])

        # las tablas hermanas (si aplican) también cierran con la misma firma del usuario
        cursor.execute("""
            UPDATE atencion_respaldo SET firma_usuario=%s, estatus_firmas='FIN', fecha_cierre=%s
            WHERE fk_ticket=%s AND estatus_firmas='PTI'
        """, [firma_json, datetime.now(), id_ticket])
        cursor.execute("""
            UPDATE atencion_cambio_pieza SET firma_usuario=%s, estatus='FIN', fecha_cierre=%s
            WHERE fk_ticket=%s AND estatus='PTI'
        """, [firma_json, datetime.now(), id_ticket])

        hoy = date_type.today()
        if es_mantenimiento:
            _registrar_actividad(cursor, f'Mantenimiento — Ticket #{id_ticket}', diagnostico, hoy,
                                  solucion, fk_usuario_ti, 'MANTENIMIENTO', id_ticket)
        if es_respaldo:
            _registrar_actividad(cursor, f'Respaldo — Ticket #{id_ticket}', titulo_ticket, hoy,
                                  None, fk_usuario_ti, 'RESPALDO', id_ticket)
        if es_cambio_pieza:
            _registrar_actividad(cursor, f'Cambio de Pieza — Ticket #{id_ticket}', titulo_ticket, hoy,
                                  None, fk_usuario_ti, 'CAMBIO_PIEZA', id_ticket)
        if not (es_mantenimiento or es_respaldo or es_cambio_pieza):
            _registrar_actividad(cursor, titulo_ticket or f'Ticket #{id_ticket}', diagnostico, hoy,
                                  solucion, fk_usuario_ti, 'TICKET', id_ticket)

        _crear_notificacion(cursor, usuario_id, id_ticket, 'FINALIZADO',
                             f'Tu ticket #{id_ticket} quedó cerrado y firmado.')
        if fk_usuario_ti:
            _crear_notificacion(cursor, fk_usuario_ti, id_ticket, 'FINALIZADO',
                                 f'El usuario firmó de conformidad el ticket #{id_ticket}. Quedó cerrado.')
    messages.success(request, f'Firmaste de conformidad el ticket #{id_ticket}.')
    return redirect('tickets_seguimiento')

# --- Servicios independientes (sin ticket): Mantenimiento / Respaldo / Cambio de Pieza ---
# Cada uno se crea desde su propio modal, dentro de su propio acceso/lista
# (mantenimientos_lista, respaldos_lista, cambios_pieza_lista) — no hay una
# página "Registrar Servicio" separada.

def _equipos_activos(cursor):
    cursor.execute("SELECT id_equipo, nombre_equipo FROM cat_equipos WHERE estatus != 'INA' ORDER BY nombre_equipo")
    return [{'id_equipo': r[0], 'nombre_equipo': r[1]} for r in cursor.fetchall()]

def _usuarios_activos(cursor):
    """Para elegir al solicitante de un respaldo independiente. El formato
    F-CECSA-TI-03 pide cargo, area, extension y correo, y eso solo se obtiene
    ligando a un usuario real: el 'usuario asignado' del equipo es texto libre."""
    cursor.execute("""
        SELECT u.id_usuario, u.nombre, u.apellido_paterno, u.apellido_materno, p.nombre_puesto
        FROM usuarios u
        LEFT JOIN cat_puestos p ON p.id_puesto = u.fk_puesto
        WHERE u.estatus = 'ACT'
        ORDER BY u.nombre, u.apellido_paterno
    """)
    return [{
        'id_usuario': r[0],
        'nombre_completo': ' '.join(x for x in r[1:4] if x),
        'puesto': r[4] or '',
    } for r in cursor.fetchall()]

# Correo corporativo que sale impreso en el formato F-CECSA-TI-03. Es fijo
# por decision del area: no se toma del usuario. Para cambiarlo, es aqui.
CORREO_CORPORATIVO_TI = 'auxiliar.ti@cecsa.mx'

def _sin_no_aplica(valor):
    """Los campos opcionales del formato se dejan en blanco, no con un 'N/A'
    escrito: en el papel una casilla vacia ya significa que no aplica."""
    if not valor:
        return ''
    return '' if valor.strip().upper().replace('.', '') in ('NA', 'N/A') else valor

def _datos_solicitante(cursor, fk_ticket, fk_usuario_solicitante):
    """Bloque SOLICITANTE del formato. Si el respaldo nace de un ticket manda
    quien lo levanto; si es independiente, el usuario elegido en el modal."""
    id_usuario = None
    area_ticket = None
    if fk_ticket:
        cursor.execute("SELECT fk_usuario, area FROM ticket_usuario WHERE id_ticket = %s", [fk_ticket])
        fila = cursor.fetchone()
        if fila:
            id_usuario, area_ticket = fila
    if not id_usuario:
        id_usuario = fk_usuario_solicitante
    if not id_usuario:
        return {}
    cursor.execute("""
        SELECT u.nombre, u.apellido_paterno, u.apellido_materno, u.email, u.telefono,
               u.area, p.nombre_puesto
        FROM usuarios u
        LEFT JOIN cat_puestos p ON p.id_puesto = u.fk_puesto
        WHERE u.id_usuario = %s
    """, [id_usuario])
    fila = cursor.fetchone()
    if not fila:
        return {}
    return {
        'nombre': ' '.join(x for x in fila[0:3] if x),
        'correo': CORREO_CORPORATIVO_TI,
        'extension': fila[4] or '',
        'lugar': area_ticket or fila[5] or '',
        'cargo': fila[6] or '',
    }

COLUMNAS_IMAGEN = ('imagen_1', 'imagen_2', 'imagen_3', 'imagen_4')


@login_requerido
def mantenimiento_imagen(request, id_mantenimiento, n):
    from django.http import HttpResponse, Http404
    col = f'imagen_{n}'
    if col not in COLUMNAS_IMAGEN:
        raise Http404
    with connection.cursor() as cursor:
        cursor.execute(f"""
            SELECT {col}, fk_equipo FROM atencion_mantenimiento_independiente
            WHERE id_mantenimiento = %s
        """, [id_mantenimiento])
        row = cursor.fetchone()
    if not row or row[0] is None:
        raise Http404
    if not _puede_ver_servicio_independiente(request, row[1]):
        raise Http404
    datos = bytes(row[0])
    return HttpResponse(datos, content_type=_tipo_imagen(datos))


def _urls_evidencia(cursor, tabla, campo_id, id_registro, nombre_ruta, orden=''):
    from django.urls import reverse
    cursor.execute(f"""
        SELECT imagen_1 IS NOT NULL, imagen_2 IS NOT NULL,
               imagen_3 IS NOT NULL, imagen_4 IS NOT NULL
        FROM {tabla} WHERE {campo_id} = %s {orden}
    """, [id_registro])
    row = cursor.fetchone()
    if not row:
        return []
    return [reverse(nombre_ruta, args=[id_registro, n])
            for n, tiene in enumerate(row, start=1) if tiene]


CAMPOS_MANTENIMIENTO = (
    ('fk_equipo',       'Equipo'),
    ('lugar_actividad', 'Lugar de Actividad'),
    ('descripcion',     'Descripción de lo realizado'),
    ('diagnostico',     'Diagnóstico'),
    ('solucion',        'Solución'),
    ('observaciones',   'Observaciones'),
    ('firma_ti_json',   'Tu firma'),
)

CAMPOS_PIEZA_HALLAZGO = (
    ('hallazgo_descripcion', 'Descripción de la pieza', 200),
    ('hallazgo_marca',       'Marca de la pieza',       100),
    ('hallazgo_modelo',      'Modelo de la pieza',      100),
    ('hallazgo_serie',       'N° de Serie de la pieza', 100),
)

CAMPOS_PIEZA = (('descripcion', 200), ('marca', 100), ('modelo', 100), ('numero_serie', 100))

MSG_PIEZA_INCOMPLETA = ('Cada pieza debe llevar cantidad, descripción, marca, '
                        'modelo y número de serie.')


def _normalizar_piezas(piezas):
    """Limpia la lista de piezas que llega del formulario y devuelve las que
    sirven junto al número de las que quedaron a medias. Una fila que se agregó
    y nunca se llenó se descarta sin más; una a medio capturar se cuenta como
    incompleta, porque el reporte que después firma el usuario no puede salir
    con una pieza sin identificar."""
    validas, incompletas = [], 0
    if not isinstance(piezas, list):
        return validas, 1
    for pieza in piezas:
        if not isinstance(pieza, dict):
            incompletas += 1
            continue
        valores = {campo: str(pieza.get(campo) or '').strip()[:tope]
                   for campo, tope in CAMPOS_PIEZA}
        if not any(valores.values()):
            continue
        try:
            cantidad = int(pieza.get('cantidad') or 0)
        except (TypeError, ValueError):
            cantidad = 0
        if cantidad < 1 or not all(valores.values()):
            incompletas += 1
            continue
        valores['cantidad'] = cantidad
        validas.append(valores)
    return validas, incompletas


@login_requerido
@rol_requerido('ti1')
@nivel_requerido('crear')
def servicio_mantenimiento_guardar(request):
    if request.method != 'POST':
        return redirect('mantenimientos_lista')
    fk_equipo        = request.POST.get('fk_equipo', '').strip() or None
    fk_nombre_equipo = request.POST.get('fk_nombre_equipo', '').strip() or None
    lugar_actividad  = request.POST.get('lugar_actividad', '').strip() or None
    descripcion      = _texto(request, 'descripcion', 500)
    diagnostico      = _texto(request, 'diagnostico', 1000)
    solucion         = _texto(request, 'solucion', 1000)
    observaciones    = _texto(request, 'observaciones', 500) or None
    firma_ti_json    = request.POST.get('firma_ti_json', '').strip()
    hallazgo         = _texto(request, 'hallazgo_pieza_pendiente', 500) or None
    pieza_hallazgo   = {campo: _texto(request, campo, tope)
                        for campo, _, tope in CAMPOS_PIEZA_HALLAZGO}
    capturados = {
        'fk_equipo': fk_equipo, 'lugar_actividad': lugar_actividad,
        'descripcion': descripcion, 'diagnostico': diagnostico, 'solucion': solucion,
        'observaciones': observaciones, 'firma_ti_json': firma_ti_json,
    }
    faltantes = [etiqueta for campo, etiqueta in CAMPOS_MANTENIMIENTO if not capturados[campo]]
    hay_hallazgo = bool(hallazgo) or any(pieza_hallazgo.values())
    if hay_hallazgo:
        faltantes += [etiqueta for campo, etiqueta, _ in CAMPOS_PIEZA_HALLAZGO
                      if not pieza_hallazgo[campo]]
    if faltantes:
        messages.error(request, 'Faltan campos obligatorios: ' + ', '.join(faltantes) + '.')
        return redirect('mantenimientos_lista')
    if hay_hallazgo and not hallazgo:
        detalle = ' · '.join(pieza_hallazgo[campo] for campo
                             in ('hallazgo_marca', 'hallazgo_modelo', 'hallazgo_serie'))
        hallazgo = f"{pieza_hallazgo['hallazgo_descripcion']} ({detalle})"[:500]
    fotos = []
    for i in range(1, 5):
        datos, error = _leer_foto(request.FILES.get(f'imagen_{i}'))
        if error:
            messages.error(request, error)
            return redirect('mantenimientos_lista')
        fotos.append(datos)
    usuario_ti_id = request.session.get('usuario_id')
    with connection.cursor() as cursor:
        firma_obj = _firma_obj(cursor, usuario_ti_id, firma_ti_json)
        destinatario = _equipo_usuario_asignado_id(cursor, fk_equipo)
        estatus = 'PTI' if destinatario else 'FIN'
        fk_cambio_generado = None
        if hallazgo:
            fk_cambio_generado = _guardar_cambio_pieza(
                cursor, None, usuario_ti_id, fk_equipo, fk_nombre_equipo, date_type.today(),
                'HALLAZGO_MANTENIMIENTO',
                piezas_danadas=[{
                    'descripcion': pieza_hallazgo['hallazgo_descripcion'],
                    'marca': pieza_hallazgo['hallazgo_marca'],
                    'modelo': pieza_hallazgo['hallazgo_modelo'],
                    'numero_serie': pieza_hallazgo['hallazgo_serie'],
                }], piezas_nuevas=[], estatus_inicial='ABIERTO')
        cursor.execute("""
            INSERT INTO atencion_mantenimiento_independiente
              (fk_usuario_ti, fk_equipo, fk_nombre_equipo, lugar_actividad, descripcion, observaciones,
               hallazgo_pieza_pendiente, fk_cambio_generado, firma_ti, estatus_firmas,
               fecha_creacion, fecha_cierre, imagen_1, imagen_2, imagen_3, imagen_4,
               diagnostico, solucion)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id_mantenimiento
        """, [usuario_ti_id, fk_equipo, fk_nombre_equipo, lugar_actividad, descripcion, observaciones,
              hallazgo, fk_cambio_generado, json_lib.dumps(firma_obj), estatus, datetime.now(),
              datetime.now() if estatus == 'FIN' else None,
              fotos[0], fotos[1], fotos[2], fotos[3], diagnostico, solucion])
        id_mant = cursor.fetchone()[0]
        _registrar_actividad(cursor, f'Mantenimiento independiente — {fk_nombre_equipo or "Equipo"}',
                              descripcion, date_type.today(), observaciones, usuario_ti_id,
                              'MANTENIMIENTO', id_mant)
        if destinatario:
            _crear_notificacion(cursor, destinatario, id_mant, 'SERVICIO_PENDIENTE',
                                 f'Se registró un Mantenimiento a tu equipo {fk_nombre_equipo or ""} — pendiente tu firma.')
    messages.success(request, 'Mantenimiento registrado correctamente.')
    return redirect('mantenimientos_lista')

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('crear')
def servicio_respaldo_guardar(request):
    if request.method != 'POST':
        return redirect('respaldos_lista')
    fk_equipo        = request.POST.get('fk_equipo', '').strip() or None
    fk_nombre_equipo = request.POST.get('fk_nombre_equipo', '').strip() or None
    tipo_solicitud   = request.POST.get('tipo_solicitud', '').strip()
    firma_ti_json    = request.POST.get('firma_ti_json', '').strip()
    ruta             = request.POST.get('ruta_unidad_compartida', '').strip()
    archivos         = request.POST.get('archivos_respaldar', '').strip()
    sistema_operativo = request.POST.get('sistema_operativo', '').strip()
    tipo_backup      = request.POST.get('tipo_backup', '').strip()
    total_gb         = request.POST.get('total_gb_respaldar', '').strip()
    periodicidad     = request.POST.get('periodicidad', '').strip()
    nivel_backup     = request.POST.get('nivel_backup', '').strip()
    agenda           = request.POST.get('agenda', '').strip()
    horario          = request.POST.get('horario', '').strip()
    if not all([fk_equipo, tipo_solicitud, firma_ti_json, ruta, archivos, sistema_operativo,
                tipo_backup, total_gb, periodicidad, nivel_backup, agenda, horario]):
        messages.error(request, 'Faltan campos obligatorios para registrar el respaldo.')
        return redirect('respaldos_lista')
    usuario_ti_id = request.session.get('usuario_id')
    with connection.cursor() as cursor:
        firma_obj = _firma_obj(cursor, usuario_ti_id, firma_ti_json)
        destinatario = _equipo_usuario_asignado_id(cursor, fk_equipo)
        estatus = 'PTI' if destinatario else 'FIN'
        cursor.execute("""
            INSERT INTO atencion_respaldo
              (fk_ticket, fk_usuario_ti, fk_equipo, fk_nombre_equipo, tipo_solicitud,
               tipo_fuente_datos, ruta_unidad_compartida, archivos_respaldar,
               nombre_servidor, sistema_operativo, ip_servidor, tipo_backup,
               observaciones_politica, total_gb_respaldar, total_gb_crecimiento,
               periodicidad, nivel_backup, agenda, horario, retencion_dias,
               firma_ti, estatus_firmas, fecha_creacion, fecha_cierre,
               fk_usuario_solicitante)
            VALUES (NULL, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id_respaldo
        """, [
            usuario_ti_id, fk_equipo, fk_nombre_equipo, tipo_solicitud,
            request.POST.get('tipo_fuente_datos', '').strip() or None,
            request.POST.get('ruta_unidad_compartida', '').strip() or None,
            request.POST.get('archivos_respaldar', '').strip() or None,
            fk_nombre_equipo,
            request.POST.get('sistema_operativo', '').strip() or None,
            request.POST.get('ip_servidor', '').strip() or None,
            request.POST.get('tipo_backup', '').strip() or None,
            request.POST.get('observaciones_politica', '').strip() or None,
            request.POST.get('total_gb_respaldar', '').strip() or None,
            request.POST.get('total_gb_crecimiento', '').strip() or None,
            request.POST.get('periodicidad', '').strip() or None,
            request.POST.get('nivel_backup', '').strip() or None,
            request.POST.get('agenda', '').strip() or None,
            request.POST.get('horario', '').strip() or None,
            request.POST.get('retencion_dias', '').strip() or None,
            json_lib.dumps(firma_obj), estatus, datetime.now(),
            datetime.now() if estatus == 'FIN' else None,
            request.POST.get('fk_usuario_solicitante', '').strip() or None,
        ])
        id_resp = cursor.fetchone()[0]
        _registrar_actividad(cursor, f'Respaldo independiente — {fk_nombre_equipo or "Equipo"}',
                              request.POST.get('tipo_fuente_datos', ''), date_type.today(), None,
                              usuario_ti_id, 'RESPALDO', id_resp)
        if destinatario:
            _crear_notificacion(cursor, destinatario, id_resp, 'SERVICIO_PENDIENTE',
                                 f'Se registró un Respaldo a tu equipo {fk_nombre_equipo or ""} — pendiente tu firma.')
    messages.success(request, 'Respaldo registrado correctamente.')
    return redirect('respaldos_lista')

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('crear')
def servicio_cambio_pieza_guardar(request):
    if request.method != 'POST':
        return redirect('cambios_pieza_lista')
    fk_equipo         = request.POST.get('fk_equipo', '').strip() or None
    fk_nombre_equipo  = request.POST.get('fk_nombre_equipo', '').strip() or None
    fecha_cambio_str  = request.POST.get('fecha_cambio', '').strip()
    firma_ti_json     = request.POST.get('firma_ti_json', '').strip()
    try:
        piezas_danadas = json_lib.loads(request.POST.get('piezas_danadas_json', '[]'))
        piezas_nuevas  = json_lib.loads(request.POST.get('piezas_nuevas_json', '[]'))
    except (json_lib.JSONDecodeError, TypeError):
        piezas_danadas, piezas_nuevas = [], []
    danadas, incompletas_danadas = _normalizar_piezas(piezas_danadas)
    nuevas, incompletas_nuevas = _normalizar_piezas(piezas_nuevas)
    if incompletas_danadas or incompletas_nuevas:
        messages.error(request, MSG_PIEZA_INCOMPLETA)
        return redirect('cambios_pieza_lista')
    if not fk_equipo or not fecha_cambio_str or not firma_ti_json or (not danadas and not nuevas):
        messages.error(request, 'El equipo, la fecha, tu firma y al menos una pieza son obligatorios.')
        return redirect('cambios_pieza_lista')
    try:
        fecha_cambio = datetime.strptime(fecha_cambio_str, '%Y-%m-%d').date()
    except ValueError:
        messages.error(request, 'La fecha del cambio no es válida.')
        return redirect('cambios_pieza_lista')
    usuario_ti_id = request.session.get('usuario_id')
    with connection.cursor() as cursor:
        firma_obj = _firma_obj(cursor, usuario_ti_id, firma_ti_json)
        destinatario = _equipo_usuario_asignado_id(cursor, fk_equipo)
        estatus = 'PTI' if destinatario else 'FIN'
        id_cambio = _guardar_cambio_pieza(cursor, None, usuario_ti_id, fk_equipo, fk_nombre_equipo,
                                           fecha_cambio, 'INDEPENDIENTE', danadas, nuevas,
                                           firma_obj, estatus_inicial=estatus)
        if estatus == 'FIN':
            cursor.execute("UPDATE atencion_cambio_pieza SET fecha_cierre=%s WHERE id_cambio=%s",
                           [datetime.now(), id_cambio])
        _registrar_actividad(cursor, f'Cambio de Pieza independiente — {fk_nombre_equipo or "Equipo"}',
                              None, fecha_cambio, None, usuario_ti_id, 'CAMBIO_PIEZA', id_cambio)
        if destinatario:
            _crear_notificacion(cursor, destinatario, id_cambio, 'SERVICIO_PENDIENTE',
                                 f'Se registró un Cambio de Pieza a tu equipo {fk_nombre_equipo or ""} — pendiente tu firma.')
    messages.success(request, 'Cambio de Pieza registrado correctamente.')
    return redirect('cambios_pieza_lista')

# --- Historial de mi Equipo de Cómputo (Usuario) ---

_TABLA_SERVICIO = {
    'mantenimiento': ('atencion_mantenimiento_independiente', 'id_mantenimiento', 'estatus_firmas'),
    'respaldo':       ('atencion_respaldo', 'id_respaldo', 'estatus_firmas'),
    'cambio_pieza':   ('atencion_cambio_pieza', 'id_cambio', 'estatus'),
}
_ETIQUETA_SERVICIO = {'mantenimiento': 'Mantenimiento', 'respaldo': 'Respaldo', 'cambio_pieza': 'Cambio de Pieza'}

def _registros_mi_equipo(usuario_id):
    """Servicios de los equipos que resguarda el usuario, lo mas reciente
    primero. `firmable_aqui` distingue los que se firman en esta pantalla de
    los que nacieron de un ticket y se firman alla."""
    registros = []
    with connection.cursor() as cursor:
        equipos = _equipos_de_usuario(cursor, usuario_id)
        ids_equipo = [e[0] for e in equipos]
        if ids_equipo:
            cursor.execute("""
                SELECT fk_ticket, fk_nombre_equipo, diagnostico, estatus_firmas, fecha_creacion_atencion
                FROM seguimiento_ticket WHERE es_mantenimiento = TRUE AND fk_equipo = ANY(%s)
            """, [ids_equipo])
            for fk_ticket, equipo, resumen, estatus, fecha in cursor.fetchall():
                registros.append({'tipo': 'mantenimiento', 'id': fk_ticket, 'equipo': equipo, 'resumen': resumen,
                                   'estatus': estatus, 'fecha': fecha, 'firmable_aqui': False, 'fk_ticket': fk_ticket})
            cursor.execute("""
                SELECT id_mantenimiento, fk_nombre_equipo, descripcion, estatus_firmas, fecha_creacion
                FROM atencion_mantenimiento_independiente WHERE fk_equipo = ANY(%s)
            """, [ids_equipo])
            for id_m, equipo, resumen, estatus, fecha in cursor.fetchall():
                registros.append({'tipo': 'mantenimiento', 'id': id_m, 'equipo': equipo, 'resumen': resumen,
                                   'estatus': estatus, 'fecha': fecha, 'firmable_aqui': True, 'fk_ticket': None})
            cursor.execute("""
                SELECT id_respaldo, fk_nombre_equipo, tipo_fuente_datos, estatus_firmas, fecha_creacion, fk_ticket
                FROM atencion_respaldo WHERE fk_equipo = ANY(%s)
            """, [ids_equipo])
            for id_r, equipo, resumen, estatus, fecha, fk_ticket in cursor.fetchall():
                registros.append({'tipo': 'respaldo', 'id': id_r, 'equipo': equipo,
                                   'resumen': resumen or 'Respaldo de información', 'estatus': estatus,
                                   'fecha': fecha, 'firmable_aqui': fk_ticket is None, 'fk_ticket': fk_ticket})
            cursor.execute("""
                SELECT id_cambio, fk_nombre_equipo, estatus, fecha_creacion, fk_ticket
                FROM atencion_cambio_pieza WHERE fk_equipo = ANY(%s) AND estatus != 'ABIERTO'
            """, [ids_equipo])
            for id_c, equipo, estatus, fecha, fk_ticket in cursor.fetchall():
                registros.append({'tipo': 'cambio_pieza', 'id': id_c, 'equipo': equipo, 'resumen': 'Cambio de pieza',
                                   'estatus': estatus, 'fecha': fecha, 'firmable_aqui': fk_ticket is None,
                                   'fk_ticket': fk_ticket})
        registros.sort(key=lambda r: r['fecha'] or datetime.min, reverse=True)
    return registros, not ids_equipo


@login_requerido
@nivel_requerido('consultar')
def historial_mi_equipo(request):
    registros, sin_equipos = _registros_mi_equipo(request.session.get('usuario_id'))
    return render(request, 'servicios/historial_equipo.html', {
        'registros': registros,
        'sin_equipos': sin_equipos,
    })


@login_requerido
@nivel_requerido('consultar')
def historial_mi_equipo_actualizacion(request):
    registros, sin_equipos = _registros_mi_equipo(request.session.get('usuario_id'))
    return _respuesta_filas(request, 'servicios/_filas_mi_equipo.html', {
        'registros': registros,
        'sin_equipos': sin_equipos,
    })

@login_requerido
@nivel_requerido('consultar')
@propietario_requerido(_ve_servicio)
def historial_mi_equipo_datos(request, tipo, id_registro):
    tabla, campo_id, campo_estatus = _TABLA_SERVICIO[tipo]
    with connection.cursor() as cursor:
        if tipo == 'mantenimiento':
            cursor.execute(f"""
                SELECT descripcion, observaciones, hallazgo_pieza_pendiente, fk_nombre_equipo,
                       {campo_estatus}, diagnostico, solucion
                FROM {tabla} WHERE {campo_id} = %s
            """, [id_registro])
            row = cursor.fetchone()
            if not row:
                return JsonResponse({'error': 'No encontrado'}, status=404)
            data = {'descripcion': row[0], 'observaciones': row[1], 'hallazgo': row[2],
                    'equipo': row[3], 'estatus': row[4],
                    'diagnostico': row[5], 'solucion': row[6],
                    'evidencias': _urls_evidencia(cursor, tabla, campo_id, id_registro,
                                                  'mantenimiento_imagen')}
        elif tipo == 'respaldo':
            cursor.execute(f"""
                SELECT tipo_solicitud, tipo_fuente_datos, archivos_respaldar, fk_nombre_equipo, {campo_estatus}
                FROM {tabla} WHERE {campo_id} = %s
            """, [id_registro])
            row = cursor.fetchone()
            if not row:
                return JsonResponse({'error': 'No encontrado'}, status=404)
            data = {'tipo_solicitud': row[0], 'tipo_fuente_datos': row[1], 'archivos': row[2],
                    'equipo': row[3], 'estatus': row[4]}
        else:
            cursor.execute(f"SELECT fk_nombre_equipo, {campo_estatus} FROM {tabla} WHERE {campo_id} = %s", [id_registro])
            row = cursor.fetchone()
            if not row:
                return JsonResponse({'error': 'No encontrado'}, status=404)
            danadas, nuevas = _piezas_del_cambio(cursor, id_registro)
            data = {'equipo': row[0], 'estatus': row[1], 'danadas': danadas, 'nuevas': nuevas}
    return JsonResponse(data)

@login_requerido
@nivel_requerido('modificar')
def historial_mi_equipo_firmar(request, tipo, id_registro):
    if request.method != 'POST':
        return redirect('historial_mi_equipo')
    if tipo not in _TABLA_SERVICIO:
        messages.error(request, 'Tipo inválido.')
        return redirect('historial_mi_equipo')
    firma_json = request.POST.get('firma_usuario_json', '').strip()
    if not firma_json:
        messages.error(request, 'Debes dibujar tu firma para dar conformidad.')
        return redirect('historial_mi_equipo')
    usuario_id = request.session.get('usuario_id')
    tabla, campo_id, campo_estatus = _TABLA_SERVICIO[tipo]
    filtro_ticket = '' if tipo == 'mantenimiento' else 'AND fk_ticket IS NULL'
    with connection.cursor() as cursor:
        # el registro debe pertenecer a un equipo que sí está asignado a este usuario
        cursor.execute(f"SELECT fk_equipo FROM {tabla} WHERE {campo_id} = %s {filtro_ticket}", [id_registro])
        fila = cursor.fetchone()
        if not fila or _equipo_usuario_asignado_id(cursor, fila[0]) != usuario_id:
            messages.error(request, 'No puedes firmar un registro que no es de tu equipo.')
            return redirect('historial_mi_equipo')
        firma_obj = _firma_obj(cursor, usuario_id, firma_json)
        cursor.execute(f"""
            UPDATE {tabla} SET firma_usuario=%s, {campo_estatus}='FIN', fecha_cierre=%s
            WHERE {campo_id}=%s AND {campo_estatus}='PTI' {filtro_ticket}
            RETURNING fk_usuario_ti, fk_nombre_equipo
        """, [json_lib.dumps(firma_obj), datetime.now(), id_registro])
        row = cursor.fetchone()
        if not row:
            messages.error(request, 'No se pudo firmar (no está listo para tu firma).')
            return redirect('historial_mi_equipo')
        fk_usuario_ti, nombre_equipo = row
        etiqueta = _ETIQUETA_SERVICIO[tipo]
        _registrar_actividad(cursor, f'{etiqueta} — {nombre_equipo or "Equipo"} (conformidad)', None,
                              date_type.today(), None, fk_usuario_ti, tipo.upper(), id_registro)
        if fk_usuario_ti:
            _crear_notificacion(cursor, fk_usuario_ti, id_registro, 'FINALIZADO',
                                 f'El usuario firmó de conformidad el {etiqueta} de {nombre_equipo or "su equipo"}.')
    messages.success(request, 'Firmaste de conformidad correctamente.')
    return redirect('historial_mi_equipo')

# --- Refaccionamientos Pendientes (T.I): cambios de pieza abiertos desde un hallazgo ---

def _registros_mantenimientos():
    """Todos los mantenimientos de todos los equipos: los que nacieron de un
    ticket (seguimiento_ticket.es_mantenimiento) y los independientes."""
    registros = []
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT s.fk_ticket, s.fk_nombre_equipo, s.diagnostico, s.estatus_firmas, s.fecha_creacion_atencion,
                   ti.nombre, ti.apellido_paterno, ti.apellido_materno
            FROM seguimiento_ticket s
            LEFT JOIN usuarios ti ON ti.id_usuario = s.fk_usuario_ti
            WHERE s.es_mantenimiento = TRUE
        """)
        for fk_ticket, equipo, resumen, estatus, fecha, *tec in cursor.fetchall():
            registros.append({'origen': 'ticket', 'id': fk_ticket, 'equipo': equipo, 'resumen': resumen,
                               'estatus': estatus, 'fecha': fecha, 'tecnico': ' '.join(p for p in tec if p)})
        cursor.execute("""
            SELECT m.id_mantenimiento, m.fk_nombre_equipo, m.descripcion, m.estatus_firmas, m.fecha_creacion,
                   ti.nombre, ti.apellido_paterno, ti.apellido_materno
            FROM atencion_mantenimiento_independiente m
            LEFT JOIN usuarios ti ON ti.id_usuario = m.fk_usuario_ti
        """)
        for id_m, equipo, resumen, estatus, fecha, *tec in cursor.fetchall():
            registros.append({'origen': 'independiente', 'id': id_m, 'equipo': equipo, 'resumen': resumen,
                               'estatus': estatus, 'fecha': fecha, 'tecnico': ' '.join(p for p in tec if p)})
    registros.sort(key=lambda r: r['fecha'] or datetime.min, reverse=True)
    return registros


@login_requerido
@rol_requerido('ti1')
@nivel_requerido('consultar')
def mantenimientos_lista(request):
    with connection.cursor() as cursor:
        equipos = _equipos_activos(cursor)
    return render(request, 'servicios/mantenimientos.html', {
        'registros': _registros_mantenimientos(),
        'equipos': equipos,
    })


@login_requerido
@rol_requerido('ti1')
@nivel_requerido('consultar')
def mantenimientos_actualizacion(request):
    return _respuesta_filas(request, 'servicios/_filas_mantenimientos.html',
                            {'registros': _registros_mantenimientos()})

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('consultar')
def mantenimiento_consultar_datos(request, origen, id_registro):
    with connection.cursor() as cursor:
        if origen == 'ticket':
            cursor.execute("""
                SELECT s.fk_nombre_equipo, s.lugar_actividad, s.diagnostico, s.solucion, s.observacion,
                       ti.nombre, ti.apellido_paterno, ti.apellido_materno
                FROM seguimiento_ticket s
                LEFT JOIN usuarios ti ON ti.id_usuario = s.fk_usuario_ti
                WHERE s.fk_ticket = %s
                ORDER BY s.numero_atencion DESC
                LIMIT 1
            """, [id_registro])
            row = cursor.fetchone()
            if not row:
                return JsonResponse({'error': 'No encontrado'}, status=404)
            return JsonResponse({
                'equipo': row[0], 'lugar_actividad': row[1],
                'diagnostico': row[2], 'solucion': row[3], 'observacion': row[4],
                'tecnico': ' '.join(p for p in row[5:8] if p),
                'evidencias': _urls_evidencia(
                    cursor, 'seguimiento_ticket', 'fk_ticket', id_registro,
                    'atencion_imagen', 'ORDER BY numero_atencion DESC LIMIT 1'),
            })
        cursor.execute("""
            SELECT m.fk_nombre_equipo, m.lugar_actividad, m.descripcion, m.observaciones,
                   m.hallazgo_pieza_pendiente, ti.nombre, ti.apellido_paterno, ti.apellido_materno,
                   m.diagnostico, m.solucion
            FROM atencion_mantenimiento_independiente m
            LEFT JOIN usuarios ti ON ti.id_usuario = m.fk_usuario_ti
            WHERE m.id_mantenimiento = %s
        """, [id_registro])
        row = cursor.fetchone()
        if not row:
            return JsonResponse({'error': 'No encontrado'}, status=404)
        return JsonResponse({
            'equipo': row[0], 'lugar_actividad': row[1],
            'descripcion': row[2], 'observaciones': row[3], 'hallazgo': row[4],
            'diagnostico': row[8], 'solucion': row[9],
            'tecnico': ' '.join(p for p in row[5:8] if p),
            'evidencias': _urls_evidencia(
                cursor, 'atencion_mantenimiento_independiente', 'id_mantenimiento',
                id_registro, 'mantenimiento_imagen'),
        })

def _registros_respaldos():
    """Todos los respaldos de todos los equipos (de ticket o independientes:
    ambos viven en la misma tabla, fk_ticket queda NULL en los independientes)."""
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT r.id_respaldo, r.fk_ticket, r.fk_nombre_equipo, r.tipo_solicitud,
                   r.tipo_fuente_datos, r.estatus_firmas, r.fecha_creacion,
                   ti.nombre, ti.apellido_paterno, ti.apellido_materno
            FROM atencion_respaldo r
            LEFT JOIN usuarios ti ON ti.id_usuario = r.fk_usuario_ti
            ORDER BY r.fecha_creacion DESC
        """)
        registros = [{
            'id': r[0], 'fk_ticket': r[1], 'equipo': r[2], 'tipo_solicitud': r[3],
            'resumen': r[4] or 'Respaldo de información', 'estatus': r[5], 'fecha': r[6],
            'tecnico': ' '.join(p for p in r[7:10] if p),
        } for r in cursor.fetchall()]
    return registros


@login_requerido
@rol_requerido('ti1')
@nivel_requerido('consultar')
def respaldos_lista(request):
    with connection.cursor() as cursor:
        equipos = _equipos_activos(cursor)
        usuarios = _usuarios_activos(cursor)
    return render(request, 'servicios/respaldos.html', {
        'registros': _registros_respaldos(),
        'equipos': equipos,
        'usuarios': usuarios,
    })


@login_requerido
@rol_requerido('ti1')
@nivel_requerido('consultar')
def respaldos_actualizacion(request):
    return _respuesta_filas(request, 'servicios/_filas_respaldos.html',
                            {'registros': _registros_respaldos()})

def _registros_cambios_pieza():
    """Todos los cambios de pieza de todos los equipos — incluye los que
    quedaron ABIERTOS por un hallazgo de mantenimiento, pendientes de refacción."""
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT c.id_cambio, c.fk_ticket, c.fk_nombre_equipo, c.origen, c.estatus, c.fecha_creacion,
                   ti.nombre, ti.apellido_paterno, ti.apellido_materno
            FROM atencion_cambio_pieza c
            LEFT JOIN usuarios ti ON ti.id_usuario = c.fk_usuario_ti
            ORDER BY c.fecha_creacion DESC
        """)
        registros = [{
            'id': r[0], 'fk_ticket': r[1], 'equipo': r[2], 'origen': r[3], 'estatus': r[4], 'fecha': r[5],
            'tecnico': ' '.join(p for p in r[6:9] if p),
        } for r in cursor.fetchall()]
    return registros


@login_requerido
@rol_requerido('ti1')
@nivel_requerido('consultar')
def cambios_pieza_lista(request):
    with connection.cursor() as cursor:
        equipos = _equipos_activos(cursor)
    return render(request, 'servicios/cambios_pieza.html', {
        'registros': _registros_cambios_pieza(),
        'equipos': equipos,
    })


@login_requerido
@rol_requerido('ti1')
@nivel_requerido('consultar')
def cambios_pieza_actualizacion(request):
    return _respuesta_filas(request, 'servicios/_filas_cambios_pieza.html',
                            {'registros': _registros_cambios_pieza()})

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('consultar')
def respaldo_datos(request, id_respaldo):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT fk_ticket, fk_nombre_equipo, estatus_firmas, tipo_solicitud, tipo_fuente_datos,
                   ruta_unidad_compartida, archivos_respaldar, nombre_servidor, sistema_operativo,
                   ip_servidor, tipo_backup, observaciones_politica, total_gb_respaldar,
                   total_gb_crecimiento, periodicidad, nivel_backup, agenda, horario, retencion_dias
            FROM atencion_respaldo WHERE id_respaldo = %s
        """, [id_respaldo])
        row = cursor.fetchone()
        if not row:
            return JsonResponse({'error': 'No encontrado'}, status=404)
    return JsonResponse({
        'fk_ticket': row[0], 'equipo': row[1], 'estatus': row[2],
        'tipo_solicitud': row[3], 'tipo_fuente_datos': row[4], 'ruta_unidad_compartida': row[5],
        'archivos_respaldar': row[6], 'nombre_servidor': row[7], 'sistema_operativo': row[8],
        'ip_servidor': row[9], 'tipo_backup': row[10], 'observaciones_politica': row[11],
        'total_gb_respaldar': row[12], 'total_gb_crecimiento': row[13], 'periodicidad': row[14],
        'nivel_backup': row[15], 'agenda': row[16], 'horario': row[17], 'retencion_dias': row[18],
    })

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('modificar')
def respaldo_completar(request, id_respaldo):
    if request.method != 'POST':
        return redirect('respaldos_lista')
    tipo_solicitud   = request.POST.get('tipo_solicitud', '').strip()
    firma_ti_json    = request.POST.get('firma_ti_json', '').strip()
    ruta             = request.POST.get('ruta_unidad_compartida', '').strip()
    archivos         = request.POST.get('archivos_respaldar', '').strip()
    nombre_servidor  = request.POST.get('nombre_servidor', '').strip()
    sistema_operativo = request.POST.get('sistema_operativo', '').strip()
    tipo_backup      = request.POST.get('tipo_backup', '').strip()
    total_gb         = request.POST.get('total_gb_respaldar', '').strip()
    horario          = request.POST.get('horario', '').strip()
    periodicidad     = request.POST.get('periodicidad', '').strip()
    nivel_backup     = request.POST.get('nivel_backup', '').strip()
    agenda           = request.POST.get('agenda', '').strip()
    if not all([tipo_solicitud, ruta, archivos, nombre_servidor,
                sistema_operativo, tipo_backup, total_gb, horario,
                periodicidad, nivel_backup, agenda]):
        messages.error(request, 'Faltan campos obligatorios para completar el respaldo.')
        return redirect('respaldos_lista')
    usuario_ti_id = request.session.get('usuario_id')
    with connection.cursor() as cursor:
        cursor.execute("SELECT fk_equipo, fk_nombre_equipo, estatus_firmas, fk_ticket FROM atencion_respaldo WHERE id_respaldo = %s", [id_respaldo])
        row = cursor.fetchone()
        if not row or row[2] != 'ABIERTO':
            messages.error(request, 'Este respaldo ya no está pendiente.')
            return redirect('respaldos_lista')
        fk_equipo, fk_nombre_equipo, _, fk_ticket = row
        destinatario = None
        if firma_ti_json:
            firma_obj = _firma_obj(cursor, usuario_ti_id, firma_ti_json)
            destinatario = _equipo_usuario_asignado_id(cursor, fk_equipo)
            estatus = 'PTI' if destinatario else 'FIN'
            firma_val = json_lib.dumps(firma_obj)
            fecha_cierre_val = datetime.now() if estatus == 'FIN' else None
        else:
            estatus = 'ABIERTO'
            firma_val = None
            fecha_cierre_val = None
        cursor.execute("""
            UPDATE atencion_respaldo SET
              tipo_solicitud=%s, tipo_fuente_datos=%s, ruta_unidad_compartida=%s, archivos_respaldar=%s,
              nombre_servidor=%s, sistema_operativo=%s, ip_servidor=%s, tipo_backup=%s,
              observaciones_politica=%s, total_gb_respaldar=%s, total_gb_crecimiento=%s,
              periodicidad=%s, nivel_backup=%s, agenda=%s, horario=%s, retencion_dias=%s,
              firma_ti=%s, estatus_firmas=%s, fecha_cierre=%s
            WHERE id_respaldo=%s
        """, [
            tipo_solicitud,
            request.POST.get('tipo_fuente_datos', '').strip() or None,
            request.POST.get('ruta_unidad_compartida', '').strip() or None,
            request.POST.get('archivos_respaldar', '').strip() or None,
            request.POST.get('nombre_servidor', '').strip() or None,
            request.POST.get('sistema_operativo', '').strip() or None,
            request.POST.get('ip_servidor', '').strip() or None,
            request.POST.get('tipo_backup', '').strip() or None,
            request.POST.get('observaciones_politica', '').strip() or None,
            request.POST.get('total_gb_respaldar', '').strip() or None,
            request.POST.get('total_gb_crecimiento', '').strip() or None,
            request.POST.get('periodicidad', '').strip() or None,
            request.POST.get('nivel_backup', '').strip() or None,
            request.POST.get('agenda', '').strip() or None,
            request.POST.get('horario', '').strip() or None,
            request.POST.get('retencion_dias', '').strip() or None,
            firma_val, estatus, fecha_cierre_val,
            id_respaldo,
        ])
        if firma_ti_json:
            _registrar_actividad(cursor, f'Respaldo completado — {fk_nombre_equipo or "Equipo"}',
                                  request.POST.get('tipo_fuente_datos', ''), date_type.today(), None,
                                  usuario_ti_id, 'RESPALDO', id_respaldo)
            if destinatario and fk_ticket is None:
                _crear_notificacion(cursor, destinatario, id_respaldo, 'SERVICIO_PENDIENTE',
                                     f'Se completó el Respaldo pendiente de tu equipo {fk_nombre_equipo or ""} — pendiente tu firma.')
            messages.success(request, 'Respaldo completado correctamente.')
        else:
            messages.success(request, 'Respaldo guardado. Puedes firmar más tarde para completarlo.')
    return redirect('respaldos_lista')

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('consultar')
def refaccionamiento_datos(request, id_cambio):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT fk_ticket, fk_nombre_equipo, fecha_cambio, estatus FROM atencion_cambio_pieza WHERE id_cambio = %s
        """, [id_cambio])
        row = cursor.fetchone()
        if not row:
            return JsonResponse({'error': 'No encontrado'}, status=404)
        danadas, nuevas = _piezas_del_cambio(cursor, id_cambio)
    return JsonResponse({
        'fk_ticket': row[0], 'equipo': row[1],
        'fecha_cambio': row[2].strftime('%Y-%m-%d') if row[2] else '',
        'estatus': row[3], 'danadas': danadas, 'nuevas': nuevas,
    })

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('modificar')
def refaccionamiento_completar(request, id_cambio):
    if request.method != 'POST':
        return redirect('cambios_pieza_lista')
    firma_ti_json = request.POST.get('firma_ti_json', '').strip()
    try:
        piezas_danadas = json_lib.loads(request.POST.get('piezas_danadas_json', '[]'))
    except (json_lib.JSONDecodeError, TypeError):
        piezas_danadas = []
    try:
        piezas_nuevas = json_lib.loads(request.POST.get('piezas_nuevas_json', '[]'))
    except (json_lib.JSONDecodeError, TypeError):
        piezas_nuevas = []
    piezas_danadas, incompletas_danadas = _normalizar_piezas(piezas_danadas)
    piezas_nuevas, incompletas_nuevas = _normalizar_piezas(piezas_nuevas)
    if incompletas_danadas or incompletas_nuevas:
        messages.error(request, MSG_PIEZA_INCOMPLETA)
        return redirect('cambios_pieza_lista')
    if not (piezas_danadas or piezas_nuevas):
        messages.error(request, 'Indica al menos una pieza (dañada o nueva) para guardar.')
        return redirect('cambios_pieza_lista')
    usuario_ti_id = request.session.get('usuario_id')
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT fk_equipo, fk_nombre_equipo, estatus, fk_ticket FROM atencion_cambio_pieza WHERE id_cambio = %s", [id_cambio])
        row = cursor.fetchone()
        if not row or row[2] != 'ABIERTO':
            messages.error(request, 'Este refaccionamiento ya no está pendiente.')
            return redirect('cambios_pieza_lista')
        fk_equipo, fk_nombre_equipo, _, fk_ticket = row
        cursor.execute("DELETE FROM atencion_cambio_pieza_detalle WHERE fk_cambio = %s", [id_cambio])
        for tipo, piezas in (('DANADA', piezas_danadas), ('NUEVA', piezas_nuevas)):
            for pieza in piezas:
                cursor.execute("""
                    INSERT INTO atencion_cambio_pieza_detalle (fk_cambio, tipo, cantidad, descripcion, marca, modelo, numero_serie)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                """, [id_cambio, tipo, pieza.get('cantidad') or 1, (pieza.get('descripcion') or '')[:200],
                      (pieza.get('marca') or '')[:100], (pieza.get('modelo') or '')[:100],
                      (pieza.get('numero_serie') or '')[:100]])
        if firma_ti_json:
            firma_obj = _firma_obj(cursor, usuario_ti_id, firma_ti_json)
            destinatario = _equipo_usuario_asignado_id(cursor, fk_equipo)
            estatus = 'PTI' if destinatario else 'FIN'
            cursor.execute("""
                UPDATE atencion_cambio_pieza SET estatus=%s, firma_ti=%s, fecha_cierre=%s WHERE id_cambio=%s
            """, [estatus, json_lib.dumps(firma_obj), datetime.now() if estatus == 'FIN' else None, id_cambio])
            _registrar_actividad(cursor, f'Cambio de Pieza completado — {fk_nombre_equipo or "Equipo"}', None,
                                  date_type.today(), None, usuario_ti_id, 'CAMBIO_PIEZA', id_cambio)
            if destinatario and fk_ticket is None:
                _crear_notificacion(cursor, destinatario, id_cambio, 'SERVICIO_PENDIENTE',
                                     f'Se completó el Cambio de Pieza pendiente de tu equipo {fk_nombre_equipo or ""} — pendiente tu firma.')
            messages.success(request, 'Refaccionamiento completado correctamente.')
        else:
            messages.success(request, 'Piezas guardadas. Puedes firmar más tarde para completar el refaccionamiento.')
    return redirect('cambios_pieza_lista')

# --- Reporte de Actividades (F-CECSA-TI-05): bitácora por rango de fechas ---

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('consultar')
def reporte_actividades_vista(request):
    ctx = {
    }
    return render(request, 'servicios/reporte_actividades.html', ctx)

def _actividades_del_rango(desde, hasta):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT a.actividad, a.descripcion, a.fecha_actividad, a.observaciones,
                   u.nombre, u.apellido_paterno, u.apellido_materno
            FROM reporte_actividades a
            LEFT JOIN usuarios u ON u.id_usuario = a.fk_usuario_ti
            WHERE a.fecha_actividad BETWEEN %s AND %s
            ORDER BY a.fecha_actividad, a.fecha_creacion
        """, [desde, hasta])
        return [{
            'actividad': r[0], 'descripcion': r[1] or '—', 'fecha': r[2].strftime('%d/%b/%Y'),
            'observaciones': r[3] or '—', 'tecnico': ' '.join(p for p in r[4:7] if p) or '—',
        } for r in cursor.fetchall()]

def _config_valor(cursor, clave, default=''):
    cursor.execute("SELECT valor FROM config_general WHERE clave = %s", [clave])
    row = cursor.fetchone()
    return row[0] if row and row[0] else default

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('consultar')
def reporte_actividades_documento(request):
    desde = request.GET.get('desde', '')
    hasta = request.GET.get('hasta', '')
    try:
        f_desde = datetime.strptime(desde, '%Y-%m-%d').date()
        f_hasta = datetime.strptime(hasta, '%Y-%m-%d').date()
    except ValueError:
        messages.error(request, 'Rango de fechas inválido.')
        return redirect('reporte_actividades')
    with connection.cursor() as cursor:
        numero_obra = _config_valor(cursor, 'numero_obra')
        descripcion_obra = _config_valor(cursor, 'descripcion_obra')
    ctx = {
        'desde': desde, 'hasta': hasta,
        'desde_fmt': f_desde.strftime('%d/%b/%Y'), 'hasta_fmt': f_hasta.strftime('%d/%b/%Y'),
        'numero_obra': numero_obra, 'descripcion_obra': descripcion_obra,
        'actividades': _actividades_del_rango(f_desde, f_hasta),
        'niveles': _niveles_sesion(request),
    }
    return render(request, 'servicios/reporte_actividades_doc.html', ctx)

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('exportar')
def reporte_actividades_documento_pdf(request):
    from django.conf import settings
    desde = request.GET.get('desde', '')
    hasta = request.GET.get('hasta', '')
    origen = request.build_absolute_uri('/')
    url = request.build_absolute_uri(f"/reporte-actividades/documento/?desde={desde}&hasta={hasta}")
    cookie_nombre = settings.SESSION_COOKIE_NAME
    cookie_valor = request.COOKIES.get(cookie_nombre)
    try:
        pdf_bytes = _generar_pdf(url, cookie_nombre, cookie_valor, origen)
    except Exception:
        log.exception('fallo al generar el PDF')
        messages.error(request, 'No se pudo generar el PDF, inténtalo de nuevo.')
        return redirect('reporte_actividades')
    from django.http import HttpResponse
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="reporte-actividades-{desde}-a-{hasta}.pdf"'
    response['Cache-Control'] = 'no-store'
    return response

REPORTE_CODIGO = 'F-CECSA-TI-06'
REPORTE_TITULO = 'FORMATO DE REPORTE DE MANTENIMIENTO Y ATENCIÓN A EQUIPOS'
REPORTE_ACCION = 'SE REALIZA MANTENIMIENTO Y/O ATENCIÓN TÉCNICA AL EQUIPO DE COMPUTO'
REPORTE_REVISION = '05 JULIO 2026'

FORMATOS_REPORTE = {
    'mantenimiento': {
        'pestana': 'Reporte de Mantenimiento',
        'archivo': 'reporte-mantenimiento',
        'ruta':    'reporte_mantenimiento',
        'ruta_pdf': 'reporte_mantenimiento_pdf',
    },
    'atencion': {
        'pestana': 'Reporte de Atención',
        'archivo': 'reporte-atencion',
        'ruta':    'reporte_atencion',
        'ruta_pdf': 'reporte_atencion_pdf',
    },
}


def _atencion_para_reporte(cursor, id_ticket, atencion):
    cursor.execute("""
        SELECT s.lugar_actividad, s.fecha_cierre_atencion, s.tipo_ticket,
               s.fk_nombre_equipo, s.diagnostico, s.solucion, s.observacion,
               s.imagen_1 IS NOT NULL, s.imagen_2 IS NOT NULL,
               s.imagen_3 IS NOT NULL, s.imagen_4 IS NOT NULL,
               s.estatus_firmas,
               t.descripcion,
               uc.nombre, uc.apellido_paterno, uc.apellido_materno,
               ti.nombre, ti.apellido_paterno, ti.apellido_materno,
               s.firma_ti, s.es_mantenimiento, s.numero_atencion,
               s.es_respaldo, s.es_cambio_pieza, t.categoria,
               s.firma_usuario, t.fk_equipo
        FROM seguimiento_ticket s
        JOIN ticket_usuario t ON t.id_ticket = s.fk_ticket
        LEFT JOIN usuarios uc ON uc.id_usuario = t.fk_usuario
        LEFT JOIN usuarios ti ON ti.id_usuario = s.fk_usuario_ti
        WHERE s.fk_ticket = %s
          AND (%s IS NULL OR s.numero_atencion = %s)
        ORDER BY (s.estatus_firmas = 'FIN') DESC, s.numero_atencion DESC
        LIMIT 1
    """, [id_ticket, atencion, atencion])
    return cursor.fetchone()


def _firma_guardada(dato):
    """Trazos, nombre e id del firmante de una firma guardada por _firma_obj."""
    if isinstance(dato, str):
        dato = json_lib.loads(dato)
    if not isinstance(dato, dict):
        return [], '', None
    return dato.get('firma') or [], dato.get('nombre') or '', dato.get('usuario_id')


def _puesto_usuario(cursor, usuario_id):
    if not usuario_id:
        return ''
    cursor.execute("""
        SELECT p.nombre_puesto FROM usuarios u
        LEFT JOIN cat_puestos p ON p.id_puesto = u.fk_puesto
        WHERE u.id_usuario = %s
    """, [usuario_id])
    fila = cursor.fetchone()
    return fila[0] if fila and fila[0] else ''


def _nombre_resguardante(cursor, fk_equipo):
    if not fk_equipo:
        return ''
    cursor.execute("""
        SELECT u.nombre, u.apellido_paterno, u.apellido_materno, e.usuario_asignado
        FROM cat_equipos e
        LEFT JOIN usuarios u ON u.id_usuario = e.fk_usuario_asignado
        WHERE e.id_equipo = %s
    """, [fk_equipo])
    fila = cursor.fetchone()
    if not fila:
        return ''
    return _nombre_completo(*fila[:3]) or fila[3] or ''


def _ctx_firmas(cursor, firma_ti, firma_usuario, firmante_por_omision):
    trazos_ti, _, _ = _firma_guardada(firma_ti)
    trazos_usuario, firmante, firmante_id = _firma_guardada(firma_usuario)
    return {
        'firma_ti_json':      json_lib.dumps(trazos_ti),
        'firma_usuario_json': json_lib.dumps(trazos_usuario) if trazos_usuario else '',
        'firmante_nombre':    firmante or firmante_por_omision,
        'firmante_puesto':    _puesto_usuario(cursor, firmante_id),
    }


def _reporte_ticket(request, id_ticket, clave):
    from django.urls import reverse
    if not _puede_ver_atencion(request, id_ticket):
        messages.error(request, 'No tienes permiso para ver este reporte.')
        return redirect('tickets_seguimiento')
    try:
        atencion = int(request.GET['atencion'])
    except (KeyError, ValueError):
        atencion = None
    with connection.cursor() as cursor:
        row = _atencion_para_reporte(cursor, id_ticket, atencion)
        evidencias = _urls_evidencia(
            cursor, 'seguimiento_ticket', 'fk_ticket', id_ticket, 'atencion_imagen',
            'ORDER BY numero_atencion DESC LIMIT 1') if row else []
        resguardante = _nombre_resguardante(cursor, row[26]) if row else ''
        creador = ' '.join(p for p in row[13:16] if p) if row else ''
        firmas = _ctx_firmas(cursor, row[19], row[25], creador) if row else {}
    if not row or row[11] != 'FIN':
        messages.error(request, 'El reporte solo está disponible cuando el ticket ya fue firmado por ambas partes.')
        return redirect('tickets_seguimiento')
    con_servicio = bool(row[20]) or bool(row[22]) or bool(row[23])
    if clave == 'mantenimiento' and not row[20]:
        messages.error(request, 'Este ticket no tiene marcado Mantenimiento, no genera este reporte.')
        return redirect('tickets_seguimiento')
    if clave == 'atencion' and con_servicio:
        messages.error(request, 'Este ticket tiene un reporte de servicio específico; consúltalo desde ahí.')
        return redirect('tickets_seguimiento')
    formato = FORMATOS_REPORTE[clave]
    url_pdf = reverse(formato['ruta_pdf'], args=[id_ticket])
    if atencion is not None:
        url_pdf += f'?atencion={atencion}'
    ctx = {
        'id_ticket': id_ticket,
        'lugar_actividad': row[0],
        'fecha_cierre': row[1],
        'tipo_ticket': row[2],
        'categoria_nombre': _nombre_categoria(row[24]),
        'nombre_equipo': row[3],
        'diagnostico': row[4],
        'solucion': row[5],
        'observacion': row[6],
        'tiene_imagen_1': bool(row[7]),
        'tiene_imagen_2': bool(row[8]),
        'tiene_imagen_3': bool(row[9]),
        'tiene_imagen_4': bool(row[10]),
        'cantidad_imagenes': sum(bool(row[i]) for i in (7, 8, 9, 10)),
        'descripcion_trabajo': row[12],
        'resguardante_nombre': resguardante or creador,
        **firmas,
        'tecnico_nombre': ' '.join(p for p in row[16:19] if p),
        'es_ti': request.session.get('usuario_rol_id') == 'ti1',
        'numero_atencion': row[21] or 1,
        'evidencias': evidencias,
        'reporte_codigo':   REPORTE_CODIGO,
        'reporte_titulo':   REPORTE_TITULO,
        'reporte_revision': REPORTE_REVISION,
        'reporte_accion':   REPORTE_ACCION,
        'reporte_pestana': formato['pestana'],
        'reporte_url_pdf': url_pdf,
    }
    return render(request, 'tickets/reporte.html', ctx)


@login_requerido
@nivel_requerido('consultar')
def reporte_mantenimiento(request, id_ticket):
    return _reporte_ticket(request, id_ticket, 'mantenimiento')


@login_requerido
@nivel_requerido('consultar')
def reporte_atencion(request, id_ticket):
    return _reporte_ticket(request, id_ticket, 'atencion')

_pdf_cola = None
_pdf_cola_lock = None
PDF_TRABAJADORES = int(os.environ.get('PDF_TRABAJADORES', '2'))
PDF_CACHE_MAX = 40

_pdf_cache = OrderedDict()
_pdf_cache_lock = threading.Lock()


def _pdf_guardar(clave, contenido):
    """Tope al número de PDF en memoria: el diccionario crecía sin límite y
    cada reporte generado se quedaba hasta reiniciar el servidor. Descarta
    el menos usado recientemente."""
    with _pdf_cache_lock:
        _pdf_cache[clave] = contenido
        _pdf_cache.move_to_end(clave)
        while len(_pdf_cache) > PDF_CACHE_MAX:
            _pdf_cache.popitem(last=False)


def _pdf_leer(clave):
    with _pdf_cache_lock:
        contenido = _pdf_cache.get(clave)
        if contenido is not None:
            _pdf_cache.move_to_end(clave)
    return contenido


def _pdf_olvidar(filtro):
    with _pdf_cache_lock:
        for k in [k for k in _pdf_cache if filtro(k)]:
            _pdf_cache.pop(k, None)

def _pdf_trabajador(cola):
    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    navegador = pw.chromium.launch()
    while True:
        trabajo = cola.get()
        try:
            if not navegador.is_connected():
                navegador = pw.chromium.launch()
            contexto = navegador.new_context()
            if trabajo['cookie_valor']:
                contexto.add_cookies([{
                    'name': trabajo['cookie_nombre'],
                    'value': trabajo['cookie_valor'],
                    'url': trabajo['origen'],
                }])
            pagina = contexto.new_page()
            pagina.goto(trabajo['url'], wait_until='load')
            trabajo['pdf'] = pagina.pdf(
                format='Letter', print_background=True,
                margin={'top': '6mm', 'bottom': '12mm', 'left': '15mm', 'right': '15mm'},
            )
            contexto.close()
        except Exception as exc:
            trabajo['error'] = exc
        finally:
            trabajo['listo'].set()

def _generar_pdf(url, cookie_nombre, cookie_valor, origen):
    import threading, queue
    global _pdf_cola, _pdf_cola_lock
    if _pdf_cola_lock is None:
        _pdf_cola_lock = threading.Lock()
    with _pdf_cola_lock:
        if _pdf_cola is None:
            _pdf_cola = queue.Queue()
            for _ in range(PDF_TRABAJADORES):
                threading.Thread(target=_pdf_trabajador, args=(_pdf_cola,), daemon=True).start()
    trabajo = {
        'url': url, 'cookie_nombre': cookie_nombre, 'cookie_valor': cookie_valor,
        'origen': origen, 'pdf': None, 'error': None, 'listo': threading.Event(),
    }
    _pdf_cola.put(trabajo)
    if not trabajo['listo'].wait(timeout=90):
        raise TimeoutError('La generación del PDF tardó demasiado.')
    if trabajo['error']:
        raise trabajo['error']
    return trabajo['pdf']

def _reporte_ticket_pdf(request, id_ticket, clave):
    import os
    from django.conf import settings
    from django.urls import reverse
    from django.http import HttpResponse
    from django.template.loader import get_template
    formato = FORMATOS_REPORTE[clave]
    if not _puede_ver_atencion(request, id_ticket):
        messages.error(request, 'No tienes permiso para ver este reporte.')
        return redirect('tickets_seguimiento')
    if not _niveles_sesion(request).get('exportar'):
        messages.error(request, 'Sin nivel de acceso para descargar o imprimir el reporte.')
        return redirect(formato['ruta'], id_ticket=id_ticket)
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
    except ImportError:
        messages.error(request, 'Playwright no está instalado en el servidor.')
        return redirect(formato['ruta'], id_ticket=id_ticket)
    try:
        atencion = int(request.GET['atencion'])
    except (KeyError, ValueError):
        atencion = None
    with connection.cursor() as cursor:
        if atencion is None:
            cursor.execute("""
                SELECT numero_atencion FROM seguimiento_ticket
                WHERE fk_ticket = %s
                ORDER BY (estatus_firmas = 'FIN') DESC, numero_atencion DESC
                LIMIT 1
            """, [id_ticket])
            fila = cursor.fetchone()
            if not fila:
                messages.error(request, 'Este ticket no tiene una atención registrada.')
                return redirect('tickets_seguimiento')
            atencion = fila[0]
    mtime_plantilla = os.path.getmtime(get_template('tickets/reporte.html').origin.name)
    llave = (str(id_ticket), atencion, clave, mtime_plantilla)
    pdf_bytes = _pdf_leer(llave)
    if pdf_bytes is None:
        origen = request.build_absolute_uri('/')
        url = request.build_absolute_uri(
            reverse(formato['ruta'], args=[id_ticket]) + f'?atencion={atencion}')
        cookie_nombre = settings.SESSION_COOKIE_NAME
        cookie_valor = request.COOKIES.get(cookie_nombre)
        try:
            pdf_bytes = _generar_pdf(url, cookie_nombre, cookie_valor, origen)
        except Exception:
            log.exception('fallo al generar el PDF')
            messages.error(request, 'No se pudo generar el PDF, inténtalo de nuevo.')
            return redirect(formato['ruta'], id_ticket=id_ticket)
        _pdf_olvidar(lambda k: k[0] == str(id_ticket) and k != llave)
        _pdf_guardar(llave, pdf_bytes)
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = (
        f'attachment; filename="{formato["archivo"]}-ticket-{id_ticket}.pdf"')
    response['Cache-Control'] = 'no-store'
    return response


@login_requerido
def reporte_mantenimiento_pdf(request, id_ticket):
    return _reporte_ticket_pdf(request, id_ticket, 'mantenimiento')


@login_requerido
def reporte_atencion_pdf(request, id_ticket):
    return _reporte_ticket_pdf(request, id_ticket, 'atencion')

# --- Reportes de los servicios independientes (Mantenimiento / Respaldo / Cambio de Pieza) ---

@login_requerido
@nivel_requerido('consultar')
def reporte_mantenimiento_independiente(request, id_mantenimiento):
    from django.urls import reverse
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT m.fk_equipo, m.fk_nombre_equipo, m.lugar_actividad, m.descripcion, m.observaciones,
                   m.hallazgo_pieza_pendiente, m.estatus_firmas, m.fecha_creacion, m.fecha_cierre,
                   m.firma_ti, ti.nombre, ti.apellido_paterno, ti.apellido_materno,
                   m.firma_usuario, m.diagnostico, m.solucion
            FROM atencion_mantenimiento_independiente m
            LEFT JOIN usuarios ti ON ti.id_usuario = m.fk_usuario_ti
            WHERE m.id_mantenimiento = %s
        """, [id_mantenimiento])
        row = cursor.fetchone()
        evidencias = _urls_evidencia(
            cursor, 'atencion_mantenimiento_independiente', 'id_mantenimiento',
            id_mantenimiento, 'mantenimiento_imagen') if row else []
        resguardante = _nombre_resguardante(cursor, row[0]) if row else ''
        firmas = _ctx_firmas(cursor, row[9], row[13], resguardante) if row else {}
    if not row:
        messages.error(request, 'Registro no encontrado.')
        return redirect('dashboard')
    if not _puede_ver_servicio_independiente(request, row[0]):
        messages.error(request, 'No tienes permiso para ver este reporte.')
        return redirect('dashboard')
    ctx = {
        'id_ticket': id_mantenimiento,
        'nombre_equipo': row[1],
        'lugar_actividad': row[2],
        'descripcion_trabajo': row[3],
        'diagnostico': row[14],
        'solucion': row[15],
        'observacion': row[4],
        'hallazgo': row[5],
        'fecha_cierre': row[8] or row[7],
        'resguardante_nombre': resguardante or '—',
        **firmas,
        'tecnico_nombre': ' '.join(p for p in row[10:13] if p),
        'niveles': _niveles_sesion(request),
        'evidencias': evidencias,
        'reporte_codigo':   REPORTE_CODIGO,
        'reporte_titulo':   REPORTE_TITULO,
        'reporte_revision': REPORTE_REVISION,
        'reporte_accion':   REPORTE_ACCION,
        'reporte_pestana':  FORMATOS_REPORTE['mantenimiento']['pestana'],
        'reporte_url_pdf':  reverse('reporte_mantenimiento_independiente_pdf',
                                    args=[id_mantenimiento]),
    }
    return render(request, 'tickets/reporte.html', ctx)

@login_requerido
@nivel_requerido('exportar')
def reporte_mantenimiento_independiente_pdf(request, id_mantenimiento):
    import os
    from django.conf import settings
    from django.urls import reverse
    from django.template.loader import get_template
    with connection.cursor() as cursor:
        cursor.execute("SELECT fk_equipo FROM atencion_mantenimiento_independiente WHERE id_mantenimiento = %s", [id_mantenimiento])
        row = cursor.fetchone()
    if not row or not _puede_ver_servicio_independiente(request, row[0]):
        messages.error(request, 'No tienes permiso para descargar este reporte.')
        return redirect('dashboard')
    mtime = os.path.getmtime(get_template('tickets/reporte.html').origin.name)
    clave = ('mant_indep', str(id_mantenimiento), mtime)
    pdf_bytes = _pdf_leer(clave)
    if pdf_bytes is None:
        origen = request.build_absolute_uri('/')
        url = request.build_absolute_uri(reverse('reporte_mantenimiento_independiente', args=[id_mantenimiento]))
        try:
            pdf_bytes = _generar_pdf(url, settings.SESSION_COOKIE_NAME,
                                      request.COOKIES.get(settings.SESSION_COOKIE_NAME), origen)
        except Exception:
            log.exception('fallo al generar el PDF')
            messages.error(request, 'No se pudo generar el PDF, inténtalo de nuevo.')
            return redirect('reporte_mantenimiento_independiente', id_mantenimiento=id_mantenimiento)
        _pdf_guardar(clave, pdf_bytes)
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="reporte-mantenimiento-{id_mantenimiento}.pdf"'
    response['Cache-Control'] = 'no-store'
    return response

@login_requerido
@nivel_requerido('consultar')
def reporte_respaldo(request, id_respaldo):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT r.fk_equipo, r.fk_nombre_equipo, r.tipo_solicitud, r.tipo_fuente_datos,
                   r.ruta_unidad_compartida, r.archivos_respaldar, r.nombre_servidor, r.sistema_operativo,
                   r.ip_servidor, r.tipo_backup, r.observaciones_politica, r.total_gb_respaldar,
                   r.total_gb_crecimiento, r.periodicidad, r.nivel_backup, r.agenda, r.horario,
                   r.retencion_dias, r.firma_ti, r.fecha_creacion, r.fecha_cierre,
                   ti.nombre, ti.apellido_paterno, ti.apellido_materno,
                   r.fk_ticket, r.fk_usuario_solicitante, r.firma_usuario
            FROM atencion_respaldo r
            LEFT JOIN usuarios ti ON ti.id_usuario = r.fk_usuario_ti
            WHERE r.id_respaldo = %s
        """, [id_respaldo])
        row = cursor.fetchone()
        solicitante = _datos_solicitante(cursor, row[24], row[25]) if row else {}
    if not row:
        messages.error(request, 'Registro no encontrado.')
        return redirect('dashboard')
    if not _puede_ver_servicio_independiente(request, row[0]):
        messages.error(request, 'No tienes permiso para ver este reporte.')
        return redirect('dashboard')
    def _trazos(dato):
        if isinstance(dato, str):
            dato = json_lib.loads(dato)
        return dato.get('firma', []) if isinstance(dato, dict) else []
    firma_trazos = _trazos(row[18])
    # El formato lo firma quien solicita el respaldo, no el area de T.I
    firma_solicitante = _trazos(row[26]) if row[26] else []
    ctx = {
        'id_respaldo': id_respaldo, 'nombre_equipo': row[1], 'tipo_solicitud': row[2],
        'tipo_fuente_datos': row[3], 'ruta_unidad_compartida': row[4], 'archivos_respaldar': row[5],
        'nombre_servidor': row[6], 'sistema_operativo': row[7],
        'ip_servidor': _sin_no_aplica(row[8]),
        'tipo_backup': row[9], 'observaciones_politica': row[10], 'total_gb_respaldar': row[11],
        'total_gb_crecimiento': row[12], 'periodicidad': row[13], 'nivel_backup': row[14],
        'agenda': row[15], 'horario': row[16], 'retencion_dias': row[17],
        'fecha': row[20] or row[19],
        'firma_ti_json': json_lib.dumps(firma_trazos),
        'firma_solicitante_json': json_lib.dumps(firma_solicitante),
        'tecnico_nombre': ' '.join(p for p in row[21:24] if p),
        'solicitante': solicitante,
        'niveles': _niveles_sesion(request),
    }
    return render(request, 'servicios/reporte_respaldo.html', ctx)

@login_requerido
@nivel_requerido('exportar')
def reporte_respaldo_pdf(request, id_respaldo):
    import os
    from django.conf import settings
    from django.urls import reverse
    from django.template.loader import get_template
    with connection.cursor() as cursor:
        cursor.execute("SELECT fk_equipo FROM atencion_respaldo WHERE id_respaldo = %s", [id_respaldo])
        row = cursor.fetchone()
    if not row or not _puede_ver_servicio_independiente(request, row[0]):
        messages.error(request, 'No tienes permiso para descargar este reporte.')
        return redirect('dashboard')
    mtime = os.path.getmtime(get_template('servicios/reporte_respaldo.html').origin.name)
    clave = ('respaldo', str(id_respaldo), mtime)
    pdf_bytes = _pdf_leer(clave)
    if pdf_bytes is None:
        origen = request.build_absolute_uri('/')
        url = request.build_absolute_uri(reverse('reporte_respaldo', args=[id_respaldo]))
        try:
            pdf_bytes = _generar_pdf(url, settings.SESSION_COOKIE_NAME,
                                      request.COOKIES.get(settings.SESSION_COOKIE_NAME), origen)
        except Exception:
            log.exception('fallo al generar el PDF')
            messages.error(request, 'No se pudo generar el PDF, inténtalo de nuevo.')
            return redirect('reporte_respaldo', id_respaldo=id_respaldo)
        _pdf_guardar(clave, pdf_bytes)
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="reporte-respaldo-{id_respaldo}.pdf"'
    response['Cache-Control'] = 'no-store'
    return response

@login_requerido
@nivel_requerido('consultar')
def reporte_cambio_pieza(request, id_cambio):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT c.fk_equipo, c.fk_nombre_equipo, c.fecha_cambio, c.firma_ti, c.firma_usuario,
                   c.fecha_creacion, c.fecha_cierre,
                   ti.nombre, ti.apellido_paterno, ti.apellido_materno, tip.nombre_puesto
            FROM atencion_cambio_pieza c
            LEFT JOIN usuarios ti ON ti.id_usuario = c.fk_usuario_ti
            LEFT JOIN cat_puestos tip ON tip.id_puesto = ti.fk_puesto
            WHERE c.id_cambio = %s
        """, [id_cambio])
        row = cursor.fetchone()
        if not row:
            messages.error(request, 'Registro no encontrado.')
            return redirect('dashboard')
        if not _puede_ver_servicio_independiente(request, row[0]):
            messages.error(request, 'No tienes permiso para ver este reporte.')
            return redirect('dashboard')
        cursor.execute("""
            SELECT tipo, cantidad, descripcion, marca, modelo, numero_serie
            FROM atencion_cambio_pieza_detalle WHERE fk_cambio = %s
        """, [id_cambio])
        danadas, nuevas = [], []
        for t, cant, desc, marca, modelo, serie in cursor.fetchall():
            item = {'cantidad': cant, 'descripcion': desc, 'marca': marca, 'modelo': modelo, 'numero_serie': serie}
            (danadas if t == 'DANADA' else nuevas).append(item)
        cursor.execute("SELECT usuario_asignado FROM cat_equipos WHERE id_equipo = %s", [row[0]])
        eq = cursor.fetchone()
        resguardante_puesto = ''
        id_resguardante = _equipo_usuario_asignado_id(cursor, row[0])
        if id_resguardante:
            cursor.execute("""
                SELECT p.nombre_puesto FROM usuarios u
                LEFT JOIN cat_puestos p ON p.id_puesto = u.fk_puesto
                WHERE u.id_usuario = %s
            """, [id_resguardante])
            r = cursor.fetchone()
            resguardante_puesto = r[0] if r and r[0] else ''
    firma_ti_data = row[3]
    if isinstance(firma_ti_data, str):
        firma_ti_data = json_lib.loads(firma_ti_data)
    firma_ti_trazos = firma_ti_data.get('firma', []) if isinstance(firma_ti_data, dict) else []
    firma_us_data = row[4]
    if isinstance(firma_us_data, str):
        firma_us_data = json_lib.loads(firma_us_data)
    firma_us_trazos = firma_us_data.get('firma', []) if isinstance(firma_us_data, dict) else []
    ctx = {
        'id_cambio': id_cambio, 'nombre_equipo': row[1], 'fecha': row[2] or row[5],
        'danadas': danadas, 'nuevas': nuevas,
        'firma_ti_json': json_lib.dumps(firma_ti_trazos),
        'firma_usuario_json': json_lib.dumps(firma_us_trazos),
        'tecnico_nombre': ' '.join(p for p in row[7:10] if p),
        'tecnico_puesto': row[10] or '',
        'resguardante_nombre': eq[0] if eq else '',
        'resguardante_puesto': resguardante_puesto,
        'niveles': _niveles_sesion(request),
    }
    return render(request, 'servicios/reporte_cambio_pieza.html', ctx)

@login_requerido
@nivel_requerido('exportar')
def reporte_cambio_pieza_pdf(request, id_cambio):
    import os
    from django.conf import settings
    from django.urls import reverse
    from django.template.loader import get_template
    with connection.cursor() as cursor:
        cursor.execute("SELECT fk_equipo FROM atencion_cambio_pieza WHERE id_cambio = %s", [id_cambio])
        row = cursor.fetchone()
    if not row or not _puede_ver_servicio_independiente(request, row[0]):
        messages.error(request, 'No tienes permiso para descargar este reporte.')
        return redirect('dashboard')
    mtime = os.path.getmtime(get_template('servicios/reporte_cambio_pieza.html').origin.name)
    clave = ('cambio_pieza', str(id_cambio), mtime)
    pdf_bytes = _pdf_leer(clave)
    if pdf_bytes is None:
        origen = request.build_absolute_uri('/')
        url = request.build_absolute_uri(reverse('reporte_cambio_pieza', args=[id_cambio]))
        try:
            pdf_bytes = _generar_pdf(url, settings.SESSION_COOKIE_NAME,
                                      request.COOKIES.get(settings.SESSION_COOKIE_NAME), origen)
        except Exception:
            log.exception('fallo al generar el PDF')
            messages.error(request, 'No se pudo generar el PDF, inténtalo de nuevo.')
            return redirect('reporte_cambio_pieza', id_cambio=id_cambio)
        _pdf_guardar(clave, pdf_bytes)
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="reporte-cambio-pieza-{id_cambio}.pdf"'
    response['Cache-Control'] = 'no-store'
    return response

@login_requerido
def notificaciones_lista(request):
    """Con ?conteo=1 responde solo lo que el sondeo necesita para el globo y
    para detectar un cambio de permisos. La lista completa se pide una vez, al
    abrir el panel, en vez de en cada vuelta del sondeo."""
    usuario_id = request.session.get('usuario_id')
    niveles = _niveles_sesion(request)
    solo_conteo = request.GET.get('conteo') == '1'
    carga = {'niveles': niveles}
    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM notificaciones WHERE fk_usuario = %s AND leida = FALSE", [usuario_id])
        carga['no_leidas'] = cursor.fetchone()[0]
        if not solo_conteo:
            cursor.execute("""
                SELECT id_notificacion, fk_ticket, mensaje, leida, fecha_creacion
                FROM notificaciones
                WHERE fk_usuario = %s
                ORDER BY fecha_creacion DESC
                LIMIT 30
            """, [usuario_id])
            carga['notificaciones'] = [{
                'id_notificacion': r[0], 'fk_ticket': r[1], 'mensaje': r[2],
                'leida': bool(r[3]), 'fecha': r[4].strftime('%d/%m/%Y %H:%M') if r[4] else '',
            } for r in cursor.fetchall()]
    return JsonResponse(carga)

@login_requerido
def notificaciones_marcar_leida(request, id_notificacion):
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido'}, status=405)
    with connection.cursor() as cursor:
        cursor.execute("""
            UPDATE notificaciones SET leida = TRUE
            WHERE id_notificacion = %s AND fk_usuario = %s
        """, [id_notificacion, request.session.get('usuario_id')])
    return JsonResponse({'ok': True})

@login_requerido
def notificaciones_marcar_todas(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido'}, status=405)
    with connection.cursor() as cursor:
        cursor.execute("""
            UPDATE notificaciones SET leida = TRUE
            WHERE fk_usuario = %s AND leida = FALSE
        """, [request.session.get('usuario_id')])
    return JsonResponse({'ok': True})

RECURSOS_RESERVA = {'proyector': 'PROYECTOR', 'sala': 'SALA'}
ROLES_RESERVACIONES = ('ti1', 'SAL01')


def _administra_reservaciones(request):
    return request.session.get('usuario_rol_id') in ROLES_RESERVACIONES
NOMBRES_RECURSO = {'PROYECTOR': 'Proyector', 'SALA': 'Sala de Juntas'}
TIPOS_RECURSO = {
    'proyector': ['Proyector', 'Sala de usos múltiples'],
    'sala': ['Sala de juntas', 'Sala de usos múltiples', 'Gerencia'],
}

def _horario_del_dia(fecha):
    """Horario permitido: L-V 8:00-17:00, sábado 9:00-13:00, domingo cerrado."""
    from datetime import time as time_type
    dia = fecha.weekday() 
    if dia == 6:
        return None
    if dia == 5:
        return (time_type(9, 0), time_type(13, 0))
    return (time_type(8, 0), time_type(17, 0))

@login_requerido
def reservaciones_vista(request, recurso):
    if recurso not in RECURSOS_RESERVA:
        return redirect('dashboard')
    codigo = RECURSOS_RESERVA[recurso]
    ctx = {
        'recurso_slug': recurso,
        'recurso_codigo': codigo,
        'recurso_nombre': NOMBRES_RECURSO[codigo],
        'administra_reservaciones': _administra_reservaciones(request),
    }
    return render(request, 'reservaciones/calendario.html', ctx)

@login_requerido
@nivel_requerido('consultar')
def reservaciones_datos(request, recurso):
    if recurso not in RECURSOS_RESERVA:
        return JsonResponse({'error': 'Recurso inválido'}, status=404)
    try:
        anio = int(request.GET.get('anio', ''))
        mes = int(request.GET.get('mes', ''))
    except ValueError:
        return JsonResponse({'error': 'Mes inválido'}, status=400)
    usuario_id = request.session.get('usuario_id')
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT r.id_reservacion, r.fecha, r.hora_inicio, r.hora_fin, r.estatus,
                   u.nombre, u.apellido_paterno, u.area, r.fk_usuario, r.duracion_min,
                   r.tipo_recurso, r.motivo
            FROM reservaciones r
            JOIN usuarios u ON u.id_usuario = r.fk_usuario
            WHERE r.recurso = %s AND r.estatus IN ('PEN', 'APR')
              AND EXTRACT(YEAR FROM r.fecha) = %s AND EXTRACT(MONTH FROM r.fecha) = %s
            ORDER BY r.fecha, r.hora_inicio
        """, [RECURSOS_RESERVA[recurso], anio, mes])
        reservas = [{
            'id': r[0],
            'fecha': r[1].strftime('%Y-%m-%d'),
            'hora_inicio': r[2].strftime('%H:%M'),
            'hora_fin': r[3].strftime('%H:%M'),
            'estatus': r[4],
            'solicitante': ' '.join(p for p in (r[5], r[6]) if p),
            'area': r[7] or '',
            'es_propia': r[8] == usuario_id,
            'duracion_min': r[9],
            'tipo_recurso': r[10] or '',
            'motivo': r[11] or '',
        } for r in cursor.fetchall()]
    return JsonResponse({'reservas': reservas})

@login_requerido
@nivel_requerido('crear')
def reservacion_guardar(request):
    from datetime import timedelta
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido'}, status=405)
    recurso = request.POST.get('recurso', '')
    if recurso not in RECURSOS_RESERVA:
        return JsonResponse({'error': 'Recurso inválido'}, status=400)
    codigo = RECURSOS_RESERVA[recurso]
    try:
        fecha = datetime.strptime(request.POST.get('fecha', ''), '%Y-%m-%d').date()
        hora_inicio = datetime.strptime(request.POST.get('hora_inicio', ''), '%H:%M').time()
        duracion = int(request.POST.get('duracion_min', ''))
    except ValueError:
        return JsonResponse({'error': 'Datos incompletos o inválidos.'}, status=400)
    tipo_recurso = request.POST.get('tipo_recurso', '').strip()
    motivo = request.POST.get('motivo', '').strip()
    if tipo_recurso not in TIPOS_RECURSO[recurso]:
        return JsonResponse({'error': 'Selecciona el tipo de recurso.'}, status=400)
    if not motivo:
        return JsonResponse({'error': 'Escribe el motivo de tu solicitud.'}, status=400)
    horario = _horario_del_dia(fecha)
    if horario is None:
        return JsonResponse({'error': 'Los domingos no hay servicio.'}, status=400)
    if duracion < 30 or duracion % 30 != 0:
        return JsonResponse({'error': 'La duración debe ser en bloques de 30 minutos.'}, status=400)
    inicio_dt = datetime.combine(fecha, hora_inicio)
    fin_dt = inicio_dt + timedelta(minutes=duracion)
    hora_fin = fin_dt.time()
    if fin_dt.date() != fecha:
        return JsonResponse({'error': 'La reservación no puede terminar en otro día.'}, status=400)
    if hora_inicio < horario[0] or hora_fin > horario[1]:
        h0 = horario[0].strftime('%H:%M')
        h1 = horario[1].strftime('%H:%M')
        return JsonResponse({'error': f'El horario de ese día es de {h0} a {h1}.'}, status=400)
    if inicio_dt <= datetime.now():
        return JsonResponse({'error': 'No puedes apartar una fecha u hora que ya pasó.'}, status=400)
    usuario_id = request.session.get('usuario_id')
    with transaction.atomic(), connection.cursor() as cursor:
        # Sin este candado, dos personas que confirman a la vez cuentan cero
        # coincidencias las dos e insertan las dos. Es por recurso y dia y existe
        # aunque ese dia aun no haya reservas; se libera al cerrar la transaccion.
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f'reserva:{codigo}:{fecha}'])
        filtro_tipo = " AND tipo_recurso = %s" if codigo == 'SALA' else ""
        params = [codigo, fecha, hora_fin, hora_inicio]
        if codigo == 'SALA':
            params.append(tipo_recurso)
        cursor.execute(f"""
            SELECT COUNT(*) FROM reservaciones
            WHERE recurso = %s AND fecha = %s AND estatus IN ('PEN', 'APR')
              AND hora_inicio < %s AND hora_fin > %s{filtro_tipo}
        """, params)
        if cursor.fetchone()[0] > 0:
            return JsonResponse({'error': 'Ese horario ya está apartado o en espera de autorización.'}, status=400)
        cursor.execute("""
            INSERT INTO reservaciones (recurso, fk_usuario, fecha, hora_inicio, hora_fin,
                                       duracion_min, estatus, fecha_creacion, tipo_recurso, motivo)
            VALUES (%s, %s, %s, %s, %s, %s, 'PEN', %s, %s, %s)
            RETURNING id_reservacion
        """, [codigo, usuario_id, fecha, hora_inicio, hora_fin, duracion,
              datetime.now(), tipo_recurso, motivo])
        id_reservacion = cursor.fetchone()[0]
        solicitante = request.session.get('usuario_nombre', '')
        mensaje = (f"{solicitante} solicita {tipo_recurso} el "
                   f"{fecha.strftime('%d/%m/%Y')} de {hora_inicio.strftime('%H:%M')} "
                   f"a {hora_fin.strftime('%H:%M')}")
        cursor.execute("SELECT id_usuario FROM usuarios WHERE fk_rol = ANY(%s) AND estatus != 'INA'",
                       [list(ROLES_RESERVACIONES)])
        for (administrador_id,) in cursor.fetchall():
            _crear_notificacion(cursor, administrador_id, id_reservacion, 'RESERVA', mensaje[:200])
    return JsonResponse({'ok': True, 'id': id_reservacion})

@login_requerido
@nivel_requerido('modificar')
def reservacion_responder(request, id_reservacion):
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido'}, status=405)
    if not _administra_reservaciones(request):
        return JsonResponse({'error': 'No tienes permiso para autorizar o rechazar reservaciones.'}, status=403)
    accion = request.POST.get('accion', '')
    motivo = request.POST.get('motivo', '').strip()
    if accion not in ('APR', 'REC', 'CAN'):
        return JsonResponse({'error': 'Acción inválida.'}, status=400)
    if accion in ('REC', 'CAN') and not motivo:
        return JsonResponse({'error': 'Escribe el motivo.'}, status=400)
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT recurso, fk_usuario, fecha, hora_inicio, hora_fin, estatus, tipo_recurso
            FROM reservaciones WHERE id_reservacion = %s
        """, [id_reservacion])
        row = cursor.fetchone()
        if not row:
            return JsonResponse({'error': 'La reservación no existe.'}, status=404)
        if accion == 'CAN' and row[5] != 'APR':
            return JsonResponse({'error': 'Solo se puede cancelar una reservación ya autorizada.'}, status=400)
        if accion in ('APR', 'REC') and row[5] != 'PEN':
            return JsonResponse({'error': 'Esta reservación ya fue respondida.'}, status=400)
        cursor.execute("""
            UPDATE reservaciones
            SET estatus = %s, motivo_rechazo = %s, fk_ti_respondio = %s, fecha_respuesta = %s
            WHERE id_reservacion = %s
        """, [accion, motivo or None, request.session.get('usuario_id'),
              datetime.now(), id_reservacion])
        nombre_recurso = row[6] or NOMBRES_RECURSO.get(row[0], row[0])
        rango = (f"el {row[2].strftime('%d/%m/%Y')} de {row[3].strftime('%H:%M')} "
                 f"a {row[4].strftime('%H:%M')}")
        if accion == 'APR':
            mensaje = f"Tu reservación de {nombre_recurso} {rango} fue AUTORIZADA."
        elif accion == 'CAN':
            mensaje = f"Se canceló tu reservación de {nombre_recurso} {rango}: {motivo}"
        else:
            mensaje = f"Tu reservación de {nombre_recurso} {rango} fue rechazada: {motivo}"
        _crear_notificacion(cursor, row[1], id_reservacion, 'RESERVA', mensaje[:200])
    return JsonResponse({'ok': True})

ETIQUETAS_EQUIPO = {
    'nombre_equipo':         'Nombre del Equipo',
    'tipo_equipo':           'Tipo de Equipo',
    'marca':                 'Marca',
    'modelo':                'Modelo',
    'numero_serie_equipo':   'Número de Serie',
    'bateria_integrada':     'Batería Integrada',
    'numero_serie_bateria':  'No. Serie Batería',
    'numero_serie_cargador': 'No. Serie Cargador',
    'procesador':            'Procesador',
    'ram':                   'RAM',
    'almacenamiento':        'Almacenamiento',
    'sistema_operativo':     'Sistema Operativo',
    'version_office':        'Versión Office',
}


def _nombre_completo(nombre, paterno, materno):
    return ' '.join(p for p in (nombre, paterno, materno) if p)


def _fecha_local(valor):
    for formato in ('%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d'):
        try:
            return datetime.strptime(valor, formato)
        except ValueError:
            continue
    return None


CAMPOS_EQUIPO_POR_TIPO = {
    'bateria_integrada':     ('Laptop',),
    'numero_serie_bateria':  ('Laptop',),
    'numero_serie_cargador': ('Laptop',),
    'procesador':            ('Laptop', 'PC', 'Servidor'),
    'ram':                   ('Laptop', 'PC', 'Servidor'),
    'almacenamiento':        ('Laptop', 'PC', 'Servidor'),
    'sistema_operativo':     ('Laptop', 'PC', 'Servidor'),
    'version_office':        TIPOS_ASIGNABLES,
}


def _anular_no_aplicables(datos):
    """Deja en NULL lo que el tipo de equipo no admite. El formulario ya oculta
    y deshabilita esos campos, pero un POST armado a mano sí los manda: sin este
    corte una impresora podría quedar guardada con procesador y RAM. Las reglas
    son las mismas que exige _faltantes_equipo, así que no se anula nada que
    luego se vaya a pedir como obligatorio."""
    tipo = datos['tipo_equipo']
    for campo, tipos in CAMPOS_EQUIPO_POR_TIPO.items():
        if tipo not in tipos:
            datos[campo] = None
    if datos['bateria_integrada'] is not False:
        datos['numero_serie_bateria'] = None
    return datos


def _nombre_equipo(request):
    """Prefijo de la lista cerrada y de 1 a 3 dígitos. Lo que no cumple queda
    vacío y se reporta como faltante, en vez de recortarse a otro nombre."""
    nombre = _texto(request, 'nombre_equipo', 30).upper()
    return nombre if NOMBRE_EQUIPO_VALIDO.fullmatch(nombre) else ''


def _campos_equipo(request):
    bateria = request.POST.get('bateria_integrada', '')
    return _anular_no_aplicables({
        'nombre_equipo':         _nombre_equipo(request),
        'tipo_equipo':           _opcion(request.POST.get('tipo_equipo'), TIPOS_EQUIPO),
        'marca':                 _texto(request, 'marca', 100) or None,
        'modelo':                _texto(request, 'modelo', 200) or None,
        'numero_serie_equipo':   _texto(request, 'numero_serie_equipo', 100) or None,
        'estatus':               _opcion(request.POST.get('estatus'), ESTATUS_VALIDOS, 'ACT'),
        'observacion_equipo':    _texto(request, 'observacion_equipo', 500) or None,
        'nota_equipo':           _texto(request, 'nota_equipo', 500) or None,
        'bateria_integrada':     True if bateria == 'true' else (False if bateria == 'false' else None),
        'numero_serie_bateria':  _texto(request, 'numero_serie_bateria', 100) or None,
        'numero_serie_cargador': _texto(request, 'numero_serie_cargador', 100) or None,
        'procesador':            _texto(request, 'procesador', 100) or None,
        'ram':                   _texto(request, 'ram', 100) or None,
        'almacenamiento':        _texto(request, 'almacenamiento', 100) or None,
        'sistema_operativo':     _texto(request, 'sistema_operativo', 100) or None,
        'version_office':        _texto(request, 'version_office', 100) or None,
    })


def _faltantes_equipo(datos):
    requeridos = ['nombre_equipo', 'tipo_equipo', 'marca', 'modelo', 'numero_serie_equipo']
    tipo = datos['tipo_equipo']
    if tipo == 'Laptop':
        requeridos.append('numero_serie_cargador')
        if datos['bateria_integrada'] is None:
            requeridos.append('bateria_integrada')
        elif datos['bateria_integrada'] is False:
            requeridos.append('numero_serie_bateria')
    if tipo in ('Laptop', 'PC', 'Servidor'):
        requeridos += ['procesador', 'ram', 'almacenamiento', 'sistema_operativo']
    if tipo in TIPOS_ASIGNABLES:
        requeridos.append('version_office')
    return [ETIQUETAS_EQUIPO[campo] for campo in requeridos if datos[campo] is None or datos[campo] == '']


def _choques_equipo(cursor, datos, id_actual=None):
    cursor.execute("""
        SELECT nombre_equipo, numero_serie_equipo
        FROM cat_equipos
        WHERE id_equipo <> %s
          AND (upper(nombre_equipo) = upper(%s)
               OR (numero_serie_equipo IS NOT NULL AND upper(numero_serie_equipo) = upper(%s)))
    """, [id_actual or '', datos['nombre_equipo'], datos['numero_serie_equipo'] or ''])
    serie_nueva = (datos['numero_serie_equipo'] or '').upper()
    choques = []
    for nombre, serie in cursor.fetchall():
        avisos = []
        if nombre.upper() == datos['nombre_equipo'].upper():
            avisos.append(f"el nombre {datos['nombre_equipo']}")
        if serie_nueva and serie and serie.upper() == serie_nueva:
            avisos.append(f"el número de serie {datos['numero_serie_equipo']}")
        choques += [a for a in avisos if a not in choques]
    return choques


def _resolver_asignado(cursor, request, tipo_equipo, fk_previo=None):
    if tipo_equipo not in TIPOS_ASIGNABLES:
        return None, None, None
    fk_usuario = _texto(request, 'fk_usuario_asignado', 5)
    if not fk_usuario:
        return None, None, None
    cursor.execute("""
        SELECT id_usuario, nombre, apellido_paterno, apellido_materno, area
        FROM usuarios
        WHERE id_usuario = %s AND (estatus = 'ACT' OR id_usuario = %s)
    """, [fk_usuario, fk_previo])
    row = cursor.fetchone()
    if not row:
        return None, None, None
    return row[0], _nombre_completo(row[1], row[2], row[3])[:200], row[4][:100] if row[4] else None


def _equipos_y_stats(request):
    """Catalogo de equipos y sus contadores. Sin nivel de consulta no devuelve
    nada: la pantalla se dibuja vacia y el sondeo no tiene que filtrar aparte."""
    if not _niveles_sesion(request).get('consultar'):
        return [], {}
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN estatus = 'ACT' THEN 1 ELSE 0 END) AS activos,
                SUM(CASE WHEN estatus = 'INA' THEN 1 ELSE 0 END) AS inactivos,
                SUM(CASE WHEN tipo_equipo = 'Laptop'    THEN 1 ELSE 0 END) AS laptops,
                SUM(CASE WHEN tipo_equipo = 'PC'        THEN 1 ELSE 0 END) AS pcs,
                SUM(CASE WHEN tipo_equipo = 'Servidor'  THEN 1 ELSE 0 END) AS servidores,
                SUM(CASE WHEN tipo_equipo = 'Impresora' THEN 1 ELSE 0 END) AS impresoras
            FROM cat_equipos
        """)
        s = cursor.fetchone()
        cursor.execute("""
            SELECT id_equipo, nombre_equipo, tipo_equipo, marca, modelo,
                   numero_serie_equipo, usuario_asignado, estatus, area_asignada
            FROM cat_equipos
            ORDER BY fecha_creacion DESC
        """)
        equipos = cursor.fetchall()
    return equipos, {
        'total':      s[0] or 0,
        'activos':    s[1] or 0,
        'inactivos':  s[2] or 0,
        'laptops':    s[3] or 0,
        'pcs':        s[4] or 0,
        'servidores': s[5] or 0,
        'impresoras': s[6] or 0,
    }


def _usuarios_asignables(cursor):
    """Candidatos a resguardante: los activos, mas los inactivos que todavia
    tienen un equipo a su nombre para que la edicion no pierda la relacion."""
    cursor.execute("""
        SELECT id_usuario, nombre, apellido_paterno, apellido_materno, area, estatus
        FROM usuarios
        WHERE estatus = 'ACT' OR id_usuario IN (
            SELECT fk_usuario_asignado FROM cat_equipos
            WHERE fk_usuario_asignado IS NOT NULL
        )
        ORDER BY nombre, apellido_paterno, apellido_materno
    """)
    return [{
        'id_usuario':      r[0],
        'nombre_completo': _nombre_completo(r[1], r[2], r[3]),
        'area':            r[4] or '',
        'inactivo':        r[5] != 'ACT',
    } for r in cursor.fetchall()]


@login_requerido
@rol_requerido('ti1')
def equipos_lista(request):
    equipos, stats = _equipos_y_stats(request)
    usuarios = []
    if _niveles_sesion(request).get('consultar'):
        with connection.cursor() as cursor:
            usuarios = _usuarios_asignables(cursor)
    return render(request, 'equipos/lista.html', {
        'stats': stats,
        'equipos': equipos,
        'areas': sorted({eq[8] for eq in equipos if eq[8]}),
        'usuarios': usuarios,
        'prefijos_equipo': PREFIJOS_EQUIPO,
    })


@login_requerido
@rol_requerido('ti1')
@nivel_requerido('consultar')
def equipos_actualizacion(request):
    equipos, stats = _equipos_y_stats(request)
    return _respuesta_filas(request, 'equipos/_filas.html', {'equipos': equipos}, stats)


COLUMNAS_EXCEL_EQUIPOS = (
    ('ID', 'id_equipo', 10), ('Nombre', 'nombre_equipo', 16), ('Tipo', 'tipo_equipo', 11),
    ('Marca', 'marca', 14), ('Modelo', 'modelo', 30), ('No. serie', 'numero_serie_equipo', 20),
    ('Estatus', 'estatus', 11), ('Área', 'area_asignada', 24),
    ('Usuario asignado', 'usuario_asignado', 38), ('Fecha de asignación', 'fecha_asignacion', 14),
    ('Procesador', 'procesador', 34), ('RAM', 'ram', 9), ('Almacenamiento', 'almacenamiento', 28),
    ('Sistema operativo', 'sistema_operativo', 24), ('Office', 'version_office', 16),
    ('Batería integrada', 'bateria_integrada', 10), ('Serie batería', 'numero_serie_bateria', 30),
    ('Serie cargador', 'numero_serie_cargador', 30), ('Observación', 'observacion_equipo', 36),
    ('Nota', 'nota_equipo', 36), ('Fecha de alta', 'fecha_creacion', 14),
    ('Última modificación', 'fecha_modificacion', 14),
)
MAX_EQUIPOS_EXCEL = 5000


def _valor_excel(columna, valor):
    if isinstance(valor, bool):
        return 'Sí' if valor else 'No'
    if columna == 'estatus':
        return {'ACT': 'ACTIVO', 'INA': 'INACTIVO'}.get(valor, valor)
    return valor


def _libro_equipos(filas, generado_por, filtros):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    libro = Workbook()
    hoja = libro.active
    hoja.title = 'Equipos'
    hoja.append(['EQUIPOS DE CÓMPUTO'])
    hoja.append([f'Generado: {datetime.now():%d/%m/%Y %H:%M} por {generado_por}'])
    hoja.append([f'Filtros: {filtros or "Sin filtros"}   ·   Total: {len(filas)} equipos'])
    hoja.append([])
    hoja.append([titulo for titulo, _, _ in COLUMNAS_EXCEL_EQUIPOS])
    for fila in filas:
        hoja.append([_valor_excel(columna, valor)
                     for (_, columna, _), valor in zip(COLUMNAS_EXCEL_EQUIPOS, fila)])

    hoja['A1'].font = Font(bold=True, size=14, color='1F4E79')
    encabezado = 5
    for i, (_, _, ancho) in enumerate(COLUMNAS_EXCEL_EQUIPOS, start=1):
        celda = hoja.cell(row=encabezado, column=i)
        celda.font = Font(bold=True, color='FFFFFF')
        celda.fill = PatternFill('solid', fgColor='1F4E79')
        celda.alignment = Alignment(vertical='center', wrap_text=True)
        hoja.column_dimensions[get_column_letter(i)].width = ancho
    for fila in hoja.iter_rows(min_row=encabezado + 1):
        for celda in fila:
            if isinstance(celda.value, str):
                celda.data_type = 's'
            elif isinstance(celda.value, datetime):
                celda.number_format = 'dd/mm/yyyy'
    hoja.freeze_panes = hoja.cell(row=encabezado + 1, column=1)
    ultima_columna = get_column_letter(len(COLUMNAS_EXCEL_EQUIPOS))
    hoja.auto_filter.ref = f'A{encabezado}:{ultima_columna}{max(hoja.max_row, encabezado)}'
    return libro


@login_requerido
@rol_requerido('ti1')
@nivel_requerido('exportar')
def equipos_exportar_excel(request):
    if request.method != 'POST':
        return redirect('equipos_lista')
    ids = [i[:6] for i in request.POST.getlist('ids') if i][:MAX_EQUIPOS_EXCEL]
    if not ids:
        messages.error(request, 'No hay equipos en la lista para exportar.')
        return redirect('equipos_lista')
    filtros = _texto(request, 'filtros', 300)
    columnas = ', '.join(columna for _, columna, _ in COLUMNAS_EXCEL_EQUIPOS)
    with connection.cursor() as cursor:
        cursor.execute(f"""
            SELECT {columnas} FROM cat_equipos
            WHERE id_equipo = ANY(%s)
            ORDER BY fecha_creacion DESC
        """, [ids])
        filas = cursor.fetchall()
        _bitacora(cursor, request, 'EXPORTA', 'cat_equipos', 'excel',
                  f'{len(filas)} equipos. Filtros: {filtros or "ninguno"}')
    generado_por = _nombre_completo(request.session.get('usuario_nombre'),
                                    request.session.get('usuario_paterno'),
                                    request.session.get('usuario_materno'))
    archivo = io.BytesIO()
    _libro_equipos(filas, generado_por, filtros).save(archivo)
    respuesta = HttpResponse(
        archivo.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    respuesta['Content-Disposition'] = f'attachment; filename="Equipos_Computo_{date_type.today():%Y-%m-%d}.xlsx"'
    return respuesta

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('crear')
def equipo_guardar(request):
    if request.method != 'POST':
        return redirect('equipos_lista')
    datos = _campos_equipo(request)
    faltantes = _faltantes_equipo(datos)
    if faltantes:
        messages.error(request, 'Faltan campos obligatorios: ' + ', '.join(faltantes) + '.')
        return redirect('equipos_lista')
    now = datetime.now()
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            choques = _choques_equipo(cursor, datos)
            if choques:
                messages.error(request, 'Ya existe otro equipo con ' + ' y con '.join(choques) + '.')
                return redirect('equipos_lista')
            fk_usuario, usuario_asignado, area_asignada = _resolver_asignado(
                cursor, request, datos['tipo_equipo'])
            fecha_asignacion = None
            if fk_usuario:
                fecha_asignacion = _fecha_local(_texto(request, 'fecha_asignacion', 25)) or now
            cursor.execute("""
                INSERT INTO cat_equipos (
                    nombre_equipo, tipo_equipo, marca, modelo,
                    numero_serie_equipo, estatus, observacion_equipo, nota_equipo,
                    fecha_creacion, bateria_integrada, numero_serie_bateria,
                    numero_serie_cargador, procesador, ram, almacenamiento,
                    sistema_operativo, version_office, usuario_asignado,
                    fk_usuario_asignado, area_asignada, fecha_asignacion
                ) VALUES (
                    %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
                ) RETURNING id_equipo
            """, [
                datos['nombre_equipo'], datos['tipo_equipo'], datos['marca'], datos['modelo'],
                datos['numero_serie_equipo'], datos['estatus'], datos['observacion_equipo'],
                datos['nota_equipo'], now, datos['bateria_integrada'],
                datos['numero_serie_bateria'], datos['numero_serie_cargador'],
                datos['procesador'], datos['ram'], datos['almacenamiento'],
                datos['sistema_operativo'], datos['version_office'],
                usuario_asignado, fk_usuario, area_asignada, fecha_asignacion,
            ])
            new_id = cursor.fetchone()[0]
            _bitacora(cursor, request, 'ALTA', 'cat_equipos', new_id,
                      f"{datos['nombre_equipo']} | {datos['tipo_equipo']} | estatus {datos['estatus']}")
    except IntegrityError:
        messages.error(request, 'Ya existe otro equipo con ese nombre o número de serie.')
        return redirect('equipos_lista')
    messages.success(request,
                     f"Equipo {datos['nombre_equipo']} dado de alta correctamente (ID: {new_id}).")
    return redirect('equipos_lista')

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('consultar')
def equipo_datos(request, id_equipo):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT id_equipo, nombre_equipo, tipo_equipo, marca, modelo,
                   numero_serie_equipo, estatus, observacion_equipo, nota_equipo,
                   bateria_integrada, numero_serie_bateria, numero_serie_cargador,
                   procesador, ram, almacenamiento, sistema_operativo, version_office,
                   usuario_asignado, fk_usuario_asignado, area_asignada, fecha_asignacion
            FROM cat_equipos WHERE id_equipo = %s
        """, [id_equipo])
        row = cursor.fetchone()
    if not row:
        return JsonResponse({'error': 'No encontrado'}, status=404)
    cols = ['id_equipo','nombre_equipo','tipo_equipo','marca','modelo',
            'numero_serie_equipo','estatus','observacion_equipo','nota_equipo',
            'bateria_integrada','numero_serie_bateria','numero_serie_cargador',
            'procesador','ram','almacenamiento','sistema_operativo','version_office',
            'usuario_asignado','fk_usuario_asignado','area_asignada','fecha_asignacion']
    data = {}
    for k, v in zip(cols, row):
        if isinstance(v, bool):
            data[k] = 'true' if v else 'false'
        elif isinstance(v, datetime):
            data[k] = v.strftime('%Y-%m-%dT%H:%M')
        elif isinstance(v, date_type):
            data[k] = v.strftime('%Y-%m-%dT00:00')
        else:
            data[k] = v if v is not None else ''
    return JsonResponse(data)

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('modificar')
def equipo_actualizar(request, id_equipo):
    if request.method != 'POST':
        return redirect('equipos_lista')
    datos = _campos_equipo(request)
    faltantes = _faltantes_equipo(datos)
    if faltantes:
        messages.error(request, 'Faltan campos obligatorios: ' + ', '.join(faltantes) + '.')
        return redirect('equipos_lista')
    now = datetime.now()
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "SELECT fk_usuario_asignado, fecha_asignacion FROM cat_equipos WHERE id_equipo = %s",
                [id_equipo]
            )
            existente = cursor.fetchone()
            if not existente:
                messages.error(request, 'El equipo que intentas modificar ya no existe.')
                return redirect('equipos_lista')
            choques = _choques_equipo(cursor, datos, id_equipo)
            if choques:
                messages.error(request, 'Ya existe otro equipo con ' + ' y con '.join(choques) + '.')
                return redirect('equipos_lista')
            prev_fk, prev_fecha = existente
            fk_usuario, usuario_asignado, area_asignada = _resolver_asignado(
                cursor, request, datos['tipo_equipo'], prev_fk)
            if not fk_usuario:
                fecha_asignacion = None
            else:
                fecha_asignacion = (_fecha_local(_texto(request, 'fecha_asignacion', 25))
                                    or (prev_fecha if prev_fk == fk_usuario else None)
                                    or now)
            cursor.execute("""
                UPDATE cat_equipos SET
                    nombre_equipo=%s, tipo_equipo=%s, marca=%s, modelo=%s,
                    numero_serie_equipo=%s, estatus=%s, observacion_equipo=%s, nota_equipo=%s,
                    bateria_integrada=%s, numero_serie_bateria=%s, numero_serie_cargador=%s,
                    procesador=%s, ram=%s, almacenamiento=%s, sistema_operativo=%s,
                    version_office=%s, usuario_asignado=%s, fk_usuario_asignado=%s,
                    area_asignada=%s, fecha_asignacion=%s, fecha_modificacion=%s
                WHERE id_equipo = %s
            """, [
                datos['nombre_equipo'], datos['tipo_equipo'], datos['marca'], datos['modelo'],
                datos['numero_serie_equipo'], datos['estatus'], datos['observacion_equipo'],
                datos['nota_equipo'], datos['bateria_integrada'], datos['numero_serie_bateria'],
                datos['numero_serie_cargador'], datos['procesador'], datos['ram'],
                datos['almacenamiento'], datos['sistema_operativo'], datos['version_office'],
                usuario_asignado, fk_usuario, area_asignada, fecha_asignacion, now,
                id_equipo,
            ])
            _bitacora(cursor, request, 'MODIFICA', 'cat_equipos', id_equipo,
                      f"{datos['nombre_equipo']} | estatus {datos['estatus']}")
    except IntegrityError:
        messages.error(request, 'Ya existe otro equipo con ese nombre o número de serie.')
        return redirect('equipos_lista')
    messages.success(request, f"Equipo {datos['nombre_equipo']} actualizado correctamente.")
    return redirect('equipos_lista')

def _usuarios_y_stats(request):
    """Usuarios del sistema con sus contadores, incluido el desglose por rol."""
    if not _niveles_sesion(request).get('consultar'):
        return [], {'por_rol': []}
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN u.estatus = 'ACT' THEN 1 ELSE 0 END) AS activos,
                SUM(CASE WHEN u.estatus = 'INA' THEN 1 ELSE 0 END) AS inactivos
            FROM usuarios u
        """)
        s = cursor.fetchone()
        cursor.execute("""
            SELECT r.id_rol, r.descripcion, COUNT(u.id_usuario) AS cantidad
            FROM cat_roles r
            LEFT JOIN usuarios u ON u.fk_rol = r.id_rol
            GROUP BY r.id_rol, r.descripcion
            ORDER BY r.descripcion
        """)
        roles_stats = [{'id_rol': r[0], 'descripcion': r[1], 'cantidad': r[2]} for r in cursor.fetchall()]
        cursor.execute("""
            SELECT u.id_usuario, u.username, u.password, u.email,
                   u.nombre, u.apellido_paterno, u.apellido_materno,
                   u.telefono, u.estatus, u.fecha_creacion,
                   u.fecha_modificacion, u.fk_rol, r.descripcion,
                   u.fk_puesto, p.nombre_puesto, a.fecha, u.area
            FROM usuarios u
            LEFT JOIN cat_roles r ON u.fk_rol = r.id_rol
            LEFT JOIN cat_puestos p ON u.fk_puesto = p.id_puesto
            LEFT JOIN aceptacion_aviso a ON a.fk_usuario = u.id_usuario AND a.version_aviso = %s
            ORDER BY u.fecha_creacion DESC
        """, [AVISO_CONFIDENCIALIDAD['version']])
        usuarios = cursor.fetchall()
    return usuarios, {
        'total':     s[0] or 0,
        'activos':   s[1] or 0,
        'inactivos': s[2] or 0,
        'por_rol':   roles_stats,
    }


def _catalogos_usuario(cursor):
    """Roles y puestos que ofrece el modal de alta y edicion."""
    cursor.execute("SELECT id_rol, descripcion FROM cat_roles ORDER BY descripcion")
    roles = [{'id_rol': r[0], 'descripcion': r[1]} for r in cursor.fetchall()]
    cursor.execute("SELECT id_puesto, nombre_puesto FROM cat_puestos WHERE estatus = 'ACT' ORDER BY nombre_puesto")
    puestos = [{'id_puesto': r[0], 'nombre_puesto': r[1]} for r in cursor.fetchall()]
    return roles, puestos


@login_requerido
@rol_requerido('ti1')
def usuarios_lista(request):
    usuarios, stats = _usuarios_y_stats(request)
    roles, puestos = [], []
    if _niveles_sesion(request).get('consultar'):
        with connection.cursor() as cursor:
            roles, puestos = _catalogos_usuario(cursor)
    return render(request, 'usuarios/lista.html', {
        'stats': stats,
        'usuarios': usuarios,
        'roles': roles,
        'puestos': puestos,
        'areas': sorted({u[16] for u in usuarios if u[16]}),
    })


@login_requerido
@rol_requerido('ti1')
@nivel_requerido('consultar')
def usuarios_actualizacion(request):
    usuarios, stats = _usuarios_y_stats(request)
    return _respuesta_filas(request, 'usuarios/_filas.html', {'usuarios': usuarios}, stats)

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('crear')
def usuario_guardar(request):
    if request.method != 'POST':
        return redirect('usuarios_lista')
    id_usuario       = _texto(request, 'id_usuario', 5)
    username         = _texto(request, 'username', 100)
    password         = request.POST.get('password', '').strip()
    email            = _texto(request, 'email', 200) or None
    nombre           = _texto(request, 'nombre', 100)
    apellido_paterno = _texto(request, 'apellido_paterno', 100)
    apellido_materno = _texto(request, 'apellido_materno', 100) or None
    telefono         = _texto(request, 'telefono', 20) or None
    estatus          = _opcion(request.POST.get('estatus'), ESTATUS_VALIDOS, 'ACT')
    fk_rol           = _texto(request, 'fk_rol', 5) or None
    fk_puesto        = _texto(request, 'fk_puesto', 5) or None
    area             = _texto(request, 'area', 100) or None
    if not id_usuario or len(id_usuario) != 5:
        messages.error(request, 'El ID Usuario es obligatorio y debe tener exactamente 5 caracteres.')
        return redirect('usuarios_lista')
    if not password:
        messages.error(request, 'La Contraseña es obligatoria para dar de alta un usuario.')
        return redirect('usuarios_lista')
    if not username or not nombre or not apellido_paterno:
        messages.error(request, 'Faltan campos obligatorios (Username, Nombre, Apellido Paterno).')
        return redirect('usuarios_lista')
    now              = datetime.now()
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM usuarios WHERE id_usuario = %s", [id_usuario])
        if cursor.fetchone():
            messages.error(request, f'Ya existe un usuario con el ID "{id_usuario}".')
            return redirect('usuarios_lista')
        cursor.execute("SELECT 1 FROM usuarios WHERE LOWER(username) = LOWER(%s)", [username])
        if cursor.fetchone():
            messages.error(request, f'El nombre de usuario "{username}" ya está ocupado.')
            return redirect('usuarios_lista')
        cursor.execute("""
            INSERT INTO usuarios (
                id_usuario, username, password, email,
                nombre, apellido_paterno, apellido_materno,
                telefono, estatus, fecha_creacion, fk_rol, area, fk_puesto
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, [
            id_usuario, username, password, email,
            nombre, apellido_paterno, apellido_materno,
            telefono, estatus, now, fk_rol, area, fk_puesto,
        ])
        _bitacora(cursor, request, 'ALTA', 'usuarios', id_usuario,
                  f'{username} | rol {fk_rol} | estatus {estatus}')
    messages.success(request, f'Usuario {nombre} {apellido_paterno} dado de alta correctamente (ID: {id_usuario}).')
    return redirect('usuarios_lista')

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('consultar')
def usuario_datos(request, id_usuario):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT id_usuario, username, email,
                   nombre, apellido_paterno, apellido_materno,
                   telefono, estatus, fk_rol, password, area, fk_puesto
            FROM usuarios WHERE id_usuario = %s
        """, [id_usuario])
        row = cursor.fetchone()
    if not row:
        return JsonResponse({'error': 'No encontrado'}, status=404)
    cols = ['id_usuario','username','email',
            'nombre','apellido_paterno','apellido_materno',
            'telefono','estatus','fk_rol','password','area','fk_puesto']
    data = {k: (v if v is not None else '') for k, v in zip(cols, row)}
    return JsonResponse(data)

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('modificar')
def usuario_actualizar(request, id_usuario):
    if request.method != 'POST':
        return redirect('usuarios_lista')
    username         = _texto(request, 'username', 100)
    password         = request.POST.get('password', '').strip()
    email            = _texto(request, 'email', 200) or None
    nombre           = _texto(request, 'nombre', 100)
    apellido_paterno = _texto(request, 'apellido_paterno', 100)
    apellido_materno = _texto(request, 'apellido_materno', 100) or None
    telefono         = _texto(request, 'telefono', 20) or None
    estatus          = _opcion(request.POST.get('estatus'), ESTATUS_VALIDOS, 'ACT')
    fk_rol           = _texto(request, 'fk_rol', 5) or None
    fk_puesto        = _texto(request, 'fk_puesto', 5) or None
    area             = _texto(request, 'area', 100) or None
    if not username or not nombre or not apellido_paterno:
        messages.error(request, 'Faltan campos obligatorios (Username, Nombre, Apellido Paterno).')
        return redirect('usuarios_lista')
    now              = datetime.now()
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("""
            SELECT 1 FROM usuarios WHERE LOWER(username) = LOWER(%s) AND id_usuario != %s
        """, [username, id_usuario])
        if cursor.fetchone():
            messages.error(request, f'El nombre de usuario "{username}" ya está ocupado.')
            return redirect('usuarios_lista')
        if password:
            cursor.execute("""
                UPDATE usuarios SET
                    username=%s, password=%s, email=%s,
                    nombre=%s, apellido_paterno=%s, apellido_materno=%s,
                    telefono=%s, estatus=%s, fk_rol=%s, area=%s, fk_puesto=%s,
                    fecha_modificacion=%s
                WHERE id_usuario = %s
            """, [username, password, email, nombre, apellido_paterno,
                  apellido_materno, telefono, estatus, fk_rol, area, fk_puesto, now, id_usuario])
        else:
            cursor.execute("""
                UPDATE usuarios SET
                    username=%s, email=%s,
                    nombre=%s, apellido_paterno=%s, apellido_materno=%s,
                    telefono=%s, estatus=%s, fk_rol=%s, area=%s, fk_puesto=%s,
                    fecha_modificacion=%s
                WHERE id_usuario = %s
            """, [username, email, nombre, apellido_paterno,
                  apellido_materno, telefono, estatus, fk_rol, area, fk_puesto, now, id_usuario])
        _bitacora(cursor, request, 'MODIFICA', 'usuarios', id_usuario,
                  f'{username} | rol {fk_rol} | estatus {estatus}' + (' | contrasena cambiada' if password else ''))
    messages.success(request, f'Usuario {nombre} {apellido_paterno} actualizado correctamente.')
    return redirect('usuarios_lista')

@login_requerido
@rol_requerido('ti1')
def configuracion_vista(request):
    if not _niveles_sesion(request).get('consultar'):
        return render(request, 'configuracion/lista.html', {
            'lista_niveles': [], 'permisos': [], 'roles': [],
            'historial': [], 'accesos': [], 'manuales': [],
            'historial_pag': {}, 'accesos_pag': {}, 'opciones_historial': {},
        })
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT id_nivel, descripcion, estatus,
                   consultar, crear, modificar, eliminar, exportar, importar
            FROM cat_nivel ORDER BY id_nivel
        """)
        niveles = [{'id_nivel':r[0],'descripcion':r[1],'estatus':r[2],
                    'consultar':r[3],'crear':r[4],'modificar':r[5],
                    'eliminar':r[6],'exportar':r[7],'importar':r[8]}
                   for r in cursor.fetchall()]
        cursor.execute("""
            SELECT p.id_permiso, p.descripcion, p.estatus, p.id_nivel, n.descripcion
            FROM cat_permisos p
            LEFT JOIN cat_nivel n ON n.id_nivel = p.id_nivel
            ORDER BY p.id_permiso
        """)
        permisos = [{'id_permiso':r[0],'descripcion':r[1],'estatus':r[2],
                     'id_nivel':r[3],'nivel_desc':r[4]}
                    for r in cursor.fetchall()]
        cursor.execute("""
            SELECT r.id_rol, r.descripcion, r.estatus, r.fk_permisos,
                   p.descripcion, COUNT(u.id_usuario)
            FROM cat_roles r
            LEFT JOIN cat_permisos p ON p.id_permiso = r.fk_permisos
            LEFT JOIN usuarios u ON u.fk_rol = r.id_rol
            GROUP BY r.id_rol, r.descripcion, r.estatus, r.fk_permisos, p.descripcion
            ORDER BY r.id_rol
        """)
        roles = [{'id_rol':r[0],'descripcion':r[1],'estatus':r[2],
                  'id_permiso':r[3],'permiso_desc':r[4],'total_usuarios':r[5]}
                 for r in cursor.fetchall()]
        opciones_historial = _opciones_historial(cursor)
    historial, historial_pag = _pagina_bitacora(request, accesos=False)
    accesos, accesos_pag = _pagina_bitacora(request, accesos=True)
    ctx = {
        'lista_niveles': niveles, 'permisos': permisos, 'roles': roles,
        'historial': historial, 'historial_pag': historial_pag,
        'accesos': accesos, 'accesos_pag': accesos_pag,
        'opciones_historial': opciones_historial,
        'manuales': _manuales_visibles(request),
    }
    return render(request, 'configuracion/lista.html', ctx)


BITACORA_POR_PAGINA = 10
ACCIONES_ACCESO = ('LOGIN', 'LOGOUT')
NOMBRES_MODULO = {
    'usuarios': 'Usuarios', 'cat_equipos': 'Equipos', 'ticket_usuario': 'Tickets',
    'seguimiento_ticket': 'Seguimiento de tickets', 'cat_roles': 'Roles',
    'cat_permisos': 'Permisos', 'cat_nivel': 'Niveles', 'cat_puestos': 'Puestos',
    'manuales': 'Manuales', 'aceptacion_aviso': 'Aviso de confidencialidad',
}


def _opciones_historial(cursor):
    """Acciones y módulos que de verdad existen en la bitácora, para los filtros."""
    cursor.execute("SELECT DISTINCT accion FROM bitacora WHERE accion <> ALL(%s) ORDER BY accion",
                   [list(ACCIONES_ACCESO)])
    acciones = [(a, a.replace('_', ' ').capitalize()) for (a,) in cursor.fetchall()]
    cursor.execute("""SELECT DISTINCT tabla_afectada FROM bitacora
                      WHERE accion <> ALL(%s)""", [list(ACCIONES_ACCESO)])
    modulos = sorted(((t, NOMBRES_MODULO.get(t, t)) for (t,) in cursor.fetchall()), key=lambda m: m[1])
    return {'acciones': acciones, 'modulos': modulos}


def _filtro_bitacora(request, accesos):
    """WHERE y parámetros a partir de los filtros de la pantalla. Todo viaja
    como parámetro: lo que se escriba en el buscador nunca se vuelve SQL."""
    condiciones = ['b.accion = ANY(%s)' if accesos else 'b.accion <> ALL(%s)']
    params = [list(ACCIONES_ACCESO)]
    busqueda = request.GET.get('q', '').strip()[:100]
    if busqueda:
        patron = '%' + busqueda.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        campos = ["concat_ws(' ', u.nombre, u.apellido_paterno, u.apellido_materno)", 'b.fk_usuario', 'b.ip']
        if not accesos:
            campos += ['b.detalle', 'b.registro_afectado']
        condiciones.append('(' + ' OR '.join(f'{campo} ILIKE %s' for campo in campos) + ')')
        params += [patron] * len(campos)
    accion = request.GET.get('accion', '').strip()[:30]
    if accion:
        condiciones.append('b.accion = %s')
        params.append(accion)
    modulo = request.GET.get('modulo', '').strip()[:50]
    if modulo and not accesos:
        condiciones.append('b.tabla_afectada = %s')
        params.append(modulo)
    for campo, operador, dias in (('desde', '>=', 0), ('hasta', '<', 1)):
        try:
            limite = datetime.strptime(request.GET.get(campo, ''), '%Y-%m-%d') + timedelta(days=dias)
        except (ValueError, OverflowError):
            continue
        condiciones.append(f'b.fecha {operador} %s')
        params.append(limite)
    return ' AND '.join(condiciones), params


def _pagina_bitacora(request, accesos):
    """Una página de la bitácora (10 filas) y los datos para paginar. Se
    consulta en el servidor con los índices por fecha: así se puede revisar
    toda la historia, no solo los últimos movimientos."""
    where, params = _filtro_bitacora(request, accesos)
    try:
        pagina = max(1, int(request.GET.get('pagina', 1)))
    except (TypeError, ValueError):
        pagina = 1
    desde_usuarios = 'FROM bitacora b LEFT JOIN usuarios u ON u.id_usuario = b.fk_usuario'
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT COUNT(*) {desde_usuarios} WHERE {where}', params)
        total = cursor.fetchone()[0]
        paginas = max(1, -(-total // BITACORA_POR_PAGINA))
        pagina = min(pagina, paginas)
        cursor.execute(f"""
            SELECT b.fecha, b.accion, b.tabla_afectada, b.registro_afectado, b.detalle,
                   u.nombre, u.apellido_paterno, b.ip, b.fk_usuario
            {desde_usuarios}
            WHERE {where}
            ORDER BY b.fecha DESC, b.id_bitacora DESC
            LIMIT %s OFFSET %s
        """, params + [BITACORA_POR_PAGINA, (pagina - 1) * BITACORA_POR_PAGINA])
        sin_nombre = 'Desconocido' if accesos else 'Sistema'
        filas = [{'fecha': r[0], 'accion': r[1], 'tabla': r[2], 'registro': r[3],
                  'detalle': r[4] or '—', 'ip': r[7] or '—',
                  'usuario': ' '.join(p for p in r[5:7] if p) or (r[8] if accesos and r[8] else sin_nombre)}
                 for r in cursor.fetchall()]
    filtrado = any(request.GET.get(campo) for campo in ('q', 'accion', 'modulo', 'desde', 'hasta'))
    return filas, {'total': total, 'pagina': pagina, 'paginas': paginas, 'filtrado': filtrado}


@login_requerido
@rol_requerido('ti1')
def configuracion_bitacora(request, tipo):
    if tipo not in ('historial', 'accesos'):
        raise Http404
    if not _niveles_sesion(request).get('consultar'):
        return JsonResponse({'error': 'No tienes permiso de consulta.'}, status=403)
    filas, paginacion = _pagina_bitacora(request, accesos=(tipo == 'accesos'))
    return _respuesta_filas(request, f'configuracion/_{tipo}.html',
                            {tipo: filas, f'{tipo}_pag': paginacion}, paginacion)


MANUALES = OrderedDict([
    ('usuario', {'titulo': 'Manual de Usuario', 'roles': None,
                 'descripcion': 'Cómo levantar tickets, darles seguimiento y usar los servicios del sistema.'}),
    ('ti',      {'titulo': 'Manual de T.I.', 'roles': ('ti1',),
                 'descripcion': 'Operación completa del sistema para el área de T.I.'}),
    ('sala',    {'titulo': 'Manual de Sala de Juntas', 'roles': ROLES_RESERVACIONES,
                 'descripcion': 'Cómo apartar, autorizar y administrar el proyector y las salas.'}),
])
MAX_MANUAL = 20 * 1024 * 1024


def _manual_permitido(request, clave):
    manual = MANUALES.get(clave)
    return manual is not None and (
        manual['roles'] is None or request.session.get('usuario_rol_id') in manual['roles'])


def _manuales_visibles(request):
    """Catálogo de manuales con los datos del PDF subido, sin el archivo."""
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT m.clave, m.nombre_archivo, m.tamano, m.fecha, u.nombre, u.apellido_paterno
            FROM manuales m
            LEFT JOIN usuarios u ON u.id_usuario = m.fk_usuario
        """)
        subidos = {r[0]: r[1:] for r in cursor.fetchall()}
    lista = []
    for clave, manual in MANUALES.items():
        if not _manual_permitido(request, clave):
            continue
        fila = subidos.get(clave)
        lista.append({
            'clave': clave, **manual,
            'archivo': fila[0] if fila else None,
            'tamano': fila[1] if fila else 0,
            'fecha': fila[2] if fila else None,
            'subido_por': ' '.join(p for p in fila[3:5] if p) if fila else '',
        })
    return lista


def _leer_pdf(archivo):
    """Devuelve (bytes, error). Igual que _leer_foto: valida peso y firma
    binaria real, no solo la extensión que manda el navegador."""
    if not archivo:
        return None, 'Selecciona un archivo PDF.'
    if not archivo.name.lower().endswith('.pdf'):
        return None, f'El archivo "{archivo.name}" no es un PDF.'
    if archivo.size > MAX_MANUAL:
        return None, f'El archivo "{archivo.name}" pesa más de 20 MB.'
    datos = archivo.read()
    if b'%PDF-' not in datos[:1024]:
        return None, f'El archivo "{archivo.name}" no es un PDF válido.'
    return datos, None


@login_requerido
@nivel_requerido('consultar')
def manuales_lista(request):
    return render(request, 'manuales/lista.html', {'manuales': _manuales_visibles(request)})


@login_requerido
@nivel_requerido('consultar')
def manual_ver(request, clave):
    if not _manual_permitido(request, clave):
        raise Http404
    with connection.cursor() as cursor:
        cursor.execute("SELECT archivo FROM manuales WHERE clave = %s", [clave])
        row = cursor.fetchone()
    if not row:
        raise Http404
    response = HttpResponse(bytes(row[0]), content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="manual-{clave}.pdf"'
    response['Cache-Control'] = 'private, no-store'
    return response


@login_requerido
@rol_requerido('ti1')
def manual_subir(request, clave):
    if request.method != 'POST' or clave not in MANUALES:
        return redirect('configuracion')
    titulo = MANUALES[clave]['titulo']
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM manuales WHERE clave = %s", [clave])
        existe = cursor.fetchone() is not None
    if not _niveles_sesion(request).get('modificar' if existe else 'crear'):
        messages.error(request, 'Sin nivel de acceso.')
        return redirect('configuracion')
    archivo = request.FILES.get('archivo')
    datos, error = _leer_pdf(archivo)
    if error:
        messages.error(request, error)
        return redirect('configuracion')
    nombre = os.path.basename(archivo.name)[:150]
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("""
            INSERT INTO manuales (clave, archivo, nombre_archivo, tamano, fk_usuario, fecha)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (clave) DO UPDATE SET
                archivo = EXCLUDED.archivo, nombre_archivo = EXCLUDED.nombre_archivo,
                tamano = EXCLUDED.tamano, fk_usuario = EXCLUDED.fk_usuario, fecha = EXCLUDED.fecha
        """, [clave, datos, nombre, len(datos), request.session.get('usuario_id'), datetime.now()])
        _bitacora(cursor, request, 'MODIFICA' if existe else 'ALTA', 'manuales', clave,
                  f'{titulo} | {nombre} | {len(datos)} bytes')
    messages.success(request, f'{titulo} {"actualizado" if existe else "subido"} correctamente.')
    return redirect('configuracion')


@login_requerido
@rol_requerido('ti1')
@nivel_requerido('eliminar')
def manual_eliminar(request, clave):
    if request.method != 'POST' or clave not in MANUALES:
        return redirect('configuracion')
    titulo = MANUALES[clave]['titulo']
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("DELETE FROM manuales WHERE clave = %s RETURNING nombre_archivo", [clave])
        row = cursor.fetchone()
        if row:
            _bitacora(cursor, request, 'ELIMINA', 'manuales', clave, f'{titulo} | {row[0]}')
    if row:
        messages.success(request, f'{titulo} eliminado correctamente.')
    else:
        messages.error(request, f'{titulo} no tiene un PDF cargado.')
    return redirect('configuracion')

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('crear')
def nivel_guardar(request):
    if request.method != 'POST':
        return redirect('configuracion')
    id_nivel    = _texto(request, 'id_nivel', 5)
    descripcion = _texto(request, 'descripcion', 100)
    estatus     = _opcion(request.POST.get('estatus'), ESTATUS_VALIDOS, 'ACT')
    consultar   = 1 if request.POST.get('consultar') else 0
    crear       = 1 if request.POST.get('crear')     else 0
    modificar   = 1 if request.POST.get('modificar') else 0
    eliminar    = 1 if request.POST.get('eliminar')  else 0
    exportar    = 1 if request.POST.get('exportar')  else 0
    importar    = 1 if request.POST.get('importar')  else 0
    if not id_nivel or not descripcion:
        messages.error(request, 'ID Nivel y Descripción son obligatorios.')
        return redirect('configuracion')
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("""
            INSERT INTO cat_nivel
              (id_nivel, descripcion, estatus, consultar, crear, modificar, eliminar, exportar, importar)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, [id_nivel, descripcion, estatus, consultar, crear, modificar, eliminar, exportar, importar])
        _bitacora(cursor, request, 'ALTA', 'cat_nivel', id_nivel,
                  f'{descripcion} | c{consultar}r{crear}m{modificar}e{eliminar}x{exportar}i{importar}')
    messages.success(request, f'Nivel "{descripcion}" creado correctamente.')
    return redirect('configuracion')

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('modificar')
def nivel_actualizar(request, id_nivel):
    if request.method != 'POST':
        return redirect('configuracion')
    descripcion = _texto(request, 'descripcion', 100)
    estatus     = _opcion(request.POST.get('estatus'), ESTATUS_VALIDOS, 'ACT')
    consultar   = 1 if request.POST.get('consultar') else 0
    crear       = 1 if request.POST.get('crear')     else 0
    modificar   = 1 if request.POST.get('modificar') else 0
    eliminar    = 1 if request.POST.get('eliminar')  else 0
    exportar    = 1 if request.POST.get('exportar')  else 0
    importar    = 1 if request.POST.get('importar')  else 0
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("""
            UPDATE cat_nivel SET
              descripcion=%s, estatus=%s, consultar=%s, crear=%s,
              modificar=%s, eliminar=%s, exportar=%s, importar=%s
            WHERE id_nivel=%s
        """, [descripcion, estatus, consultar, crear, modificar, eliminar, exportar, importar, id_nivel])
        _bitacora(cursor, request, 'MODIFICA', 'cat_nivel', id_nivel,
                  f'{descripcion} | c{consultar}r{crear}m{modificar}e{eliminar}x{exportar}i{importar}')
    messages.success(request, f'Nivel "{descripcion}" actualizado correctamente.')
    return redirect('configuracion')

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('crear')
def permiso_guardar(request):
    if request.method != 'POST':
        return redirect('configuracion')
    id_permiso  = _texto(request, 'id_permiso', 5)
    descripcion = _texto(request, 'descripcion', 100)
    estatus     = _opcion(request.POST.get('estatus'), ESTATUS_VALIDOS, 'ACT')
    id_nivel    = _texto(request, 'id_nivel', 5) or None
    if not id_permiso or not descripcion:
        messages.error(request, 'ID Permiso y Descripción son obligatorios.')
        return redirect('configuracion')
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("""
            INSERT INTO cat_permisos (id_permiso, descripcion, estatus, id_nivel)
            VALUES (%s,%s,%s,%s)
        """, [id_permiso, descripcion, estatus, id_nivel])
        _bitacora(cursor, request, 'ALTA', 'cat_permisos', id_permiso,
                  f'{descripcion} | nivel {id_nivel}')
    messages.success(request, f'Permiso "{descripcion}" creado correctamente.')
    return redirect('configuracion')

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('modificar')
def permiso_actualizar(request, id_permiso):
    if request.method != 'POST':
        return redirect('configuracion')
    descripcion = _texto(request, 'descripcion', 100)
    estatus     = _opcion(request.POST.get('estatus'), ESTATUS_VALIDOS, 'ACT')
    id_nivel    = _texto(request, 'id_nivel', 5) or None
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("""
            UPDATE cat_permisos SET descripcion=%s, estatus=%s, id_nivel=%s
            WHERE id_permiso=%s
        """, [descripcion, estatus, id_nivel, id_permiso])
        _bitacora(cursor, request, 'MODIFICA', 'cat_permisos', id_permiso,
                  f'{descripcion} | nivel {id_nivel}')
    messages.success(request, f'Permiso "{descripcion}" actualizado correctamente.')
    return redirect('configuracion')

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('crear')
def rol_guardar(request):
    if request.method != 'POST':
        return redirect('configuracion')
    id_rol      = request.POST.get('id_rol', '').strip()
    descripcion = _texto(request, 'descripcion', 100)
    estatus     = _opcion(request.POST.get('estatus'), ESTATUS_VALIDOS, 'ACT')
    id_permiso  = _texto(request, 'id_permiso', 5) or None
    if not id_rol or not descripcion:
        messages.error(request, 'ID Rol y Descripción son obligatorios.')
        return redirect('configuracion')
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("""
            INSERT INTO cat_roles (id_rol, descripcion, estatus, fk_permisos)
            VALUES (%s,%s,%s,%s)
        """, [id_rol, descripcion, estatus, id_permiso])
        _bitacora(cursor, request, 'ALTA', 'cat_roles', id_rol,
                  f'{descripcion} | permiso {id_permiso}')
    messages.success(request, f'Rol "{descripcion}" creado correctamente.')
    return redirect('configuracion')

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('modificar')
def rol_actualizar(request, id_rol):
    if request.method != 'POST':
        return redirect('configuracion')
    descripcion = _texto(request, 'descripcion', 100)
    estatus     = _opcion(request.POST.get('estatus'), ESTATUS_VALIDOS, 'ACT')
    id_permiso  = _texto(request, 'id_permiso', 5) or None
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("""
            UPDATE cat_roles SET descripcion=%s, estatus=%s, fk_permisos=%s
            WHERE id_rol=%s
        """, [descripcion, estatus, id_permiso, id_rol])
        _bitacora(cursor, request, 'MODIFICA', 'cat_roles', id_rol,
                  f'{descripcion} | permiso {id_permiso}')
    messages.success(request, f'Rol "{descripcion}" actualizado correctamente.')
    return redirect('configuracion')

# --- Puestos (niveles de empresa que se imprimen en los reportes) — solo T.I ---

@login_requerido
@rol_requerido('ti1')
def puestos_lista(request):
    if not _niveles_sesion(request).get('consultar'):
        return render(request, 'configuracion/puestos.html', {'puestos': []})
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT id_puesto, nombre_puesto, estatus, fecha_creacion
            FROM cat_puestos ORDER BY nombre_puesto
        """)
        puestos = [{'id_puesto': r[0], 'nombre_puesto': r[1], 'estatus': r[2], 'fecha_creacion': r[3]}
                   for r in cursor.fetchall()]
    ctx = {
        'puestos': puestos,
    }
    return render(request, 'configuracion/puestos.html', ctx)

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('crear')
def puesto_guardar(request):
    if request.method != 'POST':
        return redirect('puestos_lista')
    nombre_puesto = _texto(request, 'nombre_puesto', 100)
    if not nombre_puesto:
        messages.error(request, 'El nombre del puesto es obligatorio.')
        return redirect('puestos_lista')
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM cat_puestos WHERE UPPER(nombre_puesto) = UPPER(%s)", [nombre_puesto])
        if cursor.fetchone():
            messages.error(request, f'Ya existe un puesto llamado "{nombre_puesto}".')
            return redirect('puestos_lista')
        cursor.execute("INSERT INTO cat_puestos (nombre_puesto) VALUES (%s) RETURNING id_puesto",
                       [nombre_puesto])
        nuevo_id = cursor.fetchone()[0]
        _bitacora(cursor, request, 'ALTA', 'cat_puestos', nuevo_id,
                  f'{nombre_puesto}')
    messages.success(request, f'Puesto "{nombre_puesto}" creado correctamente.')
    return redirect('puestos_lista')

@login_requerido
@rol_requerido('ti1')
@nivel_requerido('modificar')
def puesto_actualizar(request, id_puesto):
    if request.method != 'POST':
        return redirect('puestos_lista')
    nombre_puesto = _texto(request, 'nombre_puesto', 100)
    estatus = _opcion(request.POST.get('estatus'), ESTATUS_VALIDOS, 'ACT')
    if not nombre_puesto:
        messages.error(request, 'El nombre del puesto es obligatorio.')
        return redirect('puestos_lista')
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM cat_puestos WHERE UPPER(nombre_puesto) = UPPER(%s) AND id_puesto != %s",
                       [nombre_puesto, id_puesto])
        if cursor.fetchone():
            messages.error(request, f'Ya existe un puesto llamado "{nombre_puesto}".')
            return redirect('puestos_lista')
        cursor.execute("""
            UPDATE cat_puestos SET nombre_puesto=%s, estatus=%s, fecha_modificacion=%s
            WHERE id_puesto=%s
        """, [nombre_puesto, estatus, datetime.now(), id_puesto])
        _bitacora(cursor, request, 'MODIFICA', 'cat_puestos', id_puesto,
                  f'{nombre_puesto} | estatus {estatus}')
    messages.success(request, f'Puesto "{nombre_puesto}" actualizado correctamente.')
    return redirect('puestos_lista')
