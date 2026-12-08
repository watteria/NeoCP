"""A/B comparison with matched loudness and a small control panel in the browser.

The point of an A/B is to decide BY EAR whether a change is better. Two things spoil that decision: switching
slowly (the ear forgets in a couple of seconds) and a louder version (louder always sounds "better"). So:

* A = the mix as it was, B = the mix with the proposed change(s). Both are held as normalized parameter values,
  so switching is instant (a few parameter writes, no searches).
* Level matching: the same passage is played and recorded once in A and once in B; the loudness difference is
  compensated in B with a fader, so the comparison is fair.
* The panel is a local web page (http://127.0.0.1:<port>/<token>/) served by the NeoCP server itself: two big
  buttons, keyboard A / B / space, an optional BLIND mode (1 / 2 in random order, revealed after deciding) and
  "keep A" / "keep B". Switching from the panel does not go through Claude, so it is as fast as Cubase allows.

This module holds the session and the panel; the Cubase side (reading/writing parameters, recording) is passed
in as callables by server.py, so the logic is testable without Cubase.
"""
from __future__ import annotations

import json
import os
import random
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

# size of the pieces the panel downloads a clip in (bytes)
CLIP_CHUNK = int(os.environ.get("NEOCP_AB_CHUNK", "98304") or 98304)


class ABSession:
    """One comparison. `params` = [{root, object_id, tag, label, a: {value, display}, b: {value, display}}]."""

    def __init__(self, label: str, params: List[Dict[str, Any]], apply: Callable[[List[Dict[str, Any]], str], None],
                 blind: bool = False, clips: Optional[Dict[str, bytes]] = None,
                 clip_gain_db: Optional[Dict[str, float]] = None):
        self.id = secrets.token_hex(3)
        self.label = label
        self.params = params
        self._apply = apply
        # "audio": A and B were recorded; the panel plays both clips in sync and switching is instant, local to
        # the browser. Cubase is left as it was (A) until the decision. "live": switching writes to Cubase.
        self.clips = clips or {}
        self.files: Dict[str, str] = {}  # where the recorded clips were also saved as .wav (set by ab_prepare)
        self.mode = "audio" if self.clips else "live"
        self.clip_gain_db = clip_gain_db or {"A": 0.0, "B": 0.0}
        self.side = "A"  # both modes start from the original state; B is applied only when chosen
        self.blind = blind
        # in blind mode the panel shows 1 / 2; which one is B is decided at random and revealed at the end
        self.blind_map = {"1": "A", "2": "B"} if random.random() < 0.5 else {"1": "B", "2": "A"}
        self.switches = 0
        self.decision: Optional[str] = None
        self.level: Dict[str, Any] = {}
        self.created = time.time()
        self.history: List[Dict[str, Any]] = []
        self.lock = threading.RLock()

    # ------------------------------------------------------------ actions
    def switch(self, side: str) -> str:
        side = self.resolve(side)
        with self.lock:
            if self.decision:
                raise ValueError(f"this comparison is closed (kept {self.decision})")
            if side != self.side:
                if self.mode == "live":
                    self._apply(self.params, side)
                self.side = side
                self.switches += 1
                self.history.append({"t": round(time.time() - self.created, 1), "side": side})
        return self.side

    def toggle(self) -> str:
        return self.switch("A" if self.side == "B" else "B")

    def decide(self, keep: str) -> str:
        keep = self.resolve(keep)
        with self.lock:
            if self.decision:
                return self.decision
            if self.mode == "audio":
                if keep == "B":  # Cubase still holds A: apply the change now
                    self._apply(self.params, "B")
            elif keep != self.side:
                self._apply(self.params, keep)
            self.side = keep
            self.decision = keep
        return keep

    def resolve(self, side: str) -> str:
        s = str(side).strip().upper()
        if s in ("1", "2"):
            return self.blind_map[s]
        if s not in ("A", "B"):
            raise ValueError("side must be A or B (or 1 / 2 in blind mode)")
        return s

    # ------------------------------------------------------------ views
    def public(self, reveal: bool = False) -> Dict[str, Any]:
        """State for the panel / for Claude. In blind mode the A/B identity stays hidden until decided."""
        hide = self.blind and not self.decision and not reveal
        inv = {v: k for k, v in self.blind_map.items()}
        out: Dict[str, Any] = {
            "id": self.id, "label": self.label, "blind": self.blind, "switches": self.switches, "mode": self.mode,
            "decision": self.decision, "level": self.level,
            "side": inv[self.side] if hide else self.side,
            "changes": [] if hide else [{"parameter": p.get("label"), "A": p["a"].get("display"),
                                         "B": p["b"].get("display")} for p in self.params],
        }
        if self.mode == "audio":
            # gains the panel applies to each clip (level matching), keyed the way the panel names them
            out["clip_gain_db"] = ({k: self.clip_gain_db[v] for k, v in self.blind_map.items()} if hide
                                   else dict(self.clip_gain_db))
        if self.files:
            out["files"] = ({k: self.files[v] for k, v in self.blind_map.items() if v in self.files} if hide
                            else dict(self.files))
        if self.blind and self.decision:
            out["blind_reveal"] = {k: v for k, v in self.blind_map.items()}
        return out

    def clip(self, name: str) -> Optional[bytes]:
        """WAV bytes of clip 'A' / 'B' (or '1' / '2' in blind mode, so the URL does not reveal which is which)."""
        n = str(name).upper()
        if self.blind and not self.decision and n in ("A", "B"):
            return None
        if n in ("1", "2"):
            n = self.blind_map[n]
        return self.clips.get(n)


def wav_bytes(audio: Any, sr: int) -> bytes:
    """16-bit PCM WAV in memory (stdlib only)."""
    import io
    import wave

    import numpy as np
    a = np.asarray(audio, dtype=np.float32)
    if a.ndim == 1:
        a = a[:, None]
    pcm = (np.clip(a, -1.0, 1.0) * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(pcm.shape[1])
        w.setsampwidth(2)
        w.setframerate(int(sr))
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


# ---------------------------------------------------------------- the panel (local web page)
_PAGE = """<!doctype html><html lang="es"><head><meta charset="utf-8"><title>NeoCP · A/B</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root{--bg:#14161a;--card:#1e2127;--fg:#e8e8e8;--mut:#9aa0a6;--a:#3b82f6;--b:#f59e0b;--ok:#22c55e}
*{box-sizing:border-box}body{margin:0;font:16px system-ui,Segoe UI,sans-serif;background:var(--bg);color:var(--fg)}
main{max-width:760px;margin:0 auto;padding:28px 20px}
h1{font-size:20px;margin:0 0 4px}.sub{color:var(--mut);margin:0 0 22px}
.row{display:flex;gap:16px}.big{flex:1;height:180px;border:0;border-radius:16px;font-size:72px;font-weight:700;
color:#fff;cursor:pointer;opacity:.35;transition:opacity .08s,transform .08s}
.big.on{opacity:1;transform:scale(1.02)}#bA{background:var(--a)}#bB{background:var(--b)}
.card{background:var(--card);border-radius:12px;padding:14px 16px;margin-top:18px}
.keep{display:flex;gap:12px;margin-top:18px}.keep button{flex:1;padding:14px;border-radius:10px;border:1px solid #444;
background:transparent;color:var(--fg);font-size:16px;cursor:pointer}.keep button:hover{border-color:var(--ok)}
table{width:100%;border-collapse:collapse}td,th{padding:6px 4px;text-align:left;border-bottom:1px solid #2b2f36}
th{color:var(--mut);font-weight:500}.mut{color:var(--mut)}.done{color:var(--ok);font-size:22px;font-weight:600}
kbd{background:#2b2f36;border-radius:4px;padding:1px 6px}
</style></head><body><main>
<h1 id="label">A/B</h1><p class="sub" id="sub"></p>
<div class="row"><button class="big" id="bA">A</button><button class="big" id="bB">B</button></div>
<div id="player" style="display:none;margin-top:16px"><button id="play" style="padding:12px 22px;border-radius:10px;border:0;background:#22c55e;color:#06210f;font-size:18px;font-weight:700;cursor:pointer">▶ Reproducir</button>
<span class="mut" id="pinfo" style="margin-left:12px"></span></div>
<div id="err" style="display:none;margin-top:10px;color:#f87171"></div>
<p class="mut" id="help">Teclado: <kbd>A</kbd> / <kbd>B</kbd> (o <kbd>1</kbd> / <kbd>2</kbd>) y <kbd>espacio</kbd> para alternar.</p>
<div class="keep" id="keep"><button id="kA">Me quedo con A</button><button id="kB">Me quedo con B</button></div>
<div class="card" id="level"></div>
<div class="card"><table id="changes"></table></div>
<p class="done" id="done"></p>
</main><script>
const base=location.pathname.replace(/\\/$/,'');let st=null,busy=false;
// audio mode: both clips play in sync in a loop; switching only changes which one is heard (instant, same spot)
let ctx=null,gains={},bufs={},srcs=[],playing=false,cur=null,loaded=false;
const db=x=>Math.pow(10,(x||0)/20);
let loading=null;
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
function showErr(e){const d=document.getElementById('err');let t='Error: '+(e&&e.message?e.message:e);if(st&&st.files)t+=' · Los clips también están guardados como archivos: '+Object.values(st.files).join(' , ');d.textContent=t;d.style.display='block'}
// Each piece is a SMALL request like /state (which always works): a 1.7 MB body held back or cut by a local
// antivirus/web shield made the single big download fail. Every attempt has a 5 s timeout, up to 5 attempts,
// and the received length is checked before decoding.
async function fetchPart(url,want,label){let last=null;for(let i=1;i<=5;i++){const ac=new AbortController();const tm=setTimeout(()=>ac.abort(),5000);
try{setStatus('Cargando audio… '+label+(i>1?' (intento '+i+'/5)':''));const r=await fetch(url,{cache:'no-store',signal:ac.signal});
if(!r.ok)throw new Error('HTTP '+r.status);const buf=await r.arrayBuffer();
if(want!=null&&buf.byteLength!==want)throw new Error('recibidos '+buf.byteLength+' de '+want+' bytes');clearTimeout(tm);return buf}
catch(e){clearTimeout(tm);last=e;await sleep(250*i)}}throw new Error(label+': '+(last&&last.message?last.message:last))}
function setStatus(t){document.getElementById('play').textContent=t}
async function getClip(n){const meta=JSON.parse(new TextDecoder().decode(await fetchPart(base+'/clip/'+n+'/meta',null,'clip '+n)));
const out=new Uint8Array(meta.size);let next=0,done=0;
async function worker(){while(next<meta.parts){const k=next++;const want=(k<meta.parts-1)?meta.chunk:meta.size-meta.chunk*(meta.parts-1);
const buf=await fetchPart(base+'/clip/'+n+'/'+k,want,'clip '+n+' '+(done+1)+'/'+meta.parts);out.set(new Uint8Array(buf),k*meta.chunk);done++}}
await Promise.all([worker(),worker(),worker()]);
return await ctx.decodeAudioData(out.buffer)}
// `loaded` only becomes true when BOTH clips are decoded; a failed attempt can be retried by pressing Play again
function loadClips(){if(loaded)return Promise.resolve();if(loading)return loading;
loading=(async()=>{if(!ctx)ctx=new (window.AudioContext||window.webkitAudioContext)();
const names=(st.blind&&!st.decision)?['1','2']:['A','B'];const nb={},ng={};
for(const n of names){nb[n]=await getClip(n);const g=ctx.createGain();g.gain.value=0;g.connect(ctx.destination);ng[n]=g}
bufs=nb;gains=ng;loaded=true;
document.getElementById('pinfo').textContent='Bucle de '+bufs[names[0]].duration.toFixed(1)+' s · mismo pasaje grabado con cada versión';
document.getElementById('err').style.display='none';document.getElementById('play').textContent='▶ Reproducir'})();
loading.catch(()=>{}).then(()=>{loading=null});return loading}
function hear(n){cur=n;if(!ctx)return;const t=ctx.currentTime;for(const k in gains){const v=(k===n)?db((st.clip_gain_db||{})[k]):0;
gains[k].gain.cancelScheduledValues(t);gains[k].gain.setTargetAtTime(v,t,0.008)}}
let beat=null;const ping=on=>{try{fetch(base+'/playing?on='+(on?1:0),{method:'POST'})}catch(e){}};
function startPlay(){stopPlay();const t=ctx.currentTime+0.05;srcs=[];for(const k in bufs){const s=ctx.createBufferSource();s.buffer=bufs[k];s.loop=true;s.connect(gains[k]);s.start(t);srcs.push(s)}playing=true;hear(cur||Object.keys(bufs)[0]);document.getElementById('play').textContent='■ Parar';ping(true);beat=setInterval(()=>ping(true),1500)}
function stopPlay(){for(const s of srcs)try{s.stop()}catch(e){};srcs=[];if(beat){clearInterval(beat);beat=null;ping(false)}playing=false;document.getElementById('play').textContent='▶ Reproducir'}
let starting=false;document.getElementById('play').onclick=async()=>{if(starting)return;starting=true;try{await loadClips();await ctx.resume();playing?stopPlay():startPlay()}catch(e){showErr(e);document.getElementById('play').textContent=playing?'■ Parar':'▶ Reintentar'}finally{starting=false}};
addEventListener('pagehide',()=>{if(playing)stopPlay()});
async function call(p){if(st&&st.mode==='audio'&&!st.decision){const m=p.match(/side=(\\w)/);
 if(p.startsWith('/switch')&&m){hear(m[1]);st.side=m[1];draw()}else if(p==='/toggle'){const ks=Object.keys(bufs);if(ks.length){const n=(cur===ks[0])?ks[1]:ks[0];hear(n);st.side=n;draw()}}}
 if(busy)return;busy=true;try{const r=await fetch(base+p,{method:'POST'});const ns=await r.json();if(!(st&&st.mode==='audio'&&!ns.decision))st=ns;else{st.switches=ns.switches}
 if(ns.decision){st=ns;stopPlay()}draw()}catch(e){showErr(e)}finally{busy=false}}
async function poll(){try{const r=await fetch(base+'/state');const ns=await r.json();if(st&&st.mode==='audio'&&!ns.decision){st.switches=ns.switches}else st=ns;
if(st.mode==='audio'){document.getElementById('player').style.display='block';if(!loaded&&!loading&&!st.decision)loadClips().catch(()=>{});
document.getElementById('help').innerHTML='Pulsa <b>Reproducir</b> (no hace falta Cubase) y cambia con <kbd>A</kbd>/<kbd>B</kbd> (o <kbd>1</kbd>/<kbd>2</kbd>) o <kbd>espacio</kbd>: el cambio es instantáneo y en el mismo punto.'}
draw()}catch(e){}}
function draw(){if(!st)return;const blind=st.blind&&!st.decision;const L=blind?['1','2']:['A','B'];
document.getElementById('bA').textContent=L[0];document.getElementById('bB').textContent=L[1];
document.getElementById('kA').textContent='Me quedo con '+L[0];document.getElementById('kB').textContent='Me quedo con '+L[1];
const on=(st.mode==='audio'&&!st.decision)?(cur||st.side):st.side;
document.getElementById('bA').classList.toggle('on',on===L[0]);document.getElementById('bB').classList.toggle('on',on===L[1]);
document.getElementById('label').textContent=st.label||'A/B';
document.getElementById('sub').textContent=(blind?'Modo ciego: no sabes cuál es el cambio. ':'A = como estaba · B = con el cambio. ')+'Cambios: '+st.switches;
const lv=st.level||{};document.getElementById('level').innerHTML=lv.note?('<b>Volumen.</b> '+lv.note):'<span class="mut">Sin igualación de volumen.</span>';
let h='';if(st.changes&&st.changes.length){h='<tr><th>Parámetro</th><th>A</th><th>B</th></tr>';for(const c of st.changes)h+='<tr><td>'+(c.parameter||'')+'</td><td>'+(c.A??'')+'</td><td>'+(c.B??'')+'</td></tr>'}
else h='<tr><td class="mut">Los cambios se muestran al decidir (modo ciego).</td></tr>';document.getElementById('changes').innerHTML=h;
if(st.decision){let t='Decidido: te quedas con '+st.decision+'.';if(st.blind_reveal)t+=' (1 era '+st.blind_reveal['1']+', 2 era '+st.blind_reveal['2']+')';
t+=' Ya puedes cerrar esta pestaña.';document.getElementById('done').textContent=t;document.getElementById('keep').style.display='none'}}
const side=i=>(st&&st.blind&&!st.decision)?String(i+1):'AB'[i];
document.getElementById('bA').onclick=()=>call('/switch?side='+side(0));document.getElementById('bB').onclick=()=>call('/switch?side='+side(1));
document.getElementById('kA').onclick=()=>call('/decide?keep='+side(0));document.getElementById('kB').onclick=()=>call('/decide?keep='+side(1));
addEventListener('keydown',e=>{if(!st||st.decision)return;const k=e.key.toLowerCase();
if(k==='a'||k==='1')call('/switch?side='+side(0));else if(k==='b'||k==='2')call('/switch?side='+side(1));
else if(k===' '){e.preventDefault();call('/toggle')}});
poll();setInterval(poll,1000);
</script></body></html>"""


class Panel:
    """The local web page. One server for the whole NeoCP process, bound to 127.0.0.1, with a random token in
    the path so other local pages cannot drive Cubase through it."""

    def __init__(self, get_session: Callable[[], Optional[ABSession]], lock: Optional[Any] = None,
                 port: int = 0):
        self._get = get_session
        self._lock = lock  # the bridge's operation lock: panel clicks never interleave with a tool call
        self.token = secrets.token_urlsafe(9)
        self._playing_at = 0.0  # last heartbeat of a panel tab that is playing its loop
        panel = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a: Any) -> None:  # keep stdout clean: it is the MCP channel
                pass

            def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype + "; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    for i in range(0, len(body), 65536):  # 64 KB at a time, flushed
                        self.wfile.write(body[i:i + 65536])
                        self.wfile.flush()
                except (ConnectionError, OSError):  # the tab went away mid-download: nothing to do
                    pass
                self.close_connection = True

            def _route(self, method: str) -> None:
                u = urlparse(self.path)
                parts = u.path.strip("/").split("/")
                if not parts or parts[0] != panel.token:
                    return self._send(404, b'{"error":"not found"}')
                action = parts[1] if len(parts) > 1 else ""
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                s = panel._get()
                if method == "POST" and action == "playing":
                    panel._playing_at = time.time() if q.get("on") == "1" else 0.0
                    return self._send(200, b'{"ok":true}')
                if method == "GET" and action == "":
                    return self._send(200, _PAGE.encode("utf-8"), "text/html")
                if method == "GET" and action == "clip" and s is not None and len(parts) > 2:
                    data = s.clip(parts[2])
                    if data is None:
                        return self._send(404, b'{"error":"no clip"}')
                    if len(parts) > 3:  # /clip/<n>/meta  or  /clip/<n>/<k>: small pieces, each like a /state request
                        size, chunk = len(data), CLIP_CHUNK
                        n_parts = max(1, -(-size // chunk))
                        if parts[3] == "meta":
                            return self._send(200, json.dumps({"size": size, "chunk": chunk, "parts": n_parts}).encode())
                        if not parts[3].isdigit() or int(parts[3]) >= n_parts:
                            return self._send(404, b'{"error":"no such part"}')
                        k = int(parts[3])
                        return self._send(200, data[k * chunk:(k + 1) * chunk], "application/octet-stream")
                    return self._send(200, data, "audio/wav")
                if s is None:
                    return self._send(200, json.dumps({"label": "No hay ninguna comparación abierta", "side": None,
                                                       "switches": 0, "changes": [], "decision": "-"}).encode())
                try:
                    if method == "POST" and action in ("switch", "toggle", "decide"):
                        ctx = panel._lock if panel._lock is not None else threading.RLock()
                        with ctx:
                            if action == "switch":
                                s.switch(q.get("side", "B"))
                            elif action == "toggle":
                                s.toggle()
                            else:
                                s.decide(q.get("keep", "B"))
                    elif not (method == "GET" and action == "state"):
                        return self._send(404, b'{"error":"unknown action"}')
                    return self._send(200, json.dumps(s.public(), ensure_ascii=False, default=str).encode("utf-8"))
                except Exception as e:  # shown in the panel, never kills the server
                    return self._send(400, json.dumps({"error": str(e), **s.public()}, default=str).encode("utf-8"))

            def do_GET(self) -> None:
                self._route("GET")

            def do_POST(self) -> None:
                self._route("POST")

        class _Server(ThreadingHTTPServer):
            daemon_threads = True
            request_queue_size = 128  # the default backlog (5) drops connections when the tab asks for several at once

        self.httpd = _Server(("127.0.0.1", port), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="neocp-ab-panel", daemon=True)
        self.thread.start()

    def is_playing(self, max_age: float = 4.0) -> bool:
        """True while a panel tab is playing its loop (heartbeat every 1.5 s). The loop comes out of the same
        audio device Cubase is recorded from, so recording at that moment would capture it."""
        return (time.time() - self._playing_at) < max_age

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/{self.token}/"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
