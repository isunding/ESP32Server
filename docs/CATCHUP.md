# 回看地址更新

频道库第 13 列保存每台的回看地址模板（`catchup-source`）。模板中的 `<token>/<hash>` 是
CDN 鉴权段，由上游周期性更换；`<chid>` 与尾部参数（`${yyyy}…?playseek=…`）保持不变。
本工具从外部 m3u 取出当前有效的鉴权段，写回频道库并重新生成列表。

## 数据来源

默认来源 `https://epg.alect.eu.org/channels-catchup.m3u`，每次约 240 条、其中 100 余条带
`catchup-source`。来源可用 `--source` 替换，要求格式相同：

```
http://itv.com.lv1.vcache.cn:9090/<token>/<hash>/zte/<chid>/${yyyy}${MM}${dd}/${HH}${mm}.m3u8?playseek=…
```

## 更新范围

只写频道库第 13 列。名称、分组、组播地址、端口、kbps、画质、备用源、tvg-id、行序均不改动。

配对采用两级规则，顺序固定：

| 顺序 | 匹配依据 | 说明 |
|---|---|---|
| 1 | 组播 `ip:port` 完全一致 | 覆盖大多数频道 |
| 2 | 台名归一化相同且 `chid` 完全一致 | 外部把该台放在另一个组播地址时使用 |

台名归一化指去掉空格、连字符、括号内容，以及「超高清 / 高清 / 标清 / 4K / HD / 8K」后缀。
两级都匹配不上、或 `chid` 不一致的频道保持原值。本地本来没有回看源的频道不参与。

写入前脚本会断言：行数不变、第 13 列以外的列不变、改动的行第 13 列确实变化。
任一断言失败即中止，不写路由器。

## 工具

`mirouter/tools/catchup.py`，工作目录 `dist/catchup/`（不入库）。

| 子命令 | 作用 | 是否写入路由器 |
|---|---|---|
| `fetch` | 下载外部 m3u 到工作目录 | 否 |
| `plan` | 拉取现网频道库并比对，差异写入 `plan.json` | 否 |
| `apply` | 生成新库并做断言检查 | 否（预演） |
| `apply --write` | 备份 → 三处写入 → 重新生成列表 → 校验 | 是 |
| `verify` | 核对六份列表与库的回看地址 | 否 |
| `sync` | `fetch` + `plan` +（有差异时）`apply --write` + `verify` | 仅在有差异时 |

`sync` 在无差异时直接进入校验，不写任何文件。

## 前置条件

- Python 3.8 及以上；命令行需有 `plink` / `pscp`（PuTTY）或 `ssh` / `scp`
- 路由器 root 口令，通过环境变量 `MIROUTER_PASS` 传入
- 主机密钥：`--hostkey SHA256:…` 显式指定，或 `--hostkey auto` 现场读取当前指纹
- 访问外部站点需要代理时，用 `--proxy http://127.0.0.1:10808`

口令不写入仓库与脚本。仓库内所有文件保持占位符。

## 手动执行

```bash
# 1 下载外部 m3u（需要代理时加 --proxy）
python mirouter/tools/catchup.py fetch --proxy http://127.0.0.1:10808

# 2 比对，查看待更新台数与明细（前 6 条，其余见 dist/catchup/plan.json）
MIROUTER_PASS=… python mirouter/tools/catchup.py plan --hostkey auto

# 3 预演：生成新库并断言，不写路由器
MIROUTER_PASS=… python mirouter/tools/catchup.py apply --hostkey auto

# 4 落盘：备份、三处写入、重新生成列表、校验六份列表
MIROUTER_PASS=… python mirouter/tools/catchup.py apply --write --hostkey auto

# 5 单独校验
MIROUTER_PASS=… python mirouter/tools/catchup.py verify --hostkey auto
```

`apply` 读取 `plan.json`；需要重新比对时加 `--refresh`。`--no-build` 可在只改库、
暂不重新生成列表时使用。

写入顺序为 `/etc/iptv/channels.tsv`（现网）、`/data/iptv/etc/channels.tsv.persist`（重启优先）、
`/data/iptv/etc/channels.tsv`（种子），随后刷新 `/tmp/iptv/db.md5`、删除 `/tmp/iptv/build.stamp`
并执行 `/data/iptv/iptv build`。三处 md5 必须一致，否则中止。

## 定时任务

本工具在局域网内的 PC 或 NAS 上执行；路由器未安装 Python，不提供路由器本地运行方案。
执行账号需要能访问路由器 22 端口与外部站点。

### Windows 计划任务

```bat
schtasks /Create /TN "IPTV 回看地址刷新" /SC DAILY /ST 04:30 /F ^
  /TR "\"C:\Python311\python.exe\" \"E:\Programs\Mi-Router\mirouter\tools\catchup.py\" sync --write --hostkey auto --proxy http://127.0.0.1:10808"
```

口令放在执行账号的用户环境变量里，计划任务继承该变量：

```bat
setx MIROUTER_PASS "路由器口令"
```

该命令把口令写入当前用户的环境变量（注册表），不进入仓库与任务命令行。
修改后需要重新登录或重启任务计划服务才能生效。

### 执行频率

外部 m3u 每日常规更新，鉴权段约数天更换一次。建议每天执行一次；来源不稳定时可减为每 6 小时，
脚本在无差异时只做只读比对，不产生写入。

### 注意事项

- `--hostkey auto` 每次现场读取指纹，适用于内网；跨网段或不可信网络应固定为具体指纹，
  路由器重建密钥后计划任务会失败，需要人工确认新指纹再更新参数。
- `sync --write` 只在检出差异时写入，并自动生成 `channels.tsv.bak.<时间>` 备份。
- 失败时会保留 `dist/catchup/plan.json` 与已下载的 `remote.m3u`，便于复查。

## 退出码

| 值 | 含义 |
|---|---|
| 0 | 成功，包含「无差异」 |
| 1 | 执行失败（断言、远程命令、校验未通过） |
| 2 | 取数失败（外部 m3u 下载、频道库拉取） |

## 回滚

写入前的备份在路由器 `/data/iptv/etc/channels.tsv.bak.<YYYYmmdd-HHMM>`。恢复时把备份覆盖回三处并重新生成：

```sh
cp -f /data/iptv/etc/channels.tsv.bak.20261127-2001 /etc/iptv/channels.tsv
cp -f /data/iptv/etc/channels.tsv.bak.20261127-2001 /data/iptv/etc/channels.tsv.persist
cp -f /data/iptv/etc/channels.tsv.bak.20261127-2001 /data/iptv/etc/channels.tsv
md5sum /etc/iptv/channels.tsv | cut -d' ' -f1 > /tmp/iptv/db.md5
rm -f /tmp/iptv/build.stamp
/data/iptv/iptv build
```

## 与对外发布的关系

本工具只更新路由器与路由器上的列表。对外站点 `sc.isunding.com` 的六份文件由
`mirouter/tools/publish.py` 生成并上传：

```bash
python mirouter/tools/publish.py                       # 只校验
python mirouter/tools/publish.py --upload --key <私钥>  # 校验通过后上传
```

`publish.py` 的逐条比对按播放地址进行，回看地址变化不在它的差异分类里，但上传前会做逐字节比较，
只要回看地址变了就会进入上传流程。是否同步到对外站点，按需单独执行。
