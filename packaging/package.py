#!/usr/bin/env python3
"""ノードの代理（node-agent）を配るパッケージにする: tar.gz・SHA256SUMS・署名（Ed25519）。

使い方: package.py [--version X] [--out-dir DIR] [--key PEM]
  controldeck-node-agent-<版>.tar.gz           実行に要るものだけ（nodeagent.py・gamedetect.py・install.sh・README.md・VERSION）。試験・packaging は入れない
  SHA256SUMS                                   tar.gz と install.sh（単体で配る同じファイル）の sha256
  controldeck-node-agent-<版>.tar.gz.manifest.json  {"name","version","sha256","size"}（キーを並べ替えた 1 行の JSON）
  controldeck-node-agent-<版>.tar.gz.manifest.sig   manifest.json のバイト列そのものへの署名（base64）
版は nodeagent.py の __version__ の 1 か所だけ（--version は「その版であること」の確認）。
秘密鍵は --key か環境変数 NODE_AGENT_SIGNING_KEY（既定 ~/.keys/node-agent-release.pem。PEM・暗号化なし）から**読むだけ**。
中身を出力・コピーしない。鍵が無ければ署名なしで作り、警告する（Release は署名ありだけ）。
署名したあと、install.sh に固定した公開鍵（PUBLIC_KEY_B64）で検証し、合わなければ失敗にする（鍵の取り違えのまま配らない）。
tar は再現できる形（並び順・時刻・持ち主を固定）なので、同じ入力から同じ sha256 になる。
"""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import io
import json
import os
import re
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]          # このリポジトリの直下
NAME = "controldeck-node-agent"
DEFAULT_KEY = "~/.keys/node-agent-release.pem"
INCLUDE = ("nodeagent.py", "gamedetect.py", "agentops.py", "modelcache.py", "webui.py", "guard.sh", "install.sh", "README.md", "CONTRACT.md")   # 実行に要るものだけ（CONTRACT は約束の文書）
_VERSION = re.compile(r'^__version__ = "([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?)"', re.M)
_PUBKEY = re.compile(r'^PUBLIC_KEY_B64="([^"]*)"', re.M)


def read_version(root: Path = ROOT) -> str:
    m = _VERSION.search((root / "nodeagent.py").read_text(encoding="utf-8"))
    if not m:
        raise ValueError("nodeagent.py に __version__ = \"X.Y.Z\" がありません")
    return m.group(1)


def embedded_public_key(root: Path = ROOT) -> str:
    m = _PUBKEY.search((root / "install.sh").read_text(encoding="utf-8"))
    return m.group(1) if m else ""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_tar(root: Path, version: str) -> bytes:
    """再現できる tar.gz のバイト列。中身は <name>-<版>/ の下の INCLUDE と VERSION だけ。"""
    top = f"{NAME}-{version}"
    files = {f: (root / f).read_bytes() for f in INCLUDE}
    files["VERSION"] = (version + "\n").encode()
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tf:
        d = tarfile.TarInfo(top)
        d.type, d.mode, d.mtime = tarfile.DIRTYPE, 0o755, 0
        tf.addfile(d)
        for name in sorted(files):
            ti = tarfile.TarInfo(f"{top}/{name}")
            ti.size, ti.mtime = len(files[name]), 0
            ti.mode = 0o755 if name == "install.sh" else 0o644
            tf.addfile(ti, io.BytesIO(files[name]))
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode="wb", mtime=0, compresslevel=9) as gz:
        gz.write(raw.getvalue())
    return out.getvalue()


def build_manifest(tar_name: str, data: bytes, version: str) -> bytes:
    manifest = {"name": NAME, "version": version, "sha256": sha256_bytes(data), "size": len(data)}
    return json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sha256sums(entries: dict[str, bytes]) -> str:
    return "".join(f"{sha256_bytes(data)}  {name}\n" for name, data in sorted(entries.items()))


def _openssl(args: list[str], data: bytes | None = None) -> bytes:
    import subprocess

    r = subprocess.run(["openssl", *args], input=data, capture_output=True, timeout=30)
    if r.returncode != 0:
        raise ValueError("openssl が失敗しました")
    return r.stdout


def verify(public_b64: str, data: bytes, sig_b64: str) -> bool:
    """Ed25519 の署名の確認（openssl の CLI。install.sh・agentops.py と同じやり方。cryptography に頼らない）。"""
    import tempfile

    try:
        raw, sig = base64.b64decode(public_b64, validate=True), base64.b64decode(sig_b64, validate=True)
    except ValueError:
        return False
    if len(raw) != 32:
        return False
    der = bytes.fromhex("302a300506032b6570032100") + raw
    with tempfile.TemporaryDirectory() as d:
        pem, msg, sg = Path(d) / "pub.pem", Path(d) / "m", Path(d) / "s"
        pem.write_text("-----BEGIN PUBLIC KEY-----\n" + base64.encodebytes(der).decode() + "-----END PUBLIC KEY-----\n")
        msg.write_bytes(data)
        sg.write_bytes(sig)
        try:
            _openssl(["pkeyutl", "-verify", "-pubin", "-inkey", str(pem), "-rawin", "-in", str(msg), "-sigfile", str(sg)])
            return True
        except ValueError:
            return False


def sign(key_path: Path, data: bytes) -> tuple[str, str]:
    """(署名の base64, 公開鍵の base64)。秘密鍵は openssl に読ませるだけで、中身を読まない・出さない。"""
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        msg = Path(d) / "m"
        msg.write_bytes(data)
        der = _openssl(["pkey", "-in", str(key_path), "-pubout", "-outform", "DER"])
        if len(der) != 44 or not der.startswith(bytes.fromhex("302a300506032b6570032100")):
            raise ValueError("Ed25519 の秘密鍵ではありません")
        sig = _openssl(["pkeyutl", "-sign", "-inkey", str(key_path), "-rawin", "-in", str(msg)])
    return base64.b64encode(sig).decode("ascii"), base64.b64encode(der[-32:]).decode("ascii")


def dev_version(root: Path = ROOT) -> str:
    """開発用の版（署名なしで遠隔の更新に通せる印 dev を含む）: <版>-dev.<時刻>。"""
    import time

    return f"{read_version(root)}-dev.{time.strftime('%Y%m%d%H%M%S')}"


def package(root: Path, out_dir: Path, version: str | None = None, key_path: Path | None = None, dev: bool = False) -> dict:
    """作って書く。戻り値: {"version","tar","signed","warnings"}。署名の鍵と install.sh の公開鍵が違えば ValueError。
    dev=True は開発用（版に dev の印・署名しない・中の VERSION がその版になる）。"""
    actual = read_version(root)
    if dev:
        actual, key_path = dev_version(root), None
    elif version is not None and version != actual:
        raise ValueError(f"--version {version} が nodeagent.py の __version__ {actual} と違います（版は nodeagent.py の 1 か所だけ。先に書き換えてコミットする）")
    out_dir.mkdir(parents=True, exist_ok=True)
    tar_name = f"{NAME}-{actual}.tar.gz"
    data = build_tar(root, actual)
    install_sh = (root / "install.sh").read_bytes()
    warnings: list[str] = []
    (out_dir / tar_name).write_bytes(data)
    (out_dir / "install.sh").write_bytes(install_sh)
    (out_dir / "SHA256SUMS").write_text(sha256sums({tar_name: data, "install.sh": install_sh}), encoding="ascii")
    for stale in (f"{tar_name}.manifest.json", f"{tar_name}.manifest.sig"):
        (out_dir / stale).unlink(missing_ok=True)
    signed = False
    if dev:
        warnings.append("開発用の版です（署名なし）。ペア済みで remote_ops.allow_dev_unsigned を入にした機械だけが受けます")
    elif key_path is None or not key_path.is_file():
        warnings.append("署名の秘密鍵がありません。署名なしで作りました（Release には使えません）。鍵の作り方は README.md の「署名の鍵」")
    else:
        manifest = build_manifest(tar_name, data, actual)
        sig, pub = sign(key_path, manifest)
        embedded = embedded_public_key(root)
        if not embedded:
            raise ValueError(f"install.sh の PUBLIC_KEY_B64 が空です。この鍵の公開鍵（秘密ではない）を入れてから作り直す: {pub}")
        if embedded != pub or not verify(embedded, manifest, sig):
            raise ValueError("この秘密鍵は install.sh の公開鍵（PUBLIC_KEY_B64）と対になっていません。鍵を取り違えていないか確かめてください")
        (out_dir / f"{tar_name}.manifest.json").write_bytes(manifest)
        (out_dir / f"{tar_name}.manifest.sig").write_text(sig + "\n", encoding="ascii")
        signed = True
    return {"version": actual, "tar": out_dir / tar_name, "signed": signed, "warnings": warnings}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--version", default=None)
    ap.add_argument("--out-dir", type=Path, default=ROOT / "dist" / "node-agent")
    ap.add_argument("--key", type=Path, default=None)
    ap.add_argument("--require-signature", action="store_true", help="署名できなければ失敗にする（Release 用）")
    ap.add_argument("--dev", action="store_true", help="開発用（版に dev の印・署名なし・既定の出力は dist/node-agent-dev。dist/ は git に入れない）")
    a = ap.parse_args(argv)
    if a.dev and a.out_dir == ROOT / "dist" / "node-agent":
        a.out_dir = ROOT / "dist" / "node-agent-dev"
    key = (a.key or Path(os.environ.get("NODE_AGENT_SIGNING_KEY") or DEFAULT_KEY)).expanduser()
    try:
        r = package(ROOT, a.out_dir, a.version, key, dev=a.dev)
    except (ValueError, OSError) as exc:
        print(f"作れませんでした: {exc}", file=sys.stderr)
        return 1
    for w in r["warnings"]:
        print(f"警告: {w}", file=sys.stderr)
    print(f"作りました: {r['tar']}（版 {r['version']}・署名 {'あり' if r['signed'] else 'なし'}）")
    if a.require_signature and not r["signed"]:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
