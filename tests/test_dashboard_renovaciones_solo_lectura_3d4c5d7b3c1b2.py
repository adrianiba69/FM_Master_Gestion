"""3D.4C.5D.7B.3C.1B.2: Dashboard y listar_para_renovacion ya no recalculan estado_periodo.

Solo bases SQLite ficticias en archivos temporales.
"""
import ast
import inspect
import shutil
import sqlite3
import unittest
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import database as database_real
import services.contacto_service as contacto_mod
import services.dashboard_service as dashboard_mod
import services.notificacion_service as notificacion_mod
import services.prioridad_service as prioridad_mod
import services.oportunidad_service as oportunidad_mod
import services.resumen_service as resumen_mod
import services.servicio_service as servicio_mod
import services.tarea_service as tarea_mod
import tests.test_diagnostico_recalculo_servicios_3d4c5d7a as diag
import tests.test_informes_solo_lectura_3d4c5d7b3c1b1 as inf
from services.actualizacion_estados_servicios import ActualizadorEstadosServicios
from services.dashboard_service import DashboardService
from services.informes_service import InformesService
from services.prioridad_service import PrioridadService
from services.servicio_service import ServicioService
from tests.test_consultas_servicios_solo_lectura_3d4c5d7b3c1a import PERMITIDAS, Estricto, _hash, _tipos

D1, D2 = diag.D1, diag.D2
RAIZ = Path(__file__).resolve().parents[1]
REFERENCIAS = inf.REFERENCIAS
MODULOS_DASHBOARD = (dashboard_mod, resumen_mod, tarea_mod, contacto_mod, oportunidad_mod, notificacion_mod)
COLUMNAS_RENOVACION = ("id", "cliente_id", "cliente", "concepto", "fecha_inicio", "fecha_fin",
                       "importe", "descuento", "estado")
HORA_FIJA = time(12, 0)
# Modulos que, desde 2C.1, capturan datetime.now(); en los demas solo se fija date.today().
MODULOS_CON_DATETIME = (dashboard_mod, notificacion_mod, prioridad_mod, tarea_mod, contacto_mod, oportunidad_mod)


@contextmanager
def instante_del_sistema(referencia, *modulos):
    """Fija date.today() y datetime.now() con un mismo instante (solo en memoria).

    `referencia` es un date (se combina con HORA_FIJA) o un datetime exacto.
    """
    instante = referencia if isinstance(referencia, datetime) else datetime.combine(referencia, HORA_FIJA)
    hoy = instante.date()

    class FechaFija(date):
        @classmethod
        def today(cls):
            return hoy

    class FechaHoraFija(datetime):
        @classmethod
        def now(cls, tz=None):
            return instante

    with ExitStack() as pila:
        for modulo in modulos:
            if hasattr(modulo, "date"):
                pila.enter_context(patch.object(modulo, "date", FechaFija))
            if modulo in MODULOS_CON_DATETIME:
                pila.enter_context(patch.object(modulo, "datetime", FechaHoraFija))
        yield


def hoy_en(referencia):
    """Equivalente de diag.hoy_en que controla tambien datetime.now() de los modulos de lectura."""
    return instante_del_sistema(referencia, database_real, servicio_mod, *MODULOS_CON_DATETIME)


def _resultado(llamada):
    """Resultado o error: la equivalencia incluye los errores que ya producian las reglas vigentes."""
    try:
        return ("ok", _tipos_ext(llamada()))
    except Exception as error:  # noqa: BLE001 - se compara tal cual
        return ("error", type(error).__name__, str(error))


def _tipos_ext(valor):
    if isinstance(valor, dict):
        return {k: _tipos_ext(v) for k, v in valor.items()}
    if isinstance(valor, (list, tuple)):
        return [_tipos_ext(v) for v in valor]
    return (valor, type(valor).__name__)


class Base(inf.InformesBase):
    def setUp(self):
        super().setUp()
        diag._crear_base(self.ruta, D1)  # normaliza las fechas invalidas como el arranque habitual
        con = sqlite3.connect(self.ruta)
        diag._servicio(con, 30, "2025-03-01", "2025-03-20", 1, 1, "Activo", 1)
        diag._servicio(con, 31, "2025-03-01", "2025-03-28", 1, 1, "Activo", 2)
        # renovaciones: una el dia D1 (estado "Renovado") y otra anterior; cubren "ultima_renovacion"
        for servicio, cliente, fecha in ((1, 1, "2025-03-15 09:00:00"), (2, 1, "2025-02-10 09:00:00"),
                                         (21, 2, "2025-03-16 10:00:00")):
            con.execute(
                "INSERT INTO servicio_renovaciones(servicio_id, cliente_id, fecha_renovacion,"
                " fecha_inicio_anterior, fecha_fin_anterior, fecha_inicio_nueva, fecha_fin_nueva)"
                " VALUES (?,?,?,?,?,?,?)",
                (servicio, cliente, fecha, "2025-01-01", "2025-02-01", "2025-03-01", "2025-03-31"))
        con.commit()
        con.close()
        self.respaldo = MagicMock()
        self.respaldo.existe_backup_del_dia.return_value = True

    def _backups(self):
        return patch.object(dashboard_mod, "BackupService", self.respaldo), \
            patch.object(notificacion_mod, "BackupService", self.respaldo)

    def _dashboard(self, ruta, ref):
        """Dashboard sobre la copia indicada (todos los servicios usan database.DB_NAME)."""
        b1, b2 = self._backups()
        with patch.object(database_real, "DB_NAME", ruta), hoy_en(ref), b1, b2:
            return DashboardService.obtener_indicadores()

    def _renovaciones(self, ruta, ref):
        with patch.object(servicio_mod, "conectar", Estricto(ruta, "ro")):
            return ServicioService.listar_para_renovacion(ref)

    def _manual(self):
        copia = self._copia("manual")
        con = sqlite3.connect(copia)
        con.execute("UPDATE servicios SET estado_periodo='Basura'")
        con.execute("UPDATE servicios SET estado_periodo=NULL WHERE id IN (3, 21)")
        con.commit()
        con.close()
        return copia


class VerificacionEstaticaTest(unittest.TestCase):
    def test_firmas_publicas_sin_cambios(self):
        parametros = inspect.signature(DashboardService.obtener_indicadores).parameters
        self.assertEqual(list(parametros), ["fecha_referencia"])
        self.assertIsNone(parametros["fecha_referencia"].default)
        self.assertEqual(list(inspect.signature(ServicioService.listar_para_renovacion).parameters),
                         ["fecha_referencia"])

    def test_unicos_disparadores_restantes_de_actualizar_estados_periodo(self):
        encontrados = set()
        for carpeta in ("services", "views"):
            for ruta in sorted((RAIZ / carpeta).glob("*.py")):
                arbol = ast.parse(ruta.read_text(encoding="utf-8"))
                for funcion in ast.walk(arbol):
                    if isinstance(funcion, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        for nodo in ast.walk(funcion):
                            if isinstance(nodo, ast.Call):
                                f = nodo.func
                                nombre = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
                                if nombre == "actualizar_estados_periodo":
                                    encontrados.add((ruta.name, funcion.name))
        self.assertEqual(encontrados, {("servicio_service.py", "listar"), ("servicio_service.py", "obtener"),
                                       ("cierre_mensual_service.py", "analizar_servicios")})

    def test_ni_dashboard_ni_renovaciones_escriben_ni_referencian_el_estado_persistido(self):
        fuente = Path(dashboard_mod.__file__).read_text(encoding="utf-8")
        self.assertNotIn("estado_periodo", fuente)
        self.assertNotIn("recalcular", fuente)
        self.assertNotIn("actualizacion_estados_servicios", fuente)
        arbol = ast.parse(Path(servicio_mod.__file__).read_text(encoding="utf-8"))
        metodo = next(n for n in ast.walk(arbol) if isinstance(n, ast.FunctionDef)
                      and n.name == "listar_para_renovacion")
        fuente_metodo = ast.get_source_segment(Path(servicio_mod.__file__).read_text(encoding="utf-8"), metodo)
        for prohibido in ("actualizar_estados_periodo", "recalcular_estados", "UPDATE", "INSERT", "DELETE",
                          "commit"):
            self.assertNotIn(prohibido, fuente_metodo)


class EquivalenciaRenovacionesTest(Base):
    def test_equivalente_al_comportamiento_anterior_con_recalculo_en_todas_las_referencias(self):
        manual = self._manual()
        for ref in REFERENCIAS:
            recalculada = self._recalculada(ref)  # comportamiento anterior: recalcular y luego consultar
            esperado = _resultado(lambda: self._renovaciones(recalculada, ref))
            for nombre, ruta in (("desactualizada", self.ruta), ("manual", manual), ("vigente", recalculada)):
                with self.subTest(ref=ref, base=nombre):
                    self.assertEqual(_resultado(lambda: self._renovaciones(ruta, ref)), esperado)

    def test_fechas_vacias_o_invalidas_conservan_el_comportamiento_anterior(self):
        for valor in ("", "x", None):
            with self.subTest(valor=valor):
                cruda = self._copia(f"cruda_{valor!r}".replace("'", "").replace("None", "nulo"))
                con = sqlite3.connect(cruda)
                con.execute("UPDATE servicios SET fecha_fin=? WHERE id=7", (valor,))
                con.commit()
                con.close()
                recalculada = self._recalculada(D2)
                con = sqlite3.connect(recalculada)
                con.execute("UPDATE servicios SET fecha_fin=? WHERE id=7", (valor,))
                con.commit()
                con.close()
                esperado = _resultado(lambda: self._renovaciones(recalculada, D2))
                self.assertEqual(_resultado(lambda: self._renovaciones(cruda, D2)), esperado)

    def test_estructura_columnas_tipos_y_orden(self):
        for ref in (D1, D2, date(2025, 3, 31)):
            filas = self._renovaciones(self.ruta, ref)
            self.assertTrue(filas)
            for fila in filas:
                self.assertEqual(tuple(fila), COLUMNAS_RENOVACION)
                self.assertIsInstance(fila["importe"], float)
                self.assertIsInstance(fila["descuento"], float)
            claves = [(f["fecha_fin"], f["cliente"], f["concepto"]) for f in filas]
            self.assertEqual(claves, sorted(claves))

    def test_estados_derivados_de_fechas_y_reglas_de_renovacion(self):
        por_id = {f["id"]: f["estado"] for f in self._renovaciones(self.ruta, D1)}
        self.assertEqual(por_id[1], "Renovado")  # renovado el propio dia
        self.assertEqual(por_id[2], "Vencido")
        self.assertEqual(por_id[21], "Vence hoy")
        self.assertEqual(por_id[30], "Proximo")
        self.assertEqual(por_id[31], "Este mes")
        self.assertEqual(por_id[20], "Vencido")
        for excluido, motivo in ((3, "no renovable"), (22, "no renovable"),
                                 (25, "inactivo"), (27, "inactivo")):
            self.assertNotIn(excluido, por_id, motivo)
        self.assertEqual(self._renovaciones(self.ruta, D1)[0]["fecha_fin"] <= D1.isoformat(), True)

    def test_cambio_de_dia_mes_anio_y_retroceso_sin_recalculo(self):
        recalcular = Mock()
        with patch.object(ServicioService, "actualizar_estados_periodo", recalcular), \
                patch.object(ServicioService, "recalcular_estados", recalcular):
            vistos = [{f["id"]: f["estado"] for f in self._renovaciones(self.ruta, ref)}
                      for ref in (D1, D1 + timedelta(days=1), date(2025, 3, 31), date(2025, 4, 1),
                                  date(2025, 12, 31), date(2026, 1, 1), D1)]
        recalcular.assert_not_called()
        self.assertEqual(vistos[0], vistos[-1])  # el retroceso reproduce el resultado exacto
        self.assertNotEqual(vistos[0], vistos[1])


class EquivalenciaDashboardTest(Base):
    def test_equivalente_al_comportamiento_anterior_con_recalculo(self):
        manual = self._manual()
        for ref in (D1, D2, date(2025, 3, 14), date(2025, 3, 16), date(2024, 2, 29), date(2026, 1, 1)):
            recalculada = self._recalculada(ref)
            esperado = _resultado(lambda: self._dashboard(recalculada, ref))
            self.assertEqual(esperado[0], "ok")
            for nombre, ruta in (("desactualizada", self.ruta), ("manual", manual)):
                with self.subTest(ref=ref, base=nombre):
                    copia = self._copia(f"dash_{nombre}_{ref.isoformat()}")
                    shutil.copy(ruta, copia)
                    self.assertEqual(_resultado(lambda: self._dashboard(copia, ref)), esperado)

    def test_los_indicadores_de_servicios_salen_de_fechas(self):
        datos = self._dashboard(self.ruta, D1)
        con = sqlite3.connect(self.ruta)
        esperado = {
            "servicios_vencen_hoy": con.execute(
                "SELECT COUNT(*) FROM servicios WHERE activo=1 AND fecha_fin=?", (D1.isoformat(),)).fetchone()[0],
            "servicios_vencidos": con.execute(
                "SELECT COUNT(*) FROM servicios WHERE activo=1 AND fecha_fin<?", (D1.isoformat(),)).fetchone()[0],
            "renovaciones_vencidas": con.execute(
                "SELECT COUNT(*) FROM servicios WHERE activo=1 AND renovable=1 AND fecha_fin<?",
                (D1.isoformat(),)).fetchone()[0],
        }
        con.close()
        for clave, valor in esperado.items():
            self.assertEqual(datos[clave], valor, clave)
        self.assertGreater(datos["servicios_vencidos"], 0)

    def test_dashboard_no_modifica_servicios_ni_datos_comerciales(self):
        antes = diag._snapshot(self.ruta)
        contexto = diag._contexto(self.ruta)
        recalcular = Mock()
        with patch.object(ServicioService, "actualizar_estados_periodo", recalcular), \
                patch.object(ServicioService, "recalcular_estados", recalcular):
            self._dashboard(self.ruta, D2)
        recalcular.assert_not_called()
        self.assertEqual(diag._snapshot(self.ruta), antes)
        despues = diag._contexto(self.ruta)
        # el Dashboard completo puede escribir por otros caminos (no se afirma lo contrario);
        # los servicios, secuencias y la huella estructural permanecen intactos
        self.assertEqual(despues["secuencias"], contexto["secuencias"])
        self.assertEqual(despues["huella"], diag.HUELLA_ACTUAL)
        self.assertEqual((despues["integridad"], despues["fk"]), ([("ok",)], []))
        self.assertEqual(despues["tablas"]["servicios"], contexto["tablas"]["servicios"])
        self.assertEqual(despues["tablas"]["servicio_renovaciones"], contexto["tablas"]["servicio_renovaciones"])


class SeguridadSqliteTest(Base):
    def _todo_renovaciones(self, estricto, ref=D2):
        with patch.object(servicio_mod, "conectar", estricto):
            for r in (ref, D1):
                ServicioService.listar_para_renovacion(r)
            ServicioService.listar_para_renovacion()

    def test_renovaciones_solo_lecturas_sin_commits_y_conexiones_cerradas(self):
        estricto = Estricto(self.ruta)
        self._todo_renovaciones(estricto)
        self.assertEqual(len(estricto.conexiones), 3)
        self.assertTrue(set(estricto.acciones) <= PERMITIDAS, set(estricto.acciones) - PERMITIDAS)
        self.assertEqual(estricto.commits, 0)
        self.assertTrue(all(inf.SeguridadSqliteTest._cerrada(c) for c in estricto.conexiones))

    def test_control_negativo_del_autorizador(self):
        con = Estricto(self.ruta)()
        with self.assertRaises(sqlite3.DatabaseError):
            con.execute("UPDATE servicios SET estado_periodo='X'")
        con.close()
        self.assertNotIn("X", set(diag._estados(self.ruta).values()))

    def test_instrumento_de_escrituras_vacio_en_renovaciones(self):
        instrumento = diag.Instrumento(self.ruta)
        self._todo_renovaciones(instrumento)
        self.assertEqual(instrumento.escrituras, set())
        self.assertEqual(instrumento.commits, [])

    def test_dashboard_sin_escrituras_sobre_servicios(self):
        instrumento = diag.Instrumento(self.ruta)
        b1, b2 = self._backups()
        with hoy_en(D2), b1, b2:
            for modulo in MODULOS_DASHBOARD:
                patcher = patch.object(modulo, "conectar", instrumento)
                patcher.start()
                self.addCleanup(patcher.stop)
            DashboardService.obtener_indicadores()
        self.assertTrue(instrumento.conexiones)
        self.assertNotIn(("UPDATE", "servicios", "estado_periodo"), instrumento.escrituras)
        self.assertFalse([e for e in instrumento.escrituras if e[1] == "servicios"])

    def test_dashboard_con_autorizador_estricto_y_cierre_de_conexiones(self):
        estricto = Estricto(self.ruta)
        b1, b2 = self._backups()
        with hoy_en(D2), b1, b2:
            for modulo in MODULOS_DASHBOARD:
                patcher = patch.object(modulo, "conectar", estricto)
                patcher.start()
                self.addCleanup(patcher.stop)
            DashboardService.obtener_indicadores()
        self.assertTrue(estricto.conexiones)
        self.assertEqual(estricto.commits, 0)
        self.assertTrue(set(estricto.acciones) <= PERMITIDAS, set(estricto.acciones) - PERMITIDAS)
        self.assertTrue(all(inf.SeguridadSqliteTest._cerrada(c) for c in estricto.conexiones))

    def test_renovaciones_conserva_archivo_datos_secuencias_relaciones_y_huella(self):
        antes_hash, antes = _hash(self.ruta), diag._snapshot(self.ruta)
        contexto = diag._contexto(self.ruta)
        self._todo_renovaciones(Estricto(self.ruta, "ro"))
        self.assertEqual(_hash(self.ruta), antes_hash)
        self.assertEqual(diag._snapshot(self.ruta), antes)
        self.assertEqual(diag._contexto(self.ruta), contexto)
        self.assertEqual(contexto["huella"], diag.HUELLA_ACTUAL)
        self.assertEqual(contexto["secuencias"]["servicios"], 99)

    def test_dashboard_funciona_con_mode_ro_en_todas_sus_consultas(self):
        antes = _hash(self.ruta)
        estricto = Estricto(self.ruta, "ro")
        b1, b2 = self._backups()
        with hoy_en(D2), b1, b2:
            for modulo in MODULOS_DASHBOARD:
                patcher = patch.object(modulo, "conectar", estricto)
                patcher.start()
                self.addCleanup(patcher.stop)
            self.assertIn("servicios_vencidos", DashboardService.obtener_indicadores())
        self.assertEqual(_hash(self.ruta), antes)


class ConcurrenciaTest(Base):
    """Limitacion real: un escritor EXCLUSIVE en modo DELETE bloquea a los lectores."""

    _base = inf.ConcurrenciaTest._base
    _escritor = inf.ConcurrenciaTest._escritor
    _cerrar = staticmethod(inf.ConcurrenciaTest._cerrar)

    def test_renovaciones_y_dashboard_con_begin_immediate_en_delete_y_wal(self):
        for modo in ("DELETE", "WAL"):
            for acceso in ("rw", "ro"):
                with self.subTest(modo=modo, acceso=acceso):
                    ruta = self._base(modo)
                    escritor = self._escritor(ruta)
                    esperado = _resultado(lambda: self._renovaciones(self._recalculada(D2), D2))
                    estricto = Estricto(ruta, acceso)
                    with patch.object(servicio_mod, "conectar", estricto):
                        obtenido = _resultado(lambda: ServicioService.listar_para_renovacion(D2))
                    self.assertEqual(obtenido, esperado)
                    self.assertNotIn("Escritor", str(obtenido))  # sin lectura sucia
                    self.assertEqual(estricto.commits, 0)
                    dash = Estricto(ruta, acceso)
                    b1, b2 = self._backups()
                    with hoy_en(D2), b1, b2:
                        for modulo in MODULOS_DASHBOARD:
                            patcher = patch.object(modulo, "conectar", dash)
                            patcher.start()
                            self.addCleanup(patcher.stop)
                        datos = DashboardService.obtener_indicadores()
                    self.assertEqual(dash.commits, 0)
                    self.assertTrue(escritor.in_transaction)
                    con = sqlite3.connect(self.ruta)
                    esperado_vencidos = con.execute(
                        "SELECT COUNT(*) FROM servicios WHERE activo=1 AND fecha_fin<?",
                        (D2.isoformat(),)).fetchone()[0]
                    con.close()
                    self.assertEqual(datos["servicios_vencidos"], esperado_vencidos)  # sin lectura sucia
                    escritor.execute("ROLLBACK")
                    escritor.close()

    def test_limitacion_documentada_delete_exclusivo_bloquea_y_wal_no(self):
        ruta = self._base("DELETE")
        self._escritor(ruta, "BEGIN EXCLUSIVE")
        with patch.object(servicio_mod, "conectar", Estricto(ruta, timeout=0.2)):
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                ServicioService.listar_para_renovacion(D1)
        ruta = self._base("WAL")
        self._escritor(ruta, "BEGIN EXCLUSIVE")
        with patch.object(servicio_mod, "conectar", Estricto(ruta, timeout=0.2)):
            self.assertTrue(ServicioService.listar_para_renovacion(D1))

    def test_no_retiene_bloqueos(self):
        for modo in ("DELETE", "WAL"):
            ruta = self._base(modo)
            with patch.object(servicio_mod, "conectar", Estricto(ruta)):
                ServicioService.listar_para_renovacion(D1)
            con = sqlite3.connect(ruta, isolation_level=None, timeout=0.2)
            con.execute("BEGIN IMMEDIATE")
            con.execute("COMMIT")
            con.close()


class CompatibilidadEntreModulosTest(Base):
    def _informe_vencido(self, ruta, ref):
        o, _ = self._generar(ruta, "Servicios activos", ref, "2000-01-01", "2100-01-01", estado="Vencido")
        p, _ = self._generar(ruta, "Servicios próximos a vencer", ref, "2000-01-01", "2100-01-01",
                             estado="Vencido")
        return _tipos(o["filas"]), _tipos(p["filas"])

    def test_dashboard_y_renovaciones_seguidos_de_informes(self):
        referencia = self._informe_vencido(self._recalculada(D2), D2)
        self.assertTrue(referencia[0])
        antes = diag._snapshot(self.ruta)
        recalcular = Mock()
        with patch.object(ServicioService, "actualizar_estados_periodo", recalcular), \
                patch.object(ServicioService, "recalcular_estados", recalcular):
            self._dashboard(self.ruta, D2)
            self.assertEqual(self._informe_vencido(self.ruta, D2), referencia)
            self._renovaciones(self.ruta, D2)
            self.assertEqual(self._informe_vencido(self.ruta, D2), referencia)
        recalcular.assert_not_called()
        self.assertEqual(diag._snapshot(self.ruta), antes)  # el estado persistido sigue desactualizado

    def test_cambio_de_dia_sin_ningun_recalculo(self):
        antes = diag._snapshot(self.ruta)
        dias = (D1, D1 + timedelta(days=1), date(2025, 3, 17), D2)
        recalculadas = {ref: self._recalculada(ref) for ref in dias}  # fuera del bloque sin recalculo
        recalcular = Mock()
        with patch.object(ServicioService, "actualizar_estados_periodo", recalcular), \
                patch.object(ServicioService, "recalcular_estados", recalcular):
            for ref in dias:
                self._renovaciones(self.ruta, ref)
                self.assertEqual(self._informe_vencido(self.ruta, ref),
                                 self._informe_vencido(recalculadas[ref], ref))
        recalcular.assert_not_called()
        self.assertEqual(diag._snapshot(self.ruta), antes)

    def test_listar_y_obtener_legacy_conservan_su_comportamiento(self):
        recalculada = self._recalculada(D2)
        with patch.object(servicio_mod, "conectar", diag.Instrumento(recalculada)), \
                diag.fecha_del_sistema(D2, servicio_mod):
            esperado = (ServicioService.listar(1), ServicioService.obtener(1), ServicioService.obtener(3))
        instrumento = diag.Instrumento(self.ruta)
        with patch.object(servicio_mod, "conectar", instrumento), diag.fecha_del_sistema(D2, servicio_mod):
            obtenido = (ServicioService.listar(1), ServicioService.obtener(1), ServicioService.obtener(3))
        self.assertEqual(_tipos_ext(obtenido), _tipos_ext(esperado))
        self.assertIn(("UPDATE", "servicios", "estado_periodo"), instrumento.escrituras)
        self.assertEqual(diag._estados(self.ruta)[1], "Vencido")  # siguen persistiendo el recalculo

    def test_prioridades_conserva_su_comportamiento(self):
        recalculada = self._recalculada(D2)

        def legacy_sobre_recalculada(cliente_id, _referencia):
            # Referencia independiente: consulta legacy sobre la base ya recalculada.
            with patch.object(servicio_mod, "conectar", diag.Instrumento(recalculada)), \
                    diag.fecha_del_sistema(D2, servicio_mod):
                return ServicioService.listar(cliente_id)

        # servicio_mod valida la referencia con su propio date: no se le sustituye el reloj.
        # D2 se fija en date y en datetime.now() de todos los modulos que capturan el reloj.
        relojes = (database_real,) + MODULOS_CON_DATETIME
        resultados = []
        for ruta, nuevo in ((recalculada, False), (self.ruta, True)):
            b1, b2 = self._backups()
            with patch.object(database_real, "DB_NAME", ruta), instante_del_sistema(D2, *relojes), b1, b2:
                if nuevo:
                    resultados.append(_resultado(PrioridadService.obtener_recomendacion))
                else:
                    with patch.object(ServicioService, "listar_solo_lectura", legacy_sobre_recalculada):
                        resultados.append(_resultado(PrioridadService.obtener_recomendacion))
        self.assertEqual(resultados[0], resultados[1])
        self.assertEqual(resultados[0][0], "ok")


class CoordinadorIndependienteTest(Base):
    @staticmethod
    def _estado(a):
        return (a.ultima_fecha_confirmada, a.fecha_vigente, a.incertidumbre, a.bloqueo_recursos,
                a.ultimo_resultado)

    def _correr(self):
        self._dashboard(self.ruta, D2)
        self._renovaciones(self.ruta, D2)

    def test_coordinador_deshabilitado(self):
        recalcular = Mock()
        a = ActualizadorEstadosServicios("temporal", proveedor_fecha=lambda: D2, recalcular=recalcular)
        self._correr()
        self.assertEqual(self._estado(a), (None, None, None, None, None))
        recalcular.assert_not_called()

    def test_conserva_incertidumbre_y_bloqueo_de_recursos(self):
        for registrar, indice in (("_registrar_incertidumbre", 2), ("_registrar_bloqueo_recursos", 3)):
            with self.subTest(registrar):
                recalcular = Mock()
                a = ActualizadorEstadosServicios("temporal", proveedor_fecha=lambda: D2, recalcular=recalcular)
                getattr(a, registrar)(D1, RuntimeError("x"))
                antes = self._estado(a)
                self._correr()
                self.assertEqual(self._estado(a), antes)
                self.assertIs(self._estado(a)[indice], antes[indice])
                recalcular.assert_not_called()
                self.assertIsNone(a.fecha_vigente)

    def test_los_servicios_intervenidos_no_importan_al_coordinador(self):
        self.assertNotIn("actualizacion_estados_servicios", Path(dashboard_mod.__file__).read_text(encoding="utf-8"))
        self.assertNotIn("ActualizadorEstadosServicios", Path(servicio_mod.__file__).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
