"""遠隔の電源（suspend・poweroff・reboot）の試験。served の代理へ HTTP で要求し、実際の電源の操作・systemctl は一切呼ばない
（芯の側は nodeagent.start_op_process を差し替え、agentops.op_power は runner の偽物・delay=0 で動かす）。

目的: 決まった操作の名前だけを受け、鍵なし・知らない操作・誤った action・設定で切った機械・ゲーム中・配信中・推論中を安全に断り、
  受け付けたら llama-swap を止めた後に 1 回だけ電源の処理を起こすこと。失敗は出来事に残し、鍵らしき値は伏せること。
根拠: 2026-12-19 利用者の依頼「遠隔の電源・更新・自己回復…」（遠隔の電源）。
"""
import types
import unittest
from unittest import mock

import agentops
import nodeagent

from .helpers import ServedCase, make_cfg, read_jsonl, reaper, write_config, AgentCase, proc

import tempfile
from pathlib import Path


class PowerHttpTests(ServedCase):
    def power(self, body, key="cdn-test-key"):
        return self.jreq("POST", "/control/power", body, key=key)

    def test_no_key_is_401_and_audited(self):
        """目的: 鍵なしの電源の要求は 401 で、何も予約せず、audit に denied（key）が残る。
        根拠: 2026-12-19 利用者の依頼（遠隔の電源は鍵つきだけ）。"""
        code, _ = self.power({"action": "suspend"}, key=None)
        self.assertEqual(code, 401)
        self.assertIsNone(self.sup.pending_power)
        self.assertTrue(any(a["result"] == "denied" and a.get("reason") == "key" for a in self.audit_log()))

    def test_unknown_control_op_is_404_and_audited(self):
        """目的: 決まった操作以外（/control/shell など）は 404 で、audit.jsonl に denied（unknown_op）。任意のシェルを動かす口は無い。
        根拠: 2026-12-19 利用者の依頼（遠隔の電源・更新は決まった操作の名前だけ）。"""
        for path in ("/control/shell", "/control/exec", "/control/power/../shell"):
            code, _ = self.jreq("POST", path, {"cmd": "id"})
            self.assertEqual(code, 404, path)
        denied = [a for a in self.audit_log() if a["result"] == "denied" and a.get("reason") == "unknown_op"]
        self.assertTrue(any(a["op"] == "/control/shell" for a in denied))

    def test_bad_action_is_400(self):
        """目的: suspend・poweroff・reboot 以外の action は 400（bad_action）で予約しない。
        根拠: 2026-12-19 利用者の依頼（遠隔の電源）。"""
        for body in ({"action": "rm -rf /"}, {"action": ""}, {}):
            code, j = self.power(body)
            self.assertEqual(code, 400)
            self.assertEqual(j["error"]["code"], "bad_action")
        self.assertIsNone(self.sup.pending_power)

    def test_disabled_by_config_is_403(self):
        """目的: remote_ops.power=false の機械は 403 で断る。
        根拠: 2026-12-19 利用者の依頼（遠隔の電源は機械ごとに切れる）。"""
        self.cfg["remote_ops"]["power"] = False
        code, j = self.power({"action": "suspend"})
        self.assertEqual(code, 403)
        self.assertIsNone(self.sup.pending_power)
        self.assertNotIn("power", nodeagent.ops_enabled(self.cfg))

    def _game(self):
        reaper(self.proc_root, 20, "1245620")
        self.sup.tick()
        self.sup.tick()
        self.assertEqual(self.sup.busy()[1], "gaming")

    def test_gaming_is_409_unless_force(self):
        """目的: ゲーム中は 409（gaming）。force なら 202 で受け付ける。
        根拠: 2026-12-19 利用者の依頼（遠隔の電源。遊んでいる人の画面を勝手に切らない）。"""
        self._game()
        code, j = self.power({"action": "suspend"})
        self.assertTrue(code == 409 and j["error"]["code"] == "gaming")
        self.assertIsNone(self.sup.pending_power)
        code, j = self.power({"action": "suspend", "force": True})
        self.assertEqual(code, 202)
        self.assertEqual(self.sup.pending_power, "suspend")

    def test_streaming_is_409_even_with_force(self):
        """目的: 配信中（SteamShine）は force でも 409（streaming）。
        根拠: 2026-12-19 利用者の依頼（SteamShine と競合しない: 遠くで遊んでいる人の配信を切らない）。"""
        proc(self.proc_root, 100, ["/home/deck/.local/bin/steamshine"], "steamshine")
        self.sup.fetch_activity = lambda: {"status": True, "schema_version": 1, "streaming": {"state": "active"}}
        self.sup.tick()
        self.sup.clock = lambda: 1003.0
        self.sup.tick()
        self.assertEqual(self.sup.busy()[1], "streaming")
        for body in ({"action": "reboot"}, {"action": "reboot", "force": True}):
            code, j = self.power(body)
            self.assertTrue(code == 409 and j["error"]["code"] == "streaming")
        self.assertIsNone(self.sup.pending_power)

    def test_inference_running_is_409_force_aborts(self):
        """目的: 推論が走っていると 409（inference_running）。force なら 202 で、走っている依頼を power の理由で中断する。
        根拠: 2026-12-19 利用者の依頼（遠隔の電源。推論の途中を黙って切らない・強行は明示のときだけ）。"""
        token = self.sup.inflight.add(object())
        code, j = self.power({"action": "poweroff"})
        self.assertTrue(code == 409 and j["error"]["code"] == "inference_running")
        self.assertIsNone(self.sup.inflight.aborted(token))
        code, j = self.power({"action": "poweroff", "force": True})
        self.assertEqual(code, 202)
        self.assertEqual(self.sup.inflight.aborted(token), "power")

    def test_accepted_sets_pending_and_tick_starts_op_once(self):
        """目的: 受け付けると pending_power・busy=power が立ち、tick で llama-swap を止めた後に start_op_process("power", detached=True) が 1 回だけ呼ばれる。
          受け付け済みの間の 2 回目は 409（in_progress）。
        根拠: 2026-12-19 利用者の依頼（遠隔の電源。GPU と RAM を返してから電源を切る）。"""
        self.running()
        with mock.patch.object(nodeagent, "start_op_process") as op:
            op.return_value = mock.Mock(poll=lambda: None)
            code, j = self.power({"action": "suspend"})
            self.assertTrue(code == 202 and j["action"] == "suspend")
            self.assertEqual(self.sup.pending_power, "suspend")
            self.assertEqual(self.sup.busy(), (True, "power"))
            code, j = self.power({"action": "reboot"})
            self.assertTrue(code == 409 and j["error"]["code"] == "in_progress")
            op.assert_not_called()                         # HTTP の応答では起こさない（見張りが llama-swap を止めてから）
            self.sup.tick()
            self.assertIsNone(self.sup.proc)               # llama-swap を止めた
            self.assertTrue(self.killed)
            op.assert_called_once()
            args, kw = op.call_args
            self.assertEqual(args[1:3], ("power", {"action": "suspend"}))
            self.assertIs(kw.get("detached"), True)
            self.sup.tick()
            self.sup.tick()
            op.assert_called_once()                        # 続けて呼ばない
        self.assertIsNone(self.sup.pending_power)
        self.assertIn("power", self.kinds())
        self.assertTrue(any(a["op"] == "power" and a["result"] == "accepted" for a in self.audit_log()))


class OpPowerTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.cfg = make_cfg(self.tmp)
        self.path = write_config(self.cfg, self.tmp / "config.json")
        self.sd = Path(self.cfg["state_dir"])

    def run_power(self, action, rc, stderr="", stdout=""):
        calls = []

        def runner(cmd, timeout=30):
            calls.append(cmd)
            return types.SimpleNamespace(returncode=rc, stderr=stderr, stdout=stdout)

        res = agentops.op_power({"config": str(self.path), "action": action, "peer": "t"}, runner=runner, delay=0)
        return res, calls

    def test_success_is_200(self):
        """目的: systemctl が rc=0 なら 200・ok。決まった形の命令（systemctl <action>）だけを渡す。
        根拠: 2026-12-19 利用者の依頼（遠隔の電源。sudo を使わず利用者の権限で）。"""
        res, calls = self.run_power("suspend", 0)
        self.assertTrue(res["code"] == 200 and res["body"]["ok"])
        self.assertEqual(calls, [["systemctl", "suspend"]])
        self.assertTrue(any(a["op"] == "power" and a["result"] == "ok" for a in read_jsonl(self.sd / "audit.jsonl")))

    def test_failure_is_500_event_and_masks_key(self):
        """目的: rc≠0 は 500 と events.jsonl の power_failed。stderr にある鍵らしき値（cdn- で始まる長い値）は応答にも出来事にも伏せる。
        根拠: 2026-12-19 利用者の依頼（遠隔の電源。失敗は知らせる・鍵を漏らさない）。"""
        secret = "cdn-" + "A1b2C3d4" * 4
        res, _ = self.run_power("poweroff", 1, stderr=f"Access denied for token {secret} polkit")
        self.assertEqual(res["code"], 500)
        self.assertEqual(res["body"]["error"]["code"], "power_failed")
        self.assertNotIn(secret, str(res))
        evs = [e for e in read_jsonl(self.sd / "events.jsonl") if e["kind"] == "power_failed"]
        self.assertTrue(evs and evs[0]["action"] == "poweroff")
        self.assertNotIn(secret, str(evs))
        self.assertIn("polkit", evs[0]["detail"])

    def test_bad_action_is_400_and_runs_nothing(self):
        """目的: 決まった名前以外の action は 400 で、何も実行しない。
        根拠: 2026-12-19 利用者の依頼（任意のコマンドを動かす口は無い）。"""
        res, calls = self.run_power("halt; id", 0)
        self.assertEqual(res["code"], 400)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
