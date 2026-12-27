#!/usr/bin/env bash
set -o errexit
set -o nounset
set -o pipefail

# These need modules of a real host and fail on unchanged master as well.
readonly SKIP="test_cbt_unexport.py test_imagestore_cbt.py test_vm_plugin_handlers.py test_zbs_storage_plugin.py"
readonly CHANGED="kvmagent/kvmagent/plugins/host_plugin.py kvmagent/kvmagent/plugins/ha_plugin.py kvmagent/kvmagent/plugins/shared_block_plugin.py
  kvmagent/kvmagent/plugins/vm_plugin.py zstacklib/zstacklib/utils/lvm.py zstacklib/zstacklib/utils/sanlock.py"

# The agent is Python 2 code, but most of its tests need Python 3.
readonly PY2_TESTS="test_cpu_frequency.py test_qemu_bitmap.py test_qemu_nbd.py test_lock_recovery_helpers.py test_lvm_config_helpers.py"

python --version 2>&1
PY2=$(python -c 'import sys; print(int(sys.version_info[0] == 2))')
readonly PY2
packages="pytest mock"
[[ "${PY2}" == 1 ]] && packages="${packages} subprocess32 simplejson"
# shellcheck disable=SC2086
pip install -q ${packages} > /tmp/pip 2>&1 || { cat /tmp/pip; exit 1; }

if [[ "${PY2}" == 1 ]]; then
  for f in ${CHANGED}; do
    python -c 'import sys; compile(open(sys.argv[1], "rb").read(), sys.argv[1], "exec")' "${f}"
    echo "SYNTAX ${f} OK"
  done
fi

failed=0
for t in tests/unit/kvmagent/test_*.py tests/unit/zstacklib/test_*.py zstacklib/zstacklib/test/lvm/test_*_helpers.py; do
  [[ " ${SKIP} " == *" $(basename "${t}") "* ]] && continue
  [[ "${PY2}" == 1 && " ${PY2_TESTS} " != *" $(basename "${t}") "* ]] && continue
  if PYTHONPATH="/src/zstacklib/zstacklib/test/lvm:/src/zstacklib:/src/kvmagent" \
      python -m pytest -q -p no:cacheprovider "${t}" > /tmp/out 2>&1; then
    echo "TEST ${t} PASS $(tail -1 /tmp/out)"
  else
    echo "TEST ${t} FAIL"; tail -40 /tmp/out; failed=1
  fi
done
exit "${failed}"
