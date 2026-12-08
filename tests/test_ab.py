"""A/B comparison: session logic, local panel, tools against the mock Cubase."""
import json
import urllib.error
import urllib.request

import pytest

from neocp import ab as AB
from neocp import journal as JR
from neocp import server as S


def call(fn, *a, **kw):
    return json.loads(fn(*a, **kw))


def _params():
    return [{"root": "mixconsole", "object_id": 7, "tag": 4300, "label": "Vocal / Gain",
             "a": {"value": 0.5, "display": "0.0 dB"}, "b": {"value": 0.6, "display": "12.0 dB"}}]


def test_session_switch_and_decide():
    applied = []
    s = AB.ABSession("prueba", _params(), lambda p, side: applied.append(side))
    assert s.side == "A" and applied == []  # starts from the original state, writes nothing
    s.switch("B")
    s.toggle()
    assert applied == ["B", "A"] and s.switches == 2
    s.switch("A")  # already there: nothing written
    assert applied == ["B", "A"]
    assert s.decide("A") == "A" and applied[-1] == "A"
    with pytest.raises(ValueError):
        s.switch("B")


def test_blind_mode_hides_until_decided():
    s = AB.ABSession("ciego", _params(), lambda p, side: None, blind=True)
    pub = s.public()
    assert pub["side"] in ("1", "2") and pub["changes"] == []
    one_is = s.blind_map["1"]
    s.decide("1")
    pub = s.public()
    assert pub["decision"] == one_is and pub["blind_reveal"]["1"] == one_is and pub["changes"]


def test_panel_http():
    holder = {"s": AB.ABSession("panel", _params(), lambda p, side: None)}
    panel = AB.Panel(lambda: holder["s"])
    try:
        page = urllib.request.urlopen(panel.url).read().decode()
        assert "Me quedo con" in page
        st = json.loads(urllib.request.urlopen(panel.url + "state").read())
        assert st["side"] == "A"
        req = urllib.request.Request(panel.url + "switch?side=B", method="POST")
        assert json.loads(urllib.request.urlopen(req).read())["side"] == "B"
        req = urllib.request.Request(panel.url + "toggle", method="POST")
        assert json.loads(urllib.request.urlopen(req).read())["side"] == "A"
        bad = f"http://127.0.0.1:{panel.port}/wrong-token/state"
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(bad)
        req = urllib.request.Request(panel.url + "decide?keep=B", method="POST")
        assert json.loads(urllib.request.urlopen(req).read())["decision"] == "B"
    finally:
        panel.close()


@pytest.fixture
def abb(mock_bridge, tmp_path, monkeypatch):
    monkeypatch.setenv("NEOCP_EXPORT_DIR", str(tmp_path))
    mock_bridge.journal = JR.Journal(tmp_path / "journal")
    S._ab["session"] = None
    yield mock_bridge
    S._ab["session"] = None
    mock_bridge.journal = None


def _gain():
    return next(p for p in call(S.get_object_parameters, 7, root="mixconsole")["params"] if p["tag"] == 4300)["value"]


def test_ab_tools_keep_b_then_undo(abb):
    call(S.set_object_parameter, 7, 4300, 0.5, root="mixconsole")
    r = call(S.ab_prepare, [{"object": "Vocal/Blue Cat Gain", "tag": 4300, "value": 0.7}], level_match=False,
             open_panel=False, mode="live")
    # live starts from A: Cubase still holds the original value until B is chosen (read back from Cubase)
    assert r["side"] == "A" and r["panel"].startswith("http://127.0.0.1:") and _gain() == pytest.approx(0.5, abs=1e-3)
    call(S.ab_switch, "B")
    assert _gain() == pytest.approx(0.7, abs=1e-3)
    call(S.ab_switch, "A")
    assert _gain() == pytest.approx(0.5, abs=1e-3)
    steps_before = len(call(S.journal_history, limit=50)["steps"])
    call(S.ab_switch, "B")
    assert len(call(S.journal_history, limit=50)["steps"]) == steps_before  # switching is not journaled
    done = call(S.ab_finish, keep="B")
    assert done["kept"] == "B" and _gain() == pytest.approx(0.7, abs=1e-3)
    h = call(S.journal_history)["steps"][0]
    assert h["tool"] == "ab_finish" and "Gain" in h["changes"][0]
    call(S.undo)
    assert _gain() == pytest.approx(0.5, abs=1e-3)


def test_ab_keep_a_restores(abb):
    call(S.set_object_parameter, 7, 4300, 0.5, root="mixconsole")
    call(S.ab_prepare, [{"object": 7, "tag": 4300, "value": 0.8}], level_match=False, open_panel=False, mode="live")
    assert call(S.ab_finish, keep="A")["kept"] == "A"
    assert _gain() == pytest.approx(0.5, abs=1e-3)
    assert call(S.ab_status) == {"open": False}


def test_ab_one_comparison_at_a_time(abb):
    call(S.ab_prepare, [{"object": 7, "tag": 4300, "value": 0.6}], level_match=False, open_panel=False, mode="live")
    assert "open comparison" in call(S.ab_prepare, [{"object": 7, "tag": 4300, "value": 0.7}], level_match=False,
                                       open_panel=False)["error"]
    S._ab["session"].decide("A")  # decided in the panel
    st = call(S.ab_status)
    assert st["open"] is False and st["decided"]["kept"] == "A"


def test_ab_level_match_compensates_with_fader(abb, monkeypatch):
    call(S.set_object_parameter, 7, 4300, 0.5, root="mixconsole")
    loud = {"A": -20.0, "B": -17.0}  # B is 3 dB louder
    monkeypatch.setattr(S, "_ab_measure", lambda b, apply, params, side, start, sec, dev: loud[side])
    r = call(S.ab_prepare, [{"object": "Vocal/Blue Cat Gain", "tag": 4300, "value": 0.7}], open_panel=False,
             mode="live")
    assert r["level"]["B_minus_A_db"] == 3.0 and "compensado" in r["level"]["note"]
    fader = next(c for c in r["changes"] if "igualación" in c["parameter"])
    assert float(fader["A"].split()[0]) - float(fader["B"].split()[0]) == pytest.approx(3.0, abs=0.2)
    call(S.ab_switch, "A")
    vol = next(p for p in call(S.get_object_parameters, 9, root="mixconsole")["params"] if p["tag"] == 1025)
    assert float(vol["display"]) == pytest.approx(float(fader["A"].split()[0]), abs=0.05)
    call(S.ab_finish, keep="A")


def _tone(level, sr=48000, seconds=3.0):
    import numpy as np
    t = np.arange(int(sr * seconds)) / sr
    x = level * np.sin(2 * np.pi * 440 * t)
    return np.stack([x, x], axis=1).astype("float32"), sr


def test_ab_audio_mode_records_clips_and_matches_in_the_player(abb, monkeypatch):
    call(S.set_object_parameter, 7, 4300, 0.5, root="mixconsole")
    recorded = []

    def fake_record(b, apply, params, side, start, sec, dev):
        apply(params, side)
        recorded.append((side, _gain()))
        return _tone(0.1 if side == "A" else 0.2)  # B is ~6 dB louder

    monkeypatch.setattr(S, "_ab_record", fake_record)
    r = call(S.ab_prepare, [{"object": "Vocal/Blue Cat Gain", "tag": 4300, "value": 0.7}], open_panel=False)
    assert r["mode"] == "audio" and not r.get("warnings"), r
    assert recorded[0][0] == "A" and recorded[0][1] == pytest.approx(0.5, abs=1e-3)
    assert recorded[1][0] == "B" and recorded[1][1] == pytest.approx(0.7, abs=1e-3)
    assert _gain() == pytest.approx(0.5, abs=1e-3)  # Cubase is left as it was until the decision
    assert r["level"]["B_minus_A_db"] == pytest.approx(6.0, abs=0.1)
    assert r["clip_gain_db"]["B"] == pytest.approx(-6.0, abs=0.1) and r["clip_gain_db"]["A"] == 0.0
    clip = urllib.request.urlopen(r["panel"] + "clip/B").read()
    assert clip[:4] == b"RIFF" and len(clip) > 100000
    import os
    assert set(r["files"]) == {"A", "B"} and all(os.path.isfile(f) for f in r["files"].values())  # also saved as .wav
    assert open(r["files"]["B"], "rb").read() == clip
    call(S.ab_switch, "B")
    assert _gain() == pytest.approx(0.5, abs=1e-3)  # switching plays the clips, it does not touch Cubase
    call(S.ab_finish, keep="B")
    assert _gain() == pytest.approx(0.7, abs=1e-3)  # the decision is applied
    call(S.undo)
    assert _gain() == pytest.approx(0.5, abs=1e-3)


def test_ab_audio_blind_clip_names(abb, monkeypatch):
    monkeypatch.setattr(S, "_ab_record", lambda b, apply, params, side, start, sec, dev: _tone(0.1))
    r = call(S.ab_prepare, [{"object": 7, "tag": 4300, "value": 0.6}], open_panel=False, blind=True)
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(r["panel"] + "clip/B")  # the URL must not reveal which one is the change
    assert urllib.request.urlopen(r["panel"] + "clip/1").read()[:4] == b"RIFF"
    assert set(r["clip_gain_db"]) == {"1", "2"}
    assert set(r["files"]) == {"1", "2"} and all("A_" not in f and "B_" not in f.split("/")[-1][:2] for f in r["files"].values())
    call(S.ab_finish, keep="A")


def test_ab_refuses_to_record_a_silent_channel(abb, monkeypatch):
    call(S.set_object_parameter, 7, 4300, 0.5, root="mixconsole")
    monkeypatch.setattr(S, "_channel_audible", lambda b, cid: (False, "'Vocal' is not heard: a SOLO is active"))
    monkeypatch.setattr(S, "_ab_record", lambda *a, **k: pytest.fail("must not record"))
    r = call(S.ab_prepare, [{"object": "Vocal/Blue Cat Gain", "tag": 4300, "value": 0.7}], open_panel=False)
    assert "SOLO" in r["error"]
    assert _gain() == pytest.approx(0.5, abs=1e-3)  # Cubase left as it was
    assert call(S.ab_status) == {"open": False}


def test_ab_refuses_to_record_while_the_panel_is_playing(abb, monkeypatch):
    monkeypatch.setattr(S, "_ab_record", lambda b, apply, params, side, start, sec, dev: _tone(0.1))
    r = call(S.ab_prepare, [{"object": 7, "tag": 4300, "value": 0.6}], open_panel=False)
    call(S.ab_finish, keep="A")
    play = urllib.request.Request(r["panel"] + "playing?on=1", method="POST")
    urllib.request.urlopen(play)
    refused = call(S.ab_prepare, [{"object": 7, "tag": 4300, "value": 0.6}], open_panel=False)
    assert "Parar" in refused["error"] and call(S.ab_status) == {"open": False}
    urllib.request.urlopen(urllib.request.Request(r["panel"] + "playing?on=0", method="POST"))
    r2 = call(S.ab_prepare, [{"object": 7, "tag": 4300, "value": 0.6}], open_panel=False)
    assert r2["mode"] == "audio"
    call(S.ab_finish, keep="A")


def test_panel_serves_clips_reliably_under_parallel_polling():
    """clip/A and clip/B 50 times in a row while /state is polled in parallel: 100 % must arrive complete."""
    import threading
    import numpy as np
    holder = {"s": AB.ABSession("clips", _params(), lambda p, side: None)}
    wav = AB.wav_bytes(np.zeros((44100, 2), dtype=np.float32) + 0.1, 44100)
    holder["s"].clips = {"A": wav, "B": wav}
    panel = AB.Panel(lambda: holder["s"])
    stop = threading.Event()
    errs = []

    def poll():
        while not stop.is_set():
            try:
                urllib.request.urlopen(panel.url + "state", timeout=5).read()
            except Exception as e:  # noqa: BLE001
                errs.append(f"state: {e}")

    ts = [threading.Thread(target=poll) for _ in range(3)]
    for t in ts:
        t.start()
    try:
        for _ in range(50):
            for n in ("A", "B"):
                body = urllib.request.urlopen(panel.url + "clip/" + n, timeout=5).read()
                assert body == wav
    finally:
        stop.set()
        for t in ts:
            t.join()
        panel.close()
    assert not errs


def test_panel_page_never_fails_silently():
    page = AB._PAGE
    assert 'id="err"' in page and "showErr" in page
    # `loaded` is set only after both clips are decoded, not at the start of loadClips
    body = page[page.index("function loadClips"):page.index("function hear")]
    assert body.index("loaded=true") > body.index("await getClip")


def _panel_with_clips(size=1_764_044):
    import numpy as np
    holder = {"s": AB.ABSession("clips", _params(), lambda p, side: None)}
    n = size // 4
    rng = np.random.default_rng(1)
    wav = AB.wav_bytes((rng.standard_normal((n, 2)) * 0.1).astype("float32"), 44100)
    holder["s"].clips = {"A": wav, "B": wav[::-1] if False else wav}
    return holder, AB.Panel(lambda: holder["s"]), wav


def test_clip_pieces_reassemble_to_exactly_content_length():
    holder, panel, wav = _panel_with_clips()
    try:
        meta = json.loads(urllib.request.urlopen(panel.url + "clip/A/meta").read())
        assert meta["size"] == len(wav) and meta["parts"] == -(-len(wav) // meta["chunk"])
        got = b"".join(urllib.request.urlopen(f"{panel.url}clip/A/{k}").read() for k in range(meta["parts"]))
        assert got == wav
        assert len(urllib.request.urlopen(panel.url + "clip/B/0").read()) == meta["chunk"]
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(f"{panel.url}clip/A/{meta['parts']}")
    finally:
        panel.close()


def test_whole_clip_size_matches_content_length_serial_and_parallel():
    import threading
    holder, panel, wav = _panel_with_clips()
    bad = []

    def get(n):
        try:
            r = urllib.request.urlopen(panel.url + "clip/" + n, timeout=10)
            body = r.read()
            if len(body) != int(r.headers["Content-Length"]) or body != wav:
                bad.append(n)
        except Exception as e:  # noqa: BLE001
            bad.append(str(e))

    try:
        for i in range(30):
            get("AB"[i % 2])
        ts = [threading.Thread(target=get, args=("AB"[i % 2],)) for i in range(30)]
        [t.start() for t in ts]
        [t.join() for t in ts]
    finally:
        panel.close()
    assert bad == []


def test_panel_page_downloads_in_timed_checked_pieces():
    page = AB._PAGE
    for needle in ("AbortController", "5000", "intento", "Cargando audio", "recibidos", "/meta"):
        assert needle in page, needle
