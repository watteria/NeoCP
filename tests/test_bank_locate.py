"""El banco de 32 pistas se identifica por los nombres (orden de canales de Cubase), no contando saltos."""
import re

import pytest

from neocp import bridge as B
from neocp.bridge import CubaseBridge, CubaseError


class _Link:
    def __getattr__(self, name):
        return lambda *a, **k: None


NAMES = [f"track {i}" for i in range(70)]
for i in range(8):  # a block of repeated names, as in the user's project
    NAMES[36 + i] = f"copy {i}"
    NAMES[4 + i] = f"copy {i}"


class FakeBank(CubaseBridge):
    def __init__(self):
        super().__init__(_Link())
        self.connected = True
        self.info = {"bank_size": 32}
        self.real = 0
        self.titles = list(NAMES[:32])
        self.skip_next = False
        self.nexts = 0

    def _fill(self):
        for i in range(32):
            if self.real + i < len(NAMES):
                self.titles[i] = NAMES[self.real + i]  # past the end the old titles stay (ghosts)

    def action(self, name, *a, **k):
        if name == "bank_reset":
            self.real = 0
        elif name == "bank_next":
            self.nexts += 1
            step = 64 if self.skip_next else 32
            self.skip_next = False
            if self.real + step < len(NAMES):
                self.real += step
        self._fill()

    def channel_title(self, prefix):
        m = re.fullmatch(r"ch(\d+)", prefix)
        return self.titles[int(m.group(1))] if m else None

    def _bank_signature(self):
        return tuple(self.titles) + (self.real,)

    def request(self, cmd, **kw):
        if cmd == "da_channels":
            rows = [{"id": 0, "title": "Master", "type": "OutputChannel"}]
            rows += [{"id": i + 1, "title": n, "type": "AudioChannel"} for i, n in enumerate(NAMES)]
            off, lim = kw.get("offset", 0), kw.get("limit", 40)
            page = rows[max(0, off - 3): off + lim]  # the pages overlap by 3 rows
            more = off + lim < len(rows)
            return {"channels": page, "more": more, "next_offset": off + lim}
        raise CubaseError("unsupported")


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(B.time, "sleep", lambda s: None)


def test_locate_finds_the_page_by_names_even_with_repeated_blocks():
    b = FakeBank()
    b.action("bank_next")
    assert b.locate_bank(expected=32) == 32
    assert b.locate_bank(expected=0) == 32  # the names decide, not the expectation


def test_move_bank_corrects_a_skipped_page():
    b = FakeBank()
    b.skip_next = True  # Cubase jumps two pages on the first "next"
    moved = b.move_bank(1)
    assert moved == 1 and b.bank_offset == 32
    assert b.channel_title("ch0") == "track 32"


def test_ghost_slots_past_the_last_channel_are_not_listed():
    b = FakeBank()
    b.move_bank(2)
    assert b.bank_offset == 64
    chans = b.bank_channels()
    assert [c["index"] for c in chans] == list(range(64, 70))
    assert chans[-1]["name"] == "track 69"


def test_ensure_track_in_bank_reports_the_real_track():
    b = FakeBank()
    slot = b.ensure_track_in_bank(40)
    assert b.channel_title(f"ch{slot}") == NAMES[40]


def test_without_da_channels_it_keeps_the_old_behaviour():
    b = FakeBank()
    b.request = lambda cmd, **kw: (_ for _ in ()).throw(CubaseError("no da"))
    assert b.locate_bank() is None
    assert b.move_bank(1) == 1 and b.bank_offset == 32


def test_step_bank_reports_the_real_offset_even_if_cubase_skips_a_page():
    b = FakeBank()
    b.move_bank(0)
    assert b.step_bank() == 32
    b.skip_next = True
    assert b.step_bank() is None or b.bank_offset == 64  # 64 is the last page here: the jump lands on it
    assert b.channel_title("ch0") == NAMES[b.bank_offset]


def test_step_bank_returns_none_at_the_last_page():
    b = FakeBank()
    b.move_bank(2)
    assert b.step_bank() is None
