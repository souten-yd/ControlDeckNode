# ノードの代理（node-agent）— SteamOS のゲーム用 PC を ControlDeck の推論ノードにする

根拠: 利用者 2026-12-03「steamOS を積んだ推論 PC を API 化してほしい。ゲーム中を判断して利用をやめたり、中断してほしい」「API の PC 側はモデルの切り替え機能が必要」。
ゲーム用 PC は**使えるときだけ**ノード。ゲームが始まったら新しい依頼を断り、走っている推論を中断して GPU を空ける。

> 司令塔は `/health`・`/status` を読む。フルの ControlDeck のノードは同じ語・同じ入れ子の状態を `GET <base>/node`（ゲートウェイの鍵）で返す（docs/implementation-status.md 2026-12-05）。

## 構成
```
ControlDeck ゲートウェイ ──(鍵つき・TLS か WireGuard/Tailscale の中)──> nodeagent.py（外への口は 1 つ）
                                                                     ├ /status /health /control/* : 自分で答える
                                                                     ├ /v1/models : 置いてある全部（loaded の印つき）
                                                                     └ /v1/*      : 127.0.0.1 の llama-swap ─> llama-server（モデルごと）
```
- 標準ライブラリだけの Python（SteamOS 標準の python3 で動く。追加の pip なし）。TLS の証明書だけ `openssl` の CLI で初回に作る（SteamOS に入っている）。
- **モデルの切り替えは llama-swap（MIT・Go の単一バイナリ）に任せ、自前で書かない**。代理は鍵・TLS・ゲーム中の判断・busy・保つ時間だけを持つ。
- 入れる先は全部 `$HOME` の下（`~/controldeck-node`・`~/.config/controldeck-node`・`~/.local/share/controldeck-node`）。OS の領域（/usr）は触らない。

### llama-swap を使う判断（比べた結果）
| 観点 | llama-swap | 自前 |
|---|---|---|
| SteamOS で動くか | Go の単一バイナリ（linux_amd64）。OS の領域へ入れず `~/controldeck-node/bin` に置くだけ。Docker は不要 | 同じ |
| 設定の形 | `models:` にモデルごとの `cmd`（`${PORT}` を自動割り当て）・`ttl`・`matrix`（複数同時）。代理が YAML を生成する | 台帳を自作 |
| 切り替え | リクエストの `model` を見て上流を入れ替える（既定は 1 つだけ載せる）。`POST /api/models/unload` で全部外せる | 起動・停止・待ちを自作 |
| ゲーム中の全部止め | 代理が `/api/models/unload` → llama-swap のプロセスグループごと TERM/KILL。**llama-swap は「ゲーム中の判断」を持たないので、代理が外から止める形で組み合わせられる** | — |
| 足りない所 | 「切り替え直後は保つ」「busy」「鍵」は無い → 代理が持つ（/running を見て読み込みの変化を記録） | — |
- 未確認（実機で確かめる）: `/running` の返事の形（代理は `{"running":[{"model","state"}]}` と配列の両方を許す）、llama-swap が子の llama-server を同じプロセスグループに置くか（置かなくても unload が先に走る。残りは `/status` の `gpu.vram_used_mb` で見える）。
- 出典: llama-swap https://github.com/mostlygeek/llama-swap ・ SteamOS の読み取り専用と更新で消える点（steamos-readonly・RAUC）https://github.com/icedream/steamos-permanent-mods ・ https://github.com/ValShaped/rwfus ・ user の systemd と lingering https://wiki.archlinux.org/title/Systemd/User ・ reaper https://github.com/sonic2kk/steamtinkerlaunch/wiki/Steam-Reaper ・ llama.cpp の Vulkan の作り https://github.com/ggml-org/llama.cpp/discussions/10879 ・ amdgpu の sysfs https://docs.kernel.org/6.17/gpu/amdgpu/driver-misc.html 。公式に仕様の無い所（`SteamLaunch AppId=` の形・gpu_busy_percent・distrobox の有無）は実機で確かめる。

## GPU と Mesa（RX 9070 XT・RDNA4・gfx1201・16GB 用）
- **既定は Vulkan 版の llama.cpp**（SteamOS の Mesa の RADV を使う。ROCm の導入が要らず、OS の領域も触らない）。`kind` は `steamos-vulkan`。
- **SteamOS の版が要る**: 調べた範囲では SteamOS 3.7.x はカーネル 6.11 で RDNA4 に未対応（3.7 では動かなかった報告）、**3.8.0 以降（カーネル 6.16・Mesa 25.2）で RX 9000 番台が動く**。RDNA4 の RADV は Mesa 25.0 で入り、25.1.x に RADV の不具合があって 25.1.3 以降を勧める報告がある。
  出典: https://www.pcgameshardware.de/SteamOS-Software-258049/Specials/Die-neueste-Version-auf-dem-Gaming-PC-installieren-1488943/ ・ https://www.pcgameshardware.de/Radeon-RX-9070-XT-Grafikkarte-281023/News/Linux-Support-mit-Mesa-25-1466651/ ・ https://www.pcgameshardware.de/Grafikkarten-Grafikkarte-97980/News/Linux-Update-Mesa-25-1-3-Radeon-RX-9000-1474744/ ・ https://steamcommunity.com/discussions/forum/10/532101539722958901/ ・ https://gamingonlinux.com/2026/05/steamos-3-7-25-and-3-8-5-beta-released-bug-fixes-and-better-dgpu-video-memory-management 。
  SteamOS の各版の Mesa の版そのものは一次資料で確かめられなかった（実機で `vulkaninfo --summary` の driverInfo が Mesa 25.1.3 以上か確かめる）。
- 足りないときの対処（どれも OS の領域を書き換えない）: ①SteamOS のベータ／プレビュー（3.8 以降）へ上げる ②distrobox/podman の新しい Arch コンテナの中で Mesa を新しくして llama.cpp をそこで動かす（GPU は /dev/dri を渡す。代理は外のまま、`swap.binary`/`llama.binary` をコンテナ経由の起動スクリプトにする）③flatpak の Mesa（org.freedesktop.Platform.GL）は Flatpak アプリ用で、llama.cpp を flatpak の中に置く場合だけ。いずれも実機で確かめていない。
- **ROCm は任意**（SteamOS に標準では無い。distrobox の中の ROCm 版 llama.cpp。`kind: steamos-rocm`）。推論 PC（同じ gfx1201 の R9700）で、**ROCm の fp32 の行列の計算が M > 2^19 で黙って壊れる**既知の問題があるので、ROCm を選ぶなら **bf16（または fp16）で計算させる**（fp32 の GEMM を避ける）。Vulkan にはこの問題は無い見込み（未確認）。
- `install.sh plan` は GPU（/sys の vendor・device id）を検出して表示し、16GB 向けのモデルの案を出す。

## 入れ方（ゲーム用 PC で。root では動かさない）
配るのは**署名つきのパッケージ**（GitHub の別の Release `node-agent-v<版>`。ControlDeck 本体の「最新の Release」には出ない）。
中身は実行に要るものだけ（`nodeagent.py`・`gamedetect.py`・`install.sh`・`README.md`・`VERSION`）。試験・packaging は入っていない。

### 1 行で取って・確かめて・入れる
```
V=0.1.0; B=https://github.com/souten-yd/ControlDeck/releases/download/node-agent-v$V; D=$(mktemp -d) && cd "$D" \
 && for f in controldeck-node-agent-$V.tar.gz{,.manifest.json,.manifest.sig} SHA256SUMS install.sh; do curl -fsSLO --proto '=https' "$B/$f"; done \
 && sha256sum -c SHA256SUMS && bash install.sh install-pkg controldeck-node-agent-$V.tar.gz --host <待ち受けの IP> --port 8791
```
- `sha256sum -c` が SHA256SUMS（tar.gz と install.sh）を照らす。続く `install-pkg` が **Ed25519 の署名**（`install.sh` に固定した公開鍵。`openssl` の CLI で確かめる。pip なし）と manifest の sha256・サイズを確かめ、1 つでも合わなければ何も置かずに止まる。
- 公開鍵は `install.sh` の `PUBLIC_KEY_B64`。**取ってきた install.sh を信じ切らず、この README・Release のノートに書いた値と見比べる**: `grep ^PUBLIC_KEY_B64 install.sh`（鍵を作った後にここへ値を書く。空の間は署名なしを断る）。
- 展開先: `~/controldeck-node/releases/<版>/`。`current`（今の版）・`previous`（前の版を 1 つ残す）のリンク。unit は `current` を見る。
- **版を上げても残る**: 設定 `~/.config/controldeck-node/config.json`・鍵（保存は sha256 だけ・作り直さない）・証明書 `~/.local/share/controldeck-node`・`bin`・`llama.cpp`・`models`。初回だけ鍵を 1 度表示する。
- 動いていれば入れ替えたあと自動で起こし直す。動いていなければ、llama-swap・llama-server・モデルが揃っているときだけ起こす。
```
~/controldeck-node/current/install.sh rollback      # 前の版へ戻す（もう一度で元へ）。起こし直す
~/controldeck-node/current/install.sh status | version
~/controldeck-node/current/install.sh uninstall [--purge]   # 代理と unit を消す（設定は残す。--purge で全部）
~/controldeck-node/current/install.sh verify <tar.gz>       # 確かめるだけ
./install.sh plan                                           # llama.cpp・llama-swap・モデルの取得の手順（表示だけ）
CONTROLDECK_ALLOW_FETCH=1 ./install.sh fetch <llama.cpp の zip の URL> <llama-swap の tar.gz の URL>   # 利用者の許可を得てから
```
- 展開済みのフォルダ（リポジトリの `node-agent/`）から署名なしで入れる開発用: `./install.sh install ...`。公開鍵が空の install.sh で署名なしを試すだけなら `CONTROLDECK_NODE_ALLOW_UNSIGNED=1`（SHA256SUMS の照合だけ・警告つき）。
- **取得とモデルの転送は利用者の許可を得てから**。推論 PC から LAN で写す（`rsync -avP`）・外から取る（Hugging Face の公開モデルだけ）手順は `plan` に出る。
- 起動は `systemd --user`（`WantedBy=default.target`）。`loginctl enable-linger` で Game Mode（gamescope-session の自動ログイン）でも起動時から動く。失敗したら Game Mode のログイン後に起動する。
- 設定は `~/.config/controldeck-node/config.json`（0600）。主な項目: `listen_host/listen_port`・`tls`（`self-signed` か `off`。`off` は loopback か `trusted_tunnel: true`＝WireGuard/Tailscale の中のときだけ許す）・`resume_delay`（既定 120 秒）・
  `swap.hold_seconds`（既定 300 秒）・`swap.preload`・`swap.extra_yaml`（matrix で複数同時に載せる）・`models_dir`・`models`・`llama`・`game`（`ignore_app_ids`・`extra_game_patterns`・`fdinfo`）。
- ControlDeck へ登録する値: URL（`https://<IP>:8791`）・鍵・証明書の sha256（固定）・`kind`（steamos-vulkan / steamos-rocm / linux-cuda）・`trust: home_lan`。

## パッケージを作る・Release する（開発側）
版は `nodeagent.py` の `__version__` の 1 か所だけ（書き換えてコミットしてから）。
```
./deck.sh node-agent package [--version X]                 # dist/node-agent/ に tar.gz・SHA256SUMS・install.sh・manifest・署名。鍵が無ければ署名なしで作り警告（Release には使えない）
./deck.sh node-agent package --release [--notes F] [--dry-run]   # 署名ありだけ。gh release create node-agent-v<版> -R souten-yd/ControlDeck --latest=false（本体の最新を奪わない）
```
- 作りは再現できる（並び・時刻・持ち主を固定）。署名は manifest（`{"name","version","sha256","size"}` を並べ替えた 1 行の JSON）への Ed25519（base64）。Add-on（Noesis の `sign.py`・`release_bundle.py` の署名の確認）と同じやり方で、署名のあとに `install.sh` の公開鍵で検証し、鍵の取り違えなら失敗にする。
- **署名の鍵**（2026-12-03 に利用者の許可を得て作成。中身は読まない・出さない。公開鍵 `+/bIMf0ynP9A86jhaJn+wZmV4TYEdcpnri9rHwjvOQQ=`）: 置き場は他の鍵と同じ `~/.keys/node-agent-release.pem`（0600。`NODE_AGENT_SIGNING_KEY` で変えられる）。作り方: `umask 077; openssl genpkey -algorithm ed25519 -out ~/.keys/node-agent-release.pem`。
  公開鍵（秘密ではない）の base64 は `openssl pkey -in ~/.keys/node-agent-release.pem -pubout -outform DER | tail -c 32 | base64` で出せる。それを `install.sh` の `PUBLIC_KEY_B64` と、この README に書いてコミットする。ControlDeck の `trusted-catalog.json` には入れない（Add-on ではなく、本体が取り込む物ではないため）。

## 確かめ方
```
curl -sk -H "Authorization: Bearer <鍵>" https://<IP>:8791/status | python3 -m json.tool
curl -sk -H "Authorization: Bearer <鍵>" https://<IP>:8791/v1/models
~/controldeck-node/current/install.sh status
```
鍵なしは 401。ゲームを起動して `/status` が `busy: true, reason: "gaming"` になり、VRAM が空くことを見る。

## ゲーム中の動き
判断（2 秒ごと。`gamedetect.py`）:
1. 「ゲーム中」= `reaper SteamLaunch AppId=<数> -- ...` が生きている（Steam は全てのゲームを reaper 経由で起こす）。Steam のライブラリ画面・ダウンロード・常駐（steam・steamwebhelper）は reaper SteamLaunch を作らないので**ゲーム中にならない**。
2. Steam の道具の AppId（Proton・Steam Linux Runtime・再頒布物）とゾンビ（状態 Z）は数えない（`ignore_app_ids` で足せる）。
3. 2 回続けて見えたら確定（`enter_polls`。一瞬の起動の取り違えを防ぐ）。
4. 任意: Steam 以外のランチャー（`extra_game_patterns` の正規表現）・GPU の VRAM を一定以上持つプロセス（`fdinfo.enabled`。gamescope・Xorg・Steam などの合成側は除く。既定は切）。
5. GPU の使用（AMD の `/sys/class/drm/card*/device/{gpu_busy_percent,mem_info_vram_*}`・NVIDIA の `nvidia-smi`）は判断ではなく `/status` に出す。

確定したら: (a) `/health`・`/status` を busy（`reason: gaming`・AppId）にし、新しい依頼を 503（`X-Node-Busy: gaming`）で断る (b) 走っている依頼の上流を切り、ストリームには `data: {"error":{"type":"node_busy","code":"gaming",...}}` を流して閉じる (c) llama-swap を unload → 止めて VRAM を空ける。**ゲーム中はモデルの切り替えもしない（全部止める）**。
ゲームが消えて `resume_delay`（既定 120 秒）待ち、llama-swap を起こし直す。`swap.preload` があればそのモデルの読み込みが済むまで `reason: loading` の busy。済んだら busy を外す。
手動の「使わない」: `POST /control/disable`（`/control/enable` で戻す）か、`~/.local/share/controldeck-node/disabled` というファイル 1 つ（`reason: manual`）。

## モデルの切り替え（ControlDeck の「呼ばれたらロード」に合わせる）
- `/v1/models` は置いてある全部（`models_dir` の `*.gguf`＋設定の `models`）を返し、読み込み済みに `loaded: true`。`/status` の `server.loaded`・`server.available`。
- 依頼の `model` が読み込まれていなければ llama-swap が今のモデルを外して読み込み直す。切り替え中の依頼は待たせる（上限 `swap.switch_wait`＝600 秒。超えたら 504・`X-Node-Busy: switching`）。`/status.switching` に切り替え先。
- 切り替えた直後は `swap.hold_seconds`（既定 5 分）保つ。その間の**別のモデル**の依頼は 503・`code: busy_switching`・`X-Node-Busy: switching`・`Retry-After`（開始前なので、ゲートウェイは別のノードへ回せる）。`/status.switch_cost`（`seconds`・`hold_seconds`・`hold_until`）で事前に分かる。
- 複数同時に載せたいとき（VRAM が足りる場合）は `swap.extra_yaml` に llama-swap の `matrix` を書く（読み込み済みが複数ならどれも切り替えにならない）。新しい *.gguf は llama-swap の再起動（ゲーム後の復帰・手動の再起動）で一覧に入る。

## /status の形（ゲートウェイの班と合わせる契約。`schema: "controldeck-node/1"`）
```json
{"schema":"controldeck-node/1",
 "node":{"id":"steamos-pc","kind":"steamos-vulkan","agent_version":"0.1.0"},
 "busy":true, "reason":"gaming|manual|loading|server_down|null", "since":1700000000.0, "resume_at":1700000120.0,
 "game":{"app_id":"1245620","name":"ELDEN RING","source":"reaper","pids":[1234]},
 "manual_disabled":false,
 "gpu":{"vendor":"amd","busy_percent":37,"vram_used_mb":2048,"vram_total_mb":16384},
 "server":{"state":"stopped|starting|running|stopping","pid":null,"loaded":["a"],"available":["a","b"],
           "slots":{"total":2,"in_use":0},"last_error":null},
 "inflight":0, "switching":null,
 "switch_cost":{"seconds":60,"hold_seconds":300,"hold_until":1700000300.0}, "time":1700000000.0}
```
- `/health`: 使えるとき 200 `{"status":"ok","busy":false}`、busy のとき 503 `{"status":"busy","busy":true,"reason":...,"game":...}`＋`X-Node-Busy`。`/v1/models` も busy のときは 503。
- 依頼の拒否は 503 `{"error":{"type":"node_busy","code":"gaming|manual|loading|server_down|busy_switching"},"status":{...}}`。**ゲートウェイは「busy なら振らない」「開始前の 503（X-Node-Busy）は次のノードへ」「ストリーム中の node_busy は再送しない・利用者へ中断を返す」を前提にする**。
- 全て `Authorization: Bearer <鍵>` が要る（無い・違うは 401）。鍵は sha256 だけ保存し、ログに出さない。

## 守る資料
守る資料（規格・未公開特許）を載せてよいのは、**家の LAN・鍵あり・暗号化した通信（自己署名 TLS の固定か WireGuard/Tailscale の中）で、利用者が「自分の機械」と明示して登録した（trust=home_lan）**ノードだけ。TLS なしで外へ聞く設定は起動時に断る。モデルの KV・ログ・ディスクは自分の機械に残る前提。ゲーム中に守る資料の依頼が来ても、他へ回さず待つか失敗にする（クラウドへ逃がさない）。

## 消し方
```
~/controldeck-node/current/install.sh uninstall            # 代理と unit を消す（設定・証明書・モデルは残す）
~/controldeck-node/current/install.sh uninstall --purge    # ~/controldeck-node・設定・状態を全部消す
```
## 試験
`./deck.sh tests run` の `backend/tests/test_node_agent.py`（この機械で /proc・/sys の模擬の木と模擬の上流を使う。ゲーム用 PC には触れない）。
