# 河北电信 IPTV 抓流与自研客户端完整技术文档

> 记录环境：中国电信（河北），中兴机顶盒 B860AV1.1-T2，主路由中兴 AX5400 Pro，多网口 NAS（飞牛 fnOS）。
> 成果：电信直播频道组播转 HTTP、原生频道/节目单同步、台标本地库、电信原版回看、OpenWrt 式 DHCP 仿真 + 3DES 自动认证全自动、自研四端客户端（Web / 安卓手机 / 安卓 TV / Windows）。服务端 v1.1.15，324 个频道（已删购物/临时/测试频道）。
> 说明：本文所有口令、token、MAC、账号、boxid、stbid、会话 cookie 均为 `<占位符>`，必须自己抓包获取；域名用示例 `iptv.example.com`；局域网 IP 用示例 `192.168.1.250`（NAS），按自己网络改。文中电信内网地址段（如 `10.214.x.x`、`192.168.48.x`）是河北电信的实际规律示例，你的线路可能不同，以抓包为准。

---

## 0. 最终效果速查

| 项目 | 值 |
|---|---|
| 直播来源 | 河北电信 IPTV 组播 `239.254.x.x`，各频道不同 UDP 端口，RTP/TS，1080i H.264 + MP2 音频，约 8.7 Mbps/路 |
| 频道数 | 电信原生表 344 个带组播地址；服务端展示 324 个（删购物6+临时/测试8，余慢直播等真实内容） |
| 组播转 HTTP | NAS 宿主机 `rtp2httpd`（源码改超时静态编译），监听 `5140`，订阅 `http://192.168.1.250:5140/playlist.m3u?r2h-token=<口令>` |
| 自研服务端 | Docker 容器，端口 `18082`，频道/EPG/台标/回看 API + Web 播放器 |
| 回看服务 | NAS 宿主机 `replayd`，端口 `18083`，克隆机顶盒身份拉电信 RTSP 回看转 HTTP TS |
| EPG | 电信原生节目单优先（152/344 频道有单，5天约23536条）+ 双外部源合并补缺 + 网桥抄录 |
| 全自动仿真 | DHCP仿真(MAC克隆+option60/12)+3DES自动认证+保活失效重登+原生同步，盒子关机常驻 |
| 多token/流量 | 管理后台生成朋友token，局域网/外网双地址分享，按token统计流量（含局域网桶） |
| 管理后台 | 账号密码登录、系统状态、流量图、频道禁用、日志、手动刷新 |
| 台标 | 下载到 NAS 本地 `data/logos/`，不再依赖外链 |
| 客户端 | Web、安卓手机（minSdk 26）、安卓 TV（minSdk 23 兼容安卓 6.0）、Windows portable |
| 机顶盒 | 平时关机即可，直播不依赖盒子开机；回看靠 NAS 克隆身份 |

核心结论先行：

1. **直播是组播**，只要 NAS 能进 IPTV 二层网络，发 IGMP 加入就能收，不需要机顶盒认证。
2. **回看是单播 RTSP**，电信只认机顶盒的 MAC/IP，必须克隆机顶盒身份才能拉。
3. 两条链路完全独立，分别解决。

---

## 1. 总体架构

```
                        ┌──────────── 电信机房 ────────────┐
                        │  组播源 239.254.x.x (RTP/TS)     │
                        │  VSP 后台 (EPG/回看接口)          │
                        │  RTSP 回看服务器 :554             │
                        └──────────────┬───────────────────┘
                                   光猫
                          ┌──────────┴──────────┐
                     上网口                  IPTV 口（单独一根线）
                          │                      │
                       主路由 WAN           光猫 IPTV 口直连 NAS 网桥
                          │                      │
                    家庭局域网 192.168.1.0/24     │
                          │              ┌───────┴────────┐
                          │              │  NAS 网桥 br-iptv │
                          │              │  enp1s0f1(上行千兆)│
                          │              │  enp1s0f0(机顶盒侧)│── 机顶盒（平时关机）
                          │              └───────┬────────┘
                          │                      │ 网桥上加 IPTV 网段 IP
                    ┌─────┴──────────────────────┴─────────────────┐
                    │                    NAS                        │
                    │  rtp2httpd :5140   组播→HTTP，内置播放器       │
                    │  服务端容器 :18082  频道/EPG/台标/Web 播放器   │
                    │  replayd :18083    回看 RTSP→HTTP TS          │
                    │  stb-clone         veth 克隆机顶盒 MAC/IP     │
                    │  epg-sniffer       网桥抄录电信节目单          │
                    └─────┬────────────────────────────────────────┘
                          │ 局域网直连 / HTTPS 反代（只开一个端口）
              ┌───────────┼────────────┬──────────────┐
           Web 浏览器   安卓手机      安卓 TV 盒子    Windows
```

数据流三条：

- **直播**：客户端 → 5140（直连）或 18082 代理 → rtp2httpd 发 IGMP 加入组播组 → TS 流回客户端。
- **节目单/台标**：客户端 → 18082 API；服务端定时拉外部 EPG 合并，网桥抄录的电信原版优先。
- **回看**：客户端点过去节目 → 18082 `/replay` → 18083 replayd 以克隆身份调电信接口拿 RTSP 地址 → 拉 TS 转发。

为什么要三层（5140 / 18082 / 18083）而不是一个程序全包：

- rtp2httpd 必须跑在宿主机、绑物理网桥接口发 IGMP，进 Docker 网络命名空间很别扭；
- 18082 是普通 Web 服务，Docker 化好维护、好升级；
- replayd 必须绑克隆接口的源 IP 发单播，也得在宿主机；
- 三层解耦，任何一层挂了不影响另外两层，排查也清楚。

---

## 2. 硬件与网络前提

### 2.1 你需要什么

- 电信 IPTV 业务已开通，机顶盒能正常看；
- 一台**多网口 NAS**（至少 2 个空闲网口给网桥串接；本文 NAS 有 4 口：现用口 + 3 空闲）；
- 主路由能看到 IPTV 设置（本文：中兴 AX5400 Pro，IPTV 设置选「不使用光猫 IPTV 口」单线复用、VLAN ID 关、机顶盒绑定某个 LAN 口；光猫实际两根线，上网一根、IPTV 单独一根）；
- NAS 有 root / sudo（建网桥、抓包、systemd 服务都要）。

### 2.2 为什么用 NAS 网桥串接抓包

机顶盒和路由器之间串进 NAS 的两个网口，建 Linux 网桥 `br-iptv`：

```
路由器 LAN(IPTV) ── enp1s0f1 ─┐
                               ├─ br-iptv（透明转发）
机顶盒 ──────────── enp1s0f0 ─┘
```

好处：

- 对机顶盒和路由器完全透明，认证、播放、换台都不受影响；
- NAS 能在物理口上抓到机顶盒全部流量（DHCP、认证、频道列表、EPG、RTSP）；
- 网桥本身可以加一个 IPTV 网段 IP，NAS 直接以这个身份发 IGMP 收组播；
- 以后克隆机顶盒、抄节目单都靠这个位置。

注意事项（实测踩坑）：

- **抓包要在物理口上抓**（`enp1s0f0`），网桥口 `br-iptv` 上抓不到转发流量（Linux 网桥转发不经过本机协议栈的抓包点，至少 raw socket 抓不到）；
- **fnOS 曾把 `enp1s0f0` 踢出网桥**，导致机顶盒认证失败。排查第一件事：`ls /sys/class/net/br-iptv/brif` 确认两个口都在桥里；
- 机顶盒侧口可能是百兆（本文 enp1s0f0 百兆、上行 enp1s0f1 千兆），一路直播约 8.7 Mbps，百兆够用，但别指望它跑多路 4K；
- 网桥要开混杂模式、关组播侦听（multicast snooping），否则组播可能被桥过滤。

### 2.3 与四川方案的区别

网上流传的四川电信方案是把光猫 iTV 口插进路由器普通 LAN 口、把 IPTV 二层并进家庭 LAN，NAS 在 LAN 口发 IGMP。河北这边路由器做了 IPTV 绑定、机顶盒走独立通道，并网方案不适用，所以走 NAS 网桥串接。原理相通：**让 NAS 进入 IPTV 二层广播域**。你的线路哪种能通，抓包验证，别照抄接线。

---

## 3. 抓包：摸清电信的底

### 3.1 工具

NAS 上没有 tcpdump 也没关系，Python raw socket 足够：

```python
import socket
s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.ntohs(3))  # ETH_P_ALL
s.bind(("enp1s0f0", 0))  # 机顶盒侧物理口
while True:
    pkt, _ = s.recvfrom(65535)
    # 解析以太网/IP/UDP/TCP 头，按端口过滤打印
```

要点：只打印摘要（时间、源/目的 IP:端口、协议、长度、HTTP 首行），**不要把含账号标识的完整日志长期留存**，分析完删掉。

### 3.2 抓到的关键信息（河北电信实测）

机顶盒开机 DHCP：

| 项 | 值（示例规律，以你抓包为准） |
|---|---|
| 机顶盒 IPTV IP | `10.214.69.254`（`10.214.x.x` 段） |
| 子网 | `/19` |
| 网关/DHCP 服务器 | `10.214.64.1` |
| DNS | 电信内网 DNS 两个 |
| DHCP option 60 (Vendor Class) | `HEITV`（河北 IPTV 标识，克隆时可能要用） |

频道列表接口（机顶盒开机后请求）：

```
GET http://<频道接口主机>:8087/IPTV-Interfaces/hebeitelecom/tv/queryChannels?devicestbid=<你的stbid>
```

返回全部频道及组播地址。`devicestbid` 是设备标识，自己抓、自己用，不要外传。

直播组播规律：

- 组播地址 `239.254.x.x`，每频道独立 UDP 端口（不是四川那种统一 5140 端口）；
- 载荷 RTP 封装 MPEG-TS，1080i H.264 + MP2 音频；
- 示例：CCTV-1 = `239.254.200.45:8008`，CCTV-5 高清 = `239.254.201.153:7206`（地址可能随电信调整，以抓包/频道接口为准）。

### 3.3 用 51zmt 对照验证

公开组播查询站 51zmt（`https://epg.51zmt.top:8001/multicast/`）有各省电信频道表，河北电信 id=15：

```
GET https://epg.51zmt.top:8001/multicast/api/channels/15/
```

返回 346 频道：频道名、组播地址、回看 RTSP 地址（`replay_url`，电信内网主机）。与抓包对照：CCTV-1、CCTV-5 高清组播地址完全对上，确认表可用，直接拿它生成 M3U，省得自己扫。注意：

- 该站偶尔不可达（实测有整晚超时），频道表要**落盘缓存**，别每次启动现拉；
- 表里的 `replay_url` 是 RTSP 内网地址，家里设备直连拉不到（见第 6 节），只能作参考；
- 最终以自己抓包/频道接口为准，表只是捷径。

### 3.4 最小验证：IGMP 加入出流

网桥加 IP 后验证组播可达：

```bash
sudo ip addr add 10.214.69.250/19 dev br-iptv   # 同网段空闲 IP，别和机顶盒撞
```

```python
import socket, struct, time
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("", 8008))  # CCTV-1 端口示例
mreq = struct.pack("4s4s", socket.inet_aton("239.254.200.45"),
                   socket.inet_aton("10.214.69.250"))  # 网桥 IP
s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
s.settimeout(5)
total = 0; t0 = time.time()
while time.time() - t0 < 8:
    try: total += len(s.recvfrom(65535)[0])
    except socket.timeout: break
print("bytes", total)  # 8 秒约 8.7MB 即成功
```

实测 CCTV-1 / CCTV-5 高清 8 秒各约 8.7 MB，1080i H.264 + MP2。**机顶盒关机后组播照样出流**——直播不依赖盒子开机，这是整个方案成立的地基。

扫描提醒：不要高并发扫组播组，会触发光猫/OLT 限制甚至打崩老设备；单路小批量、等够开通延迟（几秒到几十秒）。


---

## 4. 组播转 HTTP：rtp2httpd（5140）

### 4.1 为什么选 rtp2httpd

开源项目 stackia/rtp2httpd，专为国内 IPTV 优化：组播转 HTTP 单播、内置 Web 播放器、EPG、时移回看（catchup）、udpxy 兼容 URL、token 鉴权、X-Forwarded-For/Proto 识别。纯 C，静态编译约 2 MB，NAS 宿主机直接跑。

### 4.2 必须改源码：组播超时

官方源码 `src/stream.h` 写死：

```c
#define MCAST_TIMEOUT_SEC 1
```

加入组播 1 秒收不到数据就判失败返回 503。光猫开通组播要几秒，必须改大：

```bash
git clone https://github.com/stackia/rtp2httpd
cd rtp2httpd
sed -i 's/#define MCAST_TIMEOUT_SEC 1$/#define MCAST_TIMEOUT_SEC 30/' src/stream.h
cmake -B build -DCMAKE_BUILD_TYPE=Release \
      -DCMAKE_C_FLAGS="-static" -DCMAKE_EXE_LINKER_FLAGS="-static"
cmake --build build -j$(nproc)
# 产物 build/rtp2httpd，静态链接，拷到 NAS /opt/rtp2httpd/
```

### 4.3 网桥与服务配置

开机自启脚本建网桥（`iptv-bridge.sh` + systemd `iptv-bridge.service`）：

```bash
ip link add br-iptv type bridge
ip link set enp1s0f0 master br-iptv
ip link set enp1s0f1 master br-iptv
ip link set enp1s0f0 promisc on
ip link set enp1s0f1 promisc on
echo 0 > /sys/class/net/br-iptv/bridge/multicast_snooping
ip addr add 10.214.69.250/19 dev br-iptv
ip link set br-iptv up
```

rtp2httpd 配置要点（`/opt/rtp2httpd/rtp2httpd.conf`）：

```ini
[global]
maxclients = 20
upstream-interface-multicast = br-iptv
external-m3u = file:///opt/rtp2httpd/iptv.m3u
r2h-token = <自己设的口令>
xff = yes

[bind]
* 5140
```

- `upstream-interface-multicast = br-iptv`：IGMP 从网桥发；
- `r2h-token`：访问口令，订阅和播放 URL 都要带 `?r2h-token=<口令>`，**口令只存 NAS 配置文件，不进仓库/文档**；
- `xff = yes`：认反代的 `X-Forwarded-Proto`。域名请求生成 https 频道地址、局域网 IP 请求生成 http 局域网地址，两边都能播——不要只认域名，局域网地址也要能访问。

systemd 服务 `rtp2httpd.service`，`enable` 开机自启，`Restart=always`。

### 4.4 频道 M3U 与回看源（catchup）

输入 M3U（`/opt/rtp2httpd/iptv.m3u`）每频道一行组播、一行元数据。关键是把 EPG、台标、回看源都写进去，5140 内置播放器才能显示节目单并点回看：

```m3u
#EXTM3U x-tvg-url="http://192.168.1.250:18082/epg.xml"
#EXTINF:-1 tvg-id="CCTV-1 综合" tvg-name="CCTV-1 综合" tvg-logo="http://192.168.1.250:18082/logo/<频道id>" group-title="央视" catchup="default" catchup-source="http://192.168.1.250:18083/replay/CCTV-1%20%E7%BB%BC%E5%90%88?playseek=${(b)yyyyMMddHHmmss}-${(e)yyyyMMddHHmmss}",CCTV-1
rtp://239.254.200.45:8008
```

- `x-tvg-url` 指向自研服务端输出的 XMLTV，5140 播放器节目单由此而来（实测 346 频道配上 344 个）；
- `catchup-source` 指向回看服务 18083，`playseek=${(b)...}-${(e)...}` 是播放器填充的起止时间（本地时间）；没写 catchup 时点回看会提示「该频道没有回看源」；
- rtp2httpd 会把 catchup 改写成自己的 `/<分组>/<频道>/catchup?playseek=...&r2h-token=` 代理端点，上游请求保留频道名路径——所以回看服务要支持路径里带频道名（见 6.4）；
- 改完 M3U 重启或 SIGHUP 重载，验证输出 `playlist.m3u` 含 catchup 条数 = 频道数。

### 4.5 外网访问：HTTPS 反代

- 反代必须 HTTPS（口令在 URL 里，明文等于裸奔）；
- 本文用 Lucky 反代，**只开一个公网端口**（示例 8888），多域名共用：`https://iptv.example.com:8888` → NAS 5140，`https://api.example.com:8888` → NAS 18082；
- 上行带宽决定外网体验：本文上行 200 Mbps，一路直播约 8.7 Mbps，多人同时看没问题；
- 不要把 5140 直接端口映射到公网，公网扫描器会盗用你的上行。

验证矩阵（部署后逐项测）：局域网订阅 200、拉流 8 秒约 8.7 MB；外网 https 订阅 200、拉流正常；无口令访问被拒。

---

## 5. 机顶盒握手与克隆（回看的前提）

### 5.1 为什么回看单播只认机顶盒

直播组播谁加入谁收；回看是单播，电信后台做了绑定校验：

- 后台接口（VSP，`192.168.48.x:33200` 一类内网地址）和 RTSP 服务器（`:554`）只接受**机顶盒的 MAC + IPTV IP** 发起的连接；
- NAS 用自己 MAC/IP 直连：连接被拒或无响应。只加 IP 别名（同 IP 不同 MAC）也不行；
- 结论：必须让 NAS 在二层上「变成」机顶盒——克隆 MAC + IP。

### 5.2 抓机顶盒身份

机顶盒开机，网桥物理口抓包，拿到：

- 机顶盒 MAC（存 NAS 文件，权限 600，不记录、不外传）；
- 机顶盒 IPTV IP / 网关（第 3 节）；
- 网关 MAC（确认 ARP 方向）。

### 5.3 veth 克隆接口

试过 macvlan（网桥上建失败/忙），最终用 **veth pair 一端进网桥**：

```bash
ip link add stb0 type veth peer name stb0-br
ip link set stb0 address <机顶盒MAC>
ip link set stb0-br master br-iptv
ip link set stb0 up; ip link set stb0-br up
ip addr add <机顶盒IP>/19 dev stb0
```

验证：从 stb0 发 ARP 问网关，能解析到网关 MAC，说明二层身份被接受。

### 5.4 策略路由：避开 Docker 网桥冲突（大坑）

克隆接口建好后连后台仍不通，排查发现：**NAS 上 Docker 默认网桥占了 `192.168.48.0/24`**，而电信后台就在 `192.168.48.x`，路由把包发进了 Docker 网桥。用策略路由把电信网段强制走克隆接口：

```bash
ip rule add from <机顶盒IP> table 100
ip route add 192.168.48.0/24 via <IPTV网关> dev stb0 table 100
ip route add 192.168.27.0/24 via <IPTV网关> dev stb0 table 100   # RTSP 所在段，按抓包补
```

（早期用 /32 主机路由也能通，策略路由表更干净。）做成 systemd 服务 `stb-clone.service` 开机自启：建 veth、设 MAC/IP、加策略路由。

验证：以机顶盒 IP 为源连后台 33200、RTSP 554，端口开放即通。

### 5.5 冲突警告

**克隆与真机顶盒同时在线会冲突**（同 MAC/IP）：实测真盒子卡顿、节目单加载失败。本文选择：盒子平时关机、克隆常驻接管。朋友复刻时二选一：要么盒子关机克隆常驻，要么克隆按需启停（看回看时才起、盒子开机前停）。

### 5.6 机顶盒认证流程（抓包确认）

机顶盒开机到能播的握手顺序：

```
1. DHCP（option60=HEITV）拿 IPTV IP/网关/DNS
2. 请求 AuthenticationURL（认证入口）
3. authLoginHWCTC        —— 账号认证（华为 CTC 平台流程，河北电信沿用）
4. ValidAuthenticationHWCTC —— 校验认证结果
5. getchannellistHWCTC   —— 拉频道列表
6. VSP 接口：QueryChannelListBySubject（分组频道）
             QueryPlaybillList / QueryPlaybillContext（节目单）
7. 点回看：play_getTvodPlayUrl.jsp 换 RTSP 地址
8. RTSP DESCRIBE → SETUP → PLAY 拉流
```

### 5.7 OpenWrt 式 DHCP 仿真（全自动地基）

参考 OpenWrt IPTV 插件做法，NAS 克隆接口自己发 DHCP，像真盒子一样拿地址：

- 克隆接口 MAC = 机顶盒 MAC（存 NAS 600 文件）；
- DHCP Discover/Request 带 option60 Vendor Class = `HEITV`、option12 Hostname = `<STBID>`、client-id 与盒子一致；
- systemd timer `hongbo-dhcp-emulate.timer`：开机 + 每 12 小时自动续租；
- 拿到新 IP/网关后自动更新克隆接口、策略路由、认证/回看脚本配置并重启 replayd。实测租约在不同网段间切换（网关/后台地址随之变化）都能自动同步——这是早期 auto-login 报 No route to host 的根因：克隆还用旧网段地址。
- 注意：真盒子与克隆同 MAC/IP 不能同时开，盒子关机、克隆接管。

### 5.8 3DES 自动认证 + 保活重登

IPTV 业务密码（不是宽带密码，两者不同；业务密码在盒子 IPTV 设置里掩码显示，可打 10000/找运维查询或重置，重置后盒子设置也要改）存 NAS `iptv-auth.json`（600，不进仓库）。

Authenticator 算法（公开资料 + 样本验证一致）：

```
明文 = 随机8位 + "$" + EncryptToken + "$" + UserID + "$" + STBID + "$" + IP + "$" + MAC + "$$CTC"
密钥 = IPTV业务密码右补 ASCII '0' 到 24 字节
密文 = 3DES-ECB + PKCS7，大写十六进制
```

auto-login 流程：EDS 取 AuthenticationURL → authLoginHWCTC 取 EncryptToken → 本地算 Authenticator → ValidAuthenticationHWCTC → 更新会话 cookie/UserToken 落 `replay-config.json`（600）。保活 timer 每 10 分钟查会话，失效自动重登并重启 replayd。至此开机自认证、失效自重登，不用再开盒子抓包。

### 5.9 原生频道/节目单同步

克隆会话可直接调电信后台原生接口，不再靠外部表猜：

- `getchannellistHWCTC`：原生频道表 344 个，全部带组播地址，与现表完全一致；
- `QueryPlaybillList`：批量上限 20 频道/次，可拉 -3 天到 +7 天；原生有节目单 152/344 频道（县级/慢直播电信本身没单），5 天约 23536 条；
- `native-sync.py` + `hongbo-native-sync.timer`（每天 04:30 + 开机10分钟）：拉原生频道表落盘、回看映射更新为原生 344、节目单推服务端 `/api/epg/import`（电信优先于外部）、组播地址变化自动改 iptv.m3u 并重启 rtp2httpd、会话失效自动重登重试；
- 外部 EPG 保留补缺，51zmt 组播表降为兜底。原则：有原生的用原生，没有的用外部。


---

## 6. 回看抓取与转发（replayd，18083）

### 6.1 抓回看长什么样

让机顶盒播一次回看，网桥抓包看全过程：

1. 机顶盒调 `play_getTvodPlayUrl.jsp`（参数含频道 ID、节目 ID 等），返回 RTSP 地址，形如：
   `rtsp://<RTSP主机>:554/PLTV/TVOD/.../88888914/224/3221225795/..._0.smil?accountinfo=<会话参数>`
   （路径结构供参考，参数值自己抓，不要外传。）
2. RTSP `DESCRIBE` 返回 200，带 `Timeshift-Status: 1`；
3. `SETUP` 协商传输，`PLAY` 开始出流。

验证克隆身份能拉：从 stb0 源 IP 对抓到的 RTSP 地址发 DESCRIBE，200 即身份被认。

### 6.2 接口链（replayd 实际调用）

回看服务收到「频道名 + 开始时间」后：

```
1. 频道名 → 电信频道 ID/频道号（本地映射表 telecom_channels.json，267 频道）
2. POST /VSP/V3/QueryPlaybillList（带 cookie、源 IP=机顶盒 IP）
   body: queryChannel{channelIDs} + queryPlaybill{type,startTime,endTime,...}
   → 找到覆盖目标时刻的节目，拿节目 ID（PROGID）
3. GET /EPG/jsp/hbdx20tv/en/datajsp/play_getTvodPlayUrl.jsp
   参数: CHANNELNUM, CHANNELID, PROGID, DATEINDEX, channelName + 抓包得到的一组固定参数
   → 返回 playUrl（RTSP 地址）
4. RTSP 拉流转 HTTP TS 输出
```

细节：

- QueryPlaybillList 时间窗取目标时刻前后各 1 小时，容错节目单时间偏差；
- 频道名匹配要容错：去「高清」、去空格、CCTV-1 综合→CCTV-1 等归一化；
- 频道映射表从 QueryChannelListBySubject 一次性拉全落盘（267 个有回看的频道，其余频道无回看源，客户端要明示）；
- User-Agent 模拟机顶盒（VSP 接口用盒子 UA，RTSP 用 `CTC RTSP 1.0 ...` 格式，照抓包抄格式、值用自己的）。

### 6.3 RTSP 拉流：自己写客户端

试过让 rtp2httpd 代理 RTSP，被上游重置。最终自写极简 RTSP 客户端（约 80 行 Python）：

```
DESCRIBE（Accept: application/sdp）
  → 可能 302 重定向，取 Location 重连再 DESCRIBE
SETUP（Transport: MP2T/RTP/TCP;unicast;client_address=<机顶盒IP>;interleaved=0-1）
  → 取 Session 头
PLAY（Session, Scale: 1.0, Range: npt=0.000-）
  → 之后是 TCP interleaved 帧：$ + 通道号 + 2字节长度 + RTP 包
  → 剥 RTP 头（12 字节，版本 2），对齐 TS 同步字节 0x47，纯 TS 写给 HTTP 响应
```

要点：

- socket 必须 `bind` 机顶盒 IP 再 connect，否则源 IP 不对被拒；
- interleaved 帧解析要处理粘包/半包，缓冲拼接；
- 客户端断开（BrokenPipe）正常收尾，不要报错刷屏；
- 实测：湖南卫视回看 10 秒 1.36 MB、CCTV-1 起播稍慢（15 秒 102 KB 后加速），起播慢是电信侧特性，客户端要给足缓冲提示。

### 6.4 replayd 接口设计

```
GET /healthz                                  → {"ok":true,"channels":267}
GET /replay?channel=<频道名>&start=<epoch毫秒>  → TS 流（自研客户端用）
GET /replay/<频道名编码>?playseek=yyyyMMddHHmmss-yyyyMMddHHmmss
                                              → TS 流（5140 catchup 用，本地时间）
```

- 两种参数并存：自研端用毫秒时间戳，5140 播放器用 playseek；
- 凭据 `replay-config.json`（cookie + tvod 固定参数）与频道映射都放 NAS `/opt/hongbo-tv/`，权限 600，不进仓库；
- systemd `hongbo-replayd.service` 开机自启；
- 服务端 18082 的 `/replay` 代理到 18083，统一鉴权（局域网免、公网 token），客户端只认 18082。

---

## 7. EPG 节目单与台标

### 7.1 双外部源合并

单一 EPG 源覆盖不全（51zmt 节目单只有 75 频道），用两个 XMLTV 源合并：

- `http://epg.112114.xyz/pp.xml`（527 频道）
- `https://live.fanmingming.com/e.xml`（122 频道）
- 合并后 579 频道，含河北本地台；同频道先到先得、后到补缺。

注意：NAS 直连拉 EPG 可能超时（实测），服务端容器配 HTTP 代理环境变量走 NAS 代理出口；拉到的 EPG 落盘缓存（约 5.6 MB），重启先用缓存、后台刷新，不要重启后频道空一两分钟。

频道名归一化是匹配成败关键：`CCTV-1 / CCTV1 / 央视1 / CCTV-1综合高清` 要归一到同一频道；卫视、地方台同理。tvg-id 优先、归一化名兜底。

### 7.2 网桥抄录电信原版节目单（sniffer）

外部 EPG 总有对不上的，电信原版最准。机顶盒请求节目单时响应经过网桥，抄下来：

- raw socket 在机顶盒侧物理口抓 TCP，过滤源端口 33200（VSP 响应）；
- 按 TCP 序号重组分段，提取 JSON（`channelPlaybillContexts` / `channelPlaybills`）；
- 维护频道 ID→名称映射，节目按频道汇总；
- 每 60 秒把新抄到的节目 POST 到服务端 `/api/epg/import`；
- **只抄节目数据，不存账号/Cookie**；
- 服务端合并时电信原版优先、外部源补缺。

局限：重组是朴素实现（乱序/重传处理简单）、ID 映射在内存（重启后靠盒子再请求重建）、覆盖随盒子使用增长。实测抄到 41 频道、CCTV-1 197 条节目。盒子长期关机时抄录无新数据，靠外部源兜底——这也是双源合并不能省的原因。

systemd `hongbo-epg-sniffer.service` 开机自启，需 root 抓包。

### 7.3 台标本地库

外链台标会失效、加载慢，全部下载到 NAS 本地：

- 来源：M3U tvg-logo、EPG channel icon、台标库模板按频道名拼 URL，多源逐个试；
- 落盘 `data/logos/<频道id>.png`，服务端 `/logo/<id>` 出图，客户端只连服务端；
- 实测补齐 338/338：原有147 + 下载1 + 复用3 + 文字生成187（深蓝底金字，多为县级/慢直播）；服务端 /logo 改本地直出不外拉，缺图返回文字 SVG 占位，毫秒级响应。安卓端专用8线程池+内存/磁盘缓存+预取全部台标，避免旧版共享线程池被慢台标堵死只剩 CCTV；
- 台标多为白字透明底，**UI 里台标框必须深色底**，否则白 logo 看不见（实测被吐槽过）。

---

## 8. 自研服务端（18082）

Python 标准库 `ThreadingHTTPServer`，无第三方依赖，Docker 化，镜像只推 `latest` 标签。只读一个源：自己的电信订阅（5140 的 playlist），不聚合网上源。定时刷新（6 小时），频道合并去重（346 线路 → 338 频道，同名多线路合并），分组：央视 / 卫视 / 河北本地 / 港澳台 / 地方及其他。

### 8.1 API 清单

| 接口 | 说明 |
|---|---|
| `GET /` `/player` | Web 播放器（底部时间轴节目单、点回看） |
| `GET /admin` | 网页管理：填订阅源、看状态、手动刷新 |
| `GET /healthz` | 健康检查（免鉴权） |
| `GET /api/status` | 频道数、更新时间、版本 |
| `GET /api/channels` | 频道列表：id/名/分组/台标/线路/直连线路/当前节目/下一节目/进度 |
| `GET /api/epg?channel=&date=` | 某频道某天节目单 |
| `GET /epg.xml` | XMLTV 输出（给 5140 播放器和 Emby 等用） |
| `GET /playlist.m3u` | 成品订阅：绝对台标/EPG/流地址，域名访问带 token |
| `GET /logo/<id>` | 本地台标 |
| `GET /stream/<id>` | 短地址 TS 代理（兼容 Emby/飞牛等挑 URL 的播放器） |
| `GET /proxy?url=` | 通用代理（Web 播放器跨域用） |
| `GET /replay?channel=&start=` | 回看，代理到 18083 |
| `POST /api/config` `/api/refresh` `/api/epg/import` | 配置、刷新、抄录导入 |

### 8.2 线路策略：直连优先、代理兜底

- 局域网：客户端直连 5140 拉流，快；
- 外网 App：直连 5140 的 HTTPS 反代地址（`lines_direct`），失败回退 18082 代理；
- Web 播放器：走 18082 代理（浏览器跨域限制），但要避免双重代理绕 hairpin——服务端识别请求来源，局域网请求直出流、域名请求才代理；
- 订阅 `playlist.m3u` 自包含：流地址、台标、EPG 全是绝对 URL，填进任何播放器能直接用。

### 8.3 鉴权：局域网免、公网 token

- 局域网 IP / localhost 的 Host 免鉴权（家里都是自己人）；
- 域名 Host 必须带 `?token=<口令>` 或 `X-Access-Token` 头；
- `/healthz` 始终免；
- token 只存 NAS compose 环境变量，不进仓库；管理页状态接口不打码（自己看方便），但别把带 token 的地址发到公开场合。

---

### 8.4 多 token 与流量统计

- 管理后台生成朋友 token（`iptv-` + 随机十六进制，带备注），删除立即失效；只存 token 哈希；
- 分享地址同时给局域网 + 外网两套（Web/订阅/App 地址，带复制按钮）；
- 流量按 token 统计 `/stream`、`/proxy`、`/replay` 字节/请求/最近活跃/每日31天，局域网计入 local 桶；直连 5140 的流量不经服务端、不计数，管理页明示。

### 8.5 管理后台

- 账号密码登录（环境变量配置，HttpOnly 会话 cookie，24h 过期，可登出）；未配则局域网兼容免登录；
- 系统状态：版本/运行时长/频道数/禁用数/分组/EPG覆盖/当前节目覆盖/本地台标数/回看健康/最近更新；
- 流量总览：今日/累计/局域网/近7天图；频道搜索+禁用/启用（落盘，禁用后全端隐藏）；手动刷新；最近200行日志；配置脱敏展示；节目单地址优先展示自家 `/epg.xml`（局域网+外网），外部源只是高级设置里的数据源。

### 8.6 自动化定时器一览

| 定时器 | 周期 | 作用 |
|---|---|---|
| hongbo-dhcp-emulate.timer | 开机+每12h | DHCP仿真拿IP/网关，同步克隆与认证 |
| hongbo-session-keepalive.timer | 每10分钟 | 查会话，失效自动重登+重启replayd |
| hongbo-native-sync.timer | 每天04:30+开机10分钟 | 原生频道/节目单同步，组播变化自动改表 |
| hongbo-mcast-update.timer | 每天 | 组播地址对照，旧址无流新址有流才改，防误改 |
| 服务端刷新 | 每6h | 频道/EPG/台标刷新落盘缓存 |

## 9. 客户端四端

统一名字与图标（蓝底电视 + 金色播放三角），功能对齐：频道列表（分组+台标+当前节目+进度）、底部时间轴节目单（过去节目带回看标、点击回放、一键回直播）、信息栏（频道/节目/进度/码率/编码/直播-回看标识）、收藏、搜索、最近观看、多线路自动切换、断线重连、状态明示（缓冲/失败原因，不黑屏）。

| 端 | 技术 | 要点 |
|---|---|---|
| Web | 原生 JS + mpegts.js | 18082 直接出页面；时间轴节目块按时长比例、播放头、昨天/今天/明天 |
| 安卓手机 | Java View + Media3 ExoPlayer，minSdk 26，v1.1.6 | 触摸控制层、滑动换台/音量/亮度、画中画、悬浮按钮半透明自动隐藏、台标缓存预取、外网超时30s重试 |
| 安卓 TV | 同代码，minSdk 23（安卓 6.0）、armeabi-v7a，v1.1.6 | 遥控全程操作、大字、焦点框极醒目；注意 API24+ 方法（如 List.sort）安卓6会崩，须用 Collections.sort 并全量审计 |
| Windows | Electron + mpegts.js/hls.js，portable exe v1.1.2 约65MB | 键盘操作、窗口记忆、单实例、自定义图标、真实码率/分辨率/帧率、4K HEVC硬解、控制栏3秒自动隐藏、分类全展开带计数 |

遥控/键盘键位（学 mytv-android / TVBox / TiviMate）：

```
↑↓ 换台    ← 频道列表    → 节目单    OK/Enter 信息条
长按 OK 收藏    菜单 设置    数字键选台    返回逐级关闭（连按两次退出）
F 全屏    空格 暂停    M 静音（Windows/Web）
```

焦点框规范（TV 端生死线）：放大 1.05 倍 + 3dp 金色描边 + 阴影 + 背景提亮，所有列表/按钮/分组统一。旧版看不清的根因是列表行不可聚焦、选择器透明——改手动焦点跟踪后解决。列表打开定位当前台、焦点自动居中滚动、正在播放有标记。

播放内核注意：电信 TS 是 H.264 + **MP2 音频**，部分设备系统解码缺 MP2 会没声音，要准备 FFmpeg 音频兜底；1080i 去隔行看芯片表现；允许 http 明文流量（局域网源是 http）。

同类项目参照：mytv-android（骨架最贴合）、DIYP影音（TXT 订阅/运营商回看）、TiviMate（TV 体验天花板）、TVBox（键位）、APTV（预览/回看体验）。


---

## 10. 踩坑清单（全是实测）

| 坑 | 现象与解法 |
|---|---|
| rtp2httpd 1 秒超时 | 组播开通要几秒，官方二进制直接跑必 503。改 `MCAST_TIMEOUT_SEC` 1→30 静态编译 |
| 网桥口抓不到包 | 在物理口抓；先查 `ls /sys/class/net/br-iptv/brif`，fnOS 会把口踢出桥致盒子认证失败 |
| Docker 网桥撞电信网段 | Docker 占 `192.168.48.0/24` = 电信后台段，包被路由进 Docker。策略路由强制走克隆接口 |
| 只克隆 IP 不克隆 MAC | 后台不认。MAC+IP 一起克隆，veth 进网桥 |
| 克隆与真盒子同开 | 同 MAC/IP 冲突，盒子卡顿。盒子关机克隆常驻，或按需启停 |
| 5140 点回看提示无回看源 | M3U 没写 `catchup-source`。补上指向 18083，replayd 兼容 playseek |
| Emby/飞牛外网直播不行 | 订阅里是局域网地址，手机外网直连不上；改 https 反代地址后 Emby 浏览器可播、安卓 App 仍挑长 URL，给短地址 `/stream/<id>`；飞牛域名源局域网 hairpin 失败、局域网源外网失败，两头堵——这正是自研客户端的起因 |
| Chrome 播不了 HLS | `canPlayType` 返回 "maybe" 但原生 HLS 实际失败黑屏。Web 端优先 hls.js/mpegts.js，原生只留 Safari |
| Web 双重代理绕圈 | 18082 代理 5140 再绕反代 hairpin 慢/失败。按请求来源分流，局域网直出 |
| 焦点框看不清 | 列表行不可聚焦+选择器透明。手动焦点跟踪，放大+金描边+阴影 |
| 台标白字看不见 | 台标框必须深色底 |
| 移动端回看找不到 | 入口藏太深。常驻悬浮「节目单·回看」按钮 + 列表行回看按钮 |
| EPG 拉不到 | NAS 直连超时。容器配代理出口 + 落盘缓存兜底 |
| 51zmt 不可达 | 整晚超时过。频道表/EPG 都落盘，别现拉 |
| 服务重启频道空 | 启动刷新期间列表为空一两分钟。先加载落盘状态再后台刷新 |
| 高并发扫组播 | 打崩老设备/触发限制。单路小批量、等够延迟 |
| cookie 过期 | 已用业务密码 3DES 自动认证+保活重登解决，不用重抓 |
| DHCP换网段 | 盒子租约换网段后克隆旧地址网关ARP失败、直播通认证不通。DHCP仿真自动同步新IP/网关/后台 |
| 宽带密码≠业务密码 | 宽带密码解不开 Authenticator。业务密码找运维/10000查询重置 |
| 路由器IPTV功能 | 光猫IPTV口直连NAS时路由器IPTV绑定不生效；路由器口不够分盒子+NAS+主网，最终光猫直连NAS网桥、盒子串NAS关机、路由器IPTV关 |
| 安卓6崩溃 | List.sort 是 API24+，TV安卓6遍历最近/收藏崩。Collections.sort + API审计 |
| 台标只剩CCTV | 本地只有部分台标、其余现拉外链慢，共享线程池被堵。台标全落本地+专用池+缓存预取 |
| 4K播不了 | 4K频道多为HEVC，需硬件解码；服务端标 codec=hevc，Web/Windows失败明示中文提示不黑屏 |
| 分类截断 | 横向滚动藏滚动条后组够不着。分类换行全展开带计数 |

---

## 11. 安全规矩

1. **口令/token/MAC/账号/stbid/cookie 不进代码、不进仓库、不进文档**，只存 NAS 本地文件（权限 600）或容器环境变量；文档和代码里全占位符。
2. 反代必须 HTTPS，只开一个公网端口多域名共用；5140/18082/18083 不直接端口映射公网。
3. 鉴权分层：局域网免鉴权图方便，公网域名必须 token；rtp2httpd 自带 `r2h-token` 再加一层。
4. 抓包日志含账号标识，分析完删除，不长期留存、不外发。
5. 订阅地址带口令，分享给朋友等于分享口令，掂量着给；临时分享用临时实例+临时口令，用完删干净。
6. 克隆身份只在自己线路、自己账号范围内用，别拿去碰别人的网。

---

## 12. 复刻步骤清单（照着做）

1. **确认前提**：电信 IPTV 正常、NAS 多网口、路由 IPTV 设置摸清、光猫几根线搞清。
2. **串接网桥**：NAS 两空闲口建 `br-iptv` 串在路由器与机顶盒之间，混杂+关 snooping，验证盒子认证/播放正常。
3. **抓包**：物理口抓 DHCP（IP/网关/option60）、频道列表接口、组播地址、盒子 MAC；删敏感日志。
4. **对照频道表**：51zmt 找自己省份运营商表，与抓包对上后生成 M3U 并落盘。
5. **验证组播**：网桥加同网段 IP，Python IGMP 加入一路，8 秒约 8.7 MB 即通；关盒子再测一次。
6. **部署 rtp2httpd**：改超时静态编译，配置上游接口 br-iptv、token、xff，systemd 自启，订阅/播放器验证。
7. **反代**：HTTPS、单端口多域名，局域网+外网双验证。
8. **服务端**：Docker 起 18082，填 5140 订阅，EPG 双源合并、台标落本地、输出 `/epg.xml` 回填 5140 M3U。
9. **克隆身份**：veth 克隆 MAC/IP 进网桥，策略路由避 Docker 冲突，验证后台/RTSP 端口通；决定盒子关机还是按需启停。
10. **回看**：抓一次盒子回看全过程，写 replayd（接口链+RTSP interleaved 拉 TS），18082 代理，5140 M3U 补 catchup。
11. **全自动仿真**：DHCP仿真(option60/MAC克隆)+业务密码3DES自动认证+保活重登+原生频道/节目单同步定时器，盒子关机克隆接管；sniffer 抄录作补充。
12. **客户端**：先 Web 验证全链路，再安卓手机/TV、Windows；焦点框、回看入口、状态明示从第一版就做对。
13. **验收矩阵**：局域网/外网 × 直播/回看/节目单/台标 × 四端，逐项打勾；无口令访问被拒；重启 NAS 后全部服务自恢复。

---

## 13. 文件与服务清单（NAS 上）

| 路径/服务 | 说明 |
|---|---|
| `/opt/rtp2httpd/` | rtp2httpd 二进制、配置、iptv.m3u、网桥脚本 |
| `iptv-bridge.service` | 建 br-iptv 网桥 |
| `rtp2httpd.service` | 组播转 HTTP :5140 |
| `stb-clone.service` | veth 克隆机顶盒 MAC/IP + 策略路由 |
| `/opt/hongbo-tv/replayd.py` + `hongbo-replayd.service` | 回看转发 :18083 |
| `/opt/hongbo-tv/replay-config.json`（600） | 回看凭据（cookie 等，自己抓） |
| `/opt/hongbo-tv/telecom_channels.json` | 电信频道映射 267 |
| `/opt/hongbo-tv/stb-mac.txt`（600） | 机顶盒 MAC（自己抓） |
| `hongbo-epg-sniffer.service` | 网桥抄录节目单 |
| `/opt/hongbo-tv/iptv-auth.json`（600） | IPTV业务密码（自己获取） |
| `/opt/hongbo-tv/auto-login.py` + keepalive timer | 3DES自动认证、失效重登 |
| `hongbo-dhcp-emulate.timer` | OpenWrt式DHCP仿真 |
| `/opt/hongbo-tv/native-sync.py` + native-sync timer | 原生频道/节目单同步 |
| `hongbo-mcast-update.timer` | 组播地址自动更新 |
| Docker 容器 :18082 | 服务端（频道/EPG/台标/Web/回看代理），数据目录含 config/state/epg-cache/telecom-epg/logos |

---

*本文为个人家庭网络内的技术记录，供朋友参考复刻自己线路。各地电信实现差异大（组播段、后台地址、认证流程），以自己抓包为准，不要照抄地址。*
