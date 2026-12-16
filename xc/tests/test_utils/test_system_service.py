"""app/domain/shared_services/system_service 测试。"""

from __future__ import annotations

import sys
from unittest.mock import MagicMock, patch

import pytest

from app.domain.shared_services.system_service import SystemService, get_system_service


@pytest.fixture
def service():
    return SystemService()


# ---------------------------------------------------------------------------
# __init__
# ---------------------------------------------------------------------------


class TestSystemServiceInit:
    def test_init(self, service):
        assert service.app_name == "XCAGI"
        assert service.app_path is not None


# ---------------------------------------------------------------------------
# get_startup_config
# ---------------------------------------------------------------------------


class TestGetStartupConfig:
    def test_non_windows_platform(self, service, monkeypatch):
        monkeypatch.setattr(sys, "platform", "darwin")
        result = service.get_startup_config()
        assert result["enabled"] is False
        assert result["platform"] == "darwin"
        assert "不支持" in result["message"]

    def test_windows_platform_not_configured(self, service, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        mock_winreg = MagicMock()
        mock_key = MagicMock()
        mock_winreg.OpenKey.return_value = mock_key
        mock_winreg.QueryValueEx.side_effect = FileNotFoundError("not found")
        mock_winreg.HKEY_CURRENT_USER = MagicMock()
        mock_winreg.KEY_READ = MagicMock()
        with patch.dict("sys.modules", {"winreg": mock_winreg}):
            result = service.get_startup_config()
            assert result["enabled"] is False
            assert result["platform"] == "windows"

    def test_windows_platform_configured(self, service, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        mock_winreg = MagicMock()
        mock_key = MagicMock()
        mock_winreg.OpenKey.return_value = mock_key
        mock_winreg.QueryValueEx.return_value = ("C:\\path\\to\\app.exe", "REG_SZ")
        mock_winreg.HKEY_CURRENT_USER = MagicMock()
        mock_winreg.KEY_READ = MagicMock()
        with patch.dict("sys.modules", {"winreg": mock_winreg}):
            result = service.get_startup_config()
            assert result["enabled"] is True
            assert result["platform"] == "windows"

    def test_windows_registry_error(self, service, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        mock_winreg = MagicMock()
        mock_winreg.OpenKey.side_effect = OSError("registry error")
        mock_winreg.HKEY_CURRENT_USER = MagicMock()
        mock_winreg.KEY_READ = MagicMock()
        with patch.dict("sys.modules", {"winreg": mock_winreg}):
            result = service.get_startup_config()
            assert result["enabled"] is False
            assert "message" in result

    def test_general_exception(self, service, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        with patch.dict("sys.modules", {}):
            # No winreg module available
            result = service.get_startup_config()
            assert result["enabled"] is False


# ---------------------------------------------------------------------------
# enable_startup
# ---------------------------------------------------------------------------


class TestEnableStartup:
    def test_non_windows_platform(self, service, monkeypatch):
        monkeypatch.setattr(sys, "platform", "darwin")
        result = service.enable_startup()
        assert result["success"] is False
        assert "不支持" in result["message"]

    def test_windows_platform_success(self, service, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        mock_winreg = MagicMock()
        mock_key = MagicMock()
        mock_winreg.OpenKey.return_value = mock_key
        mock_winreg.HKEY_CURRENT_USER = MagicMock()
        mock_winreg.KEY_WRITE = MagicMock()
        mock_winreg.REG_SZ = MagicMock()
        with patch.dict("sys.modules", {"winreg": mock_winreg}):
            result = service.enable_startup()
            assert result["success"] is True

    def test_windows_platform_error(self, service, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        mock_winreg = MagicMock()
        mock_winreg.OpenKey.side_effect = PermissionError("access denied")
        mock_winreg.HKEY_CURRENT_USER = MagicMock()
        mock_winreg.KEY_WRITE = MagicMock()
        with patch.dict("sys.modules", {"winreg": mock_winreg}):
            result = service.enable_startup()
            assert result["success"] is False


# ---------------------------------------------------------------------------
# disable_startup
# ---------------------------------------------------------------------------


class TestDisableStartup:
    def test_non_windows_platform(self, service, monkeypatch):
        monkeypatch.setattr(sys, "platform", "darwin")
        result = service.disable_startup()
        assert result["success"] is False

    def test_windows_platform_success(self, service, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        mock_winreg = MagicMock()
        mock_key = MagicMock()
        mock_winreg.OpenKey.return_value = mock_key
        mock_winreg.HKEY_CURRENT_USER = MagicMock()
        mock_winreg.KEY_WRITE = MagicMock()
        with patch.dict("sys.modules", {"winreg": mock_winreg}):
            result = service.disable_startup()
            assert result["success"] is True

    def test_windows_not_enabled(self, service, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        mock_winreg = MagicMock()
        mock_key = MagicMock()
        mock_winreg.OpenKey.return_value = mock_key
        mock_winreg.DeleteValue.side_effect = FileNotFoundError("not found")
        mock_winreg.HKEY_CURRENT_USER = MagicMock()
        mock_winreg.KEY_WRITE = MagicMock()
        with patch.dict("sys.modules", {"winreg": mock_winreg}):
            result = service.disable_startup()
            assert result["success"] is True
            assert "原本" in result["message"]

    def test_windows_error(self, service, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        mock_winreg = MagicMock()
        mock_winreg.OpenKey.side_effect = OSError("error")
        mock_winreg.HKEY_CURRENT_USER = MagicMock()
        mock_winreg.KEY_WRITE = MagicMock()
        with patch.dict("sys.modules", {"winreg": mock_winreg}):
            result = service.disable_startup()
            assert result["success"] is False


# ---------------------------------------------------------------------------
# get_system_info
# ---------------------------------------------------------------------------


class TestGetSystemInfo:
    def test_returns_system_info(self, service):
        result = service.get_system_info()
        assert "platform" in result
        assert "python_version" in result
        assert "app_path" in result
        assert "working_directory" in result
        assert "executable" in result

    def test_exception_returns_error(self, service, monkeypatch):
        with patch("os.getcwd", side_effect=FileNotFoundError("working directory removed")):
            result = service.get_system_info()
            assert "message" in result


# ---------------------------------------------------------------------------
# get_printer_config
# ---------------------------------------------------------------------------


class TestPrinterService:
    def test_printer_success(self, service):
        with patch("app.domain.shared_services.printer_service.PrinterService") as factory:
            printer = factory.return_value
            printer.list_printers.return_value = ["Printer1", "Printer2"]
            printer.get_default_printer.return_value = "Printer1"
            assert service.get_printer_config() == {
                "success": True,
                "printers": ["Printer1", "Printer2"],
                "default_printer": "Printer1",
            }
            assert service.set_default_printer("Printer2")["success"]
            printer.set_default_printer.assert_called_once_with("Printer2")

    @pytest.mark.parametrize("missing", [True, False])
    def test_unavailable_printer(self, service, missing):
        name = "app.domain.shared_services.printer_service"
        with patch.dict("sys.modules", {name: None} if missing else {}):
            if missing:
                assert not service.get_printer_config()["success"]
                assert not service.set_default_printer("Printer1")["success"]
                return
            with patch(name + ".PrinterService") as factory:
                printer = factory.return_value
                printer.list_printers.side_effect = OSError("printer unavailable")
                printer.set_default_printer.side_effect = OSError("printer unavailable")
                assert service.get_printer_config()["printers"] == []
                assert not service.set_default_printer("Printer1")["success"]


class TestGetSystemService:
    def test_returns_instance(self):
        service = get_system_service()
        assert isinstance(service, SystemService)
