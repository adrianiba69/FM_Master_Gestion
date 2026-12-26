"""Coordinador local de intentos comerciales (etapa 3C.3C.3C.3 - parte B.2).

Módulo aislado: independiente de Tk, SQLite, PDF y ARCA. Todavía no está integrado en ninguna
pantalla ni servicio y no se activa automáticamente. Reutiliza los contratos comunes de
``operaciones_comerciales`` (``PersistenciaOperacion`` y sus excepciones) sin duplicarlos.

Alcance exacto de las garantías
-------------------------------
* Cada ``CoordinadorIntentosComerciales`` es una instancia explícita y compartible. No existe
  singleton ni estado global: dos instancias no comparten reservas ni bloqueos.
* Las reservas y bloqueos son LOCALES a la instancia (un proceso, una instancia). No hay
  exclusión entre procesos ni entre instancias, ni política definitiva entre familias comerciales.
  La exclusión se limita a un ``ambito`` lógico elegido por el consumidor.
* El ``contexto`` es lógico: no es una identidad verificada de base de datos. La identidad
  persistente solo queda establecida por el protocolo T0/T1 de ``operaciones_comerciales``.
* El estado vive en memoria: no sobrevive al cierre del proceso. Este módulo no abre conexiones,
  no invoca ``registrar_entrega``, no reintenta, no recupera y no desbloquea.

Dimensiones diferenciadas de un intento
---------------------------------------
``estado`` (resultado comercial), ``presentacion``, ``entrega`` (persistente, solo modelada
localmente) y ``recursos``. Una operación confirmada nunca pasa a revertida por un fallo posterior.

Resolución y liberación del ámbito
----------------------------------
Un intento solo se resuelve (y solo entonces libera su ámbito) cuando los recursos están
establecidos de forma explícita como VERIFICADOS o NO_APLICA y ninguno es NO_VERIFICADOS:
* REVERTIDO_VERIFICADO: recursos VERIFICADOS o NO_APLICA.
* CONFIRMADO: además, presentación completada, entrega confirmada y resultado conservado.
* RECHAZADO_PREVIO: solo con evidencia explícita (VERIFICADOS o NO_APLICA).
NO_EVALUADOS (recursos todavía no evaluados) nunca resuelve; NO_APLICA es una declaración
explícita del consumidor de que la operación no tiene recursos externos y nunca se infiere de
una excepción. Un intento resuelto no admite más transiciones.

Contrato de resultados conservables
-----------------------------------
El coordinador no ejecuta código del consumidor para conservar un resultado (ni deepcopy, ni
``__reduce__``, ni serialización ejecutable). Acepta solo estructuras construidas con los tipos
EXACTOS None, bool, int, float finito, str, list, tuple y dict con claves str, y las copia
recursivamente preservando el tipo del contenedor. Rechaza subclases, objetos de dominio (por
ejemplo ``Resumen``), filas ``sqlite3.Row``, fechas, Decimal, conjuntos, bytes, funciones, clases,
módulos, objetos Tk, conexiones, cursores, ciclos y estructuras de profundidad o tamaño excesivos.
Los resultados históricos de servicios (identificadores, tuplas de fechas ISO, diccionarios de
``renovados``/``omitidos``/``errores`` y filas de ``_leer_servicio``) son compatibles; los
objetos de dominio de resúmenes exigen que el futuro consumidor aporte una proyección explícita
(diccionario de datos simples). Las referencias compartidas dentro de un resultado se copian como
valores independientes (no se preserva el aliasing). El estado del resultado es una dimensión
propia: NO_APORTADO, CONSERVADO (incluye ``None``) o NO_CONSERVADO. Un resultado perdido nunca
revierte la confirmación comercial ni resuelve el intento; consultarlo lanza
``ResultadoNoDisponibleError``.

Ventanas residuales de interrupción asíncrona
---------------------------------------------
Una ``BaseException`` asincrónica (por ejemplo KeyboardInterrupt) puede llegar entre dos
instrucciones del coordinador. Nunca se libera un intento no resuelto; las tres ventanas
identificadas conservan el bloqueo:
1. Entre el retorno del servicio y el registro de la confirmación en ``ejecutar``: el intento
   queda en EJECUCION_INICIADA y el resultado devuelto por el servicio no se conserva.
2. Después de reservar el ámbito y antes de que el manejador de limpieza concluya (incluida una
   interrupción dentro de la propia limpieza): el ámbito queda reservado por un intento sin
   ``operacion_id``.
3. Después de asignar el ``operacion_id`` y antes de que ``iniciar_accion`` lo entregue: queda
   un intento RESERVADO cuya identidad el llamador no recibió; es consultable mediante
   ``intento_del_ambito``.
"""

import json
import math
import threading
from dataclasses import dataclass
from typing import Callable, Optional

from services import operaciones_comerciales as _oc
from services.operaciones_comerciales import (
    IntencionRecuperadaError,
    OrigenCompensacionError,
    PersistenciaNoDisponibleError,
    PersistenciaOperacion,
)

# Estado comercial del intento.
RESERVADO = "RESERVADO"
EJECUCION_INICIADA = "EJECUCION_INICIADA"
CONFIRMADO = "CONFIRMADO"
REVERTIDO_VERIFICADO = "REVERTIDO_VERIFICADO"
INCIERTO = "INCIERTO"
INTENCION_RECUPERADA = "INTENCION_RECUPERADA"
RECHAZADO_PREVIO = "RECHAZADO_PREVIO"

# Presentación del resultado confirmado al consumidor.
PRESENTACION_NO_INICIADA = "NO_INICIADA"
PRESENTACION_COMPLETADA = "COMPLETADA"
PRESENTACION_FALLIDA = "FALLIDA"

# Entrega persistente (estado local; no se invoca registrar_entrega).
ENTREGA_NO_REGISTRADA = "NO_REGISTRADA"
ENTREGA_CONFIRMADA = "CONFIRMADA"
ENTREGA_INCIERTA = "INCIERTA"

# Liberación de recursos de la operación.
RECURSOS_NO_EVALUADOS = "NO_EVALUADOS"
RECURSOS_VERIFICADOS = "VERIFICADOS"
RECURSOS_NO_VERIFICADOS = "NO_VERIFICADOS"
RECURSOS_NO_APLICA = "NO_APLICA"

# Conservación del resultado confirmado (dimensión propia).
RESULTADO_NO_APORTADO = "NO_APORTADO"
RESULTADO_CONSERVADO = "CONSERVADO"
RESULTADO_NO_CONSERVADO = "NO_CONSERVADO"

CAUSA_RESULTADO_NO_CONSERVADO = "RESULTADO_NO_CONSERVADO"
CAUSA_RESULTADO_INCIERTO = "RESULTADO_INCIERTO"
CAUSA_INTENCION_RECUPERADA = "INTENCION_RECUPERADA"
CAUSA_RECURSOS_NO_VERIFICADOS = "RECURSOS_NO_VERIFICADOS"
CAUSA_PRESENTACION_FALLIDA = "PRESENTACION_FALLIDA"
CAUSA_ENTREGA_INCIERTA = "ENTREGA_INCIERTA"

_VEREDICTOS = (
    CONFIRMADO, REVERTIDO_VERIFICADO, INCIERTO, INTENCION_RECUPERADA, RECHAZADO_PREVIO,
)
_RECURSOS = (
    RECURSOS_NO_EVALUADOS, RECURSOS_VERIFICADOS, RECURSOS_NO_VERIFICADOS, RECURSOS_NO_APLICA,
)
_RECURSOS_SEGUROS = (RECURSOS_VERIFICADOS, RECURSOS_NO_APLICA)

_PROFUNDIDAD_MAXIMA = 64
_NODOS_MAXIMOS = 100_000


class IntentoComercialError(RuntimeError):
    """Base de los errores del coordinador."""


class ResultadoIncompatibleError(IntentoComercialError):
    """El resultado no cumple el contrato de datos conservables del coordinador."""


class IntentoRechazadoError(IntentoComercialError):
    """La acción no se admitió; no se generó identidad ni se alteró ningún intento."""

    def __init__(self, mensaje, ambito, operacion_id=None, estado=None, causa_bloqueo=None):
        super().__init__(mensaje)
        self.ambito = ambito
        self.operacion_id = operacion_id
        self.estado = estado
        self.causa_bloqueo = causa_bloqueo


class IntentoEnCursoError(IntentoRechazadoError):
    """Reentrada o concurrencia: hay un intento reservado o en ejecución en el ámbito."""


class IntentoBloqueadoError(IntentoRechazadoError):
    """El ámbito conserva un intento no resuelto que bloquea nuevas acciones."""


class TransicionIntentoInvalidaError(IntentoComercialError):
    """Transición contradictoria o no autorizada del intento."""


class ResultadoNoDisponibleError(TransicionIntentoInvalidaError):
    """El resultado no fue aportado o no pudo conservarse; nunca se devuelve como None."""


@dataclass(frozen=True)
class VeredictoIntento:
    """Resultado conocido de una ejecución fallida o ambigua, definido por el consumidor."""

    estado: str
    recursos: str = RECURSOS_NO_EVALUADOS
    resultado: object = None
    resultado_disponible: bool = False

    def __post_init__(self):
        if self.estado not in _VEREDICTOS:
            raise ValueError("Veredicto de intento no reconocido.")
        if self.recursos not in _RECURSOS:
            raise ValueError("Estado de recursos no reconocido.")
        if self.resultado_disponible and self.estado != CONFIRMADO:
            raise ValueError("Solo una confirmación comercial puede aportar resultado.")


@dataclass(frozen=True)
class InstantaneaIntento:
    """Vista inmutable de un intento; no expone estructuras mutables internas."""

    operacion_id: str
    tipo: str
    ambito: str
    parametros_canonicos: str
    contexto_canonico: str
    origen_operacion_id: Optional[str]
    estado: str
    presentacion: str
    entrega: str
    recursos: str
    resultado_disponible: bool
    resultado_estado: str
    causa_bloqueo: Optional[str]
    error_tipo: Optional[str]
    resuelto: bool

    @property
    def parametros(self):
        return json.loads(self.parametros_canonicos)

    @property
    def contexto(self):
        return json.loads(self.contexto_canonico)


class _Intento:
    __slots__ = (
        "operacion_id", "tipo", "ambito", "parametros", "contexto", "origen", "estado",
        "presentacion", "entrega", "recursos", "resultado", "resultado_estado",
        "causa_bloqueo", "error_tipo",
    )

    def __init__(self, tipo, ambito, parametros, contexto, origen):
        self.operacion_id = None
        self.tipo = tipo
        self.ambito = ambito
        self.parametros = parametros
        self.contexto = contexto
        self.origen = origen
        self.estado = RESERVADO
        self.presentacion = PRESENTACION_NO_INICIADA
        self.entrega = ENTREGA_NO_REGISTRADA
        self.recursos = RECURSOS_NO_EVALUADOS
        self.resultado = None
        self.resultado_estado = RESULTADO_NO_APORTADO
        self.causa_bloqueo = None
        self.error_tipo = None

    def resuelto(self):
        if self.recursos not in _RECURSOS_SEGUROS:
            return False
        if self.estado in (RECHAZADO_PREVIO, REVERTIDO_VERIFICADO):
            return True
        return (
            self.estado == CONFIRMADO
            and self.presentacion == PRESENTACION_COMPLETADA
            and self.entrega == ENTREGA_CONFIRMADA
            and self.resultado_estado != RESULTADO_NO_CONSERVADO
        )

    def en_curso(self):
        return self.estado in (RESERVADO, EJECUCION_INICIADA)

    def marcar_bloqueo(self, causa):
        if self.causa_bloqueo is None:
            self.causa_bloqueo = causa

    def instantanea(self):
        return InstantaneaIntento(
            operacion_id=self.operacion_id, tipo=self.tipo, ambito=self.ambito,
            parametros_canonicos=self.parametros, contexto_canonico=self.contexto,
            origen_operacion_id=self.origen, estado=self.estado,
            presentacion=self.presentacion, entrega=self.entrega, recursos=self.recursos,
            resultado_disponible=self.resultado_estado == RESULTADO_CONSERVADO,
            resultado_estado=self.resultado_estado,
            causa_bloqueo=self.causa_bloqueo, error_tipo=self.error_tipo,
            resuelto=self.resuelto(),
        )


def _conservar(valor, _profundidad=0, _activos=None, _contador=None):
    """Copia estructural de datos simples sin ejecutar código del consumidor.

    Solo admite los tipos exactos None, bool, int, float finito, str, list, tuple y dict con
    claves str. Lanza ``ResultadoIncompatibleError`` ante cualquier otra cosa, ciclos o
    estructuras excesivas.
    """
    if _activos is None:
        _activos, _contador = set(), [0]
    _contador[0] += 1
    if _contador[0] > _NODOS_MAXIMOS or _profundidad > _PROFUNDIDAD_MAXIMA:
        raise ResultadoIncompatibleError("Resultado demasiado grande o profundo.")
    tipo = type(valor)
    if valor is None or tipo in (bool, int, str):
        return valor
    if tipo is float:
        if not math.isfinite(valor):
            raise ResultadoIncompatibleError("Número no finito.")
        return valor
    if tipo not in (list, tuple, dict):
        raise ResultadoIncompatibleError("Tipo de resultado no admitido: %s." % tipo.__name__)
    marca = id(valor)
    if marca in _activos:
        raise ResultadoIncompatibleError("Estructura cíclica.")
    _activos.add(marca)
    try:
        if tipo is dict:
            copia = {}
            for clave, elemento in list(valor.items()):
                if type(clave) is not str:
                    raise ResultadoIncompatibleError("Las claves deben ser texto.")
                copia[clave] = _conservar(elemento, _profundidad + 1, _activos, _contador)
            return copia
        elementos = [
            _conservar(e, _profundidad + 1, _activos, _contador) for e in list(valor)
        ]
        return elementos if tipo is list else tuple(elementos)
    finally:
        _activos.discard(marca)


class CoordinadorIntentosComerciales:
    """Coordina intentos comerciales de una instancia explícitamente compartida."""

    def __init__(self, *, generar_id: Callable[[], str] = None):
        self._cerrojo = threading.Lock()
        self._generar_id = generar_id or _oc.generar_operacion_id
        self._por_ambito = {}
        self._por_id = {}

    # --- Admisión ---------------------------------------------------------------------

    def iniciar_accion(self, tipo, ambito, parametros=None, contexto=None, origen_operacion_id=None):
        """Valida, reserva el ámbito y solo entonces genera la identidad del intento."""
        _oc.validar_tipo(tipo)
        if type(ambito) is not str or not ambito:
            raise ValueError("El ámbito debe ser un texto no vacío.")
        if origen_operacion_id is not None:
            if tipo != _oc.TIPO_RESUMEN_COMPENSACION:
                raise OrigenCompensacionError(
                    "origen_operacion_id solo corresponde a la compensación de resúmenes."
                )
            _oc.validar_operacion_id(origen_operacion_id)
        intento = _Intento(
            tipo, ambito, _oc.representacion_canonica(parametros),
            _oc.representacion_canonica(contexto), origen_operacion_id,
        )
        with self._cerrojo:
            existente = self._por_ambito.get(ambito)
            if existente is not None:
                self._rechazar(existente, ambito)
            self._por_ambito[ambito] = intento
        try:
            operacion_id = _oc.validar_operacion_id(self._generar_id())
            with self._cerrojo:
                if operacion_id in self._por_id:
                    raise IntentoComercialError("Identidad de operación duplicada.")
                intento.operacion_id = operacion_id
                self._por_id[operacion_id] = intento
                return intento.instantanea()
        except BaseException:
            with self._cerrojo:
                if self._por_ambito.get(ambito) is intento and intento.operacion_id is None:
                    del self._por_ambito[ambito]
            raise

    @staticmethod
    def _rechazar(existente, ambito):
        clase = IntentoEnCursoError if existente.en_curso() else IntentoBloqueadoError
        raise clase(
            "Hay un intento no resuelto en el ámbito.", ambito, existente.operacion_id,
            existente.estado, existente.causa_bloqueo,
        )

    def persistencia(self, operacion_id):
        """Construye la solicitud persistente con copias independientes del contexto."""
        with self._cerrojo:
            intento = self._obtener(operacion_id)
            contexto = json.loads(intento.contexto)
            origen = intento.origen
        return PersistenciaOperacion(operacion_id, contexto, origen)

    # --- Ejecución --------------------------------------------------------------------

    def ejecutar(self, operacion_id, llamada, *, clasificar=None):
        """Invoca ``llamada(PersistenciaOperacion)`` y registra el veredicto.

        Devuelve el resultado original de la llamada. Ante cualquier excepción la registra con
        el criterio conservador y la propaga sin alterarla; no reintenta ni hace fallback.
        """
        persistencia = self.persistencia(operacion_id)
        self.iniciar_ejecucion(operacion_id)
        try:
            resultado = llamada(persistencia)
        except BaseException as error:
            try:
                self._registrar_error(operacion_id, error, clasificar)
            except BaseException:
                pass
            raise
        self.registrar_confirmacion(operacion_id, resultado)
        return resultado

    def _registrar_error(self, operacion_id, error, clasificar):
        veredicto = None
        if isinstance(error, Exception) and clasificar is not None:
            try:
                veredicto = clasificar(error)
            except BaseException:
                veredicto = None
        if not isinstance(veredicto, VeredictoIntento):
            veredicto = self._veredicto_por_defecto(error)
        self._aplicar_veredicto(operacion_id, veredicto, type(error).__name__)

    @staticmethod
    def _veredicto_por_defecto(error):
        if isinstance(error, IntencionRecuperadaError):
            return VeredictoIntento(INTENCION_RECUPERADA)
        if isinstance(error, (PersistenciaNoDisponibleError, OrigenCompensacionError)):
            return VeredictoIntento(RECHAZADO_PREVIO)
        return VeredictoIntento(INCIERTO)

    def iniciar_ejecucion(self, operacion_id):
        with self._cerrojo:
            intento = self._obtener(operacion_id)
            if intento.estado != RESERVADO:
                raise TransicionIntentoInvalidaError("La ejecución solo puede iniciarse una vez.")
            intento.estado = EJECUCION_INICIADA
            return intento.instantanea()

    # --- Veredictos -------------------------------------------------------------------

    def registrar_confirmacion(self, operacion_id, resultado=None, *, recursos=RECURSOS_NO_EVALUADOS):
        """Confirmación comercial conocida; ``None`` o vacío son resultados válidos."""
        return self._aplicar_veredicto(
            operacion_id,
            VeredictoIntento(CONFIRMADO, recursos, resultado, True),
        )

    def registrar_veredicto(self, operacion_id, veredicto, error=None):
        if not isinstance(veredicto, VeredictoIntento):
            raise TypeError("Se requiere un VeredictoIntento.")
        return self._aplicar_veredicto(
            operacion_id, veredicto, type(error).__name__ if error is not None else None
        )

    def _aplicar_veredicto(self, operacion_id, veredicto, error_tipo=None):
        # La conservación del resultado se resuelve fuera del cerrojo y sin código del consumidor.
        resultado, resultado_estado, interrupcion = None, RESULTADO_NO_APORTADO, None
        if veredicto.estado == CONFIRMADO and veredicto.resultado_disponible:
            try:
                resultado = _conservar(veredicto.resultado)
                resultado_estado = RESULTADO_CONSERVADO
            except Exception:
                resultado_estado = RESULTADO_NO_CONSERVADO
            except BaseException as error:
                resultado, resultado_estado, interrupcion = None, RESULTADO_NO_CONSERVADO, error
        with self._cerrojo:
            intento = self._obtener(operacion_id)
            if intento.estado != EJECUCION_INICIADA:
                raise TransicionIntentoInvalidaError(
                    "El veredicto solo se registra sobre una ejecución iniciada."
                )
            intento.resultado = resultado
            intento.resultado_estado = resultado_estado
            if resultado_estado == RESULTADO_NO_CONSERVADO:
                intento.marcar_bloqueo(CAUSA_RESULTADO_NO_CONSERVADO)
            intento.estado = veredicto.estado
            intento.error_tipo = error_tipo
            if veredicto.estado == INCIERTO:
                intento.marcar_bloqueo(CAUSA_RESULTADO_INCIERTO)
            elif veredicto.estado == INTENCION_RECUPERADA:
                intento.marcar_bloqueo(CAUSA_INTENCION_RECUPERADA)
            self._fijar_recursos(intento, veredicto.recursos)
            self._sincronizar_ambito(intento)
            instantanea = intento.instantanea()
        if interrupcion is not None:
            raise interrupcion
        return instantanea

    def registrar_recursos(self, operacion_id, recursos):
        """Registra el estado de recursos una sola vez, sin alterar el resultado comercial."""
        if recursos not in _RECURSOS or recursos == RECURSOS_NO_EVALUADOS:
            raise ValueError("Estado de recursos no reconocido.")
        with self._cerrojo:
            intento = self._obtener(operacion_id)
            self._exigir_no_resuelto(intento)
            if intento.en_curso():
                raise TransicionIntentoInvalidaError(
                    "Los recursos se registran tras un veredicto comercial."
                )
            if intento.recursos != RECURSOS_NO_EVALUADOS:
                raise TransicionIntentoInvalidaError("El estado de recursos ya fue registrado.")
            self._fijar_recursos(intento, recursos)
            self._sincronizar_ambito(intento)
            return intento.instantanea()

    @staticmethod
    def _fijar_recursos(intento, recursos):
        intento.recursos = recursos
        if recursos == RECURSOS_NO_VERIFICADOS:
            intento.marcar_bloqueo(CAUSA_RECURSOS_NO_VERIFICADOS)

    @staticmethod
    def _exigir_no_resuelto(intento):
        if intento.resuelto():
            raise TransicionIntentoInvalidaError("El intento ya está resuelto.")

    # --- Presentación y entrega (solo estado local) ------------------------------------

    def registrar_presentacion(self, operacion_id, completada):
        with self._cerrojo:
            intento = self._obtener(operacion_id)
            self._exigir_no_resuelto(intento)
            if intento.estado != CONFIRMADO:
                raise TransicionIntentoInvalidaError(
                    "Solo se presenta un resultado comercial confirmado."
                )
            if intento.presentacion == PRESENTACION_COMPLETADA:
                raise TransicionIntentoInvalidaError("La presentación ya fue completada.")
            if completada:
                intento.presentacion = PRESENTACION_COMPLETADA
            else:
                intento.presentacion = PRESENTACION_FALLIDA
                intento.marcar_bloqueo(CAUSA_PRESENTACION_FALLIDA)
            self._sincronizar_ambito(intento)
            return intento.instantanea()

    def registrar_entrega_confirmada(self, operacion_id):
        return self._registrar_entrega(operacion_id, ENTREGA_CONFIRMADA)

    def registrar_entrega_incierta(self, operacion_id):
        return self._registrar_entrega(operacion_id, ENTREGA_INCIERTA)

    def _registrar_entrega(self, operacion_id, entrega):
        with self._cerrojo:
            intento = self._obtener(operacion_id)
            self._exigir_no_resuelto(intento)
            if intento.estado != CONFIRMADO or intento.presentacion != PRESENTACION_COMPLETADA:
                raise TransicionIntentoInvalidaError(
                    "La entrega requiere confirmación comercial y presentación completada."
                )
            if intento.entrega != ENTREGA_NO_REGISTRADA:
                raise TransicionIntentoInvalidaError("La entrega ya tiene un estado registrado.")
            intento.entrega = entrega
            if entrega == ENTREGA_INCIERTA:
                intento.marcar_bloqueo(CAUSA_ENTREGA_INCIERTA)
            self._sincronizar_ambito(intento)
            return intento.instantanea()

    # --- Consulta ---------------------------------------------------------------------

    def intento(self, operacion_id):
        with self._cerrojo:
            return self._obtener(operacion_id).instantanea()

    def resultado_confirmado(self, operacion_id):
        """Copia independiente del resultado conservado (``None`` legítimo incluido).

        Lanza ``ResultadoNoDisponibleError`` si no fue aportado o no pudo conservarse.
        """
        with self._cerrojo:
            intento = self._obtener(operacion_id)
            if intento.estado != CONFIRMADO or intento.resultado_estado != RESULTADO_CONSERVADO:
                raise ResultadoNoDisponibleError(
                    "No hay resultado confirmado conservado (%s)." % intento.resultado_estado
                )
            return _conservar(intento.resultado)

    def intento_del_ambito(self, ambito):
        with self._cerrojo:
            existente = self._por_ambito.get(ambito)
            return None if existente is None else existente.instantanea()

    def intentos_no_resueltos(self):
        with self._cerrojo:
            return tuple(
                i.instantanea() for i in self._por_id.values() if not i.resuelto()
            )

    # --- Internos (cerrojo tomado por el llamador) ---------------------------------------

    def _obtener(self, operacion_id):
        intento = self._por_id.get(operacion_id)
        if intento is None:
            raise IntentoComercialError("Intento desconocido para esta instancia.")
        return intento

    def _sincronizar_ambito(self, intento):
        """Libera el ámbito solo cuando el intento está plenamente resuelto."""
        if intento.resuelto() and self._por_ambito.get(intento.ambito) is intento:
            del self._por_ambito[intento.ambito]
