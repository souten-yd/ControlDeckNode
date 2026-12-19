"""ノードの代理の「自己回復」の試験: systemd のウォッチドッグへの通知と、子（llama-swap）の見張り。この機械で模擬（偽の popen・http_get・時計・/proc）。

目的: 代理が固まらず・子が落ちても、子だけを起こし直して知らせること（繰り返すなら一定時間あきらめる）。応答なし・メモリ枯渇にも自分で手当てすること。
根拠: 2026-12-19 利用者の依頼「遠隔の電源・更新・自己回復・ループで前の版へ完全復帰・診断・メモリ軽量・SteamShine と競合しない」（自己回復）。
"""
import json
import os
import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import nodeagent

from .helpers import AgentCase


class WatchdogNotifyTests(unittest.TestCase):
    def test_sd_notify_reaches_socket(self):
        """目的: sd_notify("WATCHDOG=1") が NOTIFY_SOCKET（パスの UNIX の DGRAM ソケット）へ届く。
        根拠: 2026-12-19 利用者の依頼（自己回復: Type=notify・WatchdogSec で固まったら systemd が起こし直す）。"""
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "notify")
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as srv:
                srv.bind(path)
                srv.settimeout(3)
                with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": path}):
                    self.assertTrue(nodeagent.sd_notify("WATCHDOG=1"))
                self.assertEqual(srv.recv(100), b"WATCHDOG=1")

    def test_sd_notify_abstract_socket(self):
        """目的: 抽象名（@ で始まる）の NOTIFY_SOCKET へも届く（systemd は抽象名を渡すことがある）。
        根拠: 2026-12-19 利用者の依頼（自己回復）。"""
        name = f"controldeck-node-test-{os.getpid()}-{time.monotonic_ns()}"
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as srv:
            srv.bind("\0" + name)
            srv.settimeout(3)
            with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": "@" + name}):
                self.assertTrue(nodeagent.sd_notify("READY=1"))
            self.assertEqual(srv.recv(100), b"READY=1")

    def test_sd_notify_without_socket_is_false(self):
        """目的: NOTIFY_SOCKET が無い（systemd の外で動かした）とき何もせず False。
        根拠: 2026-12-19 利用者の依頼（自己回復。手で起こしても落ちない）。"""
        env = {k: v for k, v in os.environ.items() if k != "NOTIFY_SOCKET"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertFalse(nodeagent.sd_notify("WATCHDOG=1"))


class SlotsTtlTests(AgentCase):
    def test_slots_not_read_while_idle_and_read_directly_while_busy(self):
        """目的: 依頼が無い間は llama-swap の /upstream/<model>/slots を叩かない（ttl が延びてモデルが外れない）。依頼が流れている間は
          /running の proxy の口へ直に読んで枠を把握する（proxy が無いときだけ /upstream）。
        根拠: 0.5.0 の実機（Steam Deck・Strata・ttl 600 秒）で 1 時間 50 分たってもモデルが載ったまま。5 tick ごとの /upstream/…/slots が利用と数えられた（ISSUES #35・2026-12-20）。"""
        self.running()
        paths, raw = [], []
        def http_get(path, timeout=2.0):
            paths.append(path)
            if path == "/running":
                return 200, json.dumps({"running": [{"model": "a", "state": "ready", "proxy": "http://127.0.0.1:5801"}]}).encode()
            return 200, b"[]"
        self.sup.http_get = http_get
        orig = nodeagent.http_get_raw
        nodeagent.http_get_raw = lambda port, path, timeout=2.0, **k: (raw.append((port, path)) or (200, b'[{"is_processing": true}, {"is_processing": false}]'))
        self.addCleanup(setattr, nodeagent, "http_get_raw", orig)
        for _ in range(12):
            self.clock[0] += 1
            self.sup.tick()
        self.assertFalse([p for p in paths if "/upstream/" in p])      # 依頼が無い間は llama-swap の利用に数えられる読みをしない
        self.assertEqual(raw, [])
        self.sup.inflight.add(object())
        for _ in range(6):
            self.clock[0] += 1
            self.sup.tick()
        self.assertEqual(self.sup.slots, {"total": 2, "in_use": 1})
        self.assertEqual(raw[0], (5801, "/slots"))
        self.assertFalse([p for p in paths if "/upstream/" in p])      # proxy があれば llama-swap を通さない
        self.sup.inflight._items.clear()
        self.sup._refresh_slots()
        self.assertEqual(self.sup.slots, {"total": 2, "in_use": 0})
        self.sup.proxy_ports = {}                                       # proxy の口が分からないときは、依頼中だけ /upstream
        self.sup.inflight.add(object())
        self.sup._refresh_slots()
        self.assertEqual([p for p in paths if "/upstream/" in p], ["/upstream/a/slots"])


class ChildSupervisionTests(AgentCase):
    def _crash_cycle(self):
        """起こす（proc が無ければ）→ 子を落とす → 見張りが気づく。"""
        self.clock[0] += 1
        self.sup.tick()
        if self.sup.proc is not None:
            self.sup.proc.dead = True
            self.sup.proc.returncode = 1
        self.clock[0] += 1
        self.sup.tick()

    def test_child_exit_restarts_only_child(self):
        """目的: 子のプロセスが落ちたら子だけを起こし直し、child_restart の出来事を残す（代理は落ちない）。
        根拠: 2026-12-19 利用者の依頼（自己回復: 子の見張り）。"""
        self.running()
        n = len(self.started)
        self.sup.proc.dead = True
        self.sup.proc.returncode = -9
        self.sup.tick()
        self.assertIn("child_restart", self.kinds())
        ev = [e for e in self.events() if e["kind"] == "child_restart"][-1]
        self.assertTrue(ev["reason"].startswith("exited:"))
        self.assertEqual(self.sup.server_state, "stopped")
        self.sup.tick()
        self.assertEqual(len(self.started), n + 1)       # 次の見張りで子だけ起こし直す
        self.assertEqual(self.sup.server_state, "starting")

    def test_giveup_after_max_restarts_and_pause(self):
        """目的: restart_window の中で max_restarts を超えたら child_giveup を残し、child_paused_until の間は起こさない。過ぎれば再開。
        根拠: 2026-12-19 利用者の依頼（自己回復: 繰り返す不具合で無限に起こし直さない）。"""
        self.running()
        for _ in range(4):
            self._crash_cycle()
        kinds = self.kinds()
        self.assertEqual(kinds.count("child_restart"), 3)
        self.assertEqual(kinds.count("child_giveup"), 1)
        self.assertGreater(self.sup.child_paused_until, self.clock[0])
        n = len(self.started)
        for _ in range(3):
            self.clock[0] += 10
            self.sup.tick()
        self.assertEqual(len(self.started), n)           # 止めている間は起こさない
        self.assertEqual(self.sup.server_state, "stopped")
        self.clock[0] = self.sup.child_paused_until + 1
        self.sup.tick()
        self.assertEqual(len(self.started), n + 1)       # あきらめの時間が過ぎれば再開

    def test_no_response_restarts_after_limit(self):
        """目的: running 中に /running が health_fail_limit 回続けて答えないと no_response で起こし直す（途中の 1〜2 回では起こさない）。
        根拠: 2026-12-19 利用者の依頼（自己回復: 応答なしの検知）。"""
        self.running()
        limit = self.cfg["child"]["health_fail_limit"]

        def refuse(path, timeout=2.0):
            raise ConnectionRefusedError()

        self.sup.http_get = refuse
        for _ in range(limit - 1):
            self.sup.tick()
        self.assertNotIn("child_restart", self.kinds())
        self.sup.tick()
        ev = [e for e in self.events() if e["kind"] == "child_restart"]
        self.assertTrue(ev and ev[-1]["reason"] == "no_response")

    def test_no_response_counter_resets_on_answer(self):
        """目的: 途中で答えれば応答なしの数えを 0 に戻す（連続でないものは数えない）。
        根拠: 2026-12-19 利用者の依頼（自己回復。誤って起こし直さない）。"""
        self.running()
        limit = self.cfg["child"]["health_fail_limit"]
        good = self.sup.http_get

        def refuse(path, timeout=2.0):
            raise ConnectionRefusedError()

        for _ in range(3):
            self.sup.http_get = refuse
            for _ in range(limit - 1):
                self.sup.tick()
            self.sup.http_get = good
            self.sup.tick()
        self.assertNotIn("child_restart", self.kinds())

    def _meminfo(self, mb: int):
        (self.proc_root / "meminfo").write_text(f"MemTotal: 16000000 kB\nMemAvailable: {mb * 1024} kB\n")

    def test_memory_low_unloads_idle_model(self):
        """目的: MemAvailable が min_mem_available_mb 未満で、読み込み済み・推論なしなら /api/models/unload を呼び memory_low を残す。
        根拠: 2026-12-19 利用者の依頼（自己回復・SteamShine と競合しない: ゲーム側のメモリを奪わない）。"""
        calls = []
        self.sup.http_get_post = lambda path: calls.append(path)
        self.running(loaded=("a",))
        self._meminfo(100)
        for _ in range(6):
            self.sup.tick()
            if calls:
                break
        self.assertEqual(calls, ["/api/models/unload"])
        ev = [e for e in self.events() if e["kind"] == "memory_low"]
        self.assertTrue(ev and ev[0]["available_mb"] == 100)

    def test_memory_low_leaves_busy_or_roomy(self):
        """目的: 空きに余裕があれば外さない。推論が走っているときも外さない（依頼を壊さない）。
        根拠: 2026-12-19 利用者の依頼（自己回復。必要なときだけ手当てする）。"""
        calls = []
        self.sup.http_get_post = lambda path: calls.append(path)
        self.running(loaded=("a",))
        self._meminfo(8000)
        for _ in range(11):
            self.sup.tick()
        self.assertEqual(calls, [])
        self._meminfo(100)
        self.sup.inflight.add(object())
        for _ in range(11):
            self.sup.tick()
        self.assertEqual(calls, [])
        self.assertNotIn("memory_low", self.kinds())


if __name__ == "__main__":
    unittest.main()
