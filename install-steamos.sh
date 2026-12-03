#!/usr/bin/env bash
# ControlDeck ノードの代理を SteamOS（ゲーム用 PC）のホームの下へ入れる・消す。root では動かさない（sudo を使わない）。
#   install-steamos.sh install [--host <待ち受けの IP>] [--port 8791] [--tls self-signed|off] [--tunnel]
#   install-steamos.sh plan                  取得・作りの手順を表示するだけ（実行しない）
#   install-steamos.sh fetch <llama.cpp の zip の URL> <llama-swap の tar.gz の URL>
#                                            外から取得する。利用者の許可を得てから、CONTROLDECK_ALLOW_FETCH=1 を付けて実行する
#   install-steamos.sh status | uninstall [--purge]
# OS の領域（/usr）は触らない（SteamOS は読み取り専用で、更新で消えるため）。入れる先は全部 $HOME の下。
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then echo "root では実行しません（deck などの一般のユーザーで）" >&2; exit 1; fi

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP="$HOME/controldeck-node"
CONF_DIR="$HOME/.config/controldeck-node"
CONF="$CONF_DIR/config.json"
STATE="$HOME/.local/share/controldeck-node"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT="controldeck-node.service"

die() { echo "エラー: $*" >&2; exit 1; }

detect_gpu() {
  local d v id found=0
  for d in /sys/class/drm/card[0-9]*/device; do
    [ -r "$d/vendor" ] || continue
    v="$(cat "$d/vendor")"; id="$(cat "$d/device" 2>/dev/null || echo ?)"
    case "$v" in
      0x1002) echo "GPU: AMD（device $id）$([ "$id" = "0x7550" ] && echo ' = RX 9070 XT 相当（RDNA4・gfx1201）。要 カーネル 6.16+/Mesa 25.2+ = SteamOS 3.8 以降')"; found=1 ;;
      0x10de) echo "GPU: NVIDIA（device $id）→ kind は linux-cuda"; found=1 ;;
      0x8086) echo "GPU: Intel（device $id）"; found=1 ;;
    esac
  done
  [ "$found" = 1 ] || echo "GPU: 検出できませんでした（/sys/class/drm）"
  echo "Vulkan: $(command -v vulkaninfo >/dev/null && vulkaninfo --summary 2>/dev/null | grep -m1 -E 'deviceName|driverInfo' || echo '（vulkaninfo なし。Mesa の版は README の「GPU と Mesa」）')"
}

cmd_plan() {
  detect_gpu
  echo
  cat <<PLAN
# 取得と作り（利用者の許可を得てから実行する。この台本は取得しない）
1. llama.cpp（Vulkan。既定。SteamOS の Mesa の RADV で動く）: 公開の GitHub Release の Linux 用ビルドを使うのが SteamOS では一番楽（OS の領域へ入れず、作らない）。
     https://github.com/ggml-org/llama.cpp/releases から「ubuntu-vulkan-x64」を含む zip を選ぶ（名前は版で変わる。要確認）
     展開して $APP/llama.cpp/build/bin/llama-server（と同じ場所の共有ライブラリ）を置く。
   作る場合（AMD で ROCm・NVIDIA で CUDA は作りが重い。まず Vulkan）: distrobox / podman の Arch コンテナの中で
     cmake -B build -DGGML_VULKAN=ON -DCMAKE_BUILD_TYPE=Release && cmake --build build -j  （出来た build/bin を $APP/llama.cpp へ）
   ※ pacman で OS へ入れるのは勧めない（steamos-readonly disable が要り、更新で消える）。
2. llama-swap（MIT・Go の単一バイナリ）: https://github.com/mostlygeek/llama-swap/releases の linux_amd64 の tar.gz
     展開して $APP/bin/llama-swap。
3. モデル（*.gguf）: $APP/models/ の下へ。
   - 推論 PC から LAN で写す: rsync -avP <推論PC>:<モデルのパス>.gguf $APP/models/   （ssh の許可・容量を確認してから）
   - 外から取る: curl -L -o $APP/models/<名前>.gguf <HuggingFace の resolve URL>    （公開モデルのみ。利用者の許可を得て）
3b. 16GB の VRAM（RX 9070 XT）向けの既定のモデルの案（実測前の目安。載るかは llama-server のログと /status の vram_used_mb で確かめる）:
   - 14B 級の dense: Q4_K_M（約 9GB）か Q5_K_M（約 10GB）／Q6_K（約 12GB）。文脈 16k・並列 2 が既定（KV 込みで約 12〜14GB）。Q6_K は文脈 8k・並列 1 まで。
   - 並列の枠は VRAM しだい。--parallel を増やすと文脈は枠で割られる（-c は全体）。KV が大きいモデルは並列 1〜2。
   - 30B-A3B 級の MoE: Q4 系で約 17〜19GB と 16GB を超える。IQ3〜Q3_K で約 13〜15GB（ぎりぎり・文脈は 4〜8k）。載らなければ extra_args に --n-cpu-moe（エキスパートを CPU へ）。
   - ゲームと取り合うので、載せるのは 1 つ（既定の排他）。ゲームの VRAM は推論を止めてから使われる。
4. 取得は ${APP}/ の下だけ。取得したファイルの sha256 を表示するので、公開の値と照らす。
PLAN
}

cmd_fetch() {
  [ "${CONTROLDECK_ALLOW_FETCH:-}" = "1" ] || die "外からの取得は利用者の許可が要ります（許可を得たら CONTROLDECK_ALLOW_FETCH=1 を付ける）"
  [ $# -eq 2 ] || die "使い方: fetch <llama.cpp の zip の URL> <llama-swap の tar.gz の URL>"
  local tmp; tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' RETURN
  mkdir -p "$APP/llama.cpp/build/bin" "$APP/bin"
  curl -fL --proto '=https' -o "$tmp/llama.zip" "$1"; sha256sum "$tmp/llama.zip"
  curl -fL --proto '=https' -o "$tmp/swap.tgz" "$2"; sha256sum "$tmp/swap.tgz"
  python3 - "$tmp/llama.zip" "$APP/llama.cpp" <<'PY'
import sys, zipfile, os
z, dest = sys.argv[1:]
with zipfile.ZipFile(z) as f:
    for m in f.namelist():
        t = os.path.realpath(os.path.join(dest, "build", "bin", os.path.basename(m)))
        if m.endswith("/") or not t.startswith(os.path.realpath(dest) + os.sep): continue
        with f.open(m) as src, open(t, "wb") as out: out.write(src.read())
        os.chmod(t, 0o755)
PY
  tar -xzf "$tmp/swap.tgz" -C "$APP/bin" llama-swap
  chmod 755 "$APP/bin/llama-swap"
  echo "取得しました。公開の sha256 と照らしてください。"
}

cmd_install() {
  local host="0.0.0.0" port="8791" tls="self-signed" tunnel=false
  while [ $# -gt 0 ]; do
    case "$1" in
      --host) host="$2"; shift 2 ;; --port) port="$2"; shift 2 ;; --tls) tls="$2"; shift 2 ;; --tunnel) tunnel=true; shift ;;
      *) die "不明な引数: $1" ;;
    esac
  done
  command -v python3 >/dev/null || die "python3 がありません"
  mkdir -p "$APP/agent" "$APP/bin" "$APP/models" "$CONF_DIR" "$STATE" "$UNIT_DIR"
  chmod 700 "$STATE" "$CONF_DIR"
  install -m 644 "$HERE/nodeagent.py" "$HERE/gamedetect.py" "$APP/agent/"
  local first=false
  if [ ! -f "$CONF" ] || ! grep -q api_key_sha256 "$CONF"; then first=true; fi
  if [ ! -f "$CONF" ]; then
    python3 - "$CONF" "$host" "$port" "$tls" "$tunnel" <<'PY'
import json, sys, os
path, host, port, tls, tunnel = sys.argv[1:]
json.dump({"listen_host": host, "listen_port": int(port), "tls": tls, "trusted_tunnel": tunnel == "true"}, open(path, "w"), indent=2)
os.chmod(path, 0o600)
PY
  fi
  local key=""
  if $first; then key="$(python3 "$APP/agent/nodeagent.py" genkey --config "$CONF")"; fi
  local fp=""
  if [ "$tls" = "self-signed" ]; then
    python3 - "$CONF" <<'PY'
import sys; sys.path.insert(0, __import__("os").path.expanduser("~/controldeck-node/agent"))
import nodeagent
cfg = nodeagent.load_config(sys.argv[1])
nodeagent.ensure_cert(__import__("pathlib").Path(cfg["state_dir"]).expanduser(), cfg.get("cert_hosts", ["127.0.0.1", "localhost"]))
PY
    fp="$(python3 "$APP/agent/nodeagent.py" fingerprint --config "$CONF")"
  fi
  cat > "$UNIT_DIR/$UNIT" <<UNITEOF
[Unit]
Description=ControlDeck node agent (SteamOS game PC)
After=network-online.target

[Service]
ExecStart=/usr/bin/python3 $APP/agent/nodeagent.py run --config $CONF
Restart=always
RestartSec=5
KillMode=control-group
TimeoutStopSec=30

[Install]
WantedBy=default.target
UNITEOF
  systemctl --user daemon-reload
  systemctl --user enable "$UNIT" >/dev/null
  # Game Mode（gamescope-session の自動ログイン）でも、デスクトップを開かずに起動時から動かすための lingering
  if ! loginctl enable-linger "$USER" 2>/dev/null; then
    echo "注意: loginctl enable-linger に失敗しました。Game Mode のログイン後に起動します（手動: sudo loginctl enable-linger $USER）" >&2
  fi
  if [ -x "$APP/bin/llama-swap" ] && [ -x "$APP/llama.cpp/build/bin/llama-server" ] && ls "$APP/models"/*.gguf >/dev/null 2>&1; then
    systemctl --user restart "$UNIT"; echo "起動しました。"
  else
    echo "llama-swap・llama-server・モデルがまだ無いので起動していません。手順: $0 plan （取得は利用者の許可を得てから）"
  fi
  echo
  echo "=== ControlDeck へ登録する値 ==="
  echo "  URL        : $([ "$tls" = "off" ] && echo http || echo https)://<このPCのIP>:$port"
  [ -n "$fp" ] && echo "  証明書 sha256: $fp   （自己署名。ControlDeck 側で固定する）"
  if [ -n "$key" ]; then
    echo "  鍵         : $key   （この 1 度だけ表示。保存されるのは sha256 だけ。控えてください）"
  else
    echo "  鍵         : （作成済み。作り直すなら $APP/agent/nodeagent.py genkey --config $CONF）"
  fi
  echo "  kind       : steamos-vulkan（AMD なら steamos-rocm でも可）  trust: home_lan（自分の機械と明示したときだけ）"
}

cmd_status() {
  systemctl --user --no-pager status "$UNIT" || true
  [ -f "$STATE/disabled" ] && echo "手動の「使わない」: オン（$STATE/disabled）" || echo "手動の「使わない」: オフ"
}

cmd_uninstall() {
  systemctl --user disable --now "$UNIT" 2>/dev/null || true
  rm -f "$UNIT_DIR/$UNIT"; systemctl --user daemon-reload || true
  rm -rf "$APP/agent"
  echo "代理と unit を消しました。残り: 設定 $CONF_DIR・状態/証明書 $STATE・llama.cpp/モデル $APP（--purge で全部消す）。lingering は必要なら: loginctl disable-linger $USER"
  if [ "${1:-}" = "--purge" ]; then rm -rf "$CONF_DIR" "$STATE" "$APP"; echo "全部消しました。"; fi
}

case "${1:-}" in
  install) shift; cmd_install "$@" ;;
  plan) cmd_plan ;;
  fetch) shift; cmd_fetch "$@" ;;
  status) cmd_status ;;
  uninstall) shift; cmd_uninstall "$@" ;;
  *) sed -n '2,10p' "$0"; exit 2 ;;
esac
