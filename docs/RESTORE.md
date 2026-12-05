# 备份与恢复说明

本目录（`/opt/backup`）是这台机器的备份体系。由 `scheduler.sh` 常驻轮询，每天 **04:30**
调用 `daily_backup.sh` 打包并上传坚果云；错过会补跑，失败 30 分钟后重试。

## 一、每天备份什么

| 目标 | 源目录 | 产物 | 体积 |
|---|---|---|---|
| emby | `/opt/emby/programdata` | `emby-config-YYYYMMDD-HHMMSS.tar.gz` | ~10M |
| mp | `/opt/mp/config` | `moviepilot-config-YYYYMMDD-HHMMSS.tar.gz` | ~1.4M |
| suwayomi | `/root/.local/share/Tachidesk/backups` | `suwayomi-config-*.tachibk` | ~51K |

远端：坚果云 `/Suwayomi-backup/{emby,moviepilot,suwayomi}/`，各保留 14 份。

排除项：`cache`、`logs`、`transcoding-temp`、`*.bak-*`、`*.snapshot`、`*.pre-fix`。

### 数据库是"快照"不是"直接拷贝"

打包前会对每个 `*.db` 执行 `sqlite3 .backup`，生成**单文件、自洽**的副本，
再把副本切回 `journal_mode=DELETE`。所以：

- 包里 **没有** `-wal` / `-shm`
- 恢复时**只需覆盖 `.db` 一个文件**，不存在"少解一个 wal 就丢最近事务"的问题
- 0 字节的空库会被跳过，记在 `.backupinfo.json` 的 `skipped_zero_byte` 里

### 每个包里都有 `.backupinfo.json`

```json
{
  "target": "emby",
  "created_at": "2026-12-05T13:18:44+00:00",
  "app_version": "4.8.11.0",
  "stats": {"media_items": 2144, "users": 3, "playback_entries": 54},
  "databases": [{"path": "data/library.db", "size": 12890112, "sha256": "...", "integrity": "ok"}],
  "skipped_zero_byte": ["data/apikeys.db"]
}
```

`2026-12-05 04:30` 之前的包是旧格式（db + wal + shm 三件套，无清单），
恢复那两个包时三者必须一起还原。14 天轮转完后就不再混用。

## 二、恢复

统一用 `/opt/backup/restore.sh`。**默认是预演，只校验不动文件**。

```bash
# 看有哪些备份
bash /opt/backup/restore.sh --target emby --list

# 预演（推荐先跑这个）
bash /opt/backup/restore.sh --target emby --latest

# 真恢复
bash /opt/backup/restore.sh --target emby --latest --apply
```

`--target` 可选 `emby` / `mp` / `suwayomi`。

其他参数：

| 参数 | 作用 |
|---|---|
| `--file <路径>` | 用本地包，不去坚果云下 |
| `--remote <文件名>` | 指定远端某一份 |
| `--only a.db,b.xml` | 只恢复指定文件（相对包内路径） |
| `--no-snapshot` | 跳过恢复前快照（不建议） |
| `--no-auto-rollback` | 启动失败时不自动回滚 |
| `--no-service` | 只写文件，不启停服务（调试） |
| `--root <目录>` | 覆盖目标目录（沙箱演练用） |
| `--yes` | 跳过 3 秒确认 |

### 恢复时会做什么

```
1) 停服务
2) 把当前状态打包成 pre-restore-<target>-<时间>.tar.gz
3) 解包覆盖目标目录
4) 起服务，等端口就绪（emby 8096 / mp 3000）
5) 打印 integrity_check 和条目数，与清单比对
```

任何一步失败都会**自动回滚**到步骤 2 的快照并重启服务。

### suwayomi 特殊

`.tachibk` 不能直接覆盖，脚本会把它复制成
`/root/.local/share/Tachidesk/backups/restored-<时间>.tachibk`，
然后需要你在 Suwayomi Web UI 里手动「备份 → 恢复」选择它。

## 三、本机（proot）解包注意事项 ⚠

这台机器的 `tar` 有个坑：**先 `cd` 到目标目录再解包会失败**。

```bash
cd /opt/emby/programdata && tar xzf pkg.tar.gz          # ✗ Cannot mkdir / Cannot open
tar xzf pkg.tar.gz -C /opt/emby/programdata             # ✓ 正常
```

原因：容器是 proot 环境，进程 `chdir` 之后 `tar` 内部对相对路径的
`mkdirat/openat` 会被路径翻译层判错（和当年 clrjit 加载失败同源）。
现象是能建出第一层目录，第二层开始报 `No such file or directory`。

**规则：任何解包都用 `-C 绝对路径`，不要在解包前 cd。**
`restore.sh` 已经全部按这个规则写，手工操作时也请照做。

其他可用方式（备用）：`tar xzf pkg -O ./path > 文件`、`python3 tarfile`。

打包不受影响（`tar czf ... -C 源目录 .` 一直正常）。

## 四、手工回滚

恢复前的快照都在 `/opt/backup/pre-restore-*.tar.gz`：

```bash
ls -lt /opt/backup/pre-restore-*.tar.gz | head
tar xzf /opt/backup/pre-restore-emby-20261205-150903.tar.gz -C /opt/emby/programdata
```

## 五、Emby 内置备份是无效的

`Backup & Restore` 插件（MBBackup）需要 Emby Premiere，本机无授权，
任务每天 00:10 触发但 0 秒退出、不产生任何文件。别指望它。
MoviePilot v2 内核本身也不带备份功能。
所以这套自建脚本是**唯一有效**的备份路径。
