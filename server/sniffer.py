#!/usr/bin/env python3
"""网桥抄录：机顶盒请求电信节目单时，响应经过 NAS 网桥，抄下来存进洪波电视服务端。
只抄节目单数据（QueryPlaybillList/Context），不存账号/Cookie。需 root 运行（抓包）。"""
import collections, json, re, socket, struct, time, urllib.request
from datetime import datetime, timezone, timedelta

IFACE = "enp1s0f0"
VSP_PORT = 33200
SERVER = "http://127.0.0.1:18082/api/epg/import"
TZ = timezone(timedelta(hours=8))
WINDOW = 60  # 每分钟汇总上报一次

def ts(ms):
    return datetime.fromtimestamp(int(ms) / 1000, TZ).isoformat()

def extract(data, epg, idmap):
    for m in re.finditer(r'\{"result":', data):
        i, depth, instr, esc = m.start(), 0, False, False
        for j in range(i, len(data)):
            c = data[j]
            if instr:
                if esc: esc = False
                elif c == "\\": esc = True
                elif c == '"': instr = False
            else:
                if c == '"': instr = True
                elif c == "{": depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        try:
                            obj = json.loads(data[i:j + 1])
                        except Exception:
                            break
                        for ctx in obj.get("channelPlaybillContexts", []):
                            d = ctx.get("channelDetail") or {}
                            if d.get("name") and d.get("ID"):
                                idmap[d["ID"]] = d["name"]
                            progs = []
                            for key in ("prePlaybillLites", "currentPlaybill",
                                        "nextPlaybillLites", "playbillLites"):
                                v = ctx.get(key)
                                if isinstance(v, list): progs += v
                                elif isinstance(v, dict): progs.append(v)
                            if d.get("name"):
                                for p in progs:
                                    add(epg, d["name"], p)
                        for cp in obj.get("channelPlaybills", []):
                            for p in cp.get("playbillLites", []):
                                name = idmap.get(p.get("channelID"))
                                if name:
                                    add(epg, name, p)
                        break

def add(epg, name, p):
    if p.get("name") and p.get("startTime"):
        epg.setdefault(name, {})[p["startTime"]] = {
            "start": ts(p["startTime"]),
            "stop": ts(p["endTime"]) if p.get("endTime") else None,
            "title": p["name"]}

def main():
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.ntohs(3))
    s.bind((IFACE, 0))
    s.settimeout(1)
    flows = collections.defaultdict(list)
    epg, idmap = {}, {}
    window_end = time.time() + WINDOW
    while True:
        try:
            pkt, _ = s.recvfrom(65535)
        except socket.timeout:
            pkt = None
        if pkt and len(pkt) >= 54:
            eth = struct.unpack("!H", pkt[12:14])[0]
            off = 14
            if eth == 0x8100:
                eth = struct.unpack("!H", pkt[16:18])[0]
                off = 18
            if eth == 0x0800 and pkt[off + 9] == 6:
                ihl = (pkt[off] & 0x0f) * 4
                src = socket.inet_ntoa(pkt[off + 12:off + 16])
                dst = socket.inet_ntoa(pkt[off + 16:off + 20])
                tcp = off + ihl
                sport, dport = struct.unpack("!HH", pkt[tcp:tcp + 4])
                if sport == VSP_PORT:  # 只抄响应
                    seq = struct.unpack("!I", pkt[tcp + 4:tcp + 8])[0]
                    doff = (pkt[tcp + 12] >> 4) * 4
                    payload = pkt[tcp + doff:]
                    if payload:
                        flows[(src, sport, dst, dport)].append((seq, payload))
        if time.time() >= window_end:
            for segs in flows.values():
                segs.sort()
                data, expect = b"", None
                for seq, p in segs:
                    if expect is None:
                        expect = seq
                    if seq < expect:
                        p = p[expect - seq:]
                    if seq <= expect and p:
                        data += p
                        expect += len(p)
                extract(data.decode("utf-8", "ignore"), epg, idmap)
            flows.clear()
            if epg:
                payload = {"epg": {k: sorted(v.values(), key=lambda x: x["start"])
                                   for k, v in epg.items()}, "idmap": idmap}
                try:
                    req = urllib.request.Request(
                        SERVER, data=json.dumps(payload, ensure_ascii=False).encode(),
                        method="POST", headers={"Content-Type": "application/json"})
                    urllib.request.urlopen(req, timeout=10).read()
                    print(f"imported {len(epg)} channels", flush=True)
                except Exception as e:
                    print("import failed", e, flush=True)
                epg = {}
            window_end = time.time() + WINDOW

if __name__ == "__main__":
    main()
