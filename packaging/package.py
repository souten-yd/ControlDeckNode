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

ROOT = Path(__file__).resolve().parents[1]          # node-agent/
NAME = "controldeck-node-agent"
DEFAULT_KEY = "~/.keys/node-agent-release.pem"
INCLUDE = ("nodeagent.py", "gamedetect.py", "install.sh", "README.md")   # 実行に要るものだけ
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


def verify(public_b64: str, data: bytes, sig_b64: str) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        Ed25519PublicKey.from_public_bytes(base64.b64decode(public_b64, validate=True)).verify(
            base64.b64decode(sig_b64, validate=True), data)
        return True
    except (InvalidSignature, ValueError):
        return False


def sign(key_path: Path, data: bytes) -> tuple[str, str]:
    """(署名の base64, 公開鍵の base64)。秘密鍵は読むだけで出さない。"""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("Ed25519 の秘密鍵ではありません")
    pub = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(key.sign(data)).decode("ascii"), base64.b64encode(pub).decode("ascii")


def package(root: Path, out_dir: Path, version: str | None = None, key_path: Path | None = None) -> dict:
    """作って書く。戻り値: {"version","tar","signed","warnings"}。署名の鍵と install.sh の公開鍵が違えば ValueError。"""
    actual = read_version(root)
    if version is not None and version != actual:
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
    if key_path is None or not key_path.is_file():
        warnings.append("署名の秘密鍵がありません。署名なしで作りました（Release には使えません）。鍵の作り方は node-agent/README.md の「署名の鍵」")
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
    ap.add_argument("--out-dir", type=Path, default=ROOT.parent / "dist" / "node-agent")
    ap.add_argument("--key", type=Path, default=None)
    ap.add_argument("--require-signature", action="store_true", help="署名できなければ失敗にする（Release 用）")
    a = ap.parse_args(argv)
    key = (a.key or Path(os.environ.get("NODE_AGENT_SIGNING_KEY") or DEFAULT_KEY)).expanduser()
    try:
        r = package(ROOT, a.out_dir, a.version, key)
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
