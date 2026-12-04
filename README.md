# MoviePilot 自用插件合集

两个在自建 MoviePilot + Emby 环境里实际跑起来的插件。

## 插件列表

| 插件 ID | 名称 | 说明 |
|---|---|---|
| `LibraryAutoAdd` | 媒体库自动添加 | 扫描 `/media-cloud` 下的一级分类目录，发现没有对应 Emby 库的目录就自动建库（父目录是「电影」建成 `movies`，是「电视剧」建成 `tvshows`），并给缺封面的库自动拼一张四格海报封面 |
| `SubscribeReconcile` | 订阅集数对账 | 解决 CloudSubscribe 接管订阅后，MP 前端「已下载集数」与 Emby 实际集数对不上的问题。以 strm 文件和 Emby 条目为准做三方比对，只修改 `note` 与 `lack_episode` 两个字段 |

## 安装

MoviePilot → 设置 → 插件 → 插件仓库，填入本仓库的 GitHub 地址：

```
https://github.com/dan90o0/moviepilot-plugins
```

然后在插件市场里搜索「媒体库自动添加」或「订阅集数对账」安装。

也可以手动放进 `app/plugins/` 目录，并在系统配置的 `UserInstalledPlugins` 里登记插件 ID。

## 设计说明

### 媒体库自动添加

- 只扫一级子目录，不递归，避免把单部剧误判成分类
- 空目录不建库，防止出现 0 条目的空壳库
- 已存在的库完全不动；只在库缺 `Primary` 图时补封面，不覆盖手动设置过的封面
- Emby 地址与 API Key 留空时，自动从 MP 的「媒体服务器」配置读取

### 订阅集数对账

- 数据源三方：Emby API、`/media-cloud` 下的 strm 文件、CloudSubscribe 的转存记录
- 写库前自动备份，保留最近 10 份
- 默认只报告不改数据，需要显式开启写入
- 不对 `total_episode` 做修改（跨季口径问题风险不对等）

## 环境

- MoviePilot v2
- Emby 4.8+
- Python 3.11

## 许可

MIT
