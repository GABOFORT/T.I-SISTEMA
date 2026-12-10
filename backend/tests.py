"""Una prueba por corrección de seguridad.

Corren sobre la base de prueba que Django crea y destruye sola
(`python manage.py test backend`). Nunca tocan Sistema-Ticket.

Como el sistema usa SQL crudo sin modelos, cada clase levanta en setUpClass la
estructura real de producción (esquema_produccion.sql: solo estructura, sin datos).
Si cambia la base de producción, se vuelve a exportar con:
  pg_dump --schema-only --no-owner --no-privileges --no-comments Sistema-Ticket
quitando las líneas SET, set_config, los comentarios y las que empiezan con barra invertida.
"""
from pathlib import Path

from django.conf import settings
from django.test import Client, TestCase
from django.db import connection

ESQUEMA = (Path(__file__).parent / 'esquema_produccion.sql').read_text(encoding='utf-8')

DATOS = """
INSERT INTO cat_nivel VALUES ('tot1','control total','ACT',1,1,1,1,1,1),
                             ('bas2','basico','ACT',1,1,1,0,0,1);
INSERT INTO cat_permisos VALUES ('adm1','admin','ACT','tot1'), ('usu2','usuario','ACT','bas2');
INSERT INTO cat_roles VALUES ('ti1','T.I','ACT','adm1'), ('usr2','Usuario','ACT','usu2'),
                             ('SAL01','RESERVACIONES','ACT','usu2');
INSERT INTO usuarios (id_usuario, username, password, nombre, apellido_paterno,
                      apellido_materno, estatus, fk_rol, area)
VALUES ('TEC01','tecnico','Clave-Tecnico-1','ANA','GARCIA','LOPEZ','ACT','ti1','T.I'),
       ('USU01','usuario','Clave-Usuario-1','MARIANA','GARCIA','LOPEZ','ACT','usr2','OBRA'),
       ('USU02','otro','Clave-Otro-1','JUAN','PEREZ','SOTO','ACT','usr2','OBRA'),
       ('SAL02','salas','Clave-Salas-1','LUISA','RAMOS','DIAZ','ACT','SAL01','GERENCIA');
INSERT INTO cat_equipos (id_equipo, nombre_equipo, estatus, usuario_asignado, fk_usuario_asignado)
VALUES ('EQ1','PC-001','ACT','MARIANA GARCIA LOPEZ','USU01'),
       ('EQ2','PC-002','ACT','JUAN PEREZ SOTO','USU02');
INSERT INTO ticket_usuario (id_ticket, titulo, area, dirigido_personal, descripcion,
                            estatus_usuario, fk_usuario, fecha_creacion, fk_equipo, estatus)
VALUES ('T1','FALLA DE TECLADO','OBRA','T.I','No escribe la tecla 5',
        false,'USU01', now(), 'EQ1', 'PEN');
INSERT INTO atencion_respaldo (id_respaldo, fk_equipo, fk_usuario_ti, tipo_solicitud, estatus_firmas, fecha_creacion)
VALUES (1,'EQ2','TEC01','ESPORADICO','FIN', now());
SELECT setval('sec_atencion_respaldo', 100);
"""


CAMBIOS_BD = Path(settings.BASE_DIR) / 'db' / 'cambios'


def aceptar_aviso(cursor, *ids_usuario):
    from backend.views import AVISO_CONFIDENCIALIDAD
    for id_usuario in ids_usuario:
        cursor.execute("""INSERT INTO aceptacion_aviso
                            (fk_usuario, version_aviso, huella_texto, texto_aceptado, firma, ip)
                          VALUES (%s, %s, repeat('0', 64), 'aviso', '{}', '127.0.0.1')""",
                       [id_usuario, AVISO_CONFIDENCIALIDAD['version']])


class BaseSeguridad(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with connection.cursor() as c:
            c.execute(ESQUEMA)
            for cambio in sorted(CAMBIOS_BD.glob('*.sql')):
                c.execute(cambio.read_text(encoding='utf-8'))

    def setUp(self):
        with connection.cursor() as c:
            c.execute(DATOS)
            aceptar_aviso(c, 'TEC01', 'USU01', 'USU02', 'SAL02')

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
                         VALUES ('99','EQ1','TEC01','ABIERTO','INDEPENDIENTE', now())""")
            c.execute("""INSERT INTO atencion_cambio_pieza_detalle
                         (fk_cambio, tipo, cantidad, descripcion)
                         VALUES ('99','DANADA',1,'PIEZA ORIGINAL')""")
        try:
            with transaction.atomic():
                with connection.cursor() as c:
                    c.execute("DELETE FROM atencion_cambio_pieza_detalle WHERE fk_cambio='99'")
                raise RuntimeError('fallo a mitad')
        except RuntimeError:
            pass
        with connection.cursor() as c:
            c.execute("SELECT COUNT(*) FROM atencion_cambio_pieza_detalle WHERE fk_cambio='99'")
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
                                                        fk_usuario_ti, tipo_solicitud, estatus_firmas,
                                                        fecha_creacion)
                         VALUES ('2','EQ1','PC-001','TEC01','ESPORADICO','PTI', now())""")
        r, creados = self.crear_ticket()
        self.assertEqual(creados, 0)
        self.assertEqual(r.url, '/mi-equipo/')

    def test_respaldo_de_otro_equipo_no_bloquea(self):
        with connection.cursor() as c:
            c.execute("UPDATE atencion_respaldo SET estatus_firmas='PTI' WHERE id_respaldo='1'")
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


class PruebaAvisoConfidencialidad(BaseSeguridad):
    FIRMA = '[[{"x":10,"y":10},{"x":40,"y":25}]]'

    def setUp(self):
        super().setUp()
        with connection.cursor() as c:
            c.execute("""INSERT INTO usuarios (id_usuario, username, password, nombre, apellido_paterno,
                                               estatus, fk_rol, area)
                         VALUES ('USU03','nuevo','Clave-Nuevo-1','LUIS','RAMOS','ACT','usr2','OBRA')""")
        self.cli = self.entrar('nuevo', 'Clave-Nuevo-1')

    def aceptar(self, **datos):
        envio = {'acepto': '1', 'firma_json': self.FIRMA,
                 'datos_equipo': '{"sistema":"Windows","version_sistema":"15.0.0","ajeno":"x"}'}
        envio.update(datos)
        return self.cli.post('/aviso-confidencialidad/', envio, HTTP_HOST='localhost',
                             HTTP_USER_AGENT='Navegador de prueba')

    def aceptaciones(self):
        with connection.cursor() as c:
            c.execute("SELECT COUNT(*) FROM aceptacion_aviso WHERE fk_usuario='USU03'")
            return c.fetchone()[0]

    def test_sin_aceptar_cualquier_pantalla_lleva_al_aviso(self):
        r = self.cli.get('/tickets/', HTTP_HOST='localhost')
        self.assertRedirects(r, '/aviso-confidencialidad/', fetch_redirect_response=False)
        self.assertContains(self.cli.get('/aviso-confidencialidad/', HTTP_HOST='localhost'),
                            'Aviso General de Confidencialidad y Uso de Credenciales')

    def test_sin_aceptar_el_sondeo_responde_403(self):
        r = self.cli.get('/tickets/actualizacion/', HTTP_HOST='localhost', HTTP_ACCEPT='application/json')
        self.assertEqual(r.status_code, 403)

    def test_sin_casilla_o_sin_firma_no_se_guarda(self):
        self.aceptar(acepto='')
        self.aceptar(firma_json='[]')
        self.aceptar(firma_json='no es json')
        self.assertEqual(self.aceptaciones(), 0)

    def test_aceptar_guarda_la_evidencia_y_libera_el_sistema(self):
        import hashlib
        import json
        from backend.views import _texto_aviso
        r = self.aceptar()
        self.assertRedirects(r, '/dashboard/', fetch_redirect_response=False)
        with connection.cursor() as c:
            c.execute("""SELECT huella_texto, texto_aceptado, firma, ip, navegador, datos_equipo
                         FROM aceptacion_aviso WHERE fk_usuario='USU03'""")
            huella, texto, firma, ip, navegador, datos = c.fetchone()
            firma, datos = json.loads(firma), json.loads(datos)
            c.execute("SELECT COUNT(*) FROM bitacora WHERE accion='ACEPTA_AVISO' AND registro_afectado='USU03'")
            self.assertEqual(c.fetchone()[0], 1)
        self.assertEqual(texto, _texto_aviso())
        self.assertEqual(huella, hashlib.sha256(texto.encode('utf-8')).hexdigest())
        self.assertEqual(firma['nombre'], 'LUIS RAMOS')
        self.assertEqual(firma['firma'], [[{'x': 10, 'y': 10}, {'x': 40, 'y': 25}]])
        self.assertEqual(ip, '127.0.0.1')
        self.assertEqual(navegador, 'Navegador de prueba')
        self.assertEqual(datos, {'sistema': 'Windows', 'version_sistema': '15.0.0'})
        self.assertEqual(self.cli.get('/tickets/', HTTP_HOST='localhost').status_code, 200)

    def test_una_sola_aceptacion_por_version(self):
        self.aceptar()
        self.assertRedirects(self.cli.get('/aviso-confidencialidad/', HTTP_HOST='localhost'),
                             '/dashboard/', fetch_redirect_response=False)
        self.aceptar()
        self.assertEqual(self.aceptaciones(), 1)

    def test_constancia_solo_para_ti(self):
        self.aceptar()
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        r = ti.get('/usuarios/constancia-aviso/USU03/', HTTP_HOST='localhost')
        self.assertContains(r, 'LUIS RAMOS')
        self.assertContains(r, 'Windows 11')
        self.assertContains(ti.get('/usuarios/', HTTP_HOST='localhost'), '/usuarios/constancia-aviso/USU03/')
        usuario = self.entrar('usuario', 'Clave-Usuario-1')
        r = usuario.get('/usuarios/constancia-aviso/USU03/', HTTP_HOST='localhost')
        self.assertEqual(r.status_code, 302)
        self.assertNotIn(b'LUIS RAMOS', r.content)

    def test_constancia_de_quien_no_ha_firmado_regresa_a_usuarios(self):
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        r = ti.get('/usuarios/constancia-aviso/USU03/', HTTP_HOST='localhost')
        self.assertRedirects(r, '/usuarios/', fetch_redirect_response=False)

    def test_el_usuario_con_constancia_no_se_puede_borrar(self):
        from django.db import IntegrityError, transaction
        self.aceptar()
        with self.assertRaises(IntegrityError), transaction.atomic(), connection.cursor() as c:
            c.execute("DELETE FROM usuarios WHERE id_usuario='USU03'")

    def test_equipo_en_red_ignora_direcciones_fuera_de_la_red_interna(self):
        from backend.views import _equipo_en_red
        self.assertEqual(_equipo_en_red('127.0.0.1'), (None, None))
        self.assertEqual(_equipo_en_red('8.8.8.8'), (None, None))
        self.assertEqual(_equipo_en_red('no-es-ip'), (None, None))


class PruebaManuales(BaseSeguridad):
    PDF = b'%PDF-1.4\n%prueba\n%%EOF'

    def subir(self, cli, clave, contenido=PDF, nombre='manual.pdf'):
        from django.core.files.uploadedfile import SimpleUploadedFile
        archivo = SimpleUploadedFile(nombre, contenido, content_type='application/pdf')
        return cli.post(f'/configuracion/manuales/subir/{clave}/', {'archivo': archivo},
                        HTTP_HOST='localhost')

    def guardado(self, clave):
        with connection.cursor() as c:
            c.execute("SELECT archivo, nombre_archivo FROM manuales WHERE clave=%s", [clave])
            return c.fetchone()

    def test_ti_sube_y_cambia_el_manual(self):
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        self.subir(ti, 'usuario')
        self.assertEqual(bytes(self.guardado('usuario')[0]), self.PDF)
        nuevo = b'%PDF-1.7\n%nuevo\n%%EOF'
        self.subir(ti, 'usuario', nuevo, 'version-2.pdf')
        archivo, nombre = self.guardado('usuario')
        self.assertEqual(bytes(archivo), nuevo)
        self.assertEqual(nombre, 'version-2.pdf')
        with connection.cursor() as c:
            c.execute("SELECT accion FROM bitacora WHERE tabla_afectada='manuales' ORDER BY id_bitacora")
            self.assertEqual([r[0] for r in c.fetchall()], ['ALTA', 'MODIFICA'])

    def test_ti_elimina_el_manual(self):
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        self.subir(ti, 'ti')
        ti.post('/configuracion/manuales/eliminar/ti/', HTTP_HOST='localhost')
        self.assertIsNone(self.guardado('ti'))
        with connection.cursor() as c:
            c.execute("SELECT 1 FROM bitacora WHERE accion='ELIMINA' AND registro_afectado='ti'")
            self.assertIsNotNone(c.fetchone())

    def test_rechaza_lo_que_no_es_pdf(self):
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        self.subir(ti, 'usuario', b'MZ\x90\x00ejecutable', 'manual.pdf')
        self.subir(ti, 'usuario', self.PDF, 'manual.exe')
        self.assertIsNone(self.guardado('usuario'))

    def test_rechaza_un_manual_que_no_existe(self):
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        self.subir(ti, 'otro')
        with connection.cursor() as c:
            c.execute("SELECT COUNT(*) FROM manuales")
            self.assertEqual(c.fetchone()[0], 0)

    def test_usuario_solo_ve_el_manual_de_usuario(self):
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        for clave in ('usuario', 'ti', 'sala'):
            self.subir(ti, clave)
        usuario = self.entrar('usuario', 'Clave-Usuario-1')
        r = usuario.get('/manuales/usuario/', HTTP_HOST='localhost')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r['Content-Type'], 'application/pdf')
        self.assertTrue(r['Content-Disposition'].startswith('inline'))
        self.assertEqual(usuario.get('/manuales/ti/', HTTP_HOST='localhost').status_code, 404)
        self.assertEqual(usuario.get('/manuales/sala/', HTTP_HOST='localhost').status_code, 404)
        lista = usuario.get('/manuales/', HTTP_HOST='localhost').content.decode()
        self.assertIn('Manual de Usuario', lista)
        self.assertNotIn('Manual de T.I.', lista)
        self.assertNotIn('Sala de Juntas</td>', lista)

    def test_ti_ve_los_tres_manuales(self):
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        for clave in ('usuario', 'ti', 'sala'):
            self.subir(ti, clave)
            self.assertEqual(ti.get(f'/manuales/{clave}/', HTTP_HOST='localhost').status_code, 200)

    def test_usuario_no_puede_subir_ni_eliminar(self):
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        self.subir(ti, 'usuario')
        usuario = self.entrar('usuario', 'Clave-Usuario-1')
        self.subir(usuario, 'usuario', b'%PDF-1.4\n%intruso', 'intruso.pdf')
        usuario.post('/configuracion/manuales/eliminar/usuario/', HTTP_HOST='localhost')
        self.assertEqual(bytes(self.guardado('usuario')[0]), self.PDF)

    def test_sin_nivel_de_eliminar_no_borra(self):
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        self.subir(ti, 'usuario')
        with connection.cursor() as c:
            c.execute("UPDATE cat_nivel SET eliminar=0 WHERE id_nivel='tot1'")
        ti.post('/configuracion/manuales/eliminar/usuario/', HTTP_HOST='localhost')
        self.assertIsNotNone(self.guardado('usuario'))

    def test_manual_sin_pdf_da_404(self):
        usuario = self.entrar('usuario', 'Clave-Usuario-1')
        self.assertEqual(usuario.get('/manuales/usuario/', HTTP_HOST='localhost').status_code, 404)

    def test_reservaciones_ve_el_manual_de_sala_y_no_el_de_ti(self):
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        self.subir(ti, 'sala')
        self.subir(ti, 'ti')
        salas = self.entrar('salas', 'Clave-Salas-1')
        self.assertEqual(salas.get('/manuales/sala/', HTTP_HOST='localhost').status_code, 200)
        self.assertEqual(salas.get('/manuales/ti/', HTTP_HOST='localhost').status_code, 404)
        self.assertEqual(self.entrar('usuario', 'Clave-Usuario-1')
                         .get('/manuales/sala/', HTTP_HOST='localhost').status_code, 404)

    def test_configuracion_muestra_la_pestana_de_manuales(self):
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        self.subir(ti, 'usuario')
        html = ti.get('/configuracion/', HTTP_HOST='localhost').content.decode()
        self.assertIn('id="tab-manuales"', html)
        self.assertIn('/configuracion/manuales/eliminar/usuario/', html)
        self.assertIn('/configuracion/manuales/subir/sala/', html)


class PruebaReservaciones(BaseSeguridad):
    def solicitar(self, cli):
        from datetime import date, timedelta
        dia = date.today() + timedelta(days=1)
        while dia.weekday() >= 5:
            dia += timedelta(days=1)
        return cli.post('/reservaciones/guardar/', {
            'recurso': 'sala', 'fecha': dia.isoformat(), 'hora_inicio': '10:00',
            'duracion_min': '30', 'tipo_recurso': 'Sala de juntas', 'motivo': 'Junta'},
            HTTP_HOST='localhost').json()['id']

    def responder(self, cli, id_reservacion, accion, motivo=''):
        return cli.post(f'/reservaciones/responder/{id_reservacion}/',
                        {'accion': accion, 'motivo': motivo}, HTTP_HOST='localhost')

    def estatus(self, id_reservacion):
        with connection.cursor() as c:
            c.execute("SELECT estatus FROM reservaciones WHERE id_reservacion=%s", [id_reservacion])
            return c.fetchone()[0]

    def test_la_solicitud_avisa_a_ti_y_a_reservaciones(self):
        id_reservacion = self.solicitar(self.entrar('usuario', 'Clave-Usuario-1'))
        with connection.cursor() as c:
            c.execute("SELECT fk_usuario FROM notificaciones WHERE tipo='RESERVA' AND fk_ticket=%s",
                      [str(id_reservacion)])
            self.assertEqual(sorted(r[0] for r in c.fetchall()), ['SAL02', 'TEC01'])

    def test_reservaciones_autoriza_y_cancela(self):
        salas = self.entrar('salas', 'Clave-Salas-1')
        id_reservacion = self.solicitar(self.entrar('usuario', 'Clave-Usuario-1'))
        self.assertEqual(self.responder(salas, id_reservacion, 'APR').status_code, 200)
        self.assertEqual(self.estatus(id_reservacion), 'APR')
        self.assertEqual(self.responder(salas, id_reservacion, 'CAN', 'Evento movido').status_code, 200)
        self.assertEqual(self.estatus(id_reservacion), 'CAN')

    def test_reservaciones_autoriza_su_propia_solicitud(self):
        salas = self.entrar('salas', 'Clave-Salas-1')
        id_reservacion = self.solicitar(salas)
        self.assertEqual(self.responder(salas, id_reservacion, 'APR').status_code, 200)
        self.assertEqual(self.estatus(id_reservacion), 'APR')

    def test_ti_sigue_rechazando(self):
        id_reservacion = self.solicitar(self.entrar('usuario', 'Clave-Usuario-1'))
        ti = self.entrar('tecnico', 'Clave-Tecnico-1')
        self.assertEqual(self.responder(ti, id_reservacion, 'REC', 'Sala ocupada').status_code, 200)
        self.assertEqual(self.estatus(id_reservacion), 'REC')

    def test_usuario_normal_no_puede_responder(self):
        usuario = self.entrar('usuario', 'Clave-Usuario-1')
        id_reservacion = self.solicitar(usuario)
        self.assertEqual(self.responder(usuario, id_reservacion, 'APR').status_code, 403)
        self.assertEqual(self.estatus(id_reservacion), 'PEN')

    def test_calendario_muestra_controles_solo_a_quien_administra(self):
        for username, password, esperado in [('salas', 'Clave-Salas-1', 'true'),
                                             ('tecnico', 'Clave-Tecnico-1', 'true'),
                                             ('usuario', 'Clave-Usuario-1', 'false')]:
            html = self.entrar(username, password).get('/reservaciones/sala/', HTTP_HOST='localhost').content.decode()
            self.assertIn(f'const ADMINISTRA = {esperado};', html)
