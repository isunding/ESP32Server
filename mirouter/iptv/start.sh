#!/bin/sh
# IPTV 服务启动/保活 — 可重复执行
#
# 接入方式由 /etc/iptv/config.sh 的 IPTV_LINK 决定：
#   lan2  光猫 trunk 接 LAN2，本脚本下发交换机 VLAN 43 = "2t 6t"（缺省）
#   wan   IPTV 复用 WAN 口，本脚本下发 VLAN 43 = "4t 5t"（WAN 侧）
# 接口名与组播地址同样取自 config.sh 的 IFACE / IPTV_ADDR。
#
# 本脚本由 cron 每分钟执行一次, 分两段:
#   快路径(每分钟): 只做服务保活与 rtp2httpd 参数核对, 不读配置、不碰交换机。
#   慢路径(开机一次 / config.sh 变更后): 下发 VLAN、建接口、校内核参数、
#     注入 nginx 路由、同步页面。完成后在 /tmp 落标记, 之后走快路径。
# /tmp 是 tmpfs, 重启自动清空, 故每次开机必然重跑一次慢路径。
# 需要强制重跑慢路径时(例如手工改过 swconfig): rm /tmp/iptv/full.ok
BASE=/data/iptv
CONF=/etc/nginx/miwifi-webinitrd.conf
NGMARK='# iptv-routes v2'

mkdir -p /etc/iptv "$BASE/www/iptv" /var/run/iptv /tmp/iptv 2>/dev/null

# ---------------------------------------------------------------- 服务保活
# 两条路径共用。依赖 BASE / IPTV_IFACE / IPTV_ADDR / ROAM, 由调用方准备好。
keepalive() {
  # 一次扫 /proc 取进程名与 pid。多次 pidof 每次都要遍历全部进程(本机 133 个),
  # 实测 6 次 pidof 约 240ms, 一次扫 /proc 配合 read 内建约 40ms。
  K_UD=; K_R2=; K_UH=; K_RM=
  for d in /proc/[0-9]*; do
    read -r K_N 2>/dev/null < "$d/comm" || continue
    case "$K_N" in
      udpxy)       K_UD=1 ;;
      rtp2httpd)   K_R2="$K_R2 ${d#/proc/}" ;;
      uhttpd)      K_UH=1 ;;
      miwifi-roam) K_RM=1 ;;
    esac
  done

  # udpxy: 组播转 HTTP, 监听 12123, 从 IPTV VLAN 收组播
  [ -n "$K_UD" ] || "$BASE/bin/udpxy" -p 12123 -m "$IPTV_ADDR" -c 10 -B 65536 -T -S >/dev/null 2>&1 &

  # rtp2httpd 参数自愈: 开机早期配置未就绪时可能带着缺省 IFACE 启动, 之后只按
  # 进程存在与否判断就不再重拉, 于是长期绑在不存在的接口上。此时拉流失败、目标
  # 接口 rx_packets 零增量, 与"上游没有组播"表现完全相同。SIGUSR1 只换 worker
  # 不换参数, 必须让整个进程退出, 由下面一段按当前配置重新拉起。
  K_STALE=
  # 只在目标接口确实存在时才动手: 接口没起来说明环境未就绪, 杀掉也拉不起来,
  # 反而会变成每分钟 kill 一次、流一直断。
  if [ -e "/sys/class/net/$IPTV_IFACE" ]; then
    for p in $K_R2; do
      case "$(tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null)" in
        *" -r $IPTV_IFACE "*) ;;
        *) K_STALE=1 ;;
      esac
    done
  fi
  if [ -n "$K_STALE" ]; then
    for p in $K_R2; do kill "$p" 2>/dev/null; done
    sleep 2
    K_R2=
  fi

  # rtp2httpd: 网页播放器 / 状态面板 / EPG, 监听 5140
  if [ -z "$K_R2" ]; then
    # -O '*' : CORS 允许任意来源（电视/手机 App 跨域拉流需要）
    # --external-m3u-update-interval: 重读 M3U 与重抓 EPG 的间隔（秒）。
    #   build 时仅在 M3U 内容变化才发 HUP，这里的间隔作为兜底。
    # -B 2097152 : UDP 接收缓冲 2MB。4K 源实测约 5MB/s, 2MB 约 0.42 秒,
    #   512KB 只有 0.1 秒, 调度抖动或链路重传即可抽空, 表现为卡顿。
    #   实际值受上面 rmem_max 的限制, 改这里必须同时确认那里已放开。
    "$BASE/bin/rtp2httpd" -l 0.0.0.0:5140 -r "$IPTV_IFACE" -m 10 -B 2097152 -O '*' \
      -M "file://$BASE/www/iptv/iptv-r2h.m3u" -I 0 --external-m3u-update-interval 43200 \
      --pid-file /var/run/rtp2httpd.pid >/dev/null 2>&1 &
  fi

  # uhttpd: 前端 + CGI, 监听 8088
  [ -n "$K_UH" ] || /usr/sbin/uhttpd -h "$BASE/www" -p 8088 -x /cgi-bin -t 60 -T 30 >/dev/null 2>&1 &

  # 无线漫游(miwifi-roam): ROAM=0 时停用。UPnP(miniupnpd) 不在此列, BT 依赖它。
  if [ "$ROAM" = '0' ] && [ -n "$K_RM" ]; then
    /etc/init.d/miwifi-roam stop >/dev/null 2>&1
  fi
}

# ---------------------------------------------------------------- 节目单节流
# epg 命令本身约 100ms CPU。上游每天凌晨才补出当天节目, 每 5 分钟检查一次足够。
# 用 /proc/uptime 的整数秒比较, read 是内建, 不产生进程; 重启后 /tmp 清空会立即跑一次。
epg_tick() {
  read -r EPG_NOW _ 2>/dev/null < /proc/uptime
  EPG_NOW=${EPG_NOW%.*}
  # 节流标记在 /tmp, 重启即失。标记缺失(首次)或内容不可解析时立即执行一次,
  # 之后按 300 秒节流。开机早期 uptime 很小, 故不能用"距 0 是否满 300 秒"判断。
  read -r EPG_LAST 2>/dev/null < /tmp/iptv/epg.up
  case "$EPG_LAST" in
    ''|*[!0-9]*) ;;
    *) [ $((EPG_NOW - EPG_LAST)) -ge 300 ] || return 0 ;;
  esac
  "$BASE/iptv" epg >/dev/null 2>&1
  printf '%s\n' "$EPG_NOW" > /tmp/iptv/epg.up 2>/dev/null
}

# ---------------------------------------------------------------- 快路径
# 标记齐备且 config.sh 不比标记新, 说明慢路径已完成、配置未变。
# params.sh 用 source 读入(0 次 fork), 避免每分钟再 sed 一遍配置。
if [ -f /tmp/iptv/full.ok ] && [ -f /tmp/iptv/params.sh ] \
   && [ ! "$BASE/etc/config.sh" -nt /tmp/iptv/full.ok ]; then
  . /tmp/iptv/params.sh
  keepalive
  epg_tick
  exit 0
fi

# ---------------------------------------------------------------- 配置与频道库
# /data 尚未挂载时开机早期的 cron 可能抢跑: 此刻读不到 config.sh, 后面会退回缺省
# lan2/eth1.43, 把交换机写成 2t 6t、还建出多余的 eth1.43。直接返回, 等下一分钟。
[ -s "$BASE/etc/config.sh" ] || exit 0

# 配置放在 /etc/iptv (ramfs)。内容没变就不再覆写。
if ! cmp -s "$BASE/etc/config.sh" /etc/iptv/config.sh 2>/dev/null; then
  cp -f "$BASE/etc/config.sh" /etc/iptv/config.sh 2>/dev/null
fi

# ---------------------------------------------------------------- 接入方式
# 必须在 config.sh 就位之后读取, 否则取到的是缺省值。
# lan2: 光猫 trunk 接 LAN2, 由本脚本下发交换机 VLAN 43 = "2t 6t"。
# wan:  IPTV 复用 WAN 口, 交换机 VLAN 43 = "4t 5t" (WAN 侧), 接口为 eth0.43。
# 缺省 lan2, 与既有部署一致; 换机只改 config.sh, 不改本脚本。
cfgval() {
  sed -n "s/^$1=['\"]*\([^'\"]*\)['\"]*$/\1/p" /etc/iptv/config.sh 2>/dev/null | head -n1
}
IPTV_LINK=$(cfgval IPTV_LINK)
[ -n "$IPTV_LINK" ] || IPTV_LINK='lan2'
IPTV_IFACE=$(cfgval IFACE)
[ -n "$IPTV_IFACE" ] || IPTV_IFACE='eth1.43'
IPTV_ADDR=$(cfgval IPTV_ADDR)
[ -n "$IPTV_ADDR" ] || IPTV_ADDR='192.168.43.3'

# 只有 /etc/iptv 为空 (重启后) 才从种子恢复, 否则会覆盖掉扫描结果
if [ ! -s /etc/iptv/channels.tsv ]; then
  if [ -s "$BASE/etc/channels.tsv.persist" ]; then
    cp -f "$BASE/etc/channels.tsv.persist" /etc/iptv/channels.tsv 2>/dev/null
  else
    cp -f "$BASE/etc/channels.tsv" /etc/iptv/channels.tsv 2>/dev/null
  fi
fi
# 权限一次性校正 (两个文件一次 chmod), 防止被误改后 CGI 读不到
chmod 644 /etc/iptv/config.sh /etc/iptv/channels.tsv 2>/dev/null

# 把扫描结果持久化 (/etc 是 ramfs, 重启会丢)。
# 用 ramfs 里的 md5 与上次比对, 内容没变就不去读 flash 上的副本。
dbm=$(md5sum /etc/iptv/channels.tsv 2>/dev/null | cut -d' ' -f1)
if [ -n "$dbm" ]; then
  if [ "$dbm" != "$(cat /tmp/iptv/db.md5 2>/dev/null)" ] || [ ! -s "$BASE/etc/channels.tsv.persist" ]; then
    # 只持久化“有效结果”（含在线/失效），避免把全 -1 写入
    if grep -qv '	-1	' /etc/iptv/channels.tsv 2>/dev/null; then
      cp -f /etc/iptv/channels.tsv "$BASE/etc/channels.tsv.persist" 2>/dev/null
    fi
    printf '%s\n' "$dbm" > /tmp/iptv/db.md5 2>/dev/null
  fi
fi

# ---------------------------------------------------------------- 交换机 VLAN
# 两种接法各有固定目标串, 都只含 WAN/LAN2 侧与 CPU, 不含 LAN1/LAN3:
#   lan2 -> "2t 6t"  (LAN2 tagged + CPU tagged)
#   wan  -> "4t 5t"  (WAN 侧 tagged + CPU tagged)
# 把 LAN3 带进 VLAN 43 会与光猫/机顶盒形成环路, 整网被封; 端口串是固定字面量,
# 不做任何拼接。每次独立读取当前状态, 只做“与目标不一致才下发”的减负。
if [ "$IPTV_LINK" = 'lan2' ]; then

# LAN1/LAN2/LAN3 都保持 VLAN1 (正常上网)
if ! swconfig dev switch1 show 2>/dev/null | grep -A2 '^VLAN 1' | grep -q 'ports: 1 2 3 6'; then
  swconfig dev switch1 vlan 1 set ports "1 2 3 6"
  swconfig dev switch1 port 1 set pvid 1
  swconfig dev switch1 port 2 set pvid 1
  swconfig dev switch1 port 3 set pvid 1
  swconfig dev switch1 set apply
fi

# IPTV: 光猫 trunk 接 LAN2, 只有 LAN2(tagged 43) + LAN CPU(6t)
if ! swconfig dev switch1 show 2>/dev/null | grep -A2 '^VLAN 43' | grep -q 'ports: 2t 6t'; then
  swconfig dev switch1 vlan 43 set ports "2t 6t"
  swconfig dev switch1 set apply
fi

else

# IPTV: 单线复用, WAN 侧端口组 tagged 43 + CPU, VLAN 1/2 不动。
# 重启后运行时可能被打回默认, 与目标不一致就重新下发。
if ! swconfig dev switch1 show 2>/dev/null | grep -A2 '^VLAN 43' | grep -q 'ports: 4t 5t'; then
  swconfig dev switch1 vlan 43 set ports "4t 5t"
  swconfig dev switch1 set apply
fi

fi

# ---------------------------------------------------------------- IPTV 接口
# 接口名与地址都取自 config.sh (IFACE / IPTV_ADDR), 父接口与 VLAN id 从接口名拆出:
# eth1.43 或 eth0.43 都可以, 不再写死。
# 清理旧接口: 只在真的存在时才下发, 否则每分钟三次无效 ip 调用
for l in eth1.46 eth0.45 eth1.45; do
  [ -e "/sys/class/net/$l" ] && ip link del "$l" 2>/dev/null
done

# 清掉另一种接法留下的 43 接口。两个接口同挂 192.168.43.3 会出现双地址双路由,
# IGMP join 可能走错口。只删与本机 IFACE 不同的那一个, 同名单个不受影响。
case "$IPTV_IFACE" in
  eth0.43) OTHER_IF='eth1.43' ;;
  eth1.43) OTHER_IF='eth0.43' ;;
  *)       OTHER_IF='' ;;
esac
if [ -n "$OTHER_IF" ] && [ -e "/sys/class/net/$OTHER_IF" ]; then
  ip link del "$OTHER_IF" 2>/dev/null
fi

if [ ! -e "/sys/class/net/$IPTV_IFACE" ]; then
  ip link add link "${IPTV_IFACE%.*}" name "$IPTV_IFACE" type vlan id "${IPTV_IFACE##*.}"
fi
# 两条都是幂等操作: 已 up / 地址已存在时返回 EEXIST, 不做额外判断反而更省。
ip link set "$IPTV_IFACE" up 2>/dev/null
ip addr add "$IPTV_ADDR/24" dev "$IPTV_IFACE" 2>/dev/null

# ---------------------------------------------------------------- 内核接收缓冲
# rtp2httpd 的 -B 由 setsockopt 下发, 会被 net.core.rmem_max 截断: 默认 163840
# 使 -B 2097152 实际只有 160KB, 4K 流 (约 5MB/s) 只剩 32ms 余量, 抖动即丢包花屏。
# /etc 是 ramfs, sysctl.conf 与 sysctl.d/* 重启即失, 所以每次执行时校准一次。
RMAX=/proc/sys/net/core/rmem_max
[ "$(cat "$RMAX" 2>/dev/null)" = "2097152" ] || echo 2097152 > "$RMAX" 2>/dev/null

# ---------------------------------------------------------------- 停用无关服务
# 无线漫游(miwifi-roam)在单台部署下不参与业务, 默认停用; 组 mesh 时把
# config.sh 的 ROAM_ENABLE 改为 1, 或执行 roam.sh on。停止动作在 keepalive() 里。
# UPnP(miniupnpd)必须保留: BT / PT 做种依赖它自动建立端口映射。
ROAM=$(cfgval ROAM_ENABLE)
[ -n "$ROAM" ] || ROAM='0'

# ---------------------------------------------------------------- 服务保活
# 慢路径下变量已就绪, 与快路径共用 keepalive()。
keepalive

# ---------------------------------------------------------------- 一次性系统配置
# NTP 服务端: 让内网设备以 10.0.0.1 作为时间源 (UDP 123)。
# uci 读写与 sysntpd 重启只需做一次, 成功后在 /tmp 留标记, 重启后自动重做。
if [ ! -f /tmp/iptv/ntp.ok ]; then
  if uci get system.ntp >/dev/null 2>&1; then
    if [ "$(uci get system.ntp.enable_server 2>/dev/null)" != "1" ]; then
      uci set system.ntp.enable_server='1'; uci commit system
      /etc/init.d/sysntpd restart 2>/dev/null
    fi
    : > /tmp/iptv/ntp.ok 2>/dev/null
  fi
fi

# conntrack 上限: 默认 16384 对家用过大, 占内核 Slab。
# 用 read 内建直接读 /proc, 不起进程, 因此不必加标记。
read -r ctm 2>/dev/null < /proc/sys/net/netfilter/nf_conntrack_max
case "$ctm" in
  ''|*[!0-9]*) ;;
  *) [ "$ctm" -gt 8192 ] && echo 8192 > /proc/sys/net/netfilter/nf_conntrack_max 2>/dev/null ;;
esac

# 天气历史数据: 一次性回填过去 7 天 (纯数据, 不含代码), 缓存 12 小时
if [ -f "$BASE/www/cgi-bin/weatherhist" ] && [ ! -s /tmp/weather_hist.json ]; then
  QUERY_STRING="a=history" sh "$BASE/www/cgi-bin/weatherhist" >/dev/null 2>&1
fi

# ---------------------------------------------------------------- 原厂 common.js 副本
# 缺了 /js/common.js 直接 404, 管理页下半截脚本不执行, 右下角也不出"路由控制台"入口。
# 每次执行都自检: 原厂文件变化(固件升级)或副本缺失时重建, 用 /tmp 里的
# md5 判重, 稳态下只有一次 md5sum。
CM="$BASE/www/inject/common.js"
CM_SRC='/www/js/common.js'
if [ -f "$CM_SRC" ] && [ -f "$BASE/www/inject/patch.js" ]; then
  cm_now=$(md5sum "$CM_SRC" 2>/dev/null | cut -d' ' -f1)
  if [ -n "$cm_now" ] && { [ ! -s "$CM" ] || [ "$cm_now" != "$(cat /tmp/iptv/common.src.md5 2>/dev/null)" ]; }; then
    cat "$CM_SRC" "$BASE/www/inject/patch.js" > "$CM" 2>/dev/null
    chmod 644 "$CM" 2>/dev/null
    printf '%s\n' "$cm_now" > /tmp/iptv/common.src.md5 2>/dev/null
  fi
fi

# ---------------------------------------------------------------- nginx 路由
# /manage/ 前端 + /iptv/ 播放列表(地址不变) + 各 CGI + 原厂页面注入。
#
# 注入是幂等的, 但逐条检查要跑十几个 grep 和 8 次 add_route, 每分钟一次纯属浪费。
# 全部检查通过后在配置末尾留一行 NGMARK, 之后只比对这一行就整段跳过。
# 固件重新生成配置、换机、或新增路由时 (NEW: 请同步修改 NGMARK 的版本号),
# 标记不存在或版本不符, 会自动重新注入。
if [ -f "$CONF" ] && ! grep -qF "$NGMARK" "$CONF" 2>/dev/null; then
  CHANGED=0
  cp -f "$CONF" /tmp/miwifi-webinitrd.conf.bak 2>/dev/null

  # 逐条路由检查并补齐（每条独立判断，缺哪个补哪个）
  add_route() {
    ep="$1"
    grep -q "location = /cgi-bin/$ep" "$CONF" 2>/dev/null && return 0
    printf '\n    location = /cgi-bin/%s {\n        proxy_pass http://127.0.0.1:8088/cgi-bin/%s;\n    }\n' "$ep" "$ep" >> "$CONF"
    CHANGED=1
  }

  # /manage/ 前端
  if ! grep -q 'location \^~ /manage/' "$CONF" 2>/dev/null; then
    cat >> "$CONF" <<'NGEOF'

    location ^~ /manage/ {
        alias /data/iptv/www/iptv/pages/;
        index index.html;
    }
    location = /manage {
        return 302 /manage/;
    }
NGEOF
    CHANGED=1
  fi

  # IPTV 播放列表
  if ! grep -q 'location = /iptv/iptv-r2h.m3u' "$CONF" 2>/dev/null; then
    cat >> "$CONF" <<'NGEOF'

    location = /iptv/iptv.m3u      { alias /data/iptv/www/iptv/iptv.m3u; }
    location = /iptv/iptv-r2h.m3u  { alias /data/iptv/www/iptv/iptv-r2h.m3u; }
    location = /iptv/iptv-rtp.m3u  { alias /data/iptv/www/iptv/iptv-rtp.m3u; }
    location = /iptv/iptv.txt      { alias /data/iptv/www/iptv/iptv.txt; }
    location ^~ /iptv/ {
        return 302 /manage/;
    }
    location = /iptv {
        return 302 /manage/;
    }
NGEOF
    CHANGED=1
  fi

  # 播放器专用回看列表 (时间以 epoch 传入, 由 CGI 换算, 与客户端时区无关)
  if ! grep -q 'location = /iptv/iptv-kodi.m3u' "$CONF" 2>/dev/null; then
    cat >> "$CONF" <<'NGEOF'

    location = /iptv/iptv-kodi.m3u    { alias /data/iptv/www/iptv/iptv-kodi.m3u; }
    location = /iptv/iptv-tvbox.m3u   { alias /data/iptv/www/iptv/iptv-tvbox.m3u; }
    location = /iptv/iptv-iptvpro.m3u { alias /data/iptv/www/iptv/iptv-iptvpro.m3u; }
NGEOF
    CHANGED=1
  fi

  # 节目单切片 (按频道拆分的小 JSON, 网页从其它源跨域直取)
  if ! grep -q 'location \^~ /iptv/epg/' "$CONF" 2>/dev/null; then
    cat >> "$CONF" <<'NGEOF'

    location ^~ /iptv/epg/ {
        alias /data/iptv/www/iptv/epg/;
        default_type application/json;
        add_header Access-Control-Allow-Origin "*" always;
    }
NGEOF
    CHANGED=1
  fi

  # 回看 HLS 反代: 复用 rtp2httpd 的 /http/ 转发, nginx 只补 CORS 与 Host。
  # 上游回看 CDN 不返回 Access-Control-Allow-Origin, 网页里的 hls.js 取不到播放
  # 列表与分片; rtp2httpd 只给 /rtp/ 与 OPTIONS 补跨域头, 这里由 nginx 补齐。
  # Host 传 $host: rtp2httpd 按 Host 重写 m3u8 内的分片地址, 分片才会继续回到这里。
  if ! grep -q 'location \^~ /http/' "$CONF" 2>/dev/null; then
    cat >> "$CONF" <<'NGEOF'

    location ^~ /http/ {
        proxy_pass http://127.0.0.1:5140;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_request_buffering off;
        proxy_read_timeout 60s;
        add_header Access-Control-Allow-Origin "*" always;
        add_header Access-Control-Allow-Methods "GET, HEAD, OPTIONS" always;
    }
NGEOF
    CHANGED=1
  fi

  # 所有 CGI 路由逐条补齐
  for ep in iptv ntpctl weather weatherhist svcstat sysstat memctl \
            news quake usgs oil quote watch; do
    [ -f "$BASE/www/cgi-bin/$ep" ] || continue
    add_route "$ep"
  done

  # 原厂页面注入
  if ! grep -q 'location = /js/common.js' "$CONF" 2>/dev/null; then
    cat >> "$CONF" <<'NGEOF'

    location = /js/common.js {
        alias /data/iptv/www/inject/common.js;
        default_type application/javascript;
        expires epoch;
    }
NGEOF
    CHANGED=1
  fi

  # main.html 的 vendor 包注入
  VENDOR=$(ls /www/static/js/vendor.*.js 2>/dev/null | head -1)
  if [ -n "$VENDOR" ]; then
    VN=$(basename "$VENDOR")
    VF="$BASE/www/inject/$VN"
    if [ ! -f "$VF" ] || [ "$(wc -c < "$VF")" -le "$(wc -c < "$VENDOR")" ]; then
      cat "$VENDOR" > "$VF"
      [ -f "$BASE/www/inject/patch.js" ] && cat "$BASE/www/inject/patch.js" >> "$VF"
      chmod 644 "$VF"
    fi
    if ! grep -q "static/js/$VN" "$CONF" 2>/dev/null; then
      printf '\n    location = /static/js/%s {\n        alias %s;\n        default_type application/javascript;\n        expires epoch;\n    }\n' "$VN" "$VF" >> "$CONF"
      CHANGED=1
    fi
  fi

  NGOK=0
  if [ "$CHANGED" = "1" ]; then
    if nginx -t -c /etc/nginx/nginx.conf >/dev/null 2>&1; then
      nginx -s reload 2>/dev/null
      NGOK=1
    else
      cp -f /tmp/miwifi-webinitrd.conf.bak "$CONF" 2>/dev/null
    fi
  else
    NGOK=1
  fi
  # 只有本次全部通过才留标记; 校验失败则下一分钟重试
  [ "$NGOK" = "1" ] && printf '\n%s\n' "$NGMARK" >> "$CONF" 2>/dev/null
fi

# 生成播放列表: 仅在产物缺失时补一次 (首次部署或产物被清空)。
# 日常重建由 cron 每天执行一次 iptv build; 频道增删改由管理端 CGI 直接触发,
# 不跟随每分钟的保活节奏, 避免重复生成与写闪存。
[ -s "$BASE/www/iptv/iptv-r2h.m3u" ] || "$BASE/iptv" build >/dev/null 2>&1

# ---------------------------------------------------------------- 慢路径收尾
# 缓存本次读到的参数给快路径 source(0 次 fork), 并落 full.ok 表示交换机、接口、
# 内核参数、nginx 路由均已就绪。ROAM 一并缓存, 省掉每分钟 sed 读一次配置。
{
  printf "IPTV_LINK='%s'\n" "$IPTV_LINK"
  printf "IPTV_IFACE='%s'\n" "$IPTV_IFACE"
  printf "IPTV_ADDR='%s'\n" "$IPTV_ADDR"
  printf "ROAM='%s'\n" "$ROAM"
} > /tmp/iptv/params.sh 2>/dev/null

# 节目单切片: 节流见 epg_tick(5 分钟一次), 是否真的重建由切片自身 TTL 决定。
epg_tick

: > /tmp/iptv/full.ok 2>/dev/null
exit 0
