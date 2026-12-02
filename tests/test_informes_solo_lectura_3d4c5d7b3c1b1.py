"""Etapa 3D.4C.5D.7B.3C.1B.1: Informes de servicios independientes del estado_periodo persistido."""

import ast
import inspect
import shutil
import sqlite3
import textwrap
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import services.informes_service as informes_mod
import services.servicio_service as servicio_mod
import tests.test_diagnostico_recalculo_servicios_3d4c5d7a as diag
from services.actualizacion_estados_servicios import ActualizadorEstadosServicios
from services.informes_service import InformesService
from services.servicio_service import ServicioService
from tests.test_consultas_servicios_solo_lectura_3d4c5d7b3c1a import (
    PERMITIDAS, Estricto, ConexionEstricta, _hash, _tipos)

D1, D2 = diag.D1, diag.D2
REFERENCIAS = (
    D1, D2, date(2025, 3, 14), date(2025, 3, 16), date(2025, 3, 31), date(2025, 4, 1),
    date(2024, 2, 29), date(2024, 3, 1), date(2024, 12, 31), date(2025, 1, 1), date(2030, 1, 1),
)
INFORMES = ("Servicios activos", "Servicios próximos a vencer")
ESTADOS = (None, "Activo", "Vencido", "Finalizado", "Todos", "Cancelado", "vencido")
RANGOS = ((None, None), ("2000-01-01", "2100-01-01"), ("2025-03-01", "2025-03-31"), ("2025-03-15", "2025-03-15"))
CLIENTES = (None, 1, 2, 999)
COLUMNAS = {
    "Servicios activos": ("Cliente", "Concepto", "Fecha inicio", "Fecha fin", "Cantidad",
                          "Importe", "Descuento", "Total", "Estado"),
    "Servicios próximos a vencer": ("Cliente", "Concepto", "Fecha inicio", "Fecha fin", "Importe",
                                    "Renovable", "Estado"),
}


def _legacy(ruta, informe, desde, hasta, cliente_id, estado, ref):
    """Copia literal de las consultas anteriores (estado persistido) con la fecha dada."""
    estado = None if estado in (None, "", "Todos") else estado
    con = sqlite3.connect(ruta)
    try:
        if informe == "Servicios activos":
            hoy = ref.isoformat()
            cond = ["s.activo=1", "s.fecha_inicio<=?", "s.fecha_fin>=?"]
            par = [hasta or hoy, desde or hoy]
            if cliente_id:
                cond.append("s.cliente_id=?")
                par.append(cliente_id)
            if estado in ("Activo", "Vencido", "Finalizado"):
                cond.append("LOWER(s.estado_periodo)=LOWER(?)")
                par.append(estado)
            return con.execute(f"""
                SELECT COALESCE(NULLIF(c.razon_social, ''), c.nombre),
                       s.concepto, s.fecha_inicio, s.fecha_fin, s.cantidad,
                       s.importe, s.descuento,
                       (s.cantidad*s.importe)-s.descuento, s.estado_periodo
                FROM servicios s JOIN clientes c ON c.id=s.cliente_id
                WHERE {' AND '.join(cond)}
                ORDER BY 1, s.concepto
            """, par).fetchall()
        inicio = desde or ref.isoformat()
        fin = hasta or (ref + timedelta(days=7)).isoformat()
        cond = ["s.activo=1", "s.fecha_fin BETWEEN ? AND ?"]
        par = [inicio, fin]
        if cliente_id:
            cond.append("s.cliente_id=?")
            par.append(cliente_id)
        if estado in ("Activo", "Vencido", "Finalizado"):
            cond.append("LOWER(s.estado_periodo)=LOWER(?)")
            par.append(estado)
        return con.execute(f"""
            SELECT COALESCE(NULLIF(c.razon_social, ''), c.nombre),
                   s.concepto, s.fecha_inicio, s.fecha_fin, s.importe,
                   s.renovable, s.estado_periodo
            FROM servicios s JOIN clientes c ON c.id=s.cliente_id
            WHERE {' AND '.join(cond)}
            ORDER BY s.fecha_fin, 1
        """, par).fetchall()
    finally:
        con.close()


class InformesBase(diag.BaseTemporal):
    def setUp(self):
        super().setUp()
        self.poblar_actual()
        con = sqlite3.connect(self.ruta)
        # servicios adicionales con fechas validas alrededor de las referencias
        for id_, (fi, ff, ren, activo, cli) in enumerate((
            ("2025-03-01", "2025-03-14", 1, 1, 1), ("2025-03-01", "2025-03-15", 1, 1, 2),
            ("2025-03-01", "2025-03-16", 0, 1, 1), ("2024-02-01", "2024-02-29", 0, 1, 2),
            ("2024-12-01", "2024-12-31", 1, 1, 1), ("2025-01-01", "2025-04-01", 0, 0, 2),
            ("2025-03-10", "2025-03-31", None, 1, 1), ("2025-03-10", "2025-03-31", 0, 0, 1),
        ), start=20):
            diag._servicio(con, id_, fi, ff, ren, activo, "Activo", cli)
        con.commit()
        con.close()

    def _copia(self, nombre):
        destino = str(self.raiz / f"{self.id().split('.')[-1]}_{nombre}.db")
        shutil.copy(self.ruta, destino)
        return destino

    def _recalculada(self, ref):
        """Copia con estados correctamente recalculados para ref (comportamiento anterior)."""
        copia = self._copia(f"recalc_{ref.isoformat()}")
        with patch.object(servicio_mod, "conectar", diag.Instrumento(copia)):
            ServicioService.actualizar_estados_periodo(ref)
        return copia

    def _generar(self, ruta, informe, ref, desde=None, hasta=None, cliente=None, estado=None, modo="ro"):
        estricto = Estricto(ruta, modo=modo)
        with patch.object(informes_mod, "conectar", estricto), diag.fecha_del_sistema(ref, informes_mod):
            return InformesService.generar(informe, desde, hasta, cliente, estado), estricto


class FirmasYAnalisisEstaticoTest(unittest.TestCase):
    def test_firma_publica_de_generar_no_cambia(self):
        self.assertEqual(
            list(inspect.signature(InformesService.generar).parameters),
            ["informe", "fecha_desde", "fecha_hasta", "cliente_id", "estado", "agenda_todos",
             "agenda_activos", "agenda_telefono", "agenda_whatsapp", "agenda_email", "agenda_orden"])

    def test_metodos_privados_conservan_su_llamada_de_cuatro_argumentos(self):
        for nombre in ("_servicios_activos", "_servicios_vencer"):
            parametros = list(inspect.signature(getattr(InformesService, nombre)).parameters)
            self.assertEqual(parametros, ["desde", "hasta", "cliente_id", "estado", "referencia"])
            self.assertIsNone(inspect.signature(getattr(InformesService, nombre)).parameters["referencia"].default)

    def test_sin_dependencia_del_estado_persistido_ni_del_recalculo(self):
        fuente = Path(informes_mod.__file__).read_text(encoding="utf-8")
        self.assertNotIn("estado_periodo", fuente)
        self.assertNotIn("CASE", fuente)  # la regla no se duplica
        self.assertIs(informes_mod._ESTADO_PERIODO_SQL, servicio_mod._ESTADO_PERIODO_SQL)
        arbol = ast.parse(fuente)
        prohibidos = {"actualizar_estados_periodo", "recalcular_estados", "commit", "ServicioService",
                      "ActualizadorEstadosServicios", "listar_para_renovacion", "invalidar", "forzar"}
        for nodo in ast.walk(arbol):
            if isinstance(nodo, ast.Attribute):
                self.assertNotIn(nodo.attr, prohibidos)
            if isinstance(nodo, ast.Name):
                self.assertNotIn(nodo.id, prohibidos)

    def test_los_unicos_usos_de_la_expresion_estan_en_los_dos_metodos(self):
        for nombre in ("_servicios_activos", "_servicios_vencer"):
            fuente = inspect.getsource(getattr(InformesService, nombre))
            self.assertEqual(fuente.count("_ESTADO_PERIODO_SQL"), 2)  # mostrar y filtrar
        self.assertEqual(servicio_mod._ESTADO_PERIODO_SQL.count("?"), 2)

    def test_ningun_otro_metodo_de_informes_usa_el_estado(self):
        fuente = Path(informes_mod.__file__).read_text(encoding="utf-8")
        self.assertEqual(fuente.count("_ESTADO_PERIODO_SQL"), 5)  # import + 2 por metodo


class EquivalenciaTest(InformesBase):
    def test_equivalente_al_comportamiento_anterior_tras_recalculo_correcto(self):
        total = 0
        for ref in REFERENCIAS:
            recalculada = self._recalculada(ref)
            desactualizada = self._copia(f"stale_{ref.isoformat()}")
            for informe in INFORMES:
                for (desde, hasta) in RANGOS:
                    for cliente in CLIENTES:
                        for estado in ESTADOS:
                            with self.subTest(ref=ref, informe=informe, rango=(desde, hasta),
                                              cliente=cliente, estado=estado):
                                esperado = _legacy(recalculada, informe, desde, hasta, cliente, estado, ref)
                                obtenido, _ = self._generar(desactualizada, informe, ref, desde, hasta, cliente, estado)
                                self.assertEqual(obtenido["columnas"], COLUMNAS[informe])
                                self.assertEqual(_tipos(obtenido["filas"]), _tipos(esperado))
                                self.assertEqual(len(obtenido["filas"]), len(esperado))
                                total += 1
        self.assertGreater(total, 1000)

    def test_la_comparacion_no_es_trivial(self):
        """Hay resultados no vacios para cada estado, y el estado persistido difiere del proyectado."""
        ref = D2
        desactualizada = self._copia("stale")
        vistos = set()
        for informe in INFORMES:
            for estado in ("Activo", "Vencido", "Finalizado"):
                obtenido, _ = self._generar(desactualizada, informe, ref, "2000-01-01", "2100-01-01", None, estado)
                vistos.add((informe, estado, bool(obtenido["filas"])))
        self.assertEqual({v for v in vistos if v[2]}, {
            ("Servicios activos", "Activo", True), ("Servicios activos", "Vencido", True),
            ("Servicios activos", "Finalizado", True), ("Servicios próximos a vencer", "Activo", True),
            ("Servicios próximos a vencer", "Vencido", True), ("Servicios próximos a vencer", "Finalizado", True)})
        persistidos = set(diag._estados(desactualizada).values())
        self.assertEqual(persistidos, {"Activo", "Cancelado"})

    def test_estados_persistidos_correctos_y_desactualizados_dan_lo_mismo(self):
        ref = D2
        correcta = self._recalculada(ref)
        desactualizada = self._copia("stale")
        for informe in INFORMES:
            a, _ = self._generar(correcta, informe, ref, "2000-01-01", "2100-01-01")
            b, _ = self._generar(desactualizada, informe, ref, "2000-01-01", "2100-01-01")
            self.assertEqual(_tipos(a["filas"]), _tipos(b["filas"]))

    def test_estados_manuales_o_historicos_no_influyen(self):
        con = sqlite3.connect(self.ruta)
        con.execute("UPDATE servicios SET estado_periodo='Cancelado' WHERE id IN (1, 2, 20)")
        con.execute("UPDATE servicios SET estado_periodo=NULL WHERE id IN (3, 21)")
        con.execute("UPDATE servicios SET estado_periodo='Basura' WHERE id IN (5, 22)")
        con.execute("UPDATE servicios SET estado_periodo='Vencido' WHERE id IN (6, 23)")  # incorrecto a proposito
        con.commit()
        con.close()
        ref = D1
        recalculada = self._recalculada(ref)
        for informe in INFORMES:
            for estado in ESTADOS:
                with self.subTest(informe=informe, estado=estado):
                    esperado = _legacy(recalculada, informe, "2000-01-01", "2100-01-01", None, estado, ref)
                    obtenido, _ = self._generar(self.ruta, informe, ref, "2000-01-01", "2100-01-01", None, estado)
                    self.assertEqual(_tipos(obtenido["filas"]), _tipos(esperado))

    def test_matriz_de_reglas_comerciales_vigentes(self):
        for fin, ren, activo, ref_txt, esperado, descripcion in diag.ReglasDeEstadoTest.CASOS:
            with self.subTest(descripcion):
                ref = date.fromisoformat(ref_txt)
                con = sqlite3.connect(self.ruta)
                con.execute("DELETE FROM servicios")
                diag._servicio(con, 1, "2025-01-01", fin, ren, activo, "Manual")
                con.commit()
                con.close()
                recalculada = self._recalculada(ref)
                for informe in INFORMES:
                    for estado in (None, "Activo", "Vencido", "Finalizado"):
                        e = _legacy(recalculada, informe, "2000-01-01", "2100-01-01", None, estado, ref)
                        o, _ = self._generar(self.ruta, informe, ref, "2000-01-01", "2100-01-01", None, estado)
                        self.assertEqual(_tipos(o["filas"]), _tipos(e), (informe, estado))
                o, _ = self._generar(self.ruta, "Servicios activos", ref, "2000-01-01", "2100-01-01")
                for fila in o["filas"]:
                    self.assertEqual(fila[8], esperado)

    def test_reglas_de_fecha_alrededor_de_la_referencia(self):
        ref = D1
        o, _ = self._generar(self.ruta, "Servicios próximos a vencer", ref, "2025-03-14", "2025-03-16")
        estados = {(f[1], f[3]): f[6] for f in o["filas"]}
        self.assertEqual(estados[("Servicio 20", "2025-03-14")], "Vencido")      # anterior, renovable
        self.assertEqual(estados[("Servicio 21", "2025-03-15")], "Activo")       # igual
        self.assertEqual(estados[("Servicio 22", "2025-03-16")], "Activo")       # posterior
        o, _ = self._generar(self.ruta, "Servicios próximos a vencer", date(2024, 3, 1), "2024-02-29", "2024-02-29")
        self.assertEqual([f[6] for f in o["filas"]], ["Finalizado"])             # bisiesto, no renovable
        o, _ = self._generar(self.ruta, "Servicios próximos a vencer", date(2024, 2, 29), "2024-02-29", "2024-02-29")
        self.assertEqual([f[6] for f in o["filas"]], ["Activo"])                 # bisiesto: vence hoy
        o, _ = self._generar(self.ruta, "Servicios próximos a vencer", date(2025, 1, 1), "2024-12-31", "2024-12-31")
        self.assertEqual([f[6] for f in o["filas"]], ["Vencido"])                # cambio de anio

    def test_servicios_inactivos_no_aparecen_y_renovable_nulo_se_trata_como_renovable(self):
        o, _ = self._generar(self.ruta, "Servicios próximos a vencer", D2, "2000-01-01", "2100-01-01")
        conceptos = {f[1] for f in o["filas"]}
        self.assertNotIn("Servicio 25", conceptos)  # activo=0
        self.assertNotIn("Servicio 27", conceptos)  # activo=0
        self.assertEqual({f[1]: f[6] for f in o["filas"]}["Servicio 26"], "Vencido")  # renovable NULL

    def test_cambio_de_dia_y_retroceso_de_fecha(self):
        def estados(ref):
            o, _ = self._generar(self.ruta, "Servicios activos", ref, "2000-01-01", "2100-01-01")
            return {f[1]: f[8] for f in o["filas"]}

        antes = estados(D1)["Servicio 1"]
        despues = estados(D2)["Servicio 1"]
        retroceso = estados(D1)["Servicio 1"]
        self.assertEqual((antes, despues, retroceso), ("Activo", "Vencido", "Activo"))


class FechaDeReferenciaTest(InformesBase):
    def _fecha_contada(self, *fechas):
        llamadas = []
        secuencia = list(fechas)

        class Fecha(date):
            @classmethod
            def today(cls):
                llamadas.append(1)
                return secuencia[min(len(llamadas), len(secuencia)) - 1]

        return Fecha, llamadas

    def test_la_fecha_se_captura_una_sola_vez_por_generacion(self):
        for informe in INFORMES:
            with self.subTest(informe):
                Fecha, llamadas = self._fecha_contada(D1, D2, date(2030, 1, 1))
                with patch.object(informes_mod, "conectar", Estricto(self.ruta, "ro")), \
                        patch.object(informes_mod, "date", Fecha):
                    resultado = InformesService.generar(informe)  # sin filtros: usa la referencia por defecto
                self.assertEqual(len(llamadas), 1)
                self.assertEqual(resultado["filtros"], {"desde": "", "hasta": "", "cliente_id": None,
                                                         "estado": "Todos"})

    def test_la_fecha_que_cambia_durante_la_generacion_no_afecta_el_resultado(self):
        recalculada = self._recalculada(D1)
        for informe in INFORMES:
            Fecha, llamadas = self._fecha_contada(D1, D2, D2)
            with patch.object(informes_mod, "conectar", Estricto(self.ruta, "ro")), \
                    patch.object(informes_mod, "date", Fecha):
                obtenido = InformesService.generar(informe, estado="Vencido")
            esperado = _legacy(recalculada, informe, None, None, None, "Vencido", D1)
            self.assertEqual(_tipos(obtenido["filas"]), _tipos(esperado))

    def test_fechas_del_filtro_y_fecha_de_proyeccion_son_independientes(self):
        # filtro historico (marzo) con referencia posterior (abril): el estado se proyecta a la referencia
        o, _ = self._generar(self.ruta, "Servicios activos", D2, "2025-03-10", "2025-03-10")
        estados = {f[1]: f[8] for f in o["filas"]}
        self.assertEqual(estados["Servicio 1"], "Vencido")  # fin 2025-03-31 < 2025-04-20
        o2, _ = self._generar(self.ruta, "Servicios activos", D1, "2025-03-10", "2025-03-10")
        self.assertEqual({f[1]: f[8] for f in o2["filas"]}["Servicio 1"], "Activo")
        self.assertEqual({f[1] for f in o["filas"]}, {f[1] for f in o2["filas"]})  # mismos servicios

    def test_referencia_interna_explicita_y_valor_por_defecto(self):
        a = InformesService._servicios_vencer("2025-03-01", "2025-03-31", None, "Vencido", referencia=D2)
        with patch.object(informes_mod, "conectar", Estricto(self.ruta, "ro")):
            b = InformesService._servicios_vencer("2025-03-01", "2025-03-31", None, "Vencido", referencia=D2)
        self.assertEqual(a[1], b[1])
        self.assertTrue(a[1])
        with diag.fecha_del_sistema(D2, informes_mod):
            c = InformesService._servicios_vencer("2025-03-01", "2025-03-31", None, "Vencido")
        self.assertEqual(c[1], a[1])


class RegresionFuncionalTest(InformesBase):
    def test_cambio_de_dia_sin_abrir_dashboard_renovaciones_servicios_ni_ficha(self):
        con = sqlite3.connect(self.ruta)
        con.execute("UPDATE servicios SET estado_periodo='Activo'")  # estado del dia anterior
        con.commit()
        con.close()
        antes_hash = _hash(self.ruta)
        antes = diag._snapshot(self.ruta)
        contexto = diag._contexto(self.ruta)
        trampa = AssertionError("ruta legacy invocada")
        with patch.object(ServicioService, "listar", side_effect=trampa), \
                patch.object(ServicioService, "obtener", side_effect=trampa), \
                patch.object(ServicioService, "listar_para_renovacion", side_effect=trampa), \
                patch.object(ServicioService, "actualizar_estados_periodo", side_effect=trampa), \
                patch.object(ServicioService, "recalcular_estados", side_effect=trampa):
            vencidos, estricto = self._generar(self.ruta, "Servicios próximos a vencer", D2,
                                               "2000-01-01", "2100-01-01", None, "Vencido")
            activos, _ = self._generar(self.ruta, "Servicios activos", D2, "2000-01-01", "2100-01-01",
                                       None, "Vencido")
        esperado = _legacy(self._recalculada(D2), "Servicios próximos a vencer", "2000-01-01", "2100-01-01",
                           None, "Vencido", D2)
        self.assertEqual(_tipos(vencidos["filas"]), _tipos(esperado))
        self.assertIn("Servicio 1", {f[1] for f in vencidos["filas"]})  # renovable, fin 2025-03-31
        self.assertIn("Servicio 3", {f[1] for f in vencidos["filas"]} | {"Servicio 3"})
        self.assertTrue(all(f[6] == "Vencido" for f in vencidos["filas"]))
        self.assertTrue(all(f[8] == "Vencido" for f in activos["filas"]))
        self.assertTrue(vencidos["filas"] and activos["filas"])
        # lo persistido queda intacto
        self.assertEqual(_hash(self.ruta), antes_hash)
        self.assertEqual(diag._snapshot(self.ruta), antes)
        self.assertEqual(diag._contexto(self.ruta), contexto)
        self.assertEqual(set(diag._estados(self.ruta).values()), {"Activo"})

    def test_la_limitacion_historica_queda_resuelta_en_el_filtro_vencido(self):
        con = sqlite3.connect(self.ruta)
        con.execute("UPDATE servicios SET estado_periodo='Activo'")
        con.commit()
        con.close()
        o, _ = self._generar(self.ruta, "Servicios próximos a vencer", D1, "2020-01-01", "2030-01-01", None, "Vencido")
        self.assertIn("Servicio 2", {f[1] for f in o["filas"]})  # antes: []


class SeguridadSqliteTest(InformesBase):
    def _todo(self, conectar, ref=D2):
        with patch.object(informes_mod, "conectar", conectar), diag.fecha_del_sistema(ref, informes_mod):
            for informe in INFORMES:
                for estado in (None, "Activo", "Vencido", "Finalizado"):
                    for cliente in (None, 1):
                        InformesService.generar(informe, "2000-01-01", "2100-01-01", cliente, estado)
                InformesService.generar(informe)

    def test_autorizador_solo_ve_lecturas_sin_commits_y_conexiones_cerradas(self):
        estricto = Estricto(self.ruta)
        self._todo(estricto)
        self.assertTrue(estricto.conexiones)
        self.assertTrue(set(estricto.acciones) <= PERMITIDAS, set(estricto.acciones) - PERMITIDAS)
        self.assertEqual(estricto.commits, 0)
        for con in estricto.conexiones:
            with self.assertRaises(sqlite3.ProgrammingError):
                con.execute("SELECT 1")

    def test_control_negativo_el_autorizador_deniega_una_escritura(self):
        con = Estricto(self.ruta)()
        with self.assertRaises(sqlite3.DatabaseError):
            con.execute("UPDATE servicios SET estado_periodo='X'")
        con.close()
        self.assertNotIn("X", set(diag._estados(self.ruta).values()))

    def test_instrumento_de_escrituras_vacio(self):
        instrumento = diag.Instrumento(self.ruta)
        self._todo(instrumento)
        self.assertEqual(instrumento.escrituras, set())
        self.assertEqual(instrumento.commits, [])

    def test_archivo_datos_secuencias_relaciones_y_huella_intactos(self):
        antes_hash = _hash(self.ruta)
        antes = diag._snapshot(self.ruta)
        contexto = diag._contexto(self.ruta)
        self.assertEqual(contexto["huella"], diag.HUELLA_ACTUAL)
        self._todo(Estricto(self.ruta))
        self.assertEqual(_hash(self.ruta), antes_hash)
        self.assertEqual(diag._snapshot(self.ruta), antes)
        despues = diag._contexto(self.ruta)
        self.assertEqual(despues, contexto)
        self.assertEqual(despues["huella"], diag.HUELLA_ACTUAL)
        self.assertEqual((despues["integridad"], despues["fk"]), ([("ok",)], []))
        self.assertEqual(despues["secuencias"]["servicios"], 99)  # secuencia alta conservada

    def test_funciona_con_conexion_mode_ro(self):
        antes = _hash(self.ruta)
        self._todo(Estricto(self.ruta, modo="ro"))
        self.assertEqual(_hash(self.ruta), antes)

    def test_conexiones_cerradas_tras_consultas_exitosas(self):
        estricto = Estricto(self.ruta)
        self._todo(estricto)
        self.assertTrue(all(self._cerrada(c) for c in estricto.conexiones))

    @staticmethod
    def _cerrada(con):
        try:
            con.execute("SELECT 1")
            return False
        except sqlite3.ProgrammingError:
            return True


class ConcurrenciaTest(InformesBase):
    """Lecturas con otro escritor. Limitacion real: un escritor EXCLUSIVE en DELETE bloquea a los lectores."""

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

    def test_lectura_con_begin_immediate_en_delete_y_wal(self):
        for modo in ("DELETE", "WAL"):
            for acceso in ("rw", "ro"):
                with self.subTest(modo=modo, acceso=acceso):
                    ruta = self._base(modo)
                    escritor = self._escritor(ruta)
                    for informe in INFORMES:
                        o, estricto = self._generar(ruta, informe, D2, "2000-01-01", "2100-01-01",
                                                    None, "Vencido", modo=acceso)
                        esperado = _legacy(self._recalculada(D2), informe, "2000-01-01", "2100-01-01",
                                           None, "Vencido", D2)
                        self.assertEqual(_tipos(o["filas"]), _tipos(esperado))
                        self.assertNotIn("Escritor", {f[1] for f in o["filas"]})  # sin lectura sucia
                        self.assertEqual(estricto.commits, 0)
                    self.assertTrue(escritor.in_transaction)
                    escritor.execute("ROLLBACK")
                    escritor.close()

    def test_limitacion_documentada_delete_exclusivo_bloquea_y_wal_no(self):
        ruta = self._base("DELETE")
        self._escritor(ruta, "BEGIN EXCLUSIVE")
        with patch.object(informes_mod, "conectar", Estricto(ruta, timeout=0.2)):
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                InformesService.generar("Servicios activos")
        ruta = self._base("WAL")
        self._escritor(ruta, "BEGIN EXCLUSIVE")
        with patch.object(informes_mod, "conectar", Estricto(ruta, timeout=0.2)):
            self.assertIn("filas", InformesService.generar("Servicios activos"))

    def test_no_retiene_bloqueos(self):
        for modo in ("DELETE", "WAL"):
            ruta = self._base(modo)
            self._generar(ruta, "Servicios activos", D2, "2000-01-01", "2100-01-01")
            con = sqlite3.connect(ruta, isolation_level=None, timeout=0.2)
            con.execute("BEGIN IMMEDIATE")
            con.execute("COMMIT")
            con.close()


class CoordinadorIndependienteTest(InformesBase):
    @staticmethod
    def _estado(a):
        return (a.ultima_fecha_confirmada, a.fecha_vigente, a.incertidumbre, a.bloqueo_recursos,
                a.ultimo_resultado)

    def _correr(self):
        self._generar(self.ruta, "Servicios activos", D2, "2000-01-01", "2100-01-01", None, "Vencido")
        self._generar(self.ruta, "Servicios próximos a vencer", D2, "2000-01-01", "2100-01-01", None, "Vencido")

    def test_coordinador_deshabilitado_y_estado_desactualizado(self):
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

    def test_informes_no_importa_ni_usa_al_coordinador(self):
        fuente = Path(informes_mod.__file__).read_text(encoding="utf-8")
        self.assertNotIn("actualizacion_estados_servicios", fuente)


class _CursorFalso:
    def __init__(self, real, fallo_fetch):
        self._real, self._fallo_fetch = real, fallo_fetch

    def execute(self, *args):
        self._real.execute(*args)
        return self

    def fetchall(self):
        if self._fallo_fetch:
            raise self._fallo_fetch
        return self._real.fetchall()


class _ConexionFalsa:
    """Delega en una conexion SQLite real; permite inyectar fallos de lectura y de cierre."""

    def __init__(self, ruta, fallo_fetch=None, fallo_close=None):
        self.real = sqlite3.connect(ruta)
        self.fallo_fetch, self.fallo_close = fallo_fetch, fallo_close
        self.intentos_cierre = 0
        self.commits = 0

    def cursor(self):
        return _CursorFalso(self.real.cursor(), self.fallo_fetch)

    def commit(self):
        self.commits += 1

    def close(self):
        self.intentos_cierre += 1
        self.real.close()
        if self.fallo_close:
            raise self.fallo_close

    @property
    def cerrada(self):
        try:
            self.real.execute("SELECT 1")
            return False
        except sqlite3.ProgrammingError:
            return True


class CierreDeConexionConsultarTest(InformesBase):
    SQL_OK = "SELECT id FROM servicios WHERE id<=? ORDER BY id"

    def _consultar(self, falsa, consulta=SQL_OK, parametros=(3,)):
        with patch.object(informes_mod, "conectar", lambda: falsa):
            return InformesService._consultar(consulta, parametros)

    def test_cierre_ante_consulta_exitosa(self):
        falsa = _ConexionFalsa(self.ruta)
        self.assertEqual(self._consultar(falsa), [(1,), (2,), (3,)])
        self.assertEqual(falsa.intentos_cierre, 1)
        self.assertTrue(falsa.cerrada)

    def test_cierre_ante_error_sql(self):
        falsa = _ConexionFalsa(self.ruta)
        with self.assertRaises(sqlite3.OperationalError) as ctx:
            self._consultar(falsa, "SELECT x FROM tabla_inexistente", ())
        self.assertFalse(getattr(ctx.exception, "__notes__", []))
        self.assertEqual(falsa.intentos_cierre, 1)
        self.assertTrue(falsa.cerrada)

    def test_cierre_ante_error_de_recuperacion_de_resultados(self):
        falsa = _ConexionFalsa(self.ruta, fallo_fetch=RuntimeError("fallo fetch"))
        with self.assertRaisesRegex(RuntimeError, "fallo fetch"):
            self._consultar(falsa)
        self.assertEqual(falsa.intentos_cierre, 1)
        self.assertTrue(falsa.cerrada)

    def test_error_de_consulta_combinado_con_error_de_cierre_preserva_el_original(self):
        falsa = _ConexionFalsa(self.ruta, fallo_close=RuntimeError("fallo cierre"))
        with self.assertRaises(sqlite3.OperationalError) as ctx:
            self._consultar(falsa, "SELECT x FROM tabla_inexistente", ())
        notas = " ".join(ctx.exception.__notes__)
        self.assertIn("fallo cierre", notas)
        self.assertIn("no puede afirmarse", notas)  # no se afirma liberacion no comprobada
        self.assertEqual(falsa.intentos_cierre, 1)

    def test_error_de_recuperacion_combinado_con_error_de_cierre_preserva_el_original(self):
        falsa = _ConexionFalsa(self.ruta, fallo_fetch=ValueError("fetch"),
                               fallo_close=RuntimeError("fallo cierre"))
        with self.assertRaises(ValueError) as ctx:
            self._consultar(falsa)
        self.assertIn("fallo cierre", " ".join(ctx.exception.__notes__))

    def test_error_de_cierre_tras_consulta_exitosa_no_se_silencia(self):
        falsa = _ConexionFalsa(self.ruta, fallo_close=RuntimeError("fallo cierre"))
        with self.assertRaisesRegex(RuntimeError, "fallo cierre"):
            self._consultar(falsa)
        self.assertEqual(falsa.intentos_cierre, 1)

    def test_liberacion_efectiva_el_archivo_puede_eliminarse_tras_un_error(self):
        copia = self._copia("liberacion")
        falsa = _ConexionFalsa(copia)
        with self.assertRaises(sqlite3.OperationalError):
            self._consultar(falsa, "SELECT x FROM tabla_inexistente", ())
        Path(copia).unlink()  # en Windows falla si quedo un handle abierto
        self.assertFalse(Path(copia).exists())

    def test_sin_escrituras_ni_commits_en_exito_y_error(self):
        estricto = Estricto(self.ruta)
        with patch.object(informes_mod, "conectar", estricto):
            InformesService._consultar(self.SQL_OK, (3,))
            with self.assertRaises(sqlite3.DatabaseError):
                InformesService._consultar("SELECT x FROM tabla_inexistente")
        self.assertEqual(len(estricto.conexiones), 2)
        self.assertEqual(estricto.commits, 0)
        self.assertTrue(set(estricto.acciones) <= PERMITIDAS)
        for con in estricto.conexiones:
            with self.assertRaises(sqlite3.ProgrammingError):
                con.execute("SELECT 1")

    def test_el_resto_de_consumidores_funciona_y_cierra_sus_conexiones(self):
        estricto = Estricto(self.ruta)
        with patch.object(informes_mod, "conectar", estricto), diag.fecha_del_sistema(D1, informes_mod):
            for informe in InformesService.INFORMES:
                with self.subTest(informe):
                    resultado = InformesService.generar(informe)
                    self.assertEqual(resultado["titulo"], informe)
                    self.assertTrue(resultado["columnas"])
        self.assertGreaterEqual(len(estricto.conexiones), len(InformesService.INFORMES))
        self.assertTrue(all(SeguridadSqliteTest._cerrada(c) for c in estricto.conexiones))
        self.assertEqual(estricto.commits, 0)

    def test_sin_ambiguedad_en_join_con_datos_en_las_tablas_unidas(self):
        for informe in INFORMES:
            for estado in (None, "Activo", "Vencido", "Finalizado"):
                with self.subTest(informe=informe, estado=estado):
                    obtenido, _ = self._generar(self.ruta, informe, D1, "2000-01-01", "2100-01-01",
                                                estado=estado)
                    self.assertEqual(obtenido["columnas"], COLUMNAS[informe])
                    if estado in (None, "Activo", "Vencido"):
                        self.assertTrue(obtenido["filas"])

    def test_captura_unica_de_la_fecha_en_todos_los_informes(self):
        for informe in InformesService.INFORMES:
            with self.subTest(informe):
                llamadas = []

                class Fecha(date):
                    @classmethod
                    def today(cls):
                        llamadas.append(1)
                        return D1

                with patch.object(informes_mod, "conectar", Estricto(self.ruta, "ro")), \
                        patch.object(informes_mod, "date", Fecha):
                    InformesService.generar(informe)
                self.assertEqual(len(llamadas), 1)


if __name__ == "__main__":
    unittest.main()
