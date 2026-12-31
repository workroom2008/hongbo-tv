#!/usr/bin/env python3
"""组播地址自动更新：拉 51zmt 河北电信表，与 iptv.m3u 对比，变化才更新+重启 rtp2httpd。
用法: mcast-update.py [--dry-run]
环境: M3U_PATH=/opt/rtp2httpd/iptv.m3u PROXY=http://192.168.1.250:20171
拉取失败/数据异常时保持现状，退出码非0，绝不破坏现表。"""
import json, os, re, shutil, socket, struct, subprocess, sys, time, urllib.request

M3U = os.environ.get("M3U_PATH", "/opt/rtp2httpd/iptv.m3u")
SRC = os.environ.get("MCAST_SRC", "https://epg.51zmt.top:8001/multicast/api/channels/15/")
PROXY = os.environ.get("PROXY", "http://192.168.1.250:20171")
LOG = os.environ.get("MCAST_LOG", "/opt/hongbo-tv/mcast-update.log")
DRY = "--dry-run" in sys.argv

def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    print(line)
    try:
        with open(LOG, "a", encoding="utf-8") as f: f.write(line + "\n")
    except OSError: pass

def norm(name):
    return re.sub(r"[\s\-_]", "", name).upper().replace("高清", "").replace("超高清", "")

def fetch():
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": PROXY, "https": PROXY}) if PROXY else urllib.request.ProxyHandler({}))
    last = None
    for i in range(3):
        try:
            req = urllib.request.Request(SRC, headers={"User-Agent": "Mozilla/5.0"})
            with opener.open(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last = e; time.sleep(5)
    raise last

def probe(addr):
    ip, port = addr.split(":"); port = int(port)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("", port)); s.settimeout(4)
        mreq = struct.pack("4s4s", socket.inet_aton(ip), socket.inet_aton("10.214.69.250"))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        s.recvfrom(65536); return True
    except Exception:
        return False
    finally:
        s.close()

def main():
    try:
        data = fetch()
    except Exception as e:
        log(f"拉取失败，保持现状: {e}"); return 1
    chans = data.get("channels") or []
    remote = {}
    for c in chans:
        url = c.get("multicast_address") or c.get("rtp_url") or c.get("multicast_url") or ""
        m = re.search(r"(239\.\d+\.\d+\.\d+:\d+)", url)
        name = c.get("name") or c.get("channel_name") or ""
        if m and name: remote[norm(name)] = (name, m.group(1))
    if len(remote) < 300:
        log(f"远端频道数异常 {len(remote)}，保持现状"); return 1
    lines = open(M3U, encoding="utf-8").read().splitlines()
    changed, out, cur = [], [], None
    for line in lines:
        if line.startswith("#EXTINF"):
            cur = line.rsplit(",", 1)[-1].strip()
            out.append(line); continue
        m = re.match(r"rtp://(239\.\d+\.\d+\.\d+:\d+)", line.strip())
        if m and cur:
            hit = remote.get(norm(cur))
            if hit and hit[1] != m.group(1):
                changed.append((cur, m.group(1), hit[1]))
        out.append(line)
    log(f"远端 {len(remote)} 频道，本地对比变化 {len(changed)} 个")
    for name, old, new in changed: log(f"  变化 {name}: {old} -> {new}")
    # 只在旧地址无流、新地址有流时才真改，避免源站差异误改
    real = []
    for name, old, new in changed:
        if not probe(old) and probe(new): real.append((name, old, new))
        else: log(f"  跳过 {name}: 旧地址仍有流或新地址无流")
    changed = real
    if not changed:
        log("无需要应用的变化"); return 0
    # out 里已预替换全部变化，把跳过的还原为旧地址
    keep = {new for _, _, new in changed}
    revert = {}
    # changed 已过滤，用日志外信息不足，改为按 keep 判断：不在 keep 的新地址行需还原
    # 为此上面 real 计算时记录全部候选
    fix = {old: new for _, old, new in changed}
    out = [("rtp://" + fix[line.strip()[6:]]) if line.strip().startswith("rtp://") and line.strip()[6:] in fix else line for line in out]
    if DRY:
        log("dry-run，不写入"); return 0
    shutil.copy(M3U, M3U + ".bak-" + time.strftime("%Y%m%d%H%M%S"))
    open(M3U, "w", encoding="utf-8").write("\n".join(out) + "\n")
    subprocess.run(["systemctl", "restart", "rtp2httpd"], check=False)
    log("已更新 iptv.m3u 并重启 rtp2httpd")
    return 0

if __name__ == "__main__":
    sys.exit(main())
