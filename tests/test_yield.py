"""ゲーム・配信の開始で推論の子を手早く明け渡す動き（0.4.0）の試験。

目的: ゲーム開始から約 2 秒以内に VRAM が空くこと。(1) reaper の印は 1 回見えたらすぐ外す（enter_polls を待たない・弱い印は今のまま）、
  (2) 子がいる間だけ /proc を yield.scan_s（0.5 秒）ごとに見る（いなければ増やさない）、(3) unload は短い時間切れ→SIGTERM→1 秒で SIGKILL（子孫まで）、
  (4) 止める処理で tick を止めない（実運転は別のスレッド）、(5) 検出→子の終了の時間を出来事 child_yielded と last_yield（/diag）に残す。
根拠: 2026-12-19 利用者の決定「ゲームを開始するときに推論をしていた場合は、推論を止めて、すぐにゲームに明け渡してほしい」。
  0.3.1 は検出が最大約 4 秒（2 秒 × enter_polls 2 回）・停止は SIGTERM を最大 15 秒待ち、その間は tick も見張りも止まっていた。
"""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import nodeagent

from .helpers import AgentCase, make_cfg, proc, reaper

STUBBORN = "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(60)"


class YieldTickTests(AgentCase):
    def test_reaper_mark_is_acted_on_in_one_poll(self):
        """目的: reaper SteamLaunch の印は 1 回見えたらすぐ game になり子が止まる（enter_polls=2 を待たない）。
        根拠: 2026-12-19 利用者の決定（2 秒以内に明け渡す）。0.3.1 は 2 回続けて見えるまで最大約 4 秒かかった。"""
        self.running()
        reaper(self.proc_root, 500, "1245620")
        self.sup.tick()
        self.assertIsNotNone(self.sup.game)
        self.assertIsNone(self.sup.proc)
        self.assertIn("child_yielded", self.kinds())

    def test_weak_mark_still_needs_enter_polls(self):
        """目的: 名前の一致（extra_game_patterns）などの弱い印は今のまま enter_polls 回続くまで外さない。
        根拠: 2026-12-19 利用者の依頼（確かな印だけ即時にする）。"""
        self.cfg["game"]["extra_game_patterns"] = ["heroic-game"]
        self.running()
        proc(self.proc_root, 600, ["/opt/heroic-game", "--x"], "heroic-game")
        self.sup.tick()
        self.assertIsNone(self.sup.game)
        self.sup.tick()
        self.assertIsNotNone(self.sup.game)

    def test_fast_scan_only_while_a_child_runs(self):
        """目的: 実運転では子がいる間だけ 0.5 秒おきに /proc を見る。子がいなければ poll_interval のまま（CPU を増やさない）。
        子がいるとき、重い回の間の 0.5 秒の回で reaper が見えたらすぐ外す。子がいないときの待ちは poll_interval のまま。
        根拠: 2026-12-19 利用者の決定（検出の遅れを縮める。ただし常時の負荷は増やさない）。"""
        self.cfg["poll_interval"] = 2.0
        self.running()
        self.sup.realtime = True
        self.assertEqual(self.sup.next_wait(), 0.5)
        self.clock[0] += 0.5
        reaper(self.proc_root, 500, "1")
        self.sup.tick()
        self.assertIsNotNone(self.sup.game)
        self.sup._stopper.join(5)
        self.assertIsNone(self.sup.proc)
        self.assertEqual(self.sup.next_wait(), 2.0)       # 子がいない: 増やさない

    def test_non_realtime_tick_is_unchanged(self):
        """目的: 実運転でない（試験・既定）の tick は、同じ時刻の続けての呼びでも毎回重い回まで進む（既存の試験の前提）。
        根拠: 既存の試験が同じ時計で tick を続けて呼ぶ。"""
        self.running()
        n = self.sup._ticks
        self.sup.tick()
        self.assertEqual(self.sup._ticks, n + 1)


class StubbornChildTests(unittest.TestCase):
    """SIGTERM を無視する本物の子（と、別のセッションへ逃げた孫）。os.killpg は本物。"""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        (self.tmp / "proc").mkdir()
        self.cfg = make_cfg(self.tmp)
        self.sup = nodeagent.Supervisor(self.cfg, proc_root=str(self.tmp / "proc"), sys_root=str(self.tmp / "sys"),
                                        http_get=lambda path, timeout=2.0: (200, b"{}"))
        self.sup.http_get_post = lambda path: None
        self.grand = None

    def start_child(self, with_grandchild=False):
        code = STUBBORN
        if with_grandchild:
            code = ("import subprocess,sys;g=subprocess.Popen([sys.executable,'-c'," + repr(STUBBORN) + "],start_new_session=True);"
                    "print(g.pid,flush=True);" + STUBBORN)
        p = subprocess.Popen([sys.executable, "-c", code], start_new_session=True, stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait()))
        if with_grandchild:
            self.grand = int(p.stdout.readline())
            self.addCleanup(lambda: os.kill(self.grand, signal.SIGKILL) if nodeagent.Supervisor._alive(self.grand) else None)
        else:
            time.sleep(0.3)           # SIGTERM の無視を設定し終えるまで
        self.sup.proc, self.sup.server_state = p, "running"
        return p

    def test_stubborn_child_dies_within_about_one_second(self):
        """目的: SIGTERM を無視する子が、検出の約 1 秒後（term_wait_s）の SIGKILL で消え、last_yield に時間が残る。
        根拠: 2026-12-19 利用者の決定（2 秒以内。0.3.1 は stop_timeout の 15 秒まで待った）。"""
        p = self.start_child()
        self.sup._detect_mono = time.monotonic()
        t0 = time.monotonic()
        self.sup._yield_child("gaming")
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertIsNotNone(p.poll())
        self.assertIsNone(self.sup.proc)
        ly = self.sup.last_yield
        self.assertTrue(ly["killed"])
        self.assertGreaterEqual(ly["total_s"], 1.0)
        self.assertLess(ly["total_s"], 2.0)
        self.assertEqual(ly["reason"], "gaming")
        ev = [e for e in nodeagent.read_events(self.cfg, 0) if e["kind"] == "child_yielded"]
        self.assertEqual(len(ev), 1)

    def test_grandchild_in_other_session_is_killed_too(self):
        """目的: プロセスグループの外へ出た子孫（llama-swap の下の llama-server が別グループのとき）も確実に終わる。
        根拠: 2026-12-19 利用者の決定（子孫まで。プロセスが終われば VRAM が戻る）。"""
        self.start_child(with_grandchild=True)
        self.sup.proc_root = "/proc"          # 子孫は本物の /proc の ppid からたどる
        self.sup._yield_child("gaming")
        time.sleep(0.1)
        self.assertFalse(nodeagent.Supervisor._alive(self.grand))

    def test_grandchild_born_during_term_wait_is_killed(self):
        """目的: SIGTERM を待つ間に子が産んだ孫（別のセッション・SIGTERM を無視）も、SIGKILL の直前にもう一度たどって全部消す。
        根拠: docs/ISSUES.md #29（止め始めた時点の子孫の一覧だけに SIGKILL を送り、待つ間に生まれた子孫が残った）。"""
        pidfile = self.tmp / "grand.pid"
        code = ("import signal,subprocess,sys,time\n"
                "G=" + repr(STUBBORN) + "\n"
                "def h(*a):\n"
                "    g=subprocess.Popen([sys.executable,'-c',G],start_new_session=True)\n"
                "    open(" + repr(str(pidfile)) + ",'w').write(str(g.pid))\n"
                "signal.signal(signal.SIGTERM,h)\n"
                "signal.pthread_sigmask(signal.SIG_UNBLOCK,{signal.SIGTERM})\n"      # 呼び出し元が SIGTERM をブロックしていても届くように
                "print('ready',flush=True)\n"
                "while True: time.sleep(1)\n")
        p = subprocess.Popen([sys.executable, "-c", code], start_new_session=True, stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait()))
        p.stdout.readline()
        self.sup.proc, self.sup.server_state = p, "running"
        self.sup.proc_root = "/proc"
        self.sup._yield_child("gaming")
        self.assertTrue(pidfile.exists())
        grand = int(pidfile.read_text())
        self.addCleanup(lambda: os.kill(grand, signal.SIGKILL) if nodeagent.Supervisor._alive(grand) else None)
        time.sleep(0.2)
        self.assertFalse(nodeagent.Supervisor._alive(grand))
        self.assertIsNotNone(p.poll())

    def test_reused_pid_is_not_killed(self):
        """目的: 記録した starttime と違う（pid が使い回された）プロセスには信号を送らず、「生きている」とも数えない。
        根拠: docs/ISSUES.md #29（待つ間に pid が使い回されると別のプロセスを止めるおそれ）。"""
        bystander = subprocess.Popen([sys.executable, "-c", STUBBORN], start_new_session=True)
        self.addCleanup(lambda: (bystander.poll() is None and bystander.kill(), bystander.wait()))
        time.sleep(0.3)
        real = nodeagent.Supervisor._starttime(bystander.pid)
        self.assertIsNotNone(real)
        stale = {bystander.pid: str(int(real) + 12345)}         # 「同じ pid の、別の（死んだ）プロセス」の記録
        self.assertFalse(nodeagent.Supervisor._alive(bystander.pid, stale[bystander.pid]))
        self.assertTrue(nodeagent.Supervisor._alive(bystander.pid, real))
        self.sup._kill_tree(subprocess.Popen([sys.executable, "-c", "pass"]), signal.SIGKILL, stale)
        time.sleep(0.2)
        self.assertIsNone(bystander.poll())                       # 別のプロセスは無事
        self.sup._kill_tree(subprocess.Popen([sys.executable, "-c", "pass"]), signal.SIGKILL, {bystander.pid: real})
        self.assertIsNotNone(bystander.wait(5))                   # starttime が合えば止める

    def test_realtime_stop_does_not_block_tick(self):
        """目的: 実運転では明け渡しは別のスレッドで進み、tick（見張り）は待たずに返る。
        根拠: 2026-12-19 利用者の決定（止める処理で tick と watchdog を止めない）。0.3.1 は _stop が tick の中で待った。"""
        p = self.start_child()
        self.sup.realtime = True
        self.sup.cfg["game"]["enabled"] = True
        reaper(self.tmp / "proc", 700, "9")
        t0 = time.monotonic()
        self.sup.tick()
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertIsNotNone(self.sup.game)
        self.assertTrue(self.sup._stopper.is_alive())
        self.sup.tick()                                  # 2 回目も二重に止めに行かず、すぐ返る
        self.sup._stopper.join(5)
        self.assertIsNotNone(p.poll())
        self.assertIsNone(self.sup.proc)


class NoAutoPowerTests(AgentCase):
    def test_no_automatic_power_operation(self):
        """目的: 電源の自動の操作（自動で眠らせる・切る）は無い。長く何も起きなくても、遠隔の /control/power が来ない限り電源の操作は始まらない。
          設定の既定にも自動の電源の項目が無い。将来足すときは既定を無効にし、条件に状態の口の power.safe と人が使っていないこと（logind の IdleHint）を入れる（CONTRACT.md）。
        根拠: 2026-12-19 利用者の依頼（自動の電源操作は既定で無効。配信中は force でも断る今の形を保つ）。"""
        self.running()
        for _ in range(50):
            self.clock[0] += 600
            self.sup.tick()
        self.assertIsNone(self.sup.pending_power)
        self.assertEqual(self.sup.power_until, 0.0)
        self.assertEqual(self.sup.detached, [])
        self.assertFalse([k for k in nodeagent.DEFAULTS if "idle" in k or "auto_power" in k or "autosleep" in k])
        self.assertFalse([k for k in nodeagent.DEFAULTS["remote_ops"] if "auto" in k])


if __name__ == "__main__":
    unittest.main()
