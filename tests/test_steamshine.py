"""SteamShine（同じ PC の配信のホスト）との共存の試験: 配信中は「ゲーム中」と同じに扱い、推論を止めて GPU と RAM を返す。この機械で模擬（/proc の木・偽の serverinfo）。

目的: 配信中（steamshine の子の headless gamescope・/serverinfo が BUSY）を取り違えず、Game Mode の gamescope は配信中にしないこと。
  配信中は busy（streaming）・走っている依頼の中断・llama-swap の停止。
根拠: 2026-12-19 利用者の依頼「…SteamShine と競合しない」。SteamShine は souten-yd/SteamShine（Sunshine をもとにした配信のホスト）。
"""
import http.client
import json
import shutil
import socket
import time
import unittest

import gamedetect

from .helpers import KEY, AgentCase, ServedCase, proc


def _steamshine_tree(root, headless=True):
    proc(root, 100, ["/home/deck/.local/bin/steamshine"], "steamshine")
    if headless:
        proc(root, 101, ["gamescope", "--backend", "headless", "-W", "1920", "--", "x"], "gamescope", ppid=100)


def activity(state="idle", blockers=(), cautions=(), schema=1, **extra):
    """SteamShine の状態の口の応答（偽物）。"""
    d = {"status": True, "schema_version": schema,
         "streaming": {"state": state, "active": state == "active", "sessions": 1 if state == "active" else 0},
         "game": {"state": "idle"}, "application_running": False,
         "power": {"safe": not blockers, "blockers": list(blockers), "cautions": list(cautions)}}
    d.update(extra)
    return d


class StreamingDetectTests(AgentCase):
    def _ticks(self, n=2):
        for _ in range(n):
            self.clock[0] += 3
            self.sup.tick()

    def test_activity_active_and_starting_are_streaming(self):
        """目的: 状態の口の streaming.state が active でも starting でも、2 回の tick で busy・reason=streaming・llama-swap を止める。
        根拠: 2026-12-19 SteamShine との約束（starting の時点で GPU を空け始める）。"""
        for state in ("active", "starting"):
            with self.subTest(state=state):
                self.setUp()
                self.running()
                _steamshine_tree(self.proc_root, headless=False)
                self.sup.fetch_activity = lambda: activity(state)
                self.sup.tick()
                self.assertEqual(self.sup.busy(), (False, None))     # enter_polls=2
                self.clock[0] += 3
                self.sup.tick()
                self.assertEqual(self.sup.busy(), (True, "streaming"))
                self.assertEqual(self.sup.server_state, "stopped")
                self.assertTrue(self.killed)
                self.assertTrue(self.sup.status()["game"]["source"] == "steamshine")
                self.assertIn("streaming_start", self.kinds())

    def test_idle_with_headless_gamescope_is_not_streaming(self):
        """目的: 状態の口が idle なら、SteamShine の子の headless gamescope が待機していても、serverinfo が BUSY でも配信中にしない（口が読めるときは serverinfo を使わない）。
        根拠: 2026-12-19 実機（Steam Deck・SteamOS 3.9.5）で誰も接続していないのに常に reason=streaming になった不具合。"""
        _steamshine_tree(self.proc_root, headless=True)
        self.sup.fetch_activity = lambda: activity("idle")
        self.sup.fetch_serverinfo = lambda: self.fail("口が読めるのに serverinfo を読んだ")
        self._ticks(4)
        self.assertNotEqual(self.sup.busy()[1], "streaming")
        self.assertIsNone(self.sup.game)

    def test_unknown_state_is_streaming(self):
        """目的: streaming.state が知らない値なら配信中として扱う（安全側）。知らない項目は無視し、schema_version 1 のまま。
        根拠: 2026-12-19 SteamShine との約束（項目の追加では schema_version は 1 のまま・知らない値は配信中）。"""
        _steamshine_tree(self.proc_root, headless=False)
        self.sup.fetch_activity = lambda: activity("draining", new_field={"x": 1})
        self._ticks(2)
        self.assertEqual(self.sup.busy(), (True, "streaming"))

    def test_streaming_end_waits_resume_delay(self):
        """目的: 配信が終わって idle になっても resume_delay の間は起こさず、過ぎたら streaming_end を残して戻る。
        根拠: 2026-12-19 利用者の依頼（配信の合間に起こし直さない）。"""
        _steamshine_tree(self.proc_root, headless=False)
        state = ["active"]
        self.sup.fetch_activity = lambda: activity(state[0])
        self._ticks(2)
        self.assertEqual(self.sup.busy()[1], "streaming")
        state[0] = "idle"
        self.clock[0] += 60
        self.sup.tick()
        self.assertEqual(self.sup.busy()[1], "streaming")
        self.clock[0] += 61
        self.sup.tick()
        self.assertIn("streaming_end", self.kinds())
        self.assertNotEqual(self.sup.busy()[1], "streaming")

    def test_fallback_to_serverinfo_when_activity_unreadable(self):
        """目的: 状態の口が読めない（None = 404・つながらない・時間切れ・知らない schema）ときは serverinfo の BUSY に戻る。BUSY でなければ配信中にしない。
        根拠: 2026-12-19 SteamShine の状態の口は未リリース（実機・Release に無い）なので戻りの道が必須。"""
        _steamshine_tree(self.proc_root, headless=True)       # headless があっても決め手にならない
        self.sup.fetch_activity = lambda: None
        self.sup.fetch_serverinfo = lambda: False
        self._ticks(3)
        self.assertNotEqual(self.sup.busy()[1], "streaming")
        self.sup.fetch_serverinfo = lambda: True
        self.sup._serverinfo = (0.0, False)
        self.clock[0] += 11
        self._ticks(2)
        self.assertEqual(self.sup.busy(), (True, "streaming"))

    def test_serverinfo_error_is_not_streaming(self):
        """目的: 状態の口も serverinfo も読めない（OSError）ときは配信中にしない。
        根拠: 2026-12-19 利用者の依頼（待機中の SteamShine で推論を止めない）。"""
        _steamshine_tree(self.proc_root, headless=False)
        self.sup.fetch_activity = lambda: None

        def boom():
            raise ConnectionRefusedError()

        self.sup.fetch_serverinfo = boom
        for _ in range(3):
            self.clock[0] += 11
            self.sup.tick()
        self.assertNotEqual(self.sup.busy()[1], "streaming")

    def test_fetch_activity_exception_falls_back(self):
        """目的: 状態の口の読み出しが例外（時間切れ等）を投げても tick は落ちず、serverinfo へ戻る。
        根拠: 2026-12-19 SteamShine との約束（時間切れは読めない扱い）。"""
        _steamshine_tree(self.proc_root, headless=False)

        def boom():
            raise TimeoutError()

        self.sup.fetch_activity = boom
        self.sup.fetch_serverinfo = lambda: True
        self._ticks(2)
        self.assertEqual(self.sup.busy(), (True, "streaming"))

    def test_nothing_asked_when_steamshine_absent_or_disabled(self):
        """目的: steamshine が動いていなければ状態の口も serverinfo も読まず、/proc のゲーム検出だけで動く（headless gamescope が残っていても配信中にしない）。enabled=false なら配信の判断自体をしない。
        根拠: 2026-12-19 利用者の依頼（メモリ軽量・SteamShine が無いとき）。"""
        asked = []
        self.sup.fetch_activity = lambda: asked.append("a") or activity("active")
        self.sup.fetch_serverinfo = lambda: asked.append("s") or True
        proc(self.proc_root, 101, ["gamescope", "--backend", "headless"], "gamescope", ppid=1)
        self._ticks(3)
        self.assertEqual(asked, [])
        self.assertNotEqual(self.sup.busy()[1], "streaming")
        _steamshine_tree(self.proc_root, headless=False)
        self.cfg["steamshine"]["enabled"] = False
        self._ticks(3)
        self.assertEqual(asked, [])
        self.assertNotEqual(self.sup.busy()[1], "streaming")

    def test_game_detected_by_proc_even_when_stream_idle(self):
        """目的: 配信が idle でも reaper SteamLaunch のゲームは gaming になる（配信の判断が /proc のゲーム検出を邪魔しない）。
        根拠: 2026-12-19 SteamShine の状態の口の取り入れ（ゲーム検出は従来どおり）。"""
        _steamshine_tree(self.proc_root, headless=True)
        proc(self.proc_root, 300, ["reaper", "SteamLaunch", "AppId=777", "--", "game"], "reaper")
        self.sup.fetch_activity = lambda: activity("idle")
        self._ticks(2)
        self.assertEqual(self.sup.busy(), (True, "gaming"))


class ActivityParseTests(unittest.TestCase):
    def test_parse_activity(self):
        """目的: 状態の口の応答は 200・status=true・schema_version=1・streaming.state が文字列のときだけ採る（404・知らない版・壊れた JSON・形違いは None）。
        根拠: 2026-12-19 SteamShine との約束（404・401・知らない schema_version は serverinfo へ戻る）。実機の応答の見本つき。"""
        ok = json.dumps(activity("idle")).encode()
        self.assertIsNotNone(gamedetect.parse_activity(200, ok))
        self.assertIsNone(gamedetect.parse_activity(404, ok))
        self.assertIsNone(gamedetect.parse_activity(401, ok))      # 認証が要ると判断されたとき（転送ヘッダ・別の Host 名・LAN の宛先）
        real = (b'{"application_running":false,"game":{"state":"idle"},"power":{"blockers":[],"cautions":[],"safe":true},'
                b'"schema_version":1,"status":true,"streaming":{"active":false,"sessions":0,"state":"idle"}}')
        got = gamedetect.parse_activity(200, real)             # 実機の SteamShine 52d1e7ab の未接続の応答
        self.assertTrue(got and not gamedetect.activity_streaming(got) and gamedetect.activity_blockers(got) == [])
        self.assertIsNone(gamedetect.parse_activity(200, json.dumps(activity("idle", schema=2)).encode()))
        self.assertIsNone(gamedetect.parse_activity(200, json.dumps(activity("idle", status=False)).encode()))
        self.assertIsNone(gamedetect.parse_activity(200, b"not json"))
        self.assertIsNone(gamedetect.parse_activity(200, b"[]"))
        self.assertIsNone(gamedetect.parse_activity(200, b'{"status":true,"schema_version":1}'))

    def test_streaming_and_blockers_helpers(self):
        """目的: idle 以外（starting・active・知らない値）は配信中。blockers は文字列だけ拾い、cautions は無視する。
        根拠: 2026-12-19 SteamShine との約束（application_running の caution は待機中の Big Picture でも立つ）。"""
        self.assertFalse(gamedetect.activity_streaming(activity("idle")))
        for st in ("starting", "active", "zzz"):
            self.assertTrue(gamedetect.activity_streaming(activity(st)))
        self.assertEqual(gamedetect.activity_blockers(activity("idle", blockers=["game_running", 3])), ["game_running"])
        self.assertEqual(gamedetect.activity_blockers(activity("idle", cautions=["application_running"])), [])
        self.assertEqual(gamedetect.activity_blockers(None), [])

    def test_fetch_activity_unreachable_and_timeout(self):
        """目的: つながらない口・時間切れ・TLS でない相手のとき fetch_activity は例外を出さず None（loopback の閉じた口・何も話さない口で確かめる）。
        根拠: 2026-12-19 SteamShine の状態の口は未リリース。読めないときは serverinfo へ戻る。"""
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            closed = s.getsockname()[1]
        self.assertIsNone(gamedetect.fetch_activity(closed, 0.5))
        with socket.socket() as s:          # 受け付けるが何も返さない口 → 時間切れ
            s.bind(("127.0.0.1", 0))
            s.listen(1)
            t0 = time.monotonic()
            self.assertIsNone(gamedetect.fetch_activity(s.getsockname()[1], 0.3))
            self.assertLess(time.monotonic() - t0, 3)

    @unittest.skipUnless(shutil.which("openssl"), "openssl が要る")
    def test_fetch_activity_over_self_signed_tls(self):
        """目的: 自己署名の証明書の https（loopback）から、検証を外して状態の口を読め、404 のときは None。パスは /api/steamshine/v1/host/activity。
        根拠: 2026-12-19 SteamShine の状態の口は自己署名の https。"""
        import http.server
        import ssl
        import subprocess
        import tempfile
        import threading
        with tempfile.TemporaryDirectory() as td:
            key, crt = f"{td}/k.pem", f"{td}/c.pem"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", crt, "-days", "1",
                            "-subj", "/CN=test"], check=True, capture_output=True)
            seen = []

            class H(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    seen.append((self.path, self.headers.get("Host"), self.headers.get("X-Forwarded-For")))
                    ok = self.path == gamedetect.ACTIVITY_PATH and not self.server.missing
                    body = json.dumps(activity("active")).encode() if ok else b"{}"
                    self.send_response(200 if ok else self.server.deny)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *a):
                    pass

            srv = http.server.HTTPServer(("127.0.0.1", 0), H)
            srv.missing, srv.deny = False, 404
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(crt, key)
            srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                port = srv.server_address[1]
                got = gamedetect.fetch_activity(port, 3)
                self.assertTrue(got and got["streaming"]["state"] == "active")
                self.assertEqual(seen[0][0], gamedetect.ACTIVITY_PATH)
                self.assertEqual(seen[0][1], f"127.0.0.1:{port}")
                self.assertIsNone(seen[0][2])
                srv.missing = True
                self.assertIsNone(gamedetect.fetch_activity(port, 3))      # 404（古い版）
                srv.deny = 401
                self.assertIsNone(gamedetect.fetch_activity(port, 3))      # 401（認証が要ると判断された）
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(3)


class PowerBlockersTests(ServedCase):
    def _power(self, action="suspend", force=False):
        return self.jreq("POST", "/control/power", {"action": action, "force": force})

    def test_blockers_refuse_power_and_cautions_do_not(self):
        """目的: power.blockers の streaming・stream_starting は force でも 409 streaming、game_running・game_state_unknown・lifecycle_pending は force なしで 409（force で通る）。cautions（application_running）だけでは断らない。口が読めないときは従来どおり。
        根拠: 2026-12-19 SteamShine との約束（電源は blockers で断る。待機中の Big Picture で application_running が立つ）。"""
        _steamshine_tree(self.proc_root, headless=False)
        cur = [None]
        self.sup.fetch_activity = lambda: cur[0]
        for b in ("streaming", "stream_starting"):
            cur[0] = activity("idle", blockers=[b])
            code, body = self._power(force=True)
            self.assertEqual(code, 409, body)
            self.assertIn("streaming", json.dumps(body))
        for b in ("game_running", "game_state_unknown", "lifecycle_pending"):
            cur[0] = activity("idle", blockers=[b])
            code, body = self._power()
            self.assertEqual(code, 409, (b, body))
            self.assertIn("steamshine_blocked", json.dumps(body))
        self.sup.pending_power, self.sup.power_until = None, 0.0
        cur[0] = activity("idle", cautions=["application_running"])
        self.assertEqual(self._power()[0], 202)
        self.sup.pending_power, self.sup.power_until = None, 0.0
        cur[0] = activity("idle", blockers=["game_running"])
        self.assertEqual(self._power(force=True)[0], 202)
        self.sup.pending_power, self.sup.power_until = None, 0.0
        cur[0] = None
        self.assertEqual(self._power()[0], 202)


class ServerinfoXmlTests(unittest.TestCase):
    def test_serverinfo_busy_xml(self):
        """目的: /serverinfo の XML の state が SUNSHINE_SERVER_BUSY のときだけ True（FREE・空・壊れた XML は False）。
        根拠: 2026-12-19 利用者の依頼（SteamShine と競合しない）。"""
        busy = b'<?xml version="1.0"?><root status_code="200"><state>SUNSHINE_SERVER_BUSY</state></root>'
        free = b'<?xml version="1.0"?><root status_code="200"><state>SUNSHINE_SERVER_FREE</state></root>'
        self.assertTrue(gamedetect.serverinfo_busy(busy))
        self.assertFalse(gamedetect.serverinfo_busy(free))
        self.assertFalse(gamedetect.serverinfo_busy(b""))
        self.assertFalse(gamedetect.serverinfo_busy(b"<state>SUNSHINE_SERVER_BUSY"))


class StreamingAbortTests(ServedCase):
    def test_running_stream_is_aborted_when_streaming_starts(self):
        """目的: 走っている SSE の依頼が、配信の開始で node_busy/streaming を流して切られ、llama-swap が止まる（ゲーム中の中断の試験と同じ形）。
        根拠: 2026-12-19 利用者の依頼（SteamShine と競合しない）。"""
        self.running()
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/v1/chat/completions", body=json.dumps({"model": "a", "stream": True}), headers={"Authorization": f"Bearer {KEY}"})
        r = c.getresponse()
        self.assertTrue(r.status == 200 and b"first" in r.read1(100))
        _steamshine_tree(self.proc_root, headless=False)
        self.sup.fetch_activity = lambda: activity("active")
        self.sup.tick()
        self.clock[0] += 3
        self.sup.tick()
        rest = r.read()
        self.assertTrue(b"node_busy" in rest and b"streaming" in rest and b"late" not in rest)
        self.assertEqual(self.sup.server_state, "stopped")
        code, hdr, _ = self.req("GET", "/health")
        self.assertTrue(code == 503 and hdr.get("X-Node-Busy") == "streaming")


if __name__ == "__main__":
    unittest.main()
