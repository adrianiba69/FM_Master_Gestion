"""Coordinador de actualizacion de estados comerciales de servicios (3D.4C.5D.7B.3A).

Coordina CUANDO recalcular; el calculo lo hace unicamente ``ServicioService.recalcular_estados``
con su conexion propia (el coordinador no acepta ni reenvia conexiones).

``contexto`` es solo un identificador logico (texto) para el propietario: NO selecciona ni verifica
la base que usa ServicioService (que usa su conexion global) y no garantiza aislamiento entre bases.

Ciclo de vida esperado
----------------------
1. El futuro propietario crea una instancia por contexto logico cuando la base ya esta
   inicializada. Importar o instanciar no abre conexiones, no consulta la fecha y no ejecuta nada.
2. ``actualizar_si_corresponde()`` recalcula solo si la fecha local difiere de la fecha vigente;
   ``forzar()`` recalcula siempre. No hay temporizadores ni hilos: el propietario decide la cadencia.
3. Cada llamada devuelve un ``ResultadoActualizacion``; los errores ordinarios se comunican, las
   interrupciones (BaseException) se propagan liberando la sincronizacion.

Estado (solo en memoria; sin tablas ni marcadores SQLite)
---------------------------------------------------------
* ``ultima_fecha_confirmada``: dato historico, ultima fecha cuyo commit se conoce. Nunca se borra
  por errores ni por invalidar(); no implica vigencia.
* ``fecha_vigente``: fecha para la que se considera al dia. Se pierde con invalidar(), con una
  actualizacion forzada fallida, con una confirmacion incierta y con cualquier interrupcion
  (BaseException) durante una operacion: el estado real de la base queda desconocido y no se
  afirma commit ni rollback.
* ``incertidumbre``: si el commit fallo (ConfirmacionIncierta) o fue interrumpido por una
  BaseException (KeyboardInterrupt, SystemExit; marcada por ServicioService y registrada aqui antes
  de propagarla) no se sabe si hubo commit o rollback.
  El coordinador se BLOQUEA durante toda su vida: ni actualizar_si_corresponde() ni forzar()
  recalculan, el cambio de fecha y invalidar() no lo levantan y no hay reintentos ni recuperacion
  automatica. Reiniciar el proceso o crear otra instancia no resuelve la incertidumbre sobre la base.

Propuesta para una etapa posterior (NO implementada): un desbloqueo explicito solo seria valido con
una verificacion que distinga de forma demostrable commit de rollback (una evidencia textual o una
lectura independiente no bastan, p. ej. si el recalculo modifico cero filas), con identificador de
incertidumbre vigente y trazabilidad de quien lo autoriza.

Sincronizacion
--------------
* ``_ejecucion`` (Lock, adquirido sin bloquear) garantiza un unico recalculo simultaneo por
  instancia; la llamada concurrente o reentrante recibe EN_CURSO. Ninguna operacion publica espera
  a ese cerrojo, por lo que invocarlas desde el propio recalculo no puede bloquearse.
* ``_estado`` (Lock, secciones criticas breves, nunca se mantiene durante el proveedor de fecha ni
  el recalculo) protege los campos. invalidar() solo usa ``_estado`` e incrementa ``_generacion``.
  La decision de omitir se toma bajo ``_estado`` DESPUES de obtener la fecha, con la generacion y la
  vigencia actuales; al terminar, la fecha solo se adopta como vigente si la generacion no cambio.
"""

import threading
import traceback
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum

from services.servicio_service import (
    ConfirmacionIncierta, ServicioService, consumir_senal_recalculo, descartar_senal_recalculo)


class EstadoActualizacion(Enum):
    EJECUTADA = "ejecutada"
    OMITIDA_VIGENTE = "omitida_vigente"
    EN_CURSO = "en_curso"
    ERROR = "error"
    INCIERTA = "incierta"
    BLOQUEADA_INCIERTA = "bloqueada_incierta"
    BLOQUEADA_RECURSOS = "bloqueada_recursos"


class ResultadoInvalidoError(TypeError):
    """El recalculo inyectado devolvio algo distinto de un entero >= 0."""


@dataclass(frozen=True)
class Incertidumbre:
    identificador: int
    fecha: date
    ultima_fecha_confirmada_previa: date | None
    error: BaseException


@dataclass(frozen=True)
class BloqueoRecursos:
    """La conexion del recalculo no pudo verificarse como cerrada: no se recalcula mas.

    Distinto de la incertidumbre: aqui el resultado del commit puede ser conocido; lo desconocido es
    si siguen retenidos recursos (conexion o bloqueos SQLite).
    """
    identificador: int
    fecha: date
    error: BaseException | None


@dataclass(frozen=True)
class ResultadoActualizacion:
    estado: EstadoActualizacion
    fecha: date | None = None
    filas_modificadas: int | None = None
    confirmada: bool = False
    error: BaseException | None = None
    rollback: str | None = None  # None, "confirmado" o "no_verificado" (solo fallos previos al commit)
    recursos_sin_liberar: bool = False


def _liberar_trazas(error):
    """Vacia las variables locales de las trazas para no retener conexiones mediante excepciones."""
    visto = set()
    while error is not None and id(error) not in visto:
        visto.add(id(error))
        try:
            traceback.clear_frames(error.__traceback__)
        except Exception:
            pass
        error = error.__cause__ or error.__context__


class ActualizadorEstadosServicios:
    def __init__(self, contexto, *, proveedor_fecha=date.today,
                 recalcular=ServicioService.recalcular_estados):
        if not isinstance(contexto, str) or not contexto.strip():
            raise ValueError("contexto debe ser un texto no vacio que identifique la base.")
        if not callable(proveedor_fecha) or not callable(recalcular):
            raise TypeError("proveedor_fecha y recalcular deben ser invocables.")
        self._contexto = contexto
        self._proveedor_fecha = proveedor_fecha
        self._recalcular = recalcular
        self._ejecucion = threading.Lock()
        self._estado = threading.Lock()
        self._generacion = 0
        self._numero_incertidumbre = 0
        self._numero_bloqueo = 0
        self._bloqueo_recursos = None
        self._ultima_confirmada = None
        self._vigente = None
        self._incertidumbre = None
        self._ultimo_resultado = None

    @property
    def contexto(self):
        return self._contexto

    @property
    def ultima_fecha_confirmada(self):
        """Dato historico: no indica que el estado este al dia."""
        with self._estado:
            return self._ultima_confirmada

    @property
    def fecha_vigente(self):
        with self._estado:
            return self._vigente

    @property
    def incertidumbre(self):
        with self._estado:
            return self._incertidumbre

    @property
    def bloqueo_recursos(self):
        with self._estado:
            return self._bloqueo_recursos

    @property
    def ultimo_resultado(self):
        return self._ultimo_resultado

    def invalidar(self):
        """Pierde la vigencia (p. ej. tras restaurar un backup). No levanta una incertidumbre."""
        with self._estado:
            self._generacion += 1
            self._vigente = None

    def actualizar_si_corresponde(self):
        return self._ejecutar(forzar=False)

    def forzar(self):
        return self._ejecutar(forzar=True)

    def _ejecutar(self, *, forzar):
        if not self._ejecucion.acquire(blocking=False):
            return ResultadoActualizacion(EstadoActualizacion.EN_CURSO)
        try:
            resultado = self._ejecutar_con_exclusion(forzar)
            self._ultimo_resultado = resultado
            return resultado
        except BaseException:
            # Interrupcion: el estado de la base es desconocido; no se afirma commit ni rollback
            # y no se conserva una vigencia que haga omitir una actualizacion posterior.
            with self._estado:
                self._generacion += 1
                self._vigente = None
            raise
        finally:
            self._ejecucion.release()

    def _perder_vigencia_si_forzada(self, forzar):
        if forzar:
            with self._estado:
                self._vigente = None

    def _ejecutar_con_exclusion(self, forzar):
        with self._estado:
            if self._incertidumbre is not None:
                return ResultadoActualizacion(
                    EstadoActualizacion.BLOQUEADA_INCIERTA, self._incertidumbre.fecha,
                    error=self._incertidumbre.error, recursos_sin_liberar=self._bloqueo_recursos is not None)
            if self._bloqueo_recursos is not None:
                return ResultadoActualizacion(
                    EstadoActualizacion.BLOQUEADA_RECURSOS, self._bloqueo_recursos.fecha,
                    error=self._bloqueo_recursos.error, recursos_sin_liberar=True)
        try:
            fecha = self._fecha_actual()
        except Exception as error:
            self._perder_vigencia_si_forzada(forzar)
            return ResultadoActualizacion(EstadoActualizacion.ERROR, error=error)
        # La omision se decide con el estado ACTUAL (una invalidacion durante el proveedor de fecha
        # cuenta). Cualquier fecha distinta, tambien anterior si el reloj retrocede, recalcula.
        with self._estado:
            generacion = self._generacion
            if not forzar and fecha == self._vigente:
                return ResultadoActualizacion(EstadoActualizacion.OMITIDA_VIGENTE, fecha, confirmada=True)
        descartar_senal_recalculo()  # sin senales residuales de operaciones anteriores del hilo
        try:
            filas = self._recalcular(fecha)
            if isinstance(filas, bool) or not isinstance(filas, int) or filas < 0:
                raise ResultadoInvalidoError(f"Resultado de recalculo invalido: {filas!r}")
        except BaseException as error:
            senal = consumir_senal_recalculo()
            _liberar_trazas(error)
            rollback = None if senal is None else senal.rollback
            if senal is not None and senal.recursos_sin_liberar:
                self._registrar_bloqueo_recursos(fecha, error)
            incierta = isinstance(error, ConfirmacionIncierta) or (
                senal is not None and senal.confirmacion_desconocida)
            if incierta:
                # Se registra antes de propagar: una interrupcion durante el commit no deja el
                # coordinador desbloqueado ni afirma commit o rollback.
                self._registrar_incertidumbre(fecha, error)
                if isinstance(error, Exception):
                    return ResultadoActualizacion(
                        EstadoActualizacion.INCIERTA, fecha, error=error, rollback=rollback,
                        recursos_sin_liberar=self._recursos_bloqueados())
                raise
            if not isinstance(error, Exception):
                raise
            self._perder_vigencia_si_forzada(forzar)
            return ResultadoActualizacion(
                EstadoActualizacion.ERROR, fecha, error=error, rollback=rollback,
                recursos_sin_liberar=self._recursos_bloqueados())
        senal = consumir_senal_recalculo()
        if senal is not None and senal.recursos_sin_liberar:
            self._registrar_bloqueo_recursos(fecha, None)
        with self._estado:
            self._ultima_confirmada = fecha
            if generacion == self._generacion:
                self._vigente = fecha
        return ResultadoActualizacion(
            EstadoActualizacion.EJECUTADA, fecha, filas, True, recursos_sin_liberar=self._recursos_bloqueados())

    def _recursos_bloqueados(self):
        with self._estado:
            return self._bloqueo_recursos is not None

    def _registrar_incertidumbre(self, fecha, error):
        with self._estado:
            if self._incertidumbre is None:
                self._numero_incertidumbre += 1
                self._incertidumbre = Incertidumbre(
                    self._numero_incertidumbre, fecha, self._ultima_confirmada, error)
            self._generacion += 1
            self._vigente = None

    def _registrar_bloqueo_recursos(self, fecha, error):
        with self._estado:
            if self._bloqueo_recursos is None:
                self._numero_bloqueo += 1
                self._bloqueo_recursos = BloqueoRecursos(self._numero_bloqueo, fecha, error)

    def _fecha_actual(self):
        valor = self._proveedor_fecha()
        if isinstance(valor, datetime):
            return valor.date()
        if isinstance(valor, date):
            return valor
        raise TypeError("proveedor_fecha debe devolver date o datetime.")
