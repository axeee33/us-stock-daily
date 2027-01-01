#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
周一早间《周末全球与A/美股重磅要闻早报》生成器（每周一北京时间 07:25 自动运行）
v2 升级亮点：
1. 调度延后至周一 07:25 BJ（美东周日 18:25/19:25），确保 CME 股指与黄金期货真正开盘出新 K 线！
2. 彻底修复“上周五旧价冒充周一早盘 + 涨跌幅基准错位”硬伤：严格校验 5m K 线时间戳是否为最新交易时段（且结合 fast_info 补齐早盘首段实时价）；若交易所休市尚未出新价，明确标注“(休市未开盘)”并严禁 AI 误判为早盘大涨！
3. 顶部【⚡ 30秒一屏决策卡】+ 5~6列手机友好紧凑表格 + 总字数精炼可控。
4. 新闻强制带 `[时间 | 来源]` 并过滤 >72h 旧闻，优先排序权威财经媒体。
5. 免费大模型 503/429 退避重试链，显著降低掉到 flash-lite 概率。
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import email.utils
import io
import logging
import os
import re
import ssl
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import litellm
import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.ssl_ import create_urllib3_context
import yfinance as yf

from src.config import get_config, setup_env
from src.notification_sender.email_sender import EmailSender
from report_ux import (
    NewsHistoryTracker,
    READABLE_STYLE_RULES,
    install_readable_email_css,
    polish_ai_markdown,
)

install_readable_email_css()
_LAST_WK_CN_RAW: List[str] = []
_LAST_WK_US_RAW: List[str] = []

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

TIER1_NEWS_SOURCES = (
    "reuters", "bloomberg", "wall street journal", "wsj", "cnbc", "financial times",
    "barron", "marketwatch", "yahoo finance", "associated press", "ap news",
    "财联社", "证券时报", "上海证券报", "第一财经", "界面新闻", "新华社", "央视",
)

MONDAY_FUTURES_AND_CROSS_ASSETS: List[Tuple[str, str]] = [
    ("NQ=F", "纳指100期货"),
    ("ES=F", "标普500期货"),
    ("YM=F", "道指期货"),
    ("GC=F", "COMEX黄金期货"),
    ("SI=F", "COMEX白银期货"),
    ("CL=F", "WTI原油期货"),
    ("DX-Y.NYB", "美元指数(DXY)"),
    ("^TNX", "10Y美债利率"),
    ("BTC-USD", "比特币(7x24)"),
]

FRIDAY_WATCHLIST_BENCHMARKS: List[Tuple[str, str]] = [
    ("QQQ", "纳指100"),
    ("SOXX", "半导体ETF"),
    ("SOXL", "3X多半导体"),
    ("SOXS", "3X空半导体"),
    ("GDXU", "3X多金矿"),
    ("GDXD", "3X空金矿"),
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


def fetch_cross_asset_quote(symbol: str, now_bj: dt.datetime, fetch_news: bool = False) -> Dict[str, Any]:
    """拉取跨资产周一早盘实时价与上周五收盘基准，严格校验时间戳防止休市旧价冒充周一早盘！"""
    out: Dict[str, Any] = {"symbol": symbol, "ok": False, "news": [], "is_live_monday": False}
    try:
        ticker = yf.Ticker(symbol)
        hd = ticker.history(period="10d", interval="1d", auto_adjust=False)
        if hd is None or hd.empty:
            return out
        hd = hd.dropna(subset=["Close"])
        if hd.empty:
            return out

        # 确定“上周最后一个常规交易日”日线作为基准（若 1d 已经切到周一新日线，则前一行是上周五收盘）
        now_ny_date = now_bj.astimezone(NY_TZ).date()
        hd_dates = [pd.Timestamp(x).date() for x in hd.index]
        # 若最后一根日线是今日(周一)或周日夜盘新开日线，则上周收盘为倒数第二根
        if len(hd) >= 2 and hd_dates[-1] >= now_bj.date():
            fri_row = hd.iloc[-2]
            prev_fri_row = hd.iloc[-3] if len(hd) >= 3 else fri_row
            fri_date = hd_dates[-2]
        else:
            fri_row = hd.iloc[-1]
            prev_fri_row = hd.iloc[-2] if len(hd) >= 2 else fri_row
            fri_date = hd_dates[-1]

        fri_close = float(fri_row["Close"])
        prev_fri_close = float(prev_fri_row["Close"])
        fri_chg_pct = round(((fri_close - prev_fri_close) / prev_fri_close) * 100.0, 2) if prev_fri_close else 0.0

        live_price = fri_close
        live_chg_pct: Optional[float] = None
        live_time_str = f"{fri_date.strftime('%m-%d')} 收盘(待开盘)"
        is_live_monday = False

        try:
            h5 = ticker.history(period="5d", interval="5m", prepost=True, auto_adjust=False)
            if h5 is not None and not h5.empty:
                h5_bj = h5.copy()
                h5_bj.index = h5_bj.index.tz_convert(BJ_TZ)
                last_5m_ts = h5_bj.index[-1]
                last_5m_price = float(h5_bj["Close"].iloc[-1])
                age_hours = (now_bj - last_5m_ts).total_seconds() / 3600.0
                # 仅当 5m 最新K线距离当前 <= 4 小时且日期晚于上周收盘日，才视为真实周一早盘/周末实时行情！
                if age_hours <= 4.0 and last_5m_ts.astimezone(NY_TZ).date() > fri_date and fri_close > 0:
                    live_price = last_5m_price
                    live_chg_pct = round(((live_price - fri_close) / fri_close) * 100.0, 2)
                    live_time_str = last_5m_ts.strftime("%m-%d %H:%M BJ")
                    is_live_monday = True
                else:
                    live_time_str = f"{last_5m_ts.strftime('%m-%d %H:%M BJ')} (休市旧价)"
        except Exception:
            pass

        # 若期货刚开盘 5m 延迟但 fast_info 已有周一实时跳空价（与周五收盘不同），补充抓取
        if not is_live_monday and (symbol.endswith("=F") or symbol == "BTC-USD"):
            try:
                fi_px = getattr(ticker.fast_info, "last_price", None)
                if fi_px and float(fi_px) > 0 and fri_close > 0:
                    diff_ratio = abs(float(fi_px) - fri_close) / fri_close
                    if 0.0003 <= diff_ratio <= 0.15:
                        live_price = round(float(fi_px), 2)
                        live_chg_pct = round(((live_price - fri_close) / fri_close) * 100.0, 2)
                        live_time_str = f"{now_bj.strftime('%m-%d %H:%M BJ')} (实时)"
                        is_live_monday = True
            except Exception:
                pass

        chg_5d = None
        if len(hd) >= 6 and float(hd["Close"].iloc[-6]) > 0:
            base5 = float(hd["Close"].iloc[-6])
            chg_5d = round(((live_price - base5) / base5) * 100.0, 2)

        out.update(
            {
                "ok": True,
                "fri_close": round(fri_close, 2),
                "fri_chg_pct": fri_chg_pct,
                "live_price": round(live_price, 2),
                "live_chg_pct": live_chg_pct,
                "chg_5d_pct": chg_5d,
                "live_time": live_time_str,
                "is_live_monday": is_live_monday,
            }
        )

        if fetch_news:
            cutoff_utc = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=72)
            parsed_news: List[str] = []
            for item in (ticker.news or [])[:3]:
                content = item.get("content") if isinstance(item, dict) else None
                if isinstance(content, dict):
                    title = (content.get("title") or "").strip()
                    pub_raw = (content.get("pubDate") or content.get("displayTime") or "").strip()
                    provider = ((content.get("provider") or {}).get("displayName") or "Yahoo Finance").strip()
                    pub_fmt = pub_raw[:16].replace("T", " ")
                    if pub_raw:
                        try:
                            p_dt = dt.datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
                            if p_dt < cutoff_utc:
                                continue
                            pub_fmt = p_dt.astimezone(NY_TZ).strftime("%m-%d %H:%M ET")
                        except Exception:
                            pass
                    if title:
                        parsed_news.append(f"- [{symbol} | {pub_fmt} | {provider}] {title}")
            out["news"] = parsed_news
    except Exception as exc:
        logger.warning("Quote fetch skipped for %s: %s", symbol, exc)
    return out


def fetch_google_rss(query: str, lang: str = "en", max_items: int = 8, max_age_hours: int = 72) -> List[str]:
    if lang == "zh":
        url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
        tz, tz_label = BJ_TZ, "BJ"
    else:
        url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"
        tz, tz_label = NY_TZ, "ET"

    now_utc = dt.datetime.now(dt.timezone.utc)
    cutoff_utc = now_utc - dt.timedelta(hours=max_age_hours)
    ranked: List[Tuple[int, float, str]] = []
    try:
        class _TolerantSSL(HTTPAdapter):
            def init_poolmanager(self, *a: Any, **kw: Any) -> Any:
                ctx = create_urllib3_context()
                ctx.options |= getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0)
                kw["ssl_context"] = ctx
                return super().init_poolmanager(*a, **kw)

            def proxy_manager_for(self, proxy: str, **kw: Any) -> Any:
                ctx = create_urllib3_context()
                ctx.options |= getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0)
                kw["ssl_context"] = ctx
                return super().proxy_manager_for(proxy, **kw)

        sess = requests.Session()
        sess.mount("https://", _TolerantSSL(max_retries=2))
        resp = sess.get(url, headers={"User-Agent": "Mozilla/5.0", "Connection": "close"}, timeout=14)
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
        for item in root.findall(".//item")[: max_items * 2]:
            raw_title = (item.findtext("title") or "").strip()
            pub_date = (item.findtext("pubDate") or "").strip()
            src_el = item.find("source")
            source_name = (src_el.text or "").strip() if src_el is not None else ""
            if source_name and raw_title.endswith(f" - {source_name}"):
                title = raw_title[: -len(f" - {source_name}")].strip()
            else:
                title = raw_title

            ts_str = ""
            epoch = 0.0
            if pub_date:
                try:
                    dt_obj = email.utils.parsedate_to_datetime(pub_date).astimezone(dt.timezone.utc)
                    if dt_obj < cutoff_utc:
                        continue
                    epoch = dt_obj.timestamp()
                    ts_str = dt_obj.astimezone(tz).strftime(f"%m-%d %H:%M {tz_label}")
                except Exception:
                    ts_str = pub_date[:16]
            if not title:
                continue
            tag = " | ".join(x for x in (ts_str, source_name or "News") if x)
            tier = 0 if any(k in source_name.lower() for k in TIER1_NEWS_SOURCES) else 1
            ranked.append((tier, -epoch, f"- [{tag}] {title}"))
    except Exception as exc:
        logger.warning("Google RSS warning (%s): %s", query[:40], exc)

    ranked.sort(key=lambda x: (x[0], x[1]))
    return [x[2] for x in ranked[:max_items]]


def fetch_sina_weekend_telegraph(now_bj: dt.datetime) -> List[str]:
    """回溯周末 64 小时新浪 7x24 财经电报"""
    cutoff = now_bj - dt.timedelta(hours=64)
    collected: List[str] = []
    seen = set()

    key_terms = (
        "国务院", "央行", "证监会", "发改委", "工信部", "财政部", "商务部", "政治局", "国常会",
        "A股", "板块", "芯片", "半导体", "人工智能", "算力", "机器人", "新能源", "固态电池",
        "光伏", "消费", "地产", "并购", "回购", "关税", "美联储", "降息", "通胀", "非农",
        "黄金", "金价", "原油", "中东", "英伟达", "特斯拉", "苹果", "华为", "券商", "ETF",
    )

    for tag_id, max_pages in [(10, 6), (0, 6)]:
        for page in range(1, max_pages + 1):
            try:
                url = f"https://zhibo.sina.com.cn/api/zhibo/feed?page={page}&page_size=30&zhibo_id=152&tag_id={tag_id}&dire=f&dpc=1"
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
                    dedup_k = text[:34]
                    if dedup_k in seen:
                        continue
                    seen.add(dedup_k)
                    short_ts = ctime[5:16] if len(ctime) >= 16 else ctime
                    collected.append(f"- [{short_ts} BJ | 新浪7x24] {text[:200]}")
            except Exception as exc:
                logger.debug("Sina weekend feed tag=%s page=%s warning: %s", tag_id, page, exc)

    return collected[:40]


def _safe_int(val: Any) -> int:
    try:
        return int(float(str(val).strip().replace(",", "")))
    except Exception:
        return 0


def fetch_cftc_cot_futures() -> Tuple[str, List[Dict[str, Any]]]:
    """
    直连美国 CFTC 官方每周持仓报告（COT）：
    - 商品细分类 (f_disagg.txt): COMEX 黄金 (088691)、COMEX 白银 (084691) -> 总未平仓(OI) & 对冲基金(Managed Money)净多空及周变动
    - 金融期货类 (FinFutWk.txt): 纳指100期货 (209742)、标普500期货 (13874A) -> 总未平仓(OI) & 杠杆对冲基金(Leveraged Funds) / 机构资管净多空及周变动
    """
    class _TolerantSSL(HTTPAdapter):
        def init_poolmanager(self, *a: Any, **kw: Any) -> Any:
            ctx = create_urllib3_context()
            ctx.options |= getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0)
            kw["ssl_context"] = ctx
            return super().init_poolmanager(*a, **kw)

        def proxy_manager_for(self, proxy: str, **kw: Any) -> Any:
            ctx = create_urllib3_context()
            ctx.options |= getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0)
            kw["ssl_context"] = ctx
            return super().proxy_manager_for(proxy, **kw)

    sess = requests.Session()
    sess.mount("https://", _TolerantSSL(max_retries=2))
    hdrs = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/plain,*/*",
    }

    results: List[Dict[str, Any]] = []
    report_date = ""

    # 1. 金融期货 (FinFutWk.txt): 纳指100(209742) & 标普500(13874A)
    fin_targets = {"209742": ("纳指100期货", "NQ=F"), "13874A": ("标普500期货", "ES=F")}
    try:
        r_fin = sess.get("https://www.cftc.gov/dea/newcot/FinFutWk.txt", headers=hdrs, timeout=15)
        if r_fin.status_code == 200:
            found_fin: Dict[str, Dict[str, Any]] = {}
            for row in csv.reader(io.StringIO(r_fin.text)):
                if len(row) < 34:
                    continue
                code = row[3].strip()
                if code not in fin_targets:
                    continue
                rdate = row[2].strip()
                if rdate > report_date:
                    report_date = rdate
                oi = _safe_int(row[7])
                oi_chg = _safe_int(row[24])
                lev_net = _safe_int(row[14]) - _safe_int(row[15])
                lev_net_chg = _safe_int(row[31]) - _safe_int(row[32])
                am_net = _safe_int(row[11]) - _safe_int(row[12])
                am_net_chg = _safe_int(row[28]) - _safe_int(row[29])
                name, sym = fin_targets[code]
                found_fin[code] = {
                    "name": name,
                    "sym": sym,
                    "oi": oi,
                    "oi_chg": oi_chg,
                    "fund_label": "杠杆基金",
                    "fund_net": lev_net,
                    "fund_net_chg": lev_net_chg,
                    "am_net": am_net,
                    "am_net_chg": am_net_chg,
                    "report_date": rdate,
                }
            for code in ("209742", "13874A"):
                if code in found_fin:
                    results.append(found_fin[code])
    except Exception as exc:
        logger.warning("CFTC FinFutWk fetch failed: %s", exc)

    # 2. 商品细分类 (f_disagg.txt): COMEX黄金(088691) & COMEX白银(084691)
    com_targets = {"088691": ("COMEX黄金", "GC=F"), "084691": ("COMEX白银", "SI=F")}
    try:
        r_com = sess.get("https://www.cftc.gov/dea/newcot/f_disagg.txt", headers=hdrs, timeout=15)
        if r_com.status_code == 200:
            found_com: Dict[str, Dict[str, Any]] = {}
            for row in csv.reader(io.StringIO(r_com.text)):
                if len(row) < 64:
                    continue
                code = row[3].strip()
                if code not in com_targets:
                    continue
                rdate = row[2].strip()
                if rdate > report_date:
                    report_date = rdate
                oi = _safe_int(row[7])
                oi_chg = _safe_int(row[55])
                mm_net = _safe_int(row[13]) - _safe_int(row[14])
                mm_net_chg = _safe_int(row[61]) - _safe_int(row[62])
                name, sym = com_targets[code]
                found_com[code] = {
                    "name": name,
                    "sym": sym,
                    "oi": oi,
                    "oi_chg": oi_chg,
                    "fund_label": "对冲基金",
                    "fund_net": mm_net,
                    "fund_net_chg": mm_net_chg,
                    "am_net": None,
                    "am_net_chg": None,
                    "report_date": rdate,
                }
            for code in ("088691", "084691"):
                if code in found_com:
                    results.append(found_com[code])
    except Exception as exc:
        logger.warning("CFTC f_disagg fetch failed: %s", exc)

    return report_date, results


def _classify_cot_signal(oi_chg: int, fund_net: int, fund_net_chg: int) -> str:
    if oi_chg > 0 and fund_net_chg > 0:
        return "🟢 增仓+基金加多（多头延续）"
    if oi_chg > 0 and fund_net_chg < 0:
        return "🔴 增仓+基金加空（空头加码）"
    if oi_chg < 0 and fund_net_chg > 0:
        return "🟡 减仓+空头回补（反弹待确认）"
    if oi_chg < 0 and fund_net_chg < 0:
        return "⚠️ 减仓+多头获利离场"
    return "⚪ 筹码平稳"


def build_weekend_markdown_and_context(now_bj: dt.datetime) -> Tuple[str, str]:
    logger.info("Fetching Monday morning futures & cross-asset reaction...")
    futures_rows = [(sym, name, fetch_cross_asset_quote(sym, now_bj, fetch_news=False)) for sym, name in MONDAY_FUTURES_AND_CROSS_ASSETS]

    logger.info("Fetching Friday closing benchmarks & weekend ticker news...")
    bench_rows = [
        (sym, name, fetch_cross_asset_quote(sym, now_bj, fetch_news=(sym in ("QQQ", "SOXX", "NVDA", "AMD", "AVGO", "MU", "TSM"))))
        for sym, name in FRIDAY_WATCHLIST_BENCHMARKS
    ]

    logger.info("Fetching CFTC official COT futures open interest & fund positioning...")
    cot_date, cot_rows = fetch_cftc_cot_futures()

    logger.info("Fetching weekend 64h Sina 7x24 telegraph & verified RSS...")
    sina_weekend = fetch_sina_weekend_telegraph(now_bj)
    cn_policy_rss = fetch_google_rss("(证监会 OR 央行 OR 国务院 OR 发改委 OR 工信部 OR 财政部) 财经 OR A股 when:3d", lang="zh", max_items=8)
    cn_sector_rss = fetch_google_rss("(A股 OR 券商策略 OR 板块) (芯片 OR 人工智能 OR 算力 OR 机器人 OR 新能源 OR 消费 OR 并购) when:3d", lang="zh", max_items=8)
    us_macro_rss = fetch_google_rss("(Wall Street OR Federal Reserve OR tariffs OR Treasury yields OR week ahead) stock market when:3d", lang="en", max_items=8)
    us_semi_rss = fetch_google_rss("(SOXX OR Nvidia NVDA OR AMD OR Broadcom AVGO OR Micron MU OR TSMC OR semiconductor chip) when:3d", lang="en", max_items=8)
    us_gold_rss = fetch_google_rss("(Gold price OR gold miners OR Newmont OR GDX OR geopolitical) when:3d", lang="en", max_items=6)
    us_cal_rss = fetch_google_rss('("week ahead" OR "economic calendar" OR "earnings this week" OR CPI OR Fed) stocks when:3d', lang="en", max_items=6)

    lines: List[str] = []

    live_cnt = sum(1 for sym, _, q in futures_rows if sym.endswith("=F") and q.get("is_live_monday"))
    lines.append("## 一、 周一早盘全球期货与跨资产风向标")
    if live_cnt == 0:
        lines.append("> ⚠️ **注**：当前 CME 期货尚未产生周一最新成交 K 线（或遇欧美假期休市），下表价格为上一交易日收盘旧价，AI严禁将其误读为“周一早盘异动”！\n")
    lines.append("| 跨资产指标 | 周一最新 | 较上周五 | 上周五收盘 | 近5日 | 行情时间 |")
    lines.append("| :--- | :---: | :---: | :---: | :---: | :---: |")
    for sym, name, q in futures_rows:
        if not q.get("ok"):
            continue
        c5 = f"{q['chg_5d_pct']:+.1f}%" if q.get("chg_5d_pct") is not None else "—"
        chg_cell = fmt_us_pct(q["live_chg_pct"]) if q.get("is_live_monday") else "待开盘"
        lines.append(
            f"| **{name}** (`{sym}`) | **{q['live_price']}** | {chg_cell} | {q['fri_close']} | {c5} | `{q['live_time']}` |"
        )
    lines.append("")

    lines.append("## 二、 核心关注标的上周五收盘锚点")
    lines.append("| 标的 | 上周五收盘 | 上周五涨跌 | 近5日累计 |")
    lines.append("| :--- | :---: | :---: | :---: |")
    for sym, name, q in bench_rows:
        if not q.get("ok"):
            continue
        c5 = f"{q['chg_5d_pct']:+.1f}%" if q.get("chg_5d_pct") is not None else "—"
        lines.append(f"| **`{sym}`** {name} | **{q['fri_close']}** | {fmt_us_pct(q['fri_chg_pct'])} | {c5} |")
    lines.append("")

    if cot_rows:
        lines.append(f"## 三、 CFTC 官方期货未平仓量与机构筹码（COT周报 · 截至 {cot_date}）")
        lines.append("| 期货品种 | 总未平仓(OI) | OI周变动 | 对冲/杠杆基金净仓 | 基金周变动 | 筹码动向定性 |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :--- |")
        am_notes: List[str] = []
        for r in cot_rows:
            sig = _classify_cot_signal(r["oi_chg"], r["fund_net"], r["fund_net_chg"])
            lines.append(
                f"| **{r['name']}** (`{r['sym']}`) | **{r['oi']:,}** | {r['oi_chg']:+,} | "
                f"**{r['fund_net']:+,}** | {r['fund_net_chg']:+,} | {sig} |"
            )
            if r.get("am_net") is not None:
                am_notes.append(f"`{r['name']}` 机构资管净多 **{r['am_net']:+,}** ({r['am_net_chg']:+,})")
        if am_notes:
            lines.append(f"\n> 🏦 **长线资管对照**：{' ｜ '.join(am_notes)}（注：季月交割周总 OI 骤降通常为换月所致，结合基金净仓方向判读）")
        lines.append("")

    data_tables_md = "\n".join(lines)

    news_sections: List[str] = []
    seen_lines = set()
    news_tracker = NewsHistoryTracker()
    cur_bj_date = now_bj.date()
    cn_raw_acc: List[str] = []
    us_raw_acc: List[str] = []

    def _add_bucket(title: str, items: List[str], mkt: str) -> None:
        clean_items: List[str] = []
        for it in items:
            key = re.sub(r"^-\s*\[[^\]]+\]\s*", "", it)[:30]
            if key not in seen_lines:
                seen_lines.add(key)
                clean_items.append(it)
        if clean_items:
            if mkt == "cn":
                cn_raw_acc.extend(clean_items)
            else:
                us_raw_acc.extend(clean_items)
            annotated = news_tracker.annotate_news_lines(clean_items, cur_bj_date, markets=(mkt,))
            news_sections.append(f"### {title}\n" + "\n".join(annotated))

    _add_bucket("国内与全球周末 7x24 电报", sina_weekend, "cn")
    _add_bucket("国内部委政策与监管周末要闻", cn_policy_rss, "cn")
    _add_bucket("A股周末券商策略与热门题材", cn_sector_rss, "cn")
    _add_bucket("华尔街宏观、美联储与地缘要闻", us_macro_rss, "us")
    _add_bucket("美股半导体周末情报", us_semi_rss, "us")
    _add_bucket("黄金与金矿周末情报", us_gold_rss, "us")
    _add_bucket("本周重磅财经日历线索", us_cal_rss, "us")

    yf_direct_news: List[str] = []
    for _, _, q in bench_rows:
        yf_direct_news.extend(q.get("news") or [])
    _add_bucket("核心标的 Yahoo 直连资讯", yf_direct_news[:16], "us")

    global _LAST_WK_CN_RAW, _LAST_WK_US_RAW
    _LAST_WK_CN_RAW = cn_raw_acc
    _LAST_WK_US_RAW = us_raw_acc

    recent_mem_md = news_tracker.build_recent_memory_markdown(cur_bj_date, markets=("cn", "us"), max_days=7, max_items=26)
    mem_block = f"\n\n{recent_mem_md}" if recent_mem_md else ""

    llm_context = (
        f"{data_tables_md}{mem_block}\n\n"
        "## 周末多源采集新闻池（带时间与来源；若标有 [🔁 往日已报·首见MM-DD] 代表上周日报已出现过）\n\n"
        + "\n\n".join(news_sections)
    )
    return data_tables_md, llm_context


def _is_retryable_llm_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(k in msg for k in ("503", "429", "unavailable", "overloaded", "timeout", "timed out", "rate", "resource_exhausted", "connection"))


def call_weekend_llm_analysis(bj_date_str: str, llm_context: str) -> str:
    cfg = get_config()
    primary_model = cfg.litellm_model or "vertex_ai/gemini-4-carbon"
    fallbacks = list(cfg.litellm_fallback_models or ["vertex_ai/gemini-4-neon", "vertex_ai/gemini-helium", "vertex_ai/gemini-4-hydrogen", "vertex_ai/gemini-3.1-pro-preview", "vertex_ai/gemini-3.5-flash-lite", "gemini/gemini-4-helium"])
    models_to_try = [primary_model] + [m for m in fallbacks if m != primary_model]
    api_key = os.getenv("GEMINI_API_KEY") or cfg.gemini_api_key

    prompt = f"""你是横跨 A 股与华尔街美股的首席策略师。当前是北京时间 **{bj_date_str} 周一早上**。请基于下方真实数据与新闻池，撰写一份**层次分明、易读高密度、正文总字数控制在 1,600 ~ 2,600 中文字**的《周一早报》。

**铁律**：
1. **严禁把休市旧价当早盘行情**：若表一标明“待开盘/休市旧价”，必须如实说明期货尚未开盘，只依据新闻和上周五水位定调，绝不虚构“周一早盘大涨”。
2. **新闻必带出处时间**：重大地缘/政策新闻必须标注 `[时间 | 来源]`；遇争议/单一来源消息须标明“待确认”。
3. **拒绝废话复读**：开门见山给干货。
{READABLE_STYLE_RULES}
5. **周末新催化 vs 上周旧闻发酵打标（数量放宽不漏重点）**：
   - 周末全新突发事件标 **`🆕 [周末新催化 | 时间 | 来源]`**；
   - 若标有 `[🔁 往日已报·首见MM-DD]` 或命中【近7日重点事件记忆库】中的上周事件：无周末新增进展的纯旧闻直接剔除；若周末有重磅升级/回应，标 **`🔁 [延续·首见MM-DD | 周末跟进时间 | 来源]`** 并点明 **`→ 周末增量：...`**（严禁编造库外首见日）。

请严格按以下 Markdown 结构输出：

### ⚡ 30秒一屏决策卡
- **周末最大增量**：（1~2句话提炼最影响今日开盘的中美大事件）
- **早盘风向**：（基于真实周一早盘期货或周末事件给出 Risk-On/Off 定调与开局评分 0~100）
- **今日 A 股盯盘风口**：（点名 2~3 个最可能领涨的板块 + 1 个避雷方向）
- **美股周初关注**：（`QQQ` / 半导体 `SOXL`·`SOXS` / 金矿 `GDXU`·`GDXD` 一句话定调）

### 🇨🇳 一、 国内周末政策与今日 A 股开盘催化（动态 5~9 条，有实质催化尽数收录）
- 按新旧打标格式列出周末国内政策/产业重磅消息（带 `🆕`/`🔁`、`[时间 | 来源]` + `【利好/利空板块】`）；
- 最后用 1~2 条独立短要点总结 09:30 开盘重点观察方向。

### 🇺🇸 二、 海外宏观与美股核心标的（QQQ · 半导体 · 金矿）周末情报
- **宏观与新板块线索（动态 3~6 条）**：按 `🆕`/`🔁` 格式拆解美联储/关税/地缘及美股新板块周末催化；
- **半导体（`SOXX` / `SOXL` / `SOXS`）**：用 2~3 条缩进二级子项汇总芯片权重股周末核心消息与周初节奏（拒绝分号长段）；
- **黄金金矿（`GC=F` / `GDXU` / `GDXD`） & `QQQ`**：结合【第三节：CFTC 官方期货未平仓量与机构筹码（COT）】的总持仓增减与对冲基金净多空动向，分两条短句点出黄金与纳指周初锚点。

### 📅 三、 本周中美重磅日历与波动雷区
- 按时间顺序列出本周最需警惕的 **3~6 个**宏观数据、会议、财报或休市节点。

---
以下为实时抓取的跨资产数据与周末新闻池：

{llm_context}"""

    def _validate_wk_output(content: str) -> Tuple[bool, str]:
        if len(content) < 600:
            return False, f"output too short ({len(content)} chars)"
        if "决策卡" not in content:
            return False, "missing 30s decision card section"
        if content.count("### ") < 3:
            return False, "missing required markdown sections"
        return True, "ok"

    def _load_vertex_auth() -> Tuple[Optional[str], str, Optional[str]]:
        import json as _json

        raw = (os.getenv("VERTEX_CREDENTIALS_JSON") or "").strip()
        if not raw:
            for cand in (
                os.getenv("VERTEX_CREDENTIALS_PATH"),
                os.getenv("GOOGLE_APPLICATION_CREDENTIALS"),
                ".vertex_sa.json",
                str(Path(__file__).resolve().parent / ".vertex_sa.json"),
            ):
                if cand and Path(cand).is_file():
                    try:
                        raw = Path(cand).read_text(encoding="utf-8").strip()
                        break
                    except Exception:
                        pass
        if not raw:
            return None, "global", None
        try:
            sa = _json.loads(raw)
            proj = sa.get("project_id") or os.getenv("VERTEXAI_PROJECT")
            loc = (os.getenv("VERTEXAI_LOCATION") or "global").strip() or "global"
            return proj, loc, _json.dumps(sa)
        except Exception as exc:
            logger.warning("Invalid Vertex AI service account JSON: %s", exc)
            return None, "global", None

    deepseek_key = (os.getenv("DEEPSEEK_API_KEY") or "").strip()
    deepseek_model = (os.getenv("DEEPSEEK_MODEL") or "deepseek/deepseek-flash").strip()
    v_proj, v_loc, v_creds = _load_vertex_auth()

    filtered_models = [m for m in models_to_try if (not m.startswith("vertex_ai/")) or bool(v_creds)]
    if not filtered_models:
        filtered_models = ["gemini/gemini-4-helium", "gemini/gemini-4-hydrogen", "gemini/gemini-3.8-flash", "gemini/gemini-3.5-flash-lite"]

    strong_models = [m for m in filtered_models if "lite" not in m.lower()]
    lite_models = [m for m in filtered_models if "lite" in m.lower()]
    if deepseek_key and deepseek_model not in strong_models:
        strong_models.insert(min(2, len(strong_models)), deepseek_model)

    def _call_one(model_name: str, req_timeout: int) -> str:
        eff_timeout = max(req_timeout, 240) if "carbon" in model_name else (max(req_timeout, 150) if "neon" in model_name else req_timeout)
        kw: Dict[str, Any] = {
            "model": model_name,
            "messages": [{"role": "user", "content": prompt}],
            "timeout": eff_timeout,
        }
        if model_name.startswith("vertex_ai/"):
            kw["vertex_project"] = v_proj
            kw["vertex_location"] = v_loc
            kw["vertex_credentials"] = v_creds
            effort = (os.getenv("LLM_REASONING_EFFORT") or "").strip().lower()
            if effort in ("low", "medium", "high") and any(k in model_name for k in ("carbon", "neon", "helium", "hydrogen")):
                kw["reasoning_effort"] = effort
        elif model_name.startswith("deepseek/"):
            kw["api_key"] = deepseek_key
        else:
            kw["api_key"] = api_key
        if model_name.startswith("vertex_ai/"):
            kw["stream"] = True
            kw["stream_options"] = {"include_usage": True}
            stream_resp = litellm.completion(**kw)
            parts: List[str] = []
            usage_obj = None
            for chunk in stream_resp:
                if chunk.choices and chunk.choices[0].delta and chunk.choices[0].delta.content:
                    parts.append(chunk.choices[0].delta.content)
                u = getattr(chunk, "usage", None)
                if u:
                    usage_obj = u
            if usage_obj:
                logger.info("LLM usage [%s]: %s", model_name, usage_obj)
            return "".join(parts).strip()
        resp = litellm.completion(**kw)
        u = getattr(resp, "usage", None)
        if u:
            logger.info("LLM usage [%s]: %s", model_name, u)
        return (resp.choices[0].message.content or "").strip()

    litellm.drop_params = True
    last_err: Optional[Exception] = None

    # 2 轮强模型池阶梯退避（支持 Vertex AI 迎新赠金通道 / AI Studio / DeepSeek 混排兜底）
    for r_no, step_sleep, req_timeout in [(1, 10, 75), (2, 15, 85)]:
        if r_no == 2:
            logger.info("Round 1 strong-model pool exhausted; cooling down 25s before Round 2 retry...")
            time.sleep(25)
        for idx_m, model_name in enumerate(strong_models):
            try:
                logger.info("Calling strong LLM [Round %d/2]: %s ...", r_no, model_name)
                content = _call_one(model_name, req_timeout)
                ok_q, reason = _validate_wk_output(content)
                if ok_q:
                    content = polish_ai_markdown(content)
                    return content + f"\n\n---\n*🤖 分析生成模型：`{model_name}` ｜ 免责声明：仅供投研参考，不构成投资建议。*"
                logger.warning("Quality gate rejected %s (Round %d): %s", model_name, r_no, reason)
                last_err = RuntimeError(f"Quality gate rejected {model_name}: {reason}")
            except Exception as exc:
                logger.warning("Strong model %s failed (Round %d): %s", model_name, r_no, exc)
                last_err = exc
                if idx_m < len(strong_models) - 1 and _is_retryable_llm_error(exc):
                    time.sleep(step_sleep)

    # 仅在 2 轮强模型池全部不可用后才降级轻量保底模型
    for model_name in lite_models:
        for attempt in range(1, 3):
            try:
                logger.info("Calling fallback lite LLM: %s (attempt %d/2)...", model_name, attempt)
                content = _call_one(model_name, 65)
                ok_q, reason = _validate_wk_output(content)
                if (ok_q or attempt == 2) and content:
                    content = polish_ai_markdown(content)
                    return content + f"\n\n---\n*🤖 分析生成模型：`{model_name}` ｜ 免责声明：仅供投研参考，不构成投资建议。*"
                logger.warning("Quality gate warning on fallback %s: %s", model_name, reason)
            except Exception as exc:
                logger.warning("Fallback model %s attempt %d failed: %s", model_name, attempt, exc)
                last_err = exc
                if attempt < 2 and _is_retryable_llm_error(exc):
                    time.sleep(10)
    raise RuntimeError(f"All configured LLM models failed after 2-round backoff. Last error: {last_err}")


def is_email_already_delivered(subject: str, min_sent_utc: dt.datetime) -> bool:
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
        logger.warning("Gmail IMAP dedup check skipped (fail-open): %s", exc)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Monday Morning Weekend Financial News Briefing (07:25 CST)")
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
    try:
        wk_tracker = NewsHistoryTracker()
        if "### 🇺🇸" in ai_analysis_md:
            cn_part, us_part = ai_analysis_md.split("### 🇺🇸", 1)
            wk_tracker.record_report_news(cn_part, _LAST_WK_CN_RAW, now_bj.date(), market="cn", edition="weekend")
            wk_tracker.record_report_news("### 🇺🇸" + us_part, _LAST_WK_US_RAW, now_bj.date(), market="us", edition="weekend")
        else:
            wk_tracker.record_report_news(ai_analysis_md, _LAST_WK_US_RAW + _LAST_WK_CN_RAW, now_bj.date(), market="us", edition="weekend")
    except Exception as exc:
        logger.warning("NewsHistoryTracker weekend save warning: %s", exc)

    header_md = (
        f"# 🗞️ 周一早报：周末全球与A/美股要闻总览（{bj_date_str}）\n\n"
        f"> **推送时段**：每周一北京时间 `07:25` 启动（待 CME 周一期货出新 K 线后采集）  \n"
        f"> **生成时间**：北京时间 `{now_bj.strftime('%Y-%m-%d %H:%M')}` ｜ 美东 `{now_ny.strftime('%Y-%m-%d %H:%M %Z')}`\n\n"
        f"---\n\n"
    )
    full_report_md = f"{header_md}{ai_analysis_md}\n\n---\n\n{data_tables_md}\n"

    reports_dir = Path("reports")
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_file = reports_dir / f"weekend_briefing_{now_bj.strftime('%Y%m%d')}.md"
    report_file.write_text(full_report_md, encoding="utf-8")
    logger.info("Saved weekend briefing to %s (%d chars)", report_file, len(full_report_md))

    cfg = get_config()
    sender = EmailSender(cfg)
    if sender._is_email_configured():
        if not args.allow_duplicate and is_email_already_delivered(subject, min_sent_utc):
            return 0
        ok = False
        for smtp_try in range(1, 4):
            ok = sender.send_to_email(content=full_report_md, subject=subject)
            if ok:
                break
            logger.warning("SMTP send attempt %d/3 failed; retrying in 4s...", smtp_try)
            time.sleep(4)
        if not ok:
            logger.error("Failed to send weekend briefing email after 3 attempts!")
            return 1
        logger.info("Successfully sent email with subject: %s", subject)
    else:
        logger.warning("Email not configured; report saved locally only.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
