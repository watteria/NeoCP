"""Leer, analizar, editar y humanizar MIDI (vía .mid) y enrutado MIDI de pistas."""
import json
import random

import pytest

from neocp import midiedit as ME
from neocp import server as S
from neocp.bridge import CubaseBridge, CubaseError

PPQ = 480


def _rhodes():
    notes = []
    for bar, ch in enumerate([[57, 60, 64, 67], [50, 57, 60, 65], [55, 59, 62, 65], [48, 55, 59, 64]]):
        for beat in (0, 2):
            for p in ch:
                notes.append({"pitch": p, "start_tick": (bar * 4 + beat) * PPQ, "duration_ticks": 2 * PPQ - 10,
                              "velocity": 90, "channel": 3})
    return {"name": "RHODES", "channel": 3, "notes": notes, "controllers": [], "pitchbend": [], "aftertouch": []}


def _sax():
    notes, pos = [], 0
    for i in range(16):
        d = PPQ if i % 4 else 2 * PPQ
        notes.append({"pitch": 62 + (i * 3) % 9, "start_tick": pos, "duration_ticks": d - 20, "velocity": 95, "channel": 1})
        pos += d + (PPQ if i == 7 else 0)
    return {"name": "SAXO", "channel": 1, "notes": notes, "controllers": [], "pitchbend": [], "aftertouch": []}


@pytest.fixture
def mid_file(tmp_path, monkeypatch):
    monkeypatch.setenv("NEOCP_EXPORT_DIR", str(tmp_path))
    pytest.importorskip("mido")
    p = tmp_path / "midi" / "proyecto.mid"
    ME.write_smf(str(p), [_rhodes(), _sax()], PPQ, [(0, 100.0), (8 * PPQ, 150.0)], [(0, 4, 4)])
    return p


def test_roundtrip_and_timemap(mid_file):
    smf = ME.read_smf(str(mid_file))
    tm = smf["_timemap"]
    assert smf["ppq"] == PPQ and [t["name"] for t in smf["tracks"]] == ["RHODES", "SAXO"]
    assert tm.bar_beat(9 * PPQ) == (3, 2.0)
    assert tm.tick_of_bar(3) == 8 * PPQ
    assert tm.seconds(12 * PPQ) == pytest.approx(6.4)  # 8 beats a 100 bpm + 4 a 150 bpm
    t = ME.pick_track(smf, "rhodes")
    assert len(t["notes"]) == 32 and t["channels"] == [3]
    assert ME.pick_track(smf, smf["tracks"][1]["index"])["name"] == "SAXO"
    with pytest.raises(ValueError):
        ME.pick_track(smf, "trompeta")


def test_filter_and_analyze(mid_file):
    smf = ME.read_smf(str(mid_file))
    tm = smf["_timemap"]
    t = ME.pick_track(smf, "RHODES")
    part = ME.filter_bars(t, tm, 2, 3)
    assert {tm.bar_beat(n["start_tick"])[0] for n in part["notes"]} == {2, 3}
    a = ME.analyze_track(t, tm)
    assert a["notes"] == 32 and a["velocity"]["stdev"] == 0 and a["timing"]["on_grid_pct"] == 100.0
    assert a["overlaps"]["max_polyphony"] == 4


@pytest.mark.parametrize("style,alias", [("rhodes", "keys"), ("Viento metal", "brass"), ("saxo", "sax")])
def test_humanize_is_reproducible_and_valid(mid_file, style, alias):
    smf = ME.read_smf(str(mid_file))
    tm = smf["_timemap"]
    src = ME.pick_track(smf, "RHODES" if alias == "keys" else "SAXO")
    before = json.dumps(src, sort_keys=True)
    a = ME.humanize_track(src, tm, style, 0.7, seed=5)
    b = ME.humanize_track(src, tm, style, 0.7, seed=5)
    c = ME.humanize_track(src, tm, style, 0.7, seed=6)
    assert a["track"] == b["track"] and a["track"]["notes"] != c["track"]["notes"]
    assert json.dumps(src, sort_keys=True) == before  # el original no cambia
    assert a["report"]["style"] == alias
    for n in a["track"]["notes"]:
        assert 1 <= n["velocity"] <= 127 and 0 <= n["pitch"] <= 127 and n["start_tick"] >= 0 and n["duration_ticks"] >= 1
    for cc in a["track"]["controllers"]:
        assert 0 <= cc["value"] <= 127 and cc["tick"] >= 0
    vels = {n["velocity"] for n in a["track"]["notes"]}
    assert len(vels) > 3  # ya no es un valor fijo
    added = a["report"]["controller_events_added"]
    assert (added["cc64"] > 0) if alias == "keys" else (added["cc11"] > 0 and added["cc1"] > 0)


def test_humanize_intensity_zero_changes_little_and_keeps_cc(mid_file):
    smf = ME.read_smf(str(mid_file))
    tm = smf["_timemap"]
    src = ME.pick_track(smf, "RHODES")
    src = {**src, "controllers": [{"tick": 0, "channel": 3, "cc": 64, "value": 127}]}
    r = ME.humanize_track(src, tm, "rhodes", 0.0, seed=1)
    assert r["report"]["max_timing_shift_ticks"] <= 20
    assert [c for c in r["track"]["controllers"] if c["cc"] == 64] == src["controllers"]  # respeta el pedal que ya tenía
    with pytest.raises(ValueError):
        ME.humanize_track(src, tm, "tuba espacial")


def test_edit_ops(mid_file):
    smf = ME.read_smf(str(mid_file))
    tm = smf["_timemap"]
    t = ME.pick_track(smf, "SAXO")
    r = ME.apply_edits(t, tm, [{"op": "velocity", "mode": "curve", "points": [[1, 40], [5, 120]]},
                               {"op": "timing", "ticks": 10},
                               {"op": "length", "mode": "legato", "value": 12},
                               {"op": "cc_curve", "cc": 11, "shape": "ramp", "start": 20, "end": 100, "from_bar": 1, "to_bar": 2}])
    ns = r["track"]["notes"]
    assert ns[0]["velocity"] < ns[-1]["velocity"] and ns[0]["start_tick"] == 10
    assert all(a["start_tick"] + a["duration_ticks"] == b["start_tick"] + 12 for a, b in zip(ns, ns[1:]) if b["start_tick"] > a["start_tick"])
    cc = [c for c in r["track"]["controllers"] if c["cc"] == 11]
    assert cc[0]["value"] == 20 and cc[-1]["value"] >= 90
    with pytest.raises(ValueError):
        ME.apply_edits(t, tm, [{"op": "nada"}])


def test_server_read_and_analyze(mid_file):
    r = json.loads(S.read_midi_part("RHODES", from_bar=1, to_bar=1))
    assert "error" not in r and r["channels"] == [3] and len(r["notes"]) == 8
    assert r["notes"][0]["bar"] == 1 and r["notes"][0]["name"] == "A3" and r["ppq"] == PPQ
    a = json.loads(S.analyze_midi_file(track="SAXO"))
    assert a["tracks"][0]["notes"] == 16
    err = json.loads(S.read_midi_part("TROMPETA"))
    assert "no track named" in err["error"]


def test_server_without_file_says_how_to_export(tmp_path, monkeypatch):
    monkeypatch.setenv("NEOCP_EXPORT_DIR", str(tmp_path))
    err = json.loads(S.read_midi_part("RHODES"))
    assert "request_midi_export" in err["error"]


def test_humanize_dry_run_writes_new_file_only(mid_file):
    before = mid_file.read_bytes()
    r = json.loads(S.humanize_midi_track("RHODES", style="rhodes", intensity=0.6, seed=3))
    assert r["dry_run"] and r["original_untouched"] and r["report"]["output_notes"] == 32
    out = ME.read_smf(r["file"])
    assert [t["name"] for t in out["tracks"]] == ["RHODES humanizado"]
    assert out["tempos"] == [(0, 100.0), (8 * PPQ, 150.0)]  # conserva el mapa de tempo
    assert mid_file.read_bytes() == before
    cr = json.loads(S.create_midi_track_from_notes(
        [{"pitch": 60, "start_beat": 0, "duration_beats": 1, "velocity": 100}], name="Prueba", tempo=90,
        controllers=[{"cc": 11, "value": 80, "beat": 0}]))
    assert cr["report"]["notes"] == 1 and ME.read_smf(cr["file"])["tracks"][0]["controllers"][0]["cc"] == 11


class FakeCubase(CubaseBridge):
    def __init__(self):
        class _L:
            def __getattr__(self, n):
                return lambda *a, **k: None
        super().__init__(_L())
        self.connected = True
        self.cmds = []
        self.command_ids = {("File", "Export MIDI File"): 1, ("File", "Import MIDI File"): 2}
        self.chan = [{"id": 10, "title": "RHODES", "type": "Synth", "uid": "u1"},
                     {"id": 20, "title": "RHODES 2", "type": "Synth", "uid": "u2"},
                     {"id": 30, "title": "BAIX", "type": "AudioChannel", "uid": "u3"}]
        self.midi = {11: {4006: "3", 4007: "SSL V-MIDI Port 2", 4008: "01. TECLATS - Event Input", 4054: "Canal 3"},
                     21: {4006: "1", 4007: "All MIDI Inputs", 4008: "Retrologue", 4054: "Canal 1"}}

    def ensure(self):
        return None

    def command(self, cat, cmd):
        self.cmds.append((cat, cmd))

    def request(self, op, timeout=None, **p):
        if op == "da_channels":
            return {"channels": self.chan, "more": False}
        if op == "da_nodes":
            return {"nodes": [next(c for c in self.chan if c["id"] == i) if i in (10, 20, 30) else {"id": i, "title": "Canal MIDI", "uid": ""}
                              for i in p["ids"]]}
        if op == "da_tree":
            kid = {10: 11, 20: 21}.get(p["object_id"])
            return {"id": p["object_id"], "kids": [{"id": kid, "title": "Canal MIDI", "type": "MidiChannel"}] if kid else []}
        if op == "da_params":
            return {"params": [{"tag": t, "title": f"t{t}", "display": v, "value": 0.5} for t, v in self.midi[p["object_id"]].items()]}
        if op == "da_get":
            return {"tag": p["tag"], "display": self.midi[p["object_id"]][p["tag"]], "title": f"t{p['tag']}", "value": 0.5}
        if op == "da_set":
            self.midi[p["object_id"]][p["tag"]] = p["display"]
            return {"display": p["display"]}
        raise AssertionError(op)


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    S.set_bridge(None)
    b = FakeCubase()
    S.set_bridge(b)
    yield b
    S.set_bridge(None)


def test_midi_routing_and_copy(fake):
    r = json.loads(S.midi_routing("RHODES"))
    assert r["midi_channel"] == "3" and r["output"].startswith("01. TECLATS") and r["kind"] == "instrument"
    plan = json.loads(S.copy_midi_routing("RHODES", "RHODES 2", dry_run=True))
    assert fake.midi[21][4008] == "Retrologue" and len(plan["plan"]) == 3
    done = json.loads(S.copy_midi_routing("RHODES", "RHODES 2"))
    assert not done["warnings"] and fake.midi[21][4008] == "01. TECLATS - Event Input" and fake.midi[21][4006] == "3"
    assert fake.midi[11][4008] == "01. TECLATS - Event Input"  # el origen no cambia
    err = json.loads(S.midi_routing("BAIX"))
    assert "no MIDI channel" in err["error"]


def test_apply_imports_through_cubase_and_journals(fake, mid_file):
    r = json.loads(S.humanize_midi_track("SAXO", style="saxo", intensity=0.5, dry_run=False))
    assert ("File", "Import MIDI File") in fake.cmds and "next_steps" in r and "copy_midi_routing" in r["routing"]
    assert json.loads(S.request_midi_export())["save_in"].endswith("midi") and ("File", "Export MIDI File") in fake.cmds


def test_undo_explains_imported_tracks():
    b = CubaseBridge.__new__(CubaseBridge)
    with pytest.raises(CubaseError) as ex:
        S._restore_write(b, {"kind": "midi_import", "key": {}, "before": {"value": 0}})
    assert "Edit > Undo" in str(ex.value)


def test_audit_recommends_by_name_and_feel(tmp_path, monkeypatch):
    monkeypatch.setenv("NEOCP_EXPORT_DIR", str(tmp_path))
    pytest.importorskip("mido")
    rnd = random.Random(2)
    human = _rhodes()
    human["name"] = "RHODES"
    for n in human["notes"]:  # tocado a mano: velocity variada, fuera de rejilla, duraciones distintas
        n["velocity"] = rnd.randint(40, 110)
        n["start_tick"] += rnd.randint(-25, 25) + 31
        n["duration_ticks"] = rnd.randint(100, 800)
    robot = _sax()
    robot["name"] = "SAXO TENOR SECCIO"
    drums = _rhodes()
    drums["name"] = "G - PAILAS"
    ME.write_smf(str(tmp_path / "midi" / "a.mid"), [human, robot, drums], PPQ, [(0, 100.0)], [(0, 4, 4)])
    r = json.loads(S.audit_midi_file())
    by = {t["track"]: t for t in r["tracks"]}
    assert by["RHODES"]["family"] == "keys" and by["RHODES"]["recommendation"] == "leave"
    assert by["SAXO TENOR SECCIO"]["family"] == "sax" and by["SAXO TENOR SECCIO"]["recommendation"] in ("humanize", "partial")
    assert "style='sax'" in by["SAXO TENOR SECCIO"]["suggested_call"]
    assert by["G - PAILAS"]["recommendation"] == "leave" and by["G - PAILAS"]["family"] == "drums"
    assert r["summary"]["leave"] == 2
    assert r["tracks"][0]["track"] == "SAXO TENOR SECCIO"  # lo que merece la pena, primero


def test_identify_family():
    f = ME.identify_family
    assert [f(x) for x in ("rodes", "CUERNO FRANCES", "baix", "veu 2", "VIBRAPHONE", "zzz")] == \
        ["keys", "brass", "bass", "voice", "mallets", "unknown"]
