#!/usr/bin/env python3
"""微信一打开就在后台抓一轮推文（静默，不弹窗、不抢焦点）。

用法：
    pythonw scripts/wechat_autopilot.py            # 静默常驻（推荐配合开机自启）
    py -3 scripts/wechat_autopilot.py --once       # 只跑一轮，方便调试
    py -3 scripts/wechat_autopilot.py --install-autostart    # 开机自启

它只做三件事：
1. 每 5 秒看一次微信进程在不在；
2. 从「不在」变成「在」的那一刻（也就是用户刚打开微信），等它加载完，跑一轮 fetch；
3. 结果写进数据目录（store.json / feed.json / latest.txt），可选推 webhook。

抓取由 wxradar.py 完成，本脚本不碰微信窗口、不点、不滚、不抢焦点。
"""
import argparse
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL_DIR = HERE.parent
PY = sys.executable
IS_WIN = os.name == "nt"

# 子进程都不要窗口（Windows 上 CREATE_NO_WINDOW = 0x08000000）
NOWIN = 0x08000000 if IS_WIN else 0


def log(data_dir: Path, msg: str):
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {msg}"
    print(line, flush=True)
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        with open(data_dir / "autopilot.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def proc_running(name: str) -> bool:
    """进程在不在。用 tasklist，带 CREATE_NO_WINDOW，绝不闪黑框。"""
    if not IS_WIN:
        out = subprocess.run(["pgrep", "-x", name.replace(".exe", "")],
                             capture_output=True, text=True)
        return out.returncode == 0
    try:
        r = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {name}", "/NH"],
                           capture_output=True, text=True, creationflags=NOWIN)
        return name.lower() in (r.stdout or "").lower()
    except Exception:
        return False


def run_radar(args: list, timeout: int = 180) -> tuple[int, str]:
    cmd = [PY, str(HERE / "wxradar.py")] + args
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           creationflags=NOWIN, encoding="utf-8", errors="replace")
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "抓取超时"
    except Exception as e:
        return 1, f"抓取没跑起来：{e}"


def do_round(cfg: str, data: str, data_dir: Path, tries: int, retry_sec: int):
    for i in range(1, tries + 1):
        code, out = run_radar(["--config", cfg, "--data", data, "fetch"])
        added = "共 0 条新推文"
        for line in (out or "").splitlines():
            if line.startswith("共 "):
                added = line
        if code == 0 and not out.strip().startswith("共 0"):
            log(data_dir, f"第 {i} 轮：{added.strip()}")
            code_j, js = run_radar(["--config", cfg, "--data", data, "digest", "--json"])
            if code_j == 0 and js.strip():
                try:
                    (data_dir / "latest.json").write_text(js, encoding="utf-8")
                except Exception:
                    pass
            code_d, txt = run_radar(["--config", cfg, "--data", data, "digest"])
            if code_d == 0 and txt.strip() and "没有新推文" not in txt:
                try:
                    (data_dir / "latest.txt").write_text(txt, encoding="utf-8")
                except Exception:
                    pass
            return True
        log(data_dir, f"第 {i} 轮：{added.strip() or '没抓通'}")
        if i < tries:
            time.sleep(retry_sec)
    return False


def install_autostart():
    if not IS_WIN:
        print("开机自启目前只做了 Windows。Linux/macOS 用 cron 或 systemd --user。")
        return 1
    startup = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup"
    startup.mkdir(parents=True, exist_ok=True)
    lnk = startup / "公众号推文雷达.lnk"
    # pythonw 没有控制台，配合快捷键 lnk，用户完全看不到窗口
    pyw = Path(PY)
    if pyw.name.lower() != "pythonw.exe":
        cand = pyw.with_name("pythonw.exe")
        if cand.exists():
            pyw = cand
    target = pyw
    args = f'"{HERE / "wechat_autopilot.py"}"'
    ps = (
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut('%s');"
        "$s.TargetPath='%s';$s.Arguments='%s';$s.WindowStyle=7;$s.Description='微信开就抓公众号推文';"
        "$s.Save()" % (lnk, target, args)
    )
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                   creationflags=NOWIN, check=False)
    print(f"已设开机自启：{lnk}")
    print(f"  目标：{target} {args}")
    print("  现在就想跑起来：双击那个快捷方式，或 pythonw scripts\\wechat_autopilot.py")
    return 0


def main():
    ap = argparse.ArgumentParser(description="微信打开时后台更新推文")
    ap.add_argument("--config", default=str(SKILL_DIR / "config.json"))
    ap.add_argument("--data", default=str(SKILL_DIR / "data"))
    ap.add_argument("--process", default="Weixin.exe,DeepSeek Harness.exe",
                    help="盯哪些进程，逗号分隔；任何一个从没开→开着，就抓一轮（调试可换 notepad.exe）")
    ap.add_argument("--warmup", type=int, default=20, help="微信起来后等几秒再抓，让它先加载完")
    ap.add_argument("--poll", type=int, default=5, help="每几秒看一次进程")
    ap.add_argument("--tries", type=int, default=3, help="一次打开最多试几轮")
    ap.add_argument("--retry-sec", type=int, default=60)
    ap.add_argument("--interval", type=int, default=600,
                    help="微信一直开着时，每隔多少秒补抓一轮；0 = 只在打开时抓")
    ap.add_argument("--once", action="store_true", help="立刻抓一轮就退出（调试）")
    ap.add_argument("--install-autostart", action="store_true")
    ap.add_argument("--remove-autostart", action="store_true")
    a = ap.parse_args()

    data_dir = Path(a.data)
    procs = [p.strip() for p in str(a.process).split(",") if p.strip()]
    if not procs:
        procs = ["Weixin.exe"]

    if a.install_autostart:
        return install_autostart()
    if a.remove_autostart:
        lnk = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup/公众号推文雷达.lnk"
        if lnk.exists():
            lnk.unlink()
            print(f"已移除：{lnk}")
        else:
            print("没找到自启快捷方式，本来就没装。")
        return 0
    if a.once:
        ok = do_round(a.config, a.data, data_dir, 1, 0)
        return 0 if ok else 1

    log(data_dir, f"看门狗起来了（盯 {', '.join(procs)}，每 {a.poll}s 一次）")
    was_running = any(proc_running(p) for p in procs)
    if was_running:
        log(data_dir, "已经在跑了，先补抓一轮")
        do_round(a.config, a.data, data_dir, 1, 0)
    last_run = time.time()
    while True:
        time.sleep(a.poll)
        live = [p for p in procs if proc_running(p)]
        running = bool(live)
        if running and not was_running:
            log(data_dir, f"{'、'.join(live)} 起来了，等 {a.warmup}s 再抓")
            time.sleep(a.warmup)
            do_round(a.config, a.data, data_dir, a.tries, a.retry_sec)
            last_run = time.time()
        elif running and a.interval > 0 and (time.time() - last_run) >= a.interval:
            do_round(a.config, a.data, data_dir, 1, 0)
            last_run = time.time()
        elif not running and was_running:
            log(data_dir, "微信和 agent 都关了，等下次打开")
        was_running = running


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
