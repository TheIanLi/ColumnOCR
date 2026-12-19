# SPDX-License-Identifier: GPL-3.0-only
"""列摘 v0.2 自动整表识别引擎与表格数据模型。"""

from .engine import TableRecognitionEngine, TaskCancelledError
from .types import (
    InvalidCellContentError,
    TableCell,
    TableDocument,
    allocate_unique_run_dir,
    export_table_xlsx,
    friendly_structural_messages_zh,
    read_back_xlsx,
    write_bytes_exclusive,
    write_text_exclusive,
)

__all__ = [
    "InvalidCellContentError",
    "TableCell",
    "TableDocument",
    "TableRecognitionEngine",
    "TaskCancelledError",
    "allocate_unique_run_dir",
    "export_table_xlsx",
    "friendly_structural_messages_zh",
    "read_back_xlsx",
    "write_bytes_exclusive",
    "write_text_exclusive",
]
