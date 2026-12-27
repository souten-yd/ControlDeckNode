# CLAUDE.md — ControlDeckNode（ノードの代理）の引き継ぎ

規約の原本は `AGENTS.md`（日本語・要望の噛み砕き・試験に目的と根拠・関門・秘密・再発明しない・標準ライブラリだけ・任意のシェルの口を作らない・root で動かさない・署名の鍵は読まない）。ここには、いま知っておくべきことだけを書く。

## いまの状態（2026-12-28）
- ControlDeck の `node-agent/` から `git subtree split` で変更の記録ごと移した。版は 0.8.0（0.8.0: ControlDeck の前に置く形〔`upstream.mode=controldeck`〕で、上流と HTTP/1.1 で話す〔1.0 は 401 になる。台帳 #43〕・Add-on の貸し借り `/v1/lend/*` の中継・中継の上限とメモリ〔CONTRACT.md 0.1 節・台帳 #44〕・途中で止めた応答に余計な物を足さない〔#45〕。0.7.2: llama-swap の設定に concurrencyLimit を明示〔slots×2・下限 10〕。0.7.1: ゲーム PC の担当のレビューの直し〔(1) 手で置いたモデルを上書きしない・勝手に台帳に載せない (2) 設定の models が指す物は消さない（config_refs 1 か所）(3) 推論中は取得を待つ (4) IO を ioprio idle に (5) 進み具合の二重計上 (6) .rad をファイル単位で (7) reserve_gb 既定 60〕。0.7.0: モデルの取得と保存〔modelcache.py。model-share から再開つきで取る・容量の上限と LRU・固定・ゲーム中は止める・手元の画面・CONTRACT.md 2.3 節〕と `?kind=infer` の役の申告）。その前の 0.6.0（0.6.0: モデルごとのランタイムに radiance〔podman のコンテナ。名前で kill → rm -f・起動前と起動時の掃除・slots を枠として出す。CONTRACT.md 2.2 節〕。0.5.1: 枠の読みで ttl が延びないように〔依頼中だけ・proxy の口へ直に〕・log など書き込み先を部品の判定から除く。0.5.0: 0.5.0: モデルごとのランタイム llama.cpp・strata〔CONTRACT.md 2.2 節〕・`POST /pair` の応答に network〔MAC・WoL の見込み・電源の可否〕。0.4.1: 芯・webui・agentops をモジュール起動に（RssAnon 約半分）・明け渡しの子孫の取りこぼしと pid の使い回し・webui の uid の検査を fail closed に。0.4.0 は 6 桁のペア・機器ごとの鍵と役割・手元の Web 画面 webui.py・ゲームへの明け渡しの高速化。CONTRACT.md 1.1・1.2・2.1 節。0.3.1 までは `nodeagent.py` の `__version__`。0.3.0 で推論 PC 向けの profile=linux・upstream.mode=controldeck を足し、0.3.1 で SteamShine の状態の口を 1 秒おきに・starting で即時に外す・再開までの残り・別ライブラリのゲーム名）。Release のタグは `v<版>`。旧 `node-agent-v0.1.0`（ControlDeck の Release）は残してある。
- 約束の正本は `CONTRACT.md`。ControlDeck 側の入口は `deck.sh node-agent package` と `deck.sh node <名前> …`（手元の写し `/data1tb/ControlDeck/ControlDeckNode`、変えるなら `CONTROLDECK_NODE_REPO`）。
- **実機（ゲーム用 PC）では未確認の点が多い**。一覧と状態は `docs/ISSUES.md`。実機の手順は README「実機で確かめる手順」。

## 最初にやること
1. `AGENTS.md` と `CONTRACT.md` を読む。
2. `python3 -m unittest discover -s tests -t .` が合格することを確かめる（関門）。
3. 約束（API・鍵・証明書・出来事・診断の形）を変えるときは、CONTRACT.md → `tests/contract_examples.json` → ControlDeck の `backend/tests/fixtures/node_agent_contract.json` の順に、組で直す。

## 触らないもの
- 署名の秘密鍵 `~/.keys/node-agent-release.pem`（読まない・出さない）。公開鍵は `install.sh` の `PUBLIC_KEY_B64`。
- 実機・本番の ControlDeck。SteamShine の unit・口・パス。
