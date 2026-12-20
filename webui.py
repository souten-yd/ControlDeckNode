#!/usr/bin/env python3
"""ControlDeck ノードの代理の手元の Web 画面（0.4.0〜）。芯（nodeagent.py）とは別のプロセスで、開いたときだけ起きる。標準ライブラリだけ。

起こし方: systemd --user の socket 起動（controldeck-node-ui.socket が 127.0.0.1:8794 で待ち、最初の接続でこのプロセスを起こす）。
使われない時間が 5 分（--idle）続いたら自分で終わる（次に開かれたらまた起きる）。unit の MemoryMax=64M。芯はこのファイルを読み込まない。
芯とは ctl.sock（unix socket・0600）だけで話す。芯が受けるのは決まった要求（窓を開く・状態を読む・機器を切る・主にする）だけ。画面が落ちても芯に影響しない。

守り（127.0.0.1 だけで待ち受ける画面でも、同じ機械のブラウザ・ほかの利用者のプロセスから狙われうる）:
- Host が 127.0.0.1:<口>・localhost:<口> でなければ 403（DNS rebinding）。
- 同じ機械のほかの利用者の接続は 403（/proc/net/tcp の接続の持ち主の uid を、自分の uid と照らす）。
- 書き換えの要求（POST）は Origin の検査と CSRF の token（ページに埋める・SameSite=Strict の cookie と同じ値でなければ 403）。
- 推論 PC 用の鍵（Authorization の API キー）は画面のログインに使わない・画面は鍵を扱わない。
- 外部の CDN・フォント・スクリプトを読まない（CSP は自分だけ）。表示は textContent だけ（ゲーム名などを HTML として解釈しない）。
"""
from __future__ import annotations

import hmac
import http.server
import json
import os
import socket
import sys
import time

DEFAULT_PORT = 8794
IDLE_S = 300.0
BODY_MAX = 65536
ROLES = ("primary", "controller", "user")


def ctl_path(cfg: dict) -> str:
    """芯の ctl.sock の場所（nodeagent.ctl_path と同じ規則。試験が一致を確かめる）。"""
    if cfg.get("ctl_sock"):
        return os.path.expanduser(str(cfg["ctl_sock"]))
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return os.path.join(xdg, "controldeck-node", "ctl.sock")
    return os.path.join(os.path.expanduser(str(cfg.get("state_dir", "~/.local/share/controldeck-node"))), "run", "ctl.sock")


def load_cfg(path: str) -> dict:
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def ctl_call(cfg: dict, req: dict, timeout: float = 3.0) -> dict | None:
    """芯へ決まった要求を 1 つ。芯が動いていなければ None。"""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(ctl_path(cfg))
            s.sendall(json.dumps(req).encode() + b"\n")
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        out = json.loads(buf)
        return out if isinstance(out, dict) else None
    except (OSError, ValueError):
        return None


def peer_uid_ok(addr: tuple, port: int, uid: int, tcp_path: str = "/proc/net/tcp") -> bool:
    """この接続（addr = 相手の (ip, port)）の持ち主が自分の uid か。/proc/net/tcp と tcp6（IPv4 射影）で（相手の ip:port → 画面の 127.0.0.1:口）の行を探す。
    見つからない・読めない・形が分からないときは断る（fail closed。同じ機械の別の利用者を断る守りが、見つからない場合に抜けない）。"""
    try:
        packed = "".join(f"{int(x):02X}" for x in reversed(str(addr[0]).split(".")))
        if len(packed) != 8:
            return False
        want = (("", tcp_path), ("0000000000000000FFFF0000", tcp_path + "6"))
        for prefix, path in want:
            local, remote = f"{prefix}{packed}:{int(addr[1]):04X}", f"{prefix}0100007F:{int(port):04X}"
            try:
                with open(path) as f:
                    next(f, None)
                    for line in f:
                        cols = line.split()
                        if len(cols) > 7 and cols[1] == local and cols[2] == remote:
                            return int(cols[7]) == uid
            except OSError:
                continue
    except (ValueError, IndexError, TypeError):
        return False
    return False


REASON_JA = {"gaming": "ゲーム中", "streaming": "配信中（SteamShine）", "manual": "手動で「使わない」", "loading": "モデルを読み込み中",
             "server_down": "推論サーバが動いていません", "not_installed": "推論の部品がまだ置かれていません", "power": "電源の操作中"}

PAGE = """<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ControlDeck ノード</title>
<style nonce="__NONCE__">
:root{color-scheme:light dark;--fg:#1c2128;--bg:#f6f7f9;--card:#fff;--mut:#5b6573;--acc:#1f6feb;--ok:#1a7f37;--warn:#b35900;--line:#d8dde3}
@media (prefers-color-scheme:dark){:root{--fg:#e6edf3;--bg:#0f1318;--card:#171c23;--mut:#9aa5b1;--acc:#4493f8;--ok:#3fb950;--warn:#e3a008;--line:#2b333d}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.6 system-ui,"Noto Sans JP",sans-serif}
main{max-width:640px;margin:0 auto;padding:20px 16px 40px}h1{font-size:20px;margin:4px 0 16px}h2{font-size:16px;margin:0 0 10px}
section{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin-bottom:16px}
button,select{font:inherit;padding:8px 14px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--fg)}
button.primary{background:var(--acc);border-color:var(--acc);color:#fff;font-weight:600}button:disabled{opacity:.5}
.code{font:700 44px/1.2 ui-monospace,monospace;letter-spacing:.18em;margin:12px 0 4px}.fp{font:15px ui-monospace,monospace;word-break:break-all}
.mut{color:var(--mut);font-size:14px}.row{display:flex;justify-content:space-between;gap:12px;padding:5px 0;border-bottom:1px solid var(--line)}.row:last-child{border:0}
.row b{font-weight:600;text-align:right;word-break:break-word}.ok{color:var(--ok)}.warn{color:var(--warn)}.hide{display:none}.mt{margin-top:8px}.bar{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
</style></head><body><main>
<h1>ControlDeck ノード</h1>
<div id="down" class="hide"><section><b class="warn">代理（芯）が動いていません。</b><div class="mut">端末で: systemctl --user start controldeck-node</div></section></div>
<section><h2>つなぐ</h2>
<div class="bar"><label class="mut" for="role">つなぐ機器の役割</label>
<select id="role"><option value="user">利用者（推論と状態の確認だけ）</option><option value="controller">司令塔の候補（状態・推論・診断の読み）</option><option value="primary">主の司令塔（全部の操作）</option></select>
<button id="pair" class="primary">6 桁を出す</button></div>
<div id="pairbox" class="hide"><div class="code" id="code"></div>
<div class="mut">残り <b id="left"></b>・1 回だけ・開き直すと前の番号は無効</div>
<div class="mut mt">証明書の指紋（先頭 8 バイト）</div><div class="fp" id="fp"></div>
<div class="mut mt">ControlDeck の「設定 → 別の機械 → 機械を追加」で、この 6 桁を入れ、指紋が同じか見比べてください。</div></div>
<div id="pairmsg" class="warn"></div></section>
<section><h2>今の状態</h2><div id="state"><span class="mut">読み込み中…</span></div></section>
<section><h2>つないである機器</h2><div id="clients"><span class="mut">読み込み中…</span></div>
<div class="mut mt" id="intro"></div></section>
<section><h2>モデルの保存</h2>
<div id="mc"><span class="mut">読み込み中…</span></div>
<div class="bar mt"><label class="mut" for="mcurl">共有の住所（model-share）</label><input id="mcurl" size="28" placeholder="192.168.68.10:8789">
<label class="mut" for="mcmax">上限（GB・0 は自動）</label><input id="mcmax" size="5" type="number" min="0">
<label class="mut"><input id="mcevict" type="checkbox"> 古い物から自動で消す</label><label class="mut"><input id="mcgame" type="checkbox"> ゲーム中も取る（帯域を絞る）</label>
<button id="mcsave">保存</button></div>
<div id="mcmsg" class="warn"></div>
<div class="bar mt"><button id="mclist">共有から取るモデルを選ぶ</button></div>
<div id="mcremote" class="mt"></div></section>
</main>
<script nonce="__NONCE__">
const TOKEN="__TOKEN__";
const $=id=>document.getElementById(id);
const REASON={gaming:"ゲーム中",streaming:"配信中（SteamShine）",manual:"手動で「使わない」",loading:"モデルを読み込み中",server_down:"推論サーバが動いていません",not_installed:"推論の部品がまだ置かれていません",power:"電源の操作中"};
const ROLE={primary:"主の司令塔",controller:"司令塔の候補",user:"利用者"};
let deadline=0;
async function api(path,body){
  const opt=body===undefined?{}:{method:"POST",headers:{"Content-Type":"application/json","X-CSRF-Token":TOKEN},body:JSON.stringify(body)};
  const r=await fetch(path,opt);
  if(r.status===403&&body!==undefined){$("pairmsg").textContent="ページが古くなりました。再読み込みします。";setTimeout(()=>location.reload(),1200);}
  return r.json();
}
function row(parent,k,v,cls){const d=document.createElement("div");d.className="row";const a=document.createElement("span");a.textContent=k;const b=document.createElement("b");b.textContent=v;if(cls)b.className=cls;d.append(a,b);parent.append(d);}
function fmt(s){s=Math.max(0,Math.round(s));return Math.floor(s/60)+"分"+String(s%60).padStart(2,"0")+"秒";}
function render(j){
  $("down").className=j.core?"hide":"";
  if(!j.core)return;
  const st=j.status,box=$("state");box.textContent="";
  const reason=st.reason;
  row(box,"使えるか",st.busy?"使えません（"+(REASON[reason]||reason||"")+"）":"使えます",st.busy?"warn":"ok");
  row(box,"ゲーム",st.game?(st.game.name||st.game.app_id):"なし");
  row(box,"配信",reason==="streaming"?"配信中":"なし");
  const g=st.gpu||{};row(box,"GPU",g.vendor?(g.vendor+"・使用 "+(g.busy_percent??"?")+"%・VRAM "+(g.vram_used_mb??"?")+"/"+(g.vram_total_mb??"?")+" MB"):"不明");
  const sv=st.server||{};row(box,"モデル",(sv.loaded&&sv.loaded.length)?sv.loaded.join("、"):"読み込んでいません");
  row(box,"再開までの残り",st.resume_in_s!=null?fmt(st.resume_in_s):"—");
  row(box,"版",st.node.agent_version);
  if(j.last_yield)row(box,"最後の明け渡し",j.last_yield.total_s+" 秒（"+j.last_yield.at+"）");
  const cl=$("clients");cl.textContent="";
  (j.clients||[]).forEach(c=>{
    const d=document.createElement("div");d.className="row";const a=document.createElement("span");a.textContent=c.name+"（"+ROLE[c.role]+"）";
    const b=document.createElement("span");
    if(c.role!=="primary"){
      const p=document.createElement("button");p.textContent="主にする";p.onclick=()=>act("promote",c);
      const x=document.createElement("button");x.textContent="切る";x.onclick=()=>act("revoke",c);b.append(p," ",x);
    }
    d.append(a,b);cl.append(d);});
  $("intro").textContent="機器の紹介: "+(j.allow_introductions?"許す（紹介の口は次の版）":"許さない");
  if(!j.pair.open&&Date.now()>deadline)$("pairbox").className="hide";
}
async function act(op,c){
  if(!confirm(c.name+" を"+(op==="revoke"?"切ります":"主の司令塔にします（今の主は「司令塔の候補」に下がります）")+"。よろしいですか"))return;
  const j=await api("/api/"+op,{id:c.id});if(!j.ok)$("pairmsg").textContent="できませんでした: "+(j.error||"");refresh();
}
async function refresh(){if(document.hidden)return;try{render(await api("/api/state"));}catch(e){}}
$("pair").onclick=async()=>{
  $("pairmsg").textContent="";
  const j=await api("/api/pair",{role:$("role").value});
  if(!j.ok){$("pairmsg").textContent=j.error==="core_down"?"代理（芯）が動いていません。":"窓を開けませんでした: "+(j.error||"");return;}
  $("code").textContent=j.code.slice(0,3)+" "+j.code.slice(3);$("fp").textContent=j.fingerprint||"（TLS なし）";
  deadline=Date.now()+j.expires_in*1000;$("pairbox").className="";tick();
};
function tick(){const s=(deadline-Date.now())/1000;if(s<=0){$("pairbox").className="hide";$("code").textContent="";return;}$("left").textContent=fmt(s);setTimeout(tick,500);}
function gb(n){return (n/1e9).toFixed(1)+" GB";}
function ago(t){if(!t)return "—";const s=Math.max(0,Date.now()/1000-t);return s<3600?Math.round(s/60)+" 分前":s<172800?Math.round(s/3600)+" 時間前":Math.round(s/86400)+" 日前";}
let mcInit=false;
function button(label,fn){const b=document.createElement("button");b.textContent=label;b.onclick=fn;return b;}
function renderMc(j){
  const box=$("mc");box.textContent="";
  if(!j||j.error){box.textContent="読めません: "+(j&&j.error||"");return;}
  const st=j.settings;
  if(!mcInit){$("mcurl").value=st.share_url||"";$("mcmax").value=st.max_gb||0;$("mcevict").checked=!!st.auto_evict;$("mcgame").checked=!!st.fetch_while_gaming;mcInit=true;}
  row(box,"保存の上限",gb(j.limit_bytes)+(j.limit_source==="auto"?"（自動）":""));
  row(box,"使っている量（共有から取った分）",gb(j.managed_bytes));
  if(j.disk)row(box,"ディスクの空き",gb(j.disk.free_bytes));
  const job=j.job||{};
  if(job.state==="running"||(j.queue||[]).length){
    const pct=job.bytes_total?Math.floor(100*job.bytes_done/job.bytes_total):0;
    row(box,"取得",(job.state==="paused"?"一時停止（"+({inference:"推論の依頼が走っている",gaming:"ゲーム中",streaming:"配信中",power:"電源の操作中",manual:"手動で使わない設定"}[job.paused_reason]||job.paused_reason||"")+"）":"取得中 "+pct+"%")+(job.message?"・"+job.message:"")+"・順番待ち "+(j.queue||[]).length+(job.priority&&String(job.priority.io).startsWith("unavailable")?"・IO の優先度を下げられていません":""),"warn");
    const c=document.createElement("div");c.append(button("取り消す",async()=>{await api("/api/cache/cancel",{});refreshMc();}));box.append(c);
  }else if(job.state==="error"){row(box,"前回の取得","失敗: "+(job.message||""),"warn");}
  (j.items||[]).forEach(it=>{
    const d=document.createElement("div");d.className="row";const a=document.createElement("span");
    a.textContent=it.name+"（"+gb(it.size)+"・最後に使った "+ago(it.last_used_at)+(it.loaded?"・使用中":"")+(it.in_use?"・設定が使っています":"")+(it.origin==="manual"?"・手で置いた":"")+(it.verified===false?"・照合なし":"")+")";
    const b=document.createElement("span");
    if(it.origin==="share"){
      b.append(button(it.pinned?"固定を外す":"固定",async()=>{await api("/api/cache/pin",{id:it.id,pinned:!it.pinned});refreshMc();}));
      if(!it.loaded&&!it.in_use)b.append(" ",button("消す",async()=>{if(confirm(it.name+" を消します。よろしいですか")){const r=await api("/api/cache/remove",{id:it.id});if(r.error)$("mcmsg").textContent=r.error;refreshMc();}}));
    }else b.textContent=it.pinned?"固定":"";
    d.append(a,b);box.append(d);});
}
async function refreshMc(){if(document.hidden)return;try{renderMc(await api("/api/cache"));}catch(e){}}
$("mcsave").onclick=async()=>{
  const r=await api("/api/cache/settings",{share_url:$("mcurl").value.trim(),max_gb:Number($("mcmax").value||0),auto_evict:$("mcevict").checked,fetch_while_gaming:$("mcgame").checked});
  $("mcmsg").textContent=r.error?("できませんでした: "+r.error):(r.warning||"保存しました");refreshMc();
};
$("mclist").onclick=async()=>{
  const box=$("mcremote");box.textContent="読み込み中…";
  const r=await api("/api/cache/remote");box.textContent="";
  if(r.error){box.textContent="共有を読めません: "+r.error;return;}
  (r.units||[]).forEach(u=>{
    const d=document.createElement("div");d.className="row";const a=document.createElement("span");a.textContent=u.label+"（"+gb(u.size)+"・"+u.root+(u.kind==="folder"?"・フォルダ":u.kind==="file"?"・1 ファイル（共通の物つき）":"")+"）";
    const b=button("取る",async()=>{const q=await api("/api/cache/fetch",u.kind==="folder"?{root:u.root,dir:u.dir}:{root:u.root,paths:u.paths});$("mcmsg").textContent=q.error?("できませんでした: "+q.error):"順番待ちに入れました";refreshMc();});
    d.append(a,b);box.append(d);});
};
refreshMc();setInterval(refreshMc,3000);
refresh();setInterval(refresh,3000);document.addEventListener("visibilitychange",refresh);
</script></body></html>
"""


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    timeout = 5
    server_version = "controldeck-node-ui"
    sys_version = ""

    def log_message(self, *a):
        pass

    # ---- 守り
    def _deny(self, why: str) -> None:
        self._send(403, {"ok": False, "error": why})

    def _checks(self, post: bool) -> bool:
        s = self.server
        if self.headers.get("Host", "") not in s.hosts:
            self._deny("bad_host")
            return False
        if not s.peer_ok(self.client_address, s.port):
            self._deny("other_user")
            return False
        origin = self.headers.get("Origin")
        if post or origin is not None:
            if origin not in s.origins:
                self._deny("bad_origin")
                return False
        if post:
            cookie = ""
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == "cdn_csrf":
                    cookie = v
            sent = self.headers.get("X-CSRF-Token", "")
            if not (sent and cookie and hmac.compare_digest(sent.encode(), s.csrf.encode()) and hmac.compare_digest(cookie.encode(), s.csrf.encode())):
                self._deny("bad_csrf")
                return False
        return True

    def _send(self, code: int, obj=None, *, body: bytes | None = None, ctype="application/json; charset=utf-8", extra=None) -> None:
        data = body if body is not None else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _json(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > BODY_MAX:
                return {}
            data = json.loads(self.rfile.read(n) or b"{}")
            return data if isinstance(data, dict) else {}
        except (ValueError, OSError):
            return {}

    # ---- 道
    def do_GET(self) -> None:
        self.server.last_activity = time.monotonic()
        if not self._checks(False):
            return
        s = self.server
        if self.path == "/":
            nonce = os.urandom(12).hex()
            page = PAGE.replace("__NONCE__", nonce).replace("__TOKEN__", s.csrf).encode()
            csp = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; "
                   "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
            return self._send(200, body=page, ctype="text/html; charset=utf-8",
                              extra={"Set-Cookie": f"cdn_csrf={s.csrf}; Path=/; SameSite=Strict; HttpOnly", "Content-Security-Policy": csp})
        if self.path in ("/api/cache", "/api/cache/remote"):
            return self._cache(self.path[len("/api/cache"):].strip("/") or "state", {})
        if self.path == "/api/state":
            r = ctl_call(s.cfg, {"op": "status"})
            return self._send(200, {"core": False} if not r or not r.get("ok") else {**r, "core": True})
        self._send(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        self.server.last_activity = time.monotonic()
        if not self._checks(True):
            return
        s, body = self.server, self._json()
        if self.path.startswith("/api/cache/"):
            return self._cache(self.path[len("/api/cache/"):], body)
        if self.path == "/api/pair":
            role = body.get("role", "user")
            if role not in ROLES:
                return self._send(400, {"ok": False, "error": "bad_role"})
            r = ctl_call(s.cfg, {"op": "pair_open", "role": role})
        elif self.path in ("/api/revoke", "/api/promote"):
            r = ctl_call(s.cfg, {"op": self.path[5:], "id": str(body.get("id") or "")[:32]})
        else:
            return self._send(404, {"ok": False, "error": "not_found"})
        if r is None:
            return self._send(200, {"ok": False, "error": "core_down"})
        self._send(200, r)

    def _cache(self, sub: str, body: dict) -> None:
        """モデルの保存の画面。台帳・設定・順番待ちのファイルを直に読み書きする（同じ利用者・loopback だけ。芯を通さない）。"""
        import modelcache

        cfg = dict(self.server.cfg)
        cfg.setdefault("_config_path", os.path.expanduser(self.server.cfg_path))
        ctx = modelcache.Ctx(cfg)
        try:
            if sub == "state":
                return self._send(200, modelcache.state(ctx))
            if sub == "remote":
                base = modelcache.settings(ctx)["share_url"]
                if not base:
                    raise modelcache.CacheError("no_share_url", "共有の住所を設定してください")
                return self._send(200, {"units": modelcache.units(modelcache.fetch_listing(base)), "share_url": base})
            if sub == "settings":
                new = modelcache.save_settings(ctx, body)
                warn = ""
                try:
                    modelcache.enforce(ctx)
                except modelcache.CacheError as e:
                    warn = e.message
                return self._send(200, {"settings": new, "warning": warn})
            if sub == "pin":
                modelcache.set_pin(ctx, str(body.get("id") or ""), bool(body.get("pinned", True)))
                return self._send(200, {"ok": True})
            if sub == "fetch":
                return self._send(200, {"item": modelcache.enqueue(ctx, body, "webui")})
            if sub == "cancel":
                return self._send(200, {"cancelled": modelcache.cancel(ctx, str(body.get("item_id") or ""))})
            if sub == "remove":
                return self._send(200, {"freed_bytes": modelcache.remove_item(ctx, str(body.get("id") or ""), "webui")})
        except modelcache.CacheError as e:
            return self._send(200, {"error": e.message, "code": e.code})
        self._send(404, {"ok": False, "error": "not_found"})

    def do_PUT(self) -> None:
        self._send(405, {"ok": False, "error": "method"})

    do_DELETE = do_PATCH = do_PUT


class UiServer(http.server.HTTPServer):
    allow_reuse_address = True

    def __init__(self, sock: socket.socket | None, port: int, cfg: dict, peer_ok=peer_uid_ok) -> None:
        if sock is None:
            super().__init__(("127.0.0.1", port), Handler)
        else:                                   # socket 起動: systemd が渡した待ち受けをそのまま使う
            super().__init__(sock.getsockname(), Handler, bind_and_activate=False)
            self.socket.close()
            self.socket = sock
            self.server_address = sock.getsockname()
        self.port = self.server_address[1]
        self.cfg = cfg
        self.cfg_path = "~/.config/controldeck-node/config.json"
        self.peer_ok = lambda addr, p: peer_ok(addr, p, os.getuid())
        self.csrf = os.urandom(16).hex()
        self.hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        self.origins = {f"http://{h}" for h in self.hosts}
        self.last_activity = time.monotonic()
        self.timeout = 1.0


def serve_until_idle(srv: UiServer, idle_s: float, clock=time.monotonic) -> float:
    """要求を処理し、最後の要求から idle_s たったら戻る（プロセスは終わる）。戻り値は最後の要求からの秒。"""
    srv.last_activity = clock()
    while True:
        srv.handle_request()
        idle = clock() - srv.last_activity
        if idle >= idle_s:
            return idle


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    def opt(name: str, default: str) -> str:
        if name in args:
            i = args.index(name)
            return args[i + 1] if i + 1 < len(args) else default
        return default

    cfg = load_cfg(opt("--config", "~/.config/controldeck-node/config.json"))
    sock = None
    if os.environ.get("LISTEN_PID") == str(os.getpid()) and os.environ.get("LISTEN_FDS") == "1":
        sock = socket.socket(fileno=3)
    srv = UiServer(sock, int(opt("--port", str(DEFAULT_PORT))), cfg)
    srv.cfg_path = opt("--config", srv.cfg_path)
    serve_until_idle(srv, float(opt("--idle", str(IDLE_S))))
    srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
