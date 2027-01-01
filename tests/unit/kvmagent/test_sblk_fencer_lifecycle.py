"""Execute actual fencing/liveness methods with storage, network and VM effects isolated."""
import ast
import errno
from pathlib import Path
import threading
from types import SimpleNamespace as NS

import pytest


SOURCE = Path(__file__).resolve().parents[3] / 'kvmagent/kvmagent/plugins/ha_plugin.py'


def load_methods(names, namespace):
    tree = ast.parse(SOURCE.read_text(encoding='utf-8'))
    methods = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name in names]
    assert {node.name for node in methods} == set(names)
    exec(compile(ast.Module(body=methods, type_ignores=[]), str(SOURCE), 'exec'), namespace)
    return namespace


def fixture_plugin(no_way=True, network_ok=True, next_generation=1):
    events = []
    logger = NS(**{name: lambda *args: events.append(('log', args))
                   for name in ('debug', 'info', 'warn', 'error')})
    result = NS(no_way=no_way, failed=not no_way, error='probe failure')
    created_reads = []

    def generation(vg):
        created_reads.append(vg)
        return 1 if len(created_reads) == 1 else next_generation

    checker = NS(all_vgs={'vg': object()}, fired_vgs={}, fail_if_no_path=False,
                 get_created_time=generation, write_fencer_heartbeat=lambda: {'vg': result},
                 get_fencer_fire_cnt=lambda vg: 0, inc_fencer_fire_cnt=lambda vg: None,
                 get_vg_fencer_cmd=lambda vg: NS(strategy='Force', storageCheckerTimeout=5),
                 firevg=lambda vg: checker.fired_vgs.update({vg: 1000}))
    plugin = NS(sblk_health_checker=checker, fencer_workers={
        'vg': {'generation': next_generation, 'expected': {'vg'}, 'alive': {'vg'}}},
        fencer_lock=threading.RLock(), fencer_fire_timestamp={}, storage_status={}, sblk_surviving_vms={},
        STORAGE_CONNECTED='Connected', STORAGE_DISCONNECTED='Disconnected')
    env = {'logger': logger, 'time': NS(time=lambda: 1000),
           'thread': NS(AsyncThread=lambda fn: fn),
           'traceback': NS(format_exc=lambda: 'unexpected traceback'),
           'lvm': NS(get_running_vm_root_volume_on_vg=lambda vg: [NS(uuid='vm', pid='1', volumes=[])],
                     remove_partial_lv_dm=lambda vg: None, check_vg_status=lambda *args: (True, '')),
           'shell': NS(run=lambda cmd: events.append(('pause', cmd))),
           'os': NS(stat=lambda path: None), 'errno': errno,
           'linux': NS(read_file=lambda path: None), 'last_multipath_run': 1000,
           'signal_sharedblock_vms': lambda vms, strategy: (events.append(('kill', strategy)) or ['vm'], vms),
           'clean_network_config': lambda uuids: None}
    load_methods(('_get_pid_start_ticks', '_pid_is_gone', 'split_surviving_vms'), env)
    names = ('do_heartbeat_on_sharedblock', 'mark_fencer_dead', 'mark_fencer_alive',
             '_mark_fencer_alive_locked', 'get_alive_fencer_ps_uuids')
    load_methods(names, env)
    for name in names[1:]:
        setattr(plugin, name, lambda *args, _name=name: env[_name](plugin, *args))
    plugin.report_storage_status = lambda *args, **kwargs: events.append(('storage', args))
    plugin.report_self_fencer_triggered = lambda *args: events.append(('fenced', args))
    plugin.report_vms_survived_fencer = lambda *args: events.append(('survived', args))

    def notify(vgs):
        events.append(('notify-ready', plugin.get_alive_fencer_ps_uuids()))
        if not network_ok:
            raise RuntimeError('network down')

    plugin.report_self_fencer_state_changed_to_mn = notify
    return plugin, env, events


@pytest.mark.parametrize('network_ok', [True, False])
def test_two_unknown_channels_revoke_ready_before_notification(network_ok):
    plugin, env, events = fixture_plugin(network_ok=network_ok)
    env['do_heartbeat_on_sharedblock'](plugin, None)
    assert ('notify-ready', []) in events
    assert plugin.get_alive_fencer_ps_uuids() == []
    assert not any(event[0] == 'kill' for event in events)
    assert any(event[0] == 'pause' for event in events) is (not network_ok)
    assert bool(plugin.sblk_health_checker.fired_vgs) is (not network_ok)
    abnormal = [event for event in events if 'stopped abnormally' in str(event)]
    assert not abnormal, abnormal


def test_known_storage_failure_still_uses_target_batch_fencer():
    plugin, env, events = fixture_plugin(no_way=False)
    env['do_heartbeat_on_sharedblock'](plugin, None)
    assert ('kill', 'Force') in events
    assert plugin.get_alive_fencer_ps_uuids() == ['vg']
    assert not any(event[0] in ('pause', 'notify-ready') for event in events)
    assert plugin.sblk_health_checker.fired_vgs


def test_stale_probe_does_not_change_new_worker_generation_or_fence():
    plugin, env, events = fixture_plugin(next_generation=2)
    env['do_heartbeat_on_sharedblock'](plugin, None)
    assert plugin.get_alive_fencer_ps_uuids() == ['vg']
    assert not any(event[0] in ('pause', 'kill', 'notify-ready') for event in events)


def test_recovered_backend_restores_worker_readiness():
    plugin, env, events = fixture_plugin()
    env['do_heartbeat_on_sharedblock'](plugin, None)
    assert plugin.get_alive_fencer_ps_uuids() == []
    plugin.sblk_health_checker.write_fencer_heartbeat = lambda: {'vg': NS(no_way=False, failed=False)}
    env['do_heartbeat_on_sharedblock'](plugin, None)
    assert plugin.get_alive_fencer_ps_uuids() == ['vg']


def test_recovery_after_pause_clears_fired_state_and_retry_timestamp():
    plugin, env, events = fixture_plugin(network_ok=False)
    env['do_heartbeat_on_sharedblock'](plugin, None)
    assert plugin.sblk_health_checker.fired_vgs
    assert plugin.fencer_fire_timestamp
    plugin.sblk_health_checker.write_fencer_heartbeat = lambda: {'vg': NS(no_way=False, failed=False)}
    env['do_heartbeat_on_sharedblock'](plugin, None)
    assert plugin.get_alive_fencer_ps_uuids() == ['vg']
    assert not plugin.sblk_health_checker.fired_vgs
    assert not plugin.fencer_fire_timestamp


@pytest.mark.parametrize('transition', ['recover', 'cancel', 'replace', 'recover-and-fail-again'])
def test_waiting_notification_cannot_pause_a_recovered_or_replaced_vg(transition):
    plugin, env, events = fixture_plugin(network_ok=False)

    def notify(vgs):
        if transition in ('recover', 'recover-and-fail-again'):
            plugin.sblk_health_checker.write_fencer_heartbeat = lambda: {'vg': NS(no_way=False, failed=False)}
            env['do_heartbeat_on_sharedblock'](plugin, None)
            if transition == 'recover-and-fail-again':
                # Record a new outage while keeping its async work queued.
                env['thread'].AsyncThread = lambda fn: lambda *args: None
                plugin.sblk_health_checker.write_fencer_heartbeat = lambda: {'vg': NS(no_way=True, failed=None, error='new outage')}
                env['do_heartbeat_on_sharedblock'](plugin, None)
        elif transition == 'cancel':
            plugin.fencer_workers.pop('vg')
            plugin.sblk_health_checker.all_vgs.clear()
        else:
            plugin.fencer_workers['vg'] = {'generation': 2, 'expected': {'vg'}, 'alive': {'vg'}}
            plugin.sblk_health_checker.get_created_time = lambda vg: 2
        raise RuntimeError('notification timed out after transition')

    plugin.report_self_fencer_state_changed_to_mn = notify
    env['do_heartbeat_on_sharedblock'](plugin, None)
    assert not any(event[0] == 'pause' for event in events)
    assert not plugin.sblk_health_checker.fired_vgs


def test_continuous_unknown_round_does_not_invalidate_pending_protection():
    plugin, env, events = fixture_plugin(network_ok=False)

    def notify(vgs):
        env['thread'].AsyncThread = lambda fn: lambda *args: None
        env['do_heartbeat_on_sharedblock'](plugin, None)
        raise RuntimeError('notification failed, same outage persists')

    plugin.report_self_fencer_state_changed_to_mn = notify
    env['do_heartbeat_on_sharedblock'](plugin, None)
    assert any(event[0] == 'pause' for event in events)


def test_recovery_during_vm_lookup_invalidates_pending_pause():
    plugin, env, events = fixture_plugin(network_ok=False)

    def running_vms(vg):
        plugin.sblk_health_checker.write_fencer_heartbeat = lambda: {'vg': NS(no_way=False, failed=False)}
        env['do_heartbeat_on_sharedblock'](plugin, None)
        return [NS(uuid='vm', pid='1', volumes=[])]

    env['lvm'].get_running_vm_root_volume_on_vg = running_vms
    env['do_heartbeat_on_sharedblock'](plugin, None)
    assert not any(event[0] == 'pause' for event in events)
    assert not plugin.sblk_health_checker.fired_vgs


def proc_stat(start_ticks):
    # Field 22 is the start time. The process name may itself contain spaces and brackets.
    return '4242 (qemu (vm) x) Z ' + ' '.join(['0'] * 18 + [start_ticks, '0'])


def surviving_vm_plugin():
    """A VM that ignores SIGKILL and that later rounds can no longer find by uuid."""
    plugin, env, events = fixture_plugin(no_way=False)
    vm = NS(uuid='stuck', pid='4242', volumes=[])
    state = NS(stat=proc_stat('777'), now=1000)
    env['time'] = NS(time=lambda: state.now)
    env['linux'].read_file = lambda path: state.stat if path == '/proc/4242/stat' else None

    def stat_process(path):
        if state.stat is None:
            raise OSError(errno.ENOENT, 'simulated exit')
    env['os'].stat = stat_process
    env['lvm'].get_running_vm_root_volume_on_vg = lambda vg: [vm]
    env['lvm'].check_vg_status = lambda *args: (False, 'vg failed')
    env['lvm'].drop_vg_lock = lambda vg: events.append(('drop-lock', vg))
    env['lvm'].remove_device_map_for_vg_except = lambda *args: None
    plugin.sblk_health_checker.get_record_vm_device_map = lambda vg: None
    rounds = [([], [vm])]
    env['signal_sharedblock_vms'] = lambda vms, strategy: rounds.pop(0) if rounds else ([], [])
    env['clean_network_config'] = lambda uuids: events.append(('clean-network', uuids))

    def heartbeat():
        env['do_heartbeat_on_sharedblock'](plugin, None)
        state.now += 60
        abnormal = [event for event in events if 'unexpected traceback' in str(event)]
        assert not abnormal, abnormal

    return plugin, state, events, heartbeat


def test_surviving_vm_keeps_fence_incomplete():
    plugin, state, events, heartbeat = surviving_vm_plugin()
    heartbeat()
    heartbeat()
    assert not plugin.sblk_health_checker.fired_vgs
    assert not any(event[0] in ('fenced', 'drop-lock', 'clean-network') for event in events)
    assert events.count(('survived', ('vg', ['stuck']))) == 2


@pytest.mark.parametrize('stat', [None, proc_stat('999')], ids=['exited', 'pid-reused'])
def test_fence_completes_once_surviving_vm_is_gone(stat):
    plugin, state, events, heartbeat = surviving_vm_plugin()
    heartbeat()
    state.stat = stat
    heartbeat()
    assert plugin.sblk_health_checker.fired_vgs
    assert ('fenced', (['vg'], 'stuck')) in events
    assert ('clean-network', ['stuck']) in events
    assert ('drop-lock', 'vg') in events


def test_recovery_forgets_surviving_vm_and_retry_delay():
    plugin, state, events, heartbeat = surviving_vm_plugin()
    heartbeat()
    assert [(vm.uuid, ticks) for vm, ticks in plugin.sblk_surviving_vms['vg']] == [('stuck', '777')]
    assert plugin.fencer_fire_timestamp
    plugin.sblk_health_checker.write_fencer_heartbeat = lambda: {'vg': NS(no_way=False, failed=False)}
    heartbeat()
    assert not plugin.sblk_surviving_vms
    assert not plugin.fencer_fire_timestamp
    assert not any(event[0] in ('fenced', 'clean-network') for event in events)


def test_pid_reused_while_the_signal_is_sent_is_not_a_surviving_vm():
    vm = NS(uuid='stuck', pid='4242', volumes=[])
    env = load_methods(('_get_pid_start_ticks', '_pid_is_gone', 'split_surviving_vms'),
                       {'linux': NS(read_file=lambda path: proc_stat('999')),
                        'os': NS(stat=lambda path: None), 'errno': errno})
    surviving, _ = env['split_surviving_vms']([], [vm], [], {'stuck': '777'})
    assert surviving == [(vm, '777')]
    # the next round compares the pid with the process that was signaled
    assert env['split_surviving_vms'](surviving, [], [], {}) == ([], [vm])


@pytest.mark.parametrize('pid', [None, '', ' '])
def test_vm_without_pid_does_not_abort_the_fence(pid):
    # /proc//stat is the same file as /proc/stat and has another format
    env = load_methods(('_get_pid_start_ticks',), {'linux': NS(read_file=lambda path: 'cpu  1 2 3')})
    assert env['_get_pid_start_ticks'](pid) is None


@pytest.mark.parametrize('config,sent', [({'url': 'http://mn', 'host': 'host-uuid'}, 1), ({'url': None, 'host': 'host-uuid'}, 0)])
def test_surviving_vms_are_reported_to_the_management_node(config, sent):
    posts = []
    env = load_methods(('report_vms_survived_fencer',), {
        'kvmagent': NS(SEND_COMMAND_URL='url', HOST_UUID='host'), 'logger': NS(warn=lambda *args: None),
        'thread': NS(AsyncThread=lambda fn: fn), 'http': NS(json_dump_post=lambda *args: posts.append(args))})
    env['report_vms_survived_fencer'](NS(config=config), 'vg', ['stuck'])
    assert posts == [('http://mn', {'hostUuid': 'host-uuid', 'primaryStorageUuid': 'vg', 'vmUuids': ['stuck']},
                      {'commandpath': '/ha/events/vm-survived-fencer'})] * sent


@pytest.mark.parametrize('name', ['report_vms_survived_fencer', 'report_self_fencer_triggered'])
def test_reports_do_not_block_the_fencer(name):
    started = []
    load_methods((name,), {'thread': NS(AsyncThread=lambda fn: started.append(fn.__name__) or fn)})
    assert started == [name]


@pytest.mark.parametrize('outcome, rounds, expect_complete', [
    ('exit', 1, True),
    ('already-exited', 1, True),
    ('still-running', 1, False),
    ('identity-unavailable', 1, False),
    ('signal-denied', 1, False),
    ('start-time-unavailable', 2, False),
])
def test_force_fencer_completion_requires_confirmed_exit(outcome, rounds, expect_complete):
    """Exercise the real signal selection and heartbeat with isolated effects."""
    import errno
    plugin, env, events = fixture_plugin(no_way=False)
    vm = NS(uuid='vm', pid='4242', volumes=['/dev/vg/volume'])
    state = NS(alive=True, now=1000, inventory=True)
    env['lvm'].get_running_vm_root_volume_on_vg = lambda vg: [vm] if state.inventory else []
    env['lvm'].check_vg_status = lambda *args: (False, 'simulated vg failure')
    env['lvm'].drop_vg_lock = lambda vg: events.append(('drop-lock', vg))
    env['lvm'].remove_device_map_for_vg_except = lambda *args: events.append(('remove-map',))
    env['lvm'].deactive_lv = lambda *args: events.append(('deactivate',))
    env['linux'].linux_lsof = lambda path: ['vm'] if state.alive else []
    env['linux'].read_file = lambda path: proc_stat('777') if state.alive and outcome != 'start-time-unavailable' else None
    plugin.sblk_health_checker.get_record_vm_device_map = lambda vg: None

    def signal_process(pid, sig):
        events.append(('signal', pid))
        if outcome == 'signal-denied':
            raise OSError(errno.EPERM, 'simulated denial')
        if outcome == 'already-exited':
            state.alive = False
            raise OSError(errno.ESRCH, 'simulated exit')
        if outcome == 'exit':
            state.alive = False

    def stat_process(path):
        if not state.alive:
            raise OSError(errno.ENOENT, 'simulated exit')

    env.update(os=NS(kill=signal_process, stat=stat_process),
               signal=NS(SIGKILL=9), errno=errno, host_storage_name='sharedblock',
               _pid_cmdline_has_uuid=lambda *args: outcome != 'identity-unavailable',
               time=NS(time=lambda: state.now, sleep=lambda seconds: setattr(state, 'now', state.now + seconds)))
    load_methods(('signal_sharedblock_vms', 'not_exec_kill_vm'), env)
    for _ in range(rounds):
        env['do_heartbeat_on_sharedblock'](plugin, None)
        assert not any('unexpected traceback' in str(event) or 'stopped abnormally' in str(event)
                       for event in events), events
        state.now += 60
        state.inventory = False
    assert bool(plugin.sblk_health_checker.fired_vgs) == expect_complete
    assert any(event[0] == 'drop-lock' for event in events) == expect_complete


@pytest.mark.parametrize('old_ticks, read_error, process_error, expect_exit', [
    ('777', True, errno.ENOENT, True),
    ('777', True, errno.EACCES, False),
    (None, True, errno.ENOENT, True),
    (None, True, None, False),
    (None, False, None, False),
])
def test_tracked_vm_requires_positive_exit_evidence(old_ticks, read_error, process_error, expect_exit):
    vm = NS(uuid='vm', pid='4242', volumes=[])

    def read_stat(path):
        if read_error:
            raise IOError(errno.EACCES, 'simulated unreadable stat')
        return proc_stat('777')

    def stat_process(path):
        if process_error is not None:
            raise OSError(process_error, 'simulated proc error')

    env = load_methods(('_get_pid_start_ticks', '_pid_is_gone', 'split_surviving_vms'),
                       {'linux': NS(read_file=read_stat), 'os': NS(stat=stat_process), 'errno': errno})
    survivors, exited = env['split_surviving_vms']([(vm, old_ticks)], [], [], {})
    assert exited == ([vm] if expect_exit else [])
    assert survivors == ([] if expect_exit else [(vm, old_ticks)])
