#!/usr/bin/env python3
"""IPTV服务端：聚合 M3U 订阅 + EPG + 台标，给 App 提供成品 API。标准库实现。"""
import collections, gzip, hashlib, json, os, re, secrets, threading, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "18082"))
DATA_DIR = os.environ.get("DATA_DIR", "/data")
REFRESH_HOURS = float(os.environ.get("REFRESH_HOURS", "6"))
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
ACCESS_TOKEN = os.environ.get("ACCESS_TOKEN", "")
# 多 token：ACCESS_TOKENS 逗号分隔 + 兼容旧 ACCESS_TOKEN + data/tokens.json 管理页增删
ENV_TOKENS = {t.strip() for t in (ACCESS_TOKEN + "," + os.environ.get("ACCESS_TOKENS", "")).split(",") if t.strip()}
STREAM_DOMAIN = os.environ.get("STREAM_DOMAIN", "")
PUBLIC_BASE = os.environ.get("PUBLIC_BASE", "").rstrip("/")
LAN_BASE = os.environ.get("LAN_BASE", "").rstrip("/")
VERSION = "1.1.20"
# 管理登录：账号密码只从环境变量读（NAS compose 填），不写进代码；未设置时局域网免登录兼容旧版
ADMIN_USER = os.environ.get("ADMIN_USER", "")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "")
START_TIME = time.time()
_sessions = {}
_sessions_lock = threading.Lock()
_logs = collections.deque(maxlen=200)
_logs_lock = threading.Lock()
def alog(msg):
    line = datetime.now(TZ).strftime("%m-%d %H:%M:%S") + " " + str(msg)
    with _logs_lock:
        _logs.append(line)
    print(line, flush=True)
DEFAULT_EPG = "http://epg.112114.xyz/pp.xml,https://live.fanmingming.com/e.xml"
TZ = timezone(timedelta(hours=8))
os.makedirs(DATA_DIR, exist_ok=True)
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
STATE_PATH = os.path.join(DATA_DIR, "state.json")
LOGO_DIR = os.path.join(DATA_DIR, "logos")
EPG_CACHE = os.path.join(DATA_DIR, "epg-cache.json")
TELECOM_EPG = os.path.join(DATA_DIR, "telecom-epg.json")
TOKENS_PATH = os.path.join(DATA_DIR, "tokens.json")
STATS_PATH = os.path.join(DATA_DIR, "token-stats.json")
DISABLED_PATH = os.path.join(DATA_DIR, "disabled-channels.json")
def load_disabled():
    try:
        return set(json.load(open(DISABLED_PATH, encoding="utf-8")))
    except Exception:
        return set()
def save_disabled(ids):
    tmp = DISABLED_PATH + ".tmp"
    json.dump(sorted(ids), open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
    os.replace(tmp, DISABLED_PATH)
stats_lock = threading.Lock()
_stats = None
_stats_dirty = False

def load_stats():
    global _stats
    if _stats is None:
        try:
            _stats = json.load(open(STATS_PATH, encoding="utf-8"))
        except Exception:
            _stats = {}
    return _stats

def save_stats():
    global _stats_dirty
    with stats_lock:
        if not _stats_dirty:
            return
        tmp = STATS_PATH + ".tmp"
        json.dump(_stats, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        os.replace(tmp, STATS_PATH)
        _stats_dirty = False

def stats_key(token):
    # 统计文件不存 token 全文，只存哈希
    return hashlib.sha256(token.encode()).hexdigest()[:16] if token else "local"

def stats_label(token):
    if not token:
        return "局域网"
    for t in load_tokens():
        if t["token"] == token:
            return t.get("name", "朋友")
    return "主/环境 token"

def record_traffic(token, nbytes, new_request=False):
    global _stats_dirty
    if nbytes <= 0 and not new_request:
        return
    key = stats_key(token)
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    with stats_lock:
        st = load_stats().setdefault(key, {"label": stats_label(token), "bytes": 0,
                                            "requests": 0, "last": None, "days": {}})
        st["label"] = stats_label(token)
        st["bytes"] += nbytes
        st["days"][today] = st["days"].get(today, 0) + nbytes
        # 只留最近 31 天
        for d in sorted(st["days"])[:-31]:
            del st["days"][d]
        if new_request:
            st["requests"] += 1
        st["last"] = datetime.now(TZ).isoformat()
        _stats_dirty = True

def stats_for(token):
    st = load_stats().get(stats_key(token), {})
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    return {"bytes": st.get("bytes", 0), "today_bytes": st.get("days", {}).get(today, 0),
            "requests": st.get("requests", 0), "last": st.get("last")}
tokens_lock = threading.Lock()

def load_tokens():
    try:
        data = json.load(open(TOKENS_PATH, encoding="utf-8"))
        return [t for t in data if isinstance(t, dict) and t.get("token")]
    except Exception:
        return []

def save_tokens(tokens):
    tmp = TOKENS_PATH + ".tmp"
    json.dump(tokens, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    os.replace(tmp, TOKENS_PATH)

def valid_token(given):
    if not given:
        return False
    if given in ENV_TOKENS:
        return True
    return any(secrets.compare_digest(given, t["token"]) for t in load_tokens())

def auth_required():
    return bool(ENV_TOKENS or load_tokens())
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

_opener = urllib.request.build_opener(urllib.request.ProxyHandler())  # 认 HTTP(S)_PROXY 环境变量，NAS 直连外网不通必须走代理
def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "HongboTV/1.0"})
    with _opener.open(req, timeout=timeout) as r:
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
SHOPPING = ["购物","商城","导购"]  # 老板要求删购物频道：三佳/中视/优/央广/好享/家有购物
USELESS = ["临时","测试"]  # 临时直播2-5、4K测试1-3；慢直播/直播室/九屏是真实内容保留
def is_shopping(name):
    # 购物/临时/测试 + CGTN 外语 + 慢直播（老板要求全删）
    return (any(k in name for k in SHOPPING) or any(k in name for k in USELESS)
            or name.lower() == "4k直播" or name.strip().upper().startswith("CGTN")
            or "慢直播" in name or "直播室" in name
            or any(k in name for k in ["舞比快乐","聚鲨环球精选","天元围棋","中学生"]))
def codec_of(name):
    # 4K/超高清频道为 HEVC(H.265)，浏览器/Electron 多数不能软解，标记给客户端提示
    if re.search(r"4K|超高清", name, re.I) or name.endswith("超"):
        return "hevc"
    return "h264"

def normalize_name(name):
    n = name.strip()
    # 4K/超高清是独立频道，不能剥后缀合并进普通台（CCTV-4K 曾被并入 CCTV-4、
    # 北京卫视4K 并入北京卫视、超高清被截成“超”看不出是 4K）：统一显示为 4K 后缀
    if re.match(r"^(?:CCTV|央视)[-\s]?4K(超高清)?$", n, re.I):
        return "CCTV-4K"
    m = re.match(r"^(?:CCTV|央视)[-\s]?(\d{1,2})(?:超高清|4K)$", n, re.I)
    if m and int(m.group(1)) in CCTV_NAMES:
        return CCTV_NAMES[int(m.group(1))] + "4K"
    if re.search(r"(超高清|4K)$", n, re.I):
        return re.sub(r"(超高清|4K)$", "4K", n, flags=re.I).strip()
    if n.endswith("超"):  # 源表 tvg-name 把超高清截成“超”
        return n[:-1] + "4K"
    n = re.sub(r"(高清|标清|HD|1080P|720P)$", "", n, flags=re.I).strip()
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
    if name.startswith("CCTV") or name.startswith("CGTN") or name == "央视台球":
        return "央视"
    if "卫视" in name:
        return "卫视"
    if any(k in name for k in HEBEI_KEYS):
        return "河北本地"
    if any(k in name for k in ["香港","澳门","台湾","凤凰","TVB","翡翠","明珠"]):
        return "港澳台"
    if raw_group:
        return "地方及其他" if raw_group in ("其他频道", "其它频道", "其他") else raw_group
    return "地方及其他"

def channel_sort_key(c):
    # 组内自然序：CCTV 按台号 1..17（字典序会把 10-17 排到 2 前面）；
    # 附属频道（5+、4K/8K、欧洲/美洲等）排对应台号主频道之后；CGTN 在 CCTV 之后
    group_order = {"央视":0,"卫视":1,"河北本地":2,"港澳台":3,"地方及其他":4}
    name = c["name"]
    if name == "CCTV-4K":  # 独立 4K 频道，央视组排 CCTV-17 之后、央视台球之前
        return (group_order.get(c["group"], 5), 0, 17, 1, name)
    m = re.match(r"^(?:CCTV|央视)[-\s]?(\d{1,2})(\+)?", name, re.I)
    if m:
        rest = name[m.end():]
        sub = 1 if m.group(2) else (2 if re.search(r"4K|8K|超高清|欧洲|美洲|亚洲", rest, re.I) else 0)
        return (group_order.get(c["group"], 5), 0, int(m.group(1)), sub, name)
    if name == "央视台球":  # 央视组排 CCTV-17 之后
        return (group_order.get(c["group"], 5), 0, 18, 0, name)
    if name.upper().startswith("CGTN"):
        return (group_order.get(c["group"], 5), 1, 0, 0, name)
    # 其他频道：名称中数字按数值比（自然序）
    natural = tuple((0, int(t)) if t.isdigit() else (1, t)
                    for t in re.split(r"(\d+)", name))
    return (group_order.get(c["group"], 5), 2, natural, 0, name)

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
    alog("开始刷新频道/EPG")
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
            # tvg-name 会把 CCTV-4K 写成 CCTV-4、超高清截成“超”，4K 频道以显示名为准
            raw_name = c["name"] if re.search(r"4K|超高清", c["name"], re.I) else (c.get("tvg-name") or c["name"])
            if any(j in raw_name for j in JUNK) or is_shopping(raw_name):
                continue
            name = normalize_name(raw_name)
            if name not in merged:
                merged[name] = {"id": hashlib.md5(name.encode()).hexdigest()[:12], "name": name,
                                "group": group_of(name, c.get("group-title", "")),
                                "logo": c.get("tvg-logo", ""), "lines": [], "codec": codec_of(name)}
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
        variants = []
        for pat in (r"超高清$", r"超$", r"4K.*$", r"高清$", r"HD$", r"\s.*$"):
            variants.append(re.sub(pat, "", ch["name"]))
        variants.append(re.sub(r"\s.*$", "", ch["name"]).replace("-", ""))
        candidates = [ch["logo_src"]]
        for vn in dict.fromkeys(v for v in variants if v):
            q = urllib.parse.quote(vn)
            candidates += [f"https://live.fanmingming.com/tv/{q}.png",
                           f"https://www.xn--rgv465a.top/tvlogo/{q}.png"]
        for url in dict.fromkeys(candidates):
            try:
                data = fetch(url, timeout=6)
                if len(data) > 500 and (data[:4] == b"\x89PNG" or data[:2] == b"\xff\xd8"):
                    open(path, "wb").write(data)
                    return
            except Exception:
                continue
    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(grab_logo, channels))
    channels.sort(key=channel_sort_key)
    with state_lock:
        state.update({"channels": channels, "epg": epg, "sources_status": sources_status,
                      "epg_status": epg_status, "updated_at": datetime.now(TZ).isoformat(),
                      "refreshing": False})
    try:
        json.dump({"channels": channels, "updated_at": state["updated_at"]},
                  open(STATE_PATH, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:
        pass
    alog(f"刷新完成：{len(channels)} 频道，EPG {len(epg)} 频道")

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

def is_4k(ch):
    return bool(re.search(r"4K", ch["name"], re.I))

def channels_payload():
    # 收藏是各客户端本地的，老板要所有 4K 频道一处看全：服务端加「4K」分组。
    # 4K 频道同时出现在原组和 4K 组（同 id 同线路的副本条目），
    # 这样 Web/Windows/安卓现有客户端不用升级、按 group 分组就能看到 4K 组；
    # groups 字段给新版客户端识别多分组用。
    out, four_k = [], []
    disabled = load_disabled()
    for ch in state["channels"]:
        if ch["id"] in disabled:
            continue
        cur, nxt, progress = now_next(ch["name"])
        groups = [ch["group"]] + (["4K"] if is_4k(ch) else [])
        item = {**ch, "groups": groups, "now": cur, "next": nxt, "progress": progress}
        out.append(item)
        if is_4k(ch):
            four_k.append({**item, "group": "4K"})
    return out + four_k

def share_bases(handler):
    host = handler.headers.get("Host", "")
    proto = handler.headers.get("X-Forwarded-Proto", "")
    is_ip = bool(re.match(r"^(\d+\.\d+\.\d+\.\d+|localhost)(:\d+)?$", host))
    cur = (proto or ("http" if is_ip else "https")) + "://" + host if host else ""
    lan = LAN_BASE or (cur if is_ip else "")
    public = PUBLIC_BASE or (cur if host and not is_ip else "")
    return {"lan": lan, "public": public, "current": cur}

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
    def is_lan(self):
        host = self.headers.get("Host", "")
        return (self.client_address[0].startswith(("192.168.", "10.", "172.", "127."))
                and not self.headers.get("X-Forwarded-For")
                and (host[:1].isdigit() or host.startswith("localhost")))
    def given_token(self, qs):
        return qs.get("token", [""])[0] or self.headers.get("X-Access-Token", "")
    def write_counted(self, chunk):
        self.wfile.write(chunk)
        record_traffic(getattr(self, "_given", ""), len(chunk))
    def can_manage(self, qs):
        # 已设管理账号时必须登录；未设置时兼容旧版（局域网或任一有效 token）
        if ADMIN_USER and ADMIN_PASS:
            return self.session_ok()
        return self.is_lan() or valid_token(self.given_token(qs))
    def session_ok(self):
        m = re.search(r"iptv_admin=([^;]+)", self.headers.get("Cookie", ""))
        if not m:
            return False
        with _sessions_lock:
            exp = _sessions.get(m.group(1), 0)
            if exp < time.time():
                _sessions.pop(m.group(1), None)
                return False
        return True
    def admin_ok(self):
        return self.session_ok() if (ADMIN_USER and ADMIN_PASS) else True
    def send_html(self, body, code=200, headers=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        path = u.path
        given = self.given_token(qs)
        self._given = given if valid_token(given) else ""
        admin_path = path == "/admin" or path.startswith("/api/admin/") or path in ("/api/tokens", "/api/config")
        if auth_required() and path != "/healthz" and not admin_path:
            if not self.is_lan() and not self._given:
                return self.send_json({"error": "unauthorized"}, 401)
        if path == "/healthz":
            return self.send_json({"ok": True})
        if path.startswith("/stream/"):
            cid = path[8:]
            ch = next((c for c in state["channels"] if c["id"] == cid), None)
            if not ch or not ch["lines"] or cid in load_disabled():
                return self.send_json({"error": "no channel"}, 404)
            target = ch["lines"][0]
            try:
                req = urllib.request.Request(target, headers={"User-Agent": "hongbo-tv"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    self.send_response(200)
                    self.send_header("Content-Type", "video/MP2T")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    record_traffic(self._given, 0, new_request=True)
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        self.write_counted(chunk)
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
                    record_traffic(self._given, 0, new_request=True)
                    while True:
                        chunk = resp.read(65536)
                        if not chunk: break
                        self.write_counted(chunk)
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
                    record_traffic(self._given, 0, new_request=True)
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        self.write_counted(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                try:
                    self.send_json({"error": str(e)}, 502)
                except Exception:
                    pass
            return
        if path == "/api/status":
            srcs = [{**x, "url": re.sub(r"([?&][^=]*token=)[^&]*", r"\1***", x.get("url", ""), flags=re.I)}
                    for x in state["sources_status"]]
            return self.send_json({"channels": len(state["channels"]), "updated_at": state["updated_at"],
                                   "refreshing": state["refreshing"], "sources": srcs,
                                   "epg": state["epg_status"], "version": VERSION})
        if path == "/api/channels":
            payload = channels_payload()
            host = self.headers.get("Host", "")
            if host and not host[:1].isdigit() and not host.startswith("localhost"):
                proto = self.headers.get("X-Forwarded-Proto", "https")
                tk = ("?token=" + (self._given or ACCESS_TOKEN)) if (self._given or ACCESS_TOKEN) else ""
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
            tk = f"?token={self._given or ACCESS_TOKEN}" if (self._given or ACCESS_TOKEN) and not host[:1].isdigit() else ""
            lines = [f'#EXTM3U x-tvg-url="{base}/epg.xml{tk}"']
            disabled = load_disabled()
            for ch in state["channels"]:
                if ch["id"] in disabled:
                    continue
                for url in ch["lines"]:
                    lines.append(f'#EXTINF:-1 tvg-id="{ch["name"]}" tvg-name="{ch["name"]}" '
                                 f'tvg-logo="{base}{ch["logo"]}{tk}" group-title="{ch["group"]}",{ch["name"]}')
                    lines.append(f"{base}/stream/{ch['id']}{tk}")
                if is_4k(ch):  # 订阅表同样给 4K 频道一个「4K」分组条目
                    lines.append(f'#EXTINF:-1 tvg-id="{ch["name"]}" tvg-name="{ch["name"]}" '
                                 f'tvg-logo="{base}{ch["logo"]}{tk}" group-title="4K",{ch["name"]}')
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
            return self.send_html(ADMIN_HTML if self.admin_ok() else LOGIN_HTML)
        if path.startswith("/api/admin/"):
            if not self.admin_ok():
                return self.send_json({"error": "unauthorized"}, 401)
            if path == "/api/admin/logs":
                with _logs_lock:
                    return self.send_json({"logs": list(_logs)})
            if path == "/api/admin/channels":
                disabled = load_disabled()
                return self.send_json({"channels": [
                    {"id": c["id"], "name": c["name"], "group": c["group"],
                     "codec": c.get("codec", ""), "disabled": c["id"] in disabled}
                    for c in state["channels"]]})
            if path == "/api/admin/overview":
                return self.send_json(admin_overview(self))
            return self.send_json({"error": "not found"}, 404)
        if path == "/api/tokens":
            if not self.can_manage(qs):
                return self.send_json({"error": "unauthorized"}, 401)
            save_stats()
            toks = [{**t, "stats": stats_for(t["token"])} for t in load_tokens()]
            known = {stats_key(t["token"]) for t in load_tokens()} | {"local"}
            others = [{"label": v.get("label", "主/环境 token"), "stats": {
                           "bytes": v.get("bytes", 0),
                           "today_bytes": v.get("days", {}).get(
                               datetime.now(TZ).strftime("%Y-%m-%d"), 0),
                           "requests": v.get("requests", 0), "last": v.get("last")}}
                      for k, v in load_stats().items() if k not in known]
            return self.send_json({"tokens": toks, "env_tokens": len(ENV_TOKENS),
                                   "local": stats_for(""), "others": others,
                                   "bases": share_bases(self)})
        if path == "/api/config":
            if not self.can_manage(qs):
                return self.send_json({"error": "unauthorized"}, 401)
            return self.send_json(load_config())
        self.send_json({"error": "not found"}, 404)
    def serve_logo(self, cid):
        ch = next((c for c in state["channels"] if c["id"] == cid), None)
        if not ch:
            return self.send_json({"error": "no logo"}, 404)
        cache = os.path.join(LOGO_DIR, cid + ".png")
        if not os.path.exists(cache) or os.path.getsize(cache) <= 500:
            # 只读本地秒回，不再现抓外部（超时堵死）；缺图给文字台标占位，刷新时后台补抓落本地
            import xml.sax.saxutils as xu
            name = xu.escape(ch["name"])
            svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="320" height="180">'
                   f'<rect width="320" height="180" rx="18" fill="#16233f"/>'
                   f'<text x="160" y="100" font-size="30" fill="#f5c542" text-anchor="middle" '
                   f'font-family="sans-serif">{name}</text></svg>').encode()
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Cache-Control", "max-age=3600")
            self.end_headers()
            return self.wfile.write(svg)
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
        if u.path == "/api/admin/login":
            try:
                payload = json.loads(raw or b"{}")
            except Exception:
                return self.send_json({"error": "bad json"}, 400)
            user = str(payload.get("user", ""))
            pw = str(payload.get("pass", ""))
            if not (ADMIN_USER and ADMIN_PASS):
                return self.send_json({"ok": True, "note": "未设置管理账号"})
            if secrets.compare_digest(user, ADMIN_USER) and secrets.compare_digest(pw, ADMIN_PASS):
                sid = secrets.token_urlsafe(32)
                with _sessions_lock:
                    _sessions[sid] = time.time() + 24 * 3600
                alog(f"管理员登录成功（{self.client_address[0]}）")
                secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
                body = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Set-Cookie", f"iptv_admin={sid}; HttpOnly; Path=/; Max-Age=86400; SameSite=Lax{secure}")
                self.end_headers()
                return self.wfile.write(body)
            alog(f"管理员登录失败（{self.client_address[0]}）")
            return self.send_json({"error": "账号或密码不对"}, 401)
        if u.path == "/api/admin/logout":
            m = re.search(r"iptv_admin=([^;]+)", self.headers.get("Cookie", ""))
            if m:
                with _sessions_lock:
                    _sessions.pop(m.group(1), None)
            body = json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Set-Cookie", "iptv_admin=; HttpOnly; Path=/; Max-Age=0; SameSite=Lax")
            self.end_headers()
            return self.wfile.write(body)
        if u.path == "/api/admin/channels/toggle":
            if not self.admin_ok():
                return self.send_json({"error": "unauthorized"}, 401)
            try:
                payload = json.loads(raw or b"{}")
            except Exception:
                return self.send_json({"error": "bad json"}, 400)
            cid = str(payload.get("id", ""))
            disabled = load_disabled()
            if payload.get("disabled"):
                disabled.add(cid)
            else:
                disabled.discard(cid)
            save_disabled(disabled)
            ch = next((c for c in state["channels"] if c["id"] == cid), None)
            alog(f"频道{'禁用' if payload.get('disabled') else '启用'}：{ch['name'] if ch else cid}")
            return self.send_json({"ok": True, "disabled": sorted(disabled)})
        if u.path in ("/api/tokens", "/api/tokens/delete"):
            if not self.can_manage(qs):
                return self.send_json({"error": "unauthorized"}, 401)
            try:
                payload = json.loads(raw or b"{}")
            except Exception:
                return self.send_json({"error": "bad json"}, 400)
            with tokens_lock:
                tokens = load_tokens()
                if u.path == "/api/tokens":
                    name = str(payload.get("name", "")).strip()[:40] or "朋友"
                    token = "iptv-" + secrets.token_hex(10)
                    tokens.append({"name": name, "token": token,
                                   "created": datetime.now(TZ).isoformat()})
                    save_tokens(tokens)
                    alog(f"生成 token：{name}")
                    return self.send_json({"ok": True, "name": name, "token": token, "bases": share_bases(self)})
                target = str(payload.get("token", ""))
                before = len(tokens)
                tokens = [t for t in tokens if t["token"] != target]
                save_tokens(tokens)
                alog("删除一个 token")
                return self.send_json({"ok": True, "deleted": before - len(tokens)})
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
            if not self.can_manage(qs):
                return self.send_json({"error": "unauthorized"}, 401)
            alog("手动刷新频道/EPG")
            threading.Thread(target=refresh, daemon=True).start()
            return self.send_json({"ok": True, "refreshing": True})
        if u.path == "/api/config":
            if not self.can_manage(qs):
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


def admin_overview(handler):
    disabled = load_disabled()
    chans = state["channels"]
    epg_cov = sum(1 for c in chans if state["epg"].get(c["name"]))
    now_cov = sum(1 for c in chans if now_next(c["name"])[0])
    try:
        logos = sum(1 for f in os.listdir(LOGO_DIR)
                    if os.path.getsize(os.path.join(LOGO_DIR, f)) > 500)
    except Exception:
        logos = 0
    replay = {"ok": False, "channels": None}
    try:
        target = os.environ.get("REPLAYD", "http://192.168.1.250:18083") + "/healthz"
        with urllib.request.urlopen(target, timeout=3) as r:
            d = json.loads(r.read() or b"{}")
            replay = {"ok": bool(d.get("ok", True)), "channels": d.get("channels")}
    except Exception as e:
        replay = {"ok": False, "error": str(e)[:80]}
    save_stats()
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    days7 = [(datetime.now(TZ) - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(6, -1, -1)]
    per_day = {d: 0 for d in days7}
    total = today_b = 0
    for v in load_stats().values():
        total += v.get("bytes", 0)
        today_b += v.get("days", {}).get(today, 0)
        for d in days7:
            per_day[d] += v.get("days", {}).get(d, 0)
    cfg = load_config()
    def mask(url):
        return re.sub(r"([?&][^=]*token=)[^&]*", r"\1***", url or "", flags=re.I)
    up = int(time.time() - START_TIME)
    return {
        "version": VERSION, "uptime_sec": up,
        "uptime": f"{up//86400}天{up%86400//3600}小时{up%3600//60}分",
        "channels": len(chans), "disabled": len(disabled),
        "groups": {**dict(collections.Counter(c["group"] for c in chans)),
                   "4K": sum(1 for c in chans if is_4k(c) and c["id"] not in disabled)},
        "epg_channels": len(state["epg"]), "epg_coverage": epg_cov,
        "now_coverage": now_cov, "logos": logos,
        "updated_at": state["updated_at"], "refreshing": state["refreshing"],
        "epg_status": state["epg_status"], "replay": replay,
        "traffic": {"total_bytes": total, "today_bytes": today_b,
                    "local": stats_for(""), "days7": [{"date": d, "bytes": per_day[d]} for d in days7]},
        "config": {"source": mask(cfg.get("source", "")), "epg_url": cfg.get("epg_url", ""),
                   "refresh_hours": REFRESH_HOURS, "stream_domain": STREAM_DOMAIN,
                   "public_base": PUBLIC_BASE, "lan_base": LAN_BASE,
                   "admin_login": bool(ADMIN_USER and ADMIN_PASS),
                   "env_tokens": len(ENV_TOKENS), "friend_tokens": len(load_tokens())},
        "bases": share_bases(handler)}

LOGIN_HTML = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>IPTV · 管理登录</title>
<style>body{margin:0;font-family:system-ui;background:#0b0f17;color:#e8edf5;display:flex;min-height:100vh;align-items:center;justify-content:center}
.card{background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.09);border-radius:16px;padding:28px;width:min(360px,90vw)}
h1{font-size:22px;margin:0 0 18px}label{display:block;color:#aeb9ca;margin:12px 0 6px;font-size:14px}
input{width:100%;box-sizing:border-box;background:#121826;color:#e8edf5;border:1px solid #26314a;border-radius:10px;padding:11px;font-size:15px}
button{width:100%;background:#2f7bff;color:#fff;border:0;border-radius:10px;padding:12px;font-size:15px;cursor:pointer;margin-top:18px}
.err{color:#ff7a7a;min-height:20px;font-size:14px;margin-top:10px}</style></head><body>
<div class="card"><h1>IPTV · 管理登录</h1>
<label>账号</label><input id="u" autocomplete="username">
<label>密码</label><input id="p" type="password" autocomplete="current-password">
<button onclick="login()">登录</button><div class="err" id="e"></div></div>
<script>
async function login(){const e=document.getElementById('e');e.textContent='';
try{const r=await fetch('/api/admin/login',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({user:document.getElementById('u').value.trim(),pass:document.getElementById('p').value})});
if(!r.ok){const d=await r.json().catch(()=>({}));throw new Error(d.error||('HTTP '+r.status));}
location.reload();}catch(err){e.textContent='登录失败：'+err.message;}}
document.addEventListener('keydown',ev=>{if(ev.key==='Enter')login();});
</script></body></html>"""

ADMIN_HTML = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>IPTV · 服务端</title>
<style>body{margin:0;font-family:system-ui;background:#0b0f17;color:#e8edf5}
.wrap{max-width:860px;margin:0 auto;padding:28px 18px}h1{font-size:26px;margin:0 0 4px}
.sub{color:#8b96a8;margin-bottom:22px}.card{background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.09);
border-radius:16px;padding:18px;margin-bottom:16px}label{display:block;color:#aeb9ca;margin:12px 0 6px;font-size:14px}
textarea,input{width:100%;box-sizing:border-box;background:#121826;color:#e8edf5;border:1px solid #26314a;
border-radius:10px;padding:11px;font-size:15px}button{background:#2f7bff;color:#fff;border:0;border-radius:10px;
padding:11px 22px;font-size:15px;cursor:pointer;margin-right:10px}.ghost{background:#1c2538;padding:8px 14px}
.stat{display:flex;gap:26px;flex-wrap:wrap}.stat b{font-size:24px;display:block}.stat span{color:#8b96a8;font-size:13px}
pre{white-space:pre-wrap;color:#aeb9ca;font-size:13px;word-break:break-all}
.tk{border:1px solid rgba(255,255,255,.09);border-radius:12px;padding:12px;margin:10px 0}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.row code{flex:1;word-break:break-all}
.addr{color:#aeb9ca;font-size:13px;margin:6px 0;word-break:break-all}.addr b{color:#e8edf5}
.ok{color:#5fd08a}.err{color:#ff7a7a}</style></head><body><div class="wrap">
<div style="display:flex;justify-content:space-between;align-items:start"><div>
<h1>IPTV · 服务端</h1><div class="sub">电信 IPTV · EPG 节目单 · 台标 · <span id="ver"></span></div></div>
<button class="ghost" onclick="logout()">退出登录</button></div>
<div class="card"><div class="stat">
<div><b id="n">-</b><span>频道数</span></div>
<div><b id="t">-</b><span>最后更新</span></div>
<div><b id="e">-</b><span>EPG</span></div></div><pre id="src"></pre></div>
<div class="card"><label>系统状态</label><div class="stat" id="ovstat">加载中…</div>
<pre id="ovdetail"></pre></div>
<div class="card"><label>流量总览（服务端代理流量）</label><div class="stat" id="tfstat"></div>
<div id="chart" style="display:flex;align-items:flex-end;gap:8px;height:120px;margin-top:14px"></div>
<div style="display:flex;gap:8px" id="chartx"></div></div>
<div class="card"><label>频道管理（禁用后四端不显示）</label>
<input id="chq" placeholder="搜索频道…" oninput="renderChans()">
<div id="chlist" style="max-height:360px;overflow:auto;margin-top:10px">加载中…</div></div>
<div class="card"><label>我们的节目单地址（对外输出这个）</label><div id="ownepg">加载中…</div>
<div class="addr">节目单由我们自己的服务端生成：外部双源 + 电信机顶盒抄录合并后输出，别人填上面地址即可。</div>
<details style="margin-top:10px"><summary style="cursor:pointer;color:#aeb9ca">高级设置（数据源）</summary>
<label>电信 IPTV 订阅源地址（含口令，仅登录后可见）</label><input id="source" type="password" placeholder="https://…/playlist.m3u?r2h-token=…">
<label>外部 EPG 数据源（只是数据源，对外输出是上面我们自己的节目单）</label><input id="epg">
<div class="addr">外部双源与电信抄录合并去重，电信原版优先；改这里只影响数据来源，不影响对外节目单地址。</div>
</details>
<div style="margin-top:16px"><button onclick="save()">保存并刷新</button>
<button class="ghost" onclick="refresh()">立即刷新</button></div><pre id="msg"></pre></div>
<div class="card"><label>访问 Token（分享给朋友，每人一个，删掉即失效）</label>
<div id="tokens">加载中…</div>
<div style="display:flex;gap:10px;margin-top:12px"><input id="tkname" placeholder="备注，如朋友名字" style="flex:1">
<button id="addbtn" onclick="addToken()">生成 Token</button></div><pre id="tkmsg"></pre></div>
<div class="card"><label>分享地址（局域网 / 外网）</label><div id="addr">加载中…</div>
<label>成品订阅</label><div id="pl"></div></div>
<div class="card"><label>配置（脱敏）</label><pre id="cfgview">加载中…</pre></div>
<div class="card"><label>日志（最近 200 行）</label>
<button class="ghost" onclick="loadLogs()">刷新日志</button><pre id="logs">加载中…</pre></div></div>
<script>
const $=id=>document.getElementById(id);
const TK=new URLSearchParams(location.search).get('token')||'';
const tq=TK?('?token='+encodeURIComponent(TK)):'';
let BASES={lan:'',public:'',current:location.origin};
function esc(x){return String(x==null?'':x).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/"/g,'&quot;');}
function shareHtml(token){
  const sets=[['局域网',BASES.lan],['外网',BASES.public]];
  let h='';
  for(const [label,base] of sets){
    if(!base){h+='<div class="addr"><b>'+label+'</b>：未配置（服务端设 '+(label==='外网'?'PUBLIC_BASE':'LAN_BASE')+' 环境变量后显示）</div>';continue;}
    const web=base+'/?token='+encodeURIComponent(token);
    const pl=base+'/playlist.m3u?token='+encodeURIComponent(token);
    h+='<div class="addr"><b>'+label+' Web</b>：'+esc(web)+' <button class="ghost" onclick="copyTk(this.dataset.v)" data-v="'+esc(web)+'">复制</button></div>';
    h+='<div class="addr"><b>'+label+' 订阅</b>：'+esc(pl)+' <button class="ghost" onclick="copyTk(this.dataset.v)" data-v="'+esc(pl)+'">复制</button></div>';
    h+='<div class="addr"><b>'+label+' App</b>：服务器 '+esc(base)+' <button class="ghost" onclick="copyTk(this.dataset.v)" data-v="'+esc(base)+'">复制地址</button> 口令 '+esc(token)+' <button class="ghost" onclick="copyTk(this.dataset.v)" data-v="'+esc(token)+'">复制口令</button></div>';
  }
  return h;
}
function renderAddr(){
  const lan=BASES.lan||'未配置（设 LAN_BASE）', pub=BASES.public||'未配置（设 PUBLIC_BASE，如 https://你的域名:8888）';
  $('addr').innerHTML='<div class="addr"><b>局域网</b>：'+esc(lan)+'</div><div class="addr"><b>外网</b>：'+esc(pub)+'</div><div class="addr">当前访问：'+esc(BASES.current||location.origin)+'</div>';
  renderOwnEpg();
  $('pl').innerHTML='<div class="addr"><b>局域网订阅</b>：'+esc(BASES.lan?BASES.lan+'/playlist.m3u?token=朋友的token':'未配置')+'</div><div class="addr"><b>外网订阅</b>：'+esc(BASES.public?BASES.public+'/playlist.m3u?token=朋友的token':'未配置')+'</div>';
}
renderAddr();
function renderOwnEpg(){const el=$('ownepg');if(!el)return;
const lan=BASES.lan?BASES.lan+'/epg.xml':'未配置 LAN_BASE';
const pub=BASES.public?BASES.public+'/epg.xml?token=朋友的token':'未配置 PUBLIC_BASE';
el.innerHTML='<div class="addr"><b>局域网</b>：'+esc(lan)+(BASES.lan?' <button class="ghost" onclick="copyTk(this.dataset.v)" data-v="'+esc(lan)+'">复制</button>':'')+'</div>'
+'<div class="addr"><b>外网</b>：'+esc(pub)+(BASES.public?' <button class="ghost" onclick="copyTk(this.dataset.v)" data-v="'+esc(BASES.public+'/epg.xml')+'">复制</button>':'')+'</div>';}
renderOwnEpg();
async function load(){try{const s=await(await fetch('/api/status'+tq)).json();
$('n').textContent=s.channels;$('t').textContent=(s.updated_at||'-').slice(5,16).replace('T',' ');
$('e').textContent=s.epg||'-';
$('src').textContent=(s.sources||[]).map(x=>x.channels+' 个频道  '+x.url+(x.error?'  错误:'+x.error:'')).join('\n');
const c=await(await fetch('/api/config'+tq)).json();
$('source').value=c.source||'';$('epg').value=c.epg_url||'';}catch(e){$('src').textContent='状态加载失败：'+e.message;}}
async function save(){try{const body={source:$('source').value,epg_url:$('epg').value};
const r=await fetch('/api/config'+tq,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
if(!r.ok)throw new Error('HTTP '+r.status);
$('msg').textContent='已保存，正在刷新…';setTimeout(load,3000);}catch(e){$('msg').textContent='保存失败：'+e.message;}}
async function refresh(){try{await fetch('/api/refresh'+tq,{method:'POST'});$('msg').textContent='刷新中…';setTimeout(load,3000);}catch(e){$('msg').textContent='刷新失败：'+e.message;}}
function fmtB(n){n=n||0;if(n>=1073741824)return (n/1073741824).toFixed(2)+' GB';
if(n>=1048576)return (n/1048576).toFixed(1)+' MB';if(n>=1024)return (n/1024).toFixed(0)+' KB';return n+' B';}
function statLine(st){if(!st)return '';return '<div class="addr">总流量 '+fmtB(st.bytes)+' · 今日 '+fmtB(st.today_bytes)+' · 请求 '+st.requests+' 次 · 最近 '+(st.last?st.last.slice(5,16).replace('T',' '):'未使用')+'</div>';}
async function loadTokens(){try{
const r=await fetch('/api/tokens'+tq);const d=await r.json();
if(!r.ok)throw new Error(d.error==='unauthorized'?'无权限：请在局域网打开管理页，或在地址后加 ?token=主token':'HTTP '+r.status);
if(d.bases)BASES=d.bases;renderAddr();
$('tokens').innerHTML=(d.tokens||[]).map(t=>
'<div class="tk"><div class="row"><b style="min-width:90px">'+esc(t.name)+'</b><code>'+esc(t.token)+'</code>'+
'<button class="ghost" onclick="copyTk(this.dataset.v)" data-v="'+esc(t.token)+'">复制</button>'+
'<button class="ghost" onclick="delToken(this.dataset.v)" data-v="'+esc(t.token)+'">删除</button></div>'+
statLine(t.stats)+shareHtml(t.token)+'</div>').join('')
||'<pre>暂无朋友 token，填备注点生成即可</pre>';
let extra='局域网流量 '+fmtB(d.local&&d.local.bytes)+'（今日 '+fmtB(d.local&&d.local.today_bytes)+'）';
(d.others||[]).forEach(o=>{extra+='\n'+o.label+' 总流量 '+fmtB(o.stats.bytes)+' · 今日 '+fmtB(o.stats.today_bytes)+' · 最近 '+(o.stats.last?o.stats.last.slice(5,16).replace('T',' '):'未使用');});
if(d.env_tokens)extra+='\n另有 '+d.env_tokens+' 个环境变量 token（主 token，不在此删除）';
extra+='\n注：App 直连 5140 的流不经服务端，统计不到；只统计服务端代理的流量。';
if(!$('tkmsg').dataset.keep)$('tkmsg').textContent=extra;
}catch(e){$('tokens').innerHTML='<pre class="err">token 列表加载失败：'+esc(e.message)+'</pre>';}}
async function copyTk(t){try{await navigator.clipboard.writeText(t);$('tkmsg').innerHTML='<span class="ok">已复制：'+esc(t)+'</span>';}
catch(e){const ta=document.createElement('textarea');ta.value=t;document.body.appendChild(ta);ta.select();document.execCommand('copy');ta.remove();$('tkmsg').innerHTML='<span class="ok">已复制：'+esc(t)+'</span>';}}
async function addToken(){const name=$('tkname').value.trim();const btn=$('addbtn');btn.disabled=true;btn.textContent='生成中…';
try{const r=await fetch('/api/tokens'+tq,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name})});
const d=await r.json().catch(()=>({}));
if(!r.ok||!d.ok)throw new Error(d.error==='unauthorized'?'无权限：请在局域网打开管理页，或在地址后加 ?token=主token':(d.error||('HTTP '+r.status)));
if(d.bases)BASES=d.bases;renderAddr();
$('tkmsg').dataset.keep='1';
$('tkmsg').innerHTML='<span class="ok">已生成 '+esc(d.name)+'，token：'+esc(d.token)+'</span>';
$('tkname').value='';await loadTokens();
}catch(e){$('tkmsg').innerHTML='<span class="err">生成失败：'+esc(e.message)+'</span>';}
finally{btn.disabled=false;btn.textContent='生成 Token';}}
async function delToken(t){if(!confirm('删掉后该 token 立即失效，确定？'))return;
try{const r=await fetch('/api/tokens/delete'+tq,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token:t})});
if(!r.ok)throw new Error('HTTP '+r.status);
delete $('tkmsg').dataset.keep;$('tkmsg').textContent='已删除';loadTokens();}
catch(e){$('tkmsg').innerHTML='<span class="err">删除失败：'+esc(e.message)+'</span>';}}
let ALLCH=[];
async function logout(){await fetch('/api/admin/logout',{method:'POST'});location.reload();}
async function loadOverview(){try{const d=await(await fetch('/api/admin/overview')).json();
$('ver').textContent='v'+d.version+' · 运行 '+d.uptime;
const cell=(v,l)=>'<div><b>'+v+'</b><span>'+l+'</span></div>';
$('ovstat').innerHTML=cell(d.channels,'频道（禁用 '+d.disabled+'）')+cell(d.epg_coverage+'/'+d.channels,'EPG覆盖')
+cell(d.now_coverage,'正在播有节目')+cell(d.logos,'本地台标')
+cell(d.replay.ok?('正常 '+(d.replay.channels||'')):'异常','回看服务');
$('ovdetail').textContent='分组：'+Object.entries(d.groups).map(([k,v])=>k+' '+v).join(' · ')
+'\n最后更新：'+(d.updated_at||'-')+(d.refreshing?'（刷新中）':'')+'\nEPG：'+d.epg_status
+(d.replay.error?'\n回看错误：'+d.replay.error:'');
$('tfstat').innerHTML=cell(fmtB(d.traffic.today_bytes),'今日流量')+cell(fmtB(d.traffic.total_bytes),'总流量')
+cell(fmtB(d.traffic.local.today_bytes),'局域网今日')+cell(fmtB(d.traffic.local.bytes),'局域网总计');
const days=d.traffic.days7,mx=Math.max(1,...days.map(x=>x.bytes));
$('chart').innerHTML=days.map(x=>'<div title="'+x.date+' '+fmtB(x.bytes)+'" style="flex:1;background:#2f7bff;border-radius:6px 6px 0 0;height:'
+Math.max(2,Math.round(x.bytes/mx*110))+'px"></div>').join('');
$('chartx').innerHTML=days.map(x=>'<div style="flex:1;text-align:center;color:#8b96a8;font-size:12px">'
+x.date.slice(5)+'<br>'+fmtB(x.bytes)+'</div>').join('');
$('cfgview').textContent=JSON.stringify(d.config,null,2);
}catch(e){$('ovstat').textContent='状态加载失败：'+e.message;}}
async function loadChans(){try{const d=await(await fetch('/api/admin/channels')).json();
ALLCH=d.channels||[];renderChans();}catch(e){$('chlist').textContent='频道加载失败：'+e.message;}}
function renderChans(){const q=($('chq').value||'').trim();
const list=ALLCH.filter(c=>!q||c.name.includes(q)||c.group.includes(q));
$('chlist').innerHTML=list.map(c=>'<div class="row" style="padding:7px 0;border-bottom:1px solid rgba(255,255,255,.06)">'
+'<span style="flex:1;'+(c.disabled?'color:#8b96a8;text-decoration:line-through':'')+'">'+esc(c.name)
+' <small style="color:#8b96a8">'+esc(c.group)+(c.codec==='hevc'?' · 4K HEVC':'')+'</small></span>'
+'<button class="ghost" onclick="toggleChan(this.dataset.id,'+(!c.disabled)+')" data-id="'+esc(c.id)+'">'
+(c.disabled?'启用':'禁用')+'</button></div>').join('')||'<pre>无匹配频道</pre>';}
async function toggleChan(id,disabled){await fetch('/api/admin/channels/toggle',{method:'POST',
headers:{'Content-Type':'application/json'},body:JSON.stringify({id,disabled})});
const c=ALLCH.find(x=>x.id===id);if(c)c.disabled=disabled;renderChans();loadOverview();}
async function loadLogs(){try{const d=await(await fetch('/api/admin/logs')).json();
$('logs').textContent=(d.logs||[]).join('\n')||'暂无日志';}catch(e){$('logs').textContent='日志加载失败';}}
load();loadTokens();loadOverview();loadChans();loadLogs();
</script></body></html>"""

def scheduler():
    while True:
        refresh()
        time.sleep(REFRESH_HOURS * 3600)

def stats_saver():
    while True:
        time.sleep(10)
        try:
            save_stats()
        except Exception:
            pass

if __name__ == "__main__":
    threading.Thread(target=scheduler, daemon=True).start()
    threading.Thread(target=stats_saver, daemon=True).start()
    print(f"hongbo-tv server on :{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
