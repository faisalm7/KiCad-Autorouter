"""Shared resource admission for detached native checks on macOS."""
from contextlib import contextmanager
import fcntl
import json
import os
import re
import shutil
import stat
import subprocess


GIB = 1024**3
MEMORY_PRESSURE = 'macOS reports memory pressure. Keep this design open and try again when pressure returns to normal.'
LOW_MEMORY = 'Less than 3 GiB of memory is available. Keep this design open and try again when more memory is available.'
BUSY_CPU = 'The Mac is busy with other work. Keep this design open and try again when CPU activity settles.'
UNKNOWN_CAPACITY = 'Could not verify available resources for this check.'


class ReviewHeld(ValueError):
    """The native check cannot start within the configured limits."""


SPACE_RESERVE = 3 * GIB
LOW_SPACE = (f'This check needs {(GIB + SPACE_RESERVE) // GIB} GiB of free disk space. '
             'Keep this design open and try again after freeing space.')


class _InsufficientSpace(ValueError):
    """Known shortage, distinct from an unreadable or invalid capacity sample."""


def headroom(root, peak_bytes, operation, *, reserve=SPACE_RESERVE):
    """A prospective temporary-allocation forecast, never an increased quota."""
    if type(peak_bytes) is not int or peak_bytes < 0:
        raise ValueError('Invalid peak temporary-space forecast')
    free = shutil.disk_usage(root).free
    required = peak_bytes + reserve
    plan = {'operation': operation, 'available_bytes': free,
            'peak_temporary_bytes': peak_bytes, 'reserve_bytes': reserve,
            'required_free_bytes': required, 'guarantee': 'forecast, not filesystem reservation'}
    if free < required:
        raise _InsufficientSpace('Insufficient headroom for ' + operation + ': ' + json.dumps(plan, sort_keys=True))
    return plan


def measure(volume):
    try:
        vm = subprocess.check_output(['/usr/bin/vm_stat'], text=True, timeout=3)
        page = int(re.search(r'page size of (\d+) bytes', vm).group(1))
        available = page * sum(int(re.search(r'^Pages ' + name + r':\s+(\d+)\.', vm, re.M).group(1))
                               for name in ('free', 'inactive'))
        pressure = subprocess.check_output(['/usr/sbin/sysctl', '-n', 'kern.memorystatus_vm_pressure_level'],
                                           text=True, timeout=3).strip()
        load, cores = os.getloadavg()[0], os.cpu_count()
        space = headroom(volume, GIB, 'In-editor KiCad review')
    except _InsufficientSpace as error:
        # Never echo job details or the forecast object into the editor.
        raise ReviewHeld(LOW_SPACE) from error
    except (AttributeError, OSError, subprocess.SubprocessError, ValueError) as error:
        raise ReviewHeld(UNKNOWN_CAPACITY) from error
    return dict(passed=pressure == '1' and available >= 3*GIB and cores is not None and load <= cores,
                memory_pressure=pressure, available_memory_bytes=available, load=load, load_limit=cores,
                space=space)


@contextmanager
def review_lane(job, lock, sample):
    """Share the existing exclusive engineering lane through both Native reads."""
    with os.fdopen(os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as lane:
        identity = os.fstat(lane.fileno())
        if (not stat.S_ISREG(identity.st_mode) or identity.st_uid != os.getuid()
                or identity.st_nlink != 1 or identity.st_mode & 0o022):
            raise ReviewHeld('Could not verify the shared engineering lane.')
        try:
            fcntl.flock(lane, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ReviewHeld('Another engineering check is running.') from error
        resources = sample()
        with (job / 'admission.json').open('x', encoding='utf-8') as receipt:
            json.dump(resources, receipt, indent=2)
            receipt.write('\n')
        if not resources['passed']:
            if resources.get('memory_pressure') in ('2', '4'):
                raise ReviewHeld(MEMORY_PRESSURE)
            if resources.get('available_memory_bytes', 3*GIB) < 3*GIB:
                raise ReviewHeld(LOW_MEMORY)
            cores = resources.get('load_limit')
            if cores is not None and resources.get('load', 0) > cores:
                raise ReviewHeld(BUSY_CPU)
            raise ReviewHeld(UNKNOWN_CAPACITY)
        yield
