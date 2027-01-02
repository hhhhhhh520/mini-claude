"""默认工作区：相对路径 ./workspace，按进程启动目录解析为绝对路径。"""

import os

from mini_claude.config.settings import Settings


class TestWorkspaceDefault:
    """workspace_root 默认值与归一化。"""

    def test_default_is_cwd_relative_workspace(self, tmp_path, monkeypatch):
        monkeypatch.delenv("WORKSPACE_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        settings = Settings()
        assert settings.workspace_root == os.path.abspath("./workspace")
        assert "my project" not in settings.workspace_root

    def test_relative_input_resolved_against_cwd(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        settings = Settings(workspace_root="some/dir")
        assert settings.workspace_root == str(tmp_path / "some" / "dir")

    def test_absolute_input_unchanged(self, tmp_path):
        settings = Settings(workspace_root=str(tmp_path))
        assert settings.workspace_root == str(tmp_path)

    def test_tilde_expanded(self):
        settings = Settings(workspace_root="~/ws")
        assert settings.workspace_root == os.path.abspath(os.path.expanduser("~/ws"))
        assert "~" not in settings.workspace_root
