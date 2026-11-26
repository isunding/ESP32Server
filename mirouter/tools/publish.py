#!/usr/bin/env python3
"""IPTV 播放列表：一键校验 / 发布。

用法（默认只校验，不上传）：
    python mirouter/tools/publish.py                        # 取线上六份 + 路由器现网列表，逐条比对
    python mirouter/tools/publish.py --base D:/old          # 用本地基线目录，不联网取线上
    python mirouter/tools/publish.py --upload --key <私钥>   # 校验通过后发布（默认 sc.isunding.com:255）

校验内容：
    1 结构断言：三份 m3u 条目数一致、三份 txt 条目数一致、m3u 与 txt 一致、
      地址端口与协议对应正确、catchup 只出现在 iptv.m3u、重复地址/重名不超出基线
    2 与线上逐条比对：按地址配对，分出「新增源 / 移除源 / 改名 / 换组 / 换源」五类，
      并给出每个分组的条目数变化
    3 结论：断言通过才 PASS；有结构性变化时提示逐条确认，仅名称变化时可直接发布

退出码：0 通过；1 断言失败；2 取数失败。
"""

import argparse
import collections
import datetime
import pathlib
import sys
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import publish_lists as pl  # noqa: E402

SITE = "sc.isunding.com"
PORT = 255
USER = "root"
FILES = ["iptv.m3u", "IPTV.txt", "new.m3u", "new.txt", "itv.m3u", "itv.txt"]

# 每份文件的地址前缀约束
EXPECT = {
    "iptv.m3u": "http://%s:5140/rtp/" % pl.ROUTER,
    "IPTV.txt": "http://%s:5140/rtp/" % pl.ROUTER,
    "new.m3u": "http://%s:12123/rtp/" % pl.ROUTER,
    "new.txt": "http://%s:12123/rtp/" % pl.ROUTER,
    "itv.m3u": "rtp://",
    "itv.txt": "rtp://",
}


class Ent:
    __slots__ = ("group", "name", "url")

    def __init__(self, group, name, url):
        self.group, self.name, self.url = group, name, url


def fetch_site(url, timeout=25):
    """站点在公网：先按环境代理取，失败再直连。"""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.read().decode("utf-8")
    except Exception:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=timeout) as r:
            return r.read().decode("utf-8")


def parse_m3u(text):
    lines = [l for l in text.splitlines() if l.strip()]
    out = []
    for i in range(len(lines) - 1):
        if not lines[i].startswith("#EXTINF"):
            continue
        url = lines[i + 1]
        if not url.startswith(("http://", "rtp://")):
            continue
        attrs, name = pl.split_extinf(lines[i])
        out.append(Ent(dict(attrs).get("group-title", ""), name, url))
    return out


def parse_txt(text):
    group, out = "", []
    for l in text.splitlines():
        if not l.strip():
            continue
        if l.endswith(",#genre#"):
            group = l[: -len(",#genre#")]
            continue
        name, url = l.rsplit(",", 1)
        out.append(Ent(group, name, url))
    return out


def parse(name, text):
    return parse_m3u(text) if name.endswith(".m3u") else parse_txt(text)


def index(entries):
    """地址 -> 条目；同地址重复时保留第一条。"""
    d = {}
    for e in entries:
        d.setdefault(e.url, e)
    return d


def counts(entries):
    return collections.Counter(e.group for e in entries)


def dup_stat(entries):
    cu = collections.Counter(e.url for e in entries)
    cn = collections.Counter((e.group, e.name) for e in entries)
    return (sum(v - 1 for v in cu.values() if v > 1),
            sum(v - 1 for v in cn.values() if v > 1))


def compare(old, new):
    """按地址配对，返回各类差异。"""
    om, nm = index(old), index(new)
    added = [nm[u] for u in nm if u not in om]
    removed = [om[u] for u in om if u not in nm]
    renamed, regrouped = [], []
    for u in nm:
        if u not in om:
            continue
        o, n = om[u], nm[u]
        if o.name != n.name:
            renamed.append((o, n))
        if o.group != n.group:
            regrouped.append((o, n))
    okey = {(e.group, e.name): e for e in old}
    swapped = []
    for e in new:
        k = (e.group, e.name)
        if k in okey and okey[k].url != e.url and e.url not in om:
            swapped.append((okey[k], e))
    return dict(added=added, removed=removed, renamed=renamed,
                regrouped=regrouped, swapped=swapped)


def assertions(files, base):
    """结构断言；base 为基线文本字典，用于容忍既有重复。"""
    bad, warn = [], []
    ent = {n: parse(n, files[n]) for n in FILES}

    m3u_n = [len(ent[n]) for n in ("iptv.m3u", "new.m3u", "itv.m3u")]
    txt_n = [len(ent[n]) for n in ("IPTV.txt", "new.txt", "itv.txt")]
    if len(set(m3u_n)) != 1:
        bad.append("三份 m3u 条目数不一致：%s" % dict(zip(("iptv.m3u", "new.m3u", "itv.m3u"), m3u_n)))
    if len(set(txt_n)) != 1:
        bad.append("三份 txt 条目数不一致：%s" % dict(zip(("IPTV.txt", "new.txt", "itv.txt"), txt_n)))
    if len(set(m3u_n)) == 1 and len(set(txt_n)) == 1 and m3u_n[0] != txt_n[0]:
        bad.append("m3u 与 txt 条目数不一致：%d vs %d" % (m3u_n[0], txt_n[0]))

    for name in FILES:
        pref = EXPECT[name]
        wrong = [e for e in ent[name] if not e.url.startswith(pref)]
        if wrong:
            bad.append("%s 有 %d 条地址前缀不是 %s，例：%s"
                       % (name, len(wrong), pref, wrong[0].url))
        if name != "iptv.m3u" and "catchup" in files[name]:
            bad.append("%s 不应包含 catchup 字段" % name)

        du_u, du_n = dup_stat(ent[name])
        bu_u, bu_n = dup_stat(parse(name, base[name])) if name in base else (0, 0)
        if du_u > bu_u:
            urls = collections.Counter(e.url for e in ent[name])
            ex = [u for u, v in urls.items() if v > 1][0]
            bad.append("%s 重复地址 %d 条，基线 %d 条（新增重复，例：%s）" % (name, du_u, bu_u, ex))
        elif du_u:
            warn.append("%s 有 %d 条重复地址，与基线一致" % (name, du_u))
        if du_n > bu_n:
            c = collections.Counter((e.group, e.name) for e in ent[name])
            k = [x for x, v in c.items() if v > 1][0]
            bad.append("%s 同组同名重复 %d 处，基线 %d 处（例：%s / %s）"
                       % (name, du_n, bu_n, k[0], k[1]))
        elif du_n:
            warn.append("%s 有 %d 处同组同名，与基线一致" % (name, du_n))
    return bad, warn


def report_diff(files, base_dir, show):
    print("与基线逐条比对：")
    total = dict(added=0, removed=0, renamed=0, regrouped=0, swapped=0)
    missing = 0
    for name in FILES:
        p = base_dir / name
        if not p.is_file() or not p.stat().st_size:
            print("  %-9s 基线缺失，跳过" % name)
            missing += 1
            continue
        old_text = p.read_text(encoding="utf-8")
        if old_text == files[name]:
            print("  %-9s 无变化" % name)
            continue
        old, new = parse(name, old_text), parse(name, files[name])
        d = compare(old, new)
        for k in total:
            total[k] += len(d[k])
        co, cn = counts(old), counts(new)
        moved = ["%s %d→%d" % (g, co.get(g, 0), cn.get(g, 0))
                 for g in sorted(set(co) | set(cn)) if co.get(g, 0) != cn.get(g, 0)]
        print("  %-9s 条目 %d→%d  新增 %d 移除 %d 改名 %d 换组 %d 换源 %d"
              % (name, len(old), len(new), len(d["added"]), len(d["removed"]),
                 len(d["renamed"]), len(d["regrouped"]), len(d["swapped"])))
        if moved:
            print("      分组计数变化：" + "，".join(moved))
        for e in d["added"][:show]:
            print("      新增 %s / %s  %s" % (e.group, e.name, e.url))
        for e in d["removed"][:show]:
            print("      移除 %s / %s  %s" % (e.group, e.name, e.url))
        for o, n in d["renamed"][:show]:
            print("      改名 %s：%s → %s" % (o.group, o.name, n.name))
        for o, n in d["regrouped"][:show]:
            print("      换组 %s：%s → %s" % (n.name, o.group, n.group))
        for o, n in d["swapped"][:show]:
            print("      换源 %s：%s → %s" % (n.name, o.url, n.url))
    total["missing"] = missing
    return total


def main():
    ap = argparse.ArgumentParser(description="IPTV 播放列表校验与发布（默认只校验）")
    ap.add_argument("--router", default=pl.ROUTER, help="路由器地址，默认 10.0.0.1")
    ap.add_argument("--out", default="dist/publish", help="生成目录")
    ap.add_argument("--base", metavar="DIR", help="基线目录；默认从站点下载线上六份")
    ap.add_argument("--site", default=SITE, help="站点主机，默认 sc.isunding.com")
    ap.add_argument("--show", type=int, default=4, help="每类差异打印条数，默认 4")
    ap.add_argument("--upload", action="store_true", help="校验通过后发布")
    ap.add_argument("--user", default=USER)
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--key", help="站点私钥路径，发布时必填")
    args = ap.parse_args()

    try:
        m3u = pl.fetch("http://%s/iptv/iptv-r2h.m3u" % args.router)
        txt = pl.fetch("http://%s/iptv/iptv.txt" % args.router)
    except Exception as exc:
        print("取路由器列表失败：%s" % exc)
        return 2
    files = pl.build(m3u, txt, args.router)

    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    print("生成六份：")
    for name in FILES:
        text = files[name]
        (out / name).write_text(text, encoding="utf-8", newline="\n")
        print("  %-9s %6d 字节  %s" % (name, len(text.encode("utf-8")), pl.md5(text)))

    if args.base:
        base_dir = pathlib.Path(args.base)
    else:
        base_dir = out / ".base"
        base_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.date.today().strftime("%Y%m%d")
        print("拉取线上基线（%s）：" % args.site)
        for name in FILES:
            p = base_dir / name
            # 每次都重新取，避免上一轮留下的旧基线把差异掩盖掉
            try:
                text = fetch_site("https://%s/%s?v=%s" % (args.site, name, stamp))
                p.write_text(text, encoding="utf-8", newline="\n")
            except Exception as exc:
                cached = p.is_file() and p.stat().st_size > 0
                print("  %-9s 取不到（%s）%s" % (name, type(exc).__name__,
                                               "，改用上次缓存" if cached else ""))

    base = {}
    for name in FILES:
        p = base_dir / name
        if p.is_file() and p.stat().st_size:
            base[name] = p.read_text(encoding="utf-8")

    bad, warn = assertions(files, base)
    print("结构断言：%s" % ("全部通过" if not bad else "%d 项失败" % len(bad)))
    for b in bad:
        print("  ✗ " + b)
    for w in warn:
        print("  ! " + w)

    total = report_diff(files, base_dir, args.show)
    if total["missing"]:
        print("（%d 份基线缺失，差异不完整）" % total["missing"])
    structural = total["added"] + total["removed"] + total["swapped"] + total["regrouped"]

    print("结论：", end="")
    if bad:
        print("FAIL —— 结构断言未通过，不要发布")
    elif structural:
        print("有结构性变化（新增 %d / 移除 %d / 换源 %d / 换组 %d），逐条确认后再发布"
              % (total["added"], total["removed"], total["swapped"], total["regrouped"]))
    elif total["renamed"]:
        print("仅名称变化 %d 条，可发布" % total["renamed"])
    else:
        print("与线上一致，无需发布")

    if not args.upload:
        print("（本次仅校验，未上传。确认无误后加 --upload --key <私钥> 发布）")
        return 1 if bad else 0
    if bad:
        print("校验未通过，已拒绝上传")
        return 1

    changed = [n for n in FILES if base.get(n) != files[n]]
    if not changed and not total["missing"]:
        print("与线上逐字节一致，跳过上传")
        return 0
    if not args.key:
        print("发布需要 --key <私钥>")
        return 2

    print("上传到 %s:%d …" % (args.site, args.port))
    pl.do_upload(files, out, args.key, args.user, args.site, args.port)

    print("线上复核：")
    for name in FILES:
        try:
            online = fetch_site("https://%s/%s" % (args.site, name))
        except Exception as exc:
            print("  %-9s 取回失败：%s" % (name, exc))
            return 1
        if online != files[name]:
            print("  %-9s 不一致" % name)
            return 1
        print("  %-9s 一致" % name)
    print("发布完成。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
