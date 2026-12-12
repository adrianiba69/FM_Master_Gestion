"""Etapa 3D.4C.5D.7B.3C.1C.1: la ficha del cliente consulta servicios sin recalculos implicitos.

Solo bases ficticias en archivos temporales. Pruebas de LOGICA: la ficha se ejercita con un doble
de interfaz (MagicMock y una tabla falsa que usan el codigo real de _normalizar_cliente_data,
cargar_cliente, _cargar_tabla y _evaluar_estado_cliente). No se crea ninguna ventana real ni se
inicia la aplicacion; no hay pruebas de interfaz grafica real en este modulo.
"""

import ast
import hashlib
import re
import shutil
import sqlite3
import unittest
from contextlib import ExitStack, contextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import services.cliente_service as cliente_mod
import services.cobro_service as cobro_mod
import services.contacto_service as contacto_mod
import services.emisor_fiscal_service as emisor_mod
import services.resumen_service as resumen_mod
import services.servicio_service as servicio_mod
import services.tarea_service as tarea_mod
import tests.test_consultas_servicios_solo_lectura_3d4c5d7b3c1a as base
import tests.test_diagnostico_recalculo_servicios_3d4c5d7a as diag
import views.cliente_ficha as ficha_mod
from models.servicio import Servicio
from services.actualizacion_estados_servicios import ActualizadorEstadosServicios
from services.servicio_service import ServicioService

RAIZ = Path(__file__).resolve().parents[1]
D1, D2 = diag.D1, diag.D2
REFERENCIAS = base.REFERENCIAS
MODULOS_LECTURA = (cliente_mod, cobro_mod, contacto_mod, emisor_mod, resumen_mod, tarea_mod)
FICHA = ficha_mod.FichaClienteFrame
HASH_FLUJOS_FISCALES = "22e3647877e9e4bd1bb2ef4d797267a745ee31fb1bf582e11caec3040e6470fa"


class TablaFalsa:
    def __init__(self):
        self.filas = []

    def get_children(self):
        return list(range(len(self.filas)))

    def delete(self, _item):
        self.filas = []

    def insert(self, _padre, _indice, values=()):
        self.filas.append(tuple(values))


def crear_doble():
    """Doble de interfaz: metodos reales de la ficha sobre widgets simulados."""
    d = MagicMock()
    d.MOCK_DATA = FICHA.MOCK_DATA
    d.labels_datos = {}
    d._resumen_labels = {k: MagicMock() for k in ("nombre", "estado", "servicios", "saldo", "cobrado", "ultimo")}
    for tabla in ("tabla_servicios", "tabla_resumenes", "tabla_cobros", "tabla_crm", "tabla_tareas"):
        setattr(d, tabla, TablaFalsa())
    d._formatear_moneda = lambda v: FICHA._formatear_moneda(d, v)
    d._evaluar_estado_cliente = lambda *a: FICHA._evaluar_estado_cliente(d, *a)
    d._cargar_tabla = lambda *a, **k: FICHA._cargar_tabla(d, *a, **k)
    d._normalizar_cliente_data = lambda c: FICHA._normalizar_cliente_data(d, c)
    d.cargar_cliente = lambda c: FICHA.cargar_cliente(d, c)
    return d


def _textos(widget):
    return [c.kwargs.get("text") for c in widget.configure.call_args_list]


def _ui(d):
    return {
        "datos": d.cliente_data,
        "tabla_servicios": d.tabla_servicios.filas,
        "tabla_resumenes": d.tabla_resumenes.filas,
        "tabla_cobros": d.tabla_cobros.filas,
        "tabla_crm": d.tabla_crm.filas,
        "tabla_tareas": d.tabla_tareas.filas,
        "cantidad": _textos(d._resumen_labels["servicios"]),
        "servicio_activo": _textos(d.label_servicio_activo),
        "importe": _textos(d.label_importe_servicio),
        "estado_cliente": [c.kwargs for c in d.label_estado_cliente.configure.call_args_list],
        "faltantes": _textos(d.label_faltantes_estado),
    }


def _firma(valor):
    if isinstance(valor, dict):
        return ("dict", tuple((k, _firma(v)) for k, v in valor.items()))
    if isinstance(valor, (list, tuple)):
        return (type(valor).__name__, tuple(_firma(v) for v in valor))
    return (type(valor).__name__, valor)


def _reloj(*fechas):
    """Clase date cuyo today() entrega fechas sucesivas y cuenta las llamadas."""
    iterador = iter(fechas)
    llamadas = []

    class Reloj(date):
        @classmethod
        def today(cls):
            llamadas.append(1)
            return next(iterador)

    return Reloj, llamadas


class FichaBase(base.SoloLecturaBase):
    def setUp(self):
        super().setUp()
        con = sqlite3.connect(self.ruta)
        con.execute("INSERT INTO clientes(id, codigo, razon_social) VALUES (3, 'C3', 'Sin servicios')")
        con.commit()
        con.close()

    @contextmanager
    def _entorno(self, ruta, fecha, modo="rw"):
        otros, propio = base.Estricto(ruta, modo), base.Estricto(ruta, modo)
        self.otros, self.propio = otros, propio
        with ExitStack() as pila:
            for modulo in MODULOS_LECTURA:
                pila.enter_context(patch.object(modulo, "conectar", otros))
            pila.enter_context(patch.object(servicio_mod, "conectar", propio))
            if isinstance(fecha, type):
                pila.enter_context(patch.object(ficha_mod, "date", fecha))
            else:
                pila.enter_context(diag.fecha_del_sistema(fecha, ficha_mod))
            yield

    def _nueva(self, ruta, fecha, cliente, modo="rw", doble=None):
        doble = doble or crear_doble()
        with self._entorno(ruta, fecha, modo):
            doble.cargar_cliente(cliente)
        return doble

    def _legacy(self, hoy, cliente):
        """Comportamiento anterior: listar() legacy (recalcula) sobre una copia de la base."""
        copia = self._copia("legacy")
        doble = crear_doble()

        def listar_legacy(cliente_id, _referencia):
            with patch.object(servicio_mod, "conectar", diag.Instrumento(copia)), \
                    diag.fecha_del_sistema(hoy, servicio_mod):
                return ServicioService.listar(cliente_id)

        with self._entorno(self.ruta, hoy), patch.object(
                ficha_mod, "ServicioService", SimpleNamespace(listar_solo_lectura=listar_legacy)):
            doble.cargar_cliente(cliente)
        return doble

    def _variante(self, nombre):
        con = sqlite3.connect(self.ruta)
        if nombre == "manual":
            con.execute("UPDATE servicios SET estado_periodo='Basura'")
        elif nombre == "nulo":
            con.execute("UPDATE servicios SET estado_periodo=NULL")
        con.commit()
        con.close()
        if nombre == "vigente":
            with patch.object(servicio_mod, "conectar", diag.Instrumento(self.ruta)):
                ServicioService.actualizar_estados_periodo(D2)

    def _estados(self, ruta=None):
        return diag._estados(ruta or self.ruta)


class EquivalenciaFuncionalTest(FichaBase):
    def test_equivalencia_completa_por_cliente_y_fecha(self):
        for cliente in (1, 2, 3, 999, (1,)):
            for hoy in REFERENCIAS:
                with self.subTest(cliente=cliente, hoy=hoy):
                    nueva = _ui(self._nueva(self.ruta, hoy, cliente))
                    anterior = _ui(self._legacy(hoy, cliente))
                    self.assertEqual(_firma(nueva), _firma(anterior))

    def test_la_comparacion_no_es_trivial(self):
        c1_d1 = _ui(self._nueva(self.ruta, D1, 1))
        c1_d2 = _ui(self._nueva(self.ruta, D2, 1))
        self.assertEqual(len(c1_d1["datos"]["servicios_activos"]), 5)
        self.assertNotEqual(c1_d1["tabla_servicios"], c1_d2["tabla_servicios"])
        self.assertEqual({s["estado"] for s in c1_d1["datos"]["servicios_activos"]}, {"Activo", "Vencido", "Finalizado"})
        c2 = _ui(self._nueva(self.ruta, D1, 2))
        self.assertIn("Servicio 4", {s["servicio"] for s in c2["datos"]["servicios_activos"]})  # inactivo incluido
        c3 = _ui(self._nueva(self.ruta, D1, 3))
        self.assertEqual(c3["datos"]["servicios_activos"], [])
        self.assertEqual(c3["tabla_servicios"], [("Sin registros", "-", "-", "-")])
        self.assertEqual(c3["cantidad"], ["0"])
        self.assertEqual(c3["servicio_activo"], ["Sin servicios activos."])

    def test_tabla_resumen_y_estructura_de_los_servicios(self):
        ui = _ui(self._nueva(self.ruta, D2, 1))
        servicios = ui["datos"]["servicios_activos"]
        self.assertEqual([tuple(s) for s in servicios], [("servicio", "estado", "plan", "vencimiento")] * len(servicios))
        orden = [s["servicio"] for s in servicios]
        self.assertEqual(orden, sorted(orden))  # ORDER BY concepto
        self.assertEqual(ui["cantidad"], [str(len(servicios))])
        self.assertEqual(len(ui["tabla_servicios"]), len(servicios))
        self.assertEqual(ui["servicio_activo"], [servicios[0]["servicio"]])
        self.assertTrue(all(isinstance(v, str) for s in servicios for v in s.values()))

    def test_estados_persistidos_vigentes_desactualizados_manuales_y_nulos(self):
        for variante in ("desactualizado", "vigente", "manual", "nulo"):
            with self.subTest(variante):
                shutil.copy(self.plantilla, self.ruta)
                self.poblar_actual()
                con = sqlite3.connect(self.ruta)
                con.execute("INSERT INTO clientes(id, codigo, razon_social) VALUES (3, 'C3', 'Sin servicios')")
                con.commit()
                con.close()
                self._variante(variante)
                for hoy in (D1, D2, date(2030, 1, 1)):
                    for cliente in (1, 2):
                        self.assertEqual(_firma(_ui(self._nueva(self.ruta, hoy, cliente))),
                                         _firma(_ui(self._legacy(hoy, cliente))), (variante, hoy, cliente))

    def test_evaluar_estado_cliente_depende_de_la_fecha_como_antes(self):
        d1 = _ui(self._nueva(self.ruta, D1, 1))
        futuro = _ui(self._nueva(self.ruta, date(2030, 1, 1), 1))
        self.assertNotEqual(_firma(d1), _firma(futuro))
        self.assertEqual(_firma(futuro), _firma(_ui(self._legacy(date(2030, 1, 1), 1))))


class CoherenciaTemporalTest(FichaBase):
    def test_captura_unica_por_normalizacion_aunque_el_dia_cambie(self):
        reloj, llamadas = _reloj(D1, D2, D2)
        with patch.object(ServicioService, "listar_solo_lectura",
                          wraps=ServicioService.listar_solo_lectura) as consulta:
            doble = self._nueva(self.ruta, reloj, 1)
        self.assertEqual(len(llamadas), 1)
        consulta.assert_called_once_with(1, D1)
        self.assertEqual(_firma(_ui(doble)), _firma(_ui(self._legacy(D1, 1))))

    def test_cada_recarga_toma_una_referencia_nueva_incluido_el_retroceso(self):
        for secuencia in ((D1, D2, D1), (date(2025, 3, 31), date(2025, 4, 1), date(2025, 3, 31)),
                          (date(2024, 12, 31), date(2025, 1, 1), date(2024, 12, 31))):
            with self.subTest(secuencia):
                reloj, llamadas = _reloj(*secuencia)
                doble = crear_doble()
                vistas = []
                for _ in secuencia:
                    self._nueva(self.ruta, reloj, 1, doble=doble)
                    vistas.append(list(doble.tabla_servicios.filas))
                self.assertEqual(len(llamadas), len(secuencia))
                for vista, hoy in zip(vistas, secuencia):
                    self.assertEqual(vista, _ui(self._legacy(hoy, 1))["tabla_servicios"])
                self.assertEqual(vistas[0], vistas[2])

    def test_no_se_conserva_la_referencia_como_atributo_ni_hay_otra_captura(self):
        fuente = (RAIZ / "views" / "cliente_ficha.py").read_text(encoding="utf-8")
        arbol = ast.parse(fuente)
        capturas = [n for n in ast.walk(arbol) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr == "today"]
        self.assertEqual(len(capturas), 1)
        for nodo in ast.walk(arbol):
            if isinstance(nodo, ast.Assign) and any(isinstance(t, ast.Attribute) for t in nodo.targets):
                nombres = {n.id for n in ast.walk(nodo.value) if isinstance(n, ast.Name)}
                self.assertNotIn("date", nombres)
                self.assertNotIn("referencia", nombres)
        doble = crear_doble()
        self._nueva(self.ruta, D1, 1, doble=doble)
        self.assertNotIn("referencia", vars(ficha_mod.FichaClienteFrame))


class SeguridadSqliteTest(FichaBase):
    def test_solo_lecturas_sin_commits_ni_recalculos_y_conexiones_cerradas(self):
        antes_hash, antes = base._hash(self.ruta), diag._snapshot(self.ruta)
        contexto = diag._contexto(self.ruta)
        trampa = AssertionError("ruta legacy invocada")
        with patch.object(ServicioService, "actualizar_estados_periodo", side_effect=trampa), \
                patch.object(ServicioService, "recalcular_estados", side_effect=trampa), \
                patch.object(ServicioService, "listar", side_effect=trampa), \
                patch.object(ServicioService, "obtener", side_effect=trampa):
            for hoy in (D1, D2):
                self._nueva(self.ruta, hoy, 1)
                self.assertTrue(self.propio.acciones)
                self.assertTrue(set(self.propio.acciones + self.otros.acciones) <= base.PERMITIDAS)
                self.assertEqual(self.propio.commits + self.otros.commits, 0)
                for con in self.propio.conexiones + self.otros.conexiones:
                    with self.assertRaises(sqlite3.ProgrammingError):
                        con.execute("SELECT 1")
        self.assertEqual(base._hash(self.ruta), antes_hash)
        self.assertEqual(diag._snapshot(self.ruta), antes)
        self.assertEqual(diag._contexto(self.ruta), contexto)  # datos, secuencias, relaciones y huella
        self.assertEqual(set(self._estados().values()) - {"Cancelado"}, {"Activo"})  # nada persistido

    def test_control_negativo_del_autorizador(self):
        estricto = base.Estricto(self.ruta)
        con = estricto()
        with self.assertRaisesRegex(sqlite3.DatabaseError, "not authorized"):
            con.execute("UPDATE servicios SET estado_periodo='X'")
        con.close()

    def test_funciona_con_base_en_modo_ro(self):
        ro = _ui(self._nueva(self.ruta, D2, 1, modo="ro"))
        self.assertEqual(_firma(ro), _firma(_ui(self._nueva(self.ruta, D2, 1))))


class ConcurrenciaTest(FichaBase):
    def _base(self, modo):
        ruta = str(self.raiz / f"fc_{modo}_{self.id().split('.')[-1]}.db")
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
        self.addCleanup(self._cerrar, con)
        return con

    @staticmethod
    def _cerrar(con):
        try:
            if con.in_transaction:
                con.execute("ROLLBACK")
            con.close()
        except sqlite3.ProgrammingError:
            pass

    def test_begin_immediate_en_delete_y_wal_sin_lecturas_sucias(self):
        for modo in ("DELETE", "WAL"):
            with self.subTest(modo):
                ruta = self._base(modo)
                esperado = _firma(_ui(self._nueva(ruta, D1, 1)))
                escritor = self._escritor(ruta)
                ui = _ui(self._nueva(ruta, D1, 1))
                self.assertEqual(_firma(ui), esperado)
                self.assertNotIn("Escritor", {s["servicio"] for s in ui["datos"]["servicios_activos"]})
                self.assertTrue(escritor.in_transaction)
                self.assertEqual(self.propio.commits + self.otros.commits, 0)
                escritor.execute("ROLLBACK")

    def test_no_retiene_bloqueos_y_otro_escritor_puede_escribir_despues(self):
        for modo in ("DELETE", "WAL"):
            with self.subTest(modo):
                ruta = self._base(modo)
                self._nueva(ruta, D1, 1)
                con = sqlite3.connect(ruta, isolation_level=None, timeout=0.2)
                con.execute("BEGIN IMMEDIATE")
                con.execute("UPDATE servicios SET descripcion='ok' WHERE id=1")
                con.execute("COMMIT")
                con.close()

    def test_limitacion_documentada_exclusivo_en_delete_bloquea_lectores(self):
        ruta = self._base("DELETE")
        self._escritor(ruta, "BEGIN EXCLUSIVE")
        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
            self._nueva(ruta, D1, 1)


class CoordinadorIndependienteTest(FichaBase):
    def _coordinador(self):
        recalcular = Mock(name="recalcular")
        return ActualizadorEstadosServicios("temporal", proveedor_fecha=lambda: D1, recalcular=recalcular), recalcular

    @staticmethod
    def _estado(a):
        return (a.ultima_fecha_confirmada, a.fecha_vigente, a.incertidumbre, a.bloqueo_recursos, a.ultimo_resultado)

    def test_coordinador_deshabilitado_y_sin_vigencia_creada(self):
        a, recalcular = self._coordinador()
        self._nueva(self.ruta, D1, 1)
        self.assertEqual(self._estado(a), (None, None, None, None, None))
        recalcular.assert_not_called()
        fuente = (RAIZ / "main.py").read_text(encoding="utf-8")
        self.assertRegex(fuente, r"(?m)^ACTUALIZACION_ESTADOS_HABILITADA = False")

    def test_conserva_incertidumbre_y_bloqueo_de_recursos(self):
        for registrar, indice in (("_registrar_incertidumbre", 2), ("_registrar_bloqueo_recursos", 3)):
            with self.subTest(registrar):
                a, recalcular = self._coordinador()
                getattr(a, registrar)(D1, RuntimeError("x"))
                antes = self._estado(a)
                self._nueva(self.ruta, D2, 1)
                self.assertEqual(self._estado(a), antes)
                self.assertIs(self._estado(a)[indice], antes[indice])
                recalcular.assert_not_called()

    def test_la_ficha_no_importa_al_coordinador(self):
        fuente = (RAIZ / "views" / "cliente_ficha.py").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"actualizacion_estados_servicios", fuente))


class IntegracionConLaFichaTest(FichaBase):
    """Logica de la ficha con dobles de interfaz; no se abre ninguna ventana real."""

    def test_la_carga_inicial_invoca_cargar_cliente(self):
        arbol = ast.parse((RAIZ / "views" / "cliente_ficha.py").read_text(encoding="utf-8"))
        clase = next(n for n in arbol.body if isinstance(n, ast.ClassDef) and n.name == "FichaClienteFrame")
        init = next(n for n in clase.body if isinstance(n, ast.FunctionDef) and n.name == "__init__")
        llamadas = {n.func.attr for n in ast.walk(init) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        self.assertIn("cargar_cliente", llamadas)

    def test_estados_visibles_cambian_con_el_dia_sin_tocar_los_persistidos(self):
        antes = diag._snapshot(self.ruta)
        reloj, _ = _reloj(D1, D2)
        doble = crear_doble()
        self._nueva(self.ruta, reloj, 1, doble=doble)
        d1 = [s["estado"] for s in doble.cliente_data["servicios_activos"]]
        self._nueva(self.ruta, reloj, 1, doble=doble)
        d2 = [s["estado"] for s in doble.cliente_data["servicios_activos"]]
        self.assertNotEqual(d1, d2)
        self.assertEqual(diag._snapshot(self.ruta), antes)

    def test_recarga_tras_operaciones_comerciales_simuladas_equivale_al_comportamiento_anterior(self):
        def operar(accion):
            with patch.object(servicio_mod, "conectar", diag.Instrumento(self.ruta)), \
                    diag.fecha_del_sistema(D2, servicio_mod):
                return accion()

        nuevo = Servicio(cliente_id=1, concepto="Alta vencida", descripcion="", cantidad=1, importe=10.0,
                         descuento=0.0, activo=1, fecha_inicio="2025-01-01", fecha_fin="2025-02-01", renovable=1)
        id_nuevo = operar(lambda: ServicioService.guardar(nuevo))
        self.assertEqual(self._estados()[id_nuevo], "Activo")  # persistido sin evaluar
        pasos = (
            lambda: None,
            lambda: ServicioService.renovar_periodos([2]),
            lambda: ServicioService.eliminar(3),
        )
        for paso in pasos:
            operar(paso)
            nueva = _ui(self._nueva(self.ruta, D2, 1))
            self.assertEqual(_firma(nueva), _firma(_ui(self._legacy(D2, 1))))
        estados = {s["servicio"]: s["estado"] for s in nueva["datos"]["servicios_activos"]}
        self.assertEqual(estados["Alta vencida"], "Vencido")  # proyectado aunque lo persistido diga Activo
        self.assertEqual(self._estados()[id_nuevo], "Activo")


class ControlEstaticoTest(unittest.TestCase):
    @staticmethod
    def _arbol(ruta):
        return ast.parse((RAIZ / ruta).read_text(encoding="utf-8"))

    @staticmethod
    def _llamadas_a_servicio(arbol):
        return {n.func.attr: n for n in ast.walk(arbol) if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name)
                and n.func.value.id == "ServicioService"}

    def test_normalizar_usa_listar_solo_lectura_con_fecha_explicita(self):
        arbol = self._arbol("views/cliente_ficha.py")
        metodo = next(n for n in ast.walk(arbol) if isinstance(n, ast.FunctionDef)
                      and n.name == "_normalizar_cliente_data")
        llamada = self._llamadas_a_servicio(metodo)["listar_solo_lectura"]
        self.assertEqual(len(llamada.args), 2)
        self.assertEqual(llamada.args[1].id, "referencia")
        asignacion = next(n for n in ast.walk(metodo) if isinstance(n, ast.Assign)
                          and getattr(n.targets[0], "id", None) == "referencia")
        self.assertEqual(ast.unparse(asignacion.value), "date.today()")

    def test_no_quedan_consultas_legacy_de_servicios_en_la_ficha(self):
        usadas = self._llamadas_a_servicio(self._arbol("views/cliente_ficha.py"))
        self.assertEqual(set(usadas), {"listar_solo_lectura"})

    def test_los_flujos_fiscales_de_la_ficha_no_cambiaron(self):
        fuente = (RAIZ / "views" / "cliente_ficha.py").read_text(encoding="utf-8")
        trozos = [ast.get_source_segment(fuente, n) for n in ast.walk(ast.parse(fuente))
                  if isinstance(n, ast.FunctionDef) and re.search(r"factura|emitir|arca|fiscal", n.name, re.I)]
        self.assertTrue(trozos)
        huella = hashlib.sha256("\n".join(trozos).encode("utf-8")).hexdigest()
        self.assertEqual(huella, HASH_FLUJOS_FISCALES)
        self.assertIn("self.cargar_cliente(self.obtener_datos_cliente(resumen.cliente_id))", fuente)  # pendiente

    def test_prioridades_y_servicios_usan_consultas_solo_lectura(self):
        prioridad = self._llamadas_a_servicio(self._arbol("services/prioridad_service.py"))
        self.assertEqual(set(prioridad), {"listar_solo_lectura"})
        arbol = self._arbol("views/servicios.py")
        clase = next(n for n in arbol.body if isinstance(n, ast.ClassDef)
                     and n.name == "ServiciosWindow")
        metodos = [
            n for n in clase.body if isinstance(n, ast.FunctionDef)
            and n.name in {"cargar_servicios", "cargar_seleccion_en_formulario"}
        ]
        servicios = {
            n.func.attr: n for metodo in metodos for n in ast.walk(metodo)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and isinstance(n.func.value, ast.Name) and n.func.value.id == "ServicioService"
        }
        self.assertEqual(
            set(servicios),
            {"listar_solo_lectura", "total_cliente", "obtener_solo_lectura"},
        )
        self.assertEqual(
            [ast.unparse(argumento) for argumento in servicios["listar_solo_lectura"].args],
            ["self.cliente_id", "ahora"],
        )
        self.assertEqual(
            [ast.unparse(argumento) for argumento in servicios["total_cliente"].args],
            ["self.cliente_id", "ahora"],
        )
        self.assertEqual(
            [ast.unparse(argumento) for argumento in servicios["obtener_solo_lectura"].args],
            ["id_servicio", "ahora"],
        )


if __name__ == "__main__":
    unittest.main()
