"""Leer, analizar, editar y humanizar archivos MIDI (.mid) de partes que ya existen en Cubase.

La API de Cubase (MIDI Remote + DirectAccess) NO expone el contenido de las partes MIDI: solo se pueden leer y
escribir parámetros del mezclador. El camino que sí funciona es pasar por archivos: Cubase exporta el proyecto a
.mid (File > Export > MIDI File), aquí se lee, se humaniza y se escribe un .mid nuevo que Cubase importa como pista
nueva (File > Import > MIDI File). Este módulo es solo la parte de archivos: no necesita Cubase.

Convenciones: ticks absolutos desde el inicio del proyecto (como en el .mid), compases y tiempos desde 1, canales
MIDI 1-16 hacia fuera (0-15 dentro de mido).
"""
from __future__ import annotations

import bisect
import math
import random
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def note_name(p: int) -> str:
    return f"{NOTE_NAMES[p % 12]}{p // 12 - 1}"


def _clamp(v: float, lo: int, hi: int) -> int:
    return int(max(lo, min(hi, round(v))))


# ---------------------------------------------------------------------------------------------- tiempo

class TimeMap:
    """Tempo y compás del archivo: ticks <-> compás/tiempo/segundos."""

    def __init__(self, ppq: int, tempos: Sequence[Tuple[int, float]], sigs: Sequence[Tuple[int, int, int]]):
        self.ppq = int(ppq)
        self.tempos = sorted(tempos) or [(0, 120.0)]
        if self.tempos[0][0] != 0:
            self.tempos.insert(0, (0, self.tempos[0][1]))
        self.sigs = sorted(sigs) or [(0, 4, 4)]
        if self.sigs[0][0] != 0:
            self.sigs.insert(0, (0, self.sigs[0][1], self.sigs[0][2]))
        # tick de inicio de cada compás con su cambio de compás
        self._sig_ticks = [s[0] for s in self.sigs]
        self._bar_at_sig: List[int] = []  # compás (desde 1) en que empieza cada cambio
        bar = 1
        for i, (t, n, d) in enumerate(self.sigs):
            if i:
                pt, pn, pd = self.sigs[i - 1]
                ticks_bar = self.ppq * 4 * pn // pd
                bar += (t - pt) // max(1, ticks_bar)
            self._bar_at_sig.append(bar)

    def _sig_index(self, tick: int) -> int:
        return max(0, bisect.bisect_right(self._sig_ticks, tick) - 1)

    def bar_ticks(self, tick: int = 0) -> int:
        _, n, d = self.sigs[self._sig_index(tick)]
        return max(1, self.ppq * 4 * n // d)

    def beat_ticks(self, tick: int = 0) -> int:
        _, n, d = self.sigs[self._sig_index(tick)]
        return max(1, self.ppq * 4 // d)

    def bar_beat(self, tick: int) -> Tuple[int, float]:
        i = self._sig_index(tick)
        t0, n, d = self.sigs[i]
        bt = max(1, self.ppq * 4 // d)
        bar_t = bt * n
        off = tick - t0
        bar = self._bar_at_sig[i] + off // bar_t
        beat = 1.0 + (off % bar_t) / bt
        return int(bar), round(beat, 3)

    def tick_of_bar(self, bar: float) -> int:
        """Tick del inicio de `bar` (admite decimales: 2.5 = mitad del compás 2)."""
        b = float(bar)
        i = 0
        for k, bb in enumerate(self._bar_at_sig):
            if bb <= b:
                i = k
        t0, n, d = self.sigs[i]
        bar_t = max(1, self.ppq * 4 * n // d)
        return int(round(t0 + (b - self._bar_at_sig[i]) * bar_t))

    def seconds(self, tick: int) -> float:
        s = 0.0
        prev_t, prev_bpm = self.tempos[0]
        for t, bpm in self.tempos[1:]:
            if t >= tick:
                break
            s += (t - prev_t) / self.ppq * 60.0 / prev_bpm
            prev_t, prev_bpm = t, bpm
        return s + (tick - prev_t) / self.ppq * 60.0 / prev_bpm

    def bpm_at(self, tick: int) -> float:
        i = max(0, bisect.bisect_right([t for t, _ in self.tempos], tick) - 1)
        return self.tempos[i][1]


# ---------------------------------------------------------------------------------------------- lectura

def read_smf(path: str) -> Dict[str, Any]:
    """Lee un .mid. Devuelve {path, ppq, format, tempos, time_signatures, tracks: [...]}. Cada pista:
    {index, name, channels, program, notes, controllers, pitchbend, aftertouch}, con ticks absolutos."""
    import mido

    mid = mido.MidiFile(str(path))
    ppq = mid.ticks_per_beat
    tempos: List[Tuple[int, float]] = []
    sigs: List[Tuple[int, int, int]] = []
    raw_tracks = []
    for idx, tr in enumerate(mid.tracks):
        tick = 0
        name = ""
        pending: Dict[Tuple[int, int], List[Dict[str, Any]]] = {}
        notes: List[Dict[str, Any]] = []
        ccs: List[Dict[str, Any]] = []
        bends: List[Dict[str, Any]] = []
        ats: List[Dict[str, Any]] = []
        programs: List[int] = []
        chans = set()
        for msg in tr:
            tick += msg.time
            if msg.is_meta:
                if msg.type == "track_name" and not name:
                    name = (msg.name or "").strip()
                elif msg.type == "set_tempo":
                    tempos.append((tick, round(mido.tempo2bpm(msg.tempo), 4)))
                elif msg.type == "time_signature":
                    sigs.append((tick, msg.numerator, msg.denominator))
                continue
            t = msg.type
            if t == "note_on" and msg.velocity > 0:
                n = {"pitch": msg.note, "start_tick": tick, "velocity": msg.velocity, "channel": msg.channel + 1}
                pending.setdefault((msg.channel, msg.note), []).append(n)
                notes.append(n)
                chans.add(msg.channel + 1)
            elif t in ("note_off", "note_on"):
                stack = pending.get((msg.channel, msg.note))
                if stack:
                    n = stack.pop(0)
                    n["duration_ticks"] = max(1, tick - n["start_tick"])
            elif t == "control_change":
                ccs.append({"tick": tick, "channel": msg.channel + 1, "cc": msg.control, "value": msg.value})
                chans.add(msg.channel + 1)
            elif t == "pitchwheel":
                bends.append({"tick": tick, "channel": msg.channel + 1, "value": msg.pitch})
            elif t in ("aftertouch", "polytouch"):
                a = {"tick": tick, "channel": msg.channel + 1, "value": msg.value}
                if t == "polytouch":
                    a["pitch"] = msg.note
                ats.append(a)
            elif t == "program_change":
                programs.append(msg.program)
        for n in notes:  # notas sin note_off: hasta el final de la pista
            n.setdefault("duration_ticks", max(1, tick - n["start_tick"]))
        raw_tracks.append({"index": idx, "name": name, "channels": sorted(chans), "program": programs[0] if programs else None,
                           "notes": sorted(notes, key=lambda x: (x["start_tick"], x["pitch"])),
                           "controllers": ccs, "pitchbend": bends, "aftertouch": ats})
    tm = TimeMap(ppq, tempos, sigs)
    out_tracks = []
    for t in raw_tracks:
        if not (t["notes"] or t["controllers"] or t["pitchbend"] or t["aftertouch"]):
            continue  # pista de tempo / metadatos
        out_tracks.append(t)
    return {"path": str(path), "ppq": ppq, "format": mid.type, "tempos": tm.tempos, "time_signatures": tm.sigs,
            "tracks": out_tracks, "_timemap": tm}


def describe_event_times(track: Dict[str, Any], tm: TimeMap, include_seconds: bool = False) -> Dict[str, Any]:
    """Copia de la pista con compás/tiempo (y segundos) añadidos a cada evento, lista para devolver en JSON."""
    def stamp(e: Dict[str, Any], key: str) -> Dict[str, Any]:
        bar, beat = tm.bar_beat(e[key])
        o = {**e, "bar": bar, "beat": beat}
        if include_seconds:
            o["seconds"] = round(tm.seconds(e[key]), 3)
        return o

    notes = []
    for n in track["notes"]:
        o = stamp(n, "start_tick")
        o["name"] = note_name(n["pitch"])
        o["duration_beats"] = round(n["duration_ticks"] / tm.ppq, 4)
        notes.append(o)
    return {"index": track["index"], "name": track["name"], "channels": track["channels"], "program": track["program"],
            "notes": notes, "controllers": [stamp(c, "tick") for c in track["controllers"]],
            "pitchbend": [stamp(c, "tick") for c in track["pitchbend"]],
            "aftertouch": [stamp(c, "tick") for c in track["aftertouch"]]}


def pick_track(smf: Dict[str, Any], track: Any) -> Dict[str, Any]:
    """Pista del .mid por nombre (exacto sin mayúsculas ni espacios sobrantes; si no, parcial único) o por número
    (posición en el archivo, desde 0)."""
    tracks = smf["tracks"]
    if not tracks:
        raise ValueError("the .mid has no tracks with notes or controllers")
    if isinstance(track, int) or (isinstance(track, str) and track.strip().isdigit()):
        i = int(track)
        for t in tracks:
            if t["index"] == i:
                return t
        raise ValueError(f"the .mid has no track number {i}; tracks: " + _track_list(tracks))
    want = " ".join(str(track or "").split()).casefold()
    norm = [(" ".join(t["name"].split()).casefold(), t) for t in tracks]
    exact = [t for n, t in norm if n == want]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise ValueError(f"'{track}' matches {len(exact)} tracks of the .mid (same name); use the number: " + _track_list(tracks))
    part = [t for n, t in norm if want and want in n]
    if len(part) == 1:
        return part[0]
    if not part:
        raise ValueError(f"no track named '{track}' in the .mid; tracks: " + _track_list(tracks))
    raise ValueError(f"'{track}' matches several tracks of the .mid: " + _track_list(part))


def _track_list(tracks: Sequence[Dict[str, Any]]) -> str:
    return ", ".join(f"{t['name'] or '(no name)'} (#{t['index']})" for t in tracks[:40])


def filter_bars(track: Dict[str, Any], tm: TimeMap, from_bar: Optional[float], to_bar: Optional[float]) -> Dict[str, Any]:
    """Pista con solo los eventos desde el inicio de `from_bar` hasta el final de `to_bar` (incluido)."""
    lo = tm.tick_of_bar(from_bar) if from_bar is not None else 0
    hi = tm.tick_of_bar(float(to_bar) + 1) if to_bar is not None else 1 << 60
    keep = lambda e, k: lo <= e[k] < hi  # noqa: E731
    return {**track, "notes": [n for n in track["notes"] if keep(n, "start_tick")],
            "controllers": [c for c in track["controllers"] if keep(c, "tick")],
            "pitchbend": [c for c in track["pitchbend"] if keep(c, "tick")],
            "aftertouch": [c for c in track["aftertouch"] if keep(c, "tick")]}


# ---------------------------------------------------------------------------------------------- análisis

def analyze_track(track: Dict[str, Any], tm: TimeMap, grid_division: int = 16) -> Dict[str, Any]:
    """Estadísticas de una pista: notas, velocity, timing frente a la rejilla, duraciones, solapes, CC."""
    notes = track["notes"]
    ppq = tm.ppq
    out: Dict[str, Any] = {"name": track["name"], "notes": len(notes), "channels": track["channels"]}
    if not notes:
        out.update({"controllers": _cc_usage(track), "note": "no notes"})
        return out
    pitches = [n["pitch"] for n in notes]
    vels = [n["velocity"] for n in notes]
    out["pitch_range"] = {"low": min(pitches), "high": max(pitches), "low_name": note_name(min(pitches)),
                          "high_name": note_name(max(pitches))}
    mean_v = sum(vels) / len(vels)
    sd_v = math.sqrt(sum((v - mean_v) ** 2 for v in vels) / len(vels))
    hist = [0] * 8
    for v in vels:
        hist[min(7, (v - 1) // 16)] += 1
    out["velocity"] = {"min": min(vels), "max": max(vels), "mean": round(mean_v, 1), "stdev": round(sd_v, 1),
                       "histogram": {f"{i * 16 + 1}-{i * 16 + 16}": c for i, c in enumerate(hist)}}
    grid = max(1, int(round(ppq * 4 / max(1, grid_division))))
    devs = []
    for n in notes:
        t = n["start_tick"]
        nearest = int(round(t / grid)) * grid
        devs.append(t - nearest)
    absd = [abs(d) for d in devs]
    out["timing"] = {"grid": f"1/{grid_division} ({grid} ticks)", "ppq": ppq,
                     "mean_abs_deviation_ticks": round(sum(absd) / len(absd), 2), "max_deviation_ticks": max(absd),
                     "mean_signed_deviation_ticks": round(sum(devs) / len(devs), 2),
                     "on_grid_pct": round(100.0 * sum(1 for d in absd if d <= max(1, ppq // 240)) / len(absd), 1),
                     "early_pct": round(100.0 * sum(1 for d in devs if d < -1) / len(devs), 1),
                     "late_pct": round(100.0 * sum(1 for d in devs if d > 1) / len(devs), 1)}
    durs = [n["duration_ticks"] / ppq for n in notes]
    out["durations_beats"] = {"min": round(min(durs), 3), "mean": round(sum(durs) / len(durs), 3), "max": round(max(durs), 3)}
    # solapes: misma altura que se solapa consigo misma, y notas que empiezan antes de acabar la anterior
    same = 0
    over = 0
    by_pitch: Dict[Tuple[int, int], int] = {}
    last_end = None
    for n in sorted(notes, key=lambda x: (x["start_tick"], x["pitch"])):
        key = (n["channel"], n["pitch"])
        if key in by_pitch and by_pitch[key] > n["start_tick"]:
            same += 1
        by_pitch[key] = n["start_tick"] + n["duration_ticks"]
        if last_end is not None and n["start_tick"] < last_end - 1:
            over += 1
        last_end = max(last_end or 0, n["start_tick"] + n["duration_ticks"])
    # polifonía máxima
    ev = []
    for n in notes:
        ev.append((n["start_tick"], 1))
        ev.append((n["start_tick"] + n["duration_ticks"], -1))
    cur = mx = 0
    for _, d in sorted(ev, key=lambda e: (e[0], e[1])):
        cur += d
        mx = max(mx, cur)
    out["overlaps"] = {"same_pitch_overlaps": same, "notes_starting_before_previous_ends": over, "max_polyphony": mx}
    out["controllers"] = _cc_usage(track)
    first, last = notes[0], max(notes, key=lambda n: n["start_tick"] + n["duration_ticks"])
    out["span"] = {"first_bar": tm.bar_beat(first["start_tick"])[0],
                   "last_bar": tm.bar_beat(last["start_tick"] + last["duration_ticks"])[0]}
    return out


def _cc_usage(track: Dict[str, Any]) -> Dict[str, Any]:
    use: Dict[str, Any] = {}
    for c in track["controllers"]:
        u = use.setdefault(str(c["cc"]), {"count": 0, "min": 127, "max": 0})
        u["count"] += 1
        u["min"] = min(u["min"], c["value"])
        u["max"] = max(u["max"], c["value"])
    return {"cc": use, "pitchbend_events": len(track["pitchbend"]), "aftertouch_events": len(track["aftertouch"])}


# ---------------------------------------------------------------------------------------------- escritura

def write_smf(path: str, tracks: Sequence[Dict[str, Any]], ppq: int, tempos: Sequence[Tuple[int, float]],
              sigs: Sequence[Tuple[int, int, int]]) -> str:
    """Escribe un .mid tipo 1: pista de tempo/compás + una pista por entrada de `tracks`
    ({name, notes, controllers, pitchbend, aftertouch, program, channel}). Mismo formato de eventos que read_smf."""
    import mido

    mid = mido.MidiFile(type=1, ticks_per_beat=int(ppq))
    meta = mido.MidiTrack()
    ev: List[Tuple[int, int, Any]] = []
    for t, bpm in (tempos or [(0, 120.0)]):
        ev.append((int(t), 0, mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(bpm))))
    for t, n, d in (sigs or [(0, 4, 4)]):
        ev.append((int(t), 0, mido.MetaMessage("time_signature", numerator=n, denominator=d)))
    _append_sorted(meta, ev)
    mid.tracks.append(meta)
    for tr in tracks:
        mt = mido.MidiTrack()
        events: List[Tuple[int, int, Any]] = [(0, -1, mido.MetaMessage("track_name", name=str(tr.get("name") or "NeoCP")))]
        default_ch = int(tr.get("channel", 1)) - 1
        if tr.get("program") is not None:
            events.append((0, 0, mido.Message("program_change", program=_clamp(tr["program"], 0, 127), channel=default_ch)))
        for n in tr.get("notes", []):
            ch = int(n.get("channel", default_ch + 1)) - 1
            on = max(0, int(n["start_tick"]))
            off = on + max(1, int(n["duration_ticks"]))
            events.append((on, 2, mido.Message("note_on", note=_clamp(n["pitch"], 0, 127), velocity=_clamp(n["velocity"], 1, 127), channel=ch)))
            events.append((off, 0, mido.Message("note_off", note=_clamp(n["pitch"], 0, 127), velocity=0, channel=ch)))
        for c in tr.get("controllers", []):
            ch = int(c.get("channel", default_ch + 1)) - 1
            events.append((max(0, int(c["tick"])), 1, mido.Message("control_change", control=_clamp(c["cc"], 0, 127),
                                                                  value=_clamp(c["value"], 0, 127), channel=ch)))
        for c in tr.get("pitchbend", []):
            ch = int(c.get("channel", default_ch + 1)) - 1
            events.append((max(0, int(c["tick"])), 1, mido.Message("pitchwheel", pitch=_clamp(c["value"], -8192, 8191), channel=ch)))
        for c in tr.get("aftertouch", []):
            ch = int(c.get("channel", default_ch + 1)) - 1
            if "pitch" in c:
                events.append((max(0, int(c["tick"])), 1, mido.Message("polytouch", note=_clamp(c["pitch"], 0, 127),
                                                                      value=_clamp(c["value"], 0, 127), channel=ch)))
            else:
                events.append((max(0, int(c["tick"])), 1, mido.Message("aftertouch", value=_clamp(c["value"], 0, 127), channel=ch)))
        _append_sorted(mt, events)
        mid.tracks.append(mt)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    mid.save(str(path))
    return str(path)


def _append_sorted(track: Any, events: List[Tuple[int, int, Any]]) -> None:
    events.sort(key=lambda e: (e[0], e[1]))
    last = 0
    for tick, _, msg in events:
        track.append(msg.copy(time=tick - last))
        last = tick
    import mido
    track.append(mido.MetaMessage("end_of_track", time=0))


# ---------------------------------------------------------------------------------------------- limpieza

def sanitize(track: Dict[str, Any], tm: TimeMap) -> Dict[str, Any]:
    """Deja la pista en rangos MIDI válidos: ticks >= 0, duración >= 1/64 de negota, velocity 1-127, CC 0-127,
    sin solapes de la misma altura y canal, ordenada."""
    min_dur = max(1, tm.ppq // 16)
    notes = []
    for n in track["notes"]:
        notes.append({**n, "pitch": _clamp(n["pitch"], 0, 127), "velocity": _clamp(n["velocity"], 1, 127),
                      "start_tick": max(0, int(n["start_tick"])), "duration_ticks": max(min_dur, int(n["duration_ticks"]))})
    notes.sort(key=lambda x: (x["start_tick"], x["pitch"]))
    last: Dict[Tuple[int, int], Dict[str, Any]] = {}
    for n in notes:
        k = (n["channel"], n["pitch"])
        p = last.get(k)
        if p is not None and p["start_tick"] + p["duration_ticks"] > n["start_tick"]:
            p["duration_ticks"] = max(1, n["start_tick"] - p["start_tick"])
        last[k] = n
    notes = [n for n in notes if n["duration_ticks"] >= 1]
    ccs = [{**c, "tick": max(0, int(c["tick"])), "value": _clamp(c["value"], 0, 127)} for c in track["controllers"]]
    ccs.sort(key=lambda c: (c["tick"], c["cc"]))
    bends = [{**c, "tick": max(0, int(c["tick"])), "value": _clamp(c["value"], -8192, 8191)} for c in track["pitchbend"]]
    ats = [{**c, "tick": max(0, int(c["tick"])), "value": _clamp(c["value"], 0, 127)} for c in track["aftertouch"]]
    return {**track, "notes": notes, "controllers": ccs, "pitchbend": bends, "aftertouch": ats}


# ---------------------------------------------------------------------------------------------- humanizar

STYLES = {
    "keys": ("rhodes", "rodes", "keys", "teclas", "teclado", "piano", "electric piano", "epiano", "e-piano", "wurlitzer"),
    "brass": ("brass", "viento metal", "viento-metal", "metal", "trompeta", "trumpet", "trombon", "trombón", "trombone",
              "fliscorno", "horns", "vientos"),
    "sax": ("sax", "saxo", "saxofon", "saxofón", "saxophone"),
}


def resolve_style(style: str) -> str:
    s = " ".join(str(style or "").split()).casefold()
    for key, names in STYLES.items():
        if s == key or s in names:
            return key
    for key, names in STYLES.items():
        if any(n in s for n in names if len(n) > 3):
            return key
    raise ValueError(f"unknown style '{style}': use rhodes (keys), brass (viento metal) or sax")


def _chords(notes: List[Dict[str, Any]], window: int) -> List[List[Dict[str, Any]]]:
    groups: List[List[Dict[str, Any]]] = []
    for n in sorted(notes, key=lambda x: (x["start_tick"], x["pitch"])):
        if groups and n["start_tick"] - groups[-1][0]["start_tick"] <= window:
            groups[-1].append(n)
        else:
            groups.append([n])
    return groups


def _phrases(groups: List[List[Dict[str, Any]]], gap_ticks: int) -> List[List[List[Dict[str, Any]]]]:
    phrases: List[List[List[Dict[str, Any]]]] = []
    for g in groups:
        if phrases:
            prev = phrases[-1][-1]
            prev_end = max(n["start_tick"] + n["duration_ticks"] for n in prev)
            if g[0]["start_tick"] - prev_end >= gap_ticks:
                phrases.append([g])
                continue
        if not phrases:
            phrases.append([g])
        else:
            phrases[-1].append(g)
    return phrases


def humanize_track(track: Dict[str, Any], tm: TimeMap, style: str, intensity: float = 0.5,
                   seed: Optional[int] = 1, keep_existing_cc: bool = True) -> Dict[str, Any]:
    """Versión humanizada de una pista: {track, report}. No modifica `track`. Reproducible con `seed`."""
    key = resolve_style(style)
    k = max(0.0, min(1.0, float(intensity)))
    rng = random.Random(seed)
    s = tm.ppq / 480.0  # los valores en ticks están pensados a 480 PPQ
    ppq = tm.ppq
    orig = [dict(n, _id=i) for i, n in enumerate(track["notes"])]
    notes = [dict(n) for n in orig]
    ccs = [dict(c) for c in track["controllers"]]
    report: Dict[str, Any] = {"style": key, "intensity": k, "seed": seed, "input_notes": len(orig)}
    if not notes:
        return {"track": {**track, "notes": [], "controllers": ccs}, "report": {**report, "note": "no notes: nothing to do"}}
    window = max(1, int(ppq / 16))
    groups = _chords(notes, window)
    phrases = _phrases(groups, int(ppq * (1.0 if key == "keys" else 0.5)))
    bar_t = tm.bar_ticks(notes[0]["start_tick"])
    beat_t = tm.beat_ticks(notes[0]["start_tick"])
    new_cc: List[Dict[str, Any]] = []
    channel = (track["channels"] or [1])[0]

    def gauss(sigma: float) -> float:
        return max(-3 * sigma, min(3 * sigma, rng.gauss(0.0, sigma)))

    for ph in phrases:
        n_ph = len(ph)
        for gi, g in enumerate(ph):
            pos = gi / max(1, n_ph - 1)  # 0..1 dentro de la frase
            arc = math.sin(math.pi * pos)  # sube y baja
            t0 = g[0]["start_tick"]
            beat_in_bar = ((t0 % bar_t) / beat_t)  # 0-based
            strong = 0.0
            if abs(beat_in_bar - round(beat_in_bar)) < 0.05:
                b = int(round(beat_in_bar))
                strong = 1.0 if b == 0 else (0.5 if b == 2 else (-0.15 if b % 2 else 0.1))
            chord_shift = gauss(3.0 * k * s) + (2.0 * k * s if key != "keys" else 0.0)
            order = list(range(len(g)))
            if key == "keys" and len(g) > 1:
                rng.shuffle(order)
                roll_dir = rng.choice((-1, 1))
            top = max(n["pitch"] for n in g)
            for rank, n in enumerate(sorted(g, key=lambda x: x["pitch"])):
                shift = chord_shift
                if key == "keys" and len(g) > 1:
                    spread = 6.0 * k * s * (rank if roll_dir > 0 else (len(g) - 1 - rank)) / (len(g) - 1)
                    shift += spread + gauss(1.0 * k * s)
                else:
                    shift += gauss(1.5 * k * s)
                n["start_tick"] = int(round(n["start_tick"] + shift))
                v = n["velocity"]
                v += (arc - 0.5) * 12.0 * k + strong * 8.0 * k
                v += gauss(3.5 * k + 0.01)
                if key == "keys":
                    v += (3.0 if n["pitch"] == top and len(g) > 1 else (-3.0 if len(g) > 1 else 0.0)) * k
                else:
                    if gi == 0:
                        v += 7.0 * k  # ataque del inicio de frase
                    if gi == n_ph - 1 and n_ph > 2:
                        v -= 8.0 * k  # final de frase más suave
                n["velocity"] = _clamp(v, 1, 127)
    # duraciones
    notes.sort(key=lambda x: (x["start_tick"], x["pitch"]))
    groups = _chords(notes, window)
    for i, g in enumerate(groups):
        nxt_start = groups[i + 1][0]["start_tick"] if i + 1 < len(groups) else None
        for n in g:
            end = n["start_tick"] + n["duration_ticks"]
            if key == "keys":
                end = n["start_tick"] + int(n["duration_ticks"] * (1.0 - 0.07 * k * rng.random()))
                if nxt_start is not None and 0 <= nxt_start - end <= ppq // 4:
                    end = nxt_start + int((3 + 5 * rng.random()) * k * s)  # se pisa un poco el siguiente acorde
            else:
                if nxt_start is not None:
                    gap = nxt_start - end
                    if -ppq // 8 <= gap <= ppq // 4 and k > 0:
                        end = nxt_start + int((4 + 4 * rng.random()) * k * s)  # ligado
                    elif gap > ppq // 2 and k > 0:
                        end = max(n["start_tick"] + ppq // 8, end - int(ppq / 8 * k))  # respiración antes del hueco
            n["duration_ticks"] = max(ppq // 16, end - n["start_tick"])
    # controladores
    have = {c["cc"] for c in ccs}
    added = {"cc64": 0, "cc11": 0, "cc1": 0}
    if key == "keys":
        med_len = sorted(max(n["duration_ticks"] for n in g) for g in groups)[len(groups) // 2]
        if keep_existing_cc and 64 in have:
            pass
        elif med_len < ppq * 0.75:
            report["pedal"] = ("skipped: the part is staccato / comping (median chord length "
                               f"{med_len / ppq:.2f} beats); a sustain pedal would blur it")
        else:
            pedal = _pedal(notes, groups, tm, k, rng, channel)
            new_cc += pedal
            added["cc64"] = len(pedal)
    else:
        if not (keep_existing_cc and 11 in have):
            c11 = _breath_cc11(notes, phrases_from(notes, ppq), tm, k, rng, channel, key)
            new_cc += c11
            added["cc11"] = len(c11)
        if not (keep_existing_cc and 1 in have):
            c1 = _vibrato_cc1(notes, tm, k, rng, channel, key)
            new_cc += c1
            added["cc1"] = len(c1)
    out = sanitize({**track, "notes": notes, "controllers": ccs + new_cc}, tm)
    # informe: cada nota se empareja por identidad (no por orden, que cambia al mover las notas)
    by_id = {n["_id"]: n for n in out["notes"] if "_id" in n}
    pairs = [(a, by_id[a["_id"]]) for a in orig if a["_id"] in by_id]
    if pairs:
        shifts = [abs(b["start_tick"] - a["start_tick"]) for a, b in pairs]
        vd = [b["velocity"] - a["velocity"] for a, b in pairs]
        report["mean_timing_shift_ticks"] = round(sum(shifts) / len(shifts), 2)
        report["max_timing_shift_ticks"] = max(shifts)
        report["mean_velocity_change"] = round(sum(vd) / len(vd), 2)
        report["mean_abs_velocity_change"] = round(sum(abs(x) for x in vd) / len(vd), 2)
        report["velocity_change_range"] = [min(vd), max(vd)]
    for n in out["notes"]:
        n.pop("_id", None)
    report["output_notes"] = len(out["notes"])
    report["controller_events_added"] = added
    report["phrases"] = len(phrases)
    report["chords_or_note_groups"] = len(groups)
    report["kept_existing_cc"] = sorted(have) if keep_existing_cc else []
    return {"track": out, "report": report}


def phrases_from(notes: List[Dict[str, Any]], ppq: int) -> List[List[List[Dict[str, Any]]]]:
    return _phrases(_chords(notes, max(1, ppq // 16)), int(ppq * 0.5))


def _pedal(notes: List[Dict[str, Any]], groups: List[List[Dict[str, Any]]], tm: TimeMap, k: float,
           rng: random.Random, channel: int) -> List[Dict[str, Any]]:
    """Sustain (CC64): se levanta un instante antes de cada cambio de acorde y se baja justo después de tocar el
    nuevo, para que no se mezclen armonías."""
    s = tm.ppq / 480.0
    ccs: List[Dict[str, Any]] = []
    cur: set = set()
    last_change_tick = None
    bar_t = tm.bar_ticks()
    changes: List[int] = []
    for g in groups:
        pcs = {n["pitch"] % 12 for n in g}
        t0 = g[0]["start_tick"]
        if not cur:
            changes.append(t0)
            cur = set(pcs)
            last_change_tick = t0
            continue
        sim = len(cur & pcs) / max(1, len(cur | pcs))
        if sim < 0.5 or (t0 - last_change_tick) >= 2 * bar_t:
            changes.append(t0)
            cur = set(pcs)
            last_change_tick = t0
        else:
            cur |= pcs
    end_all = max(n["start_tick"] + n["duration_ticks"] for n in notes)
    for i, t0 in enumerate(changes):
        down = t0 + int((6 + 10 * rng.random()) * s)
        if i:
            up = t0 - int((8 + 14 * rng.random()) * s * (0.4 + k))
            ccs.append({"tick": max(0, up), "channel": channel, "cc": 64, "value": 0})
        ccs.append({"tick": down, "channel": channel, "cc": 64, "value": 127})
    ccs.append({"tick": end_all + int(10 * s), "channel": channel, "cc": 64, "value": 0})
    return ccs


def _breath_cc11(notes: List[Dict[str, Any]], phrases: List[List[List[Dict[str, Any]]]], tm: TimeMap, k: float,
                 rng: random.Random, channel: int, style: str) -> List[Dict[str, Any]]:
    """Expresión (CC11) con forma por frase: sube al atacar, respira en el centro y cae al final; baja en los huecos."""
    ppq = tm.ppq
    step = max(1, ppq // 6)
    lo, hi = (62, 104) if style == "brass" else (58, 98)
    peak_rand = 1.0 + (rng.random() - 0.5) * 0.2 * k
    ccs: List[Dict[str, Any]] = []
    last_val = None

    def put(t: int, v: float) -> None:
        nonlocal last_val
        iv = _clamp(v, 0, 127)
        if iv != last_val:
            ccs.append({"tick": max(0, int(t)), "channel": channel, "cc": 11, "value": iv})
            last_val = iv

    base = 90 - 25 * k
    for pi, ph in enumerate(phrases):
        start = ph[0][0]["start_tick"]
        end = max(n["start_tick"] + n["duration_ticks"] for g in ph for n in g)
        span = max(1, end - start)
        amp = (hi - lo) * k * peak_rand
        put(start - step, lo * 0.6 + base * 0.4 * (1 - k) if k else base)
        t = start
        while t <= end:
            x = (t - start) / span
            arc = math.sin(math.pi * min(1.0, x * 0.9 + 0.05))  # 0 -> 1 -> 0
            wobble = (rng.random() - 0.5) * 6.0 * k
            put(t, lo + amp * (0.35 + 0.65 * arc) + wobble if k else base)
            t += step
        put(end + step // 2, lo * 0.7 if k else base)  # respiración: la expresión baja
    return ccs


def _vibrato_cc1(notes: List[Dict[str, Any]], tm: TimeMap, k: float, rng: random.Random, channel: int,
                 style: str) -> List[Dict[str, Any]]:
    """Modulación (CC1): vibrato que entra tarde en las notas largas (>= 1 tiempo); en el resto vuelve a casi cero."""
    ppq = tm.ppq
    depth = (28 if style == "brass" else 46) * k
    ccs: List[Dict[str, Any]] = [{"tick": 0, "channel": channel, "cc": 1, "value": _clamp(4 * k, 0, 127)}]
    for n in sorted(notes, key=lambda x: x["start_tick"]):
        if n["duration_ticks"] < ppq:
            continue
        a = n["start_tick"] + int(n["duration_ticks"] * 0.4)
        b = n["start_tick"] + n["duration_ticks"]
        peak = depth * (0.7 + 0.6 * rng.random())
        steps = 4
        for i in range(steps + 1):
            t = a + (b - a) * i // steps
            ccs.append({"tick": t, "channel": channel, "cc": 1, "value": _clamp(4 * k + peak * i / steps, 0, 127)})
        ccs.append({"tick": b + max(1, ppq // 16), "channel": channel, "cc": 1, "value": _clamp(4 * k, 0, 127)})
    return ccs


# ---------------------------------------------------------------------------------------------- ediciones sueltas

def apply_edits(track: Dict[str, Any], tm: TimeMap, edits: Sequence[Dict[str, Any]], seed: Optional[int] = 1) -> Dict[str, Any]:
    """Aplica una lista de ediciones a una copia de la pista. Cada edición es un dict con `op`:

    * velocity: {op, mode: scale|add|set|curve, amount, points:[[bar, vel],...] (curve), from_bar, to_bar}
    * timing:   {op, ticks: desplazamiento fijo, random_ticks: sigma gaussiana, from_bar, to_bar}
    * length:   {op, mode: scale|set|legato|gap, value (factor, ticks, solape en ticks o hueco en ticks), from_bar, to_bar}
    * cc_curve: {op, cc, shape: ramp|lfo|points, from_bar, to_bar, start, end (ramp), center, depth, period_beats (lfo),
                 points:[[bar, value],...] (points), step_ticks, channel, replace (bool)}
    """
    rng = random.Random(seed)
    notes = [dict(n) for n in track["notes"]]
    ccs = [dict(c) for c in track["controllers"]]
    log: List[Dict[str, Any]] = []
    channel = (track["channels"] or [1])[0]
    for ed in edits:
        op = str(ed.get("op", "")).lower()
        lo = tm.tick_of_bar(ed["from_bar"]) if ed.get("from_bar") is not None else 0
        hi = tm.tick_of_bar(float(ed["to_bar"]) + 1) if ed.get("to_bar") is not None else 1 << 60
        sel = [n for n in notes if lo <= n["start_tick"] < hi]
        if op == "velocity":
            mode = ed.get("mode", "scale")
            amt = float(ed.get("amount", 1.0))
            pts = sorted((float(b), float(v)) for b, v in ed.get("points", []))
            for n in sel:
                if mode == "scale":
                    n["velocity"] = _clamp(n["velocity"] * amt, 1, 127)
                elif mode == "add":
                    n["velocity"] = _clamp(n["velocity"] + amt, 1, 127)
                elif mode == "set":
                    n["velocity"] = _clamp(amt, 1, 127)
                elif mode == "curve":
                    if len(pts) < 2:
                        raise ValueError("velocity curve needs at least 2 points [[bar, velocity], ...]")
                    bar, beat = tm.bar_beat(n["start_tick"])
                    pos = bar + (beat - 1) / (tm.bar_ticks(n["start_tick"]) / tm.beat_ticks(n["start_tick"]))
                    n["velocity"] = _clamp(_interp(pts, pos), 1, 127)
                else:
                    raise ValueError("velocity mode: scale | add | set | curve")
            log.append({"op": "velocity", "mode": mode, "notes": len(sel)})
        elif op == "timing":
            fixed = float(ed.get("ticks", 0))
            sigma = float(ed.get("random_ticks", 0))
            for n in sel:
                n["start_tick"] = max(0, int(round(n["start_tick"] + fixed + (rng.gauss(0, sigma) if sigma else 0))))
            log.append({"op": "timing", "ticks": fixed, "random_ticks": sigma, "notes": len(sel)})
        elif op == "length":
            mode = ed.get("mode", "scale")
            val = float(ed.get("value", 1.0))
            if mode == "scale":
                for n in sel:
                    n["duration_ticks"] = max(1, int(n["duration_ticks"] * val))
            elif mode == "set":
                for n in sel:
                    n["duration_ticks"] = max(1, int(val))
            elif mode in ("legato", "gap"):
                ordered = sorted(sel, key=lambda x: x["start_tick"])
                for a, b in zip(ordered, ordered[1:]):
                    if b["start_tick"] <= a["start_tick"]:
                        continue
                    target = b["start_tick"] + int(val) if mode == "legato" else b["start_tick"] - int(val)
                    a["duration_ticks"] = max(1, target - a["start_tick"])
            else:
                raise ValueError("length mode: scale | set | legato | gap")
            log.append({"op": "length", "mode": mode, "value": val, "notes": len(sel)})
        elif op == "cc_curve":
            cc = int(ed["cc"])
            shape = ed.get("shape", "ramp")
            step = max(1, int(ed.get("step_ticks", tm.ppq // 8)))
            a = lo if ed.get("from_bar") is not None else min([n["start_tick"] for n in notes] or [0])
            b = (hi if ed.get("to_bar") is not None else max([n["start_tick"] + n["duration_ticks"] for n in notes] or [a + tm.ppq]))
            ch = int(ed.get("channel", channel))
            if ed.get("replace", True):
                ccs = [c for c in ccs if not (c["cc"] == cc and a <= c["tick"] <= b)]
            new = []
            t = a
            while t <= b:
                x = (t - a) / max(1, b - a)
                if shape == "ramp":
                    v = float(ed.get("start", 0)) + (float(ed.get("end", 127)) - float(ed.get("start", 0))) * x
                elif shape == "lfo":
                    period = max(1.0, float(ed.get("period_beats", 4.0))) * tm.ppq
                    v = float(ed.get("center", 64)) + float(ed.get("depth", 20)) * math.sin(2 * math.pi * (t - a) / period)
                elif shape == "points":
                    pts = sorted((tm.tick_of_bar(float(bb)), float(vv)) for bb, vv in ed.get("points", []))
                    if len(pts) < 2:
                        raise ValueError("points shape needs at least 2 points [[bar, value], ...]")
                    v = _interp(pts, t)
                else:
                    raise ValueError("cc_curve shape: ramp | lfo | points")
                new.append({"tick": t, "channel": ch, "cc": cc, "value": _clamp(v, 0, 127)})
                t += step
            dedup: List[Dict[str, Any]] = []
            for c in new:  # sin repetir valores iguales seguidos
                if not dedup or dedup[-1]["value"] != c["value"]:
                    dedup.append(c)
            ccs += dedup
            log.append({"op": "cc_curve", "cc": cc, "shape": shape, "events": len(dedup)})
        else:
            raise ValueError(f"unknown edit op '{op}': velocity | timing | length | cc_curve")
    out = sanitize({**track, "notes": notes, "controllers": ccs}, tm)
    return {"track": out, "log": log}


def _interp(points: Sequence[Tuple[float, float]], x: float) -> float:
    if x <= points[0][0]:
        return points[0][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * ((x - x0) / (x1 - x0) if x1 != x0 else 0.0)
    return points[-1][1]


# ---------------------------------------------------------------------------------------------- auditoría

# familia de instrumento por palabras del nombre de la pista (español, catalán, inglés); gana la primera que coincide
FAMILIES: List[Tuple[str, Tuple[str, ...]]] = [
    ("drums", ("bateria", "batería", "drum", "bombo", "kick", "snare", "caja", "tom", "hat", "hihat", "oh", "pailas",
               "platillo", "cymbal", "crash", "ride")),
    ("percussion", ("conga", "bongo", "surdo", "agogo", "shaker", "cajon", "cajón", "perc", "palmas", "campana", "bell",
                    "timbal", "pandero", "tambor", "claves", "guiro", "güiro", "flexatone", "cabasa", "maraca", "triangle")),
    ("sax", ("sax", "saxo", "saxofon", "saxofón")),
    ("brass", ("trompeta", "trumpet", "trombon", "trombón", "trombone", "cuerno", "corno", "horn", "fliscorno", "brass",
               "metal", "tuba", "trompes", "trompetes", "valves")),
    ("woodwind", ("flauta", "flute", "clarinet", "clarinete", "oboe", "fagot", "bassoon", "piccolo", "fusta", "vent")),
    ("strings", ("violin", "violín", "viola", "cello", "chelo", "contrabaj", "string", "cuerda", "corda", "orquesta",
                 "orquestra")),
    ("bass", ("bajo", "baix", "bass")),
    ("guitar", ("guitarra", "guitar", "charango", "ukulele", "banjo", "mandolin")),
    ("keys", ("rhodes", "rodes", "wurli", "piano", "teclas", "teclat", "tecla", "keys", "clavinet", "clavi", "organ",
              "órgano", "organo", "farfisa", "epiano", "e-piano", "harpsichord", "clavecin")),
    ("mallets", ("vibra", "marimba", "xilofon", "xilófono", "glock", "celesta", "arpa", "harp")),
    ("voice", ("veu", "voz", "vocal", "voice", "choir", "coro", "cor ", "lead vox", "backing")),
    ("synth", ("synth", "pad", "arp", "lead", "pluck", "sint")),
]
# estilo de humanize_track que encaja con cada familia (None = todavía no hay)
STYLE_FOR_FAMILY = {"keys": "rhodes", "brass": "brass", "sax": "sax", "woodwind": "sax"}


def identify_family(name: str) -> str:
    low = " " + " ".join(str(name or "").casefold().replace("-", " ").replace("_", " ").split()) + " "
    words = set(low.split())
    for fam, keys in FAMILIES:
        for k in keys:
            k = k.strip()
            if len(k) <= 3:  # palabras cortas solo si son una palabra entera (evita 'oh' en 'pohe')
                if k in words:
                    return fam
            elif k in low:
                return fam
    return "unknown"


def audit_track(track: Dict[str, Any], tm: TimeMap, min_notes: int = 8) -> Dict[str, Any]:
    """¿Merece la pena humanizar esta pista? Mide cuánto de mecánica es y recomienda: humanize | partial | leave | skip."""
    ppq = tm.ppq
    name = track["name"]
    fam = identify_family(name)
    notes = track["notes"]
    out: Dict[str, Any] = {"track": name, "track_number_in_file": track["index"], "channels": track["channels"],
                           "family": fam, "notes": len(notes)}
    style = STYLE_FOR_FAMILY.get(fam)
    out["style_available"] = style
    if len(notes) < min_notes:
        out.update({"recommendation": "skip", "reasons": [f"only {len(notes)} notes: nothing to judge"]})
        return out
    if fam in ("drums", "percussion"):
        out.update({"recommendation": "leave", "reasons": ["drums and percussion are not humanized by NeoCP (no style "
                                                           "for them); their feel comes from the groove, not from velocity/CC"]})
        return out
    vels = [n["velocity"] for n in notes]
    mean_v = sum(vels) / len(vels)
    sd_v = math.sqrt(sum((v - mean_v) ** 2 for v in vels) / len(vels))
    top_share = max(vels.count(v) for v in set(vels)) / len(vels)
    tol = max(1, ppq // 60)  # ~8 ticks a 480 PPQ
    grid = ppq // 4
    devs = [abs(n["start_tick"] - int(round(n["start_tick"] / grid)) * grid) for n in notes]
    on_grid = sum(1 for d in devs if d <= tol) / len(notes)
    durs = [n["duration_ticks"] for n in notes]
    mean_d = sum(durs) / len(durs)
    cv_d = math.sqrt(sum((d - mean_d) ** 2 for d in durs) / len(durs)) / mean_d if mean_d else 0.0
    ccs = {c["cc"] for c in track["controllers"]}
    metrics = {"velocity_stdev": round(sd_v, 1), "distinct_velocities": len(set(vels)),
               "most_common_velocity_share_pct": round(100 * top_share, 1), "on_grid_pct": round(100 * on_grid, 1),
               "duration_variation": round(cv_d, 2), "median_note_beats": round(sorted(durs)[len(durs) // 2] / ppq, 2),
               "cc_used": sorted(ccs)}
    out["metrics"] = metrics
    reasons: List[str] = []
    vel_m = 1.0 if (sd_v < 4 or top_share > 0.6) else 0.6 if sd_v < 8 else 0.25 if sd_v < 12 else 0.0
    tim_m = 1.0 if on_grid > 0.9 else 0.6 if on_grid > 0.6 else 0.3 if on_grid > 0.3 else 0.0
    dur_m = 1.0 if cv_d < 0.05 else 0.4 if cv_d < 0.15 else 0.0
    parts = [(vel_m, 0.4), (tim_m, 0.3), (dur_m, 0.1)]
    if fam in ("brass", "sax", "woodwind", "strings", "voice"):
        expr_m = 1.0 if not (ccs & {11, 1}) else 0.0
        parts.append((expr_m, 0.2))
        if expr_m:
            reasons.append("no CC11 (expression) or CC1 (modulation): sustained wind/string parts sound flat without them")
    elif fam == "keys":
        sustained = metrics["median_note_beats"] >= 0.75
        expr_m = 1.0 if (sustained and 64 not in ccs) else 0.0
        parts.append((expr_m, 0.2))
        if expr_m:
            reasons.append("sustained chords with no CC64 (sustain pedal)")
    score = round(100 * sum(m * w for m, w in parts) / sum(w for _, w in parts))
    out["mechanical_score"] = score
    if vel_m >= 0.6:
        reasons.append(f"velocity is almost flat (stdev {sd_v:.1f}, {100 * top_share:.0f}% of notes share one value)")
    if tim_m >= 0.6:
        reasons.append(f"{100 * on_grid:.0f}% of the notes sit exactly on the 1/16 grid")
    if dur_m >= 1.0:
        reasons.append("every note has nearly the same length")
    human = []
    if vel_m <= 0.25:
        human.append(f"velocity already varies (stdev {sd_v:.1f})")
    if tim_m <= 0.3:
        human.append(f"timing is off the grid ({100 * on_grid:.0f}% on grid): played by hand")
    if score >= 60:
        rec = "humanize"
    elif score >= 35:
        rec = "partial"
    else:
        rec = "leave"
        reasons = human or ["it already sounds played"]
    if rec != "leave" and human:
        reasons.append("already human in: " + "; ".join(human))
    out["recommendation"] = rec
    out["reasons"] = reasons
    if rec in ("humanize", "partial"):
        if style:
            out["suggested_call"] = (f"humanize_midi_track(source='{name}', style='{style}', intensity="
                                     f"{0.6 if rec == 'humanize' else 0.35}, keep_existing_cc=True, dry_run=True)")
        else:
            out["suggested_call"] = ("no humanize style for this family yet: use edit_midi_notes (velocity curve, "
                                     "micro-timing, cc_curve) by hand")
    return out


def audit_smf(smf: Dict[str, Any], min_notes: int = 8) -> Dict[str, Any]:
    tm = smf["_timemap"]
    rows = [audit_track(t, tm, min_notes) for t in smf["tracks"]]
    order = {"humanize": 0, "partial": 1, "leave": 2, "skip": 3}
    rows.sort(key=lambda r: (order[r["recommendation"]], -r.get("mechanical_score", 0)))
    count = {k: sum(1 for r in rows if r["recommendation"] == k) for k in order}
    return {"summary": count, "tracks": rows}
