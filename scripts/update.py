#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TVBox 配置自动聚合脚本
- 从 config/sources.json 读源列表
- 主线+备用多地址尝试，自动中文域名 punycode
- 校验为合法 TVBox 配置（含 sites/spiders/lives）
- 自动修复 ext 字符串 -> 对象（FongMi 新版要求）
- 每个源存 output/<id>.json
- 聚合 output/config.json（单仓，FongMi 直接填这个）
- 状态写回 README
"""
import datetime
import json
import os
import random
import re
import signal
import subprocess
import sys
import time
import urllib.parse

try:
    import requests
except ImportError:
    subprocess.check_call([sys.executable, "-m", "pip", "install", "requests", "-q"])
    import requests
try:
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except Exception:
    pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.path.join(ROOT, "config", "sources.json")
OUTPUT_DIR = os.path.join(ROOT, "output")
# 单源干净副本放子目录，避免把 output 根目录弄得像垃圾场
SOURCES_DIR = os.path.join(OUTPUT_DIR, "_sources")
os.makedirs(OUTPUT_DIR, exist_ok=True)
os.makedirs(SOURCES_DIR, exist_ok=True)

USER_AGENT = "Mozilla/5.0"
# 直播源（央视+卫视）探测最慢：卫视要逐个真抓 TS 分片，境外机房还常超时。
# 所以直播改成每周刷新一次，其余日子沿用现有的 cctv_live.txt，只更新点播。
# 环境变量 REFRESH_LIVE=1 才真正重抓；工作流在周一（北京时间）自动设 1。
REFRESH_LIVE = os.environ.get("REFRESH_LIVE", "1").strip() == "1"

# 开源公开（FTA）频道：iptv-org 社区公开切片，Unlicense/CC0，只收录免费公开信号。
# 国内相关切片镜像到本仓库 Pages（fta_cn.m3u），新闻切片直连官方源；境外流受地域限制，可用性随网络。
FTA_BASE = "https://iptv-org.github.io/iptv"
FTA_CN_FEED = f"{FTA_BASE}/countries/cn.m3u"
# 2026-11-26 按要求撤下「公开FTA·国内」「公开FTA·新闻」，直播只保留抓取台
FTA_LIVES = []

SOURCE_MAX = 300      # 单个聚合源最多取多少站，防止异常源撑爆配置
LITE_MAX = 80         # 精简版保留多少站

TIMEOUT = 15
MAX_RETRIES = 2
SITE_PROBE_TIMEOUT = 6      # 单次探测超时（境外机房到国内 CDN 慢，4 秒会误杀）
SITE_PROBE_WORKERS = 24     # 并发探测线程数
UNKNOWN_MAX = 220           # 探测超时但保留的站点上限

# ---- 全局耗时预算 ----
# 境外 runner 到国内源大面积超时，单条探测最坏 20 秒以上，负载高时会拖过 30 分钟
# 被 workflow 超时直接杀掉，导致整轮产物全部丢失、仓库不更新。
# 到点就停止剩余重探测，用「未实测」兜底保留，保证每轮都能收尾落盘。
UPDATE_BUDGET_SEC = int(os.environ.get("UPDATE_BUDGET_SEC", "780"))  # 13 分钟
_T0 = time.time()


def _left_sec():
    return UPDATE_BUDGET_SEC - (time.time() - _T0)


def _tight(margin=60):
    """剩余预算不足 margin 秒返回 True，调用方跳过重探测、改走未实测兜底。"""
    return _left_sec() < margin


_BUDGET_STOP = {"hit": False}


def _stage(name, t0):
    print("[time] %-10s %5.1fs（累计 %5.1fs）" % (name, time.time() - t0, time.time() - _T0), flush=True)


def _pool_run(fn, items, workers, stage_timeout, label=""):
    """并发跑 fn，stage_timeout 秒内没跑完的任务直接放弃，主线程不再等待。

    纯 Python 超时（不依赖 SIGALRM）：线程池等待在 condition 上，信号不一定能
    及时打断阻塞中的 worker；这里用 wait(timeout) + shutdown(wait=False) 保证阶段
    一定在 stage_timeout 内返回，已完成的结果照常保留，未完成的丢给兜底逻辑。
    """
    from concurrent.futures import ThreadPoolExecutor, wait
    items = list(items)
    if not items:
        return []
    ex = ThreadPoolExecutor(max_workers=workers)
    fs = {ex.submit(fn, it): it for it in items}
    done, not_done = wait(fs, timeout=stage_timeout, return_when="ALL_COMPLETED")
    out = []
    for f in done:
        try:
            r = f.result()
            if r is not None:
                out.append(r)
        except Exception:
            pass
    if not_done:
        print("[budget] %s 阶段超时 %ds：放弃 %d 个未完成任务"
              % (label or "probe", stage_timeout, len(not_done)), flush=True)
        for f in not_done:
            f.cancel()
    ex.shutdown(wait=False, cancel_futures=True)
    return out


class _BudgetStop(Exception):
    """预算到点：中断当前探测，用已有结果收尾。"""


def _on_budget(signum, frame):
    raise _BudgetStop()

TVBOX_KEYS = ("sites", "spiders", "lives", "store", "exts", "parses", "flags")


def idn_encode(url):
    p = urllib.parse.urlsplit(url)
    host = p.hostname or ""
    try:
        host = host.encode("idna").decode("ascii")
    except Exception:
        pass
    netloc = f"{host}:{p.port}" if p.port else host
    return urllib.parse.urlunsplit((p.scheme, netloc, p.path, p.query, p.fragment))


def parse_json(text):
    text = text.lstrip("﻿").strip()
    lines = [ln for ln in text.split("\n") if not ln.lstrip().startswith("//")]
    text = "\n".join(lines)
    try:
        return json.loads(text, strict=False)
    except json.JSONDecodeError:
        try:
            obj, _ = json.JSONDecoder(strict=False).raw_decode(text)
            return obj
        except Exception:
            raise


def fix_ext_strings(data):
    """把站点里 ext 是字符串的修成对象（FongMi 新版要求）。"""
    fixed = 0
    if not isinstance(data, dict):
        return data, fixed
    for s in data.get("sites", []) or []:
        if not isinstance(s, dict):
            continue
        ext = s.get("ext")
        if isinstance(ext, str):
            try:
                s["ext"] = json.loads(ext)
                fixed += 1
            except Exception:
                s.pop("ext", None)
                fixed += 1
    # parses 也可能有 ext
    for p in data.get("parses", []) or []:
        if isinstance(p, dict) and isinstance(p.get("ext"), str):
            try:
                p["ext"] = json.loads(p["ext"])
                fixed += 1
            except Exception:
                p.pop("ext", None)
    return data, fixed


# FongMi 的 Bean 里这些字段是 int，字符串会导致 Gson 抛
# "Expected an int but was STRING at path $.sites[x].playerType" 之类，整份配置解析失败
INT_FIELDS = (
    "type", "playerType", "searchable", "quickSearch", "filterable",
    "indexs", "timeout", "level", "sort", "style", "flag",
    # 上游个别站把 changeable 写成字符串（"1"/"true"），不归一会让整份配置
    # 卡在类型冲突质量门里、每晚自动更新全部作废
    "changeable",
)

# FongMi 要求 ext 必须是 JSON 对象，不能是字符串
DICT_FIELDS = ("ext",)


def _to_int(v):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v)
    if isinstance(v, str):
        t = v.strip().lower()
        if not t:
            return None
        if t in ("true", "yes", "on"):
            return 1
        if t in ("false", "no", "off"):
            return 0
        try:
            return int(float(t))
        except Exception:
            return None
    return None


def _to_dict(v):
    if isinstance(v, dict):
        return v
    if isinstance(v, str):
        t = v.strip()
        if not t or t in ("null", "None"):
            return None
        try:
            o = json.loads(t)
            return o if isinstance(o, dict) else None
        except Exception:
            return None
    return None


def normalize_types(data):
    """把整份配置的字段类型强制规范化，消除不同源合并后产生的类型混合。

    这是 FongMi 能成功解析配置的前提：Gson 是严格类型绑定，同一字段在
    同一次反序列化里出现 int 和 str 两种形态就会整体抛异常，表现为
    界面上"配置取得失败"。
    """
    if not isinstance(data, dict):
        return data
    fixed = 0
    for field in ("sites", "lives", "parses"):
        items = data.get(field)
        if not isinstance(items, list):
            continue
        for it in items:
            if not isinstance(it, dict):
                continue
            # 数值字段：能转就转，转不了直接删掉（保留 null/错误值没有意义且会崩）
            for k in INT_FIELDS:
                if k not in it:
                    continue
                v = it[k]
                if isinstance(v, int) and not isinstance(v, bool):
                    continue
                iv = _to_int(v)
                if iv is None:
                    it.pop(k, None)
                else:
                    it[k] = iv
                fixed += 1
            # ext 必须是对象
            for k in DICT_FIELDS:
                if k not in it:
                    continue
                if isinstance(it[k], dict):
                    continue
                dv = _to_dict(it[k])
                if dv is None:
                    it.pop(k, None)
                else:
                    it[k] = dv
                fixed += 1
            # 清掉 null 值
            for k in list(it.keys()):
                if it[k] is None:
                    it.pop(k, None)
    return data


def check_type_conflicts(data):
    """质量门：检查同一列表字段里是否有同名 key 存在多种类型。
    返回 [(field, key, {类型: 数量})]，非空表示这份配置会让 FongMi 崩。
    """
    import collections
    conflicts = []
    for field in ("sites", "lives", "parses", "doh", "rules"):
        items = data.get(field) or []
        if not isinstance(items, list) or not items:
            continue
        m = collections.defaultdict(collections.Counter)
        for it in items:
            if not isinstance(it, dict):
                continue
            for k, v in it.items():
                m[k][type(v).__name__] += 1
        for k, c in m.items():
            if len(c) > 1:
                conflicts.append((field, k, dict(c)))
    return conflicts


def is_valid(data):
    if not isinstance(data, dict):
        return False
    return any(k in data for k in TVBOX_KEYS)


def fetch(url):
    target = idn_encode(url)
    last = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            r = requests.get(
                target,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json,*/*"},
                timeout=TIMEOUT,
                allow_redirects=True,
            )
            r.raise_for_status()
            data = parse_json(r.text)
            if not is_valid(data):
                raise ValueError("不是 TVBox 配置（缺 sites/spiders/lives）")
            return data
        except Exception as e:
            last = e
            if attempt < MAX_RETRIES:
                time.sleep(2 * attempt)
    raise last


# ============ 央视直播（央视官网官方 CDN 直连） ============
# 来源是 tv.cctv.com 直播页实际加载的 m3u8，属于央视自己对外公开的播放地址，
# 不依赖任何第三方搬运站，只要央视还在播就一直有效。
# 央视按频道把流量分发到三套云 CDN（腾讯云 / 火山引擎 / 百度云），
# 每个频道在哪套上可用会变，所以逐频道遍历三套，取第一个能出 TS 分片的。
CCTV_CHANNELS = [
    ("CCTV-1 综合", "cctv1"),
    ("CCTV-2 财经", "cctv2"),
    ("CCTV-3 综艺", "cctv3"),
    ("CCTV-4 中文国际", "cctv4"),
    ("CCTV-5 体育", "cctv5"),
    ("CCTV-5+ 体育赛事", "cctv5plus"),
    ("CCTV-6 电影", "cctv6"),
    ("CCTV-7 国防军事", "cctv7"),
    ("CCTV-8 电视剧", "cctv8"),
    ("CCTV-9 纪录", "cctv9"),
    ("CCTV-10 科教", "cctv10"),
    ("CCTV-11 戏曲", "cctv11"),
    ("CCTV-12 社会与法", "cctv12"),
    ("CCTV-13 新闻", "cctv13"),
    ("CCTV-14 少儿", "cctv14"),
    ("CCTV-15 音乐", "cctv15"),
    ("CCTV-16 奥林匹克", "cctv16"),
    ("CCTV-17 农业农村", "cctv17"),
    ("CCTV-4K 超高清", "cctv4k"),
]
CCTV_CDN = [
    "https://ldocctvwbcdtxy.liveplay.myqcloud.com/ldocctvwbcd/cdrmld{ch}_1_td.m3u8",
    "https://ldncctvwbcdbyte.volcfcdn.com/ldncctvwbcd/cdrmld{ch}_1/index.m3u8?BR=td",
    "https://ldcctvwbcdbd.a.bdydns.com/ldcctvwbcd/cdrmld{ch}_1/index.m3u8?BR=td",
]
# 三套官方 CDN 模板域名：手机硬解这批流易花屏，公网转播线可达时优先排前面，官方线仅作备用
CCTV_CDN_HOSTS = ("liveplay.myqcloud.com", "volcfcdn.com", "bdydns.com")
# 公开聚合里的海外盗播节点段：不纳入央视备用池（合规 + 稳定性考虑）
CCTV_OVERSEAS = ("38.75.", "74.91.", "173.208.", "198.204.", "204.12.",
                 "104.152.", "154.8.", "82.157.", "116.52.", "antik.sk")
INTL_PROBE_TIMEOUT = 6.0
INTL_PROBE_WORKERS = 10
CCTV_MIN_CHANNELS = 5         # 少于这个数就认为本次探测失败，保留旧文件


def parse_m3u(text):
    """从 m3u 文本里抽出 (频道名, 地址) 列表。"""
    out = []
    name = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            m = re.search(r",\s*(.+)$", line)
            name = m.group(1).strip() if m else None
        elif line.startswith("#"):
            continue
        elif name:
            out.append((name, line))
            name = None
    return out


def _url_alive(url):
    """探测直播地址是否可达，返回 (ok, 延迟ms)。"""
    t0 = time.time()
    try:
        r = requests.head(url, timeout=INTL_PROBE_TIMEOUT, allow_redirects=True,
                          headers={"User-Agent": USER_AGENT})
        if r.status_code < 400:
            return True, int((time.time() - t0) * 1000)
        if r.status_code in (403, 405, 501):
            r2 = requests.get(url, timeout=INTL_PROBE_TIMEOUT, stream=True,
                              allow_redirects=True, headers={"User-Agent": USER_AGENT})
            ok = r2.status_code < 400
            r2.close()
            return ok, int((time.time() - t0) * 1000)
        return False, 99999
    except Exception:
        return False, 99999


# ============ 卫视频道（运营商 IPTV 公网转播） ============
# 省级卫视几乎都不在官网提供公开 m3u8（湖南卫视域名已出售、浙江/江苏/东方/
# 北京/广东/深圳官网实测都拿不到），芒果TV 等自家 APP 的流带签名+DRM，
# 无法生成静态地址。这里改用各省广电授权传输的 IPTV 公网转播地址，
# 同样是官方播出的节目内容，但线路会变，所以每天重新拉、重新测。
# 实测发现：这台服务器的频道号表整体错位（34 号实际是 CCTV-11、30 号是游戏风云、
# 29 号是 CCTV-9），但它的延迟最低，不改会一直排在第一位，点开就是错台。
SAT_BLOCK_HOSTS = ("113.57.140.161:10081",)

# 以下服务器逐条抓画面比对过台标，号表正确，排序时给最高优先级
SAT_TRUST_HOSTS = ("45.192.97.170:8880", "58.56.162.102:4466", "120.40.39.246:352")


SAT_FEEDS = [
    "https://raw.githubusercontent.com/Supprise0901/TVBox_live/main/live.txt",
    "https://raw.githubusercontent.com/Supprise0901/TVBox_live/main/live_ipv4.txt",
]
SAT_KEEP = re.compile(r"^[\u4e00-\u9fa5（）()]{2,10}卫视$|^[\u4e00-\u9fa5]{2,6}卫视$|"
                      r"^(湖南|浙江|江苏|东方|北京|广东|深圳|安徽|山东|湖北|河南|河北|"
                      r"天津|重庆|四川|贵州|云南|广西|江西|福建|吉林|辽宁|黑龙江|"
                      r"山西|陕西|甘肃|青海|宁夏|内蒙古|新疆|西藏|海南|东南|南方|三沙|延边|兵团)卫视$")
SAT_TARGET = 40   # 最多保留多少个实测卫视台
SAT_LINES_PER_CH = 3   # 每个卫视台最多保留几条备用线路
SAT_UNKNOWN_MAX = 60    # 兜底保留的卫视台上限：未测通的保留标注，不删除
SAT_OK_TAG = "（可用）"      # 实测抓流通过的台标注
SAT_UNKNOWN_TAG = "（未实测）"  # 探测超时/连不上、兜底保留的台标注

# 源里别名 → 统一台名：同一台多源合并，避免重复占坑
SAT_ALIAS = {
    "福建东南卫视": "东南卫视",
    "农林卫视":     "中国农林卫视",
    "南方卫视":     "大湾区卫视",
}

# ============ 外部聚合源 iptv4（上游自行刷新，仓库只透传，不验活） ============
# 上游 live.zbds.top 每 6 小时自行验活刷新；仓库每日打包时仅把最新清单同步落库，
# 不纳入本仓库的逐条可达性探测 / 解码兼容分级循环，挂了由上游负责修复。
IPTV4_FEED = "https://live.zbds.top/tv/iptv4.txt"
IPTV4_GROUP = "iptv4"
# 境外盗播 / 海外节点域名：与央视备用池同口径，不纳入
IPTV4_DROP_HOSTS = ("0472.org", "ebs.co.kr", "streamlock.net", "wns.live")

# ============ 网页套壳台（webview:// 官方直播页，不验活） ============
# FongMi 识别 webview:// 前缀：去掉前缀后用内置 WebView 打开官方网页播放器。
# 与直链 m3u8 互为兜底；页面能否出画由浏览器/WebView 决定，不纳入探测分级。
WEBVIEW_GROUP = "网页直播"
WEBVIEW_CHANNELS = []

# ============ 央视频逐条频道（pid 定位，webview 套壳） ============
# 映射来自活跃维护的开源项目 buhanzhe/NativeWasmTv（ChannelCatalog.java，master）；
# 页面为 SPA，pid 由前端 JS 读取 query 后请求直播流，仓库只落 webview 入口，不逐条验活。
YSP_PID_URL = "https://www.yangshipin.cn/tv/home?pid="
# 该页 HTML 内嵌 isMobile()：检测到手机/Android UA 会 location.replace 到 m.yangshipin.cn 并丢掉 pid，
# 落到手机站首页（没有 pid，播放器也没有清晰度档位）。所以逐条强制桌面 UA，确保走 PC 版播放器。
YSP_DESKTOP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36")
YSP_JSON_NAME = "央视频网页·桌面版"
YSP_JSON_FILE = "ysp_web.json"
# 网页端受版权限制、页面无流的台：直链放在线路 1，网页套壳退为兜底
YSP_DIRECT_FIRST = ("CCTV5", "CCTV5+", "CCTV6")
# 台名 -> 央视官网 CDN 的频道代码（CCTV_CDN 用 {ch} 拼接）；没有映射的（卫视/CGTN/8K）只留网页线路
YSP_DIRECT_CODES = {
    "CCTV1": "cctv1", "CCTV2": "cctv2", "CCTV3": "cctv3", "CCTV4": "cctv4",
    "CCTV5": "cctv5", "CCTV6": "cctv6", "CCTV7": "cctv7", "CCTV8": "cctv8",
    "CCTV9": "cctv9", "CCTV10": "cctv10", "CCTV11": "cctv11", "CCTV12": "cctv12",
    "CCTV13": "cctv13", "CCTV14": "cctv14", "CCTV15": "cctv15", "CCTV16-HD": "cctv16",
    "CCTV5+": "cctv5plus", "CCTV17": "cctv17", "CCTV4K": "cctv4k",
}
# 实测：cctv5 / cctv5plus 只在 bdydns(2) 出流，cctv6 只在 myqcloud(0) 出流；
# 命中的台把可用模板提到第 1 条，避免用户连切两三次线路
YSP_DIRECT_HINT = {"CCTV5": 2, "CCTV5+": 2, "CCTV6": 0}
YSP_CHANNELS = [
    ("CCTV1", "600001859"),
    ("CCTV2", "600001800"),
    ("CCTV3", "600001801"),
    ("CCTV4", "600001814"),
    ("CCTV5", "600001818"),
    ("CCTV6", "600108442"),
    ("CCTV7", "600004092"),
    ("CCTV8", "600001803"),
    ("CCTV9", "600004078"),
    ("CCTV10", "600001805"),
    ("CCTV11", "600001806"),
    ("CCTV12", "600001807"),
    ("CCTV13", "600001811"),
    ("CCTV14", "600001809"),
    ("CCTV15", "600001815"),
    ("CCTV16-HD", "600098637"),
    ("CCTV16(4K)", "600099502"),
    ("CCTV5+", "600001817"),
    ("CCTV17", "600001810"),
    ("CCTV4K", "600002264"),
    ("CCTV8K", "600156816"),
    ("CGTN", "600014550"),
    ("CGTN法语频道", "600084704"),
    ("CGTN俄语频道", "600084758"),
    ("CGTN阿拉伯语频道", "600084782"),
    ("CGTN西班牙语频道", "600084744"),
    ("CGTN外语纪录频道", "600084781"),
    ("北京卫视", "600002309"),
    ("江苏卫视", "600002521"),
    ("东方卫视", "600002483"),
    ("浙江卫视", "600002520"),
    ("湖南卫视", "600002475"),
    ("湖北卫视", "600002508"),
    ("广东卫视", "600002485"),
    ("广西卫视", "600002509"),
    ("黑龙江卫视", "600002498"),
    ("海南卫视", "600002506"),
    ("重庆卫视", "600002531"),
    ("深圳卫视", "600002481"),
    ("四川卫视", "600002516"),
    ("河南卫视", "600002525"),
    ("福建东南卫视", "600002484"),
    ("贵州卫视", "600002490"),
    ("江西卫视", "600002503"),
    ("辽宁卫视", "600002505"),
    ("安徽卫视", "600002532"),
    ("河北卫视", "600002493"),
    ("山东卫视", "600002513"),
    ("天津卫视", "600152137"),
    ("吉林卫视", "600190405"),
    ("陕西卫视", "600190400"),
    ("甘肃卫视", "600190408"),
    ("宁夏卫视", "600190737"),
    ("内蒙古卫视", "600190401"),
    ("云南卫视", "600190402"),
    ("山西卫视", "600190407"),
    ("青海卫视", "600190406"),
    ("西藏卫视", "600190403"),
    ("中国教育电视台1频道", "600171827"),
    ("新疆卫视", "600152138"),
]

# ============ 电影 / 影视频道 ============
# 官方 CDN 优先，拿不到才退到运营商持牌转播。已实测：
#   · 央视 / CCTV-6 走 tv.cctv.com（在 build_cctv_live 里处理），官方
#   · 浙江教科影视 / 东阳影视生活 走 cztv.com / cztvcloud.com —— 浙江广电自己的 CDN，官方
#   · 南宁影视娱乐 走 hls.nntv.cn —— 南宁广电，官方
#   · 电影频道官网 m1905.com 直接 403、CHC 官网无响应、江苏/广东/吉林广电的直播页
#     都是 JS 空壳（静态抓不到地址）→ 这些台只能退到咪咕/IPTV 持牌转播
#   · 咪咕地址带签名参数（timestamp/encrypt），有效期有限，所以每天重抓
MOVIE_FEEDS = [
    "txt|https://raw.githubusercontent.com/Supprise0901/TVBox_live/main/live.txt",
    "m3u|https://raw.githubusercontent.com/Guovin/TV/gd/output/result.m3u",
]

# 源里的台名 → 统一台名；收录即建立「同一台多源合并」
MOVIE_ALIAS = {
    "CHC动作电影":   "CHC 动作电影",
    "CHC影迷电影":   "CHC 影迷电影",
    "CHC家庭影院":   "CHC 家庭影院",
    "南方影视":      "广东影视",        # 台标抓帧实测为「广东影视」，源里叫南方影视
    "江苏影视频道":  "江苏影视",
    "江苏影视":      "江苏影视",
    "吉林影视频道":  "吉林影视",
    "经典香港电影":  "经典香港电影",
    "浙江教科影视":  "浙江教科影视",
    "东阳影视生活":  "东阳影视生活",
    "南宁影视娱乐":  "南宁影视娱乐",
    "CCTV6电影":     "CCTV-6 电影",     # 并入央视段，只作备用线路
}

# 官方 CDN 域名：命中即视为官方源，排序最优先
MOVIE_OFFICIAL_HOSTS = ("tv.cctv.com", "cztv.com", "cztvcloud.com", "nntv.cn",
                        "ahtv.cn", "habctv.com", "hebyun.com.cn", "cnr.cn")

# 聚合源里没收录、但浙江广电自有 CDN 上确实存在的影视频道。
# channel 编号是逐个抓第 45 帧核过台标确认的（channel05 台标「影视娱乐」）。
# 这类地址不带签名、不会过期，比咪咕那批稳定。
MOVIE_PINNED = [
    ("浙江影视娱乐", "http://ali-m-l.cztv.com/channels/lantian/channel05/1080p.m3u8"),
]
MOVIE_LINES_PER_CH = 2     # 每个电影台留几条线路
MOVIE_MAX_MS = 1800        # 超过这个延迟的线路（多为第三方采集）直接不要



# ============ 线路分辨率探测（保证高清线排第一） ============
class _BitReader:
    def __init__(self, data):
        self.d = data
        self.p = 0

    def u1(self):
        if self.p >= len(self.d) * 8:
            raise ValueError("eof")
        v = (self.d[self.p >> 3] >> (7 - (self.p & 7))) & 1
        self.p += 1
        return v

    def u(self, n):
        v = 0
        for _ in range(n):
            v = (v << 1) | self.u1()
        return v

    def ue(self):
        z = 0
        while self.u1() == 0:
            z += 1
            if z > 32:
                raise ValueError("ue too long")
        return (1 << z) - 1 + self.u(z)


def _sps_wh(data):
    """解析 H.264 SPS 里的显示宽高（已扣掉 frame cropping）。"""
    b = _BitReader(data)
    prof = b.u(8)
    b.u(8)
    b.u(8)
    b.ue()
    if prof in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
        cf = b.ue()
        if cf == 3:
            b.u(1)
        b.ue()
        b.ue()
        b.u(1)
        if b.u1():
            for i in range(8 if cf != 3 else 12):
                if b.u1():
                    last = 8
                    nxt = 8
                    for _ in range(16 if i < 6 else 64):
                        if nxt:
                            nxt = (last + b.ue() + 256) % 256
                        if nxt:
                            last = nxt
    b.ue()
    poc = b.ue()
    if poc == 0:
        b.ue()
    elif poc == 1:
        b.u(1)
        b.ue()
        b.ue()
        for _ in range(b.ue()):
            b.ue()
    b.ue()
    b.u(1)
    w = b.ue() + 1
    h = b.ue() + 1
    fmo = b.u1()
    if not fmo:
        b.u1()
    b.u1()
    cl = cr = ct = cb = 0
    if b.u1():
        cl = b.ue()
        cr = b.ue()
        ct = b.ue()
        cb = b.ue()
    return (w * 16 - (cl + cr) * 2, (2 - fmo) * h * 16 - (ct + cb) * 2)


def _stream_res(url, timeout=6):
    """拉清单→第一个 TS 分片→解 SPS，返回 (宽,高)。失败返回 None。"""
    H = {"User-Agent": USER_AGENT}
    try:
        r = requests.get(url, timeout=timeout, headers=H, verify=False)
        if r.status_code != 200:
            return None
        ts = _cctv_first(r.text, url, ".ts")
        if not ts:
            sub = _cctv_first(r.text, url, ".m3u8")
            if not sub:
                return None
            r2 = requests.get(sub, timeout=timeout, headers=H, verify=False)
            if r2.status_code != 200:
                return None
            ts = _cctv_first(r2.text, sub, ".ts")
            if not ts:
                return None
        buf = b""
        tr = requests.get(ts, timeout=timeout + 4, headers=H, verify=False, stream=True)
        if tr.status_code != 200:
            tr.close()
            return None
        for c in tr.iter_content(16384):
            buf += c
            if len(buf) >= 8192 and re.search(rb"\x00\x00\x01\x67", buf):
                break
            if len(buf) > 192 * 1024:
                break
        tr.close()
        for m in re.finditer(rb"\x00\x00\x00\x01\x67|\x00\x00\x01\x67", buf):
            start = m.end()
            nxt = buf.find(b"\x00\x00\x01", start)
            raw = buf[start:nxt] if nxt != -1 else buf[start:start + 64]
            clean = bytearray()
            i = 0
            while i < len(raw):
                if i + 2 < len(raw) and raw[i] == 0 and raw[i + 1] == 0 and raw[i + 2] == 3:
                    clean += raw[i:i + 2]
                    i += 3
                else:
                    clean.append(raw[i])
                    i += 1
            try:
                w, hh = _sps_wh(bytes(clean))
                if 200 <= w <= 8000 and 100 <= hh <= 8000:
                    return (w, hh)
            except Exception:
                continue
    except Exception:
        return None
    return None


def _stream_compat(url, timeout=6):
    """抓第一个 TS 分片解 SPS，返回 (宽, 高, profile_idc)；失败返回 None。"""
    H = {"User-Agent": USER_AGENT}
    try:
        r = requests.get(url, timeout=timeout, headers=H, verify=False)
        if r.status_code != 200:
            return None
        ts = _cctv_first(r.text, url, ".ts")
        if not ts:
            sub = _cctv_first(r.text, url, ".m3u8")
            if not sub:
                return None
            r2 = requests.get(sub, timeout=timeout, headers=H, verify=False)
            if r2.status_code != 200:
                return None
            ts = _cctv_first(r2.text, sub, ".ts")
            if not ts:
                return None
        buf = b""
        tr = requests.get(ts, timeout=timeout + 4, headers=H, verify=False, stream=True)
        if tr.status_code != 200:
            tr.close()
            return None
        for c in tr.iter_content(16384):
            buf += c
            if len(buf) >= 8192 and re.search(rb"\x00\x00\x01\x67", buf):
                break
            if len(buf) > 192 * 1024:
                break
        tr.close()
        m = re.search(rb"\x00\x00\x01\x67", buf)
        if not m:
            return None
        i = m.end()
        prof = buf[i] if i < len(buf) else 0
        nxt = buf.find(b"\x00\x00\x01", i)
        raw = buf[i:nxt] if nxt != -1 else buf[i:i + 64]
        clean = bytearray()
        k = 0
        while k < len(raw):
            if k + 2 < len(raw) and raw[k] == 0 and raw[k + 1] == 0 and raw[k + 2] == 3:
                clean += raw[k:k + 2]; k += 3
            else:
                clean.append(raw[k]); k += 1
        try:
            w, hh = _sps_wh(bytes(clean))
            if 200 <= w <= 8000 and 100 <= hh <= 8000:
                return (w, hh, prof)
        except Exception:
            pass
        return (0, 0, prof)
    except Exception:
        return None


# H.264 profile_idc：66 Baseline / 77 Main / 88 Extended / 100 High / 110 High10 ...
_HIGH_PROFILES = (110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135)


def _compat_grade(w, h, prof):
    """老盒子（RK3128H / Android 4.4）兼容分级：0 最稳，3 基本解不动。"""
    if prof in _HIGH_PROFILES:
        return 3
    if h >= 2000 or w >= 3800:
        return 3
    if prof == 100:
        return 1 if h <= 900 else 2
    if prof in (66, 77, 88):
        return 0 if h <= 900 else 1
    return 2


def _line_prefer(url):
    """0=公网转播/IP 直连（手机实测可正常播放，优先），1=官方 CDN 模板（硬解易花屏，靠后）。"""
    return 1 if any(h in url for h in CCTV_CDN_HOSTS) else 0


def _sat_ok(url, timeout=6):
    """卫视线路验证：真抓一个 TS 分片才算能播。返回 (ok, 延迟ms, 原因)。"""
    ok, ms, n, why = _cctv_stream_ok(url, timeout=timeout)
    return ok, ms, why


def build_satellite_live():
    """抓卫视 IPTV 转播地址，逐条验证可播，按延迟排序返回 (名称, url, ms) 列表。"""
    from concurrent.futures import ThreadPoolExecutor

    raw = []
    for feed in SAT_FEEDS:
        try:
            r = requests.get(feed, timeout=20, headers={"User-Agent": USER_AGENT},
                             verify=False)
            if r.status_code != 200:
                continue
            for line in r.text.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split(",", 1)
                if len(parts) != 2:
                    continue
                name, url = parts[0].strip(), parts[1].strip()
                name = SAT_ALIAS.get(name, name)
                if not url.startswith("http"):
                    continue
                if not SAT_KEEP.match(name):
                    continue
                if any(h in url for h in SAT_BLOCK_HOSTS):
                    continue
                raw.append((name, url))
        except Exception as e:
            print("[sat] 源异常: %s" % e)

    # 同名频道多条线路；trust 服务器排前，每台只取前 4 条候选，避免几十条线路逐条拖时间
    by_name = {}
    for n, u in raw:
        by_name.setdefault(n, []).append(u)
    for n, urls in by_name.items():
        urls.sort(key=lambda u: 0 if any(h in u for h in SAT_TRUST_HOSTS) else 1)
        by_name[n] = urls[:4]

    def _probe(pair):
        """测一个台的所有候选：实测可播的进 good；测不通的进 backup 兜底保留。"""
        n, urls = pair
        if _tight(180):
            # 预算不够：直接按未实测兜底保留首条线路，宁可标注也不丢台
            return (n, [(99999, urls[0])], False) if urls else None
        good = []
        backup = []
        for i, u in enumerate(urls):
            if _tight(180):
                # 预算不足：本台剩下的候选不再测，直接进兜底，保证不丢台
                backup.extend(urls[i:])
                break
            ok, ms, why = _sat_ok(u, timeout=4)
            if ok:
                good.append((ms, u))
            else:
                backup.append(u)
        if good:
            # 只给最快的一条拉分辨率，其余线路复用其清晰度档位，省下一半探测
            good.sort(key=lambda x: x[0])
            w, hh = _stream_res(good[0][1]) or (0, 0)
            ranked = [(w * hh, ms, u) for ms, u in good]
            # 机器识别不出台名，先把「实测号表正确」的服务器排前面，再比清晰度、延迟
            def _rank(it):
                u = it[2]
                trust = 0 if any(h in u for h in SAT_TRUST_HOSTS) else 1
                return (trust, -it[0], it[1])
            ranked.sort(key=_rank)
            return (n, [(ms, u) for _area, ms, u in ranked[:SAT_LINES_PER_CH]], True)
        if backup:
            # 未实测兜底：只留第一条，台名加标注，排到实测台之后
            return (n, [(99999, backup[0])], False)
        return None

    got = _pool_run(_probe, list(by_name.items()), 20, 180, "卫视探测")

    # 实测台排前（按最快线路延迟），兜底未实测台排后，各自设上限
    verified = [x for x in got if x[2]]
    unknown = [x for x in got if not x[2]]
    verified.sort(key=lambda x: x[1][0][0])
    verified = verified[:SAT_TARGET]
    unknown = unknown[:SAT_UNKNOWN_MAX]

    out = []
    for n, lines, _v in verified:
        for ms, u in lines:
            out.append((n + SAT_OK_TAG, u, ms))
    for n, lines, _v in unknown:
        for ms, u in lines:
            out.append((n + SAT_UNKNOWN_TAG, u, ms))

    print("[sat] 实测 %d 台 / 兜底未实测 %d 台 / 共 %d 条线路（源里共 %d 个不同卫视）"
          % (len(verified), len(unknown), len(out), len(by_name)))
    return out


def _cctv_join(base, rel):
    """清单里的相对地址解析：根路径(/x.ts)要保留域名，否则按目录拼。"""
    from urllib.parse import urlparse
    if rel.startswith("http"):
        return rel
    p = urlparse(base)
    if rel.startswith("/"):
        return p.scheme + "://" + p.netloc + rel
    return base.rsplit("/", 1)[0] + "/" + rel


def _cctv_first(text, base, want):
    for ln in text.splitlines():
        ln = ln.strip()
        if ln and not ln.startswith("#") and want in ln:
            return _cctv_join(base, ln)
    return None


def _cctv_stream_ok(url, timeout=8):
    """真抓第一个 TS 分片，确认不是空壳清单。返回 (ok, 延迟ms, 分片字节, 原因)。"""
    t0 = time.time()
    H = {"User-Agent": USER_AGENT}
    try:
        r = requests.get(url, timeout=timeout, headers=H, verify=False)
        if r.status_code != 200:
            return False, 99999, 0, "m3u8 HTTP %d" % r.status_code
        if "#EXTM3U" not in r.text:
            return False, 99999, 0, "不是m3u8"

        ts = _cctv_first(r.text, url, ".ts")
        if not ts:
            # master 清单，跟一层
            sub = _cctv_first(r.text, url, ".m3u8")
            if not sub:
                return False, 99999, 0, "清单无内容"
            r2 = requests.get(sub, timeout=timeout, headers=H, verify=False)
            if r2.status_code != 200:
                return False, 99999, 0, "子清单 HTTP %d" % r2.status_code
            ts = _cctv_first(r2.text, sub, ".ts")
            if not ts:
                return False, 99999, 0, "子清单无ts"

        tr = requests.get(ts, timeout=timeout + 4, headers=H, verify=False, stream=True)
        code = tr.status_code
        if code != 200:
            tr.close()
            return False, 99999, 0, "ts HTTP %d" % code
        got = 0
        for c in tr.iter_content(8192):
            got = len(c)
            break
        tr.close()
        if got < 1000:
            return False, 99999, 0, "ts过小 %d字节" % got
        return True, int((time.time() - t0) * 1000), int(tr.headers.get("Content-Length") or got), "ok"
    except Exception as e:
        return False, 99999, 0, type(e).__name__


def build_movie_live():
    """抓电影/影视频道。官方 CDN 优先，拿不到才退到运营商持牌转播。

    返回 [(标准台名, [(url, ms), ...], official)]。
    """
    from concurrent.futures import ThreadPoolExecutor

    def _read_feed(spec):
        """返回 [(台名, url)]；spec 形如 'txt|url' / 'm3u|url'。"""
        kind, url = spec.split('|', 1)
        out = []
        try:
            r = requests.get(url, timeout=25, headers={"User-Agent": USER_AGENT},
                             verify=False)
            if r.status_code != 200:
                print("[movie] 源 %s -> HTTP %d" % (url.rsplit('/', 1)[-1], r.status_code))
                return out
            if kind == "m3u":
                pending = None
                for line in r.text.splitlines():
                    line = line.strip()
                    if line.startswith("#EXTINF"):
                        m = re.search(r",\s*(.+)$", line)
                        pending = m.group(1).strip() if m else None
                    elif line.startswith("http") and pending:
                        out.append((pending, line))
                        pending = None
            else:
                for line in r.text.splitlines():
                    line = line.strip()
                    if not line or line.startswith("#") or "," not in line:
                        continue
                    n, u = line.split(",", 1)
                    n, u = n.strip(), u.strip()
                    if u.startswith("http"):
                        out.append((n, u))
        except Exception as e:
            print("[movie] 源异常 %s: %s" % (url.rsplit('/', 1)[-1], str(e)[:60]))
        return out

    raw = {}
    for spec in MOVIE_FEEDS:
        for name, url in _read_feed(spec):
            std = MOVIE_ALIAS.get(name)
            if not std:
                continue
            if any(b in url for b in SAT_BLOCK_HOSTS):
                continue
            lst = raw.setdefault(std, [])
            if url not in lst:
                lst.append(url)

    # 固定官方线路直接进候选（不依赖聚合源是否收录）
    for _pn, _pu in MOVIE_PINNED:
        raw.setdefault(_pn, []).append(_pu)

    def _tier(u):
        # 0 = 台自己的官方 CDN，1 = 运营商持牌转播（咪咕/IPTV），2 = 其他
        if any(h in u for h in MOVIE_OFFICIAL_HOSTS):
            return 0
        if "miguvideo" in u or any(h in u for h in SAT_TRUST_HOSTS):
            return 1
        return 2

    def _probe(item):
        std, urls = item
        if _tight(120):
            return (std, [(urls[0], 9999)], True) if urls else None
        good, unknown = [], []
        for u in urls[:8]:
            if _tight(180):
                if any(h in u for h in MOVIE_OFFICIAL_HOSTS) or "miguvideo" in u:
                    unknown.append((0, 9999, u))
                continue
            ok, ms, _n, why = _cctv_stream_ok(u, timeout=6)
            if ok and ms <= MOVIE_MAX_MS:
                good.append((_tier(u), ms, u))
                continue
            # Actions 跑在境外，国内广电 CDN 大量连接超时/被重置，
            # 只有明确 404 才算真死，其余保留给国内手机自己试。
            # 咪咕对境外 IP 直接回 403（国内实测可播），403 对它不算死。
            if not ok and ("404" in why or "不是m3u8" in why):
                continue
            if not ok and "403" in why and "miguvideo" not in u:
                continue
            # 只有台自己的官方 CDN 才值得兜底：国内广电 CDN 常封境外 IP，
            # 境外测不通不代表国内手机看不了；第三方海外 VPS 测不通就是真死了
            # 咪咕（中国移动持牌转播）同样对境外访问限制明显，国内手机能播
            if any(h in u for h in MOVIE_OFFICIAL_HOSTS) or "miguvideo" in u:
                unknown.append((0, 9999, u))
        if good:
            good.sort(key=lambda x: (x[0], x[1]))
            official = good[0][0] == 0
            return (std, [(u, ms) for _t, ms, u in good[:MOVIE_LINES_PER_CH]], official)
        if unknown:
            return (std, [(u, 9999) for _t, _m, u in unknown[:MOVIE_LINES_PER_CH]], True)
        return None

    got = _pool_run(_probe, list(raw.items()), 16, 90, "电影探测")

    # 排序按「来源级别」而不是「测通与否」：境外测不通的官方 CDN 也要排在
    # 咪咕/第三方前面，客户端先试的永远是台自己的官方线路
    def _sort_key(item):
        return (_tier(item[1][0][0]), item[1][0][1])

    got.sort(key=_sort_key)
    print("[movie] 电影/影视 %d 个台（候选 %d 个）" % (len(got), len(raw)))
    for std, lines, official in got:
        print("  %-16s %d 条  最快 %5dms  %s"
              % (std, len(lines), lines[0][1], "官方" if official else "转播"))
    return got


def build_iptv4_live():
    """透传上游 iptv4 聚合清单：不验活、不解码分级，仅清洗广告/录播/境外段。

    上游自行每 6 小时刷新并验活，仓库只在每日打包时把最新清单同步落库，
    线路可达性由上游负责；失败时返回空列表，不影响其余直播分组。
    """
    try:
        r = requests.get(IPTV4_FEED, timeout=20,
                         headers={"User-Agent": USER_AGENT}, verify=False)
        if r.status_code != 200:
            print("[iptv4] 拉取失败 HTTP %d，跳过该分组" % r.status_code)
            return []
        text = r.content.decode("utf-8", "replace")
    except Exception as e:
        print("[iptv4] 拉取异常 %s，跳过该分组" % e)
        return []

    rows, seen = [], set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.endswith("#genre#") or "," not in line:
            continue
        name, url = line.split(",", 1)
        name, url = name.strip(), url.strip()
        if not url.startswith("http"):
            continue
        low = url.lower()
        # 录播 MP4 / 捐赠视频 / 官网广告行
        if ".mp4" in low:
            continue
        if name in ("更新时间",) or "支持作者" in name or "izbds.com" in low:
            continue
        # 境外盗播 IP 段 + 海外节点域名，同央视备用池口径
        if any(o in low for o in CCTV_OVERSEAS):
            continue
        if any(h in low for h in IPTV4_DROP_HOSTS):
            continue
        key = (name, url)
        if key in seen:
            continue
        seen.add(key)
        rows.append((name, url))

    print("[iptv4] 透传 %d 条线路（未验活，上游自行刷新）" % len(rows))
    return rows


def build_cctv_live():
    """逐个央视频道遍历三套官方 CDN，挑出真正能播的地址，生成 FongMi 直播 txt。"""
    from concurrent.futures import ThreadPoolExecutor

    # 公开聚合里的公网转播线，按频道号归一化匹配，作为官方线的备用（剔除海外盗播段）
    backup = {}
    _codes = {c for _, c in CCTV_CHANNELS}
    for feed in SAT_FEEDS:
        try:
            rf = requests.get(feed, timeout=20, headers={"User-Agent": USER_AGENT},
                               verify=False)
            if rf.status_code != 200:
                continue
            for line in rf.text.splitlines():
                line = line.strip()
                if "," not in line:
                    continue
                nm, u = line.split(",", 1)
                nm, u = nm.strip(), u.strip()
                if not u.startswith("http"):
                    continue
                if any(o in u for o in CCTV_OVERSEAS):
                    continue
                mm = re.search(r"CCTV\s*-?\s*(\d+)", nm, re.I)
                if not mm:
                    continue
                code_b = "cctv" + mm.group(1)
                if "4K" in nm.upper() or "超高清" in nm:
                    code_b = "cctv4k"
                elif "+" in nm or "＋" in nm:
                    code_b = "cctv5plus"
                if code_b not in _codes:
                    continue
                backup.setdefault(code_b, [])
                if u not in backup[code_b]:
                    backup[code_b].append(u)
        except Exception:
            pass

    def _probe_one(item):
        name, code = item
        if _tight(120):
            return ("miss", name, code, [], 0)
        why = ""
        cands = [cdn.format(ch=code) for cdn in CCTV_CDN]
        cands += backup.get(code, [])
        urls = []          # (url, ms, grade, w, hh)；grade 低的兼容好，排前面
        for url in cands[:6]:
            if _tight(150):
                break
            ok, ms, n, why = _cctv_stream_ok(url)
            if not ok:
                continue
            comp = _stream_compat(url)
            if comp is None:
                # 可达但抓不到 SPS：封装/轨道异常，解码侧极易花屏，降到最低级垫底，不作首条
                w, hh, prof, grade = 0, 0, 0, 3
            else:
                w, hh, prof = comp
                grade = _compat_grade(w, hh, prof)
            urls.append((url, ms, grade, w, hh))
        if urls:
            urls.sort(key=lambda x: (_line_prefer(x[0]), x[2], x[1]))
            return ("hit", name, code, urls, 0)
        # 三套全挂且是 404/403 → 该频道有版权限制，别写死链进去
        if "404" in why or "403" in why:
            return ("dead", name, code, [], 0)
        return ("miss", name, code, [], 0)

    res = _pool_run(_probe_one, CCTV_CHANNELS, INTL_PROBE_WORKERS, 100, "央视探测")
    # 阶段超时被放弃的频道按 miss 占位，走固定地址兜底，保证不丢台
    _seen = {x[1] for x in res}
    for _nm, _code in CCTV_CHANNELS:
        if _nm not in _seen:
            res.append(("miss", _nm, _code, [], 0))

    hits = [x for x in res if x[0] == "hit"]
    print("[cctv] 官网实测通过 %d/%d 个频道" % (len(hits), len(CCTV_CHANNELS)))

    # 通过数太少 → 央视整体异常或运行环境网络问题，保留旧文件不覆盖
    if len(hits) < CCTV_MIN_CHANNELS:
        print("[cctv] 可用频道过少，本次跳过，保留上一次的 cctv_live.txt")
        return None

    # 通过了足够多，说明整体网络正常，个别没测通的按固定地址兜底
    # （GitHub Actions 跑在境外，部分国内 CDN 探测会失败，但国内手机能连）
    picked = []
    for kind, name, code, urls, _ in res:
        if kind == "hit":
            for u, ms, grade, w, hh in urls:
                picked.append((name, u, ms, grade))
        elif kind == "dead":
            print("[cctv] %s 三套均 404/403（版权限制），跳过" % name)
        else:
            print("[cctv] %s 网络抖动未测通，用固定地址兜底" % name)
            picked.append((name, CCTV_CDN[0].format(ch=code), 0, 0))

    def _order(x):
        m = re.search(r"CCTV-(\d+)", x[0])
        return int(m.group(1)) if m else 99

    picked.sort(key=_order)

    # 电影/影视频道：官方 CDN 拿不到的退回运营商店播转播
    movies = build_movie_live() or []
    movie_backup = {}
    for mname, mlines, _off in movies:
        movie_backup[mname] = mlines

    # 同一个台写多行 → FongMi 会合并成同一频道的多条线路，前一条挂了自动换下一条
    lines = ["央视频道,#genre#"]
    for name, url, ms, n in picked:
        disp = name + ("（4K·老盒子慎选）" if "4K" in name else "")
        lines.append(disp + "," + url)
        # CCTV-6 官方线在前，运营商转播做备用
        if name == "CCTV-6 电影":
            for bu, bms in movie_backup.get(name, []):
                lines.append(name + "," + bu)

    # 卫视：官网不给公开流，用运营商 IPTV 公网转播地址补齐
    sats = build_satellite_live()
    if sats:
        lines.append("卫视频道,#genre#")
        for sn, su, sms in sats:
            lines.append(sn + "," + su)

    # 电影频道：单列一组
    movie_only = [(n, ls, off) for n, ls, off in movies if n != "CCTV-6 电影"]
    if movie_only:
        lines.append("电影频道,#genre#")
        for mname, mlines, _off in movie_only:
            for mu, mms in mlines:
                lines.append(mname + "," + mu)

    # 外部聚合源 iptv4：整份清单独立成组，透传不验活（上游自行刷新）
    iptv4 = build_iptv4_live()
    if iptv4:
        lines.append(IPTV4_GROUP + ",#genre#")
        for iname, iurl in iptv4:
            lines.append(iname + "," + iurl)

    # 网页套壳台已迁出到独立 JSON 源（txt 无法逐条带桌面 UA），见 build_ysp_web_json()

    cctv_channels = len(set(x[0] for x in picked))
    sat_channels = len(set(x[0] for x in (sats or [])))
    movie_channels = len(movie_only)
    iptv4_channels = len(set(n for n, _ in (iptv4 or [])))
    webview_channels = 0   # 网页台改由 ysp_web.json 承载，不再计入 txt
    kept = cctv_channels + sat_channels + movie_channels

    path = os.path.join(OUTPUT_DIR, "cctv_live.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("[cctv] 写入 cctv_live.txt：%d 个频道（iptv4 %d 台 / %d 条，网页台 %d 台）"
          % (kept, iptv4_channels, len(iptv4 or []), webview_channels))
    print("[cctv] 最快 5 个：%s" % [(x[0], x[2]) for x in picked[:5]])

    globals()["_CCTV_PROFILE"] = (cctv_channels, sat_channels,
                                  (picked[0][0], picked[0][2]), movie_channels)

    return {
        "name": "抓取直播台",
        "url": "https://lsx9988.github.io/my-tvbox-cfg/output/cctv_live.txt",
        "group": "直播台",
    }


def build_ysp_web_json():
    """生成带逐条桌面 UA 的直播 JSON 源（FongMi 解析为 Group 数组）。

    LiveParser.start() 只有拿到 JSON **数组**才走 json 分支（Json.isArray），
    数组元素是 Group：{"name":..., "channel":[{...Channel...}]}；
    Channel 的 ua 会经 getHeaders() 变成 User-Agent，BrowserWebView 会真实套用到 WebView，
    这样页面 isMobile() 判定为桌面，pid 不会被丢，播放器是大画面 PC 版。
    """
    if not YSP_CHANNELS:
        return None
    channel = []
    for yname, ypid in YSP_CHANNELS:
        web = "webview://" + YSP_PID_URL + ypid
        code = YSP_DIRECT_CODES.get(yname, "")
        direct = []
        if code:
            tpls = list(CCTV_CDN)
            hint = YSP_DIRECT_HINT.get(yname, -1)
            if 0 <= hint < len(tpls):
                tpls = [tpls[hint]] + [t for i, t in enumerate(tpls) if i != hint]
            direct = [t.format(ch=code) for t in tpls]
        if yname in YSP_DIRECT_FIRST and direct:
            urls = direct + [web]
        else:
            urls = [web] + direct
        channel.append({
            "name": "央视频-" + yname,
            "urls": urls,
            "ua": YSP_DESKTOP_UA,
        })
    data = [{"name": WEBVIEW_GROUP, "channel": channel}]
    path = os.path.join(OUTPUT_DIR, YSP_JSON_FILE)
    _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=1))
    print("[ysp] 写入 %s：%d 台（逐条桌面 UA，webview:// 套壳）" % (YSP_JSON_FILE, len(channel)))
    return {
        "name": YSP_JSON_NAME,
        "url": "https://lsx9988.github.io/my-tvbox-cfg/output/" + YSP_JSON_FILE,
        "group": "直播台",
    }


def build_fta_cn():
    """拉取 iptv-org 中国公开切片，镜像落库 fta_cn.m3u；失败沿用旧文件。"""
    path = os.path.join(OUTPUT_DIR, "fta_cn.m3u")
    try:
        r = requests.get(FTA_CN_FEED, timeout=20, headers={"User-Agent": USER_AGENT}, verify=False)
        if r.status_code != 200 or "#EXTM3U" not in r.text:
            print("[fta] 拉取中国切片失败 HTTP %d，沿用旧 fta_cn.m3u" % r.status_code)
            return os.path.exists(path)
        _atomic_write(path, r.text)
        n = len([x for x in r.text.splitlines() if x.strip() and not x.startswith("#")])
        print("[fta] fta_cn.m3u 已更新：%d 条频道" % n)
        return True
    except Exception as e:
        print("[fta] 拉取异常 %s，沿用旧 fta_cn.m3u" % str(e)[:60])
        return os.path.exists(path)


def _live_alive(url):
    """直播源活性探测：HEAD 3 秒，4xx 直接判死，5xx 重试一次。"""
    try:
        r = requests.head(url, timeout=3, allow_redirects=True,
                          headers={"User-Agent": USER_AGENT})
        if r.status_code < 400:
            return True
        if r.status_code in (405, 501, 403):
            r2 = requests.get(url, timeout=3, stream=True, allow_redirects=True,
                              headers={"User-Agent": USER_AGENT})
            ok = r2.status_code < 400
            r2.close()
            return ok
        return False
    except Exception:
        return False


def _probe_err_kind(e):
    """区分「域名没了（真死）」和「连不上但可能是网络位置问题（不确定）」。

    GitHub Actions 跑在境外，国内站点大量 ConnectTimeout / SSL 报错，
    这类不能当死链删，否则线上站数永远比本地少一截（本地 438 → 线上 404）。
    只有解析不到域名（NXDOMAIN）才算真死。
    """
    txt = (str(e) or "").lower()
    if ("nameresolution" in txt or "name or service not known" in txt
            or "nodename nor servname" in txt or "getaddrinfo failed" in txt):
        return "dead"
    return "unknown"


def _site_alive(api, timeout=None):
    """点播 API 活性探测，返回 ("ok"/"unknown"/"dead", 延迟毫秒)。

    ok      = 真连上（HTTP < 400），参与速度排序
    unknown = 超时/SSL/连接重置/5xx，可能是网络位置问题，保留但排到最后
    dead    = 明确 404/410 或域名解析失败，直接删
    """
    timeout = timeout or SITE_PROBE_TIMEOUT
    t0 = time.time()
    try:
        r = requests.head(api, timeout=timeout, allow_redirects=True,
                          headers={"User-Agent": USER_AGENT})
        dt = int((time.time() - t0) * 1000)
        if r.status_code < 400:
            return "ok", dt
        if r.status_code in (403, 405, 501):
            t0 = time.time()
            r2 = requests.get(api, timeout=timeout, stream=True, allow_redirects=True,
                              headers={"User-Agent": USER_AGENT})
            dt = int((time.time() - t0) * 1000)
            code = r2.status_code
            r2.close()
            if code < 400:
                return "ok", dt
            if code in (403, 429):
                return "unknown", 99999
            return "dead", 99999
        if r.status_code in (400, 404, 410, 451):
            return "dead", 99999
        return "unknown", 99999
    except Exception as e:
        return _probe_err_kind(e), 99999


# 网盘点播关键词：用户不用网盘资源，自动剔除
PAN_KWS = (
    "网盘", "云盘", "盘搜", "盘se", "盘迷", "爱盘", "全盘", "我的盘",
    "115", "夸克", "quark", "alist", "mypan", "pansou", "panse",
    "阿里云盘", "百度网盘", "uc网盘",
)


def is_pan_site(s):
    text = ((s.get("name") or "") + " " + (s.get("key") or "")).lower()
    return any(k.lower() in text for k in PAN_KWS)


def clean_sites(sites, probe=True):
    """清洗点播站点：剔网盘、剔引流站、剔直播站、分级探测、按响应延迟排序。

    探测三档（境外跑 Actions 时是关键）：
      ok      → 真连上，按毫秒数升序排最前
      unknown → 超时/SSL/连接重置/5xx，可能是网络位置问题，保留但排到最后（上限 UNKNOWN_MAX）
      dead    → HTTP 404/410 或域名解析失败，直接删
    """
    direct = []    # (latency, idx, site)
    unknown = []   # (idx, site)
    others = []    # JS 爬虫类（无 http api，无法探测）
    dropped_pan = []
    dropped_junk = []
    dropped_dead = []
    dropped_live = []

    # 引流/配置站：直接删除，不是真点播
    JUNK_KWS = ("配置", "免费分享", "更新日期", "公告", "导航",
                "微信", "公众号", "加群", "下载APP", "下载app",
                "配置中心", "破解", "会员", "VIP", "vip")

    # 直播类站点：只按明确的直播字样剔除，不要用平台名（哔哩/企鹅也有正经影视点播）
    LIVE_KWS = ("直播", "live", "kman", "310", "看球", "轮播")

    def _is_junk(s):
        text = ((s.get("name") or "") + " " + (s.get("key") or "")).lower()
        return any(k.lower() in text for k in JUNK_KWS)

    def _is_live(s):
        text = ((s.get("name") or "") + " " + (s.get("key") or "")).lower()
        return any(k.lower() in text for k in LIVE_KWS)

    probe_list = []
    for s in sites or []:
        if not isinstance(s, dict):
            continue
        name = s.get("name", "?")
        api = (s.get("api") or "").strip()
        stype = s.get("type", 0)
        if is_pan_site(s):
            dropped_pan.append(name)
            continue
        if _is_junk(s):
            dropped_junk.append(name)
            continue
        if _is_live(s):
            dropped_live.append(name)
            continue
        if probe and stype == 1 and api.startswith("http"):
            probe_list.append((len(probe_list), s))
        else:
            others.append(s)

    # 并发探测：串行 400+ 站 × 6 秒会跑成十几分钟
    if probe_list:
        from concurrent.futures import ThreadPoolExecutor
        budget_cut = []

        def _probe_site(it):
            if _tight(150):
                budget_cut.append(1)
                return (it[0], it[1], ("unknown", 99999))
            return (it[0], it[1], _site_alive((it[1].get("api") or "").strip()))

        results = _pool_run(_probe_site, probe_list, SITE_PROBE_WORKERS, 180, "点播探测")
        for idx, s, (state, dt) in results:
            if state == "ok":
                direct.append((dt, idx, s))
            elif state == "unknown":
                unknown.append((idx, s))
            else:
                dropped_dead.append(s.get("name", "?"))

    direct.sort(key=lambda x: (x[0], x[1]))
    # API 指纹去重：同一个接口换个名字重复出现，只留最快的那条
    _seen_fp = set()
    _dedup = []
    for _dt, _idx, _s in direct:
        _fp = _api_fp(_s.get("api") or "")
        if _fp and _fp in _seen_fp:
            continue
        if _fp:
            _seen_fp.add(_fp)
        _dedup.append((_dt, _idx, _s))
    _dup_n = len(direct) - len(_dedup)
    if _dup_n:
        print(f"   指纹去重：合并 {_dup_n} 条重复接口")
    direct = _dedup
    unknown.sort(key=lambda x: x[0])
    _cap = len(unknown) if budget_cut else UNKNOWN_MAX
    if len(unknown) > _cap:
        dropped_dead.extend([s.get("name", "?") for _, s in unknown[_cap:]])
        unknown = unknown[:_cap]

    out = []
    speed_data = []  # (name, latency) 给 README 用，只记真测通的
    for dt, _idx, s in direct:
        out.append(s)
        speed_data.append((s.get("name", "?"), dt))
    for _idx, s in unknown:
        out.append(s)
    out.extend(others)

    print("   探测结果：可达 %d / 无法确认 %d / 判定失效 %d"
          % (len(direct), len(unknown), len(dropped_dead)))
    if direct:
        print(f"   最快 5 个：{[(s.get('name'), dt) for dt, _i, s in direct[:5]]}")
    for n in dropped_pan[:20]:
        print(f"   - 网盘: {n}")
    for n in dropped_dead[:20]:
        print(f"   - 死链: {n}")
    for n in dropped_live[:20]:
        print(f"   - 直播类: {n}")
    return out, speed_data


def clean_lives(lives, probe=True):
    """清洗直播列表：丢掉相对路径、本地代理、空 url、垃圾条目，按 url 去重，活性探测。"""
    out = []
    seen = set()
    dropped = []
    for item in lives or []:
        if not isinstance(item, dict):
            dropped.append(("非dict", str(item)[:60]))
            continue
        name = (item.get("name") or "").strip()
        url = (item.get("url") or "").strip()
        if not url:
            dropped.append(("空url", name))
            continue
        if url.startswith("./") or url.startswith("../"):
            dropped.append(("相对路径", name))
            continue
        if "127.0.0.1" in url or "localhost" in url or url == "yqk":
            dropped.append(("本地代理/特殊类型", name))
            continue
        if name in ("?", ""):
            dropped.append(("无名", url))
            continue
        if url in seen:
            dropped.append(("重复", name))
            continue
        # 活性探测：我们自己的国际频道跳过（它是我们生成的，必然通）
        if probe and "lsx9988" not in url and "iptv-org.github.io" not in url:
            if not _live_alive(url):
                dropped.append(("活性探测失败", name))
                continue
        seen.add(url)
        out.append(item)
    # 把"国际频道"排第一
    out.sort(key=lambda x: 0 if x.get("name") == "国际频道" else 1)
    print(f"[lives] 清洗：{len(lives)} -> {len(out)}（丢 {len(dropped)}）")
    for reason, n in dropped:
        print(f"   - {reason}: {n}")
    return out


def build_elder_config(merged):
    """长辈版配置：只保留最快的 20 个直连 API 站 + 国内直播，去掉 JS 爬虫和国际频道。"""
    elder = {}
    # 顶层字段继承
    for k in ("spider", "wallpaper", "logo", "warningText"):
        if k in merged:
            elder[k] = merged[k]
    elder["warningText"] = "长辈版：只保留最稳定的站和国内直播"
    # 前 20 个直连 API（clean_sites 已按延迟排好序，type=1 的在前）
    sites = merged.get("sites", [])
    direct = [s for s in sites if s.get("type") == 1]
    elder["sites"] = direct[:20]
    # 国内直播：去掉国际频道
    lives = [x for x in merged.get("lives", [])
             if isinstance(x, dict) and x.get("name") != "国际频道"]
    elder["lives"] = lives
    elder["parses"] = merged.get("parses", [])[:5]  # 只留前 5 个解析
    path = os.path.join(OUTPUT_DIR, "elder.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(elder, f, ensure_ascii=False, separators=(",", ":"))
    print(f"[elder] 长辈版：{len(elder['sites'])} 站，{len(elder['lives'])} 直播 -> output/elder.json")
    return elder


def build_new_releases(merged, top_n=5):
    """从最快的几个直连 API 抓最新上线影片，汇总成 new.json。"""
    sites = merged.get("sites", [])
    direct = [s for s in sites if s.get("type") == 1 and (s.get("api") or "").startswith("http")]
    movies = []
    seen = set()
    for s in direct[:top_n]:
        api = s["api"]
        sep = "&" if "?" in api else "?"
        url = f"{api}{sep}ac=list"
        try:
            r = requests.get(url, timeout=6, headers={"User-Agent": USER_AGENT})
            if r.status_code >= 400:
                continue
            data = r.json()
            for item in (data.get("list") or [])[:10]:
                name = (item.get("vod_name") or item.get("name") or "").strip()
                if not name or name in seen:
                    continue
                seen.add(name)
                t = item.get("vod_time") or ""
                year = t[:4] if len(t) >= 4 else ""
                movies.append({
                    "name": name,
                    "year": year,
                    "type": item.get("type_name", ""),
                    "remark": item.get("vod_remarks", ""),
                    "time": t,
                    "from": s.get("name", ""),
                })
        except Exception:
            continue
    movies.sort(key=lambda x: x.get("year", ""), reverse=True)
    path = os.path.join(OUTPUT_DIR, "new.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"date": time.strftime("%Y-%m-%d"), "movies": movies[:50]},
                  f, ensure_ascii=False, indent=2)
    print(f"[new] 最新上线 {len(movies)} 部 -> output/new.json")
    return movies


def merge(fetched):
    """fetched: [(id, name, data)]"""
    if not fetched:
        return None
    _, _, base = fetched[0]
    merged = {}
    skip = {"sites", "lives", "parses", "doh", "rules", "flags", "exts", "ads"}
    for k, v in base.items():
        if k not in skip:
            merged[k] = v
    merged["warningText"] = (
        f"由 {len(fetched)} 个公开源自动聚合，每日更新，仅供学习交流"
    )

    seen = set()
    sites = []
    for sid, _name, data in fetched:
        for s in data.get("sites", []) or []:
            if not isinstance(s, dict):
                continue
            key = s.get("key") or s.get("name") or json.dumps(s, ensure_ascii=False, sort_keys=True)
            new_key = key
            if key in seen:
                new_key = f"{sid}_{key}"
            if new_key in seen:
                continue
            seen.add(new_key)
            if new_key != key:
                s = dict(s)
                s["key"] = new_key
            sites.append(s)
    merged["sites"] = sites

    # lives 一律不合并：只保留脚本自己抓的官方直播源（央视 + 卫视）
    merged["lives"] = []
    for field in ("parses", "doh", "rules", "flags"):
        seen2 = set()
        out = []
        for _sid, _name, data in fetched:
            for item in data.get(field, []) or []:
                ident = None
                if isinstance(item, dict):
                    ident = item.get("name") or item.get("url") or json.dumps(item, ensure_ascii=False, sort_keys=True)
                else:
                    ident = str(item)
                if ident in seen2:
                    continue
                seen2.add(ident)
                out.append(item)
        merged[field] = out
    return merged


def _atomic_write(path, text):
    """写临时文件再原子替换，避免中途被取消留下半截 JSON。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _api_fp(api):
    """接口指纹：同域名同路径视作同一个源，协议和参数不影响判断。"""
    try:
        u = urllib.parse.urlparse(api)
        if not u.netloc:
            return ""
        return (u.netloc + u.path).lower().rstrip("/")
    except Exception:
        return ""


def _prev_site_count():
    """上一次发布的站点数，用于降幅保护。"""
    p = os.path.join(OUTPUT_DIR, "sites.json")
    try:
        with open(p, "r", encoding="utf-8") as f:
            return len(json.load(f).get("sites", []))
    except Exception:
        return 0


def validate_config(conf):
    """生成前的结构烟测，挡住字段缺失、非法 api 这类低级错误。"""
    errs = []
    sites = conf.get("sites")
    if not isinstance(sites, list) or not sites:
        return ["sites 为空或不是数组"]
    keys = set()
    for i, x in enumerate(sites):
        if not isinstance(x, dict):
            errs.append("第 %d 条不是对象" % i)
            continue
        k = (x.get("key") or "").strip()
        n = (x.get("name") or "").strip()
        a = (x.get("api") or "").strip()
        if not k:
            errs.append("第 %d 条缺 key" % i)
        elif k in keys:
            errs.append("key 重复：%s" % k)
        else:
            keys.add(k)
        if not n:
            errs.append("第 %d 条缺 name" % i)
        if x.get("type") == 1 and not a.startswith("http"):
            errs.append("type=1 但 api 不是 http：%s" % (n or k))
        if len(errs) > 40:
            errs.append("...错误过多，已截断")
            break
    if not conf.get("parses") and not conf.get("spider"):
        errs.append("parses 和 spider 都没有，FongMi 会解析失败")
    return errs


DL_TPL = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>FongMi 官方版下载 · 每日自动同步</title>
<style>
body{margin:0;background:#0d1117;color:#e6edf3;font:16px/1.7 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:560px;margin:0 auto;padding:30px 20px 48px}
h1{font-size:23px;margin:0 0 8px}
.sub{color:#8b949e;font-size:14px;margin-bottom:20px}
.badge{display:inline-block;background:rgba(31,111,235,.14);color:#58a6ff;border:1px solid rgba(31,111,235,.35);border-radius:6px;padding:3px 10px;font-size:13px;margin:0 8px 8px 0}
.btn{display:block;text-align:center;background:#238636;color:#fff;text-decoration:none;border-radius:10px;padding:19px;font-size:19px;font-weight:600;margin:16px 0 6px}
.btn2{display:block;text-align:center;background:#21262d;color:#e6edf3;border:1px solid #30363d;text-decoration:none;border-radius:10px;padding:12px;font-size:15px;margin:9px 0}
.meta{color:#8b949e;font-size:13px;text-align:center;margin-bottom:18px}
.card{background:#161b22;border:1px solid #30363d;border-radius:10px;padding:16px;margin:18px 0}
h2{font-size:15px;margin:0 0 8px}
li{color:#8b949e;font-size:14px;margin:7px 0}
a{color:#58a6ff;word-break:break-all}
.foot{color:#484f58;font-size:12px;text-align:center;margin-top:30px}
</style>
</head>
<body>
<div class="wrap">
<h1>FongMi 官方原版</h1>
<div class="sub">每天自动同步官方最新版本，收藏这一页就不用再找了</div>
<span class="badge">v__TAG__</span><span class="badge">__PUB__ 发布</span>

<a class="btn" href="__M64__">下载手机版 · 64 位 · __M64MB__ MB</a>
<div class="meta">绝大多数安卓手机选这个</div>
<a class="btn2" href="https://gh-proxy.com/__M64__">直连下不动？点这条国内加速线</a>
<a class="btn2" href="https://ghfast.top/__M64__">第二条加速线（上面那条失效时用）</a>
<a class="btn2" href="__M32__">手机版 · 32 位 · __M32MB__ MB（老机型）</a>
<a class="btn2" href="__T64__">电视版 · 64 位 · __T64MB__ MB</a>
<a class="btn2" href="__T32__">电视版 · 32 位 · __T32MB__ MB</a>

<div class="card">
<h2>说明</h2>
<li>这是 FongMi 官方发布包，未做任何修改</li>
<li>下载链接每天自动刷新，永远指向官方当前最新版</li>
<li>装完到「设置 → 配置地址」填我这份配置，点播直播都填：
<a href="https://lsx9988.github.io/my-tvbox-cfg/output/tvbox_new.json">https://lsx9988.github.io/my-tvbox-cfg/output/tvbox_new.json</a></li>
<li>手机嫌卡可换精简版：
<a href="https://lsx9988.github.io/my-tvbox-cfg/output/tvbox_lite.json">tvbox_lite.json</a></li>
</div>

<div class="card">
<h2>官方发布页</h2>
<li><a href="__REL__">__REL__</a></li>
</div>

<div class="foot">本页由 my-tvbox-cfg 每日自动生成 · __GEN__</div>
</div>
</body>
</html>
"""


def build_download_page():
    """每天把 FongMi 官方最新版的下载地址同步到固定页面，链接可以长期分享。"""
    api = "https://api.github.com/repos/FongMi/Release/releases/latest"
    hdr = {"User-Agent": "my-tvbox-cfg"}
    try:
        r = requests.get(api, timeout=15, headers=hdr)
    except Exception:
        # 少数环境缺根证书，退回不校验再试一次
        try:
            r = requests.get(api, timeout=15, headers=hdr, verify=False)
        except Exception as e:
            print("[dl] 拉取失败，保留旧页面：%s" % e)
            return
    if r.status_code != 200:
        print("[dl] API 返回 %d，保留旧页面" % r.status_code)
        return
    d = r.json()

    tag = (d.get("tag_name") or "").strip()
    pub = (d.get("published_at") or "")[:10]
    rel = d.get("html_url") or "https://github.com/FongMi/Release/releases"
    amap = {a.get("name"): a for a in d.get("assets", [])}

    def _a(name):
        x = amap.get(name)
        if not x:
            return rel, "请见官方页"
        return (x.get("browser_download_url") or rel), "%.1f" % ((x.get("size") or 0) / 1048576)

    vals = {
        "__TAG__": tag or "-",
        "__PUB__": pub or "-",
        "__REL__": rel,
        "__GEN__": time.strftime("%Y-%m-%d %H:%M"),
    }
    for key, name, sizekey in (
        ("__M64__", "mobile-arm64_v8a.apk", "__M64MB__"),
        ("__M32__", "mobile-armeabi_v7a.apk", "__M32MB__"),
        ("__T64__", "leanback-arm64_v8a.apk", "__T64MB__"),
        ("__T32__", "leanback-armeabi_v7a.apk", "__T32MB__"),
    ):
        u, mb = _a(name)
        vals[key] = u
        vals[sizekey] = mb

    html = DL_TPL
    for k, v in vals.items():
        html = html.replace(k, str(v))
    _atomic_write(os.path.join(ROOT, "download.html"), html)
    print("[dl] 下载页已更新 v%s（%s）" % (tag, pub))


def main():
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    print("[budget] 本轮预算 %d 秒，到点强制收尾" % UPDATE_BUDGET_SEC, flush=True)
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    now = datetime.datetime.utcnow() + datetime.timedelta(hours=8)
    updated_at = now.strftime("%Y-%m-%d %H:%M:%S")

    fetched = []
    status = []

    from concurrent.futures import ThreadPoolExecutor

    def _grab(src):
        sid, name = src["id"], src["name"]
        data, used_url, err = None, None, None
        for url in src["urls"]:
            try:
                print(f"[{sid}] 尝试 {url} ...")
                data = fetch(url)
                used_url = url
                break
            except Exception as e:
                err = str(e)
                print(f"  [{sid}] 失败: {e}")
        if data is None:
            cache_path = os.path.join(SOURCES_DIR, f"{sid}.json")
            if os.path.exists(cache_path):
                try:
                    with open(cache_path, "r", encoding="utf-8") as f:
                        return sid, name, json.load(f), None, None, True
                except Exception:
                    pass
            return sid, name, None, None, err, False
        data, fixed_n = fix_ext_strings(data)
        data = normalize_types(data)
        n_raw = len(data.get("sites", []) or [])
        if isinstance(data.get("sites"), list) and n_raw > SOURCE_MAX:
            data["sites"] = data["sites"][:SOURCE_MAX]
            print(f"  [{sid}] 站点过多（{n_raw}），截到 {SOURCE_MAX}")
        try:
            with open(os.path.join(SOURCES_DIR, f"{sid}.json"), "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        except Exception as e:
            print(f"  [{sid}] 缓存落盘失败: {e}")
        return sid, name, data, used_url, None, False

    # 8 个源并发抓：3 个挂掉的源串行各等 20 秒，光等就 60 秒
    with ThreadPoolExecutor(max_workers=min(8, len(cfg["sources"]))) as ex:
        results = list(ex.map(_grab, cfg["sources"]))
    for sid, name, data, used_url, err, cached in results:
        if data is None:
            status.append({"id": sid, "name": name, "ok": False, "cached": False, "error": err})
            print(f"[{sid}] 全部失败: {err}")
            continue
        if cached:
            status.append({"id": sid, "name": name, "ok": True, "cached": True, "error": None})
            print(f"[{sid}] 沿用缓存")
        else:
            status.append({"id": sid, "name": name, "ok": True, "cached": False, "used_url": used_url})
            print(f"[{sid}] 成功，站点 {len(data.get('sites', []))}")
        fetched.append((sid, name, data))

    # 聚合
    merged = merge(fetched)
    if merged:
        # 清空所有旧直播源，只保留央视/卫视
        merged["lives"] = []
        cctv = None
        _t_stage = time.time()
        try:
            signal.signal(signal.SIGALRM, _on_budget)
            signal.alarm(max(60, int(UPDATE_BUDGET_SEC - (time.time() - _T0))))
            print("[budget] 已设置 %d 秒硬上限，到点强制收尾" % max(60, int(UPDATE_BUDGET_SEC - (time.time() - _T0))))
        except Exception:
            pass
        live_path = os.path.join(OUTPUT_DIR, "cctv_live.txt")
        if REFRESH_LIVE:
            print("[live] 今天刷新直播源")
            try:
                cctv = build_cctv_live()
            except _BudgetStop:
                _BUDGET_STOP["hit"] = True
                print("[budget] 卫视探测到点中断，改用旧 cctv_live.txt")
                cctv = None
        else:
            print("[live] 非刷新日，沿用现有直播清单")
        if not cctv and os.path.exists(live_path):
            # 没重抓或重抓失败：只要旧文件还在，就继续挂上去，别让直播入口消失
            cctv = {
                "name": "抓取直播台",
                "url": "https://lsx9988.github.io/my-tvbox-cfg/output/cctv_live.txt",
                "group": "直播台",
            }
            rows = [x.strip() for x in open(live_path, encoding="utf-8")
                    if x.strip() and not x.strip().endswith("#genre#")]
            chans = set(x.split(",", 1)[0] for x in rows)
            # 按分组统计，否则电影频道会被并进卫视数里
            _grp, _sat, _mov = "", set(), set()
            for line in open(live_path, encoding="utf-8"):
                line = line.strip()
                if not line:
                    continue
                if line.endswith("#genre#"):
                    _grp = line[:-7].strip()
                    continue
                _nm = line.split(",", 1)[0].strip()
                if _nm.startswith("CCTV"):
                    continue
                if _grp == "电影频道":
                    _mov.add(_nm)
                else:
                    _sat.add(_nm)
            cctv_cnt = len([n for n in chans if n.startswith("CCTV")])
            sat_cnt = len(_sat)
            movie_cnt = len(_mov)
            globals()["_CCTV_PROFILE"] = (cctv_cnt, sat_cnt, ("-", 0), movie_cnt)
            print("[live] 沿用 %d 台 / %d 条线路" % (len(chans), len(rows)))
        if cctv:
            merged["lives"].append(cctv)
        ysp_web = build_ysp_web_json()
        if ysp_web:
            merged["lives"].append(ysp_web)
        # 公开 FTA 入口已按要求撤下，直播只保留「抓取直播台」
        _stage("live+cctv", _t_stage)

        # 清洗直播列表（保留刚加的央视条目）
        try:
            merged["lives"] = clean_lives(merged.get("lives", []))
        except _BudgetStop:
            _BUDGET_STOP["hit"] = True
            print("[budget] 直播清洗到点，跳过")
        # 清洗点播站点（只剔死 API，JS 爬虫保留）
        try:
            merged["sites"], site_speed = clean_sites(merged.get("sites", []))
        except _BudgetStop:
            _BUDGET_STOP["hit"] = True
            print("[budget] 点播探测到点，沿用上次站点清单")
            site_speed = []
            try:
                with open(os.path.join(OUTPUT_DIR, "sites.json"), "r", encoding="utf-8") as _f:
                    _old_sites = json.load(_f).get("sites") or []
                if _old_sites:
                    merged["sites"] = _old_sites
                    print("[budget] 沿用上次 %d 个点播站" % len(_old_sites))
            except Exception:
                pass
        finally:
            try:
                signal.alarm(0)
            except Exception:
                pass
        # 强制壁纸：深蓝渐变暗色图，保证文字可读
        merged["wallpaper"] = "https://images.unsplash.com/photo-1557682250-33bd709cbe85?w=1920&q=80"

        # 首页顶部提示：更新时间 + 站点数 + 每日寄语
        QUOTES = [
            "先把眼前这一步走稳，后面的路自然会清楚一些",
            "慢一点没关系，只要方向没偏，走着走着就到了",
            "今天能做完的事别拖到明天，夜里想再多也不算数",
            "地基打得深，后面盖楼才不会慌，急着封顶容易塌",
            "心里有光的人，走夜路也能看见脚下的台阶",
            "答案不是想出来的，是一件一件做出来之后才浮现的",
            "力气别花在焦虑上，留着把手里这件事做好",
            "好日子不是等来的，是一天一天认真攒下来的",
            "坚持得久了，那些吃过的苦都会变成你的底气",
            "把今天认认真真过完，就已经算没有辜负这一天",
            "今天这一步你走了没有，别等到天黑才想起赶路",
            "你到底在等什么呢，机会不会站在原地一直等你",
            "别急，火候没到的时候，再掀盖子也蒸不熟",
            "稳住心神，事情一件一件来，乱了节奏才容易出错",
            "累了就找个地方歇一会儿，歇够了再接着往前走",
            "先把问题解决掉，抱怨留到事情做完以后再说",
            "想不明白的事先动手做，做着做着思路就通了",
            "一次只专心干好一件事，贪多反而哪件都做不成",
            "打地基的活儿最闷，但楼能盖多高全看这段",
            "台阶一级一级踩上去，回头看已经走了很远",
            "路是一寸一寸铺出来的，别嫌脚下这段太短",
            "每天往前多走一步，时间长了就拉开了距离",
            "一天只赢一小局就够，攒起来就是不错的一年",
            "一个习惯坚持二十一天，慢慢就不用咬牙提醒自己",
            "真正停下来的人才叫没到，还在走就不算输",
            "不是所有坚持都有结果，选错方向要懂得及时转弯",
            "慢不是毛病，慌里慌张把事情做乱了才是",
            "别把今天该干的活借给明天，明天有明天的难处",
            "允许自己休息一会儿，但别轻易说放弃这两个字",
            "先把事情做出来再说，边做边改总比空想强",
            "迈出第一步比什么都重要，剩下的交给后面的路",
            "你今天踩下的这一步，将来都会算数的",
            "扛过这一段难走的路，后面的坡就没那么陡了",
            "别怕走得慢，原地踏步才是真的落在后面",
            "别想太多，把手头这件事干扎实了比什么都强",
            "事情往往没有你担心的那么糟，先做了再看",
            "你比昨天的自己更清楚想要什么，这就是进步",
            "难熬的日子都会过去，记住现在别松手就行",
            "慢慢来反而比较快，把每一步踩实比赶速度重要",
            "值得的东西都要熬一段，轻易得到的也容易失去",
        ]
        today = time.strftime("%Y-%m-%d")
        # 随机选一句，且避开上一次用过的那句，避免连着几天撞同一句
        _last = ""
        try:
            with open(os.path.join(OUTPUT_DIR, "tvbox_new.json"), "r", encoding="utf-8") as _f:
                _n = (json.load(_f).get("notice") or "")
                # notice 现在是「标题\n正文」，取最后一行才是上一句
                _last = _n.split("\n")[-1].strip()
        except Exception:
            _last = ""
        _pool = [q for q in QUOTES if q.strip() != _last] or QUOTES
        quote = random.choice(_pool)
        n_sites = len(merged.get("sites", []))
        n_lives = len(merged.get("lives", []))
        prof = globals().get("_CCTV_PROFILE")
        if prof and prof[1]:
            tail = f"{prof[0]}央视+{prof[1]}卫视"
        if prof and len(prof) > 3 and prof[3]:
            tail += f"+{prof[3]}电影"
        elif prof:
            tail = f"{prof[0]}央视台"
        else:
            tail = f"{n_lives}直播入口"
        banner = quote  # 只显示句子本身，不带任何标题
        # FongMi 只认 notice（配置加载时弹一次长 Toast），warningText 它不读
        merged["notice"] = banner
        merged["warningText"] = banner
        print(f"[banner] {banner}")

        # 再次规范化 + 质量门：只要还有一处类型混合，FongMi 就会整份配置解析失败
        merged = normalize_types(merged)
        conflicts = check_type_conflicts(merged)
        if conflicts:
            print("!! 类型冲突未清除，这份配置会让 FongMi 报「配置取得失败」：")
            for f, k, c in conflicts:
                print("   %s.%s -> %s" % (f, k, c))
            sys.exit(1)

        cur_n = len(merged.get("sites", []))
        if cur_n < 100 and os.path.exists(os.path.join(OUTPUT_DIR, "tvbox_new.json")):
            print("[guard] 可用站点过少（%d），保留上一次的 tvbox_new.json" % cur_n)
            return

        # 结构烟测：字段缺失、api 非法直接拦下，别把坏配置发出去
        problems = validate_config(merged)
        if problems:
            print("!! 结构校验不通过，本次作废：")
            for p in problems[:20]:
                print("   " + p)
            sys.exit(1)

        # 相对降幅保护：比上次掉超过 30% 就中止，绝对值 100 那个门槛挡不住腰斩
        prev_n = _prev_site_count()
        if prev_n and prev_n > 50 and cur_n < prev_n * 0.7:
            print("[guard] 站点数骤降 %d → %d（-%.0f%%），本次作废，保留旧配置"
                  % (prev_n, cur_n, 100 * (1 - cur_n / prev_n)))
            sys.exit(1)

        # 主配置：tvbox_new.json（GitHub Pages 入口），原子写，避免半截文件
        new_path = os.path.join(OUTPUT_DIR, "tvbox_new.json")
        _atomic_write(new_path, json.dumps(merged, ensure_ascii=False, separators=(",", ":")))

        # 精简版：只留前 80 个（已按速度排好），手机首次加载和搜索快很多
        _lite = {k: v for k, v in merged.items() if k != "sites"}
        _lite["sites"] = merged.get("sites", [])[:LITE_MAX]
        _atomic_write(os.path.join(OUTPUT_DIR, "tvbox_lite.json"),
                      json.dumps(_lite, ensure_ascii=False, separators=(",", ":")))
        print("[lite] 精简版 %d 站" % len(_lite["sites"]))
        print("聚合完成：%d 站，%d 直播（类型校验通过）" % (
            len(merged.get("sites", [])), len(merged.get("lives", []))))

        # 额外按类型拆分输出，方便在仓库里直接浏览（FongMi 仍只用 tvbox_new.json）
        _atomic_write(os.path.join(OUTPUT_DIR, "sites.json"),
                      json.dumps({"sites": merged.get("sites", [])},
                                 ensure_ascii=False, separators=(",", ":")))
        _atomic_write(os.path.join(OUTPUT_DIR, "lives.json"),
                      json.dumps({"lives": merged.get("lives", [])},
                                 ensure_ascii=False, separators=(",", ":")))
        print("已拆分输出 sites.json / lives.json")

        # 清理 output 目录里的旧文件，只保留白名单
        KEEP = {
            "tvbox_new.json", "tvbox_lite.json", "sites.json", "lives.json",
            "cctv_live.txt", "status.json", "多仓订阅.json", "history.json",
            # 网页台桌面 UA 版直播源：由 build_ysp_web_json() 生成，必须保留否则 FongMi 取不到
            YSP_JSON_FILE,
        }
        removed = []
        for fn in os.listdir(OUTPUT_DIR):
            fp = os.path.join(OUTPUT_DIR, fn)
            if os.path.isfile(fp) and fn not in KEEP:
                os.remove(fp)
                removed.append(fn)
            elif os.path.isdir(fp) and fn != "_sources":
                # 保留 _sources 目录（原始抓取缓存），其他子目录删掉
                import shutil
                shutil.rmtree(fp, ignore_errors=True)
                removed.append(fn + "/")
        if removed:
            print(f"[cleanup] 删除旧文件：{', '.join(removed)}")

    # 多仓订阅（给影视仓用）
    repo = os.environ.get("GITHUB_REPOSITORY", "lsx9988/my-tvbox-cfg")
    sub = {"urls": []}
    for s in status:
        if s["ok"]:
            sub["urls"].append({
                "name": s["name"],
                "url": f"https://gh-proxy.com/https://raw.githubusercontent.com/{repo}/main/output/{s['id']}.json"
            })
    with open(os.path.join(OUTPUT_DIR, "多仓订阅.json"), "w", encoding="utf-8") as f:
        json.dump(sub, f, ensure_ascii=False, indent=2)

    # 状态 JSON
    with open(os.path.join(OUTPUT_DIR, "status.json"), "w", encoding="utf-8") as f:
        json.dump({"updated_at": updated_at, "sources": status}, f, ensure_ascii=False, indent=2)

    # README 更新（完整生成：状态 + 速率表）
    ok_count = sum(1 for s in status if s["ok"])
    total = len(status)
    site_count = len(merged.get("sites", []))
    live_count = len(merged.get("lives", []))
    # 历史趋势：每天一行，保留 90 天，用来看源质量是不是在退化
    hist_path = os.path.join(OUTPUT_DIR, "history.json")
    hist = []
    try:
        if os.path.exists(hist_path):
            with open(hist_path, "r", encoding="utf-8") as f:
                hist = json.load(f)
        if not isinstance(hist, list):
            hist = []
    except Exception:
        hist = []
    _prof = globals().get("_CCTV_PROFILE")
    _fast = [dt for _n, dt in (site_speed or [])]
    hist = [x for x in hist if x.get("date") != updated_at[:10]]
    hist.append({
        "date": updated_at[:10],
        "updated_at": updated_at,
        "sites": site_count,
        "sources_ok": ok_count,
        "cctv": _prof[0] if _prof else 0,
        "sat": _prof[1] if _prof else 0,
        "avg_ms": int(sum(_fast) / len(_fast)) if _fast else 0,
    })
    hist = hist[-90:]
    _atomic_write(hist_path, json.dumps(hist, ensure_ascii=False, indent=1))
    print("[history] 已记录 %d 天" % len(hist))

    readme_path = os.path.join(ROOT, "README.md")

    # 直播台数：lives 里存的是「组」，真实台数要从 cctv_live.txt 的频道名数出来
    live_total = 0
    try:
        _lp = os.path.join(OUTPUT_DIR, "cctv_live.txt")
        if os.path.exists(_lp):
            _names = set()
            with open(_lp, "r", encoding="utf-8") as _f:
                for _ln in _f:
                    _ln = _ln.strip()
                    if not _ln or _ln.endswith(",#genre#"):
                        continue
                    _nm = _ln.split(",")[0].strip()
                    if _nm:
                        _names.add(_nm)
            live_total = len(_names)
    except Exception:
        live_total = 0
    if not live_total:
        live_total = live_count

    # 生成状态块
    status_lines = [
        f"> 🔄 最近更新：{updated_at}（北京时间） · 成功 **{ok_count}/{total}** 个源 · 共 **{site_count}** 站 **{live_total}** 台直播",
        f"> 📱 手机嫌卡就用精简版：`output/tvbox_lite.json`（前 {min(LITE_MAX, site_count)} 个最快站点）",
        "",
        "| 源 | 状态 |",
        "| --- | --- |",
    ]
    for s in status:
        if s.get("cached"):
            status_lines.append(f"| {s['name']} | 📦 缓存 |")
        elif s["ok"]:
            status_lines.append(f"| {s['name']} | ✅ |")
        else:
            err = (s.get("error") or "")[:40].replace("|", "/")
            status_lines.append(f"| {s['name']} | ❌ {err} |")

    # 生成点播速率表（前15，带真实速度）
    speed_map = {name: dt for name, dt in site_speed} if site_speed else {}
    site_lines = ["", "### 点播源 TOP 15（按速度排序）", "", "| 排名 | 名称 | 延迟 |", "| :---: | --- | :---: |"]
    for i, s in enumerate(merged.get("sites", [])[:15]):
        raw_name = s.get("name", "?")
        # 清理名字：去掉 | 和多余前缀，避免表格错乱
        name = raw_name.replace("|", "").replace("影视", "").replace("️", "").strip()
        if not name:
            name = raw_name[:10]
        dt = speed_map.get(raw_name)
        speed_str = f"{dt}ms" if dt else "爬虫"
        site_lines.append(f"| {i+1} | {name} | {speed_str} |")

    # 生成直播部分：央视官网直连，附最快频道实测延迟
    live_lines = ["", "### 抓取直播台", "", "| 项目 | 数量 | 最快频道 | 延迟 |", "| :---: | :---: | --- | :---: |"]
    tv_profile = globals().get("_CCTV_PROFILE")
    if tv_profile:
        cctv_cnt, tv_cnt, fastest = tv_profile[:3]
        mv_cnt = tv_profile[3] if len(tv_profile) > 3 else 0
        if fastest[1]:
            live_lines.append(f"| 央视频道 | {cctv_cnt} | {fastest[0]} | {fastest[1]}ms |")
        else:
            live_lines.append(f"| 央视频道 | {cctv_cnt} | 沿用上周清单 | — |")
        if tv_cnt:
            live_lines.append(f"| 卫视频道 | {tv_cnt} | — | — |")
        if mv_cnt:
            live_lines.append(f"| 电影频道 | {mv_cnt} | — | — |")
        live_lines.append("")
        if tv_cnt:
            live_lines.append(
                f"> 央视 **{cctv_cnt}** 个台直连央视官网（tv.cctv.com）CDN，不依赖任何第三方；"
                f"卫视 **{tv_cnt}** 个取自公开清单与运营商 IPTV 公网转播；标注（可用）为实测抓流通过、排前，标注（未实测）为探测超时、保留待本地网络验证、排后"
                + (f"；电影频道 **{mv_cnt}** 个优先官方，官网无公开流的退回运营商持牌转播" if mv_cnt else "")
                + "。完整列表见 `cctv_live.txt`")
        else:
            live_lines.append(
                f"> 共 **{cctv_cnt}** 个台，直接取央视官网（tv.cctv.com）的播放地址，"
                "不依赖任何第三方搬运站；完整列表见 `cctv_live.txt`")
    else:
        live_lines.append(f"| 央视 + 卫视 | {live_total} | 本周沿用上周清单 | — |")
        live_lines.append("")
        live_lines.append(
            f"> 共 **{live_total}** 台：央视直连官方 CDN，卫视走运营商 IPTV 公网转播，"
            "不依赖第三方搬运站；每**周一**自动重测刷新，完整列表见 `cctv_live.txt`")

    block = "<!-- STATUS_START -->\n" + "\n".join(status_lines) + "\n" + "\n".join(site_lines) + "\n" + "\n".join(live_lines) + "\n<!-- STATUS_END -->"

    # 读现有 README，替换状态块
    if os.path.exists(readme_path):
        with open(readme_path, "r", encoding="utf-8") as f:
            readme = f.read()
        import re
        start = "<!-- STATUS_START -->"
        end = "<!-- STATUS_END -->"
        if start in readme and end in readme:
            readme = re.sub(re.escape(start) + r".*?" + re.escape(end),
                        lambda _m: block, readme, flags=re.S)
        else:
            # 没有标记，追加到末尾
            readme += "\n\n" + block
        # 描述性文案跟着功能一起改，避免越写越旧
        readme = re.sub(r"首页顶部显示[^\n]*",
                        "首页提示随机显示一句话（无标题，每天不同）", readme)
        # 顶部徽章跟着真实数据走，别留写死的旧数字
        key = f"{site_count} 站"
        live_n = live_total
        readme = re.sub(r"badge/sites-[^)]*", "badge/sites-" + urllib.parse.quote(key) + "-green", readme)
        readme = re.sub(r"badge/live-[^)]*", "badge/live-" + urllib.parse.quote(str(live_n) + " 台") + "-orange", readme)
        # 功能特点里的台数也是写死的，跟着真实数据走
        tv_prof = globals().get("_CCTV_PROFILE")
        if tv_prof:
            readme = re.sub(r"央视 \d+ 台直连", "央视 %d 台直连" % tv_prof[0], readme)
        with open(readme_path, "w", encoding="utf-8") as f:
            f.write(readme)
    else:
        # 没有 README，生成一个简单的
        with open(readme_path, "w", encoding="utf-8") as f:
            f.write(f"# TVBox Config\n\n{block}\n")

    # 官方客户端下载页：每天同步 FongMi 最新版，链接可长期分享
    try:
        build_download_page()
    except Exception as e:
        print("[dl] 生成失败：%s" % e)

    # 探测线程池里可能还有阻塞在网络上的非守护 worker；正常 return 时解释器会
    # join 这些线程，请求一旦挂住就拖住 job 直到 30 分钟超时被取消、Commit 被跳过。
    # 产物已全部落盘，统一 flush 后直接终结进程，不让残留线程拖住收尾。
    if _BUDGET_STOP["hit"]:
        print("[budget] 已收尾并落盘，强制退出避免残留探测线程拖住 job", flush=True)
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(0)


if __name__ == "__main__":
    main()
