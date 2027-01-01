#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A股收盘日报生成器（每个交易日 15:15 北京时间自动运行）
v2 升级亮点：
1. 全海外云端直连零封锁：财联社(CLS) + 腾讯(QQ) + 同花顺(THS) + 新浪新版四重容错，彻底告别东财海外断连导致的 N/A 与证监会冷门旧分类！
2. 完整全市场宽度：沪深两市真实成交额 + 上涨/下跌/平盘/涨停/跌停家数 + 市场平均涨跌幅，严禁大模型编造缺失数值。
3. 紧凑高密度排版：顶部【⚡ 30秒一屏决策卡】+ 手机友好 5~6 列核心表格，总字数精炼可控。
4. 可靠大模型重试链：主力免费模型遇 503/429 先退避重试，再优雅降级，大幅降低掉到 flash-lite 概率。
5. 严格新闻溯源与新鲜度门控：每条新闻带精确发布时间与媒体来源，自动剔除 >36 小时旧闻。
"""
from __future__ import annotations

import argparse
import datetime as dt
import email.utils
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

from data_provider.base import DataFetcherManager
from src.config import get_config, setup_env
from src.notification_sender.email_sender import EmailSender
from report_ux import (
    NewsHistoryTracker,
    READABLE_STYLE_RULES,
    install_readable_email_css,
    polish_ai_markdown,
)

install_readable_email_css()
_LAST_CN_RAW_NEWS: List[str] = []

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
    "昨日连板", "昨日涨停", "昨日触板", "昨日首板", "今日涨停", "百元股", "融资融券", "转融券",
    "沪股通", "深股通", "MSCI", "富时罗素", "标普道琼斯", "HS300", "上证50", "标普概念",
    "上证180", "中证500", "央视50", "机构重仓", "基金重仓", "社保重仓", "证金持股",
    "QFII重仓", "预盈预增", "预亏预减", "高送转", "低价股", "微盘股", "破净股", "ST板块",
    "注册制次新", "次新股", "茅指数", "宁组合", "AB股", "AH股", "B股", "深证100", "创业板综",
    "含可转债", "标准普尔", "富时概念", "同花顺漂亮100", "百亿成交",
)

CLS_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Referer": "https://www.cls.cn/",
    "Accept": "application/json, text/plain, */*",
}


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
        return "—"
    v = float(val)
    sign = "+" if v > 0 else ""
    icon = "🔴" if v > 0 else ("🟢" if v < 0 else "⚪")
    return f"{icon} {sign}{v:.2f}%"


def fmt_flow_yi(val_yi: Optional[float]) -> str:
    if val_yi is None or pd.isna(val_yi):
        return "—"
    v = float(val_yi)
    return f"{v:+.1f}亿"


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


def fetch_cn_market_breadth(indices: List[Dict[str, Any]], dm: DataFetcherManager) -> Dict[str, Any]:
    """
    获取全市场成交额与涨跌/涨停/跌停宽度：
    1) 优先财联社海外直连 JSON 接口（rise_num / fall_num / flat_num / up_num涨停 / down_num跌停 / average_rise）
    2) 兜底 DataFetcherManager.get_market_stats
    3) 成交额优先用上证+深证指数精确合计（确保海内外永不丢失）
    """
    sh_sz_amt_yi = sum(
        (i.get("amount", 0.0) / 1e8)
        for i in indices
        if i.get("code") in ("sh000001", "sz399001")
    )
    stats: Dict[str, Any] = {}

    try:
        url = "https://x-quote.cls.cn/quote/index/home?app=CailianpressWeb&os=web&sv=7.7.5"
        r = requests.get(url, headers=CLS_HEADERS, timeout=12)
        if r.status_code == 200:
            dis = (r.json().get("data") or {}).get("up_down_dis") or {}
            rise_n = dis.get("rise_num")
            fall_n = dis.get("fall_num")
            if rise_n is not None and fall_n is not None and (int(rise_n) + int(fall_n)) > 500:
                avg_r = dis.get("average_rise")
                stats = {
                    "up_count": int(rise_n),
                    "down_count": int(fall_n),
                    "flat_count": int(dis.get("flat_num") or 0),
                    "limit_up_count": int(dis.get("up_num") or 0),
                    "limit_down_count": int(dis.get("down_num") or 0),
                    "avg_change_pct": round(float(avg_r) * 100.0, 2) if avg_r is not None else None,
                    "source": "财联社",
                }
                logger.info(
                    "Fetched A-share breadth from CLS: up=%d, down=%d, limit_up=%d, limit_down=%d",
                    stats["up_count"],
                    stats["down_count"],
                    stats["limit_up_count"],
                    stats["limit_down_count"],
                )
    except Exception as exc:
        logger.warning("CLS market breadth fetch failed: %s", exc)

    if not stats:
        try:
            fallback = dm.get_market_stats(purpose="market_review:cn") or {}
            if fallback and (fallback.get("up_count") or fallback.get("down_count")):
                stats = dict(fallback)
                stats["source"] = "东财/兜底源"
        except Exception as exc:
            logger.warning("Fallback market stats failed: %s", exc)

    if sh_sz_amt_yi > 0:
        stats["total_amount"] = round(sh_sz_amt_yi, 1)
    if stats and "up_count" not in stats:
        stats["breadth_partial"] = True
    return stats


def _fetch_cls_plates(plate_type: str, top_n: int, bot_n: int, filter_noise: bool = False) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """财联社行业/概念板块榜（海内外直连零封锁，含主力净流入、涨跌家数、板块涨停数与真实领涨龙头）"""
    def _pull(rever: int) -> List[Dict[str, Any]]:
        url = (
            f"https://x-quote.cls.cn/web_quote/plate/plate_list?"
            f"app=CailianpressWeb&os=web&rever={rever}&sv=7.7.5&type={plate_type}&way=change"
        )
        r = requests.get(url, headers=CLS_HEADERS, timeout=12)
        r.raise_for_status()
        items = (r.json().get("data") or {}).get("plate_data") or []
        out: List[Dict[str, Any]] = []
        for it in items:
            name = str(it.get("secu_name") or "").strip()
            if not name:
                continue
            if filter_noise and any(k in name for k in NOISE_CONCEPT_KEYWORDS):
                continue
            up_cnt = int(it.get("limit_up") or 0)
            dn_cnt = int(it.get("limit_down") or 0)
            if (up_cnt + dn_cnt) < 4:
                continue
            chg_raw = it.get("change")
            if chg_raw is None:
                continue
            chg_pct = round(float(chg_raw) * 100.0, 2)
            flow_raw = it.get("main_fund_diff")
            flow_yi = round(float(flow_raw) / 1e8, 2) if flow_raw is not None else None
            lu_num = int(it.get("limit_up_num") or 0)
            fs = it.get("first_stock") or {}
            leader = str(fs.get("secu_name") or "—").strip()
            leader_chg_raw = fs.get("change")
            leader_pct = round(float(leader_chg_raw) * 100.0, 2) if leader_chg_raw is not None else None
            ud_str = f"{up_cnt}/{dn_cnt}" + (f" (涨停{lu_num})" if lu_num > 0 else "")
            out.append(
                {
                    "name": name,
                    "change_pct": chg_pct,
                    "flow_yi": flow_yi,
                    "metric": fmt_flow_yi(flow_yi),
                    "up_down": ud_str,
                    "leader": leader,
                    "leader_pct": leader_pct,
                }
            )
        return out

    top_rows = _pull(rever=1)[:top_n]
    bot_rows = _pull(rever=0)[:bot_n]
    return top_rows, bot_rows


def _fetch_qq_plates(board_type: str, top_n: int, bot_n: int, filter_noise: bool = False) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """腾讯财经行业(hy)/概念(gn)板块排行（海内外极速直连兜底）"""
    def _pull(direct: str, count: int) -> List[Dict[str, Any]]:
        url = (
            f"https://proxy.finance.qq.com/cgi/cgi-bin/rank/pt/getRank?"
            f"board_type={board_type}&sort_type=priceRatio&direct={direct}&offset=0&count={count}"
        )
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=12)
        r.raise_for_status()
        items = (r.json().get("data") or {}).get("rank_list") or []
        out: List[Dict[str, Any]] = []
        for it in items:
            name = str(it.get("name") or "").strip()
            if not name:
                continue
            if filter_noise and any(k in name for k in NOISE_CONCEPT_KEYWORDS):
                continue
            try:
                chg_pct = round(float(it.get("zdf") or 0), 2)
            except Exception:
                continue
            zgb = str(it.get("zgb") or "—")
            # 过滤极小样本杂波板块
            if "/" in zgb:
                try:
                    tot_s = int(zgb.split("/")[1])
                    if tot_s < 4:
                        continue
                except Exception:
                    pass
            zljlr = it.get("zljlr")
            flow_yi = round(float(zljlr) / 1e4, 2) if zljlr not in (None, "") else None
            lzg = it.get("lzg") or {}
            leader = str(lzg.get("name") or "—").strip()
            leader_pct = round(float(lzg["zdf"]), 2) if lzg.get("zdf") not in (None, "") else None
            out.append(
                {
                    "name": name,
                    "change_pct": chg_pct,
                    "flow_yi": flow_yi,
                    "metric": fmt_flow_yi(flow_yi) if flow_yi is not None else f"换手{it.get('hsl', '—')}%",
                    "up_down": zgb,
                    "leader": leader,
                    "leader_pct": leader_pct,
                }
            )
        return out

    return _pull("down", max(top_n * 2, 20))[:top_n], _pull("up", max(bot_n * 2, 16))[:bot_n]


def fetch_rich_industry_boards(top_n: int = 8, bot_n: int = 6) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], str]:
    """行业板块多源容错：1) 财联社行业 -> 2) 腾讯行业 -> 3) 同花顺行业 -> 4) 新浪新版行业"""
    try:
        top_r, bot_r = _fetch_cls_plates("industry", top_n=top_n, bot_n=bot_n, filter_noise=False)
        if top_r and bot_r:
            logger.info("Industry boards loaded from CLS (%d top / %d bot).", len(top_r), len(bot_r))
            return top_r, bot_r, "财联社行业"
    except Exception as exc:
        logger.warning("CLS industry board failed (%s), trying Tencent...", exc)

    try:
        top_r, bot_r = _fetch_qq_plates("hy", top_n=top_n, bot_n=bot_n, filter_noise=False)
        if top_r and bot_r:
            logger.info("Industry boards loaded from Tencent (%d top / %d bot).", len(top_r), len(bot_r))
            return top_r, bot_r, "腾讯行业"
    except Exception as exc:
        logger.warning("Tencent industry board failed (%s), trying THS...", exc)

    try:
        import akshare as ak
        df = ak.stock_board_industry_summary_ths()
        if df is not None and not df.empty and "涨跌幅" in df.columns:
            df = df.copy()
            df["涨跌幅"] = pd.to_numeric(df["涨跌幅"], errors="coerce")
            df = df.dropna(subset=["涨跌幅"])

            def _ext_ths(sub: pd.DataFrame) -> List[Dict[str, Any]]:
                rows: List[Dict[str, Any]] = []
                for _, r in sub.iterrows():
                    flow_yi = float(r["净流入"]) if pd.notna(r.get("净流入")) else None
                    up_c = int(r["上涨家数"]) if pd.notna(r.get("上涨家数")) else 0
                    dn_c = int(r["下跌家数"]) if pd.notna(r.get("下跌家数")) else 0
                    rows.append(
                        {
                            "name": str(r.get("板块", "")),
                            "change_pct": round(float(r["涨跌幅"]), 2),
                            "flow_yi": flow_yi,
                            "metric": fmt_flow_yi(flow_yi),
                            "up_down": f"{up_c}/{dn_c}",
                            "leader": str(r.get("领涨股", "—")),
                            "leader_pct": round(float(r["领涨股-涨跌幅"]), 2) if pd.notna(r.get("领涨股-涨跌幅")) else None,
                        }
                    )
                return rows

            return _ext_ths(df.nlargest(top_n, "涨跌幅")), _ext_ths(df.nsmallest(bot_n, "涨跌幅")), "同花顺行业"
    except Exception as exc:
        logger.warning("THS industry board failed (%s), trying Sina 新浪行业...", exc)

    try:
        import akshare as ak
        df = ak.stock_sector_spot(indicator="新浪行业")
        if df is not None and not df.empty:
            df = df.copy()
            df["涨跌幅"] = pd.to_numeric(df["涨跌幅"], errors="coerce")
            df["公司家数"] = pd.to_numeric(df.get("公司家数"), errors="coerce").fillna(0)
            df = df[(df["公司家数"] >= 5)].dropna(subset=["涨跌幅"])
            l_col = "个股-涨跌幅" if "个股-涨跌幅" in df.columns else "个股涨跌幅"

            def _ext_sina(sub: pd.DataFrame) -> List[Dict[str, Any]]:
                rows: List[Dict[str, Any]] = []
                for _, r in sub.iterrows():
                    amt_yi = round(float(r.get("总成交额", 0)) / 1e8, 1) if pd.notna(r.get("总成交额")) else "—"
                    rows.append(
                        {
                            "name": str(r.get("板块", "")),
                            "change_pct": round(float(r["涨跌幅"]), 2),
                            "flow_yi": None,
                            "metric": f"成交{amt_yi}亿",
                            "up_down": f"{int(r['公司家数'])}家",
                            "leader": str(r.get("股票名称", "—")),
                            "leader_pct": round(float(r[l_col]), 2) if (l_col in r and pd.notna(r.get(l_col))) else None,
                        }
                    )
                return rows

            return _ext_sina(df.nlargest(top_n, "涨跌幅")), _ext_sina(df.nsmallest(bot_n, "涨跌幅")), "新浪行业"
    except Exception as exc:
        logger.warning("Sina 新浪行业 fallback failed: %s", exc)

    return [], [], "无数据源"


def fetch_rich_concept_boards(top_n: int = 8, bot_n: int = 5) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], str]:
    """概念题材多源容错：1) 财联社概念 -> 2) 腾讯概念 -> 3) 新浪概念"""
    try:
        top_r, bot_r = _fetch_cls_plates("concept", top_n=top_n, bot_n=bot_n, filter_noise=True)
        if top_r:
            logger.info("Concept boards loaded from CLS (%d top / %d bot).", len(top_r), len(bot_r))
            return top_r, bot_r, "财联社概念"
    except Exception as exc:
        logger.warning("CLS concept board failed (%s), trying Tencent...", exc)

    try:
        top_r, bot_r = _fetch_qq_plates("gn", top_n=top_n, bot_n=bot_n, filter_noise=True)
        if top_r:
            logger.info("Concept boards loaded from Tencent (%d top / %d bot).", len(top_r), len(bot_r))
            return top_r, bot_r, "腾讯概念"
    except Exception as exc:
        logger.warning("Tencent concept board failed (%s), trying Sina 概念...", exc)

    try:
        import akshare as ak
        df = ak.stock_sector_spot(indicator="概念")
        if df is not None and not df.empty:
            df = df.copy()
            df["涨跌幅"] = pd.to_numeric(df["涨跌幅"], errors="coerce")
            df["公司家数"] = pd.to_numeric(df.get("公司家数"), errors="coerce").fillna(0)
            mask = ~df["板块"].astype(str).apply(lambda x: any(k in x for k in NOISE_CONCEPT_KEYWORDS))
            df = df[mask & (df["公司家数"] >= 5)].dropna(subset=["涨跌幅"])
            l_col = "个股-涨跌幅" if "个股-涨跌幅" in df.columns else "个股涨跌幅"

            def _ext_s(sub: pd.DataFrame) -> List[Dict[str, Any]]:
                return [
                    {
                        "name": str(r.get("板块", "")),
                        "change_pct": round(float(r["涨跌幅"]), 2),
                        "flow_yi": None,
                        "metric": f"成交{round(float(r.get('总成交额', 0))/1e8, 1)}亿",
                        "up_down": f"{int(r['公司家数'])}家",
                        "leader": str(r.get("股票名称", "—")),
                        "leader_pct": round(float(r[l_col]), 2) if (l_col in r and pd.notna(r.get(l_col))) else None,
                    }
                    for _, r in sub.iterrows()
                ]

            return _ext_s(df.nlargest(top_n, "涨跌幅")), _ext_s(df.nsmallest(bot_n, "涨跌幅")), "新浪概念"
    except Exception as exc:
        logger.warning("Sina concept fallback failed: %s", exc)

    return [], [], "无数据源"


def fetch_top_turnover_stocks(top_n: int = 10) -> List[Dict[str, Any]]:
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


def fetch_cn_flash_news(now_bj: dt.datetime) -> List[str]:
    """回溯新浪 7x24 财经电报 + Google News 中文权威财经 RSS（强制带时间与来源、剔除 >36h 旧闻）"""
    collected: List[str] = []
    seen = set()
    cutoff = now_bj - dt.timedelta(hours=36)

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
                    if tag_id == 0 and not any(k in text for k in a_share_keywords):
                        continue
                    short_key = text[:32]
                    if short_key in seen:
                        continue
                    seen.add(short_key)
                    hm = ctime[5:16] if len(ctime) >= 16 else ctime
                    collected.append(f"- [{hm} BJ | 新浪7x24] {text[:190]}")
            except Exception as exc:
                logger.debug("Sina feed tag=%s page=%s failed: %s", tag_id, page, exc)

    # Google News 中文 A股要闻补充（强制解析真实发布时间与来源媒体，剔除 >36h 旧闻）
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
        q = quote_plus("A股 OR 沪指 OR 创业板 OR 板块 涨停 when:1d")
        gr = sess.get(
            f"https://news.google.com/rss/search?q={q}&hl=zh-CN&gl=CN&ceid=CN:zh-Hans",
            headers={"User-Agent": "Mozilla/5.0", "Connection": "close"},
            timeout=12,
        )
        root = ET.fromstring(gr.text)
        for item in root.findall(".//item")[:14]:
            raw_title = (item.findtext("title") or "").strip()
            pub_date = (item.findtext("pubDate") or "").strip()
            src_el = item.find("source")
            source_name = (src_el.text or "").strip() if src_el is not None else ""
            if source_name and raw_title.endswith(f" - {source_name}"):
                title = raw_title[: -len(f" - {source_name}")].strip()
            else:
                title = raw_title
            ts_str = ""
            if pub_date:
                try:
                    dt_obj = email.utils.parsedate_to_datetime(pub_date).astimezone(BJ_TZ)
                    if dt_obj < cutoff:
                        continue
                    ts_str = dt_obj.strftime("%m-%d %H:%M BJ")
                except Exception:
                    pass
            if title and title[:24] not in seen:
                seen.add(title[:24])
                tag = " | ".join(x for x in (ts_str, source_name or "财经媒体") if x)
                collected.append(f"- [{tag}] {title}")
    except Exception as exc:
        logger.debug("Google News CN RSS warning: %s", exc)

    return collected[:45]


def build_cn_data_markdown(now_bj: dt.datetime) -> Tuple[str, str]:
    dm = DataFetcherManager()
    logger.info("Fetching A-share main indices...")
    indices = fetch_all_cn_indices_tencent()
    if not indices:
        indices = dm.get_main_indices(region="cn") or []

    logger.info("Fetching A-share market breadth & total turnover (CLS + fallback)...")
    stats = fetch_cn_market_breadth(indices, dm)

    logger.info("Fetching industry board rankings & leaders...")
    ind_top, ind_bot, ind_src = fetch_rich_industry_boards(top_n=8, bot_n=6)

    logger.info("Fetching concept theme rankings & leaders...")
    con_top, con_bot, con_src = fetch_rich_concept_boards(top_n=8, bot_n=5)

    logger.info("Fetching top turnover stocks...")
    top_turnover = fetch_top_turnover_stocks(top_n=10)

    logger.info("Fetching 7x24 A-share sector & policy news...")
    news_list = fetch_cn_flash_news(now_bj)

    lines: List[str] = []

    # 一、核心指数表现（6列手机友好紧凑表）
    lines.append("## 一、 核心宽基指数表现")
    lines.append("| 指数 | 最新点位 | 涨跌幅 | 振幅 | 区间(低~高) | 成交额(亿) |")
    lines.append("| :--- | :---: | :---: | :---: | :---: | :---: |")
    for idx in indices:
        amt_yi = f"{idx['amount']/1e8:,.1f}" if idx.get("amount") else "—"
        amp = f"{idx.get('amplitude', 0):.2f}%" if idx.get("amplitude") is not None else "—"
        rng = f"{idx.get('low')}~{idx.get('high')}" if idx.get("low") else "—"
        lines.append(
            f"| **{idx.get('name')}** | **{idx.get('current')}** | {fmt_cn_pct(idx.get('change_pct'))} | "
            f"{amp} | {rng} | {amt_yi} |"
        )
    lines.append("")

    # 二、全市场量能与宽度
    lines.append("## 二、 全市场成交与情绪宽度")
    if stats and not stats.get("breadth_partial"):
        tot_amt = stats.get("total_amount", 0.0)
        up_c = stats.get("up_count", 0)
        dn_c = stats.get("down_count", 0)
        fl_c = stats.get("flat_count", 0)
        lu_c = stats.get("limit_up_count", 0)
        ld_c = stats.get("limit_down_count", 0)
        avg_r = stats.get("avg_change_pct")
        avg_str = fmt_cn_pct(avg_r) if avg_r is not None else "—"
        lines.append("| 沪深成交额 | 上涨家数 | 下跌家数 | 平盘 | 涨停 / 跌停 | 均涨跌 |")
        lines.append("| :---: | :---: | :---: | :---: | :---: | :---: |")
        lines.append(
            f"| **{tot_amt:,.1f}亿** | 🔴 **{up_c}** | 🟢 **{dn_c}** | {fl_c} | 🔥 **{lu_c}** / ❄️ **{ld_c}** | {avg_str} |"
        )
    elif stats:
        lines.append(f"- **沪深两市合计成交额**：**{stats.get('total_amount', 0.0):,.1f} 亿元**（⚠️ 涨跌家数接口暂未返回，AI严禁编造涨跌家数）")
    else:
        lines.append("> ⚠️ 暂未获取到全市场成交与涨跌家数统计（AI严禁编造数值）")
    lines.append("")

    # 三、行业板块异动榜（紧凑 6 列）
    lines.append(f"## 三、 行业板块异动榜（源：{ind_src}）")
    if ind_top:
        lines.append("### 🔥 领涨行业 Top 8")
        lines.append("| # | 行业板块 | 涨跌幅 | 主力净流入 | 涨/跌(涨停) | 领涨龙头 |")
        lines.append("| :---: | :--- | :---: | :---: | :---: | :--- |")
        for idx_i, s in enumerate(ind_top, 1):
            lp = f" ({fmt_cn_pct(s['leader_pct'])})" if s.get("leader_pct") is not None else ""
            lines.append(
                f"| {idx_i} | **{s['name']}** | {fmt_cn_pct(s['change_pct'])} | {s['metric']} | {s['up_down']} | `{s['leader']}`{lp} |"
            )
        lines.append("")
    if ind_bot:
        bot_summary = " ｜ ".join(
            f"**{s['name']}** {fmt_cn_pct(s['change_pct'])}（净流{s['metric']}）" for s in ind_bot
        )
        lines.append(f"> ❄️ **领跌行业 Top {len(ind_bot)}**：{bot_summary}\n")

    # 四、热门概念题材异动榜（紧凑 6 列）
    lines.append(f"## 四、 热门概念题材异动榜（源：{con_src}）")
    if con_top:
        lines.append("| # | 热门概念 | 涨跌幅 | 主力净流入 | 涨/跌(涨停) | 人气龙头 |")
        lines.append("| :---: | :--- | :---: | :---: | :---: | :--- |")
        for idx_i, c in enumerate(con_top, 1):
            lp = f" ({fmt_cn_pct(c['leader_pct'])})" if c.get("leader_pct") is not None else ""
            lines.append(
                f"| {idx_i} | **{c['name']}** | {fmt_cn_pct(c['change_pct'])} | {c['metric']} | {c['up_down']} | `{c['leader']}`{lp} |"
            )
        lines.append("")
    if con_bot:
        bot_str = "、".join(f"**{c['name']}**({c['change_pct']:+.2f}%)" for c in con_bot)
        lines.append(f"> 📉 **退潮/领跌题材**：{bot_str}\n")

    # 五、两市成交额 Top 10 大资金主战场（紧凑 6 列）
    if top_turnover:
        lines.append("## 五、 两市成交额 Top 10 主力主战场")
        lines.append("| # | 代码 | 名称 | 最新价 | 涨跌幅 | 成交额(亿) / 换手 |")
        lines.append("| :---: | :---: | :--- | :---: | :---: | :---: |")
        for idx_i, st in enumerate(top_turnover, 1):
            lines.append(
                f"| {idx_i} | `{st['code']}` | **{st['name']}** | {st['price']} | {fmt_cn_pct(st['change_pct'])} | **{st['amount_yi']:.1f}亿** ({st['turnover']}%) |"
            )
        lines.append("")

    data_tables_md = "\n".join(lines)
    global _LAST_CN_RAW_NEWS
    _LAST_CN_RAW_NEWS = list(news_list)
    eff_date = (now_bj - dt.timedelta(hours=10)).date() if now_bj.hour < 9 else now_bj.date()
    news_tracker = NewsHistoryTracker()
    annotated_news = news_tracker.annotate_news_lines(news_list, eff_date, markets=("cn",))
    recent_mem_md = news_tracker.build_recent_memory_markdown(eff_date, markets=("cn",), max_days=7, max_items=22)
    mem_block = f"\n\n{recent_mem_md}" if recent_mem_md else ""
    llm_context = (
        f"{data_tables_md}{mem_block}\n\n"
        "## 今日盘中板块异动电报与财经要闻池（均带时间与来源；若标有 [🔁 往日已报·首见MM-DD] 代表前几日日报已出现过）\n"
        + "\n".join(annotated_news)
    )
    return data_tables_md, llm_context


def _is_retryable_llm_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(k in msg for k in ("503", "429", "unavailable", "overloaded", "timeout", "timed out", "rate", "resource_exhausted", "connection"))


def _validate_cn_output(content: str) -> Tuple[bool, str]:
    if len(content) < 600:
        return False, f"output too short ({len(content)} chars)"
    if "决策卡" not in content:
        return False, "missing 30s decision card section"
    if content.count("### ") < 3:
        return False, "missing required markdown sections"
    return True, "ok"


def _load_vertex_auth() -> Tuple[Optional[str], str, Optional[str]]:
    """加载 Vertex AI 服务账号 JSON 凭据（支持 VERTEX_CREDENTIALS_JSON、路径或本地 .vertex_sa.json），用于消耗 Google Cloud 迎新赠金"""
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


def _call_model_pool_with_backoff(
    prompt: str,
    models_to_try: List[str],
    gemini_api_key: Optional[str],
    validator: Any,
) -> Tuple[str, str]:
    """2轮阶梯退避强模型池重试（支持 Vertex AI 迎新赠金通道 / AI Studio / DeepSeek 无缝混排与自动兜底）"""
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
            kw["api_key"] = gemini_api_key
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

    for r_no, step_sleep, req_timeout in [(1, 10, 75), (2, 15, 85)]:
        if r_no == 2:
            logger.info("Round 1 strong-model pool exhausted; cooling down 25s before Round 2 retry...")
            time.sleep(25)
        for idx_m, model_name in enumerate(strong_models):
            try:
                logger.info("Calling strong LLM [Round %d/2]: %s ...", r_no, model_name)
                content = _call_one(model_name, req_timeout)
                ok_q, reason = validator(content)
                if ok_q:
                    return content, model_name
                logger.warning("Quality gate rejected %s (Round %d): %s", model_name, r_no, reason)
                last_err = RuntimeError(f"Quality gate rejected {model_name}: {reason}")
            except Exception as exc:
                logger.warning("Strong model %s failed (Round %d): %s", model_name, r_no, exc)
                last_err = exc
                if idx_m < len(strong_models) - 1 and _is_retryable_llm_error(exc):
                    time.sleep(step_sleep)

    for model_name in lite_models:
        for attempt in range(1, 3):
            try:
                logger.info("Calling fallback lite LLM: %s (attempt %d/2)...", model_name, attempt)
                content = _call_one(model_name, 65)
                ok_q, reason = validator(content)
                if (ok_q or attempt == 2) and content:
                    return content, model_name
                logger.warning("Quality gate warning on fallback %s: %s", model_name, reason)
            except Exception as exc:
                logger.warning("Fallback model %s attempt %d failed: %s", model_name, attempt, exc)
                last_err = exc
                if attempt < 2 and _is_retryable_llm_error(exc):
                    time.sleep(10)
    raise RuntimeError(f"All configured LLM models failed after 2-round backoff. Last error: {last_err}")


def call_cn_llm_analysis(date_str: str, phase_tag: str, llm_context: str) -> str:
    cfg = get_config()
    primary_model = cfg.litellm_model or "vertex_ai/gemini-4-carbon"
    fallbacks = list(cfg.litellm_fallback_models or ["vertex_ai/gemini-4-neon", "vertex_ai/gemini-helium", "vertex_ai/gemini-4-hydrogen", "vertex_ai/gemini-3.1-pro-preview", "vertex_ai/gemini-3.5-flash-lite", "gemini/gemini-4-helium"])
    models_to_try = [primary_model] + [m for m in fallbacks if m != primary_model]
    api_key = os.getenv("GEMINI_API_KEY") or cfg.gemini_api_key

    prompt = f"""你是一位资深 A 股策略首席分析师与游资复盘专家。请基于下方 {date_str}（{phase_tag}）采集的真实数据与快讯，撰写一份**层次分明、易读高密度、总字数控制在 1,500 ~ 2,400 中文字**的《A股日报》精炼复盘。

**铁律（必须严格遵守）**：
1. **严禁编造数据**：所有成交额、涨跌家数、涨停/跌停家数、板块净流入与涨幅必须 100% 源自下方表格；若某项缺失，直说“未返回”，绝不捏造！
2. **禁止废话与复读**：同一结论或点位不要在多个章节反复粘贴。
3. **新闻必须带出处时间**：引用重大消息时保留 `[时间 | 来源]`。
{READABLE_STYLE_RULES}
5. **新旧催化动态收录与首见打标**：
   - 核心政策与产业电报**不卡死 5~6 条**，凡有实质盘面催化的尽数收录（**动态 6~12 条**，若 `≥8` 条可按 **【宏观与政策风向】** 与 **【产业与题材催化】** 分组）；
   - 当日首次出现的新消息标 **`🆕 [新催化 | MM-DD HH:MM | 来源]`**；
   - 若快讯标有 `[🔁 往日已报·首见MM-DD]` 或命中【近7日重点事件记忆库】中的往日消息：无新变化的纯炒冷饭直接剔除；若属跨日持续发酵或今日盘面出现“分歧兑现/利空脱敏”，标 **`🔁 [延续·首见MM-DD | MM-DD HH:MM | 来源]`** 并点明 **`→ 今日增量/盘面反应：...`**（严禁编造库外首见日）。

请严格按以下 Markdown 结构输出：

### ⚡ 30秒一屏决策卡
- **盘面定调**：（1句话：权重 vs 双创强弱 + 量能 + 涨跌家数比 + 情绪评分 0~100分 及阶段）
- **最强主线**：（点名今日资金净流入与涨停最集中的 2 个主线板块 + 核心龙头）
- **避雷方向**：（点名领跌/资金流出最明显的 1~2 个方向）
- **明日/后续应对**：（1句话给出仓位与操作节奏建议）

### 🔥 一、 板块异动拆解与主力资金主战场
- **领涨主线深挖（拆为 2~3 条独立二级子项，每条聚焦 1 个方向，拒绝分号长段）**
  - **主线一（板块名）**：触发催化 + 主力净流入/涨停梯队健康度 + 领涨龙头；
  - **主线二（板块名）**：触发催化 + 资金承接力度 + 领涨龙头。
- **大资金抱团主战场**：结合【成交额 Top 10】，用 1~2 条短句点出百亿级大资金今天在进攻还是撤离哪些核心大票。
- **退潮与雷区**：简要点名领跌板块及杀跌逻辑。

### 📰 二、 核心政策与产业催化电报（动态 6~12 条，有实质催化尽数收录）
- 新消息格式：`- **🆕 [新催化 | MM-DD HH:MM | 来源]** 精炼摘要 → **【利好/利空：对应板块】**（盘面兑现度）`
- 往日延续消息格式：`- **🔁 [延续·首见MM-DD | MM-DD HH:MM | 来源]** 事件简述 → **今日增量/盘面反应**：新进展或今日资金承接/兑现情况（【对应板块】）`。

### 🧭 三、 关键点位与交易预案
- 给出上证指数、创业板指下一交易日关键支撑/压力位及量能观察阈值（3~4 条清爽短句）。

---
以下为实时采集的当日 A 股全景数据与快讯池：

{llm_context}"""

    content, model_name = _call_model_pool_with_backoff(prompt, models_to_try, api_key, _validate_cn_output)
    content = polish_ai_markdown(content)
    return content + f"\n\n---\n*🤖 分析生成模型：`{model_name}` ｜ 注：A股红涨(🔴)绿跌(🟢)，仅供投研参考，不构成投资建议。*"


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
    if now_bj.hour < 9:
        session_date = (now_bj - dt.timedelta(hours=10)).date()
    else:
        session_date = now_bj.date()
    bj_date_str = session_date.strftime("%Y-%m-%d")

    if not args.force_run:
        if 9 <= now_bj.hour < 15:
            logger.warning(
                "Skipping delayed schedule run during intraday hours (%s is before 15:00 A-share close).",
                now_bj.strftime("%Y-%m-%d %H:%M"),
            )
            return 0
        if not is_cn_trading_day(session_date):
            logger.info("Skipping run: %s is not an A-share (XSHG) trading day.", bj_date_str)
            return 0

    is_intraday_preview = 9 <= now_bj.hour < 15
    phase_tag = (
        f"午盘/盘中升级预览版（正式收盘版 15:15 自动推送）"
        if is_intraday_preview
        else "收盘日报"
    )
    if is_intraday_preview:
        subject = f"🇨🇳 A股盘中预览日报 | 实时宽度 · 板块异动龙头 · 核心资讯 - {bj_date_str}"
    else:
        subject = f"🇨🇳 A股收盘日报 | 当日交易量能 · 板块异动龙头 · 核心资讯 - {bj_date_str}"
    min_sent_utc = dt.datetime.combine(session_date, dt.time(15, 0), tzinfo=BJ_TZ).astimezone(dt.timezone.utc)

    if not args.allow_duplicate and is_email_already_delivered(subject, min_sent_utc):
        return 0

    logger.info("Starting A股%s (%s)...", phase_tag, bj_date_str)

    data_tables_md, llm_context = build_cn_data_markdown(now_bj)
    ai_analysis_md = call_cn_llm_analysis(bj_date_str, phase_tag, llm_context)
    try:
        NewsHistoryTracker().record_report_news(
            ai_analysis_md,
            _LAST_CN_RAW_NEWS,
            session_date,
            market="cn",
            edition="cn_close",
        )
    except Exception as exc:
        logger.warning("NewsHistoryTracker CN save warning: %s", exc)

    header_md = (
        f"# 🇨🇳 A股{'收盘日报' if not is_intraday_preview else '盘中预览日报'}（{bj_date_str}）\n\n"
        f"> **报告状态**：**{phase_tag}** ｜ **生成时间**：北京时间 `{now_bj.strftime('%Y-%m-%d %H:%M')}`  \n"
        f"> **覆盖范围**：核心宽基指数 ｜ 两市量能与涨跌停宽度 ｜ 行业与概念主力资金异动 ｜ 成交额Top10主战场 ｜ 7x24要闻\n\n"
        f"---\n\n"
    )
    full_report_md = f"{header_md}{ai_analysis_md}\n\n---\n\n{data_tables_md}\n"

    reports_dir = Path("reports")
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_file = reports_dir / f"cn_close_{session_date.strftime('%Y%m%d')}.md"
    report_file.write_text(full_report_md, encoding="utf-8")
    logger.info("Saved A-share report to %s (%d chars)", report_file, len(full_report_md))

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
            logger.error("Failed to send A-share report email after 3 attempts!")
            return 1
        logger.info("Successfully sent email with subject: %s", subject)
    else:
        logger.warning("Email not configured; report saved locally only.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
