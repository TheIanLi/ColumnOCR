# SPDX-License-Identifier: MIT
"""可编辑整表数据模型、安全剪贴板纯文本格式化、原子防覆盖 Excel 导出与中文提示映射。"""

from __future__ import annotations

import copy
import datetime
import io
import os
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Optional

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from ..ocr_engine import clean_cell_text

_FORMULA_PREFIXES = ("=", "+", "-", "@")
_HEADER_HINT_WORDS = {"姓名", "序号", "学号", "编号", "工号", "性别", "班级", "部门", "课程编号", "课程名称", "组别", "项目"}


class InvalidCellContentError(ValueError):
    """单元格写入包含换行符或制表符等破坏行列结构的非法字符时抛出。"""


def write_bytes_exclusive(out_path: Path, data: bytes) -> Path:
    """使用 O_CREAT|O_EXCL 原子独占创建新文件，绝不覆盖已有文件，不删外来临时文件。"""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(out_path), flags, 0o644)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        return out_path
    except Exception:
        try:
            out_path.unlink()
        except OSError:
            pass
        raise


def write_text_exclusive(out_path: Path, text: str, encoding: str = "utf-8") -> Path:
    return write_bytes_exclusive(out_path, text.encode(encoding))


def allocate_unique_run_dir(base_dir: Path, prefix: str = "run") -> Path:
    """原子创建独立输出子目录，避免多次运行冲突覆盖。"""
    base_dir = Path(base_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    pid = os.getpid()
    for seq in range(1, 10000):
        candidate = base_dir / f"{prefix}_{ts}_{pid}_{seq:03d}"
        try:
            os.mkdir(candidate, 0o755)
            return candidate
        except FileExistsError:
            continue
    raise RuntimeError(f"无法在 {base_dir} 下分配独立运行目录")


@dataclass
class TableCell:
    r0: int
    c0: int
    rowspan: int = 1
    colspan: int = 1
    text: str = ""
    raw_text: str = ""
    confidence: Optional[float] = None
    bbox: Optional[list[int]] = None  # 原图坐标系 [x0, y0, x1, y1]
    uncertain: bool = False
    reasons: list[str] = field(default_factory=list)
    source: str = "ocr"  # "ocr" | "native_pdf" | "empty"
    edited: bool = False
    _initial_uncertain: Optional[bool] = field(default=None, repr=False, compare=False)


@dataclass
class TableDocument:
    """面向 GUI 与导出的可编辑整表文档对象。"""

    rows_n: int
    cols_n: int
    grid: list[list[str]]
    merges: list[tuple[int, int, int, int]] = field(default_factory=list)  # (r0, c0, r1, c1) 含端点
    cells: list[TableCell] = field(default_factory=list)
    table_bbox: Optional[list[int]] = None
    structural_warnings: list[str] = field(default_factory=list)
    structural_error: Optional[str] = None
    elapsed_sec: float = 0.0
    route_used: str = ""
    detected_table_count: int = 1
    meta: dict[str, Any] = field(default_factory=dict)

    # 原始快照（只读留底，用于恢复原值与判断是否有未保存修改）
    original_grid: list[list[str]] = field(default_factory=list)
    _saved_grid_snapshot: list[list[str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.original_grid:
            self.original_grid = copy.deepcopy(self.grid)
        if not self._saved_grid_snapshot:
            self._saved_grid_snapshot = copy.deepcopy(self.grid)

    @property
    def has_usable_table(self) -> bool:
        """仅当存在有效行列且至少包含一个非空单元格时返回 True。"""
        if self.rows_n <= 0 or self.cols_n <= 0 or not self.grid:
            return False
        return any(bool(str(v).strip()) for row in self.grid for v in row)

    @property
    def is_severely_broken(self) -> bool:
        """仅当确实无法形成可靠表格或存在明显结构损坏时返回 True。"""
        if self.rows_n <= 0 or self.cols_n <= 0:
            return True
        if not self.structural_error:
            return False
        # 空表、裁切截断、明显漏行/错列、人数不符均视为严重结构异常
        return True

    @property
    def uncertain_cells(self) -> list[TableCell]:
        return [c for c in self.cells if c.uncertain and not c.edited]

    @property
    def uncertain_cell_count(self) -> int:
        return len(self.uncertain_cells)

    def get_cell(self, r: int, c: int) -> Optional[TableCell]:
        for cell in self.cells:
            if cell.r0 <= r <= cell.r0 + cell.rowspan - 1 and cell.c0 <= c <= cell.c0 + cell.colspan - 1:
                return cell
        return None

    def edit_cell(self, r: int, c: int, new_text: str) -> None:
        """原地编辑单元格；严禁 CR/LF/Tab 破坏表格行列结构。"""
        if r < 0 or r >= self.rows_n or c < 0 or c >= self.cols_n:
            raise IndexError(f"单元格坐标越界: ({r}, {c})")
        if any(ch in new_text for ch in ("\r", "\n", "\t")):
            raise InvalidCellContentError("单元格内容不能包含换行符或制表符，请保持单格纯文本。")

        self.grid[r][c] = new_text
        cell = self.get_cell(r, c)
        if cell is not None and cell.r0 == r and cell.c0 == c:
            if cell._initial_uncertain is None:
                cell._initial_uncertain = cell.uncertain
            cell.text = new_text
            cell.edited = (new_text != self.original_grid[r][c])
            if cell.edited:
                cell.uncertain = False
            else:
                cell.uncertain = bool(cell._initial_uncertain)

    def reset_cell(self, r: int, c: int) -> str:
        orig = self.original_grid[r][c]
        self.grid[r][c] = orig
        cell = self.get_cell(r, c)
        if cell is not None and cell.r0 == r and cell.c0 == c:
            if cell._initial_uncertain is None:
                cell._initial_uncertain = cell.uncertain
            cell.text = orig
            cell.edited = False
            cell.uncertain = bool(cell._initial_uncertain)
        return orig

    def restore_cell_state(
        self,
        r: int,
        c: int,
        text: str,
        *,
        uncertain: bool,
        edited: bool,
    ) -> None:
        """供撤销/重做精确恢复单元格文本、编辑标记与原始疑点状态。"""
        if r < 0 or r >= self.rows_n or c < 0 or c >= self.cols_n:
            raise IndexError(f"单元格坐标越界: ({r}, {c})")
        if any(ch in text for ch in ("\r", "\n", "\t")):
            raise InvalidCellContentError("单元格内容不能包含换行符或制表符，请保持单格纯文本。")
        self.grid[r][c] = text
        cell = self.get_cell(r, c)
        if cell is not None and cell.r0 == r and cell.c0 == c:
            if cell._initial_uncertain is None:
                cell._initial_uncertain = cell.uncertain
            cell.text = text
            cell.edited = bool(edited)
            cell.uncertain = bool(uncertain)

    def mark_saved(self) -> None:
        self._saved_grid_snapshot = copy.deepcopy(self.grid)

    def has_unsaved_edits(self) -> bool:
        return self.grid != self._saved_grid_snapshot

    def detect_likely_data_start_row(self) -> int:
        """仅用于向用户提供「仅复制数据（从第 N 行起）」快捷选项，绝不自动删行。"""
        if self.rows_n <= 1:
            return 0
        start = 0
        # 若第 0 行是跨整表或跨多列的合并标题行
        if any(r0 == 0 and c0 == 0 and c1 >= max(1, self.cols_n - 2) for r0, c0, _r1, c1 in self.merges):
            start = 1
        # 若下一行含典型列头关键词（如 姓名/序号/学号/性别）
        if start < self.rows_n - 1:
            row_words = {re.sub(r"\s+", "", v) for v in self.grid[start] if v}
            if row_words & _HEADER_HINT_WORDS:
                start += 1
        return start if start < self.rows_n else 0

    def find_formula_prefix_cells(
        self, r0: int, c0: int, r1: int, c1: int
    ) -> list[tuple[int, int, str]]:
        """返回指定矩形范围内以 =/+/-/@ 开头的单元格，用于粘贴前风险提示（不篡改原文）。"""
        hits: list[tuple[int, int, str]] = []
        for r in range(max(0, r0), min(self.rows_n - 1, r1) + 1):
            for c in range(max(0, c0), min(self.cols_n - 1, c1) + 1):
                val = self.grid[r][c]
                if val and val.startswith(_FORMULA_PREFIXES):
                    hits.append((r, c, val))
        return hits

    def format_column_text(self, col_idx: int, start_row: int = 0) -> tuple[str, int, list[tuple[int, int, str]]]:
        """按标准 Windows CRLF 竖向纯文本导出单列，完整保留顺序、重名、前导零与空白位。"""
        if col_idx < 0 or col_idx >= self.cols_n:
            raise IndexError(f"列号越界: {col_idx}")
        sr = max(0, min(start_row, self.rows_n))
        lines = [self.grid[r][col_idx] for r in range(sr, self.rows_n)]
        formulas = self.find_formula_prefix_cells(sr, col_idx, self.rows_n - 1, col_idx)
        return "\r\n".join(lines), len(lines), formulas

    def format_range_tsv(
        self, r0: int, c0: int, r1: int, c1: int
    ) -> tuple[str, int, int, list[tuple[int, int, str]]]:
        """导出任意连续矩形区域或整表的标准 TSV+CRLF 文本，可直接粘贴至 Excel / WPS。"""
        rr0, rr1 = max(0, min(r0, r1)), min(self.rows_n - 1, max(r0, r1))
        cc0, cc1 = max(0, min(c0, c1)), min(self.cols_n - 1, max(c0, c1))
        out_lines: list[str] = []
        for r in range(rr0, rr1 + 1):
            row_cells = [self.grid[r][c] for c in range(cc0, cc1 + 1)]
            out_lines.append("\t".join(row_cells))
        formulas = self.find_formula_prefix_cells(rr0, cc0, rr1, cc1)
        return "\r\n".join(out_lines), (rr1 - rr0 + 1), (cc1 - cc0 + 1), formulas

    def export_xlsx(self, out_path: Path, highlight_uncertain: bool = True) -> dict[str, Any]:
        info = export_table_xlsx(self, out_path, highlight_uncertain=highlight_uncertain)
        self.mark_saved()
        return info


class _SimpleHtmlTableParser(HTMLParser):
    """解析 HTML <table> 为二维矩阵与合并跨度。"""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[tuple[int, int, str]]] = []
        self._in_tr = False
        self._in_cell = False
        self._cur_row: list[tuple[int, int, str]] = []
        self._cur_rs = 1
        self._cur_cs = 1
        self._cur_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t == "tr":
            self._in_tr = True
            self._cur_row = []
        elif t in ("td", "th") and self._in_tr:
            self._in_cell = True
            self._cur_buf = []
            amap = {k.lower(): (v or "") for k, v in attrs}
            try:
                self._cur_rs = max(1, int(amap.get("rowspan", "1")))
            except ValueError:
                self._cur_rs = 1
            try:
                self._cur_cs = max(1, int(amap.get("colspan", "1")))
            except ValueError:
                self._cur_cs = 1

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th") and self._in_cell:
            self._in_cell = False
            self._cur_row.append((self._cur_rs, self._cur_cs, clean_cell_text("".join(self._cur_buf))))
        elif t == "tr" and self._in_tr:
            self._in_tr = False
            if self._cur_row:
                self.rows.append(self._cur_row)

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cur_buf.append(data)


def parse_html_table_to_grid(
    html: str,
) -> tuple[list[list[str]], list[tuple[int, int, int, int]], list[TableCell]]:
    parser = _SimpleHtmlTableParser()
    parser.feed(html or "")
    if not parser.rows:
        return [], [], []

    occupied: dict[tuple[int, int], bool] = {}
    placed: list[TableCell] = []
    max_r = 0
    max_c = 0

    for r_idx, row_cells in enumerate(parser.rows):
        c_idx = 0
        for rs, cs, txt in row_cells:
            while occupied.get((r_idx, c_idx), False):
                c_idx += 1
            for rr in range(r_idx, r_idx + rs):
                for cc in range(c_idx, c_idx + cs):
                    occupied[(rr, cc)] = True
            placed.append(
                TableCell(
                    r0=r_idx,
                    c0=c_idx,
                    rowspan=rs,
                    colspan=cs,
                    text=txt,
                    raw_text=txt,
                    confidence=None,
                    uncertain=bool(txt),
                    reasons=["confidence_unknown"] if txt else [],
                    source="ocr" if txt else "empty",
                )
            )
            max_r = max(max_r, r_idx + rs)
            max_c = max(max_c, c_idx + cs)
            c_idx += cs

    grid = [["" for _ in range(max_c)] for _ in range(max_r)]
    merges: list[tuple[int, int, int, int]] = []
    for cell in placed:
        grid[cell.r0][cell.c0] = cell.text
        if cell.rowspan > 1 or cell.colspan > 1:
            merges.append((cell.r0, cell.c0, cell.r0 + cell.rowspan - 1, cell.c0 + cell.colspan - 1))

    return grid, sorted(set(merges)), placed


def export_table_xlsx(
    doc: TableDocument,
    out_path: Path,
    highlight_uncertain: bool = True,
) -> dict[str, Any]:
    """以纯文本 '@' 格式原子导出整张表格为全新 .xlsx 文件（绝不覆盖已有文件）。"""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "识别结果"

    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    yellow_fill = PatternFill(start_color="FEF9C3", end_color="FEF9C3", fill_type="solid")
    header_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")

    uncertain_pos = {(c.r0, c.c0) for c in doc.uncertain_cells}
    formula_cells: list[str] = []

    for r_idx, row in enumerate(doc.grid):
        for c_idx, val in enumerate(row):
            cell = ws.cell(row=r_idx + 1, column=c_idx + 1)
            txt = "" if val is None else str(val)
            cell.value = txt
            cell.data_type = "s"
            cell.number_format = "@"
            cell.border = border
            cell.alignment = Alignment(vertical="center", horizontal="left", wrap_text=False)
            if txt.startswith(_FORMULA_PREFIXES):
                formula_cells.append(f"{get_column_letter(c_idx + 1)}{r_idx + 1}")
            if highlight_uncertain and (r_idx, c_idx) in uncertain_pos:
                cell.fill = yellow_fill
            elif r_idx == 0:
                cell.fill = header_fill
                cell.font = Font(bold=True)

    applied_merges = 0
    for r0, c0, r1, c1 in doc.merges:
        if 0 <= r0 <= r1 < doc.rows_n and 0 <= c0 <= c1 < doc.cols_n:
            try:
                ws.merge_cells(
                    start_row=r0 + 1,
                    start_column=c0 + 1,
                    end_row=r1 + 1,
                    end_column=c1 + 1,
                )
                applied_merges += 1
            except ValueError:
                pass

    for c_idx in range(doc.cols_n):
        max_len = 4
        for r_idx in range(doc.rows_n):
            v = doc.grid[r_idx][c_idx]
            w_est = sum(2 if ord(ch) > 127 else 1 for ch in v)
            max_len = max(max_len, min(w_est, 28))
        ws.column_dimensions[get_column_letter(c_idx + 1)].width = max(8, max_len + 3)

    buf = io.BytesIO()
    wb.save(buf)
    wb.close()

    write_bytes_exclusive(out_path, buf.getvalue())
    return {
        "path": str(out_path),
        "rows": doc.rows_n,
        "cols": doc.cols_n,
        "merges_applied": applied_merges,
        "formula_prefix_cells": formula_cells,
    }


def read_back_xlsx(xlsx_path: Path) -> tuple[list[list[str]], list[tuple[int, int, int, int]], bool]:
    """回读导出的 .xlsx，校验网格内容、合并区域及纯文本 '@' 格式。"""
    wb = openpyxl.load_workbook(xlsx_path, data_only=False)
    try:
        ws = wb.active
        merges: list[tuple[int, int, int, int]] = []
        slave_coords: set[tuple[int, int]] = set()
        for mr in ws.merged_cells.ranges:
            r0, c0, r1, c1 = mr.min_row - 1, mr.min_col - 1, mr.max_row - 1, mr.max_col - 1
            merges.append((r0, c0, r1, c1))
            for rr in range(r0, r1 + 1):
                for cc in range(c0, c1 + 1):
                    if (rr, cc) != (r0, c0):
                        slave_coords.add((rr, cc))
        merges.sort()

        grid: list[list[str]] = []
        all_plain_text = True
        for r in range(ws.max_row):
            row_vals: list[str] = []
            for c in range(ws.max_column):
                cell = ws.cell(r + 1, c + 1)
                if (r, c) in slave_coords:
                    row_vals.append("")
                else:
                    v = cell.value
                    row_vals.append("" if v is None else str(v))
                    if cell.number_format != "@":
                        all_plain_text = False
            grid.append(row_vals)
        return grid, merges, all_plain_text
    finally:
        wb.close()


def friendly_structural_messages_zh(codes: list[str]) -> list[str]:
    """将内部结构告警/异常码转换为普通办公人员一眼可读的中文说明（绝不泄露内部英文标识）。"""
    out: list[str] = []
    seen: set[str] = set()
    for raw in codes:
        for part in str(raw).split(";"):
            code = part.strip()
            if not code:
                continue
            msg = _translate_single_code(code)
            if msg and msg not in seen:
                seen.add(msg)
                out.append(msg)
    return out


def _translate_single_code(code: str) -> str:
    if code.startswith("bottom_edge_cropped_near_text"):
        return "图片底部紧贴最后一行文字，可能存在裁切或漏字，请核对末行或重新拍摄/扫描"
    if code.startswith("table_bottom_touches_image_edge"):
        return "表格底部贴近图片边缘，请核对末行内容是否完整"
    if code.startswith("top_edge_cropped_near_text"):
        return "图片顶部紧贴表格首行，可能存在裁切，请核对首行内容"
    if code.startswith("orphaned_aligned_row_below_table"):
        return "表格底部下方仍有疑似遗漏的数据行，请核对末行或使用「手动框选」重新提取"
    if code.startswith("orphaned_aligned_row_above_table"):
        return "表格顶部上方仍有疑似遗漏的数据行，请核对首行或使用「手动框选」"
    if code.startswith("orphaned_aligned_col_left_of_table"):
        return "表格左侧边缘外存在疑似遗漏的列，请检查是否缺少外框线或改用「手动框选」"
    if code.startswith("orphaned_aligned_col_right_of_table"):
        return "表格右侧边缘外存在疑似遗漏的列，请检查是否缺少外框线或改用「手动框选」"
    if code.startswith("oversized_row_with_stacked_rows"):
        return "检测到表格内部横线缺失导致多行合并，请检查对应行是否漏切或使用「手动框选」"
    if code.startswith("header_declared_count_mismatch"):
        m = re.search(r"declared=(\d+),actual=(\d+)", code)
        if m:
            return f"标题标注共 {m.group(1)} 行，当前识别出 {m.group(2)} 行，请核对是否有漏行或多行"
        return "标题标注总人数与实际识别行数不一致，请检查是否漏行"
    if code.startswith("borderless_structure_disagreement"):
        return "无框线表格行列结构存在明显歧义，建议对照原图核对或使用「手动框选」"
    if code.startswith("borderless_cell_alignment_disagreement"):
        return "无框线表格单元格对齐存在明显错位风险，建议对照原图核对或使用「手动框选」"
    if code.startswith("borderless_local_cell_conflicts"):
        return "无框线表格个别单元格位置存在轻微分歧，已在浅黄色格子标出，建议核对"
    if code.startswith("slanet_text_loss") or code.startswith("wired_grid_text_loss"):
        return "识别结果缺失了部分画面文字，可能存在漏行或错列，请对照原图核对"
    if code.startswith("no_ocr_text") or code.startswith("borderless_no_valid_table"):
        return "未在当前画面中识别到有效表格，请确认图片清晰或改用「手动框选」"
    if code.startswith("multiple_tables_on_page"):
        m = re.search(r"count=(\d+)", code)
        cnt = m.group(1) if m else "多"
        return f"当前页面检测到 {cnt} 张表格，已自动显示主表格；如需提取其他表格请点击「手动框选」"
    if code.startswith("recovered_missing_"):
        return "表格部分外框线缺失，已自动补全对应行列，请重点核对边缘内容"
    if code.startswith("recovered_broken_internal_hline") or code.startswith("broken_internal_"):
        return "检测到表格内部存在断线，已尽量保留原始行列结构，建议对照原图复核"
    if code.startswith("text_boxes_straddling_grid_lines"):
        return "部分文字跨越了表格框线，建议核对相邻单元格内容归属"
    if code.startswith("borderless_explainable_"):
        return "无框线表格存在多行折行或跨列表头，已按原样还原，建议核对对应行"
    return "表格结构存在异常，请对照左侧原图检查或尝试「手动框选」"
