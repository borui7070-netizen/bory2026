"""Collect and validate monthly snapshots from GitHub's official repository search."""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
import time
from datetime import datetime, timezone as dt_timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


ENDPOINT = "https://api.github.com/search/repositories"
TARGET = 300
PAGE_SIZE = 100
ATTEMPTS = 3
UTC = dt_timezone.utc


class Incomplete(Exception):
    """The collected pages cannot establish an uninterrupted ranking."""


class Unavailable(Exception):
    """A non-retryable API failure, or an exhausted API retry budget."""


def _now():
    return datetime.now(UTC)


def _period_check(period):
    if not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", period):
        raise ValueError(f"无效快照月份 {period!r}，使用 YYYY-MM。")


def _url(threshold, page):
    # GitHub's documented default excludes forks. Verify every result as well.
    return ENDPOINT + "?" + urlencode({
        "q": f"is:public stars:>={threshold}",
        "sort": "stars", "order": "desc", "per_page": PAGE_SIZE, "page": page,
    })


def _retry_delay(error, attempt):
    retry_after = error.headers.get("Retry-After", "")
    if retry_after.isdigit():
        return max(1, int(retry_after))
    reset = error.headers.get("X-RateLimit-Reset", "")
    if error.headers.get("X-RateLimit-Remaining") == "0" and reset.isdigit():
        return max(1, int(reset) - int(time.time()) + 1)
    if error.code in (403, 429):
        return 60 * (attempt + 1)
    return 2 ** (attempt + 1)


def _fetch_page(threshold, page):
    url = _url(threshold, page)
    req = Request(url, headers={
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "github-stars-top100-tracker",
        "Cache-Control": "no-cache",
    })
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        req.add_unredirected_header("Authorization", "Bearer " + token)
    for attempt in range(ATTEMPTS):
        try:
            with urlopen(req, timeout=40) as response:
                contents = json.load(response)
                received = _now()
                stamp = response.headers.get("Date")
                if stamp and abs((received - parsedate_to_datetime(stamp)).total_seconds()) > 900:
                    raise Incomplete(f"第 {page} 页的 HTTP Date 与采集时钟相差超过 15 分钟（{stamp}），需重新取得当期数据。")
                metadata = {
                    "page": page, "url": url, "received_at": received.isoformat(),
                    "http_date": stamp, "request_id": response.headers.get("X-GitHub-Request-Id"),
                }
                return contents, metadata
        except HTTPError as exc:
            message = f"GitHub 搜索 HTTP {exc.code}，第 {page} 页"
            rate_limited = exc.code == 429 or (
                exc.code == 403 and (
                    exc.headers.get("Retry-After") is not None
                    or exc.headers.get("X-RateLimit-Remaining") == "0"
                    or b"rate limit" in exc.read(2048).lower()
                )
            )
            if not rate_limited and exc.code not in {408, 500, 502, 503, 504}:
                raise Unavailable(message) from exc
            delay = _retry_delay(exc, attempt)
            if attempt + 1 == ATTEMPTS or delay > 180:
                raise Unavailable(f"{message}，服务端建议或恢复等待 {delay} 秒。") from exc
        except (URLError, TimeoutError, HTTPException, ValueError) as exc:
            if attempt + 1 == ATTEMPTS:
                raise Unavailable(f"连续 {ATTEMPTS} 次无法读取第 {page} 页：{exc}") from exc
            delay = 2 ** (attempt + 1)
        time.sleep(delay)


def _checked_page(threshold, page):
    body, metadata = _fetch_page(threshold, page)
    if not isinstance(body, dict) or body.get("incomplete_results") is not False:
        raise Incomplete(f"第 {page} 页返回 incomplete_results 或无有效完整性标记。")
    if type(body.get("total_count")) is not int or not isinstance(body.get("items"), list):
        raise Incomplete(f"第 {page} 页缺少有效 total_count 或 items。")
    return body["total_count"], body["items"], metadata


def _first_page(probes):
    lower, upper = 0, None
    threshold = 60_000
    # Count is non-increasing in the lower star bound. Bracket, then bisect.
    for _ in range(40):
        total, items, meta = _checked_page(threshold, 1)
        probes.append({"minimum_stars": threshold, "total_count": total, **meta})
        if TARGET <= total <= 1000:
            return threshold, total, items, meta
        if total > 1000:
            lower = threshold + 1
        else:
            upper = threshold - 1
        if upper is not None and lower > upper:
            break
        threshold = (lower + upper) // 2 if upper is not None else max(lower, threshold * 2)
    raise Incomplete("调整 Stars 下限后，未得到覆盖 300 至 1,000 项的查询。")


def _repository(item, observed_at, threshold):
    if not isinstance(item, dict) or item.get("fork") is not False or item.get("private") is not False:
        raise Incomplete("搜索结果出现 Fork、非公开仓库或缺少可见性标记。")
    full_name = item.get("full_name")
    if not isinstance(full_name, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", full_name, re.ASCII):
        raise Incomplete("搜索结果中的仓库全名无效。")
    if item.get("html_url") != "https://github.com/" + full_name:
        raise Incomplete(f"{full_name} 的 GitHub 链接与全名不一致。")
    if (type(item.get("id")) is not int or item["id"] <= 0
            or type(item.get("stargazers_count")) is not int or item["stargazers_count"] < threshold
            or type(item.get("archived")) is not bool):
        raise Incomplete(f"{full_name} 的仓库 ID、星数或归档状态无效。")
    return {
        key: item.get(key)
        for key in ("id", "full_name", "html_url", "stargazers_count", "archived", "description", "language")
    } | {"observed_at": observed_at}


def _attempt(seen, probes):
    threshold, total, items, metadata = _first_page(probes)
    pages = []
    previous_stars = None
    for page in range(1, (total + PAGE_SIZE - 1) // PAGE_SIZE + 1):
        if page > 1:
            page_total, items, metadata = _checked_page(threshold, page)
            if page_total != total:
                raise Incomplete(f"分页期间匹配数从 {total} 变为 {page_total}。")
        expected = min(PAGE_SIZE, total - (page - 1) * PAGE_SIZE)
        if len(items) != expected:
            raise Incomplete(f"第 {page} 页预期 {expected} 项，实际 {len(items)} 项。")
        pages.append(metadata)
        for item in items:
            repo = _repository(item, metadata["received_at"], threshold)
            if repo["id"] in seen:
                raise Incomplete(f"第 {page} 页重复出现仓库 ID {repo['id']}。")
            stars = repo["stargazers_count"]
            if previous_stars is not None and previous_stars < stars:
                raise Incomplete(f"第 {page} 页的 Stars 与前条记录出现逆序。")
            seen[repo["id"]] = repo
            previous_stars = stars
        # Include the *entire* tie at the 300th star count before using the ID
        # tiebreaker. Usually only the first four pages are needed.
        if len(seen) > TARGET and previous_stars < list(seen.values())[TARGET - 1]["stargazers_count"]:
            break
    rows = sorted(seen.values(), key=lambda r: (-r["stargazers_count"], r["id"]))
    if len(rows) < TARGET:
        raise Incomplete(f"仅取得 {len(rows)} 个有效唯一仓库。")
    return {
        "minimum_stars": threshold, "matched_count": total, "checked_count": len(rows),
        "pages": pages, "repositories": rows[:TARGET],
    }


def _checked_snapshot(snapshot, period):
    if snapshot.get("period") != period or snapshot.get("complete") is not True:
        raise ValueError("快照月份或完整性标记不正确。")
    zone = ZoneInfo(snapshot["timezone"])
    start, end = (datetime.fromisoformat(snapshot[k]) for k in ("started_at", "captured_at"))
    if start.tzinfo is None or end.tzinfo is None or start > end or end.astimezone(zone).strftime("%Y-%m") != period:
        raise ValueError("快照采集时间与标记月份不一致。")
    rows = snapshot["repositories"]
    if len(rows) != TARGET or len({r["id"] for r in rows}) != TARGET:
        raise ValueError("快照必须含有 300 项唯一仓库 ID。")
    keys = []
    for row in rows:
        if type(row["id"]) is not int or type(row["stargazers_count"]) is not int or row["stargazers_count"] < 0:
            raise ValueError("快照 ID 或累计星数无效。")
        timestamp = datetime.fromisoformat(row["observed_at"])
        if timestamp.tzinfo is None or not start <= timestamp <= end:
            raise ValueError("仓库观测时间超出快照的采集区间。")
        keys.append((-row["stargazers_count"], row["id"]))
    if keys != sorted(keys):
        raise ValueError("快照未按累计星数降序、同星 ID 升序排列。")
    return snapshot


def load_snapshot(root: Path, period: str) -> dict | None:
    _period_check(period)
    matches = sorted((Path(root) / "data" / "snapshots").glob(f"{period}_*.json"))
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError(f"{period} 出现 {len(matches)} 份确认快照，请先核对文件。")
    return _checked_snapshot(json.loads(matches[0].read_text(encoding="utf-8")), period)


def _write_once(folder, period, payload):
    folder.mkdir(parents=True, exist_ok=True)
    stamp = _now().strftime("%Y%m%dT%H%M%S%fZ")
    target = folder / f"{period}_{stamp}.json"
    with tempfile.NamedTemporaryFile(dir=folder, mode="w", encoding="utf-8", delete=False) as tmp:
        try:
            json.dump(payload, tmp, ensure_ascii=False, indent=2)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
            # The hard link publishes one whole file and never overwrites a snapshot.
            os.link(tmp.name, target)
        finally:
            os.unlink(tmp.name)
    return target


def collect(root: Path, period: str, timezone: str) -> dict:
    """Reuse a confirmed period, or collect a live snapshot of the current month."""
    _period_check(period)
    zone = ZoneInfo(timezone)
    folder = Path(root) / "data" / "snapshots"
    folder.mkdir(parents=True, exist_ok=True)
    lock = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = load_snapshot(root, period)
        if existing is not None:
            return existing
        started = _now()
        if started.astimezone(zone).strftime("%Y-%m") != period:
            raise ValueError(f"{period} 没有已确认快照，仅能为当月采集实时 Stars。")
        attempts = []
        for attempt in range(ATTEMPTS):
            seen, probes = {}, []
            try:
                result = _attempt(seen, probes)
                snapshot = {
                    "schema_version": 1, "period": period, "timezone": timezone,
                    "source": ENDPOINT, "complete": True, "started_at": started.isoformat(),
                    "captured_at": _now().isoformat(), "threshold_probes": probes, **result,
                }
                _checked_snapshot(snapshot, period)
                _write_once(folder, period, snapshot)
                return snapshot
            except (Incomplete, Unavailable) as exc:
                attempts.append({
                    "attempt": attempt + 1, "error": str(exc), "unique_items_read": len(seen),
                    "threshold_probes": probes, "ended_at": _now().isoformat(),
                })
                if isinstance(exc, Unavailable) or attempt + 1 == ATTEMPTS:
                    break
                time.sleep(2 ** (attempt + 1))
        coverage = min(TARGET, max(a["unique_items_read"] for a in attempts))
        failed = {
            "period": period, "timezone": timezone, "complete": False, "source": ENDPOINT,
            "started_at": started.isoformat(), "captured_at": _now().isoformat(),
            "coverage_count": coverage, "attempts": attempts,
            "note": "覆盖数为单轮已读取且通过逐项检查的唯一仓库数（最多 300），完整排名未确认。",
        }
        diagnostic = _write_once(folder.parent / "diagnostics", period, failed)
        raise RuntimeError(f"未能确认完整快照，实读覆盖 {coverage}/{TARGET}。{attempts[-1]['error']} 诊断记录：{diagnostic}")
    finally:
        os.close(lock)
