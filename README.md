# ノードの代理（node-agent）— SteamOS のゲーム用 PC を ControlDeck の推論ノードにする

根拠: 利用者 2026-12-03「steamOS を積んだ推論 PC を API 化してほしい。ゲーム中を判断して利用をやめたり、中断してほしい」「API の PC 側はモデルの切り替え機能が必要」。
ゲーム用 PC は**使えるときだけ**ノード。ゲームが始まったら新しい依頼を断り、走っている推論を中断して GPU を空ける。

> 約束（API・鍵・証明書・出来事・診断の形）の正本は [CONTRACT.md](CONTRACT.md)。開発の決まりは [AGENTS.md](AGENTS.md)。
> 司令塔は `/health`・`/status` を読む。フルの ControlDeck のノードは同じ語・同じ入れ子の状態を `GET <base>/node`（ゲートウェイの鍵）で返す（docs/implementation-status.md 2026-12-05）。

## 構成
```
ControlDeck ゲートウェイ ──(鍵つき・TLS か WireGuard/Tailscale の中)──> nodeagent.py（外への口は 1 つ）
                                                                     ├ /status /health /control/* : 自分で答える
                                                                     ├ /v1/models : 置いてある全部（loaded の印つき）
                                                                     └ /v1/*      : 127.0.0.1 の llama-swap ─> llama-server（モデルごと）
```
- 標準ライブラリだけの Python（SteamOS 標準の python3 で動く。追加の pip なし）。TLS の証明書と署名の確認は `openssl` の CLI（SteamOS に入っている）。
- **常に動くのは芯だけ**（`nodeagent.py`: 受付・鍵・健康確認・ゲーム／配信中の判断・子の見張り・watchdog）。電源・更新・戻し・ログ・診断・モデルの管理は、要求のたびに `agentops.py` を別のプロセスで起こして終われば閉じる（必要時起動）。起動の見張りとループの戻しは `guard.sh`（版のフォルダの外）。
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
配るのは**署名つきのパッケージ**（このリポジトリ souten-yd/ControlDeckNode の Release `v<版>`。ControlDeck 本体の Release とは別）。
中身は実行に要るものだけ（`nodeagent.py`・`gamedetect.py`・`agentops.py`・`guard.sh`・`install.sh`・`README.md`・`CONTRACT.md`・`VERSION`）。試験・packaging は入っていない。

### 1 行で取って・確かめて・入れる
```
V=0.1.0; B=https://github.com/souten-yd/ControlDeckNode/releases/download/v$V; D=$(mktemp -d) && cd "$D" \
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
- 展開済みのフォルダ（このリポジトリの直下）から署名なしで入れる開発用: `./install.sh install ...`。公開鍵が空の install.sh で署名なしを試すだけなら `CONTROLDECK_NODE_ALLOW_UNSIGNED=1`（SHA256SUMS の照合だけ・警告つき）。
- **取得とモデルの転送は利用者の許可を得てから**。推論 PC から LAN で写す（`rsync -avP`）・外から取る（Hugging Face の公開モデルだけ）手順は `plan` に出る。
- 起動は `systemd --user`（`WantedBy=default.target`）。Game Mode（gamescope-session の自動ログイン）でログインすると user の systemd が立ち、そこで動く（SteamShine と同じ）。
  **lingering は既定で有効にしない**（有効にすると SteamShine など同じ利用者の unit もログイン前に起きてしまう。SteamShine は linger を使わない決まり）。ログイン前から動かしたいときだけ `--linger`（steamshine.service があれば有効にしない）。
- 入れるとき（設定がまだ無いとき）、待ち受けの口と llama-swap の口（8792）が SteamShine の口と重なる・ほかの物が使っていると止まる（`--port` で別の口）。
- 設定は `~/.config/controldeck-node/config.json`（0600）。主な項目: `listen_host`（文字列 1 つか、その並び。例 `["127.0.0.1","100.126.135.93"]`。まだ無い住所も `IP_FREEBIND` で待ち受け、bind できない住所は落ちずに 10 秒ごとに再試行して /diag の warnings に出す）/`listen_port`・`allowed_peers`（許す接続元の CIDR の並び。空は絞らない・loopback は常に許す。許していない接続元は TLS の握手の前に閉じ、監査に `connect denied` を同じ IP で 1 分に 1 行まで残す。/diag に `allowed_peers`・`peer_rejects`）・`tls`（`self-signed` か `off`。`off` は loopback か `trusted_tunnel: true`＝WireGuard/Tailscale の中のときだけ許す）・`resume_delay`（既定 120 秒）・
  `swap.hold_seconds`（既定 300 秒）・`swap.preload`・`swap.extra_yaml`（matrix で複数同時に載せる）・`models_dir`・`models`・`llama`・`game`（`ignore_app_ids`・`extra_game_patterns`・`fdinfo`）。
- ControlDeck へ登録する値: URL（`https://<IP>:8791`）・鍵・証明書の sha256（固定）・`kind`（steamos-vulkan / steamos-rocm / linux-cuda）・`trust: home_lan`。

## Ubuntu の推論 PC に入れる（0.3.0〜。profile=linux）
SteamOS 以外の一般の Linux（Ubuntu・Debian・Fedora など）の推論 PC 向けの形。違いは「機械の性格」で、`profile`（`steamos` | `linux`）と `upstream.mode`（`llama-swap` | `controldeck`）の 2 つの設定で表す（CONTRACT.md 0 節）。
install.sh は /etc/os-release の ID が `steamos` なら steamos、それ以外は linux を選ぶ（`--profile` で上書き）。

| | profile=steamos（ゲーム用 PC） | profile=linux（推論 PC） |
|---|---|---|
| ゲーム・SteamShine の検出 | 入（ゲーム中は推論を止める） | 切（設定の `game.enabled`・`steamshine.enabled` で入にできる） |
| kind | steamos-vulkan・steamos-rocm | linux-rocm（/opt/rocm のある AMD）・linux-vulkan・linux-cuda（install.sh が GPU と環境から案を出す） |
| SteamOS 固有の話（steamos-readonly・atomic-update） | 出す | 出さない |

**どちらの上流をいつ使うか**
- **controldeck の中継（当面の推奨）**: 推論 PC で ControlDeck（既定 :8765）が Strata・Radiance（podman）・llama.cpp（ROCm）などのランタイムと GPU の取り合いを管理している間。
  代理は llama-swap も llama-server も起こさず、`/v1/*` の決まった口だけを ControlDeck のゲートウェイ（`http://127.0.0.1:8765/api/v1/llm/v1`）へそのまま中継する。取得するものは無く、GPU を取り合わない。
  入れ方: `install.sh install --upstream controldeck`（設定に `"profile":"linux","upstream":{"mode":"controldeck"}` が入る。`upstream.url` で宛先を変えられるが loopback の http だけ）。
  ゲートウェイは loopback で `X-Requested-With: ControlDeck` の付いた依頼には鍵を求めない（ControlDeck の `security/localhost.py`。この見出しが無いと 401。代理が付ける）ので上流の鍵は持たない。外への口（鍵・TLS・/health・/status・/diag・/control/*）は今までどおりで、依頼者の Authorization は上流へ渡さない。
  **手元の LLM だけを出す**: ゲートウェイはクラウド（`cloud:` の OpenRouter など）や RunPod へも転送できる。代理は中継する依頼に機密の印（`X-Control-Deck-Confidential: 1`）を付けてゲートウェイにクラウドと RunPod を断らせ、`/v1/models` から `cloud:` を外し、`cloud:` の依頼を 403 `local_only` で断る。司令塔がこのノードを「手元」（trust=home_lan）として守る資料を送っても、ここからクラウドへ出ない。
  `/control/models` は一覧と load（ゲートウェイの `/models/{m}/load`）だけ。登録・消去・解放は 409 `unsupported`（ControlDeck 側で行う）。
  **0.8.0 以上が要る**: ControlDeck は v0.454 から HTTP/1.0 の要求を手元とみなさない（401）。0.7.2 までの代理は 1.0 で話すので、`server_down` になって `/v1/*` を全部断る。0.8.0 は 1.1 で話す。
  **Add-on の貸し借り**（`/v1/lend/*`）も通す。待つ要求は 128 本まで・1 回の本文は 8 MiB まで（超えたときの答えは CONTRACT.md 0.1 節）。ゲーム中・使わない設定の間は断るが、取り消しだけは通す。
- **llama-swap（従来の形）**: 将来、司令塔を Mac mini へ移して推論 PC が API サーバだけになったあと。代理が ROCm か Vulkan の llama.cpp を llama-swap 経由で動かす（取得の手順は `install.sh plan`）。
  ControlDeck のランタイムが GPU を持っている間は使わない（取り合いになる）。

**確かめた事実と推測**（2026-12-19）
- 確かめた: ゲートウェイの口と loopback の認証の扱いは ControlDeck の `backend/app/models_mgmt/gateway.py`・`security/localhost.py` を読んだ。偽のゲートウェイでの中継・SSE・断り・/status は試験で確かめた。
- 実機（2026-12-19・推論 PC の Ubuntu 24.04・本番の ControlDeck を上流に・127.0.0.1:18791 で一時に起動）: /status（upstream.healthy=true・loaded に Strata のモデル）・/v1/models・鍵なしは 401・決まっていない口は 404・チャットの中継（SSE）を確かめた。
  このとき見つけて直した: ① X-Requested-With が無くゲートウェイが 401 を返した ② 中継した一覧に `cloud:` のモデルが混じっていた（守る資料がクラウドへ出る道）。
- 推測（Ubuntu の実機で未確認）: `ubuntu-rocm` を含む llama.cpp の配布ビルドがあるか（無ければ `-DGGML_HIP=ON -DAMDGPU_TARGETS=gfx1201` で作る。R9700 = gfx1201 は利用者の機械の情報）。
  user の systemd（linger 有効）で電源の操作が polkit に通るか（断られたら今までどおり `power_failed`。sudo は使わない）。一覧は docs/ISSUES.md。

## 6 桁のペア・機器と役割（0.4.0〜。CONTRACT.md 1.1・1.2 節）
- 手でコピーする鍵・指紋の代わりに、**代理の画面か CLI で出した 6 桁**を ControlDeck の「機械を追加」へ入れる（10 分・1 回だけ・5 回誤ると閉じる・同じ IP は 10 分に 8 回の誤りで 429）。
  開く: `python3 ~/controldeck-node/current/nodeagent.py pair [--role user|controller|primary]`（番号と短い指紋を表示。芯が動いていなければその旨を出して終わる）か、手元の画面（下）の「つなぐ」。窓・番号・保留の鍵は芯のメモリだけ。
- 機器ごとの鍵: `~/.local/share/controldeck-node/clients.json`（0600）。**今までの鍵は「既存の司令塔」（primary）として自動で引き継ぐ**（登録済みを切らない）。役割は `primary`（全部・1 台）・`controller`（状態・推論・診断・出来事の読み）・`user`（推論と状態だけ）で、窓を開くときに選ぶ（既定 user）。
  一覧・切る・主にする: `nodeagent.py clients | revoke <id> | promote <id>`（手元）、primary からの遠隔は `GET /control/clients`・`POST /control/clients/{id}/revoke|promote`。監査に `client_id`。
  `allow_introductions`（既定 true）と、一覧の `introduced_by`・`introduced_at` は次の版（紹介）のための欄。いまは画面に表示するだけ。
- 前提（Noesis の形と同じ）: 番号の候補は 100 万通り・窓の中の誤りは 5 回までなので、1 つの窓で当てられる確率は約 5/100 万。`allowed_peers` を広く（例 `192.168.68.0/22`・`100.64.0.0/10`）していても、守りは鍵・ピン・このペアの制限が中心になる。

## 手元の Web 画面（0.4.0〜。開いたときだけ起きる）
- アイコン（`~/.local/share/applications/controldeck-node.desktop`・「ControlDeck ノード」）か `xdg-open http://127.0.0.1:8794`。中身は日本語の 1 ページ: 「つなぐ」（6 桁と指紋を大きく出し残り時間を数える）・「今の状態」（使用中の理由・ゲーム・配信・GPU・モデル・再開までの残り・版・最後の明け渡し）・「つないである機器」（切る・主にする・紹介の許可の表示）。
- 作り: 芯とは**別のプロセス**（`webui.py`）。`controldeck-node-ui.socket` が `127.0.0.1:8794` だけで待ち、開かれたときに `controldeck-node-ui.service`（`MemoryMax=64M`）が起き、**使われない時間が 5 分続くと自分で終わる**（芯は何も読み込まない・画面が落ちても芯は影響を受けない）。芯とは ctl.sock だけで話す。
- 守り: 127.0.0.1 だけ・Host が `127.0.0.1:8794`／`localhost:8794` 以外は 403・書き換えは Origin と CSRF（ページに埋めた token＝SameSite=Strict の cookie＝header）・同じ機械の別の利用者の接続は 403（`/proc/net/tcp` の持ち主）・推論 PC 用の鍵は画面に使わない・外部の CDN なし・CSP は自分だけ。
- 実測（2026-12-19・開発機・Python 3.12・1 ページ読んだ後）: 画面のプロセス **VmRSS 21.0 MB（RssAnon 9.6 MB）**。開かれていない間は 0（プロセスが無い）。

## モデルごとのランタイム（0.5.0〜。llama.cpp か Strata。CONTRACT.md 2.2 節）
`models` の項目に `runtime`（既定 `llama.cpp`・`strata`）。strata の例（`control` は Strata の components/control/<版>、`run_config` は run config の JSON。どちらも絶対パス）:
```json
{"models": {"qwen4-35b-strata": {"runtime": "strata", "control": "/home/deck/strata/components/control/0.1.84", "run_config": "/home/deck/strata/run/balanced.json"}}}
```
代理が `<control>/python/bin/python3 serve/server.py --engine strata --config <run_config> --host 127.0.0.1 --no-api-key --offline --port ${PORT}`（cwd=control・env PYTHONPATH=control）を llama-swap の cmd に書く。STRATA_* の環境変数は run config の JSON の中で渡る。
口の引数の名前は設定 `strata.port_arg`（既定 `--port`）。`exe`・`args`・`env`（STRATA_・HIP_・ROCR_・HSA_ など許す名前だけ）を直に書く形も可。値に空白・引用符・改行・`$` があれば断る（shell を通さない）。
実機の数字（2026-12-19・Steam Deck・RX 9070 XT 16 GB・Qwen4-35B-A3B）: Strata Balanced 63.2〜63.8 tok/s（混ざり 1.7〜2.4）・llama.cpp Vulkan Q4_K_M 44.1 tok/s（4.0〜4.8）。読み込み 4.5〜8.1 秒。エンジンの RSS 22.5 GB（RssAnon 3.3 GB・ほかはファイルのページ）。止めてから VRAM の解放まで 0.42〜0.46 秒。
Strata が作った派生には作った機械の絶対パスが入っていて別の機械では動かない（docs/ISSUES.md #33）。

## モデルの取得と保存（0.7.0〜。CONTRACT.md 2.3 節）
推論 PC の model-share（読み取りだけ）から、必要なモデルを代理が自分で取りに行き、容量の上限の中で保っておく（手作業の rsync をなくす）。
- 住所は ControlDeck が送る（設定 › 計算の場所 › 各ノード）。手元の Web 画面（http://127.0.0.1:8794）の「モデルの保存」でも見られ・変えられ、共有の一覧から選んで取れる。
- 途中から再開（Range）・sha256 を照合してから置く（共有に計算済みが無いときは「照合なし」）・ゲーム中は止める（既定）・上限を超えたら古い順（固定・読み込み中・手で置いた物は消さない）。
- 作った機械の絶対パスが入った派生（Strata など。台帳 #33）は取る前に断る。GGUF（llama.cpp）と、絶対パスの無いフォルダ（Radiance の入れ物など）が対象。
- 0.7.2: 代理が作る llama-swap の設定の各モデルに `concurrencyLimit` を明示（slots×2・下限 10。設定 `swap.concurrency_factor`・`swap.concurrency_min`）。未指定だと llama-swap v284 はモデルごとに 10 で、TaleForge の並列 8 で 429 が 258 回返った（2026-12-20）。**llama-swap がこの項目を読むことは、手元に llama-swap のソース・文書が無く未確認**（実機・本番の v284 で確かめる）。
- 0.7.1: (1) 台帳に無い同名のファイル・フォルダが置き先にあれば断る（手で置いた物を上書きせず、台帳にも載せない）。(2) 設定の models が指している物（llama.cpp の file・radiance の model_dir・strata の control・run_config など。集めるのは `modelcache.config_refs` の 1 か所）は消さない。(3) 推論の依頼が走っている間は取得を待つ（既定。`infer_policy: throttle` と `infer_limit_mbps` で絞って取る）。(4) 取得の作業は CPU nice 19・IO ioprio idle（できなければ画面と job.json の `priority` に「unavailable: 理由」。NVMe の IO スケジューラが none だと idle は効かない場合があり、実機で未確認）。(5) 続きから取るときの進み具合の二重計上を直した。(6) フォルダの中に重み（.rad）が複数あるときは 1 ファイルずつ選べる（共通のファイルつき）。(7) `reserve_gb` の既定は 60（ゲームの分。手動の上限のときの取得の可否にも使う）。
- 実機の確かめ方: `curl -k -H "Authorization: Bearer <鍵>" https://<ノード>:8791/control/cache`（状態）。小さなファイルで 1 回通してから大きなモデルを頼む。

## radiance（podman のコンテナのランタイム。0.6.0〜。CONTRACT.md 2.2 節）
`models` の項目に `"runtime": "radiance"`。Radiance（公式の像を digest 固定）を rootless podman で動かし、llama-swap の下で起こす・外す。設定の例（`config` は Radiance の YAML で読むだけ。中身の `server.port` と `max-num-seqs` は項目の `port`・`slots` と同じ値にする）:
```json
{"models": {"qwen4-35b-radiance": {"runtime": "radiance",
   "image": "docker.io/stilldeadcode/radiance@sha256:b56da29bb34220667a785a6f0c576ab4ba8d5a371dfea884c1f62b3f79502c51",
   "model_dir": "/home/deck/radiance/models/qwen4-35b", "config": "/home/deck/radiance/conf/qwen4-35b.yaml", "port": 8100, "slots": 8}}}
```
```yaml
# /home/deck/radiance/conf/qwen4-35b.yaml（実機で動いた設定。model は /models/…）
server: {host: 0.0.0.0, port: 8100}      # コンテナの中。外へは 127.0.0.1:8100 だけ出る
models:
  - model: /models/qwen4-35b.rad
    tp: 1
    placement: expert_tiered
    host-pool-mib: 17408
    kv-cache-dtype: i8
    ngram-placement: disk
    max-model-len: 32768
    max-num-seqs: 8
    checkpoint-slots: 16
    num-speculative-tokens: 3
    draft-window: adaptive
    draft-depth0: on
memory: {gpu-headroom-mib: 512}
```
（YAML の項目名の正確な綴りは実機のセッションの設定を正とする。代理は `max-model-len`・`max-num-seqs`・`port` の 3 つだけ読む。）
代理が組む podman run: `podman run --pull never --rm --replace --name cdnode-radiance-<別名> -p 127.0.0.1:<port>:<port> --init --ulimit host --device /dev/kfd --device /dev/dri -v <model_dir>:/models:ro -v <configのフォルダ>:/conf:ro <image> --config /conf/<config>`（seccomp は既定のまま・shell なし）。
- **止め方**: 前面の podman（llama-swap の子）を殺すだけではコンテナが残るおそれがあるので、停止・明け渡しでは名前で `podman kill`（猶予なし）→ `podman rm -f` を必ず実行する。ttl の取り外しは llama-swap の `cmdStop`（名前の kill）と `--rm`。llama-swap を起こす前と代理の起動時に前回の残り（印のラベルと `cdnode-radiance-` の名前の両方が合う物だけ）を片付ける。
- **実機の数字**（2026-12-20・Steam Deck・RX 9070 XT 16 GB・SteamOS・rootless podman 6.0.2・Radiance 2.11.0・Qwen4-35B-A3B の iq6r-s-v4）: 合計 326.6 tok/s（並列 8。Strata は並列 1 で 70）。読み込み 9〜10 秒・VRAM 16.4 GB・RAM 約 15 GB 増・`podman kill` から VRAM の解放まで 0.31 秒。/health は 200。
- 並列数 `slots` は ControlDeck へ枠として伝える（`/status` の `server.model_slots`・`/v1/models` の `slots`）。llama-swap の `ttl` は他のモデルと同じ。像は先に `podman pull` で手元に置く（代理は勝手に取得しない。無ければ not_installed）。

## ゲーム・配信への明け渡し（0.4.0〜。目標: 開始から 2 秒以内に VRAM が空く）
- `reaper SteamLaunch` の印は 1 回で外す。推論の子がいる間だけ /proc を 0.5 秒おきに見る（`yield.scan_s`）。止め方: 依頼の中断 → unload（0.5 秒で打ち切り）→ SIGTERM → 1 秒で SIGKILL（子孫まで）。別のスレッドで行うので tick と watchdog は止まらない。
  検出→子の終了の秒は出来事 `child_yielded`・journal（`yield: …`）・`/diag` の `last_yield` に残る。**実機で測ってほしい**（試験は偽の子で 1 秒＋α を確かめただけ）。
- 電源の自動の操作（自動で眠らせる・切る）は**ない**（2026-12-19 に確認）。将来足すなら既定は無効にし、条件に状態の口の `power.safe` と人が使っていないこと（logind の IdleHint）を入れる。配信中は force でも断る。

## 常駐の作り（芯と必要時起動・メモリ）
- 芯は 1 本の selectors の輪（受付・TLS・中継・操作の処理の待ち）と見張りの 1 本だけ（接続ごとのスレッドは作らない）。http.server・http.client・dataclasses・pathlib・argparse を読まない（ssl・hashlib は要るときだけ）。起動の後に `gc.freeze()`（閾値は既定のまま＝ため込まない）。
- **中継のときのメモリ**（2026-12-28・推論 PC の Ubuntu・Python 3.12・TLS あり・controldeck。偽のゲートウェイの前に、本物の代理のプロセスを unit と同じ環境変数で起こした。MB）:

  | 場面 | 0.7.2 と同じ作り | 0.8.0 |
  |---|---|---|
  | 静か（RssAnon / VmRSS） | 8.5 / 20.6 | 8.5 / 20.7 |
  | 待つ要求 128 本（RssAnon / VmRSS） | 10.6 / 22.7 | 10.6 / 22.7 |
  | 63 MiB の会話の本文 1 つ（最大の VmRSS） | **241** | 88 |
  | その後（RssAnon / VmRSS） | 40.7 / 52.9 | 13.5 / 25.7 |
  | 受け取りが進まない相手 128 本（最大の VmRSS） | **162**（溜める量だけを前の 1 MiB にして測定） | 64 |

  太字は unit の `MemoryMax=128M` を超え、本番なら代理が落とされる。0.8.0 は本文から `model` だけを探し（`json.loads` は本文の約 3 倍を使う）、上流へ写さずに渡し、1 本ごとに溜める量を 256 KiB にし、空いたメモリを OS へ返す（unit の `MALLOC_TRIM_THRESHOLD_`。推論の子には渡さない）。
  待つ要求 1 本は約 17 KB と fd 2 つ。128 本が待つ間の CPU は 0.8%、`/health` は 14 ms。速さは 4 MiB の本文を 4 本同時で 914 MB/s、200 MB の受け取りで 3.2 GB/s（1 台の中。0.7.2 と同じ作りでは 771 MB/s・3.0 GB/s）。
- 実測（2026-12-19・開発機の Ubuntu の python3.12・TLS あり・子なし）: 芯の常駐 **VmRSS 約 25 MB = RssAnon（代理だけが持つ分）約 12.5 MB ＋ RssFile（libpython・libssl・libcrypto の共有の頁）約 12.5 MB**。スレッド 2 本。
  /status を読んだ後 +0.8 MB、/diag の後も芯は増えない（診断の処理は別のプロセスで約 15 MB・終われば 0）。前の版（http.server・接続ごとのスレッド）は 26.7 MB。
  **ssl を読み込んだあとの実測（2026-12-19）**: 実機（Steam Deck・SteamOS 3.9.5・Python 3.14.6・SteamShine 稼働中）は VmRSS 29.2 MB・RssAnon 15.8 MB。開発機（3.12・子なし）で ssl まわりだけを測った増え分（import のみ・通信なし）:
  `import ssl` だけで **VmRSS +6.1 MB（RssAnon +1.8 MB。残りは libssl・libcrypto の共有の頁）**。TLS で聞く（既定）なら、ssl は待ち受けの文脈のために起動時にどのみち読む（+6.0 MB / anon +1.6 MB）。
  変更前の状態の口の読み（`http.client`＋`ssl.create_default_context()`）は、TLS で聞く構成で更に **+3.1 MB（anon +2.7 MB）**、TLS なし（trusted_tunnel）の構成では ssl ごと **+9.0 MB（anon +4.3 MB）**。
  変更後（`socket`＋`ssl.SSLContext(PROTOCOL_TLS_CLIENT)` で HTTP/1.0 を 1 回送る。`http.client` を読まず、OS の CA の束も読まない）は、TLS で聞く構成で **+0.7 MB（anon +0.4 MB）**、TLS なしの構成で **+6.1 MB（anon +1.8 MB）**。
  つまり実機の 29.2 MB のうち、状態の口の読みのために余計だった分は約 3 MB（anon 約 2.5 MB）で、これを削った（3.14 での値は実機で測り直す: `packaging/measure_rss.py`）。
  **採らなかった案: ssl を読む子のプロセスを 2 秒ごとに起こす**。既定（TLS で聞く）では待ち受けのために芯が ssl を読むので芯は 1 MB も減らない。TLS なしの構成でも、python の起動（約 12 MB・数十 ms の CPU）を 2 秒ごとに繰り返す負荷の方が、常駐 +6 MB（SteamShine が動いているときだけ）より重い。
  **0.4.0 の実測**（同じ開発機・3 秒待ち）: 芯 VmRSS 約 27.4 MB（RssAnon 15.4 MB。0.3.1 は 25.2 MB・13.2 MB）。ペアの窓・機器の一覧・ctl.sock・明け渡しで約 +2 MB。スレッドは 2 本のまま（明け渡しの一時のスレッドはゲームの開始のときだけ）。
  **0.4.1 で適用（#28）**: unit の ExecStart をモジュール起動（`python3 -I -S -c "import sys; sys.path.insert(0, '<current の絶対パス>'); import nodeagent; sys.exit(nodeagent.main())" run --config …`）に変え、install が `compileall` で `releases/<版>/__pycache__` を作る。開発機（3.12）の RssAnon **15.9 → 7.9 MB**（VmRSS 28.2 → 20.2 MB）。実機（Steam Deck・Python 3.14）の測定は 17.9 MB → 1 回目（pyc なし）15.9 MB → 2 回目以降（pyc あり）9.7 MB。pyc は版のフォルダに書く（書けなくても起動は失敗せず、Python の版が変わっても次の起動で書き直す）。agentops（必要時起動の子）と webui も同じ起動にした（agentops は最大 RSS 14.1 → 12.2 MB・起動 20 → 16 ms、webui は RssAnon 9.9 → 9.5 MB でほぼ差なし）。test_memory の上限は RssAnon 12 MB・VmRSS 24 MB。
  SteamOS の python3 では未測定。測り方: `python3 packaging/measure_rss.py [秒]`（起こして待ち、VmRSS・RssAnon・RssFile・Threads と /diag の前後を表示）。
- 推論の部品: llama-swap の `ttl`（既定 600 秒）で使われないモデルを外して VRAM と RAM を返す（`swap.ttl`）。モデルは mmap で読む（`--no-mmap`・`--mlock` は既定で使わない。指定すると /diag の warnings に出る）。
  ゲーム・配信が始まったら llama-server と llama-swap を全部止める。空きメモリが `child.min_mem_available_mb`（既定 768 MB）を切ったら読み込み済みのモデルを外す（出来事 `memory_low`）。
- systemd の上限: 代理の unit に `MemoryHigh=64M`・`MemoryMax=128M`（芯＋操作の処理 2 本まで）。超えたら systemd が止めて起こし直し、guard.sh が異常として数える。
  **推論の子には上限を付けない**: 子は自分の scope（`systemd-run --user --scope`・`controldeck-node-swap-*`）に置き、代理の上限が効かないようにした。モデルの大きさで必要な量が変わり、上限で推論の途中に殺すより、ゲームで止める・ttl で外す方が使い心地を損なわないため（`child.memory_max` で付けられる）。
  user の unit で memory の上限が効くかは user@.service の Delegate しだい（実機で `systemctl --user show controldeck-node -p MemoryMax` と `/diag` の memory.unit で確かめる）。

## 遠隔の操作（ペア済みのメインサーバーから。CONTRACT.md 4 節）
- メインサーバーの画面（Settings →「推論の機械」）か `./deck.sh node <名前> …`（`status|diag|wake|suspend|poweroff|reboot [--force]|logs|deploy [--version X] [--dev]|rollback|models …`・`--json`）。
- 決まった操作だけ（任意のシェルを動かす口は無い）。**開発でシェルが要るときは、利用者が自分で用意する SSH を使う**（代理の口には入れない）。
- 電源: 利用者の権限の `systemctl suspend|poweroff|reboot`（sudo を使わない）。ゲーム中は `force` が要る（それでも Steam の抑止で断られることがある）。配信中（SteamShine）は force でも断る（遠くで遊んでいる人の画面を切らない。SteamShine の止め方の予算は 135 秒）。推論中は force で中断して強行。受けると推論を止めモデルを外してから実行する。
- 更新: メインサーバーが送ったパッケージを、いま入っている版の install.sh に固定した公開鍵で確かめ、`systemd-run` の一時の unit（代理の外）で `install.sh apply` が入れ替える。90 秒のうちに新しい版が起きなければ前の版へ戻す。SteamShine の Web の更新が走っている間・ほかの更新の間（flock）は断る。
  開発中の版: `./deck.sh node-agent package --dev`（版 `<版>-dev.<時刻>`・署名なし）→ `./deck.sh node <名前> deploy --dev`。**代理の設定 `remote_ops.allow_dev_unsigned: true` の機械だけが受ける**（既定は切）。
- 操作は両側の監査に残る（代理は `~/.local/share/controldeck-node/audit.jsonl`）。`remote_ops` の各項目（power・update・logs・models）で機械ごとに切れる。

## 自己回復（CONTRACT.md 6 節）
- 固まった: `WatchdogSec=60`。輪と見張りの両方が回っているときだけ `WATCHDOG=1` を送るので、どちらかが固まれば systemd が止めて起こし直す。
- 推論の子の異常（応答なしが 5 回・落ちた・読み込みの時間切れ・メモリの枯渇）: 子だけ起こし直す。10 分に 3 回を超えたら 10 分あきらめる（出来事 `child_giveup`→通知）。
- 再起動の繰り返し: 版ごとに「異常で止まった回数」（guard.sh の `run/running` の印が残ったままの次の起動）を数え、**10 分に 3 回で、最後に正常だった版（芯が 300 秒健康に回った版。`lkg`）へ設定の控え（`lkg-config.json`）ごと戻す**。戻した版は `bad-versions` に入り、自動では入れ直さない（明示の `--allow-bad` だけ）。
  unit に `RestartMode=direct`（systemd 254 以降。自動の再起動の途中では failed を経ず `OnFailure` が動かない）と `RestartPreventExitStatus=2`（設定の誤りの exit 2 は再起動を繰り返さない）を置いた。
  `OnFailure` の recover は `Result` を見て、「StartLimit に達した（start-limit-hit）」か「設定の誤り（exit-code・ExecMainStatus=2）」のときだけ動く（古い systemd は `RestartMode` を「知らない項目」の警告だけで無視し、失敗のたびに OnFailure が動くが、recover が Result を見て何もしない。`systemd-analyze verify` で警告だけで通ることを確かめた）。
  **戻すのは「試用中の版」だけ**（最後に正常だった版 lkg と違う版で、lkg が実在する）。試用中なら lkg へ設定の控えごと戻して起こし直す。前から入っている版・lkg が無いときは起こさず止めたままにし、`start_limit`（理由・詳細つき）を知らせる（理由は recovery.json と /diag の `errors.recovery`）。
  設定の誤りで止まるときは、代理が `run/config-error` に理由を残す（モデルが 0 個は誤りではない）。
- 戻しの仕組みは版のフォルダの外の `~/controldeck-node/guard.sh`（bash と coreutils だけ）にあり、**壊れた版のコードを読まない**。版のフォルダは current・previous・lkg の 3 つを残す。
- 知らせ方: 代理は出来事をディスクに残し、メインサーバーが健康確認のたびに `/control/events` で拾って掲示板と通知（node_alert）と selftest へ出す（向きはメインサーバー→代理だけ。代理はメインサーバーの宛先も鍵も持たない）。

## SteamShine と一緒に使う
SteamShine（souten-yd/SteamShine。Sunshine をもとにした SteamOS 向けの配信のホスト）と同じ PC に入れても重ならないようにした。
| 項目 | SteamShine | この代理 |
|---|---|---|
| 口 | 基準 47989 から -5・0・+1・+2・+9・+10・+11・+21（47984・47989〜47991・47998〜48000・48010）と mDNS 5353。`sunshine.conf` の `port` で動く | 8791（待ち受け）・8792（llama-swap・127.0.0.1。2026-12-19 の実機で 8081 は別の物が使用中だったので避けた）・llama-server は 5800 から（127.0.0.1）。設定の検査と install.sh が SteamShine の口（conf の port を読む）と使用中の口を断る |
| unit | `steamshine.service`・`steamshine-web-update.service`（一時）・`gamescope-session.service` の drop-in | `controldeck-node.service`・`controldeck-node-recover.service`・`controldeck-node-update-*`／`-rollback-*`（一時）・`controldeck-node-swap-*`（scope） |
| パス | `~/.config/steamshine`・`~/.local/share/steamshine`・`~/.local/state/steamshine`・`~/.local/bin/steamshine`・`$XDG_RUNTIME_DIR/steamshine` | `~/controldeck-node`・`~/.config/controldeck-node`・`~/.local/share/controldeck-node` |
| 配信中 | — | **ゲーム中と同じに扱う**（新しい推論を断り・走っている推論を止め・モデルを外す。reason=streaming）。SteamShine が動いているときだけ、**状態の口** `GET https://127.0.0.1:<conf の port+1>/api/steamshine/v1/host/activity`（loopback・認証なし・自己署名の証明書の検証を外す・1.5 秒の時間切れ・**1 秒ごと**（0.3.1。`steamshine.activity_poll_s`。loopback で約 0.03 秒。状態の口が読めている間だけ輪を 1 秒で回し、/proc の走査・推論の見張りなどの重い処理は `poll_interval` の 2 秒のまま。読めなくなったら 10 秒おき）。starting・active を見たら `enter_polls` を待たずその回のうちに推論を止めてモデルを外す）の `streaming.state` が idle 以外（starting・active・知らない値）なら配信中。読めないとき（404・つながらない・知らない schema_version・時間切れ）だけ（判定の出どころと読めた時刻・読めなかった理由は /diag の `stream_source`）、10 秒に 1 回の鍵なし `GET http://127.0.0.1:47989/serverinfo` の `SUNSHINE_SERVER_BUSY` に戻る。SteamShine が動いていなければ /proc のゲーム検出だけ。**SteamShine の子孫の headless gamescope は見ない**（SteamShine は接続が無くても待機させる。2026-12-19 の実機で常に配信中になった不具合）。電源は `power.blockers` で断る（詳細は CONTRACT.md「SteamShine の状態の口」） |
| gamescope・仮想ディスプレイ | session guard が gamescope-session の起動を保留・lease | **触らない**（読むだけ）。ゲーム・配信の検出で止めるのは自分の子（llama-swap・llama-server）だけ |
| 更新 | `steamshine-web-update.sh`（状態 `~/.local/state/steamshine/web-update.status`・固定の unit 名） | 状態のファイルが running の間・その unit が動いている間は更新を断る。自分の更新は flock（`update.lock`） |
| OS の更新で消える領域 | /usr・/etc に置かない（/etc は keep の設定が要る） | 同じ（全部 $HOME の下） |

SteamShine に倣った所: systemd --user の unit・`Restart=on-failure`・`StartLimitIntervalSec`/`StartLimitBurst` の組み合わせ・`Environment=XDG_RUNTIME_DIR=%t`・`DBUS_SESSION_BUS_ADDRESS=unix:path=%t/bus`（Game Mode の user unit から systemctl・logind へ届くように）・止め方の予算から `TimeoutStopSec` を決める考え方（こちらは 30 秒: 中断と unload 3 秒＋llama-swap の TERM の待ち 15 秒＋KILL の後 5 秒＋余裕）・更新は `systemd-run --user` の一時の unit で本体の外から・診断（読むだけ）と記録を分ける。
違う判断: `Type=notify`＋`WatchdogSec`（SteamShine は無し。代理は固まると推論が止まるので systemd に見張らせる）・`ExecStartPre` の guard.sh と `OnFailure`（版を戻す仕組みが要る）・`MemoryHigh/Max`（ゲームのメモリを守る）・`StartLimitIntervalSec=600`（SteamShine は 60。ループの判定を 10 分の窓に合わせた）・更新に flock を足した（SteamShine は unit 名の重複拒否だけ）・lingering は使わない点は同じ。

## 電源の操作と SteamOS（調べた結果。実機は未確認）
- logind の既定（systemd の `org.freedesktop.login1.policy`）: suspend・power-off・reboot は **allow_active=yes**（active なセッションの利用者は認証なしで可）。inhibitor を無視する `*-ignore-inhibit` は active でも auth_admin_keep。
  出典: https://raw.githubusercontent.com/systemd/systemd/main/src/login/org.freedesktop.login1.policy
- user の systemd のサービスはログインのセッションに属さないが、polkit はプロセスの持ち主の **display session**（`sd_uid_get_display`）に落として判定する（polkit 0.112 から）。Game Mode の自動ログインのセッションが active なら通る見込み（確度 中〜高）。
  出典: https://raw.githubusercontent.com/polkit-org/polkit/main/src/polkit/polkitunixsession-systemd.c ・ https://www.man7.org/linux/man-pages/man3/sd_uid_get_display.3.html
- SteamOS 固有の polkit の規則が電源の操作を変えているか、SteamOS の一般の利用者で `systemctl suspend` が通った報告は見つからなかった（未確認）。
- **ゲーム中は通らない見込み**: tty の無い呼び出しの `--check-inhibitors` は auto→no だが、logind は block の inhibitor があれば `*-ignore-inhibit` の権限を求め、deck には管理者の認証の手段が無い。Steam が inhibitor を持つ報告は多い。だから代理はゲーム中を force なしでは断り、force でも断られたら `power_failed` を知らせる。
  出典: https://www.freedesktop.org/software/systemd/man/latest/systemctl.html ・ https://systemd.io/INHIBITOR_LOCKS ・ https://github.com/systemd/systemd/pull/18210
- 復帰の後: suspend の間 user.slice は凍る（https://man.archlinux.org/man/systemd-suspend.service.8.en ）。SteamOS 3.8.28 で離散 AMD GPU の復帰後の性能低下が直った報告がある。復帰後に Vulkan の device lost が出れば、子の見張り（応答なし）が llama-swap を起こし直す。
- WoL: BIOS の WoL と NIC の `wol g` の両方が要る（ethtool は root が要り再起動で消える。NetworkManager の接続の `802-3-ethernet.wake-on-lan magic` は残る）。https://wiki.archlinux.org/title/Wol

## 実機で確かめる手順（ゲーム用 PC が届いたら・上から順に）
`/health`・`/status` を含め、**全部の口は鍵が要る**（鍵なしは 401。CONTRACT.md と ControlDeck の probe がそうなっている。2026-12-19 に実機で鍵なしの確認が 401 になったのは手順の誤りで、約束どおり）。鍵は `nodeagent.py genkey` が 1 度だけ表示する。
```
# 段 2（部品なし・芯だけ）: モデルも llama-swap も llama.cpp も置かない状態で入れる
bash install.sh install-pkg <tar.gz> --host <IP>; systemctl --user status controldeck-node controldeck-node-recover   # active (running) のまま・NRestarts=0
systemctl --user show controldeck-node -p Type -p WatchdogUSec -p MemoryHigh -p MemoryMax -p NRestarts -p RestartMode -p RestartPreventExitStatus
# 鍵つきで読む（-k は自己署名のため）。部品なしは busy=true・reason=not_installed・server.missing に llama-swap・llama-server・models
K=<鍵>; curl -sk -H "Authorization: Bearer $K" https://127.0.0.1:8791/status | python3 -m json.tool
curl -sk -o /dev/null -w '%{http_code}\n' https://127.0.0.1:8791/status          # 鍵なしは 401
curl -sk -H "Authorization: Bearer $K" https://127.0.0.1:8791/diag | python3 -m json.tool   # warnings（モデル・部品なし）・stream_source（judged_by・last_ok_at・last_error）
journalctl --user -u controldeck-node -n 50 --no-pager   # 「Triggering OnFailure」・exited:1 の繰り返しが無いこと。ps で llama-swap を起こそうとしていないこと
# 段 3（LAN・Tailscale へ公開）: 待ち受ける住所と許す接続元を明示して入れ直す。既存の設定は --host / --allow を付けた項目だけ上書きされる（控え config.json.bak-<時刻>・前後を出力）
#   LAN:       bash install.sh install-pkg <tar.gz> --host <LAN の IP> --allow <メインサーバーの IP>/32
#   Tailscale: bash install.sh install-pkg <tar.gz> --host 127.0.0.1 --host <このPCの Tailscale の IP> --allow <メインサーバーの Tailscale の IP>/32
#   （--host 127.0.0.1 を足すと手元の診断を続けられる。TLS なしにするなら全部 loopback か --tunnel）
# 許していない IP から（別の機械で）curl が握手の前に切られること、/diag の peer_rejects が増えること、audit.jsonl に connect denied が 1 分 1 行で残ること。
# 証明書: ControlDeck はピン留めのとき check_hostname=False で sha256 だけを照らす（app/models_mgmt/nodes.py:697）ので、住所を変えても cert_hosts を作り直す必要は無い（新しい住所は証明書の SAN に無いままでよい）。
# ログイン直後に Tailscale の住所がまだ無くても IP_FREEBIND で落ちずに待ち受ける。落ちて戻る確認: tailscale down → up で NRestarts が増えないこと。
# 戻った直後の入れ直し: ループで戻された版を bash install.sh install-pkg <tar.gz> で手で入れると bad-versions から外れ、残っている古い crash の記録ですぐ戻されない。状態は bash install.sh status
# 部品を置いたら（利用者の許可を得て取得）10 秒以内に起動を試みる（reason が loading→ok）
# 設定の誤り（試用中の版）: 入れた直後に config.json の listen_port を 47990 にして restart → exit 2 を繰り返さず、前の版（lkg）があれば戻る。lkg が無ければ止まったままで
#   journalctl に Triggering OnFailure が 1 回・recovery.json に start_limit（reason=config_error・trial=false）
cat ~/.local/share/controldeck-node/recovery.json
# 1. 電源の可否（user のサービスの中から。yes / challenge / no）
systemd-run --user --wait --pipe busctl call org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.login1.Manager CanSuspend
systemd-inhibit --list          # Steam・ゲーム中の inhibitor
# 2. メインサーバーから（ゲームなし）: ./deck.sh node <名前> diag → suspend → wake（復帰までの秒）→ reboot → 戻ってくるまで
# 3. ゲーム中に ./deck.sh node <名前> suspend → 409 gaming、--force → 通るか断られるか（power_failed）
# 4. 配信（Moonlight で SteamShine につなぐ）中に status が busy/streaming、suspend --force が 409 streaming
# 5. 更新と戻し: ./deck.sh node-agent package --dev → 機械の config に "remote_ops":{"allow_dev_unsigned":true} → ./deck.sh node <名前> deploy --dev → diag の version
#    わざと壊れた版（nodeagent.py の先頭に raise SystemExit(1)）を deploy --dev → 90 秒で前の版へ戻り update_rolled_back が通知に出る
# 6. ループ: 入れた版で設定を壊す（listen_port を 47990 に）→ 10 分に 3 回で lkg へ戻り loop_rollback・設定も戻る（config.json.bad-<版> が残る）
# 7. watchdog: kill -STOP <代理の pid> → 60 秒後に systemd が止めて起こし直す（journalctl --user -u controldeck-node に Watchdog timeout）
# 8. メモリ: python3 ~/controldeck-node/current/packaging/measure_rss.py は入っていないので、リポジトリから持っていくか /diag の memory・parts を見る
# 9. 片付け: 設定の allow_dev_unsigned を false に戻す
```

## パッケージを作る・Release する（開発側）
版は `nodeagent.py` の `__version__` の 1 か所だけ（書き換えてコミットしてから）。
```
./deck.sh node-agent package [--version X]                 # dist/node-agent/（ControlDeckNode の写しの下）に tar.gz・SHA256SUMS・install.sh・manifest・署名。鍵が無ければ署名なしで作り警告（Release には使えない）
./deck.sh node-agent package --release [--notes F] [--dry-run]   # 署名ありだけ。gh release create v<版> -R souten-yd/ControlDeckNode
```
- 作りは再現できる（並び・時刻・持ち主を固定）。署名・確認は openssl の CLI（cryptography に頼らない）。署名は manifest（`{"name","version","sha256","size"}` を並べ替えた 1 行の JSON）への Ed25519（base64）。Add-on（Noesis の `sign.py`・`release_bundle.py` の署名の確認）と同じやり方で、署名のあとに `install.sh` の公開鍵で検証し、鍵の取り違えなら失敗にする。
- **署名の鍵**（2026-12-03 に利用者の許可を得て作成。中身は読まない・出さない。公開鍵 `+/bIMf0ynP9A86jhaJn+wZmV4TYEdcpnri9rHwjvOQQ=`）: 置き場は他の鍵と同じ `~/.keys/node-agent-release.pem`（0600。`NODE_AGENT_SIGNING_KEY` で変えられる）。作り方: `umask 077; openssl genpkey -algorithm ed25519 -out ~/.keys/node-agent-release.pem`。
  公開鍵（秘密ではない）の base64 は `openssl pkey -in ~/.keys/node-agent-release.pem -pubout -outform DER | tail -c 32 | base64` で出せる。それを `install.sh` の `PUBLIC_KEY_B64` と、この README に書いてコミットする。ControlDeck の `trusted-catalog.json` には入れない（Add-on ではなく、本体が取り込む物ではないため）。

## 古い版（ControlDeck の `node-agent-v0.1.0`）からの移り方
2026-12-19 に代理を ControlDeck のリポジトリから souten-yd/ControlDeckNode へ移した。配り先とタグが変わった（`node-agent-v<版>` → `v<版>`）。
- 旧 Release（souten-yd/ControlDeck の `node-agent-v0.1.0`）は消さずに残してある。入っている版はそのまま動く（設定・鍵・証明書・モデルは同じ場所。移す作業は要らない）。
- 新しい版（0.2.0 以降）は、上の「1 行で取って・確かめて・入れる」の URL（ControlDeckNode の Release）から入れる。`install.sh` と署名の公開鍵（`PUBLIC_KEY_B64`）は旧版と同じなので、入れ直しでも設定は引き継がれる（`install-pkg` は版ごとに置き、前の版を残す）。
- ControlDeck からの遠隔の更新（`./deck.sh node <名前> deploy`）は、ControlDeck の `deck.sh node-agent package` が ControlDeckNode の手元の写し（環境変数 `CONTROLDECK_NODE_REPO`・既定 `/data1tb/ControlDeck/ControlDeckNode`）の `dist/` に作った物を送る。
- 旧版（0.1.0）の入れ直しに `install.sh` を使う場合は、新しい Release の `install.sh` を取って使う（手順は上と同じ）。

## 確かめ方
```
curl -sk -H "Authorization: Bearer <鍵>" https://<IP>:8791/status | python3 -m json.tool        # /health も同じ（鍵なしの確認は 401 になるのが正しい）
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
ゲームが消えて `resume_delay`（既定 120 秒。設定ファイルで変えられる。/status の `resume_in_s` が再開まであと何秒、`resume_delay_s` が設定値。ゲーム・配信が続いている間の `resume_in_s` は null）待ち、llama-swap を起こし直す。120 秒は 0.1 の最初の設計からの値で、ゲームの再起動・配信の張り直しのたびにモデルを読み込み直して GPU・RAM を奪い合う（ゲームの体験を損なう）のを避ける余裕（根拠の実測は無く、短くする理由が無いので 0.3.1 でも変えていない）。ゲームの名前（`game.name`）は `libraryfolders.vdf` の全部のライブラリの `appmanifest_<id>.acf` から読み、app_id ごとに覚える（読めなければ null・無かった物は 60 秒後に再び探す）。`swap.preload` があればそのモデルの読み込みが済むまで `reason: loading` の busy。済んだら busy を外す。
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
 "busy":true, "reason":"gaming|manual|loading|server_down|not_installed|null", "since":1700000000.0, "resume_at":1700000120.0,
 "game":{"app_id":"1245620","name":"ELDEN RING","source":"reaper","pids":[1234]},
 "manual_disabled":false,
 "gpu":{"vendor":"amd","busy_percent":37,"vram_used_mb":2048,"vram_total_mb":16384},
 "server":{"state":"stopped|starting|running|stopping","pid":null,"loaded":["a"],"available":["a","b"],
           "slots":{"total":2,"in_use":0},"last_error":null},
 "inflight":0, "lend":{"inflight":0,"max":128}, "switching":null,
 "switch_cost":{"seconds":60,"hold_seconds":300,"hold_until":1700000300.0}, "time":1700000000.0}
```
- `/health`: 使えるとき 200 `{"status":"ok","busy":false}`、busy のとき 503 `{"status":"busy","busy":true,"reason":...,"game":...}`＋`X-Node-Busy`。`/v1/models` も busy のときは 503。
- 依頼の拒否は 503 `{"error":{"type":"node_busy","code":"gaming|manual|loading|server_down|not_installed|busy_switching"},"status":{...}}`。**ゲートウェイは「busy なら振らない」「開始前の 503（X-Node-Busy）は次のノードへ」「ストリーム中の node_busy は再送しない・利用者へ中断を返す」を前提にする**。
- 全て `Authorization: Bearer <鍵>` が要る（無い・違うは 401）。鍵は sha256 だけ保存し、ログに出さない。

## 守る資料
守る資料（規格・未公開特許）を載せてよいのは、**家の LAN・鍵あり・暗号化した通信（自己署名 TLS の固定か WireGuard/Tailscale の中）で、利用者が「自分の機械」と明示して登録した（trust=home_lan）**ノードだけ。TLS なしで外へ聞く設定は起動時に断る。モデルの KV・ログ・ディスクは自分の機械に残る前提。ゲーム中に守る資料の依頼が来ても、他へ回さず待つか失敗にする（クラウドへ逃がさない）。

## 実機で確かめる手順（0.4.0 の追加分）
```
# 6 桁のペア: 画面か CLI で番号を出し、ControlDeck（別の機械）から入れる。指紋の見比べ。user/controller の鍵で電源が 403 になること
python3 ~/controldeck-node/current/nodeagent.py pair
python3 ~/controldeck-node/current/nodeagent.py clients
# 手元の画面: アイコンから開く／xdg-open http://127.0.0.1:8794。5 分放って systemctl --user status controldeck-node-ui（inactive になる）。開き直すと起きる
# 明け渡し: 推論中（モデルを読み込んだ状態）で Steam からゲームを起動し、ゲームの開始から VRAM が空くまでの秒を測る
journalctl --user -u controldeck-node | grep 'yield:'        # total_s・killed・各時刻。/diag の last_yield も同じ
```

## 消し方
```
~/controldeck-node/current/install.sh uninstall            # 代理と unit を消す（設定・証明書・モデルは残す）
~/controldeck-node/current/install.sh uninstall --purge    # ~/controldeck-node・設定・状態を全部消す
```
## 試験
`python3 -m unittest discover -s tests -t .`（標準ライブラリだけ。ControlDeck の backend に頼らない。/proc・/sys の模擬の木・模擬の上流・偽の systemctl を使い、ゲーム用 PC・本物の電源・systemd には触れない）。
ControlDeck 側の約束の試験は ControlDeck の `backend/tests/test_node_ops.py`（見本 `tests/contract_examples.json` と同じ中身の写し `backend/tests/fixtures/node_agent_contract.json` を使う）。写しが同じ中身かは `tests/test_contract_fixture.py` が見る（ControlDeck の写しの場所は環境変数 `CONTROLDECK_REPO`・既定は無し。未指定か無ければ飛ばす）。
