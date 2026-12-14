#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公众号文章抓取 → Markdown 归档

用法：
    python3 _skill/scripts/wxmp-fetch.py URL
    python3 _skill/scripts/wxmp-fetch.py --date 2026-09-20 URL [URL...]

关键前提（2026-10 实测，别再改回去）：
  1. 后台 appmsgpublish 返回的是短链 /s/XXXXX 格式，不需要 chksm。
     之前误以为「必须带 chksm」是因为只测了存档里的 __biz 长链格式——
     那批链接 11 个里 9 个缺 chksm，9 月能抓到纯属微信当时不校验。
     短链实测 4.5MB 完整页面，js_content 正常，零降级。
  2. 正文抓取走公开链接，本身不需要登录。需要登录的只有「拿列表」。
  3. #img_swiper 图片轮播在 #js_content 之外（Vue 渲染），必须单独取。
  4. 同一张图有多个 URL 变体（sz_mmbiz_ / mmbiz_ / tp=webp / from=appmsg），
     按 mmbiz 图片 ID（? 之前的路径）去重，按完整 URL 去重会数错。
  5. 排除 pic_blank.gif（1x1 空白间距）、video_player_tmpl（视频占位）、二维码。
  6. 内容类型看「有无」而非「等于几」：贴图类才有 window.item_show_type='8'，
     文章类完全不出这个变量（页面里的 0/5 是 JS 常量表或比较语句）。
  7. 短链页面 document.title 为空，标题必须从 og:title meta 取。
"""
import argparse, json, os, re, sys, time
from playwright.sync_api import sync_playwright

ARCH = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 存档根目录
UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
      "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 MicroMessenger/8.0.40")
BLOCKED = ("环境异常", "请在微信客户端打开", "参数错误", "去验证", "安全验证")
BAD_CHARS = set('「」『』【】《》〈〉（）()[]·—–―…、，。！!？?：:;；·,.|\\/<>?:*"\'‘’“”~`#@$%^&=_+-｜／＼－　')

# 转载关键词（用于过滤非原创内容）
REPOST_KEYWORDS = [
    "转载", "转发", "转自", "来源：", "via",
    "HiShorts", "NOWHERE", "阿凡达",  # 已知的转载影展/资讯
    "征片", "报名", "投稿"  # 其他影展征片
]

# 取标题 / 发布时间 / 内容类型。时间有三处可能藏身，逐一试
JS_META = r"""() => {
  const h = document.documentElement.outerHTML;
  const title = ((document.getElementById('activity-name') || {}).innerText ||
                 (document.querySelector('meta[property="og:title"]') || {}).content ||
                 document.title || '').trim();
  let date = '';
  let m = h.match(/var\s+create_time\s*=\s*['"]([^'"]+)['"]/);
  if (m) date = m[1];
  if (/^\d{10}$/.test(date)) date = new Date(parseInt(date) * 1000).toISOString().slice(0, 10);
  if (!date) {
    m = h.match(/var\s+ct\s*=\s*['"]?(\d{10})['"]?/);
    if (m) date = new Date(parseInt(m[1]) * 1000).toISOString().slice(0, 10);
  }
  if (!date) {
    const el = document.querySelector('.rich_media_meta_text, #publish_time, .weui-msg');
    if (el) date = el.innerText.trim().slice(0, 12);
  }
  const show = h.match(/window\.(?:real_)?item_show_type\s*=\s*['"]?(\d+)['"]?/);
  const cover = ((document.querySelector('meta[property="og:image"]') || {}).content || '') ||
                (h.match(/var\s+msg_cdn_url\s*=\s*['"]([^'"]+)['"]/) || [])[1] || '';
  return { title: title, date: date, type: show ? show[1] : '', cover: cover };
}"""

# DOM → Markdown。标题降级不超出 6 级，轮播图追加在末尾
JS_TO_MD = r"""() => {
  const root = document.getElementById('js_content');
  if (!root) return '';
  const NOISE = ['pic_blank.gif', 'video_player_tmpl', 'blank.gif', 'qrcode', 'wx_qrcode'];
  const skip = u => !u || u.indexOf('http') !== 0 || NOISE.some(n => u.indexOf(n) >= 0);
  const imgTag = u => '![](' + u.split('#')[0] + ')';
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const out = [];

  function inline(el) {
    let s = '';
    for (const n of el.childNodes) {
      if (n.nodeType === 3) { s += n.textContent; continue; }
      if (n.nodeType !== 1) continue;
      const tag = n.tagName.toLowerCase();
      if (tag === 'br') { s += '\n'; continue; }
      if (tag === 'img') {
        const u = n.getAttribute('data-src') || n.getAttribute('src') || '';
        if (!skip(u)) s += imgTag(u) + '\n';
        continue;
      }
      if (tag === 'a') {
        const href = n.getAttribute('href') || '';
        const t = clean(inline(n));
        if (!href || href === '#') { s += t; continue; }
        s += t ? '[' + t + '](' + href + ')' : '';
        continue;
      }
      if (tag === 'strong' || tag === 'b') { s += '**' + inline(n) + '**'; continue; }
      if (tag === 'em' || tag === 'i') { s += '*' + inline(n) + '*'; continue; }
      if (tag === 'code') { s += '`' + n.textContent + '`'; continue; }
      s += inline(n);
    }
    return s;
  }

  function block(el) {
    for (const n of el.childNodes) {
      if (n.nodeType === 3) {
        const t = clean(n.textContent);
        if (t) out.push(t);
        continue;
      }
      if (n.nodeType !== 1) continue;
      const tag = n.tagName.toLowerCase();
      if (tag === 'script' || tag === 'style' || tag === 'svg') continue;
      if (tag === 'img') {
        const u = n.getAttribute('data-src') || n.getAttribute('src') || '';
        if (!skip(u)) out.push(imgTag(u));
        continue;
      }
      if (/^h[1-6]$/.test(tag)) {
        const t = clean(inline(n));
        if (t) out.push('#'.repeat(+tag[1]) + ' ' + t);
        continue;
      }
      if (tag === 'p' || tag === 'blockquote') {
        const t = clean(inline(n));
        if (t) out.push((tag === 'blockquote' ? '> ' : '') + t);
        continue;
      }
      if (tag === 'ul' || tag === 'ol') {
        for (const li of n.querySelectorAll(':scope > li')) {
          const t = clean(inline(li));
          if (t) out.push('- ' + t);
        }
        continue;
      }
      block(n);   // section / div / span 继续下钻
    }
  }

  block(root);
  // 图片轮播 #img_swiper 在 #js_content 之外，单独取
  document.querySelectorAll('[class*="swiper_item"][data-src]').forEach(d => {
    const u = d.getAttribute('data-src');
    if (!skip(u)) out.push(imgTag(u));
  });
  return out.join('\n\n');
}"""


def fetch(pg, url):
    """返回 (html, err)。err 非空 = 降级页/失败，调用方退避重试"""
    pg.goto(url, wait_until="domcontentloaded", timeout=90000)
    try:
        pg.wait_for_selector("#js_content", timeout=20000)
    except Exception:
        pass
    for _ in range(4):          # 滚动触发懒加载
        pg.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        time.sleep(0.4)
    time.sleep(1.3)
    h = pg.content()
    bad = [k for k in BLOCKED if k in h]
    if bad:
        return None, f"降级页({bad[0]})"
    if "js_content" not in h:
        return None, "正文缺失"
    return h, ""


def is_repost(title, content=""):
    """检测是否为转载内容

    规则：
    1. 标题包含转载关键词
    2. 内容开头包含"来源："、"转自"等
    """
    # 检查标题
    for keyword in REPOST_KEYWORDS:
        if keyword in title:
            return True

    # 检查内容前 200 字符
    if content:
        content_head = content[:200]
        if "来源：" in content_head or "转自" in content_head:
            return True

    return False

def fix_formatting(md_body):
    """修复微信文章排版

    微信 HTML 里常用 <span> 包裹每个字/词做样式，转换成 Markdown 时
    会被当成独立段落。这个函数合并连续的短行成完整段落。
    """
    def is_block_element(line):
        """判断是否是块级元素"""
        stripped = line.strip()
        if not stripped:
            return False
        if stripped.startswith('!['):
            return True
        if stripped.startswith('#'):
            return True
        if stripped.startswith('>'):
            return True
        if stripped.startswith('- ') or stripped.startswith('* ') or re.match(r'^\d+\.', stripped):
            return True
        if stripped in ['---', '***', '___']:
            return True
        return False

    lines = md_body.split('\n')
    fixed = []
    text_buffer = []

    def flush_buffer():
        if text_buffer:
            merged = ''.join(text_buffer)
            fixed.append(merged)
            text_buffer.clear()

    for line in lines:
        stripped = line.strip()

        # 块级元素
        if is_block_element(line):
            flush_buffer()
            fixed.append(line)
            continue

        # 空行
        if not stripped:
            # 如果下一个非空行是长行，flush buffer
            if text_buffer:
                # 简化处理：遇到空行就 flush
                flush_buffer()
            continue

        # 文本行
        if len(stripped) >= 50:
            # 长行：单独成段
            flush_buffer()
            fixed.append(stripped)
        else:
            # 短行：加入 buffer
            text_buffer.append(stripped)

    flush_buffer()

    # 清理多余空行
    result = '\n'.join(fixed)
    result = re.sub(r'\n{3,}', '\n\n', result)
    return result

def lookup_date(url):
    """按链接从 articles.json（wxmp-list.py 产物）回查真实发布日期

    贴图类文章页面里没有发布时间，API 的 publish_info.create_time 也可能为 0，
    但 wxmp-list.py 已从 sent_info.time 取到真实时间。优先用它，别猜。
    """
    p = os.path.expanduser("~/Library/Caches/wxmp/articles.json")
    if not os.path.exists(p):
        return ""
    try:
        arts = json.load(open(p, encoding="utf-8"))
    except Exception:
        return ""
    for a in arts:
        if a.get("link") == url and a.get("date"):
            return a["date"]
    return ""


def safe_title(t):
    return "".join(c for c in re.sub(r"\s+", "", t or "") if c not in BAD_CHARS)


def _norm_title(s):
    return "".join(c for c in (s or "") if c not in BAD_CHARS and not c.isspace())



def dedupe_images(md):
    """同一篇文章里同一张图（按 mmbiz 图片 ID）只保留第一次出现"""
    seen = set()
    def repl(m):
        iid = m.group(1).split("?")[0].rsplit("/", 2)[-2]
        if iid in seen:
            return ""
        seen.add(iid)
        return m.group(0)
    md = re.sub(r"!\[[^\]]*\]\((https?://[^)]+)\)", repl, md)
    md = re.sub(r"^#\s*24FRAMES PROJECT\s*$", "", md, flags=re.M)
    return re.sub(r"\n{3,}", "\n\n", md)

def strip_dup_h1(md, title):
    """正文开头 H1 与页面标题重复时删掉，避免存档出现两行标题。"""
    lines = md.split("\n")
    for i, line in enumerate(lines[:10]):
        m = re.match(r"^#\s+(.+?)\s*$", line)
        if m and _norm_title(m.group(1)) == _norm_title(title):
            del lines[i:i + 1]
            if i < len(lines) and not lines[i].strip():
                del lines[i]
            return "\n".join(lines)
    return md


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("urls", nargs="+")
    ap.add_argument("--date", help="YYYY-MM-DD，页面提取不到时间时用")
    a = ap.parse_args()

    ok = 0
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True, args=["--no-sandbox"])
        pg = b.new_page(user_agent=UA, viewport={"width": 430, "height": 950}, locale="zh-CN")

        for url in a.urls:
            html = err = None
            for attempt in range(1, 4):
                html, err = fetch(pg, url)
                if not err:
                    break
                print(f"  ↻ {err}，{attempt}/3 退避重试")
                time.sleep(6 * attempt)

            if html is None:
                print(f"❌ 失败 {url[:70]}\n   {err}")
                continue

            meta = pg.evaluate(JS_META)
            title = meta.get("title", "")
            date = a.date or re.sub(r"[^0-9-]", "", meta.get("date", "") or "")
            if not re.match(r"\d{4}-\d{2}-\d{2}", date):
                date = date[:10] if len(date) >= 10 else ""

            md_body = pg.evaluate(JS_TO_MD)
            md_body = strip_dup_h1(md_body, title)
            md_body = dedupe_images(md_body)
            # 修复排版：合并被 <span> 拆散的行
            md_body = fix_formatting(md_body)
            n_img = len(re.findall(r"!\[\]\(https?://", md_body))

            # 检测转载内容
            if is_repost(title, md_body):
                print(f"⏭  跳过转载: {title[:40]}")
                continue

            if not title:
                print(f"❌ 无标题 {url[:64]}")
                continue
            if not date:
                date = lookup_date(url)
            if not date:
                print(f"❌ 无日期 {title[:32]}（先跑 wxmp-list.py 拉列表，再抓；别按标题猜日期）")
                continue

            outdir = os.path.join(ARCH, date[:4])
            os.makedirs(outdir, exist_ok=True)
            fp = os.path.join(outdir, f"{date}-{safe_title(title)}.md")
            if os.path.exists(fp):
                print(f"  ⚠ 已存在，改名追加序号：{os.path.basename(fp)}")
                fp = fp.replace(".md", f"-{int(time.time()) % 100000}.md")

            kind = "贴图" if meta.get("type") == "8" else "文章"
            with open(fp, "w", encoding="utf-8") as f:
                cover = meta.get("cover", "")
                is_photo = meta.get("type") == "8"   # 贴图类：首图即封面，不再单独存
                prefix = f"![cover_image]({cover})\n\n" if cover.startswith("http") and not is_photo else ""
                f.write(prefix + f"#  {title}\n\n> 公众号原文：<{url}>\n\n{md_body.strip()}\n")

            print(f"✅ {date} [{kind}] {title[:34]}\n   {len(md_body):,} 字 / {n_img} 图\n"
                  f"   → {fp}")
            ok += 1

        pg.close()
        b.close()

    print(f"\n成功 {ok}/{len(a.urls)} 篇")
    return 0 if ok == len(a.urls) else 1


if __name__ == "__main__":
    sys.exit(main())
