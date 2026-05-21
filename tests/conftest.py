"""共享 fixture / Mid-English bilingual comments / 中英双语注释."""
# pytest fixtures shared by all tests in this dir
# 本目录所有测试共用的 pytest fixtures
import io
import pytest
from PIL import Image


def _make_png(color: tuple[int, int, int] = (255, 0, 0), size: tuple[int, int] = (8, 8)) -> bytes:
    """Build a tiny in-memory PNG / 造一张极小的 PNG,用于单测,避免外部素材依赖."""
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def make_png():
    return _make_png


@pytest.fixture
def red_png():
    return _make_png((255, 0, 0))


@pytest.fixture
def blue_png():
    return _make_png((0, 0, 255))
