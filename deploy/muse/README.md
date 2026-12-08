# xhs 在 Muse 云电脑上运行

2026-12-08 起，录制程序（`main.py`）和上传程序（`rclone_upload.py`，传到 `1f:milo/xhs`）跑在 Muse（muse.ai）的云电脑上，由 Muse 旁聊「部署 xhs 7x24 直播录制」管理。这台 Mac 上没在跑。

这个目录是云电脑上部署文件的备份。云电脑上的原件才是正在用的，这里只在它们丢失时用来重建。

| 文件 | 云电脑上的位置 | 作用 |
|---|---|---|
| `xhs-rebuild.sh` | `~/workspace/xhs-rebuild.sh` | 幂等重建：只在缺仓库时 clone，装回 ffmpeg/node/rclone 静态二进制，补 venv，重写 4 个 systemd 单元。`xhs.enabled` 存在才起服务，且只 `start` 不 `restart` |
| `xhs-watch.sh` | `~/workspace/xhs-watch.sh` | `xhs-watch.timer` 每 5 分钟跑一次，有服务掉了就重建 |
| `xhs.env.example` | `~/workspace/xhs.env`（600） | 只有变量名，真文件不进仓库 |
| `xhs-liveness.task.md` | Muse 的定时任务 | 换 VM 后唯一还在的东西，由它第一次触发重建 |

`xhs-recorder.service`、`xhs-upload.service`、`xhs-watch.service`、`xhs-watch.timer` 没有单独存：`xhs-rebuild.sh` 每次都重写它们，以脚本里的为准。脚本用 `start`，所以改了单元内容后要手动 `systemctl restart` 一次才生效。

## 布局

- 代码：`~/workspace/xhs`，从公开仓库 `https://github.com/Miloxing/xhs.git` 的 `dev` 分支匿名 clone。
- **`config/` 是运行时数据**：程序会把续期后的微博 cookie 写回 `config/config.ini`，往 `config/URL_config.ini` 追加关注的主播，写 `config/xhs_follow_state.json`。所以重建脚本 clone 之后绝不 `git pull/reset/checkout`。要更新代码，先备份 `config/`，手动拉取，冲突时以云电脑上的 `config/` 为准，然后 `systemctl restart xhs-recorder`。云电脑上的 `config/config.ini` 含 cookie，绝不能提交回这个公开仓库。
- 依赖：ffmpeg（静态版）、node、rclone 都在 `~/workspace/bin`，压缩包也留在那里，供换 VM 后恢复。venv 在 `~/workspace/xhs/venv`，用系统 python3 建。
- 录像：`~/workspace/xhs/downloads`，上传后删本地。`/home` 和 fic 共用，150G。
- 日志：`~/workspace/xhs/logs/`（时间戳 UTC）和 journal。

## 云电脑的特点

- Ubuntu 24.04，root 跑 systemd 服务。**只有 `/home` 持久**，换 VM 时 `/`、`/etc`、`/tmp` 全丢。
- 外网只能走 Muse 的出口代理，代理对 HTTPS 做中间人重签。systemd 服务拿不到 shell 里的代理变量和 CA，所以都写在 `xhs.env` 里。
- **每个没批过的域名都要在 Muse 里审批。** 没批时，出口会把请求挂起，不拒绝也不回包（Python 那边表现为 20 秒 ReadTimeout，录制日志里是 `mymblog:network`），并在 Muse 里弹一张“允许 Muse 与 xxx 分享信息？”的卡。curl 发的简单请求有时不弹卡，所以 curl 能通不代表程序能通。
- 已经“始终允许”的域名（2026-12-08）：`weibo.com`、`xiaohongshu.com`、`rednote.com`。`xhslink.com` 不用批就通。`app.xhs.cn` 弹过 `xhs.cn` 的卡，还没确认批过。
- `google.com` 没批：只影响启动时的代理检测，日志里多一条“未检测到全局/规则网络代理”的 INFO，不影响录制。
- `ntfy.sh` 被出口直接拒绝（CONNECT 403，不弹卡），开播/关播推送发不出去。
- 微博直播 CDN 的域名要等接口返回拉流地址后才知道，到时候可能还要再批一次。

## 密钥

- `config/config.ini` 的“小红书cookie”（iOS App 的 sid）和 `weibo_cookie` 只存在云电脑上，部署时都是空值或占位值。微博接口现在会返回“需要登录”，要换成有效的登录 cookie 才能录微博。
- 小红书 sid（2026-12-08 已填）的抓法：iPhone 上用 Surge 解密 `edith.xiaohongshu.com`，从请求头 `xy-common-params` 里取 `sid=session.…`。Surge 的证书必须在「设置 → 通用 → 关于本机 → 证书信任设置」里打开完全信任，否则看起来像 App 做了证书校验（MitM Failed），其实没有。小号在手机上退出登录 sid 就失效，日志会提示“小红书App登录态(sid)已失效”。
- 微博 cookie 里的 `SUB`、`WBPSESS` 是 HttpOnly，页面脚本读不到，要从浏览器开发者工具的网络面板里复制某个 `weibo.com/ajax/...` 请求的整行 `Cookie`。
- 「关注即录制」：程序主循环每 5 分钟（新 sid 立即）自己拉一次小号的关注列表，`URL_config.ini` 里不需要先有小红书地址。**第一次**拉到非空列表时，当时已关注的账号会全部写进 `config/xhs_follow_exclude.txt`、不录，只有之后新关注的才自动加入。专门用来录制的小号，要在关注第一个主播之前先建一个只有注释的 `xhs_follow_exclude.txt`，这样关注的人都会录。
- rclone 的 `1f` 远端用环境变量配，`RCLONE_CONFIG_1F_API_KEY` 是 Muse 保管库里 1fichier 密钥的替身（和 fic 用的同一把），出网时由代理换成真密钥。

## 从零重建

云电脑上的 `/home` 也丢了的时候，在 Muse 里让它：

1. 把本目录的 `xhs-rebuild.sh`、`xhs-watch.sh` 放进 `~/workspace/`。在 `xhs-rebuild.sh` 里填上出口代理地址，加可执行权限。
2. 照 `xhs.env.example` 建 `~/workspace/xhs.env`（600），1fichier 密钥从保管库写替身。
3. 先跑 `xhs-rebuild.sh`（这时还没有 `xhs.enabled`，只会 clone、装依赖、写单元），再跑 `venv/bin/python -m pytest -q tests`。
4. 在 `config/config.ini` 填 cookie，在 `config/URL_config.ini` 填主播。原来的 `config/xhs_follow_exclude.txt` 和 `config/xhs_follow_state.json` 丢了的话，先建一个只有注释的 `xhs_follow_exclude.txt`（见上面「关注即录制」）。
5. 按 `xhs-liveness.task.md` 重建 Muse 定时任务。
6. `touch ~/workspace/xhs.enabled`，再跑一次 `xhs-rebuild.sh`。
7. 看日志，哪个域名超时，就在 Muse 里批对应的卡。
