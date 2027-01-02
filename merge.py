#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Auto-merge TVBox config for YiMing918/ym-tvbox.

Fetches several public TVBox configs, probes every CMS (type 0/1) endpoint,
drops the dead ones, smart-dedupes the jar (type 3) sources, binds every
jar source to its origin config's spider, and writes peter_tvbox_pro.json.
The same governed structure is mirrored to tvbox-all.json (总和版) in
the same run, so the aggregate file is regenerated daily alongside the
main product instead of being a hand-built snapshot.

Product governance (wave2):
- lives: entries pointing at loopback / private / link-local addresses,
  localhost-style or placeholder hosts (example.* etc.) and non-http(s)
  URLs are dropped before merging; the survivors get a light liveness
  probe (HEAD, small GET fallback, 4s timeout, low concurrency). Only
  twice-confirmed 404/410 or twice-confirmed DNS failures count as dead;
  timeouts, resets, 403/5xx and other ambiguous results are kept and
  logged as uncertain (sandbox/runner network jitter must not empty the
  product), and probing never reduces lives to zero. Set
  MERGE_SKIP_LIVES_PROBE=1 to skip the probe entirely.
- parses: type is normalised to int (numeric strings converted,
  unrecognised/missing values fall back to the existing default 0),
  playerType is normalised to int when present (unconvertible values are
  dropped, never invented), and ext.flag / flag entries are stripped of
  literal escape residue such as backslash-n and real control characters.

Product governance (wave3, external-review fixes):
- sources: a fetched document only counts as a source when it is a
  JSON object with a list-valued "sites"; anything else (maintenance
  payloads, multi-config indexes, arrays) falls through to the next
  mirror instead of silently counting as a (useless) source. Site
  entries that are not objects are skipped, and site types are
  normalised to int (string "3" used to crash the merge comparison).
- relative references: the URL that actually served each config is
  kept, and relative api / jar / spider / file-like ext values are
  resolved against it. A merged config is served from THIS repo, so
  leaving "./api/drpy2.min.js" relative would point at files that do
  not exist here. ext values that are plain parameters (not paths)
  are left untouched.
- dedupe: jar-source identity is (api, type, effective jar, full ext
  digest) — two sites sharing one engine file but carrying different
  rule files are different sites and both survive; the old signature
  was api-only (plus a truncated ext host for a few template apis),
  which silently dropped such sites.
- CMS probing is tri-state like lives: a JSON/XML body must carry the
  expected structure to count as alive; 404/410 or DNS failure must be
  confirmed by a second slow pass to count as dead; everything else
  (403/429/5xx, timeouts, odd bodies) is "uncertain" and the endpoint
  is KEPT — the runner's network is not the user's network.
- SSRF address guard (2026-12-17 audit): sites of every type
  (type 0/1 CMS included) with a loopback / private / link-local /
  placeholder api or jar are dropped before probing, and the
  shared urlopen() refuses such initial URLs and re-checks every
  redirect target, so upstream data cannot aim the runner at
  127.0.0.1 or the cloud metadata address directly or via a 302.
  A public URL redirecting to a blocked target counts as a dead
  candidate; a blocked initial dependency URL (the app-local
  127.0.0.1:9978 ext service) is simply not probed and stays
  "uncertain". DNS-rebinding hostnames are not resolved/pinned.
- dependency check: file dependencies of the final site list (jar,
  .js/.json/.txt api and ext files) are probed with the same
  two-strike rule; a site whose required file is confirmed dead is
  dropped and logged instead of shipping as a broken entry.
  MERGE_SKIP_DEP_PROBE=1 skips this probe.
- regression fuse: when the previous output is present (the Actions
  checkout provides it) and the new merge would shrink the site count
  below 80% of it, the run aborts and keeps the previous file.
- categories liveness (2026-12-02): the hand-picked subscriptions in
  tvbox-categories.json are probed on every run with the same
  tri-state two-strike rules; an entry is removed only after failing
  two consecutive runs, with counters kept in categories-health.json.
  MERGE_SKIP_CATEGORIES_PROBE=1 skips this probe.

Pure standard library. Run: python3 merge.py
Exit code is non-zero (and the output file is left untouched) if the
merged result looks broken, so a bad day upstream never replaces a
good config with garbage.
"""

import hashlib
import ipaddress
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

# TLS policy (round-2 review M1, tightened 2026-11-19 audit 中4):
# certificates are VERIFIED and a verification failure is NOT
# silently retried without verification any more (the old code
# retried once with CERT_NONE and only logged [tls-unverified]).
# A cert failure is now treated as a plain fetch/probe failure: a
# source fetch falls through to its mirror / the source-count fuse,
# and probes classify it "uncertain" (kept), so a broken-cert host
# degrades through the existing fuses instead of being trusted
# blindly. Affected hosts are collected and logged as [tls-failed].
# Pre-change check (2026-11-19): the https sources (all via
# raw.githubusercontent.com) and a sample of seed CMS hosts all pass
# verification from the sandbox; no sampled host needed the old
# unverified path.
CTX = ssl.create_default_context()
TLS_FAILED_HOSTS = set()


def _is_ssl_error(e):
    seen, stack = set(), [e]
    while stack:
        x = stack.pop()
        if id(x) in seen:
            continue
        seen.add(id(x))
        if isinstance(x, ssl.SSLError):
            return True
        stack.append(getattr(x, "reason", None))
        if isinstance(x, OSError) and x.args:
            stack.extend(a for a in x.args if isinstance(a, BaseException))
    return "CERTIFICATE" in str(e) or "SSL" in str(type(e).__name__)


class _BlockedURL(urllib.error.URLError):
    """Refused before connecting: the URL (or a redirect target)
    points at a loopback / private / link-local / placeholder host,
    or is not http(s) at all (2026-12-17 audit: type 0/1 CMS apis
    were probed with no address check, and every probe followed
    302s into the intranet unchecked — an upstream could aim the
    runner at 127.0.0.1 or the cloud metadata address).

    `redirect` distinguishes the two cases for callers: a public
    URL that REDIRECTS to a blocked target is a dead candidate,
    while a blocked INITIAL dependency URL stays "uncertain" —
    some shipped sites carry an ext file on the app's own local
    file service (127.0.0.1:9978), which must not be probed from
    the runner but also must not get the site dropped.
    Note the residual: a public hostname whose DNS answer is a
    private address (rebinding) is not resolved-and-pinned here;
    literal addresses and redirect targets are what is checked."""

    def __init__(self, reason, redirect=False):
        super().__init__(reason)
        self.redirect = redirect


def _url_block_reason(url):
    """lives_drop_reason categories that must never be fetched:
    anything not plainly a public http(s) URL. Resolved at call
    time (lives_drop_reason is defined further down)."""
    # invalid_url / loopback_private / placeholder, or None
    return lives_drop_reason(url)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-check every redirect target with the same address
    governance as the initial URL before following it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urljoin(req.full_url, newurl)
        reason = _url_block_reason(target)
        if reason:
            raise _BlockedURL(
                f"redirect to blocked address ({reason}): "
                f"{_log_url(target, 60)}", redirect=True)
        return super().redirect_request(req, fp, code, msg, headers,
                                        target)


def urlopen(req, timeout):
    """urlopen with verified TLS only, plus SSRF address guard:
    the initial URL and every redirect target must pass
    _url_block_reason, so no caller (fetch, CMS/dep/categories/
    lives/parses probes) can be aimed at loopback/private/
    link-local/placeholder hosts by upstream data. A certificate
    failure is recorded as [tls-failed] and re-raised — callers
    treat it as a fetch failure / uncertain probe, never as
    unverified success."""
    url = req.full_url if isinstance(req, urllib.request.Request) \
        else str(req)
    reason = _url_block_reason(url)
    if reason:
        raise _BlockedURL(
            f"blocked address ({reason}): {_log_url(url, 60)}")
    opener = urllib.request.build_opener(
        _SafeRedirectHandler(),
        urllib.request.HTTPSHandler(context=CTX))
    try:
        return opener.open(req, timeout=timeout)
    except Exception as e:
        if _is_ssl_error(e):
            host = ""
            try:
                host = urlsplit(req.full_url).hostname or ""
            except Exception:
                pass
            if host and host not in TLS_FAILED_HOSTS:
                TLS_FAILED_HOSTS.add(host)
                print(f"[tls-failed] {host}: certificate failed "
                      f"verification; treating as failure ({e})")
        raise


def _dns_is_dead(reason):
    """DNS verdict shared by all probes (round-2 NEW-2: this logic was
    copy-pasted in three places). A TEMPORARY resolution failure
    (EAI_AGAIN — the resolver itself hiccuped) is NOT death evidence:
    it used to count as a dead candidate and two strikes landed within
    minutes of each other in the same run, so a resolver wobble could
    kill a healthy endpoint. Only permanent NXDOMAIN-style answers
    count as dead candidates."""
    if "Temporary failure" in reason or "EAI_AGAIN" in reason:
        return False
    return ("Name or service not known" in reason
            or "getaddrinfo" in reason
            or "NameResolution" in reason
            or "No address associated" in reason
            or "nodename nor servname" in reason)


UA = {"User-Agent": "okhttp/3.15"}
OUTPUT = "peter_tvbox_pro.json"
ALL_OUTPUT = "tvbox-all.json"
CAP = 300  # 2027-01-01 全网深挖后 220→300（同类精简版 300 站稳妥线内）；超限按质量序削，见 trim_to_cap
MIN_SITES = 120


def _log_url(url, limit=80):
    """URL safe for log lines (audit low-7): userinfo (any embedded
    username/password) is stripped, leaving scheme/host/port/path.
    Used ONLY for logging — the product data itself is never altered
    by this helper."""
    s = str(url)
    try:
        p = urlsplit(s)
        if p.hostname:
            try:
                port = p.port
            except ValueError:
                port = None
            netloc = p.hostname + ((f":{port}") if port else "")
            s = urlunsplit((p.scheme, netloc, p.path, p.query, ""))
    except Exception as e:
        # 不再裸吞：清洗失败至少留一行日志（不打印原串，它可能带 userinfo）
        print(f"[log-url] sanitize failed ({e}); falling back to raw prefix")
    return s[:limit]


def idn(url):
    from urllib.parse import urlsplit, urlunsplit
    p = urlsplit(url)
    if not p.hostname:
        return url  # 没有主机名的串（空串/相对路径等）原样返回，别在 hostname 上崩
    host = p.hostname.encode("idna").decode()
    netloc = host + ((":" + str(p.port)) if p.port else "")
    return urlunsplit((p.scheme, netloc, p.path, p.query, p.fragment))


FETCH_CAP = 32 * 1024 * 1024  # a config is a few MB at most; a runaway
                                # or hostile body must not eat the runner


def fetch(url, timeout=25):
    """Fetch a source config: size-capped (round-2 M14 — the old read()
    had no limit) and retried once on transient failures, because the
    single-URL sources (fm, org) used to lose a whole day to one blip
    (multi-URL sources fell through to their mirror instead)."""
    last = None
    for attempt in (1, 2):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urlopen(req, timeout=timeout) as r:
                clen = r.headers.get("Content-Length")
                try:
                    clen_n = int(clen) if clen else 0
                except (TypeError, ValueError):
                    # Non-numeric Content-Length (audit low-2): ignore
                    # the header instead of discarding the whole source;
                    # the streaming cap below still bounds the body.
                    clen_n = 0
                if clen_n > FETCH_CAP:
                    raise ValueError(f"source too large: {clen} bytes")
                chunks, total = [], 0
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > FETCH_CAP:
                        raise ValueError("source exceeds 32MB cap")
                    chunks.append(chunk)
                return b"".join(chunks)
        except Exception as e:
            last = e
            transient = not isinstance(e, _BlockedURL) and (
                (isinstance(e, urllib.error.HTTPError)
                 and e.code >= 500)
                or isinstance(e, (urllib.error.URLError, TimeoutError,
                                  ConnectionError)))
            if attempt == 1 and transient:
                print(f"[fetch] transient failure for {_log_url(url, 60)}... "
                      f"({e}); retrying once")
                time.sleep(3)
                continue
            raise
    raise last


def load_cfg(raw_bytes):
    raw = raw_bytes.decode("utf-8", "ignore")
    try:
        return json.loads(raw)
    except Exception:
        lines = []
        for ln in raw.splitlines():
            stripped = ln.strip()
            # Guard (audit low-3): strip only a whole-line // comment
            # that contains no quote characters. A quoted line may be
            # string content that merely starts with //, and dropping
            # it would silently corrupt the config.
            if stripped.startswith("//") and '"' not in ln and "'" not in ln:
                continue
            lines.append(ln)
        return json.loads("\n".join(lines), strict=False)


LC = "https://raw.githubusercontent.com/Lightconer/tvbox-ysc-config/main/output/"
# priority order: earlier sources win dedupe conflicts
SOURCES = [
    ("fm",  [LC + quote("feimao.json")]),
    ("my",  [idn("https://我不是.摸鱼儿.top")]),  # 2026-11-24：http 改 https，内容逐字节相同（34922 字节，104 站）
    ("wex", [LC + quote("wangerxiao.json"), idn("http://tvbox.王二小放牛娃.top")]),  # 2026-11-24：https 镜像放前面（95 站与原站完全相同），http 只当后备（该域名不支持 https）
    # 2027-01-01：饭太硬整仓是总和版真空白（49 站与成品 0 重叠，
    # 成人站 0 当日实测），以 58285474 解包镜像为主、qist 原址为备
    # （饭太硬直连是加密壳，服务器解不了）；优先级排在 k4/org 前，
    # 同站冲突时饭太硬版胜出。og（欧歌）同日删除：12 站全是公告/
    # 配置中心/推送/市场，影视站 0 个，留着只占 CAP 位置。
    ("fty", ["https://raw.githubusercontent.com/58285474/tvbox/main/output/fantaiying.json",
             "https://qist.wyfc.qzz.io/fty.json"]),
    ("k4",  [LC + "4k.json"]),
    ("org", ["https://raw.githubusercontent.com/TVboxorg/TVbox/main/dist/official.json"]),
]

# 质量序 trim（2027-01-01，CAP 220→300 同步）：旧法按来源尾部
# 任意削（org→og→k4 整段削空），扩容后会把 org/k4 里的真影视站
# 和公告站一刀切。改按单站质量分削：非影视类（听书/儿歌/公告/
# 推送/壁纸等）最先削，CMS 采集站与种子/主力品牌站最后削；
# 同分时靠后的先削（靠前 = 高优先级来源先到）。纯函数可测。
NON_FILM_KEYS = ("听书", "儿歌", "戏曲", "相声", "公告", "推送",
                 "壁纸", "文件浏览", "配置中心", "网盘市场", "急救",
                 "QQ频道", "使用说明", "教程")
_SOURCE_RANK = {"seed": 60, "fm": 50, "my": 48, "wex": 46,
                "fty": 44, "k4": 30, "org": 20}


def site_quality(tag, site):
    """Trim 质量分（越高越保留）。纯函数。"""
    score = _SOURCE_RANK.get(tag, 10)
    t = site.get("type", 0) if isinstance(site, dict) else 0
    api = str(site.get("api", "")) if isinstance(site, dict) else ""
    if t in (0, 1):
        score += 30  # CMS 采集站：探活过、分类/搜索齐全
    elif api.startswith("csp_"):
        score += 15  # jar 爬虫站
    else:
        score += 10  # JS/py 规则站
    if isinstance(site, dict) and site.get("searchable"):
        score += 5
    name = str(site.get("name", "")) if isinstance(site, dict) else ""
    if any(k in name for k in NON_FILM_KEYS):
        score -= 100  # 非影视站：超限时最先削
    return score


def trim_to_cap(out_sites, report, cap=None):
    """超 CAP 时按质量序削到 cap，返回 (kept, dropped)。
    dropped 为 [(tag, name)]，report 同步扣减。纯函数。"""
    cap = CAP if cap is None else cap
    if len(out_sites) <= cap:
        return out_sites, []
    # 削的顺序：质量分升序，同分靠后先削
    order = sorted(range(len(out_sites)),
                   key=lambda i: (site_quality(*out_sites[i]), -i))
    drop_idx = set(order[:len(out_sites) - cap])
    kept, dropped = [], []
    for i, (tag, site) in enumerate(out_sites):
        if i in drop_idx:
            dropped.append((tag, str(site.get("name", ""))))
            if tag in report:
                report[tag] -= 1
        else:
            kept.append((tag, site))
    return kept, dropped

# Peter's own live-verified CMS seed list (always probed, kept first when alive)
SEED_SITES = [
    ("bfzy", "暴风资源", "https://bfzyapi.com/api.php/provide/vod/"),
    # 2026-12-02 audit: the owner's main anime line was missing from
    # the product entirely (live-verified the same day, ~49,888 items).
    ("bdzy", "百度资源", "https://api.apibdzy.com/api.php/provide/vod/"),
    ("lzzy", "量子资源", "https://cj.lziapi.com/api.php/provide/vod/"),
    ("snzy", "索尼资源", "https://suoniapi.com/api.php/provide/vod/"),
    ("sdzy", "闪电资源", "https://sdzyapi.com/api.php/provide/vod/"),
    ("zdzy", "最大资源", "https://api.zuidapi.com/api.php/provide/vod/"),
    ("gszy", "光速资源", "https://api.guangsuapi.com/api.php/provide/vod/"),
    ("hnzy", "红牛资源", "https://www.hongniuzy2.com/api.php/provide/vod/"),
    ("hhzy", "豪华资源", "https://hhzyapi.com/api.php/provide/vod/"),
    ("jszy", "极速资源", "https://jszyapi.com/api.php/provide/vod/"),
    ("ffzy", "非凡资源", "https://cj.ffzyapi.com/api.php/provide/vod/"),
    ("mdzy", "魔都动漫", "https://www.mdzyapi.com/api.php/provide/vod/"),
    ("ikun", "ikun资源", "https://ikunzyapi.com/api.php/provide/vod/"),
    # 2026-12-02 audit: api.ukuapi.com survives only as a 301 redirect
    # to the new host; ship the new host directly (probe_key folds the
    # old host onto it, so stale upstream copies dedupe into this one).
    ("ukzy", "U酷资源", "https://api.ukuapi88.com/api.php/provide/vod/"),
    ("taopian", "淘片资源", "https://taopianapi.com/cjapi/mc/vod/json.html"),
    # 2026-12-02 外来清单核查新增（用户已同意并入）：下面 17 条是各大
    # 订阅里独有、总和版原先没有的采集线，逐条实测后列为种子，与上面的
    # 种子一样每天探活、活着优先保留。初恋官源（官源类，播放可能回
    # 官方网页）经用户拍板本轮不并；明星MV 按来源口径以站名并入。
    ("xhzy", "小胡资源", idn("http://c.小胡.icu/api.php/provide/vod/")),
    ("fszy", "飞速采集", "https://www.feisuzyapi.com/api.php/provide/vod/?ac=list"),
    ("hyzy", "虎牙采集", "https://www.huyaapi.com/api.php/provide/vod/from/hym3u8"),
    ("dytt", "电影天堂", "http://caiji.dyttzyapi.com/api.php/provide/vod"),
    ("tyzy", "天涯", "https://tyyszyapi.com/api.php/provide/vod/"),  # 2026-12-30 换现行域名（78,823 条、当日在更；禁搜，见 NO_SEARCH_HOSTS）
    ("xlzy", "新浪资源", "http://api.xinlangapi.com/xinlangapi.php/provide/vod/"),
    ("xh4k", "小胡4K", "http://xh1.xn--yetu07f.icu/api.php/provide/vod/"),
    ("ryzy", "如意影视", "https://cj.rycjapi.com/api.php/provide/vod"),
    ("zy360", "360短剧", "https://360zy.com/api.php/provide/vod"),
    ("mxmv", "明星MV", "https://mv.wogg.link/mv/vod"),
    # 2026-12-30 全网全球 CMS 扫描补强（总量/最新更新当日实测）：
    # 吉吉 85,410 / 西瓜（抓取 403 不等于死，Actions 探活判）/
    # 巨量 364,501（元数据最全）/ 爱奇艺资源 73,143 /
    # 金鹰 122,315 / 速播 122,250（与光速/极速同 122k 家族，
    # 公开版多留作播放 CDN 冗余）/ 无尽 128,515（直链 m3u8，禁搜）。
    # 同批剔除死种子：四九/奇虎/可可/熊掌/小绵阳/卧龙/金蝉
    # （DNS 不可解析或 404，与旧管线连接失败互证）。
    ("jjzy", "吉吉资源", "https://caiji.jjzyapi.com/api.php/provide/vod/"),
    ("xgzy", "西瓜资源", "https://caiji.xgzyapi.com/api.php/provide/vod/"),
    ("jlzy", "巨量资源", "https://api.juliang.live/api/provide/vod"),
    ("iqzy", "爱奇艺资源", "https://iqiyizyapi.com/api.php/provide/vod/"),
    ("jyzy", "金鹰资源", "https://jyzyapi.com/provide/vod/"),
    ("subo", "速播资源", "https://subocj.com/api.php/provide/vod/"),
    ("wjzy", "无尽资源", "https://api.wujinapi.net/api.php/provide/vod/"),
    # 2027-01-01 入池核查新增正规品牌：DD资源 175,869 条/6 大类
    # （电影/剧集/动漫/短剧/综艺/文章），当日更新、搜索通、分类
    # 浏览逐类有数据，遮天196集/狂飙39集/藏海传40集精确条目齐；
    # 聚合多播放源（含直链 m3u8），公开版作 CMS 种子每日探活。
    ("ddzy", "DD资源", "https://dd.jzcbed.xyz/api.php/provide/vod/"),
]

# 禁搜站（2026-12-30 实测：闪电/天涯明确回「暂不支持搜索」，无尽
# wd 疑被忽略，快车同类）：分类浏览保留，searchable/quickSearch
# 必须标 0，免得壳里全局搜索对它干等超时。种子与上游同站都适用。
NO_SEARCH_HOSTS = ("sdzyapi.com", "tyyszyapi.com", "tyyszy.com",
                   "wujinapi.net", "wujinapi.cc", "wujinapi.me",
                   "wujinapi.com", "kczyapi.com", "kuaichezy.org")


def is_no_search_api(api):
    host = (urlsplit(str(api or "")).hostname or "").lower()
    return any(host == h or host.endswith("." + h)
               for h in NO_SEARCH_HOSTS)


# 成人守卫（公开仓零成人，机械执行不靠上游自觉）：站名/key/api
# 命中成人专站标记整站丢弃并记账。只看站名与地址，不看分类——
# 普通 CMS 站内可能有伦理分类，那不等于成人专站（公开版不冒充
# 纯净版，分类过滤是私人仓的事）；「伦理」二字本身不入词表，
# 免得误杀正常站名。
ADULT_NAME_KEYS = ("成人", "黄色仓库", "色情", "情色", "三级片",
                   "午夜成人", "麻豆", "番号", "杏吧", "adult",
                   "porn", "xxx", "18+", "av专区", "福利姬")
ADULT_DROPPED = []


def adult_drop_reason(site):
    """成人专站判定：命中返回原因串，否则 None。纯函数。"""
    if not isinstance(site, dict):
        return None
    name = str(site.get("name") or "").lower()
    key = str(site.get("key") or "").lower()
    api = str(site.get("api") or "").lower()
    for k in ADULT_NAME_KEYS:
        if k in name or k in key:
            return "adult_name:" + k
    for k in ("adult", "porn", "xxx", "adultiptv", "mycamtv"):
        if k in api:
            return "adult_api:" + k
    return None

# 直播多上游种子（2026-12-30 全网全球扫后扩收，与私人仓同批上游
# 同步；成人直播只进私人仓，公开仓零成人——govern_lives 另有硬过滤）。
# 顺序即优先级：种子排在上游 lives 前面，探活死掉的自动出局。
SEED_LIVES = [
    {"name": "直播·Guovin", "type": 0, "url": "https://raw.githubusercontent.com/Guovin/iptv-api/gd/output/ipv4/result.m3u", "ua": "okhttp/3.15"},
    {"name": "直播·lhw828", "type": 0, "url": "https://cdn.jsdelivr.net/gh/lhw828/tvbox-sources@main/subscriptions/iptv_own.m3u", "ua": "okhttp/3.15"},
    {"name": "直播·CCSH", "type": 0, "url": "https://raw.githubusercontent.com/CCSH/IPTV/refs/heads/main/live_lite.m3u", "ua": "okhttp/3.15"},
    {"name": "直播·myIPTV", "type": 0, "url": "https://raw.githubusercontent.com/suxuang/myIPTV/main/ipv4.m3u", "ua": "okhttp/3.15"},
    {"name": "直播·1080精选", "type": 0, "url": "https://raw.githubusercontent.com/XU-Boqing/iptv-dedup/main/live_lite_dedup.m3u", "ua": "okhttp/3.15"},
    {"name": "直播·港澳台国际", "type": 0, "url": "https://raw.githubusercontent.com/YueChan/Live/main/GNTV.m3u", "ua": "okhttp/3.15"},
    {"name": "直播·ANOKO", "type": 0, "url": "https://raw.githubusercontent.com/ANOKO1122/iptv-zb-zy/master/output/ipv4/result.m3u", "ua": "okhttp/3.15"},
    {"name": "直播·iptv-org", "type": 0, "url": "https://iptv-org.github.io/iptv/countries/cn.m3u", "ua": "okhttp/3.15"},
    {"name": "直播·IPv6", "type": 0, "url": "https://live.fanmingming.com/tv/m3u/ipv6.m3u", "ua": "okhttp/3.15"},
    {"name": "直播·IPv4", "type": 0, "url": "https://live.zbds.top/tv/iptv4.txt", "ua": "okhttp/3.15"},
]
SEED_FLAGS = ["youku", "qq", "iqiyi", "qiyi", "letv", "sohu", "tudou", "pptv", "mgtv", "wasu", "bilibili"]
SEED_ADS = ["wan.51img1.com", "iqiyi.hbuioo.com", "vip.ffzyad.com", "lf1-cdn-tos.bytegoofy.com"]


def norm_api(a):
    """Canonical form of a CMS api URL for dedupe.

    Only the scheme and host are case-insensitive; the old version
    lowercased the WHOLE URL, which could merge two distinct endpoints
    whose paths differ only by case. Default ports and fragments are
    dropped; path/query case is preserved.
    """
    s = str(a).strip()
    try:
        p = urlsplit(s)
        if not p.hostname:
            return re.sub(r"/+$", "", s.lower())
        host = p.hostname.lower()
        netloc = host
        try:
            port = p.port
        except ValueError:
            port = None
        if port and not (p.scheme.lower() == "http" and port == 80) \
                and not (p.scheme.lower() == "https" and port == 443):
            netloc = f"{host}:{port}"
        if p.username:
            userinfo = p.username
            if p.password:
                userinfo += ":" + p.password
            netloc = userinfo + "@" + netloc
        return urlunsplit((p.scheme.lower(), netloc,
                           re.sub(r"/+$", "", p.path), p.query, ""))
    except Exception:
        return re.sub(r"/+$", "", s.lower())


# Probe/dedupe identity of a CMS endpoint (round-2 M3): norm_api plus
# the volatile LISTING parameters stripped. The same resource station
# was shipped twice when one config wrote .../vod/ and another wrote
# .../vod/?ac=list — the probe parameters are not part of the
# endpoint's identity. Parameters that can carry meaning (tokens,
# grouping: anything NOT in this set) are preserved, and the api URL
# stored in the product is always the first-seen original.
_PROBE_PARAMS = {"ac", "ids", "at", "pg", "t", "wd", "type", "area",
                 "year", "lang", "letter", "state", "version", "by",
                 "order"}


# Retired CMS hosts folded onto their successors for identity
# (2026-12-02 audit): api.ukuapi.com only 301-redirects to
# api.ukuapi88.com now. Without the fold the same station ships
# twice — the seed on the new host and a stale upstream copy on the
# old one — because their probe keys differ.
_API_HOST_FOLDS = {"api.ukuapi.com": "api.ukuapi88.com"}


def probe_key(api):
    n = norm_api(api)
    try:
        p = urlsplit(n)
        if (p.hostname or "") in _API_HOST_FOLDS:
            userinfo, _, hostport = p.netloc.rpartition("@")
            _, _, port = hostport.partition(":")
            netloc = _API_HOST_FOLDS[p.hostname] \
                + ((":" + port) if port else "")
            if userinfo:
                netloc = userinfo + "@" + netloc
            n = urlunsplit((p.scheme, netloc, p.path, p.query, ""))
            p = urlsplit(n)
        if not p.query:
            return n
        kept = [(k, v) for k, v in parse_qsl(p.query,
                                             keep_blank_values=True)
                if k not in _PROBE_PARAMS]
        return urlunsplit((p.scheme, p.netloc, p.path,
                           urlencode(kept), ""))
    except Exception:
        return n


def _cms_attempt(api):
    """One CMS probe attempt -> ("alive"|"dead"|"uncertain", detail).

    "dead" is only a candidate (404/410 or DNS failure) and needs a
    second agreeing attempt before the endpoint is dropped. A body
    counts as alive only when it carries the expected CMS structure —
    the old substring check ('"list"' anywhere in the text) let error
    pages pass, and the old binary verdict dropped endpoints that were
    merely refusing the runner (403/429) or briefly unreachable.
    """
    sep = "&" if "?" in api else "?"
    try:
        req = urllib.request.Request(api + sep + "ac=list", headers=UA)
        with urlopen(req, timeout=10) as r:
            body = r.read(65536).decode("utf-8", "ignore")
    except _BlockedURL as e:
        # Private/placeholder api, or a public api redirecting to
        # one: never probed, and a dead candidate so the site is
        # dropped instead of shipped (2026-12-17 audit).
        return "dead", f"blocked address: {e.reason}"
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return "dead", f"HTTP {e.code}"
        return "uncertain", f"HTTP {e.code}"
    except urllib.error.URLError as e:
        reason = str(getattr(e, "reason", e))
        if _dns_is_dead(reason):
            return "dead", f"DNS: {reason}"
        return "uncertain", f"URLError: {reason}"
    except Exception as e:
        return "uncertain", f"{type(e).__name__}: {e}"
    text = body.strip()
    if text.startswith("<"):
        if "<rss" in text or "<list" in text:
            return "alive", "xml list"
        return "uncertain", "xml without list structure"
    obj = None
    try:
        obj = json.loads(text)
    except Exception:
        try:
            obj = load_cfg(body.encode("utf-8", "ignore"))
        except Exception:
            return "uncertain", "unparsable body"
    # "list"/"class" must actually BE lists (round-2 NEW-3): key
    # presence alone let bodies like {"list": null, ...} pass as alive.
    if isinstance(obj, dict) and (isinstance(obj.get("list"), list)
                                  or isinstance(obj.get("class"), list)
                                  or obj.get("code") == 1):
        return "alive", "json list"
    return "uncertain", "json without list/class structure"


# ---------------------------------------------------------------------------
# lives governance
# ---------------------------------------------------------------------------

# Placeholder hosts/domains that only ever appear in sample configs.
_PLACEHOLDER_HOSTS = {"example.com", "example.org", "example.net",
                      "example.invalid", "domain.com", "yourdomain.com"}
_PLACEHOLDER_HOST_BITS = ("example.", "placeholder", "yourdomain",
                          "your-domain", "your_domain")


def _literal_ip(host):
    """Parse a literal IP host, including the inet_aton spellings
    resolvers still accept (127.1, 0x7f000001, 2130706433,
    0177.0.0.1) that ipaddress alone rejects — without this, those
    spellings sail past the loopback check and still connect to
    127.0.0.1. Returns an ipaddress object or None for hostnames."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    parts = host.split(".")
    if not 1 <= len(parts) <= 4:
        return None
    nums = []
    for part in parts:
        try:
            if part.lower().startswith("0x"):
                n = int(part, 16)
            elif len(part) > 1 and part.startswith("0") \
                    and part.isdigit():
                n = int(part, 8)
            elif part.isdigit():
                n = int(part, 10)
            else:
                return None
        except ValueError:
            return None
        nums.append(n)
    # inet_aton range rules: leading parts are single bytes, the
    # last part fills the remaining bytes.
    if any(n > 255 for n in nums[:-1]) \
            or nums[-1] >= 256 ** (5 - len(nums)):
        return None
    value = nums[-1]
    for i, n in enumerate(nums[:-1]):
        value |= n << (8 * (3 - i))
    return ipaddress.IPv4Address(value)


_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def _ip_is_nonpublic(ip):
    """Loopback / private / link-local / CGNAT shared space /
    multicast / reserved / unspecified. CGNAT is spelled out
    because ip.is_private does not cover 100.64.0.0/10 on every
    Python version."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return (ip.is_loopback or ip.is_private or ip.is_link_local
            or ip.is_multicast or ip.is_reserved or ip.is_unspecified
            or (isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT))


def lives_drop_reason(url):
    """Return a drop category for a lives URL, or None to keep the entry.

    Categories: "invalid_url" (empty / non-http(s) / unparseable),
    "loopback_private" (loopback, private, link-local, reserved,
    multicast, unspecified IPs and localhost/*.local-style hostnames),
    "placeholder" (example.* and other sample-config hosts).
    Only the entry's outer URL is judged, so proxy-wrapped URLs such as
    https://ghfast.top/https://raw... are judged by their public host.
    """
    if not isinstance(url, str) or not url.strip():
        return "invalid_url"
    u = url.strip()
    if not u.lower().startswith(("http://", "https://")):
        return "invalid_url"
    try:
        host = (urlsplit(u).hostname or "").lower().rstrip(".")
    except Exception:
        return "invalid_url"
    if not host:
        return "invalid_url"
    if (host == "localhost" or host.endswith(".localhost")
            or host.endswith(".local") or host.endswith(".lan")
            or host.endswith(".home") or host.endswith(".internal")
            or host.endswith(".intranet")):
        return "loopback_private"
    ip = _literal_ip(host)
    if ip is not None and _ip_is_nonpublic(ip):
        return "loopback_private"
    # 公开仓零成人直播：url 带成人标记的整条剔除（成人只进私人仓）
    if any(k in u.lower() for k in ("adult", "xxx", "porn", "18+",
                                     "adultiptv", "mycamtv")):
        return "adult_public"
    if (host in _PLACEHOLDER_HOSTS
            or any(host == d or host.endswith("." + d)
                   for d in _PLACEHOLDER_HOSTS)
            or any(bit in host for bit in _PLACEHOLDER_HOST_BITS)):
        return "placeholder"
    return None


def _ascii_url(url):
    """Make a lives URL requestable: IDNA host + percent-encoded path.

    Upstream lives regularly carry raw non-ASCII hosts/paths (Chinese
    domains, Chinese file names); urllib refuses those as-is, which
    would make the probe report them untested instead of testing them.
    Existing %XX escapes are preserved (no double encoding).
    """
    try:
        p = urlsplit(url)
        host = (p.hostname or "").encode("idna").decode()
        netloc = host + ((":" + str(p.port)) if p.port else "")
        if p.username:
            userinfo = p.username
            if p.password:
                userinfo += ":" + p.password
            netloc = userinfo + "@" + netloc
        safe = "/%:@!$&'()*+,;=~-._"
        return urlunsplit((p.scheme, netloc,
                           quote(p.path, safe=safe),
                           quote(p.query, safe=safe + "?"),
                           p.fragment))
    except Exception:
        return url


# At most this many filtered lives candidates are probed per run
# (3x the output cap of 8); any beyond the window are kept unprobed
# so probing cost stays bounded however large upstream lists grow.
LIVES_PROBE_WINDOW = 36


def _live_get_fallback(url, headers, timeout):
    """One tiny ranged GET -> ("alive"|"dead"|"uncertain"|"fail", detail).

    A server that answers is judged by its answer: 404/410 is a dead
    candidate, any other status means a server is there ("uncertain"
    is left for the caller to interpret). "fail" means the GET also
    produced no HTTP response at all (network-level failure).
    """
    try:
        h = dict(headers)
        h["Range"] = "bytes=0-1023"
        req = urllib.request.Request(url, headers=h)
        with urlopen(req, timeout=timeout) as r:
            r.read(2048)
        return "alive", "GET ok"
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return "dead", f"HTTP {e.code} on GET"
        return "uncertain", f"HTTP {e.code} on GET"
    except Exception as e:
        return "fail", f"GET failed: {e}"


def _live_attempt(url, ua, timeout):
    """One probe attempt -> ("alive"|"dead"|"uncertain", detail).

    "dead" here is only a *candidate*: an HTTP 404/410 answer, a
    permanent DNS failure, or — new with the 2026-12-02 audit — a
    network-level failure on BOTH transports. Some playlist hosts
    refuse or drop HEAD while serving GET fine (xhztv), so a HEAD
    that never got an HTTP response is retried as a ranged GET
    before judging; only when the GET also fails without any HTTP
    response (refused / reset / timeout / TLS mismatch, all of
    which the app hits identically when fetching the playlist)
    does the attempt count as dead. probe_live still requires two
    agreeing attempts before anything is dropped.
    """
    url = _ascii_url(url)
    headers = {"User-Agent": ua} if ua else UA
    try:
        req = urllib.request.Request(url, headers=headers, method="HEAD")
        with urlopen(req, timeout=timeout) as r:
            r.read(512)
        return "alive", "HEAD ok"
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return "dead", f"HTTP {e.code}"
        if e.code in (405, 501):
            # Server refuses HEAD: fall back to a tiny ranged GET.
            # The server DID answer HEAD, so a network-level GET
            # failure here is flakiness, not death ("uncertain").
            v, d = _live_get_fallback(url, headers, timeout)
            if v == "fail":
                return "uncertain", d
            if v == "alive":
                return "alive", "GET ok (HEAD refused)"
            return v, d
        # 401/403/5xx: a server answered, so the address is not provably
        # dead (CDN/WAF blocks and upstream errors look exactly like this).
        return "uncertain", f"HTTP {e.code}"
    except urllib.error.URLError as e:
        reason = str(getattr(e, "reason", e))
        if _dns_is_dead(reason):
            return "dead", f"DNS: {reason}"
        v, d = _live_get_fallback(url, headers, timeout)
        if v == "fail":
            return "dead", f"HEAD and GET both failed ({reason}; {d})"
        return v, d
    except Exception as e:
        v, d = _live_get_fallback(url, headers, timeout)
        if v == "fail":
            return "dead", f"HEAD and GET both failed ({e}; {d})"
        return v, d


def probe_live(url, ua="", timeout=4):
    """Light liveness verdict: "alive" | "dead" | "uncertain".

    Dead requires two agreeing definitive answers (404/410 or DNS
    failure); a single ambiguous failure is never enough, so transient
    network jitter cannot kill a live entry.
    """
    verdict, detail = _live_attempt(url, ua, timeout)
    if verdict != "dead":
        return verdict, detail
    verdict2, detail2 = _live_attempt(url, ua, timeout)
    if verdict2 == "dead":
        return "dead", f"{detail}; confirmed: {detail2}"
    return "uncertain", f"first probe said dead ({detail}), retry: {detail2}"


def govern_lives(candidates, probe_enabled=True):
    """Filter + probe merged lives candidates.

    Returns (kept_entries, stats). Address filtering above may drop
    any entry, in principle all of them. Probing, by contrast, never
    empties a non-empty filtered list: if probing would clear the
    product, every filtered candidate is kept and the fallback is
    logged (the sites fuse, MIN_SITES, is untouched and still guards
    the overall product).
    """
    stats = {"input": len(candidates), "dropped_invalid_url": 0,
             "dropped_loopback_private": 0, "dropped_placeholder": 0, "dropped_adult_public": 0,
             "dropped_probe_dead": 0, "probe_alive": 0,
             "probe_uncertain_kept": 0, "probe_skipped": 0, "output": 0,
             "stripped_epg_logo": 0}
    kept = []
    for entry in candidates:
        reason = lives_drop_reason(
            entry.get("url", "") if isinstance(entry, dict) else "")
        if reason:
            stats[f"dropped_{reason}"] += 1
            name = entry.get("name", "?") if isinstance(entry, dict) else "?"
            print(f"[lives-drop:{reason}] {name}: "
                  f"{_log_url(entry.get('url', '')) if isinstance(entry, dict) else entry!r}")
            continue
        # epg/logo are fetched by the app as well: strip a
        # loopback/private/placeholder auxiliary URL, keep the
        # (public) playlist itself.
        if isinstance(entry, dict):
            bad_aux = [f for f in ("epg", "logo")
                       if isinstance(entry.get(f), str)
                       and lives_drop_reason(entry[f]) in (
                           "loopback_private", "placeholder")]
            if bad_aux:
                entry = dict(entry)
                for f in bad_aux:
                    print(f"[lives-strip:{f}] {entry.get('name', '?')}: "
                          f"{_log_url(entry[f])}")
                    del entry[f]
                    stats["stripped_epg_logo"] += 1
        kept.append(entry)
    if not probe_enabled:
        stats["probe_skipped"] = len(kept)
        stats["output"] = len(kept)
        print(f"[lives] probe skipped (MERGE_SKIP_LIVES_PROBE); "
              f"{len(kept)} entries kept after address filtering")
        return kept, stats
    if kept:
        window, overflow = kept[:LIVES_PROBE_WINDOW], kept[LIVES_PROBE_WINDOW:]
        if overflow:
            stats["probe_skipped"] += len(overflow)
            print(f"[lives] {len(overflow)} candidates beyond probe window "
                  f"({LIVES_PROBE_WINDOW}) kept unprobed")
        with ThreadPoolExecutor(max_workers=4) as ex:
            verdicts = list(ex.map(
                lambda e: probe_live(e["url"], e.get("ua", "") or ""),
                window))
        survivors = []
        for entry, (verdict, detail) in zip(window, verdicts):
            if verdict == "alive":
                stats["probe_alive"] += 1
                survivors.append(entry)
            elif verdict == "dead":
                stats["dropped_probe_dead"] += 1
                print(f"[lives-drop:probe_dead] {entry.get('name', '?')}: "
                      f"{_log_url(entry['url'])} ({detail})")
            else:
                # Cannot tell jitter from a dead address -> keep, but say so.
                stats["probe_uncertain_kept"] += 1
                print(f"[lives-probe-uncertain] kept {entry.get('name', '?')}: "
                      f"{_log_url(entry['url'])} ({detail})")
                survivors.append(entry)
        survivors.extend(overflow)
        if not survivors and kept:
            print("[lives] WARNING: probing would empty lives; keeping all "
                  f"{len(kept)} filtered entries instead (jitter-safe floor)",
                  file=sys.stderr)
            survivors = kept
        kept = survivors
    stats["output"] = len(kept)
    return kept, stats


# Playlists whose shipping URL is a proxy wrapper that has died
# while the origin still serves the file (2026-12-02 audit): the
# down.nigx.cn wrapper answers 403 for the Kimentanm playlist, the
# origin repo is alive and the raw file answers fine. Keyed by the
# origin's host/path suffix — wrappers come in two shapes, nested
# URLs (https://proxy/https://host/path) and path prefixes
# (https://down.nigx.cn/host/path), and both end with the origin
# suffix. Valued by (name, origin URL): every entry pointing at
# that origin through any wrapper is rewritten to the origin, and
# duplicates created by the rewrite merge into the first one.
_LIVE_ORIGIN_FIXUPS = {
    "raw.githubusercontent.com/Kimentanm/aptv/master/m3u/iptv.m3u":
        ("Kimentanm",
         "https://raw.githubusercontent.com/Kimentanm/aptv/master/m3u/iptv.m3u"),
}


def _live_fixup_for(url):
    u = str(url)
    i = max(u.rfind("http://"), u.rfind("https://"))
    target = u[i:] if i > 0 else u
    for suffix, fix in _LIVE_ORIGIN_FIXUPS.items():
        if target == suffix or target.endswith("/" + suffix):
            return fix
    return None


def fixup_lives(candidates):
    """Apply _LIVE_ORIGIN_FIXUPS to merged lives candidates.

    Returns a new list; entries not matching a fixup target pass
    through untouched (same objects, same order)."""
    out, produced = [], set()
    for e in candidates:
        if isinstance(e, dict):
            fix = _live_fixup_for(e.get("url", ""))
            if fix:
                name, url = fix
                if url in produced:
                    print(f"[lives-fixup] {e.get('name', '?')}: same "
                          f"playlist as {name} behind a dead proxy; "
                          f"merged into the origin entry")
                    continue
                produced.add(url)
                ne = dict(e)
                ne["name"] = name
                ne["url"] = url
                print(f"[lives-fixup] {e.get('name', '?')}: dead proxy "
                      f"wrapper replaced with origin {_log_url(url)}")
                out.append(ne)
                continue
        out.append(e)
    return out


# ---------------------------------------------------------------------------
# parses cleaning
# ---------------------------------------------------------------------------

# Existing default in this file for an untyped entry is 0
# (sites use s.get("type", 0)); parses follow the same default.
PARSE_TYPE_DEFAULT = 0
_LITERAL_ESCAPE_RE = re.compile(r"\\[nrt]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def _to_int(value):
    """Best-effort int conversion; returns None when unrecognisable."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        s = value.strip()
        if re.fullmatch(r"[+-]?\d+", s):
            return int(s)
        if re.fullmatch(r"[+-]?\d+\.0+", s):
            return int(float(s))
    return None


def clean_flag_value(value):
    """Strip escape residue from one flag string.

    Removes literal backslash-n / backslash-r / backslash-t sequences
    (double-escaped leftovers such as the two characters in an upstream
    flag that should have been one word) and any real control
    characters, then trims surrounding whitespace.
    """
    s = _LITERAL_ESCAPE_RE.sub("", str(value))
    s = _CONTROL_CHARS_RE.sub("", s)
    return s.strip()


def _clean_flag_list(flags, stats):
    out, seen = [], set()
    for item in flags:
        stats["flag_entries_before"] += 1
        cleaned = clean_flag_value(item)
        if cleaned != str(item):
            stats["flag_values_fixed"] += 1
        if not cleaned:
            stats["flag_entries_dropped"] += 1
            continue
        if cleaned in seen:
            stats["flag_entries_deduped"] += 1
            continue
        seen.add(cleaned)
        out.append(cleaned)
    return out


def clean_parse(p, stats):
    """Return a cleaned copy of one parses entry (entry itself is kept).

    type: int stays, numeric string becomes int, anything else falls
    back to PARSE_TYPE_DEFAULT. playerType: normalised the same way
    when present; an unconvertible playerType is dropped rather than
    replaced with an invented value. flag lists (ext.flag, and a
    top-level flag when present) are de-escaped per flag.
    """
    out = dict(p)
    raw_type = p.get("type")
    conv = _to_int(raw_type)
    if conv is None:
        out["type"] = PARSE_TYPE_DEFAULT
        stats["type_defaulted"] += 1
    elif isinstance(raw_type, int) and not isinstance(raw_type, bool):
        out["type"] = conv
        stats["type_already_int"] += 1
    else:
        out["type"] = conv
        stats["type_converted"] += 1
    if "playerType" in p:
        raw_pt = p.get("playerType")
        conv_pt = _to_int(raw_pt)
        if conv_pt is None:
            del out["playerType"]
            stats["playerType_dropped_invalid"] += 1
        elif isinstance(raw_pt, int) and not isinstance(raw_pt, bool):
            stats["playerType_already_int"] += 1
        else:
            out["playerType"] = conv_pt
            stats["playerType_converted"] += 1
    ext = p.get("ext")
    if isinstance(ext, dict) and isinstance(ext.get("flag"), list):
        new_ext = dict(ext)
        new_ext["flag"] = _clean_flag_list(ext["flag"], stats)
        out["ext"] = new_ext
    if isinstance(p.get("flag"), list):
        out["flag"] = _clean_flag_list(p["flag"], stats)
    elif isinstance(p.get("flag"), str):
        cleaned = clean_flag_value(p["flag"])
        if cleaned != p["flag"]:
            stats["flag_values_fixed"] += 1
        out["flag"] = cleaned
    return out


# Type-3 pseudo entries whose "url" is an aggregator keyword, not a URL
# (the only two such entries in the shipped product: Json聚合 / Web聚合).
# They are whitelisted by (normalised type == 3 AND url in this set);
# anything else must pass the same address governance as lives.
_PARSE_PSEUDO_URLS = {"Demo", "Web"}


def _parse_is_pseudo(p):
    return _to_int(p.get("type")) == 3 and p.get("url") in _PARSE_PSEUDO_URLS


def clean_parses(parses):
    """Clean a merged parses list; returns (cleaned, stats).

    URL governance (C-17): parses previously had no address checks at
    all, unlike lives. Each non-pseudo entry now goes through
    lives_drop_reason with the same categories (non-http(s), loopback /
    private / link-local / reserved, placeholder hosts are dropped and
    logged). Plain http stays allowed, as for lives. Type-3 Demo/Web
    aggregator pseudo entries are whitelisted via _parse_is_pseudo.
    """
    stats = {"input": len(parses), "skipped_non_dict": 0,
             "dropped_invalid_url": 0, "dropped_loopback_private": 0,
             "dropped_placeholder": 0, "dropped_adult_public": 0, "pseudo_whitelisted": 0,
             "type_already_int": 0, "type_converted": 0, "type_defaulted": 0,
             "playerType_already_int": 0, "playerType_converted": 0,
             "playerType_dropped_invalid": 0,
             "flag_entries_before": 0, "flag_values_fixed": 0,
             "flag_entries_dropped": 0, "flag_entries_deduped": 0,
             "flag_entries_after": 0, "output": 0}
    cleaned = []
    for p in parses:
        if not isinstance(p, dict):
            stats["skipped_non_dict"] += 1
            continue
        if _parse_is_pseudo(p):
            stats["pseudo_whitelisted"] += 1
        else:
            reason = lives_drop_reason(p.get("url", ""))
            if reason:
                stats[f"dropped_{reason}"] += 1
                print(f"[parses-drop:{reason}] {p.get('name', '?')}: "
                      f"{_log_url(p.get('url', ''))}")
                continue
        cleaned.append(clean_parse(p, stats))
    for p in cleaned:
        ext = p.get("ext")
        if isinstance(ext, dict) and isinstance(ext.get("flag"), list):
            stats["flag_entries_after"] += len(ext["flag"])
        if isinstance(p.get("flag"), list):
            stats["flag_entries_after"] += len(p["flag"])
    stats["output"] = len(cleaned)
    return cleaned, stats


def _parse_attempt(url):
    """One probe of a parse endpoint (plain GET, URL as shipped) ->
    ("alive"|"dead", detail). "dead" is only a candidate.

    Parse endpoints live on small personal servers whose death
    signature is that they stop answering altogether (2026-12-02
    audit: 25 of the 26 dead parses produced no HTTP response at
    all — timeouts, resets, refused connections, TLS failures —
    and the 26th answered 502 through a proxy whose backend is
    gone). So a dead candidate is: 404/410, 502/503, or any
    network-level failure. Any other HTTP answer means a server
    is there and counts as alive: a healthy parse endpoint
    routinely refuses, redirects or returns an error payload to
    a bare request with no video URL in it.
    """
    try:
        req = urllib.request.Request(_ascii_url(url), headers=UA)
        with urlopen(req, timeout=8) as r:
            r.read(2048)
        return "alive", "GET ok"
    except urllib.error.HTTPError as e:
        if e.code in (404, 410, 502, 503):
            return "dead", f"HTTP {e.code}"
        return "alive", f"HTTP {e.code}"
    except Exception as e:
        return "dead", f"{type(e).__name__}: {e}"


def govern_parses(parses, probe_enabled=True):
    """Probe cleaned parses and drop the confirmed dead.

    Same discipline as the CMS and dependency probes: a parallel
    first pass, then dead candidates are re-probed slowly, and an
    entry is dropped only when the confirmation also says dead —
    one jittery minute cannot kill a live endpoint (calibration
    against the 2026-12-02 audit's hand-tested list: every dead
    entry failed every attempt; every live one answered within
    two). Pseudo entries (Demo/Web aggregators) are not URLs and
    are never probed. Jitter-safe floor, as for lives: probing
    never empties a non-empty list.
    """
    stats = {"input": len(parses), "dropped_probe_dead": 0,
             "probe_alive": 0, "probe_skipped": 0, "output": 0}
    if not probe_enabled:
        stats["probe_skipped"] = len(parses)
        stats["output"] = len(parses)
        print(f"[parses] probe skipped (MERGE_SKIP_PARSES_PROBE); "
              f"{len(parses)} entries kept after cleaning")
        return parses, stats
    targets = [p for p in parses
               if not _parse_is_pseudo(p)
               and isinstance(p.get("url"), str)]
    if not targets:
        stats["output"] = len(parses)
        return parses, stats
    verdicts, details = {}, {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for p, (v, d) in zip(targets, ex.map(
                lambda e: _parse_attempt(e["url"]), targets)):
            verdicts[id(p)] = v
            details[id(p)] = d
    dead_cand = [p for p in targets if verdicts[id(p)] == "dead"]
    if dead_cand:
        print(f"[parses] confirming {len(dead_cand)} dead candidates slowly")
        with ThreadPoolExecutor(max_workers=4) as ex:
            for p, (v, d) in zip(dead_cand, ex.map(
                    lambda e: _parse_attempt(e["url"]), dead_cand)):
                if v != "dead":
                    verdicts[id(p)] = "alive"
                    details[id(p)] = f"retry: {d}"
    dropped = {id(p) for p in targets if verdicts[id(p)] == "dead"}
    if dropped and len(dropped) == len(targets):
        print("[parses] WARNING: probing would drop every parse; "
              "keeping all cleaned entries instead (jitter-safe floor)",
              file=sys.stderr)
        dropped = set()
    out = []
    for p in parses:
        if id(p) in dropped:
            stats["dropped_probe_dead"] += 1
            print(f"[parses-drop:probe_dead] {p.get('name', '?')}: "
                  f"{_log_url(p.get('url', ''))} ({details[id(p)]})")
            continue
        out.append(p)
    stats["probe_alive"] = sum(1 for p in targets
                               if verdicts[id(p)] == "alive")
    stats["output"] = len(out)
    return out, stats


def valid_cfg(got):
    """A fetched document counts as a usable source only when it is a
    JSON object with a list-valued "sites". Maintenance payloads
    ({"error": ...}), multi-config indexes ({"urls": [...]}) and JSON
    arrays used to count as sources — or crash .get() outright."""
    return isinstance(got, dict) and isinstance(got.get("sites"), list)


_FILE_EXTS = (".js", ".json", ".txt", ".jar", ".md", ".py")


def _looks_like_rel_file(v):
    """True for relative references that denote a file path (and so can
    be resolved against the config's URL). ext is often a plain
    parameter string instead — e.g. ".json/txt/ken.txt" is a format
    hint, not a path — so only './', '../' and bare dir/... file
    shapes qualify."""
    if not isinstance(v, str):
        return False
    s = v.strip()
    if not s or "://" in s or s.startswith(("csp_", "http:", "https:")):
        return False
    low = s.lower()
    if s.startswith(("./", "../")):
        return True
    return "/" in s and not s.startswith(".") \
        and low.endswith(_FILE_EXTS)


def resolve_rel(value, base):
    """Resolve a relative file reference against the URL that served
    its config; anything else is returned unchanged."""
    if base and _looks_like_rel_file(value):
        try:
            return urljoin(base, value.strip())
        except Exception:
            return value
    return value


def resolve_site_refs(s, base):
    """Return a copy of site s with relative api/jar/ext resolved
    against the origin config's URL."""
    ns = dict(s)
    if isinstance(ns.get("api"), str):
        ns["api"] = resolve_rel(ns["api"], base)
    if isinstance(ns.get("jar"), str):
        ns["jar"] = resolve_rel(ns["jar"], base)
    if isinstance(ns.get("ext"), str):
        ns["ext"] = resolve_rel(ns["ext"], base)
    return ns


# 画质诚实口径（2026-12-12 借 hebijunge「测不到真 2160p 不标 4K」）：
# 本管线不实测播放画质（只探 CMS 存活/依赖存活），上游站名里的
# 4K/2160 是未经实测的宣称，一律降标为「网盘」（这类站实为网盘
# 蜘蛛站），不许把上游广告词当实测结论发给用户。
QUALITY_CLAIM_RE = re.compile(r"(?i)2160\s*p?|4\s*k")
RENAMED_QUALITY_CLAIMS = []


def honest_name(name):
    new = QUALITY_CLAIM_RE.sub("网盘", str(name or ""))
    if new != str(name or ""):
        RENAMED_QUALITY_CLAIMS.append((str(name), new))
    return new


def build_evidence(run_date, sites, prev_sites, report, verdicts,
                   parses_n, lives_n, renamed, categories=None,
                   adult_dropped=None):
    """实测证据（借 hebijunge probe/ 口径）：本轮站数带进出名单、
    CMS 探活判定分布、每来源计数、画质宣称降标名单。纯函数。"""
    cur = {s.get("key"): s.get("name") for s in sites}
    prev = {s.get("key"): s.get("name")
            for s in prev_sites if isinstance(s, dict)}
    in_names = [cur[k] for k in cur if k not in prev]
    out_names = [prev[k] for k in prev if k not in cur]
    dist = {}
    for v in verdicts.values():
        dist[v] = dist.get(v, 0) + 1
    # CMS 探活名单（2027-01-02 补，与分类版 uncertain/dead 名单同口径）：
    # 只报计数查不出是哪几家不确定/判死。verdicts 键是 probe_key(api)；
    # 在成品里的端点映射回站名，已判死不在成品的只露 host+path（不带 query）。
    _cms_name = {}
    for _s in sites:
        if _s.get("type") in (0, 1) and isinstance(_s.get("api"), str):
            _cms_name.setdefault(probe_key(_s["api"]), _s.get("name"))
    def _cms_label(k):
        if k in _cms_name:
            return _cms_name[k]
        try:
            _p = urlsplit(k)
            return (_p.hostname or "") + (_p.path or "")
        except Exception:
            return str(k)
    cms_uncertain = sorted(_cms_label(k) for k, v in verdicts.items()
                           if v == "uncertain")
    cms_dead = sorted(_cms_label(k) for k, v in verdicts.items()
                      if v == "dead")
    ev = {
        "run_date": run_date,
        "counts": {"sites": len(sites), "parses": parses_n,
                   "lives": lives_n, "prev_sites": len(prev)},
        "per_source": dict(sorted(report.items())),
        "cms_probe": {"probed": len(verdicts), "verdicts": dist,
                      "uncertain_names": cms_uncertain,
                      "dead_names": cms_dead},
        "in_out": {"in": in_names, "out": out_names},
        "quality_claims_renamed": [
            {"from": a, "to": b} for a, b in renamed],
        "categories_probe": categories,
        "zero_contrib_sources": sorted(
            k for k, v in report.items() if not v),
        "adult_dropped": list(adult_dropped or []),
        "quality_note": "本管线只探存活不测画质；站名 4K/2160 宣称"
                        "未经实测，一律降标网盘（测不到真 2160p 不标 4K）",
    }
    md = ["# ym-tvbox 实测证据（%s）" % run_date, "",
          "站 %d（上轮 %d）/ 解析 %d / 直播 %d。CMS 探活 %d 个端点：%s。" % (
              len(sites), len(prev), parses_n, lives_n, len(verdicts),
              "，".join("%s %d" % kv for kv in sorted(dist.items()))),
          "CMS 不确定 %d（%s），判死 %d（%s）。" % (
              len(cms_uncertain), cms_uncertain or "无",
              len(cms_dead), cms_dead or "无"),
          "", "每来源计数：%s" % ev["per_source"], "",
          "新进 %d：%s" % (len(in_names), in_names or "无"), "",
          "出局 %d：%s" % (len(out_names), out_names or "无"), "",
          "画质宣称降标 %d 个（4K/2160 未实测→网盘）：%s" % (
              len(renamed), [a for a, _ in renamed] or "无"), "",
          "分类版探活：%s。" % (
              ("探 %d 条，活 %d，不确定 %d（%s），确认死 %d（%s），移除 %s" % (
                  categories["probed"], categories["alive"],
                  categories["uncertain"],
                  categories.get("uncertain_names") or "无",
                  categories["dead_confirmed"],
                  categories.get("dead_names") or "无",
                  categories["removed"] or "无"))
              if categories else "本轮未探（跳过或失败，见日志）"),
          "",
          "零贡献来源：%s（抓取失败/被去重或站数上限挤出，"
          "见本轮日志逐源计数）。" % (
              ev["zero_contrib_sources"] or "无"),
          "",
          "成人守卫丢弃 %d 个（公开仓零成人）：%s" % (
              len(ev["adult_dropped"]), ev["adult_dropped"] or "无"),
          "",
          ev["quality_note"] + "。", ""]
    return "\n".join(md), ev


def clean_sites(cfg):
    """Normalise one config's site list in place: non-object entries
    are dropped (they used to crash s.get()), and "type" is normalised
    to int (a string "3" used to reach a >= comparison and crash the
    whole run; a string "1" silently missed CMS probing)."""
    raw = cfg.get("sites")
    if not isinstance(raw, list):
        return []
    out = []
    for s in raw:
        if not isinstance(s, dict):
            continue
        if adult_drop_reason(s):
            ADULT_DROPPED.append(str(s.get("name") or s.get("key") or "?"))
            continue
        t = _to_int(s.get("type"))
        if t is None:
            t = 0  # unrecognisable type: fall back to the file-wide default
        if t != s.get("type"):
            s = dict(s)
            s["type"] = t
        out.append(s)
    return out


def ext_digest(ext):
    """Full-content digest of an ext value (never truncated): two
    rule files that differ anywhere must produce different digests."""
    if ext is None:
        return ""
    if isinstance(ext, str):
        canon = ext.strip()
    else:
        canon = json.dumps(ext, sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(canon.encode("utf-8", "ignore")).hexdigest()


def site_sig(s, spider):
    """Identity of a jar/special source for dedupe: same engine file
    with different rule files = different sites. Identity is (api,
    type, effective jar, full ext digest, key). The jar that will
    actually be bound (the site's own, else its origin config's
    spider) is part of the identity, because the same csp_ name
    backed by a different jar is not the same implementation. The
    upstream key is part of the identity too (audit low-4): two
    entries sharing engine+rules but carrying different keys are
    different named sites, not duplicates; entries with the same key
    (the same site republished by several sources) still dedupe."""
    api = str(s.get("api", ""))
    jar = s.get("jar") or spider or ""
    jar = str(jar).split(";")[0].strip()
    return (api, s.get("type"), jar, ext_digest(s.get("ext")),
            str(s.get("key", "") or ""))


def _is_app_local_url(url):
    """The TVBox app's own local file service (127.0.0.1:9978):
    shipped sites legitimately carry ext files there (fatcat
    token/rule files the app serves to itself). Exempt from the
    ext address check — but still never probed from the runner
    (urlopen refuses it; _dep_attempt reports "uncertain")."""
    try:
        p = urlsplit(str(url).strip())
        host = (p.hostname or "").lower().rstrip(".")
        ip = _literal_ip(host)
        return p.port == 9978 and (
            host == "localhost" or host.endswith(".localhost")
            or (ip is not None and ip.is_loopback))
    except Exception:
        return False


def _ext_blocked_url(ext):
    """First http(s) URL inside an ext value (string, or nested
    dict/list parameters) that points at a loopback/private/
    placeholder host, else None. The app fetches these from the
    user's device, so they get the same governance as api/jar —
    except the app-local 9978 service above."""
    if isinstance(ext, str):
        v = ext.strip()
        if v.lower().startswith(("http://", "https://")) \
                and not _is_app_local_url(v) \
                and lives_drop_reason(v.split(";")[0].strip()) in (
                    "loopback_private", "placeholder"):
            return v
        return None
    if isinstance(ext, dict):
        for v in ext.values():
            hit = _ext_blocked_url(v)
            if hit:
                return hit
    elif isinstance(ext, list):
        for v in ext:
            hit = _ext_blocked_url(v)
            if hit:
                return hit
    return None


def spider_addr_blocked(cand):
    """Global-spider candidates get the same address check as site
    jars: a private/placeholder spider must not ship as the
    product's top-level engine (its _dep_attempt verdict is
    "uncertain", which used to let it be chosen)."""
    if not isinstance(cand, str):
        return True
    base = cand.split(";md5;")[0].strip()
    return lives_drop_reason(base) in (
        "loopback_private", "placeholder")


def site_addr_drop_reason(s, spider):
    """Address governance for sites of EVERY type (audit 中3,
    extended to type 0/1 CMS sites 2026-12-17 — they used to skip
    this check entirely, so an upstream api of http://127.0.0.1
    or http://169.254.x.x was probed by the runner and, on an
    "uncertain" verdict, shipped): returns
    (field, reason) when the site's http(s) api, or its effective jar
    (own jar, else the origin config's spider), points at a loopback /
    private / link-local / placeholder host — the same categories
    lives/parses already drop via lives_drop_reason. Non-http api
    values (csp_ engine names etc.) are not URLs and are not judged."""
    for field, val in (("api", s.get("api")),
                       ("jar", s.get("jar") or spider)):
        if isinstance(val, str) and val.strip().lower().startswith(
                ("http://", "https://")):
            reason = lives_drop_reason(val.split(";")[0].strip())
            if reason in ("loopback_private", "placeholder"):
                return field, reason
    # ext URLs (rule files / nested site parameters) are fetched
    # by the app too; same governance, app-local 9978 exempt.
    bad_ext = _ext_blocked_url(s.get("ext"))
    if bad_ext:
        return "ext", lives_drop_reason(bad_ext.split(";")[0].strip())
    return None, None


# ---------------------------------------------------------------------------
# dependency governance (jar / rule-file liveness for the final list)
# ---------------------------------------------------------------------------

def dep_urls_of(site):
    """File dependencies a site cannot load without: its jar, a
    file-like api (drpy engine .js) and a file-like ext (rule file).
    Non-file values (csp_ names, tokens, parameter strings) are not
    dependencies."""
    deps = []
    jar = site.get("jar")
    if isinstance(jar, str) and jar.startswith("http"):
        deps.append(jar.split(";")[0].strip())
    for field in ("api", "ext"):
        v = site.get(field)
        if isinstance(v, str) and v.startswith("http"):
            try:
                path = urlsplit(v).path.lower()
            except Exception:
                continue
            if path.endswith(_FILE_EXTS):
                deps.append(v)
    return deps


def _dep_attempt(url):
    """One dependency probe (small ranged GET) -> verdict like
    _cms_attempt: only 404/410 or DNS failure count as dead, and only
    as a candidate needing a second agreeing attempt."""
    try:
        h = dict(UA)
        h["Range"] = "bytes=0-1023"
        req = urllib.request.Request(url, headers=h)
        with urlopen(req, timeout=8) as r:
            r.read(2048)
        return "alive", "GET ok"
    except _BlockedURL as e:
        if e.redirect:
            return "dead", f"blocked redirect: {e.reason}"
        # Blocked initial URL: not probed (SSRF guard), but kept
        # uncertain — shipped sites legitimately carry ext files
        # on the app-local 127.0.0.1:9978 service.
        return "uncertain", f"blocked address, not probed: {e.reason}"
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return "dead", f"HTTP {e.code}"
        return "uncertain", f"HTTP {e.code}"
    except urllib.error.URLError as e:
        reason = str(getattr(e, "reason", e))
        if _dns_is_dead(reason):
            return "dead", f"DNS: {reason}"
        return "uncertain", f"URLError: {reason}"
    except Exception as e:
        return "uncertain", f"{type(e).__name__}: {e}"


# ---------------------------------------------------------------------------
# jar governance (round-2 M2/M4): the product redistributes third-party
# spider jars — code the app executes. Two rules, per the owner's
# ruling: (1) an http:// jar WITHOUT an md5 pin is dropped with its
# site (plaintext transport + no integrity check = undetectable
# tampering); https unpinned jars are kept (TLS is the integrity
# check) and counted in the log. (2) One jar URL = one md5: the same
# base URL arrived with up to 3 different pins (a dynamic jar.php
# endpoint whose snapshots drifted); the first-seen pin wins for the
# whole run and later variants are rewritten to it, and an unpinned
# occurrence inherits the pin. merge.py never downloads jars to verify
# pins (that is the app's job at load time) — this is consistency
# governance, not verification.
# ---------------------------------------------------------------------------

JAR_PINS = {}


def govern_jar(ns, inherited=False):
    """Normalise ns['jar'] in place; return False to drop the site.

    Scope: own jars AND jars inherited from the origin config's
    spider alike. The inherited case was put to the owner on
    2026-11-14 with the dry-run number (54 sites — the 俊哥/小盒子/
    二月红 families, whose spiders are http and unpinned upstream)
    and he ruled STRICT: drop those too. The log line says
    "inherited" so the cost stays visible per family.
    """
    jar = ns.get("jar")
    if not (isinstance(jar, str) and jar.startswith("http")):
        return True
    parts = jar.split(";md5;")
    base = parts[0].strip()
    pin = parts[1].strip().lower() if len(parts) > 1 else ""
    if not pin and base in JAR_PINS:
        # Not truly unpinned: another site in this run carries the
        # pin for this exact jar — inherit it (checked before the
        # http-drop rule below, which is for jars nobody pins).
        ns["jar"] = base + ";md5;" + JAR_PINS[base]
        return True
    if base.lower().startswith("http://") and not pin:
        kind = "inherited " if inherited else ""
        print(f"[jar-drop] {ns.get('key', '?')} ({ns.get('name', '')}): "
              f"{kind}http jar without md5 pin: {_log_url(base)}")
        return False
    if pin:
        known = JAR_PINS.get(base)
        if known is None:
            JAR_PINS[base] = pin
        elif known != pin:
            ns["jar"] = base + ";md5;" + known
            print(f"[jar-pin] {_log_url(base, 70)}: conflicting pin "
                  f"{pin[:8]}.. unified to first-seen {known[:8]}..")
    elif base in JAR_PINS:
        ns["jar"] = base + ";md5;" + JAR_PINS[base]
    return True


def collect_jar_pins(cfgs):
    """Pre-collect the first-seen md5 pin per jar base URL, in source
    priority order, BEFORE any site is governed (audit 2026-11-23).

    govern_jar used to learn pins only as sites were processed, so
    the outcome depended on processing order: an http jar whose
    unpinned occurrence came BEFORE its pinned twin was dropped as
    "http without pin" (and an https one shipped unpinned), while
    the same pair in the opposite order inherited the pin and
    survived — same input, different product. Pre-collecting makes
    "unpinned inherits the known pin" and "one URL = first-seen pin"
    hold regardless of where each occurrence sits."""
    for _tag, cfg, _base in cfgs:
        cands = []
        spider = cfg.get("spider")
        if isinstance(spider, str):
            cands.append(spider)
        for s in cfg.get("sites", []):
            if isinstance(s, dict) and isinstance(s.get("jar"), str):
                cands.append(s["jar"])
        for jar in cands:
            parts = jar.split(";md5;")
            if len(parts) > 1:
                base = parts[0].strip()
                pin = parts[1].strip().lower()
                if base and pin and base not in JAR_PINS:
                    JAR_PINS[base] = pin
    if JAR_PINS:
        print(f"[jar] pre-collected pins for {len(JAR_PINS)} jar URL(s)")


# Bound the probe cost however large the merged list grows; URLs past
# the window are treated as uncertain (their sites are kept).
DEP_PROBE_WINDOW = 150


def govern_deps(out_sites, report):
    """Drop final-list sites whose required file dependency is
    confirmed dead (two agreeing definitive answers). Returns the
    filtered (tag, site) list; `report` counts are adjusted."""
    url_sites = {}
    for idx, (_tag, s) in enumerate(out_sites):
        for u in dep_urls_of(s):
            url_sites.setdefault(u, []).append(idx)
    urls = list(url_sites.keys())
    if not urls:
        return out_sites
    window, overflow = urls[:DEP_PROBE_WINDOW], urls[DEP_PROBE_WINDOW:]
    if overflow:
        print(f"[deps] {len(overflow)} dependency URLs beyond probe "
              f"window ({DEP_PROBE_WINDOW}) treated as uncertain")
    verdicts = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for u, (v, _d) in zip(window, ex.map(_dep_attempt, window)):
            verdicts[u] = v
    dead_cand = [u for u in window if verdicts[u] == "dead"]
    if dead_cand:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for u, (v, _d) in zip(dead_cand, ex.map(_dep_attempt, dead_cand)):
                if v != "dead":
                    verdicts[u] = "uncertain"
    dead_urls = {u for u in window if verdicts[u] == "dead"}
    if not dead_urls:
        alive_n = sum(1 for u in window if verdicts[u] == "alive")
        print(f"[deps] {len(window)} dependency files probed: "
              f"{alive_n} alive, {len(window) - alive_n} uncertain, 0 dead")
        return out_sites
    drop_idx = set()
    for u in dead_urls:
        drop_idx.update(url_sites[u])
    kept_sites = []
    for idx, (tag, s) in enumerate(out_sites):
        if idx in drop_idx:
            dead = [u for u in dep_urls_of(s) if u in dead_urls]
            print(f"[deps-drop] {s.get('key', '?')} "
                  f"({s.get('name', '')}): dead dependency {_log_url(dead[0], 90)}")
            report[tag] = report.get(tag, 0) - 1
            continue
        kept_sites.append((tag, s))
    print(f"[deps] dropped {len(drop_idx)} sites with confirmed-dead "
          f"dependencies ({len(dead_urls)} dead files)")
    return kept_sites


# ---------------------------------------------------------------------------
# categories liveness (2026-12-02): tvbox-categories.json is the
# hand-picked subscription list shipped next to the merged product.
# Every merge run probes each entry with the same tri-state,
# two-strike philosophy as the CMS probe: a run only counts as
# failed when the URL is confirmed dead twice within the run
# (404/410, permanent DNS failure, or an HTML portal page where a
# config should be), and an entry is only REMOVED after failing in
# two consecutive runs. "uncertain" (403/429/5xx, timeouts, opaque
# bodies such as encrypted shells) never increments the counter —
# the runner's network is not the user's network. Counters live in
# categories-health.json next to the categories file.
# update.yml only commits peter_tvbox_pro.json, so when (and only
# when) this runs under GitHub Actions and something changed,
# merge.py commits the two categories files itself; locally it only
# writes them and leaves version control alone.
# MERGE_SKIP_CATEGORIES_PROBE=1 skips the probe entirely.
# ---------------------------------------------------------------------------

CATEGORIES = "tvbox-categories.json"
CATEGORIES_HEALTH = "categories-health.json"
# 本轮分类版探活摘要（run_categories_check 写入，build_evidence
# 随 probe/ 证据落仓；health 文件只在失败计数变化时才写，
# 光看它分不清「探过全活」和「没探」）
_CATEGORIES_SUMMARY = None
CATEGORIES_FAIL_LIMIT = 2
_CAT_CONFIG_SNIFF = re.compile(r"[\"'](?:sites|urls)[\"']\s*:\s*\[")


def _iri_to_uri(url):
    """Make a possibly non-ASCII subscription URL fetchable: the
    host goes through IDNA and the path/query are percent-encoded
    (existing %XX escapes are preserved). Several categories
    entries carry raw Chinese in the host or path (哈基米.png,
    宝盒接口.top, …); urllib refuses those outright, which would
    have made them un-probeable — permanently "uncertain", never
    countable as dead."""
    p = urlsplit(url)
    host = p.hostname or ""
    try:
        host = host.encode("idna").decode()
    except Exception:
        pass
    netloc = host
    if p.username:
        netloc = p.username + ((":" + p.password) if p.password
                               else "") + "@" + netloc
    try:
        port = p.port
    except ValueError:
        port = None
    if port:
        netloc += f":{port}"
    path = quote(p.path, safe="/%:@!$&'()*+,;=~")
    query = quote(p.query, safe="/?&=%:@!$'()*+,;=~")
    return urlunsplit((p.scheme, netloc, path, query, ""))


def _categories_dedupe(entries):
    """Drop later entries whose URL normalises to an earlier one.

    The same subscription can be listed twice under spellings that
    look different as raw strings — a Chinese host and its punycode
    form (宝盒接口.top vs xn--6orr3pi6g9uu.top, found listed twice
    in the 2026-12-30 audit), or a bare host with/without the root
    slash. _iri_to_uri canonicalises both, so identity is judged on
    that form; the first listing wins. Returns (kept, dropped_names).
    Pure (no network) so tests can pin the behaviour."""
    seen, kept, dropped = set(), [], []
    for e in entries:
        url = e.get("url") if isinstance(e, dict) else None
        if isinstance(url, str) and url.startswith("http"):
            key = _iri_to_uri(url)
            parts = urlsplit(key)
            if parts.path in ("", "/") and not parts.query:
                key = key.rstrip("/")
            if key in seen:
                dropped.append(str(e.get("name") or url))
                continue
            seen.add(key)
        kept.append(e)
    return kept, dropped


def _cat_body_verdict(body):
    """Classify a 200 response body for a subscription URL.
    Pure (no network) so tests can pin the behaviour."""
    if isinstance(body, (bytes, bytearray)):
        text = bytes(body).decode("utf-8", "ignore").strip()
    else:
        text = str(body).strip()
    if not text:
        return "uncertain", "empty body"
    if text.startswith("<"):
        # An HTML/XML document where a config should be: the host
        # answers, but what it serves is a portal page, not a
        # subscription (the 180189 case from the 2026-12-02 audit).
        return "dead", "html/xml body, not a config"
    obj = None
    try:
        obj = json.loads(text)
    except Exception:
        try:
            obj = load_cfg(text.encode("utf-8", "ignore"))
        except Exception:
            obj = None
    if isinstance(obj, dict) and (isinstance(obj.get("sites"), list)
                                  or isinstance(obj.get("urls"), list)):
        return "alive", "config json"
    if _CAT_CONFIG_SNIFF.search(text):
        # JSONC-flavoured configs (// comment headers, trailing
        # commas — clun / jsm style) that strict parsers reject but
        # TVBox apps accept. The portal-page case is handled by the
        # "<" branch above, so a sites/urls array key in a non-HTML
        # body means a config answered. (A false "alive" only resets
        # a failure counter — the safe direction for this list.)
        return "alive", "config-like body"
    # Opaque bodies (encrypted shells, plain-text lists) cannot be
    # judged from the runner — never count them as failures.
    return "uncertain", "opaque body"


def _cat_attempt(url):
    """One probe attempt for a subscription URL (tri-state, same
    dead-candidate rules as _cms_attempt)."""
    try:
        req = urllib.request.Request(_iri_to_uri(url), headers=UA)
        with urlopen(req, timeout=15) as r:
            # 4MB verdict cap: a 256KB cap truncated big configs
            # mid-JSON and misjudged healthy subscriptions as
            # "opaque" (dry-run find, 2026-12-02).
            body = r.read(4 << 20)
    except _BlockedURL as e:
        return "dead", f"blocked address: {e.reason}"
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return "dead", f"HTTP {e.code}"
        return "uncertain", f"HTTP {e.code}"
    except urllib.error.URLError as e:
        reason = str(getattr(e, "reason", e))
        if _dns_is_dead(reason):
            return "dead", f"DNS: {reason}"
        return "uncertain", f"URLError: {reason}"
    except Exception as e:
        return "uncertain", f"{type(e).__name__}: {e}"
    return _cat_body_verdict(body)


def update_categories_health(fails, verdicts,
                             limit=CATEGORIES_FAIL_LIMIT):
    """Pure state transition for the categories counters.
    fails: {url: consecutive failed runs}; verdicts: {url: verdict}
    covering exactly the CURRENT categories entries. Returns
    (new_fails, removed). alive clears the counter, uncertain
    leaves it untouched, dead increments it; reaching `limit`
    removes the entry (and its counter). Counters for URLs no
    longer in the categories file are pruned."""
    new_fails, removed = {}, []
    for url, verdict in verdicts.items():
        n = fails.get(url, 0)
        if verdict == "alive":
            continue
        if verdict == "dead":
            n += 1
            if n >= limit:
                removed.append(url)
                continue
        if n > 0:
            new_fails[url] = n
    return new_fails, removed


def _categories_self_commit(removed_names):
    """Commit tvbox-categories.json + categories-health.json from
    inside the Actions run (update.yml's own commit step only
    handles the merged product, and workflow files are outside
    this token's reach). Best-effort: any failure is logged and
    the merge carries on — the product is the priority."""
    import subprocess

    def git(*args):
        return subprocess.run(
            ["git", "-c", "user.name=github-actions[bot]",
             "-c",
             "user.email=github-actions[bot]@users.noreply.github.com",
             *args], capture_output=True, text=True, timeout=90)

    try:
        git("add", CATEGORIES, CATEGORIES_HEALTH)
        if git("diff", "--cached", "--quiet").returncode == 0:
            return
        if removed_names:
            msg = ("分类版验活：移除连续 "
                   f"{CATEGORIES_FAIL_LIMIT} 次验活失败的订阅："
                   + "、".join(removed_names))
        else:
            msg = "分类版验活：更新失败计数（categories-health）"
        if git("commit", "-m", msg).returncode != 0:
            print("[categories] WARNING: self-commit failed; "
                  "continuing without it", file=sys.stderr)
            return
        for _ in (1, 2, 3):
            if git("pull", "--rebase", "origin", "main").returncode == 0 \
                    and git("push").returncode == 0:
                print("[categories] self-commit pushed")
                return
            git("rebase", "--abort")
            time.sleep(10)
        print("[categories] WARNING: self-commit push failed after "
              "retries; categories changes stay uncommitted this run",
              file=sys.stderr)
    except Exception as e:
        print(f"[categories] WARNING: self-commit failed ({e}); "
              f"continuing without it", file=sys.stderr)


def run_categories_check():
    """Probe every tvbox-categories.json entry and apply the
    two-consecutive-runs removal rule. Never raises: a categories
    problem must not break the product merge."""
    try:
        with open(CATEGORIES, encoding="utf-8") as f:
            cats = json.load(f)
        entries = cats.get("urls")
        if not isinstance(entries, list):
            print("[categories] no urls list; skipping check")
            return
    except Exception as e:
        print(f"[categories] cannot read {CATEGORIES} ({e}); skipping")
        return
    # 成人守卫：分类版订阅名/地址命中成人标记整条剔除（公开零成人）
    adult_entries = [e for e in entries if isinstance(e, dict)
                     and adult_drop_reason(
                         {"name": e.get("name"), "key": "",
                          "api": e.get("url")})]
    if adult_entries:
        print(f"[categories] dropping {len(adult_entries)} adult "
              f"subscription(s): "
              f"{[e.get('name') for e in adult_entries]}")
        entries = [e for e in entries if e not in adult_entries]
        cats["urls"] = entries
        with open(CATEGORIES, "w", encoding="utf-8") as f:
            json.dump(cats, f, ensure_ascii=False, indent=2)
            f.write("\n")
    entries, dup_names = _categories_dedupe(entries)
    if dup_names:
        print(f"[categories] dropping {len(dup_names)} duplicate "
              f"subscription(s): {'、'.join(dup_names)}")
        cats["urls"] = entries
        with open(CATEGORIES, "w", encoding="utf-8") as f:
            json.dump(cats, f, ensure_ascii=False, indent=2)
            f.write("\n")
    urls = [e.get("url") for e in entries if isinstance(e, dict)]
    urls = [u for u in urls if isinstance(u, str) and u.startswith("http")]
    state = {}
    try:
        with open(CATEGORIES_HEALTH, encoding="utf-8") as f:
            loaded = json.load(f).get("fails", {})
        if isinstance(loaded, dict):
            state = {k: v for k, v in loaded.items()
                     if isinstance(v, int) and v > 0}
    except Exception:
        state = {}
    if os.environ.get("MERGE_SKIP_CATEGORIES_PROBE", "") == "1":
        print("[categories] probe skipped (MERGE_SKIP_CATEGORIES_PROBE)")
        return
    print(f"[..] probing {len(urls)} categories subscription(s)")
    verdicts = {}
    with ThreadPoolExecutor(max_workers=12) as ex:
        for u, (v, _d) in zip(urls, ex.map(_cat_attempt, urls)):
            verdicts[u] = v
    dead_cand = [u for u in urls if verdicts[u] == "dead"]
    if dead_cand:
        print(f"[..] confirming {len(dead_cand)} categories dead "
              f"candidate(s) slowly")
        with ThreadPoolExecutor(max_workers=4) as ex:
            for u, (v, _d) in zip(dead_cand,
                                  ex.map(_cat_attempt, dead_cand)):
                if v != "dead":
                    verdicts[u] = "uncertain"
    new_fails, removed = update_categories_health(state, verdicts)
    print(f"[categories] alive "
          f"{sum(1 for v in verdicts.values() if v == 'alive')}, "
          f"uncertain "
          f"{sum(1 for v in verdicts.values() if v == 'uncertain')}, "
          f"dead-confirmed "
          f"{sum(1 for v in verdicts.values() if v == 'dead')} "
          f"/ {len(urls)} probed")
    removed_names = []
    global _CATEGORIES_SUMMARY
    _name_of = {e.get("url"): str(e.get("name") or e.get("url"))
                for e in entries if isinstance(e, dict)}
    _CATEGORIES_SUMMARY = {
        "probed": len(urls),
        "alive": sum(1 for v in verdicts.values() if v == "alive"),
        "uncertain": sum(1 for v in verdicts.values()
                         if v == "uncertain"),
        "dead_confirmed": sum(1 for v in verdicts.values()
                              if v == "dead"),
        # 明细名单（2027-01-02 补：只有汇总数查不出是哪几条不确定）
        "uncertain_names": [_name_of.get(u, u) for u in urls
                            if verdicts.get(u) == "uncertain"],
        "dead_names": [_name_of.get(u, u) for u in urls
                       if verdicts.get(u) == "dead"],
        "removed": [],
    }
    if removed:
        removed_set = set(removed)
        kept_entries = []
        for e in entries:
            if isinstance(e, dict) and e.get("url") in removed_set:
                removed_names.append(str(e.get("name") or e.get("url")))
                print(f"[categories] removing {e.get('name', '')} "
                      f"({_log_url(str(e.get('url', '')))}): failed "
                      f"{CATEGORIES_FAIL_LIMIT} consecutive runs")
            else:
                kept_entries.append(e)
        cats["urls"] = kept_entries
        with open(CATEGORIES, "w", encoding="utf-8") as f:
            json.dump(cats, f, ensure_ascii=False, indent=2)
            f.write("\n")
    if _CATEGORIES_SUMMARY is not None:
        _CATEGORIES_SUMMARY["removed"] = removed_names
    # adult_entries 也算 changed：成人守卫删条目已改写分类文件，
    # 不计入则文件留未暂存改动，后续 pull --rebase 全被堵死
    # （2027-01-01 晚 Commit 步连败根因），且删条目永远落不了仓
    changed = (bool(removed) or bool(dup_names)
               or bool(adult_entries) or new_fails != state)
    if changed:
        health = {"version": 1,
                  "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                           time.gmtime()),
                  "fails": new_fails}
        tmp = CATEGORIES_HEALTH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(health, f, ensure_ascii=False, indent=2,
                      sort_keys=True)
            f.write("\n")
        os.replace(tmp, CATEGORIES_HEALTH)
        print(f"[categories] health updated: {len(new_fails)} url(s) "
              f"carrying failure counts")
    if changed and os.environ.get("GITHUB_ACTIONS") == "true":
        _categories_self_commit(removed_names)


def _write_config_atomic(path, cfg):
    """Atomically write cfg as JSON to path: temp file in the same
    directory, fsync, verify it parses back with the TVBox shape,
    then os.replace() over the target. Returns (True, "") on
    success; on any failure the previous file at path is left
    untouched and (False, reason) is returned."""
    tmp_out = path + ".tmp"
    try:
        with open(tmp_out, "w", encoding="ascii") as f:
            json.dump(cfg, f, ensure_ascii=True, indent=1)
            f.flush()
            os.fsync(f.fileno())
        with open(tmp_out, encoding="utf-8") as f:
            check = json.load(f)
        if not (isinstance(check, dict)
                and isinstance(check.get("sites"), list)
                and isinstance(check.get("parses"), list)
                and isinstance(check.get("lives"), list)):
            raise ValueError("written file failed structural check")
        os.replace(tmp_out, path)
    except Exception as e:
        try:
            if os.path.exists(tmp_out):
                os.remove(tmp_out)
        except Exception:
            pass
        return False, str(e)
    return True, ""


def build_all_config(final):
    """Content of the 总和版 (tvbox-all.json): the very structure
    this run's governance produced for the main product, mirrored
    unchanged — same batch, same round, so the two files' site /
    parse / live counts can never drift apart. Pure: returns a
    shallow copy of a dict, None for anything else."""
    if not isinstance(final, dict):
        return None
    return dict(final)


def sync_all_output(final, path=ALL_OUTPUT):
    """Write this run's product structure to the 总和版 file.
    Returns False — writing nothing — for anything that is not a
    complete merged config. main() only calls this after every
    fuse has passed, so an aborted run leaves tvbox-all at its
    previous version, exactly like the main product."""
    cfg = build_all_config(final)
    if cfg is None or not cfg.get("spider") \
            or not isinstance(cfg.get("sites"), list) \
            or not isinstance(cfg.get("parses"), list) \
            or not isinstance(cfg.get("lives"), list):
        return False
    ok, _err = _write_config_atomic(path, cfg)
    return ok


def _all_self_commit():
    """Commit tvbox-all.json from inside the Actions run
    (update.yml's own commit step only handles the merged
    product). Same best-effort pattern as
    _categories_self_commit: failures are logged, never fatal.
    Runs BEFORE the main product is written to disk, so the
    working tree is clean apart from the file being committed
    and the pull --rebase below cannot trip over the product's
    unstaged changes."""
    import subprocess

    def git(*args):
        return subprocess.run(
            ["git", "-c", "user.name=github-actions[bot]",
             "-c",
             "user.email=github-actions[bot]@users.noreply.github.com",
             *args], capture_output=True, text=True, timeout=90)

    try:
        git("add", ALL_OUTPUT)
        if git("diff", "--cached", "--quiet").returncode == 0:
            return
        if git("commit", "-m",
               "总和版每日同步：与主配置同轮同批生成").returncode != 0:
            print("[all] WARNING: self-commit failed; "
                  "continuing without it", file=sys.stderr)
            return
        for _ in (1, 2, 3):
            if git("pull", "--rebase", "origin", "main").returncode == 0 \
                    and git("push").returncode == 0:
                print("[all] self-commit pushed")
                return
            git("rebase", "--abort")
            time.sleep(10)
        print("[all] WARNING: self-commit push failed after "
              "retries; tvbox-all stays uncommitted this run",
              file=sys.stderr)
    except Exception as e:
        print(f"[all] WARNING: self-commit failed ({e}); "
              f"continuing without it", file=sys.stderr)


def sync_readme_lists(text, sites, parses, lives):
    """Regenerate README 收录内容 counts + name lists from the
    shipped product (2027-01-01 audit: heading said 爬虫 268 but
    the expanded list still held 196 stale names incl. sites
    already dropped). Pure text->text; sections whose pattern is
    absent are left untouched, so a README restructure degrades
    to no-op instead of corrupting the file."""
    if not isinstance(text, str) or not sites:
        return text
    cms = [str(s.get("name", "")) for s in sites
           if isinstance(s, dict) and s.get("type") == 1]
    spi = [str(s.get("name", "")) for s in sites
           if isinstance(s, dict) and s.get("type") == 3]
    par = [str(p.get("name", "")) for p in parses
           if isinstance(p, dict)]
    liv = [str(l.get("name", "")) for l in lives
           if isinstance(l, dict)]
    out = text
    # Summary line near the top (2027-01-02 audit: it said 采集 31 +
    # 爬虫 268 while the shipped product held 32 + 267; only the
    # 收录内容 headings below were being synced).
    out = re.sub(r"(\*\*sites（站点）\*\*：)\d+( 条)",
                 lambda m: m.group(1) + str(len(sites)) + m.group(2),
                 out, count=1)
    out = re.sub(r"(采集站（走资源站接口的）)\d+"
                 r"( 个 \+ 爬虫站（走解析规则抓取的）)\d+( 个)",
                 lambda m: (m.group(1) + str(len(cms)) + m.group(2)
                            + str(len(spi)) + m.group(3)),
                 out, count=1)
    out = re.sub(r"(\*\*parses（解析线路）\*\*：)\d+( 条)",
                 lambda m: m.group(1) + str(len(par)) + m.group(2),
                 out, count=1)
    out = re.sub(r"共 \*\*\d+ 个站点\*\*、\*\*\d+ 条解析线路\*\*、"
                 r"\*\*\d+ 个直播源\*\*",
                 f"共 **{len(sites)} 个站点**、**{len(par)} 条解析线路**、"
                 f"**{len(liv)} 个直播源**", out, count=1)
    out = re.sub(r"(### 采集站（)\d+( 个[^\n]*\n\n)[^\n]*",
                 lambda m: m.group(1) + str(len(cms)) + m.group(2)
                 + "、".join(cms), out, count=1)
    out = re.sub(r"(### 爬虫站点（)\d+( 个）\n\n<details>\n"
                 r"<summary>[^\n]*</summary>\n\n)[^\n]*",
                 lambda m: m.group(1) + str(len(spi)) + m.group(2)
                 + "、".join(spi), out, count=1)
    out = re.sub(r"(### 解析线路（)\d+( 条）\n\n)[^\n]*",
                 lambda m: m.group(1) + str(len(par)) + m.group(2)
                 + "、".join(par), out, count=1)
    out = re.sub(r"(### 直播源（)\d+( 个）\n\n)[^\n]*",
                 lambda m: m.group(1) + str(len(liv)) + m.group(2)
                 + "、".join(liv), out, count=1)
    return out


def main():
    # Categories liveness runs first and is fully insulated: it
    # must execute even on days the merge itself aborts, and it
    # must never take the merge down with it.
    try:
        run_categories_check()
    except Exception as e:
        print(f"[categories] WARNING: check failed ({e}); "
              f"continuing with the merge", file=sys.stderr)
    cfgs = []
    for tag, urls in SOURCES:
        got, got_url = None, ""
        for u in urls:
            try:
                cand = load_cfg(fetch(u))
            except Exception as e:
                print(f"[warn] {tag} fetch failed ({_log_url(u, 60)}...): {e}", file=sys.stderr)
                continue
            if not valid_cfg(cand):
                # Parses as JSON but is not a usable single config
                # (maintenance payload, multi-config index, array…):
                # fall through to the next mirror instead of counting
                # it as a source.
                print(f"[warn] {tag} unusable document from {_log_url(u, 60)}... "
                      f"(not an object with a sites list); trying next",
                      file=sys.stderr)
                continue
            got, got_url = cand, u
            break
        if got is not None:
            got["sites"] = clean_sites(got)
            cfgs.append((tag, got, got_url))
            print(f"[ok] {tag}: {len(got['sites'])} sites")
    if len(cfgs) < 3:
        print(f"[abort] only {len(cfgs)} sources fetched", file=sys.stderr)
        return 1

    # ---- probe every CMS endpoint (seed + discovered) ----
    cms_apis = {}
    cms_addr_blocked = 0
    for _, _, a in SEED_SITES:
        if lives_drop_reason(a) in ("loopback_private", "placeholder"):
            cms_addr_blocked += 1
            print(f"[cms-drop:{lives_drop_reason(a)}] seed api "
                  f"{_log_url(a)}")
            continue
        cms_apis[probe_key(a)] = a
    for _, cfg, _base in cfgs:
        for s in cfg.get("sites", []):
            if s.get("type") in (0, 1) and str(s.get("api", "")).startswith("http"):
                # Address governance BEFORE probing (2026-12-17
                # audit): a loopback/private/placeholder CMS api
                # is never probed by the runner and never shipped;
                # the site loop below drops it by the same check.
                if lives_drop_reason(s["api"]) in (
                        "loopback_private", "placeholder"):
                    cms_addr_blocked += 1
                    print(f"[cms-drop:{lives_drop_reason(s['api'])}] "
                          f"{s.get('key', '?')} ({s.get('name', '')}): "
                          f"{_log_url(s['api'])}")
                    continue
                cms_apis.setdefault(probe_key(s["api"]), s["api"])
    if cms_addr_blocked:
        print(f"[cms] {cms_addr_blocked} CMS api(s) blocked on "
              f"loopback/private/placeholder address, not probed")
    print(f"[..] probing {len(cms_apis)} CMS endpoints")
    keys = list(cms_apis.keys())
    verdicts = {}
    with ThreadPoolExecutor(max_workers=24) as ex:
        for n, (v, _d) in zip(keys, ex.map(_cms_attempt, [cms_apis[k] for k in keys])):
            verdicts[n] = v
    # Only "dead" candidates are re-probed (slowly): dropping an
    # endpoint needs two agreeing definitive answers. "uncertain"
    # endpoints are KEPT — a runner-side 403/timeout says nothing
    # about the user's network.
    dead_cand = [k for k in keys if verdicts[k] == "dead"]
    if dead_cand:
        print(f"[..] confirming {len(dead_cand)} dead candidates slowly")
        with ThreadPoolExecutor(max_workers=6) as ex:
            for n, (v, _d) in zip(dead_cand, ex.map(_cms_attempt, [cms_apis[k] for k in dead_cand])):
                if v != "dead":
                    verdicts[n] = "uncertain"
    alive = {k for k in keys if verdicts[k] == "alive"}
    kept = {k for k in keys if verdicts[k] != "dead"}
    print(f"[ok] CMS alive: {len(alive)}, uncertain kept: "
          f"{len(kept) - len(alive)}, dead dropped: "
          f"{len(keys) - len(kept)} / {len(cms_apis)} probed")

    out_sites, used_keys, seen_t3, report = [], set(), set(), {}
    collect_jar_pins(cfgs)

    def add_site(tag, s, spider):
        key = f"{tag}_{s.get('key', 'x')}"
        base, i = key, 2
        while key in used_keys:
            key = f"{base}_{i}"
            i += 1
        used_keys.add(key)
        ns = dict(s)
        ns["key"] = key
        if is_no_search_api(ns.get("api")):
            ns["searchable"] = 0
            ns["quickSearch"] = 0
        if ns.get("name"):
            ns["name"] = honest_name(ns["name"])
        inherited = False
        if ns.get("type", 0) >= 3 and not ns.get("jar") and spider:
            ns["jar"] = spider
            inherited = True
        if not govern_jar(ns, inherited=inherited):
            return False
        out_sites.append((tag, ns))
        report[tag] = report.get(tag, 0) + 1
        return True

    seen_cms = set()
    addr_dropped = 0
    for k, n, a in SEED_SITES:
        if lives_drop_reason(a) in ("loopback_private", "placeholder"):
            addr_dropped += 1
            continue
        if probe_key(a) in kept:
            # 去重登记必须等 add_site 真收下才做：先登记后收下的话，
            # 本站被 jar 治理丢弃时会把同址的合规备选一起挡死（见下）。
            seed_site = {"key": k, "name": n, "type": 1, "api": a,
                         "searchable": 0 if is_no_search_api(a) else 1,
                         "quickSearch": 0 if is_no_search_api(a) else 1,
                         "filterable": 1}
            if adult_drop_reason(seed_site):
                ADULT_DROPPED.append(n)
                continue
            if add_site("seed", seed_site, ""):
                seen_cms.add(probe_key(a))
    for tag, cfg, base in cfgs:
        spider = cfg.get("spider", "")
        if isinstance(spider, str):
            spider = resolve_rel(spider, base)
        for s in cfg.get("sites", []):
            # Resolve relative references against the URL that served
            # this config BEFORE any dedupe/identity decision, so the
            # merged output never points at files relative to a repo
            # that does not contain them.
            s = resolve_site_refs(s, base)
            t = s.get("type", 0)
            api = str(s.get("api", ""))
            if not api:
                continue
            if t in (0, 1):
                # Same address governance as type>=2 (2026-12-17
                # audit): checked on the RESOLVED api/jar that
                # would ship, before dedupe registration, so a
                # blocked copy never shadows a compliant twin.
                bad_field, bad_reason = site_addr_drop_reason(s, spider)
                if bad_reason:
                    addr_dropped += 1
                    bad_val = s.get(bad_field) or spider or ""
                    if bad_field == "ext":
                        bad_val = _ext_blocked_url(s.get("ext")) or ""
                    print(f"[site-drop:{bad_reason}] {s.get('key', '?')} "
                          f"({s.get('name', '')}): {bad_field} "
                          f"{_log_url(str(bad_val).split(';')[0])}")
                    continue
                n = probe_key(api)
                if n in seen_cms or n not in kept:
                    continue
                # 先收下再登记：add_site 可能因 jar 不合规（STRICT）丢弃
                # 本站，先登记会让低优先级源里同 CMS 的合规版本也被
                # seen_cms 挡掉，两边都没有，站点静默丢失。
                if add_site(tag, s, spider):
                    seen_cms.add(n)
            else:
                bad_field, bad_reason = site_addr_drop_reason(s, spider)
                if bad_reason:
                    addr_dropped += 1
                    bad_val = s.get(bad_field) or spider or ""
                    if bad_field == "ext":
                        bad_val = _ext_blocked_url(s.get("ext")) or ""
                    print(f"[site-drop:{bad_reason}] {s.get('key', '?')} "
                          f"({s.get('name', '')}): {bad_field} "
                          f"{_log_url(str(bad_val).split(';')[0])}")
                    continue
                sig = site_sig(s, spider)
                if sig in seen_t3:
                    continue
                # 同 CMS 路径：收下才登记，避免 jar 丢弃连带挡死备选。
                if add_site(tag, s, spider):
                    seen_t3.add(sig)
    if addr_dropped:
        print(f"[sites] dropped {addr_dropped} site(s) on "
              f"loopback/private/placeholder api or jar (all types)")

    if len(out_sites) > CAP:
        # 质量序削（非影视先削、CMS/主力品牌后削），CAP 是真上限
        out_sites, _trimmed = trim_to_cap(out_sites, report)
        _by_tag = {}
        for _tg, _nm in _trimmed:
            _by_tag[_tg] = _by_tag.get(_tg, 0) + 1
        print(f"[trim] quality-order trim dropped {len(_trimmed)} "
              f"site(s) to CAP={CAP}: {_by_tag}")

    # Dependency governance: a site whose jar / engine / rule file is
    # confirmed dead ships as a broken entry — drop it instead (the
    # MIN_SITES fuse below still guards against a mass-death day).
    if os.environ.get("MERGE_SKIP_DEP_PROBE", "") != "1":
        out_sites = govern_deps(out_sites, report)
    else:
        print("[deps] probe skipped (MERGE_SKIP_DEP_PROBE)")

    sites = [s for _, s in out_sites]
    if len(sites) < MIN_SITES:
        print(f"[abort] only {len(sites)} sites merged (< {MIN_SITES}); keeping old file", file=sys.stderr)
        return 1

    # Regression fuse: the Actions checkout leaves the previous output
    # in place; if this merge would shrink the catalogue far below it,
    # something upstream changed shape — keep the previous file.
    # Audit low-1: a previous file that EXISTS but cannot be parsed
    # must not silently disable this fuse via prev_n=0 — abort the
    # run instead (the corrupt file is left untouched either way).
    prev_n = 0
    prev_sites = []
    if os.path.exists(OUTPUT):
        try:
            with open(OUTPUT, encoding="utf-8") as f:
                prev = json.load(f)
            if not (isinstance(prev, dict)
                    and isinstance(prev.get("sites"), list)):
                raise ValueError("previous output has no sites list")
            prev_n = len(prev["sites"])
            prev_sites = prev["sites"]
        except Exception as e:
            print(f"[abort] previous {OUTPUT} exists but is unreadable "
                  f"({e}); refusing to run without the regression fuse",
                  file=sys.stderr)
            return 1
    if prev_n >= MIN_SITES and len(sites) < prev_n * 0.8:
        print(f"[abort] merged {len(sites)} sites vs previous {prev_n} "
              f"(< 80%); keeping old file", file=sys.stderr)
        return 1

    parses, seen_p = [], set()
    for _, cfg, _b in cfgs:
        for p in cfg.get("parses") if isinstance(cfg.get("parses"), list) else []:
            if not isinstance(p, dict):
                continue
            u = p.get("url", "")
            if u and u not in seen_p:
                seen_p.add(u)
                parses.append(p)
    # Audit 中2: clean FIRST, cap afterwards — cleaning drops
    # entries, and capping first meant the slots they freed were
    # never backfilled from position 41 onwards.
    parses, pstats = clean_parses(parses)
    # Probe BEFORE the cap (2026-12-02 audit): cleaning only checked
    # address shape, so 26 of 40 shipped parses were dead endpoints
    # eating the whole quota. Confirmed-dead entries are dropped
    # first and live ones beyond position 40 backfill the slots.
    parses, parprobe = govern_parses(
        parses,
        probe_enabled=os.environ.get("MERGE_SKIP_PARSES_PROBE", "") != "1")
    parses = parses[:40]
    print(f"[parses] url governance: dropped "
          f"{pstats['dropped_invalid_url'] + pstats['dropped_loopback_private'] + pstats['dropped_placeholder']} "
          f"(invalid {pstats['dropped_invalid_url']}, loopback/private "
          f"{pstats['dropped_loopback_private']}, placeholder "
          f"{pstats['dropped_placeholder']}); pseudo whitelisted "
          f"{pstats['pseudo_whitelisted']}")
    print(f"[parses] cleaned: {len(parses)} entries "
          f"(pre-cap {pstats['output']}; "
          f"type int {pstats['type_already_int']}, string->int "
          f"{pstats['type_converted']}, defaulted {pstats['type_defaulted']}; "
          f"playerType int {pstats['playerType_already_int']}, string->int "
          f"{pstats['playerType_converted']}, invalid dropped "
          f"{pstats['playerType_dropped_invalid']}; flags "
          f"{pstats['flag_entries_before']}->{pstats['flag_entries_after']} "
          f"[fixed {pstats['flag_values_fixed']}, empty dropped "
          f"{pstats['flag_entries_dropped']}, deduped "
          f"{pstats['flag_entries_deduped']}])")
    print(f"[parses] probe: {parprobe['probe_alive']} alive, "
          f"{parprobe['dropped_probe_dead']} confirmed-dead dropped, "
          f"{parprobe['probe_skipped']} skipped")

    lives_candidates, seen_l = [], set()

    def _live_key(entry):
        # Round-2 M10: dedupe on (name, unwrapped target). The same
        # playlist arrived via different proxy prefixes
        # (ghfast.top/https://... vs gh-proxy.com/https://...) and
        # exact-string dedupe kept both, burning quota slots.
        u = str(entry.get("url", ""))
        i = max(u.rfind("http://"), u.rfind("https://"))
        return (str(entry.get("name", "")), u[i:] if i > 0 else u)

    for l in SEED_LIVES:
        seen_l.add(_live_key(l))
        lives_candidates.append(l)
    for _, cfg, _b in cfgs:
        for l in cfg.get("lives") if isinstance(cfg.get("lives"), list) else []:
            if not isinstance(l, dict):
                continue
            u = l.get("url", "")
            if u and _live_key(l) not in seen_l:
                seen_l.add(_live_key(l))
                lives_candidates.append(l)
    lives_candidates = fixup_lives(lives_candidates)
    lives, lstats = govern_lives(
        lives_candidates,
        probe_enabled=os.environ.get("MERGE_SKIP_LIVES_PROBE", "") != "1")
    # Cap after filtering/probing so dead entries never eat quota.
    lives = lives[:12]  # 2026-12-30扩收：多上游种子10条+上游补2条
    print(f"[lives] governed: {lstats['input']} in -> {len(lives)} out "
          f"(invalid {lstats['dropped_invalid_url']}, loopback/private "
          f"{lstats['dropped_loopback_private']}, placeholder "
          f"{lstats['dropped_placeholder']}, probe-dead "
          f"{lstats['dropped_probe_dead']}, probe-alive "
          f"{lstats['probe_alive']}, uncertain-kept "
          f"{lstats['probe_uncertain_kept']}, probe-skipped "
          f"{lstats['probe_skipped']})")

    flags, ads = list(SEED_FLAGS), list(SEED_ADS)
    for _, cfg, _b in cfgs:
        for f in cfg.get("flags") if isinstance(cfg.get("flags"), list) else []:
            if not isinstance(f, str):
                # Audit low-9: flags are matched as strings by the
                # player; a non-string entry can never match and only
                # bloats/corrupts the list.
                print(f"[flags-drop] non-string flag skipped "
                      f"({type(f).__name__})")
                continue
            if f not in flags:
                flags.append(f)
        for a in cfg.get("ads") if isinstance(cfg.get("ads"), list) else []:
            # Round-2 M11: ads entries are domain matchers — a full
            # URL that slipped in upstream (one jar URL did) can never
            # match a request host and only bloats the list.
            a2 = str(a).strip()
            if not re.fullmatch(r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}", a2):
                print(f"[ads-drop] not a bare domain: {a2[:70]}")
                continue
            if a2 not in ads:
                ads.append(a2)

    # Global spider (round-2 M5 + NEW-1): the old code took the LAST
    # fetched source's spider — the lowest-priority source — so the
    # product's main engine silently changed hands whenever a source
    # failed or recovered, and the chosen file was never liveness-
    # probed at all. Now: walk sources in priority order, apply the
    # same jar governance as sites (http without an md5 pin is
    # unpinned code — skip), and take the first spider that is not
    # confirmed-dead as a file dependency. If every candidate is
    # confirmed dead, fall back to the first candidate (a possibly-
    # stale engine beats none) and say so loudly.
    def _dep_confirmed_dead(url):
        v, _ = _dep_attempt(url)
        if v != "dead":
            return False
        v2, _ = _dep_attempt(url)
        return v2 == "dead"

    top_spider, first_cand = "", ""
    _skip_probe = os.environ.get("MERGE_SKIP_DEP_PROBE", "") == "1"
    # Spider preference (2026-12-02 audit): the walk tries wex
    # FIRST, ahead of source priority. fm stays first for sites,
    # but its spider is a jar snapshot frozen on an image host
    # (build 2026-11-22) — as the global engine it would pin the
    # product to that snapshot forever. wex's spider URL carries
    # its build date in the path and tracks the current jar
    # (2026-11-27 at audit time). All other sources keep their
    # relative priority order (sorted() is stable).
    _spider_order = sorted(cfgs, key=lambda c: 0 if c[0] == "wex" else 1)
    for _tag, _cfg, _base in _spider_order:
        cand = _cfg.get("spider", "")
        if not isinstance(cand, str) or not cand:
            continue
        cand = resolve_rel(cand, _base)
        cbase = cand.split(";md5;")[0].strip()
        if spider_addr_blocked(cand):
            print(f"[spider] skipping {_tag}'s spider: "
                  f"loopback/private/placeholder address "
                  f"({_log_url(cbase, 70)})")
            continue
        if cbase.lower().startswith("http://") and ";md5;" not in cand:
            print(f"[spider] skipping {_tag}'s spider: http without "
                  f"md5 pin ({_log_url(cbase, 70)})")
            continue
        if not first_cand:
            first_cand = cand
        if _skip_probe or not _dep_confirmed_dead(cbase):
            top_spider = cand
            print(f"[spider] global spider from {_tag}: {_log_url(cbase, 70)}")
            break
        print(f"[spider] {_tag}'s spider confirmed dead, trying next")
    if not top_spider and first_cand:
        top_spider = first_cand
        print("[spider] WARNING: every candidate confirmed dead; "
              "falling back to the first candidate")
    # Empty-component fuse (audit 中1): a merge that lost its global
    # spider, every parse or every live entry is broken even when the
    # site count looks fine — abort instead of writing it.
    if not top_spider or not parses or not lives:
        print(f"[abort] empty component in merged result "
              f"(spider={'set' if top_spider else 'EMPTY'}, "
              f"parses={len(parses)}, lives={len(lives)}); "
              f"keeping old file", file=sys.stderr)
        return 1
    # wallpaper: 2026-11-27 应 YM 要求补上——之前一直留空，影视仓里
    # 点换壁纸会弹「当前接口不可切换背景」。图源几经更换：先用 picsum
    # 随机照片（4K 但题材太杂、被 YM 嫌丑），现换 t.mwm.moe 动漫随机
    # 壁纸——2026-11-27 实测 7 次，分辨率 2047~8000 宽，多数 2K 以上、
    # 约半数达 4K 级，每次拉取随机一张。
    final = {"spider": top_spider, "wallpaper": "https://t.mwm.moe/pc/",
             "lives": lives, "sites": sites, "parses": parses,
             "flags": flags, "ads": ads}
    # 总和版同轮双产出 (2026-12-02 治理): mirror the SAME governed
    # structure to tvbox-all.json and, in Actions, self-commit it
    # (update.yml's commit step only handles the main product).
    # This runs before the product write so the self-commit's
    # pull --rebase sees a clean tree; every fuse above has
    # already passed by this point, so an aborted run updates
    # NEITHER file. Best-effort like the categories self-commit:
    # a failure is logged loudly but must not take the product
    # down with it.
    if sync_all_output(final):
        print(f"[done] {len(sites)} sites, {len(parses)} parses, "
              f"{len(lives)} lives -> {ALL_OUTPUT} (总和版, 同批同步)")
        if os.environ.get("GITHUB_ACTIONS") == "true":
            _all_self_commit()
    else:
        print(f"[all] WARNING: sync of {ALL_OUTPUT} failed; "
              f"main product continues", file=sys.stderr)
    # Atomic write (audit high-12): write to a temp file in the same
    # directory, fsync, verify it parses back as JSON, then
    # os.replace() over the product. A crash mid-write can no longer
    # leave the subscribed product as a truncated JSON; on any
    # failure the old file stays untouched and the run errors out.
    ok, err = _write_config_atomic(OUTPUT, final)
    if not ok:
        print(f"[abort] atomic write of {OUTPUT} failed ({err}); "
              f"keeping old file", file=sys.stderr)
        return 1
    print(f"[done] {len(sites)} sites, {len(parses)} parses, {len(lives)} lives -> {OUTPUT}")
    print("[done] per source:", report)
    # 实测证据随仓（probe/）：报站数带进出名单+探活分布+降标名单
    try:
        run_date = time.strftime("%Y-%m-%d", time.gmtime())
        ev_md, ev = build_evidence(run_date, sites, prev_sites, report,
                                   verdicts, len(parses), len(lives),
                                   RENAMED_QUALITY_CLAIMS,
                                   categories=_CATEGORIES_SUMMARY,
                                   adult_dropped=ADULT_DROPPED)
        os.makedirs("probe", exist_ok=True)
        with open("probe/evidence-latest.md", "w", encoding="utf-8") as f:
            f.write(ev_md)
        with open("probe/evidence-latest.json", "w", encoding="utf-8") as f:
            json.dump(ev, f, ensure_ascii=False, indent=1)
        print(f"[evidence] probe/evidence-latest.md "
              f"(in {len(ev['in_out']['in'])}, out {len(ev['in_out']['out'])}, "
              f"renamed {len(RENAMED_QUALITY_CLAIMS)})")
    except Exception as e:
        print(f"[evidence] WARNING: evidence write failed ({e})",
              file=sys.stderr)
    # README 收录名单随成品同步（update.yml 提交步带上 README.md）；
    # 失败只告警不拦成品，名单下一轮自动追平。
    try:
        with open("README.md", encoding="utf-8") as f:
            _readme = f.read()
        _synced = sync_readme_lists(_readme, sites, parses, lives)
        if _synced != _readme:
            with open("README.md", "w", encoding="utf-8") as f:
                f.write(_synced)
            print("[readme] 收录名单已按本轮成品同步")
    except Exception as e:
        print(f"[readme] WARNING: README sync failed ({e})",
              file=sys.stderr)
    if TLS_FAILED_HOSTS:
        print(f"[tls] {len(TLS_FAILED_HOSTS)} host(s) failed TLS "
              f"verification this run (treated as failures, no "
              f"unverified retry): {sorted(TLS_FAILED_HOSTS)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
