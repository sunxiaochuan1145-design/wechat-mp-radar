# wechat-mp-radar · 微信公众号推文雷达

盯住几个微信公众号，有新推文就抓下来、去重、就地摘要，输出可读清单、日报，或者挂一个本地实时看板。

为「中国民航大学的几个校园号」写的，但任何一个号都能用：改 `config.json` 里的 `name` / `biz` 就行。

```
航大青年  ·  中国民航大学  ·  空管青年  ·  航大学工  ·  中国民航大学教务处
```

## 它解决什么

微信公众号没有公开的「按时间线取最新推文」接口，网页端还被三层风控挡着（搜狗静默拦、文章页给空壳、`profile_ext` 弹验证）。这个工具把能用的路都做成可替换的**数据源**，谁通走谁，并且在拿到真实推文后给出：

- 准确的标题、发布时间、`mp.weixin.qq.com` 原文链接
- 就地摘要（抽取式，本地跑，不联网、不花钱；也可选 OpenAI 兼容接口）
- 要点提取：时间 / 地点 / 报名 / 截止 / 名额 / 主讲
- 关注词命中（选课、考试、报名、截止、讲座、招聘、成绩、奖学金、放假、停课）

## 六种数据源

| 源 | 拿到什么 | 前提 |
|---|---|---|
| `mp_profile` | **真·最新时间线**，标题/时间/链接都准，可翻页 | 需要 `mp_uin` + `mp_key` + `mp_pass_ticket`（见下） |
| `homepage` | 号主编排的合集，多半是旧文 | 只要 `__biz`，用来校验 biz 对不对 |
| `weixin` | 微信 PC 客户端「公众号」页读屏（截图 + Windows OCR） | 微信开着、停在「公众号」页；只有标题，没有链接 |
| `sogou` | 搜狗微信搜索结果 | 常常被静默拦（200 但 0 字节） |
| `rss` | 任何 RSS/Atom 源 | 号本身得有 feed（企业号、RSSHub 之类） |
| `from-html` | 你导出的页面 | 什么都不需要，纯离线解析 |

`config.json` 里可以给每个号单独指定 `source`，也可以让它按 `source_order` 依次尝试。

## 快速开始

需要 Python 3.9+（只用标准库，不用装依赖）。

```powershell
# Windows
powershell -ExecutionPolicy Bypass -File install.ps1
```

```bash
# macOS / Linux
./install.sh
```

装完先自检、再体检：

```bash
py -3 scripts/wxradar.py selftest     # 离线自检，18 组断言，不联网
py -3 scripts/wxradar.py doctor       # 逐个号试数据源，告诉你哪个通、哪个被拦
py -3 scripts/wxradar.py fetch        # 抓一轮，写进 data/
py -3 scripts/wxradar.py digest       # 把没读过的推文打成 Markdown
py -3 scripts/wxradar.py report --days 7 --out 周报.md
py -3 scripts/wxradar.py serve --port 8799   # 本地看板，60 秒自动刷新
```

## 拿到「真·最新时间线」（`mp_profile`）

这是唯一能给出准确标题 + 时间 + 链接的免费路子。思路：微信 PC 客户端自己会发带 `key` 的请求，截一次就能复用几分钟。

```bash
py -3 scripts/grab_key.py --install-ca   # 生成并信任一张本地 CA（只给本地 MITM 用）
py -3 scripts/grab_key.py --grab         # 起监听 → 你在微信里点开任意一篇该号的文章 → 自动抓 key 并立刻抓一轮
py -3 scripts/grab_key.py --status       # 看三件套有没有、还新不新
py -3 scripts/grab_key.py --remove-ca    # 用完把 CA 删掉
```

要点：

- `grab` 期间**点开哪个号的文章，就为哪个号建会话**——想读 A 号就点 A 号的文章。
- key 几分钟就过期，过了就重抓；`doctor` 会明确告诉你「no session，重抓」。
- CA 只用于本机 `127.0.0.1` 的 MITM，抓完立刻删掉，别留着。

## 微信客户端读屏（`weixin`）

微信 4.x 是 Qt 自绘窗口，UI Automation 读不到，只能像素级：

1. `WeChat` 窗口 `PrintWindow` 截图（`PW_RENDERFULLCONTENT`，先 `SetProcessDPIAware` 否则 150% 缩放会裁掉右半屏）
2. `Windows.Media.Ocr`（`zh-Hans-CN`）识别，2 倍放大后识别率明显更高
3. 按版面切卡片：号名 → 右侧相对时间 → 下方大字号标题，`4 个朋友看过` 这类小字靠行高过滤

代价是只有标题、没有链接，长标题会被卡片宽度截断。适合「先知道有没有更新」，要原文还得走 `mp_profile`。

## 挂机 / 后台

```bash
# 微信或 agent 一起来就自动抓一轮，平时每 10 分钟补一轮（不弹窗、不抢焦点）
py -3 scripts/wechat_autopilot.py --process "Weixin.exe,DeepSeek Harness.exe"
py -3 scripts/wechat_autopilot.py --install-autostart    # 开机自启（默认不装）
py -3 scripts/open_radar.py --install-button             # 在桌面放一个「公众号推文雷达」按钮
```

默认**不会**在别人机器上偷偷常驻：`install.ps1` 不加 `-Autostart` 就只在桌面留一个按钮，点一下才起服务（`serve --idle-exit 900`，15 分钟没人看自动退）。

## 当 skill 用

`SKILL.md` 就是 skill 说明书，支持 skill 的 agent（Claude Code、DeepSeek Harness 等）把它放进技能目录即可：

- `~/.dsh/skills/wechat-mp-radar`（DeepSeek Harness）
- `~/.claude/skills/wechat-mp-radar`（Claude Code）

不支持 skill 的 agent，把 `references/portable.md` 里的纯文本提示词片段丢给它就行。

## 隐私

- `config.json` 里会存 `mp_key` / `mp_pass_ticket` / 微信 cookie，**已写进 `.gitignore`，千万不要提交**。仓库里只放 `config.example.json`（全部凭据留空）。
- `data/` 是抓下来的推文和看板数据，同样不提交。
- 看板服务只监听本机、只暴露 `dashboard.html` 和 `feed.json`，`store.json` / `config.json` 一律 404。

## 已知边界

- 微信 4.x 的本地库是 SQLCipher 加密的（`db_storage/contact/contact.db` 头部不是 `SQLite format 3`），`msg/` 里也没有缓存 html，所以**别指望从磁盘读**。
- 搜狗那条路在本机 IP 上基本是「200 + 0 字节」静默拦，塞 cookie 也未必管用。
- mp 文章页直接抓正文常拿到 17–32 KB 空壳（没有 `js_content`），摘要因此会退回 RSS/搜索里的 digest，或者只靠标题。

## License

MIT
