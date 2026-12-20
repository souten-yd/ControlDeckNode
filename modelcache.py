#!/usr/bin/env python3
"""モデルの取得と保存（0.7.0〜）。推論 PC の model-share（読み取りだけ・GET /models.json・/files・/sha256）から、必要なモデルを
途中から再開できる形で取り、容量の上限の中で保っておく。標準ライブラリだけ。芯（nodeagent.py）は読み込まない
（芯が持つのは「取得の対象があるか・ゲーム中は止める」の小さな判定だけ）。agentops.py（必要時起動の操作）・webui.py・取得の
作業のプロセスが使う。

守り:
- model-share の住所は利用者が決める（ControlDeck から届く）。http・https の host[:port] だけ・資格情報なし・公開の IP リテラルは断る。
- 取るのは model-share の /files だけ。置き先は models_dir の中だけ（.. ・絶対パス・リンクを断る・realpath が models_dir の下かを確かめる）。
- 取った物は .part に書き、大きさと sha256（共有に計算済みがあれば）を照らしてから置き換える。照らせないとき（共有に sha256 が無い）は
  「照合なし」と記録して画面に出す。
- 手で置いたモデル（共有から取っていない物）・固定したもの・読み込み中のものは自動では消さない。台帳に無い同名のファイル・フォルダが
  置き先にあれば取得を断る（上書きしない・台帳に勝手に載せない。0.7.1）。
- 設定の models（どのランタイムの形でも）が指している物は、自動でも手でも消さない（0.7.1。参照を集める関数は config_refs の 1 か所）。
- 推論の依頼が走っている間は取らず待つ（既定。設定で帯域を絞って取ることもできる）。CPU と IO の優先度は最低（IO は ioprio の idle）。
- 作った機械の絶対パスが書き込まれた派生（台帳 #33。Strata など）は、取る前に見つけて断る（置き換えない）。
- ゲーム中・配信中は取らない（既定）。芯が runtime の control ファイルへ「いま取ってよいか」を書き、作業はそれを見て自分で止まる
  （.part は残る。次に取ってよくなったら続きから）。
"""
from __future__ import annotations

import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
import re
import shutil
import sys
import time
import uuid
from urllib.parse import quote, urlsplit

SETTINGS_DEFAULT = {
    "share_url": "",              # 例 http://192.168.68.10:8789（ControlDeck がペア・設定の保存のときに送る。画面でも変えられる）
    "max_gb": 0,                  # 保存の上限（GB）。0 は自動（空きと保存中の合計の 50%・全体の空きが reserve_gb を下回らない範囲）
    "reserve_gb": 60,             # ディスクの空きとして残す量（ゲームなどの分。自動の上限の計算にも、手動の上限のときの取得の可否にも使う）
    "auto_evict": True,           # 上限を超えるとき、古い物から自動で消す（固定・読み込み中・手で置いた物は消さない）
    "fetch_while_gaming": False,  # ゲーム中・配信中も取るか（既定は止める）
    "gaming_limit_mbps": 8,       # ゲーム中も取る設定のときの帯域の上限（Mbit/s）
    "limit_mbps": 0,              # ふだんの帯域の上限（Mbit/s）。0 は絞らない
    "infer_policy": "wait",       # 推論の依頼が走っている間: wait（待つ）か throttle（infer_limit_mbps に絞って取る）
    "infer_limit_mbps": 16,       # infer_policy が throttle のときの帯域の上限（Mbit/s）
}
INFER_POLICIES = ("wait", "throttle")
INFER_GRACE_S = 20.0             # 推論の依頼が終わってからこれだけ空いて初めて取る（短い間隔の依頼のたびに作業を起こし直さない）
WEIGHT_EXT = (".rad",)           # 1 ファイルずつ選べる重みの拡張子（フォルダの中に複数あるとき）
QUEUE_MAX = 8
PATHS_MAX = 64
FILES_MAX = 2000
CHUNK = 1 << 20
MIN_FREE = 2 * 10 ** 9           # どの設定でも、取ったあとのディスクの空きがこれを下回る取得はしない
RECENT_USE_S = 600               # 最近これだけ使ったモデルは、容量が足りなくても自動では消さない
CONTROL_STALE_S = 60.0           # 芯の control ファイルがこれより古ければ、芯が止まったとみなして作業も止まる
ROOT_RE = re.compile(r"^[A-Za-z0-9@][A-Za-z0-9@._-]{0,63}$")
SHARD_RE = re.compile(r"^(?P<stem>.+)-(?P<n>\d{5})-of-(?P<m>\d{5})\.gguf$")
TEXT_EXT = (".json", ".yaml", ".yml", ".toml", ".txt", ".cfg", ".conf", ".ini", ".rad", ".md")
# 作った機械の絶対パス（別の機械へ写すと起動しない。台帳 #33）。受け側の models_dir の下は問題にしない
BAKED_RE = re.compile(rb"(?<![A-Za-z0-9_.-])/(?:data\d*tb|home|mnt|media|Users|tmp|srv)/[\x21-\x7e]{3,200}")
HEAD_SCAN = 8 * 1024 * 1024
TEXT_SCAN = 256 * 1024

HOOKS = {"emit": None, "audit": None}      # agentops が nodeagent.emit・audit を入れる（webui は入れない）


def _hook(name: str, *a, **kw) -> None:
    fn = HOOKS.get(name)
    if fn:
        try:
            fn(*a, **kw)
        except Exception:  # noqa: BLE001
            pass


class CacheError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


class Paused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# ---------------------------------------------------------------- 置き場
class Ctx:
    """設定から決まる場所。state_dir/modelcache の中だけに書く（models_dir には取ったファイルだけ）。"""

    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.sd = os.path.expanduser(str(cfg.get("state_dir") or "~/.local/share/controldeck-node"))
        self.dir = os.path.join(self.sd, "modelcache")
        self.models_dir = os.path.realpath(os.path.expanduser(str(cfg.get("models_dir") or "~/controldeck-node/models")))
        self.base_settings = dict(cfg.get("modelcache") or {})

    def p(self, name: str) -> str:
        return os.path.join(self.dir, name)

    def runtime_dir(self) -> str:
        if self.cfg.get("ctl_sock"):
            return os.path.dirname(os.path.expanduser(str(self.cfg["ctl_sock"])))
        xdg = os.environ.get("XDG_RUNTIME_DIR")
        return os.path.join(xdg, "controldeck-node") if xdg else os.path.join(self.sd, "run")

    @property
    def control_path(self) -> str:
        return os.path.join(self.runtime_dir(), "fetch-control.json")


def read_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return default
    return data if default is None or isinstance(data, type(default)) else default


def write_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


class locked:
    """ledger・queue・settings の読み書きを 1 本にする（芯・操作・作業・画面は別のプロセス）。"""

    def __init__(self, ctx: Ctx) -> None:
        self.ctx = ctx
        self.fd = -1

    def __enter__(self):
        os.makedirs(self.ctx.dir, mode=0o700, exist_ok=True)
        self.fd = os.open(self.ctx.p(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a) -> None:
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)


# ---------------------------------------------------------------- 設定
def validate_share_url(value) -> str:
    """http(s)://host[:port] に整える。空は空（未設定）。公開の IP リテラル・資格情報・経路つきは断る（model-share は家の中だけ）。"""
    v = str(value or "").strip()
    if not v:
        return ""
    if len(v) > 200:
        raise CacheError("bad_share_url", "住所が長すぎます")
    if "://" not in v:
        v = "http://" + v          # 画面では 192.168.68.10:8789 のように書ける
    try:
        u = urlsplit(v)
        port = u.port
    except ValueError:
        raise CacheError("bad_share_url", "住所の形が正しくありません") from None
    if u.scheme not in ("http", "https") or not u.hostname:
        raise CacheError("bad_share_url", "住所は http://ホスト:口 の形で書きます")
    if u.username or u.password or u.query or u.fragment or u.path not in ("", "/"):
        raise CacheError("bad_share_url", "住所にはホストと口だけを書きます（資格情報・経路は不可）")
    host = u.hostname
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and not (ip.is_private or ip.is_loopback or ip.is_link_local or ip in ipaddress.ip_network("100.64.0.0/10")):
        raise CacheError("bad_share_url", "公開の IP アドレスは使えません（家の中の LAN・Tailscale だけ）")
    h = f"[{host}]" if ip is not None and ip.version == 6 else host
    return f"{u.scheme}://{h}" + (f":{port}" if port else "")


def settings(ctx: Ctx) -> dict:
    s = {**SETTINGS_DEFAULT, **{k: v for k, v in ctx.base_settings.items() if k in SETTINGS_DEFAULT}}
    saved = read_json(ctx.p("settings.json"), {})
    s.update({k: v for k, v in saved.items() if k in SETTINGS_DEFAULT})
    return s


def _num(v, lo: float, hi: float, name: str) -> float:
    try:
        n = float(v)
    except (TypeError, ValueError):
        raise CacheError("bad_value", f"{name} は数です") from None
    if n != n or n < lo or n > hi:
        raise CacheError("bad_value", f"{name} は {lo:g} から {hi:g} の間です")
    return n


def save_settings(ctx: Ctx, patch: dict) -> dict:
    with locked(ctx):
        cur = settings(ctx)
        saved = read_json(ctx.p("settings.json"), {})
        for k, v in patch.items():
            if k not in SETTINGS_DEFAULT:
                continue
            if k == "share_url":
                v = validate_share_url(v)
            elif k in ("auto_evict", "fetch_while_gaming"):
                v = bool(v)
            elif k == "infer_policy":
                if v not in INFER_POLICIES:
                    raise CacheError("bad_value", "infer_policy は wait か throttle です")
            elif k == "max_gb":
                v = _num(v, 0, 100000, "max_gb")
            elif k == "reserve_gb":
                v = _num(v, 0, 100000, "reserve_gb")
            elif k in ("limit_mbps", "gaming_limit_mbps", "infer_limit_mbps"):
                v = _num(v, 0, 100000, k)
            cur[k] = v
            saved[k] = v
        write_json(ctx.p("settings.json"), saved)
    return cur


def limit_bytes(ctx: Ctx, st: dict, managed: int) -> tuple[int, str]:
    """保存の上限。max_gb>0 ならその値、0 なら自動（空きと保存中の合計の 50%・空きに reserve_gb を残す）。
    手動のときも、取る前のディスクの空きの確認（make_room）では reserve_gb を残す。"""
    if float(st["max_gb"]) > 0:
        return int(float(st["max_gb"]) * 1e9), "manual"
    free = shutil.disk_usage(ctx.models_dir if os.path.isdir(ctx.models_dir) else os.path.dirname(ctx.models_dir) or "/").free
    budget = free + managed
    reserve = int(float(st["reserve_gb"]) * 1e9)
    return max(0, min(budget // 2, budget - reserve)), "auto"


# ---------------------------------------------------------------- 台帳・使用の記録
def ledger(ctx: Ctx) -> dict:
    return read_json(ctx.p("ledger.json"), {})


def usage(ctx: Ctx) -> dict:
    return read_json(os.path.join(ctx.dir, "usage.json"), {})


def _touched(entry: dict, key: str) -> bool:
    eid = entry["id"]
    return key in entry["files"] or key == eid or key.startswith(eid + "/") or eid.startswith(key + "/")


def entry_last_used(entry: dict, use: dict) -> float:
    last = float(entry.get("fetched_at") or 0)
    for k, ts in (use.get("used") or {}).items():
        try:
            if _touched(entry, k):
                last = max(last, float(ts))
        except (TypeError, ValueError):
            pass
    return last


def entry_loaded(entry: dict, use: dict) -> bool:
    return any(_touched(entry, k) for k in (use.get("loaded") or []))


def _du(path: str) -> int:
    total = 0
    for root, _d, files in os.walk(path):
        for n in files:
            try:
                total += os.lstat(os.path.join(root, n)).st_size
            except OSError:
                pass
    return total


def _inside(path: str, root: str) -> bool:
    r = os.path.realpath(path)
    return r == root or r.startswith(root + os.sep)


def state(ctx: Ctx, config_models: dict | None = None) -> dict:
    """画面・ControlDeck へ返す全体。items は保存中のモデル（共有から取った物と手で置いた物）。"""
    st = settings(ctx)
    led, use = ledger(ctx), usage(ctx)
    items, managed = [], 0
    known: set[str] = set()
    refs = config_refs(ctx)
    for eid, e in sorted(led.items()):
        e = {**e, "id": eid}
        exists = [f for f in e["files"] if os.path.isfile(os.path.join(ctx.models_dir, f))]
        if not exists:
            continue
        known.update(e["files"])
        size = int(e.get("size") or 0)
        managed += size
        items.append({"id": eid, "name": e.get("name") or os.path.basename(eid), "size": size, "origin": "share", "pinned": bool(e.get("pinned")),
                      "fetched_at": e.get("fetched_at"), "last_used_at": entry_last_used(e, use) or None,
                      "loaded": entry_loaded(e, use), "verified": e.get("verified"), "files": len(e["files"]),
                      "source": f"{e.get('root')}/{e.get('src')}", "in_use": bool(entry_users(ctx, eid, e, refs))})
    try:
        names = sorted(n for n in os.listdir(ctx.models_dir) if n.endswith(".gguf"))
    except OSError:
        names = []
    for n in names:
        if n in known:
            continue
        try:
            size = os.path.getsize(os.path.join(ctx.models_dir, n))
        except OSError:
            continue
        used = (use.get("used") or {}).get(n)
        items.append({"id": n, "name": n[:-5], "size": size, "origin": "manual", "pinned": True, "fetched_at": None, "last_used_at": used,
                      "loaded": n in (use.get("loaded") or []), "verified": None, "files": 1, "source": "",
                      "in_use": any(r == os.path.join(ctx.models_dir, n) for _a, r in refs)})
    limit, source = limit_bytes(ctx, st, managed)
    try:
        du = shutil.disk_usage(ctx.models_dir if os.path.isdir(ctx.models_dir) else os.path.dirname(ctx.models_dir) or "/")
        disk = {"free_bytes": du.free, "total_bytes": du.total}
    except OSError:
        disk = None
    return {"settings": st, "limit_bytes": limit, "limit_source": source, "managed_bytes": managed, "disk": disk, "items": items,
            "queue": read_json(ctx.p("queue.json"), []), "job": read_json(ctx.p("job.json"), {}), "history": read_json(ctx.p("history.json"), [])[-10:]}


def set_pin(ctx: Ctx, eid: str, pinned: bool) -> None:
    with locked(ctx):
        led = ledger(ctx)
        if eid not in led:
            raise CacheError("not_found", "共有から取ったモデルの中にありません（手で置いた物は消えません）", 404)
        led[eid]["pinned"] = bool(pinned)
        write_json(ctx.p("ledger.json"), led)


# ---------------------------------------------------------------- 設定が使っている物（0.7.1。参照を集めるのはここだけ）
_PATH_TOKEN = re.compile(r"(?:(?<=[\s=,:\"'])|^)(~?/[^\s\"',:=]+)")


def _walk_strs(o, key: str, out: list, depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(o, str):
        out.append((key, o))
    elif isinstance(o, dict):
        for k, v in o.items():
            _walk_strs(v, str(k), out, depth + 1)
    elif isinstance(o, (list, tuple)):
        for v in o:
            _walk_strs(v, key, out, depth + 1)


def _config_models(ctx: Ctx) -> dict:
    path = ctx.cfg.get("_config_path")
    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                m = json.load(f).get("models")
            if isinstance(m, dict):
                return m
        except (OSError, ValueError, AttributeError):
            pass
    m = ctx.cfg.get("models")
    return m if isinstance(m, dict) else {}


def _file_paths(path: str, md: str) -> list[str]:
    """run_config（JSON）・config（YAML など）の中に書かれた models_dir 配下の絶対パス（読むだけ・1 MiB まで）。"""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            txt = f.read(1 << 20)
    except OSError:
        return []
    return [m.group(1) for m in _PATH_TOKEN.finditer(txt) if os.path.expanduser(m.group(1)).startswith(md + os.sep)]


def config_refs(ctx: Ctx) -> list[tuple[str, str]]:
    """設定の models が指しているパス（別名・絶対パス）。形を問わず、どのランタイム（llama.cpp の file・radiance の model_dir・config・
    strata の control・run_config・args の中の値・run_config の JSON の中の値など）の値でも、絶対パス（~ 付きも）と、
    file・model_dir の相対（models_dir から）を拾う。models_dir の外・models_dir 自身は返さない。"""
    md = ctx.models_dir
    refs: list[tuple[str, str]] = []
    for alias, m in _config_models(ctx).items():
        if not isinstance(m, dict):
            continue
        strs: list[tuple[str, str]] = []
        _walk_strs(m, "", strs)
        cand: list[str] = []
        for key, v in strs:
            if key in ("file", "model_dir") and v and not v.startswith(("/", "~")):
                cand.append(os.path.join(md, v))
            for mm in _PATH_TOKEN.finditer(v):
                cand.append(mm.group(1))
            if key in ("run_config", "config") and v.startswith(("/", "~")):
                cand += _file_paths(os.path.expanduser(v), md)
        for c in cand:
            r = os.path.realpath(os.path.expanduser(c))
            if r.startswith(md + os.sep):
                refs.append((str(alias), r))
    return refs


def entry_alias(e: dict) -> str:
    """この取得が自分で設定へ登録した別名（分割した GGUF の組だけ）。これが指すだけなら「使われている」とは数えない。"""
    if e.get("alias"):
        return str(e["alias"])
    if e.get("mode") == "gguf" and len(e.get("files") or []) > 1:
        sm = SHARD_RE.match(os.path.basename(e["files"][0]))
        return alias_name(sm["stem"]) if sm else ""
    return ""


def alias_name(stem: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "-", stem)[:64]


def entry_users(ctx: Ctx, eid: str, e: dict, refs: list[tuple[str, str]]) -> list[str]:
    """台帳の 1 件を使っている設定の別名（無ければ空）。ファイル・それを含むフォルダ・フォルダごとの取得なら中の物。"""
    md, own = ctx.models_dir, entry_alias(e)
    files = [os.path.normpath(os.path.join(md, f)) for f in e.get("files") or []]
    folder = os.path.normpath(os.path.join(md, eid)) if e.get("mode") == "tree" and not e.get("paths_mode") else ""
    users: set[str] = set()
    for alias, r in refs:
        if own and alias == own:
            continue
        if any(r == f or f.startswith(r + os.sep) for f in files) or (folder and (r == folder or r.startswith(folder + os.sep) or folder.startswith(r + os.sep))):
            users.add(alias)
    return sorted(users)


def owned_rels(ctx: Ctx) -> set[str]:
    """この取得が置いた（置いている途中の）ファイルの相対パス。台帳の files と、取得の途中の pending。"""
    owned: set[str] = set()
    for e in ledger(ctx).values():
        owned.update(e.get("files") or [])
    for rels in read_json(ctx.p("pending.json"), {}).values():
        if isinstance(rels, list):
            owned.update(str(r) for r in rels)
    return owned


# ---------------------------------------------------------------- 消す
def _drop_files(ctx: Ctx, e: dict, keep: set | None = None) -> int:
    """keep は別の台帳の件も持っているファイル（フォルダの共通のファイル）。消さない。"""
    freed = 0
    for rel in e["files"]:
        if keep and rel in keep:
            continue
        path = os.path.join(ctx.models_dir, rel)
        if os.path.islink(path) or not _inside(os.path.dirname(path), ctx.models_dir):
            continue
        try:
            freed += os.path.getsize(path)
            os.unlink(path)
        except OSError:
            pass
        d = os.path.dirname(path)
        while d != ctx.models_dir and _inside(d, ctx.models_dir):       # 空になった入れ物は片付ける（models_dir 自身は残す）
            try:
                os.rmdir(d)
            except OSError:
                break
            d = os.path.dirname(d)
    return freed


def _unregister(ctx: Ctx, e: dict) -> bool:
    """消したファイルを指す設定の models の項目を外す（残すと起動で探して見つからない）。外したら True（芯に llama-swap の設定の読み直しを頼む）。"""
    path = ctx.cfg.get("_config_path")
    if not path or not os.path.exists(path):
        return False
    removed = False
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        models = raw.get("models") or {}
        files = {os.path.join(ctx.models_dir, r) for r in e["files"]}
        for alias, m in list(models.items()):
            f = m.get("file") if isinstance(m, dict) else None
            if not f:
                continue
            f = os.path.expanduser(f)
            f = f if os.path.isabs(f) else os.path.join(ctx.models_dir, f)
            if os.path.join(ctx.models_dir, os.path.relpath(os.path.realpath(f), ctx.models_dir)) in files or f in files:
                models.pop(alias)
                removed = True
        if removed:
            raw["models"] = models
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f2:
                json.dump(raw, f2, ensure_ascii=False, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
    except (OSError, ValueError, TypeError):
        return False
    return removed


def evict_entry(ctx: Ctx, eid: str, reason: str, peer: str = "") -> int:
    """台帳の 1 件を消す（ロックの中で呼ぶ）。戻りは空けた大きさ。"""
    led = ledger(ctx)
    e = led.get(eid)
    if e is None:
        return 0
    e = {**e, "id": eid}
    if entry_users(ctx, eid, e, config_refs(ctx)):        # 設定が使っている物は消さない（呼び出し側で先に断る・除くが、最後の砦）
        return 0
    led.pop(eid)
    keep = {f for k, o in led.items() for f in o.get("files") or []}
    freed = _drop_files(ctx, e, keep)
    _unregister(ctx, e)
    write_json(ctx.p("ledger.json"), led)
    mark_reload(ctx)
    _hook("emit", "model_evicted", model=eid, reason=reason, freed_mb=freed // (1024 * 1024))
    _hook("audit", "cache_evict", "ok", peer, model=eid, reason=reason)
    return freed


def mark_reload(ctx: Ctx, load: str = "") -> None:
    cur = read_json(ctx.p("reload.json"), {})
    cur["at"] = time.time()
    if load:
        cur["load"] = load
    write_json(ctx.p("reload.json"), cur)


def make_room(ctx: Ctx, need: int, protect: tuple = (), dry: bool = False, peer: str = "") -> dict:
    """need バイトを新しく置いても上限を超えないようにする（ロックの中）。足りなければ古い順（固定・読み込み中・最近使った・
    protect を除く）に消す。消しても足りないときは、何も消さずに CacheError。戻りは {"evicted": [...], "freed": n}。"""
    st = settings(ctx)
    led, use = ledger(ctx), usage(ctx)
    managed = sum(int(e.get("size") or 0) for e in led.values())
    limit, _ = limit_bytes(ctx, st, managed)
    try:
        free = shutil.disk_usage(ctx.models_dir if os.path.isdir(ctx.models_dir) else os.path.dirname(ctx.models_dir) or "/").free
    except OSError:
        free = 0
    over = managed + need - limit
    disk_short = need + max(MIN_FREE, int(float(st["reserve_gb"]) * 1e9)) - free
    if over <= 0 and disk_short <= 0:
        return {"evicted": [], "freed": 0}
    if not st["auto_evict"]:
        raise CacheError("over_limit", "保存の上限を超えます（自動で消す設定が切れています）。上限を上げるか、不要なモデルを消してください", 409)
    now = time.time()
    cands = []
    refs = config_refs(ctx)
    for eid, e in led.items():
        e = {**e, "id": eid}
        last = entry_last_used(e, use)
        if e.get("pinned") or eid in protect or entry_loaded(e, use) or (last and now - last < RECENT_USE_S and use.get("used")):
            continue
        if entry_users(ctx, eid, e, refs):
            continue
        cands.append((last, eid, int(e.get("size") or 0)))
    cands.sort()
    need_free = max(over, disk_short, 0)
    pick, got = [], 0
    for _last, eid, size in cands:
        if got >= need_free:
            break
        pick.append(eid)
        got += size
    if got < need_free:
        raise CacheError("too_big", f"消してよい物を全部消しても {need / 1e9:.1f} GB を置けません（上限か空き〔reserve_gb の分を残す〕が足りません。固定・使用中・設定が使っている物は消しません）", 409)
    if dry:
        return {"evicted": pick, "freed": got}
    freed = 0
    for eid in pick:
        freed += evict_entry(ctx, eid, "limit", peer)
    return {"evicted": pick, "freed": freed}


def remove_item(ctx: Ctx, eid: str, peer: str = "") -> int:
    with locked(ctx):
        led, use = ledger(ctx), usage(ctx)
        if eid not in led:
            raise CacheError("not_found", "共有から取ったモデルの中にありません（手で置いた物はここでは消しません）", 404)
        if entry_loaded({**led[eid], "id": eid}, use):
            raise CacheError("loaded", "読み込み中のモデルです。外してから", 409)
        users = entry_users(ctx, eid, {**led[eid], "id": eid}, config_refs(ctx))
        if users:
            raise CacheError("in_use", "設定のモデル（" + "・".join(users[:5]) + "）が使っているので消せません。先に設定から外してください", 409)
        return evict_entry(ctx, eid, "manual", peer)


def enforce(ctx: Ctx, peer: str = "") -> dict:
    """上限を下げたときなど、いま超えているなら古い物から消す。"""
    with locked(ctx):
        return make_room(ctx, 0, peer=peer)


# ---------------------------------------------------------------- 取得の依頼
def _clean_rel(rel, what: str = "path") -> str:
    if not isinstance(rel, str) or not rel or len(rel) > 500 or "\x00" in rel or rel.startswith("/") or "\\" in rel:
        raise CacheError("bad_path", f"{what} が正しくありません")
    parts = rel.split("/")
    if any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        raise CacheError("bad_path", f"{what} に使えない部分があります")
    return rel


def enqueue(ctx: Ctx, req: dict, peer: str = "") -> dict:
    root = str(req.get("root") or "")
    if not ROOT_RE.match(root):
        raise CacheError("bad_root", "根の名前が正しくありません")
    paths = req.get("paths") or []
    d = req.get("dir") or ""
    if bool(paths) == bool(d):
        raise CacheError("bad_request", "paths か dir のどちらか 1 つを指定してください")
    if paths:
        if not isinstance(paths, list) or len(paths) > PATHS_MAX:
            raise CacheError("bad_request", f"paths は {PATHS_MAX} 件までの並びです")
        paths = [_clean_rel(p) for p in paths]
    else:
        d = _clean_rel(d, "dir")
    load = str(req.get("load") or "")
    if load and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", load):
        raise CacheError("bad_request", "load は読み込むモデルの名前です")
    if not settings(ctx)["share_url"]:
        raise CacheError("no_share_url", "model-share の住所がありません（ControlDeck から届くか、画面で設定します）", 409)
    with locked(ctx):
        q = read_json(ctx.p("queue.json"), [])
        for it in q:
            if it["root"] == root and it.get("paths") == (paths or None) and it.get("dir") == (d or None):
                return it
        if len(q) >= QUEUE_MAX:
            raise CacheError("queue_full", "取得の順番待ちがいっぱいです", 429)
        item = {"id": uuid.uuid4().hex[:12], "root": root, "paths": paths or None, "dir": d or None, "load": load, "requested_at": time.time(),
                "by": str(peer)[:64]}
        q.append(item)
        write_json(ctx.p("queue.json"), q)
    _hook("audit", "cache_fetch", "queued", peer, root=root, item=item["id"])
    return item


def cancel(ctx: Ctx, item_id: str = "") -> int:
    """順番待ちから外す（item_id が空なら全部）。走っている物は control の取り消し印で止める。戻りは外した数。"""
    with locked(ctx):
        q = read_json(ctx.p("queue.json"), [])
        keep = [it for it in q if item_id and it["id"] != item_id]
        write_json(ctx.p("queue.json"), keep)
        job = read_json(ctx.p("job.json"), {})
        if job.get("state") == "running" and (not item_id or job.get("item_id") == item_id):
            write_json(ctx.p("cancel.json"), {"item_id": job.get("item_id"), "at": time.time()})
    return len(q) - len(keep)


# ---------------------------------------------------------------- model-share を読む
def _conn(base: str, timeout: float) -> tuple[http.client.HTTPConnection, str]:
    u = urlsplit(base)
    cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    return cls(u.hostname, u.port, timeout=timeout), u.hostname


def _get(base: str, path: str, headers: dict | None = None, timeout: float = 15.0):
    """(conn, resp)。呼び出し側が閉じる。"""
    conn, _ = _conn(base, timeout)
    conn.request("GET", path, headers={"User-Agent": "controldeck-node-modelcache", "Accept-Encoding": "identity", **(headers or {})})
    return conn, conn.getresponse()


def fetch_listing(base: str, timeout: float = 15.0) -> list[dict]:
    try:
        conn, resp = _get(base, "/models.json", timeout=timeout)
    except (OSError, http.client.HTTPException) as exc:
        raise CacheError("share_unreachable", f"model-share に届きません（{exc.__class__.__name__}）", 502) from None
    try:
        if resp.status != 200:
            raise CacheError("share_unreachable", f"model-share が HTTP {resp.status} を返しました", 502)
        data = json.loads(resp.read(64 * 1024 * 1024))
    except (OSError, http.client.HTTPException, ValueError):
        raise CacheError("share_unreachable", "model-share の一覧を読めません", 502) from None
    finally:
        conn.close()
    roots = data.get("roots") if isinstance(data, dict) else None
    if not isinstance(roots, list):
        raise CacheError("share_unreachable", "model-share の一覧の形が違います", 502)
    return roots


def units(roots: list[dict]) -> list[dict]:
    """一覧から「取れる単位」を作る: GGUF 1 つ（分割は 1 組）・フォルダ（GGUF 以外が混じるモデルの全部）・
    file（フォルダの中に重み〔.rad〕が複数あるとき、その 1 つ＋共通のファイル。0.7.1）。"""
    out: list[dict] = []
    for r in roots:
        rn = str(r.get("name") or "")
        for m in r.get("models") or []:
            if not m.get("public", True):
                continue
            files = [f for f in (m.get("files") or []) if isinstance(f, dict) and f.get("path")]
            ggufs = [f for f in files if f["path"].endswith(".gguf")]
            others = [f for f in files if not f["path"].endswith((".gguf", ".done", ".sha256"))]
            seen: set[str] = set()
            for f in sorted(ggufs, key=lambda x: x["path"]):
                p = f["path"]
                sm = SHARD_RE.match(os.path.basename(p))
                if sm:
                    key = os.path.dirname(p) + "/" + sm["stem"]
                    if key in seen:
                        continue
                    seen.add(key)
                    paths = sorted(g["path"] for g in ggufs if (m2 := SHARD_RE.match(os.path.basename(g["path"]))) and m2["stem"] == sm["stem"]
                                   and os.path.dirname(g["path"]) == os.path.dirname(p))
                    size = sum(g["size"] for g in ggufs if g["path"] in paths)
                    out.append({"kind": "gguf", "root": rn, "model": m["name"], "label": sm["stem"], "size": size, "paths": paths, "files": len(paths)})
                else:
                    out.append({"kind": "gguf", "root": rn, "model": m["name"], "label": os.path.basename(p)[:-5], "size": f["size"], "paths": [p], "files": 1})
            weights = [f for f in others if f["path"].lower().endswith(WEIGHT_EXT)]
            if len(weights) > 1:       # 重みが複数（Q6 と Q4 など）: 1 つずつ選べる。共通のファイル（設定・トークナイザなど）は一緒に付ける
                common = [f for f in files if f not in weights and not f["path"].endswith((".done", ".sha256"))]
                if len(common) + 1 <= PATHS_MAX:
                    for w in sorted(weights, key=lambda x: x["path"]):
                        paths = [w["path"]] + sorted(c["path"] for c in common)
                        out.append({"kind": "file", "root": rn, "model": m["name"], "label": f"{m['name']}/{os.path.basename(w['path'])}",
                                    "size": int(w.get("size") or 0) + sum(int(c.get("size") or 0) for c in common), "paths": paths, "files": len(paths)})
                    continue
            if others:
                out.append({"kind": "folder", "root": rn, "model": m["name"], "label": m["name"], "size": int(m.get("size") or sum(f["size"] for f in files)),
                            "dir": m["name"], "files": len(files)})
    return out


def sha_of(base: str, root: str, rel: str) -> str:
    try:
        conn, resp = _get(base, f"/sha256/{quote(root)}/{quote(rel)}", timeout=15.0)
    except (OSError, http.client.HTTPException):
        return ""
    try:
        if resp.status != 200:
            return ""
        tok = resp.read(1024).decode("utf-8", "replace").split(None, 1)
        h = tok[0].lower() if tok else ""
        return h if re.fullmatch(r"[0-9a-f]{64}", h) else ""
    except (OSError, http.client.HTTPException):
        return ""
    finally:
        conn.close()


# ---------------------------------------------------------------- 取得の作業
class Runner:
    """1 つの依頼を取る。control（芯が書く「いま取ってよいか・帯域」）を見て、止められたら Paused で抜ける（.part は残る）。"""

    def __init__(self, ctx: Ctx, control_path: str | None = None, sleep=time.sleep, clock=time.time) -> None:
        self.ctx, self.sleep, self.clock = ctx, sleep, clock
        self.control_path = control_path or ctx.control_path
        self._ctl_at, self._ctl = 0.0, {"allow": True}
        self.job: dict = {}
        self._job_at = 0.0
        self._rate_t, self._rate_b = clock(), 0
        self._speed = 0.0
        self.prio: dict = {}

    # ---- control・進み具合
    def control(self) -> dict:
        now = time.monotonic()
        if now - self._ctl_at >= 0.5:
            self._ctl_at = now
            ctl = read_json(self.control_path, None)
            if not ctl:
                self._ctl = {"allow": False, "reason": "no_core"}
            elif self.clock() - float(ctl.get("at") or 0) > CONTROL_STALE_S:
                self._ctl = {"allow": False, "reason": "core_silent"}
            else:
                self._ctl = ctl
        return self._ctl

    def check_stop(self) -> None:
        ctl = self.control()
        if not ctl.get("allow"):
            raise Paused(str(ctl.get("reason") or "paused"))
        c = read_json(self.ctx.p("cancel.json"), {})
        if c and c.get("item_id") == self.job.get("item_id"):
            raise Paused("cancelled")

    def save_job(self, force: bool = False, **kw) -> None:
        self.job.update(kw)
        now = time.monotonic()
        if force or now - self._job_at >= 1.0:
            self._job_at = now
            self.job["updated_at"] = self.clock()
            if self.prio:
                self.job["priority"] = self.prio
            write_json(self.ctx.p("job.json"), self.job)

    def throttle(self, nbytes: int) -> None:
        ctl = self.control()
        limit = float(ctl.get("limit_bps") or 0)
        now = self.clock()
        self._rate_b += nbytes
        elapsed = now - self._rate_t
        if elapsed >= 2.0:
            self._speed = self._rate_b / elapsed
            self._rate_t, self._rate_b = now, 0
        if limit > 0:
            # 次のチャンクを送る前に、平均が上限を超えないだけ待つ（0.25 秒ずつ切って止め印を見る）
            wait = nbytes / limit
            end = time.monotonic() + wait
            while time.monotonic() < end:
                self.check_stop()
                self.sleep(min(0.25, max(0.0, end - time.monotonic())))

    # ---- 計画
    def plan(self, base: str, item: dict) -> dict:
        roots = fetch_listing(base)
        root = next((r for r in roots if r.get("name") == item["root"]), None)
        if root is None:
            raise CacheError("not_found", f"根 {item['root']} が共有にありません", 404)
        table: dict[str, dict] = {}
        for m in root.get("models") or []:
            if not m.get("public", True):
                continue
            for f in m.get("files") or []:
                if isinstance(f, dict) and f.get("path"):
                    table[f["path"]] = f
        if item.get("dir"):
            d = item["dir"] + "/"
            files = sorted(p for p in table if p.startswith(d) and not p.endswith(".sha256"))
            if not files:
                raise CacheError("not_found", "共有にそのフォルダがありません（公開されていない場合も）", 404)
            mode = "tree"
        else:
            want: list[str] = []
            for p in item["paths"]:
                if p not in table:
                    raise CacheError("not_found", f"共有に {p} がありません（公開されていない場合も）", 404)
                sm = SHARD_RE.match(os.path.basename(p))
                if sm:       # 分割は同じ組を全部
                    sib = [q for q in table if os.path.dirname(q) == os.path.dirname(p) and (m2 := SHARD_RE.match(os.path.basename(q))) and m2["stem"] == sm["stem"]]
                    want += sib
                else:
                    want.append(p)
            files = sorted(set(want))
            mode = "gguf" if all(p.endswith(".gguf") for p in files) else "tree"
            if any(p.endswith(".sha256") for p in files):
                raise CacheError("bad_path", ".sha256 は取れません")
        if len(files) > FILES_MAX:
            raise CacheError("too_many_files", f"ファイルが多すぎます（{FILES_MAX} まで）")
        if mode == "gguf":
            if len(files) == 1:       # 1 つなら models_dir の直下（代理が自動で別名にして見つける）
                dests = {files[0]: os.path.basename(files[0])}
            else:                      # 分割の組は 1 つのフォルダへ（先頭だけを設定へ入れる）
                stem = SHARD_RE.match(os.path.basename(files[0]))
                folder = stem["stem"] if stem else os.path.basename(files[0])[:-5]
                dests = {p: f"{folder}/{os.path.basename(p)}" for p in files}
        else:
            dests = {p: f"{item['root']}/{p}" for p in files}
        for rel in dests.values():
            _clean_rel(rel, "置き先")
        sizes = {p: int(table[p].get("size") or 0) for p in files}
        return {"files": files, "dests": dests, "sizes": sizes, "total": sum(sizes.values()), "mode": mode}

    # ---- 置き先の確認（0.7.1）
    def check_dests(self, plan: dict, eid: str, led: dict, alias_new: str) -> None:
        """台帳に無い同名のファイル・フォルダ・リンクが置き先にあれば断る（上書きしない・台帳に勝手に載せない）。ロックの中で呼ぶ。"""
        md = self.ctx.models_dir
        owned = owned_rels(self.ctx)
        for rel in plan["dests"].values():
            cur = md
            for part in rel.split("/")[:-1]:       # 途中が手で置かれたファイル・リンクなら、入れ物を作れない
                cur = os.path.join(cur, part)
                if os.path.lexists(cur) and (os.path.islink(cur) or not os.path.isdir(cur)):
                    raise CacheError("exists_unmanaged", f"置き先の途中に手で置かれた同名の物があります（上書きしません）: {os.path.relpath(cur, md)}", 409)
            if os.path.lexists(os.path.join(md, rel)) and rel not in owned:
                raise CacheError("exists_unmanaged", f"置き先に手で置かれた同名の物があります（上書きしません）: {rel}。移すか消すか、名前を変えてから取ってください", 409)
        if alias_new and alias_new in _config_models(self.ctx) and entry_alias(led.get(eid) or {}) != alias_new:
            raise CacheError("alias_exists", f"設定の models に同じ名前（{alias_new}）が既にあります。上書きしません", 409)

    # ---- 絶対パスの検査（台帳 #33）
    def scan_baked(self, base: str, root: str, plan: dict) -> list[str]:
        found: list[str] = []
        for p in plan["files"]:
            size = plan["sizes"][p]
            ext = os.path.splitext(p)[1].lower()
            if p.endswith(".gguf") and (plan["mode"] == "tree" or root == "strata" or root.startswith("@strata")):
                span = min(size, HEAD_SCAN)
            elif ext in TEXT_EXT and size <= TEXT_SCAN:
                span = size
            else:
                continue
            if span <= 0:
                continue
            try:
                conn, resp = _get(base, f"/files/{quote(root)}/{quote(p)}", {"Range": f"bytes=0-{span - 1}"}, timeout=30.0)
            except (OSError, http.client.HTTPException):
                continue
            try:
                if resp.status not in (200, 206):
                    continue
                head = resp.read(span)
            except (OSError, http.client.HTTPException):
                continue
            finally:
                conn.close()
            for m in BAKED_RE.finditer(head):
                s = m.group(0).decode("utf-8", "replace")
                if not s.startswith(self.ctx.models_dir):
                    found.append(f"{p}: {s[:80]}")
                    break
        return found

    # ---- 1 ファイル
    def download(self, base: str, root: str, rel: str, dest: str, size: int, sha: str, done_before: int) -> bool:
        """dest へ取る。戻りは sha256 を照合したか。途中の失敗は再接続で続きから（6 回まで）。"""
        part = dest + ".part"
        meta_path = part + ".json"
        self._guard_dest(dest)
        os.makedirs(os.path.dirname(dest), mode=0o755, exist_ok=True)
        if os.path.isfile(dest) and os.path.getsize(dest) == size and (not sha or file_sha256(dest, self.check_stop) == sha):
            return bool(sha)       # 取得済み。進み具合は run_item の have に入っているので、ここでは足さない（二重に数えて 100% を超えない）
        url = f"/files/{quote(root)}/{quote(rel)}"
        attempts = 0
        while True:
            self.check_stop()
            meta = read_json(meta_path, {})
            have = os.path.getsize(part) if os.path.isfile(part) else 0
            if have > size or (have and meta.get("size") != size):
                have = 0
            hdrs = {}
            if have:
                hdrs["Range"] = f"bytes={have}-"
                if meta.get("etag"):
                    hdrs["If-Range"] = meta["etag"]
            try:
                conn, resp = _get(base, url, hdrs, timeout=30.0)
            except (OSError, http.client.HTTPException) as exc:
                attempts += 1
                if attempts > 6:
                    raise CacheError("share_unreachable", f"model-share に届きません（{exc.__class__.__name__}）", 502) from None
                self._backoff(attempts)
                continue
            try:
                if resp.status == 416:                      # 要求の範囲が大きさ以上: .part が既に全部か、版が変わった
                    if have == size:
                        break
                    have = 0
                    self._rollback(part, meta_path)
                    continue
                if resp.status == 404:
                    raise CacheError("not_found", f"共有に {rel} がありません", 404)
                if resp.status not in (200, 206):
                    attempts += 1
                    if attempts > 6:
                        raise CacheError("share_unreachable", f"model-share が HTTP {resp.status} を返しました", 502)
                    self._backoff(attempts)
                    continue
                if resp.status == 200 and have:              # 続きではなく全体が来た（版が変わった・Range 非対応）→ 最初から
                    have = 0
                    self._rollback(part, meta_path)
                if resp.status == 206:
                    cr = resp.getheader("Content-Range") or ""
                    m = re.match(r"bytes (\d+)-\d+/(\d+)", cr)
                    if not m or int(m.group(1)) != have or int(m.group(2)) != size:
                        self._rollback(part, meta_path)
                        continue
                elif int(resp.getheader("Content-Length") or -1) not in (-1, size):
                    raise CacheError("size_changed", f"共有の {rel} の大きさが一覧と違います（取り直してください）", 409)
                write_json(meta_path, {"etag": resp.getheader("ETag") or "", "size": size, "src": f"{root}/{rel}"})
                with open(part, "ab" if have else "wb") as out:
                    got = have
                    while True:
                        self.check_stop()
                        buf = resp.read(CHUNK)
                        if not buf:
                            break
                        out.write(buf)
                        got += len(buf)
                        self._advance(len(buf))
                        self.throttle(len(buf))
                if got >= size:
                    break
                attempts += 1                               # 途中で切れた
                if attempts > 6:
                    raise CacheError("share_unreachable", "転送が途中で切れ続けました", 502)
                self._backoff(attempts)
            except (OSError, http.client.HTTPException) as exc:
                attempts += 1
                if attempts > 6:
                    raise CacheError("share_unreachable", f"転送が途中で切れ続けました（{exc.__class__.__name__}）", 502) from None
                self._backoff(attempts)
            finally:
                conn.close()
        if os.path.getsize(part) != size:
            self._rollback(part, meta_path)
            raise CacheError("size_mismatch", f"{rel} の大きさが合いません（取り直してください）", 502)
        verified = False
        if sha:
            self.save_job(True, message=f"{os.path.basename(rel)} を照合中（sha256）")
            if file_sha256(part, self.check_stop) != sha:
                self._rollback(part, meta_path)
                raise CacheError("sha256_mismatch", f"{rel} の sha256 が共有の値と違います。置き換えずに捨てました", 502)
            verified = True
        self._guard_dest(dest)         # 取っている間に手で置かれた物を上書きしない
        os.replace(part, dest)
        try:
            os.unlink(meta_path)
        except OSError:
            pass
        return verified

    def _guard_dest(self, dest: str) -> None:
        """置き先に、この取得が置いたのでない物（手で置いたファイル・フォルダ・リンク）があれば断る。"""
        if os.path.lexists(dest) and os.path.relpath(dest, self.ctx.models_dir) not in owned_rels(self.ctx):
            raise CacheError("exists_unmanaged", f"置き先に手で置かれた同名の物があります（上書きしません）: {os.path.relpath(dest, self.ctx.models_dir)}", 409)

    def _rollback(self, part: str, meta_path: str) -> None:
        """.part を捨てる。数えていた分は進み具合から引く。"""
        try:
            n = os.path.getsize(part)
        except OSError:
            n = 0
        self._reset_part(part, meta_path)
        if n:
            self._advance(-n)

    def _backoff(self, attempts: int) -> None:
        end = time.monotonic() + min(30, 2 ** attempts)
        while time.monotonic() < end:
            self.check_stop()
            self.sleep(0.25)

    @staticmethod
    def _reset_part(part: str, meta_path: str) -> None:
        for p in (part, meta_path):
            try:
                os.unlink(p)
            except OSError:
                pass

    def _advance(self, n: int) -> None:
        total = max(1, self.job.get("bytes_total", 0))
        done = min(total, max(0, self.job.get("bytes_done", 0) + n))
        left = max(0, total - done)
        eta = round(left / self._speed) if self._speed > 0 else None
        self.save_job(bytes_done=done, speed_bps=int(self._speed), eta_s=eta)

    # ---- 1 つの依頼
    def run_item(self, item: dict) -> dict:
        ctx = self.ctx
        base = settings(ctx)["share_url"]
        if not base:
            raise CacheError("no_share_url", "model-share の住所がありません", 409)
        self.job = {"state": "running", "item_id": item["id"], "root": item["root"], "target": item.get("dir") or ",".join(item.get("paths") or [])[:200],
                    "started_at": self.clock(), "bytes_done": 0, "bytes_total": 0, "message": "共有の一覧を読んでいます", "speed_bps": 0, "eta_s": None}
        self.save_job(True)
        plan = self.plan(base, item)
        self.save_job(True, bytes_total=plan["total"], files=len(plan["files"]), message="絶対パスの検査")
        baked = self.scan_baked(base, item["root"], plan)
        if baked:
            raise CacheError("baked_paths", "作った機械の絶対パスが書き込まれているので取りません（別の機械では起動しません。台帳 #33）: " + " / ".join(baked[:3]), 422)
        first = plan["dests"][plan["files"][0]]
        if plan["mode"] == "gguf":
            eid = first
        elif item.get("dir"):
            eid = f"{item['root']}/{item['dir']}".rstrip("/")
        else:                                     # ファイルを選んだ取得（.rad など）: 先頭の指定がその台帳の名前（Q6 と Q4 は別の件）
            eid = f"{item['root']}/{item['paths'][0]}"
        alias_new = alias_name(SHARD_RE.match(os.path.basename(plan["files"][0]))["stem"]) if plan["mode"] == "gguf" and len(plan["files"]) > 1 else ""
        have = 0
        for p in plan["files"]:
            d = os.path.join(ctx.models_dir, plan["dests"][p])
            if os.path.isfile(d) and os.path.getsize(d) == plan["sizes"][p]:
                have += plan["sizes"][p]
            elif os.path.isfile(d + ".part"):
                have += min(os.path.getsize(d + ".part"), plan["sizes"][p])
        with locked(ctx):                                   # 置き場を作る（古い物を消す）。要るのは「これから取る分」
            led = ledger(ctx)
            self.check_dests(plan, eid, led, alias_new)
            if eid in led and all(os.path.isfile(os.path.join(ctx.models_dir, f)) for f in led[eid]["files"]):
                self.job["message"] = "すでに保存されています"
                need = 0
            else:
                need = max(0, plan["total"] - have)
                make_room(ctx, need, protect=(eid,), peer=item.get("by", ""))
            pend = read_json(ctx.p("pending.json"), {})            # 置き始める物を「これが置いた」と先に記録（落ちても手で置いた物と区別できる）
            pend[item["id"]] = list(plan["dests"].values())
            write_json(ctx.p("pending.json"), pend)
        self.save_job(True, message="取得中", bytes_done=have)
        verified_all = True
        for p in plan["files"]:
            self.save_job(True, current=os.path.basename(p))
            sha = sha_of(base, item["root"], p)
            dest = os.path.join(ctx.models_dir, plan["dests"][p])
            if not _inside(os.path.dirname(dest), ctx.models_dir) or os.path.islink(dest):
                raise CacheError("bad_path", "置き先が models_dir の外です")
            verified_all &= self.download(base, item["root"], p, dest, plan["sizes"][p], sha, have)
        entry = {"name": os.path.basename(eid) if plan["mode"] == "gguf" else item["root"] + "/" + (item["dir"] or ""), "root": item["root"],
                 "src": item.get("dir") or ",".join(item.get("paths") or []), "files": [plan["dests"][p] for p in plan["files"]],
                 "size": plan["total"], "fetched_at": self.clock(), "verified": verified_all, "pinned": False, "mode": plan["mode"]}
        if plan["mode"] == "tree" and not item.get("dir"):
            entry["paths_mode"] = True
        alias = ""
        if plan["mode"] == "gguf" and len(plan["files"]) > 1:      # 分割の組は先頭を設定へ入れる（フォルダの中なので自動では見つからない）
            alias = register_alias(ctx, SHARD_RE.match(os.path.basename(plan["files"][0]))["stem"], plan["dests"][plan["files"][0]])
            if alias:
                entry["alias"] = alias
        elif plan["mode"] == "gguf":
            alias = os.path.basename(plan["files"][0])[:-5]
        with locked(ctx):
            led = ledger(ctx)
            old = led.get(eid) or {}
            entry["pinned"] = bool(old.get("pinned"))
            led[eid] = entry
            write_json(ctx.p("ledger.json"), led)
            pend = read_json(ctx.p("pending.json"), {})
            if pend.pop(item["id"], None) is not None:
                write_json(ctx.p("pending.json"), pend)
        mark_reload(ctx, item.get("load") or "")
        return {"id": eid, "alias": alias, "size": plan["total"], "verified": verified_all, "files": len(plan["files"])}


def register_alias(ctx: Ctx, alias: str, rel: str) -> str:
    """分割した GGUF を設定の models へ入れる（別名＝組の名前）。入れた別名を返す。"""
    path = ctx.cfg.get("_config_path")
    if not path:
        return ""
    alias = alias_name(alias)
    try:
        raw = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
        raw.setdefault("models", {})[alias] = {"file": rel}
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except (OSError, ValueError):
        return ""
    return alias


def file_sha256(path: str, check=None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
            if check:
                check()
    return h.hexdigest()


def _history(ctx: Ctx, rec: dict) -> None:
    h = read_json(ctx.p("history.json"), [])
    h.append(rec)
    write_json(ctx.p("history.json"), h[-20:])


IOPRIO_CLASS_IDLE = 3
IOPRIO_WHO_PROCESS = 1
IOPRIO_CLASS_SHIFT = 13
_IOPRIO_SYSCALLS = {"x86_64": (251, 252), "aarch64": (30, 31), "arm64": (30, 31), "riscv64": (30, 31), "i386": (289, 290), "i686": (289, 290)}


def set_io_idle() -> str:
    """このプロセスの IO の優先度を idle にする（root は不要）。戻りは "idle"（ioprio_set で確かめた）・"ionice"（ionice の c3）・
    "unavailable: 理由"（できなかった。nice だけで続ける）。標準ライブラリだけ（ctypes の syscall。ionice があればその次に使う）。"""
    import platform
    why = ""
    nums = _IOPRIO_SYSCALLS.get(platform.machine().lower())
    if nums and sys.platform.startswith("linux"):
        try:
            import ctypes
            libc = ctypes.CDLL(None, use_errno=True)
            libc.syscall.restype = ctypes.c_long
            val = IOPRIO_CLASS_IDLE << IOPRIO_CLASS_SHIFT
            if libc.syscall(nums[0], IOPRIO_WHO_PROCESS, 0, val) == 0:
                got = libc.syscall(nums[1], IOPRIO_WHO_PROCESS, 0)
                if got >= 0 and got >> IOPRIO_CLASS_SHIFT == IOPRIO_CLASS_IDLE:
                    return "idle"
                why = "ioprio_set は通ったが読み戻して idle でない"
            else:
                why = f"ioprio_set が失敗（errno {ctypes.get_errno()}）"
        except (OSError, AttributeError, ValueError) as exc:
            why = f"ctypes が使えない（{exc.__class__.__name__}）"
    else:
        why = f"この環境（{platform.machine()}）の syscall 番号を持たない"
    exe = shutil.which("ionice")
    if exe:
        import subprocess
        try:
            if subprocess.run([exe, "-c", "3", "-p", str(os.getpid())], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5).returncode == 0:
                return "ionice"
            why += "・ionice も失敗"
        except (OSError, subprocess.SubprocessError):
            why += "・ionice も失敗"
    return "unavailable: " + why


def lower_priority() -> dict:
    """CPU は nice 19・IO は idle。できなかった物はそう記録する（job.json の priority・画面に出る）。"""
    res = {"nice": None, "io": ""}
    try:
        res["nice"] = os.nice(19)
    except OSError as exc:
        res["nice"] = f"failed: {exc.__class__.__name__}"
    res["io"] = set_io_idle()
    return res


def worker_main(cfg: dict, control_path: str | None = None, sleep=time.sleep) -> int:
    """順番待ちを先頭から取る。止められたら 75（芯が取ってよくなったら起こし直す）。順番待ちが空なら 0。"""
    ctx = Ctx(cfg)
    prio = lower_priority()    # ゲーム・配信の邪魔をしない: CPU と IO の優先度を最低に（失敗しても続ける。結果は画面に出す）
    run = Runner(ctx, control_path, sleep=sleep)
    run.prio = prio
    while True:
        q = read_json(ctx.p("queue.json"), [])
        if not q:
            if run.job.get("state") == "running":
                run.save_job(True, state="done")
            return 0
        item = q[0]
        try:
            run.control()
            run.job = {"item_id": item["id"]}
            run.check_stop()
            res = run.run_item(item)
        except Paused as p:
            if p.reason == "cancelled":
                run.save_job(True, state="idle", message="取り消しました")
                with locked(ctx):
                    write_json(ctx.p("queue.json"), [i for i in read_json(ctx.p("queue.json"), []) if i["id"] != item["id"]])
                    try:
                        os.unlink(ctx.p("cancel.json"))
                    except OSError:
                        pass
                _history(ctx, {"at": time.time(), "item": item["id"], "root": item["root"], "result": "cancelled"})
                continue
            run.save_job(True, state="paused", paused_reason=p.reason, message="一時停止（続きから取ります）")
            _hook("emit", "model_fetch_paused", reason=p.reason)
            return 75
        except CacheError as e:
            run.save_job(True, state="error", error={"code": e.code, "message": e.message}, message=e.message)
            _hook("emit", "model_fetch_failed", code=e.code, root=item["root"])
            with locked(ctx):
                write_json(ctx.p("queue.json"), [i for i in read_json(ctx.p("queue.json"), []) if i["id"] != item["id"]])
            _history(ctx, {"at": time.time(), "item": item["id"], "root": item["root"], "result": "error", "code": e.code, "message": e.message})
            continue
        except Exception as e:  # noqa: BLE001
            msg = f"取得の作業が失敗しました: {e.__class__.__name__}"
            run.save_job(True, state="error", error={"code": "internal", "message": msg}, message=msg)
            with locked(ctx):
                write_json(ctx.p("queue.json"), [i for i in read_json(ctx.p("queue.json"), []) if i["id"] != item["id"]])
            _history(ctx, {"at": time.time(), "item": item["id"], "root": item["root"], "result": "error", "code": "internal", "message": msg})
            continue
        run.save_job(True, state="done", message="取得しました", result=res)
        _hook("emit", "model_fetched", model=res["id"], size_mb=res["size"] // (1024 * 1024), verified=res["verified"])
        _hook("audit", "cache_fetch", "ok", item.get("by", ""), model=res["id"], verified=res["verified"])
        with locked(ctx):
            write_json(ctx.p("queue.json"), [i for i in read_json(ctx.p("queue.json"), []) if i["id"] != item["id"]])
        _history(ctx, {"at": time.time(), "item": item["id"], "root": item["root"], "result": "ok", "model": res["id"], "size": res["size"], "verified": res["verified"]})
        try:                  # 取ったあとの上限の確認（上限を下げた後など）
            enforce(ctx)
        except CacheError:
            pass


if __name__ == "__main__":
    sys.exit(0)
