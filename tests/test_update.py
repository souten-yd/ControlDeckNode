"""遠隔の更新（署名つきの tar.gz を受け取り、代理の外で install.sh apply を走らせる）の受け取り側の試験。agentops.op_update を直接と、
served の代理への `POST /control/update`（本物の agentops の子プロセス。署名で断るので systemd-run までは行かない）。

目的: 署名（Ed25519）・manifest（sha256・大きさ・版）・パッケージの中身の安全・開発用の署名なしの条件・悪い版・推論中を確かめ、
  通ったものだけ systemd-run の命令（代理の外で apply）にし、断ったものは incoming に残さないこと。
根拠: 2026-12-19 利用者の依頼「遠隔の電源・更新・自己回復・ループで前の版へ完全復帰…」（遠隔の更新）。
安全: systemd-run は launcher の偽物に渡るだけ。子プロセスを起こす試験は PATH を偽の systemctl だけにし HOME を一時にする。
"""
import base64
import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import agentops

from .helpers import AGENT_DIR, ServedCase, child_env, load_package_module, make_cfg, make_fakebin, make_root, read_jsonl, write_config

PKG = load_package_module()


def _openssl(*args, **kw):
    return subprocess.run(["openssl", *args], check=True, capture_output=True, **kw)


class Ed25519Key:
    """openssl で作る一時の Ed25519 の鍵（本物のリリース鍵には触れない）。"""

    def __init__(self, d: Path, name: str):
        self.pem = d / f"{name}.pem"
        _openssl("genpkey", "-algorithm", "ed25519", "-out", str(self.pem))
        der = _openssl("pkey", "-in", str(self.pem), "-pubout", "-outform", "DER").stdout
        self.pub_b64 = base64.b64encode(der[-32:]).decode()

    def sign_b64(self, data: bytes) -> str:
        d = self.pem.parent
        (d / f"{self.pem.stem}.msg").write_bytes(data)
        _openssl("pkeyutl", "-sign", "-inkey", str(self.pem), "-rawin", "-in", str(d / f"{self.pem.stem}.msg"),
                 "-out", str(d / f"{self.pem.stem}.sig"))
        return base64.b64encode((d / f"{self.pem.stem}.sig").read_bytes()).decode()


class UpdateBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._keydir = tempfile.TemporaryDirectory()
        cls.key = Ed25519Key(Path(cls._keydir.name), "good")
        cls.other = Ed25519Key(Path(cls._keydir.name), "other")
        cls.root = make_root(Path(cls._keydir.name) / "root", "0.2.0")

    @classmethod
    def tearDownClass(cls):
        cls._keydir.cleanup()

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.cfg = make_cfg(self.tmp)
        self.cfg["remote_ops"]["allow_dev_unsigned"] = False
        self.sd = Path(self.cfg["state_dir"])
        self.sd.mkdir(parents=True, exist_ok=True)
        self.agent_dir = self.tmp / "agent"
        self.agent_dir.mkdir()
        self.calls: list[list[str]] = []
        self.launch_rc = 0
        p = mock.patch.object(agentops, "public_key", lambda agent_dir: self.key.pub_b64)
        p.start()
        self.addCleanup(p.stop)

    def conf(self):
        return write_config(self.cfg, self.tmp / "config.json")

    def launcher(self, cmd):
        self.calls.append(cmd)
        return types.SimpleNamespace(returncode=self.launch_rc, stdout="", stderr="")

    def incoming(self, data: bytes, name="package.tar.gz") -> Path:
        d = self.sd / "incoming" / f"{len(list((self.sd / 'incoming').glob('*'))) if (self.sd / 'incoming').exists() else 0}x"
        d.mkdir(parents=True)
        (d / name).write_bytes(data)
        return d / name

    def signed(self, version="9.9.9", key=None, tamper=None):
        """(tar のバイト, manifest のバイト, 署名 b64)。tamper(manifest の dict) で manifest を書き換えてから署名する。"""
        data = PKG.build_tar(self.root, version)
        m = json.loads(PKG.build_manifest("x", data, version))
        if tamper:
            tamper(m)
        manifest = json.dumps(m, sort_keys=True, separators=(",", ":")).encode()
        return data, manifest, (key or self.key).sign_b64(manifest)

    def update(self, pkg: Path, manifest=b"", sig="", **extra):
        req = {"config": str(self.conf()), "state_dir": str(self.sd), "package": str(pkg), "manifest_b64": base64.b64encode(manifest).decode(),
               "sig_b64": sig, "dev": False, "allow_bad": False, "busy": "", "inflight": 0, "agent_dir": str(self.agent_dir),
               "version": "0.1.0", "peer": "t"}
        req.update(extra)
        return agentops.op_update(req, launcher=self.launcher)


class OpUpdateTests(UpdateBase):
    def test_good_signature_is_accepted_and_runs_apply_outside_agent(self):
        """目的: 正しい署名・manifest なら 202。systemd-run --user で、いま動いている版の install.sh を /bin/bash で apply（incoming の中の tar.gz）として走らせる。update.json は applying。
        根拠: 2026-12-19 利用者の依頼（遠隔の更新。代理の外で入れ替え・失敗したら前の版へ戻す）。"""
        data, manifest, sig = self.signed()
        pkg = self.incoming(data)
        res = self.update(pkg, manifest, sig)
        self.assertEqual(res["code"], 202, res)
        self.assertTrue(res["body"]["accepted"] and res["body"]["version"] == "9.9.9" and not res["body"]["dev"])
        (cmd,) = self.calls
        self.assertEqual(cmd[:2], ["systemd-run", "--user"])
        target = cmd[-1]
        self.assertEqual(cmd[-4:-1], ["/bin/bash", str(self.agent_dir / "install.sh"), "apply"])
        self.assertTrue(os.path.realpath(target).startswith(os.path.realpath(self.sd / "incoming") + os.sep) and target.endswith(".tar.gz"))
        self.assertTrue(os.path.isfile(target))
        self.assertNotIn("--dev", cmd)
        self.assertFalse(any("DEV_UPDATE" in c for c in cmd))
        rec = json.loads((self.sd / "update.json").read_text())
        self.assertTrue(rec["state"] == "applying" and rec["target"] == "9.9.9" and rec["from"] == "0.1.0" and rec["dev"] is False)
        self.assertTrue(any(a["op"] == "update" and a["result"] == "accepted" for a in read_jsonl(self.sd / "audit.jsonl")))

    def test_wrong_signature_is_400_and_folder_removed(self):
        """目的: 別の鍵の署名は 400（bad_signature）。launcher を呼ばず、incoming の中のフォルダが消える。
        根拠: 2026-12-19 利用者の依頼（遠隔の更新は署名つきだけ・入れない）。"""
        data, manifest, sig = self.signed(key=self.other)
        pkg = self.incoming(data)
        res = self.update(pkg, manifest, sig)
        self.assertTrue(res["code"] == 400 and res["body"]["error"]["code"] == "bad_signature")
        self.assertEqual(self.calls, [])
        self.assertFalse(pkg.parent.exists())
        self.assertFalse((self.sd / "update.json").exists())

    def test_tampered_manifest_after_signing_is_bad_signature(self):
        """目的: 署名した後に manifest を書き換えても（署名と合わず）400 bad_signature。
        根拠: 2026-12-19 利用者の依頼（遠隔の更新は署名つきだけ）。"""
        data, manifest, sig = self.signed()
        res = self.update(self.incoming(data), manifest.replace(b"9.9.9", b"9.9.8"), sig)
        self.assertTrue(res["code"] == 400 and res["body"]["error"]["code"] == "bad_signature")

    def test_manifest_mismatch_is_400(self):
        """目的: 署名は正しくても、manifest の sha256（あるいは大きさ・版）が実物と違えば 400（manifest_mismatch）で、フォルダが消える。
        根拠: 2026-12-19 利用者の依頼（遠隔の更新。取り違え・差し替えを入れない）。"""
        for tamper in (lambda m: m.update(sha256="0" * 64), lambda m: m.update(size=1), lambda m: m.update(version="1.2.3"),
                       lambda m: m.update(name="other")):
            data, manifest, sig = self.signed(tamper=tamper)
            pkg = self.incoming(data)
            res = self.update(pkg, manifest, sig)
            self.assertTrue(res["code"] == 400 and res["body"]["error"]["code"] == "manifest_mismatch", res)
            self.assertFalse(pkg.parent.exists())
        self.assertEqual(self.calls, [])

    def test_missing_manifest_is_400(self):
        """目的: manifest・署名が無い要求は 400 で入れない。
        根拠: 2026-12-19 利用者の依頼（遠隔の更新は署名つきだけ）。"""
        data, _, _ = self.signed()
        res = self.update(self.incoming(data), b"", "")
        self.assertEqual(res["code"], 400)
        self.assertEqual(self.calls, [])

    def test_path_outside_incoming_is_400_and_untouched(self):
        """目的: incoming の外のパスは 400（bad_path）。その外のファイルを消さない。
        根拠: 2026-12-19 利用者の依頼（遠隔の更新。任意の場所を触らせない）。"""
        data, manifest, sig = self.signed()
        out = self.tmp / "elsewhere.tar.gz"
        out.write_bytes(data)
        res = self.update(out, manifest, sig)
        self.assertTrue(res["code"] == 400 and res["body"]["error"]["code"] == "bad_path")
        self.assertTrue(out.exists())
        # ../ で incoming から出る形も同じ
        inc = self.sd / "incoming" / "q"
        inc.mkdir(parents=True)
        res = self.update(inc / ".." / ".." / "elsewhere.tar.gz", manifest, sig)
        self.assertEqual(res["body"]["error"]["code"], "bad_path")
        self.assertEqual(self.calls, [])

    def test_dev_requires_allow_dev_unsigned(self):
        """目的: 開発用（署名なし）は allow_dev_unsigned=false の機械では 403（dev_not_allowed）。
        根拠: 2026-12-19 利用者の依頼（遠隔の更新。署名なしの更新は許した機械だけ）。"""
        data = PKG.build_tar(self.root, "9.9.9-dev.1")
        pkg = self.incoming(data)
        res = self.update(pkg, dev=True)
        self.assertTrue(res["code"] == 403 and res["body"]["error"]["code"] == "dev_not_allowed")
        self.assertEqual(self.calls, [])
        self.assertFalse(pkg.parent.exists())

    def test_dev_allowed_but_version_without_dev_is_400(self):
        """目的: 署名なしを許した機械でも、版に dev を含まないパッケージは 400（not_dev_version）。
        根拠: 2026-12-19 利用者の依頼（署名なしで入れられるのは開発用の版だけ）。"""
        self.cfg["remote_ops"]["allow_dev_unsigned"] = True
        res = self.update(self.incoming(PKG.build_tar(self.root, "9.9.9")), dev=True)
        self.assertTrue(res["code"] == 400 and res["body"]["error"]["code"] == "not_dev_version")
        self.assertEqual(self.calls, [])

    def test_dev_allowed_and_dev_version_runs_with_dev_flags(self):
        """目的: 許可あり・dev の版は 202。命令に --setenv=CONTROLDECK_NODE_DEV_UPDATE=1 と末尾の --dev が付く。
        根拠: 2026-12-19 利用者の依頼（開発の中の署名なしの更新）。"""
        self.cfg["remote_ops"]["allow_dev_unsigned"] = True
        res = self.update(self.incoming(PKG.build_tar(self.root, "9.9.9-dev.20261219")), dev=True)
        self.assertTrue(res["code"] == 202 and res["body"]["dev"] is True, res)
        (cmd,) = self.calls
        self.assertIn("--setenv=CONTROLDECK_NODE_DEV_UPDATE=1", cmd)
        self.assertEqual(cmd[-1], "--dev")
        self.assertEqual(json.loads((self.sd / "update.json").read_text())["dev"], True)

    def test_bad_version_is_409_unless_allow_bad(self):
        """目的: bad-versions（ループで戻した版）は 409（bad_version）。allow_bad で通る。
        根拠: 2026-12-19 利用者の依頼（ループで前の版へ完全復帰した後、同じ壊れた版を自動で入れ直さない）。"""
        (self.sd / "bad-versions").write_text("9.9.9\n")
        data, manifest, sig = self.signed()
        pkg = self.incoming(data)
        res = self.update(pkg, manifest, sig)
        self.assertTrue(res["code"] == 409 and res["body"]["error"]["code"] == "bad_version")
        self.assertEqual(self.calls, [])
        data, manifest, sig = self.signed()
        res = self.update(self.incoming(data), manifest, sig, allow_bad=True)
        self.assertEqual(res["code"], 202)

    def test_inflight_is_409(self):
        """目的: 推論が走っている（inflight>0）間は 409（inference_running）で入れず、フォルダを消す。
        根拠: 2026-12-19 利用者の依頼（遠隔の更新。推論の途中で入れ替えない）。"""
        data, manifest, sig = self.signed()
        pkg = self.incoming(data)
        res = self.update(pkg, manifest, sig, inflight=1)
        self.assertTrue(res["code"] == 409 and res["body"]["error"]["code"] == "inference_running")
        self.assertEqual(self.calls, [])
        self.assertFalse(pkg.parent.exists())

    def test_dangerous_tar_is_400_bad_package(self):
        """目的: ../ を含む・シンボリックリンクを含む・想定外の場所のパッケージは、署名の前に 400（bad_package）で断る。
        根拠: 2026-12-19 利用者の依頼（遠隔の更新。展開で任意の場所へ書かせない）。"""
        def tar_of(members) -> bytes:
            raw = io.BytesIO()
            with tarfile.open(fileobj=raw, mode="w:gz") as t:
                for ti, body in members:
                    t.addfile(ti, io.BytesIO(body) if body is not None else None)
            return raw.getvalue()

        def reg(name, body=b"x"):
            ti = tarfile.TarInfo(name)
            ti.size = len(body)
            return ti, body

        link = tarfile.TarInfo("controldeck-node-agent-1/link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        for label, members in {"dotdot": [reg("controldeck-node-agent-1/../../evil")], "dotdot2": [reg("../evil")],
                               "absolute": [reg("/etc/evil")], "symlink": [reg("controldeck-node-agent-1/VERSION", b"1\n"), (link, None)],
                               "elsewhere": [reg("other/VERSION", b"1\n")]}.items():
            data = tar_of(members)
            pkg = self.incoming(data)
            res = self.update(pkg, b"", "")
            self.assertTrue(res["code"] == 400 and res["body"]["error"]["code"] == "bad_package", (label, res))
            self.assertFalse(pkg.parent.exists(), label)
        self.assertEqual(self.calls, [])

    def test_launch_failure_is_500(self):
        """目的: systemd-run が失敗したら 500（launch_failed）で、フォルダを消す。
        根拠: 2026-12-19 利用者の依頼（遠隔の更新。起こせなかったことを知らせる）。"""
        self.launch_rc = 1
        data, manifest, sig = self.signed()
        pkg = self.incoming(data)
        res = self.update(pkg, manifest, sig)
        self.assertTrue(res["code"] == 500 and res["body"]["error"]["code"] == "launch_failed")
        self.assertFalse(pkg.parent.exists())

    def test_rollback_requires_previous(self):
        """目的: 前の版が無ければ rollback は 409（no_previous）。あれば systemd-run で install.sh rollback を代理の外で。
        根拠: 2026-12-19 利用者の依頼（ループで前の版へ戻す・遠隔の戻し）。"""
        app = self.tmp / "app"
        (app / "releases" / "1.0.0").mkdir(parents=True)
        (app / "releases" / "2.0.0").mkdir(parents=True)
        req = {"config": str(self.conf()), "agent_dir": str(self.agent_dir), "peer": "t"}
        with mock.patch.object(agentops, "APP", str(app)):
            self.assertEqual(agentops.op_rollback(req, launcher=self.launcher)["code"], 409)
            os.symlink("releases/1.0.0", app / "previous")
            res = agentops.op_rollback(req, launcher=self.launcher)
        self.assertTrue(res["code"] == 202 and res["body"]["to"] == "1.0.0")
        self.assertEqual(self.calls[0][-3:], ["/bin/bash", str(self.agent_dir / "install.sh"), "rollback"])


class ServedUpdateTests(ServedCase):
    def test_post_update_with_wrong_signature_is_400_and_leaves_nothing(self):
        """目的: served の代理へ POST /control/update（tar.gz のバイト・X-Manifest・X-Signature）で署名違いを送ると 400 が返り、incoming に何も残らない。
          本物の agentops の子プロセスが走るが、署名で断られるので systemd-run までは行かない。鍵なしは 401 で incoming も作らない。
        根拠: 2026-12-19 利用者の依頼（遠隔の更新。受け取りの口から子プロセスまでの経路）。"""
        home = self.tmp / "home"
        home.mkdir()
        log = self.tmp / "fake.log"
        with tempfile.TemporaryDirectory() as kd:      # 鍵・パッケージは PATH を差し替える前に作る
            other = Ed25519Key(Path(kd), "other")
            root = make_root(Path(kd) / "root", "0.2.0")
            data = PKG.build_tar(root, "9.9.9")
            manifest = PKG.build_manifest("x", data, "9.9.9")
            sig = other.sign_b64(manifest)
        fakebin = make_fakebin(self.tmp / "fakebin")
        os.symlink(shutil.which("openssl"), fakebin / "openssl")   # 署名の確認に本物の openssl は要る（無害）。systemctl などは偽物
        child_env(self, home, fakebin, log)
        headers = {"X-Manifest": base64.b64encode(manifest).decode(), "X-Signature": sig, "Content-Type": "application/gzip"}
        code, _, body = self.req("POST", "/control/update", headers=headers, raw=data, key=None)
        self.assertEqual(code, 401)
        self.assertFalse((self.state_dir / "incoming").exists() and list((self.state_dir / "incoming").iterdir()))
        code, _, body = self.req("POST", "/control/update", headers=headers, raw=data)
        j = json.loads(body)
        self.assertTrue(code == 400 and j["error"]["code"] == "bad_signature", (code, j))
        incoming = self.state_dir / "incoming"
        self.assertEqual(list(incoming.iterdir()) if incoming.exists() else [], [])
        self.assertNotIn("systemd-run", log.read_text() if log.exists() else "")
        self.assertFalse((self.state_dir / "update.json").exists())

    def test_update_disabled_by_config_is_403(self):
        """目的: remote_ops.update=false の機械は 403 で、受け取りの場所も作らない。ops 一覧に update・rollback が出ない。
        根拠: 2026-12-19 利用者の依頼（遠隔の更新は機械ごとに切れる）。"""
        self.cfg["remote_ops"]["update"] = False
        code, _, body = self.req("POST", "/control/update", raw=b"x" * 10)
        self.assertEqual(code, 403)
        self.assertEqual(self.req("POST", "/control/rollback")[0], 403)
        self.assertFalse((self.state_dir / "incoming").exists())
        import nodeagent
        self.assertFalse({"update", "rollback"} & set(nodeagent.ops_enabled(self.cfg)))


if __name__ == "__main__":
    unittest.main()
