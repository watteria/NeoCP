# NeoCP — AI co-producer for Cubase

Claude (or any MCP client) can now see, control and **listen to** Steinberg Cubase / Nuendo 12+.

## Install (2 minutes)
* **macOS**: download `NeoCP-<version>-macOS.zip`, unzip it and double-click **Install NeoCP (macOS).command**. If macOS blocks it, right-click → Open.
* **Windows**: download `NeoCP-<version>-Windows.zip`, unzip it and double-click **Install NeoCP (Windows).bat**. Then create 3 ports in loopMIDI: `NeoCP to Cubase`, `NeoCP from Cubase`, `NeoCP Notes`.
* Restart Claude Desktop and Cubase, then ask Claude: *"what's in my Cubase project?"*

The installer needs no admin rights and no pre-installed Python. Full guide (Spanish): `docs/CONFIGURAR_CUBASE.md`, inside the ZIP.

## New in 1.5.0 (probado en un Cubase 16 real con un proyecto de 251 canales)

Resumen: NeoCP ahora **se diagnostica solo** (`neocp doctor`), **sabe qué pistas están congeladas** y las descongela, **busca por qué va a tirones** la reproducción, **declara qué hace cada herramienta** para pedir menos permisos, **deshace** lo que escribe, compara A/B a ciegas, mide la consistencia de la voz, amplía sus unidades reales con perfiles propios y **ya no salta marcadores**. También **restaura una foto de la mezcla** (`restore_snapshot`, primero enseña qué cambiaría), **resume la sesión** (`session_summary`) y **aprende las unidades reales de un plugin nuevo** (`learn_parameter_scale`). 128 herramientas.

**Al actualizar:** el script de Cubase cambia de versión (1.5.0). Ejecuta `neocp-install`, pulsa **Reload Scripts** en el MIDI Remote Manager de Cubase y reinicia Claude Desktop; `neocp doctor` te dirá si el script cargado no coincide.


### Partes MIDI: leer, analizar, humanizar y copiar el enrutado (solo servidor)
* **`audit_midi_file`** (lectura): deduce la familia de instrumento por el nombre de cada pista y puntúa lo mecánica que es (0-100); recomienda humanizar, retocar solo algo o dejarla (una parte tocada a mano, como un Rhodes con velocity variada y fuera de rejilla, se deja). Percusión y batería nunca se humanizan.
* **`request_midi_export`, `read_midi_part`, `analyze_midi_file`** (lectura): Cubase no deja leer las partes por API, así que se exporta el MIDI (un diálogo de Cubase, tú pulsas Guardar) y se lee el `.mid`: notas con ticks y compás/tiempo, controladores, pitch bend, aftertouch y estadísticas (velocity, rejilla, duraciones, solapes, CC).
* **`humanize_midi_track`** (estilos `rhodes`, `brass`/`viento metal`, `sax`/`saxo`) y **`edit_midi_notes`**: generan una versión nueva en un `.mid` (con el tempo del proyecto) y un informe; `dry_run=True` por defecto; con `dry_run=False` lanzan *Importar archivo MIDI* (tú pulsas Abrir). La pista original nunca se modifica. Mismo `seed` = mismo resultado. **`create_midi_track_from_notes`** crea una pista desde una lista de notas y CC.
* **`midi_routing`** y **`copy_midi_routing`**: canal, entrada y salida MIDI de una pista MIDI/instrumento y copia a otra pista (con `dry_run`, verificada y deshacible).
* **`list_tracks` / `get_track_info`** devuelven `type` (`kind`: audio, midi, instrument, group, fx) y `mixer_index`. El número de la lista de pistas de Cubase no está en la API: se direcciona por nombre exacto o por índice del mezclador.

### Correcciones tras mezclar un proyecto real (solo servidor: no hace falta recargar el script de Cubase)
* **Panel A/B en modo audio:** el botón *Reproducir* ya no se queda muerto. Los clips se precargan, cada descarga se reintenta hasta 3 veces, `loaded` solo se marca cuando los dos están decodificados y cualquier error se muestra en pantalla (antes se perdía en silencio). El servidor del panel acepta ráfagas de conexiones (cola de 128) y cierra bien cada respuesta.
* **`ab_prepare` en modo live** arranca siempre en **A** (el proyecto no se toca hasta pulsar B); se comprueba releyendo Cubase, no el eco de la escritura.
* **`meter_window`** lee los dos medidores (4009 y 4012) y usa el que da señal; si todo sale a cero lo dice en `warning`.
* **`activity_map`** ya no recorre bancos de 32 pistas: lee los medidores de todos los canales en **una sola** reproducción. `dry_run` solo estima (no mueve cursor, banco ni transporte) y las canciones largas se hacen por trozos de ≤ 90 s con `resume=True`.
* **`get_chain`** da `active` por plugin (apagado con su botón ≠ bypass) y **`project_state_check`** avisa de plugins apagados en los buses master.
* **`bridge_health`**: `connected=false` justo tras arrancar el servidor significa «sin handshake todavía», no «Cubase caído»; ahora lo explica (`handshake_done`, `state`).

### Paneo, nombres de pista y cargas en la pista correcta (solo servidor)
* **`pan_overview`** (nueva, solo lectura): el paneo de **todas** las pistas de golpe (nombre, valor, `C` / `L45` / `R58` y el texto de Cubase), con `group='G - BONGOS'` (recursivo) o `names=[...]`. El paneo solo existe en el espejo de 32 pistas, así que recorre los bancos con límite de tiempo (`complete`, `next_page`).
* **`set_track_pan`** relee Cubase tras escribir y devuelve `label` calculado del valor; avisa si el texto de Cubase y el valor no coinciden (antes podía dar valor 0,5 y «R58» cuando lo real era L45).
* **Nombres de pista:** un nombre exacto (sin mayúsculas ni espacios sobrantes: `'AGOGO '`) gana a cualquier coincidencia parcial, esté en la página que esté; una coincidencia parcial solo vale si es única, y si hay varias da error con la lista de candidatos (antes cogía la primera parcial de la página actual: así acabó un EQ en otra pista). `select_track` **comprueba** que Cubase seleccionó esa pista y, si no, falla sin tocar nada.
* **`load_effect` / `load_instrument`** devuelven `target_channel` (leído de Cubase antes y después) y `selected_via`; sin `track` cargan en la pista seleccionada.
* **`write_automation` con `dry_run`** dice en qué canal escribiría (`channel`, `channel_index`) y el control exacto (`writes_to`).
* **`activity_map` con `resume=True`** continúa la pasada guardada sin importar el cursor ni el resto de argumentos.
* **Nombres repetidos y cambio de banco:** `pan_overview` avisa (`duplicate_names`, `warnings`) cuando varias pistas comparten nombre —el filtro `group` va por nombre y podía incluir copias que no cuelgan del grupo— y hay que distinguirlas por índice. `move_bank` espera a que lleguen los títulos del banco reiniciado antes de contar el primer salto: antes podía quedarse una página atrás y `get_track_info(158)` devolvía los datos de la pista 126. Además, tras `bank reset` el espejo seguía mostrando la página anterior con etiquetas de página 0 (`list_tracks` enseñaba como pista 0 la 128): ahora `move_bank` espera a que Cubase mande de verdad la primera página. Y como Cubase a veces se salta una página de más, `move_bank` ya no cuenta saltos: identifica la página por los **nombres** de las pistas, comparándolos con el orden de canales de Cubase (DirectAccess), corrige un salto de más o de menos y espera a que los nombres lleguen estables, `pan_overview` avanza con un solo «siguiente» por página (más rápido y verificado por nombres) y descarta los huecos fantasma al final (el espejo conserva los títulos viejos de las posiciones sin canal: en tu proyecto parecían pistas duplicadas).

### Panel A/B: descarga robusta de los clips
* El servidor sirvió bien los clips en todas las pruebas sin navegador (100 descargas seguidas y 100 en paralelo, con sondeo en paralelo, 0 errores); el fallo que se vio en el navegador (≈19 s y corte) apunta a algo entre el navegador y el servidor (por ejemplo un antivirus con escudo web). Por eso el panel **ya no depende de una descarga grande**: baja cada clip en **trozos de 96 KB**, con **tiempo límite de 5 s por intento**, **hasta 5 intentos**, comprobación del tamaño recibido y texto «Cargando audio… (intento 2/5)» en el botón. Los clips se precargan al abrir el panel.
* `ab_prepare` guarda siempre los dos clips como `A_<id>.wav` y `B_<id>.wav` (en modo ciego `1_` y `2_`) en la carpeta `ab_clips` de los resultados y devuelve las rutas en `files`; si el panel falla, el error las muestra.
* `set_object_parameter` con `display` de texto sobre un interruptor (`In`, `Out`, `Activo`…) avisa en `warnings` cuando Cubase no muestra ese valor, en vez de callar.

### Comandos de Cubase: una sola ejecución
* `transport next_marker` / `previous_marker` (y cualquier comando de Cubase) saltaban **a veces dos marcadores** en vez de uno. Comprobado en un proyecto real con 14 marcadores: tres pulsaciones cayeron en los compases 23, 31 y 47, saltándose el 7 y el 39. Los comandos se mandaban por NRPN, que llega en dos tramos (0 → 0,99 → 1), y Cubase podía ejecutarlos con los dos. Ahora todos los comandos van por la petición `cmd` del script, que los activa una sola vez.

### Pistas congeladas en las revisiones
* **`review_project`** y **`project_state_check`** avisan ahora de las pistas congeladas (qué pistas son y que sus plugins se pueden cambiar pero no se oye nada hasta descongelarlas con `unfreeze_track`). Si Cubase no contesta a esa consulta extra, la revisión sigue sin el aviso en vez de fallar.

### Perfiles de plugins en JSON
* Las escalas de plugins (dB, Hz, ms, %) ya no están escritas en el código: viven en `neocp/data/plugin_profiles.json` (Pro-Q 3, Pro-L 2, Pro-C 2, Blue Cat's Gain, con exactamente las mismas escalas de antes).
* **Plugins propios**: archivos `.json` en `Documents/NeoCP/profiles` (o `NEOCP_PROFILES`), con escalas `linear` o `log` y, si hace falta, bandas por tag. Se miran antes que los de serie y se recargan sin reiniciar.
* **`plugin_profiles`** lista los perfiles cargados y los archivos con errores; un perfil roto se salta y se avisa, nunca rompe NeoCP. `neocp doctor` también lo comprueba.
* Como siempre, cada resultado se verifica contra el display de Cubase: un perfil equivocado no puede escribir un valor erróneo sin que se note.

### Rendimiento: `diagnose_performance` (fase 1, solo lectura)
* Reparte la CPU de Cubase **por hebra** durante unos segundos (con `play=True` arranca la reproducción y la para al terminar). Una sola hebra cerca del 100 % de un núcleo es un camino serie (una pista, un grupo o la cadena del master) y causa cortes aunque la CPU total parezca baja.
* Lista los plugins de todas las pistas no congeladas y ordena las pistas por un peso **estimado** (instrumentos, reverbs de convolución, afinación, limitadores y multibandas pesan más; las pistas congeladas no cuentan). El peso solo ordena candidatos: la medida real es la CPU por hebra. En proyectos grandes se pagina con `offset`.
* No cambia nada del proyecto. La fase 2 medirá el efecto real de apagar candidatos.

### Diagnóstico: `neocp doctor`
* **`neocp doctor`** (también `neocp-doctor` y la herramienta MCP `doctor`): revisa en un informe qué falla y cómo arreglarlo. Comprueba la versión que corre y desde qué carpeta, **en qué archivo de configuración de Claude Desktop está NeoCP** (incluida la ubicación de la versión de la Microsoft Store, `Claude-Data`) y si el comando existe, procesos de Cubase, Voicemeeter y loopMIDI, **servidores NeoCP viejos que siguen vivos y ocupan los puertos MIDI**, si el script instalado en Cubase coincide con el de esta versión, puertos MIDI, dispositivos de audio de escucha y carpeta de exportación. Desde Claude añade el estado en vivo: versión del script, timeouts y si el cortacircuitos está abierto.
* No cambia nada; devuelve código de salida 1 si hay algún fallo.

### Diario de cambios y deshacer
* **Todo lo que NeoCP escribe en Cubase queda anotado** con el valor que había antes: parámetros de plugins y de canal, faders, panorama, mute, solo y envíos. Un paso = una llamada a una herramienta; si una llamada escribe el mismo parámetro muchas veces (por ejemplo la búsqueda de `set_object_parameter_units`), el paso guarda el primer "antes" y el último "después".
* **`journal_history`**: lo último que se ha cambiado, como "veu 2 / FabFilter Pro-C 2 / Threshold: -8.30 dB -> -12.00 dB". El diario se guarda también en `Documents/NeoCP/journal` y sobrevive a un reinicio del servidor.
* **`undo`**: deshace el último paso (o los N últimos, o uno concreto), relee cada valor y, si Cubase ha cambiado los ids, encuentra el canal y el plugin por su nombre. El propio deshacer es un paso: otro `undo` lo rehace. No cubre automatizaciones, plugins cargados ni pistas creadas (para eso, Ctrl+Z en Cubase).
* **`mix_snapshot` / `compare_mix_snapshots` / `list_mix_snapshots`**: foto de la mezcla (volumen, mute, solo, lectura de automatización y salida de todos los canales, más todos los parámetros de los plugins de los canales que elijas) y comparación con otra foto o con la mezcla actual, parámetro a parámetro. Sirve también para ver lo que se ha cambiado a mano.
* `run_selftest` no deja rastro en el diario (restaura todo lo que toca).

### Mute y solo: lo que realmente suena
* Comprobado en Cubase 16: con un solo activo, Cubase marca como "Enmudecer" a todos los canales que quedan fuera del solo, igual que un mute de verdad, y enciende el solo de todos los grupos por encima de la pista en solo. `project_state_check` lo tiene en cuenta: si hay un solo, lo dice primero y lista lo único que suena, y no llama "mute" a lo que solo está silenciado por el solo.
* Antes de grabar para un A/B, NeoCP comprueba que el canal que se va a cambiar suena; si no (un solo o un mute lo silencian), se para y explica por qué. `measure_song_loudness` y `listen_to_cubase` avisan si hay un solo activo, porque entonces la captura no es la mezcla completa.

### Comparación A/B con volumen igualado
* **`ab_prepare`**: prepara un A/B para decidir un cambio de oído. A = como está, B = con el cambio (uno o varios parámetros a la vez, en valor normalizado, texto del display o unidades reales).
* **Modo audio (por defecto)**: graba el mismo pasaje (desde el cursor, 8 s) una vez con A y otra con B. El panel reproduce las dos grabaciones en bucle y sincronizadas: al cambiar se oye la otra versión **al instante y en el mismo punto**, sin esperar a Cubase. El volumen se iguala bajando la más fuerte en el propio reproductor; tu mezcla no se toca. Cubase se queda como estaba hasta que decides.
* **Modo en vivo** (`mode="live"`): cambia los parámetros en Cubase mientras suena, para escuchas largas; el volumen se iguala con el fader del canal (si está en lectura de automatización, avisa y no lo toca).
* **Panel en el navegador**: dos botones grandes (teclas A, B y espacio) y "Me quedo con A / con B". Lo sirve el propio servidor de NeoCP en `127.0.0.1` con una clave aleatoria en la dirección.
* **Modo ciego** (`blind=True`): el panel muestra 1 y 2 en orden aleatorio (ni siquiera la dirección de cada grabación lo delata) y revela cuál era el cambio al decidir.
* Alternar no se anota en el diario; la decisión sí: si te quedas con B, `undo()` lo revierte. `ab_switch`, `ab_status`, `ab_finish` para manejarlo desde la conversación.
* El panel avisa a NeoCP mientras está sonando y `ab_prepare` se niega a grabar hasta que se pare: el bucle sale por el mismo dispositivo que se graba, y si no se mezclaba con la grabación de Cubase (se oían varios momentos de la canción solapados). Reproducir ya no puede montar dos bucles a la vez y el audio se corta al cerrar la pestaña.

### Pistas congeladas
* **`frozen_tracks`** dice qué pistas están congeladas en todo el proyecto (unas pocas peticiones). Una pista congelada deja leer y cambiar sus plugins, pero nada de lo que cambies se oye hasta descongelarla. Comprobado en Cubase 16.0.5: cada canal de audio tiene un parámetro `freeze` (etiqueta 4113) que marca "Activ." mientras está congelado, y su contenedor de inserts queda con "Activo" apagado.
* **`unfreeze_track`** descongela UNA pista. Pide la orden una sola vez y sin reintentos (repetirla la congelaría otra vez). Cubase abre un cuadro de confirmación en pantalla y no responde a NeoCP hasta que se acepta, así que la herramienta espera hasta `wait_s` segundos a que cambie el estado; si nadie acepta a tiempo lo dice y deja la petición pendiente. No queda en el diario de cambios. Congelar de nuevo no se ofrece a propósito: Cubase pregunta la duración de cola ("Opciones de congelar canal", 7 s por defecto) y renderiza el audio.
* **Aviso al escribir:** `set_object_parameter` avisa cuando el canal (dado por nombre) está congelado: el valor se escribe, pero no se oirá.

### Permisos: menos avisos
* Cada herramienta declara ahora si es **de solo lectura**, **de escritura** o **destructiva** (anotaciones estándar de MCP: `readOnlyHint`, `destructiveHint`, y `openWorldHint` siempre en falso, porque todo es local). El servidor no se concede permisos a sí mismo: lo que cambia es que el cliente puede agrupar las herramientas y tú dejas el grupo de solo lectura en "Permitir siempre" de una vez.
* Criterio conservador: es de solo lectura la que no cambia nada de Cubase ni mueve el transporte. Escuchar o medir con el proyecto sonando (`listen_to_channel`, `activity_map`, `meter_window`, `analyze_vocal_consistency`...) pone en solo o da a reproducir, así que cuenta como escritura. `list_tracks` y `mixer_overview` pueden cambiar la página del banco espejo del mezclador (una vista, no la mezcla) y cuentan como solo lectura.
* Las que escriben pero se pueden deshacer declaran `destructiveHint=false` de forma explícita: sin ello, MCP obliga al cliente a suponer que son destructivas.
* La clasificación vive en `neocp/permissions.py`. Un test falla si se añade una herramienta sin clasificar.

### Consistencia vocal
* **`analyze_vocal_consistency`**: mide una voz frase a frase y la compara consigo misma. El audio sale de un canal (se pone en solo y se graba, hasta 100 s por llamada) o de un archivo (un bounce de la voz).
* Por frase mide el volumen (LUFS), el pico y la dinámica, el equilibrio graves-medios frente a medios (150-400 Hz frente a 1-3 kHz) y la sibilancia (5-10 kHz frente a 200 Hz-4 kHz, media y ráfagas). No da nada por supuesto: son medidas, y las señales (`nivel_alto`, `nivel_bajo`, `graves_medios_altos`, `graves_medios_bajos`, `sibilancia_alta`) salen de comparar cada frase con la mediana de las frases de su misma sección.
* Las secciones se pasan como `[{"name": "ESTROFA", "start_bar": 47, "end_bar": 51}, ...]`. Una sección con una sola frase no se compara con nadie. Una voz sin pausas se parte cada `max_phrase_s` segundos por el punto más flojo.
* Cada sección informa del **rango** entre su frase más baja y su más alta (nivel, graves-medios, sibilancia) y avisa cuando supera la tolerancia. Hace falta porque con pocas frases la mediana queda a medio camino de todas y ninguna se marca sola, aunque entre ellas haya varios dB de diferencia.
* Devuelve sugerencias de texto para lo que el volumen no arregla (graves-medios, sibilancia) y una **propuesta** de volumen: puntos listos para `write_automation`, limitados a ±`max_gain_db` (3 dB por defecto). No escribe nada en Cubase.
* La lógica está en `neocp/vocal.py`, sin depender de Cubase; los tests usan voces sintéticas.

## New in 1.4.0 (everything learned mixing two real Cubase 16 projects)

### Large projects: bulk reads, a request queue, stable references
* **Bulk reads.** `get_param_all_channels` reads one parameter (e.g. `Salida`, tag 4102) of every channel in a few requests instead of ~100 calls. New script ops `da_channels`, `da_nodes`, `da_chain`.
* **Request queue.** At most `NEOCP_MAX_INFLIGHT` (2) requests in flight, `NEOCP_MIN_GAP_MS` (8 ms) apart; read-only requests are retried once after a timeout (`NEOCP_READ_RETRIES`); after `NEOCP_BREAKER_TIMEOUTS` (4) consecutive timeouts a circuit breaker pauses requests for a few seconds instead of piling more work onto a hung Cubase. `bridge_health` pings Cubase and says whether it is ok, slow, or not answering; `connection_status` includes the same counters.
* **Stable references.** `get_object_parameters`, `set_object_parameter` and the new tools accept a name instead of a numeric id: `"Lead Vocal"`, `"uid:<uid>"`, `"Lead Vocal/Pro-Q 3"` (`#2` for the second match). Cached ids are checked against Cubase before use, so renumbering after reopening the project is detected.
* **`get_chain(channel)`**: every insert with plug-in name, uid, bypass state and key parameters, in one call. `list_plugin_slots`/track names now search every bank page, not only the 32 mirrored tracks.
* **Writes that tell you when they fail.** `set_object_parameter` / `set_plugin_parameter` return `warnings` when the value was clamped (e.g. Blue Cat Gain to -60 dB), snapped to steps, or ignored because the channel is in automation Read mode.
* **Real units.** `set_object_parameter_units(object, tag, -2, "dB")`. Scale table for Pro-Q 3 (band gain/frequency/output), Pro-L 2 gain, Pro-C 2 threshold, Blue Cat's Gain; then Cubase's plain conversion (15+); then a bracketed search on the displayed number that starts from the current value (no sweep to the extremes). Always verified against the display; the original value is restored on failure.
* **`measure_song_loudness`**: whole song in one continuous capture: integrated / short-term / momentary LUFS, LRA, true peak over the whole file (it was limited to the first 300 s), a short-term timeline by bar, and the gain needed for -14 LUFS with the resulting true peak.
* **`activity_map`**: in which bars does each track make sound (from the track meters, no audio routing). `dry_run` estimates the time.
* **Transport / mixer.** `get_transport_state` verifies `playing` (fresh read + cursor movement) and reports a stale flag. `mixer_overview(page=N)` / `all_pages=True` instead of only the first 32 tracks.
* **`write_automation` fixes.** An explicit `curve="linear"` is honoured (before, a dB fade silently became exponential); `"bar"` points without `start_bar` no longer produce a flat line (window taken from the points); points outside the window are reported; plug-in targets accept real units for plug-ins in the scale table.
* `send_destination` probes whether DirectAccess exposes a send's destination and sets it when it does (untested on a real Cubase: reports clearly when it is not exposed).
* Not verified on real hardware: everything above is covered by tests against the mock Cubase; the plug-in container lookup in `da_chain` follows the layout seen on Cubase 16 (container found by name, fallback channel id + 11).

### Tempo changes, timecode displays, transport, audio-engine health
* **Bars follow tempo changes.** `set_position(bar=N)` used the tempo at the cursor, so in a song that goes 100 -> 150 BPM it landed in the wrong place. Now: if a Bars+Beats display exists (primary or secondary) Cubase resolves the bar itself; if both displays are time/timecode, bars are converted through the project's **tempo map**. New `get_tempo_map` tool (finds the tempo segments by probing the cursor, restores the cursor, cached 2 min). `measure_song_loudness`, `activity_map` and `listen_to_cubase` use it too (durations, bar numbers in the timelines and chord lists, end of song from a timecode right locator).
* **`set_position(position="109.1.1.0")` is always bars.beats.16ths.ticks**, also when the primary display is timecode (before it landed at 5:00).
* **Transport state settles.** `get_transport_state` waits until the pushed readings stop changing (no more stale cursor right after play/stop/locate), says that `tempo_bpm` is the tempo at the cursor, reports `tempo_track` / `tempo_range` once the map is known, and warns when the cursor is past the right locator.
* **`listen` / `listen_to_cubase` / `measure_song_loudness` detect audio-engine dropouts** (digital-silence gaps in the middle of the signal) and mostly-silent captures while playing, and say the measurement is not reliable (ASIO-Guard / CPU).
* **`system_load`** (CPU, memory, busiest processes, Cubase / Voicemeeter / audiodg) runs where the NeoCP server runs, i.e. on the Windows PC when started from Claude Code there, so Windows processes are visible. **`performance_probe`** searches the DirectAccess tree for Cubase's performance / ASIO-Guard meters and says plainly when they are not exposed.
* **`meter_window`**: held peak, average, RMS and active share per channel over a window, for any channel including buses and FX (not only the 32 mirrored tracks).
* **`listen_to_channel`**: solo one channel or bus, capture it, restore solo (refuses when other channels are already soloed).
* `get_object_parameters`: sorted by tag by default (Pro-Q 3's native order is scrambled) and `exact=True` for whole-title matches. `set_insert_state` documents (and reminds) that bypass does not release CPU, deactivate does.
* Still not possible from the API: fixing a send's destination (probe only) and reading Cubase's own Performance meter (use `system_load`).

### Reading state correctly (second round of feedback)
* **Writes return a re-read, not the echo.** `set_object_parameter` / `set_object_parameter_units` re-read the parameter ~100 ms after writing and answer with that (`value_source`), plus `on` for mute / solo / read flags. Before, the value just written was reported back as if it were the state (a muted kick was measured as active).
* **Title filters understand the Cubase language.** `get_object_parameters`, `get_param_all_channels` and `project_state_check` try the English, Spanish and German title of common controls together ("mute" also finds "Enmudecer"). When nothing matches, the answer says "0 matches, this is NOT off" and lists the object's real titles.
* **`project_state_check`**: what can be heard, for EVERY channel in a few requests: mute, solo, read-automation and output, channels silenced by a muted bus above them, channels routed straight to the main output. `review_project` now says it only sees the current bank of 32 tracks.
* `list_plugin_slots` returns the plug-in NAME of every slot. `list_tracks` waits for the page's names to settle (stale names from the previous page used to repeat) and reports `reached_page`. `find_host_objects` says whether the search was complete (`complete`, `stopped_by`) and accepts `max_nodes`.

### Verifying it on your Cubase
* `run_selftest` checks the 1.4.x features on the running Cubase (bulk reads, name/uid addressing, insert chain, send-destination and performance-meter probes, system load, bridge health, transport flag, tempo-map probe with cursor restore, `set_position(bar=9)`), and saves a JSON report (`report_file`) to send back or attach to an issue.

## New in 1.3.4
* Hardening: any unexpected error inside a tool now comes back to Claude as a readable message (type, cause and hint) instead of a bare "Error executing tool". For example, `list_audio_inputs` without the audio library installed used to fail like that.
* New test that calls all 87 tools (94 as of 1.4.0) through the MCP server with realistic arguments. The published wheel was also verified over real stdio with mcp 2.3.0 and 1.30.0.

## New in 1.3.3 (important fix)
* **Fix: every tool failed with "Error executing tool …"** with recent `mcp` versions (≥ 1.10, including 2.x). Tools return JSON text, but the SDK built an output schema from the `-> dict` annotations and rejected the result. Structured output is now disabled for NeoCP tools, with a fallback for older SDKs. Thanks for the detailed report.
* New tests call tools through the MCP server itself (as Claude does), and CI runs against both mcp 1.x and 2.x.

## New in 1.3.2
* Track names fall back to the object title sent with each channel's volume value, for hosts where channel title callbacks are not delivered. The self test now says whether the bank is empty or names are missing.

## New in 1.3.1
* `review_project`: instant project review without audio (forgotten solos and mutes, armed tracks, hot or unbalanced faders, everything centred, no sends, default tempo), with the tool that fixes each finding.

## New in 1.3 (Cubase 16 ready)
* **Cubase 16 support**: up to 16 sends per channel (Pro), and `bind_new_command` / `neocp-install --add-command "Category/Command"` to bind any new key command (stem separation, Strum, Stretch Selection, Instrument Stacks...) without waiting for a release.
* **Self test** (`run_selftest`, `neocp-install --selftest`): checks every feature on your setup with reversible writes, and switches to SysEx writes automatically if NRPN does not reach Cubase.
* **Drums to MIDI** (`transcribe_drums`): kick, snare, closed and open hi-hat, with step grid and swing; records into a drum track.
* **Genre mix profiles** (`check_mix_against_genre`, 15 genres) and `produce_song`, an end-to-end producer (tempo → tracks and instruments → parts recorded → loop → listen and genre check).
* `transform_notes`: Strum and Stretch (Cubase 16 style). New MCP prompts: `mix_check`, `transcribe_reference`.
* Fixes from a code review: mixer bank moves are verified with Cubase (never writes to the wrong track), resync after a script reload, tool calls serialised, note recording and automation timing anchored to the start command, robust parsing of Cubase values (`-oo dB`, `kHz`), positions with carry, working Cubase 12 fallback, and installer hardening.

## New in 1.2
* **Polyphonic transcription** (`transcribe_polyphonic`): turns audio with chords, bass and melody into MIDI, split into parts with chord names per half bar. Exports a MIDI file or records the parts straight into Cubase tracks. Uses harmonic-template NMF, high-resolution onsets and ghost-note removal, all numpy, no ML models.

## New in 1.1
* **Automation writing** (`write_automation`): ramps, fades, LFO, sidechain-style ducking, swells, trance gates and breakpoints on volume, pan, mute, sends, quick controls, instrument parameters or any plug-in parameter. It is performed in real time with Auto-Latch and the track is left in Read mode.
* **Instruments and effects by name** (Cubase 15+): `load_instrument`, `load_effect`, `create_instrument_track`, `search_plugins`, `list_plugin_slots`.

## What's inside (128 tools)
* Live, two-way control through a MIDI Remote script: transport, tempo, locators, a 32-channel mixer with real dB values, sends, EQ, pre-filter, strip modules, inserts, instrument, quick controls and Control Room.
* All 1454 Cubase key commands, with search.
* DirectAccess (Cubase 13.0.50+): read and set any plug-in parameter by name. Load plug-ins on Cubase 15+.
* Music generation: chords and roman numerals, 15 drum styles, bass lines, arpeggios, melodies and song sketches, recorded straight into tracks or exported as MIDI.
* **Listening**: loudness (LUFS), true peak, spectrum, resonances, key, chords, tempo, song structure, spectrogram images, reference comparison, and hum → notes transcription.
* **Closed-loop mixing**: gain staging, resonance notching and master loudness matching (listen → adjust → listen again).

## Assets
| File | What it is |
|---|---|
| `NeoCP-*-macOS.zip` / `NeoCP-*-Windows.zip` | One-click installers + wheel + docs |
| `neocp-*.whl`, `neocp-*.tar.gz` | Python package (`uv tool install` / `pip install`) |
| `NeoCP_Bridge.midiremote` | Cubase MIDI Remote package (MIDI Remote Manager → Import Script) |
| `NeoCP_Bridge.js` | Raw MIDI Remote script |
