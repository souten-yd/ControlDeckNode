#!/usr/bin/env bash
# ControlDeck ノードの代理の「起動の見張り」。版のフォルダの外（~/controldeck-node/guard.sh）に置き、壊れた版のコードを読まずに動く（bash と coreutils だけ）。
#   guard.sh pre      systemd の ExecStartPre。前の回が異常で止まったか（run/running の印が残っている）を数え、
#                     いまの版が WINDOW 秒の中で BURST 回以上異常で止まったら「ループ」とみなし、最後に正常だった版（lkg）へ設定の控えごと戻す。
#   guard.sh recover  systemd の OnFailure。StartLimit に達した・設定の誤り（exit 2）のときだけ動く（途中の失敗では何もしない）。
#                     試用中の版（lkg と違う版）なら lkg へ戻して起こし直す。試用中でなければ止めたままにして知らせる。
# 戻した版は bad-versions に書く（自動では入れ直さない。代理の update は明示の許可が無ければ断る）。
# 出来事は state の events.jsonl・recovery.json に残し、代理が次の起動で拾い、メインサーバーが /control/events で拾う。
set -u
APP="${CONTROLDECK_NODE_APP:-$HOME/controldeck-node}"
STATE="${CONTROLDECK_NODE_STATE:-$HOME/.local/share/controldeck-node}"
CONF="${CONTROLDECK_NODE_CONF:-$HOME/.config/controldeck-node/config.json}"
WINDOW="${CONTROLDECK_NODE_LOOP_WINDOW:-600}"   # 10 分
BURST="${CONTROLDECK_NODE_LOOP_BURST:-3}"       # 3 回
UNIT="controldeck-node.service"
NOW="${CONTROLDECK_NODE_NOW:-$(date +%s)}"

mkdir -p "$STATE/run"
chmod 700 "$STATE" 2>/dev/null || true

current() { [ -L "$APP/current" ] && basename "$(readlink "$APP/current")" || echo ""; }

event() {  # $1 = 種類、$2 = 本文の残り（JSON の断片。値は版の名前と数だけ）
  printf '{"ts":%s,"at":"%s","kind":"%s"%s}\n' "$(date +%s%N)" "$(date +%Y-%m-%dT%H:%M:%S)" "$1" "${2:+,$2}" >> "$STATE/events.jsonl"
}

crashes_in_window() {  # いまの版の、WINDOW 秒の中の異常な止まり方の回数。手で（または更新で）入れた時刻の印（installed.log）より後の分だけ数える
  [ -f "$STATE/starts.log" ] || { echo 0; return; }
  local mark=0
  [ -f "$STATE/installed.log" ] && mark="$(awk -v v="$1" '$2==v && $1+0>m {m=$1+0} END {print m+0}' "$STATE/installed.log")"
  awk -v v="$1" -v t="$((NOW - WINDOW))" -v m="$mark" '$2=="crash" && $3==v && $1>=t && $1>m {n++} END {print n+0}' "$STATE/starts.log"
}

rollback_to_lkg() {  # $1 = 理由。戻せたら 0
  local cur lkg n
  cur="$(current)"; lkg="$(cat "$STATE/lkg" 2>/dev/null | tr -d '[:space:]')"; n="$(crashes_in_window "$cur")"
  case "$lkg" in *[!0-9A-Za-z.-]*) lkg="" ;; esac
  if [ -z "$lkg" ] || [ "$lkg" = "$cur" ] || [ ! -f "$APP/releases/$lkg/nodeagent.py" ]; then
    printf '{"event":"loop_no_lkg","from":"%s","crashes":%s,"reason":"%s"}\n' "$cur" "$n" "$1" > "$STATE/recovery.json"
    event loop_no_lkg "\"from\":\"$cur\",\"crashes\":$n,\"reason\":\"$1\""
    return 1
  fi
  grep -qx "$cur" "$STATE/bad-versions" 2>/dev/null || echo "$cur" >> "$STATE/bad-versions"
  ln -sfn "releases/$cur" "$APP/previous.new" && mv -T "$APP/previous.new" "$APP/previous"
  ln -sfn "releases/$lkg" "$APP/current.new" && mv -T "$APP/current.new" "$APP/current"
  if [ -f "$STATE/lkg-config.json" ]; then      # 設定の形も戻す（壊れた版の設定は控えて残す）
    [ -f "$CONF" ] && cp -p "$CONF" "$CONF.bad-$cur"
    cp -p "$STATE/lkg-config.json" "$CONF.new" && chmod 600 "$CONF.new" && mv -f "$CONF.new" "$CONF"
  fi
  printf '{"event":"loop_rollback","from":"%s","to":"%s","crashes":%s,"reason":"%s"}\n' "$cur" "$lkg" "$n" "$1" > "$STATE/recovery.json"
  event loop_rollback "\"from\":\"$cur\",\"to\":\"$lkg\",\"crashes\":$n,\"reason\":\"$1\""
  return 0
}

cmd_pre() {
  local cur; cur="$(current)"
  if [ -f "$STATE/run/running" ]; then          # 前の回は異常で止まった（落ちた・見張りに止められた・メモリの上限）
    echo "$NOW crash $(cut -d' ' -f1 "$STATE/run/running" 2>/dev/null || echo "$cur")" >> "$STATE/starts.log"
    : > "$STATE/run/last-crash"
  fi
  if [ -n "$cur" ] && [ "$(crashes_in_window "$cur")" -ge "$BURST" ]; then
    rollback_to_lkg "loop" && cur="$(current)"
  fi
  echo "$NOW start $cur" >> "$STATE/starts.log"      # 戻した後の版で記録する（戻す前の版ではなく）
  if [ "$(wc -l < "$STATE/starts.log")" -gt 200 ]; then tail -n 100 "$STATE/starts.log" > "$STATE/starts.log.new" && mv -f "$STATE/starts.log.new" "$STATE/starts.log"; fi
  echo "$cur $NOW" > "$STATE/run/running"      # 代理が異常でなく終わったら消す（残っていれば次の回に「異常」と数える）
  exit 0                                         # 見張りの失敗で起動を止めない
}

trial_lkg() {  # 試用中（いまの版が最後に正常だった版と違う）で、戻す先の lkg が実在するなら、その lkg を出す。無ければ空
  local cur lkg
  cur="$(current)"; lkg="$(cat "$STATE/lkg" 2>/dev/null | tr -d '[:space:]')"
  case "$lkg" in *[!0-9A-Za-z.-]*) lkg="" ;; esac
  if [ -n "$lkg" ] && [ "$lkg" != "$cur" ] && [ -f "$APP/releases/$lkg/nodeagent.py" ]; then echo "$lkg"; fi
}

unit_prop() {  # systemctl --user show の 1 項目の値（読めなければ空）
  systemctl --user show "$UNIT" -p "$1" --value 2>/dev/null | head -n 1 | tr -d '[:space:]'
}

# OnFailure から呼ばれる。止まった理由が「StartLimit に達した」か「設定の誤り（exit 2。再起動しても直らない）」のときだけ動く。
# 自動の再起動の途中の失敗（古い systemd は RestartMode=direct を知らず、失敗のたびに OnFailure が動く）では何もしない。
#   試用中の版（lkg と違う版）で止まった → lkg へ設定の控えごと戻して起こし直す。
#   試用中でない（前から入っている版・lkg が無い）→ 起こさずに止めたままにし、出来事 start_limit（理由つき）を残す。
cmd_recover() {
  local cur result status why lkg detail
  cur="$(current)"; result="$(unit_prop Result)"; status="$(unit_prop ExecMainStatus)"
  if [ "$result" = "start-limit-hit" ]; then why="start_limit"
  elif [ "$result" = "exit-code" ] && [ "$status" = "2" ]; then why="config_error"
  else exit 0                                  # StartLimit に達していない（systemd がまだ起こし直す）
  fi
  lkg="$(trial_lkg)"
  if [ -n "$lkg" ] && rollback_to_lkg "$why"; then
    systemctl --user reset-failed "$UNIT" 2>/dev/null || true
    systemctl --user start --no-block "$UNIT" 2>/dev/null || true
  else
    detail=null
    if [ "$why" = "config_error" ] && [ -f "$STATE/run/config-error" ]; then   # 代理が書いた JSON の文字列 1 つ（ASCII）
      detail="$(head -n 1 "$STATE/run/config-error" | head -c 1500)"
      case "$detail" in \"*\") ;; *) detail=null ;; esac
    fi
    event start_limit "\"version\":\"$cur\",\"reason\":\"$why\",\"trial\":false,\"detail\":$detail"
    printf '{"event":"start_limit","version":"%s","reason":"%s","trial":false,"detail":%s}\n' "$cur" "$why" "$detail" > "$STATE/recovery.json"
  fi
  exit 0
}

case "${1:-}" in
  pre) cmd_pre ;;
  recover) cmd_recover ;;
  *) echo "使い方: guard.sh pre|recover" >&2; exit 2 ;;
esac
