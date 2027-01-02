# ControlDeck とノードの代理（node-agent）の約束

この文書が約束の正本。ControlDeck 側（`backend/app/models_mgmt/nodes.py`・`node_ops.py`・`node_board.py`）と代理（`nodeagent.py`・`agentops.py`・`guard.sh`・`install.sh`）は、ここに書いた形だけで話す。
形を変えるときは、この文書・見本（`tests/contract_examples.json`、ControlDeck 側の写しは `backend/tests/fixtures/node_agent_contract.json`）・両側の試験を同じ PR で直す。
見本の 2 つの写しは同じ中身に保つ（同じリポジトリにある間は ControlDeck の `test_node_contract_examples_match_agent_copy` が突き合わせる）。

根拠: 2026-12-03 利用者「steamOS を積んだ推論 PC を API 化」、2026-12-19 利用者「メインサーバーと事前に接続済みの場合は、WOL や、電源操作、terminal からの API サーバアプリの開発や更新などの自動化や、メインサーバーからの操作もできるようにして」「異常状態を上位サーバーへ通知する」「診断機能を備える」。

## 0. 機械の形（profile）と上流（upstream）
- `profile`（代理の設定。`/status` の `node.profile`）: `steamos`（ゲーム用 PC。既定）か `linux`（Ubuntu・Debian・Fedora などの推論 PC）。install.sh は /etc/os-release の ID が `steamos` なら steamos、それ以外は linux を新しい設定へ書く（設定で上書きできる）。
  linux は既定でゲームの検出（`game.enabled`）と SteamShine の検出（`steamshine.enabled`）が切（設定で入にできる）。切のとき busy の `gaming`・`streaming` は起きない。
- `kind`（`/status` の `node.kind`。自由な文字列で ControlDeck は表示と判断の材料にする）: `steamos-vulkan`・`steamos-rocm`・`linux-rocm`（/opt/rocm のある AMD）・`linux-vulkan`・`linux-cuda`。
- `upstream.mode`（`/status` の `upstream.mode`・`upstream.healthy`）: `llama-swap`（既定。代理が llama-swap と llama-server を起こす）か `controldeck`。
  `controldeck` は代理が子を起こさず、`/v1/*` の決まった口（`/v1/models`・`/v1/models/{m}/load`・`/v1/status`・`/v1/embeddings`・`/v1/rerank`・`/v1/audio/transcriptions`・`/v1/audio/speech`・`/v1/node`・`/v1/chat/completions`・`/v1/lend/*`）だけを
  同じ機械の ControlDeck のゲートウェイ（`upstream.url`。既定 `http://127.0.0.1:8765/api/v1/llm/v1`。loopback の http だけ）へそのまま中継する（SSE も流す）。
  上流の鍵は持たない。ゲートウェイは loopback でも `X-Requested-With: ControlDeck` が無ければ鍵を求める（ControlDeck の security/localhost.py）ので、代理が自分で付ける。依頼者の `Authorization` は上流へ渡さない。知らない口は 404。
  **手元の LLM だけ**: 中継する依頼には全部 `X-Control-Deck-Confidential: 1` を付ける（依頼者が送った同名の見出しは捨てる）。ゲートウェイはこの印があると `cloud:` と RunPod へ出さず、手元のノードだけで処理する。
  さらに `/v1/models` は代理が `cloud:` を外した一覧を返し、`model` が `cloud:` で始まる依頼は上流へ送らずに 403 `{"error":{"type":"refused","code":"local_only"}}` で断る（このノードを手元の LLM として登録した司令塔の守る資料をクラウドへ出さない）。
  `/v1/lend/*` は Add-on の貸し借り（ControlDeck の `docs/addon-lending.md`）。GET・POST・PUT と、`Range`・`X-Control-Deck-Lend` などの見出し・問い合わせの文字列をそのまま渡し、中身は見ない。誰に何を貸すかは ControlDeck が確かめる。
  **上流とは HTTP/1.1 と `Connection: close` で話す**（0.8.0〜。ControlDeck は HTTP/1.0 の要求を手元とみなさず、鍵を求めて 401 を返す）。応答はバイト列のまま渡すので、流す応答は chunked で届く
  （依頼者が HTTP/1.0 のときだけ、ほどいて渡す）。途中で切れた応答は、終わりの塊が無いか長さが足りないまま閉じるので、受け取る側に分かる。上流が答えずに閉じたら 502（`type` は `bad_gateway`）。llama-swap へは今までどおり HTTP/1.0。
  `upstream.healthy` はゲートウェイの `/v1/status` が読めるか（読めない回数が限度を超えると busy `server_down`）。`server.loaded` はそこの `loaded`、`server.available` は `/v1/models` から `cloud:` を外した物。
  ゲーム・配信・電源・手動で busy になっても上流（ControlDeck のランタイム）は止めない（新しい依頼を断り、走っている依頼を切るだけ）。
  例外は貸し借りの取り消し（`POST /v1/lend/…/cancel`）で、`gaming`・`streaming`・`manual` の間も上流へ通す（0.8.0〜。止めるための依頼で、通さないと、貸した仕事がゲームの間も GPU を使い続ける）。

### 0.1 中継の上限（0.8.0〜）
| 物 | 上限 | 超えたとき |
|---|---|---|
| `/v1/lend/*` の同時の中継（待つ要求 `?wait=` も 1 本と数える。取り消しは数えない） | 128 | 503 `relay_full` |
| `/v1/lend/*` の 1 回の本文 | 8 MiB（ControlDeck は 4 MiB ずつ送る） | 413 |
| `/v1/*` のほかの 1 回の本文 | 64 MiB | 413 |
| 溜めている本文の合計（256 KiB までの本文は、合計を問わず受ける） | 64 MiB | 503 `relay_full` |
| 同時の接続（全部の口） | 256 | すぐ閉じる |

- `relay_full` は `{"error":{"message","type":"busy","code":"relay_full"}}` と `Retry-After: 2`。**使えない状態ではないので `X-Node-Busy` は付けない**（少し待てば通る。別のノードへ回す理由にはしない）。
- 鍵を確かめた依頼の本文は、30 秒より長くかかっても、届いている間は切らない（30 秒何も届かなければ切る）。
- `upstream.mode=llama-swap` の機械は貸せない: `/v1/lend/*` は llama-swap へ流さず 404 `{"detail":{"code":"lend_unsupported","message"}}`（貸し借りの約束の形）。

## 1. つなぎ方（ペア）
- 口は 1 つ（既定 `8791`。SteamShine の口 47984・47989〜47991・47998〜48000・48010 と mDNS 5353 は使わない。SteamShine の `port` を変えていればその基準からずらした口）。
- 通信は **TLS（自己署名。ControlDeck は証明書の sha256 を固定＝ピン留め）** か、WireGuard・Tailscale の中の http（代理の設定 `trusted_tunnel: true`）か loopback だけ。
- **接続元の制限**: 設定 `allowed_peers`（CIDR の並び。例 `["192.168.68.200/32","100.64.0.0/10"]`）。既定は空で、空なら絞らない（後方互換）。loopback は常に許す。IPv4 の写像（`::ffff:a.b.c.d`）は IPv4 として照らす。許していない接続元は accept の直後（TLS の握手の前）に閉じ、監査（`audit.jsonl`）に `op=connect`・`result=denied`・`reason=peer_not_allowed` を同じ IP で 1 分に 1 行まで残す。`/diag` に `allowed_peers`・`peer_rejects`（拒んだ数）。
- **待ち受けの住所**: 設定 `listen_host` は文字列 1 つか、その並び。まだ機械に無い住所（ログイン直後の Tailscale など）も `IP_FREEBIND` で待ち受け、bind できない住所は落ちずに 10 秒ごとに再試行し、`/diag` の `warnings` に出す。TLS なしは全部が loopback か `trusted_tunnel` のときだけ。ControlDeck はピン留めのとき証明書の sha256 だけを照らす（ホスト名は見ない）ので、住所を変えても証明書は作り直さない。
- 鍵は `Authorization: Bearer <鍵>`。代理は sha256 だけ保存し（機器ごとの一覧は 1.2 節・primary の写しが `api_key_sha256`）、鍵の値をログ・応答に出さない。鍵が無い・違うは **401**。`/health`・`/status` も同じ（鍵なしで読める口は無い）。ControlDeck の probe（`nodes.py` の `probe` → `auth_headers`）も `/models`・`/health`・`/status` の全部に `Authorization` を付けて呼ぶ（2026-12-19 確認）。
- **ペア済み** = ControlDeck の登録に鍵があり、https なら証明書の sha256 を固定している（http は Tailscale・WireGuard・loopback）。遠隔の操作（4 節）はペア済みのノードだけ（ControlDeck の `node_ops.paired`）。RunPod などの外部の GPU は対象外。
- 鍵の回し替え: 代理で `nodeagent.py genkey` → 新しい鍵を ControlDeck の登録へ（宛先・鍵を変えると手元の昇格は取り消され、もう一度の明示が要る）。証明書の回し替え: 代理の `node.crt`・`node.key` を消して起こし直す → 新しい sha256 を登録へ。期限は `/diag` の `cert.not_after`。

### 1.1 6 桁のペア（`controldeck-node-pair/1`。0.4.0〜）
お手本は Noesis の「ControlDeck とつなぐ」。利用者の要望は「6 桁の数字を入れるだけ」の簡単さ。
- **窓**: ペアの窓・番号・保留の鍵（sha256）・誤りの数は**芯のメモリだけ**に持つ（ファイル・ログへ出さない）。開けるのは**手元の操作だけ**: 代理の Web 画面（`127.0.0.1:8794`）の「つなぐ」か CLI `nodeagent.py pair [--role primary|controller|user]`（どちらも芯の `ctl.sock` 経由）。
  HTTP から窓は開けない。開くと 6 桁（一様な乱数）と、証明書の sha256 の短い形（先頭 8 バイト・コロン区切り・大文字）を表示する。**10 分**で閉じる。開き直すと前の番号・保留の鍵は無効。
- 口（芯の 8791・TLS。`allowed_peers` は accept の直後に先に効く）。**鍵なし**:
  - `GET /pair/info`: `{"schema":"controldeck-node-pair/1","name","kind","version","pairing_open":bool,"cert_sha256":"<短い形>"}`。**これだけ**（ペアの前でも LAN の誰からも見える。profile・機器の数・住所は出さない）。
  - `POST /pair`（窓が開いているときだけ。**閉じていれば 404**）: 本文 `{"code":"123456","client_name":"..."}`。比較は `hmac.compare_digest`。
    - 誤り: **403** `{"error":{"code":"bad_code",...}}`。同じ窓で **5 回**の誤りで窓を閉じる。同じ IP は 10 分に **8 回**の誤りで **429**。全体（IP を問わず）は 10 分に **20 回**の誤りでその窓を閉じる。
    - 正しい: 新しい鍵を作り、sha256 を「保留」で持つ（**ほかの機器の鍵は有効のまま**）。**200** `{"api_key","cert_sha256"(全長 64 桁の 16 進。TLS なしは空),"node_id","name","kind","profile","version","client_id","role"}`。鍵の値はこの応答で 1 度だけ。番号はこの時点で使用済み。
    - 正しい応答には **`network`**（0.5.0〜）が付く: ControlDeck が「機械を追加」で必要な情報（Wake-on-LAN の MAC など）を手入力なしで入れられるよう、代理が**読むだけ**で集める（root を使わない・OS の設定を変えない・`ip -4 -o addr`・`ethtool <if>`・`busctl --system call org.freedesktop.login1 …` の読み取りと /sys）。
      `interfaces`（物理の NIC ごと: `name`・`mac`・`ipv4`〔CIDR〕・`broadcast`・`carrier`〔つながっているか〕・`wired`〔/sys/class/net/<if>/wireless・phy80211 が無い〕・`speed`〔Mb/s・不明は null〕。仮想・lo・tailscale0 は含めない）・
      `tailscale_ipv4`（tailscale0 の住所・無ければ null）・`wol`（NIC ごと: `wakeup`〔/sys/class/net/<if>/device/power/wakeup。enabled・disabled・unknown〕・`supports_wake_on`・`wake_on`〔ethtool の値。ethtool が無い・Wi-Fi は null〕・`magic`〔enabled・disabled・unsupported・unknown〕）・
      `preferred_wake`（起こすのに使う NIC の推し: 有線でつながっている → 有線 → Wi-Fi の順で先頭を選び、使えそうなときだけ `{interface,mac,broadcast,wired,carrier}`。使えそうにないときは null）・
      `wake_issue`（null か理由の符号: `no_nic`・`wifi_only`・`no_carrier`〔有線だがケーブルがつながっていない〕・`wol_unsupported`・`wakeup_disabled`・`unknown`〔wakeup も ethtool も分からない〕。MAC は null でも `interfaces` に残る）・
      `power`（`can_suspend`・`can_poweroff`・`can_reboot`〔logind の CanSuspend 等: yes・no・challenge・na・unknown〕・`sleep_type`〔/sys/power/mem_sleep の [選ばれている値]。無ければ null〕）。
      集められなかったとき（処理の失敗・時間切れ 12 秒）は鍵の発行は済んでいるので応答は 200 のまま `network: null`。**`GET /pair/info` には出さない**（ペアの前の相手に MAC を見せない）。`/diag` の `network` には同じ形で出す。
  - `POST /pair/confirm`（`Authorization: Bearer <新しい鍵>`）: 保留の機器を本採用にする（鍵の一覧へ加わり、ディスクへ書く）→ **204**。窓を閉じる。保留は窓の期限（10 分）で消える。保留の鍵では confirm 以外の口は使えない。保留が無い・鍵が違うは 401。
- **監査**（`audit.jsonl`）: `pair_open`（`role`）・`pair_fail`（`attempts`・`closed`）・`pair_ok`（`client_id`・`role`・`client_name`）・`pair_confirm`・`primary_changed`・`client_revoke`。**鍵・番号の値は出さない**。出来事 `paired`（`client_id`・`role`）。
- **手元の操作口**: 芯は `$XDG_RUNTIME_DIR/controldeck-node/ctl.sock`（無ければ `<state_dir>/run/ctl.sock`。設定 `ctl_sock` で変えられる。0600・フォルダ 0700・unix socket。動いている別の代理の口は奪わない）で、**決まった要求だけ**を受ける（1 行の JSON・1 KB まで）:
  `pair_open`（`role`）・`status`・`revoke`（`id`）・`promote`（`id`）。それ以外（シェル・電源・更新など）は `unknown_op` で断る。状態の読みに番号は載せない。
- 診断: `/diag` の `ctl`（`path`・`error`・`pairing_open`）。
- 手元の Web 画面（`webui.py`。芯とは別のプロセス。socket 起動・5 分使われなければ終了・`MemoryMax=64M`）は ctl.sock だけで芯と話す。Host・Origin・CSRF・同じ機械の別の利用者の検査を持ち、推論 PC 用の鍵を扱わない。

### 1.2 機器ごとの鍵と役割（0.4.0〜）
- 代理は機器ごとの鍵の一覧 `<state_dir>/clients.json`（0600）を持つ: `{id, name, key_sha256, role, paired_at, last_used_at, introduced_by, introduced_at}`（`id` は `c-<8 桁の 16 進>`。`introduced_by`・`introduced_at` は将来の「紹介」用で今は null。
  設定 `allow_introductions`（既定 true）は「機器が別の機器を紹介してよいか」。**紹介の口は次の版**で、いまは手元の画面に表示するだけ）。`last_used_at` は 5 分に 1 回までディスクへ書く。最大 16 台。
- **移行**: 一覧が無いとき、今の `api_key_sha256` を 1 件（`role=primary`・名前「既存の司令塔」）として引き継ぐ（登録済みの機器を切らない）。設定の `api_key_sha256` は **primary の鍵の写し**（`genkey` で回し替えると primary の鍵が替わる）。
- **役割**: `primary`（主の司令塔・**1 台だけ**・全部の操作）・`controller`（司令塔の候補。状態・推論・診断・出来事の読み。主の切り替えを受けられる）・`user`（推論と状態の確認だけ）。窓を開くとき（手元）に選び、**既定は user**。
  `primary` でつなぐと、**confirm の時点**で今の primary が controller に下がる（監査 `primary_changed`・出来事 `primary_changed`）。
- **遠隔の操作の分け方**（役割が足りなければ **403** `{"error":{"code":"forbidden_role"}}`・監査に `client_id`・`role`）:

| 口 | primary | controller | user |
|---|---|---|---|
| `/v1/*`（推論） | 可 | 可 | 可 |
| `GET /health`・`/status` | 可 | 可 | 可 |
| `GET /diag`・`/control/events` | 可 | 可 | 不可 |
| `/control/power`・`update`・`rollback`・`logs`・`models/*`・`disable`・`enable`・`clients*` | 可 | 不可 | 不可 |

- **取り消しと主の切り替え**: 手元の画面・CLI（`nodeagent.py clients|revoke <id>|promote <id>`）と、**primary からの遠隔**: `GET /control/clients`（`{"clients":[{id,name,role,paired_at,last_used_at,introduced_by,introduced_at}],"allow_introductions"}`。鍵の sha256 は出さない）・
  `POST /control/clients/{id}/revoke`（その機器の鍵が 401 になる。**primary 自身は消せない**＝409 `primary_protected`）・`POST /control/clients/{id}/promote`（遠隔は controller だけが対象＝それ以外は 409 `not_controller`。今の primary は controller に下がる）。手元の promote は user も対象。
- **監査**: 認証済みの操作の監査には、接続元の IP（`peer`）に加えて `client_id` を残す。
- ControlDeck 側: 自分の鍵の `role`（`/pair` の応答）を記録して出す。primary でなければ、設定・モデル・電源・更新の操作を画面で無効にし、理由を出す。

## 2. 状態の口（芯が答える。常に動く）
| 道 | 応答 |
|---|---|
| `GET /health` | 使えるとき 200 `{"status":"ok","busy":false}`。busy のとき 503 `{"status":"busy","busy":true,"reason":...,"game":...}`＋`X-Node-Busy: <reason>` |
| `GET /status` | 下の形（`schema: "controldeck-node/1"`） |
| `GET /v1/models` | 置いてある全部（`loaded` の印つき）。busy のときは 503 |
| `* /v1/*` | 手元の llama-swap へ中継。busy のとき 503 `{"error":{"type":"node_busy","code":<reason>},"status":{...}}`＋`X-Node-Busy`。切り替え直後の別のモデルは 503 `busy_switching`。ストリームの途中で止めたときは `data: {"error":{"type":"node_busy","code":<reason>}}` を流して閉じる（`text/event-stream` の応答だけ。chunked なら塊の形で。ファイルなどほかの応答には何も足さず、足りないまま閉じる。0.8.0〜） |
| `GET /control/events?after=<ts>` | 出来事（3 節）。`{"events":[...],"version":...}`。最大 100 件 |
| `POST /control/disable`・`/control/enable` | 手動の「使わない」 |

`/status` の形:
```json
{"schema":"controldeck-node/1",
 "node":{"id":"steamos-pc","kind":"steamos-vulkan","agent_version":"0.2.0"},
 "busy":false, "reason":null, "since":null, "resume_at":null, "game":null, "manual_disabled":false,
 "gpu":{"vendor":"amd","busy_percent":3,"vram_used_mb":9000,"vram_total_mb":16384},
 "system":{"memory_used_mb":9800,"memory_total_mb":32000},
 "server":{"state":"running","pid":4242,"loaded":["qwen-14b"],"available":["qwen-14b","gemma-12b"],
           "slots":{"total":2,"in_use":0},"model_slots":{"qwen-14b":2,"gemma-12b":2},"missing":[],"last_error":null},
 "switching":null, "switch_cost":{"seconds":60,"hold_seconds":300,"hold_until":null},
 "inflight":0, "lend":null, "ops":["diag","events","power","update","rollback","logs","models"], "time":1700000000.0}
```
`system`（0.8.1〜）は機械の RAM（MB）。`memory_used_mb` は、すぐ空けられる分（MemAvailable）を除いた残り。読めなければ空の `{}`（0 とは言わない）。
`inflight` は走っている中継の全部（推論と貸し借り）。`lend`（0.8.0〜）は貸し借りの分 `{"inflight","max"}`で、後ろに ControlDeck の無い機械（貸せない）では null。
どちらの中継も、続いている間は電源と更新を 409 `inference_running` で断る（force は除く）。長い受け渡しや待つ要求の間に、自動の眠りで切れない。
`reason` は `gaming`（Steam の reaper SteamLaunch）・`streaming`（SteamShine の配信）・`power`（電源の操作中）・`manual`・`loading`・`server_down`（部品はあるのに推論サーバが動いていない）・`not_installed`（部品が置かれていない）。
`not_installed` のとき `server.state` も `not_installed`、`server.missing` に足りない部品（`llama-swap`・`llama-server`・`models`）。代理は部品が揃うまで推論の子の起動を試みず、10 秒に 1 回の確認で揃ったら起動する。
モデルが 0 個でも芯は起動する（無いことは `/diag` の `warnings` と `not_installed`）。
`resume_in_s`（0.3.1。任意の鍵）は、ゲーム・配信が終わって再開（クールダウン `resume_delay_s`・既定 120 秒の明け）まであと何秒か。続いている間・busy の理由が別のときは null。見本（contract_examples.json）には入れず、ControlDeck は無くても読める。
ControlDeck は busy のノードへ振らず、開始前の 503（`X-Node-Busy`）は次の候補へ回し、ストリーム中の `node_busy` は再送しない。

### SteamShine の状態の口（読む側）
代理が SteamShine（同じ PC）から読む口。ControlDeck との約束ではなく、SteamShine との約束（SteamShine のブランチ `fix/audio-shutdown-hang` で作成中。実機・Release にはまだ無い）。
- `GET https://127.0.0.1:<sunshine.conf の port + 1>/api/steamshine/v1/host/activity`（既定 47990）。loopback へ直接読めば認証は要らない。自己署名の証明書なので loopback の固定の宛先に限り検証を外す。転送ヘッダ・別の Host 名は付けない。1.5 秒で時間切れ。
- 応答: `{"status":true,"schema_version":1,"streaming":{"state":"idle|starting|active","active":false,"sessions":0},"game":{"state":"idle|running|unknown"},"application_running":false,"power":{"safe":true,"blockers":[],"cautions":[]}}`。項目の追加では `schema_version` は 1 のまま（知らない項目は無視）。
- 配信中: `streaming.state` が idle 以外（starting・active・知らない値は安全側で配信中）。starting の時点で GPU を空け始める。
- 電源（`/control/power`）: `power.blockers` の `streaming`・`stream_starting` は force でも 409 `streaming`。`game_running`・`game_state_unknown`・`lifecycle_pending` は force なしで 409 `steamshine_blocked`（force で通る）。`cautions`（`application_running` は待機中の Big Picture でも立つ）は止める理由にしない。電源の判断のたびに読み直す。
- 読めないとき（404・つながらない・`status` が true でない・知らない `schema_version`・時間切れ）は、鍵なしの `GET http://127.0.0.1:47989/serverinfo` の BUSY の判定に戻る。状態の口が読めるときは serverinfo を使わない。SteamShine が動いていなければ配信中にせず、/proc のゲーム検出だけ。
- SteamShine の子孫の headless gamescope の有無は配信中の証拠にしない（接続が無くても待機している）。

### 2.1 ゲーム・配信への明け渡し（0.4.0〜。目標: ゲーム開始から 2 秒以内に VRAM が空く）
- `reaper SteamLaunch AppId=…`（確かな印）は **1 回見えたらすぐ**外す（`enter_polls` を待たない）。名前の一致・fdinfo など弱い印は今のまま `enter_polls` 回続くまで。SteamShine の状態の口の starting・active も即時。
- 推論の子（llama-swap・llama-server）が動いている間**だけ**、/proc を `yield.scan_s`（既定 0.5 秒）ごとに見る（子がいなければ `poll_interval` のまま＝CPU を増やさない）。
- 手順: 依頼の中断 → unload（`yield.unload_timeout_s`＝0.5 秒で打ち切り）→ SIGTERM（プロセスグループと子孫）→ `yield.term_wait_s`（1 秒）で SIGKILL（子孫まで）。推論の子に保存すべき状態は無い（プロセスが終われば VRAM は戻る）。
  実運転では**別のスレッド**で行い、tick と見張り（watchdog・systemd notify）を止めない。
- 記録: 出来事 `child_yielded`（`reason`・`total_s`〔検出→子の終了〕・`killed`・`unload_s`・`term_s`・`kill_s`・radiance があれば `podman_kill_s`）と journal（stderr の `yield: …`）。`/diag` の `last_yield`（同じ内容＋`at`）。
- 電源の**自動の操作**（自動で眠らせる・切る）は無い（電源は `/control/power` の依頼でだけ動く）。将来足すときは既定を無効にし、条件に SteamShine の状態の口の `power.safe` と、人がデスクトップ・端末を使っていないこと（logind の `IdleHint` など）を入れる。配信中は force でも断る今の形を保つ。

## 3. 出来事（`/control/events`）
1 件 = `{"ts": <ナノ秒・一意で増える>, "at": "YYYY-MM-DDTHH:MM:SS", "kind": <種類>, "version": <代理の版>, ...詳細}`。
代理のディスク（`~/.local/share/controldeck-node/events.jsonl`。起動のたびに末尾 300 件へ詰める）に残り、ControlDeck が健康確認のたび（30 秒）に `after=<前回の最大の ts>` で拾う
（ControlDeck → 代理の向きだけ。代理は ControlDeck の宛先も鍵も持たない。ControlDeck が止まっていても後で拾える）。

| kind | 意味 | ControlDeck の扱い |
|---|---|---|
| `game_start`・`game_end`・`streaming_start`・`streaming_end` | ゲーム・配信の始まりと終わり（`app_id`・`name`） | 掲示板 |
| `agent_start`（`abnormal`）・`agent_stop` | 代理の起動（前の回が異常で止まったら `abnormal: true`）・正常な停止 | 掲示板。abnormal は通知 |
| `child_restart`（`reason`）・`child_giveup`（`restarts`） | 推論の子だけを起こし直した・繰り返すので一定時間あきらめた | 掲示板。giveup は通知 |
| `memory_low`（`available_mb`） | 空きメモリが少ないのでモデルを外した | 掲示板・通知 |
| `loop_rollback`（`from`・`to`・`crashes`・`reason`）・`loop_no_lkg`・`start_limit`（`version`・`reason`・`trial`・`detail`） | 再起動のループ・起動の上限・設定の誤りで、試用中の版を最後に正常だった版へ戻した（`reason` は `loop`・`start_limit`・`config_error`）・戻す版が無い・止めたままにした（`start_limit`。`reason` は `start_limit` か `config_error`、`trial` は false、`detail` は設定の誤りの理由）（guard.sh が書く） | 掲示板・通知 |
| `update_ok`・`update_rolled_back`・`update_failed`（`version`・`from`・`reason`） | 更新の結果（install.sh apply が書き、次の起動で代理が拾う） | 掲示板。戻し・失敗は通知 |
| `bad_version_cleared`（`version`） | 手で入れ直した版を bad-versions から外した（install.sh が書く） | 掲示板 |
| `paired`（`client_id`・`role`）・`primary_changed`（`client_id`・`demoted`）・`client_revoked`（`client_id`・`name`・`by`） | 6 桁のペアで機器が加わった・主の司令塔が替わった・機器を切った（1.1・1.2 節） | 掲示板 |
| `child_yielded`（`reason`・`total_s`・`killed`） | ゲーム・配信・電源のために推論の子を明け渡した（検出→子の終了の秒。2.1 節） | 掲示板 |
| `lkg`（`lkg`） | 最後に正常だった版の印を付けた | 掲示板 |
| `power`（`action`・`force`）・`power_failed`（`action`・`detail`） | 電源の操作を受けた・断られた（polkit・Steam の抑止など） | 掲示板。failed は通知 |
| `model_added`・`model_removed`（`model`） | モデルの登録・消去 | 掲示板 |
| `model_fetch_start`（`queued`）・`model_fetched`（`model`・`size_mb`・`verified`）・`model_fetch_paused`（`reason`）・`model_fetch_failed`（`code`・`root`）・`model_evicted`（`model`・`reason`・`freed_mb`） | 共有からの取得の始まり・完了・一時停止（ゲーム中など）・失敗・容量の上限による消去（2.3 節） | 掲示板 |

通知の種類は ControlDeck の `node_alert`（管理者・同じ種類は 10 分に 1 回）。掲示板へは ControlDeck が代わりに `kind=machine` の状態の札として書く（`node_board.py`。本文は事象の名前・ノードの名前と id・版・短い理由の符号だけ。代理は板の鍵を持たない）。

## 4. 遠隔の操作（ペア済みだけ・決まった操作だけ・両側の監査）
任意のシェル・任意のコマンドを動かす口は無い。知らない `/control/*` は 404 で代理の監査（`audit.jsonl`）に `denied` が残る。
重い操作は代理の芯でなく、そのときだけ起こす別のプロセス（`agentops.py`）が行う（同時に 2 本まで。超えると 429 `ops_busy`）。

| 道 | 本文 | 応答 | 断り（`error.code`） |
|---|---|---|---|
| `POST /control/power` | `{"action":"suspend"\|"poweroff"\|"reboot","force":false}` | 202 `{"accepted":true,"action":...}`。芯が推論を止め・モデルを外してから `systemctl <action>`（利用者の権限・sudo なし） | 400 `bad_action`・403 `disabled`・409 `gaming`（force で強行）・`streaming`（force でも断る）・`inference_running`（force で中断）・`in_progress` |
| `POST /control/update` | 本文 = パッケージの tar.gz のバイト。ヘッダ `X-Manifest`（manifest.json の base64）・`X-Signature`（署名の base64）・開発用は `X-Dev: 1`・悪い版を入れ直すときだけ `X-Allow-Bad: 1` | 202 `{"accepted":true,"version":...,"dev":...,"unit":...,"sha256":...}`。代理の外（systemd-run）で `install.sh apply` が入れ替え、起きなければ前の版へ戻す。結果は出来事の `update_*` | 400 `bad_signature`・`manifest_mismatch`・`bad_package`・`no_manifest`・`not_dev_version`・`bad_path`・403 `dev_not_allowed`・`disabled`・409 `bad_version`・`inference_running`・`steamshine_updating`・413（大きさの上限 `max_package_mb`） |
| `POST /control/rollback` | なし | 202 `{"accepted":true,"to":...}` | 409 `no_previous` |
| `GET /control/logs?source=agent\|server\|audit\|events\|starts&lines=N` | — | 200 `{"source":...,"lines":[...]}`（N は 1〜500。鍵らしい値は伏せる） | 400 `bad_source` |
| `GET /diag` | — | 200 診断（5 節） | — |
| `GET /control/models` | — | 200 `{"models":[{"id","file","size_mb","quant","ctx","parallel","ngl","loaded","source","fits_vram"}],"disk":{...},"vram_total_mb":...}` | — |
| `POST /control/models/add` | `{"alias","file","ctx"?,"parallel"?,"ngl"?}`（file は models_dir の中の *.gguf だけ） | 200。llama-swap を起こし直して読み直させる | 400 `bad_alias`・`bad_file` |
| `POST /control/models/remove` | `{"alias","delete_file":false}`（消すのは models_dir の中の普通のファイルだけ） | 200 | 404 `not_found`・409 `loaded`・400 `outside` |
| `POST /control/models/load` | `{"model"}` | 202（読み込みは裏で） | 404・503 busy |
| `POST /control/models/unload` | なし | 200（全部外す） | 503 `server_down` |

### 2.2 モデルごとのランタイム（0.5.0〜。radiance は 0.6.0〜）
設定の `models` の項目に `runtime`（`"llama.cpp"` が既定・`"strata"`・`"radiance"`）。`GET /control/models` の各項目・`GET /v1/models` の各項目・`/status` の `server.runtimes`（別名 → runtime）・`/diag` の `model_runtimes` に出る。0.6.0 から枠（並列数）も出る: `GET /control/models`・`GET /v1/models` の各項目の `slots`（llama.cpp は `parallel`・strata は 1・radiance は設定の `slots`）・`/status` の `server.model_slots`（別名 → 枠）・`/diag` の `model_slots`。`server.slots`（`total`・`in_use`）は今の読み込み済みの 1 つの使用中の数で、従来どおり（strata は `size_mb`・`quant`・`ngl`・`fits_vram` が null・`parallel` は 1・`ctx` は `--max-context`〔無ければ 0〕）。
- `llama.cpp`: 従来どおり（`file`・`ctx`・`parallel`・`ngl`・`extra_args`）。
- `strata`: 既定の形は `control`（Strata の components/control/<版> の絶対パス）と `run_config`（run config の JSON の絶対パス）。代理が `exe=<control>/python/bin/python3`・`args=serve/server.py --engine strata --config <run_config> --host 127.0.0.1 --no-api-key --offline`（＋任意の `args`）・`cwd=<control>`・`env PYTHONPATH=<control>` を組み、`port_arg`（既定 `--port`。設定 `strata.port_arg` か項目ごと）と llama-swap の `${PORT}` を足す。STRATA_* の env は run config の JSON の中で渡る。
  control を使わず `exe`（絶対パス・PATH から探さない）・`args`・`cwd`（任意）を直に書く形も可。`env` は名前が `STRATA_`・`HIP_`・`ROCR_`・`HSA_`・`ROCM_`・`AMD_`・`MIOPEN_`・`GPU_` で始まる物と、値が cwd と同じ `PYTHONPATH` だけ（ほかは断る）。
  **shell を通さない**: 値（exe・args・env・cwd・port_arg）に空白・引用符・バッククォート・バックスラッシュ・改行・制御文字・`$` があればその項目ごと断る（`/diag` の warnings に出る）。`--no-api-key` は `--host 127.0.0.1` のときだけ許す。args に port_arg を書くのは断る。
  llama-swap の設定は `cmd`（空白区切り）・`proxy: http://127.0.0.1:${PORT}`・`checkEndpoint: /health`・`env`（NAME=VALUE の並び）。cwd は `/usr/bin/env -C <cwd>`（exec で置き換わり pid はそのまま）。
  部品の確認（not_installed の判定）: exe が実行でき、args と run_config の JSON の中の `/` で始まる値（--pack・--native・--ple-gguf・tokenizer・mmproj など）が在ること。足りない物は `server.missing` に `strata:<別名>`（ほかに使えるモデルがあれば止めず `/diag` の warnings だけ）。strata だけの設定では `llama-server` は要らない。
  明け渡し（2.1 節）は子孫をたどって止めるので、strata の control（Python）の下のエンジン（別のプロセスグループ）も止まる。

- `radiance`（0.6.0〜。podman のコンテナ）: 項目は `image`（`<像>@sha256:<64 桁>` の digest 固定だけ）・`model_dir`（モデルのフォルダの絶対パス・`/models:ro` で渡す）・`config`（Radiance の YAML の絶対パス。読むだけで書き換えない。置かれたフォルダを `/conf:ro` で渡し `--config /conf/<ファイル名>`）・`port`（127.0.0.1 の口。1024〜65535・SteamShine・代理・llama-swap の口と、ほかの項目と重ならない）・`name`（コンテナ名。`cdnode-radiance-` で始まる物だけ。既定は `cdnode-radiance-<別名>`）・`slots`（並列数 = YAML の `max-num-seqs`。既定 1）・`network`（任意。podman の網の名前）。`ctx` は YAML の `max-model-len`（無ければ 0）。
  代理が llama-swap の `cmd` に `podman run --pull never --rm --replace --name <name> --label io.controldeck.node=1 [--network <n>] -p 127.0.0.1:<port>:<port> --init --ulimit host --device /dev/kfd --device /dev/dri -v <model_dir>:/models:ro -v <configのフォルダ>:/conf:ro <image> --config /conf/<config>` を配列の引数の並びで書く（shell を通さない・0.0.0.0 に出さない・勝手に取得しない）。`proxy: http://127.0.0.1:<port>`（固定）・`checkEndpoint: /health`・`cmdStop: podman kill <name>`（ttl の取り外しでも名前で止める）。値（image・model_dir・config・name・network）に空白・引用符・バッククォート・バックスラッシュ・改行・`$`、`model_dir`・`config` に `:`・`,`・`..`、相対パス、digest の無い像があればその項目ごと断る（`/diag` の warnings）。YAML の `max-num-seqs`・`port` が `slots`・`port` と違えば `/diag` の warnings。
  **止め方**: 停止・再起動・終了・ゲームへの明け渡しのとき、llama-swap の子（前面の podman）への信号だけに頼らず、**名前で `podman kill <name>`（猶予なし）→ `podman rm -f <name>`**を必ず実行する（前面の podman が先に死んでいても）。明け渡しでは podman kill を子孫の SIGKILL と並べて始め、`last_yield`・出来事 `child_yielded` に `podman_kill_s`（podman kill の始めから終わりまで）が入る。llama-swap を起こす前と代理の起動時に、前回の残り（ラベル `io.controldeck.node=1` かつ名前が `cdnode-radiance-` で始まる物だけ）を kill → rm -f で片付ける（radiance の項目が無いときは podman を起こさない）。
  部品の確認: podman の実行ファイル（設定 `radiance.podman`・無ければ PATH）・像が手元にあること（`podman image exists`。10 秒に 1 回の確認で更新）・`model_dir`・`config`。足りない物は `server.missing` に `radiance:<別名>`（ほかに使えるモデルがあれば止めず `/diag` の warnings だけ）。radiance だけの設定では `llama-server` は要らない。

`upstream.mode=controldeck` のときの `/control/models`: `GET` は `{"models":[{"id","loaded","source":"controldeck"}],"disk":null,"vram_total_mb"}`、`load` はゲートウェイの `/models/{m}/load` へ頼む（202。名前は英数字と `._:-`）、
`add`・`remove`・`unload` は **409 `unsupported`**（`{"error":{"type":"refused","code":"unsupported"}}`。モデルの登録・消去・解放は ControlDeck 側の仕事）。`refusal_codes` に `unsupported` を足した。

更新の署名: manifest は `{"name":"controldeck-node-agent","version","sha256","size"}` を並べ替えた 1 行の JSON。署名は manifest のバイト列への Ed25519（base64）。
代理は**いま入っている版の install.sh に固定した公開鍵**（`PUBLIC_KEY_B64`）で確かめる（送られてきた鍵は使わない）。
開発用（署名なし）は、版に `dev` を含み、代理の設定 `remote_ops.allow_dev_unsigned: true` の機械だけ（既定は切）。

**llama-swap の concurrencyLimit（0.7.2〜）**: 代理が作る llama-swap の設定は、各モデルに `concurrencyLimit` を明示する。値は slots（radiance の `slots`・llama.cpp の `parallel`）× `swap.concurrency_factor`（既定 2）で、`swap.concurrency_min`（既定 10）より下げない（slots が分からない strata は 10）。未指定だと llama-swap v284 はモデルごとに 10 で、超えた分を 429（concurrency limit reached）にする（2026-12-20 に TaleForge の並列 8 で 258 回）。明示すると超えた分は 429 でなく推論器の中で順番待ちになる。API の形は変わらない。

### 2.3 モデルの取得と保存（0.7.0〜。`modelcache.py`）
推論 PC の model-share（読み取りだけ・認証なし・LAN と Tailscale だけ・`GET /models.json`・`/files/<根>/<相対>`〔Range・ETag・If-Range〕・`/sha256/<根>/<相対>`）から、必要なモデルを代理が**自分で取りに行き**、容量の上限の中で保っておく。手作業の写し（rsync）をなくすための道。
- **住所**: model-share の住所（`http(s)://ホスト:口`。資格情報・経路・公開の IP は不可）は、ControlDeck が `POST /control/cache/settings` で送る（ペアのあと・設定の保存のとき）。手元の Web 画面でも見られ・変えられる。代理が持つのは**この読み取りだけの住所**で、ゲートウェイの住所・鍵は今までどおり持たない（7 節）。
- **置き先**: すべて models_dir の中だけ。GGUF 1 つは models_dir 直下（別名＝ファイル名で自動で見つかる）、分割した GGUF の組は `<組の名前>/` の下へ入れ設定の `models` へ先頭を登録、フォルダは `<根>/<相対>` の木のまま。ファイル単位（`paths` に非 GGUF を含む）も `<根>/<相対>`。台帳の名前は先頭の指定（Q6 と Q4 は別の件）。**台帳に無い（この取得が置いたのでない）同名のファイル・フォルダ・リンクが置き先・その途中にあれば、上書きせず `exists_unmanaged` で断る**（台帳に勝手に載せない）。分割の組の別名が設定に既にあれば `alias_exists`（0.7.1）。`.part` に書き、大きさと sha256（共有に計算済みがあるとき）を照らしてから置き換える。照らせないときは台帳に `verified: false`。
- **再開**: `.part` と `.part.json`（ETag・大きさ）から Range・If-Range で続きから。版が変わっていれば最初から。切れたら 6 回まで再接続。
- **ゲーム・配信中**: 既定は取らない（作業が自分で止まる。`.part` は残る）。設定 `fetch_while_gaming` が真なら `gaming_limit_mbps` に絞って続ける。電源の操作中・手動の「使わない」でも止める。**推論の依頼が走っている間（と終わって 20 秒）も既定は待つ**（理由 `inference`。0.7.1。Radiance は n-gram の表を同じ NVMe から読むので取り合わない）。設定 `infer_policy`（`wait` 既定・`throttle`）と `infer_limit_mbps`（既定 16）で、絞って取ることもできる。作業は CPU が nice 19・IO が ioprio の idle の別のプロセス（`agentops.py fetch_worker`。結果は `job.priority` = `{"nice","io"}`。`io` は `idle`・`ionice`・`unavailable: 理由` のどれか）で、芯の control ファイル（`$XDG_RUNTIME_DIR/controldeck-node/fetch-control.json`・60 秒より古ければ止まる）を見る。
- **容量**: `max_gb`（0 は自動 = 空きと保存中の合計の 50%・ディスクの空きに `reserve_gb`〔既定 60。ゲームの分〕を残す）。取ったあとのディスクの空きが `reserve_gb`（最低 2 GB）を下回る取得はしない（手動の上限のときも同じ）。超えるときは、固定でなく・読み込み中でなく・最近 10 分使っていない・**設定の models が指していない**共有由来のものを、最後に使った（無ければ取った）古い順に消す（`auto_evict`）。消しても足りなければ何も消さず `too_big`。手で置いたモデルは消さない。**設定の models が指している物**（どのランタイムの形でも。llama.cpp の `file`・radiance の `model_dir`・`config`・strata の `control`・`run_config`〔JSON の中の値も〕・`args` の中の絶対パス。参照を集めるのは `modelcache.config_refs` の 1 か所）は自動でも消さず、手で消そうとすれば 409 `in_use`（この取得が自分で登録した分割の組の別名だけは除き、消すときに設定からも外す）。共通のファイルを別の件も持つときは、片方を消しても残す。
- **絶対パス（台帳 #33）**: 取る前に、小さな設定ファイル・フォルダの GGUF の先頭 8 MiB を読み、作った機械の絶対パス（`/data…tb`・`/home`・`/mnt` など）が入っていれば `baked_paths` で断る（直さない）。
- **使用の記録**: 芯が読み込み中のモデルを `modelcache/usage.json` に書く（相対パスと最後に使った時刻）。台帳は `modelcache/ledger.json`。
- **読み込み**: 取れたら `modelcache/reload.json` の印を芯が見て、走っている依頼が無いときに llama-swap の設定を読み直し、依頼に `load` があればそのモデルを読み込む。

| 道 | 本文 | 応答 | 断り（`error.code`） |
|---|---|---|---|
| `GET /control/cache`（controller 以上） | — | 200 `{"settings","limit_bytes","limit_source","managed_bytes","disk","items":[{"id","name","size","origin":"share"\|"manual","pinned","fetched_at","last_used_at","loaded","verified","files","source","in_use"（0.7.1。設定が指している）}],"queue","job","history"}` | — |
| `GET /control/cache/remote`（controller 以上） | — | 200 `{"share_url","units":[{"kind":"gguf"\|"folder"\|"file","root","model","label","size","paths"\|"dir","files"}]}`（代理から見た共有の一覧） | 409 `no_share_url`・502 `share_unreachable` |
| `POST /control/cache/settings`（primary） | `{"share_url"?,"max_gb"?,"reserve_gb"?,"auto_evict"?,"fetch_while_gaming"?,"gaming_limit_mbps"?,"limit_mbps"?,"infer_policy"?,"infer_limit_mbps"?}` | 200 `{"settings","warning"}`（上限を下げたときは古い物を消す） | 400 `bad_share_url`・`bad_value` |
| `POST /control/cache/fetch`（primary） | `{"root","paths":[..]\|"dir":"..","load"?}` | 202 `{"accepted":true,"item"}`（順番待ちへ。8 件まで） | 400 `bad_path`・`bad_root`・`bad_request`・409 `no_share_url`・429 `queue_full` |
| `POST /control/cache/cancel`（primary） | `{"item_id"?}`（空は全部） | 200 `{"cancelled"}` | — |
| `POST /control/cache/pin`（primary） | `{"id","pinned"}` | 200 | 404 `not_found` |
| `POST /control/cache/remove`（primary） | `{"id"}` | 200 `{"freed_bytes"}` | 404 `not_found`・409 `loaded`・409 `in_use` |
`/status` に `fetch`（順番待ちも作業も無ければ null。あれば `{"queued","running","state","target","bytes_done","bytes_total","speed_bps","eta_s","paused_reason","message"}`）。`upstream.mode=controldeck` の機械は 409 `unsupported`。取得の失敗の `job.error.code`: `share_unreachable`・`not_found`・`size_mismatch`・`size_changed`・`sha256_mismatch`・`baked_paths`・`over_limit`・`too_big`・`bad_path`・`exists_unmanaged`・`alias_exists`。`paused_reason` は `gaming`・`streaming`・`power`・`manual`・`inference`（0.7.1）など。
`kind:"file"` の単位（0.7.1）は、フォルダの中に重み（`.rad`）が複数あるとき、その 1 つ＋共通のファイルを `paths` に並べた物で、`POST /control/cache/fetch` の `paths` へそのまま渡す。重みが 1 つのフォルダは今までどおり `kind:"folder"`。

### 役の申告（`GET /v1/models?kind=infer`。0.7.0〜）
埋め込み・reranker・音声認識・音声合成の役を持つモデルだけ `{"object":"list","data":[{"id","object":"model","owned_by","role":"embedding"|"reranker"|"asr"|"tts","dim":0}]}` で答える（設定の `models` の `role`・`dim`。llama.cpp は `extra_args` の `--embedding`・`--reranking` からも決まる）。役のあるモデルは通常の一覧（チャット用）には出さない。`upstream.mode=controldeck` はゲートウェイの答えをそのまま中継する。

## 5. 診断（`GET /diag`。`schema: "controldeck-node-diag/1"`）
`version`・`current`・`previous`・`lkg`（最後に正常だった版）・`bad_versions`（ループで戻した版）・
`restarts`（`starts_24h`・`crashes_24h`・`recent`・`child`〔子の起こし直しの時刻と理由〕・`child_paused_until`）・`child`（`/status` の server）・
`gpu`（`/status` の gpu＋`temp_c`）・`disk`（ホーム・models_dir・状態の空き）・`memory`（`available_mb`・`total_mb`・`unit`〔cgroup の current・high・max〕・`core_rss_kb`・`ops_rss_kb`）・
`parts`（起きている部品と RSS: `core`〔常に〕・`ops`〔診断の処理〕・`llama-swap`・`llama-server`・strata の exe 名〔モデルごと〕・`podman`）・`model_runtimes`・`model_slots`（2.2 節）・`network`（1.1 節のペアの `network` と同じ形）・
`gaming`・`busy`・`reason`・`game`・`errors`（`last_error`・`recent`〔最近の異常の出来事〕・`update`〔最後の更新の記録〕・`recovery`〔guard.sh の最後の記録 recovery.json。`event`・`reason`・`trial`・`detail`〕）・
`stream_source`（配信の判定の出どころ: `judged_by` は `activity`〔SteamShine の状態の口〕・`serverinfo`・`proc`〔/proc のゲーム検出〕・`none`〔SteamShine が動いていない・見ていない〕、`steamshine_running`、
`activity` と `serverinfo` それぞれの `last_try_at`・`last_ok_at`〔最後に読めた時刻〕・`last_error`〔読めなかった理由の符号: `http_<コード>`・`bad_json`・`bad_schema`・`bad_http`・`timeout`・`unreachable`・`error`〕）・
`last_yield`（最後の明け渡し。2.1 節）・`ctl`（手元の操作口。1.1 節）・`clock`（`time`・`ntp_synced`。ControlDeck は自分の時刻と比べられる）・`cert`（`not_after`）・`uptime_s`・`threads`・`ops_running`・`warnings`（`--mlock`・`--no-mmap`・`ttl=0`・SteamShine の口との重なり・モデルが無い・llama-swap／llama-server が無い）・`ops`。`upstream`（`mode`・`healthy`・`profile`）も入る。`upstream.mode=controldeck` のときの警告は、ゲートウェイが読めないことと SteamShine の口の重なりだけ（モデル・llama-swap が無い警告は出さない）。

## 6. 自己回復（代理の中で閉じる。ControlDeck は出来事で知るだけ）
- systemd --user の unit（`controldeck-node.service`）: `Type=notify`・`WatchdogSec=60`（芯の輪と見張りの両方が回っているときだけ `WATCHDOG=1`）・`Restart=on-failure`・`RestartMode=direct`（自動の再起動の途中では OnFailure を動かさず、StartLimit に達したときだけ動く。systemd 254 以降。古い systemd は知らない項目の警告を出して無視する）・
  `RestartPreventExitStatus=2`（設定の誤りの exit 2 は再起動しても直らないので繰り返さず、OnFailure で止める）・`StartLimitIntervalSec=600`・`StartLimitBurst=5`・`OnFailure=controldeck-node-recover.service`・`MemoryHigh=64M`・`MemoryMax=128M`・`ExecStartPre=guard.sh pre`。
- OnFailure の recover（`guard.sh recover`）: `systemctl --user show` の `Result` を見て、`start-limit-hit`（StartLimit に達した）か `exit-code` かつ `ExecMainStatus=2`（設定の誤り）のときだけ動く。それ以外（自動の再起動の途中。古い systemd は失敗のたびに OnFailure が動く）は何も書かず何もしない。
  戻すのは、いまの版が**試用中**（最後に正常だった版 lkg と違い、lkg が実在する）のときだけ。lkg へ設定の控えごと戻し、壊れた版を bad-versions に書いて起こし直す（理由は `start_limit` か `config_error`）。
  試用中でない（前から入っている版・lkg が無い）なら起こさず止めたままにし、出来事 `start_limit`（`reason`・`trial: false`・`detail`）と recovery.json を残す。設定の誤りの理由は、代理が止まる前に `run/config-error` へ書き、guard.sh が `detail` へ写す。
- 手で（または更新で）入れた時刻は `installed.log` に残り、guard.sh は、その版の異常終了のうち印より後の分だけを数える（戻した直後の入れ直しが、残っている古い記録ですぐ戻されない）。手で入れた版は bad-versions から外れる（遠隔の更新は外さず、悪い版を断る）。戻した後の start は戻した版で starts.log に記録される。
- ループ: いまの版が 10 分に 3 回、異常で止まったら（`run/running` の印が残ったまま次の起動）、guard.sh が最後に正常だった版（芯が 300 秒健康に回った版）へ、設定の控え（`lkg-config.json`）ごと戻し、
  戻した版を `bad-versions` に書く（自動では入れ直さない）。guard.sh は版のフォルダの外（`~/controldeck-node/guard.sh`）にあり、壊れた版のコードを読まない。
- 推論の子（llama-swap・llama-server）は自分の scope（`controldeck-node-swap-*`）に置く（代理の MemoryMax が推論に効かない）。応答なし・落ちた・メモリが枯れたら子だけ起こし直す。10 分に 3 回を超えたら 10 分あきらめる。

## 7. 変えない約束
- 代理は標準ライブラリだけ（SteamOS の python3）。root で動かさない。OS の領域（/usr・/etc）を書き換えない。入れる先は $HOME の下だけ。
- 代理はメインサーバーの宛先・鍵・掲示板の鍵を持たない（向きは ControlDeck → 代理だけ）。**例外（0.7.0〜）**: model-share の住所（読み取りだけ・認証なし・家の中の LAN・Tailscale だけ）は持つ。モデルの重みだけを取りに行くため（2.3 節）。ゲートウェイの住所と鍵は持たない。
- 守る資料の扱い（trust=home_lan）は ControlDeck の判定（`nodes.effective_trust`）が決める。代理は資料の区分を知らない。
