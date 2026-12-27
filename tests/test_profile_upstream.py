"""機械の形（profile）と上流の選択（upstream.mode）の試験。偽のゲートウェイを 127.0.0.1 で立てる（外へ通信しない・本物の ControlDeck に触れない）。

目的: (1) profile=linux はゲーム・SteamShine を見ない既定で、steamos は今までどおり。install.sh が /etc/os-release の ID で profile を選ぶ。
  (2) upstream.mode=controldeck で /v1/* を同じ機械のゲートウェイへそのまま中継し（SSE も流す・依頼者の Authorization は渡さない・決まった口だけ）、
  llama-swap・llama-server を起こさず、ゲーム中は上流を止めずに新しい依頼を断るだけ。/status に上流の種類と健康が出る。
  モデルの登録・消去・解放は unsupported で断り、載せ替えはゲートウェイへ頼む。
根拠: 2026-12-19 利用者「推論 PC も API サーバー化したい。ControlDeckNode に推論 PC 向け API サーバを準備して。違いは SteamOS か Ubuntu か」。
  推論 PC では ControlDeck が GPU を管理しており、代理が別に llama-swap で GPU を使うと取り合いになるため。
"""
import http.client
import http.server
import json
import subprocess
import threading
import time
import unittest
from unittest import mock

import nodeagent

from .helpers import KEY, AGENT_DIR, AgentCase, ServedCase, make_cfg, make_fakebin, read_jsonl, reaper, script_env, free_port


class Gateway(http.server.BaseHTTPRequestHandler):
    """偽の ControlDeck のゲートウェイ。受けた (method, path, headers, body) を記録する。本物と同じく 1.1 で話し、流す応答は chunked。"""
    protocol_version = "HTTP/1.1"
    log: list = []
    release = threading.Event()

    def log_message(self, *a):
        pass

    def _rec(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        Gateway.log.append((self.command, self.path, dict(self.headers), body))
        return body

    def _json(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _chunk(self, data):
        self.wfile.write(b"%x\r\n%b\r\n" % (len(data), data))
        self.wfile.flush()

    def _local_ok(self):
        """本物のゲートウェイと同じく、loopback でも X-Requested-With: ControlDeck が無い要求（2026-12-19 実機で見落とした点）と、
        HTTP/1.0 の要求（ControlDeck v0.454〜の security/localhost.py。2026-12-28）は 401。"""
        if self.headers.get("X-Requested-With") == "ControlDeck" and self.request_version != "HTTP/1.0":
            return True
        self._json({"detail": "bad key"}, 401)
        return False

    def do_GET(self):
        self._rec()
        if not self._local_ok():
            return
        if self.path.endswith("/status"):
            return self._json({"active_requests": 0, "loaded": ["qwen"], "now": 1.0})
        if self.path.endswith("/models"):
            return self._json({"object": "list", "data": [{"id": "qwen"}, {"id": "gemma"}, {"id": "cloud:openrouter/x/y"}]})
        self._json({"ok": 1})

    def do_PUT(self):
        n = len(self._rec())
        if self._local_ok():
            self._json({"received": n})

    def do_POST(self):
        self._rec()
        if not self._local_ok():
            return
        if self.path.endswith("/load"):
            return self._json({"ok": True})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            self._chunk(b'data: {"t":"first"}\n\n')
            Gateway.release.wait(10)
            self._chunk(b'data: {"t":"late"}\n\n')
            self._chunk(b"")
        except OSError:
            pass


BASE = "/api/v1/llm/v1"


class CdCase(ServedCase):
    """controldeck の代理。ServedCase の llama-swap 用の上流は使わず、偽のゲートウェイへ向ける。"""
    cfg_over = {"upstream": {"mode": "controldeck"}}

    def setUp(self):
        Gateway.log = []
        Gateway.release.clear()
        gw = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
        gw.daemon_threads = True
        threading.Thread(target=gw.serve_forever, daemon=True).start()
        self.cfg_over = {"upstream": {"mode": "controldeck", "url": f"http://127.0.0.1:{gw.server_address[1]}{BASE}"}}
        super().setUp()

        def stop():
            Gateway.release.set()
            gw.shutdown()
            gw.server_close()

        self.addCleanup(stop)
        self.sup.http_get = self.sup._http_get       # AgentCase の偽の応答でなく、本物の読み（偽のゲートウェイ宛て）を使う
        self.sup.tick()

    def paths(self, method=None):
        return [p for m, p, h, b in Gateway.log if method in (None, m)]


class ProfileTests(unittest.TestCase):
    def test_profile_defaults(self):
        """目的: linux はゲーム・SteamShine の検出が切・kind は linux-*。steamos は従来どおり入。設定で上書きできる。
        根拠: 2026-12-19 利用者の依頼（推論 PC は SteamOS 以外の一般の Linux でも効く形に）。"""
        import tempfile, os
        with tempfile.TemporaryDirectory() as d:
            def load(raw):
                p = os.path.join(d, "c.json")
                with open(p, "w") as f:
                    json.dump(raw, f)
                return nodeagent.load_config(p)
            st = load({})
            self.assertEqual((st["profile"], st["kind"], st["game"]["enabled"], st["steamshine"]["enabled"]), ("steamos", "steamos-vulkan", True, True))
            lx = load({"profile": "linux"})
            self.assertEqual((lx["kind"], lx["game"]["enabled"], lx["steamshine"]["enabled"]), ("linux-vulkan", False, False))
            self.assertEqual(lx["game"]["ignore_app_ids"], [])      # 入れ子は消えない
            on = load({"profile": "linux", "kind": "linux-rocm", "game": {"enabled": True}})
            self.assertEqual((on["kind"], on["game"]["enabled"], on["steamshine"]["enabled"]), ("linux-rocm", True, False))

    def test_validate_upstream(self):
        """目的: upstream.mode・profile の不正と、loopback でも http でもない url（外へ出る宛先）を設定の問題として断る。controldeck はモデルが無くても通る。
        根拠: 2026-12-19 利用者の依頼。ゲートウェイは loopback から鍵が要らないので、外の宛先へ向けさせない。"""
        import tempfile, pathlib
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(pathlib.Path(d), upstream={"mode": "controldeck"}, models_dir=d + "/none")
            self.assertEqual([p for p in nodeagent.validate_config(cfg) if "モデル" in p], [])
            for bad in ("http://10.0.0.5:8765/x", "https://127.0.0.1:8765/x", "http://127.0.0.1:8765/x?a=1"):
                cfg["upstream"]["url"] = bad
                self.assertTrue(any("upstream.url" in p for p in nodeagent.validate_config(cfg)), bad)
            cfg["upstream"]["mode"] = "x"
            cfg["profile"] = "y"
            probs = " ".join(nodeagent.validate_config(cfg))
            self.assertIn("upstream.mode", probs)
            self.assertIn("profile", probs)


class LinuxGameTests(AgentCase):
    cfg_over = {"profile": "linux", "game": {"enabled": False}, "steamshine": {"enabled": False}}

    def test_linux_ignores_games(self):
        """目的: profile=linux（検出が切）では reaper SteamLaunch があっても busy にならない。入にすれば従来どおり gaming。
        根拠: 2026-12-19 利用者の依頼（推論 PC ではゲームの検出を既定で切る）。"""
        reaper(self.proc_root, 20, "1245620")
        self.running()
        self.sup.tick()
        self.assertEqual(self.sup.busy(), (False, None))
        self.sup.cfg["game"]["enabled"] = True
        self.sup.tick(), self.sup.tick()
        self.assertEqual(self.sup.busy(), (True, "gaming"))


class ControlDeckUpstreamTests(CdCase):
    def test_proxy_to_gateway_without_client_key_and_without_children(self):
        """目的: /v1/* がゲートウェイの前置きへ付け替わって中継され、依頼者の Authorization は上流へ渡らず、llama-swap は起こさない。
        根拠: 2026-12-19 利用者の依頼（controldeck のとき代理は何も起こさず中継だけ）。依頼者の鍵を別のサービスへ流さない。"""
        code, hdr, data = self.req("POST", "/v1/chat/completions", {"model": "qwen", "stream": False})
        self.assertEqual(code, 200)
        self.assertIn(b"first", data)
        m, p, h, b = Gateway.log[-1]
        self.assertEqual((m, p), ("POST", BASE + "/chat/completions"))
        self.assertNotIn("Authorization", h)
        # 本物のゲートウェイは loopback でも X-Requested-With: ControlDeck が無ければ 401（2026-12-19 実機で発覚）。代理が 1 つだけ付ける
        self.assertEqual([v for k, v in h.items() if k.lower() == "x-requested-with"], ["ControlDeck"])
        self.assertEqual([v for k, v in h.items() if k.lower() == "x-control-deck-confidential"], ["1"])
        self.assertEqual(json.loads(b)["model"], "qwen")
        self.assertEqual(self.started, [])           # 子プロセスを起こしていない
        self.assertEqual(self.req("POST", "/v1/chat/completions", {}, key="wrong")[0], 401)

    def test_sse_streams_without_buffering(self):
        """目的: SSE の最初の 1 つが、上流が閉じる前に依頼者へ届く（バッファを持たず流す）。
        根拠: 既存の中継の仕組み（OUT_HIGH で止める）をそのまま使う決まり。"""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/v1/chat/completions", body=json.dumps({"model": "qwen", "stream": True}),
                  headers={"Authorization": f"Bearer {KEY}"})
        r = c.getresponse()
        self.assertEqual(r.status, 200)
        self.assertIn(b"first", r.readline())
        Gateway.release.set()
        self.assertIn(b"late", r.read())
        c.close()

    def test_only_gateway_paths_are_relayed(self):
        """目的: 決まったゲートウェイの口だけ中継し、.. や %2e・知らない道（ControlDeck の管理の API）は 404 で上流へ出さない。load の名前は文字を絞る。
        根拠: ゲートウェイは loopback から鍵が要らないので、中継の口が広いと node の鍵で ControlDeck の別の API へ届いてしまう。"""
        n = len(Gateway.log)
        for path in ("/v1/../../admin", "/v1/%2e%2e/x", "/v1/unknown", "/v1/models/a b/load", "/v1/models/../load"):
            self.assertEqual(self.req("POST", path.replace(" ", "%20"), {})[0], 404, path)
        self.assertEqual(len(Gateway.log), n)
        self.assertEqual(self.req("POST", "/v1/models/gemma/load", {})[0], 200)
        self.assertEqual(Gateway.log[-1][1], BASE + "/models/gemma/load")

    def test_lending_paths_are_relayed_as_they_are(self):
        """目的: Add-on の貸し借り（/v1/lend/*）を、本文（JSON でないバイト列）・問い合わせ・専用の見出しごとゲートウェイへ渡す。依頼者の鍵は渡さず、道を外す名前は 404。
        根拠: 2026-12-27 利用者「MediaForge や SonicForge は推論 PC で実行し、成果物は司令塔へ渡す」。"""
        body = b"[" * 200_000 + b"\xff\x00"          # JSON として読むと壊れる・深すぎる中身
        status, _h, raw = self.req("PUT", "/v1/lend/uploads/u1?offset=4194304", raw=body, headers={"X-Control-Deck-Lend": "s"})
        self.assertEqual((status, json.loads(raw)["received"]), (200, len(body)))
        method, path, headers, got = Gateway.log[-1]
        headers = {k.lower(): v for k, v in headers.items()}          # 見出しの名前は小文字で渡る
        self.assertEqual((method, path, got), ("PUT", "/api/v1/llm/v1/lend/uploads/u1?offset=4194304", body))
        self.assertEqual(headers.get("x-control-deck-lend"), "s")
        self.assertNotIn("authorization", headers)
        self.assertEqual(headers.get("x-control-deck-confidential"), "1")
        self.req("GET", "/v1/lend/assets/media-forge/asset_1", headers={"Range": "bytes=10-"})
        self.assertEqual(Gateway.log[-1][1], "/api/v1/llm/v1/lend/assets/media-forge/asset_1")
        self.assertEqual({k.lower(): v for k, v in Gateway.log[-1][2].items()}.get("range"), "bytes=10-")
        for bad in ("/v1/lend", "/v1/lend/", "/v1/lend/../node", "/v1/lend/%2e%2e/x", "/v1/lend/a//b", "/v1/lend/a/b/c/d/e/f"):
            self.assertEqual(self.req("GET", bad)[0], 404, bad)

    def test_status_reports_upstream_and_gateway_down(self):
        """目的: /status に上流の種類と健康が出て、loaded・available はゲートウェイから。ゲートウェイが読めない回数が限度を超えたら server_down で断る。
        根拠: 2026-12-19 利用者の依頼（/status に上流の種類と健康を足す）。"""
        self.sup.tick()
        code, st = self.jreq("GET", "/status")
        self.assertEqual(st["upstream"], {"mode": "controldeck", "healthy": True})
        self.assertEqual((st["node"]["profile"], st["server"]["loaded"], st["server"]["available"]), ("steamos", ["qwen"], ["gemma", "qwen"]))
        self.assertFalse(st["busy"])
        self.sup.http_get = lambda path, timeout=2.0: (_ for _ in ()).throw(OSError("down"))
        for _ in range(self.cfg["child"]["health_fail_limit"]):
            self.sup.tick()
        code, st = self.jreq("GET", "/status")
        self.assertEqual((st["upstream"]["healthy"], st["reason"]), (False, "server_down"))
        self.assertEqual(self.req("POST", "/v1/chat/completions", {})[0], 503)

    def test_game_refuses_but_does_not_stop_upstream(self):
        """目的: ゲーム中は新しい依頼を 503（gaming）で断るが、上流（ControlDeck のランタイム）へは unload などを一切送らない。
        根拠: 2026-12-19 利用者の依頼（controldeck のときは上流を止めず、新しい依頼を断るだけ）。ランタイムは ControlDeck のもの。"""
        reaper(self.proc_root, 20, "1245620")
        self.sup.tick(), self.sup.tick()
        code, hdr, _ = self.req("POST", "/v1/chat/completions", {})
        self.assertEqual((code, hdr.get("X-Node-Busy")), (503, "gaming"))
        self.assertEqual(self.paths("POST"), [])

    def test_control_models(self):
        """目的: /control/models は一覧と load（ゲートウェイへ）だけ。add・remove・unload は 409 unsupported（CONTRACT.md の断り）で、ゲートウェイへ何も送らない。
        根拠: 2026-12-19 利用者の依頼（unload などゲートウェイに無い操作は決まった断りを返す）。"""
        code, j = self.jreq("GET", "/control/models")
        self.assertEqual((code, [m["id"] for m in j["models"]]), (200, ["gemma", "qwen"]))
        for sub in ("add", "remove", "unload"):
            code, j = self.jreq("POST", f"/control/models/{sub}", {"alias": "x"})
            self.assertEqual((code, j["error"]["code"], j["error"]["type"]), (409, "unsupported", "refused"), sub)
        self.assertEqual(self.jreq("POST", "/control/models/load", {"model": "nope"})[0], 404)
        self.assertEqual(self.jreq("POST", "/control/models/load", {"model": "gemma"})[0], 202)
        for _ in range(50):
            if BASE + "/models/gemma/load" in self.paths("POST"):
                break
            threading.Event().wait(0.1)
        self.assertIn(BASE + "/models/gemma/load", self.paths("POST"))
        self.assertEqual([p for p in self.paths("POST") if "unload" in p], [])


class InstallProfileTests(unittest.TestCase):
    """install.sh の plan が /etc/os-release の ID で profile を選ぶ（偽の os-release・HOME は一時・偽の systemctl）。"""

    def run_plan(self, os_id, *args):
        import tempfile, pathlib
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            (d / "os-release").write_text(f'ID={os_id}\nNAME="x"\n')
            (d / "home").mkdir()
            env = script_env(d / "home", make_fakebin(d / "bin"), d / "log", CONTROLDECK_NODE_OS_RELEASE=d / "os-release")
            return subprocess.run(["bash", str(AGENT_DIR / "install.sh"), "plan", *args], env=env, capture_output=True, text=True, timeout=60).stdout

    def test_plan_picks_profile_from_os_release(self):
        """目的: ID=steamos は steamos の手順（steamos-readonly の注意）、ubuntu・debian など他は linux の手順（SteamOS 固有の話を出さない）。--profile で上書きできる。
        根拠: 2026-12-19 利用者の依頼（SteamOS 固有の書き方は profile=steamos のときだけ）。"""
        self.assertIn("機械の形（profile）: steamos", self.run_plan("steamos"))
        self.assertIn("steamos-readonly", self.run_plan("steamos"))
        for i in ("ubuntu", "debian", "fedora"):
            out = self.run_plan(i)
            self.assertIn("機械の形（profile）: linux", out, i)
            self.assertNotIn("steamos-readonly", out)
            self.assertIn("upstream.mode=controldeck", out)
        self.assertIn("機械の形（profile）: steamos", self.run_plan("ubuntu", "--profile", "steamos"))

    def test_install_writes_profile_and_upstream(self):
        """目的: 新しい設定に profile・（linux なら）kind の案・upstream を書く。controldeck なら llama-swap の口 8792 を調べず、モデルが無くても起動を試みる。
        根拠: 2026-12-19 利用者の依頼。"""
        import tempfile, pathlib
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            (d / "os-release").write_text("ID=ubuntu\n")
            (d / "home").mkdir()
            env = script_env(d / "home", make_fakebin(d / "bin"), d / "log", CONTROLDECK_NODE_OS_RELEASE=d / "os-release")
            r = subprocess.run(["bash", str(AGENT_DIR / "install.sh"), "install", "--tls", "off", "--host", "127.0.0.1", "--port", str(free_port()),
                                "--upstream", "controldeck"], env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            conf = json.loads((d / "home/.config/controldeck-node/config.json").read_text())
            self.assertEqual((conf["profile"], conf["upstream"]), ("linux", {"mode": "controldeck"}))
            self.assertTrue(conf["kind"].startswith("linux-"))
            self.assertIn("起動しました", r.stdout)
            self.assertIn("restart", (d / "log").read_text())


if __name__ == "__main__":
    unittest.main()


class ControlDeckLocalOnlyTests(CdCase):
    def test_cloud_models_are_hidden_and_refused(self):
        """目的: 中継の形では、ゲートウェイの cloud: のモデル（OpenRouter など）を一覧に出さず、名指しの依頼も上流へ送らずに断る。
        依頼者が機密の印を偽って「0」を送っても、代理は自分の「1」だけを上流へ送る。
        根拠: 2026-12-19 推論 PC の実機で、中継した /v1/models に cloud: が混じっていた。このノードを手元の LLM として登録した
        司令塔の守る資料が、中継からクラウドへ出る道になる（own-ideas-local-llm-only の決まり）。"""
        deadline = time.time() + 10
        ids: list = []
        while time.time() < deadline:
            code, _, data = self.req("GET", "/v1/models")
            ids = [m["id"] for m in json.loads(data)["data"]] if code == 200 else []
            if ids:
                break
            time.sleep(0.2)
        self.assertEqual(sorted(ids), ["gemma", "qwen"])
        n = len(Gateway.log)
        code, _, data = self.req("POST", "/v1/chat/completions", {"model": "cloud:openrouter/x/y", "stream": False})
        self.assertEqual(code, 403)
        self.assertEqual(json.loads(data)["error"]["code"], "local_only")
        self.assertFalse([e for e in Gateway.log[n:] if e[0] == "POST"])      # 上流へ送っていない
        Gateway.release.set()
        code, _, _ = self.req("POST", "/v1/chat/completions", {"model": "qwen", "stream": False},
                              headers={"X-Control-Deck-Confidential": "0"})
        self.assertEqual(code, 200)
        h = [e for e in Gateway.log if e[0] == "POST"][-1][2]
        self.assertEqual([v for k, v in h.items() if k.lower() == "x-control-deck-confidential"], ["1"])
