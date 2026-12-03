#!/usr/bin/env python3
"""ControlDeck ノードの代理（SteamOS のゲーム用 PC 向け。標準ライブラリだけ）。

1 つのプロセスが、手元の llama-server を起こす・止める・見張り、外への口は 1 つだけ（鍵つき・TLS）。
- /v1/*  : 手元の llama-server（127.0.0.1）へ中継。busy のときは 503（X-Node-Busy）で断る。
- /status・/health : この代理が自分で答える（形は README.md「/status の形」）。
- ゲーム中の見張り（既定 2 秒ごと）: ゲーム中なら busy にし、走っている依頼を中断し、llama-server を止めて GPU を空ける。
  ゲームが終わって resume_delay（既定 120 秒）待ち、起こし直して読み込みが済んだら busy を外す。
- 手動の「使わない」: POST /control/disable・/control/enable、または state_dir/disabled というファイル 1 つ。
鍵は Authorization: Bearer <鍵>。設定には sha256 だけ保存する（鍵は genkey で 1 度だけ表示）。
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import http.server
import json
import os
import secrets
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gamedetect  # noqa: E402

__version__ = "0.1.0"  # 版の置き場はここ 1 か所（packaging/package.py と Release のタグ node-agent-v<版> がこれを読む）
VERSION = __version__
SCHEMA = "controldeck-node/1"
HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "proxy-authorization", "proxy-authenticate", "host"}

DEFAULTS: dict = {
    "node_id": "steamos-pc",
    "kind": "steamos-vulkan",                 # steamos-vulkan | steamos-rocm | linux-cuda
    "listen_host": "0.0.0.0",
    "listen_port": 8791,
    "tls": "self-signed",                     # self-signed | off（off は loopback か trusted_tunnel=true のときだけ）
    "trusted_tunnel": False,                  # WireGuard/Tailscale の中だけで聞くとき true（TLS なしを許す）
    "state_dir": "~/.local/share/controldeck-node",
    "api_key_sha256": "",
    "poll_interval": 2.0,
    "resume_delay": 120.0,
    "enter_polls": 2,                         # 何回続けて見えたら「ゲーム中」にするか
    "start_timeout": 600.0,                   # モデルの読み込みの上限
    "stop_timeout": 15.0,
    "gpu_vendor": "auto",
    "game": {"ignore_app_ids": [], "extra_game_patterns": [], "steam_library_dirs": ["~/.local/share/Steam/steamapps"],
             "fdinfo": {"enabled": False, "min_vram_mb": 1024, "exclude_comm": []}},
    # llama-swap（MIT）を llama-server の前に置き、モデル名で読み込み・入れ替えをさせる。自前では入れ替えを書かない。
    "swap": {"binary": "~/controldeck-node/bin/llama-swap", "port": 8081,
             "hold_seconds": 300,                # 切り替えた直後に保つ時間。この間の別モデルの依頼は busy_switching で断る
             "switch_wait": 600,                 # 切り替え中の依頼を待たせる上限（秒）
             "preload": "",                      # 起動（復帰）後に先に読み込むモデル。済むまで busy=loading
             "switch_cost_seconds": 60,          # /status の switch_cost の目安（実測で直す）
             "extra_yaml": ""},                  # llama-swap の設定へそのまま足す（matrix で複数同時など）
    "llama": {"binary": "~/controldeck-node/llama.cpp/build/bin/llama-server", "parallel": 2, "ctx": 16384, "ngl": 99,
              "extra_args": []},
    "models_dir": "~/controldeck-node/models",   # *.gguf は全部「置いてあるモデル」（別名はファイル名）
    "models": {},                                # 別名 → {"file", "ctx", "parallel", "extra_args"}（上書き）
}


def deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = deep_merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def load_config(path: str | os.PathLike) -> dict:
    p = Path(path).expanduser()
    return deep_merge(DEFAULTS, json.loads(p.read_text(encoding="utf-8")) if p.exists() else {})


def is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "::1", "localhost")


def validate_config(cfg: dict) -> list[str]:
    problems = []
    if not cfg["api_key_sha256"]:
        problems.append("鍵がありません（nodeagent.py genkey で作る）")
    if cfg["tls"] == "off" and not (is_loopback(cfg["listen_host"]) or cfg["trusted_tunnel"]):
        problems.append("TLS なしで聞けるのは loopback か trusted_tunnel=true（WireGuard/Tailscale の中）のときだけ")
    if not available_models(cfg):
        problems.append("置いてあるモデルがありません（models_dir の *.gguf か models の設定）")
    return problems


def available_models(cfg: dict) -> dict[str, dict]:
    """置いてあるモデル。別名 → {file, ctx, parallel, extra_args}。models_dir の *.gguf（別名はファイル名）と設定の models。"""
    out: dict[str, dict] = {}
    d = Path(cfg["models_dir"]).expanduser()
    base = {"ctx": cfg["llama"]["ctx"], "parallel": cfg["llama"]["parallel"], "extra_args": []}
    if d.is_dir():
        for f in sorted(d.glob("*.gguf")):
            out[f.stem] = {**base, "file": str(f)}
    for alias, m in cfg["models"].items():
        f = Path(os.path.expanduser(m.get("file", ""))) if m.get("file") else None
        if f is not None and not f.is_absolute():
            f = d / f
        if f is not None and f.exists():
            out[alias] = {**base, **m, "file": str(f)}
    return out


def swap_yaml(cfg: dict) -> str:
    """llama-swap の設定（models の cmd は ${PORT} を llama-swap が割り当てる）。ttl は 0（自動では外さない）。"""
    ll = cfg["llama"]
    lines = ["healthCheckTimeout: %d" % int(cfg["start_timeout"]), "models:"]
    for alias, m in available_models(cfg).items():
        cmd = [os.path.expanduser(ll["binary"]), "--host", "127.0.0.1", "--port", "${PORT}", "-m", m["file"],
               "--parallel", str(m["parallel"]), "-c", str(m["ctx"]), "-ngl", str(ll["ngl"]), "--alias", alias, "--metrics",
               *ll["extra_args"], *m["extra_args"]]
        lines += [f'  {json.dumps(alias)}:', "    ttl: 0", "    cmd: |"] + ["      " + " ".join(json.dumps(c) if " " in c else c for c in cmd)]
    if cfg["swap"]["extra_yaml"]:
        lines.append(cfg["swap"]["extra_yaml"])
    return "\n".join(lines) + "\n"


def key_ok(cfg: dict, header: str | None) -> bool:
    if not header or not header.lower().startswith("bearer ") or not cfg["api_key_sha256"]:
        return False
    given = hashlib.sha256(header[7:].strip().encode()).hexdigest()
    return hmac.compare_digest(given, cfg["api_key_sha256"])


class Aborted(Exception):
    pass


class Inflight:
    """走っている依頼の登録。abort_all で上流の接続を切り、待っている読みを起こす。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[int, dict] = {}
        self._n = 0

    def add(self, conn: http.client.HTTPConnection) -> int:
        with self._lock:
            self._n += 1
            # getresponse() が接続を閉じ扱いにしても止められるよう、ソケットを控えておく
            self._items[self._n] = {"conn": conn, "sock": conn.sock, "aborted": None}
            return self._n

    def remove(self, token: int) -> None:
        with self._lock:
            self._items.pop(token, None)

    def aborted(self, token: int) -> str | None:
        with self._lock:
            item = self._items.get(token)
            return item["aborted"] if item else None

    def count(self) -> int:
        with self._lock:
            return len(self._items)

    def abort_all(self, reason: str) -> int:
        with self._lock:
            items = list(self._items.values())
            for it in items:
                it["aborted"] = reason
        for it in items:
            try:
                if it["sock"] is not None:
                    it["sock"].shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                it["conn"].close()
            except OSError:
                pass
        return len(items)


class Supervisor:
    """llama-server と busy の状態を持つ。tick() を poll_interval ごとに呼ぶ（試験は時刻と /proc の根を差し替えて呼ぶ）。"""

    def __init__(self, cfg: dict, proc_root: str = "/proc", sys_root: str = "/sys", clock=time.time, popen=subprocess.Popen,
                 http_get=None) -> None:
        self.cfg = cfg
        self.proc_root, self.sys_root, self.clock, self.popen = proc_root, sys_root, clock, popen
        self.http_get = http_get or self._http_get
        self.inflight = Inflight()
        self.state_dir = Path(cfg["state_dir"]).expanduser()
        self.proc: subprocess.Popen | None = None
        self.server_state = "stopped"         # stopped | starting | running | stopping
        self.started_at = 0.0
        self.game: gamedetect.Game | None = None   # 「ゲーム中」と確定した相手
        self.game_since: float | None = None
        self.last_game_seen = 0.0
        self._seen = 0
        self._manual_api = False
        self.loaded: tuple[str, ...] = ()          # 読み込み済みのモデル（llama-swap の /running）
        self.switched_at = 0.0                     # 読み込み済みの集合が変わった時刻（保つ時間の起点）
        self._preloading = False
        self.waiting_for: dict[int, str] = {}      # 切り替え待ちの依頼 → モデル名
        self.last_error: str | None = None
        self.lock = threading.RLock()

    # ---- 手動の使わない
    @property
    def disabled_file(self) -> Path:
        return self.state_dir / "disabled"

    def manual_disabled(self) -> bool:
        return self._manual_api or self.disabled_file.exists()

    def set_manual(self, off: bool) -> None:
        with self.lock:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            if off:
                self.disabled_file.write_text("1")
            else:
                self.disabled_file.unlink(missing_ok=True)
            self._manual_api = False
        self.tick()

    # ---- 上流（llama-server）
    def _http_get(self, path: str, timeout: float = 2.0):
        c = http.client.HTTPConnection("127.0.0.1", self.cfg["swap"]["port"], timeout=timeout)
        try:
            c.request("GET", path)
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()

    def _build_cmd(self) -> list[str]:
        return [os.path.expanduser(self.cfg["swap"]["binary"]), "-config", str(self.state_dir / "llama-swap.yaml"),
                "-listen", f"127.0.0.1:{self.cfg['swap']['port']}"]

    def _start(self) -> None:
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            (self.state_dir / "llama-swap.yaml").write_text(swap_yaml(self.cfg))
            self.proc = self.popen(self._build_cmd(), stdin=subprocess.DEVNULL, start_new_session=True,
                                   stdout=open(self._log_path(), "ab"), stderr=subprocess.STDOUT)
            self.server_state, self.started_at, self.last_error = "starting", self.clock(), None
            self.loaded, self.switched_at = (), 0.0
        except OSError as exc:
            self.proc, self.server_state, self.last_error = None, "stopped", f"起動できません: {exc}"

    def _log_path(self) -> Path:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        return self.state_dir / "llama-server.log"

    def _stop(self) -> None:
        p = self.proc
        self.server_state = "stopping"
        if p is not None and p.poll() is None:
            try:   # 先に全モデルを外させる（子の llama-server まで確実に止める）。届かなくても続ける
                self.http_get_post("/api/models/unload")
            except (OSError, AttributeError):
                pass
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except (OSError, AttributeError):
                p.terminate()
            deadline = time.monotonic() + self.cfg["stop_timeout"]
            while p.poll() is None and time.monotonic() < deadline:
                time.sleep(0.1)
            if p.poll() is None:  # TERM で止まらなければ KILL（自分の子だけ）
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except (OSError, AttributeError):
                    p.kill()
                p.wait(timeout=5)
        self.proc, self.server_state = None, "stopped"
        self.loaded, self.switched_at = (), 0.0

    def http_get_post(self, path: str) -> None:
        c = http.client.HTTPConnection("127.0.0.1", self.cfg["swap"]["port"], timeout=3)
        try:
            c.request("POST", path)
            c.getresponse().read()
        finally:
            c.close()

    def refresh_loaded(self, now: float) -> None:
        """llama-swap の /running から読み込み済みを知る。集合が変わったら切り替えの時刻を記録する。"""
        try:
            code, body = self.http_get("/running")
            data = json.loads(body) if code == 200 else {}
        except (OSError, ValueError):
            return
        items = data.get("running", []) if isinstance(data, dict) else data
        names = tuple(sorted(i["model"] for i in items if isinstance(i, dict) and i.get("state", "ready") == "ready" and "model" in i))
        if names != self.loaded:
            if set(names) - set(self.loaded):
                self.switched_at = now
            self.loaded = names

    # ---- 見張り
    def tick(self) -> None:
        with self.lock:
            now = self.clock()
            found = gamedetect.detect_game(self.cfg["game"], self.proc_root)
            if found:
                self.last_game_seen = now
                self._seen += 1
                if self.game is None and self._seen >= self.cfg["enter_polls"]:
                    self.game, self.game_since = found, now
                    # 新しい依頼を断る（status が busy になる）→ 走っている依頼を中断 → llama-server を止めて VRAM を空ける
                    self.inflight.abort_all("gaming")
                    if self.proc is not None:
                        self._stop()
                elif self.game is not None:
                    self.game = found
            else:
                self._seen = 0
                if self.game is not None and now - self.last_game_seen >= self.cfg["resume_delay"]:
                    self.game, self.game_since = None, None
            want = self.game is None and not self.manual_disabled()
            if not want:
                if self.proc is not None:
                    if self.manual_disabled() and self.game is None:
                        self.inflight.abort_all("manual")
                    self._stop()
                return
            if self.proc is None:
                self._start()
            elif self.proc.poll() is not None:
                self.last_error = f"llama-server が終了しました（コード {self.proc.returncode}）"
                self.proc, self.server_state = None, "stopped"   # 次の tick で起こし直す
            elif self.server_state == "starting":
                try:
                    status, _ = self.http_get("/health")
                except OSError:
                    status = 0
                if status == 200:
                    self.refresh_loaded(now)
                    pre = self.cfg["swap"]["preload"]
                    if pre and pre not in self.loaded:
                        if not getattr(self, "_preloading", False):
                            self._preloading = True
                            threading.Thread(target=self._preload, args=(pre,), daemon=True).start()
                    else:
                        self.server_state = "running"
                        self._preloading = False
                elif now - self.started_at > self.cfg["start_timeout"]:
                    self.last_error = "モデルの読み込みが start_timeout を超えました"
                    self._stop()
            elif self.server_state == "running":
                self.refresh_loaded(now)

    def _preload(self, model: str) -> None:
        try:
            c = http.client.HTTPConnection("127.0.0.1", self.cfg["swap"]["port"], timeout=self.cfg["start_timeout"])
            c.request("GET", f"/upstream/{model}/health")
            c.getresponse().read()
            c.close()
        except OSError:
            pass

    def block_switch(self, model: str | None, now: float | None = None) -> dict | None:
        """別のモデルへの切り替えを断るべきなら、その説明。読み込み済み・不明な名前・保つ時間を過ぎていれば None。"""
        now = self.clock() if now is None else now
        if not model or not self.loaded or model in self.loaded:
            return None
        hold_until = self.switched_at + self.cfg["swap"]["hold_seconds"]
        if self.switched_at and now < hold_until:
            return {"hold_until": hold_until, "loaded": list(self.loaded), "requested": model}
        return None

    # ---- busy
    def busy(self) -> tuple[bool, str | None]:
        if self.game is not None:
            return True, "gaming"
        if self.manual_disabled():
            return True, "manual"
        if self.server_state == "starting":
            return True, "loading"
        if self.server_state != "running":
            return True, "server_down"
        return False, None

    def status(self) -> dict:
        busy, reason = self.busy()
        gpu = gamedetect.read_gpu(self.sys_root, self.cfg["gpu_vendor"]).as_dict()
        slots = None
        if self.server_state == "running":
            try:
                code, body = self.http_get(f"/upstream/{self.loaded[0]}/slots") if self.loaded else (0, b"")
                if code == 200:
                    lst = json.loads(body)
                    if not isinstance(lst, list):
                        raise ValueError("slots")
                    slots = {"total": len(lst), "in_use": sum(1 for s in lst if isinstance(s, dict) and s.get("is_processing"))}
            except (OSError, ValueError):
                pass
        now = self.clock()
        resume_at = None
        if self.game is not None and self.last_game_seen:
            resume_at = self.last_game_seen + self.cfg["resume_delay"]
        sw = self.cfg["swap"]
        avail = available_models(self.cfg)
        hold_until = self.switched_at + sw["hold_seconds"] if self.switched_at else None
        switching = sorted(set(self.waiting_for.values()))
        return {
            "schema": SCHEMA,
            "node": {"id": self.cfg["node_id"], "kind": self.cfg["kind"], "agent_version": VERSION},
            "busy": busy, "reason": reason,
            "since": self.game_since if reason == "gaming" else None,
            "resume_at": resume_at,
            "game": self.game.as_dict() if self.game else None,
            "manual_disabled": self.manual_disabled(),
            "gpu": gpu,
            "server": {"state": self.server_state, "pid": self.proc.pid if self.proc else None,
                       "loaded": list(self.loaded), "available": sorted(avail),
                       "slots": slots,
                       "last_error": self.last_error},
            "switching": switching[0] if switching else None,
            "switch_cost": {"seconds": sw["switch_cost_seconds"], "hold_seconds": sw["hold_seconds"],
                            "hold_until": hold_until if hold_until and hold_until > now else None},
            "inflight": self.inflight.count(),
            "time": now,
        }


def busy_body(sup: Supervisor) -> dict:
    st = sup.status()
    msg = {"gaming": "ゲーム中のため使えません", "manual": "手動で使わない設定です", "loading": "モデルを読み込み中です",
           "server_down": "推論サーバが動いていません"}.get(st["reason"] or "", "使えません")
    return {"error": {"message": msg, "type": "node_busy", "code": st["reason"]}, "status": st}


def make_handler(sup: Supervisor, cfg: dict):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"      # 応答は接続を閉じて終える（ストリームもそのまま流せる）
        server_version = "controldeck-node/" + VERSION

        def log_message(self, *a):  # 鍵・本文をログに出さない
            pass

        def _json(self, code: int, obj: dict, extra: dict | None = None) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _auth(self) -> bool:
            if key_ok(cfg, self.headers.get("Authorization")):
                return True
            self._json(401, {"error": {"message": "鍵が必要です", "type": "unauthorized"}}, {"WWW-Authenticate": "Bearer"})
            return False

        def _busy_503(self) -> None:
            body = busy_body(sup)
            self._json(503, body, {"X-Node-Busy": body["error"]["code"] or "busy", "Retry-After": "30"})

        def do_GET(self):
            self._route()

        def do_POST(self):
            self._route()

        def _route(self):
            if not self._auth():
                return
            path = self.path.split("?", 1)[0]
            if path == "/status":
                return self._json(200, sup.status())
            if path == "/health":
                st = sup.status()
                if st["busy"]:
                    return self._json(503, {"status": "busy", "busy": True, "reason": st["reason"], "game": st["game"]},
                                      {"X-Node-Busy": st["reason"] or "busy"})
                return self._json(200, {"status": "ok", "busy": False, "reason": None, "game": None})
            if path in ("/control/disable", "/control/enable") and self.command == "POST":
                sup.set_manual(path.endswith("disable"))
                return self._json(200, {"manual_disabled": sup.manual_disabled()})
            if path == "/v1/models" and self.command == "GET":
                return self._models()
            if path.startswith("/v1/") or path == "/v1":
                return self._proxy()
            self._json(404, {"error": {"message": "not found", "type": "not_found"}})

        def _models(self):
            """置いてある全部を返し、読み込み済みに loaded の印を付ける。busy のときは 503（ゲートウェイが外す）。"""
            if sup.busy()[0]:
                return self._busy_503()
            loaded = set(sup.loaded)
            data = [{"id": a, "object": "model", "owned_by": cfg["node_id"], "loaded": a in loaded,
                     "ctx": m["ctx"], "parallel": m["parallel"]} for a, m in available_models(cfg).items()]
            self._json(200, {"object": "list", "data": data})

        def _proxy(self):
            busy, _ = sup.busy()
            if busy:
                return self._busy_503()
            n = int(self.headers.get("Content-Length") or 0)
            data = self.rfile.read(n) if n else None
            model = None
            if data:
                try:
                    model = json.loads(data).get("model")
                except (ValueError, AttributeError):
                    model = None
            held = sup.block_switch(model)
            if held:   # 切り替えた直後は別のモデルへ替えない。ゲートウェイは別のノードへ回せる
                body = {"error": {"message": "切り替えに時間がかかります（直前に別のモデルへ切り替えたばかり）", "type": "node_busy",
                                  "code": "busy_switching"}, "switch_cost": held}
                return self._json(503, body, {"X-Node-Busy": "switching", "Retry-After": str(max(1, int(held["hold_until"] - sup.clock())))})
            switching = bool(model) and model not in sup.loaded
            timeout = cfg["swap"]["switch_wait"] if switching else cfg.get("upstream_timeout", 3600)
            conn = http.client.HTTPConnection("127.0.0.1", cfg["swap"]["port"], timeout=timeout)
            try:
                conn.connect()
            except OSError:
                return self._busy_503()   # 上流に届かない（止まった直後）。開始前なのでゲートウェイは次へ回せる
            token = sup.inflight.add(conn)
            if switching:
                sup.waiting_for[token] = model
            started = False
            try:
                hdrs = {k: v for k, v in self.headers.items() if k.lower() not in HOP and k.lower() not in ("authorization", "content-length")}
                if data is not None:
                    hdrs["Content-Length"] = str(len(data))
                try:
                    conn.request(self.command, self.path, body=data, headers=hdrs)
                    resp = conn.getresponse()
                except socket.timeout:
                    if sup.inflight.aborted(token):
                        return self._busy_503()
                    return self._json(504, {"error": {"message": "モデルの切り替えが switch_wait を超えました", "type": "node_busy",
                                                      "code": "busy_switching"}}, {"X-Node-Busy": "switching"})
                except (OSError, http.client.HTTPException):
                    reason = sup.inflight.aborted(token)
                    if reason or not sup.busy()[0]:
                        # 開始前の失敗は busy の 503（ゲートウェイが次のノードへ回せる）
                        return self._busy_503() if reason else self._json(502, {"error": {"message": "上流に届きません", "type": "bad_gateway"}})
                    return self._busy_503()
                sup.waiting_for.pop(token, None)
                self.send_response(resp.status)
                for k, v in resp.getheaders():
                    if k.lower() not in HOP:
                        self.send_header(k, v)
                self.end_headers()
                started = True
                while True:
                    chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(4096)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
                reason = sup.inflight.aborted(token)
                if reason:
                    raise Aborted(reason)
            except (OSError, http.client.HTTPException, Aborted) as exc:
                reason = sup.inflight.aborted(token) or (exc.args[0] if isinstance(exc, Aborted) else None)
                if started and reason:
                    self._send_abort_event(reason)
            finally:
                sup.inflight.remove(token)
                sup.waiting_for.pop(token, None)
                try:
                    conn.close()
                except OSError:
                    pass

        def _send_abort_event(self, reason: str) -> None:
            msg = {"gaming": "中断: ゲーム中のため推論を止めました", "manual": "中断: 手動で使わない設定になりました"}.get(reason, "中断")
            ev = {"error": {"message": msg, "type": "node_busy", "code": reason}}
            try:
                self.wfile.write(("data: " + json.dumps(ev, ensure_ascii=False) + "\n\n").encode())
                self.wfile.flush()
            except OSError:
                pass

    return Handler


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def ensure_cert(state_dir: Path, hosts: list[str]) -> tuple[Path, Path]:
    """自己署名の証明書を初回に作る（openssl の CLI。SteamOS に入っている）。鍵は 0600。"""
    cert, key = state_dir / "node.crt", state_dir / "node.key"
    if cert.exists() and key.exists():
        return cert, key
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    san = ",".join(f"IP:{h}" if h.replace(".", "").isdigit() else f"DNS:{h}" for h in hosts)
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-keyout", str(key), "-out", str(cert), "-days", "3650", "-subj", "/CN=controldeck-node",
                    "-addext", f"subjectAltName={san}"], check=True, capture_output=True)
    os.chmod(key, 0o600)
    return cert, key


def cert_fingerprint(cert: Path) -> str:
    out = subprocess.run(["openssl", "x509", "-in", str(cert), "-noout", "-fingerprint", "-sha256"],
                         check=True, capture_output=True, text=True).stdout
    return out.strip().split("=", 1)[1]


def build_server(cfg: dict, sup: Supervisor) -> Server:
    httpd = Server((cfg["listen_host"], cfg["listen_port"]), make_handler(sup, cfg))
    if cfg["tls"] == "self-signed":
        cert, key = ensure_cert(Path(cfg["state_dir"]).expanduser(),
                                cfg.get("cert_hosts", ["127.0.0.1", "localhost", socket.gethostname()]))
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(str(cert), str(key))
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    return httpd


def cmd_genkey(config_path: Path) -> None:
    key = "cdn-" + secrets.token_urlsafe(32)
    cfg = json.loads(config_path.read_text()) if config_path.exists() else {}
    cfg["api_key_sha256"] = hashlib.sha256(key.encode()).hexdigest()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2))
    os.chmod(config_path, 0o600)
    print(key)  # 1 度だけ表示する。保存されるのは sha256 だけ


def cmd_run(config_path: Path) -> int:
    cfg = load_config(config_path)
    problems = validate_config(cfg)
    if problems:
        print("設定の問題:\n- " + "\n- ".join(problems), file=sys.stderr)
        return 2
    sup = Supervisor(cfg)
    httpd = build_server(cfg, sup)
    stop = threading.Event()

    def watcher():
        while not stop.is_set():
            try:
                sup.tick()
            except Exception as exc:  # 見張りは落とさない
                sup.last_error = f"見張りの例外: {exc!r}"
            stop.wait(cfg["poll_interval"])

    threading.Thread(target=watcher, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=httpd.shutdown, daemon=True).start())
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        sup.inflight.abort_all("shutdown")
        sup._stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="ControlDeck ノードの代理")
    ap.add_argument("command", choices=["run", "genkey", "fingerprint"])
    ap.add_argument("--config", default="~/.config/controldeck-node/config.json")
    a = ap.parse_args(argv)
    path = Path(a.config).expanduser()
    if a.command == "genkey":
        cmd_genkey(path)
        return 0
    if a.command == "fingerprint":
        print(cert_fingerprint(Path(load_config(path)["state_dir"]).expanduser() / "node.crt"))
        return 0
    return cmd_run(path)


if __name__ == "__main__":
    sys.exit(main())
