"""
Núcleo de la simulación del lazo de sincronización temporal de GGPO.

Contiene el modelo de los dos clientes, de los dos canales de red y el
motor de simulación por eventos discretos. Lo usa la demostración
interactiva (demo.py).

Cada comportamiento reproduce el del código original de GGPO
(https://github.com/pond3r/ggpo) y de su aplicación de ejemplo VectorWar:
  - timesync.cpp:   promedio de 40 frames y ley de espera.
  - udp_proto.cpp:  estimación del desfase, informe de calidad y RTT.
  - p2p.cpp:        período refractario entre avisos de espera.
  - sync.cpp:       límite de predicción y rollback.
  - vectorwar.cpp:  espera implementada como una pausa de todo el programa.
"""

import heapq
import random
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------
# Constantes de GGPO y de VectorWar
# ---------------------------------------------------------------------------
FPS = 60
T_MS = 1000.0 / FPS            # período de frame nominal (16,67 ms)
VENTANA = 40                   # FRAME_WINDOW_SIZE (timesync.h)
ESPERA_MIN = 3                 # MIN_FRAME_ADVANTAGE (timesync.h): zona muerta
ESPERA_MAX = 9                 # MAX_FRAME_ADVANTAGE (timesync.h): saturación
REFRACTARIO = 240              # RECOMMENDATION_INTERVAL (p2p.cpp)
LIMITE_PREDICCION = 8          # max_prediction_frames (sync.cpp)
RETARDO_INPUT = 2              # FRAME_DELAY (vectorwar.h)
INTERVALO_INFORME_MS = 1000.0  # QUALITY_REPORT_INTERVAL (udp_proto.cpp)

# Bits del input (un bit por botón, como en GGPO)
IZQ, DER, SALTO = 1, 2, 4
INPUTS_BOT = [0, 0, IZQ, DER, SALTO, IZQ | SALTO, DER | SALTO]

# ---------------------------------------------------------------------------
# Lógica del juego: mínima y determinista (solo enteros)
# ---------------------------------------------------------------------------
ANCHO_ARENA = 600
LADO = 40
VEL_X = 6
VEL_SALTO = 16
GRAVEDAD = 2
ESTADO_INICIAL = (120, 0, 0, 440, 0, 0)   # (xA, yA, vyA, xB, yB, vyB)


def _mover(x, y, vy, inp):
    if inp & IZQ:
        x -= VEL_X
    if inp & DER:
        x += VEL_X
    x = max(0, min(ANCHO_ARENA - LADO, x))
    if y == 0 and inp & SALTO:
        vy = VEL_SALTO
    y += vy
    vy -= GRAVEDAD
    if y <= 0:
        y, vy = 0, 0
    return x, y, vy


def paso_juego(estado, input_a, input_b):
    """Calcula el frame siguiente a partir del estado y de los dos inputs."""
    xa, ya, vya, xb, yb, vyb = estado
    xa, ya, vya = _mover(xa, ya, vya, input_a)
    xb, yb, vyb = _mover(xb, yb, vyb, input_b)
    return (xa, ya, vya, xb, yb, vyb)


# ---------------------------------------------------------------------------
# Configuración
# ---------------------------------------------------------------------------
@dataclass
class ConfigCanal:
    latencia_ms: float = 20.0    # latencia base de un sentido
    jitter_ms: float = 0.0       # retardo adicional aleatorio, uniforme en [0, jitter]
    perdida: float = 0.0         # probabilidad de perder cada paquete (0 a 1)


@dataclass
class ConfigCliente:
    deriva_ppm: float = 0.0      # desvío del reloj de la máquina
    bot: bool = True             # True: bot; False: input externo (teclado)
    cambios_por_s: float = 3.0   # frecuencia media de cambio de input del bot
    inicio_ms: float = 0.0       # instante en que el cliente empieza a calcular


@dataclass
class Config:
    canal_ab: ConfigCanal = field(default_factory=ConfigCanal)
    canal_ba: ConfigCanal = field(default_factory=ConfigCanal)
    cliente_a: ConfigCliente = field(default_factory=ConfigCliente)
    cliente_b: ConfigCliente = field(default_factory=ConfigCliente)
    refractario: int = REFRACTARIO   # 0 = variante V1 (sin período refractario)
    sincronizacion: bool = True      # False = ley de control desactivada
    retardo_input: int = RETARDO_INPUT
    semilla: int = 1
    muestreo_ms: float = T_MS        # intervalo de registro de señales


# ---------------------------------------------------------------------------
# Paquetes
# ---------------------------------------------------------------------------
@dataclass
class Paquete:
    tipo: str            # 'inputs', 'informe' o 'respuesta'
    inicio: int = 0      # 'inputs': frame del primer input
    valores: list = None  # 'inputs': inputs no confirmados por el rival
    ack: int = -1        # 'inputs': último input del rival recibido
    ventaja: int = 0     # 'informe': desfase calculado por el emisor (a)
    marca_ms: float = 0  # 'informe' y 'respuesta': marca de tiempo


# ---------------------------------------------------------------------------
# Cliente
# ---------------------------------------------------------------------------
class Cliente:
    """Una máquina con el juego y GGPO."""

    def __init__(self, sim, nombre, cfg, rng_bot):
        self.sim = sim
        self.nombre = nombre
        self.cfg = cfg
        self.rng_bot = rng_bot
        self.rival = None
        self.canal_salida = None
        self.fuente_externa = None   # función sin argumentos que devuelve el input
        D = sim.cfg.retardo_input

        # Estado del juego y del rollback
        self.frame = 0                         # próximo frame a calcular
        self.estados = {0: ESTADO_INICIAL}     # estado al comenzar cada frame
        self.inputs_locales = {f: 0 for f in range(D)}
        self.inputs_remotos = {f: 0 for f in range(D)}
        self.ultimo_remoto = D - 1             # último input del rival recibido
        self.confirmado_por_rival = D - 1      # último input propio que el rival confirmó
        self.usado_remoto = {}                 # input del rival usado en cada frame
        self.input_bot = 0
        self.ultimo_predicho = False           # el último frame se calculó con input predicho

        # Elemento de medición (timesync y udp_proto)
        self.hist_local = [0] * VENTANA        # a_L de los últimos 40 frames
        self.hist_remoto = [0] * VENTANA       # a_R de los últimos 40 frames
        self.ventaja_local = 0                 # a_L instantánea
        self.ventaja_remota = 0                # a_R recibida en el último informe
        self.rtt_ms = 0

        # Elemento de control y de corrección
        self.proximo_aviso = 0                 # _next_recommended_sleep (p2p.cpp)
        self.ocupado_hasta = None              # fin de una espera o de un pico de CPU
        self.motivo_ocupado = None             # 'espera' o 'cpu'
        self.cola_ocupado = []                 # paquetes que llegan mientras está ocupado
        self.bloqueado = False
        self.cpu_pendiente = 0

        # Registro
        self.rollbacks = []        # (t_ms, frames recalculados, frame actual)
        self.esperas = []          # (t_inicio_ms, t_fin_ms, w, d_estimado)
        self.slots_bloqueados = 0
        self.frames_cpu = 0
        self.predicciones_fallidas = 0
        self.ultimo_recalculo = (None, range(0))   # (t_ms, frames recalculados)
        self.fantasma = None       # (t_ms, x, y) posición del rival antes de la corrección

    # -- reloj ------------------------------------------------------------
    def periodo_ms(self):
        """Período de frame en tiempo real, según la deriva del reloj propio."""
        return T_MS / (1.0 + self.cfg.deriva_ppm * 1e-6)

    # -- estado de la máquina de estados ------------------------------------
    @property
    def estado(self):
        if self.ocupado_hasta is not None and self.motivo_ocupado == 'espera':
            return 'esperando'
        if self.ocupado_hasta is not None:
            return 'cpu'
        if self.bloqueado:
            return 'bloqueado'
        if self.sim.cfg.refractario > 0 and self.proximo_aviso > 0 and self.frame <= self.proximo_aviso:
            return 'refractario'
        return 'normal'

    # -- elemento de medición ------------------------------------------------
    def actualizar_ventaja_local(self):
        """a_L = frame estimado del rival - frame local (UdpProto::SetLocalFrameNumber).

        Como en el código original, suma el RTT completo expresado en frames
        (división entera) al último frame recibido del rival.
        """
        frame_remoto = self.ultimo_remoto + int(self.rtt_ms * 60 // 1000)
        self.ventaja_local = frame_remoto - self.frame

    def desfase_medido(self):
        """d̂ = (ā_R - ā_L) / 2, positivo si este cliente va adelantado."""
        prom_local = sum(self.hist_local) / VENTANA
        prom_remoto = sum(self.hist_remoto) / VENTANA
        return (prom_remoto - prom_local) / 2.0

    # -- elemento de control -------------------------------------------------
    def calcular_espera(self):
        """Ley de TimeSync::recommend_frame_wait_duration."""
        prom_local = sum(self.hist_local) / VENTANA
        prom_remoto = sum(self.hist_remoto) / VENTANA
        if prom_local >= prom_remoto:          # condición de signo
            return 0
        w = int((prom_remoto - prom_local) / 2.0 + 0.5)   # redondeo
        if w < ESPERA_MIN:                      # zona muerta
            return 0
        return min(w, ESPERA_MAX)               # saturación

    # -- fuente de inputs -----------------------------------------------------
    def leer_input(self):
        if not self.cfg.bot and self.fuente_externa is not None:
            return self.fuente_externa()
        if self.rng_bot.random() < self.cfg.cambios_por_s / FPS:
            self.input_bot = self.rng_bot.choice(INPUTS_BOT)
        return self.input_bot

    def prediccion(self):
        """GGPO predice que el rival repite su último input recibido."""
        return self.inputs_remotos[self.ultimo_remoto]

    def _inputs_del_frame(self, f, remoto):
        local = self.inputs_locales[f]
        return (local, remoto) if self.nombre == 'A' else (remoto, local)

    # -- eventos ---------------------------------------------------------------
    def en_frame(self, t):
        """Un período de frame del reloj propio."""
        sim = self.sim
        periodo = self.periodo_ms()

        # Fin de una espera o de un pico de CPU: procesa lo que llegó mientras tanto.
        if self.ocupado_hasta is not None:
            self.ocupado_hasta = None
            self.motivo_ocupado = None
            cola, self.cola_ocupado = self.cola_ocupado, []
            for paquete in cola:
                self.procesar(paquete, t)

        # Pico de CPU: el cliente pierde frames completos.
        if self.cpu_pendiente > 0:
            k, self.cpu_pendiente = self.cpu_pendiente, 0
            self.frames_cpu += k
            self.ocupado_hasta = t + k * periodo
            self.motivo_ocupado = 'cpu'
            sim.programar(self.ocupado_hasta, 'frame', self)
            return

        # 1. Elemento de control (con período refractario contado en frames).
        if sim.cfg.sincronizacion and self.frame > self.proximo_aviso:
            w = self.calcular_espera()
            if w > 0:
                self.proximo_aviso = self.frame + sim.cfg.refractario
                self.ocupado_hasta = t + w * periodo
                self.motivo_ocupado = 'espera'
                self.esperas.append((t, self.ocupado_hasta, w, self.desfase_medido()))
                sim.programar(self.ocupado_hasta, 'frame', self)
                return

        # 2. Límite de predicción.
        if self.frame - self.ultimo_remoto >= LIMITE_PREDICCION:
            self.bloqueado = True
            self.slots_bloqueados += 1
            sim.programar(t + periodo, 'frame', self)
            return
        self.bloqueado = False

        # 3. Input local: se asigna al frame actual + D y se envía.
        f_input = self.frame + sim.cfg.retardo_input
        self.inputs_locales[f_input] = self.leer_input()
        inicio = self.confirmado_por_rival + 1
        valores = [self.inputs_locales[f] for f in range(inicio, f_input + 1)]
        sim.enviar(self, Paquete('inputs', inicio=inicio, valores=valores, ack=self.ultimo_remoto))
        # Registro de la medición (TimeSync::advance_frame, llamado al enviar el input).
        self.actualizar_ventaja_local()
        i = f_input % VENTANA
        self.hist_local[i] = self.ventaja_local
        self.hist_remoto[i] = self.ventaja_remota

        # 4. Cálculo del frame con el input real del rival o con la predicción.
        remoto = self.inputs_remotos.get(self.frame, self.prediccion())
        self.usado_remoto[self.frame] = remoto
        self.ultimo_predicho = self.frame > self.ultimo_remoto
        a, b = self._inputs_del_frame(self.frame, remoto)
        self.estados[self.frame + 1] = paso_juego(self.estados[self.frame], a, b)
        self.frame += 1

        if self.frame % 60 == 0:
            self._podar()
        sim.programar(t + periodo, 'frame', self)

    def en_informe(self, t):
        """Informe de calidad, una vez por segundo de reloj propio."""
        if self.ocupado_hasta is not None:
            # Durante una espera, VectorWar no le cede tiempo a GGPO.
            self.sim.programar(self.ocupado_hasta, 'informe', self)
            return
        self.actualizar_ventaja_local()
        ventaja = max(-128, min(127, self.ventaja_local))
        self.sim.enviar(self, Paquete('informe', ventaja=ventaja, marca_ms=t))
        self.sim.programar(t + INTERVALO_INFORME_MS / (1.0 + self.cfg.deriva_ppm * 1e-6), 'informe', self)

    def en_llegada(self, paquete, t):
        if self.ocupado_hasta is not None:
            self.cola_ocupado.append(paquete)
            return
        self.procesar(paquete, t)

    def procesar(self, paquete, t):
        if paquete.tipo == 'inputs':
            self.confirmado_por_rival = max(self.confirmado_por_rival, paquete.ack)
            primer_incorrecto = None
            for j, valor in enumerate(paquete.valores):
                g = paquete.inicio + j
                if g != self.ultimo_remoto + 1:
                    continue
                self.inputs_remotos[g] = valor
                self.ultimo_remoto = g
                if g < self.frame and self.usado_remoto.get(g) != valor and primer_incorrecto is None:
                    primer_incorrecto = g
            if primer_incorrecto is not None:
                self.rollback(primer_incorrecto, t)
        elif paquete.tipo == 'informe':
            self.ventaja_remota = paquete.ventaja
            self.sim.enviar(self, Paquete('respuesta', marca_ms=paquete.marca_ms))
        elif paquete.tipo == 'respuesta':
            self.rtt_ms = t - paquete.marca_ms

    def rollback(self, primero, t):
        """Carga el estado del primer frame incorrecto y recalcula hasta el actual."""
        estado_previo = self.estados[self.frame]
        n = self.frame - primero
        for f in range(primero, self.frame):
            remoto = self.inputs_remotos.get(f, self.prediccion())
            self.usado_remoto[f] = remoto
            a, b = self._inputs_del_frame(f, remoto)
            self.estados[f + 1] = paso_juego(self.estados[f], a, b)
        self.predicciones_fallidas += 1
        self.rollbacks.append((t, n, self.frame))
        self.ultimo_recalculo = (t, range(primero, self.frame))
        self.ultimo_predicho = self.frame - 1 > self.ultimo_remoto
        # Posición del rival que se mostraba antes de la corrección.
        if self.nombre == 'A':
            self.fantasma = (t, estado_previo[3], estado_previo[4])
        else:
            self.fantasma = (t, estado_previo[0], estado_previo[1])

    def _podar(self):
        limite = min(self.ultimo_remoto, self.confirmado_por_rival, self.frame) - 60
        for dic in (self.estados, self.inputs_locales, self.inputs_remotos, self.usado_remoto):
            for f in [f for f in dic if f < limite]:
                del dic[f]

    # -- consultas para la demo -----------------------------------------------
    def estado_actual(self):
        return self.estados[self.frame]

    def frame_predicho(self, f):
        """True si el frame f se calculó con un input predicho del rival."""
        return f > self.ultimo_remoto


# ---------------------------------------------------------------------------
# Simulación por eventos discretos
# ---------------------------------------------------------------------------
class Simulacion:
    def __init__(self, cfg=None):
        self.cfg = cfg or Config()
        self.t = 0.0
        self._cola = []
        self._seq = 0
        semilla = random.Random(self.cfg.semilla)
        self.rng_red = random.Random(semilla.random())
        self.a = Cliente(self, 'A', self.cfg.cliente_a, random.Random(semilla.random()))
        self.b = Cliente(self, 'B', self.cfg.cliente_b, random.Random(semilla.random()))
        self.a.rival, self.b.rival = self.b, self.a
        self.a.canal_salida, self.b.canal_salida = self.cfg.canal_ab, self.cfg.canal_ba
        self.paquetes_perdidos = 0

        # Registro de señales, muestreado a intervalo fijo de tiempo real
        self.reg = {k: [] for k in ('t', 'd', 'dhat_a', 'dhat_b', 'est_a', 'est_b')}

        for c in (self.a, self.b):
            self.programar(c.cfg.inicio_ms, 'frame', c)
            self.programar(c.cfg.inicio_ms, 'informe', c)
        # Las muestras se toman a mitad del período de frame, para no coincidir
        # con los instantes en que los clientes calculan sus frames.
        self.programar(self.cfg.muestreo_ms / 2, 'muestra', None)

    # -- motor -----------------------------------------------------------------
    def programar(self, t, tipo, sujeto, dato=None):
        heapq.heappush(self._cola, (t, self._seq, tipo, sujeto, dato))
        self._seq += 1

    def avanzar_hasta(self, t_fin):
        cola = self._cola
        while cola and cola[0][0] <= t_fin:
            t, _, tipo, sujeto, dato = heapq.heappop(cola)
            self.t = t
            if tipo == 'frame':
                sujeto.en_frame(t)
            elif tipo == 'llegada':
                sujeto.en_llegada(dato, t)
            elif tipo == 'informe':
                sujeto.en_informe(t)
            elif tipo == 'muestra':
                self._muestrear(t)
                self.programar(t + self.cfg.muestreo_ms, 'muestra', None)
        self.t = t_fin

    # -- red ---------------------------------------------------------------------
    def enviar(self, emisor, paquete):
        canal = emisor.canal_salida
        if self.rng_red.random() < canal.perdida:
            self.paquetes_perdidos += 1
            return
        retardo = canal.latencia_ms + self.rng_red.uniform(0.0, canal.jitter_ms)
        self.programar(self.t + retardo, 'llegada', emisor.rival, paquete)

    # -- perturbaciones ------------------------------------------------------------
    def pico_cpu(self, cliente, frames):
        """El cliente pierde 'frames' frames en su próximo período."""
        cliente.cpu_pendiente += frames

    # -- registro ----------------------------------------------------------------
    def desfase_real(self):
        """d = f_A - f_B, calculado desde afuera de los clientes."""
        return self.a.frame - self.b.frame

    def _muestrear(self, t):
        r = self.reg
        r['t'].append(t)
        r['d'].append(self.desfase_real())
        r['dhat_a'].append(self.a.desfase_medido())
        r['dhat_b'].append(self.b.desfase_medido())
        r['est_a'].append(self.a.estado)
        r['est_b'].append(self.b.estado)


def simular(cfg, duracion_s, eventos=None):
    """Corre una simulación completa.

    eventos: lista de (t_s, función(sim)) que se ejecutan en esos instantes,
    por ejemplo para provocar un pico de CPU.
    """
    sim = Simulacion(cfg)
    for t_s, accion in sorted(eventos or [], key=lambda e: e[0]):
        sim.avanzar_hasta(t_s * 1000.0)
        accion(sim)
    sim.avanzar_hasta(duracion_s * 1000.0)
    return sim
