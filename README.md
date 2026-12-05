# MoviePilot 插件 & 媒体栈运维脚本

一个自建媒体栈（Emby + MoviePilot + Suwayomi）的插件与运维脚本合集。这个仓库同时承担两件事：

1. **MoviePilot 自定义插件市场** —— 根目录的 `package.v2.json` + `plugins.v2/` 就是市场结构，可以直接加到 MP 的插件市场地址里安装下面两个插件；
2. **运维脚本库** —— `scripts/` 下是这台机器上跑了几个月的备份、媒体信息、strm、海报等脚本。

所有东西都在一台 **没有 systemd、没有 cron 的 proot 容器**里跑，踩过的坑基本都写在代码注释和 [docs/PITFALLS.md](docs/PITFALLS.md) 里。

```
.
├── package.v2.json              # MP 插件市场索引（本仓库可直接作为自定义市场添加）
├── icons/                       # 插件图标
├── plugins.v2/                  # MP 插件源码，目录名必须是 plugin_id 的小写
│   ├── libraryautoadd/          # 媒体库自动添加
│   └── subscribereconcile/      # 订阅集数对账（含对账脚本本体）
├── scripts/
│   ├── backup/                  # 每日备份 + 一致性快照 + 一键恢复 + 补跑调度
│   ├── mediainfo/               # 全库 mediainfo.json 批量提取（ffprobe 限速）
│   ├── strm/                    # 按 Emby/网盘记录反推生成 .strm
│   ├── poster/                  # 用 TMDB 补 Emby 记录里缺失的海报文件
│   ├── emby/                    # 停库后批量写 Emby 数据库（改 mediainfo 字段）
│   └── ops/                     # 启停、状态、容器重启后自愈
└── docs/
    ├── RESTORE.md               # 备份恢复操作手册
    └── PITFALLS.md              # 踩坑合集（proot / SQLite WAL / ffprobe / pkill ...）
```

## 环境假设

脚本里的默认路径按下面这套布局写死，换环境改文件头部的常量或环境变量即可：

| 组件 | 默认路径 / 端口 |
|---|---|
| Emby | `/opt/emby`，程序 `/opt/emby/bin/{ffmpeg,ffprobe}`，8096 |
| MoviePilot | `/opt/mp`（配置 `/opt/mp/config`），3000 |
| Suwayomi | `/opt/suwayomi`，数据 `~/.local/share/Tachidesk`，4567 |
| 云端媒体 | 网盘挂载在 `/media-cloud`，strm 与 mediainfo.json 同目录 |
| 备份 | `/opt/backup`，上坚果云 WebDAV |

## MoviePilot 插件

两个插件都可以直接从本仓库安装，不用手拷文件。

**添加市场**：MP → 设置 → 插件 → 插件市场地址追加（逗号分隔，别删掉默认市场）：

```
https://github.com/jxxghp/MoviePilot-Plugins,https://github.com/dan90o0/plugins
```

保存后在插件市场里搜「媒体库自动添加」「订阅集数对账」安装即可。MP 会读取仓库 `main` 分支的 `package.v2.json`，再按 `plugins.v2/<plugin_id 小写>/` 拉取文件。

### 媒体库自动添加（LibraryAutoAdd）

MP 按下载目录规则自动建分类目录（`电影/动画电影`、`电视剧/国漫`…），但 Emby 的库是静态配置，新目录不会自己变成库。这插件定时扫根目录下的一级子目录，和 Emby 现有库的 Locations 比对：

- 有内容但没有任何库指向 → 调 `POST /Library/VirtualFolders` 建库
- 库存在但没封面 → 用库内剧集海报拼一张 640×360 封面并上传

幂等，跑多少遍结果一样；只读目录，不移动/删除/改名任何文件；空目录不建库；已有封面不覆盖。

| 配置项 | 说明 |
|---|---|
| 电影根目录 / 电视剧根目录 | 各扫一级子目录，按根目录决定库类型（movies / tvshows） |
| 执行周期 | cron，默认 `*/30 * * * *` |
| 只检测不建库 | dry-run，先看会建哪些库 |
| 自动补封面 | 关掉就只建库不补图 |
| Emby 地址 / API Key | 留空自动从 MP「设置-媒体服务器」读 |

> 建库接口在 MP 的媒体服务器封装里没暴露，所以这里直接走 Emby HTTP API。

### 订阅集数对账（SubscribeReconcile）

针对一个具体病症：CloudSubscribe 接管了 MP 的订阅搜索调度后，订阅 `state` 长期停在 `N`，而 MP 的订阅主循环只处理 `R/P`，于是原生核库链路从未执行，`lack_episode` 一旦写错就永久错下去，前端「已下载 X」只是 `total - lack` 的算术，不读 Emby 也不看文件。

插件定时用**媒体事实**重算，只回写 `subscribe.note` 和 `subscribe.lack_episode`，不碰插件代码、MP 内核、state、strm、Emby。

口径：`strm 文件集号 ∩ Emby 条目集号`，再与 `[start_episode, total_episode]` 求交。两个源都有才算确实下载了。

| 配置项 | 说明 |
|---|---|
| 自动写库 | 关闭时只出报表不落库 |
| 允许下调 | 默认只上调（下调通常意味着文件真丢了，该人工确认） |
| 执行周期 | cron |

对账逻辑本体是 `plugins.v2/subscribereconcile/sub_reconcile.py`，纯标准库、可单独命令行跑，插件只是调度壳 + 子进程执行（出错不影响 MP 主进程）。插件优先用自带的那份，找不到才回退 `/opt/sub_reconcile.py`。

```bash
# 手工跑（默认只读）
python3 sub_reconcile.py
python3 sub_reconcile.py --show-all            # 连一致的也打印
python3 sub_reconcile.py --apply               # 写库，仅上调
python3 sub_reconcile.py --apply --allow-shrink
python3 sub_reconcile.py --json /tmp/r.json --refresh-emby
```

路径都可用环境变量覆盖：`MP_MEDIA_ROOT` `MP_DB` `CS_DB` `EMBY_BASE` `EMBY_USER` `EMBY_PASS` `BACKUP_DIR` `AUDIT_LOG`。

## 脚本

### backup/ — 每日备份与恢复

设计目标是「一次打包、三处一致、可校验、能回滚」。三家（Emby / MP / Suwayomi）产物分别上传到坚果云 `emby/` `moviepilot/` `suwayomi/`，各保留 14 份。

```bash
cp webdav.conf.example webdav.conf && vi webdav.conf   # 填 WebDAV 账号

bash daily_backup.sh              # 立刻备份 + 上传
bash daily_backup.sh --no-upload  # 只打包，产物留在 staging/
bash scheduler.sh &               # 每天 04:30 自动跑（错过的会在启动后补跑）
```

| 文件 | 作用 |
|---|---|
| `daily_backup.sh` | 快照 → 打包 → 上传 → 轮转。SQLite 用 `.backup` 做一致性快照，附 `.backupinfo.json` 清单 |
| `mkmanifest.py` | 生成清单：条目数、用户数、各库 sha256 与 `integrity_check` |
| `scheduler.sh` | 无 cron 环境的轮询调度器：过点未跑就补跑，失败 30 分钟后重试 |
| `restore.sh` | 下载 → 校验 sha256 → 停服 → 快照 → 解包 → 起服 → 比对条数，失败自动回滚 |

恢复用法见 [docs/RESTORE.md](docs/RESTORE.md)，核心是**先预演再 --apply**：

```bash
bash restore.sh --target emby --list
bash restore.sh --target emby --latest               # 预演：只校验，不动线上
bash restore.sh --target emby --latest --apply
bash restore.sh --target mp --latest --only user.db --apply
```

### mediainfo/ — 全库媒体信息批量提取

给 Strm Assistant 的 `{stem}-mediainfo.json` 补数据。断点续跑，已存在就跳过。

```bash
export EMBY_API_KEY=xxx
bash run_mediainfo_all.sh          # 两轮：第 1 轮 6 并发，第 2 轮补漏
python3 mediainfo_all.py --workers 4 --limit 100 --dry
```

成功率取决于源文件本身：1993 条里跑到 1857 条成功，剩下的是文件损坏或缺流，脚本重试也救不回来。

### strm/ — 反推生成 .strm

```bash
python3 gen_strm.py                       # 只分析：Emby 期望路径 vs 记录可生成路径，列出差异
STRM_BASE_URL=https://your-domain.example python3 make_strm.py --apply
```

`make_strm.py` 严格只生成 Emby 库里**已存在**的 strm 路径，不新增目录，避免触发 Emby 重新识别。

### poster/ — 补海报文件

按 Emby `Images` 字段里声明但文件不存在的路径，从 TMDB 下载补齐。只写缺失文件，不改库、不新增条目。

```bash
python3 poster_all.py            # 预览
python3 poster_all.py --apply
```

### emby/ — 停库批量写字段

`emby_apply_batch.py` 把探测结果写回 Emby 的 `library.db`（后台没有批量改 mediainfo 的接口）。**会先停 Emby、备份、写库、再启动**。

```bash
python3 emby_apply_batch.py --dry-run
python3 emby_apply_batch.py --apply
```

### ops/ — 启停与自愈

```bash
bash start-all.sh     # 幂等：已在跑的跳过，没跑的拉起（含备份调度器）
bash stop-all.sh
bash status.sh        # 表格：PID / 内存 / 端口连通性
bash boot-check.sh    # 容器重启或休眠恢复后的入口，等价 start-all.sh
```

容器休眠会把所有进程清零，所以 `boot-check.sh` 挂在 SSH 登录钩子上（`/etc/profile.d/`），一登录就自动把整栈拉起来。

## 踩坑

完整清单在 [docs/PITFALLS.md](docs/PITFALLS.md)，最值得先看的几条：

- **proot 容器里 `tar x` 会失败**：`cd` 之后相对路径的 `mkdirat` 被误翻译成 ENOENT，必须用 `tar xzf 包 -C /绝对路径`
- **`pkill -f` 会杀掉自己的 SSH 会话**：模式串出现在自己的命令行里，用 `[S]uwayomi-Server.jar` 这种写法规避
- **`trap ... TERM` 只删 pid 文件不退出**：`kill` 看起来成功，其实进程还在，结果起了两个调度器
- **SQLite `.backup` 会继承 WAL 模式**：快照里仍带 `-wal/-shm`，必须 `PRAGMA journal_mode=DELETE` 再删旁文件
- **ffprobe 直连网盘会被限速**：`-probesize 800000 -analyzeduration 0` + 超时，失败再升到 6M
- **Emby `DELETE /Items/{id}` 会连带删物理文件**：只用它删条目等于删片

## 注意

- 代码里不含任何密码、API Key、域名。原环境的值都改成了环境变量或 `*.example`，用前自己填。
- 脚本按「Emby/MP/Suwayomi 装在 `/opt`」写死了一批路径，换布局要改。
- 这是私人运维工具，不是产品，破坏性操作（写 Emby 库、停服恢复）都有 dry-run 或 `--apply` 开关，别跳过。

MIT License.
