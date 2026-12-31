#!/usr/bin/env python3
"""洪波电视回看转发服务（NAS 宿主机运行，需克隆机顶盒身份 stb0 接口）。
GET /replay?channel=<电信频道名>&start=<epoch毫秒>  -> TS 流
GET /healthz
凭据配置 /opt/hongbo-tv/replay-config.json（600），频道映射 /opt/hongbo-tv/telecom_channels.json
"""
import json, http.client, urllib.parse, socket, time, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CFG = json.load(open("/opt/hongbo-tv/replay-config.json"))
CHANS = json.load(open("/opt/hongbo-tv/telecom_channels.json"))
HOST = "192.168.48.4"; SRC = "10.214.69.254"
UA = "CTC RTSP 1.0 ZTE Ltd RTSP Client V2.0 guid-10.214.69.254/B0E09905-C867-2CE7-16D7-459EEE02D630;CTC/2.0"

def backend(method, path, body=None):
    c = http.client.HTTPConnection(HOST, 33200, timeout=20, source_address=(SRC, 0))
    h = {"Cookie": CFG["cookie"], "User-Agent": "B700-V2A"}
    if body: h["Content-Type"] = "application/json"
    c.request(method, path, body=json.dumps(body) if body else None, headers=h)
    r = c.getresponse(); b = r.read(); c.close(); return b

def find_channel(name):
    if name in CHANS: return CHANS[name]
    base = name.replace("高清","").replace(" ","")
    for k, v in CHANS.items():
        if k.replace("高清","").replace(" ","") == base: return v
    # CCTV-1 综合 -> CCTV-1
    import re
    m = re.match(r"(CCTV-\d+)", name)
    if m:
        for k, v in CHANS.items():
            if k.startswith(m.group(1)) and k.replace("高清","") == m.group(1): return v
    return None

def play_url(channel_name, start_ms):
    ch = find_channel(channel_name)
    if not ch: raise ValueError("channel not found: " + channel_name)
    body = {"queryChannel": {"channelIDs": [ch["ID"]]},
            "queryPlaybill": {"type": "1", "startTime": str(start_ms - 3600000),
                              "endTime": str(start_ms + 3600000), "count": "50", "offset": "0",
                              "isFillProgram": "1", "mustIncluded": "0"}, "needChannel": "1"}
    d = json.loads(backend("POST", "/VSP/V3/QueryPlaybillList", body))
    progs = d["channelPlaybills"][0]["playbillLites"]
    prog = None
    for p in progs:
        if int(p["startTime"]) <= start_ms < int(p["endTime"]): prog = p; break
    if not prog and progs: prog = min(progs, key=lambda p: abs(int(p["startTime"]) - start_ms))
    if not prog: raise ValueError("no program")
    params = dict(CFG["tvod_params"])
    params.update({"CHANNELNUM": ch["channelNO"], "CHANNELID": ch["ID"], "PROGID": prog["ID"],
                   "DATEINDEX": "1", "channelName": ch["name"]})
    txt = backend("GET", "/EPG/jsp/hbdx20tv/en/datajsp/play_getTvodPlayUrl.jsp?" + urllib.parse.urlencode(params)).decode("utf-8", "ignore")
    d2 = json.loads(txt[txt.find("{"):])
    if not d2.get("playUrl"): raise ValueError("no playUrl")
    return d2["playUrl"], prog.get("name", "")

def rtsp_stream(url, wfile):
    def connect(u):
        p = urllib.parse.urlparse(u)
        s = socket.socket(); s.bind((SRC, 0)); s.settimeout(15)
        s.connect((p.hostname, p.port or 554)); return s
    def read_resp(s):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = s.recv(4096)
            if not chunk: break
            data += chunk
        head, _, rest = data.partition(b"\r\n\r\n")
        cl = 0
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"): cl = int(line.split(b":")[1])
        while len(rest) < cl:
            chunk = s.recv(4096)
            if not chunk: break
            rest += chunk
        return head.decode("utf-8", "ignore"), rest
    s = connect(url); cseq = 1
    s.sendall(f"DESCRIBE {url} RTSP/1.0\r\nCSeq: {cseq}\r\nAccept: application/sdp\r\nUser-Agent: {UA}\r\n\r\n".encode()); cseq += 1
    head, _ = read_resp(s)
    if " 30" in head.splitlines()[0]:
        for line in head.splitlines():
            if line.lower().startswith("location:"): url = line.split(":", 1)[1].strip()
        s.close(); s = connect(url)
        s.sendall(f"DESCRIBE {url} RTSP/1.0\r\nCSeq: {cseq}\r\nAccept: application/sdp\r\nUser-Agent: {UA}\r\n\r\n".encode()); cseq += 1
        head, _ = read_resp(s)
    transport = ("MP2T/RTP/TCP;unicast;client_address=10.214.69.254;interleaved=0-1,"
                 "MP2T/TCP;unicast;client_address=10.214.69.254;interleaved=0-1")
    s.sendall(f"SETUP {url} RTSP/1.0\r\nCSeq: {cseq}\r\nTransport: {transport}\r\nUser-Agent: {UA}\r\n\r\n".encode()); cseq += 1
    head, _ = read_resp(s)
    session = ""
    for line in head.splitlines():
        if line.lower().startswith("session:"): session = line.split(":", 1)[1].strip().split(";")[0]
    s.sendall(f"PLAY {url} RTSP/1.0\r\nCSeq: {cseq}\r\nSession: {session}\r\nUser-Agent: {UA}\r\nScale: 1.0\r\nRange: npt=0.000-\r\n\r\n".encode()); cseq += 1
    head, buf = read_resp(s)
    if "200" not in head.splitlines()[0]: raise ValueError("PLAY failed: " + head.splitlines()[0])
    # strip interleaved $ + RTP headers, output TS
    s.settimeout(20)
    while True:
        # parse frames from buf
        while len(buf) >= 4:
            if buf[0:1] == b"$":
                length = int.from_bytes(buf[2:4], "big")
                if len(buf) < 4 + length: break
                frame = buf[4:4+length]; buf = buf[4+length:]
                # RTP header 12 bytes if version 2
                if len(frame) > 12 and (frame[0] >> 6) == 2:
                    payload = frame[12:]
                else:
                    payload = frame
                # align to TS sync
                idx = payload.find(b"\x47")
                if idx >= 0: wfile.write(payload[idx:])
            else:
                idx = buf.find(b"$")
                if idx < 0: buf = b""; break
                buf = buf[idx:]
        chunk = s.recv(65536)
        if not chunk: break
        buf += chunk

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        u = urllib.parse.urlparse(self.path); qs = urllib.parse.parse_qs(u.query)
        if u.path == "/healthz":
            body = json.dumps({"ok": True, "channels": len(CHANS)}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
            return self.wfile.write(body)
        if u.path == "/replay" or u.path.startswith("/replay/"):
            try:
                channel = qs.get("channel", [""])[0] or urllib.parse.unquote(u.path[len("/replay/"):])
                start = int(qs.get("start", ["0"])[0])
                if not start and qs.get("playseek"):
                    # playseek=yyyyMMddHHmmss-yyyyMMddHHmmss（本地时间，5140 播放器 catchup）
                    ps = qs["playseek"][0].split("-")[0]
                    dt = datetime.datetime.strptime(ps, "%Y%m%d%H%M%S")
                    start = int(dt.timestamp() * 1000)
                url, prog = play_url(channel, start)
                self.send_response(200)
                self.send_header("Content-Type", "video/MP2T")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                rtsp_stream(url, self.wfile)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                try:
                    body = json.dumps({"error": str(e)}, ensure_ascii=False).encode()
                    self.send_response(502); self.send_header("Content-Type", "application/json"); self.end_headers()
                    self.wfile.write(body)
                except Exception: pass
            return
        self.send_response(404); self.end_headers()

if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 18083), H).serve_forever()
