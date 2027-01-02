"""SteamOS ゲーム用 PC の「ノードの代理」の芯の試験（backend/tests/test_node_agent.py から移した 15 本）。この機械で模擬（/proc・/sys の木・模擬の上流）。

目的: ゲーム中を取り違えない（Steam の画面・ダウンロード・Steam の道具は「ゲーム中」ではない）こと、ゲーム中は
  busy（gaming）にして新しい依頼を 503 で断り、走っている依頼を中断して llama-swap を止めること、終わって resume_delay の後に復帰すること、
  鍵の無い要求を断ること、/status・/health の形（ゲートウェイの班と合わせた契約）、モデルの切り替えの保つ時間と待ち、
  ゲーム中は切り替えないこと。
根拠: 利用者 2026-12-03「steamOS を積んだ推論 PC を API 化。ゲーム中を判断して利用をやめたり、中断してほしい」「モデルの切り替え機能は必要」。
  同じ観点の試験は無い（node-agent は新規）。2026-12-19 に代理を別のリポジトリへ移すため、backend に頼らない unittest へ移した。実機（ゲーム用 PC）には触れない。
"""
import http.client
import json
import shutil
import time
import unittest

import gamedetect
import nodeagent

from .helpers import KEY, AgentCase, ServedCase, Upstream, proc, reaper


class GameDetectTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)

    def test_reaper_means_gaming_and_steam_ui_does_not(self):
        """目的: reaper SteamLaunch だけを「ゲーム中」とし、Steam の画面・ダウンロードは含めない。
        根拠: 利用者 2026-12-03「ゲーム中を判断して利用をやめたり」（Steam を開いただけで止めない）。"""
        root = self.tmp
        proc(root, 10, ["/usr/lib/steam/steam", "-steamdeck"], "steam")
        proc(root, 11, ["steamwebhelper", "--type=renderer"], "steamwebhelper")  # ライブラリ画面・ダウンロード
        self.assertIsNone(gamedetect.detect_game({}, root))
        reaper(root, 20, "1245620")
        g = gamedetect.detect_game({}, root)
        self.assertTrue(g and g.app_id == "1245620" and g.source == "reaper" and g.pids == (20,))

    def test_steam_tools_zombies_and_names(self):
        """目的: Steam の道具（Proton・再頒布物）・ゾンビはゲームでない。名前は appmanifest から。ignore_app_ids で足せる。
        根拠: 利用者 2026-12-03（ゲーム中の取り違えを防ぐ）。"""
        reaper(self.tmp, 1, "1493710")   # Proton Experimental（道具）
        reaper(self.tmp, 2, "228980")    # 再頒布物
        proc(self.tmp, 3, ["reaper", "SteamLaunch", "AppId=555"], "reaper", state="Z")
        self.assertIsNone(gamedetect.detect_game({}, self.tmp))
        self.assertIsNone(gamedetect.detect_game({"ignore_app_ids": []}, self.tmp))
        lib = self.tmp / "lib"
        lib.mkdir()
        (lib / "appmanifest_777.acf").write_text('"AppState"\n{\n\t"appid"\t"777"\n\t"name"\t\t"Test Game"\n}\n')
        reaper(self.tmp, 4, "777")
        g = gamedetect.detect_game({"steam_library_dirs": [str(lib)]}, self.tmp)
        self.assertTrue(g and g.app_id == "777" and g.name == "Test Game")
        self.assertIsNone(gamedetect.detect_game({"ignore_app_ids": ["777"]}, self.tmp))

    def test_extra_patterns_and_fdinfo(self):
        """目的: Steam 以外のランチャー（extra_game_patterns）と GPU の使用（fdinfo。画面の合成の gamescope は除く）でも判断できる。
        根拠: 利用者 2026-12-03（ゲーム中の判断）。"""
        proc(self.tmp, 5, ["/usr/bin/heroic-game", "--x"], "heroic-game")
        self.assertEqual(gamedetect.detect_game({"extra_game_patterns": ["heroic-game"]}, self.tmp).source, "extra_pattern")
        p = self.tmp / "9"
        proc(self.tmp, 9, ["/opt/game"], "game")
        (p / "fdinfo").mkdir()
        (p / "fdinfo" / "7").write_text("drm-driver:\tamdgpu\ndrm-client-id:\t5\ndrm-memory-vram:\t4194304 KiB\n")
        (p / "fdinfo" / "8").write_text("drm-driver:\tamdgpu\ndrm-client-id:\t5\ndrm-memory-vram:\t4194304 KiB\n")  # 複製は 1 回
        proc(self.tmp, 12, ["/usr/bin/gamescope"], "gamescope")
        (self.tmp / "12" / "fdinfo").mkdir()
        (self.tmp / "12" / "fdinfo" / "1").write_text("drm-driver:\tamdgpu\ndrm-client-id:\t6\ndrm-memory-vram:\t9999999 KiB\n")
        off = gamedetect.detect_game({"fdinfo": {"enabled": False}}, self.tmp)
        on = gamedetect.detect_game({"fdinfo": {"enabled": True, "min_vram_mb": 1024}}, self.tmp)
        self.assertIsNone(off)
        self.assertTrue(on and on.app_id == "gpu:game")   # gamescope（合成）は除く

    def test_read_gpu_amd(self):
        """目的: AMD の GPU の使用率・VRAM を /sys から読む。
        根拠: 利用者 2026-12-03（/status の gpu。ゲートウェイの班と合わせた契約）。"""
        dev = self.tmp / "class" / "drm" / "card0" / "device"
        dev.mkdir(parents=True)
        (dev / "vendor").write_text("0x1002\n")
        (dev / "gpu_busy_percent").write_text("37\n")
        (dev / "mem_info_vram_used").write_text(str(2048 * 1024 * 1024))
        (dev / "mem_info_vram_total").write_text(str(16384 * 1024 * 1024))
        self.assertEqual(gamedetect.read_gpu(self.tmp).as_dict(),
                         {"vendor": "amd", "busy_percent": 37, "vram_used_mb": 2048, "vram_total_mb": 16384})

    def test_read_memory(self):
        """目的: 機械の RAM を /proc/meminfo から読む。すぐ空けられる分は、使っている量に入れない。読めない時は 0 でなく空。
        根拠: 利用者 2027-01-02「RAMメモリも表示して」（ホームのゲーム PC に、VRAM だけが出ていた）。"""
        self.assertEqual(gamedetect.read_memory(self.tmp / "none"), {})
        proc = self.tmp / "proc-ram"
        proc.mkdir()
        (proc / "meminfo").write_text("MemTotal:       32768000 kB\nMemFree:          512000 kB\nMemAvailable:   22528000 kB\n")
        self.assertEqual(gamedetect.read_memory(proc), {"memory_used_mb": 10000, "memory_total_mb": 32000})
        for broken in ("MemTotal:       32768000 kB\n", "MemTotal: x kB\n", ""):
            (proc / "meminfo").write_text(broken)
            self.assertEqual(gamedetect.read_memory(proc), {})


class SupervisorFlowTests(AgentCase):
    cfg_over = {"swap": {"ttl": 600}}

    def test_gaming_flow_stop_wait_and_resume(self):
        """目的: ゲーム検出（reaper の印は 1 回で）→ busy → llama-swap を止める → 終了後 resume_delay 待つ → 起こし直し → 読み込み済みで busy 解除。
        根拠: 利用者 2026-12-03「ゲーム中を判断して利用をやめたり、中断してほしい」。"""
        self.running()
        self.assertEqual(self.sup.busy(), (False, None))
        reaper(self.proc_root, 20, "1245620")
        self.sup.tick()
        self.assertEqual(self.sup.busy(), (True, "gaming"))       # 0.4.0: reaper SteamLaunch の印は確かなので 1 回でも外す（弱い印は enter_polls。test_yield）
        self.assertTrue(self.killed)
        self.assertEqual(self.sup.server_state, "stopped")
        st = self.sup.status()
        self.assertTrue(st["busy"] and st["reason"] == "gaming" and st["game"]["app_id"] == "1245620" and st["server"]["loaded"] == [])
        # ゲーム終了 → 120 秒は待つ（その間は起こさない）
        for pid in list(self.proc_root.iterdir()):
            shutil.rmtree(pid)
        n = len(self.started)
        self.clock[0] += 60
        self.sup.tick()
        self.assertEqual(self.sup.busy(), (True, "gaming"))
        self.assertEqual(len(self.started), n)
        self.clock[0] += 61
        self.sup.tick()
        self.assertEqual(len(self.started), n + 1)
        self.assertEqual(self.sup.busy(), (True, "loading"))   # 起こし直し。読み込みが済むまで busy
        self.sup.http_get = lambda path, timeout=2.0: (200, b'{"running": []}')
        self.sup.tick()
        self.assertEqual(self.sup.busy(), (False, None))

    def test_manual_disable_file_and_api(self):
        """目的: 手動の「使わない」が API でもファイル 1 つでも効き、戻すと起こし直す。
        根拠: 利用者 2026-12-03（ゲーム用 PC は使えるときだけノード）。"""
        self.running()
        self.sup.set_manual(True)
        self.assertEqual(self.sup.busy(), (True, "manual"))
        self.assertEqual(self.sup.server_state, "stopped")
        self.sup.set_manual(False)
        self.assertEqual(self.sup.busy()[1], "loading")
        (self.state_dir / "disabled").write_text("1")   # ファイル 1 つでも切り替わる
        self.sup.tick()
        self.assertEqual(self.sup.busy(), (True, "manual"))

    def test_no_switch_during_gaming(self):
        """目的: ゲーム中は別のモデルへ替える判断自体が起きない（busy で全部断る）。
        根拠: 利用者 2026-12-03「モデルの切り替えは必要」だが、ゲーム中は GPU を返す。"""
        self.running(loaded=("a",))
        reaper(self.proc_root, 20, "1")
        self.sup.tick()
        self.sup.tick()
        self.assertEqual(self.sup.busy()[1], "gaming")
        self.assertEqual(self.sup.loaded, ())
        self.clock[0] += 500
        self.assertEqual(self.sup.busy()[1], "gaming")

    def test_switch_hold_time(self):
        """目的: 切り替えた直後の保つ時間（既定 5 分）は別のモデルへ替えず、過ぎれば替えられる。/status に switch_cost。
        根拠: 利用者 2026-12-03「モデルの切り替え機能は必要」（入れ替えの往復で負荷をかけない）。"""
        self.running(loaded=("a",))
        self.assertEqual(self.sup.loaded, ("a",))
        now = self.clock[0]
        self.assertIsNone(self.sup.block_switch("a"))                       # 読み込み済みはそのまま
        self.assertIsNone(self.sup.block_switch(None))
        held = self.sup.block_switch("b")
        self.assertTrue(held and held["loaded"] == ["a"])
        self.assertAlmostEqual(held["hold_until"], self.sup.switched_at + 300)
        self.assertIsNone(self.sup.block_switch("b", now + 301))            # 保つ時間（既定 5 分）を過ぎれば替えられる
        st = self.sup.status()
        self.assertTrue(st["switch_cost"]["hold_seconds"] == 300 and st["switch_cost"]["hold_until"] is not None)
        self.assertTrue(st["server"]["available"] == ["a", "b"] and st["server"]["loaded"] == ["a"])

    def test_swap_yaml_lists_all_models(self):
        """目的: llama-swap の設定に置いてある全モデル・ttl・startPort が出る。
        根拠: 利用者 2026-12-03（切り替えは llama-swap に任せる）。2026-12-19 に ttl 既定 600 に合わせた。"""
        y = nodeagent.swap_yaml(self.cfg)
        self.assertTrue('"a":' in y and '"b":' in y and "${PORT}" in y and "ttl: 600" in y and "startPort: 5800" in y)


class HttpTests(ServedCase):
    def test_requests_without_key_are_refused(self):
        """目的: 鍵の無い・間違った要求は 401（/status・/health・/v1/models・/control/*）で、状態を変えない。
        根拠: 利用者 2026-12-03（ゲーム用 PC を API 化。鍵つき）。"""
        self.running()
        for key in (None, "wrong"):
            for path in ("/status", "/health", "/v1/models"):
                self.assertEqual(self.req("GET", path, key=key)[0], 401)
        self.assertEqual(self.req("POST", "/control/disable", key=None)[0], 401)
        self.assertFalse(self.sup.manual_disabled())

    def test_status_and_health_shape(self):
        """目的: /status・/health・/v1/models の形（ゲートウェイの班と合わせた契約）。
        根拠: 利用者 2026-12-03（司令塔は /health・/status を読む）。"""
        self.running(loaded=("a",))
        code, _, body = self.req("GET", "/status")
        st = json.loads(body)
        self.assertTrue(code == 200 and st["schema"] == "controldeck-node/1")
        self.assertTrue(set(st) >= {"node", "busy", "reason", "since", "resume_at", "game", "manual_disabled", "gpu", "server", "inflight",
                                    "switching", "switch_cost"})
        self.assertEqual(set(st["gpu"]), {"vendor", "busy_percent", "vram_used_mb", "vram_total_mb"})
        self.assertTrue(set(st["server"]) >= {"state", "loaded", "available", "slots"} and st["busy"] is False)
        code, _, body = self.req("GET", "/health")
        self.assertTrue(code == 200 and json.loads(body)["busy"] is False)
        code, _, body = self.req("GET", "/v1/models")
        data = {m["id"]: m for m in json.loads(body)["data"]}
        self.assertTrue(code == 200 and data["a"]["loaded"] is True and data["b"]["loaded"] is False)

    def test_busy_gaming_refuses_new_requests(self):
        """目的: ゲーム中は /health・/v1/models・推論の依頼を 503（X-Node-Busy: gaming）で断り、/status に理由と再開の時刻。
        根拠: 利用者 2026-12-03「ゲーム中を判断して利用をやめたり」。"""
        self.running()
        reaper(self.proc_root, 20, "1245620")
        self.sup.tick()
        self.sup.tick()
        for path in ("/health", "/v1/models"):
            code, hdr, body = self.req("GET", path)
            self.assertTrue(code == 503 and hdr.get("X-Node-Busy") == "gaming")
        code, hdr, body = self.req("POST", "/v1/chat/completions", {"model": "a", "messages": []})
        j = json.loads(body)
        self.assertTrue(code == 503 and j["error"]["code"] == "gaming" and j["status"]["game"]["app_id"] == "1245620")
        st = json.loads(self.req("GET", "/status")[2])
        self.assertTrue(st["busy"] and st["reason"] == "gaming" and st["resume_at"] is not None)

    def test_switch_blocked_within_hold_returns_busy_switching(self):
        """目的: 保つ時間の中の別モデルの依頼は 503 busy_switching（ゲートウェイが別のノードへ回せる）。過ぎれば通す。
        根拠: 利用者 2026-12-03「モデルの切り替え機能は必要」。"""
        self.running(loaded=("a",))
        code, hdr, body = self.req("POST", "/v1/chat/completions", {"model": "b", "messages": []})
        self.assertTrue(code == 503 and hdr.get("X-Node-Busy") == "switching" and json.loads(body)["error"]["code"] == "busy_switching")
        self.clock[0] += 301
        Upstream.release.set()
        code, _, body = self.req("POST", "/v1/chat/completions", {"model": "b", "messages": []})
        self.assertEqual(code, 200)   # 保つ時間の後は切り替えを通す（llama-swap が読み込み直す）

    def test_running_stream_is_aborted_when_game_starts(self):
        """目的: 走っている SSE の依頼は、ゲームが始まったら node_busy/gaming を流して切られ、上流の長い待ちを待たない。
        根拠: 利用者 2026-12-03「ゲーム中を判断して…中断してほしい」。"""
        self.running()
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/v1/chat/completions", body=json.dumps({"model": "a", "stream": True}), headers={"Authorization": f"Bearer {KEY}"})
        r = c.getresponse()
        self.assertTrue(r.status == 200 and b"first" in r.read1(100))
        self.assertEqual(self.sup.inflight.count(), 1)
        reaper(self.proc_root, 20, "1245620")
        t0 = time.time()
        self.sup.tick()
        self.sup.tick()                                         # ゲーム検出 → 中断 → 止める
        rest = r.read()                                         # 閉じられる（10 秒の上流の待ちを待たない）
        self.assertLess(time.time() - t0, 5)
        self.assertTrue(b"node_busy" in rest and b"gaming" in rest and b"late" not in rest)
        self.assertEqual(self.sup.server_state, "stopped")
        self.assertTrue(self.killed)
        for _ in range(50):
            if self.sup.inflight.count() == 0:
                break
            time.sleep(0.05)
        self.assertEqual(self.sup.inflight.count(), 0)


class ConfigTests(unittest.TestCase):
    def test_plain_http_only_on_loopback_or_tunnel(self):
        """目的: TLS なしで聞けるのは loopback か trusted_tunnel のときだけ。鍵が無い設定は断る。
        根拠: 利用者 2026-12-03（外へ出る口は鍵つき・TLS）。"""
        import copy
        base = nodeagent.deep_merge(copy.deepcopy(nodeagent.DEFAULTS), {"api_key_sha256": "x", "tls": "off", "listen_host": "0.0.0.0"})
        self.assertTrue(any("TLS" in p for p in nodeagent.validate_config(base)))
        self.assertFalse(any("TLS" in p for p in nodeagent.validate_config({**base, "trusted_tunnel": True})))
        self.assertFalse(any("TLS" in p for p in nodeagent.validate_config({**base, "listen_host": "127.0.0.1"})))
        self.assertTrue(any("鍵" in p for p in nodeagent.validate_config({**base, "api_key_sha256": ""})))


if __name__ == "__main__":
    unittest.main()
