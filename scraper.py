# Created by 青云 on 2026/10/20.
"""Pages Dashboard 健康检查：自动发现开启了 GitHub Pages 的仓库，检查定时任务、最近运行、60 天停用倒计时、页面可访问性，
再读各数据站线上的数据文件，找出「任务成功但数据悄悄坏了」的情况（来源长期失败、返回 0 条、关键字段大面积为空、数据日期过旧）。

在 GitHub Actions 里用 GITHUB_TOKEN 调 API（1000 次/小时）；本地没有 token 时只有 60 次/小时，一次完整检查约 80 次请求，超额会失败。
另外检查站点统计接口（site-analytics 用的 Supabase）是否可用；`python scraper.py keepalive` 只做这一项，失败时退出码为 1，给每日保活用。
只用标准库。
"""
import json, os, re, sys, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).parent
OUT = ROOT / "health.json"
OWNER = "climb0516"
CST = timezone(timedelta(hours=8))
INACTIVE_DAYS = 60          # 公开仓库 60 天无活动，定时任务会被 GitHub 停用
GAP_DAYS = 14               # 用最近几天的定时运行统计实际间隔
MIN_GAPS = 5                # 少于这么多个间隔就不用实际间隔判断
UA = "pages-dashboard-health"
TOKEN = os.environ.get("GITHUB_TOKEN", "")
# 站点统计的上报接口，和 site-analytics/track.js 用的是同一个地址和公开 key（本来就写在网页里，不是密钥）
ANALYTICS_URL = "https://maicvqkbksangtneiinn.supabase.co/rest/v1/rpc/track"
ANALYTICS_KEY = "sb_publishable_hC7TZyHP5UHoRTv2KPMAPA_Xlp9X4Ra"

# ── 数据检查（check_data）的设置 ──
FAIL_HOURS = 72             # 来源连续失败 / 沿用旧数据超过这么久才提示，偶尔抓不到不提示
ZERO_HOURS = 24             # 来源显示成功但一直是 0 条，超过这么久才提示
STALE_DAYS = 3              # 数据文件的更新时间超过这么多天没变
EMPTY_RATIO = 0.5           # 关键字段空值占比达到多少算「大面积为空」
LOOKBACK_DAYS = 14          # 数据里没写最后成功时间时，回看多少天的仓库提交历史
# 每站要读的数据文件；没列出的站读 data.json，没有这个文件就跳过
DATA_FILES = {
    "market-board": ["market.json", "fx.json", "oilgold.json"],
    "hz-weekend": ["data.json", "places.json"],
    "tech-news": [],        # 页面直接读 Supabase，仓库里的 data.json 早就不用了；日期见 check_tech_news()
}
STATUS_NAME = {"places.json": "地点推荐（高德）"}      # 整个文件只有一个来源状态时，用这个名字
# 0 条也正常的来源：增量抓取，或本来就可能暂时没有展览 / 活动 / 公告
ZERO_OK = {
    "market-board": {"股票 logo"},
    "hz-weekend": {"zjmuseum", "zjam", "caam", "zmnh", "showstart", "zjlib", "hzlib"},
    "exam-calendar": {"guokao", "cpa", "fakao", "kuaiji", "zhiye", "ruankao"},
    "game-deals": {"Epic 限免", "Steam 大促日历"},
}


def api(path):
    req = urllib.request.Request("https://api.github.com" + path, headers={
        "User-Agent": UA, "Accept": "application/vnd.github+json",
        **({"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}),
    })
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def raw(repo, branch, path):
    url = f"https://raw.githubusercontent.com/{OWNER}/{repo}/{branch}/{path}"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=15) as r:
        return r.read().decode("utf-8", "ignore")


def page_status(url):
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return 0


def check_analytics(tries=3, wait=5):
    """统计接口可用性：调一次 track()。site 为空的事件会被函数过滤掉，所以只查库、不写入，正常返回 0。

    请求会真实查询 events 表，同时起到保活作用（Supabase 免费项目 7 天没有数据库活动会被暂停，暂停后域名解析不到）。
    """
    body = json.dumps({"batch": [{"vid": "health-check", "site": "", "type": "pv"}]}).encode()
    status, ms, err = 0, None, ""
    for i in range(tries):
        if i:
            time.sleep(wait)
        t0 = time.monotonic()
        try:
            req = urllib.request.Request(ANALYTICS_URL, data=body, method="POST", headers={
                "User-Agent": UA, "Content-Type": "application/json", "apikey": ANALYTICS_KEY})
            with urllib.request.urlopen(req, timeout=20) as r:
                status, text = r.status, r.read().decode("utf-8", "ignore").strip()
            ms = round((time.monotonic() - t0) * 1000)
            err = "" if status == 200 and text == "0" else f"返回内容不对（{status}：{text[:60]}）"
        except urllib.error.HTTPError as e:
            status, err = e.code, f"接口返回 {e.code}"
        except Exception as e:
            status, err = 0, f"无法访问，Supabase 项目可能被暂停（{str(getattr(e, 'reason', e))[:80]}）"
        if not err:
            break
    return {
        "key": "analytics", "name": "统计接口", "url": f"https://{OWNER.lower()}.github.io/site-analytics/",
        "level": "error" if err else "ok", "status": status, "latency_ms": None if err else ms,
        "checked_at": datetime.now(CST).isoformat(timespec="seconds"),
        "issues": [{"level": "error", "text": f"统计接口：{err}"}] if err else [],
    }


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


# ── 数据检查：任务成功不等于数据没坏 ──
def fetch_json(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Cache-Control": "no-cache", **(headers or {})})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.loads(r.read())


def loose_time(v):
    """各站的时间写法不一（ISO、「2026-12-26 15:04」、只有日期、只有月份）；没写时区按北京时间，只有月份算到月底，认不出返回 None。"""
    v = str(v or "").strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}", v):
            y, m = int(v[:4]), int(v[5:])
            return datetime(y + m // 12, m % 12 + 1, 1, tzinfo=CST) - timedelta(days=1)
        t = datetime.fromisoformat(v.replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=CST)
    except ValueError:
        return None


def read_sources(doc, file):
    """把各站的来源状态统一成 {key: {name, ok, count, at}}；认不出的结构返回空，不参与判断。at 是来源自己写的更新时间。"""
    raw_src = next((doc[k] for k in ("sources", "status") if isinstance(doc.get(k), (list, dict))), None)
    if isinstance(raw_src, dict):
        rows = [("", raw_src)] if "ok" in raw_src else list(raw_src.items())
    else:
        rows = [("", x) for x in raw_src or []]
    # market-why 不在来源里写时间，但待处理事项里有「从什么时候开始连续失败」
    since = {a.get("id"): a.get("since") for a in doc.get("alerts") or [] if isinstance(a, dict)}
    out = {}
    for key, x in rows:
        if not isinstance(x, dict) or not isinstance(x.get("ok"), bool):
            continue
        name = x.get("name") or STATUS_NAME.get(file) or key or x.get("id") or "来源"
        count = x.get("count", len(x["items"]) if isinstance(x.get("items"), list) else None)
        single = raw_src is x                                # 整个文件一个状态：文件的更新时间就是它的更新时间
        at = loose_time(doc.get("updated") if single else x.get("updated"))
        if not at and isinstance(since.get(f"src:{x.get('id')}"), (int, float)):
            at = datetime.fromtimestamp(since[f"src:{x['id']}"], CST)
        out[f"{file}:{x.get('id') or key or name}"] = {
            "name": name, "ok": x["ok"] and not x.get("stale"), "at": at,
            "count": count if isinstance(count, int) and not isinstance(count, bool) else None,
            "next": loose_time((x.get("next") or {}).get("t")) if x.get("offseason") is True else None}   # 休赛期的下一场时间
    return out


def source_state(repo, key, x):
    """ok 正常 / zero 显示成功但 0 条 / fail 失败或沿用旧数据。"""
    if not x["ok"]:
        return "fail"
    if x["next"] and x["next"] > datetime.now(CST):          # 来源标明休赛期、下一场还没到：0 条是正常的；日期过了还是 0 条照样提示
        return "ok"
    return "zero" if x["count"] == 0 and key.split(":", 1)[1] not in ZERO_OK.get(repo, ()) else "ok"


def last_good_from_git(repo, branch, file, keys, now):
    """数据里没写最后成功时间时，回看数据文件的历史版本。返回 {key: (最后正常的时间, 是否只知道「至少这么久」)}。

    每站只在来源刚出问题时查一次，结果记在 health.json 里，之后不再查。
    """
    since = (now - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    commits = api(f"/repos/{OWNER}/{repo}/commits?path={file}&sha={branch}&since={since}&per_page=100")
    good, oldest, left = {}, {k: now for k in keys}, set(keys)
    # 从新到旧逐个版本看，不跳着抽查：有的来源时好时坏，跳过中间成功的那次会误报
    with ThreadPoolExecutor(max_workers=8) as ex:
        for i in range(0, len(commits), 8):
            if not left:
                break
            part = commits[i:i + 8]
            for c, text in zip(part, ex.map(lambda c: raw(repo, c["sha"], file), part)):
                t, old = parse_time(c["commit"]["committer"]["date"]), read_sources(json.loads(text), file)
                for k in list(left):
                    if k not in old or source_state(repo, k, old[k]) == "ok":
                        good[k] = (t, False)                 # 那时正常，或还没有这个来源
                        left.discard(k)
                    else:
                        oldest[k] = t
    return {**good, **{k: (oldest[k], True) for k in left}}


def blank(v):
    return v is None or v == "" or v == [] or v == {} or v in ("-", "—")


def check_fields(rows, fields, what):
    """最近几条里关键字段空值占比过高 → 提示文字。"""
    cells = [blank(r.get(f)) for r in rows for f in fields]
    ratio = sum(cells) / len(cells) if cells else 0
    if ratio < EMPTY_RATIO:
        return []
    return [f"{what}最近 {len(rows)} 期{'全是空的' if ratio == 1 else f'有 {ratio:.0%} 是空的'}"]


def too_old(value, days, what, now):
    """内容日期（不是抓取时间）超过预期周期 → 提示文字；没有日期不提示。"""
    t = loose_time(value)
    return [f"{what}停在 {str(value)[:10]}，超过 {days} 天"] if t and (now - t).total_seconds() / 86400 > days else []


def top(values):
    return max((str(v) for v in values if v), default=None)


# 各站内容规则：抓取时间是新的、来源也显示成功，但内容本身空了或旧了。天数按各自发布周期放宽，长假也不会误报
def rule_earnings(d, now, get):
    today = now.astimezone(CST).strftime("%Y-%m-%d")
    end = (now.astimezone(CST) + timedelta(days=14)).strftime("%Y-%m-%d")
    return [] if any(today <= x["date"] <= end for x in d["earnings"]) else ["未来 14 天一家财报都没有"]


def rule_health(d, now, get):
    return (check_fields(d["flus"][:3], ("a_pct", "b_pct", "h1n1_pct", "h3n2_pct"), "流感分型占比（甲型 / 乙型 / H1N1 / H3N2）")
            + too_old(d["weeks"][0]["period"][1], 21, "呼吸道周报", now) + too_old(d["flus"][0]["until"], 21, "流感周报", now))


def rule_exam(d, now, get):
    today = now.astimezone(CST).strftime("%Y-%m-%d")
    done = [x["short"] for x in get("exams.json")["exams"]
            if not any((e.get("end") or e["start"]) >= today for s in x["sessions"] for e in s["events"])]
    return [f"{len(done)} 项考试没有后续日程（{'、'.join(done[:3])}{'等' if len(done) > 3 else ''}），需要人工更新"] if len(done) >= 3 else []


def rule_home(d, now, get):
    return (too_old(d["summary"]["month"], 60, "70 城房价", now)
            + too_old(top(get("hz_market.json")["months"]), 75, "杭州二手房成交", now))   # 从当月 1 号算起，月报次月初才发，正常最多 66 天左右


CONTENT_RULES = {
    "earnings-calendar": rule_earnings,
    "health-weekly": rule_health,
    "exam-calendar": rule_exam,
    "home-prices": rule_home,
    "food-prices": lambda d, now, get: too_old(top(x.get("date") for x in d["xinfadi"].values()), 7, "新发地菜价", now),
    "market-why": lambda d, now, get: too_old(get("analysis.json")["date"], 12, "A 股看盘", now),
    "nasdaq-dca": lambda d, now, get: (too_old(top(x.get("nav_date") for x in d["funds"]), 12, "基金净值", now)
                                       + too_old(d.get("direct_updated_at"), 14, "直销限额", now)),
    "savings-rates": lambda d, now, get: too_old(top(x.get("date") for x in d["lpr"]), 45, "LPR", now)
                                         + too_old(get("others.json").get("updated"), 90, "中小银行利率（人工维护）", now),
    # 今日看点由页面从红果榜单现算；旧的人工推荐 picks.json 页面已不读取，不检查
    "short-drama": lambda d, now, get: (too_old(d["hongguo"]["date"], 3, "红果榜单（今日看点）", now)
                                        + too_old(d["douyin"]["date"], 3, "抖音日榜", now)),
}


def check_tech_news(now):
    """科技动态的数据在 Supabase：地址和公开只读 key 直接从大屏页面里取，不重复写一份。"""
    page = (ROOT / "index.html").read_text("utf-8")
    url, key = (re.search(rf"const {n} = '([^']+)'", page).group(1) for n in ("SUPABASE_URL", "SUPABASE_KEY"))
    rows = fetch_json(f"{url}/rest/v1/news_items?select=date&order=date.desc&limit=1", {"apikey": key, "Authorization": f"Bearer {key}"})
    return too_old(rows[0]["date"], STALE_DAYS, "最新一条新闻", now) if rows else ["新闻库里 0 条"]


def group_sources(rows, verb):
    """同类问题合并成一句：「5 个来源失败，最久 37 天没更新（Liquipedia 英雄联盟、Liquipedia 王者荣耀 等）」。"""
    if not rows:
        return []
    rows.sort(key=lambda r: -r[1])
    name, days, floor = rows[0]
    span = f"{days:.0f} 天{'以上' if floor else ''}"
    if len(rows) == 1:
        return [f"「{name}」{verb}已 {span}"]
    return [f"{len(rows)} 个来源{verb}，最久 {span}（{'、'.join(r[0] for r in rows[:3])}{' 等' if len(rows) > 3 else ''}）"]


def check_data(repo, branch, page, prev, now):
    """读线上数据文件，返回 (写进 health.json 的摘要, 提示文字列表)。没有数据文件、没有这类字段的站返回 (None, [])。"""
    docs, texts, good, fail, zero, total = {}, [], {}, [], [], 0

    def get(file):
        if file not in docs:
            docs[file] = fetch_json(page + file)
        return docs[file]

    if repo == "tech-news":
        texts += check_tech_news(now)
    for file in DATA_FILES.get(repo, ["data.json"]):
        try:
            doc = get(file)
        except urllib.error.HTTPError as e:
            if e.code == 404 and repo not in DATA_FILES:     # 没有 data.json：静态站
                continue
            raise
        if not isinstance(doc, dict):
            continue
        updated = loose_time(doc.get("updated") or doc.get("updated_at"))
        srcs = read_sources(doc, file)
        total += len(srcs)
        bad = {k: source_state(repo, k, x) for k, x in srcs.items()}
        bad = {k: v for k, v in bad.items() if v != "ok"}
        # 最后正常的时间：来源自己写的 > 上次检查记下的 > 仓库历史
        last = {k: (srcs[k]["at"], False) for k, v in bad.items() if v == "fail" and srcs[k]["at"]}
        for k in bad:
            if k not in last and k in prev:
                last[k] = (parse_time(prev[k].rstrip("+")), prev[k].endswith("+"))
        ask = [k for k in bad if k not in last]
        if ask:
            last.update(last_good_from_git(repo, branch, file, ask, now))
        for k, x in srcs.items():
            t, floor = last.get(k) or (updated or now, False)
            good[k] = t.astimezone(CST).isoformat(timespec="seconds") + ("+" if floor else "")
            age = (now - t).total_seconds() / 3600
            if bad.get(k) == "fail" and age > FAIL_HOURS:
                fail.append((x["name"], age / 24, floor))
            elif bad.get(k) == "zero" and age > ZERO_HOURS:
                zero.append((x["name"], age / 24, floor))
        if not any(k in bad for k in srcs if len(srcs) == 1):   # 只有一个来源且已失败时，不再重复提示日期旧
            texts += too_old(updated.isoformat() if updated else None, STALE_DAYS, f"{file} 的数据", now)
    texts = group_sources(fail, "抓取失败、沿用旧数据") + group_sources(zero, "返回 0 条") + texts
    if repo in CONTENT_RULES:
        try:
            texts += CONTENT_RULES[repo](get("data.json"), now, get)
        except (KeyError, IndexError, TypeError, AttributeError) as e:   # 站点改了结构：只记日志，不误报
            print(f"{repo}：内容规则读不懂现在的数据结构，已跳过（{type(e).__name__}: {e}）")
    if not docs and repo != "tech-news":
        return None, []
    return {"files": sorted(docs), "sources": total, "bad": len(fail) + len(zero), "last_good": good}, texts


DOW = {n: i for i, n in enumerate(("sun", "mon", "tue", "wed", "thu", "fri", "sat"))}
MON = {n: i + 1 for i, n in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}


def cron_field(text, lo, hi, names=None):
    """cron 的一个字段 → 允许的数值集合，支持 * , - / 和英文缩写；写法不认识时抛 ValueError。"""
    out = set()
    for part in text.lower().split(","):
        rng, _, step = part.partition("/")
        if rng in ("*", "?"):
            a, b = lo, hi
        else:
            x, _, y = rng.partition("-")
            a = (names or {}).get(x) if x in (names or {}) else int(x)
            b = ((names or {}).get(y) if y in (names or {}) else int(y)) if y else (hi if step else a)
        out.update(range(a, b + 1, int(step or 1)))
    return out


class Schedule:
    """一个 workflow 的全部 cron（UTC）。只精确到小时；完全没有安排的日子（如只在工作日跑的周末）不计入时长。"""

    def __init__(self, crons):
        self.rules = []
        for c in crons:
            _, hour, dom, mon, dow = c.split()
            self.rules.append((cron_field(hour, 0, 23), cron_field(dom, 1, 31), cron_field(mon, 1, 12, MON),
                               {d % 7 for d in cron_field(dow, 0, 7, DOW)}, dom[0] not in "*?", dow[0] not in "*?"))

    def hours(self, day, rules=None):
        """这一天（UTC）有哪些小时会触发。"""
        out, wd = set(), (day.weekday() + 1) % 7
        for hour, dom, mon, dow, dom_set, dow_set in rules or self.rules:
            in_dom, in_dow = day.day in dom, wd in dow
            # 标准 cron：日和星期都有限定时，满足任意一个就触发
            if day.month in mon and ((in_dom or in_dow) if dom_set and dow_set else (in_dom and in_dow)):
                out |= hour
        return out

    def elapsed(self, start, end):
        """start → end 的小时数，跳过没有安排的日子。"""
        total, t = 0.0, start
        while t < end:
            nxt = min(end, datetime(t.year, t.month, t.day, tzinfo=timezone.utc) + timedelta(days=1))
            if self.hours(t):
                total += (nxt - t).total_seconds() / 3600
            t = nxt
        return total

    def interval(self, now):
        """最密的一条 cron 平均几小时一次，给页面显示用。"""
        days = [now - timedelta(days=i) for i in range(366)]
        per = []
        for rule in self.rules:
            counts = [n for n in (len(self.hours(d, [rule])) for d in days) if n]
            if counts:
                per.append(24 / max(counts))
        return round(min(per), 1) if per else None

    def longest_gap(self, now):
        """按计划相邻两次触发最多隔几小时（跳过没有安排的日子）。"""
        slots, base = [], 0
        for i in range(400, 0, -1):
            hs = self.hours(now - timedelta(days=i))
            if hs:
                slots += [base + h for h in sorted(hs)]
                base += 24
        return max((b - a for a, b in zip(slots, slots[1:])), default=24)


def percentile(values, q):
    v = sorted(values)
    k = (len(v) - 1) * q
    i = int(k)
    return v[i] + (v[min(i + 1, len(v) - 1)] - v[i]) * (k - i)


def overdue_limit(planned, gaps):
    """多少小时没跑才算异常。GitHub 免费定时任务经常被延迟、丢弃（写每小时一次，实际一天只跑几次），
    所以取「计划间隔 × 2 + 1」和「最近实际间隔的 90 分位 × 2」中较大的；一天跑多次的任务最多放宽到 24 小时。"""
    base = planned * 2 + 1
    if len(gaps) < MIN_GAPS:                  # 样本太少，看不出实际节奏
        return max(base, 24)
    limit = max(base, percentile(gaps, 0.9) * 2)
    return round(min(limit, 24) if base <= 24 else limit)


def check_repo(r, prev=None):
    name, branch = r["name"], r["default_branch"]
    page = (f"https://{OWNER.lower()}.github.io/" if name.lower() == f"{OWNER.lower()}.github.io"
            else f"https://{OWNER.lower()}.github.io/{name}/")
    pushed = parse_time(r["pushed_at"])
    now = datetime.now(timezone.utc)
    idle_days = (now - pushed).total_seconds() / 86400
    item = {
        "name": name, "page": page, "repo_url": r["html_url"], "description": r.get("description") or "",
        "pushed_at": r["pushed_at"], "idle_days": round(idle_days, 1),
        "days_left": round(INACTIVE_DAYS - idle_days, 1),
        "page_status": page_status(page), "workflows": [], "issues": [],
    }

    wfs = [w for w in api(f"/repos/{OWNER}/{name}/actions/workflows")["workflows"]
           if not w["path"].startswith("dynamic/")]          # 排除 GitHub 自动的 pages-build-deployment
    for w in wfs:
        wf = {"name": w["name"], "path": w["path"], "state": w["state"], "url": w["html_url"],
              "cron": None, "interval_h": None, "actual_h": None, "limit_h": None, "last_run": None, "last_success_at": None, "last_scheduled_at": None}
        sched = None
        try:
            crons = re.findall(r"^\s*-\s*cron:\s*['\"]([^'\"]+)['\"]", raw(name, branch, w["path"]), re.M)
            if crons:
                wf["cron"] = "; ".join(crons)
                sched = Schedule(crons)
                wf["interval_h"] = sched.interval(now)
        except Exception as e:
            print(f"{name} {w['path']}：读取 cron 失败 {e}")
        runs = api(f"/repos/{OWNER}/{name}/actions/workflows/{w['id']}/runs?per_page=15")["workflow_runs"]
        if runs:
            x = runs[0]
            wf["last_run"] = {"status": x["status"], "conclusion": x["conclusion"], "event": x["event"],
                              "created_at": x["created_at"], "url": x["html_url"]}
            wf["last_success_at"] = next((y["created_at"] for y in runs if y["conclusion"] == "success"), None)
            wf["last_scheduled_at"] = next((y["created_at"] for y in runs if y["event"] == "schedule"), None)
        if sched and w["state"] == "active":
            since = (now - timedelta(days=GAP_DAYS)).strftime("%Y-%m-%d")
            hist = api(f"/repos/{OWNER}/{name}/actions/workflows/{w['id']}/runs?event=schedule&created=%3E%3D{since}&per_page=100")
            times = sorted(parse_time(x["created_at"]) for x in hist["workflow_runs"])
            gaps = [sched.elapsed(a, b) for a, b in zip(times, times[1:])]
            wf["actual_h"] = round(percentile(gaps, 0.5), 1) if gaps else None
            wf["limit_h"] = overdue_limit(sched.longest_gap(now), gaps)
            # 以最近一次任何运行（定时 / 手动 / push）为基准：刚上线或刚修好的站还没轮到定时，不算异常；从没跑过的从创建时算
            last = max(t for t in (parse_time(wf["last_scheduled_at"]),
                                   parse_time(runs[0]["created_at"] if runs else w["created_at"])) if t)
            wf["overdue"] = sched.elapsed(last, now) > wf["limit_h"]
        item["workflows"].append(wf)

    # ── 判定问题 ──
    issues = item["issues"]
    if item["page_status"] != 200:
        issues.append(("error", f"页面返回 {item['page_status'] or '无法访问'}"))
    for wf in item["workflows"]:
        if wf["state"] != "active":
            reason = "60 天无活动被 GitHub 停用" if wf["state"] == "disabled_inactivity" else f"已停用（{wf['state']}）"
            issues.append(("error", f"{wf['name']}：{reason}"))
            continue
        lr = wf["last_run"]
        if lr and lr["status"] == "completed" and lr["conclusion"] not in ("success", "skipped"):
            issues.append(("error", f"{wf['name']}：最近一次运行失败（{lr['conclusion']}）"))
        if wf.pop("overdue", False):
            usual = f"（平时约 {wf['actual_h']:g} 小时一次）" if wf["actual_h"] else ""
            issues.append(("warn", f"{wf['name']}：超过 {wf['limit_h']:g} 小时没有运行{usual}"))
    if item["workflows"] and any(w["cron"] for w in item["workflows"]):
        if item["days_left"] < 14:
            issues.append(("warn" if item["days_left"] > 0 else "error",
                           f"仓库 {idle_days:.0f} 天无提交，定时任务 {max(0, item['days_left']):.0f} 天后会被停用"))
    try:
        item["data"], texts = check_data(name, branch, page, ((prev or {}).get("data") or {}).get("last_good", {}), now)
        issues += [("warn", "数据：" + t) for t in texts]
    except Exception as e:                    # 网络抖动等读不到时不当成数据坏了，保留上次记下的状态
        print(f"{name}：数据检查没做成 {type(e).__name__}: {e}")
        item["data"] = (prev or {}).get("data")
    item["level"] = "error" if any(l == "error" for l, _ in issues) else "warn" if issues else "ok"
    item["issues"] = [{"level": l, "text": t} for l, t in issues]
    return item


def main():
    repos = api(f"/users/{OWNER}/repos?per_page=100&type=owner")
    pages = [r for r in repos if r["has_pages"] and not r["archived"]]
    # 自己（pages-dashboard）还没开启 Pages 时也要检查
    if not any(r["name"] == "pages-dashboard" for r in pages):
        pages += [r for r in repos if r["name"] == "pages-dashboard"]
    try:
        prev = {x["name"]: x for x in json.loads(OUT.read_text("utf-8"))["repos"]}   # 上次结果，里面记着各来源最后正常的时间
    except (OSError, ValueError, KeyError):
        prev = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        results = list(ex.map(lambda r: _safe(check_repo, r, prev.get(r["name"])), pages))
    results.sort(key=lambda x: ({"error": 0, "warn": 1, "ok": 2}.get(x["level"], 3), x["pushed_at"] and -parse_time(x["pushed_at"]).timestamp()))
    analytics = check_analytics()
    data = {
        "updated": datetime.now(CST).isoformat(timespec="seconds"),   # 每次都变 = 心跳
        "owner": OWNER,
        "authenticated": bool(TOKEN),
        "services": [analytics],
        "repos": results,
    }
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
    print(f"{analytics['level']:5} {analytics['name']} status={analytics['status']} {analytics['latency_ms']}ms", [i["text"] for i in analytics["issues"]])
    for x in results:
        print(f"{x['level']:5} {x['name']:20} wf={len(x['workflows'])} page={x['page_status']} left={x['days_left']}d", [i["text"] for i in x["issues"]])


def _safe(fn, r, prev):
    try:
        return fn(r, prev)
    except Exception as e:
        return {"name": r["name"], "page": f"https://{OWNER.lower()}.github.io/{r['name']}/", "repo_url": r["html_url"],
                "description": r.get("description") or "", "pushed_at": r["pushed_at"], "idle_days": None, "days_left": None,
                "page_status": None, "workflows": [], "data": (prev or {}).get("data"), "level": "warn",
                "issues": [{"level": "warn", "text": f"健康检查失败：{str(e)[:100]}"}]}


if __name__ == "__main__":
    if sys.argv[1:] == ["keepalive"]:
        res = check_analytics(tries=5, wait=20)
        print(json.dumps(res, ensure_ascii=False))
        sys.exit(0 if res["level"] == "ok" else 1)
    main()
