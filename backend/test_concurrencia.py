"""Pruebas de concurrencia: varias personas hacen lo mismo en el mismo instante.

A diferencia de las demás pruebas, aquí cada hilo abre su propia conexión y los
cambios se confirman de verdad (TransactionTestCase); si no, ningún hilo vería
lo que hizo el otro. La estructura se crea al iniciar y se borra al terminar,
siempre en la base de prueba. Nunca tocan Sistema-Ticket.
"""
import threading
from datetime import date, timedelta

from django.db import connection, connections
from django.test import Client, TransactionTestCase

from backend.tests import ESQUEMA, DATOS, aceptar_aviso
from backend.test_flujos import FIRMA, HOST

HILOS = 8


def filas(sql, params=None):
    with connection.cursor() as c:
        c.execute(sql, params or [])
        return c.fetchall()


class Concurrencia(TransactionTestCase):

    def setUp(self):
        with connection.cursor() as c:
            c.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'")
            self._previas = {t for (t,) in c.fetchall()}
            c.execute(ESQUEMA)
            c.execute(DATOS)
            aceptar_aviso(c, 'TEC01', 'USU01', 'USU02', 'SAL02')

    def tearDown(self):
        with connection.cursor() as c:
            c.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'")
            nuevas = [t for (t,) in c.fetchall() if t not in self._previas]
            if nuevas:
                c.execute('DROP TABLE ' + ', '.join(f'"{t}"' for t in nuevas) + ' CASCADE')
            c.execute("SELECT sequencename FROM pg_sequences WHERE schemaname='public' AND sequencename LIKE 'sec\\_%'")
            for (s,) in c.fetchall():
                c.execute(f'DROP SEQUENCE IF EXISTS "{s}" CASCADE')

    def entrar(self, usuario, clave):
        cli = Client()
        cli.post('/', {'username': usuario, 'password': clave}, **HOST)
        return cli

    def a_la_vez(self, peticiones):
        """Lanza cada (cliente, url, datos) en su hilo y los suelta juntos."""
        barrera = threading.Barrier(len(peticiones))
        codigos, errores = [], []

        def correr(cli, url, datos):
            try:
                barrera.wait()
                codigos.append(cli.post(url, datos, **HOST).status_code)
            except Exception as e:  # se reporta abajo; un hilo no debe tumbar la prueba
                errores.append(repr(e))
            finally:
                connections.close_all()

        hilos = [threading.Thread(target=correr, args=p) for p in peticiones]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join(30)
        self.assertEqual(errores, [])
        return codigos

    def dia_habil(self):
        dia = date.today() + timedelta(days=1)
        while dia.weekday() >= 5:
            dia += timedelta(days=1)
        return dia.isoformat()

    def test_misma_sala_y_hora_solo_entra_una(self):
        usuarios = [('usuario', 'Clave-Usuario-1'), ('otro', 'Clave-Otro-1'), ('salas', 'Clave-Salas-1')]
        clientes = [self.entrar(*u) for u in usuarios]
        datos = {'recurso': 'sala', 'fecha': self.dia_habil(), 'hora_inicio': '10:00',
                 'duracion_min': '60', 'tipo_recurso': 'Sala de juntas', 'motivo': 'JUNTA'}
        peticiones = [(clientes[i % 3], '/reservaciones/guardar/', datos) for i in range(HILOS)]
        codigos = self.a_la_vez(peticiones)
        apartadas = filas("SELECT COUNT(*) FROM reservaciones WHERE estatus='PEN'")[0][0]
        self.assertEqual(apartadas, 1, f'respuestas: {sorted(codigos)}')
        self.assertEqual(codigos.count(200), 1)

    def test_doble_clic_en_enviar_avisa_una_sola_vez(self):
        cli = self.entrar('usuario', 'Clave-Usuario-1')
        self.a_la_vez([(cli, '/tickets/cerrar/T1/', {})] * HILOS)
        avisos = filas("SELECT COUNT(*) FROM notificaciones WHERE fk_ticket='T1'")[0][0]
        self.assertEqual(avisos, 1)  # un solo T.I. activo en los datos de prueba

    def test_dos_tecnicos_atienden_el_mismo_ticket(self):
        with connection.cursor() as c:
            c.execute("UPDATE ticket_usuario SET estatus_usuario=TRUE WHERE id_ticket='T1'")
        cli = self.entrar('tecnico', 'Clave-Tecnico-1')
        self.a_la_vez([(cli, '/tickets/atender/T1/', {})] * HILOS)
        self.assertEqual(filas("SELECT COUNT(*) FROM seguimiento_ticket WHERE fk_ticket='T1'")[0][0], 1)

    def test_doble_clic_en_firmar_cierra_una_sola_vez(self):
        with connection.cursor() as c:
            c.execute("UPDATE ticket_usuario SET estatus_usuario=TRUE, estatus='PRO' WHERE id_ticket='T1'")
            c.execute("""INSERT INTO seguimiento_ticket (fk_ticket, fk_usuario_ti, estatus_firmas,
                             fecha_creacion_atencion, fk_equipo, diagnostico, solucion)
                         VALUES ('T1','TEC01','PTI', now(), 'EQ1', 'X', 'Y')""")
        cli = self.entrar('usuario', 'Clave-Usuario-1')
        self.a_la_vez([(cli, '/tickets/firma-usuario/guardar/T1/', {'firma_usuario_json': FIRMA})] * HILOS)
        self.assertEqual(filas("SELECT estatus FROM ticket_usuario WHERE id_ticket='T1'")[0][0], 'FIN')
        self.assertEqual(filas("""SELECT COUNT(*) FROM seguimiento_ticket
                                  WHERE fk_ticket='T1' AND estatus_firmas='FIN'""")[0][0], 1)
