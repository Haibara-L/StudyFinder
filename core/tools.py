"""Markdown diagnostics, CSV cleaning, and deterministic task scheduling."""
from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

from core.library import read_text, walk_files

CHINA = timezone(timedelta(hours=8))


def today():
    return datetime.now(CHINA).date()


def clean_csv(raw, encoding="utf-8-sig", delimiter=",", trim=True,
              missing="keep", fill="", dedup=True, subset=None):
    if len(raw) > 20 * 1024 * 1024:
        raise ValueError("CSV 超过 20 MiB 上限。")
    try:
        rows = list(csv.reader(io.StringIO(raw.decode(encoding)), delimiter=delimiter, strict=True))
    except (UnicodeError, csv.Error) as exc:
        raise ValueError(f"CSV 读取失败，请检查编码和分隔符。{exc}") from exc
    if not rows:
        raise ValueError("CSV 是空文件。")
    headers, records = rows[0], rows[1:]
    if trim:
        headers = [h.strip() for h in headers]
        records = [[cell.strip() for cell in row] for row in records]
    if not headers or any(not h for h in headers) or len(set(headers)) != len(headers):
        raise ValueError("列名应非空且唯一，请检查首行或分隔符。")
    for line, row in enumerate(records, 2):
        if len(row) != len(headers):
            raise ValueError(f"第 {line} 行有 {len(row)} 个字段，表头有 {len(headers)} 个。")
    columns = list(range(len(headers))) if not subset else [headers.index(h) for h in subset]
    before = len(records)
    blanks_before = sum(cell == "" for row in records for cell in row)
    kept, dropped_missing, dropped_duplicate, seen = [], 0, 0, set()
    for row in records:
        if (missing == "all" and all(cell == "" for cell in row)) or (missing == "any" and any(cell == "" for cell in row)):
            dropped_missing += 1
            continue
        if missing == "fill":
            row = [fill if cell == "" else cell for cell in row]
        key = tuple(row[i] for i in columns)
        if dedup and key in seen:
            dropped_duplicate += 1
            continue
        seen.add(key)
        kept.append(row)
    report = {"输入行数": before, "输出行数": len(kept), "删除缺失行": dropped_missing,
              "删除重复行": dropped_duplicate, "原空单元格": blanks_before}
    return headers, kept, report


def csv_bytes(headers, rows):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(headers)
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8-sig")


def markdown_headings(text):
    fenced = False
    for line in text.splitlines():
        if re.match(r"^\s*(```|~~~)", line):
            fenced = not fenced
            continue
        if fenced:
            continue
        m = re.match(r"^#{1,6}\s+(.+?)\s*#*\s*$", line)
        if m:
            yield re.sub(r"<[^>]*>", "", m.group(1))


def heading_anchors(text):
    used, anchors = {}, set()
    for title in markdown_headings(text):
        slug = re.sub(r"[^\w\-\s]", "", title.lower()).replace(" ", "-")
        count = used.get(slug, 0)
        used[slug] = count + 1
        anchors.add(slug if count == 0 else f"{slug}-{count}")
    return anchors


def wiki_heading_exists(text, fragment):
    """Obsidian links quote the heading itself ([[note#A B]]), not a GitHub-style slug."""
    def key(title):
        return re.sub(r"[\W_]+", " ", title.casefold()).strip()
    known = {key(title) for title in markdown_headings(text)}
    # [[note#Parent#Child]] points at the last heading of the path.
    return key(fragment) in known or key(fragment.rsplit("#", 1)[-1]) in known


def check_links(root, excluded=()):
    root, files, errors = walk_files(root, excluded)
    filenames = {}
    for path in files:
        filenames.setdefault(path.name.casefold(), []).append(path)
    issues, checked = [], 0
    for path in files:
        if path.suffix.lower() != ".md":
            continue
        try:
            text = read_text(path)
            lines = text.splitlines()
            definitions, visible = {}, []
            fenced = False
            for number, line in enumerate(lines, 1):
                if re.match(r"^\s*(```|~~~)", line):
                    fenced = not fenced
                    continue
                if fenced:
                    continue
                definition = re.match(r"^\s*\[([^\]^]+)\]:\s*(<[^>]+>|\S+)", line)
                if definition:
                    definitions[definition.group(1).strip().casefold()] = definition.group(2).strip("<>")
                else:
                    visible.append((number, re.sub(r"`[^`]*`", "", line)))
            for number, line in visible:
                targets = [(m.group(1).strip(), False) for m in re.finditer(r"!?\[[^\]\n]*\]\((<[^>]+>|(?:[^()\n]|\([^()]*\))*)\)", line)]
                # Inside tables the alias separator is written as \|.
                targets += [(re.split(r"\\?\|", m.group(1), maxsplit=1)[0], True) for m in re.finditer(r"!?\[\[([^\]]+)\]\]", line)]
                for m in re.finditer(r"!?\[([^\]]*)\]\[([^\]]*)\]", line):
                    label = (m.group(2) or m.group(1)).strip().casefold()
                    if label not in definitions:
                        if re.search(r"[A-Za-z0-9_\]\\]$", line[:m.start()]):
                            continue  # Array access such as dp[i][j] or escaped C\[i][j], not a reference link.
                        issues.append({"文件": str(path.relative_to(root)), "行": number, "链接": m.group(0), "问题": "引用标签未定义"})
                    else:
                        targets.append((definitions[label], False))
                for target, wiki in targets:
                    if target.startswith("<"):
                        target = target[1:target.find(">")]
                    else:
                        target = re.split(r'\s+["\']', target, maxsplit=1)[0]
                    try:
                        parts = urlsplit(target)
                    except ValueError:
                        issues.append({"文件": str(path.relative_to(root)), "行": number, "链接": target, "问题": "链接地址格式无法解析"})
                        continue
                    if parts.scheme or target.startswith("//"):
                        continue
                    checked += 1
                    dest, fragment = unquote(parts.path), unquote(parts.fragment)
                    candidate = path.parent / dest if dest else path
                    if wiki and dest:
                        # Append .md instead of testing the suffix: note names may contain dots (第1.2节).
                        candidates = [base / name for name in (dest, dest + ".md") for base in (path.parent, root)]
                        candidate = next((p for p in candidates if p.is_file()), candidate)
                        if not candidate.is_file():
                            matches = filenames.get((dest + ".md").casefold()) or filenames.get(dest.casefold(), [])
                            if len(matches) == 1:
                                candidate = matches[0]
                            elif len(matches) > 1:
                                issues.append({"文件": str(path.relative_to(root)), "行": number, "链接": target, "问题": "Wiki 链接存在多个同名候选"})
                                continue
                    candidate = candidate.resolve()
                    issue = ""
                    if not candidate.is_relative_to(root):
                        issue = "目标位于检查目录之外，未核验"
                    elif not candidate.exists():
                        issue = "本地目标不存在"
                    elif fragment and candidate.suffix.lower() == ".md":
                        if wiki and fragment.startswith("^"):
                            continue  # Block references are outside the documented scope.
                        content = read_text(candidate)
                        if (fragment.casefold() not in heading_anchors(content)
                                and not (wiki and wiki_heading_exists(content, fragment))):
                            issue = "Markdown 标题锚点不存在"
                    if issue:
                        issues.append({"文件": str(path.relative_to(root)), "行": number, "链接": target, "问题": issue})
        except (OSError, ValueError) as exc:
            errors.append(f"{path.name}：{exc}")
    return {"checked": checked, "issues": issues, "errors": errors}


def task_fields(title, due, minutes, priority, source):
    title = title.strip()
    date.fromisoformat(due)
    if not title or len(title) > 200:
        raise ValueError("任务标题应为 1–200 个字符。")
    if not 1 <= int(minutes) <= 10080 or int(priority) not in (1, 2, 3):
        raise ValueError("预计用时应为 1–10080 分钟，优先级为 1–3。")
    return title, due, int(minutes), int(priority), source


def add_task(library, title, due, minutes, priority=2, source=""):
    fields = task_fields(title, due, minutes, priority, source)
    with library.connect() as db:
        db.execute("INSERT INTO tasks(title,due,minutes,priority,source) VALUES(?,?,?,?,?)", fields)


def edit_task(library, task_id, title, due, minutes, priority=2, source=""):
    fields = task_fields(title, due, minutes, priority, source)
    with library.connect() as db:
        result = db.execute("UPDATE tasks SET title=?,due=?,minutes=?,priority=?,source=? WHERE id=?",
                            (*fields, task_id))
        if not result.rowcount:
            raise ValueError("任务不存在，可能已被移除。")


def tasks(library):
    with library.connect() as db:
        return [dict(r) for r in db.execute("SELECT * FROM tasks ORDER BY done,due,priority DESC,id")]


def update_task(library, task_id, done=None, delete=False):
    with library.connect() as db:
        if delete:
            db.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        elif done is not None:
            db.execute("UPDATE tasks SET done=? WHERE id=?", (int(done), task_id))


def plan_tasks(items, start, daily_minutes=120, days=14):
    start = date.fromisoformat(start)
    if not 1 <= daily_minutes <= 1440 or not 1 <= days <= 365:
        raise ValueError("每日预算为 1–1440 分钟，计划周期为 1–365 天。")
    pending = sorted((dict(t) for t in items if not t["done"]),
                     key=lambda t: (t["due"], -t["priority"], t["id"]))
    allocations, unfinished = [], []
    day, used = 0, 0
    for task in pending:
        remaining = task["minutes"]
        while remaining and day < days:
            take = min(remaining, daily_minutes - used)
            when = start + timedelta(days=day)
            allocations.append({"日期": when.isoformat(), "任务": task["title"], "分钟": take,
                                "超出截止日": when > date.fromisoformat(task["due"]), "任务编号": task["id"]})
            remaining -= take
            used += take
            if used == daily_minutes:
                day, used = day + 1, 0
        if remaining:
            unfinished.append({"任务": task["title"], "剩余分钟": remaining})
    return allocations, unfinished


def bookmarks_markdown(rows):
    parts = ["# 收藏的学习资料", ""]
    for row in rows:
        position = f"第 {row['page']} 页" if row["page"] else f"第 {row['line']} 行"
        parts += [f"## {row['title']}", "", f"来源：{row['path']}（{position}）", "",
                  row["text"], "", "---", ""]
    return "\n".join(parts)
