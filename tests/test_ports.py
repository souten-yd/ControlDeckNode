"""口の重なり（SteamShine の口・使用中の口）の試験。代理の設定の検査（validate_config）と install.sh の check_port。HOME は一時・偽の systemctl 等。

目的: 同じ PC の SteamShine（Sunshine）の口（基準 47989 からのずらし -5・0・+1・+2・+9・+10・+11・+21 と mDNS 5353。sunshine.conf の port で基準が変わる）と
  重ならないこと。使用中の口へも入れないこと。重なる設定では何も置かず止まること。
根拠: 2026-12-19 利用者の依頼「…SteamShine と競合しない」。
"""
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

import nodeagent

from .helpers import AGENT_DIR, free_port, make_cfg, make_fakebin, script_env


class ValidateConfigPortTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)

    def problems(self, **over):
        cfg = make_cfg(self.tmp, **over)
        return [p for p in nodeagent.validate_config(cfg) if "SteamShine" in p]

    def test_listen_and_swap_port_on_steamshine_ports_are_refused(self):
        """目的: listen_port=47990・swap.port=47998（既定の基準 47989 のずらし +1・+9）は SteamShine の口として断る。5353（mDNS）も。
        根拠: 2026-12-19 利用者の依頼（SteamShine と競合しない）。"""
        self.assertTrue(any("listen_port=47990" in p for p in self.problems(listen_port=47990)))
        self.assertTrue(any("swap.port=47998" in p for p in self.problems(swap={"port": 47998})))
        self.assertTrue(any("listen_port=5353" in p for p in self.problems(listen_port=5353)))
        for off in nodeagent.STEAMSHINE_OFFSETS:
            self.assertTrue(self.problems(listen_port=47989 + off), off)

    def test_default_ports_do_not_conflict(self):
        """目的: 既定の口（8791・8792・llama-server の 5800 台）は SteamShine の口と重ならない。
        根拠: 2026-12-19 利用者の依頼（SteamShine と競合しない。既定で動く）。"""
        self.assertEqual(self.problems(listen_port=8791), [])
        reserved = nodeagent.steamshine_ports(str(self.tmp / "none"))
        start = nodeagent.DEFAULTS["swap"]["start_port"]
        self.assertFalse(reserved & set(range(start, start + 64)))

    def test_sunshine_conf_port_shifts_the_reserved_set(self):
        """目的: sunshine.conf に `port = 50000` があれば基準が 50000 になり、50001 は重なる・47990 は重ならない。
        根拠: 2026-12-19 利用者の依頼（SteamShine が口を変えていても競合しない）。"""
        conf = self.tmp / "sunshine.conf"
        conf.write_text("# comment\nport = 50000\nother = 1\n")
        ports = nodeagent.steamshine_ports(str(conf))
        self.assertIn(50001, ports)
        self.assertIn(5353, ports)
        self.assertNotIn(47990, ports)
        self.assertTrue(any("listen_port=50001" in p for p in self.problems(listen_port=50001, steamshine={"conf": str(conf)})))
        self.assertEqual(self.problems(listen_port=47990, steamshine={"conf": str(conf)}), [])

    def test_same_listen_and_swap_port_is_refused(self):
        """目的: listen_port と swap.port が同じなら断る。
        根拠: 2026-12-19 利用者の依頼（口の重なり）。"""
        cfg = make_cfg(self.tmp, listen_port=9000, swap={"port": 9000})
        self.assertTrue(any("同じ" in p for p in nodeagent.validate_config(cfg)))


class InstallCheckPortTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.fakebin = make_fakebin(self.tmp / "fakebin")
        self.log = self.tmp / "fake.log"

    def install(self, *args):
        env = script_env(self.home, self.fakebin, self.log)
        return subprocess.run(["bash", str(AGENT_DIR / "install.sh"), "install", *args], env=env, capture_output=True, text=True, timeout=60)

    def assert_nothing_placed(self):
        self.assertEqual(list(self.home.iterdir()), [], "何も置かない")
        self.assertFalse(self.log.exists() and self.log.read_text().strip())

    def assert_nothing_placed_except_conf(self, conf):
        self.assertEqual({p for p in self.home.rglob("*") if p.is_file()}, {conf})

    def test_install_refuses_steamshine_port(self):
        """目的: `install --port 47990`（設定なし）は SteamShine の口として止まり、HOME に何も置かず systemctl も呼ばない。
        根拠: 2026-12-19 利用者の依頼（SteamShine と競合しない）。"""
        r = self.install("--port", "47990")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("SteamShine", r.stderr)
        self.assert_nothing_placed()

    def test_install_follows_sunshine_conf_port(self):
        """目的: ~/.config/steamshine/sunshine.conf の port = 50000 を読み、50001 で止まる（何も置かない。47990 が重ならないことは validate_config 側の試験で見る）。
        根拠: 2026-12-19 利用者の依頼（SteamShine が口を変えていても競合しない）。"""
        conf = self.home / ".config/steamshine/sunshine.conf"
        conf.parent.mkdir(parents=True)
        conf.write_text("port = 50000\n")
        r = self.install("--port", "50001")
        self.assertTrue(r.returncode != 0 and "SteamShine" in r.stderr)
        self.assert_nothing_placed_except_conf(conf)

    def test_install_refuses_port_in_use(self):
        """目的: 使用中の口（試験で一時に listen した口）へは入れず、止まって何も置かない。
        根拠: 2026-12-19 利用者の依頼（ほかの物の口を奪わない・競合しない）。"""
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen(1)
            port = s.getsockname()[1]
            r = self.install("--port", str(port))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("使っています", r.stderr)
        self.assert_nothing_placed()

    def test_install_refuses_non_numeric_port(self):
        """目的: 数でない --port は止まる。
        根拠: 2026-12-19 利用者の依頼（口の検査）。"""
        r = self.install("--port", "80;id")
        self.assertNotEqual(r.returncode, 0)
        self.assert_nothing_placed()


if __name__ == "__main__":
    unittest.main()
