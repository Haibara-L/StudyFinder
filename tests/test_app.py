import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.library import Library
from core.tools import tasks

APP = str(Path(__file__).resolve().parents[1] / "app.py")


def button(app, label):
    return next(b for b in app.button if b.label == label)


def field(app, label):
    return next(t for t in app.text_input if t.label == label)


class AppTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {"STUDYFINDER_DATA": self.temp.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.app = AppTest.from_file(APP).run(timeout=30)
        self.assertFalse(self.app.exception)
        button(self.app, "载入示例资料").click().run(timeout=30)
        self.assertFalse(self.app.exception)
        self.lib = Library(Path(self.temp.name) / "studyfinder.sqlite")

    def search(self, text):
        field(self.app, "搜索资料").set_value(text)
        button(self.app, "搜索").click().run()
        self.assertFalse(self.app.exception)

    def test_document_bookmark_task_edit_complete_workflow(self):
        app = self.app
        self.search("Dijkstra")
        self.assertTrue(any("<mark>" in m.value for m in app.markdown))
        button(app, "收藏").click().run()
        self.assertTrue(any(b.label == "已收藏" and b.disabled for b in app.button))
        button(app, "加入任务").click().run()
        self.assertFalse(app.exception)
        next(n for n in app.number_input if n.label == "剩余用时（分钟）").set_value(45)
        button(app, "保存任务").click().run()
        self.assertFalse(app.exception)
        self.assertEqual(len(self.lib.bookmarks()), 1)
        self.assertEqual(tasks(self.lib)[0]["minutes"], 45)
        app.sidebar.radio[0].set_value("学习计划").run()
        button(app, "编辑").click().run()
        field(app, "任务标题").set_value("复习 Dijkstra")
        next(n for n in app.number_input if n.label == "剩余用时（分钟）").set_value(20)
        button(app, "保存任务").click().run()
        self.assertFalse(app.exception)
        self.assertEqual(tasks(self.lib)[0]["title"], "复习 Dijkstra")
        next(c for c in app.checkbox if c.label == "完成").check().run()
        self.assertEqual(tasks(self.lib)[0]["done"], 1)
        for page in ["资料检查", "CSV 清洗", "收藏夹", "资料库", "资料检索"]:
            app.sidebar.radio[0].set_value(page).run(timeout=30)
            self.assertFalse(app.exception, page)

    def test_recent_search_recall_and_index_invalidation(self):
        app = self.app
        self.search("Dijkstra")
        self.search("归并")
        button(app, "Dijkstra").click().run()
        self.assertEqual(field(app, "搜索资料").value, "Dijkstra")
        self.assertTrue(any("<mark>Dijkstra</mark>" in m.value for m in app.markdown))
        button(app, "更新索引").click().run()
        self.assertFalse(app.exception)
        self.assertFalse(any("result-title" in m.value for m in app.markdown if not m.value.startswith("<style>")))
        fresh = AppTest.from_file(APP).run(timeout=30)
        self.assertTrue(any(b.label == "Dijkstra" for b in fresh.button))

    def test_bookmark_can_be_refreshed_after_source_changes(self):
        app = self.app
        with tempfile.TemporaryDirectory() as notes:
            note = Path(notes) / "a.md"
            note.write_text("# 排序\n归并排序旧内容", encoding="utf-8")
            field(app, "资料目录").set_value(notes)
            button(app, "保存并建立索引").click().run(timeout=30)
            self.search("归并")
            button(app, "收藏").click().run()
            self.assertTrue(button(app, "已收藏").disabled)
            note.write_text("# 排序\n归并排序改写后的新内容", encoding="utf-8")
            button(app, "更新索引").click().run(timeout=30)
            self.search("归并")
            self.assertIn("旧内容", self.lib.bookmarks()[0]["text"])
            button(app, "更新收藏").click().run()
            self.assertFalse(app.exception)
            self.assertTrue(button(app, "已收藏").disabled)
            self.assertEqual(len(self.lib.bookmarks()), 1)
            self.assertIn("新内容", self.lib.bookmarks()[0]["text"])

    def test_checks_csv_and_bookmark_filter(self):
        app = self.app
        app.sidebar.radio[0].set_value("资料检查").run()
        button(app, "开始检查").click().run()
        self.assertFalse(app.exception)
        self.assertIn("missing.png", app.dataframe[0].value.to_string())
        button(app, "扫描重复文件").click().run()
        self.assertFalse(app.exception)
        app.sidebar.radio[0].set_value("CSV 清洗").run()
        self.assertFalse(app.exception)
        self.assertEqual(len(app.dataframe[0].value), 4)
        next(s for s in app.selectbox if s.label == "空值处理").set_value("删除整行为空").run()
        self.assertEqual(len(app.dataframe[0].value), 3)
        app.sidebar.radio[0].set_value("资料检索").run()
        self.search("Dijkstra")
        button(app, "收藏").click().run()
        app.sidebar.radio[0].set_value("收藏夹").run()
        field(app, "筛选收藏").set_value("找不到的词").run()
        self.assertTrue(any("没有匹配的收藏" in m.value for m in app.markdown))


    def test_user_guide_navigation_search_download_and_no_writes(self):
        app = self.app
        before = self.lib.stats()
        app.sidebar.radio[0].set_value("使用说明").run(timeout=30)
        self.assertFalse(app.exception)
        rendered = "\n".join(m.value for m in app.markdown)
        self.assertIn("## 1. 功能范围与入口", rendered)
        self.assertIn("## 13. 当前限制与使用建议", rendered)
        self.assertEqual(len(next(s for s in app.selectbox if s.label == "阅读章节").options), 14)
        self.assertTrue(any(b.proto.label == "下载完整手册" for b in app.get("download_button")))
        next(s for s in app.selectbox if s.label == "阅读章节").set_value("9. CSV 清洗").run()
        rendered = "\n".join(m.value for m in app.markdown)
        self.assertIn("去除空白 → 空值处理 → 去重", rendered)
        self.assertNotIn("## 6. 学习任务和每日安排", rendered)
        field(app, "查找说明").set_value("找不到的使用说明词").run()
        self.assertTrue(any("没有找到相关说明" in e.value for e in app.info))
        next(s for s in app.selectbox if s.label == "阅读章节").set_value("完整文档")
        field(app, "查找说明").set_value("studyfinder.sqlite").run()
        self.assertFalse(app.exception)
        rendered = "\n".join(m.value for m in app.markdown)
        self.assertIn("## 11. 数据保存、备份与退出", rendered)
        self.assertNotIn("## 9. CSV 清洗", rendered)
        field(app, "查找说明").set_value("").run()
        self.assertIn("## 9. CSV 清洗", "\n".join(m.value for m in app.markdown))
        self.assertEqual(self.lib.stats(), before)



if __name__ == "__main__":
    unittest.main()
