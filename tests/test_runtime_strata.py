"""モデルごとのランタイム（llama.cpp か strata。0.5.0）の試験。

目的: (1) strata の項目から llama-swap の cmd・env・proxy・checkEndpoint を作り、port の引数を足す。値に空白・引用符・改行・$ があれば断る。env は許す名前だけ。
  (2) 部品なしの判定が runtime ごと（exe・args と run_config の JSON の中のパス）。strata だけなら llama-server は要らない。
  (3) 明け渡し（子孫の終了）が strata の子（control の Python → 別のプロセスグループのエンジン）にも効く。
  (4) /status・/models・/diag・/control/models に runtime が出る。
根拠: 2026-12-19 実機（Steam Deck・RX 9070 XT）で同じ Qwen4-35B-A3B が llama.cpp 44.1 tok/s・Strata 63.2 tok/s。実機のセッションが確かめた起動の形は
  control の Python サーバー（serve/server.py --engine strata --config <run config> --host 127.0.0.1 --port <口> --no-api-key --offline）。利用者の依頼（モデルごとにランタイムを選ぶ）。
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import agentops
import nodeagent

from .helpers import AgentCase, make_cfg, write_config

STUBBORN = "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(60)"


class StrataBase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.control = self.tmp / "control"
        (self.control / "python" / "bin").mkdir(parents=True)
        py = self.control / "python" / "bin" / "python3"
        py.write_text("#!/bin/sh\n")
        py.chmod(0o755)
        self.native = self.tmp / "Balanced.gguf"
        self.native.write_text("x")
        self.run_config = self.tmp / "run.json"
        self.run_config.write_text(json.dumps({"native": str(self.native), "env": {"STRATA_X": "1"}, "ctx": 32768, "name": "not/a path"}))
        self.cfg = make_cfg(self.tmp)

    def entry(self, **over):
        e = {"runtime": "strata", "control": str(self.control), "run_config": str(self.run_config)}
        e.update(over)
        return e

    def with_model(self, alias="q4", **over):
        self.cfg["models"][alias] = self.entry(**over)
        return alias


class CmdTests(StrataBase):
    def test_default_control_form_builds_cmd_env_and_proxy(self):
        """目的: control + run_config から cmd（python3 serve/server.py … --host 127.0.0.1 --no-api-key --offline --port ${PORT}）・env PYTHONPATH・proxy・checkEndpoint が出る。
          cwd は env -C で渡す。llama.cpp の項目はそのまま残る。
        根拠: 実機のセッションの確認（2026-12-19。エンジン直でなく control の Python サーバーを起こす。口は --port）。"""
        self.with_model()
        y = nodeagent.swap_yaml(self.cfg)
        self.assertIn('  "q4":', y)
        cmd = [l for l in y.splitlines() if "serve/server.py" in l][0].strip()
        self.assertEqual(cmd, f"/usr/bin/env -C {self.control} {self.control}/python/bin/python3 serve/server.py --engine strata --config {self.run_config} "
                              "--host 127.0.0.1 --no-api-key --offline --port ${PORT}")
        self.assertIn('    proxy: "http://127.0.0.1:${PORT}"', y)
        self.assertIn("    checkEndpoint: /health", y)
        self.assertIn(f'      - "PYTHONPATH={self.control}"', y)
        self.assertIn('"a":', y)             # 既存の llama.cpp のモデル（models_dir の a.gguf）は残る
        self.assertIn("llama-server", y)

    def test_direct_exe_form_args_env_and_port_arg(self):
        """目的: exe・args・env を直に書く形でも組める。port_arg は設定で変えられ（既定 --port）、= で終わる形は値をつなぐ。env は許す名前だけが入る。
        根拠: 利用者の依頼（port の引数の形は実機で確かめて変えられるように）。"""
        exe = self.control / "python" / "bin" / "python3"
        self.cfg["models"]["d"] = {"runtime": "strata", "exe": str(exe), "args": ["--pack", str(self.native), "--max-context", "32768"],
                                   "env": {"STRATA_PREFILL_CPU_SHARE": "auto", "HSA_OVERRIDE_GFX_VERSION": "12.0.1"}}
        y = nodeagent.swap_yaml(self.cfg)
        line = [l for l in y.splitlines() if "--max-context" in l][0].strip()
        self.assertEqual(line, f"{exe} --pack {self.native} --max-context 32768 --port ${{PORT}}")
        self.assertIn('"STRATA_PREFILL_CPU_SHARE=auto"', y)
        self.assertIn('"HSA_OVERRIDE_GFX_VERSION=12.0.1"', y)
        self.assertEqual(nodeagent.available_models(self.cfg)["d"]["ctx"], 32768)
        self.cfg["strata"]["port_arg"] = "--listen-port="
        self.assertIn("--listen-port=${PORT}", nodeagent.swap_yaml(self.cfg))
        self.cfg["models"]["d"]["port_arg"] = "-p"
        self.assertIn(" -p ${PORT}", nodeagent.swap_yaml(self.cfg))

    def test_dangerous_values_are_refused(self):
        """目的: 空白・引用符・バッククォート・改行・$・バックスラッシュのある値、相対の exe、許さない env 名、PATH の書き換え、port_arg の二重指定、
          --host 0.0.0.0 での --no-api-key は、その項目ごと断る（cmd に出ない）。ほかの項目は巻き込まない。
        根拠: 利用者の依頼（引数は shell を通さない・値に空白・引用符・改行があれば断る）。AGENTS.md「任意のシェルの口を作らない」。"""
        exe = str(self.control / "python" / "bin" / "python3")
        bad = {
            "space": {"exe": exe, "args": ["--x", "a b"]},
            "quote": {"exe": exe, "args": ["--x", 'a"b']},
            "squote": {"exe": exe, "args": ["--x", "a'b"]},
            "newline": {"exe": exe, "args": ["--x", "a\nb"]},
            "dollar": {"exe": exe, "args": ["--x", "${PORT}"]},
            "backtick": {"exe": exe, "args": ["--x", "`id`"]},
            "rel_exe": {"exe": "strata-q4-lite", "args": []},
            "env_name": {"exe": exe, "args": [], "env": {"LD_PRELOAD": "/x.so"}},
            "env_path": {"exe": exe, "args": [], "env": {"PATH": "/tmp"}},
            "env_value": {"exe": exe, "args": [], "env": {"STRATA_X": "a b"}},
            "pythonpath": {"exe": exe, "args": [], "env": {"PYTHONPATH": "/elsewhere"}},
            "port_twice": {"exe": exe, "args": ["--port", "1"]},
            "port_eq_twice": {"exe": exe, "args": ["--port=1"]},
            "noapikey_open": {"exe": exe, "args": ["--host", "0.0.0.0", "--no-api-key"]},
            "noapikey_nohost": {"exe": exe, "args": ["--no-api-key"]},
            "cwd_space": {"exe": exe, "args": [], "cwd": "/tmp/a b"},
        }
        for name, e in bad.items():
            self.cfg["models"][name] = {"runtime": "strata", **e}
        self.cfg["models"]["ctl_host"] = self.entry(args=["--host", "0.0.0.0"])
        self.cfg["models"]["ctl_space"] = self.entry(args=["--tag", "a b"])
        self.cfg["models"]["good"] = {"runtime": "strata", "exe": exe, "args": ["--host", "127.0.0.1", "--no-api-key"]}
        st = nodeagent.strata_models(self.cfg)
        for name in list(bad) + ["ctl_host", "ctl_space"]:
            self.assertTrue(st[name]["problems"], name)
        self.assertEqual(st["good"]["problems"], [])
        y = nodeagent.swap_yaml(self.cfg)
        for name in list(bad) + ["ctl_host", "ctl_space"]:
            self.assertNotIn(f'"{name}":', y, name)
        self.assertIn('"good":', y)
        self.assertNotIn("LD_PRELOAD", y)
        self.assertNotIn("a b", y)

    def test_pythonpath_allowed_only_when_equal_to_cwd(self):
        """目的: env PYTHONPATH は値が cwd（control のフォルダ）と同じときだけ許す。
        根拠: 実機のセッションの確認（env PYTHONPATH=<control>）と利用者の依頼（許す名前だけ）。"""
        exe = str(self.control / "python" / "bin" / "python3")
        self.cfg["models"]["ok"] = {"runtime": "strata", "exe": exe, "cwd": str(self.control), "env": {"PYTHONPATH": str(self.control)}}
        self.cfg["models"]["ng"] = {"runtime": "strata", "exe": exe, "cwd": str(self.control), "env": {"PYTHONPATH": "/tmp"}}
        st = nodeagent.strata_models(self.cfg)
        self.assertEqual(st["ok"]["problems"], [])
        self.assertTrue(st["ng"]["problems"])

    def test_unknown_runtime_is_ignored(self):
        """目的: 分からない runtime の項目は起こさない（cmd に出ない）。diag の warnings に出る。
        根拠: 利用者の依頼（runtime は llama.cpp か strata）。"""
        self.cfg["models"]["x"] = {"runtime": "vllm", "file": "a.gguf"}
        self.assertNotIn('"x":', nodeagent.swap_yaml(self.cfg))
        self.assertTrue(any("runtime" in w and "x" in w for w in agentops.warnings_of(self.cfg)))


class MissingPartsTests(StrataBase):
    def test_strata_part_checks(self):
        """目的: exe が無い・args の中の絶対パス（--native など）が無い・run_config が無い・run_config の JSON の中のパスが無いときは使えるモデルに入らず、
          足りない物が出る。揃えば入る。JSON は読むだけで書き換えない。
        根拠: 利用者の依頼（部品なしの判定は runtime ごと。args・run config の中のパスの形の値も確かめる）。"""
        self.with_model("q4", args=["--pack", str(self.tmp / "pack")])
        self.assertNotIn("q4", nodeagent.available_models(self.cfg))
        self.assertEqual(nodeagent.strata_models(self.cfg)["q4"]["missing"], [str(self.tmp / "pack")])
        (self.tmp / "pack").mkdir()
        before = self.run_config.read_bytes()
        self.assertEqual(nodeagent.available_models(self.cfg)["q4"]["runtime"], "strata")
        self.assertEqual(self.run_config.read_bytes(), before)
        self.native.unlink()                                  # JSON の中の native が消えた
        self.assertEqual(nodeagent.strata_models(self.cfg)["q4"]["missing"], [str(self.native)])
        self.native.write_text("x")
        self.run_config.unlink()
        self.assertEqual(nodeagent.strata_models(self.cfg)["q4"]["missing"], [str(self.run_config)])
        self.run_config.write_text("{not json")
        self.assertIn("JSON", nodeagent.strata_models(self.cfg)["q4"]["missing"][0])
        (self.control / "python" / "bin" / "python3").chmod(0o644)
        self.assertIn(str(self.control / "python" / "bin" / "python3"), nodeagent.strata_models(self.cfg)["q4"]["missing"])

    def test_missing_parts_per_runtime(self):
        """目的: strata だけの設定（models_dir に *.gguf が無い）では llama-server が無くても部品なしに数えない。
          strata の部品が足りず他に使えるモデルが無いときは models と strata:<別名> が出る。llama.cpp のモデルがあれば従来どおり llama-server を見る。
        根拠: 利用者の依頼（モデルの存在の確認は runtime ごと）。docs/ISSUES.md #11（部品なしは not_installed）。"""
        for f in (self.tmp / "models").glob("*.gguf"):
            f.unlink()
        os.unlink(self.cfg["llama"]["binary"])
        sup = nodeagent.Supervisor(self.cfg, proc_root=str(self.tmp / "p"), sys_root=str(self.tmp / "s"))
        self.with_model("q4")
        self.assertEqual(sup.missing_parts(1000.0), [])
        self.cfg["models"]["q4"]["run_config"] = str(self.tmp / "nope.json")
        self.assertEqual(sup.missing_parts(2000.0), ["models", "strata:q4"])
        self.cfg["models"] = {}
        self.assertEqual(sup.missing_parts(3000.0), ["llama-server", "models"])
        (self.tmp / "models" / "a.gguf").write_text("x")
        self.assertEqual(sup.missing_parts(4000.0), ["llama-server"])


class OutputKeyTests(StrataBase):
    def test_log_and_output_paths_are_not_required_inputs(self):
        """目的: run_config の log・pid・出力先の項目（書き込み先。初回はまだ無い）は「在るべきファイル」と見ず、ファイルが無くても部品ありと判定する。
          入力ファイル（native など）が無ければ今までどおり部品なし。args の --log-file X も同じ。
        根拠: 0.5.0 の実機（Steam Deck・Strata）で run_config の "log" のパスが無く、初回が not_installed になった（ISSUES #34・2026-12-20）。"""
        self.run_config.write_text(json.dumps({"native": str(self.native), "log": str(self.tmp / "no" / "strata.log"),
                                               "pid_file": str(self.tmp / "no.pid"), "env": {"log_file": str(self.tmp / "no2.log")}}))
        self.with_model("q4", args=["--log-file", str(self.tmp / "no3.log"), "--pid-file=" + str(self.tmp / "no4.pid")])
        self.assertEqual(nodeagent.strata_models(self.cfg)["q4"]["missing"], [])
        self.native.unlink()
        self.assertEqual(nodeagent.strata_models(self.cfg)["q4"]["missing"], [str(self.native)])


class ExposureTests(StrataBase):
    def test_runtime_in_status_models_and_diag(self):
        """目的: /status の server.runtimes・agentops の models_list の runtime・diag の model_runtimes と warnings（断られた項目・部品なし）に runtime が出る。
          strata の size_mb・quant・fits_vram は null。remove は strata のファイルを消さない（delete_file は断る）。
        根拠: 利用者の依頼（/status・/diag・/models に runtime を出す）。"""
        self.with_model("q4", args=["--max-context", "32768"])
        self.cfg["models"]["bad"] = {"runtime": "strata", "exe": "relative", "args": []}
        conf = write_config(self.cfg, self.tmp / "config.json")
        sup = nodeagent.Supervisor(self.cfg, proc_root=str(self.tmp / "p"), sys_root=str(self.tmp / "s"))
        rt = sup.status()["server"]["runtimes"]
        self.assertEqual(rt["q4"], "strata")
        self.assertEqual(rt["a"], "llama.cpp")
        res = agentops.op_models_list({"config": str(conf), "args": {}, "loaded": [], "peer": "t"})
        items = {m["id"]: m for m in res["body"]["models"]}
        self.assertEqual(items["q4"]["runtime"], "strata")
        self.assertEqual(items["q4"]["ctx"], 32768)
        self.assertTrue(all(items["q4"][k] is None for k in ("size_mb", "quant", "fits_vram", "ngl")))
        self.assertEqual(items["a"]["runtime"], "llama.cpp")
        self.assertNotIn("bad", items)
        w = agentops.warnings_of(self.cfg)
        self.assertTrue(any("bad" in x and "断られ" in x for x in w), w)
        res = agentops.op_models_remove({"config": str(conf), "args": {"alias": "q4", "delete_file": True}, "loaded": [], "peer": "t"})
        self.assertEqual(res["code"], 400)
        self.assertTrue((self.control / "python" / "bin" / "python3").exists())


class YieldStrataTests(StrataBase):
    def test_yield_kills_strata_python_and_engine_in_other_group(self):
        """目的: 明け渡しが strata の子にも効く。偽の「control の Python」が SIGTERM を無視し、別のプロセスグループ（同じセッション）にも SIGTERM を無視する偽の
          「エンジン」を産んでいても、子孫をたどって両方が消え、last_yield に残る。starttime の照合（使い回しの pid は撃たない）は llama.cpp と同じ道を通る。
        根拠: 実機のセッションの確認（Python の親とエンジンの子はプロセスグループが別・セッションは同じ）。docs/ISSUES.md #29。"""
        pidfile = self.tmp / "engine.pid"
        code = ("import subprocess,sys,time,os\n"
                "G=" + repr(STUBBORN) + "\n"
                "g=subprocess.Popen([sys.executable,'-c',G],process_group=0)\n"      # 別のプロセスグループ・同じセッション
                "open(" + repr(str(pidfile)) + ",'w').write(str(g.pid))\n"
                + STUBBORN + "\n")
        p = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait()))
        for _ in range(50):
            if pidfile.exists() and pidfile.read_text():
                break
            time.sleep(0.1)
        engine = int(pidfile.read_text())
        self.addCleanup(lambda: os.kill(engine, signal.SIGKILL) if nodeagent.Supervisor._alive(engine) else None)
        self.assertNotEqual(os.getpgid(engine), os.getpgid(p.pid))
        self.assertEqual(os.getsid(engine), os.getsid(p.pid))
        time.sleep(0.3)
        sup = nodeagent.Supervisor(self.cfg, proc_root="/proc", sys_root=str(self.tmp / "s"), http_get=lambda path, timeout=2.0: (200, b"{}"))
        sup.http_get_post = lambda path: None
        sup.proc, sup.server_state = p, "running"
        sup._detect_mono = time.monotonic()
        t0 = time.monotonic()
        sup._yield_child("gaming")
        self.assertLess(time.monotonic() - t0, 3.0)
        time.sleep(0.2)
        self.assertIsNotNone(p.poll())
        self.assertFalse(nodeagent.Supervisor._alive(engine))
        self.assertTrue(sup.last_yield["killed"])
        self.assertEqual(sup.last_yield["reason"], "gaming")


if __name__ == "__main__":
    unittest.main()
