# IPTV

自研 IPTV：服务端 + 安卓 App（手机 / 电视盒子 / 平板大屏，兼容安卓 6.0）。

## 服务端（server/）

只读一个源：自己的电信 IPTV 订阅（组播转 HTTP 后的 M3U）。服务端负责配 EPG 节目单、台标、分组，给 App 提供成品 API。

- 双 EPG 源合并（112114 + fanmingming），覆盖 579+ 频道，含河北本地台
- 频道名归一化匹配（CCTV-1 → CCTV-1 综合、CCTV-3高清 → CCTV-3 综艺）
- API：`/api/channels`（频道+台标+当前/下一节目+进度）、`/api/epg?channel=&date=`、`/api/status`、`/playlist.m3u`
- 网页管理页：浏览器打开服务端地址，填电信订阅地址即可
- Docker 部署：`docker compose up -d`，端口 18082，镜像只用 latest

## App

规格见 [docs/spec.md](docs/开发文档.md)：安卓 6.0（API 23）兼容、armeabi-v7a、ExoPlayer + FFmpeg 音频兜底（MP2）、遥控器/触摸/平板三套界面、台标、EPG、回看、收藏、搜索、多线路自动切。

## 规矩

- 订阅口令不进代码/仓库，部署后在管理页填写
- 本地测完只推一次 GitHub，一条流水线出镜像（只推 latest）
