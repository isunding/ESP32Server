# 架构与流程

[English](ARCHITECTURE.en.md) · 简体中文

系统运行于单线程，可用 TCP PCB 约 10 个。ESP32 版堆约 70KB（内部 SRAM）；
S3 版 Python 堆位于 8MB PSRAM，内部 SRAM 供 WiFi 与 lwIP 使用。

`esp32/` 与 `esp32-s3/` 是同一套代码的两个板级副本，模块划分与流程完全一致，
差异集中在 `boot.py`（WiFi 省电）、`main.py`（LED 驱动、频率管理）与内存布局。

---

## 一、组件

| 模块 | 职责 |
|---|---|
| `boot.py` | 上电初始化：连接 WiFi、等待 DHCP |
| `main.py` | 路由、缓存、状态机、全部 `/api/*` |
| `httpsrv.py` | 单线程非阻塞 HTTP 服务；静态文件分块发送，上传走流式请求体 |
| `rap.py` | 路由器 CGI 客户端（chunked 解码、流式落盘、TTL 缓存） |
| `netmgr.py` | WiFi 管理（STA / AP 切换、断线重连） |
| `ntpsrv.py` | 板载 NTP 服务端（UDP 123） |
| `ntpsync.py` | NTP 客户端，同步后写入 RTC |
| `cncal.py` | 农历 / 节气 / 节日，本地查表 |
| `env.py` | 环境传感器驱动：AHT20 温湿度 + BMP280 气压，共用一条 I2C 总线（仅 S3） |

设备不直接访问公网，所有外部数据由路由器上的 shell CGI 转发。路由器端组件在
`mirouter/`：13 个 CGI（天气、行情、油价、万年历、频道、系统状态、新闻、地震）、
udpxy 与 rtp2httpd、原厂管理页的入口注入，清单与部署方式见
[mirouter/README.md](../mirouter/README.md)。设备经 uhttpd 的 8088 端口直连，
不经过 nginx。

---

## 二、启动流程

```mermaid
sequenceDiagram
    participant R as 复位
    participant B as boot.py
    participant M as main.py
    participant W as WiFi
    participant H as httpsrv

    R->>B: 上电
    B->>B: gc.collect()
    B->>W: WLAN.active(True)
    B->>B: 读取 config.json
    alt 已配置 ssid
        B->>W: connect(ssid, password)
        B->>W: 轮询 isconnected()，上限 15s
    end
    B->>M: 执行 main.py
    M->>M: 导入模块、载入配置、App()
    M->>M: boot()
    alt WiFi 未配置或连接失败
        M->>W: start_ap()
    end
    M->>H: setup_routes() + start()
    H->>H: socket / bind(0.0.0.0:80) / listen(3)
    M->>M: 输出 [web] ready in N ms
    M->>M: ntpsrv.start(123)
    M->>M: led_off()
    M->>M: run() 进入主循环
```

WiFi 初始化置于 `boot.py`：驱动需申请约 12KB 静态缓冲区，
模块导入后堆空间碎片化会影响初始化。

### 主循环

```
loop:
    web.poll()                     HTTP 处理
    idle_power(now)                空闲降频：有请求回满频，久无访问降频（仅 S3）
    led_heartbeat()                LED 心跳（非阻塞）
    ntpsrv.serve() × 3             板载 NTP 服务端
    wx_force → poll_weather()      手动刷新天气，20 秒读超时
    channels_due → refresh_channels()
    hist_due → refresh_weather_history()
    clients_due → poll_clients()
    svc_due → poll_services()
    news_tick → news_due           每小时置补刷标记（仅 S3）
    news_due → refresh_news()      逐页向前追平（仅 S3）
    quake_due / quakeg_due / usgs_due → refresh_*（仅 S3）
    每 30s 检查 WiFi 状态
    NTP 同步（到点触发，内部调用 web.poll(1) 让出）
    农历年度表预热（到点触发一次）
    配置保存后 800ms 重启（reboot_at 到点 → machine.reset()）
    sleep_ms(30)
```

补刷标记由请求侧在发现缓存过期时置位，主循环下一轮消费。除新闻的每小时定时补采外，
主循环不主动取数；数据只在请求到达且缓存过期时拉取。

### 空闲降频

空闲时段降低 CPU 频率以减少功耗与芯片发热。

- 连续 `power.idle_after_s` 秒没有请求 → `machine.freq(idle_mhz)`（默认 80MHz）
- 连接被 `accept` 时恢复 `max_mhz`。判断依据为 `httpsrv.accepted` 计数
  与 `httpsrv._pending` 中 2 秒内的 accept 时间戳
- 切频后在 PSRAM 上执行分配校验；不支持改频时关闭该功能并记录日志
- 80MHz 是下限：WiFi 需要 80MHz 的 APB 时钟，Octal PSRAM 时序也按它配置
- 满频写死在配置里（`power.max_mhz`），不读 `machine.freq()`：时钟配置不随软复位恢复


---

## 三、请求生命周期

`httpsrv.poll()` 每 30ms 执行一次，仅处理已就绪的连接。

```mermaid
sequenceDiagram
    participant C as 浏览器
    participant L as listen socket
    participant P as _pending
    participant S as _serve
    participant D as _draining

    C->>L: SYN
    Note over L: lwIP 在握手完成时分配 PCB
    L-->>C: SYN-ACK
    C->>L: ACK

    Note over L: 下一轮 poll()
    L->>P: accept()，最多 4 条
    Note over P: 上限 3 条，超出移入 _draining

    Note over P: select([listen] + pending + draining, 0.03)
    P->>S: 就绪连接交由 _serve()
    S->>S: _read_head() 读取至 \r\n\r\n
    S->>S: 解析 method / path / query / headers / body
    S->>S: 路由匹配
    S-->>C: 响应头 + 1KB 分块 body
    S->>D: done=True，转入 _draining
    Note over D: 服务端不主动关闭
    C->>D: FIN
    D->>D: recv() 返回空，关闭连接
```

### 连接管理规则

**listen backlog = 3**

TCP PCB 在三次握手完成时分配。backlog 过大时，未发送请求的预连接会占满约 10 个 PCB，
导致真实请求被重置。设为 3 后，多余 SYN 由客户端重传。

**服务端不主动关闭连接**

MicroPython 无 `SO_LINGER`，主动 `close()` 会使 PCB 停留在 TIME_WAIT 60 秒。
响应发送完成后连接转入 `_draining`，等待客户端关闭；被动关闭不进入 TIME_WAIT，PCB 可立即复用。
超时 8 秒或积压超过 10 条时强制关闭。

**select 超时 = 30ms**

零超时轮询会导致 lwIP 任务得不到调度，出现丢包。

### 每请求回收

`_serve()` 结束时执行 `gc.collect()`（约 3ms）。请求产生的临时对象需及时回收，
否则空闲堆下降将导致 `accept()` 与内存分配失败。

### 重入保护

请求处理中若需等待路由器 CGI，`rap` 会回调 `poll()` 让出。`_in_poll` 计数限制重入深度为 2。
处理连接前需将其从 `_pending` 移出，避免内层 `poll()` 提前关闭连接导致外层发送失败。

### 流式请求体

普通路由把 `Content-Length` 指定长度的请求体读成 `bytes` 再交给处理函数，适用于 JSON。
升级接口的单个文件最大 289KB、整包 1.2MB，攒进堆里必然 `MemoryError`，因此这类路由用
`route_stream()` 注册，`req.body` 恒为空，处理函数改为从 `req.stream` 逐块读取：

| 项 | 普通路由 | 流式路由 |
|---|---|---|
| 请求体 | `req.body` 一次性读入 | `req.stream.read(n)` 按需取，任意时刻只有一块 recv 缓冲 |
| 超时 | 接受的 1.0 秒 | 处理期间放宽到 20 秒，避免慢速上传被误判为预连接 |
| 未读完的剩余 | 无 | 响应发出前 `drain()` 丢弃，否则客户端会收到 RST |

处理函数自行负责「短读」判定：`read()` 返回空即表示对端提前断开，已写入的临时文件应删除。

---

## 四、数据采集与缓存

```mermaid
flowchart TD
    A["/api/weather"] --> B{内存 TTL 未过期}
    B -- 是 --> C{文件存在}
    C -- 是 --> D["流式发送文件"]
    C -- 否 --> E["丢弃缓存并重拉"]
    B -- 否 --> E
    E --> F["rap.download_cached()"]
    F --> G["HTTP GET 路由器 CGI"]
    G --> H["按 chunk 解码"]
    H --> I["写入 weather.json.tmp<br/>常驻内存 1KB"]
    I --> J["rename → weather.json<br/>先尝试覆盖，失败再删旧"]
    J --> D
```

大响应（天气约 30KB、频道库约 29KB）不整包读入内存，改为边接收边写文件。
单次分配超过 8KB 的路径均需流式处理：GC 不压缩内存，大块连续分配容易失败。

缓存判定以文件状态为准，命中前执行 `stat`。落盘采用「写临时文件 → rename」，
避免并发读取到不完整内容。

天气手动刷新分两步：`/api/weather?force=1` 清除路由器 CGI 缓存与板端内存缓存，
立即返回 `refreshing`；取数由主循环以 20 秒读超时完成，页面在数据时间戳变化后
重新渲染。取数不占用 HTTP 请求的等待时间。

新闻补采按页进行：`/cgi-bin/news?a=list` 取最新一页，随后以本页最早一条的
时间作为 `last_time` 逐页向前，直到覆盖上次采集时刻或达到 `news_pages`。
每页解析后按 `id` 去重追加到当天 CSV，内存占用与页数无关。重启后从近几天
的 CSV 恢复采集进度。

温湿度明细、整点存档与休眠记录属于高频追加的日志类文件：行先记入内存缓冲，每到整点
（以及导出、重启前）按文件一次 `open` 追加多行。littlefs 每追加一次都会提交元数据并
擦写元数据块，逐行追加会让擦写集中在同一组块上；改为整点批量写入后擦写次数约为原来的
三分之一。断电或非正常复位最多丢失最近一小时尚未落盘的日志行；接口读取时会把缓冲里的
行一并计入，页面看到的读数与落盘后的内容一致。

页面读取时按「最新」开窗：日文件按时间升序追加，跨天读取时把较早的一天拼在前面，
每读完一个文件裁到上限，因此接口返回的始终是最近的一段，而不是最旧的一段。
读取从文件尾部按 4KB 分块 `seek` 前进，只解析需要的行；一天几百行时全量遍历要两秒以上，
会卡住单线程主循环。`?limit=` 指定本次条数（默认上限 120），`?before=<ctime>` 取该时刻
之前的一段，页面据此分段加载（距底部不足 240px 自动取下一段，首屏未铺满也补取）。
下拉刷新与 5 分钟定时只读板上缓存，`?force=1` 才触发取数。

空闲降频的区间也落盘：回到满频时把这一段追加到 `sleep-YYYYMMDD.csv`，列为
「去重键, 结束时间, 开始时间, 时长秒, 降频后 MHz」。内存里的 `pm.log` 只保留本次开机的
24 段，重启即失效，所以页面上的历史与近 7 天合计改读日文件；`/api/sleep` 复用同一套
尾部读取与 `?before=` 翻页逻辑。

油价与万年历走同一套代理模式：路由器 CGI 持有上游凭据并缓存 24 小时，板端只缓存解析后的
精简结构（油价保留价格与波动、万年历只留页面字段），两者都只驻内存，重启后由路由器
缓存命中而不重复回源。

页面顶部的近 7 天统计由 `_csv_stats()` 在板端聚合：按事件时间归组而不是按文件日期（上游一次返回的 30 条可能横跨好几天，按文件算会全堆在抓取当天），时间取第 3 列前 10 位，落在 7 天窗口外的行不计；震级取第 2 列，返回逐日条数与 M3 / M4 / M5 / M6 四档累计，页面按相邻相减得到互斥区间，M3 以下不计入柱高。统计随列表响应一起返回，页面不必再发一次请求。

USGS 是纯文本 CSV 源（`time,latitude,longitude,depth,mag,…,id,…,place`），解析后转成与其它地震源一致的 7 列并按天落盘，页面只需切换数据源前缀；上游时间为 UTC，落盘前按 `ntp.tz_min`（分钟）换算成本地时间。

日文件按本地日期命名，取数与清理前都要先校验系统年份：断电重启后、NTP 同步
完成前 `localtime` 停在 2000 年，此时落盘会写入错误日期的文件，清理逻辑还会
按错误的保留集合删掉真实历史。时钟不可信时取数直接返回，保留待办标记等下一轮。

---

## 五、构建流水线

页面源码与部署产物分离：修改 `web/`，构建输出 `www/`，部署 `www/`。

```mermaid
flowchart LR
    A["web/*.html<br/>theme.css<br/>ui.js"] --> B["scripts/build.py"]
    B --> C["www/*.html<br/>CSS/JS 内联"]
    B --> D["www/*.html.gz"]
    C --> E["up_batch.py"]
    D --> E
    E --> F["板上 /www/"]
    F --> G["httpsrv.serve_file()<br/>优先发送 .gz"]
```

`serve_file()` 检测同名 `.gz` 文件，客户端支持 gzip 时直接发送压缩版本。

---

## 六、部署流程

```mermaid
flowchart TD
    A["修改代码或页面"] --> B{页面改动}
    B -- 是 --> C["scripts/build.py"]
    B -- 否 --> D
    C --> D{核心模块改动}
    D -- 是 --> E["scripts/mpy.py 重编 .mpy"]
    D -- 否 --> F
    E --> F["scripts/up_batch.py 分批上传"]
    F --> G["scripts/flash.py --no-upload 复位并自检"]
    G --> H["浏览器验证"]
```

`mpremote` 单次传输超过约 8 个文件会超时，`up_batch.py` 每批上传 4 个文件。
`mpremote` 连接会中断运行中的程序，传输完成后需复位。

---

## 七、资源预算

| 项 | ESP32 版 | S3 版 |
|---|---|---|
| 就绪后空闲堆 | 60~70KB | 约 8MB（堆在 PSRAM） |
| 内部 RAM 最大连续块 | 20~30KB | 约 128KB；低于 16KB 时连接可建立但无数据返回 |
| 单次大内存分配上限 | 8KB | 8KB（GC 不压缩，规则不变） |
| TCP PCB 池 | 约 10 个 | 约 10 个 |
| select 超时 | 30ms | 30ms |
| 每请求 GC 耗时 | 约 3ms | 约 0.2ms |
| 大响应常驻内存 | 1KB | 1KB |
| 复位到服务就绪 | 8~12s | 0.04~0.1s（`ready_ms` 会上报） |

诊断顺序：`gc.mem_free()` → 内部 RAM 分块（S3）→ `select` / `accept` 错误 → 业务逻辑。

---

## 八、扩展

### 新增 API

1. 在 `main.py` 添加 `def h_xxx(self, req):`，返回 `httpsrv.json_resp(...)`
2. 在 `setup_routes()` 注册 `w.route("GET", "/api/xxx", self.h_xxx)`
3. 耗时超过 1 秒的操作需配合 TTL 缓存

### 新增页面

1. 基于 `web/weather.html` 创建，保留 `<link rel="stylesheet" href="/theme.css">`
   与 `<script src="/ui.js"></script>`（`build.py` 依此内联）
2. `scripts/build.py` 自动构建 `web/` 下全部 HTML
3. `setup_routes()` 添加 `w.serve_file("/xxx.html", "www/xxx.html")`
4. `web/ui.js` 的 `PAGES` 数组添加页签
5. `web/index.html` 的 `TILES` 添加入口

### 新增路由器 CGI

1. 在 `mirouter/cgi/` 下新增 shell 脚本：LF 换行、缓存写 `/tmp`、单飞用 `mkdir` 原子锁、
   上游签名用 `openssl dgst`（路由器无 `sha1sum`）
2. `python mirouter/tools/deploy.py cgi` 上传；凭据由部署参数注入，不写入仓库
3. `main.py` 添加取数路径常量（`P_XXX`）、`refresh_xxx()` 与到期标记，主循环消费该标记
4. `mirouter/README.md` 的 CGI 表与 `README.md` 的 API 表补充条目

### 新增配置项

1. 在 `main.py` 的 `DEFAULT_CFG` 中添加默认值
2. 在 `config.example.json` 中添加同名键
3. 在 `docs/CONFIG.md` 中补充说明
