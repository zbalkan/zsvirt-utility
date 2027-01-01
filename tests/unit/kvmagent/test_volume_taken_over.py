"""A paused or rebooting VM must not continue if another host has taken over one of its volumes."""
import re
import textwrap
from pathlib import Path
from types import SimpleNamespace as NS

import pytest


SOURCE = Path(__file__).resolve().parents[3] / 'kvmagent/kvmagent/plugins/vm_plugin.py'


class KvmError(Exception):
    pass


def load_methods(names, namespace):
    # The module as a whole is Python 2 source, so cut out the methods before parsing them.
    source = SOURCE.read_text(encoding='utf-8')
    for name in names:
        found = re.findall(r'^    def %s\(.*?(?=^    \S)' % name, source, re.M | re.S)
        assert len(found) == 1, name
        exec(compile(textwrap.dedent(found[0]), str(SOURCE), 'exec'), namespace)
    return namespace


@pytest.mark.parametrize('handler,action', [('resume_vm', 'resume'), ('reboot_vm', 'reboot')])
@pytest.mark.parametrize('paths,owner,allowed', [
    (['/dev/vg/lv'], '37', False),
    (['/dev/vg/lv'], None, True),
    ([None, 'ceph-pool/volume', '/nfs/volume.qcow2'], '37', True)])
def test_vm_continues_only_if_its_volumes_were_not_taken_over(handler, action, paths, owner, allowed):
    actions = []
    vm = NS(uuid='vm-uuid', resume=lambda: actions.append('resume'), reboot=lambda cmd: actions.append('reboot'),
            domain_xmlobject=NS(devices=NS(get_child_node_as_list=lambda name: paths)))
    env = {'jsonobject': NS(loads=lambda body: NS(uuid='vm-uuid'), dumps=lambda rsp: rsp), 'http': NS(REQUEST_BODY='body'),
           'ResumeVmResponse': lambda: NS(success=True, error=None),
           'RebootVmResponse': lambda: NS(success=True, error=None, virtualizerInfo=None),
           'get_vm_by_uuid': lambda uuid: vm, 'kvmagent': NS(KvmError=KvmError),
           'linux': NS(get_exception_stacktrace=lambda: ''), 'logger': NS(debug=lambda *a: None, warn=lambda *a: None),
           'lvm': NS(get_other_exclusive_owner=lambda path, require_readable=False: owner), 'VmPlugin': NS(get_source_file_by_disk=lambda disk: disk)}
    load_methods(('resume_vm', 'reboot_vm', '_check_volumes_not_taken_over'), env)
    plugin = NS(VM_OP_RESUME='resume', VM_OP_REBOOT='reboot', _record_operation=lambda *a: None,
                collect_vm_virtualizer_info=lambda *a: None, _check_volumes_not_taken_over=env['_check_volumes_not_taken_over'])

    rsp = env[handler](plugin, {'body': ''})

    assert actions == ([action] if allowed else [])
    assert rsp.success == allowed
    assert allowed or 'owned by another host' in rsp.error


LVM_SOURCE = Path(__file__).resolve().parents[3] / 'zstacklib/zstacklib/utils/lvm.py'


@pytest.mark.parametrize('handler,action', [('resume_vm', 'resume'), ('reboot_vm', 'reboot')])
@pytest.mark.parametrize('path,lock_type,outcome,allowed', [
    ('/dev/vg/lv', 'sanlock', 'local', True),
    ('/dev/vg/lv', 'sanlock', 'remote', False),
    ('/dev/vg/lv', 'sanlock', 'shared', True),
    ('/dev/vg/lv', 'sanlock', 'unowned', True),
    ('/dev/vg/lv', 'sanlock', 'missing-lockspace', False),
    ('/dev/vg/lv', 'sanlock', 'missing-lockargs', False),
    ('/dev/vg/lv', 'sanlock', 'read-failed', False),
    ('/dev/vg/lv', 'sanlock', 'resource-mismatch', False),
    ('/dev/localvg/lv', '', 'local-lvm', True),
    ('/dev/sdb', None, 'ordinary-block', True),
    ('/nfs/volume.qcow2', None, 'file', True),
])
def test_vm_operation_with_real_lease_lookup(handler, action, path, lock_type, outcome, allowed):
    """Run real operation handlers and ownership lookup with simulated LVM and sanlock."""
    actions = []
    vm = NS(uuid='vm-uuid', resume=lambda: actions.append('resume'),
            reboot=lambda cmd: actions.append('reboot'),
            domain_xmlobject=NS(devices=NS(get_child_node_as_list=lambda name: [path])))

    def lv_attr(volume, *fields):
        if outcome == 'ordinary-block':
            raise ValueError('not an LVM volume')
        values = {'lv_uuid': 'vol', 'lv_lockargs': 'lease:1048576' if lock_type == 'sanlock' and outcome != 'missing-lockargs' else '',
                  'vg_lock_type': lock_type, 'lv_tags': 'zs::sharedblock::volume' if lock_type == 'sanlock' else '',
                  'vg_name': 'vg' if lock_type == 'sanlock' else 'localvg'}
        return {field: values[field] for field in fields}

    def dump_resource(*args, **kwargs):
        if outcome == 'read-failed':
            return 1, '', 'simulated read failure'
        return 0, 'resource data', ''

    resource = NS(resource_name='other' if outcome == 'resource-mismatch' else 'vol',
                  lock_type='sh' if outcome == 'shared' else 'un' if outcome == 'unowned' else 'ex',
                  owners=['2'] if outcome == 'remote' else [] if outcome == 'unowned' else ['1'])
    logger = NS(debug=lambda *args: None, warn=lambda *args: None)
    lease_env = {'logger': logger, 'get_lv_attr': lv_attr, 'get_lockspace': lambda vg: '' if outcome == 'missing-lockspace' else 'vg:1:/dev/vg/lock',
                 'sanlock': NS(get_sector_size=lambda vg: 512, sector_size_to_align_size=lambda size: size,
                               direct_dump_resource=dump_resource, Resource=lambda *args, **kwargs: resource)}
    source = LVM_SOURCE.read_text(encoding='utf-8')
    for name in ('get_vg_uuid', 'get_other_exclusive_owner'):
        found = re.findall(r'^def %s\(.*?(?=^\S)' % name, source, re.M | re.S)
        assert len(found) == 1, name
        exec(compile(found[0], str(LVM_SOURCE), 'exec'), lease_env)

    env = {'jsonobject': NS(loads=lambda body: NS(uuid='vm-uuid'), dumps=lambda rsp: rsp),
           'http': NS(REQUEST_BODY='body'), 'ResumeVmResponse': lambda: NS(success=True, error=None),
           'RebootVmResponse': lambda: NS(success=True, error=None, virtualizerInfo=None),
           'get_vm_by_uuid': lambda uuid: vm, 'kvmagent': NS(KvmError=KvmError),
           'linux': NS(get_exception_stacktrace=lambda: ''), 'logger': logger,
           'lvm': NS(get_other_exclusive_owner=lease_env['get_other_exclusive_owner']),
           'VmPlugin': NS(get_source_file_by_disk=lambda disk: disk)}
    load_methods(('resume_vm', 'reboot_vm', '_check_volumes_not_taken_over'), env)
    plugin = NS(VM_OP_RESUME='resume', VM_OP_REBOOT='reboot', _record_operation=lambda *args: None,
                collect_vm_virtualizer_info=lambda *args: None,
                _check_volumes_not_taken_over=env['_check_volumes_not_taken_over'])

    response = env[handler](plugin, {'body': ''})
    assert response.success == allowed
    assert actions == ([action] if allowed else [])

