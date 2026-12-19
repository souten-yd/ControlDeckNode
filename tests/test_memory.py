"""代理の常駐メモリ（RSS）とスレッド数の試験。代理を本物のプロセスで起こす（python3 -I -S nodeagent.py run・TLS self-signed・child.scope=false・
空いている口・llama-swap は存在しないパス・HOME は一時・PATH は空のフォルダ）。終わったら SIGTERM → 生存を確かめて SIGKILL。

目的: ゲーム用 PC の RAM・CPU を取り合わないよう、常駐の芯が軽いままであること（RSS・スレッドは輪と見張りの 2 本だけ）。
根拠: 2026-12-19 利用者の依頼「…診断・メモリ軽量・SteamShine と競合しない」（メモリ軽量）。README の目安は約 20MB。
環境変数: RSS_WAIT（起動後に待つ秒数・既定 3）。RSS_ANON_BUDGET_MB（RssAnon の目標・既定 12）。RSS_CEILING_MB（VmRSS の天井・既定 24）。
注意: 2026-12-19 の実測（Ubuntu の python3.12・TLS あり）は VmRSS 約 25MB ＝ RssAnon 約 12.5MB（代理だけが持つ分）＋RssFile 約 12.5MB（共有の頁）。
"""
import importlib.util
import os
import tempfile
import time
import unittest
from pathlib import Path

from .helpers import AGENT_DIR

_spec = importlib.util.spec_from_file_location("measure_rss", AGENT_DIR / "packaging" / "measure_rss.py")
measure = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(measure)

RSS_WAIT = float(os.environ.get("RSS_WAIT", "3"))
ANON_BUDGET_MB = float(os.environ.get("RSS_ANON_BUDGET_MB", "12"))
CEILING_MB = float(os.environ.get("RSS_CEILING_MB", "24"))


class MemoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._td = tempfile.TemporaryDirectory()
        cls.proc = None
        try:
            cls.proc, cls.port = measure.start_agent(cls._td.name)
            measure.wait_ready(cls.proc, cls.port)
            time.sleep(RSS_WAIT)
            code, _ = measure.get(cls.port, "/status")          # TLS で 1 回読む
            assert code == 200
            cls.status = measure.proc_status(cls.proc.pid)
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        if cls.proc is not None:
            measure.stop_agent(cls.proc)
            assert cls.proc.poll() is not None, "代理が残っています"
        cls._td.cleanup()

    def test_threads_are_wheel_and_watcher_only(self):
        """目的: スレッドが 2 本（selectors の輪＝主スレッドと見張り）だけ。接続ごとのスレッドを作らない。
        根拠: 2026-12-19 利用者の依頼（メモリ軽量。芯は 1 本の輪＋見張り）。"""
        self.assertEqual(self.status["Threads"], 2)

    def test_rss_anon_under_budget(self):
        """目的: 代理だけが持つ分（RssAnon）が目標（既定 12MB。モジュール起動の実測 開発機 約 7.9MB・Steam Deck 約 9.7MB＋揺れ。スクリプト起動は約 15.9MB だった・docs/ISSUES.md #28）未満。RssFile は libpython・libssl などの共有の頁で他と共有される。
        根拠: 2026-12-19 利用者の依頼（メモリ軽量）。"""
        mb = self.status["RssAnon"] / 1024
        print(f"\n[memory] RssAnon={mb:.1f}MB RssFile={self.status['RssFile'] / 1024:.1f}MB VmRSS={self.status['VmRSS'] / 1024:.1f}MB Threads={self.status['Threads']}")
        self.assertLess(mb, ANON_BUDGET_MB, f"RssAnon={mb:.1f}MB")

    def test_rss_under_ceiling(self):
        """目的: VmRSS（RssAnon＋RssFile）が天井（既定 24MB。実測 約 20MB）未満（悪化の止め）。
        根拠: 2026-12-19 利用者の依頼（メモリ軽量）。"""
        mb = self.status["VmRSS"] / 1024
        self.assertLess(mb, CEILING_MB, f"VmRSS={mb:.1f}MB")

    def test_agent_stops_on_sigterm_and_leaves_clean_marker(self):
        """目的: SIGTERM で止まる（試験の最後に使う停止の手順そのもの）。止める前に agent.json（版・pid）が書かれている。
        根拠: 2026-12-19 利用者の依頼（更新の成功の判定は agent.json。止め方の予算）。"""
        import json
        info = json.loads((Path(self._td.name) / "state" / "agent.json").read_text())
        self.assertEqual(info["pid"], self.proc.pid)
        self.assertTrue(info["version"])


if __name__ == "__main__":
    unittest.main()
