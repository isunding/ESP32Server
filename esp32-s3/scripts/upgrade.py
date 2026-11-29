#!/usr/bin/env python3
"""把同一份应用文件推到多块 S3 板。

用法：
    python esp32-s3/scripts/upgrade.py                # 升级默认列出的所有板
    python esp32-s3/scripts/upgrade.py 10.0.0.216     # 只升级指定地址
    python esp32-s3/scripts/upgrade.py --dry-run      # 只列清单，不联网
    python esp32-s3/scripts/upgrade.py --no-build     # 跳过页面构建

默认先跑 build.py 把 web/ 生成到 www/，再逐台调用 ota.py。
单台失败不影响其余目标，结束时汇总；有任一失败则返回非 0。
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import ota  # noqa: E402  同目录的 OTA 实现，复用其清单与推送流程

# 默认目标：地址与备注。新板走 DHCP，换租约后改这里或直接传地址。
BOARDS = (
    ("10.0.0.100", "现有台"),
    ("10.0.0.216", "新板"),
)


def alive(host, timeout=4):
    """返回 (是否在线, 空闲堆)。离线时堆为 None。"""
    try:
        url = "http://%s/api/health" % host
        with urllib.request.urlopen(url, timeout=timeout) as r:
            d = json.loads(r.read().decode())
        return d.get("ok") == 1, d.get("mem_free")
    except Exception:
        return False, None


def build_pages():
    script = os.path.join(HERE, "build.py")
    if not os.path.isfile(script):
        return True
    r = subprocess.run([sys.executable, script], capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stdout[-600:])
        print(r.stderr[-400:])
    return r.returncode == 0


def resolve(hosts):
    if not hosts:
        return list(BOARDS)
    known = dict(BOARDS)
    return [(h, known.get(h, "手动指定")) for h in hosts]


def main(argv=None):
    ap = argparse.ArgumentParser(description="批量升级 S3 板")
    ap.add_argument("hosts", nargs="*", help="目标地址，留空则用脚本内的默认列表")
    ap.add_argument("--dry-run", action="store_true", help="只列清单")
    ap.add_argument("--no-build", action="store_true", help="不先构建页面")
    ap.add_argument("--only", nargs="+", metavar="REL", help="只传指定文件")
    args = ap.parse_args(argv)

    if args.dry_run:
        return ota.main(["--dry-run"] + (["--only"] + args.only if args.only else []))

    if not args.no_build:
        print("[升级] 构建页面")
        if not build_pages():
            print("[升级] 页面构建失败，已中止")
            return 1

    results = []
    for host, label in resolve(args.hosts):
        online, mem = alive(host)
        if not online:
            print("[升级] %s (%s) 不可达，跳过" % (host, label))
            results.append((host, label, "离线", None))
            continue
        print("[升级] %s (%s) 在线，空闲堆 %.1f MB" % (host, label, (mem or 0) / 1048576.0))
        cmd = ["--host", host]
        if args.only:
            cmd += ["--only"] + args.only
        t0 = time.time()
        try:
            rc = ota.main(cmd)
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else 1
        except Exception as e:
            print("[升级] %s 异常: %s" % (host, e))
            rc = 1
        results.append((host, label, "成功" if rc == 0 else "失败", time.time() - t0))

    print("\n[升级] 汇总")
    failed = 0
    for host, label, state, cost in results:
        tail = "%.1fs" % cost if cost else "—"
        print("  %-14s %-8s %-6s %s" % (host, label, state, tail))
        if state != "成功":
            failed += 1
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
