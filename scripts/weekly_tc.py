"""Apply one verified SMM weekly TC observation without rewriting history."""

from __future__ import annotations

import argparse
import csv
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import http.client
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.script_utils import parse_report_date

HEADERS = ("assessment_date", "value_usd_per_dmt", "change_usd_per_dmt", "source_url", "source_note")
TC_FIELDS = {"assessment_date", "value_usd_per_dmt", "source_url", "source_note"}
SMM_PRODUCT_ID = "201910240001"
SMM_HISTORY_URL = (
    "https://www-old.metal.com/api/spotcenter/get_mixen_history_prices"
    "?id={product_id}&beginDate={begin_date}&endDate={end_date}"
)
SMM_PRODUCT_URL = "https://www-old.metal.com/api/spotcenter/get_product_info?id={product_id}"
SMM_RETRY_DELAYS = (2, 4)
_SMM_MAX_BYTES = 1024 * 1024


def tc_rows(text: str) -> list[dict[str, str]]:
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if tuple(reader.fieldnames or ()) != HEADERS:
        raise ValueError("Unexpected TC CSV schema")
    rows = list(reader)
    if not rows:
        raise ValueError("TC CSV needs an existing baseline")
    return rows


def update_tc(text: str, observation: dict | None, week_start: date) -> tuple[str, str]:
    rows = tc_rows(text)
    week_end = week_start + timedelta(days=6)
    existing = [row for row in rows if week_start <= parse_report_date(row["assessment_date"]) <= week_end]
    if observation is None:
        return text, "existing" if existing else "unavailable"
    if not isinstance(observation, dict) or observation.keys() != TC_FIELDS:
        raise ValueError("TC requires a date, value, URL and source note")
    assessment = parse_report_date(observation["assessment_date"])
    value_text = observation["value_usd_per_dmt"]
    if not week_start <= assessment <= week_end:
        raise ValueError("TC assessment falls outside the report week")
    if not isinstance(value_text, str) or not re.fullmatch(r"-?\d+(?:\.\d{1,2})?", value_text):
        raise ValueError("TC must be a decimal string with at most two places")
    url = urlsplit(observation["source_url"])
    note = observation["source_note"]
    if (url.scheme not in ("http", "https") or not url.hostname or url.username or url.password
            or not isinstance(note, str) or not note.strip()):
        raise ValueError("TC requires a public source URL and a nonempty source note")
    value = Decimal(value_text)
    if existing:
        if len(existing) != 1 or existing[0]["assessment_date"] != str(assessment) or (
            Decimal(existing[0]["value_usd_per_dmt"]) != value
        ):
            raise ValueError("TC observation conflicts with an existing assessment for this week")
        return text, "existing"
    previous = rows[-1]
    if assessment <= parse_report_date(previous["assessment_date"]):
        raise ValueError("TC assessments must be appended chronologically")
    change = value - Decimal(previous["value_usd_per_dmt"])
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\n").writerow(
        (str(assessment), f"{value:.2f}", f"{change:.2f}", observation["source_url"],
         f"{note.strip()} Prior CSV value {previous['value_usd_per_dmt']} USD/dmt."),
    )
    separator = "" if text.endswith("\n") else "\n"
    return text + separator + buffer.getvalue(), "updated"


def _format_decimal_2dp(raw: object) -> str | None:
    if isinstance(raw, bool) or raw is None:
        return None
    text = str(raw).strip()
    if not re.fullmatch(r"-?\d+(?:\.\d{1,2})?", text):
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    if not value.is_finite():
        return None
    return f"{value:.2f}"


def _fetch_json_via_curl(url: str, timeout: float) -> dict:
    curl = shutil.which("curl")
    if not curl:
        raise RuntimeError("curl executable not found for HTTPS fallback")
    proc = subprocess.Popen(
        [
            curl, "-sS", "-L", "--compressed", "--max-time", str(timeout),
            "-H", "User-Agent: WeeklyReportTcFetcher/1.0",
            "-H", "Accept: application/json",
            "-w", "\n%{http_code}", "--", url,
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        raw = proc.stdout.read(_SMM_MAX_BYTES + 64)
        if len(raw) > _SMM_MAX_BYTES + 63:
            proc.kill()
            proc.wait()
            raise RuntimeError("SMM API response exceeded size limit")
        stderr = proc.stderr.read().decode("utf-8", errors="replace").strip()
        proc.wait(timeout=max(5.0, timeout))
    except Exception:
        proc.kill()
        proc.wait()
        raise
    if proc.returncode:
        raise RuntimeError(stderr or f"curl exited with code {proc.returncode}")
    body, sep, code_bytes = raw.rpartition(b"\n")
    if not sep or not code_bytes.strip().isdigit():
        raise RuntimeError("curl returned unexpected response format")
    status = int(code_bytes.strip())
    if status != 200:
        raise RuntimeError(f"SMM API HTTP {status}")
    payload = json.loads(body.decode("utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError("SMM API returned non-object JSON")
    return payload


def fetch_json_with_retry(url: str, *, timeout: float = 20.0) -> dict:
    request = Request(
        url,
        headers={"User-Agent": "WeeklyReportTcFetcher/1.0", "Accept": "application/json"},
    )
    last_error: BaseException | None = None
    for attempt in range(len(SMM_RETRY_DELAYS) + 1):
        try:
            try:
                with urlopen(request, timeout=timeout) as response:
                    if response.status != 200:
                        raise RuntimeError(f"SMM API HTTP {response.status}")
                    raw = response.read(_SMM_MAX_BYTES + 1)
                    if len(raw) > _SMM_MAX_BYTES:
                        raise RuntimeError("SMM API response exceeded size limit")
                    payload = json.loads(raw.decode("utf-8"))
                    if not isinstance(payload, dict):
                        raise RuntimeError("SMM API returned non-object JSON")
                    return payload
            except HTTPError as error:
                if error.code in {401, 403, 404}:
                    raise RuntimeError(f"SMM API HTTP {error.code}") from error
                raise RuntimeError(f"Transient SMM API HTTP {error.code}") from error
            except (URLError, TimeoutError, http.client.HTTPException, OSError, UnicodeDecodeError) as error:
                if url.startswith("https://") and shutil.which("curl"):
                    return _fetch_json_via_curl(url, timeout)
                raise RuntimeError(f"SMM API request failed: {error}") from error
        except (RuntimeError, json.JSONDecodeError, TimeoutError) as error:
            last_error = error
            if "HTTP 401" in str(error) or "HTTP 403" in str(error) or "HTTP 404" in str(error):
                raise
            if attempt >= len(SMM_RETRY_DELAYS):
                raise
            sleep(SMM_RETRY_DELAYS[attempt])
    raise RuntimeError(str(last_error) if last_error else "SMM API request failed")


def _is_non_mixed(value: object) -> bool:
    return type(value) is not bool and value in (0, "0")


def _extract_product_latest(payload: dict, week_start: date, week_end: date) -> dict | None:
    if payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
        return None
    product_info = payload["data"].get("productInfo")
    if not isinstance(product_info, dict):
        return None
    if str(product_info.get("productId", "")).strip() != SMM_PRODUCT_ID:
        return None
    latest = (product_info.get("latestPrice") or {}).get("metalsPrice")
    if not isinstance(latest, dict):
        return None
    if str(latest.get("productId", "")).strip() != SMM_PRODUCT_ID:
        return None
    if not _is_non_mixed(latest.get("isMixed", 0)):
        return None
    if str(latest.get("unit", "")).strip().lower() != "$/dmt":
        return None
    try:
        assessment = parse_report_date(latest.get("renewDate"))
    except ValueError:
        return None
    if not week_start <= assessment <= week_end:
        return None
    value = _format_decimal_2dp(latest.get("average"))
    if value is None:
        return None
    return {
        "assessment_date": str(assessment),
        "value_usd_per_dmt": value,
        "vchange": latest.get("vchange"),
        "unit": str(latest.get("unit")).strip(),
        "product_name": str(product_info.get("productName", "SMM Copper Concentrate Index (Weekly)")).strip(),
    }


def _extract_history_points(payload: dict, week_start: date, week_end: date) -> list[dict]:
    if payload.get("code") != 0 or not isinstance(payload.get("data"), list):
        return []
    points: list[dict] = []
    for item in payload["data"]:
        if not isinstance(item, dict):
            continue
        if str(item.get("ProductID", "")).strip() != SMM_PRODUCT_ID:
            continue
        if not _is_non_mixed(item.get("is_mixed", 0)):
            continue
        if str(item.get("unit", "")).strip().lower() != "$/dmt":
            continue
        try:
            assessment = parse_report_date(item.get("RenewDate"))
        except ValueError:
            continue
        if not week_start <= assessment <= week_end:
            continue
        value = _format_decimal_2dp(item.get("Average"))
        if value is None:
            continue
        points.append({
            "assessment_date": str(assessment),
            "value_usd_per_dmt": value,
            "vchange": item.get("Vchange"),
            "unit": str(item.get("unit")).strip(),
            "is_mixed": item.get("is_mixed", 0),
        })
    return points


def fetch_smm_weekly_tc(
    week_start: date,
    *,
    tc_csv_text: str | None = None,
    fetcher=fetch_json_with_retry,
) -> dict:
    if week_start.weekday() != 0:
        raise ValueError("week_start must be a Monday")
    week_end = week_start + timedelta(days=6)
    prior_row = None
    if tc_csv_text is not None:
        rows = tc_rows(tc_csv_text)
        prior_row = rows[-1]
        existing = [row for row in rows if week_start <= parse_report_date(row["assessment_date"]) <= week_end]
        if existing:
            row = existing[-1]
            return {
                "status": "existing",
                "week_start": str(week_start),
                "week_end": str(week_end),
                "tc": None,
                "existing_row": row,
                "tc_note": (
                    f"现有 TC CSV 已包含本期评估（{row['assessment_date']}，{row['value_usd_per_dmt']} USD/dmt），"
                    "按规则填 tc=null，不重复写入。"
                ),
            }

    history_url = SMM_HISTORY_URL.format(
        product_id=SMM_PRODUCT_ID, begin_date=str(week_start), end_date=str(week_end),
    )
    product_url = SMM_PRODUCT_URL.format(product_id=SMM_PRODUCT_ID)
    history_payload = None
    product_payload = None
    errors: list[str] = []

    try:
        history_payload = fetcher(history_url)
    except Exception as error:
        errors.append(f"history_api: {error}")

    try:
        product_payload = fetcher(product_url)
    except Exception as error:
        errors.append(f"product_api: {error}")

    history_points = _extract_history_points(history_payload, week_start, week_end) if history_payload else []
    product_point = _extract_product_latest(product_payload, week_start, week_end) if product_payload else None

    if len(history_points) > 1:
        unique_pairs = {(p["assessment_date"], p["value_usd_per_dmt"]) for p in history_points}
        if len(unique_pairs) > 1:
            return {
                "status": "conflict",
                "week_start": str(week_start),
                "week_end": str(week_end),
                "tc": None,
                "history_points": history_points,
                "product_point": product_point,
                "errors": errors,
                "tc_note": f"SMM 公开历史接口在 {week_start} 至 {week_end} 返回多条不同周度评估，需人工核查。",
            }
        history_points = [history_points[0]]

    if history_points and product_point and history_points[0]["assessment_date"] == product_point["assessment_date"]:
        if Decimal(history_points[0]["value_usd_per_dmt"]) != Decimal(product_point["value_usd_per_dmt"]):
            return {
                "status": "conflict",
                "week_start": str(week_start),
                "week_end": str(week_end),
                "tc": None,
                "history_points": history_points,
                "product_point": product_point,
                "errors": errors,
                "tc_note": (
                    f"SMM 公开历史接口（{history_points[0]['value_usd_per_dmt']}）与公开产品接口"
                    f"（{product_point['value_usd_per_dmt']}）在 {history_points[0]['assessment_date']} 数值冲突。"
                ),
            }

    if history_points:
        chosen = history_points[0]
        source_url = history_url
        cross_checked = (
            product_point is not None
            and product_point["assessment_date"] == chosen["assessment_date"]
            and Decimal(product_point["value_usd_per_dmt"]) == Decimal(chosen["value_usd_per_dmt"])
        )
        cross_note = (
            f"SMM 公开产品接口 {product_url} 明确标注 {product_point['product_name']} 并交叉确认日期、均价、单位及 Vchange={product_point['vchange']}。"
            if cross_checked
            else "SMM 公开历史接口独立返回合格非混合周评估。"
        )
        source_note = (
            f"SMM 公开历史接口 HTTP 200，产品 {SMM_PRODUCT_ID} 的有效单条周评估："
            f"RenewDate={chosen['assessment_date']}、Average={chosen['value_usd_per_dmt']}、"
            f"unit={chosen['unit']}、is_mixed={chosen['is_mixed']}。{cross_note}"
        )
    elif product_point is not None:
        chosen = product_point
        source_url = product_url
        source_note = (
            f"SMM 公开产品接口 HTTP 200，产品 {SMM_PRODUCT_ID}（{product_point['product_name']}）"
            f"最新有效周评估：renewDate={chosen['assessment_date']}、average={chosen['value_usd_per_dmt']}、"
            f"unit={chosen['unit']}、isMixed=0。"
        )
    else:
        status = "error" if (history_payload is None and product_payload is None) else "missing"
        reason = "; ".join(errors) if errors else "接口未返回本期合格非混合周评估（可能为节假日停报或尚未发布）"
        return {
            "status": status,
            "week_start": str(week_start),
            "week_end": str(week_end),
            "tc": None,
            "history_url": history_url,
            "product_url": product_url,
            "errors": errors,
            "tc_note": f"核查 SMM 公开历史接口与产品接口后未取得 {week_start} 至 {week_end} 合格周度 TC：{reason}。",
        }

    tc_obj = {
        "assessment_date": chosen["assessment_date"],
        "value_usd_per_dmt": chosen["value_usd_per_dmt"],
        "source_url": source_url,
        "source_note": source_note,
    }
    calculated_change = None
    if tc_csv_text is not None:
        update_tc(tc_csv_text, tc_obj, week_start)
        if prior_row is not None:
            calculated_change = f"{Decimal(tc_obj['value_usd_per_dmt']) - Decimal(prior_row['value_usd_per_dmt']):.2f}"
    prior_desc = (
        f"较 CSV 上期（{prior_row['assessment_date']}，{prior_row['value_usd_per_dmt']} USD/dmt）变动 {calculated_change} USD/dmt。"
        if prior_row is not None and calculated_change is not None
        else ""
    )
    return {
        "status": "found",
        "week_start": str(week_start),
        "week_end": str(week_end),
        "tc": tc_obj,
        "calculated_change_usd_per_dmt": calculated_change,
        "api_vchange": chosen.get("vchange"),
        "cross_checked_product_api": bool(history_points and product_point and history_points[0]["assessment_date"] == product_point["assessment_date"]),
        "errors": errors,
        "tc_note": (
            f"经核查 SMM 公开接口（产品 {SMM_PRODUCT_ID}，窗口 {week_start} 至 {week_end}），"
            f"取得 {chosen['assessment_date']} 有效周度均价 {chosen['value_usd_per_dmt']} USD/dmt（is_mixed=0）。{prior_desc}"
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--week-start", type=date.fromisoformat, required=True, help="Monday of the report week")
    parser.add_argument("--tc-csv", type=Path, help="Optional TC CSV path to check existing rows and prior value")
    args = parser.parse_args(argv)
    try:
        csv_text = args.tc_csv.read_text(encoding="utf-8-sig") if args.tc_csv else None
        result = fetch_smm_weekly_tc(args.week_start, tc_csv_text=csv_text)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result["status"] in {"existing", "found", "missing"} else 1
    except (OSError, ValueError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

