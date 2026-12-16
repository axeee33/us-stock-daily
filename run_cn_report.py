#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A股收盘日报生成器（每个交易日 15:15 北京时间自动运行）
采集维度：
1. 核心指数收盘表现（上证、深证、创业板、科创50、沪深300、上证50等）
2. 全市场量能与宽度（两市总成交额、涨跌家数、涨停/跌停家数）
3. 行业板块异动榜（领涨/领跌行业、换手率、涨跌比、领涨龙头股）—— 东财 + 新浪双源兜底
4. 概念题材异动榜（自动过滤非题材标签，提取真正题材主线与领涨龙头）
5. 两市成交额 Top 10 大资金主战场个股表现
6. 全天盘中异动电报与政策/行业要闻（新浪 7x24 实时快讯多页回溯 + Google News 中文财经 RSS）
"""
from __future__ import annotations

import argparse
import datetime as dt
import email.utils
import logging
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import litellm

from src.config import get_config, setup_env
from src.notification_sender.email_sender import EmailSender
from data_provider.base import DataFetcherManager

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
logger = logging.getLogger("cn_report")

BJ_TZ = ZoneInfo("Asia/Shanghai")

# 剔除非实质题材的统计类概念标签
NOISE_CONCEPT_KEYWORDS = (
    "昨日连板", "昨日涨停", "昨日触板", "百元股", "融资融券", "转融券",
    "沪股通", "深股通", "MSCI", "富时罗素", "标普道琼斯", "HS300", "上证50",
    "上证180", "中证500", "央视50", "机构重仓", "基金重仓", "社保重仓",
    "QFII重仓", "预盈预增", "预亏预减", "高送转", "低价股", "微盘股", "破净股",
    "注册制次新", "次新股", "茅指数", "宁组合", "AB股", "AH股", "B股",
)


def is_cn_trading_day(target_date: dt.date) -> bool:
    try:
        import exchange_calendars as xcals
        cal = xcals.get_calendar("XSHG")
        return bool(cal.is_session(pd.Timestamp(target_date)))
    except Exception as exc:
        logger.warning("XSHG calendar fallback to weekday check: %s", exc)
        return target_date.weekday() < 5


def fmt_cn_pct(val: Optional[float]) -> str:
    """A股红涨绿跌配色"""
    if val is None or pd.isna(val):
        return "N/A"
    v = float(val)
    sign = "+" if v > 0 else ""
    icon = "🔴" if v > 0 else ("🟢" if v < 0 else "⚪")
    return f"{icon} {sign}{v:.2f}%"


def fetch_all_cn_indices_tencent() -> List[Dict[str, Any]]:
    """通过腾讯行情接口一次性拉取 7 大核心宽基指数（含精确成交额，海内外极速直连不封IP）"""
    codes = [
        ("sh000001", "上证指数"),
        ("sz399001", "深证成指"),
        ("sz399006", "创业板指"),
        ("sh000688", "科创50"),
        ("sh000300", "沪深300"),
        ("sh000016", "上证50"),
        ("sh000852", "中证1000"),
    ]
    out: List[Dict[str, Any]] = []
    try:
        q_str = ",".join(c for c, _ in codes)
        r = requests.get(f"http://qt.gtimg.cn/q={q_str}", timeout=10)
        text = r.content.decode("gbk", errors="ignore")
        for code, default_name in codes:
            m = re.search(rf'v_{code}="([^"]+)"', text)
            if not m:
                continue
            parts = m.group(1).split("~")
            if len(parts) > 37:
                current = round(float(parts[3] or 0), 2)
                prev_close = round(float(parts[4] or 0), 2)
                open_p = round(float(parts[5] or 0), 2)
                high = round(float(parts[33] or 0), 2)
                low = round(float(parts[34] or 0), 2)
                chg_pct = round(float(parts[32] or 0), 2)
                amt_wan = float(parts[37] or 0)
                amp = round(float(parts[43] or 0), 2) if len(parts) > 43 and parts[43] else (
                    round((high - low) / prev_close * 100, 2) if prev_close else 0.0
                )
                out.append(
                    {
                        "code": code,
                        "name": parts[1] or default_name,
                        "current": current,
                        "open": open_p,
                        "high": high,
                        "low": low,
                        "prev_close": prev_close,
                        "change_pct": chg_pct,
                        "amplitude": amp,
                        "amount": amt_wan * 10000.0,
                    }
                )
    except Exception as exc:
        logger.warning("Tencent CN indices fetch warning: %s", exc)
    return out


def fetch_rich_industry_boards(top_n: int = 10, bot_n: int = 8) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """优先使用东财行业板块（含领涨股、涨跌家数、换手率），失败降级新浪行业板块"""
    import akshare as ak

    try:
        df = ak.stock_board_industry_name_em()
        if df is not None and not df.empty and "涨跌幅" in df.columns:
            df = df.copy()
            df["涨跌幅"] = pd.to_numeric(df["涨跌幅"], errors="coerce")
            df = df.dropna(subset=["涨跌幅"])

            def _extract(sub: pd.DataFrame) -> List[Dict[str, Any]]:
                rows: List[Dict[str, Any]] = []
                for _, r in sub.iterrows():
                    rows.append(
                        {
                            "name": str(r.get("板块名称", "")),
                            "change_pct": float(r["涨跌幅"]),
                            "turnover": r.get("换手率", "—"),
                            "up_down": f"{int(r['上涨家数'])}/{int(r['下跌家数'])}"
                            if pd.notna(r.get("上涨家数")) and pd.notna(r.get("下跌家数"))
                            else "—",
                            "leader": str(r.get("领涨股票", "—")),
                            "leader_pct": float(r["领涨股票-涨跌幅"])
                            if pd.notna(r.get("领涨股票-涨跌幅"))
                            else None,
                        }
                    )
                return rows

            return _extract(df.nlargest(top_n, "涨跌幅")), _extract(df.nsmallest(bot_n, "涨跌幅"))
    except Exception as exc:
        logger.warning("EastMoney industry board failed (%s), falling back to Sina...", exc)

    try:
        df = ak.stock_sector_spot(indicator="行业")
        if df is not None and not df.empty:
            df = df.copy()
            df["涨跌幅"] = pd.to_numeric(df["涨跌幅"], errors="coerce")
            df = df.dropna(subset=["涨跌幅"])

            def _extract_sina(sub: pd.DataFrame) -> List[Dict[str, Any]]:
                rows: List[Dict[str, Any]] = []
                for _, r in sub.iterrows():
                    amt_yi = round(float(r.get("总成交额", 0)) / 1e8, 1) if pd.notna(r.get("总成交额")) else "—"
                    rows.append(
                        {
                            "name": str(r.get("板块", "")),
                            "change_pct": float(r["涨跌幅"]),
                            "turnover": f"{amt_yi}亿",
                            "up_down": f"{r.get('公司家数', '—')}家",
                            "leader": str(r.get("股票名称", "—")),
                            "leader_pct": float(r["个股涨跌幅"]) if pd.notna(r.get("个股涨跌幅")) else None,
                        }
                    )
                return rows

            return _extract_sina(df.nlargest(top_n, "涨跌幅")), _extract_sina(df.nsmallest(bot_n, "涨跌幅"))
    except Exception as exc:
        logger.warning("Sina industry board also failed: %s", exc)

    return [], []


def fetch_rich_concept_boards(top_n: int = 10, bot_n: int = 6) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """获取概念题材异动榜（自动过滤非实质统计类标签）"""
    import akshare as ak

    try:
        df = ak.stock_board_concept_name_em()
        if df is not None and not df.empty and "涨跌幅" in df.columns:
            df = df.copy()
            df["涨跌幅"] = pd.to_numeric(df["涨跌幅"], errors="coerce")
            df = df.dropna(subset=["涨跌幅"])
            mask = ~df["板块名称"].astype(str).apply(lambda x: any(k in x for k in NOISE_CONCEPT_KEYWORDS))
            df = df[mask]

            def _extract(sub: pd.DataFrame) -> List[Dict[str, Any]]:
                rows: List[Dict[str, Any]] = []
                for _, r in sub.iterrows():
                    rows.append(
                        {
                            "name": str(r.get("板块名称", "")),
                            "change_pct": float(r["涨跌幅"]),
                            "turnover": r.get("换手率", "—"),
                            "up_down": f"{int(r['上涨家数'])}/{int(r['下跌家数'])}"
                            if pd.notna(r.get("上涨家数")) and pd.notna(r.get("下跌家数"))
                            else "—",
                            "leader": str(r.get("领涨股票", "—")),
                            "leader_pct": float(r["领涨股票-涨跌幅"])
                            if pd.notna(r.get("领涨股票-涨跌幅"))
                            else None,
                        }
                    )
                return rows

            return _extract(df.nlargest(top_n, "涨跌幅")), _extract(df.nsmallest(bot_n, "涨跌幅"))
    except Exception as exc:
        logger.warning("EastMoney concept board failed (%s), trying Sina concept...", exc)

    try:
        df = ak.stock_sector_spot(indicator="概念")
        if df is not None and not df.empty:
            df = df.copy()
            df["涨跌幅"] = pd.to_numeric(df["涨跌幅"], errors="coerce")
            df = df.dropna(subset=["涨跌幅"])

            def _extract_s(sub: pd.DataFrame) -> List[Dict[str, Any]]:
                return [
                    {
                        "name": str(r.get("板块", "")),
                        "change_pct": float(r["涨跌幅"]),
                        "turnover": "—",
                        "up_down": "—",
                        "leader": str(r.get("股票名称", "—")),
                        "leader_pct": float(r["个股涨跌幅"]) if pd.notna(r.get("个股涨跌幅")) else None,
                    }
                    for _, r in sub.iterrows()
                ]

            return _extract_s(df.nlargest(top_n, "涨跌幅")), _extract_s(df.nsmallest(bot_n, "涨跌幅"))
    except Exception as exc:
        logger.warning("Sina concept fallback failed: %s", exc)

    return [], []


def fetch_top_turnover_stocks(top_n: int = 12) -> List[Dict[str, Any]]:
    """获取今日两市成交额 Top N 主力主战场个股（优先新浪直连API兼容海外云端，兜底efinance）"""
    try:
        url = f"https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?page=1&num={top_n}&sort=amount&asc=0&node=hs_a&symbol=&_s_r_a=init"
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=12)
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, list) and data:
                rows: List[Dict[str, Any]] = []
                for item in data[:top_n]:
                    rows.append(
                        {
                            "code": str(item.get("code", "")),
                            "name": str(item.get("name", "")),
                            "price": round(float(item.get("trade", 0)), 2),
                            "change_pct": round(float(item.get("changepercent", 0)), 2),
                            "amount_yi": round(float(item.get("amount", 0)) / 1e8, 2),
                            "turnover": round(float(item.get("turnoverratio", 0)), 2),
                        }
                    )
                return rows
    except Exception as exc:
        logger.warning("Sina top turnover stocks failed (%s), trying efinance...", exc)

    try:
        import efinance as ef
        df = ef.stock.get_realtime_quotes()
        if df is not None and not df.empty and "成交额" in df.columns:
            df = df.copy()
            df["成交额"] = pd.to_numeric(df["成交额"], errors="coerce")
            df["涨跌幅"] = pd.to_numeric(df["涨跌幅"], errors="coerce")
            df = df.dropna(subset=["成交额", "涨跌幅"])
            top = df.nlargest(top_n, "成交额")
            return [
                {
                    "code": str(r.get("股票代码", "")),
                    "name": str(r.get("股票名称", "")),
                    "price": r.get("最新价", "—"),
                    "change_pct": float(r["涨跌幅"]),
                    "amount_yi": round(float(r["成交额"]) / 1e8, 2),
                    "turnover": r.get("换手率", "—"),
                }
                for _, r in top.iterrows()
            ]
    except Exception as exc:
        logger.warning("Top turnover stocks fetch failed: %s", exc)
    return []


def fetch_cn_flash_news(today_str: str) -> List[str]:
    """回溯新浪 7x24 财经电报 + Google News 中文财经 RSS，提取今日 A 股交易与板块异动新闻"""
    collected: List[str] = []
    seen = set()

    # 1. 新浪 7x24 快讯（tag_id=10 为沪深股市频道，再补 tag_id=0 全局重大快讯）
    a_share_keywords = (
        "板块", "概念", "涨停", "跌停", "拉升", "跳水", "走强", "走高", "走低", "活跃",
        "沪指", "深成指", "创业板", "科创", "A股", "两市", "成交额", "午盘", "收盘", "早盘",
        "央行", "证监会", "发改委", "工信部", "财政部", "国务院", "北证", "主力", "ETF",
    )
    for tag_id, pages in [(10, 4), (0, 3)]:
        for page in range(1, pages + 1):
            try:
                url = f"https://zhibo.sina.com.cn/api/zhibo/feed?page={page}&page_size=30&zhibo_id=152&tag_id={tag_id}&dire=f&dpc=1"
                r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=12)
                items = r.json().get("result", {}).get("data", {}).get("feed", {}).get("list", [])
                for it in items:
                    ctime = str(it.get("create_time") or "")
                    text = re.sub(r"<[^>]+>", "", str(it.get("rich_text") or "")).strip()
                    if not text:
                        continue
                    if tag_id == 0 and not any(k in text for k in a_share_keywords):
                        continue
                    short_key = text[:35]
                    if short_key in seen:
                        continue
                    seen.add(short_key)
                    hm = ctime[11:16] if len(ctime) >= 16 else ctime
                    collected.append(f"- [{hm}] {text[:200]}")
            except Exception as exc:
                logger.debug("Sina feed tag=%s page=%s failed: %s", tag_id, page, exc)

    # 2. Google News 中文 A股要闻补充
    try:
        q = quote_plus("A股 OR 沪指 OR 创业板 OR 板块 涨停 when:1d")
        gr = requests.get(
            f"https://news.google.com/rss/search?q={q}&hl=zh-CN&gl=CN&ceid=CN:zh-Hans",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=12,
        )
        root = ET.fromstring(gr.text)
        for item in root.findall(".//item")[:10]:
            title = (item.findtext("title") or "").strip()
            if title and title[:25] not in seen:
                seen.add(title[:25])
                collected.append(f"- [媒体要闻] {title}")
    except Exception as exc:
        logger.debug("Google News CN RSS warning: %s", exc)

    return collected[:45]


def build_cn_data_markdown(today_str: str) -> Tuple[str, str]:
    dm = DataFetcherManager()
    logger.info("Fetching A-share main indices...")
    indices = fetch_all_cn_indices_tencent()
    if not indices:
        indices = dm.get_main_indices(region="cn") or []

    logger.info("Fetching A-share market breadth & total turnover...")
    stats = dm.get_market_stats(purpose="market_review:cn") or {}
    # 若海外节点拉不到涨跌家数，仍可从上证+深证指数精确合成沪深两市总成交额
    sh_sz_amt_yi = sum(
        (i.get("amount", 0.0) / 1e8)
        for i in indices
        if i.get("code") in ("sh000001", "sz399001")
    )
    if not stats and sh_sz_amt_yi > 0:
        stats = {"total_amount": round(sh_sz_amt_yi, 1), "breadth_partial": True}
    elif stats and not stats.get("total_amount") and sh_sz_amt_yi > 0:
        stats["total_amount"] = round(sh_sz_amt_yi, 1)

    logger.info("Fetching industry board rankings & leaders...")
    ind_top, ind_bot = fetch_rich_industry_boards(top_n=10, bot_n=8)

    logger.info("Fetching concept theme rankings & leaders...")
    con_top, con_bot = fetch_rich_concept_boards(top_n=10, bot_n=6)

    logger.info("Fetching top turnover stocks...")
    top_turnover = fetch_top_turnover_stocks(top_n=12)

    logger.info("Fetching 7x24 A-share sector & policy news...")
    news_list = fetch_cn_flash_news(today_str)

    lines: List[str] = []

    # 一、核心指数表现
    lines.append("## 一、 核心宽基指数收盘表现")
    lines.append("| 指数名称 | 最新点位 | 当日涨跌 | 开盘 | 最高 | 最低 | 振幅 | 成交额(亿元) |")
    lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    for idx in indices:
        amt_yi = f"{idx['amount']/1e8:,.1f}" if idx.get("amount") else "—"
        amp = f"{idx.get('amplitude', 0):.2f}%" if idx.get("amplitude") is not None else "—"
        lines.append(
            f"| **{idx.get('name')}** | **{idx.get('current')}** | {fmt_cn_pct(idx.get('change_pct'))} | "
            f"{idx.get('open')} | {idx.get('high')} | {idx.get('low')} | {amp} | {amt_yi} |"
        )
    lines.append("")

    # 二、全市场量能与宽度
    lines.append("## 二、 全市场成交与情绪宽度统计")
    if stats:
        tot_amt = stats.get("total_amount", 0.0)
        if stats.get("breadth_partial"):
            lines.append(f"- **沪深两市合计成交额**：**{tot_amt:,.1f} 亿元**")
        else:
            up_c = stats.get("up_count", 0)
            dn_c = stats.get("down_count", 0)
            fl_c = stats.get("flat_count", 0)
            lu_c = stats.get("limit_up_count", 0)
            ld_c = stats.get("limit_down_count", 0)
            lines.append("| 两市总成交额 | 上涨家数 | 下跌家数 | 平盘家数 | 涨停家数 | 跌停家数 |")
            lines.append("| :---: | :---: | :---: | :---: | :---: | :---: |")
            lines.append(f"| **{tot_amt:,.1f} 亿元** | 🔴 **{up_c}** | 🟢 **{dn_c}** | {fl_c} | 🔥 **{lu_c}** | ❄️ **{ld_c}** |")
    else:
        lines.append("> 暂未获取到全市场涨跌家数统计")
    lines.append("")

    # 三、行业板块异动榜
    lines.append("## 三、 行业板块异动榜（领涨 Top 10 & 领跌 Top 8）")
    if ind_top:
        lines.append("### 🔥 领涨行业板块")
        lines.append("| 排名 | 行业板块 | 板块涨跌 | 换手/量能 | 涨/跌家数 | 领涨龙头 | 龙头涨跌 |")
        lines.append("| :---: | :--- | :---: | :---: | :---: | :--- | :---: |")
        for idx_i, s in enumerate(ind_top, 1):
            lines.append(
                f"| {idx_i} | **{s['name']}** | {fmt_cn_pct(s['change_pct'])} | {s['turnover']} | {s['up_down']} | `{s['leader']}` | {fmt_cn_pct(s['leader_pct'])} |"
            )
        lines.append("")
    if ind_bot:
        lines.append("### ❄️ 领跌行业板块")
        lines.append("| 排名 | 行业板块 | 板块涨跌 | 换手/量能 | 涨/跌家数 | 板块代表股 | 个股变动 |")
        lines.append("| :---: | :--- | :---: | :---: | :---: | :--- | :---: |")
        for idx_i, s in enumerate(ind_bot, 1):
            lines.append(
                f"| {idx_i} | **{s['name']}** | {fmt_cn_pct(s['change_pct'])} | {s['turnover']} | {s['up_down']} | `{s['leader']}` | {fmt_cn_pct(s['leader_pct'])} |"
            )
        lines.append("")

    # 四、概念题材异动榜
    lines.append("## 四、 热门概念题材异动榜（剔除统计类杂波标签）")
    if con_top:
        lines.append("| 排名 | 热点概念题材 | 题材涨跌 | 换手率 | 涨/跌家数 | 领涨人气龙头 | 龙头涨跌 |")
        lines.append("| :---: | :--- | :---: | :---: | :---: | :--- | :---: |")
        for idx_i, c in enumerate(con_top, 1):
            lines.append(
                f"| {idx_i} | **{c['name']}** | {fmt_cn_pct(c['change_pct'])} | {c['turnover']} | {c['up_down']} | `{c['leader']}` | {fmt_cn_pct(c['leader_pct'])} |"
            )
        lines.append("")
    if con_bot:
        bot_str = "、".join(f"**{c['name']}**({c['change_pct']:+.2f}%)" for c in con_bot)
        lines.append(f"> 📉 **今日退潮/领跌题材**：{bot_str}\n")

    # 五、两市成交额前十二主力主战场
    if top_turnover:
        lines.append("## 五、 两市成交额 Top 12 大资金主战场")
        lines.append("| 排名 | 代码 | 名称 | 收盘/最新价 | 当日涨跌 | 成交额(亿元) | 换手率(%) |")
        lines.append("| :---: | :---: | :--- | :---: | :---: | :---: | :---: |")
        for idx_i, st in enumerate(top_turnover, 1):
            lines.append(
                f"| {idx_i} | `{st['code']}` | **{st['name']}** | {st['price']} | {fmt_cn_pct(st['change_pct'])} | **{st['amount_yi']:.2f}** | {st['turnover']} |"
            )
        lines.append("")

    data_tables_md = "\n".join(lines)
    llm_context = f"{data_tables_md}\n\n## 今日盘中板块异动电报与财经要闻池\n" + "\n".join(news_list)
    return data_tables_md, llm_context


def call_cn_llm_analysis(date_str: str, llm_context: str) -> str:
    cfg = get_config()
    primary_model = cfg.litellm_model or "gemini/gemini-4-hydrogen"
    fallbacks = list(cfg.litellm_fallback_models or ["gemini/gemini-3.8-flash", "gemini/gemini-3.6-flash", "gemini/gemini-3.5-flash-lite"])
    models_to_try = [primary_model] + [m for m in fallbacks if m != primary_model]
    api_key = os.getenv("GEMINI_API_KEY") or cfg.gemini_api_key

    prompt = f"""你是一位资深 A 股策略首席分析师与游资复盘专家。请基于以下 {date_str} A 股收盘后采集的【核心指数、两市成交额与涨跌停宽度、行业与概念板块异动榜、大资金成交前12核心股、以及全天7x24异动电报与新闻】，撰写一份结构紧凑、数据扎实、直击本质的《A股收盘日报》深度复盘。

请严格按以下 Markdown 章节输出（全部基于下方真实数据，严禁编造未出现的数值或空泛套话）：

### 🎯 一、 当日盘面核心定调与赚钱效应诊断
- **指数与量能共振度**：点评上证、深成指、创业板、科创50、沪深300的强弱分化（权重护盘还是双创领涨/杀跌？），结合两市总成交额与涨跌家数比、涨跌停比，给出今日**市场情绪温度（0~100分）**与所处情绪阶段（如主升扩散 / 高位分歧 / 缩量轮动 / 退潮防守）。

### 🔥 二、 板块异动全景复盘（主线热点 vs 退潮雷区）
- **今日最强领涨主线拆解**：结合【行业异动榜】、【概念异动榜】与【盘中异动电报】，逐一拆解今日排名前列的 3~4 个核心热点方向（说明每个方向的**触发催化原因、盘中拉升节奏、板块涨跌比健康度，并点名核心领涨龙头股**）。
- **大资金抱团主战场动向**：结合【两市成交额 Top 12】，判断百亿级机构/游资大资金今日在进攻哪些大票、从哪些高位股撤离。
- **领跌与退潮板块警示**：点名今日跌幅居前的行业/题材及其杀跌原因，提示短线需规避的亏钱效应源头。

### 📰 三、 当日重磅财经政策与行业催化新闻精粹
- 从快讯池中提炼今日对 A 股盘面影响最直接的 **6~8 条关键消息/政策/产业新闻**，每条注明**【利好/利空映射板块】**及该消息在今日盘面是否已被充分计价兑现。

### 🧭 四、 明日看盘关键点位与操作应对策略
- 给出上证指数与创业板指明日关键支撑/压力观察位、量能观察阈值，以及针对当前节奏的仓位建议与关注方向（聚焦有逻辑支撑的主线回踩还是防守控仓）。

---
以下为实时采集的当日 A 股全景数据与快讯池：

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
                return content + f"\n\n---\n*🤖 分析生成模型：`{model_name}` ｜ 注：A股采用红涨(🔴)绿跌(🟢)标注，以上复盘仅供投研参考，不构成投资建议。*"
        except Exception as exc:
            logger.warning("Model %s failed: %s", model_name, exc)
            last_err = exc
    raise RuntimeError(f"All configured LLM models failed. Last error: {last_err}")


def is_email_already_delivered(subject: str, min_sent_utc: dt.datetime) -> bool:
    """检查 Gmail 收件箱是否已在当日 15:00 收盘后收到相同主题日报，彻底杜绝重复发信（异常时自动放行确保必达）"""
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
                logger.info("Gmail Dedup: '%s' already delivered after 15:00 close (Date: %s). Skipping duplicate.", subject, date_hdr)
                return True
    except Exception as exc:
        logger.warning("Gmail IMAP dedup check skipped (fail-open to guarantee delivery): %s", exc)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="A-Share Closing Daily Report (15:15 CST)")
    parser.add_argument("--force-run", action="store_true", help="跳过交易日与收盘时段检查强制运行")
    parser.add_argument("--allow-duplicate", action="store_true", help="允许在同一交易日重复发送邮件")
    args = parser.parse_args()

    now_bj = dt.datetime.now(BJ_TZ)
    # 若因云端定时队列延迟跨过北京午夜（00:00~08:59 CST，次日开盘前），自动归属刚收盘的前一A股交易日
    if now_bj.hour < 9:
        session_date = (now_bj - dt.timedelta(hours=10)).date()
    else:
        session_date = now_bj.date()
    bj_date_str = session_date.strftime("%Y-%m-%d")

    if not args.force_run:
        # 严禁因前一日延迟 20 小时的云端 schedule 在次日 09:00~14:59 盘中误触发并发送“盘中预览版”！
        if 9 <= now_bj.hour < 15:
            logger.warning(
                "Skipping delayed schedule run during intraday hours (%s is before 15:00 A-share close).",
                now_bj.strftime("%Y-%m-%d %H:%M"),
            )
            return 0
        if not is_cn_trading_day(session_date):
            logger.info("Skipping run: %s is not an A-share (XSHG) trading day.", bj_date_str)
            return 0

    subject = f"🇨🇳 A股收盘日报 | 当日交易量能 · 板块异动龙头 · 核心资讯 - {bj_date_str}"
    min_sent_utc = dt.datetime.combine(session_date, dt.time(15, 0), tzinfo=BJ_TZ).astimezone(dt.timezone.utc)

    if not args.allow_duplicate and is_email_already_delivered(subject, min_sent_utc):
        return 0

    phase_tag = "收盘日报" if (now_bj.hour >= 15 or now_bj.hour < 9) else "盘中实测预览版（正式版每日15:15收盘后自动推送）"
    logger.info("Starting A股%s (%s)...", phase_tag, bj_date_str)

    data_tables_md, llm_context = build_cn_data_markdown(bj_date_str)
    ai_analysis_md = call_cn_llm_analysis(bj_date_str, llm_context)

    header_md = (
        f"# 🇨🇳 A股收盘日报（{bj_date_str}）\n\n"
        f"> **报告状态**：**{phase_tag}**  \n"
        f"> **生成时间**：北京时间 `{now_bj.strftime('%Y-%m-%d %H:%M:%S')}`  \n"
        f"> **覆盖范围**：核心宽基指数 ｜ 两市量能与涨跌停宽度 ｜ 行业与概念板块异动及龙头 ｜ 成交额Top12主战场 ｜ 全天异动快讯与政策要闻\n\n"
        f"---\n\n"
    )
    full_report_md = f"{header_md}{ai_analysis_md}\n\n---\n\n{data_tables_md}\n"

    reports_dir = Path("reports")
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_file = reports_dir / f"cn_close_{session_date.strftime('%Y%m%d')}.md"
    report_file.write_text(full_report_md, encoding="utf-8")
    logger.info("Saved A-share report to %s", report_file)

    cfg = get_config()
    sender = EmailSender(cfg)
    if sender._is_email_configured():
        if not args.allow_duplicate and is_email_already_delivered(subject, min_sent_utc):
            return 0
        ok = sender.send_to_email(content=full_report_md, subject=subject)
        if not ok:
            logger.error("Failed to send A-share report email!")
            return 1
        logger.info("Successfully sent email with subject: %s", subject)
    else:
        logger.warning("Email not configured; report saved locally only.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
