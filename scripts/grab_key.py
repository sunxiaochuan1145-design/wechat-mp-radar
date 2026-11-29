"""从微信 PC 客户端里抓一次 mp 的 key / pass_ticket / uin，写进 config.json。

mp 的「最近推文」接口（mp/profile_ext）只认微信客户端自己的 key，而 key 只会
出现在客户端发出的 HTTPS 请求里。所以要本地做一次一次性的 MITM：

  1) 生成一张本地 CA（只存本机，7 天过期，随时可以删）
  2) 把系统代理临时指到 127.0.0.1:<port>
  3) 你在微信里点开任意一篇公众号文章
  4) 抓到 key 就写进 config.json，并立刻把系统代理恢复原样

用法：
  py -3 scripts\\grab_key.py --install-ca     # 装 CA 到「当前用户→受信任的根证书」
  py -3 scripts\\grab_key.py --grab           # 抓（180 秒内点开一篇文章）
  py -3 scripts\\grab_key.py --remove-ca      # 用完删掉 CA
  py -3 scripts\\grab_key.py --status         # 看现有 key 还有没有、属于谁

只在本机 127.0.0.1 监听，不往外发任何东西。
"""
import argparse
import datetime
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import select

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
MITM_DIR = os.path.join(SKILL, ".mitm")
CA_KEY = os.path.join(MITM_DIR, "ca.key")
CA_PEM = os.path.join(MITM_DIR, "ca.pem")
CA_CER = os.path.join(MITM_DIR, "ca.cer")
CONFIG = os.path.join(SKILL, "config.json")

LEAF_CACHE = {}
LEAF_LOCK = threading.Lock()
FOUND = {}
FOUND_LOCK = threading.Lock()
SEEN_BIZ = []
SEEN_LOCK = threading.Lock()

REG = r"Windows Registry Editor"
IS_WIN = os.name == "nt"


# ---------- 系统代理 ----------

def reg_read(name):
    out = subprocess.run(["reg", "query",
                          r"HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings",
                          "/v", name], capture_output=True, text=True, errors="replace")
    m = re.search(r"REG_\w+\s+(.+?)\s*$", out.stdout or "", re.M)
    return m.group(1) if m else ""


def reg_write(name, kind, value):
    subprocess.run(["reg", "add",
                    r"HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings",
                    "/v", name, "/t", kind, "/d", str(value), "/f"],
                   capture_output=True, text=True)


def proxy_snapshot():
    return {"enable": reg_read("ProxyEnable"), "server": reg_read("ProxyServer"),
            "override": reg_read("ProxyOverride")}


def proxy_set(port):
    reg_write("ProxyServer", "REG_SZ", "127.0.0.1:%d" % port)
    reg_write("ProxyEnable", "REG_DWORD", "1")


def proxy_restore(snap):
    try:
        reg_write("ProxyServer", "REG_SZ", snap.get("server") or "")
        if snap.get("override"):
            reg_write("ProxyOverride", "REG_SZ", snap["override"])
        reg_write("ProxyEnable", "REG_DWORD", "1" if snap.get("enable") == "1" else "0")
    except Exception as e:
        print("  警告：系统代理没恢复成原样（%s），手动看一眼 Internet 选项" % e)


# ---------- CA ----------

def gen_ca():
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    import datetime as dt

    os.makedirs(MITM_DIR, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "wxradar-local-mitm")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=7))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    open(CA_KEY, "wb").write(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption()))
    open(CA_PEM, "wb").write(cert.public_bytes(serialization.Encoding.PEM))
    open(CA_CER, "wb").write(cert.public_bytes(serialization.Encoding.DER))
    return CA_CER


def install_ca():
    if not os.path.exists(CA_CER):
        gen_ca()
    r = subprocess.run(["certutil", "-user", "-addstore", "Root", CA_CER],
                       capture_output=True, text=True, errors="replace")
    ok = r.returncode == 0
    print(("CA 已装进「当前用户 → 受信任的根证书」" if ok else "装 CA 失败：") + ("" if ok else (r.stderr or r.stdout)))
    print("  用完之后记得：py -3 scripts\\grab_key.py --remove-ca")


def remove_ca():
    subprocess.run(["certutil", "-user", "-delstore", "Root", "wxradar-local-mitm"],
                   capture_output=True, text=True)
    for p in (CA_KEY, CA_PEM, CA_CER):
        try:
            os.remove(p)
        except OSError:
            pass
    print("CA 已从证书存储里删除，本地文件也清了。")


# ---------- MITM ----------

def leaf_for(host):
    with LEAF_LOCK:
        if host in LEAF_CACHE:
            return LEAF_CACHE[host]
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        import datetime as dt

        ca_key = serialization.load_pem_private_key(open(CA_KEY, "rb").read(), password=None)
        ca_cert = x509.load_pem_x509_certificate(open(CA_PEM, "rb").read())
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = dt.datetime.now(dt.timezone.utc)
        cert = (x509.CertificateBuilder()
                .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
                .issuer_name(ca_cert.subject)
                .public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - dt.timedelta(days=1))
                .not_valid_after(now + dt.timedelta(days=7))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
                .sign(ca_key, hashes.SHA256()))
        safe = host.replace("*", "_")
        kp = os.path.join(MITM_DIR, "_leaf_%s.pem" % safe)
        cp = os.path.join(MITM_DIR, "_leaf_%s.crt" % safe)
        for path, data in ((kp, key.private_bytes(serialization.Encoding.PEM,
                                                  serialization.PrivateFormat.TraditionalOpenSSL,
                                                  serialization.NoEncryption())),
                           (cp, cert.public_bytes(serialization.Encoding.PEM))):
            tmp = path + ".tmp"
            open(tmp, "wb").write(data)
            os.replace(tmp, path)
        LEAF_CACHE[host] = (cp, kp)
        return cp, kp


def read_head_exact(sock):
    """一字节一字节读到 CRLFCRLF：CONNECT 之后紧接着就是 TLS ClientHello，多读就废。"""
    buf = b""
    while not buf.endswith(b"\r\n\r\n"):
        ch = sock.recv(1)
        if not ch:
            return None
        buf += ch
        if len(buf) > 65536:
            return None
    return buf


def scan(head):
    """从请求行里抠 uin / key / pass_ticket，抠到就记下来。"""
    text = head.decode("utf-8", "replace")
    first = text.split("\r\n")[0]
    if "mp.weixin.qq.com" not in text and "mp.weixin.qq.com" not in first:
        return
    q = {}
    for k in ("uin", "key", "pass_ticket", "__biz"):
        m = re.search(r"[?&]%s=([^&\s]+)" % k, first)
        if m:
            q[k] = m.group(1)
    if q.get("key") and q.get("uin"):
        with FOUND_LOCK:
            FOUND.update(q)
            FOUND["found_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if q.get("__biz"):
        biz = q["__biz"].replace("%3D", "=").replace("%3d", "=")
        with SEEN_LOCK:
            if biz not in [b for b, _ in SEEN_BIZ]:
                SEEN_BIZ.append((biz, datetime.datetime.now().strftime("%H:%M:%S")))


def mitm_conn(conn, host, port):
    conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(*leaf_for(host))
    try:
        tls = ctx.wrap_socket(conn, server_side=True)
    except Exception:
        conn.close()
        return
    try:
        while True:
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = tls.recv(4096)
                if not chunk:
                    return
                buf += chunk
            head, _, rest = buf.partition(b"\r\n\r\n")
            scan(head)
            out = ssl.create_default_context()
            out.check_hostname = False
            out.verify_mode = ssl.CERT_NONE
            up = out.wrap_socket(socket.create_connection((host, port), timeout=15),
                                 server_hostname=host)
            up.sendall(head + b"\r\n\r\n" + rest)
            while True:
                r, _, _ = select.select([up, tls], [], [], 30)
                if not r:
                    break
                for s in r:
                    data = s.recv(65536)
                    if not data:
                        raise ConnectionError("eof")
                    (tls if s is up else up).sendall(data)
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def tunnel(conn, host, port):
    try:
        up = socket.create_connection((host, port), timeout=10)
    except Exception:
        conn.close()
        return
    conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
    try:
        while True:
            r, _, _ = select.select([conn, up], [], [], 120)
            if not r:
                return
            for s in r:
                data = s.recv(65536)
                if not data:
                    return
                (up if s is conn else conn).sendall(data)
    except Exception:
        pass
    finally:
        conn.close()
        up.close()


def handle(conn):
    try:
        head = read_head_exact(conn)
        if not head:
            conn.close()
            return
        line = head.split(b"\r\n")[0].decode("latin-1", "replace")
        parts = line.split()
        if len(parts) < 2 or parts[0].upper() != "CONNECT":
            conn.close()
            return
        host, _, port = parts[1].partition(":")
        port = int(port or 443)
        if host.endswith("weixin.qq.com") or host.endswith("qq.com"):
            mitm_conn(conn, host, port)
        else:
            tunnel(conn, host, port)
    except Exception:
        try:
            conn.close()
        except Exception:
            pass


def serve(port):
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(100)
    while True:
        try:
            c, _ = srv.accept()
        except OSError:
            return
        threading.Thread(target=handle, args=(c,), daemon=True).start()


def save_key(found):
    cfg = {}
    if os.path.exists(CONFIG):
        try:
            cfg = json.loads(open(CONFIG, encoding="utf-8-sig").read())
        except Exception:
            cfg = {}
    ck = cfg.setdefault("cookies", {})
    ck["mp_uin"] = found["uin"]
    ck["mp_key"] = found["key"]
    if found.get("pass_ticket"):
        ck["mp_pass_ticket"] = found["pass_ticket"]
    cfg["cookies"] = ck
    tmp = CONFIG + ".tmp"
    open(tmp, "w", encoding="utf-8").write(json.dumps(cfg, ensure_ascii=False, indent=2))
    os.replace(tmp, CONFIG)


def grab(port, timeout):
    if not os.path.exists(CA_CER):
        print("还没有 CA，先装：py -3 scripts\\grab_key.py --install-ca")
        return 2
    snap = proxy_snapshot()
    threading.Thread(target=serve, args=(port,), daemon=True).start()
    time.sleep(0.4)
    proxy_set(port)
    print("已把系统代理指到 127.0.0.1:%d（原值 %s:%s，抓完自动还原）"
          % (port, snap.get("enable"), snap.get("server") or "无"))
    print("现在去微信里点开任意一篇公众号文章，最多等 %d 秒……" % timeout)
    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            with FOUND_LOCK:
                if FOUND.get("key"):
                    break
            time.sleep(0.3)
    finally:
        proxy_restore(snap)
    with FOUND_LOCK:
        found = dict(FOUND)
    if not found.get("key"):
        print("没抓到。多半是这 %d 秒里微信没有发公众号请求——点开一篇文章再试一次。" % timeout)
        return 2
    save_key(found)
    print("抓到了（%s）：uin=%s，key 前 8 位 %s…，pass_ticket %s"
          % (found.get("found_at", ""), found["uin"], found["key"][:8],
             "有" if found.get("pass_ticket") else "没有"))
    print("已写进 %s 的 cookies.mp_uin / mp_key / mp_pass_ticket。" % CONFIG)
    print("系统代理已经还原。不用了可以：py -3 scripts\\grab_key.py --remove-ca")
    return 0


def then_fetch():
    """抓完立刻抓一轮：mp 的会话只有几分钟寿命，隔久了又变 no session。"""
    print()
    print("趁会话还热，马上抓一轮推文……")
    r = subprocess.run([sys.executable, os.path.join(HERE, "wxradar.py"),
                        "--config", CONFIG, "fetch"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = (r.stdout or "").strip()
    print(out if out else (r.stderr or "").strip()[-500:])
    return r.returncode


def learn(port, seconds):
    """只听不写：把这段时间里微信访问过的每个 __biz 按先后记下来，用来认号。"""
    if not os.path.exists(CA_CER):
        print("还没有 CA，先装：py -3 scripts\\grab_key.py --install-ca")
        return 2
    snap = proxy_snapshot()
    threading.Thread(target=serve, args=(port,), daemon=True).start()
    time.sleep(0.4)
    proxy_set(port)
    print("听着呢…… 去微信里挨个点开那个号的「公众号主页」或任意一篇文章，%d 秒后出结果" % seconds)
    try:
        time.sleep(seconds)
    finally:
        proxy_restore(snap)
    with SEEN_LOCK:
        rows = list(SEEN_BIZ)
    if not rows:
        print("这段时间一个 __biz 都没看见。微信可能没发请求，或者只是用了缓存。")
        return 2
    print("按出现的先后：")
    for biz, ts in rows:
        print("  %s  %s" % (biz, ts))
    return 0


def status():
    cfg = {}
    if os.path.exists(CONFIG):
        try:
            cfg = json.loads(open(CONFIG, encoding="utf-8-sig").read())
        except Exception:
            print("config.json 读不出来")
            return 1
    ck = cfg.get("cookies") or {}
    key = ck.get("mp_key") or ""
    print("mp_uin        :", ck.get("mp_uin") or "（没配）")
    print("mp_key        :", (key[:10] + "…" + key[-6:]) if key else "（没配）")
    print("mp_pass_ticket:", "有" if ck.get("mp_pass_ticket") else "（没配）")
    print("CA 装在证书存储里吗：", "有本地文件" if os.path.exists(CA_CER) else "没有本地文件")
    return 0


def main():
    ap = argparse.ArgumentParser(description="抓一次 mp 的 key（微信客户端 MITM）")
    ap.add_argument("--install-ca", action="store_true", help="生成并信任本地 CA")
    ap.add_argument("--remove-ca", action="store_true", help="删掉本地 CA")
    ap.add_argument("--grab", action="store_true", help="开始抓 key")
    ap.add_argument("--status", action="store_true", help="看看现在的 key")
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--no-fetch", action="store_true", help="抓到 key 后不要立刻抓推文")
    ap.add_argument("--learn", type=int, default=0, metavar="秒", help="只听不写：记下这段时间访问过的 __biz（认号用）")
    ap.add_argument("--timeout", type=int, default=180)
    a = ap.parse_args()
    if a.install_ca:
        install_ca()
        return 0
    if a.remove_ca:
        remove_ca()
        return 0
    if a.learn:
        if not IS_WIN:
            print("这条只在 Windows 上能用")
            return 2
        return learn(a.port, a.learn)
    if a.grab:
        if not IS_WIN:
            print("这条只在 Windows 上能用（靠系统代理 + 微信 PC 客户端）")
            return 2
        rc = grab(a.port, a.timeout)
        if rc == 0 and not a.no_fetch:
            then_fetch()
        return rc
    if a.status:
        return status()
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
