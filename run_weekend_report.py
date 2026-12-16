#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
周一早间《周末全球与A/美股重磅要闻早报》生成器（每周一北京时间 07:00 自动运行）
覆盖维度：
1. 周一早盘全球期货与7x24跨资产实时反应（纳指/标普期货、COMEX黄金/白银、原油、美元、美债、比特币 + 核心关注ETF上周五收盘基准）
2. 国内与A股周末 48~60 小时重磅政策、部委动态、产业利好与今日 A 股开盘板块催化（新浪 7x24 多频道深度回溯 + Google News 中文财经）
3. 海外宏观、美联储、关税/地缘与华尔街周度板块风向（Google News US 深度检索）
4. 美股核心标的周末专项情报（QQQ / 半导体 SOXX·SOXL·SOXS 及十大权重 NVDA·AMD·AVGO·MU·TSM / 黄金金矿 GDXU·GDXD）
5. 本周中美重磅财经日历与交易雷区预警
"""
from __future__ import annotations

import argparse
import datetime as dt
import email.utils
import logging
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import litellm
import pandas as pd
import requests
import yfinance as yf

from src.config import get_config, setup_env
from src.notification_sender.email_sender import EmailSender

setup_env()
if os.getenv("GITHUB_ACTIONS") != "true" and os.getenv("USE_PROXY", "false").lower() == "true":
    proxy_host = os.getenv("PROXY_HOST", "127.0.0.1")
    proxy_port = os.getenv("PROXY_PORT", "7897")
    proxy_url = f"http://{proxy_host}:{proxy_port}"
    os.environ["http_proxy"] = proxy_url
    os.environ["https_proxy"] = proxy_url

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
)
logger = logging.getLogger("weekend_report")

BJ_TZ = ZoneInfo("Asia/Shanghai")
NY_TZ = ZoneInfo("America/New_York")

MONDAY_FUTURES_AND_CROSS_ASSETS: List[Tuple[str, str]] = [
    ("NQ=F", "纳指100期货 (周一早盘)"),
    ("ES=F", "标普500期货 (周一早盘)"),
    ("YM=F", "道指期货 (周一早盘)"),
    ("GC=F", "COMEX黄金期货 (周一早盘)"),
    ("SI=F", "COMEX白银期货"),
    ("CL=F", "WTI原油期货"),
    ("DX-Y.NYB", "美元指数 (DXY)"),
    ("^TNX", "10年期美债收益率"),
    ("BTC-USD", "比特币 (周末7x24情绪)"),
]

FRIDAY_WATCHLIST_BENCHMARKS: List[Tuple[str, str]] = [
    ("QQQ", "纳指100 ETF"),
    ("SOXX", "半导体基准 ETF"),
    ("SOXL", "3倍做多半导体"),
    ("SOXS", "3倍做空半导体"),
    ("GDXU", "3倍做多金矿"),
    ("GDXD", "3倍做空金矿"),
    ("NVDA", "英伟达"),
    ("AMD", "超威半导体"),
    ("AVGO", "博通"),
    ("MU", "美光科技"),
    ("TSM", "台积电ADR"),
]


def fmt_us_pct(val: Optional[float]) -> str:
    if val is None or pd.isna(val):
        return "—"
    v = float(val)
    sign = "+" if v > 0 else ""
    icon = "🟢" if v > 0 else ("🔴" if v < 0 else "⚪")
    return f"{icon} {sign}{v:.2f}%"


def fetch_cross_asset_quote(symbol: str, fetch_news: bool = False) -> Dict[str, Any]:
    out: Dict[str, Any] = {"symbol": symbol, "ok": False, "news": []}
    try:
        ticker = yf.Ticker(symbol)
        hd = ticker.history(period="10d", interval="1d", auto_adjust=False)
        if hd is None or hd.empty:
            return out
        hd = hd.dropna(subset=["Close"])
        if hd.empty:
            return out

        last_d_row = hd.iloc[-1]
        prev_d_row = hd.iloc[-2] if len(hd) >= 2 else last_d_row
        last_d_date = pd.Timestamp(hd.index[-1]).date()
        last_d_close = float(last_d_row["Close"])
        prev_d_close = float(prev_d_row["Close"])
        d_chg_pct = round(((last_d_close - prev_d_close) / prev_d_close) * 100.0, 2) if prev_d_close else 0.0

        live_price = last_d_close
        live_chg_pct = d_chg_pct
        live_time_str = last_d_date.isoformat()

        try:
            h5 = ticker.history(period="5d", interval="5m", prepost=True, auto_adjust=False)
            if h5 is not None and not h5.empty:
                h5_bj = h5.copy()
                h5_bj.index = h5_bj.index.tz_convert(BJ_TZ)
                last_5m_price = float(h5_bj["Close"].iloc[-1])
                last_5m_ts = h5_bj.index[-1]
                # 若 5m 最新时间比日线最新日期更新（例如周一早间 CME 期货开盘），以上周五日线收盘为基准算早盘跳空/涨跌
                ref_base = last_d_close if last_5m_ts.astimezone(NY_TZ).date() > last_d_date else prev_d_close
                if ref_base > 0:
                    live_price = last_5m_price
                    live_chg_pct = round(((live_price - ref_base) / ref_base) * 100.0, 2)
                    live_time_str = last_5m_ts.strftime("%m-%d %H:%M BJ")
        except Exception:
            pass

        chg_5d = None
        if len(hd) >= 6 and float(hd["Close"].iloc[-6]) > 0:
            base5 = float(hd["Close"].iloc[-6])
            chg_5d = round(((live_price - base5) / base5) * 100.0, 2)

        out.update(
            {
                "ok": True,
                "fri_close": round(last_d_close, 2),
                "fri_chg_pct": d_chg_pct,
                "live_price": round(live_price, 2),
                "live_chg_pct": live_chg_pct,
                "chg_5d_pct": chg_5d,
                "live_time": live_time_str,
            }
        )

        if fetch_news:
            parsed_news: List[str] = []
            for item in (ticker.news or [])[:4]:
                content = item.get("content") if isinstance(item, dict) else None
                if isinstance(content, dict):
                    title = (content.get("title") or "").strip()
                    pub = (content.get("pubDate") or content.get("displayTime") or "")[:16].replace("T", " ")
                    summary = (content.get("summary") or "").strip()[:140]
                    if title:
                        parsed_news.append(f"- [{symbol} | {pub}] {title}" + (f" — {summary}" if summary else ""))
            out["news"] = parsed_news
    except Exception as exc:
        logger.warning("Quote fetch skipped for %s: %s", symbol, exc)
    return out


def fetch_google_rss(query: str, lang: str = "en", max_items: int = 8) -> List[str]:
    if lang == "zh":
        url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
        tz = BJ_TZ
        tz_label = "BJ"
    else:
        url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"
        tz = NY_TZ
        tz_label = "ET"

    items_out: List[str] = []
    try:
        resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=14)
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
        for item in root.findall(".//item")[:max_items]:
            title = (item.findtext("title") or "").strip()
            pub_date = (item.findtext("pubDate") or "").strip()
            ts_str = ""
            if pub_date:
                try:
                    dt_obj = email.utils.parsedate_to_datetime(pub_date).astimezone(tz)
                    ts_str = dt_obj.strftime(f"%m-%d %H:%M {tz_label}")
                except Exception:
                    ts_str = pub_date[:16]
            if title:
                items_out.append(f"- [{ts_str}] {title}" if ts_str else f"- {title}")
    except Exception as exc:
        logger.warning("Google RSS warning (%s): %s", query[:40], exc)
    return items_out


def fetch_sina_weekend_telegraph(now_bj: dt.datetime) -> List[str]:
    """深度回溯周末 60 小时新浪 7x24 财经电报（沪深股市频道 + 全球宏观重磅频道）"""
    cutoff = now_bj - dt.timedelta(hours=64)
    collected: List[str] = []
    seen = set()

    key_terms = (
        "国务院", "央行", "证监会", "发改委", "工信部", "财政部", "商务部", "政治局", "国常会",
        "A股", "板块", "芯片", "半导体", "人工智能", "算力", "机器人", "新能源", "固态电池",
        "光伏", "消费", "地产", "并购", "回购", "关税", "美联储", "降息", "通胀", "非农",
        "黄金", "金价", "原油", "中东", "英伟达", "特斯拉", "苹果", "华为", "券商", "ETF",
    )

    for tag_id, max_pages in [(10, 7), (0, 7)]:
        for page in range(1, max_pages + 1):
            try:
                url = (
                    f"https://zhibo.sina.com.cn/api/zhibo/feed?"
                    f"page={page}&page_size=30&zhibo_id=152&tag_id={tag_id}&dire=f&dpc=1"
                )
                r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=12)
                feed_list = r.json().get("result", {}).get("data", {}).get("feed", {}).get("list", [])
                for it in feed_list:
                    ctime = str(it.get("create_time") or "").strip()
                    text = re.sub(r"<[^>]+>", "", str(it.get("rich_text") or "")).strip()
                    if not text:
                        continue
                    if ctime and len(ctime) >= 16:
                        try:
                            item_dt = dt.datetime.strptime(ctime[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ_TZ)
                            if item_dt < cutoff:
                                continue
                        except Exception:
                            pass
                    if tag_id == 0 and not any(k in text for k in key_terms):
                        continue
                    dedup_k = text[:36]
                    if dedup_k in seen:
                        continue
                    seen.add(dedup_k)
                    short_ts = ctime[5:16] if len(ctime) >= 16 else ctime
                    collected.append(f"- [{short_ts} BJ] {text[:220]}")
            except Exception as exc:
                logger.debug("Sina weekend feed tag=%s page=%s warning: %s", tag_id, page, exc)

    return collected[:55]


def build_weekend_markdown_and_context(now_bj: dt.datetime) -> Tuple[str, str]:
    logger.info("Fetching Monday morning futures & cross-asset reaction...")
    futures_rows = [(sym, name, fetch_cross_asset_quote(sym, fetch_news=False)) for sym, name in MONDAY_FUTURES_AND_CROSS_ASSETS]

    logger.info("Fetching Friday closing benchmarks & weekend ticker news...")
    bench_rows = [
        (sym, name, fetch_cross_asset_quote(sym, fetch_news=(sym in ("QQQ", "SOXX", "NVDA", "AMD", "AVGO", "MU", "TSM"))))
        for sym, name in FRIDAY_WATCHLIST_BENCHMARKS
    ]

    logger.info("Fetching weekend 60h Sina 7x24 telegraph...")
    sina_weekend = fetch_sina_weekend_telegraph(now_bj)

    logger.info("Fetching Chinese weekend policy & A-share sector RSS...")
    cn_policy_rss = fetch_google_rss("(证监会 OR 央行 OR 国务院 OR 发改委 OR 工信部 OR 财政部) 财经 OR A股 when:3d", lang="zh", max_items=10)
    cn_sector_rss = fetch_google_rss("(A股 OR 券商策略 OR 板块) (芯片 OR 人工智能 OR 算力 OR 机器人 OR 新能源 OR 消费 OR 并购) when:3d", lang="zh", max_items=10)

    logger.info("Fetching US macro, sector, semiconductor, gold & week-ahead calendar RSS...")
    us_macro_rss = fetch_google_rss("(Wall Street OR Federal Reserve OR tariffs OR Treasury yields OR week ahead) stock market when:3d", lang="en", max_items=10)
    us_semi_rss = fetch_google_rss("(SOXX OR Nvidia NVDA OR AMD OR Broadcom AVGO OR Micron MU OR TSMC OR semiconductor chip) when:3d", lang="en", max_items=10)
    us_gold_rss = fetch_google_rss("(Gold price OR gold miners OR Newmont OR GDX OR central bank gold OR geopolitical) when:3d", lang="en", max_items=8)
    us_cal_rss = fetch_google_rss('("week ahead" OR "economic calendar" OR "earnings this week" OR CPI OR Fed) stocks when:3d', lang="en", max_items=8)

    lines: List[str] = []

    # 表一：周一早盘全球期货与跨资产风向标
    lines.append("## 一、 周一早盘全球期货与跨资产实时风向标")
    lines.append("| 跨资产指标 | 代码 | 周一早盘最新 | 早盘/周末变动 | 上周五收盘 | 近5日累计 | 最新行情时间 |")
    lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: |")
    any_futures = False
    for sym, name, q in futures_rows:
        if not q.get("ok"):
            continue
        any_futures = True
        c5 = f"{q['chg_5d_pct']:+.2f}%" if q.get("chg_5d_pct") is not None else "—"
        lines.append(
            f"| **{name}** | `{sym}` | **{q['live_price']}** | {fmt_us_pct(q['live_chg_pct'])} | "
            f"{q['fri_close']} | {c5} | `{q['live_time']}` |"
        )
    if not any_futures:
        lines.append("| 跨资产期货数据暂未返回 | — | — | — | — | — | — |")
    lines.append("")

    # 表二：核心关注标的上周五收盘水位基准（本周开盘锚点）
    lines.append("## 二、 核心关注标的上周五收盘水位基准（本周开局锚点）")
    lines.append("| 标的 | 名称 | 上周五收盘价 | 上周五涨跌 | 近5日累计 | 最新盘前/夜盘参考 |")
    lines.append("| :---: | :--- | :---: | :---: | :---: | :---: |")
    for sym, name, q in bench_rows:
        if not q.get("ok"):
            continue
        c5 = f"{q['chg_5d_pct']:+.2f}%" if q.get("chg_5d_pct") is not None else "—"
        ext_ref = f"{q['live_price']} ({fmt_us_pct(q['live_chg_pct'])})" if q["live_price"] != q["fri_close"] else "待美股周一盘前开启"
        lines.append(f"| **`{sym}`** | {name} | **{q['fri_close']}** | {fmt_us_pct(q['fri_chg_pct'])} | {c5} | {ext_ref} |")
    lines.append("")

    data_tables_md = "\n".join(lines)

    # 组装多源去重情报池供大模型深度提炼
    news_sections: List[str] = []
    seen_lines = set()

    def _add_bucket(title: str, items: List[str]) -> None:
        clean_items: List[str] = []
        for it in items:
            key = re.sub(r"^-\s*\[[^\]]+\]\s*", "", it)[:32]
            if key not in seen_lines:
                seen_lines.add(key)
                clean_items.append(it)
        if clean_items:
            news_sections.append(f"### {title}\n" + "\n".join(clean_items))

    _add_bucket("国内与全球周末 7x24 实时财经电报（新浪财经回溯）", sina_weekend)
    _add_bucket("国内部委政策与监管周末要闻（Google News 中文）", cn_policy_rss)
    _add_bucket("A股周末券商策略与热门行业催化（Google News 中文）", cn_sector_rss)
    _add_bucket("华尔街宏观、美联储、关税与地缘周末要闻", us_macro_rss)
    _add_bucket("美股半导体（SOXX / NVDA / AMD / AVGO / MU / TSM）周末情报", us_semi_rss)
    _add_bucket("黄金、金矿与避险资产周末情报", us_gold_rss)
    _add_bucket("本周全球重磅财经日历与财报前瞻线索", us_cal_rss)

    yf_direct_news: List[str] = []
    for _, _, q in bench_rows:
        yf_direct_news.extend(q.get("news") or [])
    _add_bucket("Yahoo Finance 核心持仓个股周末直连资讯", yf_direct_news[:18])

    llm_context = f"{data_tables_md}\n\n## 周末 60 小时多源采集新闻池\n\n" + "\n\n".join(news_sections)
    return data_tables_md, llm_context


def call_weekend_llm_analysis(bj_date_str: str, llm_context: str) -> str:
    cfg = get_config()
    primary_model = cfg.litellm_model or "gemini/gemini-4-hydrogen"
    fallbacks = list(
        cfg.litellm_fallback_models
        or ["gemini/gemini-3.8-flash", "gemini/gemini-3.6-flash", "gemini/gemini-3.5-flash-lite"]
    )
    models_to_try = [primary_model] + [m for m in fallbacks if m != primary_model]
    api_key = os.getenv("GEMINI_API_KEY") or cfg.gemini_api_key

    prompt = f"""你是一位横跨 A 股与华尔街美股的首席宏观及多资产策略师。当前是北京时间 **{bj_date_str} 周一早上**（A股即将于 09:30 开盘，美股期货早盘已开启交易）。
请基于下方刚刚采集的【周一早盘全球期货实时反应、上周五核心标的收盘基准、以及过去整个周末（周六~周一早间）的中美政策/行业/个股全量新闻池】，撰写一份高密度、强实战导向的《周一早报：周末全球与A/美股重磅要闻总览》。

请严格按以下 Markdown 章节输出（中文，全部基于下方真实采集数据与新闻，严禁编造或空泛套话）：

### 🎯 一、 周末全局核心定调与周一早盘期货反应
- **周末最大增量变量**：用 3~4 条核心结论概括本周末国内外最重要的宏观/政策/地缘事件。
- **周一早盘资金态度**：结合【周一早盘全球期货与跨资产实时风向标】（纳指期货 `NQ=F`、标普期货 `ES=F`、COMEX黄金 `GC=F`、原油、美元、比特币周末表现），判断早盘全球资金处于 **进攻 (Risk-On)** 还是 **避险 (Risk-Off)** 模式，给出本周开局情绪评分（0~100）。

### 🇨🇳 二、 国内周末重磅政策与今日（周一）A股板块异动前瞻
- **周末国内重磅消息梳理**：逐条提炼周末国务院/央行/证监会/发改委/工信部及重大产业新闻（保留消息核心数据与出处时间），每条明确标注 **【利好/利空映射板块】**。
- **今日 09:30 A股开盘风口预判**：综合周末发酵热度与券商策略共识，点名今日 A 股开盘最值得重点盯盘的 **2~4 个潜在领涨板块/题材方向**，以及需要规避的利空承压方向。

### 🇺🇸 三、 海外宏观地缘与美股新资金关注板块线索
- 提炼周末海外重磅动态（美联储官员表态/利率预期、关税贸易、地缘局势、AI算力基建/电力核电/生物医药/金融能源等行业新催化），回答：**周末是否有新的美股板块出现政策或产业级利好、值得本周重点跟踪资金流入？**

### 🔬 四、 美股核心关注标的周末情报（QQQ · 半导体3X · 金矿3X）
- **半导体链（`SOXX` / `SOXL` / `SOXS` 及 `NVDA`·`AMD`·`AVGO`·`MU`·`TSM` 等权重股）**：汇总周末涉及芯片供应链、AI 大厂资本开支、出口管制或新品/订单的关键新闻，结合纳指期货早盘方向评估本周初段多空倾向。
- **黄金与三倍金矿（`GC=F` / `GDXU` / `GDXD`）**：结合周末地缘避险情绪、美元美债动向及周一早盘期金表现，给出周初观察逻辑。
- **纳指 `QQQ`**：给出本周开局核心参考支撑/压力锚点（基于上周五收盘基准）。

### 📅 五、 本周中美重磅财经日历与交易雷区预警
- 根据新闻池线索梳理本周即将登场的关键事件（如重要经济数据、央行决议/讲话、重磅科技股财报、国内重要会议或解禁/交割节点），提醒本周哪几天是波动放大窗口。

---
以下为实时抓取的周一早盘跨资产数据与周末 60 小时新闻池：

{llm_context}"""

    litellm.drop_params = True
    last_err: Optional[Exception] = None
    for model_name in models_to_try:
        try:
            logger.info("Calling LLM model: %s ...", model_name)
            resp = litellm.completion(
                model=model_name,
                messages=[{"role": "user", "content": prompt}],
                api_key=api_key,
            )
            content = (resp.choices[0].message.content or "").strip()
            if content:
                return (
                    content
                    + f"\n\n---\n*🤖 分析生成模型：`{model_name}` ｜ 免责声明：本周一早报汇总周末公开财经资讯与早盘期货数据，仅供投研参考，不构成投资建议。*"
                )
        except Exception as exc:
            logger.warning("Model %s failed: %s", model_name, exc)
            last_err = exc
    raise RuntimeError(f"All configured LLM models failed. Last error: {last_err}")


def is_email_already_delivered(subject: str, min_sent_utc: dt.datetime) -> bool:
    """检查 Gmail 收件箱是否已在周一早间收到相同主题早报，彻底杜绝重复发信（异常时自动放行确保必达）"""
    sender_addr = (os.getenv("EMAIL_SENDER") or "").strip()
    sender_pwd = (os.getenv("EMAIL_PASSWORD") or "").strip()
    if not sender_addr or not sender_pwd or "@gmail.com" not in sender_addr.lower():
        return False
    try:
        import email as py_email
        import email.header as py_hdr
        import imaplib

        with imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=12) as imap:
            imap.login(sender_addr, sender_pwd)
            imap.select("INBOX", readonly=True)
            typ, data = imap.search(None, "ALL")
            if typ != "OK" or not data or not data[0]:
                return False
            for mid in reversed(data[0].split()[-35:]):
                _, msg_data = imap.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (DATE SUBJECT)])")
                if not msg_data or not isinstance(msg_data[0], tuple):
                    continue
                msg = py_email.message_from_bytes(msg_data[0][1])
                parts = py_hdr.decode_header(msg.get("Subject", ""))
                decoded_subj = "".join(
                    (p.decode(enc or "utf-8", errors="replace") if isinstance(p, bytes) else str(p))
                    for p, enc in parts
                ).strip()
                if decoded_subj != subject.strip():
                    continue
                date_hdr = (msg.get("Date") or "").strip()
                if date_hdr:
                    sent_dt = email.utils.parsedate_to_datetime(date_hdr).astimezone(dt.timezone.utc)
                    if sent_dt < min_sent_utc:
                        continue
                logger.info("Gmail Dedup: '%s' already delivered (Date: %s). Skipping duplicate.", subject, date_hdr)
                return True
    except Exception as exc:
        logger.warning("Gmail IMAP dedup check skipped (fail-open to guarantee delivery): %s", exc)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Monday Morning Weekend Financial News Briefing (07:00 CST)")
    parser.add_argument("--force-run", action="store_true", help="跳过周一日期检查强制运行")
    parser.add_argument("--allow-duplicate", action="store_true", help="允许在同一周一重复发送早报")
    args = parser.parse_args()

    now_bj = dt.datetime.now(BJ_TZ)
    now_ny = dt.datetime.now(NY_TZ)
    bj_date_str = now_bj.strftime("%Y-%m-%d")

    if not args.force_run:
        if now_bj.weekday() != 0 or not (6 <= now_bj.hour < 14):
            logger.info("Skipping weekend briefing: current BJ time (%s) is outside Monday 06:00-13:59 window.", now_bj.strftime("%Y-%m-%d %H:%M"))
            return 0

    subject = f"🗞️ 周一早报 | 周末中美重磅要闻 · 今日A股板块催化 · 美股半导体与黄金前瞻 - {bj_date_str}"
    min_sent_utc = dt.datetime.combine(now_bj.date(), dt.time(6, 0), tzinfo=BJ_TZ).astimezone(dt.timezone.utc)

    if not args.allow_duplicate and is_email_already_delivered(subject, min_sent_utc):
        return 0

    logger.info("Starting 周一早间周末要闻早报 (%s)...", bj_date_str)
    data_tables_md, llm_context = build_weekend_markdown_and_context(now_bj)
    ai_analysis_md = call_weekend_llm_analysis(bj_date_str, llm_context)

    header_md = (
        f"# 🗞️ 周一早报：周末全球与A/美股重磅要闻总览（{bj_date_str}）\n\n"
        f"> **推送时段**：每周一北京时间 `07:00` 启动（A股开盘前全局前瞻 & 美股新周开局定调）  \n"
        f"> **生成时间**：北京时间 `{now_bj.strftime('%Y-%m-%d %H:%M')}` ｜ 美东 `{now_ny.strftime('%Y-%m-%d %H:%M %Z')}`  \n"
        f"> **覆盖范围**：周一早盘纳指/黄金期货实时反应 ｜ 国内周末政策与今日A股异动板块 ｜ 海外宏观与美股核心标的（`QQQ`/`SOXX`/`SOXL`/`SOXS`/`GDXU`/`GDXD`）周末情报\n\n"
        f"---\n\n"
    )
    full_report_md = f"{header_md}{ai_analysis_md}\n\n---\n\n{data_tables_md}\n"

    reports_dir = Path("reports")
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_file = reports_dir / f"weekend_briefing_{now_bj.strftime('%Y%m%d')}.md"
    report_file.write_text(full_report_md, encoding="utf-8")
    logger.info("Saved weekend briefing to %s", report_file)

    cfg = get_config()
    sender = EmailSender(cfg)
    if sender._is_email_configured():
        if not args.allow_duplicate and is_email_already_delivered(subject, min_sent_utc):
            return 0
        ok = sender.send_to_email(content=full_report_md, subject=subject)
        if not ok:
            logger.error("Failed to send weekend briefing email!")
            return 1
        logger.info("Successfully sent email with subject: %s", subject)
    else:
        logger.warning("Email not configured; report saved locally only.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
