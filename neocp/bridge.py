"""High level, thread-safe connection to the Cubase MIDI Remote bridge script."""
from __future__ import annotations

import itertools
import logging
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import protocol as P
from .journal import Journal, tracks_key as journal_tracks_key
from .link import Link

logger = logging.getLogger("neocp.bridge")

SETUP_HINT = (
    "Cubase is not answering. Checklist: (1) Cubase/Nuendo 13+ is running with a project open; "
    "(2) the MIDI Remote script is installed (run `neocp-install`) and Cubase was restarted "
    "or 'Reload Scripts' was pressed in the MIDI Remote tab; (3) in Studio > MIDI Remote Manager "
    "the 'NeoCP - Bridge' controller is enabled with input 'NeoCP to Cubase' and output "
    "'NeoCP from Cubase' (on Windows create these ports with loopMIDI)."
)


class CubaseError(RuntimeError):
    pass


class CubaseTimeout(CubaseError):
    """Cubase did not answer a request in time."""


# Requests that only read state: safe to repeat automatically after a timeout.
READ_OPS = frozenset({
    "hello", "slots", "get", "dump", "meters", "objects", "transport", "ping", "runtime_ids",
    "da_roots", "da_tree", "da_params", "da_get", "da_find", "da_plugins", "da_plugin_slots",
    "da_search_plugins", "da_mixer", "da_changes", "da_channels", "da_chain", "da_nodes",
})


def _env_num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


# Flow control towards Cubase. Its MIDI Remote script handles one SysEx at a time on the host thread; a
# burst of heavy requests (e.g. ~40 parameter reads in parallel) can stall the whole application.
MAX_INFLIGHT = max(1, int(_env_num("NEOCP_MAX_INFLIGHT", 2)))
MIN_GAP_S = max(0.0, _env_num("NEOCP_MIN_GAP_MS", 8)) / 1000.0
READ_RETRIES = max(0, int(_env_num("NEOCP_READ_RETRIES", 1)))
BREAKER_THRESHOLD = max(2, int(_env_num("NEOCP_BREAKER_TIMEOUTS", 4)))
BREAKER_COOLDOWN_S = max(0.5, _env_num("NEOCP_BREAKER_COOLDOWN_S", 4.0))


class _Pending:
    __slots__ = ("event", "response")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.response: Any = None


class CubaseBridge:
    def __init__(self, link: Link, write_mode: Optional[str] = None) -> None:
        self.link = link
        self.link.on_sysex = self._on_sysex
        self.write_mode = (write_mode or os.environ.get("NEOCP_WRITE_MODE", "nrpn")).lower()
        self._reasm = P.Reassembler()
        self._ids = itertools.count(1)
        self._pending: Dict[int, _Pending] = {}
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self.connected = False
        self.info: Dict[str, Any] = {}
        self.keys: List[str] = []
        self.kinds: List[str] = []
        self.key_to_id: Dict[str, int] = {}
        self.command_ids: Dict[Tuple[str, str], int] = {}
        self.state: Dict[int, List[Any]] = {}
        self.objects: Dict[str, Dict[str, Any]] = {}
        self.transport: Dict[str, Any] = {}
        self.bank_offset = 0
        self.last_event_time = 0.0
        self.script_restarted = False
        self.listeners: List[Callable[[dict], None]] = []
        self.op_lock = threading.RLock()  # serialises tool operations (bank moves + writes)
        # request queue / health bookkeeping
        self._inflight = threading.BoundedSemaphore(MAX_INFLIGHT)
        self._gap_lock = threading.Lock()
        self._last_send = 0.0
        self.consecutive_timeouts = 0
        self.total_timeouts = 0
        self.retries_done = 0
        self.requests_sent = 0
        self.last_ok_time = 0.0
        self._breaker_until = 0.0
        self.epoch = 0  # bumped whenever the script restarts: cached host-object ids are stale after that
        self.object_cache: Dict[str, Any] = {}  # DirectAccess channel indexes (see refs.py)
        self.journal: Optional[Journal] = None  # change journal (set by the server; see journal.py)

    # ------------------------------------------------------------------ wire
    def _on_sysex(self, data: List[int]) -> None:
        frame = P.parse_frame(data)
        if not frame:
            return
        done = self._reasm.feed(frame)
        if not done:
            return
        mtype, mid, obj = done
        if mtype == P.TYPE_RESPONSE:
            with self._lock:
                pend = self._pending.get(mid)
            if pend:
                pend.response = obj
                pend.event.set()
        elif mtype == P.TYPE_EVENT:
            self._apply_event(obj)

    def _apply_event(self, ev: dict) -> None:
        with self._cond:
            self.last_event_time = time.time()
            if ev.get("ev") == "hello":
                # script (re)loaded inside Cubase: slot table and bank position were reset -> resync
                self.connected = False
                self.script_restarted = True
                self.epoch += 1
            if ev.get("ev") == "state":
                for row in ev.get("slots") or []:
                    self.state[row[0]] = row[1:]
            if ev.get("transport"):
                self.transport.update(ev["transport"])
            if ev.get("objects"):
                self.objects.update(ev["objects"])
            self._cond.notify_all()
        for cb in list(self.listeners):
            try:
                cb(ev)
            except Exception:
                logger.exception("listener failed")

    def request(self, op: str, timeout: float = 5.0, **params: Any) -> Any:
        """Send a request and wait for the answer.

        Requests pass through a small queue (at most NEOCP_MAX_INFLIGHT at once, NEOCP_MIN_GAP_MS apart) so a
        burst cannot swamp Cubase. Read-only requests are repeated automatically after a timeout (back-off
        between tries). After several consecutive timeouts a circuit breaker pauses new requests for a few
        seconds instead of piling more work onto a Cubase that is hung or closed."""
        j = self.journal
        if op == "da_set" and j is not None and j.active():
            return self._journaled_da_set(timeout, params)
        retries = READ_RETRIES if op in READ_OPS else 0
        attempt = 0
        while True:
            try:
                return self._request_once(op, timeout, params)
            except CubaseTimeout:
                if attempt >= retries or time.time() < self._breaker_until:
                    raise
                attempt += 1
                self.retries_done += 1
                time.sleep(min(2.0, 0.3 * 2 ** attempt))

    def _journaled_da_set(self, timeout: float, params: Dict[str, Any]) -> Any:
        """A DirectAccess write, recorded in the change journal with the value it replaced."""
        j = self.journal
        root, oid, tag = params.get("root") or "selected", params.get("object_id"), params.get("tag")
        before: Dict[str, Any] = {}
        try:
            with j.suspended():
                before = self.request("da_get", root=root, object_id=oid, tag=tag, timeout=5) or {}
        except CubaseError:
            pass
        res = self._request_once("da_set", timeout, params)
        meta: Dict[str, Any] = {"parameter": before.get("title") or (res or {}).get("title")}
        if "object_title" not in (j._group or {}).get("context", {}):
            try:
                with j.suspended():
                    n = (self.request("da_nodes", root=root, ids=[oid], timeout=5).get("nodes") or [{}])[0] or {}
                meta["object_title"] = n.get("title")
                meta["object_uid"] = n.get("uid")
            except CubaseError:
                pass
        keep = ("value", "display", "units")
        j.record("da", {"root": root, "object_id": oid, "tag": tag},
                 {k: before.get(k) for k in keep}, {k: (res or {}).get(k) for k in keep}, meta)
        return res

    def _request_once(self, op: str, timeout: float, params: Dict[str, Any], probe: bool = False) -> Any:
        if not probe and time.time() < self._breaker_until:
            left = self._breaker_until - time.time()
            raise CubaseError(
                f"bridge paused: {self.consecutive_timeouts} consecutive timeouts, Cubase looks busy, hung or "
                f"closed. New requests resume in {left:.0f} s. Check that Cubase is running and responsive "
                f"(bridge_health), and avoid parallel bulk reads.")
        mid = next(self._ids) & 0x3FFF or 1
        pend = _Pending()
        with self._inflight:
            with self._lock:
                self._pending[mid] = pend
            try:
                with self._gap_lock:  # keep requests a few ms apart
                    wait = MIN_GAP_S - (time.time() - self._last_send)
                    if wait > 0:
                        time.sleep(wait)
                    self._last_send = time.time()
                payload = {"op": op, **{k: v for k, v in params.items() if v is not None}}
                self.requests_sent += 1
                for msg in P.encode(P.TYPE_REQUEST, mid, payload):
                    self.link.send_sysex(msg)
                if not pend.event.wait(timeout):
                    self.total_timeouts += 1
                    self.consecutive_timeouts += 1
                    if self.consecutive_timeouts >= BREAKER_THRESHOLD:
                        self._breaker_until = time.time() + BREAKER_COOLDOWN_S
                    raise CubaseTimeout(f"timeout waiting for Cubase ({op}). " + SETUP_HINT)
            finally:
                with self._lock:
                    self._pending.pop(mid, None)
        self.consecutive_timeouts = 0
        self._breaker_until = 0.0
        self.last_ok_time = time.time()
        resp = pend.response
        if not resp.get("ok"):
            raise CubaseError(resp.get("error", "unknown error"))
        return resp.get("result")

    def health(self, probe: bool = True, timeout: float = 2.0) -> Dict[str, Any]:
        """Is Cubase alive and answering? Sends a ping (outside the circuit breaker) and reports queue stats."""
        now = time.time()
        out: Dict[str, Any] = {
            # `connected` = this process has done the handshake with the script (it is done by the first tool that
            # needs Cubase, or by reconnect). It is NOT "Cubase is reachable": that is `status` (from the ping).
            "connected": self.connected, "handshake_done": self.connected, "script_restarted": self.script_restarted,
            "consecutive_timeouts": self.consecutive_timeouts, "total_timeouts": self.total_timeouts,
            "automatic_retries": self.retries_done, "requests_sent": self.requests_sent,
            "breaker_open": now < self._breaker_until,
            "last_event_s_ago": round(now - self.last_event_time, 1) if self.last_event_time else None,
            "last_reply_s_ago": round(now - self.last_ok_time, 1) if self.last_ok_time else None,
            "queue": {"max_inflight": MAX_INFLIGHT, "min_gap_ms": round(MIN_GAP_S * 1000), "read_retries": READ_RETRIES},
        }
        if probe:
            t0 = time.perf_counter()
            try:
                self._request_once("ping", timeout, {}, probe=True)
                rtt = (time.perf_counter() - t0) * 1000
                out["ping_ms"] = round(rtt, 1)
                out["status"] = "slow" if rtt > 500 else "ok"
            except CubaseError as e:
                out["status"] = "not_responding"
                out["error"] = str(e).split(". ")[0]
        else:
            out["status"] = "unknown"
        if out["status"] == "not_responding":
            out["advice"] = ("Cubase does not answer. Is it open with a project loaded, not showing a modal "
                             "dialog, and not busy (loading, bouncing)? If it froze after many parallel reads, "
                             "restart it, then call reconnect.")
        elif out["status"] == "slow":
            out["advice"] = "Cubase answers slowly: it is busy. Wait and avoid heavy bulk reads meanwhile."
        elif self.script_restarted:
            out["advice"] = "The script was reloaded in Cubase: call reconnect before using other tools."
        elif not self.connected and out.get("status") in ("ok", "slow"):
            out["state"] = "needs_handshake"
            out["advice"] = ("Cubase answers (see ping_ms) but this NeoCP process has not done the handshake yet, so "
                             "connected=false and 0 requests are expected right after (re)starting the server. "
                             "The first tool that needs Cubase does it by itself; reconnect does it now.")
        if "state" not in out:
            out["state"] = {"ok": "ready" if self.connected else "needs_handshake", "slow": "slow",
                            "not_responding": "not_responding"}.get(out.get("status"), "unknown")
        return out

    def fresh(self, keys: List[str]) -> None:
        """Re-read the current value of some controls straight from the script (state pushed by events can lag)."""
        keys = [k for k in keys if k in self.key_to_id]
        if not keys:
            return
        res = self.request("get", keys=keys, timeout=3)
        with self._cond:
            for row in res.get("slots", []):
                self.state[row[0]] = row[1:]
            self._cond.notify_all()

    def is_playing(self, sample_s: float = 0.15) -> Dict[str, Any]:
        """Whether the transport is really running. The play flag can be stale, so also check that the cursor
        moves between two fresh reads."""
        self.fresh(["transport.play"])
        flag = self.value("transport.play")
        flag = None if flag is None else flag > 0.5
        a = self.request("transport", timeout=3).get("cursor")
        time.sleep(sample_s)
        c = self.request("transport", timeout=3).get("cursor")
        moving = a is not None and c is not None and a != c
        out = {"playing": bool(moving), "flag": flag, "cursor_moving": moving, "flag_stale": flag is not None and flag != moving}
        with self._cond:
            if c is not None:
                self.transport["cursor"] = c
        return out

    def send_nowait(self, op: str, **params: Any) -> None:
        """Fire-and-forget request (no response unless it fails) – used for fast streams."""
        mid = next(self._ids) & 0x3FFF or 1
        payload = {"op": op, "nr": 1, **{k: v for k, v in params.items() if v is not None}}
        for msg in P.encode(P.TYPE_REQUEST, mid, payload):
            self.link.send_sysex(msg)

    # ------------------------------------------------------------ handshake
    def connect(self, timeout: float = 4.0) -> Dict[str, Any]:
        info = self.request("hello", timeout=timeout)
        keys: List[str] = []
        kinds: List[str] = []
        off = 0
        while off < info["slots"]:
            page = self.request("slots", offset=off, limit=400, timeout=10)
            for k, kind in page["slots"]:
                keys.append(k)
                kinds.append(kind)
            off += len(page["slots"])
            if not page["slots"]:
                break
        with self._lock:
            self.info = info
            self.state.clear()
            self.objects.clear()
            self.transport.clear()
            self.keys, self.kinds = keys, kinds
            self.key_to_id = {k: i for i, k in enumerate(keys)}
            self.command_ids = {}
            for i, k in enumerate(keys):
                if kinds[i] == "c" and k.startswith("cmd:"):
                    cat, _, cmd = k[4:].partition("/")
                    self.command_ids[(cat, cmd)] = i
            self.bank_offset = info.get("bank_offset", 0)
        self.refresh()
        self.connected = True
        self.script_restarted = False
        return info

    def ensure(self) -> None:
        with self.op_lock:
            if not self.connected:
                self.connect()

    def key_of(self, sid: int) -> Optional[str]:
        return self.keys[sid] if 0 <= sid < len(self.keys) else None

    def poke(self) -> None:
        """Cubase 12 has no idle loop: events are only flushed when a request arrives."""
        if not (self.info.get("features") or {}).get("idle", True):
            try:
                self.request("ping", timeout=1.0)
            except CubaseError:
                pass

    def refresh(self) -> None:
        d = self.request("dump", timeout=10)
        with self._cond:
            for row in d.get("slots", []):
                self.state[row[0]] = row[1:]
            self.objects.update(d.get("objects") or {})
            self.transport.update(d.get("transport") or {})
            self.bank_offset = d.get("bank_offset", self.bank_offset)
            self._cond.notify_all()

    # ---------------------------------------------------------------- values
    def slot_id(self, key: str) -> int:
        try:
            return self.key_to_id[key]
        except KeyError:
            raise CubaseError(f"unknown control '{key}'") from None

    def has(self, key: str) -> bool:
        return key in self.key_to_id

    def get(self, key: str) -> Dict[str, Any]:
        sid = self.slot_id(key)
        row = self.state.get(sid) or [None, None, None, None, None]
        return {"value": row[0], "display": row[1], "units": row[2], "title": row[3], "value_title": row[4]}

    def value(self, key: str) -> Optional[float]:
        if key not in self.key_to_id:
            return None
        row = self.state.get(self.key_to_id[key])
        return row[0] if row else None

    def display(self, key: str) -> Optional[str]:
        if key not in self.key_to_id:
            return None
        row = self.state.get(self.key_to_id[key])
        if not row or row[1] is None:
            return None
        return f"{row[1]}{(' ' + row[2]) if row[2] else ''}".strip()

    def set(self, key: str, value: float) -> None:
        sid = self.slot_id(key)
        value = max(0.0, min(1.0, float(value)))
        j = self.journal
        if j is not None and j.active() and journal_tracks_key(key):
            pre = key.split(".", 1)[0]
            j.record("bank", {"key": key.split(".", 1)[1], "track": self.channel_title(pre), "selected": pre == "sel"},
                     {"value": self.value(key), "display": self.display(key)}, {"value": value},
                     {"channel": self.channel_title(pre), "parameter": key.split(".", 1)[1]})
        if self.write_mode == "sysex":
            self.request("set", id=sid, value=value)
        else:
            ch, nrpn = P.slot_address(sid)
            for c, cc, v in P.nrpn_messages(ch, nrpn, value):
                self.link.send_cc(c, cc, v)

    def wait_for(self, pred: Callable[[], bool], timeout: float = 1.0) -> bool:
        end = time.time() + timeout
        with self._cond:
            while not pred():
                left = end - time.time()
                if left <= 0:
                    return False
                self._cond.wait(left)
        return True

    def set_and_wait(self, key: str, value: float, timeout: float = 0.6, tol: float = 0.002) -> Dict[str, Any]:
        self.set(key, value)
        self.poke()
        self.wait_for(lambda: (self.value(key) is not None and abs(self.value(key) - value) <= tol), timeout)
        time.sleep(0.03)  # let the display string follow
        return self.get(key)

    def set_display_target(self, key: str, target: float, lo: float = 0.0, hi: float = 1.0,
                           parse: Callable[[Optional[str]], Optional[float]] = None, iterations: int = 12,
                           tolerance: float = 0.05) -> Dict[str, Any]:
        """Bisect the process value until the displayed number reaches ``target``.

        Works for any monotonically increasing parameter (volume dB, frequency, ...)."""
        parse = parse or _parse_number
        best = None
        for _ in range(iterations):
            mid = (lo + hi) / 2
            st = self.set_and_wait(key, mid)
            got = parse(self.display(key))
            if got is None:
                return st
            best = st
            if abs(got - target) <= tolerance:
                break
            if got < target:
                lo = mid
            else:
                hi = mid
        return best or self.get(key)

    def command(self, category: str, command: str) -> None:
        sid = self.command_ids.get((category, command))
        if sid is None:
            raise CubaseError(f"command '{category}/{command}' is not bound by the bridge script "
                              f"(use search_commands to find the exact category/command)")
        # SIEMPRE por la petición "cmd": el script pone el comando a 1 una sola vez y lo suelta en el siguiente idle,
        # así Cubase lo ejecuta una sola vez. Por NRPN el valor llega en dos tramos (MSB y LSB, 0 -> 0,99 -> 1) y un
        # comando de Cubase podía dispararse con los dos: "Locate Next Marker" saltaba a veces dos marcadores.
        self.request("cmd", category=category, command=command)

    def action(self, name: str, times: int = 1) -> Dict[str, Any]:
        r = self.request("action", name=name, times=times)
        self.bank_offset = r.get("bank_offset", self.bank_offset)
        return r

    # ---------------------------------------------------------------- tracks
    @property
    def bank_size(self) -> int:
        return int(self.info.get("bank_size", 32))

    def channel_title(self, prefix: str) -> Optional[str]:
        """Channel name: host-object title, or (fallback) the object title sent with its volume value."""
        o = self.objects.get(prefix) or {}
        if o.get("title"):
            return o["title"]
        sid = self.key_to_id.get(f"{prefix}.volume")
        row = self.state.get(sid) if sid is not None else None
        if row and len(row) > 3 and row[3]:
            return row[3]
        return None

    def bank_channels(self) -> List[Dict[str, Any]]:
        out = []
        total = getattr(self, "_order_len", None)
        for i in range(self.bank_size):
            if total is not None and self.bank_offset + i >= total:
                break  # past the last real channel: the mirror keeps the stale titles of an earlier page there
            o = self.objects.get(f"ch{i}") or {}
            title = self.channel_title(f"ch{i}")
            if not title:
                continue
            out.append({"bank_slot": i, "index": self.bank_offset + i, "name": title, "color": o.get("color")})
        return out

    def _bank_signature(self) -> tuple:
        try:
            r = self.request("runtime_ids", timeout=3)
            return tuple((c.get("uid"), c.get("rid")) for c in r.get("channels", []))
        except CubaseError:
            return tuple((self.objects.get(f"ch{i}") or {}).get("title") for i in range(self.bank_size))

    @staticmethod
    def _bank_key(text: Any) -> str:
        return " ".join(str(text or "").split()).casefold()

    def _channel_order(self, refresh: bool = False) -> List[str]:
        """Normalized titles of the mixer channels in Cubase's own order (DirectAccess, no Master), cached 30 s.
        Empty when it cannot be read."""
        ent = getattr(self, "_order_cache", None)
        if ent and not refresh and time.time() - ent[0] < 30:
            return ent[1]
        rows: List[str] = []
        types: List[str] = []
        seen = set()
        off = 0
        try:
            while True:
                r = self.request("da_channels", root="mixconsole", offset=off, limit=40, tags=[1027], timeout=15)
                chans = r.get("channels", [])
                for c in chans:
                    key = c.get("id") if c.get("id") is not None else c.get("uid")
                    if key is not None and key in seen:
                        continue  # the pages can overlap
                    if key is not None:
                        seen.add(key)
                    if "output" in str(c.get("type") or "").lower():
                        continue
                    rows.append(self._bank_key(c.get("title")))
                    types.append(str(c.get("type") or ""))
                if not r.get("more") or not chans:
                    break
                off = r["next_offset"]
        except Exception:
            rows, types = [], []
        self._order_types = types
        self._order_cache = (time.time(), rows)
        self._order_len = len(rows) or None
        return rows

    def channel_type(self, index: int) -> Optional[str]:
        """DirectAccess type of the mixer channel with absolute `index` (AudioChannel, MidiChannel, Synth,
        GroupChannel, FxChannel...), or None when the channel list cannot be read."""
        self._channel_order()
        types = getattr(self, "_order_types", None) or []
        return types[index] if 0 <= index < len(types) else None

    def locate_bank(self, expected: Optional[int] = None) -> Optional[int]:
        """Absolute index of the first mirrored slot, found by matching the mirrored titles against Cubase's own
        channel order (counting 'next' presses was not reliable: pages were skipped). None when it can't be told."""
        for attempt in (0, 1):
            order = self._channel_order(refresh=bool(attempt))
            if not order:
                return None
            titles = [self._bank_key(self.channel_title(f"ch{i}")) for i in range(self.bank_size)]
            if not any(titles):
                return None
            best: List[Tuple[int, int]] = []
            for k in range(len(order)):
                n, ok = 0, True
                for i, t in enumerate(titles):
                    j = k + i
                    if j >= len(order):
                        break  # the rest are slots past the last channel
                    if not t:
                        continue
                    if t != order[j]:
                        ok = False
                        break
                    n += 1
                if ok and n:
                    best.append((n, k))
            if best:
                top = max(n for n, _ in best)
                cands = [k for n, k in best if n == top]
                if expected is None:
                    return cands[0]
                return min(cands, key=lambda k: abs(k - expected))
        return None

    def move_bank(self, pages: int) -> int:
        """Reset the bank and step forward page by page, verifying with the host that it really moved, then check
        the page by its track names (Cubase sometimes skips a page or the mirror still shows the previous one).
        Returns the number of pages actually moved (stops at the last page)."""
        moved = self._walk_bank(pages)
        target = moved * self.bank_size
        if moved < pages:
            self._locate_and_set(target)
            return moved
        for _ in range(4):
            k = self.locate_bank(expected=target)
            if k is None or k == target:
                break
            if k < target:
                self.step_bank()
                if self.bank_offset == target:
                    break
            else:
                moved = self._walk_bank(pages)
        self._locate_and_set(target)
        return self.bank_offset // self.bank_size

    def _locate_and_set(self, fallback: int) -> None:
        k = self.locate_bank(expected=fallback)
        self.bank_offset = fallback if k is None else k

    def _walk_bank(self, pages: int) -> int:
        was_away = self.bank_offset != 0
        sig0 = self._bank_signature() if was_away else None
        self.action("bank_reset")
        time.sleep(0.15)
        if was_away:
            # the reset only counts once Cubase has really sent the first page: reading right away returned the
            # PREVIOUS page's tracks labelled as page 0 (every index and pan was then wrong)
            end = time.time() + 2.5
            while time.time() < end and self._bank_signature() == sig0:
                time.sleep(0.1)
        if pages > 0 or was_away:
            # let the titles of the reset page arrive BEFORE taking the reference signature: otherwise the late
            # titles of the reset are taken for the result of the first "next" and the bank ends one page behind
            self.settle_bank(1.2)
        moved = 0
        for _ in range(max(0, pages)):
            before = self._bank_signature()
            self.action("bank_next")
            changed = False
            end = time.time() + 1.0
            while time.time() < end:
                time.sleep(0.1)
                if self._bank_signature() != before:
                    changed = True
                    break
            if not changed:
                break
            moved += 1
            if moved < pages:
                self.settle_bank(1.0)
        self.bank_offset = moved * self.bank_size
        self.settle_bank(2.5, stable=5)
        return moved

    def settle_bank(self, timeout: float = 1.5, stable: int = 2) -> bool:
        """Wait until the mirrored track names stop changing (`stable` equal readings in a row): right after a
        bank move Cubase still sends the titles of the page, and reading too early returns the PREVIOUS page's
        names."""
        end = time.time() + timeout
        prev = None
        same = 1
        while time.time() < end:
            sig = tuple(self.channel_title(f"ch{i}") for i in range(self.bank_size))
            if sig == prev:
                same += 1
                if same >= stable:
                    return True
            else:
                same = 1
            prev = sig
            time.sleep(0.12)
        return False

    def step_bank(self) -> Optional[int]:
        """One page forward (much cheaper than move_bank), verified by names. Returns the new real offset, or
        None when the bank did not move (last page)."""
        before = self._bank_signature()
        self.action("bank_next")
        end = time.time() + 1.5
        changed = False
        while time.time() < end:
            time.sleep(0.1)
            if self._bank_signature() != before:
                changed = True
                break
        if not changed:
            return None
        self.settle_bank(2.5, stable=5)
        guess = self.bank_offset + self.bank_size
        k = self.locate_bank(expected=guess)
        self.bank_offset = guess if k is None else k
        return self.bank_offset

    def ensure_track_in_bank(self, index: int) -> int:
        """Make sure absolute track ``index`` is mirrored; return its bank slot."""
        if index < 0:
            raise CubaseError("track index must be >= 0")
        if self.bank_offset <= index < self.bank_offset + self.bank_size:
            return index - self.bank_offset
        pages = index // self.bank_size
        moved = self.move_bank(pages)
        if moved < pages:
            raise CubaseError(f"there is no track with index {index} (project has fewer channels)")
        if not self.bank_offset <= index < self.bank_offset + self.bank_size:
            raise CubaseError(f"could not bring track {index} into the mirrored bank (it shows tracks "
                              f"{self.bank_offset}-{self.bank_offset + self.bank_size - 1}); try bank reset and repeat")
        return index - self.bank_offset

    def track_prefix(self, index: int) -> str:
        slot = self.ensure_track_in_bank(index)
        if not self.channel_title(f"ch{slot}"):
            raise CubaseError(f"there is no track with index {index}")
        return f"ch{slot}"

    def select_track(self, index: int, wait: float = 1.0) -> str:
        pre = self.track_prefix(index)
        name = self.channel_title(pre)
        self.set(f"{pre}.selected", 1.0)
        self.wait_for(lambda: self.channel_title("sel") == name, wait)
        time.sleep(0.1)
        return name


def _parse_number(s: Optional[str]) -> Optional[float]:
    """Parse a Cubase display string ('-6.02 dB', '-oo', '1.20 kHz', '1,200 Hz', 'C', 'L50', '+3.0')."""
    if s is None:
        return None
    import re
    t = str(s).strip()
    low = t.lower()
    if low.startswith(("-oo", "-inf", "-∞", "−∞", "off")) or low in ("-", "oo"):
        return float("-inf")
    t = re.sub(r"(?<=\d),(?=\d{3}(\D|$))", "", t)  # thousands separator
    t = t.replace(",", ".").replace("−", "-")
    m = re.search(r"[-+]?\d+(?:\.\d+)?", t)
    if not m:
        return None
    v = float(m.group(0))
    rest = t[m.end():].strip().lower()
    if rest.startswith("k"):  # '1.2 kHz', '1.2k'
        v *= 1000
    elif rest.startswith("m") and not rest.startswith("ms"):  # 'M' mega (rare)
        pass
    return v
