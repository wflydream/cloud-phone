# cloud-phone —— 免费云端安卓机（GitHub Actions）

在 GitHub Actions 的免费 Linux runner 上起一台 Android 14 模拟器，用 scrcpy 镜像到虚拟桌面，经 noVNC + cloudflared 隧道给一个浏览器地址。本机只开一个标签页，不占内存。

远端仓库：<https://github.com/wflydream/cloud-phone>（public）；隧道链接写在私有仓库 `wflydream/cloud-phone-state`。

---

## 架构

```
Android 14 AVD (x86_64, KVM, 540x960)
  └─ scrcpy --max-size 540 --max-fps 30 --video-bit-rate 1M
       └─ Xvfb :99 (1000x900)
            ├─ x11vnc :5900 (-wait 2 -defer 0)
            │    └─ websockify :6080 (+ /usr/share/novnc 静态页)
            ├─ control.py :8090   ← 面板 API（按键/启动 App/截图/adb shell/runner shell）
            └─ nginx :8080        ← basic auth + 同域反代（/ → 6080，/api、/shots → 8090）
                 └─ cloudflared 快速隧道 → https://xxx.trycloudflare.com/panel.html
```

面板左侧按钮走 `adb shell input`（不依赖 VNC）：返回 / 桌面 / 任务 / 左右转 / 音量 / 电源 / 截图 / Chrome / YouTube / TikTok / TikTok 网页版。

## 用法

```bash
./phone.sh 50          # 复用运行中的手机，或启动一台新手机
./phone.sh --new 50    # 明确启动一台新手机
```

等价的底层命令：

```bash
gh workflow run cloud-phone.yml -R wflydream/cloud-phone -f minutes=50
```

面板链接从私有仓库 `wflydream/cloud-phone-state` 的 `url.txt` 读取，发布链接时记录对应的 Actions 运行编号。面板会先就绪，TikTok 安装完成后再打开 App。复用同一台手机可以继续使用当前登录状态。

面板支持系统导航、通知栏和快捷设置、亮屏和息屏、音量、旋转、放大和全屏。截屏后点「下载截图」。粘贴时先点选 Android 输入框，再使用「粘贴文本」。放大偏好保存在当前浏览器。

### 固定面板域名

在 Cloudflare 创建专用的远程管理隧道，将固定域名指向该隧道，并把源站设为 `http://127.0.0.1:8080`。在 GitHub 仓库 Variables 配置 `CLOUD_PHONE_HOSTNAME`（只填域名），在 Secrets 配置 `CLOUD_PHONE_TUNNEL_TOKEN`。存档版启动后使用 `https://<固定域名>/panel.html`，手机关机后域名保留，面板随实例离线。临时版仍各自使用 Quick Tunnel。

## 跨任务保留 TikTok 数据

给 GitHub 仓库配置 `CLOUD_PHONE_PROFILE_CONFIG`。它应是一份 JSON，字段为 `endpoint`、`bucket`、`access_key`、`secret_key` 和 `age_identity`。使用专用私有 R2 桶及只对该桶有读写权限的密钥。AGE 私钥使用 `age-keygen` 生成，整份配置只写入 Actions Secrets。

默认从 `main` 手动启动时会尝试恢复。未配置 Secret 时仍可启动临时设备。需要干净设备时，在 Actions 手动运行界面把 `persist_profile` 取消勾选。持久模式下同一份数据同时只供一台设备使用，面板的 Runner Shell 关闭，其他设备操作照常。

1. 首次进入 Android 后登录 TikTok 测试账号。验证结束前点「保存并关机」。
2. 关机前仅打包 TikTok 的应用数据，排除标准缓存和编译缓存。R2 对象为 `profiles/tiktok-v1.age`。同版 APK 单独存于私有状态仓库的 Release，按 SHA-256 校验。
3. 新实例重装原版本 APK，再写入 TikTok 数据。看到 `PROFILE_RESTORED TIKTOK_ONLY` 后打开个人主页验证。任务到期或直接取消时，本次修改不保存。

首次迁移时会从旧的整盘备份启动。完成保存和新实例登录验证后，可删除旧对象 `profiles/phone-v1.tar.zst.age`。后续保存以 Actions 的 `PROFILE_SAVED` 和任务成功为准。Chrome 数据及系统帐号在新实例中从空白状态开始。

## 文件

| 文件 | 作用 |
|---|---|
| `.github/workflows/cloud-phone.yml` | 云手机、控制面板、私有链接和 TikTok 安装 |
| `control.py` | 面板后端（HTTP，端口 8090）：`/api/cmd`、`/api/app`、`/api/open`、`/api/tap`、`/api/swipe`、`/api/shot`、`/api/sh`（guest shell）、`/api/run`（runner shell） |
| `tiktok_profile.py` | TikTok 应用数据备份、同版本 APK 安装和恢复 |
| `avd_profile.py` | R2 存储与旧数据盘备份的迁移读取 |
| `panel.html` | 面板前端，iframe 内嵌 noVNC，左侧按钮 |
| `nginx.conf` | basic auth + 同域反代；访问日志到 `/tmp/nginx-access.log`（含 `user=`） |
| `phone.sh` | 本机一键起机并输出面板链接 |
| `poll_url.sh` | 轮询私有 state 仓库拿新链接（job 未结束时 GitHub `/logs` 404，别扒日志） |
| `drive.py` | 本机驱动脚本（sh/run/tap/drag/key/app/dump/shot） |
| `finish_tiktok.py`, `tiktok_install.sh` | TikTok 过门脚本与安装命令（历史用途，保留） |

## HTTP 接口

```
GET /api/cmd?c=back|home|recents|settings|notifications|quick-settings|rotl|rotr|volup|voldown|mute|lock|wake|power
POST /api/clipboard                   # JSON {"text":"..."}，X-Cloud-Phone-Action: paste-text
GET /api/app?pkg=<package>
GET /api/open?url=<https://...>        # 用 Chrome 打开网址
GET /api/tap?x=<px>&y=<px>             # 设备像素
GET /api/swipe?x1=&y1=&x2=&y2=
GET /api/shot                          # 截图，结果在 /shots/latest.png
GET /api/sh?cmd=<adb shell 命令>        # guest 内执行
GET /api/run?cmd=<shell 命令>           # runner 上执行（下载、adb install）
```

## 性能（实测）

- 公开仓库的标准 Linux Runner 提供 4 vCPU、16 GB RAM。Android 启动时用足 4 核，内存按 Emulator 的上限分配 8 GB，宿主机剩余内存供 Linux、scrcpy 与面板服务使用。
- 输入 → 画面变化：**280–624 ms**，中位 ~290 ms（5 次取样）。
- API 往返（含 adb 启动）：1.0–1.9 s。
- 参数：540x960/240dpi、scrcpy 540/30fps/1M、`x11vnc -wait 2 -defer 0`、Xvfb 1000x900。
- 无效尝试：cloudflared `--protocol quic`（WebSocket 连不上）；x11vnc `-threads`（没这个选项，进程直接退出）。
- 再快一档：换 ws-scrcpy（浏览器直接收 H.264，砍掉 Xvfb/x11vnc/websockify 三层）。

## 公开仓库下的保密

- 公开仓库的 Actions 日志和 Summary **不出现隧道 URL**：只写进私有仓库 `wflydream/cloud-phone-state`（repo secret `STATE_PAT`）。
- 面板未登录时转到网页表单。使用仓库 Secrets `BASIC_USER` / `BASIC_PASS` 对应的账号密码，登录会话随本次云手机运行结束而失效。面板、API 和远程画面均受认证保护。已有脚本仍可主动发送 Basic 凭据。
- 账号密码保存在本机 `.secrets/github/cloud-phone.json`，不提交进仓库。
- 结论：只泄露 URL 进不去，需要账号密码；两者都泄露才等于拿到这台机。

## 免费额度与时长

- 公共仓库 + 标准 Linux runner **不限分钟**；私有仓库才计入 2,000 分钟/月免费额度（本仓库已转 public）。
- 单 job 硬上限 6 小时，workflow 设 `timeout-minutes: 350`。
- 到点 VM 销毁，链接失效。跨任务复用的数据来自上一次成功保存的加密备份。
- GitHub Acceptable Use 要求任务与仓库构建/测试相关，长期常驻有账号风险，建议按需短开。

## 踩坑记录（都踩过并修了）

| 现象 | 根因 | 修法 |
|---|---|---|
| noVNC「Failed to connect」 | cloudflared `--protocol quic` 下 WebSocket 失败；或 x11vnc 因非法 `-threads` 退出 | 保持 http2；判活 `pgrep x11vnc` + runner 内 curl websockify 应 101 |
| 画面全黑、`xwininfo` 0 children | scrcpy 启动后才 `wm size` 改分辨率，scrcpy 退出 | 分辨率在 scrcpy 之前设；`while true` 守护并加 `|| true`（`set -e` 会带走整个循环） |
| 画面冻在最后一帧 | `adb root` 重启 adbd，踢掉 scrcpy 连接 | `adb root` 放到 scrcpy 之前；后续按需判断 `adb shell id` |
| 点击没反应 | 上述冻结 + SystemUI ANR 弹窗吃点击 | 修冻结；`settings put global hide_error_dialogs 1` |
| `adb install` 报 `filename doesn't end .apk` | 下载文件名用了 `.bin` | 保存成 `.apk` |
| `pm install /sdcard/...` 打不开文件 | fuse 权限 | 先 `cp` 到 `/data/local/tmp` |
| guest ping 不通 | Android shell 无 raw socket 权限，ICMP 必失败 | 用 `dumpsys connectivity` 看 `VALIDATED`，别用 ping 判网 |
| `-dns-server` 后 guest 丢路由 | 模拟器参数覆盖 | 不加，用默认 NAT/DNS |
| job 未结束时扒日志拿 URL 失败 | GitHub `/logs` 返回 404，页面反爬 | URL 走私有 state 仓库 / ntfy；不再扒日志 |
| TikTok 无游客浏览 | 美区 47.9.3 强制登录；TikTok Lite 提示 "not available in your country" | 由测试账号本人在当前设备登录。网页版 tiktok.com 可免登录观看普通视频 |

## 证据

- `screenshots/web2.png`：云手机 Chrome 里 tiktok.com 视频页（20.9K 赞 / 3030 评论）。
- `screenshots/panel_now2.png`：TikTok App 登录墙 + TikTok Lite 区域限制提示。
- `screenshots/after_scrcpy.png`：画面恢复后的实时桌面。
- `EXPERIMENTS.md`：完整实验记录与排查过程。
