"""Pruebas del coordinador de intentos comerciales (3C.3C.3C.3 - B.2). Sin SQLite ni Tk."""

import ast
import gc
import json
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import services.coordinador_intentos_comerciales as ci
import services.operaciones_comerciales as oc
from services.coordinador_intentos_comerciales import (
    CoordinadorIntentosComerciales as Coordinador,
)

RAIZ = Path(__file__).resolve().parent.parent
TIPO = oc.TIPO_RENOVACION_LOTE


class Interrupcion(BaseException):
    pass


class Generador:
    def __init__(self, alResolver=None):
        self.llamadas = 0
        self.alResolver = alResolver

    def __call__(self):
        self.llamadas += 1
        if self.alResolver is not None:
            self.alResolver()
        return f"{self.llamadas:032x}"


def nuevo(generador=None):
    return Coordinador(generar_id=generador or Generador())


def ciclo_completo(c, ambito="servicios", parametros=None):
    intento = c.iniciar_accion(TIPO, ambito, parametros if parametros is not None else {"ids": [1]})
    c.iniciar_ejecucion(intento.operacion_id)
    c.registrar_confirmacion(intento.operacion_id, {"renovados": []}, recursos=ci.RECURSOS_NO_APLICA)
    c.registrar_presentacion(intento.operacion_id, True)
    return c.registrar_entrega_confirmada(intento.operacion_id)


def confirmado(c, ambito="servicios", resultado="ok"):
    intento = c.iniciar_accion(TIPO, ambito, {"a": 1})
    c.iniciar_ejecucion(intento.operacion_id)
    c.registrar_confirmacion(intento.operacion_id, resultado)
    return intento.operacion_id


class CoordinadorTest(unittest.TestCase):
    def test_01_identidad_unica_por_accion_admitida(self):
        c = nuevo()
        a = c.iniciar_accion(TIPO, "a", {})
        b = c.iniciar_accion(TIPO, "b", {})
        self.assertNotEqual(a.operacion_id, b.operacion_id)
        oc.validar_operacion_id(a.operacion_id)
        self.assertEqual(c.persistencia(a.operacion_id).operacion_id, a.operacion_id)
        real = Coordinador()
        self.assertEqual(len(real.iniciar_accion(TIPO, "x").operacion_id), 32)

    def test_02_reserva_anterior_a_identidad(self):
        observado = []
        c = None

        def al_generar():
            observado.append(c.intento_del_ambito("a").estado)
            with self.assertRaises(ci.IntentoEnCursoError):
                c.iniciar_accion(TIPO, "a")

        generador = Generador(al_generar)
        c = nuevo(generador)
        c.iniciar_accion(TIPO, "a")
        self.assertEqual(observado, [ci.RESERVADO])
        self.assertEqual(generador.llamadas, 1)

    def test_02b_fallo_del_generador_libera_la_reserva(self):
        def falla():
            raise RuntimeError("sin identidad")

        c = Coordinador(generar_id=falla)
        with self.assertRaises(RuntimeError):
            c.iniciar_accion(TIPO, "a")
        self.assertIsNone(c.intento_del_ambito("a"))

    def test_03_reentrada_rechazada_sin_identidad_adicional(self):
        generador = Generador()
        c = nuevo(generador)
        primero = c.iniciar_accion(TIPO, "a", {"x": 1})
        for _ in range(3):
            with self.assertRaises(ci.IntentoEnCursoError) as ctx:
                c.iniciar_accion(TIPO, "a", {"x": 1})
            self.assertEqual(ctx.exception.operacion_id, primero.operacion_id)
        self.assertEqual(generador.llamadas, 1)
        self.assertEqual(len(c.intentos_no_resueltos()), 1)

    def test_04_concurrencia_rechazada_sin_alterar_el_intento_original(self):
        generador = Generador()
        c = nuevo(generador)
        original = c.iniciar_accion(TIPO, "a", {"x": 1})
        estados = []

        def llamada(persistencia):
            with self.assertRaises(ci.IntentoEnCursoError):
                c.iniciar_accion(TIPO, "a", {"x": 2})
            estados.append(c.intento(original.operacion_id))
            return "listo"

        c.ejecutar(original.operacion_id, llamada)
        self.assertEqual(estados[0].estado, ci.EJECUCION_INICIADA)
        self.assertEqual(estados[0].parametros, {"x": 1})
        self.assertEqual(generador.llamadas, 1)
        otro = c.iniciar_accion(TIPO, "otro", {})
        self.assertNotEqual(otro.operacion_id, original.operacion_id)

    def test_05_parametros_y_contexto_protegidos(self):
        c = nuevo()
        parametros = {"ids": [1, 2]}
        contexto = {"cierre": {"periodo": "2026-12"}}
        intento = c.iniciar_accion(TIPO, "a", parametros, contexto)
        parametros["ids"].append(3)
        contexto["cierre"]["periodo"] = "otro"
        self.assertEqual(c.intento(intento.operacion_id).parametros, {"ids": [1, 2]})
        persistencia = c.persistencia(intento.operacion_id)
        persistencia.contexto["cierre"]["periodo"] = "alterado"
        self.assertEqual(c.intento(intento.operacion_id).contexto, {"cierre": {"periodo": "2026-12"}})
        self.assertEqual(c.persistencia(intento.operacion_id).contexto, {"cierre": {"periodo": "2026-12"}})
        with self.assertRaises(Exception):
            intento.estado = "X"

    def test_06_identidad_conservada_tras_recrear_consumidor(self):
        c = nuevo()

        class Consumidor:
            def __init__(self, coordinador):
                self.coordinador = coordinador

        primero = Consumidor(c)
        original = primero.coordinador.iniciar_accion(TIPO, "a", {})
        primero.coordinador.iniciar_ejecucion(original.operacion_id)
        primero.coordinador.registrar_confirmacion(original.operacion_id, 1)
        del primero
        gc.collect()
        segundo = Consumidor(c)
        with self.assertRaises(ci.IntentoBloqueadoError) as ctx:
            segundo.coordinador.iniciar_accion(TIPO, "a", {})
        self.assertEqual(ctx.exception.operacion_id, original.operacion_id)
        self.assertEqual(
            [i.operacion_id for i in segundo.coordinador.intentos_no_resueltos()],
            [original.operacion_id],
        )

    def test_07_aislamiento_entre_instancias(self):
        a, b = Coordinador(), Coordinador()
        a.iniciar_accion(TIPO, "servicios", {})
        intento_b = b.iniciar_accion(TIPO, "servicios", {})
        self.assertEqual(len(a.intentos_no_resueltos()), 1)
        self.assertEqual(len(b.intentos_no_resueltos()), 1)
        with self.assertRaises(ci.IntentoComercialError):
            a.intento(intento_b.operacion_id)

    def test_08_nueva_accion_legitima_con_parametros_iguales(self):
        c = Coordinador()
        primero = ciclo_completo(c, "a", {"ids": [1]})
        self.assertTrue(primero.resuelto)
        segundo = c.iniciar_accion(TIPO, "a", {"ids": [1]})
        self.assertNotEqual(primero.operacion_id, segundo.operacion_id)
        self.assertEqual(primero.parametros, segundo.parametros)

    def test_09_confirmacion_con_resultado_none(self):
        c = nuevo()
        op = confirmado(c, resultado=None)
        snapshot = c.intento(op)
        self.assertEqual(snapshot.estado, ci.CONFIRMADO)
        self.assertTrue(snapshot.resultado_disponible)
        self.assertIsNone(c.resultado_confirmado(op))
        with self.assertRaises(ci.IntentoBloqueadoError):
            c.iniciar_accion(TIPO, "servicios")

    def test_10_confirmacion_con_resultado_vacio(self):
        c = nuevo()
        for indice, vacio in enumerate(({}, [], 0, "")):
            op = confirmado(c, ambito=f"a{indice}", resultado=vacio)
            self.assertEqual(c.intento(op).estado, ci.CONFIRMADO)
            self.assertEqual(c.resultado_confirmado(op), vacio)
            self.assertFalse(c.intento(op).resuelto)

    def test_11_fallo_de_presentacion_posterior_a_confirmacion(self):
        c = nuevo()
        op = confirmado(c, resultado=[7, 8])
        snapshot = c.registrar_presentacion(op, False)
        self.assertEqual(snapshot.estado, ci.CONFIRMADO)
        self.assertEqual(snapshot.presentacion, ci.PRESENTACION_FALLIDA)
        self.assertEqual(snapshot.causa_bloqueo, ci.CAUSA_PRESENTACION_FALLIDA)
        self.assertEqual(c.resultado_confirmado(op), [7, 8])
        with self.assertRaises(ci.IntentoBloqueadoError):
            c.iniciar_accion(TIPO, "servicios")
        self.assertEqual(c.registrar_presentacion(op, True).presentacion, ci.PRESENTACION_COMPLETADA)
        self.assertEqual(c.intento(op).estado, ci.CONFIRMADO)

    def test_12_presentacion_completa_sin_entrega_confirmada(self):
        c = nuevo()
        op = confirmado(c)
        snapshot = c.registrar_presentacion(op, True)
        self.assertEqual(snapshot.entrega, ci.ENTREGA_NO_REGISTRADA)
        self.assertFalse(snapshot.resuelto)
        with self.assertRaises(ci.IntentoBloqueadoError):
            c.iniciar_accion(TIPO, "servicios")

    def test_13_entrega_confirmada_resuelve_el_intento(self):
        c = nuevo()
        resuelto = ciclo_completo(c)
        self.assertTrue(resuelto.resuelto)
        self.assertEqual(resuelto.entrega, ci.ENTREGA_CONFIRMADA)
        self.assertEqual(resuelto.estado, ci.CONFIRMADO)
        self.assertEqual(c.intentos_no_resueltos(), ())
        self.assertIsNotNone(c.iniciar_accion(TIPO, "servicios"))

    def test_14_entrega_incierta_no_libera_ni_reejecuta(self):
        c = nuevo()
        op = confirmado(c)
        c.registrar_presentacion(op, True)
        snapshot = c.registrar_entrega_incierta(op)
        self.assertEqual(snapshot.entrega, ci.ENTREGA_INCIERTA)
        self.assertFalse(snapshot.resuelto)
        self.assertEqual(snapshot.causa_bloqueo, ci.CAUSA_ENTREGA_INCIERTA)
        with self.assertRaises(ci.TransicionIntentoInvalidaError):
            c.registrar_entrega_confirmada(op)
        with self.assertRaises(ci.TransicionIntentoInvalidaError):
            c.iniciar_ejecucion(op)
        with self.assertRaises(ci.IntentoBloqueadoError):
            c.iniciar_accion(TIPO, "servicios")

    def test_15_reversion_verificada_diferenciada_de_incertidumbre(self):
        c = nuevo()
        a = c.iniciar_accion(TIPO, "a")
        c.iniciar_ejecucion(a.operacion_id)
        revertido = c.registrar_veredicto(a.operacion_id, ci.VeredictoIntento(
            ci.REVERTIDO_VERIFICADO, ci.RECURSOS_VERIFICADOS))
        self.assertEqual(revertido.estado, ci.REVERTIDO_VERIFICADO)
        self.assertTrue(revertido.resuelto)
        self.assertIsNone(revertido.causa_bloqueo)
        self.assertIsNotNone(c.iniciar_accion(TIPO, "a"))
        b = c.iniciar_accion(TIPO, "b")
        c.iniciar_ejecucion(b.operacion_id)
        incierto = c.registrar_veredicto(b.operacion_id, ci.VeredictoIntento(ci.INCIERTO))
        self.assertFalse(incierto.resuelto)
        with self.assertRaises(ci.IntentoBloqueadoError):
            c.iniciar_accion(TIPO, "b")
        with self.assertRaises(ci.TransicionIntentoInvalidaError):
            c.registrar_confirmacion(b.operacion_id, 1)
        with self.assertRaises(ci.TransicionIntentoInvalidaError):
            c.registrar_presentacion(a.operacion_id, True)

    def test_16_recursos_no_verificados(self):
        c = nuevo()
        op = c.iniciar_accion(TIPO, "a").operacion_id
        c.iniciar_ejecucion(op)
        c.registrar_veredicto(op, ci.VeredictoIntento(
            ci.REVERTIDO_VERIFICADO, ci.RECURSOS_NO_VERIFICADOS))
        snapshot = c.intento(op)
        self.assertEqual(snapshot.estado, ci.REVERTIDO_VERIFICADO)
        self.assertEqual(snapshot.recursos, ci.RECURSOS_NO_VERIFICADOS)
        self.assertFalse(snapshot.resuelto)
        with self.assertRaises(ci.IntentoBloqueadoError):
            c.iniciar_accion(TIPO, "a")
        with self.assertRaises(ci.TransicionIntentoInvalidaError):
            c.registrar_recursos(op, ci.RECURSOS_VERIFICADOS)
        # Confirmada con recursos no verificados: sigue bloqueada tras presentar y entregar.
        otro = confirmado(c, ambito="b")
        c.registrar_recursos(otro, ci.RECURSOS_NO_VERIFICADOS)
        c.registrar_presentacion(otro, True)
        final = c.registrar_entrega_confirmada(otro)
        self.assertEqual(final.estado, ci.CONFIRMADO)
        self.assertFalse(final.resuelto)

    def test_17_intencion_recuperada_sin_reejecucion(self):
        c = nuevo()
        op = c.iniciar_accion(TIPO, "a").operacion_id
        llamadas = []

        def llamada(persistencia):
            llamadas.append(persistencia)
            raise oc.IntencionRecuperadaError(
                SimpleNamespace(operacion_id=persistencia.operacion_id, estado="INTENCION"))

        with self.assertRaises(oc.IntencionRecuperadaError):
            c.ejecutar(op, llamada)
        snapshot = c.intento(op)
        self.assertEqual(snapshot.estado, ci.INTENCION_RECUPERADA)
        self.assertEqual(snapshot.causa_bloqueo, ci.CAUSA_INTENCION_RECUPERADA)
        self.assertFalse(snapshot.resuelto)
        with self.assertRaises(ci.TransicionIntentoInvalidaError):
            c.ejecutar(op, llamada)
        self.assertEqual(len(llamadas), 1)
        with self.assertRaises(ci.IntentoBloqueadoError):
            c.iniciar_accion(TIPO, "a")

    def test_18_persistencia_no_disponible_sin_fallback(self):
        c = nuevo()
        op = c.iniciar_accion(TIPO, "a").operacion_id
        historicas = []

        def llamada(persistencia):
            raise oc.PersistenciaNoDisponibleError("sin tabla")

        with self.assertRaises(oc.PersistenciaNoDisponibleError):
            c.ejecutar(op, llamada)
        self.assertEqual(c.intento(op).estado, ci.RECHAZADO_PREVIO)
        self.assertEqual(historicas, [])
        self.assertFalse(any(
            "fallback" in nombre.lower() or "historic" in nombre.lower() for nombre in dir(c)
            if not nombre.startswith("_")
        ))
        # Sin evidencia de recursos el rechazo previo sigue bloqueando el ámbito.
        self.assertFalse(c.intento(op).resuelto)
        with self.assertRaises(ci.IntentoBloqueadoError):
            c.iniciar_accion(TIPO, "a")
        c.registrar_recursos(op, ci.RECURSOS_NO_APLICA)
        self.assertIsNotNone(c.iniciar_accion(TIPO, "a"))

    def test_19_conserva_el_primer_bloqueo_definitivo(self):
        c = nuevo()
        op = c.iniciar_accion(TIPO, "a").operacion_id
        c.iniciar_ejecucion(op)
        c.registrar_veredicto(op, ci.VeredictoIntento(ci.INCIERTO))
        c.registrar_recursos(op, ci.RECURSOS_NO_VERIFICADOS)
        snapshot = c.intento(op)
        self.assertEqual(snapshot.causa_bloqueo, ci.CAUSA_RESULTADO_INCIERTO)
        with self.assertRaises(ci.IntentoBloqueadoError) as ctx:
            c.iniciar_accion(TIPO, "a")
        self.assertEqual(ctx.exception.causa_bloqueo, ci.CAUSA_RESULTADO_INCIERTO)
        self.assertEqual(ctx.exception.operacion_id, op)
        con = confirmado(c, ambito="b")
        c.registrar_presentacion(con, False)
        c.registrar_recursos(con, ci.RECURSOS_NO_VERIFICADOS)
        self.assertEqual(c.intento(con).causa_bloqueo, ci.CAUSA_PRESENTACION_FALLIDA)

    def test_20_rechaza_transiciones_contradictorias(self):
        c = nuevo()
        op = c.iniciar_accion(TIPO, "a").operacion_id
        with self.assertRaises(ci.TransicionIntentoInvalidaError):
            c.registrar_confirmacion(op, 1)
        with self.assertRaises(ci.TransicionIntentoInvalidaError):
            c.registrar_presentacion(op, True)
        with self.assertRaises(ci.TransicionIntentoInvalidaError):
            c.registrar_entrega_confirmada(op)
        c.iniciar_ejecucion(op)
        with self.assertRaises(ci.TransicionIntentoInvalidaError):
            c.iniciar_ejecucion(op)
        c.registrar_confirmacion(op, 1)
        with self.assertRaises(ci.TransicionIntentoInvalidaError):
            c.registrar_veredicto(op, ci.VeredictoIntento(ci.REVERTIDO_VERIFICADO))
        with self.assertRaises(ci.TransicionIntentoInvalidaError):
            c.registrar_entrega_confirmada(op)
        c.registrar_presentacion(op, True)
        with self.assertRaises(ci.TransicionIntentoInvalidaError):
            c.registrar_presentacion(op, False)
        c.registrar_entrega_confirmada(op)
        with self.assertRaises(ci.TransicionIntentoInvalidaError):
            c.registrar_entrega_incierta(op)
        with self.assertRaises(ci.IntentoComercialError):
            c.iniciar_ejecucion("0" * 32)
        with self.assertRaises(ValueError):
            c.registrar_recursos(op, ci.RECURSOS_NO_EVALUADOS)
        c.registrar_recursos(op, ci.RECURSOS_VERIFICADOS)
        with self.assertRaises(ci.TransicionIntentoInvalidaError):
            c.registrar_recursos(op, ci.RECURSOS_NO_VERIFICADOS)

    def test_21_interrupcion_base_exception(self):
        c = nuevo()
        op = c.iniciar_accion(TIPO, "a").operacion_id
        original = Interrupcion("corte")

        def llamada(persistencia):
            raise original

        with self.assertRaises(Interrupcion) as ctx:
            c.ejecutar(op, llamada)
        self.assertIs(ctx.exception, original)
        snapshot = c.intento(op)
        self.assertEqual(snapshot.estado, ci.INCIERTO)
        self.assertEqual(snapshot.causa_bloqueo, ci.CAUSA_RESULTADO_INCIERTO)
        self.assertEqual(snapshot.error_tipo, "Interrupcion")
        with self.assertRaises(ci.IntentoBloqueadoError):
            c.iniciar_accion(TIPO, "a")

        # Un clasificador que falla no oculta la excepción original y bloquea de forma conservadora.
        otro = c.iniciar_accion(TIPO, "b").operacion_id

        def clasificar(error):
            raise RuntimeError("fallo del clasificador")

        with self.assertRaises(ValueError):
            c.ejecutar(otro, lambda p: (_ for _ in ()).throw(ValueError("x")), clasificar=clasificar)
        self.assertEqual(c.intento(otro).estado, ci.INCIERTO)

    def test_21b_clasificador_confirmado_conserva_resultado(self):
        c = nuevo()
        op = c.iniciar_accion(TIPO, "a").operacion_id

        def llamada(persistencia):
            raise ValueError("confirmado pero no entregado")

        def clasificar(error):
            return ci.VeredictoIntento(
                ci.CONFIRMADO, ci.RECURSOS_VERIFICADOS, {"ids": [5]}, True)

        with self.assertRaises(ValueError):
            c.ejecutar(op, llamada, clasificar=clasificar)
        self.assertEqual(c.intento(op).estado, ci.CONFIRMADO)
        self.assertEqual(c.resultado_confirmado(op), {"ids": [5]})
        self.assertFalse(c.intento(op).resuelto)

    def test_22_no_retiene_referencias_mutables_ni_recursos(self):
        c = nuevo()
        op = c.iniciar_accion(TIPO, "a", {"k": [1]}).operacion_id
        resultado = {"generados": [1, 2]}

        def llamada(persistencia):
            raise RuntimeError("fallo con traza")

        with self.assertRaises(RuntimeError):
            c.ejecutar(op, llamada)
        interno = c._por_id[op]
        for nombre in interno.__slots__:
            valor = getattr(interno, nombre)
            self.assertNotIsInstance(valor, (BaseException, list, dict, set))
            self.assertFalse(hasattr(valor, "__traceback__"))
        self.assertEqual(interno.error_tipo, "RuntimeError")

        otro = c.iniciar_accion(TIPO, "b").operacion_id
        c.iniciar_ejecucion(otro)
        c.registrar_confirmacion(otro, resultado)
        resultado["generados"].append(99)
        copia = c.resultado_confirmado(otro)
        self.assertEqual(copia, {"generados": [1, 2]})
        copia["generados"].append(7)
        self.assertEqual(c.resultado_confirmado(otro), {"generados": [1, 2]})
        self.assertIsNot(c._por_id[otro].resultado, resultado)

        class NoCopiable:
            def __deepcopy__(self, memo):
                raise TypeError("no copiable")

        tercero = c.iniciar_accion(TIPO, "c").operacion_id
        c.iniciar_ejecucion(tercero)
        c.registrar_confirmacion(tercero, NoCopiable())
        self.assertEqual(c.intento(tercero).estado, ci.CONFIRMADO)
        self.assertFalse(c.intento(tercero).resuelto)
        self.assertFalse(c.intento(tercero).resultado_disponible)
        self.assertIsNone(c._por_id[tercero].resultado)

    def test_23_ausencia_de_activacion_automatica(self):
        modulo = RAIZ / "services" / "coordinador_intentos_comerciales.py"
        arbol = ast.parse(modulo.read_text(encoding="utf-8"))
        importados = set()
        for nodo in ast.walk(arbol):
            if isinstance(nodo, ast.Import):
                importados.update(a.name.split(".")[0] for a in nodo.names)
            elif isinstance(nodo, ast.ImportFrom):
                importados.add((nodo.module or "").split(".")[0])
        self.assertTrue(importados.isdisjoint(
            {"sqlite3", "tkinter", "customtkinter", "reportlab", "views", "database"}))
        for nodo in arbol.body:
            if isinstance(nodo, (ast.Assign, ast.AnnAssign)):
                valor = nodo.value
                self.assertNotIsInstance(valor, (ast.List, ast.Dict, ast.Set, ast.Call), ast.dump(nodo)[:80])
        self.assertFalse(any(
            isinstance(v, Coordinador) for v in vars(ci).values()))
        consumidores = []
        for carpeta in ("services", "views"):
            for archivo in (RAIZ / carpeta).glob("*.py"):
                if archivo.name != modulo.name and "coordinador_intentos_comerciales" in archivo.read_text(
                        encoding="utf-8", errors="replace"):
                    consumidores.append(archivo.name)
        self.assertEqual(consumidores, [])
        principal = (RAIZ / "main.py").read_text(encoding="utf-8", errors="replace")
        self.assertIn("ACTUALIZACION_ESTADOS_HABILITADA = False", principal)
        self.assertNotIn("coordinador_intentos_comerciales", principal)
        self.assertIs(ci.PersistenciaOperacion, oc.PersistenciaOperacion)
        self.assertIs(ci.IntencionRecuperadaError, oc.IntencionRecuperadaError)

    def test_origen_solo_en_compensacion(self):
        c = nuevo()
        origen = "a" * 32
        with self.assertRaises(oc.OrigenCompensacionError):
            c.iniciar_accion(TIPO, "a", origen_operacion_id=origen)
        self.assertIsNone(c.intento_del_ambito("a"))
        intento = c.iniciar_accion(oc.TIPO_RESUMEN_COMPENSACION, "a", origen_operacion_id=origen)
        self.assertEqual(c.persistencia(intento.operacion_id).origen_operacion_id, origen)
        with self.assertRaises(oc.IdentidadInvalidaError):
            c.iniciar_accion("TIPO_INEXISTENTE", "z")


class RefuerzoTest(unittest.TestCase):
    """Correcciones H1-H4 (B.2 refuerzo final)."""

    @staticmethod
    def en_hilo(funcion, espera=5):
        salida = {}

        def objetivo():
            try:
                salida["valor"] = funcion()
            except BaseException as error:
                salida["error"] = error

        hilo = threading.Thread(target=objetivo, daemon=True)
        hilo.start()
        hilo.join(espera)
        if hilo.is_alive():
            raise AssertionError("El hilo no terminó dentro del plazo.")
        return salida

    @staticmethod
    def iniciado(c, ambito="a"):
        op = c.iniciar_accion(TIPO, ambito, {"a": 1}).operacion_id
        c.iniciar_ejecucion(op)
        return op

    def completar_sin_recursos(self, c, op):
        c.registrar_presentacion(op, True)
        return c.registrar_entrega_confirmada(op)

    # --- H1 ---------------------------------------------------------------------------

    def test_r01_reversion_con_recursos_no_evaluados_no_libera(self):
        c = nuevo()
        op = self.iniciado(c)
        s = c.registrar_veredicto(op, ci.VeredictoIntento(ci.REVERTIDO_VERIFICADO))
        self.assertEqual(s.recursos, ci.RECURSOS_NO_EVALUADOS)
        self.assertFalse(s.resuelto)
        with self.assertRaises(ci.IntentoBloqueadoError):
            c.iniciar_accion(TIPO, "a")
        self.assertTrue(c.registrar_recursos(op, ci.RECURSOS_NO_APLICA).resuelto)
        self.assertIsNotNone(c.iniciar_accion(TIPO, "a"))

    def test_r02_confirmacion_entregada_con_recursos_no_evaluados_no_libera(self):
        c = nuevo()
        op = self.iniciado(c)
        c.registrar_confirmacion(op, {"ok": 1})
        s = self.completar_sin_recursos(c, op)
        self.assertEqual(s.entrega, ci.ENTREGA_CONFIRMADA)
        self.assertEqual(s.recursos, ci.RECURSOS_NO_EVALUADOS)
        self.assertFalse(s.resuelto)
        with self.assertRaises(ci.IntentoBloqueadoError):
            c.iniciar_accion(TIPO, "a")
        self.assertEqual(len(c.intentos_no_resueltos()), 1)

    def test_r03_rechazo_previo_con_recursos_no_verificados_no_libera(self):
        c = nuevo()
        op = self.iniciado(c)
        s = c.registrar_veredicto(op, ci.VeredictoIntento(
            ci.RECHAZADO_PREVIO, ci.RECURSOS_NO_VERIFICADOS))
        self.assertFalse(s.resuelto)
        self.assertEqual(s.causa_bloqueo, ci.CAUSA_RECURSOS_NO_VERIFICADOS)
        with self.assertRaises(ci.IntentoBloqueadoError):
            c.iniciar_accion(TIPO, "a")
        with self.assertRaises(ci.TransicionIntentoInvalidaError):
            c.registrar_recursos(op, ci.RECURSOS_NO_APLICA)
        self.assertEqual(len(c.intentos_no_resueltos()), 1)

    def test_r04_no_aplica_explicito_permite_resolucion(self):
        c = nuevo()
        op = self.iniciado(c)
        self.assertTrue(c.registrar_veredicto(op, ci.VeredictoIntento(
            ci.RECHAZADO_PREVIO, ci.RECURSOS_NO_APLICA)).resuelto)
        self.assertTrue(ciclo_completo(c, "a").resuelto)
        otro = self.iniciado(c, "b")
        with self.assertRaises(RuntimeError):
            c.ejecutar(otro, lambda p: (_ for _ in ()).throw(RuntimeError("x")))
        self.assertEqual(c.intento(otro).recursos, ci.RECURSOS_NO_EVALUADOS)

    def test_r05_verificados_permite_resolucion(self):
        c = nuevo()
        op = self.iniciado(c)
        c.registrar_veredicto(op, ci.VeredictoIntento(ci.REVERTIDO_VERIFICADO))
        self.assertTrue(c.registrar_recursos(op, ci.RECURSOS_VERIFICADOS).resuelto)
        con = self.iniciado(c, "b")
        c.registrar_confirmacion(con, None, recursos=ci.RECURSOS_VERIFICADOS)
        self.assertTrue(self.completar_sin_recursos(c, con).resuelto)
        self.assertEqual(c.intentos_no_resueltos(), ())

    def test_r06_transiciones_contradictorias_de_recursos(self):
        c = nuevo()
        op = self.iniciado(c)
        with self.assertRaises(ci.TransicionIntentoInvalidaError):
            c.registrar_recursos(op, ci.RECURSOS_NO_APLICA)
        with self.assertRaises(ValueError):
            c.registrar_recursos(op, ci.RECURSOS_NO_EVALUADOS)
        with self.assertRaises(ValueError):
            c.registrar_recursos(op, "OTRO")
        with self.assertRaises(ValueError):
            ci.VeredictoIntento(ci.REVERTIDO_VERIFICADO, resultado_disponible=True)
        c.registrar_veredicto(op, ci.VeredictoIntento(ci.INCIERTO, ci.RECURSOS_NO_VERIFICADOS))
        with self.assertRaises(ci.TransicionIntentoInvalidaError):
            c.registrar_recursos(op, ci.RECURSOS_NO_APLICA)
        self.assertEqual(c.intento(op).recursos, ci.RECURSOS_NO_VERIFICADOS)

    def test_r07_intento_resuelto_no_admite_modificaciones_tardias(self):
        c = nuevo()
        op = ciclo_completo(c).operacion_id
        llamadas = (
            lambda: c.iniciar_ejecucion(op),
            lambda: c.registrar_confirmacion(op, 1),
            lambda: c.registrar_veredicto(op, ci.VeredictoIntento(ci.INCIERTO)),
            lambda: c.registrar_presentacion(op, False),
            lambda: c.registrar_entrega_incierta(op),
            lambda: c.registrar_recursos(op, ci.RECURSOS_NO_VERIFICADOS),
        )
        for llamada in llamadas:
            with self.assertRaises(ci.TransicionIntentoInvalidaError):
                llamada()
        s = c.intento(op)
        self.assertTrue(s.resuelto)
        self.assertEqual((s.entrega, s.recursos, s.presentacion),
                         (ci.ENTREGA_CONFIRMADA, ci.RECURSOS_NO_APLICA, ci.PRESENTACION_COMPLETADA))

    def test_r08_intento_anterior_no_afecta_reserva_posterior(self):
        c = nuevo()
        anterior = ciclo_completo(c, "a").operacion_id
        posterior = c.iniciar_accion(TIPO, "a").operacion_id
        for llamada in (
            lambda: c.registrar_recursos(anterior, ci.RECURSOS_NO_VERIFICADOS),
            lambda: c.registrar_presentacion(anterior, False),
            lambda: c.registrar_entrega_incierta(anterior),
        ):
            with self.assertRaises(ci.TransicionIntentoInvalidaError):
                llamada()
        self.assertEqual(c.intento_del_ambito("a").operacion_id, posterior)
        self.assertEqual(c.intento(posterior).estado, ci.RESERVADO)
        with self.assertRaises(ci.IntentoEnCursoError) as ctx:
            c.iniciar_accion(TIPO, "a")
        self.assertEqual(ctx.exception.operacion_id, posterior)

    # --- H2 ---------------------------------------------------------------------------

    def test_r09_resultado_none_legitimo_diferenciado_de_ausente(self):
        c = nuevo()
        con_none = self.iniciado(c, "a")
        c.registrar_confirmacion(con_none, None)
        self.assertEqual(c.intento(con_none).resultado_estado, ci.RESULTADO_CONSERVADO)
        self.assertIsNone(c.resultado_confirmado(con_none))
        ausente = self.iniciado(c, "b")
        c.registrar_veredicto(ausente, ci.VeredictoIntento(ci.CONFIRMADO))
        self.assertEqual(c.intento(ausente).resultado_estado, ci.RESULTADO_NO_APORTADO)
        with self.assertRaises(ci.ResultadoNoDisponibleError):
            c.resultado_confirmado(ausente)

    def test_r10_resultado_incompatible_diferenciado_de_ausente(self):
        c = nuevo()
        op = self.iniciado(c)
        c.registrar_confirmacion(op, object())
        s = c.intento(op)
        self.assertEqual(s.resultado_estado, ci.RESULTADO_NO_CONSERVADO)
        self.assertNotEqual(s.resultado_estado, ci.RESULTADO_NO_APORTADO)
        self.assertFalse(s.resultado_disponible)
        self.assertEqual(s.causa_bloqueo, ci.CAUSA_RESULTADO_NO_CONSERVADO)

    def test_r11_deepcopy_que_devuelve_self_es_rechazado_sin_ejecutarse(self):
        llamadas = []

        class Malicioso:
            def __deepcopy__(self, memo):
                llamadas.append("deepcopy")
                return self

            def __copy__(self):
                llamadas.append("copy")
                return self

            def __reduce__(self):
                llamadas.append("reduce")
                return (Malicioso, ())

            def __reduce_ex__(self, protocolo):
                llamadas.append("reduce_ex")
                return (Malicioso, ())

        c = nuevo()
        for indice, valor in enumerate((Malicioso(), {"x": [Malicioso()]})):
            op = self.iniciado(c, f"a{indice}")
            c.registrar_confirmacion(op, valor)
            self.assertEqual(c.intento(op).resultado_estado, ci.RESULTADO_NO_CONSERVADO)
            self.assertIsNone(c._por_id[op].resultado)
        self.assertEqual(llamadas, [])

    def test_r12_deepcopy_reentrante_rechazado_sin_bloqueo_mutuo(self):
        c = nuevo()
        op = self.iniciado(c)

        class Reentrante:
            def __deepcopy__(self, memo):
                c.intento(op)
                return self

        salida = self.en_hilo(lambda: c.registrar_confirmacion(op, Reentrante()))
        self.assertNotIn("error", salida)
        self.assertEqual(c.intento(op).resultado_estado, ci.RESULTADO_NO_CONSERVADO)

    def test_r13_referencias_externas_directas_y_anidadas_rechazadas(self):
        ajenos = (
            object(), SimpleNamespace(a=1), lambda: 1, len, int, RAIZ, threading.Lock(), ci,
            {1, 2}, b"x", {1: "clave no texto"}, float("nan"), float("inf"),
            [1, [2, {"k": (3, object())}]], {"a": {"b": [lambda: 0]}}, (1, SimpleNamespace()),
        )

        class Lista(list):
            pass

        class Dic(dict):
            pass

        ajenos += (Lista([1]), Dic(a=1), [Lista()])
        for indice, valor in enumerate(ajenos):
            with self.subTest(indice=indice):
                with self.assertRaises(ci.ResultadoIncompatibleError):
                    ci._conservar(valor)
                c = nuevo()
                op = self.iniciado(c)
                c.registrar_confirmacion(op, valor)
                self.assertEqual(c.intento(op).resultado_estado, ci.RESULTADO_NO_CONSERVADO)

    def test_r14_estructuras_ciclicas_o_incompatibles_rechazadas(self):
        lista = []
        lista.append(lista)
        dic = {}
        dic["yo"] = [dic]
        profunda = []
        cursor = profunda
        for _ in range(200):
            nuevo_nivel = []
            cursor.append(nuevo_nivel)
            cursor = nuevo_nivel
        for valor in (lista, dic, profunda):
            with self.assertRaises(ci.ResultadoIncompatibleError):
                ci._conservar(valor)
        compartida = [1, 2]
        copia = ci._conservar({"a": compartida, "b": compartida})
        self.assertEqual(copia, {"a": [1, 2], "b": [1, 2]})
        self.assertIsNot(copia["a"], compartida)
        self.assertIsNot(copia["a"], copia["b"])

    def test_r15_confirmacion_conservada_ante_fallo_de_representacion(self):
        c = nuevo()
        op = self.iniciado(c)
        s = c.registrar_confirmacion(op, object(), recursos=ci.RECURSOS_VERIFICADOS)
        self.assertEqual(s.estado, ci.CONFIRMADO)
        self.assertEqual(c.registrar_presentacion(op, True).estado, ci.CONFIRMADO)
        self.assertEqual(c.registrar_entrega_confirmada(op).estado, ci.CONFIRMADO)
        self.assertEqual(c.intento(op).causa_bloqueo, ci.CAUSA_RESULTADO_NO_CONSERVADO)

    def test_r16_resultado_no_disponible_no_se_entrega_como_none(self):
        c = nuevo()
        op = self.iniciado(c)
        c.registrar_confirmacion(op, lambda: 1)
        with self.assertRaises(ci.ResultadoNoDisponibleError):
            c.resultado_confirmado(op)
        otro = c.iniciar_accion(TIPO, "b").operacion_id
        with self.assertRaises(ci.ResultadoNoDisponibleError):
            c.resultado_confirmado(otro)

    def test_r17_resultado_perdido_no_permite_resolucion_silenciosa(self):
        c = nuevo()
        op = self.iniciado(c)
        c.registrar_confirmacion(op, object(), recursos=ci.RECURSOS_NO_APLICA)
        s = self.completar_sin_recursos(c, op)
        self.assertEqual((s.presentacion, s.entrega, s.recursos),
                         (ci.PRESENTACION_COMPLETADA, ci.ENTREGA_CONFIRMADA, ci.RECURSOS_NO_APLICA))
        self.assertFalse(s.resuelto)
        self.assertEqual(len(c.intentos_no_resueltos()), 1)
        with self.assertRaises(ci.IntentoBloqueadoError):
            c.iniciar_accion(TIPO, "a")

    def test_r18_consultas_independientes_y_tipos_preservados(self):
        c = nuevo()
        op = self.iniciado(c)
        original = {"t": (1, 2.5), "l": [True, None, "x"], "n": {"d": []}, "i": 0}
        c.registrar_confirmacion(op, original)
        original["l"].append("posterior")
        a, b = c.resultado_confirmado(op), c.resultado_confirmado(op)
        self.assertEqual(a, {"t": (1, 2.5), "l": [True, None, "x"], "n": {"d": []}, "i": 0})
        self.assertIsNot(a, b)
        self.assertIs(type(a["t"]), tuple)
        self.assertIs(type(a["l"][0]), bool)
        a["l"].append(1)
        a["n"]["d"].append(1)
        self.assertEqual(b["l"], [True, None, "x"])
        self.assertEqual(c.resultado_confirmado(op)["n"], {"d": []})

    def test_r19_base_exception_conserva_la_confirmacion_conocida(self):
        c = nuevo()
        op = self.iniciado(c)
        with mock.patch.object(ci, "_conservar", side_effect=Interrupcion("corte")):
            with self.assertRaises(Interrupcion):
                c.registrar_confirmacion(op, {"a": 1})
        s = c.intento(op)
        self.assertEqual(s.estado, ci.CONFIRMADO)
        self.assertEqual(s.resultado_estado, ci.RESULTADO_NO_CONSERVADO)
        self.assertFalse(s.resuelto)
        otro = c.iniciar_accion(TIPO, "b").operacion_id
        with mock.patch.object(ci, "_conservar", side_effect=Interrupcion("corte")):
            with self.assertRaises(Interrupcion):
                c.ejecutar(otro, lambda p: {"ok": 1})
        self.assertEqual(c.intento(otro).estado, ci.CONFIRMADO)
        with self.assertRaises(ci.IntentoBloqueadoError):
            c.iniciar_accion(TIPO, "b")

    # --- H3 ---------------------------------------------------------------------------

    def test_r20_identidad_duplicada_sin_alterar_el_intento_anterior(self):
        c = Coordinador(generar_id=lambda: "a" * 32)
        original = c.iniciar_accion(TIPO, "a", {"x": 1})
        with self.assertRaises(ci.IntentoComercialError):
            c.iniciar_accion(TIPO, "b", {"x": 2})
        self.assertIsNone(c.intento_del_ambito("b"))
        self.assertEqual(c.intento(original.operacion_id), original)
        self.assertEqual(c.intento_del_ambito("a").operacion_id, original.operacion_id)

    def test_r21_identidad_invalida(self):
        for invalido in ("xyz", "A" * 32, 5, None, "a" * 31):
            c = Coordinador(generar_id=lambda v=invalido: v)
            with self.assertRaises(oc.IdentidadInvalidaError):
                c.iniciar_accion(TIPO, "a")
            self.assertIsNone(c.intento_del_ambito("a"))
            self.assertEqual(c.intentos_no_resueltos(), ())

    def test_r22_fallo_del_generador_por_base_exception(self):
        estado = {"falla": False}
        base = Generador()

        def generador():
            if estado["falla"]:
                raise Interrupcion("corte")
            return base()

        c = Coordinador(generar_id=generador)
        existente = c.iniciar_accion(TIPO, "otro")
        estado["falla"] = True
        with self.assertRaises(Interrupcion):
            c.iniciar_accion(TIPO, "a")
        self.assertIsNone(c.intento_del_ambito("a"))
        self.assertEqual(c.intento_del_ambito("otro").operacion_id, existente.operacion_id)
        estado["falla"] = False
        self.assertIsNotNone(c.iniciar_accion(TIPO, "a"))

    # --- H4 ---------------------------------------------------------------------------

    def test_r23_competencia_real_entre_hilos_por_una_reserva(self):
        dentro, soltar = threading.Event(), threading.Event()

        def bloquear():
            dentro.set()
            if not soltar.wait(5):
                raise AssertionError("no se liberó el generador")

        generador = Generador(bloquear)
        c = nuevo(generador)
        resultados = {}
        a = threading.Thread(
            target=lambda: resultados.setdefault("a", self.en_hilo(lambda: c.iniciar_accion(TIPO, "x"))),
            daemon=True)
        try:
            a.start()
            self.assertTrue(dentro.wait(5))
            segundo = self.en_hilo(lambda: c.iniciar_accion(TIPO, "x"))
            self.assertIsInstance(segundo["error"], ci.IntentoEnCursoError)
            self.assertEqual(generador.llamadas, 1)
            self.assertIsNone(segundo["error"].operacion_id)
        finally:
            soltar.set()
            a.join(5)
        self.assertFalse(a.is_alive())
        primero = resultados["a"]["valor"]
        self.assertEqual(generador.llamadas, 1)
        self.assertEqual(c.intento_del_ambito("x").operacion_id, primero.operacion_id)
        self.assertEqual(c.intento(primero.operacion_id).estado, ci.RESERVADO)

    def test_r24_concurrencia_con_presentacion_y_entrega_pendientes(self):
        c = nuevo()
        op = self.iniciado(c)
        c.registrar_confirmacion(op, {"ok": 1}, recursos=ci.RECURSOS_VERIFICADOS)
        intentos = []
        for paso in ("confirmado", "presentado"):
            invocaciones = Generador()
            c._generar_id = invocaciones
            salida = self.en_hilo(lambda: c.iniciar_accion(TIPO, "a"))
            self.assertIsInstance(salida["error"], ci.IntentoBloqueadoError, paso)
            self.assertEqual(invocaciones.llamadas, 0)
            intentos.append(salida["error"].operacion_id)
            if paso == "confirmado":
                c.registrar_presentacion(op, True)
        self.assertEqual(intentos, [op, op])
        self.assertEqual(c.intento(op).entrega, ci.ENTREGA_NO_REGISTRADA)

    def test_r25_concurrencia_con_recursos_pendientes_de_evaluacion(self):
        c = nuevo()
        op = self.iniciado(c)
        c.registrar_confirmacion(op, 1)
        self.completar_sin_recursos(c, op)
        salida = self.en_hilo(lambda: c.iniciar_accion(TIPO, "a"))
        self.assertIsInstance(salida["error"], ci.IntentoBloqueadoError)
        c.registrar_recursos(op, ci.RECURSOS_VERIFICADOS)
        salida = self.en_hilo(lambda: c.iniciar_accion(TIPO, "a"))
        self.assertNotIn("error", salida)
        self.assertNotEqual(salida["valor"].operacion_id, op)

    def test_r26_nueva_accion_legitima_tras_resolucion_completa(self):
        c = nuevo()
        primero = ciclo_completo(c, "a", {"ids": [1]})
        salida = self.en_hilo(lambda: c.iniciar_accion(TIPO, "a", {"ids": [1]}))
        self.assertNotIn("error", salida)
        self.assertNotEqual(salida["valor"].operacion_id, primero.operacion_id)
        self.assertEqual(salida["valor"].parametros, primero.parametros)
        self.assertEqual(c.intento(primero.operacion_id).estado, ci.CONFIRMADO)


if __name__ == "__main__":
    unittest.main()
