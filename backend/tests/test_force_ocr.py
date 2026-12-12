"""强制 OCR 的 DOCX 路由语义（Task 1）。

覆盖两件事：
1. ``should_use_pdf_docx_direct`` 的真值表——只有“PDF + 仅 DOCX + 直转已开启
   + 未强制 OCR”四条同时满足时才允许走 exactdoc 直转。格式判定沿用旧实现
   的 set 语义，``["docx", "docx"]`` 仍视为“仅 DOCX”。
2. ``generate_docx(force_ocr=True)`` 必须跳过 exactdoc，直接回退 Markdown →
   DOCX；默认 ``force_ocr=False`` 保持旧的 exactdoc 优先行为。
"""

import inspect
import itertools
import os
import tempfile
import unittest
from unittest import mock

from backend.api.ocr_router import create_task
from backend.models.task import Task
from backend.services import pdf_docx
from backend.services.export_service import ExportService


class ShouldUsePdfDocxDirectTest(unittest.TestCase):
    """纯函数真值表：四条条件全部成立才返回 True。"""

    def test_truth_table(self):
        for is_pdf, formats, enabled, force_ocr in itertools.product(
            (True, False),
            (["docx"], ["docx", "docx"], ["markdown"], ["docx", "markdown"], []),
            (True, False),
            (True, False),
        ):
            expected = (
                is_pdf is True
                and set(formats) == {"docx"}
                and enabled is True
                and force_ocr is False
            )
            with self.subTest(
                is_pdf=is_pdf,
                output_formats=formats,
                direct_enabled=enabled,
                force_ocr=force_ocr,
            ):
                self.assertIs(
                    pdf_docx.should_use_pdf_docx_direct(
                        is_pdf=is_pdf,
                        output_formats=formats,
                        direct_enabled=enabled,
                        force_ocr=force_ocr,
                    ),
                    expected,
                )

    def test_mixed_and_empty_formats_are_rejected(self):
        """只有 DOCX 的格式集合才走直转；其他组合（含空列表）都不走。"""
        for formats in (
            [],
            ["markdown"],
            ["docx", "markdown"],
            ["markdown", "docx"],
        ):
            with self.subTest(output_formats=formats):
                self.assertFalse(
                    pdf_docx.should_use_pdf_docx_direct(
                        is_pdf=True,
                        output_formats=formats,
                        direct_enabled=True,
                        force_ocr=False,
                    )
                )

    def test_duplicate_docx_keeps_legacy_direct_behavior(self):
        """旧实现用 set 判重，``["docx", "docx"]`` 必须继续走直转。"""
        self.assertTrue(
            pdf_docx.should_use_pdf_docx_direct(
                is_pdf=True,
                output_formats=["docx", "docx"],
                direct_enabled=True,
                force_ocr=False,
            )
        )


class GenerateDocxForceOcrTest(unittest.IsolatedAsyncioTestCase):
    """``generate_docx`` 在强制 OCR 时不得调用 exactdoc。"""

    async def test_force_ocr_skips_exactdoc_and_uses_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, "result.docx")
            with mock.patch.object(
                pdf_docx, "try_exactdoc", new_callable=mock.AsyncMock
            ) as try_exactdoc, mock.patch.object(
                ExportService, "md_to_docx", return_value=b"docx"
            ) as md_to_docx:
                try_exactdoc.side_effect = AssertionError(
                    "force_ocr=True 时不允许调用 try_exactdoc"
                )

                result = await pdf_docx.generate_docx(
                    "input.pdf", out_path, "# md", force_ocr=True
                )

                try_exactdoc.assert_not_awaited()
                md_to_docx.assert_called_once_with("# md")
                self.assertEqual(result, "markdown")
                with open(out_path, "rb") as f:
                    self.assertEqual(f.read(), b"docx")

    async def test_force_ocr_true_overrides_enabled(self):
        """即使 enabled=True，force_ocr=True 也阻止 exactdoc。"""
        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, "result.docx")
            with mock.patch.object(
                pdf_docx, "try_exactdoc", new_callable=mock.AsyncMock
            ) as try_exactdoc, mock.patch.object(
                ExportService, "md_to_docx", return_value=b"docx"
            ):
                try_exactdoc.side_effect = AssertionError("不应调用 exactdoc")

                result = await pdf_docx.generate_docx(
                    "input.pdf", out_path, "md", enabled=True, force_ocr=True
                )

                try_exactdoc.assert_not_awaited()
                self.assertEqual(result, "markdown")

    async def test_default_force_ocr_false_uses_exactdoc(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, "result.docx")
            with mock.patch.object(
                pdf_docx, "try_exactdoc", new_callable=mock.AsyncMock
            ) as try_exactdoc, mock.patch.object(
                ExportService, "md_to_docx", return_value=b"docx"
            ) as md_to_docx:
                try_exactdoc.return_value = True

                result = await pdf_docx.generate_docx("input.pdf", out_path, "md")

                try_exactdoc.assert_awaited_once()
                md_to_docx.assert_not_called()
                self.assertEqual(result, "exactdoc")


class ForceOcrTaskPersistenceTest(unittest.TestCase):
    """任务模型和提交表单必须持久化 force_ocr，默认关闭。"""

    def test_task_model_force_ocr_defaults_to_zero(self):
        column = Task.__table__.columns.force_ocr
        self.assertEqual(column.default.arg, 0)

    def test_create_task_form_force_ocr_defaults_to_false_string(self):
        params = inspect.signature(create_task).parameters
        self.assertIn("force_ocr", params)
        # FastAPI 的 Form(...) 参数对象把实际默认值放在 .default 上
        self.assertEqual(params["force_ocr"].default.default, "false")


if __name__ == "__main__":
    unittest.main()
