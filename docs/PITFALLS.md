# 踩坑合集

按主题归类，每条都是「现象 → 原因 → 修法」。环境背景：一台 **proot 容器**（Ubuntu 24.04 rootfs，无 systemd、无 cron），宿主机是共享的，容器可以被随时休眠。

---

## 一、proot 容器

### 1. `tar x` 解包子目录会失败

**现象**

```bash
cd /opt/backup && tar xzf pkg.tar.gz     # 报错，某些子目录创建失败
```

但同一个包在普通机器上解完全正常。

**原因**：proot 会改写 syscall 路径。`chdir` 进入某目录后，`tar` 内部用**相对路径**调 `mkdirat`，proot 翻译时把 fd 相对路径算错，返回 `ENOENT`。

**修法**：不要 `cd`，一律用 `-C` 指定绝对路径：

```bash
tar xzf pkg.tar.gz -C /opt/backup/restore-target/
```

实测 68 个文件、1.2 秒解完，零报错。

### 2. 相对路径的 `mkdirat` 返回 ENOENT

同源问题。任何「先 chdir 再用相对路径建目录」的脚本都可能踩到。修法是所有路径写成绝对路径，或者建目录用 `mkdir -p /abs/path`。

### 3. `/proc/loadavg` 是宿主机的负载

**现象**：容器里空跑着 `loadavg` 显示 40+，误判为「机器要炸了」。

**原因**：`/proc` 是宿主机挂进来的，负载、CPU 核数（显示 373G 内存）都是宿主的。

**修法**：判断容器自身负载看 `ps` 的 CPU 列或 `cgroup`。JVM 堆必须显式限制（`-Xmx768m`），否则会按宿主机内存去申请然后被 OOM kill。

### 4. 没有 cron，也没有 systemd

`crontab -l` 是空的，`/etc/cron.d` 只有系统自带的 `e2scrub_all`，`systemctl` 不存在。定时任务只能自己轮询实现 —— 见 `scripts/backup/scheduler.sh`：

- 每 50 秒醒一次，判断「已过目标时间 且 今日未备份」
- 用 `.last_run_date` 文件记录，宕机 / 休眠错过会补跑
- 失败 `sleep 1800` 后重试

**坑**：这种轮询器天然不幂等，多实例会重复备份。必须有 pid 文件锁（后面 §2.2 就是锁失效的坑）。

### 5. 容器休眠 → 所有进程消失

**现象**：一段时间不访问，SSH 上去 `ps` 一片空白，服务全没了。

**修法**：`scripts/ops/start-all.sh` 做成**幂等**的（`pgrep` 有就跳过），挂到 `/etc/profile.d/` 的登录钩子上，一登录自动拉全栈。别指望进程常驻。

---

## 二、进程管理

### 1. `pkill -f` 会杀掉自己

**现象**：

```bash
pkill -f "Suwayomi-Server.jar"      # SSH 会话直接断，命令没执行完
```

**原因**：`pkill -f` 匹配完整命令行，而**执行这条命令的 shell 自己**的命令行里就含这串字符串，于是把自己杀了。

**修法**（任选）：

```bash
pkill -f "[S]uwayomi-Server.jar"                    # 字符类打断自匹配
pgrep -f "^python3 /opt/mediainfo_all.py"           # 全锚定
kill $(cat /path/pid)                               # 最稳
```

### 2. `trap ... EXIT INT TERM` 让 `kill` 假成功

**现象**：调度器写了

```bash
trap 'rm -f "$PIDFILE"' EXIT INT TERM
```

`kill <pid>` 后 `kill -0 <pid>` 仍然成功，进程活着，只是 pid 文件被删了。于是重启脚本以为停掉了，又起了一个 → **两个调度器同时跑，备份做了两遍**。

**原因**：`trap` 捕获 `TERM` 后执行完动作会**继续执行**，不会退出。

**修法**：分开写，退出信号里显式 `exit`：

```bash
trap 'rm -f "$PIDFILE"' EXIT
trap 'rm -f "$PIDFILE"; exit 0' INT TERM HUP
```

排查时用 `ps -eo pid,args | grep -F xxx | grep -v grep` 数实例，别信 pid 文件。

### 3. `setsid` 起的长驻进程仍可能被回收

在 proot 会话里用 `nohup cmd &` 起的进程，会话结束时可能一并被清理。可靠写法：

```bash
setsid bash /opt/xxx/start.sh </dev/null >/dev/null 2>&1 &
```

`</dev/null` 必须有，否则它继承的 stdin 关掉后会收到 SIGHUP。

---

## 三、SQLite 备份

### 1. `.backup` 会继承 WAL 模式

**现象**：用 `sqlite3 src.db ".backup dst.db"` 做快照，`dst.db` 旁边**又长出 `-wal` 和 `-shm`**，打包进去一堆旁文件，恢复时容易踩到「主库和 wal 版本不匹配」。

**原因**：`.backup` 复制的是页面内容，`journal_mode` 这个持久化设置也一起被复制过去了。源库是 WAL，快照也是 WAL。

**修法**：快照后切回单文件模式，再删旁文件：

```bash
sqlite3 "$snap" "PRAGMA journal_mode=DELETE;"   # 返回 delete 才算成功
rm -f "$snap-wal" "$snap-shm"
sqlite3 "$snap" "PRAGMA quick_check;"           # 必须 ok，否则丢弃这份快照
```

### 2. `tar --exclude` 只对当前这一次打包生效

打包「原始文件（排除 db）+ 数据库快照」时用了两条 tar：

```bash
tar -cf out.tar -C "$ROOT" --exclude='*.db' ... .
tar -rf out.tar -C "$SNAP" .          # 追加，不受上面的 --exclude 影响
```

第二条故意不加 exclude —— 这正是想要的：快照里的 `.db` 要打进去。**反过来**，如果以为 `--exclude` 会一直继承，就会把快照也排掉，恢复出来没数据库。

### 3. 空库（0 字节）不要当失败

Emby 的 `library.db` 首次启动前是 0 字节。`.backup` 会失败（`file is not a database`）。做法是跳过并在清单里记 `skipped_zero_byte`，恢复时保留线上那份。

---

## 四、ffprobe 探测网盘文件

### 1. 直连网盘会被限速

**现象**：`ffprobe` 读几百 MB 的 mkv，每条要几十秒，并发一开就集体超时。

**原因**：ffprobe 默认 `probesize=5MB`、`analyzeduration=5s`，会往前读一大段。

**修法**：

```bash
ffprobe -v quiet -print_format json -show_streams -show_format \
  -probesize 800000 -analyzeduration 0 -rw_timeout 20000000 <url>
```

先 800KB 试，失败再用 6MB 重试，仍失败就放弃。成功率和耗时平衡点在 800KB。

### 2. 拿文件大小：`HEAD` 不可靠

网盘 WebDAV 的 `HEAD` 常常不返回 `Content-Length`。改用 `Range: bytes=0-0`，从 `Content-Range: bytes 0-0/123456789` 里抠总长度。

### 3. m3u8 播放列表会被算出诡异大小

HLS 的 `.m3u8` 本身只有几 KB，但 `Content-Type: application/vnd.apple.mpegurl`。按大小算码率会得到离谱数字。**修法**：检测到 mpegurl 直接返回 0 并标记为不可探测。

### 4. 码率全是 0

早期实现解析 `content-length` 失败（见上一条），导致算出来 `bitrate = size/duration = 0`。修完大小获取后 1993 条里 1857 条正常，剩下 36 条是文件本身没有视频流 —— 这类重试无用，别浪费算力。

---

## 五、Emby

### 1. `DELETE /Items/{id}` 会删物理文件

**现象**：想删一个错误条目，调 API 删完，网盘上的原片也没了。

**原因**：Emby 的删除条目默认带 `DeleteFile=true` 语义。

**修法**：批量清理永远不要走 `DELETE /Items`。要改元数据就停服写 `library.db`（见 `scripts/emby/emby_apply_batch.py`），要删条目先在后台关掉「删除媒体文件」选项并逐个确认。

### 2. 建库接口在 MP 封装里没有

MP 的媒体服务器模块没有暴露 `POST /Library/VirtualFolders`，所以「自动建库」只能绕过 MP 直接打 Emby API：

```
POST /Library/VirtualFolders?name=<名字>&collectionType=movies&paths=<路径>&refreshLibrary=true
```

### 3. `system/plugins` 会被复制到 `programdata/plugins`

Emby 启动时，如果 `programdata/plugins` 里没有同名 dll，会把 `system/plugins` 里的内置版复制过去。所以「卸载插件」只删 `programdata/plugins` 是不彻底的 —— 内置版还在，下次启动又回去。要彻底停用得两个地方一起处理。

### 4. Strm Assistant 的 `PersistMediaInfoMode`

- `Default`：正常提取媒体信息
- `Restore`：只从已有 json 恢复，不提取

改配置**必须重启**才进内存。曾经因为停在 `Restore` 模式，跑批 1993 条全被 skip，误以为是脚本坏了。

---

## 六、MoviePilot 插件

### 1. 目录名必须是 plugin_id 的小写

```
plugins.v2/libraryautoadd/        ← plugin_id = LibraryAutoAdd
plugins.v2/subscribereconcile/    ← plugin_id = SubscribeReconcile
```

MP 拉文件时拼的是 `contents/plugins.v2/{pid.lower()}`（见 `app/helper/plugin.py`）。大小写错了就是 404，前端只会显示「插件在仓库中不存在」。

`package.v2.json` 的 key 反过来必须是**原始大小写**的 plugin_id。

### 2. 市场仓库必须能从 `raw.githubusercontent.com` 读

```python
_base_url = "https://raw.githubusercontent.com/{user}/{repo}/main/"
```

- 分支写死 `main`，用 `master` 会 404
- 仓库必须 public，私有仓库要走 token
- `package.v2.json` 里缺 `version` 会导致「无法比较版本」，缺 `name`/`description` 前端是空白

### 3. 子进程执行要用 `sys.executable`

插件里 `subprocess.run([sys.executable, script, ...])`，别写 `python3`。MP 跑在自己的 venv 里，系统 `python3` 可能缺依赖，且 cwd 不同会影响相对导入。

### 4. 插件数据目录和插件代码不是一回事

```
/opt/mp/config/plugins/CloudSubscribe/     ← 只有 .db，插件的数据目录
/opt/mp-src/app/plugins/cloudsubscribe/    ← 插件代码本体
```

清理插件时两者要分清：删数据目录等于丢配置，删代码目录等于卸载。

---

## 七、WebDAV（坚果云）

### 1. `HEAD` 拿不到文件大小

列目录要发 `PROPFIND` + `Depth: 1`，解析 `getcontentlength`。注意返回的 XML 带命名空间前缀（`d:response`），正则处理前先把 `xmlns` 属性删掉，或者直接用 `</[a-zA-Z]*:?response>` 这种宽松匹配。

### 2. 上传 409 / 路径拼错

上传 URL 必须 `/` 结尾对齐：

```bash
BASE="${WEBDAV_URL%/}${WEBDAV_REMOTE}"     # 两边都归一化
curl -T file "$BASE$sub/$bn"
```

少了 `$sub` 前的 `/` 就会把文件名拼到父目录上，返回 409 Conflict。

### 3. 建目录要容忍 405

`MKCOL` 对已存在的目录返回 `405 Method Not Allowed`，不是错误，别当失败重试。

---

## 八、时区

### 1. 容器是 UTC，"凌晨 4:30" 实际是中午

`/etc/localtime -> Etc/UTC`，`date` 出来就是 UTC。调度器写 `04:30` 以为是北京时间，实际跑在 **北京 12:30**。

**修法**：调度器里显式 `export TZ=Asia/Shanghai`，让日志、文件名、清单全部统一到北京时间；跨时区的第三方配置单独换算并在注释里写明。

### 2. Suwayomi 的 `backupTime` 按 JVM 时区

```ini
server.backupTime = "19:30"   # UTC，等于北京 03:30
```

它的 cron4j 用 JVM 默认时区（这里同样是 UTC）。想让它在北京 03:30 备份，配置得填 19:30。改完要重启才生效，日志里能看到它启动时打印的配置快照。

### 3. 历史文件名时区不一致会打乱排序

改时区后，老文件是 UTC 命名（`20261205-0430`），新文件是北京命名（`20261206-0430`）。因为北京日期 ≥ UTC 日期，字符串排序仍然单调，取最新不会倒退 —— 但要用 `sort` 而不是 `ls -t` 混着用。

---

## 九、其他零碎

- **`global` 声明必须在函数第一行**，否则 `SyntaxError: name 'x' is assigned to before global declaration`
- **后台跑长时间任务时别用 `pkill -f mediainfo_all.py` 收尾**，会把发起命令的 shell 一起带走（§2.1）
- **`curl -w "%{http_code}"` 拿到 `000`** 基本都是超时/连不上，不是业务错误，先查网络再查鉴权
- **MP 的 `user.db` 有 `-wal`/`-shm` 时不要直接 `cp`**，用 `.backup` 或先停服
- **Emby 库封面建议 640×360**，用剧集 poster 拼（多张横排），直接放单张竖版海报在客户端会被裁切
