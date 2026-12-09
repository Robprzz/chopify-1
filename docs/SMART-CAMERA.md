# Smart Camera Engine 1.0

## Diagnóstico

El render anterior elegía en cada muestra el rostro de mayor área ponderada, aunque no hubiera evidencia de que hablara. Emitía órdenes discretas de recorte a partir de muestras de 5 Hz y trataba un cambio grande de centro como un salto, aun sin evidencia de corte de escena. Además, escalar un recorte de 202 × 360 a 1080 × 1920 podía conservar un SAR de 404:405. Ambos comportamientos se reprodujeron con una muestra controlada y el render del commit `a0efb33`.

El archivo `5ff813a67df4-clip.mp4`, su fuente y una exportación horizontal del mismo intervalo no estaban disponibles. Los tres intervalos de 66,7 ms y los tramos con poco movimiento del informe externo siguen sin atribución verificada. Un desplazamiento de recorte, un salto de PTS, un cuadro repetido durante captura y una escena inmóvil son señales distintas.

La captura HLS mantiene su reloj y su cola de producción independiente. La normalización de entrega ocurre después de ensamblar el fragmento preservado. El motor usa muestras de baja resolución para detección y compila el encuadre antes de renderizar. Conserva la exclusión de recursos compartidos que usa el pipeline Live para edición. La detección y el análisis del render vertical se ejecutan localmente en CPU. Smart Camera vertical usa YuNet si ya está instalado y Haar en caso contrario.

## Modos

| Modo | Comportamiento |
| --- | --- |
| Automática | Usa seguimiento suave si hay evidencia suficiente. Si verifica dos posiciones estables puede usar dos paneles. Si la evidencia es débil, mantiene un encuadre estable. |
| Smart Camera | Sigue la posición del sujeto usando continuidad espacial, zona muerta y límites de velocidad y aceleración. Mantiene el sujeto ante oclusiones breves y exige evidencia persistente antes de cambiarlo. |
| Split Screen | Usa dos posiciones estables identificadas en la muestra o centros configurados manualmente. Si no hay dos posiciones verificadas ni centros explícitos, usa un encuadre estable. |
| Encuadre estable | Conserva el video completo sobre fondo desenfocado en fuentes de otra proporción. La configuración de contención existente conserva sus barras. |
| Hablante activo | Con dos rostros estables verificados y voz, corta directamente al rostro cuya boca se mueve durante la voz. Sin evidencia suficiente usa dos paneles si hay dos posiciones verificadas y, si no, encuadre estable. Ver la sección «Hablante activo». |

El selector se encuentra en Live Studio y en la edición de proyectos. La geometría manual de dos paneles y el montaje de juegos siguen disponibles bajo Configuración avanzada de encuadre. En CLI está disponible `--camera-mode auto|smart|split|stable|speaker`. «Hablante activo» aparece en la edición de proyectos y en la plantilla de exportación; Live Studio no lo ofrece. Los proyectos y trabajos Live anteriores usan el modo automático cuando carecen de ese campo. Los modos heredados de montaje guardados se conservan en modo Automática.

Smart Camera estima continuidad de posición, no identidad biométrica ni quién está hablando; eso lo hace solo el modo «Hablante activo». Un cambio grande de luminancia y de su distribución permite reiniciar la cámara ante un corte visual corroborado. La salida interpola el origen de recorte entre muestras y separa esos cortes del movimiento de cámara. La cobertura, cambios de sujeto, inversiones rápidas y picos de movimiento quedan en los metadatos.

## Hablante activo

### Diagnóstico previo (código en `aa08dc6`)

Flujo vertical 9:16 con fuente más ancha y ajuste «Llenar»:

1. `cached_track` → `detect_track`: FFmpeg remuestrea el intervalo a 5 FPS y 640 px de ancho; YuNet (si `yunet.onnx` ya existe junto al directorio de trabajo) o Haar detectan rostros. Solo se conserva el **centro horizontal** de cada rostro, más un indicador de corte visual por luminancia. Se guarda en `.render-camera.json`.
2. `smart_camera.plan`: sigue al rostro más cercano al centro por continuidad espacial (zona muerta 4,5 % del recorte, límites de velocidad y aceleración, cambio de sujeto tras 1,4 s de pérdida). Si dos rostros separados al menos 22 % del ancho aparecen en el 80 % de las muestras, sin cortes y estables (±8 %), devuelve `pairs`.
3. Decisión en `_render`: en Automática con `pairs` → dos paneles (`split`); si no, seguimiento suave cuando `reliable`; en otro caso, encuadre estable. Por tanto, en un pódcast con dos rostros detectados de forma estable el resultado previo era **dos paneles**; el encuadre estable aparece cuando la detección no alcanza el 80 % con dos rostros, cuando el seguimiento no es fiable o cuando la verificación de movimiento lo rechaza. Ninguna rama usaba la voz.
4. Verificación: `delivery_check` (geometría, PTS/DTS, A/V) y `freeze_spans` (freezedetect a 160×90, −50 dB, 0,6 s). Una pausa de la salida que la fuente completa no explica lanza `MotionError`; Smart Camera y dos paneles se reintentan una vez en estable; si el estable también falla, el render se bloquea.

Datos reutilizables: las cajas YuNet/Haar (el formato YuNet incluye cinco puntos faciales, entre ellos las comisuras de la boca, que `detect_track` descartaba), los tiempos de palabra de Whisper (`word_timestamps=True`, ya filtrados por el VAD de faster-whisper con `vad_filter=True`; no se guardan intervalos VAD aparte, así que la voz se toma de las palabras), y el plan de recorte (`plan` + `write_commands`), que ya admite discontinuidades en muestras marcadas como corte. `visual.py`, `gpu_runtime.py` y `whisper_runtime.py` no aportan nada al encuadre: el primero mide energía visual para puntuar clips; los otros gestionan CUDA para Whisper. El modo nuevo no usa GPU.

Falsos positivos del control de movimiento: `freezedetect` mide ausencia de cambio, así que un salto de recorte **no** produce pausas; al contrario, las interrumpe. El falso positivo real aparece cuando lo que se ve en la salida cambia menos que la fuente completa: un recorte o un estable reducido a 160×90 después de escalar y codificar con x264 pierde el ruido y los movimientos pequeños que la lectura de la fuente completa sí ve. Se reprodujo en la prueba: un video sintético de dos rostros con ruido de sensor y bocas en movimiento falla la verificación en **Encuadre estable y en dos paneles** con el código previo (pausa de 0–2 s en la salida, ninguna en la fuente). Para «Hablante activo» la referencia de la fuente se lee a través de la misma trayectoria de recorte (`sendcmd` + `crop`) antes de comparar, de modo que una cara inmóvil dentro del recorte queda explicada por la fuente. Los demás modos conservan su comparación anterior.

### Atribución

`speaker.py`, solo CPU, sin dependencias nuevas (OpenCV y NumPy ya estaban):

- Muestreo a 10 FPS y 640 px (`detect_speakers`). Cada rostro detectado se asigna a una de las dos posiciones verificadas (tolerancia 12 % del ancho).
- Actividad de boca: diferencia absoluta media entre muestras consecutivas de la región de la boca reducida a 32×16, menos 0,6 veces la misma medida en la franja superior del rostro (descuenta movimiento de cabeza y de cámara). Con YuNet la región sale de las comisuras; con Haar, del tercio inferior de la caja.
- Voz: intervalos de palabras de Whisper del clip, uniendo huecos ≤ 0,25 s.
- Puntuación por rostro: actividad normalizada durante la voz menos durante el silencio. Por muestra con voz se elige el rostro con mayor actividad suavizada (0,6 s) si supera al otro por el margen (0,15 en unidades normalizadas); si no, no hay decisión.
- Histéresis: turnos menores a 0,8 s se ignoran; entre cortes hay al menos 1,5 s; un corte retrasado por la permanencia mínima debe dejar todavía 0,8 s del nuevo turno; sin decisión se mantiene el último hablante. La primera decisión se aplica desde el inicio del clip (el render es diferido y conoce el primer turno), para no empezar con un corte.
- Evidencia mínima para usar el modo: voz ≥ 20 % del clip, decisión en ≥ 35 % de la voz, puntuación del rostro más activo ≥ 0,10 y **dominancia** ≥ 1,5: actividad cruda de la boca encuadrada frente a la otra durante la voz. La normalización borra la escala absoluta; sin este control dos bocas quietas con voz en off parecen habla.

Parámetros en `speaker.DEFAULTS` (`min_dwell`, `min_turn`, `margin`, `window`, `bridge`), `SCORE_MIN` y `DOMINANCE_MIN`. Se ajustaron sobre los casos sintéticos; con casos reales pueden requerir otro valor.

### Encuadre y verificación

Dentro de cada turno el recorte sigue la posición medida de ese rostro con la zona muerta y los límites de `plan`; en cada cambio hay corte directo en el instante decidido (`write_commands` conserva la discontinuidad). Si la verificación de movimiento rechaza la salida, se registra en el log `Hablante activo: verificación fallida (…). Se usa encuadre estable.`, se vuelve a leer la fuente sin recorte y se exporta estable. Si el estable también falla, el render se bloquea como antes.

Automática solo elige «Hablante activo» con dos posiciones verificadas, voz y la evidencia anterior; si no, conserva el comportamiento previo. Live y la reparación de subtítulos de clips previos no lo activan (`allow_speaker=False`, o la reparación solo lo usa si el clip original ya lo consideró).

Metadatos (`<clip>.meta.json`, `motion.speaker`): `switches` (tiempo, posición, puntuación y razón de cada cambio), `segments`, `face_scores`, `voice_fraction`, `decided_fraction`, `dominance`, `ignored` (turnos cortos y cortes bloqueados por permanencia), `reason`, detector, segundos de análisis y picos del recorte. Cuando no se aplica, `motion.speaker.reason` explica por qué y `motion.fallback` lo resume si el modo se pidió explícitamente.

### Medición

`python tools/eval_speaker.py --seeds 7 1 2 3 4 5` genera videos de 640×360 a 25 FPS con dos rostros dibujados, ruido de sensor, balanceo de cabeza y cabeceo del oyente, bocas animadas a 3,4–5 sílabas/s y palabras con los tiempos del guion. Las cajas de rostro vienen de la geometría conocida (el detector no se evalúa); la actividad de boca se mide sobre los píxeles decodificados como en el render. «% voz correcto»: tiempo con un solo hablante en el que el encuadre muestra a ese hablante. «Espurio»: un cambio a un rostro que no tiene el turno durante la mayor parte de los 1,5 s siguientes.

| Caso | Fiable | % voz correcto media / mín | Cambios por corrida | Espurios |
| --- | ---: | ---: | --- | ---: |
| alternancia (4 turnos) | 6/6 | 98,1 / 96,7 | 3 | 0 |
| solapamiento | 6/6 | 99,5 / 97,6 | 2 | 0 |
| interjección corta (0,45 y 0,35 s) | 6/6 | 98,8 / 95,3 | 1 | 0 |
| rostro ausente mientras habla | 6/6 | 98,7 / 97,7 | 2 | 0 |
| rostro ausente mientras habla el otro | 6/6 | 98,7 / 94,7 | 1 | 0 |
| un solo hablante | 6/6 | 100 / 100 | 0 | 0 |
| turnos de 1 s | 6/6 | 70,3 / 63,6 | 1–3 | 0 |
| sin voz | 0/6 | — | 0 | 0 |
| voz en off (bocas quietas) | 0/6 | — | 0 | 0 |
| oyente sin cabeceo | 6/6 | 98,5 / 98,2 | 2 | 0 |

Los turnos de 1 s están por debajo de la permanencia mínima de 1,5 s: el encuadre no puede seguirlos y queda en el hablante de cada tramo de 1,5–3 s. Un rostro ausente se cubre con su posición verificada mientras dura la ausencia; si quien habla está oculto, el resultado depende de cuánto se le vio hablar antes (en la primera versión de la medición, con ventana de 0,4 s, este caso bajaba al 70 %).

Casos reales: `python tools/eval_speaker.py --cases casos.json --workdir DIR` con el esquema de `tools/eval_speaker_cases.example.json` (video, inicio, duración, palabras de Whisper, turnos anotados y, opcionalmente, posiciones). Usa YuNet si existe junto a `DIR` y Haar en caso contrario.

### Costo

Una pasada adicional de baja resolución, en caché en `.render-speaker.json` por fuente, intervalo y posiciones. Solo ocurre en 9:16 con «Hablante activo» o en Automática con dos posiciones verificadas y voz ≥ 20 %. Medido en el contenedor Linux de pruebas (4 vCPU) por minuto de fuente 1920×1080 a 30 FPS: 10,1 s de reloj y 18,8 s de CPU con bitrate típico, y 17,6 s de reloj y 26,8 s de CPU con una fuente ruidosa de 12 Mb/s; entre 7 y 14 s corresponden a la decodificación (un hilo) y unos 3 s a YuNet más la medición de bocas a 10 FPS. La pasada existente de Smart Camera a 5 FPS cuesta casi lo mismo, porque domina la decodificación. El render final cuesta lo mismo que Smart Camera. Si la salida tiene pausas, la referencia recortada añade una lectura de la fuente. No se midió en Windows ni en la RTX 2000 Ada.

## Verificación de entrega

Para vertical final, se comprueban 1080 × 1920, SAR 1:1, DAR 9:16, H.264 y yuv420p. Si existe audio, debe ser AAC y sus límites de pista deben estar a menos de 220 ms de los del video. Los PTS se comprueban en orden de presentación y el DTS en orden de decodificación. Se conserva la cadencia CFR medida en fuentes regulares. Con VFR se selecciona una tasa racional próxima al intervalo mediano observado. FFmpeg puede repetir o descartar muestras para distribuirlas a esa tasa, sin crear imágenes intermedias. La medición de velocidad de origen usa hasta 241 paquetes próximos al inicio del intervalo.

La inspección de imagen distingue pausas de 600 ms o más y las compara con la fuente preservada. Una pausa que coincide con la fuente se conserva. Ante una pausa introducida por Smart Camera o Split Screen se prueba una sola vez un encuadre estable y se vuelve a verificar. Si persiste el defecto, se bloquea el MP4 antes de publicar el archivo en la carpeta de destino. La prueba de continuidad audiovisual y subtítulos de Automation sigue activa. Los clips nuevos incluyen métricas de movimiento en los metadatos y en el diagnóstico de Automation. Cuando no hay acceso al original, el motor no puede distinguir de manera concluyente una imagen naturalmente estática de una pausa en la propia captura. Los defectos más breves que el umbral pueden requerir revisión manual.

Los subtítulos usan los mismos tiempos de la transcripción y la misma composición ASS. La marca de agua respeta la configuración. El control añade una lectura local de baja resolución y un sondeo de paquetes. Un render con pausas sospechosas puede requerir una segunda codificación. Se limita a dos hilos de codificación para vertical y no se reservan recursos adicionales de GPU para este motor.

## Comparativa reproducible

Un clip de cuatro segundos contiene un fondo de luminancia creciente y un marcador que se desplaza a velocidad conocida. Se inyectaron las mismas observaciones de posición a 5 Hz en ambos motores. Las pruebas del algoritmo incluyen dos posiciones, oclusión, cortes, cambios de sujeto y congelamientos de origen frente a pausas introducidas. FFmpeg real valida 24, 25, 30 y 60 FPS, VFR sin interpolación de imágenes, 9:16 y 16:9. Las pruebas Live usan fuentes HLS locales, combinadas y separadas. Las observaciones de posición de la comparativa son controladas.

| Medición | Exportación anterior | Smart Camera |
| --- | ---: | ---: |
| Cuadros y duración | 120 / 4 s | 120 / 4 s |
| SAR y DAR | 404:405 / 101:180 | 1:1 / 9:16 |
| Intervalo de cuadro máximo | 33,334 ms | 33,334 ms |
| Desfase A/V de inicio y fin | 0 ms | 0 ms |
| Intervalos con cambio de luminancia en la franja superior | 20 / 119 | 101 / 119 |
| Salto máximo de luminancia en esa franja | 7,25 | 3,5 |
| Tiempo de render, controles y poster en una ejecución Linux | 4,25 s | 6,39 s |

La métrica de luminancia es un indicador de desplazamiento de recorte para esta muestra, no una métrica general de calidad subjetiva. Los tiempos se midieron en el entorno de pruebas y no representan rendimiento en la RTX 2000 Ada.

[Fuente horizontal](../design/validation/smart-camera/fuente-horizontal.mp4) · [Vertical anterior](../design/validation/smart-camera/vertical-antes.mp4) · [Vertical Smart Camera](../design/validation/smart-camera/vertical-smart-camera.mp4)

## Validación pendiente en Windows

Exporta el mismo intervalo del archivo fuente del incidente en 16:9, 9:16 con Smart Camera y 9:16 con Encuadre estable. Conserva la exportación inicial y sus archivos laterales. Compara los PTS en las posiciones reportadas, revisa la reproducción local con y sin aceleración por hardware y comprueba el movimiento de cámara, el audio y los subtítulos en un directo representativo. La comparación de esta incidencia y el rendimiento en la RTX 2000 Ada siguen pendientes.
