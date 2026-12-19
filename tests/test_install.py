"""install.sh の install / apply（代理が受け取った更新を代理の外で入れ、新しい版が起きなければ前の版へ戻す）の試験。
HOME は一時、PATH の先頭は偽の systemctl・systemd-run・loginctl・journalctl（呼ばれた引数を記録するだけ）。package.py の開発用パッケージ（署名なし）を使う。

目的: 更新が「新しい版が起きた（agent.json の version・pid・時刻）」で成功とされ、起きなければ前の版へ戻ること。署名なしの更新と incoming の外のパッケージを断ること。
根拠: 2026-12-19 利用者の依頼「遠隔の電源・更新・自己回復・ループで前の版へ完全復帰…」（更新の成功・失敗時の戻し）。
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from .helpers import load_package_module, make_fakebin, make_root, read_jsonl, script_env

PKG = load_package_module()


class ApplyBase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.home = self.tmp / "home"
        self.app = self.home / "controldeck-node"
        self.state = self.home / ".local/share/controldeck-node"
        self.log = self.tmp / "fake.log"
        self.fakebin = make_fakebin(self.tmp / "fakebin")
        conf = self.home / ".config/controldeck-node/config.json"   # 設定があれば install は口を調べず・鍵も作らない
        conf.parent.mkdir(parents=True)
        conf.write_text(json.dumps({"api_key_sha256": "x", "tls": "off", "listen_host": "127.0.0.1", "listen_port": 0}))

    def env(self, **extra):
        return script_env(self.home, self.fakebin, self.log, **extra)

    def sh(self, script: Path, *args, **env):
        return subprocess.run(["bash", str(script), *args], env=self.env(**env), capture_output=True, text=True, timeout=60)

    def install_old(self, version="0.1.0") -> Path:
        root = make_root(self.tmp / "old", version)
        r = self.sh(root / "install.sh", "install")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return root

    def dev_package(self, version="0.2.0") -> tuple[Path, str]:
        root = make_root(self.tmp / "new", version)
        res = PKG.package(root, self.tmp / "dist", dev=True)
        return Path(res["tar"]), res["version"]

    def to_incoming(self, tar: Path) -> Path:
        d = self.state / "incoming" / "x"
        d.mkdir(parents=True, exist_ok=True)
        dest = d / tar.name
        dest.write_bytes(tar.read_bytes())
        return dest

    def link(self, name):
        p = self.app / name
        return os.readlink(p) if p.is_symlink() else None

    def update_json(self):
        return json.loads((self.state / "update.json").read_text())


class InstallApplyTests(ApplyBase):
    def test_install_places_release_guard_and_units(self):
        """目的: install が版のフォルダ・current・guard.sh（版の外）・unit を HOME の下だけに置く（OS の領域・SteamShine の物は触らない）。
        根拠: 2026-12-19 利用者の依頼（ループで前の版へ完全復帰: guard.sh は版の外）・（SteamShine と競合しない）。"""
        self.install_old()
        self.assertEqual(self.link("current"), "releases/0.1.0")
        self.assertEqual((self.app / "current/VERSION").read_text().strip(), "0.1.0")
        self.assertTrue(os.access(self.app / "guard.sh", os.X_OK))
        units = {p.name for p in (self.home / ".config/systemd/user").iterdir()}
        self.assertEqual(units, {"controldeck-node.service", "controldeck-node-recover.service", "controldeck-node-ui.service", "controldeck-node-ui.socket"})
        self.assertFalse(any("steamshine" in str(p) for p in self.home.rglob("*") if "controldeck" not in str(p) and p.is_file()))

    def test_apply_succeeds_when_new_version_starts(self):
        """目的: 偽の systemctl が restart のとき {version: 新しい版・pid: 生きている pid・started: 今} の agent.json を書く → 成功。
          current が新しい版・previous が元・update.json の event=update_ok・incoming が片付く。
        根拠: 2026-12-19 利用者の依頼（遠隔の更新。新しい版が起きたことを見て成功とする）。"""
        old = self.install_old()
        tar, ver = self.dev_package()
        pkg = self.to_incoming(tar)
        r = self.sh(self.app / "current/install.sh", "apply", str(pkg), "--dev", CONTROLDECK_NODE_DEV_UPDATE=1, CONTROLDECK_NODE_APPLY_WAIT=5,
                    FAKE_WRITE_AGENT_JSON=1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.link("current"), f"releases/{ver}")
        self.assertEqual(self.link("previous"), "releases/0.1.0")
        rec = self.update_json()
        self.assertTrue(rec["event"] == "update_ok" and rec["version"] == ver and rec["from"] == "0.1.0")
        self.assertIn("systemctl --user restart controldeck-node.service", self.log.read_text())
        self.assertFalse(pkg.parent.exists())
        self.assertTrue((self.app / "releases/0.1.0").is_dir())   # 戻り先を残す
        _ = old

    def test_apply_rolls_back_when_new_version_does_not_start(self):
        """目的: 新しい版が agent.json を書かない（起きない）なら、APPLY_WAIT 後に前の版へ戻り、終了コード 1・update.json は update_rolled_back。
        根拠: 2026-12-19 利用者の依頼（更新に失敗したら前の版へ完全復帰）。"""
        self.install_old()
        tar, ver = self.dev_package()
        pkg = self.to_incoming(tar)
        r = self.sh(self.app / "current/install.sh", "apply", str(pkg), "--dev", CONTROLDECK_NODE_DEV_UPDATE=1, CONTROLDECK_NODE_APPLY_WAIT=2)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.link("current"), "releases/0.1.0")
        self.assertEqual(self.link("previous"), f"releases/{ver}")
        rec = self.update_json()
        self.assertTrue(rec["event"] == "update_rolled_back" and rec["version"] == ver and rec["from"] == "0.1.0")
        self.assertIn("not_started", rec["reason"])

    def test_apply_dev_without_env_is_refused(self):
        """目的: CONTROLDECK_NODE_DEV_UPDATE が無い --dev は断る（署名なしの更新は代理の許可を通ったときだけ）。入れ替えない・update_failed を残す。
        根拠: 2026-12-19 利用者の依頼（遠隔の更新は署名つき。署名なしは許した機械だけ）。"""
        self.install_old()
        tar, _ = self.dev_package()
        pkg = self.to_incoming(tar)
        r = self.sh(self.app / "current/install.sh", "apply", str(pkg), "--dev")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.link("current"), "releases/0.1.0")
        rec = self.update_json()
        self.assertTrue(rec["event"] == "update_failed" and rec["reason"] == "dev_not_allowed")

    def test_apply_signed_without_valid_signature_is_refused(self):
        """目的: --dev でない apply は署名を確かめる。manifest・署名が無ければ入れない（current はそのまま・終了コードは 0 以外）。
        根拠: 2026-12-19 利用者の依頼（遠隔の更新は署名つきだけ）。"""
        self.install_old()
        tar, _ = self.dev_package()
        pkg = self.to_incoming(tar)
        r = self.sh(self.app / "current/install.sh", "apply", str(pkg), CONTROLDECK_NODE_APPLY_WAIT=1)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.link("current"), "releases/0.1.0")

    def test_apply_bad_signature_is_recorded_in_update_json(self):
        """目的: 署名で断ったことが update.json（event=update_failed・reason=bad_signature）に残る（代理の次の起動が出来事へ移す）。
          2026-12-19 に見つけた不具合（verify_pkg の中の die が先に exit して書かれなかった）を EXIT の trap で直した。
        根拠: 2026-12-19 利用者の依頼（遠隔の更新。失敗を知らせる・診断）。"""
        self.install_old()
        tar, _ = self.dev_package()
        pkg = self.to_incoming(tar)
        self.sh(self.app / "current/install.sh", "apply", str(pkg), CONTROLDECK_NODE_APPLY_WAIT=1)
        rec = self.update_json()
        self.assertTrue(rec["event"] == "update_failed" and rec["reason"] == "bad_signature")

    def test_apply_outside_incoming_is_refused(self):
        """目的: state の incoming の外にあるパッケージは断る（任意の場所の tar.gz を入れさせない）。
        根拠: 2026-12-19 利用者の依頼（遠隔の更新。受け取りの場所だけ）。"""
        self.install_old()
        tar, _ = self.dev_package()
        r = self.sh(self.app / "current/install.sh", "apply", str(tar), "--dev", CONTROLDECK_NODE_DEV_UPDATE=1, CONTROLDECK_NODE_APPLY_WAIT=1)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("incoming", r.stderr)
        self.assertEqual(self.link("current"), "releases/0.1.0")
        self.assertTrue(tar.exists())

    def test_apply_dev_with_non_dev_version_is_refused(self):
        """目的: --dev でも版に dev を含まないパッケージは断る（not_dev_version）。
        根拠: 2026-12-19 利用者の依頼（署名なしで入れられるのは開発用の版だけ）。"""
        self.install_old()
        root = make_root(self.tmp / "rel", "0.3.0")
        tar = root.parent / "rel.tar.gz"
        tar.write_bytes(PKG.build_tar(root, "0.3.0"))
        pkg = self.to_incoming(tar)
        r = self.sh(self.app / "current/install.sh", "apply", str(pkg), "--dev", CONTROLDECK_NODE_DEV_UPDATE=1, CONTROLDECK_NODE_APPLY_WAIT=1)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.link("current"), "releases/0.1.0")
        self.assertEqual(self.update_json()["reason"], "not_dev_version")

    def test_rollback_swaps_current_and_previous(self):
        """目的: install.sh rollback が current と previous を入れ替え、もう一度で元へ戻る。
        根拠: 2026-12-19 利用者の依頼（前の版へ完全復帰・遠隔の戻し）。"""
        self.install_old()
        tar, ver = self.dev_package()
        pkg = self.to_incoming(tar)
        self.sh(self.app / "current/install.sh", "apply", str(pkg), "--dev", CONTROLDECK_NODE_DEV_UPDATE=1, CONTROLDECK_NODE_APPLY_WAIT=5,
                FAKE_WRITE_AGENT_JSON=1)
        self.assertEqual(self.link("current"), f"releases/{ver}")
        r = self.sh(self.app / "current/install.sh", "rollback")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.link("current"), "releases/0.1.0")
        self.sh(self.app / "current/install.sh", "rollback")
        self.assertEqual(self.link("current"), f"releases/{ver}")


if __name__ == "__main__":
    unittest.main()
