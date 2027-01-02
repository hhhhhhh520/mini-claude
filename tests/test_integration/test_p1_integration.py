"""Integration tests for P1 features (UserProfileManager + SessionManager)."""

import gc
import os
import shutil
import tempfile

import pytest

from mini_claude.utils.profile import UserProfileManager
from mini_claude.utils.session import SessionManager


# ========== UserProfileManager Integration Tests ==========


class TestUserProfileManagerIntegration:
    """Tests for UserProfileManager integration with REPL - 8 test cases."""

    @pytest.fixture
    def temp_profile_path(self):
        """Create a temporary profile path for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield os.path.join(tmpdir, "profile.json")

    @pytest.fixture
    def profile_manager(self, temp_profile_path):
        """Create a UserProfileManager with temporary path."""
        return UserProfileManager(profile_path=temp_profile_path)

    def test_profile_loaded_on_startup(self, profile_manager):
        """Test that profile is loaded on startup."""
        # This simulates REPL initialization
        profile = profile_manager.load_profile()
        assert profile is not None
        assert profile.preferred_model == "deepseek-chat"

    def test_profile_saved_on_exit(self, profile_manager):
        """Test that profile is saved on exit."""
        profile = profile_manager.load_profile()
        profile.preferred_model = "gpt-4"
        profile_manager.save_profile(profile)

        # Verify persistence
        new_manager = UserProfileManager(profile_path=profile_manager._profile_path)
        loaded = new_manager.load_profile()
        assert loaded.preferred_model == "gpt-4"

    def test_recent_projects_updated_on_task(self, profile_manager):
        """Test that recent projects are updated when working on tasks."""
        profile_manager.load_profile()

        # Simulate working on a project
        project_path = "/path/to/project"
        profile_manager.add_recent_project(project_path)

        # Verify project is recorded
        projects = profile_manager.get_recent_projects()
        assert len(projects) == 1
        assert project_path in projects[0] or "project" in projects[0]

    def test_common_workflows_recorded(self, profile_manager):
        """Test that common workflows are recorded."""
        profile_manager.load_profile()

        # Simulate workflow execution
        workflow = "create-react-app"
        profile_manager.add_common_workflow(workflow)

        workflows = profile_manager.get_common_workflows()
        assert workflow in workflows

    def test_custom_prompts_management(self, profile_manager):
        """Test custom prompts add/get/remove."""
        profile_manager.load_profile()

        # Add custom prompt
        profile_manager.add_custom_prompt("review", "Review this code for security issues")

        # Get custom prompt
        prompt = profile_manager.get_custom_prompt("review")
        assert prompt == "Review this code for security issues"

        # Remove custom prompt
        result = profile_manager.remove_custom_prompt("review")
        assert result is True

        # Verify removed
        prompt = profile_manager.get_custom_prompt("review")
        assert prompt is None

    def test_profile_preferences_persist(self, profile_manager):
        """Test that preferences persist across sessions."""
        profile_manager.load_profile()
        profile_manager.update_preference("preferred_model", "claude-3-opus")
        profile_manager.update_preference("preferred_language", "en-US")

        # Create new manager to simulate new session
        new_manager = UserProfileManager(profile_path=profile_manager._profile_path)
        assert new_manager.get_preference("preferred_model") == "claude-3-opus"
        assert new_manager.get_preference("preferred_language") == "en-US"

    def test_profile_command_view(self, profile_manager):
        """Test viewing profile via /profile command."""
        profile_manager.load_profile()
        profile_manager.update_preference("preferred_model", "test-model")

        # Verify we can access all profile data
        profile = profile_manager.load_profile()
        assert profile.preferred_model == "test-model"
        assert hasattr(profile, "recent_projects")
        assert hasattr(profile, "common_workflows")
        assert hasattr(profile, "custom_prompts")

    def test_profile_command_edit(self, profile_manager):
        """Test editing profile via /profile command."""
        profile_manager.load_profile()

        # Simulate /profile edit command
        profile_manager.update_preference("preferred_language", "ja-JP")

        # Verify change
        assert profile_manager.get_preference("preferred_language") == "ja-JP"


# ========== End-to-End Integration Tests ==========


class TestEndToEndIntegration:
    """End-to-end integration tests - 4 test cases."""

    @pytest.fixture
    def temp_dir(self):
        """Create a temporary directory for testing."""
        tmpdir = tempfile.mkdtemp()
        yield tmpdir
        gc.collect()
        try:
            shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception:
            pass

    def test_full_profile_workflow(self, temp_dir):
        """Test complete profile workflow from startup to shutdown."""
        profile_path = os.path.join(temp_dir, "profile.json")

        # Simulate startup - load profile
        manager = UserProfileManager(profile_path=profile_path)
        profile = manager.load_profile()
        assert profile is not None

        # Simulate working on tasks
        manager.add_recent_project("/project/workspace")
        manager.add_common_workflow("web-development")

        # Simulate customizing preferences
        manager.update_preference("preferred_model", "claude-3-opus")

        # Simulate exit - profile auto-saved
        profile = manager.load_profile()
        assert profile.preferred_model == "claude-3-opus"

        # Verify persistence across sessions
        new_manager = UserProfileManager(profile_path=profile_path)
        loaded = new_manager.load_profile()
        assert loaded.preferred_model == "claude-3-opus"
        assert len(loaded.recent_projects) == 1
        assert "web-development" in loaded.common_workflows

    def test_integration_with_session_persistence(self, temp_dir):
        """Test that sessions persist correctly with all features."""
        db_path = os.path.join(temp_dir, "sessions.db")
        profile_path = os.path.join(temp_dir, "profile.json")

        # Initialize managers
        session_manager = SessionManager(db_path)
        profile_manager = UserProfileManager(profile_path=profile_path)

        # Create session
        messages = [
            {"role": "user", "content": "Create a web app"},
            {"role": "assistant", "content": "I'll help you create a web app."},
        ]
        session_manager.save_session("web-session", messages)

        # Update profile
        profile_manager.load_profile()
        profile_manager.add_recent_project(temp_dir)

        # Verify session persistence
        loaded, summary = session_manager.load_session("web-session")
        assert loaded is not None
        assert len(loaded) == 2

        # Verify profile persistence
        projects = profile_manager.get_recent_projects()
        assert len(projects) >= 1
