"""起動の見張り guard.sh（ExecStartPre の pre・OnFailure の recover）の試験。HOME・CONTROLDECK_NODE_NOW は一時、PATH の先頭は偽の systemctl 等
（呼ばれた引数を記録するだけ）。壊れた版は文字どおり壊れた nodeagent.py にして、そのコードを読まずに動くことも確かめる。

目的: 同じ版が窓（10 分）の中で 3 回異常で止まったら「ループ」とみなし、最後に正常だった版（lkg）へ設定の控えごと戻し、壊れた版を bad-versions に残し、
  戻せないときは戻さず知らせること。窓の外・印の無い（正常に終わった）回は数えないこと。
根拠: 2026-12-19 利用者の依頼「…自己回復・ループで前の版へ完全復帰…」（ループで前の版へ完全復帰）。
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from .helpers import AGENT_DIR, make_fakebin, read_jsonl, script_env

NOW = 1_800_000_000
GUARD = AGENT_DIR / "guard.sh"
OLD_CONF = '{"listen_port": 9999, "note": "broken-version-config"}'
LKG_CONF = '{"listen_port": 8791, "note": "lkg-config"}'


class GuardBase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.home = self.tmp / "home"
        self.app = self.home / "controldeck-node"
        self.state = self.home / ".local/share/controldeck-node"
        self.conf = self.home / ".config/controldeck-node/config.json"
        self.log = self.tmp / "fake.log"
        self.fakebin = make_fakebin(self.tmp / "fakebin")
        for d in (self.app / "releases", self.state / "run", self.conf.parent):
            d.mkdir(parents=True)

    def release(self, ver: str, broken=False):
        d = self.app / "releases" / ver
        d.mkdir()
        (d / "nodeagent.py").write_text("raise SystemExit('broken')\n(((" if broken else "print('ok')\n")
        return d

    def setup_loop(self, crashes=(100, 200), lkg="1.0.0", marker=True, current="2.0.0", lkg_conf=True):
        self.release("1.0.0")
        self.release("2.0.0", broken=True)
        os.symlink(f"releases/{current}", self.app / "current")
        if lkg:
            (self.state / "lkg").write_text(lkg + "\n")
        if lkg_conf:
            (self.state / "lkg-config.json").write_text(LKG_CONF)
        self.conf.write_text(OLD_CONF)
        (self.state / "starts.log").write_text("".join(f"{NOW - s} crash 2.0.0\n" for s in crashes))
        if marker:
            (self.state / "run/running").write_text(f"2.0.0 {NOW - 50}\n")

    def guard(self, mode, now=NOW, **env):
        e = script_env(self.home, self.fakebin, self.log, CONTROLDECK_NODE_NOW=now, **env)
        return subprocess.run(["bash", str(GUARD), mode], env=e, capture_output=True, text=True, timeout=30)

    def link(self, name):
        p = self.app / name
        return os.readlink(p) if p.is_symlink() else None

    def fake_calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []


class GuardPreTests(GuardBase):
    def test_third_crash_in_window_rolls_back_to_lkg(self):
        """目的: 2.0.0 の異常な止まりが窓の中に 2 件あり、前の回の印が残っている（3 件目）なら pre が lkg の 1.0.0 へ戻す。
          current→1.0.0・previous→2.0.0・bad-versions に 2.0.0・設定が lkg-config の中身・壊れた設定の控え・recovery.json と events.jsonl に loop_rollback。
        根拠: 2026-12-19 利用者の依頼（ループで前の版へ完全復帰）。"""
        self.setup_loop()
        r = self.guard("pre")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.link("current"), "releases/1.0.0")
        self.assertEqual(self.link("previous"), "releases/2.0.0")
        self.assertIn("2.0.0", (self.state / "bad-versions").read_text().split())
        self.assertEqual(self.conf.read_text(), LKG_CONF)
        self.assertEqual((self.conf.parent / "config.json.bad-2.0.0").read_text(), OLD_CONF)
        rec = json.loads((self.state / "recovery.json").read_text())
        self.assertTrue(rec["event"] == "loop_rollback" and rec["from"] == "2.0.0" and rec["to"] == "1.0.0" and rec["crashes"] == 3)
        ev = [e for e in read_jsonl(self.state / "events.jsonl") if e["kind"] == "loop_rollback"]
        self.assertTrue(ev and ev[0]["to"] == "1.0.0" and ev[0]["crashes"] == 3)
        log = (self.state / "starts.log").read_text().splitlines()
        self.assertEqual(sum(1 for x in log if x.endswith("crash 2.0.0")), 3)
        self.assertTrue(log[-1].endswith("start 2.0.0") or "start" in log[-1])
        self.assertTrue((self.state / "run/running").read_text().startswith("1.0.0 "))   # 戻した版の回が始まった印
        self.assertEqual(self.fake_calls(), [])           # pre は systemctl を呼ばない

    def test_pre_never_reads_broken_version_code(self):
        """目的: 壊れた版のフォルダを読めなくしても（chmod 000）pre は成功して戻す。戻しは壊れた版のコードに頼らない。
        根拠: 2026-12-19 利用者の依頼（ループで前の版へ完全復帰: 壊れた版のコードに頼らない別の台本）。"""
        self.setup_loop()
        broken = self.app / "releases" / "2.0.0"
        os.chmod(broken, 0)
        self.addCleanup(os.chmod, broken, 0o755)
        r = self.guard("pre")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.link("current"), "releases/1.0.0")
        self.assertEqual(self.link("previous"), "releases/2.0.0")
        self.assertEqual(self.conf.read_text(), LKG_CONF)

    def test_crashes_outside_window_are_not_counted(self):
        """目的: 窓（既定 600 秒）の外の異常は数えない（印があって 1 件増えても、窓の中は 1 件）。
        根拠: 2026-12-19 利用者の依頼（ループの検知。昔の異常で戻さない）。"""
        self.setup_loop(crashes=(5000, 4000, 3000, 2000))
        r = self.guard("pre")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.link("current"), "releases/2.0.0")
        self.assertFalse((self.state / "bad-versions").exists())
        self.assertFalse((self.state / "recovery.json").exists())
        self.assertEqual(self.conf.read_text(), OLD_CONF)

    def test_no_marker_means_previous_run_was_clean(self):
        """目的: 前の回が正常に終わった（run/running の印が無い）なら、crash を数え足さない。窓に 2 件のままなら戻さない。
          同じ入力で印があれば戻る（対照）。
        根拠: 2026-12-19 利用者の依頼（ループの検知。正常な再起動・更新で戻さない）。"""
        self.setup_loop(marker=False)
        self.guard("pre")
        self.assertEqual(self.link("current"), "releases/2.0.0")
        log = (self.state / "starts.log").read_text().splitlines()
        self.assertEqual(sum(1 for x in log if " crash " in x), 2)
        self.assertTrue((self.state / "run/running").exists())
        (self.state / "run/running").write_text(f"2.0.0 {NOW}\n")   # 次の回: 今度は印が残った（異常で止まった）
        self.guard("pre", now=NOW + 10)
        self.assertEqual(self.link("current"), "releases/1.0.0")

    def test_no_lkg_does_not_roll_back(self):
        """目的: lkg が無いときは戻さず、loop_no_lkg を recovery.json と events.jsonl に残す（current はそのまま）。
        根拠: 2026-12-19 利用者の依頼（ループで前の版へ。戻り先が無いことを知らせる）。"""
        self.setup_loop(lkg="")
        r = self.guard("pre")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.link("current"), "releases/2.0.0")
        self.assertEqual(json.loads((self.state / "recovery.json").read_text())["event"], "loop_no_lkg")
        self.assertIn("loop_no_lkg", [e["kind"] for e in read_jsonl(self.state / "events.jsonl")])
        self.assertEqual(self.conf.read_text(), OLD_CONF)
        self.assertFalse((self.state / "bad-versions").exists())

    def test_lkg_equal_to_current_does_not_roll_back(self):
        """目的: lkg が同じ版（戻り先が自分）なら戻さず loop_no_lkg。
        根拠: 2026-12-19 利用者の依頼（ループで前の版へ。自分自身へは戻せない）。"""
        self.setup_loop(lkg="2.0.0")
        self.guard("pre")
        self.assertEqual(self.link("current"), "releases/2.0.0")
        self.assertEqual(json.loads((self.state / "recovery.json").read_text())["event"], "loop_no_lkg")

    def test_lkg_release_missing_does_not_roll_back(self):
        """目的: lkg の版の中身（nodeagent.py）が無いなら戻さない（無い版へリンクして余計に壊さない）。
        根拠: 2026-12-19 利用者の依頼（ループで前の版へ完全復帰。壊れた戻しをしない）。"""
        self.setup_loop(lkg="0.9.0")
        self.guard("pre")
        self.assertEqual(self.link("current"), "releases/2.0.0")
        self.assertEqual(json.loads((self.state / "recovery.json").read_text())["event"], "loop_no_lkg")

    def test_rollback_without_lkg_config_keeps_current_config(self):
        """目的: 設定の控え（lkg-config.json）が無くても版は戻り、設定には触らない。
        根拠: 2026-12-19 利用者の依頼（ループで前の版へ完全復帰）。"""
        self.setup_loop(lkg_conf=False)
        self.guard("pre")
        self.assertEqual(self.link("current"), "releases/1.0.0")
        self.assertEqual(self.conf.read_text(), OLD_CONF)

    def test_pre_trims_long_starts_log(self):
        """目的: starts.log が 200 行を超えたら末尾 100 行に詰める（ファイルが育ち続けない）。
        根拠: 2026-12-19 利用者の依頼（メモリ・書き込みを増やさない）。"""
        self.setup_loop(crashes=(), marker=False, current="1.0.0")
        (self.state / "starts.log").write_text("".join(f"{NOW - 9000 + i} start 1.0.0\n" for i in range(250)))
        self.guard("pre")
        self.assertLessEqual(len((self.state / "starts.log").read_text().splitlines()), 101)

    def test_unknown_mode_is_usage_error(self):
        """目的: 知らない引数は使い方を出して 2 で終わる（何もしない）。
        根拠: 2026-12-19 利用者の依頼（決まった操作だけ）。"""
        self.setup_loop()
        r = self.guard("shell")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.link("current"), "releases/2.0.0")


class GuardRecoverTests(GuardBase):
    def test_recover_rolls_back_and_restarts_unit(self):
        """目的: recover は lkg へ戻し、偽の systemctl に reset-failed と start（--no-block）を渡す。
        根拠: 2026-12-19 利用者の依頼（ループで前の版へ完全復帰: StartLimit に達したときの OnFailure）。"""
        self.setup_loop(marker=False, crashes=())
        r = self.guard("recover")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.link("current"), "releases/1.0.0")
        self.assertEqual(self.conf.read_text(), LKG_CONF)
        calls = self.fake_calls()
        self.assertIn("systemctl --user reset-failed controldeck-node.service", calls)
        self.assertIn("systemctl --user start --no-block controldeck-node.service", calls)
        self.assertIn("loop_rollback", [e["kind"] for e in read_jsonl(self.state / "events.jsonl")])
        self.assertEqual(json.loads((self.state / "recovery.json").read_text())["reason"], "start_limit")

    def test_recover_without_lkg_only_reports(self):
        """目的: lkg が無い・同じ版なら起こさずに start_limit を知らせる（systemctl を呼ばない）。
        根拠: 2026-12-19 利用者の依頼（ループで前の版へ。戻せないときは無理に起こさない）。"""
        self.setup_loop(lkg="2.0.0", marker=False, crashes=())
        self.guard("recover")
        self.assertEqual(self.link("current"), "releases/2.0.0")
        self.assertEqual(self.fake_calls(), [])
        self.assertEqual(json.loads((self.state / "recovery.json").read_text())["event"], "start_limit")
        self.assertIn("start_limit", [e["kind"] for e in read_jsonl(self.state / "events.jsonl")])


if __name__ == "__main__":
    unittest.main()
