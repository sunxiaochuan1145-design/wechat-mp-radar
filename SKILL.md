---
name: wechat-mp-radar
description: 盯中国民航大学相关微信公众号（航大青年、航大学工、空管青年、中国民航大学、中国民航大学教务处）的新推文，抓取、去重、就地摘要，输出可读清单或启动本地实时看板。当用户问"这几个号更新了吗 / 最近发了什么推文 / 帮我盯着公众号 / 把新推文总结一下"，或需要把公众号内容汇总成日报、推送到企业微信/飞书/Bark，或要解析某篇 mp.weixin.qq.com 正文时使用。不含公众号私有接口依赖，全部走可替换的公开数据源，无网络时会明确报出哪个源失败而不是瞎编内容。
---

# 微信公众号推文雷达（民航大定制）

一句话：**先把推文弄到手，再去重、摘要、展示**。抓取层做成六个可替换的源，哪个通用哪个，全挂就报错，绝不编造标题：

| 源 | 要什么 | 给什么 |
|---|---|---|
| `rss` | 一个 RSS/Atom 地址（wechat2rss、RSSHub 等） | 真·实时，最稳 |
| `weixin` | Windows + 微信客户端开着（停在「公众号」页） | 截图 OCR 出卡片标题+时间，**唯一免费的真·最近推送**，但只有标题、没有链接 |
| `sogou` | 不用配，或配 `cookies.sogou` | 搜狗微信列表，容易静默拦 |
| `mp_profile` | `biz` + `cookies.mp_uin` / `mp_key` / `mp_pass_ticket`（`scripts\grab_key.py --grab` 抓一次） | **真·最近推文**：标题、秒级时间、原文链接全有，能翻页；Key 几小时过期 |
| `homepage` | 只要 `biz`，免 cookie | 公众号主页/合集里的历史文章，**不是最新一条**，但基本不会被拦 |
| `from-html` | 一个存下来的网页 | 万能后门，离线解析 |

`weixin` 源怎么用：微信客户端开着、停在「公众号」页面，然后

```bash
py -3 scripts\wxradar.py fetch --source weixin      # 所有号临时走微信客户端，不改 config
```

要永久生效再写进 config：`{"name": "航大青年", "source": "weixin"}`。脚本会 `PrintWindow` 截微信窗口 → 放大 2 倍 → `Windows.Media.Ocr`（zh-Hans）→ 按版面切出条目。**两种版面都认**：

- 「公众号」信息流里的推文卡片（号名 + 右侧相对时间 + 大字号标题）；
- 某个号自己的「公众号主页」（`全部/贴图/文章/视频号` 那排 tab 下面，`置顶` + 按日期分组的文章列表）——这个才是真·时间线，**而且能一次拿到好几篇**。

**它只读屏、不点不滚**，所以你看着微信别动；卡片滚出可视区就抓不到，`watch` 轮询时每轮都会重拍。
标题来自 OCR，可能有 1～2 个字的识别误差；主页上的日期分组行（「昨天」）常被 OCR 吃掉，那种条目 `published` 为空、`digest` 里显示「时间没读出来」，不要自己脑补时间。`weixin` 源没有原文链接，别当成原文引用。

### 想要「标题准 + 时间准 + 有链接」那版：抓一次 mp key

```bash
py -3 scripts\grab_key.py --install-ca     # 装一张本地 CA（只在本机 127.0.0.1 用，7 天过期）
py -3 scripts\grab_key.py --grab           # 系统代理临时指向本地，然后你去微信点开一篇文章
py -3 scripts\wxradar.py fetch             # 之后照常用；config 里有了 key 就走 mp 时间线
py -3 scripts\grab_key.py --remove-ca      # 不想留 CA 就删掉
```

抓完自动把系统代理还原。`doctor` 里报 `no session` 就说明「这个号你在微信里还没点开过」，去点一下它任意一篇文章；报 `ret=-3` / captcha 就是 key 过期了，重跑 `--grab`。细节见 `references/sources.md` 的 3.7。

## 先跑一遍体检

```bash
python3 scripts/wxradar.py doctor          # Windows 用 py -3 scripts\wxradar.py doctor
```

`doctor` 会对每个号依次试 `rss` → `sogou` → `weixin`/`mp_profile`，打印哪个源通、每个号当前拿到几条；最后还会单独探一次微信客户端（窗口能不能读到、OCR 语言是什么）。**任何操作前先 doctor**，因为公众号源的状态随时会变，不体检就抓等于猜。

看输出：
- 全部 `ok` → 直接用。
- `sogou` 报验证码/302 → 见 `references/sources.md` 的搜狗一节，填 cookie 或换源。
- `sogou` 报「返回空页（HTTP 200 但无内容）」→ 这是搜狗**静默拦**（不报 403，只给个空白页），不是"没这个号"。脚本会明确区分这两种情况，别把它当"该号最近没发推文"。
- 全挂 → 走 `references/portable.md` 的"零依赖兜底流程"（用 web_fetch / 浏览器抓页面再 `from-html` 解析），不要停下来问用户"要不要我继续"。
- `weixin` 报「窗口里没看到某号的推送卡片」→ 三种可能：微信没开、没停在「公众号」页、那个号此刻没有卡片在可视区。让用户滚一下或点开那个号，再抓一轮。

## 三种用法

### 1. 一次性看有什么新的（最常用）

```bash
python3 scripts/wxradar.py fetch            # 抓一轮，入库
python3 scripts/wxradar.py digest           # 只打印未读的新推文
```

`digest` 的输出已经排好版，含标题、相对时间、摘要（≤220 字）、抽出的要点（时间/地点/截止/报名/对象/主讲）、原文链接。直接把这段贴给用户，不要改写格式、不要二次总结——摘要已经是控制在 220 字内的成品。

需要结构化数据时：

```bash
python3 scripts/wxradar.py digest --json    # JSON 数组，字段见下
python3 scripts/wxradar.py digest --ack     # 打印后把这些标记为已读，下次不再出现
python3 scripts/wxradar.py digest --only-focus           # 只列命中关注词的
python3 scripts/wxradar.py digest --focus 选课,考试       # 临时换关注词
```

`config.json` 的 `focus` 是关注词表（默认选课/考试/报名/截止/讲座/招聘/成绩/奖学金/放假/停课）。命中时 digest 顶部多一块「命中关注词」，正文里对应的条目带 ★，`--json` 每条多一个 `focus_hits` 字段。用户说"最近有啥要紧的"就加 `--only-focus`。

### 1.5 汇总成日报

```bash
python3 scripts/wxradar.py report --days 7                      # 打到屏幕
python3 scripts/wxradar.py report --days 7 --out 日报.md         # 写成文件
```

按号分组、按篇数排序，顶部先列"值得先看"（关注词命中的），每篇带日期、120 字摘要、要点、链接。用户说"给我总结一下这周发了啥"就用这个，别再拿 digest 逐条念。

JSON 每条字段：`id`（稳定短哈希）、`key`（`__biz:mid:idx` 去重键，`weixin` 源没有链接时退化成标题哈希）、`account`、`title`、`url`（`weixin` 源为空）、`published`、`fetched_at`、`digest`、`summary`、`summary_mode`（`local`/`api`）、`source`（`rss`/`weixin`/`sogou`/`mp_profile`/`homepage`/`from-html`）、`state`（`new`/`read`）、`points`（要点字典）。

**约定**：给用户报「新推文」时用 `digest`（未读）；用户说"把最近的都列出来"用 `digest --all`。报完一轮、且用户明确表示看过了，才加 `--ack`。别默认 ack，否则下次问"有新推文吗"会漏。

### 2. 挂着实时盯着 + 网页看板

```bash
python3 scripts/wxradar.py watch --interval 300    # 每 5 分钟抓一轮，有新的就打印 digest
python3 scripts/wxradar.py serve --port 8799       # 本地看板，浏览器开 http://127.0.0.1:8799/
python3 scripts/wxradar.py serve --port 8799 --idle-exit 900   # 15 分钟没人看就自己退出
```

看板是单文件 HTML，自己轮询 `feed.json`（60 秒一次），支持按公众号筛选、暗色模式；手机连同一个 Wi-Fi 直接开 `http://<电脑IP>:8799/`。`watch` 里如果配了 `notify.webhook`，新推文会自动推企业微信/飞书/钉钉/Server酱/Bark/ntfy（按 URL 域名自动识别格式）。

### 3. 只看某一篇 / 解析别处保存的页面

```bash
python3 scripts/wxradar.py article "https://mp.weixin.qq.com/s/xxxx"   # 正文 + 摘要 + 要点
python3 scripts/wxradar.py article b352ca664858                         # 也可以用 digest 里的 id
python3 scripts/wxradar.py from-html "D:\saved\page.html"               # 解析本地保存的页面/搜索结果页
```

`from-html` 是万能后门：任何智能体、任何机器，只要能拿到页面的 HTML（浏览器另存、`web_fetch`、RSS 抓回来的 XML），就能离线解析出标题/正文/时间，不依赖本机网络。传一个目录就把里面所有 `.html/.htm/.mhtml` 一起解析：

```bash
python3 scripts/wxradar.py from-html "D:\saved\公众号页面"    # 整个文件夹一起
```

### 4. 只验证 `biz` 对不对（免 cookie）

```bash
python3 scripts/wxradar.py --config my.json fetch   # accounts[].source 设成 "homepage"
```

`homepage` 走 `mp.weixin.qq.com/mp/homepage?__biz=…`，不用 cookie、不会被弹验证，但里面是合集里排好序的旧文。**它的意义是：证明这个 `__biz` 是这个号、且本机网络通微信**。别把它的结果当"最新推文"报给用户。

### 5. 挂机盯新推文（微信客户端那条）

```bash
py -3 scripts\wxradar.py --config wx.json watch --interval 300
py -3 scripts\wxradar.py --config wx.json serve --port 8799
```

`watch` 每 5 分钟重拍一次微信窗口，新卡片进库、打印、可选推送 webhook；`serve` 起的看板 60 秒自刷，和微信开不开无关（看板读的是 `data/feed.json`）。配合 `focus` 关注词，新推文里命中「选课/报名/截止/考试」的会在 digest 顶部单列一块并标 ★。

### 5.5 看门狗 + 桌面按钮（用户躺着看的那个形态）

```bash
py -3 scripts\wechat_autopilot.py --install-autostart    # 开机自启，pythonw 无控制台
py -3 scripts\open_radar.py --install-button             # 桌面 / 开始菜单建「公众号推文雷达」按钮
```

- `wechat_autopilot.py` 盯 `Weixin.exe` 和 agent 自己的进程（默认 `Weixin.exe,DeepSeek Harness.exe`，逗号分隔）。**任何一个从"没开"变成"开着"就抓一轮**；一直开着就每 `--interval`（默认 600s）补一轮；都关了就安静等着。全程 `CREATE_NO_WINDOW` + 不抢焦点 + 不还原最小化窗口。
- `open_radar.py`（按钮）做三件事：端口没开就把 `serve` 拉起来（pythonw）→ 后台补跑一次 `fetch`（用户不用等）→ 用默认浏览器打开 `http://127.0.0.1:8799/`。
- 日志：`data/autopilot.log`（规律）、`data/button.log`（按钮起不来时才有）。
- 不想要了：`--remove-autostart` 删自启；桌面按钮直接删快捷方式。

## 摘要怎么来的

默认 `summary.mode = "local"`：纯本地抽取式，把正文按句子切开、给含「通知/报名/截止/时间/地点/对象/要求」等线索词的句子加权，取前几句拼到 220 字以内，再单独抽要点。不联网、不花钱、不会胡编。

想要生成式摘要（更适合写日报口吻）就切 API，任意 OpenAI 兼容端点：

```bash
export WXRADAR_API_BASE="https://api.deepseek.com/v1"
export WXRADAR_API_KEY="sk-..."
export WXRADAR_API_MODEL="deepseek-chat"
# config.json 里 "summary": { "mode": "api" }
```

API 失败会自动退回 local，不会让整轮抓取失败。

## 加号 / 改号

号都写在 `config.json` 的 `accounts` 里，每项字段：

| 字段 | 说明 |
|---|---|
| `name` | 展示名，可自己起 |
| `sogou` | 搜狗微信里搜的名字（通常和专业名一致） |
| `biz` | 公众号 `__biz`，从任意一篇它的文章 URL 里取，最稳的标识 |
| `openid` | 搜狗 gzh 页里的 openid，`discover` 会自动补 |
| `rss` | 现成的 RSS 地址（RSSHub / wechat2rss 之类），配了优先走它 |
| `tag` | 分类，看板里用来分组 |

补标识：

```bash
python3 scripts/wxradar.py discover --account 航大青年     # 搜狗搜一遍，把 openid/biz 写回 config
```

新机器上第一次跑 `init` 会生成一份带这 5 个号的默认配置。

## 不依赖微信客户端

全程是 HTTP + RSS + HTML 解析，**电脑上的微信关着、甚至没装，都能正常抓**。只有 `mp_profile` 那条路的 Key 得从微信客户端抓一次包拿到（而且几小时过期），属于"取凭据"的操作，不是运行时依赖。所以别要求用户"先把微信打开"。

## 硬性规矩

1. **不许编**。抓不到就说抓不到，并告诉用户是哪个源、什么症状（验证码？超时？空页？），给出下一步（体检、填 cookie、换 RSS）。永远不要拿旧数据冒充新推文。
2. **时间用相对说法**。digest 里已是「1 天前」这种，直接沿用；用户问具体日期再换算绝对时间（时区 Asia/Shanghai）。
3. **一条推文只报一次**。去重靠 `key`（`__biz:mid:idx`，退化到 `/s/<id>`，再退化到去参 URL，再退化到标题哈希），store 会持久化，重复跑 `fetch` 不会重复报。
4. **别把 store.json 晾出去**。`serve` 只白名单放行 `dashboard.html` 和 `feed.json`，别改成目录列表。
5. **正文抓取有配额**。`article_fetch.max_per_run` 默认每轮最多抓 6 篇正文，为了不触发微信风控；列表级摘要够用就别调大。

## 文件

- `scripts/wxradar.py`：全部逻辑，纯标准库，Python 3.8+，Windows/macOS/Linux 通吃
- `scripts/weixin_ocr.ps1`：微信窗口截图 + Windows OCR（仅 Windows；必须存成 UTF-8 **BOM**，PowerShell 5.1 才认中文）
- `scripts/wechat_autopilot.py`：看门狗，微信/agent 一启动就后台抓一轮
- `scripts/open_radar.py`：桌面那个「公众号推文雷达」按钮（起看板 + 补抓 + 开浏览器）
- `references/sources.md`：五个数据源的机制、怎么拿 cookie/`__biz`、各源失效症状与修法，附实测对照表
- `references/portable.md`：换机器、换智能体（Claude Code / Codex / 别的 DSH 会话）、没有 Python 时怎么用
- `tests/fixtures/` + `selftest`：离线自检（17 组），改完代码先 `python3 scripts/wxradar.py selftest`
