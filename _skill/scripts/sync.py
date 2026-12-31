#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一条命令跑完整个同步：拉列表 → 找新增 → 抓取 → 校验 → 看板 → 提交 → 推送

    python3 _skill/scripts/sync.py                  # 常规同步（只抓新增）
    python3 _skill/scripts/sync.py --dry-run        # 只报告，不抓不推
    python3 _skill/scripts/sync.py --no-push        # 做到本地提交为止
    python3 _skill/scripts/sync.py --refetch-all    # 全量重抓（改过排版引擎时才用）
    python3 _skill/scripts/sync.py --verify-only    # 只跑校验（疑似已删除会联网确认）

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


REMOVALS = os.path.join(ARCH, "_meta", "removals.md")


def _parse_gone(stdout):
    """从 wxmp-fetch.py 的输出里抽出「已删除」条目：[(url, reason)]"""
    gone, lines = [], stdout.splitlines()
    for i, line in enumerate(lines):
        s = line.strip()
        if not s.startswith("⏭ 已删除"):
            continue
        parts = s.split(None, 2)
        url = parts[2].strip() if len(parts) > 2 else ""
        reason = ""
        if i + 1 < len(lines):
            nxt = lines[i + 1].strip()
            if nxt.startswith("已删除(") and nxt.endswith(")"):
                reason = nxt[len("已删除("):-1]
        if url:
            gone.append((url, reason))
    return gone


def do_fetch(urls, batch=5, force=False):
    """抓取一批 URL。返回 (成功, 失败, 跳过转载, gone 列表)。

    gone 只收「页面明确说内容已删除/违规」的条目，由清理步骤决定是否移除存档。
    """
    ok = bad = skipped = 0
    gone = []
    for i in range(0, len(urls), batch):
        chunk = urls[i:i + batch]
        cmd = [PY, os.path.join(SCRIPTS, "wxmp-fetch.py")] + (["--force"] if force else []) + chunk
        r = run(cmd)
        ok += r.stdout.count("✅")
        bad += r.stdout.count("❌")
        # ⏭ 有两种：跳过转载 / 已删除，分开计数
        skipped += sum(1 for l in r.stdout.splitlines()
                       if l.strip().startswith("⏭") and not l.strip().startswith("⏭ 已删除"))
        gone += _parse_gone(r.stdout)
        for line in r.stdout.splitlines():
            if line.startswith(("❌", "⏭")):
                print("  " + line.strip())
    return ok, bad, skipped, gone


def _gone_reason(reason):
    """把抓取端的删除原因翻成移除记录里的一句话"""
    s = reason or ""
    if "违规" in s:
        return "公众号官方删除（违规无法查看）"
    if "发布者删除" in s:
        return "作者删除（该内容已被发布者删除）"
    return f"公众号已删除（{s or '未知原因'}）"


def _md_cell(s):
    return (s or "").replace("|", "\\|").replace("\n", " ").strip()


def _removal_rows(text):
    """移除记录表里已有的行（去掉表头和分隔行）"""
    rows, in_tbl = [], False
    for line in text.splitlines():
        if line.startswith("## 移除记录"):
            in_tbl = True
            continue
        if in_tbl and line.startswith("## "):
            break
        if in_tbl and line.startswith("|"):
            cells = line.split("|")
            if len(cells) > 1 and cells[1].strip() == "日期":
                continue
            if line.startswith("|---") or line.startswith("| ---"):
                continue
            rows.append(line)
    return rows


def _refresh_removal_stats(text):
    """按实际文件重算 removals.md 的统计段，避免数字和文件对不上"""
    rows = len(_removal_rows(text))
    year_md = sum(len([f for f in os.listdir(os.path.join(ARCH, y))
                       if f.endswith(".md")])
                  for y in YEAR_DIRS if os.path.isdir(os.path.join(ARCH, y)))
    site_md = site_html = 0
    site_root = os.path.join(ARCH, ".github-pages", "articles")
    if os.path.isdir(site_root):
        for _r, _d, fs in os.walk(site_root):
            site_md += sum(1 for f in fs if f.endswith(".md"))
            site_html += sum(1 for f in fs if f.endswith(".html"))
    text = re.sub(r"^- 总移除：.*$", f"- 总移除：{rows} 篇", text, flags=re.M)
    text = re.sub(r"^- 年份目录当前：.*$", f"- 年份目录当前：{year_md} 篇", text, flags=re.M)
    text = re.sub(r"^- \.github-pages 当前：.*$",
                  f"- .github-pages 当前：{site_md} 篇 md + {site_html} 篇 html", text, flags=re.M)
    return text


def do_cleanup(gone, idx):
    """清理页面已明确删除的文章：删存档 .md + 追加 removals.md 记录。返回移除篇数。

    只处理 gone（页面明确说明已删除）且存档里按 URL 能匹配到的文件；
    普通失败（超时/网络/登录）不会进这里。
    """
    if not gone:
        return 0
    rows, removed = [], 0
    for url, reason in gone:
        for p in idx.get(url, []):
            if not p.endswith(".md") or not os.path.exists(p):
                continue
            with open(p, encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
            m = re.search(r"^#\s+(.+?)\s*$", text, re.M)
            title = m.group(1).strip() if m else os.path.splitext(os.path.basename(p))[0]
            dm = re.match(r"(\d{4}-\d{2}-\d{2})", os.path.basename(p))
            date = dm.group(1) if dm else time.strftime("%Y-%m-%d")
            try:
                os.remove(p)
            except OSError as e:
                print(f"  ⚠ 删除失败 {p}：{e}")
                continue
            removed += 1
            rows.append((date, title, _gone_reason(reason)))
    if not rows or not os.path.exists(REMOVALS):
        return removed
    with open(REMOVALS, encoding="utf-8") as fh:
        text = fh.read()
    existing = "\n".join(_removal_rows(text))
    stamp = time.strftime("%Y-%m-%d")
    new_rows = []
    for date, title, reason in rows:
        # 同一条（日期+标题）已在表里就不重复追加
        if f"| {date} | {_md_cell(title)} |" in existing:
            continue
        new_rows.append(f"| {date} | {_md_cell(title)} | {_md_cell(reason)} | {stamp} |")
    if new_rows:
        # 追加到「移除记录」表末尾（插在「## 统计」之前）
        out, inserted = [], False
        for line in text.splitlines():
            if not inserted and line.startswith("## 统计"):
                out.extend(new_rows)
                out.append("")
                inserted = True
            out.append(line)
        if not inserted:
            out.extend(new_rows)
        text = "\n".join(out) + ("\n" if text.endswith("\n") else "")
    text = _refresh_removal_stats(text)
    with open(REMOVALS, "w", encoding="utf-8") as fh:
        fh.write(text)
    return removed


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


def check_deleted(idx):
    """检查存档里有没有已删除的文章。

    以页面返回为准，不看后台列表：
      - 转载跳过、抓取失败都是已知合法情况，归档里本就不该有它们的 URL。
      - 列表里的 tempkey 长链和存档短链不是同一个 URL，不能拿 URL 比对判删除。
    只对"列表里查不到对应短链"的存档做页面确认，减少请求量；
    判定只认 fetch() 的 gone 信号，网络错误/超时绝不算删除。

    返回 (疑似已删除, 链接已变更)：
      疑似已删除 —— 页面明确说明已删除/违规；
      链接已变更 —— 页面还在，但后台列表里同标题的链接变了（已重发）。
    """
    try:
        arts = load_list()
    except Exception:
        # 列表文件缺失/损坏：不误报，直接返回空
        return [], []
    if not arts:
        return [], []

    # 短链集合：URL 仍在后台列表 → 正常，跳过页面确认
    listed = set()
    for a in arts:
        m = LINK_RE.search(a.get("link", "") or "")
        if m:
            listed.add(m.group(0))

    # 同标题（去标点空格）用于区分"已重发、链接变了"
    def norm(s):
        return re.sub(r"[\s「」《》\|｜·，。！？、：:;；（）()【】]", "", s or "")

    titles = set()
    for a in arts:
        t = norm(a.get("title", ""))
        if t:
            titles.add(t)

    def read_title(p):
        try:
            with open(p, encoding="utf-8", errors="ignore") as f:
                m = re.search(r"^#\s+(.+)$", f.read(), re.M)
            return m.group(1).strip() if m else ""
        except Exception:
            return ""

    to_check = [(u, ps) for u, ps in idx.items() if u not in listed]
    if not to_check:
        return [], []

    # 延迟导入 fetch 的 gone 判定，保持 --verify-only 的只读性质
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "wxmp_fetch", os.path.join(SCRIPTS, "wxmp-fetch.py"))
        fetch_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fetch_mod)
    except Exception:
        fetch_mod = None
    if fetch_mod is None:
        return [], []

    suspects, changed = [], []
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True, args=["--no-sandbox"])
            pg = b.new_page(user_agent=fetch_mod.UA,
                            viewport={"width": 430, "height": 950}, locale="zh-CN")
            for u, ps in to_check:
                try:
                    res = fetch_mod.fetch(pg, u)
                    html, err, gone = res if len(res) == 3 else (None, res[1] if len(res) > 1 else "", False)
                except Exception:
                    html, err, gone = None, "异常", False
                if gone:
                    suspects.append((u, ps, err))
                elif norm(read_title(ps[0])) in titles:
                    changed.append((u, ps, "链接已变更"))
            pg.close()
            b.close()
    except Exception:
        pass
    return suspects, changed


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
        gone_list, changed_list = check_deleted(idx)
        print(f"  正文缩水 {len(drop)} 篇 / 配图减少 {len(imgs)} 篇 / 疑似误断行 {count_broken_lines(idx)} 处"
              f" / 疑似已删除 {len(gone_list)} 篇")
        for b, c, p in drop[:8]:
            print(f"    缩水 {b}→{c}  {p}")
        for u, ps, reason in gone_list[:8]:
            print(f"    疑似已删除  {os.path.basename(ps[0])}  {reason}")
        for u, ps, reason in changed_list[:8]:
            print(f"    {reason}  {os.path.basename(ps[0])}")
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
    gone = []
    if urls:
        step(f"抓取 {len(urls)} 篇")
        fetched, bad, skipped, gone = do_fetch(urls, force=a.refetch_all)
        print(f"  成功 {fetched} / 失败 {bad} / 跳过转载 {skipped}"
              + (f" / 已删除 {len(gone)}" if gone else ""))

    step("清理")
    removed = do_cleanup(gone, idx)
    if gone:
        print(f"  页面明确已删除 {len(gone)} 篇，已移除 {removed} 篇失效文章")
    else:
        print("  无失效文章")
    if removed:
        idx = archive_index()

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
    if removed:
        note += f"，移除失效 {removed} 篇"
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
