# 换机器、换智能体怎么用

这个 skill 的目标是**整套东西能整包搬走**：`scripts/` 里是纯标准库 Python，没有第三方依赖，没有外部服务账单，`config.json` 和 `data/` 都在 skill 目录内。所以「搬走」= 复制一个文件夹。

## 一、装到本机

```powershell
# Windows
powershell -ExecutionPolicy Bypass -File install.ps1
```
```bash
# macOS / Linux
sh install.sh
```

脚本会做三件事：把整个目录复制到 `~/.dsh/skills/wechat-mp-radar`（已存在则先备份）、跑一遍 `selftest` 确认没坏、打印一次 `doctor` 让你看当前网络下哪个源是通的。

也可以手动装，效果一样：

```bash
cp -r wechat-mp-radar ~/.dsh/skills/
python3 ~/.dsh/skills/wechat-mp-radar/scripts/wxradar.py selftest
```

**不要**只复制 `SKILL.md`——`references/` 和 `scripts/` 是它的手脚。

### 装的时候默认不常驻

`install.ps1` 默认只放文件，**不开机自启、不起后台进程**。用的时候手动跑 `fetch` / `serve` / 点桌面按钮即可，跑完就结束，不占内存。

### 想让它在别人电脑上自动跑

对方机器上加一个开关就行（同一个脚本，一个参数的事）：

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1 -Autostart
```

这个参数会做三件事，装完立刻生效：

1. 在启动目录建快捷方式：登录后自动跑看门狗（`pythonw`，无控制台窗口）；
2. 看门狗盯 `Weixin.exe` 和 `DeepSeek Harness.exe`，**任何一个启动就抓一轮**，之后每 10 分钟补一轮；
3. 在桌面和开始菜单建「公众号推文雷达」按钮，点开就是看板。

不想要了（对方也可能想关掉）：

```powershell
py -3 "<安装目录>\scripts\wechat_autopilot.py" --remove-autostart   # 取消自启
Get-Process pythonw | Stop-Process -Force                            # 立刻停掉
# 桌面/开始菜单那两个 .lnk 直接删
```

Linux / macOS 没有这条链路（微信客户端截图那条源本来就只在 Windows 有效），那边用 cron：

```bash
*/10 * * * * cd ~/.dsh/skills/wechat-mp-radar && python3 scripts/wxradar.py fetch >/dev/null 2>&1
```


## 二、换到别的智能体

同一个 `SKILL.md` 格式在多数支持 skill 的 agent 上都认（YAML frontmatter + 正文）。放对目录即可：

| 智能体 | 放哪 |
|---|---|
| DSH（本家） | `~/.dsh/skills/wechat-mp-radar/` |
| Claude Code | `~/.claude/skills/wechat-mp-radar/`（或项目内 `.claude/skills/`） |
| 其他 agent | 放到它能读到的任意目录，在它的系统提示/规则里加一句「技能目录：<路径>」 |

如果对方不支持 skill 自动发现，**直接把下面这段丢给它**，它就能干活：

```
你有一个本地工具目录：<路径>/wechat-mp-radar
- 用法说明读 <路径>/wechat-mp-radar/SKILL.md
- 想抓新推文：py -3 <路径>/wechat-mp-radar/scripts/wxradar.py fetch 然后 digest
- 数据源出问题先跑 doctor，排障看 references/sources.md
- 抓不到就如实报告哪个源失败，不许编标题
```

有浏览器工具的智能体（DSH 的 `browser_*`、Playwright、Puppeteer 之类）还能走另一条路：用自己的浏览器打开公众号历史页/搜狗搜索页，把 HTML 交给 `from-html` 解析——这样连 cookie 都不用配。

## 三、没有 Python 的机器

`scripts/wxradar.py` 需要 Python 3.8+。万一对方机器真没有：

1. Windows 装 Python 最省事的办法是 `winget install Python.Python.3.12`，或者从应用商店装。
2. 完全不能装东西时，退化成**纯 agent 流程**：用它的联网工具直接抓页面，人工读、人工总结。这时 `SKILL.md` 里的硬性规矩（不编造、去重、相对时间、只报一次）依然适用，只是少了自动去重和看板。

零依赖也能用的部分：`references/sources.md` 的所有 URL 形态和排障判断、`from-html` 能认的页面类型——agent 自己照着解析也行。

## 四、迁移已读状态

`data/store.json` 记着「哪些推文已经报过」。搬机器时把它和 `config.json` 一起带走，就不会重复推送：

```bash
# 老机器导出（其实就是复制两个文件）
cp config.json data/store.json  /u盘/radar-backup/
# 新机器放回 skill 目录
```

想多台机器共用一份状态，把 `--config` / `--data` 指到网盘同步目录：

```bash
python3 scripts/wxradar.py --config D:/Sync/radar/config.json --data D:/Sync/radar/data fetch
```

## 五、定时跑（不用一直开窗口）

Windows 计划任务，每 10 分钟抓一轮并把新推文写进日志：

```powershell
$act = New-ScheduledTaskAction -Execute "py" `
  -Argument "-3 C:\Users\<你>\.dsh\skills\wechat-mp-radar\scripts\wxradar.py fetch --limit 5"
$trg = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 10)
Register-ScheduledTask -TaskName "wxradar" -Action $act -Trigger $trg
```

macOS / Linux 用 cron：

```cron
*/10 * * * * /usr/bin/python3 $HOME/.dsh/skills/wechat-mp-radar/scripts/wxradar.py fetch >/dev/null 2>&1
```

想推送到手机：`config.json` → `notify.webhook` 填企业微信/飞书/钉钉机器人地址，或 Server酱 / Bark / ntfy 的 URL，格式引擎会自己认（看 `wxradar.py` 里的 `notify`）。

## 六、手机上直接看

```bash
python3 scripts/wxradar.py serve --port 8799
```

手机连同一个 Wi-Fi，开 `http://<电脑局域网IP>:8799/`。`serve` 只放行 `dashboard.html` 和 `feed.json` 两个文件，`store.json` 之类的内部文件对外是 404，把端口暴露在局域网里也不会漏配置。

## 七、安全提醒

`config.json` 里可能写着 sogou / mp 的 cookie，**别把它推到公开仓库**。要分享给别人就清空 `cookies` 这几项再发。
