"""
截图输出路径白名单（``_validate_output_path``）安全测试。

覆盖：
- 未指定路径 → 落到 ``~/Pictures/screenshot_<ts>.png``
- 控制字符 / 空字节 → 拒绝
- 系统目录（``C:\\Windows`` 等）→ 拒绝
- 白名单根内（用户目录 / 临时目录）→ 放行

已知待收紧项（用 xfail 钉住，被问时可指着说清边界）：
``_allowed_output_roots()`` 把 ``os.getcwd()`` 也算作允许根，
因此**服务进程从哪个目录启动，那个目录就成了可写截图的目录**。
这是有意的折中（截图是"生成用户可见资产"，不是沙箱内的危险操作），
但它意味着以 ``C:\\Windows\\System32`` 为 cwd 启动时，该目录会被放行。
下面用 xfail 记录当前行为；收紧方向见测试末尾注释。
"""

from __future__ import annotations

import os
import tempfile

import pytest

from app.services import screenshot


@pytest.fixture
def allowed_root(tmp_path, monkeypatch):
    """把白名单收敛到一个干净目录，避免受真实 ~ / cwd / 沙箱根干扰。"""
    root = tmp_path / "allowed"
    root.mkdir()
    monkeypatch.setattr(screenshot, "_allowed_output_roots", lambda: (str(root),))
    return root


class TestValidateOutputPath:
    def test_default_path_goes_to_pictures(self):
        """不传路径时落到 ~/Pictures/screenshot_<ts>.png。"""
        out = screenshot._validate_output_path(None)
        assert out.endswith(".png")
        assert os.path.basename(os.path.dirname(out)) == "Pictures"
        assert os.path.basename(out).startswith("screenshot_")

    def test_blank_path_treated_as_default(self):
        out = screenshot._validate_output_path("   ")
        assert os.path.basename(os.path.dirname(out)) == "Pictures"

    def test_rejects_control_characters(self, allowed_root):
        with pytest.raises(ValueError, match="控制字符"):
            screenshot._validate_output_path(str(allowed_root / "a\x00b.png"))

    def test_rejects_newline(self, allowed_root):
        with pytest.raises(ValueError, match="控制字符"):
            screenshot._validate_output_path(str(allowed_root / "a\nb.png"))

    def test_allows_inside_whitelist(self, allowed_root):
        target = allowed_root / "shot.png"
        assert screenshot._validate_output_path(str(target)) == os.path.realpath(str(target))

    def test_allows_whitelist_root_itself(self, allowed_root):
        assert screenshot._validate_output_path(str(allowed_root)) == os.path.realpath(
            str(allowed_root)
        )

    def test_rejects_outside_whitelist(self, allowed_root):
        outside = allowed_root.parent / "elsewhere" / "x.png"
        with pytest.raises(ValueError, match="越出允许目录"):
            screenshot._validate_output_path(str(outside))

    def test_rejects_windows_system_dir(self, allowed_root):
        with pytest.raises(ValueError, match="越出允许目录"):
            screenshot._validate_output_path(r"C:\Windows\System32\shot.png")

    def test_rejects_posix_system_dir(self, allowed_root):
        with pytest.raises(ValueError, match="越出允许目录"):
            screenshot._validate_output_path("/etc/evil.png")


class TestAllowedOutputRoots:
    def test_includes_user_home(self):
        roots = screenshot._allowed_output_roots()
        assert os.path.realpath(os.path.expanduser("~")) in roots

    def test_includes_temp_dir(self):
        roots = screenshot._allowed_output_roots()
        assert os.path.realpath(tempfile.gettempdir()) in roots

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "已知待收紧项：os.getcwd() 被无条件加入白名单，"
            "服务从任意目录启动即可向该目录写截图。"
            "收紧方向：去掉 cwd，改为只允许 ~ / 沙箱根 / 临时目录 + 显式配置的 "
            "SCREENSHOT_ALLOWED_ROOTS；收紧后本用例应转为通过（改删 xfail）。"
        ),
    )
    def test_cwd_should_not_be_an_allowed_root(self):
        roots = screenshot._allowed_output_roots()
        assert os.path.realpath(os.getcwd()) not in roots
