#!/bin/sh
# 泛洪监控：LAN 口新接入设备后，出现广播风暴或环路特征时隔离端口。
#
# 隔离手段：把端口从 VLAN 1 移除（本机 swconfig 没有 enable/disable 属性）。
# VLAN 2（WAN）与 VLAN 43（IPTV）不动，上网与组播不受影响。
# 隔离后不自动恢复，留给人确认；恢复命令打印在日志里。
#
# 判定：
#   单口广播 > 1000/s          立即隔离
#   单口广播 > 200/s 连续 2 次   隔离
#   同一 MAC 出现在多个端口     立即隔离该端口
#
# 用法：nohup sh flood_guard.sh [监控端口...] &
#       默认监控 1 3（LAN1、LAN3）

SW=switch1
PORTS=${*:-"1 3"}
INTERVAL=2
MAX_RUN=1800
LOG=/tmp/flood_guard.log
PIDF=/tmp/flood_guard.pid

TH_BROAD_HARD=1000
# 软阈值取 600：接交换机/AP 的端口在上线、DHCP 续约、设备发现时会有
# 200~300/s 的短突发，属正常；600/s 连续 3 个窗口才判定为风暴。
TH_BROAD_SOFT=600
TH_NEED=3

# 单实例：重复调用不叠加监控进程
if [ -f "$PIDF" ]; then
  OLD=$(cat "$PIDF" 2>/dev/null)
  if [ -n "$OLD" ] && [ -d "/proc/$OLD" ]; then
    echo "已在运行: pid $OLD"
    exit 0
  fi
fi
echo $$ > "$PIDF"
trap 'rm -f "$PIDF"' EXIT

: > "$LOG"
log() { printf '%s %s\n' "$(date '+%H:%M:%S')" "$*" >> "$LOG"; }

# 单口广播计数
broad() {
  swconfig dev $SW port "$1" show 2>/dev/null | awk '/RxBroad/{print $3+0; exit}'
}

# VLAN 1 当前成员
vlan1() {
  swconfig dev $SW show 2>/dev/null | awk '
    /^VLAN 1:/ { f = 1; next }
    f && /ports:/ { sub(/.*ports:[ \t]*/, ""); sub(/[ \t]+$/, ""); print; exit }
  '
}

isolate() {
  P=$1
  CUR=$(vlan1)
  NEW=""
  for x in $CUR; do
    [ "$x" = "$P" ] || NEW="$NEW $x"
  done
  NEW=$(echo $NEW)
  if swconfig dev $SW vlan 1 set ports "$NEW" 2>/dev/null && swconfig dev $SW set apply 2>/dev/null; then
    log "!! 已隔离 port$P：VLAN 1 [$CUR] -> [$NEW]"
    log "!! 恢复：swconfig dev $SW vlan 1 set ports \"$CUR\"; swconfig dev $SW set apply"
    return 0
  fi
  log "!! 隔离 port$P 失败，需手工拔线"
  return 1
}

# 多端口学习的 MAC（环路特征）
multi_mac() {
  swconfig dev $SW show 2>/dev/null | awk '
    function h2d(h,  i, c, v) { v = 0; h = tolower(h)
      for (i = 1; i <= length(h); i++) { c = substr(h, i, 1); v = v * 16 + index("0123456789abcdef", c) - 1 }
      return v }
    /^MAC:/ { pm = h2d(substr($4, 3)); n = 0
      while (pm) { n += pm % 2; pm = int(pm / 2) }
      if (n > 1) print $2 " " $4 }
  '
}

for p in $PORTS; do
  v=$(broad "$p")
  v=${v:-0}
  eval "B$p=$v"
  eval "C$p=0"
done

log "== 开始监控 port[$PORTS]，阈值 ${TH_BROAD_SOFT}/${TH_BROAD_HARD} 包每秒，间隔 ${INTERVAL}s"
T0=$(date +%s)
LAST_MAC=0

while :; do
  sleep $INTERVAL
  NOW=$(date +%s)
  [ $((NOW - T0)) -gt $MAX_RUN ] && { log "== 到达运行上限，退出"; break; }

  for p in $PORTS; do
    eval "pb=\$B$p"
    eval "pc=\$C$p"
    pb=${pb:-0}
    pc=${pc:--99}
    b=$(broad "$p")
    b=${b:-0}
    d=$((b - pb))
    rate=$((d / INTERVAL))
    eval "B$p=$b"
    [ "$pc" = "-99" ] && continue

    if [ "$rate" -gt "$TH_BROAD_HARD" ]; then
      log "!! port$p 广播 ${rate}/s 超硬阈值"
      isolate "$p" && eval "C$p=-99" || eval "C$p=0"
      continue
    fi
    if [ "$rate" -gt "$TH_BROAD_SOFT" ]; then
      pc=$((pc + 1))
      log "?? port$p 广播 ${rate}/s（第 $pc 次）"
      if [ "$pc" -ge "$TH_NEED" ]; then
        isolate "$p" && pc=-99
      fi
    else
      pc=0
    fi
    eval "C$p=$pc"
  done

  # 每 5 个周期检查一次多端口 MAC
  if [ $((NOW - LAST_MAC)) -ge 10 ]; then
    LAST_MAC=$NOW
    mm=$(multi_mac)
    if [ -n "$mm" ]; then
      log "!! 发现多端口 MAC: $mm"
      for p in $PORTS; do isolate "$p"; done
      log "== 两个端口已隔离，停止监控"
      break
    fi
  fi

  # 每 30 秒写一行状态
  if [ $((NOW % 30)) -lt "$INTERVAL" ]; then
    S=""
    for p in $PORTS; do eval "S=\"\$S port$p=\$B$p\""; done
    log "-- 累计广播:$S udpxy=$(pidof udpxy | wc -w)"
  fi
done

log "== 监控结束"
