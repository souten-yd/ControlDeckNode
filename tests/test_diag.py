"""診断（GET /diag）と出来事（GET /control/events）の試験。served の代理へ HTTP で要求し、/diag は本物の agentops の子プロセスが答える
（HOME は一時、PATH は空のフォルダ＝ systemctl・timedatectl・openssl が無くても失敗せず None で埋まること。本物の物は呼ばれない）。

目的: 利用者が遠くから「なぜ止まった・どの版・メモリはいくつ・何が動いている」を 1 回で見られること。診断は鍵つき。
  危ない設定（--mlock・--no-mmap・ttl=0）は警告に出ること。出来事は ts より後だけ返ること。
根拠: 2026-12-19 利用者の依頼「遠隔の電源・更新・自己回復・ループで前の版へ完全復帰・診断・メモリ軽量・SteamShine と競合しない」（診断）。
"""
import os
import tempfile
import time
import unittest
from pathlib import Path

import agentops
import nodeagent

from .helpers import ServedCase, child_env, make_cfg, write_config

NOW = int(time.time())


class DiagTests(ServedCase):
    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"
        self.home.mkdir()
        empty = self.tmp / "emptybin"
        empty.mkdir()
        child_env(self, self.home, empty)

    def test_diag_requires_key(self):
        """目的: 鍵なしの /diag は 401 で、audit に denied（key）が残る。
        根拠: 2026-12-19 利用者の依頼（診断は鍵つき）。"""
        code, _, _ = self.req("GET", "/diag", key=None)
        self.assertEqual(code, 401)
        self.assertTrue(any(a["op"] == "/diag" and a["result"] == "denied" for a in self.audit_log()))

    def test_diag_shape_with_missing_tools(self):
        """目的: 鍵ありで 200・schema=controldeck-node-diag/1 と、version・lkg・bad_versions・restarts・child・gpu（temp_c を含む）・disk・memory・parts（core と ops）・
          gaming・errors・clock・warnings・ops が揃う。systemctl・timedatectl・openssl が無くても失敗せず None で埋まる。
        根拠: 2026-12-19 利用者の依頼（診断。道具の無い SteamOS でも動く）。"""
        sd = self.state_dir
        sd.mkdir(parents=True, exist_ok=True)
        (sd / "lkg").write_text("1.0.0\n")
        (sd / "bad-versions").write_text("2.0.0\n")
        (sd / "starts.log").write_text(f"{NOW - 100} start 1.0.0\n{NOW - 90} crash 1.0.0\n{NOW - 80} start 1.0.0\n{NOW - 90000} crash 0.9.0\n")
        nodeagent.emit(self.cfg, "child_restart", reason="no_response")
        self.running()
        code, j = self.jreq("GET", "/diag")
        self.assertEqual(code, 200, j)
        self.assertEqual(j["schema"], "controldeck-node-diag/1")
        self.assertEqual(j["version"], nodeagent.VERSION)
        self.assertEqual(j["lkg"], "1.0.0")
        self.assertEqual(j["bad_versions"], ["2.0.0"])
        r = j["restarts"]
        self.assertTrue(r["starts_24h"] == 2 and r["crashes_24h"] == 1)        # 24 時間より前の crash は数えない
        self.assertTrue("child" in r and "child_paused_until" in r)
        self.assertEqual(j["child"]["state"], "running")
        self.assertIn("temp_c", j["gpu"])
        self.assertIsInstance(j["disk"], list)
        mem = j["memory"]
        self.assertTrue({"available_mb", "core_rss_kb", "ops_rss_kb"} <= set(mem))
        self.assertGreater(mem["core_rss_kb"], 0)
        names = {p["name"] for p in j["parts"]}
        self.assertTrue({"core", "ops"} <= names)
        self.assertIs(j["gaming"], False)
        self.assertTrue(isinstance(j["errors"], dict) and {"last_error", "recent", "update"} <= set(j["errors"]))
        self.assertTrue(any(e["kind"] == "child_restart" for e in j["errors"]["recent"]))
        self.assertTrue("time" in j["clock"] and j["clock"]["ntp_synced"] is None)       # timedatectl が無い → None
        self.assertIsNone(j["cert"])                                                       # 証明書が無い（tls off）
        self.assertIsInstance(j["warnings"], list)
        self.assertEqual(j["ops"], nodeagent.ops_enabled(self.cfg))
        self.assertIn("diag", j["ops"])

    def test_diag_has_stream_source_and_recovery(self):
        """目的: /diag に配信の判定の出どころ（stream_source: judged_by・activity・serverinfo の last_ok_at・last_error）と、guard.sh の最後の記録（errors.recovery）が出る。
        根拠: 2026-12-19 実機の報告（配信の判定の出どころ・止まった理由を /diag から見たい）。"""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "recovery.json").write_text('{"event":"start_limit","reason":"config_error","trial":false}')
        self.running()
        code, j = self.jreq("GET", "/diag")
        self.assertEqual(code, 200, j)
        src = j["stream_source"]
        self.assertIn(src["judged_by"], ("activity", "serverinfo", "proc", "none"))
        self.assertTrue({"last_try_at", "last_ok_at", "last_error"} <= set(src["activity"]))
        self.assertEqual(j["errors"]["recovery"]["reason"], "config_error")

    def test_diag_reports_gaming(self):
        """目的: ゲーム中は gaming=true・reason=gaming・game が診断に出る。
        根拠: 2026-12-19 利用者の依頼（診断。なぜ使えないかが分かる）。"""
        from .helpers import reaper
        reaper(self.proc_root, 20, "1245620")
        self.sup.tick()
        self.sup.tick()
        code, j = self.jreq("GET", "/diag")
        self.assertTrue(code == 200 and j["gaming"] is True and j["reason"] == "gaming" and j["game"]["app_id"] == "1245620")

    def test_events_after_returns_only_newer(self):
        """目的: GET /control/events?after=<ts> が、その ts より後の出来事だけを返す。鍵なしは 401。
        根拠: 2026-12-19 利用者の依頼（遠隔の自己回復・更新の出来事を司令塔が拾う）。"""
        for k in ("e1", "e2", "e3"):
            nodeagent.emit(self.cfg, k)
        code, j = self.jreq("GET", "/control/events")
        self.assertEqual([e["kind"] for e in j["events"]], ["e1", "e2", "e3"])
        ts2 = j["events"][1]["ts"]
        code, j = self.jreq("GET", f"/control/events?after={ts2}")
        self.assertEqual([e["kind"] for e in j["events"]], ["e3"])
        self.assertEqual(j["version"], nodeagent.VERSION)
        self.assertEqual(self.req("GET", "/control/events", key=None)[0], 401)
        code, j = self.jreq("GET", f"/control/events?after={j['events'][0]['ts']}")
        self.assertEqual(j["events"], [])


class WarningsTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)

    def test_warnings_flag_mlock_no_mmap_and_ttl_zero(self):
        """目的: warnings_of が --mlock・--no-mmap（全体の extra_args でもモデルごとの extra_args でも）と swap.ttl=0 を警告に挙げる。既定では挙げない。
        根拠: 2026-12-19 利用者の依頼（診断・メモリ軽量: ゲームの RAM を奪う設定を見える化）。"""
        self.assertEqual(agentops.warnings_of(make_cfg(self.tmp)), [])
        cfg = make_cfg(self.tmp, llama={"extra_args": ["--mlock"]}, models={"m": {"file": "a.gguf", "extra_args": ["--no-mmap"]}}, swap={"ttl": 0})
        w = " ".join(agentops.warnings_of(cfg))
        self.assertTrue("--mlock" in w and "--no-mmap" in w and "ttl" in w)

    def test_warnings_include_steamshine_port_overlap(self):
        """目的: 設定の口が SteamShine の口と重なっていれば、診断の警告にも出る。
        根拠: 2026-12-19 利用者の依頼（SteamShine と競合しない・診断）。"""
        w = agentops.warnings_of(make_cfg(self.tmp, listen_port=47990))
        self.assertTrue(any("SteamShine" in x for x in w))


if __name__ == "__main__":
    unittest.main()
