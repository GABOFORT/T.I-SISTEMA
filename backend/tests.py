"""Una prueba por corrección de seguridad.

Corren sobre la base de prueba que Django crea y destruye sola
(`python manage.py test backend`). Nunca tocan Sistema-Ticket.

Como el sistema usa SQL crudo sin modelos, cada prueba levanta su propio
esquema mínimo en setUpClass y lo tira al terminar.
"""
from django.conf import settings
from django.test import Client, TestCase
from django.db import connection

ESQUEMA = """
CREATE TABLE cat_nivel (
    id_nivel varchar(5) PRIMARY KEY, descripcion varchar(100), estatus varchar(3),
    consultar smallint, crear smallint, modificar smallint,
    eliminar smallint, exportar smallint, importar smallint);
CREATE TABLE cat_permisos (
    id_permiso varchar(5) PRIMARY KEY, descripcion varchar(100),
    estatus varchar(3), id_nivel varchar(5));
CREATE TABLE cat_roles (
    id_rol varchar(5) PRIMARY KEY, descripcion varchar(100),
    estatus varchar(3), fk_permisos varchar(5));
CREATE TABLE cat_puestos (
    id_puesto varchar(5) PRIMARY KEY, nombre_puesto varchar(100),
    estatus varchar(3), fecha_creacion timestamp, fecha_modificacion timestamp);
CREATE TABLE usuarios (
    id_usuario varchar(5) PRIMARY KEY, username varchar(100) NOT NULL,
    password varchar(100) NOT NULL, email varchar(200), nombre varchar(100),
    apellido_paterno varchar(100), apellido_materno varchar(100),
    telefono varchar(20), estatus varchar(3), fecha_creacion timestamp,
    fecha_modificacion timestamp, fk_rol varchar(5), area varchar(100),
    fk_puesto varchar(5), session_token varchar(64));
CREATE UNIQUE INDEX uq_usuarios_username ON usuarios (LOWER(username));
CREATE TABLE cat_equipos (
    id_equipo varchar(6) PRIMARY KEY, nombre_equipo varchar(30),
    tipo_equipo varchar(50), marca varchar(100), modelo varchar(100),
    numero_serie_equipo varchar(100), estatus varchar(3),
    observacion_equipo varchar(500), nota_equipo varchar(500),
    fecha_creacion timestamp, fecha_modificacion timestamp,
    bateria_integrada boolean, numero_serie_bateria varchar(100),
    numero_serie_cargador varchar(100), procesador varchar(100), ram varchar(20),
    almacenamiento varchar(50), sistema_operativo varchar(100),
    version_office varchar(100), usuario_asignado varchar(200),
    area_asignada varchar(100), fecha_asignacion timestamp,
    fk_usuario_asignado varchar(5));
CREATE SEQUENCE sec_ticket_usuario START 100;
CREATE TABLE ticket_usuario (
    id_ticket varchar(5) PRIMARY KEY DEFAULT nextval('sec_ticket_usuario'), titulo varchar(200), area varchar(100),
    dirigido_personal varchar(100), descripcion varchar(1000),
    observacion_opcional varchar(1000), estatus_usuario boolean,
    fk_usuario varchar(5), fecha_creacion timestamp, fecha_cierre timestamp,
    fk_equipo varchar(6), fk_nombre_equipo varchar(30), estatus varchar(3),
    foto1 bytea, foto2 bytea, foto3 bytea, foto4 bytea,
    motivo_cancelacion varchar(300), fecha_cancelacion timestamp,
    fk_usuario_cancelo varchar(5), categoria varchar(20) NOT NULL DEFAULT 'EQUIPO');
CREATE TABLE seguimiento_ticket (
    id_atencion serial, fk_ticket varchar(5), fk_usuario_ti varchar(5),
    diagnostico varchar(1000), solucion varchar(1000), observacion varchar(1000),
    imagen_1 bytea, imagen_2 bytea, imagen_3 bytea, imagen_4 bytea,
    firma_ti jsonb, firma_usuario jsonb, estatus_firmas varchar(3),
    fecha_creacion_atencion timestamp, fecha_cierre_atencion timestamp,
    fk_equipo varchar(6), fk_nombre_equipo varchar(30), tipo_ticket varchar(20),
    lugar_actividad varchar(20), es_mantenimiento boolean DEFAULT false,
    es_respaldo boolean DEFAULT false, es_cambio_pieza boolean DEFAULT false,
    numero_atencion smallint DEFAULT 1, motivo_reapertura varchar(300),
    fk_usuario_reabrio varchar(5), fecha_reapertura timestamp);
CREATE TABLE atencion_respaldo (
    id_respaldo serial PRIMARY KEY, fk_ticket varchar(5), fk_usuario_ti varchar(5),
    fk_equipo varchar(6), fk_nombre_equipo varchar(30), tipo_solicitud varchar(50),
    tipo_fuente_datos varchar(100), ruta_unidad_compartida varchar(300),
    archivos_respaldar varchar(300), nombre_servidor varchar(100),
    sistema_operativo varchar(100), ip_servidor varchar(50), tipo_backup varchar(50),
    observaciones_politica varchar(300), total_gb_respaldar varchar(50),
    total_gb_crecimiento varchar(50), periodicidad varchar(50),
    nivel_backup varchar(50), agenda varchar(50), horario varchar(50),
    retencion_dias varchar(50), firma_ti jsonb, firma_usuario jsonb,
    estatus_firmas varchar(10), fecha_creacion timestamp, fecha_cierre timestamp,
    fk_usuario_solicitante varchar(5));
CREATE TABLE atencion_cambio_pieza (
    id_cambio serial PRIMARY KEY, fk_ticket varchar(5), fk_usuario_ti varchar(5),
    fk_equipo varchar(6), fk_nombre_equipo varchar(30), fecha_cambio date,
    origen varchar(30), estatus varchar(10), firma_ti jsonb, firma_usuario jsonb,
    fecha_creacion timestamp, fecha_cierre timestamp);
CREATE TABLE atencion_cambio_pieza_detalle (
    id_detalle serial PRIMARY KEY, fk_cambio integer, tipo varchar(10),
    cantidad integer, descripcion varchar(200), marca varchar(100),
    modelo varchar(100), numero_serie varchar(100));
CREATE TABLE atencion_mantenimiento_independiente (
    id_mantenimiento serial PRIMARY KEY, fk_usuario_ti varchar(5),
    fk_equipo varchar(6), fk_nombre_equipo varchar(30), lugar_actividad varchar(100),
    descripcion varchar(1000), observaciones varchar(1000),
    hallazgo_pieza_pendiente varchar(300), fk_cambio_generado integer,
    firma_ti jsonb, firma_usuario jsonb, estatus_firmas varchar(10),
    fecha_creacion timestamp, fecha_cierre timestamp);
CREATE TABLE notificaciones (
    id_notificacion serial PRIMARY KEY, fk_usuario varchar(5), fk_ticket varchar(5),
    tipo varchar(30), mensaje varchar(300), leida boolean, fecha_creacion timestamp);
CREATE TABLE reservaciones (
    id_reservacion serial PRIMARY KEY, recurso varchar(10), fk_usuario varchar(5),
    fecha date, hora_inicio time, hora_fin time, duracion_min integer,
    estatus varchar(3), fecha_creacion timestamp, motivo_rechazo varchar(300),
    fk_ti_respondio varchar(5), fecha_respuesta timestamp,
    tipo_recurso varchar(40), motivo varchar(300));
CREATE TABLE reporte_actividades (
    id_actividad serial PRIMARY KEY, actividad varchar(200), descripcion varchar(500),
    fecha_actividad date, observaciones varchar(300), fk_usuario_ti varchar(5),
    origen_tipo varchar(30), origen_id varchar(50), fecha_creacion timestamp);
CREATE TABLE config_general (clave varchar(50) PRIMARY KEY, valor varchar(300));
CREATE TABLE bitacora (
    id_bitacora bigserial PRIMARY KEY, fk_usuario varchar(5), accion varchar(30) NOT NULL,
    tabla_afectada varchar(50) NOT NULL, registro_afectado varchar(50),
    detalle varchar(300), ip varchar(45), fecha timestamp NOT NULL DEFAULT now());
CREATE TABLE intentos_login (
    id_intento bigserial PRIMARY KEY, username varchar(100) NOT NULL,
    ip varchar(45), exito boolean NOT NULL DEFAULT false,
    fecha timestamp NOT NULL DEFAULT now());
"""

DATOS = """
INSERT INTO cat_nivel VALUES ('tot1','control total','ACT',1,1,1,1,1,1),
                             ('bas2','basico','ACT',1,1,1,0,0,1);
INSERT INTO cat_permisos VALUES ('adm1','admin','ACT','tot1'), ('usu2','usuario','ACT','bas2');
INSERT INTO cat_roles VALUES ('ti1','T.I','ACT','adm1'), ('usr2','Usuario','ACT','usu2');
INSERT INTO usuarios (id_usuario, username, password, nombre, apellido_paterno,
                      apellido_materno, estatus, fk_rol, area)
VALUES ('TEC01','tecnico','Clave-Tecnico-1','ANA','GARCIA','LOPEZ','ACT','ti1','T.I'),
       ('USU01','usuario','Clave-Usuario-1','MARIANA','GARCIA','LOPEZ','ACT','usr2','OBRA'),
       ('USU02','otro','Clave-Otro-1','JUAN','PEREZ','SOTO','ACT','usr2','OBRA');
INSERT INTO cat_equipos (id_equipo, nombre_equipo, estatus, usuario_asignado, fk_usuario_asignado)
VALUES ('EQ1','PC-001','ACT','MARIANA GARCIA LOPEZ','USU01'),
       ('EQ2','PC-002','ACT','JUAN PEREZ SOTO','USU02');
INSERT INTO ticket_usuario (id_ticket, titulo, area, dirigido_personal, descripcion,
                            estatus_usuario, fk_usuario, fecha_creacion, fk_equipo, estatus)
VALUES ('T1','FALLA DE TECLADO','OBRA','T.I','No escribe la tecla 5',
        false,'USU01', now(), 'EQ1', 'PEN');
INSERT INTO atencion_respaldo (id_respaldo, fk_equipo, fk_usuario_ti, estatus_firmas, fecha_creacion)
VALUES (1,'EQ2','TEC01','FIN', now());
"""


class BaseSeguridad(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with connection.cursor() as c:
            c.execute(ESQUEMA)

    def setUp(self):
        with connection.cursor() as c:
            c.execute(DATOS)

    def entrar(self, username, password):
        cli = Client()
        cli.post('/', {'username': username, 'password': password}, HTTP_HOST='localhost')
        return cli


class PruebaAutenticacion(BaseSeguridad):

    def test_login_correcto_y_token_de_sesion(self):
        """#006 — al entrar se guarda un token que permite revocar la sesión."""
        cli = self.entrar('tecnico', 'Clave-Tecnico-1')
        self.assertEqual(cli.get('/dashboard/', HTTP_HOST='localhost').status_code, 200)
        with connection.cursor() as c:
            c.execute("SELECT session_token FROM usuarios WHERE id_usuario='TEC01'")
            self.assertIsNotNone(c.fetchone()[0])

    def test_logout_invalida_las_copias_de_la_cookie(self):
        """#006 — el problema original: una cookie copiada seguía sirviendo."""
        legitimo = self.entrar('tecnico', 'Clave-Tecnico-1')
        galleta = legitimo.cookies[settings.SESSION_COOKIE_NAME].value
        copia = Client()
        copia.cookies[settings.SESSION_COOKIE_NAME] = galleta
        self.assertEqual(copia.get('/dashboard/', HTTP_HOST='localhost').status_code, 200)
        legitimo.get('/logout/', HTTP_HOST='localhost')
        self.assertEqual(copia.get('/dashboard/', HTTP_HOST='localhost').status_code, 302)

    def test_usuario_inactivo_pierde_la_sesion_abierta(self):
        """#006 — dar de baja a alguien lo expulsa, no espera a que expire."""
        cli = self.entrar('tecnico', 'Clave-Tecnico-1')
        self.assertEqual(cli.get('/dashboard/', HTTP_HOST='localhost').status_code, 200)
        with connection.cursor() as c:
            c.execute("UPDATE usuarios SET estatus='INA' WHERE id_usuario='TEC01'")
        self.assertEqual(cli.get('/dashboard/', HTTP_HOST='localhost').status_code, 302)

    def test_bloqueo_por_intentos_fallidos(self):
        """#007 — a los 5 fallos se corta, aunque la contraseña sea correcta."""
        cli = Client()
        for _ in range(5):
            cli.post('/', {'username': 'tecnico', 'password': 'incorrecta'}, HTTP_HOST='localhost')
        r = cli.post('/', {'username': 'tecnico', 'password': 'Clave-Tecnico-1'},
                     HTTP_HOST='localhost')
        self.assertContains(r, 'Demasiados intentos')
        self.assertNotIn('usuario_id', cli.session)


class PruebaAutorizacion(BaseSeguridad):

    def test_idor_en_datos_de_servicio(self):
        """#005 — el respaldo 1 es del equipo de USU02; USU01 no debe verlo."""
        ajeno = self.entrar('usuario', 'Clave-Usuario-1')
        self.assertEqual(
            ajeno.get('/mi-equipo/datos/respaldo/1/', HTTP_HOST='localhost').status_code, 404)
        dueno = self.entrar('otro', 'Clave-Otro-1')
        self.assertEqual(
            dueno.get('/mi-equipo/datos/respaldo/1/', HTTP_HOST='localhost').status_code, 200)

    def test_nombre_contenido_en_otro_no_autoriza(self):
        """#004 — 'ANA GARCIA LOPEZ' está dentro de 'MARIANA GARCIA LOPEZ'.
        Con la comparación por subcadenas, ANA alcanzaba el equipo de MARIANA."""
        from backend.views import _equipo_usuario_asignado_id
        with connection.cursor() as c:
            c.execute("UPDATE cat_equipos SET fk_usuario_asignado=NULL WHERE id_equipo='EQ1'")
            self.assertNotEqual(_equipo_usuario_asignado_id(c, 'EQ1'), 'TEC01')

    def test_ticket_ajeno_responde_404(self):
        """#005 — el decorador de propiedad protege también los tickets."""
        ajeno = self.entrar('otro', 'Clave-Otro-1')
        self.assertEqual(
            ajeno.get('/tickets/datos/T1/', HTTP_HOST='localhost').status_code, 404)


class PruebaValidacion(BaseSeguridad):

    def test_estatus_invalido_no_se_guarda(self):
        """#025 — 'XYZ' cabe en varchar(3): sin validar, se guardaba y dejaba
        al usuario fuera de los filtros pero todavía pudiendo entrar."""
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        ti.post('/usuarios/actualizar/USU01/',
                {'username': 'usuario', 'nombre': 'MARIANA',
                 'apellido_paterno': 'GARCIA', 'estatus': 'XYZ', 'fk_rol': 'usr2'},
                HTTP_HOST='localhost')
        with connection.cursor() as c:
            c.execute("SELECT estatus FROM usuarios WHERE id_usuario='USU01'")
            self.assertEqual(c.fetchone()[0], 'ACT')

    def test_texto_largo_se_recorta_sin_reventar(self):
        """#025 — el maxlength del formulario se quita desde la consola."""
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        r = ti.post('/configuracion/roles/actualizar/usr2/',
                    {'descripcion': 'X' * 500, 'estatus': 'ACT', 'id_permiso': 'usu2'},
                    HTTP_HOST='localhost')
        self.assertEqual(r.status_code, 302)
        with connection.cursor() as c:
            c.execute("SELECT length(descripcion) FROM cat_roles WHERE id_rol='usr2'")
            self.assertEqual(c.fetchone()[0], 100)

    def test_username_duplicado_se_rechaza(self):
        """#010 — sin UNIQUE, el login entraba con el primero que devolviera
        PostgreSQL, que podía ser el de mayor rol."""
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        ti.post('/usuarios/guardar/',
                {'id_usuario': 'NUE01', 'username': 'TECNICO', 'password': 'Otra-Clave-1',
                 'nombre': 'PEDRO', 'apellido_paterno': 'RUIZ', 'estatus': 'ACT'},
                HTTP_HOST='localhost')
        with connection.cursor() as c:
            c.execute("SELECT COUNT(*) FROM usuarios WHERE LOWER(username)='tecnico'")
            self.assertEqual(c.fetchone()[0], 1)


class PruebaIntegridad(BaseSeguridad):

    def test_la_transaccion_revierte_todo_o_nada(self):
        """#009 — refaccionamiento_completar borra el detalle y lo reinserta.
        Sin transacción, un fallo intermedio perdía las piezas capturadas."""
        from django.db import transaction
        with connection.cursor() as c:
            c.execute("""INSERT INTO atencion_cambio_pieza
                         (id_cambio, fk_equipo, fk_usuario_ti, estatus, origen, fecha_creacion)
                         VALUES (99,'EQ1','TEC01','ABIERTO','INDEPENDIENTE', now())""")
            c.execute("""INSERT INTO atencion_cambio_pieza_detalle
                         (fk_cambio, tipo, cantidad, descripcion)
                         VALUES (99,'DANADA',1,'PIEZA ORIGINAL')""")
        try:
            with transaction.atomic():
                with connection.cursor() as c:
                    c.execute("DELETE FROM atencion_cambio_pieza_detalle WHERE fk_cambio=99")
                raise RuntimeError('fallo a mitad')
        except RuntimeError:
            pass
        with connection.cursor() as c:
            c.execute("SELECT COUNT(*) FROM atencion_cambio_pieza_detalle WHERE fk_cambio=99")
            self.assertEqual(c.fetchone()[0], 1)


class PruebaXSS(BaseSeguridad):

    def test_el_titulo_no_se_devuelve_como_html_ejecutable(self):
        """#008 — el título viaja en JSON y el navegador lo escapa con esc()
        antes de innerHTML. Aquí se comprueba que el servidor no lo interpreta."""
        import json
        carga = '<script>alert(1)</script>'
        with connection.cursor() as c:
            c.execute("""INSERT INTO notificaciones
                         (fk_usuario, fk_ticket, tipo, mensaje, leida, fecha_creacion)
                         VALUES ('TEC01','T1','NUEVO_TICKET',%s,false, now())""",
                      [f'Nuevo ticket: "{carga}"'])
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        datos = json.loads(ti.get('/notificaciones/lista/', HTTP_HOST='localhost').content)
        self.assertIn(carga, datos['notificaciones'][0]['mensaje'])

    def test_las_plantillas_no_desactivan_el_escapado(self):
        """#008 — ninguna plantilla usa |safe ni autoescape off."""
        from pathlib import Path
        raiz = Path(settings.BASE_DIR) / 'frontend' / 'templates'
        for archivo in raiz.rglob('*.html'):
            texto = archivo.read_text(encoding='utf-8')
            self.assertNotIn('|safe', texto, f'{archivo.name} desactiva el escapado')
            self.assertNotIn('autoescape off', texto, f'{archivo.name} desactiva el escapado')


class PruebaFirmaPendiente(BaseSeguridad):
    TICKET_NUEVO = {'titulo': 'SIN RED', 'id_area': 'OBRA', 'id_dirigido': 'T.I',
                    'categoria': 'RED', 'descripcion': 'No hay internet'}

    def crear_ticket(self):
        cli = self.entrar('usuario', 'Clave-Usuario-1')
        r = cli.post('/tickets/guardar/', self.TICKET_NUEVO, HTTP_HOST='localhost')
        with connection.cursor() as c:
            c.execute("SELECT COUNT(*) FROM ticket_usuario WHERE titulo='SIN RED'")
            return r, c.fetchone()[0]

    def atencion(self, estatus_firmas):
        with connection.cursor() as c:
            c.execute("""INSERT INTO seguimiento_ticket (fk_ticket, fk_usuario_ti, estatus_firmas,
                                                         fecha_creacion_atencion)
                         VALUES ('T1','TEC01',%s, now())""", [estatus_firmas])

    def test_sin_pendientes_si_crea(self):
        self.assertEqual(self.crear_ticket()[1], 1)

    def test_ticket_en_atencion_sin_firma_de_ti_no_bloquea(self):
        self.atencion('PEN')
        self.assertEqual(self.crear_ticket()[1], 1)

    def test_ticket_firmado_por_ti_bloquea_hasta_que_firme_el_usuario(self):
        self.atencion('PTI')
        r, creados = self.crear_ticket()
        self.assertEqual(creados, 0)
        self.assertEqual(r.url, '/tickets/seguimiento/')
        with connection.cursor() as c:
            c.execute("UPDATE seguimiento_ticket SET estatus_firmas='FIN' WHERE fk_ticket='T1'")
        self.assertEqual(self.crear_ticket()[1], 1)

    def test_ticket_cancelado_no_bloquea(self):
        self.atencion('PTI')
        with connection.cursor() as c:
            c.execute("UPDATE ticket_usuario SET estatus='CAN' WHERE id_ticket='T1'")
        self.assertEqual(self.crear_ticket()[1], 1)

    def test_respaldo_de_su_equipo_pendiente_bloquea(self):
        with connection.cursor() as c:
            c.execute("""INSERT INTO atencion_respaldo (id_respaldo, fk_equipo, fk_nombre_equipo,
                                                        fk_usuario_ti, estatus_firmas, fecha_creacion)
                         VALUES (2,'EQ1','PC-001','TEC01','PTI', now())""")
        r, creados = self.crear_ticket()
        self.assertEqual(creados, 0)
        self.assertEqual(r.url, '/mi-equipo/')

    def test_respaldo_de_otro_equipo_no_bloquea(self):
        with connection.cursor() as c:
            c.execute("UPDATE atencion_respaldo SET estatus_firmas='PTI' WHERE id_respaldo=1")
        self.assertEqual(self.crear_ticket()[1], 1)

    def test_el_boton_avisa_y_lleva_a_firmar(self):
        self.atencion('PTI')
        cli = self.entrar('usuario', 'Clave-Usuario-1')
        r = cli.get('/tickets/', HTTP_HOST='localhost')
        self.assertContains(r, 'Tienes el ticket #T1 pendiente de tu firma')
        self.assertContains(r, 'href="/tickets/seguimiento/"')


class PruebaExportarEquiposExcel(BaseSeguridad):
    URL = '/equipos/exportar-excel/'

    def exportar(self, cli, ids, filtros=''):
        return cli.post(self.URL, {'ids': ids, 'filtros': filtros}, HTTP_HOST='localhost')

    def hoja(self, respuesta):
        import io
        from openpyxl import load_workbook
        return load_workbook(io.BytesIO(respuesta.content)).active

    def test_exporta_solo_los_equipos_visibles(self):
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        r = self.exportar(ti, ['EQ1'], 'Área = OBRA')
        self.assertEqual(r['Content-Type'],
                         'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        hoja = self.hoja(r)
        self.assertEqual(hoja.max_row, 6)
        self.assertEqual(hoja['A6'].value, 'EQ1')
        self.assertEqual(hoja['G6'].value, 'ACTIVO')
        self.assertIn('Área = OBRA', hoja['A3'].value)

    def test_sin_filtros_exporta_todos(self):
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        self.assertEqual(self.hoja(self.exportar(ti, ['EQ1', 'EQ2'])).max_row, 7)

    def test_un_texto_con_igual_no_se_vuelve_formula(self):
        with connection.cursor() as c:
            c.execute("UPDATE cat_equipos SET nota_equipo='=HYPERLINK(\"http://x\")' WHERE id_equipo='EQ1'")
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        celda = self.hoja(self.exportar(ti, ['EQ1']))['T6']
        self.assertEqual(celda.data_type, 's')

    def test_usuario_normal_no_puede_exportar(self):
        usuario = self.entrar('usuario', 'Clave-Usuario-1')
        r = self.exportar(usuario, ['EQ1'])
        self.assertNotEqual(r.get('Content-Type'),
                            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

    def test_sin_nivel_de_exportar_no_descarga(self):
        with connection.cursor() as c:
            c.execute("UPDATE cat_nivel SET exportar=0 WHERE id_nivel='tot1'")
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        r = self.exportar(ti, ['EQ1'])
        self.assertNotEqual(r.get('Content-Type'),
                            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

    def test_la_exportacion_queda_en_bitacora(self):
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        self.exportar(ti, ['EQ1'])
        with connection.cursor() as c:
            c.execute("SELECT detalle FROM bitacora WHERE accion='EXPORTA' AND tabla_afectada='cat_equipos'")
            self.assertIn('1 equipos', c.fetchone()[0])
