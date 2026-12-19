# AGENTS.md — ControlDeckNode（ノードの代理）の開発の決まり（2026-12-19 に ControlDeck から独立）

このリポジトリで作業する AI エージェント・開発者向けの決まり。ControlDeck の `AGENTS.md`・`CLAUDE.md` の決まりを踏襲し（利用者の決まり 2026-12-19「開発ルールは ControlDeck などを踏襲して」）、代理に固有の決まりを足す。
迷ったら ControlDeck の AGENTS.md を正とする。ここに書いていない共通の決まりも、ControlDeck と同じに扱う。

## 何を作っているか
SteamOS のゲーム用 PC（代理を入れた Linux ならどれでも）を、ControlDeck の推論ノード（OpenAI 互換の API サーバー）にする代理。
ControlDeck との約束（API・鍵・証明書・出来事・診断の形）は [CONTRACT.md](CONTRACT.md) が正本。使い方・設計の判断は [README.md](README.md)。

## 共通の決まり（ControlDeck を踏襲）
- **結果は日本語**: 報告・PR 本文・Release ノート・評価・引き継ぎは日本語。子エージェントへの指示にも「報告は日本語で」と書く。
- **要望を噛み砕いてから計画する**: 言い直す → 例は例として扱う（ゲーム用 PC・SteamShine は例。代理を入れたノードならどれでも効く形に）→ ブレスト（書かれた要求・言外の要求・判断の基準・前提・成果物の形・聞かないと決まらないこと）→ 裏づけ → 計画へ → 報告の冒頭に噛み砕いた結果（言い直し・置いた前提・採った案・採らなかった案）。
- **Opus が司令塔**: 計画・設計の判断・作業の分け方・最終レビュー・品質の関門・マージの判断・利用者への報告は Opus。探す・読むは Haiku、ふつうの実装・試験は Sonnet、重い設計・安全・本番は Opus。子の報告をそのまま信じず、差分を読み、試験を自分で流してからマージする。
- **試験に目的と根拠を書く**: 各試験（ファイルの docstring と試験）に「目的:」「根拠:」（起きた不具合・日付・決まり）を書く。足す前に同じ観点の試験を探し、あれば直す・広げる（重複を足さない）。
- **関門は 1〜2 本ずつ**: 全部を同時に流すと機械が重くなり、無関係の揺れで不合格になる。関門の結果は最後の行の合否を確かめてから進める（`| tail && merge` のように不合格でも進む書き方をしない）。
- **本番の checkout で pull しない**: 実機・本番に入っている物は fetch と worktree だけ。入れ替えは署名つきの Release と install.sh（または ControlDeck からの遠隔の更新）で行う。
- **秘密をログに出さない**: 鍵・トークン・署名の秘密鍵の値をログ・応答・監査・試験の出力に出さない。代理は鍵の sha256 だけを保存する。
- **`shell=True` 禁止**: subprocess は配列の引数。利用者・相手の入力をシェルの文字列へつながない。
- **外からの取得は許可を得て**: モデル・ランタイム・パッケージの取得（pip・npm・curl・Hugging Face）は利用者の許可を得てから。試験から外へ通信しない。
- **分からないことは公式 → コミュニティで調べる**: 推測で書かない。公式の資料、次に GitHub issue・Reddit・Steam の掲示板・Arch wiki。調べた結果は出典の URL をつけて README か設計の文書に残し、「確かめた事実」と「推測」を分ける。
- **再発明しない**: llama-swap・systemd（Restart・WatchdogSec・StartLimit・OnFailure・systemd-run）・openssl の CLI など既存の物を先に使う。ControlDeck 側の仕組み（健康確認・掲示板の送り箱・通知・監査）を代理に作り直さない。不具合は外の事例と対策を調べて直す。
- **問題の台帳**: 根本の問題・急ぎの問題・すぐ直せない問題は `docs/ISSUES.md`（作る）に記録し、直したら閉じる。直したら、それを検知する診断（/diag の warnings・出来事）も足す。
- **マージと Release の常設の承認**: 関門（試験・実機で確かめられる範囲）を通したら、尋ねずにマージ → Release まで進め、何を変えたか・未検証の点を事後に報告する（ControlDeck の 2026-11-21・12-06 の常設の承認を引き継ぐ）。外からの取得・本番のデータの変更は、これまでどおり了承を得る。
- **Release のタグは `v<版>`**（利用者の決定 2026-12-19）。版の置き場は `nodeagent.py` の `__version__` の 1 か所。`./deck.sh node-agent package --release`（ControlDeck 側の入口。ControlDeckNode の手元の写し `/data1tb/ControlDeck/ControlDeckNode` か環境変数 `CONTROLDECK_NODE_REPO` を使う）か、直接 `python3 packaging/package.py --require-signature` で署名つきのパッケージを作り、`gh release create v<版> -R souten-yd/ControlDeckNode` で添える。旧 Release（ControlDeck の `node-agent-v0.1.0`）は消さない。
- **引き継ぎ・台帳・自動化**: 短い引き継ぎは [CLAUDE.md](CLAUDE.md)、問題の台帳は [docs/ISSUES.md](docs/ISSUES.md)。ControlDeck 側との約束（`tests/contract_examples.json` と ControlDeck の `backend/tests/fixtures/node_agent_contract.json`）は同じ中身に保ち、約束を変える PR は両方を組で直す（`tests/test_contract_fixture.py` が見る）。
- **PR とブランチ**: main へ直接 push しない。作業ブランチ → 関門 → PR。本番に入っている物（実機のゲーム用 PC）には pull せず、署名つきの Release と install.sh（または ControlDeck からの遠隔の更新）だけで入れ替える。

## 代理に固有の決まり
- **標準ライブラリだけ・超軽量**: SteamOS 標準の python3 で動く。pip で足さない。芯（常に動く物）は 1 本の selectors の輪＋見張りの 1 本。接続ごとのスレッドを作らない。
  芯の import は要る物だけ（http.server・http.client・dataclasses・pathlib・argparse・tarfile を読まない）。重い処理は `agentops.py`（必要時起動の別のプロセス）か systemd-run の一時の unit へ。
- **メモリの目安**: 芯の常駐は VmRSS 約 20 MB（うち専有の RssAnon 約 8 MB。0.4.1 のモジュール起動・2026-12-19 の開発機の実測。実機は約 9.7 MB）を上限の目安にし、増える変更は `packaging/measure_rss.py` で前後を測ってから入れる（試験 `test_memory` が RssAnon と VmRSS の上限を見張る）。
  推論の部品は ttl でモデルを外し、mmap で読み（`--no-mmap`・`--mlock` を既定にしない）、ゲーム・配信で全部止める。
- **任意のシェルを動かす口を作らない**: 代理が受けるのは CONTRACT.md の決まった操作の名前だけ。開発でシェルが要るときは利用者が自分で用意する SSH を使う（代理の口に入れない）。新しい操作を足すときは CONTRACT.md と ControlDeck の route_map を先に直す。
- **SteamShine と競合しない**: 口（47984〜48010・48989 は使われていない・5353）・unit の名前・パス・環境変数（`STEAMSHINE_*`）を使わない。gamescope・仮想ディスプレイ・SteamShine の lease と drop-in に触らない（読むだけ）。配信中はゲーム中と同じに扱う。SteamShine の更新と同時に自分の更新をしない。lingering を既定で有効にしない。
- **ゲームの使い心地を優先する**: ゲーム・配信が始まったら新しい推論を断り、走っている推論を止め、GPU と RAM を返す。代理の都合でゲームを待たせない・止めない。電源の操作はゲーム中は force が要り、配信中は断る。
- **root で動かさない・OS の領域を書き換えない**: 入れる先は $HOME の下だけ（/usr・/etc を書き換えない。SteamOS の更新で消え、読み取り専用）。sudo を使わない。root の要る処理が出てきたら作らずに報告する（作るなら SteamShine の helper のように固定の操作だけの helper と限定した sudoers・`/etc/atomic-update.conf.d/` の keep で、利用者の判断を得てから）。
- **戻せること**: 新しい版は前の版と最後に正常だった版（lkg）を残して入れる。戻す仕組み（guard.sh）は版のフォルダの外に置き、壊れた版のコードに頼らない。
- **署名の鍵の置き場所**: 秘密鍵は `~/.keys/node-agent-release.pem`（0600・`NODE_AGENT_SIGNING_KEY` で変えられる）。**中身を読まない・出さない・コピーしない**（openssl に渡すだけ）。公開鍵は `install.sh` の `PUBLIC_KEY_B64` と README に書く（秘密ではない）。鍵を作り直すときは利用者の許可を得る。

## 試験と関門
- `python3 -m unittest discover -s tests -t .`（このリポジトリの直下で。標準ライブラリだけ・約 133 本）。これが関門。偽の /proc・/sys・偽の systemctl を使い、本物の電源・systemd・ネットワークの外へ触れない。
- 約束を変えたら `tests/contract_examples.json` と ControlDeck 側の写し（`backend/tests/fixtures/node_agent_contract.json`）の両方を組で直す（先にこちらの CONTRACT.md）。
- 実機（ゲーム用 PC）で確かめた・確かめていないを報告に分けて書く。実機の手順は README「実機で確かめる手順」。
