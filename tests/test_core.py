import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.library import Library, duplicate_groups
from core.tools import (add_task, check_links, clean_csv, csv_bytes, plan_tasks,
                        tasks, update_task)


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.docs = self.root / "notes"
        self.docs.mkdir()
        self.lib = Library(self.root / "data" / "test.sqlite")

    def note(self, filename, text):
        path = self.docs / filename
        path.write_text(text, encoding="utf-8")
        return path

    def test_chinese_search_all_any_and_ranking(self):
        self.note("a.md", "# 图算法\nDijkstra 使用优先队列。\n")
        self.note("b.md", "# 优先队列\n最小堆。\n")
        self.lib.index(self.docs)
        self.assertEqual(len(self.lib.search("Dijkstra 优先队列")), 1)
        self.assertEqual(len(self.lib.search("不存在 优先队列", "any")), 2)
        self.assertEqual(self.lib.search("优先队列")[0]["title"], "优先队列")
        self.assertEqual(self.lib.search("！！！"), [])

    def test_exact_match_after_gram_filter(self):
        self.note("a.txt", "ab bc cd")
        self.lib.index(self.docs)
        self.assertEqual(self.lib.search("abcd"), [])

    def test_update_delete_and_scope(self):
        path = self.note("a.md", "# 排序\n归并排序")
        self.lib.index(self.docs)
        self.assertEqual(self.lib.index(self.docs)["unchanged"], 1)
        path.write_text("# 图\n最短路径 Dijkstra", encoding="utf-8")
        self.lib.index(self.docs)
        self.assertEqual(self.lib.search("归并"), [])
        self.assertEqual(len(self.lib.search("Dijkstra")), 1)
        path.unlink()
        self.assertEqual(self.lib.index(self.docs)["removed"], 1)
        self.assertEqual(self.lib.stats()["chunks"], 0)

    def test_snapshot_survives_switch(self):
        self.note("a.md", "# 排序\n归并排序")
        self.lib.index(self.docs)
        hit = self.lib.search("归并")[0]
        self.lib.save_bookmark(hit)
        self.lib.save_bookmark(hit)
        other = self.root / "other"
        other.mkdir()
        self.lib.index(other)
        self.assertEqual(self.lib.stats()["docs"], 0)
        self.assertEqual(len(self.lib.bookmarks()), 1)
        self.assertIn("归并", self.lib.bookmarks()[0]["text"])

    def test_unreadable_update_retains_old(self):
        path = self.note("a.md", "原文")
        self.lib.index(self.docs)
        path.write_bytes(b"\x81")
        self.assertTrue(self.lib.index(self.docs)["errors"])
        self.assertEqual(len(self.lib.search("原文")), 1)

    def test_unreadable_file_does_not_block_removal(self):
        gone = self.note("gone.md", "# 排序\n归并排序")
        kept = self.note("kept.md", "原文")
        self.lib.index(self.docs)
        gone.unlink()
        kept.write_bytes(b"\x81")
        report = self.lib.index(self.docs)
        self.assertEqual(len(report["errors"]), 1)
        self.assertEqual(report["removed"], 1)
        self.assertEqual(self.lib.search("归并"), [])
        self.assertEqual(len(self.lib.search("原文")), 1)

    def test_traversal_failure_still_defers_removal(self):
        path = self.note("a.md", "原文")
        self.lib.index(self.docs)
        path.unlink()
        with patch("core.library.walk_files", return_value=(self.docs.resolve(), [], ["无法读取子目录"])):
            report = self.lib.index(self.docs)
        self.assertEqual((report["removed"], report["errors"]), (0, ["无法读取子目录"]))
        self.assertEqual(len(self.lib.search("原文")), 1)

    def test_cascade_delete_uses_indexes(self):
        with self.lib.connect() as db:
            for table, column in (("chunks", "doc"), ("postings", "chunk")):
                plan = db.execute(f"EXPLAIN QUERY PLAN SELECT rowid FROM {table} WHERE {column}=1").fetchone()
                self.assertIn("SEARCH", plan["detail"], table)

    def test_code_section_titles_and_lines(self):
        self.note("a.md", "# 原标题\n```python\n# code is not heading\n```\n## 新标题\n归并")
        self.lib.index(self.docs)
        hit = self.lib.search("归并")[0]
        self.assertEqual((hit["title"], hit["line"]), ("新标题", 5))

    def test_link_checker_fences_references_wiki_anchors(self):
        self.note("b.md", "# 中文标题\ntext")
        self.note("a.md", '[ok](b.md#中文标题)\n[bad](b.md#不存在)\n[ref][r]\n[r]: b.md\n[[b]]\n[no][unknown]\n```\n[x](missing.png)\n```')
        report = check_links(self.docs)
        self.assertEqual(report["checked"], 4)
        self.assertEqual(len(report["issues"]), 2)

    def test_duplicates_content_not_name(self):
        self.note("a.txt", "same")
        self.note("b.txt", "same")
        self.note("c.txt", "diff")
        groups, errors = duplicate_groups(self.docs)
        self.assertFalse(errors)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["paths"], ["a.txt", "b.txt"])
        self.assertEqual(groups[0]["redundant_bytes"], 4)

    def test_csv_preserves_identifiers_and_input(self):
        raw = b"id,name\n001, A \n001,A\n002,\n,\n"
        header, rows, report = clean_csv(raw, missing="all")
        self.assertEqual(rows, [["001", "A"], ["002", ""]])
        self.assertEqual(report["删除重复行"], 1)
        self.assertEqual(report["删除缺失行"], 1)
        self.assertEqual(clean_csv(csv_bytes(header, rows), dedup=False)[1], rows)

    def test_csv_rejects_ambiguous_shapes(self):
        for raw in (b"", b"a,a\n1,2", b"a,b\n1,2,3"):
            with self.assertRaises(ValueError):
                clean_csv(raw)

    def test_csv_selected_dedup_fill(self):
        _, rows, report = clean_csv(b"id,name\n1,A\n1,B\n2,\n", missing="fill",
                                   fill="unknown", subset=["id"])
        self.assertEqual(rows, [["1", "A"], ["2", "unknown"]])
        self.assertEqual(report["输出行数"], 2)

    def test_plan_capacity_order_overdue_and_overflow(self):
        items = [
            dict(id=2, title="later", due="2030-01-03", minutes=60, priority=3, done=0),
            dict(id=1, title="early", due="2030-01-01", minutes=180, priority=1, done=0),
            dict(id=3, title="done", due="2030-01-01", minutes=500, priority=3, done=1),
        ]
        plan, remaining = plan_tasks(items, "2030-01-01", 120, 2)
        self.assertEqual([p["分钟"] for p in plan], [120, 60, 60])
        self.assertTrue(plan[1]["超出截止日"])
        self.assertFalse(remaining)
        _, remaining = plan_tasks(items, "2030-01-01", 120, 1)
        self.assertEqual(sum(r["剩余分钟"] for r in remaining), 120)

    def test_task_persistence_and_validation(self):
        add_task(self.lib, "复习", "2030-01-01", 45)
        row = tasks(Library(self.lib.path))[0]
        update_task(self.lib, row["id"], done=True)
        self.assertEqual(tasks(self.lib)[0]["done"], 1)
        with self.assertRaises(ValueError):
            add_task(self.lib, "", "2030-01-01", 45)
        with self.assertRaises(ValueError):
            add_task(self.lib, "复习", "bad-date", 45)
        self.assertEqual(len(tasks(self.lib)), 1)


if __name__ == "__main__":
    unittest.main()
