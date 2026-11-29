# 数据源手册（公众号推文到底从哪来）

公众号没有公开接口。所有通道都建立在三种东西上：**账号标识（`__biz` / openid）**、**能代表"最近群发"的列表页**、**绕过风控的凭据（cookie / 干净 IP / 第三方代理）**。下面按「实现优先级」排，每条都写了怎么判断它挂了、怎么修。

引擎里对应四个适配器：`rss`、`sogou`、`mp_profile`、`from-html`，由 `config.json` 的 `source_order` 决定试的顺序（默认 rss → sogou → mp_profile）。`doctor` 会把每个号在每个源上的结果打出来。

---

## 0. 先看 `__biz`（最硬的标识）

`__biz` 就是公众号的身份证。任何一篇它的文章 URL 里都有：

```
https://mp.weixin.qq.com/s?__biz=MzA5NTAyODA2OQ==&mid=2651643188&idx=1&sn=...
                                  ^^^^^^^^^^^^^^^^^^ 这个
```

**怎么找**：用能出网的工具搜 `site:mp.weixin.qq.com <号名>`、或在微信里打开任意一篇、右键复制链接。实测 `web_search` 比必应/百度/360 都有效（必应不认引号会返一堆无关结果，百度返空 body）。

已核实的（2026 年 11 月）：

| 公众号 | `__biz` | 置信度 |
|---|---|---|
| 航大青年 | `MjM5NDI5MjE2NQ==` | 高（多次不同 `mid` 交叉验证） |
| 空管青年 | `MzA3MDgxNDgxMA==` | 高 |
| 中国民航大学 | `MzA5NTAyODA2OQ==` | 高 |
| 航大学工 | 未确认 | — |
| 中国民航大学教务处 | 未确认 | — |

> 网上流传的 `MzU0ODQ5MTg0OQ==`、`MjM5MTI0NzMzNA==` 归属不明；`MzkzMzY4MzY5MA==` 是学生个人号的，**不是**官方的，别写进 config。

拿到 `__biz` 之后：去重键更稳（不依赖 URL 形态）、`article` 能直接拼链接、`mp_profile` 源才可能用。没有它也能跑，靠搜狗和 RSS。

---

## 1. `rss`：有现成 feed 就用，最省事

只要 `accounts[i].rss` 非空，引擎直接拿它当第一优先源，解析 RSS 2.0 和 Atom 都行。

**能拿到 feed 的路子**（从稳到不稳）：

1. **wechat2rss 自建**（`wechat2rss.xlab.app`）：15 元/月 / 150 元/年，需要一个微信号托管授权。群发级延迟（均值约 6 小时，只抓群发不看自定义菜单），只返回最新 20 篇。feed 地址形如 `https://<你的域名>/feed/<40位sha1>.xml`。**目前唯一能稳定覆盖任意公众号的方案**，也是最省心的。
   - 它的公开免费实例只覆盖一个固定白名单，**里面没有任何中航大的号**（已逐条核对过），别浪费时间去找。
2. **RSSHub 自建**：`docs.rsshub.app` 里 `/wechat/*` 一族路由仍在维护，常见的有 `/wechat/sogou/:id`、`/wechat/wechat2rss/:id`、`/wechat/ce/:id`、`/wechat/ershicimi/:id`、`/wechat/mp/homepage/:biz/:hid/:cid`。官方把 sogou / ce / ershicimi / mp 都标了「反爬」，公共实例基本必挂，自建 + 住宅代理才有戏。
3. 别人搭好的第三方（次幂 cimidata 等）：能通就直接填 `rss`，通不了别纠结。

**挂了的表现**：`doctor` 里该号 `rss` 报 404 / 非 XML / 条目时间为空。feed 里没有 `pubDate` 也能用（引擎会退化成抓取时间），但会导致相对时间不准，最好换源。

---

## 2. `sogou`：搜狗微信，免费但对抗激烈

搜狗的微信垂直搜索是**按名字**列号的最好入口，不需要 `__biz`。

```
搜号列表：https://weixin.sogou.com/weixin?type=1&page=1&ie=utf8&query=<号名>
搜文章：  https://weixin.sogou.com/weixin?type=2&query=<号名>&tsn=&ft=&et=&interation=
该号最近群发页：https://weixin.sogou.com/gzh?openid=<openid>&ext=<ext>
还原真链：/link?url=<加密串>
```

流程：`type=1` 搜到号 → 拿结果里的 `open_id` 拼 `gzh?openid=` → 解析那页的最近 10 条 → 每条是 `/link?url=` 跳转，页面里用 JS 把 `href` 拆开再拼（`href.substr(a+n+parseInt(m)+b,1)` 这种），拼完才是 `mp.weixin.qq.com/s?...`。引擎的 `resolve_sogou_link` 就是干这个的，`discover` 命令会自动跑一遍并把 openid 写回 config。

**必须带的东西**：

- Cookie 至少 `SNUID`、`SUV`、`SUID`、`PHPSESSID`，而且**先用同一个 session 请求一次首页**把 cookie 种上，再发搜索请求。
- 请求间隔 **≥ 3 秒**，别并发。
- 被拦的判定：URL 里出现 `antispider`，或 HTML 正文出现「请输入验证码」。验证码图在 `weixin.sogou.com/antispider/util/seccode.php?tc=<毫秒时间戳>`，必须带 `Referer` 才能取到。

**实测现状（2026-11）**：`type=1` 和 `type=2` 都返回 HTTP 200，但**正文完全为空**——不是 403，是静默拒绝，说明机房/云 IP 被判成非浏览器流量。住宅 IP + 真实 cookie 才可能通。

**配 cookie**：`config.json` → `cookies.sogou`，填成 `SNUID=xxx; SUV=xxx; SUID=xxx; PHPSESSID=xxx;` 这样一整串（浏览器 F12 → Network → 任意 sogou 请求 → Copy as cURL，把 cookie 那段抠出来）。

---

## 3. `mp_profile`：直连微信，需要 cookie + Key

能拿到公众号后台那种「历史消息」列表：

```
https://mp.weixin.qq.com/mp/profile_ext?action=home&__biz=<biz>&scene=124&devicetype=...
https://mp.weixin.qq.com/mp/profile_ext?action=getmsg&__biz=<biz>&f=json&offset=0&count=10&...&key=<key>&pass_ticket=<...>
```

返回里有一句 `var msgList = {...}`，JSON 里 `list[].comm_msg_info.datetime` + `app_msg_ext_info.title/url/digest`，多图文的子条目在 `multi_app_msg_item_list`。引擎的 `parse_mp_msgs` 两种都吃。

**门槛高**：需要微信客户端里的 `key`、`pass_ticket`、`uin`，会过期（几小时），且现在大概率直接 302 到 `/mp/wappoc_appmsgcaptcha` 验证页。配置项是 `cookies.mp`（整串 cookie）和 `cookies.mp_key`。

**判定**：`doctor` 里该源报 captcha / 空 → 正常，说明这条路当前不通，回退到 rss 或 sogou。别反复重试，越试越黑。

---

## 3.7 拿到 mp 时间线（唯一能给出「按时间倒序的最新推文」的路）

实测 2026-11-29：只要凑齐 `uin` + `key` + `pass_ticket` 三样，`profile_ext` 会老老实实回 JSON，标题、`sendtime`（秒）、`content_url` 都是真的：

```json
{"ret":0,"bizinfo":{"nickname":"航大青年"},"msg_count":10,"can_msg_continue":1,
 "general_msg_list":"{\"list\":[{\"comm_msg_info\":{\"datetime\":...},\"app_msg_ext_info\":{\"title\":...,\"content_url\":...,\"multi_app_msg_item_list\":[...]}}]}"}
```

三个要点：

1. **`general_msg_list` 是被转义的一层字符串**，要再 `json.loads` 一次。多图文的附条在 `multi_app_msg_item_list` 里。引擎的 `parse_mp_profile_json` 已经处理。
2. **UA 必须是微信客户端自己的**（`MicroMessenger/7.0.20.1781 ... UnifiedPCWindowsWechat XWEB/26134`），普通浏览器 UA 会掉进验证页。
3. **`ret=-3 / errmsg=no session`**：`key` 是「为某个号建了会话」才生效的。同一个 key，点开过文章的号能读，没点开过的号报 `no session`。所以想读哪个号，先在微信里点开它任意一篇文章。

### key 怎么来：`scripts/grab_key.py`

key 只出现在微信客户端自己发出的 HTTPS 请求里，所以只能在本机做一次一次性 MITM：

```
py -3 scripts\grab_key.py --install-ca    # 生成 CA 并装进「当前用户 → 受信任的根证书」
py -3 scripts\grab_key.py --grab          # 把系统代理临时指到 127.0.0.1:8899，等你点开一篇文章
py -3 scripts\grab_key.py --status        # 看看现在这份 key 是谁的
py -3 scripts\grab_key.py --remove-ca     # 用完删掉（想再抓就再 --install-ca）
```

抓完立刻把系统代理还原成抓之前的值，`config.json` 里写入 `cookies.mp_uin / mp_key / mp_pass_ticket`。

- 只监听 `127.0.0.1`，只解密 `*.weixin.qq.com` / `*.qq.com`，其它 host 一律原样隧道。
- 抓不到多半是那几分钟微信没发公众号请求——点开一篇文章再试。
- key 几小时到一天就废；`doctor` 报 `no session` 或 `ret=-3` 就是该重抓了。
- 不想装 CA？那就只能走 `weixin`（读屏）或 `rss`。

---

## 3.5 `homepage`：不要 cookie 的公众号主页，能验证 `biz`

```
https://mp.weixin.qq.com/mp/homepage?__biz=<biz>&hid=1&cid=0&scene=124
```

返回 HTML，里面有一句 `var data={"appmsg_list":[{"title","link","digest","sendtime","author","cover"}...],"cate_list":[...]}`，`cate_list[*].appmsg_list` 是各个合集。`parse_mp_homepage` 把两处都吃掉、按 `sendtime` 倒序、顺带去掉 `#wechat_redirect`。

**它通不通很关键**：这条端点几乎不触发 WAF（实测在搜狗静默拦、文章页给空壳、`profile_ext` 弹验证的同一台机器上，它照样 200 给 43KB 正片）。所以它是**网络连通性 + `__biz` 正确性**的探针。

**但它不是"最新推文"**：`homepage` 给的是号主自己编排的合集，排在前面的是编好的旧文（实测航大青年返回的全是 2017 年的「一路向南」系列）。当 `accounts[].source = "homepage"` 用时，只拿来确认「这个 biz 是这个号」，别把结果当新推文报给用户。

---

## 3.6 `weixin`：读微信 PC 客户端的「公众号」页（截图 + OCR）

真实的最新推送只有两条路：官方 `mp/profile_ext`（要 Key，几小时过期）或者**微信客户端里那屏**。这条路免费、不需要 cookie、不需要 Key，代价是**微信得开着**且只能拿到标题。

机制（`scripts/weixin_ocr.ps1`）：

1. `Get-Process Weixin` → `MainWindowHandle`，`SetProcessDPIAware()` 之后 `GetWindowRect` 拿**物理像素**矩形（不调这个，150% 缩放下右半屏会被裁掉，时间戳全丢）。
2. `PrintWindow(hwnd, hdc, PW_RENDERFULLCONTENT=2)` 抓整窗。微信 4.x 是 Qt 自绘窗口（class `Qt51514QWindowIcon`），**UIA 完全读不到**（`FromHandle` 直接报「无法识别的错误」），所以只能像素级。
3. `Windows.Media.Ocr`（优先 zh-Hans-CN）识别，逐行输出 `{text,x,y,w,h}`，JSON 打到 stdout 和 `.weixin-ocr.json`。
4. Python 侧 `parse_weixin_cards` 按版面切卡片：以「常看的号」为面板锚点（左边是会话列表，第一行也是「号名：标题…」，不排掉会误判），号名行 → 右侧同水平带找时间 → 下面 24~95px、左对齐、字号更大的行是标题（`4 个朋友看过` 这类小字靠 `h<18` 过滤掉）。

已知边界：

- 只读屏，**不点击、不滚动**。卡片滚出可视区就抓不到；`watch` 轮询时每轮重拍。
- 标题是 OCR 出来的：号名和时间几乎零错，标题偶尔错 1~2 个字，长标题在卡片宽度处被截断（带 `…`）。没有原文链接。
- 「常看的号」图标行里也有号名（航大青年、中国民航大…），但它们下面没有标题行，会被自然过滤掉；如果哪天误判，先看 `-v` 打出来的行。
- 中文 OCR 引擎缺失时 `doctor` 会说 `no-ocr-engine`；去「设置 → 时间和语言 → 语言 → 中文(简体) → 语言选项」把「光学字符识别」勾上。
- 微信 4.x 的本地库是 SQLCipher 加密的（`db_storage/contact/contact.db` 头部不是 `SQLite format 3`），`msg/` 里也没有缓存的 html，所以**别指望从磁盘读**，只能读屏。

---

## 4. `from-html`：万能兜底，不依赖任何网络

把任何页面存成 HTML（浏览器 Ctrl+S、`web_fetch` 的返回、RSS 抓下来的 XML），交给：

```bash
python3 scripts/wxradar.py from-html page.html          # 打印解析结果
python3 scripts/wxradar.py from-html page.html --json   # 结构化
```

能认：文章页（`msg_title` / `nickname` / `ct` / `js_content`）、搜狗搜索结果页、搜狗 gzh 列表页、mp `profile_ext` 页、RSS/Atom。**这也是"其他智能体"场景的核心**：别的 agent 只要能取到网页，就能把 HTML 丢进来让本引擎解析，不需要它自己会写解析器。

---

## 5. 排障速查

| 症状 | 原因 | 处理 |
|---|---|---|
| 所有源都 `ok` 但 0 条 | 这些号确实没发新推文 | 正常，用 `digest --all` 看历史 |
| sogou 返回 200 空正文 | IP 被判非浏览器 | 换住宅网络、配 cookie、或改用 rss |
| sogou 输出「返回空页（HTTP 200 但无内容）」 | 静默拦：不给 403，只给一张空白页 | 同上一行。脚本用 `sogou_verdict()` 现场判定，不会把"被拦"报成"没这个号" |
| sogou 出现 `antispider` | 触发验证码 | 停手 ≥10 分钟，配 cookie 降频 |
| mp 302 到 `wappoc_appmsgcaptcha` | WAF | 换 IP / 用短链也没用，直接放弃该源 |
| RSS 有标题没时间 | feed 缺 `pubDate` | 换源，或接受抓取时间 |
| 摘要只有标题重复 | 列表页没给 `digest`，正文也没抓 | 调大 `article_fetch.max_per_run`，或单独跑 `article <url>` |
| 同一篇报两次 | URL 形态不同导致去重键不同 | 确认 `biz` 已填（`__biz:mid:idx` 是最稳的键） |
| `weixin` 全报「窗口里没看到某号的卡片」 | 微信没开 / 没停在「公众号」页 / 那个号此刻不在信息流可视区 | 切到「公众号」页、滚到最上面；它一旦发新文，卡片就出现在顶部 |
| `weixin` 报 `no-ocr-engine` | 系统没装中文 OCR | 设置 → 时间和语言 → 语言 → 中文(简体) → 语言选项 → 勾「光学字符识别」 |
| `weixin` 标题少字/有错字 | OCR 在卡片宽度处截断 | 正常现象，dated 和号名是准的；别把标题当原文引用 |

## 6. 风控红线

- 单号单轮 ≤ 10 条、正文抓取 ≤ 6 篇（默认值，别随意调大）。
- 两轮之间至少几十秒，`watch` 默认 300 秒就是为这个。
- 任何源出现验证码/captcha，**当轮立刻放弃该源**，不要重试——重试只会让封得更久。

## 7. 实测对照表（2025-11-29，中国民航大学校园网 + 家庭宽带各测一轮）

同一个 IP 上各端点真实表现，判断"到底是被拦还是没内容"时照着对：

| 端点 | HTTP | 拿到的东西 | 结论 |
|---|---|---|---|
| `baidu.com` 首页 | 200 | 726 KB | 网通 |
| `mp.weixin.qq.com/` 首页 | 200 | 67 KB | 网通 |
| `mp.weixin.qq.com/s?__biz=…&mid=…&idx=…&sn=…` | 200 | 17–32 KB，但**没有** `js_content`/`msg_title`，只剩「视频/小程序/赞/在看」壳 | 文章页被降级成空壳，正文抓不到 |
| `mp/profile_ext?action=home&__biz=…` | 200 | 2 KB，`<title>验证</title>` | 弹验证 |
| `mp/homepage?__biz=…&hid=1` | 200 | 43 KB，`var data` 完整 | **通**，但内容是旧合集 |
| `weixin.sogou.com/weixin?type=1&query=…` | 200 | **0 字节** | 静默拦（换手机 UA、塞 SNUID/SUV/SUID cookie 都一样） |
| `weixin.sogou.com/gzh?openid=…` | 200 | 空 | 静默拦 |
| `www.baidu.com/s?wd=site:mp.weixin.qq.com …` | 200 | 首测 865 KB / 20 条 mp 链接；再过几分钟变 2.6 KB | 前几次能用，随后转反爬，不可靠 |
| `m.baidu.com/s?word=…` | 200 | 1.4 KB「百度安全验证」 | 拦 |
| `bing.com/search?q=…&format=rss` | 200 | 3.5 KB 合法 RSS，**0 条 mp 链接** | 必应不索引 mp 文章 |
| `so.toutiao.com` / `so.com` / `quark.sm.cn` | 200 | 大页面但 0 条 mp 链接 | 结果靠 JS 渲染，静态抓不到 |
| `wechat2rss.bestblogs.dev` | 200 | 765 B 前端壳 | 要 API，见第 1 节 |
| `rsshub.app` | 超时 | — | 公共实例被墙/限流 |

**这张表的用法**：用户说"抓不到"时，先按表对症状。如果 `mp/homepage` 也 200 有内容，说明网通、`biz` 对，问题在"找最新"这一层，那就只剩两条路——`rss`（wechat2rss 自建/托管）或 `mp_profile`（抓 Key）。如果连 `mp/homepage` 都空白，那是整台机器的网络出口问题，换手机热点再试。

**已知不可行、别再试的**：百度/必应/360/头条的 `site:mp.weixin.qq.com` 找新文（要么不索引要么反爬）、`mp` 文章页直抓正文（空壳）、搜狗换 UA/换 cookie 绕静默拦（同 IP 一律空）。
