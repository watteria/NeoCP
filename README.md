# NeoCP — AI co-producer for Cubase

> 📘 **Guía completa de configuración (Cubase, puertos MIDI, grabación de notas y escucha con BlackHole, VoiceMeeter o loopback): [docs/CONFIGURAR_CUBASE.md](docs/CONFIGURAR_CUBASE.md)**

Servidor **MCP (Model Context Protocol)** para **Steinberg Cubase / Nuendo 13+** que permite a Claude (o cualquier cliente MCP) **ver y controlar el proyecto en tiempo real**: transporte, tempo, localizadores, mezclador completo, channel strip, inserciones y parámetros de plug-ins, más de 1400 comandos de Cubase, generación musical y escritura de notas en pistas.

Este proyecto parte del análisis de los servidores existentes: [hedidjs/cubase-mcp](https://github.com/hedidjs/cubase-mcp), que solo envía CC MIDI en un sentido a través de un *Generic Remote*, y [ahujasid/ableton-mcp](https://github.com/ahujasid/ableton-mcp), que es la referencia. La idea era rediseñar el de Cubase hasta igualar o superar al de Ableton.

## Por qué es distinto (y mejor)

| | hedidjs/cubase-mcp | ableton-mcp | **neocp (este)** |
|---|---|---|---|
| Comunicación | CC MIDI en un sentido | Socket TCP bidireccional | **SysEx JSON-RPC bidireccional + NRPN de 14 bits** |
| Lee el estado del DAW | ✗ | ✓ | **✓, con espejo en vivo por eventos** |
| Configuración en el DAW | Mapear a mano cada CC en Generic Remote | Remote Script | **Un único script de MIDI Remote, que se detecta solo** |
| Pistas | 8 fijas, sin nombres | ✓ | **Bancos de 32, con nombres y colores, paginables** |
| Volumen / pan / mute / solo / arm / monitor | parcial, sin respuesta | ✓ | **✓, en dB reales, comprobado con el valor que muestra Cubase** |
| Envíos, EQ, pre-filtro, módulos del strip | ✗ | parcial | **✓** |
| Plug-ins: qué hay cargado | ✗ | ✓ | **✓ (nombre y fabricante en cada slot)** |
| Parámetros de plug-ins | ✗ | ✓ | **✓ (DirectAccess: cualquier parámetro, por nombre)** |
| Cargar plug-ins | ✗ | ✓ (navegador) | **✓ (Cubase 15, plug-in manager)** |
| Comandos de menú | 5 | ~10 | **1454 comandos con buscador** |
| Tempo / posición / localizadores / ciclo | ✗ | ✓ | **✓** |
| Escribir notas | solo exporta .mid | ✓ | **✓ grabándolas en vivo, sincronizadas, más rápido que el tiempo real y cuantizadas** |
| Generación musical | básica | ✗ | **Acordes, números romanos, voice leading, 15 estilos de batería, bajos, arpegios, melodías y canción completa** |
| Medidores VU, Control Room | ✗ | ✗ | **✓** |
| **Escuchar el audio** | ✗ | ✗ | **✓ LUFS, true peak, espectro, resonancias, tonalidad, acordes, tempo, estéreo y consejos de mezcla** |
| Tararear → notas en una pista | ✗ | ✗ | **✓** |
| **Batería a MIDI** (bombo, caja, charles) | ✗ | ✗ | **✓ con rejilla y swing, y lo graba en tu pista de batería** |
| Perfiles de mezcla por género | ✗ | ✗ | **✓ 15 géneros** |
| Producir una canción de principio a fin | ✗ | ✗ | **✓ `produce_song`** |
| Autotest de tu instalación | ✗ | ✗ | **✓ `run_selftest`** |
| **Transcripción polifónica** (audio → MIDI de acordes, bajo y melodía) | ✗ | ✗ | **✓ con nombres de acordes, y lo graba en tus pistas** |
| Ver el sonido (espectrograma) | ✗ | ✗ | **✓ imagen con rejilla de compases** |
| Estructura de la canción | ✗ | ✗ | **✓ intro/estrofa/estribillo/puente, con marcadores en el proyecto** |
| Mezcla en bucle cerrado | ✗ | ✗ | **✓ escucha → ajusta faders/EQ → vuelve a escuchar** |
| Automatización (curvas, fades, LFO, sidechain, trance gate) | ✗ | ✗ | **✓ volumen, pan, envíos, quick controls, cualquier parámetro de plug-in** |
| Cargar instrumento o efecto por nombre | ✗ | ✓ | **✓ "pon un Retrologue", "añade una reverb" (Cubase 15)** |
| Herramientas MCP | 13 | ~20 | **128, más recursos y prompts** |
| Tests | ✗ | parciales | **Extremo a extremo: el script real corre en un simulador de Cubase** |

## Arquitectura

```
Claude ──MCP(stdio)──> neocp (Python)
                          │  "NeoCP to Cubase"   SysEx peticiones + NRPN escrituras
                          │  "NeoCP from Cubase" SysEx respuestas + eventos de estado
                          │  "NeoCP Notes"       notas para tocar o grabar en pistas
                          ▼
              Cubase ── MIDI Remote script "NeoCP - Bridge" (JS, MIDI Remote API v1.1–1.3)
```

* El script de MIDI Remote ([`neocp/midi_remote/NeoCP/Bridge/NeoCP_Bridge.js`](neocp/midi_remote/NeoCP/Bridge/NeoCP_Bridge.js)) crea unos 2700 controles virtuales. Cada uno se enlaza a un valor de Cubase (volumen, envío, EQ, parámetro, comando...) y también a un NRPN de 14 bits. El servidor los mueve igual que lo haría un controlador hardware, que es la vía de escritura más fiable. Cuando un valor cambia en Cubase, el script lo devuelve por SysEx junto con su texto de pantalla (por ejemplo, `-6.02 dB`).
* Las peticiones (tempo, localizadores, acciones de banco y **DirectAccess**) viajan como JSON en SysEx troceado de 7 bits. El script las procesa en `mOnIdle`, donde la API garantiza el contexto (`activeMapping`).
* **DirectAccess** (API 1.2+, Cubase 13.0.50+) recorre el árbol de objetos internos de Cubase, lee y escribe cualquier parámetro de plug-in, y en Cubase 15 (API 1.3) carga plug-ins en los slots.

## Instalación

### Opción rápida: instalador de doble clic (recomendada)

1. Descarga desde **[Releases](https://github.com/neox69/NeoCP/releases/latest)** el ZIP de tu sistema:
   * `NeoCP-x.y.z-macOS.zip`: descomprímelo y haz doble clic en **Install NeoCP (macOS).command**. Si macOS lo bloquea, haz clic derecho → Abrir.
   * `NeoCP-x.y.z-Windows.zip`: descomprímelo y haz doble clic en **Install NeoCP (Windows).bat**.
2. El instalador se encarga de todo, sin pedir permisos de administrador ni Python previo:
   * instala [uv](https://docs.astral.sh/uv/) y un Python 3.12 propio;
   * instala NeoCP;
   * copia el script en Cubase y Nuendo;
   * configura **Claude Desktop** y **Claude Code**;
   * en Windows, ofrece instalar loopMIDI;
   * si ya tienes BlackHole, VoiceMeeter o VB-Cable, deja configurada la escucha.
3. Reinicia Claude Desktop y Cubase. En Windows, crea además los 3 puertos en loopMIDI.

Para diagnosticar la instalación:

```bash
neocp-install --check
```

Para diagnosticar la instalación completa (configuración de Claude Desktop, procesos duplicados, script de Cubase, puertos MIDI, audio y estado en vivo):

```bash
neocp doctor
```

Cada comprobación sale como OK, aviso o fallo, con el arreglo propuesto. También lo puede ejecutar Claude con la herramienta `doctor`, que además mira si Cubase responde. No cambia nada.

### Perfiles de plugins (unidades reales)

`set_object_parameter_units` pasa dB, Hz o ms a los valores 0..1 de Cubase con perfiles en JSON: los de serie están en `neocp/data/plugin_profiles.json` (Pro-Q 3, Pro-L 2, Pro-C 2, Blue Cat's Gain). Para añadir tus plugins, crea un `.json` con el mismo formato en `Documents/NeoCP/profiles` (o la carpeta de `NEOCP_PROFILES`); los tuyos se miran primero y no hace falta reiniciar: `plugin_profiles` con `reload=True` los relee y muestra si algún archivo tiene errores. Un perfil solo es un atajo: el resultado siempre se comprueba con el display de Cubase y, si no coincide, NeoCP prueba el método siguiente.

Para desinstalar:

```bash
neocp-install --uninstall
```

Guía detallada: **[docs/CONFIGURAR_CUBASE.md](docs/CONFIGURAR_CUBASE.md)**.

### Opción manual

```bash
uv tool install --python 3.12 neocp-1.0.0-py3-none-any.whl
```

También puedes instalar con pip:

```bash
pip install git+https://github.com/neox69/NeoCP.git
```

Después ejecuta el instalador del script y de la configuración de Claude:

```bash
neocp-install
```

> Si instalas con pip y `python-rtmidi` falla, usa Python 3.10–3.12 o `uv`. En Linux instala antes `libasound2-dev` y `libjack-dev`.

### Puertos MIDI

* **macOS / Linux**: no hay que hacer nada. El servidor crea los puertos virtuales `NeoCP to Cubase`, `NeoCP from Cubase` y `NeoCP Notes`. Si prefieres que existan siempre, crea tres buses IAC con esos nombres (Configuración Audio MIDI → Estudio MIDI → IAC Driver).
* **Windows**: crea esos tres puertos con [loopMIDI](https://www.tobias-erichsen.de/software/loopmidi.html), con los mismos nombres.

### Script de MIDI Remote (si no usas el instalador)

```bash
neocp-install
```

Si usas Nuendo:

```bash
neocp-install --app Nuendo
```

El script se copia en `Documentos/Steinberg/Cubase/MIDI Remote/Driver Scripts/Local/NeoCP/Bridge/`. En Cubase, abre la pestaña **MIDI Remote** de la zona inferior y pulsa **Reload Scripts**, o reinicia Cubase. Con los puertos creados, el controlador **NeoCP – Bridge** se detecta solo. Si no aparece, añádelo a mano con **+** en la misma pestaña: entrada `NeoCP to Cubase`, salida `NeoCP from Cubase`.

> Cubase quita automáticamente de "All MIDI Inputs" los puertos que usa un MIDI Remote. El puerto `NeoCP Notes` es el que llega a las pistas.

### Cliente MCP (lo hace `neocp-install` automáticamente)

**Claude Desktop** (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "neocp": { "command": "neocp" }
  }
}
```

**Claude Code**:

```bash
claude mcp add neocp -- neocp
```

Después pregunta a Claude: *"¿qué hay en mi proyecto de Cubase?"*

### Menos avisos de permiso

NeoCP no puede darse permisos a sí mismo (los guarda y aplica tu cliente, y los concedes tú), pero sí declara qué hace cada herramienta con las anotaciones estándar de MCP: **solo lectura**, **escritura** (se puede deshacer con `undo`) o **destructiva** (borra o sobrescribe: `undo`, `write_automation`, `clear_automation`, `remove_plugin`, `track_operation`, `execute_command`, `project_action`). En Claude Desktop, abre *Ajustes → Conectores → NeoCP* y deja el grupo de solo lectura en *Permitir siempre*; las de escritura y las destructivas pueden seguir pidiendo aprobación. La lista completa está en `neocp/permissions.py`.

## Herramientas (128)

**Conexión y sesión**: `connection_status`, `reconnect`, `get_session_info`, `review_project` (revisión instantánea: solos olvidados, pistas armadas, faders altos o sin equilibrar, todo al centro, sin envíos…), `list_tracks`, `get_track_info`, `get_selected_track_info`, `doctor` (diagnóstico de la instalación), `diagnose_performance` (por qué va a tirones la reproducción), `plugin_profiles` (qué plugins sabe pasar a dB/Hz/ms), `frozen_tracks` (qué pistas están congeladas) y `unfreeze_track` (descongela una, con confirmación en Cubase)

**Transporte**: `transport` (play, stop, record, ir a inicio/fin/localizadores/marcadores...), `get_transport_state`, `set_tempo`, `set_position`, `set_loop_range`, `set_cycle`, `set_metronome`

**Mezclador**: `select_track`, `set_track_volume` (dB), `set_track_pan`, `set_track_state` (mute, solo, arm, monitor, lectura/escritura de automatización, abrir editor o instrumento), `set_send`, `mixer_overview`, `get_meters`, `bank`, `control_room`

**Pistas y edición**: `create_track` (audio, mono, instrumento, MIDI, sampler, FX, grupo, carpeta, marcadores, acordes, arranger, tempo, VCA...), `track_operation` (duplicar, borrar, plegar, congelar, colorear...), `project_action` (deshacer, guardar, copiar, pegar, cortar en el cursor, unir, cuantizar, legato, insertar marcador, exportar mezcla, render in place...), `set_quantize_grid`

**Comandos**: `search_commands`, `list_command_categories` y `execute_command`, que da acceso a los 1454 comandos de Cubase

**Channel strip**: `set_eq_band`, `set_pre_filter`, `set_strip_module`, `set_insert_state`, `set_quick_control`, `set_instrument_parameter`, `instrument_parameter_bank`

**Plug-ins y objetos internos (DirectAccess)**: `explore_host_objects`, `find_host_objects`, `get_object_parameters`, `set_object_parameter`, `set_plugin_parameter` (por nombre: *"pon el Threshold del Compressor a -18 dB"*), `set_object_parameter_units` (dB / Hz / ms reales), `get_chain` (cadena de plug-ins de un canal en una llamada), `get_param_all_channels` (un parámetro de todos los canales a la vez), `send_destination`, `list_available_plugins`, `load_plugin`, `remove_plugin`. Los objetos se pueden direccionar por nombre (`"Voz"`, `"Voz/Pro-Q 3"`, `"uid:…"`) en vez de por id numérico

**Música**: `music_theory`, `generate_chord_progression`, `generate_drum_pattern`, `generate_bassline`, `generate_arpeggio`, `generate_melody`, `transform_notes`, `export_midi_file`, `play_notes`, `stop_notes`, `record_notes_to_track`, `create_song_sketch`

**MIDI de partes existentes (leer, analizar, humanizar)**: `request_midi_export`, `audit_midi_file`, `read_midi_part`, `analyze_midi_file`, `midi_routing`, `copy_midi_routing`, `humanize_midi_track`, `edit_midi_notes`, `create_midi_track_from_notes` (ver [Partes MIDI](#partes-midi-leer-editar-y-humanizar))

**Escuchar**: `listen_to_cubase`, `measure_song_loudness` (toda la canción), `activity_map` (en qué compases suena cada pista), `listen_to_channel`, `meter_window` (pico retenido por canal), `system_load`, `performance_probe`, `get_tempo_map` (compases con cambios de tempo), `project_state_check` (mute/solo/salida de todo el proyecto), `journal_history` y `undo` (diario de cambios y deshacer), `mix_snapshot` y `compare_mix_snapshots` (fotos de la mezcla), `ab_prepare` (comparación A/B con volumen igualado y panel en el navegador), `analyze_vocal_consistency` (consistencia de una voz frase a frase y propuesta de volumen), `listen_to_meters`, `listen`, `list_audio_inputs`, `analyze_audio_file`, `compare_to_reference`, `transcribe_audio`

**Ver y mezclar en bucle cerrado**: `show_spectrogram` (devuelve una imagen), `analyze_song_structure` (puede insertar marcadores), `gain_stage_tracks`, `fix_resonances` (detecta una resonancia, la recorta con la EQ y vuelve a escuchar), `match_loudness` (lleva el máster a -14 LUFS u otro objetivo) y `auto_mix_pass` (hace el ciclo completo e informa del antes y el después)

**Automatización**: `write_automation` (rampas, fade in/out, LFO, *duck* tipo sidechain, *swell*, *trance gate* por pasos o puntos por compás, sobre volumen, pan, mute, envíos, quick controls, parámetros del instrumento o de cualquier plug-in), `clear_automation`, `set_automation_mode`

**Instrumentos y efectos por nombre** (Cubase 15+): `load_instrument`, `load_effect`, `create_instrument_track`, `search_plugins`, `list_plugin_slots`

**Transcripción polifónica**: `transcribe_polyphonic` pasa a MIDI un audio con acordes, bajo y melodía a la vez. Separa las partes, nombra los acordes por compás, exporta un `.mid` por partes y puede grabarlas directamente en tus pistas.

**Producción y referencia**: `produce_song` (tempo del género → pistas e instrumentos → batería, bajo, acordes y melodía grabados → loop → escucha y chequeo del género), `transcribe_drums`, `check_mix_against_genre`, `list_genre_profiles`. `transform_notes` añade *strum* y *stretch* al estilo Cubase 16.

**Diagnóstico y Cubase 16**: `run_selftest` comprueba cada función en tu Cubase y deshace los cambios que hace. `bind_new_command` añade cualquier comando nuevo (Cubase 16 o posteriores) sin esperar a una release.

**Avanzado**: `list_controls` y `set_control`, que dan acceso directo a cualquier control del puente

Recursos: `neocp://commands` y `neocp://drum-map`. Prompt: `produce_track`.

## Partes MIDI: leer, editar y humanizar

La API de Cubase (MIDI Remote + DirectAccess) **no expone el contenido de las partes** ni el número de pista de la lista de pistas. Lo que sí funciona es pasar por archivos `.mid`, y NeoCP lo organiza así (la pista original **nunca** se toca ni se borra):

1. `request_midi_export` lanza *Archivo > Exportar > Archivo MIDI*. Cubase abre un diálogo: **tú pulsas Guardar** (carpeta `Documentos\NeoCP\midi`).
2. **`audit_midi_file`** recorre todas las pistas del `.mid`, deduce el instrumento por el nombre (teclas, metal, saxo, cuerdas, bajo, batería...), mide lo mecánica que es cada parte (spread de velocity, % de notas clavadas en la rejilla, variación de duraciones, falta de CC11/CC1/CC64) y recomienda `humanize`, `partial`, `leave` (ya suena tocada) o `skip`, con los motivos y la llamada lista. Las partes que ya suenan humanas se dejan en paz.
   `read_midi_part(track="RHODES", from_bar=1, to_bar=8)` devuelve notas (altura, inicio en ticks y compás/tiempo, duración, velocity, canal) y controladores (CC1, CC11, CC64, pitch bend, aftertouch). `analyze_midi_file` da estadísticas: histograma de velocity, desviación respecto a la rejilla en ticks, duraciones, solapes, CC usados, rango de notas.
3. `midi_routing(track)` lee canal, entrada y salida MIDI de una pista MIDI o de instrumento; `copy_midi_routing(origen, destino)` los copia a otra pista (con `dry_run`, releído y deshacible con `undo`). Articulaciones y keyswitches no están en la API.
4. `humanize_midi_track(origen, style, intensity, seed, dry_run)`: estilos `rhodes` (teclas: velocity por frase y acento, micro-desfases y arpegiado de acordes, duraciones naturales, pedal CC64 que se levanta en los cambios de acorde) y `brass`/`viento metal`, `sax`/`saxo` (CC11 y CC1 con forma por frase, variación de velocity de ataque, legato entre notas ligadas, micro-timing, respiraciones). `intensity` 0–1; el mismo `seed` da siempre el mismo resultado; todo en rangos MIDI válidos. `edit_midi_notes` hace ediciones sueltas (velocity por tramos o curva, micro-timing ± ticks, duraciones y legato, curvas de CC: rampa, LFO, puntos) y `create_midi_track_from_notes` crea una pista desde una lista de notas.
5. Con `dry_run=True` (por defecto) solo se escribe el `.mid` nuevo y un informe. Con `dry_run=False` NeoCP lanza *Importar archivo MIDI* (**tú eliges el archivo y pulsas Abrir**, con la importación de tempo desactivada) y lo anota en `journal_history`. Después, `copy_midi_routing` deja la pista nueva con la misma salida y canal que la original. El tempo y el compás del archivo se conservan, así que la parte queda en la misma posición.

`undo` no puede borrar una pista importada (lo explica): usa *Editar > Deshacer* de Cubase. Si algo no es posible, las herramientas lo dicen y proponen la alternativa más cercana.

## Transcripción polifónica

Ejemplos de lo que se le puede pedir a Claude:
* *"Saca los acordes y el bajo de este audio y grábalos en las pistas Keys y Bass"*.
* *"Escucha los compases 1-8 del piano y pásalo a MIDI"*.

Cómo funciona, todo en numpy y sin modelos pesados:
1. Construye un espectrograma en escala de semitonos.
2. Aplica NMF con plantillas armónicas de las teclas del piano.
3. Detecta ataques con alta resolución temporal, para que las notas empiecen donde suenan y se separen las repetidas.
4. Elimina los falsos armónicos (octavas y quintas fantasma) y la fuga espectral en graves.

Precisión con señales de prueba:
* **Acordes con bajo**: 100 %.
* **Pad + melodía + percusión**: ~87 % de precisión y ~90 % de *recall*.

Funciona mejor con material limpio: piano, guitarra, pads o sintes. Con baterías fuertes o mezclas densas acierta menos; en esos casos conviene usar `threshold` y revisar el resultado.

## Automatización

`write_automation` funciona como un técnico moviendo el fader. Pone Cubase en *Auto-Latch*, arma la escritura de automatización de la pista y reproduce desde un poco antes del compás indicado. Mientras suena, envía la curva a 40 valores por segundo, cierra la escritura con *Punch Out* y deja la pista en modo *Read* para que oigas el resultado. Antes de grabar, `dry_run=True` enseña una vista previa de la curva sin tocar nada.

Algunos ejemplos de lo que se le puede pedir a Claude:
* *"Haz un fade in del pad de 8 compases desde el compás 1"*: `target="volume"`, `shape="fade_in"`.
* *"Bombeo tipo sidechain en el bajo, en cada negra, de 12 dB"*: `shape="duck"`, `depth=12`, `rate_beats=1`.
* *"Abre el filtro del synth del compás 17 al 25"*: `target="plugin:Retrologue/Cutoff"`, `shape="ramp"`, `start=0.1`, `end=0.9`.
* *"Panorama que vaya de lado a lado cada 2 compases"*: `target="pan"`, `shape="lfo"`, `rate_beats=8`.

Para pasar de dB a la posición del fader, NeoCP calibra la curva del fader una vez por sesión, en pocos segundos.

## Claude puede escuchar Cubase

Hay tres maneras, de menos a más configuración:

1. **`listen_to_meters`**: no necesita ninguna configuración. Reproduce y muestrea los medidores VU de cada pista, y dice cuál domina, cuál satura y cuál está en silencio.
2. **`listen_to_cubase`**: escucha el audio real. Coloca el cursor, reproduce N compases, graba la salida de Cubase y la analiza:
   * loudness integrado (LUFS, BS.1770 con gating), short-term, rango de loudness (LRA) y true peak (dBTP);
   * dinámica (factor de cresta, RMS, clipping, DC offset), imagen estéreo (correlación, ancho, compatibilidad mono);
   * equilibrio espectral por bandas, pendiente (tilt), resonancias con su nota musical;
   * tempo, **tonalidad**, **acordes con número de compás**;
   * **consejos de mezcla** concretos (por ejemplo, "resonancia en 312 Hz: recorte estrecho").

   Con `solo_track` escucha una sola pista. El audio se guarda como WAV, y `compare_to_reference` lo compara con un tema de referencia.
3. **`transcribe_audio`**: escucha el micrófono, o un archivo, y convierte una melodía tarareada, cantada o tocada en notas. Si se lo pides, las graba en una pista (`record_to_track`).

**Cómo llevar el audio de Cubase al servidor (solo para el punto 2):**
* **macOS**: instala [BlackHole 2ch](https://existential.audio/blackhole/). En Cubase, en *Studio → Audio Connections → Outputs*, crea un bus de salida hacia BlackHole y envíale el Stereo Out; también puedes crear un dispositivo multisalida (altavoces + BlackHole) en Configuración Audio MIDI.
* **Windows**: instala [VB-Audio Virtual Cable](https://vb-audio.com/Cable/) y crea en Cubase un bus de salida hacia "CABLE Input". El servidor escucha "CABLE Output".
* El servidor detecta solo los dispositivos loopback. Para fijar uno concreto, usa `NEOCP_LISTEN_DEVICE=<nombre>`.

El análisis es numpy puro y está verificado con señales de referencia. Un seno de 1 kHz a 0 dBFS en estéreo da 0,0 LUFS (el valor de la norma), y la progresión C–Am–F–G se reconoce como Do mayor con sus cuatro acordes.

## Cómo se escriben notas en Cubase

La MIDI Remote API **no** permite insertar eventos MIDI en las partes; es una limitación de Steinberg. `record_notes_to_track` lo resuelve como lo haría un músico:

1. selecciona la pista y la arma para grabar;
2. coloca el cursor con pre-roll;
3. opcionalmente sube el tempo (`speed=2` graba al doble de velocidad y las posiciones musicales no cambian) y empieza a grabar;
4. toca las notas por `NeoCP Notes` con temporización de alta precisión;
5. para, restaura el tempo y el armado, y si se pide, cuantiza (`quantize_after=True`).

Requisitos: **precount desactivado** y la entrada de la pista en *All MIDI Inputs* o en `NeoCP Notes`. Como alternativa, `export_midi_file` genera un `.mid` multipista en `~/Documents/NeoCP` para arrastrarlo al proyecto.

## Variables de entorno

| Variable | Por defecto | Uso |
|---|---|---|
| `NEOCP_WRITE_MODE` | `nrpn` | `sysex` hace que el script llame a `setProcessValue` en lugar de usar NRPN |
| `NEOCP_PORT_TO_CUBASE` / `_FROM_CUBASE` / `_NOTES` | nombres de arriba | nombres de los puertos |
| `NEOCP_RECORD_LATENCY_MS` | `0` | compensa la latencia al grabar notas |
| `NEOCP_EXPORT_DIR` | `~/Documents/NeoCP` | carpeta donde se exportan los `.mid` |

## Cubase 16

NeoCP funciona con **Cubase 16** (publicado el 4 de noviembre de 2026). Cubase 16 sigue usando la MIDI Remote API 1.3, así que todo lo de Cubase 15 sigue disponible. Además:
* **16 envíos por canal en Pro**: el script detecta cuántos tiene el host y los refleja todos (`set_send` de 0 a 15).
* **Comandos nuevos** de Cubase 16, como la separación en 6 stems, Strum, Stretch Selection o Instrument Stacks. Primero busca el nombre exacto en *Edit → Key Commands*. Después pide a Claude `bind_new_command("<categoría>", "<comando>")`, o desde el terminal:

  ```bash
  neocp-install --add-command "<Categoría>/<Comando>"
  ```

  Por último pulsa *Reload Scripts* en Cubase.
* `transform_notes` incluye `strum_beats` y `stretch_factor` para generar notas con el mismo efecto antes de grabarlas.

## Compatibilidad

* **Cubase / Nuendo 12** (API 1.0): mezclador, transporte y comandos. No hay callbacks de inactividad; se usa un modo alternativo.
* **13.0+** (API 1.1): todo salvo DirectAccess.
* **13.0.50+** (API 1.2): DirectAccess (árbol de objetos y parámetros de plug-ins).
* **15.0.20+** (API 1.3): carga de plug-ins, tipos de parámetro y `canPerform` en los comandos.

## Desarrollo

```bash
pip install -e ".[dev]"
```

Regenera el JS con el catálogo de comandos:

```bash
python scripts/build_midi_remote.py
```

Lanza los tests, que necesitan Node.js:

```bash
pytest
```

`tests/mock_cubase/harness.js` simula la MIDI Remote API y ejecuta **el script real**, de modo que los tests recorren toda la cadena: Python → SysEx/NRPN → script → "Cubase" → eventos → Python. El simulador no es Cubase: el comportamiento final hay que validarlo en un Cubase real. Si algo falla, el registro aparece en la consola de scripts de MIDI Remote (Script Console).

## Limitaciones conocidas (de la API de Cubase)

* No se pueden renombrar pistas ni escribir notas directamente; las notas se graban, como se explica arriba.
* Algunos comandos abren diálogos (por ejemplo, Añadir pista de instrumento o Importar MIDI).
* La API no expone el contenido de las partes MIDI ni el número de pista de la lista de pistas: se leen y escriben mediante archivos `.mid` (exportar / importar, con los dos diálogos de Cubase).
* La API no expone marcadores ni eventos del proyecto. Para navegar se usan los comandos `Locate Next Marker` y similares.
* El destino de un send puede no estar expuesto por DirectAccess: `send_destination` lo comprueba y lo dice.
* Con Cubase colgado o muy ocupado, las peticiones se encolan, se espacian y se reintentan solas; `bridge_health` dice si Cubase responde.

## Publicar una release (mantenedores)

Sube `__version__` en `neocp/__init__.py` y en `pyproject.toml`. Crea la etiqueta de versión:

```bash
git tag v1.0.1
```

Súbela a GitHub:

```bash
git push origin v1.0.1
```

El workflow `.github/workflows/release.yml` ejecuta los tests, construye el wheel y publica la release con los ZIP de macOS y Windows, el `.midiremote` y el script `.js`. Para generar los paquetes en local:

```bash
python -m build
```

```bash
python scripts/make_release.py
```

Licencia: MIT.
