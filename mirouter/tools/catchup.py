#!/usr/bin/env python3
"""回看地址（catchup-source）刷新工具。

外部 m3u（默认 epg.alect.eu.org）里的 catchup-source 与本机同一体系：
    http://itv.com.lv1.vcache.cn:9090/<token>/<hash>/zte/<chid>/${yyyy}…?playseek=…
其中 <token>/<hash> 是 CDN 鉴权段，会周期性变化；<chid> 与尾部参数不变。

匹配顺序（只认这两级，匹配不上的台一律不动）：
    1 组播 ip:port 完全一致
    2 台名归一化相同，且 chid 完全一致

用法（默认全部是只读预演）：
    python mirouter/tools/catchup.py fetch              # 下载外部 m3u 到工作目录
    python mirouter/tools/catchup.py plan               # 拉现网库并比对，输出差异
    python mirouter/tools/catchup.py apply              # 预演：生成新库，不上传
    python mirouter/tools/catchup.py apply --write      # 落盘：备份→三处写入→重新生成列表
    python mirouter/tools/catchup.py verify             # 校验六份列表与库一致
    python mirouter/tools/catchup.py sync --write       # 定时任务用：全流程，无差异则跳过写入

凭据：口令取 --password 或环境变量 MIROUTER_PASS；主机密钥取 --hostkey、
MIROUTER_HOSTKEY，或 --hostkey auto（现场取指纹，仅内网适用）。

退出码：0 成功（含无差异）；1 执行失败；2 取数失败。
"""

import argparse
import collections
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
from deploy import Transport  # noqa: E402

EPG_URL = "https://epg.alect.eu.org/channels-catchup.m3u"
LIB_MAIN = "/data/iptv/etc/channels.tsv"
LIB_ETC = "/etc/iptv/channels.tsv"
LIB_PERSIST = "/data/iptv/etc/channels.tsv.persist"
LIST_DIR = "/data/iptv/www/iptv"
# 路由器上由 iptv build 生成的列表；txt 与对外发布的另外几份由本机 publish 生成，不在此校验
LISTS = ["iptv.m3u", "iptv-r2h.m3u", "iptv-kodi.m3u",
         "iptv-iptvpro.m3u", "iptv-tvbox.m3u", "iptv-rtp.m3u"]
WORK = ROOT.parent / "dist" / "catchup"

CU_RE = re.compile(r":9090/([^/]+)/([^/]+)/zte/([^/]+)/(.*)$")
URL_RE = re.compile(r"/rtp/(\d+\.\d+\.\d+\.\d+:\d+)")


# ------------------------------------------------------------------ 基础

def log(msg):
    print(msg, flush=True)


def die(msg, code=1):
    print("ERROR " + msg, flush=True)
    sys.exit(code)


def parse_cu(url):
    m = CU_RE.search(url or "")
    if not m:
        return None
    return {"token": m.group(1), "hash": m.group(2), "chid": m.group(3), "tail": m.group(4)}


def norm_name(s):
    s = (s or "").replace(" ", "").replace("-", "").upper()
    s = re.sub(r"\((.*?)\)", "", s)
    for t in ("超高清", "高清", "标清", "4K", "HD", "8K"):
        s = s.replace(t, "")
    return s


def md5_bytes(b):
    return hashlib.md5(b).hexdigest()


# ------------------------------------------------------------------ 外部 m3u

def fetch(url, out, proxy=None, timeout=60):
    out.parent.mkdir(parents=True, exist_ok=True)
    handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {})
    opener = urllib.request.build_opener(handler)
    req = urllib.request.Request(url, headers={"User-Agent": "mi-router-catchup/1.0"})
    try:
        with opener.open(req, timeout=timeout) as r:
            data = r.read()
    except Exception as e:
        die("下载失败 %s: %s" % (url, e), 2)
    if not data.startswith(b"#EXTM3U"):
        die("下载内容不是 m3u（前 20 字节 %r）" % data[:20], 2)
    out.write_bytes(data)
    return data


def parse_m3u(path):
    items = []
    cur = None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line.startswith("#EXTINF"):
            cu = re.search(r'catchup-source="([^"]+)"', line)
            cur = {"name": line.rsplit(",", 1)[-1].strip(),
                   "cu": cu.group(1).strip() if cu else "", "addr": ""}
        elif line and not line.startswith("#") and cur is not None:
            m = URL_RE.search(line)
            if m:
                cur["addr"] = m.group(1)
                items.append(cur)
            cur = None
    return items


def index_remote(items):
    """地址 → 首选条目（优先带回看）；(归一化台名, chid) → 条目。"""
    by_addr = {}
    for it in items:
        a = it["addr"]
        if not a:
            continue
        old = by_addr.get(a)
        if old is None or (not old["cu"] and it["cu"]):
            by_addr[a] = it
    by_name = {}
    for it in items:
        p = parse_cu(it["cu"])
        if not p:
            continue
        by_name.setdefault((norm_name(it["name"]), p["chid"]), it)
    return by_addr, by_name


# ------------------------------------------------------------------ 频道库

def load_lib(path):
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    crlf = "\r\n" in text
    lines = text.replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [ln.split("\t") for ln in lines], crlf, md5_bytes(raw)


def render_lib(rows, crlf):
    text = "\n".join("\t".join(r) for r in rows) + "\n"
    if crlf:
        text = text.replace("\n", "\r\n")
    return text.encode("utf-8")


def build_plan(rows, by_addr, by_name):
    changes = []
    stats = collections.Counter()
    for r in rows:
        if len(r) < 13 or not r[12].strip():
            stats["本地无回看"] += 1
            continue
        addr = "%s:%s" % (r[2], r[3])
        local = parse_cu(r[12])
        if not local:
            stats["本地格式异常"] += 1
            continue
        hit = by_addr.get(addr)
        how = "地址"
        if not hit or not hit["cu"]:
            hit = by_name.get((norm_name(r[0]), local["chid"]))
            how = "台名"
        if not hit or not hit["cu"]:
            stats["外部无可用源"] += 1
            continue
        remote = parse_cu(hit["cu"])
        if not remote:
            stats["外部格式异常"] += 1
            continue
        if remote["chid"] != local["chid"]:
            stats["chid 冲突"] += 1
            continue
        if remote["token"] == local["token"] and remote["hash"] == local["hash"]:
            stats["已最新"] += 1
            continue
        stats["待更新"] += 1
        stats[how] += 1
        changes.append({
            "name": r[0], "addr": addr, "match": how,
            "old": r[12], "new": hit["cu"],
            "old_token": local["token"], "new_token": remote["token"],
        })
    return changes, stats


def apply_changes(rows, changes):
    new = [list(r) for r in rows]
    by_addr = {c["addr"]: c for c in changes}
    for r in new:
        if len(r) < 13:
            continue
        c = by_addr.get("%s:%s" % (r[2], r[3]))
        if c:
            r[12] = c["new"]
    return new


def assert_only_catchup(old_rows, new_rows):
    assert len(old_rows) == len(new_rows), "行数变化 %d → %d" % (len(old_rows), len(new_rows))
    bad = []
    for i, (a, b) in enumerate(zip(old_rows, new_rows), 1):
        if a == b:
            continue
        if len(a) != 13 or len(b) != 13:
            bad.append((i, "列数异常"))
        elif a[:12] != b[:12]:
            bad.append((i, "前 12 列被改: " + a[0]))
        elif a[12] == b[12]:
            bad.append((i, "第 13 列未变: " + a[0]))
    if bad:
        raise SystemExit("断言失败: %s" % bad[:5])


# ------------------------------------------------------------------ 传输

def resolve_hostkey(host, hostkey):
    if hostkey and hostkey != "auto":
        return hostkey
    if not hostkey:
        return None
    exe = shutil.which("ssh-keyscan")
    if not exe:
        return None
    try:
        scan = subprocess.run([exe, "-t", "rsa,ed25519", host],
                              capture_output=True, text=True, timeout=15)
        out = subprocess.run(["ssh-keygen", "-lf", "-"], input=scan.stdout,
                             capture_output=True, text=True, timeout=15)
        for line in out.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].startswith("SHA256:"):
                return parts[1]
    except Exception:
        return None
    return None


def connect(args):
    hostkey = resolve_hostkey(args.router, args.hostkey)
    if hostkey:
        log("主机密钥: " + hostkey)
    return Transport(args.router, args.user, args.password, args.port, hostkey)


def pull_lib(t, dest):
    pull_file(t, LIB_MAIN, dest)
    if not dest.exists():
        die("拉取频道库失败: %s" % LIB_MAIN, 2)


def pull_file(t, remote, dest):
    tgt = "%s@%s" % (t.user, t.host)
    if t.pscp:
        argv = [t.pscp, "-scp", "-batch", "-q", "-P", t.port] + t._auth() + \
               ["%s:%s" % (tgt, remote), str(dest)]
    else:
        argv = [t.scp, "-q", "-P", t.port, "-o", "BatchMode=yes",
                "%s:%s" % (tgt, remote), str(dest)]
    done = subprocess.run(argv, capture_output=True, text=True)
    return done.returncode == 0 and dest.exists()


def push_lib(t, local, stamp):
    t.run("mkdir -p /tmp/iptv")
    t.run("cp -p %s %s.bak.%s" % (LIB_MAIN, LIB_MAIN, stamp))
    t.put(local, "/tmp/channels.tsv.new")
    t.run("cp -f /tmp/channels.tsv.new %s" % LIB_ETC)
    t.run("cp -f /tmp/channels.tsv.new %s" % LIB_PERSIST)
    t.run("cp -f /tmp/channels.tsv.new %s" % LIB_MAIN)
    t.run("md5sum %s | cut -d' ' -f1 > /tmp/iptv/db.md5" % LIB_ETC)
    t.run("rm -f /tmp/iptv/build.stamp")
    out = t.run("md5sum %s %s %s | cut -d' ' -f1 | sort -u | wc -l" % (LIB_ETC, LIB_PERSIST, LIB_MAIN))
    if out.strip() != "1":
        die("三处 md5 不一致：%s" % out.strip())


def build_lists(t):
    return t.run("/data/iptv/iptv build 2>&1")


# ------------------------------------------------------------------ 校验

def verify_lists(t):
    """列表回看地址与库的一致性。

    直连型列表（iptv.m3u 等）用 CDN 完整地址，逐条比对；
    代理型列表（kodi / iptvpro / tvbox）改用 a=tvr&c=<chid>，只比对 chid 集合。
    """
    dest_lib = WORK / "channels.verify.tsv"
    pull_lib(t, dest_lib)
    rows, _, _ = load_lib(dest_lib)
    lib_direct = set()
    lib_chid = set()
    for r in rows:
        if len(r) >= 13 and r[12].strip():
            lib_direct.add(r[12].strip())
            p = parse_cu(r[12])
            if p:
                lib_chid.add(p["chid"])

    bad = []
    for name in LISTS:
        dest = WORK / ("verify-" + name)
        if not pull_file(t, "%s/%s" % (LIST_DIR, name), dest):
            bad.append((name, "取回失败"))
            continue
        direct = set()
        chids = set()
        for line in dest.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.startswith("#EXTINF"):
                continue
            m = re.search(r'catchup-source="([^"]+)"', line)
            if not m:
                continue
            u = m.group(1).strip()
            p = parse_cu(u)
            if p:
                direct.add(u)
                chids.add(p["chid"])
            else:
                mc = re.search(r"[?&]c=([A-Za-z0-9]+)", u)
                if mc:
                    chids.add(mc.group(1))
        if direct:
            missing, extra = lib_direct - direct, direct - lib_direct
            kind = "直连"
        elif chids:
            missing, extra = lib_chid - chids, chids - lib_chid
            kind = "chid"
        else:
            log("  %-16s 无回看条目，跳过" % name)
            continue
        if missing or extra:
            bad.append((name, "%s缺 %d、多 %d" % (kind, len(missing), len(extra))))
            for u in list(missing)[:1]:
                log("      缺: " + u[:96])
            for u in list(extra)[:1]:
                log("      多: " + u[:96])
        else:
            log("  %-16s %s回看 %d 条，与库一致" % (name, kind, len(direct or chids)))
    return bad


# ------------------------------------------------------------------ 子命令

def cmd_fetch(args):
    data = fetch(args.source, WORK / "remote.m3u", args.proxy, args.timeout)
    items = parse_m3u(WORK / "remote.m3u")
    with_cu = [i for i in items if i["cu"]]
    addr = len({i["addr"] for i in items if i["addr"]})
    log("已下载 %d 字节 → %s" % (len(data), WORK / "remote.m3u"))
    log("条目 %d，带回看 %d，不同地址 %d" % (len(items), len(with_cu), addr))
    return 0


def cmd_plan(args):
    if not (WORK / "remote.m3u").exists():
        cmd_fetch(args)
    items = parse_m3u(WORK / "remote.m3u")
    by_addr, by_name = index_remote(items)

    t = connect(args)
    cur = WORK / "channels.current.tsv"
    pull_lib(t, cur)
    rows, crlf, md5_cur = load_lib(cur)
    changes, stats = build_plan(rows, by_addr, by_name)

    log("现网库 %d 行（md5 %s）" % (len(rows), md5_cur))
    for k in ("待更新", "已最新", "外部无可用源", "chid 冲突", "本地无回看"):
        if stats.get(k):
            log("  %-10s %d" % (k, stats[k]))
    if stats.get("待更新"):
        log("  其中按地址匹配 %d，按台名+chid 匹配 %d" % (stats["地址"], stats["台名"]))

    plan = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "lib_md5": md5_cur,
            "stats": dict(stats), "changes": changes}
    (WORK / "plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")

    for c in changes[:args.show]:
        log("  %-14s %-20s %s → %s" % (c["name"], c["addr"], c["old_token"], c["new_token"]))
    if len(changes) > args.show:
        log("  … 其余 %d 条见 plan.json" % (len(changes) - args.show))
    return 0


def cmd_apply(args):
    plan_file = WORK / "plan.json"
    if not plan_file.exists() or args.refresh:
        rc = cmd_plan(args)
        if rc:
            return rc
    plan = json.loads(plan_file.read_text(encoding="utf-8"))
    changes = plan["changes"]
    if not changes:
        log("没有需要更新的台，跳过写入")
        return 0

    if not (WORK / "channels.current.tsv").exists():
        die("缺少 channels.current.tsv，先执行 plan")
    rows, crlf, md5_cur = load_lib(WORK / "channels.current.tsv")
    new_rows = apply_changes(rows, changes)
    assert_only_catchup(rows, new_rows)
    out = render_lib(new_rows, crlf)
    new_file = WORK / "channels.new.tsv"
    new_file.write_bytes(out)
    log("生成 %s：%d 行，改写 %d 行（md5 %s）" % (new_file, len(new_rows), len(changes), md5_bytes(out)))

    if not args.write:
        log("预演结束，未写入路由器。确认后加 --write。")
        return 0

    t = connect(args)
    stamp = time.strftime("%Y%m%d-%H%M")
    log("备份并写入三处 …")
    push_lib(t, new_file, stamp)
    log("已写入，备份 %s.bak.%s" % (LIB_MAIN, stamp))
    if not args.no_build:
        log("重新生成列表 …")
        out_txt = build_lists(t)
        if out_txt.strip():
            log(out_txt.strip()[-400:])
    bad = verify_lists(t)
    if bad:
        for name, why in bad:
            log("  ! %s %s" % (name, why))
        die("列表校验未通过", 1)
    log("完成：库与六份列表一致")
    return 0


def cmd_verify(args):
    t = connect(args)
    bad = verify_lists(t)
    if bad:
        for name, why in bad:
            log("  ! %s %s" % (name, why))
        return 1
    log("六份列表与库一致")
    return 0


def cmd_sync(args):
    t_fetch = cmd_fetch(args)
    if t_fetch:
        return t_fetch
    rc = cmd_plan(args)
    if rc:
        return rc
    plan = json.loads((WORK / "plan.json").read_text(encoding="utf-8"))
    if not plan["changes"]:
        log("无差异，跳过写入")
        return cmd_verify(args)
    return cmd_apply(args)


def main():
    ap = argparse.ArgumentParser(description="回看地址刷新（默认只读预演）")
    ap.add_argument("cmd", choices=["fetch", "plan", "apply", "verify", "sync"])
    ap.add_argument("--source", default=EPG_URL, help="外部 m3u 地址")
    ap.add_argument("--router", default="10.0.0.1")
    ap.add_argument("--user", default="root")
    ap.add_argument("--port", default=22, type=int)
    ap.add_argument("--password", default=os.environ.get("MIROUTER_PASS", ""))
    ap.add_argument("--hostkey", default=os.environ.get("MIROUTER_HOSTKEY", ""),
                    help="主机密钥指纹，或 auto（现场取）")
    ap.add_argument("--proxy", default=None, help="下载外部 m3u 用的代理，如 http://127.0.0.1:10808")
    ap.add_argument("--timeout", default=60, type=int)
    ap.add_argument("--show", default=6, type=int, help="差异列表打印条数")
    ap.add_argument("--write", action="store_true", help="apply/sync 时真正写入路由器")
    ap.add_argument("--no-build", action="store_true", help="写入后不重新生成列表")
    ap.add_argument("--refresh", action="store_true", help="apply 前重新比对")
    args = ap.parse_args()

    WORK.mkdir(parents=True, exist_ok=True)
    return {"fetch": cmd_fetch, "plan": cmd_plan, "apply": cmd_apply,
            "verify": cmd_verify, "sync": cmd_sync}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
