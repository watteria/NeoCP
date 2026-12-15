"""Resolución de pistas por nombre, selección verificada, carga en la pista seleccionada y paneo de todas las pistas."""
import json
import re

import pytest

from neocp import server as S
from neocp.bridge import CubaseBridge, CubaseError


class _Link:
    def __getattr__(self, name):
        return lambda *a, **k: None


class FakeMixer(CubaseBridge):
    """Mezclador de 6 canales en 2 bancos de 3 pistas; el espejo solo ve el banco actual."""

    def __init__(self):
        super().__init__(_Link())
        self.connected = True
        self.info = {"bank_size": 3}
        self.pages = [["BONGOS", "G - BONGOS", "AGOGO "], ["CONGAS", "G - CONGAS 2", "CONGAS 1"]]
        self.pan = {"BONGOS": 0.275, "G - BONGOS": 0.5, "AGOGO ": 0.79, "CONGAS": 0.5, "G - CONGAS 2": 0.5, "CONGAS 1": 0.1}
        self.outputs = {"BONGOS": "G - BONGOS", "AGOGO ": "G - BONGOS", "G - BONGOS": "Stereo Out",
                        "CONGAS": "G - CONGAS 2", "CONGAS 1": "G - CONGAS 2", "G - CONGAS 2": "G - BONGOS"}
        self.sel = None
        self.select_works = True
        self.stale_display = None
        self.moves = 0

    def ensure(self):
        return None

    def _name(self, prefix):
        m = re.fullmatch(r"ch(\d+)", prefix)
        if not m:
            return None
        page = self.pages[self.bank_offset // 3]
        i = int(m.group(1))
        return page[i] if i < len(page) else None

    def channel_title(self, prefix):
        return self.sel if prefix == "sel" else self._name(prefix)

    def move_bank(self, pages):
        self.moves += 1
        moved = min(pages, len(self.pages) - 1)
        self.bank_offset = moved * 3
        return moved

    def step_bank(self):
        if self.bank_offset // 3 + 1 >= len(self.pages):
            return None
        self.bank_offset += 3
        return self.bank_offset

    def select_track(self, index, wait=1.0):
        name = self.pages[index // 3][index % 3]
        if self.select_works:
            self.sel = name
        return name

    def has(self, key):
        return self._name(key.split(".")[0]) is not None

    def get(self, key):
        n = self._name(key.split(".")[0])
        return {"value": self.pan[n], "display": None, "units": None, "title": n, "value_title": None}

    def display(self, key):
        n = self._name(key.split(".")[0])
        return self.stale_display or S._pan_label(self.pan[n])

    def fresh(self, keys):
        return None

    def set_and_wait(self, key, value, timeout=0.6, tol=0.002):
        self.pan[self._name(key.split(".")[0])] = value
        return self.get(key)

    def request(self, op, timeout=None, **p):
        if op == "da_channels":
            allc = [n for pg in self.pages for n in pg]
            return {"channels": [{"id": i, "title": n.strip() if False else n,
                                  "type": "GroupChannel" if n.startswith("G -") else "AudioChannel",
                                  "params": [{"tag": 4102, "display": self.outputs[n]}]} for i, n in enumerate(allc)],
                    "more": False}
        raise AssertionError(op)


@pytest.fixture
def mixer(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    S.set_bridge(None)
    b = FakeMixer()
    S.set_bridge(b)
    yield b
    S.set_bridge(None)


def test_exact_name_beats_a_partial_hit_on_the_current_page(mixer):
    # "BONGOS" is also inside "G - BONGOS" (same page): the exact track must win, not the first partial hit
    assert S._resolve_track(mixer, "bongos") == 0
    assert S._resolve_track(mixer, "G - BONGOS") == 1


def test_trailing_spaces_and_case_do_not_matter(mixer):
    assert S._resolve_track(mixer, "agogo") == 2
    assert S._resolve_track(mixer, "  AGOGO  ") == 2


def test_exact_match_on_another_page_beats_partial_on_this_one(mixer):
    mixer.pages[1][0] = "G"  # exact on page 1
    assert S._resolve_track(mixer, "G") == 3


def test_ambiguous_partial_name_raises_with_candidates(mixer):
    with pytest.raises(CubaseError) as e:
        S._resolve_track(mixer, "conga")
    assert "matches" in str(e.value) and "CONGAS 1" in str(e.value)
    assert mixer.bank_offset == 0  # the bank is back where it was


def test_unique_partial_name_is_accepted(mixer):
    assert S._resolve_track(mixer, "congas 1") == 5
    assert S._resolve_track(mixer, "agog") == 2


def test_unknown_name_raises(mixer):
    with pytest.raises(CubaseError):
        S._resolve_track(mixer, "nope")


def test_select_confirms_the_selection(mixer):
    assert S._select(mixer, "AGOGO")["selected"] == "AGOGO "
    mixer.select_works = False
    mixer.sel = "OTHER"
    with pytest.raises(CubaseError) as e:
        S._select(mixer, "BONGOS")
    assert "did not select" in str(e.value)


def test_set_track_pan_rereads_and_labels(mixer):
    r = json.loads(S.set_track_pan("BONGOS", -0.45))
    assert r["label"] == "L45" and r["value_source"].startswith("re-read") and "warnings" not in r


def test_set_track_pan_warns_when_text_and_value_disagree(mixer):
    mixer.stale_display = "R58"
    r = json.loads(S.set_track_pan("BONGOS", -0.45))
    assert r["label"] == "L45" and any("disagree" in w for w in r["warnings"])


def test_pan_overview_all_tracks_in_one_call(mixer):
    r = json.loads(S.pan_overview())
    assert r["complete"] is True and r["count"] == 6
    by = {x["name"]: x for x in r["rows"]}
    assert by["BONGOS"]["label"] == "L45" and by["G - BONGOS"]["label"] == "C" and by["AGOGO"]["label"] == "R58"
    assert mixer.bank_offset == 0  # the page the user was looking at is restored


def test_pan_overview_filters_by_group_recursively(mixer):
    r = json.loads(S.pan_overview(group="G - BONGOS"))
    assert r["group"] == "G - BONGOS"
    # BONGOS and AGOGO go straight to the group; CONGAS / CONGAS 1 through G - CONGAS 2, which goes to it
    assert sorted(x["name"] for x in r["rows"]) == ["AGOGO", "BONGOS", "CONGAS", "CONGAS 1", "G - CONGAS 2"]


def test_pan_overview_unknown_group_is_a_clear_error(mixer):
    assert "no group named" in S.pan_overview(group="G - NADA")


def test_pan_overview_is_resumable_within_a_time_budget(mixer, monkeypatch):
    clock = {"t": 0.0}
    monkeypatch.setattr(S.time, "time", lambda: clock["t"])
    real_move = mixer.move_bank

    def slow_move(n):
        clock["t"] += 60.0  # every page costs 60 s
        return real_move(n)

    mixer.move_bank = slow_move
    first = json.loads(S.pan_overview(max_seconds=100))
    assert first["complete"] is False and first["next_page"] == 1 and first["count"] == 3
    clock["t"] = 0.0
    second = json.loads(S.pan_overview(start_page=first["next_page"], max_seconds=100))
    assert second["count"] == 3 and {x["name"] for x in second["rows"]}.isdisjoint({x["name"] for x in first["rows"]})


def test_load_effect_reports_the_target_channel_and_checks_the_selection(mixer, monkeypatch):
    monkeypatch.setattr(S, "_plugin_slots", lambda b, track: [{"id": 9, "kind": "effect", "title": ""}])
    monkeypatch.setattr(S, "_load_into", lambda b, slot, name, kind: {"loaded": name, "slot_object_id": slot["id"]})
    mixer.sel = "AGOGO "
    r = json.loads(S.load_effect("Pro-Q 3"))  # no track: it goes to what is selected
    assert r["target_channel"] == "AGOGO" and r["selected_via"].startswith("the track already selected")


def test_load_effect_with_a_name_selects_verifies_and_reports(mixer, monkeypatch):
    real = S._select

    def slots(b, track):
        if track is not None:
            real(b, track)
        return [{"id": 9, "kind": "effect", "title": ""}]

    monkeypatch.setattr(S, "_plugin_slots", slots)
    monkeypatch.setattr(S, "_load_into", lambda b, slot, name, kind: {"loaded": name, "slot_object_id": slot["id"]})
    r = json.loads(S.load_effect("Pro-Q 3", track="bongos"))
    assert r["target_channel"] == "BONGOS" and r["selected_via"].startswith("given track")
    mixer.select_works = False
    mixer.sel = "AGOGO "
    assert "did not select" in S.load_effect("Pro-Q 3", track="bongos")  # refuses instead of loading elsewhere


def test_write_automation_dry_run_says_which_channel(mixer):
    r = json.loads(S.write_automation(track="agogo", target="pan", start_bar=1, bars=2, shape="ramp",
                                      start=-1.0, end=1.0, dry_run=True))
    assert r["channel"] == "AGOGO" and r["channel_index"] == 2 and r["writes_to"].endswith(".pan") and r["preview"]


def test_pan_overview_warns_about_repeated_names(mixer):
    mixer.pages[1][0] = "BONGOS"  # a copy of BONGOS on the second page
    mixer.pan["BONGOS"] = 0.275
    r = json.loads(S.pan_overview())
    assert r["duplicate_names"] == {"bongos": [0, 3]}
    assert "share the same name" in r["warnings"][0]
    assert "duplicate_names" not in json.loads(S.pan_overview(names=["agogo"]))
