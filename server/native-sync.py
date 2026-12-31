#!/usr/bin/env python3
"""电信原生频道表+节目单同步（NAS 宿主机，克隆会话）。
getchannellistHWCTC 拉原生频道（含组播地址）-> native-channels.json（脱敏）
QueryPlaybillList 批量拉节目单 -> POST 服务端 /api/epg/import（电信优先于外部EPG）
组播地址与 iptv.m3u 不一致时按频道名更新并重启 rtp2httpd。
会话失效自动 auto-login 重登后重试一次。凭据不打印。
"""
import json, http.client, urllib.parse, re, time, os, subprocess, sys, datetime

BASE = "/opt/hongbo-tv"
SRC = "10.214.69.254"
TZ = datetime.timezone(datetime.timedelta(hours=8))

def load_cfg():
    return json.load(open(f"{BASE}/replay-config.json"))

def backend(method, path, body=None, ct=None):
    cfg = load_cfg(); host = cfg["host"].split(":")[0]
    c = http.client.HTTPConnection(host, 33200, timeout=30, source_address=(SRC, 0))
    h = {"Cookie": cfg["cookie"], "User-Agent": "B700-V2A"}
    if ct: h["Content-Type"] = ct
    c.request(method, path, body=body, headers=h)
    r = c.getresponse(); b = r.read(); c.close()
    return r.status, b

def fetch_channels():
    cap = json.load(open(f"{BASE}/auth-capture.json"))
    s, b = backend("POST", "/EPG/jsp/getchannellistHWCTC.jsp",
                   urllib.parse.urlencode(cap["chanlist_form"]),
                   "application/x-www-form-urlencoded")
    txt = b.decode("utf-8", "ignore")
    rows = re.findall(r"CTCSetConfig\('Channel','([^']+)'\)", txt)
    chs = []
    for r in rows:
        d = dict(re.findall(r'(\w+)="([^"]*)"', r))
        mc = d.get("ChannelURL", "").replace("igmp://", "")
        if d.get("ChannelID") and d.get("ChannelName"):
            chs.append({"id": d["ChannelID"], "name": d["ChannelName"],
                        "no": d.get("UserChannelID", ""), "multicast": mc,
                        "timeshift": d.get("TimeShift", ""), "hd": d.get("IsHDChannel", "")})
    return chs

def fetch_epg(chs, days_back=1, days_fwd=3):
    now = datetime.datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    epg = {}
    id2name = {c["id"]: c["name"] for c in chs}
    ids = [c["id"] for c in chs]
    for dlt in range(-days_back, days_fwd + 1):
        st = int((now + datetime.timedelta(days=dlt)).timestamp() * 1000)
        en = st + 86400000
        for i in range(0, len(ids), 20):
            body = {"queryChannel": {"channelIDs": ids[i:i+20]},
                    "queryPlaybill": {"type": "1", "startTime": str(st), "endTime": str(en),
                                      "count": "100", "offset": "0",
                                      "isFillProgram": "1", "mustIncluded": "0"},
                    "needChannel": "1"}
            s, b = backend("POST", "/VSP/V3/QueryPlaybillList", json.dumps(body), "application/json")
            d = json.loads(b)
            for cp in d.get("channelPlaybills", []):
                for p in cp.get("playbillLites", []):
                    name = id2name.get(p.get("channelID"))
                    if not name or not p.get("name"):
                        continue
                    epg.setdefault(name, []).append({
                        "start": datetime.datetime.fromtimestamp(int(p["startTime"])/1000, TZ).isoformat(),
                        "stop": datetime.datetime.fromtimestamp(int(p["endTime"])/1000, TZ).isoformat(),
                        "title": p["name"]})
    return epg

def sync_m3u(chs):
    path = "/opt/rtp2httpd/iptv.m3u"
    if not os.path.exists(path):
        return 0
    text = open(path, encoding="utf-8", errors="ignore").read()
    by_name = {c["name"]: c["multicast"] for c in chs if c["multicast"]}
    changed = [0]
    def norm(n): return re.sub(r"[\s\-]", "", n).replace("高清", "").lower()
    by_norm = {norm(k): v for k, v in by_name.items()}
    lines = text.splitlines(); cur_name = None; out = []
    for line in lines:
        if line.startswith("#EXTINF"):
            cur_name = line.rsplit(",", 1)[-1].strip()
            out.append(line); continue
        m = re.search(r"(239\.\d+\.\d+\.\d+:\d+)", line)
        if m and cur_name:
            want = by_name.get(cur_name) or by_norm.get(norm(cur_name))
            if want and want != m.group(1):
                line = line.replace(m.group(1), want); changed[0] += 1
            cur_name = None
        out.append(line)
    if changed[0]:
        open(path + ".bak-native", "w", encoding="utf-8").write(text)
        open(path, "w", encoding="utf-8").write("\n".join(out) + "\n")
        subprocess.run(["systemctl", "restart", "rtp2httpd"], check=False)
    return changed[0]

def run():
    chs = fetch_channels()
    if len(chs) < 100:
        raise RuntimeError(f"native channels too few: {len(chs)}")
    json.dump(chs, open(f"{BASE}/native-channels.json", "w"), ensure_ascii=False)
    # 回看频道映射以原生为准（保留旧表多出的）
    old = {}
    if os.path.exists(f"{BASE}/telecom_channels.json"):
        old = json.load(open(f"{BASE}/telecom_channels.json"))
    for c in chs:
        old[c["name"]] = {"ID": c["id"], "channelNO": c["no"], "name": c["name"]}
    json.dump(old, open(f"{BASE}/telecom_channels.json", "w"), ensure_ascii=False)
    epg = fetch_epg(chs)
    progs = sum(len(v) for v in epg.values())
    # 推服务端（电信节目单优先合并）
    conn = http.client.HTTPConnection("192.168.1.250", 18082, timeout=60)
    conn.request("POST", "/api/epg/import", body=json.dumps({"epg": epg}, ensure_ascii=False).encode(),
                 headers={"Content-Type": "application/json"})
    r = conn.getresponse(); resp = r.read().decode(); conn.close()
    changed = sync_m3u(chs)
    print(time.strftime("%F %T"), f"native-sync ok channels={len(chs)} epg_channels={len(epg)} progs={progs} m3u_changed={changed} import={resp[:80]}")

if __name__ == "__main__":
    try:
        run()
    except Exception as e:
        print(time.strftime("%F %T"), "native-sync fail", type(e).__name__, e, "relogin retry")
        subprocess.run([sys.executable, f"{BASE}/auto-login.py"], check=False)
        run()
