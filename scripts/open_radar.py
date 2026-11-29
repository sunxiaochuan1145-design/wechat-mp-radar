"""「查看推文」按钮：确保看板服务在跑 → 后台补抓一轮 → 打开浏览器。

用 pythonw 双击运行，没有控制台窗口。桌面和开始菜单的快捷方式指向这个文件。
"""
import argparse
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL_DIR = HERE.parent
IS_WIN = os.name == "nt"
NOWIN = 0x08000000 if IS_WIN else 0


def pythonw() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        return str(exe)
    cand = exe.with_name("pythonw.exe")
    return str(cand) if cand.exists() else str(exe)


def port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


def ensure_server(port: int, data: str, idle_exit: int = 900) -> bool:
    if port_open(port):
        return True
    cmd = [pythonw(), str(HERE / "wxradar.py"), "--data", data,
           "serve", "--port", str(port)]
    if idle_exit > 0:
        cmd += ["--idle-exit", str(idle_exit)]   # 没人看就自己退出，不常驻
    subprocess.Popen(cmd, creationflags=NOWIN, close_fds=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(30):
        time.sleep(0.3)
        if port_open(port):
            return True
    return False


def refresh(data: str):
    """后台补抓一轮，用户不用等它。"""
    subprocess.Popen([pythonw(), str(HERE / "wxradar.py"), "--data", data, "fetch"],
                     creationflags=NOWIN, close_fds=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def open_url(url: str):
    if IS_WIN:
        os.startfile(url)          # 用默认浏览器（用户是 Edge）
    else:
        import webbrowser
        webbrowser.open(url)


def make_shortcuts(port: int) -> int:
    if not IS_WIN:
        print("快捷方式只做了 Windows；Linux/macOS 自己加个 .desktop / alias。")
        return 1
    script = Path(__file__).resolve()
    lnk_specs = [
        (Path(os.environ["USERPROFILE"]) / "Desktop" / "公众号推文雷达.lnk", "查看公众号推文（后台已抓好的）"),
        (Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/公众号推文雷达.lnk",
         "查看公众号推文"),
    ]
    for lnk, desc in lnk_specs:
        ps = (
            "$s=(New-Object -ComObject WScript.Shell).CreateShortcut('%s');"
            "$s.TargetPath='%s';$s.Arguments='\"%s\" --port %d';"
            "$s.WorkingDirectory='%s';$s.WindowStyle=7;$s.Description='%s';$s.Save()"
            % (lnk, pythonw(), script, port, SKILL_DIR, desc)
        )
        subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                        "-Command", ps], creationflags=NOWIN, check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print(f"已建按钮：{lnk}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="打开公众号推文看板")
    ap.add_argument("--data", default=str(SKILL_DIR / "data"))
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--no-refresh", action="store_true", help="只开看板，不补抓")
    ap.add_argument("--install-button", action="store_true", help="在桌面和开始菜单建按钮")
    a = ap.parse_args()

    if a.install_button:
        return make_shortcuts(a.port)

    if not a.no_refresh:
        refresh(a.data)
    if not ensure_server(a.port, a.data):
        log = Path(a.data) / "button.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(f"{time.strftime('%F %T')} 看板服务起不来（端口 {a.port}）\n",
                       encoding="utf-8")
        return 1
    url = f"http://127.0.0.1:{a.port}/"
    try:
        urllib.request.urlopen(url, timeout=3).read(64)
    except Exception:
        pass
    open_url(url)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
