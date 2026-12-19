"""実機（Steam Deck・SteamOS 3.9.5・systemd 261）で見つかった起動まわりの不具合の試験（2026-12-19）。

目的: (1) モデルが 0 個でも芯が起きる（無いことは /diag の warnings・状態 not_installed）。(2) 部品（llama-swap・llama-server・モデル）が無いうちは
  推論の子の起動を試みず、置かれたら起動する。(3) 設定の誤りで止まるとき理由を残す。(4) 配信の判定の出どころ（activity・serverinfo・proc・none）と、
  読めた時刻・読めなかった理由が /diag の材料に出る。unit・guard.sh の試験は test_unit.py・test_guard.py。
根拠: 2026-12-19 実機の報告: モデル 0 個で exit 2・llama-swap が無いのに子の起動を数秒おきに試して exited:1 を繰り返した・配信の判定の出どころが見えなかった。
"""
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

import agentops
import gamedetect
import nodeagent

from .helpers import AGENT_DIR, KEY, AgentCase, make_cfg, proc, write_config
from .test_steamshine import _steamshine_tree, activity


class NoModelsTests(AgentCase):
    def test_zero_models_is_not_a_config_problem(self):
        """目的: モデルが 0 個でも validate_config は問題にしない（芯は起動する）。無いことは warnings に出る。
        根拠: 2026-12-19 実機: 「置いてあるモデルがありません」で exit 2 になり、サービスが起動しなかった。"""
        for f in Path(self.cfg["models_dir"]).glob("*.gguf"):
            f.unlink()
        self.assertEqual([p for p in nodeagent.validate_config(self.cfg) if "モデル" in p], [])
        self.assertTrue(any("モデル" in w for w in agentops.warnings_of(self.cfg)))

    def test_core_runs_without_models_or_parts(self):
        """目的: モデルも llama-swap も llama.cpp も無い状態で、芯（nodeagent.py run）が起動し、/status・/health に答え、止められる。
        根拠: 2026-12-19 実機の段 2（芯だけの確認）。"""
        home = self.tmp / "home"
        home.mkdir()
        (self.tmp / "models-empty").mkdir()
        cfg = make_cfg(self.tmp, models_dir=str(self.tmp / "models-empty"), swap={"binary": str(self.tmp / "none/llama-swap")},
                       llama={"binary": str(self.tmp / "none/llama-server")}, state_dir=str(self.tmp / "st2"))
        cfg["listen_port"] = _free_port()
        path = write_config(cfg, self.tmp / "c2.json")
        env = {**os.environ, "HOME": str(home), "PATH": "/usr/bin:/bin"}
        for k in [k for k in env if k.startswith("CONTROLDECK_NODE_") or k == "NOTIFY_SOCKET"]:
            env.pop(k)
        p = subprocess.Popen([sys.executable, "-I", "-S", str(AGENT_DIR / "nodeagent.py"), "run", "--config", str(path)], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(self.tmp))
        try:
            import http.client
            body = None
            for _ in range(60):
                try:
                    c = http.client.HTTPConnection("127.0.0.1", cfg["listen_port"], timeout=2)
                    c.request("GET", "/status", headers={"Authorization": f"Bearer {KEY}"})
                    r = c.getresponse()
                    body = json.loads(r.read())
                    break
                except OSError:
                    time.sleep(0.25)
            self.assertIsNotNone(body, p.poll())
            self.assertIsNone(p.poll())
            self.assertEqual((body["busy"], body["reason"]), (True, "not_installed"))
            self.assertEqual(sorted(body["server"]["missing"]), ["llama-server", "llama-swap", "models"])
        finally:
            p.stdout.close()
            p.stderr.close()
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:      # SIGTERM を塞いだ環境（Claude の Bash など）から起こされると TERM が効かない
                p.kill()
                p.wait(timeout=10)


def _free_port() -> int:
    from .helpers import free_port
    return free_port()


class NotInstalledTests(AgentCase):
    def setUp(self):
        super().setUp()
        self.bin = Path(self.cfg["swap"]["binary"])
        self.hidden = self.bin.with_name("llama-swap.hidden")

    def _tick(self, secs=3.0):
        self.clock[0] += secs
        self.sup.tick()

    def test_missing_swap_does_not_start_child(self):
        """目的: llama-swap が無いとき、何度 tick しても子を起動せず（popen を呼ばない）、状態は not_installed・reason は server_down と区別され、
          /status の server.missing に足りない物が出て、出来事 child_restart を作らない。
        根拠: 2026-12-19 実機: llama-swap が無いのに数秒おきに起動を試み、exited:1 を繰り返した。"""
        self.bin.rename(self.hidden)
        for _ in range(6):
            self._tick()
        self.assertEqual(self.started, [])
        self.assertEqual(self.sup.server_state, "not_installed")
        self.assertEqual(self.sup.busy(), (True, "not_installed"))
        st = self.sup.status()
        self.assertEqual(st["server"]["missing"], ["llama-swap"])
        self.assertNotIn("child_restart", self.kinds())
        self.assertNotEqual(self.sup.busy()[1], "server_down")

    def test_each_missing_part_is_listed(self):
        """目的: llama-server・モデルが無いときもそれぞれ missing に出る。
        根拠: 2026-12-19 実機（部品なし）。"""
        Path(self.cfg["llama"]["binary"]).unlink()
        for f in Path(self.cfg["models_dir"]).glob("*.gguf"):
            f.unlink()
        self._tick()
        self.assertEqual(self.sup.status()["server"]["missing"], ["llama-server", "models"])
        self.assertEqual(self.started, [])

    def test_starts_when_part_appears(self):
        """目的: 置かれたら（定期の確認の間隔 10 秒の後）起動を試みる。置かれる前の短い間隔では確かめ直さない。
        根拠: 2026-12-19 利用者の依頼（部品が置かれたら起動を試みる）。"""
        self.bin.rename(self.hidden)
        self._tick()
        self.assertEqual(self.sup.server_state, "not_installed")
        self.hidden.rename(self.bin)
        self._tick(2)
        self.assertEqual(self.started, [])              # 10 秒たつまで確かめ直さない（毎回の stat を避ける）
        self._tick(10)
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.sup.server_state, "starting")
        self.assertEqual(self.sup.busy(), (True, "loading"))

    def test_game_takes_precedence_over_not_installed(self):
        """目的: 部品が無くてもゲーム中は reason=gaming（ゲームの状態が優先）。
        根拠: 2026-12-19 利用者の決まり（ゲームの使い心地を優先）。"""
        from .helpers import reaper
        self.bin.rename(self.hidden)
        self._tick()
        reaper(self.proc_root, 20, "1245620")
        self._tick()
        self._tick()
        self.assertEqual(self.sup.busy(), (True, "gaming"))


class ConfigErrorRecordTests(AgentCase):
    def test_config_error_leaves_reason_and_clears_running_marker(self):
        """目的: 設定の誤りで止まる（exit 2）とき、理由を run/config-error（JSON の文字列 1 つ）に残し、異常終了の印 run/running を外す。
          鍵が無いなどで cmd_run が 2 を返す。
        根拠: 2026-12-19 利用者の依頼（exit 2 の理由を recovery.json と /diag に残す。guard.sh recover が写す）。"""
        sd = self.state_dir
        (sd / "run").mkdir(parents=True)
        (sd / "run/running").write_text("1.0.0 1\n")
        cfg = {**self.cfg, "api_key_sha256": ""}
        path = write_config(cfg, self.tmp / "bad.json")
        self.assertEqual(nodeagent.cmd_run(str(path)), 2)
        self.assertIn("鍵", json.loads((sd / "run/config-error").read_text()))
        self.assertFalse((sd / "run/running").exists())

    def test_startup_record_keeps_reason_and_detail(self):
        """目的: guard.sh が書いた recovery.json の reason・detail・trial を、起動時に出来事へ移す（ControlDeck が通知に使える）。
        根拠: 2026-12-19 利用者の依頼（理由を recovery.json・出来事に残す）。"""
        sd = self.state_dir
        sd.mkdir(parents=True, exist_ok=True)
        (sd / "recovery.json").write_text(json.dumps({"event": "start_limit", "version": "0.3.0", "reason": "config_error",
                                                       "trial": False, "detail": "鍵がありません"}))
        nodeagent.import_startup_records(self.cfg)
        ev = [e for e in self.events() if e["kind"] == "start_limit"][0]
        self.assertEqual((ev["reason"], ev["detail"], ev["trial"]), ("config_error", "鍵がありません", False))


class StreamSourceTests(AgentCase):
    def _ticks(self, n=2):
        for _ in range(n):
            self.clock[0] += 3
            self.sup.tick()

    def test_source_activity_with_last_ok(self):
        """目的: 状態の口が読めたとき judged_by=activity・last_ok_at が読めた時刻・last_error なし。
        根拠: 2026-12-19 利用者の依頼（/diag に配信の判定の出どころを足す）。"""
        _steamshine_tree(self.proc_root, headless=False)
        self.sup.fetch_activity = lambda: activity("idle")
        self._ticks()
        s = self.sup.stream_src
        self.assertEqual((s["judged_by"], s["steamshine_running"]), ("activity", True))
        self.assertEqual(s["activity"]["last_ok_at"], self.clock[0])
        self.assertIsNone(s["activity"]["last_error"])

    def test_source_serverinfo_with_reason(self):
        """目的: 状態の口が読めず serverinfo に戻ったとき judged_by=serverinfo・activity.last_error に理由・last_ok_at は残らない（読めたことが無い）。
          serverinfo の読めた時刻も出る。
        根拠: 2026-12-19 利用者の依頼（読めなかった理由を /diag へ）。"""
        _steamshine_tree(self.proc_root, headless=False)

        def unreadable():
            self.sup._activity_err = "http_404"
            return None

        self.sup.fetch_activity = unreadable
        self.sup.fetch_serverinfo = lambda: False
        self._ticks()
        s = self.sup.stream_src
        self.assertEqual(s["judged_by"], "serverinfo")
        self.assertEqual((s["activity"]["last_error"], s["activity"]["last_ok_at"]), ("http_404", None))
        self.assertIsNotNone(s["serverinfo"]["last_ok_at"])

    def test_source_proc_and_none(self):
        """目的: /proc のゲーム検出で決まったら judged_by=proc。SteamShine が動いていない・ゲームも無いときは none（steamshine_running=false）。
        根拠: 2026-12-19 利用者の依頼（出どころ: activity・serverinfo・proc・none）。"""
        self._ticks()
        self.assertEqual((self.sup.stream_src["judged_by"], self.sup.stream_src["steamshine_running"]), ("none", False))
        from .helpers import reaper
        reaper(self.proc_root, 20, "1245620")
        self._ticks()
        self.assertEqual(self.sup.stream_src["judged_by"], "proc")

    def test_fetch_activity_ex_reasons(self):
        """目的: 状態の口の応答の検査が、読めなかった理由を短い符号で返す（http_404・bad_json・bad_schema）。
        根拠: 2026-12-19 利用者の依頼（読めなかった理由）。"""
        self.assertEqual(gamedetect._check_activity(404, b"")[1], "http_404")
        self.assertEqual(gamedetect._check_activity(200, b"x")[1], "bad_json")
        self.assertEqual(gamedetect._check_activity(200, b'{"status":true,"schema_version":9}')[1], "bad_schema")
        self.assertIsNone(gamedetect._check_activity(200, json.dumps(activity("idle")).encode())[1])
        port = _free_port()
        self.assertEqual(gamedetect.fetch_activity_ex(port, 0.5), (None, "unreachable"))


class ActivityTlsTests(AgentCase):
    def _serve(self, response: bytes):
        """自己署名の TLS で 1 回だけ response を返す偽の状態の口。(ポート, 受けた要求を入れる箱)。"""
        import socket
        import ssl
        import threading
        cert, key = nodeagent.ensure_cert(self.tmp / "tls", ["127.0.0.1"])
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        srv = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(srv.close)
        got = []

        def run():
            c, _ = srv.accept()
            with ctx.wrap_socket(c, server_side=True) as t:
                got.append(t.recv(4096))
                t.sendall(response)

        threading.Thread(target=run, daemon=True).start()
        return srv.getsockname()[1], got

    def test_reads_content_length_and_chunked_over_tls(self):
        """目的: 自己署名の TLS の状態の口を、http.client なしの軽い読みで読める（Content-Length・chunked のどちらの応答でも）。
          要求は GET <状態の口の道>・転送ヘッダなし・Host は loopback。
        根拠: 2026-12-19 実機の報告（ssl・http.client を読むと芯のメモリが増える）。軽くした読み方でも契約どおり読めること。"""
        body = json.dumps(activity("active")).encode()
        plain = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(body) + body
        half = len(body) // 2
        chunked = (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + b"%x\r\n" % half + body[:half] + b"\r\n"
                   + b"%x\r\n" % (len(body) - half) + body[half:] + b"\r\n0\r\n\r\n")
        for name, resp in (("content-length", plain), ("chunked", chunked)):
            with self.subTest(name):
                port, got = self._serve(resp)
                act, err = gamedetect.fetch_activity_ex(port, 3.0)
                self.assertIsNone(err)
                self.assertEqual(act["streaming"]["state"], "active")
                req = got[0].decode()
                self.assertTrue(req.startswith("GET /api/steamshine/v1/host/activity HTTP/1."), req)
                self.assertNotIn("X-Forwarded", req)

    def test_404_over_tls_is_reported(self):
        """目的: 状態の口が 404（未リリースの SteamShine）なら読めない理由が http_404 になる。
        根拠: 2026-12-19 SteamShine の状態の口は未リリース。理由は /diag の stream_source に出す。"""
        port, _ = self._serve(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
        self.assertEqual(gamedetect.fetch_activity_ex(port, 3.0), (None, "http_404"))


if __name__ == "__main__":
    unittest.main()
