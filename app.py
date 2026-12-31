"""Local document workspace. Run with python -m streamlit run app.py."""
from __future__ import annotations

import html
import json
import os
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import streamlit as st

from core.help_page import render_help
from core.library import Library, duplicate_groups
from core.tools import (add_task, bookmarks_markdown, check_links, clean_csv, csv_bytes,
                        edit_task, plan_tasks, tasks, today, update_task)
from core.workspace import filter_bookmarks, preview_html, recent_searches, remember_search

BASE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("STUDYFINDER_DATA", str(BASE / "data"))).resolve()
library = Library(DATA / "studyfinder.sqlite")
st.set_page_config(page_title="StudyFinder · 资料库", page_icon=":material/local_library:",
                   layout="wide", initial_sidebar_state="expanded")
st.markdown("<style>" + (BASE / "assets/app.css").read_text(encoding="utf-8") + "</style>",
            unsafe_allow_html=True)
stats = library.stats()
PRIORITIES = {1: "低", 2: "普通", 3: "高"}


def meta_get(key, default):
    with library.connect() as db:
        row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    try:
        return json.loads(row[0]) if row else default
    except (TypeError, ValueError):
        return default


def index_documents(root, extensions):
    if not extensions:
        raise ValueError("至少选择一种文件格式。")
    with st.spinner("更新资料索引…"):
        report = library.index(root, extensions)
    with library.connect() as db:
        db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('ui_extensions',?)",
                   (json.dumps(extensions),))
    st.session_state["index_report"] = report
    st.session_state.pop("results", None)


def sample_documents():
    try:
        index_documents(str(BASE / "examples/notes"), [".md", ".txt"])
        st.session_state["library_path"] = str(BASE / "examples/notes")
    except Exception as exc:
        st.session_state["index_error"] = str(exc)


def download_rows(label, rows, filename, **kwargs):
    if rows:
        headers = list(rows[0])
        st.download_button(label, csv_bytes(headers, [[r[k] for k in headers] for r in rows]),
                           file_name=filename, mime="text/csv", **kwargs)


def location(row):
    return f"第 {row['page']} 页" if row["page"] else f"第 {row['line']} 行"


def short_path(path):
    try:
        return str(Path(path).relative_to(stats["root"]))
    except (ValueError, TypeError):
        return str(path)


def document_list():
    with library.connect() as db:
        return [dict(r) for r in db.execute(
            "SELECT docs.id,docs.path,docs.size,COUNT(chunks.id) AS sections FROM docs "
            "LEFT JOIN chunks ON chunks.doc=docs.id GROUP BY docs.id ORDER BY docs.path")]


def heading(title, label):
    st.markdown(f'<div class="eyebrow">{html.escape(label)}</div>', unsafe_allow_html=True)
    st.title(title)


def quiet_empty(title, text):
    st.markdown(f'<div class="empty"><strong>{html.escape(title)}</strong>{html.escape(text)}</div>',
                unsafe_allow_html=True)


def close_editor():
    st.session_state.pop("task_editor", None)


@st.dialog("学习任务", on_dismiss=close_editor)
def task_editor(task=None, row=None):
    existing = task is not None
    default_title = task["title"] if existing else (row["title"] if row else "")
    default_source = task["source"] if existing else (
        f"{row['path']} · {location(row)}" if row else "")
    identity = f"edit{task['id']}" if existing else ("from" + str(row["id"]) if row else "new")
    with st.form("task_form_" + identity):
        title = st.text_input("任务标题", value=default_title, max_chars=200)
        a, b = st.columns(2)
        due = a.date_input("截止日期", value=date.fromisoformat(task["due"]) if existing
                           else today() + timedelta(days=7))
        minutes = b.number_input("剩余用时（分钟）", 1, 10080, task["minutes"] if existing else 30, step=5)
        priority = st.selectbox("优先级", [1, 2, 3], index=task["priority"] - 1 if existing else 1,
                                format_func=PRIORITIES.get)
        source = st.text_input("关联资料或说明", value=default_source)
        if st.form_submit_button("保存任务", type="primary", width="stretch"):
            try:
                if existing:
                    edit_task(library, task["id"], title, due.isoformat(), int(minutes), priority, source)
                else:
                    add_task(library, title, due.isoformat(), int(minutes), priority, source)
                st.session_state["flash"] = "任务已保存"
                close_editor()
                st.rerun()
            except ValueError as exc:
                st.error(str(exc))


def document_preview(row, words=()):
    st.markdown(f'<div class="result-title">{html.escape(row["title"])}</div>'
                f'<div class="result-path">{html.escape(short_path(row["path"]))}'
                f' &nbsp; · &nbsp; {location(row)}</div>'
                f'<div class="result-preview">{preview_html(row["text"], words)}</div>',
                unsafe_allow_html=True)


def full_excerpt(row):
    with st.expander("查看原文与位置"):
        st.caption(row["path"])
        st.code(row["text"], language=None, wrap_lines=True)
        st.download_button("下载此片段", row["text"], file_name="excerpt.txt",
                           key=f"excerpt_{page}_{row['id']}", mime="text/plain")


def recall_search(record):
    st.session_state["search_query"] = record["query"]
    st.session_state["search_mode"] = "全部关键词" if record["mode"] == "all" else "任一关键词"
    st.session_state["search_type"] = record["suffix"] or "全部"
    st.session_state["search_limit"] = record["limit"]
    st.session_state["replay_search"] = True


with st.sidebar:
    st.markdown('<div class="brand"><span class="brand-symbol">SF</span>'
                '<span class="brand-name">StudyFinder</span></div>', unsafe_allow_html=True)
    st.caption("个人资料库")
    page = st.radio("导航", ["资料检索", "收藏夹", "学习计划", "资料检查", "CSV 清洗", "资料库", "使用说明"],
                    key="navigation", label_visibility="collapsed")
    st.divider()
    st.markdown('<div class="section-label">当前资料库</div>', unsafe_allow_html=True)
    name = Path(stats["root"]).name if stats["root"] else "尚未添加资料"
    st.markdown(f'<div class="library-name">{html.escape(name)}</div>'
                f'<div class="library-meta">{stats["docs"]} 个文件 · {stats["chunks"]} 个片段</div>',
                unsafe_allow_html=True)
    if stats["root"]:
        if st.button("更新索引", icon=":material/refresh:", width="stretch"):
            try:
                index_documents(stats["root"], meta_get("ui_extensions", [".md", ".txt"]))
                st.rerun()
            except Exception as exc:
                st.error(str(exc))
    with st.expander("管理资料库", expanded=not bool(stats["docs"])):
        root = st.text_input("资料目录", value=stats["root"] or str(BASE / "examples/notes"), key="library_path")
        selected_types = st.multiselect("文件格式", [".md", ".txt", ".cpp", ".py", ".h", ".pdf"],
                                         default=meta_get("ui_extensions", [".md", ".txt"]))
        if st.button("保存并建立索引", width="stretch", type="primary"):
            try:
                index_documents(root, selected_types)
                st.rerun()
            except Exception as exc:
                st.error(str(exc))
        st.button("载入示例资料", on_click=sample_documents, width="stretch")
        st.caption("PDF 需安装 requirements-pdf.txt；仅支持可提取文本的文件。")
    st.caption("本地保存")
    with st.expander("存储位置"):
        st.code(str(DATA), language=None)
        if stats["root"]:
            st.caption("当前索引")
            st.code(stats["root"], language=None)

if "index_error" in st.session_state:
    st.error(st.session_state.pop("index_error"))
if "flash" in st.session_state:
    st.toast(st.session_state.pop("flash"))
if "index_report" in st.session_state:
    r = st.session_state.pop("index_report")
    st.success(f"索引已更新：{r['updated']} 个更新，{r['unchanged']} 个未变，{r['removed']} 个移除。")
    if r["errors"]:
        with st.expander(f"{len(r['errors'])} 项未能更新", expanded=True):
            for message in r["errors"][:20]:
                st.warning(message)
            st.download_button("下载完整报告", "\n".join(r["errors"]), file_name="index-errors.txt")


if page == "资料检索":
    heading("资料检索", "LIBRARY / SEARCH")
    st.caption(f"搜索 {stats['docs']} 个文件中的标题与正文")
    with st.form("search"):
        a, b = st.columns([6, 1], vertical_alignment="bottom")
        query = a.text_input("搜索资料", placeholder="输入关键词，例如：归并 稳定性",
                              key="search_query", label_visibility="collapsed")
        submit = b.form_submit_button("搜索", type="primary", width="stretch")
        a, b, c = st.columns([2, 2, 2])
        mode = a.selectbox("匹配方式", ["全部关键词", "任一关键词"], key="search_mode")
        extension = b.selectbox("文件类型", ["全部", ".md", ".txt", ".cpp", ".py", ".h", ".pdf"], key="search_type")
        limit = c.selectbox("结果上限", [10, 30, 60], index=1, key="search_limit")
    if submit or st.session_state.pop("replay_search", False):
        try:
            if not query.strip():
                st.session_state.pop("results", None)
            else:
                search_mode = "all" if mode == "全部关键词" else "any"
                suffix = "" if extension == "全部" else extension
                st.session_state["results"] = library.search(query, search_mode, suffix, limit)
                st.session_state["result_root"] = stats["root"]
                st.session_state["result_query"] = query
                remember_search(library, stats["root"], query, search_mode, suffix, limit)
        except ValueError as exc:
            st.error(str(exc))
    active = st.session_state.get("result_root") == stats["root"] and "results" in st.session_state
    history = recent_searches(library, stats["root"])
    if history:
        with st.popover("最近搜索", icon=":material/history:"):
            for i, record in enumerate(history):
                st.button(record["query"], key=f"history{i}", on_click=recall_search, args=(record,),
                          width="stretch")
    if active:
        results = st.session_state["results"]
        st.divider()
        a, b = st.columns([3, 1], vertical_alignment="center")
        a.caption(f"{len(results)} 个片段 · {len(set(r['path'] for r in results))} 个文件"
                  + (" · 已达到结果上限" if len(results) == limit else ""))
        if results:
            b.download_button("导出结果", bookmarks_markdown(results), file_name="search-results.md",
                               mime="text/markdown", width="stretch")
        if not results:
            quiet_empty("没有找到匹配内容", "试试更短的关键词，或切换为“任一关键词”。")
        saved_snapshots = {(r["path"], r["line"], r["page"]): (r["title"], r["text"])
                           for r in library.bookmarks()}
        for row in results:
            document_preview(row, row["matched"])
            with st.container(horizontal=True):
                snapshot = saved_snapshots.get((row["path"], row["line"], row["page"]))
                saved = snapshot == (row["title"], row["text"])
                if st.button("已收藏" if saved else "更新收藏" if snapshot else "收藏", key=f"save{row['id']}",
                             icon=":material/bookmark:" if saved else ":material/bookmark_add:", disabled=saved):
                    library.save_bookmark(row)
                    st.session_state["flash"] = "已更新收藏" if snapshot else "已收藏片段"
                    st.rerun()
                if st.button("加入任务", key=f"task{row['id']}", icon=":material/add_task:"):
                    st.session_state["task_editor"] = {"row": dict(row)}
            full_excerpt(row)
            st.divider()
    elif stats["docs"]:
        st.divider()
        st.subheader("资料文件")
        docs = document_list()
        st.dataframe(pd.DataFrame([{"文件": short_path(r["path"]), "片段": r["sections"],
                                    "大小 / KiB": round(r["size"] / 1024, 1)} for r in docs[:8]]),
                     hide_index=True, width="stretch")
        st.caption("空格分隔多个关键词；完整文件清单可在“资料库”中查看。")
    else:
        quiet_empty("添加一个资料文件夹", "在左侧“管理资料库”中填写目录，或载入示例资料开始使用。")


elif page == "收藏夹":
    heading("收藏夹", "LIBRARY / BOOKMARKS")
    rows = library.bookmarks()
    a, b = st.columns([4, 1], vertical_alignment="bottom")
    query = a.text_input("筛选收藏", placeholder="按标题、正文或路径筛选", label_visibility="collapsed")
    with b:
        if rows:
            st.download_button("导出全部", bookmarks_markdown(rows), file_name="study-notes.md",
                               mime="text/markdown", width="stretch")
    filtered = filter_bookmarks(rows, query)
    st.caption(f"显示 {len(filtered)} / {len(rows)} 个片段 · 保存的是收藏时的原文")
    if not rows:
        quiet_empty("还没有收藏", "在搜索结果中点击“收藏”，需要复习的段落会保存在这里。")
    elif not filtered:
        quiet_empty("没有匹配的收藏", "换一个关键词，或清空筛选。")
    if query and filtered:
        st.download_button("导出筛选结果", bookmarks_markdown(filtered), file_name="filtered-notes.md")
    for row in filtered:
        st.divider()
        document_preview(row, query.split())
        with st.container(horizontal=True):
            if st.button("加入任务", key=f"bookmark_task{row['id']}", icon=":material/add_task:"):
                st.session_state["task_editor"] = {"row": dict(row)}
            with st.popover("移出收藏"):
                st.caption("移除当前保存的片段。原始文件不受影响。")
                if st.button("确认移出", key=f"remove{row['id']}"):
                    library.remove_bookmark(row["id"])
                    st.rerun()
        full_excerpt(row)


elif page == "学习计划":
    heading("学习计划", "PLANNER")
    items = tasks(library)
    pending = [t for t in items if not t["done"]]
    overdue = [t for t in pending if t["due"] < today().isoformat()]
    st.caption(f"{len(pending)} 项待办 · {len(items)-len(pending)} 项完成"
               f" · 剩余 {sum(t['minutes'] for t in pending)} 分钟"
               + (f" · {len(overdue)} 项逾期" if overdue else ""))
    tab_tasks, tab_plan = st.tabs(["任务", "每日安排"])
    with tab_tasks:
        a, b = st.columns([4, 1], vertical_alignment="bottom")
        task_filter = a.selectbox("任务范围", ["待办", "已逾期", "已完成", "全部"], label_visibility="collapsed")
        if b.button("新建任务", type="primary", icon=":material/add:", width="stretch"):
            st.session_state["task_editor"] = {}
        visible = [t for t in items if task_filter == "全部"
                   or (task_filter == "待办" and not t["done"])
                   or (task_filter == "已完成" and t["done"])
                   or (task_filter == "已逾期" and not t["done"] and t["due"] < today().isoformat())]
        if not visible:
            quiet_empty("这里没有任务", "可以新建任务，也可以从资料检索或收藏夹添加。")
        for t in visible:
            st.divider()
            a, b, c = st.columns([1, 8, 2], vertical_alignment="center")
            value = a.checkbox("完成", value=bool(t["done"]), key=f"done{t['id']}_{t['done']}",
                               label_visibility="collapsed")
            if value != bool(t["done"]):
                update_task(library, t["id"], done=value)
                st.rerun()
            with b:
                st.text(t["title"])
                late = " · 已逾期" if not t["done"] and t["due"] < today().isoformat() else ""
                st.caption(f"{t['due']} 截止 · {t['minutes']} 分钟 · {PRIORITIES[t['priority']]}优先级{late}")
            with c:
                if st.button("编辑", key=f"edit{t['id']}", width="stretch"):
                    st.session_state["task_editor"] = {"task": dict(t)}
            if t["source"]:
                with st.expander("关联资料", expanded=False):
                    st.text(t["source"])
            with st.popover("移除", icon=":material/delete_outline:"):
                if st.button("确认移除任务", key=f"delete{t['id']}"):
                    update_task(library, t["id"], delete=True)
                    st.rerun()
        if items:
            st.divider()
            download_rows("导出任务 CSV", [{"编号": t["id"], "标题": t["title"], "截止": t["due"],
                          "剩余分钟": t["minutes"], "优先级": t["priority"], "完成": t["done"],
                          "来源": t["source"]} for t in items], "tasks.csv")
    with tab_plan:
        a, b, c = st.columns(3)
        start = a.date_input("开始日期", value=today())
        budget = b.number_input("每天可用时间 / 分钟", 1, 1440, 120, step=15)
        horizon = c.number_input("安排天数", 1, 365, 14)
        st.caption("先安排截止日较近的任务；同日按优先级安排。长任务会拆分到多天。")
        plan, unfinished = plan_tasks(items, start.isoformat(), int(budget), int(horizon))
        if plan:
            used = sum(p["分钟"] for p in plan)
            st.caption(f"已安排 {used} 分钟 / {int(budget)*int(horizon)} 分钟可用时间")
            table = pd.DataFrame(plan).drop(columns=["任务编号"])
            table["状态"] = table.pop("超出截止日").map({True: "超出截止日", False: "按期"})
            st.dataframe(table, hide_index=True, width="stretch")
            download_rows("导出每日安排", plan, "study-plan.csv")
            if any(p["超出截止日"] for p in plan):
                st.warning("部分安排超出截止日，可以增加每天可用时间，或调整任务。")
        else:
            quiet_empty("还没有需要安排的任务", "添加待办任务后，这里会根据用时生成每日安排。")
        if unfinished:
            st.warning(f"当前周期还剩 {sum(t['剩余分钟'] for t in unfinished)} 分钟未能安排。")
            st.dataframe(pd.DataFrame(unfinished), hide_index=True, width="stretch")


elif page == "资料检查":
    heading("资料检查", "LIBRARY / CHECKS")
    scan_root = st.text_input("检查目录", value=stats["root"] or str(BASE / "examples/notes"))
    tab_links, tab_duplicates = st.tabs(["失效链接", "重复文件"])
    with tab_links:
        st.caption("检查 Markdown 中的本地链接、图片与标题锚点。")
        if st.button("开始检查", type="primary", icon=":material/link:"):
            try:
                with st.spinner("检查链接…"):
                    st.session_state["links_report"] = (scan_root, check_links(scan_root, [DATA]))
            except (ValueError, OSError) as exc:
                st.error(str(exc))
        saved = st.session_state.get("links_report")
        if saved and saved[0] == scan_root:
            r = saved[1]
            st.divider()
            st.caption(f"已检查 {r['checked']} 条本地链接 · {len(r['issues'])} 项问题")
            if r["issues"]:
                kinds = ["全部问题", *sorted({x["问题"] for x in r["issues"]})]
                kind = st.selectbox("问题类型", kinds)
                visible = [x for x in r["issues"] if kind == "全部问题" or x["问题"] == kind]
                st.dataframe(pd.DataFrame(visible), hide_index=True, width="stretch")
                download_rows("导出检查报告", r["issues"], "link-report.csv")
            else:
                st.success("未发现失效的本地链接。")
            for error in r["errors"]:
                st.warning(error)
    with tab_duplicates:
        st.caption("按内容识别重复文件，文件名不同也能找到。")
        if st.button("扫描重复文件", type="primary", icon=":material/file_copy:"):
            try:
                with st.spinner("扫描文件内容…"):
                    st.session_state["duplicates_report"] = (scan_root, *duplicate_groups(scan_root, [DATA]))
            except (ValueError, OSError) as exc:
                st.error(str(exc))
        saved = st.session_state.get("duplicates_report")
        if saved and saved[0] == scan_root:
            groups, errors = saved[1:]
            st.divider()
            st.caption(f"{len(groups)} 组重复 · 冗余空间 {sum(g['redundant_bytes'] for g in groups)/1024:.1f} KiB")
            rows = []
            for i, group in enumerate(groups, 1):
                rows += [{"组": i, "路径": p, "字节数": group["size"], "SHA256": group["sha256"]}
                         for p in group["paths"]]
                with st.expander(f"{Path(group['paths'][0]).name} · {len(group['paths'])} 份"):
                    for path in group["paths"]:
                        st.text(path)
            if not groups:
                st.success("未发现内容相同的文件。")
            download_rows("导出重复清单", rows, "duplicate-report.csv")
            for error in errors:
                st.warning(error)


elif page == "CSV 清洗":
    heading("CSV 清洗", "TABLE TOOLS")
    source = st.radio("数据来源", ["示例表格", "上传文件"], horizontal=True, label_visibility="collapsed")
    uploaded = st.file_uploader("选择 CSV 文件", type=["csv"], help="最大 20 MiB") if source == "上传文件" else None
    raw = (BASE / "examples/dirty.csv").read_bytes() if source == "示例表格" else (
        uploaded.getvalue() if uploaded else None)
    with st.expander("文件读取选项"):
        a, b = st.columns(2)
        encoding = a.selectbox("编码", ["utf-8-sig", "gb18030"])
        delimiter = b.selectbox("分隔符", [",", ";", "\t"],
                                format_func=lambda x: "制表符" if x == "\t" else x)
    if raw is None:
        quiet_empty("选择一个表格", "上传 CSV 后，可以预览清洗结果并导出。")
    else:
        try:
            headers, original, _ = clean_csv(raw, encoding, delimiter, trim=False, dedup=False)
            rules, preview = st.columns([1, 2.8], gap="large")
            with rules:
                st.subheader("清洗规则")
                trim = st.checkbox("去除首尾空白", value=True)
                missing = st.selectbox("空值处理", ["保留", "删除整行为空", "删除含空值的行", "填入文本"])
                fill = st.text_input("填充值") if missing == "填入文本" else ""
                dedup = st.checkbox("删除重复行", value=True)
                normalized_headers = [h.strip() for h in headers] if trim else headers
                subset = st.multiselect("判重列", normalized_headers, disabled=not dedup,
                                         help="留空表示按所有列判重；保留第一次出现的记录。")
            cleaned_headers, cleaned, report = clean_csv(
                raw, encoding, delimiter, trim, {"保留": "keep", "删除整行为空": "all",
                "删除含空值的行": "any", "填入文本": "fill"}[missing], fill, dedup, subset)
            with preview:
                st.subheader("数据预览")
                st.caption(f"{len(original)} 行 → {len(cleaned)} 行 · "
                           f"移除 {len(original)-len(cleaned)} 行 · {len(cleaned_headers)} 列")
                after, before = st.tabs(["清洗结果", "原始数据"])
                with after:
                    st.dataframe(pd.DataFrame(cleaned[:200], columns=cleaned_headers),
                                 hide_index=True, width="stretch")
                with before:
                    st.dataframe(pd.DataFrame(original[:200], columns=headers),
                                 hide_index=True, width="stretch")
                st.caption("预览最多 200 行，导出包含全部记录。字段按文本处理，保留学号等前导零。")
                st.download_button("下载清洗结果", csv_bytes(cleaned_headers, cleaned),
                                   file_name="cleaned.csv", mime="text/csv", type="primary")
                download_rows("下载处理报告", [{"指标": k, "数值": v} for k, v in report.items()],
                              "cleaning-report.csv")
        except (ValueError, LookupError) as exc:
            st.error(str(exc))


elif page == "资料库":
    heading("资料库", "LIBRARY / FILES")
    st.caption(stats["root"] or "还没有建立索引")
    cols = st.columns(4)
    for col, label, value in zip(cols, ["文件", "片段", "收藏", "待办"],
                                 [stats["docs"], stats["chunks"], stats["bookmarks"], stats["pending"]]):
        col.metric(label, value)
    st.divider()
    query = st.text_input("筛选文件", placeholder="按文件名或目录筛选")
    docs = [r for r in document_list() if query.casefold() in r["path"].casefold()]
    if docs:
        st.caption(f"{len(docs)} 个文件")
        page_no = st.number_input("页码（每页 50 个）", 1, max(1, (len(docs)+49)//50), 1)
        rows = docs[(page_no-1)*50:page_no*50]
        st.dataframe(pd.DataFrame([{"文件": short_path(r["path"]), "片段": r["sections"],
                                    "大小 / KiB": round(r["size"]/1024, 1)} for r in rows]),
                     hide_index=True, width="stretch")
        download_rows("导出文件清单", [{"路径": r["path"], "片段": r["sections"], "字节数": r["size"]}
                                     for r in docs], "library-files.csv")
    else:
        quiet_empty("没有可显示的文件", "调整筛选条件，或在左侧管理资料库并建立索引。")


elif page == "使用说明":
    heading("使用说明", "HELP")
    render_help(BASE, DATA, stats)


if "task_editor" in st.session_state:
    task_editor(**st.session_state["task_editor"])
