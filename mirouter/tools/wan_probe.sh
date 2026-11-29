#!/bin/sh
# 探测 WAN 口是否承载 IPTV（VLAN 43），不通则自动回滚交换机配置。
#
# 用法：sh wan_probe.sh [候选端口串]
#   默认 "4t 5t"（WAN 侧端口组，取自 switch1 的 VLAN 2 成员）
#
# 判定：eth0.43 起来后 5 秒内收到的包数增长，或能 ping 通 IPTV 网关。
# 两条都不满足即认为光猫没在这根线上送 VLAN 43，恢复原 VLAN 43 配置。
#
# 只在 WAN 口所属交换机上动 VLAN 43，VLAN 1/2 一律不碰。

SW=switch1
CAND=${1:-"4t 5t"}
IF=eth0.43
PARENT=eth0
ADDR=192.168.43.3/24
GW=192.168.43.1

# 取当前 VLAN 43 的端口串；不存在时输出空
v43_ports() {
  swconfig dev $SW show 2>/dev/null | awk '
    /^VLAN 43:/ { f = 1; next }
    f && /^VLAN [0-9]+:/ { exit }
    f && /ports:/ { sub(/^[ \t]*ports:[ \t]*/, ""); sub(/[ \t]+$/, ""); print; exit }
  '
}

rollback() {
  ip link del "$IF" 2>/dev/null
  if [ -n "$OLD" ]; then
    swconfig dev $SW vlan 43 set ports "$OLD" 2>/dev/null
    swconfig dev $SW set apply 2>/dev/null
    echo "[回滚] VLAN 43 恢复为 [$OLD]"
  else
    swconfig dev $SW vlan 43 set ports "" 2>/dev/null
    swconfig dev $SW set apply 2>/dev/null
    echo "[回滚] VLAN 43 原本不存在，已清空成员"
  fi
}

OLD=$(v43_ports)
echo "[当前] VLAN 43 ports = [${OLD:-无}]"
echo "[候选] VLAN 43 ports = [$CAND]"

swconfig dev $SW vlan 43 set ports "$CAND" 2>/dev/null || { echo "[失败] 端口串被拒绝，未做任何改动"; exit 1; }
swconfig dev $SW set apply 2>/dev/null || { echo "[失败] apply 失败，执行回滚"; rollback; exit 1; }
echo "[写入] 已应用 VLAN 43 = $CAND"

ip link show "$IF" >/dev/null 2>&1 || ip link add link "$PARENT" name "$IF" type vlan id 43 2>/dev/null
if ! ip link show "$IF" >/dev/null 2>&1; then
  echo "[失败] 无法创建 $IF，执行回滚"
  rollback
  exit 1
fi
ip link set "$IF" up 2>/dev/null
ip addr show dev "$IF" 2>/dev/null | grep -q "192.168.43.3/24" || ip addr add "$ADDR" dev "$IF" 2>/dev/null
echo "[接口] $IF up，地址 $ADDR"

sleep 2
R1=$(cat /sys/class/net/$IF/statistics/rx_packets 2>/dev/null)
sleep 5
R2=$(cat /sys/class/net/$IF/statistics/rx_packets 2>/dev/null)
R1=${R1:-0}; R2=${R2:-0}
DELTA=$((R2 - R1))

PINGOK=0
ping -c 3 -W 2 "$GW" >/dev/null 2>&1 && PINGOK=1

echo "[探测] 5 秒内收包 $DELTA 个；ping $GW $([ "$PINGOK" = "1" ] && echo 通 || echo 不通)"

if [ "$DELTA" -gt 10 ] || [ "$PINGOK" = "1" ]; then
  echo "[结果] WAN 口有 IPTV 信号，保留 VLAN 43 = $CAND 与 $IF"
  echo "[后续] 改 config.sh: IPTV_LINK='wan'  IFACE='$IF'，再 sh /data/iptv/start.sh"
  exit 0
fi

echo "[结果] 未收到 VLAN 43 流量，光猫未在该线路上送 IPTV"
rollback
exit 2
