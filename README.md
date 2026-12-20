# B站监控助手

`astrbot_plugin_bili_radar` · AstrBot v4 插件 · 版本 1.3.5

监控 B 站 UP 主的动态、视频、专栏、音频与直播状态，按会话配置主动推送到 QQ 群或私聊。
插件自带可视化仪表盘，支持本地图片卡片渲染与运行环境自检。

---

## 1. 功能特性

- **多 UP 订阅**：动态监控、直播监控、推送目标三组配置互相独立，支持按 UP 单独指定推送会话。
- **动态推送**：图文、视频、专栏、音频、转发动态；正文、标题、封面、配图与跳转链接完整保留。
- **直播推送**：开播/下播提醒，带直播标题、封面、在线人数与本次直播时长。
- **实时监测**：直播间 WebSocket 弹幕长连接，开播事件秒级到达；连接异常自动退回轮询。
- **低延迟动态**：配置 Cookie 后可使用全局关注动态流，默认 10 秒一次，覆盖账号关注的所有 UP；
  未关注的 UP 仍由逐 UID 轮询兜底。
- **图片卡片**：本地 Pillow 渲染，白底圆角卡、头像/昵称/时间、@ 与话题高亮、彩色 emoji、
  B 站表情、配图网格、转发灰块；不依赖外部截图服务。
- **扫码登录**：`/bili login` 扫码获取 Cookie，仅用于读取公开接口，降低风控概率。
- **运行环境自检**：检测 Pillow、中文字体与彩色 emoji 字体；Linux 下可按缺失项自动安装。
- **防误报**：直播状态双源确认、开播基线、直播时长证据、下播防抖，减少假开播/假下播。
- **状态持久化**：去重状态、昵称/头像缓存写入插件数据目录，重启不重复推送。

## 2. 工作原理

### 2.1 数据采集

| 通道 | 触发方式 | 默认间隔 | 前置条件 |
|---|---|---|---|
| 逐 UID 动态轮询 | 定时任务 | 30s（空闲 UP 120s） | 无 |
| 全局关注动态流 | 定时任务 | 10s | 配置 Cookie |
| 直播间 WebSocket | 长连接 | 事件驱动 | 开启实时监听 |
| 直播轮询兜底 | 定时任务 | 10s（未开播 60s） | 无 |
| 昵称/头像刷新 | 动态检查时顺带 | 6h TTL | 无 |

采集结果统一交给 `parser.py` 归一化为 `{id, uid, nick, face, ts, kind, text, title, images, link, orig, ...}`，
再按 `seen` 状态去重。

### 2.2 推送链路

```
订阅配置 → 采集/解析 → 去重 → 模板渲染 → 图片渲染（可选） → 会话发送
```

- 去重键为动态 `id`；首次运行按 `first_run_hours` 建立基线，避免启动时补推历史消息。
- 所有轮次都会跳过超过 `dynamic_max_age_hours` 的动态，并用每 UID 的 `last_ts` 水位线过滤接口翻出的旧分页。
- 推送目标按 `routes` / `push_targets` 解析；`strict_isolation=true` 时不同 UP 的推送互不串台。
- 图片模式失败自动退回纯文字，不丢消息。

### 2.3 直播状态机

1. 启动时为已有直播间建立基线，基线内的直播状态不推送。
2. WebSocket 收到 `LIVE` / `PREPARING` 事件后，用房间信息接口二次确认。
3. 轮询通道连续 `live_confirm_times` 次确认才切换状态；双源冲突时等待 `live_confirm_timeout`。
4. 开播以 `live_time` 作为证据，避免把旧直播当成新开播。
5. 下播仅在确实推送过开播、且本次直播时长达到 `live_min_push_gap` 时推送，减少瞬断误报。

## 3. 安装

### 3.1 环境要求

- AstrBot `>= 4.0.0`
- Python `>= 3.10`
- 平台适配器：`aiocqhttp`（QQ）
- 图片模式：`pillow` 与系统中文字体（Linux 另需彩色 emoji 字体）

### 3.2 安装步骤

1. 将插件目录放到 AstrBot 的插件目录，目录名必须为 `astrbot_plugin_bili_radar`：

   ```
   data/plugins/astrbot_plugin_bili_radar/
   ```

2. 安装依赖：

   ```bash
   pip install -r requirements.txt
   ```

3. 重启 AstrBot，在 WebUI 的插件配置中填写订阅与推送目标。
4. 发送 `/bili login` 扫码登录（可选，但推荐配置 Cookie 以启用全局动态流）。

> 目录名必须与 `metadata.name` 一致；改名会导致插件配置与数据目录不匹配。

### 3.3 Docker

在 AstrBot 容器内安装依赖与字体：

```bash
docker exec -u root -it <容器> bash -lc \
  "apt update && apt install -y fonts-noto-cjk fonts-noto-color-emoji && fc-cache -fv"
docker restart <容器>
```

容器重建后安装内容会丢失，建议用 Dockerfile 或 volume 挂载字体持久化。

## 4. 配置

配置分为三组：

| 配置项 | 说明 |
|---|---|
| `uids` | 动态监控的 UP 主 UID 列表 |
| `live_monitor` | 直播监控列表（可手填房间号） |
| `push_targets` / `routes` | 默认推送会话，以及按 UP 单独指定的推送目标 |

### 4.1 常用参数

| 键 | 默认 | 说明 |
|---|---|---|
| `check_interval` | 30 | 动态轮询间隔（秒） |
| `idle_interval` | 120 | 长期无更新 UP 的退避间隔（秒） |
| `dynamic_feed` | true | 全局关注动态流（需 Cookie） |
| `dynamic_feed_interval` | 10 | 全局流间隔（秒），建议不低于 10 |
| `live_realtime` | true | 直播 WebSocket 实时监听 |
| `live_poll_interval` | 10 | 直播中对账间隔（秒）；未开播自动放宽到 60 秒 |
| `live_fallback_interval` | 10 | 待确认状态的快速轮询间隔（秒） |
| `live_confirm_times` | 2 | 状态切换所需连续确认次数 |
| `live_confirm_timeout` | 120 | 双源冲突等待上限（秒） |
| `live_min_push_gap` | 90 | 下播防抖：本次直播至少持续秒数 |
| `live_start_grace` | 0 | 开播时间窗口校验（秒，0 不校验） |
| `name_refresh_hours` | 6 | 昵称/头像刷新 TTL（小时） |
| `first_run_hours` | 24 | 首次运行基线回看窗口（小时） |
| `dynamic_max_age_hours` | 24 | 动态最大可推送年龄（小时，0 不限制） |
| `max_new_per_round` | 5 | 单轮每 UP 最多推送条数 |
| `strict_isolation` | true | 按 UP 隔离推送，避免串台 |
| `risk_cooldown` | 300 | 触发风控后的冷却时间（秒） |
| `image_mode` | true | 本地图片卡片 |
| `auto_install_deps` | true | Linux 下自动安装缺失依赖 |
| `quiet_hours` | 空 | 勿扰时段，如 `23:30-07:30` |

### 4.2 推送模板

模板占位符：`{nick}` `{uid}` `{text}` `{title}` `{link}` `{time}` `{kind}` `{duration}` `{peak}`。
对应配置键：`tpl_dynamic`、`tpl_video`、`tpl_article`、`tpl_audio`、`tpl_forward`、`tpl_live_on`、`tpl_live_off`。

## 5. 聊天指令

| 指令 | 说明 |
|---|---|
| `/bili list` | 查看已订阅的 UP 与推送目标 |
| `/bili info <UID>` | 查询 UP 资料、最新动态与直播状态 |
| `/bili login` | 扫码登录 B 站并保存 Cookie |
| `/bili id` | 查看当前会话 ID（填写推送目标时使用） |

## 6. 仪表盘与 Web API

仪表盘入口由 AstrBot 插件页面提供，路由前缀为 `/astrbot_plugin_bili_radar/`，接口一览：

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `overview` | 概览、订阅状态、运行参数 |
| POST | `config` | 保存订阅与推送配置 |
| POST | `check` | 立即检查一次 |
| POST | `test-push` | 发送测试推送 |
| POST | `login/qr` | 生成登录二维码 |
| POST | `login/poll` | 查询扫码状态 |
| POST | `test-image` | 图片模式自检 |
| GET | `env` | 运行环境检测 |
| POST | `env-install` | 安装缺失依赖（仅 Linux） |

说明：以上接口均需 AstrBot 登录态；插件的 Web API 由 `register_web_api` 注册。

## 7. 图片模式

本地 Pillow 渲染，输出 PNG（RGBA，四角透明），参数固定：

| 项 | 值 |
|---|---|
| 画布宽度 | 1000 px |
| 最大高度 | 5000 px |
| 卡片圆角 | 35 px，白色底 |
| 头像 | 100 px 圆形 |
| 昵称 / 时间 | 42 px / 28 px |
| 正文 | 40 px，行高 56 px，左右边距 25 px |
| 配图 | 1 张按原始比例缩放（最高 2000px，不放大，居中）；2 或 4 张两列；3/5+ 张三列，方形裁切，间距 10 px |

- `@某人` 蓝色、`#话题#` 粉色；大会员昵称粉色。
- 正文 emoji 使用系统彩色 emoji 字体；无字体时自动省略。
- B 站表情优先取动态 `rich_text_nodes` 中的 `emoji.icon_url`；节点缺失时自动用动态详情补全，
  配置 Cookie 时还可从表情面板补充。
- 转发动态在正文下方渲染浅灰块，展示原 UP 昵称与原文。
- 卡片底部只保留动态链接；`image_footer` 可追加一行自定义说明（默认空）。
- 图片模式自检正文固定为：

  ```
  文字：示例文字
  Emoji：😀🎉
  表情包：[微笑][保佑]（测试模式回退文本，实际效果请自行判断）
  说明：该图片仅测试，不推送任何群聊
  ```

## 8. 运行环境与依赖

### 8.1 Linux 依赖

| 包 | 作用 |
|---|---|
| `pillow`（pip） | 本地图片渲染 |
| `fonts-noto-cjk` 或 `wqy-zenhei` | 中文正文 |
| `fonts-noto-color-emoji` | 彩色 emoji |

```bash
# Debian / Ubuntu
sudo apt update && sudo apt install -y fonts-noto-cjk fonts-noto-color-emoji
# Fedora / RHEL
sudo dnf install -y google-noto-sans-cjk-fonts google-noto-emoji-color-fonts
# Arch
sudo pacman -S --needed noto-fonts-cjk noto-fonts-emoji
# Alpine
sudo apk add font-noto-cjk font-noto-emoji

sudo fc-cache -fv
```

### 8.2 自动安装

`auto_install_deps=true` 时，启动后检测缺失项，并在 Linux 容器内按包管理器安装：

- 支持 `apt-get` / `dnf` / `yum` / `apk` / `pacman`；
- 需要 root 或可用的 `sudo -n`；
- 只执行固定白名单命令，不接受外部输入；
- 安装完成后自动执行 `fc-cache` 并重扫字体；
- **Windows / macOS 不执行任何系统安装命令**，只检测并提示手动处理。

仪表盘「运行环境」卡片可手动检测与安装，安装过程会弹窗显示当前步骤。

### 8.3 字体诊断

`GET env` 返回：

```json
{
  "pillow": "11.0.0",
  "fonts": {"regular": "...", "emoji": "...", "emoji_loadable": true},
  "missing": [],
  "auto_install_supported": true,
  "can_install": false
}
```

`emoji_loadable=false` 表示找到字体文件但 Pillow 无法加载，通常需要升级 Pillow 或更换 emoji 字体。

## 9. 风控与限流

- 触发 B 站风控（`-352`、`-412`、`-799`）后进入 `risk_cooldown` 冷却，期间不发请求。
- 全局动态流建议不低于 10 秒；逐 UID 轮询对长期无更新的 UP 自动退避。
- 直播 WebSocket 断开按指数退避重连，心跳超时主动重建连接。
- 429/412 等响应会记录日志并降低请求频率。
- 扫码登录只获取 Cookie，不执行发布、点赞、关注等写操作。

## 10. 开发与测试

```bash
# 单元/离线测试
python tests/test_render.py
python tests/test_offline.py
python tests/test_web.py
python tests/test_bili_api.py
python tests/test_live_ws.py
python tests/test_realtime.py
python tests/test_qr.py
python tests/test_env.py

# 语法检查
python -m py_compile main.py bili_api.py parser.py render.py live_ws.py env_setup.py qr.py
node --check views/dashboard/app.js
```

在线测试 `tests/test_online.py` 会访问真实 B 站接口，按需单独运行。

打包：

```bash
python pack_repo_zip.py
```

## 11. 目录结构

```
astrbot_plugin_bili_radar/
├── main.py              # 插件入口、调度、推送、Web API
├── bili_api.py          # B 站接口客户端（WBI、Cookie、风控）
├── live_ws.py           # 直播弹幕 WebSocket
├── parser.py            # 动态结构归一化
├── render.py            # Pillow 卡片渲染
├── env_setup.py         # 运行环境检测与依赖安装
├── qr.py                # 扫码登录
├── _conf_schema.json    # 插件配置 schema
├── metadata.yaml        # 插件元数据
├── requirements.txt
├── views/dashboard/     # 仪表盘前端
├── docs/                # 文档资源
└── tests/               # 测试
```

## 12. 版本策略

版本号遵循 [Semantic Versioning 2.0.0](https://semver.org/)：

- **MAJOR**：不兼容的配置/接口变更；
- **MINOR**：向后兼容的功能新增；
- **PATCH**：向后兼容的问题修复。

当前版本 `1.3.0`。

## 13. 免责声明

本项目仅用于个人学习与自建机器人场景。使用时应遵守 B 站用户协议与相关法律法规，
控制请求频率，不用于商业用途或大规模抓取。因使用不当造成的账号限制或数据损失由使用者自行承担。

## 14. 许可证

[MIT](LICENSE)
