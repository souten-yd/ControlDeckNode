"""モデルの取得と保存（modelcache.py・agentops の cache_*・芯の取得の判定）の試験。model-share の代わりに、同じ口
（/models.json・/files の Range・ETag・If-Range・/sha256）を持つ模擬の共有を 127.0.0.1 に立てる（外へは出ない）。

目的: 共有から取ったモデルが、途中から再開でき（Range）、sha256 を照合してから置かれ、容量の上限の中で古い物から消え（固定・読み込み中・
  手で置いた物は消えない）、ゲーム中は止まり、作った機械の絶対パスが入った派生は断られること。
根拠: 2026-12-20 利用者「推論 PC の LLM フォルダを共有し、自由に読み取りのみできるように」「容量が一定以内であれば保存しておく」。
  ControlDeckNode 台帳 #33（Strata の派生は絶対パスが入っていて別の機械では起動しない）。
"""
import hashlib
import http.server
import json
import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import agentops
import modelcache
import nodeagent

from .helpers import AgentCase, make_cfg, write_config

BLOB = (b"0123456789abcdef" * 4096)          # 64 KiB
SHA = hashlib.sha256(BLOB).hexdigest()


class FakeShare:
    """模擬の model-share。files: {"root/相対": bytes}。ranges に受けた Range の見出しを残す。"""

    def __init__(self, files: dict[str, bytes], with_sha: bool = True, bad_sha: bool = False):
        self.files, self.ranges, self.with_sha, self.bad_sha = files, [], with_sha, bad_sha
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path == "/models.json":
                    roots: dict = {}
                    for k, v in outer.files.items():
                        root, rel = k.split("/", 1)
                        model = rel.split("/")[0] if "/" in rel else "(root)"
                        r = roots.setdefault(root, {"name": root, "models": {}})
                        m = r["models"].setdefault(model, {"name": model, "size": 0, "file_count": 0, "public": True, "files": []})
                        m["size"] += len(v)
                        m["file_count"] += 1
                        m["files"].append({"path": rel, "size": len(v), "mtime": 1.0})
                    body = json.dumps({"roots": [{"name": r["name"], "models": list(r["models"].values())} for r in roots.values()]}).encode()
                    return self._ok(200, body)
                m = re.match(r"/(files|sha256)/([^/]+)/(.+)", self.path)
                key = f"{m[2]}/{m[3]}" if m else ""
                if not m or key not in outer.files:
                    return self._ok(404, b"no")
                data = outer.files[key]
                if m[1] == "sha256":
                    if not outer.with_sha:
                        return self._ok(404, b"no")
                    h = hashlib.sha256(data).hexdigest()
                    return self._ok(200, (("0" * 64 if outer.bad_sha else h) + "  x\n").encode())
                etag = f'"{len(data):x}"'
                rng = self.headers.get("Range")
                if rng:
                    outer.ranges.append(rng)
                mm = re.match(r"bytes=(\d+)-(\d*)", rng or "")
                if mm and int(mm[1]) >= len(data):
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{len(data)}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if mm:
                    a = int(mm[1])
                    b = int(mm[2]) if mm[2] else len(data) - 1
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {a}-{b}/{len(data)}")
                    part = data[a:b + 1]
                else:
                    self.send_response(200)
                    part = data
                self.send_header("ETag", etag)
                self.send_header("Content-Length", str(len(part)))
                self.end_headers()
                self.wfile.write(part)

            def _ok(self, code, body):
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class CacheBase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.cfg = make_cfg(self.tmp)
        self.conf = write_config(self.cfg, self.tmp / "config.json")
        self.ctx = modelcache.Ctx(self.cfg)
        self.models = Path(self.ctx.models_dir)
        for n in ("a.gguf", "b.gguf"):          # make_cfg が置く手置きのモデルは、この試験では邪魔なので片付ける
            (self.models / n).unlink()
        self.shares: list[FakeShare] = []
        # 作業の control（取ってよい）
        self.control = self.tmp / "control.json"
        self.allow(True)

    def tearDown(self):
        for s in self.shares:
            s.close()

    def share(self, files, **kw) -> FakeShare:
        s = FakeShare(files, **kw)
        self.shares.append(s)
        modelcache.save_settings(self.ctx, {"share_url": s.url, "max_gb": 1})
        return s

    def allow(self, ok: bool, reason: str = "", limit: float = 0):
        self.control.write_text(json.dumps({"at": time.time(), "allow": ok, "reason": reason, "limit_bps": limit}))

    def runner(self) -> modelcache.Runner:
        return modelcache.Runner(self.ctx, str(self.control), sleep=lambda s: None)

    def fetch(self, **req):
        modelcache.enqueue(self.ctx, req)
        return modelcache.worker_main(self.cfg, str(self.control), sleep=lambda s: None)

    def put_entry(self, eid: str, size: int, fetched_at: float, **kw):
        (self.models / eid).write_bytes(b"x" * size)
        with modelcache.locked(self.ctx):
            led = modelcache.ledger(self.ctx)
            led[eid] = {"name": eid, "root": "r", "src": eid, "files": [eid], "size": size, "fetched_at": fetched_at, "verified": True, "pinned": False, **kw}
            modelcache.write_json(self.ctx.p("ledger.json"), led)


class FetchTests(CacheBase):
    def test_fetch_gguf_verifies_sha_and_registers_in_ledger(self):
        """目的: 共有の GGUF を取り、sha256 を照合して models_dir の直下に置き、台帳に載る（代理が別名で自動で見つける）。.part は残らない。
        根拠: 2026-12-20 利用者「推論 PC の LLM フォルダを共有し…」。"""
        self.share({"root/m/a-Q4.gguf": BLOB})
        self.assertEqual(self.fetch(root="root", paths=["m/a-Q4.gguf"]), 0)
        self.assertEqual((self.models / "a-Q4.gguf").read_bytes(), BLOB)
        self.assertFalse((self.models / "a-Q4.gguf.part").exists())
        e = modelcache.ledger(self.ctx)["a-Q4.gguf"]
        self.assertTrue(e["verified"])
        self.assertEqual(e["size"], len(BLOB))
        self.assertIn("a-Q4", nodeagent.available_models(self.cfg))
        self.assertEqual(modelcache.read_json(self.ctx.p("job.json"), {})["state"], "done")
        self.assertIn("reload", os.path.basename(self.ctx.p("reload.json")))
        self.assertTrue(os.path.exists(self.ctx.p("reload.json")))

    def test_resume_uses_range_from_part(self):
        """目的: 途中まで取った .part があれば、Range（続きから）と If-Range で取り、先頭からは取り直さない。結果は完全で sha256 が合う。
        根拠: 2026-12-20 依頼（途中から再開できる形）。ゲーム中の停止からの再開もこの道。"""
        sh = self.share({"root/m/a.gguf": BLOB})
        part = self.models / "a.gguf.part"
        part.write_bytes(BLOB[:10000])
        (self.models / "a.gguf.part.json").write_text(json.dumps({"etag": f'"{len(BLOB):x}"', "size": len(BLOB), "src": "root/m/a.gguf"}))
        self.fetch(root="root", paths=["m/a.gguf"])
        self.assertTrue(any(r == "bytes=10000-" for r in sh.ranges), sh.ranges)
        self.assertEqual((self.models / "a.gguf").read_bytes(), BLOB)

    def test_sha_mismatch_discards(self):
        """目的: sha256 が共有の値と違えば、置き換えずに捨て（.part も消す）、失敗の理由を job に残す。
        根拠: 2026-12-20 依頼（sha256 で照合し .part から置き換える）。"""
        self.share({"root/m/a.gguf": BLOB}, bad_sha=True)
        self.fetch(root="root", paths=["m/a.gguf"])
        self.assertFalse((self.models / "a.gguf").exists())
        self.assertFalse((self.models / "a.gguf.part").exists())
        job = modelcache.read_json(self.ctx.p("job.json"), {})
        self.assertEqual(job["state"], "error")
        self.assertEqual(job["error"]["code"], "sha256_mismatch")
        self.assertEqual(modelcache.read_json(self.ctx.p("queue.json"), []), [])

    def test_without_sha_is_marked_unverified(self):
        """目的: 共有に sha256 が計算されていないときは取れるが、台帳に verified=False（画面に「照合なし」）と残す。大きさは照らす。
        根拠: 2026-12-20（共有の sha256 は事前計算。無くても使えるが偽らない）。"""
        self.share({"root/m/a.gguf": BLOB}, with_sha=False)
        self.fetch(root="root", paths=["m/a.gguf"])
        self.assertIs(modelcache.ledger(self.ctx)["a.gguf"]["verified"], False)

    def test_pause_when_not_allowed_keeps_part_and_resumes(self):
        """目的: 芯が「取ってはいけない」（ゲーム中）と書いたら、作業は 75 で抜け、.part を残す。許されたら続きから完了する。
        根拠: 2026-12-20 依頼（ゲーム中は取得を止める。既定は止める）。ゲームの体験が最優先（AGENTS.md）。"""
        self.share({"root/m/a.gguf": BLOB})
        modelcache.enqueue(self.ctx, {"root": "root", "paths": ["m/a.gguf"]})
        self.allow(False, "gaming")
        self.assertEqual(modelcache.worker_main(self.cfg, str(self.control), sleep=lambda s: None), 75)
        self.assertEqual(modelcache.read_json(self.ctx.p("job.json"), {}).get("paused_reason"), "gaming")
        self.assertFalse((self.models / "a.gguf").exists())
        self.assertEqual(len(modelcache.read_json(self.ctx.p("queue.json"), [])), 1)
        self.allow(True)
        self.assertEqual(modelcache.worker_main(self.cfg, str(self.control), sleep=lambda s: None), 0)
        self.assertEqual((self.models / "a.gguf").read_bytes(), BLOB)

    def test_stale_control_pauses(self):
        """目的: 芯の control が 60 秒より古ければ（芯が止まった・固まった）作業は自分で止まる。
        根拠: 2026-12-20（芯が落ちたまま取り続けてゲームの邪魔をしない）。"""
        self.share({"root/m/a.gguf": BLOB})
        modelcache.enqueue(self.ctx, {"root": "root", "paths": ["m/a.gguf"]})
        self.control.write_text(json.dumps({"at": time.time() - 120, "allow": True}))
        self.assertEqual(modelcache.worker_main(self.cfg, str(self.control), sleep=lambda s: None), 75)

    def test_baked_absolute_paths_are_refused(self):
        """目的: 作った機械の絶対パスが書き込まれた派生（Strata の experts.txt など）は、取る前に見つけて断り、何も置かない。
        根拠: ControlDeckNode 台帳 #33（別の機械へ写すと起動しない）。2026-12-20 依頼 5。"""
        self.share({"strata/m/experts.txt": b"/data1tb/LLM/m/x.bin\n", "strata/m/w.strata": BLOB})
        self.fetch(root="strata", dir="m")
        job = modelcache.read_json(self.ctx.p("job.json"), {})
        self.assertEqual(job["error"]["code"], "baked_paths")
        self.assertFalse((self.models / "strata").exists())

    def test_folder_keeps_tree_and_clean_folder_is_fetched(self):
        """目的: フォルダの取得は models_dir/<根>/<相対> に木のまま置き、絶対パスの無いものは取れる。
        根拠: 2026-12-20 依頼（モデルのフォルダやファイルを取る）。"""
        self.share({"r2/m/cfg.json": b'{"a": 1}', "r2/m/w.bin": BLOB})
        self.fetch(root="r2", dir="m")
        self.assertEqual((self.models / "r2/m/w.bin").read_bytes(), BLOB)
        self.assertIn("r2/m", modelcache.ledger(self.ctx))

    def test_split_gguf_goes_to_folder_and_is_registered(self):
        """目的: 分割した GGUF は組を全部取って 1 つのフォルダに置き、先頭を設定の models へ入れる（自動の別名に分割の欠片が並ばない）。
        根拠: 2026-12-20 依頼。共有の実物（DeepSeek・GLM）が分割。"""
        self.share({"root/m/q/x-00001-of-00002.gguf": BLOB, "root/m/q/x-00002-of-00002.gguf": BLOB[:100]})
        self.fetch(root="root", paths=["m/q/x-00001-of-00002.gguf"])
        self.assertTrue((self.models / "x/x-00002-of-00002.gguf").exists())
        self.assertEqual(json.loads(self.conf.read_text())["models"]["x"]["file"], "x/x-00001-of-00002.gguf")

    def test_units_groups_shards_and_folders(self):
        """目的: 一覧から「取れる単位」を作る（GGUF 1 つ・分割は 1 組・GGUF 以外が混じるモデルはフォルダ）。
        根拠: 2026-12-20 依頼（モデルを選ぶ）。"""
        sh = self.share({"root/m/x-00001-of-00002.gguf": b"a", "root/m/x-00002-of-00002.gguf": b"b", "root/n/w.gguf": b"c", "root/n/cfg.json": b"{}"})
        us = modelcache.units(modelcache.fetch_listing(sh.url))
        kinds = sorted((u["kind"], u["label"]) for u in us)
        self.assertEqual(kinds, [("folder", "n"), ("gguf", "w"), ("gguf", "x")])
        self.assertEqual([u for u in us if u["label"] == "x"][0]["files"], 2)

    def test_bad_requests_refused(self):
        """目的: .. ・絶対・隠しパス・住所なし・公開の IP・資格情報つきの住所は依頼の時点で断る。
        根拠: AGENTS.md（任意の場所へ書かせない）。2026-12-20 依頼 3（住所は ControlDeck が決める。家の中だけ）。"""
        self.share({"root/m/a.gguf": BLOB})
        for bad in ({"root": "root", "paths": ["../x.gguf"]}, {"root": "root", "paths": ["/etc/x"]}, {"root": "root", "paths": [".h/x"]},
                    {"root": "a/b", "paths": ["x.gguf"]}, {"root": "root"}, {"root": "root", "paths": ["a"], "dir": "b"}):
            with self.assertRaises(modelcache.CacheError, msg=bad):
                modelcache.enqueue(self.ctx, bad)
        for url in ("http://8.8.8.8:8789", "ftp://192.168.1.2", "http://u:p@192.168.1.2", "http://192.168.1.2/x?y"):
            with self.assertRaises(modelcache.CacheError, msg=url):
                modelcache.validate_share_url(url)
        self.assertEqual(modelcache.validate_share_url("http://192.168.68.10:8789/"), "http://192.168.68.10:8789")
        self.assertEqual(modelcache.validate_share_url("http://100.64.1.2:8789"), "http://100.64.1.2:8789")
        self.assertEqual(modelcache.validate_share_url("192.168.68.10:8789"), "http://192.168.68.10:8789")
        modelcache.save_settings(self.ctx, {"share_url": ""})
        with self.assertRaises(modelcache.CacheError):
            modelcache.enqueue(self.ctx, {"root": "root", "paths": ["a.gguf"]})


class EvictTests(CacheBase):
    def setUp(self):
        super().setUp()
        modelcache.save_settings(self.ctx, {"max_gb": 1000 / 1e9})        # 上限 1000 バイト

    def names(self):
        return sorted(modelcache.ledger(self.ctx))

    def test_lru_evicts_oldest_first(self):
        """目的: 上限を超えるときは、最後に使った（取った）のが古い物から消し、足りるところで止める。
        根拠: 2026-12-20 依頼 2（上限を超えたら LRU で消す）。"""
        now = time.time() - 100000
        self.put_entry("old.gguf", 400, now)
        self.put_entry("mid.gguf", 400, now + 10)
        with modelcache.locked(self.ctx):
            res = modelcache.make_room(self.ctx, 400)
        self.assertEqual(res["evicted"], ["old.gguf"])
        self.assertEqual(self.names(), ["mid.gguf"])
        self.assertFalse((self.models / "old.gguf").exists())

    def test_use_record_protects(self):
        """目的: 使用の記録（usage.json）で最近使われたモデルは、取った日が古くても後に回る。読み込み中は消さない。
        根拠: 2026-12-20 依頼 2（使用の記録・今読み込まれていないものから）。"""
        t = time.time()
        self.put_entry("a.gguf", 400, t - 90000)
        self.put_entry("b.gguf", 400, t - 80000)
        modelcache.write_json(self.ctx.p("usage.json"), {"loaded": [], "used": {"a.gguf": t - 5000}})
        with modelcache.locked(self.ctx):
            self.assertEqual(modelcache.make_room(self.ctx, 400)["evicted"], ["b.gguf"])
        self.put_entry("c.gguf", 400, t - 70000)
        modelcache.write_json(self.ctx.p("usage.json"), {"loaded": ["c.gguf"], "used": {}})
        with modelcache.locked(self.ctx):
            res = modelcache.make_room(self.ctx, 400)
        self.assertEqual(res["evicted"], ["a.gguf"])
        self.assertIn("c.gguf", self.names())

    def test_pinned_and_manual_never_evicted_and_too_big_deletes_nothing(self):
        """目的: 固定・手で置いた物は消さない。消してよい物を全部消しても足りないなら、何も消さずに too_big で断る。
        根拠: 2026-12-20 依頼 2（固定・手で置いたモデルは既定では消さない）。"""
        self.put_entry("pin.gguf", 700, time.time() - 99999, pinned=True)
        (self.models / "manual.gguf").write_bytes(b"m" * 5000)
        self.put_entry("free.gguf", 200, time.time() - 99999)
        with modelcache.locked(self.ctx):
            with self.assertRaises(modelcache.CacheError) as cm:
                modelcache.make_room(self.ctx, 600)
        self.assertEqual(cm.exception.code, "too_big")
        self.assertEqual(self.names(), ["free.gguf", "pin.gguf"])
        st = modelcache.state(self.ctx)
        self.assertEqual(sorted(i["origin"] for i in st["items"]), ["manual", "share", "share"])
        self.assertTrue((self.models / "manual.gguf").exists())

    def test_auto_evict_off_refuses(self):
        """目的: 自動で消す設定が切れていれば、上限を超える取得は over_limit で断り、何も消さない。
        根拠: 2026-12-20 依頼 2（自動で消すかどうかの設定）。"""
        modelcache.save_settings(self.ctx, {"auto_evict": False})
        self.put_entry("a.gguf", 800, time.time() - 99999)
        with modelcache.locked(self.ctx):
            with self.assertRaises(modelcache.CacheError) as cm:
                modelcache.make_room(self.ctx, 800)
        self.assertEqual(cm.exception.code, "over_limit")
        self.assertEqual(self.names(), ["a.gguf"])

    def test_fetch_makes_room_and_unregisters_config(self):
        """目的: 取得が上限を超えるときは古い物を消し、消したファイルを指す設定の models の項目も外す。
        根拠: 2026-12-20 依頼 2。残すと起動で探して見つからない。"""
        self.put_entry("old.gguf", 500, time.time() - 99999)
        self.conf.write_text(json.dumps({"models": {"oldie": {"file": "old.gguf"}}}))
        self.cfg["models"] = {}
        self.share({"root/m/new.gguf": b"n" * 700})
        modelcache.save_settings(self.ctx, {"max_gb": 1000 / 1e9})
        self.fetch(root="root", paths=["m/new.gguf"])
        self.assertEqual(self.names(), ["new.gguf"])
        self.assertNotIn("oldie", json.loads(self.conf.read_text()).get("models", {}))

    def test_pin_and_remove_ops(self):
        """目的: cache_pin で固定・解除、cache_remove で手動の削除（読み込み中は断る）、手で置いた物は対象外。
        根拠: 2026-12-20 依頼 2（固定・手動の削除）。"""
        self.put_entry("a.gguf", 100, time.time())
        base = {"config": str(self.conf), "peer": "t"}
        self.assertEqual(agentops.op_cache_pin({**base, "args": {"id": "a.gguf", "pinned": True}})["code"], 200)
        self.assertTrue(modelcache.ledger(self.ctx)["a.gguf"]["pinned"])
        modelcache.write_json(self.ctx.p("usage.json"), {"loaded": ["a.gguf"], "used": {}})
        self.assertEqual(agentops.op_cache_remove({**base, "args": {"id": "a.gguf"}})["code"], 409)
        modelcache.write_json(self.ctx.p("usage.json"), {"loaded": [], "used": {}})
        self.assertEqual(agentops.op_cache_remove({**base, "args": {"id": "a.gguf"}})["code"], 200)
        self.assertEqual(agentops.op_cache_remove({**base, "args": {"id": "nothing"}})["code"], 404)

    def test_auto_limit_from_free_space(self):
        """目的: max_gb=0 のときの上限は、空きと保存中の合計の半分以下で、空きに reserve を残す。
        根拠: 2026-12-20 依頼 2（既定は空き容量から決める案）。"""
        modelcache.save_settings(self.ctx, {"max_gb": 0, "reserve_gb": 0})
        st = modelcache.state(self.ctx)
        self.assertEqual(st["limit_source"], "auto")
        free = st["disk"]["free_bytes"]
        self.assertLessEqual(st["limit_bytes"], free // 2 + 1)
        modelcache.save_settings(self.ctx, {"reserve_gb": 10 ** 5})
        self.assertEqual(modelcache.state(self.ctx)["limit_bytes"], 0)


class CoreTests(AgentCase):
    """芯の判定: 順番待ちがあれば作業を起こし、ゲーム・配信中は止める（設定で絞って続けることもできる）。"""

    def setUp(self):
        super().setUp()
        self.spawned = []
        p = mock.patch.object(nodeagent, "start_op_process", lambda cfg, op, payload, detached=False: self.spawned.append((op, payload)) or mock.Mock(poll=lambda: None, returncode=None))
        p.start()
        self.addCleanup(p.stop)
        self.ctx = modelcache.Ctx(self.cfg)
        modelcache.write_json(self.ctx.p("queue.json"), [{"id": "1", "root": "r", "paths": ["a.gguf"], "dir": None}])

    def control(self):
        return json.loads(Path(self.sup.fetch_control_path()).read_text())

    def test_starts_worker_when_idle(self):
        """目的: 順番待ちがあり、ゲーム中でなければ取得の作業を起こし、control に allow=true を書く。
        根拠: 2026-12-20 依頼 1。"""
        self.sup._fetch_tick(self.clock[0])
        self.assertEqual([o for o, _ in self.spawned], ["fetch_worker"])
        self.assertTrue(self.control()["allow"])
        self.assertEqual(self.sup.status()["fetch"]["queued"], 1)

    def test_game_blocks_worker_and_writes_deny(self):
        """目的: ゲーム中は作業を起こさず、動いている作業へは allow=false を書く（作業が自分で止まる）。
        根拠: 2026-12-20 依頼 1（ゲーム中は取得を止める。既定は止める）。AGENTS.md（ゲームの体験が最優先）。"""
        import gamedetect
        self.sup.game = gamedetect.Game("1", "reaper", (1,), "g")
        self.sup._fetch_tick(self.clock[0])
        self.assertEqual(self.spawned, [])
        self.assertFalse(self.control()["allow"])
        self.assertEqual(self.control()["reason"], "gaming")

    def test_game_with_setting_limits_bandwidth(self):
        """目的: fetch_while_gaming が真なら、ゲーム中も取るが帯域を gaming_limit_mbps に絞る。
        根拠: 2026-12-20 依頼 1（止めるか、帯域を絞る）。"""
        import gamedetect
        modelcache.save_settings(self.ctx, {"fetch_while_gaming": True, "gaming_limit_mbps": 4})
        self.sup.game = gamedetect.Game("1", "reaper", (1,), "g")
        self.sup._fetch_tick(self.clock[0])
        c = self.control()
        self.assertTrue(c["allow"])
        self.assertEqual(c["limit_bps"], 4 * 125000)
        self.assertEqual(len(self.spawned), 1)

    def test_usage_written_for_loaded_model(self):
        """目的: 読み込み中のモデルを usage.json（相対パス）へ記録する。取ったモデルを古い順に消す判断の元。
        根拠: 2026-12-20 依頼 2（使用の記録・今読み込まれていないものは消してよい）。"""
        self.sup.loaded = ("a",)
        modelcache.write_json(self.ctx.p("queue.json"), [])
        self.sup._fetch_tick(self.clock[0])
        u = json.loads(Path(self.ctx.p("usage.json")).read_text())
        self.assertEqual(u["loaded"], ["a.gguf"])

    def test_reload_marker_restarts_swap_when_idle(self):
        """目的: 取れたモデルの印（reload.json）を見たら、走っている依頼が無いときだけ llama-swap の設定を読み直させる（restart_swap）。
        根拠: 2026-12-20 依頼 4（取って読み込む）。推論の途中を切らない。"""
        modelcache.write_json(self.ctx.p("queue.json"), [])
        self.sup.proc = mock.Mock(poll=lambda: None)
        modelcache.write_json(self.ctx.p("reload.json"), {"at": 1, "load": "a"})
        self.sup._fetch_tick(self.clock[0])
        self.assertTrue(self.sup.restart_swap)
        self.assertEqual(self.sup.load_after, "a")


class InferKindTests(unittest.TestCase):
    def test_infer_roles(self):
        """目的: 設定の role か extra_args の --embedding・--reranking から、埋め込み・reranker の役を申告する（?kind=infer）。チャット用は役なし。
        根拠: 2026-12-20 依頼 7（役の申告が無く埋め込みの振り分けが生きなかった）。"""
        self.assertEqual(nodeagent.model_infer_role({"extra_args": ["--embedding"]}), "embedding")
        self.assertEqual(nodeagent.model_infer_role({"extra_args": ["--reranking"]}), "reranker")
        self.assertEqual(nodeagent.model_infer_role({"role": "asr"}), "asr")
        self.assertEqual(nodeagent.model_infer_role({"role": "x", "extra_args": []}), "")


if __name__ == "__main__":
    unittest.main()
