# SPDX-License-Identifier: MIT
"""v0.2 核心可靠性、防覆盖、原生 PDF 与无框线交叉验证反例回归测试（完全离线）。"""

from __future__ import annotations

import hashlib
import socket
import tempfile
import threading
import unittest
from pathlib import Path

import numpy as np
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from src.ocr_engine import OcrBox
from src.pdf_extract import load_source_image
from src.table.borderless import cross_validate_borderless
from src.table.engine import TableRecognitionEngine
from src.table.native_pdf import try_extract_native_pdf_table
from src.table.types import (
    InvalidCellContentError,
    TableCell,
    TableDocument,
    allocate_unique_run_dir,
    export_table_xlsx,
    friendly_structural_messages_zh,
    read_back_xlsx,
    write_text_exclusive,
)
from src.table.wired_grid import WiredGridTopology, verify_full_page_integrity


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _make_native_merged_two_tables_pdf(out_path: Path) -> None:
    w_pt, h_pt = 595.0, 842.0
    ops: list[str] = ["0 0 0 RG 0 0 0 rg 1 w"]

    def draw_line(x0, y0_top, x1, y1_top):
        ops.append(f"{x0:.1f} {h_pt - y0_top:.1f} m {x1:.1f} {h_pt - y1_top:.1f} l S")

    def draw_text(x, y_top, txt):
        safe = txt.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        ops.append(f"BT /F1 11 Tf {x:.1f} {h_pt - y_top:.1f} Td ({safe}) Tj ET")

    xs1 = [60, 160, 260, 360, 460]
    ys1 = [80, 110, 140, 170, 200, 230]
    draw_line(xs1[0], ys1[0], xs1[-1], ys1[0])
    draw_line(xs1[0], ys1[-1], xs1[-1], ys1[-1])
    draw_line(xs1[0], ys1[0], xs1[0], ys1[-1])
    draw_line(xs1[-1], ys1[0], xs1[-1], ys1[-1])
    draw_line(xs1[0], ys1[1], xs1[-1], ys1[1])
    draw_line(xs1[0], ys1[2], xs1[-1], ys1[2])
    draw_line(xs1[1], ys1[3], xs1[-1], ys1[3])
    draw_line(xs1[1], ys1[4], xs1[-1], ys1[4])
    for xv in xs1[1:-1]:
        draw_line(xv, ys1[1], xv, ys1[-1])

    draw_text(210, 99, "Group Roster Summary")
    for ci, lbl in enumerate(["Group", "ID", "Code", "Score"]):
        draw_text(xs1[ci] + 15, 129, lbl)
    draw_text(xs1[0] + 15, 189, "GroupA")
    for ri, (cid, code, sc) in enumerate([("001", "A01", "95"), ("002", "A02", "88"), ("003", "A03", "91")]):
        yt = ys1[2 + ri] + 19
        draw_text(xs1[1] + 15, yt, cid)
        draw_text(xs1[2] + 15, yt, code)
        draw_text(xs1[3] + 15, yt, sc)

    xs2 = [60, 180, 300, 420]
    ys2 = [340, 370, 400, 430]
    for y in ys2:
        draw_line(xs2[0], y, xs2[-1], y)
    for x in xs2:
        draw_line(x, ys2[0], x, ys2[-1])
    for ri, row in enumerate([["Item", "Qty", "Note"], ["Chalk", "10", "Box"], ["Pen", "05", "Red"]]):
        for ci, val in enumerate(row):
            draw_text(xs2[ci] + 15, ys2[ri] + 19, val)

    writer = PdfWriter()
    page = writer.add_blank_page(width=w_pt, height=h_pt)
    font_dict = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font_dict)}),
    })
    stream = DecodedStreamObject()
    stream.set_data("\n".join(ops).encode("latin1"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    with out_path.open("wb") as f:
        writer.write(f)


def _make_stitched_scan_pdf_with_hidden_ocr(out_path: Path) -> None:
    top_img = Image.new("RGB", (400, 400), (255, 255, 255))
    bot_img = Image.new("RGB", (400, 400), (240, 240, 240))

    def _xobj(writer: PdfWriter, pil_im: Image.Image):
        s = DecodedStreamObject()
        s.set_data(pil_im.tobytes())
        s[NameObject("/Type")] = NameObject("/XObject")
        s[NameObject("/Subtype")] = NameObject("/Image")
        s[NameObject("/Width")] = NumberObject(pil_im.width)
        s[NameObject("/Height")] = NumberObject(pil_im.height)
        s[NameObject("/ColorSpace")] = NameObject("/DeviceRGB")
        s[NameObject("/BitsPerComponent")] = NumberObject(8)
        return writer._add_object(s)

    writer = PdfWriter()
    page = writer.add_blank_page(width=400, height=800)
    im1, im2 = _xobj(writer, top_img), _xobj(writer, bot_img)
    font_dict = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/XObject"): DictionaryObject({NameObject("/Im1"): im1, NameObject("/Im2"): im2}),
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font_dict)}),
    })
    content = (
        "q 400 0 0 400 0 400 cm /Im1 Do Q\n"
        "q 400 0 0 400 0 0 cm /Im2 Do Q\n"
        "BT 3 Tr /F1 12 Tf 40 700 Td (Hidden OCR Overlay Text 1234567890) Tj ET\n"
    )
    stream = DecodedStreamObject()
    stream.set_data(content.encode("latin1"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    with out_path.open("wb") as f:
        writer.write(f)


class TestV02CoreAndGuards(unittest.TestCase):
    def test_01_borderless_cross_validate_blocks_three_alignment_counterexamples(self) -> None:
        """精准覆盖结构检查构造的三个无框线交叉验证反例 + 正例放行。"""
        pts = np.zeros((4, 2), dtype=np.float32)

        def _boxes_from_grid(grid: list[list[str]]) -> list[OcrBox]:
            out: list[OcrBox] = []
            for r, row in enumerate(grid):
                for c, val in enumerate(row):
                    if val:
                        out.append(OcrBox(val, val, 0.99, pts, c * 50, r * 30, c * 50 + 40, r * 30 + 20, c * 50 + 20, r * 30 + 10))
            return out

        # 反例 1：32x4 表格交换相邻两行的某列内容 -> 绝不判为完全一致！
        coord_32 = [[f"序号{r}", f"代号甲{r:02d}", "A类" if r % 2 == 0 else "B类", f"分组{(r % 6) + 1}"] for r in range(32)]
        sla_swap = [list(row) for row in coord_32]
        sla_swap[10][1], sla_swap[11][1] = sla_swap[11][1], sla_swap[10][1]
        _, warn1, err1, conflicts1 = cross_validate_borderless(sla_swap, [], coord_32, _boxes_from_grid(coord_32))
        self.assertIsNotNone(err1, "32x4 交换相邻两行某列内容必须检出结构错位！")
        self.assertIn((10, 1), conflicts1)
        self.assertIn((11, 1), conflicts1)

        # 反例 2：将非空单元格移动到相邻空白格 -> 检出空位错位，绝不静默放行！
        coord_sparse = [[f"条目{r}", "90" if r % 2 == 0 else "", "85" if r % 2 == 1 else "", "正常"] for r in range(20)]
        sla_shift = [list(row) for row in coord_sparse]
        sla_shift[4][2] = sla_shift[4][1]
        sla_shift[4][1] = ""
        _, warn2, err2, conflicts2 = cross_validate_borderless(sla_shift, [], coord_sparse, _boxes_from_grid(coord_sparse))
        self.assertIsNotNone(err2, "非空单元格移动到相邻空白格必须报结构异常！")
        self.assertIn((4, 1), conflicts2)
        self.assertIn((4, 2), conflicts2)

        # 反例 3：存在较长表头时，将两条独立记录合并并打乱顺序 -> 绝不误判为合理折行！
        coord_rec = [
            ["示例机构2026年度春季分组信息登记汇总表头", "编号字段名称", "类别标签", "所属分组名称"],
            ["测试员甲", "001001", "A类", "分组1"],
            ["测试员乙", "001002", "B类", "分组2"],
            ["测试员丙", "001003", "A类", "分组3"],
        ]
        sla_bad_merge = [
            ["示例机构2026年度春季分组信息登记汇总表头", "编号字段名称", "类别标签", "所属分组名称"],
            # 把第 2、3 条独立记录合并且打乱顺序！
            ["测试员乙测试员甲", "001002001001", "B类A类", "分组2分组1"],
            ["测试员丙", "001003", "A类", "分组3"],
        ]
        _, _, err3, _ = cross_validate_borderless(sla_bad_merge, [], coord_rec, _boxes_from_grid(coord_rec))
        self.assertIsNotNone(err3, "合并两条独立记录并打乱顺序绝不能误判为合理折行！")

        # 正例：真正合理的单列自动折行（仅第 3 列折行，其余列续行为空，且严格保序）-> 放行并给温和提示
        coord_wrap = [
            ["代号", "角色", "任务说明", "位置编号"],
            ["测试员甲", "角色A", "负责常规排期", "区域301"],
            ["", "", "与季度汇总整理", ""],
            ["测试员乙", "角色B", "基础台账维护", "区域302"],
        ]
        sla_wrap = [
            ["代号", "角色", "任务说明", "位置编号"],
            ["测试员甲", "角色A", "负责常规排期与季度汇总整理", "区域301"],
            ["测试员乙", "角色B", "基础台账维护", "区域302"],
        ]
        chosen, warn_w, err_w, _ = cross_validate_borderless(sla_wrap, [], coord_wrap, _boxes_from_grid(coord_wrap))
        self.assertEqual(chosen, "slanet")
        self.assertIsNone(err_w)
        self.assertTrue(any("multiline" in w for w in warn_w))

    def test_02_atomic_non_overwrite_concurrency_and_cell_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "user_existing.xlsx"
            target.write_bytes(b"IMPORTANT_USER_FILE_CONTENT")
            orig_sha = _sha256(target)
            foreign_tmp = root / "user_existing.tmp.xlsx"
            foreign_tmp.write_bytes(b"FOREIGN_TMP_DO_NOT_DELETE")
            tmp_sha = _sha256(foreign_tmp)

            doc = TableDocument(rows_n=2, cols_n=2, grid=[["编号", "代号"], ["00102", "测试员甲"]])
            # 拒绝非法字符
            with self.assertRaises(InvalidCellContentError):
                doc.edit_cell(1, 1, "测试员甲\n测试员乙")
            with self.assertRaises(InvalidCellContentError):
                doc.edit_cell(1, 1, "测试员甲\tA类")

            # 独占导出不覆盖已有文件
            with self.assertRaises(FileExistsError):
                export_table_xlsx(doc, target)
            self.assertEqual(_sha256(target), orig_sha)
            self.assertEqual(_sha256(foreign_tmp), tmp_sha)

            # 6 线程并发导出仅 1 成功
            race = root / "race.xlsx"
            res_list: list[str] = []
            lock = threading.Lock()
            bar = threading.Barrier(6)

            def _run(i: int) -> None:
                d = TableDocument(rows_n=1, cols_n=1, grid=[[f"00{i}"]])
                bar.wait()
                try:
                    export_table_xlsx(d, race)
                    with lock:
                        res_list.append("OK")
                except FileExistsError:
                    with lock:
                        res_list.append("EXISTS")

            ts = [threading.Thread(target=_run, args=(i,)) for i in range(6)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            self.assertEqual(res_list.count("OK"), 1)
            self.assertEqual(res_list.count("EXISTS"), 5)

            # 正常导出并回读校验 '@' 纯文本与前导零
            good_out = root / "out.xlsx"
            export_table_xlsx(doc, good_out)
            rb_grid, rb_merges, all_text = read_back_xlsx(good_out)
            self.assertEqual(rb_grid, [["编号", "代号"], ["00102", "测试员甲"]])
            self.assertEqual(rb_merges, [])
            self.assertTrue(all_text)

            # 独立运行目录不冲突 & 文本独占写
            d1 = allocate_unique_run_dir(root / "runs", prefix="t")
            d2 = allocate_unique_run_dir(root / "runs", prefix="t")
            self.assertNotEqual(d1, d2)
            j = d1 / "a.json"
            write_text_exclusive(j, "{}")
            with self.assertRaises(FileExistsError):
                write_text_exclusive(j, "{}")

    def test_03_native_pdf_merges_multi_table_and_stitched_scan_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p1 = root / "merged_two_tables.pdf"
            _make_native_merged_two_tables_pdf(p1)
            doc = try_extract_native_pdf_table(p1, page_index=0)
            self.assertIsNotNone(doc)
            assert doc is not None
            self.assertEqual((doc.rows_n, doc.cols_n), (5, 4))
            self.assertIn((0, 0, 0, 3), doc.merges)
            self.assertIn((2, 0, 4, 0), doc.merges)
            self.assertEqual(doc.detected_table_count, 2)
            self.assertTrue(any("multiple_tables_on_page" in w for w in doc.structural_warnings))
            self.assertEqual(doc.grid[2][1], "001")
            self.assertTrue(all(c.confidence is None for c in doc.cells))

            # 双图拼接+隐藏 3 Tr 文字层必须安全回退视觉，同时 load_source_image 完整渲染整页 400x800
            p2 = root / "stitched_scan_hidden.pdf"
            _make_stitched_scan_pdf_with_hidden_ocr(p2)
            self.assertIsNone(try_extract_native_pdf_table(p2, page_index=0))
            loaded = load_source_image(p2, page_index=0)
            # 渲染后的纵横比应接近 400:800 (1:2)，绝不会丢掉下半页！
            h, w = loaded.image_bgr.shape[:2]
            self.assertAlmostEqual(h / max(w, 1), 2.0, delta=0.1)

    def test_04_friendly_chinese_messages_hide_internal_codes(self) -> None:
        codes = [
            "bottom_edge_cropped_near_text(ext_px=47,med_rh=58.0)",
            "orphaned_aligned_row_below_table(boxes=2)",
            "header_declared_count_mismatch(declared=10,actual=8)",
            "borderless_structure_disagreement(slanet=34x4,coord=33x4)",
            "multiple_tables_on_page(count=2,showing=1)",
            "recovered_missing_bottom_border(ext_px=54,walls=8)",
        ]
        msgs = friendly_structural_messages_zh(codes)
        self.assertEqual(len(msgs), len(codes))
        for m in msgs:
            self.assertTrue(any("\u4e00" <= ch <= "\u9fff" for ch in m))
            for forbidden in ("slanet", "opencv", "coord", "orphaned", "borderless", "med_rh"):
                self.assertNotIn(forbidden, m.lower())

    def test_05_wired_mild_bottom_edge_downgrades_while_real_crop_and_multi_errors_stay_severe(self) -> None:
        """轻微贴边且结构完整降为提醒可复制；真实截断/漏行/人数不符/多重问题仍报严重异常并展示全部原因。"""
        pts = np.zeros((4, 2), dtype=np.float32)

        def _box(txt: str, x0: float, y0: float, x1: float, y1: float) -> OcrBox:
            return OcrBox(txt, txt, 0.99, pts, x0, y0, x1, y1, 0.5 * (x0 + x1), 0.5 * (y0 + y1))

        def _make_topo(ys: list[int], *, recovery_warnings=None, structural_errors=None) -> WiredGridTopology:
            xs = [10, 110, 210, 310]
            h, w = ys[-1] + 2, 330
            zeros = np.zeros((h, w), dtype=np.uint8)
            cells = [(r, c, r, c) for r in range(len(ys) - 1) for c in range(len(xs) - 1)]
            return WiredGridTopology(
                table_bbox=[xs[0], ys[0], xs[-1], ys[-1]],
                raw_component_bbox=[xs[0], ys[0], xs[-1], ys[-1]],
                xs=xs,
                ys=ys,
                cells=cells,
                merges=[],
                h_mask=zeros,
                v_mask=zeros,
                recovery_warnings=list(recovery_warnings or []),
                structural_errors=list(structural_errors or []),
            )

        grid = [
            ["序号", "代号", "分值"],
            ["001", "示例甲", "95"],
            ["002", "示例乙", "88"],
        ]

        # 1) 轻微贴边且结构完整：底边在 h-2，末行行高正常 40px，文字距底边 3px (>1px)，无其他异常 -> 降为 warning
        ys_ok = [10, 50, 90, 130]
        h_ok = 132
        bgr_ok = np.full((h_ok, 330, 3), 255, dtype=np.uint8)
        items_mild = [
            _box("序号", 20, 20, 70, 40),
            _box("代号", 120, 20, 170, 40),
            _box("分值", 220, 20, 270, 40),
            _box("001", 20, 60, 70, 80),
            _box("示例甲", 120, 60, 180, 80),
            _box("95", 220, 60, 260, 80),
            _box("002", 20, 108, 70, 129),
            _box("示例乙", 120, 108, 180, 129),
            _box("88", 220, 108, 260, 129),
        ]
        warn_mild, err_mild = verify_full_page_integrity(bgr_ok, _make_topo(ys_ok), grid, items_mild, [])
        self.assertIsNone(err_mild, "轻微贴边且结构完整应降为非阻断提示")
        self.assertTrue(any("table_bottom_touches_image_edge" in w for w in warn_mild))
        mild_doc = TableDocument(rows_n=3, cols_n=3, grid=grid, structural_warnings=warn_mild, structural_error=err_mild)
        self.assertFalse(mild_doc.is_severely_broken)

        # 2) 真实截断情形 A：文字紧切最底像素 (h - y1 <= 1.0) -> 仍为严重异常
        items_clipped = list(items_mild[:-1]) + [_box("88", 220, 108, 260, 131.5)]
        _, err_clip = verify_full_page_integrity(bgr_ok, _make_topo(ys_ok), grid, items_clipped, [])
        self.assertIsNotNone(err_clip)
        self.assertIn("table_bottom_touches_image_edge", err_clip or "")
        # 完整底线 + 行高正常时，即使 OCR 框贴到图底，也只提醒。
        closed = bgr_ok.copy()
        closed[ys_ok[-1], 10:311] = 0
        warn, err = verify_full_page_integrity(closed, _make_topo(ys_ok), grid, items_clipped, [])
        self.assertIsNone(err)
        self.assertTrue(any("table_bottom_touches_image_edge" in w for w in warn))

        # 3) 真实截断情形 B：末行高度明显不足 (<0.72 * med_rh) -> 仍为严重异常
        ys_short = [10, 50, 90, 114]  # med_rh=40, last_rh=24 < 28.8
        bgr_short = np.full((116, 330, 3), 255, dtype=np.uint8)
        items_short = list(items_mild[:6]) + [_box("002", 20, 96, 70, 113.5)]
        _, err_short = verify_full_page_integrity(bgr_short, _make_topo(ys_short), grid, items_short, [])
        self.assertIsNotNone(err_short)

        # 4) 多重严重问题（表头声明人数不符 + 表外漏行 + 贴边）-> 全部原因保留并转为独立中文说明
        grid_mismatch = [
            ["示例名单（共5人）", "", ""],
            ["序号", "代号", "分值"],
            ["001", "示例甲", "95"],
            ["002", "示例乙", "88"],
        ]
        ys_multi = [10, 50, 90, 130, 170]
        bgr_multi = np.full((220, 330, 3), 255, dtype=np.uint8)
        topo_multi = _make_topo(
            ys_multi,
            structural_errors=["bottom_edge_cropped_near_text(ext_px=20,med_rh=40.0)"],
        )
        items_multi = [
            _box("示例名单（共5人）", 20, 20, 180, 40),
            _box("序号", 20, 60, 70, 80),
            _box("代号", 120, 60, 170, 80),
            _box("分值", 220, 60, 270, 80),
            _box("001", 20, 100, 70, 120),
            _box("示例甲", 120, 100, 180, 120),
            _box("95", 220, 100, 260, 120),
            _box("002", 20, 140, 70, 160),
            _box("示例乙", 120, 140, 180, 160),
            _box("88", 220, 140, 260, 160),
            # 表底遗漏对齐数据行
            _box("003", 20, 185, 70, 205),
            _box("示例丙", 120, 185, 180, 205),
        ]
        # 模拟表外文字墨迹，避免空白测试背景被当成浅水印。
        bgr_multi[190:195, 26:60] = 0
        bgr_multi[190:195, 126:170] = 0
        _, err_multi = verify_full_page_integrity(bgr_multi, topo_multi, grid_mismatch, items_multi, [])
        self.assertIsNotNone(err_multi)
        assert err_multi is not None
        self.assertIn("bottom_edge_cropped_near_text", err_multi)
        self.assertIn("orphaned_aligned_row_below_table", err_multi)
        self.assertIn("header_declared_count_mismatch", err_multi)
        zh_msgs = friendly_structural_messages_zh([err_multi])
        self.assertEqual(len(zh_msgs), 3)

    def test_06_table_document_usable_table_and_uncertain_restore(self) -> None:
        """空表/全空白表不视为可用表；修改并恢复疑点单元格后正确还原疑点标记。"""
        empty_0 = TableDocument(rows_n=0, cols_n=0, grid=[])
        blank_2x2 = TableDocument(rows_n=2, cols_n=2, grid=[["", "  "], ["", ""]])
        self.assertFalse(empty_0.has_usable_table)
        self.assertFalse(blank_2x2.has_usable_table)

        cell = TableCell(r0=1, c0=1, text="甲项", raw_text="甲项", confidence=0.6, uncertain=False)
        doc = TableDocument(rows_n=2, cols_n=2, grid=[["列1", "列2"], ["001", "甲项"]], cells=[cell])
        # 模拟构造后再标疑点（如外部标黄）
        cell.uncertain = True
        self.assertTrue(doc.has_usable_table)
        self.assertEqual(doc.uncertain_cell_count, 1)

        doc.edit_cell(1, 1, "已修改")
        self.assertFalse(cell.uncertain)
        self.assertEqual(doc.uncertain_cell_count, 0)

        doc.reset_cell(1, 1)
        self.assertEqual(doc.grid[1][1], "甲项")
        self.assertTrue(cell.uncertain)
        self.assertEqual(doc.uncertain_cell_count, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
