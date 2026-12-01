"""Etapa 3D.4C.5D.7B.3C.1A: consultas de servicios de solo lectura con estado proyectado."""

import ast
import hashlib
import inspect
import re
import shutil
import sqlite3
import textwrap
import unittest
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from unittest.mock import Mock, patch

import services.servicio_service as servicio_mod
import tests.test_diagnostico_recalculo_servicios_3d4c5d7a as diag
from services.actualizacion_estados_servicios import ActualizadorEstadosServicios
from services.servicio_service import ServicioService

D1, D2 = diag.D1, diag.D2
REFERENCIAS = (
    date(2024, 12, 31), date(2025, 1, 1), date(2025, 2, 1), date(2025, 2, 2), date(2025, 3, 14),
    D1, date(2025, 3, 16), date(2025, 3, 31), date(2025, 4, 1), D2, date(2030, 1, 1),
)
PERMITIDAS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
ESTADOS_VALIDOS = {"Activo", "Vencido", "Finalizado"}


class ConexionEstricta(sqlite3.Connection):
    """Solo autoriza lecturas; registra toda accion y cualquier commit."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.acciones = []
        self.commits = 0
        self.set_authorizer(self._autorizar)

    def _autorizar(self, accion, a1, a2, base, origen):
        self.acciones.append(accion)
        return sqlite3.SQLITE_OK if accion in PERMITIDAS else sqlite3.SQLITE_DENY

    def commit(self):
        self.commits += 1
        super().commit()


class Estricto:
    """Sustituto de conectar(): conexiones estrictas, en modo ro o rw."""

    def __init__(self, ruta, modo="rw", timeout=0.2):
        self.ruta, self.modo, self.timeout = ruta, modo, timeout
        self.conexiones = []

    def __call__(self):
        con = sqlite3.connect(
            Path(self.ruta).resolve().as_uri() + f"?mode={self.modo}", uri=True,
            factory=ConexionEstricta, timeout=self.timeout)
        self.conexiones.append(con)
        diag.ABIERTAS.append(con)
        return con

    @property
    def acciones(self):
        return [a for c in self.conexiones for a in c.acciones]

    @property
    def commits(self):
        return sum(c.commits for c in self.conexiones)


def _hash(ruta):
    return hashlib.sha256(Path(ruta).read_bytes()).hexdigest()


def _tipos(filas):
    if filas is None:
        return None
    if isinstance(filas, list):
        return [_tipos(f) for f in filas]
    return tuple((v, type(v).__name__) for v in filas)


class SoloLecturaBase(diag.BaseTemporal):
    def setUp(self):
        super().setUp()
        self.poblar_actual()

    def _copia(self, nombre):
        destino = str(self.raiz / f"{self.id().split('.')[-1]}_{nombre}.db")
        shutil.copy(self.ruta, destino)
        return destino

    @contextmanager
    def _sobre(self, ruta, hoy=None):
        """conectar() apuntando a ruta; si hay hoy, tambien fija date.today() del servicio."""
        with patch.object(servicio_mod, "conectar", Estricto(ruta)) as _:
            if hoy is None:
                yield
            else:
                with diag.fecha_del_sistema(hoy, servicio_mod):
                    yield

    def _actual_listar(self, ruta, cliente, hoy):
        with patch.object(servicio_mod, "conectar", diag.Instrumento(ruta)), \
                diag.fecha_del_sistema(hoy, servicio_mod):
            return ServicioService.listar(cliente)

    def _actual_obtener(self, ruta, id_, hoy):
        with patch.object(servicio_mod, "conectar", diag.Instrumento(ruta)), \
                diag.fecha_del_sistema(hoy, servicio_mod):
            return ServicioService.obtener(id_)


class FirmaYContratoTest(unittest.TestCase):
    def test_firmas_exactas(self):
        self.assertEqual(str(inspect.signature(ServicioService.listar_solo_lectura)),
                         "(cliente_id, fecha_referencia)")
        self.assertEqual(str(inspect.signature(ServicioService.obtener_solo_lectura)),
                         "(id_servicio, fecha_referencia)")
        for nombre in ("listar_solo_lectura", "obtener_solo_lectura"):
            self.assertIsInstance(inspect.getattr_static(ServicioService, nombre), staticmethod)

    def test_funciones_actuales_conservan_su_firma(self):
        self.assertEqual(str(inspect.signature(ServicioService.listar)), "(cliente_id)")
        self.assertEqual(str(inspect.signature(ServicioService.obtener)), "(id_servicio)")

    def test_fecha_de_referencia_es_obligatoria(self):
        with self.assertRaises(TypeError):
            ServicioService.listar_solo_lectura(1)
        with self.assertRaises(TypeError):
            ServicioService.obtener_solo_lectura(1)

    def test_analisis_estatico_sin_escrituras_commit_ni_coordinador(self):
        prohibidos = {"actualizar_estados_periodo", "recalcular_estados", "commit", "executemany",
                      "executescript", "invalidar", "forzar", "actualizar_si_corresponde",
                      "ActualizadorEstadosServicios", "rollback"}
        for nombre in ("listar_solo_lectura", "obtener_solo_lectura"):
            with self.subTest(nombre):
                fuente = textwrap.dedent(inspect.getsource(getattr(ServicioService, nombre)))
                arbol = ast.parse(fuente)
                for nodo in ast.walk(arbol):
                    if isinstance(nodo, ast.Attribute):
                        self.assertNotIn(nodo.attr, prohibidos)
                    if isinstance(nodo, ast.Name):
                        self.assertNotIn(nodo.id, prohibidos)
                    if isinstance(nodo, ast.Constant) and isinstance(nodo.value, str):
                        self.assertNotRegex(
                            nodo.value.upper() if not nodo.value.strip().startswith(
                                ("Equivalente", "Mismo")) else "",
                            r"\b(UPDATE|INSERT|DELETE|CREATE|DROP|ALTER|REPLACE|PRAGMA|VACUUM)\b")
                llamadas = [n for n in ast.walk(arbol) if isinstance(n, ast.Call)
                            and isinstance(n.func, ast.Attribute) and n.func.attr == "execute"]
                self.assertEqual(len(llamadas), 1)
                self.assertIn("_ESTADO_PERIODO_SQL", fuente)
                self.assertNotIn("SELECT *", fuente.upper().replace("SELECT\n", ""))

    def test_reutiliza_la_expresion_y_sus_dos_parametros(self):
        self.assertEqual(servicio_mod._ESTADO_PERIODO_SQL.count("?"), 2)
        for nombre in ("listar_solo_lectura", "obtener_solo_lectura"):
            fuente = inspect.getsource(getattr(ServicioService, nombre))
            self.assertEqual(fuente.count("_ESTADO_PERIODO_SQL"), 1)
            self.assertIn("(referencia, referencia,", fuente)

    def test_metodos_preexistentes_no_cambian_de_orden_ni_de_estado(self):
        fuente = Path(servicio_mod.__file__).read_text(encoding="utf-8")
        for nombre in ("listar", "obtener", "listar_para_renovacion", "guardar", "actualizar",
                       "renovar_periodos", "actualizar_estados_periodo", "recalcular_estados"):
            self.assertRegex(fuente, rf"@staticmethod\s+def {nombre}\(")


class ValidacionDeFechaTest(SoloLecturaBase):
    def _no_conectar(self):
        return patch.object(servicio_mod, "conectar", Mock(side_effect=AssertionError("abrio SQLite")))

    def test_fecha_invalida_se_rechaza_antes_de_abrir_sqlite(self):
        casos = (("x", ValueError), ("2025-3-1", ValueError), ("2025-02-30", ValueError), ("", ValueError),
                 ("2025/03/15", ValueError), ("2025-03-15 10:00", ValueError), (None, TypeError),
                 (20250315, TypeError), (1.5, TypeError), (b"2025-03-15", TypeError))
        for valor, error in casos:
            with self.subTest(repr(valor)):
                with self._no_conectar() as conectar:
                    with self.assertRaises(error):
                        ServicioService.listar_solo_lectura(1, valor)
                    with self.assertRaises(error):
                        ServicioService.obtener_solo_lectura(1, valor)
                    conectar.assert_not_called()

    def test_acepta_date_datetime_y_texto_con_el_mismo_resultado(self):
        base = ServicioService.listar_solo_lectura(1, D1)
        self.assertEqual(ServicioService.listar_solo_lectura(1, "2025-03-15"), base)
        self.assertEqual(ServicioService.listar_solo_lectura(1, datetime(2025, 3, 15, 23, 59)), base)
        self.assertEqual(ServicioService.obtener_solo_lectura(3, datetime(2025, 3, 15, 1)),
                         ServicioService.obtener_solo_lectura(3, "2025-03-15"))

    def test_no_depende_de_date_today(self):
        class FechaHostil(date):
            @classmethod
            def today(cls):
                raise AssertionError("uso de date.today()")

        with patch.object(servicio_mod, "date", FechaHostil):
            # la validacion acepta solo texto aqui porque date queda sustituido; no se consulta today()
            self.assertEqual(ServicioService.obtener_solo_lectura(2, "2025-03-15")[11], "Vencido")
            self.assertEqual(ServicioService.obtener_solo_lectura(1, "2025-03-15")[11], "Activo")


class EquivalenciaTest(SoloLecturaBase):
    def test_listar_equivale_a_listar_actual_para_cada_cliente_y_fecha(self):
        for ref in REFERENCIAS:
            for cliente in (1, 2, 999, 0, -1):
                with self.subTest(ref=ref, cliente=cliente):
                    a, b = self._copia("a"), self._copia("b")
                    esperado = self._actual_listar(a, cliente, ref)
                    with patch.object(servicio_mod, "conectar", Estricto(b)):
                        obtenido = ServicioService.listar_solo_lectura(cliente, ref)
                    self.assertEqual(_tipos(obtenido), _tipos(esperado))
                    self.assertEqual(len(obtenido), len(esperado))
                    if cliente in (999, 0, -1):
                        self.assertEqual(obtenido, [])

    def test_obtener_equivale_a_obtener_actual_para_cada_id_y_fecha(self):
        for ref in REFERENCIAS:
            for id_ in list(range(1, 10)) + [99, 0, 1000]:
                with self.subTest(ref=ref, id=id_):
                    a, b = self._copia("a"), self._copia("b")
                    esperado = self._actual_obtener(a, id_, ref)
                    with patch.object(servicio_mod, "conectar", Estricto(b)):
                        obtenido = ServicioService.obtener_solo_lectura(id_, ref)
                    self.assertEqual(_tipos(obtenido), _tipos(esperado))
                    if id_ in (99, 0, 1000):
                        self.assertIsNone(obtenido)

    def test_cantidad_orden_y_posicion_de_columnas(self):
        a, b = self._copia("a"), self._copia("b")
        esperado = self._actual_listar(a, 1, D1)
        with patch.object(servicio_mod, "conectar", Estricto(b)):
            obtenido = ServicioService.listar_solo_lectura(1, D1)
            unico = ServicioService.obtener_solo_lectura(1, D1)
        self.assertGreater(len(obtenido), 1)
        self.assertEqual([f[2] for f in obtenido], sorted(f[2] for f in obtenido))
        self.assertEqual({len(f) for f in obtenido}, {13})
        self.assertEqual(len(unico), 12)
        self.assertEqual([f[0] for f in obtenido], [f[0] for f in esperado])
        for fila in obtenido:
            self.assertEqual(fila[8], (fila[4] * fila[5]) - fila[6])  # total
            self.assertIn(fila[12], ESTADOS_VALIDOS)
        self.assertEqual(unico, tuple(x for i, x in enumerate(esperado[0]) if i != 8))

    def test_estados_activo_vencido_y_finalizado_renovables_y_no_renovables(self):
        with patch.object(servicio_mod, "conectar", Estricto(self.ruta)):
            self.assertEqual(ServicioService.obtener_solo_lectura(1, D1)[11], "Activo")      # futuro
            self.assertEqual(ServicioService.obtener_solo_lectura(2, D1)[11], "Vencido")     # renovable
            self.assertEqual(ServicioService.obtener_solo_lectura(3, D1)[11], "Finalizado")  # no renovable
            self.assertEqual(ServicioService.obtener_solo_lectura(4, D1)[11], "Activo")      # activo=0, fin NULL
        self.assertEqual(ServicioService.obtener_solo_lectura(4, D1)[7], 0)

    def test_fecha_anterior_igual_y_posterior_a_la_referencia_y_retroceso(self):
        def estado(id_, ref):
            return ServicioService.obtener_solo_lectura(id_, ref)[11]

        # servicio 1 termina el 2025-03-31
        self.assertEqual(estado(1, "2025-03-30"), "Activo")
        self.assertEqual(estado(1, "2025-03-31"), "Activo")
        self.assertEqual(estado(1, "2025-04-01"), "Vencido")
        self.assertEqual(estado(1, "2025-03-31"), "Activo")  # retroceso de fecha, sin memoria
        self.assertEqual(estado(1, "2025-01-01"), "Activo")

    def test_cambio_de_dia_proyecta_sin_persistir(self):
        antes = diag._estados(self.ruta)
        d1 = {f[0]: f[12] for f in ServicioService.listar_solo_lectura(1, D1)}
        d2 = {f[0]: f[12] for f in ServicioService.listar_solo_lectura(1, D2)}
        self.assertEqual(d1[1], "Activo")
        self.assertEqual(d2[1], "Vencido")
        self.assertEqual(diag._estados(self.ruta), antes)

    def test_fechas_vacias_nulas_e_invalidas_conservan_las_reglas_existentes(self):
        for fin, ren, activo, ref, esperado, descripcion in diag.ReglasDeEstadoTest.CASOS:
            with self.subTest(descripcion):
                con = sqlite3.connect(self.ruta)
                con.execute("DELETE FROM servicios")
                diag._servicio(con, 1, "2025-01-01", fin, ren, activo, "Manual")
                con.commit()
                con.close()
                copia = self._copia("regla")
                self.assertEqual(ServicioService.obtener_solo_lectura(1, ref)[11], esperado)
                self.assertEqual(ServicioService.listar_solo_lectura(1, ref)[0][12], esperado)
                self.assertEqual(self._actual_obtener(copia, 1, date.fromisoformat(ref))[11], esperado)
                self.assertEqual(diag._estados(self.ruta)[1], "Manual")

    def test_estados_historicos_o_manuales_persistidos_no_influyen_en_la_proyeccion(self):
        con = sqlite3.connect(self.ruta)
        con.execute("UPDATE servicios SET estado_periodo='Cancelado' WHERE id IN (1, 2)")
        con.execute("UPDATE servicios SET estado_periodo=NULL WHERE id=3")
        con.execute("UPDATE servicios SET estado_periodo='Basura' WHERE id=5")
        con.commit()
        con.close()
        a = self._copia("a")
        esperado = self._actual_listar(a, 1, D1)
        obtenido = ServicioService.listar_solo_lectura(1, D1)
        self.assertEqual(_tipos(obtenido), _tipos(esperado))
        self.assertEqual({f[0]: f[12] for f in obtenido}[1], "Activo")
        self.assertEqual({f[0]: f[12] for f in obtenido}[3], "Finalizado")
        persistidos = diag._estados(self.ruta)
        self.assertEqual((persistidos[1], persistidos[2], persistidos[3], persistidos[5]),
                         ("Cancelado", "Cancelado", None, "Basura"))

    def test_proyeccion_correcta_con_estados_persistidos_desactualizados(self):
        persistidos = diag._estados(self.ruta)
        self.assertEqual(persistidos[2], "Activo")  # desactualizado: ya vencido en D1
        self.assertEqual(ServicioService.obtener_solo_lectura(2, D1)[11], "Vencido")
        self.assertEqual(diag._estados(self.ruta)[2], "Activo")  # la consulta no lo corrigio

    def test_secuencia_alta_y_valores_nulos_se_devuelven_tal_cual(self):
        con = sqlite3.connect(self.ruta)
        con.execute("UPDATE servicios SET descripcion=NULL, fecha_inicio=NULL WHERE id=1")
        con.commit()
        con.close()
        fila = ServicioService.obtener_solo_lectura(1, D1)
        self.assertIsNone(fila[3])
        self.assertIsNone(fila[8])


class AusenciaDeEscriturasTest(SoloLecturaBase):
    def _ejecutar_todo(self, conectar):
        with patch.object(servicio_mod, "conectar", conectar):
            for ref in REFERENCIAS:
                ServicioService.listar_solo_lectura(1, ref)
                ServicioService.listar_solo_lectura(2, ref)
                ServicioService.listar_solo_lectura(999, ref)
                for id_ in (1, 2, 3, 4, 5, 99):
                    ServicioService.obtener_solo_lectura(id_, ref)

    def test_el_autorizador_solo_ve_lecturas_y_no_hay_commits(self):
        estricto = Estricto(self.ruta)
        self._ejecutar_todo(estricto)
        self.assertTrue(estricto.conexiones)
        self.assertTrue(set(estricto.acciones) <= PERMITIDAS, set(estricto.acciones) - PERMITIDAS)
        self.assertEqual(estricto.commits, 0)
        for con in estricto.conexiones:
            with self.assertRaises(sqlite3.ProgrammingError):  # todas cerradas
                con.execute("SELECT 1")

    def test_el_instrumento_de_escrituras_queda_vacio(self):
        instrumento = diag.Instrumento(self.ruta)
        self._ejecutar_todo(instrumento)
        self.assertEqual(instrumento.escrituras, set())
        self.assertEqual(instrumento.commits, [])
        self.assertTrue(all(c.total_changes == 0 for c in instrumento.conexiones if not self._cerrada(c)))

    @staticmethod
    def _cerrada(con):
        try:
            con.execute("SELECT 1")
            return False
        except sqlite3.ProgrammingError:
            return True

    def test_una_escritura_seria_denegada_por_el_autorizador_de_la_prueba(self):
        con = Estricto(self.ruta)()
        with self.assertRaises(sqlite3.DatabaseError):
            con.execute("UPDATE servicios SET estado_periodo='X'")
        con.close()
        self.assertNotIn("X", set(diag._estados(self.ruta).values()))

    def test_archivo_byte_a_byte_identico_y_datos_conservados(self):
        antes_hash = _hash(self.ruta)
        antes = diag._snapshot(self.ruta)
        contexto = diag._contexto(self.ruta)
        self.assertEqual(contexto["huella"], diag.HUELLA_ACTUAL)
        self._ejecutar_todo(Estricto(self.ruta))
        self.assertEqual(_hash(self.ruta), antes_hash)
        self.assertEqual(diag._snapshot(self.ruta), antes)  # valores y tipos de almacenamiento
        despues = diag._contexto(self.ruta)
        self.assertEqual(despues, contexto)
        self.assertEqual(despues["huella"], diag.HUELLA_ACTUAL)
        self.assertEqual(despues["integridad"], [("ok",)])
        self.assertEqual(despues["fk"], [])
        self.assertIn(("servicios", 99), [(k, v) for k, v in despues["secuencias"].items()
                                          if v == 99 and k == "servicios"])

    def test_importes_descuentos_fechas_relaciones_y_secuencias_intactos(self):
        con = sqlite3.connect(self.ruta)
        relacionadas = {
            t: con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            for (t,) in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        secuencias = dict(con.execute("SELECT name, seq FROM sqlite_sequence"))
        con.close()
        datos = diag._snapshot(self.ruta)
        self._ejecutar_todo(Estricto(self.ruta))
        con = sqlite3.connect(self.ruta)
        self.assertEqual(relacionadas, {
            t: con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in relacionadas})
        self.assertEqual(secuencias, dict(con.execute("SELECT name, seq FROM sqlite_sequence")))
        con.close()
        self.assertEqual(diag._snapshot(self.ruta), datos)

    def test_funciona_con_base_abierta_en_modo_ro(self):
        antes = _hash(self.ruta)
        estricto = Estricto(self.ruta, modo="ro")
        with patch.object(servicio_mod, "conectar", estricto):
            filas = ServicioService.listar_solo_lectura(1, D1)
            fila = ServicioService.obtener_solo_lectura(2, D1)
        self.assertTrue(filas)
        self.assertEqual(fila[11], "Vencido")
        self.assertEqual(_hash(self.ruta), antes)
        # las lecturas actuales, en cambio, no funcionan en ro
        with patch.object(servicio_mod, "conectar", Estricto(self.ruta, modo="ro")):
            with self.assertRaises(sqlite3.DatabaseError):
                ServicioService.listar(1)

    def test_no_invoca_actualizar_ni_recalcular(self):
        with patch.object(ServicioService, "actualizar_estados_periodo",
                          side_effect=AssertionError("actualizar")) as a, \
                patch.object(ServicioService, "recalcular_estados",
                             side_effect=AssertionError("recalcular")) as r:
            ServicioService.listar_solo_lectura(1, D1)
            ServicioService.obtener_solo_lectura(1, D1)
            a.assert_not_called()
            r.assert_not_called()

    def test_conexion_cerrada_incluso_si_la_consulta_falla(self):
        estricto = Estricto(self.ruta)
        con = sqlite3.connect(self.ruta)
        con.execute("DROP TABLE servicios")
        con.commit()
        con.close()
        with patch.object(servicio_mod, "conectar", estricto):
            with self.assertRaises(sqlite3.OperationalError):
                ServicioService.listar_solo_lectura(1, D1)
            with self.assertRaises(sqlite3.OperationalError):
                ServicioService.obtener_solo_lectura(1, D1)
        self.assertEqual(len(estricto.conexiones), 2)
        for con in estricto.conexiones:
            self.assertTrue(self._cerrada(con))


class ConcurrenciaTest(SoloLecturaBase):
    """Lecturas con otro escritor. Limitacion real: un escritor en EXCLUSIVE (DELETE) bloquea lectores."""

    def _base(self, modo):
        ruta = str(self.raiz / f"conc_{modo}_{self.id().split('.')[-1]}.db")
        shutil.copy(self.ruta, ruta)
        con = sqlite3.connect(ruta, isolation_level=None)
        self.assertEqual(con.execute(f"PRAGMA journal_mode={modo}").fetchone()[0].upper(), modo)
        con.close()
        return ruta

    def _escritor(self, ruta, inicio="BEGIN IMMEDIATE"):
        con = sqlite3.connect(ruta, isolation_level=None)
        con.execute(inicio)
        con.execute("INSERT INTO servicios(id, cliente_id, concepto, importe, fecha_inicio, fecha_fin, renovable)"
                    " VALUES (500, 1, 'Escritor', 1, '2025-01-01', '2025-01-02', 1)")
        self.addCleanup(self._cerrar_escritor, con)
        return con

    @staticmethod
    def _cerrar_escritor(con):
        try:
            if con.in_transaction:
                con.execute("ROLLBACK")
            con.close()
        except sqlite3.ProgrammingError:
            pass  # ya cerrado por la prueba

    def test_lectura_con_escritor_begin_immediate_en_delete_y_wal(self):
        for modo in ("DELETE", "WAL"):
            with self.subTest(modo):
                ruta = self._base(modo)
                esperado = self._actual_listar(self._copia("a"), 1, D1)
                escritor = self._escritor(ruta)
                estricto = Estricto(ruta)
                with patch.object(servicio_mod, "conectar", estricto):
                    filas = ServicioService.listar_solo_lectura(1, D1)
                    fila = ServicioService.obtener_solo_lectura(2, D1)
                    self.assertIsNone(ServicioService.obtener_solo_lectura(500, D1))  # sin lectura sucia
                self.assertEqual(_tipos(filas), _tipos(esperado))
                self.assertEqual(fila[11], "Vencido")
                self.assertEqual(estricto.commits, 0)
                self.assertTrue(escritor.in_transaction)  # el escritor conserva su transaccion
                escritor.execute("ROLLBACK")
                escritor.close()
                con = sqlite3.connect(ruta)
                self.assertEqual(con.execute("SELECT COUNT(*) FROM servicios WHERE id=500").fetchone()[0], 0)
                con.close()

    def test_las_lecturas_actuales_si_chocan_con_el_mismo_escritor(self):
        for modo in ("DELETE", "WAL"):
            with self.subTest(modo):
                ruta = self._base(modo)
                escritor = self._escritor(ruta)
                with patch.object(servicio_mod, "conectar", diag.Instrumento(ruta)), \
                        diag.fecha_del_sistema(D1, servicio_mod):
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        ServicioService.listar(1)
                escritor.execute("ROLLBACK")
                escritor.close()

    def test_limitacion_documentada_escritor_exclusivo_bloquea_en_delete_pero_no_en_wal(self):
        ruta = self._base("DELETE")
        escritor = self._escritor(ruta, "BEGIN EXCLUSIVE")
        with patch.object(servicio_mod, "conectar", Estricto(ruta, timeout=0.2)):
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                ServicioService.listar_solo_lectura(1, D1)
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                ServicioService.obtener_solo_lectura(1, D1)
        escritor.execute("ROLLBACK")
        escritor.close()
        # tras liberar, la lectura vuelve a funcionar y no dejo bloqueos propios
        with patch.object(servicio_mod, "conectar", Estricto(ruta)):
            self.assertTrue(ServicioService.listar_solo_lectura(1, D1))

        ruta = self._base("WAL")
        escritor = self._escritor(ruta, "BEGIN EXCLUSIVE")
        with patch.object(servicio_mod, "conectar", Estricto(ruta)):
            self.assertTrue(ServicioService.listar_solo_lectura(1, D1))
        escritor.execute("ROLLBACK")
        escritor.close()

    def test_la_consulta_no_retiene_bloqueos_y_otro_escritor_puede_escribir_despues(self):
        for modo in ("DELETE", "WAL"):
            with self.subTest(modo):
                ruta = self._base(modo)
                with patch.object(servicio_mod, "conectar", Estricto(ruta)):
                    ServicioService.listar_solo_lectura(1, D1)
                    ServicioService.obtener_solo_lectura(1, D1)
                con = sqlite3.connect(ruta, isolation_level=None, timeout=0.2)
                con.execute("BEGIN IMMEDIATE")
                con.execute("UPDATE servicios SET descripcion='ok' WHERE id=1")
                con.execute("COMMIT")
                con.close()

    def test_lectura_en_ro_con_escritor_en_delete_y_wal(self):
        for modo in ("DELETE", "WAL"):
            with self.subTest(modo):
                ruta = self._base(modo)
                escritor = self._escritor(ruta)
                with patch.object(servicio_mod, "conectar", Estricto(ruta, modo="ro")):
                    self.assertTrue(ServicioService.listar_solo_lectura(1, D1))
                escritor.execute("ROLLBACK")
                escritor.close()


class CoordinadorIntactoTest(SoloLecturaBase):
    def _coordinador(self):
        recalcular = Mock(name="recalcular")
        return ActualizadorEstadosServicios("temporal", proveedor_fecha=lambda: D1,
                                            recalcular=recalcular), recalcular

    def _consultas(self):
        ServicioService.listar_solo_lectura(1, D1)
        ServicioService.obtener_solo_lectura(1, D2)

    @staticmethod
    def _estado(a):
        return (a.ultima_fecha_confirmada, a.fecha_vigente, a.incertidumbre, a.bloqueo_recursos,
                a.ultimo_resultado)

    def test_conserva_bloqueo_por_incertidumbre(self):
        a, recalcular = self._coordinador()
        a._registrar_incertidumbre(D1, RuntimeError("incierto"))
        antes = self._estado(a)
        self._consultas()
        self.assertEqual(self._estado(a), antes)
        self.assertIs(a.incertidumbre, antes[2])
        recalcular.assert_not_called()

    def test_conserva_bloqueo_de_recursos(self):
        a, recalcular = self._coordinador()
        a._registrar_bloqueo_recursos(D1, RuntimeError("recursos"))
        antes = self._estado(a)
        self._consultas()
        self.assertEqual(self._estado(a), antes)
        self.assertIs(a.bloqueo_recursos, antes[3])
        recalcular.assert_not_called()

    def test_no_levanta_ni_crea_vigencia(self):
        a, recalcular = self._coordinador()
        self._consultas()
        self.assertEqual(self._estado(a), (None, None, None, None, None))
        recalcular.assert_not_called()
        a._registrar_incertidumbre(D1, RuntimeError("x"))
        self._consultas()
        self.assertEqual(a.fecha_vigente, None)
        self.assertEqual(a.actualizar_si_corresponde().estado.name, "BLOQUEADA_INCIERTA")
        recalcular.assert_not_called()

    def test_el_modulo_no_importa_al_coordinador_para_las_consultas(self):
        fuente = Path(servicio_mod.__file__).read_text(encoding="utf-8")
        self.assertNotRegex(fuente, r"(?m)^\s*(from|import)\s+services\.actualizacion_estados_servicios")
        self.assertIsNone(re.search(r"actualizacion_estados_servicios", fuente))


if __name__ == "__main__":
    unittest.main()
