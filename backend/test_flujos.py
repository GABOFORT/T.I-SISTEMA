"""Pruebas de flujo completo, de punta a punta, como las vive cada rol.

Corren sobre la estructura real de producción (esquema_produccion.sql) en la
base de prueba que Django crea y destruye. Nunca tocan Sistema-Ticket.
La generación del PDF se sustituye por un PDF fijo: lo que se prueba aquí es
la vista que lo pide, no el navegador que lo imprime.
"""
import json
from datetime import date, timedelta
from unittest import mock

from django.db import connection
from django.test import Client

from backend.tests import BaseSeguridad

HOST = {'HTTP_HOST': 'localhost'}
FIRMA = json.dumps([[{'x': 10, 'y': 10}, {'x': 40, 'y': 25}]])
PDF_FALSO = b'%PDF-1.4\n%prueba\n%%EOF'
TI = ('tecnico', 'Clave-Tecnico-1')
TI2 = ('tecnico2', 'Clave-Tecnico-2')
USUARIO = ('usuario', 'Clave-Usuario-1')
OTRO = ('otro', 'Clave-Otro-1')


def consulta(sql, params=None):
    with connection.cursor() as c:
        c.execute(sql, params or [])
        return c.fetchall()


def valor(sql, params=None):
    filas = consulta(sql, params)
    return filas[0][0] if filas else None


class BaseFlujo(BaseSeguridad):
    def setUp(self):
        super().setUp()
        with connection.cursor() as c:
            c.execute("""UPDATE cat_equipos SET tipo_equipo='Laptop', marca='DELL', modelo='VOSTRO',
                                                numero_serie_equipo=id_equipo || '-SN'""")
            c.execute("""INSERT INTO usuarios (id_usuario, username, password, nombre, apellido_paterno,
                                               apellido_materno, estatus, fk_rol, area)
                         VALUES ('TEC02','tecnico2','Clave-Tecnico-2','PEDRO','LUNA','DIAZ','ACT','ti1','T.I')""")
        from backend.tests import aceptar_aviso
        with connection.cursor() as c:
            aceptar_aviso(c, 'TEC02')
        self.clientes = {}

    def como(self, credenciales):
        if credenciales not in self.clientes:
            self.clientes[credenciales] = self.entrar(*credenciales)
        return self.clientes[credenciales]

    def post(self, credenciales, url, datos=None):
        return self.como(credenciales).post(url, datos or {}, **HOST)

    def get(self, credenciales, url, datos=None):
        return self.como(credenciales).get(url, datos or {}, **HOST)

    def mensajes(self, respuesta):
        from django.contrib.messages import get_messages
        return [str(m) for m in get_messages(respuesta.wsgi_request)]


class AccionesDeTicket:
    """Pasos del ciclo de un ticket, para reutilizar en varias clases de prueba."""

    def crear_ticket(self, credenciales=USUARIO, **extra):
        datos = {'titulo': 'LAPTOP NO ENCIENDE', 'id_area': 'OBRA', 'id_dirigido': 'T.I',
                 'categoria': 'EQUIPO', 'fk_equipo': 'EQ1', 'descripcion': 'No prende'}
        datos.update(extra)
        self.post(credenciales, '/tickets/guardar/', datos)
        return valor("SELECT id_ticket FROM ticket_usuario WHERE titulo=%s ORDER BY fecha_creacion DESC",
                     [datos['titulo']])

    def enviar(self, id_ticket):
        self.post(USUARIO, f'/tickets/cerrar/{id_ticket}/')

    def atender(self, id_ticket, credenciales=TI):
        self.post(credenciales, f'/tickets/atender/{id_ticket}/')

    def diagnosticar(self, id_ticket, firmar=True, **servicios):
        datos = {'diagnostico': 'CARGADOR DAÑADO', 'solucion': 'SE CAMBIÓ EL CARGADOR',
                 'tipo_ticket': 'HARDWARE', 'lugar_actividad': 'BASE OPERATIVA'}
        if firmar:
            datos['firma_ti_json'] = FIRMA
        datos.update({clave: '1' for clave, marcado in servicios.items() if marcado})
        return self.post(TI, f'/tickets/atencion/guardar/{id_ticket}/', datos)

    def firmar_usuario(self, id_ticket):
        return self.post(USUARIO, f'/tickets/firma-usuario/guardar/{id_ticket}/',
                         {'firma_usuario_json': FIRMA})

    def ticket_finalizado(self, **servicios):
        id_ticket = self.crear_ticket()
        self.enviar(id_ticket)
        self.atender(id_ticket)
        self.diagnosticar(id_ticket, **servicios)
        self.firmar_usuario(id_ticket)
        return id_ticket


class FlujoTicket(AccionesDeTicket, BaseFlujo):
    """Usuario levanta, envía y firma; T.I. atiende y diagnostica."""

    def test_flujo_completo_de_punta_a_punta(self):
        id_ticket = self.crear_ticket()
        self.assertEqual(consulta("SELECT estatus, estatus_usuario FROM ticket_usuario WHERE id_ticket=%s",
                                  [id_ticket]), [('PEN', False)])
        self.enviar(id_ticket)
        self.assertTrue(valor("SELECT estatus_usuario FROM ticket_usuario WHERE id_ticket=%s", [id_ticket]))
        self.assertEqual(valor("SELECT COUNT(*) FROM notificaciones WHERE fk_ticket=%s AND fk_usuario IN ('TEC01','TEC02')",
                               [id_ticket]), 2)
        self.atender(id_ticket)
        self.assertEqual(valor("SELECT estatus FROM ticket_usuario WHERE id_ticket=%s", [id_ticket]), 'PRO')
        self.diagnosticar(id_ticket)
        self.assertEqual(valor("SELECT estatus_firmas FROM seguimiento_ticket WHERE fk_ticket=%s", [id_ticket]), 'PTI')
        self.firmar_usuario(id_ticket)
        self.assertEqual(valor("SELECT estatus FROM ticket_usuario WHERE id_ticket=%s", [id_ticket]), 'FIN')
        self.assertEqual(valor("SELECT estatus_firmas FROM seguimiento_ticket WHERE fk_ticket=%s", [id_ticket]), 'FIN')

    def test_ticket_sin_equipo_o_con_equipo_ajeno_no_se_crea(self):
        self.assertIsNone(self.crear_ticket(fk_equipo='', titulo='SIN EQUIPO'))
        self.assertIsNone(self.crear_ticket(fk_equipo='EQ2', titulo='EQUIPO AJENO'))

    def test_categoria_sin_equipo_no_lo_pide(self):
        self.assertIsNotNone(self.crear_ticket(categoria='CORREO', fk_equipo='', titulo='SIN CORREO'))

    def test_campos_obligatorios(self):
        self.assertIsNone(self.crear_ticket(descripcion='', titulo='SIN DESCRIPCION'))

    def test_foto_que_no_es_imagen_se_rechaza(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        falsa = SimpleUploadedFile('foto.jpg', b'no soy imagen', content_type='image/jpeg')
        self.assertIsNone(self.crear_ticket(titulo='FOTO FALSA', foto1=falsa))

    def test_editar_antes_de_enviar_y_no_despues(self):
        id_ticket = self.crear_ticket()
        cambios = {'titulo': 'TITULO EDITADO', 'id_area': 'OBRA', 'id_dirigido': 'T.I',
                   'categoria': 'EQUIPO', 'fk_equipo': 'EQ1', 'descripcion': 'Editado'}
        self.post(USUARIO, f'/tickets/actualizar/{id_ticket}/', cambios)
        self.assertEqual(valor("SELECT titulo FROM ticket_usuario WHERE id_ticket=%s", [id_ticket]), 'TITULO EDITADO')
        self.enviar(id_ticket)
        self.post(USUARIO, f'/tickets/actualizar/{id_ticket}/', {**cambios, 'titulo': 'OTRA VEZ'})
        self.assertEqual(valor("SELECT titulo FROM ticket_usuario WHERE id_ticket=%s", [id_ticket]), 'TITULO EDITADO')

    def test_otro_usuario_no_edita_ni_envia_ticket_ajeno(self):
        id_ticket = self.crear_ticket()
        self.post(OTRO, f'/tickets/actualizar/{id_ticket}/', {'titulo': 'HACKEADO', 'id_area': 'OBRA',
                  'id_dirigido': 'T.I', 'categoria': 'CORREO', 'descripcion': 'x'})
        self.post(OTRO, f'/tickets/cerrar/{id_ticket}/')
        self.assertEqual(consulta("SELECT titulo, estatus_usuario FROM ticket_usuario WHERE id_ticket=%s",
                                  [id_ticket]), [('LAPTOP NO ENCIENDE', False)])

    def test_diagnostico_incompleto_no_se_guarda(self):
        id_ticket = self.crear_ticket()
        self.enviar(id_ticket)
        self.atender(id_ticket)
        self.post(TI, f'/tickets/atencion/guardar/{id_ticket}/', {'diagnostico': 'SOLO ESTO'})
        self.assertIsNone(valor("SELECT diagnostico FROM seguimiento_ticket WHERE fk_ticket=%s", [id_ticket]))

    def test_diagnostico_sin_firma_queda_pendiente_de_firma_de_ti(self):
        id_ticket = self.crear_ticket()
        self.enviar(id_ticket)
        self.atender(id_ticket)
        self.diagnosticar(id_ticket, firmar=False)
        self.assertEqual(valor("SELECT estatus_firmas FROM seguimiento_ticket WHERE fk_ticket=%s", [id_ticket]), 'PEN')
        self.assertEqual(self.firmar_usuario(id_ticket).status_code, 302)
        self.assertEqual(valor("SELECT estatus FROM ticket_usuario WHERE id_ticket=%s", [id_ticket]), 'PRO')

    def test_servicios_marcados_crean_sus_pendientes(self):
        id_ticket = self.crear_ticket()
        self.enviar(id_ticket)
        self.atender(id_ticket)
        self.diagnosticar(id_ticket, es_mantenimiento=True, es_respaldo=True, es_cambio_pieza=True)
        self.assertEqual(valor("SELECT estatus_firmas FROM atencion_respaldo WHERE fk_ticket=%s", [id_ticket]), 'ABIERTO')
        self.assertEqual(valor("SELECT estatus FROM atencion_cambio_pieza WHERE fk_ticket=%s", [id_ticket]), 'ABIERTO')
        self.assertTrue(valor("SELECT es_mantenimiento FROM seguimiento_ticket WHERE fk_ticket=%s", [id_ticket]))

    def test_usuario_sin_nivel_de_eliminar_no_cancela(self):
        id_ticket = self.crear_ticket()
        self.post(USUARIO, f'/tickets/cancelar/{id_ticket}/', {'motivo': 'YA NO'})
        self.assertEqual(valor("SELECT estatus FROM ticket_usuario WHERE id_ticket=%s", [id_ticket]), 'PEN')

    def test_ti_cancela_con_motivo_y_avisa(self):
        id_ticket = self.crear_ticket()
        self.enviar(id_ticket)
        self.post(TI, f'/tickets/cancelar/{id_ticket}/', {'motivo': ''})
        self.assertEqual(valor("SELECT estatus FROM ticket_usuario WHERE id_ticket=%s", [id_ticket]), 'PEN')
        self.post(TI, f'/tickets/cancelar/{id_ticket}/', {'motivo': 'DUPLICADO', 'origen': 'seguimiento'})
        self.assertEqual(consulta("SELECT estatus, motivo_cancelacion FROM ticket_usuario WHERE id_ticket=%s",
                                  [id_ticket]), [('CAN', 'DUPLICADO')])

    def test_ticket_finalizado_no_se_cancela(self):
        id_ticket = self.ticket_finalizado()
        self.post(TI, f'/tickets/cancelar/{id_ticket}/', {'motivo': 'TARDE'})
        self.assertEqual(valor("SELECT estatus FROM ticket_usuario WHERE id_ticket=%s", [id_ticket]), 'FIN')

    def test_reasignar_solo_mientras_no_se_firma(self):
        id_ticket = self.crear_ticket()
        self.enviar(id_ticket)
        self.atender(id_ticket)
        self.post(TI, f'/tickets/reasignar/{id_ticket}/', {'fk_usuario_ti': 'TEC02'})
        self.assertEqual(valor("SELECT fk_usuario_ti FROM seguimiento_ticket WHERE fk_ticket=%s", [id_ticket]), 'TEC02')
        self.post(TI, f'/tickets/reasignar/{id_ticket}/', {'fk_usuario_ti': 'USU01'})
        self.assertEqual(valor("SELECT fk_usuario_ti FROM seguimiento_ticket WHERE fk_ticket=%s", [id_ticket]), 'TEC02')
        self.diagnosticar(id_ticket)
        self.post(TI, f'/tickets/reasignar/{id_ticket}/', {'fk_usuario_ti': 'TEC01'})
        self.assertEqual(valor("SELECT fk_usuario_ti FROM seguimiento_ticket WHERE fk_ticket=%s", [id_ticket]), 'TEC02')

    def test_reabrir_solo_finalizados_y_con_motivo(self):
        id_ticket = self.ticket_finalizado()
        self.post(TI, f'/tickets/reabrir/{id_ticket}/', {'motivo': ''})
        self.assertEqual(valor("SELECT estatus FROM ticket_usuario WHERE id_ticket=%s", [id_ticket]), 'FIN')
        self.post(TI, f'/tickets/reabrir/{id_ticket}/', {'motivo': 'VOLVIÓ A FALLAR'})
        self.assertEqual(valor("SELECT estatus FROM ticket_usuario WHERE id_ticket=%s", [id_ticket]), 'PRO')
        self.assertEqual(valor("SELECT MAX(numero_atencion) FROM seguimiento_ticket WHERE fk_ticket=%s", [id_ticket]), 2)
        self.post(TI, f'/tickets/reabrir/{id_ticket}/', {'motivo': 'OTRA'})
        self.assertEqual(valor("SELECT COUNT(*) FROM seguimiento_ticket WHERE fk_ticket=%s", [id_ticket]), 2)

    def test_pantallas_del_ticket(self):
        id_ticket = self.ticket_finalizado()
        self.assertEqual(self.get(USUARIO, f'/tickets/datos/{id_ticket}/').status_code, 200)
        self.assertEqual(self.get(TI, f'/tickets/datos/{id_ticket}/').status_code, 404)
        self.assertEqual(self.get(TI, f'/tickets/detalle/{id_ticket}/').status_code, 200)
        self.assertEqual(self.get(USUARIO, f'/tickets/detalle/{id_ticket}/').status_code, 302)
        url = f'/tickets/atencion/datos/{id_ticket}/'
        self.assertEqual(self.get(USUARIO, url).status_code, 200)
        self.assertEqual(self.get(TI, url).status_code, 200)
        self.assertEqual(self.get(OTRO, url).status_code, 404)

    def comprobar_reporte(self, id_ticket, disponible, no_disponible):
        for credenciales in (USUARIO, TI):
            self.assertEqual(self.get(credenciales, disponible).status_code, 200, disponible)
            self.assertEqual(self.get(credenciales, no_disponible).status_code, 302, no_disponible)
        self.assertEqual(self.get(OTRO, disponible).status_code, 302)
        with mock.patch('backend.views._generar_pdf', return_value=PDF_FALSO):
            r = self.get(TI, disponible + 'pdf/')
            self.assertEqual((r.status_code, r['Content-Type'], r.content), (200, 'application/pdf', PDF_FALSO))
            self.assertNotEqual(self.get(USUARIO, disponible + 'pdf/').get('Content-Type'), 'application/pdf')

    def test_reporte_de_atencion_cuando_no_hay_servicios(self):
        id_ticket = self.ticket_finalizado()
        self.comprobar_reporte(id_ticket, f'/tickets/reporte-atencion/{id_ticket}/', f'/tickets/reporte/{id_ticket}/')

    def test_reporte_de_mantenimiento_cuando_se_marco(self):
        id_ticket = self.ticket_finalizado(es_mantenimiento=True)
        self.comprobar_reporte(id_ticket, f'/tickets/reporte/{id_ticket}/', f'/tickets/reporte-atencion/{id_ticket}/')

    def test_reporte_antes_de_firmar_no_esta_disponible(self):
        id_ticket = self.crear_ticket()
        self.enviar(id_ticket)
        self.atender(id_ticket)
        self.diagnosticar(id_ticket)
        self.assertEqual(self.get(TI, f'/tickets/reporte-atencion/{id_ticket}/').status_code, 302)

    def test_notificaciones_se_marcan_como_leidas(self):
        id_ticket = self.crear_ticket()
        self.enviar(id_ticket)
        datos = json.loads(self.get(TI, '/notificaciones/lista/').content)
        id_notif = datos['notificaciones'][0]['id_notificacion']
        self.post(TI, f'/notificaciones/leida/{id_notif}/')
        self.assertTrue(valor("SELECT leida FROM notificaciones WHERE id_notificacion=%s", [id_notif]))
        self.post(TI, '/notificaciones/leidas-todas/')
        self.assertEqual(valor("SELECT COUNT(*) FROM notificaciones WHERE fk_usuario='TEC01' AND NOT leida"), 0)


class FlujoServicios(AccionesDeTicket, BaseFlujo):
    """Mantenimientos, respaldos y cambios de pieza: alta, completar y firma."""

    MANTENIMIENTO = {'fk_equipo': 'EQ1', 'fk_nombre_equipo': 'PC-001', 'lugar_actividad': 'BASE OPERATIVA',
                     'descripcion': 'LIMPIEZA', 'diagnostico': 'POLVO', 'solucion': 'SE LIMPIÓ',
                     'observaciones': 'SIN DAÑOS', 'firma_ti_json': FIRMA}
    RESPALDO = {'fk_equipo': 'EQ1', 'fk_nombre_equipo': 'PC-001', 'tipo_solicitud': 'ESPORADICO',
                'firma_ti_json': FIRMA, 'ruta_unidad_compartida': '\\\\SERVIDOR\\RESPALDOS',
                'archivos_respaldar': 'DOCUMENTOS', 'nombre_servidor': 'SERVIDOR-1',
                'sistema_operativo': 'WINDOWS 11', 'tipo_backup': 'COMPLETO', 'total_gb_respaldar': '20',
                'periodicidad': 'MENSUAL', 'nivel_backup': 'ARCHIVOS', 'agenda': 'DOMINGO', 'horario': '22:00'}
    PIEZA = {'cantidad': 1, 'descripcion': 'DISCO', 'marca': 'KINGSTON', 'modelo': 'A400', 'numero_serie': 'K1'}

    def mantenimiento(self, **cambios):
        self.post(TI, '/servicios/mantenimientos/guardar/', {**self.MANTENIMIENTO, **cambios})
        return valor("SELECT id_mantenimiento, estatus_firmas FROM atencion_mantenimiento_independiente "
                     "ORDER BY fecha_creacion DESC LIMIT 1"), consulta(
            "SELECT id_mantenimiento, estatus_firmas, fk_cambio_generado FROM atencion_mantenimiento_independiente "
            "ORDER BY fecha_creacion DESC LIMIT 1")

    def test_mantenimiento_a_equipo_asignado_espera_la_firma_del_usuario(self):
        _, filas = self.mantenimiento()
        id_mant, estatus, _ = filas[0]
        self.assertEqual(estatus, 'PTI')
        self.assertEqual(self.get(USUARIO, f'/mi-equipo/datos/mantenimiento/{id_mant}/').status_code, 200)
        self.assertIn(self.get(OTRO, f'/mi-equipo/datos/mantenimiento/{id_mant}/').status_code, (302, 404))
        self.post(OTRO, f'/mi-equipo/firmar/mantenimiento/{id_mant}/', {'firma_usuario_json': FIRMA})
        self.assertEqual(valor("SELECT estatus_firmas FROM atencion_mantenimiento_independiente "
                               "WHERE id_mantenimiento=%s", [id_mant]), 'PTI')
        self.post(USUARIO, f'/mi-equipo/firmar/mantenimiento/{id_mant}/', {'firma_usuario_json': ''})
        self.assertEqual(valor("SELECT estatus_firmas FROM atencion_mantenimiento_independiente "
                               "WHERE id_mantenimiento=%s", [id_mant]), 'PTI')
        self.post(USUARIO, f'/mi-equipo/firmar/mantenimiento/{id_mant}/', {'firma_usuario_json': FIRMA})
        self.assertEqual(valor("SELECT estatus_firmas FROM atencion_mantenimiento_independiente "
                               "WHERE id_mantenimiento=%s", [id_mant]), 'FIN')

    def test_mantenimiento_a_equipo_sin_usuario_queda_finalizado(self):
        with connection.cursor() as c:
            c.execute("UPDATE cat_equipos SET fk_usuario_asignado=NULL, usuario_asignado=NULL WHERE id_equipo='EQ1'")
        _, filas = self.mantenimiento()
        self.assertEqual(filas[0][1], 'FIN')

    def test_mantenimiento_incompleto_no_se_guarda(self):
        antes = valor("SELECT COUNT(*) FROM atencion_mantenimiento_independiente")
        self.mantenimiento(diagnostico='')
        self.assertEqual(valor("SELECT COUNT(*) FROM atencion_mantenimiento_independiente"), antes)

    def test_hallazgo_genera_cambio_de_pieza_pendiente(self):
        _, filas = self.mantenimiento(hallazgo_descripcion='VENTILADOR', hallazgo_marca='DELL',
                                      hallazgo_modelo='V1', hallazgo_serie='S1')
        id_cambio = filas[0][2]
        self.assertIsNotNone(id_cambio)
        self.assertEqual(consulta("SELECT estatus, origen FROM atencion_cambio_pieza WHERE id_cambio=%s",
                                  [id_cambio]), [('ABIERTO', 'HALLAZGO_MANTENIMIENTO')])

    def test_hallazgo_a_medias_pide_todos_los_datos_de_la_pieza(self):
        antes = valor("SELECT COUNT(*) FROM atencion_mantenimiento_independiente")
        self.mantenimiento(hallazgo_descripcion='VENTILADOR')
        self.assertEqual(valor("SELECT COUNT(*) FROM atencion_mantenimiento_independiente"), antes)

    def test_respaldo_independiente_y_su_firma(self):
        self.post(TI, '/servicios/respaldos/guardar/', self.RESPALDO)
        id_resp, estatus = consulta("SELECT id_respaldo, estatus_firmas FROM atencion_respaldo "
                                    "WHERE fk_ticket IS NULL AND fk_equipo='EQ1'")[0]
        self.assertEqual(estatus, 'PTI')
        self.post(USUARIO, f'/mi-equipo/firmar/respaldo/{id_resp}/', {'firma_usuario_json': FIRMA})
        self.assertEqual(valor("SELECT estatus_firmas FROM atencion_respaldo WHERE id_respaldo=%s", [id_resp]), 'FIN')

    def test_respaldo_incompleto_no_se_guarda(self):
        antes = valor("SELECT COUNT(*) FROM atencion_respaldo")
        self.post(TI, '/servicios/respaldos/guardar/', {**self.RESPALDO, 'archivos_respaldar': ''})
        self.assertEqual(valor("SELECT COUNT(*) FROM atencion_respaldo"), antes)

    def test_cambio_de_pieza_independiente(self):
        self.post(TI, '/servicios/cambios-pieza/guardar/', {
            'fk_equipo': 'EQ1', 'fk_nombre_equipo': 'PC-001', 'fecha_cambio': date.today().isoformat(),
            'firma_ti_json': FIRMA, 'piezas_danadas_json': json.dumps([self.PIEZA]),
            'piezas_nuevas_json': json.dumps([{**self.PIEZA, 'numero_serie': 'K2'}])})
        id_cambio, estatus = consulta("SELECT id_cambio, estatus FROM atencion_cambio_pieza "
                                      "WHERE origen <> 'TICKET' ORDER BY fecha_creacion DESC LIMIT 1")[0]
        self.assertEqual(estatus, 'PTI')
        self.assertEqual(valor("SELECT COUNT(*) FROM atencion_cambio_pieza_detalle WHERE fk_cambio=%s", [id_cambio]), 2)

    def test_pieza_a_medias_se_rechaza(self):
        antes = valor("SELECT COUNT(*) FROM atencion_cambio_pieza")
        self.post(TI, '/servicios/cambios-pieza/guardar/', {
            'fk_equipo': 'EQ1', 'fecha_cambio': date.today().isoformat(), 'firma_ti_json': FIRMA,
            'piezas_danadas_json': json.dumps([{'cantidad': 1, 'descripcion': 'DISCO'}])})
        self.assertEqual(valor("SELECT COUNT(*) FROM atencion_cambio_pieza"), antes)

    def pendientes_de_ticket(self):
        id_ticket = self.crear_ticket()
        self.post(USUARIO, f'/tickets/cerrar/{id_ticket}/')
        self.post(TI, f'/tickets/atender/{id_ticket}/')
        self.post(TI, f'/tickets/atencion/guardar/{id_ticket}/', {
            'diagnostico': 'D', 'solucion': 'S', 'tipo_ticket': 'HARDWARE', 'lugar_actividad': 'CM',
            'firma_ti_json': FIRMA, 'es_respaldo': '1', 'es_cambio_pieza': '1'})
        return id_ticket

    def test_completar_respaldo_y_cambio_que_vienen_de_un_ticket(self):
        id_ticket = self.pendientes_de_ticket()
        id_resp = valor("SELECT id_respaldo FROM atencion_respaldo WHERE fk_ticket=%s", [id_ticket])
        id_cambio = valor("SELECT id_cambio FROM atencion_cambio_pieza WHERE fk_ticket=%s", [id_ticket])
        self.assertEqual(self.get(TI, f'/respaldos/datos/{id_resp}/').status_code, 200)
        self.assertEqual(self.get(TI, f'/refaccionamientos/datos/{id_cambio}/').status_code, 200)
        self.post(TI, f'/respaldos/completar/{id_resp}/', self.RESPALDO)
        self.post(TI, f'/refaccionamientos/completar/{id_cambio}/', {
            'firma_ti_json': FIRMA, 'piezas_danadas_json': json.dumps([self.PIEZA]), 'piezas_nuevas_json': '[]'})
        self.assertEqual(valor("SELECT estatus_firmas FROM atencion_respaldo WHERE id_respaldo=%s", [id_resp]), 'PTI')
        self.assertEqual(valor("SELECT estatus FROM atencion_cambio_pieza WHERE id_cambio=%s", [id_cambio]), 'PTI')
        self.post(USUARIO, f'/tickets/firma-usuario/guardar/{id_ticket}/', {'firma_usuario_json': FIRMA})
        self.assertEqual(valor("SELECT estatus_firmas FROM atencion_respaldo WHERE id_respaldo=%s", [id_resp]), 'FIN')
        self.assertEqual(valor("SELECT estatus FROM atencion_cambio_pieza WHERE id_cambio=%s", [id_cambio]), 'FIN')
        self.post(TI, f'/respaldos/completar/{id_resp}/', self.RESPALDO)
        self.assertEqual(valor("SELECT estatus_firmas FROM atencion_respaldo WHERE id_respaldo=%s", [id_resp]), 'FIN')

    def test_reportes_de_servicios_y_sus_pdf(self):
        _, filas = self.mantenimiento()
        id_mant = filas[0][0]
        self.post(TI, '/servicios/respaldos/guardar/', self.RESPALDO)
        id_resp = valor("SELECT id_respaldo FROM atencion_respaldo WHERE fk_ticket IS NULL AND fk_equipo='EQ1'")
        self.post(TI, '/servicios/cambios-pieza/guardar/', {
            'fk_equipo': 'EQ1', 'fecha_cambio': date.today().isoformat(), 'firma_ti_json': FIRMA,
            'piezas_danadas_json': json.dumps([self.PIEZA])})
        id_cambio = valor("SELECT id_cambio FROM atencion_cambio_pieza ORDER BY fecha_creacion DESC LIMIT 1")
        urls = [f'/servicios/mantenimiento/reporte/{id_mant}/', f'/servicios/respaldo/reporte/{id_resp}/',
                f'/servicios/cambio-pieza/reporte/{id_cambio}/']
        with mock.patch('backend.views._generar_pdf', return_value=PDF_FALSO):
            for url in urls:
                self.assertEqual(self.get(TI, url).status_code, 200, url)
                self.assertEqual(self.get(USUARIO, url).status_code, 200, url)
                self.assertIn(self.get(OTRO, url).status_code, (302, 404), url)
                self.assertEqual(self.get(TI, url + 'pdf/')['Content-Type'], 'application/pdf', url)
                self.assertNotEqual(self.get(USUARIO, url + 'pdf/').get('Content-Type'), 'application/pdf', url)
        self.assertEqual(self.get(TI, f'/servicios/mantenimiento/consultar/independiente/{id_mant}/').status_code, 200)

    def test_listas_de_servicios(self):
        for url in ('/servicios/mantenimientos/', '/servicios/respaldos/', '/servicios/cambios-pieza/',
                    '/servicios/mantenimientos/actualizacion/', '/servicios/respaldos/actualizacion/',
                    '/servicios/cambios-pieza/actualizacion/'):
            self.assertEqual(self.get(TI, url).status_code, 200, url)
            self.assertEqual(self.get(USUARIO, url).status_code, 302, url)


class FlujoAdministracion(BaseFlujo):
    """Equipos, usuarios, puestos y configuración: solo T.I."""

    EQUIPO = {'nombre_equipo': 'CECSA-150', 'tipo_equipo': 'Laptop', 'marca': 'HP', 'modelo': '240 G7',
              'numero_serie_equipo': 'SN-150', 'estatus': 'ACT', 'bateria_integrada': 'true',
              'numero_serie_cargador': 'CAR-150', 'procesador': 'I5', 'ram': '16 GB',
              'almacenamiento': '512 GB', 'sistema_operativo': 'WINDOWS 11', 'version_office': '2019',
              'fk_usuario_asignado': 'USU02'}

    def test_alta_edicion_y_datos_de_equipo(self):
        self.post(TI, '/equipos/guardar/', self.EQUIPO)
        id_equipo, asignado = consulta("SELECT id_equipo, fk_usuario_asignado FROM cat_equipos "
                                       "WHERE nombre_equipo='CECSA-150'")[0]
        self.assertEqual(asignado, 'USU02')
        self.post(TI, f'/equipos/actualizar/{id_equipo}/', {**self.EQUIPO, 'estatus': 'INA', 'ram': '32 GB'})
        self.assertEqual(consulta("SELECT estatus, ram FROM cat_equipos WHERE id_equipo=%s", [id_equipo]),
                         [('INA', '32 GB')])
        self.assertEqual(self.get(TI, f'/equipos/datos/{id_equipo}/').status_code, 200)

    def test_equipo_duplicado_o_incompleto_no_se_guarda(self):
        self.post(TI, '/equipos/guardar/', self.EQUIPO)
        self.post(TI, '/equipos/guardar/', {**self.EQUIPO, 'numero_serie_equipo': 'OTRA'})
        self.post(TI, '/equipos/guardar/', {**self.EQUIPO, 'nombre_equipo': 'CECSA-151', 'procesador': ''})
        self.post(TI, '/equipos/guardar/', {**self.EQUIPO, 'nombre_equipo': 'NOMBRE LIBRE'})
        self.assertEqual(valor("SELECT COUNT(*) FROM cat_equipos WHERE nombre_equipo LIKE 'CECSA-15%%'"), 1)

    def test_usuario_alta_y_edicion_conserva_la_contrasena(self):
        self.post(TI, '/usuarios/guardar/', {'id_usuario': 'NUE01', 'username': 'nuevo.usuario',
                  'password': 'Clave-Nueva-1', 'nombre': 'LUIS', 'apellido_paterno': 'RAMOS',
                  'estatus': 'ACT', 'fk_rol': 'usr2', 'area': 'OBRA'})
        self.assertEqual(valor("SELECT password FROM usuarios WHERE id_usuario='NUE01'"), 'Clave-Nueva-1')
        self.post(TI, '/usuarios/actualizar/NUE01/', {'username': 'nuevo.usuario', 'password': '',
                  'nombre': 'LUIS', 'apellido_paterno': 'RAMOS', 'estatus': 'ACT', 'fk_rol': 'usr2',
                  'area': 'COMPRAS'})
        self.assertEqual(consulta("SELECT password, area FROM usuarios WHERE id_usuario='NUE01'"),
                         [('Clave-Nueva-1', 'COMPRAS')])
        self.assertEqual(self.get(TI, '/usuarios/datos/NUE01/').status_code, 200)
        self.assertEqual(self.entrar('nuevo.usuario', 'Clave-Nueva-1').get('/dashboard/', **HOST).status_code, 302)

    def test_usuario_con_id_invalido_no_se_crea(self):
        self.post(TI, '/usuarios/guardar/', {'id_usuario': 'AB', 'username': 'corto', 'password': 'X-1',
                  'nombre': 'A', 'apellido_paterno': 'B'})
        self.assertEqual(valor("SELECT COUNT(*) FROM usuarios WHERE username='corto'"), 0)

    def test_puestos(self):
        self.post(TI, '/configuracion/puestos/guardar/', {'nombre_puesto': 'AUXILIAR DE T.I.'})
        self.post(TI, '/configuracion/puestos/guardar/', {'nombre_puesto': 'auxiliar de t.i.'})
        self.assertEqual(valor("SELECT COUNT(*) FROM cat_puestos WHERE upper(nombre_puesto)='AUXILIAR DE T.I.'"), 1)
        id_puesto = valor("SELECT id_puesto FROM cat_puestos WHERE nombre_puesto='AUXILIAR DE T.I.'")
        self.post(TI, f'/configuracion/puestos/actualizar/{id_puesto}/',
                  {'nombre_puesto': 'JEFE DE T.I.', 'estatus': 'INA'})
        self.assertEqual(consulta("SELECT nombre_puesto, estatus FROM cat_puestos WHERE id_puesto=%s", [id_puesto]),
                         [('JEFE DE T.I.', 'INA')])
        self.assertEqual(self.get(TI, '/configuracion/puestos/').status_code, 200)

    def test_niveles_permisos_y_roles(self):
        self.post(TI, '/configuracion/niveles/guardar/', {'id_nivel': 'lec9', 'descripcion': 'LECTURA',
                  'consultar': '1'})
        self.post(TI, '/configuracion/permisos/guardar/', {'id_permiso': 'lec9', 'descripcion': 'LECTOR',
                  'id_nivel': 'lec9'})
        self.post(TI, '/configuracion/roles/guardar/', {'id_rol': 'LEC01', 'descripcion': 'LECTOR',
                  'id_permiso': 'lec9'})
        self.assertEqual(consulta("""SELECT n.consultar, n.crear FROM cat_roles r
                                     JOIN cat_permisos p ON p.id_permiso=r.fk_permisos
                                     JOIN cat_nivel n ON n.id_nivel=p.id_nivel WHERE r.id_rol='LEC01'"""), [(1, 0)])
        self.post(TI, '/configuracion/niveles/actualizar/lec9/', {'descripcion': 'LECTURA', 'estatus': 'ACT',
                  'consultar': '1', 'crear': '1'})
        self.post(TI, '/configuracion/permisos/actualizar/lec9/', {'descripcion': 'LECTOR 2', 'estatus': 'ACT',
                  'id_nivel': 'lec9'})
        self.post(TI, '/configuracion/roles/actualizar/LEC01/', {'descripcion': 'LECTOR 2', 'estatus': 'INA',
                  'id_permiso': 'lec9'})
        self.assertEqual(valor("SELECT crear FROM cat_nivel WHERE id_nivel='lec9'"), 1)
        self.assertEqual(valor("SELECT estatus FROM cat_roles WHERE id_rol='LEC01'"), 'INA')
        self.assertGreaterEqual(valor("SELECT COUNT(*) FROM bitacora WHERE tabla_afectada IN "
                                      "('cat_nivel','cat_permisos','cat_roles')"), 6)

    def test_reporte_de_actividades(self):
        hoy = date.today()
        rango = {'desde': (hoy - timedelta(days=30)).isoformat(), 'hasta': hoy.isoformat()}
        self.assertEqual(self.get(TI, '/reporte-actividades/').status_code, 200)
        self.assertEqual(self.get(TI, '/reporte-actividades/documento/', rango).status_code, 200)
        self.assertEqual(self.get(TI, '/reporte-actividades/documento/', {'desde': 'x', 'hasta': 'y'}).status_code, 302)
        with mock.patch('backend.views._generar_pdf', return_value=PDF_FALSO):
            r = self.get(TI, '/reporte-actividades/documento/pdf/', rango)
        self.assertEqual(r['Content-Type'], 'application/pdf')

    def test_constancia_en_pdf(self):
        with mock.patch('backend.views._generar_pdf', return_value=PDF_FALSO):
            r = self.get(TI, '/usuarios/constancia-aviso/USU01/pdf/')
        self.assertEqual(r['Content-Type'], 'application/pdf')


class RecorridoDePantallas(BaseFlujo):
    """Cada pantalla abre sin error para quien debe verla, y nadie entra a lo que no le toca."""

    PANTALLAS_DE_TODOS = ['/dashboard/', '/tickets/', '/tickets/actualizacion/', '/tickets/seguimiento/',
                          '/tickets/seguimiento/actualizacion/', '/mi-equipo/', '/mi-equipo/actualizacion/',
                          '/reservaciones/sala/', '/reservaciones/proyector/', '/notificaciones/lista/',
                          '/manuales/']
    PANTALLAS_DE_TI = ['/equipos/', '/equipos/actualizacion/', '/usuarios/', '/usuarios/actualizacion/',
                       '/configuracion/', '/configuracion/puestos/', '/servicios/mantenimientos/',
                       '/servicios/respaldos/', '/servicios/cambios-pieza/', '/reporte-actividades/']

    def test_usuario_abre_sus_pantallas(self):
        for url in self.PANTALLAS_DE_TODOS:
            self.assertEqual(self.get(USUARIO, url).status_code, 200, url)

    def test_ti_abre_todas_las_pantallas(self):
        for url in self.PANTALLAS_DE_TODOS + self.PANTALLAS_DE_TI:
            self.assertEqual(self.get(TI, url).status_code, 200, url)

    def test_usuario_no_entra_a_pantallas_de_ti(self):
        for url in self.PANTALLAS_DE_TI:
            self.assertEqual(self.get(USUARIO, url).status_code, 302, url)

    def test_sin_sesion_todo_regresa_al_login(self):
        anonimo = Client()
        for url in self.PANTALLAS_DE_TODOS + self.PANTALLAS_DE_TI:
            r = anonimo.get(url, **HOST)
            self.assertEqual(r.status_code, 302, url)
            self.assertEqual(r.url, '/', url)

    def test_usuario_no_ejecuta_acciones_de_ti(self):
        acciones = {'/tickets/atender/T1/': {}, '/tickets/reabrir/T1/': {'motivo': 'X'},
                    '/tickets/reasignar/T1/': {'fk_usuario_ti': 'TEC01'},
                    '/equipos/guardar/': FlujoAdministracion.EQUIPO,
                    '/usuarios/guardar/': {'id_usuario': 'HAX01', 'username': 'hax', 'password': 'X',
                                           'nombre': 'H', 'apellido_paterno': 'X'},
                    '/configuracion/roles/guardar/': {'id_rol': 'HAX', 'descripcion': 'X'},
                    '/servicios/mantenimientos/guardar/': FlujoServicios.MANTENIMIENTO}
        for url, datos in acciones.items():
            self.post(USUARIO, url, datos)
        self.assertEqual(valor("SELECT estatus FROM ticket_usuario WHERE id_ticket='T1'"), 'PEN')
        self.assertEqual(valor("SELECT COUNT(*) FROM usuarios WHERE id_usuario='HAX01'"), 0)
        self.assertEqual(valor("SELECT COUNT(*) FROM cat_roles WHERE id_rol='HAX'"), 0)
        self.assertEqual(valor("SELECT COUNT(*) FROM cat_equipos WHERE nombre_equipo='CECSA-150'"), 0)
        self.assertEqual(valor("SELECT COUNT(*) FROM atencion_mantenimiento_independiente"), 0)

    def test_inyeccion_sql_en_parametros_no_rompe_ni_filtra(self):
        carga = "T1' OR '1'='1"
        for url in (f'/tickets/datos/{carga}/', f'/tickets/detalle/{carga}/', f'/equipos/datos/{carga}/'):
            self.assertIn(self.get(TI, url).status_code, (200, 302, 404), url)
        r = self.get(TI, '/tickets/seguimiento/', {'q': "' OR 1=1 --"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(valor("SELECT COUNT(*) FROM usuarios"), 5)


PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32


def imagen(nombre='evidencia.png'):
    from django.core.files.uploadedfile import SimpleUploadedFile
    return SimpleUploadedFile(nombre, PNG, content_type='image/png')


class FlujoEvidencias(AccionesDeTicket, BaseFlujo):
    """Las fotos se guardan y solo las ve quien tiene derecho."""

    def test_foto_del_ticket(self):
        id_ticket = self.crear_ticket(titulo='CON FOTO', foto1=imagen())
        r = self.get(USUARIO, f'/tickets/foto/{id_ticket}/1/')
        self.assertEqual((r.status_code, r['Content-Type'], r.content), (200, 'image/png', PNG))
        self.assertEqual(self.get(OTRO, f'/tickets/foto/{id_ticket}/1/').status_code, 404)
        self.assertEqual(self.get(USUARIO, f'/tickets/foto/{id_ticket}/2/').status_code, 404)

    def test_quitar_fotos_al_editar_el_ticket(self):
        fotos = {f'foto{n}': imagen() for n in range(1, 5)}
        id_ticket = self.crear_ticket(titulo='CUATRO FOTOS', **fotos)
        datos = {'titulo': 'CUATRO FOTOS', 'id_area': 'OBRA', 'id_dirigido': 'T.I',
                 'categoria': 'EQUIPO', 'fk_equipo': 'EQ1', 'descripcion': 'No prende'}
        self.post(USUARIO, f'/tickets/actualizar/{id_ticket}/',
                  {**datos, 'quitar_foto2': '1', 'quitar_foto4': '1', 'foto3': imagen()})
        con_foto = consulta("""SELECT foto1 IS NOT NULL, foto2 IS NOT NULL, foto3 IS NOT NULL,
                                      foto4 IS NOT NULL FROM ticket_usuario WHERE id_ticket=%s""", [id_ticket])[0]
        self.assertEqual(con_foto, (True, False, True, False))
        self.post(USUARIO, f'/tickets/actualizar/{id_ticket}/', datos)
        self.assertEqual(consulta("""SELECT foto1 IS NOT NULL, foto3 IS NOT NULL FROM ticket_usuario
                                     WHERE id_ticket=%s""", [id_ticket])[0], (True, True))

    def test_imagen_de_la_atencion(self):
        id_ticket = self.crear_ticket()
        self.enviar(id_ticket)
        self.atender(id_ticket)
        self.post(TI, f'/tickets/atencion/guardar/{id_ticket}/', {
            'diagnostico': 'D', 'solucion': 'S', 'tipo_ticket': 'HARDWARE', 'lugar_actividad': 'CM',
            'imagen_1': imagen()})
        r = self.get(TI, f'/tickets/atencion/imagen/{id_ticket}/1/')
        self.assertEqual((r.status_code, r['Content-Type']), (200, 'image/png'))
        self.assertEqual(self.get(USUARIO, f'/tickets/atencion/imagen/{id_ticket}/1/').status_code, 200)
        self.assertEqual(self.get(OTRO, f'/tickets/atencion/imagen/{id_ticket}/1/').status_code, 404)

    def test_imagen_del_mantenimiento(self):
        self.post(TI, '/servicios/mantenimientos/guardar/', {**FlujoServicios.MANTENIMIENTO, 'imagen_1': imagen()})
        id_mant = valor("SELECT id_mantenimiento FROM atencion_mantenimiento_independiente")
        r = self.get(TI, f'/servicios/mantenimiento/imagen/{id_mant}/1/')
        self.assertEqual((r.status_code, r['Content-Type']), (200, 'image/png'))
        self.assertEqual(self.get(USUARIO, f'/servicios/mantenimiento/imagen/{id_mant}/1/').status_code, 200)
        self.assertEqual(self.get(OTRO, f'/servicios/mantenimiento/imagen/{id_mant}/1/').status_code, 404)


class FlujoReservacionValidaciones(BaseFlujo):
    """Las reglas de horario se cumplen en el servidor aunque se salten en el navegador."""

    def dia_habil(self, dias=1):
        dia = date.today() + timedelta(days=dias)
        while dia.weekday() >= 5:
            dia += timedelta(days=1)
        return dia

    def apartar(self, credenciales=USUARIO, **cambios):
        datos = {'recurso': 'sala', 'fecha': self.dia_habil().isoformat(), 'hora_inicio': '10:00',
                 'duracion_min': '60', 'tipo_recurso': 'Sala de juntas', 'motivo': 'JUNTA'}
        datos.update(cambios)
        r = self.post(credenciales, '/reservaciones/guardar/', datos)
        return r.status_code, json.loads(r.content)

    def test_reglas_de_horario(self):
        domingo = date.today() + timedelta(days=(6 - date.today().weekday()) or 7)
        casos = {
            'domingo': {'fecha': domingo.isoformat()},
            'pasado': {'fecha': (date.today() - timedelta(days=1)).isoformat()},
            'antes de abrir': {'hora_inicio': '07:00'},
            'despues de cerrar': {'hora_inicio': '16:30', 'duracion_min': '60'},
            'bloque no de 30': {'duracion_min': '45'},
            'tipo invalido': {'tipo_recurso': 'Bodega'},
            'sin motivo': {'motivo': ''},
            'recurso invalido': {'recurso': 'auto'},
            'fecha mala': {'fecha': 'mañana'},
        }
        for caso, cambios in casos.items():
            estado, _ = self.apartar(**cambios)
            self.assertEqual(estado, 400, caso)
        self.assertEqual(valor("SELECT COUNT(*) FROM reservaciones"), 0)

    def test_sabado_cierra_a_la_una(self):
        sabado = date.today() + timedelta(days=(5 - date.today().weekday()) % 7 or 7)
        self.assertEqual(self.apartar(fecha=sabado.isoformat(), hora_inicio='12:30', duracion_min='60')[0], 400)
        self.assertEqual(self.apartar(fecha=sabado.isoformat(), hora_inicio='12:00', duracion_min='60')[0], 200)

    def test_empalmes(self):
        self.assertEqual(self.apartar()[0], 200)
        self.assertEqual(self.apartar(credenciales=OTRO, hora_inicio='10:30')[0], 400)
        self.assertEqual(self.apartar(credenciales=OTRO, tipo_recurso='Gerencia')[0], 200)
        self.assertEqual(self.apartar(credenciales=OTRO, hora_inicio='11:00')[0], 200)
        self.assertEqual(self.apartar(recurso='proyector', tipo_recurso='Proyector')[0], 200)
        self.assertEqual(self.apartar(recurso='proyector', tipo_recurso='Sala de usos múltiples')[0], 400)

    def test_rechazada_libera_el_horario(self):
        _, r = self.apartar()
        self.post(TI, f"/reservaciones/responder/{r['id']}/", {'accion': 'REC', 'motivo': 'OCUPADA'})
        self.assertEqual(self.apartar(credenciales=OTRO)[0], 200)

    def test_respuestas_invalidas(self):
        _, r = self.apartar()
        rid = r['id']
        self.assertEqual(self.post(TI, f'/reservaciones/responder/{rid}/', {'accion': 'XYZ'}).status_code, 400)
        self.assertEqual(self.post(TI, f'/reservaciones/responder/{rid}/', {'accion': 'REC'}).status_code, 400)
        self.assertEqual(self.post(TI, f'/reservaciones/responder/{rid}/', {'accion': 'CAN', 'motivo': 'X'}).status_code, 400)
        self.assertEqual(self.post(TI, '/reservaciones/responder/99999/', {'accion': 'APR'}).status_code, 404)
        self.post(TI, f'/reservaciones/responder/{rid}/', {'accion': 'APR'})
        self.assertEqual(self.post(TI, f'/reservaciones/responder/{rid}/', {'accion': 'APR'}).status_code, 400)

    def test_calendario_del_mes(self):
        _, r = self.apartar()
        dia = self.dia_habil()
        datos = json.loads(self.get(OTRO, '/reservaciones/sala/datos/', {'anio': dia.year, 'mes': dia.month}).content)
        reserva = [x for x in datos['reservas'] if x['id'] == r['id']][0]
        self.assertEqual((reserva['estatus'], reserva['es_propia']), ('PEN', False))
        self.assertEqual(self.get(OTRO, '/reservaciones/sala/datos/', {'anio': 'x'}).status_code, 400)
        self.assertEqual(self.get(OTRO, '/reservaciones/auto/datos/', {'anio': 2026, 'mes': 1}).status_code, 404)
        self.assertEqual(self.get(OTRO, '/reservaciones/auto/').status_code, 302)


class Despliegue(AccionesDeTicket, BaseFlujo):
    """Lo que permite actualizar el sistema sin cortar a quien lo está usando."""

    def test_salud_responde_ok_sin_sesion(self):
        r = Client().get('/salud/', **HOST)
        self.assertEqual((r.status_code, r.content), (200, b'ok'))

    def test_salud_responde_503_mientras_se_vacia_la_instancia(self):
        import os
        import tempfile
        from pathlib import Path
        from django.test import override_settings
        with tempfile.TemporaryDirectory() as carpeta:
            (Path(carpeta) / f'drenar-{os.getpid()}').touch()
            with override_settings(DIR_DESPLIEGUE=Path(carpeta)):
                self.assertEqual(Client().get('/salud/', **HOST).status_code, 503)
            with override_settings(DIR_DESPLIEGUE=Path(carpeta) / 'otra'):
                self.assertEqual(Client().get('/salud/', **HOST).status_code, 200)

    def test_peticion_interrumpida_no_deja_nada_a_medias(self):
        """Si algo falla después de escribir, la petición completa se deshace."""
        id_ticket = self.crear_ticket()
        cliente = self.como(USUARIO)
        cliente.raise_request_exception = False
        with mock.patch('backend.views._crear_notificacion', side_effect=RuntimeError('corte')):
            r = cliente.post(f'/tickets/cerrar/{id_ticket}/', **HOST)
        self.assertEqual(r.status_code, 500)
        self.assertFalse(valor("SELECT estatus_usuario FROM ticket_usuario WHERE id_ticket=%s", [id_ticket]))
        self.enviar(id_ticket)
        self.assertTrue(valor("SELECT estatus_usuario FROM ticket_usuario WHERE id_ticket=%s", [id_ticket]))

    def test_bitacora_no_anota_el_503_del_vaciado_pero_si_los_demas(self):
        import logging
        from types import SimpleNamespace
        from backend.registro import SinSaludNoDisponible
        filtro = SinSaludNoDisponible()

        def registro(ruta, codigo):
            r = logging.LogRecord('django.request', logging.ERROR, '', 0, 'x', None, None)
            r.request, r.status_code = SimpleNamespace(path=ruta), codigo
            return r
        self.assertFalse(filtro.filter(registro('/salud/', 503)))
        self.assertTrue(filtro.filter(registro('/salud/', 500)))
        self.assertTrue(filtro.filter(registro('/tickets/', 503)))
        self.assertTrue(filtro.filter(logging.LogRecord('backend', logging.ERROR, '', 0, 'x', None, None)))


class BitacoraPaginada(BaseFlujo):
    """Historial de cambios y accesos: 10 por página, buscador y filtros en el servidor."""

    def setUp(self):
        super().setUp()
        with connection.cursor() as c:
            c.execute("DELETE FROM bitacora")
            for n in range(25):
                c.execute("""INSERT INTO bitacora (fk_usuario, accion, tabla_afectada, registro_afectado, detalle, ip, fecha)
                             VALUES ('TEC01', %s, %s, %s, %s, '10.0.0.1', now() - %s * interval '1 day')""",
                          ['ALTA' if n % 2 else 'MODIFICA', 'cat_equipos' if n < 20 else 'usuarios',
                           f'R{n}', f'CAMBIO NUMERO {n}', n])
            for n in range(15):
                c.execute("""INSERT INTO bitacora (fk_usuario, accion, tabla_afectada, registro_afectado, ip, fecha)
                             VALUES ('USU01', %s, 'usuarios', 'USU01', '10.0.0.9', now() - %s * interval '1 hour')""",
                          ['LOGIN' if n % 3 else 'LOGOUT', n])

    def pagina(self, tipo, **filtros):
        r = self.get(TI, f'/configuracion/bitacora/{tipo}/', filtros)
        self.assertEqual(r.status_code, 200)
        datos = json.loads(r.content)
        return datos['tbody_html'].count('<tr>'), datos['stats'], datos['tbody_html']

    def test_pantalla_muestra_la_primera_pagina_de_cada_tabla(self):
        html = self.get(TI, '/configuracion/').content.decode()
        self.assertIn('Página 1 de 3', html)
        self.assertIn('Página 1 de 2', html)
        self.assertIn('CAMBIO NUMERO 0', html)
        self.assertNotIn('CAMBIO NUMERO 10<', html)

    def test_diez_por_pagina_y_paginas_fuera_de_rango(self):
        self.assertEqual(self.pagina('historial')[:2], (10, {'total': 25, 'pagina': 1, 'paginas': 3, 'filtrado': False}))
        filas, stats, html = self.pagina('historial', pagina=2)
        self.assertEqual((filas, stats['pagina']), (10, 2))
        self.assertIn('CAMBIO NUMERO 10<', html)
        self.assertEqual(self.pagina('historial', pagina=3)[0], 5)
        self.assertEqual(self.pagina('historial', pagina=99)[1]['pagina'], 3)
        self.assertEqual(self.pagina('historial', pagina='abc')[1]['pagina'], 1)
        self.assertEqual(self.pagina('accesos')[1]['total'], 16)  # 15 de prueba + el inicio de sesión de T.I.

    def test_buscador(self):
        filas, stats, html = self.pagina('historial', q='numero 7')
        self.assertEqual((filas, stats['total'], stats['filtrado']), (1, 1, True))
        self.assertEqual(self.pagina('historial', q='ana garcia')[1]['total'], 25)
        self.assertEqual(self.pagina('historial', q='%')[1]['total'], 0)
        self.assertEqual(self.pagina('historial', q="' OR 1=1 --")[1]['total'], 0)
        self.assertIn('No hay movimientos con esos filtros', self.pagina('historial', q='nada')[2])
        self.assertEqual(self.pagina('accesos', q='mariana')[1]['total'], 15)

    def test_filtros_de_accion_modulo_y_fechas(self):
        self.assertEqual(self.pagina('historial', accion='ALTA')[1]['total'], 12)
        self.assertEqual(self.pagina('historial', modulo='usuarios')[1]['total'], 5)
        self.assertEqual(self.pagina('historial', accion='LOGIN')[1]['total'], 0)
        hoy = date.today()
        self.assertEqual(self.pagina('historial', desde=(hoy - timedelta(days=2)).isoformat())[1]['total'], 3)
        self.assertEqual(self.pagina('historial', hasta=(hoy - timedelta(days=23)).isoformat())[1]['total'], 2)
        self.assertEqual(self.pagina('historial', desde='no-es-fecha')[1]['total'], 25)
        self.assertEqual(self.pagina('historial', hasta='9999-12-31')[1]['total'], 25)
        self.assertEqual(self.pagina('accesos', accion='LOGOUT')[1]['total'], 5)
        self.assertEqual(self.pagina('accesos', accion='ALTA')[1]['total'], 0)

    def test_opciones_de_filtro_salen_de_la_bitacora(self):
        html = self.get(TI, '/configuracion/').content.decode()
        self.assertIn('<option value="cat_equipos">Equipos</option>', html)
        self.assertIn('<option value="MODIFICA">Modifica</option>', html)
        self.assertNotIn('<option value="LOGIN">Login</option>', html)

    def test_solo_ti_puede_consultar(self):
        self.assertEqual(self.get(USUARIO, '/configuracion/bitacora/historial/').status_code, 302)
        self.assertEqual(Client().get('/configuracion/bitacora/accesos/', **HOST).status_code, 302)
        self.assertEqual(self.get(TI, '/configuracion/bitacora/usuarios/').status_code, 404)
