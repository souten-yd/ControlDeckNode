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
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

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


@dataclass(frozen=True)
class Proc:
    pid: int
    comm: str
    argv: tuple[str, ...]
    state: str = "S"


@dataclass(frozen=True)
class Game:
    app_id: str            # Steam の AppId（Steam 以外は "extra:<番号>"・"gpu:<comm>"）
    source: str            # reaper / extra_pattern / fdinfo
    pids: tuple[int, ...] = ()
    name: str | None = None

    def as_dict(self) -> dict:
        return {"app_id": self.app_id, "name": self.name, "source": self.source, "pids": list(self.pids)}


def scan_processes(proc_root: str | os.PathLike = "/proc") -> list[Proc]:
    out: list[Proc] = []
    root = Path(proc_root)
    try:
        entries = list(root.iterdir())
    except OSError:
        return out
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
            comm = (entry / "comm").read_text(errors="replace").strip()
            state = "S"
            try:
                stat = (entry / "stat").read_text(errors="replace")
                state = stat.rsplit(")", 1)[1].split()[0]
            except (OSError, IndexError):
                pass
        except OSError:
            continue  # 読む間に消えた・権限なし
        argv = tuple(a for a in raw.decode("utf-8", "replace").split("\0") if a != "")
        out.append(Proc(int(entry.name), comm, argv, state))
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
    root = Path(proc_root)
    for p in procs:
        if p.comm in exclude or p.state == "Z":
            continue
        fdinfo = root / str(p.pid) / "fdinfo"
        total_kib = 0
        seen: set[str] = set()
        try:
            names = list(fdinfo.iterdir())
        except OSError:
            continue
        for fd in names:
            try:
                text = fd.read_text(errors="replace")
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
        manifest = Path(os.path.expanduser(d)) / f"appmanifest_{app_id}.acf"
        try:
            text = manifest.read_text(errors="replace")
        except OSError:
            continue
        m = re.search(r'"name"\s+"([^"]*)"', text)
        if m:
            return m.group(1)
    return None


def detect_game(cfg: dict, proc_root: str | os.PathLike = "/proc") -> Game | None:
    """ゲーム中なら Game、そうでなければ None。cfg は設定の "game" 節。"""
    procs = scan_processes(proc_root)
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


# ---------------------------------------------------------------- GPU の使用（/status 用）
@dataclass
class GpuInfo:
    vendor: str | None = None
    busy_percent: int | None = None
    vram_used_mb: int | None = None
    vram_total_mb: int | None = None

    def as_dict(self) -> dict:
        return {"vendor": self.vendor, "busy_percent": self.busy_percent,
                "vram_used_mb": self.vram_used_mb, "vram_total_mb": self.vram_total_mb}


def _read_int(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def read_gpu(sys_root: str | os.PathLike = "/sys", vendor: str = "auto", runner=None) -> GpuInfo:
    """AMD は /sys/class/drm/card*/device/{gpu_busy_percent,mem_info_vram_used,mem_info_vram_total}、NVIDIA は nvidia-smi。"""
    if vendor in ("auto", "amd"):
        for card in sorted((Path(sys_root) / "class" / "drm").glob("card[0-9]*")):
            dev = card / "device"
            try:
                if (dev / "vendor").read_text().strip().lower() != "0x1002":
                    continue
            except OSError:
                continue
            used, total = _read_int(dev / "mem_info_vram_used"), _read_int(dev / "mem_info_vram_total")
            return GpuInfo("amd", _read_int(dev / "gpu_busy_percent"),
                           None if used is None else used // (1024 * 1024),
                           None if total is None else total // (1024 * 1024))
    if vendor in ("auto", "nvidia"):
        run = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout)
        try:
            out = run(["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total", "--format=csv,noheader,nounits"])
            first = out.strip().splitlines()[0]
            busy, used, total = (int(x.strip()) for x in first.split(","))
            return GpuInfo("nvidia", busy, used, total)
        except (OSError, subprocess.SubprocessError, IndexError, ValueError):
            pass
    return GpuInfo()
