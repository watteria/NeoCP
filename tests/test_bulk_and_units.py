"""Bulk DirectAccess reads, name addressing, insert chains, write warnings, real units, request queue."""
import json
import time

import pytest

from neocp import server as S
from neocp.bridge import CubaseBridge, CubaseError, CubaseTimeout
from neocp.link import Link


def call(fn, *a, **kw):
    return json.loads(fn(*a, **kw))


# ---------------------------------------------------------------- bulk read
def test_bulk_read_one_parameter_of_all_channels(mock_bridge):
    r = call(S.get_param_all_channels, parameter="thresh")
    names = {row["name"]: row for row in r["rows"]}
    assert {"Compressor", "EQ", "Inserts"} <= set(names)
    assert names["Compressor"]["values"]["Threshold"].startswith("50.0")
    assert names["EQ"]["values"] == {}
    assert r["requests"] == 1  # one request for every channel


def test_bulk_read_by_tag_with_type_filter(mock_bridge):
    r = call(S.get_param_all_channels, tags=[10, 11], types=["InsertSlot"], full=True)
    assert [row["name"] for row in r["rows"]] == ["Compressor"]
    vals = r["rows"][0]["values"]
    assert vals["Ratio"]["value"] == 0.25 and vals["Threshold"]["tag"] == 10


def test_bulk_read_needs_a_parameter(mock_bridge):
    assert "error" in call(S.get_param_all_channels)


# ---------------------------------------------------------------- chain
def test_get_chain_in_one_call(mock_bridge):
    r = call(S.get_chain, 1)
    assert r["container"]["how"] == "name" and r["container"]["title"] == "Inserts"
    plugins = {p["plugin"]: p for p in r["plugins"]}
    assert set(plugins) == {"FabFilter Pro-Q 3", "Blue Cat Gain"}
    proq = plugins["FabFilter Pro-Q 3"]
    assert proq["bypassed"] is False
    assert proq["params"]["Band 1 Gain"].startswith("0.0")
    assert r["empty_slots"] == [2]


def test_chain_bypass_state(mock_bridge):
    obj = call(S.get_chain, 1)["plugins"][0]["object_id"]
    call(S.set_object_parameter, obj, 10004202, value=1.0, root="mixconsole")
    again = call(S.get_chain, 1)["plugins"][0]
    assert again["bypassed"] is True


# ---------------------------------------------------------------- names instead of ids
def test_address_by_name_and_uid(mock_bridge):
    by_name = call(S.get_object_parameters, "Compressor")
    assert by_name["params"][0]["title"] == "Threshold"
    assert by_name["resolved"]["object_id"] == 2
    by_uid = call(S.get_object_parameters, "uid:u2")
    assert by_uid["resolved"]["channel"] == "Compressor"
    r = call(S.set_object_parameter, "Compressor", 10, value=0.3)
    assert r["value"] == 0.3


def test_unknown_name_lists_candidates(mock_bridge):
    r = call(S.get_object_parameters, "Nope")
    assert "error" in r and "Compressor" in r["error"]


def test_name_resolution_survives_renumbering(mock_bridge):
    from neocp import refs
    refs.channel_index(mock_bridge)
    # simulate Cubase renumbering: the cached id now points at another object
    mock_bridge.object_cache["mixconsole"]["rows"][0]["id"] = 3
    again = call(S.get_object_parameters, "Compressor")
    assert again["resolved"]["object_id"] == 2  # detected as stale, list rebuilt


def test_ref_plugin_path(mock_bridge):
    r = call(S.get_object_parameters, "Vocal/Blue Cat Gain")
    assert r["resolved"] == {"channel": "Vocal", "plugin": "Blue Cat Gain", "slot": 1, "slot_object_id": 7,
                             "channel_id": 9, "root": "mixconsole", "object_id": 7}
    assert [p["title"] for p in r["params"]] == ["Gain", "Bypass"]  # sorted by tag (4300 < 10004202)
    r = call(S.set_object_parameter_units, "Vocal/pro-q", 4204, -4, "dB")  # case-insensitive, substring
    assert r["method"] == "table" and r["resolved"]["plugin"] == "FabFilter Pro-Q 3"
    assert "error" in call(S.get_object_parameters, "Vocal/Nonexistent")


# ---------------------------------------------------------------- write warnings
def test_clamped_write_warns(mock_bridge):
    # Blue Cat Gain clamps at 0.1 (like -48 dB); asking for 0.0 must not pass silently
    r = call(S.set_object_parameter, 7, 4300, value=0.0)
    assert r["warnings"] and "did not stick" in r["warnings"][0]


def test_good_write_has_no_warning(mock_bridge):
    r = call(S.set_object_parameter, 7, 4300, value=0.5)
    assert "warnings" not in r


def test_display_write_mismatch_warns(mock_bridge):
    r = call(S.set_object_parameter, 7, 4300, display="-90 dB")
    assert "warnings" in r


# ---------------------------------------------------------------- real units
def test_units_table_blue_cat(mock_bridge):
    r = call(S.set_object_parameter_units, 7, 4300, -2, "dB")
    assert r["method"] == "table" and abs(r["deviation"]) < 0.15
    assert r["display"].startswith("-2.0")


def test_units_table_proq_gain_and_frequency(mock_bridge):
    g = call(S.set_object_parameter_units, 6, 4204, -3.5, "dB")
    assert g["method"] == "table" and g["display"].startswith("-3.5")
    f = call(S.set_object_parameter_units, 6, 4203, 1, "kHz")
    assert f["method"] == "table" and f["display"].split()[0] in ("1000", "1001", "999")


def test_units_out_of_range_warns_and_restores(mock_bridge):
    r = call(S.set_object_parameter_units, 7, 4300, -90, "dB")
    assert r["method"] == "none"
    assert any("outside the range" in w for w in r["warnings"])
    assert r.get("restored_original") is True


def test_units_search_fallback(mock_bridge):
    # 'Compressor/Threshold' is not in the table and the mock has no plain conversion -> search on the display
    r = call(S.set_object_parameter_units, 2, 10, 30, "dB")
    assert r["method"] == "search", r
    assert abs(r["deviation"]) <= 0.2


def test_units_unknown_unit(mock_bridge):
    assert "error" in call(S.set_object_parameter_units, 7, 4300, 1, "furlongs")


def test_scale_tables():
    from neocp import scales as SC
    assert SC.proq_band_tag(4204) == (1, "gain") and SC.proq_band_tag(4217) == (2, "gain")
    assert SC.proq_band_tag(4201 + 13 * 24) is None
    assert SC.canonical_unit(2, "kHz") == (2000.0, "hz")
    assert SC.canonical_unit(1.5, "s") == (1500.0, "ms")
    g = SC.find_scale("FabFilter Pro-Q 3", "whatever", 4204)  # recognised by tag
    assert g and abs(g.from_norm(g.to_norm(-2.0)) + 2.0) < 1e-9


# ---------------------------------------------------------------- health, queue, retries
class SilentLink(Link):
    def __init__(self):
        super().__init__()
        self.sent = 0

    def send_sysex(self, data):
        self.sent += 1

    def send_cc(self, *a):
        pass


def test_read_requests_retry_then_breaker(monkeypatch):
    monkeypatch.setattr("neocp.bridge.BREAKER_COOLDOWN_S", 5.0)
    b = CubaseBridge(SilentLink())
    with pytest.raises(CubaseTimeout):
        b.request("dump", timeout=0.05)
    assert b.link.sent == 2 and b.retries_done == 1  # read op: tried twice
    assert b.consecutive_timeouts == 2
    with pytest.raises(CubaseTimeout):
        b.request("dump", timeout=0.05)
    # breaker is open now: new requests fail at once instead of piling onto a hung Cubase
    sent = b.link.sent
    t0 = time.time()
    with pytest.raises(CubaseError, match="paused"):
        b.request("dump", timeout=5)
    assert time.time() - t0 < 0.5 and b.link.sent == sent
    h = b.health(probe=True, timeout=0.05)
    assert h["status"] == "not_responding" and h["breaker_open"] and "advice" in h


def test_write_requests_are_not_retried():
    b = CubaseBridge(SilentLink())
    with pytest.raises(CubaseTimeout):
        b.request("da_set", timeout=0.05, object_id=1, tag=1, value=0.5)
    assert b.link.sent == 1 and b.retries_done == 0


def test_bridge_health_tool(mock_bridge):
    r = call(S.bridge_health)
    assert r["status"] in ("ok", "slow") and r["consecutive_timeouts"] == 0
    assert r["queue"]["max_inflight"] >= 1


def test_transport_state_checks_playing(mock_bridge):
    r = call(S.get_transport_state)
    assert r["playing"] is False and "play_flag_was_stale" in r


def test_mixer_overview_pages(mock_bridge):
    r = call(S.mixer_overview)
    assert r["page"] == 0 and len(r["tracks"]) == 3
    allp = call(S.mixer_overview, all_pages=True)
    assert [t["name"] for t in allp["tracks"]] == ["Drums", "Bass", "Keys"] and allp["pages"] == 1


# ---------------------------------------------------------------- whole-song loudness, activity map
SR = 44100


def _fake_recorder(monkeypatch, seconds=3.0, amp=0.1):
    import numpy as np
    from neocp import capture

    class FakeRec:
        device_name = "BlackHole 2ch"

        def __init__(self, *a, **k):
            pass

        def start(self):
            return self

        def stop(self):
            t = np.arange(int(SR * seconds)) / SR
            x = amp * np.sin(2 * np.pi * 440 * t)
            return np.stack([x, x], 1).astype(np.float32), SR

    monkeypatch.setattr(capture, "Recorder", FakeRec)


def test_measure_song_loudness(mock_bridge, monkeypatch, tmp_path):
    monkeypatch.setenv("NEOCP_EXPORT_DIR", str(tmp_path))
    _fake_recorder(monkeypatch, seconds=12.0, amp=0.1)
    r = call(S.measure_song_loudness, start_bar=1, end_bar=1.5, tail_seconds=0.1, timeline_every_s=4)
    assert "error" not in r, r
    # 0.1 amplitude sine on both channels: -20 dB + 3 dB for two channels... = -20.7 LUFS (K-weighting adds ~0.7 dB at 440 Hz)
    assert -21.5 < r["loudness"]["integrated_lufs"] < -19.9
    assert abs(r["loudness"]["true_peak_dbtp"] + 20.0) < 0.6
    assert len(r["timeline"]) == 3 and r["timeline"][0]["bar"] == 1.0 and r["timeline"][1]["bar"] > 1.0
    tgt = r["to_target"]
    assert abs(tgt["gain_needed_db"] - (-14.0 - r["loudness"]["integrated_lufs"])) < 0.01
    assert tgt["within_true_peak_ceiling"] is True  # -20 dBTP + 6.7 dB of gain stays well under -1 dBTP
    assert abs(tgt["true_peak_after_gain_dbtp"] - (r["loudness"]["true_peak_dbtp"] + tgt["gain_needed_db"])) < 0.01
    assert r["saved_wav"].endswith(".wav")


def test_measure_song_loudness_true_peak_covers_a_long_file(monkeypatch):
    # the true peak used to be computed on the first 300 s only: a late peak must now be found
    import numpy as np
    from neocp import audio as A
    sr = 8000
    x = np.zeros((sr * 20, 2), np.float32)
    x[-100:, :] = 0.9
    assert abs(A.loudness(x, sr)["sample_peak_dbfs"] - 20 * np.log10(0.9)) < 0.01
    assert A.loudness(x, sr)["true_peak_dbtp"] > -1.0


def test_measure_song_loudness_needs_a_valid_range(mock_bridge, monkeypatch):
    _fake_recorder(monkeypatch)
    assert "error" in call(S.measure_song_loudness, start_bar=5, end_bar=2)
    assert "error" in call(S.measure_song_loudness, start_bar=1, end_bar=500, max_seconds=60)


def test_activity_map_dry_run_and_structure(mock_bridge):
    est = call(S.activity_map, dry_run=True, end_bar=9)
    assert est["passes"] == 1 and est["song_seconds"] == 16.0 and est["estimated_seconds"] > 16
    r = call(S.activity_map, tracks=["Vocal"], end_bar=1.5, resolution_bars=0.25)
    assert r["complete"] is True and r["resolution_bars"] == 0.25
    assert r["tracks"] == [] and "silent" in r  # the mock's channels carry no meter parameters


def test_activity_map_dry_run_touches_nothing(mock_bridge, monkeypatch):
    """The estimate must not move the cursor, the bank or the transport (that is what timed out for 140 s)."""
    seen = []
    real = mock_bridge.request

    def spy(op, *a, **k):
        seen.append(op)
        return real(op, *a, **k)

    monkeypatch.setattr(mock_bridge, "request", spy)
    monkeypatch.setattr(mock_bridge, "move_bank", lambda *a, **k: (_ for _ in ()).throw(AssertionError("bank moved")))
    est = call(S.activity_map, dry_run=True, end_bar=137, start_bar=1)
    assert est["dry_run"] is True and est["chunks"] >= 1 and "time" not in seen and "da_channels" not in seen


def test_activity_map_works_in_chunks_and_resumes(mock_bridge, monkeypatch):
    monkeypatch.setattr(S, "_ACTIVITY_MIN_CHUNK", 1.0)
    first = call(S.activity_map, end_bar=3, chunk_s=1.0, resolution_bars=0.5)
    assert first["complete"] is False and first["next_start_bar"] > 1
    done = first
    for _ in range(10):
        if done["complete"]:
            break
        done = call(S.activity_map, resume=True, chunk_s=1.0)  # no other arguments: the stored run is continued
    assert done["complete"] is True and done["done_until_bar"] == 3 and not S._activity_partial


def test_bar_ranges_helper():
    assert S._bar_ranges([1, 2, 3, 7, 8, 20]) == "1-3, 7-8, 20"
    assert S._bar_ranges([]) == ""
    assert S._bar_ranges([1.0, 1.5, 2.0, 5.0]) == "1-2, 5"
    assert S._bar_from_position("137.1.1.0") == 137.0 and S._bar_from_position("9.3.1.0") == 9.5
    assert S._bar_from_position("00:01:00") is None


def test_health_explains_connected_false_before_the_handshake(mock_bridge):
    mock_bridge.connected = False  # a freshly started server: no handshake yet, but Cubase answers the ping
    h = mock_bridge.health(probe=True)
    assert h["status"] == "ok" and h["connected"] is False and h["handshake_done"] is False
    assert h["state"] == "needs_handshake" and "handshake" in h["advice"]
    mock_bridge.connected = True
    assert mock_bridge.health(probe=True)["state"] == "ready"


def test_discrete_switch_display_that_matches_nothing_warns():
    from neocp import server as SV
    # Cubase echoed "Out" after being asked for "In": nothing was written
    assert "Cubase shows 'Out'" in SV._write_gap({"value": 0.0, "display": "Out "}, None, "In", False)
    assert SV._write_gap({"value": 1.0, "display": "In"}, None, "in", False) is None
    assert SV._write_gap({"value": 1.0, "display": "Activo"}, None, "Activ.", False) is None  # 'Activ.' vs 'Activo'
    assert SV._write_gap({"value": 0.5, "display": "-3.0"}, None, "-3", False) is None  # numbers still use the numeric path
