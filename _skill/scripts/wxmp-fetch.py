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
# 页面明确说明内容已不存在/被删除（官方删除、违规、作者删除）。
# 只认这些强信号：登录失效、超时、网络错误绝不算删除，否则会误删存档。
GONE_MARKERS = (
    "该内容已被发布者删除",
    "此内容因违规无法查看",
    "内容已删除",
    "已删除",
)
BAD_CHARS = set('「」『』【】《》〈〉（）()[]·—–―…、，。！!？?：:;；·,.|\\/<>?:*"\'‘’“”~`#@$%^&=_+-｜／＼－　')

# 转载关键词（用于过滤非原创内容）
REPOST_KEYWORDS = [
    "转载", "转发", "转自", "来源：", "via",
    "HiShorts", "NOWHERE", "阿凡达",  # 已知的转载影展/资讯
]
# 影展征片类：只有标题里没有 24帧 自己的标记才算转载。
# 「报名」不能进关键词——24帧 自己的「正式报名」是核心内容，曾被整批误杀。
CALL_KEYWORDS = ["征片", "投稿", "招募"]
OWN_MARKERS = ["24帧", "24 帧", "观影团", "放映", "路演", "在旷野相握"]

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
# 按渲染几何还原排版：微信正文是一堆 <section>/<span> 套娃，
# 纯 DOM 结构判断不了「这是同一段还是两段」，但屏幕上看得出来。
# 取每个文本节点/图片的 y 坐标：同一视觉行（y 差 ≤ 0.35 行高）合并，
# 相邻行垂直间距 > 0.75 行高 = 换段，否则 = 段内换行（<br>）。
JS_LAYOUT = r"""() => {
  const root = document.getElementById('js_content');
  if (!root) return [];
  const NOISE = ['pic_blank.gif','video_player_tmpl','blank.gif','qrcode','wx_qrcode'];
  const skip = u => !u || u.indexOf('http') !== 0 || NOISE.some(n => u.indexOf(n) >= 0);
  const items = [];
  // 横滑卡片组（片单墙）：容器里一排子元素横向排开，整体宽远超正文。
  // 按 y 排序会把 6 张卡片的文字串成一行（导演：A导演：B…），必须按列分块。
  const decks = [];
  root.querySelectorAll('section,div').forEach(e => {
    const kids = [...e.children];
    if (kids.length < 3) return;
    const rs = kids.map(k => k.getBoundingClientRect());
    const ws = rs.map(r => Math.round(r.width));
    const ls = rs.map(r => Math.round(r.left));
    if (Math.max(...ls) < root.getBoundingClientRect().right + 60) return;
    if (new Set(ws).size > 2 || Math.min(...ws) < 120) return;
    decks.push({
      top: Math.min(...rs.map(r => r.top)) + window.scrollY,
      bottom: Math.max(...rs.map(r => r.bottom)) + window.scrollY,
      cols: rs.map((r, i) => ({x: r.left, w: r.width, i}))
    });
  });
  // 滚动框（留言墙/内嵌长内容）：overflow-y:auto|scroll 且内容超出可视高度。
  // 内容在容器内滚动，几何上会与正文交错（y 穿插），必须按 DOM 归属整体成组。
  const scrollers = [];
  const scrollerOf = new Map();
  root.querySelectorAll('*').forEach(e => {
    let cs;
    try { cs = getComputedStyle(e); } catch (err) { return; }
    const ov = cs.overflowY;
    if (ov !== 'auto' && ov !== 'scroll') return;
    if (e.scrollHeight <= e.clientHeight + 4) return;
    if (!(e.textContent || '').trim()) return;
    scrollerOf.set(e, scrollers.length);
    scrollers.push(e);
  });
  const scrollDeckOf = el => {
    let e = el;
    while (e && e !== root) {
      if (scrollerOf.has(e)) return scrollerOf.get(e);
      e = e.parentElement;
    }
    return -1;
  };
  const hrefOf = el => {
    try { const a = el.closest('a'); const h = a && a.getAttribute('href'); 
          return h && h.indexOf('http') === 0 ? h.split('#')[0] : ''; } catch (e) { return ''; }
  };
  const boldOf = el => {
    try { return parseInt(getComputedStyle(el).fontWeight, 10) >= 600; } catch (e) { return false; }
  };
  const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let n;
  while ((n = w.nextNode())) {
    const raw = n.textContent || '';
    if (!raw.trim()) continue;
    const par = n.parentElement;
    if (!par) continue;
    const b = boldOf(par);
    let lh = 20;
    try { lh = parseFloat(getComputedStyle(par).lineHeight) || 20; } catch (e) {}
    const r = document.createRange();
    r.selectNodeContents(n);
    const whole = r.getBoundingClientRect();
    if (!whole.height || !whole.width) continue;
    // 单行文本节点：整段作为一个片段
    if (whole.height <= lh * 1.6) {
      items.push({k:'t', y: whole.top + window.scrollY, h: lh, x: whole.left,
                  x2: whole.right, s: raw.replace(/\s+/g, ' '), b, u: hrefOf(par),
                  sd: scrollDeckOf(par)});
      continue;
    }
    // 跨行文本节点：按块测量并二分细分到单行为止。
    // （逐字测量在这类嵌套里会返回 0 尺寸，整段静默丢失，别用。）
    const emit = (start, end) => {
      const rg = document.createRange();
      rg.setStart(n, start); rg.setEnd(n, end);
      const box = rg.getBoundingClientRect();
      if (!box.height || !box.width) return;
      items.push({k:'t', y: box.top + window.scrollY, h: lh, x: box.left, x2: box.right,
                  s: raw.slice(start, end).replace(/\s+/g, ' '), b, u: hrefOf(par),
                  sd: scrollDeckOf(par)});
    };
    const split = (start, end) => {
      if (end <= start) return;
      const rg = document.createRange();
      rg.setStart(n, start); rg.setEnd(n, end);
      const box = rg.getBoundingClientRect();
      if (!box.height || !box.width) return;
      if (box.height <= lh * 1.6 || end - start === 1) { emit(start, end); return; }
      const mid = Math.floor((start + end) / 2);
      split(start, mid); split(mid, end);
    };
    split(0, raw.length);
  }
  root.querySelectorAll('img').forEach(img => {
    const u = img.getAttribute('data-src') || img.getAttribute('src') || '';
    if (skip(u)) return;
    const rect = img.getBoundingClientRect();
    if (!rect.height) return;
    items.push({k:'i', y: rect.top + window.scrollY, h: rect.height, x: rect.left,
                s: u.split('#')[0], u: hrefOf(img), sd: scrollDeckOf(img)});
  });
  // 贴图类文章的配图在 #img_swiper 轮播里，不在 #js_content 内。
  // 轮播图在页面顶部叠着渲染，按 y 排会跑到正文前面，统一排到最后。
  let tail = 1e9;
  document.querySelectorAll('[class*="swiper_item"][data-src]').forEach(d => {
    const u = d.getAttribute('data-src');
    if (skip(u)) return;
    items.push({k:'i', y: tail++, h: 300, x: 0, s: u.split('#')[0]});
  });
  // 落在卡片组里的条目：d = 第几组，p = 第几列
  // 只认最外层那个组（卡片里还套着小的横向容器，别让内层覆盖外层）
  items.forEach(it => {
    for (let di = 0; di < decks.length; di++) {
      const k = decks[di];
      if (it.y + 2 < k.top || it.y > k.bottom + 2) continue;
      const last = k.cols[k.cols.length - 1];
      if (it.x > last.x + last.w + 20) continue;
      let p = 0;
      k.cols.forEach(c => { if (it.x + 8 >= c.x) p = c.i; });
      it.d = di; it.p = p; it.cr = k.cols[p].x + k.cols[p].w;
      break;
    }
  });
  // 滚动框单独成组：按容器位置入列（组内仍按 y 排序），不与正文交错
  items.forEach(it => {
    if (it.d !== undefined) return;
    const sd = it.sd;
    if (sd === undefined || sd < 0) return;
    const e = scrollers[sd];
    const r = e.getBoundingClientRect();
    const top = r.top + window.scrollY;
    decks.push({top: top, bottom: top + r.height, cols: [{x: r.left, w: r.width, i: 0}]});
    it.d = decks.length - 1; it.p = 0; it.cr = r.right;
  });
  const key = it => it.d === undefined
    ? [it.y, -1, it.y, it.x]
    : [decks[it.d].top, it.p, it.y, it.x];
  items.sort((a, b) => {
    const ka = key(a), kb = key(b);
    for (let i = 0; i < 4; i++) if (ka[i] !== kb[i]) return ka[i] - kb[i];
    return 0;
  });
  return {right: root.getBoundingClientRect().right, items};
}"""

CJK = re.compile(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]")
# 微信页脚：模板装饰，跟文章内容无关，一律删。
#   1) 「四川，12月10日」——地点 + 绝对日期
#   2) 「四川,19小时前,」——地点 + 相对时间（新号常见）
FOOTER_RE = re.compile(
    r"^(?:收录于.{0,12})?[^，,]{1,8}[，,]\s*"
    r"((?:\d{4}年)?\d{1,2}月\d{1,2}日|\d+\s*(?:分钟|小时|天)前|昨天|前天|刚刚)[，,]?$")


def _join_inline(parts):
    """同一视觉行内的片段按 x 排序拼成一行

    片段水平方向相接（上段右缘 ≈ 下段左缘）= 本来就是连续的，直接拼；
    中间有空隙（真的空格/标点）才按中西文规则补空格。

    相邻的加粗片段合并成一个加粗段：微信一行里常把一句加粗话拆成好几个
    <span>，逐个包 ** 会产出「**三周****年特别放映**」这种坏标记。
    """
    out = ""
    prev_x2 = None
    bold_open = False

    def add(s):
        nonlocal out
        out += s

    for part in sorted(parts, key=lambda p: p[0]):
        x, x2, s, bold = part[0], part[1], part[2], part[3]
        if not s:
            continue
        sep = ""
        if out:
            contiguous = prev_x2 is not None and x - prev_x2 <= 3.0
            if not contiguous:
                sep = "" if (CJK.search(out[-1]) or CJK.search(s[0])) else " "
        piece = s
        if bold and piece.strip():
            lead = " " if piece[:1].isspace() else ""
            tail = " " if piece[-1:].isspace() else ""
            if not bold_open:
                add(sep + lead + "**" + piece.strip())
                bold_open = True
            else:
                add(sep + piece.strip())
            if tail:
                add("**" + tail)
                bold_open = False
        else:
            if bold_open:
                add("**")
                bold_open = False
            add(sep + piece)
        prev_x2 = x2
    if bold_open:
        add("**")
    out = re.sub(r"\*\*\s*\*\*", "", out)
    if out.count("**") % 2:          # 加粗标记不成对就整体去掉，别留半截
        out = out.replace("**", "")
    # 话题标签挤在一起时补空格：#复仇者联盟#漫威 → #复仇者联盟 #漫威
    return re.sub(r"(?<=[^\s#])#", " #", out)


def build_md(items, title="", right=0):
    """几何条目 → Markdown（段落空行分隔；手动换行保留，自动折行拼回一行）"""
    col_right = {}
    for it in items:
        if it.get("d") is not None:
            kk = (it["d"], it.get("p"))
            col_right[kk] = max(col_right.get(kk, 0), it.get("x2", 0))
    lines, cur, prev_pk = [], None, None
    for it in items:
        # 横滑卡片组：换到另一张卡片就断行，卡片之间插分隔线
        pk = (it.get("d"), it.get("p"))
        if cur is not None and prev_pk is not None and pk != prev_pk \
                and (pk[0] is not None or prev_pk[0] is not None):
            lines.append(cur)
            cur = None
            if pk[0] is not None and pk[0] == prev_pk[0]:
                lines.append({"k": "sep"})
        prev_pk = pk
        if it["k"] == "i":
            if cur:
                lines.append(cur)
                cur = None
            lines.append({"k": "i", "y": it["y"], "h": it["h"], "url": it["s"],
                          "link": it.get("u", "")})
            continue
        if cur and abs(it["y"] - cur["y"]) <= max(3.0, 0.35 * cur["h"]):
            cur["parts"].append((it.get("x", 0), it.get("x2", 0), it["s"], it.get("b", False), it.get("u", "")))
            cur["h"] = max(cur["h"], it["h"])
            cur["x2"] = max(cur.get("x2", 0), it.get("x2", 0))
            continue
        if cur:
            lines.append(cur)
        cur = {"k": "t", "y": it["y"], "h": it["h"], "x2": it.get("x2", 0),
               "d": it.get("d"), "p": it.get("p"), "cr": it.get("cr"),
               "parts": [(it.get("x", 0), it.get("x2", 0), it["s"], it.get("b", False), it.get("u", ""))]}
    if cur:
        lines.append(cur)
    for ln in lines:
        if ln["k"] == "t":
            ln["text"] = _join_inline(ln["parts"])
            # 整行就是一个 <a>（往期推荐卡片那种）：补回链接，别丢跳转
            ps = ln["parts"]
            if len(ps) == 1 and ps[0][4] and len(ln["text"]) <= 80 and "**" not in ln["text"]:
                ln["text"] = "[" + ln["text"].strip() + "](" + ps[0][4] + ")"

    # 折行判定：看相邻几行的最大右缘。
    # 正文有内边距、段落有缩进，用容器宽度（永远够不到）或全文统一右缘都会判错。
    txt = [i for i, ln in enumerate(lines) if ln["k"] == "t"]
    for pos, i in enumerate(txt):
        ln = lines[i]
        g = (ln.get("d"), ln.get("p"))
        # 窗口只取同字号的行：正文行旁边常有标题/图注/大字号段，
        # 它们的右缘能把 local 撑大 100px，正文行就判不成折行、断句拼不回去。
        win = [lines[j] for j in txt[max(0, pos - 2):pos + 3]
               if (lines[j].get("d"), lines[j].get("p")) == g
               and abs(lines[j]["h"] - ln["h"]) <= 0.25 * max(lines[j]["h"], ln["h"], 1)]
        local = max((w.get("x2", 0) for w in win), default=0)
        ln["wrap"] = bool(local) and ln.get("x2", 0) >= local - 1.6 * ln["h"]

    # 行距中位数：用来识别「比正常行距更大」的换段。
    # 按字号分组统计——混排的小字号（留言/注释/图注）会把全篇中位数带偏，
    # 正文行距（25.6）与留言（16）一比就全被误判成换段。
    dys = {}
    for a, b in zip(txt, txt[1:]):
        la, lb = lines[a], lines[b]
        if la.get("d") != lb.get("d") or la.get("p") != lb.get("p"):
            continue
        if abs(la["h"] - lb["h"]) > 0.25 * max(la["h"], lb["h"], 1):
            continue
        d = lb["y"] - la["y"]
        if d <= 0:
            continue
        dys.setdefault(round(la["h"], 1), []).append(d)
    med_dy = {}
    for k, v in dys.items():
        v.sort()
        med_dy[k] = v[len(v) // 2]

    # 行 → 段落
    blocks, buf, prev = [], [], None
    for ln in lines:
        if ln["k"] == "sep":
            if buf:
                blocks.append("\n".join(buf))
                buf = []
            blocks.append("---")
            prev = None
            continue
        if ln["k"] == "i":
            if buf:
                blocks.append("\n".join(buf))
                buf = []
            if ln.get("link"):
                # 图包在 <a> 里（往期推荐卡片）：保住跳转，输出可点击的图
                blocks.append("[![](" + ln["url"] + ")](" + ln["link"] + ")")
            else:
                blocks.append("![](" + ln["url"] + ")")
            prev = None
            continue
        # 换段：字间距突然变大（行距比全篇中位数多 15% 以上）也是换段，
        # 光看 0.45 行高不够——海报大标题和正文之间只多出几像素。
        gap_big = False
        if prev is not None and ln["y"] - (prev["y"] + prev["h"]) > 0.45 * prev["h"]:
            gap_big = True
        med = med_dy.get(round(prev["h"], 1), 0) if prev is not None else 0
        if prev is not None and med and (ln["y"] - prev["y"]) > med * 1.15:
            gap_big = True
        if gap_big:
            blocks.append("\n".join(buf))
            buf = []
        # 上一行顶到右边界 = 自动折行，直接续上；否则是作者手动换行。
        # 卡片组里的 x 坐标远超正文宽度，右边界判据无意义，一律按手动换行处理。
        # 自动折行只发生在同一字号的行之间；标题（大字号）后面接正文永远是另起一段
        same_size = (prev is not None
                     and abs(prev["h"] - ln["h"]) <= 0.25 * max(prev["h"], ln["h"], 1))
        wrapped = bool(prev and prev.get("wrap") and same_size)
        if buf and wrapped:
            # 自动折行拼回一行时，上一行结尾与下一行开头都是加粗标记 → 合并成一段
            if buf[-1].endswith("**") and ln["text"].startswith("**"):
                joined = buf[-1][:-2] + ln["text"][2:]
            else:
                joined = buf[-1] + ln["text"]
            buf[-1] = joined
        else:
            buf.append(ln["text"])
        prev = ln
    if buf:
        blocks.append("\n".join(buf))

    # 去页脚模板行
    cleaned = []
    for b in blocks:
        keep = [l for l in b.split("\n") if not FOOTER_RE.match(l.strip())]
        b = "\n".join(keep).strip()
        if b:
            cleaned.append(b)
    blocks = cleaned

    # 章节小标题（微信里是加粗的「01｜xxx」，字体大小和正文一样，只能靠模式认）
    out_blocks = []
    for b in blocks:
        if "\n" not in b and re.match(r"^\d{1,2}\s*[｜|]", b.replace("**", "")):
            out_blocks.append("## " + b.replace("**", "").strip())
        else:
            out_blocks.append(b)
    blocks = out_blocks

    # 正文里重复的标题行去掉（首个文本块里）
    if title:
        for i, b in enumerate(blocks[:3]):
            if b.startswith("!["):
                continue
            head = b.split("\n")
            if _norm_title(head[0]) == _norm_title(title):
                head = head[1:]
                b = "\n".join(head).strip()
                if b:
                    blocks[i] = b
                else:
                    blocks.pop(i)
            break

    # 段内手动换行：行尾加反斜杠（Markdown 硬换行），渲染不变、内容不变，
    # 但让「手动换行」和「自动折行误断」在文件里可以区分，校验不再误报。
    SPECIAL = ("|", "-", ">", "#", "!", "```", "<")
    def _special(s):
        s = s.strip()
        return s.startswith(SPECIAL)
    marked = []
    for b in blocks:
        ls = b.split("\n")
        if len(ls) < 2:
            marked.append(b)
            continue
        for i, l in enumerate(ls[:-1]):
            if _special(l) or _special(ls[i + 1]):
                continue
            ls[i] = l + "\\"
        marked.append("\n".join(ls))
    blocks = marked
    return "\n\n".join(blocks)


def fetch(pg, url):
    """返回 (html, err, gone)。

    gone=True 仅当页面明确说明内容已不存在/被删除（官方删除、违规、作者删除）。
    网络错误、超时、登录失效都算普通失败，绝不能判成删除，否则会误删存档。
    """
    try:
        pg.goto(url, wait_until="domcontentloaded", timeout=90000)
    except Exception as e:
        return None, f"打开超时/网络错误({type(e).__name__})", False
    # 正文在（正常文章）就不用等；不在多半是降级页/已删页，短等后继续
    try:
        pg.wait_for_selector("#js_content", timeout=8000)
    except Exception:
        pass
    # 分段滚到底再滚一遍：正文长图/折叠段是懒加载的，
    # 一次滚到底就测量几何，后半截还没排版，会整段漏掉。
    for _ in range(3):
        pg.evaluate("""() => {
          const H = window.innerHeight;
          for (let y = 0; y < document.body.scrollHeight; y += H * 1.2) window.scrollTo(0, y);
          window.scrollTo(0, document.body.scrollHeight);
        }""")
        time.sleep(0.6)
    time.sleep(1.6)
    # 微信给正文用了 content-visibility:auto，屏幕外段落根本不排版，
    # 几何测量会拿到 0 尺寸 → 整段漏掉。测量前强制展开全部内容。
    try:
        pg.add_style_tag(content="*{content-visibility:visible!important;contain:none!important}")
        time.sleep(0.8)
    except Exception:
        pass
    try:
        h = pg.content()
        body_text = pg.evaluate("() => document.body ? document.body.innerText : ''")
    except Exception as e:
        return None, f"读取页面失败({type(e).__name__})", False
    # 已删除判定：只认页面正文里的强信号，且正文确实不在（js_content 缺失）。
    # 正文在就永远不算删除——正文里出现「已删除」字样的正常文章不能被误判。
    hit = [k for k in GONE_MARKERS if k in (body_text or "")]
    if hit and "js_content" not in h:
        return None, f"已删除({hit[0]})", True
    bad = [k for k in BLOCKED if k in h]
    if bad:
        return None, f"降级页({bad[0]})", False
    if "js_content" not in h:
        return None, "正文缺失", False
    return h, "", False


def is_repost(title, content=""):
    """检测是否为转载内容

    规则：
    1. 标题包含转载关键词
    2. 内容开头包含"来源："、"转自"等
    """
    # 检查标题
    low = title.lower()
    for keyword in REPOST_KEYWORDS:
        if keyword.lower() in low:
            return True
    # 影展征片/招募：24帧 自己办的不算转载。
    # 标题里常没有「24帧」三个字（例：「开放麦招募」「机构招募&志愿者招募」），
    # 所以正文前 600 字也要看一眼，命中自家标记就放行。
    if any(k in title for k in CALL_KEYWORDS) and not any(m in title for m in OWN_MARKERS):
        if not any(m in (content or "") for m in OWN_MARKERS):
            return True

    # 检查内容前 200 字符
    if content:
        content_head = content[:200]
        if "来源：" in content_head or "转自" in content_head:
            return True

    return False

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
    # 没有 # 的情况：正文第一段以标题文字开头（海报大标题被当成正文），剥掉前缀
    t = _norm_title(title)
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        body = re.sub(r"[*_`\s]", "", line)
        # 剥完剩下的必须还是正文（≥20 字），否则说明标题本身就是正文，别删
        if t and body.startswith(t) and len(body) - len(t) >= 20:
            lines[i] = line.replace(line[:line.find(t) + len(t)] if t in line else "", "", 1).lstrip()
            if not lines[i].strip():
                del lines[i]
            return "\n".join(lines)
        break
    return md


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("urls", nargs="+")
    ap.add_argument("--date", help="YYYY-MM-DD，页面提取不到时间时用")
    ap.add_argument("--force", action="store_true", help="同名文件已存在时直接覆盖（重抓修排版用）")
    a = ap.parse_args()

    ok = gone_n = 0
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True, args=["--no-sandbox"])
        pg = b.new_page(user_agent=UA, viewport={"width": 430, "height": 950}, locale="zh-CN")

        for url in a.urls:
            html = err = None
            gone = False
            for attempt in range(1, 4):
                html, err, gone = fetch(pg, url)
                if not err:
                    break
                if gone:
                    break            # 已删除是确定结论，不退避重试
                print(f"  ↻ {err}，{attempt}/3 退避重试")
                time.sleep(6 * attempt)

            if html is None:
                if gone:
                    print(f"⏭ 已删除 {url[:70]}\n   {err}")
                    gone_n += 1
                else:
                    print(f"❌ 失败 {url[:70]}\n   {err}")
                continue

            meta = pg.evaluate(JS_META)
            title = meta.get("title", "")
            date = a.date or re.sub(r"[^0-9-]", "", meta.get("date", "") or "")
            if not re.match(r"\d{4}-\d{2}-\d{2}", date):
                date = date[:10] if len(date) >= 10 else ""

            lay = pg.evaluate(JS_LAYOUT) or {"items": [], "right": 0}
            md_body = build_md(lay.get("items") or [], title, lay.get("right") or 0)
            md_body = strip_dup_h1(md_body, title)
            md_body = dedupe_images(md_body)
            n_img = len(re.findall(r"!\[\]\(https?://", md_body))

            # 贴图类的配图在 #img_swiper 里懒渲染，偶尔整篇一张都没就位 → 重抓
            for _ in range(2):
                if meta.get("type") != "8" or n_img:
                    break
                print("  ↻ 贴图无配图，重试")
                time.sleep(3)
                if fetch(pg, url)[1]:
                    break
                lay = pg.evaluate(JS_LAYOUT) or {"items": [], "right": 0}
                md_body = build_md(lay.get("items") or [], title, lay.get("right") or 0)
                md_body = strip_dup_h1(md_body, title)
                md_body = dedupe_images(md_body)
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
                if a.force:
                    print(f"  ↻ 覆盖已有：{os.path.basename(fp)}")
                else:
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

    print(f"\n成功 {ok}/{len(a.urls)} 篇" + (f" / 已删除 {gone_n} 篇" if gone_n else ""))
    return 0 if ok + gone_n == len(a.urls) else 1


if __name__ == "__main__":
    sys.exit(main())
