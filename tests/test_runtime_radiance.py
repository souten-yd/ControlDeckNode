"""モデルごとのランタイム radiance（podman のコンテナ。0.6.0）の試験。偽の podman（呼ばれた引数を記録するだけ）を使い、本物の podman・像・GPU に触れない。

目的: (1) radiance の項目から podman run の引数の並び（shell なし・127.0.0.1 の口だけ・--pull never・--rm --replace・名前固定）と llama-swap の cmd・cmdStop・proxy を作る。
  (2) 値の検査（空白・引用符・$・改行・相対パス・digest の無い像・名前の接頭辞・口の重なり）。(3) 止め方: 停止・明け渡しで名前の podman kill → podman rm -f が必ず呼ばれ、
  前面の podman（llama-swap の子）が死んでいても呼ばれる。起動の前・代理の起動時には前回の残り（代理の印のある cdnode-radiance-*）だけを片付ける。
  (4) 明け渡しの last_yield に podman kill の時間が出る。(5) 部品なし（podman・model_dir・config・像）。(6) /status・/v1/models・/diag・/control/models に runtime と slots。
根拠: 2026-12-20 実機（Steam Deck・RX 9070 XT・rootless podman 6.0.2）で Radiance 2.11.0 が Qwen4-35B-A3B を並列 8 で合計 326.6 tok/s（Strata は並列 1 で 70）。
  実機のセッションの指摘: llama-swap の子（podman の前面のプロセス）を殺すだけではコンテナが残るおそれがある。利用者の依頼（名前で kill・rm -f・起動前と起動時の片付け）。
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import agentops
import nodeagent

from .helpers import AgentCase, make_cfg, write_config

DIGEST = "sha256:" + "ab" * 32
IMAGE = "docker.io/stilldeadcode/radiance@" + DIGEST


def make_podman(tmp: Path) -> tuple[Path, Path]:
    """偽の podman。引数を log へ 1 行ずつ。`ps` は ps.txt の名前を返す。`image exists` は no-image があれば 1。kill は kill-delay 秒かかる（あれば）。"""
    log, ps = tmp / "podman.log", tmp / "ps.txt"
    exe = tmp / "bin" / "podman"
    exe.parent.mkdir(exist_ok=True)
    exe.write_text(f'#!/bin/sh\necho "$*" >> {log}\n'
                   f'case "$1" in\n ps) cat {ps} 2>/dev/null ;;\n'
                   f' image) [ -e {tmp}/no-image ] && exit 1 ;;\n'
                   f' kill) [ -e {tmp}/kill-delay ] && sleep 0.3 ;;\nesac\nexit 0\n')
    exe.chmod(0o755)
    return exe, log


class RadianceBase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.podman, self.log = make_podman(self.tmp)
        self.mdir = self.tmp / "rad-model"
        self.mdir.mkdir()
        self.conf = self.tmp / "conf" / "q4.yaml"
        self.conf.parent.mkdir()
        self.conf.write_text("server:\n  host: 0.0.0.0\n  port: 8100\nmodels:\n  - model: /models/q4.rad\n    max-model-len: 32768\n    max-num-seqs: 8\n")
        self.cfg = make_cfg(self.tmp, radiance={"podman": str(self.podman)})
        nodeagent._IMAGE_OK.clear()

    def entry(self, **over):
        e = {"runtime": "radiance", "image": IMAGE, "model_dir": str(self.mdir), "config": str(self.conf), "port": 8100, "slots": 8}
        e.update(over)
        return e

    def with_model(self, alias="q4", **over):
        self.cfg["models"][alias] = self.entry(**over)
        return alias

    def calls(self) -> list[str]:
        try:
            return self.log.read_text().splitlines()
        except OSError:
            return []


class CmdTests(RadianceBase):
    def test_podman_run_args_and_swap_yaml(self):
        """目的: podman run が配列の引数で組まれる（--pull never・--rm --replace・名前・127.0.0.1 の口だけ・/models:ro・/conf:ro・--config）。
          llama-swap の設定は proxy が固定の口・cmdStop が名前の kill・checkEndpoint /health。0.0.0.0 に出さない。
        根拠: 実機で動いた起動の形（2026-12-20）。利用者の依頼（shell を通さない・取得しない・名前を固定）。"""
        self.with_model()
        spec = nodeagent.radiance_models(self.cfg)["q4"]["spec"]
        cmd = nodeagent.radiance_cmd(self.cfg, spec)
        self.assertEqual(cmd, [str(self.podman), "run", "--pull", "never", "--rm", "--replace", "--name", "cdnode-radiance-q4",
                               "--label", "io.controldeck.node=1", "-p", "127.0.0.1:8100:8100", "--init", "--ulimit", "host",
                               "--device", "/dev/kfd", "--device", "/dev/dri", "-v", f"{self.mdir}:/models:ro", "-v", f"{self.conf.parent}:/conf:ro",
                               IMAGE, "--config", "/conf/q4.yaml"])
        self.assertFalse(any("0.0.0.0" in c for c in cmd))
        y = nodeagent.swap_yaml(self.cfg)
        self.assertIn("      " + " ".join(cmd), y)
        self.assertIn(f"    cmdStop: {self.podman} kill cdnode-radiance-q4", y)
        self.assertIn('    proxy: "http://127.0.0.1:8100"', y)
        self.assertIn("    checkEndpoint: /health", y)
        self.assertIn('"a":', y)             # llama.cpp のモデルは残る

    def test_swap_yaml_concurrency_limit_is_explicit(self):
        """目的: llama-swap の設定の各モデルに concurrencyLimit が入る。radiance は slots×2（8 並列なら 16）、llama.cpp（parallel 2）は下限の 10、
          strata（slots 不明）は 10。concurrency_factor・concurrency_min の設定で変えられ、下限より下げない。
        根拠: 2026-12-20 本番でゲーム PC の代理から 429 が 258 回（TaleForge 並列 8）。llama-swap v284 は未指定だとモデルごとに 10 で、超えた分を 429 にする。"""
        self.with_model()
        y = nodeagent.swap_yaml(self.cfg)
        self.assertIn("concurrencyLimit: 16\n", [b for b in y.split("\n  \"") if b.startswith("q4")][0])
        self.assertIn("concurrencyLimit: 10\n", [b for b in y.split("\n  \"") if b.startswith("a")][0])
        self.assertEqual(y.count("concurrencyLimit:"), len(nodeagent.available_models(self.cfg)))
        self.cfg["swap"]["concurrency_factor"] = 3
        self.assertIn("concurrencyLimit: 24\n", nodeagent.swap_yaml(self.cfg))
        self.cfg["swap"]["concurrency_factor"] = 0
        self.assertNotIn("concurrencyLimit: 0", nodeagent.swap_yaml(self.cfg))   # 下限（10）より下げない

    def test_network_and_name_options(self):
        """目的: name と network（任意）が反映される。根拠: 実機の起動の形は内部の網へつないでいた。"""
        self.with_model(name="cdnode-radiance-x", network="internal-net")
        spec = nodeagent.radiance_models(self.cfg)["q4"]["spec"]
        cmd = nodeagent.radiance_cmd(self.cfg, spec)
        self.assertEqual(cmd[cmd.index("--name") + 1], "cdnode-radiance-x")
        self.assertEqual(cmd[cmd.index("--network") + 1], "internal-net")

    def test_bad_values_are_refused(self):
        """目的: 空白・引用符・$・改行・相対パス・digest の無い像（タグだけ・短い digest）・口の範囲外・接頭辞のない名前・別のコンテナ名を狙う値は項目ごと断り、cmd に出ない。
        根拠: shell を通さなくても値は引数と -v の区切りに入る。利用者の依頼（値の検査）。名前の接頭辞は kill・rm を他のコンテナへ向けさせないため。"""
        bads = [dict(image="docker.io/x/radiance:latest"), dict(image="docker.io/x/radiance@sha256:abc"), dict(image=IMAGE + " --privileged"),
                dict(image=IMAGE.replace("docker.io", "docker.io;x")), dict(image=None),
                dict(model_dir="models"), dict(model_dir=str(self.mdir) + " x"), dict(model_dir=str(self.mdir) + ":/etc"), dict(model_dir='/a"b'),
                dict(model_dir="/a$b"), dict(model_dir="/a\nb"), dict(model_dir="/a/../b"), dict(config="rel.yaml"), dict(config=str(self.conf) + ",x"),
                dict(port=80), dict(port=70000), dict(port="8100"), dict(port=True), dict(port=48000), dict(port=0),
                dict(name="x"), dict(name="cdnode-radiance-a b"), dict(name="cdnode-radiance-$x"), dict(name="--rm"), dict(name=""),
                dict(slots=0), dict(slots="8"), dict(network="a b"), dict(network="--x")]
        for i, over in enumerate(bads):
            self.cfg["models"] = {"bad": self.entry(**over)}
            v = nodeagent.radiance_models(self.cfg)["bad"]
            self.assertIsNone(v["spec"], over)
            self.assertTrue(v["problems"], over)
            self.assertNotIn("bad", nodeagent.available_models(self.cfg))
            self.assertNotIn('"bad"', nodeagent.swap_yaml(self.cfg), over)

    def test_port_clash_between_entries_and_swap(self):
        """目的: 同じ port・同じ name の 2 項目は後の方を断る。代理・llama-swap の口とも重ねない。根拠: 口が重なると別のモデルの kill・接続になる。"""
        self.cfg["models"]["q4"] = self.entry()
        self.cfg["models"]["q5"] = self.entry()
        r = nodeagent.radiance_models(self.cfg)
        self.assertIsNotNone(r["q4"]["spec"])
        self.assertIsNone(r["q5"]["spec"])
        self.cfg["models"]["q5"] = self.entry(port=self.cfg["swap"]["port"])
        self.assertIsNone(nodeagent.radiance_models(self.cfg)["q5"]["spec"])

    def test_ctx_and_yaml_values_are_read_only(self):
        """目的: YAML の max-model-len が ctx に出て、設定の YAML は書き換えない（読むだけ）。根拠: 利用者の依頼（config は読むだけ）。"""
        self.with_model()
        before = self.conf.read_bytes()
        m = nodeagent.available_models(self.cfg)["q4"]
        self.assertEqual((m["runtime"], m["ctx"], m["parallel"]), ("radiance", 32768, 8))
        nodeagent.swap_yaml(self.cfg)
        self.assertEqual(self.conf.read_bytes(), before)


class MissingTests(RadianceBase):
    def test_missing_parts(self):
        """目的: podman・model_dir・config・像（podman image exists）が無いと使えるモデルに入らず、server.missing に radiance:<別名>。
          像は tick の確認（10 秒に 1 回）が更新し、available_models は podman を起こさない。radiance だけなら llama-server は要らない。
        根拠: 利用者の依頼（部品なしの判定）。"""
        self.with_model()
        self.assertIn("q4", nodeagent.available_models(self.cfg))
        (self.tmp / "no-image").write_text("1")
        n = len(self.calls())
        nodeagent.available_models(self.cfg)
        self.assertEqual(len(self.calls()), n)                  # 読むだけ
        nodeagent.refresh_radiance_images(self.cfg)
        self.assertIn(f"image exists {IMAGE}", self.calls())
        self.assertNotIn("q4", nodeagent.available_models(self.cfg))
        self.assertTrue(nodeagent.radiance_models(self.cfg)["q4"]["missing"])
        (self.tmp / "no-image").unlink()
        nodeagent.refresh_radiance_images(self.cfg)
        self.assertIn("q4", nodeagent.available_models(self.cfg))
        self.conf.unlink()
        self.assertNotIn("q4", nodeagent.available_models(self.cfg))
        self.assertEqual(nodeagent.radiance_models(self.cfg)["q4"]["missing"], [str(self.conf)])
        self.conf.write_text("x")
        self.mdir.rmdir()
        self.assertEqual(nodeagent.radiance_models(self.cfg)["q4"]["missing"], [str(self.mdir)])
        self.mdir.mkdir()
        self.cfg["radiance"]["podman"] = str(self.tmp / "no-such-podman")
        self.assertEqual(nodeagent.radiance_models(self.cfg)["q4"]["missing"][0], "podman")

    def test_not_installed_lists_radiance_and_needs_no_llama_server(self):
        """目的: モデルが radiance だけで部品が足りないとき状態 not_installed・missing に radiance:<別名>。radiance だけなら llama-server が無くても要求しない。
        根拠: strata と同じ作り（0.5.0）。"""
        for p in Path(self.cfg["models_dir"]).glob("*.gguf"):
            p.unlink()
        os.unlink(self.cfg["llama"]["binary"])
        self.with_model()
        sup = nodeagent.Supervisor(self.cfg, proc_root=str(self.tmp / "p"), sys_root=str(self.tmp / "s"))
        self.assertEqual(sup.missing_parts(1e6), [])
        self.conf.unlink()
        sup._missing = (-1e9, [])
        self.assertEqual(sup.missing_parts(2e6), ["models", "radiance:q4"])


class StopTests(RadianceBase):
    def make_sup(self, popen_alive=True):
        self.with_model()
        sup = nodeagent.Supervisor(self.cfg, proc_root=str(self.tmp / "p"), sys_root=str(self.tmp / "s"), http_get=lambda path, timeout=2.0: (200, b"{}"))
        sup.http_get_post = lambda path: None
        p = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)" if popen_alive else "pass"], start_new_session=True)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait()))
        if not popen_alive:
            p.wait()
        sup.proc, sup.server_state = p, "running"
        return sup, p

    def test_stop_kills_and_removes_by_name(self):
        """目的: 通常の停止（ttl の外・再起動・終了）でも、名前の podman kill → podman rm -f が必ず呼ばれる（kill が先）。
        根拠: 実機のセッションの指摘（前面のプロセスを殺すだけではコンテナが残るおそれ）。利用者の依頼。"""
        sup, p = self.make_sup()
        sup._stop()
        c = self.calls()
        self.assertIn("kill cdnode-radiance-q4", c)
        self.assertIn("rm -f -t 0 cdnode-radiance-q4", c)
        self.assertLess(c.index("kill cdnode-radiance-q4"), c.index("rm -f -t 0 cdnode-radiance-q4"))
        self.assertIsNotNone(p.poll())

    def test_stop_cleans_even_when_the_foreground_podman_already_died(self):
        """目的: 前面の podman（llama-swap）が先に死んでいても、残ったコンテナを名前で kill・rm -f する。根拠: コンテナが残る事故の本体。"""
        sup, p = self.make_sup(popen_alive=False)
        sup._stop()
        self.assertIn("kill cdnode-radiance-q4", self.calls())
        self.assertIn("rm -f -t 0 cdnode-radiance-q4", self.calls())

    def test_yield_calls_podman_kill_and_reports_its_time(self):
        """目的: 明け渡し（ゲーム開始）は子孫の SIGKILL と並べて podman kill を呼び、last_yield に podman_kill_s が出る。2 秒以内。
          kill が遅い（0.3 秒）偽の podman でも、その時間が記録される。根拠: 利用者の依頼（検出から子の終了まで 1〜2 秒以内・last_yield に kill の時間）。"""
        (self.tmp / "kill-delay").write_text("1")
        sup, p = self.make_sup()
        sup._detect_mono = time.monotonic()
        t0 = time.monotonic()
        sup._yield_child("gaming")
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertIn("kill cdnode-radiance-q4", self.calls())
        self.assertIn("rm -f -t 0 cdnode-radiance-q4", self.calls())
        ly = sup.last_yield
        self.assertEqual(ly["reason"], "gaming")
        self.assertGreaterEqual(ly["podman_kill_s"], 0.3)
        self.assertLess(ly["podman_kill_s"], 2.0)
        self.assertIsNone(sup.proc)

    def test_no_radiance_entries_never_runs_podman(self):
        """目的: radiance の項目が無い設定では、停止・起動・掃除で podman を一切起こさない（常駐の負荷を増やさない）。根拠: 超軽量の決まり。"""
        self.cfg["models"] = {}
        sup = nodeagent.Supervisor(self.cfg, proc_root=str(self.tmp / "p"), sys_root=str(self.tmp / "s"), http_get=lambda path, timeout=2.0: (200, b"{}"))
        sup.http_get_post = lambda path: None
        p = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"], start_new_session=True)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait()))
        sup.proc = p
        sup._stop()
        nodeagent.radiance_sweep(self.cfg)
        self.assertEqual(self.calls(), [])


class SweepTests(RadianceBase):
    def test_sweep_removes_only_our_leftovers(self):
        """目的: 前回の残りの片付けは、代理の印（label）で絞った一覧のうち cdnode-radiance- で始まる名前だけを kill → rm -f する。ほかの名前は触らない。
        根拠: 利用者の依頼（代理が起こしたものだけ）。ほかのコンテナを巻き込まない。"""
        self.with_model()
        (self.tmp / "ps.txt").write_text("cdnode-radiance-old\nsomeone-else\ncdnode-radiance-q4\n")
        nodeagent.radiance_sweep(self.cfg)
        c = self.calls()
        self.assertEqual(c[0], "ps -a --filter label=io.controldeck.node=1 --format {{.Names}}")
        self.assertEqual(c[1:], ["kill cdnode-radiance-old", "rm -f -t 0 cdnode-radiance-old", "kill cdnode-radiance-q4", "rm -f -t 0 cdnode-radiance-q4"])

    def test_start_sweeps_before_launching_llama_swap(self):
        """目的: llama-swap を起こす前（_start）に前回の残りを片付ける。根拠: 同じ名前が残っていると口が塞がる（--replace と二重の守り）。"""
        self.with_model()
        (self.tmp / "ps.txt").write_text("cdnode-radiance-q4\n")
        order = []
        sup = nodeagent.Supervisor(self.cfg, proc_root=str(self.tmp / "p"), sys_root=str(self.tmp / "s"),
                                   popen=lambda cmd, **kw: (order.append(("popen", len(self.calls()))), object())[1])
        sup._start()
        self.assertEqual(order, [("popen", 3)])         # ps・kill・rm のあとに起こした
        self.assertTrue((Path(self.cfg["state_dir"]) / "llama-swap.yaml").exists())

    def test_cmd_run_sweeps_at_agent_start(self):
        """目的: 代理の起動（cmd_run）の最初に radiance_sweep が呼ばれる。根拠: 代理が落ちて残ったコンテナ。"""
        src = Path(nodeagent.__file__).read_text(encoding="utf-8")
        run = src[src.index("def cmd_run"):]
        self.assertLess(run.index("radiance_sweep(cfg)"), run.index("httpd.serve_forever()"))


class ReportTests(RadianceBase):
    def test_status_models_diag_and_control_models_show_runtime_and_slots(self):
        """目的: /status の server.runtimes・model_slots、/v1/models の runtime・slots、/diag の model_runtimes・model_slots、models_list の slots が出る。
          slots は設定の値（max-num-seqs と同じ）。YAML の max-num-seqs・port が設定とずれていれば /diag の warnings に出る。
        根拠: 利用者の依頼（ControlDeck が枠を知れるように）。"""
        self.with_model()
        conf = write_config(self.cfg, self.tmp / "config.json")
        sup = nodeagent.Supervisor(self.cfg, proc_root=str(self.tmp / "p"), sys_root=str(self.tmp / "s"))
        sv = sup.status()["server"]
        self.assertEqual(sv["runtimes"]["q4"], "radiance")
        self.assertEqual(sv["model_slots"]["q4"], 8)
        self.assertEqual(sv["model_slots"]["a"], self.cfg["llama"]["parallel"])
        res = agentops.op_models_list({"config": str(conf), "args": {}, "loaded": [], "peer": "t"})
        it = {m["id"]: m for m in res["body"]["models"]}["q4"]
        self.assertEqual((it["runtime"], it["slots"], it["parallel"], it["ctx"]), ("radiance", 8, 8, 32768))
        self.assertTrue(all(it[k] is None for k in ("size_mb", "quant", "fits_vram", "ngl")))
        self.assertEqual(agentops.warnings_of(self.cfg), [w for w in agentops.warnings_of(self.cfg) if "q4" not in w])
        self.conf.write_text(self.conf.read_text().replace("max-num-seqs: 8", "max-num-seqs: 4").replace("port: 8100", "port: 9000"))
        w = agentops.warnings_of(self.cfg)
        self.assertTrue(any("max-num-seqs=4" in x for x in w), w)
        self.assertTrue(any("port=9000" in x for x in w), w)
        self.cfg["models"]["bad"] = self.entry(image="x:latest", port=8101)
        self.assertTrue(any("bad" in x and "断られ" in x for x in agentops.warnings_of(self.cfg)))
        res = agentops.op_models_remove({"config": str(conf), "args": {"alias": "q4", "delete_file": True}, "loaded": [], "peer": "t"})
        self.assertEqual(res["code"], 400)
        self.assertTrue(self.mdir.exists() and self.conf.exists())


class StatusHttpTests(AgentCase):
    def test_v1_models_shows_slots_for_llama_cpp(self):
        """目的: 既存の llama.cpp の項目にも slots（= parallel）が出る（ControlDeck が runtime を問わず枠を読める）。根拠: 利用者の依頼。"""
        sv = self.sup.status()["server"]
        self.assertEqual(sv["model_slots"]["a"], self.cfg["llama"]["parallel"])


if __name__ == "__main__":
    unittest.main()
