# Simulación del rollback y de la sincronización temporal de GGPO

Programa del Trabajo Final Integrador de Tecnologías para la Automatización (UTN FRBA).
Simula en tiempo real el lazo de sincronización temporal de GGPO, la biblioteca de
referencia del rollback netcode, con dos clientes independientes conectados por una
red simulada.

## Requisitos

- Python 3.9 o posterior.
- La biblioteca pygame-ce (la versión de pygame que mantiene su comunidad), que se instala
  con un solo comando (en Windows, `py` en lugar de `python`):

```
python -m pip install -r requirements.txt
```

pygame-ce y pygame no pueden estar instalados a la vez. Si ya estaba instalado pygame,
conviene desinstalarlo antes con `python -m pip uninstall pygame`.

## Ejecución

```
python demo.py
```

La ventana muestra la pantalla de cada cliente, las predicciones y correcciones del
rollback, los contadores de cada cliente y las señales del lazo en vivo.

La ventana se ajusta al tamaño de la pantalla (también con la escala de Windows al
125 % o al 150 %) y se puede agrandar o achicar arrastrando sus bordes.

### Teclas

| Tecla | Acción |
|---|---|
| A / D / W | Jugador A: izquierda / derecha / salto |
| Flechas | Jugador B: izquierda / derecha / salto |
| 1 / 2 | Alterna bot o teclado para el jugador A / B |
| C / V | Pico de CPU en el cliente A / B (pierde 6 frames) |
| S | Activa o desactiva la sincronización temporal |
| R | Activa o desactiva el período refractario (V0 / V1) |
| F1 / F2 / F3 | Carga un escenario guiado |
| 0 | Vuelve al modo libre |
| Enter | Al terminar un escenario, continúa en modo manual desde ese punto |
| G | Guarda una captura de la pantalla (PNG, en la carpeta desde la que se ejecuta) |
| H | Muestra u oculta la ayuda de teclas |
| Espacio | Pausa |
| Retroceso | Reinicia (en un escenario, lo vuelve a empezar) |
| Esc | Sale |

Los controles deslizables de la derecha (latencia de cada sentido, jitter, pérdida y
deriva del reloj de A respecto del de B) se ajustan con el mouse mientras la simulación
corre. La deriva admite valores exagerados para que su efecto se vea en segundos.

### Escenarios guiados

Cada escenario fija las condiciones, reemplaza a los dos jugadores por bots y aplica una
perturbación a una hora determinada. Como usa siempre la misma semilla aleatoria, se
desarrolla siempre igual. Al cumplirse su duración, la simulación se detiene sola.
Desde ahí se puede repetir el escenario, cargar otro, volver al modo libre o continuar en
modo manual con Enter. El modo manual sigue la misma partida desde el punto en que terminó
el escenario, con sus mismas condiciones, y pasa el jugador A al teclado.

| Tecla | Escenario | Duración | Qué muestra |
|---|---|---|---|
| F1 | Escalón de 6 frames con período refractario | 15 s | Cómo GGPO detecta y corrige un desfase, y cómo el desfase desequilibra el rollback |
| F2 | Escalón de 6 frames sin período refractario | 15 s | Que sin el período refractario el desfase oscila entre los clientes |
| F3 | Deriva de reloj, sin y con sincronización | 40 s | Por qué hace falta el lazo: sin él, el desfase crece hasta el límite de predicción |

## Archivos

| Archivo | Contenido |
|---|---|
| `nucleo.py` | Modelo de los clientes, de la red y motor de simulación por eventos discretos |
| `demo.py` | Demostración interactiva (pygame) y escenarios guiados |

El comportamiento de cada cliente reproduce el código original de GGPO
(<https://github.com/pond3r/ggpo>): el promedio de 40 frames y la ley de espera de
`timesync.cpp`, la estimación del desfase y el informe de calidad de `udp_proto.cpp`,
el período refractario de `p2p.cpp`, el límite de predicción de `sync.cpp` y la espera
de la aplicación de ejemplo VectorWar.
