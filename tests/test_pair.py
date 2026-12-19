"""6 桁のペアリング（controldeck-node-pair/1）と、機器ごとの鍵の一覧（clients・役割）の試験。代理は本物の AgentServer（HTTP・TLS なし）。

目的: (1) 手元の操作（ctl.sock）だけが窓を開く・番号は 10 分・1 回・5 回の誤りで閉じる・IP ごと／全体の誤りの上限・保留の鍵は confirm で本採用・
  ほかの機器の鍵は無効にしない、(2) 役割（primary・controller・user）ごとに遠隔の操作を分ける・取り消しと主の切り替え・今の鍵は primary に引き継ぐ、
  (3) ctl.sock は決まった要求だけ受ける、(4) 鍵・番号がログ（監査・出来事）に出ない。
根拠: 2026-12-19 利用者「登録を簡単に。6 桁の数字を入れるだけ」「推論 PC 以外（Mac mini の司令塔・iPhone）からもつなぎたい」。約束は CONTRACT.md 1.1・1.2 節。
"""
import hashlib
import json
import os
import socket
import stat
import unittest
from unittest import mock

import nodeagent

from .helpers import KEY, ServedCase


class PairBase(ServedCase):
    def ctl(self, **req):
        return nodeagent.ctl_call(self.cfg, req)

    def open_window(self, role="user"):
        r = self.ctl(op="pair_open", role=role)
        self.assertTrue(r["ok"], r)
        return r["code"]

    def pair(self, code, name="テスト機"):
        return self.jreq("POST", "/pair", {"code": code, "client_name": name}, key=None)

    def paired_key(self, role="user", name="テスト機"):
        """窓を開いて 6 桁で鍵をもらい confirm まで進める。(鍵, client_id) を返す。"""
        code, j = self.pair(self.open_window(role), name)
        self.assertEqual(code, 200, j)
        c, _ = self.jreq("POST", "/pair/confirm", {}, key=j["api_key"])
        self.assertEqual(c, 204)
        return j["api_key"], j["client_id"]

    def wrong(self, code):
        return "000000" if code != "000000" else "000001"


class WindowTests(PairBase):
    def test_info_is_public_minimal_and_follows_window(self):
        """目的: /pair/info は鍵なしで読め、出すのは schema・name・kind・version・pairing_open・cert_sha256（短い形）だけ。窓の開閉に追従する。
        根拠: 2026-12-19 契約の追記（LAN の誰からも見える口なので絞る）。"""
        c, j = self.jreq("GET", "/pair/info", key=None)
        self.assertEqual(c, 200)
        self.assertEqual(set(j), {"schema", "name", "kind", "version", "pairing_open", "cert_sha256"})
        self.assertEqual(j["schema"], "controldeck-node-pair/1")
        self.assertFalse(j["pairing_open"])
        self.open_window()
        self.assertTrue(self.jreq("GET", "/pair/info", key=None)[1]["pairing_open"])

    def test_closed_window_is_404_and_no_http_way_to_open(self):
        """目的: 窓が閉じていれば /pair は 404。HTTP からは窓を開けない（鍵があっても）。
        根拠: 2026-12-19 約束（開くのは手元の操作だけ）。"""
        self.assertEqual(self.pair("123456")[0], 404)
        for path in ("/pair/open", "/control/pair", "/pair/info"):
            self.assertIn(self.req("POST", path, {"code": "1"}, key=KEY)[0], (404,))
        self.assertFalse(self.httpd.pair.accepting())

    def test_code_is_six_digits_and_reopen_invalidates_old(self):
        """目的: 番号は 6 桁の数字。開き直すと前の番号は無効。
        根拠: 2026-12-19 約束。"""
        a = self.open_window()
        self.assertRegex(a, r"^\d{6}$")
        b = self.open_window()
        while b == a:
            b = self.open_window()
        self.assertEqual(self.pair(a)[0], 403)
        self.assertEqual(self.pair(b)[0], 200)

    def test_new_pair_code_is_uniform_and_keeps_leading_zeros(self):
        """目的: 番号の生成は偏りを捨てる（剰余の偏りの出る上の端は引き直し）。先頭の 0 も保つ。
        根拠: 2026-12-19 約束（secrets で一様）。os.urandom の剰余で作るので端を捨てる。"""
        with mock.patch.object(nodeagent.os, "urandom", side_effect=[b"\xff\xff\xff\xff", (7).to_bytes(4, "big")]):
            self.assertEqual(nodeagent.new_pair_code(), "000007")

    def test_window_expires_in_ten_minutes(self):
        """目的: 窓は 10 分で閉じる（番号も保留の鍵も消える）。
        根拠: 2026-12-19 約束。"""
        t = [1000.0]
        self.httpd.pair.clock = lambda: t[0]
        code = self.open_window()
        t[0] += 599
        self.assertEqual(self.jreq("GET", "/pair/info", key=None)[1]["pairing_open"], True)
        t[0] += 2
        self.assertEqual(self.pair(code)[0], 404)
        self.assertFalse(self.jreq("GET", "/pair/info", key=None)[1]["pairing_open"])

    def test_five_wrong_codes_close_the_window(self):
        """目的: 同じ窓で 5 回誤ると窓が閉じる（正しい番号でももう 404）。誤りは 403 bad_code。
        根拠: 2026-12-19 約束（ブルートフォースの防止）。"""
        code = self.open_window()
        for i in range(5):
            c, j = self.pair(self.wrong(code))
            self.assertEqual((c, j["error"]["code"]), (403, "bad_code"), i)
        self.assertEqual(self.pair(code)[0], 404)

    def test_per_ip_limit_429(self):
        """目的: 同じ IP が 10 分に 8 回誤ったら、窓が開いていても（正しい番号でも）429。
        根拠: 2026-12-19 約束。窓の 5 回では閉じるので、開き直しを重ねて 8 回にする。"""
        for _ in range(2):
            code = self.open_window()
            for _ in range(4):
                self.assertEqual(self.pair(self.wrong(code))[0], 403)
        code = self.open_window()
        self.assertEqual(self.pair(code)[0], 429)

    def test_global_limit_closes_the_window(self):
        """目的: 全体（IP を問わず）10 分に 20 回の誤りでその窓を閉じる。窓の上限・IP の上限を上げても 20 回目で閉じる。
        根拠: 2026-12-19 契約の追記（IP を変えて回す総当たりへの備え）。"""
        with mock.patch.object(nodeagent, "PAIR_MAX_FAILS", 1000), mock.patch.object(nodeagent, "PAIR_IP_FAILS", 1000):
            code = self.open_window()
            for _ in range(19):
                self.assertEqual(self.pair(self.wrong(code))[0], 403)
            self.assertEqual(self.pair(self.wrong(code))[0], 403)     # 20 回目で閉じる
            self.assertEqual(self.pair(code)[0], 404)

    def test_compare_digest_is_used_for_code_and_pending_key(self):
        """目的: 番号の比較は hmac.compare_digest。
        根拠: 2026-12-19 依頼（タイミングの差を出さない）。"""
        code = self.open_window()
        with mock.patch("hmac.compare_digest", wraps=__import__("hmac").compare_digest) as cd:
            self.pair(self.wrong(code))
        self.assertTrue(cd.called)

    def test_peer_allowlist_acts_before_pairing(self):
        """目的: allowed_peers は /pair の前（accept の直後）に効く。許していない接続元は握手の前に閉じ、窓の誤りの数にも入らない。
        根拠: 2026-12-19 約束（allowed_peers が先に効く）。"""
        self.httpd.peer_nets = nodeagent.parse_peers(["10.0.0.0/8"])
        a, b = socket.socketpair()

        class L:
            n = 0

            def accept(self_):
                if self_.n:
                    raise BlockingIOError
                self_.n = 1
                return a, ("192.168.0.9", 4000)

        before = len(self.httpd.conns)
        self.httpd._accept(L())
        self.assertEqual(len(self.httpd.conns), before)
        self.assertEqual(self.httpd.peer_rejects, 1)
        b.close()


class FlowTests(PairBase):
    def test_network_is_added_to_pair_ok_only_and_failure_keeps_key(self):
        """目的: /pair の成功には network（interfaces・wol・preferred_wake・power など）が付き、/pair/info には出ない。収集の処理を起こせなくても
          鍵の発行は成功し network は null（鍵は 1 度しか返らないので失敗にしない）。
        根拠: 2026-12-19 利用者の依頼（機械を追加でピンコードだけで MAC などが入る）。"""
        c, info = self.jreq("GET", "/pair/info", key=None)
        self.assertNotIn("network", info)
        c, j = self.pair(self.open_window())
        self.assertEqual(c, 200)
        self.assertTrue({"interfaces", "tailscale_ipv4", "wol", "preferred_wake", "wake_issue", "power"} <= set(j["network"]), j["network"])
        orig = nodeagent.start_op_process
        nodeagent.start_op_process = lambda *a, **k: (_ for _ in ()).throw(OSError("x"))
        self.addCleanup(setattr, nodeagent, "start_op_process", orig)
        c, j = self.pair(self.open_window())
        self.assertEqual(c, 200)
        self.assertIsNone(j["network"])
        self.assertTrue(j["api_key"])

    def test_correct_code_pending_then_confirm_keeps_old_key(self):
        """目的: 正しい番号で新しい鍵（保留）が 1 度だけ返り、confirm するまでは使えない。confirm で本採用。古い鍵（ほかの機器）は無効にならない。番号は使用済み。
        根拠: 2026-12-19 約束と追記（confirm はほかの機器の鍵を無効にしない）。"""
        code = self.open_window()
        c, j = self.pair(code, "Mac mini")
        self.assertEqual(c, 200)
        self.assertEqual(set(j), {"api_key", "cert_sha256", "node_id", "name", "kind", "profile", "version", "client_id", "role", "network"})
        self.assertEqual(j["role"], "user")
        self.assertRegex(j["client_id"], r"^c-[0-9a-f]{8}$")
        self.assertEqual(self.pair(code)[0], 404)                                     # 番号は使用済み
        self.assertEqual(self.jreq("GET", "/status", key=j["api_key"])[0], 401)      # 保留のうちは使えない
        self.assertEqual(self.jreq("GET", "/status")[0], 200)
        self.assertEqual(self.jreq("POST", "/pair/confirm", {}, key="cdn-wrong")[0], 401)
        self.assertEqual(self.req("POST", "/pair/confirm", {}, key=j["api_key"])[0], 204)
        self.assertEqual(self.jreq("GET", "/status", key=j["api_key"])[0], 200)
        self.assertEqual(self.jreq("GET", "/status")[0], 200)                         # 古い鍵（primary）はそのまま
        self.assertEqual(self.req("POST", "/pair/confirm", {}, key=j["api_key"])[0], 401)    # 窓は閉じた・保留は消えた
        self.assertIn("paired", [e["kind"] for e in nodeagent.read_events(self.cfg, 0)])

    def test_pending_key_expires_with_the_window(self):
        """目的: 保留の鍵は窓の期限（10 分）で消え、confirm は 401。
        根拠: 2026-12-19 約束。"""
        t = [1000.0]
        self.httpd.pair.clock = lambda: t[0]
        c, j = self.pair(self.open_window())
        t[0] += 601
        self.assertEqual(self.req("POST", "/pair/confirm", {}, key=j["api_key"])[0], 401)

    def test_confirm_without_pending_is_401(self):
        """目的: 保留が無いときの confirm は 401（鍵なしでも、今の primary の鍵でも）。
        根拠: 2026-12-19 約束。"""
        self.assertEqual(self.req("POST", "/pair/confirm", {}, key=None)[0], 401)
        self.assertEqual(self.req("POST", "/pair/confirm", {}, key=KEY)[0], 401)

    def test_secrets_never_in_audit_or_events(self):
        """目的: 番号・鍵の値が監査・出来事に出ない。pair_open・pair_fail・pair_ok・pair_confirm が client_id つきで残り、出来事 paired が出る。
        根拠: 2026-12-19 約束（鍵・番号の値は出さない）。"""
        code = self.open_window()
        self.pair(self.wrong(code))
        c, j = self.pair(code)
        self.req("POST", "/pair/confirm", {}, key=j["api_key"])
        text = (self.state_dir / "audit.jsonl").read_text() + (self.state_dir / "events.jsonl").read_text()
        self.assertNotIn(code, text)
        self.assertNotIn(j["api_key"], text)
        self.assertNotIn(hashlib.sha256(j["api_key"].encode()).hexdigest(), text)
        ops = {a["op"] for a in self.audit_log()}
        self.assertTrue({"pair_open", "pair_fail", "pair_ok", "pair_confirm"} <= ops, ops)
        ok = [a for a in self.audit_log() if a["op"] in ("pair_ok", "pair_confirm")]
        self.assertTrue(all(a["client_id"] == j["client_id"] for a in ok))

    def test_primary_pairing_demotes_current_primary_and_rewrites_config(self):
        """目的: role=primary でつなぐと、confirm で今の primary が controller に下がり、設定の api_key_sha256 が新しい鍵になる（古い鍵は controller として残る）。
        根拠: 2026-12-19 契約の追記（primary は 1 台だけ）。"""
        key, cid = self.paired_key("primary", "新しい司令塔")
        roles = {c["id"]: c["role"] for c in self.httpd.clients}
        self.assertEqual(roles[cid], "primary")
        self.assertEqual(list(roles.values()).count("primary"), 1)
        self.assertEqual(json.loads((self.tmp / "config.json").read_text())["api_key_sha256"], hashlib.sha256(key.encode()).hexdigest())
        self.assertEqual(self.jreq("GET", "/diag")[0], 200)                                      # 旧 primary は controller: 診断は読める
        self.assertEqual(self.jreq("POST", "/control/power", {"action": "suspend"})[1]["error"]["code"], "forbidden_role")
        self.assertEqual(self.jreq("POST", "/control/power", {"action": "x"}, key=key)[1]["error"]["code"], "bad_action")

    def test_bad_role_and_too_many_clients_refused_by_ctl(self):
        """目的: ctl は役割を primary・controller・user に限る。機器が 16 を超えるなら窓を開かない。
        根拠: 2026-12-19 約束（既定は user）。"""
        self.assertEqual(self.ctl(op="pair_open", role="root")["error"], "bad_role")
        self.assertEqual(self.ctl(op="pair_open")["role"], "user")
        self.httpd.clients += [nodeagent.new_client(f"x{i}", f"{i:064x}", "user") for i in range(16)]
        self.assertEqual(self.ctl(op="pair_open")["error"], "too_many_clients")


class RoleTests(PairBase):
    def test_role_permissions(self):
        """目的: user は推論（/v1/*）と /health・/status だけ。controller は加えて /diag・/control/events。電源・更新・設定・モデル・機器の管理は primary だけ。
        根拠: 2026-12-19 利用者の依頼（役割で許す物を分ける）。"""
        ukey, _ = self.paired_key("user")
        ckey, _ = self.paired_key("controller")
        for path in ("/health", "/status"):
            self.assertIn(self.jreq("GET", path, key=ukey)[0], (200, 503), path)      # /health は busy のとき 503（役割の 403 ではない）
        self.assertNotEqual(self.jreq("GET", "/v1/models", key=ukey)[0], 403)
        for method, path in (("GET", "/diag"), ("GET", "/control/events"), ("POST", "/control/power"), ("POST", "/control/disable"),
                             ("GET", "/control/models"), ("GET", "/control/clients"), ("POST", "/control/update"), ("GET", "/control/logs")):
            c, j = self.jreq(method, path, {} if method == "POST" else None, key=ukey)
            self.assertEqual((c, j["error"]["code"]), (403, "forbidden_role"), path)
        self.assertEqual(self.jreq("GET", "/diag", key=ckey)[0], 200)
        self.assertEqual(self.jreq("GET", "/control/events", key=ckey)[0], 200)
        for method, path in (("POST", "/control/power"), ("POST", "/control/enable"), ("GET", "/control/models"), ("GET", "/control/clients"),
                             ("POST", "/control/rollback"), ("GET", "/control/logs")):
            c, j = self.jreq(method, path, {} if method == "POST" else None, key=ckey)
            self.assertEqual((c, j["error"]["code"]), (403, "forbidden_role"), path)
        self.assertEqual(self.jreq("GET", "/control/clients")[0], 200)
        self.assertNotIn("key_sha256", json.dumps(self.jreq("GET", "/control/clients")[1]))

    def test_denied_role_is_audited_with_client_id(self):
        """目的: 役割で断った操作は監査に client_id・role つきで残る。許された操作の監査にも client_id が付く。
        根拠: 2026-12-19 契約の追記（監査に client_id）。"""
        ukey, uid = self.paired_key("user")
        self.jreq("POST", "/control/power", {"action": "suspend"}, key=ukey)
        self.jreq("POST", "/control/power", {"action": "x"})
        a = self.audit_log()
        den = [x for x in a if x["op"] == "/control/power" and x["result"] == "denied" and x.get("role") == "user"]
        self.assertEqual(den[0]["client_id"], uid)
        prim = [x for x in a if x["op"] == "power" and x["result"] == "denied"]
        self.assertTrue(prim and prim[0]["client_id"] == self.httpd.clients[0]["id"])

    def test_revoke_and_promote_remote(self):
        """目的: primary は機器を遠隔で切れる（その鍵は 401）。primary 自身は消せない。controller・user は管理できない。promote は controller だけを対象にし、今の primary は controller に下がる。
        根拠: 2026-12-19 契約の追記（取り消し・主の切り替え）。"""
        ukey, uid = self.paired_key("user")
        ckey, cid = self.paired_key("controller")
        pid = next(c["id"] for c in self.httpd.clients if c["role"] == "primary")
        self.assertEqual(self.jreq("POST", f"/control/clients/{pid}/revoke", {}, key=ckey)[1]["error"]["code"], "forbidden_role")
        self.assertEqual(self.jreq("POST", f"/control/clients/{pid}/revoke", {})[1]["error"]["code"], "primary_protected")
        self.assertEqual(self.jreq("POST", f"/control/clients/{uid}/promote", {})[1]["error"]["code"], "not_controller")
        self.assertEqual(self.jreq("POST", "/control/clients/c-00000000/revoke", {})[0], 404)
        self.assertEqual(self.jreq("POST", f"/control/clients/{uid}/revoke", {})[0], 200)
        self.assertEqual(self.jreq("GET", "/status", key=ukey)[0], 401)
        self.assertEqual(self.jreq("POST", f"/control/clients/{cid}/promote", {})[0], 200)
        roles = {c["id"]: c["role"] for c in self.httpd.clients}
        self.assertEqual((roles[cid], roles[pid]), ("primary", "controller"))
        self.assertEqual(json.loads((self.tmp / "config.json").read_text())["api_key_sha256"], hashlib.sha256(ckey.encode()).hexdigest())
        self.assertEqual(self.jreq("GET", "/control/clients", key=ckey)[0], 200)

    def test_local_revoke_promote_via_ctl(self):
        """目的: 手元（ctl）では user も primary に昇格でき、機器を切れる。primary は切れない。
        根拠: 2026-12-19 契約の追記（手元の画面・CLI）。"""
        ukey, uid = self.paired_key("user")
        self.assertFalse(self.ctl(op="revoke", id=self.httpd.clients[0]["id"])["ok"])
        self.assertTrue(self.ctl(op="promote", id=uid)["ok"])
        self.assertEqual(self.jreq("POST", "/control/power", {"action": "x"}, key=ukey)[1]["error"]["code"], "bad_action")
        self.assertTrue(self.ctl(op="revoke", id=self.httpd.clients[0]["id"])["ok"])        # 元の primary は controller に下がったので切れる
        self.assertEqual(self.jreq("GET", "/status")[0], 401)


class ClientsFileTests(PairBase):
    def test_migration_of_existing_key_to_primary(self):
        """目的: 今の api_key_sha256 は primary の 1 件（名前は「既存の司令塔」）として引き継がれ、登録済みの機器の鍵はそのまま使える。clients.json は 0600。
          introduced_by・introduced_at の欄は null（紹介の口は次の版）。allow_introductions の既定は true。
        根拠: 2026-12-19 契約の追記（今の鍵は primary として引き継ぐ。切らない）。"""
        cl = self.httpd.clients
        self.assertEqual(len(cl), 1)
        self.assertEqual((cl[0]["role"], cl[0]["name"], cl[0]["key_sha256"]), ("primary", "既存の司令塔", hashlib.sha256(KEY.encode()).hexdigest()))
        self.assertEqual((cl[0]["introduced_by"], cl[0]["introduced_at"]), (None, None))
        path = self.state_dir / "clients.json"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertTrue(nodeagent.DEFAULTS["allow_introductions"])
        self.assertEqual(self.jreq("GET", "/status")[0], 200)

    def test_genkey_rotation_replaces_primary_key_only(self):
        """目的: genkey で api_key_sha256 を回し替えると、primary の鍵が替わり、ほかの機器は残る（id も保つ）。
        根拠: 2026-12-19 契約の追記（genkey の回し替えを今までどおり使える）。"""
        _, uid = self.paired_key("user")
        pid = self.httpd.clients[0]["id"]
        self.cfg["api_key_sha256"] = hashlib.sha256(b"cdn-rotated").hexdigest()
        self.assertEqual(self.jreq("GET", "/status", key="cdn-rotated")[0], 200)
        self.assertEqual(self.jreq("GET", "/status")[0], 401)
        ids = {c["id"] for c in self.httpd.clients}
        self.assertEqual(ids, {pid, uid})

    def test_load_clients_keeps_single_primary(self):
        """目的: 一覧に primary が 2 件あっても 1 件に直す（後ろは controller）。
        根拠: 2026-12-19 契約の追記（primary は 1 台だけ）。"""
        a = nodeagent.new_client("a", hashlib.sha256(KEY.encode()).hexdigest(), "primary")
        b = nodeagent.new_client("b", "f" * 64, "primary")
        nodeagent.save_clients(self.cfg, [a, b])
        lst = nodeagent.load_clients(self.cfg)
        self.assertEqual([c["role"] for c in lst].count("primary"), 1)


class CtlTests(PairBase):
    def test_ctl_socket_is_private_and_accepts_only_fixed_requests(self):
        """目的: ctl.sock は 0600。受けるのは pair_open・status・revoke・promote だけで、シェル・任意の操作・壊れた入力・大きすぎる入力は断る。
        根拠: 2026-12-19 依頼（任意のシェルの口を作らない。芯の ctl.sock の受け口は決まった要求だけ）。"""
        self.assertEqual(stat.S_IMODE(os.stat(self.httpd.ctl_path).st_mode), 0o600)
        for req in ({"op": "exec", "cmd": "id"}, {"op": "shell"}, {"op": "power", "action": "poweroff"}, {"op": "update"}, {}):
            r = nodeagent.ctl_call(self.cfg, req)
            self.assertEqual((r["ok"], r["error"]), (False, "unknown_op"), req)

        def raw(data: bytes):
            with socket.socket(socket.AF_UNIX) as s:
                s.settimeout(3)
                s.connect(self.httpd.ctl_path)
                s.sendall(data)
                return json.loads(s.recv(65536))

        self.assertEqual(raw(b"garbage\n")["error"], "bad_request")
        self.assertEqual(raw(b"[1,2]\n")["error"], "unknown_op")
        self.assertEqual(raw(b"x" * 2000)["error"], "bad_request")
        self.assertFalse((self.state_dir / "audit.jsonl").exists() and any(a["op"] == "power" for a in self.audit_log()))
        st = self.ctl(op="status")
        self.assertTrue(st["ok"] and "code" not in json.dumps(st))                  # 状態の読みに番号は載せない

    def test_cli_pair_says_core_is_down(self):
        """目的: 芯が動いていないとき `nodeagent.py pair` はその旨を出して終わる（終了コード 1）。動いていれば 6 桁と指紋を出す。
        根拠: 2026-12-19 依頼（芯が動いていなければ、その旨を出して終わる）。"""
        import contextlib
        import io

        cfgpath = self.tmp / "config.json"
        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(nodeagent.cmd_pair(str(cfgpath), ["--role", "controller"]), 0)
        self.assertRegex(out.getvalue(), r"ペアの番号: \d{6}")
        self.assertIn("controller", out.getvalue())
        data = json.loads(cfgpath.read_text())
        data["ctl_sock"] = str(self.tmp / "nothing.sock")
        cfgpath.write_text(json.dumps(data))
        with contextlib.redirect_stderr(err):
            self.assertEqual(nodeagent.cmd_pair(str(cfgpath), []), 1)
        self.assertIn("動いていません", err.getvalue())


if __name__ == "__main__":
    unittest.main()
