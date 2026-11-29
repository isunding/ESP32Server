#!/bin/sh
# 无线漫游服务（miwifi-roam）开关。
#
#   roam.sh on    启用：写 ROAM_ENABLE=1、同步配置、启动服务
#   roam.sh off   停用：写 ROAM_ENABLE=0、同步配置、停止服务（默认状态）
#   roam.sh       查看当前配置与进程状态
#
# 单台路由不需要漫游，默认停用。组 mesh（多台小米路由无缝切换）时启用。
# 配置写在 /data/iptv/etc/config.sh，由 start.sh 每次执行时同步读入，
# 因此重启后状态不会丢；若只 start 服务而不改配置，start.sh 会在一分钟内停掉它。

BASE=$(sed -n "s/^PREFIX=['\"]*\([^'\"]*\)['\"]*$/\1/p" /data/iptv/etc/config.sh 2>/dev/null | head -n1)
[ -n "$BASE" ] || BASE=/data/iptv
CONF=$BASE/etc/config.sh
SVC=miwifi-roam

cur() {
  sed -n "s/^ROAM_ENABLE=['\"]*\([0-9]*\)['\"]*$/\1/p" "$CONF" 2>/dev/null | head -n1
}

# 用临时文件改写再覆盖，避免 sed -i 依赖 rename 与原文件属性
set_val() {
  v=$1
  if grep -q '^ROAM_ENABLE=' "$CONF" 2>/dev/null; then
    sed "s/^ROAM_ENABLE=.*/ROAM_ENABLE='$v'/" "$CONF" > /tmp/roam.conf.$$ && cat /tmp/roam.conf.$$ > "$CONF"
  else
    cp -f "$CONF" /tmp/roam.conf.$$ && printf "\n# 无线漫游(miwifi-roam), 0=停用 1=启用\nROAM_ENABLE='%s'\n" "$v" >> /tmp/roam.conf.$$ && cat /tmp/roam.conf.$$ > "$CONF"
  fi
  rm -f /tmp/roam.conf.$$
}

sync_conf() {
  # /etc 是 ramfs，start.sh 靠这份副本读配置
  cp -f "$CONF" /etc/iptv/config.sh 2>/dev/null
}

case "$1" in
  on)
    set_val 1
    sync_conf
    /etc/init.d/$SVC enable >/dev/null 2>&1
    /etc/init.d/$SVC start >/dev/null 2>&1
    sleep 2
    if [ -n "$(pidof $SVC)" ]; then
      echo "miwifi-roam 已启用, pid=$(pidof $SVC)"
    else
      echo "miwifi-roam 启动失败, 检查 /etc/init.d/$SVC 与无线配置" >&2
      exit 1
    fi
    ;;
  off)
    set_val 0
    sync_conf
    /etc/init.d/$SVC stop >/dev/null 2>&1
    /etc/init.d/$SVC disable >/dev/null 2>&1
    echo "miwifi-roam 已停用"
    ;;
  ''|status)
    echo "ROAM_ENABLE=$(cur)"
    echo "pid=[$(pidof $SVC)]"
    echo "用法: $0 on|off"
    ;;
  *)
    echo "用法: $0 on|off" >&2
    exit 2
    ;;
esac
