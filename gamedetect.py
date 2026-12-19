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


def steam_app_name(app_id: str, library_dirs: list[str]) -> str | None:
    """appmanifest_<id>.acf の "name"（無ければ None）。"""
    if not app_id.isdigit():
        return None
    for d in library_dirs:
        manifest = os.path.join(os.path.expanduser(d), f"appmanifest_{app_id}.acf")
        try:
            text = _read(manifest)
        except OSError:
            continue
        m = re.search(r'"name"\s+"([^"]*)"', text)
        if m:
            return m.group(1)
    return None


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
    if code != 200:
        return None
    try:
        import json   # 状態の口を読むときだけ
        data = json.loads(body)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("status") is not True or data.get("schema_version") != ACTIVITY_SCHEMA:
        return None
    st = data.get("streaming")
    if not isinstance(st, dict) or not isinstance(st.get("state"), str):
        return None
    return data


def fetch_activity(port: int, timeout: float = 1.5) -> dict | None:
    """SteamShine の状態の口を 127.0.0.1:<port> の https で読む。読めなければ None（呼ぶ側が serverinfo へ戻る）。
    自己署名の証明書なので検証を外す（loopback の固定の宛先に限る。転送ヘッダ・別の Host 名は付けない）。ssl・http.client は読むときだけ import する。"""
    conn = None
    try:
        import http.client
        import ssl
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=timeout, context=ctx)
        conn.request("GET", ACTIVITY_PATH, headers={"Accept": "application/json"})
        resp = conn.getresponse()
        return parse_activity(resp.status, resp.read(64 * 1024))
    except Exception:   # noqa: BLE001 - 接続できない・TLS の失敗・時間切れ・壊れた応答はすべて「読めない」
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:   # noqa: BLE001
                pass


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
