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
           'lvm': NS(get_other_exclusive_owner=lambda path: owner), 'VmPlugin': NS(get_source_file_by_disk=lambda disk: disk)}
    load_methods(('resume_vm', 'reboot_vm', '_check_volumes_not_taken_over'), env)
    plugin = NS(VM_OP_RESUME='resume', VM_OP_REBOOT='reboot', _record_operation=lambda *a: None,
                collect_vm_virtualizer_info=lambda *a: None, _check_volumes_not_taken_over=env['_check_volumes_not_taken_over'])

    rsp = env[handler](plugin, {'body': ''})

    assert actions == ([action] if allowed else [])
    assert rsp.success == allowed
    assert allowed or 'owned by another host' in rsp.error
