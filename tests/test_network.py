"""ペアの応答の network（登録に要る情報の自動収集。0.5.0）の試験。偽の /sys・偽の ip・ethtool・busctl を使い、本物の機械の情報・電源へ触れない。

目的: 物理の NIC ごとの mac・ipv4・broadcast・carrier・wired・speed、tailscale の住所、WoL の見込み（wakeup と ethtool）、起こすのに使う NIC の推し
  （有線でつながっている → 有線 → Wi-Fi）と使えないときの理由の符号、電源の可否が、有線・Wi-Fi・wakeup の有無の組み合わせで正しく出ること。
  /pair の成功の応答にだけ付き、/pair/info には出ないこと。集められなくても鍵の発行は成功すること。
根拠: 2026-12-19 利用者の依頼「機械を追加で、機械を選びピンコードを入れるだけで必要な情報（Wake-on-LAN の MAC など）が全部自動で入るように」。
  実機（Steam Deck）は wlan0（iwlwifi）でつながり、有線 eno1（r8169）は未接続・どちらも wakeup=disabled。
"""
import tempfile
import types
import unittest
from pathlib import Path

import agentops

IP_OUT = """2: eno1    inet 192.168.68.50/24 brd 192.168.68.255 scope global eno1
3: wlan0    inet 192.168.68.60/24 brd 192.168.68.255 scope global wlan0
5: tailscale0    inet 100.64.0.5/32 scope global tailscale0
"""


def make_sys(root: Path, nics: dict, mem_sleep="s2idle [deep]"):
    """nics: name -> {mac, carrier, wireless, speed, wakeup, virtual}。"""
    net = root / "class" / "net"
    for n, d in nics.items():
        b = net / n
        b.mkdir(parents=True)
        (b / "address").write_text(d.get("mac", "aa:bb:cc:dd:ee:00") + "\n")
        if not d.get("virtual"):
            (b / "device" / "power").mkdir(parents=True)
            if d.get("wakeup"):
                (b / "device" / "power" / "wakeup").write_text(d["wakeup"] + "\n")
        if "carrier" in d:
            (b / "carrier").write_text("1\n" if d["carrier"] else "0\n")
        if d.get("wireless"):
            (b / "wireless").mkdir()
        if "speed" in d:
            (b / "speed").write_text(str(d["speed"]) + "\n")
    (root / "power").mkdir()
    (root / "power" / "mem_sleep").write_text(mem_sleep + "\n")


def runner_of(ethtool=None, ip=IP_OUT, login1="yes"):
    def run(cmd, timeout=3):
        if cmd[0] == "ip":
            return types.SimpleNamespace(stdout=ip, returncode=0)
        if cmd[0] == "ethtool":
            if ethtool is None or cmd[1] not in ethtool:
                raise FileNotFoundError("ethtool")
            return types.SimpleNamespace(stdout=ethtool[cmd[1]], returncode=0)
        if cmd[0] == "busctl":
            v = login1[cmd[-1]] if isinstance(login1, dict) else login1
            return types.SimpleNamespace(stdout=f's "{v}"\n', returncode=0)
        raise AssertionError(cmd)
    return run


def eth(supports="pumbg", wake_on="g"):
    return f"Settings for x:\n\tSupports Wake-on: {supports}\n\tWake-on: {wake_on}\n"


class CollectTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)

    def collect(self, nics, **kw):
        make_sys(self.root, nics, kw.pop("mem_sleep", "s2idle [deep]"))
        return agentops.collect_network(str(self.root), runner_of(**kw))

    def test_wired_connected_with_wol_is_preferred(self):
        """目的: 有線でつながり wakeup が enabled・ethtool の Wake-on に g があれば、その NIC が推しで、mac・broadcast が入り wake_issue は null。
          仮想の NIC・lo は数えず、tailscale0 の住所は tailscale_ipv4 に出る。電源の可否と眠りの種類が出る。
        根拠: 利用者の依頼（機械を追加で MAC などが自動で入る）。"""
        n = self.collect({"lo": {"virtual": True}, "docker0": {"virtual": True}, "tailscale0": {"virtual": True},
                          "eno1": {"mac": "AA:BB:CC:DD:EE:01", "carrier": True, "speed": 1000, "wakeup": "enabled"},
                          "wlan0": {"mac": "aa:bb:cc:dd:ee:02", "carrier": True, "wireless": True, "wakeup": "disabled"}},
                         ethtool={"eno1": eth()})
        self.assertEqual([i["name"] for i in n["interfaces"]], ["eno1", "wlan0"])
        e = n["interfaces"][0]
        self.assertEqual((e["mac"], e["ipv4"], e["broadcast"], e["carrier"], e["wired"], e["speed"]),
                         ("aa:bb:cc:dd:ee:01", "192.168.68.50/24", "192.168.68.255", True, True, 1000))
        self.assertEqual(n["interfaces"][1]["wired"], False)
        self.assertEqual(n["tailscale_ipv4"], "100.64.0.5")
        self.assertEqual(n["wol"]["eno1"], {"wakeup": "enabled", "supports_wake_on": "pumbg", "wake_on": "g", "magic": "enabled"})
        self.assertEqual(n["preferred_wake"], {"interface": "eno1", "mac": "aa:bb:cc:dd:ee:01", "broadcast": "192.168.68.255", "wired": True, "carrier": True})
        self.assertIsNone(n["wake_issue"])
        self.assertEqual(n["power"], {"can_suspend": "yes", "can_poweroff": "yes", "can_reboot": "yes", "sleep_type": "deep"})

    def test_steam_deck_state_wired_unplugged_wifi_connected(self):
        """目的: 実機の今の状況（有線 eno1 は未接続・wlan0 でつながり・どちらも wakeup=disabled・ethtool は無い）では、推しは null で理由は no_carrier。
          mac は interfaces に残る。Wi-Fi の wol は unknown。
        根拠: 利用者の依頼に添えられた実機の状況（2026-12-19）。"""
        n = self.collect({"eno1": {"mac": "aa:bb:cc:dd:ee:01", "carrier": False, "wakeup": "disabled"},
                          "wlan0": {"mac": "aa:bb:cc:dd:ee:02", "carrier": True, "wireless": True, "wakeup": "disabled"}})
        self.assertIsNone(n["preferred_wake"])
        self.assertEqual(n["wake_issue"], "no_carrier")
        self.assertEqual(n["interfaces"][0]["mac"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(n["wol"]["eno1"]["magic"], "unknown")
        self.assertEqual(n["wol"]["wlan0"]["wakeup"], "disabled")
        self.assertIsNone(n["tailscale_ipv4"])

    def test_issue_codes_for_combinations(self):
        """目的: wifi_only（Wi-Fi しか無い）・wakeup_disabled（有線でつながるが wakeup か Wake-on が切）・wol_unsupported（g を支えない）・
          unknown（wakeup も ethtool も分からない）・no_nic（NIC が無い）。ethtool が無くても wakeup=enabled なら推しは出る。有線が 2 つなら carrier のある方。
        根拠: 利用者の依頼（使えそうにないときは null と理由の符号）。"""
        wl = {"wlan0": {"mac": "aa:bb:cc:dd:ee:02", "carrier": True, "wireless": True, "wakeup": "enabled"}}
        n = self.collect(wl)
        self.assertEqual(n["wake_issue"], "wifi_only")
        self.assertIsNone(n["preferred_wake"])
        for sub, nics, et, issue in (
            ("a", {"eno1": {"carrier": True, "wakeup": "disabled"}}, {"eno1": eth()}, "wakeup_disabled"),
            ("b", {"eno1": {"carrier": True, "wakeup": "enabled"}}, {"eno1": eth(wake_on="d")}, "wakeup_disabled"),
            ("c", {"eno1": {"carrier": True, "wakeup": "enabled"}}, {"eno1": eth(supports="d", wake_on="d")}, "wol_unsupported"),
            ("d", {"eno1": {"carrier": True}}, None, "unknown"),
            ("e", {"eno1": {"carrier": True, "wakeup": "enabled"}}, None, None),
            ("f", {}, None, "no_nic"),
        ):
            d = self.root / sub
            d.mkdir()
            make_sys(d, nics)
            n = agentops.collect_network(str(d), runner_of(ethtool=et))
            self.assertEqual(n["wake_issue"], issue, sub)
            self.assertEqual(n["preferred_wake"] is None, issue is not None, sub)
        d = self.root / "g"
        d.mkdir()
        make_sys(d, {"eno1": {"mac": "aa:bb:cc:dd:ee:01", "carrier": False, "wakeup": "enabled"},
                     "enp2s0": {"mac": "aa:bb:cc:dd:ee:03", "carrier": True, "wakeup": "enabled"}})
        n = agentops.collect_network(str(d), runner_of(ip=""))
        self.assertEqual(n["preferred_wake"]["interface"], "enp2s0")
        self.assertIsNone(n["preferred_wake"]["broadcast"])          # ip が読めなければ null

    def test_login1_unreadable_and_sleep_type(self):
        """目的: logind に聞けない（busctl が無い）ときは unknown、challenge はそのまま。mem_sleep が無ければ sleep_type は null。
        根拠: 利用者の依頼（読めなければ unknown）。"""
        make_sys(self.root, {"eno1": {"carrier": True}})
        (self.root / "power" / "mem_sleep").unlink()

        def run(cmd, timeout=3):
            if cmd[0] == "busctl" and cmd[-1] == "CanSuspend":
                return types.SimpleNamespace(stdout='s "challenge"\n', returncode=0)
            raise FileNotFoundError(cmd[0])
        p = agentops.collect_network(str(self.root), run)["power"]
        self.assertEqual(p, {"can_suspend": "challenge", "can_poweroff": "unknown", "can_reboot": "unknown", "sleep_type": None})

    def test_op_netinfo_is_read_only_shape(self):
        """目的: agentops の netinfo 操作が 200 とこの形を返す（芯が /pair の応答へ足す物）。
        根拠: 利用者の依頼。"""
        make_sys(self.root, {"eno1": {"carrier": True}})
        agentops_sys = agentops.collect_network
        res = agentops.out(200, agentops_sys(str(self.root), runner_of()))
        self.assertEqual(res["code"], 200)
        self.assertEqual(set(res["body"]), {"interfaces", "tailscale_ipv4", "wol", "preferred_wake", "wake_issue", "power"})


if __name__ == "__main__":
    unittest.main()
