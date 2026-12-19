# 問題の台帳（ControlDeckNode）

根本の問題・急ぎの問題・すぐ直せない問題を載せる。直したら「状態」を閉じ、日付と直し方を書く。直したら、それを検知する診断（/diag の warnings・出来事）も足す。

2026-12-19 に ControlDeck から移した時点で、実機（ゲーム用 PC）で確かめていない点を次に載せる。試験（模擬の /proc・/sys・偽の systemctl）は合格しているが、模擬は実機の代わりにならない。

| # | 状態 | 点 | 確かめ方・直し方 |
|---|---|---|---|
| 1 | 未確認 | 電源操作（suspend・poweroff・reboot）が SteamOS の user サービスから通るか。調べた範囲では Game Mode の active なセッションなら通る見込み・ゲーム中は Steam の抑止で通らない見込み | README「実機で確かめる手順」の 2・3。通らなければ代理は断りを返す（power_failed）。root が要るなら作らずに利用者へ報告 |
| 2 | 未確認 | Wake-on-LAN の復帰（眠らせた機械が WoL で起きるまでの秒・BIOS と NIC の設定） | ControlDeck から suspend → wake。復帰までの秒を記録 |
| 3 | 未確認 | 更新（署名つき・開発用）と戻し（lkg）の実機での通し。systemd-run で入れ替え、起きなければ前の版へ戻る | `deploy` → diag の version、わざと壊した版で自己回復を確かめる |
| 4 | 未確認 | 自己回復（watchdog・StartLimit・OnFailure・guard.sh のループ判定）が実機の systemd で意図どおり働くか | 代理を kill・壊した版で何回起きるか、lkg へ戻るか |
| 5 | 未確認 | Python 3.14 での動作（SteamOS が 3.14 になったとき。開発機は 3.12） | 3.14 の環境で `python3 -m unittest discover -s tests -t .` と芯の RSS（`packaging/measure_rss.py`） |
| 6 | 未確認 | SteamShine と同時に動かしたときの競合（口・unit・配信中の扱い・更新の同時実行） | 配信中に代理が推論を断る・止めるか。SteamShine の更新と代理の更新を重ねない |
| 7 | 未確認 | 芯の常駐メモリが実機でも約 25 MB（RssAnon 約 12.5 MB）に収まるか | 実機で `packaging/measure_rss.py` |
| 8 | 直した（2026-12-19・fix/steamshine-activity） | 実機（Steam Deck・SteamOS 3.9.5）で誰も接続していないのに reason=streaming になり、推論が始まらず /control/power も常に 409 になった。原因: SteamShine は起動確認と再接続のために headless の gamescope を常に待機させ、serverinfo の BUSY も切断後に残ることがある | SteamShine の状態の口（`/api/steamshine/v1/host/activity`）の `streaming.state` を正本にし、読めないときだけ serverinfo へ戻る。headless gamescope の条件は外した（試験 `test_idle_with_headless_gamescope_is_not_streaming`）。診断: 状態の口が読めず serverinfo に戻っている間も従来どおり動く。実機で状態の口つきの SteamShine を入れて通しで確かめるまでは未確認 |
| 9 | 直した（2026-12-19・fix/device-startup） | 実機（systemd 261）の段 2 で、モデルが 0 個だと `validate_config` が問題にして exit 2 で止まり、サービスとして起動しなかった | モデルが無いことは問題にせず、/diag の warnings と状態 not_installed に出す（試験 `test_device_startup`）。芯だけの起動を子プロセスで確かめる試験を足した |
| 10 | 直した（2026-12-19・fix/device-startup） | 失敗のたびに OnFailure の recover が動き（journal: 失敗 → Triggering OnFailure → recover → 5 秒後の再起動）、StartLimit の前から recovery.json に start_limit と書かれた。設定の誤り（exit 2）も 5 秒ごとに再起動を繰り返した | unit に `RestartMode=direct`（254 以降）と `RestartPreventExitStatus=2`。recover は `Result` を見て、start-limit-hit か設定の誤りのときだけ動き、戻すのは試用中の版（lkg と違う版）だけ。試用中でなければ止めたままにして `start_limit`（reason・trial・detail）を残す。古い systemd でも `RestartMode` は警告だけで無視され、recover の側の守りが効く（試験 `test_guard`・`test_unit`）。**実機で未実証**: RestartMode=direct が 261 で OnFailure を抑えること・Result の値 |
| 11 | 直した（2026-12-19・fix/device-startup） | llama-swap（などの部品）が無いのに、推論の子の起動を数秒おきに試して exited:1 を繰り返し、状態は `server_down`（落ちている）に見えた | 部品（llama-swap・llama-server・モデル）が無いときは起動を試みず状態 `not_installed`（`server.missing` に足りない物）。10 秒に 1 回確かめ、置かれたら起動を試みる。/status・/health・/diag に出る。server_down と区別（試験 `NotInstalledTests`）。ControlDeck 側は reason を文字列として扱うだけなので変更不要（確認済み・読むだけ） |
| 12 | 直した（2026-12-19・fix/device-startup） | 鍵なしの /health・/status が 401 になった（実機の手順は鍵なしで読める想定だった） | 約束（CONTRACT.md）も ControlDeck の probe（`nodes.py` の `probe`。/models・/health・/status に `auth_headers`）も「鍵が要る」。実装が約束どおりなので変えず、README の確かめ方を鍵つきに直した |
| 13 | 直した（2026-12-19・fix/device-startup） | /diag から配信の判定の出どころが分からなかった。芯のメモリ（実機 VmRSS 29.2 MB）のうち状態の口の読みが約 3 MB 余計だった | /diag に `stream_source`（judged_by・last_ok_at・last_error）と `errors.recovery`。状態の口の読みを `http.client`・`create_default_context` なしの軽い読みに（README に実測）。実機（Python 3.14）での測り直しは未 |
| 14 | 未確認 | Ubuntu 24.04（ROCm 7.2・R9700・user の systemd・linger 有効）で profile=linux・upstream.mode=controldeck が動くか。`install.sh install --upstream controldeck` が通り、`/v1/chat/completions`（SSE 含む）が :8765 のゲートウェイへ中継されるか | 実機で install → ControlDeck から登録 → 実モデルで chat。`/status` の `upstream.healthy` が true |
| 15 | 未確認 | 推論 PC の電源操作（suspend・poweroff・reboot）が user の systemctl から通るか（polkit。ssh のログインの有無・デスクトップのセッションの有無で変わる見込み） | ControlDeck から各操作。断られたら power_failed が出るだけで、sudo・root は使わない。通らないなら利用者の判断で polkit の規則を検討 |
| 16 | 未確認 | ControlDeck が止まっている・再起動中のときの controldeck 中継の見え方（`server_down` の 503 になるまで 10 秒前後。その間は 502） | ControlDeck を再起動して /status と ControlDeck 側のノードの扱い（次の候補へ回るか）を見る |
| 17 | 未確認 | 将来 llama-swap の形に戻すとき、ROCm の llama.cpp（gfx1201）を代理の scope から動かせるか。ControlDeck のランタイムと GPU を取り合わないか | 司令塔が Mac へ移った後で。README「Ubuntu の推論 PC に入れる」 |
| 18 | 未確認 | controldeck のとき、ゲームの検出を入にした機械で、ゲーム中に走っている依頼を代理が切っても ControlDeck 側の生成は続く（上流は止めない決まりのため） | 通常の推論 PC は検出が切なので影響なし。必要になったら ControlDeck 側へ中断を伝える口を相談 |
| 19 | 直した（2026-12-19・feat/allow-peers-and-reinstall） | 実機の段 2: ループで lkg へ戻された直後に同じ版を手で入れ直すと、starts.log に残る 10 分以内の crash 3 件で、また戻される（コードを読んだ見立て。実機では未実証） | 入れた時刻を `installed.log` に残し、guard は印より後の crash だけを数える（手の install・install-pkg・遠隔の apply 共通。試験 `ReinstallGuardTests`）。実機で未確認 |
| 20 | 直した（同上） | bad-versions の消し方が無い。戻したときの starts.log の最後の start が戻す前の版で記録された | 手で入れた版は bad-versions から外れ、出力と出来事 `bad_version_cleared` に出る（遠隔の更新は外さず、悪い版を断る）。`install.sh status` に bad-versions を出す。start は戻した後の版で記録（試験 `ReinstallInstallTests`・`test_start_recorded_with_rolled_back_version`） |
| 21 | 直した（同上）・実機で未確認 | LAN・Tailscale へ出す前に接続元を絞れない。ログイン時に Tailscale の住所が無いと bind に失敗して落ち、StartLimit・guard の 3 回に数えられる。既存の設定へ住所を反映する手が無い | `allowed_peers`（握手の前に閉じる・監査は同じ IP で 1 分 1 行・/diag に数）、`listen_host` の並び＋FREEBIND＋10 秒ごとの再試行（/diag の warnings）、install の `--host`（複数）・`--allow`（複数）で既存の設定の項目だけ上書き（控えあり）。実機で未確認: Tailscale の切断・復帰で FREEBIND が受け続けるか |
| 22 | 直した（2026-12-19・fix/stream-latency-game-name）・実機で未確認 | 実機（Steam Deck・代理 0.2.2）の Moonlight の記録: active から 2.5〜3 秒後にやっと streaming・starting に反応しない・切断から 11 秒以上 streaming のまま・game.name が null（別ドライブの Steam ライブラリのゲーム） | 原因: 輪が 2 秒周期で、状態の口の読みも「2 秒以上たったら」だったので周期のゆらぎで 1 回飛んで最大約 4 秒。さらに enter_polls=2 で 1 回余計に待った。直し: 状態の口が読めている間だけ輪を 1 秒（`activity_poll_s`）にし、軽い回（状態の口だけ）と重い回（/proc・推論の見張り）に分けた。状態の口の starting・active は enter_polls を待たず軽い回のうちに重い回へ進んで推論を外す。名前は libraryfolders.vdf の全ライブラリから読み app_id ごとに覚える。/status に `resume_in_s`・`resume_delay_s`（再開までの残り・設定値）。クールダウン（resume_delay 120 秒）は理由が無いので変えない。試験 `FastPollTests`・`SteamNameTests`。実機で未確認: 1 秒おきの CPU の負荷・starting から外し始めるまでの秒・別ドライブの名前 |
