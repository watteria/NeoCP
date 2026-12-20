"""NeoCP server – exposes Steinberg Cubase / Nuendo to MCP clients (Claude etc.)."""
from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

TrackRef = Union[int, str]

try:  # mcp 2.x
    from mcp.server.mcpserver import MCPServer as _Server, Image
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server, Image

from . import __version__
from . import music as M
from . import midiedit as ME
from .bridge import CubaseBridge, CubaseError, CubaseTimeout, SETUP_HINT, _parse_number
from . import refs as R
from . import tempo as TM
from . import journal as JR
from . import ab as AB
from . import permissions as PERM
from . import scales as SC

logging.basicConfig(level=os.environ.get("NEOCP_LOG", "INFO"),
                    format="%(asctime)s %(name)s %(levelname)s %(message)s")
logger = logging.getLogger("neocp")

INSTRUCTIONS = """Control Steinberg Cubase/Nuendo (13+) live through its MIDI Remote API.

How Cubase thinks (important):
* Tracks are addressed by index (0 = first channel in the MixConsole, excluding input/output busses).
* Deep editing (inserts, EQ, pre-filter, strip, instrument, quick controls, plug-in parameters)
  always acts on the SELECTED track: tools that take track_index select it first.
* Anything in Cubase's menus/key commands can be run with execute_command; use search_commands
  to find the exact category/command pair (1400+ commands: add tracks, quantize, bounce, export...).
* Notes cannot be written directly into parts by the API. Use record_notes_to_track: it arms the
  track, records the notes in real time from the 'NeoCP Notes' MIDI port and stops (optionally
  faster than real time and quantized). Or export_midi_file for drag & drop.
* Plug-in parameters / loading plug-ins use DirectAccess (Cubase 13.0.50+, plug-in loading 15+).
* You can LISTEN: listen_to_cubase plays a section and analyses the audio (LUFS, spectrum, key, chords,
  tempo, mix suggestions); listen_to_meters works without any audio routing; transcribe_audio turns a hummed
  melody into notes; compare_to_reference compares with a reference track; show_spectrogram lets you SEE it;
  analyze_song_structure finds intro/verse/chorus; gain_stage_tracks, fix_resonances, match_loudness and
  auto_mix_pass close the loop (listen -> adjust -> listen again).
* transcribe_drums turns drum audio into a GM drum pattern; check_mix_against_genre compares a mix with
  typical genre ranges; run_selftest diagnoses the setup; bind_new_command exposes any new Cubase 16
  key command.
* transcribe_polyphonic turns audio with chords + bass + melody into MIDI parts (and chord names),
  and can record them into tracks.
* write_automation performs fader/pan/send/plug-in moves in real time (ramps, fades, LFO, sidechain duck,
  trance gate, breakpoints). load_instrument / load_effect / create_instrument_track load plug-ins by
  name (Cubase 15+).
* Many channels? Never loop one call per channel: get_param_all_channels reads one parameter (e.g. the
  output routing) of every channel in a few paced requests, get_chain returns a channel's whole insert chain
  (plug-in names, bypass, key parameters) in one call, and activity_map says in which bars each track plays.
  Host objects can be addressed by NAME ('Lead Vocal', 'Lead Vocal/Pro-Q 3', 'uid:...') so ids that Cubase
  renumbers do not matter. set_object_parameter_units sets plug-in parameters in dB / Hz / ms; writes that do
  not land (clamped, snapped, ignored under automation Read) come back with "warnings": read them.
  measure_song_loudness measures the whole song in one continuous capture; bridge_health tells whether Cubase
  is busy, hung or closed (requests are queued, paced and retried automatically).
* To decide a change BY EAR use ab_prepare: it opens an A/B panel in the browser with matched loudness;
  the user switches and decides there (ab_status tells you the decision). One change per comparison.
* Every value NeoCP writes is recorded with the value it replaced (journal_history); undo puts back the last
  step (one step = one tool call). Before a risky session take a mix_snapshot and compare_mix_snapshots after.
* Values are reported with Cubase's own display strings (e.g. "-6.02 dB"), use them to verify.
Always call get_session_info first to see tracks and transport state.
"""

mcp = _Server("NeoCP", instructions=INSTRUCTIONS)

_bridge: Optional[CubaseBridge] = None
_bridge_lock = threading.Lock()
DATA = Path(__file__).parent / "data"
_COMMANDS: Optional[List[Dict[str, Any]]] = None


def bridge(connect: bool = True) -> CubaseBridge:
    """Return a connected bridge (created lazily so the server starts without Cubase).
    connect=False returns the bridge object without running the handshake (health checks)."""
    global _bridge
    with _bridge_lock:
        if _bridge is None:
            from .link import MidoLink
            try:
                link = MidoLink()
            except Exception as e:
                raise CubaseError(f"cannot open MIDI ports: {e}. " + SETUP_HINT) from e
            _bridge = CubaseBridge(link)
        b = _bridge
    if b.journal is None:
        b.journal = JR.Journal(_journal_dir())
    if connect:
        b.ensure()
    return b


def set_bridge(b: Optional[CubaseBridge]) -> None:
    """Inject a bridge (tests / alternative transports)."""
    global _bridge
    if b is not None and getattr(b, "journal", None) is None:
        d = os.environ.get("NEOCP_JOURNAL_DIR")
        b.journal = JR.Journal(Path(d) if d else None)
    _bridge = b


def _journal_dir() -> Optional[Path]:
    try:
        return _export_dir() / "journal"
    except OSError:
        return None


def _ok(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=1, default=str)


def tool(fn):
    """Register an MCP tool that converts errors into readable messages."""
    import functools

    exempt = fn.__name__ in ("stop_notes", "connection_status", "bridge_health", "search_commands", "list_command_categories",
                             "doctor")

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            j = getattr(_bridge, "journal", None) if _bridge is not None else None
            if j is None:
                step = contextlib.nullcontext()
            elif fn.__name__ == "run_selftest":
                step = j.suspended()  # it restores everything it touches
            else:
                step = j.group(fn.__name__)
            with step:
                if exempt or _bridge is None:
                    res = fn(*a, **kw)
                else:
                    with _bridge.op_lock:
                        res = fn(*a, **kw)
            if isinstance(res, (str, list)) or type(res).__name__ == "Image":
                return res
            return _ok(res)
        except CubaseError as e:
            return _ok({"error": str(e)})
        except (ValueError, KeyError, TypeError, IndexError) as e:
            return _ok({"error": f"{type(e).__name__}: {e}"})
        except FileNotFoundError as e:
            return _ok({"error": f"file not found: {e.filename or e}"})
        except Exception as e:  # never surface a bare "Error executing tool": explain what failed
            logger.exception("tool %s failed", fn.__name__)
            return _ok({"error": f"{type(e).__name__}: {e}", "tool": fn.__name__,
                        "hint": "unexpected error; details are in the NeoCP log (stderr of the MCP server)"})
    # Tools return JSON text (or Image content). Disable structured output: newer mcp versions (>= 1.10)
    # would otherwise build an output schema from the wrapped function's "-> Dict" annotation and reject
    # the string result ("Error executing tool ...").
    # Annotations (read-only / writes / destructive) let the client group the tools so the user can allow the
    # read-only group at once; see permissions.py. Older mcp versions without them just skip them.
    ann = PERM.annotations_for(fn.__name__)
    for kw in ({"structured_output": False, "annotations": ann}, {"structured_output": False},
               {"annotations": ann}, {}):
        if ann is None and "annotations" in kw:
            continue
        try:
            return mcp.tool(**kw)(wrapper)
        except TypeError:  # this mcp version lacks that parameter: try without it
            continue
    return mcp.tool()(wrapper)


def commands() -> List[Dict[str, Any]]:
    global _COMMANDS
    if _COMMANDS is None:
        _COMMANDS = json.loads((DATA / "commands.json").read_text(encoding="utf-8"))
        try:
            from .install import extra_commands
            for cat, cmd in extra_commands():
                _COMMANDS.append({"group": cat, "label": cmd, "category": cat, "command": cmd, "user_added": True})
        except Exception:
            pass
    return _COMMANDS


# ============================================================ value helpers

def _flag(b: CubaseBridge, key: str) -> Optional[bool]:
    v = b.value(key)
    return None if v is None else v > 0.5


def _val(b: CubaseBridge, key: str) -> Dict[str, Any]:
    if not b.has(key):
        return {}
    st = b.get(key)
    out = {"value": None if st["value"] is None else round(st["value"], 4)}
    if st["display"] is not None:
        out["display"] = b.display(key)
    if st["value_title"]:
        out["name"] = st["value_title"]
    return out


def _set_toggle(b: CubaseBridge, key: str, on: bool) -> Dict[str, Any]:
    st = b.set_and_wait(key, 1.0 if on else 0.0)
    return {"control": key, "on": st["value"] is not None and st["value"] > 0.5}


def _set_level(b: CubaseBridge, key: str, db: Optional[float], normalized: Optional[float]) -> Dict[str, Any]:
    if normalized is not None:
        st = b.set_and_wait(key, float(normalized))
    elif db is not None:
        if db <= -120:
            st = b.set_and_wait(key, 0.0)
        else:
            st = b.set_display_target(key, float(db), tolerance=0.1)
    else:
        raise ValueError("give db or normalized")
    return {"control": key, "value": st["value"], "display": b.display(key)}


def _channel_summary(b: CubaseBridge, pre: str, index: Optional[int] = None) -> Dict[str, Any]:
    o = b.objects.get(pre) or {}
    d: Dict[str, Any] = {"name": b.channel_title(pre)}
    if index is not None:
        d["index"] = index
    if o.get("color"):
        d["color_rgba"] = o["color"]
    d["volume"] = _val(b, f"{pre}.volume")
    d["pan"] = _val(b, f"{pre}.pan")
    for k in ("mute", "solo", "rec", "monitor", "selected", "aread", "awrite"):
        if b.has(f"{pre}.{k}"):
            d[{"rec": "record_arm", "aread": "automation_read", "awrite": "automation_write"}.get(k, k)] = _flag(b, f"{pre}.{k}")
    return d


def _sends(b: CubaseBridge, pre: str) -> List[Dict[str, Any]]:
    out = []
    for i in range(int(b.info.get("send_slots", 8))):
        sp = f"{pre}.send{i}"
        if not b.has(f"{sp}.level"):
            continue
        o = b.objects.get(sp) or {}
        dest = o.get("title")
        out.append({"slot": i, "destination": dest, "on": _flag(b, f"{sp}.on"),
                    "level": _val(b, f"{sp}.level"), "pre_fader": _flag(b, f"{sp}.prepost")})
    return out


def _plugin(b: CubaseBridge, pre: str) -> Dict[str, Any]:
    o = b.objects.get(pre) or {}
    p = o.get("plugin") or {}
    d = {"plugin": p.get("name") or None, "vendor": p.get("vendor") or None, "title": o.get("title")}
    for k, n in (("on", "active"), ("bypass", "bypassed"), ("edit", "editor_open")):
        if b.has(f"{pre}.{k}"):
            d[n] = _flag(b, f"{pre}.{k}")
    return d


def _track_count_hint(b: CubaseBridge) -> int:
    return len(b.bank_channels())


def _norm_name(text: Any) -> str:
    """Name as compared when looking a track up: no edge/double spaces, no case ('AGOGO ' == 'agogo')."""
    return re.sub(r"\s+", " ", str(text or "")).strip().casefold()


def _resolve_track(b: CubaseBridge, track: Any) -> int:
    """Accept an index or a track name. A name is looked up in the WHOLE project: an exact match (ignoring case
    and stray spaces) beats any partial one, wherever it is; a partial match is accepted only when it is the only
    one, otherwise it raises listing the candidates (it used to take the first partial hit of the current page,
    which put an EQ on the wrong track)."""
    if isinstance(track, int) or (isinstance(track, str) and track.strip().lstrip("-").isdigit()):
        return int(track)
    name = _norm_name(track)
    partial: List[Tuple[int, str]] = []

    def scan() -> Optional[int]:
        for ch in b.bank_channels():
            n = _norm_name(ch["name"])
            if n == name:
                return ch["index"]
            if name and name in n and all(ch["index"] != i for i, _ in partial):
                partial.append((ch["index"], ch["name"].strip()))
        return None

    hit = scan()
    if hit is not None:
        return hit
    start_page = b.bank_offset // b.bank_size
    page = 0
    while True:  # the other pages of a project with more tracks than the bank size
        if page == start_page:
            page += 1
            continue
        moved = b.move_bank(page)
        if moved < page or not b.bank_channels():
            break  # past the last page
        hit = scan()
        if hit is not None:
            return hit  # the bank stays on that page: the caller needs it there
        page += 1
    if b.bank_offset // b.bank_size != start_page:
        b.move_bank(start_page)
    if len(partial) == 1:
        return partial[0][0]
    if partial:
        raise CubaseError(f"'{str(track).strip()}' matches {len(partial)} tracks, use the exact name or the index: "
                          + ", ".join(f"{n} (#{i})" for i, n in partial[:8]))
    raise CubaseError(f"no track named '{str(track).strip()}'")


def _select(b: CubaseBridge, track: Any) -> Dict[str, Any]:
    """Select a track and CHECK that Cubase's selected channel is really that one (it is the target of the
    plug-in tools): an unconfirmed selection raises instead of letting the next tool act on another track."""
    idx = _resolve_track(b, track)
    name = b.select_track(idx)
    for attempt in range(2):
        now = b.channel_title("sel")
        if now is not None and _norm_name(now) == _norm_name(name):
            return {"index": idx, "name": name, "selected": now}
        if attempt == 0:
            b.select_track(idx, wait=2.0)
    raise CubaseError(f"Cubase did not select '{str(name).strip()}' (the selected channel is "
                      f"'{str(b.channel_title('sel') or '').strip()}'): nothing was changed")


# ============================================================ connection / session

@tool
def doctor() -> Dict[str, Any]:
    """Diagnose the NeoCP installation: which code is running (and from where), which neocp Claude Desktop
    launches (every claude_desktop_config.json it can find), other NeoCP servers still alive holding the MIDI
    ports, the Cubase script installed vs the one this version ships, the listening input, the results folder and
    the live link to Cubase. Read-only. The same report is printed by `neocp doctor` in a console."""
    from . import doctor as D
    try:
        b = bridge()  # conecta si aún no se había usado ninguna herramienta de Cubase
    except Exception:
        b = _bridge
    info = b.info if (b is not None and getattr(b, "connected", False)) else None
    health = None
    if b is not None:
        try:
            health = b.health(probe=False)
        except Exception:
            health = None
    return D.run(info=info, health=health, live=True)


@tool
def connection_status() -> Dict[str, Any]:
    """Check the link to Cubase: MIDI ports, script version, API features (DirectAccess etc.)."""
    b = bridge()
    return {"server_version": __version__, "connected": b.connected, "write_mode": b.write_mode,
            "ports": b.link.describe(), "script": b.info, "controls": len(b.keys),
            "commands_bound": len(b.command_ids), "last_event_s_ago": round(time.time() - b.last_event_time, 2)
            if b.last_event_time else None, "health": b.health(probe=False)}


@tool
def system_load(top: int = 8, sample_s: float = 1.0, watch: Optional[List[str]] = None) -> Dict[str, Any]:
    """CPU / memory of the machine this NeoCP server runs on (the PC with Cubase when it was started from
    Claude Code on that PC): total CPU, the busiest processes, and Cubase / audio-related processes (Cubase,
    Voicemeeter, ASIO drivers, audiodg) with CPU %, memory and threads, plus a verdict. Use it when audio drops
    out or `listen` reports dropouts: a dropout with Cubase near the CPU limit means plug-in load (freeze or
    deactivate plug-ins; bypass does not release CPU); a busy third-party process means something else is eating
    the machine. It cannot read Cubase's own Performance meter (not exposed by the API) but process CPU shows
    the same story. watch = extra process-name substrings. Needs psutil (pip install psutil)."""
    try:
        import psutil
    except ImportError as e:
        raise RuntimeError("system_load needs psutil: pip install psutil") from e
    names = ["cubase", "voicemeeter", "asio", "audiodg", "steinberg", "loopmidi", "vstbridge"] + [w.lower() for w in (watch or [])]
    procs = []
    for p in psutil.process_iter(["pid", "name"]):
        try:
            p.cpu_percent(None)
            procs.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    total = psutil.cpu_percent(interval=max(0.2, min(float(sample_s), 5.0)))
    ncpu = psutil.cpu_count(logical=True) or 1
    rows = []
    for p in procs:
        try:
            cpu = p.cpu_percent(None)
            mem = p.memory_info().rss / 1048576.0
            rows.append({"name": p.info.get("name") or "?", "pid": p.pid, "cpu_percent_of_machine": round(cpu / ncpu, 1),
                         "cpu_percent_one_core": round(cpu, 1), "memory_mb": round(mem), "threads": p.num_threads()})
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    rows.sort(key=lambda r: -r["cpu_percent_one_core"])
    mem = psutil.virtual_memory()
    related = [r for r in rows if any(n in r["name"].lower() for n in names)]
    out: Dict[str, Any] = {"cpu_percent_total": total, "logical_cpus": ncpu, "memory_percent_used": mem.percent,
                           "memory_free_mb": round(mem.available / 1048576.0),
                           "top_processes": rows[:max(1, top)], "audio_related": related[:20]}
    cub = [r for r in related if "cubase" in r["name"].lower()]
    verdict = []
    if total > 85:
        verdict.append(f"Machine CPU is at {total:.0f} %: audio dropouts are likely.")
    if cub and cub[0]["cpu_percent_of_machine"] > 60:
        verdict.append(f"Cubase uses {cub[0]['cpu_percent_of_machine']} % of the machine: heavy plug-in load. "
                       "Deactivate or freeze plug-ins (bypass does not free CPU), raise the ASIO buffer.")
    other = [r for r in rows[:5] if not any(n in r["name"].lower() for n in names) and r["cpu_percent_of_machine"] > 15
             and r["name"].lower() not in ("system idle process", "idle")]
    if other:
        verdict.append("Another process is busy: " + ", ".join(f"{r['name']} {r['cpu_percent_of_machine']} %" for r in other))
    if mem.percent > 90:
        verdict.append(f"Memory is {mem.percent:.0f} % used: close other programs or freeze samplers.")
    out["verdict"] = verdict or ["No obvious CPU / memory bottleneck at this moment."]
    if not cub:
        out["note"] = ("No Cubase process found on the machine where NeoCP runs: if Cubase is on another PC "
                       "or the server runs in a VM, these numbers are not Cubase's machine.")
    return out


@tool
def diagnose_performance(measure_s: float = 8.0, play: bool = False, top: int = 10, inventory: bool = True,
                         offset: int = 0, max_inventory_s: float = 60.0) -> Dict[str, Any]:
    """Phase 1 (read-only) of the performance diagnosis: why does playback stutter?
    (1) Splits Cubase's CPU by THREAD over `measure_s` seconds: one thread near 100 % of a core means a serial
    bottleneck (a track, a group or the master chain) that causes dropouts even when total CPU looks low.
    play=True starts playback from the cursor for the measurement and stops it afterwards (the cursor moves);
    otherwise it measures as it is (measure while playing for a real reading).
    (2) Lists every non-frozen channel's plug-ins and ranks channels by an ESTIMATED weight (known heavy plug-ins
    count more; frozen channels cost nothing). The weights only order the candidates: the CPU split is the
    measurement. Large projects: the inventory is paged by `offset` (time-limited per call, see `next_offset`).
    It changes nothing in the project. Needs psutil."""
    from . import perf as P
    try:
        import psutil
    except ImportError as e:
        raise RuntimeError("diagnose_performance needs psutil: pip install psutil") from e
    b = bridge()
    out: Dict[str, Any] = {}
    measure_s = max(2.0, min(float(measure_s), 30.0))
    proc = P.find_cubase(psutil)
    if proc is None:
        out["cpu"] = {"error": "No Cubase/Nuendo process found on this machine (is NeoCP running on the PC with Cubase?)"}
    else:
        was_playing = bool(_flag(b, "transport.play"))
        started = False
        if play and not was_playing:
            b.set("transport.play", 1.0)
            started = True
            time.sleep(1.0)
        try:
            stats = P.sample_threads(proc, measure_s)
        finally:
            if started:
                b.set("transport.stop", 1.0)
                time.sleep(0.05)
                b.set("transport.stop", 0.0)
        playing = was_playing or started
        out["cpu"] = {**stats, "playing_during_measurement": playing,
                      "verdict": P.verdict(stats, psutil.cpu_count(logical=True) or 1, playing)}
        if started:
            out["cursor_note"] = "Playback was started for the measurement and stopped; the cursor moved."
    if inventory:
        frozen_names = {f["name"] for f in _frozen_channels(b)[0]}
        chans: List[Dict[str, Any]] = []
        off = 0
        while True:
            r = b.request("da_channels", root="mixconsole", offset=off, limit=60, tags=[TAG_FREEZE], timeout=25)
            chans += [{"name": c.get("title"), "type": c.get("type"), "id": c.get("id")} for c in r.get("channels", [])]
            if not r.get("more") or not r.get("channels"):
                break
            off = r["next_offset"]
        t0 = time.monotonic()
        inv: List[Dict[str, Any]] = []
        i = max(0, int(offset))
        errors: List[str] = []
        while i < len(chans) and time.monotonic() - t0 < max(5.0, min(float(max_inventory_s), 70.0)):
            c = chans[i]
            i += 1
            if c["name"] in frozen_names:
                inv.append({**c, "frozen": True, "plugins": []})
                continue
            try:
                res = b.request("da_chain", root="mixconsole", object_id=c["id"], include_params=False, timeout=20)
            except CubaseError as e:
                errors.append(f"{c['name']}: {e}")
                continue
            plugins = [{"slot": s.get("slot"), "plugin": s.get("name"), "bypassed": s.get("bypassed")}
                       for s in res.get("slots", []) if not s.get("empty") and s.get("name")]
            inv.append({**c, "frozen": False, "plugins": plugins})
        out["inventory"] = {"channels_total": len(chans), "channels_read": len(inv), "frozen": len(frozen_names),
                            "plugins_read": sum(len(c["plugins"]) for c in inv),
                            "heaviest_channels": P.rank_channels(inv, top)}
        if i < len(chans):
            out["inventory"]["next_offset"] = i
            out["inventory"]["note"] = f"{len(chans) - i} channels left: call again with offset={i}."
        if errors:
            out["inventory"]["errors"] = errors[:5]
        out["inventory"]["weights_note"] = ("Weights are a rough estimate by plug-in family (bypassed plug-ins still "
                                            "count: bypass does not free CPU). Phase 2 will measure the real effect "
                                            "of switching candidates off.")
    return out


@tool
def performance_probe() -> Dict[str, Any]:
    """Look for Cubase's performance / ASIO-Guard / CPU / disk meters in the DirectAccess object tree. Most
    Cubase versions do not expose them: then the answer says so (use system_load for process CPU, or open
    Studio > VST Performance). Anything that is found is returned with its current value."""
    b = bridge()
    found: List[Dict[str, Any]] = []
    errors: List[str] = []
    try:
        roots = list((b.request("da_roots", timeout=10) or {}).keys())
    except CubaseError as e:
        return {"exposed": False, "error": str(e)}
    for root in roots:
        for kw in ("performance", "asio", "cpu", "rendimiento", "disk", "guard"):
            try:
                r = b.request("da_find", root=root, query=kw, depth=4, limit=8, max_nodes=800, timeout=15)
            except CubaseError as e:
                errors.append(f"{root}/{kw}: {e}")
                break
            for n in r.get("found", []):
                found.append({"root": root, "query": kw, **{k: n.get(k) for k in ("id", "title", "type", "name")}})
    out: Dict[str, Any] = {"exposed": bool(found), "roots_searched": roots, "found": found[:40]}
    if not found:
        out["note"] = ("Cubase does not expose its Performance meter through DirectAccess. Use system_load for "
                       "Cubase's CPU use, or Studio > VST Performance on screen.")
    if errors:
        out["errors"] = errors[:5]
    return out


@tool
def bridge_health(probe: bool = True) -> Dict[str, Any]:
    """Is Cubase alive and answering? Pings it and reports timeouts, automatic retries and whether the request
    breaker is open, with advice (Cubase hung, busy or closed). Works even when the handshake has not been done.
    Use it before a long operation, or after a timeout, instead of retrying blindly."""
    b = bridge(connect=False)
    return b.health(probe=probe)


@tool
def reconnect() -> Dict[str, Any]:
    """Re-run the handshake (use after reloading the MIDI Remote script or restarting Cubase)."""
    b = bridge()
    b.connected = False
    return b.connect()


@tool
def get_session_info() -> Dict[str, Any]:
    """Overview of the project: tempo, transport, locators, selected track and all tracks with mixer state."""
    b = bridge()
    tr = b.transport
    return {
        "tempo_bpm": tr.get("tempo"),
        "playing": _flag(b, "transport.play"), "recording": _flag(b, "transport.record"),
        "cycle": _flag(b, "transport.cycle"), "metronome": _flag(b, "transport.metronome"),
        "cursor": tr.get("cursor"), "cursor_format": tr.get("cursor_format"),
        "cursor_secondary": tr.get("cursor2"), "left_locator": tr.get("left"), "right_locator": tr.get("right"),
        "selected_track": b.channel_title("sel"),
        "tracks": [_channel_summary(b, f"ch{c['bank_slot']}", c["index"]) for c in b.bank_channels()],
        "bank_offset": b.bank_offset, "bank_size": b.bank_size,
        "busses": [{"name": (b.objects.get(f"io{i}") or {}).get("title"), "volume": _val(b, f"io{i}.volume")}
                   for i in range(8) if (b.objects.get(f"io{i}") or {}).get("title")],
    }


_KINDS = {"audiochannel": "audio", "midichannel": "midi", "synth": "instrument", "groupchannel": "group",
          "fxchannel": "fx", "outputchannel": "output", "inputchannel": "input", "samplertrack": "sampler"}


def _track_kind(dtype: Optional[str]) -> Optional[str]:
    """midi / instrument / audio / group / fx from the DirectAccess channel type."""
    if not dtype:
        return None
    return _KINDS.get(str(dtype).lower(), str(dtype).lower())


@tool
def list_tracks(page: int = 0) -> Dict[str, Any]:
    """List tracks (name, index, color). Projects with more tracks than the bank size are paged: page 0 = tracks
    0-31, page 1 = 32-63... The bank is moved and the names are read only once they have settled (stale names
    from the previous page used to repeat). `reached_page` is the page really shown; when the page does not
    exist a warning says which is the last one."""
    b = bridge()
    size = b.bank_size
    reached = page
    if page * size != b.bank_offset:
        reached = b.move_bank(page)
    else:
        b.settle_bank()
    lo, hi = reached * size, (reached + 1) * size
    tracks = []
    for t in b.bank_channels():
        if lo <= t["index"] < hi:
            dtype = b.channel_type(t["index"])
            tracks.append({**t, "mixer_index": t["index"], "type": dtype, "kind": _track_kind(dtype)})
    out: Dict[str, Any] = {"page": page, "reached_page": reached, "bank_size": size, "tracks": tracks,
                           "index_note": ("`index` and `mixer_index` are the position in Cubase's MIXER (the 32-track "
                                          "bank). The number shown in the project's track list is not exposed by "
                                          "Cubase's API; address tracks by exact name or by mixer index.")}
    if reached != page:
        out["warning"] = f"page {page} does not exist: the last page is {reached} (showing it)."
    return out


@tool
def get_track_info(track: TrackRef) -> Dict[str, Any]:
    """Mixer info for a track (index or name): volume, pan, mute, solo, arm, monitor, automation, sends."""
    b = bridge()
    idx = _resolve_track(b, track)
    pre = b.track_prefix(idx)
    d = _channel_summary(b, pre, idx)
    dtype = b.channel_type(idx)
    d["mixer_index"] = idx
    d["type"] = dtype
    d["kind"] = _track_kind(dtype)
    d["sends"] = _sends(b, pre)
    d["editor_open"] = _flag(b, f"{pre}.editor")
    d["instrument_open"] = _flag(b, f"{pre}.instrument")
    return d


@tool
def get_selected_track_info(include_parameters: bool = True) -> Dict[str, Any]:
    """Full channel strip of the selected track: inserts (plug-in names), sends, EQ, pre-filter,
    strip modules, instrument + its parameter bank, quick controls."""
    b = bridge()
    d = _channel_summary(b, "sel")
    d["sends"] = _sends(b, "sel")
    d["inserts"] = []
    for i in range(int(b.info.get("insert_slots", 16))):
        p = _plugin(b, f"sel.ins{i}")
        if p.get("plugin") or p.get("title"):
            d["inserts"].append({"slot": i, **p})
    d["instrument"] = _plugin(b, "sel.inst")
    if include_parameters and d["instrument"].get("plugin"):
        d["instrument"]["parameters"] = [
            {"index": i, **_val(b, f"sel.inst.p{i}")} for i in range(int(b.info.get("instrument_params", 16)))
            if b.has(f"sel.inst.p{i}") and b.get(f"sel.inst.p{i}")["value_title"]]
    d["strip"] = {m: _plugin(b, f"sel.strip.{m}") for m in ("gate", "comp", "tools", "sat", "limit")}
    d["eq"] = [{"band": n, "on": _flag(b, f"sel.eq{n}.on"), "gain": _val(b, f"sel.eq{n}.gain"),
                "freq": _val(b, f"sel.eq{n}.freq"), "q": _val(b, f"sel.eq{n}.q"), "type": _val(b, f"sel.eq{n}.type")}
               for n in range(1, 5)]
    d["pre_filter"] = {k: _val(b, f"sel.pre.{k}") for k in
                       ("bypass", "gain", "phase", "lcon", "lcfreq", "lcslope", "hcon", "hcfreq", "hcslope")}
    d["quick_controls"] = [{"index": i, **_val(b, f"sel.qc{i}")} for i in range(8) if b.has(f"sel.qc{i}")]
    return d


def _frozen_note(b: CubaseBridge, names: List[str]) -> Optional[Dict[str, Any]]:
    """Frozen channels among `names`, as {frozen: [...], issue: text}; None when none is frozen or Cubase does not
    answer (a review must never fail because of this extra look)."""
    try:
        frozen, _ = _frozen_channels(b)
    except CubaseError:
        return None
    want = {str(n) for n in names}
    hit = [f["name"] for f in frozen if f["name"] in want]
    if not hit:
        return None
    return {"frozen": hit,
            "issue": f"{len(hit)} frozen track(s): their plug-ins can be changed but nothing they do is heard until "
                     f"they are unfrozen ({', '.join(map(str, hit[:12]))}{' ...' if len(hit) > 12 else ''})."}


@tool
def review_project() -> Dict[str, Any]:
    """Instant project review from the live mirror (no audio needed): forgotten solos/mutes, armed tracks,
    hot or untouched faders, everything panned centre, unused sends, tempo left at default, empty tracks.
    Returns prioritised findings with the tool to fix each one. Looks only at the current bank of 32 tracks:
    use project_state_check for the whole project."""
    b = bridge()
    b.refresh()
    tr = b.bank_channels()
    find: List[Dict[str, Any]] = []

    def add(level: str, msg: str, fix: str) -> None:
        find.append({"level": level, "finding": msg, "fix": fix})
    solos = [c["name"] for c in tr if _flag(b, f"ch{c['bank_slot']}.solo")]
    mutes = [c["name"] for c in tr if _flag(b, f"ch{c['bank_slot']}.mute")]
    armed = [c["name"] for c in tr if _flag(b, f"ch{c['bank_slot']}.rec")]
    vols = {c["name"]: _fader_db(b, f"ch{c['bank_slot']}.volume") for c in tr}
    pans = {c["name"]: b.value(f"ch{c['bank_slot']}.pan") for c in tr}
    if solos:
        add("high", f"Solo active on {solos}: the rest of the mix is silent.", "project_action('unsolo_all')")
    if armed:
        add("medium", f"Record-armed tracks {armed}: pressing record will overwrite takes.", "set_track_state(track, record_arm=False)")
    if mutes:
        add("info", f"Muted tracks {mutes}.", "set_track_state(track, mute=False) if not intended")
    hot = [n for n, v in vols.items() if v is not None and v > 3]
    if hot:
        add("medium", f"Faders above +3 dB on {hot}: gain-stage at the source instead.", "gain_stage_tracks()")
    known = [v for v in vols.values() if v is not None and v != float("-inf")]
    if len(known) >= 3 and max(known) - min(known) < 0.5:
        add("medium", "All faders at the same level: the mix is not balanced yet.", "gain_stage_tracks() then set_track_volume")
    pv = [v for v in pans.values() if v is not None]
    if len(pv) >= 4 and all(abs(v - 0.5) < 0.01 for v in pv):
        add("low", "Every track is panned centre: no stereo width.", "set_track_pan on guitars/keys/percussion")
    sends_used = sum(1 for c in tr for i in range(int(b.info.get("send_slots", 8)))
                     if _flag(b, f"ch{c['bank_slot']}.send{i}.on"))
    if tr and not sends_used:
        add("low", "No sends active: no shared reverb/delay space.", "create_track('fx') + load_effect('REVerence') + set_send")
    fz = _frozen_note(b, [c["name"] for c in tr])
    if fz:
        add("info", fz["issue"], "unfreeze_track(track) before changing its plug-ins")
    tempo = b.transport.get("tempo")
    if tempo is not None and abs(tempo - 120) < 0.01:
        add("info", "Tempo is still the default 120 BPM.", "set_tempo(bpm)")
    if not tr:
        add("high", "No tracks found in the mirrored bank.", "create_track / produce_song")
    order = {"high": 0, "medium": 1, "low": 2, "info": 3}
    find.sort(key=lambda f: order[f["level"]])
    return {"tracks": len(tr), "tempo": tempo,
            "scope": f"ONLY the {b.bank_size} tracks of the current bank (offset {b.bank_offset}); for a project with "
                     "more channels use project_state_check (mute / solo / output of everything)",
            "findings": find or [{"level": "info", "finding": "Nothing obvious to fix.",
                                  "fix": "listen_to_cubase for an audio check"}]}


# ============================================================ transport

@tool
def transport(action: str) -> Dict[str, Any]:
    """Transport control. action: play | stop | record | record_stop | rewind | forward | toggle_play |
    go_to_start | go_to_end | go_to_left_locator | go_to_right_locator | next_marker | previous_marker."""
    b = bridge()
    a = action.lower()
    if a == "play":
        b.set("transport.play", 1.0)
    elif a == "stop":
        b.set("transport.stop", 1.0)
        time.sleep(0.05)
        b.set("transport.stop", 0.0)
    elif a == "record":
        b.set("transport.record", 1.0)
    elif a == "record_stop":
        b.set("transport.record", 0.0)
    elif a == "toggle_play":
        b.set("transport.play", 0.0 if _flag(b, "transport.play") else 1.0)
    elif a in ("rewind", "forward"):
        b.set(f"transport.{a}", 1.0)
        time.sleep(0.3)
        b.set(f"transport.{a}", 0.0)
    else:
        cmd = {"go_to_start": ("Transport", "Return to Zero"), "go_to_end": ("Transport", "Goto End"),
               "go_to_left_locator": ("Transport", "To Left Locator"),
               "go_to_right_locator": ("Transport", "To Right Locator"),
               "next_marker": ("Transport", "Locate Next Marker"),
               "previous_marker": ("Transport", "Locate Previous Marker")}.get(a)
        if not cmd:
            raise ValueError(f"unknown transport action '{action}'")
        b.command(*cmd)
    time.sleep(0.15)
    return get_transport_state.__wrapped__()


def _cursor_warnings(b: CubaseBridge, st: Dict[str, Any]) -> List[str]:
    """Warn when the cursor sits beyond the right locator / the end of the content."""
    out: List[str] = []
    fmt = b.transport.get("cursor_format")
    cur = TM.parse_seconds(st.get("cursor"), fmt)
    right = TM.parse_seconds(st.get("right"), fmt)
    if cur is not None and right is not None and right > 1 and cur > right + 0.5:
        out.append(f"The cursor is {cur - right:.1f} s after the right locator ({st.get('right')}): if the right "
                   "locator marks the end of the song, nothing plays there. Use transport('go_to_start') or "
                   "set_position.")
    else:
        cb, rb = TM.parse_bars(st.get("cursor"), fmt=fmt), TM.parse_bars(st.get("right"), fmt=fmt)
        if cb and rb and cb[0] > rb[0] + 0.5:
            out.append(f"The cursor (bar {cb[0]:g}) is after the right locator (bar {rb[0]:g}).")
    return out


@tool
def get_transport_state(settle: bool = True) -> Dict[str, Any]:
    """Tempo, play/record state, cursor/locator positions, cycle and metronome state.
    The state is pushed by Cubase asynchronously, so right after play/stop/locate it can still show the old
    cursor; with settle=True (default) it waits until the readings stop changing. tempo_bpm is the tempo AT THE
    CURSOR, not a project constant: tempo_track says whether the project has tempo changes (known after
    get_tempo_map) and 'warnings' flags a cursor past the right locator."""
    b = bridge()
    try:
        play = b.is_playing()  # fresh read + cursor movement: the play flag alone can be stale
    except CubaseError:
        play = {"playing": _flag(b, "transport.play"), "flag_stale": None}
    b.fresh(["transport.record", "transport.cycle", "transport.metronome"])
    st = _settled_transport(b, timeout=0.7 if settle and not play["playing"] else 0.0)
    tr = b.transport
    out = {"tempo_bpm": tr.get("tempo"), "tempo_is": "tempo at the cursor (not a project constant)",
           "playing": play["playing"], "play_flag_was_stale": play.get("flag_stale"),
           "recording": _flag(b, "transport.record"), "cycle": _flag(b, "transport.cycle"),
           "metronome": _flag(b, "transport.metronome"), "click_level": _val(b, "transport.clicklevel"),
           "cursor": tr.get("cursor"), "cursor_format": tr.get("cursor_format"),
           "cursor_secondary": tr.get("cursor2"), "left_locator": tr.get("left"), "right_locator": tr.get("right")}
    cache = getattr(b, "_tempo_cache", None)
    if cache and cache["epoch"] == b.epoch:
        out["tempo_track"] = not cache["map"].constant
        out["tempo_range"] = [cache["map"].summary()["bpm_min"], cache["map"].summary()["bpm_max"]]
    else:
        out["tempo_track"] = None
        out["tempo_note"] = "Unknown whether the project has tempo changes: run get_tempo_map."
    warns = _cursor_warnings(b, st)
    if warns:
        out["warnings"] = warns
    return out


@tool
def get_tempo_map(refresh: bool = False, beats_per_bar: int = 4, end_s: Optional[float] = None,
                  step_s: float = 20.0) -> Dict[str, Any]:
    """The project's TEMPO MAP: tempo segments with their start time and bar, found by moving the cursor and
    reading the tempo (stopped transport; the cursor goes back where it was). Needed to convert bars to time
    when the song changes tempo (100 -> 150 BPM...) and the primary display is timecode. set_position,
    measure_song_loudness, activity_map and listen_to_cubase use it automatically. Cached for 2 minutes;
    refresh=True after editing the tempo track. Assumes a constant time signature (beats_per_bar)."""
    b = bridge()
    tm = _tempo_map(b, beats_per_bar, refresh=refresh, end_s=end_s, step_s=step_s)
    cache = b._tempo_cache
    out = {"constant": tm.constant, **tm.summary(), "scanned_beats": round(cache["beats"], 1),
           "display": {"primary": b.transport.get("cursor_format"), "secondary": b.transport.get("cursor2_format"),
                       "musical_display": _musical_display(b)}}
    if _musical_display(b) is None:
        out["note"] = ("Neither time display is bars+beats, so bars are converted with this map. For exact bar "
                       "positions set Cubase's secondary time display to Bars+Beats (Project Setup / ruler).")
    return out


@tool
def set_tempo(bpm: float) -> Dict[str, Any]:
    """Set the project tempo (BPM, 20-300). Affects the fixed tempo (or the tempo track at the cursor)."""
    b = bridge()
    if not 20 <= bpm <= 300:
        raise ValueError("bpm must be between 20 and 300")
    b.request("tempo", bpm=float(bpm))
    b.wait_for(lambda: b.transport.get("tempo") is not None and abs(b.transport["tempo"] - bpm) < 0.01, 1.0)
    return {"tempo_bpm": b.transport.get("tempo")}


def _is_musical(fmt: Any) -> bool:
    f = str(fmt or "").lower()
    if not f:
        return True  # unknown yet: Cubase's default display is bars+beats
    if TM.is_time_format(f):
        return False
    return any(w in f for w in ("bar", "beat", "musical", "compás", "compas", "takt", "mesure"))


def _position_string(b: CubaseBridge, bar: Optional[float], beat: float = 1, position: Optional[str] = None,
                     beats_per_bar: int = 4) -> str:
    """Position string in the PRIMARY time format (bars.beats.16th.ticks, or seconds)."""
    if position:
        return position
    if bar is None:
        raise ValueError("give bar or position")
    total16 = int(round(((bar - 1) * beats_per_bar + (beat - 1)) * 4))
    total16 = max(0, total16)
    if _is_musical(b.transport.get("cursor_format")):
        bars_, rem = divmod(total16, beats_per_bar * 4)
        beats_, six = divmod(rem, 4)
        return f"{bars_ + 1}.{beats_ + 1}.{six + 1}.0"
    tempo = float(b.transport.get("tempo") or 120.0)
    secs = total16 / 4 * 60.0 / tempo
    h, rem = divmod(secs, 3600)
    m, s_ = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s_:06.3f}"


def _time_string(b: CubaseBridge, secs: float) -> str:
    """A time position written the way the primary display writes it (Cubase rejects other shapes)."""
    fmt = b.transport.get("cursor_format")
    sample = b.transport.get("cursor") or b.transport.get("left") or b.transport.get("right")
    if TM.is_time_format(fmt) and sample:
        return TM.format_like(secs, sample, fmt)
    return TM.format_seconds(secs)


def _musical_display(b: CubaseBridge) -> Optional[str]:
    """Which time display can be addressed in bars.beats: 'primary', 'secondary' or None (both are time/timecode)."""
    t = b.transport
    if _is_musical(t.get("cursor_format")):
        return "primary"
    f2 = t.get("cursor2_format")
    if f2 and _is_musical(f2):
        return "secondary"
    return None


def _settled_transport(b: CubaseBridge, want: Optional[str] = None, timeout: float = 0.7) -> Dict[str, Any]:
    """Transport state after the callbacks have caught up: the state is pushed by Cubase asynchronously, so
    right after play/stop/locate it can still show the old cursor/tempo. Polls until the cursor matches `want`
    (when given) and two consecutive reads agree."""
    end = time.time() + timeout
    last: Dict[str, Any] = {}
    prev = None
    while True:
        last = b.request("transport", timeout=3)
        key = (last.get("cursor"), last.get("tempo"))
        if key == prev and (want is None or last.get("cursor") == want):
            break
        prev = key
        if time.time() >= end:
            break
        time.sleep(0.06)
    with b._cond:
        for k in ("cursor", "tempo", "left", "right", "cursor2"):
            if last.get(k) is not None:
                b.transport[k] = last[k]
    return last


def _tempo_map(b: CubaseBridge, beats_per_bar: int = 4, refresh: bool = False, until_bar: Optional[float] = None,
               end_s: Optional[float] = None, step_s: float = 20.0) -> "TM.TempoMap":
    """Tempo map of the project, cached for two minutes. Built by moving the cursor and reading the tempo
    (the transport must be stopped); the cursor is put back afterwards."""
    cache = getattr(b, "_tempo_cache", None)
    need_beats = None if until_bar is None else (until_bar - 1) * beats_per_bar
    if cache and not refresh and time.time() - cache["t"] < 120 and cache["epoch"] == b.epoch and \
            (need_beats is None or cache["beats"] >= need_beats or cache["complete"]):
        return cache["map"]
    if _flag(b, "transport.play"):
        transport.__wrapped__("stop")
    t0 = _settled_transport(b)
    cursor_before, fmt = t0.get("cursor"), b.transport.get("cursor_format")
    mus = _musical_display(b)
    if mus is not None:
        disp = "secondary" if mus == "secondary" else None

        def seek_b(beat: float) -> None:
            bar_ = 1 + int(beat // beats_per_bar)
            bt = 1 + beat % beats_per_bar
            pos = TM.format_bars(bar_, bt, beats_per_bar)
            b.request("time", locator="cursor", value=pos, **({"display": disp} if disp else {}))

        def read_b() -> Optional[float]:
            st = _settled_transport(b)
            return st.get("tempo")

        end_beat = need_beats if need_beats is not None else 300.0 * beats_per_bar
        right = TM.parse_bars(b.transport.get("right"), fmt=fmt) if need_beats is None else None
        if right:
            end_beat = (right[0] - 1) * beats_per_bar + (right[1] - 1)
        tmap = TM.build_by_beats(seek_b, read_b, end_beat)
        complete = need_beats is None
        covered = end_beat
    else:
        if end_s is None:
            right_s = TM.parse_seconds(b.transport.get("right"), fmt)
            end_s = right_s if right_s and right_s > 1 else 900.0
        if need_beats is not None:  # scan forward until enough beats are covered, no further
            end_s = max(end_s, 3600.0)

        def seek_s(t: float) -> None:
            b.request("time", locator="cursor", value=_time_string(b, t))

        def read_s() -> Tuple[Optional[float], Optional[float]]:
            st = _settled_transport(b)
            return st.get("tempo"), TM.parse_seconds(st.get("cursor"), fmt)

        tmap = TM.build_by_seconds(seek_s, read_s, end_s, step_s, until_beats=need_beats)
        complete = need_beats is None
        covered = tmap.beats_at(end_s) if need_beats is None else need_beats
    if cursor_before is not None:  # put the cursor back where the user left it
        try:
            b.request("time", locator="cursor", value=str(cursor_before))
        except CubaseError:
            pass
    b._tempo_cache = {"t": time.time(), "epoch": b.epoch, "map": tmap, "beats": covered, "complete": complete}
    return tmap


def _locate(b: CubaseBridge, locator: str, bar: Optional[float], beat: float = 1, position: Optional[str] = None,
            beats_per_bar: int = 4) -> str:
    """Set the cursor or a locator by bar/beat or by a raw position string.
    * A musical display exists (primary, else secondary): the string goes to that display, so Cubase itself
      resolves bars through the tempo track.
    * Both displays are time/timecode (e.g. 60 fps): bars are converted with the project's TEMPO MAP (not with the
      tempo at the cursor), and a "109.1.1.0" string is understood as bars too."""
    mus = _musical_display(b)
    if position is not None and bar is None and ":" not in position and TM.is_time_format(b.transport.get("cursor_format")) \
            and position.count(".") == 3 and position.split(".")[0] in ("0", "00") and len(position.split(".")[1]) == 2:
        # exactly how Cubase writes its own timecode ('0.04.16.54'): pass it through untouched
        b.request("time", locator=locator, value=position)
        return position
    if position is not None and bar is None:
        bb = TM.parse_bars(position, beats_per_bar)
        if bb is not None and mus is None:
            bar, beat, position = bb[0], bb[1], None  # musical string, but no display takes it: use the map
        elif bb is not None and mus == "secondary":
            b.request("time", locator=locator, value=position, display="secondary")
            return position
    if position is not None:
        secs = TM.parse_seconds(position) if ":" in position else None
        if secs is not None and TM.is_time_format(b.transport.get("cursor_format")):
            position = _time_string(b, secs)  # '0:02:30.000' -> '0.02.30.00' at 60 fps
        b.request("time", locator=locator, value=position)
        return position
    if bar is None:
        raise ValueError("give bar or position")
    if mus == "secondary":
        pos = TM.format_bars(bar, beat, beats_per_bar)
        b.request("time", locator=locator, value=pos, display="secondary")
        return pos
    if mus == "primary":
        pos = TM.format_bars(bar, beat, beats_per_bar)
        b.request("time", locator=locator, value=pos)
        return pos
    pos = _time_string(b, _tempo_map(b, beats_per_bar, until_bar=bar + 1).bar_to_seconds(bar, beat, beats_per_bar))
    b.request("time", locator=locator, value=pos)
    return pos


@tool
def set_position(bar: Optional[float] = None, beat: float = 1, position: Optional[str] = None,
                 locator: str = "cursor") -> Dict[str, Any]:
    """Move the project cursor (or the left/right locator). Use bar (1-based, may be fractional) and beat,
    or a position string: "109.1.1.0" is ALWAYS read as bars.beats.16ths.ticks, whatever the display format
    (it goes to a bars display if one exists, else it is converted through the tempo map); a time string such as
    "0:03:23.000" goes to the primary display. Tempo changes are followed. locator: cursor | left | right."""
    b = bridge()
    pos = _locate(b, locator, bar, beat, position)
    time.sleep(0.1)
    out = {"set": pos, **get_transport_state.__wrapped__()}
    if bar is not None and _musical_display(b) is None:
        out["converted_with_tempo_map"] = True
    return out


@tool
def set_loop_range(start_bar: float, end_bar: float, enable_cycle: bool = True) -> Dict[str, Any]:
    """Set left/right locators to a bar range (end exclusive) and optionally enable cycle."""
    b = bridge()
    _locate(b, "left", start_bar)
    _locate(b, "right", end_bar)
    if enable_cycle:
        b.set("transport.cycle", 1.0)
    time.sleep(0.1)
    return get_transport_state.__wrapped__()


@tool
def set_cycle(on: bool) -> Dict[str, Any]:
    """Enable/disable cycle (loop) playback."""
    return _set_toggle(bridge(), "transport.cycle", on)


@tool
def set_metronome(on: bool, click_level: Optional[float] = None) -> Dict[str, Any]:
    """Enable/disable the metronome click; optional click_level 0..1."""
    b = bridge()
    r = _set_toggle(b, "transport.metronome", on)
    if click_level is not None:
        r["click_level"] = b.set_and_wait("transport.clicklevel", click_level)
    return r


# ============================================================ self test

@tool
def run_selftest(write_tests: bool = True) -> Dict[str, Any]:
    """Check every NeoCP feature against the running Cubase and report what works on THIS setup:
    handshake, live events, tracks, tempo, NRPN and SysEx value writes, display strings, commands,
    DirectAccess, plug-in manager, notes port and audio devices. Write tests are reversible (each value is
    restored). If NRPN writes fail but SysEx works, the session switches to SysEx automatically."""
    results: List[Dict[str, Any]] = []

    def rec(name: str, ok: Optional[bool], detail: Any = "", fix: str = "") -> None:
        results.append({"test": name, "status": "ok" if ok else ("skip" if ok is None else "FAIL"),
                        "detail": detail, **({"fix": fix} if fix and not ok else {})})
    try:
        b = bridge()
    except CubaseError as e:
        return {"summary": "cannot reach Cubase", "results": [{"test": "connection", "status": "FAIL", "detail": str(e)}]}
    info = b.info
    feats = info.get("features", {})
    rec("handshake", True, f"script {info.get('script_version')} / server {__version__}, {len(b.keys)} controls")
    if info.get("script_version") != __version__:
        rec("script version", False, f"script {info.get('script_version')} != server {__version__}",
            "run neocp-install and press Reload Scripts in Cubase")
    rec("host", True, f"{feats.get('app')} {feats.get('app_version')}, sends={feats.get('send_slots')}, "
                      f"inserts={feats.get('insert_slots')}")
    rec("idle callbacks", bool(feats.get("idle")), "API 1.1+ idle loop" if feats.get("idle") else "Cubase 12 fallback mode")
    try:
        b.request("ping", timeout=2)
        rec("round trip", True, "ping ok")
    except CubaseError as e:
        rec("round trip", False, str(e))
    b.refresh()
    tracks = b.bank_channels()
    if not tracks:
        vols = [b.get(f"ch{i}.volume") for i in range(b.bank_size) if b.has(f"ch{i}.volume")]
        with_value = sum(1 for v in vols if v["value"] is not None)
        detail = (f"no track names received ({with_value} bank channels report a volume value)"
                  if with_value else "no tracks: the mixer bank is empty")
    else:
        detail = f"{len(tracks)} tracks: " + ", ".join(t["name"] for t in tracks[:8])
    rec("tracks mirrored", bool(tracks), detail,
        "open a project with audio/instrument/MIDI tracks; if it has tracks and this still fails, send this "
        "report (title callbacks not delivered)")
    tempo = b.transport.get("tempo")
    rec("tempo read", tempo is not None, tempo)
    rec("cursor read", b.transport.get("cursor") is not None, b.transport.get("cursor"),
        "the transport position callback did not fire: move the cursor once in Cubase")
    sel = b.channel_title("sel")
    rec("selected track", bool(sel), sel or "none", "click a track in Cubase's project window to select it")
    if write_tests:
        if tempo:
            try:
                b.request("tempo", bpm=float(tempo) + 1)
                okt = b.wait_for(lambda: abs((b.transport.get("tempo") or 0) - (float(tempo) + 1)) < 0.01, 1.5)
                b.request("tempo", bpm=float(tempo))
                rec("tempo write", okt, "set +1 BPM and restored")
            except CubaseError as e:
                rec("tempo write", False, str(e))
        key = f"ch{tracks[0]['bank_slot']}.pan" if tracks else None
        if key:
            orig = b.value(key) if b.value(key) is not None else 0.5
            target = 0.3 if orig > 0.5 else 0.7
            results_mode = {}
            for mode in ("nrpn", "sysex"):
                b.write_mode = mode
                b.set(key, target)
                results_mode[mode] = b.wait_for(lambda: b.value(key) is not None and abs(b.value(key) - target) < 0.01, 1.2)
                b.set(key, orig)
                b.wait_for(lambda: b.value(key) is not None and abs(b.value(key) - orig) < 0.01, 1.2)
            rec("value write (NRPN)", results_mode["nrpn"], f"pan of '{tracks[0]['name']}' moved and restored",
                "NRPN not reaching Cubase: NEOCP_WRITE_MODE=sysex")
            rec("value write (SysEx)", results_mode["sysex"], "setProcessValue path")
            b.write_mode = "nrpn" if results_mode["nrpn"] or not results_mode["sysex"] else "sysex"
            if b.write_mode == "sysex":
                rec("write mode", True, "switched this session to SysEx writes (set NEOCP_WRITE_MODE=sysex to persist)")
            disp = b.display(f"ch{tracks[0]['bank_slot']}.volume")
            rec("display strings", disp is not None, disp, "Cubase did not send display values")
        met = b.value("transport.metronome")
        met = 0.0 if met is None else met
        if True:
            b.set("transport.metronome", 0.0 if met > 0.5 else 1.0)
            okm = b.wait_for(lambda: ((b.value("transport.metronome") or 0) > 0.5) != (met > 0.5), 1.0)
            b.set("transport.metronome", met)
            rec("transport toggle", okm, "metronome toggled and restored")
    try:
        r = b.request("can_perform", category="Edit", command="Undo")
        rec("commands bound", r.get("bound"), f"{len(b.command_ids)} commands; canPerform={r.get('can_perform')}")
    except CubaseError as e:
        rec("commands bound", False, str(e))
    if feats.get("direct_access"):
        try:
            t = b.request("da_tree", root="selected", depth=1, max_nodes=50, timeout=5)
            rec("DirectAccess", True, f"'{t.get('title')}' with {t.get('children')} child objects")
        except CubaseError as e:
            rec("DirectAccess", False, str(e), "select a track; needs Cubase 13.0.50+")
        try:
            sl = b.request("da_plugin_slots", root="selected", depth=4, timeout=10)["slots"]
            rec("plug-in manager", bool(sl), f"{len(sl)} plug-in slots on the selected track",
                "needs Cubase 15.0.20+ (load_instrument / load_effect)")
        except CubaseError as e:
            rec("plug-in manager", None, f"not available: {e}")
    else:
        rec("DirectAccess", None, "not available (Cubase < 13.0.50): plug-in parameter tools disabled")
    d = b.link.describe()
    rec("notes port", bool(d.get("notes")), d.get("notes") or "missing",
        "create the 'NeoCP Notes' port (loopMIDI on Windows) for record_notes_to_track / play_notes")
    try:
        from . import capture
        devs = capture.list_input_devices()
        loop = [x["name"] for x in devs if x["looks_like_loopback"]]
        rec("audio capture", bool(devs), f"{len(devs)} inputs")
        rec("loopback for listening", bool(loop) or bool(os.environ.get("NEOCP_LISTEN_DEVICE")),
            loop or os.environ.get("NEOCP_LISTEN_DEVICE") or "none",
            "install BlackHole (macOS) / VoiceMeeter or VB-Cable (Windows), see docs section 6; "
            "listen_to_meters works without it")
    except Exception as e:
        rec("audio capture", False, str(e), "install PortAudio / sounddevice")
    _selftest_v14(b, feats, rec, write_tests)
    fails = [r["test"] for r in results if r["status"] == "FAIL"]
    out = {"summary": "all good" if not fails else f"{len(fails)} problem(s): {', '.join(fails)}",
           "write_mode": b.write_mode, "results": results}
    try:  # a report file the user can attach to an issue / send back
        path = _export_dir() / f"neocp_selftest_{time.strftime('%Y%m%d_%H%M%S')}.json"
        path.write_text(json.dumps({"neocp": __version__, "host": f"{feats.get('app')} {feats.get('app_version')}",
                                    **out}, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        out["report_file"] = str(path)
    except Exception as e:
        out["report_file"] = f"not saved: {e}"
    return out


def _selftest_v14(b: CubaseBridge, feats: Dict[str, Any], rec: Any, write_tests: bool) -> None:
    """Checks of the 1.4.x features against the running Cubase. Read-only except the tempo-map probe, which
    moves the cursor and puts it back (only with write_tests)."""
    def run(name: str, fn: Any, fix: str = "") -> Any:
        try:
            ok, detail, val = fn()
            rec(name, ok, detail, fix)
            return val
        except CubaseError as e:
            rec(name, False, str(e), fix)
        except Exception as e:  # a bug in the new code must show up in the report, not abort it
            rec(name, False, f"{type(e).__name__}: {e}", "send this report")
        return None

    if not feats.get("direct_access"):
        rec("1.4 features", None, "DirectAccess not available: bulk reads, chains and units need Cubase 13.0.50+")
        return

    def bulk():
        r = get_param_all_channels.__wrapped__(tags=[1025], limit=400)
        return (r["channels"] > 0, f"{r['channels']} channels in {r['requests']} request(s); e.g. "
                + ", ".join(f"{x['name']}={list(x['values'].values())[:1]}" for x in r["rows"][:3]), r)
    bulk_r = run("bulk read (volume of every channel)", bulk, "script out of date? run neocp-install and Reload Scripts")

    def types():
        r = get_param_all_channels.__wrapped__(tags=[4102], limit=400)
        shown = [x for x in r["rows"] if x["values"] and any(v for v in x["values"].values())]
        return (bool(shown), f"output routing readable on {len(shown)} of {r['channels']} channels "
                + (f"(e.g. {shown[0]['name']} -> {list(shown[0]['values'].values())[0]})" if shown else ""), None)
    run("bulk read (output routing, tag 4102)", types)

    rows = (bulk_r or {}).get("rows") or []
    audio_row = next((x for x in rows if "Audio" in str(x.get("type"))), rows[0] if rows else None)
    if audio_row:
        def addr():
            _, oid, info = R.resolve_object(b, audio_row["name"], "mixconsole")
            return (oid == audio_row["id"], f"'{audio_row['name']}' resolved to id {oid}", None)
        run("address a channel by name", addr)
        uid = audio_row.get("uid")
        if uid:
            def by_uid():
                _, oid, _ = R.resolve_object(b, f"uid:{uid}", "mixconsole")
                return (oid == audio_row["id"], f"uid resolves to id {oid}", None)
            run("address a channel by uid", by_uid)

    def chain():
        best = None
        for x in rows[:80]:
            if "Audio" not in str(x.get("type")) and "Group" not in str(x.get("type")):
                continue
            r = get_chain.__wrapped__(x["id"])  # by id: names can repeat (two channels called 'veu 2')
            names = [sl.get("plugin") for sl in r.get("plugins", []) if sl.get("plugin")]
            if names:
                best = (x["name"], r, names)
                break
        if not best:
            return (None, "no channel with inserted plug-ins found among the first 80", None)
        cont = best[1].get("container") or {}
        objs = [p_.get("object_id") for p_ in best[1].get("plugins", [])[:3]]
        return (True, f"'{best[0]}': " + ", ".join(map(str, best[2][:6])) + f" (container '{cont.get('title')}' found by "
                f"{cont.get('how')}; plug-in object ids {objs})", None)
    run("insert chain of a channel", chain, "the insert container was not found: send this report")

    def send():
        if not audio_row:
            return (None, "no channel", None)
        r = send_destination.__wrapped__(audio_row["name"])
        return (None, "exposed: " + json.dumps(r, default=str)[:160] if r.get("exposed") else
                "not exposed by this Cubase (expected)", None)
    run("send destination probe", send)

    def perf():
        r = performance_probe.__wrapped__()
        return (None, "found: " + json.dumps(r["found"][:3], default=str) if r.get("exposed") else
                "Cubase's performance meter is not exposed (expected): use system_load", None)
    run("performance meter probe", perf)

    def load():
        r = system_load.__wrapped__(top=3, sample_s=0.3)
        cub = [x for x in r["audio_related"] if "cubase" in x["name"].lower()]
        return (bool(cub), f"CPU {r['cpu_percent_total']}%, Cubase " + (f"{cub[0]['cpu_percent_of_machine']}% / "
                f"{cub[0]['memory_mb']} MB" if cub else "NOT visible from the server") + f"; {r['verdict'][0]}", None)
    run("system load (Cubase process visible)", load, "the NeoCP server must run on the same PC as Cubase; pip install psutil")

    def health():
        h = b.health(probe=True)
        return (h.get("status") == "ok", f"{h.get('status')}; round trip {h.get('ping_ms')} ms", None)
    run("bridge health", health)

    def playing():
        r = b.is_playing(0.2)
        return (r["flag"] is None or r["flag"] == r["playing"], f"playing={r['playing']} flag={r['flag']} "
                f"stale={r['flag_stale']}", None)
    run("transport flag vs cursor movement", playing)

    if write_tests:
        def tmap():
            if b.is_playing(0.1)["playing"]:
                return (None, "skipped: the transport is running (stop it to probe the tempo map)", None)
            before = b.transport.get("cursor")
            r = get_tempo_map.__wrapped__(refresh=True)
            _settled_transport(b, want=before, timeout=1.0)
            same = before is None or b.transport.get("cursor") == before
            return (same, f"displays {r['display']}; {'constant' if r['constant'] else str(r['changes']) + ' tempo change(s)'} "
                    f"{r['bpm_min']}-{r['bpm_max']} BPM; cursor {'restored' if same else 'NOT restored: ' + str(before) + ' -> ' + str(b.transport.get('cursor'))}", None)
        run("tempo map probe (moves and restores the cursor)", tmap, "send this report: the time strings of your display format")

        def pos():
            before = b.transport.get("cursor")
            r = set_position.__wrapped__(bar=9)
            moved = b.transport.get("cursor")
            b.request("time", locator="cursor", value=str(before))  # raw: put back exactly what Cubase showed
            return (moved != before, f"set_position(bar=9): cursor {before} -> {moved} "
                    f"({'converted with the tempo map' if r.get('converted_with_tempo_map') else 'bars display'}); "
                    "check it is bar 9 in Cubase, then it was put back", None)
        run("set_position(bar=9) lands on bar 9 (check in Cubase)", pos)


# ============================================================ track mixer

@tool
def select_track(track: TrackRef) -> Dict[str, Any]:
    """Select a track by index or name (makes it the target of channel-strip / plug-in tools)."""
    return _select(bridge(), track)


@tool
def set_track_volume(track: TrackRef, db: Optional[float] = None, normalized: Optional[float] = None) -> Dict[str, Any]:
    """Set fader level of a track (index or name) in dB (e.g. -6.0; <= -120 = -inf) or as normalized 0..1."""
    b = bridge()
    pre = b.track_prefix(_resolve_track(b, track))
    return _set_level(b, f"{pre}.volume", db, normalized)


def _pan_label(value: Optional[float]) -> Optional[str]:
    """'C', 'L45' or 'R58' from the normalized pan value (0 = hard left, 0.5 = centre, 1 = hard right)."""
    if value is None:
        return None
    p = float(value) * 2.0 - 1.0
    pct = int(round(abs(p) * 100))
    return "C" if pct == 0 else (f"L{pct}" if p < 0 else f"R{pct}")


@tool
def set_track_pan(track: TrackRef, pan: float) -> Dict[str, Any]:
    """Set pan: -1.0 = hard left, 0 = center, 1.0 = hard right. The answer is a fresh READ of Cubase after the
    write: value (normalized), `label` (C / L45 / R58 computed from that value), `display` (Cubase's own text) and
    a warning when the two disagree or the value is not what was asked."""
    b = bridge()
    pre = b.track_prefix(_resolve_track(b, track))
    key = f"{pre}.pan"
    want = (max(-1.0, min(1.0, pan)) + 1.0) / 2.0
    b.set_and_wait(key, want)
    time.sleep(0.12)
    try:
        b.fresh([key])  # read it back from the script, not the echo of what was just written
    except CubaseError:
        pass
    st = b.get(key)
    shown = b.display(key)
    label = _pan_label(st["value"])
    out: Dict[str, Any] = {"track": b.channel_title(pre), "pan": pan, "value": st["value"], "label": label,
                           "display": shown, "value_source": "re-read after the write"}
    warns: List[str] = []
    if st["value"] is not None and abs(st["value"] - want) > 0.01:
        warns.append(f"asked for {_pan_label(want)}, Cubase now holds {label} (the channel may be in automation "
                     "Read mode, which ignores manual writes)")
    disp = re.sub(r"\s+", "", str(shown or "")).upper()
    if disp and label and disp[:1] in "LRC" and disp != label.upper() and disp not in {"CENTER", "CENTRO"}:
        warns.append(f"Cubase's text ({shown}) and the value ({label}) disagree: it may not have refreshed its "
                     "display yet; read it again with pan_overview")
    if warns:
        out["warnings"] = warns
    return out


def _group_members(b: CubaseBridge, group: str) -> Tuple[Optional[str], set]:
    """(canonical group name, normalized names of every channel that ends up in that group): the channels routed
    to it and, recursively, those routed to the groups inside it. Read from each channel's output (tag 4102)."""
    chans: List[Tuple[str, str, str]] = []  # (name, type, output display)
    off = 0
    while True:
        r = b.request("da_channels", root="mixconsole", offset=off, limit=60, tags=[4102], timeout=20)
        for c in r.get("channels", []):
            outp = next((str(p_.get("display") or "") for p_ in c.get("params", []) if p_.get("tag") == 4102), "")
            chans.append((str(c.get("title") or ""), str(c.get("type") or ""), outp))
        if not r.get("more") or not r.get("channels"):
            break
        off = r["next_offset"]
    want = _norm_name(group)
    groups = [n for n, t, _ in chans if "group" in t.lower() or "fx" in t.lower() or "output" in t.lower()]
    exact = [n for n in groups if _norm_name(n) == want]
    cand = exact or [n for n in groups if want in _norm_name(n)]
    if len(cand) != 1:
        if not cand:
            raise ValueError(f"no group named '{group}'")
        raise ValueError(f"'{group}' matches several groups, use the exact name: " + ", ".join(c.strip() for c in cand[:8]))
    canon = cand[0]
    members: set = set()
    todo = [_norm_name(canon)]
    seen = set(todo)
    while todo:
        g = todo.pop()
        for n, t, outp in chans:
            if _norm_name(outp) == g and _norm_name(n) not in members:
                members.add(_norm_name(n))
                if "group" in t.lower() and _norm_name(n) not in seen:
                    seen.add(_norm_name(n))
                    todo.append(_norm_name(n))
    return canon.strip(), members


@tool
def pan_overview(group: Optional[str] = None, names: Optional[List[str]] = None, start_page: int = 0,
                 max_seconds: float = 70.0) -> Dict[str, Any]:
    """Pan of MANY tracks at once: one row per track with name, normalized value, label (C / L45 / R58) and
    Cubase's own text. Cubase only exposes the pan through its 32-track mirror, so this walks the pages of the
    mirror (the bank is put back where it was). group = only the channels routed to that group (recursively,
    e.g. 'G - BONGOS'); names = name substrings. For a long project it works within `max_seconds` and says
    `complete: false` with `next_page`: call again with start_page=next_page and the same filters; rows are not
    repeated. Reading only."""
    b = bridge()
    size = b.bank_size
    max_seconds = max(10.0, min(float(max_seconds), 100.0))
    canon, members = (None, None)
    if group:
        canon, members = _group_members(b, group)
    want = [_norm_name(n) for n in (names or [])]
    view_page = b.bank_offset // size
    rows: List[Dict[str, Any]] = []
    t0 = time.time()
    pg = max(0, int(start_page))
    per_page = 0.0
    complete = True
    done_idx: set = set()
    try:
        first = True
        while True:
            t_page = time.time()
            if first:
                if b.move_bank(pg) < pg:
                    break
            else:
                # one "next" per page (verified by track names); a full walk only if it did not land where expected
                k = b.step_bank()
                if k is None:
                    break
                if k != pg * size and b.move_bank(pg) < pg:
                    break
            first = False
            if not b.bank_channels():
                break
            keys = [f"ch{c['bank_slot']}.pan" for c in b.bank_channels() if b.has(f"ch{c['bank_slot']}.pan")]
            try:
                b.fresh(keys)  # re-read straight from the script: the pushed state can lag after a page change
            except CubaseError:
                pass
            for c in b.bank_channels():
                if c["index"] in done_idx:
                    continue
                done_idx.add(c["index"])
                n = _norm_name(c["name"])
                if members is not None and n not in members:
                    continue
                if want and not any(w in n for w in want):
                    continue
                key = f"ch{c['bank_slot']}.pan"
                if not b.has(key):
                    continue
                st = b.get(key)
                rows.append({"index": c["index"], "name": c["name"].strip(), "value": None if st["value"] is None else round(st["value"], 4),
                             "label": _pan_label(st["value"]), "display": b.display(key)})
            per_page = max(per_page, time.time() - t_page)
            pg += 1
            if time.time() - t0 + per_page * 1.2 > max_seconds:
                complete = False
                break
    finally:
        if b.bank_offset // size != view_page:
            b.move_bank(view_page)
    out: Dict[str, Any] = {"count": len(rows), "complete": complete, "rows": rows}
    seen_names: Dict[str, List[int]] = {}
    for r_ in rows:
        seen_names.setdefault(_norm_name(r_["name"]), []).append(r_["index"])
    dups = {k: v for k, v in seen_names.items() if len(v) > 1}
    if dups:
        out["duplicate_names"] = {k: v for k, v in list(dups.items())[:20]}
        out["warnings"] = [("Several tracks share the same name" + (" and the group filter works by name, so copies that are NOT "
                            "routed to the group may be listed too" if group else "") + ": check `duplicate_names` (name -> "
                            "indexes) and use the index to tell them apart.")]
    if canon:
        out["group"] = canon
        out["group_members"] = len(members or ())
    if not complete:
        # the next page only if there is one: moving there below the limit proves it exists
        out["next_page"] = pg
        out["note"] = "PARTIAL: call pan_overview again with start_page=next_page and the same filters; rows are not repeated."
    return out


@tool
def set_track_state(track: TrackRef, mute: Optional[bool] = None, solo: Optional[bool] = None,
                    record_arm: Optional[bool] = None, monitor: Optional[bool] = None,
                    automation_read: Optional[bool] = None, automation_write: Optional[bool] = None,
                    open_editor: Optional[bool] = None, open_instrument: Optional[bool] = None) -> Dict[str, Any]:
    """Set any of mute / solo / record-arm / monitor / automation read / write, or open the track's
    editor / instrument window. Only given flags change."""
    b = bridge()
    idx = _resolve_track(b, track)
    pre = b.track_prefix(idx)
    for key, val in (("mute", mute), ("solo", solo), ("rec", record_arm), ("monitor", monitor),
                     ("aread", automation_read), ("awrite", automation_write),
                     ("editor", open_editor), ("instrument", open_instrument)):
        if val is not None:
            b.set_and_wait(f"{pre}.{key}", 1.0 if val else 0.0)
    return _channel_summary(b, pre, idx)


@tool
def set_send(track: TrackRef, send_slot: int, level_db: Optional[float] = None, on: Optional[bool] = None,
             pre_fader: Optional[bool] = None, normalized: Optional[float] = None) -> Dict[str, Any]:
    """Configure a send (slot 0-7) of a track: level in dB, on/off, pre/post fader. The send's destination
    must already be assigned in Cubase (see get_track_info → sends[].destination)."""
    b = bridge()
    pre = b.track_prefix(_resolve_track(b, track))
    sp = f"{pre}.send{int(send_slot)}"
    if on is not None:
        b.set_and_wait(f"{sp}.on", 1.0 if on else 0.0)
    if pre_fader is not None:
        b.set_and_wait(f"{sp}.prepost", 1.0 if pre_fader else 0.0)
    if level_db is not None or normalized is not None:
        _set_level(b, f"{sp}.level", level_db, normalized)
    return {"destination": (b.objects.get(sp) or {}).get("title"), "on": _flag(b, f"{sp}.on"),
            "level": _val(b, f"{sp}.level"), "pre_fader": _flag(b, f"{sp}.prepost")}


def _mixer_rows(b: CubaseBridge, meters: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows = []
    for c in b.bank_channels():
        pre = f"ch{c['bank_slot']}"
        rows.append({"index": c["index"], "name": c["name"], "volume": b.display(f"{pre}.volume"),
                     "pan": b.display(f"{pre}.pan"), "mute": _flag(b, f"{pre}.mute"), "solo": _flag(b, f"{pre}.solo"),
                     "arm": _flag(b, f"{pre}.rec"), "meter": meters.get(f"{pre}.meter"),
                     "peak": meters.get(f"{pre}.meterpeak"), "clip": meters.get(f"{pre}.meterclip")})
    return rows


def _read_meters(b: CubaseBridge) -> Dict[str, Any]:
    meters: Dict[str, Any] = {}
    try:
        for sid, v in b.request("meters")["slots"]:
            k = b.key_of(sid)
            if k:
                meters[k] = v
    except CubaseError:
        pass
    return meters


@tool
def mixer_overview(page: Optional[int] = None, all_pages: bool = False) -> Dict[str, Any]:
    """Compact mixer table (volume dB, pan, M/S/R, live meters). Cubase mirrors the mixer in pages of
    bank_size tracks (32): by default the current page is returned. page=N moves to that page first;
    all_pages=True walks every page (the bank is put back where it was) and returns all tracks."""
    b = bridge()
    start_page = b.bank_offset // b.bank_size
    if all_pages:
        rows: List[Dict[str, Any]] = []
        pg = 0
        while True:
            moved = b.move_bank(pg)
            if moved < pg:
                break
            page_rows = _mixer_rows(b, _read_meters(b))
            if not page_rows:
                break
            rows += page_rows
            pg += 1
        b.move_bank(start_page)
        return {"pages": pg, "page_size": b.bank_size, "tracks": rows}
    if page is not None and page != start_page:
        moved = b.move_bank(int(page))
        if moved < int(page):
            raise CubaseError(f"page {page} does not exist: the last page is {moved}")
    cur = b.bank_offset // b.bank_size
    return {"page": cur, "page_size": b.bank_size, "tracks": _mixer_rows(b, _read_meters(b)),
            "hint": "more tracks? call mixer_overview(page=N) or mixer_overview(all_pages=True)"}


@tool
def get_meters() -> Dict[str, Any]:
    """Live VU meter values (0..1) for all mirrored tracks and output busses."""
    b = bridge()
    res = b.request("meters")
    out: Dict[str, Any] = {}
    for sid, v in res["slots"]:
        key = b.key_of(sid)
        if not key:
            continue
        pre, _, kind = key.partition(".")
        name = (b.objects.get(pre) or {}).get("title")
        if not name:
            continue
        out.setdefault(name, {})[kind] = v
    return out


@tool
def bank(action: str = "reset", times: int = 1) -> Dict[str, Any]:
    """Move the mirrored mixer bank (for projects with many tracks): next | prev | reset | page (times = page
    number). Movement is verified with Cubase, so the reported indexes are always real."""
    b = bridge()
    cur = b.bank_offset // b.bank_size
    target = {"reset": 0, "next": cur + times, "prev": max(0, cur - times), "page": times}.get(action)
    if target is None:
        raise ValueError("action must be next | prev | reset | page")
    moved = b.move_bank(target)
    return {"bank_page": moved, "bank_offset": b.bank_offset, "requested_page": target,
            "at_last_page": moved < target, "tracks": b.bank_channels()}


# ============================================================ tracks: create / edit

TRACK_TYPES = {
    "audio": ("AddTrack", "Audio"), "audio_mono": ("AddTrack", "Audio Mono"),
    "instrument": ("AddTrack", "Instrument"), "midi": ("AddTrack", "MIDI"), "sampler": ("AddTrack", "Sampler"),
    "fx": ("AddTrack", "FX Channel"), "group": ("AddTrack", "Group Channel"), "folder": ("AddTrack", "Folder"),
    "marker": ("AddTrack", "Marker"), "chord": ("AddTrack", "Chord"), "arranger": ("AddTrack", "Arranger"),
    "tempo": ("AddTrack", "Tempo"), "signature": ("AddTrack", "Signature"), "ruler": ("AddTrack", "Ruler"),
    "transpose": ("AddTrack", "TransposeTrack"), "vca": ("AddTrack", "VCA Fader"), "video": ("AddTrack", "Video"),
    "dialog": ("AddTrack", "OpenDialog"), "from_preset": ("AddTrack", "From Track Presets"),
}


@tool
def create_track(track_type: str = "midi", count: int = 1, after_track: Optional[TrackRef] = None) -> Dict[str, Any]:
    """Add tracks. track_type: audio, audio_mono, instrument, midi, sampler, fx, group, folder, marker, chord,
    arranger, tempo, signature, ruler, transpose, vca, video, dialog (opens Add Track dialog), from_preset.
    New tracks are inserted below the selected track (after_track selects first).
    Note: 'instrument' may open Cubase's instrument chooser; 'midi' + load_plugin is fully scriptable."""
    b = bridge()
    if track_type not in TRACK_TYPES:
        raise ValueError(f"track_type must be one of {', '.join(TRACK_TYPES)}")
    if after_track is not None:
        _select(b, after_track)
    before = len(b.bank_channels())
    for _ in range(max(1, int(count))):
        b.command(*TRACK_TYPES[track_type])
        time.sleep(0.35)
    b.wait_for(lambda: len(b.bank_channels()) >= min(b.bank_size, before + count), 2.0)
    return {"created": track_type, "count": count, "selected_track": b.channel_title("sel"),
            "tracks": b.bank_channels()}


@tool
def track_operation(operation: str, track: Optional[TrackRef] = None, confirm: bool = False) -> Dict[str, Any]:
    """Operations on the selected track (track selects first): duplicate | remove (needs confirm=True) |
    remove_empty (needs confirm) | fold | unfold | move_to_folder | lock | freeze | disable | colorize |
    select_next | select_prev | select_all_events | show_automation | hide_automation | rename (starts inline rename)."""
    b = bridge()
    if track is not None:
        _select(b, track)
    ops = {
        "duplicate": ("Project", "Duplicate Tracks"),
        "remove": ("Project", "Remove Selected Tracks"),
        "remove_empty": ("Project", "Remove Empty Tracks"),
        "fold": ("Project", "Folding: Fold Tracks"), "unfold": ("Project", "Folding: Unfold Tracks"),
        "move_to_folder": ("Project", "Folding: Tracks To Folder"),
        "lock": ("Edit", "Lock/Unlock Track"),
        "freeze": ("Edit", "Freeze/Unfreeze Selected Tracks (with Current Settings)"),
        "disable": ("Audio", "Disable/Enable Track"),
        "colorize": ("Project", "Set Track/Event Color"),
        "select_next": ("Project", "Select Track: Next"), "select_prev": ("Project", "Select Track: Prev"),
        "select_all_events": ("Edit", "Select All on Tracks"),
        "show_automation": ("Automation", "Show Used Automation (Selected Tracks)"),
        "hide_automation": ("Automation", "Hide All Automation"),
        "rename": ("Edit", "Rename First Selected Track"),
    }
    if operation not in ops:
        raise ValueError(f"operation must be one of {', '.join(ops)}")
    if operation in ("remove", "remove_empty") and not confirm:
        return {"error": "destructive: call again with confirm=True"}
    cat, cmd = ops[operation]
    if (cat, cmd) not in b.command_ids:
        cat, cmd = _best_command(cmd)
    b.command(cat, cmd)
    time.sleep(0.3)
    return {"done": operation, "selected_track": b.channel_title("sel"), "tracks": b.bank_channels()}


# ============================================================ commands

def _best_command(text: str) -> tuple:
    hits = _search(text, 1)
    if not hits:
        raise CubaseError(f"no command matching '{text}'")
    return hits[0]["category"], hits[0]["command"]


def _search(query: str, limit: int, category: Optional[str] = None) -> List[Dict[str, Any]]:
    q = query.lower().strip()
    words = [w for w in re.split(r"\W+", q) if w]
    scored = []
    for c in commands():
        if category and c["category"].lower() != category.lower():
            continue
        hay = f'{c["category"]} {c["group"]} {c["label"]} {c["command"]}'.lower()
        if not all(w in hay for w in words):
            continue
        score = 0
        lab = c["label"].lower()
        if lab == q or c["command"].lower() == q:
            score += 100
        if lab.startswith(q):
            score += 30
        score -= len(lab) * 0.1
        scored.append((score, c))
    scored.sort(key=lambda x: -x[0])
    return [c for _, c in scored[:limit]]


@tool
def search_commands(query: str, category: Optional[str] = None, limit: int = 25) -> Dict[str, Any]:
    """Search Cubase's 1400+ key commands (menu functions) by words, e.g. 'quantize', 'bounce', 'export mixdown',
    'add marker', 'zoom full', 'render in place'. Returns category/command pairs for execute_command."""
    hits = _search(query, limit, category)
    b = _bridge if (_bridge and _bridge.connected) else None
    for h in hits:
        if b:
            h["available"] = (h["category"], h["command"]) in b.command_ids
    return {"results": hits}


@tool
def list_command_categories() -> Dict[str, int]:
    """All key-command categories with their number of commands."""
    out: Dict[str, int] = {}
    for c in commands():
        out[c["category"]] = out.get(c["category"], 0) + 1
    return dict(sorted(out.items()))


@tool
def execute_command(category: str, command: str, times: int = 1) -> Dict[str, Any]:
    """Run a Cubase key command by its internal category/command (see search_commands), e.g.
    ("Edit","Undo"), ("Quantize Category","Quantize"), ("AddTrack","MIDI"), ("File","Save")."""
    b = bridge()
    if (category, command) not in b.command_ids:
        hits = _search(command, 1, category) or _search(f"{category} {command}", 1)
        if hits and (hits[0]["category"], hits[0]["command"]) in b.command_ids:
            category, command = hits[0]["category"], hits[0]["command"]
    if (category, command) not in b.command_ids:
        return {"error": f"'{category}/{command}' is not bound in the Cubase script.",
                "fix": "If it is a valid Cubase key command (e.g. new in Cubase 16, see Edit > Key Commands), call "
                       "bind_new_command with the exact category and command name, then reload scripts in Cubase."}
    for _ in range(max(1, int(times))):
        b.command(category, command)
        time.sleep(0.08)
    return {"executed": f"{category}/{command}", "times": times}


@tool
def bind_new_command(category: str, command: str) -> Dict[str, Any]:
    """Make any Cubase key command available (e.g. new Cubase 16 functions such as stem separation, Strum,
    Stretch Selection, Instrument Stacks), using the category and the INTERNAL command name as shown in
    Edit > Key Commands. Re-installs the MIDI Remote script; then press 'Reload Scripts' in Cubase's MIDI Remote
    tab and call reconnect."""
    from .install import add_extra_command, reinstall_everywhere
    global _COMMANDS
    lst = add_extra_command(category, command)
    paths = reinstall_everywhere()
    _COMMANDS = None
    return {"bound": f"{category}/{command}", "extra_commands": lst, "script_reinstalled": paths,
            "next": "In Cubase: MIDI Remote tab > Reload Scripts, then call reconnect."}


QUICK = {
    "undo": ("Edit", "Undo"), "redo": ("Edit", "Redo"), "save": ("File", "Save"),
    "save_new_version": ("File", "Save New Version"), "copy": ("Edit", "Copy"), "cut": ("Edit", "Cut"),
    "paste": ("Edit", "Paste"), "delete": ("Edit", "Delete"), "duplicate": ("Edit", "Duplicate"),
    "select_all": ("Edit", "Select All"), "select_none": ("Edit", "Select None"),
    "split_at_cursor": ("Edit", "Split at Cursor"), "glue": ("Edit", "Glue"),
    "quantize": ("Quantize Category", "Quantize"), "undo_quantize": ("Quantize Category", "Undo Quantize"),
    "quantize_ends": ("Quantize Category", "Quantize Ends"), "quantize_lengths": ("Quantize Category", "Quantize Lengths"),
    "legato": ("MIDI", "Legato"), "delete_doubles": ("MIDI", "Delete Doubles"), "dissolve_part": ("MIDI", "Dissolve Part"),
    "bounce_midi": ("MIDI", "Bounce"), "insert_marker": ("Marker", "Insert Marker"),
    "insert_cycle_marker": ("Marker", "Insert Cycle Marker"), "snap_on_off": ("Edit", "Snap On/Off"),
    "zoom_full": ("Zoom", "Zoom Full"), "open_mixer": ("Devices", "Mixer"), "open_editor": ("Edit", "Open"),
    "loop_selection": ("Transport", "Loop Selection"), "locators_to_selection": ("Transport", "Locators to Selection"),
    "export_mixdown": ("File", "Export Audio Mixdown"), "import_midi": ("File", "Import MIDI File"),
    "import_audio": ("File", "Import Audio File"), "mute_events": ("Edit", "Mute Events"),
    "unmute_all": ("Edit", "Unmute All"), "unsolo_all": ("Edit", "Deactivate All Solo"),
    "render_in_place": ("Render in Place", "Render"), "send_all_notes_off": ("MIDI", "Send All Notes Off Message"),
}


def project_action(action: str) -> Dict[str, Any]:
    b = bridge()
    if action not in QUICK:
        raise ValueError(f"action must be one of {', '.join(QUICK)}")
    cat, cmd = QUICK[action]
    if (cat, cmd) not in b.command_ids:
        cat, cmd = _best_command(cmd)
    b.command(cat, cmd)
    time.sleep(0.15)
    return {"done": action, "command": f"{cat}/{cmd}"}


project_action.__doc__ = ("Common edit/project actions. action: " + ", ".join(QUICK) +
                          ". (Edit actions act on the current selection in the project window.)")
project_action = tool(project_action)


@tool
def set_quantize_grid(grid: str = "1/16", triplet: bool = False, dotted: bool = False) -> Dict[str, Any]:
    """Set the project quantize value: 1/1, 1/2, 1/4, 1/8, 1/16, 1/32, 1/64, 1/128 (+ triplet / dotted toggles)."""
    b = bridge()
    m = {"1/1": "1th", "1/2": "2th", "1/4": "4th", "1/8": "8th", "1/16": "16th", "1/32": "32th", "1/64": "64th", "1/128": "128th"}
    if grid not in m:
        raise ValueError(f"grid must be one of {', '.join(m)}")
    b.command("Quantize Category", f"Set Quantize to {m[grid]}")
    if triplet:
        b.command("Quantize Category", "Toggle Quantize Triplet")
    if dotted:
        b.command("Quantize Category", "Toggle Quantize Dotted")
    return {"grid": grid, "triplet_toggled": triplet, "dotted_toggled": dotted}


# ============================================================ channel strip (selected track)

def _target(b: CubaseBridge, track: Optional[TrackRef]) -> Dict[str, Any]:
    if track is not None:
        return _select(b, track)
    return {"name": b.channel_title("sel")}


@tool
def set_eq_band(band: int, track: Optional[TrackRef] = None, on: Optional[bool] = None, gain_db: Optional[float] = None,
                freq_hz: Optional[float] = None, q: Optional[float] = None, filter_type: Optional[float] = None) -> Dict[str, Any]:
    """Channel EQ of a track (selected track if omitted). band 1-4. gain_db (-24..24), freq_hz (20..20000),
    q (display value), filter_type as normalized 0..1 (Cubase cycles through band types)."""
    b = bridge()
    tgt = _target(b, track)
    p = f"sel.eq{int(band)}"
    if on is not None:
        b.set_and_wait(f"{p}.on", 1.0 if on else 0.0)
    elif any(v is not None for v in (gain_db, freq_hz, q)):
        b.set_and_wait(f"{p}.on", 1.0)
    if gain_db is not None:
        b.set_display_target(f"{p}.gain", gain_db, tolerance=0.1)
    if freq_hz is not None:
        b.set_display_target(f"{p}.freq", freq_hz, tolerance=max(1.0, freq_hz * 0.01), iterations=16)
    if q is not None:
        b.set_display_target(f"{p}.q", q, tolerance=0.05)
    if filter_type is not None:
        b.set_and_wait(f"{p}.type", filter_type)
    return {"track": tgt.get("name"), "band": band, "on": _flag(b, f"{p}.on"), "gain": _val(b, f"{p}.gain"),
            "freq": _val(b, f"{p}.freq"), "q": _val(b, f"{p}.q"), "type": _val(b, f"{p}.type")}


@tool
def set_pre_filter(track: Optional[TrackRef] = None, low_cut_hz: Optional[float] = None, low_cut_on: Optional[bool] = None,
                   high_cut_hz: Optional[float] = None, high_cut_on: Optional[bool] = None,
                   gain_db: Optional[float] = None, phase_invert: Optional[bool] = None,
                   bypass: Optional[bool] = None) -> Dict[str, Any]:
    """Pre-section of the channel strip: low/high cut filters, input gain, phase, bypass."""
    b = bridge()
    tgt = _target(b, track)
    if low_cut_on is not None or low_cut_hz is not None:
        b.set_and_wait("sel.pre.lcon", 1.0 if (low_cut_on is not False) else 0.0)
    if low_cut_hz is not None:
        b.set_display_target("sel.pre.lcfreq", low_cut_hz, tolerance=max(1.0, low_cut_hz * 0.01), iterations=16)
    if high_cut_on is not None or high_cut_hz is not None:
        b.set_and_wait("sel.pre.hcon", 1.0 if (high_cut_on is not False) else 0.0)
    if high_cut_hz is not None:
        b.set_display_target("sel.pre.hcfreq", high_cut_hz, tolerance=max(5.0, high_cut_hz * 0.01), iterations=16)
    if gain_db is not None:
        b.set_display_target("sel.pre.gain", gain_db, tolerance=0.1)
    if phase_invert is not None:
        b.set_and_wait("sel.pre.phase", 1.0 if phase_invert else 0.0)
    if bypass is not None:
        b.set_and_wait("sel.pre.bypass", 1.0 if bypass else 0.0)
    return {"track": tgt.get("name"), **{k: _val(b, f"sel.pre.{k}") for k in
                                         ("bypass", "gain", "phase", "lcon", "lcfreq", "hcon", "hcfreq")}}


@tool
def set_strip_module(module: str, track: Optional[TrackRef] = None, active: Optional[bool] = None,
                     bypass: Optional[bool] = None, open_editor: Optional[bool] = None) -> Dict[str, Any]:
    """Channel-strip modules: module = gate | comp | tools | sat | limit. Toggle active / bypass / editor."""
    b = bridge()
    tgt = _target(b, track)
    pre = f"sel.strip.{module}"
    if not b.has(f"{pre}.on"):
        raise ValueError("module must be gate|comp|tools|sat|limit")
    for k, v in (("on", active), ("bypass", bypass), ("edit", open_editor)):
        if v is not None:
            b.set_and_wait(f"{pre}.{k}", 1.0 if v else 0.0)
    return {"track": tgt.get("name"), "module": module, **_plugin(b, pre)}


@tool
def set_insert_state(slot: int, track: Optional[TrackRef] = None, active: Optional[bool] = None,
                     bypass: Optional[bool] = None, open_editor: Optional[bool] = None) -> Dict[str, Any]:
    """Insert slot (0-15) of a track: activate/deactivate, bypass, open/close the plug-in window.
    BYPASS IS NOT DEACTIVATE: a bypassed plug-in still processes (and costs CPU) in many plug-ins; to free CPU
    use active=False (the slot's power switch). The answer says which one was changed and warns when you ask
    for a bypass to save CPU."""
    b = bridge()
    tgt = _target(b, track)
    pre = f"sel.ins{int(slot)}"
    for k, v in (("on", active), ("bypass", bypass), ("edit", open_editor)):
        if v is not None:
            b.set_and_wait(f"{pre}.{k}", 1.0 if v else 0.0)
    out = {"track": tgt.get("name"), "slot": slot, **_plugin(b, pre)}
    if bypass is True and active is None:
        out["note"] = ("bypass only bypasses the sound: the plug-in may keep using CPU. To release the CPU "
                       "use active=False (deactivate).")
    return out


@tool
def set_instrument_parameter(index: int, value: float, track: Optional[TrackRef] = None) -> Dict[str, Any]:
    """Set parameter #index (0-15) of the current parameter bank of the track's instrument (normalized 0..1).
    Use instrument_parameter_bank to page; get_selected_track_info lists names/values."""
    b = bridge()
    tgt = _target(b, track)
    st = b.set_and_wait(f"sel.inst.p{int(index)}", value)
    return {"track": tgt.get("name"), "parameter": st["value_title"], "value": st["value"], "display": b.display(f"sel.inst.p{int(index)}")}


@tool
def instrument_parameter_bank(direction: str = "next") -> Dict[str, Any]:
    """Page the selected instrument's 16-parameter bank: next | prev | reset."""
    b = bridge()
    b.action(f"inst_params_{direction}")
    time.sleep(0.2)
    return {"parameters": [{"index": i, **_val(b, f"sel.inst.p{i}")} for i in range(16) if b.has(f"sel.inst.p{i}")]}


@tool
def set_quick_control(index: int, value: float, track: Optional[TrackRef] = None, focused: bool = False) -> Dict[str, Any]:
    """Set track quick control 0-7 (normalized 0..1). focused=True targets the focused quick controls instead."""
    b = bridge()
    if focused:
        key = f"fqc{int(index)}"
        tgt = {"name": "focused"}
    else:
        tgt = _target(b, track)
        key = f"sel.qc{int(index)}"
    st = b.set_and_wait(key, value)
    return {"track": tgt.get("name"), "quick_control": index, "name": st["value_title"], "display": b.display(key)}


# ============================================================ DirectAccess: plug-ins & host objects

@tool
def explore_host_objects(root: str = "selected", object_id: Optional[int] = None, depth: int = 2,
                         max_nodes: int = 200, track: Optional[TrackRef] = None) -> Dict[str, Any]:
    """Browse Cubase's internal object tree (DirectAccess, Cubase 13.0.50+). root: selected (selected track's
    channel: inserts, sends, instrument...), mixconsole, transport, bank0. Each node lists id, title, type,
    number of parameters and children. Use with get_object_parameters / set_object_parameter."""
    b = bridge()
    if track is not None:
        _select(b, track)
    return b.request("da_tree", root=root, object_id=object_id, depth=depth, max_nodes=max_nodes, timeout=10)


@tool
def find_host_objects(query: str = "", root: str = "selected", track: Optional[TrackRef] = None,
                      depth: int = 6, limit: int = 40, max_nodes: int = 2000) -> Dict[str, Any]:
    """Search the DirectAccess object tree by title/type (e.g. a plug-in name like 'Compressor', 'Insert', 'EQ').
    The search visits at most max_nodes objects (default 2000, raise it for projects with ~200 channels):
    `complete` says whether the whole tree was searched; when it is false the answer is INCOMPLETE ('stopped_by':
    'max_nodes' or 'limit') and a warning says what to do."""
    b = bridge()
    if track is not None:
        _select(b, track)
    r = b.request("da_find", root=root, query=query, depth=depth, limit=limit, max_nodes=int(max_nodes), timeout=30)
    if r.get("complete") is False:
        if r.get("stopped_by") == "max_nodes":
            r["warning"] = (f"INCOMPLETE: the search stopped after {r.get('visited')} nodes with {r.get('unvisited')} "
                            "still unvisited. Raise max_nodes, lower depth, or search a smaller subtree.")
        else:
            r["warning"] = f"limit={limit} reached: there may be more matches (raise limit)."
    return r


# Cubase parameter titles follow the UI language: the same control is "Mute" in English and "Enmudecer" in Spanish.
# A title filter is therefore expanded with the other language's word (and German for the common ones).
_TITLE_WORDS = [
    ("mute", "enmudecer", "stummschalten"), ("solo", "solo", "solo"), ("volume", "volumen", "lautstärke"),
    ("level", "nivel", "pegel"), ("output", "salida", "ausgang"), ("input", "entrada", "eingang"),
    ("read", "leer", "lesen"), ("write", "escribir", "schreiben"), ("automation", "automatización", "automation"),
    ("gain", "ganancia", "gain"), ("pan", "panorama", "pan"), ("threshold", "umbral", "schwellwert"),
    ("attack", "ataque", "attack"), ("release", "liberación", "release"), ("frequency", "frecuencia", "frequenz"),
    ("solo defeat", "anular solo", "solo aufheben"), ("meter", "medidor", "meter"), ("peak", "pico", "spitze"),
    ("insert", "inserción", "insert"), ("send", "envío", "send"), ("phase", "fase", "phase"),
    ("width", "ancho", "breite"), ("bypass", "bypass", "bypass"), ("monitor", "monitor", "monitor"),
]


def _title_filters(text: Optional[str]) -> Optional[List[str]]:
    """The filter text plus its translations (None when there is no filter)."""
    if not text:
        return None
    t = str(text).strip().lower()
    out = [t]
    for words in _TITLE_WORDS:
        for w in words:
            if w and w in t:
                for other in words:
                    if other != w:
                        v = t.replace(w, other)
                        if v not in out:
                            out.append(v)
    return out


REF_HELP = ("object_id: a host object id (int, as before) or a NAME that stays valid when Cubase renumbers objects: "
            "'Lead Vocal' (mixer channel), 'uid:<uid>', or 'Lead Vocal/Pro-Q 3' (insert plug-in of that channel; "
            "add #2 for the second match). Names are looked up in the 'mixconsole' root.")

TAG_READ_AUTOMATION = 4014
AUTOMATABLE_CHANNEL_TAGS = {1025, 1027, 1028}  # volume, mute, solo: ignored while the channel is in Read mode


def _num(display: Any, units: Optional[str] = None) -> Optional[float]:
    if display is None:
        return None
    text = f"{display} {units}".strip() if units else str(display)
    return _parse_number(text)


def _journal_context(b: CubaseBridge, info: Optional[Dict[str, Any]]) -> None:
    j = getattr(b, "journal", None)
    if j is not None and info:
        j.set_context(channel=info.get("channel"), plugin=info.get("plugin"))


def _reread(b: CubaseBridge, root: str, object_id: int, tag: int, res: Dict[str, Any], settle: float = 0.1) -> None:
    """Replace the answer of a write by an independent re-read of the parameter. The value returned right
    after a write can be the echo of what was just written; the state that counts is what Cubase holds a
    moment later. Adds value_source and, for on/off flags, 'on'."""
    time.sleep(settle)
    try:
        res.update(b.request("da_get", root=root, object_id=object_id, tag=tag, timeout=5))
        res["value_source"] = f"re-read {int(settle * 1000)} ms after the write"
    except CubaseError:
        res["value_source"] = "write echo (the re-read failed)"
    if res.get("value") is not None and root == "mixconsole" and tag in (1027, 1028, 4014):
        res["on"] = bool(res["value"] > 0.5)


def _write_gap(res: Dict[str, Any], value: Optional[float], display: Optional[str], plain: bool) -> Optional[str]:
    """Describe how a written parameter differs from what was asked, or None when it matches."""
    got_v, got_d, units = res.get("value"), res.get("display"), res.get("units")
    if display is not None and _num(display) is None:
        # a word, not a number ('In', 'Out', 'Activo'): a discrete switch. Compare the text Cubase shows now
        want = re.sub(r"[\W_]+", "", str(display)).lower()
        got = re.sub(r"[\W_]+", "", str(got_d or "")).lower()
        if want and got and not (got.startswith(want) or want.startswith(got)):
            return (f"asked for '{display}', Cubase shows '{str(got_d).strip()}': no discrete value of this control "
                    "matches that text (write value=0/1 instead, or read the exact display with get_object_parameters)")
        return None
    if display is not None or plain:
        target = _num(display) if display is not None else (None if value is None else float(value))
        got = _num(got_d, units)
        if target is None or got is None or got in (float("inf"), float("-inf")) or target in (float("inf"), float("-inf")):
            return None
        if abs(got - target) > max(0.05, abs(target) * 0.01):
            return f"asked for {display if display is not None else value}, Cubase now shows {got_d} {units or ''}".strip()
        return None
    if value is not None and got_v is not None:
        want = min(1.0, max(0.0, float(value)))
        if abs(got_v - want) > 0.002:
            return f"asked for normalized {round(want, 4)}, parameter is {got_v} (shows {got_d} {units or ''})".strip()
    return None


def _write_warnings(b: CubaseBridge, root: str, object_id: int, tag: int, res: Dict[str, Any],
                    value: Optional[float] = None, display: Optional[str] = None, plain: bool = False) -> List[str]:
    """Warnings for a parameter write that did not land as requested (clamped, snapped, ignored by automation)."""
    gap = _write_gap(res, value, display, plain)
    if gap is None:
        return []
    time.sleep(0.06)  # the host may apply the change a moment later: look again before complaining
    try:
        res.update(b.request("da_get", root=root, object_id=object_id, tag=tag, timeout=5))
    except CubaseError:
        pass
    gap = _write_gap(res, value, display, plain)
    if gap is None:
        return []
    warns = [f"The written value did not stick: {gap}."]
    if root == "mixconsole" and tag in AUTOMATABLE_CHANNEL_TAGS:
        try:
            ra = b.request("da_get", root=root, object_id=object_id, tag=TAG_READ_AUTOMATION, timeout=5)
            if (ra.get("value") or 0) > 0.5:
                warns.append("This channel is in automation Read mode, so Cubase ignores manual writes to it. "
                             "Turn Read off, or change a plug-in parameter (e.g. an output/gain control) instead.")
        except CubaseError:
            pass
    gv = res.get("value")
    if gv is not None and (gv <= 0.0005 or gv >= 0.9995) and not warns[1:]:
        warns.append("The value sits at an end of the parameter's range: it was probably clamped. "
                     "Check the scale (see set_object_parameter_units).")
    elif not warns[1:]:
        warns.append("Cubase changed the value: the parameter may move in fixed steps or have a narrower range.")
    return warns


@tool
def get_object_parameters(object_id: Union[int, str], root: str = "selected", filter: Optional[str] = None,
                          offset: int = 0, limit: int = 64, full: bool = False, exact: bool = False,
                          sort: str = "tag") -> Dict[str, Any]:
    """List the parameters of a host object (e.g. a plug-in found with find_host_objects): tag, title,
    normalized value, display value + units. filter matches parameter titles (e.g. 'threshold'; the English,
    Spanish and German title of common controls are tried together: 'mute' also finds 'Enmudecer'; when nothing
    matches the answer says so and lists the real titles); exact=True
    matches the whole title only ('Band 4 Gain' does not also return 'Band 4 Gain Mode'). Within the page the
    parameters are sorted by tag (sort='tag', default; sort='title' or 'none' for Cubase's own order), so
    plug-ins whose native order is scrambled (Pro-Q 3) read predictably: band n lives at tags 4201+13(n-1)...
    object_id: a host object id (int), or a name that survives Cubase renumbering: 'Lead Vocal' (channel),
    'uid:<uid>', 'Lead Vocal/Pro-Q 3' (insert plug-in; #2 for the second match)."""
    b = bridge()
    root, oid, info = R.resolve_object(b, object_id, root)
    variants = _title_filters(filter)
    res = b.request("da_params", root=root, object_id=oid, filters=variants, offset=offset, limit=limit, full=full,
                    timeout=15, **({"exact": True} if exact else {}))
    prms = res.get("params") or []
    if variants and not prms and offset == 0:
        # an empty list is NOT "off": say that nothing matched and show what the object calls its parameters
        every = b.request("da_params", root=root, object_id=oid, limit=60, timeout=15).get("params") or []
        res["warning"] = (f"0 parameters match {variants} (also tried the English/Spanish/German title). This is NOT "
                          "the parameter being off: the title is different in this Cubase language.")
        res["available_titles"] = [{"tag": x.get("tag"), "title": x.get("title")} for x in every[:60]]
    if sort == "tag":
        prms.sort(key=lambda x: (x.get("tag") is None, x.get("tag")))
    elif sort == "title":
        prms.sort(key=lambda x: str(x.get("title") or "").lower())
    if info:
        res["resolved"] = {**info, "root": root, "object_id": oid}
    return res


@tool
def set_object_parameter(object_id: Union[int, str], tag: int, value: Optional[float] = None,
                         display: Optional[str] = None, plain: bool = False, root: str = "selected") -> Dict[str, Any]:
    """Set a host-object/plug-in parameter: value = normalized 0..1 (or plain units when plain=True, API 1.3),
    or display = text as Cubase would display it (e.g. '-12 dB', '2.5 ms').
    Returns "warnings" when the value did not land as asked (clamped to the range, snapped to steps, or ignored
    because the channel is in automation Read mode). To set real units without computing normalized values use
    set_object_parameter_units. object_id: int id, or a name ('Lead Vocal', 'uid:..', 'Lead Vocal/Pro-Q 3')."""
    if value is None and display is None:
        raise ValueError("give value or display")
    b = bridge()
    root, oid, info = R.resolve_object(b, object_id, root)
    _journal_context(b, info)
    res = b.request("da_set", root=root, object_id=oid, tag=tag, value=value, display=display, plain=plain)
    _reread(b, root, oid, tag, res)
    warns = _write_warnings(b, root, oid, tag, res, value, display, plain)
    fz = _frozen_warning(b, root, tag, info)
    if fz:
        warns.append(fz)
    if info:
        res["resolved"] = {**info, "root": root, "object_id": oid}
    if warns:
        res["warnings"] = warns
    return res


# ---------------------------------------------------------------- frozen tracks
# Checked on Cubase 16.0.5: every audio channel has a "freeze" parameter (tag 4113) that reads "Activ." (1) while
# the track is frozen; the channel's insert container then has "Activo" (4097) off. A frozen track's plug-ins can
# still be read and changed, but nothing they do is heard until it is unfrozen. Writing freeze makes Cubase open
# a dialog (unfreeze: a confirmation; freeze: "Opciones de congelar canal" with the tail length) and it does not
# answer the bridge until the person accepts it on screen.
TAG_FREEZE = 4113


def _frozen_warning(b: CubaseBridge, root: str, tag: int, info: Optional[Dict[str, Any]]) -> Optional[str]:
    """Warning for a write inside a channel that is frozen (only when the channel is known by name)."""
    cid = (info or {}).get("channel_id")
    if cid is None or root != "mixconsole" or tag == TAG_FREEZE:
        return None
    try:
        r = b.request("da_get", root="mixconsole", object_id=cid, tag=TAG_FREEZE, timeout=3)
        if float(r.get("value") or 0) > 0.5:
            return (f"Channel '{info.get('channel')}' is FROZEN: the value was written but nothing it changes is "
                    "heard until the track is unfrozen (unfreeze_track).")
    except Exception:  # a channel without the parameter, or a slow Cubase: no warning rather than a failure
        return None
    return None


def _frozen_channels(b: CubaseBridge, names: Optional[List[str]] = None) -> Tuple[List[Dict[str, Any]], int]:
    """(frozen channels, channels that have the freeze parameter) for the whole project."""
    want = [n.lower() for n in (names or [])]
    frozen: List[Dict[str, Any]] = []
    checked, off = 0, 0
    while True:
        r = b.request("da_channels", root="mixconsole", offset=off, limit=60, tags=[TAG_FREEZE], timeout=25)
        for c in r.get("channels", []):
            fl = _flag_of(c, TAG_FREEZE)
            if fl is None:
                continue
            if want and not any(w in str(c.get("title")).lower() for w in want):
                continue
            checked += 1
            if fl:
                frozen.append({"name": c.get("title"), "id": c.get("id"), "type": c.get("type")})
        if not r.get("more") or not r.get("channels"):
            break
        off = r["next_offset"]
    return frozen, checked


@tool
def frozen_tracks(names: Optional[List[str]] = None) -> Dict[str, Any]:
    """Which tracks are FROZEN, in the whole project (a few requests). A frozen track's plug-ins can be read and
    changed, but nothing they do is heard until it is unfrozen. names = optional name substrings to look at.
    Read-only."""
    b = bridge()
    frozen, checked = _frozen_channels(b, names)
    return {"checked": checked, "frozen_count": len(frozen), "frozen": [f["name"] for f in frozen],
            "channels": frozen,
            "note": "Frozen tracks do not react to plug-in changes. unfreeze_track unfreezes one (Cubase asks for "
                    "a confirmation on screen)." if frozen else "No frozen tracks."}


@tool
def unfreeze_track(track: Union[int, str], wait_s: float = 60.0) -> Dict[str, Any]:
    """Unfreeze ONE track so its plug-ins sound again. Asks Cubase once (never retried: a repeat would toggle it
    back). Cubase shows a confirmation dialog on screen and does not answer NeoCP until the person accepts it, so
    this waits up to `wait_s` seconds (max 100) for the freeze flag to change; if nobody accepted in time it says
    so and leaves the request pending: accept it in Cubase and check with frozen_tracks. Freezing again is
    deliberately not offered: Cubase asks for the tail length and renders. Not recorded in the change journal."""
    b = bridge()
    root, oid, info = R.resolve_object(b, track, "mixconsole")
    if (info or {}).get("plugin"):
        raise ValueError("give a track (channel), not a plug-in")
    name = (info or {}).get("channel") or str(track)
    cur = b.request("da_get", root=root, object_id=oid, tag=TAG_FREEZE, timeout=5)
    if float(cur.get("value") or 0) < 0.5:
        return {"track": name, "frozen": False, "status": "already_unfrozen"}
    wait = max(5.0, min(float(wait_s), 100.0))
    j = getattr(b, "journal", None)
    with (j.suspended() if j is not None else contextlib.nullcontext()):
        try:
            b.request("da_set", root=root, object_id=oid, tag=TAG_FREEZE, value=0.0, timeout=8)
        except CubaseTimeout:
            pass  # expected: Cubase is waiting for the confirmation dialog
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(2.0)
        try:
            r = b.request("da_get", root=root, object_id=oid, tag=TAG_FREEZE, timeout=4)
        except CubaseError:
            continue  # Cubase is still waiting for the dialog, or the bridge is pausing for a moment
        if float(r.get("value") or 0) < 0.5:
            return {"track": name, "frozen": False, "status": "unfrozen"}
    return {"track": name, "frozen": True, "status": "waiting_for_confirmation",
            "note": f"Cubase did not finish within {wait:.0f} s: it is waiting for the confirmation on screen. "
                    "Accept it there and check with frozen_tracks. NeoCP did not repeat the request."}


@tool
def set_plugin_parameter(plugin: str, parameter: str, value: Optional[float] = None, display: Optional[str] = None,
                         track: Optional[TrackRef] = None) -> Dict[str, Any]:
    """Convenience: find a plug-in on the (selected) track by name and set one parameter by (partial) title.
    Returns "warnings" when the value did not land as asked."""
    b = bridge()
    if track is not None:
        _select(b, track)
    found = b.request("da_find", root="selected", query=plugin, depth=6, limit=10, timeout=15)["found"]
    found = [f for f in found if f.get("params")]
    if not found:
        raise CubaseError(f"plug-in '{plugin}' not found on the selected track")
    obj = found[0]
    params = b.request("da_params", root="selected", object_id=obj["id"], filter=parameter, limit=5)["params"]
    if not params:
        raise CubaseError(f"parameter '{parameter}' not found in '{obj.get('title')}'")
    p = params[0]
    res = b.request("da_set", root="selected", object_id=obj["id"], tag=p["tag"], value=value, display=display)
    out = {"plugin": obj.get("title"), "object_id": obj["id"], "parameter": p.get("title"), "result": res}
    warns = _write_warnings(b, "selected", obj["id"], p["tag"], res, value, display)
    if warns:
        out["warnings"] = warns
    return out


@tool
def list_available_plugins(slot_object_id: int, filter: Optional[str] = None, collection: Optional[int] = None,
                           limit: int = 100, offset: int = 0) -> Dict[str, Any]:
    """List plug-ins that can be loaded into a plug-in slot object (DirectAccess plug-in manager, Cubase 15+).
    Find slot ids with explore_host_objects/find_host_objects (insert slots, instrument slot)."""
    return bridge().request("da_plugins", root="selected", object_id=slot_object_id, filter=filter,
                            collection=collection, limit=limit, offset=offset, timeout=15)


@tool
def load_plugin(slot_object_id: int, plugin_uid: Optional[str] = None, plugin_name: Optional[str] = None) -> Dict[str, Any]:
    """Load a plug-in into a slot (Cubase 15+). Give plugin_uid from list_available_plugins, or plugin_name
    to pick the first match."""
    b = bridge()
    if not plugin_uid:
        if not plugin_name:
            raise ValueError("give plugin_uid or plugin_name")
        items = b.request("da_plugins", root="selected", object_id=slot_object_id, filter=plugin_name, limit=5,
                          timeout=15).get("items", [])
        if not items:
            raise CubaseError(f"no plug-in matching '{plugin_name}'")
        plugin_uid = items[0].get("pluginuid") or items[0].get("uid")
        if not plugin_uid:
            raise CubaseError(f"could not read UID from entry {items[0]}")
    res = b.request("da_load_plugin", root="selected", object_id=slot_object_id, uid=plugin_uid)
    return {"loaded": plugin_uid, **res}


@tool
def remove_plugin(slot_object_id: int) -> Dict[str, Any]:
    """Empty a plug-in slot (Cubase 15+)."""
    return bridge().request("da_reset_plugin", root="selected", object_id=slot_object_id)


# ============================================================ bulk reads, chains, real units

@tool
def get_param_all_channels(parameter: Optional[str] = None, tags: Optional[List[int]] = None,
                           types: Optional[List[str]] = None, names: Optional[List[str]] = None,
                           root: str = "mixconsole", limit: int = 400, full: bool = False) -> Dict[str, Any]:
    """Read ONE parameter of EVERY mixer channel in a few requests (instead of one call per channel).
    parameter = title substring (e.g. 'Salida' / 'Output', 'Volumen'), and/or tags=[4102] for exact tags.
    types filters by channel type substring (e.g. ['AudioChannel','GroupChannel','FxChannel']), names by
    channel title substring. Returns one row per channel with the display value of the parameter, e.g. its
    output routing. Requests are paced so Cubase is never flooded. full=True also returns normalized values.
    Common channel tags: volume 1025, mute 1027, solo 1028, output 4102, read automation 4014."""
    if not parameter and not tags:
        raise ValueError("give parameter (title substring) and/or tags")
    b = bridge()
    rows: List[Dict[str, Any]] = []
    off, pages = 0, 0
    while len(rows) < limit:
        r = b.request("da_channels", root=root, offset=off, limit=min(40, limit - len(rows)),
                      filters=_title_filters(parameter), tags=tags, types=types, names=names, params_limit=4, timeout=20)
        pages += 1
        for c in r.get("channels", []):
            vals: Dict[str, Any] = {}
            for prm in c.get("params", []):
                key = prm.get("title") or str(prm.get("tag"))
                shown = f"{prm.get('display')} {prm.get('units') or ''}".strip() if prm.get("display") is not None else None
                vals[key] = ({"display": shown, "value": prm.get("value"), "tag": prm.get("tag")} if full else shown)
            rows.append({"name": c.get("title"), "type": c.get("type"), "id": c.get("id"), "uid": c.get("uid"),
                         "values": vals})
        if not r.get("more") or not r.get("channels"):
            break
        off = r["next_offset"]
    out: Dict[str, Any] = {"channels": len(rows), "requests": pages, "truncated": len(rows) >= limit, "rows": rows}
    if rows and not any(r["values"] for r in rows):
        out["warning"] = (f"no channel reported a parameter matching {_title_filters(parameter) or tags}: an empty "
                          "answer is NOT 'off'. Try tags=[...] (language independent) or another title.")
    return out


def _slot_active(slot: Dict[str, Any]) -> Optional[bool]:
    """True/False from the slot's 'activate' switch (tag 4098: 'Activo' / 'Desact.'); None when it has none."""
    a = slot.get("activate")
    if not a or slot.get("empty"):
        return None
    if a.get("value") is not None:
        return float(a["value"]) > 0.5
    d = str(a.get("display") or "").strip().lower()
    if not d:
        return None
    return not d.startswith(("desact", "off", "inact", "no"))


@tool
def get_chain(channel: Union[int, str], include_params: bool = True, max_params: int = 8,
              params_filter: Optional[List[str]] = None, container_id: Optional[int] = None) -> Dict[str, Any]:
    """The whole insert chain of a mixer channel in ONE call: slot, plug-in name, uid, bypass state, `active`
    (False when the plug-in is switched OFF with its power button, different from bypass) and the
    first few parameters (or those matching params_filter titles, e.g. ['gain','threshold']) with their display
    values. channel = name ('Lead Vocal'), 'uid:<uid>' or host object id. The insert container is found
    automatically (container_id overrides it). Follow up with get_object_parameters('Channel/Plugin') for all
    the parameters of one plug-in."""
    b = bridge()
    ch = R.resolve_channel(b, channel)
    res = b.request("da_chain", root="mixconsole", object_id=ch["id"], include_params=include_params,
                    max_params=max_params, params_filter=params_filter, container_id=container_id, timeout=30)
    slots = []
    for s in res.get("slots", []):
        item: Dict[str, Any] = {"slot": s.get("slot"), "plugin": s.get("name") or None,
                                "object_id": s.get("plugin_id") or s.get("id"), "slot_object_id": s.get("slot_id") or s.get("id"),
                                "uid": s.get("uid")}
        if s.get("activate"):
            item["activate"] = {"title": s["activate"].get("title"), "display": s["activate"].get("display"),
                                "tag": s["activate"].get("tag")}
        act = _slot_active(s)
        if act is not None:
            item["active"] = act  # False = switched OFF (not the same as bypass): it does nothing and costs no CPU
        if s.get("empty"):
            item["empty"] = True
        if s.get("bypassed") is not None:
            item["bypassed"] = s["bypassed"]
        if s.get("bypass"):
            item["bypass_display"] = s["bypass"].get("display")
        if s.get("params"):
            item["params"] = {p.get("title"): (f"{p.get('display')} {p.get('units') or ''}".strip()) for p in s["params"]}
            item["param_tags"] = {p.get("title"): p.get("tag") for p in s["params"]}
        slots.append(item)
    out = {"channel": (res.get("channel") or {}).get("title") or ch.get("title"), "channel_id": ch["id"],
           "container": res.get("container"), "plugins": [s for s in slots if not s.get("empty")],
           "empty_slots": [s["slot"] for s in slots if s.get("empty")]}
    if res.get("warnings"):
        out["warnings"] = res["warnings"]
    return out


def _unit_from_display(units: Optional[str]) -> Optional[str]:
    u = (units or "").strip().lower()
    return {"db": "db", "hz": "hz", "khz": "hz", "ms": "ms", "s": "ms", "%": "pct"}.get(u)


def _search_by_display(write, check, result: Dict[str, Any], meta: Dict[str, Any], target: float,
                       tol: float) -> tuple:
    """Find the normalized value whose DISPLAY equals target. Starts from the current value and moves toward
    the target (never sweeping the whole range, so there is no jump to the extremes while audio plays)."""
    cur = meta.get("value")
    cur_d = _num(meta.get("display"), meta.get("units"))
    if cur is None or cur_d is None or cur_d in (float("inf"), float("-inf")):
        return False, "The parameter's display is not numeric, so its real units cannot be searched."
    step = 0.02
    probe = cur + step if cur <= 0.98 else cur - step
    pd = _num(write(probe).get("display"), meta.get("units"))
    if pd is None or pd == cur_d:
        return False, "Changing the parameter does not change its display: cannot search in real units."
    rising = (pd > cur_d) == (probe > cur)  # does the display grow with the normalized value?
    x_prev, d_prev, x, d = cur, cur_d, probe, pd
    # walk toward the target with growing steps until the target is bracketed
    for _ in range(30):
        if abs(d - target) <= tol * 0.5:
            return check(write(x)), None
        want_up = (target > d) == rising
        if (target - d) * (target - d_prev) <= 0:  # target between previous and current sample
            break
        nx = x + (step if want_up else -step)
        step *= 2
        if nx >= 1.0 or nx <= 0.0:
            nx = min(1.0, max(0.0, nx))
            if nx == x:
                return False, f"Target {target:g} is outside what the parameter can show (nearest: {d:g})."
        x_prev, d_prev = x, d
        x = nx
        nd = _num(write(x).get("display"), meta.get("units"))
        if nd is None:
            return False, "Display stopped being numeric during the search."
        d = nd
    lo, hi = (x_prev, x) if x_prev < x else (x, x_prev)
    for _ in range(18):
        mid = (lo + hi) / 2
        res = write(mid)
        got = _num(res.get("display"), res.get("units"))
        result.update(res)
        if got is None:
            return False, "Display stopped being numeric during the search."
        if abs(got - target) <= tol * 0.5:
            break
        if (got < target) == rising:
            lo = mid
        else:
            hi = mid
    return check(result), None


@tool
def plugin_profiles(reload: bool = False) -> Dict[str, Any]:
    """Which plug-in profiles NeoCP knows (how a normalized 0..1 value maps to dB / Hz / ms for a plug-in), where
    they come from (built-in or your own files) and any file that failed to load. set_object_parameter_units uses
    them as a fast path and always verifies against Cubase's display. To add a plug-in, drop a .json file with the
    same format as neocp/data/plugin_profiles.json in the profiles folder (NEOCP_PROFILES, default
    Documents/NeoCP/profiles); your files are checked before the built-in ones. reload=True re-reads the files
    (no restart needed). Read-only."""
    st = SC.load_profiles(reload=bool(reload))
    return {"profiles": st["profiles"], "errors": st["errors"], "user_folder": st["dir"],
            "user_folder_exists": Path(st["dir"]).is_dir(),
            "format": {"schema": 1, "profiles": [{"id": "my-plugin", "plugin": "regex of the plug-in name",
                                                  "params": [{"title": "regex of the parameter title",
                                                              "scale": {"name": "...", "type": "linear|log",
                                                                        "unit": "db|hz|ms|pct", "lo": 0, "hi": 1}}]}],
                       "note": "log: lo plus decades (or hi); optional tag_bands for plug-ins whose parameter "
                               "titles change with the language (see the built-in Pro-Q 3 entry)."}}


@tool
def set_object_parameter_units(object_id: Union[int, str], tag: int, value: float, unit: Optional[str] = None,
                               root: str = "selected") -> Dict[str, Any]:
    """Set a plug-in/host parameter in REAL units (dB, Hz, kHz, ms, s, %) without computing normalized values.
    Uses a built-in table of scales for common plug-ins (Pro-Q 3 band gain/frequency/output, Pro-L 2 gain,
    Pro-C 2 threshold, Blue Cat's Gain), then Cubase's own plain-value conversion (Cubase 15+), then a search on
    the displayed number. Every result is verified against Cubase's display; the answer says which method worked,
    what is displayed and the deviation from the request, and warns when the target could not be reached (e.g. out of range).
    object_id: int id, or a name ('Lead Vocal/Pro-Q 3'). Find tags with get_object_parameters or get_chain."""
    b = bridge()
    root, oid, info = R.resolve_object(b, object_id, root)
    _journal_context(b, info)
    target, uname = SC.canonical_unit(float(value), unit)
    meta = b.request("da_get", root=root, object_id=oid, tag=tag, timeout=8)
    nodes = b.request("da_nodes", root=root, ids=[oid], timeout=5).get("nodes", [{}])
    plugin = (nodes[0] or {}).get("title")
    ptitle = meta.get("title")
    if uname is None:
        uname = _unit_from_display(meta.get("units"))
    tol = SC.tolerance(uname, target)
    tried: List[str] = []
    warnings: List[str] = []
    result: Dict[str, Any] = {}

    def check(res: Dict[str, Any]) -> bool:
        got = _num(res.get("display"), res.get("units"))
        result.update(res)
        return got is not None and got not in (float("inf"), float("-inf")) and abs(got - target) <= tol

    def write(v: float, **kw: Any) -> Dict[str, Any]:
        r_ = b.request("da_set", root=root, object_id=oid, tag=tag, value=min(1.0, max(0.0, v)), **kw)
        _reread(b, root, oid, tag, r_, settle=0.06)
        return r_

    method = None
    scale = SC.find_scale(plugin, ptitle, tag)
    if scale and (uname is None or scale.unit == uname):
        if not scale.lo - 1e-9 <= target <= scale.hi + 1e-9:
            warnings.append(f"{target:g} {scale.unit} is outside the range of this parameter "
                            f"({scale.lo:g}..{scale.hi:g}); it will be clamped.")
        tried.append("table")
        if check(write(scale.to_norm(target))):
            method = "table"
    if method is None:
        tried.append("plain")
        try:
            res = b.request("da_set", root=root, object_id=oid, tag=tag, value=target, plain=True)
            _reread(b, root, oid, tag, res, settle=0.06)
            if check(res):
                method = "plain"
        except CubaseError:
            pass  # API < 1.3 or not supported for this parameter
    if method is None:
        tried.append("search")
        found_ok, why = _search_by_display(write, check, result, meta, target, tol)
        if found_ok:
            method = "search"
        elif why:
            warnings.append(why)
    got = _num(result.get("display"), result.get("units"))
    out: Dict[str, Any] = {"requested": f"{target:g} {uname or ''}".strip(), "method": method or "none",
                           "tried": tried, "normalized": result.get("value"),
                           "display": f"{result.get('display')} {result.get('units') or ''}".strip(),
                           "parameter": ptitle, "plugin": plugin}
    if got is not None and got not in (float("inf"), float("-inf")):
        out["deviation"] = round(got - target, 3)
    if method is None:
        orig = meta.get("value")
        if orig is not None:  # leave the parameter where it was rather than at a failed probe value
            try:
                write(float(orig))
                out["restored_original"] = True
            except CubaseError:
                pass
        warnings.append(f"Could not reach {target:g} {uname or ''}: Cubase showed {out['display']} (original value restored).")
        if root == "mixconsole" and tag in AUTOMATABLE_CHANNEL_TAGS:
            try:
                ra = b.request("da_get", root=root, object_id=oid, tag=TAG_READ_AUTOMATION, timeout=5)
                if (ra.get("value") or 0) > 0.5:
                    warnings.append("This channel is in automation Read mode: Cubase ignores manual writes to it.")
            except CubaseError:
                pass
    if info:
        out["resolved"] = {**info, "root": root, "object_id": oid}
    if warnings:
        out["warnings"] = warnings
    return out


@tool
def send_destination(channel: Union[int, str], send_slot: int = 0, destination: Optional[str] = None) -> Dict[str, Any]:
    """Probe/set where a send of a mixer channel goes (e.g. which FX channel). DirectAccess may not expose the
    destination of a send; this tool looks for a destination-like parameter in the send object and reports what
    it found. With destination='FX Reverb' it tries to set it (by display name) and verifies the result. If the
    host does not expose it, the answer says so (the send destination can then only be changed in Cubase)."""
    b = bridge()
    ch = R.resolve_channel(b, channel)
    found = b.request("da_find", root="mixconsole", object_id=ch["id"], query="send", depth=5, limit=40, timeout=20)
    nodes = found.get("found", [])
    cands = []
    for n in nodes:
        if not n.get("params"):
            continue
        prm = b.request("da_params", root="mixconsole", object_id=n["id"], filter="dest", limit=6, timeout=10)["params"]
        prm += [p for p in b.request("da_params", root="mixconsole", object_id=n["id"], filter="destino", limit=6,
                                     timeout=10)["params"] if p not in prm]
        for p in prm:
            cands.append({"object_id": n["id"], "object": n.get("title"), "tag": p.get("tag"),
                          "parameter": p.get("title"), "display": p.get("display")})
    out: Dict[str, Any] = {"channel": ch.get("title"), "send_objects_found": len(nodes),
                           "destination_parameters": cands}
    if not cands:
        out["exposed"] = False
        out["note"] = ("No destination parameter was found in the send objects: Cubase's DirectAccess does not "
                       "expose the send destination on this version. Set it in Cubase (send slot menu).")
        return out
    out["exposed"] = True
    if destination is None:
        return out
    pick = cands[min(max(send_slot, 0), len(cands) - 1)]
    res = b.request("da_set", root="mixconsole", object_id=pick["object_id"], tag=pick["tag"], display=destination)
    out["set"] = {**pick, "result_display": res.get("display")}
    if destination.casefold() not in str(res.get("display") or "").casefold():
        out["warnings"] = [f"Asked for '{destination}', Cubase shows '{res.get('display')}'."]
    return out


# ============================================================ control room

@tool
def control_room(level: Optional[float] = None, mute: Optional[bool] = None, dim: Optional[bool] = None,
                 click: Optional[bool] = None, click_level: Optional[float] = None,
                 reference_level: Optional[bool] = None, talkback: Optional[bool] = None) -> Dict[str, Any]:
    """Control Room main monitor (Cubase Pro / Nuendo with Control Room enabled). Levels normalized 0..1."""
    b = bridge()
    if not b.has("cr.level"):
        raise CubaseError("Control Room is not available")
    for key, v in (("cr.level", level), ("cr.clicklevel", click_level)):
        if v is not None:
            b.set_and_wait(key, v)
    for key, v in (("cr.mute", mute), ("cr.dim", dim), ("cr.click", click), ("cr.reflevel", reference_level),
                   ("cr.talkback", talkback)):
        if v is not None:
            b.set_and_wait(key, 1.0 if v else 0.0)
    return {k: _val(b, f"cr.{k}") for k in ("level", "mute", "dim", "click", "clicklevel", "reflevel", "talkback")}


# ============================================================ raw controls

@tool
def list_controls(prefix: str = "") -> Dict[str, Any]:
    """Advanced: list the bridge's raw control keys (e.g. prefix 'sel.' or 'ch0.') with current values."""
    b = bridge()
    out = {}
    for i, k in enumerate(b.keys):
        if b.kinds[i] == "v" and k.startswith(prefix):
            out[k] = _val(b, k)
        if len(out) >= 300:
            break
    return out


@tool
def set_control(key: str, value: float) -> Dict[str, Any]:
    """Advanced: set any raw control (see list_controls) to a normalized 0..1 value."""
    b = bridge()
    st = b.set_and_wait(key, value)
    return {"key": key, **st}


# ============================================================ music generation

def _notes_result(notes: List[Dict], **meta) -> Dict[str, Any]:
    end = max((n["start"] + n["duration"] for n in notes), default=0)
    return {**meta, "length_beats": round(end, 3), "count": len(notes), "notes": notes}


@tool
def music_theory(key: str = "C major", chord: Optional[str] = None, octave: int = 4) -> Dict[str, Any]:
    """Scale notes of a key (e.g. 'A minor', 'D dorian', 'F# harmonic_minor') and diatonic triads/7ths;
    optionally decode a chord symbol."""
    root, scale = M.parse_key(key)
    notes = M.scale_notes(key, octave)
    out: Dict[str, Any] = {"key": key, "scale": scale, "notes": [M.midi_to_note(n) for n in notes], "midi": notes,
                           "available_scales": sorted(M.SCALES)}
    if len(M.SCALES[scale]) == 7:
        nums = ["I", "II", "III", "IV", "V", "VI", "VII"]
        triads = []
        for i in range(7):
            sc = M.SCALES[scale]
            t = [sc[i], sc[(i + 2) % 7] + (12 if (i + 2) >= 7 else 0), sc[(i + 4) % 7] + (12 if (i + 4) >= 7 else 0)]
            third, fifth = t[1] - t[0], t[2] - t[0]
            q = "" if (third, fifth) == (4, 7) else "m" if (third, fifth) == (3, 7) else "dim" if (third, fifth) == (3, 6) else "aug"
            name = M.NOTE_NAMES[(root + sc[i]) % 12] + q
            rn = nums[i] if q in ("", "aug") else nums[i].lower()
            triads.append({"degree": rn + ("o" if q == "dim" else "+" if q == "aug" else ""), "chord": name})
        out["diatonic_chords"] = triads
    if chord:
        ch = M.parse_chord(chord, octave)
        out["chord"] = {"symbol": chord, "notes": [M.midi_to_note(n) for n in ch], "midi": ch}
    return out


@tool
def generate_chord_progression(chords: List[str], key: Optional[str] = None, beats_per_chord: float = 4.0,
                               octave: int = 4, rhythm: str = "sustain", velocity: int = 90,
                               add_bass: bool = False, voice_leading: bool = True) -> Dict[str, Any]:
    """Notes for a chord progression. chords: symbols ['Am','F','C','G'] or roman numerals ['vi','IV','I','V']
    with key. rhythm: sustain | quarters | eighths | offbeat | charleston | pop."""
    notes = M.chord_progression(chords, key, beats_per_chord, octave, velocity,
                                "voice_lead" if voice_leading else "root", rhythm, add_bass)
    return _notes_result(notes, chords=chords)


def generate_drum_pattern(style: str = "rock", bars: int = 2, swing: float = 0.0, humanize: float = 0.0,
                          fill: bool = False, velocity: int = 100, custom_grid: Optional[Dict[str, str]] = None,
                          seed: Optional[int] = None) -> Dict[str, Any]:
    notes = M.drum_pattern(style, bars, swing, velocity, humanize, fill, custom_grid, seed)
    return _notes_result(notes, style=style, drum_map={k: v for k, v in M.DRUMS.items()})


generate_drum_pattern.__doc__ = (
    "GM drum pattern (16 steps/bar). style: " + ", ".join(sorted(M.DRUM_STYLES)) +
    '. custom_grid example: {"kick":"X...X...X...X...","snare":"....X.......X...","closed_hat":"x.x.x.x.x.x.x.x."}'
    " (X accent, x hit, o ghost). Instruments: " + ", ".join(M.DRUMS))
generate_drum_pattern = tool(generate_drum_pattern)


@tool
def generate_bassline(chords: List[str], key: Optional[str] = None, style: str = "root_fifth",
                      beats_per_chord: float = 4.0, octave: int = 2, velocity: int = 100,
                      seed: Optional[int] = None) -> Dict[str, Any]:
    """Bass line following chords. style: root | root_fifth | octave | eighths | syncopated | walking | arp."""
    return _notes_result(M.bassline(chords, key, beats_per_chord, style, octave, velocity, seed), style=style)


@tool
def generate_arpeggio(chords: List[str], key: Optional[str] = None, pattern: str = "up", rate: float = 0.25,
                      beats_per_chord: float = 4.0, octave: int = 4, octaves: int = 2, gate: float = 0.8,
                      velocity: int = 90, seed: Optional[int] = None) -> Dict[str, Any]:
    """Arpeggiate chords. pattern: up | down | updown | random | converge. rate in beats (0.25 = 1/16)."""
    return _notes_result(M.arpeggio(chords, key, beats_per_chord, pattern, rate, octave, octaves, gate, velocity, seed))


@tool
def generate_melody(key: str = "C major", bars: int = 4, chords: Optional[List[str]] = None,
                    beats_per_chord: float = 4.0, octave: int = 5, density: float = 0.65,
                    contour: str = "arch", velocity: int = 95, seed: Optional[int] = None) -> Dict[str, Any]:
    """Scale-aware melody; strong beats land on chord tones when chords are given. contour: arch | rising |
    falling | wave | random. Change seed for variations."""
    return _notes_result(M.melody(key, bars, octave, density, chords, beats_per_chord, contour, velocity, seed))


@tool
def transform_notes(notes: List[Dict[str, Any]], transpose: int = 0, shift_beats: float = 0.0,
                    quantize_grid: Optional[float] = None, quantize_strength: float = 1.0,
                    humanize_timing: float = 0.0, humanize_velocity: int = 0,
                    velocity_scale: float = 1.0, seed: Optional[int] = None, strum_beats: float = 0.0,
                    strum_direction: str = "down", stretch_factor: float = 1.0) -> Dict[str, Any]:
    """Transform a note list: transpose, shift, quantize (grid in beats), humanize, scale velocities,
    strum chords (strum_beats per note, direction down|up|alternate – like Cubase 16 Strum) and stretch
    timing (stretch_factor 2 = half time, 0.5 = double time – like Cubase 16 Stretch Selection)."""
    n = M.normalize_notes(notes)
    if stretch_factor and stretch_factor != 1.0:
        n = M.stretch(n, stretch_factor)
    if strum_beats:
        n = M.strum(n, strum_beats, strum_direction)
    if transpose:
        n = M.transpose(n, transpose)
    if shift_beats:
        n = M.shift(n, shift_beats)
    if quantize_grid:
        n = M.quantize(n, quantize_grid, quantize_strength)
    if humanize_timing or humanize_velocity:
        n = M.humanize(n, humanize_timing, humanize_velocity, seed)
    if velocity_scale != 1.0:
        n = [{**x, "velocity": int(max(1, min(127, x["velocity"] * velocity_scale)))} for x in n]
    return _notes_result(n)


def _export_dir() -> Path:
    d = Path(os.environ.get("NEOCP_EXPORT_DIR", Path.home() / "Documents" / "NeoCP"))
    d.mkdir(parents=True, exist_ok=True)
    return d


@tool
def export_midi_file(tracks: Dict[str, List[Dict[str, Any]]], filename: str = "neocp.mid",
                     tempo: Optional[float] = None, time_signature: str = "4/4") -> Dict[str, Any]:
    """Write a multi-track MIDI file, e.g. {"Drums": [...], "Bass": [...]} (tracks starting with 'drum' use
    channel 10). Saved to ~/Documents/NeoCP (or NEOCP_EXPORT_DIR). Drag it into Cubase or use
    project_action('import_midi')."""
    if tempo is None:
        try:
            tempo = float(bridge().transport.get("tempo") or 120)
        except CubaseError:
            tempo = 120.0
    num, den = (int(x) for x in time_signature.split("/"))
    path = _export_dir() / Path(filename).name
    if path.suffix.lower() not in (".mid", ".midi"):
        path = path.with_suffix(".mid")
    M.write_midi_file(str(path), tracks, tempo, (num, den))
    return {"path": str(path), "tracks": {k: len(v) for k, v in tracks.items()}, "tempo": tempo}


# ============================================================ notes into Cubase

_play_stop = threading.Event()


@tool
def play_notes(notes: List[Dict[str, Any]], track: Optional[TrackRef] = None, bpm: Optional[float] = None,
               channel: int = 0) -> Dict[str, Any]:
    """Audition notes live through the 'NeoCP Notes' port into the selected (monitored/armed) track
    without recording. notes: [{"pitch": 60 | "C4", "start": beats, "duration": beats, "velocity": 1-127}]."""
    from .performer import play_notes as _play
    b = bridge()
    if track is not None:
        _select(b, track)
    tempo = float(bpm or b.transport.get("tempo") or 120)
    _play_stop.clear()
    return _play(b.link, M.normalize_notes(notes), tempo, channel, stop=_play_stop)


@tool
def stop_notes() -> Dict[str, Any]:
    """Stop a running play_notes / record_notes_to_track playback and send all-notes-off."""
    from .performer import all_notes_off
    _play_stop.set()
    if _bridge:
        all_notes_off(_bridge.link)
    return {"stopped": True}


@tool
def record_notes_to_track(track: TrackRef, notes: List[Dict[str, Any]], start_bar: float = 1.0,
                          speed: float = 1.0, quantize_after: bool = False, preroll_beats: float = 4.0,
                          channel: int = 0, beats_per_bar: int = 4) -> Dict[str, Any]:
    """Write notes into a MIDI/instrument track by recording them (the API cannot insert notes directly).
    Steps: select + record-arm the track, put the cursor before start_bar, start recording, play the notes on
    the 'NeoCP Notes' port in sync, stop, restore tempo/arm. speed > 1 temporarily raises the tempo
    (max 300 BPM) to record faster — note positions stay musically identical. quantize_after runs Cubase's
    Quantize on the new part. Requirements: precount off, track input = 'All MIDI Inputs' or 'NeoCP Notes'.
    notes: [{"pitch": 60 | "C4", "start": beats from start_bar, "duration": beats, "velocity": 1-127}]."""
    from .performer import play_notes as _play, all_notes_off
    b = bridge()
    canon = M.normalize_notes(notes)
    if not canon:
        raise ValueError("no notes")
    idx = _resolve_track(b, track)
    pre = b.track_prefix(idx)
    name = b.select_track(idx)
    was_armed = _flag(b, f"{pre}.rec")
    if _flag(b, "transport.play"):
        transport.__wrapped__("stop")
    original_tempo = float(b.transport.get("tempo") or 120)
    rec_tempo = min(300.0, original_tempo * max(0.25, float(speed)))
    pre_beats = preroll_beats if start_bar > 1 or preroll_beats == 0 else 0.0
    start_pos = start_bar - pre_beats / beats_per_bar
    if start_pos < 1:
        pre_beats = (start_bar - 1) * beats_per_bar
        start_pos = 1
    try:
        b.set_and_wait(f"{pre}.rec", 1.0)
        if rec_tempo != original_tempo:
            b.request("tempo", bpm=rec_tempo)
        _locate(b, "cursor", start_pos, beats_per_bar=beats_per_bar)
        time.sleep(0.2)
        latency = float(os.environ.get("NEOCP_RECORD_LATENCY_MS", "0")) / 1000.0
        t_start = time.perf_counter() + latency  # timeline beat 0 = when record is sent (+ latency, may be < 0)
        b.set("transport.record", 1.0)
        b.wait_for(lambda: bool(_flag(b, "transport.record")), 2.0)
        _play_stop.clear()
        stats = _play(b.link, M.shift(canon, pre_beats), rec_tempo, channel, stop=_play_stop, t0=t_start)
        time.sleep(60.0 / rec_tempo * 0.5)
    finally:
        all_notes_off(b.link)
        b.set("transport.stop", 1.0)
        time.sleep(0.1)
        b.set("transport.stop", 0.0)
        b.set("transport.record", 0.0)
        time.sleep(0.2)
        if rec_tempo != original_tempo:
            b.request("tempo", bpm=original_tempo)
        if not was_armed:
            b.set(f"{pre}.rec", 0.0)
    if quantize_after:
        time.sleep(0.2)
        b.command("Quantize Category", "Quantize")
    return {"track": name, "recorded_notes": len(canon), "start_bar": start_bar, "record_tempo": rec_tempo,
            "restored_tempo": original_tempo, "timing": stats, "quantized": quantize_after}


@tool
def create_song_sketch(key: str = "A minor", progression: Optional[List[str]] = None, bars: int = 8,
                       drum_style: str = "pop", bass_style: str = "root_fifth", chord_rhythm: str = "pop",
                       include_melody: bool = True, tempo: Optional[float] = None, seed: Optional[int] = None,
                       record_to_tracks: Optional[Dict[str, TrackRef]] = None, start_bar: float = 1.0,
                       speed: float = 1.0) -> Dict[str, Any]:
    """One-shot arrangement: drums, bass, chords (and melody) in a key, exported as a multi-track MIDI file.
    record_to_tracks optionally maps parts to existing Cubase tracks to record them directly, e.g.
    {"drums": "Drums", "bass": "Bass", "chords": "Keys", "melody": "Lead"}."""
    prog = progression or (["i", "VI", "III", "VII"] if "min" in key.lower() or key.strip().endswith("m") else ["I", "V", "vi", "IV"])
    per = 4.0
    reps = max(1, int(bars * 4 / (per * len(prog))))
    full = list(prog) * reps
    parts = {
        "drums": M.drum_pattern(drum_style, bars, fill=True, seed=seed),
        "bass": M.bassline(full, key, per, bass_style, 2, 100, seed),
        "chords": M.chord_progression(full, key, per, 4, 85, "voice_lead", chord_rhythm),
    }
    if include_melody:
        parts["melody"] = M.melody(key, bars, 5, 0.6, full, per, "arch", 95, seed)
    if tempo:
        try:
            set_tempo.__wrapped__(tempo)
        except Exception:
            pass
    exp = export_midi_file.__wrapped__({k.capitalize(): v for k, v in parts.items()}, "song_sketch.mid", tempo)
    if isinstance(exp, str):
        exp = json.loads(exp)
    result: Dict[str, Any] = {"key": key, "progression": full, "midi_file": exp,
                              "parts": {k: len(v) for k, v in parts.items()}}
    if record_to_tracks:
        rec = {}
        for part, trk in record_to_tracks.items():
            if part in parts:
                r = record_notes_to_track.__wrapped__(trk, parts[part], start_bar, speed)
                rec[part] = json.loads(r) if isinstance(r, str) else r
        result["recorded"] = rec
    return result


# ============================================================ listening ("ears")

_last_listen: Dict[str, Any] = {}
DEFAULT_ANALYSES = ["loudness", "dynamics", "stereo", "spectrum", "tempo", "key", "chords"]


def _bars_from_seconds(sec: float, bpm: float, start_bar: float = 1.0, beats_per_bar: int = 4) -> float:
    return round(start_bar + sec / (60.0 / bpm * beats_per_bar), 2)


def _audio_health(rep: Dict[str, Any], audio: Any, sr: int, playing: Optional[bool]) -> None:
    """Flag audio-engine dropouts / suspicious silence in a capture (overloaded ASIO-Guard or CPU)."""
    from . import audio as A
    d = A.detect_dropouts(audio, sr)
    rep["dropouts"] = {k: d[k] for k in ("count", "silent_s", "gaps")}
    rep["silence_ratio"] = d["silence_ratio"]
    warns = rep.setdefault("warnings", [])
    if d["count"] >= 3 or d["silent_s"] > 0.25:
        warns.append(f"{d['count']} dropouts of digital silence ({d['silent_s']} s in total) in the middle of the "
                     "signal: the audio engine is probably overloaded (ASIO-Guard / CPU / buffer size). "
                     "The measurement is NOT reliable; run system_load and fix the load first.")
    if d["silence_ratio"] > 0.5 and playing is not False:
        warns.append(f"{int(d['silence_ratio'] * 100)} % of the capture is digital silence while the transport "
                     "was supposed to be playing: either the transport stopped or the audio engine dropped out "
                     "(check the Cubase Performance meter / run system_load).")


def _finish_analysis(audio, sr, source: str, analyses: Optional[List[str]], target_lufs: float,
                     bpm: Optional[float] = None, start_bar: Optional[float] = None, save_as: Optional[str] = None,
                     bar_fn: Any = None, playing: Optional[bool] = None) -> Dict[str, Any]:
    from . import audio as A
    if audio.shape[0] < sr * 0.2 or float(abs(audio).max(initial=0)) < 1e-5:
        return {"source": source, "error": "silence captured: check that Cubase plays and that its output is routed "
                                           "to the listening device (see list_audio_inputs / README)."}
    rep = A.analyze(audio, sr, analyses or DEFAULT_ANALYSES, bpm_hint=bpm, target_lufs=target_lufs)
    rep["source"] = source
    if start_bar is not None and (bar_fn or bpm):
        for c in rep.get("chords", []):
            c["bar"] = round(bar_fn(c["start_s"]), 2) if bar_fn else _bars_from_seconds(c["start_s"], bpm, start_bar)
    _audio_health(rep, audio, sr, playing)
    path = _export_dir() / (save_as or f"listen_{time.strftime('%Y%m%d_%H%M%S')}.wav")
    try:
        A.save_wav(str(path), audio, sr)
        rep["saved_wav"] = str(path)
    except Exception as e:  # soundfile missing
        rep["saved_wav"] = f"not saved: {e}"
    _last_listen.clear()
    _last_listen.update({"report": rep, "path": rep.get("saved_wav"), "audio": audio, "sr": sr, "bpm": bpm,
                         "start_bar": start_bar if start_bar is not None else 1.0})
    return rep


@tool
def list_audio_inputs() -> Dict[str, Any]:
    """Audio input devices the server can listen to. Devices flagged looks_like_loopback (BlackHole, VB-Cable,
    Stereo Mix...) can carry Cubase's output; microphones are used for transcribe_audio."""
    from . import capture
    devs = capture.list_input_devices()
    try:
        default = capture.resolve_device()[1]
    except Exception as e:
        default = str(e)
    return {"inputs": devs, "default_listen_device": default,
            "hint": "Route a Cubase output bus to a loopback device (macOS: BlackHole; Windows: VB-Cable) "
                    "and set NEOCP_LISTEN_DEVICE to its name."}


@tool
def listen(seconds: float = 8.0, device: Optional[str] = None, analyses: Optional[List[str]] = None,
           target_lufs: float = -14.0) -> Dict[str, Any]:
    """Listen to whatever is coming in right now (does not touch the transport) and analyse it.
    analyses ⊆ loudness, dynamics, stereo, spectrum, tempo, key, chords, melody."""
    from . import capture
    audio, sr, name = capture.record(min(seconds, 120.0), device)
    bpm, playing = None, None
    if _bridge and _bridge.connected:
        bpm = _bridge.transport.get("tempo")
        try:
            playing = bool(_bridge.is_playing(0.12)["playing"])
        except CubaseError:
            playing = None
    return _finish_analysis(audio, sr, f"input '{name}'", analyses, target_lufs, bpm, playing=playing)


@tool
def listen_to_cubase(start_bar: float = 1.0, bars: float = 8.0, device: Optional[str] = None,
                     analyses: Optional[List[str]] = None, target_lufs: float = -14.0,
                     solo_track: Optional[TrackRef] = None, beats_per_bar: int = 4) -> Dict[str, Any]:
    """Play a section of the project and LISTEN to it: moves the cursor to start_bar, plays `bars` bars while
    recording Cubase's output from the loopback device, stops and returns an objective report: LUFS / true
    peak / LRA, dynamics, stereo image, spectral balance and resonances, tempo, key, chords (with bar numbers)
    and mixing suggestions. solo_track listens to a single track (solo is restored afterwards)."""
    from . import capture
    b = bridge()
    timing = _Timing(b, start_bar, start_bar + bars, beats_per_bar)
    bpm = timing.bpm
    seconds = timing.seconds
    if seconds > 300:
        raise ValueError("section too long (max 300 s)")
    solo_pre = None
    if solo_track is not None:
        solo_pre = b.track_prefix(_resolve_track(b, solo_track))
        was_solo = _flag(b, f"{solo_pre}.solo")
        b.set_and_wait(f"{solo_pre}.solo", 1.0)
    if _flag(b, "transport.play"):
        transport.__wrapped__("stop")
    _locate(b, "cursor", start_bar, beats_per_bar=beats_per_bar)
    time.sleep(0.15)
    rec = capture.Recorder(device).start()
    t_rec = time.time()
    t_play = t_rec
    try:
        b.set("transport.play", 1.0)
        b.wait_for(lambda: bool(_flag(b, "transport.play")), 1.5)
        t_play = time.time()
        time.sleep(seconds + 0.25)
    finally:
        b.set("transport.stop", 1.0)
        time.sleep(0.05)
        b.set("transport.stop", 0.0)
        audio, sr = rec.stop()
        if solo_pre is not None and not was_solo:
            b.set(f"{solo_pre}.solo", 0.0)
    # trim the part captured before playback started (keep 50 ms of margin)
    lead = max(0.0, t_play - t_rec - 0.05)
    audio = audio[int(lead * sr):]
    rep = _finish_analysis(audio, sr, f"Cubase bars {start_bar}-{start_bar + bars} via '{rec.device_name}'",
                           analyses, target_lufs, bpm, start_bar, bar_fn=timing.bar_at, playing=True)
    rep.update(timing.info())
    if solo_track is None:
        sw = _solo_warning(b)
        if sw:
            rep.setdefault("warnings", []).insert(0, sw)
    if solo_track is not None:
        rep["soloed_track"] = (b.objects.get(solo_pre) or {}).get("title")
    return rep


def _flag_of(c: Dict[str, Any], tag: int) -> Optional[bool]:
    for prm in c.get("params", []):
        if prm.get("tag") == tag and prm.get("value") is not None:
            return float(prm["value"]) > 0.5
    return None


def _display_of(c: Dict[str, Any], tag: int) -> Optional[str]:
    for prm in c.get("params", []):
        if prm.get("tag") == tag and prm.get("display") is not None:
            return f"{prm['display']} {prm.get('units') or ''}".strip()
    return None


_BUS_TYPES = ("group", "fx", "output", "vca", "input")


def _is_bus(t: Any) -> bool:
    t = str(t or "").lower()
    return any(k in t for k in _BUS_TYPES)


def _mixer_state(b: CubaseBridge, types: Optional[List[str]] = None) -> Dict[str, Any]:
    """Mute / solo / read / output of every channel, and what can actually be HEARD.

    Cubase facts this relies on (checked on Cubase 16): while any solo is active, every channel outside the solo
    reports its mute parameter ON, exactly like a real mute, so the two cannot be told apart through the API;
    and soloing a track also lights the solo of every bus above it (up to Master). So:
    * no solo active: a channel is heard when neither it nor any bus above it is muted;
    * solo active: only the channels on the solo path are heard; mute flags mean nothing until the solo is off."""
    rows: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    off, requests = 0, 0
    while True:
        r = b.request("da_channels", root="mixconsole", offset=off, limit=60, tags=[1027, 1028, 4014, 4102],
                      types=types, timeout=25)
        requests += 1
        for c in r.get("channels", []):
            key = c.get("uid") or str(c.get("id"))
            rows[key] = {"id": c.get("id"), "name": c.get("title"), "type": c.get("type"),
                         "mute_flag": _flag_of(c, 1027), "solo": _flag_of(c, 1028), "read": _flag_of(c, 4014),
                         "output": _display_of(c, 4102), "bus": _is_bus(c.get("type"))}
            order.append(key)
        if not r.get("more") or not r.get("channels"):
            break
        off = r["next_offset"]
    by_name: Dict[str, str] = {}
    for k in order:
        by_name.setdefault(str(rows[k]["name"]).lower(), k)

    def parent(v: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        hit = by_name.get(str(v.get("output") or "").lower())
        return rows.get(hit) if hit else None

    for k in order:
        v = rows[k]
        chain, seen, cur = [], set(), v
        while len(chain) < 16:
            par = parent(cur)
            if not par or id(par) in seen:
                break
            seen.add(id(par))
            chain.append(par)
            cur = par
        v["parents"] = [p_["name"] for p_ in chain]
        v["_chain"] = chain
    solo_active = any(rows[k]["solo"] for k in order)
    for k in order:
        v = rows[k]
        if solo_active:
            v["audible"] = bool(v["solo"])
            v["why_silent"] = None if v["audible"] else "silenced by the active solo"
            v["mute"] = None  # unknown: Cubase reports the solo's silence as mute
        else:
            v["mute"] = bool(v["mute_flag"])
            muted_parent = next((p_["name"] for p_ in v["_chain"] if p_["mute_flag"]), None)
            v["audible"] = not v["mute"] and muted_parent is None
            v["why_silent"] = ("muted" if v["mute"] else f"bus '{muted_parent}' is muted" if muted_parent else None)
    for k in order:
        rows[k].pop("_chain", None)
    return {"rows": rows, "order": order, "solo_active": solo_active, "requests": requests}


def _solo_warning(b: CubaseBridge) -> Optional[str]:
    """A warning when a solo is active (a measurement of 'the song' would only contain the soloed tracks)."""
    try:
        st = _mixer_state(b)
    except CubaseError:
        return None
    if not st["solo_active"]:
        return None
    heard = [r["name"] for r in st["rows"].values() if r["solo"] and not r["bus"]]
    return (f"A SOLO is active in Cubase: this capture only contains {heard[:10]}{' ...' if len(heard) > 10 else ''}, "
            "not the whole mix.")


def _channel_audible(b: CubaseBridge, channel_id: int) -> Tuple[bool, str]:
    """Can this channel be heard right now? (False, reason) when a solo or a mute keeps it silent."""
    st = _mixer_state(b)
    v = next((r for r in st["rows"].values() if r["id"] == channel_id), None)
    if v is None:
        return True, ""
    if v["audible"]:
        return True, ""
    if st["solo_active"]:
        heard = [r["name"] for r in st["rows"].values() if r["solo"] and not r["bus"]]
        return False, (f"'{v['name']}' is not heard: a SOLO is active in Cubase and only these tracks sound: "
                       f"{heard[:12]}{' ...' if len(heard) > 12 else ''}. Turn the solo off (or solo '{v['name']}') first.")
    return False, f"'{v['name']}' is not heard: {v['why_silent']}. Unmute it first."


def _inactive_master_inserts(b: CubaseBridge, rows: List[Dict[str, Any]], limit: int = 6) -> List[Dict[str, Any]]:
    """Plug-ins switched OFF in the inserts of the master buses (output channels and any channel whose name has
    'master'): someone switched them off and nobody notices. Reading only; a chain that cannot be read is skipped."""
    out: List[Dict[str, Any]] = []
    cand = [r for r in rows if "output" in str(r.get("type") or "").lower() or "master" in str(r.get("name") or "").lower()]
    for r in cand[:limit]:
        cid = r.get("id")
        if cid is None:
            continue
        try:
            res = b.request("da_chain", root="mixconsole", object_id=cid, include_params=False, timeout=20)
        except CubaseError:
            continue
        names = [str(sl.get("name")) for sl in res.get("slots", []) if sl.get("name") and _slot_active(sl) is False]
        if names:
            out.append({"channel": r.get("name"), "plugins": names})
    return out


@tool
def project_state_check(names: Optional[List[str]] = None, types: Optional[List[str]] = None,
                        full: bool = False) -> Dict[str, Any]:
    """What can be HEARD in the project right now, for EVERY channel (not only the 32 of the current bank).
    If a solo is active, it says so first and lists the tracks that sound: while a solo is on, Cubase reports
    every other channel as muted, so mutes are NOT reported then (they cannot be told apart from the solo's
    silence). Without a solo: muted channels and channels silenced because a bus above them is muted. Also
    channels routed straight to the main output. Run it before measuring or listening. names / types filter the
    rows (substrings); full=True returns one row per channel (audible, why_silent, parents, output...)."""
    b = bridge()
    st = _mixer_state(b, types)
    rows, order = st["rows"], st["order"]
    want = [n.lower() for n in (names or [])]
    sel = [k for k in order if not want or any(w in str(rows[k]["name"]).lower() for w in want)]
    issues: List[str] = []
    out: Dict[str, Any] = {"channels": len(sel), "requests": st["requests"], "solo_active": st["solo_active"]}
    if st["solo_active"]:
        sources = [rows[k]["name"] for k in order if rows[k]["solo"] and not rows[k]["bus"]]
        buses = [rows[k]["name"] for k in order if rows[k]["solo"] and rows[k]["bus"]]
        out["heard"] = sources
        out["solo_path_buses"] = buses
        out["silenced_by_solo"] = [rows[k]["name"] for k in sel if not rows[k]["audible"]]
        issues.append(f"SOLO active: only {len(sources)} track(s) sound ({', '.join(map(str, sources[:12]))}"
                      f"{' ...' if len(sources) > 12 else ''}); everything else is silent. Mutes cannot be read "
                      "while a solo is on.")
    else:
        muted = [rows[k]["name"] for k in sel if rows[k]["mute"]]
        by_parent = [{"channel": rows[k]["name"], "because": rows[k]["why_silent"]} for k in sel
                     if not rows[k]["mute"] and not rows[k]["audible"]]
        out["muted"] = muted
        out["silenced_by_muted_bus"] = by_parent
        if muted:
            issues.append(f"{len(muted)} muted channel(s): {muted[:40]}")
        if by_parent:
            issues.append(f"{len(by_parent)} channel(s) not muted themselves but silent because a bus above is muted")
    direct = [rows[k]["name"] for k in sel if str(rows[k]["output"] or "").lower().replace(" ", "") in
              ("stereoout", "salidaestéreo", "stereoout1") and "output" not in str(rows[k]["type"]).lower()]
    out["routed_directly_to_main_output"] = direct[:40]
    fz = _frozen_note(b, [rows[k]["name"] for k in sel])
    if fz:
        out["frozen"] = fz["frozen"]
        issues.append(fz["issue"])
    off = _inactive_master_inserts(b, [rows[k] for k in sel])
    if off:
        out["inactive_inserts_on_master_buses"] = off
        issues.append("Switched-OFF plug-ins on the master buses (they do nothing): " + "; ".join(
            f"{o['channel']}: {', '.join(o['plugins'][:8])}{' ...' if len(o['plugins']) > 8 else ''}" for o in off))
    out["issues"] = issues or ["No solo active and nothing muted: everything sounds."]
    if full:
        out["rows"] = [{k2: v2 for k2, v2 in rows[k].items() if k2 != "mute_flag"} for k in sel]
    return out


# ============================================================ MIDI parts: read, analyze, edit, humanize (through .mid files)
# Cubase's scripting API (MIDI Remote + DirectAccess) does not expose the contents of parts. The way that works is a
# file: Cubase exports the project to .mid (File > Export > MIDI File), NeoCP reads / edits / humanizes it and writes a
# NEW .mid that Cubase imports as a new track (File > Import > MIDI File). The original track is never touched.
# Cubase opens a file dialog for the export and the import: those two clicks are the user's.

_MIDI_TAGS = {4006: "channel", 4007: "input", 4008: "output", 4054: "output_group_channel", 4001: "midi_thru",
              4002: "record"}


def _midi_dir() -> Path:
    d = _export_dir() / "midi"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _smf_path(path: Optional[str]) -> Path:
    """The given .mid, or the newest one in the NeoCP midi folder (where Cubase's export should be saved)."""
    if path:
        p = Path(os.path.expanduser(str(path)))
        if not p.is_absolute() and not p.exists():
            p = _midi_dir() / p.name
        if not p.exists():
            raise FileNotFoundError(str(p))
        return p
    files = sorted(_midi_dir().glob("*.mid"), key=lambda f: f.stat().st_mtime, reverse=True)
    files = [f for f in files if not f.stem.endswith(("_humanizado", "_editado", "_nuevo"))] or files
    if not files:
        raise CubaseError(f"no .mid found in {_midi_dir()}. Export the project from Cubase first: call "
                          "request_midi_export, then click Save in the dialog that opens (save it in that folder), "
                          "or pass path= to an existing .mid.")
    return files[0]


def _load_smf(path: Optional[str]) -> Dict[str, Any]:
    p = _smf_path(path)
    smf = ME.read_smf(str(p))
    smf["path"] = str(p)
    return smf


def _kind_of_note(smf: Dict[str, Any]) -> Dict[str, Any]:
    return {"file": smf["path"], "ppq": smf["ppq"],
            "tempo_changes": len(smf["tempos"]), "first_tempo_bpm": smf["tempos"][0][1],
            "time_signature": "%d/%d" % smf["time_signatures"][0][1:]}


@tool
def request_midi_export(filename: str = "proyecto.mid") -> Dict[str, Any]:
    """Ask Cubase to export the MIDI of the project (File > Export > MIDI File) so read_midi_part / analyze_midi_file /
    humanize_midi_track can read the parts. Cubase's API cannot read part contents, so a .mid file is the way in.
    Cubase opens a Save dialog: the person must click Save (save it in the folder returned in `save_in`, and keep
    "Export Locators" / "Export Inspector" settings as they are). Select first the MIDI/instrument tracks you want if
    the dialog offers it. The file name is only a suggestion: any .mid in that folder is found afterwards."""
    b = bridge()
    r = execute_command.__wrapped__("File", "Export MIDI File")
    if "error" in r:
        return r
    return {**r, "save_in": str(_midi_dir()), "suggested_name": Path(filename).name,
            "next": "Click Save in the Cubase dialog, then call read_midi_part(track=...)."}


@tool
def read_midi_part(track: Union[int, str], path: Optional[str] = None, from_bar: Optional[float] = None,
                   to_bar: Optional[float] = None, include_seconds: bool = False,
                   max_notes: int = 1500) -> Dict[str, Any]:
    """READ ONLY. Notes and controllers of a MIDI/instrument track, read from the .mid exported by Cubase (see
    request_midi_export; without `path` the newest .mid of the NeoCP midi folder is used). track: exact name (case and
    spaces ignored) or the track's number inside the .mid. from_bar / to_bar (1-based, to_bar included) limit the range.
    Output: notes {pitch, name, start_tick, bar, beat, duration_ticks, duration_beats, velocity, channel} and
    controllers {cc, value, tick, bar, beat, channel} (CC1 modulation, CC11 expression, CC64 sustain, others), plus
    pitchbend and aftertouch, tempo/ppq of the file and a statistical summary. Ticks are absolute from the start of
    the project (ppq per beat in `ppq`)."""
    smf = _load_smf(path)
    tm = smf["_timemap"]
    tr = ME.filter_bars(ME.pick_track(smf, track), tm, from_bar, to_bar)
    view = ME.describe_event_times(tr, tm, include_seconds)
    out = {**_kind_of_note(smf), "track": view["name"], "track_number_in_file": view["index"], "channels": view["channels"],
           "program": view["program"], "range_bars": [from_bar, to_bar], "summary": ME.analyze_track(tr, tm)}
    n = len(view["notes"])
    out["notes"] = view["notes"][:max(1, int(max_notes))]
    if n > len(out["notes"]):
        out["notes_truncated"] = f"{len(out['notes'])} of {n} notes: narrow from_bar/to_bar to see the rest"
    out["controllers"] = view["controllers"][:4000]
    out["pitchbend"] = view["pitchbend"][:1000]
    out["aftertouch"] = view["aftertouch"][:1000]
    return out


@tool
def analyze_midi_file(path: Optional[str] = None, track: Optional[Union[int, str]] = None, grid: int = 16,
                      from_bar: Optional[float] = None, to_bar: Optional[float] = None) -> Dict[str, Any]:
    """READ ONLY. Statistics of a .mid (default: newest in the NeoCP midi folder), per track or for one `track`: note
    count, pitch range, velocity min/max/mean/stdev and an 8-bucket histogram, timing deviation against the grid
    (grid = divisions per whole note, 16 = sixteenth notes) in ticks, durations, same-pitch overlaps, polyphony and
    which CCs are used. Use it to see how mechanical a part is before humanizing it."""
    smf = _load_smf(path)
    tm = smf["_timemap"]
    tracks = [ME.pick_track(smf, track)] if track is not None else smf["tracks"]
    return {**_kind_of_note(smf),
            "tracks": [ME.analyze_track(ME.filter_bars(t, tm, from_bar, to_bar), tm, grid) | {"track_number_in_file": t["index"]}
                       for t in tracks]}


def _routing_of(b: CubaseBridge, track: Any) -> Tuple[Dict[str, Any], int]:
    ch = R.resolve_channel(b, track)
    oid, typ = ch["id"], str(ch.get("type") or "")
    midi_id = oid if "midichannel" in typ.lower() else None
    if midi_id is None:
        try:
            tree = b.request("da_tree", root="mixconsole", object_id=oid, depth=1, max_nodes=40, timeout=10)
        except CubaseError:
            tree = {}
        for kid in tree.get("kids") or []:
            if "midi" in str(kid.get("type") or "").lower():
                midi_id = kid.get("id")
                break
    if midi_id is None:
        raise CubaseError(f"'{ch.get('title') or track}' has no MIDI channel ({typ or 'unknown type'}): "
                          "only MIDI and instrument tracks have MIDI routing")
    res = b.request("da_params", root="mixconsole", object_id=midi_id, limit=200, timeout=15)
    found: Dict[str, Any] = {}
    for p in res.get("params") or []:
        name = _MIDI_TAGS.get(p.get("tag"))
        if name:
            found[name] = {"tag": p.get("tag"), "title": p.get("title"), "display": p.get("display"),
                           "value": p.get("value")}
    out = {"track": ch.get("title"), "type": typ or None, "kind": _track_kind(typ), "channel_object_id": oid,
           "midi_channel_object_id": midi_id,
           "midi_channel": (found.get("channel") or {}).get("display"),
           "input": (found.get("input") or {}).get("display"),
           "output": (found.get("output") or {}).get("display"),
           "output_group_channel": (found.get("output_group_channel") or {}).get("display"),
           "parameters": found,
           "not_available": ("Articulations / keyswitches and the instrument's own settings are not exposed by "
                             "Cubase's API: set them on the new track by hand (or use the Expression Map).")}
    return out, midi_id


@tool
def audit_midi_file(path: Optional[str] = None, min_notes: int = 8) -> Dict[str, Any]:
    """READ ONLY. Is it worth humanizing each MIDI track? Reads the whole exported .mid (default: newest in the NeoCP
    midi folder), guesses the instrument family from each TRACK NAME (keys / brass / sax / woodwind / strings / bass /
    guitar / drums / percussion / voice / synth), measures how mechanical the part is (velocity spread, share of notes
    exactly on the grid, note-length variation, missing CC11/CC1/CC64) and returns per track a mechanical_score
    0-100 and a recommendation: humanize (do it), partial (only some aspects), leave (already sounds played) or skip
    (too few notes; drums/percussion are never humanized), with the reasons and a ready-to-run humanize_midi_track
    call. Parts that are already human are left alone on purpose."""
    smf = _load_smf(path)
    return {**_kind_of_note(smf), **ME.audit_smf(smf, min_notes)}


@tool
def midi_routing(track: Union[int, str]) -> Dict[str, Any]:
    """READ ONLY. MIDI routing of a MIDI or instrument track: MIDI channel, MIDI input, MIDI output (instrument or
    external device) and output channel, as Cubase displays them, plus the object ids. Use copy_midi_routing to put
    the same routing on another track."""
    out, _ = _routing_of(bridge(), track)
    return out


@tool
def copy_midi_routing(source: Union[int, str], target: Union[int, str], dry_run: bool = False) -> Dict[str, Any]:
    """Give `target` the same MIDI channel, input and output as `source` (e.g. the new humanized track gets the
    routing of the original). Each value is re-read to check it. Undoable (undo / journal_history). The source is only
    read. dry_run=True shows what would change."""
    b = bridge()
    src, _ = _routing_of(b, source)
    dst, dst_id = _routing_of(b, target)
    if src["midi_channel_object_id"] == dst["midi_channel_object_id"]:
        raise ValueError("source and target are the same track")
    plan, done, warnings = [], [], []
    for key in ("channel", "input", "output"):
        want = (src["parameters"].get(key) or {}).get("display")
        tag = (dst["parameters"].get(key) or {}).get("tag")
        have = (dst["parameters"].get(key) or {}).get("display")
        if want is None or tag is None:
            warnings.append(f"{key}: not available on one of the tracks")
            continue
        plan.append({"parameter": key, "from": have, "to": want})
        if dry_run or want == have:
            continue
        b.request("da_set", root="mixconsole", object_id=dst_id, tag=tag, display=str(want), timeout=10)
        now = b.request("da_get", root="mixconsole", object_id=dst_id, tag=tag, timeout=5).get("display")
        done.append({"parameter": key, "now": now})
        if str(now) != str(want):
            warnings.append(f"{key}: asked for '{want}' but Cubase shows '{now}'")
    return {"source": src["track"], "target": dst["track"], "dry_run": dry_run, "plan": plan, "applied": done,
            "warnings": warnings}


def _midi_deliver(tool_name: str, smf: Dict[str, Any], track: Dict[str, Any], name: str, dry_run: bool,
                  suffix: str, report: Dict[str, Any], routing_source: Optional[Any] = None,
                  routing_target: Optional[Any] = None) -> Dict[str, Any]:
    """Write the new .mid. With dry_run=False also asks Cubase to import it and records the step in the journal."""
    safe = re.sub(r"[^\w .-]", "", name).strip().replace(" ", "_") or "pista"
    path = _midi_dir() / (f"{safe}.mid" if safe.lower().endswith(suffix) else f"{safe}_{suffix}.mid")
    new = {**track, "name": name}
    ME.write_smf(str(path), [new], smf["ppq"], smf["tempos"], smf["time_signatures"])
    out: Dict[str, Any] = {"dry_run": dry_run, "file": str(path), "new_track_name": name, "report": report,
                           "original_untouched": True}
    if dry_run:
        out["note"] = ("dry_run: only the .mid and the report were written. Run again with dry_run=False to import it "
                       "as a new track.")
        return out
    b = bridge()
    r = execute_command.__wrapped__("File", "Import MIDI File")
    if "error" in r:
        out["import_error"] = r["error"]
        return out
    j = b.journal
    if j is not None and j.active():
        j.record("midi_import", {"key": f"midi_import:{path.name}"}, {"value": 0}, {"value": 1, "display": path.name},
                 {"tool": tool_name, "parameter": "imported MIDI track", "object_title": name, "file": str(path)})
    out["next_steps"] = [f"In the Cubase dialog choose {path}, make sure 'Import Tempo' / tempo track options are OFF, "
                         "and import it to a new track.",
                         "The original track was not touched. To remove the result use Cubase's Edit > Undo "
                         "(NeoCP's undo cannot delete imported tracks)."]
    if routing_source is not None:
        out["routing"] = (f"When the new track '{name}' exists, call copy_midi_routing(source="
                          f"{json.dumps(routing_source)}, target={json.dumps(routing_target or name)}).")
    return out


def _source_track(track: Any, path: Optional[str], from_bar: Optional[float], to_bar: Optional[float]):
    smf = _load_smf(path)
    tm = smf["_timemap"]
    full = ME.pick_track(smf, track)
    return smf, tm, full, ME.filter_bars(full, tm, from_bar, to_bar)


@tool
def humanize_midi_track(source: Union[int, str], style: str = "rhodes", intensity: float = 0.5, seed: int = 1,
                        dry_run: bool = True, from_bar: Optional[float] = None, to_bar: Optional[float] = None,
                        path: Optional[str] = None, new_name: Optional[str] = None,
                        keep_existing_cc: bool = True) -> Dict[str, Any]:
    """Make a more natural version of a MIDI track as a NEW track; the original is never modified. Works on the .mid
    exported from Cubase (request_midi_export). style: 'rhodes' (keys: velocity by phrase and accent, chord micro-offsets /
    rolls, natural durations, sustain CC64 lifted at chord changes), 'brass' / 'viento metal', 'sax' / 'saxo' (CC11
    expression and CC1 vibrato shaped per phrase, attack velocity variation, legato between tied notes, micro-timing,
    breaths between phrases). intensity 0-1, seed makes it reproducible (same seed = same result). keep_existing_cc
    leaves controllers the part already has. dry_run=True (default) writes only the .mid and a report (counts, mean timing
    shift in ticks, velocity changes, CC events added). dry_run=False also asks Cubase to import it (File > Import MIDI
    File: the person clicks Open) and records it in the journal; then call copy_midi_routing to give the new track
    the original's MIDI output/channel. from_bar/to_bar humanize only a range."""
    smf, tm, full, part = _source_track(source, path, from_bar, to_bar)
    res = ME.humanize_track(part, tm, style, intensity, seed, keep_existing_cc)
    name = new_name or f"{full['name'] or 'MIDI'} humanizado"
    rep = {**res["report"], "source_track": full["name"], "range_bars": [from_bar, to_bar]}
    return _midi_deliver("humanize_midi_track", smf, res["track"], name, dry_run, "humanizado", rep, source, name)


@tool
def edit_midi_notes(source: Union[int, str], edits: List[Dict[str, Any]], dry_run: bool = True,
                    from_bar: Optional[float] = None, to_bar: Optional[float] = None, path: Optional[str] = None,
                    new_name: Optional[str] = None, seed: int = 1) -> Dict[str, Any]:
    """Edit the notes / controllers of a MIDI track into a NEW track (the original is never modified). edits is a list
    applied in order, each with `op`: velocity {mode: scale|add|set|curve, amount | points:[[bar,vel],...], from_bar,
    to_bar}; timing {ticks: fixed shift (+ later, - earlier), random_ticks: gaussian sigma}; length {mode:
    scale|set|legato|gap, value}; cc_curve {cc, shape: ramp|lfo|points, start, end | center, depth, period_beats |
    points:[[bar,value],...], from_bar, to_bar, step_ticks, replace}. Same delivery as humanize_midi_track
    (dry_run writes the .mid + report; dry_run=False asks Cubase to import it)."""
    smf, tm, full, part = _source_track(source, path, from_bar, to_bar)
    res = ME.apply_edits(part, tm, edits, seed)
    name = new_name or f"{full['name'] or 'MIDI'} editado"
    rep = {"source_track": full["name"], "edits": res["log"], "output_notes": len(res["track"]["notes"]),
           "range_bars": [from_bar, to_bar]}
    return _midi_deliver("edit_midi_notes", smf, res["track"], name, dry_run, "editado", rep, source, name)


@tool
def create_midi_track_from_notes(notes: List[Dict[str, Any]], name: str = "NeoCP MIDI", channel: int = 1,
                                 controllers: Optional[List[Dict[str, Any]]] = None, tempo: Optional[float] = None,
                                 time_signature: str = "4/4", dry_run: bool = True,
                                 copy_routing_from: Optional[Union[int, str]] = None) -> Dict[str, Any]:
    """Write a MIDI track from a note list into a new .mid and (dry_run=False) ask Cubase to import it as a new track.
    notes: [{pitch, start_beat (0 = bar 1), duration_beats, velocity}] (or music-library style start/duration);
    controllers: [{cc, value, beat}]. Nothing existing is touched. copy_routing_from: name of a track whose MIDI
    routing the new track should get (call copy_midi_routing once it exists)."""
    ppq = 480
    if tempo is None:
        try:
            tempo = float(bridge().transport.get("tempo") or 120)
        except CubaseError:
            tempo = 120.0
    num, den = (int(x) for x in time_signature.split("/"))
    tn = []
    for n in notes:
        st = n.get("start_beat", n.get("start", 0.0))
        du = n.get("duration_beats", n.get("duration", 1.0))
        tn.append({"pitch": int(n["pitch"]), "start_tick": int(round(float(st) * ppq)),
                   "duration_ticks": max(1, int(round(float(du) * ppq))), "velocity": int(n.get("velocity", 90)),
                   "channel": int(channel)})
    ccs = [{"tick": int(round(float(c.get("beat", 0.0)) * ppq)), "cc": int(c["cc"]), "value": int(c["value"]),
            "channel": int(channel)} for c in (controllers or [])]
    tm = ME.TimeMap(ppq, [(0, tempo)], [(0, num, den)])
    track = ME.sanitize({"name": name, "channels": [int(channel)], "notes": tn, "controllers": ccs, "pitchbend": [],
                         "aftertouch": []}, tm)
    smf = {"ppq": ppq, "tempos": [(0, tempo)], "time_signatures": [(0, num, den)]}
    rep = {"notes": len(track["notes"]), "controller_events": len(track["controllers"]), "tempo": tempo}
    return _midi_deliver("create_midi_track_from_notes", smf, track, name, dry_run, "nuevo", rep, copy_routing_from, name)


# ============================================================ change journal, undo, mix snapshots

def _step_view(st: Dict[str, Any], detail: int = 6) -> Dict[str, Any]:
    ws = st["writes"]
    return {"step": st["step"], "tool": st["label"], "when": time.strftime("%H:%M:%S", time.localtime(st["t"])),
            "writes": len(ws), "undone": st.get("undone", False),
            "changes": [JR.describe(w) for w in ws[:detail]] + ([f"... and {len(ws) - detail} more"] if len(ws) > detail else [])}


@tool
def journal_history(limit: int = 10, include_undone: bool = False) -> Dict[str, Any]:
    """What NeoCP has changed in Cubase, newest first: one step per tool call, each with its writes as
    'channel / plug-in / parameter: before -> after'. Every value write is recorded (plug-in and channel
    parameters, faders, pans, mutes, solos, sends) with the value it replaced, so any step can be undone with
    undo. Not recorded: automation curves, plug-ins loaded/removed, tracks created, transport."""
    b = bridge(connect=False)
    j = b.journal
    if j is None:
        return {"steps": [], "note": "journal not active"}
    steps = j.steps(include_undone=include_undone)
    return {"steps": [_step_view(st) for st in steps[:max(1, limit)]], "total_steps": len(steps),
            "file": str(j._file()) if j._file() else None}


def _restore_write(b: CubaseBridge, e: Dict[str, Any]) -> Dict[str, Any]:
    """Put back the 'before' value of one journal entry; finds the object again if Cubase renumbered it."""
    if e.get("kind") == "midi_import":
        raise CubaseError("an imported MIDI track cannot be removed by NeoCP: use Cubase's Edit > Undo or delete the new "
                          "track. The original track was never changed.")
    before = e.get("before") or {}
    if before.get("value") is None:
        raise CubaseError("the value before the change is unknown")
    ctx, k = e.get("context") or {}, e.get("key") or {}
    if e["kind"] == "da":
        root, oid, tag = k.get("root") or "mixconsole", k.get("object_id"), k.get("tag")
        want = ctx.get("plugin") or ctx.get("object_title")
        try:
            node = (b.request("da_nodes", root=root, ids=[oid], timeout=5).get("nodes") or [{}])[0] or {}
        except CubaseError:
            node = {}
        title = node.get("title")
        if want and title and str(want).lower() not in str(title).lower() and str(title).lower() not in str(want).lower():
            if not ctx.get("channel"):
                raise CubaseError(f"object {oid} is now '{title}', not '{want}' (ids changed) and the channel is unknown")
            ref = f"{ctx['channel']}/{ctx['plugin']}" if ctx.get("plugin") else ctx["channel"]
            root, oid, _ = R.resolve_object(b, ref, "mixconsole")
        r = b.request("da_set", root=root, object_id=oid, tag=tag, value=float(before["value"]))
        _reread(b, root, oid, tag, r)
        return {"change": JR.describe(e), "now": f"{r.get('display')} {r.get('units') or ''}".strip()}
    track = k.get("track")
    if not track:
        raise CubaseError("track name unknown")
    if k.get("selected"):
        _select(b, track)
        pre = "sel"
    else:
        pre = b.track_prefix(_resolve_track(b, track))
    st = b.set_and_wait(f"{pre}.{k['key']}", float(before["value"]))
    return {"change": JR.describe(e), "now": st.get("display") or st.get("value")}


@tool
def undo(steps: int = 1, step: Optional[int] = None) -> Dict[str, Any]:
    """Undo NeoCP's last change(s): puts back the values that were there before the last `steps` tool calls
    that wrote something (or before one specific `step` from journal_history). Every value is re-read after
    restoring. The undo is itself a step, so undo() again redoes it. Works across renumbered ids (finds the
    channel / plug-in by name). Does not undo automation, loaded plug-ins or created tracks (use Ctrl+Z)."""
    b = bridge()
    j = b.journal
    if j is None:
        raise CubaseError("the change journal is not active")
    pending = j.steps()
    if step is not None:
        targets = [s_ for s_ in pending if s_["step"] == step]
        if not targets:
            raise ValueError(f"step {step} not found or already undone (see journal_history)")
    else:
        targets = pending[:max(1, int(steps))]
    if not targets:
        return {"undone": [], "note": "nothing to undo"}
    me = (j._group or {}).get("step")
    out, failed = [], []
    for st in targets:
        done_ids = []
        for e in reversed(st["writes"]):
            if e.get("undone"):
                continue
            try:
                r = _restore_write(b, e)
                done_ids.append(e["id"])
                out.append({"step": st["step"], "tool": st["label"], **r})
            except (CubaseError, ValueError) as ex:
                failed.append({"step": st["step"], "change": JR.describe(e), "error": str(ex)})
        if done_ids:
            j.mark_undone(done_ids, by_step=me)
    res: Dict[str, Any] = {"undone": out, "steps": [s_["step"] for s_ in targets]}
    if failed:
        res["failed"] = failed
    return res


def _snapshot_dir() -> Path:
    d = _export_dir() / "snapshots"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _take_snapshot(b: CubaseBridge, chains_for: Optional[List[Union[int, str]]], max_params: int) -> Dict[str, Any]:
    chans: Dict[str, Dict[str, Any]] = {}
    off = 0
    while True:
        r = b.request("da_channels", root="mixconsole", offset=off, limit=60, tags=[1025, 1027, 1028, 4014, 4102],
                      timeout=25)
        for c in r.get("channels", []):
            key = c.get("uid") or str(c.get("id"))
            chans[key] = {"name": c.get("title"), "type": c.get("type"), "id": c.get("id"),
                          "params": {str(p_.get("tag")): {"title": p_.get("title"), "value": p_.get("value"),
                                                          "display": p_.get("display")} for p_ in c.get("params", [])}}
        if not r.get("more") or not r.get("channels"):
            break
        off = r["next_offset"]
    plugins: Dict[str, Dict[str, Any]] = {}
    for ref in chains_for or []:
        ch = dict(R.resolve_channel(b, ref))
        if not ch.get("title"):  # referenced by id: look its name up, so the snapshot says which channel it is
            try:
                n = (b.request("da_nodes", root="mixconsole", ids=[ch["id"]], timeout=5).get("nodes") or [{}])[0] or {}
                ch["title"], ch["uid"] = n.get("title"), ch.get("uid") or n.get("uid")
            except CubaseError:
                pass
        chain = b.request("da_chain", root="mixconsole", object_id=ch["id"], include_params=False, timeout=30)
        for sl in chain.get("slots", []):
            if sl.get("empty") or not sl.get("name"):
                continue
            oid = sl.get("plugin_id") or sl.get("id")
            prm = b.request("da_params", root="mixconsole", object_id=oid, limit=max_params, timeout=30).get("params", [])
            pkey = f"{ch.get('uid') or ch['id']}|{sl.get('slot')}|{sl.get('name')}"
            plugins[pkey] = {"channel": ch.get("title"), "slot": sl.get("slot"), "plugin": sl.get("name"),
                             "object_id": oid,
                             "params": {str(p_.get("tag")): {"title": p_.get("title"), "value": p_.get("value"),
                                                             "display": f"{p_.get('display')} {p_.get('units') or ''}".strip()}
                                        for p_ in prm}}
    return {"t": time.time(), "when": time.strftime("%Y-%m-%d %H:%M:%S"), "chains_for": list(chains_for or []),
            "channels": chans, "plugins": plugins}


@tool
def mix_snapshot(name: Optional[str] = None, chains_for: Optional[List[Union[int, str]]] = None,
                 max_params: int = 600) -> Dict[str, Any]:
    """Save a SNAPSHOT of the mix to a file: volume, mute, solo, read-automation and output of every channel,
    plus every parameter of every plug-in of the channels in chains_for (names or ids; e.g. ['veu 2',
    'G- VEU PRINCIPAL']). Compare it later with compare_mix_snapshots to see exactly what changed (by NeoCP or by
    hand). Reading only."""
    b = bridge()
    snap = _take_snapshot(b, chains_for, max_params)
    nm = re.sub(r"[^\w\-]+", "_", name or time.strftime("mix_%Y%m%d_%H%M%S")).strip("_")
    path = _snapshot_dir() / f"{nm}.json"
    path.write_text(json.dumps(snap, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return {"snapshot": nm, "file": str(path), "channels": len(snap["channels"]), "plugins": len(snap["plugins"]),
            "plugin_parameters": sum(len(p_["params"]) for p_ in snap["plugins"].values())}


@tool
def list_mix_snapshots() -> Dict[str, Any]:
    """Saved mix snapshots (newest first)."""
    files = sorted(_snapshot_dir().glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)
    return {"snapshots": [{"name": f.stem, "saved": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(f.stat().st_mtime))}
                          for f in files[:50]]}


def _diff_params(a: Dict[str, Any], b_: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for tag in sorted(set(a) | set(b_), key=lambda x: (len(x), x)):
        pa, pb = a.get(tag), b_.get(tag)
        if pa is None or pb is None:
            continue
        va, vb = pa.get("value"), pb.get("value")
        if pa.get("display") != pb.get("display") or (va is not None and vb is not None and abs(float(va) - float(vb)) > 1e-4):
            out.append({"parameter": pa.get("title") or pb.get("title"), "tag": int(tag) if str(tag).isdigit() else tag,
                        "before": pa.get("display"), "after": pb.get("display")})
    return out


@tool
def compare_mix_snapshots(a: str, b: Optional[str] = None, limit: int = 200) -> Dict[str, Any]:
    """What changed between two mix snapshots (b omitted = the mix as it is NOW, reading the same plug-in chains
    that snapshot a covered): per channel volume / mute / solo / read / output, and per plug-in every parameter
    'before -> after'. Also channels that appeared or disappeared."""
    def load(n: str) -> Dict[str, Any]:
        f = _snapshot_dir() / f"{n}.json"
        if not f.exists():
            raise ValueError(f"snapshot '{n}' not found (list_mix_snapshots)")
        return json.loads(f.read_text(encoding="utf-8"))
    sa = load(a)
    if b is None:
        sb = _take_snapshot(bridge(), sa.get("chains_for"), 600)
        b_name = "now"
    else:
        sb, b_name = load(b), b
    changes: List[Dict[str, Any]] = []
    for key in sa["channels"]:
        if key in sb["channels"]:
            for d in _diff_params(sa["channels"][key]["params"], sb["channels"][key]["params"]):
                changes.append({"channel": sb["channels"][key]["name"], **d})
    added = [v["name"] for k, v in sb["channels"].items() if k not in sa["channels"]]
    removed = [v["name"] for k, v in sa["channels"].items() if k not in sb["channels"]]
    plug_changes: List[Dict[str, Any]] = []
    for key, pa in sa.get("plugins", {}).items():
        pb = sb.get("plugins", {}).get(key)
        if pb is None:
            plug_changes.append({"channel": pa["channel"], "plugin": pa["plugin"], "change": "no longer in that slot"})
            continue
        for d in _diff_params(pa["params"], pb["params"]):
            plug_changes.append({"channel": pa["channel"], "plugin": pa["plugin"], **d})
    for key, pb in sb.get("plugins", {}).items():
        if key not in sa.get("plugins", {}):
            plug_changes.append({"channel": pb["channel"], "plugin": pb["plugin"], "change": "new in that slot"})
    total = len(changes) + len(plug_changes)
    return {"a": a, "b": b_name, "a_when": sa.get("when"), "b_when": sb.get("when"), "differences": total,
            "channels": changes[:limit], "plugins": plug_changes[:limit], "channels_added": added,
            "channels_removed": removed, "truncated": total > 2 * limit}


# ---------------------------------------------------------------- restore a mix snapshot
_RESTORE_CHANNEL_TAGS = (1025, 1027, 1028, 4014)  # volume, mute, solo, read automation (not routing, not meters)
_RESTORE_SKIP_PLUGIN_TAGS = (4011, 4012, TAG_FREEZE)  # clip, peak, freeze: not settings


def _restore_plan(sa: Dict[str, Any], sb: Dict[str, Any], only: Optional[List[str]]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """What must be written to bring the mix `sb` (now) back to the snapshot `sa`."""
    want = [o.lower() for o in (only or [])]
    plan: List[Dict[str, Any]] = []
    notes: List[str] = []

    def add(entry: Dict[str, Any], pa: Dict[str, Any], pb: Dict[str, Any]) -> None:
        va, vb = pa.get("value"), pb.get("value")
        if va is None or vb is None or abs(float(va) - float(vb)) <= 1e-4:
            return
        plan.append({**entry, "parameter": pa.get("title") or pb.get("title"), "now": pb.get("display"),
                     "restore_to": pa.get("display"), "value": float(va)})

    for key, ca in sa.get("channels", {}).items():
        cb = sb.get("channels", {}).get(key)
        if cb is None:
            notes.append(f"channel '{ca.get('name')}' no longer exists: skipped")
            continue
        if want and not any(w in str(ca.get("name")).lower() for w in want):
            continue
        for tag, pa in ca.get("params", {}).items():
            if str(tag).isdigit() and int(tag) in _RESTORE_CHANNEL_TAGS and tag in cb.get("params", {}):
                add({"root": "mixconsole", "object_id": cb["id"], "tag": int(tag), "channel": cb.get("name"),
                     "plugin": None}, pa, cb["params"][tag])
    for key, pa in sa.get("plugins", {}).items():
        pb = sb.get("plugins", {}).get(key)
        if pb is None:
            notes.append(f"'{pa.get('plugin')}' on '{pa.get('channel')}' is no longer in slot {pa.get('slot')}: skipped")
            continue
        if want and not any(w in str(pa.get("channel")).lower() for w in want):
            continue
        for tag, qa in pa.get("params", {}).items():
            if str(tag).isdigit() and int(tag) not in _RESTORE_SKIP_PLUGIN_TAGS and tag in pb.get("params", {}):
                add({"root": "mixconsole", "object_id": pb["object_id"], "tag": int(tag), "channel": pa.get("channel"),
                     "plugin": pa.get("plugin")}, qa, pb["params"][tag])
    return plan, notes


@tool
def restore_snapshot(name: str, apply: bool = False, only: Optional[List[str]] = None, limit: int = 100) -> Dict[str, Any]:
    """Put the mix back as it was in a snapshot saved with mix_snapshot. By default (apply=False) it only SHOWS
    what would change ('now -> restore_to'); apply=True writes it. Restores channel volume, mute, solo and read
    automation, and every parameter of the plug-ins that snapshot covered (chains_for). It does not touch routing,
    freeze state or tracks that no longer exist, and says which it skipped. only = channel-name substrings to
    limit it. Each write goes to the change journal, so undo() reverts the whole restore."""
    f = _snapshot_dir() / f"{re.sub(r'[^\w\-]+', '_', name).strip('_')}.json"
    if not f.exists():
        raise ValueError(f"snapshot '{name}' not found (list_mix_snapshots)")
    sa = json.loads(f.read_text(encoding="utf-8"))
    b = bridge()
    sb = _take_snapshot(b, sa.get("chains_for"), 600)
    plan, notes = _restore_plan(sa, sb, only)
    view = [{k: v for k, v in p_.items() if k not in ("root", "object_id", "value")} for p_ in plan]
    if not apply:
        return {"snapshot": name, "applied": False, "to_change": len(plan), "changes": view[:limit],
                "skipped": notes, "note": "nothing written; call again with apply=True to restore"}
    failed: List[str] = []
    done = 0
    j = b.journal
    for p_ in plan:
        if j is not None:
            j.set_context(channel=p_.get("channel"), plugin=p_.get("plugin"))
        try:
            b.request("da_set", root=p_["root"], object_id=p_["object_id"], tag=p_["tag"], value=p_["value"])
            done += 1
        except CubaseError as e:
            failed.append(f"{p_.get('channel')} / {p_.get('plugin') or 'channel'} / {p_.get('parameter')}: {e}")
    return {"snapshot": name, "applied": True, "restored": done, "failed": failed, "skipped": notes,
            "changes": view[:limit], "note": "undo() reverts this restore"}


# ---------------------------------------------------------------- session summary
@tool
def session_summary() -> Dict[str, Any]:
    """One look at where the session stands: link and versions, tempo and cursor, how many tracks are frozen,
    the last things NeoCP changed (journal), the saved snapshots and the A/B comparison in progress. Reading only;
    run it at the start of a conversation to pick up where the last one left off."""
    b = bridge()
    tr = b.transport
    out: Dict[str, Any] = {"server_version": __version__, "script_version": (b.info or {}).get("script_version"),
                           "tempo_bpm": tr.get("tempo"), "cursor": tr.get("cursor"),
                           "left_locator": tr.get("left"), "right_locator": tr.get("right"),
                           "selected_track": b.channel_title("sel")}
    try:
        frozen, checked = _frozen_channels(b)
        out["frozen"] = {"count": len(frozen), "of": checked, "names": [f["name"] for f in frozen][:15]}
    except CubaseError as e:
        out["frozen"] = {"error": str(e)}
    j = b.journal
    steps = j.steps(include_undone=False) if j is not None else []
    out["journal"] = {"steps": len(steps), "latest": [_step_view(st, detail=2) for st in steps[:3]]}
    snaps = sorted(_snapshot_dir().glob("*.json"), key=lambda p_: p_.stat().st_mtime, reverse=True)
    out["snapshots"] = [p_.stem for p_ in snaps[:5]]
    out["ab_in_progress"] = _ab["session"] is not None
    return out


# ---------------------------------------------------------------- learn the real units of a parameter
def _first_number(text: Any) -> Optional[float]:
    """First number of a display string; 'k' (2.5 kHz) multiplies by 1000."""
    m = re.search(r"(-?\d+(?:[.,]\d+)?)\s*(k)?", str(text or ""), re.I)
    if not m:
        return None
    v = float(m.group(1).replace(",", "."))
    return v * 1000 if m.group(2) else v


def _fit_scale(points: List[Tuple[float, float]], unit: str) -> Dict[str, Any]:
    """Linear or logarithmic scale from (normalized, real) pairs measured at 0, 0.5 and 1."""
    pts = sorted(points)
    (x0, y0), (xm, ym), (x1, y1) = pts[0], pts[len(pts) // 2], pts[-1]
    if y1 == y0:
        raise ValueError("the parameter did not change its display between 0 and 1: it has no scale to learn")
    lin_mid = y0 + (y1 - y0) * (xm - x0) / (x1 - x0)
    cand = {"linear": abs(ym - lin_mid)}
    if y0 > 0 and y1 > 0 and ym > 0:
        import math
        cand["log"] = abs(math.log(ym) - (math.log(y0) + (math.log(y1) - math.log(y0)) * (xm - x0) / (x1 - x0)))
        cand["linear"] = abs(ym - lin_mid) / max(abs(y1 - y0), 1e-9)
    kind = min(cand, key=cand.get)
    if kind == "log":
        import math
        return {"type": "log", "unit": unit, "lo": y0, "decades": round(math.log10(y1 / y0), 4)}
    return {"type": "linear", "unit": unit, "lo": y0, "hi": y1}


@tool
def learn_parameter_scale(object_id: Union[int, str], tag: int, unit: str, name: Optional[str] = None,
                          save: bool = True, root: str = "mixconsole") -> Dict[str, Any]:
    """Teach NeoCP the real units of a plug-in parameter that has no built-in profile: it sets the parameter to
    0, 0.5 and 1, reads what Cubase DISPLAYS at each, decides if the scale is linear or logarithmic and (save=True)
    writes a user profile in the profiles folder, so set_object_parameter_units works for that plug-in from then on
    (plugin_profiles(reload=True) loads it). unit: db | hz | ms | pct. The parameter is put back exactly as it was
    and nothing of this goes to the journal. Run it with the plug-in not in use: it moves the parameter briefly.
    object_id: the plug-in's object id or a name ('Lead Vocal/Pro-Q 3')."""
    from . import scales as SC
    if unit not in SC.PROFILE_UNITS:
        raise ValueError(f"unit must be one of {', '.join(SC.PROFILE_UNITS)}")
    b = bridge()
    root, oid, info = R.resolve_object(b, object_id, root)
    j = b.journal
    quiet = j.suspended() if j is not None else contextlib.nullcontext()
    original = b.request("da_get", root=root, object_id=oid, tag=tag, timeout=5)
    pts: List[Tuple[float, float]] = []
    seen: List[Dict[str, Any]] = []
    with quiet:
        try:
            for x in (0.0, 0.5, 1.0):
                b.request("da_set", root=root, object_id=oid, tag=tag, value=x)
                time.sleep(0.1)
                r = b.request("da_get", root=root, object_id=oid, tag=tag, timeout=5)
                y = _first_number(r.get("display"))
                seen.append({"value": x, "display": f"{r.get('display')} {r.get('units') or ''}".strip()})
                if y is not None:
                    pts.append((x, y))
        finally:
            if original.get("value") is not None:
                b.request("da_set", root=root, object_id=oid, tag=tag, value=float(original["value"]))
    if len(pts) < 3:
        return {"learned": False, "seen": seen, "note": "the display has no number at 0, 0.5 and 1: cannot learn a scale"}
    scale = _fit_scale(pts, unit)
    title, plugin = None, (info or {}).get("plugin")
    try:
        for p_ in b.request("da_params", root=root, object_id=oid, limit=600, timeout=20).get("params", []):
            if p_.get("tag") == tag:
                title = p_.get("title")
    except CubaseError:
        pass
    res: Dict[str, Any] = {"learned": True, "seen": seen, "scale": scale, "parameter": title, "plugin": plugin,
                           "restored_to": original.get("display")}
    if save:
        if not (title and plugin):
            res["saved"] = False
            res["note"] = "learned, but the plug-in or parameter name is unknown (give object_id as 'Channel/Plug-in')"
            return res
        pid = re.sub(r"[^\w]+", "_", f"{plugin}_{title}").strip("_").lower()
        scale["name"] = name or f"{title} ({unit})"
        d = SC.profiles_dir()
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"learned_{pid}.json"
        f.write_text(json.dumps({"schema": 1, "profiles": [{"id": pid, "name": f"{plugin} (aprendido)",
                                                              "plugin": re.escape(str(plugin)),
                                                              "params": [{"title": f"^{re.escape(str(title))}$",
                                                                          "scale": scale}]}]},
                                ensure_ascii=False, indent=1), encoding="utf-8")
        SC.load_profiles(reload=True)
        res["saved"] = str(f)
    return res


# ============================================================ A/B comparison with matched loudness

_ab: Dict[str, Any] = {"session": None, "panel": None}


def _ab_apply(b: CubaseBridge) -> Any:
    def apply(params: List[Dict[str, Any]], side: str) -> None:
        j = b.journal
        ctx = j.suspended() if j is not None else contextlib.nullcontext()
        with ctx:  # switching is not a mix change: only the final decision goes to the journal
            for p_ in params:
                b.request("da_set", root=p_["root"], object_id=p_["object_id"], tag=p_["tag"],
                          value=float(p_[side.lower()]["value"]))
    return apply


def _ab_panel(b: CubaseBridge) -> "AB.Panel":
    if _ab["panel"] is None:
        _ab["panel"] = AB.Panel(lambda: _ab["session"], b.op_lock, int(os.environ.get("NEOCP_AB_PORT", "0") or 0))
    return _ab["panel"]


def _ab_close_decided(b: CubaseBridge) -> Optional[Dict[str, Any]]:
    """A comparison decided from the panel: write the decision to the journal and close it."""
    s = _ab["session"]
    if s is None or not s.decision:
        return None
    _ab["session"] = None
    j = b.journal
    if s.decision == "B" and j is not None:
        for p_ in s.params:
            j.record("da", {"root": p_["root"], "object_id": p_["object_id"], "tag": p_["tag"]}, p_["a"], p_["b"],
                     {"channel": p_.get("channel"), "plugin": p_.get("plugin"), "parameter": p_.get("parameter"),
                      "tool": "ab_compare"})
    return {"label": s.label, "kept": s.decision, "switches": s.switches,
            "result": "the change stays (B), recorded in the journal: undo() reverts it" if s.decision == "B"
            else "everything is back as it was (A)"}


def _ab_record(b: CubaseBridge, s_apply: Any, params: List[Dict[str, Any]], side: str, start: Any,
               seconds: float, device: Optional[str]) -> Tuple[Any, int]:
    """Play `seconds` from `start` with side A or B applied and record Cubase's output."""
    from . import capture
    s_apply(params, side)
    if start is not None:
        b.request("time", locator="cursor", value=str(start))
    time.sleep(0.15)
    rec = capture.Recorder(device).start()
    t_rec = time.time()
    t_play = t_rec
    try:
        b.set("transport.play", 1.0)
        b.wait_for(lambda: bool(_flag(b, "transport.play")), 1.5)
        t_play = time.time()
        time.sleep(seconds + 0.25)
    finally:
        _transport_stop(b)
        audio, sr = rec.stop()
    lead = int(max(0.0, t_play - t_rec + 0.15) * sr)  # skip the first 150 ms of playback
    return audio[lead: lead + int(seconds * sr)], sr


def _ab_measure(b: CubaseBridge, s_apply: Any, params: List[Dict[str, Any]], side: str, start: Any,
                seconds: float, device: Optional[str]) -> float:
    from . import audio as A
    audio, sr = _ab_record(b, s_apply, params, side, start, seconds, device)
    return float(A.loudness(audio, sr)["integrated_lufs"])


@tool
def ab_prepare(changes: List[Dict[str, Any]], label: str = "", mode: str = "audio", level_match: bool = True,
               seconds: float = 8.0, match_channel: Optional[Union[int, str]] = None, blind: bool = False,
               open_panel: bool = True, device: Optional[str] = None) -> Dict[str, Any]:
    """Set up an A/B to decide a change BY EAR: A = as it is now, B = with `changes` applied, and open a panel in
    the browser with two big buttons (keys A / B / space) and "keep A / keep B".
    mode="audio" (default): records the same passage (from the cursor, `seconds` long) once with A and once with
    B; the panel loops both recordings IN SYNC and switching is instant, at the same spot, without Cubase. Loudness
    is matched by turning the louder clip down in the player: the mix is not touched. Cubase is left as it was (A)
    until you decide. mode="live": switches the parameters in Cubase while it plays (for long listening); loudness
    is matched with the fader of match_channel (default: the channel of the first change).
    changes = [{"object": "veu 2/Pro-C 2" (or id), "tag": 4202, and ONE of "value" (normalized), "display"
    ("-12"), or "units": -12 with "unit": "dB"}...]; several changes go together. blind=True names the buttons
    1 / 2 in random order and reveals which was the change after deciding. Switching is not recorded in the
    journal; the decision is (keep B -> undo() can revert it)."""
    b = bridge()
    closed = _ab_close_decided(b)
    if _ab["session"] is not None:
        raise ValueError("there is an open comparison: decide it in the panel or call ab_finish(keep='A'|'B') first")
    if not changes:
        raise ValueError("give at least one change")
    pnl = _ab["panel"]
    if (mode == "audio" or level_match) and pnl is not None and pnl.is_playing():
        raise CubaseError("El panel A/B está sonando y se grabaría a sí mismo (sale por el mismo dispositivo que se "
                          "graba): pulsa ■ Parar en el panel, o cierra su pestaña, y vuelve a intentarlo.")
    apply = _ab_apply(b)
    params: List[Dict[str, Any]] = []
    j = b.journal
    sus = j.suspended() if j is not None else contextlib.nullcontext()
    with sus:
        for ch in changes:
            ref = ch.get("object", ch.get("object_id"))
            if ref is None or ch.get("tag") is None:
                raise ValueError("each change needs object and tag")
            root, oid, info = R.resolve_object(b, ref, ch.get("root", "mixconsole"))
            tag = int(ch["tag"])
            a = b.request("da_get", root=root, object_id=oid, tag=tag, timeout=8)
            if "units" in ch:
                set_object_parameter_units.__wrapped__(oid, tag, float(ch["units"]), ch.get("unit"), root)
            elif "display" in ch:
                b.request("da_set", root=root, object_id=oid, tag=tag, display=str(ch["display"]))
            elif "value" in ch:
                b.request("da_set", root=root, object_id=oid, tag=tag, value=float(ch["value"]))
            else:
                raise ValueError("each change needs value, display or units")
            time.sleep(0.08)
            bb = b.request("da_get", root=root, object_id=oid, tag=tag, timeout=8)
            show = lambda r: f"{r.get('display')} {r.get('units') or ''}".strip()  # noqa: E731
            params.append({"root": root, "object_id": oid, "tag": tag, "channel": info.get("channel"),
                           "channel_id": info.get("channel_id"),
                           "plugin": info.get("plugin"), "parameter": a.get("title"),
                           "label": " / ".join(x for x in (info.get("channel"), info.get("plugin"), a.get("title")) if x),
                           "a": {"value": a.get("value"), "display": show(a)},
                           "b": {"value": bb.get("value"), "display": show(bb)}})
        level: Dict[str, Any] = {}
        warnings: List[str] = []
        clips: Dict[str, bytes] = {}
        if mode == "audio" or level_match:
            # never record 20 s of something else: the channel being changed must be heard
            for p_ in params:
                cid = p_.get("channel_id")
                if cid is not None:
                    ok, why = _channel_audible(b, cid)
                    if not ok:
                        apply(params, "A")  # leave Cubase as it was
                        raise CubaseError(why)
                    break
        clip_gain = {"A": 0.0, "B": 0.0}
        if mode == "audio":
            try:
                from . import audio as A
                if _flag(b, "transport.play"):
                    _transport_stop(b)
                start = _settled_transport(b).get("cursor")
                rec_a = _ab_record(b, apply, params, "A", start, seconds, device)
                rec_b = _ab_record(b, apply, params, "B", start, seconds, device)
                if start is not None:
                    b.request("time", locator="cursor", value=str(start))
                apply(params, "A")  # Cubase stays as it was until the decision
                la = float(A.loudness(rec_a[0], rec_a[1])["integrated_lufs"])
                lb = float(A.loudness(rec_b[0], rec_b[1])["integrated_lufs"])
                if not (math.isfinite(la) and math.isfinite(lb)):
                    raise CubaseError("silence captured: check the listening input (Voicemeeter) and put the cursor "
                                      "where the change is audible")
                health: Dict[str, Any] = {}
                _audio_health(health, rec_b[0], rec_b[1], True)
                warnings += health.get("warnings", [])
                diff = round(lb - la, 2)
                level = {"lufs_A": round(la, 2), "lufs_B": round(lb, 2), "B_minus_A_db": diff}
                if level_match and abs(diff) >= 0.3:
                    if diff > 0:
                        clip_gain["B"] = -diff
                    else:
                        clip_gain["A"] = diff
                    level["note"] = (f"La versión con el cambio sonaba {diff:+.1f} dB respecto a la original; el "
                                     "reproductor baja la más fuerte para que suenen igual. Tu mezcla no se toca.")
                elif level_match:
                    level["note"] = f"Las dos versiones suenan igual de fuerte (diferencia {diff:+.1f} dB)."
                else:
                    level["note"] = f"Sin igualar: la versión con el cambio suena {diff:+.1f} dB respecto a la original."
                clips = {"A": AB.wav_bytes(rec_a[0], rec_a[1]), "B": AB.wav_bytes(rec_b[0], rec_b[1])}
            except Exception as e:
                warnings.append(f"could not record the clips ({e}); switching live in Cubase instead")
                mode = "live"
                apply(params, "A")  # live also starts from the original state: B is applied only when chosen
        if mode == "live" and level_match:
            mch = match_channel if match_channel is not None else next((p_["channel"] for p_ in params if p_.get("channel")), None)
            try:
                if _flag(b, "transport.play"):
                    _transport_stop(b)
                start = _settled_transport(b).get("cursor")
                lufs_a = _ab_measure(b, apply, params, "A", start, seconds, device)
                lufs_b = _ab_measure(b, apply, params, "B", start, seconds, device)
                if start is not None:
                    b.request("time", locator="cursor", value=str(start))
                if not (math.isfinite(lufs_a) and math.isfinite(lufs_b)):
                    raise CubaseError("silence captured: put the cursor where the change is audible")
                diff = round(lufs_b - lufs_a, 2)
                level = {"lufs_A": round(lufs_a, 2), "lufs_B": round(lufs_b, 2), "B_minus_A_db": diff}
                if abs(diff) < 0.3:
                    level["note"] = f"A y B suenan igual de fuerte (diferencia {diff:+.1f} dB): no hace falta compensar."
                elif mch is None:
                    level["note"] = f"B suena {diff:+.1f} dB respecto a A, pero no sé qué fader usar para compensar (match_channel)."
                else:
                    _, cid, _ = R.resolve_object(b, mch, "mixconsole")
                    ra = b.request("da_get", root="mixconsole", object_id=cid, tag=TAG_READ_AUTOMATION, timeout=5)
                    fa = b.request("da_get", root="mixconsole", object_id=cid, tag=1025, timeout=5)
                    cur_db = _num(fa.get("display"), fa.get("units"))
                    if (ra.get("value") or 0) > 0.5:
                        level["note"] = (f"B suena {diff:+.1f} dB respecto a A. El fader de '{mch}' está en lectura de "
                                         "automatización y no se puede usar para compensar: compara sabiendo que B suena distinto.")
                    elif cur_db is None or not math.isfinite(cur_db):
                        level["note"] = f"B suena {diff:+.1f} dB respecto a A; el fader de '{mch}' no tiene un valor en dB utilizable."
                    else:
                        apply(params, "B")
                        set_object_parameter_units.__wrapped__(cid, 1025, cur_db - diff, "dB", "mixconsole")
                        fb = b.request("da_get", root="mixconsole", object_id=cid, tag=1025, timeout=5)
                        params.append({"root": "mixconsole", "object_id": cid, "tag": 1025, "channel": str(mch),
                                       "plugin": None, "parameter": "Volumen (igualación A/B)",
                                       "label": f"{mch} / fader (igualación)",
                                       "a": {"value": fa.get("value"), "display": f"{fa.get('display')} {fa.get('units') or ''}".strip()},
                                       "b": {"value": fb.get("value"), "display": f"{fb.get('display')} {fb.get('units') or ''}".strip()}})
                        level["compensated_with"] = f"fader de {mch}"
                        level["note"] = (f"B sonaba {diff:+.1f} dB respecto a A; compensado con el fader de '{mch}' "
                                         f"({fa.get('display')} -> {fb.get('display')} dB en B).")
            except Exception as e:  # never leave the comparison half-built: B applied, explain what failed
                warnings.append(f"level matching failed: {e}")
                level = {"note": f"No se pudo igualar el volumen ({e}). Compara sabiendo que el volumen puede diferir."}
        if mode == "live":
            apply(params, "A")  # always start from the original state; B is applied only when the user picks it
            time.sleep(0.1)
            for p_ in params:  # check by re-reading Cubase, not by trusting the echo of the write
                try:
                    now = b.request("da_get", root=p_["root"], object_id=p_["object_id"], tag=p_["tag"], timeout=5)
                    want = p_["a"].get("value")
                    if want is not None and now.get("value") is not None and abs(float(now["value"]) - float(want)) > 1e-3:
                        warnings.append(f"'{p_.get('label')}' did not go back to A (Cubase reads {now.get('display')}): "
                                        "check it before comparing")
                except CubaseError:
                    pass
    sess = AB.ABSession(label or ", ".join(p_["label"] for p_ in params[:2]), params, apply, blind=blind,
                        clips=clips or None, clip_gain_db=clip_gain)
    sess.level = level
    if clips:  # keep the recordings as files too: they open in any player even if the panel cannot download them
        try:
            d = _export_dir() / "ab_clips"
            d.mkdir(parents=True, exist_ok=True)
            for side, data in clips.items():
                label = {v: k for k, v in sess.blind_map.items()}[side] if blind else side
                f = d / f"{label}_{sess.id}.wav"
                f.write_bytes(data)
                sess.files[side] = str(f)
        except OSError as e:
            warnings.append(f"could not save the clips as files ({e})")
    _ab["session"] = sess
    panel = _ab_panel(b)
    opened = False
    if open_panel:
        try:
            import webbrowser
            opened = bool(webbrowser.open(panel.url))
        except Exception:
            opened = False
    how = ("Press Play in the panel (no Cubase needed) and switch with A / B / space: both recordings loop in sync."
           if sess.mode == "audio" else "Play in Cubase and switch A/B in the panel (keys A, B, space).")
    out = {"panel": panel.url, "panel_opened": opened, **sess.public(), "how": how + " Decide there, or ab_finish(keep)."}
    if closed:
        out["previous_comparison"] = closed
    if warnings:
        out["warnings"] = warnings
    return out


@tool
def ab_switch(side: str) -> Dict[str, Any]:
    """Switch the open A/B comparison to side 'A' or 'B' (or '1' / '2' in blind mode)."""
    b = bridge()
    s = _ab["session"]
    if s is None:
        raise ValueError("no open comparison (ab_prepare)")
    s.switch(side)
    return s.public()


@tool
def ab_status() -> Dict[str, Any]:
    """State of the A/B comparison: which side is on, how many switches, the decision if taken in the panel
    (then it is closed and recorded), the level matching and the panel URL."""
    b = bridge()
    closed = _ab_close_decided(b)
    if closed:
        return {"open": False, "decided": closed}
    s = _ab["session"]
    if s is None:
        return {"open": False}
    return {"open": True, "panel": _ab_panel(b).url, **s.public()}


@tool
def ab_finish(keep: Optional[str] = None) -> Dict[str, Any]:
    """Close the A/B comparison keeping 'A' (as it was) or 'B' (the change). Keeping B records the change in the
    journal (undo() reverts it); keeping A leaves everything as it was. Without keep, closes a comparison already
    decided in the panel."""
    b = bridge()
    s = _ab["session"]
    if s is None:
        raise ValueError("no open comparison")
    if keep is not None:
        s.decide(keep)
    elif not s.decision:
        raise ValueError("not decided yet: ab_finish(keep='A' or 'B')")
    return _ab_close_decided(b) or {}


@tool
def meter_window(names: Optional[List[str]] = None, types: Optional[List[str]] = None, seconds: float = 8.0,
                 start_bar: Optional[float] = None, interval: float = 0.15, tag: Optional[int] = None,
                 beats_per_bar: int = 4, threshold: float = 0.01) -> Dict[str, Any]:
    """Meters of ANY channel (buses and FX too, not only the 32 mirrored tracks) over a time window, with HELD
    peak, average and RMS per channel. Single meter readings fall to -inf between hits and tell nothing; this
    samples the channel meter every `interval` s while the transport plays (it is started and stopped, from
    start_bar when given) and answers per channel: peak_hold, avg, rms, active_ratio (share of samples above
    threshold) and has_signal. tag=None (default): reads BOTH meters, 4009 ('Medidor todo') and 4012 (channel
    peak), and reports the one that carries signal (4009 first), because on some projects 4012 reads zero on
    every channel; `warning` says so when everything is zero. Give tag to force one. names/types filter channels
    (substrings, e.g. names=['VEU'], types=['GroupChannel']). Values are Cubase's normalized 0..1 meter scale."""
    b = bridge()
    seconds = min(float(seconds), 120.0)
    started = False
    tags = [int(tag)] if tag is not None else [4009, 4012]
    if start_bar is not None:
        _locate(b, "cursor", start_bar, beats_per_bar=beats_per_bar)
    if not b.is_playing(0.1)["playing"]:
        b.set("transport.play", 1.0)
        started = True
        time.sleep(0.25)
    series: Dict[int, Dict[str, List[float]]] = {t: {} for t in tags}
    meta: Dict[str, Dict[str, Any]] = {}
    end = time.time() + seconds
    reads = 0
    try:
        while time.time() < end:
            off = 0
            while True:
                r = b.request("da_channels", root="mixconsole", offset=off, limit=60, tags=tags, types=types,
                              names=names, timeout=10)
                reads += 1
                for c in r.get("channels", []):
                    for prm in c.get("params", []):
                        v = prm.get("value")
                        t = prm.get("tag")
                        if v is None or t not in series:
                            continue
                        key = c.get("uid") or str(c.get("id"))
                        series[t].setdefault(key, []).append(float(v))
                        meta[key] = {"name": c.get("title"), "type": c.get("type")}
                if not r.get("more") or not r.get("channels"):
                    break
                off = r["next_offset"]
            time.sleep(max(0.0, interval))
    finally:
        if started:
            _transport_stop(b)
    # the meter that shows signal wins; the order of `tags` breaks ties (4009 first)
    used = next((t for t in tags if any(max(v) > threshold for v in series[t].values())), tags[0])
    rows = []
    for key, vals in series[used].items():
        n = len(vals)
        rows.append({"name": meta[key]["name"], "type": meta[key]["type"], "samples": n,
                     "peak_hold": round(max(vals), 4), "avg": round(sum(vals) / n, 4),
                     "rms": round(math.sqrt(sum(v * v for v in vals) / n), 4),
                     "active_ratio": round(sum(1 for v in vals if v > threshold) / n, 3),
                     "has_signal": max(vals) > threshold})
    rows.sort(key=lambda r: -r["peak_hold"])
    out = {"seconds": seconds, "reads": reads, "tag": used, "tags_checked": tags, "channels": rows,
           "silent": [r["name"] for r in rows if not r["has_signal"]]}
    if rows and not any(r["has_signal"] for r in rows):
        out["warning"] = ("every channel read zero on " + ", ".join(str(t) for t in tags) + ": the transport may not "
                          "have been playing, the passage may be silent, or these meters are not available in this "
                          "project. Do not read it as 'no signal' without checking by ear or with listen_to_channel.")
    elif tag is None and used != tags[0]:
        out["note"] = f"meter {tags[0]} read zero; used {used}, which carries signal."
    return out


def _record_solo_channel(b: CubaseBridge, channel: Union[int, str], seconds: float, start_bar: Optional[float],
                         device: Optional[str], beats_per_bar: int) -> Tuple[Any, int, Dict[str, Any]]:
    """Solo `channel`, play `seconds` and record the main output; solo is restored and the transport stopped.
    Returns (audio, sample_rate, info). Refuses when other channels are already soloed."""
    from . import capture
    root, oid, info = R.resolve_object(b, channel, "mixconsole")
    ch_name = (info or {}).get("channel") or str(channel)
    solos = b.request("da_channels", root="mixconsole", tags=[1028], limit=400, timeout=20)
    on = [c for c in solos.get("channels", []) for prm in c.get("params", [])
          if prm.get("tag") == 1028 and float(prm.get("value") or 0) > 0.5]
    mine = [c for c in on if c.get("id") == oid]
    others = [c.get("title") for c in on if c.get("id") != oid]
    if others:
        raise ValueError(f"other channels are already in solo ({', '.join(map(str, others[:6]))}): clear them first "
                         "so the capture is of this channel alone")
    if start_bar is not None:
        _locate(b, "cursor", start_bar, beats_per_bar=beats_per_bar)
    if _flag(b, "transport.play"):
        transport.__wrapped__("stop")
    b.request("da_set", root="mixconsole", object_id=oid, tag=1028, value=1.0)
    rec = capture.Recorder(device).start()
    t_rec = time.time()
    t_play = t_rec
    try:
        b.set("transport.play", 1.0)
        b.wait_for(lambda: bool(_flag(b, "transport.play")), 1.5)
        t_play = time.time()
        time.sleep(min(float(seconds), 120.0) + 0.25)
    finally:
        _transport_stop(b)
        audio, sr = rec.stop()
        if not mine:  # restore: it was not soloed before
            b.request("da_set", root="mixconsole", object_id=oid, tag=1028, value=0.0)
    audio = audio[int(max(0.0, t_play - t_rec - 0.05) * sr):]
    return audio, sr, {"channel": ch_name, "channel_id": (info or {}).get("channel_id", oid),
                       "device": rec.device_name}


@tool
def listen_to_channel(channel: Union[int, str], seconds: float = 10.0, start_bar: Optional[float] = None,
                      device: Optional[str] = None, analyses: Optional[List[str]] = None,
                      target_lufs: float = -14.0, beats_per_bar: int = 4) -> Dict[str, Any]:
    """Listen to ONE channel or bus (name like 'G- VEU PRINCIPAL', or id): puts it in solo, plays, records the
    output and analyses it, then restores solo and stops. The capture is of the main output (solo is how Cubase
    isolates a channel), so everything else is muted while it runs. Refuses to run when other channels are
    already soloed, because that would mix them in and the solo state could not be restored faithfully."""
    b = bridge()
    audio, sr, cinfo = _record_solo_channel(b, channel, seconds, start_bar, device, beats_per_bar)
    bpm = b.transport.get("tempo")
    rep = _finish_analysis(audio, sr, f"channel '{cinfo['channel']}' via '{cinfo['device']}'", analyses, target_lufs,
                           bpm, start_bar, playing=True)
    rep["soloed_channel"] = cinfo["channel"]
    return rep


@tool
def analyze_vocal_consistency(channel: Optional[Union[int, str]] = None, path: Optional[str] = None,
                              start_bar: Optional[float] = None, bars: Optional[float] = None,
                              seconds: Optional[float] = None,
                              sections: Optional[List[Dict[str, Any]]] = None, reference: str = "section",
                              level_tolerance_db: float = 1.0, proximity_tolerance_db: float = 3.0,
                              sibilance_tolerance_db: float = 3.0, max_gain_db: float = 3.0,
                              max_phrase_s: float = 4.0, beats_per_bar: int = 4, bpm: Optional[float] = None,
                              base_db: Optional[float] = None, device: Optional[str] = None) -> Dict[str, Any]:
    """Consistency of a vocal, phrase by phrase. Measures; it does not assume what is wrong.

    Audio from ONE of: `channel` (name or id: soloed and recorded live like listen_to_channel, from `start_bar`
    for `bars` or `seconds`, at most 100 s per call: do long passages in parts) or `path` (a bounce of the vocal;
    `start_bar` says which bar the file starts at so phrases get bar numbers).
    Per phrase: loudness (LUFS), peak, crest, low-mid vs mid balance (150-400 Hz vs 1-3 kHz, "proximity"),
    sibilance (5-10 kHz vs 200 Hz-4 kHz, average and bursts). Each phrase is compared with the median of the phrases
    of its own section (`sections` = [{"name": "ESTROFA", "start_bar": 47, "end_bar": 51}, ...]; with
    reference="global" or without sections, with the median of the whole take). Sections with a single phrase are not
    compared. Voices without pauses are split every `max_phrase_s` seconds at the quietest point.
    Returns the report, text suggestions for what volume cannot fix (low-mids, sibilance) and a gain PROPOSAL
    (points for write_automation, clamped to +-max_gain_db, base level = the channel fader unless `base_db`).
    Nothing is written to Cubase: apply the proposal with write_automation after the user accepts it."""
    from . import audio as A
    from . import vocal as VO
    if (channel is None) == (path is None):
        raise ValueError("give exactly one of channel or path")
    b = None
    try:
        b = bridge()
    except Exception:
        b = None
    cinfo: Dict[str, Any] = {}
    timing: Optional[_Timing] = None
    if channel is not None:
        if b is None:
            raise CubaseError("Cubase is not connected: use path= to analyse a bounce")
        if start_bar is None:
            raise ValueError("start_bar is needed to record a channel")
        if (bars is None) == (seconds is None):
            raise ValueError("give exactly one of bars or seconds")
        if bars is not None:
            timing = _Timing(b, start_bar, start_bar + float(bars), beats_per_bar)
            secs = timing.seconds
        else:
            secs = float(seconds)
        if secs > 100.0:
            raise ValueError(f"{secs:.0f} s is too long for one call (max 100 s): do it in parts, by section")
        audio, sr, cinfo = _record_solo_channel(b, channel, secs, start_bar, device, beats_per_bar)
        source = f"channel '{cinfo['channel']}' via '{cinfo['device']}'"
        if audio.shape[0] < sr * 0.5 or float(abs(audio).max(initial=0)) < 1e-5:
            return {"source": source, "error": "silence captured: check that Cubase plays, that the channel has "
                                               "sound in these bars and the listening input (Voicemeeter)"}
        wav = _export_dir() / f"vocal_{time.strftime('%Y%m%d_%H%M%S')}.wav"
        try:
            A.save_wav(str(wav), audio, sr)
            cinfo["saved_wav"] = str(wav)
        except Exception as e:
            cinfo["saved_wav"] = f"not saved: {e}"
    else:
        audio, sr = A.load_file(str(path))
        source = f"file '{path}'"
    dur = audio.shape[0] / sr
    bar_at = None
    notes: List[str] = []
    if start_bar is not None:
        if timing is None and b is not None:
            try:
                timing = _Timing(b, start_bar, start_bar + dur + 2.0, beats_per_bar)
            except Exception as e:
                notes.append(f"tempo map unavailable ({e})")
        if timing is not None:
            bar_at = timing.bar_at
            notes += [timing.note] if timing.note else []
        elif bpm:
            bar_at = lambda t: start_bar + t / (beats_per_bar * 60.0 / float(bpm))  # noqa: E731
            notes.append(f"constant tempo of {float(bpm):g} BPM")
        else:
            notes.append("no tempo available (Cubase not connected and no bpm): phrases are given in seconds only")
    rep = VO.analyze(audio, sr, bar_at=bar_at, sections=sections, reference=reference,
                     level_tol_db=level_tolerance_db, proximity_tol_db=proximity_tolerance_db,
                     sibilance_tol_db=sibilance_tolerance_db,
                     phrases=VO.segment_phrases(audio, sr, max_phrase_s=max_phrase_s))
    base = base_db
    base_note = None
    if base is None:
        base = 0.0
        if channel is not None and b is not None:
            try:
                fa = b.request("da_get", root="mixconsole", object_id=cinfo["channel_id"], tag=1025, timeout=5)
                cur = _num(fa.get("display"), fa.get("units"))
                if cur is not None and math.isfinite(cur):
                    base = cur
                else:
                    base_note = "could not read the fader in dB: points assume 0 dB"
            except Exception as e:
                base_note = f"could not read the fader ({e}): points assume 0 dB"
        else:
            base_note = "no channel fader to read: points assume base_db=0 (pass base_db)"
    prop = VO.propose_gain(rep, max_gain_db=max_gain_db, bar_at=bar_at, base_db=base)
    out = {"source": source, "duration_s": round(dur, 2), **rep, "suggestions": VO.suggestions(rep),
           "gain_proposal": prop}
    if cinfo.get("saved_wav"):
        out["saved_wav"] = cinfo["saved_wav"]
    if base_note:
        notes.append(base_note)
    if notes:
        out["notes"] = list(out.get("notes", [])) + notes
    return out


@tool
def listen_to_meters(seconds: float = 8.0, start_bar: Optional[float] = None, interval: float = 0.05) -> Dict[str, Any]:
    """Zero-setup listening: plays (from start_bar if given) and samples every track's VU meter, reporting per
    track average/peak level (Cubase normalized meter scale 0..1), clip flags and which tracks dominate the mix.
    Needs no audio routing."""
    b = bridge()
    started = False
    if start_bar is not None:
        _locate(b, "cursor", start_bar)
    if not _flag(b, "transport.play"):
        b.set("transport.play", 1.0)
        started = True
    samples: Dict[str, List[float]] = {}
    clips: Dict[str, bool] = {}
    end = time.time() + min(seconds, 120.0)
    try:
        time.sleep(0.2)
        while time.time() < end:
            for sid, v in b.request("meters")["slots"]:
                key = b.key_of(sid)
                if not key:
                    continue
                pre, _, kind = key.partition(".")
                name = (b.objects.get(pre) or {}).get("title")
                if not name or v is None:
                    continue
                if kind == "meter":
                    samples.setdefault(f"{pre}|{name}", []).append(float(v))
                elif kind == "meterclip" and v > 0.5:
                    clips[name] = True
            time.sleep(interval)
    finally:
        if started:
            b.set("transport.stop", 1.0)
            time.sleep(0.05)
            b.set("transport.stop", 0.0)
    rows = []
    for k, vals in samples.items():
        pre, name = k.split("|", 1)
        arr = sorted(vals)
        rows.append({"track": name, "bus": pre.startswith("io"), "avg": round(sum(arr) / len(arr), 3),
                     "p95": round(arr[int(len(arr) * 0.95) - 1 if len(arr) > 1 else 0], 3), "max": round(arr[-1], 3),
                     "silent": arr[-1] < 0.01, "clipped": clips.get(name, False)})
    rows.sort(key=lambda r: -r["avg"])
    tracks = [r for r in rows if not r["bus"]]
    notes = []
    if tracks:
        top = tracks[0]
        if len(tracks) > 1 and top["avg"] > 1.5 * max(tracks[1]["avg"], 1e-6):
            notes.append(f"'{top['track']}' dominates the mix (avg {top['avg']} vs next {tracks[1]['avg']}).")
        notes += [f"'{r['track']}' clipped." for r in rows if r["clipped"]]
        notes += [f"'{r['track']}' was silent." for r in tracks if r["silent"]]
    return {"samples_per_track": len(next(iter(samples.values()), [])), "levels": rows, "notes": notes}


def _bar_from_position(text: Any, beats_per_bar: int = 4, fmt: Any = None) -> Optional[float]:
    """Bar number (fractional) from a musical position string such as '137.1.1.0' (None for a timecode string,
    which Cubase may also write with dots, when fmt says so)."""
    if TM.is_time_format(fmt):
        return None
    m = re.match(r"^\s*(\d+)\.(\d+)(?:\.(\d+))?", str(text or ""))
    if not m:
        return None
    return int(m.group(1)) + (int(m.group(2)) - 1) / float(beats_per_bar)


def _song_end_bar(b: CubaseBridge, end_bar: Optional[float], beats_per_bar: int) -> float:
    if end_bar is not None:
        return float(end_bar)
    right = _bar_from_position(b.transport.get("right"), beats_per_bar, b.transport.get("cursor_format"))
    if right is not None:
        return right
    right_s = TM.parse_seconds(b.transport.get("right"), b.transport.get("cursor_format"))
    if right_s and right_s > 1:  # time/timecode display: convert the right locator through the tempo map
        return _tempo_map(b, beats_per_bar).seconds_to_bar(right_s, beats_per_bar)
    raise ValueError("give end_bar (the right locator could not be read)")


class _Timing:
    """Seconds <-> bars of a section, following tempo changes (falls back to the tempo at the cursor)."""

    def __init__(self, b: CubaseBridge, start_bar: float, end_bar: float, beats_per_bar: int):
        self.start, self.end, self.bpb = start_bar, end_bar, beats_per_bar
        self.bpm = float(b.transport.get("tempo") or 120.0)
        self.map: Optional[TM.TempoMap] = None
        self.note: Optional[str] = None
        try:
            self.map = _tempo_map(b, beats_per_bar, until_bar=end_bar)
        except (ValueError, CubaseError) as e:
            self.note = f"tempo map unavailable ({e}); using the tempo at the cursor ({self.bpm:g} BPM) for the whole section"
        if self.map is not None and self.map.constant:
            self.bpm = self.map.points[0][1]

    @property
    def seconds(self) -> float:
        if self.map is not None:
            return self.map.seconds_between_bars(self.start, self.end, self.bpb)
        return (self.end - self.start) * self.bpb * 60.0 / self.bpm

    def bar_at(self, elapsed_s: float) -> float:
        if self.map is not None:
            return self.map.bar_after(self.start, elapsed_s, self.bpb)
        return self.start + elapsed_s / (self.bpb * 60.0 / self.bpm)

    def info(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"project_tempo": round(self.bpm, 3)}
        if self.map is not None and not self.map.constant:
            out["tempo_changes"] = self.map.summary()["changes"]
            out["tempo_range"] = [self.map.summary()["bpm_min"], self.map.summary()["bpm_max"]]
        if self.note:
            out["tempo_warning"] = self.note
        return out


def _transport_stop(b: CubaseBridge) -> None:
    b.set("transport.stop", 1.0)
    time.sleep(0.05)
    b.set("transport.stop", 0.0)


@tool
def measure_song_loudness(start_bar: float = 1.0, end_bar: Optional[float] = None, device: Optional[str] = None,
                          beats_per_bar: int = 4, target_lufs: float = -14.0, timeline_every_s: float = 15.0,
                          max_seconds: float = 600.0, tail_seconds: float = 1.5,
                          save_as: Optional[str] = None) -> Dict[str, Any]:
    """Loudness of the WHOLE song in one call: plays from start_bar to end_bar (default: the right locator) while
    recording Cubase's output in ONE continuous capture (no windows to stitch, no gaps), then returns integrated
    LUFS (BS.1770 gated), short-term max, momentary max, loudness range, true peak (whole file), dynamics, stereo
    image, a short-term LUFS timeline with bar numbers, and the gain needed to hit target_lufs with the resulting
    true peak (Spotify check: -14 LUFS, true peak below -1 dBTP, below -2 if the song is louder than -14).
    Playback is checked while recording: if the transport stops early, the measurement says so.
    Needs the loopback input (see list_audio_inputs). Tempo changes are followed (see get_tempo_map)."""
    from . import audio as A
    from . import capture
    b = bridge()
    end = _song_end_bar(b, end_bar, beats_per_bar)
    if end <= start_bar:
        raise ValueError(f"end_bar ({end}) must be after start_bar ({start_bar})")
    timing = _Timing(b, start_bar, end, beats_per_bar)
    bpm = timing.bpm
    seconds = timing.seconds
    if seconds > max_seconds:
        raise ValueError(f"section is {seconds:.0f} s, longer than max_seconds={max_seconds:.0f}: "
                         f"raise max_seconds (long captures need memory) or measure it in parts")
    solo_warn = _solo_warning(b)
    if _flag(b, "transport.play"):
        transport.__wrapped__("stop")
    _locate(b, "cursor", start_bar, beats_per_bar=beats_per_bar)
    time.sleep(0.15)
    rec = capture.Recorder(device).start()
    t_rec = time.time()
    t_play = t_rec
    stopped_early_at = None
    try:
        b.set("transport.play", 1.0)
        b.wait_for(lambda: bool(_flag(b, "transport.play")), 1.5)
        t_play = time.time()
        end_t = t_play + seconds + tail_seconds
        next_check = t_play + 8.0
        strikes = 0
        while True:
            left = end_t - time.time()
            if left <= 0:
                break
            time.sleep(min(1.0, left))
            if time.time() >= next_check and end_t - time.time() > 2:
                next_check = time.time() + 8.0
                try:
                    strikes = 0 if b.is_playing(0.12)["playing"] else strikes + 1
                except CubaseError:
                    strikes += 1
                if strikes >= 2:  # stopped at the end of the project, or by the user
                    stopped_early_at = round(time.time() - t_play, 1)
                    break
    finally:
        _transport_stop(b)
        audio, sr = rec.stop()
    lead = max(0.0, t_play - t_rec - 0.05)
    audio = audio[int(lead * sr):]
    if audio.shape[0] < sr * 0.5 or float(abs(audio).max(initial=0)) < 1e-5:
        return {"error": "silence captured: check that Cubase plays and that its output is routed to the "
                         "listening device (see list_audio_inputs / README)."}
    loud = A.loudness(audio, sr)
    dyn = A.dynamics(audio, sr)
    out: Dict[str, Any] = {
        "source": f"Cubase bars {start_bar}-{end} via '{rec.device_name}'", "duration_s": round(audio.shape[0] / sr, 2),
        "loudness": loud, "dynamics": dyn, "stereo": A.stereo(audio), **timing.info(),
    }
    _audio_health(out, audio, sr, True)
    if solo_warn:
        out.setdefault("warnings", []).insert(0, solo_warn)
    tl = A.loudness_timeline(audio, sr, 3.0, max(1.0, timeline_every_s))
    out["timeline"] = [{"bar": round(timing.bar_at(p["t"]), 1), "t": p["t"], "short_term_lufs": p["lufs"]} for p in tl]
    integ, tp = loud["integrated_lufs"], loud["true_peak_dbtp"]
    gain = round(target_lufs - integ, 2)
    ceiling = -1.0 if target_lufs <= -14.0 else -2.0
    out["to_target"] = {"target_lufs": target_lufs, "gain_needed_db": gain,
                        "true_peak_after_gain_dbtp": round(tp + gain, 2),
                        "within_true_peak_ceiling": tp + gain <= ceiling, "ceiling_dbtp": ceiling}
    if stopped_early_at is not None:
        out["warning"] = (f"the transport stopped about {stopped_early_at} s into playback (end of project or "
                          f"stopped by hand): the measurement covers only what was played")
    path = _export_dir() / (save_as or f"song_{time.strftime('%Y%m%d_%H%M%S')}.wav")
    try:
        A.save_wav(str(path), audio, sr)
        out["saved_wav"] = str(path)
    except Exception as e:
        out["saved_wav"] = f"not saved: {e}"
    return out


def _bar_ranges(bars: List[float]) -> str:
    """[1,2,3,7,8] -> '1-3, 7-8'."""
    if not bars:
        return ""
    vals = sorted(bars)
    step = min([b - a for a, b in zip(vals, vals[1:])] or [1.0])
    runs, a, prev = [], vals[0], vals[0]
    for v in vals[1:]:
        if v - prev > step * 1.5:
            runs.append((a, prev))
            a = v
        prev = v
    runs.append((a, prev))
    fmt = (lambda x: str(int(x)) if float(x).is_integer() else str(round(x, 2)))
    return ", ".join(fmt(x) if x == y else f"{fmt(x)}-{fmt(y)}" for x, y in runs)


_activity_partial: Dict[str, Any] = {}
_ACTIVITY_MIN_CHUNK = 20.0


def _activity_estimate(b: CubaseBridge, start_bar: float, end_bar: Optional[float], bpb: int) -> Tuple[float, float, str]:
    """(end_bar, seconds, how) WITHOUT touching the transport or the cursor: uses the tempo map when one is cached,
    otherwise the tempo at the cursor (and says so). Building the map moves the cursor every 20 s of song and was
    what made `dry_run` time out on long projects."""
    cache = getattr(b, "_tempo_cache", None)
    tmap = cache["map"] if cache and cache.get("epoch") == b.epoch else None
    tr = b.transport
    fmt = tr.get("cursor_format")
    bpm = float(tr.get("tempo") or 120.0)
    end = end_bar
    if end is None:
        end = _bar_from_position(tr.get("right"), bpb, fmt)
    if end is None:
        right_s = TM.parse_seconds(tr.get("right"), fmt)
        if not right_s or right_s <= 1:
            raise ValueError("give end_bar (the right locator could not be read)")
        end = tmap.seconds_to_bar(right_s, bpb) if tmap is not None else 1 + right_s * bpm / (60.0 * bpb)
    if end <= start_bar:
        raise ValueError(f"end_bar ({end}) must be after start_bar ({start_bar})")
    if tmap is not None:
        return end, tmap.seconds_between_bars(start_bar, end, bpb), "tempo map (cached)"
    return end, (end - start_bar) * bpb * 60.0 / bpm, f"constant tempo {bpm:g} BPM (estimate; the real run follows the tempo map)"


@tool
def activity_map(tracks: Optional[List[str]] = None, start_bar: float = 1.0, end_bar: Optional[float] = None,
                 resolution_bars: float = 1.0, threshold: float = 0.02, beats_per_bar: int = 4,
                 dry_run: bool = False, max_passes: int = 12, chunk_s: float = 90.0,
                 resume: bool = False) -> Dict[str, Any]:
    """In which BARS does each channel make sound? Plays the song ONCE and samples the meters of every channel
    directly (tracks, groups, FX: no 32-track pages, no extra passes), then answers per channel with the active bar
    ranges ('1-8, 17-24'), first/last active bar and peak, plus the channels that stay silent. tracks = name
    substrings to limit it (indexes only work for the mirrored page). dry_run=True only ESTIMATES (no playback, no
    cursor move, no tempo-map scan). Long songs are done in chunks of `chunk_s` seconds of playback so a call never
    runs past the client's time limit: when `complete` is false, call again with resume=True (same arguments) and
    it continues where it stopped, merging the results; resume ignores the other arguments and the cursor (it
    always continues the stored run from the next bar, so moving the cursor in between does not matter). threshold = meter level (0..1) above which a bar counts as
    active. max_passes is kept for compatibility and ignored."""
    b = bridge()
    bpb = beats_per_bar
    res_bars = max(0.25, float(resolution_bars))
    names: Optional[List[str]] = None
    if tracks:
        names = []
        for t in tracks:
            if isinstance(t, int) or (isinstance(t, str) and t.strip().isdigit()):
                chans = {c["index"]: c["name"] for c in b.bank_channels()}
                if int(t) not in chans:
                    raise ValueError(f"track index {t} is not on the mirrored page: give the name instead")
                names.append(chans[int(t)])
            else:
                names.append(str(t))
    chunk_s = max(_ACTIVITY_MIN_CHUNK, min(float(chunk_s), 110.0))
    if resume and not dry_run and _activity_partial.get("args"):
        # continue the stored run exactly as it was started; the cursor and the other arguments do not matter
        a0 = _activity_partial["args"]
        start_bar, end_bar, res_bars = a0["start_bar"], a0["end_bar"], a0["res_bars"]
        names, bpb, threshold = a0["names"], a0["bpb"], a0["threshold"]
    if dry_run:
        end, secs, how = _activity_estimate(b, start_bar, end_bar, bpb)
        return {"dry_run": True, "bars": [start_bar, end], "song_seconds": round(secs, 1), "passes": 1,
                "chunks": max(1, int(math.ceil(secs / chunk_s))), "chunk_s": chunk_s,
                "estimated_seconds": round(secs + 3.0 * max(1, int(math.ceil(secs / chunk_s)))), "basis": how,
                "note": "estimate only: nothing was played or moved"}
    end = _song_end_bar(b, end_bar, bpb)
    if end <= start_bar:
        raise ValueError(f"end_bar ({end}) must be after start_bar ({start_bar})")
    nbins = max(1, int(math.ceil((end - start_bar) / res_bars - 1e-9)))
    st = _activity_partial if (resume and _activity_partial.get("args")) else None
    if st is None:
        _activity_partial.clear()
        _activity_partial.update({"args": {"start_bar": start_bar, "end_bar": end, "res_bars": res_bars, "names": names,
                                           "bpb": bpb, "threshold": threshold},
                                  "next_bar": start_bar, "series": {4009: {}, 4012: {}}, "meta": {},
                                  "seconds_played": 0.0})
        st = _activity_partial
    cur = float(st["next_bar"])
    if _flag(b, "transport.play"):
        transport.__wrapped__("stop")
    full = _Timing(b, cur, end, bpb)
    chunk_end = min(end, full.bar_at(chunk_s))
    chunk_end = start_bar + max(1, math.floor((chunk_end - start_bar) / res_bars + 1e-9)) * res_bars
    chunk_end = min(chunk_end, end)
    if chunk_end <= cur:
        chunk_end = min(end, cur + res_bars)
    timing = _Timing(b, cur, chunk_end, bpb)
    seconds = timing.seconds
    tags = [4009, 4012]
    _locate(b, "cursor", cur, beats_per_bar=bpb)
    time.sleep(0.15)
    b.set("transport.play", 1.0)
    b.wait_for(lambda: bool(_flag(b, "transport.play")), 1.5)
    t0 = time.perf_counter()
    try:
        while True:
            t = time.perf_counter() - t0
            if t >= seconds:
                break
            k = min(nbins - 1, max(0, int((timing.bar_at(t) - start_bar) / res_bars)))
            off = 0
            while True:
                r = b.request("da_channels", root="mixconsole", offset=off, limit=60, tags=tags, names=names, timeout=10)
                for c in r.get("channels", []):
                    ck = c.get("uid") or str(c.get("id"))
                    st["meta"][ck] = {"name": c.get("title"), "type": c.get("type")}
                    for prm in c.get("params", []):
                        tg, v = prm.get("tag"), prm.get("value")
                        if v is None or tg not in st["series"]:
                            continue
                        arr = st["series"][tg].setdefault(ck, [0.0] * nbins)
                        if float(v) > arr[k]:
                            arr[k] = float(v)
                if not r.get("more") or not r.get("channels"):
                    break
                off = r["next_offset"]
            time.sleep(0.04)
    finally:
        _transport_stop(b)
    st["next_bar"] = chunk_end
    st["seconds_played"] += seconds
    used = next((tg for tg in tags if any(max(a) > threshold for a in st["series"][tg].values())), tags[0])
    rows = []
    for ck, arr in st["series"][used].items():
        active = [round(start_bar + i * res_bars, 2) for i, v in enumerate(arr) if v > threshold]
        rows.append({"track": st["meta"][ck]["name"], "type": st["meta"][ck]["type"], "active": _bar_ranges(active) or None,
                     "active_bars": len(active) * res_bars, "first_bar": active[0] if active else None,
                     "last_bar": active[-1] if active else None, "peak": round(max(arr), 3)})
    rows.sort(key=lambda r_: (r_["first_bar"] is None, r_["first_bar"] or 0))
    complete = chunk_end >= end - 1e-9
    out: Dict[str, Any] = {"complete": complete, "bars": [start_bar, end], "done_until_bar": round(chunk_end, 3),
                           "resolution_bars": res_bars, "threshold": threshold, "meter_tag": used,
                           "seconds_played": round(st["seconds_played"], 1), **timing.info(),
                           "tracks": [r_ for r_ in rows if r_["active"]], "silent": [r_["track"] for r_ in rows if not r_["active"]]}
    if rows and not any(r_["active"] for r_ in rows):
        out["warning"] = "every channel read zero: the passage may be silent or these meters unavailable; do not read it as 'nothing plays'"
    if complete:
        _activity_partial.clear()
    else:
        out["next_start_bar"] = round(chunk_end, 3)
        out["note"] = ("PARTIAL result (the call is limited in time): call activity_map again with resume=True and the "
                       "same arguments to continue from the next bar; results are merged.")
    return out


@tool
def analyze_audio_file(path: str, analyses: Optional[List[str]] = None, target_lufs: float = -14.0,
                       max_seconds: float = 600.0) -> Dict[str, Any]:
    """Analyse an audio file (exported mixdown, stem, reference track, bounce): loudness, true peak, dynamics,
    stereo, spectrum, tempo, key, chords, optional melody transcription and suggestions."""
    from . import audio as A
    p = os.path.expanduser(path)
    data, sr = A.load_file(p, max_seconds)
    rep = A.analyze(data, sr, analyses or DEFAULT_ANALYSES, target_lufs=target_lufs)
    rep["source"] = p
    return rep


@tool
def compare_to_reference(reference_path: str, mix_path: Optional[str] = None) -> Dict[str, Any]:
    """Compare your mix with a reference track (loudness, dynamics, width, band balance) and get EQ/level
    suggestions. mix_path defaults to the last thing heard with listen / listen_to_cubase."""
    from . import audio as A
    if mix_path:
        d, sr = A.load_file(os.path.expanduser(mix_path), 600)
        mine = A.analyze(d, sr, ["loudness", "dynamics", "stereo", "spectrum"])
    elif _last_listen.get("report"):
        mine = _last_listen["report"]
    else:
        raise ValueError("give mix_path or listen to Cubase first")
    d, sr = A.load_file(os.path.expanduser(reference_path), 600)
    ref = A.analyze(d, sr, ["loudness", "dynamics", "stereo", "spectrum"])
    return {"mix_minus_reference": A.compare(mine, ref),
            "mix": {k: mine.get(k) for k in ("loudness", "stereo")},
            "reference": {k: ref.get(k) for k in ("loudness", "stereo")}}


@tool
def transcribe_audio(path: Optional[str] = None, seconds: float = 8.0, device: Optional[str] = None,
                     bpm: Optional[float] = None, quantize: float = 0.25,
                     record_to_track: Optional[TrackRef] = None, start_bar: float = 1.0) -> Dict[str, Any]:
    """Turn a monophonic melody into notes: from an audio file, or by LISTENING to a microphone/input for
    `seconds` (hum, sing, whistle or play). Notes are in beats at the project tempo; optionally record them
    straight into a MIDI/instrument track (record_to_track)."""
    from . import audio as A
    if bpm is None and _bridge and _bridge.connected:
        bpm = _bridge.transport.get("tempo")
    bpm = float(bpm or 120.0)
    if path:
        data, sr = A.load_file(os.path.expanduser(path), 300)
        src = path
    else:
        from . import capture
        data, sr, name = capture.record(min(seconds, 60.0), device, prefer_loopback=False)
        src = f"input '{name}'"
    mono = A.to_float(data).mean(axis=1)
    notes = A.transcribe_melody(mono, sr, bpm, quantize=quantize or None)
    if notes:
        first = notes[0]["start"]
        for n in notes:
            n["start"] = round(n["start"] - first, 4)
    res: Dict[str, Any] = {"source": src, "bpm": bpm, "count": len(notes), "notes": notes}
    if notes:
        res["key_guess"] = A.detect_key(A.chromagram(mono, sr))["key"]
    if record_to_track is not None and notes:
        r = record_notes_to_track.__wrapped__(record_to_track, notes, start_bar)
        res["recorded"] = json.loads(r) if isinstance(r, str) else r
    return res


# ============================================================ polyphonic transcription

@tool
def transcribe_polyphonic(path: Optional[str] = None, start_bar: float = 1.0, bars: Optional[float] = None,
                          bpm: Optional[float] = None, quantize: Optional[float] = 0.25, threshold: float = 0.12,
                          max_polyphony: int = 6, bass_max_note: str = "E3",
                          record_to_tracks: Optional[Dict[str, TrackRef]] = None, record_start_bar: Optional[float] = None,
                          export_midi: bool = True, include_notes: bool = True) -> Dict[str, Any]:
    """Transcribe POLYPHONIC audio (chords, bass, melody together) into MIDI notes, split into parts
    bass / chords / melody, with chord names per half bar.
    Source: an audio file (path), or LISTEN to `bars` bars of the Cubase project from start_bar, or the last
    capture. Then optionally export a MIDI file (one track per part) and/or record parts straight into
    Cubase tracks: record_to_tracks={"bass": "Bass", "chords": "Keys", "melody": "Lead"} (or "all": track).
    threshold: lower = more notes (0.06-0.25). Works best on clean material (piano, guitar, pads, synths);
    loud drums reduce accuracy. Notes are in beats at bpm (project tempo by default)."""
    from . import music as Mu
    from . import transcribe as T
    offset_bar = start_bar
    if path:
        from . import audio as A
        data, sr = A.load_file(os.path.expanduser(path), 600)
        src = path
        offset_bar = 1.0
    else:
        if bars:
            listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars, analyses=["loudness"])
        data, sr, bpm_l, offset_bar, src = _source_audio(None)
        bpm = bpm or bpm_l
    if bpm is None and _bridge and _bridge.connected:
        bpm = _bridge.transport.get("tempo")
    if bpm is None:
        from . import audio as A
        bpm = A.detect_tempo(A.to_float(data).mean(axis=1), sr).get("bpm") or 120.0
    res = T.transcribe(data, sr, float(bpm), quantize, threshold, max_polyphony,
                       bass_max=Mu.note_to_midi(bass_max_note))
    res["source"] = src
    res["source_start_bar"] = offset_bar
    for c in res["chords"]:
        c["bar"] = round(offset_bar + c["beat"] / 4.0, 2)
    parts = res.get("parts", {})
    if export_midi and res["notes"]:
        tracks = {k.capitalize(): v for k, v in parts.items() if v} or {"Transcription": res["notes"]}
        exp = export_midi_file.__wrapped__(tracks, "transcription.mid", float(bpm))
        res["midi_file"] = exp.get("path") if isinstance(exp, dict) else exp
    if record_to_tracks:
        rec = {}
        at = record_start_bar or offset_bar
        for part, trk in record_to_tracks.items():
            notes = res["notes"] if part == "all" else parts.get(part, [])
            if notes:
                r = record_notes_to_track.__wrapped__(trk, notes, at)
                rec[part] = r if isinstance(r, dict) else json.loads(r)
        res["recorded"] = rec
    if not include_notes:
        res.pop("notes", None)
        res.pop("parts", None)
    return res


# ============================================================ drums & genre references

@tool
def transcribe_drums(path: Optional[str] = None, start_bar: float = 1.0, bars: Optional[float] = None,
                     bpm: Optional[float] = None, grid: Optional[float] = 0.25, sensitivity: float = 1.0,
                     record_to_track: Optional[TrackRef] = None, record_start_bar: Optional[float] = None,
                     export_midi: bool = True, include_notes: bool = True) -> Dict[str, Any]:
    """Drum audio -> MIDI (GM map: kick 36, snare 38, closed hat 42, open hat 46). Source: an audio file,
    LISTEN to `bars` bars of the project, or the last capture. Returns a step grid per instrument, swing
    estimate, a MIDI file, and can record the pattern into a drum track (Groove Agent, a GM kit...).
    sensitivity > 1 detects quieter hits. Best on drum loops / drum stems (use Cubase stem separation first)."""
    from . import drums as DR
    if path:
        from . import audio as A
        data, sr = A.load_file(os.path.expanduser(path), 600)
        src, offset_bar = path, 1.0
    else:
        if bars:
            listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars, analyses=["loudness"])
        data, sr, bpm_l, offset_bar, src = _source_audio(None)
        bpm = bpm or bpm_l
    if bpm is None and _bridge and _bridge.connected:
        bpm = _bridge.transport.get("tempo")
    if bpm is None:
        from . import audio as A
        bpm = A.detect_tempo(A.to_float(data).mean(axis=1), sr).get("bpm") or 120.0
    res = DR.transcribe_drums(data, sr, float(bpm), grid, sensitivity)
    res["source"] = src
    if export_midi and res["notes"]:
        exp = export_midi_file.__wrapped__({"Drums": res["notes"]}, "drums_transcription.mid", float(bpm))
        res["midi_file"] = exp.get("path") if isinstance(exp, dict) else exp
    if record_to_track is not None and res["notes"]:
        r = record_notes_to_track.__wrapped__(record_to_track, res["notes"], record_start_bar or offset_bar)
        res["recorded"] = r if isinstance(r, dict) else json.loads(r)
    if not include_notes:
        res.pop("notes", None)
    return res


@tool
def check_mix_against_genre(genre: str, path: Optional[str] = None, start_bar: float = 1.0,
                            bars: Optional[float] = None) -> Dict[str, Any]:
    """Compare the mix with typical ranges of a genre (loudness, true peak, crest factor, spectral tilt,
    sub and air share) and get concrete suggestions. genre: edm, house, techno, trap, hiphop, pop, rock,
    metal, reggaeton, lofi, jazz, acoustic, classical, podcast, streaming. Source: file, LISTEN to `bars`
    bars, or the last capture."""
    from . import audio as A
    from . import genres as G
    if path:
        d, sr = A.load_file(os.path.expanduser(path), 600)
        rep = A.analyze(d, sr, ["loudness", "dynamics", "spectrum"])
    else:
        if bars:
            listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars, analyses=["loudness", "dynamics", "spectrum"])
        if not _last_listen.get("report"):
            raise ValueError("give path or bars (listen first)")
        rep = _last_listen["report"]
        if "spectrum" not in rep or "dynamics" not in rep:
            rep = A.analyze(_last_listen["audio"], _last_listen["sr"], ["loudness", "dynamics", "spectrum"])
    out = G.check(rep, genre)
    out["genre_loudness_target"] = G.PROFILES[out["genre"]]["lufs"]
    return out


@tool
def list_genre_profiles() -> Dict[str, Any]:
    """Approximate mix/master reference ranges per genre used by check_mix_against_genre."""
    from . import genres as G
    return G.PROFILES


# ============================================================ seeing, structure, auto-mix

def _source_audio(path: Optional[str]):
    """Audio of a file, or of the last listen."""
    from . import audio as A
    if path:
        d, sr = A.load_file(os.path.expanduser(path), 900)
        return d, sr, None, 1.0, path
    if "audio" not in _last_listen:
        raise ValueError("nothing heard yet: give a path or call listen_to_cubase first")
    L = _last_listen
    return L["audio"], L["sr"], L.get("bpm"), L.get("start_bar", 1.0), L["report"].get("source")


@tool
def show_spectrogram(path: Optional[str] = None, fmin: float = 30.0, fmax: float = 16000.0,
                     dynamic_range_db: float = 80.0) -> list:
    """SEE the sound: returns a spectrogram image (log frequency, bar grid) of an audio file or of the last
    listen_to_cubase / listen capture, plus a legend. Great for spotting masking, resonances, muddy lows,
    missing highs, clipping bursts, arrangement density and section changes."""
    from . import audio as A
    audio, sr, bpm, start_bar, src = _source_audio(path)
    png, legend = A.spectrogram_png(audio, sr, fmin=fmin, fmax=fmax, dyn_db=dynamic_range_db, bpm=bpm,
                                    start_bar=start_bar)
    legend["source"] = src
    return [Image(data=png, format="png"), json.dumps(legend, ensure_ascii=False)]


@tool
def analyze_song_structure(path: Optional[str] = None, start_bar: float = 1.0, bars: Optional[float] = None,
                           bpm: Optional[float] = None, mark_in_project: bool = False,
                           beats_per_bar: int = 4) -> Dict[str, Any]:
    """Detect the song form (intro / verse / chorus / bridge / outro, repeats labelled A, B, C...) with bar
    numbers. Source: an audio file, the last capture, or (bars given) LISTEN to that many bars of the project.
    mark_in_project inserts a Cubase marker at the start of every section."""
    from . import audio as A
    if bars:
        listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars, analyses=["loudness"])
        audio, sr, bpm_l, start_bar, src = _source_audio(None)
    else:
        audio, sr, bpm_l, sb, src = _source_audio(path)
        if not path:
            start_bar = sb
    bpm = bpm or bpm_l
    if bpm is None and _bridge and _bridge.connected and not path:
        bpm = _bridge.transport.get("tempo")
    res = A.song_structure(audio, sr, bpm, beats_per_bar, start_bar)
    res["source"] = src
    res.pop("novelty", None)
    if mark_in_project:
        b = bridge()
        for sec in res["sections"]:
            _locate(b, "cursor", sec["start_bar"], beats_per_bar=beats_per_bar)
            time.sleep(0.08)
            b.command("Marker", "Insert Marker")
            time.sleep(0.08)
        res["markers_inserted"] = len(res["sections"])
        res["note"] = "The MIDI Remote API cannot name markers; names are listed here (rename them in the Marker window)."
    return res


def _fader_db(b: CubaseBridge, key: str) -> Optional[float]:
    return _parse_number(b.display(key))


def _nudge_fader(b: CubaseBridge, key: str, delta_db: float, max_db: float = 6.0) -> Dict[str, Any]:
    cur = _fader_db(b, key)
    if cur is None or cur == float("-inf"):
        return {"skipped": "fader at -inf or unreadable"}
    target = max(-60.0, min(max_db, cur + delta_db))
    r = _set_level(b, key, target, None)
    return {"from_db": cur, "to_db": _fader_db(b, key), "requested_db": round(target, 2), "display": r.get("display")}


@tool
def gain_stage_tracks(target_lufs: float = -20.0, tracks: Optional[List[TrackRef]] = None, start_bar: float = 1.0,
                      bars: float = 4.0, tolerance_lu: float = 1.0, apply: bool = True) -> Dict[str, Any]:
    """Listen to each track SOLO over a section, measure its loudness (LUFS) and move its fader so every track
    sits near target_lufs (classic gain staging; then balance by ear). apply=False only reports."""
    b = bridge()
    idxs = [_resolve_track(b, t) for t in tracks] if tracks else [c["index"] for c in b.bank_channels()]
    out = []
    for idx in idxs:
        pre = b.track_prefix(idx)
        name = b.channel_title(pre)
        rep = listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars, analyses=["loudness"], solo_track=idx)
        lufs = (rep.get("loudness") or {}).get("integrated_lufs")
        row: Dict[str, Any] = {"track": name, "measured_lufs": lufs}
        if lufs is None or lufs <= -69:
            row["skipped"] = "silent in this section"
        else:
            delta = target_lufs - lufs
            row["delta_db"] = round(delta, 2)
            if apply and abs(delta) > tolerance_lu:
                row["fader"] = _nudge_fader(b, f"{pre}.volume", delta)
        out.append(row)
    return {"target_lufs": target_lufs, "section": [start_bar, start_bar + bars], "tracks": out}


@tool
def fix_resonances(track: TrackRef, start_bar: float = 1.0, bars: float = 4.0, max_cuts: int = 2,
                   threshold_db: float = 8.0, max_cut_db: float = 6.0, q: float = 6.0, apply: bool = True,
                   verify: bool = True) -> Dict[str, Any]:
    """Listen to a track solo, find narrow resonances, cut them with the channel EQ (bands 2 and 3, peak
    filters), then listen again to verify. Cut depth = min(max_cut_db, excess/2)."""
    b = bridge()
    idx = _resolve_track(b, track)
    before = listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars, analyses=["spectrum", "loudness"], solo_track=idx)
    if "error" in before:
        return before
    res = [r for r in before["spectrum"]["resonances"] if r["excess_db"] >= threshold_db][:max(1, min(2, max_cuts))]
    applied = []
    if apply:
        for band, r in zip((2, 3), res):
            cut = -min(max_cut_db, r["excess_db"] / 2)
            eq = set_eq_band.__wrapped__(band, track=idx, on=True, gain_db=round(cut, 1), freq_hz=r["freq_hz"], q=q)
            applied.append({"band": band, "freq_hz": r["freq_hz"], "note": r["note"], "gain_db": round(cut, 1), "eq": eq})
    result: Dict[str, Any] = {"track": b.channel_title(b.track_prefix(idx)), "resonances_found": res, "eq_cuts": applied}
    if verify and applied:
        after = listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars, analyses=["spectrum", "loudness"], solo_track=idx)
        result["resonances_after"] = (after.get("spectrum") or {}).get("resonances")
        result["loudness_before_after"] = [(before.get("loudness") or {}).get("integrated_lufs"),
                                           (after.get("loudness") or {}).get("integrated_lufs")]
    if not res:
        result["note"] = f"no resonance above {threshold_db} dB"
    return result


def _output_bus_prefix(b: CubaseBridge, bus: Optional[str]) -> str:
    cands = [(f"io{i}", (b.objects.get(f"io{i}") or {}).get("title")) for i in range(8)]
    cands = [(p, n) for p, n in cands if n]
    if bus:
        for p, n in cands:
            if bus.lower() in n.lower():
                return p
        raise CubaseError(f"no bus named '{bus}' (busses: {[n for _, n in cands]})")
    for p, n in cands:
        if "stereo out" in n.lower() or "main" in n.lower() or "out" in n.lower():
            return p
    if cands:
        return cands[-1][0]
    raise CubaseError("no output bus visible")


@tool
def match_loudness(target_lufs: float = -14.0, start_bar: float = 1.0, bars: float = 8.0, bus: Optional[str] = None,
                   max_passes: int = 3, tolerance_lu: float = 0.5, max_gain_db: float = 6.0) -> Dict[str, Any]:
    """Listen to the mix and move the output bus fader until the integrated loudness reaches target_lufs
    (e.g. -14 streaming, -16 podcasts/Apple, -9 club). Warns when true peak exceeds -1 dBTP (add a limiter)."""
    b = bridge()
    pre = _output_bus_prefix(b, bus)
    passes = []
    for _ in range(max(1, max_passes)):
        rep = listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars, analyses=["loudness"])
        L = rep.get("loudness") or {}
        lufs = L.get("integrated_lufs")
        row = {"lufs": lufs, "true_peak_dbtp": L.get("true_peak_dbtp"), "fader_db": _fader_db(b, f"{pre}.volume")}
        passes.append(row)
        if lufs is None or lufs <= -69 or abs(target_lufs - lufs) <= tolerance_lu:
            break
        row["adjust"] = _nudge_fader(b, f"{pre}.volume", target_lufs - lufs, max_db=max_gain_db)
    last = passes[-1]
    out = {"bus": (b.objects.get(pre) or {}).get("title"), "target_lufs": target_lufs, "passes": passes}
    if last.get("true_peak_dbtp") is not None and last["true_peak_dbtp"] > -1:
        out["warning"] = "true peak above -1 dBTP: insert a limiter (ceiling -1 dB) on the output bus before raising loudness"
    return out


@tool
def auto_mix_pass(start_bar: float = 1.0, bars: float = 8.0, track_target_lufs: float = -20.0,
                  master_target_lufs: float = -14.0, fix_resonances_on: Optional[List[TrackRef]] = None,
                  do_gain_staging: bool = True, do_master: bool = True) -> Dict[str, Any]:
    """Closed-loop mix assistant: (1) listen to the mix; (2) gain-stage every track solo; (3) notch resonances
    on chosen tracks; (4) bring the master to target loudness; (5) listen again and report before/after with
    remaining suggestions. Every change is a normal Cubase edit (undo with project_action('undo') per step)."""
    steps: Dict[str, Any] = {}
    before = listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars)
    steps["before"] = {k: before.get(k) for k in ("loudness", "stereo", "suggestions")}
    if do_gain_staging:
        steps["gain_staging"] = gain_stage_tracks.__wrapped__(track_target_lufs, None, start_bar, min(bars, 4.0))
    if fix_resonances_on:
        steps["resonances"] = [fix_resonances.__wrapped__(t, start_bar, min(bars, 4.0), verify=False)
                               for t in fix_resonances_on]
    if do_master:
        steps["master"] = match_loudness.__wrapped__(master_target_lufs, start_bar, bars)
    after = listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars)
    steps["after"] = {k: after.get(k) for k in ("loudness", "stereo", "spectrum", "suggestions")}
    return steps


# ============================================================ instruments & effects by name

def _rank_plugins(items: List[Dict[str, Any]], query: str) -> List[Dict[str, Any]]:
    q = query.lower().strip()
    words = [w for w in re.split(r"\W+", q) if w]

    def score(it: Dict[str, Any]) -> float:
        name = str(it.get("name", "")).lower()
        sc = 0.0
        if name == q:
            sc += 100
        if name.startswith(q):
            sc += 50
        sc += 15 * sum(1 for w in words if w in name)
        sc += 5 * sum(1 for w in words if w in str(it.get("vendor", "")).lower())
        return sc - len(name) * 0.05
    return sorted(items, key=score, reverse=True)


def _plugin_slots(b: CubaseBridge, track: Optional[TrackRef]) -> List[Dict[str, Any]]:
    if track is not None:
        _select(b, track)
    slots = b.request("da_plugin_slots", root="selected", depth=5, timeout=15)["slots"]
    for sl in slots:
        kinds = [k.lower() for k in sl.get("entry_kinds", [])]
        sl["kind"] = "instrument" if "instrument" in kinds and "fx" not in kinds else "effect"
    return slots


@tool
def list_plugin_slots(track: Optional[TrackRef] = None) -> Dict[str, Any]:
    """Plug-in slots of a track (Cubase 15+): instrument slot and insert slots with their object ids and the
    NAME of the plug-in loaded in each (plugin; use get_chain for bypass state and parameters too)."""
    b = bridge()
    slots = _plugin_slots(b, track)
    names: Dict[int, str] = {}
    try:  # plug-in names from the insert chain (the slot objects themselves only carry ids)
        ch = b.request("da_chain", root="selected", include_params=False, timeout=15)
        for sl in ch.get("slots", []):
            if sl.get("name"):
                for k in ("id", "slot_id", "plugin_id"):
                    if sl.get(k) is not None:
                        names[sl[k]] = sl["name"]
    except CubaseError:
        pass
    rows = [{"object_id": s["id"], "kind": s["kind"], "plugin": names.get(s["id"]) or s.get("title") or None,
             "title": s.get("title") or None, "type": s.get("type")} for s in slots]
    return {"track": b.channel_title("sel"), "slots": rows, "plugins": [r["plugin"] for r in rows if r["plugin"]]}


@tool
def search_plugins(query: str = "", kind: Optional[str] = None, track: Optional[TrackRef] = None,
                   limit: int = 30) -> Dict[str, Any]:
    """Search installed plug-ins by name / vendor / category (Cubase 15+). kind: instrument | effect.
    Examples: 'piano', 'halion', 'reverb', 'compressor', 'Arturia'."""
    b = bridge()
    slots = _plugin_slots(b, track)
    if not slots:
        raise CubaseError("no plug-in slot found on the selected track (select an audio/instrument track)")
    want = (kind or "").lower()
    slot = next((s for s in slots if want and s["kind"] == want), slots[0])
    sub = "instrument" if want == "instrument" else ("fx" if want == "effect" else None)
    items = b.request("da_search_plugins", root="selected", object_id=slot["id"], query=query, kind=sub,
                      limit=200, timeout=15)["items"]
    if not items and query:  # query may be a category word ('piano', 'reverb')
        items = b.request("da_search_plugins", root="selected", object_id=slot["id"], query="", kind=sub,
                          limit=1000, timeout=20)["items"]
        items = [i for i in items if query.lower() in json.dumps(i).lower()]
    return {"results": _rank_plugins(items, query)[:limit] if query else items[:limit]}


def _load_into(b: CubaseBridge, slot: Dict[str, Any], name: str, kind_filter: Optional[str]) -> Dict[str, Any]:
    items = b.request("da_search_plugins", root="selected", object_id=slot["id"], query=name, kind=kind_filter,
                      limit=100, timeout=15)["items"]
    if not items:
        words = [w for w in re.split(r"\W+", name.lower()) if w]
        allv = b.request("da_search_plugins", root="selected", object_id=slot["id"], query="", kind=kind_filter,
                         limit=2000, timeout=20)["items"]
        items = [i for i in allv if any(w in json.dumps(i).lower() for w in words)]
    if not items:
        raise CubaseError(f"no plug-in matching '{name}' (try search_plugins)")
    best = _rank_plugins(items, name)[0]
    res = b.request("da_load_plugin", root="selected", object_id=slot["id"], uid=best["uid"], dont_ask=True)
    return {"loaded": best["name"], "vendor": best.get("vendor"), "uid": best["uid"], "ok": res.get("ok"),
            "slot_object_id": slot["id"], "alternatives": [i["name"] for i in _rank_plugins(items, name)[1:6]]}


@tool
def load_instrument(name: str, track: Optional[TrackRef] = None) -> Dict[str, Any]:
    """Load a VST instrument by name into an instrument track (Cubase 15+), e.g. 'HALion Sonic', 'Retrologue',
    'Groove Agent', 'Padshop', or a category word like 'piano' / 'drum'. Replaces the current instrument."""
    b = bridge()
    slots = [s for s in _plugin_slots(b, track) if s["kind"] == "instrument"]
    if not slots:
        raise CubaseError("this track has no instrument slot: use an instrument track (create_instrument_track)")
    dest = b.channel_title("sel")
    r = _load_into(b, slots[0], name, "instrument")
    b.wait_for(lambda: ((b.objects.get("sel.inst") or {}).get("plugin") or {}).get("name") == r["loaded"], 3.0)
    r["track"] = b.channel_title("sel")
    r["target_channel"] = (dest or "").strip() or None
    r["selected_via"] = "given track (verified)" if track is not None else "the track already selected in Cubase"
    r["instrument_now"] = ((b.objects.get("sel.inst") or {}).get("plugin") or {}).get("name")
    return r


@tool
def load_effect(name: str, track: Optional[TrackRef] = None, slot: Optional[int] = None) -> Dict[str, Any]:
    """Insert an effect by name (Cubase 15+), e.g. 'Compressor', 'REVerence', 'FabFilter Pro-Q', 'delay'.
    slot = insert position (0-based); default = first empty insert slot. Without `track` it loads on the track
    that is SELECTED in Cubase (the safest way: select it by hand). With `track` it selects that track first and
    refuses to load if Cubase did not confirm the selection. The answer always says where it loaded:
    `target_channel` (read from Cubase before AND after loading) and `selected_via`."""
    b = bridge()
    fx = [s for s in _plugin_slots(b, track) if s["kind"] == "effect"]
    if not fx:
        raise CubaseError("no insert slots found on this track")
    dest = b.channel_title("sel")
    if slot is not None:
        if not 0 <= slot < len(fx):
            raise ValueError(f"slot must be 0..{len(fx) - 1}")
        target = fx[slot]
    else:
        empty = [s for s in fx if not s.get("title") or str(s.get("title")).lower() in ("no effect", "empty", "none")]
        target = (empty or fx)[0]
    r = _load_into(b, target, name, "fx")
    after = b.channel_title("sel")
    r["track"] = after
    r["target_channel"] = (dest or "").strip() or None
    r["selected_via"] = "given track (verified)" if track is not None else "the track already selected in Cubase"
    if dest is not None and after is not None and _norm_name(dest) != _norm_name(after):
        r["warnings"] = [f"the selected channel changed from '{dest.strip()}' to '{after.strip()}' while loading: "
                         "check where the plug-in ended up (get_chain)"]
    r["slot"] = fx.index(target)
    return r


@tool
def create_instrument_track(instrument: str, wait_seconds: float = 60.0) -> Dict[str, Any]:
    """Add an instrument track and load an instrument by name into it (Cubase 15+). Cubase may show its
    'Add Track' dialog: confirm it (any or no instrument) and NeoCP loads the requested one automatically."""
    b = bridge()
    before = {c["name"] for c in b.bank_channels()}
    count = len(before)
    b.command("AddTrack", "Instrument")
    ok = b.wait_for(lambda: len(b.bank_channels()) > count, wait_seconds)
    if not ok:
        raise CubaseError("no new track appeared (was the Add Track dialog cancelled?)")
    time.sleep(0.6)
    new = [c for c in b.bank_channels() if c["name"] not in before]
    if new:
        b.select_track(new[-1]["index"])
    r = load_instrument.__wrapped__(instrument)
    r["new_track"] = new[-1]["name"] if new else b.channel_title("sel")
    return r


# ============================================================ automation

_calib: Dict[str, List[tuple]] = {}


def _calibrate(b: CubaseBridge, key: str, kind: str, points: int = 36) -> List[tuple]:
    """Sweep a fader once to learn Cubase's normalized->dB curve (cached per kind)."""
    if kind in _calib:
        return _calib[kind]
    orig = b.value(key)
    table = []
    for i in range(points + 1):
        x = i / points
        st = b.set_and_wait(key, x, timeout=0.4)
        v = _parse_number(b.display(key))
        if v is not None and v != float("-inf"):
            table.append((v, x))
    if orig is not None:
        b.set_and_wait(key, orig)
    table.sort()
    clean = []
    for v, x in table:  # keep strictly increasing
        if not clean or (v > clean[-1][0] and x > clean[-1][1]):
            clean.append((v, x))
    if len(clean) < 3:
        raise CubaseError(f"could not calibrate {key}: display values not readable")
    _calib[kind] = clean
    return clean


def _db_to_norm(table: List[tuple], db: float) -> float:
    if db <= table[0][0]:
        return 0.0 if db < table[0][0] - 1 else table[0][1]
    for (d0, x0), (d1, x1) in zip(table, table[1:]):
        if d0 <= db <= d1:
            return x0 + (x1 - x0) * (db - d0) / (d1 - d0)
    return table[-1][1]


def _automation_target(b: CubaseBridge, idx: int, target: str) -> Dict[str, Any]:
    t = target.strip().lower()
    pre = b.track_prefix(idx)
    m = re.fullmatch(r"send\s*(\d+)", t)
    if t == "volume":
        return {"kind": "slot", "key": f"{pre}.volume", "unit": "db", "cal": "volume"}
    if t == "pan":
        return {"kind": "slot", "key": f"{pre}.pan", "unit": "pan"}
    if t == "mute":
        return {"kind": "slot", "key": f"{pre}.mute", "unit": "toggle"}
    if m:  # 0-based like set_send / get_track_info
        key = f"{pre}.send{int(m.group(1))}.level"
        if not b.has(key):
            raise ValueError(f"send slot {m.group(1)} does not exist (0..{int(b.info.get('send_slots', 8)) - 1})")
        return {"kind": "slot", "key": key, "unit": "db", "cal": "send"}
    m = re.fullmatch(r"(qc|quick_control)\s*(\d+)", t)
    if m:
        b.select_track(idx)
        key = f"sel.qc{int(m.group(2))}"
        if not b.has(key):
            raise ValueError("quick control index must be 0..7")
        return {"kind": "slot", "key": key, "unit": "normalized"}
    m = re.fullmatch(r"instrument[:\s]*(\d+)", t)
    if m:
        b.select_track(idx)
        key = f"sel.inst.p{int(m.group(1))}"
        if not b.has(key):
            raise ValueError("instrument parameter index must be 0..15")
        return {"kind": "slot", "key": key, "unit": "normalized"}
    if t.startswith("plugin:"):
        plug, _, param = target.split(":", 1)[1].partition("/")
        b.select_track(idx)
        found = [f for f in b.request("da_find", root="selected", query=plug.strip(), depth=6, limit=10,
                                      timeout=15)["found"] if f.get("params")]
        if not found:
            raise CubaseError(f"plug-in '{plug}' not found on the track")
        prm = b.request("da_params", root="selected", object_id=found[0]["id"], filter=param.strip(), limit=3)["params"]
        if not prm:
            raise CubaseError(f"parameter '{param}' not found in '{found[0].get('title')}'")
        scale = SC.find_scale(found[0].get("title"), prm[0].get("title"), prm[0]["tag"])
        return {"kind": "da", "object_id": found[0]["id"], "tag": prm[0]["tag"],
                "unit": "scale" if scale else "normalized", "scale": scale,
                "label": f"{found[0].get('title')} / {prm[0].get('title')}"}
    if b.has(target):
        return {"kind": "slot", "key": target, "unit": "normalized"}
    raise ValueError("target must be volume | pan | mute | sendN | qcN | instrument:N | plugin:<name>/<param> | raw control key")


@tool
def write_automation(track: TrackRef, target: str = "volume", start_bar: Optional[float] = None,
                     bars: Optional[float] = None,
                     shape: Optional[str] = "ramp", points: Optional[List[Dict[str, Any]]] = None,
                     start: Optional[float] = None, end: Optional[float] = None, center: Optional[float] = None,
                     depth: Optional[float] = None, rate_beats: float = 1.0, waveform: str = "sine",
                     curve: Optional[str] = None, steps: Optional[List[float]] = None, attack: float = 0.6,
                     resolution_hz: float = 40.0, preroll_beats: float = 4.0, dry_run: bool = False,
                     restore_touch_mode: bool = True, beats_per_bar: int = 4) -> Dict[str, Any]:
    """Write automation by performing it in real time (Auto-Latch), like moving a fader while Cubase plays.

    target: volume (dB) | pan (-1..1) | mute (0/1) | sendN (dB, N = 0-based send slot like set_send) |
            qcN (0..1, N = 0-7) | instrument:N (0..1, N = 0-15) |
            plugin:<plug-in>/<parameter> (e.g. "plugin:Compressor/Threshold"; values are in real units - dB, Hz -
            for plug-ins in the scale table such as Pro-Q 3 gain/frequency, Blue Cat's Gain, Pro-C 2 threshold,
            otherwise 0..1) | raw control key.
    Either points=[{"bar": 9, "value": -20}, {"bar": 13, "value": 0}] ("bar" = absolute project bar; "beat" is
    relative to start_bar; start_bar and bars are taken from the points when omitted; points outside the window
    are reported, never dropped silently) or a shape (start_bar defaults to 1, bars to 4):
      ramp (start->end, curve linear|exp|log|s), fade_in, fade_out, lfo (center, depth, rate_beats, waveform
      sine|triangle|square|saw), duck (sidechain pump: depth, rate_beats, attack=recovery fraction),
      swell (per rate_beats), steps (trance gate: steps=[...] per rate_beats), hold.
    curve: linear | exp | log | s. Omit it for the natural default of the shape; an explicit "linear" is a
    straight line in the unit of the target (dB for volume).
    dry_run=True only returns a preview, plus the channel it WOULD write on (`channel`, `channel_index`) and the
    exact control (`writes_to`): check them before running it for real. The track is left in Read mode so you
    hear the result."""
    from . import automation as AU
    warnings: List[str] = []
    if points:
        win = AU.window_from_points(points, start_bar, bars, beats_per_bar)
        start_bar, bars = win["start_bar"], win["bars"]
        warnings += win["warnings"]
        crv = AU.points_curve(points, beats_per_bar, start_bar, curve or "linear")
    else:
        start_bar = 1.0 if start_bar is None else start_bar
        bars = 4.0 if bars is None else bars
        unit_hint = "db" if target.lower() in ("volume",) or target.lower().startswith("send") else (
            "pan" if target.lower() == "pan" else "normalized")
        crv = AU.shape_curve(shape or "ramp", bars * beats_per_bar, start, end, center, depth, rate_beats,
                             waveform, curve, steps, attack, unit_hint)
    length = bars * beats_per_bar
    preview = AU.sample(crv, length, max(0.25, length / 32))
    if dry_run:
        out: Dict[str, Any] = {"target": target, "start_bar": start_bar, "bars": bars, "preview": preview}
        try:  # say WHERE it would write, without writing: resolve the track (and a plug-in target) for real
            bb = bridge()
            didx = _resolve_track(bb, track)
            dpre = bb.track_prefix(didx)
            out["channel"] = (bb.channel_title(dpre) or "").strip()
            out["channel_index"] = didx
            dt = _automation_target(bb, didx, target)
            out["writes_to"] = dt.get("label") or dt.get("key") or target
            out["target_unit"] = dt.get("unit")
            sel = bb.channel_title("sel")
            if dt.get("kind") == "da" and sel and _norm_name(sel) != _norm_name(out["channel"]):
                warnings.append(f"to resolve the plug-in target NeoCP selected '{out['channel']}' (it was '{sel.strip()}')")
        except (CubaseError, ValueError) as e:
            warnings.append(f"cannot resolve where it would write: {e}")
        if warnings:
            out["warnings"] = warnings
        return out
    b = bridge()
    idx = _resolve_track(b, track)
    tgt = _automation_target(b, idx, target)
    if tgt["unit"] == "db":
        table = _calibrate(b, tgt["key"], tgt["cal"])
        to_norm = lambda v: _db_to_norm(table, v)  # noqa: E731
    elif tgt["unit"] == "pan":
        to_norm = lambda v: (max(-1.0, min(1.0, v)) + 1) / 2  # noqa: E731
    elif tgt["unit"] == "toggle":
        to_norm = lambda v: 1.0 if v >= 0.5 else 0.0  # noqa: E731
    elif tgt["unit"] == "scale":
        sc = tgt["scale"]
        to_norm = lambda v: max(0.0, min(1.0, sc.to_norm(v)))  # noqa: E731
    else:
        to_norm = lambda v: max(0.0, min(1.0, v))  # noqa: E731
    pre = b.track_prefix(idx)
    name = b.channel_title(pre)
    if _flag(b, "transport.play"):
        transport.__wrapped__("stop")
    bpm = float(b.transport.get("tempo") or 120.0)
    pre_beats = min(preroll_beats, (start_bar - 1) * beats_per_bar)
    sent = 0
    max_late = 0.0
    b.command("Automation", "Automation Mode - Auto-Latch")
    first = to_norm(crv(0.0))
    try:
        b.set_and_wait(f"{pre}.awrite", 1.0)
        _locate(b, "cursor", start_bar - pre_beats / beats_per_bar, beats_per_bar=beats_per_bar)
        time.sleep(0.15)
        latency = float(os.environ.get("NEOCP_RECORD_LATENCY_MS", "0")) / 1000.0
        t0 = time.perf_counter() + latency  # beat 0 of the pre-roll = when play is sent (+ latency)
        b.set("transport.play", 1.0)
        b.wait_for(lambda: bool(_flag(b, "transport.play")), 1.5)
        frame = 1.0 / max(5.0, min(100.0, resolution_hz if tgt["kind"] == "slot" else min(resolution_hz, 25.0)))
        last = None
        next_t = t0
        while True:
            now = time.perf_counter()
            beat = (now - t0) * bpm / 60.0 - pre_beats
            if beat > length:
                break
            if beat >= 0:
                v = first if beat == 0 else to_norm(crv(beat))
                if last is None or abs(v - last) >= 1.0 / 4000:
                    if tgt["kind"] == "slot":
                        b.set(tgt["key"], v)
                    else:
                        b.send_nowait("da_set_fast", root="selected", object_id=tgt["object_id"], tag=tgt["tag"], value=v)
                    last = v
                    sent += 1
                max_late = max(max_late, now - next_t)
            next_t += frame
            sl = next_t - time.perf_counter()
            if sl > 0:
                time.sleep(sl)
        # land exactly on the final value, then stop writing
        endv = to_norm(crv(length))
        if tgt["kind"] == "slot":
            b.set(tgt["key"], endv)
        else:
            b.send_nowait("da_set_fast", root="selected", object_id=tgt["object_id"], tag=tgt["tag"], value=endv)
        b.command("Automation", "Punch Out of Latch Automation")
        time.sleep(0.05)
    finally:
        b.set("transport.stop", 1.0)
        time.sleep(0.05)
        b.set("transport.stop", 0.0)
        b.set_and_wait(f"{pre}.awrite", 0.0)   # esperar a que Cubase lo confirme: así la pista queda en Read de verdad
        b.set_and_wait(f"{pre}.aread", 1.0)
        if restore_touch_mode:
            b.command("Automation", "Automation Mode - Touch")
    out = {"track": name, "target": tgt.get("label", target), "start_bar": start_bar, "bars": bars,
           "values_sent": sent, "max_late_ms": round(max_late * 1000, 1), "tempo": bpm,
           "preview": preview[:: max(1, len(preview) // 12)],
           "note": "Track left in Read mode. Undo with project_action('undo') or clear_automation."}
    if tgt.get("scale"):
        out["unit"] = tgt["scale"].unit
    if warnings:
        out["warnings"] = warnings
    return out


@tool
def clear_automation(track: TrackRef, confirm: bool = False) -> Dict[str, Any]:
    """Delete ALL automation of a track (destructive: needs confirm=True)."""
    if not confirm:
        return {"error": "destructive: call again with confirm=True"}
    b = bridge()
    sel = _select(b, track)
    b.command("Automation", "Delete Automation of Selected Tracks")
    return {"cleared": sel["name"]}


@tool
def set_automation_mode(mode: str = "touch") -> Dict[str, Any]:
    """Global automation mode: touch | latch (Auto-Latch) | cross_over | trim."""
    cmds = {"touch": "Automation Mode - Touch", "latch": "Automation Mode - Auto-Latch",
            "auto_latch": "Automation Mode - Auto-Latch", "cross_over": "Automation Mode - Cross-Over",
            "trim": "Automation Mode - Trim"}
    if mode not in cmds:
        raise ValueError(f"mode must be one of {', '.join(cmds)}")
    bridge().command("Automation", cmds[mode])
    return {"mode": mode}


# ============================================================ end-to-end producer

GENRE_PRESETS: Dict[str, Dict[str, Any]] = {
    "pop":       {"tempo": 112, "drums": "pop", "bass": "root_fifth", "chords": "pop", "prog_major": ["I", "V", "vi", "IV"], "prog_minor": ["i", "VI", "III", "VII"]},
    "house":     {"tempo": 124, "drums": "house", "bass": "octave", "chords": "offbeat", "prog_major": ["vi", "IV", "I", "V"], "prog_minor": ["i", "VII", "VI", "VII"]},
    "techno":    {"tempo": 130, "drums": "techno", "bass": "eighths", "chords": "offbeat", "prog_major": ["I", "bVII", "I", "bVII"], "prog_minor": ["i", "i", "VI", "VII"]},
    "trap":      {"tempo": 140, "drums": "trap", "bass": "root", "chords": "sustain", "prog_major": ["vi", "IV", "I", "V"], "prog_minor": ["i", "VI", "VII", "v"]},
    "hiphop":    {"tempo": 90, "drums": "boom_bap", "bass": "syncopated", "chords": "sustain", "prog_major": ["ii7", "V7", "Imaj7", "vi7"], "prog_minor": ["i7", "iv7", "VI", "v7"]},
    "lofi":      {"tempo": 82, "drums": "boom_bap", "bass": "walking", "chords": "charleston", "prog_major": ["ii7", "V7", "Imaj7", "vi7"], "prog_minor": ["i7", "iv7", "VII", "III"]},
    "rock":      {"tempo": 120, "drums": "rock", "bass": "eighths", "chords": "eighths", "prog_major": ["I", "IV", "V", "IV"], "prog_minor": ["i", "VII", "VI", "VII"]},
    "reggaeton": {"tempo": 95, "drums": "reggaeton", "bass": "syncopated", "chords": "offbeat", "prog_major": ["vi", "IV", "I", "V"], "prog_minor": ["i", "VI", "III", "VII"]},
    "funk":      {"tempo": 105, "drums": "funk", "bass": "syncopated", "chords": "offbeat", "prog_major": ["I7", "IV7", "I7", "V7"], "prog_minor": ["i7", "iv7", "i7", "v7"]},
    "dnb":       {"tempo": 174, "drums": "dnb", "bass": "root", "chords": "sustain", "prog_major": ["vi", "IV", "I", "V"], "prog_minor": ["i", "VI", "III", "VII"]},
    "disco":     {"tempo": 118, "drums": "disco", "bass": "octave", "chords": "offbeat", "prog_major": ["ii7", "V7", "Imaj7", "vi7"], "prog_minor": ["i7", "iv7", "VII", "III"]},
    "afrobeat":  {"tempo": 108, "drums": "afrobeat", "bass": "syncopated", "chords": "offbeat", "prog_major": ["I", "IV", "vi", "V"], "prog_minor": ["i", "iv", "VII", "III"]},
}
DEFAULT_INSTRUMENTS = {"drums": "Groove Agent", "bass": "Retrologue", "chords": "HALion Sonic", "melody": "Retrologue"}


def produce_song(genre: str = "pop", key: str = "A minor", bars: int = 8, tempo: Optional[float] = None,
                 progression: Optional[List[str]] = None, parts: Optional[List[str]] = None,
                 tracks: Optional[Dict[str, TrackRef]] = None, instruments: Optional[Dict[str, str]] = None,
                 create_tracks: bool = True, start_bar: float = 1.0, speed: float = 2.0, seed: Optional[int] = None,
                 listen_after: bool = True) -> Dict[str, Any]:
    g = genre.lower()
    if g not in GENRE_PRESETS:
        raise ValueError(f"genre must be one of {', '.join(GENRE_PRESETS)}")
    P = GENRE_PRESETS[g]
    b = bridge()
    parts = parts or ["drums", "bass", "chords", "melody"]
    minor = "min" in key.lower() or key.strip().endswith("m")
    prog = progression or (P["prog_minor"] if minor else P["prog_major"])
    bpm = float(tempo or P["tempo"])
    log: Dict[str, Any] = {"genre": g, "key": key, "tempo": bpm, "progression": prog, "steps": []}
    set_tempo.__wrapped__(bpm)
    reps = max(1, int(bars * 4 / (4 * len(prog))))
    full = list(prog) * reps
    notes = {
        "drums": M.drum_pattern(P["drums"], bars, fill=True, seed=seed),
        "bass": M.bassline(full, key, 4.0, P["bass"], 2, 100, seed),
        "chords": M.chord_progression(full, key, 4.0, 4, 85, "voice_lead", P["chords"]),
        "melody": M.melody(key, bars, 5, 0.6, full, 4.0, "arch", 95, seed),
    }
    if g in ("lofi", "hiphop"):
        notes["drums"] = M.drum_pattern(P["drums"], bars, swing=0.25, humanize=0.3, fill=True, seed=seed)
        notes["chords"] = M.strum(notes["chords"], 0.03, "down")
    target_tracks: Dict[str, Any] = dict(tracks or {})
    inst = {**DEFAULT_INSTRUMENTS, **(instruments or {})}
    for part in parts:
        if part in target_tracks:
            continue
        if not create_tracks:
            raise ValueError(f"no track given for part '{part}' (set tracks or create_tracks=True)")
        try:
            r = create_instrument_track.__wrapped__(inst.get(part, "HALion Sonic"))
            target_tracks[part] = r.get("new_track")
            log["steps"].append({"created": part, "track": r.get("new_track"), "instrument": r.get("loaded")})
        except Exception as e:  # pre-Cubase-15 or dialog cancelled
            log["steps"].append({"created": part, "error": str(e)})
    exp = export_midi_file.__wrapped__({k.capitalize(): v for k, v in notes.items() if k in parts},
                                       f"{g}_{key.replace(' ', '_')}.mid", bpm)
    log["midi_file"] = exp.get("path") if isinstance(exp, dict) else exp
    for part in parts:
        trk = target_tracks.get(part)
        if not trk:
            continue
        r = record_notes_to_track.__wrapped__(trk, notes[part], start_bar, speed)
        log["steps"].append({"recorded": part, "track": trk, "notes": r.get("recorded_notes") if isinstance(r, dict) else r})
    set_loop_range.__wrapped__(start_bar, start_bar + bars)
    if listen_after:
        try:
            rep = listen_to_cubase.__wrapped__(start_bar=start_bar, bars=min(bars, 8))
            from . import genres as G
            gp = g if g in G.PROFILES else "streaming"
            log["listen"] = {k: rep.get(k) for k in ("loudness", "key", "suggestions")}
            if "loudness" in rep:
                full_rep = rep if "spectrum" in rep else {**rep}
                log["genre_check"] = G.check(full_rep, gp)
        except Exception as e:
            log["listen"] = {"skipped": str(e)}
    log["next"] = ("Balance with set_track_volume / auto_mix_pass, add FX with load_effect, automation with "
                   "write_automation, then project_action('save').")
    return log


produce_song.__doc__ = (
    "Produce a song idea end-to-end in Cubase: set tempo for the genre, (optionally) create instrument tracks and "
    "load instruments by name (Cubase 15+), generate drums / bass / chords / melody for the key, record each part "
    "into its track (faster than real time), set the loop and finally LISTEN and check the mix against the genre "
    "profile. genre: " + ", ".join(GENRE_PRESETS) + ". Use `tracks` to record into existing tracks instead, e.g. "
    '{"drums": "Drums", "bass": "Bass"}. `instruments` overrides plug-ins per part '
    "(default Groove Agent / Retrologue / HALion Sonic).")
produce_song = tool(produce_song)


# ============================================================ resources & prompts

@mcp.resource("neocp://commands")
def resource_commands() -> str:
    """Full catalog of Cubase key commands (category/command/label)."""
    return json.dumps(commands(), ensure_ascii=False)


@mcp.resource("neocp://drum-map")
def resource_drum_map() -> str:
    """General MIDI drum map used by the generators."""
    return json.dumps(M.DRUMS)


@mcp.prompt()
def produce_track(idea: str = "a melancholic synthwave groove at 100 BPM") -> str:
    """Guide Claude through producing an idea in Cubase."""
    return (f"Produce this in Cubase: {idea}.\n"
            "1. get_session_info to inspect the project.\n"
            "2. set_tempo, then create_track (midi/instrument) for drums, bass, chords, lead; load instruments "
            "with load_plugin (Cubase 15) or ask me to pick them.\n"
            "3. generate_* tools for parts, then record_notes_to_track for each (speed=2 is fine).\n"
            "4. Balance with set_track_volume / set_track_pan, add EQ with set_eq_band, sends with set_send.\n"
            "5. listen_to_cubase (or listen_to_meters if no loopback device) to HEAR the result: fix level, EQ and "
            "balance problems it reports, listen again, then project_action('save').")


@mcp.prompt()
def mix_check(genre: str = "pop") -> str:
    """Listen to the project and fix the mix for a genre."""
    return (f"Check and improve my mix for {genre}:\n"
            "1. run_selftest if anything fails; get_session_info.\n"
            "2. listen_to_cubase over the chorus (ask me the bars if unknown, or analyze_song_structure first).\n"
            f"3. check_mix_against_genre('{genre}') and show_spectrogram; explain the 3 biggest problems.\n"
            "4. Fix them step by step (gain_stage_tracks, fix_resonances, set_eq_band, set_send, match_loudness), "
            "listening again after each change, and report before/after numbers.")


@mcp.prompt()
def transcribe_reference(path: str = "~/Music/reference.wav") -> str:
    """Turn a reference song into MIDI parts in Cubase."""
    return (f"Transcribe {path}: analyze_audio_file for key/tempo, analyze_song_structure, then transcribe_drums "
            "(drums) and transcribe_polyphonic (bass/chords/melody). Ask me which tracks to record into, set the "
            "project tempo to the detected one and record the parts with record_notes_to_track.")


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "doctor":  # `neocp doctor`: diagnosis in the console, no server
        from .doctor import main as doctor_main
        raise SystemExit(doctor_main(sys.argv[2:]))
    mcp.run()


if __name__ == "__main__":
    main()
