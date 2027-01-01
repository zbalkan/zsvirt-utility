"""Qualify local shared-block startup ordering without accessing storage."""
import ast
import json
import logging
import numbers
import types
import unittest
from pathlib import Path

from test_lock_recovery_helpers import identity, load_definitions


class StorageBoundary(Exception):
    pass


class WatchdogStartupTest(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.effective = None
        self.after_start = 60

        def read_status(*args):
            self.events.append("read")
            return (1, "") if self.effective is None else (0, "watchdog_fire_timeout=%s" % self.effective)

        names = {"get_running_watchdog_fire_timeout", "validate_requested_watchdog_fire_timeout",
                 "require_running_watchdog_fire_timeout"}
        ns = load_definitions("sanlock.py", names, dict(
            bash=types.SimpleNamespace(bash_ro=read_status, in_bash=identity),
            logger=logging.getLogger(__name__), numbers=numbers))
        sanlock = types.SimpleNamespace(**{key: ns[key] for key in names})

        def configure(*args):
            self.events.append("configure")

        def start(*args):
            self.events.append("start")
            self.effective = self.after_start

        def boundary(*args):
            self.events.append("storage-boundary")
            raise StorageBoundary()

        self.target = types.SimpleNamespace(vgs_path_and_wwid={}, create_vg_if_not_found=boundary)
        self.cmd = types.SimpleNamespace(requireWatchdogTimeoutMatch=True, watchdogFireTimeout=60,
            vgUuid="fixture", sharedBlockUuids=[], allSharedBlockUuids=[], hostId=1,
            hostUuid="fixture-host", enableLvmetad=False, blockVolumesOnLeaseLoss=False,
            ioTimeout=40, forceWipe=False, isFirst=False)
        path = Path(__file__).resolve().parents[3] / "kvmagent/kvmagent/plugins/shared_block_plugin.py"
        source = path.read_text(encoding="utf-8")
        probe_marker = "    @kvmagent.replyerror\n    def get_watchdog_timeout(self, req):\n"
        connect_marker = "    @kvmagent.replyerror\n    @lock.file_lock(LOCK_FILE)\n    def do_connect(self, cmd):\n"
        parts = []
        for marker, end in [(probe_marker, "\n    @kvmagent.replyerror"), (connect_marker, "\n    @staticmethod")]:
            assert source.count(marker) == 1
            parts.append(marker + source.split(marker, 1)[1].split(end, 1)[0])
        methods = ast.parse("class Production:\n" + "\n".join(parts)).body[0].body
        for method in methods:
            method.decorator_list = []
        self.agent = dict(AgentRsp=types.SimpleNamespace, ConnectRsp=types.SimpleNamespace,
            sanlock=sanlock, lvm=types.SimpleNamespace(config_lvm=configure, start_lock_service=start),
            kvmagent=types.SimpleNamespace(get_host_os_type=lambda: "fixture"),
            linux=types.SimpleNamespace(get_physical_disk=lambda: []),
            logger=logging.getLogger(__name__), DEFAULT_SANLOCK_LV_SIZE=40,
            jsonobject=types.SimpleNamespace(dumps=lambda rsp: json.dumps(vars(rsp))))
        module = ast.fix_missing_locations(ast.Module(body=methods, type_ignores=[]))
        exec(compile(module, str(path), "exec"), self.agent)

    def probe(self):
        return json.loads(self.agent["get_watchdog_timeout"](self.target, {}))["runningWatchdogFireTimeout"]

    def connect(self):
        self.agent["do_connect"](self.target, self.cmd)

    def test_cold_start(self):
        self.assertIsNone(self.probe())
        with self.assertRaises(StorageBoundary):
            self.connect()
        self.assertEqual(["read", "configure", "start", "read", "storage-boundary"], self.events)
        self.assertEqual(60, self.probe())

    def test_healthy_start(self):
        self.effective = 60
        self.assertEqual(60, self.probe())
        with self.assertRaises(StorageBoundary):
            self.connect()
        self.assertEqual(["read", "configure", "start", "read", "storage-boundary"], self.events)

    def test_missing_poststart_evidence(self):
        self.after_start = None
        with self.assertRaises(RuntimeError):
            self.connect()
        self.assertEqual(["configure", "start", "read"], self.events)

    def test_incompatible_poststart_evidence(self):
        self.after_start = 30
        with self.assertRaises(RuntimeError):
            self.connect()
        self.assertEqual(["configure", "start", "read"], self.events)

    def test_invalid_configuration(self):
        self.cmd.watchdogFireTimeout = 0
        with self.assertRaises(ValueError):
            self.connect()
        self.assertEqual([], self.events)

    def test_legacy_default(self):
        self.cmd.requireWatchdogTimeoutMatch = False
        self.cmd.watchdogFireTimeout = None
        with self.assertRaises(StorageBoundary):
            self.connect()
        self.assertEqual(["configure", "start", "storage-boundary"], self.events)


if __name__ == "__main__":
    unittest.main()
