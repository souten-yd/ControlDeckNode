"""ControlDeck との約束の見本（contract_examples.json。正本は CONTRACT.md）と、代理の本物の応答の鍵の集まりを突き合わせる試験。
/status は芯が、/diag は本物の agentops の子プロセスが答える（HOME は一時・PATH は空のフォルダ）。

目的: 代理が返す /status・/diag に、ControlDeck 側が頼る鍵が揃っていること（片方だけ変えて約束がずれるのを止める）。
根拠: 2026-12-19 利用者の依頼（遠隔の電源・更新・診断…を ControlDeck と代理で別のリポジトリに分けても約束を守る）。
"""
import json
import unittest

import nodeagent

from .helpers import AGENT_DIR, ServedCase, child_env

EX = json.loads((AGENT_DIR / "tests" / "contract_examples.json").read_text(encoding="utf-8"))


class ContractTests(ServedCase):
    def setUp(self):
        super().setUp()
        home = self.tmp / "home"
        home.mkdir()
        empty = self.tmp / "emptybin"
        empty.mkdir()
        child_env(self, home, empty)

    def test_status_keys_cover_example(self):
        """目的: 本物の /status が、見本の status の鍵（入れ子の node・gpu・server・switch_cost も）を全部含み、schema が見本と同じ。ops は見本の範囲内。busy の見本の鍵も含む。
        根拠: 2026-12-19 利用者の依頼（ControlDeck との約束を守る）。"""
        self.running()
        code, st = self.jreq("GET", "/status")
        self.assertEqual(code, 200)
        ex = EX["status"]
        self.assertEqual(st["schema"], EX["schema"])
        self.assertTrue(set(ex) <= set(st), set(ex) - set(st))
        for k in ("node", "gpu", "server", "switch_cost"):
            self.assertTrue(set(ex[k]) <= set(st[k]), (k, set(ex[k]) - set(st[k])))
        self.assertTrue(set(st["ops"]) <= set(ex["ops"]), set(st["ops"]) - set(ex["ops"]))
        self.assertTrue(set(EX["busy_status"]) <= set(st))
        self.assertTrue(set(EX["busy_status"]["game"]) <= {"app_id", "name", "source", "pids"})

    def test_diag_keys_cover_example(self):
        """目的: 本物の /diag（本物の agentops の子プロセス）が diag_keys を全部含み、schema が diag_schema と同じ。
        根拠: 2026-12-19 利用者の依頼（ControlDeck との約束を守る）。"""
        self.running()
        code, j = self.jreq("GET", "/diag")
        self.assertEqual(code, 200, j)
        self.assertEqual(j["schema"], EX["diag_schema"])
        self.assertTrue(set(EX["diag_keys"]) <= set(j), set(EX["diag_keys"]) - set(j))

    def test_events_shape_and_refusal_codes(self):
        """目的: /control/events の本物の応答が見本の形（events・version、各出来事に ts・at・kind・version）。電源を断るときの error.code が見本の refusal_codes の中。
        根拠: 2026-12-19 利用者の依頼（ControlDeck との約束を守る）。"""
        nodeagent.emit(self.cfg, "game_start", app_id="1")
        code, j = self.jreq("GET", "/control/events")
        self.assertTrue(set(EX["events"]) <= set(j))
        for e in j["events"]:
            self.assertTrue({"ts", "at", "kind", "version"} <= set(e))
        code, j = self.jreq("POST", "/control/power", {"action": "x"})
        self.assertIn(j["error"]["code"], EX["refusal_codes"])
        self.assertTrue(set(EX["refusal"]["error"]) <= set(j["error"]))

    def test_pair_and_clients_examples_match_real_shapes(self):
        """目的: 見本の pair_info・pair_ok・clients・role_forbidden・last_yield が、本物の応答の鍵の集まりと同じ（ペアの約束 1.1・1.2 節）。
          見本の窓の上限・役割の一覧が実装の定数と同じ。
        根拠: 2026-12-19 利用者の依頼（約束を CONTRACT.md と見本に写す。ControlDeck の fixture はこれに合わせて足す）。"""

        code = self.ctl_open()
        c, info = self.jreq("GET", "/pair/info", key=None)
        self.assertEqual(set(info), set(EX["pair_info"]))
        c, ok = self.jreq("POST", "/pair", {"code": code, "client_name": "x"}, key=None)
        self.assertEqual(set(ok), set(EX["pair_ok"]))
        self.assertEqual(self.req("POST", "/pair/confirm", {}, key=ok["api_key"])[0], EX["pair_codes"]["confirm"])
        c, lst = self.jreq("GET", "/control/clients")
        self.assertEqual(set(lst), set(EX["clients"]))
        self.assertEqual(set(lst["clients"][0]), set(EX["clients"]["clients"][0]))
        self.assertEqual(self.jreq("POST", "/control/power", {}, key=ok["api_key"])[1]["error"]["code"], "forbidden_role")
        lim = EX["pair_limits"]
        self.assertEqual((lim["window_s"], lim["window_fails"], lim["ip_fails"], lim["all_fails"], lim["code_digits"]),
                         (nodeagent.PAIR_WINDOW_S, nodeagent.PAIR_MAX_FAILS, nodeagent.PAIR_IP_FAILS, nodeagent.PAIR_ALL_FAILS, 6))
        self.assertEqual(tuple(EX["roles"]), nodeagent.ROLES)
        self.assertEqual(EX["role_default"], "user")
        self.assertTrue(set(EX["last_yield"]) >= {"at", "reason", "total_s", "killed"})

    def ctl_open(self):
        return nodeagent.ctl_call(self.cfg, {"op": "pair_open"})["code"]


if __name__ == "__main__":
    unittest.main()
