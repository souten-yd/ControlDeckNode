#!/usr/bin/env python3
"""ノードの代理の「必要時起動」の操作（芯の nodeagent.py が要求のたびに別のプロセスで起こし、終わったら閉じる）。

使い方: agentops.py <操作>   入力は stdin の JSON 1 つ、結果は stdout の JSON 1 つ {"code": HTTP の状態, "body": {...}}。
操作は決まった名前だけ（任意のシェル・任意のコマンドは受けない）:
  diag           診断（版・最後に正常だった版・悪い版・再起動の回数と理由・子の状態と RSS・GPU・温度・ディスク・メモリ・時刻・証明書の期限）
  power          電源（suspend・poweroff・reboot）。芯が llama-swap を止めた後に起こす。systemctl を利用者の権限で（sudo を使わない）
  update         受け取った更新の確認（Ed25519 の署名・manifest・中身の安全）→ systemd-run で install.sh apply を代理の外で走らせる
  rollback       前の版へ（install.sh rollback を代理の外で）
  logs           ログの末尾（代理の journal・llama-server・監査・出来事）
  models_list / models_add / models_remove   モデルの一覧・登録・消去（展開先の外は触らない）
芯のメモリを増やさないために、重い import（tarfile・base64・subprocess の待ち）はここに置く。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import modelcache  # noqa: E402
import nodeagent  # noqa: E402

APP = os.path.expanduser("~/controldeck-node")
PKG_NAME = "controldeck-node-agent"
KEY_RE = re.compile(r"cdn-[A-Za-z0-9_-]{16,}|(?i:bearer\s+[A-Za-z0-9._~+/=-]{16,})")
ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
QUANT_RE = re.compile(r"(?i)(?:^|[-_.])((?:UD-)?(?:IQ\d_[A-Z0-9_]+|Q\d_K(?:_[SML])?|Q\d_\d|Q\d_K_XL|F16|BF16|F32|MXFP4))(?:[-_.]|$)")


def out(code: int, body: dict, **extra) -> dict:
    return {"code": code, "body": body, **extra}


def err(code: int, msg: str, kind: str = "refused", ecode: str = "") -> dict:
    return out(code, {"error": {"message": msg, "type": kind, **({"code": ecode} if ecode else {})}})


def run(cmd: list[str], timeout: float = 30, env: dict | None = None):
    import subprocess

    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)


def mask(text: str) -> str:
    return KEY_RE.sub("[鍵を伏せました]", text)


def read_text(path: str, default: str = "") -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return default


def link_version(name: str) -> str:
    p = os.path.join(APP, name)
    return os.path.basename(os.readlink(p)) if os.path.islink(p) else ""


def bad_versions(sd: str) -> list[str]:
    return [v for v in read_text(os.path.join(sd, "bad-versions")).split() if v]


# ---------------------------------------------------------------- 署名の確認（install.sh と同じやり方。openssl の CLI）
def public_key(agent_dir: str) -> str:
    m = re.search(r'^PUBLIC_KEY_B64="([^"]*)"', read_text(os.path.join(agent_dir, "install.sh")), re.M)
    return m.group(1) if m else ""


def verify_signature(manifest: bytes, sig_b64: str, pub_b64: str, runner=None) -> bool:
    """Ed25519 の署名を openssl で確かめる。公開鍵はいま入っている版の install.sh に固定した値（送られてきた物は使わない）。"""
    import base64
    import tempfile

    try:
        raw = base64.b64decode(pub_b64, validate=True)
        sig = base64.b64decode(sig_b64, validate=True)
    except ValueError:
        return False
    if len(raw) != 32 or len(sig) != 64:
        return False
    der = bytes.fromhex("302a300506032b6570032100") + raw
    with tempfile.TemporaryDirectory() as d:
        pem = os.path.join(d, "pub.pem")
        with open(pem, "w") as f:
            f.write("-----BEGIN PUBLIC KEY-----\n" + base64.encodebytes(der).decode() + "-----END PUBLIC KEY-----\n")
        with open(os.path.join(d, "m"), "wb") as f:
            f.write(manifest)
        with open(os.path.join(d, "s"), "wb") as f:
            f.write(sig)
        r = (runner or run)(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", pem, "-rawin", "-in", os.path.join(d, "m"),
                             "-sigfile", os.path.join(d, "s")])
        return r.returncode == 0


def inspect_package(path: str) -> str:
    """tar.gz の中身が安全か（絶対パス・..・リンク・特殊ファイルを断る。1 つのフォルダ）を確かめ、中の VERSION を返す。"""
    import tarfile

    version = ""
    with tarfile.open(path, "r:gz") as t:
        for m in t.getmembers():
            p = os.path.normpath(m.name)
            if os.path.isabs(m.name) or p.startswith("..") or not (m.isreg() or m.isdir()):
                raise ValueError(f"危ない中身です: {m.name[:80]}")
            if not (p == "." or p.split(os.sep)[0].startswith(PKG_NAME + "-")):
                raise ValueError(f"想定外の場所です: {m.name[:80]}")
            if m.isreg() and os.path.basename(p) == "VERSION" and p.count(os.sep) == 1:
                version = t.extractfile(m).read(64).decode().strip()
    if not re.fullmatch(r"[0-9A-Za-z.-]{1,40}", version or ""):
        raise ValueError("中に VERSION がありません")
    return version


def steamshine_updating() -> bool:
    """SteamShine の Web の更新（steamshine-web-update.sh）が走っているか。状態のファイルと一時の unit の両方を見る。"""
    if read_text(os.path.expanduser("~/.local/state/steamshine/web-update.status")) == "running":
        return True
    try:
        return run(["systemctl", "--user", "is-active", "--quiet", "steamshine-web-update.service"], 5).returncode == 0
    except (OSError, Exception):  # noqa: BLE001
        return False


def op_update(req: dict, runner=None, launcher=None) -> dict:
    import base64
    import hashlib

    cfg = nodeagent.load_config(req["config"])
    sd = req["state_dir"]
    pkg = os.path.realpath(req.get("package") or "")
    incoming = os.path.realpath(os.path.join(sd, "incoming"))
    if not pkg.startswith(incoming + os.sep) or not os.path.isfile(pkg):
        return err(400, "受け取った更新の場所が正しくありません", ecode="bad_path")
    folder = os.path.dirname(pkg)

    def fail(code: int, msg: str, ecode: str) -> dict:
        import shutil

        shutil.rmtree(folder, ignore_errors=True)
        nodeagent.audit(cfg, "update", "denied", req.get("peer", ""), reason=ecode)
        return err(code, msg, ecode=ecode)

    if req.get("inflight"):
        return fail(409, "推論が走っています。終わってから更新します", "inference_running")
    if (launcher is None) and steamshine_updating():
        return fail(409, "SteamShine の更新が走っています。終わってから", "steamshine_updating")
    data_sha = hashlib.sha256()
    with open(pkg, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            data_sha.update(chunk)
    actual, size = data_sha.hexdigest(), os.path.getsize(pkg)
    try:
        version = inspect_package(pkg)
    except (ValueError, OSError, EOFError) as exc:
        return fail(400, f"パッケージの中身を確かめられません: {exc}", "bad_package")
    dev = bool(req.get("dev"))
    if dev:
        if not cfg["remote_ops"].get("allow_dev_unsigned"):
            return fail(403, "この機械は開発用の署名なしの更新を受けません（remote_ops.allow_dev_unsigned）", "dev_not_allowed")
        if "dev" not in version:
            return fail(400, "署名なしで入れられるのは開発用の版（版に dev を含む）だけです", "not_dev_version")
        manifest = b""
    else:
        try:
            manifest = base64.b64decode(req.get("manifest_b64") or "", validate=True)
            m = json.loads(manifest)
        except ValueError:
            return fail(400, "署名つきの manifest がありません", "no_manifest")
        pub = public_key(req["agent_dir"])
        if not pub:
            return fail(400, "この版の install.sh に公開鍵がありません", "no_public_key")
        if not verify_signature(manifest, req.get("sig_b64") or "", pub, runner):
            return fail(400, "署名が合いません（改ざん・別の鍵・取得の失敗）。入れません", "bad_signature")
        if m.get("name") != PKG_NAME or m.get("sha256") != actual or m.get("size") != size or m.get("version") != version:
            return fail(400, "パッケージが署名つきの manifest と合いません（名前・sha256・大きさ・版）", "manifest_mismatch")
    if version in bad_versions(sd) and not req.get("allow_bad"):
        return fail(409, f"版 {version} は「悪い版」（ループで戻した版）です。入れ直すなら明示の許可が要ります", "bad_version")
    name = f"{PKG_NAME}-{version}.tar.gz"
    target = os.path.join(folder, name)
    os.replace(pkg, target)
    if not dev:
        with open(target + ".manifest.json", "wb") as f:
            f.write(manifest)
        with open(target + ".manifest.sig", "w") as f:
            f.write(req.get("sig_b64") or "")
    unit = f"controldeck-node-update-{int(time.time())}"
    install_sh = os.path.join(req["agent_dir"], "install.sh")       # いま動いている（信頼している）版の install.sh で確かめて入れる
    cmd = ["systemd-run", "--user", "--collect", "--quiet", f"--unit={unit}"]
    if dev:
        cmd.append("--setenv=CONTROLDECK_NODE_DEV_UPDATE=1")
    cmd += ["/bin/bash", install_sh, "apply", target] + (["--dev"] if dev else [])
    rec = {"state": "applying", "target": version, "from": req.get("version", ""), "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "dev": dev}
    with open(os.path.join(sd, "update.json"), "w") as f:
        json.dump(rec, f)
    try:
        r = (launcher or run)(cmd)
        ok = r.returncode == 0
    except OSError as exc:
        ok, r = False, None
        _ = exc
    if not ok:
        return fail(500, "更新の処理を起こせません（systemd-run）", "launch_failed")
    nodeagent.audit(cfg, "update", "accepted", req.get("peer", ""), version=version, dev=dev, sha256=actual)
    return out(202, {"accepted": True, "version": version, "dev": dev, "unit": unit, "sha256": actual})


def op_rollback(req: dict, launcher=None) -> dict:
    cfg = nodeagent.load_config(req["config"])
    if not link_version("previous"):
        return err(409, "前の版がありません", ecode="no_previous")
    unit = f"controldeck-node-rollback-{int(time.time())}"
    cmd = ["systemd-run", "--user", "--collect", "--quiet", f"--unit={unit}", "/bin/bash",
           os.path.join(req["agent_dir"], "install.sh"), "rollback"]
    r = (launcher or run)(cmd)
    if r.returncode != 0:
        return err(500, "戻しの処理を起こせません（systemd-run）", ecode="launch_failed")
    nodeagent.audit(cfg, "rollback", "accepted", req.get("peer", ""), to=link_version("previous"))
    return out(202, {"accepted": True, "to": link_version("previous"), "unit": unit})


def op_power(req: dict, runner=None, delay: float = 1.0) -> dict:
    """芯が llama-swap を止めた後に呼ぶ。利用者の権限で systemctl（logind が許す範囲。sudo を使わない）。"""
    cfg = nodeagent.load_config(req["config"])
    action = req.get("action")
    if action not in ("suspend", "poweroff", "reboot"):
        return err(400, "action が正しくありません", ecode="bad_action")
    time.sleep(delay)
    try:
        r = (runner or run)(["systemctl", action], 60)
        ok, detail = r.returncode == 0, (r.stderr or r.stdout or "")[:200]
    except Exception as exc:  # noqa: BLE001
        ok, detail = False, exc.__class__.__name__
    nodeagent.audit(cfg, "power", "ok" if ok else "failed", req.get("peer", ""), action=action)
    if not ok:      # 断られた（polkit・Steam の抑止など）: 知らせる。芯は電源の保留の時間が過ぎれば戻る
        nodeagent.emit(cfg, "power_failed", action=action, detail=mask(detail))
        return err(500, f"systemctl {action} が失敗しました: {mask(detail)}", ecode="power_failed")
    return out(200, {"ok": True, "action": action})


def op_logs(req: dict, runner=None) -> dict:
    cfg = nodeagent.load_config(req["config"])
    try:
        n = max(1, min(500, int(req.get("lines") or 200)))
    except ValueError:
        n = 200
    src = str(req.get("source") or "agent")
    sd = req["state_dir"]
    if src == "agent":
        try:
            r = (runner or run)(["journalctl", "--user", "-u", "controldeck-node.service", "-n", str(n), "--no-pager", "-o", "short-iso"], 15)
            lines = (r.stdout or "").splitlines()[-n:]
        except Exception:  # noqa: BLE001
            lines = ["（journalctl を読めませんでした）"]
    elif src in ("server", "audit", "events", "starts"):
        name = {"server": "llama-server.log", "audit": "audit.jsonl", "events": "events.jsonl", "starts": "starts.log"}[src]
        lines = nodeagent.tail_lines(os.path.join(sd, name), n)
    else:
        return err(400, "source は agent・server・audit・events・starts のどれかです", ecode="bad_source")
    nodeagent.audit(cfg, "logs", "ok", req.get("peer", ""), source=src, lines=n)
    return out(200, {"source": src, "lines": [mask(x)[:2000] for x in lines]})


# ---------------------------------------------------------------- 診断
def _cgroup_memory() -> dict:
    try:
        rel = read_text("/proc/self/cgroup").splitlines()[0].split(":", 2)[2]
    except (IndexError, ValueError):
        return {}
    base = "/sys/fs/cgroup" + rel
    out_: dict = {}
    for k in ("memory.current", "memory.high", "memory.max"):
        v = read_text(os.path.join(base, k))
        out_[k.split(".")[1]] = (int(v) // 1024 // 1024) if v.isdigit() else v or None
    out_["cgroup"] = rel
    return out_


def _gpu_temp(sys_root: str = "/sys") -> float | None:
    import glob

    for p in sorted(glob.glob(os.path.join(sys_root, "class/drm/card[0-9]*/device/hwmon/hwmon*/temp1_input"))):
        v = read_text(p)
        if v.isdigit():
            return int(v) / 1000.0
    return None


def _disk(path: str) -> dict | None:
    import shutil

    try:
        u = shutil.disk_usage(os.path.expanduser(path))
    except OSError:
        return None
    return {"path": path, "free_gb": round(u.free / 1e9, 1), "total_gb": round(u.total / 1e9, 1)}


def _meminfo() -> dict:
    out_: dict = {}
    for line in read_text("/proc/meminfo").splitlines():
        k, _, v = line.partition(":")
        if k in ("MemTotal", "MemAvailable", "SwapFree"):
            try:
                out_[k] = int(v.split()[0]) // 1024
            except (ValueError, IndexError):
                pass
    return out_


def _parts(status: dict, rss_core: int | None, cfg: dict | None = None) -> list[dict]:
    """起きている部品とそれぞれの RSS（芯・操作の処理・llama-swap・llama-server）。"""
    import gamedetect

    parts = [{"name": "core", "pid": os.getppid(), "rss_kb": rss_core, "always": True},
             {"name": "ops", "pid": os.getpid(), "rss_kb": nodeagent.rss_kb(), "always": False}]
    cfg = cfg or {"models": {}}
    procs = gamedetect.scan_processes("/proc")
    by_pid = {p.pid: p for p in procs}
    core = os.getppid()

    def mine(p) -> bool:          # 芯の子孫だけ（同じ機械のほかの llama-server を数えない）
        cur, n = p.ppid, 0
        while cur > 1 and n < 16:
            if cur == core:
                return True
            cur, n = (by_pid[cur].ppid if cur in by_pid else 0), n + 1
        return False

    names = ("llama-swap", "llama-server", "podman")
    strata_comms = set()
    for v in nodeagent.strata_models(cfg).values():
        if v["spec"]:
            strata_comms.add(os.path.basename(v["spec"]["exe"])[:15])     # comm は 15 文字まで
    for p in procs:
        if (p.comm in names or p.comm in strata_comms) and p.state != "Z" and mine(p):
            model = ""
            if "--alias" in p.argv:
                i = p.argv.index("--alias")
                model = p.argv[i + 1] if i + 1 < len(p.argv) else ""
            parts.append({"name": p.comm, "pid": p.pid, "rss_kb": nodeagent.rss_kb(p.pid), "always": False, **({"model": model} if model else {})})
    return parts


def _starts(sd: str) -> dict:
    now = time.time()
    lines = nodeagent.tail_lines(os.path.join(sd, "starts.log"), 100)
    recent = []
    starts = crashes = 0
    for line in lines:
        parts = line.split()
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        if now - int(parts[0]) <= 86400:
            if parts[1] == "start":
                starts += 1
            elif parts[1] == "crash":
                crashes += 1
        recent.append({"at": int(parts[0]), "what": parts[1], "version": parts[2]})
    return {"starts_24h": starts, "crashes_24h": crashes, "recent": recent[-10:]}


def _clock(runner=None) -> dict:
    try:
        r = (runner or run)(["timedatectl", "show", "-p", "NTPSynchronized", "--value"], 5)
        synced = (r.stdout or "").strip() == "yes" if r.returncode == 0 else None
    except Exception:  # noqa: BLE001
        synced = None
    return {"time": time.time(), "ntp_synced": synced}


def _cert(sd: str, runner=None) -> dict | None:
    cert = os.path.join(sd, "node.crt")
    if not os.path.exists(cert):
        return None
    try:
        r = (runner or run)(["openssl", "x509", "-in", cert, "-noout", "-enddate"], 5)
        return {"not_after": (r.stdout or "").strip().partition("=")[2] or None}
    except Exception:  # noqa: BLE001
        return {"not_after": None}


def warnings_of(cfg: dict) -> list[str]:
    w = []
    if cfg["upstream"].get("mode") == "controldeck":     # 推論の部品は ControlDeck のもの。llama-swap の警告は出さない
        return [p for p in nodeagent.validate_config(cfg) if "SteamShine" in p]
    args = list(cfg["llama"].get("extra_args") or [])
    for m in cfg["models"].values():
        args += list(m.get("extra_args") or [])
    for m in cfg["models"].values():
        args += [str(a) for a in (m.get("args") or [])] if isinstance(m.get("args"), list) else []
    for alias, v in nodeagent.strata_models(cfg).items():
        if v["problems"]:
            w.append(f"strata のモデル {alias} の設定が断られました: " + " / ".join(v["problems"]))
        elif v["missing"]:
            w.append(f"strata のモデル {alias} の部品が置かれていません: " + ", ".join(v["missing"][:5]))
    if any(nodeagent.model_runtime(m) == "radiance" for m in cfg["models"].values()):
        nodeagent.refresh_radiance_images(cfg)       # 像が手元にあるか（podman image exists）。必要時起動のこの処理で確かめる
    for alias, v in nodeagent.radiance_models(cfg).items():
        if v["problems"]:
            w.append(f"radiance のモデル {alias} の設定が断られました: " + " / ".join(v["problems"]))
        elif v["missing"]:
            w.append(f"radiance のモデル {alias} の部品が置かれていません: " + ", ".join(v["missing"][:5]))
        else:
            sp = v["spec"]
            if sp["yaml_slots"] is not None and sp["yaml_slots"] != sp["slots"]:
                w.append(f"radiance のモデル {alias}: slots={sp['slots']} と設定の YAML の max-num-seqs={sp['yaml_slots']} が違います（同じ値に）")
            if sp["yaml_port"] is not None and sp["yaml_port"] != sp["port"]:
                w.append(f"radiance のモデル {alias}: port={sp['port']} と設定の YAML の port={sp['yaml_port']} が違います（健康確認が通りません）")
    for alias, m in cfg["models"].items():
        if nodeagent.model_runtime(m) not in nodeagent.RUNTIMES:
            w.append(f"モデル {alias} の runtime が分かりません（{' か '.join(nodeagent.RUNTIMES)}）")
    if "--mlock" in args:
        w.append("--mlock が指定されています（モデルを RAM に固定し、ゲームのメモリを奪います）")
    if "--no-mmap" in args:
        w.append("--no-mmap が指定されています（モデルを RAM へ全部読みます。既定は mmap）")
    if not int(cfg["swap"].get("ttl") or 0):
        w.append("swap.ttl が 0 です（使われないモデルを外さず、VRAM と RAM を持ち続けます）")
    w += [p for p in nodeagent.validate_config(cfg) if "SteamShine" in p]
    if not nodeagent.available_models(cfg):
        w.append("置いてあるモデルがありません（models_dir の *.gguf か models の設定）。置くまで推論は始まりません")
    for name, key in (("llama-swap", ("swap", "binary")), ("llama-server", ("llama", "binary"))):
        if not os.access(os.path.expanduser(cfg[key[0]][key[1]]), os.X_OK):
            w.append(f"{name} が置かれていません（{cfg[key[0]][key[1]]}）。置くまで推論は始まりません（状態 not_installed）")
    return w


def _json_file(path: str):
    try:
        v = json.loads(read_text(path, "null"))
    except ValueError:
        return None
    return v if isinstance(v, dict) else None


def _safe_network(runner) -> dict | None:
    try:
        return collect_network("/sys", runner)
    except Exception:  # noqa: BLE001 - 診断は他の項目を道連れにしない
        return None


def op_diag(req: dict, runner=None) -> dict:
    cfg = nodeagent.load_config(req["config"])
    sd = req["state_dir"]
    st = req.get("status") or {}
    events = nodeagent.read_events(cfg, 0, 400)
    abnormal = [e for e in events if e.get("kind") in ("child_restart", "child_giveup", "loop_rollback", "loop_no_lkg", "start_limit",
                                                       "update_rolled_back", "update_failed", "power_failed", "memory_low")
                or (e.get("kind") == "agent_start" and e.get("abnormal"))][-10:]
    try:
        update = json.loads(read_text(os.path.join(sd, "update.json"), "{}"))
    except ValueError:
        update = {}
    mem = _meminfo()
    body = {
        "schema": "controldeck-node-diag/1",
        "version": req.get("version"), "current": link_version("current"), "previous": link_version("previous"),
        "lkg": read_text(os.path.join(sd, "lkg")) or None, "bad_versions": bad_versions(sd),
        "restarts": {**_starts(sd), "child": req.get("child_restarts") or [], "child_paused_until": req.get("child_paused_until") or 0},
        "child": st.get("server"),
        "upstream": {**(st.get("upstream") or {}), "profile": (st.get("node") or {}).get("profile")},
        "gpu": {**(st.get("gpu") or {}), "temp_c": _gpu_temp()},
        "disk": [d for d in (_disk("~"), _disk(cfg["models_dir"]), _disk(sd)) if d],
        "memory": {"available_mb": mem.get("MemAvailable"), "total_mb": mem.get("MemTotal"), "unit": _cgroup_memory(),
                   "core_rss_kb": req.get("rss_core_kb"), "ops_rss_kb": nodeagent.rss_kb()},
        "parts": _parts(st, req.get("rss_core_kb"), cfg),
        "network": _safe_network(runner),
        "model_runtimes": {a: m["runtime"] for a, m in nodeagent.available_models(cfg).items()},
        "model_slots": {a: m["parallel"] for a, m in nodeagent.available_models(cfg).items()},
        "gaming": st.get("reason") in ("gaming", "streaming"), "busy": st.get("busy"), "reason": st.get("reason"), "game": st.get("game"),
        "errors": {"last_error": (st.get("server") or {}).get("last_error"), "recent": abnormal, "update": update or None,
                   "recovery": _json_file(os.path.join(sd, "recovery.json"))},
        "clock": _clock(runner), "cert": _cert(sd, runner),
        "uptime_s": req.get("uptime_s"), "threads": req.get("threads"), "ops_running": req.get("ops_running"),
        "lkg_marked_this_run": req.get("lkg_marked"),
        "stream_source": req.get("stream_source"),
        "last_yield": req.get("last_yield"),
        "allowed_peers": req.get("allowed_peers") or [], "peer_rejects": req.get("peer_rejects") or 0,
        "listen_hosts": req.get("listen_hosts") or [],
        "warnings": warnings_of(cfg) + (["upstream.mode=controldeck ですが ControlDeck のゲートウェイの /v1/status が読めません（ControlDeck が止まっている・url が違う・代理が手元とみなされていない。/status の server.last_error）"]
                                         if cfg["upstream"].get("mode") == "controldeck" and (st.get("upstream") or {}).get("healthy") is False else [])
                     + [f"待ち受けの住所 {h} をまだ bind できません（{why}）。10 秒ごとに再試行します"
                        for h, why in (req.get("listen_pending") or {}).items()],
        "ops": nodeagent.ops_enabled(cfg),
    }
    return out(200, body)


# ---------------------------------------------------------------- ネットワークの情報（ペアの応答の network・/diag の network。読むだけ・root なし・OS の設定を変えない）
def _sysread(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return None


def _ip_addrs(runner) -> dict[str, tuple[str, str | None]]:
    """`ip -4 -o addr show` から {if: (CIDR, broadcast)}。ip が無ければ空。"""
    out: dict[str, tuple[str, str | None]] = {}
    try:
        r = runner(["ip", "-4", "-o", "addr", "show"], 3)
    except Exception:  # noqa: BLE001
        return out
    for line in (r.stdout or "").splitlines():
        t = line.split()
        if len(t) >= 4 and t[2] == "inet" and t[1] not in out:
            brd = t[t.index("brd") + 1] if "brd" in t and t.index("brd") + 1 < len(t) else None
            out[t[1]] = (t[3], brd)
    return out


def _ethtool_wol(name: str, runner) -> dict:
    """ethtool <if> の Supports Wake-on・Wake-on。ethtool が無い・読めないなら unknown。magic は g（magic packet）の有無。"""
    res = {"supports": None, "wake_on": None, "magic": "unknown"}
    try:
        r = runner(["ethtool", name], 3)
    except Exception:  # noqa: BLE001
        return res
    for line in (r.stdout or "").splitlines():
        k, _, v = line.strip().partition(":")
        if k == "Supports Wake-on":
            res["supports"] = v.strip()
        elif k == "Wake-on":
            res["wake_on"] = v.strip()
    if res["supports"] is not None:
        res["magic"] = "unsupported" if "g" not in res["supports"] else ("enabled" if "g" in (res["wake_on"] or "") else "disabled")
    return res


def _login1(method: str, runner) -> str:
    try:
        r = runner(["busctl", "--system", "call", "org.freedesktop.login1", "/org/freedesktop/login1",
                    "org.freedesktop.login1.Manager", method], 3)
    except Exception:  # noqa: BLE001
        return "unknown"
    t = (r.stdout or "").split('"')
    return t[1] if getattr(r, "returncode", 1) == 0 and len(t) >= 3 and t[1] in ("yes", "no", "challenge", "na") else "unknown"


def collect_network(sys_root: str = "/sys", runner=None) -> dict:
    """物理の NIC ごとの name・mac・ipv4・broadcast・carrier・wired・speed、tailscale の住所、Wake-on-LAN の見込み、起こすのに使う NIC の推し、電源の可否。
    推しは「有線でつながっている → 有線 → Wi-Fi」の順で選び、Wi-Fi だけ・つながっていない・WoL が切のときは null と wake_issue の符号を返す（interfaces に mac は残る）。"""
    runner = runner or run
    net = os.path.join(sys_root, "class", "net")
    try:
        names = sorted(os.listdir(net))
    except OSError:
        names = []
    addrs = _ip_addrs(runner)
    ifs: list[dict] = []
    wol: dict[str, dict] = {}
    ts = None
    for n in names:
        base = os.path.join(net, n)
        if n == "tailscale0":
            ts = addrs.get(n, (None, None))[0]
            ts = ts.split("/")[0] if ts else None
            continue
        if n == "lo" or not os.path.exists(os.path.join(base, "device")):       # 仮想（veth・bridge・docker など）は数えない
            continue
        wireless = os.path.exists(os.path.join(base, "wireless")) or os.path.exists(os.path.join(base, "phy80211"))
        carrier = _sysread(os.path.join(base, "carrier")) == "1"
        sp = _sysread(os.path.join(base, "speed"))
        cidr, brd = addrs.get(n, (None, None))
        ifs.append({"name": n, "mac": (_sysread(os.path.join(base, "address")) or "").lower() or None, "ipv4": cidr, "broadcast": brd,
                    "carrier": carrier, "wired": not wireless,
                    "speed": int(sp) if sp and sp.lstrip("-").isdigit() and int(sp) > 0 else None})
        wk = _sysread(os.path.join(base, "device", "power", "wakeup"))
        et = _ethtool_wol(n, runner) if not wireless else {"supports": None, "wake_on": None, "magic": "unknown"}
        wol[n] = {"wakeup": wk if wk in ("enabled", "disabled") else "unknown", "supports_wake_on": et["supports"], "wake_on": et["wake_on"],
                  "magic": et["magic"]}
    ranked = sorted(ifs, key=lambda i: (0 if i["wired"] and i["carrier"] else 1 if i["wired"] else 2))
    pref, issue = None, "no_nic"
    if ranked:
        top = ranked[0]
        w = wol[top["name"]]
        if not top["wired"]:
            issue = "wifi_only"
        elif not top["carrier"]:
            issue = "no_carrier"
        elif w["magic"] == "unsupported":
            issue = "wol_unsupported"
        elif w["wakeup"] == "disabled" or w["magic"] == "disabled":
            issue = "wakeup_disabled"
        elif w["wakeup"] == "unknown" and w["magic"] == "unknown":
            issue = "unknown"
        else:
            issue = None
            pref = {"interface": top["name"], "mac": top["mac"], "broadcast": top["broadcast"], "wired": True, "carrier": True}
    ms = _sysread(os.path.join(sys_root, "power", "mem_sleep")) or ""
    sel = ms[ms.find("[") + 1:ms.find("]")] if "[" in ms and "]" in ms else None
    return {"interfaces": ifs, "tailscale_ipv4": ts, "wol": wol, "preferred_wake": pref, "wake_issue": issue,
            "power": {"can_suspend": _login1("CanSuspend", runner), "can_poweroff": _login1("CanPowerOff", runner),
                      "can_reboot": _login1("CanReboot", runner), "sleep_type": sel}}


def op_netinfo(req: dict, runner=None) -> dict:
    return out(200, collect_network("/sys", runner))


# ---------------------------------------------------------------- モデルの管理
def _models_dir(cfg: dict) -> str:
    return os.path.realpath(os.path.expanduser(cfg["models_dir"]))


def _inside(path: str, root: str) -> bool:
    return os.path.realpath(path).startswith(root + os.sep)


def op_models_list(req: dict) -> dict:
    cfg = nodeagent.load_config(req["config"])
    loaded = set(req.get("loaded") or [])
    configured = set(cfg["models"])
    gpu_total = None
    try:
        import gamedetect

        gpu_total = gamedetect.read_gpu("/sys", cfg["gpu_vendor"]).vram_total_mb
    except Exception:  # noqa: BLE001
        pass
    items = []
    if any(nodeagent.model_runtime(m) == "radiance" for m in cfg["models"].values()):
        nodeagent.refresh_radiance_images(cfg)
    for alias, m in nodeagent.available_models(cfg).items():
        if m["runtime"] == "radiance":      # コンテナの像・設定の YAML。大きさ・量子化・載るかは llama.cpp の物差しなので出さない
            items.append({"id": alias, "runtime": "radiance", "file": os.path.basename(m["file"]), "size_mb": None, "quant": None,
                          "ctx": m["ctx"], "parallel": m["parallel"], "slots": m["parallel"], "ngl": None, "loaded": alias in loaded, "source": "config", "fits_vram": None})
            continue
        if m["runtime"] == "strata":      # 大きさ・量子化・載るかは llama.cpp の物差しなので出さない（strata は実機の VRAM で確かめる）
            items.append({"id": alias, "runtime": "strata", "file": os.path.basename(m["file"]), "size_mb": None, "quant": None,
                          "ctx": m["ctx"], "parallel": m["parallel"], "slots": m["parallel"], "ngl": None, "loaded": alias in loaded, "source": "config", "fits_vram": None})
            continue
        try:
            size = os.path.getsize(m["file"])
        except OSError:
            size = 0
        q = QUANT_RE.search(os.path.basename(m["file"]))
        size_mb = size // (1024 * 1024)
        items.append({"id": alias, "runtime": "llama.cpp", "file": os.path.basename(m["file"]), "size_mb": size_mb, "quant": q.group(1).upper() if q else None,
                      "ctx": m["ctx"], "parallel": m["parallel"], "slots": m["parallel"], "ngl": m.get("ngl", cfg["llama"]["ngl"]), "loaded": alias in loaded,
                      "source": "config" if alias in configured else "dir",
                      # 載るかの目安（重み×1.1＋文脈の分の余裕 1GB）。ControlDeck の model_fit と同じく目安で、実際は llama-server のログで確かめる
                      "fits_vram": (size_mb * 1.1 + 1024 <= gpu_total) if gpu_total else None})
    return out(200, {"models": items, "disk": _disk(cfg["models_dir"]), "vram_total_mb": gpu_total})


def _write_config(path: str, mutate) -> None:
    raw = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    mutate(raw)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def op_models_add(req: dict) -> dict:
    cfg = nodeagent.load_config(req["config"])
    a = req.get("args") or {}
    alias, file = str(a.get("alias") or ""), str(a.get("file") or "")
    if not ALIAS_RE.match(alias):
        return err(400, "名前は英数字と ._- で 64 文字まで", ecode="bad_alias")
    root = _models_dir(cfg)
    path = file if os.path.isabs(file) else os.path.join(root, file)
    if not file.endswith(".gguf") or not _inside(path, root) or not os.path.isfile(path):
        return err(400, "モデルのファイルは models_dir の中の *.gguf だけです", ecode="bad_file")
    entry: dict = {"file": os.path.relpath(os.path.realpath(path), root)}
    for k, lo, hi in (("ctx", 512, 1 << 20), ("parallel", 1, 64), ("ngl", 0, 999)):
        if a.get(k) is not None:
            try:
                entry[k] = max(lo, min(hi, int(a[k])))
            except (TypeError, ValueError):
                return err(400, f"{k} は数です", ecode="bad_value")
    _write_config(req["config"], lambda raw: raw.setdefault("models", {}).__setitem__(alias, entry))
    nodeagent.audit(cfg, "models_add", "ok", req.get("peer", ""), alias=alias)
    nodeagent.emit(cfg, "model_added", model=alias)
    return out(200, {"ok": True, "model": alias, **entry}, reload_models=True)


def op_models_remove(req: dict) -> dict:
    cfg = nodeagent.load_config(req["config"])
    a = req.get("args") or {}
    alias, delete_file = str(a.get("alias") or ""), bool(a.get("delete_file"))
    avail = nodeagent.available_models(cfg)
    if alias not in avail and alias not in cfg["models"]:
        return err(404, "そのモデルはありません", ecode="not_found")
    if alias in set(req.get("loaded") or []):
        return err(409, "読み込み中のモデルです。外してから", ecode="loaded")
    removed_file = ""
    if delete_file and alias in avail and avail[alias]["runtime"] in ("strata", "radiance"):
        return err(400, "strata・radiance のモデルはファイルを消しません（設定の項目だけ外します）", ecode="outside")
    if delete_file and alias in avail:
        root = _models_dir(cfg)
        f = avail[alias]["file"]
        if not _inside(f, root) or os.path.islink(f):
            return err(400, "models_dir の外のファイル・リンクは消しません", ecode="outside")
        os.unlink(f)
        removed_file = os.path.basename(f)
    if alias in cfg["models"]:
        _write_config(req["config"], lambda raw: (raw.get("models") or {}).pop(alias, None))
    nodeagent.audit(cfg, "models_remove", "ok", req.get("peer", ""), alias=alias, deleted=bool(removed_file))
    nodeagent.emit(cfg, "model_removed", model=alias, deleted=bool(removed_file))
    return out(200, {"ok": True, "model": alias, "deleted_file": removed_file}, reload_models=True)


# ---------------------------------------------------------------- モデルの取得と保存（modelcache.py・CONTRACT.md 2.3 節）
def _mc(req: dict):
    cfg = nodeagent.load_config(req["config"])
    modelcache.HOOKS["emit"] = lambda kind, **d: nodeagent.emit(cfg, kind, **d)
    modelcache.HOOKS["audit"] = lambda op, result, peer="", **d: nodeagent.audit(cfg, op, result, peer, **d)
    return cfg, modelcache.Ctx(cfg)


def _cache_op(fn):
    def wrapped(req: dict) -> dict:
        try:
            return fn(req)
        except modelcache.CacheError as e:
            return err(e.status, e.message, "refused", e.code)
    return wrapped


@_cache_op
def op_cache_state(req: dict) -> dict:
    cfg, ctx = _mc(req)
    return out(200, modelcache.state(ctx))


@_cache_op
def op_cache_remote(req: dict) -> dict:
    cfg, ctx = _mc(req)
    base = modelcache.settings(ctx)["share_url"]
    if not base:
        return err(409, "model-share の住所がありません", "refused", "no_share_url")
    return out(200, {"share_url": base, "units": modelcache.units(modelcache.fetch_listing(base))})


@_cache_op
def op_cache_settings(req: dict) -> dict:
    cfg, ctx = _mc(req)
    new = modelcache.save_settings(ctx, req.get("args") or {})
    nodeagent.audit(cfg, "cache_settings", "ok", req.get("peer", ""), keys=sorted((req.get("args") or {}).keys()))
    warn = ""
    try:
        modelcache.enforce(ctx, req.get("peer", ""))
    except modelcache.CacheError as e:
        warn = e.message
    return out(200, {"settings": new, "warning": warn})


@_cache_op
def op_cache_pin(req: dict) -> dict:
    cfg, ctx = _mc(req)
    a = req.get("args") or {}
    modelcache.set_pin(ctx, str(a.get("id") or ""), bool(a.get("pinned", True)))
    return out(200, {"ok": True})


@_cache_op
def op_cache_fetch(req: dict) -> dict:
    cfg, ctx = _mc(req)
    item = modelcache.enqueue(ctx, req.get("args") or {}, req.get("peer", ""))
    return out(202, {"accepted": True, "item": item})


@_cache_op
def op_cache_cancel(req: dict) -> dict:
    cfg, ctx = _mc(req)
    return out(200, {"cancelled": modelcache.cancel(ctx, str((req.get("args") or {}).get("item_id") or ""))})


@_cache_op
def op_cache_remove(req: dict) -> dict:
    cfg, ctx = _mc(req)
    freed = modelcache.remove_item(ctx, str((req.get("args") or {}).get("id") or ""), req.get("peer", ""))
    return out(200, {"ok": True, "freed_bytes": freed})


def op_fetch_worker(req: dict) -> dict:
    cfg, ctx = _mc(req)
    code = modelcache.worker_main(cfg, req.get("control"))
    return out(200, {"exit": code})


OPS = {"netinfo": op_netinfo, "update": op_update, "rollback": op_rollback, "power": op_power, "logs": op_logs, "diag": op_diag,
       "models_list": op_models_list, "models_add": op_models_add, "models_remove": op_models_remove,
       "cache_state": op_cache_state, "cache_remote": op_cache_remote, "cache_settings": op_cache_settings, "cache_pin": op_cache_pin,
       "cache_fetch": op_cache_fetch, "cache_cancel": op_cache_cancel, "cache_remove": op_cache_remove, "fetch_worker": op_fetch_worker}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    op = args[0] if args else ""
    if op not in OPS:          # 決まった名前だけ
        print(json.dumps(err(404, "そのような操作はありません")))
        return 2
    try:
        req = json.loads(sys.stdin.read() or "{}")
        res = OPS[op](req)
    except Exception as exc:  # noqa: BLE001 - 失敗は形を保って返す（鍵・本文は出さない）
        res = err(500, f"操作の処理が失敗しました: {exc.__class__.__name__}", "internal")
    sys.stdout.write(json.dumps(res, ensure_ascii=False))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
