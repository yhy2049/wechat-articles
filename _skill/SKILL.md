# 公众号文章存档 Skill

维护 `档案/公众号存档`：拉后台 → 抓文章 → 刷新数据 → 推 GitHub 根部（仓库只放存档）。

## 更新流程（每次同步必须按顺序执行，不可跳步）

```bash
cd 档案/公众号存档

# 第一步：必须重新拉取后台列表，禁止使用缓存的 articles.json
python3 _skill/scripts/wxmp-list.py

# 第二步：用第一步的 articles.json 对比本地，找出新文章再抓取
python3 _skill/scripts/wxmp-fetch.py URL...

# 第三步：刷新数据看板
python3 _skill/scripts/update-data.py

# 第四步：推送到 GitHub
bash _skill/scripts/push-archive.sh "说明"
```

换机器先 `bash _skill/setup.sh install` 自检依赖。

## ⚠️ 血的教训（2026-11-26）

**每次同步必须先跑 `wxmp-list.py`，严禁跳过直接用缓存的 `articles.json`。**

跳过这步会导致漏抓最新文章——缓存里的列表是上次同步时的快照，
期间发布的新文章完全不在里面。正确做法是每次都重新登录后台拉取全量列表。

## 核心功能（2026-11 新增）

- **自动排版修复**：微信 HTML 里 `<span>` 标签导致每字/词被拆成独立段落，`wxmp-fetch.py` 现在会自动合并成完整段落
- **转载过滤**：自动检测并跳过转载内容（影展征片、电影资讯等），只保留 24帧 原创内容
- **批量修复历史文章**：历史文章排版修复已集成到 `wxmp-fetch.py`，新文章自动处理

## 不可违背的规则

- **先拉列表再抓文章**：每次同步第一步必须跑 `wxmp-list.py` 拉最新后台列表，严禁直接用缓存的 `articles.json` 对比。跳过这步会漏抓新文章。
- **日期 = 发布时间，不是活动日期**：文件名前缀必须是后台真实发布日（`publish_info.create_time`，二次发布条目用 `sent_info.time`，`wxmp-list.py` 已解析）。标题里的「12.20」「本周六」是活动日期，绝不能拿来当发布日期，也绝不用 `--date` 猜。页面取不到日期时 `wxmp-fetch.py` 会自动回查 `articles.json`，查不到就报错停下，不许臆造。
- **原创优先**：只存档 24帧 原创内容（放映、路演、组讯、回顾等），跳过转载（影展征片、电影资讯）
- **排版修复**：所有文章入库前必须经过 `fix_formatting()` 处理，合并被 `<span>` 拆散的行
- **多图文**：`appmsg_info` 是数组，必须遍历；只取第一条会漏档。翻页遇空页要重试。
- **贴图（`item_show_type=8`）**：首图即封面，不写 `cover_image`；普通文章写封面。
- **图片**：同一文章按 mmbiz 图片 ID 去重（微信 DOM 会重复节点）；只存微信外链，不本地镜像。
- **标题**：正文自带的 `24FRAMES PROJECT` 是微信模板装饰，一律删除；贴图补真实标题 H1，首图放在标题/原文链接之后。
- **数据口径**：分享数 2024 年前异常偏低，不跨年对比；tempkey 长链过期无法补抓，记入 `_meta/removals.md`。
- **推送**：仓库根目录 = 存档内容，只推存档树；直连失败用 `-c http.curloptResolve=github.com:443:140.82.112.3 -c http.version=HTTP/1.1`。

## 转载检测关键词

以下关键词会触发转载过滤（在 `wxmp-fetch.py` 的 `REPOST_KEYWORDS` 中配置）：

- 通用：`转载`、`转发`、`转自`、`来源：`、`via`
- 已知影展：`HiShorts`、`NOWHERE`、`阿凡达`
- 征片类：`征片`、`报名`、`投稿`

## 文件

| 文件 | 作用 |
|---|---|
| `scripts/wxmp-list.py` | 后台全量列表 → `~/Library/Caches/wxmp/articles.json` |
| `scripts/wxmp-fetch.py` | 正文 → 年份目录（封面、原文链接、去重、排版修复、转载过滤） |
| `scripts/update-data.py` | 校验列表并调用看板生成 |
| `scripts/build-dashboard.py` | 单文件看板（SVG + PNG + Markdown） |
| `scripts/push-archive.sh` | 镜像推送到 GitHub |
| `scripts/wxmp-audit.py` | 后台 vs 存档对账 |
