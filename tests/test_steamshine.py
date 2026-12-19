"""SteamShine（同じ PC の配信のホスト）との共存の試験: 配信中は「ゲーム中」と同じに扱い、推論を止めて GPU と RAM を返す。この機械で模擬（/proc の木・偽の serverinfo）。

目的: 配信中（steamshine の子の headless gamescope・/serverinfo が BUSY）を取り違えず、Game Mode の gamescope は配信中にしないこと。
  配信中は busy（streaming）・走っている依頼の中断・llama-swap の停止。
根拠: 2026-12-19 利用者の依頼「…SteamShine と競合しない」。SteamShine は souten-yd/SteamShine（Sunshine をもとにした配信のホスト）。
"""
import http.client
import json
import shutil
import unittest

import gamedetect

from .helpers import KEY, AgentCase, ServedCase, proc


def _steamshine_tree(root, headless=True):
    proc(root, 100, ["/home/deck/.local/bin/steamshine"], "steamshine")
    if headless:
        proc(root, 101, ["gamescope", "--backend", "headless", "-W", "1920", "--", "x"], "gamescope", ppid=100)


class StreamingDetectTests(AgentCase):
    def test_headless_gamescope_under_steamshine_is_streaming(self):
        """目的: steamshine の子の headless gamescope があれば、2 回の tick で busy・reason=streaming・llama-swap を止める。
        根拠: 2026-12-19 利用者の依頼（SteamShine と競合しない）。"""
        self.running()
        _steamshine_tree(self.proc_root)
        self.sup.tick()
        self.assertEqual(self.sup.busy(), (False, None))     # enter_polls=2
        self.sup.tick()
        self.assertEqual(self.sup.busy(), (True, "streaming"))
        self.assertEqual(self.sup.server_state, "stopped")
        self.assertTrue(self.killed)
        st = self.sup.status()
        self.assertTrue(st["reason"] == "streaming" and st["game"]["source"] == "steamshine" and st["since"] is not None)
        self.assertIn("streaming_start", self.kinds())

    def test_streaming_end_waits_resume_delay(self):
        """目的: 配信が終わっても resume_delay の間は起こさず、過ぎたら streaming_end を残して戻る。
        根拠: 2026-12-19 利用者の依頼（SteamShine と競合しない。配信の合間に起こし直さない）。"""
        _steamshine_tree(self.proc_root)
        self.sup.tick()
        self.sup.tick()
        self.assertEqual(self.sup.busy()[1], "streaming")
        shutil.rmtree(self.proc_root / "100")
        shutil.rmtree(self.proc_root / "101")
        self.clock[0] += 60
        self.sup.tick()
        self.assertEqual(self.sup.busy()[1], "streaming")
        self.clock[0] += 61
        self.sup.tick()
        self.assertIn("streaming_end", self.kinds())
        self.assertNotEqual(self.sup.busy()[1], "streaming")

    def test_game_mode_gamescope_is_not_streaming(self):
        """目的: Game Mode の gamescope（親が steamshine でない）は、headless の引数があっても配信中にしない。steamshine の子でも headless でなければ配信中にしない。
        根拠: 2026-12-19 利用者の依頼（SteamShine と競合しない: 普段の Game Mode を止めない）。"""
        proc(self.proc_root, 50, ["/usr/bin/gamescope-session"], "gamescope-session")
        proc(self.proc_root, 51, ["gamescope", "--backend", "headless", "--", "steam"], "gamescope", ppid=50)
        procs = gamedetect.scan_processes(self.proc_root)
        self.assertIsNone(gamedetect.detect_streaming(procs))
        proc(self.proc_root, 100, ["/home/deck/.local/bin/steamshine"], "steamshine")
        proc(self.proc_root, 52, ["gamescope", "-e", "--", "steam"], "gamescope", ppid=100)   # steamshine の子だが headless でない
        self.assertIsNone(gamedetect.detect_streaming(gamedetect.scan_processes(self.proc_root)))
        for _ in range(3):
            self.sup.tick()
        self.assertNotEqual(self.sup.busy()[1], "streaming")

    def test_grandchild_gamescope_is_streaming(self):
        """目的: steamshine の孫（間にランチャーがいる）でも、親をたどって配信中と判断する。
        根拠: 2026-12-19 利用者の依頼（SteamShine と競合しない）。"""
        proc(self.proc_root, 100, ["/home/deck/.local/bin/steamshine"], "steamshine")
        proc(self.proc_root, 110, ["/bin/sh", "-c", "x"], "sh", ppid=100)
        proc(self.proc_root, 111, ["gamescope", "--backend", "headless"], "gamescope", ppid=110)
        g = gamedetect.detect_streaming(gamedetect.scan_processes(self.proc_root))
        self.assertTrue(g and g.source == "steamshine" and g.pids == (111,))

    def test_serverinfo_busy_means_streaming(self):
        """目的: steamshine が動いていて headless gamescope が無いとき、/serverinfo が BUSY（偽物で True）なら配信中、False なら配信中でない。
        根拠: 2026-12-19 利用者の依頼（SteamShine と競合しない: 起動したアプリがあるときも配信中）。"""
        _steamshine_tree(self.proc_root, headless=False)
        self.sup.fetch_serverinfo = lambda: True
        self.sup.tick()
        self.sup.tick()
        self.assertEqual(self.sup.busy(), (True, "streaming"))

    def test_serverinfo_free_is_not_streaming(self):
        """目的: /serverinfo が BUSY でなければ（偽物で False）配信中にしない。取得が失敗（OSError）しても配信中にしない。
        根拠: 2026-12-19 利用者の依頼（SteamShine と競合しない。待機中の SteamShine で推論を止めない）。"""
        _steamshine_tree(self.proc_root, headless=False)
        self.sup.fetch_serverinfo = lambda: False
        for _ in range(3):
            self.sup.tick()
        self.assertNotEqual(self.sup.busy()[1], "streaming")
        self.sup._serverinfo = (0.0, False)

        def boom():
            raise ConnectionRefusedError()

        self.sup.fetch_serverinfo = boom
        for _ in range(3):
            self.clock[0] += 11
            self.sup.tick()
        self.assertNotEqual(self.sup.busy()[1], "streaming")

    def test_serverinfo_not_asked_when_steamshine_absent(self):
        """目的: steamshine が動いていなければ /serverinfo を読まない（常駐を軽く保つ）。steamshine.enabled=false なら配信の判断自体をしない。
        根拠: 2026-12-19 利用者の依頼（メモリ軽量・SteamShine と競合しない）。"""
        asked = []
        self.sup.fetch_serverinfo = lambda: asked.append(1) or True
        for _ in range(3):
            self.sup.tick()
        self.assertEqual(asked, [])
        _steamshine_tree(self.proc_root)
        self.cfg["steamshine"]["enabled"] = False
        for _ in range(3):
            self.sup.tick()
        self.assertNotEqual(self.sup.busy()[1], "streaming")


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
        _steamshine_tree(self.proc_root)
        self.sup.tick()
        self.sup.tick()
        rest = r.read()
        self.assertTrue(b"node_busy" in rest and b"streaming" in rest and b"late" not in rest)
        self.assertEqual(self.sup.server_state, "stopped")
        code, hdr, _ = self.req("GET", "/health")
        self.assertTrue(code == 503 and hdr.get("X-Node-Busy") == "streaming")


if __name__ == "__main__":
    unittest.main()
