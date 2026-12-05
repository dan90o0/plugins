#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
按 Emby 库中 Images 字段记录的本地路径，用 TMDB 补图。
严格只写 Images 字段里已声明、但文件不存在的路径 —— 不改数据库、不新增条目。
"""
import sqlite3, os, sys, json, time, urllib.request, urllib.parse, shutil

MEDIA_ROOT = os.environ.get("MP_MEDIA_ROOT", "/opt/mp/media")
DB_LIVE = os.environ.get("EMBY_DB", "/opt/emby/programdata/data/library.db")
DB_COPY = os.environ.get("POSTER_DB_COPY", "/tmp/poster_db.db")
# Emby 客户端内置的 TMDB API Key，公开常量，不是私钥
TMDB_KEY = os.environ.get("TMDB_KEY", "f6bd687ffa63cd282b6ff2c6877f2669")

UA = {"User-Agent": "Mozilla/5.0 (compatible; poster-fill/1.0)"}
stats = {"ok": 0, "skip": 0, "fail": 0, "notfound": 0}

def snapshot():
    for suf in ("", "-wal", "-shm"):
        src = DB_LIVE + suf
        if os.path.exists(src):
            try:
                shutil.copy2(src, DB_COPY + suf)
            except Exception:
                pass

def tmdb(path, params=None):
    p = dict(params or {}); p["api_key"] = TMDB_KEY
    u = "https://api.themoviedb.org/3" + path + "?" + urllib.parse.urlencode(p)
    for attempt in range(3):
        try:
            r = urllib.request.Request(u, headers=UA)
            with urllib.request.urlopen(r, timeout=25) as f:
                return json.loads(f.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code == 429:
                time.sleep(3); continue
            if attempt == 2:
                raise
            time.sleep(1)
        except Exception:
            if attempt == 2:
                raise
            time.sleep(1)
    return None

def download(url, dest):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".part"
    for attempt in range(3):
        try:
            r = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(r, timeout=40) as f:
                data = f.read()
            if len(data) < 1024:
                raise ValueError("文件过小 %d" % len(data))
            with open(tmp, "wb") as w:
                w.write(data)
            os.replace(tmp, dest)
            return len(data)
        except Exception as e:
            if attempt == 2:
                raise
            time.sleep(1.5)
    return 0

def local_of(p):
    return MEDIA_ROOT + p[len("/media-cloud"):] if p.startswith("/media-cloud") else None

def parse_images(blob):
    out = []
    for seg in str(blob or "").split("|"):
        parts = seg.split("*")
        if len(parts) >= 3 and parts[0].startswith("/media-cloud"):
            out.append((parts[0], parts[2]))
    return out

def tmdb_id_of(pids):
    for seg in str(pids or "").split("|"):
        if seg.startswith("Tmdb="):
            return seg[5:].strip()
    return None

def pick(cands, prefer_lang=None):
    if not cands:
        return None
    if prefer_lang:
        m = [x for x in cands if x.get("iso_639_1") == prefer_lang]
        if m:
            return m[0]
    return sorted(cands, key=lambda x: x.get("vote_average", 0), reverse=True)[0]

def handle_series(rows, apply):
    """Series: Primary=poster, Backdrop=fanart"""
    for mid, name, pids, images in rows:
        tid = tmdb_id_of(pids)
        if not tid:
            stats["skip"] += 1; continue
        need = [(p, t) for p, t in parse_images(images) if not os.path.exists(local_of(p) or "")]
        if not need:
            stats["skip"] += 1; continue
        data = tmdb("/tv/%s/images" % tid, {"include_image_language": "zh,en,null"})
        if not data:
            stats["notfound"] += 1
            print("  [NF] %s tmdb=%s" % (name, tid)); continue
        for path, typ in need:
            url = None
            if typ == "Primary":
                c = pick(data.get("posters"), "zh")
                url = c and "https://image.tmdb.org/t/p/w780" + c["file_path"]
            elif typ == "Backdrop":
                c = pick(data.get("backdrops"))
                url = c and "https://image.tmdb.org/t/p/w1280" + c["file_path"]
            if not url:
                stats["notfound"] += 1; continue
            try:
                if apply:
                    n = download(url, local_of(path))
                    stats["ok"] += 1
                    print("  [OK] %-28s %s %dKB" % (name[:28], typ, n // 1024))
                else:
                    stats["ok"] += 1
            except Exception as e:
                stats["fail"] += 1
                print("  [ERR] %s %s: %s" % (name, typ, e))

def handle_movie(rows, apply):
    for mid, name, pids, images in rows:
        tid = tmdb_id_of(pids)
        if not tid:
            stats["skip"] += 1; continue
        need = [(p, t) for p, t in parse_images(images) if not os.path.exists(local_of(p) or "")]
        if not need:
            stats["skip"] += 1; continue
        data = tmdb("/movie/%s/images" % tid, {"include_image_language": "zh,en,null"})
        if not data:
            stats["notfound"] += 1
            print("  [NF] %s" % name); continue
        for path, typ in need:
            url = None
            if typ == "Primary":
                c = pick(data.get("posters"), "zh")
                url = c and "https://image.tmdb.org/t/p/w780" + c["file_path"]
            elif typ == "Backdrop":
                c = pick(data.get("backdrops"))
                url = c and "https://image.tmdb.org/t/p/w1280" + c["file_path"]
            if not url:
                stats["notfound"] += 1; continue
            try:
                if apply:
                    n = download(url, local_of(path))
                    stats["ok"] += 1
                    print("  [OK] %-28s %s %dKB" % (name[:28], typ, n // 1024))
                else:
                    stats["ok"] += 1
            except Exception as e:
                stats["fail"] += 1
                print("  [ERR] %s: %s" % (name, e))

def handle_season(conn, apply):
    """Season: 用父 Series 的 Tmdb + IndexNumber 取季海报"""
    rows = conn.execute(
        "select Id,ParentId,IndexNumber,Name,Images from MediaItems "
        "where Type=7 and Images like '%media-cloud%'").fetchall()
    for sid, pid, idx, name, images in rows:
        need = [(p, t) for p, t in parse_images(images) if not os.path.exists(local_of(p) or "")]
        if not need:
            stats["skip"] += 1; continue
        par = conn.execute("select Name,ProviderIds from MediaItems where Id=?", (pid,)).fetchone()
        tid = tmdb_id_of(par[1]) if par else None
        if not tid or idx is None:
            stats["skip"] += 1; continue
        data = tmdb("/tv/%s/season/%s/images" % (tid, int(idx)), {"include_image_language": "zh,en,null"})
        if not data:
            stats["notfound"] += 1; continue
        for path, typ in need:
            if typ != "Primary":
                continue
            c = pick(data.get("posters"), "zh")
            if not c:
                stats["notfound"] += 1; continue
            url = "https://image.tmdb.org/t/p/w500" + c["file_path"]
            try:
                if apply:
                    n = download(url, local_of(path))
                    stats["ok"] += 1
                    print("  [OK] S%s %-26s %dKB" % (idx, (par[0] or "")[:26], n // 1024))
                else:
                    stats["ok"] += 1
            except Exception as e:
                stats["fail"] += 1
                print("  [ERR] S%s %s: %s" % (idx, name, e))

def handle_episode(conn, apply, limit=None):
    """Episode: 按 S/E 号取 still 作缩略图"""
    q = ("select Id,ParentId,IndexNumber,ParentIndexNumber,Images from MediaItems "
         "where Type=8 and Images like '%media-cloud%'")
    if limit:
        q += " limit %d" % limit
    rows = conn.execute(q).fetchall()
    cache = {}
    for eid, spid, ep, se, images in rows:
        if ep is None or se is None:
            stats["skip"] += 1; continue
        need = [(p, t) for p, t in parse_images(images) if not os.path.exists(local_of(p) or "")]
        if not need:
            stats["skip"] += 1; continue
        # 季 -> 剧
        srow = conn.execute("select ParentId from MediaItems where Id=?", (spid,)).fetchone()
        if not srow:
            stats["skip"] += 1; continue
        srow2 = conn.execute("select Name,ProviderIds from MediaItems where Id=?", (srow[0],)).fetchone()
        tid = tmdb_id_of(srow2[1]) if srow2 else None
        if not tid:
            stats["skip"] += 1; continue
        key = (tid, int(se))
        if key not in cache:
            d = tmdb("/tv/%s/season/%s/images" % (tid, int(se)), {})
            cache[key] = d or {}
            time.sleep(0.15)
        stills = cache[key].get("stills") or []
        if not stills:
            stats["notfound"] += 1; continue
        # 按 episode_number 匹配
        m = [x for x in stills if x.get("episode_number") == int(ep)]
        c = (m or stills)[0]
        url = "https://image.tmdb.org/t/p/w300" + c["file_path"]
        path = need[0][0]
        try:
            if apply:
                download(url, local_of(path))
                stats["ok"] += 1
                if stats["ok"] % 100 == 0:
                    print("  ... 已完成 %d 集" % stats["ok"])
            else:
                stats["ok"] += 1
        except Exception:
            stats["fail"] += 1

def main():
    apply = "--apply" in sys.argv
    parts = [a for a in sys.argv[1:] if not a.startswith("--")]
    which = set(parts) if parts else {"series", "movie", "season"}

    snapshot()
    conn = sqlite3.connect(DB_COPY)
    print("模式: %s | 目标: %s" % ("写入" if apply else "预演", ",".join(sorted(which))))
    print()

    if "series" in which:
        print("--- Series ---")
        rows = conn.execute(
            "select Id,Name,ProviderIds,Images from MediaItems "
            "where Type=6 and Images like '%media-cloud%'").fetchall()
        handle_series(rows, apply)
    if "movie" in which:
        print("--- Movie ---")
        rows = conn.execute(
            "select Id,Name,ProviderIds,Images from MediaItems "
            "where Type=5 and Images like '%media-cloud%'").fetchall()
        handle_movie(rows, apply)
    if "season" in which:
        print("--- Season ---")
        handle_season(conn, apply)
    if "episode" in which:
        print("--- Episode ---")
        lim = None
        for a in parts:
            if a.isdigit():
                lim = int(a)
        handle_episode(conn, apply, lim)

    print()
    print("=" * 46)
    print("成功 %d | 跳过 %d | 无资源 %d | 失败 %d" % (
        stats["ok"], stats["skip"], stats["notfound"], stats["fail"]))

if __name__ == "__main__":
    main()
