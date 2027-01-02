#!/usr/bin/env python3
"""ControlDeck ノードの代理（SteamOS のゲーム用 PC・Ubuntu などの推論 PC 向け。標準ライブラリだけ・常駐は最小の芯だけ）。

機械の形（profile）: steamos（ゲーム用 PC。ゲーム・SteamShine の検出が入）か linux（推論 PC。検出は切）。
上流（upstream.mode）: llama-swap（代理が llama-swap と llama-server を起こす）か controldeck（同じ機械の ControlDeck のゲートウェイへ中継するだけ。ランタイムは起こさない）。

芯（常に動く・1 本の selectors の輪＋見張りの 1 本。接続ごとのスレッドは作らない）:
- 受付の口 1 つ（鍵つき・TLS）。/v1/* は手元の llama-swap（127.0.0.1）へ中継。busy のときは 503（X-Node-Busy）で断る。
- /status・/health・/control/events は芯が自分で答える（形は README.md「/status の形」）。
- ゲーム中・配信中（SteamShine）の見張り（/proc は poll_interval の 2 秒ごと・SteamShine の状態の口は 1 秒ごと）: busy にし、走っている依頼を中断し、llama-swap を止めて GPU と RAM を返す。
  終わって resume_delay（既定 120 秒）待ち、起こし直す。
- 子（llama-swap・llama-server）の見張り: 応答なし・落ちた・メモリの枯渇で子だけを起こし直す（繰り返すなら一定時間あきらめて知らせる）。
- systemd の見張り（Type=notify・WatchdogSec）へ ping。輪と見張りの両方が回っているときだけ送る。
- 最後に正常だった版（last-known-good）の印。ループのときの戻しは壊れた版のコードに頼らない別の台本（guard.sh）が行う。

必要時起動（芯に読み込まない）: 電源・更新・戻し・ログ・診断・モデルの管理は、要求が来たときだけ `agentops.py`（別のプロセス）を起こし、
終わったら閉じる。任意のシェルを動かす口は無い（決まった操作の名前だけを受ける）。
鍵は Authorization: Bearer <鍵>。設定には sha256 だけ保存する（鍵は genkey で 1 度だけ表示）。
"""
from __future__ import annotations

import errno
import gc
import json
import os
import re
import selectors
import signal
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gamedetect  # noqa: E402

__version__ = "0.8.1"  # 版の置き場はここ 1 か所（packaging/package.py と Release のタグ v<版> がこれを読む）
def _installed_version() -> str:
    """版のフォルダの VERSION（パッケージが書く。開発用の版 <版>-dev.<時刻> もここ）。無ければ __version__。"""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION"), encoding="utf-8") as f:
            v = f.read().strip()
        return v if v and len(v) <= 40 else __version__
    except OSError:
        return __version__


VERSION = _installed_version()
SCHEMA = "controldeck-node/1"
HERE = os.path.dirname(os.path.abspath(__file__))
# 必要時起動の操作もモジュールとして import して起こす（スクリプトの直接起動より最大の RSS が約 2 MB・起動が約 4 ms 小さい・docs/ISSUES.md #28）。HERE は argv[1]（絶対パス）
AGENTOPS_CODE = "import sys; sys.path.insert(0, sys.argv[1]); import agentops; sys.exit(agentops.main(sys.argv[2:]))"
HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "proxy-authorization", "proxy-authenticate", "host",
       "authorization", "content-length", "expect"}      # expect: 本文はもう受け取ってあるので、上流に 100 を言わせない
# SteamShine（Sunshine）の口は基準（既定 47989）からのずらし（src/network.cpp の map_port）: -5・0・+1・+2・+9・+10・+11・+21。mDNS 5353。
STEAMSHINE_OFFSETS = (-5, 0, 1, 2, 9, 10, 11, 21)
STEAMSHINE_BASE = 47989
# ControlDeck は loopback でもこの見出しが無いと鍵を求める（security/localhost.py の is_loopback。ブラウザ経由の CSRF を塞ぐ印）。
# 代理は依頼者の鍵を自分で確かめたうえで、上流へはこの印を自分で付ける（依頼者が送った同名の見出しは捨てる）。
CD_LOCAL_HEADER = ("X-Requested-With", "ControlDeck")
# 中継する依頼は全部「機密の印」を付ける（gateway.py の CONFIDENTIAL_HEADER）。ゲートウェイはこの印があると cloud: と RunPod へ出さず、
# 手元のノードだけで処理する。ノードを「手元の LLM」として登録した司令塔の守る資料が、この中継からクラウドへ出ないための最後の層。
CD_CONFIDENTIAL_HEADER = ("X-Control-Deck-Confidential", "1")
CD_SET_HEADERS = (CD_LOCAL_HEADER, CD_CONFIDENTIAL_HEADER)
# controldeck の中継で通す口（ControlDeck のゲートウェイ models_mgmt/gateway.py の /v1/*。モデル名は英数字と ._:- だけ）。
# /v1/lend/* は Add-on の貸し借り（ControlDeck の docs/addon-lending.md）。貸してよい相手・物は ControlDeck が専用の見出しの値で確かめる。
CD_PATHS = re.compile(r"/v1/(models(/[A-Za-z0-9][A-Za-z0-9._:-]{0,127}/load)?|status|embeddings|rerank|audio/transcriptions|audio/speech|node|chat/completions"
                      r"|lend(/[A-Za-z0-9][A-Za-z0-9._:-]{0,127}){1,5})")
OPS_MAX = 2                      # 同時に起こす操作の処理の上限
HEAD_MAX = 16 * 1024
# 本文の上限。貸し借りの 1 回は 4 MiB まで（ControlDeck の CHUNK_LIMIT）
BODY_MAX = {"/v1/lend/": 8 * 1024 * 1024, "/v1": 64 * 1024 * 1024, "/control": 64 * 1024}
BUFFER_MAX = 64 * 1024 * 1024    # 本文を溜めるのは全部の依頼を合わせてここまで（unit の MemoryMax=128M に収める）
BUFFER_SMALL = 256 * 1024        # これより小さい本文は、溜めている量を問わず受ける
CONNS_MAX = 256                  # 同時の接続の上限（中継は 1 本で fd を 2 つ使う。systemd の既定の上限 1024 に当てない）
LEND_MAX = 128                   # 貸し借りの中継の上限。待つ要求（?wait=）がたまっても、推論と /health・/status の分を残す
OUT_HIGH = 256 * 1024            # 依頼者へ書き切れていない分がこれを超えたら上流の読みを止める（大きなバッファを持たない）

PROFILES = ("steamos", "linux")
UPSTREAM_MODES = ("llama-swap", "controldeck")
# 機械の形ごとの既定（設定ファイルの値が優先）。linux はゲームも SteamShine も見ない（設定で入にできる）
PROFILE_DEFAULTS: dict = {
    "steamos": {},
    "linux": {"kind": "linux-vulkan", "node_id": "linux-pc", "game": {"enabled": False}, "steamshine": {"enabled": False}},
}

DEFAULTS: dict = {
    "node_id": "steamos-pc",
    "profile": "steamos",                     # steamos | linux（install.sh は /etc/os-release の ID で選ぶ）
    "kind": "steamos-vulkan",                 # steamos-vulkan | steamos-rocm | linux-rocm | linux-vulkan | linux-cuda
    # 上流。llama-swap = 代理が llama-swap を起こす。controldeck = 同じ機械の ControlDeck のゲートウェイへ /v1/* を中継するだけ
    # （ゲートウェイは loopback から鍵が要らないので鍵は持たない。url は loopback の http だけ）
    "upstream": {"mode": "llama-swap", "url": "http://127.0.0.1:8765/api/v1/llm/v1", "probe_timeout_s": 2.0},
    "listen_host": "0.0.0.0",
    "listen_port": 8791,
    "tls": "self-signed",                     # self-signed | off（off は loopback か trusted_tunnel=true のときだけ）
    "trusted_tunnel": False,                  # WireGuard/Tailscale の中だけで聞くとき true（TLS なしを許す）
    "allowed_peers": [],                      # 許す接続元の CIDR の並び（例 ["192.168.68.200/32", "100.64.0.0/10"]）。空は絞らない。loopback は常に許す
    "state_dir": "~/.local/share/controldeck-node",
    "allow_introductions": True,              # 機器が別の機器を紹介してよいか（紹介の口は次の版。いまは表示だけ）
    "ctl_sock": "",                           # 手元の操作口（unix socket）。空なら $XDG_RUNTIME_DIR/controldeck-node/ctl.sock（無ければ state_dir/run/ctl.sock）
    "api_key_sha256": "",
    "poll_interval": 2.0,
    "resume_delay": 120.0,
    "enter_polls": 2,                         # 何回続けて見えたら「ゲーム中」にするか
    "start_timeout": 600.0,                   # モデルの読み込みの上限
    "stop_timeout": 15.0,
    # ゲーム・配信に GPU を明け渡す手順（検出から SIGKILL まで）。推論の子に保存すべき状態は無い（プロセスが終われば VRAM は戻る）
    "yield": {"scan_s": 0.5, "unload_timeout_s": 0.5, "term_wait_s": 1.0},
    "gpu_vendor": "auto",
    "upstream_timeout": 3600,
    "lkg_after_s": 300,                       # この時間、芯が健康に回り続けたら「最後に正常だった版」とする
    "game": {"enabled": True, "ignore_app_ids": [], "extra_game_patterns": [], "steam_library_dirs": ["~/.local/share/Steam/steamapps"],
             "fdinfo": {"enabled": False, "min_vram_mb": 1024, "exclude_comm": []}},
    # SteamShine（同じ PC の配信のホスト）: 配信中はゲーム中と同じに扱う。serverinfo は SteamShine が動いているときだけ 10 秒に 1 回
    # 状態の口（https://127.0.0.1:<conf の port+1>/api/steamshine/v1/host/activity）が読めればそれが正本。読めないときだけ serverinfo。
    "steamshine": {"enabled": True, "serverinfo_url_port": 47989, "conf": "~/.config/steamshine/sunshine.conf",
                   "activity_timeout_s": 1.5, "activity_poll_s": 1.0},
    # 子の見張り: 応答なしが続いた・メモリが枯れた・落ちたら子だけ起こし直す。window の中で max_restarts を超えたら window だけあきらめる
    "child": {"health_fail_limit": 5, "min_mem_available_mb": 768, "max_restarts": 3, "restart_window_s": 600, "scope": True,
              "memory_max": ""},
    # 遠隔の操作（ペア済みの鍵だけ）。決まった操作だけを受ける。開発用の署名なしの更新は、ここを true にした機械だけ
    "remote_ops": {"power": True, "update": True, "logs": True, "models": True, "allow_dev_unsigned": False, "max_package_mb": 16},
    # llama-swap（MIT）を llama-server の前に置き、モデル名で読み込み・入れ替えをさせる。自前では入れ替えを書かない。
    "swap": {"binary": "~/controldeck-node/bin/llama-swap", "port": 8792,
             "hold_seconds": 300,                # 切り替えた直後に保つ時間。この間の別モデルの依頼は busy_switching で断る
             "switch_wait": 600,                 # 切り替え中の依頼を待たせる上限（秒）
             "preload": "",                      # 起動（復帰）後に先に読み込むモデル。済むまで busy=loading
             "switch_cost_seconds": 60,          # /status の switch_cost の目安（実測で直す）
             "ttl": 600,                         # 使われないモデルを外すまでの秒（VRAM と RAM を返す）。0 は外さない
             "concurrency_factor": 2,            # モデルごとの concurrencyLimit = slots × この値（0.7.2）。超えた分は 429 でなく推論器の中で順番待ち
             "concurrency_min": 10,              # slots が分からない・小さいときの下限（llama-swap の既定 defaultConcurrencyLimit=10 より下げない）
             "start_port": 5800,                 # llama-server に割り当てる口の始まり（SteamShine の 47984〜48010 と重ならない）
             "extra_yaml": ""},                  # llama-swap の設定へそのまま足す（matrix で複数同時など）
    # mmap で読む（--no-mmap・--mlock は既定で使わない。RAM に全部載せない）
    "llama": {"binary": "~/controldeck-node/llama.cpp/build/bin/llama-server", "parallel": 2, "ctx": 16384, "ngl": 99,
              "extra_args": []},
    # strata（llama.cpp 以外のランタイム）。models の項目に "runtime": "strata" を書くと llama-swap の cmd を strata の形で作る（CONTRACT.md 2.2 節）
    "strata": {"port_arg": "--port"},            # 口を渡す引数の名前（実機で確かめて直す）。代理が port_arg と ${PORT} を足す
    # radiance（podman のコンテナ）。models の項目に "runtime": "radiance" を書く（CONTRACT.md 2.2 節）。podman は空なら PATH から探す（絶対パスで指定も可）
    "radiance": {"podman": ""},
    # モデルの取得と保存（0.7.0〜・modelcache.py）。model-share の住所は ControlDeck が /control/cache/settings で送る（画面でも変えられる）。
    # ここは既定。実行中に変えた値は state_dir/modelcache/settings.json（CONTRACT.md 2.3 節）。
    "modelcache": {},
    "models_dir": "~/controldeck-node/models",   # *.gguf は全部「置いてあるモデル」（別名はファイル名）
    # 別名 → llama.cpp: {"file", "ctx", "parallel", "ngl", "extra_args"}（上書き）／ strata: {"runtime": "strata", "exe", "args", "env", "cwd"?, "port_arg"?}
    # ／ radiance: {"runtime": "radiance", "image"（@sha256: 必須）, "model_dir", "config", "port", "name"?, "slots"?, "network"?}
    "models": {},
}


def deep_merge(base: dict, over: dict) -> dict:
    """入れ子の dict も写す（DEFAULTS を共有しない）。"""
    out = {k: deep_merge(v, {}) if isinstance(v, dict) else (list(v) if isinstance(v, list) else v) for k, v in base.items()}
    for k, v in over.items():
        out[k] = deep_merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def load_config(path: str | os.PathLike) -> dict:
    p = os.path.expanduser(str(path))
    raw = {}
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            raw = json.load(f)
    prof = raw.get("profile", DEFAULTS["profile"])
    cfg = deep_merge(deep_merge(DEFAULTS, PROFILE_DEFAULTS.get(prof, {})), raw)
    cfg["_config_path"] = p
    return cfg


def is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "::1", "localhost")


def listen_hosts(cfg: dict) -> list[str]:
    """listen_host は文字列 1 つか、その並び。常に並びで返す（重複は 1 つに）。"""
    v = cfg.get("listen_host")
    items = [v] if isinstance(v, str) else list(v or [])
    out: list[str] = []
    for h in items:
        if isinstance(h, str) and h.strip() and h.strip() not in out:
            out.append(h.strip())
    return out


def open_listener(host: str, port: int) -> socket.socket:
    """待ち受けの口。IP_FREEBIND（IPv6 は IPV6_FREEBIND）で、まだ住所が無くても（Tailscale がログインの直後で未接続など）bind できる。"""
    v6 = ":" in host
    s = socket.socket(socket.AF_INET6 if v6 else socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            if v6:
                s.setsockopt(socket.IPPROTO_IPV6, 78, 1)    # IPV6_FREEBIND
            else:
                s.setsockopt(socket.IPPROTO_IP, 15, 1)      # IP_FREEBIND
        except OSError:
            pass                                             # FREEBIND の無い環境は、住所があるときだけ bind できる（失敗は再試行）
        s.bind((host, port))
        s.listen(64)
    except OSError:
        s.close()
        raise
    return s


def parse_peers(entries) -> list:
    """allowed_peers（CIDR の文字列の並び）→ ip_network の並び。空なら ipaddress を読まない（芯のメモリ）。形が悪ければ ValueError。"""
    if not entries:
        return []
    import ipaddress
    if not isinstance(entries, (list, tuple)):
        raise ValueError("allowed_peers は CIDR の並びです")
    return [ipaddress.ip_network(str(e).strip(), strict=False) for e in entries]


def peer_allowed(host: str, nets: list) -> bool:
    """接続元の IP が許されるか。loopback は常に許す。nets が空なら絞らない。IPv4 の写像（::ffff:a.b.c.d）は IPv4 として見る。読めない IP は断る。"""
    if not nets:
        return True
    import ipaddress
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return True
    return any(ip.version == n.version and ip in n for n in nets)


def upstream_target(cfg: dict) -> tuple[int, str]:
    """controldeck の上流の (口, パスの前置き)。url は loopback の http だけ（外へ出さない）。不正なら ValueError。"""
    from urllib.parse import urlsplit

    u = urlsplit(str(cfg["upstream"]["url"]))
    if u.scheme != "http" or u.hostname not in ("127.0.0.1", "localhost", "::1") or u.query or u.fragment:
        raise ValueError("upstream.url は loopback の http だけです（例 http://127.0.0.1:8765/api/v1/llm/v1）")
    return (u.port or 80), u.path.rstrip("/")


def steamshine_base_port(conf_path: str, default: int = STEAMSHINE_BASE) -> int:
    """sunshine.conf の port（基準の口）。読めなければ default。"""
    base = default
    try:
        with open(os.path.expanduser(conf_path), encoding="utf-8", errors="replace") as f:
            for line in f:
                k, _, v = line.partition("=")
                if k.strip() == "port" and v.strip().isdigit():
                    base = int(v.strip())
    except OSError:
        pass
    return base


def steamshine_ports(conf_path: str) -> set[int]:
    """SteamShine の口（設定 port = N があればそれを基準に）。読めなければ既定の基準。"""
    base = steamshine_base_port(conf_path)
    return {base + o for o in STEAMSHINE_OFFSETS} | {5353}


def validate_config(cfg: dict) -> list[str]:
    problems = []
    if not cfg["api_key_sha256"]:
        problems.append("鍵がありません（nodeagent.py genkey で作る）")
    hosts = listen_hosts(cfg)
    if not hosts:
        problems.append("listen_host がありません（文字列か、その並び）")
    if cfg["tls"] == "off" and not (all(is_loopback(h) for h in hosts) or cfg["trusted_tunnel"]):
        problems.append("TLS なしで聞けるのは loopback か trusted_tunnel=true（WireGuard/Tailscale の中）のときだけ")
    try:
        parse_peers(cfg.get("allowed_peers"))
    except ValueError as exc:
        problems.append(f"allowed_peers の形が正しくありません（CIDR の並び）: {exc}")
    if cfg.get("profile") not in PROFILES:
        problems.append(f"profile は {' か '.join(PROFILES)} のどちらかです")
    mode = cfg["upstream"].get("mode")
    if mode not in UPSTREAM_MODES:
        problems.append(f"upstream.mode は {' か '.join(UPSTREAM_MODES)} のどちらかです")
    if mode == "controldeck":
        try:
            upstream_target(cfg)
        except ValueError as exc:
            problems.append(str(exc))
    # モデルが 0 個でも芯は起動する（モデルは後から置ける）。無いことは /diag の warnings と状態 not_installed に出す
    reserved = steamshine_ports(cfg["steamshine"]["conf"])
    ports = [("listen_port", cfg["listen_port"])] + ([("swap.port", cfg["swap"]["port"])] if mode != "controldeck" else [])
    for name, port in ports:
        if int(port or 0) in reserved:
            problems.append(f"{name}={port} は SteamShine の口と重なります（{sorted(reserved)} を避ける）")
    if mode != "controldeck" and cfg["listen_port"] and cfg["listen_port"] == cfg["swap"]["port"]:
        problems.append("listen_port と swap.port が同じです")
    return problems


RUNTIMES = ("llama.cpp", "strata", "radiance")
STRATA_ENV_RE = re.compile(r"^(STRATA|HIP|ROCR|HSA|ROCM|AMD|MIOPEN|GPU)_[A-Z0-9_]*$")     # strata に渡してよい環境変数の名前（ほかは断る）
_UNSAFE_RE = re.compile(r"[\x00-\x20\x7f\"'`\\$]")        # 空白・改行・制御文字・引用符・バッククォート・バックスラッシュ・$（llama-swap の ${} 展開）


def model_runtime(m: dict) -> str:
    return str(m.get("runtime") or "llama.cpp")


def _safe(v) -> bool:
    return isinstance(v, str) and v != "" and not _UNSAFE_RE.search(v)


def strata_spec(cfg: dict, m: dict) -> tuple[dict | None, list[str]]:
    """strata の項目を検めて {exe, args, env, cwd, port_arg, ctx, run_config} にする。shell を通さないので、空白・引用符・改行・$ を含む値は断る。
    既定の形は control（Strata の components/control/<版> の絶対パス）と run_config（JSON の絶対パス）で、代理が
    exe=<control>/python/bin/python3・args=serve/server.py --engine strata --config <run_config> --host 127.0.0.1 --no-api-key --offline・cwd=<control>・env PYTHONPATH=<control> を組む
    （実機の確認 2026-12-19: エンジンを直接でなく control の Python サーバーを起こす）。control が無いときは exe（絶対パス）・args を直に書ける。
    exe・cwd は設定に書かれた絶対パスだけ（PATH から探さない）。env の名前は STRATA_* HIP_* ROCR_* HSA_* ほかの許す接頭辞と、値が cwd と同じ PYTHONPATH だけ。
    --no-api-key は待ち受けが 127.0.0.1 のときだけ許す。"""
    probs: list[str] = []
    control = m.get("control")
    run_config = ""
    cwd = m.get("cwd")
    if control:
        control = os.path.expanduser(str(control))
        run_config = os.path.expanduser(str(m.get("run_config") or ""))
        if not (os.path.isabs(control) and _safe(control)):
            probs.append("control は空白・引用符のない絶対パスです")
        if not (os.path.isabs(run_config) and _safe(run_config)):
            probs.append("run_config は空白・引用符のない絶対パス（JSON）です")
        exe = os.path.join(control, "python", "bin", "python3")
        cwd = control
    else:
        exe = os.path.expanduser(str(m.get("exe") or ""))
        if not (os.path.isabs(exe) and _safe(exe)):
            probs.append("exe は空白・引用符のない絶対パス（設定に書いた物だけ。PATH からは探さない）")
    raw = m.get("args", [])
    args = raw.split() if isinstance(raw, str) else raw
    if not isinstance(args, list) or not all(isinstance(a, (str, int, float)) and not isinstance(a, bool) for a in args):
        probs.append("args は文字列の並びです")
        args = []
    args = [str(a) for a in args]
    if [a for a in args if not _safe(a)]:
        probs.append("args に空白・引用符・改行・バックスラッシュ・$ を含む値があります（shell を通さないので断ります）")
    port_arg = str(m.get("port_arg") or cfg.get("strata", {}).get("port_arg") or "--port")
    if not (port_arg.startswith("-") and _safe(port_arg)):
        probs.append("port_arg は - で始まる空白のない文字列です")
    elif any(a == port_arg or a.startswith(port_arg + "=") for a in args):
        probs.append(f"args に {port_arg} を書かないでください（代理が足します）")
    if control:
        if any(a == "--host" or a.startswith("--host=") for a in args):
            probs.append("control の形では --host は代理が 127.0.0.1 を渡します（args に書かない）")
        args = ["serve/server.py", "--engine", "strata", "--config", run_config, "--host", "127.0.0.1", "--no-api-key", "--offline"] + args
    elif "--no-api-key" in args:
        hosts = [args[i + 1] for i, a in enumerate(args[:-1]) if a == "--host"] + [a[7:] for a in args if a.startswith("--host=")]
        if hosts != ["127.0.0.1"]:
            probs.append("--no-api-key は --host 127.0.0.1 のときだけ許します")
    env_raw = m.get("env") or {}
    if isinstance(env_raw, list):
        try:
            env_raw = dict(str(e).split("=", 1) for e in env_raw)
        except ValueError:
            probs.append("env は NAME=VALUE の並びか辞書です")
            env_raw = {}
    env: list[str] = []
    if not isinstance(env_raw, dict):
        probs.append("env は辞書です")
        env_raw = {}
    if control:
        env_raw = {**env_raw, "PYTHONPATH": control}
    if cwd:
        cwd = os.path.expanduser(str(cwd))
        if not (os.path.isabs(cwd) and _safe(cwd)):
            probs.append("cwd は空白・引用符のない絶対パスです")
    for k, v in env_raw.items():
        if k == "PYTHONPATH":
            if not cwd or str(v) != cwd:
                probs.append("env PYTHONPATH は値が cwd（control のフォルダ）と同じときだけ許します")
            else:
                env.append(f"PYTHONPATH={v}")
        elif not STRATA_ENV_RE.match(str(k)):
            probs.append(f"env {str(k)[:40]} は許す名前（STRATA_・HIP_・ROCR_・HSA_ など）ではありません")
        elif isinstance(v, bool) or not isinstance(v, (str, int, float)) or not _safe(str(v)):
            probs.append(f"env {k} の値は空白・引用符・改行・$ のない文字列か数です")
        else:
            env.append(f"{k}={v}")
    ctx = 0
    for i, a in enumerate(args[:-1]):
        if a == "--max-context" and args[i + 1].isdigit():
            ctx = int(args[i + 1])
    if probs:
        return None, probs
    return {"exe": exe, "args": args, "env": env, "cwd": cwd or "", "port_arg": port_arg, "ctx": ctx, "run_config": run_config}, []


def _proxy_port(url) -> int | None:
    """/running の proxy（http://127.0.0.1:58xx）の口。127.0.0.1・localhost 以外・形の違う物は None（外へ読みに行かない）。"""
    if not isinstance(url, str):
        return None
    m = re.fullmatch(r"https?://(?:127\.0\.0\.1|localhost):(\d{2,5})/?", url.strip())
    return int(m.group(1)) if m and 0 < int(m.group(1)) < 65536 else None


# 書き込み先の項目（無くてよい。初回はまだ無い）。判定の「在るべき入力」から除く（0.5.1・#34）
_OUTPUT_KEYS = frozenset({"log", "logs", "log_file", "logfile", "log_path", "log_dir", "pid", "pidfile", "pid_file", "state", "state_file",
                          "state_dir", "output", "output_dir", "out", "out_file", "cache_dir", "stats_file", "trace_file"})


def _is_output_key(k) -> bool:
    k = str(k).lower().replace("-", "_")
    return k in _OUTPUT_KEYS or k.endswith(("_log", "_log_file", "_pid_file", "_output_dir", "_out_file"))


def _json_paths(o, out: list[str], depth: int = 0) -> None:
    """JSON の中の絶対パスの形の文字列（/ で始まる）を集める（読むだけ）。log・pid・出力先などの書き込み先の項目は除く。"""
    if depth > 12:
        return
    if isinstance(o, str):
        if o.startswith("/"):
            out.append(o)
    elif isinstance(o, dict):
        for k, v in o.items():
            if not _is_output_key(k):
                _json_paths(v, out, depth + 1)
    elif isinstance(o, list):
        for v in o:
            _json_paths(v, out, depth + 1)


def strata_missing(spec: dict) -> list[str]:
    """strata の部品で置かれていない物。exe（実行できること）と、args の中の絶対パスの値（--pack・--native・--ple-gguf など。--opt=/path の形も）、
    run_config の JSON の中の絶対パスの値（native・pack・expert-profile・tokenizer・mmproj など。JSON は読むだけ）。"""
    miss = [] if os.access(spec["exe"], os.X_OK) else [spec["exe"]]
    paths = []
    skip = False        # --log-file X のように書き込み先を次の引数で渡す形も除く
    for a in spec["args"]:
        if skip:
            skip = False
            continue
        if a.startswith("-"):
            opt, eq, val = a.partition("=")
            if _is_output_key(opt.lstrip("-")):
                skip = not eq
                continue
            paths.append(val if eq else a)
        else:
            paths.append(a)
    if spec.get("run_config"):
        rc = spec["run_config"]
        try:
            with open(rc, encoding="utf-8") as f:
                data = json.loads(f.read(1 << 20))
            _json_paths(data, paths)
        except OSError:
            miss.append(rc)
        except ValueError:
            miss.append(rc + "（JSON として読めない）")
    seen = set(miss)
    for v in paths:
        if v.startswith("/") and v not in seen and not os.path.exists(v):
            seen.add(v)
            miss.append(v)
    if spec["cwd"] and not os.path.isdir(spec["cwd"]):
        miss.append(spec["cwd"])
    return miss


def strata_models(cfg: dict) -> dict[str, dict]:
    """設定の strata の項目ぜんぶ。別名 → {spec, problems, missing}（使えるのは problems も missing も空の物）。"""
    out: dict[str, dict] = {}
    for alias, m in cfg["models"].items():
        if model_runtime(m) == "strata":
            spec, probs = strata_spec(cfg, m)
            out[alias] = {"spec": spec, "problems": probs, "missing": strata_missing(spec) if spec else []}
    return out


# ---------------------------------------------------------------- radiance（podman のコンテナ。0.6.0）
RADIANCE_PREFIX = "cdnode-radiance-"
RADIANCE_LABEL = "io.controldeck.node=1"                 # 代理が起こしたコンテナの印（前回の残りの片付けはこの印と名前の接頭辞の両方が合う物だけ）
_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:-]{0,200}@sha256:[0-9a-f]{64}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
_IMAGE_OK: dict[str, bool] = {}                           # 像が手元にあるか（tick の確認が更新。available_models は読むだけ・podman を起こさない）


def podman_bin(cfg: dict) -> str:
    """podman の実行ファイル。設定 radiance.podman（絶対パス）か PATH。無ければ空。"""
    p = os.path.expanduser(str(cfg.get("radiance", {}).get("podman") or ""))
    if p:
        return p if os.path.isabs(p) and os.access(p, os.X_OK) else ""
    return _which("podman")


def _podman(cfg: dict, args: list[str], timeout: float = 10.0) -> int:
    """podman を配列の引数で実行（shell なし）。終了コード。起こせない・時間切れは -1。"""
    import subprocess

    exe = podman_bin(cfg)
    if not exe:
        return -1
    try:
        return subprocess.run([exe, *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout).returncode
    except (OSError, subprocess.SubprocessError):
        return -1


def _abs_safe(v) -> bool:
    """shell・-v の区切りに使えない文字（空白・引用符・$・: ・,）のない絶対パスか。"""
    return isinstance(v, str) and os.path.isabs(v) and _safe(v) and not any(c in v for c in ":,") and ".." not in v.split("/")


def radiance_spec(cfg: dict, alias: str, m: dict, taken: set | None = None) -> tuple[dict | None, list[str]]:
    """radiance の項目を検めて {image, model_dir, config, port, name, slots, network, ctx, yaml_*} にする。値は shell を通さない配列の引数になるので
    空白・引用符・$・改行・相対パス・digest の無い像は断る。名前は cdnode-radiance- で始まる物だけ（kill・rm を他のコンテナへ向けさせない）。"""
    probs: list[str] = []
    image = m.get("image")
    if not (isinstance(image, str) and _IMAGE_RE.match(image)):
        probs.append("image は <像>@sha256:<64 桁の 16 進> の形（digest 固定）だけです")
    md, conf = m.get("model_dir"), m.get("config")
    md = os.path.expanduser(md) if isinstance(md, str) else md
    conf = os.path.expanduser(conf) if isinstance(conf, str) else conf
    if not _abs_safe(md):
        probs.append("model_dir は空白・引用符・$・: ・, のない絶対パスです")
    if not _abs_safe(conf):
        probs.append("config は空白・引用符・$・: ・, のない絶対パス（YAML）です")
    port = m.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
        probs.append("port は 1024〜65535 の整数です（127.0.0.1 の口）")
    else:
        if port in steamshine_ports(cfg["steamshine"]["conf"]):
            probs.append(f"port={port} は SteamShine の口と重なります")
        if port in (cfg.get("listen_port"), cfg["swap"]["port"]):
            probs.append(f"port={port} は代理・llama-swap の口と重なります")
    name = m.get("name")
    if name is None:
        name = RADIANCE_PREFIX + alias
    if not (isinstance(name, str) and _NAME_RE.match(name) and name.startswith(RADIANCE_PREFIX)):
        probs.append(f"name は {RADIANCE_PREFIX} で始まる英数字と ._- の名前です（既定は {RADIANCE_PREFIX}<別名>）")
    slots = m.get("slots", 1)
    if isinstance(slots, bool) or not isinstance(slots, int) or not 1 <= slots <= 256:
        probs.append("slots は 1〜256 の整数です（Radiance の max-num-seqs と同じ値）")
    network = m.get("network")
    if network is not None and not (isinstance(network, str) and _NAME_RE.match(network)):
        probs.append("network は英数字と ._- の名前です")
    if taken is not None and not probs:
        for k, v in (("port", port), ("name", name)):
            if (k, v) in taken:
                probs.append(f"{k}={v} が別の radiance の項目と重なります")
    if probs:
        return None, probs
    spec = {"image": image, "model_dir": md.rstrip("/") or "/", "config": conf, "port": port, "name": name, "slots": slots, "network": network,
            "ctx": 0, "yaml_slots": None, "yaml_port": None}
    try:                                      # 設定の YAML は読むだけ（max-model-len と、slots・port が合っているかの確認用）
        with open(conf, encoding="utf-8", errors="replace") as f:
            txt = f.read(1 << 20)
        for key, k2 in (("max-model-len", "ctx"), ("max-num-seqs", "yaml_slots"), ("port", "yaml_port")):
            mm = re.search(r"^\s*" + key + r"\s*:\s*(\d+)\s*(?:#.*)?$", txt, re.M)
            if mm:
                spec[k2] = int(mm.group(1))
    except OSError:
        pass
    return spec, []


def radiance_cmd(cfg: dict, spec: dict) -> list[str]:
    """podman run の引数の並び（shell を通さない）。127.0.0.1 の口だけ・取得しない・名前を固定して前回の残りは置き換える。"""
    cmd = [podman_bin(cfg) or "podman", "run", "--pull", "never", "--rm", "--replace", "--name", spec["name"], "--label", RADIANCE_LABEL]
    if spec["network"]:
        cmd += ["--network", spec["network"]]
    p = spec["port"]
    cmd += ["-p", f"127.0.0.1:{p}:{p}", "--init", "--ulimit", "host", "--device", "/dev/kfd", "--device", "/dev/dri",
            "-v", f"{spec['model_dir']}:/models:ro", "-v", f"{os.path.dirname(spec['config'])}:/conf:ro",
            spec["image"], "--config", "/conf/" + os.path.basename(spec["config"])]
    return cmd


def radiance_missing(cfg: dict, spec: dict) -> list[str]:
    """radiance の部品で足りない物（podman・model_dir・config・像）。像は tick が更新した確認の結果（まだ確かめていなければ在る扱い）。"""
    miss = [] if podman_bin(cfg) else ["podman"]
    if not os.path.isdir(spec["model_dir"]):
        miss.append(spec["model_dir"])
    if not os.path.isfile(spec["config"]):
        miss.append(spec["config"])
    if not miss[:1] == ["podman"] and not _IMAGE_OK.get(spec["image"], True):
        miss.append("image:" + spec["image"])
    return miss


def refresh_radiance_images(cfg: dict) -> None:
    """設定の radiance の像が手元にあるか（podman image exists）を確かめて覚える。呼ぶのは tick の部品の確認（10 秒に 1 回）と必要時起動の診断だけ。"""
    refs = {m["image"] for m in cfg["models"].values() if model_runtime(m) == "radiance" and isinstance(m.get("image"), str) and _IMAGE_RE.match(m["image"])}
    for ref in refs:
        _IMAGE_OK[ref] = bool(podman_bin(cfg)) and _podman(cfg, ["image", "exists", ref], 10.0) == 0
    for ref in set(_IMAGE_OK) - refs:
        del _IMAGE_OK[ref]


def radiance_models(cfg: dict) -> dict[str, dict]:
    """設定の radiance の項目ぜんぶ。別名 → {spec, problems, missing}（使えるのは problems も missing も空の物）。"""
    out: dict[str, dict] = {}
    taken: set = set()
    for alias, m in cfg["models"].items():
        if model_runtime(m) == "radiance":
            spec, probs = radiance_spec(cfg, alias, m, taken)
            if spec:
                taken |= {("port", spec["port"]), ("name", spec["name"])}
            out[alias] = {"spec": spec, "problems": probs, "missing": radiance_missing(cfg, spec) if spec else []}
    return out


def radiance_names(cfg: dict) -> list[str]:
    """設定の radiance のコンテナ名（値が正しい項目だけ。部品が無くても入る）。"""
    return [v["spec"]["name"] for v in radiance_models(cfg).values() if v["spec"]]


def radiance_kill_start(cfg: dict) -> list:
    """設定の全コンテナへ `podman kill <name>`（猶予なし）を並べて始める（待たない）。Popen の並び。無い名前への kill の失敗は構わない。"""
    import subprocess

    exe = podman_bin(cfg)
    procs = []
    for name in radiance_names(cfg) if exe else []:
        try:
            procs.append(subprocess.Popen([exe, "kill", name], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        except OSError:
            pass
    return procs


def radiance_rm(cfg: dict) -> None:
    """設定の全コンテナを `podman rm -f` で片付ける（--rm で消えていれば何も起きない）。"""
    for name in radiance_names(cfg):
        _podman(cfg, ["rm", "-f", "-t", "0", name], 10.0)


def radiance_sweep(cfg: dict) -> None:
    """前回の残りを片付ける。代理が起こした物（印のラベルと cdnode-radiance- の名前の両方）だけを kill → rm -f。radiance の項目が無ければ何もしない（podman を起こさない）。"""
    import subprocess

    exe = podman_bin(cfg)
    if not exe or not any(model_runtime(m) == "radiance" for m in cfg["models"].values()):
        return
    try:
        res = subprocess.run([exe, "ps", "-a", "--filter", f"label={RADIANCE_LABEL}", "--format", "{{.Names}}"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, text=True)
    except (OSError, subprocess.SubprocessError):
        return
    for name in res.stdout.split():
        if name.startswith(RADIANCE_PREFIX) and _NAME_RE.match(name):
            _podman(cfg, ["kill", name], 10.0)
            _podman(cfg, ["rm", "-f", "-t", "0", name], 10.0)


def available_models(cfg: dict) -> dict[str, dict]:
    """置いてあるモデル。別名 → {runtime, file, ctx, parallel, extra_args}。models_dir の *.gguf（別名はファイル名・llama.cpp）と設定の models。
    strata の項目は部品（exe と args の中のパス）が揃い、値が安全なときだけ入る（file は exe のパス）。"""
    out: dict[str, dict] = {}
    d = os.path.expanduser(cfg["models_dir"])
    base = {"runtime": "llama.cpp", "ctx": cfg["llama"]["ctx"], "parallel": cfg["llama"]["parallel"], "extra_args": []}
    try:
        names = sorted(n for n in os.listdir(d) if n.endswith(".gguf"))
    except OSError:
        names = []
    for n in names:
        out[n[:-5]] = {**base, "file": os.path.join(d, n)}
    for alias, m in cfg["models"].items():
        rt = model_runtime(m)
        if rt == "strata":
            out.pop(alias, None)         # 同じ名前の *.gguf が llama.cpp で黙って代わりに動かないように
            spec, probs = strata_spec(cfg, m)
            if spec and not strata_missing(spec):
                out[alias] = {"runtime": "strata", "file": spec["exe"], "ctx": spec["ctx"], "parallel": 1, "extra_args": [], "strata": spec}
            continue
        if rt == "radiance":
            out.pop(alias, None)
            spec, probs = radiance_spec(cfg, alias, m)
            if spec and not radiance_missing(cfg, spec):
                out[alias] = {"runtime": "radiance", "file": spec["config"], "ctx": spec["ctx"], "parallel": spec["slots"], "extra_args": [], "radiance": spec}
            continue
        if rt != "llama.cpp":
            continue
        f = os.path.expanduser(m.get("file", "")) if m.get("file") else ""
        if f and not os.path.isabs(f):
            f = os.path.join(d, f)
        if f and os.path.exists(f):
            out[alias] = {**base, **m, "runtime": "llama.cpp", "file": f}
    return out


INFER_ROLES = ("embedding", "reranker", "asr", "tts")


def model_infer_role(m: dict) -> str:
    """埋め込み・reranker・音声認識・音声合成の役（設定の role。llama.cpp は extra_args の --embedding・--reranking からも）。チャットの一覧には出さない。"""
    r = str(m.get("role") or "")
    if r in INFER_ROLES:
        return r
    args = [str(a) for a in (m.get("extra_args") or [])]
    if any(a in ("--embedding", "--embeddings") for a in args):
        return "embedding"
    if any(a in ("--reranking", "--rerank") for a in args):
        return "reranker"
    return ""


def concurrency_limit(cfg: dict, m: dict) -> int:
    """llama-swap のモデルごとの concurrencyLimit（0.7.2）。未指定だと llama-swap は 10 で、超えた分を 429 で返す（2026-12-20 に TaleForge の並列 8 で 258 回）。
    slots（並列）× concurrency_factor（既定 2）。ただし concurrency_min（既定 10）より下げない（slots が分からない strata などは 10）。モデルの項目の concurrency_limit（1〜1024）で直に指定もできる。"""
    sw = cfg["swap"]
    try:
        slots = max(1, int(m.get("parallel") or 1)) if m.get("runtime") != "strata" else 1
        factor = int(sw.get("concurrency_factor", 2))
        floor = int(sw.get("concurrency_min", 10))
    except (TypeError, ValueError):
        return 10
    return min(1024, max(floor, slots * factor, 1))


def swap_yaml(cfg: dict) -> str:
    """llama-swap の設定（models の cmd は ${PORT} を llama-swap が割り当てる）。ttl で使われないモデルを外す（VRAM と RAM を返す）。
    strata は cmd に exe・args・port_arg ${PORT} を空白区切りで並べる（値は strata_spec が安全な物だけ通すので引用なし・shell なし）。環境変数は model の env（NAME=VALUE の並び）、
    cwd は env -C で渡す（exec で置き換わるので llama-swap の見る pid は strata のまま）。健康確認は /health・proxy は 127.0.0.1:${PORT}。"""
    ll = cfg["llama"]
    lines = ["healthCheckTimeout: %d" % int(cfg["start_timeout"]), "startPort: %d" % int(cfg["swap"]["start_port"]), "models:"]
    ttl = int(cfg["swap"]["ttl"] or 0)
    for alias, m in available_models(cfg).items():
        if m["runtime"] == "strata":
            sp = m["strata"]
            port = sp["port_arg"] + "${PORT}" if sp["port_arg"].endswith("=") else None
            cmd = ([] if not sp["cwd"] else ["/usr/bin/env", "-C", sp["cwd"]]) + [sp["exe"], *sp["args"], *([port] if port else [sp["port_arg"], "${PORT}"])]
            lines += [f'  {json.dumps(alias)}:', f"    ttl: {ttl}", f"    concurrencyLimit: {concurrency_limit(cfg, m)}", "    cmd: |", "      " + " ".join(cmd),
                      '    proxy: "http://127.0.0.1:${PORT}"', "    checkEndpoint: /health"]
            if sp["env"]:
                lines += ["    env:"] + [f"      - {json.dumps(e)}" for e in sp["env"]]
            continue
        if m["runtime"] == "radiance":
            rs = m["radiance"]
            lines += [f'  {json.dumps(alias)}:', f"    ttl: {ttl}", f"    concurrencyLimit: {concurrency_limit(cfg, m)}", "    cmd: |", "      " + " ".join(radiance_cmd(cfg, rs)),
                      # ttl・unload で llama-swap が止めるときは名前で kill（前面の podman だけ殺してもコンテナが残るおそれがあるため）
                      f"    cmdStop: {podman_bin(cfg) or 'podman'} kill {rs['name']}",
                      f'    proxy: "http://127.0.0.1:{rs["port"]}"', "    checkEndpoint: /health"]
            continue
        cmd = [os.path.expanduser(ll["binary"]), "--host", "127.0.0.1", "--port", "${PORT}", "-m", m["file"],
               "--parallel", str(m["parallel"]), "-c", str(m["ctx"]), "-ngl", str(m.get("ngl", ll["ngl"])), "--alias", alias, "--metrics",
               *ll["extra_args"], *m["extra_args"]]
        lines += [f'  {json.dumps(alias)}:', f"    ttl: {ttl}", f"    concurrencyLimit: {concurrency_limit(cfg, m)}", "    cmd: |"] + ["      " + " ".join(json.dumps(c) if " " in c else c for c in cmd)]
    if cfg["swap"]["extra_yaml"]:
        lines.append(cfg["swap"]["extra_yaml"])
    return "\n".join(lines) + "\n"


def key_ok(cfg: dict, header: str | None) -> bool:
    import hashlib
    import hmac

    if not header or not header.lower().startswith("bearer ") or not cfg["api_key_sha256"]:
        return False
    given = hashlib.sha256(header[7:].strip().encode()).hexdigest()
    return hmac.compare_digest(given, cfg["api_key_sha256"])


# ---------------------------------------------------------------- ペアリング（CONTRACT.md 1.1 節。controldeck-node-pair/1）
PAIR_SCHEMA = "controldeck-node-pair/1"
PAIR_WINDOW_S = 600.0            # 窓が開いている時間（10 分）
PAIR_MAX_FAILS = 5               # 同じ窓で何回誤ったら閉じるか
PAIR_IP_FAILS = 8                # 同じ IP の誤りの上限（PAIR_IP_WINDOW_S のうち）
PAIR_IP_WINDOW_S = 600.0
PAIR_ALL_FAILS = 20              # 全体（IP を問わない）の誤りの上限（PAIR_IP_WINDOW_S のうち）。超えたらその窓を閉じる
PAIR_BODY_MAX = 4096


def ctl_path(cfg: dict) -> str:
    """手元の操作口（unix socket）の場所。設定 ctl_sock → $XDG_RUNTIME_DIR/controldeck-node/ctl.sock → state_dir/run/ctl.sock。webui.py も同じ規則。"""
    if cfg.get("ctl_sock"):
        return os.path.expanduser(str(cfg["ctl_sock"]))
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return os.path.join(xdg, "controldeck-node", "ctl.sock")
    return state_path(cfg, "run", "ctl.sock")


def new_pair_code() -> str:
    """6 桁（一様。os.urandom の剰余の偏りを捨てて 10**6 で割る）。"""
    while True:
        n = int.from_bytes(os.urandom(4), "big")
        if n < 4294 * 10**6:
            return f"{n % 10**6:06d}"


def short_fingerprint(sha256_hex: str) -> str:
    """証明書の sha256 の先頭 8 バイトをコロン区切りの大文字で（openssl の表示と同じ並び）。"""
    h = (sha256_hex or "").upper()
    return ":".join(h[i:i + 2] for i in range(0, 16, 2)) if len(h) >= 16 else ""


class PairState:
    """ペアの窓。番号・保留の鍵（sha256）・誤りの数は芯のメモリだけに持つ（ファイル・ログへは出さない）。"""

    def __init__(self, clock=time.monotonic) -> None:
        self.clock = clock
        self.code: str | None = None          # 受け付け中の番号（使用済み・閉じたら None）
        self.role = "user"                    # この窓でつなぐ機器の役割
        self.expires = 0.0
        self.fails = 0
        self.pending: dict | None = None      # 保留の機器 {id,name,key_sha256,role,...}（confirm で本採用）
        self.ip_fails: dict[str, list[float]] = {}
        self.all_fails: list[float] = []      # 全体の誤り（IP を問わない）

    @property
    def pending_sha(self) -> str | None:
        return self.pending["key_sha256"] if self.pending else None

    def tick(self) -> None:
        now = self.clock()
        if now >= self.expires:
            self.code = None
            self.pending = None
        for ip in [i for i, ts in self.ip_fails.items() if not [t for t in ts if now - t < PAIR_IP_WINDOW_S]]:
            del self.ip_fails[ip]
        self.all_fails = [t for t in self.all_fails if now - t < PAIR_IP_WINDOW_S]

    def accepting(self) -> bool:
        return self.code is not None and self.clock() < self.expires

    def remaining(self) -> int:
        return max(0, int(self.expires - self.clock())) if (self.code is not None or self.pending) else 0

    def open(self, role: str = "user") -> str:
        """窓を開く（前の番号・保留の鍵は無効）。新しい番号を返す。"""
        self.code = new_pair_code()
        self.role = role
        self.expires = self.clock() + PAIR_WINDOW_S
        self.fails = 0
        self.pending = None
        return self.code

    def close(self) -> None:
        self.code = None
        self.pending = None
        self.expires = 0.0

    def ip_limited(self, ip: str) -> bool:
        now = self.clock()
        recent = [t for t in self.ip_fails.get(ip, ()) if now - t < PAIR_IP_WINDOW_S]
        if recent:
            self.ip_fails[ip] = recent
        return len(recent) >= PAIR_IP_FAILS

    def note_fail(self, ip: str) -> int:
        """誤りを数える。窓の誤りの数を返す（窓の上限・全体の上限で窓を閉じる）。"""
        now = self.clock()
        if len(self.ip_fails) >= 256 and ip not in self.ip_fails:
            self.ip_fails.clear()               # 溜め込まない
        self.ip_fails.setdefault(ip, []).append(now)
        self.all_fails = [t for t in self.all_fails if now - t < PAIR_IP_WINDOW_S][-PAIR_ALL_FAILS:] + [now]
        self.fails += 1
        if self.fails >= PAIR_MAX_FAILS or len(self.all_fails) >= PAIR_ALL_FAILS:
            self.close()
        return self.fails

    def check_code(self, given: str) -> bool:
        import hmac

        return self.code is not None and hmac.compare_digest(str(given).encode(), self.code.encode())

    def check_pending(self, key_header: str | None) -> bool:
        import hashlib
        import hmac

        if not self.pending or self.clock() >= self.expires:
            return False
        if not key_header or not key_header.lower().startswith("bearer "):
            return False
        return hmac.compare_digest(hashlib.sha256(key_header[7:].strip().encode()).hexdigest(), self.pending["key_sha256"])


# ---------------------------------------------------------------- 機器ごとの鍵の一覧（clients。CONTRACT.md 1.2 節）
ROLES = ("primary", "controller", "user")
CLIENTS_MAX = 16
# 役割ごとに許す口（/control/* の遠隔操作は役割で分ける）。user は推論と状態の確認だけ・controller は加えて診断と出来事の読み・primary は全部
ROLE_OPEN = {"user": ("/health", "/status"), "controller": ("/health", "/status", "/diag", "/control/events", "/control/cache", "/control/cache/remote")}


def role_allows(role: str, method: str, path: str) -> bool:
    if role == "primary":
        return True
    if path == "/v1" or path.startswith("/v1/"):
        return True
    return method == "GET" and path in ROLE_OPEN.get(role, ())


def clients_path(cfg: dict) -> str:
    return state_path(cfg, "clients.json")


def new_client(name: str, key_sha256: str, role: str) -> dict:
    return {"id": "c-" + os.urandom(4).hex(), "name": str(name)[:64], "key_sha256": key_sha256, "role": role,
            "paired_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "last_used_at": None, "introduced_by": None, "introduced_at": None}


def public_client(c: dict) -> dict:
    """鍵の sha256 を含めない形（一覧・画面・遠隔の応答用）。"""
    return {k: c.get(k) for k in ("id", "name", "role", "paired_at", "last_used_at", "introduced_by", "introduced_at")}


def save_clients(cfg: dict, clients: list[dict]) -> None:
    path = clients_path(cfg)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"schema": "controldeck-node-clients/1", "clients": clients}, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def load_clients(cfg: dict) -> list[dict]:
    """鍵の一覧を読む。無ければ設定の api_key_sha256 を primary（「既存の司令塔」）の 1 件として引き継ぐ（登録済みの機器を切らない）。
    設定の api_key_sha256 は primary の鍵の写し（genkey で回し替えると primary の鍵が替わる）。primary は常に 1 台だけ。"""
    lst: list[dict] = []
    existed = False
    try:
        with open(clients_path(cfg), encoding="utf-8") as f:
            data = json.load(f)
        existed = True
        for c in data.get("clients", []):
            if isinstance(c, dict) and c.get("id") and c.get("key_sha256") and c.get("role") in ROLES:
                lst.append({"introduced_by": None, "introduced_at": None, "last_used_at": None, **c})
    except (OSError, ValueError, AttributeError):
        pass
    changed = not existed
    sha = cfg.get("api_key_sha256") or ""
    prim = [c for c in lst if c["role"] == "primary"]
    for extra in prim[1:]:
        extra["role"] = "controller"
        changed = True
    if sha:
        if not prim:
            match = [c for c in lst if c["key_sha256"] == sha]
            if match:
                match[0]["role"] = "primary"
            else:
                lst.append(new_client("既存の司令塔", sha, "primary"))
            changed = True
        elif prim[0]["key_sha256"] != sha:
            prim[0]["key_sha256"] = sha
            changed = True
    if changed:
        try:
            save_clients(cfg, lst)
        except OSError:
            pass
    return lst


def write_config_key(cfg: dict, key_sha256: str) -> None:
    """設定ファイルの api_key_sha256 だけを入れ替える（0600・一時ファイルから置き換え）。失敗は OSError。"""
    path = cfg.get("_config_path")
    if not path:
        return
    raw = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    raw["api_key_sha256"] = key_sha256
    tmp = path + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ---------------------------------------------------------------- 状態のファイル（出来事・監査）
def state_path(cfg: dict, *parts: str) -> str:
    return os.path.join(os.path.expanduser(cfg["state_dir"]), *parts)


def append_jsonl(path: str, obj: dict) -> None:
    """1 行を追記（O_APPEND。guard.sh・install.sh も同じファイルへ書くので小さな 1 行ずつ）。"""
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (json.dumps(obj, ensure_ascii=False) + "\n").encode())
        finally:
            os.close(fd)
    except OSError:
        pass


def emit(cfg: dict, kind: str, **detail) -> None:
    """出来事（メインサーバーが /control/events で拾い、掲示板と通知へ出す）。ts は一意の並び（ナノ秒）。"""
    append_jsonl(state_path(cfg, "events.jsonl"), {"ts": time.time_ns(), "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "kind": kind,
                                                   "version": VERSION, **detail})


def audit(cfg: dict, op: str, result: str, peer: str = "", **detail) -> None:
    append_jsonl(state_path(cfg, "audit.jsonl"), {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "op": op, "result": result,
                                                  "peer": peer, **detail})


def read_events(cfg: dict, after: int, limit: int = 100) -> list[dict]:
    """after（ts）より新しい出来事。ファイルの末尾だけ読む（大きなバッファを持たない）。"""
    out: list[dict] = []
    for line in tail_lines(state_path(cfg, "events.jsonl"), 400):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and int(ev.get("ts") or 0) > after:
            out.append(ev)
    return out[:limit]


def tail_lines(path: str, n: int, max_bytes: int = 256 * 1024) -> list[str]:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except OSError:
        return []
    lines = data.decode("utf-8", "replace").splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]          # 途中から読んだ最初の行は捨てる
    return lines[-n:]


def trim_jsonl(path: str, keep: int = 300) -> None:
    """起動のときだけ、出来事のファイルを末尾 keep 行に詰める（原子的に置き換える）。"""
    lines = tail_lines(path, keep)
    if not lines:
        return
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        pass


def sd_notify(msg: str) -> bool:
    """systemd へ知らせる（Type=notify の READY=1・WatchdogSec の WATCHDOG=1）。NOTIFY_SOCKET が無ければ何もしない。"""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    if addr[0] == "@":
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
        return True
    except OSError:
        return False


def http_get_raw(port: int, path: str, timeout: float = 2.0, method: str = "GET", extra: str = "", version: str = "1.0") -> tuple[int, bytes]:
    """127.0.0.1 への小さな HTTP の要求（http.client を読み込まない）。(状態, 本文)。読めない応答は (0, b"")。extra は足す見出しの行（"K: V\\r\\n"）。
    version は ControlDeck へだけ 1.1（1.0 の要求を手元とみなさない）。llama-swap などは 1.0 のまま（chunked にならない）。"""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        s.sendall(f"{method} {path} HTTP/{version}\r\nHost: 127.0.0.1\r\nConnection: close\r\n{extra}Content-Length: 0\r\n\r\n".encode())
        buf = bytearray()
        while len(buf) < 4 * 1024 * 1024:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    return gamedetect.http_body(bytes(buf))


_JSON_MARK = re.compile(rb'["{}\[\]]')
_JSON_COLON = re.compile(rb"[ \t\r\n]*:")
_JSON_OBJECT = re.compile(rb"[ \t\r\n]*\{")


def body_model(body):
    """本文（JSON のオブジェクト）のいちばん外の "model" の値。無い・文字列でない・読めないときは None、2 つあれば後の物（json.loads と同じ）。
    json.loads は本文の 3 倍のメモリを使い、画像つきの会話（63 MiB で 241 MB）が unit の MemoryMax=128M を超えるので、そこだけを探す。"""
    if b"\0" in body[:4] or body[:3] == b"\xef\xbb\xbf":      # UTF-16・UTF-32・BOM つき（json.loads は読める）
        try:
            return json.loads(body).get("model")
        except (ValueError, AttributeError):
            return None
    if _JSON_OBJECT.match(body) is None:          # 音声の multipart など。中を探さない
        return None
    i, depth, key, model = 0, 0, b"", None
    while True:
        m = _JSON_MARK.search(body, i)
        if m is None:
            return model
        i = m.end()
        if m[0] != b'"':
            depth += 1 if m[0] in b"{[" else -1
            continue
        start = i
        while True:            # 文字列の終わり（前に続く \ が偶数個の "）
            i = body.find(b'"', i) + 1
            if not i:
                return None
            n = i - 2
            while body[n] == 0x5C:
                n -= 1
            if (i - n) % 2 == 0:
                break
        if depth != 1:
            continue
        is_key = _JSON_COLON.match(body, i) is not None
        if not is_key and key != b"model":
            continue
        text = bytes(body[start:i - 1])
        if b"\\" in text:
            try:
                text = json.loads(b'"' + text + b'"').encode("utf-8", "replace")
            except ValueError:
                return None
        if is_key:
            key = text
            if key == b"model":
                model = None
        else:
            key, model = b"", text.decode("utf-8", "replace")


class Chunks:
    """通っていく chunked の本文の、いまの位置。中身は変えない（途中で止めるとき、切れ目でなら知らせを足せる・終わりが分かる）。"""

    __slots__ = ("left", "line", "last", "done")

    def __init__(self) -> None:
        self.left, self.line, self.last, self.done = 0, b"", False, False      # 塊の残り（後ろの CRLF を含む）・読みかけの行・大きさ 0 の塊を見た

    def between(self) -> bool:
        return not (self.left or self.line or self.last)

    def feed(self, data: bytes) -> bytes:
        """data だけ進み、ほどいた中身を返す。形が違えば ValueError。"""
        i, out = 0, []
        while i < len(data) and not self.done:
            if self.left:
                part = data[i:i + self.left]
                out.append(part[:max(0, self.left - 2)])
                self.left -= len(part)
                i += len(part)
                continue
            j = data.find(b"\n", i)
            self.line += data[i:] if j < 0 else data[i:j]
            if len(self.line) > HEAD_MAX:
                raise ValueError("chunk")
            if j < 0:
                break
            line, self.line, i = self.line.strip(), b"", j + 1
            if self.last:
                self.done = not line          # 大きさ 0 の塊の後ろは、空の行まで（trailer）
            else:
                size = int(line.split(b";")[0], 16)
                if size < 0:
                    raise ValueError("chunk")
                self.left, self.last = size + 2 if size else 0, not size
        return b"".join(out)


class Aborted(Exception):
    pass


class Inflight:
    """走っている依頼の登録。kind は infer（推論）・lend（貸し借り）・cancel（貸し借りの取り消し）。
    abort_all は印を付けて輪を起こす（上流を切るのは輪の仕事）。取り消しは、止めるための物なので切らない。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[int, dict] = {}
        self._n = 0
        self.wake = lambda: None

    def add(self, conn, kind: str = "infer") -> int:
        with self._lock:
            self._n += 1
            self._items[self._n] = {"conn": conn, "aborted": None, "kind": kind}
            return self._n

    def remove(self, token: int) -> None:
        with self._lock:
            self._items.pop(token, None)

    def aborted(self, token: int) -> str | None:
        with self._lock:
            item = self._items.get(token)
            return item["aborted"] if item else None

    def count(self, kind: str = "") -> int:
        with self._lock:
            return sum(1 for it in self._items.values() if not kind or it["kind"] == kind)

    def abort_all(self, reason: str) -> int:
        with self._lock:
            items = [it for it in self._items.values() if it["kind"] != "cancel"]
            for it in items:
                it["aborted"] = reason
        if items:
            self.wake()
        return len(items)


class Supervisor:
    """llama-swap と busy の状態を持つ。tick() を poll_interval ごとに呼ぶ（試験は時刻と /proc の根を差し替えて呼ぶ）。"""

    def __init__(self, cfg: dict, proc_root: str = "/proc", sys_root: str = "/sys", clock=time.time, popen=None,
                 http_get=None) -> None:
        self.cfg = cfg
        self.proc_root, self.sys_root, self.clock = proc_root, sys_root, clock
        self._popen = popen
        self.cd = cfg["upstream"].get("mode") == "controldeck"   # controldeck: ランタイムは起こさず、ゲートウェイを見るだけ
        self.cd_available: list[str] = []
        self.http_get = http_get or self._http_get
        self.fetch_serverinfo = self._fetch_serverinfo
        self.fetch_activity = self._fetch_activity
        self.inflight = Inflight()
        self.state_dir = os.path.expanduser(cfg["state_dir"])
        self.proc = None
        self.server_state = "stopped"         # stopped | starting | running | stopping
        self.started_at = 0.0
        self.game: gamedetect.Game | None = None   # 「ゲーム中・配信中」と確定した相手
        self.game_since: float | None = None
        self.last_game_seen = 0.0
        self._seen = 0
        self._manual_api = False
        self.proxy_ports: dict[str, int] = {}      # 読み込み済みモデルの proxy の口（/running の proxy。127.0.0.1 だけ）
        self.loaded: tuple[str, ...] = ()          # 読み込み済みのモデル（llama-swap の /running）
        self.switched_at = 0.0                     # 読み込み済みの集合が変わった時刻（保つ時間の起点）
        self._preloading = False
        self.waiting_for: dict[int, str] = {}      # 切り替え待ちの依頼 → モデル名
        self.last_error: str | None = None
        self.lock = threading.RLock()
        self.slots: dict | None = None
        self.child_fail = 0
        self.child_restarts: list[tuple[float, str]] = []
        self.child_paused_until = 0.0
        self.power_until = 0.0
        self.pending_power: str | None = None
        self.restart_swap = False
        self._ticks = 0
        self._serverinfo = (0.0, False)
        self._activity: tuple[float, dict | None] = (-1e9, None)   # 状態の口の最後の読み（時刻・応答。読めなければ None）
        self._activity_err: str | None = None
        self._missing: tuple[float, list[str]] = (-1e9, [])         # 部品の確認の結果（時刻・足りない物）
        # 配信の判定の出どころ（/diag の stream_source）: activity=SteamShine の状態の口・serverinfo・proc=/proc のゲーム検出・none=見ていない
        self.stream_src: dict = {"judged_by": "none", "steamshine_running": False,
                                 "activity": {"last_try_at": None, "last_ok_at": None, "last_error": None},
                                 "serverinfo": {"last_try_at": None, "last_ok_at": None, "last_error": None}}
        self.boot_mono = time.monotonic()
        self.loop_beat = time.monotonic()
        self._fast = False          # SteamShine が動き状態の口が読めている間 True（輪を activity_poll_s で回す。重い処理は poll_interval ごとのまま）
        self._full_at = 0.0         # 重い処理（/proc の走査・ゲームの検出・推論の見張り）を最後にした時刻
        self.tick_beat = time.monotonic()
        self.lkg_marked = False
        self.detached: list = []                    # 手を離した操作の処理（終わったら回収する）
        # 実運転（cmd_run が True にする）: 子がいる間だけ /proc を yield.scan_s ごとに見る・明け渡しは別のスレッドで（tick と見張りを止めない）。
        # 試験は既定（False）のまま、tick が同期で最後まで進む形で確かめる
        self.realtime = False
        self._stopper: threading.Thread | None = None
        self._detect_mono = 0.0
        self.last_yield: dict | None = None         # 最後の明け渡し（/diag）: 検出→子の終了の秒・TERM/KILL の時刻
        # モデルの取得（modelcache.py の作業を起こす・止める。芯が持つのは判定と control ファイルの書き出しだけ）
        self.fetch_proc = None
        self.fetch_retry_at = 0.0
        self._infer_last = -1e9               # 推論の依頼が最後に走っていた時刻（取得を待たせる判定。_fetch_allow）
        self._fetch_ctl: tuple[float, str] = (0.0, "")
        self._small: dict[str, tuple[tuple, object]] = {}
        self._usage_sig: tuple = ()
        self._usage_at = 0.0
        self.load_after: str = ""
        self.reload_wanted = False

    # ---- 手動の使わない
    @property
    def disabled_file(self) -> str:
        return os.path.join(self.state_dir, "disabled")

    def manual_disabled(self) -> bool:
        return self._manual_api or os.path.exists(self.disabled_file)

    def set_manual(self, off: bool) -> None:
        with self.lock:
            os.makedirs(self.state_dir, exist_ok=True)
            if off:
                with open(self.disabled_file, "w") as f:
                    f.write("1")
            else:
                try:
                    os.unlink(self.disabled_file)
                except FileNotFoundError:
                    pass
            self._manual_api = False
        self.tick()

    # ---- 上流（llama-swap）
    def _http_get(self, path: str, timeout: float = 2.0):
        if self.cd:      # path はゲートウェイの前置きからの相対（/status・/models）
            port, base = upstream_target(self.cfg)
            return http_get_raw(port, base + path, timeout, extra=f"{CD_LOCAL_HEADER[0]}: {CD_LOCAL_HEADER[1]}\r\n", version="1.1")
        return http_get_raw(self.cfg["swap"]["port"], path, timeout)

    def http_get_post(self, path: str) -> None:
        http_get_raw(self.cfg["swap"]["port"], path, self._post_timeout, method="POST")

    _post_timeout = 3.0

    def _tick_gateway(self, now: float) -> None:
        """controldeck: ゲートウェイの /status が読めれば running。読めない回数が限度を超えたら server_down（起こし直しはしない＝ControlDeck のもの）。"""
        code = 0
        try:
            code, body = self.http_get("/status", float(self.cfg["upstream"].get("probe_timeout_s", 2.0)))
            data = json.loads(body) if code == 200 else None
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            self.server_state, self.child_fail, self.last_error = "running", 0, None
            self.loaded = tuple(sorted(str(x) for x in (data.get("loaded") or []) if isinstance(x, str)))
        else:
            self.child_fail += 1
            if self.child_fail >= self.cfg["child"]["health_fail_limit"]:
                self.server_state, self.loaded = "stopped", ()
                self.last_error = "ControlDeck のゲートウェイの /v1/status が読めません" + (
                    "（HTTP 401。代理が手元とみなされていません。ControlDeck と代理の版を確かめてください）" if code == 401 else f"（HTTP {code}）" if code else "")
        if self._ticks % 5 == 1 and self.server_state == "running":
            try:
                code, body = self.http_get("/models", 2.0)
                items = json.loads(body).get("data", []) if code == 200 else None
                if isinstance(items, list):
                    # cloud: はゲートウェイの外（OpenRouter など）。このノードの LLM ではないので載せない
                    self.cd_available = sorted(str(i["id"]) for i in items
                                               if isinstance(i, dict) and "id" in i and not str(i["id"]).startswith("cloud:"))
            except (OSError, ValueError, AttributeError):
                pass

    def load_cd(self, model: str) -> None:
        """controldeck: ゲートウェイへモデルの載せ替えを頼む（ゲートウェイは載るまで返さない。裏のスレッドで）。"""
        try:
            port, base = upstream_target(self.cfg)
            http_get_raw(port, f"{base}/models/{model}/load", float(self.cfg["start_timeout"]), method="POST",
                         extra=f"{CD_LOCAL_HEADER[0]}: {CD_LOCAL_HEADER[1]}\r\n", version="1.1")
        except (OSError, ValueError):
            pass
        finally:
            self._preloading = False

    def popen(self, cmd, **kw):
        if self._popen is not None:
            return self._popen(cmd, **kw)
        import subprocess

        kw.setdefault("env", {k: v for k, v in os.environ.items() if k != "MALLOC_TRIM_THRESHOLD_"})     # 代理のための設定（install.sh の unit）を推論の子へ渡さない
        return subprocess.Popen(cmd, **kw)

    def _build_cmd(self) -> list[str]:
        cmd = [os.path.expanduser(self.cfg["swap"]["binary"]), "-config", os.path.join(self.state_dir, "llama-swap.yaml"),
               "-listen", f"127.0.0.1:{self.cfg['swap']['port']}"]
        ch = self.cfg["child"]
        if ch.get("scope") and self._popen is None and _which("systemd-run"):
            # 子は代理の cgroup の外（自分の scope）に置く: 代理の MemoryMax が推論に効かず、子の使用量も分けて見える
            scope = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit=controldeck-node-swap-{int(time.time())}"]
            if ch.get("memory_max"):
                scope += ["-p", f"MemoryMax={ch['memory_max']}"]
            cmd = scope + ["--"] + cmd
        return cmd

    def _start(self) -> None:
        import subprocess

        try:
            radiance_sweep(self.cfg)       # 前回の残りのコンテナ（radiance の項目があるときだけ）
            os.makedirs(self.state_dir, exist_ok=True)
            with open(os.path.join(self.state_dir, "llama-swap.yaml"), "w") as f:
                f.write(swap_yaml(self.cfg))
            with open(self._log_path(), "ab") as log:
                self.proc = self.popen(self._build_cmd(), stdin=subprocess.DEVNULL, start_new_session=True, stdout=log,
                                       stderr=subprocess.STDOUT)
            self.server_state, self.started_at, self.last_error = "starting", self.clock(), None
            self.loaded, self.switched_at, self.child_fail = (), 0.0, 0
        except OSError as exc:
            self.proc, self.server_state, self.last_error = None, "stopped", f"起動できません: {exc}"

    def _log_path(self) -> str:
        os.makedirs(self.state_dir, exist_ok=True)
        return os.path.join(self.state_dir, "llama-server.log")

    @staticmethod
    def _starttime(pid: int) -> str | None:
        """/proc/<pid>/stat の starttime（22 番目。boot からの clock tick）。pid の使い回しを見分ける「同じプロセスか」の印。消えていれば None。"""
        try:
            with open(f"/proc/{pid}/stat") as f:
                return f.read().rsplit(")", 1)[1].split()[19]
        except (OSError, IndexError):
            return None

    def _descendants(self, roots: list[int]) -> dict[int, str]:
        """roots の子孫（/proc の ppid をたどる）を {pid: starttime} で返す。本物の /proc のときだけ（試験の模擬の木には本物のプロセスが対応しない）。"""
        if self.proc_root != "/proc":
            return {}
        procs = gamedetect.scan_processes("/proc")
        kids: dict[int, list[int]] = {}
        for q in procs:
            kids.setdefault(q.ppid, []).append(q.pid)
        out: dict[int, str] = {}
        todo, seen = list(roots), set(roots)
        while todo:
            for k in kids.get(todo.pop(), ()):
                if k not in seen:
                    seen.add(k)
                    st = self._starttime(k)
                    if st is not None:
                        out[k] = st
                    todo.append(k)
        return out

    def _refresh_kids(self, p, kids: dict[int, str]) -> None:
        """子孫の一覧に、いま増えた分を足す。根は、まだ生きている自分の子（回収前なので pid は使い回されない）と、starttime が同じままの既知の子孫。
        親が先に死んで孫が init に引き取られていても、既知の子孫の下をたどれば拾える。"""
        roots = ([p.pid] if p is not None and p.poll() is None else []) + [k for k, st in kids.items() if self._starttime(k) == st]
        kids.update(self._descendants(roots))

    @staticmethod
    def _alive(pid: int, start: str | None = None) -> bool:
        """pid が生きている（ゾンビでない）か。start を渡したときは starttime も同じときだけ（使い回された別のプロセスは「生きていない」）。"""
        try:
            with open(f"/proc/{pid}/stat") as f:
                rest = f.read().rsplit(")", 1)[1].split()
            return rest[0] != "Z" and (start is None or rest[19] == start)
        except (OSError, IndexError):
            return False

    def _signal_same(self, pid: int, start: str, sig: int) -> None:
        """starttime が記録と同じプロセスにだけ信号を送る（使い回された pid の別のプロセスを止めない）。pidfd があれば確かめから送るまでの隙も無い。"""
        fd = -1
        try:
            fd = os.pidfd_open(pid)
        except (AttributeError, OSError):
            fd = -1
        try:
            if self._starttime(pid) != start:
                return
            if fd >= 0:
                signal.pidfd_send_signal(fd, sig)
            else:
                os.kill(pid, sig)
        except (OSError, AttributeError):
            pass
        finally:
            if fd >= 0:
                os.close(fd)

    def _kill_tree(self, p, sig: int, kids: dict[int, str]) -> None:
        try:
            os.killpg(p.pid, sig)
        except (OSError, AttributeError):
            try:
                p.send_signal(sig)
            except (OSError, AttributeError):
                pass
        for k, st in kids.items():           # プロセスグループの外へ出た子孫（llama-swap の下の llama-server など）。starttime が同じものだけ
            self._signal_same(k, st, sig)

    def _yield_child(self, reason: str) -> None:
        """ゲーム・配信・電源のために推論の子を手早く止める。実運転では別のスレッドで行い、tick と見張り（watchdog）を止めない。"""
        if self.proc is None:
            return
        if not self.realtime:
            return self._stop(fast=True, reason=reason)
        if self._stopper is not None and self._stopper.is_alive():
            return
        self.server_state = "stopping"
        self._stopper = threading.Thread(target=self._stop, kwargs={"fast": True, "reason": reason}, daemon=True, name="yield")
        self._stopper.start()

    def _stop(self, fast: bool = False, reason: str = "") -> None:
        """推論の子を止める。fast: 検出→unload（短い時間切れ）→SIGTERM→term_wait_s 後に SIGKILL（子孫まで）。通常は stop_timeout まで TERM を待つ。"""
        t0 = self._detect_mono if (fast and self._detect_mono) else time.monotonic()
        p = self.proc
        if not (fast and threading.current_thread() is not threading.main_thread()):
            self.server_state = "stopping"
        marks: dict = {}
        killed = False
        # radiance のコンテナは名前で kill する（前面の podman だけを殺してもコンテナが残るおそれ）。子孫の SIGKILL と並べて、先に始める
        pk_t0 = time.monotonic()
        pk = radiance_kill_start(self.cfg) if p is not None else []
        if p is not None and p.poll() is None:
            yc = self.cfg["yield"]
            kids = self._descendants([p.pid]) if fast else {}
            if fast:
                self._post_timeout = float(yc["unload_timeout_s"])
            try:   # 先に全モデルを外させる（子の llama-server まで確実に止める）。届かなくても続ける
                self.http_get_post("/api/models/unload")
            except (OSError, AttributeError):
                pass
            finally:
                self._post_timeout = 3.0
            marks["unload_s"] = round(time.monotonic() - t0, 3)
            self._kill_tree(p, signal.SIGTERM, kids)
            marks["term_s"] = round(time.monotonic() - t0, 3)
            wait = float(yc["term_wait_s"]) if fast else float(self.cfg["stop_timeout"])
            deadline = time.monotonic() + wait
            step = 0.02 if fast else 0.1
            while time.monotonic() < deadline and (p.poll() is None or any(self._alive(k, st) for k, st in kids.items())):
                time.sleep(step)
            if fast:                   # SIGTERM を待つ間に生まれた子孫も落とさない（KILL の直前にもう一度たどる）
                self._refresh_kids(p, kids)
            if p.poll() is None or any(self._alive(k, st) for k, st in kids.items()):  # TERM で止まらなければ KILL（自分の子と子孫だけ）
                killed = True
                self._kill_tree(p, signal.SIGKILL, kids)
                marks["kill_s"] = round(time.monotonic() - t0, 3)
                try:
                    p.wait(timeout=5)
                except Exception:  # noqa: BLE001 - 回収できなくても続ける
                    pass
        for q in pk:                   # podman kill の終わりを待つ（かかった時間を last_yield に出す）
            try:
                q.wait(timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    q.kill()
                except OSError:
                    pass
        if pk:
            marks["podman_kill_s"] = round(time.monotonic() - pk_t0, 3)
        t_done = time.monotonic()
        if p is not None:
            radiance_rm(self.cfg)      # kill の後に rm -f で片付ける（--rm で消えていれば何も起きない）
        with self.lock:
            self.proc, self.server_state = None, "stopped"
            self.loaded, self.switched_at, self.slots = (), 0.0, None
        if fast and p is not None:
            total = round(t_done - t0, 3)
            self.last_yield = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "reason": reason, "total_s": total, "killed": killed, **marks}
            emit(self.cfg, "child_yielded", reason=reason, total_s=total, killed=killed, **marks)
            print(f"yield: reason={reason} total_s={total} killed={killed} {marks}", file=sys.stderr, flush=True)

    def refresh_loaded(self, now: float) -> bool:
        """llama-swap の /running から読み込み済みを知る。集合が変わったら切り替えの時刻を記録する。答えたら True。"""
        try:
            code, body = self.http_get("/running")
            data = json.loads(body) if code == 200 else None
        except (OSError, ValueError):
            return False
        if data is None:
            return False
        items = data.get("running", []) if isinstance(data, dict) else data
        ready = [i for i in items if isinstance(i, dict) and i.get("state", "ready") == "ready" and "model" in i]
        names = tuple(sorted(i["model"] for i in ready))
        self.proxy_ports = {i["model"]: p for i in ready if (p := _proxy_port(i.get("proxy"))) is not None}
        if names != self.loaded:
            if set(names) - set(self.loaded):
                self.switched_at = now
            self.loaded = names
        return True

    def _refresh_slots(self) -> None:
        """枠（slots）の数。llama-swap の /upstream/<model>/ は「利用」と数えられ ttl を延ばす（依頼が無くても 5 tick ごとに読むと、
        モデルが外れない。0.5.0 の実機の報告）ので、(1) 依頼が流れている間（inflight が 1 本以上）だけ読み、
        (2) /running の proxy の口があればそこへ直に読む（llama-swap を通さない）。無い口のときだけ /upstream を使う（依頼が流れている間に限る）。
        依頼が無い間は枠は使われていないので、直近の総数と in_use=0 を保つ（読まない）。"""
        if not self.loaded:
            self.slots = None
            return
        if not self.inflight.count():
            if self.slots is not None:
                self.slots = {"total": self.slots["total"], "in_use": 0}
            return
        model = self.loaded[0]
        try:
            port = self.proxy_ports.get(model)
            if port is not None:
                code, body = http_get_raw(port, "/slots", 1.0)
            else:
                code, body = self.http_get(f"/upstream/{model}/slots")
            lst = json.loads(body) if code == 200 else None
        except (OSError, ValueError):
            lst = None
        self.slots = ({"total": len(lst), "in_use": sum(1 for s in lst if isinstance(s, dict) and s.get("is_processing"))}
                      if isinstance(lst, list) else None)

    def _restart_child(self, reason: str, now: float) -> None:
        """子だけを起こし直す。window の中で max_restarts を超えたら window の間あきらめて知らせる。"""
        ch = self.cfg["child"]
        self.child_restarts = [(t, r) for t, r in self.child_restarts if now - t < ch["restart_window_s"]] + [(now, reason)]
        self.inflight.abort_all("server_down")
        self._stop()
        if len(self.child_restarts) > ch["max_restarts"]:
            self.child_paused_until = now + ch["restart_window_s"]
            self.last_error = f"推論の子が {ch['restart_window_s']} 秒に {len(self.child_restarts)} 回止まったので、しばらく起こしません（{reason}）"
            emit(self.cfg, "child_giveup", reason=reason, restarts=len(self.child_restarts))
        else:
            self.last_error = f"推論の子を起こし直しました（{reason}）"
            emit(self.cfg, "child_restart", reason=reason)

    def mem_available_mb(self) -> int | None:
        try:
            with open(os.path.join(self.proc_root, "meminfo")) as f:
                for line in f:
                    if line.startswith("MemAvailable:"):
                        return int(line.split()[1]) // 1024
        except (OSError, ValueError, IndexError):
            return None
        return None

    def _fetch_serverinfo(self) -> bool:
        code, body = http_get_raw(int(self.cfg["steamshine"]["serverinfo_url_port"]), "/serverinfo", 1.0)
        return code == 200 and gamedetect.serverinfo_busy(body)

    def _fetch_activity(self) -> dict | None:
        ss = self.cfg["steamshine"]
        base = steamshine_base_port(ss["conf"], int(ss["serverinfo_url_port"]))
        act, self._activity_err = gamedetect.fetch_activity_ex(base + 1, float(ss.get("activity_timeout_s", 1.5)))
        return act

    def read_activity(self, now: float, fresh: bool = False) -> dict | None:
        """状態の口を読む（間隔 activity_poll_s・既定 1 秒。読めなかった後は 10 秒あける。fresh=True は必ず読む）。読めなければ None。"""
        at, act = self._activity
        wait = float(self.cfg["steamshine"].get("activity_poll_s", 1.0)) if act is not None else 10.0
        if fresh or now - at >= wait * 0.8:     # 輪の周期のゆらぎで 1 回飛ばして倍の遅れにならないよう、間隔の 8 割で足りる
            self._activity_err = None
            try:
                act = self.fetch_activity()
            except Exception:   # noqa: BLE001 - 読めない = 今までの serverinfo へ戻る
                act, self._activity_err = None, "error"
            self._activity = (now, act)
            a = self.stream_src["activity"]
            a["last_try_at"] = now
            if act is not None:
                a["last_ok_at"], a["last_error"] = now, None
            else:
                a["last_error"] = self._activity_err or "unreadable"
        return act

    def missing_parts(self, now: float) -> list[str]:
        """推論に要る部品で、まだ置かれていない物（llama-swap・llama-server・モデル）。10 秒に 1 回だけ確かめる（置かれたら次の確認で起動を試みる）。"""
        at, cur = self._missing
        if now - at >= 10:
            cur = []
            refresh_radiance_images(self.cfg)
            av, st, rd = available_models(self.cfg), strata_models(self.cfg), radiance_models(self.cfg)
            llama_any = any(m["runtime"] == "llama.cpp" for m in av.values())
            if not os.access(os.path.expanduser(self.cfg["swap"]["binary"]), os.X_OK):
                cur.append("llama-swap")
            if (llama_any or not (st or rd)) and not os.access(os.path.expanduser(self.cfg["llama"]["binary"]), os.X_OK):     # strata・radiance だけなら llama-server は要らない
                cur.append("llama-server")
            if not av:
                cur.append("models")
                cur += [f"strata:{a}" for a, v in st.items() if v["problems"] or v["missing"]]
                cur += [f"radiance:{a}" for a, v in rd.items() if v["problems"] or v["missing"]]
            self._missing = (now, cur)
        return cur

    def _streaming(self, procs, now: float):
        """配信中なら Game。SteamShine が動いていなければ None。状態の口が読めればそれだけで決め（serverinfo は使わない）、読めないときだけ serverinfo の BUSY。
        headless gamescope の有無では決めない（SteamShine が接続なしでも待機させる・2026-12-19 の実機の不具合）。"""
        ss = self.cfg["steamshine"]
        src = self.stream_src
        running = bool(ss.get("enabled")) and gamedetect.steamshine_running(procs)
        src["steamshine_running"] = running
        if not running:
            src["judged_by"] = "none"
            self._fast = False
            return None
        act = self.read_activity(now)
        self._fast = act is not None
        if act is not None:
            src["judged_by"] = "activity"
            busy = gamedetect.activity_streaming(act)
        else:
            src["judged_by"] = "serverinfo"
            at, busy = self._serverinfo
            if now - at >= 10:
                si = src["serverinfo"]
                si["last_try_at"] = now
                try:
                    busy = bool(self.fetch_serverinfo())
                    si["last_ok_at"], si["last_error"] = now, None
                except OSError:
                    busy = False
                    si["last_error"] = "unreachable"
                self._serverinfo = (now, busy)
        return gamedetect.Game("steamshine", "steamshine", (), "配信中（SteamShine）") if busy else None

    # ---- 見張り
    def next_wait(self) -> float:
        """次の tick までの待ち。SteamShine の状態の口が読めている間だけ activity_poll_s（既定 1 秒）、ほかは poll_interval。"""
        poll = float(self.cfg["poll_interval"])
        wait = min(poll, float(self.cfg["steamshine"].get("activity_poll_s", 1.0))) if self._fast else poll
        if self.realtime and self.proc is not None and self.game is None:     # 子がいる間だけ速く見る（いなければ増やさない）
            wait = min(wait, float(self.cfg["yield"]["scan_s"]))
        return wait

    def _light_tick(self, now: float) -> bool:
        """SteamShine の状態の口だけを 1 秒おきに読む軽い回。/proc の走査・推論の見張りなどは poll_interval ごとの重い回のまま。
        配信が始まった（idle 以外・まだ配信中でない）ときだけ False を返し、呼ぶ側がすぐ重い回（GPU を空ける処理）へ進む。"""
        self.tick_beat = time.monotonic()
        act = self.read_activity(now)
        if act is None:
            return False
        return not (gamedetect.activity_streaming(act) and self.game is None)

    def _quick_game_scan(self) -> bool:
        """確かな印（reaper SteamLaunch AppId=…）が見えたら True。弱い印（名前の一致など）は重い回の enter_polls に任せる。"""
        found = gamedetect.detect_game({**self.cfg["game"], "extra_game_patterns": [], "fdinfo": {"enabled": False}}, self.proc_root)
        return found is not None and found.source == "reaper"

    def tick(self) -> None:
        with self.lock:
            now = self.clock()
            scan_fast = self.realtime and self.proc is not None and self.game is None and self.cfg["game"].get("enabled", True)
            if (self._fast or scan_fast) and self._full_at and now - self._full_at < float(self.cfg["poll_interval"]) * 0.9:
                go_full = self._fast and not self._light_tick(now)
                # 子が動いている間だけ /proc を yield.scan_s ごとに見る（reaper の印が見えたらすぐ重い回へ。子がいなければ増やさない）
                if not go_full and scan_fast:
                    go_full = self._quick_game_scan()
                if not go_full:
                    return
            self._full_at = now
            self._ticks += 1
            procs = gamedetect.scan_processes(self.proc_root)
            found = gamedetect.detect_game(self.cfg["game"], self.proc_root, procs) if self.cfg["game"].get("enabled", True) else None
            if found:
                self.stream_src["judged_by"] = "proc"
            else:
                found = self._streaming(procs, now)
            if found:
                self.last_game_seen = now
                self._seen += 1
                if self.game is None and (self._seen >= self.cfg["enter_polls"] or found.source == "reaper"
                                          or self.stream_src["judged_by"] == "activity" and found.source == "steamshine"):
                    # reaper SteamLaunch の印・状態の口の starting・active は確かな知らせなので enter_polls を待たずにすぐ外し始める
                    # （enter_polls は名前の一致などの弱い印の取り違えを防ぐ物）
                    self._detect_mono = time.monotonic()
                    self.game, self.game_since = found, now
                    emit(self.cfg, "streaming_start" if found.source == "steamshine" else "game_start",
                         app_id=found.app_id, name=found.name)
                    # 新しい依頼を断る（status が busy になる）→ 走っている依頼を中断 → llama-swap を止めて VRAM と RAM を返す
                    self.inflight.abort_all("streaming" if found.source == "steamshine" else "gaming")
                    if self.proc is not None:
                        self._yield_child("streaming" if found.source == "steamshine" else "gaming")
                elif self.game is not None:
                    self.game = found
            else:
                self._seen = 0
                if self.game is not None and now - self.last_game_seen >= self.cfg["resume_delay"]:
                    emit(self.cfg, "streaming_end" if self.game.source == "steamshine" else "game_end", app_id=self.game.app_id)
                    self.game, self.game_since = None, None
            powering = self.power_until > now
            if self.cd:      # 上流は ControlDeck のもの。止めず、新しい依頼を断る（busy）だけ。走っている依頼はゲーム・電源・手動のとき切る
                if self.manual_disabled() and self.game is None:
                    self.inflight.abort_all("manual")
                self._tick_gateway(now)
                self._after_tick(now)
                return
            want = self.game is None and not self.manual_disabled() and not powering and now >= self.child_paused_until
            if not want:
                if self.proc is not None and not (self._stopper is not None and self._stopper.is_alive()):
                    if self.manual_disabled() and self.game is None:
                        self.inflight.abort_all("manual")
                    if self.game is not None or powering:
                        self._detect_mono = self._detect_mono if self.game is not None and self._detect_mono else time.monotonic()
                        self._yield_child("gaming" if self.game is not None else "power")
                    else:
                        self._stop()
                self._after_tick(now)
                return
            if self.restart_swap and self.proc is not None:     # モデルの登録・消去の後（llama-swap に設定を読み直させる）
                self.restart_swap = False
                self.inflight.abort_all("server_down")
                self._stop()
            if self.proc is None:
                self.restart_swap = False
                missing = self.missing_parts(now)
                if missing:     # 部品が無いうちは起動を試みない（試みても exited:1 を繰り返すだけ）。置かれたら次の確認で起動する
                    self.server_state, self.last_error = "not_installed", None
                else:
                    if self.server_state == "not_installed":
                        self.server_state = "stopped"
                    self._start()
            elif self.proc.poll() is not None:
                code = getattr(self.proc, "returncode", None)
                self.proc, self.server_state = None, "stopped"   # 次の tick で起こし直す
                self._restart_child(f"exited:{code}", now)
            elif self.server_state == "starting":
                try:
                    status, _ = self.http_get("/health")
                except OSError:
                    status = 0
                if status == 200:
                    self.refresh_loaded(now)
                    pre = self.cfg["swap"]["preload"]
                    if pre and pre not in self.loaded:
                        if not self._preloading:
                            self._preloading = True
                            threading.Thread(target=self._preload, args=(pre,), daemon=True).start()
                    else:
                        self.server_state = "running"
                        self._preloading = False
                elif now - self.started_at > self.cfg["start_timeout"]:
                    self._restart_child("start_timeout", now)
            elif self.server_state == "running":
                if self.refresh_loaded(now):
                    self.child_fail = 0
                else:
                    self.child_fail += 1
                    if self.child_fail >= self.cfg["child"]["health_fail_limit"]:
                        self._restart_child("no_response", now)
                if self.server_state == "running" and self._ticks % 5 == 0:
                    self._refresh_slots()
            self._after_tick(now)

    def _after_tick(self, now: float) -> None:
        """5 回に 1 回だけのメモリの確認・最後に正常だった版の印・手を離した処理の回収。"""
        if self._ticks % 5 == 0:
            avail = self.mem_available_mb()
            if (avail is not None and avail < self.cfg["child"]["min_mem_available_mb"] and self.proc is not None
                    and self.loaded and not self.inflight.count()):
                try:      # 載せたモデルを外して RAM を返す（llama-swap はそのまま）
                    self.http_get_post("/api/models/unload")
                    self.loaded = ()
                    emit(self.cfg, "memory_low", available_mb=avail)
                except OSError:
                    pass
            self.detached = [p for p in self.detached if p.poll() is None]
        try:
            self._fetch_tick(now)
        except Exception as exc:  # noqa: BLE001 - 取得の不具合で推論の見張りを止めない
            emit(self.cfg, "fetch_tick_error", error=exc.__class__.__name__) if self._ticks % 30 == 0 else None
        if self.pending_power and self.proc is None:
            action, self.pending_power = self.pending_power, None
            self.detached.append(start_op_process(self.cfg, "power", {"action": action}, detached=True))
        self.tick_beat = time.monotonic()
        if not self.lkg_marked and time.monotonic() - self.boot_mono >= self.cfg["lkg_after_s"]:
            self.lkg_marked = mark_lkg(self.cfg)

    # ---- モデルの取得（0.7.0・CONTRACT.md 2.3 節）。作業は agentops の fetch_worker（別プロセス・nice 19）。ここは小さな判定だけ
    def _small_json(self, path: str, default):
        """小さな JSON を mtime が変わったときだけ読み直す（2 秒ごとの tick で毎回開かない）。"""
        try:
            st = os.stat(path)
        except OSError:
            self._small.pop(path, None)
            return default
        key = (st.st_mtime_ns, st.st_size)
        hit = self._small.get(path)
        if hit and hit[0] == key:
            return hit[1]
        try:
            with open(path, encoding="utf-8") as f:
                val = json.load(f)
        except (OSError, ValueError):
            val = default
        self._small[path] = (key, val)
        return val

    def fetch_dir(self, *parts: str) -> str:
        return os.path.join(self.state_dir, "modelcache", *parts)

    def fetch_control_path(self) -> str:
        return os.path.join(os.path.dirname(ctl_path(self.cfg)), "fetch-control.json")

    def fetch_status(self) -> dict | None:
        """/status の fetch（ControlDeck が「取得中」を見せる）。順番待ちも作業も無ければ None。"""
        q = self._small_json(self.fetch_dir("queue.json"), [])
        job = self._small_json(self.fetch_dir("job.json"), {})
        running = self.fetch_proc is not None and self.fetch_proc.poll() is None
        if not q and not running:
            return None
        return {"queued": len(q), "running": running, "state": job.get("state"), "target": job.get("target"), "bytes_done": job.get("bytes_done"),
                "bytes_total": job.get("bytes_total"), "speed_bps": job.get("speed_bps"), "eta_s": job.get("eta_s"),
                "paused_reason": job.get("paused_reason") if not running else None, "message": job.get("message")}

    def _fetch_allow(self) -> tuple[bool, str, float]:
        """いま取ってよいか（可否・止める理由・帯域の上限 bytes/s。0 は無制限）。ゲーム・配信・電源・手動の「使わない」では止める
        （設定 fetch_while_gaming が真ならゲーム・配信中も gaming_limit_mbps に絞って取る）。"""
        st = {**(self.cfg.get("modelcache") or {}), **self._small_json(self.fetch_dir("settings.json"), {})}
        reason = None
        if self.game is not None:
            reason = "streaming" if self.game.source == "steamshine" else "gaming"
        elif self.power_until > self.clock():
            reason = "power"
        elif self.manual_disabled():
            reason = "manual"
        # 推論の依頼が走っている間（と終わって INFER_GRACE_S 秒の間）は待つ（既定）。infer_policy=throttle なら infer_limit_mbps に絞って取る。
        # Qwen4 の Radiance は n-gram の表を同じ NVMe から読むので、読み書きを取り合わない。
        now = self.clock()
        if self.inflight.count():
            self._infer_last = now
        infer = now - self._infer_last < 20.0
        if reason is None:
            lim = float(st.get("limit_mbps") or 0) * 125000.0
        elif reason in ("gaming", "streaming") and st.get("fetch_while_gaming"):
            lim = float(st.get("gaming_limit_mbps", 8) or 8) * 125000.0
        else:
            return False, reason, 0.0
        if infer:
            if st.get("infer_policy", "wait") != "throttle":
                return False, "inference", 0.0
            il = float(st.get("infer_limit_mbps", 16) or 16) * 125000.0
            lim = min(lim, il) if lim else il
        return True, reason or "", lim

    def _fetch_tick(self, now: float) -> None:
        if self.cd:
            return
        self._usage_tick(now)
        reload = self.fetch_dir("reload.json")
        if os.path.exists(reload):                     # 取った・消したモデルがある: 設定を読み直し、空いたときに llama-swap へ反映
            try:
                with open(reload, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                data = {}
            try:
                os.unlink(reload)
            except OSError:
                pass
            try:
                self.cfg["models"] = load_config(self.cfg["_config_path"])["models"]
            except (OSError, ValueError, KeyError):
                pass
            self.reload_wanted = True
            if data.get("load"):
                self.load_after = str(data["load"])
        if self.reload_wanted and self.proc is not None and not self.inflight.count() and not self.restart_swap:
            self.reload_wanted = False
            self.restart_swap = True                   # 新しいモデルを llama-swap の設定へ入れる（走っている依頼が無いときだけ）
        if self.load_after and self.server_state == "running" and not self.restart_swap and not self._preloading and not self.busy()[0]:
            alias, self.load_after = self.load_after, ""
            if alias in available_models(self.cfg):
                self._preloading = True
                threading.Thread(target=self._preload, args=(alias,), daemon=True).start()
        q = self._small_json(self.fetch_dir("queue.json"), [])
        running = self.fetch_proc is not None and self.fetch_proc.poll() is None
        if self.fetch_proc is not None and not running:
            code = self.fetch_proc.returncode
            self.fetch_proc = None
            if code not in (0, 75):
                self.fetch_retry_at = now + 30
        if not q and not running:
            return
        allow, reason, limit = self._fetch_allow()
        sig = (allow, reason, limit)
        if sig != self._fetch_ctl[1:] or now - self._fetch_ctl[0] >= 15:
            self._fetch_ctl = (now, ) + sig  # type: ignore[assignment]
            try:
                p = self.fetch_control_path()
                os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
                tmp = p + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({"at": now, "allow": allow, "reason": reason, "limit_bps": limit}, f)
                os.replace(tmp, p)
            except OSError:
                pass
        if q and allow and not running and now >= self.fetch_retry_at:
            if self.fetch_proc is None:
                self.fetch_proc = start_op_process(self.cfg, "fetch_worker", {"control": self.fetch_control_path()}, detached=True)
                emit(self.cfg, "model_fetch_start", queued=len(q))

    def _usage_tick(self, now: float) -> None:
        """読み込み中のモデル（ファイルの相対パス）と最後に使った時刻を usage.json へ（取ったモデルを古い順に消す判断に使う）。"""
        sig = tuple(self.loaded)
        if sig == self._usage_sig and not (sig and now - self._usage_at >= 300):
            return
        self._usage_sig, self._usage_at = sig, now
        md = os.path.realpath(os.path.expanduser(self.cfg["models_dir"]))
        loaded: list[str] = []
        if sig:
            avail = available_models(self.cfg)
            for a in sig:
                m = avail.get(a)
                if not m:
                    continue
                f = (m.get("radiance") or {}).get("model_dir") or m["file"]
                r = os.path.realpath(os.path.expanduser(str(f)))
                if r.startswith(md + os.sep):
                    loaded.append(os.path.relpath(r, md))
        path = self.fetch_dir("usage.json")
        cur = self._small_json(path, {})
        used = dict(cur.get("used") or {})
        for r in loaded:
            used[r] = now
        if len(used) > 300:
            used = dict(sorted(used.items(), key=lambda kv: kv[1])[-300:])
        if loaded == (cur.get("loaded") or []) and not loaded:
            return
        try:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"loaded": loaded, "used": used, "at": now}, f)
            os.replace(tmp, path)
        except OSError:
            pass

    def _preload(self, model: str) -> None:
        if self.cd:
            return self.load_cd(model)
        try:
            http_get_raw(self.cfg["swap"]["port"], f"/upstream/{model}/health", self.cfg["start_timeout"])
        except OSError:
            pass
        finally:
            self._preloading = False

    def block_switch(self, model: str | None, now: float | None = None) -> dict | None:
        """別のモデルへの切り替えを断るべきなら、その説明。読み込み済み・不明な名前・保つ時間を過ぎていれば None。"""
        now = self.clock() if now is None else now
        if not model or not self.loaded or model in self.loaded:
            return None
        hold_until = self.switched_at + self.cfg["swap"]["hold_seconds"]
        if self.switched_at and now < hold_until:
            return {"hold_until": hold_until, "loaded": list(self.loaded), "requested": model}
        return None

    # ---- busy
    def busy(self) -> tuple[bool, str | None]:
        if self.game is not None:
            return True, "streaming" if self.game.source == "steamshine" else "gaming"
        if self.power_until > self.clock():
            return True, "power"
        if self.manual_disabled():
            return True, "manual"
        if self.server_state == "starting":
            return True, "loading"
        if self.server_state == "not_installed":
            return True, "not_installed"
        if self.server_state != "running":
            return True, "server_down"
        return False, None

    def status(self) -> dict:
        busy, reason = self.busy()
        gpu = gamedetect.read_gpu(self.sys_root, self.cfg["gpu_vendor"]).as_dict()
        now = self.clock()
        resume_at = None
        resume_in = None     # 再開（クールダウンの明け）まであと何秒。ゲーム・配信がまだ続いている間は None
        if self.game is not None and self.last_game_seen:
            resume_at = self.last_game_seen + self.cfg["resume_delay"]
            if self._seen == 0:
                resume_in = round(max(0.0, resume_at - now), 1)
        sw = self.cfg["swap"]
        avail = {} if self.cd else available_models(self.cfg)
        hold_until = self.switched_at + sw["hold_seconds"] if self.switched_at else None
        switching = sorted(set(self.waiting_for.values()))
        return {
            "schema": SCHEMA,
            "node": {"id": self.cfg["node_id"], "kind": self.cfg["kind"], "agent_version": VERSION, "profile": self.cfg["profile"]},
            "upstream": {"mode": self.cfg["upstream"]["mode"], "healthy": self.server_state == "running"},
            "busy": busy, "reason": reason,
            "since": self.game_since if reason in ("gaming", "streaming") else None,
            "resume_at": resume_at, "resume_in_s": resume_in, "resume_delay_s": self.cfg["resume_delay"],
            "game": self.game.as_dict() if self.game else None,
            "manual_disabled": self.manual_disabled(),
            "gpu": gpu,
            "system": gamedetect.read_memory(self.proc_root),
            "server": {"state": self.server_state, "pid": self.proc.pid if self.proc else None,
                       "loaded": list(self.loaded), "available": list(self.cd_available) if self.cd else sorted(avail),
                       "runtimes": {} if self.cd else {a: avail[a]["runtime"] for a in sorted(avail)},
                       "model_slots": {} if self.cd else {a: avail[a]["parallel"] for a in sorted(avail)},
                       "slots": self.slots,
                       "missing": list(self._missing[1]) if self.server_state == "not_installed" else [],
                       "last_error": self.last_error},
            "switching": switching[0] if switching else None,
            "switch_cost": {"seconds": sw["switch_cost_seconds"], "hold_seconds": sw["hold_seconds"],
                            "hold_until": hold_until if hold_until and hold_until > now else None},
            "inflight": self.inflight.count(),
            "lend": {"inflight": self.inflight.count("lend"), "max": LEND_MAX} if self.cd else None,      # null = 後ろに ControlDeck が無く、貸せない
            "fetch": self.fetch_status(),
            "ops": ops_enabled(self.cfg),
            "time": now,
        }


def _which(name: str) -> str:
    for d in os.environ.get("PATH", "/usr/bin:/bin").split(":"):
        p = os.path.join(d, name)
        if os.access(p, os.X_OK):
            return p
    return ""


def ops_enabled(cfg: dict) -> list[str]:
    r = cfg["remote_ops"]
    out = ["diag", "events"]
    if r.get("power"):
        out.append("power")
    if r.get("update"):
        out += ["update", "rollback"]
    if r.get("logs"):
        out.append("logs")
    if r.get("models"):
        out.append("models")
    return out


def mark_lkg(cfg: dict) -> bool:
    """この版を「最後に正常だった版」とする（版と設定の控え。guard.sh がループのときにここへ戻す）。"""
    try:
        sd = os.path.expanduser(cfg["state_dir"])
        os.makedirs(sd, mode=0o700, exist_ok=True)
        cur = ""
        app = os.path.expanduser("~/controldeck-node/current")
        if os.path.islink(app):
            cur = os.path.basename(os.readlink(app))
        ver = cur or VERSION
        prev = ""
        try:
            with open(os.path.join(sd, "lkg")) as f:
                prev = f.read().strip()
        except OSError:
            pass
        src = cfg.get("_config_path")
        if src and os.path.exists(src):
            with open(src, "rb") as f:
                data = f.read()
            tmp = os.path.join(sd, "lkg-config.json.tmp")
            with open(tmp, "wb") as f:
                f.write(data)
            os.chmod(tmp, 0o600)
            os.replace(tmp, os.path.join(sd, "lkg-config.json"))
        with open(os.path.join(sd, "lkg.tmp"), "w") as f:
            f.write(ver + "\n")
        os.replace(os.path.join(sd, "lkg.tmp"), os.path.join(sd, "lkg"))
        if prev != ver:
            emit(cfg, "lkg", lkg=ver)
        return True
    except OSError:
        return False


# ---------------------------------------------------------------- 必要時起動の操作（agentops.py を別のプロセスで）
def start_op_process(cfg: dict, op: str, payload: dict, *, detached: bool = False):
    """agentops.py <op> を起こす。入力は stdin の JSON 1 つ（鍵・本文は渡さない）。detached は応答を待たない（電源）。"""
    import subprocess

    data = json.dumps({**payload, "config": cfg.get("_config_path", ""), "state_dir": os.path.expanduser(cfg["state_dir"]),
                       "agent_dir": HERE, "version": VERSION}).encode()
    p = subprocess.Popen([sys.executable, "-I", "-S", "-c", AGENTOPS_CODE, HERE, op], stdin=subprocess.PIPE,
                         stdout=subprocess.DEVNULL if detached else subprocess.PIPE, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
    try:
        p.stdin.write(data)
        p.stdin.close()
    except OSError:
        pass
    return p


# ---------------------------------------------------------------- 受付（1 本の selectors の輪）
REASONS = {200: "OK", 202: "Accepted", 204: "No Content", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 409: "Conflict",
           411: "Length Required", 413: "Payload Too Large", 429: "Too Many Requests", 431: "Request Header Fields Too Large",
           500: "Internal Server Error", 502: "Bad Gateway", 503: "Service Unavailable", 504: "Gateway Timeout"}


def busy_body(sup: Supervisor) -> dict:
    st = sup.status()
    msg = {"gaming": "ゲーム中のため使えません", "streaming": "配信中（SteamShine）のため使えません", "manual": "手動で使わない設定です",
           "loading": "モデルを読み込み中です", "server_down": "推論サーバが動いていません",
           "not_installed": "推論の部品（llama-swap・llama-server・モデル）がまだ置かれていません", "power": "電源の操作中です"}.get(st["reason"] or "", "使えません")
    return {"error": {"message": msg, "type": "node_busy", "code": st["reason"]}, "status": st}


class Conn:
    __slots__ = ("sock", "peer", "state", "inbuf", "out", "method", "target", "path", "query", "headers", "need", "body", "file",
                 "deadline", "up", "up_out", "token", "started", "close_after", "switching", "op", "op_buf", "op_deadline", "op_name",
                 "paused", "client", "cid", "op_extra", "old", "up_head", "sse", "chunks")

    def __init__(self, sock, peer: str, tls: bool) -> None:
        self.sock, self.peer = sock, peer
        self.state = "hs" if tls else "head"
        self.inbuf, self.out = bytearray(), bytearray()
        self.method = self.target = self.path = self.query = ""
        self.headers: dict[str, str] = {}
        self.need = 0
        self.body = bytearray()
        self.file = None
        self.deadline = time.monotonic() + 30
        self.up = None
        self.up_out = b""
        self.token = 0
        self.started = False
        self.close_after = False
        self.switching = False
        self.op = None
        self.op_buf = bytearray()
        self.op_deadline = 0.0
        self.op_name = ""
        self.paused = False
        self.client: dict | None = None
        self.cid = ""
        self.old = False                         # 依頼者が HTTP/1.0（chunked を読めないので、ほどいて渡す）
        self.up_head: bytearray | None = bytearray()     # 上流の応答の頭（揃うまで）。揃ったら None
        self.sse = False
        self.chunks: Chunks | None = None        # 上流の応答が chunked のとき
        self.op_extra: tuple | None = None       # (ペアの応答の本体, 見出し)。操作の結果を network として足して返す


class AgentServer:
    """受付の口。接続ごとのスレッドを作らず、1 本の輪で受付・鍵・中継・必要時起動の操作の待ちを回す。"""

    def __init__(self, cfg: dict, sup: Supervisor, lsock, ssl_ctx=None, pending: dict | None = None) -> None:
        """lsock は待ち受けのソケット 1 つかその並び（空でもよい）。pending は bind できなかった {住所: 理由}（10 秒ごとに再試行）。"""
        self.cfg, self.sup, self.ssl_ctx = cfg, sup, ssl_ctx
        self.lsocks: list[socket.socket] = [] if lsock is None else (list(lsock) if isinstance(lsock, (list, tuple)) else [lsock])
        self.lsock = self.lsocks[0] if self.lsocks else None
        self.listen_pending: dict[str, str] = dict(pending or {})
        self._retry_at = time.monotonic() + 10
        self.sel = selectors.DefaultSelector()
        self.server_address = self.lsock.getsockname() if self.lsock else (listen_hosts(cfg)[0], int(cfg["listen_port"]))
        self._r, self._w = socket.socketpair()
        for s in (*self.lsocks, self._r, self._w):
            s.setblocking(False)
        for s in self.lsocks:
            self.sel.register(s, selectors.EVENT_READ, ("listen", s))
        self.sel.register(self._r, selectors.EVENT_READ, ("wake", None))
        self.conns: set[Conn] = set()
        self._masks: dict[int, int] = {}
        self._stop = False
        self._done = threading.Event()
        self.ops_running = 0
        self.peer_nets = parse_peers(cfg.get("allowed_peers"))
        self.peer_rejects = 0                      # 拒んだ接続の数（/diag）
        self._reject_logged: dict[str, float] = {}  # IP → 最後に監査へ書いた monotonic（同じ IP は 1 分に 1 行）
        sup.inflight.wake = self.wake
        self.pair = PairState()
        self.clients: list[dict] = load_clients(cfg)
        self._clients_dirty_at = time.monotonic()               # last_used_at を最後にディスクへ書いた時刻（5 分に 1 回まで）
        self.cert_sha256 = ""                      # 自分の証明書の sha256（16 進 64 桁。TLS なしは空）
        self.ctl_lsock: socket.socket | None = None
        self.ctl_conns: dict = {}                  # fd → [sock, 受信済み, 期限]
        self.ctl_error = ""
        self.ctl_path = ctl_path(cfg)
        self._open_ctl()

    # ---- 輪
    def wake(self) -> None:
        try:
            self._w.send(b"x")
        except OSError:
            pass

    def shutdown(self) -> None:
        self._stop = True
        self.wake()
        self._done.wait(5)

    def serve_forever(self) -> None:
        try:
            while not self._stop:
                for key, mask in self.sel.select(0.5):
                    kind, c = key.data
                    try:
                        if kind == "listen":
                            self._accept(c)
                        elif kind == "wake":
                            try:
                                self._r.recv(4096)
                            except OSError:
                                pass
                        elif kind == "client":
                            self._client_event(c, mask)
                        elif kind == "up":
                            self._up_event(c, mask)
                        elif kind == "op":
                            self._op_event(c)
                        elif kind == "ctl_listen":
                            self._ctl_accept()
                        elif kind == "ctl":
                            self._ctl_event(c)
                    except Exception as exc:  # noqa: BLE001 - 1 つの接続の失敗で輪を止めない
                        self.sup.last_error = f"受付の例外: {exc.__class__.__name__}"
                        if c is not None:
                            self._close(c)
                self._housekeeping()
                self.sup.loop_beat = time.monotonic()
        finally:
            for c in list(self.conns):
                self._close(c)
            for s in (*self.lsocks, self._r, self._w):
                try:
                    s.close()
                except OSError:
                    pass
            for ent in list(self.ctl_conns.values()):
                self._ctl_close(ent[0])
            if self.ctl_lsock is not None:
                try:
                    self.ctl_lsock.close()
                    os.unlink(self.ctl_path)
                except OSError:
                    pass
            self.sel.close()
            self._done.set()

    def _set(self, sock, data, read: bool, write: bool) -> None:
        if sock is None:
            return
        fd = sock.fileno()
        if fd < 0:
            return
        mask = (selectors.EVENT_READ if read else 0) | (selectors.EVENT_WRITE if write else 0)
        cur = self._masks.get(fd)
        if mask == 0:
            if cur is not None:
                self.sel.unregister(sock)
                self._masks.pop(fd, None)
        elif cur is None:
            self.sel.register(sock, mask, data)
            self._masks[fd] = mask
        elif cur != mask:
            self.sel.modify(sock, mask, data)
            self._masks[fd] = mask

    def _drop(self, sock) -> None:
        if sock is None:
            return
        try:
            fd = sock.fileno()
            if fd >= 0 and fd in self._masks:
                self.sel.unregister(sock)
                self._masks.pop(fd, None)
        except (OSError, ValueError, KeyError):
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _retry_listen(self) -> None:
        """bind できなかった住所を 10 秒ごとに再試行する（落ちない。FREEBIND が無い環境でも、住所が現れたら待ち受けが始まる）。"""
        now = time.monotonic()
        if not self.listen_pending or now < self._retry_at:
            return
        self._retry_at = now + 10
        for host in list(self.listen_pending):
            try:
                s = open_listener(host, int(self.cfg["listen_port"]) or self.server_address[1])
            except OSError as exc:
                self.listen_pending[host] = errno.errorcode.get(exc.errno or 0, "OSError")
                continue
            s.setblocking(False)
            self.lsocks.append(s)
            self.lsock = self.lsock or s
            self.sel.register(s, selectors.EVENT_READ, ("listen", s))
            del self.listen_pending[host]

    def _accept(self, listener=None) -> None:
        listener = listener or self.lsock
        while True:
            try:
                sock, addr = listener.accept()
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return
            if self.peer_nets and not peer_allowed(str(addr[0]) if addr else "", self.peer_nets):
                self._reject_peer(sock, str(addr[0]) if addr else "")   # 握手の前に閉じる（鍵の総当たりも受けない）
                continue
            if len(self.conns) >= CONNS_MAX:       # 溜めて待たせず、すぐ閉じる（相手はつなぎ直せる）
                sock.close()
                continue
            sock.setblocking(False)
            tls = self.ssl_ctx is not None
            if tls:
                try:
                    sock = self.ssl_ctx.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
                except OSError:
                    sock.close()
                    continue
            c = Conn(sock, str(addr[0]) if addr else "", tls)
            self.conns.add(c)
            self._set(c.sock, ("client", c), True, False)

    def _reject_peer(self, sock, host: str) -> None:
        try:
            sock.close()
        except OSError:
            pass
        self.peer_rejects += 1
        now = time.monotonic()
        last = self._reject_logged.get(host)
        if last is not None and now - last < 60:
            return
        if len(self._reject_logged) >= 256:        # 溜め込まない: 古い物を捨てる
            self._reject_logged = {h: t for h, t in self._reject_logged.items() if now - t < 60}
            if len(self._reject_logged) >= 256:
                self._reject_logged.clear()
        self._reject_logged[host] = now
        audit(self.cfg, "connect", "denied", host, reason="peer_not_allowed")

    # ---- 手元の操作口（ctl.sock。決まった要求だけ: pair_open・status。任意の操作は受けない）
    def _open_ctl(self) -> None:
        path = self.ctl_path
        try:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                    probe.settimeout(0.5)
                    probe.connect(path)
                self.ctl_error = "ctl.sock は別の代理が使っています"      # 動いている相手の口は奪わない
                return
            except OSError:
                pass
            try:
                os.unlink(path)
            except OSError:
                pass
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            old = os.umask(0o177)
            try:
                s.bind(path)
            finally:
                os.umask(old)
            os.chmod(path, 0o600)
            s.listen(4)
            s.setblocking(False)
        except OSError as exc:
            self.ctl_error = f"ctl.sock を作れません: {exc.__class__.__name__}"
            return
        self.ctl_lsock = s
        self.sel.register(s, selectors.EVENT_READ, ("ctl_listen", s))

    def _ctl_accept(self) -> None:
        while True:
            try:
                sock, _ = self.ctl_lsock.accept()
            except OSError:
                return
            sock.setblocking(False)
            if len(self.ctl_conns) >= 8:
                sock.close()
                continue
            self.ctl_conns[sock.fileno()] = [sock, b"", time.monotonic() + 3]
            self.sel.register(sock, selectors.EVENT_READ, ("ctl", sock))

    def _ctl_close(self, sock) -> None:
        self.ctl_conns.pop(sock.fileno(), None)
        try:
            self.sel.unregister(sock)
        except (KeyError, ValueError):
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _ctl_event(self, sock) -> None:
        ent = self.ctl_conns.get(sock.fileno())
        if ent is None:
            return
        try:
            chunk = sock.recv(2048)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            return self._ctl_close(sock)
        if not chunk:
            return self._ctl_close(sock)
        ent[1] += chunk
        if b"\n" not in ent[1] and len(ent[1]) < 1024:
            return
        reply = self.ctl_request(ent[1].split(b"\n", 1)[0] if len(ent[1]) < 1024 else b"")
        try:
            sock.setblocking(True)
            sock.settimeout(1.0)
            sock.sendall(json.dumps(reply, ensure_ascii=False).encode() + b"\n")
        except OSError:
            pass
        self._ctl_close(sock)

    def ctl_request(self, raw: bytes) -> dict:
        """決まった要求だけ: {"op":"pair_open"}（窓を開く）・{"op":"status"}（状態を読む）。それ以外は断る。"""
        try:
            req = json.loads(raw)
        except ValueError:
            return {"ok": False, "error": "bad_request"}
        op = req.get("op") if isinstance(req, dict) else None
        if op == "pair_open":
            role = req.get("role", "user")
            if role not in ROLES:
                return {"ok": False, "error": "bad_role"}
            if len(self.clients) >= CLIENTS_MAX:
                return {"ok": False, "error": "too_many_clients"}
            code = self.pair.open(role)
            audit(self.cfg, "pair_open", "ok", "ctl", role=role)
            return {"ok": True, "code": code, "role": role, "expires_in": self.pair.remaining(), "fingerprint": short_fingerprint(self.cert_sha256),
                    "tls": bool(self.cert_sha256)}
        if op == "status":
            return {"ok": True, "status": self.sup.status(), "fingerprint": short_fingerprint(self.cert_sha256),
                    "pair": {"open": self.pair.accepting(), "expires_in": self.pair.remaining() if self.pair.accepting() else 0,
                             "role": self.pair.role if self.pair.accepting() else None},
                    "clients": [public_client(x) for x in self.clients], "allow_introductions": bool(self.cfg.get("allow_introductions", True)),
                    "last_yield": self.sup.last_yield}
        if op in ("revoke", "promote"):
            cid = str(req.get("id") or "")
            code, err = self.revoke_client(cid, "ctl") if op == "revoke" else self.promote_client(cid, "ctl", False)
            return {"ok": code == 200, "error": err, "clients": [public_client(x) for x in self.clients]}
        return {"ok": False, "error": "unknown_op"}

    # ---- ペア（CONTRACT.md 1.1 節）
    def _pair_info(self) -> dict:
        n = self.cfg      # ペアの前でも LAN の誰からも読める。出すのはこれだけ（profile・機器の数・住所は出さない）
        return {"schema": PAIR_SCHEMA, "name": n["node_id"], "kind": n["kind"], "version": VERSION,
                "pairing_open": self.pair.accepting(), "cert_sha256": short_fingerprint(self.cert_sha256)}

    def _pair(self, c: Conn) -> None:
        import base64
        import hashlib

        p, m = c.path, c.method
        notfound = {"error": {"message": "not found", "type": "not_found"}}
        if p == "/pair/info" and m == "GET":
            return self._respond(c, 200, self._pair_info())
        if p == "/pair/confirm" and m == "POST":
            pair = self.pair
            if not pair.check_pending(c.headers.get("authorization")):
                audit(self.cfg, "pair_confirm", "denied", c.peer, reason="no_pending")
                return self._respond(c, 401, {"error": {"message": "保留の鍵が必要です", "type": "unauthorized"}}, {"WWW-Authenticate": "Bearer"})
            new = dict(pair.pending)
            try:
                err = self.add_client(new, "pair")
            except OSError:
                audit(self.cfg, "pair_confirm", "error", c.peer, client_id=new["id"], reason="write")
                return self._respond(c, 500, {"error": {"message": "設定を書けません", "type": "internal"}})
            if err:
                audit(self.cfg, "pair_confirm", "error", c.peer, client_id=new["id"], reason=err)
                return self._respond(c, 409, {"error": {"message": "機器が多すぎます", "type": "refused", "code": err}})
            pair.close()
            audit(self.cfg, "pair_confirm", "ok", c.peer, client_id=new["id"], role=new["role"])
            emit(self.cfg, "paired", peer=c.peer, client_id=new["id"], role=new["role"])
            return self._respond_empty(c, 204)
        if p == "/pair" and m == "POST":
            pair = self.pair
            if not pair.accepting():
                return self._respond(c, 404, notfound)
            ip = c.peer[7:] if c.peer.startswith("::ffff:") else c.peer
            if pair.ip_limited(ip):
                return self._respond(c, 429, {"error": {"message": "誤りが多すぎます", "type": "rate_limited", "code": "too_many"}}, {"Retry-After": "600"})
            body = self._json_body(c)
            code = body.get("code")
            if not isinstance(code, str) or not pair.check_code(code):
                n = pair.note_fail(ip)
                audit(self.cfg, "pair_fail", "denied", c.peer, attempts=n, closed=not pair.accepting())
                return self._respond(c, 403, {"error": {"message": "番号が違います", "type": "refused", "code": "bad_code"}})
            key = "cdn-" + base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
            name = re.sub(r"[^\w .:@-]", "", str(body.get("client_name") or ""))[:64] or "名無しの機器"
            pair.pending = new_client(name, hashlib.sha256(key.encode()).hexdigest(), pair.role)
            pair.code = None                                 # 番号は使用済み（保留の鍵は窓の期限まで有効）
            audit(self.cfg, "pair_ok", "ok", c.peer, client_id=pair.pending["id"], role=pair.role, client_name=name)
            n = self.cfg
            base = {"api_key": key, "cert_sha256": self.cert_sha256, "node_id": n["node_id"], "name": n["node_id"],
                                          "kind": n["kind"], "profile": n["profile"], "version": VERSION,
                    "client_id": pair.pending["id"], "role": pair.role}
            # 登録に要る情報（MAC・住所・WoL の見込み・電源の可否）を読むだけで集めて足す。ペアの前の /pair/info には出さない
            return self._start_op(c, "netinfo", {}, extra=(base, {"Cache-Control": "no-store"}))
        self._respond(c, 404, notfound)

    # ---- 機器の鍵の一覧の操作（手元の ctl・primary からの遠隔の /control/clients が共通で使う）
    def add_client(self, new: dict, via: str) -> str:
        """保留の機器を本採用にする。ほかの機器の鍵は無効にしない。role=primary なら今の primary を controller に下げ、設定の api_key_sha256 も入れ替える。
        失敗の符号（空なら成功）。ディスクを書けなければ OSError（メモリは変えない）。"""
        if len(self.clients) >= CLIENTS_MAX:
            return "too_many_clients"
        lst = [dict(x) for x in self.clients]
        demoted = ""
        if new["role"] == "primary":
            for x in lst:
                if x["role"] == "primary":
                    x["role"], demoted = "controller", x["id"]
            write_config_key(self.cfg, new["key_sha256"])
        lst.append(new)
        save_clients(self.cfg, lst)
        self.clients = lst
        if new["role"] == "primary":
            self.cfg["api_key_sha256"] = new["key_sha256"]
            audit(self.cfg, "primary_changed", "ok", via, client_id=new["id"], demoted=demoted)
            emit(self.cfg, "primary_changed", client_id=new["id"], demoted=demoted)
        return ""

    def revoke_client(self, cid: str, actor: str) -> tuple[int, str]:
        """機器を切る。primary は消せない（先に別の機器を primary にする）。(HTTP の状態, 符号)。"""
        target = next((x for x in self.clients if x["id"] == cid), None)
        if target is None:
            return 404, "not_found"
        if target["role"] == "primary":
            return 409, "primary_protected"
        lst = [x for x in self.clients if x["id"] != cid]
        try:
            save_clients(self.cfg, lst)
        except OSError:
            return 500, "write"
        self.clients = lst
        audit(self.cfg, "client_revoke", "ok", actor, client_id=cid, name=target["name"])
        emit(self.cfg, "client_revoked", client_id=cid, name=target["name"], by=actor)
        return 200, ""

    def promote_client(self, cid: str, actor: str, only_controller: bool) -> tuple[int, str]:
        """機器を primary にし、今の primary を controller に下げる。遠隔（only_controller）は controller だけが対象。"""
        target = next((x for x in self.clients if x["id"] == cid), None)
        if target is None:
            return 404, "not_found"
        if target["role"] == "primary":
            return 409, "already_primary"
        if only_controller and target["role"] != "controller":
            return 409, "not_controller"
        lst = [dict(x) for x in self.clients]
        demoted = ""
        for x in lst:
            if x["role"] == "primary":
                x["role"], demoted = "controller", x["id"]
            if x["id"] == cid:
                x["role"] = "primary"
        try:
            write_config_key(self.cfg, target["key_sha256"])
            save_clients(self.cfg, lst)
        except OSError:
            return 500, "write"
        self.clients = lst
        self.cfg["api_key_sha256"] = target["key_sha256"]
        audit(self.cfg, "primary_changed", "ok", actor, client_id=cid, demoted=demoted)
        emit(self.cfg, "primary_changed", client_id=cid, demoted=demoted, by=actor)
        return 200, ""

    def _clients_route(self, c: Conn) -> None:
        """primary だけ。GET /control/clients・POST /control/clients/{id}/revoke|promote。"""
        if c.client is None or c.client["role"] != "primary":
            return self._refuse(c, "clients", "機器の管理は primary だけです", 403, "forbidden_role")
        parts = c.path.strip("/").split("/")          # control clients [id action]
        if len(parts) == 2 and c.method == "GET":
            return self._respond(c, 200, {"clients": [public_client(x) for x in self.clients], "allow_introductions": bool(self.cfg.get("allow_introductions", True))})
        if len(parts) == 4 and c.method == "POST" and parts[3] in ("revoke", "promote") and re.fullmatch(r"c-[0-9a-f]{8}", parts[2]):
            if parts[2] == c.cid and parts[3] == "revoke":
                return self._refuse(c, "client_revoke", "primary 自身は遠隔から消せません", 409, "primary_protected")
            code, err = (self.revoke_client(parts[2], c.cid) if parts[3] == "revoke" else self.promote_client(parts[2], c.cid, True))
            if code != 200:
                return self._refuse(c, f"client_{parts[3]}", f"できません（{err}）", code, err)
            return self._respond(c, 200, {"ok": True, "clients": [public_client(x) for x in self.clients]})
        audit(self.cfg, c.path, "denied", c.peer, client_id=c.cid, reason="unknown_op")
        self._respond(c, 404, {"error": {"message": "not found", "type": "not_found"}})

    def _respond_empty(self, c: Conn, code: int) -> None:
        head = [f"HTTP/1.1 {code} {REASONS.get(code, 'OK')}", "Content-Length: 0", "Connection: close", f"Server: controldeck-node/{VERSION}"]
        c.out += ("\r\n".join(head) + "\r\n\r\n").encode()
        c.state, c.close_after = "done", True
        self._set(c.sock, ("client", c), False, True)

    # ---- 読み書き
    def _recv(self, sock) -> bytes | None:
        """読めた分（無ければ b""）。相手が閉じたら None。"""
        import_ssl = sys.modules.get("ssl")
        buf = bytearray()
        while True:
            try:
                chunk = sock.recv(65536)
            except (BlockingIOError, InterruptedError):
                break
            except OSError as exc:
                if import_ssl is not None and isinstance(exc, (import_ssl.SSLWantReadError, import_ssl.SSLWantWriteError)):
                    break
                return None if not buf else bytes(buf)
            if not chunk:
                return None if not buf else bytes(buf)
            buf += chunk
            if len(buf) >= 256 * 1024 or (import_ssl is None or not hasattr(sock, "pending")) and len(chunk) < 65536:
                if not (hasattr(sock, "pending") and sock.pending()):
                    break
        return bytes(buf)

    def _send(self, sock, data) -> int:
        ssl_mod = sys.modules.get("ssl")
        try:
            return sock.send(data)
        except (BlockingIOError, InterruptedError):
            return 0
        except OSError as exc:
            if ssl_mod is not None and isinstance(exc, (ssl_mod.SSLWantReadError, ssl_mod.SSLWantWriteError)):
                return 0
            raise

    def _client_event(self, c: Conn, mask: int) -> None:
        if c.state == "hs":
            ssl_mod = sys.modules["ssl"]
            try:
                c.sock.do_handshake()
                c.state = "head"
                c.deadline = time.monotonic() + 30
            except ssl_mod.SSLWantReadError:
                self._set(c.sock, ("client", c), True, False)
                return
            except ssl_mod.SSLWantWriteError:
                self._set(c.sock, ("client", c), False, True)
                return
            except OSError:
                self._close(c)
                return
            self._set(c.sock, ("client", c), True, False)
        if mask & selectors.EVENT_WRITE and c.out:
            try:
                n = self._send(c.sock, c.out)
            except OSError:
                self._close(c)
                return
            del c.out[:n]
            if c.paused and len(c.out) < OUT_HIGH // 2 and c.up is not None:
                c.paused = False
                self._set(c.up, ("up", c), True, bool(c.up_out))
        if mask & selectors.EVENT_READ or c.state == "head":
            data = self._recv(c.sock)
            if data is None:
                if c.state in ("head", "body") or c.up is not None or c.op is not None:
                    self._close(c)
                    return
            elif data and c.state in ("head", "body"):
                self._feed(c, data)
        if c.sock is None:
            return
        if not c.out and c.close_after and c.up is None and c.op is None:
            self._close(c)
            return
        self._set(c.sock, ("client", c), c.state in ("head", "body", "proxy", "op"), bool(c.out))

    def _feed(self, c: Conn, data: bytes) -> None:
        if c.state == "head":
            c.inbuf += data
            idx = c.inbuf.find(b"\r\n\r\n")
            if idx < 0:
                if len(c.inbuf) > HEAD_MAX:
                    self._respond(c, 431, {"error": {"message": "ヘッダが大きすぎます", "type": "bad_request"}})
                return
            head, rest = bytes(c.inbuf[:idx]), bytes(c.inbuf[idx + 4:])
            c.inbuf = bytearray()
            lines = head.decode("latin-1").split("\r\n")
            try:
                if any(ch in line for line in lines for ch in "\r\n\0"):       # 単独の改行を上流が行の終わりと読むと、見出しや別の要求を差し込める
                    raise ValueError
                c.method, c.target, version = lines[0].split(" ", 2)
                c.old = version == "HTTP/1.0"
            except ValueError:
                self._respond(c, 400, {"error": {"message": "要求の形が正しくありません", "type": "bad_request"}})
                return
            for line in lines[1:]:
                k, _, v = line.partition(":")
                c.headers[k.strip().lower()] = v.strip()
            c.path, _, c.query = c.target.partition("?")
            if "transfer-encoding" in c.headers:
                self._respond(c, 411, {"error": {"message": "Content-Length が要ります", "type": "bad_request"}})
                return
            try:
                c.need = int(c.headers.get("content-length") or 0)
            except ValueError:
                c.need = -1
            if not self._authorized(c):
                return
            cap = self._body_cap(c)
            if c.need < 0 or c.need > cap:
                self._respond(c, 413, {"error": {"message": "本文が大きすぎます", "type": "bad_request"}})
                return
            if c.need > BUFFER_SMALL and c.need + sum(x.need for x in self.conns if x.file is None and (x.state == "body" or x.up_out)) > BUFFER_MAX:
                return self._relay_full(c)
            if c.path == "/control/update" and c.method == "POST":
                if not self._open_upload(c):
                    return
            c.state = "body"
            data = rest
        if c.state == "body":
            if c.client is not None:           # 遅い回線の大きい本文を、届いている間は切らない（鍵を確かめた相手だけ）
                c.deadline = time.monotonic() + 30
            if c.file is not None:
                take = data[:c.need]
                try:
                    c.file.write(take)
                except OSError:
                    self._respond(c, 500, {"error": {"message": "受け取った更新を書けません（ディスクの空き）", "type": "internal"}})
                    return
                c.need -= len(take)
            else:
                c.body += data[:c.need - len(c.body)]
            if (c.file is not None and c.need <= 0) or (c.file is None and len(c.body) >= c.need):
                c.state = "wait"
                self._handle(c)

    def _client_for(self, header: str | None) -> dict | None:
        """Authorization の鍵に合う機器（全部を同じ手間で照らす）。設定の api_key_sha256 が替わっていれば（genkey・試験）primary の鍵を写し直す。"""
        import hashlib
        import hmac

        if not header or not header.lower().startswith("bearer "):
            return None
        sha = self.cfg.get("api_key_sha256") or ""
        prim = next((x for x in self.clients if x["role"] == "primary"), None)
        if sha and (prim is None or prim["key_sha256"] != sha):
            self.clients = load_clients(self.cfg)
        given = hashlib.sha256(header[7:].strip().encode()).hexdigest()
        hit = None
        for x in self.clients:
            if hmac.compare_digest(given, x["key_sha256"]) and hit is None:
                hit = x
        return hit

    def _authorized(self, c: Conn) -> bool:
        if c.path in ("/pair", "/pair/info", "/pair/confirm"):     # ペアの口は鍵なし（窓・番号・保留の鍵で守る）。allowed_peers は accept で先に効いている
            return True
        cl = self._client_for(c.headers.get("authorization"))
        if cl is not None:
            c.client, c.cid = cl, cl["id"]
            cl["last_used_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            if not role_allows(cl["role"], c.method, c.path):
                audit(self.cfg, c.path, "denied", c.peer, client_id=c.cid, reason="role", role=cl["role"])
                self._respond(c, 403, {"error": {"message": f"この機器の役割（{cl['role']}）では使えない操作です", "type": "refused", "code": "forbidden_role"}})
                return False
            return True
        if c.path.startswith("/control/") or c.path == "/diag":
            audit(self.cfg, c.path, "denied", c.peer, reason="key")
        self._respond(c, 401, {"error": {"message": "鍵が必要です", "type": "unauthorized"}}, {"WWW-Authenticate": "Bearer"})
        return False

    def _body_cap(self, c: Conn) -> int:
        if c.path == "/control/update":
            return int(self.cfg["remote_ops"]["max_package_mb"]) * 1024 * 1024
        if c.path.startswith("/pair"):
            return PAIR_BODY_MAX
        return next((cap for start, cap in BODY_MAX.items() if c.path.startswith(start)), BODY_MAX["/control"])

    def _respond(self, c: Conn, code: int, obj: dict, extra: dict | None = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        head = [f"HTTP/1.1 {code} {REASONS.get(code, 'OK')}", "Content-Type: application/json; charset=utf-8",
                f"Content-Length: {len(body)}", "Connection: close", f"Server: controldeck-node/{VERSION}"]
        head += [f"{k}: {v}" for k, v in (extra or {}).items()]
        c.out += ("\r\n".join(head) + "\r\n\r\n").encode() + (body if c.method != "HEAD" else b"")
        c.state, c.close_after = "done", True
        c.deadline = max(c.deadline, time.monotonic() + 30)      # 長くかかった操作の答えを、書く前に閉じない
        self._set(c.sock, ("client", c), False, True)

    def _busy_503(self, c: Conn) -> None:
        body = busy_body(self.sup)
        self._respond(c, 503, body, {"X-Node-Busy": body["error"]["code"] or "busy", "Retry-After": "30"})

    def _relay_full(self, c: Conn) -> None:
        """中継か本文の置き場がいっぱい。使えない状態（X-Node-Busy）ではないので、待てば通る 503 で返す。"""
        self._respond(c, 503, {"error": {"message": "この機械の中継がいっぱいです。少し待ってから、もう一度頼んでください", "type": "busy", "code": "relay_full"}},
                      {"Retry-After": "2"})

    def _close(self, c: Conn) -> None:
        if c.up is not None:
            self._drop(c.up)
            c.up = None
        if c.token:
            self.sup.inflight.remove(c.token)
            self.sup.waiting_for.pop(c.token, None)
            c.token = 0
        if c.op is not None:
            self._end_op(c, kill=True)
        if c.file is not None:
            try:
                c.file.close()
            except OSError:
                pass
            c.file = None
        if c.sock is not None:
            self._drop(c.sock)
            c.sock = None
        self.conns.discard(c)

    # ---- 道（決まった操作だけ）
    def _handle(self, c: Conn) -> None:
        sup, p, m = self.sup, c.path, c.method
        if p == "/pair" or p.startswith("/pair/"):
            return self._pair(c)
        if p == "/control/clients" or p.startswith("/control/clients/"):
            return self._clients_route(c)
        if p == "/status" and m == "GET":
            return self._respond(c, 200, sup.status())
        if p == "/health" and m == "GET":
            st = sup.status()
            if st["busy"]:
                return self._respond(c, 503, {"status": "busy", "busy": True, "reason": st["reason"], "game": st["game"]},
                                     {"X-Node-Busy": st["reason"] or "busy"})
            return self._respond(c, 200, {"status": "ok", "busy": False, "reason": None, "game": None})
        if p in ("/control/disable", "/control/enable") and m == "POST":
            sup.set_manual(p.endswith("disable"))
            audit(self.cfg, p, "ok", c.peer, client_id=c.cid)
            return self._respond(c, 200, {"manual_disabled": sup.manual_disabled()})
        if p == "/control/events" and m == "GET":
            after = 0
            for part in c.query.split("&"):
                k, _, v = part.partition("=")
                if k == "after" and v.isdigit():
                    after = int(v)
            return self._respond(c, 200, {"events": read_events(self.cfg, after), "version": VERSION})
        if p == "/diag" and m == "GET":
            return self._start_op(c, "diag", {"status": sup.status(), "rss_core_kb": rss_kb(),
                                              "child_restarts": [{"at": t, "reason": r} for t, r in sup.child_restarts],
                                              "child_paused_until": sup.child_paused_until,
                                              "ops_running": self.ops_running, "threads": threading.active_count(),
                                              "uptime_s": round(time.monotonic() - sup.boot_mono, 1), "lkg_marked": sup.lkg_marked,
                                              "stream_source": sup.stream_src, "last_yield": sup.last_yield,
                                              "allowed_peers": list(self.cfg.get("allowed_peers") or []),
                                              "peer_rejects": self.peer_rejects,
                                              "listen_pending": dict(self.listen_pending),
                                              "listen_hosts": listen_hosts(self.cfg),
                                              "ctl": {"path": self.ctl_path, "error": self.ctl_error, "pairing_open": self.pair.accepting()}})
        if p == "/control/power" and m == "POST":
            return self._power(c)
        if p == "/control/update" and m == "POST":
            return self._update(c)
        if p == "/control/rollback" and m == "POST":
            if not self.cfg["remote_ops"].get("update"):
                return self._refuse(c, "rollback", "この機械では遠隔の更新を切っています")
            return self._start_op(c, "rollback", {})
        if p == "/control/logs" and m == "GET":
            if not self.cfg["remote_ops"].get("logs"):
                return self._refuse(c, "logs", "この機械では遠隔のログを切っています")
            q = dict(part.partition("=")[::2] for part in c.query.split("&") if part)
            return self._start_op(c, "logs", {"source": q.get("source", "agent"), "lines": q.get("lines", "200")})
        if p == "/control/cache" or p.startswith("/control/cache/"):
            return self._cache(c)
        if p.startswith("/control/models"):
            return self._models(c)
        if p == "/v1/models" and m == "GET":
            if sup.cd:
                return self._proxy(c) if "kind=infer" in c.query.split("&") else self._list_models_cd(c)
            return self._list_models(c)
        if p.startswith("/v1/") or p == "/v1":
            return self._proxy(c)
        if p.startswith("/control/"):
            audit(self.cfg, p, "denied", c.peer, client_id=c.cid, reason="unknown_op")
        self._respond(c, 404, {"error": {"message": "not found", "type": "not_found"}})

    def _refuse(self, c: Conn, op: str, msg: str, code: int = 403, err: str = "disabled") -> None:
        audit(self.cfg, op, "denied", c.peer, client_id=c.cid, reason=err)
        self._respond(c, code, {"error": {"message": msg, "type": "refused", "code": err}})

    def _json_body(self, c: Conn) -> dict:
        try:
            data = json.loads(bytes(c.body) or b"{}")
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def _power(self, c: Conn) -> None:
        sup, body = self.sup, self._json_body(c)
        action, force = str(body.get("action") or ""), bool(body.get("force"))
        if not self.cfg["remote_ops"].get("power"):
            return self._refuse(c, "power", "この機械では遠隔の電源の操作を切っています")
        if action not in ("suspend", "poweroff", "reboot"):
            return self._refuse(c, "power", "action は suspend・poweroff・reboot のどれかです", 400, "bad_action")
        reason = sup.busy()[1]
        blockers: list[str] = []
        if self.cfg["steamshine"].get("enabled"):
            blockers = gamedetect.activity_blockers(sup.read_activity(sup.clock(), fresh=True))   # 状態の口が読めるときだけ（読めなければ空）
        if gamedetect.ACTIVITY_HARD_BLOCKERS & set(blockers):
            return self._refuse(c, "power", "配信中（SteamShine）なので電源を操作しません。配信を終えてから", 409, "streaming")
        if reason != "streaming" and blockers and not force:
            return self._refuse(c, "power", f"SteamShine が電源の操作を止めています（{', '.join(blockers)}。force で強行）", 409, "steamshine_blocked")
        if reason == "streaming":       # 配信中は force でも断る（遠くで遊んでいる人の画面を切らない・SteamShine の止め方の予算は 135 秒）
            return self._refuse(c, "power", "配信中（SteamShine）なので電源を操作しません。配信を終えてから", 409, "streaming")
        if reason == "gaming" and not force:
            return self._refuse(c, "power", "ゲーム中です（force で強行。Steam の抑止で断られることがあります）", 409, "gaming")
        if sup.inflight.count() and not force:
            lent = sup.inflight.count("lend")
            return self._refuse(c, "power", f"推論が {sup.inflight.count() - lent} 件・貸し借りの通信が {lent} 件走っています（force で中断して強行）", 409, "inference_running")
        if sup.pending_power or sup.power_until > sup.clock():
            return self._refuse(c, "power", "電源の操作を受け付け済みです", 409, "in_progress")
        sup.power_until = sup.clock() + 120
        sup.pending_power = action
        sup.inflight.abort_all("power")
        audit(self.cfg, "power", "accepted", c.peer, client_id=c.cid, action=action, force=force)
        emit(self.cfg, "power", action=action, force=force)
        self._respond(c, 202, {"accepted": True, "action": action})

    def _open_upload(self, c: Conn) -> bool:
        if not self.cfg["remote_ops"].get("update"):
            self._refuse(c, "update", "この機械では遠隔の更新を切っています")
            return False
        d = state_path(self.cfg, "incoming", str(time.time_ns()))
        try:
            os.makedirs(d, mode=0o700)
            c.file = open(os.path.join(d, "package.tar.gz"), "wb")
        except OSError:
            self._respond(c, 500, {"error": {"message": "受け取りの場所を作れません", "type": "internal"}})
            return False
        return True

    def _update(self, c: Conn) -> None:
        path = c.file.name
        try:
            c.file.close()
        except OSError:
            pass
        c.file = None
        h = c.headers
        self._start_op(c, "update", {"package": path, "manifest_b64": h.get("x-manifest", ""), "sig_b64": h.get("x-signature", ""),
                                     "dev": h.get("x-dev") == "1", "allow_bad": h.get("x-allow-bad") == "1",
                                     "busy": self.sup.busy()[1] or "", "inflight": self.sup.inflight.count()})

    CACHE_OPS = {("state", "GET"): "cache_state", ("remote", "GET"): "cache_remote", ("settings", "POST"): "cache_settings",
                 ("pin", "POST"): "cache_pin", ("fetch", "POST"): "cache_fetch", ("cancel", "POST"): "cache_cancel",
                 ("remove", "POST"): "cache_remove"}

    def _cache(self, c: Conn) -> None:
        """モデルの取得と保存（CONTRACT.md 2.3 節）。読みは controller 以上・書きは primary だけ（role_allows）。"""
        if not self.cfg["remote_ops"].get("models"):
            return self._refuse(c, "cache", "この機械では遠隔のモデルの管理を切っています")
        sub = c.path[len("/control/cache"):].strip("/") or "state"
        op = self.CACHE_OPS.get((sub, c.method))
        if op is None:
            audit(self.cfg, c.path, "denied", c.peer, client_id=c.cid, reason="unknown_op")
            return self._respond(c, 404, {"error": {"message": "not found", "type": "not_found"}})
        if self.sup.cd:
            return self._refuse(c, op, "この機械は ControlDeck のゲートウェイへ中継する形なので、モデルの取得・保存はありません", 409, "unsupported")
        self._start_op(c, op, {"args": self._json_body(c)})

    def _models(self, c: Conn) -> None:
        if not self.cfg["remote_ops"].get("models"):
            return self._refuse(c, "models", "この機械では遠隔のモデルの管理を切っています")
        sub = c.path[len("/control/models"):].strip("/") or "list"
        body = self._json_body(c)
        if self.sup.cd:
            return self._models_cd(c, sub, body)
        if sub == "list" and c.method == "GET":
            return self._start_op(c, "models_list", {"loaded": list(self.sup.loaded)})
        if sub in ("add", "remove") and c.method == "POST":
            return self._start_op(c, f"models_{sub}", {"args": body, "loaded": list(self.sup.loaded)})
        if sub == "unload" and c.method == "POST":
            try:
                self.sup.http_get_post("/api/models/unload")
                self.sup.loaded = ()
            except OSError:
                return self._respond(c, 503, {"error": {"message": "推論サーバが動いていません", "type": "node_busy", "code": "server_down"}})
            audit(self.cfg, "models_unload", "ok", c.peer, client_id=c.cid)
            return self._respond(c, 200, {"ok": True})
        if sub == "load" and c.method == "POST":
            model = str(body.get("model") or "")
            if model not in available_models(self.cfg):
                return self._respond(c, 404, {"error": {"message": "置いていないモデルです", "type": "not_found"}})
            busy, reason = self.sup.busy()
            if busy:
                return self._busy_503(c)
            if not self.sup._preloading:
                self.sup._preloading = True
                threading.Thread(target=self.sup._preload, args=(model,), daemon=True).start()
            audit(self.cfg, "models_load", "accepted", c.peer, client_id=c.cid, model=model)
            return self._respond(c, 202, {"accepted": True, "model": model})
        audit(self.cfg, c.path, "denied", c.peer, client_id=c.cid, reason="unknown_op")
        self._respond(c, 404, {"error": {"message": "not found", "type": "not_found"}})

    def _models_cd(self, c: Conn, sub: str, body: dict) -> None:
        """controldeck: 一覧と載せ替え（ゲートウェイへ）だけ。登録・消去・外すは ControlDeck の仕事なので unsupported で断る。"""
        sup = self.sup
        if sub == "list" and c.method == "GET":
            gpu = gamedetect.read_gpu("/sys", self.cfg["gpu_vendor"])
            loaded = set(sup.loaded)
            return self._respond(c, 200, {"models": [{"id": m, "loaded": m in loaded, "source": "controldeck"} for m in sup.cd_available],
                                          "disk": None, "vram_total_mb": gpu.vram_total_mb})
        if sub == "load" and c.method == "POST":
            model = str(body.get("model") or "")
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", model) or (sup.cd_available and model not in sup.cd_available):
                return self._respond(c, 404, {"error": {"message": "置いていないモデルです", "type": "not_found"}})
            if sup.busy()[0]:
                return self._busy_503(c)
            if not sup._preloading:
                sup._preloading = True
                threading.Thread(target=sup.load_cd, args=(model,), daemon=True).start()
            audit(self.cfg, "models_load", "accepted", c.peer, client_id=c.cid, model=model)
            return self._respond(c, 202, {"accepted": True, "model": model})
        if sub in ("add", "remove", "unload") and c.method == "POST":
            return self._refuse(c, f"models_{sub}", "この機械は ControlDeck のゲートウェイへ中継する形（upstream.mode=controldeck）なので、"
                                "モデルの登録・消去・解放は ControlDeck 側で行います", 409, "unsupported")
        audit(self.cfg, c.path, "denied", c.peer, client_id=c.cid, reason="unknown_op")
        self._respond(c, 404, {"error": {"message": "not found", "type": "not_found"}})

    def _list_models_cd(self, c: Conn) -> None:
        """controldeck: ゲートウェイの一覧から cloud: を外した物（このノードで動く LLM だけ）を返す。"""
        if self.sup.busy()[0]:
            return self._busy_503(c)
        loaded = set(self.sup.loaded)
        data = [{"id": a, "object": "model", "owned_by": self.cfg["node_id"], "loaded": a in loaded} for a in self.sup.cd_available]
        self._respond(c, 200, {"object": "list", "data": data})

    def _list_models(self, c: Conn) -> None:
        """置いてある全部を返し、読み込み済みに loaded の印を付ける。busy のときは 503（ゲートウェイが外す）。"""
        if self.sup.busy()[0]:
            return self._busy_503(c)
        loaded = set(self.sup.loaded)
        avail = available_models(self.cfg)
        if "kind=infer" in c.query.split("&"):     # 埋め込み・reranker・音声の役の申告（ControlDeck の nodes._probe_infer が読む）
            infer = [{"id": a, "object": "model", "owned_by": self.cfg["node_id"], "role": model_infer_role(m), "dim": int(m.get("dim") or 0)}
                     for a, m in avail.items() if model_infer_role(m)]
            return self._respond(c, 200, {"object": "list", "data": infer})
        data = [{"id": a, "object": "model", "owned_by": self.cfg["node_id"], "loaded": a in loaded,
                 "ctx": m["ctx"], "parallel": m["parallel"], "slots": m["parallel"], "runtime": m["runtime"]} for a, m in avail.items()
                if not model_infer_role(m)]
        self._respond(c, 200, {"object": "list", "data": data})

    # ---- 必要時起動の操作
    def _respond_op(self, c: Conn, code: int, body: dict, headers: dict | None = None) -> None:
        """操作の結果を返す。ペアの応答（op_extra）は、操作が失敗しても本体を 200 で返し network だけ null にする（鍵は発行済み）。"""
        if c.op_extra is not None:
            base, hdr = c.op_extra
            c.op_extra = None
            return self._respond(c, 200, {**base, "network": body if code < 300 else None}, hdr)
        self._respond(c, code, body, headers)

    def _start_op(self, c: Conn, op: str, payload: dict, extra: tuple | None = None) -> None:
        c.op_extra = extra
        if self.ops_running >= OPS_MAX:
            return self._respond_op(c, 429, {"error": {"message": "ほかの操作の処理中です", "type": "busy", "code": "ops_busy"}},
                                    {"Retry-After": "5"})
        try:
            proc = start_op_process(self.cfg, op, {**payload, "peer": c.peer})
        except OSError as exc:
            return self._respond_op(c, 500, {"error": {"message": f"操作の処理を起こせません: {exc.__class__.__name__}", "type": "internal"}})
        self.ops_running += 1
        c.op, c.op_name, c.state = proc, op, "op"
        c.op_deadline = time.monotonic() + (120 if op in ("update", "models_list") else 12 if op == "netinfo" else 30)
        os.set_blocking(proc.stdout.fileno(), False)
        self.sel.register(proc.stdout, selectors.EVENT_READ, ("op", c))
        self._set(c.sock, ("client", c), True, False)

    def _op_event(self, c: Conn) -> None:
        try:
            chunk = os.read(c.op.stdout.fileno(), 65536)
        except BlockingIOError:
            return
        except OSError:
            chunk = b""
        if chunk:
            c.op_buf += chunk
            if len(c.op_buf) > 2 * 1024 * 1024:
                self._end_op(c, kill=True)
                self._respond_op(c, 500, {"error": {"message": "操作の応答が大きすぎます", "type": "internal"}})
            return
        op = c.op_name
        self._end_op(c)
        try:
            res = json.loads(bytes(c.op_buf) or b"{}")
            code, body = int(res.get("code", 500)), res.get("body") or {}
        except (ValueError, TypeError):
            code, body = 500, {"error": {"message": "操作の処理が失敗しました", "type": "internal"}}
        if c.op_extra is not None:
            return self._respond_op(c, code, body)
        if code < 300 and res.get("reload_models"):
            fresh = load_config(self.cfg["_config_path"])
            self.cfg["models"] = fresh["models"]
            self.sup.restart_swap = True
        self._respond(c, code, body)
        _ = op

    def _end_op(self, c: Conn, kill: bool = False) -> None:
        p = c.op
        if p is None:
            return
        try:
            self.sel.unregister(p.stdout)
        except (KeyError, ValueError, OSError):
            pass
        if kill and p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            p.stdout.close()
        except OSError:
            pass
        try:
            p.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass
        c.op = None
        self.ops_running = max(0, self.ops_running - 1)

    # ---- 中継
    def _proxy(self, c: Conn) -> None:
        sup, cfg = self.sup, self.cfg
        lend = c.path.startswith("/v1/lend/")
        cancel = lend and c.method == "POST" and c.path.endswith("/cancel")
        if lend and not sup.cd:       # llama-swap へ流さず、貸せない機械だと分かる形で断る（形は ControlDeck の docs/addon-lending.md）
            return self._respond(c, 404, {"detail": {"code": "lend_unsupported", "message": "この機械には AONEXIS が無いので、使えるのは LLM だけです"}})
        if sup.cd and not (CD_PATHS.fullmatch(c.path) and (c.method, c.path) not in (("POST", "/v1/models"), ("GET", "/v1/chat/completions"))):
            # ゲートウェイは loopback から鍵が要らないので、中継するのは決まった口だけ（.. や %2e で別の道へ出さない）
            audit(cfg, c.path, "denied", c.peer, reason="cd_path")
            return self._respond(c, 404, {"error": {"message": "この機械が中継する口ではありません", "type": "not_found"}})
        busy, reason = sup.busy()
        # ゲーム中・使わない設定でも、取り消しは通す（上流は止めないので、頼んだ側が止められないとゲームの間も GPU を使い続ける）
        if busy and not (cancel and reason in ("gaming", "streaming", "manual")):
            return self._busy_503(c)
        if lend and not cancel and sup.inflight.count("lend") >= LEND_MAX:
            return self._relay_full(c)
        model = body_model(c.body) if c.body and not lend else None       # 貸し借りの本文は資料のバイト列のことがあり、model も無い
        if sup.cd and isinstance(model, str) and model.startswith("cloud:"):
            # このノードは手元の LLM として登録される。ゲートウェイ越しにクラウドへ出す道を開けない（機密の印と二重の守り）
            audit(cfg, c.path, "denied", c.peer, reason="cloud_model", model=model[:120])
            return self._respond(c, 403, {"error": {"message": "このノードは手元の LLM だけを中継します（cloud: のモデルは使えません）",
                                                    "type": "refused", "code": "local_only"}})
        held = sup.block_switch(model)
        if held:   # 切り替えた直後は別のモデルへ替えない。ゲートウェイは別のノードへ回せる
            body = {"error": {"message": "切り替えに時間がかかります（直前に別のモデルへ切り替えたばかり）", "type": "node_busy",
                              "code": "busy_switching"}, "switch_cost": held}
            return self._respond(c, 503, body, {"X-Node-Busy": "switching", "Retry-After": str(max(1, int(held["hold_until"] - sup.clock())))})
        target = c.target
        if sup.cd:     # ControlDeck のゲートウェイ（/v1 の部分を前置きへ付け替える。載せ替えはゲートウェイが自分で待つ）
            port, base = upstream_target(cfg)
            target = base + c.target[len("/v1"):]
            c.switching = False
        else:
            port = cfg["swap"]["port"]
            c.switching = bool(model) and model not in sup.loaded
        try:
            up = socket.create_connection(("127.0.0.1", port), timeout=2)
        except OSError:
            return self._busy_503(c)   # 上流に届かない（止まった直後）。開始前なのでゲートウェイは次へ回せる
        up.setblocking(False)
        # ControlDeck は 1.0 の要求を手元とみなさない（security/localhost.py）。llama-swap は 1.0 のまま（応答が chunked にならず、そのまま流せている）
        hdrs = [f"{c.method} {target} HTTP/{'1.1' if sup.cd else '1.0'}", f"Host: 127.0.0.1:{port}", "Connection: close"]
        own = {k.lower() for k, _ in CD_SET_HEADERS} if sup.cd else set()
        hdrs += [f"{k}: {v}" for k, v in c.headers.items() if k not in HOP and k not in own]
        if sup.cd:
            hdrs += [f"{k}: {v}" for k, v in CD_SET_HEADERS]
        hdrs.append(f"Content-Length: {len(c.body)}")
        c.body[:0] = ("\r\n".join(hdrs) + "\r\n\r\n").encode("latin-1")
        c.up, c.up_out, c.body = up, memoryview(c.body), bytearray()          # 大きい本文を写さない
        c.token = sup.inflight.add(c, "cancel" if cancel else "lend" if lend else "infer")
        if c.switching:
            sup.waiting_for[c.token] = model
        c.state = "proxy"
        c.deadline = time.monotonic() + (cfg["swap"]["switch_wait"] if c.switching else cfg["upstream_timeout"])
        self._set(up, ("up", c), True, True)
        self._set(c.sock, ("client", c), True, False)

    def _up_event(self, c: Conn, mask: int) -> None:
        if c.up is None:
            return
        if mask & selectors.EVENT_WRITE and c.up_out:
            try:
                n = c.up.send(c.up_out)
            except (BlockingIOError, InterruptedError):
                n = 0
            except OSError:
                return self._up_failed(c)
            c.up_out = c.up_out[n:] or b""       # 送り終えたら本文を手放す（応答は長いことがある）
        if mask & selectors.EVENT_READ:
            try:
                data = c.up.recv(65536)
            except (BlockingIOError, InterruptedError):
                data = b"\0skip"
            except OSError:
                return self._up_failed(c)
            if data == b"\0skip":
                pass
            elif not data:
                return self._up_done(c) if c.started else self._up_failed(c)       # 頭も届かずに閉じられたら、黙って切らずに理由を返す
            else:
                try:
                    c.out += self._from_upstream(c, data)
                except ValueError:
                    return self._up_failed(c)
                c.deadline = time.monotonic() + self.cfg["upstream_timeout"]
                if c.chunks is not None and c.chunks.done:
                    return self._up_done(c)
                if len(c.out) > OUT_HIGH:
                    c.paused = True
        if c.up is not None:
            self._set(c.up, ("up", c), not c.paused, bool(c.up_out))
        if c.sock is not None:
            self._set(c.sock, ("client", c), True, bool(c.out))

    def _from_upstream(self, c: Conn, data: bytes) -> bytes:
        """上流から届いた分を、依頼者へ渡す形で返す（頭が揃うまでは空）。中身は変えない。HTTP/1.0 の依頼者にだけ chunked をほどく。形が違えば ValueError。"""
        top = b""
        while c.up_head is not None:
            c.up_head += data
            head, end, data = bytes(c.up_head).partition(b"\r\n\r\n")
            code = head[9:12]
            if len(head) > 4 * HEAD_MAX or end and not (head.startswith(b"HTTP/1.") and code.isdigit()):
                raise ValueError("head")
            if not end:
                return b""
            if code.startswith(b"1"):          # 途中の知らせ（1xx）は渡さず、本当の答えを待つ
                c.up_head = bytearray()
                continue
            c.up_head, c.started = None, True
            self.sup.waiting_for.pop(c.token, None)
            top = self._answer_head(c, code, head)
        if c.chunks is not None:
            plain = c.chunks.feed(data)
            data = plain if c.old else data
        return top + data

    def _answer_head(self, c: Conn, code: bytes, head: bytes) -> bytes:
        """応答の頭から、途中で止めるときに要る事（SSE か・chunked か）を読み、依頼者へ渡す頭を返す。"""
        first, *lines = head.split(b"\r\n")
        fields = [(line.partition(b":")[0].strip().lower(), line) for line in lines]
        c.sse = any(k == b"content-type" and b"text/event-stream" in line.lower() for k, line in fields)
        if any(k == b"transfer-encoding" and b"chunked" in line.lower() for k, line in fields) and c.method != "HEAD" and code not in (b"204", b"304"):
            c.chunks = Chunks()
            drop = {b"content-length"} | ({b"transfer-encoding", b"trailer"} if c.old else set())      # 長さと chunked の両方がある応答は、読み方が分かれるので長さを捨てる
            lines = [line for k, line in fields if k not in drop]
        return b"\r\n".join([first, *lines]) + b"\r\n\r\n"

    def _up_failed(self, c: Conn) -> None:
        reason = self.sup.inflight.aborted(c.token)
        if c.started:
            return self._up_done(c, reason)
        self._drop(c.up)
        c.up = None
        self.sup.inflight.remove(c.token)
        self.sup.waiting_for.pop(c.token, None)
        c.token = 0
        if reason or self.sup.busy()[0]:
            return self._busy_503(c)
        self._respond(c, 502, {"error": {"message": "上流に届きません", "type": "bad_gateway"}})

    def _up_done(self, c: Conn, reason: str | None = None) -> None:
        if c.up is not None:
            self._drop(c.up)
            c.up = None
        reason = reason or (self.sup.inflight.aborted(c.token) if c.token else None)
        if c.token:
            self.sup.inflight.remove(c.token)
            self.sup.waiting_for.pop(c.token, None)
            c.token = 0
        if reason and c.sse:           # 知らせを足せるのは SSE だけ（ほかは中身が壊れる。切れたことは、長さか終わりの塊が足りないので分かる）
            ev = abort_event(reason)
            if c.chunks is None or c.old:
                c.out += ev
            elif c.chunks.between():
                c.out += b"%x\r\n%b\r\n0\r\n\r\n" % (len(ev), ev)
        c.state, c.close_after = "done", True
        if c.sock is not None:
            self._set(c.sock, ("client", c), False, True) if c.out else self._close(c)

    def _housekeeping(self) -> None:
        now = time.monotonic()
        self._retry_listen()
        self.pair.tick()
        if now - self._clients_dirty_at > 300:        # last_used_at の書き出し（5 分に 1 回まで）
            self._clients_dirty_at = now
            try:
                save_clients(self.cfg, self.clients)
            except OSError:
                pass
        for ent in list(self.ctl_conns.values()):
            if now > ent[2]:
                self._ctl_close(ent[0])
        for c in list(self.conns):
            if c.sock is None:
                continue
            if c.token and c.up is not None:
                reason = self.sup.inflight.aborted(c.token)
                if reason:                     # ゲーム・電源・手動で中断: 上流を切る
                    if c.started:
                        self._up_done(c, reason)
                    else:
                        self._drop(c.up)
                        c.up = None
                        self.sup.inflight.remove(c.token)
                        self.sup.waiting_for.pop(c.token, None)
                        c.token = 0
                        self._busy_503(c)
                    continue
            if c.op is not None and now > c.op_deadline:
                self._end_op(c, kill=True)
                self._respond_op(c, 504, {"error": {"message": "操作の処理が時間内に終わりませんでした", "type": "timeout"}})
                continue
            if now > c.deadline:
                if c.state == "proxy" and c.up is not None and not c.started:
                    self._drop(c.up)
                    c.up = None
                    self.sup.inflight.remove(c.token)
                    self.sup.waiting_for.pop(c.token, None)
                    c.token = 0
                    if c.switching:
                        self._respond(c, 504, {"error": {"message": "モデルの切り替えが switch_wait を超えました", "type": "node_busy",
                                                         "code": "busy_switching"}}, {"X-Node-Busy": "switching"})
                    else:
                        self._respond(c, 504, {"error": {"message": "上流の応答が時間内にありません", "type": "timeout"}})
                elif c.state in ("hs", "head", "body", "done"):
                    self._close(c)
                elif c.state == "proxy":
                    self._up_done(c)


def abort_event(reason: str) -> bytes:
    msg = {"gaming": "中断: ゲーム中のため推論を止めました", "streaming": "中断: 配信中のため推論を止めました",
           "manual": "中断: 手動で使わない設定になりました", "power": "中断: 電源の操作のため止めました"}.get(reason, "中断")
    ev = {"error": {"message": msg, "type": "node_busy", "code": reason}}
    return ("data: " + json.dumps(ev, ensure_ascii=False) + "\n\n").encode()


def rss_kb(pid: int | str = "self") -> int | None:
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def ensure_cert(state_dir, hosts: list[str]):
    """自己署名の証明書を初回に作る（openssl の CLI。SteamOS に入っている）。鍵は 0600。"""
    import subprocess

    state_dir = os.path.expanduser(str(state_dir))
    cert, key = os.path.join(state_dir, "node.crt"), os.path.join(state_dir, "node.key")
    if os.path.exists(cert) and os.path.exists(key):
        return cert, key
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    san = ",".join(f"IP:{h}" if h.replace(".", "").isdigit() else f"DNS:{h}" for h in hosts)
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-keyout", key, "-out", cert, "-days", "3650", "-subj", "/CN=controldeck-node",
                    "-addext", f"subjectAltName={san}"], check=True, capture_output=True)
    os.chmod(key, 0o600)
    return cert, key


def cert_fingerprint(cert) -> str:
    import subprocess

    out = subprocess.run(["openssl", "x509", "-in", str(cert), "-noout", "-fingerprint", "-sha256"],
                         check=True, capture_output=True, text=True).stdout
    return out.strip().split("=", 1)[1]


def build_server(cfg: dict, sup: Supervisor) -> AgentServer:
    lsocks: list[socket.socket] = []
    pending: dict[str, str] = {}
    port = int(cfg["listen_port"])
    for host in listen_hosts(cfg):
        try:
            s = open_listener(host, port)
        except OSError as exc:        # 住所がまだ無い・使われている: 落とさず 10 秒ごとに再試行し、/diag の warnings に出す
            pending[host] = errno.errorcode.get(exc.errno or 0, "OSError")
            continue
        lsocks.append(s)
        if port == 0:
            port = s.getsockname()[1]
    ctx = None
    sha = ""
    if cfg["tls"] == "self-signed":
        import ssl

        cert, key = ensure_cert(cfg["state_dir"], cfg.get("cert_hosts", ["127.0.0.1", "localhost", socket.gethostname()]))
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(cert, key)
        import hashlib
        with open(cert, encoding="ascii") as f:
            sha = hashlib.sha256(ssl.PEM_cert_to_DER_cert(f.read())).hexdigest()
    srv = AgentServer(cfg, sup, lsocks, ctx, pending)
    srv.cert_sha256 = sha
    return srv


def cmd_genkey(config_path: str) -> None:
    import hashlib
    import secrets

    key = "cdn-" + secrets.token_urlsafe(32)
    cfg = {}
    if os.path.exists(config_path):
        with open(config_path, encoding="utf-8") as f:
            cfg = json.load(f)
    cfg["api_key_sha256"] = hashlib.sha256(key.encode()).hexdigest()
    os.makedirs(os.path.dirname(config_path), exist_ok=True)
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.chmod(config_path, 0o600)
    print(key)  # 1 度だけ表示する。保存されるのは sha256 だけ


def ctl_call(cfg: dict, req: dict, timeout: float = 3.0) -> dict | None:
    """芯の ctl.sock へ決まった要求を 1 つ送る。芯が動いていない・口が無いときは None。"""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(ctl_path(cfg))
            s.sendall(json.dumps(req).encode() + b"\n")
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        out = json.loads(buf)
        return out if isinstance(out, dict) else None
    except (OSError, ValueError):
        return None


ROLE_JA = {"primary": "主の司令塔（全部の操作）", "controller": "司令塔の候補（状態・推論・診断の読み）", "user": "利用者（推論と状態の確認だけ）"}


def _core_down() -> int:
    print("代理（芯）が動いていません。先に起動してください: systemctl --user start controldeck-node", file=sys.stderr)
    return 1


def cmd_pair(config_path: str, args: list[str]) -> int:
    """芯に窓を開かせ、6 桁と短い指紋を表示する（ControlDeck の「機械を追加」で入れる）。--role primary|controller|user（既定 user）。"""
    role = "user"
    if "--role" in args:
        i = args.index("--role")
        role = args[i + 1] if i + 1 < len(args) else ""
    if role not in ROLES:
        print("--role は primary・controller・user のどれかです", file=sys.stderr)
        return 2
    r = ctl_call(load_config(config_path), {"op": "pair_open", "role": role})
    if r is None:
        return _core_down()
    if not r.get("ok"):
        print(f"窓を開けません: {r.get('error')}", file=sys.stderr)
        return 1
    print(f"ペアの番号: {r['code']}   （{int(r['expires_in']) // 60} 分間有効・1 回だけ・開き直すと前の番号は無効）")
    print(f"つなぐ機器の役割: {role}（{ROLE_JA[role]}）" + ("  ※つなぎ終えると今の primary は controller に下がります" if role == "primary" else ""))
    print(f"証明書の指紋（先頭 8 バイト）: {r['fingerprint'] or '（TLS なし）'}")
    print("ControlDeck の 設定 → 別の機械 → 機械を追加 で、この番号を入れ、指紋が同じか見比べてください。")
    return 0


def cmd_clients(config_path: str, args: list[str]) -> int:
    """clients（一覧）・revoke <id>（切る）・promote <id>（primary にする）。手元だけ（ctl.sock）。"""
    cfg = load_config(config_path)
    op = args[0]
    req = {"op": "status"} if op == "clients" else {"op": op, "id": args[1] if len(args) > 1 else ""}
    r = ctl_call(cfg, req)
    if r is None:
        return _core_down()
    if op != "clients" and not r.get("ok"):
        print(f"できません: {r.get('error')}", file=sys.stderr)
        return 1
    for c in r.get("clients", []):
        print(f"{c['id']}  {c['role']:<10} {c['name']}  つないだ: {c['paired_at']}  最後に使った: {c['last_used_at'] or '-'}")
    return 0


def import_startup_records(cfg: dict) -> None:
    """guard.sh・install.sh が残した記録（ループの戻し・更新の結果・前の回の異常終了）を出来事へ移す。"""
    sd = os.path.expanduser(cfg["state_dir"])
    for name in ("recovery.json", "update.json"):
        p = os.path.join(sd, name)
        try:
            with open(p, encoding="utf-8") as f:
                rec = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and rec.get("event") and not rec.get("reported"):
            emit(cfg, str(rec["event"])[:40], **{k: v for k, v in rec.items() if k in ("from", "to", "crashes", "reason", "version", "trial", "detail")})
            rec["reported"] = True
            try:
                with open(p + ".tmp", "w", encoding="utf-8") as f:
                    json.dump(rec, f)
                os.replace(p + ".tmp", p)
            except OSError:
                pass
    crashed = os.path.exists(os.path.join(sd, "run", "last-crash"))
    emit(cfg, "agent_start", abnormal=crashed)
    if crashed:
        try:
            os.unlink(os.path.join(sd, "run", "last-crash"))
        except OSError:
            pass


def note_config_error(cfg: dict, problems: list[str]) -> None:
    """設定の誤りで止まる（exit 2）ときの記録。理由を run/config-error に JSON の文字列 1 つ（ASCII）で残し（guard.sh recover が recovery.json へ写す）、
    異常終了の印（run/running）は外す（再起動しても直らない止まり方なので、次の起動を「異常の続き」と数えない）。"""
    run = os.path.join(os.path.expanduser(cfg["state_dir"]), "run")
    try:
        os.makedirs(run, mode=0o700, exist_ok=True)
        with open(os.path.join(run, "config-error"), "w", encoding="ascii") as f:
            f.write(json.dumps("; ".join(problems)[:200]) + "\n")
        os.unlink(os.path.join(run, "running"))
    except OSError:
        pass


def cmd_run(config_path: str) -> int:
    cfg = load_config(config_path)
    problems = validate_config(cfg)
    if problems:
        print("設定の問題:\n- " + "\n- ".join(problems), file=sys.stderr)
        note_config_error(cfg, problems)
        return 2
    sup = Supervisor(cfg)
    sup.realtime = True
    radiance_sweep(cfg)         # 前回の残り（落ちた代理が起こしたコンテナ）を片付ける。radiance の項目があるときだけ
    httpd = build_server(cfg, sup)
    sd = os.path.expanduser(cfg["state_dir"])
    trim_jsonl(os.path.join(sd, "events.jsonl"))
    trim_jsonl(os.path.join(sd, "audit.jsonl"), 1000)
    import_startup_records(cfg)
    try:
        with open(os.path.join(sd, "agent.json.tmp"), "w") as f:
            json.dump({"version": VERSION, "pid": os.getpid(), "started": time.time()}, f)
        os.replace(os.path.join(sd, "agent.json.tmp"), os.path.join(sd, "agent.json"))
    except OSError:
        pass
    stop = threading.Event()
    wd_usec = int(os.environ.get("WATCHDOG_USEC") or 0)
    wd_every = wd_usec / 3e6 if wd_usec else 0.0

    def watcher():
        last_ping = 0.0
        while not stop.is_set():
            try:
                sup.tick()
            except Exception as exc:  # noqa: BLE001 - 見張りは落とさない
                sup.last_error = f"見張りの例外: {exc!r}"[:200]
            now = time.monotonic()
            # 輪と見張りの両方が回っているときだけ ping（どちらかが固まれば systemd が止めて起こし直す）
            if wd_every and now - last_ping >= wd_every and now - sup.loop_beat < 20 and now - sup.tick_beat < 20:
                sd_notify("WATCHDOG=1")
                last_ping = now
            stop.wait(min(sup.next_wait(), wd_every or cfg["poll_interval"]))

    gc.collect()
    gc.freeze()      # 起動で作った物を以後の世代の見回りから外す（常駐の手間を減らす。閾値は既定のまま＝ため込まない）
    threading.Thread(target=watcher, daemon=True, name="watcher").start()
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=httpd.shutdown, daemon=True).start())
    sd_notify("READY=1")
    clean = False
    try:
        httpd.serve_forever()
        clean = True
    except KeyboardInterrupt:
        clean = True
    finally:
        sd_notify("STOPPING=1")
        stop.set()
        sup.inflight.abort_all("shutdown")
        sup._stop()
        if clean:   # 異常でない終わりの印（guard.sh は印が残っていれば「異常で止まった」と数える）
            try:
                os.unlink(os.path.join(sd, "run", "running"))
            except OSError:
                pass
            emit(cfg, "agent_stop")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    config = "~/.config/controldeck-node/config.json"
    if "--config" in args:
        i = args.index("--config")
        config = args[i + 1] if i + 1 < len(args) else config
        del args[i:i + 2]
    command = args[0] if args else ""
    if command not in ("run", "genkey", "fingerprint", "version", "pair", "clients", "revoke", "promote"):
        print("使い方: nodeagent.py run|genkey|fingerprint|pair [--role primary|controller|user]|clients|revoke <id>|promote <id>|version [--config <path>]", file=sys.stderr)
        return 2
    path = os.path.expanduser(config)
    if command == "version":
        print(VERSION)
        return 0
    if command == "pair":
        return cmd_pair(path, args[1:])
    if command in ("clients", "revoke", "promote"):
        return cmd_clients(path, args)
    if command == "genkey":
        cmd_genkey(path)
        return 0
    if command == "fingerprint":
        print(cert_fingerprint(os.path.join(os.path.expanduser(load_config(path)["state_dir"]), "node.crt")))
        return 0
    return cmd_run(path)


if __name__ == "__main__":
    sys.exit(main())
