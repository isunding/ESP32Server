# -*- coding: utf-8 -*-
"""ESP32 终端服务器 — 主程序

定位：路由器 CGI 的消费者 + 展示终端。不做组播转发，视频流由
浏览器直连路由器 5140 端口，MCU 只出页面和 API。

功能页：天气 / 行情 / 状态 / 流量 / NTP / IPTV（无告警）
"""

import binascii
import gc
import json
import os
import time
import machine

try:
    from machine import Pin
except ImportError:      # PC 上的单测桩没有 Pin
    Pin = None

import netmgr
import httpsrv
import rap
import ntpsrv
import ntpsync
import cncal

# 导入完成后的剩余堆：这是判断「模块占了多少 RAM」最直接的数字。
# 用 .mpy 部署时这一行会比 .py 明显高（省掉 lexer/parser 的临时分配）。
# PC 上的单测桩没有 gc.mem_free()，所以要包一层。
try:
    gc.collect()
    print("[mem] after imports free=", gc.mem_free())
except Exception:
    pass

CONFIG_PATH = "config.json"
BOOT_MS = time.ticks_ms()

# 板载指示灯。S3 DevKit 是单颗 WS2812（GPIO48），旧板是普通 GPIO 接的单色灯。
# kind="np" 用 neopixel 驱动，kind="gpio" 用引脚电平。
# on=0 时上电立刻写黑、全程不驱动；on=1 时按低亮度心跳运行。
# 心跳非阻塞（主循环用 ticks 判断，不 sleep），否则会拖慢 HTTP 响应。
LED_PIN = 48
LED_KIND = "np"
LED_ON = 1                   # gpio 模式的点亮电平
HB_PERIOD_MS = 2000          # 心跳周期
HB_PULSE_MS = 60             # 每次点亮时长

_led = None
_np = None
_led_rgb = (0, 10, 0)        # np 模式的低亮度心跳颜色
_led_ts = 0
_led_beat = False
_hb_enable = False           # 默认不闪，由 config 的 led.on 打开
_hb_period = HB_PERIOD_MS
_hb_pulse = HB_PULSE_MS

try:
    if LED_KIND == "np":
        import neopixel
        _np = neopixel.NeoPixel(Pin(LED_PIN), 1)
        _np[0] = (0, 0, 0)
        _np.write()          # 上电即熄灭
    else:
        _led = Pin(LED_PIN, Pin.OUT, value=1 - LED_ON)
except Exception:
    _np = None
    _led = None


def _led_set(on):
    """点亮/熄灭指示灯：on 为真用心跳颜色，为假全黑。"""
    if _np is not None:
        try:
            _np[0] = _led_rgb if on else (0, 0, 0)
            _np.write()
        except Exception:
            pass
    elif _led is not None:
        try:
            _led.value(LED_ON if on else 1 - LED_ON)
        except Exception:
            pass


def led_off():
    _led_set(0)


def led_config(cfg):
    """led 段：on / kind / pin / color / period_ms / pulse_ms。"""
    global _hb_enable, _hb_period, _hb_pulse, _led_rgb
    c = cfg.get("led") or {}
    _hb_enable = bool(c.get("on", 0))
    _hb_period = int(c.get("period_ms", HB_PERIOD_MS))
    _hb_pulse = int(c.get("pulse_ms", HB_PULSE_MS))
    col = c.get("color")
    if isinstance(col, (list, tuple)) and len(col) == 3:
        _led_rgb = (int(col[0]), int(col[1]), int(col[2]))
    if _hb_period < 200:
        _hb_period = 200
    if _hb_pulse >= _hb_period:
        _hb_pulse = _hb_period // 2
    if not _hb_enable:
        led_off()


def led_heartbeat():
    """非阻塞心跳，主循环每轮调一次即可。"""
    global _led_ts, _led_beat
    if (_np is None and _led is None) or not _hb_enable:
        return
    now = time.ticks_ms()
    if _led_beat:
        if time.ticks_diff(now, _led_ts) >= _hb_pulse:
            led_off()
            _led_beat = False
            _led_ts = now
    elif time.ticks_diff(now, _led_ts) >= _hb_period:
        _led_set(1)
        _led_beat = True
        _led_ts = now

# 网页可选的强调色，必须与 theme.css 里的 [data-skin] 一一对应
UI_SKINS = ("orange", "blue", "green", "rose", "violet", "teal")

DEFAULT_CFG = {
    "device_name": "",
    # 网页主题色（皮肤）：blue/green/orange/rose/violet/teal。
    # 存板上而不是只存浏览器：换设备、清缓存后打开还是同一套配色，
    # OTA 只覆盖 .py 与 www/，不会动 config.json。
    "ui": {"skin": "orange"},
    "wifi": {
        "ssid": "",
        "password": "",
        "hostname": "server",
        # 静态地址：ip 留空走 DHCP（缺省）。填了地址就在关联前写入，掩码缺省
        # 255.255.255.0，dns 缺省跟随 gw。同一局域网里多台设备需各配不同 ip。
        "ip": "",
        "mask": "255.255.255.0",
        "gw": "",
        "dns": "",
        "ap_ssid": "ESP32-Setup",
        # 配网热点密码，8 位（WPA2 下限）。手机上输入 8 位数字比长串快。
        "ap_pass": "12345678",
    },
    "router": {"host": "10.0.0.1", "port": 80, "r2h_port": 5140, "udpxy_port": 12123,
               # 路由器 uhttpd 自己的端口。nginx 只对白名单里的 /cgi-bin/xxx 做了
               # 反代，新加 CGI 不想动 nginx 就走这个口直连
               "aux_port": 8088},
    "ntp": {
        "upstream": ["ntp.aliyun.com", "ntp.tencent.com", "cn.pool.ntp.org"],
        "sync_ms": 1800000,   # 30 分钟同步一次
        "serve": 1,           # 对外 NTP 授时：0 关闭 123/udp 服务，本机仍每小时自我校准
        "tz": 8,              # 时区整点小时数（兼容字段，读取以 tz_min 为准）
        "tz_min": 480,        # 时区分钟数，+480 = 北京时间
    },
    # 缓存 TTL；news_tick_ms 为新闻的定时补采周期（S3）。
    "poll": {"weather_ms": 600000, "weatherhist_ms": 43200000,
             "channels_ms": 300000, "news_ms": 3600000,
             "news_tick_ms": 3600000, "news_pages": 6,
             "quake_ms": 10800000, "quake_tick_ms": 10800000,
             "usgs_ms": 1800000,
             "oil_ms": 86400000, "almanac_ms": 86400000},
    # 板载指示灯：低亮度心跳（on=0 为彻底关闭）
    "led": {"on": 1, "kind": "np", "pin": 48, "color": [0, 10, 0],
            "period_ms": 2000, "pulse_ms": 60},
    # 环境传感器：AHT20（温湿度，0x38）+ BMP280（气压，0x76/0x77），共用一条
    # I2C 总线，SDA 接 sda、SCL 接 scl。on=0 时不初始化总线、不采样，温湿度页
    # 显示「未启用」。period_ms 为采样间隔，读数与写盘同一个节奏：每 10 分钟读
    # 一次、写一行 CSV。页面首次打开时额外现读一次（不写盘）。t_off / h_off /
    # p_off 是安装位置补偿（°C / %RH / hPa），默认 0；换传感器或挪位置后要重新
    # 标定或归零，否则读数是偏的。
    "env": {"on": 1, "bus": 0, "sda": 4, "scl": 5,
            "period_ms": 600000, "t_off": 0, "h_off": 0, "p_off": 0},
    # 空闲降频：连续 idle_after_s 秒没有任何 HTTP 请求就把 CPU 降到 idle_mhz，
    # 下一个请求一到立刻回满频。80MHz 是硬下限——WiFi 和 Octal PSRAM 都要求
    # 时钟不低于它，再低就不是慢而是断网/崩堆了。
    "power": {"on": True, "idle_mhz": 80, "idle_after_s": 20},
    # 联网小功能：行情页（指数 + 汇率）。默认「打开行情页且缓存过期」才联网一次，
    # 后台不轮询，所以对路由器和板子都几乎没有负担。
    # 一次 /list=a,b,c 批量取，6 个标的只花一次 TCP 往返（实测 72ms / 约 1.2KB）。
    # 想加减标的就往 items 里塞：kind 只影响页面分组（index / fx）。
    "quote": {
        "on": True,
        "ttl_ms": 600000,
        "items": [
            {"code": "sh000001", "name": "上证指数", "kind": "index"},
            {"code": "sz399001", "name": "深证成指", "kind": "index"},
            {"code": "sz399006", "name": "创业板指", "kind": "index"},
            {"code": "fx_susdcny", "name": "美元 / 人民币", "kind": "fx"},
            {"code": "fx_seurcny", "name": "欧元 / 人民币", "kind": "fx"},
            {"code": "fx_shkdcny", "name": "港元 / 人民币", "kind": "fx"},
        ],
    },
}

P_STATUS = "/cgi-bin/sysstat?a=stat"
P_DHCP = "/cgi-bin/sysstat?a=dhcp"
P_ARP = "/cgi-bin/sysstat?a=arp"
P_CLIENTS = "/cgi-bin/netperip"
P_WEATHER = "/cgi-bin/weather?a=data"
P_WEATHER_FLUSH = "/cgi-bin/weather?a=flush"
P_WHIST = "/cgi-bin/weatherhist?a=history"
P_CHANNELS = "/cgi-bin/iptv?a=list"
P_SVC = "/cgi-bin/svcstat?port=%d"
P_NTP = "/cgi-bin/ntpctl?a=status"
P_NEWS = "/cgi-bin/news?a=list"
P_NEWS_PAGE = "/cgi-bin/news?a=page&last_time=%d"
P_QUAKE = "/cgi-bin/quake?a=list"
P_QUAKE_GLOBAL = "/cgi-bin/quake?a=global"
P_QUAKE_FLUSH = "/cgi-bin/quake?a=flush"
P_USGS = "/cgi-bin/usgs?a=list"
P_USGS_FLUSH = "/cgi-bin/usgs?a=flush"
P_OIL = "/cgi-bin/oil?a=list"
P_ALMANAC = "/cgi-bin/almanac?a=list"

# 油价字段：价格与波动成对出现，接口里没有的油品返回 null
OIL_FIELDS = ("92", "92bd", "95", "95bd", "98", "98bd", "89", "89bd",
              "0h", "0hbd", "10h", "10hbd", "20h", "20hbd", "35h", "35hbd")
# 万年历只留页面用到的字段，其余（彭祖百忌、二十八宿等）不占内存
ALM_FIELDS = ("id", "ynian", "yyue", "yri", "xingqi", "nnian", "nyue",
              "nri", "YEARGANZHI", "ganzhiyue", "ganzhiri", "shengxiao",
              "jieqi", "JIEQICN", "WUHOU", "yi", "ji", "DAYCHONGDESC",
              "xingzuo", "jieri", "jieqimsg")

WEATHER_FILE = "weather.json"   # 天气太大，落盘后由 HTTP 层流式吐出
WHIST_FILE = "whist.json"        # 过去 7 天历史（约 34KB），同样落盘
CHANNELS_FILE = "channels.json"  # 频道库 18KB，同样落盘，避免 24KB 连续堆
WATCH_FILE = "watch.json"        # 自选股列表（几十字节）
WATCH_TTL = 600000               # 自选行情缓存 10 分钟，与行情页一致
WATCH_MAX = 20
DEFAULT_WATCH = [
    {"code": "sh600519", "name": "贵州茅台"},
    {"code": "sz000858", "name": "五粮液"},
    {"code": "sh601318", "name": "中国平安"},
    {"code": "sz300750", "name": "宁德时代"},
    {"code": "sh600036", "name": "招商银行"},
]
PM_LOG_MAX = 24   # 休眠区间最多留 24 条（每次降频一条，占不了几百字节）

# ---- 新闻 / 地震的本地缓存 ----
# 每天一个 CSV，增量追加，只留最近 7 天（第 8 天早上把最老的删掉）。
# 第一列是去重键，并且保证不含逗号 —— 重启后靠它从当天文件里恢复已收录集合。
# 涨跌/地震这类数据一天几十上百条，7 天全量也就几百 KB。
CSV_KEEP_DAYS = 7
NEWS_ROWS_MAX = 120     # 一次最多吐多少条给页面（取最新的一段，约 60KB 响应）
QUAKE_ROWS_MAX = 120
SLEEP_PREFIX = "sleep"  # 休眠区间日文件：每结束一段追加一行，同样只留 7 天
SLEEP_ROWS_MAX = 60     # 一次最多吐多少段给页面（一天几十段足够）

# ---- 温湿度与气压（AHT20 + BMP280，S3 板外设）----
# 采样对齐时钟刻度：每 period_ms（默认 10 分钟）在 :00、:10 … 各采一组，按天分
# 文件 dht-YYYYMMDD.csv，与新闻地震同一套保留规则。一天 144 行，7 天约 1000 行 /
# 30KB，一次可全给页面。整点（本地分钟为 0）那一组另记一份 dhthourly.csv 长期留存。
TEMP_PREFIX = "dht"
TEMP_ROWS_MAX = 1008    # 明细一次最多给多少行（7 天 × 144）
TEMP_KEEP_DAYS = 365    # 明细保留天数：一天 144 行 / 约 6.2KB，一年约 2.3MB
TEMP_TODAY_MAX = 200    # 「今日」视图一次最多给多少行（一天 144，留余量）
TEMP_MIN_MS = 60000     # 采样间隔下限：一天至少 144 行才够画曲线
TEMP_RETRY_MS = 30000   # 读取失败 30 秒后重试，成功后回到正常周期
TEMP_PROBE_MS = 5000    # 页面触发现读的最小间隔（一次测量 80ms，留足总线余量）
# 每日汇总：日期,均温,最低温,最高温,均湿,最低湿,最高湿,样本数
# 文件名不带前缀连字符，避免被 _csv_prune 的「prefix-*.csv」匹配误删
TEMP_DAILY = "dhtdaily.csv"
# 整点存档：YYYYMMDD,HH,温度,湿度[,气压]，每小时一行，长期保留
TEMP_HOURLY = "dhthourly.csv"
# 日志类追加写入先攒内存、整点统一落盘（LOG_FLUSH_S 秒一次）：
# 明细每 10 分钟一行、整点存档每小时一行、休眠记录每醒来一段一行，直接逐行追加
# 会让 littlefs 每写一行就提交一次元数据，同一组元数据块反复擦写。改成整点一次
# open 写多行后，元数据擦写次数降到原来的约三分之一；代价是断电最多丢最近一小时
# 尚未落盘的数据。
LOG_FLUSH_S = 3600


def _csv_q(s):
    """CSV 字段：去掉换行、引号翻倍、整体加引号。反正是给自家页面读的。"""
    s = str(s or "").replace("\r", " ").replace("\n", " ")
    return '"' + s.replace('"', '""') + '"'


def _csv_split(line):
    """按 CSV 规则拆一行：双引号内的逗号不算分隔符，"" 还原成一个引号。"""
    out = []
    cur = ""
    q = False
    i = 0
    n = len(line)
    while i < n:
        c = line[i]
        if q:
            if c == '"':
                if i + 1 < n and line[i + 1] == '"':
                    cur += '"'
                    i += 1
                else:
                    q = False
            else:
                cur += c
        elif c == '"':
            q = True
        elif c == ",":
            out.append(cur)
            cur = ""
        else:
            cur += c
        i += 1
    out.append(cur)
    return out


def _iso_local(s, tz_off=8 * 3600):
    """2026-11-09T12:28:18.182Z（UTC）转本地时间字符串，解析不了返回空。"""
    try:
        y = int(s[0:4]); mo = int(s[5:7]); d = int(s[8:10])
        hh = int(s[11:13]); mi = int(s[14:16]); ss = int(s[17:19])
    except Exception:
        return ""
    if y < 2024:
        return ""
    try:
        epoch = time.mktime((y, mo, d, hh, mi, ss, 0, 0)) + tz_off
        t = time.localtime(epoch)
    except Exception:
        return ""
    return "%04d-%02d-%02d %02d:%02d:%02d" % (t[0], t[1], t[2], t[3], t[4], t[5])


def _ymd(back=0):
    """本地日期 YYYYMMDD，back 为往前推的天数"""
    t = time.localtime(time.time() - back * 86400)
    return "%04d%02d%02d" % (t[0], t[1], t[2])


def _unix_now(tz_off):
    """Unix 时间戳（1970 起点）。

    板子上 `time.time()` 是 MicroPython 的 2000 起点，而且 RTC 里存的是
    本地时间（见 ntpsync._set_rtc），直接当 Unix 用会差 26 年再加 8 小时。
    PC 上的单测跑在 CPython 里，时间本来就是 Unix，靠数量级区分。
    """
    try:
        t = int(time.time())
    except Exception:
        return 0
    if t < 1500000000:                 # 2000 起点（约 2017 年以前都落在这里）
        t += ntpsync.MP_DELTA - tz_off
    return t if _clock_ok() else 0


def _clock_ok():
    """系统时间是否可信。

    断电重启后、NTP 同步完成前，localtime 停在 2000 年。此时按日期落盘会把
    数据写进错误日期的文件，紧接着的 prune 又会按错误的「保留集合」删掉真实
    历史 —— 取数与清理都必须先过这一关。
    """
    return time.localtime()[0] >= 2024


def _csv_prune(prefix, days=CSV_KEEP_DAYS, protect=()):
    """删掉保留期之外的日文件。目录里最多几百个文件，直接扫。

    days 与 protect 是给温湿度用的：它要留一年，且自己的汇总文件也叫 dht 开头，
    不排除掉会被当成过期日文件删除。
    """
    if not _clock_ok():
        return
    keep = set("%s-%s.csv" % (prefix, _ymd(i)) for i in range(days))
    try:
        for name in os.listdir():
            if (name.startswith(prefix + "-") and name.endswith(".csv")
                    and name not in keep and name not in protect):
                try:
                    os.remove(name)
                except OSError:
                    pass
    except OSError:
        pass


def _csv_tail(fn, need, before=0, chunk=4096):
    """从文件尾部往前读，返回 ctime < before 的最近 need 行（时间升序）。

    日文件按时间升序追加，页面要的是最近的一段。逐块 seek 读取而不是全文件
    逐行解析：一天几百行时全量遍历要两秒以上，会卡住单线程主循环。
    """
    if need <= 0:
        return []
    try:
        size = os.stat(fn)[6]
    except OSError:
        return []
    if not size:
        return []
    out = []                      # 新的在前，读完再反转
    pos = size
    tail = b""
    f = None
    try:
        f = open(fn, "rb")
        while pos > 0 and len(out) < need:
            step = chunk if pos >= chunk else pos
            pos -= step
            f.seek(pos)
            buf = f.read(step) + tail
            parts = buf.split(b"\n")
            if pos > 0:
                tail = parts[0]   # 块首可能是半行，留给下一轮拼接
                parts = parts[1:]
            else:
                tail = b""
            for line in reversed(parts):
                line = line.strip()
                if not line:
                    continue
                if before:
                    # 只有分页游标才需要读第二列的时间戳。各表列结构不同：
                    # 新闻是 id,ctime,…；地震是 key,震级,…（震级可能是小数），
                    # 所以不能无条件按整数解析。
                    p = line.split(b",", 2)
                    if len(p) < 2:
                        continue
                    try:
                        ct = int(p[1])
                    except ValueError:
                        continue
                    if ct >= before:
                        continue
                out.append(line)
                if len(out) >= need:
                    break
    except OSError:
        return []
    finally:
        if f is not None:
            try:
                f.close()
            except Exception:
                pass
    out.reverse()
    return [x.decode() for x in out]


def _csv_last_u(fn):
    """日文件末行的 unix 秒；文件不存在、为空或解析不出时返回 0。

    只读尾部一个 4KB 块，用于判断「这一行是不是刚写过」。
    """
    rows = _csv_tail(fn, 1)
    if not rows:
        return 0
    head = rows[0].split(",", 1)[0].strip()
    try:
        return int(head)
    except ValueError:
        return 0


def _csv_find_pos(f, size, key):
    """在首列为 YYYYMMDD、按日期升序的文件里二分定位第一行 >= key 的偏移。

    返回该行起始字节偏移；没有则 -1。每次只读一行开头，整表几百 KB 也只需
    十几次 seek，不用从头扫。
    """
    want = key.encode()
    lo, hi = 0, size
    ans = -1
    while lo < hi:
        mid = (lo + hi) // 2
        if mid > 0:
            f.seek(mid - 1)
            if f.read(1) != b"\n":
                f.readline()          # 落在行中间：丢到下一行行首
        else:
            f.seek(0)
        start = f.tell()
        line = f.readline(24)
        if not line:
            hi = mid
            continue
        if line[:8] < want:
            lo = mid + 1
        else:
            ans = start
            hi = mid
    return ans


def _hourly_from_detail(fn):
    """从一天的明细文件推出整点行，返回 [{"hh","mm","t","h","p"}]（按小时升序）。

    优先取该小时 :00 那一组（对齐采样后的正常情况）；老数据没有 :00 组时
    退回该小时最后一组，mm 记实际分钟，页面按实际时刻显示。
    """
    out = {}
    try:
        with open(fn) as f:
            for line in f:
                p = _csv_split(line)
                if len(p) < 4 or len(p[1]) < 16:
                    continue
                try:
                    hh = int(p[1][11:13])
                    mm = int(p[1][14:16])
                    t = float(p[2])
                    h = float(p[3])
                except ValueError:
                    continue
                pv = None
                if len(p) >= 5:
                    try:
                        pv = float(p[4])
                    except ValueError:
                        pv = None
                cur = out.get(hh)
                if cur is None or cur[0] != 0:
                    out[hh] = (mm, t, h, pv)
    except OSError:
        return []
    res = []
    for hh in range(24):
        v = out.get(hh)
        if v is not None:
            res.append({"hh": hh, "mm": v[0], "t": v[1], "h": v[2], "p": v[3]})
    return res


def load_watch():
    """自选股列表。文件坏了就当没配过，用默认几支，绝不让页面 500。"""
    try:
        with open(WATCH_FILE) as f:
            v = json.load(f)
        if isinstance(v, list) and v:
            return [{"code": str(x["code"]), "name": str(x.get("name", ""))}
                    for x in v if x.get("code")]
    except Exception:
        pass
    return [dict(x) for x in DEFAULT_WATCH]


def save_watch(items):
    tmp = WATCH_FILE + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(items, f)
        import os
        try:
            os.rename(tmp, WATCH_FILE)
        except OSError:
            try:
                os.remove(WATCH_FILE)
            except Exception:
                pass
            os.rename(tmp, WATCH_FILE)
        return True
    except Exception as e:
        print("[watch] save fail", e)
        return False


# MicroPython 的 str 没有 isalnum()，字符集白名单直接用成员判断
_URL_OK = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~"
HOST_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.:-_"


def q(s):
    """最小 URL 编码（MicroPython 的 urllib 在不同固件上可用性不一致）。"""
    out = ""
    for ch in s:
        if ch in _URL_OK:
            out += ch
        else:
            out += "%%%02X" % ord(ch)
    return out


# ---------------------------------------------------------------- 配置
def _merge(dst, src):
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _merge(dst[k], v)
        else:
            dst[k] = v
    return dst


def load_cfg():
    cfg = json.loads(json.dumps(DEFAULT_CFG))
    try:
        with open(CONFIG_PATH) as f:
            _merge(cfg, json.load(f))
    except Exception as e:
        print("[cfg] 未找到或损坏，使用默认值:", e)
    return cfg


def save_cfg(cfg):
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f)
    import os
    try:
        os.rename(tmp, CONFIG_PATH)
    except Exception:
        os.remove(CONFIG_PATH)
        os.rename(tmp, CONFIG_PATH)


# ---------------------------------------------------------------- OTA
# 允许被覆盖的文件。用白名单而不是「只要在 / 下就允许」：路径校验一旦有漏洞，
# 任何同网段设备都能把任意文件写成任意内容，而 main.py 被写坏就是变砖。
OTA_MANIFEST = "ota.json"
OTA_MODULES = ("boot.py", "main.py", "httpsrv.py", "netmgr.py",
               "ntpsrv.py", "ntpsync.py", "rap.py", "cncal.py", "env.py")
OTA_WWW_EXT = (".html", ".css", ".js", ".json", ".ico", ".svg", ".gz")


def _ota_rel(rel):
    """规整 OTA 目标路径；不合规返回 None。

    只接受两种形态：根目录下的运行模块，或 www/ 下的一层文件。
    拒绝绝对路径、反斜杠与 ..，避免写到这两个位置之外。
    """
    if not rel or len(rel) > 64 or ".." in rel or "\\" in rel or rel[0] == "/":
        return None
    if "/" in rel:
        d, _, name = rel.partition("/")
        if d != "www" or not name or "/" in name or len(name) > 48:
            return None
        return rel if name.endswith(OTA_WWW_EXT) else None
    return rel if rel in OTA_MODULES else None


def _ota_swap(tmp, dst):
    """用 tmp 顶替 dst。部分固件上 rename 不能覆盖已存在文件，故留回退。"""
    try:
        os.rename(tmp, dst)
    except OSError:
        try:
            os.remove(dst)
        except OSError:
            pass
        os.rename(tmp, dst)


def _ota_drop(fn):
    try:
        os.remove(fn)
    except OSError:
        pass


def _ota_drop_gz(rel):
    """换掉 .html 时删掉同名 .gz。

    静态文件优先发 .gz（见 httpsrv._send_static），只更新 .html 而不更新 .gz
    会让浏览器一直收到旧页面——外部表现就是「升级了但页面没变」。删除是安全的：
    没有 .gz 就退回发原文件，内容一定正确；批量升级随后会补上新的 .gz。
    """
    if rel.endswith(".html"):
        _ota_drop(rel + ".gz")


def _ota_free():
    """剩余可写字节。失败返回 0，调用方按「不检查」处理。"""
    try:
        v = os.statvfs("/")
        return v[0] * v[3]
    except Exception:
        return 0


def _ota_recv(stream, tmp, size):
    """把 stream 里的一段写进 tmp，返回 (实际字节数, crc32)。"""
    n = 0
    crc = 0
    f = open(tmp, "wb")
    try:
        while n < size:
            b = stream.read(min(1024, size - n))
            if not b:
                break
            f.write(b)
            crc = binascii.crc32(b, crc)
            n += len(b)
    finally:
        f.close()
    return n, crc & 0xffffffff


def load_ota():
    try:
        with open(OTA_MANIFEST) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_ota(d):
    tmp = OTA_MANIFEST + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f)
    _ota_swap(tmp, OTA_MANIFEST)


def _ota_note(ver, files, src, last=None, tz_off=8 * 3600):
    """记一条升级：版本、时间、文件数，并保留最近 5 条历史。

    写入发生在重启之前，所以置 pending=1 表示「文件已换、进程还是旧的」；
    重启后由 App.__init__ 清掉，版本才算真正生效。
    """
    m = load_ota()
    at = _unix_now(tz_off)
    ver = ver or m.get("ver", "")
    m["ver"] = ver
    m["at"] = at
    m["files"] = files
    m["pending"] = 1
    if last:
        m["last"] = last
    h = m.get("hist")
    if not isinstance(h, list):
        h = []
    h.append({"ver": ver, "at": at, "files": files, "src": src})
    m["hist"] = h[-5:]
    save_ota(m)


# ---------------------------------------------------------------- 工具
def find_num(raw, key):
    """在原始 JSON 文本里抓第一个 "key":<数值> 的整数部分。

    刻意不用 json.loads：天气聚合体 30~40KB，整包解析在 ESP32 上会
    把堆打散甚至 MemoryError。这里只做定长扫描，稳定且几乎零分配。

    兼容两种写法：`"aqi":"62"`（v7 天气风格）与 `"aqi": 62`
    （v1 空气质量接口是数值型）。
    """
    pat = ('"%s":' % key).encode()
    i = raw.find(pat)
    if i < 0:
        return None
    n = len(raw)
    k = i + len(pat)
    while k < n and raw[k] in b" \t":
        k += 1
    if k < n and raw[k] == 34:      # 双引号
        k += 1
    j = k
    while j < n and raw[j] in b"-0123456789.":
        j += 1
    if j == k:
        return None
    try:
        return int(float(raw[k:j]))
    except Exception:
        return None



def find_num_file(path, key, block=1024, overlap=48):
    """在文件里流式查找 "key":<数值>，只占用 block+overlap 字节内存。

    天气 JSON 落在 flash 上，不整个读进内存也能取到 temp / aqi 等数值。
    """
    pat = ('"%s":' % key).encode()
    carry = b""
    try:
        f = open(path, "rb")
    except Exception:
        return None
    try:
        while True:
            buf = f.read(block)
            if not buf:
                return None
            data = carry + buf
            i = data.find(pat)
            if i >= 0:
                k = i + len(pat)
                while k < len(data) and data[k] in b" \t":
                    k += 1
                if k < len(data) and data[k] == 34:
                    k += 1
                j = k
                while j < len(data) and data[j] in b"-0123456789.":
                    j += 1
                if j > k:
                    try:
                        return int(float(data[k:j]))
                    except Exception:
                        pass
                elif j >= len(data):
                    # 数字被切在块边界，扩大重叠后再试一次
                    carry = data[i:]
                    continue
            carry = data[-overlap:]
    finally:
        try:
            f.close()
        except Exception:
            pass

def rate_of(prev, cur, dt_ms):
    """字节计数器差分 → bytes/s"""
    if not prev or dt_ms <= 0:
        return 0
    d = cur - prev
    if d < 0:
        return 0
    return int(d * 1000 / dt_ms)


def local_ymd():
    """RTC 里的本地日期（NTP 同步时已把时区偏移算进去）。

    还没同步过时间时 RTC 停在 2000 年附近，这种年份直接当无效，
    否则农历会按 2000 年的表去查，显示出的干支/节气全是错的。
    """
    try:
        t = time.localtime()
    except Exception:
        return (0, 0, 0)
    y, m, d = t[0], t[1], t[2]
    if y < 2024:
        return (0, 0, 0)
    return (y, m, d)


# ---------------------------------------------------------------- 全局状态
class App:
    def __init__(self):
        self.cfg = load_cfg()
        led_config(self.cfg)
        # 上一次升级写入的文件此刻才真正生效（进程已经是新代码），清掉标记
        try:
            _m = load_ota()
            if _m.get("pending"):
                _m["pending"] = 0
                save_ota(_m)
        except Exception as e:
            print("[ota] pending", e)
        w = self.cfg["wifi"]
        self.net = netmgr.Net(w["ssid"], w["password"], w["hostname"],
                              w["ap_ssid"], w["ap_pass"],
                              w.get("ip", ""), w.get("mask", "255.255.255.0"),
                              w.get("gw", ""), w.get("dns", ""))
        r = self.cfg["router"]
        # yield_cb：等路由器 CGI 的每一小段都回头服务一次 HTTP。
        # 用 lambda 延迟取 self.web —— web 在下一行才创建，构造时还不能用。
        # 没有这个回调时，一次 1.2 秒的 CGI 会把别的请求整段卡住（实测 1.63s）。
        self.api = rap.RouterAPI(r["host"], r["port"],
                                 yield_cb=lambda: self.web.poll(1))
        # 新闻／地震的 CGI 走 uhttpd 端口直连：nginx 只反代了白名单里的
        # /cgi-bin/xxx，加新 CGI 不想改它。超时放宽到 8 秒 —— 冷缓存时
        # 路由器要现去 HTTPS 上游取数，实测 0.5~3 秒。
        self.api_aux = rap.RouterAPI(r["host"], r.get("aux_port", 8088),
                                     timeout=8.0,
                                     yield_cb=lambda: self.web.poll(1))
        self.web = httpsrv.HttpSrv(80)

        self.status = None
        self.net_prev = None
        self.net_prev_ts = 0
        self.clients = {"devices": [], "leases": [], "arp": []}
        self.clients_ts = 0         # 上次成功取到终端列表的时刻（ticks_ms）
        self.clients_due = False    # 需要后台补刷（h_clients 先吐旧数据，不等 CGI）
        self.svc_cache = None       # 转发引擎状态（两个 CGI，缓存住别每次都打）
        self.svc_ts = 0
        self.svc_due = False
        self.weather_size = 0
        self.hist_size = 0
        self.hist_ts = 0            # 上次成功取到历史的时刻（ticks_ms）
        self.hist_due = False       # 需要后台补刷（h_weatherhist 只吐旧文件）
        self.hist_fail_ts = 0       # 上次失败时刻，失败后 60 秒内不再催
        self.channels_size = 0
        self.channels_ts = 0        # 上次成功刷新的时刻（ticks_ms）
        self.channels_due = False   # 需要后台补刷（h_channels 只吐旧文件，不阻塞）
        self.wx = {}
        self.wx_force = False      # force 刷新：主循环后台重取
        self.reachable = None
        self.quote = None           # 行情缓存（几百字节）
        self.quote_ts = 0
        self.watch = load_watch()   # 自选股（列表 + 行情各一份缓存）
        self.watch_quotes = None
        self.watch_ts = 0
        self.watch_partial = 0

        # 新闻 / 地震：新闻另按 news_tick_ms 定时补采，取回增量追加到当天 CSV
        self.news_due = False
        self.news_ts = 0
        self.news_fail_ts = 0
        self.news_ids = set()
        self.news_last_ctime = 0
        self.t_news = 0
        self.quake_due = False
        self.t_quake = 0
        self.quake_ts = 0
        self.quake_fail_ts = 0
        self.quake_ids = set()
        self.quakeg_due = False
        self.quakeg_ts = 0
        self.quakeg_fail_ts = 0
        self.quakeg_ids = set()
        self.usgs_due = False
        self.usgs_ts = 0
        self.usgs_fail_ts = 0
        self.usgs_ids = set()
        # 油价 / 万年历：一天一变，只放内存；重启后由路由器缓存命中，不重复回源
        self.oil = None
        self.oil_ts = 0
        self.oil_err = ""
        self.alm = None
        self.alm_ts = 0
        self.alm_err = ""

        # 温湿度与气压：采样对齐时钟刻度（period_ms，默认 10 分钟），到点的一组
        # 写明细 CSV；全部在主循环里做，一次读取阻塞约 90ms（含 AHT20 的 80ms
        # 测量）。页面首次打开时触发一次现读（h_temp 的 now=1），不写盘；读取
        # 失败按 TEMP_RETRY_MS 在本槽内重试。
        dc = self.cfg.get("env") or {}
        self.dht_on = bool(dc.get("on", 0))
        self.dht_bus = int(dc.get("bus", 0))
        self.dht_sda = int(dc.get("sda", 4))
        self.dht_scl = int(dc.get("scl", 5))
        self.dht_period = max(int(dc.get("period_ms", 600000)), TEMP_MIN_MS)
        # 安装位置偏差补偿：按现场基准填差值，0 表示不补偿。
        try:
            self.dht_t_off = float(dc.get("t_off", 0))
            self.dht_h_off = float(dc.get("h_off", 0))
            self.dht_p_off = float(dc.get("p_off", 0))
        except (TypeError, ValueError):
            self.dht_t_off = 0.0
            self.dht_h_off = 0.0
            self.dht_p_off = 0.0
        self.dht_sensor = None      # Env 实例，首次采样时建；失败下次重试
        self.dht = None             # {"h": 湿度, "t": 温度, "p": 气压, "ts": 本地时间串}
        self.dht_err = ""           # 连续失败时的提示，成功后清空
        self.dht_fail = 0           # 连续读取失败次数
        self.dht_fail_ts = 0        # 这一串失败里第一次的时刻（ticks_ms），0 = 没有失败
        self.dht_ts = 0             # 开机首次读取是否已做（ticks_ms），0 表示还没做
        self.dht_slot = 0           # 已对齐/已写入的采样槽（unix 秒 // 周期秒），0 = 未对齐
        self.dht_try_ts = 0         # 上次采样尝试时刻（ticks_ms）
        self.dht_probe_want_ts = 0  # 上次页面请求现读的时刻（请求路径打点）
        self.dht_probe_due = 0      # 有待执行的页面现读（请求路径置，主循环做）
        self.dht_last_read = 0      # 上次任意一次读取的时刻，用于 1 秒最小间隔
        self.dht_prune_day = ""     # 明细目录上次清理的日期，一天只扫一次
        self.dht_hfill = None       # 整点存档回填：None 未检查，list 待处理日文件名
        # 日志落盘缓冲：先攒内存，整点由 _flush_logs 一次追加（见 LOG_FLUSH_S）
        self.log_flush_hour = 0     # 上次落盘所在的小时槽（unix 秒 // 3600），0 = 未对齐
        self.dht_pend = []          # 待落盘明细行 [(日期, 行)]
        self.hour_pend = []         # 待落盘整点行 ["YYYYMMDD,HH,..."]
        self.sleep_pend = []        # 待落盘休眠行 [(日期, 行)]
        self.t_flush_chk = 0        # 上次检查整点落盘的 ticks_ms

        # OTA：上一次成功写入的文件（只在内存里，重启后由 ota.json 接管）
        self.ota_last = None

        self.t_wifi = 0
        self.reboot_at = 0
        self.ready_ms = 0           # boot 到 Web 就绪的耗时，本机信息页展示

        # NTP：ESP32 本机做服务端，上游走公网 NTP
        self.tz_off = self._tz_min() * 60
        self.t_ntp = 0
        self.ntp_sync_now = 0
        self.ntp_serve = bool(self.cfg["ntp"].get("serve", 1))
        self.ntp_srv_on = self.ntp_serve
        self.ntp_up = None
        self.cal_warm = False       # 农历年度表是否已预热

        # ---- 空闲降频 ----
        pw = self.cfg.get("power") or {}
        self.pm_on = bool(pw.get("on", True))
        # 满频不能拿 machine.freq() 当基准：esp_pm 的时钟配置不随 Ctrl-D
        # 软复位恢复，上次空闲时是什么频率，复位后还是什么频率。拿它当基准
        # 会把 80MHz 误认成满频，从此再也不升频（这一版就踩到了）。
        want = int(pw.get("max_mhz", 240)) * 1000000
        try:
            if machine.freq() != want:
                machine.freq(want)          # 软复位带着低频起来时拉回满频
        except Exception as e:
            print("[pm] set max freq fail:", e)
        self.freq_max = machine.freq()       # 以实际值为准（有的板子只到 160）
        idle_hz = int(pw.get("idle_mhz", 80)) * 1000000
        # 低于 80MHz 一律不接受：WiFi 要 80MHz 的 APB，PSRAM 时序也是按它配的。
        self.pm_hz = idle_hz if 80000000 <= idle_hz < self.freq_max else 0
        if not self.pm_hz:
            self.pm_on = False                      # 配错就当没开，别降频后失联
        self.pm_after = max(int(pw.get("idle_after_s", 20)), 3) * 1000
        self.pm_cur = self.freq_max
        self.pm_n = 0                # 上次看到的 web.accepted
        self.pm_ts = BOOT_MS         # 最近一次有请求的时刻
        self.pm_downs = 0            # 累计降频次数（info 页看有没有生效）
        # 休眠区间记录：[[起, 止], ...]，单位是「相对 BOOT_MS 的秒」。
        # 用相对秒而不是 epoch：NTP 没对上时 epoch 是错的，相对秒永远自洽。
        self.pm_log = []
        self.pm_down_at = 0          # 当前这次休眠的开始秒，0 = 当前满频
        self.pm_sleep_total = 0      # 累计休眠秒数
        self.sleep_day = ""          # 上次清理日文件的日期，省得每段都扫目录

    # ---------------- 采集（只在有人请求时触发） ----------------
    def poll_status(self):
        """取一次路由器状态。只在 /api/status 被请求且缓存过期时调用。

        以前是主循环每 15 秒无脑拉一次，路由器 CGI 本身要 1.1~1.2 秒才回，
        没人看页面时也照拉，既占路由器 CPU，又把单线程主循环整段堵住
        （实测这是「跑一段时间后卡死」的直接原因）。现在改成按需 + TTL。
        """
        try:
            st = self.api.cached_json(P_STATUS, 20000, 4096)
            self.reachable = True
        except OSError:
            self.reachable = False
            st = None

        if st:
            now = time.ticks_ms()
            cur = st.get("net") or {}
            out = {}
            for iface, v in cur.items():
                p = (self.net_prev or {}).get(iface, {})
                dt = time.ticks_diff(now, self.net_prev_ts) if self.net_prev_ts else 0
                out[iface] = {
                    "rx": v.get("rx", 0),
                    "tx": v.get("tx", 0),
                    "rxs": rate_of(p.get("rx"), v.get("rx", 0), dt),
                    "txs": rate_of(p.get("tx"), v.get("tx", 0), dt),
                }
            self.net_prev = cur
            self.net_prev_ts = now
            st["net"] = out
            st["ts"] = time.time()
            self.status = st

    def poll_clients(self):
        """取终端流量 + DHCP 租约。

        两个 CGI 的 TTL 刻意不一样：流量 45 秒、租约 180 秒。租约几乎不变，
        让它多缓存一会儿，绝大多数刷新就只用问路由器一个 CGI（1.1~1.6 秒），
        而不是两个串起来等 3 秒——那 3 秒在单线程主循环里就是全站停摆。
        """
        ok = False
        try:
            d = self.api.cached_json(P_CLIENTS, 45000, 8192)
            self.clients["devices"] = (d or {}).get("devices", [])
            ok = True
        except OSError as e:
            print("[clients] fail", e, self.api.last_err)
        try:
            leases = self.api.cached_json(P_DHCP, 180000, 8192)
            self.clients["leases"] = (leases or {}).get("leases", [])
            ok = True
        except OSError as e:
            print("[dhcp] fail", e, self.api.last_err)
        if ok:
            self.clients_ts = time.ticks_ms()

    def poll_weather(self, dl=4000):
        try:
            n = self.api.download_cached(P_WEATHER, WEATHER_FILE,
                                         self.cfg["poll"]["weather_ms"], dl=dl)
            self.weather_size = n
            self.wx = {"temp": find_num_file(WEATHER_FILE, "temp"),
                       "aqi": find_num_file(WEATHER_FILE, "aqi")}
        except OSError as e:
            # 不能只 pass：不清零的话 weather_size 会留着上一次的长度，
            # h_weather 就拿一个「其实不存在的文件」去响应，浏览器只看到 404。
            self.weather_size = 0
            self.wx = None
            print("[weather] fail", e, self.api.last_err)

    # ---------------- NTP ----------------
    def _tz_min(self):
        """时区分钟数。新配置存 tz_min，旧配置只有 tz（整点小时）时换算。"""
        ntp = self.cfg["ntp"]
        v = ntp.get("tz_min")
        if v is None:
            v = int(ntp.get("tz", 8)) * 60
        return int(v)

    def sync_time(self):
        """按配置的顺序向公网 NTP 服务器取时，并记录结果。"""
        up = self.cfg["ntp"].get("upstream") or ["ntp.aliyun.com"]
        try:
            # yield_cb 必须传：等待应答期间每 20ms 回一次 poll，
            # 否则单线程主循环整段停住，页面表现为「卡死 / 按钮没反应」
            res = ntpsync.sync(up, tz_off=self.tz_off, timeout=4,
                               yield_cb=self.web.poll)
            print("[ntp] sync", "ok:" + str(res.get("host")) if res.get("ok")
                  else ("fail:" + str(res.get("err"))),
                  "delay=", res.get("delay"), "offset=", res.get("offset"))
            return res
        except Exception as e:
            print("[ntp] sync err", e)
            return None

    # ---------------- 路由 ----------------
    def setup_routes(self):
        w = self.web
        # 页面
        w.serve_file("/", "www/index.html")
        w.serve_file("/index.html", "www/index.html")
        w.serve_file("/weather.html", "www/weather.html")
        w.serve_file("/dht.html", "www/dht.html")
        w.serve_file("/info.html", "www/info.html")
        w.serve_file("/radio.html", "www/radio.html")
        w.serve_file("/market.html", "www/market.html")
        w.serve_file("/ntp.html", "www/ntp.html")
        w.serve_file("/iptv.html", "www/iptv.html")
        w.serve_file("/news.html", "www/news.html")
        w.serve_file("/quake.html", "www/quake.html")
        w.serve_file("/ota.html", "www/ota.html")
        # 资源
        w.serve_file("/theme.css", "www/theme.css")
        w.serve_file("/ui.js", "www/ui.js")
        # 播放内核：两个路径都映射到同一个文件。页面按实际文件名
        # （/mpegts.min.js）取，旧的 /mpegts.js 别名保留，避免旧缓存页面 404。
        w.serve_file("/mpegts.min.js", "www/mpegts.min.js")
        w.serve_file("/mpegts.js", "www/mpegts.min.js")
        w.serve_file("/hls.min.js", "www/hls.min.js")
        w.serve_file("/hls.js", "www/hls.min.js")

        w.route("GET", "/api/health", self.h_health)
        w.route("GET", "/api/home", self.h_home)
        w.route("GET", "/api/info", self.h_info)
        w.route("GET", "/api/weather", self.h_weather)
        w.route("GET", "/api/dht", self.h_temp)
        w.route("GET", "/api/dht/export", self.h_dht_export)
        w.route("GET", "/api/weatherhist", self.h_weatherhist)
        w.route("GET", "/api/channels", self.h_channels)
        w.route("GET", "/api/services", self.h_services)
        w.route("GET", "/api/ntp", self.h_ntp)
        w.route("GET", "/api/calendar", self.h_calendar)
        w.route("GET", "/api/quote", self.h_quote)
        w.route("GET", "/api/watch", self.h_watch)
        w.route("POST", "/api/watch", self.h_watch_action)
        w.route("POST", "/api/ntp", self.h_ntp_action)
        w.route("GET", "/api/config", self.h_get_cfg)
        w.route("GET", "/api/news", self.h_news)
        w.route("GET", "/api/quake", self.h_quake)
        w.route("GET", "/api/oil", self.h_oil)
        w.route("GET", "/api/almanac", self.h_almanac)
        w.route("GET", "/api/sleep", self.h_sleep)
        w.route("POST", "/api/config", self.h_set_cfg)
        w.route("POST", "/api/led", self.h_led_action)
        w.route("POST", "/api/skin", self.h_skin_action)
        # OTA：GET 状态、PUT 单文件 / 整包（流式，请求体不进内存）、POST 收尾重启
        w.route("GET", "/api/ota", self.h_ota_get)
        w.route_stream("PUT", "/api/ota", self.h_ota_put)
        w.route_stream("PUT", "/api/ota/pack", self.h_ota_pack)
        w.route("POST", "/api/ota", self.h_ota_post)

    def poll_services(self):
        """探两个转发引擎：借路由器上的 svcstat 反代探测，绕开跨域。

        两次 CGI（各 1.1~1.6 秒）很贵，所以结果缓存 60 秒，且一律先吐旧值、
        后台再补刷——首页每打开一次就要问两遍路由器的话，单线程主循环会被
        按住两三秒，这正是「开几个页面就卡死」的帮凶。
        """
        r = self.cfg["router"]
        out = {"ok": 1, "svc": {}}
        for name, port in (("r2h", r.get("r2h_port", 5140)),
                           ("udpxy", r.get("udpxy_port", 12123))):
            try:
                d = self.api.cached_json(P_SVC % port, 60000, 2048)
                out["svc"][name] = {
                    "ok": bool(d.get("ok")),
                    "service": d.get("service", "unknown"),
                    "port": port,
                }
            except OSError:
                out["svc"][name] = {"ok": False, "service": "none", "port": port}
        self.svc_cache = out
        self.svc_ts = time.ticks_ms()

    def _svc_state(self):
        if self.svc_cache is None:
            self.poll_services()
        elif time.ticks_diff(time.ticks_ms(), self.svc_ts) >= 60000:
            self.svc_due = True
        return self.svc_cache or {"ok": 1, "svc": {}}

    def _health_state(self):
        r = self.cfg["router"]
        # 冷启动后第一次被访问时 reachable 还是 None，直接返回会让所有页面
        # 顶部显示「路由器不可达」。这里顺手取一次（TTL 20 秒）。
        if self.reachable is None:
            self.poll_status()
        return {
            "ok": 1,
            "name": self.cfg["device_name"],
            "ip": self.net.ip(),
            "rssi": self.net.rssi(),
            "up": time.ticks_diff(time.ticks_ms(), BOOT_MS) // 1000,
            "mem_free": gc.mem_free(),
            "router": {"host": r["host"], "r2h_port": r["r2h_port"],
                       "udpxy_port": r.get("udpxy_port", 12123)},
            "router_ok": bool(self.reachable),
            "led_on": 1 if _hb_enable else 0,
            "led_hw": 1 if (_np is not None or _led is not None) else 0,
            "ui_skin": (self.cfg.get("ui") or {}).get("skin", "orange"),
            "err": self.api.last_err,
        }

    def h_home(self, req):
        """首页一次取全：健康 + 服务状态 + 今日历法。

        为什么合并：首页原来要发 4 条请求（health / weather / services /
        calendar），ESP32 的 lwIP 只有约 10 个 TCP PCB，手机还要预连 6~8 条，
        每多一条真实连接都在逼近死线。合成一条后首页只剩 HTML + 本接口
        （天气实况另外一条），从 5 条降到 3 条。
        """
        out = self._health_state()
        out["svc"] = self._svc_state().get("svc", {})
        try:
            y, m, d = local_ymd()
            out["cal"] = cncal.today(y, m, d) if y else None
        except Exception as e:
            print("[cal]", e)
            out["cal"] = None
        return httpsrv.json_resp(out)

    def h_health(self, req):
        return httpsrv.json_resp(self._health_state())

    def _watch_items(self, got):
        """按 watch.json 顺序生成完整清单；取不到行情的条目保留占位。"""
        by = {d["code"]: d for d in got} if got else {}
        out = []
        partial = 0
        for it in self.watch:
            d = by.get(it["code"])
            if d:
                d["name"] = it.get("name") or it["code"]
                out.append(d)
            else:
                partial = 1
                out.append({"code": it["code"],
                            "name": it.get("name") or it["code"],
                            "missing": 1})
        return out, partial

    def h_watch(self, req):
        """自选股：列表存板上 watch.json，行情一次批量取，按需 + TTL。

        与行情页同一套限制：只有人打开页面才联网，`?force=1` 15 秒内最多一次，
        取失败仍返回完整清单。名称由前端用 GBK 解码（固件里没有 gbk 编码表）。
        """
        # 只查代码清单（新闻页标注「已在自选」用）：不联网、不查行情，
        # 行情源挂掉时也能返回，且与行情页的 items 结构解耦。
        if req.arg("a") == "codes":
            return httpsrv.json_resp({"ok": 1,
                                      "codes": [x["code"] for x in self.watch]})
        now = time.ticks_ms()
        force = req.arg("force") == "1"
        if self.watch_quotes and self.watch_ts:
            age = time.ticks_diff(now, self.watch_ts)
            if age < 0:
                age = 0
            if age < WATCH_TTL and not (force and age >= 15000):
                return httpsrv.json_resp({"ok": 1, "age": age // 1000,
                                          "partial": self.watch_partial,
                                          "items": self.watch_quotes})
        got = None
        if self.watch:
            try:
                got = rap.sina_quotes([it["code"] for it in self.watch])
            except Exception as e:
                print("[watch]", e)
        out, partial = self._watch_items(got)
        if got:
            self.watch_quotes = out
            self.watch_partial = partial
            self.watch_ts = now
            return httpsrv.json_resp({"ok": 1, "age": 0,
                                      "partial": partial, "items": out})
        # 行情源不可用时仍返回完整清单，缺失项标 missing，页面据此展示与删除。
        # 不更新缓存时间戳，TTL 到期后继续重试行情。
        return httpsrv.json_resp({"ok": 1, "no_quote": 1,
                                  "partial": 1, "items": out})

    def h_watch_action(self, req):
        """增删自选。只动板上 watch.json，不触发重启、不联网。"""
        data = req.json() or {}
        op = data.get("op")
        code = str(data.get("code") or "").strip().lower()
        # sh600519 / sz000001 / bj430047 / fx_susdcny
        ok_code = (len(code) == 8 and code[2:].isdigit()
                   and code[:2] in ("sh", "sz", "bj")) or code.startswith("fx_")
        if not ok_code:
            return httpsrv.json_resp({"ok": 0, "msg": "代码格式不对，例：sh600519"})
        if op == "add":
            if len(self.watch) >= WATCH_MAX:
                return httpsrv.json_resp({"ok": 0, "msg": "最多 %d 支" % WATCH_MAX})
            if not any(x["code"] == code for x in self.watch):
                self.watch.append({"code": code, "name": str(data.get("name") or "")})
        elif op == "del":
            self.watch = [x for x in self.watch if x["code"] != code]
        else:
            return httpsrv.json_resp({"ok": 0, "msg": "未知操作"})
        if not save_watch(self.watch):
            return httpsrv.json_resp({"ok": 0, "msg": "写入失败"})
        self.watch_quotes = None
        self.watch_ts = 0
        self.watch_partial = 0
        return httpsrv.json_resp({"ok": 1,
                                  "codes": [x["code"] for x in self.watch]})

    def h_info(self, req):
        """本机信息：全部读本地（os / sys / gc / machine），零网络请求。

        这是「状态」页的替代品。原来那页每 8 秒打一次路由器 CGI，
        路由器本身要 1.1~1.6 秒才回，单线程主循环被持续占用，
        开久了就会卡死。这里不碰 socket，毫秒级返回，也不给路由器添负担。
        """
        import os
        import sys
        gc.collect()
        free = gc.mem_free()
        alloc = gc.mem_alloc()
        v = os.statvfs("/")
        bs = v[0]
        files = []
        try:
            for name in sorted(os.listdir("/")):
                if name != "www":
                    files.append(["/" + name, os.stat("/" + name)[6]])
        except OSError:
            pass
        try:
            for name in sorted(os.listdir("/www")):
                files.append(["/www/" + name, os.stat("/www/" + name)[6]])
        except OSError:
            pass
        try:
            import network
            _wlan = network.WLAN(network.STA_IF)
            mac = ":".join(["%02x" % b for b in _wlan.config("mac")])
        except Exception:
            _wlan = None
            mac = ""

        # 芯片原生状态。注意：Python 堆（在 PSRAM 上）大，并不代表网络层安全。
        # WiFi/lwIP 只用内部 RAM，它的「最大连续块」才是判断会不会出现
        # 「连得上但没响应」的关键指标 —— 旧板就是把这个块耗到只剩 1KB 才卡的。
        try:
            import esp32
        except Exception:
            esp32 = None
        temp = None
        heap_data = []
        heap_exec = []
        if esp32 is not None:
            try:
                temp = esp32.mcu_temperature()
            except Exception:
                temp = None
            try:
                for _b in esp32.idf_heap_info(esp32.HEAP_DATA):
                    heap_data.append([_b[0], _b[1], _b[2], _b[3]])
            except Exception:
                pass
            try:
                for _b in esp32.idf_heap_info(esp32.HEAP_EXEC):
                    heap_exec.append([_b[0], _b[1], _b[2], _b[3]])
            except Exception:
                pass
        try:
            _rc = machine.reset_cause()
        except Exception:
            _rc = 0
        RESET_CN = {1: "上电", 2: "硬复位", 3: "看门狗", 4: "深睡唤醒",
                    5: "软复位", 6: "掉电"}
        try:
            import micropython
            _opt = micropython.opt_level()
        except Exception:
            _opt = -1

        _ssid = ""
        _wstat = -1
        _chan = 0
        _txp = 0
        _pm = -1
        if _wlan is not None:
            try:
                _ssid = _wlan.config("ssid") or ""
            except Exception:
                pass
            try:
                _wstat = _wlan.status()
            except Exception:
                pass
            try:
                _chan = _wlan.config("channel")
            except Exception:
                pass
            try:
                _txp = _wlan.config("txpower")
            except Exception:
                pass
            try:
                _pm = _wlan.config("pm")
            except Exception:
                pass
        STA_CN = {1000: "空闲", 1001: "连接中", 1002: "密码错误",
                  1003: "未找到 AP", 1004: "连接失败", 1010: "已连接"}
        PM_CN = {0: "关闭省电", 1: "均衡", 2: "省电"}

        u = os.uname()
        ver = sys.implementation.version
        # 代码版本：升级流程写在 ota.json（串口首次烧写时为空）
        _app = {}
        try:
            _om = load_ota()
            if _om.get("ver"):
                _app = {"ver": str(_om.get("ver")),
                        "at": int(_om.get("at") or 0),
                        "pending": 1 if _om.get("pending") else 0}
        except Exception:
            _app = {}
        return httpsrv.json_resp({
            "ok": 1,
            "fw": {"ver": "%d.%d.%d" % (ver[0], ver[1], ver[2]),
                   "build": u.version, "board": u.machine,
                   "app": _app,
                   "freq": machine.freq(), "freq_max": self.freq_max,
                   "pm_on": self.pm_on, "pm_downs": self.pm_downs,
                   "pm_mhz": (self.pm_hz // 1000000) if self.pm_on else 0,
                   "opt": _opt},
            "net": {"ip": self.net.ip(), "mac": mac,
                    "rssi": self.net.rssi(),
                    "hostname": self.cfg["wifi"].get("hostname", ""),
                    "ssid": _ssid, "status": _wstat,
                    "status_name": STA_CN.get(_wstat, str(_wstat)),
                    "channel": _chan, "txpower": _txp, "pm": _pm,
                    "pm_name": PM_CN.get(_pm, "—")},
            "chip": {"temp": temp, "reset": _rc,
                     "reset_name": RESET_CN.get(_rc, str(_rc))},
            "pm": {"on": self.pm_on,
                   "max": self.freq_max // 1000000,
                   "cur": self.pm_cur // 1000000,
                   "mhz": (self.pm_hz // 1000000) if self.pm_on else 0,
                   "idle_after": self.pm_after // 1000,
                   "downs": self.pm_downs, "down_at": self.pm_down_at,
                   "sleep_total": self.pm_sleep_total,
                   "log": self.pm_log[-12:]},
            "heap": {"data": heap_data, "exec": heap_exec},
            "mem": {"free": free, "used": alloc, "total": free + alloc},
            "flash": {"total": v[2] * bs, "avail": v[3] * bs,
                      "used": (v[2] - v[3]) * bs},
            "up": time.ticks_diff(time.ticks_ms(), BOOT_MS) // 1000,
            "ready_ms": self.ready_ms,
            "files": files,
        })

    def h_clients(self, req):
        """终端流量排行。

        **2026-11-07 已下线**（页面与路由都摘了）：它的数据源
        `/cgi-bin/netperip` 是路由器上最慢的 CGI，实测单次 25 秒都没返回，
        而板子是单线程的，等它的时候整站不响应。留着代码是为了以后路由器
        那边接口变快时能一键恢复；现在没有任何页面引用它。
        """
        ttl = 45000
        fresh = self.clients_ts and time.ticks_diff(
            time.ticks_ms(), self.clients_ts) < ttl
        if self.clients["devices"]:
            if not fresh:
                self.clients_due = True
            return httpsrv.json_resp({"ok": 1,
                                      "devices": self.clients.get("devices", []),
                                      "leases": self.clients.get("leases", []),
                                      "stale": 0 if fresh else 1})
        self.poll_clients()
        return httpsrv.json_resp({"ok": 1,
                                  "devices": self.clients.get("devices", []),
                                  "leases": self.clients.get("leases", []),
                                  "stale": 0})

    def h_calendar(self, req):
        """农历 / 节气 / 节日：纯本地查表，不联网、不读路由器 CGI。

        年度表由 cncal 生成一次落盘成 calendar.json，之后命中缓存直接返回，
        所以这个接口不会像 CGI 采集那样把单线程主循环卡住。
        """
        y, m, d = local_ymd()
        if not y:
            return httpsrv.json_resp({"ok": 0, "msg": "时间未同步"})
        try:
            return httpsrv.json_resp(cncal.today(y, m, d))
        except Exception as e:
            print("[cal]", e)
            return httpsrv.json_resp({"ok": 0, "msg": "历法不可用"})

    def h_quote(self, req):
        """行情页：指数 + 汇率，一次批量取（/list=a,b,c）。

        只有「行情页请求且缓存过期」才联网，后台完全不轮询。
        `?force=1` 可强制刷新，但 15 秒内最多真联网一次——单线程下
        连点刷新会把主循环整段堵住。取失败时 60 秒后再试，有旧值先给旧值。
        """
        q = self.cfg.get("quote") or {}
        if not q.get("on", True):
            return httpsrv.json_resp({"ok": 0, "msg": "已关闭"})
        # 兼容只写了 code/name 的旧配置
        items = q.get("items") or [{"code": q.get("code", "sh000001"),
                                    "name": q.get("name", "上证指数"),
                                    "kind": "index"}]
        ttl = int(q.get("ttl_ms", 600000))
        now = time.ticks_ms()
        force = req.arg("force") == "1"

        age = None
        if self.quote and self.quote_ts:
            age = time.ticks_diff(now, self.quote_ts)
            if age < 0:
                age = 0
            # 缓存还新鲜就直出；force 也只在满 15 秒后才真的再联网
            if age < ttl and not (force and age >= 15000):
                return httpsrv.json_resp({"ok": 1, "age": age // 1000,
                                          "items": self.quote})

        got = None
        try:
            got = rap.sina_quotes([it["code"] for it in items])
        except Exception as e:
            print("[quote]", e)

        if got:
            by = {}
            for d in got:
                by[d["code"]] = d
            out = []
            for it in items:
                d = by.get(it["code"])
                if not d:
                    continue
                # 名称与分组取自配置：返回体里的中文名是 GBK，不能直接 decode
                d["name"] = it.get("name") or it["code"]
                d["kind"] = it.get("kind") or "index"
                out.append(d)
            if out:
                self.quote = out
                self.quote_ts = now
                return httpsrv.json_resp({"ok": 1, "age": 0, "items": out})

        # 失败：提前 60 秒到期，下次再试；手里有旧值就先给旧的
        self.quote_ts = time.ticks_add(now, -(ttl - 60000)) if ttl > 65000 else now
        if self.quote:
            return httpsrv.json_resp({"ok": 1, "stale": 1,
                                      "age": (age or 0) // 1000,
                                      "items": self.quote})
        return httpsrv.json_resp({"ok": 0, "msg": "行情不可用"})

    def h_weather(self, req):
        if req.arg("force") == "1":
            # 路由器 CGI 自身有 3 小时 TTL：不清它，板子再怎么刷都是同一份旧缓存。
            # 只做「清缓存」这一个短请求，重取交给主循环（上游要串行取 8 个接口）。
            try:
                self.api.get_json(P_WEATHER_FLUSH, 2048)
            except OSError as e:
                print("[weather] flush", e, self.api.last_err)
            self.api.drop(P_WEATHER)
            self.wx_force = True
            return httpsrv.json_resp({"ok": 1, "refreshing": 1})
        # download_cached 自带 TTL（weather_ms，默认 10 分钟），命中就秒回，
        # 过期才去拉一次，所以这里可以放心每次调用。
        self.poll_weather()
        if not self.weather_size or not self._file_ok(WEATHER_FILE):
            # 内存里记着长度、flash 上却没文件（被删 / 断电丢 / rename 空窗），
            # 丢掉缓存强制重拉一次让页面自愈，而不是把 404 甩给浏览器。
            self.api.drop(P_WEATHER)
            self.poll_weather()
        if not self.weather_size or not self._file_ok(WEATHER_FILE):
            return httpsrv.json_resp({"ok": 0, "msg": "天气数据不可用（路由器 CGI 取数失败）"})
        return httpsrv.file_resp(WEATHER_FILE, httpsrv.CTYPES[".json"])

    def h_weatherhist(self, req):
        """过去 7 天历史天气：只吐已落盘的旧文件，从不在这里等 CGI。

        路由器那条 /cgi-bin/weatherhist 要**串行**向上游取 7 天，每次超时
        15 秒，冷启动常常 5 秒以上。放进请求路径里会把单线程主循环整段堵死，
        所以策略和频道库一样：
        - 有文件 → 立刻吐（几十毫秒），过期只打个「该刷了」的标记
        - 没文件 → 立刻回 pending，前端过几秒自己再来要
        真正的取数在主循环里做（refresh_weather_history）。
        """
        ttl = self.cfg["poll"].get("weatherhist_ms", 43200000)
        if self._file_ok(WHIST_FILE):
            if (not self.hist_size or not self.hist_ts
                    or time.ticks_diff(time.ticks_ms(), self.hist_ts) >= ttl):
                # 刚刚失败过就先别催，免得每个请求都触发一次 20 秒的空转
                if not self.hist_fail_ts or time.ticks_diff(
                        time.ticks_ms(), self.hist_fail_ts) >= 60000:
                    self.hist_due = True
            return httpsrv.file_resp(WHIST_FILE, httpsrv.CTYPES[".json"])
        if not self.hist_fail_ts or time.ticks_diff(
                time.ticks_ms(), self.hist_fail_ts) >= 60000:
            self.hist_due = True
        return httpsrv.json_resp({"ok": 0, "pending": 1,
                                  "msg": "历史数据准备中，稍后自动刷新"})

    def refresh_weather_history(self):
        """主循环里的补刷：7 天历史最长可能要十几秒，绝不放在请求路径上。

        等数据期间 _more() 每 0.12 秒 yield 一次，HTTP 照常服务；
        失败不删除旧文件，下次进页面时按 60 秒退避重试。
        """
        self.hist_due = False
        ttl = self.cfg["poll"].get("weatherhist_ms", 43200000)
        try:
            self.api.drop(P_WHIST)
            n = self.api.download_cached(P_WHIST, WHIST_FILE, ttl,
                                         limit=131072, dl=20000)
            if n and self._file_ok(WHIST_FILE):
                self.hist_size = n
                self.hist_ts = time.ticks_ms()
                self.hist_fail_ts = 0
                print("[whist] ok", n)
        except OSError as e:
            self.hist_fail_ts = time.ticks_ms()
            print("[whist] fail", e, self.api.last_err)

    @staticmethod
    def _file_ok(filename):
        import os
        try:
            return os.stat(filename)[6] > 0
        except OSError:
            return False

    def h_channels(self, req):
        # 18KB 的频道库不塞内存：落盘后由 HTTP 层流式吐，避免碎片化时申请失败。
        #
        # 这里刻意**不**在请求里等 CGI（stale-while-revalidate）：
        # 路由器 /cgi-bin/iptv 要 1.6~3.1 秒，而它是单线程主循环里跑的，
        # 这段时间所有别的连接都在排队——浏览器打开 IPTV 页时同时有 5~6 条
        # 连接，等到 3 秒的挂起超时就被丢掉，Chrome 再重试，形成雪崩。
        # 现在：有旧文件就立刻吐（0.3 秒），刷新标记推给主循环下一轮去做。
        ttl = self.cfg["poll"]["channels_ms"]
        # 只要 flash 上还有上次落盘的频道库就先用它——哪怕刚重启、
        # 内存里还没记长度，也比让用户等 3 秒 CGI 强。
        if self._file_ok(CHANNELS_FILE):
            if not self.channels_size or time.ticks_diff(
                    time.ticks_ms(), self.channels_ts) >= ttl:
                self.channels_due = True
            return httpsrv.file_resp(CHANNELS_FILE, httpsrv.CTYPES[".json"])
        # 第一次（或文件丢了）只能同步拉一次，否则页面没东西可显示
        try:
            self.channels_size = self.api.download_cached(
                P_CHANNELS, CHANNELS_FILE, ttl)
            self.channels_ts = time.ticks_ms()
        except OSError as e:
            print("[channels] fail", e, self.api.last_err)
            return httpsrv.json_resp({"ok": 0, "msg": "频道库不可用", "items": []})
        if not self._file_ok(CHANNELS_FILE):
            return httpsrv.json_resp({"ok": 0, "msg": "频道库不可用", "items": []})
        return httpsrv.file_resp(CHANNELS_FILE, httpsrv.CTYPES[".json"])

    def refresh_channels(self):
        """主循环里的补刷：不等请求，失败也不影响已展示的旧列表。"""
        self.channels_due = False
        try:
            self.api.drop(P_CHANNELS)
            n = self.api.download_cached(P_CHANNELS, CHANNELS_FILE,
                                         self.cfg["poll"]["channels_ms"])
            if n and self._file_ok(CHANNELS_FILE):
                self.channels_size = n
                self.channels_ts = time.ticks_ms()
        except OSError as e:
            print("[channels] refresh fail", e, self.api.last_err)

    def h_services(self, req):
        """转发引擎状态：有缓存先吐缓存，刷新交给主循环（见 poll_services）。"""
        return httpsrv.json_resp(self._svc_state())

    def h_ntp(self, req):
        """NTP 页：本机服务状态 + 上游配置 + 同步记录。"""
        tzm = self._tz_min()
        try:
            ip = self.net.ip()
        except Exception:
            ip = "—"
        return httpsrv.json_resp({
            "ok": 1,
            "local": {
                "running": ntpsrv.is_running(),
                "port": 123,
                "ip": ip,
                "served": ntpsrv.stat["served"],
                "last_client": ntpsrv.stat["last_client"],
                "last_at": ntpsrv.stat["last_at"],
                "err": ntpsrv.stat["err"],
            },
            "upstream": self.cfg["ntp"].get("upstream") or [],
            "sync_ms": self.cfg["ntp"].get("sync_ms", 1800000),
            "serve": 1 if self.ntp_serve else 0,
            "tz": tzm // 60 if tzm >= 0 else -((-tzm) // 60),   # 兼容旧页面
            "tz_min": tzm,
            "sync": ntpsync.snapshot(),
        })

    def h_ntp_action(self, req):
        """NTP 写操作：立即同步 / 启停本机服务 / 改上游 / 改间隔 / 改时区。"""
        d = req.json() or {}
        act = str(d.get("action", ""))
        val = str(d.get("value", ""))

        if act == "sync":
            self.ntp_sync_now = 1
            return httpsrv.json_resp({"ok": 1, "msg": "已排队同步，稍候刷新"})

        if act == "srv":
            # 对外 NTP 校时开关：关闭后不再监听 123/udp、不回应局域网请求，
            # 配置落盘重启后保持；板子自身的校准不停，间隔改为每小时一次。
            v = val != "off"
            if v:
                if not ntpsrv.start(123):
                    return httpsrv.json_resp({"ok": 0, "msg": "启动失败（123 端口被占？）"})
            else:
                ntpsrv.stop()
            self.ntp_serve = v
            self.ntp_srv_on = v
            self.cfg["ntp"]["serve"] = 1 if v else 0
            try:
                save_cfg(self.cfg)
            except Exception as e:
                return httpsrv.json_resp({"ok": 0, "msg": "写入失败: %s" % e}, 500)
            if v:
                return httpsrv.json_resp({"ok": 1, "msg": "NTP 校时已开启：对局域网提供 123/udp 授时"})
            return httpsrv.json_resp({"ok": 1, "msg": "NTP 校时已关闭：不对外授时，板子仍每小时自我校准"})

        if act == "upstream":
            hosts = [h.strip() for h in val.replace(" ", ",").split(",")]
            hosts = [h for h in hosts if h]
            if not hosts:
                return httpsrv.json_resp({"ok": 0, "msg": "上游列表不能为空"}, 400)
            for h in hosts:
                for ch in h:
                    if ch not in HOST_CHARS:
                        return httpsrv.json_resp({"ok": 0, "msg": "地址格式不合法: " + h}, 400)
            self.cfg["ntp"]["upstream"] = hosts
            try:
                save_cfg(self.cfg)
            except Exception as e:
                return httpsrv.json_resp({"ok": 0, "msg": "写入失败: %s" % e}, 500)
            self.ntp_sync_now = 1
            return httpsrv.json_resp({"ok": 1, "msg": "上游已保存，正在重新同步"})

        if act == "interval":
            if not val.isdigit() or int(val) < 60:
                return httpsrv.json_resp({"ok": 0, "msg": "间隔至少 60 秒"}, 400)
            self.cfg["ntp"]["sync_ms"] = int(val) * 1000
            save_cfg(self.cfg)
            return httpsrv.json_resp({"ok": 1, "msg": "同步间隔已保存"})

        if act == "tz":
            # 按整数分钟校验：页面下拉以分钟为单位（含 :30 / :45 的时区），
            # 只按小时判断会把 480 当成越界。
            try:
                tzm = int(val)
            except ValueError:
                return httpsrv.json_resp({"ok": 0, "msg": "时区必须是整数分钟"}, 400)
            if tzm < -720 or tzm > 840:
                return httpsrv.json_resp({"ok": 0, "msg": "时区超出范围"}, 400)
            self.cfg["ntp"]["tz_min"] = tzm
            # 兼容字段：只认 tz 的旧配置与旧脚本仍能读到整点小时
            self.cfg["ntp"]["tz"] = tzm // 60 if tzm >= 0 else -((-tzm) // 60)
            self.tz_off = tzm * 60
            save_cfg(self.cfg)
            self.ntp_sync_now = 1
            return httpsrv.json_resp({"ok": 1, "msg": "时区已保存，正在重新同步"})

        return httpsrv.json_resp({"ok": 0, "msg": "不支持的动作: " + act}, 400)

    def h_get_cfg(self, req):
        cfg = json.loads(json.dumps(self.cfg))
        if cfg["wifi"].get("password"):
            cfg["wifi"]["password"] = "********"
        return httpsrv.json_resp({"ok": 1, "cfg": cfg})

    def h_set_cfg(self, req):
        data = req.json()
        if not data:
            return httpsrv.json_resp({"ok": 0, "msg": "请求体不是合法 JSON"}, 400)
        cfg = self.cfg
        for k in ("device_name",):
            if k in data:
                cfg[k] = data[k]
        if "wifi" in data:
            for k, v in data["wifi"].items():
                if k == "password" and v == "********":
                    continue
                cfg["wifi"][k] = v
        if "router" in data:
            for k, v in data["router"].items():
                cfg["router"][k] = v
        try:
            save_cfg(cfg)
        except Exception as e:
            return httpsrv.json_resp({"ok": 0, "msg": "写入失败: %s" % e}, 500)
        self.reboot_at = time.ticks_ms()
        return httpsrv.json_resp({"ok": 1, "msg": "已保存，设备即将重启", "reboot": 1})

    def h_led_action(self, req):
        """板载指示灯心跳开关。只动 led.on，写盘后立即生效，不重启。"""
        if _np is None and _led is None:
            return httpsrv.json_resp({"ok": 0, "msg": "本机没有可控指示灯"}, 400)
        d = req.json() or {}
        if "on" not in d:
            return httpsrv.json_resp({"ok": 0, "msg": "缺少 on 参数"}, 400)
        v = 1 if d.get("on") else 0
        self.cfg.setdefault("led", {})["on"] = v
        try:
            save_cfg(self.cfg)
        except Exception as e:
            return httpsrv.json_resp({"ok": 0, "msg": "写入失败: %s" % e}, 500)
        led_config(self.cfg)
        return httpsrv.json_resp({"ok": 1, "on": 1 if _hb_enable else 0,
                                  "msg": "心跳已开启" if v else "心跳已关闭"})

    def h_skin_action(self, req):
        """网页主题色。只动 ui.skin，写盘后立即生效，不重启。

        存板上而不是只存浏览器：换设备、清缓存后打开还是同一套配色；
        OTA 只覆盖 .py 与 www/，不碰 config.json，升级后照样生效。
        """
        d = req.json() or {}
        skin = d.get("skin")
        if skin not in UI_SKINS:
            return httpsrv.json_resp({"ok": 0, "msg": "不支持的主题色"}, 400)
        self.cfg.setdefault("ui", {})["skin"] = skin
        try:
            save_cfg(self.cfg)
        except Exception as e:
            return httpsrv.json_resp({"ok": 0, "msg": "写入失败: %s" % e}, 500)
        return httpsrv.json_resp({"ok": 1, "skin": skin})

    # ---------------- OTA 升级（应用文件，不含固件） ----------------
    def h_ota_get(self, req):
        """升级状态：版本、上次结果、可写空间。

        只读文件系统，不碰网络。文件数现数一遍 /www：升级页打开时才调一次，
        os.listdir 是毫秒级，不值得为它维护缓存。
        """
        m = load_ota()
        try:
            n_www = len(os.listdir("www"))     # 相对路径：板子上 cwd 就是 /
        except OSError:
            n_www = 0
        try:
            v = os.statvfs("/")
            free, total = v[0] * v[3], v[0] * v[2]
        except Exception:
            free, total = 0, 0
        return httpsrv.json_resp({
            "ok": 1,
            "ver": m.get("ver", ""),
            "at": m.get("at", 0),
            "up_files": m.get("files", 0),
            "files": n_www + len(OTA_MODULES),
            "free": free, "total": total,
            "pending": m.get("pending", 0),     # 1 = 已写入、等重启生效
            "hist": m.get("hist") or [],
            # 重启后内存里的 last 没了，回退到 ota.json 里记的那一条
            "last": self.ota_last or m.get("last"),
        })

    def h_ota_put(self, req):
        """上传一个文件：PUT /api/ota?path=www/index.html&crc=123456

        走流式路由，请求体不进内存。先写 path.new，字节数与 CRC32 都对得上
        才顶替正式文件——传到一半掉线只会留下一个 .new，旧文件完好，页面
        照常能开。
        """
        rel = _ota_rel(req.arg("path"))
        if not rel:
            return httpsrv.json_resp({"ok": 0, "msg": "路径不在允许范围"}, 400)
        want = -1
        c = req.arg("crc")
        if c:
            try:
                want = int(c) & 0xffffffff
            except ValueError:
                return httpsrv.json_resp({"ok": 0, "msg": "crc 不是整数"}, 400)
        need = req.stream.total
        free = _ota_free()
        # 留 64KB 余量：littlefs 写满时连 rename 的元数据都放不下
        if free and free < need + 65536:
            return httpsrv.json_resp(
                {"ok": 0, "msg": "空间不足：需要 %dKB，剩余 %dKB"
                 % ((need >> 10) + 64, free >> 10)}, 507)

        tmp = rel + ".new"
        try:
            n, crc = _ota_recv(req.stream, tmp, need)
            if n != need:
                raise OSError("传输中断 %d/%d 字节" % (n, need))
            if want >= 0 and crc != want:
                raise OSError("CRC 不符 %d != %d" % (crc, want))
            _ota_swap(tmp, rel)
            _ota_drop_gz(rel)
        except Exception as e:
            _ota_drop(tmp)
            print("[ota]", rel, e)
            return httpsrv.json_resp({"ok": 0, "path": rel, "msg": str(e)}, 400)

        self.ota_last = {"ok": 1, "path": rel, "size": n,
                         "at": _unix_now(self.tz_off)}
        return httpsrv.json_resp({"ok": 1, "path": rel, "size": n, "crc": crc})

    def h_ota_pack(self, req):
        """上传升级包：PUT /api/ota/pack

        包格式见 scripts/ota.py：
            `MRP2` + 版本长度 u8 + 版本串 + 重复[名长 u8][名字][大小 u32][crc u32][内容]
        版本串随包一起进来，网页上传也能知道「升到了哪一版」。
        边收边解，不先落整包——整包 1.2MB，存下来再解等于多占一倍空间。
        任何一项失败立即中止，已写入的文件保持新版、其余保持旧版，逐个文件
        都有 CRC，坏掉的那一个不会被顶替。
        """
        s = req.stream
        if s.read_exact(4) != b"MRP2":
            return httpsrv.json_resp({"ok": 0, "msg": "不是升级包（缺少 MRP2 头）"}, 400)
        vb = s.read_exact(1)
        ver = s.read_exact(vb[0]).decode() if vb and vb[0] else ""
        if vb and len(ver) != vb[0]:
            return httpsrv.json_resp({"ok": 0, "msg": "包头不完整"}, 400)
        nf = 0
        nbytes = 0
        err = ""
        while True:
            b = s.read_exact(1)
            if not b:
                break
            ln = b[0]
            head = s.read_exact(ln + 8)
            if len(head) != ln + 8:
                err = "包头不完整"
                break
            name = head[:ln].decode()
            size = (head[ln] | (head[ln + 1] << 8)
                    | (head[ln + 2] << 16) | (head[ln + 3] << 24))
            want = (head[ln + 4] | (head[ln + 5] << 8)
                    | (head[ln + 6] << 16) | (head[ln + 7] << 24))
            rel = _ota_rel(name)
            if not rel:
                err = "包内含不允许的路径: " + name
                break
            free = _ota_free()
            if free and free < size + 65536:
                err = "空间不足，停在 " + rel
                break
            tmp = rel + ".new"
            try:
                n, crc = _ota_recv(s, tmp, size)
            except OSError as e:
                _ota_drop(tmp)
                err = "写入 %s 失败: %s" % (rel, e)
                break
            if n != size:
                _ota_drop(tmp)
                err = "%s 数据不完整 %d/%d" % (rel, n, size)
                break
            if crc != want:
                _ota_drop(tmp)
                err = "%s CRC 不符" % rel
                break
            _ota_swap(tmp, rel)
            _ota_drop_gz(rel)
            nf += 1
            nbytes += n

        if err:
            print("[ota] pack", err)
            return httpsrv.json_resp({"ok": 0, "msg": err, "files": nf,
                                      "bytes": nbytes}, 400)
        self.ota_last = {"ok": 1, "path": "升级包", "size": nbytes,
                         "at": _unix_now(self.tz_off)}
        try:
            _ota_note(ver, nf, "pack", self.ota_last, self.tz_off)
        except Exception as e:
            # 版本没记上不影响文件本身：文件已经逐项校验过
            print("[ota] note", e)
        return httpsrv.json_resp({"ok": 1, "files": nf, "bytes": nbytes,
                                  "ver": ver})

    def h_ota_post(self, req):
        """升级收尾：?a=done 记版本并重启，?a=reboot 只重启。"""
        d = req.json() or {}
        a = req.arg("a") or d.get("action") or ""
        if a not in ("done", "reboot"):
            return httpsrv.json_resp({"ok": 0, "msg": "未知操作"}, 400)
        if a == "done":
            nf = 0
            try:
                nf = int(req.arg("files") or d.get("files") or 0)
            except ValueError:
                nf = 0
            try:
                _ota_note(str(req.arg("ver") or d.get("ver") or ""),
                          nf, "push", self.ota_last, self.tz_off)
            except Exception as e:
                return httpsrv.json_resp({"ok": 0, "msg": "写入清单失败: %s" % e}, 500)
        self.reboot_at = time.ticks_ms()
        return httpsrv.json_resp({"ok": 1, "reboot": 1,
                                  "msg": "升级完成，设备重启中" if a == "done"
                                         else "设备重启中"})

    # ---------------- 新闻 / 地震（CSV 日文件） ----------------
    def _daily_ids(self, prefix):
        """重启后从保留期内的日文件里恢复去重键（第一列，保证无逗号）。

        只读当天与昨天不够：上游一次返回的 30 条会横跨数天，重启前写进更早
        文件的记录会被当成新记录重新追加到当天文件，同一事件出现两份。
        """
        ids = set()
        for back in range(CSV_KEEP_DAYS):
            fn = "%s-%s.csv" % (prefix, _ymd(back))
            if not self._file_ok(fn):
                continue
            try:
                with open(fn) as f:
                    for line in f:
                        k = line.split(",", 1)[0].strip()
                        if k:
                            ids.add(k)
            except OSError:
                pass
        return ids

    def _csv_stats(self, prefix):
        """近 7 天按天计数与震级分档（M3 / M4 / M5 / M6 以上）。

        按事件时间归组，不按文件日期：上游一次返回的 30 条可能横跨好几天，
        按文件算会把它们全堆在抓取当天。震级取第 2 列，时间串取第 3 列前 10 位，
        解析不出日期的行跳过，落在 7 天窗口外的也不计。
        分档均为「及以上」的累计值，页面按相邻相减得到互斥区间。
        """
        keys = []
        for back in range(CSV_KEEP_DAYS - 1, -1, -1):
            d = _ymd(back)
            keys.append(d[4:6] + "-" + d[6:8])
        idx = {}
        for i in range(len(keys)):
            idx[keys[i]] = i
        n = [0] * CSV_KEEP_DAYS
        n3 = [0] * CSV_KEEP_DAYS
        n4 = [0] * CSV_KEEP_DAYS
        n5 = [0] * CSV_KEEP_DAYS
        n6 = [0] * CSV_KEEP_DAYS
        seen = set()                      # 同一事件可能落在两个日文件里，只计一次
        for back in range(CSV_KEEP_DAYS):
            fn = "%s-%s.csv" % (prefix, _ymd(back))
            if not self._file_ok(fn):
                continue
            try:
                with open(fn) as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        parts = line.split(",", 2)
                        if len(parts) < 3:
                            continue
                        if parts[0] in seen:
                            continue
                        seen.add(parts[0])
                        stamp = parts[2].strip('"')[:10]
                        if len(stamp) != 10 or stamp[4] != "-" or stamp[7] != "-":
                            continue
                        i = idx.get(stamp[5:7] + "-" + stamp[8:10])
                        if i is None:
                            continue
                        n[i] += 1
                        try:
                            mag = float(parts[1].strip('"'))
                        except ValueError:
                            continue
                        if mag >= 3:
                            n3[i] += 1
                        if mag >= 4:
                            n4[i] += 1
                        if mag >= 5:
                            n5[i] += 1
                        if mag >= 6:
                            n6[i] += 1
            except OSError:
                pass
        days = []
        for i in range(len(keys)):
            days.append({"d": keys[i], "n": n[i], "m3": n3[i],
                         "m4": n4[i], "m5": n5[i], "m6": n6[i]})
        return {"days": days, "n": sum(n), "m3": sum(n3),
                "m4": sum(n4), "m5": sum(n5), "m6": sum(n6)}

    def _h_daily(self, prefix, ttl_key, cap, req, extra=None):
        """把最近几天的 CSV 行原样拼成 JSON 吐给页面。

        行是 CSV 原文（字段可能带引号），页面自己按引号规则拆 —— 这样板子
        不用二次编码，也省一份内存。默认只吐最新的 cap 行；`?limit=` 指定本次
        条数，`?before=<ctime>` 取该时刻之前的一段，供页面分段加载。
        """
        ttl = self.cfg["poll"].get(ttl_key, 300000)
        ts = getattr(self, prefix + "_ts")
        if req.arg("force") == "1":
            setattr(self, prefix + "_due", True)
        if not ts or time.ticks_diff(time.ticks_ms(), ts) >= ttl:
            fail = getattr(self, prefix + "_fail_ts")
            if not fail or time.ticks_diff(time.ticks_ms(), fail) >= 60000:
                setattr(self, prefix + "_due", True)
        try:
            limit = int(req.arg("limit") or 0)
        except ValueError:
            limit = 0
        if limit <= 0 or limit > cap:
            limit = cap
        try:
            before = int(req.arg("before") or 0)
        except ValueError:
            before = 0
        # 多要一条用来判断「还有更早的」，返回前再裁掉
        need = limit + 1

        def _out(d):
            if extra:
                d.update(extra)
            return httpsrv.json_resp(d)
        rows = []
        for back in range(CSV_KEEP_DAYS):
            fn = "%s-%s.csv" % (prefix, _ymd(back))
            if not self._file_ok(fn):
                continue
            got = _csv_tail(fn, need - len(rows), before)
            if got:
                rows = got + rows
            if len(rows) >= need:
                break
        if not rows:
            return _out({"ok": 0, "pending": 1,
                         "msg": "正在取数，几秒后自动刷新"})
        # 还有更早的记录：去重前就判断，否则重复行会让「是否还有更多」失真
        more = 1 if len(rows) >= need else 0
        # 各日文件按抓取日期分文件，同一事件可能同时存在于两个文件（重启后重新
        # 追加），这里按第一列去重并保留最新那份，页面不再出现两条一样的记录。
        seen = set()
        uniq = []
        for row in reversed(rows):
            k = row.split(",", 1)[0]
            if k in seen:
                continue
            seen.add(k)
            uniq.append(row)
        uniq.reverse()
        rows = uniq
        if len(rows) > limit:
            rows = rows[len(rows) - limit:]
        return _out({"ok": 1, "rows": rows, "more": more})

    def h_news(self, req):
        return self._h_daily("news", "news_ms", NEWS_ROWS_MAX, req)

    def h_quake(self, req):
        # 国内 / 全球各一份 CSV，互不覆盖；页面用 ?a=global 切到全球视图
        a = req.arg("a")
        if a == "global":
            prefix, ttl = "quakeg", "quake_ms"
        elif a == "usgs":
            prefix, ttl = "usgs", "usgs_ms"
        else:
            prefix, ttl = "quake", "quake_ms"
        # 手动刷新要真的问到上游：路由器 CGI 自带 15~30 分钟缓存，只把板端标脏
        # 等于再读回同一份 JSON，连点几次也不会有新条目。a=flush 只删 /tmp 里的
        # 缓存文件、不发上游请求，代价比一次普通取数小；真正取数仍交给主循环，
        # 不占这次请求的等待时间。
        if req.arg("force") == "1":
            self._flush_quake(prefix)
        # 统计随列表一起返回，页面不用再发一次请求；等待取数时也能先画出空图
        return self._h_daily(prefix, ttl, QUAKE_ROWS_MAX, req,
                             {"stat": self._csv_stats(prefix)})

    def _flush_quake(self, prefix):
        """清掉路由器那份上游缓存；失败只记日志，不影响本次照常吐旧数据。"""
        path = P_USGS_FLUSH if prefix == "usgs" else P_QUAKE_FLUSH
        try:
            self.api_aux.get_json(path, 1024)
        except Exception as e:
            print("[quake] flush", prefix, e)

    def _fetch_oil(self):
        """油价：整份响应只保留价格字段，省份与调价日期一并带上。"""
        try:
            d = self.api_aux.get_json(P_OIL, 8192)
        except Exception as e:
            print("[oil]", e)
            self.oil_err = "取数失败"
            return False
        if not d or d.get("code") != 200:
            self.oil_err = (d or {}).get("msg") or "上游返回异常"
            return False
        zones = []
        for name, zone in (d.get("data") or {}).items():
            if not isinstance(zone, dict):
                continue
            price = {}
            for f in OIL_FIELDS:
                v = zone.get(f)
                if v is not None:
                    price[f] = v
            zones.append({"jq": zone.get("jq") or name,
                          "area": zone.get("area") or "", "p": price})
        self.oil = {"sheng": d.get("sheng") or "", "date": d.get("date") or "",
                    "zones": zones}
        self.oil_ts = time.ticks_ms()
        self.oil_err = ""
        return True

    def _fetch_alm(self):
        """万年历：只留页面要用的字段。"""
        try:
            d = self.api_aux.get_json(P_ALMANAC, 8192)
        except Exception as e:
            print("[almanac]", e)
            self.alm_err = "取数失败"
            return False
        if not d or d.get("code") != 200:
            self.alm_err = (d or {}).get("msg") or "上游返回异常"
            return False
        alm = {}
        for f in ALM_FIELDS:
            v = d.get(f)
            if v is not None:
                alm[f] = v
        self.alm = alm
        self.alm_ts = time.ticks_ms()
        self.alm_err = ""
        return True

    def h_oil(self, req):
        ttl = self.cfg["poll"].get("oil_ms", 86400000)
        now = time.ticks_ms()
        if (req.arg("force") == "1" or not self.oil_ts or
                time.ticks_diff(now, self.oil_ts) >= ttl):
            self._fetch_oil()
        if not self.oil:
            return httpsrv.json_resp({"ok": 0, "msg": self.oil_err or "油价暂不可用"})
        out = {"ok": 1, "age": int(time.ticks_diff(now, self.oil_ts) / 1000)}
        out.update(self.oil)
        return httpsrv.json_resp(out)

    def h_almanac(self, req):
        ttl = self.cfg["poll"].get("almanac_ms", 86400000)
        now = time.ticks_ms()
        if (req.arg("force") == "1" or not self.alm_ts or
                time.ticks_diff(now, self.alm_ts) >= ttl):
            self._fetch_alm()
        if not self.alm:
            return httpsrv.json_resp({"ok": 0,
                                      "msg": self.alm_err or "万年历暂不可用"})
        out = {"ok": 1, "age": int(time.ticks_diff(now, self.alm_ts) / 1000),
               "alm": self.alm}
        return httpsrv.json_resp(out)

    # ---------------- 温湿度与气压（AHT20 + BMP280） ----------------
    def _dht_slot_now(self):
        """当前所在的采样槽号（unix 秒 // 周期秒）；时钟不可信返回 0。"""
        if not _clock_ok():
            return 0
        u = _unix_now(self.tz_off)
        if not u:
            return 0
        period_s = self.dht_period // 1000
        return u // (period_s if period_s > 0 else 1)

    def _flush_day_lines(self, prefix, pend):
        """把 [(日期, 行)] 按日期分组，每个日文件一次 open/append 写完。

        返回 (剩余待写列表, 是否写过)。写成功才从待写列表里扣掉；某一天写失败
        就停在那一组，剩下的留到下次重试。
        """
        if not pend:
            return pend, False
        groups = []
        for day, line in pend:
            if groups and groups[-1][0] == day:
                groups[-1][1].append(line)
            else:
                groups.append((day, [line]))
        cut = 0
        wrote = False
        for day, lines in groups:
            fn = "%s-%s.csv" % (prefix, day)
            try:
                with open(fn, "a") as f:
                    f.write("\n".join(lines) + "\n")
            except OSError as e:
                print("[%s] write" % prefix, e)
                break
            cut += len(lines)
            wrote = True
        if cut:
            pend = pend[cut:]
        return pend, wrote

    def _flush_logs(self):
        """把内存里攒的明细 / 整点 / 休眠行一次写进 flash。

        正常每小时一次（见 _log_flush_tick），导出接口与重启前也会调用。
        写完做两件每天一次的维护：清理过期明细、把昨天汇总进 dhtdaily.csv
        （必须在昨天的缓冲行落盘之后做，否则汇总会少最后几组）。
        """
        if not _clock_ok():
            return False
        if self.dht_pend:
            self.dht_pend, _w = self._flush_day_lines(TEMP_PREFIX,
                                                      self.dht_pend)
            if self.dht_pend:
                self.dht_err = "写入失败"
        if self.hour_pend:
            try:
                with open(TEMP_HOURLY, "a") as f:
                    f.write("\n".join(self.hour_pend) + "\n")
                self.hour_pend = []
            except OSError as e:
                print("[dht] hourly write", e)
        slept = False
        if self.sleep_pend:
            self.sleep_pend, slept = self._flush_day_lines(SLEEP_PREFIX,
                                                           self.sleep_pend)
        today = _ymd()
        if self.dht_prune_day != today:
            self.dht_prune_day = today
            _csv_prune(TEMP_PREFIX, TEMP_KEEP_DAYS, (TEMP_DAILY, TEMP_HOURLY))
            self._dht_roll(_ymd(1))
        if slept and self.sleep_day != today:
            self.sleep_day = today
            _csv_prune(SLEEP_PREFIX)
        u = _unix_now(self.tz_off)
        if u:
            self.log_flush_hour = u // LOG_FLUSH_S
        return True

    def _log_flush_tick(self):
        """主循环每秒调用：跨到下一个小时后，把攒着的行落盘一次。"""
        if not (self.dht_pend or self.hour_pend or self.sleep_pend):
            return
        if not _clock_ok():
            return
        u = _unix_now(self.tz_off)
        if not u:
            return
        hour = u // LOG_FLUSH_S
        if not self.log_flush_hour:
            # 首次：以当前小时为起点，等到下一个整点再落盘
            self.log_flush_hour = hour
            return
        if hour != self.log_flush_hour:
            self._flush_logs()

    def _dht_hourly_add(self, day, hh, temp, hum, pres):
        """整点值记入待落盘缓冲，由 _flush_logs 与明细同一次追加。

        格式：YYYYMMDD,HH,温度,湿度[,气压]。
        """
        line = "%s,%02d,%.1f,%.1f" % (day, hh, temp, hum)
        if pres is not None:
            line += ",%.1f" % pres
        self.hour_pend.append(line)

    def _dht_hourly_day(self, day):
        """读 dhthourly.csv 里某天的整点行（按日期二分定位，不整表扫描）。"""
        try:
            size = os.stat(TEMP_HOURLY)[6]
        except OSError:
            return []
        if not size:
            return []
        out = []
        try:
            with open(TEMP_HOURLY, "rb") as f:
                pos = _csv_find_pos(f, size, day)
                if pos < 0:
                    return []
                f.seek(pos)
                while True:
                    line = f.readline(48)
                    if not line:
                        break
                    line = line.decode().strip()
                    if not line:
                        continue
                    p = line.split(",")
                    if len(p) < 4:
                        continue
                    if p[0] != day:
                        break
                    try:
                        hh = int(p[1])
                        t = float(p[2])
                        h = float(p[3])
                    except ValueError:
                        continue
                    pv = None
                    if len(p) >= 5:
                        try:
                            pv = float(p[4])
                        except ValueError:
                            pv = None
                    out.append({"hh": hh, "mm": 0, "t": t, "h": h, "p": pv})
        except OSError:
            pass
        return out

    def _dht_hourly_backfill_step(self):
        """整点存档续补：把存档末行日期之后、今天之前的已有明细按天补进去。

        文件不存在时就是全量回填；中途被打断则下次启动接着补。一次只在主循环
        处理一个日文件，避免启动时长时间卡住服务；今天的明细不参与（当天的整点
        由准点采样实时写入）。续补完成前不跑在线采样，保证存档按日期有序追加。
        """
        if self.dht_hfill is None:
            # 以存档末行日期为断点：只补它之后、今天之前的日文件。中途被打断
            # （比如升级连续重启）下次启动能接着补；已写完的部分不重做，
            # 也不会把旧日期追加到新日期之后破坏排序。
            last = ""
            if self._file_ok(TEMP_HOURLY):
                tail = _csv_tail(TEMP_HOURLY, 1)
                if tail:
                    last = tail[0].split(",", 1)[0].strip()
            today = _ymd()
            names = []
            try:
                for name in os.listdir():
                    if (name.startswith(TEMP_PREFIX + "-") and
                            name.endswith(".csv")):
                        d = name[len(TEMP_PREFIX) + 1:-4]
                        if len(d) == 8 and d.isdigit() and last < d < today:
                            names.append(name)
            except OSError:
                pass
            names.sort()
            self.dht_hfill = names
        if not self.dht_hfill:
            return
        name = self.dht_hfill.pop(0)
        day = name[len(TEMP_PREFIX) + 1:-4]
        rows = _hourly_from_detail(name)
        try:
            with open(TEMP_HOURLY, "a") as f:
                for r in rows:
                    line = "%s,%02d,%.1f,%.1f" % (day, r["hh"], r["t"], r["h"])
                    if r["p"] is not None:
                        line += ",%.1f" % r["p"]
                    f.write(line + "\n")
        except OSError as e:
            print("[dht] hourly fill", e)
            self.dht_hfill = []
            return
        if rows:
            print("[dht] hourly backfill %s n=%d" % (day, len(rows)))

    def sample_temp(self, probe=False):
        """读一次传感器；采样槽到来才写盘。

        `probe=True` 是页面首次打开时触发的现读：只更新页面即时值，不写盘、
        不推进采样槽，所以数据点仍是 period_ms（默认 10 分钟）对准整点的一组。
        页面定时轮询不带这个标记，不会反复碰传感器。

        后台采样每个采样槽（unix 秒 // 周期秒）只产一行，同一槽内重启、重试
        或页面现读都不重复写；本地分钟为 0 的那一组同时记入整点存档缓冲。
        行先放在内存缓冲（dht_pend / hour_pend），由 _flush_logs 每小时整点
        一次追加到 CSV，减少 littlefs 元数据擦写；断电最多丢最近一小时的样本。
        CSV 一行：<unix 秒>,<本地时间>,<温度>,<湿度>[,气压]。第一列是整数时间戳，
        既作排序键，也保证不含逗号。NTP 未对上时不落盘（按错误日期建文件会把
        历史写乱），只更新即时读数，等校时后下一槽补上。
        """
        now = time.ticks_ms()
        # 两次读取之间至少隔 1 秒：页面现读与后台采样可能挨在一起（打开页面时
        # 后台正好到期），这里统一挡一次，主循环下一轮会重试。
        if self.dht_last_read and \
                time.ticks_diff(now, self.dht_last_read) < 1000:
            return False
        self.dht_last_read = now
        if not probe:
            self.dht_ts = now      # 现读不推进后台采样计时
        if self.dht_sensor is None:
            # 首次采样才建总线：接错或没接时构造会抛 OSError，这里捕获后
            # 按失败处理，下一轮重试，接线补齐后不用重启就能恢复。
            # env 在此处导入而不是文件头：升级时先换 main.py 再传 env.py，
            # 中间那次重启不会因为缺模块起不来，页面照常提供。
            try:
                import env
            except ImportError:
                print("[dht] 缺少 env.py")
                self.dht_err = "缺少 env.py"
                return False
            try:
                self.dht_sensor = env.Env(self.dht_bus, self.dht_sda,
                                          self.dht_scl)
            except Exception as e:
                print("[dht] init err", e)
                self.dht_fail = (self.dht_fail or 0) + 1
                if not self.dht_fail_ts:
                    self.dht_fail_ts = now
                if self.dht_fail >= 2 and \
                        time.ticks_diff(now, self.dht_fail_ts) >= TEMP_RETRY_MS:
                    self.dht_err = "未找到 AHT20"
                return False
        try:
            v = self.dht_sensor.read()
        except Exception as e:
            print("[dht] read err", e)
            self.dht_sensor = None      # 重新初始化总线
            v = None
        if not v:
            # 单次读取失败只记日志：连续两次且距首次失败够 30 秒才在页面上报错，
            # 避免一次抖动就一片红。
            self.dht_fail = (self.dht_fail or 0) + 1
            if not self.dht_fail_ts:
                self.dht_fail_ts = now
            if self.dht_fail >= 2 and \
                    time.ticks_diff(now, self.dht_fail_ts) >= TEMP_RETRY_MS:
                self.dht_err = "读取失败"
            return False
        temp, hum, pres = v
        if self.dht_t_off or self.dht_h_off:
            temp = round(temp + self.dht_t_off, 1)
            hum = round(hum + self.dht_h_off, 1)
            if hum < 0:
                hum = 0.0
            elif hum > 100:
                hum = 100.0
        if pres is not None and self.dht_p_off:
            pres = pres + self.dht_p_off
        self.dht_fail = 0
        self.dht_fail_ts = 0
        t = time.localtime()
        self.dht = {"h": hum, "t": temp, "p": pres,
                    "ts": "%04d-%02d-%02d %02d:%02d:%02d" % (
                        t[0], t[1], t[2], t[3], t[4], t[5])}
        self.dht_err = ""
        if probe:
            return True             # 现读不落盘，数据点仍按采样槽产生
        u = _unix_now(self.tz_off)
        if not u:
            return True
        period_s = self.dht_period // 1000
        if period_s < 1:
            period_s = 1
        slot = u // period_s
        if slot == self.dht_slot:
            return True             # 这个槽已处理过（或开机已对齐），不重复写
        fn = "%s-%s.csv" % (TEMP_PREFIX, _ymd())
        # 今天末行已落在这个槽里（重启后内存里的 dht_slot 丢了）就只更新即时值；
        # 跨天 0 点读的是新文件，没有末行，不会误判。
        last_u = _csv_last_u(fn)
        if last_u and last_u // period_s == slot:
            self.dht_slot = slot
            print("[dht] 本槽已有数据，只更新即时值")
            return True
        # 第五列是气压：BMP280 缺失或读失败时整列不写，历史行因此可能只有
        # 四列，解析端按「列数不足即 None」处理。
        line = "%d,%s,%.1f,%.1f" % (u, _csv_q(self.dht["ts"]), temp, hum)
        if pres is not None:
            line += ",%.1f" % pres
        # 先攒内存，整点由 _flush_logs 一次追加（见 LOG_FLUSH_S 的说明）
        day = _ymd()
        self.dht_pend.append((day, line))
        self.dht_slot = slot
        # 整点存档：本地分钟为 0 的这一组（对齐采样下即每个整点那组）
        if t[4] == 0:
            self._dht_hourly_add("%04d%02d%02d" % (t[0], t[1], t[2]), t[3],
                                 temp, hum, pres)
        print("[dht] %.1fC %.1f%% %s -> %s(缓存)" % (
            temp, hum, "-" if pres is None else "%.1fhPa" % pres, fn))
        return True

    def _dht_daily_has(self, day):
        """dhtdaily.csv 里是否已有该日期的汇总行。"""
        try:
            with open(TEMP_DAILY) as f:
                for line in f:
                    if line[:8] == day:
                        return True
        except OSError:
            pass
        return False

    def _dht_roll(self, day):
        """把某一天的明细汇总成一行，追加到 dhtdaily.csv（幂等）。

        一天 144 行、约 6.2KB，逐行解析约几十毫秒，且每天只做一次；
        之所以不边写边累加，是因为那样跨天时会丢：重启后内存累计就没了。
        """
        if not _clock_ok() or self._dht_daily_has(day):
            return False
        fn = "%s-%s.csv" % (TEMP_PREFIX, day)
        if not self._file_ok(fn):
            return False
        n = 0
        st = 0.0
        sh = 0.0
        sp = 0.0
        np = 0
        tmin = tmax = hmin = hmax = None
        pmin = pmax = None
        try:
            with open(fn) as f:
                for line in f:
                    p = _csv_split(line)
                    if len(p) < 4:
                        continue
                    try:
                        t = float(p[2])
                        h = float(p[3])
                    except ValueError:
                        continue
                    n += 1
                    st += t
                    sh += h
                    if tmin is None or t < tmin:
                        tmin = t
                    if tmax is None or t > tmax:
                        tmax = t
                    if hmin is None or h < hmin:
                        hmin = h
                    if hmax is None or h > hmax:
                        hmax = h
                    if len(p) >= 5:
                        try:
                            pr = float(p[4])
                        except ValueError:
                            pr = None
                        if pr is not None:
                            np += 1
                            sp += pr
                            if pmin is None or pr < pmin:
                                pmin = pr
                            if pmax is None or pr > pmax:
                                pmax = pr
        except OSError as e:
            print("[dht] roll read", e)
            return False
        if not n:
            return False
        row = "%s,%.1f,%.1f,%.1f,%.1f,%.1f,%.1f,%d" % (
            day, st / n, tmin, tmax, sh / n, hmin, hmax, n)
        # 气压三列只在当天真的有读数时追加：BMP280 缺失的日子仍是 8 列老格式，
        # 解析端按列数判断。
        if np:
            row += ",%.1f,%.1f,%.1f" % (sp / np, pmin, pmax)
        try:
            with open(TEMP_DAILY, "a") as f:
                f.write(row + "\n")
        except OSError as e:
            print("[dht] roll write", e)
            return False
        print("[dht] daily %s n=%d %.1f/%.1f-%.1f p=%d" % (
            day, n, st / n, tmin, tmax, np))
        return True

    def h_temp(self, req):
        """温湿度数据。明细与汇总两种返回形态。

        `range=hours&d=YYYYMMDD` 返回该日每小时整点行（列表 `hours`，每项
        `hh` / `mm` / `t` / `h` / `p`）：明细还在时从明细取（优先 :00 组，老数据
        退回该小时最后一组），超过保留期后从整点存档 `dhthourly.csv` 取；
        `range=last` 只回最近 1 行，供首页卡片显示最新一组；`range=today` 当天
        明细（最多 200 行）；无参数为近 7 天明细（最多 1008 行，约 48KB）；
        `range=month&m=YYYYMM` 指定月份的每日汇总，m 缺省取最近一个有数据的
        月；`range=year` 今年以来的每日汇总。

        明细行是 `unix 秒,本地时间,温度,湿度[,气压]` 的 CSV 原文，由页面自行
        拆分；气压列可能缺失（读不到 BMP280 时不写）。汇总行已解析成对象
        （日均 / 最低 / 最高 / 样本数，含气压三列），页面直接画范围带。

        带 `now=1` 表示页面刚打开：请主循环现读一次传感器，让「即时值」是真
        当前值。主循环的采样是 10 分钟一组，不打开页面就只有那一组。

        这里只置标记，不在这里读：降频状态下换频会让当前 TCP 连接失联（实测
        客户端收到空回复），现读必须交给主循环执行。请求立刻返回旧值，页面
        2.5 秒后补拉一次拿到新值。5 秒内重复请求不再置标记。
        """
        if req.arg("now") and self.dht_on:
            now = time.ticks_ms()
            if not self.dht_probe_want_ts or \
                    time.ticks_diff(now, self.dht_probe_want_ts) >= TEMP_PROBE_MS:
                self.dht_probe_want_ts = now
                self.dht_probe_due = 1
        a = req.arg("range") or ""
        m = req.arg("m") or ""
        if a == "hours":
            d = req.arg("d") or _ymd()
            if len(d) != 8 or not d.isdigit():
                return httpsrv.json_resp({"ok": 0, "msg": "日期格式应为 YYYYMMDD"})
            fn = "%s-%s.csv" % (TEMP_PREFIX, d)
            if self._file_ok(fn):
                # 明细还在时从明细算（老数据没有 :00 组，取该小时最后一组）
                hours = _hourly_from_detail(fn)
            else:
                # 超过明细保留期后读整点存档
                hours = self._dht_hourly_day(d)
            if d == _ymd() and self.hour_pend:
                # 整点刚采完、还没落盘的那一瞬间也把内存里的整点行算上
                have = [x["hh"] for x in hours]
                add = [r for r in self._hourly_pend_day(d)
                       if r["hh"] not in have]
                if add:
                    hours = sorted(hours + add, key=lambda x: x["hh"])
            return httpsrv.json_resp({"ok": 1, "mode": "hours", "range": "hours",
                                      "d": d, "hours": hours})
        rows = []
        days = []
        months = []
        mode = "rows"
        if a == "month":
            mode = "days"
            if not m:
                m = _ymd()[:6]          # 缺省看当月；传 m 则看历史月份
            days, months = self._dht_daily(m)
        elif a == "year":
            mode = "days"
            days, months = self._dht_daily(_ymd()[:4])
        elif a == "last":
            # 首页卡片只要最新一组：回 1 行，不为一张卡拉 200 行明细
            if self.dht_pend:
                rows = [self.dht_pend[-1][1]]
            else:
                fn = "%s-%s.csv" % (TEMP_PREFIX, _ymd())
                if self._file_ok(fn):
                    rows = _csv_tail(fn, 1)
                if not rows:
                    rows = self._dht_rows(1)
        elif a == "today":
            fn = "%s-%s.csv" % (TEMP_PREFIX, _ymd())
            if self._file_ok(fn):
                rows = _csv_tail(fn, TEMP_TODAY_MAX)
            if self.dht_pend:
                rows = rows + self._dht_pend_rows(_ymd())
                if len(rows) > TEMP_TODAY_MAX:
                    rows = rows[len(rows) - TEMP_TODAY_MAX:]
        else:
            a = "7d"
            rows = self._dht_rows(TEMP_ROWS_MAX)
        cur = self.dht or {}
        return httpsrv.json_resp({
            "ok": 1,
            "on": 1 if self.dht_on else 0,
            "bus": self.dht_bus,
            "sda": self.dht_sda,
            "scl": self.dht_scl,
            "period_ms": self.dht_period,
            "now": {"t": cur.get("t"), "h": cur.get("h"), "p": cur.get("p"),
                    "ts": cur.get("ts") or ""},
            "err": self.dht_err,
            "mode": mode,
            "range": a,
            "m": m,
            "rows": rows,
            "days": days,
            "months": months,
            "keep": TEMP_KEEP_DAYS,
        })

    def h_dht_export(self, req):
        """下载 CSV：what=detail|daily|hourly。

        detail 按 range 取日期区间（today / 7d / month&m=YYYYMM / year / all），
        多个日文件按日期顺序拼成一个流，文件名放在 Content-Disposition 里；
        daily / hourly 原样吐汇总与整点存档。
        """
        # 先把内存里尚未落盘的行写进 CSV，导出的才是完整数据
        self._flush_logs()
        what = req.arg("what") or "detail"
        names = []
        label = TEMP_HOURLY
        if what == "daily":
            if self._file_ok(TEMP_DAILY):
                names = [TEMP_DAILY]
            label = TEMP_DAILY
        elif what == "hourly":
            if self._file_ok(TEMP_HOURLY):
                names = [TEMP_HOURLY]
            label = TEMP_HOURLY
        else:
            rng = req.arg("range") or "all"
            m = req.arg("m") or ""
            if rng == "today":
                a = b = _ymd()
                label = "%s-%s.csv" % (TEMP_PREFIX, a)
            elif rng == "7d":
                b = _ymd()
                a = _ymd(6)
                label = "%s-7d-%s.csv" % (TEMP_PREFIX, b)
            elif rng == "month":
                if len(m) != 6 or not m.isdigit():
                    m = _ymd()[:6]       # 缺省本月，与 /api/dht 的 month 一致
                a = m + "01"
                b = m + "31"
                label = "%s-%s.csv" % (TEMP_PREFIX, m)
            elif rng == "year":
                y = _ymd()[:4]
                a = y + "0101"
                b = y + "1231"
                label = "%s-%s.csv" % (TEMP_PREFIX, y)
            else:
                a = "00000000"
                b = "99999999"
                label = "%s-all-%s.csv" % (TEMP_PREFIX, _ymd())
            try:
                found = sorted(os.listdir())
            except OSError:
                found = []
            pre = TEMP_PREFIX + "-"
            for name in found:
                if not (name.startswith(pre) and name.endswith(".csv")):
                    continue
                d = name[len(pre):-4]
                if len(d) == 8 and d.isdigit() and a <= d <= b:
                    names.append(name)
        if not names:
            return httpsrv.text(404, "no data")
        r = httpsrv.Resp(b"", 200, "text/csv; charset=utf-8",
                         [("Cache-Control", "no-store"),
                          ("Content-Disposition",
                           'attachment; filename="%s"' % label)])
        r.file = names[0] if len(names) == 1 else names
        return r

    def _dht_rows(self, limit):
        """近 7 天明细：从最近的日文件往后倒着凑够 limit 行。"""
        rows = []
        for back in range(CSV_KEEP_DAYS):
            fn = "%s-%s.csv" % (TEMP_PREFIX, _ymd(back))
            if not self._file_ok(fn):
                continue
            got = _csv_tail(fn, limit - len(rows))
            if got:
                rows = got + rows
            if len(rows) >= limit:
                break
        if self.dht_pend:
            # 还没落盘的几组也算在内；调用方要的是最新 limit 行
            rows = rows + self._dht_pend_rows()
        if len(rows) > limit:
            rows = rows[len(rows) - limit:]
        return rows

    def _dht_pend_rows(self, day=None):
        """内存里待落盘的明细行（按时间升序）；day 为空取全部。"""
        if day is None:
            return [line for _d, line in self.dht_pend]
        return [line for d, line in self.dht_pend if d == day]

    def _hourly_pend_day(self, day):
        """尚未落盘的整点行，结构与 _dht_hourly_day 相同。"""
        out = []
        for line in self.hour_pend:
            p = line.split(",")
            if len(p) < 4 or p[0] != day:
                continue
            try:
                hh = int(p[1])
                t = float(p[2])
                h = float(p[3])
            except ValueError:
                continue
            pv = None
            if len(p) >= 5:
                try:
                    pv = float(p[4])
                except ValueError:
                    pv = None
            out.append({"hh": hh, "mm": 0, "t": t, "h": h, "p": pv})
        return out

    def _dht_daily(self, prefix=""):
        """读每日汇总文件，返回 (days, months)。

        prefix 用于筛月份（`202612`）或年份（`2026`）；文件最多 366 行 / 22KB，
        一次全读即可，不必按块倒读。
        """
        days = []
        months = []
        try:
            with open(TEMP_DAILY) as f:
                for line in f:
                    line = line.strip()
                    if len(line) < 10:
                        continue
                    d = line[:8]
                    if not d.isdigit():
                        continue
                    k = d[:6]
                    if k not in months:
                        months.append(k)
                    if prefix and not d.startswith(prefix):
                        continue
                    p = line.split(",")
                    if len(p) < 8:
                        continue
                    try:
                        d0 = {"d": d, "ta": float(p[1]),
                              "tmin": float(p[2]), "tmax": float(p[3]),
                              "ha": float(p[4]),
                              "hmin": float(p[5]), "hmax": float(p[6]),
                              "n": int(p[7]), "pa": None, "pmin": None,
                              "pmax": None}
                        if len(p) >= 11:
                            d0["pa"] = float(p[8])
                            d0["pmin"] = float(p[9])
                            d0["pmax"] = float(p[10])
                        days.append(d0)
                    except ValueError:
                        continue
        except OSError:
            pass
        return days, months

    def _news_last_ctime(self):
        """从近几天的 CSV 里找出已收录的最新时间，供重启后接续翻页。"""
        best = 0
        for back in range(CSV_KEEP_DAYS):
            fn = "news-%s.csv" % _ymd(back)
            if not self._file_ok(fn):
                continue
            try:
                with open(fn) as f:
                    for line in f:
                        parts = line.split(",", 2)
                        if len(parts) < 2:
                            continue
                        try:
                            v = int(parts[1])
                        except ValueError:
                            continue
                        if v > best:
                            best = v
            except OSError:
                pass
        return best

    def refresh_news(self):
        """新闻电报：按 last_time 往前翻页，追平上次采集时刻后逐页落盘。"""
        if not _clock_ok():
            return False          # 时间未同步：不落盘、不推进边界，下一轮再试
        self.news_due = False
        t0 = time.ticks_ms()
        cfg = self.cfg["poll"]
        pages = int(cfg.get("news_pages", 6))
        if pages < 1:
            pages = 1
        if pages > 24:
            pages = 24
        if not self.news_ids:
            self.news_ids = self._daily_ids("news")
        if not self.news_last_ctime:
            self.news_last_ctime = self._news_last_ctime()
        boundary = self.news_last_ctime
        fn = "news-%s.csv" % _ymd()
        added = 0
        newest = boundary
        cursor = 0
        done = False
        pages_used = 0
        why = "未完成"
        try:
            with open(fn, "a") as f:
                for page in range(pages):
                    path = P_NEWS if page == 0 else P_NEWS_PAGE % cursor
                    try:
                        d = self.api_aux.get_json(path, 65536)
                    except Exception as e:
                        why = "上游错"
                        print("[news] page", page, e)
                        break
                    rd = ((d or {}).get("data") or {}).get("roll_data") or []
                    if not rd:
                        why = "空页"
                        break
                    pages_used = page + 1
                    times = []
                    for n in rd:
                        ct = int(n.get("ctime") or 0)
                        if ct:
                            times.append(ct)
                            if ct > newest:
                                newest = ct
                        nid = n.get("id")
                        if nid is None:
                            continue
                        k = str(nid)
                        if k in self.news_ids:
                            continue
                        self.news_ids.add(k)
                        subj = " ".join((s.get("subject_name") or "")
                                        for s in (n.get("subjects") or [])[:2])
                        stk = " ".join(((s.get("StockID") or s.get("stock_id") or "")
                                        + (s.get("name") or ""))
                                       for s in (n.get("stock_list") or [])[:3])
                        f.write("%s,%s,%s,%s,%s,%s,%s\n" % (
                            k, ct, n.get("level") or "",
                            _csv_q(subj), _csv_q(stk),
                            _csv_q(n.get("title") or n.get("brief") or ""),
                            _csv_q((n.get("content") or "")[:1000])))
                        added += 1
                    cursor = min(times) if times else 0
                    if not cursor:
                        why = "无时间"
                        break
                    if boundary and cursor <= boundary:
                        done = True
                        why = "追平"
                        break
                    if page == pages - 1:
                        done = True      # 翻满页数，接受已覆盖的区间
                        why = "满页"
        except OSError as e:
            print("[news] write", e)
            self.news_fail_ts = time.ticks_ms()
            return False
        if not pages_used:
            self.news_fail_ts = time.ticks_ms()
            return False
        if done:
            self.news_last_ctime = newest
        else:
            self.news_fail_ts = time.ticks_ms()
        self.news_ts = time.ticks_ms()
        _csv_prune("news")
        print("[news] +%d 条 共%d 页%d %dms %s" % (
            added, len(self.news_ids), pages_used,
            time.ticks_diff(self.news_ts, t0), why))
        return True

    def refresh_quake(self):
        """地震：取最近 30 条，按「时间_震级」去重后追加到当天 CSV。"""
        if not _clock_ok():
            return False
        self.quake_due = False
        t0 = time.ticks_ms()
        try:
            d = self.api_aux.get_json(P_QUAKE, 32768)
        except Exception as e:
            print("[quake]", e)
            self.quake_fail_ts = time.ticks_ms()
            return False
        rows = (d or {}).get("data") or []
        if not rows:
            self.quake_fail_ts = time.ticks_ms()
            return False
        if not self.quake_ids:
            self.quake_ids = self._daily_ids("quake")
        fn = "quake-%s.csv" % _ymd()
        added = 0
        buf = []                      # 先攒着，没有新条目就不建空文件
        for n in rows:
            addtime = str(n.get("addtime") or "")
            leve = str(n.get("leve") or "")
            if not addtime:
                continue
            k = addtime.replace(" ", "_").replace(":", "") + "_" + leve
            if k in self.quake_ids:
                continue
            self.quake_ids.add(k)
            buf.append("%s,%s,%s,%s,%s,%s,%s\n" % (
                k, leve, _csv_q(addtime),
                _csv_q(n.get("weizhi") or ""),
                n.get("shendu") or "", n.get("weidu") or "",
                n.get("jingdu") or ""))
            added += 1
        if buf:
            try:
                with open(fn, "a") as f:
                    f.write("".join(buf))
            except OSError as e:
                print("[quake] write", e)
                self.quake_fail_ts = time.ticks_ms()
                return False
        self.quake_ts = time.ticks_ms()
        _csv_prune("quake")
        print("[quake] +%d 条 共%d %dms" % (added, len(self.quake_ids),
                                           time.ticks_diff(self.quake_ts, t0)))
        return True

    def refresh_usgs(self):
        """USGS 全球地震（M2.5+ 近 24 小时）。

        上游是 CSV：time,latitude,longitude,depth,mag,...,id,...,place。
        转成与其它地震源一致的 7 列（key,震级,本地时间,位置,深度,纬度,经度），
        页面无需区分来源。
        """
        if not _clock_ok():
            return False
        self.usgs_due = False
        t0 = time.ticks_ms()
        try:
            # 上限 64KB：USGS 的 2.5_day.csv 行数随当日震次波动，实测已达 18KB。
            # 旧值 16384 一旦被超过，客户端抛 oversize，整轮取数作废、一整天补不上。
            raw = self.api_aux.get(P_USGS, 65536)
        except Exception as e:
            print("[usgs]", e)
            self.usgs_fail_ts = time.ticks_ms()
            return False
        if not raw:
            self.usgs_fail_ts = time.ticks_ms()
            return False
        try:
            text = raw.decode()
        except Exception:
            text = ""
        if not self.usgs_ids:
            self.usgs_ids = self._daily_ids("usgs")
        fn = "usgs-%s.csv" % _ymd()
        added = 0
        buf = []
        for line in text.split("\n"):
            line = line.strip()
            if not line or line.startswith("time,"):
                continue
            f = _csv_split(line)
            if len(f) < 14:
                continue
            tm = _iso_local(f[0], self.tz_off)
            if not tm:
                continue
            mag = f[4]
            if not mag:
                continue
            k = "u" + (f[11] or tm.replace(" ", "_"))
            if k in self.usgs_ids:
                continue
            self.usgs_ids.add(k)
            buf.append("%s,%s,%s,%s,%s,%s,%s\n" % (
                k, mag, _csv_q(tm), _csv_q(f[13]),
                f[3] or "", f[1] or "", f[2] or ""))
            added += 1
        if buf:
            try:
                with open(fn, "a") as f:
                    f.write("".join(buf))
            except OSError as e:
                print("[usgs] write", e)
                self.usgs_fail_ts = time.ticks_ms()
                return False
        self.usgs_ts = time.ticks_ms()
        _csv_prune("usgs")
        print("[usgs] +%d 条 共%d %dms" % (added, len(self.usgs_ids),
                                           time.ticks_diff(self.usgs_ts, t0)))
        return True

    def refresh_quake_global(self):
        """全球震情速报：取最近 10 条（含海外），按「时间_震级」去重落盘。"""
        if not _clock_ok():
            return False
        self.quakeg_due = False
        t0 = time.ticks_ms()
        try:
            d = self.api_aux.get_json(P_QUAKE_GLOBAL, 32768)
        except Exception as e:
            print("[quakeg]", e)
            self.quakeg_fail_ts = time.ticks_ms()
            return False
        rows = (d or {}).get("data") or []
        if not rows:
            self.quakeg_fail_ts = time.ticks_ms()
            return False
        if not self.quakeg_ids:
            self.quakeg_ids = self._daily_ids("quakeg")
        fn = "quakeg-%s.csv" % _ymd()
        added = 0
        try:
            with open(fn, "a") as f:
                for n in rows:
                    tm = str(n.get("time") or n.get("addtime") or "")
                    leve = str(n.get("leve") or "")
                    if not tm:
                        continue
                    k = tm.replace(" ", "_").replace(":", "") + "_" + leve
                    if k in self.quakeg_ids:
                        continue
                    self.quakeg_ids.add(k)
                    # dizhi 末尾带「（北纬34.23度东经88.14度）」，页面已单独显示坐标
                    place = str(n.get("dizhi") or n.get("weizhi") or "")
                    place = place.split("（")[0]
                    f.write("%s,%s,%s,%s,%s,%s,%s\n" % (
                        k, leve, _csv_q(tm), _csv_q(place),
                        n.get("shendu") or "", n.get("weidu") or "",
                        n.get("jingdu") or ""))
                    added += 1
        except OSError as e:
            print("[quakeg] write", e)
            self.quakeg_fail_ts = time.ticks_ms()
            return False
        self.quakeg_ts = time.ticks_ms()
        _csv_prune("quakeg")
        print("[quakeg] +%d 条 共%d %dms" % (added, len(self.quakeg_ids),
                                            time.ticks_diff(self.quakeg_ts, t0)))
        return True

    # ---------------- 空闲降频 ----------------
    def _sleep_save(self, start_s, end_s, mhz):
        """把一段已结束的休眠记入待落盘缓冲，整点随其它日志一起写入日文件。

        内存里的区间是「相对开机的秒」，重启即失效，落盘前必须换成绝对
        时间，否则跨重启无法比较。时钟没对上就直接跳过：按错误日期写盘
        之后，7 天轮转又会把它当成有效历史留着。
        """
        if not _clock_ok():
            return
        now_s = time.ticks_diff(time.ticks_ms(), BOOT_MS) // 1000
        end_unix = _unix_now(self.tz_off) - (now_s - end_s)
        start_unix = end_unix - (end_s - start_s)
        if end_unix <= 0 or start_unix <= 0:
            return
        day = _ymd()
        # 第一列是去重键，第二列放结束时间：_csv_tail 的 before
        # 游标按第二列做整数比较，翻页才能对上。
        line = "%d-%d,%d,%d,%d,%d" % (
            start_unix, end_unix, end_unix, start_unix, end_s - start_s, mhz)
        # 先攒内存，整点随明细一起落盘（见 LOG_FLUSH_S），过期清理也在那时做
        self.sleep_pend.append((day, line))

    def _sleep_stats(self):
        """近 7 天的休眠合计：段数与总秒数，按第 4 列累加。"""
        n = 0
        total = 0
        for back in range(CSV_KEEP_DAYS):
            fn = "%s-%s.csv" % (SLEEP_PREFIX, _ymd(back))
            if not self._file_ok(fn):
                continue
            try:
                with open(fn) as f:
                    for line in f:
                        p = line.rstrip("\r\n").split(",")
                        if len(p) < 5:
                            continue
                        try:
                            v = int(p[3])
                        except ValueError:
                            continue
                        total += v
                        n += 1
            except OSError:
                pass
        # 尚未落盘的休眠段也算进来（最多最近一小时的几段）
        for _d, line in self.sleep_pend:
            p = line.split(",")
            if len(p) < 5:
                continue
            try:
                total += int(p[3])
                n += 1
            except ValueError:
                pass
        return n, total

    def h_sleep(self, req):
        """休眠记录：近 7 天每段一行，可按结束时间往更早翻页。

        数据取自日文件而非内存 —— `pm.log` 只留本次开机的 24 段，
        重启就没了，页面上的历史也就无从谈起。
        """
        try:
            limit = int(req.arg("limit") or 0)
        except ValueError:
            limit = 0
        if limit <= 0 or limit > SLEEP_ROWS_MAX:
            limit = SLEEP_ROWS_MAX
        try:
            before = int(req.arg("before") or 0)
        except ValueError:
            before = 0
        need = limit + 1          # 多要一条用来判断「还有更早的」
        rows = []
        pend = {}
        for day, line in self.sleep_pend:
            pend.setdefault(day, []).append(line)
        for back in range(CSV_KEEP_DAYS):
            d = _ymd(back)
            fn = "%s-%s.csv" % (SLEEP_PREFIX, d)
            got = []
            if self._file_ok(fn):
                got = _csv_tail(fn, need - len(rows), before)
            # 内存里还没落盘的几段比文件里的新，拼在当天末尾
            if d in pend:
                for ln in pend[d]:
                    if before:
                        q = ln.split(",", 2)
                        try:
                            if int(q[1]) >= before:
                                continue
                        except (ValueError, IndexError):
                            continue
                    got.append(ln)
            if got:
                rows = got + rows
            if len(rows) >= need:
                break
        more = 0
        if len(rows) > limit:
            more = 1
            rows = rows[len(rows) - limit:]
        out = []
        for line in rows:
            p = line.split(",")
            if len(p) < 5:
                continue
            try:
                out.append({"s": int(p[2]), "e": int(p[1]),
                            "d": int(p[3]), "mhz": int(p[4])})
            except ValueError:
                continue
        n, total = self._sleep_stats()
        return httpsrv.json_resp({"ok": 1, "rows": out, "more": more,
                                  "sum": {"n": n, "sleep": total,
                                          "days": CSV_KEEP_DAYS}})

    def _freq_temp(self, hz):
        """临时换频：不记休眠统计、不打日志、不累加降频次数。

        只给「必须在满频下完成的一小段动作」用（DHT11 单总线采样）。切回低频
        后 pm_down_at 保持原值，这次降频期在统计里仍然连续。
        """
        if hz == self.pm_cur:
            return True
        try:
            machine.freq(hz)
            bytearray(2048)     # 与 _set_freq 同样摸一下 PSRAM 堆
            self.pm_cur = machine.freq()
            if self.pm_cur != hz:
                raise OSError("freq not applied")
            return True
        except Exception as e:
            print("[pm] temp freq %d fail:" % hz, e)
            # 换频不可靠就彻底停用空闲降频，否则传感器会一直读不到
            self.pm_on = False
            try:
                machine.freq(self.freq_max)
                self.pm_cur = machine.freq()
            except Exception:
                pass
            return False

    def _set_freq(self, hz):
        """切换 CPU 频率。切不动就永久关掉这个功能，不要每轮刷日志。"""
        if hz == self.pm_cur:
            return
        try:
            machine.freq(hz)
            # 换频当轮摸一下堆（Python 堆在 PSRAM 上）：PSRAM 时序要是没跟上，
            # 崩在这里比崩在别人的请求里好定位。2KB 只在切换的那一轮分配。
            bytearray(2048)
            self.pm_cur = machine.freq()
            if self.pm_cur != hz:
                raise OSError("freq not applied")
        except Exception as e:
            print("[pm] freq %d fail:" % hz, e)
            self.pm_on = False          # 这平台改不了频，别再试了
            try:
                machine.freq(self.freq_max)   # 尽量爬回满频
            except Exception:
                pass
            try:
                self.pm_cur = machine.freq()  # 记真实值，别让状态撒谎
            except Exception:
                self.pm_cur = self.freq_max
            return
        if hz < self.freq_max:
            self.pm_downs += 1
            self.pm_down_at = time.ticks_diff(time.ticks_ms(), BOOT_MS) // 1000
            print("[pm] idle ->", hz // 1000000, "MHz")
        else:
            if self.pm_down_at:
                now_s = time.ticks_diff(time.ticks_ms(), BOOT_MS) // 1000
                self.pm_log.append((self.pm_down_at, now_s))
                self.pm_sleep_total += now_s - self.pm_down_at
                if len(self.pm_log) > PM_LOG_MAX:
                    del self.pm_log[0]
                # 同时落盘：内存只留本次开机，日文件才是跨重启的历史
                self._sleep_save(self.pm_down_at, now_s,
                                 self.pm_hz // 1000000)
                self.pm_down_at = 0
            print("[pm] busy ->", hz // 1000000, "MHz")

    def idle_power(self, now):
        """有请求就回满频，连续 idle_after_s 没人访问就降频。

        `accepted` 在**请求被服务完**时才加，光靠它等于让空闲后的第一发
        整段跑在低频：实测 TTFB 从 0.66s 变成 1.17s。所以再瞄一眼服务层的
        `_pending`（刚 accept、请求还没读上来的连接），有 2 秒内的新连接就
        先升频，下一次 poll 读请求时已经是满频。
        没请求的预连接不该一直把我们钉在满频，所以只认 2 秒内的。
        """
        if not self.pm_on:
            return
        n = self.web.accepted
        if n != self.pm_n:
            self.pm_n = n
            self.pm_ts = now
            self._set_freq(self.freq_max)
            return
        for item in getattr(self.web, "_pending", None) or ():
            if time.ticks_diff(now, item[1]) < 2000:
                self._set_freq(self.freq_max)
                return
        if self.pm_cur == self.freq_max and \
                time.ticks_diff(now, self.pm_ts) >= self.pm_after:
            self._set_freq(self.pm_hz)

    # ---------------- 主循环 ----------------
    def boot(self):
        print("\n=== ESP32 Terminal Server ===")
        print("[cfg]", self.cfg["router"]["host"], "->", self.cfg["wifi"]["ssid"])
        if not self.cfg["wifi"]["ssid"]:
            print("[wifi] 未配置，直接进配置模式")
            self.net.start_ap()
        elif not self.net.connect(60):
            print("[wifi] 连接失败（等待 60 秒），开热点等配置")
            self.net.start_ap()
        else:
            print("[wifi] ok:", self.net.ip())

        self.setup_routes()
        self.web.start()
        self.ready_ms = time.ticks_diff(time.ticks_ms(), BOOT_MS)
        print("[web] ready in %d ms" % self.ready_ms)
        # 首轮取数交给 run() 的循环：先让 web 能立刻响应，
        # 否则页面首屏请求会撞在阻塞的 CGI 拉取上而超时。
        if self.ntp_serve:
            ntpsrv.start(123)   # 本机 NTP 服务（时间由 run() 里的同步任务负责）
        led_off()  # 启动灯灭，主循环接手心跳

    def run(self):
        self.boot()
        while True:
            now = time.ticks_ms()

            try:
                self.web.poll()
            except Exception as e:
                print("[web]", e)

            self.idle_power(now)   # 空闲降频：有人访问就回满频，长时间没人降频

            led_heartbeat()   # 非阻塞：到点闪一下，不影响请求处理

            # 本机 NTP 服务：非阻塞，每次循环捡几个请求
            for _ in range(3):
                try:
                    if not ntpsrv.serve():
                        break
                except Exception as e:
                    print("[ntpsrv]", e)
                    break

            # 这里**不再有任何**周期性取数：状态 / 客户端 / 天气 / 频道库
            # 全部改成「有人请求且缓存过期」时才去问路由器一次。
            # 路由器 CGI 本身要 1.1~1.2 秒才回，后台轮询既白占它 CPU，
            # 又会把单线程主循环整段堵住——这正是长时间运行后卡死的根因。

            # 频道库 / 终端列表到期补刷：请求侧只吐旧数据，补刷放在这里慢慢做，
            # 不占用任何一次 HTTP 请求的等待时间。
            if self.wx_force:
                self.wx_force = False
                self.poll_weather(20000)
            if self.channels_due:
                self.refresh_channels()
            if self.hist_due:
                self.refresh_weather_history()
            if self.clients_due:
                self.clients_due = False
                self.poll_clients()
            if self.svc_due:
                self.svc_due = False
                self.poll_services()
            # 页面现读：请求路径只置标记（在请求里换频会断掉当前 TCP 连接），
            # 升频与读取在这里做。读到的值由页面 2.5 秒后补拉时取走。
            if self.dht_probe_due:
                self.dht_probe_due = 0
                if self.dht_on:
                    self.sample_temp(True)
            # 温湿度：开机 3 秒后先读一次即时值（不落盘）；之后采样对齐时钟
            # 刻度，每 period_ms（默认 10 分钟）在 :00、:10 … 等采样槽到来时采
            # 一组并写一行 CSV（槽号 = unix 秒 // 周期秒）。同一槽只写一行，
            # 失败 30 秒后在本槽内重试，跨槽直接采下一组。页面现读走
            # h_temp(now=1)，不经过这里，也不改变采样槽。读一次阻塞约 90ms，
            # 放在主循环空档，不占 HTTP 请求时间。
            if self.dht_on and _clock_ok():
                self._dht_hourly_backfill_step()
            if self.dht_on and not self.dht_hfill:
                if self.dht_ts == 0:
                    if time.ticks_diff(now, BOOT_MS) >= 3000:
                        self.dht_ts = now
                        self.sample_temp(True)
                        if _clock_ok():
                            # 开机落在槽中间：这个槽算已处理，落盘等下一个槽
                            self.dht_slot = self._dht_slot_now()
                elif self.dht_slot == 0:
                    # 开机时时钟还没同步：校时后的第一刻对齐到当前槽
                    if _clock_ok():
                        self.dht_slot = self._dht_slot_now()
                        if self.dht_fail or not self.dht:
                            self.dht_try_ts = now
                            self.sample_temp(True)
                else:
                    slot = self._dht_slot_now()
                    if slot and slot != self.dht_slot:
                        if not self.dht_fail or \
                                time.ticks_diff(now, self.dht_try_ts) >= TEMP_RETRY_MS:
                            self.dht_try_ts = now
                            self.sample_temp()
                    elif self.dht_fail and \
                            time.ticks_diff(now, self.dht_try_ts) >= TEMP_RETRY_MS:
                        # 当前槽已对齐但首读失败（如开机读取失败）：只现读重试
                        self.dht_try_ts = now
                        self.sample_temp(True)
            # 日志缓冲落盘：每秒查一次，跨到下一个整点就把明细 / 整点 / 休眠
            # 一次写进 flash（见 _log_flush_tick 与 LOG_FLUSH_S）
            if time.ticks_diff(now, self.t_flush_chk) >= 1000:
                self.t_flush_chk = now
                self._log_flush_tick()
            # 定时补采：新闻按 news_tick_ms（默认 1 小时），地震按 quake_tick_ms
            # （默认 3 小时）。到点只置标记，取数在主循环里串行做，不依赖是否有人
            # 打开页面。地震同时置国内与全球；USGS 的 TTL 只有 30 分钟，仍按
            # 「有人请求且过期」的路径补，不跟随这个周期。
            news_tick = self.cfg["poll"].get("news_tick_ms", 3600000)
            quake_tick = self.cfg["poll"].get("quake_tick_ms", 10800000)
            news_hit = bool(news_tick) and (self.t_news == 0 or
                                            time.ticks_diff(now, self.t_news) >= news_tick)
            quake_hit = bool(quake_tick) and (self.t_quake == 0 or
                                              time.ticks_diff(now, self.t_quake) >= quake_tick)
            # 时钟判断放最后：多数轮次两个周期都没到，免得每轮都调 localtime
            if (news_hit or quake_hit) and _clock_ok():
                if news_hit:
                    self.t_news = now
                    self.news_due = True
                if quake_hit:
                    self.t_quake = now
                    self.quake_due = True
                    self.quakeg_due = True
            if self.news_due:
                self.refresh_news()
            if self.quake_due:
                self.refresh_quake()
            if self.quakeg_due:
                self.refresh_quake_global()
            if self.usgs_due:
                self.refresh_usgs()

            if time.ticks_diff(now, self.t_wifi) >= 30000:
                self.t_wifi = now
                if not self.net.is_up() and self.cfg["wifi"]["ssid"]:
                    print("[wifi] 掉线，重连")
                    if self.net.reconnect():
                        # 连上后必须关热点：AP 一直开着时 ip() 先返回 192.168.4.1，
                        # 页面与接口都报热点地址，看起来就是「WiFi 回来了却没联网」。
                        self.net.stop_ap()
                        print("[wifi] 已恢复:", self.net.ip())

            # 时间同步：开机先对一次，之后按 sync_ms 周期；失败 60 秒后重试
            if self.ntp_serve:
                ntp_ms = self.cfg["ntp"].get("sync_ms", 1800000)
            else:
                ntp_ms = 3600000        # 对外授时关闭：本机仍每小时校准一次
            if (self.ntp_sync_now or self.t_ntp == 0
                    or time.ticks_diff(now, self.t_ntp) >= ntp_ms):
                self.ntp_sync_now = 0
                self.t_ntp = now
                self.web.poll(1)
                r = None
                try:
                    r = self.sync_time()
                except Exception as e:
                    print("[ntp]", e)
                if not (r and r.get("ok")) and ntp_ms > 60000:
                    self.t_ntp = time.ticks_add(now, -(ntp_ms - 60000))

            # 农历年度表预热：等 NTP 把时间对上后做一次。命中 calendar.json
            # 只有几十毫秒；首次生成也不过一两百毫秒，且一年只发生一次。
            # 放在这里预热，首个 /api/calendar 请求就能直接读内存返回。
            if not self.cal_warm:
                y0 = local_ymd()[0]
                if y0:
                    self.cal_warm = True
                    try:
                        t_cal = time.ticks_ms()
                        c = cncal.ensure(y0)
                        print("[cncal] warm", y0,
                              "ms=", time.ticks_diff(time.ticks_ms(), t_cal),
                              "count=", (c or {}).get("count"))
                    except Exception as e:
                        print("[cncal] warm err", e)

            if self.reboot_at and time.ticks_diff(now, self.reboot_at) > 800:
                print("[sys] 配置已保存，重启")
                try:
                    self._flush_logs()      # 重启前把攒着的日志行落盘
                except Exception as e:
                    print("[flush]", e)
                time.sleep_ms(200)
                machine.reset()

            time.sleep_ms(30)


app = App()
app.run()
