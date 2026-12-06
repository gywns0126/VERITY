"""Shiller CAPE from a dated Multpl quote or Shiller's own monthly workbook."""
from __future__ import annotations

import logging
import math
import re
from struct import error as StructError
from datetime import date
from html import unescape
from typing import Optional
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

from api.config import now_kst
from api.utils.macro_runtime import CollectionDeadline, collection_budget, request_timeout

logger = logging.getLogger(__name__)

# The chart's current timestamp omits the year; the linked table states it.
MULTPL_URL = "https://www.multpl.com/shiller-pe/table/by-month"
SHILLER_URL = "https://shillerdata.com/"
_MAX_MULTPL_AGE_DAYS = 7
_META_RE = re.compile(r"Current Shiller PE Ratio is ([\d.]+)", re.IGNORECASE)
_CHANGE_RE = re.compile(r"a change of ([+-]?[\d.]+) from previous", re.IGNORECASE)
_TABLE_RE = re.compile(r'<table\b[^>]*\bid=[\"\']datatable[\"\'][^>]*>(.*?)</table>', re.I | re.S)
_ROW_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.I | re.S)
_CELL_RE = re.compile(r"<td\b[^>]*>(.*?)</td>", re.I | re.S)
_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def _source_date(html: str, current_value: float) -> Optional[str]:
    """Accept only an explicit date on the first table row matching this quote."""
    table = _TABLE_RE.search(html)
    rows = _ROW_RE.findall(table.group(1)) if table else []
    row = next((row for row in rows if re.search(r"<td\b", row, re.I)), "")
    cells = _CELL_RE.findall(row)
    if len(cells) != 2:
        return None
    cells = [unescape(re.sub(r"<[^>]+>", "", cell)).strip() for cell in cells]
    match = re.fullmatch(r"([A-Z][a-z]{2})\s+(\d{1,2}),\s+(\d{4})", cells[0])
    if not match:
        return None
    try:
        if float(cells[1].replace(",", "")) != current_value:
            return None
        month, day, year = match.groups()
        return date(int(year), _MONTHS.index(month) + 1, int(day)).isoformat()
    except ValueError:
        return None


def _fetch_multpl(today: date) -> dict:
    response = requests.get(
        MULTPL_URL,
        headers={"User-Agent": "Mozilla/5.0 VERITY/1.0 health-check"},
        timeout=request_timeout(8),
    )
    response.raise_for_status()
    html = response.text
    match = _META_RE.search(html)
    if not match:
        raise ValueError("missing current quote")
    value = float(match.group(1))
    source_day = _source_date(html, value)
    if not source_day or not math.isfinite(value) or value <= 0:
        raise ValueError("missing or invalid dated quote")
    if not 0 <= (today - date.fromisoformat(source_day)).days <= _MAX_MULTPL_AGE_DAYS:
        raise ValueError(f"current quote outside daily freshness window ({source_day})")
    change = _CHANGE_RE.search(html)
    return {
        "value": value,
        "change_from_prev_close": float(change.group(1)) if change else None,
        "source": "multpl.com (Shiller PE)",
        "series_id": "MULTPL_SHILLER_PE",
        "source_as_of": source_day,
        "source_url": MULTPL_URL,
    }


def _shiller_month(sheet, today: date) -> tuple[str, float]:
    for row in range(min(sheet.nrows, 20)):
        headers = sheet.row_values(row)
        if headers[0] == "Date" and "CAPE" in headers:
            cape_col = headers.index("CAPE")
            break
    else:
        raise ValueError("Date/CAPE workbook headers missing")

    latest = (0, 0)
    latest_value = None
    for row in range(row + 1, sheet.nrows):
        raw = sheet.cell_value(row, 0)
        if not isinstance(raw, (int, float)) or not math.isfinite(raw):
            continue
        # Excel stores YYYY.10 as numeric YYYY.1. Keep both decimal positions.
        year_month = round(raw * 100)
        year, month = divmod(year_month, 100)
        if 1 <= month <= 12 and (year, month) > latest:
            latest = (year, month)
            latest_value = sheet.cell_value(row, cape_col)

    year, month = latest
    month_lag = 12 * (today.year - year) + today.month - month
    if not 0 <= month_lag <= 1:
        raise ValueError(f"workbook month outside monthly freshness window ({year:04d}-{month:02d})")
    if not isinstance(latest_value, (int, float)) or not math.isfinite(latest_value) or latest_value <= 0:
        raise ValueError("latest workbook CAPE is absent or invalid")
    return f"{year:04d}-{month:02d}", latest_value


def _fetch_shiller(today: date) -> dict:
    import xlrd  # Load the legacy workbook reader only when the fallback is needed.

    with collection_budget(10):
        landing = requests.get(SHILLER_URL, timeout=request_timeout(5))
        landing.raise_for_status()
        page = BeautifulSoup(landing.text, "html.parser")
        for anchor in page.find_all("a", href=True):
            url = urljoin(SHILLER_URL, anchor["href"])
            parts = urlsplit(url)
            if (parts.scheme == "https" and parts.netloc == "img1.wsimg.com"
                    and parts.path.endswith("/ie_data.xls")):
                break
        else:
            raise ValueError("ie_data.xls download link missing")
        workbook = requests.get(url, timeout=request_timeout(8))
        workbook.raise_for_status()

    try:
        book = xlrd.open_workbook(file_contents=workbook.content, on_demand=True)
        try:
            month, value = _shiller_month(book.sheet_by_name("Data"), today)
        finally:
            book.release_resources()
    except (xlrd.XLRDError, xlrd.compdoc.CompDocError, StructError, IndexError) as error:
        raise ValueError("invalid ie_data.xls workbook") from error
    return {
        "value": value,
        "change_from_prev_close": None,
        "source": "Robert Shiller (monthly CAPE workbook)",
        "series_id": "SHILLER_MONTHLY_CAPE",
        "source_as_of": month,
        "source_url": url,
    }


def fetch_cape() -> Optional[dict]:
    """Return a current observation with its source period and collection clock."""
    today = now_kst().date()
    for source, fetch in (("multpl", _fetch_multpl), ("shiller_monthly", _fetch_shiller)):
        try:
            row = fetch(today)
        except requests.HTTPError as error:
            status = error.response.status_code if error.response is not None else "unknown"
            logger.warning("CAPE %s HTTP %s", source, status)
        except (requests.RequestException, CollectionDeadline, ImportError, ValueError) as error:
            logger.warning("CAPE %s unavailable: %s", source, error)
        else:
            logger.info("CAPE %s source_period=%s", source, row["source_as_of"])
            return {**row, "as_of": now_kst().isoformat(timespec="seconds")}
    return None
