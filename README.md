# ESP32 Terminal Server

基于 ESP32 + MicroPython 的无头终端服务器。运行单线程 HTTP 服务，向局域网提供页面与 API，
数据来自路由器上的 CGI 接口。

[English](README.en.md) · 简体中文

![MicroPython](https://img.shields.io/badge/MicroPython-v1.26.1%20%2F%20v1.29.0-2b2728?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/ESP32-D0WD--V3%20%7C%20S3-e7352c)
![License](https://img.shields.io/badge/license-MIT-green)
![Release](https://img.shields.io/github/v/release/isunding/ESP32Server)

支持两种硬件，代码按板级目录组织：

| 目录 | 板型 | CPU | Flash / RAM | 差异 |
|---|---|---|---|---|
| `esp32/` | ESP32-D0WD-V3 | 160 MHz | 4MB / 520KB | 基线版本，GPIO2 单色指示灯 |
| `esp32-s3/` | ESP32-S3 N16R8 | 240 MHz | 16MB / 8MB PSRAM | Python 堆在 PSRAM、原生 USB 串口、WS2812 指示灯、空闲降频 |

两版页面与 API 基本一致，差异限于 LED 驱动、WiFi 省电、内存布局与频率管理；
新闻、地震、温湿度三个页面及 `/api/news`、`/api/quake`、`/api/dht`、`/api/led`、
`/api/oil`、`/api/almanac` 仅 S3 版提供。

---

## 功能

| 页面 | 路径 | 内容 |
|---|---|---|
| 首页 | `/` | 设备状态、今日农历、室内温湿度（最近一组）、天气实况、功能入口 |
| 天气 | `/weather.html` | 实况、24 小时、7 天预报、空气质量、气象预警、生活指数 |
| 温湿度 | `/dht.html` | 板载 AHT20 + BMP280：每 10 分钟在整点刻度（:00 / :10 …）采一组（温度 / 湿度 / 气压），整点批量落盘到 CSV，整点那一组另记入 `dhthourly.csv` 长期留存，打开页面或点刷新时现读一次即时值；曲线温度走左轴、湿度走右轴、气压走右轴外侧的次坐标轴；范围可选今日 / 7 天 / 本月 / 历史月份 / 今年，明细画双轴曲线，月与年画每日最高最低范围带与日均线；区间统计为横向范围条（温度 / 湿度 / 气压各一条，数值写在白条内贴着范围段、记录时间在轨道下方、▼ 与上方气泡为平均值），明细视图的整点数据按天分组、点日期展开该天每小时 :00 的值，月与年视图的每日表点日期下钻到该日小时；右上「导出」可下载当前范围明细、全部明细、日汇总或整点存档的 CSV；数值按 18–26 °C / 40–60 % 着色；明细保留 1 年（仅 S3） |
| 行情 | `/market.html` | 三大指数、汇率、自选股（存于板上）、安徽油价（按天缓存）（油价仅 S3） |
| 电台 | `/radio.html` | 67 个电台 / 9 个分类，支持搜索与折叠 |
| 新闻 | `/news.html` | 单列卡片、时间与重要度置于标题行、正文完整显示、标签置于卡片下方、重要度与主题筛选、`【】` 标题加粗、股票标签点选加入 / 移出自选、每小时定时补采（仅 S3） |
| 地震 | `/quake.html` | 国内 / 全球 / USGS 三路切换、近 7 天柱状图与 M3 / M4 / M5 分档统计、震级块 + 位置 + 深度 + 经纬度的卡片、按震级筛选与配色（仅 S3） |
| 本机 | `/info.html` | 固件、板型、CPU、芯片温度、内部 RAM 分块、MAC、堆、Flash、休眠记录（近 7 天按天折叠的甘特图与区间明细） |
| NTP | `/ntp.html` | 万年历（农历 / 干支 / 宜忌 / 节气，按天缓存）、板载 NTP 服务端状态、上游同步（可选列表配置：主用 / 备选顺序可调，按顺序逐项尝试并记录尝试链，预设含局域网 GPS 终端与公共 NTP，也可自定义地址）、对外 NTP 校时开关（关闭后不对外授时，板子仍每小时自我校准）、时区设置 |
| IPTV | `/iptv.html` | 频道库浏览与网页播放 |
| 升级 | `/ota.html` | 上传升级包、显示版本与剩余空间、重启生效（仅 S3） |

页面共用 `web/theme.css` 与 `web/ui.js`，跟随系统深浅色，也可在顶栏手动切换（选择存于浏览器）；构建后为单文件形式，CSS/JS 内联并生成 gzip 预压缩版本。顶栏统一显示设备 IP、状态点与指示灯心跳开关（仅 S3）。新闻与地震页滚过一屏后右下角出现回到顶部按钮。

---

## 硬件与依赖

| 项 | ESP32 版（`esp32/`） | S3 版（`esp32-s3/`） |
|---|---|---|
| 主控 | ESP32-D0WD-V3，4MB flash | ESP32-S3 N16R8，16MB flash + 8MB Octal PSRAM |
| 固件 | MicroPython v1.26.1 `ESP32_GENERIC` | MicroPython v1.29.0 `ESP32_GENERIC_S3-SPIRAM_OCT` |
| 烧写偏移 | `0x1000` | `0x0` |
| 串口 | CH9102 / CP2102（USB 转串口） | 原生 USB-Serial/JTAG |
| 指示灯 | GPIO2 单色 | GPIO48 WS2812，低亮度心跳，可在顶栏开关 |
| 外设 | 无 | AHT20 温湿度 + BMP280 气压（I2C0，SDA 接 GPIO4、SCL 接 GPIO5，可选） |

无需 SD 卡或外设。S3 版 Python 堆位于 PSRAM，内部 SRAM 供 WiFi 与 lwIP 使用。
数据源为运行 CGI 的路由器，见 [docs/CONFIG.md](docs/CONFIG.md)。

---

## 架构

```mermaid
flowchart LR
    subgraph Browser["浏览器"]
        UI["静态页面<br/>内联 CSS/JS"]
    end

    subgraph ESP32["ESP32 · MicroPython"]
        HTTP["httpsrv.py<br/>单线程 select 轮询"]
        APP["main.py<br/>路由 / 缓存 / 状态"]
        RAP["rap.py<br/>CGI 客户端"]
        FS[("Flash<br/>www/ + *.json")]
        NTP["ntpsrv.py<br/>UDP 123"]
    end

    subgraph Router["路由器"]
        CGI["CGI<br/>天气 / 频道 / 状态"]
    end

    UI -- "HTTP 1.0<br/>Connection: close" --> HTTP
    HTTP -- "静态文件 / 路由" --> APP
    APP -- "缓存过期时拉取" --> RAP
    RAP -- "HTTP + chunked" --> CGI
    APP -- "流式写入" --> FS
    HTTP -- "1KB 分块" --> UI
    NTP -. "上游同步" .-> CGI
```

启动流程、请求生命周期、构建流水线见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

---

## 快速开始

[Releases](https://github.com/isunding/ESP32Server/releases) 提供 `source.zip`（完整源码）与
`deploy.zip`（板端部署文件：运行模块、`www/` 与配置模板）。

### 1. 烧写固件

```bash
# 进下载模式：按住 BOOT → 点一下 EN/RST → 松开 BOOT

# ESP32 / ESP32-D0WD-V3
esptool.py --chip esp32  --port COM3 erase_flash
esptool.py --chip esp32  --port COM3 --baud 460800 write_flash -z 0x1000 \
  ESP32_GENERIC-20250911-v1.26.1.bin

# ESP32-S3 N16R8
esptool.py --chip esp32s3 --port COM3 erase_flash
esptool.py --chip esp32s3 --port COM3 --baud 460800 write_flash -z 0x0 \
  ESP32_GENERIC_S3-SPIRAM_OCT-20260824-v1.29.0.bin
```

ESP32 版须保留 `0xF000` 处的射频校准数据，见 [docs/DEPLOY.md](docs/DEPLOY.md)。

### 2. 配置

```bash
cp esp32/config.example.json esp32/config.json          # 或 esp32-s3/config.example.json
# 编辑 wifi.ssid / wifi.password / router.host
```

`config.json` 已被 `.gitignore` 排除。字段说明见 [docs/CONFIG.md](docs/CONFIG.md)。

### 3. 部署

```bash
pip install mpremote
export ESP32_PORT=COM3            # 串口
export ESP32_HOST=192.168.1.50    # 设备 IP

python esp32-s3/scripts/build.py                       # 构建页面
python esp32-s3/scripts/flash.py esp32-s3/main.py esp32-s3/www/index.html ...
```

`flash.py` 完成上传后复位设备、捕获启动日志并请求 `/api/health` 自检。
文件数量较多时使用 `scripts/up_batch.py` 分批上传。
`scripts/mpy.py` 可将核心模块预编译为 `.mpy`。

两个板级目录的脚本用法相同。完整步骤见 [docs/DEPLOY.md](docs/DEPLOY.md)。

---

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | IP、RSSI、运行时长、剩余堆、路由器可达性、板载指示灯状态（`led_on` / `led_hw`） |
| GET | `/api/home` | 健康状态、服务状态、今日历法 |
| GET | `/api/info` | 固件、板型、CPU 频率、芯片温度、复位原因、内部 RAM 分块、MAC、堆、Flash、文件清单 |
| GET | `/api/weather` | 天气聚合数据（实况 / 24 小时 / 7 天 / 空气 / 预警 / 指数）；`?force=1` 清除两级缓存后重取 |
| GET | `/api/weatherhist` | 过去 7 天历史（首次请求返回 `pending`，由主循环后台取回后再提供） |
| GET | `/api/dht` | 温湿度与气压：`rows` 每行为 `unix 秒,本地时间,温度,湿度[,气压]`（气压列可能缺），`now` 为内存里的最近一次读数（`t` / `h` / `p` / `ts`），`days` 为每日汇总（日均 / 最低 / 最高 / 样本数，含气压 `pa` / `pmin` / `pmax`）。`?range=last` 只回最近 1 行（首页卡片）、`?range=today` 当天明细、`?range=month&m=YYYYMM` 指定月份汇总、`?range=year` 今年汇总、`?range=hours&d=YYYYMMDD` 该日每小时整点行（`hours`，每项 `hh` / `mm` / `t` / `h` / `p`；明细还在时从明细取，超过保留期从 `dhthourly.csv` 取）；无参数为近 7 天明细；`?now=1` 现读一次传感器（只更新 `now`，5 秒内不重复）。响应附带 `months`（有数据的月份）（仅 S3） |
| GET | `/api/dht/export` | 导出 CSV（`Content-Disposition: attachment`）：`?what=detail&range=today\|7d\|month&m=YYYYMM\|year\|all` 按日期合并明细日文件，`?what=daily` 为 `dhtdaily.csv`，`?what=hourly` 为 `dhthourly.csv`（仅 S3） |
| GET | `/api/channels` | 频道库 |
| GET | `/api/services` | rtp2httpd / udpxy 运行状态 |
| GET | `/api/calendar` | 农历、节气、节日 |
| GET | `/api/quote` | 指数与汇率，10 分钟 TTL，`?force=1` 强制刷新 |
| GET | `/api/oil` | 安徽油价（92 / 95 / 98 / 0 号柴油等），24 小时 TTL，`?force=1` 强制刷新（仅 S3） |
| GET | `/api/almanac` | 当日万年历（农历、干支、宜忌、生肖、冲煞），24 小时 TTL（仅 S3） |
| GET | `/api/watch` | 自选股行情（`?a=codes` 只返回代码清单，不查行情；无行情的条目返回占位行） |
| POST | `/api/watch` | `{"op":"add"/"del","code":"sh600519"}`，上限 20 支 |
| GET | `/api/ntp` | NTP 状态、上游、时区、对外授时开关（`serve`）；`POST` 的 `action` 取 `sync`（立即同步）/ `srv`（对外授时开关，`value=on\|off`，落盘持久）/ `upstream` / `interval` / `tz` |
| POST | `/api/ntp` | `sync` / `srv` / `upstream` / `interval` / `tz` |
| GET | `/api/config` | 读取配置（密码打码） |
| POST | `/api/config` | 保存配置并重启 |
| POST | `/api/led` | `{"on":0/1}`，板载指示灯心跳开关，写入 `led.on` 并立即生效（仅 S3） |
| GET | `/api/news` | 新闻电报（近 7 天，本地 CSV）；`?limit=<条数>` 与 `?before=<ctime>` 分段向前取，`?force=1` 触发上游刷新；每小时定时补采并翻页追平（仅 S3） |
| GET | `/api/ota` | 升级状态：版本（`ver`）、待重启标记（`pending`）、最近 5 次记录（`hist`）、上次写入、文件数、可用空间（仅 S3） |
| PUT | `/api/ota` | `?path=<相对路径>&crc=<crc32>`，上传单个文件；流式写入 `.new`，长度与 CRC 都对上才顶替（仅 S3） |
| PUT | `/api/ota/pack` | 上传升级包（`MRP2` 格式），边收边解，逐项校验（仅 S3） |
| POST | `/api/ota` | `?a=done&ver=<版本>` 记录版本并重启；`?a=reboot` 仅重启（仅 S3） |
| GET | `/api/quake` | 地震列表（近 7 天，本地 CSV）；`?a=global` 全球震情，`?a=usgs` USGS M2.5+ 近 24 小时，`?force=1` 清路由器缓存并触发刷新；响应附带 `stat`（近 7 天逐日次数与 M3 / M4 / M5 / M6 累计）（仅 S3） |
| GET | `/api/sleep` | 休眠区间（近 7 天，本地 CSV `sleep-YYYYMMDD.csv`）；`?limit=<段数>` 与 `?before=<结束时间戳>` 向前翻页，`sum` 给出近 7 天段数与总秒数（仅 S3） |

---

## 目录结构

```
.
├── esp32/                 ESP32-D0WD-V3 版（基线）
│   ├── boot.py            上电：连接 WiFi / 启动配网热点
│   ├── main.py            路由、缓存、状态、API
│   ├── httpsrv.py         单线程非阻塞 HTTP 服务
│   ├── rap.py             路由器 CGI 客户端
│   ├── netmgr.py          WiFi 管理
│   ├── ntpsrv.py          板载 NTP 服务端（UDP 123）
│   ├── ntpsync.py         NTP 客户端
│   ├── cncal.py           农历 / 节气 / 节日
│   ├── config.example.json 配置模板
│   ├── web/               页面源码
│   ├── www/               构建产物（部署此目录）
│   └── scripts/           构建、上传、刷机、预编译
├── esp32-s3/              ESP32-S3 N16R8 版（目录结构与 esp32/ 相同，另有新闻、地震页面与 env.py 环境传感器驱动）
├── mirouter/              路由器端组件（数据 CGI、IPTV、页面注入、二进制）
│   ├── cgi/               shell CGI，部署到 /data/iptv/www/cgi-bin/
│   ├── iptv/              启停脚本、播放列表生成器、控制台页面
│   ├── inject/            原厂管理页的入口注入片段
│   ├── bin/               udpxy、rtp2httpd
│   └── tools/             部署、列表发布与回看地址刷新脚本
└── docs/
    ├── ARCHITECTURE.md  ARCHITECTURE.en.md
    ├── CONFIG.md        CONFIG.en.md
    ├── DEPLOY.md        DEPLOY.en.md
    └── CATCHUP.md       回看地址更新与定时任务
```

`www/` 由 `web/` 经 `scripts/build.py` 生成；页面修改应在 `web/` 下进行。
路由器端组件的部署方式与运行约束见 [mirouter/README.md](mirouter/README.md)。

---

## 设计约束

| 约束 | 取值 | 说明 |
|---|---|---|
| 每请求 GC | `gc.collect()` | 避免临时对象累积导致堆不足 |
| listen backlog | 3 | TCP PCB 在握手时分配，池约 10 个 |
| 连接关闭方式 | 服务端等待客户端先关 | MicroPython 无 `SO_LINGER`，主动关闭会进入 TIME_WAIT 60 秒 |
| select 超时 | 30ms | 零超时会让 lwIP 任务得不到调度 |
| 单次分配上限 | 8KB | GC 不压缩内存，大块分配易失败 |
| 落盘方式 | 写 `.tmp` 后 rename | 避免并发读取到不完整文件 |
| 空闲降频下限 | 80 MHz | WiFi APB 与 Octal PSRAM 时序的下限 |
| 满频基准 | 配置项 `power.max_mhz` | `esp_pm` 时钟配置不随软复位恢复 |
| 指示灯心跳 | 主循环 ticks 判断，不 sleep | 不额外唤醒 CPU，空闲降频不受影响 |
| 页面外部图标 | 仅内联所需 SVG | 天气页预警图标按灾害类型内联，未覆盖类型显示等级文字徽章；页面不引用外部图标资源 |

---

## 已知限制

- 单线程：慢请求会阻塞后续请求；联网取数以请求触发为主，仅在缓存过期后于主循环补刷，
  新闻另有每小时定时补采（仅 S3）
- WiFi 密码以明文存于 flash
- 不支持 HTTPS
- 电台直链由第三方提供
- IPTV 音视频由浏览器直连，不经过 ESP32
- `.mpy` 与解释器版本绑定（当前 `.mpy v6.3`），升级固件后需重新编译
- OTA 只覆盖应用文件（`.py` 与 `www/`），不含固件镜像；升级接口无鉴权，仅限局域网使用

---

## 脚本

日常升级的操作步骤（exe、升级包、网页上传）见 [memory.md](memory.md)。

| 脚本 | 用途 |
|---|---|
| `scripts/build.py` | 页面构建：内联 CSS/JS、生成 gzip（单页：`build.py weather`） |
| `scripts/up_batch.py` | 分批上传到设备，每批 4 个文件 |
| `scripts/flash.py` | 上传 + 复位设备、捕获启动日志、请求 `/api/health` 自检 |
| `scripts/mpy.py` | 模块预编译为 `.mpy`（`--revert` 回退 .py） |
| `scripts/ota.py` | 无线升级：按 HTTP 逐个推送 `.py` 与 `www/`，或用 `--pack` 生成升级包（仅 S3） |
| `scripts/pack_ota.py` | 生成升级包到 `ota/`，提交后由 `.githooks/post-commit` 自动调用（仅 S3） |
| `scripts/ota_menu.py` | 菜单式升级工具，`ota/OTA升级.exe` 由它打包，双击即可推送（仅 S3） |
| `scripts/gen_calendar_data.py` | 重建农历年度数据表 |

两个板级目录各有一份，用法相同（`ota*` 与 `pack_ota.py` 仅 S3 版提供）。串口与设备地址通过环境变量指定：

```bash
export ESP32_PORT=COM3
export ESP32_HOST=192.168.1.50
```

---

## License

MIT
