#!/usr/bin/env bash
# ControlDeck ノードの代理を SteamOS のゲーム用 PC・Ubuntu などの推論 PC のホームの下へ入れる・戻す・消す。root では動かさない（sudo を使わない）。
# パッケージ（controldeck-node-agent-<版>.tar.gz。署名つき・docs は README）の中にも、この install.sh がそのまま入っている。
#   install.sh install-pkg <tar.gz> [--manifest <m>] [--sig <s>] [install の引数]
#                                            署名と sha256 を確かめてから展開し、current を切り替えて起こし直す（普通はこれ）
#   install.sh install [--host <待ち受けの IP>]... [--allow <接続元の CIDR>]... [--port 8791] [--tls self-signed|off] [--tunnel] [--linger]
#                      [--profile steamos|linux] [--upstream llama-swap|controldeck]   （profile・upstream は新しい設定を作るときだけ。省略時は /etc/os-release の ID で
#                                            steamos→steamos、それ以外→linux。upstream は llama-swap）
#                                            --host と --allow は複数回指定できる。既存の設定は、これらを明示したときだけその項目を上書きする（控えを作る）
#                                            この install.sh と同じフォルダの中身（展開済みのパッケージ・リポジトリ）をそのまま入れる（署名は見ない）
#   install.sh verify <tar.gz> [--manifest <m>] [--sig <s>]   確かめるだけ
#   install.sh rollback                      前の版へ戻す（もう一度で元へ）
#   install.sh apply <tar.gz> [--dev]        代理が受け取った更新を入れる（代理が systemd-run で代理の外から呼ぶ。state の incoming の中だけ）。
#                                            署名を確かめ、入れ替えて起こし直し、APPLY_WAIT 秒のうちに新しい版が起きなければ前の版へ戻す
#   install.sh plan [--profile steamos|linux]  取得・作りの手順を表示するだけ（実行しない）
#   install.sh fetch <llama.cpp の zip の URL> <llama-swap の tar.gz の URL>
#                                            外から取得する。利用者の許可を得てから、CONTROLDECK_ALLOW_FETCH=1 を付けて実行する
#   install.sh status | version | uninstall [--purge]
# OS の領域（/usr・/etc）は触らない（SteamOS は読み取り専用で、更新で消えるため。Linux でも sudo を使わない）。入れる先は全部 $HOME の下。
#   ~/controldeck-node/releases/<版>/（版ごと・2 つだけ残す）・current・previous（リンク）・bin・llama.cpp・models
#   設定 ~/.config/controldeck-node（鍵の sha256 を含む）・状態と証明書 ~/.local/share/controldeck-node は版が変わっても残る
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then echo "root では実行しません（deck などの一般のユーザーで）" >&2; exit 1; fi

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP="$HOME/controldeck-node"
CONF_DIR="$HOME/.config/controldeck-node"
CONF="$CONF_DIR/config.json"
STATE="$HOME/.local/share/controldeck-node"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT="controldeck-node.service"
RECOVER_UNIT="controldeck-node-recover.service"
# 手元の Web 画面（芯とは別のプロセス。socket 起動で、開いたときだけ起きて 5 分使われなければ終わる）。口は 127.0.0.1:8794 だけ
UI_UNIT="controldeck-node-ui.service"
UI_SOCKET="controldeck-node-ui.socket"
UI_PORT=8794
DESKTOP_FILE="$HOME/.local/share/applications/controldeck-node.desktop"
APPLY_WAIT="${CONTROLDECK_NODE_APPLY_WAIT:-90}"
# SteamShine（同じ PC の配信のホスト）の口。基準（既定 47989）からのずらし -5・0・+1・+2・+9・+10・+11・+21 と mDNS 5353
STEAMSHINE_OFFSETS="-5 0 1 2 9 10 11 21"
# リリース署名の公開鍵（Ed25519・base64 の生の 32 バイト。秘密ではない）。空の間は署名の確認ができないので install-pkg は断る
# （鍵を作った後、package.py が「署名した鍵の公開鍵とこの値が同じか」を確かめる）。
PUBLIC_KEY_B64="+/bIMf0ynP9A86jhaJn+wZmV4TYEdcpnri9rHwjvOQQ="
PKG_NAME="controldeck-node-agent"
OS_RELEASE="${CONTROLDECK_NODE_OS_RELEASE:-/etc/os-release}"   # 試験用に差し替えられる

# 機械の形: 設定にあればそれ、無ければ /etc/os-release の ID（steamos→steamos、それ以外→linux）
detect_profile() {
  local id=""
  if [ -f "$CONF" ]; then
    id="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("profile",""))' "$CONF" 2>/dev/null || true)"
    case "$id" in steamos|linux) echo "$id"; return ;; esac
  fi
  id="$( [ -r "$OS_RELEASE" ] && ( . "$OS_RELEASE" 2>/dev/null; echo "${ID:-}" ) || true )"
  if [ "$id" = "steamos" ]; then echo steamos; else echo linux; fi
}

# linux の kind の案: NVIDIA→linux-cuda、/opt/rocm のある AMD→linux-rocm、それ以外→linux-vulkan
suggest_kind() {
  local d v nv=false amd=false
  for d in /sys/class/drm/card[0-9]*/device; do
    [ -r "$d/vendor" ] || continue
    case "$(cat "$d/vendor")" in 0x10de) nv=true ;; 0x1002) amd=true ;; esac
  done
  if $nv; then echo linux-cuda
  elif $amd && [ -d "${CONTROLDECK_NODE_ROCM_DIR:-/opt/rocm}" ]; then echo linux-rocm
  else echo linux-vulkan; fi
}

die() { echo "エラー: $*" >&2; exit 1; }

detect_gpu() {
  local d v id note found=0
  for d in "${CONTROLDECK_NODE_DRM:-/sys/class/drm}"/card[0-9]*/device; do
    [ -r "$d/vendor" ] || continue
    v="$(cat "$d/vendor")"; id="$(cat "$d/device" 2>/dev/null || echo ?)"
    case "$v" in
      0x1002)
        note=""
        if [ "$id" = "0x7550" ]; then
          note=" = RX 9070 XT 相当（RDNA4・gfx1201）。要 カーネル 6.16+/Mesa 25.2+"
          [ "${PROFILE:-}" = steamos ] && note="$note = SteamOS 3.8 以降"
        fi
        echo "GPU: AMD（device $id）$note"; found=1 ;;
      0x10de) echo "GPU: NVIDIA（device $id）→ kind は linux-cuda"; found=1 ;;
      0x8086) echo "GPU: Intel（device $id）"; found=1 ;;
    esac
  done
  [ "$found" = 1 ] || echo "GPU: 検出できませんでした（/sys/class/drm）"
  echo "Vulkan: $(command -v vulkaninfo >/dev/null && vulkaninfo --summary 2>/dev/null | grep -m1 -E 'deviceName|driverInfo' || echo '（vulkaninfo なし。Mesa の版は README の「GPU と Mesa」）')"
}

cmd_plan() {
  local profile=""
  if [ "${1:-}" = "--profile" ]; then profile="${2:-}"; fi
  [ -n "$profile" ] || profile="$(detect_profile)"
  case "$profile" in steamos|linux) ;; *) die "profile は steamos か linux です" ;; esac
  PROFILE="$profile"
  echo "機械の形（profile）: $profile$([ "$profile" = linux ] && echo "   kind の案: $(suggest_kind)")"
  detect_gpu
  echo
  if [ "$profile" = linux ]; then cmd_plan_linux; return; fi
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

cmd_plan_linux() {
  cat <<PLAN
# Ubuntu などの推論 PC（profile=linux）。ゲーム・SteamShine の検出は既定で切。OS の領域（/usr・/etc）は触らず、sudo を使わない。
A. ControlDeck を中継する形（upstream.mode=controldeck。当面の推奨）:
   同じ機械で ControlDeck（既定 :8765）が Strata・Radiance・llama.cpp などを動かし GPU を管理している間は、代理は何も起こさず /v1/* を
   ControlDeck のゲートウェイ（http://127.0.0.1:8765/api/v1/llm/v1。loopback は鍵が要らない）へ中継する。取得するものは無い。
     $0 install --upstream controldeck
B. 代理が llama-swap を動かす形（upstream.mode=llama-swap。ControlDeck が別の機械へ移ったあとの推論専用機向け）:
   GPU を取り合うので、ControlDeck のランタイムが GPU を持っている間は使わない。
   1. llama.cpp（公開の GitHub Release のビルドを使うのが楽。名前は版で変わる。要確認）: https://github.com/ggml-org/llama.cpp/releases
      - AMD + ROCm（/opt/rocm がある機械）: 「ubuntu-rocm」を含む zip があればそれ。無ければ自分で作る:
          cmake -B build -DGGML_HIP=ON -DAMDGPU_TARGETS=gfx1201 -DCMAKE_BUILD_TYPE=Release && cmake --build build -j   （R9700 は gfx1201。推測・要確認）
      - Vulkan（AMD・Intel・NVIDIA 共通で楽）: 「ubuntu-vulkan-x64」を含む zip
      - NVIDIA: CUDA ビルド（kind は linux-cuda）
      展開して $APP/llama.cpp/build/bin/llama-server（と同じ場所の共有ライブラリ）を置く。
   2. llama-swap（MIT）: https://github.com/mostlygeek/llama-swap/releases の linux_amd64 の tar.gz → $APP/bin/llama-swap
   3. モデル（*.gguf）: $APP/models/ の下へ（ControlDeck のモデルを使い回すなら models_dir を設定で向ける）。
   取得は利用者の許可を得てから（fetch は CONTROLDECK_ALLOW_FETCH=1 が要る）。取得したファイルの sha256 を公開の値と照らす。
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

steamshine_ports() {
  local base=47989 v
  v="$(sed -n 's/^[[:space:]]*port[[:space:]]*=[[:space:]]*\([0-9][0-9]*\)[[:space:]]*$/\1/p' "$HOME/.config/steamshine/sunshine.conf" 2>/dev/null | tail -n 1)"
  [ -n "$v" ] && base="$v"
  local o; for o in $STEAMSHINE_OFFSETS; do echo $((base + o)); done; echo 5353
}

# 口が使えるか: SteamShine の口と重ならない・ほかに聞いている物が無い（$1 = 口、$2 = 名前）
check_port() {
  local p="$1" name="$2"
  case "$p" in ''|*[!0-9]*) die "$name の口が数ではありません: $p" ;; esac
  if steamshine_ports | grep -qx "$p"; then die "$name の口 $p は SteamShine の口と重なります（$(steamshine_ports | tr '\n' ' ')を避けてください）"; fi
  if python3 - "$p" <<'PY'
import socket, sys
s = socket.socket()
try:
    s.bind(("0.0.0.0", int(sys.argv[1])))
except OSError:
    sys.exit(0)
sys.exit(1)
PY
  then die "$name の口 $p はほかの物が使っています（--port で別の口を選ぶ）"; fi
}

src_version() {  # $1 = 中身のフォルダ
  if [ -f "$1/VERSION" ]; then tr -d '[:space:]' < "$1/VERSION"; return; fi
  sed -n 's/^__version__ = "\([^"]*\)".*/\1/p' "$1/nodeagent.py" | head -n 1
}

# 署名・sha256 の確認。$1 = tar.gz、あとは --manifest/--sig。成功すると $VERIFIED_VERSION に版が入る
VERIFIED_VERSION=""
verify_pkg() {
  local tar="$1"; shift
  local manifest="" sig=""
  while [ $# -gt 0 ]; do
    case "$1" in --manifest) manifest="$2"; shift 2 ;; --sig) sig="$2"; shift 2 ;; *) die "不明な引数: $1" ;; esac
  done
  [ -f "$tar" ] || die "パッケージがありません: $tar"
  command -v python3 >/dev/null || die "python3 がありません"
  [ -n "$manifest" ] || manifest="$tar.manifest.json"
  [ -n "$sig" ] || sig="$tar.manifest.sig"
  local sums; sums="$(dirname "$tar")/SHA256SUMS"
  local actual; actual="$(sha256sum "$tar" | cut -d' ' -f1)"
  if [ -z "$PUBLIC_KEY_B64" ]; then
    [ "${CONTROLDECK_NODE_ALLOW_UNSIGNED:-}" = "1" ] || die "この install.sh には署名の公開鍵がありません。署名を確かめられないので入れません（試すだけなら CONTROLDECK_NODE_ALLOW_UNSIGNED=1。SHA256SUMS の照合だけ行う）"
    echo "警告: 署名を確かめていません（公開鍵なし）。SHA256SUMS の照合だけ行います" >&2
    [ -f "$sums" ] || die "SHA256SUMS が $(dirname "$tar") にありません"
    local want; want="$(awk -v f="$(basename "$tar")" '$2==f||$2=="*"f {print $1}' "$sums" | head -n 1)"
    [ -n "$want" ] || die "SHA256SUMS に $(basename "$tar") がありません"
    [ "$want" = "$actual" ] || die "sha256 が SHA256SUMS と合いません（改ざんか取得の失敗）"
    VERIFIED_VERSION=""
    return 0
  fi
  command -v openssl >/dev/null || die "openssl がありません（署名の確認に要る）"
  [ -f "$manifest" ] || die "署名つきの manifest がありません: $manifest"
  [ -f "$sig" ] || die "署名がありません: $sig"
  local tmp; tmp="$(mktemp -d)"
  python3 - "$PUBLIC_KEY_B64" "$sig" "$tmp" <<'PY' || { rm -rf "$tmp"; die "署名の形が正しくありません"; }
import base64, sys
pub, sigfile, tmp = sys.argv[1:]
raw = base64.b64decode(pub, validate=True)
assert len(raw) == 32
der = bytes.fromhex("302a300506032b6570032100") + raw  # Ed25519 の SubjectPublicKeyInfo
open(tmp + "/pub.pem", "w").write("-----BEGIN PUBLIC KEY-----\n" + base64.encodebytes(der).decode() + "-----END PUBLIC KEY-----\n")
open(tmp + "/sig.bin", "wb").write(base64.b64decode(open(sigfile).read().strip(), validate=True))
PY
  if ! openssl pkeyutl -verify -pubin -inkey "$tmp/pub.pem" -rawin -in "$manifest" -sigfile "$tmp/sig.bin" >/dev/null 2>&1; then
    rm -rf "$tmp"; die "署名が合いません（改ざん・別の鍵・取得の失敗）。入れません"
  fi
  rm -rf "$tmp"
  local fields
  fields="$(python3 - "$manifest" "$tar" "$actual" "$PKG_NAME" <<'PY'
import json, os, sys
m, tar, actual, name = sys.argv[1:]
d = json.load(open(m))
if d.get("name") != name: sys.exit("manifest の name が違います")
if d.get("sha256") != actual: sys.exit("sha256 が署名つきの manifest と合いません（パッケージの改ざん・取り違え）")
if d.get("size") != os.path.getsize(tar): sys.exit("サイズが署名つきの manifest と合いません")
print(d["version"])
PY
)" || die "manifest の確認に失敗しました"
  VERIFIED_VERSION="$fields"
  echo "署名を確認しました（版 $VERIFIED_VERSION・sha256 $actual）"
}

# tar.gz を $2 へ安全に展開する（絶対パス・.. ・リンク・特殊ファイルは断る）。中身は 1 つのフォルダ。
extract_pkg() {
  python3 - "$1" "$2" "$PKG_NAME" <<'PY'
import os, sys, tarfile
tar, dest, name = sys.argv[1:]
root = os.path.realpath(dest)
with tarfile.open(tar, "r:gz") as t:
    for m in t.getmembers():
        p = os.path.normpath(m.name)
        if os.path.isabs(m.name) or p.startswith("..") or not (m.isreg() or m.isdir()):
            sys.exit("危ない中身です: " + m.name)
        if not (p == "." or p.split(os.sep)[0].startswith(name + "-")):
            sys.exit("想定外の場所です: " + m.name)
        if not os.path.realpath(os.path.join(root, p)).startswith(root + os.sep):
            sys.exit("展開先の外へ出ます: " + m.name)
    for m in t.getmembers():
        m.mode = 0o755 if (m.isdir() or m.mode & 0o100) else 0o644
        m.uid = m.gid = 0; m.uname = m.gname = ""
        t.extract(m, root)
PY
}

# 置いた版のバイトコード（__pycache__）を先に作る（初回の起動でコンパイルの作業の頁を持たず、起動も速い・docs/ISSUES.md #28）。
# 署名の確認（manifest）は tar.gz に対するもので、これは確認の後に手元で作る物なので対象外。作れなくても入れる（Python は起動のときに自分で作る・
# 書けなくても import は失敗しない）。Python の版が上がって古くなっても、版のフォルダは利用者の物なので次の起動で書き直される（ファイル名に cpython-3xx が付く）。
compile_release() {
  local py=/usr/bin/python3; [ -x "$py" ] || py=python3
  "$py" -I -S -m compileall -q -f "$1" >/dev/null 2>&1 || echo "注意: バイトコードを作れませんでした（起動は初回だけ遅くメモリが多め）: $1" >&2
}

# $1 = 版の中身のフォルダ（nodeagent.py を含む）。releases/<版> へ置いて current を切り替える。前の版は previous に 1 つ残す。
deploy_release() {
  local src="$1" ver; ver="$(src_version "$src")"
  [ -n "$ver" ] || die "版が分かりません（VERSION も nodeagent.py の __version__ もありません）"
  case "$ver" in *[!0-9A-Za-z.-]*|"") die "版の形が正しくありません: $ver" ;; esac
  [ -f "$src/nodeagent.py" ] && [ -f "$src/gamedetect.py" ] || die "nodeagent.py / gamedetect.py がありません: $src"
  mkdir -p "$APP/releases" "$APP/bin" "$APP/models"
  local dest="$APP/releases/$ver" cur="" prev=""
  [ -L "$APP/current" ] && cur="$(basename "$(readlink "$APP/current")")"
  [ -L "$APP/previous" ] && prev="$(basename "$(readlink "$APP/previous")")"
  if [ "$cur" != "$ver" ]; then
    rm -rf "$dest.new"; mkdir -p "$dest.new"
    cp -p "$src/nodeagent.py" "$src/gamedetect.py" "$dest.new/"
    for f in agentops.py modelcache.py webui.py guard.sh install.sh README.md CONTRACT.md; do [ -f "$src/$f" ] && cp -p "$src/$f" "$dest.new/"; done
    printf '%s\n' "$ver" > "$dest.new/VERSION"
    chmod 644 "$dest.new/nodeagent.py" "$dest.new/gamedetect.py"; chmod 755 "$dest.new/install.sh" 2>/dev/null || true
    [ -f "$dest.new/agentops.py" ] && chmod 644 "$dest.new/agentops.py" "$dest.new/modelcache.py"
    [ -f "$dest.new/webui.py" ] && chmod 644 "$dest.new/webui.py"
    rm -rf "$dest"; mv "$dest.new" "$dest"
    compile_release "$dest"
    if [ -n "$cur" ]; then ln -sfn "releases/$cur" "$APP/previous.new" && mv -T "$APP/previous.new" "$APP/previous"; fi
    ln -sfn "releases/$ver" "$APP/current.new" && mv -T "$APP/current.new" "$APP/current"
  else
    echo "版 $ver はすでに current です（置き直しません）"
  fi
  # 残すのは current・previous・最後に正常だった版（lkg。ループのときの戻り先）だけ
  local keep_cur keep_prev keep_lkg d
  keep_cur="$(basename "$(readlink "$APP/current")")"; keep_prev=""
  [ -L "$APP/previous" ] && keep_prev="$(basename "$(readlink "$APP/previous")")"
  keep_lkg="$(cat "$STATE/lkg" 2>/dev/null | tr -d '[:space:]' || true)"
  for d in "$APP/releases"/*/; do
    d="$(basename "$d")"
    [ "$d" = "$keep_cur" ] || [ "$d" = "$keep_prev" ] || [ "$d" = "$keep_lkg" ] || rm -rf "$APP/releases/$d"
  done
  install_guard "$src"
  # 入れた時刻の印（guard.sh は、その版の異常終了のうち印より後の分だけを数える。戻した直後の入れ直しがすぐ戻されないように）
  mkdir -p "$STATE"; echo "$(date +%s) $ver" >> "$STATE/installed.log"
  if [ "$(wc -l < "$STATE/installed.log")" -gt 50 ]; then tail -n 20 "$STATE/installed.log" > "$STATE/installed.log.new" && mv -f "$STATE/installed.log.new" "$STATE/installed.log"; fi
  rm -rf "$APP/agent"   # 旧い配置（版なし）の代理のコード。設定・鍵・モデルは別の場所なので残る
}

# 起動の見張り（guard.sh）は版のフォルダの外に置く（壊れた版のコードに頼らずに戻すため）。文法が通るときだけ入れ替える
install_guard() {
  local src="$1"
  [ -f "$src/guard.sh" ] || return 0
  bash -n "$src/guard.sh" || { echo "注意: guard.sh の文法が通らないので、前の guard.sh のまま" >&2; return 0; }
  cp -p "$src/guard.sh" "$APP/guard.sh.new" && chmod 755 "$APP/guard.sh.new" && mv -f "$APP/guard.sh.new" "$APP/guard.sh"
}

# unit は SteamShine（steamshine.service.in）に倣う: systemd --user・Restart=on-failure・StartLimit・%t の XDG_RUNTIME_DIR と DBUS。
# 違う所: Type=notify と WatchdogSec（固まったら systemd が止める）、ExecStartPre の guard.sh（ループの検知と lkg への戻し）、
# OnFailure の recover（StartLimit に達したとき）、MemoryHigh/Max（漏れたら止めて起こし直し、異常として数える）。
write_unit() {
  mkdir -p "$UNIT_DIR"
  cat > "$UNIT_DIR/$UNIT" <<'UNITEOF'
[Unit]
Description=ControlDeck node agent
After=network-online.target
# 繰り返しの最後の砦（10 分に 5 回で止まり、OnFailure の recover が、試用中の版なら lkg へ戻す）。先に guard.sh の「10 分に 3 回」が効く
StartLimitIntervalSec=600
StartLimitBurst=5
OnFailure=controldeck-node-recover.service

[Service]
Type=notify
NotifyAccess=main
Environment=XDG_RUNTIME_DIR=%t
Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=%t/bus
Environment=MALLOC_ARENA_MAX=2
# 大きい本文（画像つきの会話・貸し借りの資料）を中継した後、空いたメモリを OS へ返す（docs/ISSUES.md #44）
Environment=MALLOC_TRIM_THRESHOLD_=1048576
ExecStartPre=/bin/bash %h/controldeck-node/guard.sh pre
# -I -S: site・利用者の site-packages を読まない（標準ライブラリだけ・起動が軽い）。
# モジュールとして import して起動する（スクリプトの直接起動はコンパイルの作業の頁が残り RssAnon が約 8 MB 多い・docs/ISSUES.md #28）。
# -I は sys.path にスクリプトのフォルダを入れないので、絶対パスの current を自分で先頭へ入れる（cwd は使わない）。引数は -c の後ろがそのまま sys.argv[1:]
ExecStart=/usr/bin/python3 -I -S -c 'import sys; sys.path.insert(0, "%h/controldeck-node/current"); import nodeagent; sys.exit(nodeagent.main())' run --config %h/.config/controldeck-node/config.json
Restart=on-failure
RestartSec=5
# 自動の再起動の途中では failed を経ず OnFailure を動かさない（StartLimit に達したときだけ動く。systemd 254 以降。古い systemd は
# 「知らない項目」の警告だけで無視し、その場合は guard.sh recover が Result を見て途中の失敗では何もしない）
RestartMode=direct
# exit 2 は設定の誤り。再起動しても直らないので繰り返さず、OnFailure の recover に判断させる（試用中の版なら前の版へ戻す）
RestartPreventExitStatus=2
WatchdogSec=60
# 止め方の予算: 依頼の中断と unload（3 秒）＋llama-swap の TERM の待ち（stop_timeout 15 秒）＋KILL の後の回収（5 秒）＋余裕 7 秒
TimeoutStopSec=30
# 芯の常駐は約 20MB。操作の処理（必要時起動）を 2 本まで足しても収まる上限。推論の子は自分の scope に置くので数えない
MemoryHigh=64M
MemoryMax=128M

[Install]
WantedBy=default.target
UNITEOF
  cat > "$UNIT_DIR/$RECOVER_UNIT" <<'UNITEOF'
[Unit]
Description=ControlDeck node agent recovery (start limit hit)

[Service]
Type=oneshot
ExecStart=/bin/bash %h/controldeck-node/guard.sh recover
UNITEOF
  write_ui_units
  systemctl --user daemon-reload
  systemctl --user enable "$UNIT" >/dev/null
  systemctl --user enable --now "$UI_SOCKET" >/dev/null 2>&1 || echo "注意: 手元の画面の socket を有効にできませんでした（systemctl --user status $UI_SOCKET）" >&2
  systemctl --user try-restart "$UI_UNIT" >/dev/null 2>&1 || true   # 起きていれば新しい版の画面で起こし直す（起きていなければ何もしない）
}

# 手元の Web 画面の unit・socket・デスクトップのアイコン。画面は芯と別の unit（MemoryMax=64M）。127.0.0.1 だけで待ち、使われなければ 5 分で終わる。
# 口 8794 は SteamShine（47984・47989〜47991・47998〜48000・48010）・代理（8791・8792・5800 台）と重ならない。
write_ui_units() {
  mkdir -p "$UNIT_DIR" "$(dirname "$DESKTOP_FILE")"
  cat > "$UNIT_DIR/$UI_SOCKET" <<'UIUNITEOF'
[Unit]
Description=ControlDeck node local web UI (socket activation; 127.0.0.1 only)

[Socket]
ListenStream=127.0.0.1:8794
BindIPv6Only=default

[Install]
WantedBy=sockets.target
UIUNITEOF
  cat > "$UNIT_DIR/$UI_UNIT" <<'UIUNITEOF'
[Unit]
Description=ControlDeck node local web UI (started on demand; exits after 5 minutes idle)
Requires=controldeck-node-ui.socket
After=controldeck-node-ui.socket

[Service]
Type=simple
Environment=XDG_RUNTIME_DIR=%t
ExecStart=/usr/bin/python3 -I -S -c 'import sys; sys.path.insert(0, "%h/controldeck-node/current"); import webui; sys.exit(webui.main())' --config %h/.config/controldeck-node/config.json --idle 300
# 芯とは別の unit・別のメモリ（芯の上限 MemoryMax=128M とは数えない）
MemoryMax=64M
NoNewPrivileges=yes
UIUNITEOF
  cat > "$DESKTOP_FILE" <<'DESKTOPEOF'
[Desktop Entry]
Type=Application
Name=ControlDeck ノード
Comment=ControlDeck のノードの代理の画面（つなぐ・今の状態）
Exec=xdg-open http://127.0.0.1:8794
Icon=network-server
Terminal=false
Categories=Utility;
DESKTOPEOF
}

# 動いていれば入れ替え後に起こし直す。動いていなければ、揃っていれば起こす
restart_if_needed() {
  local mode
  mode="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("upstream",{}).get("mode","llama-swap"))' "$CONF" 2>/dev/null || echo llama-swap)"
  if systemctl --user is-active --quiet "$UNIT" 2>/dev/null; then
    systemctl --user restart "$UNIT"; echo "動いていたので起こし直しました。"
  elif [ "$mode" = controldeck ] || { [ -x "$APP/bin/llama-swap" ] && [ -x "$APP/llama.cpp/build/bin/llama-server" ] && ls "$APP/models"/*.gguf >/dev/null 2>&1; }; then
    systemctl --user restart "$UNIT"; echo "起動しました。"
  else
    echo "llama-swap・llama-server・モデルがまだ無いので起動していません。手順: $0 plan （取得は利用者の許可を得てから）"
  fi
}

# 手で入れた版（install・install-pkg）を bad-versions から外す（利用者が明示して入れ直したため）。遠隔の更新（apply）は外さない
clear_bad_version() {
  local ver="$1"
  [ -f "$STATE/bad-versions" ] && grep -qx "$ver" "$STATE/bad-versions" || return 0
  grep -vx "$ver" "$STATE/bad-versions" > "$STATE/bad-versions.new" || true
  mv -f "$STATE/bad-versions.new" "$STATE/bad-versions"
  printf '{"ts":%s,"at":"%s","kind":"bad_version_cleared","version":"%s"}\n' "$(date +%s%N)" "$(date +%Y-%m-%dT%H:%M:%S)" "$ver" >> "$STATE/events.jsonl"
  echo "版 $ver を bad-versions から外しました（手で入れ直したため）"
}

cmd_install() {  # $HERE の中身を入れる。引数: --host（複数可）--allow（複数可）--port --tls --tunnel --profile --upstream
  local hosts=() allows=() port="8791" tls="self-signed" tunnel=false linger=false profile="" upstream="llama-swap"
  while [ $# -gt 0 ]; do
    case "$1" in
      --host) [ $# -ge 2 ] || die "--host に値がありません"; hosts+=("$2"); shift 2 ;;
      --allow) [ $# -ge 2 ] || die "--allow に値がありません"; allows+=("$2"); shift 2 ;; --port) port="$2"; shift 2 ;; --tls) tls="$2"; shift 2 ;; --tunnel) tunnel=true; shift ;;
      --linger) linger=true; shift ;;
      --profile) profile="$2"; shift 2 ;; --upstream) upstream="$2"; shift 2 ;;
      *) die "不明な引数: $1" ;;
    esac
  done
  command -v python3 >/dev/null || die "python3 がありません"
  local hosts_given=0
  if [ ${#hosts[@]} -gt 0 ]; then hosts_given=1; else hosts=("0.0.0.0"); fi
  local a; for a in "${allows[@]+"${allows[@]}"}"; do
    python3 -c 'import ipaddress,sys; ipaddress.ip_network(sys.argv[1], strict=False)' "$a" 2>/dev/null || die "--allow は CIDR で指定します（例 192.168.68.200/32）: $a"
  done
  [ -n "$profile" ] || profile="$(detect_profile)"
  case "$profile" in steamos|linux) ;; *) die "--profile は steamos か linux です" ;; esac
  case "$upstream" in llama-swap|controldeck) ;; *) die "--upstream は llama-swap か controldeck です" ;; esac
  if [ ! -f "$CONF" ]; then
    check_port "$port" "待ち受け"
    [ "$upstream" = controldeck ] || check_port 8792 "llama-swap"
    # 手元の画面の口。使われていても代理の導入は止めない（画面だけ使えない）
    (check_port "$UI_PORT" "手元の画面") 2>/dev/null || echo "注意: 手元の画面の口 $UI_PORT は使えません。画面の socket は起動しないかもしれません" >&2
  fi
  deploy_release "${SRC_DIR:-$HERE}"
  clear_bad_version "$(cat "$APP/current/VERSION")"
  mkdir -p "$CONF_DIR" "$STATE"
  chmod 700 "$STATE" "$CONF_DIR"
  local first=false
  if [ ! -f "$CONF" ] || ! grep -q api_key_sha256 "$CONF"; then first=true; fi
  if [ ! -f "$CONF" ]; then   # 既存の設定は書き換えない（版を上げても設定・鍵・証明書は残る）
    python3 - "$CONF" "$port" "$tls" "$tunnel" "$profile" "$upstream" "$([ "$profile" = linux ] && suggest_kind || true)" "${#hosts[@]}" "${hosts[@]}" "${allows[@]+"${allows[@]}"}" <<'PY'
import json, sys, os
path, port, tls, tunnel, profile, upstream, kind, nh = sys.argv[1:9]
rest = sys.argv[9:]
hosts, allows = rest[:int(nh)], rest[int(nh):]
cfg = {"listen_host": hosts[0] if len(hosts) == 1 else hosts, "listen_port": int(port), "tls": tls, "trusted_tunnel": tunnel == "true", "profile": profile}
if kind: cfg["kind"] = kind
if upstream != "llama-swap": cfg["upstream"] = {"mode": upstream}
if allows:
    cfg["allowed_peers"] = allows
json.dump(cfg, open(path, "w"), indent=2)
os.chmod(path, 0o600)
PY
  elif [ "$hosts_given" = 1 ] || [ ${#allows[@]} -gt 0 ]; then   # 既存の設定は、明示した項目だけ上書きする（控えを作り、前後を出す）
    python3 - "$CONF" "$hosts_given" "${#hosts[@]}" "${#allows[@]}" "${hosts[@]}" "${allows[@]+"${allows[@]}"}" <<'PY'
import json, os, shutil, sys, time
path, hg, nh, na = sys.argv[1:5]
rest = sys.argv[5:]
hosts, allows = rest[:int(nh)], rest[int(nh):]
cfg = json.load(open(path))
bak = path + ".bak-" + time.strftime("%Y%m%d-%H%M%S")
shutil.copy2(path, bak)
os.chmod(bak, 0o600)
changes = []
if hg == "1":
    changes.append(("listen_host", cfg.get("listen_host"), hosts[0] if len(hosts) == 1 else hosts))
if int(na):
    changes.append(("allowed_peers", cfg.get("allowed_peers"), allows))
for k, old, new in changes:
    print(f"設定を更新: {k}: {json.dumps(old)} → {json.dumps(new)}")
    cfg[k] = new
json.dump(cfg, open(path + ".new", "w"), indent=2)
os.chmod(path + ".new", 0o600)
os.replace(path + ".new", path)
print("設定の控え: " + bak)
PY
  fi
  local key=""
  if $first; then key="$(python3 "$APP/current/nodeagent.py" genkey --config "$CONF")"; fi
  tls="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("tls","self-signed"))' "$CONF")"
  port="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("listen_port",8791))' "$CONF")"
  local fp=""
  if [ "$tls" = "self-signed" ]; then
    python3 - "$CONF" "$APP/current" <<'PY'
import sys; sys.path.insert(0, sys.argv[2])
import nodeagent, pathlib
cfg = nodeagent.load_config(sys.argv[1])
nodeagent.ensure_cert(pathlib.Path(cfg["state_dir"]).expanduser(), cfg.get("cert_hosts", ["127.0.0.1", "localhost"]))
PY
    fp="$(python3 "$APP/current/nodeagent.py" fingerprint --config "$CONF")"
  fi
  write_unit
  # 起動: Game Mode（gamescope-session の自動ログイン）で user の systemd が立ち、default.target で動く（SteamShine と同じ）。
  # lingering は既定で有効にしない: 有効にすると SteamShine など同じ利用者の unit もログイン前に起きてしまう（SteamShine は linger を使わない決まり）。
  if $linger; then
    if [ -f "$UNIT_DIR/steamshine.service" ]; then
      echo "注意: SteamShine があるので lingering を有効にしません（ログイン前に SteamShine が起きてしまう）" >&2
    elif ! loginctl enable-linger "$USER" 2>/dev/null; then
      echo "注意: loginctl enable-linger に失敗しました。Game Mode のログイン後に起動します" >&2
    fi
  fi
  restart_if_needed
  echo "版: $(cat "$APP/current/VERSION")（前の版: $( [ -L "$APP/previous" ] && basename "$(readlink "$APP/previous")" || echo なし )。戻すなら: $APP/current/install.sh rollback）"
  echo
  echo "=== ControlDeck へ登録する値 ==="
  echo "  URL        : $([ "$tls" = "off" ] && echo http || echo https)://<このPCのIP>:$port"
  [ -n "$fp" ] && echo "  証明書 sha256: $fp   （自己署名。ControlDeck 側で固定する）"
  if [ -n "$key" ]; then
    echo "  鍵         : $key   （この 1 度だけ表示。保存されるのは sha256 だけ。控えてください）"
  else
    echo "  鍵         : （作成済み。作り直すなら $APP/current/nodeagent.py genkey --config $CONF）"
  fi
  profile="$(detect_profile)"
  if [ "$profile" = linux ]; then
    echo "  kind       : $(suggest_kind)（案。設定の kind で変えられる）  profile: linux  upstream: $(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("upstream",{}).get("mode","llama-swap"))' "$CONF")"
    echo "  trust: home_lan（自分の機械と明示したときだけ）"
  else
    echo "  kind       : steamos-vulkan（AMD なら steamos-rocm でも可）  profile: steamos  trust: home_lan（自分の機械と明示したときだけ）"
  fi
}

cmd_install_pkg() {
  [ $# -ge 1 ] || die "使い方: install-pkg <tar.gz> [--manifest m] [--sig s] [install の引数]"
  local tar="$1"; shift
  local vargs=() rest=()
  while [ $# -gt 0 ]; do
    case "$1" in --manifest|--sig) vargs+=("$1" "$2"); shift 2 ;; *) rest+=("$1"); shift ;; esac
  done
  verify_pkg "$tar" "${vargs[@]+"${vargs[@]}"}"
  local tmp; tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' RETURN
  extract_pkg "$tar" "$tmp"
  local dir; dir="$(find "$tmp" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  [ -n "$dir" ] || die "パッケージの中にフォルダがありません"
  if [ -n "$VERIFIED_VERSION" ] && [ "$(src_version "$dir")" != "$VERIFIED_VERSION" ]; then
    die "パッケージの中の版が署名つきの manifest（$VERIFIED_VERSION）と違います"
  fi
  SRC_DIR="$dir" cmd_install "${rest[@]+"${rest[@]}"}"
}

# 代理が受け取った更新を入れる。代理の外（systemd-run の一時の unit）で動く。失敗したら前の版へ戻す
cmd_apply() {
  [ $# -ge 1 ] || die "使い方: apply <tar.gz> [--dev]"
  local tar dev=false real t0 newver ok=false
  tar="$1"; shift
  [ "${1:-}" = "--dev" ] && dev=true
  real="$(realpath "$tar")"
  case "$real" in "$(realpath "$STATE")/incoming/"*) ;; *) die "apply は state の incoming の中のパッケージだけです" ;; esac
  exec 9>"$STATE/update.lock"
  flock -n 9 || die "ほかの更新が走っています"
  if [ "$(cat "$HOME/.local/state/steamshine/web-update.status" 2>/dev/null)" = "running" ]; then die "SteamShine の更新が走っています"; fi
  local tmp; tmp="$(mktemp -d)"
  write_result() {  # $1 = event, $2 = 理由
    printf '{"event":"%s","version":"%s","from":"%s","reason":"%s","at":"%s"}\n' "$1" "${newver:-}" "${from:-}" "$2" "$(date +%Y-%m-%dT%H:%M:%S)" > "$STATE/update.json"
  }
  local from; from="$( [ -L "$APP/current" ] && basename "$(readlink "$APP/current")" || echo "")"
  # どこで止まっても（verify_pkg の die を含む）結果を update.json に残す
  APPLY_DONE=false; APPLY_REASON=error
  trap '$APPLY_DONE || write_result update_failed "$APPLY_REASON"; rm -rf "${tmp:-}"' EXIT
  if $dev; then
    APPLY_REASON=dev_not_allowed
    [ "${CONTROLDECK_NODE_DEV_UPDATE:-}" = "1" ] || die "開発用の更新は代理からの指定のときだけ"
  else
    APPLY_REASON=bad_signature
    verify_pkg "$real"
  fi
  APPLY_REASON=bad_package
  extract_pkg "$real" "$tmp" || die "中身を展開できません"
  local dir; dir="$(find "$tmp" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  newver="$(src_version "$dir")"
  APPLY_REASON=not_dev_version
  if $dev; then case "$newver" in *dev*) ;; *) die "開発用の版ではありません";; esac; fi
  APPLY_REASON=manifest_mismatch
  if ! $dev && [ -n "$VERIFIED_VERSION" ] && [ "$newver" != "$VERIFIED_VERSION" ]; then die "版が manifest と違います"; fi
  APPLY_REASON=deploy_failed
  t0="$(date +%s)"
  deploy_release "$dir"
  rm -rf "$tmp"
  write_unit
  systemctl --user restart "$UNIT" || true
  local i=0
  while [ "$i" -lt "$APPLY_WAIT" ]; do        # 新しい版が起きて agent.json を書くまで待つ
    if python3 - "$STATE/agent.json" "$newver" "$t0" <<'PY'
import json, os, sys
try:
    d = json.load(open(sys.argv[1]))
    os.kill(int(d["pid"]), 0)
except Exception:
    sys.exit(1)
sys.exit(0 if d.get("version") == sys.argv[2] and float(d.get("started", 0)) >= float(sys.argv[3]) - 1 else 1)
PY
    then ok=true; break; fi
    sleep 1; i=$((i + 1))
  done
  rm -rf "$(dirname "$real")"
  APPLY_DONE=true
  if $ok; then
    write_result update_ok ""
    echo "入れました: $from → $newver"
  else
    cmd_rollback >/dev/null 2>&1 || true
    write_result update_rolled_back "not_started_in_${APPLY_WAIT}s"
    echo "新しい版 $newver が ${APPLY_WAIT} 秒のうちに起きなかったので $from へ戻しました" >&2
    exit 1
  fi
}

cmd_verify() {
  [ $# -ge 1 ] || die "使い方: verify <tar.gz> [--manifest m] [--sig s]"
  verify_pkg "$@"
  echo "OK"
}

cmd_rollback() {
  [ -L "$APP/previous" ] || die "前の版がありません"
  local cur prev
  cur="$(readlink "$APP/current")"; prev="$(readlink "$APP/previous")"
  [ -d "$APP/$prev" ] || die "前の版の中身がありません: $APP/$prev"
  ln -sfn "$cur" "$APP/previous.new" && mv -T "$APP/previous.new" "$APP/previous"
  ln -sfn "$prev" "$APP/current.new" && mv -T "$APP/current.new" "$APP/current"
  write_unit
  restart_if_needed
  echo "戻しました: $(basename "$cur") → $(basename "$prev")（もう一度 rollback で元へ）"
}

cmd_status() {
  [ -f "$APP/current/VERSION" ] && echo "版: $(cat "$APP/current/VERSION")"
  systemctl --user --no-pager status "$UNIT" || true
  if [ -s "$STATE/bad-versions" ]; then echo "bad-versions（ループで戻した版。手で install-pkg すると外れる）: $(tr '\n' ' ' < "$STATE/bad-versions")"; else echo "bad-versions: なし"; fi
  [ -f "$STATE/disabled" ] && echo "手動の「使わない」: オン（$STATE/disabled）" || echo "手動の「使わない」: オフ"
}

cmd_uninstall() {
  systemctl --user disable --now "$UNIT" 2>/dev/null || true
  systemctl --user disable --now "$UI_SOCKET" "$UI_UNIT" 2>/dev/null || true
  rm -f "$UNIT_DIR/$UNIT" "$UNIT_DIR/$RECOVER_UNIT" "$UNIT_DIR/$UI_UNIT" "$UNIT_DIR/$UI_SOCKET" "$DESKTOP_FILE"; systemctl --user daemon-reload || true
  rm -rf "$APP/agent" "$APP/releases" "$APP/current" "$APP/previous" "$APP/guard.sh"
  echo "代理と unit を消しました。残り: 設定 $CONF_DIR・状態/証明書 $STATE・llama.cpp/モデル $APP（--purge で全部消す）。lingering は必要なら: loginctl disable-linger $USER"
  if [ "${1:-}" = "--purge" ]; then rm -rf "$CONF_DIR" "$STATE" "$APP"; echo "全部消しました。"; fi
}

case "${1:-}" in
  install) shift; cmd_install "$@" ;;
  install-pkg) shift; cmd_install_pkg "$@" ;;
  verify) shift; cmd_verify "$@" ;;
  rollback) cmd_rollback ;;
  apply) shift; cmd_apply "$@" ;;
  version) [ -f "$APP/current/VERSION" ] && cat "$APP/current/VERSION" || src_version "$HERE" ;;
  plan) shift; cmd_plan "$@" ;;
  fetch) shift; cmd_fetch "$@" ;;
  status) cmd_status ;;
  uninstall) shift; cmd_uninstall "$@" ;;
  *) sed -n '2,24p' "$0"; exit 2 ;;
esac
