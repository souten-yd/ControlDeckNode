"""ゲーム中の判断（標準ライブラリだけ。SteamOS の Python で動く）。

判断の材料は Steam が起こすプロセスの表（/proc）と GPU の使用（/sys・fdinfo・nvidia-smi）。
/proc と /sys の根は引数で差し替えられる（試験は模擬の木を作って渡す）。

条件（出典は README.md）:
- 「ゲーム中」= `reaper SteamLaunch AppId=<数> -- ...` のプロセスが生きている（Steam が全てのゲームを reaper 経由で起こす）。
  Steam のライブラリ画面・ダウンロード・Steam の常駐（steam・steamwebhelper）は reaper SteamLaunch を作らないので、これだけでは「ゲーム中」にならない。
- Steam の道具（Proton・Steam Linux Runtime・再頒布物）の AppId は無視する（ゲームではない）。
- ゾンビのプロセス（状態 Z）は数えない。
- 任意: Steam 以外のランチャー用に cmdline の正規表現（extra_game_patterns）、GPU を大きく使うプロセス（fdinfo）。
"""
from __future__ import annotations

import os
import re
import time

# Steam の道具の AppId（ゲームではない）。ずれたら設定の ignore_app_ids で足す。
# 228980 Steamworks Common Redistributables / 1070560 Linux Runtime 1.0 (scout) / 1391110 (soldier) / 1628350 (sniper)
# 1493710 Proton Experimental / 2180100 Proton Hotfix / 1887720 Proton 7.0 / 2348590 Proton 8.0 / 3658110 Proton 10.0
DEFAULT_IGNORE_APP_IDS = frozenset({
    "228980", "1070560", "1391110", "1628350", "1493710", "2180100", "1887720", "2348590", "3658110",
})

# fdinfo で GPU を使っていても「ゲーム」とは数えない相手（画面の合成・Steam 自身・推論サーバ）
DEFAULT_FDINFO_EXCLUDE = frozenset({
    "gamescope", "gamescope-wl", "Xorg", "X", "Xwayland", "kwin_wayland", "kwin_x11", "plasmashell", "steamwebhelper",
    "steam", "llama-server", "pipewire", "wireplumber", "sddm-greeter", "gnome-shell",
})


def _read(path: str, binary: bool = False):
    """小さなファイルを読む（pathlib・dataclasses を読み込まない。芯の常駐のメモリを増やさない）。"""
    with open(path, "rb" if binary else "r", **({} if binary else {"errors": "replace"})) as f:
        return f.read()


class Proc:
    __slots__ = ("pid", "comm", "argv", "state", "ppid")

    def __init__(self, pid: int, comm: str, argv: tuple, state: str = "S", ppid: int = 0) -> None:
        self.pid, self.comm, self.argv, self.state, self.ppid = pid, comm, tuple(argv), state, ppid


class Game:
    __slots__ = ("app_id", "source", "pids", "name")

    def __init__(self, app_id: str, source: str, pids: tuple = (), name: str | None = None) -> None:
        # app_id: Steam の AppId（Steam 以外は "extra:<番号>"・"gpu:<comm>"・"steamshine"）。source: reaper / extra_pattern / fdinfo / steamshine
        self.app_id, self.source, self.pids, self.name = app_id, source, tuple(pids), name

    def __eq__(self, other) -> bool:
        return isinstance(other, Game) and self.as_dict() == other.as_dict()

    def as_dict(self) -> dict:
        return {"app_id": self.app_id, "name": self.name, "source": self.source, "pids": list(self.pids)}


def scan_processes(proc_root: str | os.PathLike = "/proc") -> list[Proc]:
    out: list[Proc] = []
    root = os.fspath(proc_root)
    try:
        entries = os.listdir(root)
    except OSError:
        return out
    for name in entries:
        if not name.isdigit():
            continue
        entry = os.path.join(root, name)
        try:
            raw = _read(os.path.join(entry, "cmdline"), True)
            comm = _read(os.path.join(entry, "comm")).strip()
            state, ppid = "S", 0
            try:
                stat = _read(os.path.join(entry, "stat")).rsplit(")", 1)[1].split()
                state = stat[0]
                ppid = int(stat[1]) if len(stat) > 1 and stat[1].isdigit() else 0
            except (OSError, IndexError):
                pass
        except OSError:
            continue  # 読む間に消えた・権限なし
        argv = tuple(a for a in raw.decode("utf-8", "replace").split("\0") if a != "")
        out.append(Proc(int(name), comm, argv, state, ppid))
    return out


_APPID = re.compile(r"^AppId=(\d+)$")


def reaper_games(procs: list[Proc], ignore: frozenset[str]) -> dict[str, list[int]]:
    """reaper SteamLaunch AppId=N の AppId → pid。"""
    found: dict[str, list[int]] = {}
    for p in procs:
        if p.state == "Z" or not p.argv:
            continue
        if os.path.basename(p.argv[0]) != "reaper" or "SteamLaunch" not in p.argv:
            continue
        for token in p.argv[1:]:
            m = _APPID.match(token)
            if m:
                if m.group(1) not in ignore:
                    found.setdefault(m.group(1), []).append(p.pid)
                break
    return found


def fdinfo_gpu_users(proc_root: str | os.PathLike, min_vram_mb: int, exclude: frozenset[str],
                     procs: list[Proc]) -> dict[str, list[int]]:
    """DRM の fdinfo（drm-driver / drm-client-id / drm-memory-vram）で VRAM を min_vram_mb 以上持つプロセス。comm → pid。
    同じ drm-client-id は 1 回だけ数える（同じ fd の複製）。"""
    found: dict[str, list[int]] = {}
    root = os.fspath(proc_root)
    for p in procs:
        if p.comm in exclude or p.state == "Z":
            continue
        fdinfo = os.path.join(root, str(p.pid), "fdinfo")
        total_kib = 0
        seen: set[str] = set()
        try:
            names = os.listdir(fdinfo)
        except OSError:
            continue
        for fd in names:
            try:
                text = _read(os.path.join(fdinfo, fd))
            except OSError:
                continue
            if "drm-driver:" not in text:
                continue
            cid = re.search(r"^drm-client-id:\s*(\S+)", text, re.M)
            if cid:
                if cid.group(1) in seen:
                    continue
                seen.add(cid.group(1))
            vram = re.search(r"^drm-memory-vram:\s*(\d+)\s*KiB", text, re.M)
            if vram:
                total_kib += int(vram.group(1))
        if total_kib // 1024 >= min_vram_mb:
            found.setdefault(p.comm, []).append(p.pid)
    return found


_NAME_CACHE: dict = {}      # (app_id, 探す先) -> (名前か None, 調べた時刻)。名前は変わらないので見つかれば永久、無いときは _NAME_RETRY_S 後に再び探す
_NAME_RETRY_S = 60.0
_VDF_PATH = re.compile(r'"path"\s+"((?:[^"\\]|\\.)*)"')


def steam_library_dirs(base_dirs: list[str]) -> list[str]:
    """探す steamapps の一覧。設定の steam_library_dirs ＋ それぞれの libraryfolders.vdf に書かれた全部のライブラリ（別のドライブ・SD も）。
    vdf は "path" "<絵>" の行だけを拾う最小の読み方（Valve の KeyValues 全体は読まない）。読めなければ設定の一覧だけ。"""
    out: list[str] = []
    for d in base_dirs:
        d = os.path.expanduser(d)
        if d not in out:
            out.append(d)
        try:
            text = _read(os.path.join(d, "libraryfolders.vdf"))
        except OSError:
            continue
        for m in _VDF_PATH.finditer(text):
            lib = os.path.join(re.sub(r"\\(.)", r"\1", m.group(1)), "steamapps")
            if lib not in out:
                out.append(lib)
    return out


def steam_app_name(app_id: str, library_dirs: list[str], now: float | None = None) -> str | None:
    """appmanifest_<id>.acf の "name"（無ければ None）。全部のライブラリ（libraryfolders.vdf）から探し、app_id ごとに結果を覚える（毎回ファイルを読まない）。"""
    if not app_id.isdigit():
        return None
    now = time.monotonic() if now is None else now
    key = (app_id, tuple(library_dirs))
    hit = _NAME_CACHE.get(key)
    if hit is not None and (hit[0] is not None or now - hit[1] < _NAME_RETRY_S):
        return hit[0]
    name = None
    for d in steam_library_dirs(library_dirs):
        try:
            text = _read(os.path.join(d, f"appmanifest_{app_id}.acf"))
        except OSError:
            continue
        m = re.search(r'"name"\s+"([^"]*)"', text)
        if m:
            name = m.group(1)
            break
    if len(_NAME_CACHE) > 256:
        _NAME_CACHE.clear()
    _NAME_CACHE[key] = (name, now)
    return name


def detect_game(cfg: dict, proc_root: str | os.PathLike = "/proc", procs: list[Proc] | None = None) -> Game | None:
    """ゲーム中なら Game、そうでなければ None。cfg は設定の "game" 節。procs は走査済みの表（同じ回の配信の判定と共有して /proc を 1 回だけ読む）。"""
    procs = scan_processes(proc_root) if procs is None else procs
    ignore = DEFAULT_IGNORE_APP_IDS | frozenset(str(x) for x in cfg.get("ignore_app_ids", []))
    games = reaper_games(procs, ignore)
    if games:
        app_id = sorted(games)[0]
        name = steam_app_name(app_id, cfg.get("steam_library_dirs", ["~/.local/share/Steam/steamapps"]))
        return Game(app_id, "reaper", tuple(games[app_id]), name)
    for i, pattern in enumerate(cfg.get("extra_game_patterns", [])):
        rx = re.compile(pattern)
        hit = [p.pid for p in procs if p.state != "Z" and rx.search(" ".join(p.argv))]
        if hit:
            return Game(f"extra:{i}", "extra_pattern", tuple(hit))
    fd = cfg.get("fdinfo", {})
    if fd.get("enabled"):
        exclude = DEFAULT_FDINFO_EXCLUDE | frozenset(fd.get("exclude_comm", []))
        users = fdinfo_gpu_users(proc_root, int(fd.get("min_vram_mb", 1024)), exclude, procs)
        if users:
            comm = sorted(users)[0]
            return Game(f"gpu:{comm}", "fdinfo", tuple(users[comm]))
    return None


# ---------------------------------------------------------------- 配信中（SteamShine）の判断
# 2026-12-19 の実機（Steam Deck・SteamOS 3.9.5）の不具合: SteamShine は起動時の確認と再接続のために `gamescope --backend headless` を
# 子として常に待機させる。接続が無くても残るので、その有無は配信中の証拠にならない（誰も接続していないのに常に reason=streaming になった）。
# serverinfo の BUSY も「起動したアプリが残っている」の意味で、切断後も続くことがある。
# 判断の材料（SteamShine が動いているときだけ）:
#  1. 状態の口 GET https://127.0.0.1:<port+1>/api/steamshine/v1/host/activity（loopback は認証なし・自己署名の証明書）。読めれば正本。
#  2. 読めない（404・つながらない・知らない schema_version・時間切れ）ときだけ、鍵なしの GET http://127.0.0.1:47989/serverinfo の BUSY に戻る。
#  3. SteamShine が動いていなければ配信中にしない（/proc のゲーム検出だけ）。
ACTIVITY_PATH = "/api/steamshine/v1/host/activity"
ACTIVITY_SCHEMA = 1
# 断る理由のうち force でも断る物（遠くで遊んでいる人の画面を切らない）
ACTIVITY_HARD_BLOCKERS = frozenset({"streaming", "stream_starting"})


def _is_steamshine(p: Proc) -> bool:
    return p.comm == "steamshine" or (bool(p.argv) and os.path.basename(p.argv[0]) == "steamshine")


def steamshine_running(procs: list[Proc]) -> bool:
    return any(_is_steamshine(p) and p.state != "Z" for p in procs)


def parse_activity(code: int, body: bytes) -> dict | None:
    """状態の口の応答を検めて dict（status=true・schema_version=1・streaming.state が文字列）を返す。それ以外は None。"""
    return _check_activity(code, body)[0]


def _check_activity(code: int, body: bytes) -> tuple[dict | None, str | None]:
    """(応答, 読めなかった理由)。理由は短い符号: http_<code>・bad_json・bad_schema。"""
    if code != 200:
        return None, f"http_{code}"
    try:
        import json   # 状態の口を読むときだけ
        data = json.loads(body)
    except (ValueError, TypeError):
        return None, "bad_json"
    if not isinstance(data, dict) or data.get("status") is not True or data.get("schema_version") != ACTIVITY_SCHEMA:
        return None, "bad_schema"
    st = data.get("streaming")
    if not isinstance(st, dict) or not isinstance(st.get("state"), str):
        return None, "bad_schema"
    return data, None


def http_body(raw: bytes) -> tuple[int, bytes]:
    """HTTP/1.x の応答（接続を閉じるまで読んだ全部）から (状態コード, 本文)。Content-Length・chunked・閉じるまで、のどれでも読む。"""
    head, _, rest = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    parts = lines[0].split(b" ", 2)
    if len(parts) < 2 or not parts[0].startswith(b"HTTP/") or not parts[1].isdigit():
        return 0, b""
    hdr = {}
    for ln in lines[1:]:
        k, _, v = ln.partition(b":")
        hdr[k.strip().lower()] = v.strip().lower()
    if b"chunked" in hdr.get(b"transfer-encoding", b""):
        out, buf = b"", rest
        while True:
            size_line, _, buf = buf.partition(b"\r\n")
            try:
                n = int(size_line.split(b";")[0], 16)
            except ValueError:
                return 0, b""
            if n == 0:
                break
            out, buf = out + buf[:n], buf[n + 2:]
        return int(parts[1]), out
    if hdr.get(b"content-length", b"").isdigit():
        rest = rest[:int(hdr[b"content-length"])]
    return int(parts[1]), rest


def fetch_activity_ex(port: int, timeout: float = 1.5) -> tuple[dict | None, str | None]:
    """SteamShine の状態の口を 127.0.0.1:<port> の https で読む。(応答, 読めなかった理由)。読めなければ応答は None（呼ぶ側が serverinfo へ戻る）。
    自己署名の証明書なので検証を外す（loopback の固定の宛先に限る。転送ヘッダ・別の Host 名は付けない）。
    軽くするため http.client・ssl.create_default_context() を使わない（http.client は email などを引き込んで約 1.8 MB、
    create_default_context は OS の CA の束を読んで約 1 MB 余計に常駐する。実測は README）。
    ソケットに ssl を直接かけ、HTTP/1.0 で 1 回だけ要求して閉じるまで読む（HTTP/1.0 なら相手は chunked にしない。来ても読める）。"""
    sock = None
    try:
        import socket
        import ssl
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        deadline = time.monotonic() + timeout
        sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        sock = ctx.wrap_socket(sock)
        sock.sendall(f"GET {ACTIVITY_PATH} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nAccept: application/json\r\nConnection: close\r\n\r\n".encode())
        buf = b""
        while len(buf) < 80 * 1024:
            left = deadline - time.monotonic()
            if left <= 0:
                return None, "timeout"
            sock.settimeout(left)
            chunk = sock.recv(16384)
            if not chunk:
                break
            buf += chunk
        code, body = http_body(buf)
        return _check_activity(code, body[:64 * 1024]) if code else (None, "bad_http")
    except (TimeoutError, OSError) as exc:   # つながらない・TLS の失敗・時間切れ（ssl.SSLError は OSError）
        return None, "timeout" if isinstance(exc, TimeoutError) else "unreachable"
    except Exception:   # noqa: BLE001 - 壊れた応答などもすべて「読めない」
        return None, "error"
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:   # noqa: BLE001
                pass


def fetch_activity(port: int, timeout: float = 1.5) -> dict | None:
    return fetch_activity_ex(port, timeout)[0]


def activity_streaming(act: dict) -> bool:
    """streaming.state が idle 以外なら配信中。starting の時点で GPU を空け始める。知らない値も配信中（安全側。SteamShine との約束 2026-12-19）。"""
    return act.get("streaming", {}).get("state") != "idle"


def activity_blockers(act: dict | None) -> list[str]:
    """power.blockers（文字列だけ）。読めない・形が違うときは空。cautions（application_running など）は止める理由にしない。"""
    if not isinstance(act, dict):
        return []
    power = act.get("power")
    bl = power.get("blockers") if isinstance(power, dict) else None
    return [b for b in bl if isinstance(b, str)] if isinstance(bl, list) else []


def serverinfo_busy(body: bytes) -> bool:
    """SteamShine（Sunshine）の /serverinfo の XML の state が BUSY か（XML の読み込みは使わず文字で見る。軽い）。"""
    return b"<state>SUNSHINE_SERVER_BUSY</state>" in body


# ---------------------------------------------------------------- GPU の使用（/status 用）
class GpuInfo:
    __slots__ = ("vendor", "busy_percent", "vram_used_mb", "vram_total_mb")

    def __init__(self, vendor: str | None = None, busy_percent: int | None = None, vram_used_mb: int | None = None,
                 vram_total_mb: int | None = None) -> None:
        self.vendor, self.busy_percent, self.vram_used_mb, self.vram_total_mb = vendor, busy_percent, vram_used_mb, vram_total_mb

    def as_dict(self) -> dict:
        return {"vendor": self.vendor, "busy_percent": self.busy_percent,
                "vram_used_mb": self.vram_used_mb, "vram_total_mb": self.vram_total_mb}


def _read_int(path: str) -> int | None:
    try:
        return int(_read(path).strip())
    except (OSError, ValueError):
        return None


def read_memory(proc_root: str | os.PathLike = "/proc") -> dict[str, int]:
    """機械の RAM（MB）。使っている量は、すぐ空けられる分（MemAvailable）を除いた残り。読めなければ空（0 と言わない）。"""
    got: dict[str, int] = {}
    try:
        with open(os.path.join(proc_root, "meminfo"), encoding="ascii", errors="replace") as f:
            for line in f:
                key, _, value = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    got[key] = int(value.split()[0]) // 1024
                    if len(got) == 2:
                        return {"memory_used_mb": max(0, got["MemTotal"] - got["MemAvailable"]), "memory_total_mb": got["MemTotal"]}
    except (OSError, ValueError, IndexError):
        pass
    return {}


def read_gpu(sys_root: str | os.PathLike = "/sys", vendor: str = "auto", runner=None) -> GpuInfo:
    """AMD は /sys/class/drm/card*/device/{gpu_busy_percent,mem_info_vram_used,mem_info_vram_total}、NVIDIA は nvidia-smi。"""
    if vendor in ("auto", "amd"):
        drm = os.path.join(os.fspath(sys_root), "class", "drm")
        try:
            cards = sorted(c for c in os.listdir(drm) if c.startswith("card") and c[4:].isdigit())
        except OSError:
            cards = []
        for card in cards:
            dev = os.path.join(drm, card, "device")
            try:
                if _read(os.path.join(dev, "vendor")).strip().lower() != "0x1002":
                    continue
            except OSError:
                continue
            used, total = _read_int(os.path.join(dev, "mem_info_vram_used")), _read_int(os.path.join(dev, "mem_info_vram_total"))
            return GpuInfo("amd", _read_int(os.path.join(dev, "gpu_busy_percent")),
                           None if used is None else used // (1024 * 1024),
                           None if total is None else total // (1024 * 1024))
    if vendor in ("auto", "nvidia"):
        import subprocess   # NVIDIA のときだけ（AMD の SteamOS では読み込まない。常駐のメモリを増やさない）

        run = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout)
        try:
            out = run(["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total", "--format=csv,noheader,nounits"])
            first = out.strip().splitlines()[0]
            busy, used, total = (int(x.strip()) for x in first.split(","))
            return GpuInfo("nvidia", busy, used, total)
        except (OSError, IndexError, ValueError, Exception):  # noqa: BLE001 - 読めなければ N/A
            pass
    return GpuInfo()
