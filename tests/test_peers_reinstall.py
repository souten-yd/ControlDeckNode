"""0.2.2 の試験: 戻した直後の入れ直し・bad-versions・starts.log の記録の版（guard.sh / install.sh）、接続元の制限 allowed_peers、
複数の待ち受け住所と FREEBIND、既存の設定への --host / --allow の反映。

目的: (1) 手で入れ直した版が、残っている古い crash の記録ですぐ戻されない (2) 手で入れた版は bad-versions から外れ、遠隔の更新は悪い版を断ったまま
  (3) 戻した後の start は戻した後の版で記録される (4) 許していない接続元は握手の前に閉じ、拒否の監査は同じ IP で 1 分に 1 行 (5) 住所が無くても落ちず待ち受ける。
根拠: 2026-12-19 実機（Steam Deck・systemd 261）の段 2・段 3 の結果（利用者・司令塔の依頼）。docs/ISSUES.md の 14〜16。
"""
import json
import os
import socket
import subprocess
import time
import unittest
from unittest import mock

import nodeagent

from .helpers import AGENT_DIR, make_cfg, make_root, read_jsonl, script_env
from .test_guard import GuardBase, NOW
from .test_install import ApplyBase


class ReinstallGuardTests(GuardBase):
    def test_reinstall_mark_ignores_older_crashes(self):
        """目的: installed.log の印より前の crash は数えない。ループで戻した後に同じ版を入れ直しても、残っている crash 3 件ですぐ戻されない。
        根拠: 2026-12-19 実機の段 2（戻った直後の入れ直しがまた戻される）。"""
        self.setup_loop(crashes=(100, 200, 300), marker=False)
        (self.state / "installed.log").write_text(f"{NOW - 50} 2.0.0\n")
        r = self.guard("pre")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.link("current"), "releases/2.0.0")
        self.assertFalse((self.state / "bad-versions").exists())

    def test_crashes_after_mark_still_count(self):
        """目的: 印より後の crash は数えるので、入れ直した版が本当に落ち続ければ戻す。根拠: 同上（印は古い記録だけを無視する）。"""
        self.setup_loop(crashes=(100, 20, 10), marker=False)
        (self.state / "installed.log").write_text(f"{NOW - 150} 2.0.0\n")
        self.guard("pre")
        self.assertEqual(self.link("current"), "releases/1.0.0")

    def test_start_recorded_with_rolled_back_version(self):
        """目的: 戻したときの starts.log の最後の start は戻した後の版（1.0.0）。根拠: 2026-12-19 実機の段 2（戻す前の版で記録されていた）。"""
        self.setup_loop()
        self.guard("pre")
        last = (self.state / "starts.log").read_text().splitlines()[-1]
        self.assertTrue(last.endswith(" start 1.0.0"), last)


class ReinstallInstallTests(ApplyBase):
    def test_manual_install_clears_bad_version_and_marks(self):
        """目的: 手で入れた版は bad-versions から外れ（出力と出来事 bad_version_cleared）、installed.log に印が付く。他の版の行は残る。
        根拠: 2026-12-19 実機の段 2（bad-versions の消し方が分からない）。"""
        self.install_old("0.1.0")
        (self.state / "bad-versions").write_text("0.2.0\n0.9.0\n")
        root = make_root(self.tmp / "new", "0.2.0")
        r = self.sh(root / "install.sh", "install")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("bad-versions から外しました", r.stdout)
        self.assertEqual((self.state / "bad-versions").read_text().split(), ["0.9.0"])
        self.assertTrue(any(e["kind"] == "bad_version_cleared" and e["version"] == "0.2.0" for e in read_jsonl(self.state / "events.jsonl")))
        self.assertIn(" 0.2.0", (self.state / "installed.log").read_text())
        st = self.sh(AGENT_DIR / "install.sh", "status")
        self.assertIn("0.9.0", st.stdout)

    def test_apply_does_not_clear_bad_versions(self):
        """目的: 遠隔の更新（apply）は bad-versions を外さない（外すのは手で入れたときだけ。断りは agentops の bad_version が担う）。
        根拠: 2026-12-19 依頼（遠隔の更新では悪い版を断る今の動きを保つ）。"""
        self.install_old("0.1.0")
        (self.state / "bad-versions").write_text("0.2.0\n")
        tar, ver = self.dev_package("0.2.0-dev")
        (self.state / "bad-versions").write_text("0.2.0-dev\n")
        dest = self.to_incoming(tar)
        self.sh(self.app / "current/install.sh", "apply", str(dest), "--dev", CONTROLDECK_NODE_DEV_UPDATE="1", CONTROLDECK_NODE_APPLY_WAIT="1")
        self.assertIn("0.2.0-dev", (self.state / "bad-versions").read_text().split())

    def test_install_host_and_allow_new_config(self):
        """目的: 新しい設定へ --host を複数・--allow を複数書ける（host 1 つは文字列のまま）。根拠: 2026-12-19 段 3（Tailscale の住所だけで待ち受け）。"""
        (self.home / ".config/controldeck-node/config.json").unlink()
        root = make_root(self.tmp / "new", "0.2.0")
        r = self.sh(root / "install.sh", "install", "--host", "127.0.0.1", "--host", "100.126.135.93", "--allow", "100.82.8.44/32",
                    "--port", "18791", "--tls", "off")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        cfg = json.loads((self.home / ".config/controldeck-node/config.json").read_text())
        self.assertEqual(cfg["listen_host"], ["127.0.0.1", "100.126.135.93"])
        self.assertEqual(cfg["allowed_peers"], ["100.82.8.44/32"])

    def test_install_overrides_only_given_items_with_backup(self):
        """目的: 既存の設定は --host / --allow を明示した項目だけ上書きし、控え config.json.bak-* を作り、前後を出力する。ほかの項目（鍵）は触らない。明示なしは何も変えない。
        根拠: 2026-12-19 段 3（既存の設定への反映）。"""
        conf = self.home / ".config/controldeck-node/config.json"
        root = make_root(self.tmp / "new", "0.2.0")
        r0 = self.sh(root / "install.sh", "install")
        self.assertEqual(r0.returncode, 0, r0.stdout + r0.stderr)
        self.assertEqual(list(conf.parent.glob("config.json.bak-*")), [])
        r = self.sh(root / "install.sh", "install", "--host", "100.126.135.93", "--allow", "100.82.8.44/32")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("listen_host", r.stdout)
        self.assertIn("allowed_peers", r.stdout)
        cfg = json.loads(conf.read_text())
        self.assertEqual((cfg["listen_host"], cfg["allowed_peers"], cfg["api_key_sha256"]), ("100.126.135.93", ["100.82.8.44/32"], "x"))
        baks = list(conf.parent.glob("config.json.bak-*"))
        self.assertEqual(len(baks), 1)
        self.assertEqual(json.loads(baks[0].read_text())["listen_host"], "127.0.0.1")

    def test_install_rejects_bad_allow(self):
        """目的: CIDR でない --allow は入れる前に断る。根拠: 設定の誤り（exit 2）で起動しなくなるのを防ぐ。"""
        root = make_root(self.tmp / "new", "0.2.0")
        r = self.sh(root / "install.sh", "install", "--allow", "not-a-cidr")
        self.assertNotEqual(r.returncode, 0)


class PeerTests(unittest.TestCase):
    NETS = ["192.168.68.200/32", "100.64.0.0/10", "fd7a:115c:a1e0::/48"]

    def allowed(self, host, nets=None):
        return nodeagent.peer_allowed(host, nodeagent.parse_peers(self.NETS if nets is None else nets))

    def test_allow_and_deny(self):
        """目的: CIDR に入る接続元は許し、入らない・読めない IP は断る。IPv6 も。根拠: 2026-12-19 段 3（接続元の制限）。"""
        for h in ("192.168.68.200", "100.82.8.44", "100.126.135.93", "fd7a:115c:a1e0::1"):
            self.assertTrue(self.allowed(h), h)
        for h in ("192.168.68.201", "8.8.8.8", "100.128.0.1", "fd00::1", "garbage", ""):
            self.assertFalse(self.allowed(h), h)

    def test_empty_allows_all_and_loopback_always(self):
        """目的: 空は絞らない（後方互換）。loopback は一覧に無くても常に許す。根拠: 同上。"""
        self.assertTrue(self.allowed("203.0.113.9", []))
        for h in ("127.0.0.1", "127.0.0.2", "::1", "::ffff:127.0.0.1"):
            self.assertTrue(self.allowed(h), h)

    def test_ipv4_mapped_ipv6(self):
        """目的: ::ffff:a.b.c.d は IPv4 として照らす（許す CIDR なら許し、そうでなければ断る）。根拠: IPv6 のソケットが IPv4 を写像で見せる。"""
        self.assertTrue(self.allowed("::ffff:192.168.68.200"))
        self.assertFalse(self.allowed("::ffff:192.168.68.1"))

    def test_bad_cidr_is_a_config_problem(self):
        """目的: 形の悪い allowed_peers は validate_config の問題（exit 2）。根拠: 黙って全部許す・全部断るのを避ける。"""
        cfg = make_cfg_plain({"allowed_peers": ["nope"]})
        self.assertTrue(any("allowed_peers" in p for p in nodeagent.validate_config(cfg)))
        self.assertFalse(any("allowed_peers" in p for p in nodeagent.validate_config(make_cfg_plain({"allowed_peers": ["10.0.0.0/8"]}))))


def make_cfg_plain(over):
    import copy
    base = {"api_key_sha256": "x", "tls": "off", "listen_host": "127.0.0.1"}
    return nodeagent.deep_merge(copy.deepcopy(nodeagent.DEFAULTS), {**base, **over})


class FakeListener:
    def __init__(self, peers):
        self.peers = list(peers)

    def accept(self):
        if not self.peers:
            raise BlockingIOError
        a, b = socket.socketpair()
        self.keep = b
        return a, (self.peers.pop(0), 5555)


class RejectTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.cfg = make_cfg_plain({"allowed_peers": ["100.82.8.44/32"], "state_dir": td.name})
        self.sup = mock.MagicMock()
        self.srv = nodeagent.AgentServer(self.cfg, self.sup, [])
        self.addCleanup(self.srv.sel.close)
        self.state = Path(td.name)

    def test_rejected_before_handshake_and_audit_throttled(self):
        """目的: 許さない接続元は accept の直後（握手の前）に閉じ、数え、同じ IP の監査は 1 分に 1 行。許す接続元は接続として残る。
        根拠: 2026-12-19 段 3（LAN 公開の前の接続元の制限・ログを溢れさせない）。"""
        self.srv._accept(FakeListener(["203.0.113.5", "203.0.113.5", "203.0.113.6", "100.82.8.44"]))
        self.assertEqual(self.srv.peer_rejects, 3)
        self.assertEqual(len(self.srv.conns), 1)
        rows = [a for a in read_jsonl(self.state / "audit.jsonl") if a["op"] == "connect"]
        self.assertEqual(sorted(a["peer"] for a in rows), ["203.0.113.5", "203.0.113.6"])
        self.assertTrue(all(a["result"] == "denied" for a in rows))
        with mock.patch("nodeagent.time.monotonic", return_value=time.monotonic() + 61):
            self.srv._accept(FakeListener(["203.0.113.5"]))
        self.assertEqual(len([a for a in read_jsonl(self.state / "audit.jsonl") if a["op"] == "connect"]), 3)

    def test_empty_allowed_peers_accepts_everyone(self):
        """目的: 既定（空）は今までどおり誰でも受け、拒否の数は 0。根拠: 後方互換。"""
        self.srv.peer_nets = []
        self.srv._accept(FakeListener(["203.0.113.5"]))
        self.assertEqual((self.srv.peer_rejects, len(self.srv.conns)), (0, 1))


def freebind_ok() -> bool:
    s = socket.socket()
    try:
        s.setsockopt(socket.IPPROTO_IP, 15, 1)
        s.bind(("100.126.135.93", 0))
        return True
    except OSError:
        return False
    finally:
        s.close()


class ListenTests(unittest.TestCase):
    def test_hosts_normalized_and_tls_off_rule(self):
        """目的: listen_host は文字列でも並びでも受け、TLS off は全部 loopback か trusted_tunnel のときだけ。根拠: 2026-12-19 段 3（複数の住所）。"""
        self.assertEqual(nodeagent.listen_hosts({"listen_host": "127.0.0.1"}), ["127.0.0.1"])
        self.assertEqual(nodeagent.listen_hosts({"listen_host": ["127.0.0.1", "100.1.1.1", "127.0.0.1"]}), ["127.0.0.1", "100.1.1.1"])
        both = make_cfg_plain({"listen_host": ["127.0.0.1", "100.126.135.93"]})
        self.assertTrue(any("TLS" in p for p in nodeagent.validate_config(both)))
        self.assertFalse(any("TLS" in p for p in nodeagent.validate_config({**both, "trusted_tunnel": True})))
        self.assertFalse(any("TLS" in p for p in nodeagent.validate_config(make_cfg_plain({"listen_host": ["127.0.0.1", "::1"]}))))

    @unittest.skipUnless(freebind_ok(), "この環境は IP_FREEBIND で存在しない住所へ bind できない")
    def test_freebind_listens_on_absent_address(self):
        """目的: 機械に無い住所（100.126.135.93）へも FREEBIND で bind でき、落ちない。根拠: 2026-12-19 段 3（ログイン時に Tailscale の住所がまだ無い）。"""
        s = nodeagent.open_listener("100.126.135.93", 0)
        self.addCleanup(s.close)
        self.assertEqual(s.getsockname()[0], "100.126.135.93")

    def test_unbindable_address_is_pending_not_fatal(self):
        """目的: bind できない住所があっても build_server は落ちず、ほかの住所で待ち受け、pending に理由を残し、/diag の warnings に出る。
          住所が使えるようになれば（再試行で）待ち受けに加わる。全部 bind できなくても芯は落ちない。
        根拠: 2026-12-19 段 3（bind の失敗で落ちると StartLimit・guard の 3 回に数えられる）。"""
        real = nodeagent.open_listener

        def fake(host, port):
            if host == "192.0.2.77":
                raise OSError(99, "Cannot assign requested address")
            return real(host, port)

        import tempfile
        with tempfile.TemporaryDirectory() as td, mock.patch("nodeagent.open_listener", fake):
            cfg = make_cfg_plain({"listen_host": ["127.0.0.1", "192.0.2.77"], "listen_port": 0, "state_dir": td})
            srv = nodeagent.build_server(cfg, mock.MagicMock())
            self.addCleanup(srv.sel.close)
            self.assertEqual(len(srv.lsocks), 1)
            self.assertEqual(list(srv.listen_pending), ["192.0.2.77"])
            self.assertEqual(srv.listen_pending["192.0.2.77"], "EADDRNOTAVAIL")
            import agentops
            with mock.patch.dict(os.environ, {"HOME": td, "PATH": td}):
                body = agentops.op_diag({"config": _write(td, cfg), "state_dir": td, "listen_pending": srv.listen_pending,
                                         "allowed_peers": ["100.82.8.44/32"], "peer_rejects": 2})
            body = body.get("body", body) if isinstance(body, dict) else body
            text = json.dumps(body, ensure_ascii=False)
            self.assertIn("192.0.2.77", text)
            self.assertIn("100.82.8.44/32", text)
            srv._retry_at = 0
            srv._retry_listen()                      # まだ使えない: 落ちず pending のまま
            self.assertEqual(len(srv.lsocks), 1)
            nodeagent_open = real
            with mock.patch("nodeagent.open_listener", lambda h, p: nodeagent_open("127.0.0.1", 0)):
                srv._retry_at = 0
                srv._retry_listen()
            self.assertEqual((len(srv.lsocks), srv.listen_pending), (2, {}))
            allbad = make_cfg_plain({"listen_host": ["192.0.2.77"], "listen_port": 0, "state_dir": td})
            srv2 = nodeagent.build_server(allbad, mock.MagicMock())
            self.addCleanup(srv2.sel.close)
            self.assertEqual((srv2.lsocks, list(srv2.listen_pending)), ([], ["192.0.2.77"]))

    def test_core_loop_runs_with_no_listener(self):
        """目的: 待ち受けが 1 つも無くても輪は回り（READY・watchdog の前提）、止められる。根拠: 全部の住所が bind できなくても芯は落とさない（2026-12-19 段 3）。"""
        import threading
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg_plain({"state_dir": td})
            sup = mock.MagicMock()
            srv = nodeagent.AgentServer(cfg, sup, [], None, {"192.0.2.77": "EADDRNOTAVAIL"})
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            time.sleep(0.8)
            self.assertTrue(t.is_alive())
            self.assertGreater(sup.loop_beat, 0)
            srv.shutdown()
            t.join(5)
            self.assertFalse(t.is_alive())


def _write(td, cfg):
    p = os.path.join(td, "c.json")
    json.dump({k: v for k, v in cfg.items() if not k.startswith("_")}, open(p, "w"))
    return p


if __name__ == "__main__":
    unittest.main()
