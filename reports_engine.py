"""Generate the monthly and quarterly Chinese reports from confirmed snapshots."""

import csv
import html
import io
import os
import re
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

from collector import load_snapshot


RANK, NAME, LINK, PURPOSE = "总排名", "项目全名", "项目链接", "一句话用途"
START, END, CHANGE, DAILY, RATE = "期初 Stars", "期末 Stars", "周期净增", "日均净增", "增长率"
GRADE, MOVE, SIZE, ID = "增长等级", "较上期名次变化", "规模档", "仓库 ID"
COLUMNS = [RANK, NAME, LINK, PURPOSE, START, END, CHANGE, DAILY, RATE, GRADE, MOVE]
MISSING = "缺期初快照"
NO_VALUE = "—"


def instant(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.utcoffset() is None:
        raise ValueError(f"快照时间缺少时区 {value}")
    return dt.astimezone(timezone.utc)


def month_shift(period, offset):
    year, month = map(int, period.split("-"))
    y, m = divmod(year * 12 + month - 1 + offset, 12)
    return f"{y:04d}-{m + 1:02d}"


def local_time(snapshot, key, zone):
    return instant(snapshot[key]).astimezone(zone)


def snapshot_range(snapshot, zone):
    first = local_time(snapshot, "started_at", zone)
    last = local_time(snapshot, "captured_at", zone)
    return f"{first:%Y-%m-%d %H:%M:%S %Z} 至 {last:%Y-%m-%d %H:%M:%S %Z}"


def observed_days(start, end):
    diff = instant(end["observed_at"]) - instant(start["observed_at"])
    if diff.total_seconds() <= 0:
        raise ValueError(f"仓库 {end['id']} 的期末观测时间须晚于期初")
    return Fraction(diff.days * 86_400_000_000 + diff.seconds * 1_000_000 + diff.microseconds,
                    86_400_000_000)


def decimal2(value):
    with localcontext() as ctx:
        ctx.prec = 50
        return f"{Decimal(value.numerator) / Decimal(value.denominator):.2f}"


def checked_repos(snapshot):
    entries = snapshot["repositories"]
    if not snapshot["complete"] or len(entries) != 300:
        raise ValueError(f"{snapshot['period']} 仅接受完整前 300 快照，实际 {len(entries)} 项")
    if len({r["id"] for r in entries}) != len(entries):
        raise ValueError("快照存在重复仓库 ID")
    if entries != sorted(entries, key=lambda r: (-r["stargazers_count"], r["id"])):
        raise ValueError("快照星数或同星 ID 排序有误")
    return entries


def indexed(snapshot):
    return {r["id"]: r for r in checked_repos(snapshot)} if snapshot else {}


def tied_ranks(values):
    result = {}
    ordered = sorted(values, key=values.get, reverse=True)
    i = 0
    while i < len(ordered):
        end = i + 1
        while end < len(ordered) and values[ordered[i]] == values[ordered[end]]:
            end += 1
        rank = Fraction(i + 1 + end, 2)
        result.update((key, rank) for key in ordered[i:end])
        i = end
    return result


def grade_rows(daily, rate):
    day_rank, rate_rank = tied_ranks(daily), tied_ranks(rate)
    ordered = sorted(rate, key=lambda k: (day_rank[k] * 3 + rate_rank[k] * 2, -daily[k], k))
    grades = {}
    base, extra = divmod(len(ordered), 5)
    start = 0
    for index, grade in enumerate("ABCDE"):
        stop = start + base + (index < extra)
        grades.update((repo_id, grade) for repo_id in ordered[start:stop])
        start = stop
    return grades


def read_previous(folder, as_of):
    """Read the most recent actually published report of this type, even across gaps."""
    for path in sorted(folder.glob("????-??-??.csv"), reverse=True):
        if path.stem >= as_of or not path.with_suffix(".md").is_file():
            continue
        with path.open(encoding="utf-8-sig", newline="") as f:
            records = list(csv.DictReader(f))
        if len(records) != 100 or len({r[ID] for r in records}) != 100:
            raise ValueError(f"上期报告不完整 {path}")
        return path.stem, {int(r[ID]): r for r in records}
    return None, {}


def rates(start_entries, entries):
    daily, growth = {}, {}
    for repo in entries:
        key = repo["id"]
        if key in start_entries:
            start = start_entries[key]
            change = repo["stargazers_count"] - start["stargazers_count"]
            daily[key] = change / observed_days(start, repo)
            if start["stargazers_count"]:
                growth[key] = Fraction(change * 100, start["stargazers_count"])
    return daily, growth


def md_value(value):
    return html.escape(str(value), quote=False).replace("\\", "&#92;").replace("|", "&#124;")


def md_link(name, url):
    return f"[{md_value(name)}]({url})"


def make_table(headers, rows):
    def line(fields):
        return "| " + " | ".join(fields) + " |"
    return [line(headers), line(["---"] * len(headers)), *(line(row) for row in rows)]


def md_cells(row, columns):
    return [md_link(row[NAME], row[LINK]) if key == NAME else md_value(row[key])
            for key in columns if key != LINK]


def validate_pair(md, csv_bytes, expected, columns):
    if not csv_bytes.startswith(b"\xef\xbb\xbf"):
        raise ValueError("CSV 缺少 UTF-8 BOM")
    reader = csv.DictReader(io.StringIO(csv_bytes.decode("utf-8-sig"), newline=""))
    records = list(reader)
    if reader.fieldnames != columns or records != expected or len(records) != 100:
        raise ValueError("CSV 列、行数或数值与计算结果不同")
    if len({r[ID] for r in records}) != 100:
        raise ValueError("榜单 ID 重复")
    if ([int(r[RANK]) for r in records] != list(range(1, 101)) or
            records != sorted(records, key=lambda r: (-int(r[END]), int(r[ID])))):
        raise ValueError("榜单名次或同星排序有误")

    table = md.split("\n## 百强完整榜单\n\n", 1)[1].split("\n\n", 1)[0].splitlines()
    table_columns = [k for k in columns if k != LINK]
    if len(table) != 102 or table[0][1:-1].strip().split(" | ") != table_columns:
        raise ValueError("Markdown 主表列或行数不符")
    for text, record in zip(table[2:], records):
        cells = text[1:-1].strip().split(" | ")
        if len(cells) != len(table_columns):
            raise ValueError("Markdown 行的列数不符")
        decoded = dict(zip(table_columns, map(html.unescape, cells)))
        match = re.fullmatch(r"\[(.+)\]\((https://github\.com/[^ )]+)\)", decoded[NAME])
        if not match:
            raise ValueError("Markdown 项目链接格式有误")
        decoded[NAME], decoded[LINK] = match.groups()
        if decoded != record:
            raise ValueError(f"Markdown 和 CSV 不一致，第 {record[RANK]} 名")


def write_pair(folder, as_of, lines, rows, include_size):
    columns = COLUMNS + ([SIZE] if include_size else []) + [ID]
    lines += ["## 百强完整榜单", "", *make_table([k for k in columns if k != LINK],
                                                [md_cells(r, columns) for r in rows]), ""]
    md = "\n".join(lines)
    csv_stream = io.StringIO(newline="")
    writer = csv.DictWriter(csv_stream, columns)
    writer.writeheader()
    writer.writerows(rows)
    csv_bytes = csv_stream.getvalue().encode("utf-8-sig")
    validate_pair(md, csv_bytes, rows, columns)
    folder.mkdir(parents=True, exist_ok=True)
    paths = [folder / f"{as_of}.md", folder / f"{as_of}.csv"]
    for path, data in zip(paths, [md.encode(), csv_bytes]):
        if path.is_file() and path.read_bytes() == data:
            continue
        with NamedTemporaryFile(dir=folder, delete=False) as tmp:
            try:
                tmp.write(data)
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp.close()
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
    validate_pair(paths[0].read_text(encoding="utf-8"), paths[1].read_bytes(), rows, columns)
    return paths


def quarterly_breakdown(snaps, entries, daily):
    lines = ["## 季度内三个月的增长", ""]
    missing = [period for period, snap in snaps.items() if snap is None]
    if missing:
        return lines + [f"缺少 {'、'.join(missing)} 快照，三个月的日均净增尚无法列齐。", ""]
    months = list(snaps)
    maps = [indexed(snap) for snap in snaps.values()]
    examples = {}
    for repo in entries:
        key = repo["id"]
        if not all(key in m for m in maps):
            continue
        observations = [m[key] for m in maps]
        changes, speeds = [], []
        for begin, end in zip(observations, observations[1:]):
            delta = end["stargazers_count"] - begin["stargazers_count"]
            changes.append(delta)
            speeds.append(delta / observed_days(begin, end))
        positives = sum(max(c, 0) for c in changes)
        share = Fraction(max(changes), positives) if positives else Fraction(0)
        peak = months[changes.index(max(changes))]
        examples[key] = (speeds, changes, share, peak)
    if not examples:
        return lines + ["本期百强没有在四个端点均取得星数的项目。", ""]
    fastest = sorted(examples, key=lambda k: (-daily[k], k))
    selected = fastest[:3]
    steady = [k for k in fastest if min(examples[k][1]) > 0]
    concentrated = [k for k in fastest if max(examples[k][1]) > 0]
    for candidates, key_fn in [(steady, lambda k: (examples[k][2], -daily[k], k)),
                               (concentrated, lambda k: (-examples[k][2], -daily[k], k))]:
        available = set(candidates) - set(selected)
        if available:
            selected.append(min(available, key=key_fn))
    names = {r["id"]: r for r in entries}
    detail = []
    for key in selected:
        speeds, changes, share, peak = examples[key]
        flags = []
        if min(changes) > 0:
            flags.append("三个月均净增")
        if share >= Fraction(2, 3):
            flags.append(f"正净增主要集中在 {peak}（{decimal2(share * 100)}%）")
        if not flags:
            flags.append("三个月均无正净增" if max(changes) <= 0 else "各月有升有降或持平")
        repo = names[key]
        detail.append([md_link(repo["full_name"], repo["html_url"]), *map(decimal2, speeds),
                       "，".join(flags)])
    return lines + [f"百强中 {len(examples)} 项具备四次观测。先列季度日均净增最快的三项，再从其余项目选取三月均涨且增量分布最均匀、正净增最集中的代表。各列单位为 Stars/日，集中度按该月正净增占三个正净增之和计算。", "",
                    *make_table(["项目", *months[:3], "观测特征"], detail), ""]


def render(root, end, kind, descriptions, get, initial_quarter=False):
    zone = ZoneInfo(end["timezone"])
    period = end["period"]
    as_of = local_time(end, "captured_at", zone).date().isoformat()
    quarter = kind == "quarterly"
    if initial_quarter:
        quarter_offset = (int(period[5:]) - 1) % 3
        start_period = month_shift(period, -quarter_offset)
    else:
        start_period = month_shift(period, -3 if quarter else -1)
    desired = get(start_period)
    start = desired if start_period != period else None
    if quarter and not start:
        # Show only genuinely measured intervals when collection began during a quarter.
        for n in (1, 2):
            p = month_shift(start_period, n)
            if p < period and get(p):
                start = get(p)
                break
    start_repos = indexed(start)
    current = checked_repos(end)[:100]
    daily, growth = rates(start_repos, current)
    complete_period = bool(start and start["period"] == start_period and not initial_quarter
                           and local_time(start, "captured_at", zone).day == 1
                           and local_time(end, "captured_at", zone).day == 1)
    grades = grade_rows({k: daily[k] for k in growth}, growth) if complete_period else {}
    report_path = root / "reports" / kind
    prev_date, previous = read_previous(report_path, as_of)
    include_size = not previous and not daily
    label = "季报" if quarter else "月报"
    period_name = f"{start_period[:4]} 年第 {(int(start_period[5:]) - 1) // 3 + 1} 季度" if quarter else start_period
    title = f"{period_name}{label}" if start else f"{as_of} 建档{label}" if not previous else f"{as_of} {label}"
    rows, new, old = [], [], []
    current_ids = {r["id"] for r in current}
    for position, repo in enumerate(current, 1):
        rid = repo["id"]
        name = repo["full_name"] + ("（已归档）" if repo["archived"] else "")
        purpose = " ".join(descriptions[str(rid)].split())
        if not purpose or not re.search(r"[\u3400-\u9fff]", purpose):
            raise ValueError(f"缺少仓库 {rid} 的中文用途")
        move = "无上期报告"
        if previous:
            if rid in previous:
                delta = int(previous[rid][RANK]) - position
                move = f"{delta:+d}" if delta else "0"
            else:
                new.append(md_link(name, repo["html_url"]))
                move = "新进"
        first = start_repos.get(rid)
        row = {RANK: str(position), NAME: name, LINK: repo["html_url"], PURPOSE: purpose,
               START: str(first["stargazers_count"]) if first else MISSING,
               END: str(repo["stargazers_count"]),
               CHANGE: str(repo["stargazers_count"] - first["stargazers_count"]) if first else NO_VALUE,
               DAILY: decimal2(daily[rid]) if rid in daily else NO_VALUE,
               RATE: decimal2(growth[rid]) + "%" if rid in growth else "不适用" if first else NO_VALUE,
               GRADE: grades.get(rid, "待评"), MOVE: move, ID: str(rid)}
        if include_size:
            row[SIZE] = "ABCDE"[(position - 1) // 20]
        rows.append(row)
    for rid, r in previous.items():
        if rid not in current_ids:
            old.append(md_link(r[NAME], r[LINK]))
    if prev_date:
        movement = f"与 {prev_date} 的{label}相比，新进 {len(new)} 项，退出 {len(old)} 项。"
    else:
        movement = f"这是首份{label}，新进、退出和名次变动均待下份同类报告比较。"
    rows_by_id = {int(r[ID]): r for r in rows}
    leaders = sorted(daily, key=lambda k: (-daily[k], k))[:5]
    if leaders:
        leader = rows_by_id[leaders[0]]
        highlight = f"日均净增最高的是 {md_link(leader[NAME], leader[LINK])}，为 {leader[DAILY]} Stars/日。"
    else:
        highlight = "缺少可配对的期初星数，最快增长项目待后续快照确认。"
    summary = f"共列 100 个项目，入榜门槛为 {int(rows[-1][END]):,} Stars。{highlight}本期增长参评 {len(grades)} 项，待评 {100 - len(grades)} 项。{movement}"
    lines = [f"# GitHub 高星项目 Top 100 · {title}", "", "## 一分钟摘要", "", summary, ""]
    if leaders:
        detail = []
        for rid in leaders:
            r = rows_by_id[rid]
            detail.append([md_link(r[NAME], r[LINK]), md_value(r[PURPOSE]), r[DAILY], r[RATE]])
        lines += ["### 实际观察区间内日均净增最快的项目", "",
                  *make_table(["项目", "用途", "日均净增", "增长率"], detail), ""]
    if previous:
        lines += ["### 百强进出", "",
                  "新进百强：" + ("、".join(new) or "无") + "。",
                  "", "退出百强：" + ("、".join(old) or "无") + "。", ""]
    lines += ["## 数据与观察时间", "",
              f"时区为 `{end['timezone']}`。期末快照实际采集于 {snapshot_range(end, zone)}。", ""]
    if end.get("pages"):
        source = end["pages"][0]["url"]
        lines += [f"本次查询下限为 {end['minimum_stars']:,} Stars，匹配 {end['matched_count']} 项，"
                  f"逐项校验 {end['checked_count']} 个唯一仓库后保存前 300。"
                  f" [本次 GitHub API 查询](<{source}>)", ""]
    if start:
        lines += [f"期初快照实际采集于 {snapshot_range(start, zone)}。各项目按两次 API 观测时间的实际秒数除以 86,400 换算天数。", ""]
        if not complete_period:
            lines += ["本次观察只覆盖部分周期，表中展示实测区间净增和日均，增长等级待评。", ""]
    else:
        lines += [f"缺期初快照。本次仅有 {as_of} 的单次观测，无法计算周期净增、日均净增或增长率。", ""]
    lines += ["星数取自 GitHub 官方仓库搜索 API 的 `stargazers_count`。每份确认快照含 300 个公开非 Fork 仓库，保留已归档项目。总榜按累计星数降序、同星仓库 ID 升序。"
              "仓库改名按 ID 衔接。 [GitHub 仓库搜索 API](https://docs.github.com/en/rest/search/search#search-repositories)", "",
              "周期净增为期末减期初，日均净增为周期净增除以实际天数，增长率为周期净增除以期初 Stars。"
              "增长评级按日均净增名次的 60% 和增长率名次的 40% 加权，同值取平均名次，综合同分依次按日均净增降序、ID 升序。"
              "参评项目均分 A 至 E 档，余数从 A 档起依次分配。名次变化为上期名次减本期名次，正值代表上升。", ""]
    if include_size:
        lines += ["首期规模档按期末累计星数排名，每 20 项一档；A 档对应第 1–20 名。增长等级均待评。", ""]
    if quarter and not initial_quarter:
        snaps = {month_shift(start_period, n): get(month_shift(start_period, n)) for n in range(4)}
        lines += quarterly_breakdown(snaps, current, daily)
    return write_pair(report_path, as_of, lines, rows, include_size)


def generate(root: Path, end: dict, mode: str, descriptions: dict) -> list[Path]:
    """Report the supplied confirmed snapshot; months without a quarterly report return []."""
    if mode not in {"both", "monthly", "quarterly"}:
        raise ValueError(f"未知报告模式 {mode}")
    root = Path(root)
    checked_repos(end)
    cache = {end["period"]: end}

    def get(period):
        if period not in cache:
            cache[period] = load_snapshot(root, period)
        return cache[period]

    result = []
    if mode in {"both", "monthly"}:
        result.extend(render(root, end, "monthly", descriptions, get))
    if mode in {"both", "quarterly"}:
        as_of = local_time(end, "captured_at", ZoneInfo(end["timezone"])).date().isoformat()
        boundary = int(end["period"][5:]) in {1, 4, 7, 10}
        first_quarter = mode == "quarterly" and not read_previous(root / "reports/quarterly", as_of)[1]
        if boundary or first_quarter:
            result.extend(render(root, end, "quarterly", descriptions, get, not boundary))
    return result
