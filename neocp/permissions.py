"""Clasificación de las herramientas MCP: solo lectura, escritura o destructiva.

El servidor no puede (ni debe) decidir qué se permite sin preguntar: eso lo guarda cada cliente, y el usuario lo
concede él. Lo que sí puede hacer es DECIR qué hace cada herramienta con las anotaciones estándar de MCP:

* `readOnlyHint`: no cambia nada del proyecto ni del transporte de Cubase.
* `destructiveHint`: puede borrar o sobrescribir algo que no se recupera solo.
* `openWorldHint`: siempre False, todo es local (Cubase, tu disco).

Ojo: en MCP, si una herramienta no es de solo lectura y no declara `destructiveHint`, el cliente debe suponer que
SÍ es destructiva. Por eso las que escriben pero se pueden deshacer declaran `destructiveHint=False` de forma
explícita.

Con esto, un cliente puede agrupar las herramientas ("solo lectura" frente a "escritura") y el usuario deja el
grupo de lectura en "Permitir siempre" de una vez, sin ir herramienta por herramienta.

Criterio (conservador): solo es de solo lectura la que no cambia nada en Cubase ni mueve el transporte.
* Escuchar, grabar o medir con el proyecto sonando (`listen_to_channel`, `activity_map`, `meter_window`,
  `measure_song_loudness`...) pone en solo, mueve el cursor o da a reproducir: escritura, no lectura.
* `list_tracks` y `mixer_overview` pueden mover la PÁGINA del banco espejo del mezclador (es una vista, no la
  mezcla; `mixer_overview` la devuelve a su sitio) y se consideran de solo lectura. Es la única licencia.
* Una herramienta con varios modos (leer un archivo o escuchar el proyecto) cuenta por su modo más intrusivo.

Una herramienta nueva sin clasificar hace fallar `tests/test_permissions.py`: hay que decidir dónde va.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

READ_ONLY = frozenset({
    # estado y diagnóstico
    "connection_status", "doctor", "plugin_profiles", "system_load", "performance_probe", "bridge_health", "get_session_info",
    "get_track_info", "get_selected_track_info", "review_project", "get_transport_state", "get_meters",
    "list_tracks", "mixer_overview", "project_state_check", "journal_history", "list_audio_inputs",
    # buscar y leer objetos de Cubase
    "search_commands", "list_command_categories", "explore_host_objects", "find_host_objects",
    "get_object_parameters", "get_param_all_channels", "get_chain", "list_controls", "list_available_plugins",
    "list_plugin_slots", "search_plugins",
    # instantáneas y A/B (solo consultan)
    "list_mix_snapshots", "compare_mix_snapshots", "ab_status", "session_summary",
    # análisis de archivos ya grabados y teoría musical (no tocan Cubase)
    "analyze_audio_file", "compare_to_reference", "show_spectrogram", "list_genre_profiles",
    "music_theory", "generate_chord_progression", "generate_bassline", "generate_arpeggio", "generate_melody",
    "transform_notes", "generate_drum_pattern", "frozen_tracks", "pan_overview",
    "read_midi_part", "analyze_midi_file", "audit_midi_file", "midi_routing",
})

# Escriben (valores, selección, transporte, archivos) pero se pueden deshacer: destructiveHint=False.
WRITES = frozenset({
    "reconnect", "run_selftest", "get_tempo_map", "diagnose_performance", "transport", "set_tempo", "set_position", "set_loop_range",
    "set_cycle", "set_metronome", "select_track", "set_track_volume", "set_track_pan", "set_track_state",
    "set_send", "bank", "create_track", "bind_new_command", "set_quantize_grid", "set_eq_band", "set_pre_filter",
    "set_strip_module", "set_insert_state", "set_instrument_parameter", "instrument_parameter_bank",
    "set_quick_control", "set_object_parameter", "set_plugin_parameter", "load_plugin",
    "set_object_parameter_units", "send_destination", "control_room", "set_control", "export_midi_file",
    "play_notes", "stop_notes", "record_notes_to_track", "create_song_sketch", "mix_snapshot", "restore_snapshot", "learn_parameter_scale", "ab_prepare",
    "ab_switch", "ab_finish", "request_midi_export", "copy_midi_routing", "humanize_midi_track", "edit_midi_notes",
    "create_midi_track_from_notes", "set_automation_mode", "produce_song", "unfreeze_track", "load_instrument", "load_effect", "create_instrument_track",
    # escuchan con el proyecto sonando (solo, cursor, reproducir) o con varios modos
    "listen", "listen_to_cubase", "listen_to_channel", "listen_to_meters", "meter_window",
    "measure_song_loudness", "activity_map", "analyze_vocal_consistency", "check_mix_against_genre",
    "transcribe_audio", "transcribe_polyphonic", "transcribe_drums", "analyze_song_structure",
    # mezclan en bucle cerrado (cada paso queda en el diario y `undo` lo revierte)
    "gain_stage_tracks", "fix_resonances", "match_loudness", "auto_mix_pass",
})

# Pueden borrar o sobrescribir algo que el diario de cambios no recupera por sí solo.
DESTRUCTIVE = frozenset({
    "undo", "clear_automation", "write_automation", "remove_plugin", "track_operation", "execute_command",
    "project_action",  # atajos de edición: delete, cut, render in place, export...
})


def classify(name: str) -> Optional[str]:
    """'read_only' | 'write' | 'destructive', o None si la herramienta no está clasificada."""
    if name in READ_ONLY:
        return "read_only"
    if name in WRITES:
        return "write"
    if name in DESTRUCTIVE:
        return "destructive"
    return None


def annotations_for(name: str) -> Optional[Any]:
    """`ToolAnnotations` de MCP para la herramienta, o None si esta versión de `mcp` no los tiene."""
    kind = classify(name)
    if kind is None:
        return None
    try:
        from mcp.types import ToolAnnotations
    except ImportError:  # mcp muy antiguo
        return None
    return ToolAnnotations(readOnlyHint=(kind == "read_only"), destructiveHint=(kind == "destructive"),
                           openWorldHint=False)


def summary() -> Dict[str, int]:
    return {"read_only": len(READ_ONLY), "write": len(WRITES), "destructive": len(DESTRUCTIVE)}
