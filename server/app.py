#!/usr/bin/env python3
"""洪波电视服务端：聚合 M3U 订阅 + EPG + 台标，给 App 提供成品 API。标准库实现。"""
import gzip, hashlib, json, os, re, threading, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "18082"))
DATA_DIR = os.environ.get("DATA_DIR", "/data")
REFRESH_HOURS = float(os.environ.get("REFRESH_HOURS", "6"))
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
ACCESS_TOKEN = os.environ.get("ACCESS_TOKEN", "")
STREAM_DOMAIN = os.environ.get("STREAM_DOMAIN", "")
DEFAULT_EPG = "http://epg.112114.xyz/pp.xml,https://live.fanmingming.com/e.xml"
TZ = timezone(timedelta(hours=8))
os.makedirs(DATA_DIR, exist_ok=True)
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
STATE_PATH = os.path.join(DATA_DIR, "state.json")
LOGO_DIR = os.path.join(DATA_DIR, "logos")
EPG_CACHE = os.path.join(DATA_DIR, "epg-cache.json")
TELECOM_EPG = os.path.join(DATA_DIR, "telecom-epg.json")
os.makedirs(LOGO_DIR, exist_ok=True)

state_lock = threading.Lock()
state = {"channels": [], "epg": {}, "updated_at": None, "sources_status": [], "epg_status": "", "refreshing": False}

def load_config():
    cfg = {"source": "", "epg_url": DEFAULT_EPG}
    if os.path.exists(CONFIG_PATH):
        try:
            cfg.update(json.load(open(CONFIG_PATH, encoding="utf-8")))
        except Exception:
            pass
    if os.environ.get("IPTV_SOURCE"):
        cfg["source"] = os.environ["IPTV_SOURCE"].strip()
    if os.environ.get("EPG_URL"):
        cfg["epg_url"] = os.environ["EPG_URL"]
    return cfg

def save_config(cfg):
    json.dump(cfg, open(CONFIG_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=2)

def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "HongboTV/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    if url.endswith(".gz") or data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    return data

CCTV_NAMES = {1:"CCTV-1 综合",2:"CCTV-2 财经",3:"CCTV-3 综艺",4:"CCTV-4 中文国际",5:"CCTV-5 体育",
 6:"CCTV-6 电影",7:"CCTV-7 国防军事",8:"CCTV-8 电视剧",9:"CCTV-9 纪录",10:"CCTV-10 科教",
 11:"CCTV-11 戏曲",12:"CCTV-12 社会与法",13:"CCTV-13 新闻",14:"CCTV-14 少儿",15:"CCTV-15 音乐",
 16:"CCTV-16 奥林匹克",17:"CCTV-17 农业农村"}
HEBEI_KEYS = ["河北","石家庄","唐山","秦皇岛","邯郸","邢台","保定","张家口","承德","沧州","廊坊","衡水"]
JUNK = ["支持作者","公众号","微信","扫码","打赏"]

def normalize_name(name):
    n = name.strip()
    n = re.sub(r"(高清|标清|HD|4K|1080P|720P)$", "", n, flags=re.I).strip()
    m = re.match(r"^(?:CCTV|央视)[-\s]?(\d{1,2})\+?$", n, re.I)
    if m and int(m.group(1)) in CCTV_NAMES:
        return CCTV_NAMES[int(m.group(1))]
    m = re.match(r"^(?:CCTV|央视)[-\s]?(\d{1,2})\s*(综合|财经|综艺|中文国际|体育|电影|国防军事|电视剧|纪录|科教|戏曲|社会与法|新闻|少儿|音乐|奥林匹克|农业农村)?$", n, re.I)
    if m and int(m.group(1)) in CCTV_NAMES:
        return CCTV_NAMES[int(m.group(1))]
    if re.match(r"^(?:CCTV|央视)[-\s]?5\+", n, re.I):
        return "CCTV-5+ 体育赛事"
    return n

def group_of(name, raw_group=""):
    if name.startswith("CCTV") or name.startswith("CGTN"):
        return "央视"
    if "卫视" in name:
        return "卫视"
    if any(k in name for k in HEBEI_KEYS):
        return "河北本地"
    if any(k in name for k in ["香港","澳门","台湾","凤凰","TVB","翡翠","明珠"]):
        return "港澳台"
    if raw_group:
        return raw_group
    return "地方及其他"

def parse_m3u(text):
    channels, cur = [], {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF"):
            cur = {}
            for key in ("tvg-id", "tvg-name", "tvg-logo", "group-title"):
                m = re.search(rf'{key}="([^"]*)"', line)
                if m:
                    cur[key] = m.group(1)
            cur["name"] = line.rsplit(",", 1)[-1].strip()
        elif line and not line.startswith("#") and cur:
            cur["url"] = line
            channels.append(cur)
            cur = {}
    return channels

def parse_epg(data):
    """返回 {归一化频道名: [{start, stop, title}]} 和 {归一化名: 台标}"""
    epg, logos, id_to_name = {}, {}, {}
    root = ET.fromstring(data)
    for ch in root.iter("channel"):
        cid = ch.get("id", "")
        disp = ch.findtext("display-name") or cid
        norm = normalize_name(disp)
        id_to_name[cid] = norm
        icon = ch.find("icon")
        if icon is not None and icon.get("src"):
            logos[norm] = icon.get("src")
    def parse_time(s):
        m = re.match(r"(\d{14})\s*([+-]\d{4})?", s or "")
        if not m:
            return None
        dt = datetime.strptime(m.group(1), "%Y%m%d%H%M%S")
        off = m.group(2) or "+0800"
        sign = 1 if off[0] == "+" else -1
        delta = timedelta(hours=int(off[1:3]), minutes=int(off[3:5])) * sign
        return dt.replace(tzinfo=timezone(delta)).astimezone(TZ)
    for prog in root.iter("programme"):
        name = id_to_name.get(prog.get("channel", ""))
        if not name:
            continue
        start, stop = parse_time(prog.get("start")), parse_time(prog.get("stop"))
        title = prog.findtext("title") or ""
        if start and title:
            epg.setdefault(name, []).append({
                "start": start.isoformat(), "stop": stop.isoformat() if stop else None, "title": title})
    for v in epg.values():
        v.sort(key=lambda x: x["start"])
    return epg, logos

def refresh():
    with state_lock:
        if state["refreshing"]:
            return
        state["refreshing"] = True
    cfg = load_config()
    merged, order, sources_status = {}, [], []
    url = cfg.get("source", "")
    chans, err = [], ""
    if url:
        try:
            chans = parse_m3u(fetch(url).decode("utf-8", "ignore"))
        except Exception as e:
            err = str(e)[:120]
    for url, chans, err in [(url, chans, err)]:
        sources_status.append({"url": url, "channels": len(chans), "error": err})
        for c in chans:
            raw_name = c.get("tvg-name") or c["name"]
            if any(j in raw_name for j in JUNK):
                continue
            name = normalize_name(raw_name)
            if name not in merged:
                merged[name] = {"id": hashlib.md5(name.encode()).hexdigest()[:12], "name": name,
                                "group": group_of(name, c.get("group-title", "")),
                                "logo": c.get("tvg-logo", ""), "lines": []}
                order.append(name)
            if c["url"] not in merged[name]["lines"]:
                merged[name]["lines"].append(c["url"])
            if not merged[name]["logo"] and c.get("tvg-logo"):
                merged[name]["logo"] = c["tvg-logo"]
    epg, epg_logos, epg_status = {}, {}, ""
    if cfg.get("epg_url"):
        errors = []
        for epg_url in [u.strip() for u in cfg["epg_url"].split(",") if u.strip()]:
            try:
                e2, l2 = parse_epg(fetch(epg_url, timeout=60))
                for k, v in e2.items():
                    if k not in epg or len(v) > len(epg[k]):
                        epg[k] = v
                epg_logos.update({k: v for k, v in l2.items() if k not in epg_logos})
            except Exception as e:
                errors.append(str(e)[:80])
        if epg:
            try:
                json.dump(epg, open(EPG_CACHE, "w", encoding="utf-8"), ensure_ascii=False)
            except Exception:
                pass
            epg_status = f"ok {len(epg)} channels (cached local)"
        elif os.path.exists(EPG_CACHE):
            try:
                epg = json.load(open(EPG_CACHE, encoding="utf-8"))
                epg_status = f"external failed, using local cache {len(epg)} channels"
            except Exception:
                epg_status = f"error {errors}"
        else:
            epg_status = f"error {errors}"
    # 电信原版节目单（网桥抄录）优先于外部 EPG
    if os.path.exists(TELECOM_EPG):
        try:
            telecom = json.load(open(TELECOM_EPG, encoding="utf-8"))
            for name, progs in telecom.items():
                norm = normalize_name(name)
                if progs:
                    epg[norm] = progs
            epg_status += f" + telecom {len(telecom)} channels"
        except Exception:
            pass
    channels = [merged[n] for n in order]
    for ch in channels:
        if not ch["logo"] and ch["name"] in epg_logos:
            ch["logo"] = epg_logos[ch["name"]]
        short = re.sub(r"\s.*$", "", ch["name"]).replace("-", "")
        ch["logo_src"] = ch["logo"] or f"https://live.fanmingming.com/tv/{urllib.parse.quote(short)}.png"
        ch["logo"] = f"/logo/{ch['id']}"
    def grab_logo(ch):
        path = os.path.join(LOGO_DIR, ch["id"] + ".png")
        if os.path.exists(path) and os.path.getsize(path) > 500:
            return
        short = re.sub(r"\s.*$", "", ch["name"]).replace("-", "")
        candidates = [ch["logo_src"],
                      f"https://www.xn--rgv465a.top/tvlogo/{urllib.parse.quote(short)}.png",
                      f"https://live.fanmingming.com/tv/{urllib.parse.quote(ch['name'].split()[0])}.png"]
        for url in candidates:
            try:
                data = fetch(url, timeout=10)
                if len(data) > 500 and (data[:4] == b"\x89PNG" or data[:2] == b"\xff\xd8"):
                    open(path, "wb").write(data)
                    return
            except Exception:
                continue
    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(grab_logo, channels))
    group_order = {"央视":0,"卫视":1,"河北本地":2,"港澳台":3,"地方及其他":4}
    channels.sort(key=lambda c: (group_order.get(c["group"], 5), c["name"]))
    with state_lock:
        state.update({"channels": channels, "epg": epg, "sources_status": sources_status,
                      "epg_status": epg_status, "updated_at": datetime.now(TZ).isoformat(),
                      "refreshing": False})
    try:
        json.dump({"channels": channels, "updated_at": state["updated_at"]},
                  open(STATE_PATH, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:
        pass

def now_next(name):
    now = datetime.now(TZ)
    cur = nxt = None
    for p in state["epg"].get(name, []):
        start = datetime.fromisoformat(p["start"])
        stop = datetime.fromisoformat(p["stop"]) if p["stop"] else None
        if start <= now and (stop is None or now < stop):
            cur = p
        elif start > now:
            nxt = p
            break
    progress = None
    if cur and cur["stop"]:
        s, e = datetime.fromisoformat(cur["start"]), datetime.fromisoformat(cur["stop"])
        if e > s:
            progress = round((now - s) / (e - s), 3)
    return cur, nxt, progress

def channels_payload():
    out = []
    for ch in state["channels"]:
        cur, nxt, progress = now_next(ch["name"])
        out.append({**ch, "now": cur, "next": nxt, "progress": progress})
    return out

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)
    def authed(self, qs):
        return not ADMIN_TOKEN or qs.get("token", [""])[0] == ADMIN_TOKEN
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        path = u.path
        if ACCESS_TOKEN and path != "/healthz":
            given = qs.get("token", [""])[0] or self.headers.get("X-Access-Token", "")
            host = self.headers.get("Host", "")
            lan = self.client_address[0].startswith(("192.168.", "10.", "172.", "127.")) and not self.headers.get("X-Forwarded-For") and (host[:1].isdigit() or host.startswith("localhost"))
            if not lan and given != ACCESS_TOKEN:
                return self.send_json({"error": "unauthorized"}, 401)
        if path == "/healthz":
            return self.send_json({"ok": True})
        if path.startswith("/stream/"):
            cid = path[8:]
            ch = next((c for c in state["channels"] if c["id"] == cid), None)
            if not ch or not ch["lines"]:
                return self.send_json({"error": "no channel"}, 404)
            target = ch["lines"][0]
            try:
                req = urllib.request.Request(target, headers={"User-Agent": "hongbo-tv"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    self.send_response(200)
                    self.send_header("Content-Type", "video/MP2T")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                try:
                    self.send_json({"error": str(e)}, 502)
                except Exception:
                    pass
            return
        if path == "/replay":
            channel = qs.get("channel", [""])[0]
            start = qs.get("start", ["0"])[0]
            target = os.environ.get("REPLAYD", "http://192.168.1.250:18083") + "/replay?channel=" + urllib.parse.quote(channel) + "&start=" + start
            try:
                req = urllib.request.Request(target, headers={"User-Agent": "hongbo-tv"})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    self.send_response(200)
                    self.send_header("Content-Type", "video/MP2T")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    while True:
                        chunk = resp.read(65536)
                        if not chunk: break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                try: self.send_json({"error": str(e)}, 502)
                except Exception: pass
            return
        if path == "/proxy":
            target = qs.get("url", [""])[0]
            if not target.startswith(("http://", "https://")):
                return self.send_json({"error": "bad url"}, 400)
            try:
                req = urllib.request.Request(target, headers={"User-Agent": "hongbo-tv"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    self.send_response(200)
                    self.send_header("Content-Type", resp.headers.get("Content-Type", "video/MP2T"))
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                try:
                    self.send_json({"error": str(e)}, 502)
                except Exception:
                    pass
            return
        if path == "/api/status":
            return self.send_json({"channels": len(state["channels"]), "updated_at": state["updated_at"],
                                   "refreshing": state["refreshing"], "sources": state["sources_status"],
                                   "epg": state["epg_status"]})
        if path == "/api/channels":
            payload = channels_payload()
            host = self.headers.get("Host", "")
            if host and not host[:1].isdigit() and not host.startswith("localhost"):
                proto = self.headers.get("X-Forwarded-Proto", "https")
                tk = ("?token=" + ACCESS_TOKEN) if ACCESS_TOKEN else ""
                for ch in payload:
                    if STREAM_DOMAIN:
                        direct = []
                        for u in ch["lines"]:
                            pu = urllib.parse.urlparse(u)
                            direct.append(f"https://{STREAM_DOMAIN}{pu.path}?{pu.query}")
                        ch["lines_direct"] = direct
                    ch["lines"] = [f"{proto}://{host}/stream/{ch['id']}{tk}"]
            return self.send_json({"updated_at": state["updated_at"], "channels": payload})
        if path == "/api/epg":
            name = normalize_name(qs.get("channel", [""])[0])
            date = qs.get("date", [datetime.now(TZ).strftime("%Y-%m-%d")])[0]
            progs = [p for p in state["epg"].get(name, []) if p["start"][:10] == date]
            return self.send_json({"channel": name, "date": date, "programs": progs})
        if path == "/epg.xml":
            import xml.sax.saxutils as xu
            parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<tv>"]
            for ch in state["channels"]:
                parts.append(f'<channel id="{xu.escape(ch["name"])}">'
                             f'<display-name>{xu.escape(ch["name"])}</display-name></channel>')
            for ch in state["channels"]:
                for p in state["epg"].get(ch["name"], []):
                    start = datetime.fromisoformat(p["start"]).strftime("%Y%m%d%H%M%S %z")
                    stop = (datetime.fromisoformat(p["stop"]).strftime("%Y%m%d%H%M%S %z")
                            if p["stop"] else start)
                    parts.append(f'<programme start="{start}" stop="{stop}" '
                                 f'channel="{xu.escape(ch["name"])}">'
                                 f'<title>{xu.escape(p["title"])}</title></programme>')
            parts.append("</tv>")
            body = "\n".join(parts).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            return self.wfile.write(body)
        if path == "/playlist.m3u":
            host = self.headers.get("Host", "127.0.0.1")
            proto = self.headers.get("X-Forwarded-Proto", "https" if not host[:1].isdigit() else "http")
            base = f"{proto}://{host}"
            tk = f"?token={ACCESS_TOKEN}" if ACCESS_TOKEN and not host[:1].isdigit() else ""
            lines = [f'#EXTM3U x-tvg-url="{base}/epg.xml{tk}"']
            for ch in state["channels"]:
                for url in ch["lines"]:
                    lines.append(f'#EXTINF:-1 tvg-id="{ch["name"]}" tvg-name="{ch["name"]}" '
                                 f'tvg-logo="{base}{ch["logo"]}{tk}" group-title="{ch["group"]}",{ch["name"]}')
                    lines.append(f"{base}/stream/{ch['id']}{tk}")
            body = ("\n".join(lines) + "\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "audio/x-mpegurl; charset=utf-8")
            self.end_headers()
            return self.wfile.write(body)
        if path.startswith("/logo/"):
            return self.serve_logo(path[6:])
        if path in ("/", "/index.html", "/player"):
            body = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "player.html"), "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            return self.wfile.write(body)
        if path == "/static/mpegts.min.js":
            body = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "mpegts.min.js"), "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            return self.wfile.write(body)
        if path == "/admin":
            body = ADMIN_HTML.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            return self.wfile.write(body)
        if path == "/api/config":
            cfg = load_config()
            return self.send_json(cfg)
        self.send_json({"error": "not found"}, 404)
    def serve_logo(self, cid):
        ch = next((c for c in state["channels"] if c["id"] == cid), None)
        if not ch:
            return self.send_json({"error": "no logo"}, 404)
        cache = os.path.join(LOGO_DIR, cid + ".png")
        if not os.path.exists(cache):
            try:
                data = fetch(ch.get("logo_src", ""), timeout=10)
                if len(data) <= 500:
                    return self.send_json({"error": "no logo"}, 404)
                open(cache, "wb").write(data)
            except Exception:
                return self.send_json({"error": "no logo"}, 404)
        body = open(cache, "rb").read()
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Cache-Control", "max-age=86400")
        self.end_headers()
        self.wfile.write(body)
    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        if u.path == "/api/epg/import":
            try:
                payload = json.loads(raw or b"{}")
                incoming = payload.get("epg", {})
                current = {}
                if os.path.exists(TELECOM_EPG):
                    current = json.load(open(TELECOM_EPG, encoding="utf-8"))
                for name, progs in incoming.items():
                    by_start = {p["start"]: p for p in current.get(name, [])}
                    for p in progs:
                        by_start[p["start"]] = p
                    # 只保留最近 10 天
                    cutoff = (datetime.now(TZ) - timedelta(days=10)).isoformat()
                    current[name] = sorted(
                        [p for p in by_start.values() if p["start"] >= cutoff],
                        key=lambda x: x["start"])
                json.dump(current, open(TELECOM_EPG, "w", encoding="utf-8"),
                          ensure_ascii=False)
                threading.Thread(target=refresh, daemon=True).start()
                return self.send_json({"ok": True, "telecom_channels": len(current)})
            except Exception as e:
                return self.send_json({"error": str(e)[:120]}, 400)
        if u.path == "/api/refresh":
            threading.Thread(target=refresh, daemon=True).start()
            return self.send_json({"ok": True, "refreshing": True})
        if u.path == "/api/config":
            if not self.authed(qs):
                return self.send_json({"error": "unauthorized"}, 401)
            try:
                cfg = json.loads(raw or b"{}")
            except Exception:
                return self.send_json({"error": "bad json"}, 400)
            cur = load_config()
            if cfg.get("source") is not None:
                cur["source"] = str(cfg["source"]).strip()
            if cfg.get("epg_url"):
                cur["epg_url"] = str(cfg["epg_url"]).strip()
            save_config(cur)
            threading.Thread(target=refresh, daemon=True).start()
            return self.send_json({"ok": True})
        self.send_json({"error": "not found"}, 404)

ADMIN_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>洪波电视 · 服务端</title>
<style>body{margin:0;font-family:system-ui;background:#0b0f17;color:#e8edf5}
.wrap{max-width:860px;margin:0 auto;padding:28px 18px}h1{font-size:26px;margin:0 0 4px}
.sub{color:#8b96a8;margin-bottom:22px}.card{background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.09);
border-radius:16px;padding:18px;margin-bottom:16px}label{display:block;color:#aeb9ca;margin:12px 0 6px;font-size:14px}
textarea,input{width:100%;box-sizing:border-box;background:#121826;color:#e8edf5;border:1px solid #26314a;
border-radius:10px;padding:11px;font-size:15px}button{background:#2f7bff;color:#fff;border:0;border-radius:10px;
padding:11px 22px;font-size:15px;cursor:pointer;margin-right:10px}.ghost{background:#1c2538}
.stat{display:flex;gap:26px;flex-wrap:wrap}.stat b{font-size:24px;display:block}.stat span{color:#8b96a8;font-size:13px}
pre{white-space:pre-wrap;color:#aeb9ca;font-size:13px}</style></head><body><div class="wrap">
<h1>洪波电视 · 服务端</h1><div class="sub">电信 IPTV · EPG 节目单 · 台标</div>
<div class="card"><div class="stat">
<div><b id="n">-</b><span>频道数</span></div>
<div><b id="t">-</b><span>最后更新</span></div>
<div><b id="e">-</b><span>EPG</span></div></div><pre id="src"></pre></div>
<div class="card"><label>电信 IPTV 订阅地址</label><input id="source" placeholder="https://…/playlist.m3u?r2h-token=…">
<label>EPG 节目单地址（XMLTV）</label><input id="epg">
<div style="margin-top:16px"><button onclick="save()">保存并刷新</button>
<button class="ghost" onclick="refresh()">立即刷新</button></div><pre id="msg"></pre></div>
<div class="card"><label>App 服务端地址</label><pre id="addr"></pre>
<label>成品订阅</label><pre id="pl"></pre></div></div>
<script>
const $=id=>document.getElementById(id);
$('addr').textContent=location.origin;$('pl').textContent=location.origin+'/playlist.m3u';
async function load(){const s=await(await fetch('/api/status')).json();
$('n').textContent=s.channels;$('t').textContent=(s.updated_at||'-').slice(5,16).replace('T',' ');
$('e').textContent=s.epg||'-';
$('src').textContent=s.sources.map(x=>x.channels+' 个频道  '+x.url+(x.error?'  错误:'+x.error:'')).join('\\n');
const c=await(await fetch('/api/config')).json();
$('source').value=c.source||'';$('epg').value=c.epg_url||'';}
async function save(){const body={source:$('source').value,epg_url:$('epg').value};
await fetch('/api/config',{method:'POST',body:JSON.stringify(body)});
$('msg').textContent='已保存，正在刷新…';setTimeout(load,3000);}
async function refresh(){await fetch('/api/refresh',{method:'POST'});$('msg').textContent='刷新中…';setTimeout(load,3000);}
load();
</script></body></html>"""

def scheduler():
    while True:
        refresh()
        time.sleep(REFRESH_HOURS * 3600)

if __name__ == "__main__":
    threading.Thread(target=scheduler, daemon=True).start()
    print(f"hongbo-tv server on :{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
