"""node-agent の試験の共通部品（標準ライブラリだけ。ControlDeck の backend にも pytest にも頼らない）。

流し方: cd <リポジトリ> && python3 -m unittest discover -s tests -t . -v

安全の決まり（全試験）: 本物の systemctl・systemd-run・loginctl・journalctl・timedatectl・電源の操作・外への通信を起こさない。
シェルの台本・必要時起動の子プロセスは、PATH の先頭に偽物（呼ばれた引数を FAKE_LOG へ記録するだけ）を置いた一時フォルダ・HOME を一時にして動かす。
"""
from __future__ import annotations

import copy
import hashlib
import http.client
import http.server
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

AGENT_DIR = Path(__file__).resolve().parents[1]          # このリポジトリの直下
import nodeagent  # noqa: E402  （discover の -t . で リポジトリの直下が sys.path に入る）
import gamedetect  # noqa: E402,F401

KEY = "cdn-test-key"
FAKE_NAMES = ("systemctl", "systemd-run", "loginctl", "journalctl", "timedatectl")


def proc(root: Path, pid: int, argv: list[str], comm: str = "x", state: str = "S", ppid: int = 1) -> None:
    """模擬の /proc/<pid>（cmdline・comm・stat。stat の 4 番目が ppid）。"""
    d = Path(root) / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    (d / "comm").write_text(comm + "\n")
    (d / "stat").write_text(f"{pid} ({comm}) {state} {ppid} 1 1\n")


def reaper(root: Path, pid: int, app: str) -> None:
    proc(root, pid, ["/home/deck/.local/share/Steam/ubuntu12_32/reaper", "SteamLaunch", f"AppId={app}", "--", "x"], "reaper")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_cfg(tmp: Path, **over) -> dict:
    """試験用の設定。DEFAULTS の入れ子を共有しない（deep_merge は入れ子を共有するので、先に deepcopy する）。"""
    models = tmp / "models"
    models.mkdir(exist_ok=True)
    for n in ("a", "b"):
        if not (models / f"{n}.gguf").exists():
            (models / f"{n}.gguf").write_text("x")
    bins = tmp / "fakeparts"            # 推論の部品（置いてあれば起動を試みる。置かない試験は over で別の道を指す）
    bins.mkdir(exist_ok=True)
    for n in ("llama-swap", "llama-server"):
        if not (bins / n).exists():
            (bins / n).write_text("#!/bin/sh\n")
            (bins / n).chmod(0o755)
    base = {"swap": {"binary": str(bins / "llama-swap")}, "llama": {"binary": str(bins / "llama-server")},
            "listen_host": "127.0.0.1", "listen_port": 0, "tls": "off", "state_dir": str(tmp / "state"), "ctl_sock": str(tmp / "ctl.sock"), "models_dir": str(models),
            "api_key_sha256": hashlib.sha256(KEY.encode()).hexdigest(), "resume_delay": 120, "enter_polls": 2, "poll_interval": 0.1,
            "steamshine": {"conf": str(tmp / "no-such-sunshine.conf")}}
    return nodeagent.deep_merge(copy.deepcopy(nodeagent.DEFAULTS), nodeagent.deep_merge(base, over))


def write_config(cfg: dict, path: Path) -> Path:
    """設定ファイルを書き、cfg["_config_path"] を入れる（必要時起動の子プロセスはこのファイルを読む）。"""
    data = {k: v for k, v in cfg.items() if not k.startswith("_")}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    cfg["_config_path"] = str(path)
    return path


def read_jsonl(path) -> list[dict]:
    try:
        return [json.loads(x) for x in Path(path).read_text().splitlines() if x.strip()]
    except OSError:
        return []


def make_fakebin(d: Path) -> Path:
    """偽の systemctl・systemd-run・loginctl・journalctl・timedatectl。呼ばれた引数を $FAKE_LOG へ書くだけ。
    systemctl is-active は 3（動いていない）。systemctl show -p Result|ExecMainStatus は FAKE_SHOW_RESULT・FAKE_SHOW_STATUS の値を返す。FAKE_WRITE_AGENT_JSON=1 のとき systemctl restart が、新しい版が起きた印（agent.json）を書く。"""
    d.mkdir(parents=True, exist_ok=True)
    for name in FAKE_NAMES:
        body = '#!/bin/sh\n: "${FAKE_LOG:=/dev/null}"\necho "${0##*/} $*" >> "$FAKE_LOG"\n'
        if name == "systemctl":
            body += ('case "$*" in\n *is-active*) exit 3 ;;\n *" show "*) case "$*" in *"-p Result"*) echo "${FAKE_SHOW_RESULT:-}" ;; *"-p ExecMainStatus"*) echo "${FAKE_SHOW_STATUS:-}" ;; esac; exit 0 ;;\n *restart*)\n'
                     '  if [ "${FAKE_WRITE_AGENT_JSON:-}" = 1 ]; then\n'
                     '    ver="$(cat "$HOME/controldeck-node/current/VERSION")"\n'
                     '    printf \'{"version":"%s","pid":%s,"started":%s}\\n\' "$ver" "$FAKE_PID" "$(date +%s)" '
                     '> "$HOME/.local/share/controldeck-node/agent.json"\n'
                     '  fi ;;\nesac\n')
        body += "exit 0\n"
        p = d / name
        p.write_text(body)
        p.chmod(0o755)
    return d


def script_env(home: Path, fakebin: Path, log: Path, **extra) -> dict:
    """シェルの台本用の環境: HOME は一時・PATH の先頭は偽物。CONTROLDECK_NODE_*・NOTIFY_SOCKET は引き継がない。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CONTROLDECK_NODE_") and k not in ("NOTIFY_SOCKET", "XDG_RUNTIME_DIR")}
    env.update(HOME=str(home), PATH=f"{fakebin}:{os.environ.get('PATH', '/usr/bin:/bin')}", FAKE_LOG=str(log), FAKE_PID=str(os.getpid()))
    env.update({k: str(v) for k, v in extra.items()})
    return env


def load_package_module():
    spec = importlib.util.spec_from_file_location("node_agent_package", AGENT_DIR / "packaging" / "package.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def make_root(dest: Path, version: str) -> Path:
    """node-agent の写し（配る物だけ）を dest に作り、__version__ を version にする。CONTRACT.md が無ければ仮の物を置く
    （package.py の INCLUDE が要求する。無いと package.py が落ちる）。"""
    dest.mkdir(parents=True, exist_ok=True)
    for f in ("nodeagent.py", "gamedetect.py", "agentops.py", "modelcache.py", "webui.py", "guard.sh", "install.sh", "README.md", "CONTRACT.md"):
        src = AGENT_DIR / f
        if src.exists():
            shutil.copy2(src, dest / f)
    if not (dest / "CONTRACT.md").exists():
        (dest / "CONTRACT.md").write_text("# test stub\n")
    t = (dest / "nodeagent.py").read_text(encoding="utf-8")
    t = re.sub(r'^__version__ = "[^"]*"', f'__version__ = "{version}"', t, count=1, flags=re.M)
    (dest / "nodeagent.py").write_text(t, encoding="utf-8")
    return dest


class FakeProc:
    def __init__(self):
        self.pid, self.dead, self.returncode = 424242, False, None

    def poll(self):
        return 0 if self.dead else None

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        self.dead = True

    kill = terminate


class AgentCase(unittest.TestCase):
    """一時フォルダ・模擬の /proc /sys・偽の時計と popen の Supervisor を用意する。"""

    cfg_over: dict = {}

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.proc_root, self.sys_root = self.tmp / "proc", self.tmp / "sys"
        self.proc_root.mkdir()
        self.sys_root.mkdir()
        self.cfg = make_cfg(self.tmp, **self.cfg_over)
        self.clock = [1000.0]
        self.started: list[FakeProc] = []
        self.killed: list[int] = []

        def popen(cmd, **kw):
            p = FakeProc()
            self.started.append(p)
            return p

        patcher = mock.patch.object(nodeagent.os, "killpg",
                                    lambda pid, sig: [self.killed.append(pid), [setattr(q, "dead", True) for q in self.started]])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sup = nodeagent.Supervisor(self.cfg, proc_root=str(self.proc_root), sys_root=str(self.sys_root), clock=lambda: self.clock[0],
                                        popen=popen, http_get=lambda path, timeout=2.0: (200, b"{}"))
        self.sup.http_get_post = lambda path: None

    @property
    def state_dir(self) -> Path:
        return Path(self.cfg["state_dir"])

    def events(self) -> list[dict]:
        return read_jsonl(self.state_dir / "events.jsonl")

    def kinds(self) -> list[str]:
        return [e["kind"] for e in self.events()]

    def set_running_http(self, loaded=("a",)):
        self.sup.http_get = lambda path, timeout=2.0: (200, json.dumps({"running": [{"model": m, "state": "ready"} for m in loaded]}).encode())

    def running(self, loaded=("a",)):
        """llama-swap が起動済み・モデルが読み込み済みの状態にする。"""
        self.sup.tick()
        self.set_running_http(loaded)
        self.sup.tick()
        self.assertEqual(self.sup.server_state, "running")


class Upstream(http.server.BaseHTTPRequestHandler):
    """模擬の llama-swap。POST は SSE の最初の 1 つを返し、release が立つまで続ける。"""
    protocol_version = "HTTP/1.0"
    release = threading.Event()

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"ok":1}')

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            self.wfile.write(b'data: {"t":"first"}\n\n')
            self.wfile.flush()
            Upstream.release.wait(10)
            self.wfile.write(b'data: {"t":"late"}\n\n')
        except OSError:
            pass


class ServedCase(AgentCase):
    """AgentCase に、模擬の上流と served の代理（HTTP・tls なし）を足す。"""

    def setUp(self):
        super().setUp()
        up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        up.daemon_threads = True
        threading.Thread(target=up.serve_forever, daemon=True).start()
        self.cfg["swap"]["port"] = up.server_address[1]
        self.sup.cfg = self.cfg
        Upstream.release.clear()
        write_config(self.cfg, self.tmp / "config.json")
        self.httpd = nodeagent.build_server(self.cfg, self.sup)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.port = self.httpd.server_address[1]

        def stop():
            Upstream.release.set()
            self.httpd.shutdown()
            up.shutdown()
            up.server_close()

        self.addCleanup(stop)

    def req(self, method, path, body=None, key=KEY, headers=None, raw: bytes | None = None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        h = {"Authorization": f"Bearer {key}"} if key else {}
        h.update(headers or {})
        data = raw if raw is not None else (json.dumps(body) if body is not None else None)
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = r.status, dict(r.getheaders()), r.read()
        c.close()
        return out

    def jreq(self, method, path, body=None, key=KEY, **kw):
        code, hdr, data = self.req(method, path, body, key, **kw)
        return code, (json.loads(data) if data else {})

    def audit_log(self) -> list[dict]:
        return read_jsonl(self.state_dir / "audit.jsonl")


def child_env(testcase: unittest.TestCase, home: Path, bindir: Path, log: Path | None = None) -> None:
    """必要時起動の子プロセス（芯が起こす agentops.py）へ渡る環境を、この試験の間だけ一時にする（HOME・PATH は偽物だけ）。"""
    patch = mock.patch.dict(os.environ, {"HOME": str(home), "PATH": str(bindir), "FAKE_LOG": str(log or (home / "fake.log"))}, clear=False)
    patch.start()
    testcase.addCleanup(patch.stop)
    for k in ("NOTIFY_SOCKET",):
        os.environ.pop(k, None)
