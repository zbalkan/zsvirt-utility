"""Device-free qualification of the existing lock-service startup lifecycle.

Run the production helper with fixture OS responses. These tests describe its
current contract, not a recommendation to restart services during admission.
"""
import logging
import unittest
from unittest.mock import Mock, mock_open

from test_lock_recovery_helpers import identity, load_definitions


class LockServiceAdmissionContractTest(unittest.TestCase):
    def setUp(self):
        self.bash = Mock()
        self.bash.in_bash = identity
        self.bash.bash_r.return_value = 0
        self.linux = Mock()
        self.linux.find_process_by_command.return_value = True
        self.shell = Mock()
        self.shell.ShellCmd.return_value = Mock()
        self.sanlock = Mock()
        self.sanlock.SanlockClientStatusParser.return_value.get_config.return_value = "1"
        self.os = Mock()
        self.os.path.exists.return_value = True
        self.os.path.dirname.return_value = "/fixture"
        self.ns = load_definitions("lvm.py", {"start_lock_service"}, dict(
            bash=self.bash, linux=self.linux, shell=self.shell, sanlock=self.sanlock,
            os=self.os, open=mock_open(), logger=logging.getLogger(__name__),
            LooseVersion=lambda value: tuple(int(part) for part in value.split(".")),
            get_lvm_version=Mock(return_value="fixture"),
            config_lvmlockd=Mock(),
            get_running_lvmlockd_version=Mock(return_value="2.03"),
            get_lvmlockd_version=Mock(return_value="2.03"),
            LvmlockdStatus=Mock(return_value=Mock(failed=False)),
            get_running_sanlock_patch_version=Mock(return_value="2"),
            get_sanlock_patch_version=Mock(return_value="2"),
            get_lvmlockd_service_name=Mock(return_value="lvmlockd"),
            stop_sanlock=Mock(), stop_lvmlockd=Mock(),
            write_lvmlockd_adopt_file=Mock(),
            LVMLOCKD_SOCKET="/fixture/socket",
            LVMLOCKD_LOG_FILE_PATH="/fixture/log",
            LVMLOCKD_LOG_LOGROTATE_PATH="/fixture/logrotate"))
        self.start = self.ns["start_lock_service"]

    def assert_no_restarts(self):
        for name in ("stop_sanlock", "stop_lvmlockd", "write_lvmlockd_adopt_file"):
            self.ns[name].assert_not_called()
        self.linux.rm_file_force.assert_not_called()

    def assert_started(self):
        self.shell.ShellCmd.assert_any_call("timeout 30 systemctl start sanlock")
        self.shell.ShellCmd.assert_any_call("timeout 30 systemctl start lvmlockd")
        self.ns["config_lvmlockd"].assert_called_once_with(40)

    def test_cold_start(self):
        self.ns["get_running_sanlock_patch_version"].return_value = None
        self.ns["get_running_lvmlockd_version"].return_value = None
        self.bash.bash_r.return_value = 1
        self.linux.find_process_by_command.return_value = False
        self.start(40)
        self.assert_no_restarts()
        self.assert_started()

    def test_healthy_running_services(self):
        self.start(40)
        self.assert_no_restarts()
        self.assert_started()

    def test_sanlock_upgrade_can_restart_running_services(self):
        self.ns["get_sanlock_patch_version"].return_value = "3"
        self.start(40)
        self.ns["stop_sanlock"].assert_called_once_with()
        self.ns["stop_lvmlockd"].assert_called_once_with()
        self.ns["write_lvmlockd_adopt_file"].assert_called_once_with()

    def test_lvmlockd_upgrade_can_restart_running_service(self):
        self.ns["get_lvmlockd_version"].return_value = "2.04"
        self.start(40)
        self.ns["stop_sanlock"].assert_not_called()
        self.ns["stop_lvmlockd"].assert_called_once_with()
        self.ns["write_lvmlockd_adopt_file"].assert_called_once_with()

    def test_config_reload_can_restart_running_services(self):
        self.sanlock.SanlockClientStatusParser.return_value.get_config.return_value = "0"
        self.start(40)
        self.ns["stop_sanlock"].assert_called_once_with()
        self.ns["stop_lvmlockd"].assert_called_once_with()

    def test_failed_service_start_is_reported(self):
        self.shell.ShellCmd.return_value.side_effect = RuntimeError("fixture start failed")
        with self.assertRaises(RuntimeError):
            self.start(40)
        self.assert_no_restarts()


if __name__ == "__main__":
    unittest.main()
