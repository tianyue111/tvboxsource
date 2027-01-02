#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TVBox 自建聚合源 —— 自动抓取 / 合并 / 播放测速 / 每日更新

特点:
  * 纯 Python 标准库实现, 不需要 curl / pip 安装任何东西
  * 保留爬虫站(type 3/4), 但使用本仓库自带的干净 CatVodSpider JAR,
    不再引用带 wexguard/扫码广告激活的第三方加固 JAR
  * type 3 站点按 JAR 实际类名过滤, 只保留能加载的类
  * 自动过滤命中"扫码/看广告/激活/卡密/付费"等关键字的站点、直播与解析
  * 支持自动发现: 从抓到的多仓配置(storeHouse)里继续发现新的源地址
  * 真实播放测速: m3u8 -> 媒体列表 -> 下载 ts 分片 -> 计算持续速度
  * 输出 tvbox.json / tvbox_full.json / tvbox_multi.json

可在 GitHub Actions 或 Unraid(Docker) 中运行。
所有路径/行为均可用环境变量覆盖, 见下方 CONFIG 区。
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin, urlparse

# ────────────────────────────── CONFIG ──────────────────────────────
WORK_DIR = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.environ.get("OUT_DIR", WORK_DIR)
SEED_FILE = os.environ.get("SEED_FILE", os.path.join(WORK_DIR, "sources.txt"))

# 可选: Cloudflare Worker 代理, 用于突破采集站对海外 IP 的封锁, 形如 https://xxx.workers.dev
CF_PROXY = os.environ.get("CF_PROXY", "").strip()

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

TIMEOUT = int(os.environ.get("TIMEOUT", "12"))          # 抓取单个源超时(秒)
MAX_SOURCES = int(os.environ.get("MAX_SOURCES", "300"))  # 最多抓取多少源
MAX_COLLECT = int(os.environ.get("MAX_COLLECT", "80"))   # 最多对多少个采集站做播放测速
SIMPLE_LIMIT = int(os.environ.get("SIMPLE_LIMIT", "10"))  # 简洁版保留多少个站
DECOTV_FILE = os.environ.get("DECOTV_FILE", "decotv.txt")  # DecoTV Base58 配置订阅文件
DECOTV_CACHE_TIME = int(os.environ.get("DECOTV_CACHE_TIME", "7200"))
# 搜索质量检测：用无意义关键字请求 CMS 搜索接口，仍返回结果的说明接口是模糊/乱匹配，直接剔除
SEARCH_QUALITY_CHECK = os.environ.get("SEARCH_QUALITY_CHECK", "1") != "0"
NONSENSE_SEARCH_KEYWORD = os.environ.get("NONSENSE_SEARCH_KEYWORD", "zzzzqx9471vbnm")
# 猫源（CatVodOpen / 猫影视 JS 源）订阅入口：填 index.js.md5，客户端再加载同目录 index.js
CAT_TEMPLATE = os.path.join(WORK_DIR, "cat_source", "template.js")
CAT_PLACEHOLDER = "__CAT_SOURCES_PLACEHOLDER_9f3a__"
UZN_VARIANTS = [
    ("index.js", "all", False),
    ("uzn/all/index.js", "all", False),
    ("uzn/all_cn/index.js", "all", True),
    ("uzn/nonadult/index.js", "nonadult", False),
    ("uzn/nonadult_cn/index.js", "nonadult", True),
    ("uzn/adult/index.js", "adult", False),
    ("uzn/adult_cn/index.js", "adult", True),
]
WORKERS = int(os.environ.get("WORKERS", "16"))            # 并发线程数
DISCOVER = os.environ.get("DISCOVER", "1") == "1"         # 是否自动发现新源
DISCOVER_LIMIT = int(os.environ.get("DISCOVER_LIMIT", "120"))  # 自动发现新源总上限
DISCOVER_ROUNDS = int(os.environ.get("DISCOVER_ROUNDS", "2"))  # 递归发现轮数
# 每次运行后是否把真实测速后的可用源写回 sources.txt（供下一天任务作为基础）
WRITE_SOURCES = os.environ.get("WRITE_SOURCES", "1") != "0"
SOURCES_KEEP = int(os.environ.get("SOURCES_KEEP", str(MAX_SOURCES)))
# 单源真实延迟上限(ms)，<=0 表示不限制；最终仍按延迟从快到慢排序
MAX_SOURCE_LATENCY_MS = int(os.environ.get("MAX_SOURCE_LATENCY_MS", "15000"))
# 可用源太少时（例如网络异常）不覆盖 sources.txt，避免把可靠清单清空
MIN_SOURCES_KEEP = int(os.environ.get("MIN_SOURCES_KEEP", "3"))

# 置顶采集站(按关键字匹配 api 域名), 会排在最前面
PINNED = [x for x in os.environ.get("PINNED", "suoniapi.com,360zy.com").split(",") if x]

# ── 干净爬虫 JAR (CatVodSpider) ──
# 旧版会把上游配置里的 spider 字段原样合并。那个 JAR 常伪装成 .jpg;md5;xxx,
# 并用 wexguard 加固, 加载后会强制"扫码看广告才能激活"。
# 本仓库改为自带一个从公开源码编译的干净 CatVodSpider:
#   spider/custom_spider.jar   (来源/校验见 spider/README.md)
# 默认 spider 指向本仓库的 JAR, 不再引用任何第三方加固 JAR。
# type 3 站点会按 JAR 里的实际类名过滤, 不支持的类直接丢弃, 避免坏站。
SPIDER_JAR = os.path.join(WORK_DIR, "spider", "custom_spider.jar")
_ENV_SPIDER = os.environ.get("SPIDER_URL", "").strip()
if _ENV_SPIDER:
    SPIDER_URL = _ENV_SPIDER
elif os.environ.get("GITHUB_REPOSITORY"):
    _ref = os.environ.get("GITHUB_REF_NAME", "main")
    SPIDER_URL = (f"https://raw.githubusercontent.com/"
                  f"{os.environ['GITHUB_REPOSITORY']}/{_ref}/spider/custom_spider.jar")
elif os.path.exists(SPIDER_JAR):
    SPIDER_URL = "./spider/custom_spider.jar"
else:
    SPIDER_URL = ""
SPIDER_ENABLED = bool(SPIDER_URL)

# 固定首页：豆瓣推荐（热门电影/剧集/综艺/榜单）
# 只有加载干净 JAR 的配置才会插入；简洁版 tvbox.json 无 JAR，不含此首页。
HOME_SITE = {
    "key": "douban_home",
    "name": "🎬 豆瓣首页",
    "type": 3,
    "api": "csp_Douban",
    "searchable": 0,
    "quickSearch": 0,
    "filterable": 1,
    "changeable": 0,
}

# 国内 GitHub 代理前缀（只用于 *_cn.json 变体，默认文件保持 raw 地址不变）
PROXY_PREFIX = os.environ.get("PROXY_PREFIX", "https://gh-proxy.org/").strip()
if PROXY_PREFIX and not PROXY_PREFIX.endswith("/"):
    PROXY_PREFIX += "/"

_DEFAULT_TYPES = "0,1,3,4" if SPIDER_ENABLED else "0,1"
ALLOWED_TYPES = {int(x) for x in os.environ.get("ALLOWED_TYPES", _DEFAULT_TYPES).split(",")
                 if x.strip().isdigit()}
ALLOWED_TYPES &= ({0, 1, 3, 4} if SPIDER_ENABLED else {0, 1})
if not ALLOWED_TYPES:
    ALLOWED_TYPES = {0, 1, 3, 4} if SPIDER_ENABLED else {0, 1}

AD_BLOCK_DOMAINS = [x.strip().lower() for x in os.environ.get(
    "AD_BLOCK_DOMAINS", "clbug.com,moji.com,oss4liview.moji.com").split(",") if x.strip()]
AD_BLOCK_KEYWORDS = [x.strip() for x in os.environ.get(
    "AD_BLOCK_KEYWORDS",
    "扫码,扫码看,看广告,广告解锁,激活码,激活,卡密,付费,收费,打赏,公众号,加群"
).split(",") if x.strip()]

# ── 成人 / 非成人分类 ──
# 仅用于生成 tvbox_nonadult.json(非成人全部) 和 tvbox_adult.json(成人全部),
# 不影响 tvbox_full.json(全部)。分类是启发式的, 可用 ADULT_KEYWORDS 追加关键字。
ADULT_PATTERNS = [
    r"🔞", r"18\+", r"18禁", r"18av", r"18sex", r"18porn", r"18岁",
    r"18资源", r"18视频", r"181818", r"live18", r"r18", r"nsfw",
    r"成人", r"里番", r"无码", r"有码", r"番号", r"女优", r"麻豆",
    r"蜜桃", r"天美", r"果冻传媒", r"星空传媒", r"精东", r"探花",
    r"约炮", r"一夜情", r"三级片?", r"伦理片?", r"情色", r"色情",
    r"色播", r"色猫", r"色南国", r"色库", r"性爱", r"做爱", r"自慰",
    r"口交", r"淫", r"嫖", r"妓", r"黄片", r"黄网", r"裸",
    r"porn", r"pron", r"hentai", r"jable", r"javdb", r"hanime",
    r"missav", r"supjav", r"netflav", r"sukebei", r"xvideo", r"xnxx",
    r"pornhub", r"onlyfans", r"fansly", r"(?<![a-z])swag(?![a-z])",
    r"91麻豆", r"91精品", r"91porn", r"91av", r"91md", r"91自拍", r"91视频", r"91资源",
    r"(?<![a-z])av(?![a-z])", r"jav(?![a-z])", r"sex",
    r"av片", r"av网", r"av资源", r"成人av",
    r"souav", r"youav", r"owoav", r"avhub", r"avzy", r"kxgav",
    r"(?<![a-z])lav(?![a-z])",
    r"福利视频", r"福利片", r"福利影院", r"福利资源", r"肉视频",
    r"国产传媒", r"几个传媒", r"美腿丝袜", r"花活",
    r"(?<![a-z])xhm(?![a-z])", r"推特", r"clun\.top",
]
_extra_adult = os.environ.get("ADULT_KEYWORDS", "").strip()
if _extra_adult:
    ADULT_PATTERNS += [re.escape(x.strip()) for x in _extra_adult.split(",") if x.strip()]
ADULT_RE = re.compile("|".join(ADULT_PATTERNS), re.IGNORECASE)

_SSL = ssl.create_default_context()
_SSL.check_hostname = False
_SSL.verify_mode = ssl.CERT_NONE


# ────────────────────────────── HTTP ──────────────────────────────
def _proxied(url: str) -> str:
    if not CF_PROXY:
        return url
    sep = "&" if "?" in CF_PROXY else "?"
    return CF_PROXY + sep + "u=" + urllib.parse.quote(url, safe="")


def fetch(url: str, timeout: int = TIMEOUT, via_proxy: bool = False,
          max_bytes: int = 0, retries: int = 1):
    """返回 (status, body_bytes, elapsed_ms)。失败 status=0。"""
    target = _proxied(url) if via_proxy else url
    last_ms = 0
    for attempt in range(retries):
        t0 = time.perf_counter()
        try:
            req = urllib.request.Request(target, headers={
                "User-Agent": UA, "Accept": "*/*",
                "Cache-Control": "no-cache", "Pragma": "no-cache",
            })
            with urllib.request.urlopen(req, timeout=timeout, context=_SSL) as r:
                if max_bytes:
                    body = r.read(max_bytes)
                else:
                    body = r.read()
                # 处理 gzip(部分服务器无视请求头直接压缩)
                if r.headers.get("Content-Encoding") == "gzip":
                    try:
                        body = gzip.decompress(body)
                    except Exception:
                        pass
                return r.status, body, int((time.perf_counter() - t0) * 1000)
        except urllib.error.HTTPError as e:
            try:
                body = e.read()
            except Exception:
                body = b""
            return e.code, body, int((time.perf_counter() - t0) * 1000)
        except Exception:
            last_ms = int((time.perf_counter() - t0) * 1000)
            if attempt + 1 < retries:
                time.sleep(0.5)
    return 0, b"", last_ms


def download(url: str, timeout: int = 20, cap: int = 4 * 1024 * 1024):
    """下载并返回 (status, bytes, seconds)，用于分片测速。"""
    t0 = time.perf_counter()
    total = 0
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL) as r:
            status = r.status
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total >= cap:
                    break
        return status, total, time.perf_counter() - t0
    except urllib.error.HTTPError as e:
        return e.code, total, time.perf_counter() - t0
    except Exception:
        return 0, total, time.perf_counter() - t0


# ────────────────────────────── 解析工具 ──────────────────────────────
def parse_json(raw: str):
    if not raw:
        return None
    raw = raw.lstrip("\ufeff")
    raw = re.sub(r",(\s*[}\]])", r"\1", raw)
    try:
        return json.loads(raw, strict=False)
    except Exception:
        s, e = raw.find("{"), raw.rfind("}")
        if s >= 0 and e > s:
            try:
                return json.loads(raw[s:e + 1], strict=False)
            except Exception:
                pass
    return None


def _host(url: str) -> str:
    try:
        return (urlparse(str(url)).hostname or "").lower()
    except Exception:
        return ""


def is_blocked_url(url: str) -> bool:
    """域名命中广告/扫码黑名单。"""
    h = _host(url)
    if not h:
        return False
    return any(h == d or h.endswith("." + d) for d in AD_BLOCK_DOMAINS)


def is_blocked_text(*values) -> bool:
    """名称/字段里出现扫码、激活、卡密等关键字。"""
    blob = " ".join(str(v) for v in values if v).lower()
    return any(k.lower() in blob for k in AD_BLOCK_KEYWORDS)


def is_adult_item(item: dict) -> bool:
    """启发式判断站点/直播是否成人内容。"""
    if not isinstance(item, dict):
        return False
    text = " ".join(str(item.get(k, "")) for k in
                    ("key", "name", "api", "url", "ext"))
    return bool(ADULT_RE.search(text))


_GITHUB_PREFIXES = (
    "https://raw.githubusercontent.com/", "http://raw.githubusercontent.com/",
    "https://raw.github.com/", "http://raw.github.com/",
    "https://github.com/", "http://github.com/",
    "https://gist.githubusercontent.com/", "http://gist.githubusercontent.com/",
)


def proxy_github(url):
    """把 GitHub 直连地址换成国内可访问的代理地址。"""
    if not isinstance(url, str) or not url or not PROXY_PREFIX:
        return url
    url = normalize_proxy(url)
    if url.startswith(PROXY_PREFIX):
        return url
    if url.startswith(_GITHUB_PREFIXES):
        return PROXY_PREFIX + url
    return url


_PROXY_HOST_RE = re.compile(r"https?://gh-proxy\.(?:com|org)/", re.I)


def normalize_proxy(value):
    """把旧的 gh-proxy.com 代理地址统一替换成当前 PROXY_PREFIX。"""
    if not PROXY_PREFIX:
        return value
    if isinstance(value, str):
        return _PROXY_HOST_RE.sub(PROXY_PREFIX, value)
    if isinstance(value, list):
        return [normalize_proxy(x) for x in value]
    if isinstance(value, dict):
        return {k: normalize_proxy(v) for k, v in value.items()}
    return value


def proxy_deep(value):
    """递归替换 dict/list 里的 GitHub 地址。"""
    if isinstance(value, str):
        return proxy_github(value)
    if isinstance(value, list):
        return [proxy_deep(x) for x in value]
    if isinstance(value, dict):
        return {k: proxy_deep(v) for k, v in value.items()}
    return value


def to_cn_config(cfg: dict) -> dict:
    """生成国内代理版配置：spider、站点 ext、直播、解析里的 GitHub 地址全部走代理。"""
    if not isinstance(cfg, dict):
        return cfg
    out = {}
    for k, v in cfg.items():
        out[k] = proxy_github(v) if k == "spider" else proxy_deep(v)
    return out


def build_home_site() -> dict:
    """构建固定的豆瓣首页站点，ext 指向本仓库的过滤配置。"""
    site = dict(HOME_SITE)
    base = _base_url()
    site["ext"] = (base + "spider/douban.json") if base else "./spider/douban.json"
    return site


def pin_home_site(sites: list):
    """把豆瓣首页固定到站点列表第一位；不支持 Douban 类时原样返回。"""
    if not (SPIDER_ENABLED and "Douban" in SPIDER_CLASSES):
        return sites, False
    sites = [s for s in sites if s.get("api") != "csp_Douban"]
    sites.insert(0, build_home_site())
    return sites, True


def looks_like_binary_plugin(value) -> bool:
    """JAR / APK / DEX, 以及伪装成 .jpg;md5; 的可执行插件。"""
    text = str(value or "").lower()
    if not text:
        return False
    return bool(re.search(r"\.(jar|apk|dex)([?#;]|$)", text)) or ";md5;" in text


def looks_like_plugin(value) -> bool:
    """站点 ext 里可能塞入的 jar/js/apk 插件。"""
    text = str(value or "").lower()
    if not text:
        return False
    return looks_like_binary_plugin(text) or bool(re.search(r"\.js([?#;]|$)", text))


def is_ad_gated_spider(spider: str) -> bool:
    """上游 spider 是否指向需要扫码/广告激活的 JAR(或伪装 JAR)。"""
    s = str(spider or "").strip()
    if not s:
        return False
    return is_blocked_url(s) or is_blocked_text(s) or looks_like_binary_plugin(s)


def load_spider_classes(path: str):
    """从 DEX JAR 里提取 com.github.catvod.spider.* 类名。"""
    names = set()
    if not path or not os.path.exists(path):
        return names
    try:
        with zipfile.ZipFile(path) as z:
            for entry in z.namelist():
                if not entry.endswith(".dex"):
                    continue
                data = z.read(entry)
                for m in re.findall(rb"Lcom/github/catvod/spider/([A-Za-z0-9_$]+);", data):
                    names.add(m.decode("ascii", errors="ignore"))
    except Exception as e:  # noqa: BLE001
        print(f"  [warn] 读取爬虫 JAR 失败: {e}", file=sys.stderr)
    return names


SPIDER_CLASSES = load_spider_classes(SPIDER_JAR)


def spider_api_supported(api) -> bool:
    """判断 type 3 站点的 api 是否能被当前 JAR / JS 引擎加载。"""
    a = str(api or "").strip()
    if not a:
        return False
    if a.startswith("csp_"):
        cls = a[4:].split("_", 1)[0]
        return (not SPIDER_CLASSES) or cls in SPIDER_CLASSES
    low = a.lower()
    # JS/Python 爬虫由客户端引擎执行, 不依赖 JAR
    if (low.endswith(".js") or low.startswith(("js:", "py:", "hipy:", "./"))
            or low.startswith(("http://", "https://"))):
        return True
    # 纯类名
    return (not SPIDER_CLASSES) or a.split("_", 1)[0] in SPIDER_CLASSES


def sanitize_site(site: dict):
    """站点清洗: 保留 type 0/1, 以及当前干净 JAR 支持的 type 3/4。"""
    if not isinstance(site, dict):
        return None
    st = site.get("type", -1)
    if st not in ALLOWED_TYPES:
        return None
    if st in (3, 4) and not SPIDER_ENABLED:
        return None
    # 站点自带 spider/jar 字段的一律拒绝(防止绕过顶层 spider 检查)
    if is_ad_gated_spider(site.get("spider") or site.get("spiderUrl") or site.get("jar") or ""):
        return None
    api = site.get("api", "")
    if st in (0, 1) and not (isinstance(api, str) and api.startswith("http")):
        return None
    if st == 3 and not spider_api_supported(api):
        return None

    text = " ".join(str(site.get(k, "")) for k in
                    ("key", "name", "api", "ext", "jar", "spider", "spiderUrl"))
    if is_blocked_text(text) or is_blocked_url(api):
        return None

    clean = dict(site)
    for field in ("jar", "spider", "spiderUrl"):
        clean.pop(field, None)
    ext = clean.get("ext")
    if ext is not None:
        if looks_like_binary_plugin(ext) or is_blocked_url(str(ext)):
            clean.pop("ext", None)
        elif st in (0, 1) and looks_like_plugin(ext):
            # type 0/1 的 ext 只应是普通参数; 出现 .js 视为可疑插件
            clean.pop("ext", None)
    if not str(clean.get("api", "")).strip():
        return None
    return clean


def sanitize_live(live: dict):
    if not isinstance(live, dict):
        return None
    url = live.get("url", "")
    if not (isinstance(url, str) and url.startswith("http")):
        return None
    text = " ".join(str(live.get(k, "")) for k in ("name", "url", "ext"))
    if is_blocked_text(text) or is_blocked_url(url):
        return None
    clean = dict(live)
    ext = clean.get("ext")
    if ext is not None and (looks_like_binary_plugin(ext) or is_blocked_url(str(ext))):
        clean.pop("ext", None)
    return clean


def sanitize_parse(parse: dict):
    if not isinstance(parse, dict):
        return None
    url = parse.get("url", "")
    if not (isinstance(url, str) and url.startswith("http")):
        return None
    text = " ".join(str(parse.get(k, "")) for k in ("name", "url", "ext"))
    if is_blocked_text(text) or is_blocked_url(url) or looks_like_binary_plugin(url):
        return None
    clean = dict(parse)
    ext = clean.get("ext")
    if ext is not None and (looks_like_binary_plugin(ext) or is_blocked_url(str(ext))):
        clean.pop("ext", None)
    return clean


def resolve_url(base: str, path: str) -> str:
    if path.startswith("http"):
        return path
    if path.startswith("/"):
        p = urlparse(base)
        return f"{p.scheme}://{p.netloc}{path}"
    return urljoin(base, path)


def extract_m3u8(t: str):
    return re.findall(r'(https?://[^\s"\'<>#\$]+?\.m3u8[^\s"\'<>#\$]*)', t)


def get_segments(media: str, media_url: str):
    urls, lines = [], media.strip().split("\n")
    for i, line in enumerate(lines):
        if line.startswith("#EXTINF") and i + 1 < len(lines):
            nxt = lines[i + 1].strip()
            if nxt and not nxt.startswith("#"):
                urls.append(resolve_url(media_url, nxt))
    return urls


def build_url(base: str, params: str) -> str:
    return base.rstrip("/") + ("&" if "?" in base else "?") + params


# ────────────────────────────── 播放测速 ──────────────────────────────
def test_play_speed(api: str, stype: int, use_proxy: bool = False):
    """真实播放测速。返回 (首帧ms, 速度KB/s, 状态)。"""
    base = re.sub(r'[?&]ac=list.*', '', api.rstrip("/"))
    st, body, _ = fetch(build_url(base, "ac=list"), 15, via_proxy=use_proxy)
    if not body or len(body) < 50:
        return 0, 0, "列表失败"
    text = body.decode("utf-8", errors="replace")

    if stype == 0:
        vids = re.findall(r'<id>(\d+)</id>', text)[:3]
    else:
        j = parse_json(text)
        if not j:
            return 0, 0, "解析失败"
        vids = [str(v.get("vod_id")) for v in (j.get("list") or [])[:3] if v.get("vod_id")]
    if not vids:
        return 0, 0, "无ID"

    for vid in vids:
        st, detail_b, _ = fetch(build_url(base, f"ac=detail&ids={vid}"), 15, via_proxy=use_proxy)
        if not detail_b:
            continue
        detail = detail_b.decode("utf-8", errors="replace")
        m3u8s = []
        if stype == 0:
            m3u8s = extract_m3u8(detail)
        else:
            dj = parse_json(detail)
            if not dj:
                continue
            for v in (dj.get("list") or []):
                m3u8s.extend(extract_m3u8(v.get("vod_play_url", "")))
        if not m3u8s:
            continue

        for play in m3u8s[:2]:
            t0 = time.perf_counter()
            st, master_b, _ = fetch(play, 15, via_proxy=use_proxy)
            ttfb = int((time.perf_counter() - t0) * 1000)
            if not master_b:
                continue
            master = master_b.decode("utf-8", errors="replace")
            media_url = None
            if "#EXT-X-STREAM-INF" in master:
                lines = master.strip().split("\n")
                for i, line in enumerate(lines):
                    if "STREAM-INF" in line:
                        sub = lines[i + 1].strip() if i + 1 < len(lines) else ""
                        if sub and not sub.startswith("#"):
                            media_url = resolve_url(play, sub)
                            break
            elif "#EXTINF" in master:
                media_url = play
            if not media_url:
                continue

            t1 = time.perf_counter()
            st, media_b, _ = fetch(media_url, 15, via_proxy=use_proxy)
            mms = int((time.perf_counter() - t1) * 1000)
            media = media_b.decode("utf-8", errors="replace")
            if "#EXTINF" not in media:
                continue
            segs = get_segments(media, media_url)
            if not segs:
                continue

            tb, tt, ok = 0, 0.0, 0
            for s in segs[:8]:
                if ok >= 3:
                    break
                seg_url = _proxied(s) if use_proxy else s
                code, sz, dl = download(seg_url, timeout=20)
                if code and 200 <= code < 300 and sz > 1000:
                    tb += sz
                    tt += dl
                    ok += 1
            if ok >= 2 and tt > 0:
                speed = int((tb / 1024) / tt)
                return ttfb + mms, speed, "OK"
    return 0, 0, "全部失败"


def test_search_quality(api: str, use_proxy: bool = False) -> bool:
    """判断 CMS 搜索接口是否乱匹配。

    用一个不可能存在的无意义关键字请求搜索：
    - 正确接口应返回空列表；
    - 若仍返回结果，说明接口忽略/模糊拆分关键字，搜索结果会混入大量非关键字内容。
    返回 True 表示接口正常，False 表示应过滤。
    """
    base = re.sub(r'[?&]ac=list.*', '', api.rstrip("/"))
    q = urllib.parse.quote(NONSENSE_SEARCH_KEYWORD)
    url = build_url(base, f"ac=videolist&wd={q}")
    st, body, _ = fetch(url, timeout=12, via_proxy=use_proxy)
    if not body or len(body) < 20:
        return True  # 无法判断时不误杀
    text = body.decode("utf-8", errors="replace")
    data = parse_json(text)
    if isinstance(data, dict):
        items = data.get("list") or []
        return not (isinstance(items, list) and len(items) > 0)
    # XML 格式 CMS：出现 <video> 条目说明仍在返回结果
    if re.search(r"<video(?:\s|>)", text, re.I):
        return False
    return True


_SPEED_PREFIX_RE = re.compile(
    r"^\[\s*\d+(?:\.\d+)?\s*(?:ms|KB/s)[^\]]*\]\s*", re.I)


def strip_speed_prefix(name, fallback: str = "") -> str:
    """去掉名称开头的测速/延迟前缀，如 [197ms|我的]、[800KB/s|100ms|稳]。"""
    text = str(name or "").strip()
    text = _SPEED_PREFIX_RE.sub("", text).strip()
    if not text:
        text = str(fallback or "").strip()
    return text


# ────────────────────────────── 源清单 ──────────────────────────────
def load_seed(path: str):
    """支持三种格式:
       1) 每行一个 URL (# 开头为注释)
       2) 名称 + 下一行 URL
       3) [延迟] 名称 + 下一行 URL  (兼容旧版 sources.txt)
    """
    out, pending = [], ""
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8", errors="replace") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith(("http://", "https://")):
                name = strip_speed_prefix(pending) or urlparse(line).netloc
                out.append((name, line))
                pending = ""
            else:
                pending = strip_speed_prefix(line)
    # 去重保序
    seen, res = set(), []
    for n, u in out:
        if u in seen:
            continue
        seen.add(u)
        res.append((n, u))
    return res


def is_config_like(data) -> bool:
    """是否是有效 TVBox 配置（含站点/直播/解析/多仓之一）。"""
    if not isinstance(data, dict):
        return False
    for key in ("sites", "lives", "parses", "storeHouse"):
        v = data.get(key)
        if isinstance(v, list) and len(v) > 0:
            return True
    return False


def discover_from(data, source_url: str):
    """从多仓配置(storeHouse / urls / sources / repos)中发现新的源地址。"""
    found = []

    def add(name, u):
        if not isinstance(u, str):
            return
        u = u.strip()
        if not u.startswith(("http://", "https://")):
            return
        if is_blocked_url(u) or looks_like_binary_plugin(u):
            return
        nm = str(name or urlparse(u).netloc).strip() or urlparse(u).netloc
        found.append((nm, u))

    def parse_items(items):
        if not isinstance(items, list):
            return
        for item in items:
            if isinstance(item, dict):
                u = (item.get("sourceUrl") or item.get("url")
                     or item.get("configUrl") or "")
                nm = (item.get("sourceName") or item.get("name")
                      or item.get("title") or "")
                add(nm, u)
            elif isinstance(item, str):
                add("", item)

    if isinstance(data, dict):
        for key in ("storeHouse", "sources", "urls", "repos", "sourceList"):
            parse_items(data.get(key))
    elif isinstance(data, list):
        parse_items(data)
    return found


def write_sources(path: str, items, ts: str) -> bool:
    """把真实测速后的可用源按延迟从低到高写回 sources.txt（名称不显示毫秒）。"""
    if not items:
        return False
    lines = [
        f"# 自动更新于 {ts}（本文件由 update.py 真实测速后自动生成，已按延迟从快到慢排序）",
        "# 格式: 源名称，下一行 URL",
        "",
    ]
    for name, url, ms in items:
        safe_name = re.sub(r"\s+", " ", strip_speed_prefix(name)).strip()
        if not safe_name or safe_name.startswith(("http://", "https://")):
            safe_name = urlparse(url).netloc
        lines.append(safe_name)
        lines.append(url)
        lines.append("")
    content = "\n".join(lines).rstrip() + "\n"
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    os.replace(tmp, path)
    return True


# ────────────────────────────── 主流程 ──────────────────────────────
def main() -> int:
    ts = time.strftime('%Y-%m-%d %H:%M:%S')
    print(f"[{ts}] 开始更新 ...  (OUT_DIR={OUT_DIR})")
    os.makedirs(OUT_DIR, exist_ok=True)

    seed = load_seed(SEED_FILE)[:MAX_SOURCES]
    print(f"  种子源清单: {len(seed)} 个 (上限 {MAX_SOURCES})")

    # ── 1. 并发真实测延迟 + 抓取（只保留有效 TVBox 配置源） ──
    avail, discovered = [], []

    def check(item):
        name, url = item
        if is_blocked_url(url):
            return None
        st, body, ms = fetch(url, timeout=10, max_bytes=3 * 1024 * 1024, retries=2)
        if st and 200 <= st < 400 and len(body) > 20:
            data = parse_json(body.decode("utf-8", errors="replace"))
            if is_config_like(data):
                return (name, url, ms, body, data)
        return None

    def check_many(items):
        if not items:
            return
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            futs = {ex.submit(check, it): it for it in items}
            done = 0
            for fut in as_completed(futs):
                done += 1
                try:
                    r = fut.result()
                except Exception:
                    r = None
                if r:
                    avail.append(r)
                sys.stdout.write(f"\r  抓取: {done}/{len(items)}  可用:{len(avail)}")
                sys.stdout.flush()
        print()

    check_many(seed)

    # 自动发现：从多仓配置里递归收集全网新源地址，并真实抓取测速
    if DISCOVER and DISCOVER_ROUNDS > 0:
        seen_urls = {u for _, u in seed}
        total_extra = 0
        for rnd in range(DISCOVER_ROUNDS):
            for _, url, _, _, data in avail:
                discovered.extend(discover_from(data, url))
            extra = []
            for n, u in discovered:
                if u in seen_urls:
                    continue
                seen_urls.add(u)
                extra.append((n, u))
                if total_extra + len(extra) >= DISCOVER_LIMIT:
                    break
            if not extra:
                break
            total_extra += len(extra)
            print(f"  自动发现(第 {rnd + 1} 轮)新源: {len(extra)} 个, 继续真实测速 ...")
            before = len(avail)
            check_many(extra)
            if len(avail) == before:
                break

    avail.sort(key=lambda x: x[2])
    print(f"  可用配置源: {len(avail)}/{len(seed)}")

    # ── 1.1 将真实测速后的最新可用源写回 sources.txt ──
    # 这样 GitHub Actions 每天提交的 sources.txt 就是下一次任务的基础：
    # 延迟为本次真实测量值，死链/非配置源被移除，按速度从快到慢排序。
    fresh_sources = []
    seen_fresh = set()
    for name, url, ms, _, _ in avail:
        if url in seen_fresh or is_blocked_url(url):
            continue
        if MAX_SOURCE_LATENCY_MS > 0 and ms > MAX_SOURCE_LATENCY_MS:
            continue
        seen_fresh.add(url)
        fresh_sources.append((name, url, ms))
    fresh_sources = fresh_sources[:SOURCES_KEEP] if SOURCES_KEEP > 0 else fresh_sources
    if WRITE_SOURCES:
        if len(fresh_sources) >= MIN_SOURCES_KEEP:
            write_sources(SEED_FILE, fresh_sources, ts)
            print(f"  已更新源清单: {SEED_FILE} ({len(fresh_sources)} 个可用源, "
                  f"最快 {fresh_sources[0][2]}ms, 最慢 {fresh_sources[-1][2]}ms)")
        else:
            print(f"  [warn] 可用源仅 {len(fresh_sources)} 个 (<{MIN_SOURCES_KEEP})，"
                  f"保留原 {SEED_FILE} 不覆盖")

    # ── 2. 合并所有站点 ──
    all_sites, all_lives, all_parses = [], [], []
    site_keys, live_keys, parse_keys = set(), set(), set()
    collect_sources = {}  # api -> (source_name, stype)
    dropped = {"jar_type": 0, "unsupported": 0, "ad": 0, "live": 0, "parse": 0, "fuzzy": 0}
    multi_safe = set()    # 未声明 spider JAR 的源, 才允许进入多仓版

    for name, url, lat, body, data in avail:
        if not data:
            continue

        # 上游声明的 spider 只用来判断该源是否安全, 绝不写入输出
        upstream_spider = data.get("spider", "")
        before = dict(dropped)
        sites_before = len(all_sites)

        for s in (data.get("sites") or []):
            if not isinstance(s, dict):
                continue
            key = s.get("key", "")
            if not key or key in site_keys:
                continue
            st = s.get("type", -1)
            if st not in ALLOWED_TYPES:
                dropped["jar_type"] += 1
                continue
            if st == 3 and not spider_api_supported(s.get("api", "")):
                dropped["unsupported"] += 1
                continue
            clean = sanitize_site(s)
            if not clean:
                dropped["ad"] += 1
                continue
            site_keys.add(key)
            clean["name"] = strip_speed_prefix(clean.get("name"), key)
            clean["_lat"] = lat
            all_sites.append(clean)
            api = clean.get("api", "")
            if st in (0, 1) and isinstance(api, str) and api.startswith("http") \
                    and api not in collect_sources:
                collect_sources[api] = (name, st)

        for l in (data.get("lives") or []):
            clean = sanitize_live(l)
            if not clean:
                dropped["live"] += 1
                continue
            u = clean.get("url", "")
            if u in live_keys:
                continue
            live_keys.add(u)
            all_lives.append(clean)
        for p in (data.get("parses") or []):
            clean = sanitize_parse(p)
            if not clean:
                dropped["parse"] += 1
                continue
            u = clean.get("url", "")
            if u in parse_keys:
                continue
            parse_keys.add(u)
            all_parses.append(clean)

        # 多重仓版审核: 该源必须无 spider、无任何被过滤项, 且有可用内容
        if (not upstream_spider
                and dropped == before
                and (len(all_sites) > sites_before or data.get("storeHouse"))):
            multi_safe.add(url)

    # ── 2.1 搜索质量检测：剔除模糊乱匹配的 CMS 接口（如暴风资源2） ──
    if SEARCH_QUALITY_CHECK and collect_sources:
        check_apis = list(collect_sources.items())
        print(f"  搜索质量检测: {len(check_apis)} 个 CMS 接口 ...")
        bad_apis = set()

        def quality_one(api):
            for attempt in range(2):
                use_proxy = (attempt == 1 and CF_PROXY)
                if test_search_quality(api, use_proxy=use_proxy):
                    return True
                if use_proxy:
                    break
            return False

        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            futs = {ex.submit(quality_one, api): api for api, _ in check_apis}
            for fut in as_completed(futs):
                api = futs[fut]
                try:
                    ok = fut.result()
                except Exception:
                    ok = True
                if not ok:
                    bad_apis.add(api)
        if bad_apis:
            before = len(all_sites)
            all_sites = [s for s in all_sites
                         if not (s.get("type") in (0, 1) and s.get("api") in bad_apis)]
            for api in bad_apis:
                collect_sources.pop(api, None)
            dropped["fuzzy"] = before - len(all_sites)
            print(f"  过滤模糊搜索源: {len(bad_apis)} 个接口 / {dropped['fuzzy']} 个站点")
        else:
            print("  搜索质量检测: 全部正常")

    print(f"  合并: {len(all_sites)} 站点 / {len(all_lives)} 直播 / {len(all_parses)} 解析")
    print(f"  去扫码广告过滤: 丢弃 {dropped['jar_type']} 个类型不允许的站点 / "
          f"{dropped['unsupported']} 个当前 JAR 不支持的爬虫站 / "
          f"{dropped['ad']} 个命中广告关键字 / {dropped['fuzzy']} 个模糊搜索源 / "
          f"{dropped['live']} 直播 / {dropped['parse']} 解析")
    print(f"  干净爬虫 JAR: {len(SPIDER_CLASSES)} 个类, spider={SPIDER_URL or '无'}")

    # ── 3. 采集站播放测速 ──
    apis = list(collect_sources.items())[:MAX_COLLECT]
    print(f"  播放测速: 共 {len(apis)} 个采集站 (上限 {MAX_COLLECT}) ...")
    collect_results = []

    def speed_one(api, stype, src_name):
        for attempt in range(3):
            use_proxy = (attempt == 2 and CF_PROXY)
            ttfb, speed, st = test_play_speed(api, stype, use_proxy=use_proxy)
            if st == "OK":
                return (ttfb, speed, api, stype)
            if attempt < 2:
                time.sleep(1)
        return None

    with ThreadPoolExecutor(max_workers=max(4, WORKERS // 2)) as ex:
        futs = {ex.submit(speed_one, api, st, nm): api for api, (nm, st) in apis}
        done = 0
        for fut in as_completed(futs):
            done += 1
            r = fut.result()
            if r:
                collect_results.append(r)
            sys.stdout.write(f"\r  测速进度: {done}/{len(apis)}  可用:{len(collect_results)}")
            sys.stdout.flush()
    print()

    collect_results.sort(key=lambda x: (-x[1], x[0]))

    # 置顶规则
    pinned = [[] for _ in PINNED]
    rest = []
    for item in collect_results:
        api = item[2]
        placed = False
        for i, kw in enumerate(PINNED):
            if kw in api:
                pinned[i].append(item)
                placed = True
                break
        if not placed:
            rest.append(item)
    collect_results = [x for g in pinned for x in g] + rest

    speed_map = {api: (ttfb, speed) for ttfb, speed, api, _ in collect_results}
    for s in all_sites:
        api = s.get("api", "")
        if api in speed_map:
            s["_speed"] = speed_map[api][1]
            s["_speed_ttfb"] = speed_map[api][0]

    def full_sort_key(s):
        st = s.get("type", -1)
        if st in (0, 1):
            return (0, -s.get("_speed", 0), s.get("_speed_ttfb", 99999), s.get("_lat", 99999))
        return (1, 0, 0, s.get("_lat", 99999))

    all_sites.sort(key=full_sort_key)

    pinned_sites = [[] for _ in PINNED]
    other_collect, other_sites = [], []
    for s in all_sites:
        if s.get("type") not in (0, 1):
            other_sites.append(s)
            continue
        api = s.get("api", "")
        placed = False
        for i, kw in enumerate(PINNED):
            if kw in api:
                pinned_sites[i].append(s)
                placed = True
                break
        if not placed:
            other_collect.append(s)
    all_sites = [x for g in pinned_sites for x in g] + other_collect + other_sites
    for s in all_sites:
        s.pop("_lat", None)
        s.pop("_speed", None)
        s.pop("_speed_ttfb", None)

    # 固定豆瓣首页到第一位，客户端默认打开它就是热门电影/分类页面
    all_sites, home_added = pin_home_site(all_sites)
    if home_added:
        print(f"  固定首页: {HOME_SITE['name']} (csp_Douban, 热门电影/剧集/综艺/榜单)")

    # 成人 / 非成人分类（用于额外输出两个分类配置）
    adult_sites = [s for s in all_sites if is_adult_item(s)]
    nonadult_sites = [s for s in all_sites if not is_adult_item(s)]
    adult_lives = [l for l in all_lives if is_adult_item(l)]
    nonadult_lives = [l for l in all_lives if not is_adult_item(l)]
    nonadult_parses = [p for p in all_parses if not is_adult_item(p)]

    # ── 4. 全量版 tvbox_full.json ──
    # 全量版保留爬虫站(type 3/4), 但 spider 指向本仓库自带的干净 JAR,
    # 不再引用任何第三方加固 JAR, 因此不会出现"扫码看广告才能激活"。
    full_json = normalize_proxy({"spider": SPIDER_URL, "sites": all_sites,
                                "lives": all_lives, "parses": all_parses})
    _write(os.path.join(OUT_DIR, "tvbox_full.json"), full_json)
    types = {}
    for s in all_sites:
        types[s.get("type", -1)] = types.get(s.get("type", -1), 0) + 1
    print(f"  全量版: {len(all_sites)} 站点 (采集:{types.get(0,0)+types.get(1,0)} "
          f"爬虫:{types.get(3,0)+types.get(4,0)}) spider={SPIDER_URL or '未配置'}")

    # ── 4.1 非成人全部 / 成人全部 ──
    nonadult_json = normalize_proxy({"spider": SPIDER_URL, "sites": nonadult_sites,
                                     "lives": nonadult_lives, "parses": nonadult_parses})
    _write(os.path.join(OUT_DIR, "tvbox_nonadult.json"), nonadult_json)
    adult_json = normalize_proxy({"spider": SPIDER_URL, "sites": adult_sites,
                                  "lives": adult_lives, "parses": all_parses})
    _write(os.path.join(OUT_DIR, "tvbox_adult.json"), adult_json)
    print(f"  非成人全部: {len(nonadult_sites)} 站点 / {len(nonadult_lives)} 直播")
    print(f"  成人全部: {len(adult_sites)} 站点 / {len(adult_lives)} 直播")

    # ── 5. 多仓版 tvbox_multi.json ──
    # 先放本仓库自己的两个配置(含干净爬虫), 再放未声明 spider JAR 的上游源
    base = _base_url()
    store = []
    if base:
        store.extend([
            {"sourceName": "全部(含干净爬虫)", "sourceUrl": base + "tvbox_full.json"},
            {"sourceName": "非成人全部", "sourceUrl": base + "tvbox_nonadult.json"},
            {"sourceName": "成人全部", "sourceUrl": base + "tvbox_adult.json"},
            {"sourceName": "简洁版(无爬虫)", "sourceUrl": base + "tvbox.json"},
        ])
    pinned_repos = set()
    for api_key, (src_name, _) in collect_sources.items():
        for kw in PINNED:
            if kw in api_key:
                pinned_repos.add(src_name)
    safe_avail = [(n, u, l) for n, u, l, _, _ in avail
                  if u in multi_safe and not is_blocked_url(u)]
    pa = [x for x in safe_avail if x[0] in pinned_repos]
    oa = [x for x in safe_avail if x[0] not in pinned_repos]
    store += [{"sourceName": strip_speed_prefix(name, urlparse(url).netloc), "sourceUrl": url}
              for name, url, lat in pa + oa]
    multi = normalize_proxy({"storeHouse": store})
    _write(os.path.join(OUT_DIR, "tvbox_multi.json"), multi)
    print(f"  多仓版: {len(store)} 个仓库 (含本仓库干净爬虫配置)")

    # ── 6. 简洁版 tvbox.json ──
    collect_sites = []
    for ttfb, speed, api, stype in collect_results[:SIMPLE_LIMIT]:
        clean_name = api.split("/")[2] if "//" in api else api
        for s in all_sites:
            if s.get("api") == api:
                clean_name = strip_speed_prefix(s.get("name"), clean_name)
                break
        collect_sites.append({
            "key": clean_name,
            "name": clean_name,
            "type": stype, "api": api,
            "searchable": 1, "quickSearch": 1, "filterable": 0,
        })
    simple = normalize_proxy({"spider": "", "sites": collect_sites, "lives": [], "parses": []})
    _write(os.path.join(OUT_DIR, "tvbox.json"), simple)
    print(f"  简洁版: {len(collect_sites)}/{SIMPLE_LIMIT} 站 (共 {len(collect_results)} 个可用)")
    for i, (ttfb, speed, api, _) in enumerate(collect_results[:SIMPLE_LIMIT], 1):
        host = api.split("/")[2] if "//" in api else api
        print(f"    #{i} [{speed}KB/s|{ttfb}ms] {host}")

    # ── 6.1 国内代理版 (*_cn.json) ──
    # 默认文件保持 GitHub raw 地址；CN 版把 spider、站点 ext、直播、解析里的
    # GitHub 地址全部换成 PROXY_PREFIX，供无法直连 GitHub 的网络使用。
    cn_simple = to_cn_config(simple)
    cn_full = to_cn_config(full_json)
    cn_nonadult = to_cn_config(nonadult_json)
    cn_adult = to_cn_config(adult_json)
    _write(os.path.join(OUT_DIR, "tvbox_cn.json"), cn_simple)
    _write(os.path.join(OUT_DIR, "tvbox_full_cn.json"), cn_full)
    _write(os.path.join(OUT_DIR, "tvbox_nonadult_cn.json"), cn_nonadult)
    _write(os.path.join(OUT_DIR, "tvbox_adult_cn.json"), cn_adult)

    # 多仓版 CN：指向 *_cn.json，而不是 raw 版
    cn_map = {}
    if base:
        for raw_name, cn_name in (
            ("tvbox_full.json", "tvbox_full_cn.json"),
            ("tvbox_nonadult.json", "tvbox_nonadult_cn.json"),
            ("tvbox_adult.json", "tvbox_adult_cn.json"),
            ("tvbox.json", "tvbox_cn.json"),
        ):
            cn_map[base + raw_name] = base + cn_name
    cn_store = []
    for item in store:
        u = item.get("sourceUrl", "")
        cn_store.append({
            "sourceName": item.get("sourceName", ""),
            "sourceUrl": proxy_github(cn_map.get(u, u)),
        })
    multi_cn = {"storeHouse": cn_store}
    _write(os.path.join(OUT_DIR, "tvbox_multi_cn.json"), multi_cn)
    print(f"  国内代理版: 5 个文件 (代理前缀 {PROXY_PREFIX or '未启用'})")

    # ── 6.2 DecoTV 订阅配置（Base58 编码） ──
    # 三种分类（all / 非成人 / 成人）均包含点播 api_site 与直播 lives，
    # 同时输出 raw 版与 gh 代理版 *_cn.txt。
    decotv_variants = [
        (DECOTV_FILE, all_sites, all_lives),
        ("decotv_full.txt", all_sites, all_lives),
        ("decotv_nonadult.txt", nonadult_sites, nonadult_lives),
        ("decotv_adult.txt", adult_sites, adult_lives),
    ]
    decotv_cfgs = {}
    decotv_urls = {}
    for fname, sites_sub, lives_sub in decotv_variants:
        cfg = build_decotv_config(sites_sub, lives_sub, DECOTV_CACHE_TIME)
        decotv_cfgs[fname] = cfg
        _write_base58(os.path.join(OUT_DIR, fname), cfg)
        cn_name = fname[:-4] + "_cn.txt"
        _write_base58(os.path.join(OUT_DIR, cn_name), to_cn_config(cfg))
        raw_url = (base + fname) if base else ""
        decotv_urls[fname] = {"raw": raw_url,
                              "cn": proxy_github(raw_url) if raw_url else ""}
    decotv_cfg = decotv_cfgs[DECOTV_FILE]
    decotv_raw_url = decotv_urls[DECOTV_FILE]["raw"]
    decotv_cn_url = decotv_urls[DECOTV_FILE]["cn"]
    print(f"  DecoTV 订阅: 全部 {len(decotv_cfgs['decotv_full.txt']['api_site'])} 站点/"
          f"{len(decotv_cfgs['decotv_full.txt'].get('lives', {}))} 直播 / "
          f"非成人 {len(decotv_cfgs['decotv_nonadult.txt']['api_site'])} 站点/"
          f"{len(decotv_cfgs['decotv_nonadult.txt'].get('lives', {}))} 直播 / "
          f"成人 {len(decotv_cfgs['decotv_adult.txt']['api_site'])} 站点/"
          f"{len(decotv_cfgs['decotv_adult.txt'].get('lives', {}))} 直播 (raw + gh 代理版)")

    # ── 6.3 uzVideo 订阅源（all-in-one，同时包含 vod 与 live） ──
    # 输出 raw + gh 代理版（*_cn.json），三种分类都同时含点播与直播。
    uz_outputs = {}
    for fname, mode in (
        ("uzvideo.json", "all"),
        ("uzvideo_full.json", "all"),
        ("uzvideo_nonadult.json", "nonadult"),
        ("uzvideo_adult.json", "adult"),
    ):
        cfg = build_uzvideo_config(all_sites, all_lives, mode)
        uz_outputs[fname] = cfg
        _write(os.path.join(OUT_DIR, fname), normalize_proxy(cfg))
        cn_name = fname[:-5] + "_cn.json"
        _write(os.path.join(OUT_DIR, cn_name), proxy_deep(cfg))
    print(f"  uzVideo 订阅: 全部 {len(uz_outputs['uzvideo_full.json']['vod'])} 站点/"
          f"{len(uz_outputs['uzvideo_full.json']['live'])} 直播 / "
          f"非成人 {len(uz_outputs['uzvideo_nonadult.json']['vod'])} 站点/"
          f"{len(uz_outputs['uzvideo_nonadult.json']['live'])} 直播 / "
          f"成人 {len(uz_outputs['uzvideo_adult.json']['vod'])} 站点/"
          f"{len(uz_outputs['uzvideo_adult.json']['live'])} 直播 (raw + gh 代理版)")

    # ── 6.4 猫源（CatVodOpen / 猫影视 JS 源）订阅格式 ──
    # 客户端订阅地址填 index.js.md5，读取 md5 后再加载同目录 index.js。
    cat_template = ""
    if os.path.exists(CAT_TEMPLATE):
        with open(CAT_TEMPLATE, encoding="utf-8") as f:
            cat_template = f.read()
    uzn_counts = {}
    if cat_template and CAT_PLACEHOLDER in cat_template:
        for relpath, mode, use_cn in UZN_VARIANTS:
            sources = build_cat_sources(all_sites, mode)
            if use_cn:
                sources = proxy_deep(sources)
            write_cat_bundle(OUT_DIR, relpath, cat_template, sources)
            uzn_counts[relpath] = len(sources)
        print(f"  猫源订阅(index.js.md5): 全部 {uzn_counts['index.js']} / "
              f"非成人 {uzn_counts['uzn/nonadult/index.js']} / "
              f"成人 {uzn_counts['uzn/adult/index.js']} (raw + gh 代理版)")
    else:
        print("  [warn] 缺少猫源源模板 cat_source/template.js，跳过 index.js.md5 生成")

    # ── 7. 元数据 + 落地页 ──
    uzn_urls = {}
    for relpath, mode, use_cn in UZN_VARIANTS:
        url = (base + relpath + ".md5") if base else ""
        key = relpath.replace("/index.js", "") if relpath != "index.js" else "root"
        uzn_urls[key] = {"raw": url, "cn": proxy_github(url) if url else ""}
    meta = {"updated": ts, "sources_available": len(avail),
            "collect_available": len(collect_results),
            "sites_full": len(all_sites), "spider": SPIDER_URL,
            "homepage": HOME_SITE["name"] if home_added else "",
            "spider_cn": proxy_github(SPIDER_URL),
            "proxy_prefix": PROXY_PREFIX,
            "spider_kind": "clean-catvodspider",
            "spider_classes": len(SPIDER_CLASSES),
            "sites_nonadult": len(nonadult_sites),
            "sites_adult": len(adult_sites),
            "lives_nonadult": len(nonadult_lives),
            "lives_adult": len(adult_lives),
            "decotv_file": DECOTV_FILE,
            "decotv_url": decotv_raw_url,
            "decotv_cn_url": decotv_cn_url,
            "decotv_urls": decotv_urls,
            "decotv_sites": len(decotv_cfg["api_site"]),
            "decotv_lives": len(decotv_cfg.get("lives", {})),
            "decotv_encoding": "base58",
            "decotv_format": "decotv-config-json",
            "uzvideo_format": "uzvideo-aio-json",
            "uzvideo_lives_full": len(uz_outputs["uzvideo_full.json"]["live"]),
            "uzvideo_lives_nonadult": len(uz_outputs["uzvideo_nonadult.json"]["live"]),
            "uzvideo_lives_adult": len(uz_outputs["uzvideo_adult.json"]["live"]),
            "uzvideo_url": (base + "uzvideo.json") if base else "",
            "uzvideo_cn_url": proxy_github(base + "uzvideo.json") if base else "",
            "uzvideo_full_url": (base + "uzvideo_full.json") if base else "",
            "uzvideo_full_cn_url": proxy_github(base + "uzvideo_full.json") if base else "",
            "uzvideo_nonadult_url": (base + "uzvideo_nonadult.json") if base else "",
            "uzvideo_nonadult_cn_url": proxy_github(base + "uzvideo_nonadult.json") if base else "",
            "uzvideo_adult_url": (base + "uzvideo_adult.json") if base else "",
            "uzvideo_adult_cn_url": proxy_github(base + "uzvideo_adult.json") if base else "",
            "uzvideo_sites_full": len(uz_outputs["uzvideo_full.json"]["vod"]),
            "uzvideo_sites_nonadult": len(uz_outputs["uzvideo_nonadult.json"]["vod"]),
            "uzvideo_sites_adult": len(uz_outputs["uzvideo_adult.json"]["vod"]),
            "uzn_format": "catvodopen-index.js.md5",
            "uzn_urls": uzn_urls,
            "uzn_sites_full": uzn_counts.get("index.js", 0),
            "uzn_sites_nonadult": uzn_counts.get("uzn/nonadult/index.js", 0),
            "uzn_sites_adult": uzn_counts.get("uzn/adult/index.js", 0),
            "unsupported_spider_sites_removed": dropped["unsupported"],
            "disallowed_type_sites_removed": dropped["jar_type"],
            "ad_keyword_sites_removed": dropped["ad"],
            "fuzzy_search_sites_removed": dropped["fuzzy"]}
    _write(os.path.join(OUT_DIR, "status.json"), meta)
    _write(os.path.join(OUT_DIR, "status_cn.json"), to_cn_config(meta))
    _write_index(OUT_DIR, meta)

    print(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] 更新完成!")
    return 0


def _write(path: str, obj) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58encode(data: bytes) -> str:
    """Bitcoin Base58 编码（与 DecoTV 使用的 bs58 兼容）。"""
    if not data:
        return ""
    n = int.from_bytes(data, "big")
    out = []
    while n > 0:
        n, rem = divmod(n, 58)
        out.append(_B58_ALPHABET[rem])
    pad = 0
    for b in data:
        if b == 0:
            pad += 1
        else:
            break
    return ("1" * pad) + "".join(reversed(out))


def _write_base58(path: str, obj) -> None:
    """把 JSON 用 Base58 编码后写入文件；文件里不能有任何换行/空白，否则 bs58 解码失败。"""
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    encoded = b58encode(raw)
    with open(path, "w", encoding="ascii", newline="") as f:
        f.write(encoded)


def _unique_slug(raw, used: set, fallback: str = "site") -> str:
    """生成 DecoTV 要求的唯一 key（小写字母/数字）。"""
    base = re.sub(r"[^a-z0-9]", "", str(raw or "").lower())[:32]
    if not base:
        base = re.sub(r"[^a-z0-9]", "", str(fallback or "").lower())[:32]
    if not base:
        base = "site"
    key, i = base, 2
    while key in used:
        suffix = str(i)
        key = base[:max(1, 32 - len(suffix))] + suffix
        i += 1
    used.add(key)
    return key


def _collect_cms_sources(sites):
    """收集去重且顺序稳定的 CMS 源列表（供 DecoTV / uzVideo 复用）。"""
    candidates = {}
    for s in sites:
        if not isinstance(s, dict) or s.get("type") not in (0, 1):
            continue
        api = str(s.get("api", "")).strip()
        if not api.startswith(("http://", "https://")):
            continue
        name = strip_speed_prefix(s.get("name")) or _host(api) or api
        sig = (str(s.get("key", "")), name, api)
        prev = candidates.get(api)
        if prev is None or sig < prev[0]:
            candidates[api] = (sig, s, name)

    entries = []
    used_keys = set()
    for api in sorted(candidates, key=lambda u: candidates[u][0]):
        _, s, name = candidates[api]
        key = _unique_slug(s.get("key") or _host(api), used_keys, _host(api) or "site")
        detail = s.get("detail")
        if not (isinstance(detail, str) and detail.startswith(("http://", "https://"))):
            detail = ""
        entries.append({
            "key": key,
            "api": api,
            "name": name,
            "is_adult": is_adult_item(s),
            "detail": detail,
        })
    return entries


def build_decotv_config(sites, lives, cache_time: int = 7200) -> dict:
    """从已过滤的 TVBox 站点/直播生成 DecoTV 订阅配置（api_site + lives）。

    名称保持稳定：不使用会每天变化的测速结果前缀，直接使用清洗后的源名称。
    同一 API 有多个候选时按 (源key, 名称, API) 排序选择，结果与测速排序无关。
    """
    api_site = {}
    for e in _collect_cms_sources(sites):
        item = {"api": e["api"], "name": e["name"]}
        if e["is_adult"]:
            item["is_adult"] = True
        if e["detail"]:
            item["detail"] = e["detail"]
        api_site[e["key"]] = item

    decotv_lives = {}
    used_live_keys = set()
    seen_live_urls = set()
    for live in lives:
        if not isinstance(live, dict):
            continue
        url = str(live.get("url", "")).strip()
        if not url.startswith(("http://", "https://")) or url in seen_live_urls:
            continue
        seen_live_urls.add(url)
        name = str(live.get("name") or _host(url) or "直播").strip()
        key = _unique_slug(live.get("key") or _host(url) or name, used_live_keys,
                           _host(url) or "live")
        item = {"name": name, "url": url}
        for field in ("ua", "epg"):
            val = live.get(field)
            if isinstance(val, str) and val.strip():
                item[field] = val.strip()
        decotv_lives[key] = item

    cfg = {"cache_time": cache_time, "api_site": api_site}
    if decotv_lives:
        cfg["lives"] = decotv_lives
    return cfg


def build_cat_sources(sites, mode: str = "all") -> list:
    """生成猫源/CatVodOpen index.js 内置的 CMS 源列表。"""
    entries = _collect_cms_sources(sites)
    if mode == "nonadult":
        entries = [e for e in entries if not e["is_adult"]]
    elif mode == "adult":
        entries = [e for e in entries if e["is_adult"]]
    out = []
    for e in entries:
        name = e["name"]
        if e["is_adult"] and "🔞" not in name and "18+" not in name:
            name = f"🔞 {name}"
        out.append({"key": e["key"], "name": name, "api": e["api"]})
    return out


def write_cat_bundle(out_dir: str, relpath: str, template: str, sources: list) -> None:
    """注入源列表生成 index.js，并写入同目录 index.js.md5。"""
    raw = json.dumps(sources, ensure_ascii=False, separators=(",", ":"))
    escaped = raw.replace("\\", "\\\\").replace("'", "\\'").replace('"', '\\"')
    js = template.replace(CAT_PLACEHOLDER, escaped)
    path = os.path.join(out_dir, relpath)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(js)
    md5 = hashlib.md5(js.encode("utf-8")).hexdigest()
    with open(path + ".md5", "w", encoding="ascii", newline="") as f:
        f.write(md5)


def build_uzvideo_config(sites, lives, mode: str = "all") -> dict:
    """生成 uzVideo all-in-one 订阅配置，同时包含点播 vod 与直播 live。

    mode: all / nonadult / adult
    """
    entries = _collect_cms_sources(sites)
    if mode == "nonadult":
        entries = [e for e in entries if not e["is_adult"]]
    elif mode == "adult":
        entries = [e for e in entries if e["is_adult"]]

    vod = []
    for e in entries:
        name = e["name"]
        if e["is_adult"] and "🔞" not in name and "18+" not in name:
            name = f"🔞 {name}"
        item = {"api": e["api"], "name": name, "type": 0}
        if e["is_adult"]:
            item["isLock"] = True
            item["noHistory"] = True
        vod.append(item)

    live_entries = []
    seen_urls = set()
    for l in lives:
        if not isinstance(l, dict):
            continue
        url = str(l.get("url", "")).strip()
        if not url.startswith(("http://", "https://")) or url in seen_urls:
            continue
        seen_urls.add(url)
        is_adult = is_adult_item(l)
        if mode == "nonadult" and is_adult:
            continue
        if mode == "adult" and not is_adult:
            continue
        name = strip_speed_prefix(l.get("name"), _host(url) or "直播")
        if is_adult and "🔞" not in name and "18+" not in name:
            name = f"🔞 {name}"
        item = {"name": name, "api": url, "type": 10}
        live_entries.append(item)

    return {
        "panTools": [],
        "danMu": [],
        "recommend": [],
        "live": live_entries,
        "vod": vod,
    }


def _base_url() -> str:
    if os.environ.get("PUBLIC_BASE"):
        return os.environ["PUBLIC_BASE"].rstrip("/") + "/"
    repo = os.environ.get("GITHUB_REPOSITORY")
    if repo:
        ref = os.environ.get("GITHUB_REF_NAME", "main")
        return f"https://raw.githubusercontent.com/{repo}/{ref}/"
    return ""


def _write_index(out_dir: str, meta: dict) -> None:
    base = _base_url()
    def link(f):
        return f'<a href="{base}{f}">{f}</a>'
    def plink(f):
        return f'<a href="{proxy_github(base + f)}">{f}</a>'
    html = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>TVBox 自建源</title>
<style>body{{font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;
max-width:760px;margin:40px auto;padding:0 16px;line-height:1.7;color:#1f2937}}
h1{{font-size:1.6rem}} code,pre{{background:#f3f4f6;border-radius:6px}}
code{{padding:2px 6px}} pre{{padding:12px;overflow:auto}}
.badge{{display:inline-block;background:#eef2ff;color:#4338ca;border-radius:999px;
padding:2px 10px;font-size:.8rem;margin-right:6px}}</style></head><body>
<h1>📺 TVBox 自建聚合源</h1>
<p><span class="badge">更新于 {meta['updated']}</span>
<span class="badge">可用源 {meta['sources_available']}</span>
<span class="badge">全量站点 {meta['sites_full']}</span>
<span class="badge">非成人 {meta.get('sites_nonadult', 0)} / 成人 {meta.get('sites_adult', 0)}</span>
<span class="badge">干净爬虫 / 无扫码广告</span></p>
<ul>
  <li><b>简洁版</b>(推荐): {link('tvbox.json')}</li>
  <li><b>全部</b>(含爬虫): {link('tvbox_full.json')}</li>
  <li><b>非成人全部</b>: {link('tvbox_nonadult.json')}</li>
  <li><b>成人全部</b>: {link('tvbox_adult.json')}</li>
  <li><b>多仓版</b>: {link('tvbox_multi.json')}</li>
  <li>状态: {link('status.json')}</li>
</ul>
<h2>国内代理版（无法直连 GitHub 时用）</h2>
<ul>
  <li><b>简洁版</b>: {plink('tvbox_cn.json')}</li>
  <li><b>全部</b>(含爬虫): {plink('tvbox_full_cn.json')}</li>
  <li><b>非成人全部</b>: {plink('tvbox_nonadult_cn.json')}</li>
  <li><b>成人全部</b>: {plink('tvbox_adult_cn.json')}</li>
  <li><b>多仓版</b>: {plink('tvbox_multi_cn.json')}</li>
</ul>
<h2>DecoTV 配置订阅（JSON + Base58，含点播+直播）</h2>
<ul>
  <li><b>全部</b>: {link('decotv_full.txt')} / gh代理: {plink('decotv_full_cn.txt')}</li>
  <li><b>非成人</b>: {link('decotv_nonadult.txt')} / gh代理: {plink('decotv_nonadult_cn.txt')}</li>
  <li><b>成人</b>: {link('decotv_adult.txt')} / gh代理: {plink('decotv_adult_cn.txt')}</li>
</ul>
<p>使用方式：DecoTV 后台 → 配置文件/配置订阅，把上面的 gh 代理地址填入订阅 URL 即可。</p>
<h2>uzVideo 订阅源（all-in-one，含点播+直播）</h2>
<ul>
  <li><b>全部</b>: {link('uzvideo_full.json')} / gh代理: {plink('uzvideo_full_cn.json')}</li>
  <li><b>非成人</b>: {link('uzvideo_nonadult.json')} / gh代理: {plink('uzvideo_nonadult_cn.json')}</li>
  <li><b>成人</b>: {link('uzvideo_adult.json')} / gh代理: {plink('uzvideo_adult_cn.json')}</li>
</ul>
<p>使用方式：uz影视 → 设置 → 数据管理 → 订阅 → +，填入上面的地址即可。</p>
<h2>猫源 / CatVodOpen 订阅（index.js.md5）</h2>
<ul>
  <li><b>全部 raw</b>: {plink('index.js.md5')}</li>
  <li><b>全部 gh代理</b>: {plink('uzn/all_cn/index.js.md5')}</li>
  <li><b>非成人 raw</b>: {plink('uzn/nonadult/index.js.md5')} / gh代理: {plink('uzn/nonadult_cn/index.js.md5')}</li>
  <li><b>成人 raw</b>: {plink('uzn/adult/index.js.md5')} / gh代理: {plink('uzn/adult_cn/index.js.md5')}</li>
</ul>
<p>使用方式：在客户端的订阅/配置地址中填入上面以 <code>index.js.md5</code> 结尾的链接。</p>
<p>代理前缀：{PROXY_PREFIX or '未启用'}</p>
<p>把上面地址复制到 TVBox / 影视仓 / 丰米(FongMi) 的配置地址即可。</p>
</body></html>"""
    with open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(html)


if __name__ == "__main__":
    sys.exit(main())
