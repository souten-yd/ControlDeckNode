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
  `controldeck` は代理が子を起こさず、`/v1/*` の決まった口（`/v1/models`・`/v1/models/{m}/load`・`/v1/status`・`/v1/embeddings`・`/v1/rerank`・`/v1/audio/transcriptions`・`/v1/audio/speech`・`/v1/node`・`/v1/chat/completions`）だけを
  同じ機械の ControlDeck のゲートウェイ（`upstream.url`。既定 `http://127.0.0.1:8765/api/v1/llm/v1`。loopback の http だけ）へそのまま中継する（SSE も流す）。
  上流の鍵は持たない。ゲートウェイは loopback でも `X-Requested-With: ControlDeck` が無ければ鍵を求める（ControlDeck の security/localhost.py）ので、代理が自分で付ける。依頼者の `Authorization` は上流へ渡さない。知らない口は 404。
  **手元の LLM だけ**: 中継する依頼には全部 `X-Control-Deck-Confidential: 1` を付ける（依頼者が送った同名の見出しは捨てる）。ゲートウェイはこの印があると `cloud:` と RunPod へ出さず、手元のノードだけで処理する。
  さらに `/v1/models` は代理が `cloud:` を外した一覧を返し、`model` が `cloud:` で始まる依頼は上流へ送らずに 403 `{"error":{"type":"refused","code":"local_only"}}` で断る（このノードを手元の LLM として登録した司令塔の守る資料をクラウドへ出さない）。
  `upstream.healthy` はゲートウェイの `/v1/status` が読めるか（読めない回数が限度を超えると busy `server_down`）。`server.loaded` はそこの `loaded`、`server.available` は `/v1/models` から `cloud:` を外した物。
  ゲーム・配信・電源・手動で busy になっても上流（ControlDeck のランタイム）は止めない（新しい依頼を断り、走っている依頼を切るだけ）。

## 1. つなぎ方（ペア）
- 口は 1 つ（既定 `8791`。SteamShine の口 47984・47989〜47991・47998〜48000・48010 と mDNS 5353 は使わない。SteamShine の `port` を変えていればその基準からずらした口）。
- 通信は **TLS（自己署名。ControlDeck は証明書の sha256 を固定＝ピン留め）** か、WireGuard・Tailscale の中の http（代理の設定 `trusted_tunnel: true`）か loopback だけ。
- **接続元の制限**: 設定 `allowed_peers`（CIDR の並び。例 `["192.168.68.200/32","100.64.0.0/10"]`）。既定は空で、空なら絞らない（後方互換）。loopback は常に許す。IPv4 の写像（`::ffff:a.b.c.d`）は IPv4 として照らす。許していない接続元は accept の直後（TLS の握手の前）に閉じ、監査（`audit.jsonl`）に `op=connect`・`result=denied`・`reason=peer_not_allowed` を同じ IP で 1 分に 1 行まで残す。`/diag` に `allowed_peers`・`peer_rejects`（拒んだ数）。
- **待ち受けの住所**: 設定 `listen_host` は文字列 1 つか、その並び。まだ機械に無い住所（ログイン直後の Tailscale など）も `IP_FREEBIND` で待ち受け、bind できない住所は落ちずに 10 秒ごとに再試行し、`/diag` の `warnings` に出す。TLS なしは全部が loopback か `trusted_tunnel` のときだけ。ControlDeck はピン留めのとき証明書の sha256 だけを照らす（ホスト名は見ない）ので、住所を変えても証明書は作り直さない。
- 鍵は `Authorization: Bearer <鍵>`。代理は sha256 だけ保存し（`api_key_sha256`）、鍵の値をログ・応答に出さない。鍵が無い・違うは **401**。`/health`・`/status` も同じ（鍵なしで読める口は無い）。ControlDeck の probe（`nodes.py` の `probe` → `auth_headers`）も `/models`・`/health`・`/status` の全部に `Authorization` を付けて呼ぶ（2026-12-19 確認）。
- **ペア済み** = ControlDeck の登録に鍵があり、https なら証明書の sha256 を固定している（http は Tailscale・WireGuard・loopback）。遠隔の操作（4 節）はペア済みのノードだけ（ControlDeck の `node_ops.paired`）。RunPod などの外部の GPU は対象外。
- 鍵の回し替え: 代理で `nodeagent.py genkey` → 新しい鍵を ControlDeck の登録へ（宛先・鍵を変えると手元の昇格は取り消され、もう一度の明示が要る）。証明書の回し替え: 代理の `node.crt`・`node.key` を消して起こし直す → 新しい sha256 を登録へ。期限は `/diag` の `cert.not_after`。

## 2. 状態の口（芯が答える。常に動く）
| 道 | 応答 |
|---|---|
| `GET /health` | 使えるとき 200 `{"status":"ok","busy":false}`。busy のとき 503 `{"status":"busy","busy":true,"reason":...,"game":...}`＋`X-Node-Busy: <reason>` |
| `GET /status` | 下の形（`schema: "controldeck-node/1"`） |
| `GET /v1/models` | 置いてある全部（`loaded` の印つき）。busy のときは 503 |
| `* /v1/*` | 手元の llama-swap へ中継。busy のとき 503 `{"error":{"type":"node_busy","code":<reason>},"status":{...}}`＋`X-Node-Busy`。切り替え直後の別のモデルは 503 `busy_switching`。ストリームの途中で止めたときは `data: {"error":{"type":"node_busy","code":<reason>}}` を流して閉じる |
| `GET /control/events?after=<ts>` | 出来事（3 節）。`{"events":[...],"version":...}`。最大 100 件 |
| `POST /control/disable`・`/control/enable` | 手動の「使わない」 |

`/status` の形:
```json
{"schema":"controldeck-node/1",
 "node":{"id":"steamos-pc","kind":"steamos-vulkan","agent_version":"0.2.0"},
 "busy":false, "reason":null, "since":null, "resume_at":null, "game":null, "manual_disabled":false,
 "gpu":{"vendor":"amd","busy_percent":3,"vram_used_mb":9000,"vram_total_mb":16384},
 "server":{"state":"running","pid":4242,"loaded":["qwen-14b"],"available":["qwen-14b","gemma-12b"],
           "slots":{"total":2,"in_use":0},"missing":[],"last_error":null},
 "switching":null, "switch_cost":{"seconds":60,"hold_seconds":300,"hold_until":null},
 "inflight":0, "ops":["diag","events","power","update","rollback","logs","models"], "time":1700000000.0}
```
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
| `lkg`（`lkg`） | 最後に正常だった版の印を付けた | 掲示板 |
| `power`（`action`・`force`）・`power_failed`（`action`・`detail`） | 電源の操作を受けた・断られた（polkit・Steam の抑止など） | 掲示板。failed は通知 |
| `model_added`・`model_removed`（`model`） | モデルの登録・消去 | 掲示板 |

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

`upstream.mode=controldeck` のときの `/control/models`: `GET` は `{"models":[{"id","loaded","source":"controldeck"}],"disk":null,"vram_total_mb"}`、`load` はゲートウェイの `/models/{m}/load` へ頼む（202。名前は英数字と `._:-`）、
`add`・`remove`・`unload` は **409 `unsupported`**（`{"error":{"type":"refused","code":"unsupported"}}`。モデルの登録・消去・解放は ControlDeck 側の仕事）。`refusal_codes` に `unsupported` を足した。

更新の署名: manifest は `{"name":"controldeck-node-agent","version","sha256","size"}` を並べ替えた 1 行の JSON。署名は manifest のバイト列への Ed25519（base64）。
代理は**いま入っている版の install.sh に固定した公開鍵**（`PUBLIC_KEY_B64`）で確かめる（送られてきた鍵は使わない）。
開発用（署名なし）は、版に `dev` を含み、代理の設定 `remote_ops.allow_dev_unsigned: true` の機械だけ（既定は切）。

## 5. 診断（`GET /diag`。`schema: "controldeck-node-diag/1"`）
`version`・`current`・`previous`・`lkg`（最後に正常だった版）・`bad_versions`（ループで戻した版）・
`restarts`（`starts_24h`・`crashes_24h`・`recent`・`child`〔子の起こし直しの時刻と理由〕・`child_paused_until`）・`child`（`/status` の server）・
`gpu`（`/status` の gpu＋`temp_c`）・`disk`（ホーム・models_dir・状態の空き）・`memory`（`available_mb`・`total_mb`・`unit`〔cgroup の current・high・max〕・`core_rss_kb`・`ops_rss_kb`）・
`parts`（起きている部品と RSS: `core`〔常に〕・`ops`〔診断の処理〕・`llama-swap`・`llama-server`〔モデルごと〕）・
`gaming`・`busy`・`reason`・`game`・`errors`（`last_error`・`recent`〔最近の異常の出来事〕・`update`〔最後の更新の記録〕・`recovery`〔guard.sh の最後の記録 recovery.json。`event`・`reason`・`trial`・`detail`〕）・
`stream_source`（配信の判定の出どころ: `judged_by` は `activity`〔SteamShine の状態の口〕・`serverinfo`・`proc`〔/proc のゲーム検出〕・`none`〔SteamShine が動いていない・見ていない〕、`steamshine_running`、
`activity` と `serverinfo` それぞれの `last_try_at`・`last_ok_at`〔最後に読めた時刻〕・`last_error`〔読めなかった理由の符号: `http_<コード>`・`bad_json`・`bad_schema`・`bad_http`・`timeout`・`unreachable`・`error`〕）・
`clock`（`time`・`ntp_synced`。ControlDeck は自分の時刻と比べられる）・`cert`（`not_after`）・`uptime_s`・`threads`・`ops_running`・`warnings`（`--mlock`・`--no-mmap`・`ttl=0`・SteamShine の口との重なり・モデルが無い・llama-swap／llama-server が無い）・`ops`。`upstream`（`mode`・`healthy`・`profile`）も入る。`upstream.mode=controldeck` のときの警告は、ゲートウェイが読めないことと SteamShine の口の重なりだけ（モデル・llama-swap が無い警告は出さない）。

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
- 代理はメインサーバーの宛先・鍵・掲示板の鍵を持たない（向きは ControlDeck → 代理だけ）。
- 守る資料の扱い（trust=home_lan）は ControlDeck の判定（`nodes.effective_trust`）が決める。代理は資料の区分を知らない。
