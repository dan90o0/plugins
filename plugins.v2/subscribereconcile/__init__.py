"""
订阅集数对账插件

背景
----
CloudSubscribe 接管了 MP 的订阅搜索调度（subscribe_search / new_subscribe_search /
subscribe_refresh 三个 job 被整体替换），订阅 state 长期停留在 N（新建），
而 MP 的订阅主循环只处理 R、P 两种状态：

    subscribes = SubscribeOper().list(self.get_states_for_search('R'))   # 返回 "R,P"

于是原生核库链路 check_and_handle_existing_media -> no_exists -> 刷新 lack_episode
在这台机器上从未执行过。subscribe.lack_episode 的唯一写入者变成插件转存的那一刻，
一旦漏写（典型场景：先转存、后建订阅），数字就永久错下去，没有任何机制能纠正。

而前端「已下载 X」的计算是纯算数：

    downloaded = total_episode - lack_episode

既不读 Emby，也不看文件。账错了就一路错到底。

本插件的作用
------------
绕开整条链路，定时以媒体事实重算，只回写 subscribe.note 和 subscribe.lack_episode。
不碰插件代码、MP 内核、订阅 state、strm 文件、Emby。

真实集号口径：strm 文件集号 ∩ Emby 条目集号，再与 [start_episode, total_episode] 求交。
两个源都有才算确实下载了，只用其一容易被单侧脏数据带偏。

实现方式
--------
本插件只是调度壳，实际对账由 /opt/sub_reconcile.py 以子进程执行：
- 逻辑只有一份，脚本可单独手动跑，结果与插件定时跑完全一致
- 子进程隔离，对账出错不影响 MP 主进程
- 脚本自带备份、审计日志、只上调不下调等安全策略
"""

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from apscheduler.triggers.cron import CronTrigger

from app.log import logger
from app.plugins import _PluginBase
from app.schemas.types import NotificationType

# 实际执行对账的脚本（逻辑单一实现，插件只负责调度与展示）
# 打包进插件目录，跟随插件一起从市场安装/更新；仍兼容旧的 /opt/sub_reconcile.py 部署
_PLUGIN_DIR = Path(__file__).parent
_BUNDLED_SCRIPT = _PLUGIN_DIR / "sub_reconcile.py"
LEGACY_SCRIPT = Path("/opt/sub_reconcile.py")


def _resolve_script() -> Path:
    """优先用插件自带的脚本，其次回退到 /opt 下的旧部署。"""
    if _BUNDLED_SCRIPT.exists():
        return _BUNDLED_SCRIPT
    return LEGACY_SCRIPT


RECONCILE_SCRIPT = str(_resolve_script())
# 脚本把明细写到这个文件，插件读取后展示
RESULT_JSON = "/tmp/sub_reconcile_result.json"
# 单次执行超时（秒）
RUN_TIMEOUT = 900

VERDICT_LABEL = {
    "ok": "一致",
    "diff": "集号差异",
    "lack": "缺少数偏移",
    "missing": "疑似丢文件",
    "empty": "未下载",
}


class SubscribeReconcile(_PluginBase):
    # 插件名称
    plugin_name = "订阅集数对账"
    # 插件描述
    plugin_desc = "以 strm 文件与 Emby 条目为准，定时校正 MP 订阅的已下载集数与缺失集数。"
    # 插件图标
    plugin_icon = ""
    # 插件版本
    plugin_version = "1.1"
    # 插件作者
    plugin_author = "dan90o0"
    # 作者主页
    author_url = ""
    # 插件配置项ID前缀
    plugin_config_prefix = "subscribereconcile_"
    # 加载顺序
    plugin_order = 88
    # 可使用的用户级别
    auth_level = 1

    # 私有属性
    _enabled: bool = False
    _onlyonce: bool = False
    _cron: str = "0 4 * * *"
    _auto_apply: bool = True
    _allow_shrink: bool = False
    _notify: bool = True

    def init_plugin(self, config: dict = None):
        if config:
            self._enabled = bool(config.get("enabled"))
            self._onlyonce = bool(config.get("onlyonce"))
            self._cron = (config.get("cron") or "0 4 * * *").strip()
            self._auto_apply = bool(config.get("auto_apply", True))
            self._allow_shrink = bool(config.get("allow_shrink", False))
            self._notify = bool(config.get("notify", True))

        # 立即运行一次
        if self._onlyonce and self._enabled:
            logger.info("【订阅对账】检测到立即运行开关，开始执行")
            self._onlyonce = False
            # 关掉开关，避免下次重启重复执行
            self.update_config({
                "enabled": self._enabled,
                "onlyonce": False,
                "cron": self._cron,
                "auto_apply": self._auto_apply,
                "allow_shrink": self._allow_shrink,
                "notify": self._notify,
            })
            self.run_reconcile(manual=True)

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
            "summary": "立即执行订阅对账",
            "description": "执行一次对账：按配置决定是否写库。返回本次统计。",
        }, {
            "path": "/last",
            "endpoint": self.api_last,
            "methods": ["GET"],
            "auth": "apikey",
            "summary": "查看上次对账结果",
            "description": "返回上一次对账的明细，供外部脚本或监控读取。",
        }]

    def api_run(self) -> Dict[str, Any]:
        return self.run_reconcile(manual=True)

    def api_last(self) -> Dict[str, Any]:
        return self.get_data("last_result") or {}

    # ------------------------- 配置页 -------------------------
    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "enabled", "label": "启用插件"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "onlyonce", "label": "立即运行一次"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "auto_apply", "label": "自动写库"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "allow_shrink", "label": "允许下调"},
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "cron",
                                        "label": "执行周期（cron）",
                                        "placeholder": "0 4 * * *",
                                        "hint": "默认每天 04:30 前错开插件的 02/10/18 点任务",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "notify", "label": "有变更时发送通知"},
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [{
                            "component": "VCol",
                            "props": {"cols": 12},
                            "content": [{
                                "component": "VAlert",
                                "props": {
                                    "type": "info",
                                    "variant": "tonal",
                                    "density": "compact",
                                },
                                "content": [{
                                    "component": "div",
                                    "text": "「自动写库」关闭时只做检测并记录，不改动数据库。"
                                            "「允许下调」关闭时只允许上调已下载集数——"
                                            "下调通常意味着文件真的丢了，应人工核对后再开。",
                                }],
                            }],
                        }],
                    },
                ],
            }
        ], {
            "enabled": False,
            "onlyonce": False,
            "cron": "0 4 * * *",
            "auto_apply": True,
            "allow_shrink": False,
            "notify": True,
        }

    # ------------------------- 详情页 -------------------------
    def get_page(self) -> Optional[List[dict]]:
        data = self.get_data("last_result") or {}
        if not data:
            return [{
                "component": "VRow",
                "content": [{
                    "component": "VCol",
                    "props": {"cols": 12},
                    "content": [{
                        "component": "VAlert",
                        "props": {"type": "info", "variant": "tonal"},
                        "content": [{"component": "div",
                                     "text": "尚未执行过对账。启用插件并打开「立即运行一次」即可。"}],
                    }],
                }],
            }]

        summary_cards = []
        items = [
            ("上次执行", (data.get("time") or "-")[5:16]),
            ("总订阅", str(data.get("total", 0))),
            ("记账一致", str(data.get("ok", 0))),
            ("未下载", str(data.get("empty", 0))),
            ("本次修正", str(data.get("applied", 0))),
            ("待处理", str(data.get("pending", 0))),
        ]
        for label, value in items:
            summary_cards.append({
                "component": "VCol",
                "props": {"cols": 6, "md": 2},
                "content": [{
                    "component": "VCard",
                    "props": {"variant": "tonal", "color": "info"},
                    "content": [{
                        "component": "VCardText",
                        "props": {"class": "text-center"},
                        "content": [
                            {"component": "div", "props": {"class": "text-caption"}, "text": label},
                            {"component": "div", "props": {"class": "text-h6"}, "text": value},
                        ],
                    }],
                }],
            })

        rows = []
        for r in (data.get("diffs") or []):
            rows.append({
                "component": "TR",
                "content": [
                    {"component": "TD", "text": str(r.get("name") or "")[:28]},
                    {"component": "TD", "text": f"{r.get('shown_now')}/{r.get('total')}"},
                    {"component": "TD", "text": f"{r.get('shown_new')}/{r.get('total')}"},
                    {"component": "TD", "text": VERDICT_LABEL.get(r.get("verdict"), "")},
                ],
            })

        table_content = [{
            "component": "THead",
            "content": [{
                "component": "TR",
                "content": [
                    {"component": "TH", "text": "剧名"},
                    {"component": "TH", "text": "当前显示"},
                    {"component": "TH", "text": "对账后"},
                    {"component": "TH", "text": "判定"},
                ],
            }],
        }]
        if rows:
            table_content.append({"component": "TBody", "content": rows})

        return [{
            "component": "VRow",
            "content": summary_cards,
        }, {
            "component": "VRow",
            "content": [{
                "component": "VCol",
                "props": {"cols": 12},
                "content": [{
                    "component": "VCard",
                    "props": {"variant": "outlined"},
                    "content": [{
                        "component": "VCardText",
                        "content": [{
                            "component": "VTable",
                            "props": {"density": "compact"},
                            "content": table_content,
                        }],
                    }],
                }],
            }],
        }]

    # ------------------------- 服务 -------------------------
    def get_service(self) -> List[Dict[str, Any]]:
        if not self._enabled:
            return []
        try:
            trigger = CronTrigger.from_crontab(self._cron)
        except (ValueError, TypeError) as e:
            logger.error(f"【订阅对账】cron 表达式无效：{self._cron} - {e}")
            return []
        return [{
            "id": "SubscribeReconcile",
            "name": "订阅集数对账",
            "trigger": trigger,
            "func": self.run_reconcile,
            "kwargs": {},
        }]

    def stop_service(self):
        pass

    # ------------------------- 核心执行 -------------------------
    def run_reconcile(self, manual: bool = False) -> Dict[str, Any]:
        """执行一次对账。manual=True 表示由手动触发。"""
        script = Path(RECONCILE_SCRIPT)
        if not script.exists():
            msg = f"对账脚本不存在：{RECONCILE_SCRIPT}"
            logger.error(f"【订阅对账】{msg}")
            return {"success": False, "message": msg}

        args = [sys.executable, str(script), "--json", RESULT_JSON, "--show-all"]
        # 只有在自动写库开关打开时才真正落库
        if self._auto_apply:
            args.append("--apply")
            if self._allow_shrink:
                args.append("--allow-shrink")

        logger.info(f"【订阅对账】开始执行：{' '.join(args)}")
        # 先清掉上一次的结果文件，避免脚本中途失败时读到旧数据当成新结果
        try:
            Path(RESULT_JSON).unlink(missing_ok=True)
        except OSError:
            pass
        try:
            proc = subprocess.run(
                args, capture_output=True, text=True, timeout=RUN_TIMEOUT
            )
        except subprocess.TimeoutExpired:
            msg = f"对账超时（>{RUN_TIMEOUT}s）"
            logger.error(f"【订阅对账】{msg}")
            return {"success": False, "message": msg}
        except OSError as e:
            msg = f"对账启动失败：{e}"
            logger.error(f"【订阅对账】{msg}")
            return {"success": False, "message": msg}

        if proc.stderr:
            logger.warning(f"【订阅对账】stderr：{proc.stderr[-1500:]}")

        # 读取明细
        detail: List[Dict[str, Any]] = []
        try:
            with open(RESULT_JSON, encoding="utf-8") as f:
                detail = json.load(f)
        except (OSError, ValueError) as e:
            logger.warning(f"【订阅对账】读取明细失败：{e}")

        if proc.returncode != 0 and not detail:
            msg = f"对账失败（退出码 {proc.returncode}）"
            logger.error(f"【订阅对账】{msg}：{proc.stdout[-800:]}")
            return {"success": False, "message": msg}

        diffs = [r for r in detail if r.get("verdict") in ("diff", "lack")]
        missing = [r for r in detail if r.get("verdict") == "missing"]
        ok_cnt = len([r for r in detail if r.get("verdict") == "ok"])
        empty_cnt = len([r for r in detail if r.get("verdict") == "empty"])

        # 以脚本回传的 applied 标记为准，而不是简单等于待修条数
        # （脚本可能因"需下调但未开 --allow-shrink"而跳过某些条目）
        applied = len([r for r in detail if r.get("applied")])

        result = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "manual": manual,
            "total": len(detail),
            "ok": ok_cnt,
            "empty": empty_cnt,
            "applied": applied,
            "pending": max(len(diffs) - applied, 0),
            "missing": len(missing),
            "diffs": diffs,
            "missing_items": [{"name": r.get("name"), "shown": f"{r.get('shown_now')}/{r.get('total')}"}
                              for r in missing],
            "success": True,
        }
        self.save_data("last_result", result)

        written = [r for r in detail if r.get("applied")]
        if written:
            logger.info(f"【订阅对账】已修正 {applied} 部："
                        + "、".join(r.get("name", "") for r in written))
        else:
            logger.info(f"【订阅对账】完成，无需要修正的订阅（共 {len(detail)} 部）")

        # 只在有变化或存在异常时发通知，避免每天刷屏
        if self._notify and (applied or missing):
            parts = []
            if applied:
                parts.append(f"已修正 {applied} 部订阅的集数记账")
                for r in written[:5]:
                    parts.append(f"· {r.get('name', '')[:20]}："
                                 f"{r.get('shown_now')}/{r.get('total')} → "
                                 f"{r.get('shown_new')}/{r.get('total')}")
            if missing:
                parts.append(f"另有 {len(missing)} 部疑似文件丢失，需人工核对")
                for r in missing[:5]:
                    parts.append(f"· {r.get('name', '')[:20]}")
            try:
                # 用「订阅」分类：多数用户的 Bark/微信渠道只勾了整理入库与订阅，
                # 用「插件」分类会被通知模块静默丢弃
                self.post_message(
                    mtype=NotificationType.Subscribe,
                    title="【订阅集数对账】",
                    text="\n".join(parts),
                )
            except Exception as e:  # noqa: BLE001
                logger.warning(f"【订阅对账】发送通知失败：{e}")

        return result
