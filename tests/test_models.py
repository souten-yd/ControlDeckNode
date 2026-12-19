"""モデルの管理（agentops の models_list・models_add・models_remove。必要時起動の操作を直接）の試験。models_dir の外・../・*.gguf 以外・シンボリックリンクを触らせない。

目的: 遠隔でモデルを登録・消去・一覧できるが、models_dir の外のファイルは決して登録も消去もしないこと。読み込み中のモデルは消さないこと。
  一覧に大きさ・量子化・VRAM に載るかの目安が出ること。
根拠: 2026-12-19 利用者の依頼「遠隔の電源・更新・自己回復…」の遠隔の操作（モデルの管理）。2026-12-03「モデルの切り替え機能は必要」。
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agentops
import gamedetect

from .helpers import make_cfg, read_jsonl, write_config


class ModelsBase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.cfg = make_cfg(self.tmp)
        self.models = Path(self.cfg["models_dir"])
        self.conf = write_config(self.cfg, self.tmp / "config.json")
        self.outside = self.tmp / "outside"
        self.outside.mkdir()
        (self.outside / "secret.gguf").write_text("secret")

    def req(self, **args):
        loaded = args.pop("loaded", [])
        return {"config": str(self.conf), "args": args, "loaded": loaded, "peer": "t"}

    def saved_models(self):
        return json.loads(self.conf.read_text()).get("models", {})


class ModelsAddTests(ModelsBase):
    def test_add_valid_file_writes_config_and_requests_reload(self):
        """目的: models_dir の中の *.gguf は設定ファイルの models に足され、reload_models=True（芯が llama-swap の設定を読み直す）。ctx などは範囲に収める。
        根拠: 2026-12-19 利用者の依頼（遠隔のモデルの管理）。"""
        res = agentops.op_models_add(self.req(alias="mine", file="a.gguf", ctx=999999999, parallel=0))
        self.assertEqual(res["code"], 200, res)
        self.assertIs(res["reload_models"], True)
        m = self.saved_models()["mine"]
        self.assertEqual(m["file"], "a.gguf")
        self.assertEqual(m["ctx"], 1 << 20)
        self.assertEqual(m["parallel"], 1)
        self.assertTrue(any(a["op"] == "models_add" for a in read_jsonl(Path(self.cfg["state_dir"]) / "audit.jsonl")))

    def test_add_refuses_outside_and_wrong_files(self):
        """目的: models_dir の外（絶対パス・../・外へのシンボリックリンク）・*.gguf でないもの・無いファイルは 400 で、設定を書かない。
        根拠: 2026-12-19 利用者の依頼（models_dir の外は触らせない）。"""
        (self.models / "note.txt").write_text("x")
        os.symlink(self.outside / "secret.gguf", self.models / "link.gguf")
        for f in (str(self.outside / "secret.gguf"), "../outside/secret.gguf", "link.gguf", "note.txt", "nothing.gguf", "", "/etc/passwd"):
            res = agentops.op_models_add(self.req(alias="x", file=f))
            self.assertTrue(res["code"] == 400 and res["body"]["error"]["code"] == "bad_file", (f, res))
        self.assertEqual(self.saved_models(), {})

    def test_add_refuses_bad_alias_and_value(self):
        """目的: 名前は英数字と ._- の 64 文字まで（../ やシェルの文字は断る）。数でない ctx は 400。
        根拠: 2026-12-19 利用者の依頼（遠隔の入力は決まった形だけ）。"""
        for alias in ("", "../x", "a b", "a;id", "-x", "x" * 65):
            self.assertEqual(agentops.op_models_add(self.req(alias=alias, file="a.gguf"))["body"]["error"]["code"], "bad_alias", alias)
        res = agentops.op_models_add(self.req(alias="ok", file="a.gguf", ctx="many"))
        self.assertEqual(res["body"]["error"]["code"], "bad_value")


class ModelsRemoveTests(ModelsBase):
    def test_remove_loaded_is_409(self):
        """目的: 読み込み中のモデルは 409（loaded）で消さない（ファイルも設定も残る）。
        根拠: 2026-12-19 利用者の依頼（遠隔のモデルの管理。使っている最中に消さない）。"""
        res = agentops.op_models_remove(self.req(alias="a", delete_file=True, loaded=["a"]))
        self.assertTrue(res["code"] == 409 and res["body"]["error"]["code"] == "loaded")
        self.assertTrue((self.models / "a.gguf").exists())

    def test_remove_unknown_is_404(self):
        """目的: 無いモデルは 404。
        根拠: 2026-12-19 利用者の依頼（遠隔のモデルの管理）。"""
        self.assertEqual(agentops.op_models_remove(self.req(alias="nope"))["code"], 404)

    def test_delete_file_removes_file_inside_models_dir(self):
        """目的: delete_file=true で models_dir の中のファイルを消し、reload_models=True。設定の別名も外す。delete_file=false ならファイルは残す。
        根拠: 2026-12-19 利用者の依頼（遠隔のモデルの管理。ディスクの空きを作る）。"""
        agentops.op_models_add(self.req(alias="mine", file="b.gguf"))
        res = agentops.op_models_remove(self.req(alias="mine"))
        self.assertTrue(res["code"] == 200 and res["body"]["deleted_file"] == "" and (self.models / "b.gguf").exists())
        self.assertNotIn("mine", self.saved_models())
        res = agentops.op_models_remove(self.req(alias="a", delete_file=True))
        self.assertTrue(res["code"] == 200 and res["body"]["deleted_file"] == "a.gguf" and res.get("reload_models") is True)
        self.assertFalse((self.models / "a.gguf").exists())
        self.assertTrue((self.models / "b.gguf").exists())

    def test_delete_file_never_follows_symlinks(self):
        """目的: シンボリックリンクのモデルは（外を指しても中を指しても）delete_file で消さず 400。指す先のファイルも残る。
        根拠: 2026-12-19 利用者の依頼（models_dir の外のファイルは決して消さない）。"""
        os.symlink(self.outside / "secret.gguf", self.models / "out.gguf")
        os.symlink(self.models / "b.gguf", self.models / "in.gguf")
        for alias in ("out", "in"):
            res = agentops.op_models_remove(self.req(alias=alias, delete_file=True))
            self.assertTrue(res["code"] == 400 and res["body"]["error"]["code"] == "outside", (alias, res))
        self.assertTrue((self.outside / "secret.gguf").exists() and (self.models / "b.gguf").exists())
        self.assertTrue((self.models / "out.gguf").is_symlink() and (self.models / "in.gguf").is_symlink())

    def test_configured_alias_pointing_outside_is_not_deleted(self):
        """目的: 設定の models に外のファイルを指す別名が手書きされていても、delete_file で外のファイルを消さない（設定の別名は外せる）。
        根拠: 2026-12-19 利用者の依頼（models_dir の外のファイルは決して消さない）。"""
        raw = json.loads(self.conf.read_text())
        raw["models"] = {"evil": {"file": str(self.outside / "secret.gguf")}}
        self.conf.write_text(json.dumps(raw))
        res = agentops.op_models_remove(self.req(alias="evil", delete_file=True))
        self.assertEqual(res["code"], 400)
        self.assertTrue((self.outside / "secret.gguf").exists())


class ModelsListTests(ModelsBase):
    def list(self, gpu_total):
        gpu = gamedetect.GpuInfo("amd", 0, 0, gpu_total)
        with mock.patch.object(gamedetect, "read_gpu", return_value=gpu):
            res = agentops.op_models_list({"config": str(self.conf), "loaded": ["a"]})
        self.assertEqual(res["code"], 200)
        return {m["id"]: m for m in res["body"]["models"]}, res["body"]

    def test_list_has_size_quant_and_fits_vram(self):
        """目的: 一覧に size_mb・quant（ファイル名の Q4_K_M など）・fits_vram（重み×1.1＋1GB が VRAM に載るか）・loaded・source が出る。
        根拠: 2026-12-19 利用者の依頼（遠隔のモデルの管理。載るかを実機で試す前に見られる）。"""
        small = self.models / "Qwen3-14B-Q4_K_M.gguf"
        small.write_bytes(b"\0" * (3 * 1024 * 1024))
        big = self.models / "Huge-70B-UD-IQ2_XXS.gguf"
        with open(big, "wb") as f:
            f.truncate(20 * 1024 * 1024 * 1024)              # スパース（実際のディスクは使わない）
        items, body = self.list(16384)
        self.assertEqual(items["Qwen3-14B-Q4_K_M"]["size_mb"], 3)
        self.assertEqual(items["Qwen3-14B-Q4_K_M"]["quant"], "Q4_K_M")
        self.assertIs(items["Qwen3-14B-Q4_K_M"]["fits_vram"], True)
        self.assertEqual(items["Huge-70B-UD-IQ2_XXS"]["size_mb"], 20480)
        self.assertEqual(items["Huge-70B-UD-IQ2_XXS"]["quant"], "UD-IQ2_XXS")
        self.assertIs(items["Huge-70B-UD-IQ2_XXS"]["fits_vram"], False)
        self.assertIsNone(items["a"]["quant"])
        self.assertTrue(items["a"]["loaded"] and not items["b"]["loaded"])
        self.assertEqual(items["a"]["source"], "dir")
        self.assertEqual(body["vram_total_mb"], 16384)
        self.assertIn("disk", body)

    def test_fits_vram_unknown_without_gpu(self):
        """目的: GPU の VRAM が分からなければ fits_vram は None（True とも False とも言わない）。
        根拠: 2026-12-19 利用者の依頼（診断・管理の目安は分からないときに断定しない）。"""
        items, body = self.list(None)
        self.assertIsNone(items["a"]["fits_vram"])
        self.assertIsNone(body["vram_total_mb"])

    def test_configured_alias_source_is_config(self):
        """目的: 設定で登録した別名は source=config と出る。
        根拠: 2026-12-19 利用者の依頼（遠隔のモデルの管理）。"""
        agentops.op_models_add(self.req(alias="mine", file="b.gguf", ctx=4096))
        self.cfg = None
        items, _ = self.list(16384)
        self.assertTrue(items["mine"]["source"] == "config" and items["mine"]["ctx"] == 4096)


if __name__ == "__main__":
    unittest.main()
