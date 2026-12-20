"""ノードの代理の「配れる形」（パッケージ・署名・入れる側）の試験（backend/tests/test_node_agent_package.py から移した。
unittest・標準ライブラリと openssl の CLI だけ）。一時の HOME で模擬し、実機（SteamOS）・本番・外へは触れない。systemctl・loginctl は記録だけの偽物。

目的: (1) パッケージに実行に要るものだけ（INCLUDE と VERSION）が入り、試験・packaging は入らず、同じ入力から同じ sha256 になること
  (2) SHA256SUMS と署名（Ed25519・openssl）が正しく、改ざん・別の鍵・署名なしは入れる側が断ること（公開鍵の無い install.sh は署名なしを黙って通さない）
  (3) install-pkg が版ごとのフォルダ＋current のリンクへ展開し、前の版を 1 つだけ残し、設定・鍵の sha256・証明書を版が変わっても残し、動いていれば起こし直すこと
  (4) rollback で前の版へ戻れる（もう一度で元へ）・uninstall が代理だけ消し設定を残す（--purge で全部）こと
  (5) 開発用（dev=True）は版が <版>-dev.<時刻>・署名しない・警告つき。
根拠: 利用者 2026-12-03「steamOS 用の軽量 API サーバーは…パッケージになってる？」→ 署名つきで配り、入れる・戻す・消すを 1 つの台本で。
  2026-12-19 の依頼で、署名と確認を cryptography から openssl の CLI に変え（代理の別リポジトリ化で外の依存を持たない）、backend から移した。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

import nodeagent

from .helpers import AGENT_DIR, load_package_module

SRC = AGENT_DIR
pkg = load_package_module()
EXPECTED_FILES = sorted(pkg.INCLUDE) + ["VERSION"]


def _genkey(d: Path, name: str = "release") -> tuple[Path, str]:
    pem = d / f"{name}.pem"
    subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", str(pem)], check=True, capture_output=True)
    _, pub = pkg.sign(pem, b"probe")
    return pem, pub


def _bump(version: str, n: int) -> str:
    a, b, c = version.split("-")[0].split(".")
    return f"{a}.{b}.{int(c) + n}"


def _tree(tmp: Path, name: str, version: str, pub: str) -> Path:
    """node-agent の写し（版と公開鍵だけ差し替える）。"""
    dst = tmp / name
    shutil.copytree(SRC, dst, ignore=shutil.ignore_patterns("__pycache__", "tests", "packaging"))
    (dst / "packaging").mkdir()
    shutil.copy(SRC / "packaging" / "package.py", dst / "packaging" / "package.py")
    na = dst / "nodeagent.py"
    na.write_text(re.sub(r'^__version__ = "[^"]*"', f'__version__ = "{version}"', na.read_text(), count=1, flags=re.M))
    sh = dst / "install.sh"
    sh.write_text(re.sub(r'^PUBLIC_KEY_B64="[^"]*"', f'PUBLIC_KEY_B64="{pub}"', sh.read_text(), count=1, flags=re.M))
    return dst


def _shims(tmp: Path) -> dict:
    """HOME を一時にし、systemctl・loginctl は呼ばれた引数を記録するだけの偽物にする（実機の unit に触れない）。"""
    home = tmp / "home"
    (home / "bin").mkdir(parents=True)
    log = home / "calls.log"
    (home / "bin" / "systemctl").write_text(
        f'#!/bin/sh\necho "$@" >> "{log}"\ncase "$*" in *is-active*) [ -f "{home}/active" ] && exit 0 || exit 3;; esac\nexit 0\n')
    (home / "bin" / "loginctl").write_text("#!/bin/sh\nexit 0\n")
    for f in ("systemctl", "loginctl"):
        (home / "bin" / f).chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("CONTROLDECK_NODE_") and k not in ("CONTROL_DECK_CONFIG", "NOTIFY_SOCKET")}
    env.update(HOME=str(home), PATH=f"{home}/bin:{os.environ['PATH']}", USER="tester")
    return env


class PkgBase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.env = _shims(self.tmp)
        self.home = Path(self.env["HOME"])
        self.app = self.home / "controldeck-node"

    def sh(self, args, ok=True, env=None) -> subprocess.CompletedProcess:
        r = subprocess.run(["bash", *map(str, args)], env=env or self.env, cwd=self.tmp, capture_output=True, text=True, timeout=120)
        if ok:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def preset_config(self, **over):
        """設定があれば install は口（8792 など）を調べない。鍵はまだ無いので install が作る。"""
        conf = self.home / ".config/controldeck-node/config.json"
        conf.parent.mkdir(parents=True, exist_ok=True)
        conf.write_text(json.dumps({"listen_host": "0.0.0.0", "listen_port": 8899, "tls": "self-signed", "trusted_tunnel": False, **over}))
        return conf

    @staticmethod
    def tarpath(d: Path) -> Path:
        return next(d.glob("*.tar.gz"))


class PackageBuildTests(PkgBase):
    def test_package_has_only_what_runs_and_is_reproducible(self):
        """目的: パッケージの中身は INCLUDE（nodeagent.py・gamedetect.py・agentops.py・webui.py・guard.sh・install.sh・README.md・CONTRACT.md）と VERSION だけ。試験・packaging は入らず、同じ入力から同じバイト列。
        根拠: 利用者 2026-12-03（配る物は実行に要るものだけ）・2026-12-19（必要時起動の部品・guard.sh を含める）。"""
        a = pkg.package(SRC, self.tmp / "a")
        b = pkg.package(SRC, self.tmp / "b")
        self.assertEqual(a["version"], nodeagent.__version__)
        self.assertEqual(a["version"], pkg.read_version(SRC))
        with tarfile.open(a["tar"]) as tf:
            names = sorted(m.name for m in tf.getmembers() if m.isfile())
        top = f"controldeck-node-agent-{a['version']}"
        self.assertEqual(names, sorted(f"{top}/{n}" for n in EXPECTED_FILES))
        self.assertEqual(sorted(pkg.INCLUDE), sorted(["nodeagent.py", "gamedetect.py", "agentops.py", "modelcache.py", "webui.py", "guard.sh", "install.sh", "README.md", "CONTRACT.md"]))
        self.assertFalse(any("test" in n.split("/")[-1] or "packaging" in n or "__pycache__" in n for n in names))
        self.assertEqual(a["tar"].read_bytes(), b["tar"].read_bytes())

    def test_sha256sums_and_unsigned_warning(self):
        """目的: 鍵が無ければ署名なしで作って警告し、manifest・署名のファイルは作らない。SHA256SUMS は sha256sum -c で通り、tar.gz と install.sh を載せる。
        根拠: 利用者 2026-12-03（署名つきで配る。署名なしは Release に使わない）。"""
        r = pkg.package(SRC, self.tmp / "o", key_path=self.tmp / "no-such.pem")
        self.assertTrue(not r["signed"] and r["warnings"])
        self.assertFalse(list((self.tmp / "o").glob("*.manifest.*")))
        check = subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=self.tmp / "o", capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertEqual({line.split()[1] for line in (self.tmp / "o" / "SHA256SUMS").read_text().splitlines()}, {r["tar"].name, "install.sh"})

    def test_version_has_one_source_and_mismatch_is_refused(self):
        """目的: 版は nodeagent.py の __version__ の 1 か所だけ。違う --version は断る。
        根拠: 利用者 2026-12-03（版の取り違えを防ぐ。Release のタグは v<版>）。"""
        with self.assertRaisesRegex(ValueError, "__version__"):
            pkg.package(SRC, self.tmp / "o", "9.9.9")

    def test_signature_matches_embedded_key_and_wrong_key_is_refused(self):
        """目的: 署名は install.sh の公開鍵で確かめられ、改ざん・別の鍵は通らない。鍵を取り違えたまま作らない。
        根拠: 利用者 2026-12-03（署名つきで配る）。2026-12-19 openssl の CLI に変更。"""
        key, pub = _genkey(self.tmp)
        ver = nodeagent.__version__
        d = self.tmp / "dist"
        r = pkg.package(_tree(self.tmp, "s", ver, pub), d, ver, key)
        self.assertTrue(r["signed"] and not r["warnings"])
        manifest = (d / (r["tar"].name + ".manifest.json")).read_bytes()
        sig = (d / (r["tar"].name + ".manifest.sig")).read_text().strip()
        self.assertTrue(pkg.verify(pub, manifest, sig))
        self.assertFalse(pkg.verify(pub, manifest + b" ", sig))      # 改ざん
        other, _ = _genkey(self.tmp, "other")
        with self.assertRaisesRegex(ValueError, "対になっていません"):
            pkg.package(_tree(self.tmp, "s2", ver, pub), self.tmp / "o2", key_path=other)

    def test_sign_refuses_non_ed25519_key(self):
        """目的: Ed25519 でない秘密鍵（RSA）は署名に使えない。
        根拠: 利用者 2026-12-03（リリース署名は Ed25519）。"""
        pem = self.tmp / "rsa.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(pem)], check=True, capture_output=True)
        with self.assertRaises(ValueError):
            pkg.sign(pem, b"x")

    def test_empty_public_key_in_installer_refuses_to_sign(self):
        """目的: install.sh の公開鍵が空のまま署名して配ろうとすると断る（鍵の公開鍵を案内する）。
        根拠: 利用者 2026-12-03（公開鍵の無い install.sh で署名つきを名乗らない）。"""
        key, _ = _genkey(self.tmp)
        with self.assertRaisesRegex(ValueError, "PUBLIC_KEY_B64 が空"):
            pkg.package(_tree(self.tmp, "s", nodeagent.__version__, ""), self.tmp / "o", key_path=key)

    def test_dev_package_has_dev_version_no_signature_and_warning(self):
        """目的: package(dev=True) は版が <版>-dev.<時刻>・中の VERSION もその版・署名しない（鍵があっても）・警告つき。manifest・署名のファイルを作らない。
        根拠: 2026-12-19 利用者の依頼（開発の中の署名なしの遠隔の更新。署名つきの Release と混ざらない）。"""
        key, pub = _genkey(self.tmp)
        tree = _tree(self.tmp, "s", nodeagent.__version__, pub)
        r = pkg.package(tree, self.tmp / "d", key_path=key, dev=True)
        self.assertRegex(r["version"], rf"^{re.escape(nodeagent.__version__)}-dev\.\d{{14}}$")
        self.assertTrue(not r["signed"] and r["warnings"] and "開発用" in r["warnings"][0])
        self.assertFalse(list((self.tmp / "d").glob("*.manifest.*")))
        with tarfile.open(r["tar"]) as tf:
            top = f"controldeck-node-agent-{r['version']}"
            self.assertEqual(tf.extractfile(f"{top}/VERSION").read().decode().strip(), r["version"])
            self.assertEqual(sorted(m.name for m in tf.getmembers() if m.isfile()), sorted(f"{top}/{n}" for n in EXPECTED_FILES))
        main = subprocess.run(["python3", str(SRC / "packaging" / "package.py"), "--dev", "--out-dir", str(self.tmp / "cli")],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(main.returncode, 0, main.stderr)
        self.assertIn("署名 なし", main.stdout)


class InstallPkgTests(PkgBase):
    def setUp(self):
        super().setUp()
        self.key, self.pub = _genkey(self.tmp)
        base = nodeagent.__version__
        self.v = [_bump(base, i) for i in (1, 2, 3)]
        self.dist = {}
        for ver in self.v:
            d = self.tmp / f"dist-{ver}"
            r = pkg.package(_tree(self.tmp, f"src-{ver}", ver, self.pub), d, ver, self.key)
            self.assertTrue(r["signed"] and not r["warnings"])
            self.dist[ver] = d

    def test_verify_accepts_good_and_refuses_tamper_and_missing_signature(self):
        """目的: verify は正しいパッケージを通し、本体の改ざん・manifest の改ざん・署名なし・別の鍵の署名を断る。
        根拠: 利用者 2026-12-03（署名つきで配る。入れる側が断る）。"""
        v = self.v[0]
        d = self.dist[v]
        sh, tar = d / "install.sh", self.tarpath(d)
        self.assertIn("署名を確認しました", self.sh([sh, "verify", tar]).stdout)
        bad = self.tmp / "bad"
        bad.mkdir()
        for f in d.iterdir():
            shutil.copy(f, bad / f.name)
        self.tarpath(bad).write_bytes(tar.read_bytes() + b"x")
        r = self.sh([sh, "verify", self.tarpath(bad)], ok=False)
        self.assertTrue(r.returncode != 0 and "合いません" in r.stderr)
        m = bad / (tar.name + ".manifest.json")
        m.write_bytes(m.read_bytes().replace(v.encode(), b"0.0.0"))
        self.tarpath(bad).write_bytes(tar.read_bytes())
        self.assertNotEqual(self.sh([sh, "verify", self.tarpath(bad)], ok=False).returncode, 0)
        (bad / (tar.name + ".manifest.sig")).unlink()
        r = self.sh([sh, "verify", self.tarpath(bad)], ok=False)
        self.assertTrue(r.returncode != 0 and "署名がありません" in r.stderr)
        (bad / (tar.name + ".manifest.json")).write_bytes((d / (tar.name + ".manifest.json")).read_bytes())
        other, _ = _genkey(self.tmp, "other")
        sig, _ = pkg.sign(other, (bad / (tar.name + ".manifest.json")).read_bytes())
        (bad / (tar.name + ".manifest.sig")).write_text(sig + "\n")
        r = self.sh([sh, "verify", self.tarpath(bad)], ok=False)
        self.assertTrue(r.returncode != 0 and "署名が合いません" in r.stderr)

    def test_installer_without_public_key_refuses_unless_explicitly_allowed(self):
        """目的: 公開鍵の無い install.sh は署名なしの install-pkg を断り、何も置かない。CONTROLDECK_NODE_ALLOW_UNSIGNED=1 のときだけ SHA256SUMS の照合で通し、sha256 が違えば許可があっても断る。
        根拠: 利用者 2026-12-03（公開鍵の無い install.sh は署名なしを黙って通さない）。"""
        self.preset_config(tls="off")
        r = pkg.package(_tree(self.tmp, "nokey", self.v[0], ""), self.tmp / "o")
        sh, tar = self.tmp / "o" / "install.sh", r["tar"]
        out = self.sh([sh, "install-pkg", tar], ok=False)
        self.assertTrue(out.returncode != 0 and "公開鍵がありません" in out.stderr)
        self.assertFalse(self.app.exists())
        env2 = dict(self.env, CONTROLDECK_NODE_ALLOW_UNSIGNED="1")
        ok = self.sh([sh, "install-pkg", tar], env=env2)
        self.assertIn("警告: 署名を確かめていません", ok.stderr)
        (self.tmp / "o" / "SHA256SUMS").write_text("0" * 64 + f"  {tar.name}\n")
        self.assertNotEqual(self.sh([sh, "install-pkg", tar], ok=False, env=env2).returncode, 0)

    def test_install_layout_keeps_config_key_cert_and_restarts_when_running(self):
        """目的: install-pkg が releases/<版>＋current に置き、前の版を previous に 1 つだけ残し、設定・鍵の sha256・証明書・モデルは版が変わっても同じ。動いていれば起こし直す。3 つ目で一番古い版を消す。
        根拠: 利用者 2026-12-03（入れる・戻す・消す）。2026-12-19 unit は -I -S・%h の形。"""
        self.preset_config()
        v1, v2, v3 = self.v
        out = self.sh([self.dist[v1] / "install.sh", "install-pkg", self.tarpath(self.dist[v1])]).stdout
        self.assertTrue("鍵         :" in out and "証明書 sha256" in out)
        app = self.app
        self.assertTrue((app / "releases" / v1 / "nodeagent.py").is_file())
        self.assertTrue(os.readlink(app / "current") == f"releases/{v1}" and not (app / "previous").exists())
        unit = (self.home / ".config/systemd/user/controldeck-node.service").read_text()
        self.assertIn("ExecStart=/usr/bin/python3 -I -S -c 'import sys; sys.path.insert(0, \"%h/controldeck-node/current\"); import nodeagent; sys.exit(nodeagent.main())' run", unit)
        self.assertTrue(any((app / "releases" / v1 / "__pycache__").glob("nodeagent.*.pyc")))   # install が pyc を作る（#28）
        conf = self.home / ".config/controldeck-node/config.json"
        cert_dir = self.home / ".local/share/controldeck-node"

        def snap():
            return (conf.read_bytes(), {p.name: p.read_bytes() for p in cert_dir.iterdir() if p.suffix in (".pem", ".crt", ".key")})

        before = snap()
        self.assertTrue(json.loads(conf.read_text())["listen_port"] == 8899 and "api_key_sha256" in conf.read_text())
        (app / "models").mkdir(exist_ok=True)
        (app / "models" / "m.gguf").write_text("model")
        (self.home / "active").write_text("")
        (self.home / "calls.log").write_text("")
        out2 = self.sh([self.dist[v2] / "install.sh", "install-pkg", self.tarpath(self.dist[v2])]).stdout
        self.assertTrue("起こし直しました" in out2 and "鍵         : （作成済み" in out2)
        self.assertIn("restart controldeck-node.service", (self.home / "calls.log").read_text())
        self.assertTrue(os.readlink(app / "current") == f"releases/{v2}" and os.readlink(app / "previous") == f"releases/{v1}")
        self.assertEqual(snap(), before)
        self.assertEqual((app / "models" / "m.gguf").read_text(), "model")
        self.assertTrue((app / "guard.sh").is_file())
        self.sh([self.dist[v3] / "install.sh", "install-pkg", self.tarpath(self.dist[v3])])
        self.assertEqual(sorted(p.name for p in (app / "releases").iterdir()), [v2, v3])

    def test_not_running_and_nothing_to_serve_does_not_start(self):
        """目的: llama-swap・llama-server・モデルが無ければ起動しない（芯の restart を呼ばない。手元の画面の unit は別）。
        根拠: 利用者 2026-12-03（部品が揃うまで起動しない）。"""
        self.preset_config(tls="off")
        v = self.v[0]
        out = self.sh([self.dist[v] / "install.sh", "install-pkg", self.tarpath(self.dist[v])]).stdout
        self.assertIn("まだ無いので起動していません", out)
        self.assertNotIn("restart controldeck-node.service", (self.home / "calls.log").read_text())    # 手元の画面の try-restart（controldeck-node-ui）は別

    def test_rollback_swaps_and_restarts_and_uninstall_keeps_config(self):
        """目的: rollback で前の版へ戻れて（動いていれば起こし直す）もう一度で元へ。uninstall は代理と unit だけ消し設定を残す。前の版が無ければ rollback は断る。--purge で全部消す。
        根拠: 利用者 2026-12-03（戻す・消す）。"""
        self.preset_config(tls="off")
        v1, v2 = self.v[:2]
        for v in (v1, v2):
            self.sh([self.dist[v] / "install.sh", "install-pkg", self.tarpath(self.dist[v])])
        app = self.app
        (self.home / "active").write_text("")
        r = self.sh([app / "current" / "install.sh", "rollback"])
        self.assertTrue(f"{v2} → {v1}" in r.stdout and "起こし直しました" in r.stdout)
        self.assertTrue(os.readlink(app / "current") == f"releases/{v1}" and os.readlink(app / "previous") == f"releases/{v2}")
        self.assertEqual((app / "current" / "VERSION").read_text().strip(), v1)
        self.sh([app / "current" / "install.sh", "rollback"])
        self.assertEqual(os.readlink(app / "current"), f"releases/{v2}")
        conf = self.home / ".config/controldeck-node/config.json"
        self.sh([app / "current" / "install.sh", "uninstall"])
        self.assertFalse((app / "current").exists() or (app / "releases").exists() or (app / "guard.sh").exists())
        self.assertFalse((self.home / ".config/systemd/user/controldeck-node.service").exists())
        self.assertFalse((self.home / ".config/systemd/user/controldeck-node-recover.service").exists())
        self.assertTrue(conf.is_file())
        self.sh([self.dist[v1] / "install.sh", "install-pkg", self.tarpath(self.dist[v1])])
        self.assertNotEqual(self.sh([app / "current" / "install.sh", "rollback"], ok=False).returncode, 0)
        self.sh([app / "current" / "install.sh", "uninstall", "--purge"])
        self.assertFalse(conf.exists() or app.exists())

    def test_install_from_unpacked_folder_still_works_and_old_layout_is_migrated(self):
        """目的: 展開済みのフォルダからの install も動き、旧い配置（agent/）は消えて releases/<版> へ移る。
        根拠: 利用者 2026-12-03（入れ方の互換）。"""
        self.preset_config(tls="off")
        (self.app / "agent").mkdir(parents=True)
        (self.app / "agent" / "nodeagent.py").write_text("old")
        self.sh([SRC / "install.sh", "install"])
        self.assertFalse((self.app / "agent").exists())
        self.assertEqual(os.readlink(self.app / "current"), f"releases/{pkg.read_version(SRC)}")


class ModuleStartTests(unittest.TestCase):
    def test_module_start_works_without_writable_pycache(self):
        """目的: unit と同じモジュール起動（-I -S -c で絶対パスを path へ）が引数を受け取り、版のフォルダが書けなくても（pyc を書けなくても）失敗しない。
        根拠: docs/ISSUES.md #28（スクリプト起動から import 起動へ。Python の版が上がった・書けない場所でも起動を止めない）。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "rel"
            d.mkdir()
            for f in ("nodeagent.py", "gamedetect.py"):
                shutil.copy2(SRC / f, d / f)
            d.chmod(0o555)
            try:
                code = f'import sys; sys.path.insert(0, "{d}"); import nodeagent; sys.exit(nodeagent.main())'
                r = subprocess.run(["python3", "-I", "-S", "-c", code, "version"], capture_output=True, text=True, cwd="/", timeout=30)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stdout.strip(), nodeagent.VERSION)
            finally:
                d.chmod(0o755)


if __name__ == "__main__":
    unittest.main()
