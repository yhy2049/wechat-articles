#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一条命令跑完整个同步：拉列表 → 找新增 → 抓取 → 校验 → 看板 → 提交 → 推送

    python3 _skill/scripts/sync.py                  # 常规同步（只抓新增）
    python3 _skill/scripts/sync.py --dry-run        # 只报告，不抓不推
    python3 _skill/scripts/sync.py --no-push        # 做到本地提交为止
    python3 _skill/scripts/sync.py --refetch-all    # 全量重抓（改过排版引擎时才用）
    python3 _skill/scripts/sync.py --verify-only    # 只跑校验，不联网

设计原则：把「判断」和「校验」写进脚本，人只读最后那几行结论。
"""
import argparse
import json
import os
import re
import hashlib
import subprocess
import sys
import time

ARCH = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPTS = os.path.join(ARCH, "_skill", "scripts")
PY = sys.executable
ARTICLES = os.path.expanduser("~/Library/Caches/wxmp/articles.json")

YEAR_DIRS = ["2022", "2023", "2024", "2025", "2026"]
LINK_RE = re.compile(r"https://mp\.weixin\.qq\.com/s/[A-Za-z0-9_-]+")
PUNCT = "。！？；：，、」』）…—!?;:,.)】》”’"
LABEL = re.compile(r"^[\u4e00-\u9fffA-Za-z0-9（）()/\s]{1,10}[:：|]")


ENGINE = os.path.join(SCRIPTS, "wxmp-fetch.py")
ENGINE_HASH = os.path.join(ARCH, "_skill", ".engine-hash")


def engine_changed():
    """排版引擎改过没有？改过才值得全量重抓，否则只抓新增。"""
    h = hashlib.sha1(open(ENGINE, "rb").read()).hexdigest()
    old = open(ENGINE_HASH).read().strip() if os.path.exists(ENGINE_HASH) else ""
    return h, old != h


def stamp_engine(h):
    with open(ENGINE_HASH, "w") as f:
        f.write(h)


# ---------- 基础工具 ----------

def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def archive_index():
    """URL → 文件路径（本地存档）"""
    idx = {}
    for y in YEAR_DIRS:
        d = os.path.join(ARCH, y)
        if not os.path.isdir(d):
            continue
        for f in os.listdir(d):
            if not f.endswith(".md"):
                continue
            p = os.path.join(d, f)
            with open(p, encoding="utf-8", errors="ignore") as fh:
                m = LINK_RE.search(fh.read())
            if m:
                idx.setdefault(m.group(0), []).append(p)
    return idx


def plain_text(md):
    """去掉图片、链接地址，只留文字"""
    md = re.sub(r"\[!\[\]\([^)]*\)\]\([^)]*\)", "", md)
    md = re.sub(r"!\[\]\([^)]*\)", "", md)
    md = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", md)
    md = re.sub(r"\\\n", "", md)
    return re.sub(r"\s+", "", md)


def git_head_text(rel):
    r = run(["git", "-C", os.path.dirname(ARCH) if False else vault_root(), "show", f"HEAD:{rel}"])
    return r.stdout if r.returncode == 0 else ""


def vault_root():
    r = run(["git", "-C", ARCH, "rev-parse", "--show-toplevel"])
    return r.stdout.strip() or ARCH


def step(name):
    print(f"\n▶ {name}", flush=True)


# ---------- 各步骤 ----------

def do_list():
    """拉后台列表。子进程输出太吵，只报结果条数。"""
    r = run([PY, os.path.join(SCRIPTS, "wxmp-list.py")])
    if r.returncode != 0:
        err = (r.stderr.strip().splitlines() or ["(无输出)"])[-1]
        print("  ❌ 拉列表失败：" + err[:160])
        return False
    try:
        n = len(load_list())
    except Exception:
        n = 0
    print(f"  已拉取 {n} 条")
    return n > 0


def load_list():
    with open(ARTICLES, encoding="utf-8") as f:
        return json.load(f)


def diff(list_arts, idx):
    new, reposted = [], []
    seen = set()
    for a in list_arts:
        u = a.get("link", "")
        if not u or "tempkey" in u or u in seen:
            continue
        seen.add(u)
        if u in idx:
            continue
        # 已知转载：归档里没有属预期，不报错
        new.append({"url": u, "title": a.get("title", ""), "date": a.get("date", "")})
    return new


def do_fetch(urls, batch=5, force=False):
    ok = bad = skipped = 0
    for i in range(0, len(urls), batch):
        chunk = urls[i:i + batch]
        cmd = [PY, os.path.join(SCRIPTS, "wxmp-fetch.py")] + (["--force"] if force else []) + chunk
        r = run(cmd)
        ok += r.stdout.count("✅")
        bad += r.stdout.count("❌")
        skipped += r.stdout.count("⏭")
        for line in r.stdout.splitlines():
            if line.startswith(("❌", "⏭")):
                print("  " + line.strip())
    return ok, bad, skipped


def verify(idx, changed=None):
    """校验：正文不缩水、配图不减、断句不失控"""
    root = vault_root()
    drop, img_loss = [], []
    files = [p for ps in idx.values() for p in ps]
    for p in files:
        rel = os.path.relpath(p, root)
        old = git_head_text(rel)
        if not old:
            continue
        with open(p, encoding="utf-8", errors="ignore") as f:
            cur = f.read()
        a, b = len(plain_text(cur)), len(plain_text(old))
        if b > 300 and a < b * 0.8:
            drop.append((b, a, rel))
        ci, oi = cur.count("![]("), old.count("![](")
        if oi >= 2 and ci < oi:
            img_loss.append((oi, ci, rel))
    return drop, img_loss


def count_broken_lines(idx):
    n = 0
    for ps in idx.values():
        for p in ps:
            with open(p, encoding="utf-8", errors="ignore") as f:
                ls = f.read().split("\n")
            for i in range(len(ls) - 1):
                a, b = ls[i].strip(), ls[i + 1].strip()
                if not a or not b:
                    continue
                if a.startswith(("!", "#", ">", "|", "-")) or b.startswith(("!", "#", ">", "|", "-")):
                    continue
                if a[-1] not in PUNCT and re.match(r"[\u4e00-\u9fff]", b[0]):
                    # 以下都是公众号里合法的主动换行，不是排版误断，跳过
                    if a.endswith("\\"):       # 行尾反斜杠 = 原文手动换行，不是误断
                        continue
                    if a.endswith("**"):        # 整行加粗的小标题/标签
                        continue
                    if len(a) < 20:             # 短行：片单字段、署名、诗句
                        continue
                    if LABEL.match(a) or LABEL.match(b):  # 字段行（导演：… / 类型：…）
                        continue
                    n += 1
    return n


def do_dashboard():
    r = run([PY, os.path.join(SCRIPTS, "update-data.py")])
    print("  " + ("看板已刷新" if r.returncode == 0 else "看板刷新失败"))


def do_commit_push(note):
    root = vault_root()
    rel = os.path.relpath(ARCH, root)
    run(["git", "-C", root, "add", "-A", rel])
    st = run(["git", "-C", root, "status", "--porcelain", "--", rel]).stdout.strip()
    if not st:
        print("  无改动，跳过提交")
        return False
    run(["git", "-C", root, "-c", "user.name=Hermes", "-c", "user.email=hermes@local",
         "commit", "-q", "-m", note])
    print("  已本地提交")
    return True


def do_push(note):
    r = run(["bash", os.path.join(SCRIPTS, "push-archive.sh"), note])
    ok = r.returncode == 0
    last = [l for l in r.stdout.strip().splitlines() if l.strip()][-1:]
    print("  " + (last[0] if last else r.stderr[-200:]))
    return ok


# ---------- 主流程 ----------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--refetch-all", action="store_true")
    ap.add_argument("--verify-only", action="store_true")
    ap.add_argument("--no-list", action="store_true", help="用缓存的列表，不重新登录拉取")
    a = ap.parse_args()
    t0 = time.time()

    idx = archive_index()
    print(f"存档 {sum(len(v) for v in idx.values())} 篇（{len(idx)} 个唯一链接）")
    eh, changed_engine = engine_changed()
    if changed_engine:
        print("  ⚠ 排版引擎有改动：历史文章可能还是旧排版，需要时跑 --refetch-all")

    if a.verify_only:
        step("校验")
        drop, imgs = verify(idx)
        print(f"  正文缩水 {len(drop)} 篇 / 配图减少 {len(imgs)} 篇 / 疑似误断行 {count_broken_lines(idx)} 处")
        for b, c, p in drop[:8]:
            print(f"    缩水 {b}→{c}  {p}")
        return 0

    step("拉后台列表")
    if a.no_list:
        print("  --no-list：用缓存列表")
    elif not do_list():
        return 1
    arts = load_list()
    print(f"  后台 {len(arts)} 条")

    todo = diff(arts, idx)
    print(f"  未归档 {len(todo)} 篇")
    for t in todo:
        print(f"    {t['date']}  {t['title'][:40]}")

    if a.refetch_all:
        urls = [x["url"] for x in todo] + sorted(idx.keys())
    else:
        urls = [x["url"] for x in todo]

    if a.dry_run:
        print("\n（dry-run，未抓取未推送）")
        return 0

    fetched = 0
    if urls:
        step(f"抓取 {len(urls)} 篇")
        fetched, bad, skipped = do_fetch(urls, force=a.refetch_all)
        print(f"  成功 {fetched} / 失败 {bad} / 跳过转载 {skipped}")

    step("刷新看板")
    do_dashboard()

    step("校验")
    idx = archive_index()
    drop, imgs = verify(idx)
    broken = count_broken_lines(idx)
    print(f"  正文缩水 {len(drop)} 篇 / 配图减少 {len(imgs)} 篇 / 疑似误断行 {broken} 处")
    for b, c, p in drop[:8]:
        print(f"    ⚠ 缩水 {b}→{c}  {p}")
    for o, c, p in imgs[:8]:
        print(f"    ⚠ 配图 {o}→{c}  {p}")

    # 提交说明只报真实归档数：未归档里常混着被过滤的转载
    if fetched:
        note = f"同步 {time.strftime('%Y-%m-%d')}：新增 {fetched} 篇"
    elif todo:
        note = f"同步 {time.strftime('%Y-%m-%d')}：无新增（{len(todo)} 条为转载/失败）"
    else:
        note = f"同步 {time.strftime('%Y-%m-%d')}：仅排版或看板更新"
    step("提交")
    changed = do_commit_push(note)
    if changed and not a.no_push:
        step("推送")
        do_push(note)
    elif a.no_push:
        print("  --no-push：未推送")

    if not a.dry_run:
        stamp_engine(eh)
    print(f"\n总耗时 {(time.time() - t0) / 60:.1f} 分钟")
    return 0 if not (drop or imgs) else 2


if __name__ == "__main__":
    sys.exit(main())
