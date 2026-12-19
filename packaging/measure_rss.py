#!/usr/bin/env python3
"""ノードの代理の常駐メモリ（RSS）を測る台本（標準ライブラリだけ。README の数字を取る用）。

使い方: measure_rss.py [待つ秒数（既定 60）]
  代理を本物のプロセスで起こし（python3 -I -S nodeagent.py run・TLS self-signed・child.scope=false・空いている口・llama-swap は存在しないパス）、
  次の VmRSS・Threads を表示する:
    1. 起動して待った後（何も要求していない常駐の値）
    2. TLS で /status を 1 回読んだ後
    3. /diag を 1 回読んだ後（必要時起動の操作の処理は応答の後に閉じる）と、さらに 3 秒後（終わった後）
  終わったら SIGTERM → 生存を確かめて SIGKILL で止める。
安全: HOME・状態・設定は一時のフォルダ。PATH は空のフォルダ（systemctl・timedatectl 等は呼ばれない）。外への通信・GPU の操作はしない。
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.join(os.path.dirname(HERE), "nodeagent.py")
KEY = "cdn-measure-rss"
# unit の ExecStart と同じ起動（モジュールとして import。スクリプトの直接起動より RssAnon が小さい・docs/ISSUES.md #28）。MEASURE_SCRIPT=1 で従来のスクリプト起動を測る
MODULE_CODE = 'import sys; sys.path.insert(0, "{dir}"); import nodeagent; sys.exit(nodeagent.main())'


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def proc_status(pid: int) -> dict:
    out = {}
    with open(f"/proc/{pid}/status") as f:
        for line in f:
            k, _, v = line.partition(":")
            if k in ("VmRSS", "Threads", "VmHWM", "RssAnon", "RssFile"):
                out[k] = int(v.split()[0])
    return out


def get(port: int, path: str):
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE        # 自己署名（この機械の中だけ）
    c = http.client.HTTPSConnection("127.0.0.1", port, timeout=30, context=ctx)
    c.request("GET", path, headers={"Authorization": f"Bearer {KEY}"})
    r = c.getresponse()
    body = r.read()
    c.close()
    return r.status, body


def _unblock_sigterm() -> None:
    """子の SIGTERM のブロックを外す（呼び出し元が SIGTERM をブロックしていると、子へ継がれて TERM が効かなくなる）。"""
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})


def start_agent(tmp: str, tls: str = "self-signed"):
    """一時の HOME・設定で代理を起こす。(Popen, port) を返す。"""
    home = os.path.join(tmp, "home")
    models = os.path.join(tmp, "models")
    state = os.path.join(tmp, "state")
    os.makedirs(home)
    os.makedirs(models)
    empty = os.path.join(tmp, "emptybin")
    os.makedirs(empty)
    with open(os.path.join(models, "a.gguf"), "w") as f:
        f.write("x")
    port = free_port()
    cfg = {"listen_host": "127.0.0.1", "listen_port": port, "tls": tls, "state_dir": state, "ctl_sock": os.path.join(tmp, "ctl.sock"), "models_dir": models,
           "api_key_sha256": hashlib.sha256(KEY.encode()).hexdigest(),
           "swap": {"binary": os.path.join(tmp, "no-such-llama-swap"), "port": free_port()},
           "child": {"scope": False}, "steamshine": {"conf": os.path.join(tmp, "no-such-sunshine.conf")}}
    conf = os.path.join(tmp, "config.json")
    with open(conf, "w") as f:
        json.dump(cfg, f)
    if tls == "self-signed":      # 証明書は先に作る（代理は PATH が空でも起動できる）
        sys.path.insert(0, os.path.dirname(HERE))
        import nodeagent
        nodeagent.ensure_cert(state, ["127.0.0.1", "localhost"])
    env = {"HOME": home, "PATH": empty, "LANG": "C.UTF-8"}
    with open(os.path.join(tmp, "agent.log"), "wb") as log:     # 子へは dup されるので親の側は閉じる（ResourceWarning を出さない）
        launch = [AGENT] if os.environ.get("MEASURE_SCRIPT") else ["-c", MODULE_CODE.format(dir=os.path.dirname(AGENT))]
        p = subprocess.Popen([sys.executable, "-I", "-S", *launch, "run", "--config", conf], env=env, stdout=log, stderr=subprocess.STDOUT,
                             start_new_session=True, preexec_fn=_unblock_sigterm)
    return p, port


def stop_agent(p: subprocess.Popen) -> None:
    """SIGTERM → 生存を確かめて SIGKILL（SIGTERM を握られても残さない）。"""
    if p.poll() is None:
        p.terminate()
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            pass
    if p.poll() is None:
        p.kill()
        p.wait(10)


def wait_ready(p: subprocess.Popen, port: int, timeout: float = 20.0) -> None:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if p.poll() is not None:
            raise SystemExit(f"代理が起動できませんでした（終了コード {p.returncode}）")
        try:
            if get(port, "/health")[0] in (200, 503):
                return
        except OSError:
            time.sleep(0.2)
    raise SystemExit("代理の口が開きませんでした")


def show(label: str, pid: int) -> dict:
    s = proc_status(pid)
    print(f"{label}: VmRSS={s['VmRSS']} kB（{s['VmRSS'] / 1024:.1f} MB） RssAnon={s.get('RssAnon', 0) / 1024:.1f} MB RssFile={s.get('RssFile', 0) / 1024:.1f} MB Threads={s['Threads']}")
    return s


def main(argv: list[str]) -> int:
    wait = float(argv[1]) if len(argv) > 1 else 60.0
    tmp = tempfile.mkdtemp(prefix="measure-rss-")
    p = None
    try:
        p, port = start_agent(tmp)
        wait_ready(p, port)
        print(f"代理 pid={p.pid} 口={port}。{wait:g} 秒待ちます…")
        time.sleep(wait)
        show(f"1. 起動後 {wait:g} 秒（何も要求していない）", p.pid)
        get(port, "/status")
        show("2. /status を 1 回読んだ後", p.pid)
        code, _ = get(port, "/diag")
        show(f"3. /diag を 1 回読んだ後（応答 {code}）", p.pid)
        time.sleep(3)
        show("4. その 3 秒後（操作の処理は閉じた後）", p.pid)
    finally:
        if p is not None:
            stop_agent(p)
            print(f"止めました（終了コード {p.returncode}）")
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
