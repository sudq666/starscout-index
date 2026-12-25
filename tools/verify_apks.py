#!/usr/bin/env python3
"""Verify every Android entry in the catalog by actually parsing its APK.

为什么这么做：index.json 里有 4100+ 个 android 条目，但绝大多数只有描述和话题，
没有证据证明它真的能装。TV 那 25 个就是这种"看起来是电视应用"筛出来的。

规则（照 F-Droid / IzzyOnDroid / Obtainium 的做法）：
  * 必须有 release，且 release 里有 .apk 资产（跳过 debug 包、超过 90MB 的包）
  * 下载下来用 aapt 读 manifest：包名、versionCode/versionName、minSdk、ABI、label
  * 记 sha256 与体积；同一仓库两次核验 sha256 变化即视为发版，重算
  * versionCode 比上次核验更小 -> 标 version_regressed（发布回退，客户端可据此提示）
  * 体积小于 8KB / 读不到包名 / manifest 解析失败的，标记 excluded，客户端不再展示
  * TV 判定只认 manifest 证据：LEANBACK_LAUNCHER / android.software.leanback / live_tv

滚动核验（v3 起并行，v3.1 起限速）：
  * --jobs 个线程同时取包，--rate 控制整体 API 请求频率（默认 4 次/秒）
  * 限流/5xx/超时一律按「本轮跳过」处理，绝不写成 excluded ——
    被限流误判成"没有 release"会让条目从客户端消失，这是最危险的错
  * 单轮通过率低于 15% 视为疑似限流，整轮数据不写回，直接报错
  * 优先级：从没核验过的按星数从高到低先核；已核验过的按上次核验时间从旧到新补
  * 已核验超过 7 天的重新排队，全量 4100 条约一夜跑完，之后每天复查一轮

产出：
  data/verify.json  每个仓库的核验事实（含 checked_at）+ gate（本轮质量门槛与覆盖率）
  data/index.json   就地补 t(版本) v(核验日) pk(包名) tv(电视) sz(体积MB) x(排除标记)
  data/tv.json      通过 leanback 证据的电视应用清单
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

UA = "StarScout-Index/3.1 (+https://github.com/sudq666/StarScout)"
API = "https://api.github.com"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
MAX_APK_BYTES = 90 * 1024 * 1024
MIN_APK_BYTES = 8 * 1024
RECHECK_DAYS = 7
MIN_PASS_RATE = 0.15

STOP = threading.Event()
LOCK = threading.Lock()
LIMIT = None


class RateLimited(Exception):
    """被 GitHub 限流或临时不可用，本轮跳过该条目，不写结论。"""


class Limiter:
    """全局请求节流：保证整体不超过 per_sec 次/秒，避免撞 GitHub 二级限流。"""

    def __init__(self, per_sec: float):
        self.interval = 1.0 / max(0.5, float(per_sec))
        self.next_at = 0.0

    def wait(self):
        with LOCK:
            now = time.time()
            if now < self.next_at:
                delay = self.next_at - now
                self.next_at += self.interval
            else:
                delay = 0.0
                self.next_at = now + self.interval
        if delay > 0:
            time.sleep(delay)


def today() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def gh(path: str, token: str):
    if LIMIT is not None:
        LIMIT.wait()
    req = urllib.request.Request(API + path, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": UA,
        "Authorization": "Bearer " + token,
        "X-GitHub-Api-Version": "2022-11-28",
    })
    with urllib.request.urlopen(req, timeout=45) as r:
        return json.loads(r.read().decode("utf-8"))


def gh_quiet(path: str, token: str):
    """返回 (data, status)。status: ok / missing / transient。transient 绝不写成排除。"""
    for attempt in range(4):
        try:
            return gh(path, token), "ok"
        except urllib.error.HTTPError as e:
            if e.code in (404, 410, 422, 451):
                return None, "missing"
            if e.code == 401:
                # 令牌失效时不能把整站条目判死，交给上层当临时问题跳过
                return None, "transient"
            if e.code in (403, 429):
                time.sleep(3 + attempt * 4)
                continue
            if e.code >= 500:
                time.sleep(2 + attempt * 3)
                continue
            return None, "missing"
        except Exception:
            time.sleep(1 + attempt * 2)
            continue
    return None, "transient"


def pick_apk(release: dict):
    best = None
    for a in release.get("assets") or []:
        name = (a.get("name") or "").lower()
        if not name.endswith(".apk") or "debug" in name or "source" in name:
            continue
        size = a.get("size") or 0
        if size <= 0 or size > MAX_APK_BYTES:
            continue
        rank = 0 if "universal" in name else (1 if "arm64" in name else (2 if "arm" in name else 3))
        if best is None or rank < best[0]:
            best = (rank, a)
    return best[1] if best else None


def download(url: str, token: str, dst: str) -> int:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Authorization": "Bearer " + token})
    total = 0
    try:
        with urllib.request.urlopen(req, timeout=120) as r, open(dst, "wb") as f:
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_APK_BYTES:
                    raise RuntimeError("apk too large")
                f.write(chunk)
    except urllib.error.HTTPError as e:
        if e.code in (403, 429) or e.code >= 500:
            raise RateLimited("http %d" % e.code)
        raise
    return total


def badging(path: str) -> dict:
    exe = shutil.which("aapt")
    if not exe:
        raise RuntimeError("aapt missing")
    out = subprocess.run([exe, "dump", "badging", path], capture_output=True, text=True, timeout=180)
    text = out.stdout or ""
    if "package: name=" not in text:
        raise RuntimeError("aapt: " + (out.stderr or text or "")[:160])
    info: dict = {}
    m = re.search(r"package: name='([^']+)' versionCode='([^']+)' versionName='([^']*)'", text)
    if m:
        info["pkg"], info["code"], info["ver"] = m.group(1), m.group(2), m.group(3)
    m = re.search(r"sdkVersion:'(\d+)'", text)
    if m:
        info["minSdk"] = int(m.group(1))
    m = re.search(r"application-label:'([^']*)'", text)
    if m:
        info["label"] = m.group(1)
    abis = re.findall(r"native-code: '([^']*)'", text)
    info["abis"] = abis[0].split("' '") if abis else []
    info["leanback"] = "leanback-launchable-activity" in text
    info["leanback_feature"] = "android.software.leanback" in text
    info["live_tv"] = "android.software.live_tv" in text
    return info


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load(name: str, default):
    p = os.path.join(DATA, name)
    if not os.path.exists(p):
        return default
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save(name: str, obj):
    os.makedirs(DATA, exist_ok=True)
    with open(os.path.join(DATA, name), "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)


def due(rec: dict) -> bool:
    if not rec or not rec.get("checked_at"):
        return True
    try:
        d = dt.datetime.strptime(rec["checked_at"][:10], "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
    except Exception:
        return True
    return (dt.datetime.now(dt.timezone.utc) - d).days >= RECHECK_DAYS


def check_one(full: str, meta: dict, token: str) -> tuple:
    """取最新 release 里的 APK，解析 manifest，返回 (kind, payload)。

    kind: ok（有事实）/ reject（确定不能装）/ skip（限流等临时问题，本轮不动结论）
    """
    rel, status = gh_quiet("/repos/%s/releases/latest" % full, token)
    if status == "transient":
        return "skip", {}
    if status == "missing":
        return "reject", {"why": "no-release", "at": today()}
    asset = pick_apk(rel)
    if not asset:
        return "reject", {"why": "no-apk-asset", "at": today()}
    fd, dst = tempfile.mkstemp(suffix=".apk", prefix="apkv-")
    os.close(fd)
    try:
        size = download(asset["browser_download_url"], token, dst)
        if size < MIN_APK_BYTES:
            return "reject", {"why": "apk-too-small: %d bytes" % size, "at": today()}
        info = badging(dst)
        if not info.get("pkg"):
            return "reject", {"why": "apk-no-package", "at": today()}
        digest = sha256(dst)
    except RateLimited:
        return "skip", {}
    except Exception as e:
        return "reject", {"why": "apk-error: " + str(e)[:90], "at": today()}
    finally:
        try:
            os.remove(dst)
        except OSError:
            pass
    tv = bool(info["leanback"] or info["leanback_feature"] or info["live_tv"])
    return "ok", {
        "pkg": info.get("pkg", ""),
        "code": info.get("code", ""),
        "ver": info.get("ver", ""),
        "minSdk": info.get("minSdk"),
        "abis": info.get("abis") or [],
        "label": info.get("label", ""),
        "size": size,
        "sha256": digest,
        "asset": asset.get("name") or "",
        "tag": rel.get("tag_name") or "",
        "tv": tv,
        "tv_proof": {
            "leanback_activity": info["leanback"],
            "leanback_feature": info["leanback_feature"],
            "live_tv": info["live_tv"],
        },
        "tag_published": (rel.get("published_at") or "")[:10],
        "checked_at": now_iso(),
    }


def main() -> int:
    global LIMIT
    ap = argparse.ArgumentParser()
    ap.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""))
    ap.add_argument("--budget", type=int, default=150)
    ap.add_argument("--max-seconds", type=int, default=1500)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--rate", type=float, default=4.0)
    ap.add_argument("--min-stars", type=int, default=0)
    args = ap.parse_args()
    if not args.token:
        print("need token", file=sys.stderr)
        return 2
    LIMIT = Limiter(args.rate)

    started = time.time()
    index = load("index.json", {"v": "", "n": 0, "r": {}})
    rows = index.get("r") or {}
    verify = load("verify.json", {"generated_at": "", "items": {}})
    vitems = verify.setdefault("items", {})
    rejects = load("rejects.json", {"items": {}})
    ritems = rejects.setdefault("items", {})

    android = [(k, v) for k, v in rows.items() if "android" in (v.get("p") or [])]
    if args.min_stars > 0:
        android = [(k, v) for k, v in android if (v.get("s") or 0) >= args.min_stars]

    fresh, stale = [], []
    for k, v in android:
        rec = vitems.get(k) or {}
        if not rec.get("checked_at"):
            fresh.append((k, v))
        elif due(rec):
            stale.append((k, v))
    fresh.sort(key=lambda kv: -(kv[1].get("s") or 0))
    stale.sort(key=lambda kv: (vitems[kv[0]].get("checked_at") or ""))
    work = (fresh + stale)[: args.budget]
    print("android 条目 %d，未核验 %d，过期 %d，本轮排队 %d，预算 %d，并发 %d，限速 %.1f/s"
          % (len(android), len(fresh), len(stale), len(work), args.budget, args.jobs, args.rate))

    results = []
    cursor = [0]
    state = {"done": 0, "ok": 0}

    def worker():
        while not STOP.is_set():
            if time.time() - started > args.max_seconds:
                STOP.set()
                return
            with LOCK:
                if cursor[0] >= len(work):
                    return
                full, meta = work[cursor[0]]
                cursor[0] += 1
            try:
                kind, payload = check_one(full, meta, args.token)
            except Exception as e:
                kind, payload = "skip", {}
                print("  !! %s %s" % (full, str(e)[:80]))
            with LOCK:
                results.append((full, kind, payload))
                state["done"] += 1
                if kind == "ok":
                    state["ok"] += 1
                if state["done"] % 25 == 0:
                    print("  ..%d/%d ok=%d 用时 %ds" % (state["done"], len(work), state["ok"],
                                                      int(time.time() - started)))
                    sys.stdout.flush()

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(max(1, args.jobs))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    ok = sum(1 for _, kind, _ in results if kind == "ok")
    skipped = sum(1 for _, kind, _ in results if kind == "skip")
    print("本轮结果：通过 %d，排除 %d，跳过 %d（共 %d）"
          % (ok, len(results) - ok - skipped, skipped, len(results)))

    # 安全阀：整体通过率过低多半是被限流或脚本出错，宁可这轮不写，也不要把条目成批踢掉
    if len(results) >= 50 and ok < len(results) * MIN_PASS_RATE:
        print("!! 通过率 %.1f%% 低于 %.0f%%，疑似被限流，本轮不写回数据"
              % (100.0 * ok / len(results), 100.0 * MIN_PASS_RATE))
        return 3

    for full, kind, rec in results:
        if kind == "skip":
            continue
        if kind == "reject":
            ritems[full] = rec
            vitems.pop(full, None)
            continue
        prev = vitems.get(full) or {}
        rec["sha256_changed"] = bool(prev.get("sha256") and prev["sha256"] != rec["sha256"])
        regressed = False
        try:
            if prev.get("code") and rec.get("code"):
                regressed = int(rec["code"]) < int(prev["code"])
        except Exception:
            regressed = False
        rec["version_regressed"] = regressed
        rec["first_checked_at"] = prev.get("first_checked_at") or rec["checked_at"]
        vitems[full] = rec
        ritems.pop(full, None)

    # 把核验事实写回 index.json（不删条目，只打标记：t 版本 / v 核验日 / pk 包名 / tv 电视 / sz 体积MB / x 排除）
    for full, rec in vitems.items():
        row = rows.get(full)
        if not isinstance(row, dict):
            continue
        row["t"] = rec.get("ver") or row.get("t") or ""
        row["v"] = rec["checked_at"][:10]
        row["pk"] = rec.get("pkg") or ""
        if rec.get("tv"):
            row["tv"] = True
        else:
            row.pop("tv", None)
        row["sz"] = round((rec.get("size") or 0) / 1048576, 1)
        row.pop("x", None)
    for full, rec in ritems.items():
        row = rows.get(full)
        if isinstance(row, dict):
            row["x"] = 1
            row["v"] = rec.get("at") or today()

    stamp = now_iso()
    index["v"] = stamp
    index["n"] = len(rows)
    index["verified"] = sum(1 for v in rows.values() if v.get("v"))
    index["excluded"] = sum(1 for v in rows.values() if v.get("x"))
    index["tv_verified"] = sum(1 for v in rows.values() if v.get("tv"))
    save("index.json", index)

    total = len(android) or 1
    verify["generated_at"] = stamp
    verify["verified_total"] = len(vitems)
    verify["schema"] = "pkg/code/ver/minSdk/abis/label/size/sha256/asset/tag/tv/tv_proof/checked_at"
    verify["gate"] = {
        "apk_min_bytes": MIN_APK_BYTES,
        "apk_max_bytes": MAX_APK_BYTES,
        "recheck_days": RECHECK_DAYS,
        "rules": [
            "release 里必须有 .apk 资产（跳过 debug/source 与超过 90MB 的包）",
            "必须 aapt 读出包名/versionCode/versionName/minSdk，读不到即排除",
            "sha256 + 体积 + ABI + 包名入库，sha256 变化记 sha256_changed",
            "versionCode 比上次小记 version_regressed（发布回退）",
            "TV 只认 LEANBACK_LAUNCHER / leanback feature / live_tv 证据",
            "限流/5xx 只跳过不排除，单轮通过率 <15% 整轮不写",
        ],
        "android_total": len(android),
        "verified": len(vitems),
        "excluded": len(ritems),
        "coverage_pct": round(100.0 * len(vitems) / total, 1),
        "jobs": args.jobs,
        "rate_per_sec": args.rate,
        "run_checked": ok,
        "run_skipped": skipped,
        "run_seconds": int(time.time() - started),
    }
    save("verify.json", verify)

    rejects["generated_at"] = stamp
    rejects["total"] = len(ritems)
    save("rejects.json", rejects)

    tv_items = [dict(full=k, **v) for k, v in vitems.items() if v.get("tv")]
    tv_items.sort(key=lambda x: (rows.get(x["full"], {}) or {}).get("s") or 0, reverse=True)
    save("tv.json", {
        "generated_at": stamp,
        "verified_tv": len(tv_items),
        "rule": "release 里的 APK 用 aapt 读 manifest，必须有 LEANBACK_LAUNCHER / leanback feature / live_tv 之一",
        "items": tv_items,
    })

    print("累计核验 %d / %d（%.1f%%），电视 %d，排除 %d，用时 %ds"
          % (len(vitems), len(android), 100.0 * len(vitems) / total,
             len(tv_items), len(ritems), int(time.time() - started)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
