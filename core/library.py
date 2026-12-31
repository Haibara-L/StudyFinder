"""Incremental document index, Chinese-friendly search and local persistence."""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import unicodedata
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

TEXT_TYPES = {".md", ".txt", ".py", ".cpp", ".h"}
EXCLUDED = {".git", ".obsidian", ".vscode", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}
MAX_TEXT_BYTES = 10 * 1024 * 1024


def normalize(text):
    return unicodedata.normalize("NFKC", text).casefold()


def terms(text):
    return list(dict.fromkeys(re.findall(r"\w+", normalize(text))))


def grams(text):
    """Single characters support single-character queries; pairs reduce candidates."""
    words = terms(text)
    result = set()
    for word in words:
        result.update(word)
        result.update(word[i:i + 2] for i in range(len(word) - 1))
    return result


def query_grams(word):
    return {word} if len(word) == 1 else {word[i:i + 2] for i in range(len(word) - 1)}


def walk_files(root, excluded=()):
    root = Path(root).expanduser().resolve()
    if not root.is_dir():
        raise ValueError("请选择存在的资料目录。")
    blocked = {Path(p).resolve() for p in excluded}
    errors = []
    files = []
    for folder, dirs, names in os.walk(root, onerror=lambda e: errors.append(str(e)), followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED and not d.startswith(".")
                         and not (Path(folder) / d).is_symlink()
                         and (Path(folder) / d).resolve() not in blocked)
        for name in sorted(names):
            path = Path(folder) / name
            if not name.startswith(".") and not path.is_symlink() and path.resolve() not in blocked:
                files.append(path)
    return root, files, errors


def read_text(path):
    raw = Path(path).read_bytes()
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("无法按 UTF-8 或 GB18030 解码")


def sections(path):
    if path.suffix.lower() == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise ValueError("PDF 扩展未安装，请安装 requirements-pdf.txt") from exc
        reader = PdfReader(path)
        if reader.is_encrypted:
            raise ValueError("PDF 已加密")
        extracted = [(i + 1, page.extract_text() or "") for i, page in enumerate(reader.pages)]
        if not any(text.strip() for _, text in extracted):
            raise ValueError("PDF 未提取到文本，可能需要 OCR")
    else:
        extracted = [(0, read_text(path))]
    for page, text in extracted:
        title = path.stem
        buffer = []
        start = 1
        chars = 0
        fenced = False
        for number, line in enumerate(text.splitlines(), 1):
            heading = re.match(r"^#{1,6}\s+(.+?)\s*#*\s*$", line) if not fenced else None
            if buffer and (heading or chars + len(line) > 1800):
                yield title, start, page, "\n".join(buffer)
                buffer, chars = [], 0
            if heading:
                title = heading.group(1)
            if not buffer:
                start = number
            buffer.append(line)
            chars += len(line) + 1
            if re.match(r"^\s*(```|~~~)", line):
                fenced = not fenced
        if buffer and any(line.strip() for line in buffer):
            yield title, start, page, "\n".join(buffer)


class Library:
    def __init__(self, database):
        self.path = Path(database).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS docs(
                    id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL,
                    stamp INTEGER NOT NULL, size INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS chunks(
                    id INTEGER PRIMARY KEY, doc INTEGER REFERENCES docs(id) ON DELETE CASCADE,
                    title TEXT, line INTEGER, page INTEGER, text TEXT);
                CREATE TABLE IF NOT EXISTS postings(
                    term TEXT, chunk INTEGER REFERENCES chunks(id) ON DELETE CASCADE,
                    PRIMARY KEY(term, chunk));
                CREATE TABLE IF NOT EXISTS bookmarks(
                    id INTEGER PRIMARY KEY, path TEXT, title TEXT, line INTEGER, page INTEGER,
                    text TEXT, UNIQUE(path,line,page));
                CREATE TABLE IF NOT EXISTS tasks(
                    id INTEGER PRIMARY KEY, title TEXT NOT NULL, due TEXT NOT NULL,
                    minutes INTEGER NOT NULL, priority INTEGER NOT NULL DEFAULT 2,
                    done INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT '');
                -- Cascading deletes look rows up by these columns; without an index each one scans the table.
                CREATE INDEX IF NOT EXISTS chunks_doc ON chunks(doc);
                CREATE INDEX IF NOT EXISTS postings_chunk ON postings(chunk);
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def stats(self):
        with self.connect() as db:
            result = {table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                      for table in ("docs", "chunks", "bookmarks", "tasks")}
            row = db.execute("SELECT value FROM meta WHERE key='root'").fetchone()
            result["root"] = row[0] if row else ""
            result["pending"] = db.execute("SELECT COUNT(*) FROM tasks WHERE done=0").fetchone()[0]
            return result

    def index(self, root, extensions=TEXT_TYPES):
        root, files, walk_errors = walk_files(root, [self.path.parent])
        extensions = set(extensions)
        report = {"updated": 0, "unchanged": 0, "removed": 0, "errors": list(walk_errors)}
        existing_paths = {str(p.resolve()) for p in files if p.suffix.lower() in extensions}
        with self.connect() as db:
            previous = db.execute("SELECT value FROM meta WHERE key='root'").fetchone()
            if previous and previous[0] != str(root):
                db.execute("DELETE FROM docs")
            for path in files:
                if path.suffix.lower() not in extensions:
                    continue
                key = str(path.resolve())
                try:
                    before = path.stat()
                    old = db.execute("SELECT * FROM docs WHERE path=?", (key,)).fetchone()
                    if old and old["stamp"] == before.st_mtime_ns and old["size"] == before.st_size:
                        report["unchanged"] += 1
                        continue
                    if before.st_size > MAX_TEXT_BYTES:
                        raise ValueError("文件超过 10 MiB 的单文件索引上限")
                    chunks = list(sections(path))
                    after = path.stat()
                    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                        raise ValueError("读取期间文件发生变化，请再次更新")
                    db.execute("SAVEPOINT document_update")
                    db.execute("DELETE FROM docs WHERE path=?", (key,))
                    doc_id = db.execute("INSERT INTO docs(path,stamp,size) VALUES(?,?,?)",
                                        (key, after.st_mtime_ns, after.st_size)).lastrowid
                    for title, line, page, text in chunks:
                        cid = db.execute("INSERT INTO chunks(doc,title,line,page,text) VALUES(?,?,?,?,?)",
                                         (doc_id, title, line, page, text)).lastrowid
                        db.executemany("INSERT INTO postings VALUES(?,?)",
                                       ((g, cid) for g in grams(title + "\n" + text)))
                    db.execute("RELEASE document_update")
                    report["updated"] += 1
                except Exception as exc:
                    # PDF parsers may raise provider-specific exceptions. Retain old content.
                    if db.in_transaction:
                        try:
                            db.execute("ROLLBACK TO document_update")
                            db.execute("RELEASE document_update")
                        except sqlite3.OperationalError:
                            pass
                    report["errors"].append(f"{path.name}：{exc}")
            # Traversal failures might hide existing files; defer removal in that situation.
            # A file that merely fails to parse is still in existing_paths, so it must not block removal.
            if not walk_errors:
                for row in db.execute("SELECT id,path FROM docs").fetchall():
                    if row["path"] not in existing_paths:
                        db.execute("DELETE FROM docs WHERE id=?", (row["id"],))
                        report["removed"] += 1
            db.execute("INSERT OR REPLACE INTO meta VALUES('root',?)", (str(root),))
        return report

    def search(self, query, mode="all", suffix="", limit=30):
        words = terms(query)
        if not words:
            return []
        if len(words) > 12 or any(len(w) > 80 for w in words):
            raise ValueError("请使用至多 12 个关键词，每个词不超过 80 个字符。")
        with self.connect() as db:
            candidates = []
            for word in words:
                gs = sorted(query_grams(word))
                sql = "SELECT chunk FROM postings WHERE term IN (" + ",".join("?" * len(gs)) + ") GROUP BY chunk HAVING COUNT(*)=?"
                candidates.append({r[0] for r in db.execute(sql, [*gs, len(gs)])})
            ids = set.intersection(*candidates) if mode == "all" else set.union(*candidates)
            results = []
            for cid in ids:
                row = dict(db.execute("SELECT chunks.*,docs.path FROM chunks JOIN docs ON docs.id=chunks.doc WHERE chunks.id=?", (cid,)).fetchone())
                if suffix and Path(row["path"]).suffix.lower() != suffix:
                    continue
                title, text = normalize(row["title"]), normalize(row["text"])
                hits = [w for w in words if w in title or w in text]
                if (mode == "all" and len(hits) != len(words)) or not hits:
                    continue
                row["score"] = sum(5 * int(w in title) + min(text.count(w), 8) for w in hits)
                row["matched"] = hits
                results.append(row)
            return sorted(results, key=lambda r: (-r["score"], r["path"], r["page"], r["line"]))[:limit]

    def bookmarks(self):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM bookmarks ORDER BY id DESC")]

    def save_bookmark(self, row):
        with self.connect() as db:
            db.execute("""INSERT INTO bookmarks(path,title,line,page,text) VALUES(?,?,?,?,?)
                ON CONFLICT(path,line,page) DO UPDATE SET title=excluded.title,text=excluded.text""",
                       tuple(row[k] for k in ("path", "title", "line", "page", "text")))

    def remove_bookmark(self, bookmark):
        with self.connect() as db:
            db.execute("DELETE FROM bookmarks WHERE id=?", (bookmark,))


def duplicate_groups(root, excluded=()):
    root, files, errors = walk_files(root, excluded)
    sizes = defaultdict(list)
    for path in files:
        try:
            sizes[path.stat().st_size].append(path)
        except OSError as exc:
            errors.append(f"{path.name}：{exc}")
    results = []
    for size, paths in sizes.items():
        if len(paths) < 2:
            continue
        digests = defaultdict(list)
        for path in paths:
            try:
                before = path.stat()
                digest = hashlib.sha256()
                with path.open("rb") as handle:
                    for block in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(block)
                after = path.stat()
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or after.st_size != size:
                    raise ValueError("文件正在变化，请重新扫描")
                digests[digest.hexdigest()].append(str(path.relative_to(root)))
            except (OSError, ValueError) as exc:
                errors.append(f"{path.name}：{exc}")
        for digest, matches in digests.items():
            if len(matches) > 1:
                results.append({"sha256": digest, "size": size, "paths": sorted(matches),
                                "redundant_bytes": size * (len(matches) - 1)})
    return sorted(results, key=lambda r: -r["redundant_bytes"]), errors
