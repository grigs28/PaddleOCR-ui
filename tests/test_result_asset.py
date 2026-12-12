"""结果文件读取的路径限制测试（不依赖数据库/服务）。"""
import os

import pytest
from fastapi import HTTPException

from backend.api.file_router import resolve_result_asset


def test_resolve_allows_file_inside_result(tmp_path):
    d = tmp_path / "doc" / "vlm"
    d.mkdir(parents=True)
    f = d / "structured_content.json"
    f.write_text("{}", encoding="utf-8")
    out = resolve_result_asset(str(tmp_path), "doc/vlm/structured_content.json")
    assert out == os.path.realpath(f)


def test_resolve_blocks_traversal(tmp_path):
    outside = tmp_path.parent / "secret.txt"
    outside.write_text("x", encoding="utf-8")
    with pytest.raises(HTTPException) as exc:
        resolve_result_asset(str(tmp_path), "../secret.txt")
    assert exc.value.status_code == 403


def test_resolve_blocks_unsupported_ext(tmp_path):
    f = tmp_path / "x.exe"
    f.write_bytes(b"MZ")
    with pytest.raises(HTTPException) as exc:
        resolve_result_asset(str(tmp_path), "x.exe")
    assert exc.value.status_code == 400


def test_resolve_missing_file_404(tmp_path):
    with pytest.raises(HTTPException) as exc:
        resolve_result_asset(str(tmp_path), "nope.json")
    assert exc.value.status_code == 404
