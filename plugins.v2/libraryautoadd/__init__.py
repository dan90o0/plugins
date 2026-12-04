"""
媒体库自动添加插件

问题
----
MP 订阅下载时按「下载目录」规则自动创建分类目录，例如：

    /media-cloud/电影/动画电影
    /media-cloud/电视剧/国漫

但 Emby 的媒体库是静态配置，新目录不会自己变成库，每次都要人工去后台
「添加媒体库」选路径、选类型，漏了就变成"有文件但客户端看不到"。

本插件做什么
------------
定时扫描配置的根目录下的一级子目录，与 Emby 现有库的 Locations 比对：

1. 目录有内容、但没有任何库指向它  -> 调用 Emby API 建库
2. 库已存在、但没有封面图          -> 用库内剧集海报拼一张 640x360 封面并上传

两件事都是幂等的，跑多少遍结果一样。

边界
----
- 只读目录结构，绝不移动、删除、改名任何文件
- 只处理配置根目录下的一级子目录，不递归
- 已存在的库不改配置，只在缺封面时补图（不会覆盖已有封面）
- 空目录不建库，避免出现 0 项的空壳库
- 类型判定：根目录是「电影」-> movies，是「电视剧」-> tvshows

实现上不依赖 MP 的媒体服务器模块，直接走 Emby HTTP API，
因为建库接口（POST /Library/VirtualFolders）在 MP 的封装里没有暴露。
"""

import base64
import io
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from apscheduler.triggers.cron import CronTrigger

from app.log import logger
from app.plugins import _PluginBase
from app.schemas.types import NotificationType

# 库封面尺寸，与历史封面保持一致
COVER_W, COVER_H = 640, 360
CELLS = 4
# 单次 HTTP 超时
HTTP_TIMEOUT = 30
# 建库后等待扫描出条目的最长时间（秒）
LIB_READY_WAIT = 25


def _norm(p: str) -> str:
    """路径规范化，用于比较。统一去掉末尾斜杠。"""
    return os.path.normpath(p).rstrip("/") if p else ""


class LibraryAutoAdd(_PluginBase):
    plugin_name = "媒体库自动添加"
    plugin_desc = "扫描下载目录，把新出现的分类目录自动加成 Emby 媒体库，并补齐库封面。"
    plugin_icon = ""
    plugin_version = "1.0"
    plugin_author = "dan90o0"
    author_url = ""
    plugin_config_prefix = "libraryautoadd_"
    plugin_order = 87
    auth_level = 1

    _enabled: bool = False
    _onlyonce: bool = False
    _cron: str = "*/30 * * * *"
    _movie_root: str = "/media-cloud/电影"
    _tv_root: str = "/media-cloud/电视剧"
    _auto_cover: bool = True
    _notify: bool = True
    _dry_run: bool = False
    _emby_host: str = ""
    _emby_apikey: str = ""

    # ------------------------- 生命周期 -------------------------
    def init_plugin(self, config: dict = None):
        if config:
            self._enabled = bool(config.get("enabled"))
            self._onlyonce = bool(config.get("onlyonce"))
            self._cron = (config.get("cron") or "*/30 * * * *").strip()
            self._movie_root = (config.get("movie_root") or "/media-cloud/电影").strip()
            self._tv_root = (config.get("tv_root") or "/media-cloud/电视剧").strip()
            self._auto_cover = bool(config.get("auto_cover", True))
            self._notify = bool(config.get("notify", True))
            self._dry_run = bool(config.get("dry_run", False))
            self._emby_host = (config.get("emby_host") or "").strip()
            self._emby_apikey = (config.get("emby_apikey") or "").strip()

        if self._onlyonce and self._enabled:
            logger.info("【媒体库自动添加】检测到立即运行开关，开始执行")
            self._onlyonce = False
            self.update_config(self._dump_config())
            self.sync_once(manual=True)

    def _dump_config(self) -> Dict[str, Any]:
        return {
            "enabled": self._enabled,
            "onlyonce": self._onlyonce,
            "cron": self._cron,
            "movie_root": self._movie_root,
            "tv_root": self._tv_root,
            "auto_cover": self._auto_cover,
            "notify": self._notify,
            "dry_run": self._dry_run,
            "emby_host": self._emby_host,
            "emby_apikey": self._emby_apikey,
        }

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        return [{
            "path": "/run",
            "endpoint": self.api_run,
            "methods": ["POST"],
            "auth": "apikey",
            "summary": "立即扫描并补库",
            "description": "执行一次扫描：按配置决定是否真的建库。返回本次统计。",
        }, {
            "path": "/last",
            "endpoint": self.api_last,
            "methods": ["GET"],
            "auth": "apikey",
            "summary": "查看上次执行结果",
            "description": "返回上一次扫描的明细。",
        }]

    def api_run(self) -> Dict[str, Any]:
        return self.sync_once(manual=True)

    def api_last(self) -> Dict[str, Any]:
        return self.get_data("last_result") or {}

    # ------------------------- 配置页 -------------------------
    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        return [{
            "component": "VForm",
            "content": [{
                "component": "VRow",
                "content": [
                    {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [{
                        "component": "VSwitch", "props": {"model": "enabled", "label": "启用插件"}}]},
                    {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [{
                        "component": "VSwitch", "props": {"model": "onlyonce", "label": "立即运行一次"}}]},
                    {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [{
                        "component": "VSwitch", "props": {"model": "auto_cover", "label": "自动补封面"}}]},
                    {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [{
                        "component": "VSwitch", "props": {"model": "dry_run", "label": "只检测不建库"}}]},
                ],
            }, {
                "component": "VRow",
                "content": [
                    {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [{
                        "component": "VTextField",
                        "props": {"model": "movie_root", "label": "电影根目录",
                                  "placeholder": "/media-cloud/电影"}}]},
                    {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [{
                        "component": "VTextField",
                        "props": {"model": "tv_root", "label": "电视剧根目录",
                                  "placeholder": "/media-cloud/电视剧"}}]},
                    {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [{
                        "component": "VTextField",
                        "props": {"model": "cron", "label": "执行周期（cron）",
                                  "placeholder": "*/30 * * * *"}}]},
                    {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [{
                        "component": "VSwitch", "props": {"model": "notify", "label": "有新建时通知"}}]},
                ],
            }, {
                "component": "VRow",
                "content": [
                    {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [{
                        "component": "VTextField",
                        "props": {"model": "emby_host", "label": "Emby 地址（留空自动读取）",
                                  "placeholder": "http://127.0.0.1:8096"}}]},
                    {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [{
                        "component": "VTextField",
                        "props": {"model": "emby_apikey", "label": "Emby API Key（留空自动读取）"}}]},
                ],
            }, {
                "component": "VRow",
                "content": [{"component": "VCol", "props": {"cols": 12}, "content": [{
                    "component": "VAlert",
                    "props": {"type": "info", "variant": "tonal", "density": "compact"},
                    "content": [{"component": "div", "text":
                        "扫描「电影根目录」和「电视剧根目录」下的一级子目录，"
                        "发现没有对应 Emby 库的就自动建库（电影根下的建成电影库，电视剧根下的建成剧集库）。"
                        "空目录会跳过。Emby 地址与 API Key 留空时自动从「设置 - 媒体服务器」读取。"}],
                }]}],
            }],
        }], {
            "enabled": False,
            "onlyonce": False,
            "cron": "*/30 * * * *",
            "movie_root": "/media-cloud/电影",
            "tv_root": "/media-cloud/电视剧",
            "auto_cover": True,
            "notify": True,
            "dry_run": False,
            "emby_host": "",
            "emby_apikey": "",
        }

    # ------------------------- 详情页 -------------------------
    def get_page(self) -> Optional[List[dict]]:
        data = self.get_data("last_result") or {}
        if not data:
            return [{
                "component": "VRow",
                "content": [{"component": "VCol", "props": {"cols": 12}, "content": [{
                    "component": "VAlert", "props": {"type": "info", "variant": "tonal"},
                    "content": [{"component": "div",
                                 "text": "尚未执行过扫描。启用插件并打开「立即运行一次」即可。"}],
                }]}],
            }]

        cards = []
        for label, value in [
            ("上次执行", (data.get("time") or "-")[5:16]),
            ("新建库", str(data.get("created_count", 0))),
            ("补封面", str(data.get("cover_count", 0))),
            ("已存在", str(data.get("exist_count", 0))),
            ("跳过", str(data.get("skipped_count", 0))),
        ]:
            cards.append({
                "component": "VCol", "props": {"cols": 6, "md": 2},
                "content": [{
                    "component": "VCard", "props": {"variant": "tonal", "color": "info"},
                    "content": [{
                        "component": "VCardText", "props": {"class": "text-center"},
                        "content": [
                            {"component": "div", "props": {"class": "text-caption"}, "text": label},
                            {"component": "div", "props": {"class": "text-h6"}, "text": value},
                        ],
                    }],
                }],
            })

        rows = []
        for r in (data.get("logs") or []):
            rows.append({
                "component": "TR",
                "content": [
                    {"component": "TD", "text": str(r.get("name") or "")[:24]},
                    {"component": "TD", "text": str(r.get("action") or "")},
                    {"component": "TD", "text": str(r.get("detail") or "")[:40]},
                ],
            })

        table = [{"component": "THead", "content": [{"component": "TR", "content": [
            {"component": "TH", "text": "目录/库"},
            {"component": "TH", "text": "动作"},
            {"component": "TH", "text": "说明"},
        ]}]}]
        if rows:
            table.append({"component": "TBody", "content": rows})

        return [{"component": "VRow", "content": cards}, {
            "component": "VRow",
            "content": [{"component": "VCol", "props": {"cols": 12}, "content": [{
                "component": "VCard", "props": {"variant": "outlined"},
                "content": [{"component": "VCardText", "content": [{
                    "component": "VTable", "props": {"density": "compact"}, "content": table,
                }]}],
            }]}],
        }]

    # ------------------------- 服务 -------------------------
    def get_service(self) -> List[Dict[str, Any]]:
        if not self._enabled:
            return []
        try:
            trigger = CronTrigger.from_crontab(self._cron)
        except (ValueError, TypeError) as e:
            logger.error(f"【媒体库自动添加】cron 表达式无效：{self._cron} - {e}")
            return []
        return [{
            "id": "LibraryAutoAdd",
            "name": "媒体库自动添加",
            "trigger": trigger,
            "func": self.sync_once,
            "kwargs": {},
        }]

    def stop_service(self):
        pass

    # ------------------------- Emby 连接 -------------------------
    def _resolve_emby(self) -> Tuple[str, str]:
        """返回 (base_url, apikey)。优先插件配置，其次 MP 媒体服务器配置。"""
        host, key = self._emby_host, self._emby_apikey
        if not (host and key):
            try:
                from app.db.systemconfig_oper import SystemConfigOper
                servers = SystemConfigOper().get("MediaServers") or []
                for s in servers:
                    if str(s.get("type")).lower() != "emby":
                        continue
                    if not s.get("enabled", True):
                        continue
                    cfg = s.get("config") or {}
                    host = host or (cfg.get("host") or "")
                    key = key or (cfg.get("apikey") or "")
                    if host and key:
                        break
            except Exception as e:  # noqa: BLE001
                logger.warning(f"【媒体库自动添加】读取 MP 媒体服务器配置失败：{e}")

        if not (host and key):
            return "", ""

        # 容器内直连比走公网域名快，优先探测本机
        candidates = ["http://127.0.0.1:8096", host.rstrip("/")]
        for base in candidates:
            try:
                r = requests.get(f"{base}/System/Info", params={"api_key": key}, timeout=8)
                if r.status_code == 200:
                    return base, key
            except requests.RequestException:
                continue
        return host.rstrip("/"), key

    def _get_libs(self, host: str, key: str) -> List[Dict[str, Any]]:
        r = requests.get(f"{host}/Library/VirtualFolders", params={"api_key": key}, timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        return r.json() or []

    def _get_target_items(self, host: str, key: str, lib_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        """批量查库条目的图片标签。"""
        out: Dict[str, Dict[str, Any]] = {}
        if not lib_ids:
            return out
        try:
            r = requests.get(f"{host}/Items", params={
                "Ids": ",".join(lib_ids), "api_key": key,
            }, timeout=HTTP_TIMEOUT)
            r.raise_for_status()
            for it in (r.json() or {}).get("Items", []):
                out[str(it.get("Id"))] = it
        except requests.RequestException as e:
            logger.warning(f"【媒体库自动添加】查询库图片状态失败：{e}")
        return out

    # ------------------------- 目录扫描 -------------------------
    @staticmethod
    def _list_categories(root: str) -> List[Path]:
        p = Path(root)
        if not p.is_dir():
            return []
        out = []
        for d in sorted(p.iterdir()):
            if not d.is_dir():
                continue
            if d.name.startswith((".", "@", "$", "#")):
                continue
            out.append(d)
        return out

    @staticmethod
    def _has_content(d: Path) -> bool:
        """目录下是否有真实内容（忽略隐藏文件、占位文件）。"""
        try:
            for c in d.iterdir():
                if c.name.startswith((".", "@", "$", "#")):
                    continue
                return True
        except OSError:
            return False
        return False

    # ------------------------- 建库 -------------------------
    def _create_lib(self, host: str, key: str, name: str, ctype: str, path: str) -> Tuple[bool, str]:
        try:
            r = requests.post(f"{host}/Library/VirtualFolders", params={
                "name": name,
                "collectionType": ctype,
                "paths": path,
                "refreshLibrary": "true",
                "api_key": key,
            }, timeout=90)
            if r.status_code in (200, 204):
                return True, ""
            return False, f"HTTP {r.status_code} {r.text[:160]}"
        except requests.RequestException as e:
            return False, str(e)

    # ------------------------- 封面 -------------------------
    @staticmethod
    def _build_cover(poster_bytes: bytes) -> Optional[bytes]:
        """按历史风格合成 640x360 封面：4 格海报横排 + 底部倒影 + 白底。"""
        try:
            from PIL import Image
        except ImportError:
            return None
        try:
            src = Image.open(io.BytesIO(poster_bytes)).convert("RGB")
            resample = getattr(Image, "Resampling", Image).LANCZOS
            # 居中裁成 2:3
            sw, sh = src.size
            if sw / sh > 2 / 3:
                nw = int(sh * 2 / 3)
                src = src.crop(((sw - nw) // 2, 0, (sw + nw) // 2, sh))
            else:
                nh = int(sw * 3 / 2)
                src = src.crop((0, (sh - nh) // 2, sw, (sh + nh) // 2))

            cell_w = COVER_W // CELLS
            img_w = cell_w - 1
            poster_h = int(img_w * 1.5)
            poster = src.resize((img_w, poster_h), resample)

            canvas = Image.new("RGB", (COVER_W, COVER_H), (255, 255, 255))
            refl_h = COVER_H - poster_h - 2
            for i in range(CELLS):
                x = min(i * cell_w + (1 if i else 0), COVER_W - img_w)
                canvas.paste(poster, (x, 0))
                refl = poster.transpose(Image.FLIP_TOP_BOTTOM).resize((img_w, refl_h), resample)
                mask = Image.new("L", (img_w, refl_h), 0)
                px = mask.load()
                for y in range(refl_h):
                    a = int(135 * (1 - y / max(refl_h - 1, 1)) ** 1.3)
                    for xx in range(img_w):
                        px[xx, y] = a
                canvas.paste(refl, (x, poster_h + 2), mask)

            buf = io.BytesIO()
            canvas.save(buf, "PNG", optimize=True)
            return buf.getvalue()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"【媒体库自动添加】合成封面失败：{e}")
            return None

    def _cover_lib(self, host: str, key: str, lib: Dict[str, Any]) -> bool:
        """给单个库补封面。成功返回 True。"""
        lib_id = str(lib.get("ItemId"))
        try:
            r = requests.get(f"{host}/Items", params={
                "ParentId": lib_id, "Recursive": "true",
                "IncludeItemTypes": "Series,Movie", "Limit": 8,
                "Fields": "ImageTags", "api_key": key,
            }, timeout=HTTP_TIMEOUT)
            r.raise_for_status()
            items = [it for it in (r.json() or {}).get("Items", [])
                     if (it.get("ImageTags") or {}).get("Primary")]
        except requests.RequestException as e:
            logger.warning(f"【媒体库自动添加】{lib.get('Name')} 取条目失败：{e}")
            return False
        if not items:
            return False

        try:
            p = requests.get(
                f"{host}/Items/{items[0]['Id']}/Images/Primary",
                params={"maxHeight": 900, "api_key": key}, timeout=HTTP_TIMEOUT,
            )
            p.raise_for_status()
        except requests.RequestException as e:
            logger.warning(f"【媒体库自动添加】{lib.get('Name')} 下载海报失败：{e}")
            return False

        png = self._build_cover(p.content)
        if not png:
            return False

        try:
            # Emby 这个接口要 base64 文本，但 Content-Type 必须是 image/png
            u = requests.post(
                f"{host}/Items/{lib_id}/Images/Primary",
                params={"api_key": key},
                data=base64.b64encode(png),
                headers={"Content-Type": "image/png"},
                timeout=HTTP_TIMEOUT,
            )
            return u.status_code in (200, 204)
        except requests.RequestException as e:
            logger.warning(f"【媒体库自动添加】{lib.get('Name')} 上传封面失败：{e}")
            return False

    # ------------------------- 主流程 -------------------------
    def sync_once(self, manual: bool = False) -> Dict[str, Any]:
        host, key = self._resolve_emby()
        if not host:
            msg = "未找到 Emby 配置，请在插件设置里填写地址与 API Key"
            logger.error(f"【媒体库自动添加】{msg}")
            return {"success": False, "message": msg}

        try:
            libs = self._get_libs(host, key)
        except requests.RequestException as e:
            msg = f"连接 Emby 失败：{e}"
            logger.error(f"【媒体库自动添加】{msg}")
            return {"success": False, "message": msg}

        exist_paths = {_norm(loc) for lib in libs for loc in (lib.get("Locations") or [])}
        exist_names = {lib.get("Name") for lib in libs}
        roots = [(self._movie_root, "movies"), (self._tv_root, "tvshows")]

        logs: List[Dict[str, str]] = []
        created: List[str] = []
        exist_cnt = 0
        skipped: List[str] = []

        for root, ctype in roots:
            for d in self._list_categories(root):
                path = _norm(str(d))
                if path in exist_paths:
                    exist_cnt += 1
                    continue
                if not self._has_content(d):
                    skipped.append(d.name)
                    logs.append({"name": d.name, "action": "跳过", "detail": "空目录"})
                    continue
                if d.name in exist_names:
                    skipped.append(d.name)
                    logs.append({"name": d.name, "action": "跳过", "detail": "同名库已存在但路径不同"})
                    continue

                if self._dry_run:
                    created.append(d.name)
                    logs.append({"name": d.name, "action": "待建（演练）", "detail": path})
                    logger.info(f"【媒体库自动添加】演练：将新建库 {d.name} -> {path}")
                    continue

                ok, err = self._create_lib(host, key, d.name, ctype, path)
                if ok:
                    created.append(d.name)
                    exist_names.add(d.name)
                    exist_paths.add(path)
                    logs.append({"name": d.name, "action": "新建库", "detail": f"{ctype} · {path}"})
                    logger.info(f"【媒体库自动添加】已新建库：{d.name}（{ctype}）-> {path}")
                else:
                    skipped.append(d.name)
                    logs.append({"name": d.name, "action": "失败", "detail": err})
                    logger.error(f"【媒体库自动添加】新建库失败 {d.name}：{err}")

        # 封面阶段：只处理根目录下的库，缺 Primary 才补
        cover_cnt = 0
        if self._auto_cover and not self._dry_run and created:
            # 建库后稍等，让扫描先出条目，否则取不到海报
            time.sleep(8)
            try:
                libs = self._get_libs(host, key)
            except requests.RequestException:
                libs = []

        if self._auto_cover and not self._dry_run:
            scope = [_norm(r) for r, _ in roots]
            in_scope = []
            for lib in libs:
                locs = [_norm(x) for x in (lib.get("Locations") or [])]
                if any(loc == s or loc.startswith(s + os.sep) for loc in locs for s in scope):
                    in_scope.append(lib)
            tags = self._get_target_items(host, key, [str(x.get("ItemId")) for x in in_scope])
            for lib in in_scope:
                it = tags.get(str(lib.get("ItemId"))) or {}
                if (it.get("ImageTags") or {}).get("Primary"):
                    continue
                if self._cover_lib(host, key, lib):
                    cover_cnt += 1
                    logs.append({"name": lib.get("Name") or "", "action": "补封面", "detail": "已生成并上传"})
                    logger.info(f"【媒体库自动添加】已补封面：{lib.get('Name')}")

        result = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "manual": manual,
            "success": True,
            "created_count": len(created),
            "cover_count": cover_cnt,
            "exist_count": exist_cnt,
            "skipped_count": len(skipped),
            "created": created,
            "logs": logs,
        }
        self.save_data("last_result", result)

        if created:
            logger.info(f"【媒体库自动添加】本次新建 {len(created)} 个库：{'、'.join(created)}")
        else:
            logger.info(f"【媒体库自动添加】完成，无新目录（已存在 {exist_cnt} 个）")

        if self._notify and (created or cover_cnt):
            parts = []
            if created:
                parts.append(f"新增 {len(created)} 个媒体库：")
                for n in created[:10]:
                    parts.append(f"· {n}")
            if cover_cnt:
                parts.append(f"补封面 {cover_cnt} 个")
            try:
                self.post_message(
                    mtype=NotificationType.Subscribe,
                    title="【媒体库自动添加】",
                    text="\n".join(parts),
                )
            except Exception as e:  # noqa: BLE001
                logger.warning(f"【媒体库自动添加】发送通知失败：{e}")

        return result
