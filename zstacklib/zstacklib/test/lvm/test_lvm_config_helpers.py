"""Render the production SharedBlock LVM config without accessing a host."""
import difflib
import logging
import numbers
import os
import re
import shutil
import subprocess
import tempfile
import unittest

from test_lock_recovery_helpers import Mock, identity, load_definitions


class SharedBlockLvmConfigTest(unittest.TestCase):
    def setUp(self):
        self.files = {}
        self.linux = Mock()
        self.linux.retry = lambda *args, **kwargs: identity
        self.linux.read_file.side_effect = self.files.get
        self.linux.write_file.side_effect = self.write_file
        self.linux.get_hostname.return_value = 'test-host'
        self.bash = Mock()
        # lvmconfig --type default for a build with notify-dbus enabled.
        self.bash.bash_errorout.return_value = '''global {
    notify_dbus=1
    use_lvmlockd=0
    use_lvmetad=0
    # lvmlockctl_kill_command=""
}
local {
    host_id=0
}
activation {
    udev_rules=1
    udev_sync=1
}
devices {
    filter=[ "a|.*|" ]
}
'''
        self.changed = Mock()
        self.filter_config = Mock(side_effect=self.apply_filter)
        self.ns = load_definitions('lvm.py', {'get_lvm_default_config', 'config_lvm', 'config_block_vg_on_lease_loss'},
            dict(linux=self.linux, bash=self.bash, re=re, os=Mock(wraps=os, chmod=Mock()), difflib=difflib,
                 logger=logging.getLogger(__name__), shell=Mock(),
                 backup_lvm_config=Mock(), config_lvm_filter=self.filter_config,
                 modify_sanlock_config=Mock(), report_config_changed=self.changed,
                 BLOCK_VG_SCRIPT='/usr/local/zstack/block.sh',
                 LVM_CONFIG_TMP_FILE='/etc/lvm/zstack.conf',
                 LVM_CONFIG_FILE='/etc/lvm/lvm.conf',
                 LVM_LOCAL_CONFIG_FILE='/etc/lvm/lvmlocal.conf'))

    def write_file(self, path, content, **kwargs):
        self.files[path] = content

    def apply_filter(self, files, preserve_disks):
        self.assertEqual(['zstack.conf'], files)
        self.assertEqual(['/dev/mapper/mpatha'], preserve_disks)
        path = '/etc/lvm/zstack.conf'
        self.files[path] = self.files[path].replace(
            'filter=[ "a|.*|" ]', 'filter=[ "a|/dev/mapper/mpatha|", "r|.*|" ]')

    def configure(self, os_type='rhel', enable_lvmetad=True):
        self.ns['config_lvm'](36, ['/dev/mapper/mpatha'], 'vg-uuid', 'host-uuid',
                              40, os_type, enable_lvmetad)

    def test_rendered_configs_disable_dbus_and_preserve_host_and_device_settings(self):
        self.configure()
        for path in ('/etc/lvm/lvm.conf', '/etc/lvm/lvmlocal.conf'):
            rendered = self.files[path]
            self.assertIn('notify_dbus=0', rendered)
            self.assertNotIn('notify_dbus=1', rendered)
            self.assertIn('use_lvmlockd=1', rendered)
            self.assertIn('use_lvmetad=1', rendered)
            self.assertIn('host_id=36', rendered)
            self.assertIn('filter=[ "a|/dev/mapper/mpatha|", "r|.*|" ]', rendered)
        self.changed.assert_called_once_with()

    def test_reconnect_keeps_dbus_disabled_without_reporting_another_change(self):
        self.configure()
        saved = dict(self.files)
        self.changed.reset_mock()
        self.configure()
        self.assertEqual(saved, self.files)
        self.assertIn('notify_dbus=0', self.files['/etc/lvm/lvm.conf'])
        self.changed.assert_not_called()

    def test_debian_configuration_still_disables_udev_and_optional_lvmetad(self):
        self.configure(os_type='debian', enable_lvmetad=False)
        rendered = self.files['/etc/lvm/lvmlocal.conf']
        for setting in ('notify_dbus=0', 'udev_rules=0', 'udev_sync=0', 'use_lvmetad=0'):
            self.assertIn(setting, rendered)

    def test_devices_file_default_does_not_override_shared_lun_filter(self):
        self.bash.bash_errorout.return_value = self.bash.bash_errorout.return_value.replace(
            'devices {', 'devices {\n    use_devicesfile=1')
        self.configure()
        for path in ('/etc/lvm/lvm.conf', '/etc/lvm/lvmlocal.conf'):
            rendered = self.files[path]
            self.assertIn('use_devicesfile=0', rendered)
            self.assertNotIn('use_devicesfile=1', rendered)
            self.assertIn('filter=[ "a|/dev/mapper/mpatha|", "r|.*|" ]', rendered)

    def test_reconnect_keeps_devices_file_disabled_without_rewriting_configs(self):
        self.bash.bash_errorout.return_value = self.bash.bash_errorout.return_value.replace(
            'devices {', 'devices {\n    use_devicesfile=1')
        self.configure()
        saved = dict(self.files)
        self.changed.reset_mock()
        self.configure()
        self.assertEqual(saved, self.files)
        self.assertIn('use_devicesfile=0', self.files['/etc/lvm/lvmlocal.conf'])
        self.changed.assert_not_called()

    def test_older_lvm_does_not_gain_an_unsupported_devices_file_setting(self):
        self.configure()
        for path in ('/etc/lvm/lvm.conf', '/etc/lvm/lvmlocal.conf'):
            self.assertNotIn('use_devicesfile', self.files[path])
            self.assertIn('use_lvmlockd=1', self.files[path])


    def test_takeover_wait_is_configurable_and_unchanged_by_default(self):
        for value, expected in [(None, 1), (0, 1), (60, 60), ('60', 60)]:
            self.ns['modify_sanlock_config'].reset_mock()
            self.ns['config_lvm'](36, ['/dev/mapper/mpatha'], 'vg-uuid', 'host-uuid', 40, 'rhel', True, value)
            self.ns['modify_sanlock_config'].assert_any_call('watchdog_fire_timeout', expected)

    def test_volumes_are_blocked_on_lease_loss_only_if_enabled(self):
        self.configure()
        self.assertIn('lvmlockctl_kill_command=""', self.files['/etc/lvm/lvmlocal.conf'])
        self.assertNotIn('/usr/local/zstack/block.sh', self.files)

        self.ns['config_lvm'](36, ['/dev/mapper/mpatha'], 'vg-uuid', 'host-uuid', 40, 'rhel', True,
                              block_vg_on_lease_loss=True)
        self.assertIn('lvmlockctl_kill_command="/usr/local/zstack/block.sh"', self.files['/etc/lvm/lvmlocal.conf'])
        self.assertIn('/usr/local/zstack/block.sh', self.files)
        self.ns['os'].chmod.assert_called_once_with('/usr/local/zstack/block.sh', 0o755)

    def run_block_script(self, wipe_result):
        self.ns['config_block_vg_on_lease_loss'](True)
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        calls = os.path.join(directory, 'calls')
        commands = {
            'dmsetup': """if [ "$1" = ls ]; then printf 'my--vg-vol1\\t(253:1)\\nmy--vg-vol2\\t(253:2)\\nmy--vg-lvmlock\\t(253:0)\\nother-vol\\t(253:3)\\n'
else echo "$1 ${!#}" >> %s; [ "${!#}" = my--vg-vol1 ] && exit %d; exit 0; fi""" % (calls, wipe_result),
            'logger': 'true'}
        for name, body in commands.items():
            with open(os.path.join(directory, name), 'w') as f:
                f.write('#!/bin/bash\n' + body + '\n')
            os.chmod(os.path.join(directory, name), 0o755)
        script = os.path.join(directory, 'block.sh')
        with open(script, 'w') as f:
            f.write(self.files['/usr/local/zstack/block.sh'])
        code = subprocess.call(['bash', script, 'my-vg'], env=dict(os.environ, PATH=directory + ':' + os.environ['PATH']))
        with open(calls) as f:
            return code, f.read().splitlines()

    def test_script_blocks_every_volume_except_the_lock_volume(self):
        self.assertEqual((0, ['wipe_table my--vg-vol1', 'wipe_table my--vg-vol2']), self.run_block_script(0))

    def test_script_fails_if_a_volume_is_not_blocked(self):
        code, calls = self.run_block_script(1)
        self.assertNotEqual(0, code)
        self.assertEqual(2, len(calls))


class WatchdogRuntimeStatusTest(unittest.TestCase):
    def setUp(self):
        self.bash = Mock()
        self.bash.in_bash = identity
        self.ns = load_definitions('sanlock.py', {'get_running_watchdog_fire_timeout', 'validate_requested_watchdog_fire_timeout',
                                    'require_running_watchdog_fire_timeout'},
                                   dict(bash=self.bash, numbers=numbers, logger=logging.getLogger(__name__)))

    def test_running_value_is_reported_only_when_unambiguous(self):
        for rc, output, expected in [
            (0, 'watchdog_fire_timeout=60', 60),
            (0, ' watchdog_fire_timeout = 1 ', 1),
            (0, '', None),
            (0, 'watchdog_fire_timeout=unknown', None),
            (0, 'watchdog_fire_timeout=0', None),
            (0, 'watchdog_fire_timeout=-1', None),
            (0, 'watchdog_fire_timeout=60\nwatchdog_fire_timeout=60', None),
            (0, 'other_setting=1\r\n watchdog_fire_timeout = 60\r\n', 60),
            (0, 'watchdog_fire_timeout=1\nwatchdog_fire_timeout=60', None),
            (1, 'watchdog_fire_timeout=60', None),
        ]:
            self.bash.bash_ro.return_value = (rc, output)
            self.assertEqual(expected, self.ns['get_running_watchdog_fire_timeout']())
        self.bash.bash_ro.side_effect = RuntimeError('status unavailable')
        self.assertIsNone(self.ns['get_running_watchdog_fire_timeout']())


    def test_require_fresh_matching_timeout(self):
        require = self.ns['require_running_watchdog_fire_timeout']
        self.bash.bash_ro.return_value = (0, 'watchdog_fire_timeout=60')
        self.assertEqual(60, require(60))
        for expected in [None, False, True, 0, -1, 301, '60', 60.0]:
            with self.assertRaises(ValueError):
                require(expected)
        for rc, output in [(1, 'watchdog_fire_timeout=60'), (0, ''), (0, 'watchdog_fire_timeout=30'),
                           (0, 'watchdog_fire_timeout=60\nwatchdog_fire_timeout=60')]:
            self.bash.bash_ro.return_value = (rc, output)
            with self.assertRaises(RuntimeError):
                require(60)
        for value in [1, 300]:
            self.bash.bash_ro.return_value = (0, 'watchdog_fire_timeout=%s' % value)
            self.assertEqual(value, require(value))


class LvmlockdOptionalSyslogTest(unittest.TestCase):
    def configure(self, directory, existing):
        self.files = {}
        self.calls = []
        log_path = '/etc/rsyslog.d/lvmlockd.conf'
        if existing:
            self.files[log_path] = 'existing admin configuration'
        fake_os = Mock()
        fake_os.path.join = os.path.join
        fake_os.path.exists.side_effect = lambda path: directory if path == '/etc/rsyslog.d' else path in self.files
        owner = self
        class Stream(object):
            def __init__(self, path): self.path = path
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def write(self, content): owner.files[self.path] = content
            def flush(self): pass
            def fileno(self): return 123
        def open_file(path, mode):
            self.calls.append(path)
            if path == log_path and not directory:
                raise IOError('rsyslog is not installed')
            return Stream(path)
        self.shell = Mock()
        ns = load_definitions('lvm.py', {'config_lvmlockd'}, dict(
            os=fake_os, shell=self.shell, open=open_file,
            get_lvmlockd_service_name=lambda: 'lvmlockd.service',
            LVMLOCKD_LOG_RSYSLOG_PATH=log_path,
            LVMLOCKD_LOG_FILE_PATH='/var/log/lvmlockd/lvmlockd.log'))
        ns['config_lvmlockd'](40)
        self.shell.ShellCmd.assert_called_once_with('systemctl daemon-reload')

    def test_missing_optional_rsyslog_directory_still_prepares_lvmlockd(self):
        self.configure(False, False)
        self.assertEqual([os.path.join('/lib/systemd/system', 'lvmlockd.service')], self.calls)
        self.shell.call.assert_not_called()

    def test_installed_rsyslog_gets_its_configuration(self):
        self.configure(True, False)
        self.assertIn('/etc/rsyslog.d/lvmlockd.conf', self.calls)
        self.assertIn("$programname == 'lvmlockd'", self.files['/etc/rsyslog.d/lvmlockd.conf'])
        self.shell.call.assert_called_once_with('systemctl restart rsyslog', exception=False)

    def test_existing_syslog_configuration_is_preserved(self):
        self.configure(True, True)
        self.assertEqual('existing admin configuration', self.files['/etc/rsyslog.d/lvmlockd.conf'])
        self.shell.call.assert_not_called()


if __name__ == '__main__':
    unittest.main()
