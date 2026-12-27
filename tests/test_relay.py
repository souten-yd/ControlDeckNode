"""中継の終わり方・途中で止めたとき・混み具合・貸し借りの扱い（upstream.mode=controldeck）。応答のバイト列を台本で決めた偽のゲートウェイを 127.0.0.1 に立てる（外へ通信しない）。

目的: (1) 上流へ HTTP/1.1 で話しても、chunked・長さつき・頭だけの応答がそのまま届き、途中で切れた物が「全部届いた」に見えない。
  (2) ゲーム・手動で止めたとき、知らせを足すのは SSE だけで、成果物のバイト列に混ぜない。貸し借りの取り消しは止まっている間も通る。
  (3) 待つ要求や大きい本文がたまっても、推論・/health・/status が使え、メモリの上限に当たらない。
根拠: 2026-12-28 利用者「一通りの機能を柔軟に分散して効率よく実行したい」。AONEXIS は v0.454 から HTTP/1.0 の要求を手元とみなさず、代理の中継が全部 401 になっていた（docs/ISSUES.md #43〜）。
"""
import http.client
import json
import os
import random
import socket
import subprocess
import sys
import threading
import time
import tracemalloc
import unittest
from unittest import mock

import nodeagent

from .helpers import KEY, ServedCase, Upstream, reaper
from .test_contract import EX
from .test_profile_upstream import BASE

HEAD = b"HTTP/1.1 200 OK\r\n"
LEND = EX["lend_0_8_0"]           # 約束の見本
CHUNKED = HEAD + b"Content-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"


def chunk(data: bytes) -> bytes:
    return b"%x\r\n%b\r\n" % (len(data), data)


class Script:
    """決まったバイト列を返す偽のゲートウェイ。plays[道] = バイト列の並び（None は release が立つまで待つ）。/status と /models はいつも答える。"""

    def __init__(self):
        self.plays: dict = {}
        self.seen: list = []
        self.release = threading.Event()
        self.sock = socket.create_server(("127.0.0.1", 0), backlog=300)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                s, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(s,), daemon=True).start()

    def _one(self, s):
        with s, s.makefile("rb") as f:
            line = f.readline().decode().split()
            if not line:
                return
            head = {}
            while (raw := f.readline().strip()):
                k, _, v = raw.decode("latin-1").partition(":")
                head[k.lower()] = v.strip()
            body = f.read(int(head.get("content-length") or 0))
            path = line[1][len(BASE):] if line[1].startswith(BASE) else line[1]
            self.seen.append((line, head, body))
            if path in ("/status", "/models"):
                data = json.dumps({"loaded": ["qwen"], "data": [{"id": "qwen"}]}).encode()
                play = [HEAD + b"Transfer-Encoding: chunked\r\n\r\n", chunk(data[:9]), chunk(data[9:]), b"0\r\n\r\n"]
            else:
                play = self.plays.get(path.partition("?")[0], [HEAD + b"Content-Length: 2\r\n\r\nok"])
            try:
                for part in play:
                    if part is None:
                        self.release.wait(15)
                    else:
                        s.sendall(part)
                        time.sleep(0.02)          # 1 つずつ届くように
            except OSError:
                pass

    def close(self):
        self.release.set()
        self.sock.close()


class RelayCase(ServedCase):
    def setUp(self):
        self.gw = Script()
        self.cfg_over = {"upstream": {"mode": "controldeck", "url": f"http://127.0.0.1:{self.gw.port}{BASE}"}}
        super().setUp()
        self.addCleanup(self.gw.close)
        self.sup.http_get = self.sup._http_get
        self.sup.tick()

    def open(self, method, path, version="HTTP/1.1", body=b"", head="", length=None):
        """要求を送ったソケット。length を渡すと、その長さと言って body の分だけ送る。"""
        s = socket.create_connection(("127.0.0.1", self.port), timeout=20)
        length = len(body) if length is None else length
        s.sendall(f"{method} {path} {version}\r\nHost: x\r\nAuthorization: Bearer {KEY}\r\n{head}Content-Length: {length}\r\n\r\n".encode("latin-1") + body)
        self.addCleanup(s.close)
        return s

    @staticmethod
    def rest(s, already=b""):
        """閉じるまで読んだ (頭, 本文のバイト列そのまま)。"""
        buf = already
        while (b := s.recv(65536)):
            buf += b
        head, _, body = buf.partition(b"\r\n\r\n")
        return head, body

    def raw(self, method, path, **kw):
        return self.rest(self.open(method, path, **kw))

    def wait_for(self, fn, seconds=5):
        end = time.time() + seconds
        while time.time() < end:
            if fn():
                return True
            time.sleep(0.02)
        return False

    def play_game(self):
        reaper(self.proc_root, 20, "1245620")
        self.sup.tick(), self.sup.tick()
        self.assertEqual(self.sup.busy(), (True, "gaming"))


class AnswerTests(RelayCase):
    def test_upstream_is_asked_with_http_1_1_and_closed(self):
        """目的: 健康確認（代理が自分で読む・chunked をほどく）も中継も HTTP/1.1 と Connection: close で頼む。Expect は渡さない（本文はもう受け取ってある）。
        根拠: 2026-12-28 AONEXIS は 1.0 の要求を手元とみなさず 401 を返し、代理は server_down として /v1/* を全部断っていた。"""
        self.assertEqual((self.sup.server_state, self.sup.loaded, self.sup.cd_available), ("running", ("qwen",), ["qwen"]))
        self.raw("POST", "/v1/chat/completions", body=b'{"model":"qwen"}', head="Expect: 100-continue\r\n")
        for line, head, _ in self.gw.seen:
            self.assertEqual((line[2], head["connection"]), ("HTTP/1.1", "close"), line)
        self.assertNotIn("expect", self.gw.seen[-1][1])

    def test_chunked_passes_as_it_is_and_ends_at_the_last_chunk(self):
        """目的: chunked はバイト列のまま通り、最後の塊で終わる（上流が閉じるのを待たない）。頭が細切れでも、途中の知らせ（1xx）が先に来ても同じ。
        根拠: 2026-12-28 1.1 で頼むと応答は chunked になりうる。"""
        body = chunk(b"data: a\n\n") + b"5;x=1\r\nhello\r\n" + b"0\r\nX-Trailer: 1\r\n\r\n"
        self.gw.plays["/chat/completions"] = [b"HTTP/1.1 100 Continue\r\n\r\n", CHUNKED[:20], CHUNKED[20:], body[:4], body[4:], None]
        t = time.time()
        head, got = self.raw("POST", "/v1/chat/completions", body=b"{}")
        self.assertEqual((head + b"\r\n\r\n", got), (CHUNKED, body))
        self.assertLess(time.time() - t, 5)

    def test_cut_answers_do_not_look_complete(self):
        """目的: 上流が途中で切れたとき、chunked は終わりの塊が無いまま・長さつきは足りないまま閉じる（受け取る側が続きから取り直せる）。
        根拠: 2026-12-28 1.0 のときは、流す応答が途中で切れても終わりに見えた。"""
        self.gw.plays["/lend/assets/a/big"] = [HEAD + b"Transfer-Encoding: chunked\r\n\r\n", chunk(b"x" * 100), b"64\r\nyy"]
        self.gw.plays["/lend/assets/a/sized"] = [HEAD + b"Content-Length: 1000\r\n\r\n", b"z" * 10]
        for name in ("big", "sized"):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.request("GET", f"/v1/lend/assets/a/{name}", headers={"Authorization": f"Bearer {KEY}"})
            with self.assertRaises(http.client.IncompleteRead):
                c.getresponse().read()
            c.close()

    def test_http_1_0_client_gets_plain_body(self):
        """目的: 依頼者が HTTP/1.0 なら chunked をほどいて渡し、Transfer-Encoding を付けない。
        根拠: 2026-12-28 1.0 の相手は chunked を読めない（古い中継など）。前の版では 1.0 で頼んでいたので起きなかった。"""
        self.gw.plays["/chat/completions"] = [CHUNKED, chunk(b"data: a\n\n"), chunk(b"data: b\n\n") + b"0\r\n\r\n"]
        head, got = self.raw("POST", "/v1/chat/completions", version="HTTP/1.0", body=b"{}")
        self.assertEqual(got, b"data: a\n\ndata: b\n\n")
        self.assertNotIn(b"transfer-encoding", head.lower())

    def test_head_no_content_and_double_length(self):
        """目的: HEAD と 204 は本文なしで終わる。Content-Length と chunked の両方がある応答は、長さを外して渡す（読み方が分かれるため）。
        根拠: 2026-12-28 1.1 で話すときの終わりの判定の確かめ。"""
        self.gw.plays["/lend/assets/a/h"] = [HEAD + b"Content-Length: 50\r\nTransfer-Encoding: chunked\r\n\r\n"]
        self.gw.plays["/lend/runs/r/received"] = [b"HTTP/1.1 204 No Content\r\n\r\n"]
        head, got = self.raw("HEAD", "/v1/lend/assets/a/h")
        self.assertEqual((head.split(b"\r\n")[0], got), (b"HTTP/1.1 200 OK", b""))
        head, got = self.raw("POST", "/v1/lend/runs/r/received", body=b"{}")
        self.assertEqual((head, got), (b"HTTP/1.1 204 No Content", b""))
        self.gw.plays["/lend/assets/a/h"].append(chunk(b"abc") + b"0\r\n\r\n")
        head, got = self.raw("GET", "/v1/lend/assets/a/h")
        self.assertNotIn(b"content-length", head.lower())
        self.assertEqual(got, chunk(b"abc") + b"0\r\n\r\n")

    def test_silent_or_broken_upstream_is_502(self):
        """目的: 上流が答えずに閉じた・HTTP でない物を返したときは、黙って切らずに 502 を返す。
        根拠: 2026-12-28 ControlDeck の再起動中に待つ要求（25 秒）が切れると、依頼者には理由の無い切断に見えていた。"""
        for play in ([], [b"HTTP/1.1 200 OK\r\nContent-"], [b"SSH-2.0-x\r\n\r\n"], [b"HTTP/1.1 xx\r\n\r\n"]):
            self.gw.plays["/lend/runs/r"] = play
            self.assertEqual(self.req("GET", "/v1/lend/runs/r?wait=25")[0], 502, play)
        self.assertEqual(self.sup.inflight.count(), 0)

    def test_control_characters_in_the_head_are_refused(self):
        """目的: 見出し・道に単独の改行や NUL がある要求は 400 で、上流へ何も送らない。
        根拠: 2026-12-28 1.1 で中継するので、上流が単独の LF を行の終わりと読むと、決まった口（CD_PATHS）の外の要求や手元の印を差し込める。"""
        n = len(self.gw.seen)
        for path, head in (("/v1/lend/runs/r", "X-A: 1\nX-B: 2\r\n"), ("/v1/lend/runs/r?a=\nX-B:2", ""), ("/v1/lend/runs/r", "X-A: 1\0\r\n"), ("/v1/lend/runs/r", "X-A: 1\r2\r\n")):
            self.assertIn(b" 400 ", self.raw("GET", path, head=head)[0].split(b"\r\n")[0])
        self.assertEqual([s for s in self.gw.seen[n:] if "lend" in s[0][1]], [])

    def test_unauthorized_upstream_is_named(self):
        """目的: 上流が 401 を返している間、/status の server.last_error に、代理が手元とみなされていないと出る。
        根拠: 2026-12-28 今回の不具合は、画面には「動いていない」としか出ず、401 だと分からなかった。"""
        self.sup.http_get = lambda path, timeout=2.0: (401, b"{}")
        for _ in range(self.cfg["child"]["health_fail_limit"]):
            self.sup.tick()
        st = self.jreq("GET", "/status")[1]
        self.assertEqual(st["reason"], "server_down")
        self.assertIn("401", st["server"]["last_error"])


class StopTests(RelayCase):
    def test_sse_gets_the_reason_inside_the_framing(self):
        """目的: ゲームが始まったとき、chunked の SSE には node_busy を正しい塊として足して終える（1.0 の依頼者にはほどいた形で）。
        根拠: CONTRACT.md 2 節（ストリームの途中で止めたときは data: … を流して閉じる）。生のまま足すと、chunked の読み手には壊れた応答になる。"""
        self.gw.plays["/chat/completions"] = [CHUNKED, chunk(b"data: a\n\n"), None]
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/v1/chat/completions", body=b"{}", headers={"Authorization": f"Bearer {KEY}"})
        r = c.getresponse()
        self.assertEqual(r.readline(), b"data: a\n")
        old = self.open("POST", "/v1/chat/completions", version="HTTP/1.0", body=b"{}")
        first = old.recv(65536)
        self.play_game()
        last = [ln for ln in r.read().split(b"\n") if ln][-1]
        self.assertEqual(json.loads(last[6:])["error"]["code"], "gaming")
        c.close()
        self.assertIn(b'"gaming"', self.rest(old, first)[1])

    def test_files_are_cut_without_extra_bytes(self):
        """目的: 成果物の受け取り中に止めたとき、届くのは成果物のバイトだけ（知らせを混ぜない）で、足りないまま閉じる。塊の途中で止めた SSE も、壊れた塊を足さない。
        根拠: 2026-12-28 前の版は長さつきの応答にも知らせを足し、受け取る側は続きから取り直した後に SHA-256 が合わず、初めからやり直しになる。"""
        self.gw.plays["/lend/assets/a/x"] = [HEAD + b"Content-Type: application/octet-stream\r\nContent-Length: 5000\r\n\r\n", b"q" * 700, None]
        self.gw.plays["/chat/completions"] = [CHUNKED, chunk(b"data: a\n\n") + b"40\r\nhalf", None]
        a, b = self.open("GET", "/v1/lend/assets/a/x"), self.open("POST", "/v1/chat/completions", body=b"{}")
        self.assertTrue(self.wait_for(lambda: len(self.gw.seen) >= 2 and all(c.started and not c.out for c in self.httpd.conns if c.up)))
        time.sleep(0.3)                      # 台本の残り（中身の途中）が届くまで
        self.play_game()
        got = self.rest(a)[1], self.rest(b)[1]
        self.assertEqual(got, (b"q" * 700, chunk(b"data: a\n\n") + b"40\r\nhalf"))

    def test_waiting_lend_requests_are_let_go_and_only_cancel_passes(self):
        """目的: ゲーム・手動の間、貸し借りの待つ要求はすぐ 503（X-Node-Busy）で離し、新しい物も断るが、取り消し（POST …/cancel）だけは上流へ通す。
        根拠: 決まり「ゲームを待たせない」。controldeck の形では上流を止めないので（#18）、頼んだ側が取り消せないと、貸した仕事がゲームの間も GPU を使い続ける。"""
        self.gw.plays["/lend/runs/r"] = [None]
        waiting = self.open("GET", "/v1/lend/runs/r?after=1&wait=25")
        self.assertTrue(self.wait_for(lambda: self.sup.inflight.count("lend") == 1))
        t = time.time()
        self.play_game()
        head, _ = self.rest(waiting)
        self.assertIn(b"X-Node-Busy: gaming", head)
        self.assertLess(time.time() - t, 2)
        for method, path in (("POST", "/v1/lend/runs"), ("GET", "/v1/lend/runs/r"), ("PUT", "/v1/lend/uploads/u"), ("GET", "/v1/lend/runs/cancel")):
            code, hdr, _ = self.req(method, path)
            self.assertEqual((code, hdr.get("X-Node-Busy")), (503, "gaming"), path)
        for path in ("/v1/lend/runs/r/cancel", "/v1/lend/work/runs/r/cancel"):
            self.assertEqual(self.req("POST", path)[0], 200, path)
        self.sup.game = None
        self.sup.set_manual(True)
        self.gw.plays["/lend/runs/r/cancel"] = [None, HEAD + b"Content-Length: 2\r\n\r\nok"]
        slow = self.open("POST", "/v1/lend/runs/r/cancel")
        self.assertTrue(self.wait_for(lambda: self.sup.inflight.count("cancel") == 1))
        self.proc_root.joinpath("20", "cmdline").write_bytes(b"x\0")
        self.sup.tick()                      # 手動の間は見張りの回ごとに走っている物を切る。取り消しは切らない
        self.gw.release.set()
        self.assertEqual(self.rest(slow)[1], b"ok")


class CrowdTests(RelayCase):
    def test_many_waits_leave_room_for_the_rest(self):
        """目的: 待つ要求が上限（LEND_MAX）までたまったら、次の貸し借りは 503 relay_full（X-Node-Busy なし・Retry-After つき＝待てば通る）。推論・/health・/status・取り消しは使える。
          /status の lend と inflight に数が出て、その間は眠らせる頼みを 409 で断る（長い受け渡しの間に自動で眠らない）。
        根拠: 2026-12-28 依頼（25 秒まで待つ ?wait= が多数あるときの上限・自動の眠りで切れないこと）。"""
        self.gw.plays["/lend/runs/r"] = [None]
        held = [self.open("GET", "/v1/lend/runs/r?wait=25") for _ in range(nodeagent.LEND_MAX)]
        self.assertTrue(self.wait_for(lambda: self.sup.inflight.count("lend") == nodeagent.LEND_MAX, 15))
        code, hdr, data = self.req("GET", "/v1/lend/runs/x")
        full = LEND["relay_full"]
        self.assertEqual((code, json.loads(data), hdr.get("X-Node-Busy"), hdr["Retry-After"]), (full["http"], full["body"], None, full["retry_after"]))
        self.assertEqual(self.req("GET", "/health")[0], 200)
        self.assertEqual(self.req("POST", "/v1/chat/completions", {"model": "qwen"})[0], 200)
        self.assertEqual(self.req("POST", "/v1/lend/runs/x/cancel")[0], 200)
        st = self.jreq("GET", "/status")[1]
        self.assertEqual((st["lend"], st["inflight"]), ({**LEND["status"], "inflight": nodeagent.LEND_MAX}, nodeagent.LEND_MAX))
        code, j = self.jreq("POST", "/control/power", {"action": "suspend"})
        self.assertEqual((code, j["error"]["code"]), (409, "inference_running"))
        self.assertIn(f"貸し借りの通信が {nodeagent.LEND_MAX} 件", j["error"]["message"])
        self.gw.release.set()
        for s in held:
            s.close()
        self.assertTrue(self.wait_for(lambda: self.sup.inflight.count() == 0, 15))

    def test_connections_are_capped(self):
        """目的: 接続が上限（CONNS_MAX）に達したら新しい接続をすぐ閉じ、空けば受ける（fd を使い切って輪が空回りしない）。
        根拠: 2026-12-28 前の版は上限が無く、fd が尽きると accept が失敗し続けて待ち受けの口が読めるままになる。"""
        idle = [socket.create_connection(("127.0.0.1", self.port), timeout=10) for _ in range(nodeagent.CONNS_MAX)]
        self.assertTrue(self.wait_for(lambda: len(self.httpd.conns) == nodeagent.CONNS_MAX))
        extra = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        self.assertEqual(extra.recv(10), b"")
        extra.close()
        for s in idle:
            s.close()
        self.assertTrue(self.wait_for(lambda: not self.httpd.conns))
        self.assertEqual(self.req("GET", "/health")[0], 200)

    def test_body_limits(self):
        """目的: 貸し借りの本文は 8 MiB まで（1 回は 4 MiB の約束）。溜めている本文の合計が BUFFER_MAX を超える依頼は relay_full で断り、小さい本文は通す。
        根拠: 2026-12-28 実測: 63 MiB の会話 1 つで代理が 241 MB を使い、unit の MemoryMax=128M を超えて落ちる。"""
        self.assertEqual(nodeagent.BODY_MAX["/v1/lend/"], LEND["chunk_max_bytes"])
        self.assertIn(b" 413 ", self.rest(self.open("PUT", "/v1/lend/uploads/u", length=LEND["chunk_max_bytes"] + 1))[0])
        code, _, _ = self.req("PUT", "/v1/lend/uploads/u?offset=0", raw=b"\n" * (4 * 1024 * 1024))
        self.assertEqual((code, len(self.gw.seen[-1][2])), (200, 4 * 1024 * 1024))
        self.open("POST", "/v1/chat/completions", length=61 * 1024 * 1024)
        self.assertTrue(self.wait_for(lambda: any(c.state == "body" for c in self.httpd.conns)))
        self.assertIn(b"relay_full", self.rest(self.open("PUT", "/v1/lend/uploads/u", length=4 * 1024 * 1024))[1])
        self.assertEqual(self.req("POST", "/v1/chat/completions", raw=b" " * 200_000)[0], 200)

    def test_body_that_keeps_arriving_is_not_cut(self):
        """目的: 鍵を確かめた相手の本文は、届いている間は 30 秒を過ぎても切らない。止まれば切る。
        根拠: 2026-12-28 期限は接続から 30 秒だけだったので、遅い回線（Tailscale の中継など）の 4 MiB や、画像つきの会話が途中で切れる。"""
        s = self.open("PUT", "/v1/lend/uploads/u", body=b"ab", length=4)
        self.assertTrue(self.wait_for(lambda: any(c.state == "body" for c in self.httpd.conns)))
        c = next(iter(self.httpd.conns))
        c.deadline = time.monotonic() + 1
        s.sendall(b"c")
        self.assertTrue(self.wait_for(lambda: c.deadline > time.monotonic() + 20))
        c.deadline = time.monotonic() - 1
        self.assertEqual(s.recv(10), b"")


class NoLendTests(ServedCase):
    def test_machine_without_controldeck_says_it_cannot_lend(self):
        """目的: 後ろに ControlDeck の無い機械（llama-swap の形）は、貸し借りの口を llama-swap へ流さず 404 lend_unsupported（ControlDeck の約束の形）で断り、/status の lend は null。上流へは今までどおり HTTP/1.0。
        根拠: 2026-12-28 docs/distributed-work.md 3 節（AONEXIS の入っていないゲーム PC は LLM だけを担う）。配り先を選ぶ側は、ノードの全部に 30 秒ごとに聞く。"""
        self.running()
        self.sup.server_state = "running"
        code, j = self.jreq("GET", "/v1/lend/work/machine")
        self.assertEqual((code, j), (LEND["unsupported"]["http"], LEND["unsupported"]["body"]))
        self.assertIsNone(self.jreq("GET", "/status")[1]["lend"])
        lines = []
        real = Upstream.do_GET
        Upstream.do_GET = lambda h: (lines.append(h.requestline), real(h))
        self.addCleanup(setattr, Upstream, "do_GET", real)
        self.assertEqual(self.req("GET", "/v1/other")[0], 200)
        self.assertEqual(lines, ["GET /v1/other HTTP/1.0"])


    def test_children_do_not_get_the_memory_setting(self):
        """目的: 代理のメモリの設定（MALLOC_TRIM_THRESHOLD_）を推論の子（llama-swap と、その先の llama-server）へ渡さない。ほかの環境変数は渡す。
        根拠: 2026-12-28 unit に足した設定（docs/ISSUES.md #44）。glibc の割り当て方が変わるので、推論の速さに影響させない。"""
        self.sup._popen = None
        with mock.patch.dict(os.environ, {"MALLOC_TRIM_THRESHOLD_": "1048576", "NODE_TEST": "1"}):
            p = self.sup.popen([sys.executable, "-c", "import os; print(os.environ.get('MALLOC_TRIM_THRESHOLD_'), os.environ['NODE_TEST'])"], stdout=subprocess.PIPE)
        self.assertEqual(p.communicate(timeout=20)[0].split(), [b"None", b"1"])


class PartsTests(unittest.TestCase):
    def test_chunks_follow_any_split(self):
        """目的: chunked の位置の追い方が、どこで切れて届いても同じ（中身・切れ目・終わり）。形の違う物は ValueError。
        根拠: 2026-12-28 終わりの判定と、止めた知らせを足せる切れ目かの判定に使う。"""
        rng = random.Random(1)
        for _ in range(300):
            parts = [bytes(rng.randrange(256) for _ in range(rng.choice((1, 2, 15, 300)))) for _ in range(rng.randrange(1, 5))]
            raw = b"".join(chunk(p) for p in parts) + b"0\r\n" + rng.choice((b"", b"A: b\r\n")) + b"\r\n"
            c, got, i = nodeagent.Chunks(), b"", 0
            self.assertTrue(c.between())
            while i < len(raw):
                self.assertFalse(c.done)
                n = rng.choice((1, 2, 7, 400))
                got += c.feed(raw[i:i + n])
                i += n
            self.assertEqual((got, c.done, c.between()), (b"".join(parts), True, False))
        for bad in (b"zz\r\n", b"\r\n", b"-5\r\nabc", b"1" * 20000):
            with self.assertRaises(ValueError):
                nodeagent.Chunks().feed(bad)

    def test_body_model_reads_like_json_loads(self):
        """目的: 本文の model の読み方が json.loads と同じ（入れ子・同じ名前が 2 つ・\\ の入った名前・UTF-16・壊れた物）。
        根拠: 2026-12-28 メモリのために json.loads をやめた。cloud: のモデルを断る守り（2 節 local_only）と、切り替えの判定がこれを使う。"""
        rng = random.Random(3)

        def value(depth):
            if depth > 3 or rng.random() < 0.5:
                return rng.choice(["model", "cloud:x", 'a"b\\', "{", "", 1.5, None, True])
            if rng.random() < 0.4:
                return [value(depth + 1) for _ in range(rng.randrange(4))]
            return {rng.choice(["model", "messages", 'q"\\', "あ"]): value(depth + 1) for _ in range(rng.randrange(4))}

        def text(v):
            if isinstance(v, dict):       # 同じ名前を 2 度書くこともある
                items = list(v.items()) + rng.choice([[], [("model", "後")]])
                return "{" + ", ".join(f"{json.dumps(k, ensure_ascii=rng.random() < 0.5)} : {text(x)}" for k, x in items) + "}"
            return "[" + ",".join(map(text, v)) + "]" if isinstance(v, list) else json.dumps(v)

        for _ in range(3000):
            raw = text(value(0)).encode()
            want = json.loads(raw)
            want = want.get("model") if isinstance(want, dict) else None
            self.assertEqual(nodeagent.body_model(bytearray(raw)), want if isinstance(want, str) else None, raw)
        self.assertEqual(nodeagent.body_model(bytearray(b'{"m\\u006fdel":"cloud:x"}')), "cloud:x")
        self.assertEqual(nodeagent.body_model(bytearray('{"model":"cloud:x"}'.encode("utf-16"))), "cloud:x")
        big = bytearray(b'{"messages":[{"content":"' + b"A" * (16 << 20) + b'"}],"model":"z"}')
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        self.assertEqual(nodeagent.body_model(big), "z")
        self.assertLess(tracemalloc.get_traced_memory()[1], 1 << 20)          # 大きい本文を写さない
        for raw in (b"", b"{", b'{"model":"a', b'--b\r\nname="model"\r\n\r\n{"model":"x"}', b"\xff\xfe{"):
            self.assertIsNone(nodeagent.body_model(bytearray(raw)), raw)


if __name__ == "__main__":
    unittest.main()
