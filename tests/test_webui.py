"""手元の Web 画面（webui.py。芯とは別のプロセス・socket 起動・5 分で自己終了）と、その unit・socket・アイコンの試験。
画面の HTTP サーバーは本物（127.0.0.1・空いている口）、芯は ServedCase の本物の AgentServer（ctl.sock で話す）。

目的: (1) Host・Origin・CSRF・他の利用者の検査で、同じ機械のブラウザ・ほかのプロセスから窓を開かれないこと、(2) 外部の CDN を読まない小さな 1 ページ、
  (3) 使われない時間が続いたら自分で終わること（時間は差し替えて試す）、(4) 推論 PC 用の鍵を画面に使わないこと、(5) unit に MemoryMax=64M・口 8794・socket 起動、
  アイコンを入れて消すこと、(6) 画面のプロセスの RSS を測る。
根拠: 2026-12-19 利用者「API サーバーに Web 画面は無いの？ 呼ばれたときだけ起こせば、高機能でもメモリは少ないのでは」。
"""
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import nodeagent
import webui

from .helpers import AGENT_DIR, KEY, free_port, make_fakebin, make_root, script_env
from .test_pair import PairBase

INSTALL = (AGENT_DIR / "install.sh").read_text(encoding="utf-8")


class WebBase(PairBase):
    peer_ok = staticmethod(lambda addr, port, uid: True)

    def setUp(self):
        super().setUp()
        self.ui_port = free_port()
        self.ui = webui.UiServer(None, self.ui_port, self.cfg, peer_ok=self.peer_ok)
        self.ui.timeout = 0.05
        self.stop = threading.Event()

        def loop():
            while not self.stop.is_set():
                self.ui.handle_request()

        self.th = threading.Thread(target=loop, daemon=True)
        self.th.start()

        def cleanup():
            self.stop.set()
            self.th.join(3)
            self.ui.server_close()

        self.addCleanup(cleanup)
        self.csrf = self.ui.csrf

    def web(self, method, path, body=None, host=None, origin="auto", csrf="auto", cookie="auto", headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.ui_port, timeout=5)
        h = {"Host": host if host is not None else f"127.0.0.1:{self.ui_port}"}
        if origin == "auto":
            origin = f"http://127.0.0.1:{self.ui_port}" if method == "POST" else None
        if origin:
            h["Origin"] = origin
        if csrf == "auto":
            csrf = self.csrf
        if csrf:
            h["X-CSRF-Token"] = csrf
        if cookie == "auto":
            cookie = f"cdn_csrf={self.csrf}"
        if cookie:
            h["Cookie"] = cookie
        h.update(headers or {})
        data = json.dumps(body) if body is not None else None
        if data:
            h["Content-Type"] = "application/json"
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        out = r.status, dict(r.getheaders()), raw
        c.close()
        return out

    def wj(self, *a, **kw):
        code, hdr, raw = self.web(*a, **kw)
        return code, json.loads(raw)


class CacheScreenTests(WebBase):
    def test_cache_api_state_settings_and_guards(self):
        """目的: 手元の画面でモデルの保存（状態・設定・固定・取得の依頼）が見られ・変えられる。住所は家の中だけ。書き換えは CSRF が要る。
        根拠: 2026-12-20 依頼 3（住所は手元の Web 画面でも見られ、変えられる）・1（取得の進み具合は API と手元の Web 画面で）。"""
        code, j = self.wj("GET", "/api/cache")
        self.assertEqual(code, 200)
        self.assertEqual(j["items"][0]["origin"], "manual") if j["items"] else None
        self.assertEqual(self.web("POST", "/api/cache/settings", {"max_gb": 3}, csrf=None)[0], 403)
        code, j = self.wj("POST", "/api/cache/settings", {"share_url": "192.168.68.10:8789", "max_gb": 3, "fetch_while_gaming": True})
        self.assertEqual(j["settings"]["share_url"], "http://192.168.68.10:8789")
        self.assertEqual(j["settings"]["max_gb"], 3)
        self.assertIn("error", self.wj("POST", "/api/cache/settings", {"share_url": "http://8.8.8.8"})[1])
        code, j = self.wj("POST", "/api/cache/fetch", {"root": "r", "paths": ["../x.gguf"]})
        self.assertIn("error", j)
        code, j = self.wj("POST", "/api/cache/fetch", {"root": "r", "paths": ["m/x.gguf"]})
        self.assertEqual(j["item"]["root"], "r")
        self.assertEqual(len(self.wj("GET", "/api/cache")[1]["queue"]), 1)


class GuardTests(WebBase):
    def test_page_is_small_japanese_and_has_no_external_resources(self):
        """目的: 1 ページ・日本語・外部の CDN・フォント・スクリプトを読まない。CSP は自分だけ。cookie は SameSite=Strict・HttpOnly で token と同じ値。
        根拠: 2026-12-19 依頼（外部の CDN を使わない。小さく読みやすく）。"""
        code, hdr, raw = self.web("GET", "/")
        page = raw.decode()
        self.assertEqual(code, 200)
        self.assertIn("つなぐ", page)
        self.assertIn("今の状態", page)
        self.assertLess(len(raw), 16 * 1024)
        self.assertIsNone(re.search(r"https?://", page))
        self.assertIsNone(re.search(r"<link|<img|<iframe|\ssrc=|@import|url\(", page))
        self.assertIn("default-src 'none'", hdr["Content-Security-Policy"])
        self.assertIn("connect-src 'self'", hdr["Content-Security-Policy"])
        self.assertIn("SameSite=Strict", hdr["Set-Cookie"])
        self.assertIn("HttpOnly", hdr["Set-Cookie"])
        self.assertIn(f"cdn_csrf={self.csrf}", hdr["Set-Cookie"])
        self.assertIn(self.csrf, page)                                   # ページに token を埋める
        self.assertNotIn("innerHTML", page)                              # 表示は textContent だけ
        self.assertNotIn(KEY, page)

    def test_host_must_be_loopback_with_port(self):
        """目的: Host が 127.0.0.1:<口>・localhost:<口> 以外（別名・口なし・別の口）は 403。
        根拠: 2026-12-19 依頼（DNS rebinding を塞ぐ）。"""
        for host in ("evil.example", f"evil.example:{self.ui_port}", "127.0.0.1", f"127.0.0.1:{self.ui_port + 1}", f"0.0.0.0:{self.ui_port}", ""):
            self.assertEqual(self.web("GET", "/", host=host)[0], 403, host)
            self.assertEqual(self.web("GET", "/api/state", host=host)[0], 403, host)
        self.assertEqual(self.web("GET", "/", host=f"localhost:{self.ui_port}")[0], 200)

    def test_post_needs_origin_and_csrf(self):
        """目的: 書き換え（窓を開く）は Origin（自分の画面）と CSRF の token（ページの値・cookie・header が全部同じ）が揃うときだけ。どれが欠けても 403 で、窓は開かない。
        根拠: 2026-12-19 依頼（Origin の検査と CSRF）。"""
        bad = [dict(origin="http://evil.example"), dict(origin=None), dict(origin="null"), dict(csrf=None), dict(csrf="x" * 32), dict(cookie=None),
               dict(cookie="cdn_csrf=" + "0" * 32), dict(origin=f"http://127.0.0.1:{self.ui_port + 1}")]
        for kw in bad:
            self.assertEqual(self.web("POST", "/api/pair", {"role": "user"}, **kw)[0], 403, kw)
        self.assertFalse(self.httpd.pair.accepting())
        code, j = self.wj("POST", "/api/pair", {"role": "user"})
        self.assertEqual(code, 200)
        self.assertRegex(j["code"], r"^\d{6}$")
        self.assertTrue(self.httpd.pair.accepting())
        self.assertEqual(self.wj("POST", "/api/pair", {"role": "root"})[0], 400)
        self.assertEqual(self.web("POST", "/api/pair", {"role": "user"}, origin=f"http://localhost:{self.ui_port}", host=f"localhost:{self.ui_port}")[0], 200)

    def test_cross_origin_read_is_refused(self):
        """目的: 別の Origin からの状態の読みも 403（CORS の許可は出さない）。
        根拠: 2026-12-19 依頼（同じ機械のほかのページから読ませない）。"""
        self.assertEqual(self.web("GET", "/api/state", origin="http://evil.example")[0], 403)
        code, hdr, _ = self.web("GET", "/api/state")
        self.assertEqual(code, 200)
        self.assertFalse([k for k in hdr if k.lower().startswith("access-control")])

    def test_other_users_connection_is_refused(self):
        """目的: 同じ機械のほかの利用者の接続は 403。/proc/net/tcp の接続の持ち主の uid で判定する。
        根拠: 2026-12-19 依頼（127.0.0.1 の口は同じ機械の誰でも届く。ctl.sock の 0600 を画面が迂回させない）。"""
        self.ui.peer_ok = lambda addr, port: False
        self.assertEqual(self.wj("GET", "/api/state")[1]["error"], "other_user")

    def test_peer_uid_from_proc_net_tcp(self):
        """目的: peer_uid_ok は /proc/net/tcp と tcp6（IPv4 射影）の（相手の ip:port → 画面の 127.0.0.1:口）の行の uid を自分の uid と照らす。
        見つからない・読めない・形が分からないときは断る（fail closed）。
        根拠: 2026-12-19 依頼（他の利用者の接続を断る）・docs/ISSUES.md #30（見つからないときに許していた）。"""
        head = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "tcp"
            f.write_text(head + "   0: 0100007F:C350 0100007F:224A 01 00000000:00000000 00:00000000 00000000  1001        0 5 1 0\n")
            self.assertFalse(webui.peer_uid_ok(("127.0.0.1", 0xC350), 0x224A, 1000, str(f)))
            self.assertTrue(webui.peer_uid_ok(("127.0.0.1", 0xC350), 0x224A, 1001, str(f)))
            # 見つからない（行が無い）・ファイルが無い・相手の形が分からない → 断る
            self.assertFalse(webui.peer_uid_ok(("127.0.0.1", 1), 0x224A, 1000, str(f)))
            self.assertFalse(webui.peer_uid_ok(("127.0.0.1", 1), 1, 1000, str(Path(d) / "none")))
            self.assertFalse(webui.peer_uid_ok(("::1", 0xC350), 0x224A, 1001, str(f)))
            self.assertFalse(webui.peer_uid_ok(("not-an-ip", 1), 1, 1000, str(f)))
            # tcp6（IPv4 射影）にだけ接続がある場合も見つけて uid を照らす
            g = Path(d) / "t6" / "tcp"
            g.parent.mkdir()
            Path(str(g) + "6").write_text(head + "   0: 0000000000000000FFFF00000100007F:C350 0000000000000000FFFF00000100007F:224A 01 00000000:00000000 00:00000000 00000000  1001        0 5 1 0\n")
            self.assertTrue(webui.peer_uid_ok(("127.0.0.1", 0xC350), 0x224A, 1001, str(g)))
            self.assertFalse(webui.peer_uid_ok(("127.0.0.1", 0xC350), 0x224A, 1000, str(g)))

    def test_inference_key_is_not_a_login(self):
        """目的: 推論 PC 用の鍵（Authorization: Bearer）を付けても画面の認可にならない。CSRF の無い書き換えは鍵つきでも 403。
        根拠: 2026-12-19 依頼（推論 PC 用の鍵を画面のログインに流用しない）。"""
        self.assertEqual(self.web("POST", "/api/pair", {"role": "user"}, csrf=None, cookie=None, headers={"Authorization": f"Bearer {KEY}"})[0], 403)
        self.assertFalse(self.httpd.pair.accepting())

    def test_unknown_paths_and_methods(self):
        """目的: 知らない口は 404・PUT などは 405。任意の操作の口は無い。
        根拠: 2026-12-19 依頼（任意のシェルの口を作らない）。"""
        self.assertEqual(self.web("GET", "/exec")[0], 404)
        self.assertEqual(self.web("POST", "/api/exec", {"cmd": "id"})[0], 404)
        self.assertEqual(self.web("PUT", "/api/pair", {})[0], 405)


class FunctionTests(WebBase):
    def test_state_pair_and_client_management_via_ctl(self):
        """目的: 状態（使える・ゲーム・GPU・モデル・再開までの残り・版）と機器の一覧・allow_introductions が /api/state で読め、切る・主にするが ctl 経由で効く。
        根拠: 2026-12-19 依頼（今の状態）と契約の追記（手元の画面で機器を切る・allow_introductions の表示）。"""
        code, j = self.wj("GET", "/api/state")
        st = j["status"]
        self.assertTrue(j["core"] and {"busy", "reason", "game", "gpu", "server", "resume_in_s"} <= set(st) and st["node"]["agent_version"])
        self.assertIs(j["allow_introductions"], True)
        self.assertEqual(j["clients"][0]["role"], "primary")
        self.assertNotIn("key_sha256", json.dumps(j))
        ukey, uid = self.paired_key("user")
        self.assertEqual(self.wj("POST", "/api/revoke", {"id": uid})[1]["ok"], True)
        self.assertEqual(self.jreq("GET", "/status", key=ukey)[0], 401)
        self.assertFalse(self.wj("POST", "/api/revoke", {"id": self.httpd.clients[0]["id"]})[1]["ok"])      # primary は切れない

    def test_core_down_is_reported_not_crashed(self):
        """目的: 芯が動いていないとき、画面は落ちずに core:false・窓を開く要求は core_down を返す。
        根拠: 2026-12-19 依頼（画面が落ちても芯に影響しない・芯が落ちても画面は説明できる）。"""
        self.ui.cfg = {**self.cfg, "ctl_sock": str(self.tmp / "none.sock")}
        self.assertEqual(self.wj("GET", "/api/state")[1], {"core": False})
        self.assertEqual(self.wj("POST", "/api/pair", {"role": "user"})[1]["error"], "core_down")

    def test_ctl_path_rule_matches_core(self):
        """目的: 画面と芯が同じ ctl.sock を指す（設定 ctl_sock → $XDG_RUNTIME_DIR → state_dir/run）。
        根拠: 2026-12-19 依頼（芯とは ctl.sock だけで話す）。規則が 2 か所にあるので一致を試験で守る。"""
        from unittest import mock
        for cfg, xdg in (({"ctl_sock": "/x/c.sock"}, None), ({}, "/run/user/1"), ({"state_dir": "/s"}, None)):
            env = {"XDG_RUNTIME_DIR": xdg} if xdg else {}
            with mock.patch.dict(os.environ, env, clear=False):
                if not xdg:
                    os.environ.pop("XDG_RUNTIME_DIR", None)
                full = {"state_dir": "/s", **cfg}
                self.assertEqual(webui.ctl_path(full), nodeagent.ctl_path(full))


class IdleTests(unittest.TestCase):
    def test_exits_after_idle_and_a_request_extends_it(self):
        """目的: 使われない時間が idle_s 続いたら serve_until_idle が戻る（プロセスが終わる）。要求があれば最後の要求から数え直す。時間は差し替える（本番 300 秒）。
        根拠: 2026-12-19 依頼（5 分使われなければ自分で終わる）。"""
        ui = webui.UiServer(None, free_port(), {}, peer_ok=lambda a, p, u: True)
        ui.timeout = 0.02
        self.addCleanup(ui.server_close)
        now = [0.0]
        calls = [0]
        orig = ui.handle_request

        def hr():
            calls[0] += 1
            now[0] += 100.0            # 1 回の待ちで 100 秒進む模擬の時計
            if calls[0] == 2:
                ui.last_activity = now[0]       # 3 回目までに要求が来た
            orig()

        ui.handle_request = hr
        idle = webui.serve_until_idle(ui, 300.0, clock=lambda: now[0])
        self.assertGreaterEqual(idle, 300.0)
        self.assertEqual(calls[0], 5)          # 要求の後の 3 回（300 秒）で終わる

    def test_process_exits_by_itself_and_rss(self):
        """目的: 本物のプロセス（python3 -I -S webui.py --idle 2）が、使われなければ 2 秒で終了コード 0 で終わる。1 回使った後の RSS を測って示す（目安: RssAnon 30 MB 未満）。
        根拠: 2026-12-19 依頼（5 分で自己終了・MemoryMax=64M に収まる）。"""
        with tempfile.TemporaryDirectory() as d:
            port = free_port()
            conf = Path(d) / "c.json"
            conf.write_text(json.dumps({"ctl_sock": str(Path(d) / "none.sock")}))
            p = subprocess.Popen([sys.executable, "-I", "-S", str(AGENT_DIR / "webui.py"), "--port", str(port), "--config", str(conf), "--idle", "2"],
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            self.addCleanup(lambda: p.poll() is None and p.kill())
            for _ in range(50):
                try:
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                    c.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
                    r = c.getresponse()
                    r.read()
                    break
                except OSError:
                    time.sleep(0.1)
            self.assertEqual(r.status, 200)
            st = {}
            with open(f"/proc/{p.pid}/status") as f:
                for line in f:
                    k, _, v = line.partition(":")
                    if k in ("VmRSS", "RssAnon", "RssFile"):
                        st[k] = int(v.split()[0])
            print(f"\n[webui] VmRSS={st['VmRSS'] / 1024:.1f}MB RssAnon={st['RssAnon'] / 1024:.1f}MB RssFile={st['RssFile'] / 1024:.1f}MB")
            self.assertLess(st["RssAnon"] / 1024, 30)
            self.assertEqual(p.wait(15), 0)


class UnitTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.home = self.tmp / "home"
        self.log = self.tmp / "fake.log"
        self.fakebin = make_fakebin(self.tmp / "fakebin")
        conf = self.home / ".config/controldeck-node/config.json"
        conf.parent.mkdir(parents=True)
        conf.write_text(json.dumps({"api_key_sha256": "x", "tls": "off", "listen_host": "127.0.0.1", "listen_port": 0}))
        self.root = make_root(self.tmp / "src", "0.4.0")
        self.env = script_env(self.home, self.fakebin, self.log, XDG_DATA_HOME=str(self.home / ".local/share"))
        self.ud = self.home / ".config/systemd/user"

    def sh(self, *args):
        return subprocess.run(["bash", str(self.root / "install.sh"), *args], env=self.env, capture_output=True, text=True, timeout=60)

    def test_install_writes_ui_units_and_desktop_and_uninstall_removes(self):
        """目的: install が socket（127.0.0.1:8794）・service（MemoryMax=64M・socket 起動・webui.py --idle 300・芯と別の unit）・デスクトップのアイコン（xdg-open http://127.0.0.1:8794）を置き、
          socket だけを有効にする（service は有効にしない＝開いたときだけ起きる）。uninstall が全部消す。SteamShine の unit には触れない。口は 8794（SteamShine・代理の口と重ならない）。
        根拠: 2026-12-19 依頼（開いたときだけ起きる手元の画面・unit・アイコン）。"""
        r = self.sh("install")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        sock = (self.ud / "controldeck-node-ui.socket").read_text()
        svc = (self.ud / "controldeck-node-ui.service").read_text()
        self.assertIn("ListenStream=127.0.0.1:8794", sock)
        self.assertNotIn("0.0.0.0", sock)
        self.assertIn("MemoryMax=64M", svc)
        self.assertIn("Requires=controldeck-node-ui.socket", svc)
        self.assertRegex(svc, r"ExecStart=/usr/bin/python3 -I -S -c 'import sys; sys\.path\.insert\(0, \"%h/controldeck-node/current\"\); import webui; sys\.exit\(webui\.main\(\)\)' .*--idle 300")
        self.assertNotIn("[Install]", svc)
        self.assertNotIn("controldeck-node.service", svc.replace("controldeck-node-ui", ""))
        desk = (self.home / ".local/share/applications/controldeck-node.desktop").read_text()
        self.assertIn("Exec=xdg-open http://127.0.0.1:8794", desk)
        self.assertIn("Type=Application", desk)
        calls = self.log.read_text().splitlines()
        self.assertIn("systemctl --user enable --now controldeck-node-ui.socket", calls)
        self.assertFalse([c for c in calls if "enable" in c and "controldeck-node-ui.service" in c])
        self.assertFalse([c for c in calls if "steamshine" in c or "gamescope" in c])
        self.assertTrue((self.home / "controldeck-node/current/webui.py").exists())
        for port in (8794,):
            self.assertNotIn(port, nodeagent.steamshine_ports(str(self.tmp / "none")) | {8791, 8792})
        self.assertEqual(self.sh("uninstall").returncode, 0)
        self.assertFalse(list(self.ud.glob("controldeck-node-ui.*")))
        self.assertFalse((self.home / ".local/share/applications/controldeck-node.desktop").exists())

    def test_installed_ui_units_match_template(self):
        """目的: 置かれた unit は install.sh の本文と同じ（手で直した写しにならない）。bash -n が通る。
        根拠: 2026-12-19 依頼（unit・socket の書き出し）。"""
        self.assertEqual(subprocess.run(["bash", "-n", str(self.root / "install.sh")]).returncode, 0)
        self.sh("install")
        for name, delim in (("controldeck-node-ui.socket", "UIUNITEOF"),):
            body = re.search(r"cat > \"\$UNIT_DIR/\$UI_SOCKET\" <<'UIUNITEOF'\n(.*?)\nUIUNITEOF", INSTALL, re.S).group(1)
            self.assertEqual((self.ud / name).read_text().strip(), body.strip())


class PlanGpuLineTests(unittest.TestCase):
    """install.sh plan の GPU の行（0x7550）。入れ子の $(...) が単一引用符の中に入って、文字のまま出ていた。"""

    def run_plan(self, profile, device="0x7550"):
        with tempfile.TemporaryDirectory() as d:
            drm = Path(d) / "card0/device"
            drm.mkdir(parents=True)
            (drm / "vendor").write_text("0x1002\n")
            (drm / "device").write_text(device + "\n")
            env = {**os.environ, "CONTROLDECK_NODE_DRM": d, "HOME": d, "PATH": "/usr/bin:/bin"}
            return subprocess.run(["bash", str(AGENT_DIR / "install.sh"), "plan", "--profile", profile], env=env, capture_output=True, text=True, timeout=30)

    def test_gpu_line_0x7550_prints_cleanly(self):
        """目的: 0x7550 の GPU の行に `$(`・`[ "` の文字が出ない。steamos のときだけ「SteamOS 3.8 以降」が付く。ほかの device には付けない。bash -n も通る。
        根拠: 2026-12-19 実機のセッションの指摘（単一引用符の中の $(...) が展開されず、そのまま出るはず）。"""
        self.assertEqual(subprocess.run(["bash", "-n", str(AGENT_DIR / "install.sh")]).returncode, 0)
        steam = [l for l in self.run_plan("steamos").stdout.splitlines() if l.startswith("GPU:")][0]
        linux = [l for l in self.run_plan("linux").stdout.splitlines() if l.startswith("GPU:")][0]
        other = [l for l in self.run_plan("steamos", "0x1234").stdout.splitlines() if l.startswith("GPU:")][0]
        for line in (steam, linux, other):
            self.assertNotIn("$(", line)
            self.assertNotIn('[ "', line)
            self.assertNotIn("echo", line)
        self.assertIn("RX 9070 XT 相当（RDNA4・gfx1201）。要 カーネル 6.16+/Mesa 25.2+", steam)
        self.assertTrue(steam.endswith(" = SteamOS 3.8 以降"), steam)
        self.assertTrue(linux.endswith("Mesa 25.2+"), linux)
        self.assertEqual(other, "GPU: AMD（device 0x1234）")


if __name__ == "__main__":
    unittest.main()
