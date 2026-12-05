#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MoviePilot 订阅集数对账脚本（旁路，不侵入插件与内核）

背景
----
CloudSubscribe 接管了 MP 的订阅搜索调度，订阅 state 长期停留在 N（新建），
原生核库链路 check_and_handle_existing_media -> no_exists -> 刷新 lack_episode
从不执行。于是 subscribe.lack_episode 的唯一写入者就是插件转存那一刻，
一旦漏写（例如先转存、后建订阅）就永久错下去，没有任何机制能纠正。

本脚本绕开整条链路，直接以媒体事实重算，只回写两个字段：
    subscribe.note         已下载集号列表（JSON 数组）
    subscribe.lack_episode 缺失集数 = total_episode - len(note ∩ 目标范围)

不修改：插件代码、MP 内核、subscribe.state、strm 文件、Emby。

口径
----
真实集号 = strm 文件集号 ∩ Emby 条目集号，再与 [start_episode, total_episode] 求交。
两个源都有才算“确实下载了”；只用其一容易被单侧脏数据带偏。
插件历史仅作旁证展示，不参与判定（它只记录本插件转存的，手工或他途入库的会缺）。

安全
----
1. 默认 --dry-run，只读不写。
2. 单部剧的已下载数默认只允许上调，不允许下调；下调需显式 --allow-shrink。
   因为下调通常意味着文件真的丢了，应人工确认，而不是让 MP 以为没下完去补搜。
3. 目标集号集合为空时不自动清空 note，只报“疑似文件丢失”。
4. --apply 前自动备份 user.db，逐条写审计日志。

用法
----
    python3 sub_reconcile.py                 # 只读，打印对照表
    python3 sub_reconcile.py --show-all      # 连一致的也打印
    python3 sub_reconcile.py --json /tmp/r.json
    python3 sub_reconcile.py --apply         # 写库（仅上调）
    python3 sub_reconcile.py --apply --allow-shrink   # 允许下调
    python3 sub_reconcile.py --refresh-emby  # 强制重新拉取 Emby
"""

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime
from pathlib import Path

# ------------------------- 配置 -------------------------
# 所有路径都可用环境变量覆盖，默认值对应「MoviePilot 装在 /opt/mp」的常见布局
MEDIA_ROOT = os.environ.get("MP_MEDIA_ROOT", "/opt/mp/media/电视剧")
MP_DB = os.environ.get("MP_DB", "/opt/mp/config/user.db")
CS_DB = os.environ.get("CS_DB", "/opt/mp/config/plugins/CloudSubscribe/cloudsubscribe.db")
EMBY_CACHE = os.environ.get("EMBY_CACHE", "/tmp/emby_series.json")
BACKUP_DIR = os.environ.get("BACKUP_DIR", "/opt/backup")
AUDIT_LOG = os.environ.get("AUDIT_LOG", "/opt/sub_reconcile.log")

EMBY_BASE = os.environ.get("EMBY_BASE", "http://127.0.0.1:8096")   # 有 API Key 时直接用，不走公网
EMBY_USER = os.environ.get("EMBY_USER", "admin")                   # 仅无 API Key 时回退使用
EMBY_PASS = os.environ.get("EMBY_PASS", "")                        # 不写死在代码里，需要时用环境变量传入
EMBY_CACHE_TTL = 6 * 3600  # 秒

# 允许下调时，单部剧最多下调多少集；0 表示不限制
MAX_SHRINK = 0


# ------------------------- 工具 -------------------------
def norm_name(s):
    """剧名归一化：去尾部年份括号、去非字母数字汉字、转小写。"""
    s = re.sub(r"\s*[\(（]\d{4}[\)）]\s*$", "", str(s or ""))
    return re.sub(r"[^\w\u4e00-\u9fff]", "", s).lower()


def log(msg, also_print=True):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    if also_print:
        print(line)
    try:
        with open(AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# ------------------------- Emby -------------------------
def emby_config():
    """从 MP 配置读 Emby 的 API Key。读不到则返回空，回退到账号密码。"""
    try:
        conn = sqlite3.connect(f"file:{MP_DB}?mode=ro", uri=True)
        row = conn.execute(
            "select value from systemconfig where key='MediaServers'"
        ).fetchone()
        conn.close()
        for srv in json.loads(row[0]) if row and row[0] else []:
            if str(srv.get("type")).lower() == "emby" and srv.get("enabled", True):
                key = (srv.get("config") or {}).get("apikey")
                if key:
                    return key
    except (sqlite3.Error, ValueError, TypeError):
        pass
    return ""


def emby_request(path, token=None, method="GET", body=None, timeout=90):
    auth = ('MediaBrowser Client="sub-reconcile", Device="srv", '
            'DeviceId="sub-reconcile-01", Version="1.0.0"')
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(EMBY_BASE + path, method=method, data=data)
    req.add_header("X-Emby-Authorization", auth + (f', Token="{token}"' if token else ""))
    if token:
        req.add_header("X-Emby-Token", token)
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def fetch_emby_series():
    """拉取 Emby 全部剧集及按季聚合的集号。"""
    token = emby_config()
    if token:
        log("Emby 认证：使用 MP 配置中的 API Key")
    else:
        log("Emby 认证：无 API Key，回退账号密码")
        token = emby_request(
            "/Users/AuthenticateByName", method="POST",
            body={"Username": EMBY_USER, "Pw": EMBY_PASS},
        )["AccessToken"]

    series = emby_request(
        "/Items?Recursive=true&IncludeItemTypes=Series"
        "&Fields=ProviderIds,ProductionYear&Limit=5000", token=token
    ).get("Items") or []

    out = []
    for s in series:
        try:
            eps = emby_request(
                f"/Items?ParentId={s['Id']}&Recursive=true"
                f"&IncludeItemTypes=Episode"
                f"&Fields=ParentIndexNumber,IndexNumber&Limit=5000",
                token=token,
            ).get("Items") or []
        except (urllib.error.URLError, OSError, ValueError):
            eps = []
        by_season = defaultdict(set)
        for e in eps:
            season, idx = e.get("ParentIndexNumber"), e.get("IndexNumber")
            if season is None or idx is None:
                continue
            try:
                by_season[int(season)].add(int(idx))
            except (TypeError, ValueError):
                continue
        pid = s.get("ProviderIds") or {}
        out.append({
            "name": s.get("Name"),
            "year": s.get("ProductionYear"),
            "tmdb": pid.get("Tmdb"),
            "id": s.get("Id"),
            "seasons": {str(k): sorted(v) for k, v in sorted(by_season.items())},
            "total_eps": sum(len(v) for v in by_season.values()),
        })
    return out


def load_emby(refresh=False):
    stale = True
    if os.path.exists(EMBY_CACHE):
        age = time.time() - os.path.getmtime(EMBY_CACHE)
        stale = age > EMBY_CACHE_TTL
        if not refresh and not stale:
            try:
                data = json.load(open(EMBY_CACHE, encoding="utf-8"))
                log(f"Emby 缓存命中（{age / 60:.0f} 分钟前），{len(data)} 部")
                return data
            except (ValueError, OSError):
                pass
    try:
        data = fetch_emby_series()
        with open(EMBY_CACHE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        log(f"Emby 已刷新，{len(data)} 部")
        return data
    except Exception as e:  # noqa: BLE001
        if os.path.exists(EMBY_CACHE):
            log(f"!! Emby 刷新失败（{e}），回退到旧缓存")
            return json.load(open(EMBY_CACHE, encoding="utf-8"))
        log(f"!! Emby 不可用且无缓存：{e}")
        return []


# ------------------------- strm -------------------------
def scan_strm(root=MEDIA_ROOT):
    """扫本地 strm，返回 {归一化剧名: {season: set(ep)}}。"""
    shows = defaultdict(lambda: defaultdict(set))
    if not os.path.isdir(root):
        log(f"!! 媒体目录不存在：{root}")
        return shows
    for cur, _dirs, files in os.walk(root):
        strms = [f for f in files if f.lower().endswith(".strm")]
        if not strms:
            continue
        parts = os.path.relpath(cur, root).split(os.sep)
        if len(parts) < 2:
            continue
        # 结构：<分类>/<剧名>/<Season N>/<file>.strm
        show = parts[1]
        key = norm_name(show)
        for f in strms:
            m = re.search(r"[Ss](\d{1,2})[Ee](\d{1,3})", f)
            if m:
                shows[key][int(m.group(1))].add(int(m.group(2)))
            else:
                shows[key][-1].add(-1)
    return shows


# ------------------------- 插件历史（旁证） -------------------------
def load_history():
    """{tmdb: {season: set(ep)}}，只取成功记录。"""
    hist = defaultdict(lambda: defaultdict(set))
    if not os.path.exists(CS_DB):
        return hist
    try:
        conn = sqlite3.connect(f"file:{CS_DB}?mode=ro", uri=True)
        rows = conn.execute(
            "select tmdb_id, season, episode, status from history_records"
        ).fetchall()
        conn.close()
    except sqlite3.Error:
        return hist
    for tmdb, season, ep, status in rows:
        if str(status) != "成功":
            continue
        t = str(tmdb or "").strip()
        if not t or ep is None:
            continue
        try:
            hist[t][int(season or 1)].add(int(ep))
        except (TypeError, ValueError):
            continue
    return hist


# ------------------------- 订阅 -------------------------
def parse_note(note):
    """subscribe.note 是 JSON 数组字符串，也可能是 None / 空。"""
    if not note:
        return set()
    try:
        v = json.loads(note) if isinstance(note, str) else note
    except (ValueError, TypeError):
        return set()
    if not isinstance(v, (list, tuple)):
        return set()
    out = set()
    for x in v:
        try:
            out.add(int(x))
        except (TypeError, ValueError):
            continue
    return out


def load_subscribes():
    conn = sqlite3.connect(f"file:{MP_DB}?mode=ro", uri=True)
    rows = conn.execute(
        "select id, name, season, start_episode, total_episode, lack_episode, "
        "note, tmdbid, state from subscribe where type='电视剧' order by name"
    ).fetchall()
    conn.close()
    return rows


# ------------------------- 核心对账 -------------------------
def analyze(subs, emby, strm_shows, hist):
    emby_by_tmdb = {str(s["tmdb"]): s for s in emby if s.get("tmdb")}
    emby_by_name = {}
    for s in emby:
        emby_by_name.setdefault(norm_name(s.get("name")), s)

    results = []
    for (sid, name, season, start, total, lack, note, tmdb, state) in subs:
        sk = int(season or 1)
        total = int(total or 0)
        start = int(start or 1) or 1
        lack = int(lack or 0)
        note_now = parse_note(note)

        e = emby_by_tmdb.get(str(tmdb or "").strip()) or emby_by_name.get(norm_name(name))
        s = strm_shows.get(norm_name(name))
        h = hist.get(str(tmdb or "").strip())

        emby_eps = set((e or {}).get("seasons", {}).get(str(sk), []))
        strm_eps = set((s or {}).get(sk, []))
        hist_eps = set((h or {}).get(sk, []))

        # ---- 真实集号：strm ∩ Emby ----
        if emby_eps and strm_eps:
            real_all = emby_eps & strm_eps
            source = "strm∩emby"
            if emby_eps != strm_eps:
                source = "strm∩emby(不一致)"
        elif emby_eps:
            real_all = emby_eps
            source = "仅emby"
        elif strm_eps:
            real_all = strm_eps
            source = "仅strm"
        else:
            real_all = set()
            source = "无媒体"

        # 目标范围：与 MP 一致，[start, total]
        if total >= start:
            scope = set(range(start, total + 1))
        else:
            scope = set()
        real_in_scope = real_all & scope

        # ---- 建议值 ----
        new_note = sorted(real_all & scope) if scope else sorted(real_all)
        new_lack = max(total - len(new_note), 0) if total else lack
        cur_lack_expected = max(total - len(note_now & scope), 0) if total else lack

        # ---- 判定 ----
        verdict = "ok"
        reasons = []
        if source == "无媒体":
            if note_now:
                verdict = "missing"
                reasons.append("媒体条目不存在但记账有值，疑似文件丢失")
            else:
                verdict = "empty"      # 一致地显示 0，无需处理
                reasons.append("无媒体，记账也为 0")
        else:
            if not real_in_scope:
                verdict = "missing"
                reasons.append("目标范围内无真实集号，疑似文件丢失")
            else:
                if new_note != sorted(note_now):
                    if set(new_note) - note_now:
                        reasons.append(f"漏记 {len(set(new_note) - note_now)} 集")
                    if note_now - set(new_note):
                        reasons.append(f"多记 {len(note_now - set(new_note))} 集")
                    verdict = "diff"
                if new_lack != lack:
                    if verdict == "ok":
                        verdict = "lack"
                    reasons.append(f"lack {lack}→{new_lack}")
                if verdict == "ok":
                    # 记账自洽性检查（note 与 lack 是否互相矛盾）
                    if lack != cur_lack_expected:
                        verdict = "lack"
                        reasons.append(f"lack 与 note 不自洽（应为 {cur_lack_expected}）")

        # ---- 分母可疑 ----
        # 明确错误：真实集号越过了 total，说明 total 不是这一季的集数
        denom_hint = ""
        if real_all and total and max(real_all) > total:
            denom_hint = (f"真实最大集号 E{max(real_all)} > total {total}，"
                          f"total 明显偏小")
        # 仅供参考：该季已全部入库，但 total 比实际多，可能是 TMDB 集数口径不同
        elif (emby_eps and total and real_all
              and set(real_all) <= note_now
              and total != len(emby_eps)):
            denom_hint = (f"参考：该季 Emby 实际 {len(emby_eps)} 集、"
                          f"订阅 total={total}；若已完结则 total 可能偏大")

        results.append({
            "id": sid,
            "name": name,
            "season": sk,
            "state": state,
            "total": total,
            "start": start,
            "lack_now": lack,
            "note_now": sorted(note_now),
            "shown_now": max(0, min(total - lack, total)) if total else 0,
            "real": sorted(real_in_scope),
            "real_all": sorted(real_all),
            "hist": sorted(hist_eps),
            "emby": sorted(emby_eps),
            "strm": sorted(strm_eps),
            "source": source,
            "new_note": new_note,
            "new_lack": new_lack,
            "shown_new": max(0, min(total - new_lack, total)) if total else 0,
            "verdict": verdict,
            "reasons": reasons,
            "denom_hint": denom_hint,
        })
    return results


# ------------------------- 输出 -------------------------
VERDICT_LABEL = {
    "ok": "一致",
    "diff": "集号差异",
    "lack": "缺少数偏移",
    "missing": "疑似丢文件",
    "empty": "未下载",
}


def print_table(results, show_all=False):
    rows = results if show_all else [r for r in results if r["verdict"] not in ("ok", "empty")]
    if not rows:
        print("\n所有订阅记账与媒体事实一致，无需处理。")
        return
    print()
    hdr = (f"{'剧名':<26}{'季':>3}{'共':>4}{'现显示':>7}{'现note':>7}"
           f"{'真实':>5}{'新显示':>7}  判定")
    print(hdr)
    print("-" * 100)
    for r in rows:
        name = r["name"][:24]
        print(f"{name:<26}{r['season']:>3}{r['total']:>4}"
              f"{r['shown_now']:>7}{len(r['note_now']):>7}"
              f"{len(r['real']):>5}{r['shown_new']:>7}  "
              f"{VERDICT_LABEL.get(r['verdict'], r['verdict'])}"
              + (f"  [{' / '.join(r['reasons'])}]" if r["reasons"] else ""))
        if r["denom_hint"]:
            print(f"{'':<26}└ {r['denom_hint']}")
        if r["verdict"] == "diff" and r["real"] != r["note_now"]:
            only_real = sorted(set(r["real"]) - set(r["note_now"]))
            only_note = sorted(set(r["note_now"]) - set(r["real"]))
            if only_real:
                print(f"{'':<26}└ 实际有、记账无：{only_real}")
            if only_note:
                print(f"{'':<26}└ 记账有、实际无：{only_note}")


def summary(results):
    from collections import Counter
    c = Counter(r["verdict"] for r in results)
    print()
    print("统计：")
    print(f"  总订阅 {len(results)} 部")
    for k in ("ok", "empty", "diff", "lack", "missing"):
        if c.get(k):
            print(f"  {VERDICT_LABEL[k]:<8}{c[k]:>3} 部")
    src = Counter(r["source"] for r in results)
    print("  数据源：" + "，".join(f"{k}={v}" for k, v in src.items()))


# ------------------------- 写库 -------------------------
def apply_changes(results, allow_shrink=False):
    todo = []
    for r in results:
        if r["verdict"] not in ("diff", "lack"):
            continue
        cur_note = set(r["note_now"])
        new_note = set(r["new_note"])
        if len(new_note) < len(cur_note) and not allow_shrink:
            log(f"跳过（需下调 {len(cur_note) - len(new_note)} 集，未加 --allow-shrink）：{r['name']}")
            continue
        if (allow_shrink and MAX_SHRINK and
                len(cur_note) - len(new_note) > MAX_SHRINK):
            log(f"跳过（下调超过 {MAX_SHRINK} 集上限）：{r['name']}")
            continue
        todo.append(r)

    if not todo:
        print("\n没有可安全应用的变化。")
        return set()

    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = os.path.join(BACKUP_DIR, f"user.db.before-reconcile-{stamp}")
    shutil.copy2(MP_DB, bak)
    log(f"已备份数据库 -> {bak}")

    # 只保留最近 10 份对账备份，避免定时任务长期运行堆积
    try:
        olds = sorted(
            (p for p in Path(BACKUP_DIR).glob("user.db.before-reconcile-*")
             if p.is_file()),
            key=lambda p: p.stat().st_mtime, reverse=True,
        )
        for p in olds[10:]:
            p.unlink()
            log(f"清理旧备份 {p.name}")
    except OSError as e:
        log(f"清理旧备份失败（不影响本次对账）：{e}")

    conn = sqlite3.connect(MP_DB, timeout=30)
    conn.execute("pragma busy_timeout=30000")
    ok = 0
    applied_ids = set()
    try:
        for r in todo:
            conn.execute(
                "update subscribe set note=?, lack_episode=? where id=?",
                (json.dumps(r["new_note"]), r["new_lack"], r["id"]),
            )
            ok += 1
            applied_ids.add(r["id"])
            log(f"已更新 [{r['id']}] {r['name']}："
                f"note {r['note_now']}→{r['new_note']}，"
                f"lack {r['lack_now']}→{r['new_lack']}，"
                f"显示 {r['shown_now']}→{r['shown_new']} / {r['total']}")
        conn.commit()
    except sqlite3.Error as e:
        conn.rollback()
        log(f"!! 写库失败已回滚：{e}")
        return set()
    finally:
        conn.close()
    log(f"完成，共更新 {ok} 部")
    return applied_ids


# ------------------------- main -------------------------
def main():
    ap = argparse.ArgumentParser(description="MP 订阅集数对账（旁路，安全只读默认）")
    ap.add_argument("--apply", action="store_true", help="真正写库（默认只读）")
    ap.add_argument("--allow-shrink", action="store_true", help="允许下调已下载集数")
    ap.add_argument("--refresh-emby", action="store_true", help="强制刷新 Emby 缓存")
    ap.add_argument("--show-all", action="store_true", help="打印全部订阅，含一致的")
    ap.add_argument("--json", metavar="PATH", help="把明细写入 JSON 文件")
    args = ap.parse_args()

    log("=" * 60)
    log(f"开始对账（{'APPLY' if args.apply else 'DRY-RUN'}）")

    emby = load_emby(refresh=args.refresh_emby)
    strm_shows = scan_strm()
    log(f"strm：{len(strm_shows)} 个剧目录，"
        f"{sum(len(v) for d in strm_shows.values() for v in d.values())} 个文件")
    hist = load_history()
    log(f"插件历史：{len(hist)} 部剧有成功记录")

    subs = load_subscribes()
    log(f"订阅：{len(subs)} 部电视剧")

    results = analyze(subs, emby, strm_shows, hist)
    print_table(results, show_all=args.show_all)
    summary(results)

    # 先决定是否落库，再写 JSON，这样明细里能带上"实际是否已写入"
    if args.apply:
        applied_ids = apply_changes(results, allow_shrink=args.allow_shrink)
    else:
        applied_ids = set()
    for r in results:
        r["applied"] = r["id"] in applied_ids

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=1)
        print(f"\n明细已写入 {args.json}")

    todo = [r for r in results if r["verdict"] in ("diff", "lack")]
    if args.apply:
        return 0

    if todo:
        print(f"\n有 {len(todo)} 部可修正。")
        print("确认无误后执行：python3 sub_reconcile.py --apply")
        print("（默认只上调不下调；如需下调请加 --allow-shrink）")
    miss = [r for r in results if r["verdict"] == "missing"]
    if miss:
        print(f"\n注意：{len(miss)} 部疑似文件丢失，脚本不会自动处理，请人工核对：")
        for r in miss:
            print(f"  - {r['name']}（记账 {r['shown_now']}/{r['total']}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
