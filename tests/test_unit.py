"""systemd の unit（install.sh の write_unit）と、unit 名・パスが SteamShine の物と重ならないことの試験。install.sh の本文を文字で読み、
実際に install して作られた unit も読む（HOME は一時・偽の systemctl・loginctl は記録だけ）。

目的: 自己回復の仕組み（Type=notify・WatchdogSec・StartLimit・OnFailure の recover・ExecStartPre の guard.sh・メモリの上限）が unit に入っていること、
  同じ利用者の SteamShine の unit・設定・状態・binary と名前もパスも重ならないこと、linger を既定で有効にしないこと。
根拠: 2026-12-19 利用者の依頼「遠隔の電源・更新・自己回復・ループで前の版へ完全復帰・診断・メモリ軽量・SteamShine と競合しない」。
"""
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from .helpers import AGENT_DIR, make_fakebin, make_root, script_env

INSTALL = (AGENT_DIR / "install.sh").read_text(encoding="utf-8")
# SteamShine（souten-yd/SteamShine）の物
STEAMSHINE_UNITS = {"steamshine.service", "steamshine-web-update.service", "gamescope-session.service"}
STEAMSHINE_PATHS = {".config/steamshine", ".local/share/steamshine", ".local/state/steamshine", ".local/bin/steamshine"}


def _var(name: str) -> str:
    m = re.search(rf'^{name}="([^"]*)"', INSTALL, re.M)
    assert m, name
    return m.group(1)


def _unit_text() -> str:
    m = re.search(r"cat > \"\$UNIT_DIR/\$UNIT\" <<'UNITEOF'\n(.*?)\nUNITEOF", INSTALL, re.S)
    assert m
    return m.group(1)


class UnitContentTests(unittest.TestCase):
    def test_unit_has_self_healing_settings(self):
        """目的: write_unit の本文に Type=notify・WatchdogSec・StartLimitIntervalSec・StartLimitBurst・OnFailure=controldeck-node-recover.service・
          ExecStartPre の guard.sh・MemoryHigh・MemoryMax・Environment=XDG_RUNTIME_DIR=%t・DBUS_SESSION_BUS_ADDRESS がある。
        根拠: 2026-12-19 利用者の依頼（自己回復・ループで前の版へ完全復帰・メモリ軽量）。"""
        u = _unit_text()
        for needle in ("Type=notify", "WatchdogSec=", "StartLimitIntervalSec=", "StartLimitBurst=", "OnFailure=controldeck-node-recover.service",
                       "MemoryHigh=", "MemoryMax=", "Environment=MALLOC_TRIM_THRESHOLD_=1048576", "Environment=XDG_RUNTIME_DIR=%t", "Environment=DBUS_SESSION_BUS_ADDRESS=", "Restart=on-failure"):
            self.assertIn(needle, u)
        self.assertRegex(u, r"ExecStartPre=/bin/bash %h/controldeck-node/guard\.sh pre")
        # モジュール起動（#28）: -I -S -c で current の絶対パスを path に入れて import し、引数は -c の後ろ
        self.assertRegex(u, r"ExecStart=/usr/bin/python3 -I -S -c 'import sys; sys\.path\.insert\(0, \"%h/controldeck-node/current\"\); import nodeagent; sys\.exit\(nodeagent\.main\(\)\)' run --config %h/\.config/controldeck-node/config\.json")
        self.assertIn("guard.sh recover", INSTALL)                      # recover の unit
        self.assertRegex(INSTALL, r"WantedBy=default\.target")
        # ガードの機構: guard.sh の連続（10 分に 3 回）が StartLimit（10 分に 5 回）より先に効く
        self.assertEqual(re.search(r"StartLimitIntervalSec=(\d+)", u).group(1), "600")
        self.assertLess(3, int(re.search(r"StartLimitBurst=(\d+)", u).group(1)))
        # 上限の大小: MemoryHigh < MemoryMax
        hi = int(re.search(r"MemoryHigh=(\d+)M", u).group(1))
        mx = int(re.search(r"MemoryMax=(\d+)M", u).group(1))
        self.assertLess(hi, mx)

    def test_unit_restart_mode_direct_and_prevent_exit_2(self):
        """目的: unit の [Service] に RestartMode=direct（自動の再起動の途中で OnFailure を動かさない）と RestartPreventExitStatus=2（設定の誤りは繰り返さない）がある。
          OnFailure は [Unit] に残る（StartLimit に達したときの recover）。
        根拠: 2026-12-19 実機（systemd 261）: 失敗のたびに recover が動いた。設定の誤り（exit 2）を 5 秒ごとに再起動していた。"""
        u = _unit_text()
        service = u.split("[Service]", 1)[1].split("[Install]", 1)[0]
        self.assertRegex(service, r"(?m)^RestartMode=direct$")
        self.assertRegex(service, r"(?m)^RestartPreventExitStatus=2$")
        self.assertRegex(u.split("[Service]", 1)[0], r"(?m)^OnFailure=controldeck-node-recover\.service$")

    def test_watchdog_longer_than_ping_gap(self):
        """目的: WatchdogSec が、代理の ping の間隔（WATCHDOG_USEC の 1/3）と輪・見張りの固まりの許容（20 秒）より十分長い。
        根拠: 2026-12-19 利用者の依頼（自己回復。ping が遅れて誤って止められない）。"""
        wd = int(re.search(r"WatchdogSec=(\d+)", _unit_text()).group(1))
        self.assertGreaterEqual(wd, 30)

    def test_names_and_paths_do_not_overlap_steamshine(self):
        """目的: unit 名（controldeck-node.service・-recover）・パス（~/controldeck-node・~/.config/controldeck-node・~/.local/share/controldeck-node）が
          SteamShine の物（steamshine.service・steamshine-web-update.service・gamescope-session.service・~/.config/steamshine・~/.local/share/steamshine・
          ~/.local/state/steamshine・~/.local/bin/steamshine）と重ならず、片方がもう片方の下にもならない。
        根拠: 2026-12-19 利用者の依頼（SteamShine と競合しない）。"""
        self.assertEqual(_var("UNIT"), "controldeck-node.service")
        self.assertEqual(_var("RECOVER_UNIT"), "controldeck-node-recover.service")
        units = {_var("UNIT"), _var("RECOVER_UNIT")}
        self.assertFalse(units & STEAMSHINE_UNITS)
        mine = {_var("APP"), _var("CONF_DIR"), _var("STATE")}
        self.assertEqual({m.replace("$HOME/", "") for m in mine}, {"controldeck-node", ".config/controldeck-node", ".local/share/controldeck-node"})
        mine = {m.replace("$HOME/", "") for m in mine}
        for a in mine:
            for b in STEAMSHINE_PATHS:
                self.assertFalse(a == b or a.startswith(b + "/") or b.startswith(a + "/"), (a, b))
        # SteamShine の物を書く・消す・止める操作が install.sh に無い（読むだけ: 設定の port・Web 更新の状態・steamshine.service の有無）
        for forbidden in ("rm -rf \"$HOME/.config/steamshine", "rm -rf \"$HOME/.local/share/steamshine", "systemctl --user stop steamshine",
                          "systemctl --user disable steamshine", "systemctl --user restart steamshine"):
            self.assertNotIn(forbidden, INSTALL)

    def test_guard_default_paths_match_install(self):
        """目的: guard.sh の既定の置き場所が install.sh の置き場所と同じ（ずれると戻しが空振りする）。unit 名も同じ。
        根拠: 2026-12-19 利用者の依頼（ループで前の版へ完全復帰）。"""
        g = (AGENT_DIR / "guard.sh").read_text(encoding="utf-8")
        self.assertIn('$HOME/controldeck-node}', g)
        self.assertIn('$HOME/.local/share/controldeck-node}', g)
        self.assertIn('$HOME/.config/controldeck-node/config.json}', g)
        self.assertIn(f'UNIT="{_var("UNIT")}"', g)


class InstalledUnitTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.home = self.tmp / "home"
        self.log = self.tmp / "fake.log"
        self.fakebin = make_fakebin(self.tmp / "fakebin")
        conf = self.home / ".config/controldeck-node/config.json"
        conf.parent.mkdir(parents=True)
        conf.write_text(json.dumps({"api_key_sha256": "x", "tls": "off", "listen_host": "127.0.0.1", "listen_port": 0}))
        self.root = make_root(self.tmp / "src", "0.1.0")

    def install(self, *args):
        env = script_env(self.home, self.fakebin, self.log)
        return subprocess.run(["bash", str(self.root / "install.sh"), "install", *args], env=env, capture_output=True, text=True, timeout=60)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_installed_unit_matches_template_and_enabled_by_systemctl(self):
        """目的: install した unit が write_unit の本文と同じで、systemctl --user daemon-reload・enable controldeck-node.service だけを呼ぶ（steamshine の unit に触れない）。
        根拠: 2026-12-19 利用者の依頼（自己回復の unit・SteamShine と競合しない）。"""
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        text = (self.home / ".config/systemd/user/controldeck-node.service").read_text()
        self.assertEqual(text.strip(), _unit_text().strip())
        calls = self.calls()
        self.assertIn("systemctl --user enable controldeck-node.service", calls)
        self.assertFalse([c for c in calls if "steamshine" in c or "gamescope" in c])

    def test_linger_not_enabled_by_default(self):
        """目的: --linger が無ければ loginctl enable-linger を呼ばない（ログイン前に SteamShine など同じ利用者の unit が起きてしまうため）。
        根拠: 2026-12-19 利用者の依頼（SteamShine と競合しない）。"""
        self.install()
        self.assertFalse([c for c in self.calls() if c.startswith("loginctl")])

    def test_linger_only_with_flag_and_never_with_steamshine(self):
        """目的: --linger のときだけ enable-linger を呼ぶ。~/.config/systemd/user/steamshine.service があるときは --linger でも有効にしない。
        根拠: 2026-12-19 利用者の依頼（SteamShine は linger を使わない決まり）。"""
        self.install("--linger")
        self.assertTrue([c for c in self.calls() if c.startswith("loginctl enable-linger")])
        self.log.write_text("")
        unit_dir = self.home / ".config/systemd/user"
        (unit_dir / "steamshine.service").write_text("[Service]\nExecStart=/bin/true\n")
        r = self.install("--linger")
        self.assertIn("lingering を有効にしません", r.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("loginctl")])
        self.assertEqual((unit_dir / "steamshine.service").read_text(), "[Service]\nExecStart=/bin/true\n")   # SteamShine の unit は触らない


if __name__ == "__main__":
    unittest.main()
