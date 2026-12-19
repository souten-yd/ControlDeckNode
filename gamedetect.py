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
# SteamShine（souten-yd/SteamShine。Sunshine をもとにした SteamOS 向けの配信のホスト）が配信の仮想ディスプレイとして起こす
# headless の gamescope（steamshine の子孫）がいれば「配信中」。Game Mode の gamescope（steamshine の子孫でない）は数えない。
# 補い: SteamShine が動いているときだけ、鍵なしの GET http://127.0.0.1:47989/serverinfo の root.state が SUNSHINE_SERVER_BUSY
# （SteamShine から起こしたアプリが動いている）なら配信中（nodeagent が 10 秒に 1 回だけ読む）。
def _is_steamshine(p: Proc) -> bool:
    return p.comm == "steamshine" or (bool(p.argv) and os.path.basename(p.argv[0]) == "steamshine")


def steamshine_running(procs: list[Proc]) -> bool:
    return any(_is_steamshine(p) and p.state != "Z" for p in procs)


def detect_streaming(procs: list[Proc]) -> Game | None:
    """SteamShine の配信用の headless gamescope（steamshine の子孫）がいれば Game（source=steamshine）。"""
    by_pid = {p.pid: p for p in procs}
    for p in procs:
        if p.state == "Z" or not p.comm.startswith("gamescope") or "headless" not in p.argv:
            continue
        cur, seen = p.ppid, 0
        while cur > 1 and seen < 32:          # 親をたどる（steamshine の子孫か）
            parent = by_pid.get(cur)
            if parent is None:
                break
            if _is_steamshine(parent):
                return Game("steamshine", "steamshine", (p.pid,), "配信中（SteamShine）")
            cur, seen = parent.ppid, seen + 1
    return None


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
