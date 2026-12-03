"""
Demostración interactiva en tiempo real del rollback y del lazo de
sincronización temporal de GGPO.

Ejecutar con:  python demo.py

Controles:
  A / D / W            jugador A: izquierda / derecha / salto
  Flechas              jugador B: izquierda / derecha / salto
  H                    muestra u oculta la ayuda con todas las teclas
  F1 / F2 / F3         carga un escenario guiado
  0                    vuelve al modo libre
  Enter                al terminar un escenario, continúa en modo manual
  G                    guarda una captura de la pantalla
  1 / 2                alterna bot o teclado para el jugador A / B
  C / V                pico de CPU en el cliente A / B (pierde 6 frames)
  S                    activa o desactiva la sincronización temporal
  R                    activa o desactiva el período refractario (V0 / V1)
  Espacio              pausa
  Retroceso            reinicia la simulación
  Esc                  sale
Los controles deslizables de la derecha se ajustan con el mouse.
"""

import bisect
import math
import sys
from collections import deque

import pygame

from nucleo import (Config, ConfigCanal, ConfigCliente, Simulacion, ANCHO_ARENA, LADO,
                    IZQ, DER, SALTO, REFRACTARIO, ESPERA_MIN, LIMITE_PREDICCION, T_MS)

ANCHO, ALTO = 1280, 800
FONDO = (246, 246, 243)
TINTA = (30, 30, 30)
TENUE = (110, 110, 110)
GRILLA = (215, 215, 210)
AZUL = (40, 110, 200)
ROJO = (200, 60, 50)
AMARILLO = (240, 200, 70)
NARANJA = (235, 130, 40)
GRIS = (175, 175, 170)
VERDE = (60, 150, 80)
COLOR_JUGADOR = {'A': AZUL, 'B': ROJO}

# Escenarios guiados: condiciones fijas, bots en los dos lados y una
# perturbación aplicada en un instante determinado. Con la misma semilla,
# cada escenario se desarrolla siempre igual.
ESCENARIOS = {
    1: dict(
        titulo="Escalón de 6 frames con período refractario (V0)",
        descripcion="Latencia de 40 ms por sentido, sin deriva. A los 5 s, B pierde 6 frames por un pico de CPU y A queda adelantado.",
        latencia_ms=40, jitter_ms=5, deriva_ppm=0, refractario=REFRACTARIO, sincronizacion=True,
        acciones=[(5.0, 'pico_b', "B perdió 6 frames: desfase de 6 frames")], duracion_s=15),
    2: dict(
        titulo="Escalón de 6 frames sin período refractario (V1)",
        descripcion="Las mismas condiciones y la misma perturbación, pero la ley puede actuar en cada frame.",
        latencia_ms=40, jitter_ms=5, deriva_ppm=0, refractario=0, sincronizacion=True,
        acciones=[(5.0, 'pico_b', "B perdió 6 frames: desfase de 6 frames")], duracion_s=15),
    3: dict(
        titulo="Deriva de reloj, sin y con sincronización",
        descripcion="El reloj de A adelanta 10 000 ppm (exagerado). Sincronización desactivada hasta los 20 s; después se activa sola.",
        latencia_ms=40, jitter_ms=5, deriva_ppm=10000, refractario=REFRACTARIO, sincronizacion=False,
        acciones=[(20.0, 'sync_on', "se activó la sincronización")], duracion_s=40),
}

VENTANA_GRAFICO_S = 20.0     # segundos visibles en el gráfico del lazo
FRAMES_FRANJA = 40           # frames visibles en la franja de cada cliente
FRAMES_PICO_CPU = 6


class Deslizador:
    def __init__(self, etiqueta, minimo, maximo, valor, formato, al_cambiar):
        self.etiqueta = etiqueta
        self.minimo, self.maximo = minimo, maximo
        self.valor = valor
        self.formato = formato
        self.al_cambiar = al_cambiar
        self.rect = pygame.Rect(0, 0, 0, 0)
        self.arrastrando = False

    def dibujar(self, pantalla, fuente, x, y, ancho):
        texto = fuente.render(f"{self.etiqueta}: {self.formato.format(self.valor)}", True, TINTA)
        pantalla.blit(texto, (x, y))
        self.rect = pygame.Rect(x, y + 20, ancho, 12)
        pygame.draw.rect(pantalla, GRILLA, self.rect, border_radius=6)
        frac = (self.valor - self.minimo) / (self.maximo - self.minimo)
        cx = int(x + frac * ancho)
        pygame.draw.circle(pantalla, AZUL, (cx, y + 26), 8)

    def manejar(self, evento):
        if evento.type == pygame.MOUSEBUTTONDOWN and evento.button == 1:
            if self.rect.inflate(0, 16).collidepoint(evento.pos):
                self.arrastrando = True
                self._mover(evento.pos[0])
        elif evento.type == pygame.MOUSEBUTTONUP and evento.button == 1:
            self.arrastrando = False
        elif evento.type == pygame.MOUSEMOTION and self.arrastrando:
            self._mover(evento.pos[0])

    def _mover(self, px):
        frac = min(1.0, max(0.0, (px - self.rect.x) / max(1, self.rect.width)))
        self.valor = self.minimo + frac * (self.maximo - self.minimo)
        self.al_cambiar(self.valor)


def _activar_dpi_real():
    """En Windows, evita que el sistema agrande la ventana según la escala de pantalla
    (por ejemplo, al 150 %), que la deja más grande que la pantalla y borrosa."""
    if not sys.platform.startswith('win'):
        return
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _tamano_ventana_inicial():
    """Tamaño de ventana que entra en la pantalla, con la proporción de 1280 x 800.
    Se deja margen para la barra de tareas y la barra de título."""
    try:
        info = pygame.display.Info()
        disp_w, disp_h = info.current_w - 40, info.current_h - 110
    except Exception:
        return ANCHO, ALTO
    if disp_w <= 0 or disp_h <= 0:
        return ANCHO, ALTO
    escala = min(1.0, disp_w / ANCHO, disp_h / ALTO)
    return int(ANCHO * escala), int(ALTO * escala)


class Demo:
    def __init__(self):
        _activar_dpi_real()
        pygame.init()
        pygame.display.set_caption("Rollback y sincronización temporal de GGPO - simulación")
        # Todo se dibuja sobre un lienzo fijo de 1280 x 800, que luego se escala a la
        # ventana. Así la ventana entra en cualquier pantalla y se puede agrandar o achicar.
        self.ventana = pygame.display.set_mode(_tamano_ventana_inicial(), pygame.RESIZABLE)
        self.pantalla = pygame.Surface((ANCHO, ALTO))
        self.vista = (0, 0, 1.0)   # desplazamiento x, desplazamiento y y escala del lienzo en la ventana
        self.reloj = pygame.time.Clock()
        self.f_chica = pygame.font.SysFont("dejavusans,arial,helvetica", 14)
        self.f_media = pygame.font.SysFont("dejavusans,arial,helvetica", 16)
        self.f_grande = pygame.font.SysFont("dejavusans,arial,helvetica", 22, bold=True)
        self.teclas = {'A': 0, 'B': 0}
        self.cfg = Config(
            canal_ab=ConfigCanal(latencia_ms=60, jitter_ms=10, perdida=0.0),
            canal_ba=ConfigCanal(latencia_ms=60, jitter_ms=10, perdida=0.0),
            cliente_a=ConfigCliente(bot=False, cambios_por_s=3.0),
            cliente_b=ConfigCliente(bot=True, cambios_por_s=3.0),
        )
        self._crear_deslizadores()
        self.escenario = None
        self.continuacion = None   # escenario desde el que sigue el modo manual
        self.reiniciar()

    # -- configuración ---------------------------------------------------------
    def _crear_deslizadores(self):
        c = self.cfg

        def fijar(obj, attr, escala=1.0):
            return lambda v: setattr(obj, attr, v * escala)

        def fijar_jitter(v):
            c.canal_ab.jitter_ms = v
            c.canal_ba.jitter_ms = v

        def fijar_perdida(v):
            c.canal_ab.perdida = v / 100.0
            c.canal_ba.perdida = v / 100.0

        self.deslizadores = [
            Deslizador("Latencia A -> B", 0, 150, c.canal_ab.latencia_ms, "{:.0f} ms", fijar(c.canal_ab, 'latencia_ms')),
            Deslizador("Latencia B -> A", 0, 150, c.canal_ba.latencia_ms, "{:.0f} ms", fijar(c.canal_ba, 'latencia_ms')),
            Deslizador("Jitter (ambos sentidos)", 0, 50, c.canal_ab.jitter_ms, "{:.0f} ms", fijar_jitter),
            Deslizador("Pérdida de paquetes", 0, 10, c.canal_ab.perdida * 100, "{:.1f} %", fijar_perdida),
            Deslizador("Deriva de A (exagerada)", -20000, 20000, 0, "{:+.0f} ppm",
                       fijar(c.cliente_a, 'deriva_ppm')),
        ]

    def cargar_escenario(self, n):
        """Fija las condiciones del escenario n y reinicia la simulación."""
        e, c = ESCENARIOS[n], self.cfg
        for canal in (c.canal_ab, c.canal_ba):
            canal.latencia_ms, canal.jitter_ms, canal.perdida = e['latencia_ms'], e['jitter_ms'], 0.0
        c.cliente_a.deriva_ppm, c.cliente_b.deriva_ppm = e['deriva_ppm'], 0.0
        c.cliente_a.bot = c.cliente_b.bot = True
        c.refractario, c.sincronizacion = e['refractario'], e['sincronizacion']
        self._sincronizar_deslizadores()
        self.escenario = n
        self.continuacion = None
        self.reiniciar()

    def modo_libre(self):
        """Vuelve a las condiciones iniciales: A con teclado, B con bot."""
        c = self.cfg
        for canal in (c.canal_ab, c.canal_ba):
            canal.latencia_ms, canal.jitter_ms, canal.perdida = 60.0, 10.0, 0.0
        c.cliente_a.deriva_ppm = c.cliente_b.deriva_ppm = 0.0
        c.cliente_a.bot, c.cliente_b.bot = False, True
        c.refractario, c.sincronizacion = REFRACTARIO, True
        self._sincronizar_deslizadores()
        self.escenario = None
        self.continuacion = None
        self.reiniciar()

    def continuar_manual(self):
        """Sigue la simulación desde donde terminó el escenario, con sus mismas
        condiciones, y pasa el jugador A al teclado. No reinicia nada."""
        self.continuacion = self.escenario
        self.escenario = None
        self.terminado = False
        self.acciones = []
        self.cfg.cliente_a.bot = False

    def _sincronizar_deslizadores(self):
        c = self.cfg
        valores = [c.canal_ab.latencia_ms, c.canal_ba.latencia_ms, c.canal_ab.jitter_ms,
                   c.canal_ab.perdida * 100, c.cliente_a.deriva_ppm]
        for d, v in zip(self.deslizadores, valores):
            d.valor = v

    def reiniciar(self):
        self.sim = Simulacion(self.cfg)
        self.sim.a.fuente_externa = lambda: self.teclas['A']
        self.sim.b.fuente_externa = lambda: self.teclas['B']
        self.pausado = False
        self.ayuda = getattr(self, 'ayuda', False)
        self.avisos = {'A': deque(), 'B': deque()}   # (t_s, texto, color) mostrados en pantalla
        self.marcas_espera = deque()             # (t_s, cliente, w)
        self.vistos = {'A': (0, 0), 'B': (0, 0)}  # (rollbacks, esperas) ya notificados
        self.acciones = list(ESCENARIOS[self.escenario]['acciones']) if self.escenario else []
        self.ultima_accion = None
        self.terminado = False
        self.capturas = getattr(self, 'capturas', 0)

    # -- bucle principal -----------------------------------------------------------
    def ejecutar(self):
        while True:
            for evento in pygame.event.get():
                self._manejar_evento(evento)
            self._leer_teclado()
            dt_ms = self.reloj.tick(60)
            if not self.pausado:
                self.avanzar(min(dt_ms, 100))
                self._actualizar_registro()
            self._dibujar()
            self._presentar()
            pygame.display.flip()

    def _presentar(self):
        """Copia el lienzo a la ventana, escalado sin deformar y centrado."""
        ventana = pygame.display.get_surface()
        vw, vh = ventana.get_size()
        escala = min(vw / ANCHO, vh / ALTO)
        w, h = max(1, int(ANCHO * escala)), max(1, int(ALTO * escala))
        dx, dy = (vw - w) // 2, (vh - h) // 2
        self.vista = (dx, dy, escala)
        ventana.fill(FONDO)
        if (w, h) == (ANCHO, ALTO):
            ventana.blit(self.pantalla, (dx, dy))
        else:
            ventana.blit(pygame.transform.smoothscale(self.pantalla, (w, h)), (dx, dy))

    def _a_lienzo(self, evento):
        """Convierte la posición del mouse de la ventana a coordenadas del lienzo."""
        if evento.type not in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP, pygame.MOUSEMOTION):
            return evento
        dx, dy, escala = self.vista
        x, y = evento.pos
        datos = dict(evento.dict)
        datos['pos'] = (int((x - dx) / escala), int((y - dy) / escala))
        return pygame.event.Event(evento.type, datos)

    def avanzar(self, dt_ms):
        """Avanza la simulación dt_ms, ejecutando las acciones del escenario a su hora exacta.
        Al llegar a la duración del escenario, la simulación se detiene para poder analizarla."""
        t_objetivo = self.sim.t + dt_ms
        if self.escenario:
            fin = ESCENARIOS[self.escenario]['duracion_s'] * 1000.0
            if self.sim.t >= fin:
                self.terminado = True
                return
            t_objetivo = min(t_objetivo, fin)
        while self.acciones and self.acciones[0][0] * 1000.0 <= t_objetivo:
            t_s, accion, texto = self.acciones.pop(0)
            self.sim.avanzar_hasta(t_s * 1000.0)
            if accion == 'pico_b':
                self.sim.pico_cpu(self.sim.b, FRAMES_PICO_CPU)
            elif accion == 'sync_on':
                self.cfg.sincronizacion = True
            self.ultima_accion = (t_s, texto)
        self.sim.avanzar_hasta(t_objetivo)

    def _manejar_evento(self, evento):
        if evento.type == pygame.QUIT:
            pygame.quit()
            sys.exit()
        evento = self._a_lienzo(evento)
        for d in self.deslizadores:
            d.manejar(evento)
        if evento.type != pygame.KEYDOWN:
            return
        k = evento.key
        if k == pygame.K_ESCAPE:
            pygame.quit()
            sys.exit()
        elif k == pygame.K_SPACE:
            self.pausado = not self.pausado
        elif k == pygame.K_BACKSPACE:
            if self.escenario or self.continuacion:
                self.cargar_escenario(self.escenario or self.continuacion)
            else:
                self.reiniciar()
        elif k in (pygame.K_RETURN, pygame.K_KP_ENTER):
            if self.escenario and self.terminado:
                self.continuar_manual()
        elif k in (pygame.K_F1, pygame.K_F2, pygame.K_F3):
            self.cargar_escenario({pygame.K_F1: 1, pygame.K_F2: 2, pygame.K_F3: 3}[k])
        elif k == pygame.K_0:
            self.modo_libre()
        elif k == pygame.K_g:
            self.capturas += 1
            nombre = f"captura_{self.capturas:02d}.png"
            pygame.image.save(self.pantalla, nombre)
            self.ultima_captura = (self.sim.t, nombre)
        elif k == pygame.K_1:
            self.cfg.cliente_a.bot = not self.cfg.cliente_a.bot
        elif k == pygame.K_2:
            self.cfg.cliente_b.bot = not self.cfg.cliente_b.bot
        elif k == pygame.K_c:
            self.sim.pico_cpu(self.sim.a, FRAMES_PICO_CPU)
        elif k == pygame.K_v:
            self.sim.pico_cpu(self.sim.b, FRAMES_PICO_CPU)
        elif k == pygame.K_s:
            self.cfg.sincronizacion = not self.cfg.sincronizacion
        elif k == pygame.K_h:
            self.ayuda = not self.ayuda
        elif k == pygame.K_r:
            self.cfg.refractario = 0 if self.cfg.refractario else REFRACTARIO

    def _leer_teclado(self):
        p = pygame.key.get_pressed()
        self.teclas['A'] = (IZQ if p[pygame.K_a] else 0) | (DER if p[pygame.K_d] else 0) | (SALTO if p[pygame.K_w] else 0)
        self.teclas['B'] = (IZQ if p[pygame.K_LEFT] else 0) | (DER if p[pygame.K_RIGHT] else 0) | (SALTO if p[pygame.K_UP] else 0)

    def _actualizar_registro(self):
        t_s = self.sim.t / 1000.0
        # El gráfico usa el registro de la simulación, que toma las muestras a mitad
        # del período de frame (las mismas que se citan en los resultados). Se
        # descartan las muestras que ya salieron de la ventana visible.
        reg = self.sim.reg
        limite = (t_s - VENTANA_GRAFICO_S - 1.0) * 1000.0
        if reg['t'] and reg['t'][0] < limite - 1000.0:
            corte = bisect.bisect_left(reg['t'], limite)
            for k in reg:
                del reg[k][:corte]
        while self.marcas_espera and self.marcas_espera[0][0] < t_s - VENTANA_GRAFICO_S:
            self.marcas_espera.popleft()
        for c in (self.sim.a, self.sim.b):
            n_rb, n_es = self.vistos[c.nombre]
            for t, n, _ in c.rollbacks[n_rb:]:
                self.avisos[c.nombre].append((t / 1000.0, f"ROLLBACK: {n} {'frame recalculado' if n == 1 else 'frames recalculados'}", NARANJA))
            for t0, _, w, _ in c.esperas[n_es:]:
                self.avisos[c.nombre].append((t0 / 1000.0, f"ESPERA: {w} frames", VERDE))
                self.marcas_espera.append((t0 / 1000.0, c.nombre, w))
            self.vistos[c.nombre] = (len(c.rollbacks), len(c.esperas))
            while self.avisos[c.nombre] and self.avisos[c.nombre][0][0] < t_s - 0.8:
                self.avisos[c.nombre].popleft()

    # -- dibujo ------------------------------------------------------------------
    def _texto(self, s, pos, fuente=None, color=TINTA):
        self.pantalla.blit((fuente or self.f_chica).render(s, True, color), pos)

    def _dibujar(self):
        self.pantalla.fill(FONDO)
        self._dibujar_cliente(self.sim.a, 20)
        self._dibujar_cliente(self.sim.b, 650)
        self._dibujar_grafico(pygame.Rect(20, 430, 880, 330))
        self._dibujar_controles(930, 430)
        self._texto("H: ayuda con todas las teclas", (20, 770), self.f_media, TENUE)
        if self.pausado:
            self._texto("PAUSA", (ANCHO - 120, 384), self.f_grande, ROJO)
        self._dibujar_escenario(20, 376)
        self._dibujar_cartel_escenario()
        if self.ayuda:   # la ayuda se dibuja al final, por encima de todo lo demás
            self._dibujar_ayuda()

    def _dibujar_escenario(self, x, y):
        t_s = self.sim.t / 1000.0
        if self.escenario:
            e = ESCENARIOS[self.escenario]
            self._texto(f"Escenario {self.escenario}: {e['titulo']}    (t = {t_s:.1f} s de {e['duracion_s']} s)",
                        (x, y), self.f_media, AZUL)
            estado = e['descripcion']
            if self.terminado:
                estado = "Escenario terminado."
            elif self.ultima_accion:
                estado += f"   A los {self.ultima_accion[0]:.0f} s: {self.ultima_accion[1]}."
            self._texto(estado, (x, y + 22), self.f_chica if not self.terminado else self.f_media,
                        TENUE if not self.terminado else ROJO)
        elif self.continuacion:
            self._texto(f"Modo manual, continuación del escenario {self.continuacion}.    (t = {t_s:.1f} s)",
                        (x, y), self.f_media, AZUL)
            self._texto("Retroceso: repetir el escenario    F1, F2 o F3: cargar otro escenario    0: volver al modo libre",
                        (x, y + 22), self.f_chica, TENUE)
        else:
            self._texto("Modo libre.  F1, F2 y F3 cargan los escenarios guiados.", (x, y + 10), self.f_media, TENUE)
        captura = getattr(self, 'ultima_captura', None)
        if captura and self.sim.t - captura[0] < 2000:
            self._texto(f"Captura guardada: {captura[1]}", (ANCHO - 330, y + 22), color=VERDE)

    def _cartel(self, titulo, lineas, color):
        """Recuadro centrado sobre las pantallas de los clientes."""
        ancho = max([self.f_grande.size(titulo)[0]] + [self.f_media.size(s)[0] for s in lineas]) + 48
        alto = 56 + 24 * len(lineas)
        caja = pygame.Rect(ANCHO // 2 - ancho // 2, 96, ancho, alto)
        sombra = caja.move(3, 3)
        pygame.draw.rect(self.pantalla, GRILLA, sombra, border_radius=8)
        pygame.draw.rect(self.pantalla, (255, 255, 255), caja, border_radius=8)
        pygame.draw.rect(self.pantalla, color, caja, 2, border_radius=8)
        self._texto(titulo, (caja.x + 24, caja.y + 14), self.f_grande, color)
        for i, s in enumerate(lineas):
            self._texto(s, (caja.x + 24, caja.y + 48 + 24 * i), self.f_media)

    def _dibujar_cartel_escenario(self):
        if not self.escenario or self.ayuda:
            return
        e = ESCENARIOS[self.escenario]
        if self.terminado:
            self._cartel(f"Escenario {self.escenario} terminado", [
                "Retroceso: repetir el escenario",
                "Enter: continuar en modo manual",
                "F1, F2 o F3: cargar otro escenario",
                "0: volver al modo libre",
                "G: guardar una captura de la pantalla",
            ], ROJO)
        elif self.sim.t < 2500:
            self._cartel(f"Comienza el escenario {self.escenario}", [e['titulo'], f"Duración: {e['duracion_s']} s"], AZUL)

    def _dibujar_cliente(self, c, x0):
        sim = self.sim
        rival = 'B' if c.nombre == 'A' else 'A'
        estado_txt = {'normal': 'Normal', 'esperando': 'Esperando', 'refractario': 'Período refractario',
                      'bloqueado': 'Bloqueado (límite de predicción)', 'cpu': 'Pico de CPU'}[c.estado]
        fuente_txt = "bot" if c.cfg.bot else "teclado"
        self._texto(f"Pantalla del cliente {c.nombre} ({fuente_txt})", (x0, 10), self.f_grande, COLOR_JUGADOR[c.nombre])
        self._texto(f"Frame {c.frame}   Estado: {estado_txt}", (x0, 40), self.f_media)

        # Arena
        arena = pygame.Rect(x0, 66, ANCHO_ARENA + 10, 200)
        pygame.draw.rect(self.pantalla, (255, 255, 255), arena)
        pygame.draw.rect(self.pantalla, GRILLA, arena, 1)
        piso = arena.bottom - 20
        pygame.draw.line(self.pantalla, TENUE, (arena.x, piso), (arena.right, piso), 2)
        xa, ya, _, xb, yb, _ = c.estado_actual()
        pos = {'A': (xa, ya), 'B': (xb, yb)}
        # Se marca "predicho" si el frame en pantalla se calculó con un input predicho del rival,
        # aunque ese input haya llegado después (así la marca no parpadea entre frames).
        predicho = c.ultimo_predicho

        # Fantasma: posición del rival antes de la última corrección
        if c.fantasma and sim.t - c.fantasma[0] < 400:
            _, fx, fy = c.fantasma
            r = pygame.Rect(arena.x + 5 + fx, piso - fy - LADO, LADO, LADO)
            pygame.draw.rect(self.pantalla, GRIS, r, 2)
            rx, ry = pos[rival]
            if abs(fx - rx) > LADO or abs(fy - ry) > LADO + 20:   # rótulo solo si no se superpone
                self._texto("antes", (r.x, r.bottom + 2), color=TENUE)

        for jugador in ('A', 'B'):
            x, y = pos[jugador]
            r = pygame.Rect(arena.x + 5 + x, piso - y - LADO, LADO, LADO)
            if jugador == rival and predicho:
                pygame.draw.rect(self.pantalla, COLOR_JUGADOR[jugador], r, 3)
                ancho_rot = self.f_chica.size("predicho")[0]
                x_rot = min(r.x - 6, arena.right - ancho_rot - 3)
                self._texto("predicho", (x_rot, r.y - 16), color=COLOR_JUGADOR[jugador])
            else:
                pygame.draw.rect(self.pantalla, COLOR_JUGADOR[jugador], r)
            self._texto(jugador, (r.x + 14, r.y + 12), self.f_media, (255, 255, 255) if not (jugador == rival and predicho) else COLOR_JUGADOR[jugador])

        # Avisos de rollback y de espera
        for i, (_, texto, color) in enumerate(list(self.avisos[c.nombre])[-2:]):
            self._texto(texto, (arena.x + 10, arena.y + 8 + 22 * i), self.f_media, color)

        # Franja de frames
        y_franja = arena.bottom + 10
        self._texto("Últimos frames:", (x0, y_franja))
        x_barra = x0 + self.f_chica.size("Últimos frames:")[0] + 12
        t_recalc, rango = c.ultimo_recalculo
        reciente = t_recalc is not None and sim.t - t_recalc < 600
        ancho_celda = (x0 + ANCHO_ARENA + 10 - x_barra) / FRAMES_FRANJA
        for i in range(FRAMES_FRANJA):
            f = c.frame - FRAMES_FRANJA + i
            if f < 0:
                continue
            if reciente and f in rango:
                color = NARANJA
            elif c.frame_predicho(f):
                color = AMARILLO
            else:
                color = GRIS
            r = pygame.Rect(x_barra + i * ancho_celda, y_franja, ancho_celda - 2, 16)
            pygame.draw.rect(self.pantalla, color, r)
        y_ley = y_franja + 20
        x_ley = x_barra
        for color, txt in ((GRIS, "confirmado"), (AMARILLO, "con input predicho"), (NARANJA, "recalculado")):
            pygame.draw.rect(self.pantalla, color, (x_ley, y_ley + 3, 12, 12))
            self._texto(txt, (x_ley + 16, y_ley))
            x_ley += 16 + self.f_chica.size(txt)[0] + 22

        # Contadores
        rb = [n for _, n, _ in c.rollbacks]
        prom = sum(rb) / len(rb) if rb else 0.0
        ultimo = rb[-1] if rb else 0
        frames_esperados = sum(w for _, _, w, _ in c.esperas)
        y = y_ley + 26
        lineas = [
            f"Rollback: último {ultimo} {'frame recalculado' if ultimo == 1 else 'frames recalculados'}, promedio {prom:.1f}, máximo {max(rb) if rb else 0}",
            f"Esperas: {len(c.esperas)} ({frames_esperados} frames)    Bloqueos por límite de predicción: {c.slots_bloqueados}",
        ]
        for i, s in enumerate(lineas):
            self._texto(s, (x0, y + 22 * i), self.f_media)

    def _dibujar_grafico(self, rect):
        pygame.draw.rect(self.pantalla, (255, 255, 255), rect)
        pygame.draw.rect(self.pantalla, GRILLA, rect, 1)
        self._texto("Señales del lazo (últimos 20 s)", (rect.x + 8, rect.y + 4), self.f_media)
        # Leyenda en una segunda línea, debajo del título, para que no se salga del recuadro.
        ley = [(TINTA, "d real (A - B)"), (AZUL, "d medido por A"), (ROJO, "d medido por B (signo cambiado)"),
               (VERDE, "zona muerta")]
        x, y_ley = rect.x + 8, rect.y + 28
        for color, txt in ley:
            ancho_item = 24 + self.f_chica.size(txt)[0]
            if x + ancho_item > rect.right - 8:
                x, y_ley = rect.x + 8, y_ley + 18
            pygame.draw.line(self.pantalla, color, (x, y_ley + 8), (x + 20, y_ley + 8), 3)
            self._texto(txt, (x + 24, y_ley))
            x += ancho_item + 18
        arriba = y_ley + 26
        area = pygame.Rect(rect.x + 40, arriba, rect.width - 56, rect.bottom - 42 - arriba)
        y_min, y_max = -10.0, 10.0
        t_fin = self.sim.t / 1000.0
        t_ini = t_fin - VENTANA_GRAFICO_S

        def px(t, v):
            x = area.x + (t - t_ini) / VENTANA_GRAFICO_S * area.width
            y = area.bottom - (min(y_max, max(y_min, v)) - y_min) / (y_max - y_min) * area.height
            return int(x), int(y)

        for v in (-8, -4, 0, 4, 8):
            y = px(t_ini, v)[1]
            pygame.draw.line(self.pantalla, GRILLA, (area.x, y), (area.right, y), 1)
            self._texto(f"{v:+d}" if v else "0", (rect.x + 6, y - 8), color=TENUE)
        for v in (-2.5, 2.5):
            y = px(t_ini, v)[1]
            for x in range(area.x, area.right, 12):
                pygame.draw.line(self.pantalla, VERDE, (x, y), (x + 6, y), 1)

        # Marcas de tiempo cada 5 s, con el tiempo de la simulación.
        t_marca = math.ceil(max(t_ini, 0.0) / 5.0) * 5.0
        while t_marca <= t_fin:
            x = px(t_marca, 0)[0]
            for y in range(area.y, area.bottom, 8):
                pygame.draw.line(self.pantalla, GRILLA, (x, y), (x, y + 3), 1)
            rotulo = f"{t_marca:.0f} s"
            ancho_rot = self.f_chica.size(rotulo)[0]
            x_rot = min(max(x - ancho_rot // 2, rect.x + 4), rect.right - ancho_rot - 4)
            self._texto(rotulo, (x_rot, area.bottom + 2), color=TENUE)
            t_marca += 5.0

        reg = self.sim.reg
        i0 = bisect.bisect_left(reg['t'], t_ini * 1000.0)
        ts = reg['t'][i0:]
        if len(ts) > 1:
            series = ((reg['dhat_a'][i0:], 1, AZUL, 2), (reg['dhat_b'][i0:], -1, ROJO, 2), (reg['d'][i0:], 1, TINTA, 3))
            for valores, signo, color, grosor in series:
                puntos = [px(t / 1000.0, signo * v) for t, v in zip(ts, valores)]
                pygame.draw.lines(self.pantalla, color, False, puntos, grosor)
        ultimo_rotulo = {'A': -1e9, 'B': -1e9}
        for t0, nombre, w in self.marcas_espera:
            x = px(t0, 0)[0]
            y = area.y + 4 if nombre == 'A' else area.bottom - 18
            pygame.draw.polygon(self.pantalla, COLOR_JUGADOR[nombre], [(x - 6, y), (x + 6, y), (x, y + 10)])
            if x - ultimo_rotulo[nombre] > 24 and x + 8 + self.f_media.size(str(w))[0] < rect.right - 4:   # evita rótulos superpuestos o cortados
                self._texto(str(w), (x + 8, y - 2), self.f_media, COLOR_JUGADOR[nombre])
                ultimo_rotulo[nombre] = x

        self._texto("Triángulos: esperas (arriba A, abajo B), con la cantidad de frames", (rect.x + 8, rect.bottom - 19), color=TENUE)

    def _dibujar_controles(self, x, y):
        cfg = self.cfg
        sync = "ACTIVADA" if cfg.sincronizacion else "DESACTIVADA"
        variante = f"{cfg.refractario} frames (V0)" if cfg.refractario else "no (V1)"
        self._texto(f"Sincronización: {sync}", (x, y), self.f_media, VERDE if cfg.sincronizacion else ROJO)
        self._texto(f"Período refractario: {variante}", (x, y + 20), self.f_media)
        yy = y + 48
        for d in self.deslizadores:
            d.dibujar(self.pantalla, self.f_chica, x, yy, 320)
            yy += 40

    def _dibujar_ayuda(self):
        ayuda = [
            "A / D / W: jugador A (izquierda, derecha, salto)",
            "Flechas: jugador B (izquierda, derecha, salto)",
            "1 / 2: alterna bot o teclado para el jugador A / B",
            f"C / V: pico de CPU en el cliente A / B ({FRAMES_PICO_CPU} frames perdidos)",
            "S: activa o desactiva la sincronización temporal",
            "R: activa o desactiva el período refractario (V0 / V1)",
            "F1 / F2 / F3: escenarios guiados    0: modo libre",
            "Enter: al terminar un escenario, continúa en modo manual",
            "G: guarda una captura de la pantalla (PNG)",
            "Espacio: pausa    Retroceso: reiniciar    Esc: salir",
            "H: cierra esta ayuda",
        ]
        caja = pygame.Rect(ANCHO // 2 - 300, 150, 600, 60 + 26 * len(ayuda))
        pygame.draw.rect(self.pantalla, (255, 255, 255), caja, border_radius=8)
        pygame.draw.rect(self.pantalla, TENUE, caja, 2, border_radius=8)
        self._texto("Teclas", (caja.x + 24, caja.y + 16), self.f_grande)
        for i, s in enumerate(ayuda):
            self._texto(s, (caja.x + 24, caja.y + 52 + 26 * i), self.f_media)


if __name__ == "__main__":
    Demo().ejecutar()
