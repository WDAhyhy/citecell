"""Office 解析器资源上限与畸形 XML 防护回归测试（Issue #3）。

覆盖：
1. XLSX 稀疏极值坐标（A1 + XFD1048576）不展开空白网格，快速完成且定位准确。
2. XLSX 稀疏坐标 + 合并表头传播（A1:B1 合并表头 + B2 + Z100000）。
3. XLSX 超大合并区域（A1:XFD1048576）快速拒绝为 UnsupportedDocumentError。
4. XLSX 超过 max_cells 时抛 UnsupportedDocumentError，且错误消息仅含 doc_id，不含路径与单元格正文。
5. XLSX 超大隐藏列区间不展开为巨型集合。
6. DOCX 超大 w:gridSpan（50000000）快速拒绝为 UnsupportedDocumentError。
7. DOCX 超大/非法 w:gridBefore 及 max_table_cells 超限拒绝，错误消息不泄露路径或正文。
8. DOCX 首行或错位 w:vMerge="continue" 统一转为 UnsupportedDocumentError（而非 ValueError）。
9. DOCX 深层嵌套表格（超过 max_table_nesting）拒绝为 UnsupportedDocumentError。
10. 导入 citecell.parsing 不加载 fitz。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from citecell.interfaces import UnsupportedDocumentError
from citecell.models import BlockFlag
from citecell.parsing.common import fingerprint
from citecell.parsing.docx_parser import DocxParser
from citecell.parsing.xlsx_parser import XlsxParser

SRC_DIR = Path(__file__).resolve().parents[3] / "src"


def _run_bounded(
    script: str,
    *args: str,
    timeout: float = 3.0,
    headroom_mb: int = 256,
) -> subprocess.CompletedProcess[str]:
    """在带虚拟内存上限（RLIMIT_AS）与超时的子进程中运行脚本，防止红灯阶段 OOM 杀死主进程。"""
    preamble = (
        "import os, resource\n"
        "from pathlib import Path\n"
        "import citecell.parsing.docx_parser, citecell.parsing.xlsx_parser\n"
        "if Path('/proc/self/statm').exists():\n"
        "    vsz = int(Path('/proc/self/statm').read_text().split()[0]) * os.sysconf('SC_PAGE_SIZE')\n"
        f"    cap = vsz + {headroom_mb} * 1024 * 1024\n"
        "    resource.setrlimit(resource.RLIMIT_AS, (cap, cap))\n"
    )
    env = dict(os.environ, PYTHONPATH=str(SRC_DIR))
    return subprocess.run(
        [sys.executable, "-c", preamble + script, *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_xlsx_sparse_extreme_coordinates(make_xlsx):
    """2 格稀疏工作表（A1 与 XFD1048576）应在 < 1.0s 内解析出 2 个块且定位准确。"""

    def builder(wb):
        ws = wb.active
        ws.title = "稀疏表"
        ws["A1"] = "标题"
        ws["XFD1048576"] = "末尾"

    path = make_xlsx(builder, name="sparse_extreme.xlsx")

    proc = _run_bounded(
        "import json, sys, time\n"
        "from citecell.parsing.xlsx_parser import XlsxParser\n"
        "t0 = time.perf_counter()\n"
        "doc = XlsxParser().parse(Path(sys.argv[1]))\n"
        "elapsed = time.perf_counter() - t0\n"
        "print(json.dumps({'elapsed': elapsed, 'count': len(doc.blocks)}))\n",
        str(path),
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["elapsed"] < 1.0
    assert payload["count"] == 2

    t0 = time.perf_counter()
    parsed = XlsxParser().parse(path)
    elapsed = time.perf_counter() - t0
    assert elapsed < 1.0
    assert len(parsed.blocks) == 2

    by_id = parsed.block_map()
    first = by_id["s1-A1"]
    assert first.text == "标题"
    assert first.locator.cell == "A1"
    assert first.locator.row_number == 1
    assert first.locator.column_number == 1
    assert first.table.row_index == 0
    assert first.table.col_index == 0
    assert first.table.is_header is True

    last = by_id["s1-XFD1048576"]
    assert last.text == "末尾"
    assert last.locator.cell == "XFD1048576"
    assert last.locator.row_number == 1_048_576
    assert last.locator.column_number == 16_384
    assert last.table.row_index == 1_048_575
    assert last.table.col_index == 16_383
    assert last.table.is_header is False


def test_xlsx_sparse_merged_header_propagation(make_xlsx):
    """稀疏坐标（A1:B1 合并表头 + B2 + Z100000）应在 < 1.0s 内解析并向 B2 传播表头。"""

    def builder(wb):
        ws = wb.active
        ws["A1"] = "金额"
        ws.merge_cells("A1:B1")
        ws["B2"] = "100"
        ws["Z100000"] = "远端"

    path = make_xlsx(builder, name="sparse_header.xlsx")

    proc = _run_bounded(
        "import json, sys, time\n"
        "from citecell.parsing.xlsx_parser import XlsxParser\n"
        "t0 = time.perf_counter()\n"
        "doc = XlsxParser().parse(Path(sys.argv[1]))\n"
        "elapsed = time.perf_counter() - t0\n"
        "print(json.dumps({'elapsed': elapsed, 'ids': [b.block_id for b in doc.blocks]}))\n",
        str(path),
        headroom_mb=128,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["elapsed"] < 1.0

    t0 = time.perf_counter()
    parsed = XlsxParser().parse(path)
    assert time.perf_counter() - t0 < 1.0
    by_id = parsed.block_map()
    assert set(by_id) == {"s1-A1", "s1-B2", "s1-Z100000"}
    assert by_id["s1-A1"].locator.cell_range == "A1:B1"
    assert BlockFlag.MERGED in by_id["s1-A1"].flags
    assert by_id["s1-B2"].table.column_headers == ["金额"]
    assert by_id["s1-Z100000"].table.column_headers == []


def test_xlsx_huge_merged_range_rejected_fast(tmp_path, make_xlsx, zipkit):
    """含超大合并范围 A1:XFD1048576 的 XLSX 应在 < 0.5s 内抛 UnsupportedDocumentError。"""

    def builder(wb):
        ws = wb.active
        ws["A1"] = "机密合并头"
        ws.merge_cells("A1:B1")

    base = make_xlsx(builder, name="base_merge.xlsx")
    evil = zipkit.rewrite_member(
        base,
        tmp_path / "huge_merge.xlsx",
        "xl/worksheets/sheet1.xml",
        lambda data: data.replace(b'ref="A1:B1"', b'ref="A1:XFD1048576"'),
    )
    doc_id = fingerprint(evil).doc_id

    proc = _run_bounded(
        "import json, sys, time\n"
        "from citecell.interfaces import UnsupportedDocumentError\n"
        "from citecell.parsing.xlsx_parser import XlsxParser\n"
        "t0 = time.perf_counter()\n"
        "try:\n"
        "    XlsxParser().parse(Path(sys.argv[1]))\n"
        "except UnsupportedDocumentError as exc:\n"
        "    print(json.dumps({'elapsed': time.perf_counter() - t0, 'msg': str(exc)}))\n"
        "else:\n"
        "    raise AssertionError('expected UnsupportedDocumentError')\n",
        str(evil),
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["elapsed"] < 0.5

    t0 = time.perf_counter()
    with pytest.raises(UnsupportedDocumentError) as exc_info:
        XlsxParser().parse(evil)
    assert time.perf_counter() - t0 < 0.5
    msg = str(exc_info.value)
    assert doc_id in msg
    assert str(evil) not in msg
    assert "huge_merge.xlsx" not in msg
    assert "机密合并头" not in msg


def test_xlsx_max_cells_limit_and_error_hygiene(tmp_path):
    """超过 max_cells 的工作簿抛 UnsupportedDocumentError，且消息只含 doc_id 不含路径或正文。"""
    import openpyxl

    secret_dir = tmp_path / "secret_customer_dir"
    secret_dir.mkdir()
    path = secret_dir / "confidential_sheet.xlsx"

    wb = openpyxl.Workbook()
    ws = wb.active
    for r in range(1, 16):
        ws.cell(row=r, column=1, value=f"敏感机密文本_{r}")
    wb.save(path)

    doc_id = fingerprint(path).doc_id
    with pytest.raises(UnsupportedDocumentError) as exc_info:
        XlsxParser(max_cells=10).parse(path)

    msg = str(exc_info.value)
    assert doc_id in msg
    assert "secret_customer_dir" not in msg
    assert "confidential_sheet.xlsx" not in msg
    assert "敏感机密文本" not in msg


def test_xlsx_huge_hidden_column_range_does_not_expand(tmp_path, make_xlsx, zipkit):
    """XML 中出现超大隐藏列 max 属性时不应展开巨型 range，且仍能正确标记隐藏列单元格。"""

    def builder(wb):
        ws = wb.active
        ws["A1"] = "表头"
        ws["B2"] = "隐藏值"
        ws.column_dimensions["B"].min = 2
        ws.column_dimensions["B"].max = 3
        ws.column_dimensions["B"].hidden = True

    base = make_xlsx(builder, name="base_hidden_col.xlsx")
    evil = zipkit.rewrite_member(
        base,
        tmp_path / "huge_hidden_col.xlsx",
        "xl/worksheets/sheet1.xml",
        lambda data: data.replace(b'max="3"', b'max="100000000"'),
    )

    proc = _run_bounded(
        "import json, sys, time\n"
        "from citecell.parsing.xlsx_parser import XlsxParser\n"
        "t0 = time.perf_counter()\n"
        "doc = XlsxParser().parse(Path(sys.argv[1]))\n"
        "print(json.dumps({'elapsed': time.perf_counter() - t0, 'count': len(doc.blocks)}))\n",
        str(evil),
        headroom_mb=128,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["elapsed"] < 0.5

    parsed = XlsxParser().parse(evil)
    assert BlockFlag.HIDDEN in parsed.block_map()["s1-B2"].flags
    assert BlockFlag.HIDDEN not in parsed.block_map()["s1-A1"].flags


def test_docx_huge_grid_span_rejected_fast(tmp_path, make_docx, zipkit):
    """含 w:gridSpan=50000000 的 DOCX 应在 < 0.5s 内抛 UnsupportedDocumentError。"""

    def builder(doc):
        t = doc.add_table(rows=1, cols=2)
        t.cell(0, 0).merge(t.cell(0, 1))
        t.cell(0, 0).text = "机密跨列表头"

    base = make_docx(builder, name="base_span.docx")
    evil = zipkit.rewrite_member(
        base,
        tmp_path / "huge_gridspan.docx",
        "word/document.xml",
        lambda data: data.replace(b'<w:gridSpan w:val="2"/>', b'<w:gridSpan w:val="50000000"/>'),
    )
    doc_id = fingerprint(evil).doc_id

    proc = _run_bounded(
        "import json, sys, time\n"
        "from citecell.interfaces import UnsupportedDocumentError\n"
        "from citecell.parsing.docx_parser import DocxParser\n"
        "t0 = time.perf_counter()\n"
        "try:\n"
        "    DocxParser().parse(Path(sys.argv[1]))\n"
        "except UnsupportedDocumentError as exc:\n"
        "    print(json.dumps({'elapsed': time.perf_counter() - t0, 'msg': str(exc)}))\n"
        "else:\n"
        "    raise AssertionError('expected UnsupportedDocumentError')\n",
        str(evil),
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["elapsed"] < 0.5

    t0 = time.perf_counter()
    with pytest.raises(UnsupportedDocumentError) as exc_info:
        DocxParser().parse(evil)
    assert time.perf_counter() - t0 < 0.5
    msg = str(exc_info.value)
    assert doc_id in msg
    assert "huge_gridspan.docx" not in msg
    assert "机密跨列表头" not in msg


def test_docx_huge_grid_before_and_max_table_cells(tmp_path, make_docx, zipkit):
    """超大 w:gridBefore 与超过 max_table_cells 均应抛 UnsupportedDocumentError 且不泄露敏感信息。"""

    def builder(doc):
        t = doc.add_table(rows=4, cols=4)
        for r in range(4):
            for c in range(4):
                t.cell(r, c).text = f"敏感表格内容_{r}_{c}"

    secret_dir = tmp_path / "secret_docx_dir"
    secret_dir.mkdir()
    base = make_docx(builder, name="table4x4.docx")
    copied = secret_dir / "confidential_table.docx"
    copied.write_bytes(base.read_bytes())

    doc_id = fingerprint(copied).doc_id
    with pytest.raises(UnsupportedDocumentError) as exc_info:
        DocxParser(max_table_cells=10).parse(copied)
    msg = str(exc_info.value)
    assert doc_id in msg
    assert "secret_docx_dir" not in msg
    assert "confidential_table.docx" not in msg
    assert "敏感表格内容" not in msg

    evil_grid_before = zipkit.rewrite_member(
        base,
        secret_dir / "huge_grid_before.docx",
        "word/document.xml",
        lambda data: data.replace(
            b"<w:tr>",
            b'<w:tr><w:trPr><w:gridBefore w:val="50000000"/></w:trPr>',
            1,
        ),
    )
    t0 = time.perf_counter()
    with pytest.raises(UnsupportedDocumentError) as gb_exc:
        DocxParser().parse(evil_grid_before)
    assert time.perf_counter() - t0 < 0.5
    assert fingerprint(evil_grid_before).doc_id in str(gb_exc.value)
    assert "huge_grid_before.docx" not in str(gb_exc.value)


def test_docx_first_row_and_ragged_vmerge_continue_raise_unsupported(tmp_path, make_docx):
    """首行或错位列的 w:vMerge='continue' 必须抛 UnsupportedDocumentError 而非 ValueError。"""
    secret_dir = tmp_path / "vmerge_secret_dir"
    secret_dir.mkdir()

    def build_first_row_vmerge(doc):
        t = doc.add_table(rows=2, cols=2)
        t.cell(0, 0).text = "绝密首行内容"
        tc_pr = t.cell(0, 0)._tc.get_or_add_tcPr()
        vmerge = OxmlElement("w:vMerge")
        vmerge.set(qn("w:val"), "continue")
        tc_pr.append(vmerge)

    first_row_src = make_docx(build_first_row_vmerge, name="vmerge_r0.docx")
    first_row_path = secret_dir / "vmerge_r0.docx"
    first_row_path.write_bytes(first_row_src.read_bytes())

    doc_id = fingerprint(first_row_path).doc_id
    with pytest.raises(UnsupportedDocumentError) as exc_info:
        DocxParser().parse(first_row_path)
    msg = str(exc_info.value)
    assert doc_id in msg
    assert "vmerge_secret_dir" not in msg
    assert "绝密首行内容" not in msg

    def build_ragged_vmerge(doc):
        t = doc.add_table(rows=2, cols=2)
        t.cell(0, 0).merge(t.cell(0, 1))
        t.cell(0, 0).text = "跨两列首行"
        # 第二行第 2 列（grid_offset=1）声明 vMerge=continue，但首行在 grid_offset=1 处没有独立 w:tc
        tc_pr = t.cell(1, 1)._tc.get_or_add_tcPr()
        vmerge = OxmlElement("w:vMerge")
        vmerge.set(qn("w:val"), "continue")
        tc_pr.append(vmerge)

    ragged_path = make_docx(build_ragged_vmerge, name="vmerge_ragged.docx")
    with pytest.raises(UnsupportedDocumentError):
        DocxParser().parse(ragged_path)


def test_docx_deeply_nested_tables_rejected(make_docx):
    """超过 max_table_nesting 的深层嵌套表格应抛 UnsupportedDocumentError。"""

    def build_nested(depth: int):
        def _builder(doc):
            cur = doc.add_table(rows=1, cols=1)
            for lvl in range(1, depth):
                cell = cur.cell(0, 0)
                cell.text = f"层级{lvl}"
                cur = cell.add_table(rows=1, cols=1)
            cur.cell(0, 0).text = f"叶子{depth}"

        return _builder

    deep_path = make_docx(build_nested(10), name="nested_10.docx")
    doc_id = fingerprint(deep_path).doc_id
    with pytest.raises(UnsupportedDocumentError) as exc_info:
        DocxParser().parse(deep_path)
    assert doc_id in str(exc_info.value)
    assert "nested_10.docx" not in str(exc_info.value)

    depth2_path = make_docx(build_nested(2), name="nested_2.docx")
    parsed_ok = DocxParser(max_table_nesting=2).parse(depth2_path)
    assert len(parsed_ok.blocks) == 1

    depth3_path = make_docx(build_nested(3), name="nested_3.docx")
    with pytest.raises(UnsupportedDocumentError):
        DocxParser(max_table_nesting=2).parse(depth3_path)


def test_xlsx_max_merged_cells_and_hyperlink_range_limits(tmp_path, make_xlsx, zipkit):
    """可配置的 max_merged_cells 上限以及超大超链接区间均应安全拦截。"""

    def builder(wb):
        ws = wb.active
        ws["A1"] = "合并区"
        ws.merge_cells("A1:D4")  # 16 格

    merged_path = make_xlsx(builder, name="merged_4x4.xlsx")
    with pytest.raises(UnsupportedDocumentError) as exc_info:
        XlsxParser(max_merged_cells=10).parse(merged_path)
    assert fingerprint(merged_path).doc_id in str(exc_info.value)
    assert "merged_4x4.xlsx" not in str(exc_info.value)

    evil_hyperlink = zipkit.rewrite_member(
        make_xlsx(lambda wb: wb.active.__setitem__("A1", "链接"), name="hl_base.xlsx"),
        tmp_path / "huge_hyperlink.xlsx",
        "xl/worksheets/sheet1.xml",
        lambda data: data.replace(
            b"</worksheet>",
            b'<hyperlinks><hyperlink ref="A1:XFD1048576" location="Sheet1!A1"/></hyperlinks></worksheet>',
        ),
    )
    t0 = time.perf_counter()
    with pytest.raises(UnsupportedDocumentError):
        XlsxParser().parse(evil_hyperlink)
    assert time.perf_counter() - t0 < 0.5


def test_docx_invalid_grid_span_values_rejected(tmp_path, make_docx, zipkit):
    """非整数或 <=0 的 w:gridSpan 属性应抛 UnsupportedDocumentError。"""

    def builder(doc):
        t = doc.add_table(rows=1, cols=2)
        t.cell(0, 0).merge(t.cell(0, 1))
        t.cell(0, 0).text = "表头"

    base = make_docx(builder, name="span_base.docx")
    for idx, bad_val in enumerate((b"0", b"-3", b"abc")):
        bad_path = zipkit.rewrite_member(
            base,
            tmp_path / f"bad_span_{idx}.docx",
            "word/document.xml",
            lambda data, v=bad_val: data.replace(b'<w:gridSpan w:val="2"/>', b'<w:gridSpan w:val="' + v + b'"/>'),
        )
        with pytest.raises(UnsupportedDocumentError):
            DocxParser().parse(bad_path)


def test_import_citecell_parsing_does_not_load_fitz():
    """导入 citecell.parsing 时不得加载 fitz。"""
    code = "import citecell.parsing, sys; assert 'fitz' not in sys.modules"
    env = dict(os.environ, PYTHONPATH=str(SRC_DIR))
    proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
