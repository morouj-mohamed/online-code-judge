"""
judge/sandbox.py - run untrusted code with real operating-system limits.

NOTHING here is simulated. For every compile and every test we:

    1. fork()           create a child process
    2. setsid()         give the child its own session / process group
    3. dup2()           connect stdin/stdout/stderr to files
    4. close fds        close every other inherited file descriptor
    5. setrlimit()      CPU, address space, processes, file size, open files
    6. chroot()         hide the real file system (root only)
    7. setresuid()      stop being root (root only)
    8. seccomp()        forbid socket(): no network at all
    9. execve()         replace the child with the user's program

and the parent watches the child with a wall-clock watchdog and collects the
exit status plus resource usage with wait4().

We never use the `subprocess` module. `subprocess` is itself just a wrapper
around fork + exec; using the raw calls lets us place our own code (limits,
chroot, uid change) between fork() and exec().

Every step is reported as an "event" dict:
    {"ts": <unix time>, "pid": <process id>, "step": "<name>", "details": {...}}
A later phase will stream these events to the browser.
"""

import ctypes
import errno
import json
import os
import platform
import re
import struct
import resource
import select
import shutil
import signal
import sys
import sysconfig
import tempfile
import threading
import time
import warnings
import dataclasses
from dataclasses import dataclass

import config
from judge.compare import compare_outputs, difference_message, normalize_checker

# Python 3.12+ warns every time os.fork() is called while other threads exist,
# because a child forked from a multi-threaded process may inherit a lock that
# another thread was holding, and then wait for it forever. Our child is safe
# because it only runs a short, fixed list of system calls and then execve()s:
# it never touches locks that other threads use (no logging, no sqlite, no
# imports). So the warning would only be noise for every single test.
warnings.filterwarnings("ignore", category=DeprecationWarning,
                        message=r".*multi-threaded.*use of fork\(\) may lead to deadlocks.*")

# How long the parent waits for the child to reach execve() before giving up.
SETUP_TIMEOUT_S = 5.0
# How much of the program's stderr we keep for messages and heuristics.
STDERR_HEAD_BYTES = 2000
# How much of the program's stdout we keep (used only for the public sample diff).
STDOUT_HEAD_BYTES = 16 * 1024
# For the first moments after exec() we poll without sleeping so that even a
# program that lives for half a millisecond is sampled a few times.
SPIN_SECONDS = 0.02
POLL_SLEEP_S = 0.001


# ============================================================================
# Errors
# ============================================================================
class SandboxError(Exception):
    """The judge itself failed (not the user's fault): missing gcc, bad setup..."""


class ProblemError(Exception):
    """A problem folder is missing or malformed."""


# ============================================================================
# Events
# ============================================================================
class EventLog:
    """
    Collects lifecycle events and optionally hands each one to a callback
    (a later phase will use the callback to push events to the browser).
    """

    def __init__(self, callback=None):
        self.events = []
        self._callback = callback

    def emit(self, step, pid=None, ts=None, **details):
        event = {
            "ts": round(ts if ts is not None else time.time(), 6),
            "pid": pid if pid is not None else os.getpid(),
            "step": step,
            "details": details,
        }
        self.events.append(event)
        if self._callback is not None:
            try:
                self._callback(event)
            except Exception:
                # A broken listener (for example a closed browser tab) must
                # never break the judging itself.
                pass
        return event


# ============================================================================
# Isolation level: what protection can we really give right now?
# ============================================================================
@dataclass(frozen=True)
class Isolation:
    level: str            # "full", "setuid-only", "chroot-only" or "basic"
    chroot: bool          # will user code run inside a chroot jail?
    drop_privileges: bool  # will user code run as an unprivileged user?
    description: str      # human readable text for the CLI and the UI
    no_network: bool = False  # does a seccomp filter forbid socket()?


_ISOLATION = None
_ISOLATION_LOCK = threading.Lock()


def get_isolation():
    """Return the (cached) isolation level of this machine (thread-safe)."""
    global _ISOLATION
    # Several workers may ask at the same moment. The lock makes sure the probe
    # child is forked only once.
    with _ISOLATION_LOCK:
        if _ISOLATION is None:
            _ISOLATION = _probe_isolation()
        return _ISOLATION


def _probe_isolation():
    """
    Probe chroot/setuid, then the network filter, and describe both honestly.
    """
    iso = _probe_privileges()
    no_network = _probe_network_filter()
    net = "no network (seccomp)" if no_network else "NETWORK NOT BLOCKED (seccomp unavailable)"
    level, rest = iso.description.split(" (", 1)
    return dataclasses.replace(iso, no_network=no_network, description=f"{level} ({net}; {rest}")


def _probe_privileges():
    """
    chroot() and setuid() are privileged system calls. Instead of guessing
    from the user id, we TRY both in a throw-away child process and see which
    ones the kernel allows (a container may be root yet lack CAP_SYS_CHROOT).
    """
    if os.geteuid() != 0:
        return Isolation(
            "basic", False, False,
            "basic (not root: rlimits + own process group + watchdog + private temp dir; "
            "no chroot, no uid change)",
        )

    probe_dir = tempfile.mkdtemp(prefix="judge-probe-", dir=config.TMP_ROOT)
    code = 0
    try:
        pid = os.fork()
        if pid == 0:
            # ---- child: runs only these two tests, then exits ----
            try:
                try:
                    os.chroot(probe_dir)
                    code |= 1
                except OSError:
                    pass
                try:
                    os.setgroups([])
                    os.setresgid(config.SANDBOX_GID, config.SANDBOX_GID, config.SANDBOX_GID)
                    os.setresuid(config.SANDBOX_UID, config.SANDBOX_UID, config.SANDBOX_UID)
                    code |= 2
                except OSError:
                    pass
            finally:
                # _exit() ends the child immediately. A normal exit() would run
                # the parent's cleanup code a second time.
                os._exit(code)
        _, status = os.waitpid(pid, 0)
        code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else 0
    finally:
        try:
            os.rmdir(probe_dir)
        except OSError:
            pass

    chroot_ok = bool(code & 1)
    setuid_ok = bool(code & 2)
    uid = config.SANDBOX_UID
    if chroot_ok and setuid_ok:
        return Isolation(
            "full", True, True,
            f"full (chroot + setuid {uid} + rlimits + own process group + watchdog)",
        )
    if setuid_ok:
        return Isolation(
            "setuid-only", False, True,
            f"setuid-only (setuid {uid} + rlimits + own process group + watchdog; chroot not permitted)",
        )
    if chroot_ok:
        return Isolation(
            "chroot-only", True, False,
            "chroot-only (chroot + rlimits + own process group + watchdog; cannot drop root)",
        )
    return Isolation(
        "basic", False, False,
        "basic (root but chroot/setuid not permitted: rlimits + own process group + watchdog)",
    )


# ============================================================================
# No network: a seccomp filter that makes socket() fail
# ============================================================================
# chroot() hides files but not the network: without this, a submission could
# open a TCP connection and send the hidden tests to another machine, fetch
# a solution from the internet during an exam, or talk to the judge's own API.
# A network namespace (unshare(CLONE_NEWNET)) would need CAP_SYS_ADMIN, which
# the container drops on purpose. seccomp needs no capability at all: after
# prctl(PR_SET_NO_NEW_PRIVS) any process may install a filter on itself, the
# filter is inherited by every child and survives execve(), and it can never
# be removed again.
#
# The filter is a tiny classic-BPF program the kernel runs on every system
# call. It looks at struct seccomp_data { int nr; __u32 arch; ... }:
#   - wrong architecture (e.g. a 32-bit int 0x80 call) -> kill the process,
#     because syscall numbers differ between ABIs and could slip through;
#   - x86-64 x32 ABI numbers (nr >= 0x40000000)        -> EACCES;
#   - socket(), io_uring_setup()                      -> EACCES;
#   - everything else                                 -> allowed.
# Without a socket there is nothing to connect(), bind() or send() on, and
# io_uring is blocked because it can create sockets without calling socket().
# socketpair() (an unnamed local pipe, no network) stays allowed.
PR_SET_NO_NEW_PRIVS = 38
PR_SET_SECCOMP = 22
SECCOMP_MODE_FILTER = 2
_SECCOMP_RET_KILL_PROCESS = 0x80000000
_SECCOMP_RET_ERRNO = 0x00050000
_SECCOMP_RET_ALLOW = 0x7FFF0000
_BPF_LD_W_ABS = 0x20     # A = 32-bit word at offset k of seccomp_data
_BPF_JEQ_K = 0x15        # if A == k jump jt else jump jf
_BPF_JGE_K = 0x35        # if A >= k jump jt else jump jf
_BPF_RET_K = 0x06        # return k

# machine -> (AUDIT_ARCH_*, syscall numbers to refuse, refuse x32 numbers?)
# Two groups of system calls are refused:
#  * the NETWORK (EACCES): socket(), and io_uring_setup() which can create
#    sockets without calling socket();
#  * DANGEROUS ones (EPERM) that a sandboxed program never needs. Most of them
#    already fail without capabilities (mount, chroot, kexec, modules, reboot,
#    swap need CAP_SYS_ADMIN/CAP_SYS_BOOT/...; a new user namespace is refused
#    to a chrooted process). seccomp refuses them BEFORE the kernel even looks
#    at the arguments: a second layer, and a smaller kernel attack surface.
#    Some need no capability at all and have been used in real kernel
#    exploits: ptrace (on your own children), bpf, userfaultfd,
#    perf_event_open, keyctl. Those are the reason this list exists.
#  * clone() with any CLONE_NEW* namespace flag (EPERM); plain fork() and
#    threads still work. clone3() passes its flags in memory that a seccomp
#    filter cannot read, so it answers ENOSYS: glibc then falls back to
#    clone(), whose flags the filter CAN check.
_DANGEROUS = ("ptrace", "process_vm_readv", "process_vm_writev",          # inspect other processes
              "mount", "umount2", "pivot_root", "chroot", "mount_setattr",  # file systems
              "open_tree", "move_mount", "fsopen", "fsconfig", "fsmount", "fspick",
              "unshare", "setns",                                          # namespaces
              "bpf", "perf_event_open", "userfaultfd",                     # kernel attack surface
              "keyctl", "add_key", "request_key",
              "kexec_load", "kexec_file_load", "init_module", "finit_module", "delete_module",
              "reboot", "swapon", "swapoff", "acct", "quotactl", "open_by_handle_at",
              "name_to_handle_at",                                         # file handles (bypass paths)
              "io_uring_enter", "io_uring_register",                       # io_uring, beyond _setup
              "personality",                                               # e.g. turn off ASLR
              "kcmp",                                                      # compare other processes' kernel objects
              "mbind", "set_mempolicy", "get_mempolicy", "migrate_pages",  # NUMA memory policy
              "move_pages", "set_mempolicy_home_node",
              "iopl", "ioperm")                                            # direct hardware I/O (x86)
# Numbers from the kernel headers: asm/unistd_64.h (x86_64), asm-generic/unistd.h (aarch64).
_SYSCALLS = {
    "x86_64": {"socket": 41, "io_uring_setup": 425, "clone": 56, "clone3": 435,
               "ptrace": 101, "process_vm_readv": 310, "process_vm_writev": 311, "mount": 165,
               "umount2": 166, "pivot_root": 155, "chroot": 161, "mount_setattr": 442, "open_tree": 428,
               "move_mount": 429, "fsopen": 430, "fsconfig": 431, "fsmount": 432, "fspick": 433,
               "unshare": 272, "setns": 308, "bpf": 321, "perf_event_open": 298, "userfaultfd": 323,
               "keyctl": 250, "add_key": 248, "request_key": 249, "kexec_load": 246,
               "kexec_file_load": 320, "init_module": 175, "finit_module": 313, "delete_module": 176,
               "reboot": 169, "swapon": 167, "swapoff": 168, "acct": 163, "quotactl": 179,
               "open_by_handle_at": 304, "iopl": 172, "ioperm": 173,
               "name_to_handle_at": 303, "io_uring_enter": 426, "io_uring_register": 427, "personality": 135,
               "kcmp": 312, "mbind": 237, "set_mempolicy": 238, "get_mempolicy": 239, "migrate_pages": 256,
               "move_pages": 279, "set_mempolicy_home_node": 450},
    "aarch64": {"socket": 198, "io_uring_setup": 425, "clone": 220, "clone3": 435,
                "ptrace": 117, "process_vm_readv": 270, "process_vm_writev": 271, "mount": 40,
                "umount2": 39, "pivot_root": 41, "chroot": 51, "mount_setattr": 442, "open_tree": 428,
                "move_mount": 429, "fsopen": 430, "fsconfig": 431, "fsmount": 432, "fspick": 433,
                "unshare": 97, "setns": 268, "bpf": 280, "perf_event_open": 241, "userfaultfd": 282,
                "keyctl": 219, "add_key": 217, "request_key": 218, "kexec_load": 104,
                "kexec_file_load": 294, "init_module": 105, "finit_module": 273, "delete_module": 106,
                "reboot": 142, "swapon": 224, "swapoff": 225, "acct": 89, "quotactl": 60,
                "open_by_handle_at": 265,
                "name_to_handle_at": 264, "io_uring_enter": 426, "io_uring_register": 427, "personality": 92,
                "kcmp": 272, "mbind": 235, "set_mempolicy": 237, "get_mempolicy": 236, "migrate_pages": 238,
                "move_pages": 239, "set_mempolicy_home_node": 450},
}
_SECCOMP_ARCHES = {"x86_64": (0xC000003E, True), "aarch64": (0xC00000B7, False)}   # AUDIT_ARCH, x32 check
# CLONE_NEWNS | NEWCGROUP | NEWUTS | NEWIPC | NEWUSER | NEWPID | NEWNET
_CLONE_NEW_FLAGS = 0x00020000 | 0x02000000 | 0x04000000 | 0x08000000 | 0x10000000 | 0x20000000 | 0x40000000
_BPF_JSET_K = 0x45       # if A & k jump jt else jump jf


class _SockFprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]


def _build_seccomp_filter():
    """Return (filter buffer, sock_fprog) for this machine, or None if unsupported."""
    machine = platform.machine()
    if machine not in _SECCOMP_ARCHES or not sys.platform.startswith("linux"):
        return None
    arch, deny_x32 = _SECCOMP_ARCHES[machine]
    nr = _SYSCALLS[machine]
    body = []   # (code, k, label if true, label if false)
    if deny_x32:
        body.append((_BPF_JGE_K, 0x40000000, "eacces", None))
    for name in ("socket", "io_uring_setup"):
        body.append((_BPF_JEQ_K, nr[name], "eacces", None))
    for name in _DANGEROUS:
        if name in nr:
            body.append((_BPF_JEQ_K, nr[name], "eperm", None))
    body.append((_BPF_JEQ_K, nr["clone3"], "enosys", None))
    body.append((_BPF_JEQ_K, nr["clone"], "clone", None))
    # Layout: 0 load arch, 1 check arch, 2 load nr, body..., then:
    n = 3 + len(body)
    labels = {"allow": n, "eacces": n + 1, "eperm": n + 2, "enosys": n + 3, "kill": n + 4, "clone": n + 5}
    prog = [(_BPF_LD_W_ABS, 0, 0, 4),
            (_BPF_JEQ_K, 0, labels["kill"] - 2, arch),
            (_BPF_LD_W_ABS, 0, 0, 0)]
    for i, (code, k, jt, jf) in enumerate(body, start=3):
        to = lambda label: 0 if label is None else labels[label] - (i + 1)   # noqa: E731
        prog.append((code, to(jt), to(jf), k))
    prog += [(_BPF_RET_K, 0, 0, _SECCOMP_RET_ALLOW),
             (_BPF_RET_K, 0, 0, _SECCOMP_RET_ERRNO | errno.EACCES),
             (_BPF_RET_K, 0, 0, _SECCOMP_RET_ERRNO | errno.EPERM),
             (_BPF_RET_K, 0, 0, _SECCOMP_RET_ERRNO | errno.ENOSYS),
             (_BPF_RET_K, 0, 0, _SECCOMP_RET_KILL_PROCESS),
             # clone: A = low 32 bits of args[0] (the flags; offset 16, little-endian)
             (_BPF_LD_W_ABS, 0, 0, 16),
             (_BPF_JSET_K, 0, 1, _CLONE_NEW_FLAGS),       # any CLONE_NEW* -> next: EPERM
             (_BPF_RET_K, 0, 0, _SECCOMP_RET_ERRNO | errno.EPERM),
             (_BPF_RET_K, 0, 0, _SECCOMP_RET_ALLOW)]
    assert all(jt < 256 and jf < 256 for _c, jt, jf, _k in prog)
    raw = b"".join(struct.pack("=HBBI", code, jt, jf, k) for code, jt, jf, k in prog)
    buf = ctypes.create_string_buffer(raw, len(raw))
    return buf, _SockFprog(len(prog), ctypes.addressof(buf))


_build_network_filter = _build_seccomp_filter   # old name, kept for the docs and concepts


# Built ONCE here, before any fork(): the child only has to make two prctl()
# calls and allocates nothing (it may already be under tight limits).
_NETWORK_FILTER = _build_seccomp_filter()
_LIBC = ctypes.CDLL(None, use_errno=True)


def _install_network_filter():
    """Called in the child, after the uid drop and before execve()."""
    if _NETWORK_FILTER is None:
        raise OSError(errno.ENOSYS, "no seccomp filter for this architecture")
    if _LIBC.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        e = ctypes.get_errno()
        raise OSError(e, f"prctl(PR_SET_NO_NEW_PRIVS): {os.strerror(e)}")
    if _LIBC.prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, ctypes.byref(_NETWORK_FILTER[1]), 0, 0) != 0:
        e = ctypes.get_errno()
        raise OSError(e, f"prctl(PR_SET_SECCOMP): {os.strerror(e)}")


def _probe_network_filter():
    """
    Install the filter in a throw-away child and check what it promises:
    socket() fails with EACCES; ptrace() and unshare(CLONE_NEWUSER) fail with
    EPERM; and ordinary work still works: fork() and a thread (glibc tries
    clone3 first, gets ENOSYS, and falls back to clone without CLONE_NEW*).
    """
    if _NETWORK_FILTER is None:
        return False
    import socket   # only for the probe, never in the sandboxed child
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            _install_network_filter()
            ok = True
            try:
                socket.socket(socket.AF_INET, socket.SOCK_STREAM).close()
                ok = False
            except PermissionError:
                pass
            for call, args in ((_LIBC.ptrace, (0, 0, 0, 0)), (_LIBC.unshare, (0x10000000,))):
                ctypes.set_errno(0)
                if call(*args) != -1 or ctypes.get_errno() != errno.EPERM:
                    ok = False
            child = os.fork()                       # plain fork() must still work
            if child == 0:
                os._exit(0)
            _, st = os.waitpid(child, 0)
            ok = ok and os.WIFEXITED(st) and os.WEXITSTATUS(st) == 0
            box = []
            t = threading.Thread(target=box.append, args=(1,))   # threads must still work
            t.start()
            t.join(5)
            ok = ok and box == [1]
            code = 0 if ok else 1
        except BaseException:
            pass
        os._exit(code)
    _, status = os.waitpid(pid, 0)
    return os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0


# ============================================================================
# Small helpers that read /proc (the kernel's window into running processes)
# ============================================================================
_VM_RE = re.compile(rb"^(VmPeak|VmHWM):\s+(\d+) kB", re.M)


def _read_vm(pid):
    """
    Read the peak virtual size (VmPeak) and peak resident size (VmHWM) of a
    LIVE process from /proc/<pid>/status. Returns None if the process is gone
    or already a zombie (a zombie has no memory any more).
    """
    try:
        with open(f"/proc/{pid}/status", "rb") as f:
            data = f.read(4096)
    except OSError:
        return None
    found = {name: int(value) for name, value in _VM_RE.findall(data)}
    if not found:
        return None
    return {"peak_vm_kb": found.get(b"VmPeak", 0), "peak_hwm_kb": found.get(b"VmHWM", 0)}


_CLK_TCK = os.sysconf("SC_CLK_TCK")
GROUP_CPU_CHECK_S = 0.1      # how often the watchdog adds up the CPU time of a whole process group


def _group_cpu_s(pgid):
    """
    CPU seconds used so far by EVERY process of a group: user + system time of
    each member, plus the time of children they already waited for (cutime,
    cstime). Read from /proc/<pid>/stat fields 14-17 (in clock ticks).

    Why: RLIMIT_CPU is per PROCESS. A fork bomb of 32 processes could burn 32 x
    the limit and starve other students' programs on the same machine (they
    would then fail the wall-clock limit through no fault of their own). The
    watchdog uses this sum to stop the whole group once it has had its share.
    """
    ticks = 0
    try:
        names = os.listdir("/proc")
    except OSError:
        return 0.0
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as f:
                data = f.read()
        except OSError:
            continue
        rest = data[data.rindex(b")") + 2:].split()
        if len(rest) > 14 and int(rest[2]) == pgid:
            ticks += int(rest[11]) + int(rest[12]) + int(rest[13]) + int(rest[14])
    return ticks / _CLK_TCK


def group_members(pgid):
    """
    List (pid, state) of every process whose process-group id is `pgid`.
    State 'Z' means zombie (already dead, waiting to be reaped).
    """
    members = []
    try:
        names = os.listdir("/proc")
    except OSError:
        return members
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as f:
                data = f.read()
        except OSError:
            continue
        # The command name sits in parentheses and may contain spaces, so we
        # split only after the LAST ')'. Then: state, ppid, pgrp, session...
        rest = data[data.rindex(b")") + 2:].split()
        if len(rest) > 2 and int(rest[2]) == pgid:
            members.append((int(name), rest[0].decode()))
    return members


def process_group_alive(pgid):
    """Pids in the group that are still really running (zombies do not count)."""
    return [pid for pid, state in group_members(pgid) if state != "Z"]


def unreaped_children():
    """
    True if this process still has a child that nobody has waited for.
    Used by the tests to prove that the judge leaves no zombies behind.
    """
    try:
        os.waitpid(-1, os.WNOHANG)
    except ChildProcessError:
        return False   # "no child processes": everything was reaped
    return True


def _kill_group(pgid):
    """Send SIGKILL to every process in a process group."""
    try:
        os.killpg(pgid, signal.SIGKILL)
        return True
    except ProcessLookupError:
        return False


_SUBREAPER_SET = False


def _become_subreaper():
    """
    Ask the kernel to make THIS process the adopter of orphaned descendants.

    Normally, when a process dies, its children are adopted by PID 1. If PID 1
    never calls wait(), the dead ones stay as zombies forever. With
    PR_SET_CHILD_SUBREAPER the judge adopts them itself and can reap them.
    (The flag is not inherited by children, so user code does not get it.)
    """
    global _SUBREAPER_SET
    if _SUBREAPER_SET:
        return True
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        PR_SET_CHILD_SUBREAPER = 36
        _SUBREAPER_SET = libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
    except (OSError, AttributeError):
        _SUBREAPER_SET = False
    return _SUBREAPER_SET


def _reap_group(pgid, leader):
    """
    Reap the dead members of a process group (everything except the leader).

    The group id stays reserved while the leader is still an un-reaped zombie,
    so we can safely look for the group's members by that number. We wait for
    each member BY PID, never with wait(-1), so we can never steal the exit
    status of a child that belongs to a different submission.
    """
    reaped = 0
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        members = [p for p, _state in group_members(pgid) if p != leader]
        if not members:
            break
        for member in members:
            try:
                done, _status = os.waitpid(member, os.WNOHANG)
                if done == member:
                    reaped += 1
            except ChildProcessError:
                pass   # not our child (yet): its parent is still being killed
        time.sleep(0.001)
    return reaped


def _uid_processes(uid, exclude=()):
    """(pid, state, ppid) of every process whose owner is `uid`, from /proc."""
    found = []
    for name in os.listdir("/proc"):
        if not name.isdigit() or int(name) in exclude:
            continue
        try:
            if os.stat(f"/proc/{name}").st_uid != uid:
                continue
            with open(f"/proc/{name}/stat") as f:
                fields = f.read().rsplit(")", 1)[1].split()
            found.append((int(name), fields[0], int(fields[1])))
        except (OSError, IndexError, ValueError):
            pass   # it ended while we looked
    return found


def _kill_uid(uid, gid):
    """A helper child becomes `uid` and calls kill(-1, SIGKILL): every process of that uid dies."""
    helper = os.fork()
    if helper == 0:
        try:
            os.setgroups([])
            os.setresgid(gid, gid, gid)
            os.setresuid(uid, uid, uid)
            os.kill(-1, signal.SIGKILL)
        except BaseException:
            pass
        os._exit(0)
    os.waitpid(helper, 0)


def _dir_usage(top, max_files):
    """(bytes on disk, number of files) under `top`; stops counting past max_files."""
    used = files = 0
    stack = [top]
    while stack and files <= max_files:
        try:
            with os.scandir(stack.pop()) as it:
                for entry in it:
                    files += 1
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    used += st.st_blocks * 512
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
        except OSError:
            pass
    return used, files


def _sweep_uid(uid, gid, leader):
    """
    Kill EVERY process that runs as `uid`, then reap the ones adopted by us.

    killpg() reaches only the process group. A program can leave it: fork(),
    then setsid() in the child gives that child a new session and a new group,
    and killpg() never reaches it. Such a process lived on after the verdict,
    with the worker's uid, so it could kill() the NEXT student's compiler or
    program on that worker (same uid, so the kernel allows it) and use up its
    RLIMIT_NPROC. Each worker has its own uid and runs one program at a time,
    so after a run every process of that uid is a leftover. A helper child
    becomes that uid and calls kill(-1, SIGKILL): the kernel sends SIGKILL to
    every process that uid may signal (all of its own), except the caller.
    The same idea as the IOI's isolate sandbox. Returns how many were alive.
    """
    alive = [p for p, state, _pp in _uid_processes(uid, exclude=(leader,)) if state != "Z"]
    if alive:
        _kill_uid(uid, gid)
    # Orphans were re-parented to us (we are a subreaper): reap them by pid,
    # never the leader (its status still belongs to wait4) and never a child
    # of another uid (another worker's program).
    me = os.getpid()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        ours = [p for p, _st, ppid in _uid_processes(uid, exclude=(leader,)) if ppid == me]
        others = [p for p, st, ppid in _uid_processes(uid, exclude=(leader,)) if ppid != me and st != "Z"]
        for p in ours:
            try:
                os.waitpid(p, os.WNOHANG)
            except ChildProcessError:
                pass
        if not ours and not others:
            break
        time.sleep(0.005)
    return len(alive)


def _wait_readable(fd, timeout_s):
    """
    True when `fd` has data (or end of file) within `timeout_s` seconds.

    poll(), not select(): select() only takes descriptor NUMBERS below 1024
    (FD_SETSIZE). The web server keeps one descriptor per open browser stream,
    so with about a thousand students online every new pipe got a number above
    1023 and select() raised "filedescriptor out of range": judging stopped for
    everyone. poll() has no such limit.
    """
    poller = select.poll()
    poller.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR)
    return bool(poller.poll(max(0, int(timeout_s * 1000))))


def _capture(argv, timeout=30.0):
    """
    Run a TRUSTED helper program (ldd) and return its stdout.
    This is the same fork/dup2/exec pattern, just without limits, because it is
    our own tool and not user code. Used only to prepare the Python runtime.
    """
    read_end, write_end = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            devnull = os.open(os.devnull, os.O_RDWR)
            os.dup2(devnull, 0)
            os.dup2(write_end, 1)
            os.dup2(devnull, 2)
            os.close(read_end)
            os.close(write_end)
            os.execv(argv[0], argv)
        finally:
            os._exit(127)
    os.close(write_end)
    chunks = []
    deadline = time.monotonic() + timeout
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                os.kill(pid, signal.SIGKILL)
                break
            if not _wait_readable(read_end, left):
                continue
            chunk = os.read(read_end, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(read_end)
        os.waitpid(pid, 0)
    return b"".join(chunks).decode("utf-8", errors="replace")


# ============================================================================
# Python runtime for the chroot jail
# ============================================================================
# Inside a chroot the program can only see files under the new root. A static
# C binary needs nothing else. The Python interpreter needs its libraries and
# its standard library, so we build a read-only copy of them once, and give each
# submission its own root made of HARD LINKS to that copy (a hard link is a
# second name for the same file: instant, and it costs no disk space).
_PY_SKIP_DIRS = {
    "test", "tests", "idlelib", "tkinter", "turtledemo", "lib2to3",
    "ensurepip", "site-packages", "dist-packages", "distutils",
}


def _python_interpreter():
    """Absolute, symlink-free path of the real Python interpreter binary."""
    return os.path.realpath(getattr(sys, "_base_executable", sys.executable))


def _walk_files(top):
    """Yield every regular file under `top`, skipping folders we do not need."""
    for dirpath, dirnames, filenames in os.walk(top):
        dirnames[:] = [d for d in dirnames if d not in _PY_SKIP_DIRS and not d.startswith("config-")]
        for name in filenames:
            path = os.path.join(dirpath, name)
            if os.path.isfile(path):   # follows symlinks, skips broken ones
                yield path


def _copy_into(root, absolute_path, source=None):
    """Copy a file so that it appears at `absolute_path` inside the tree `root`."""
    dest = os.path.join(root, absolute_path.lstrip("/"))
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.copy2(source or absolute_path, dest)


_RUNTIME_LOCK = threading.Lock()


def _python_runtime_cache():
    """Build (once) and return the Python runtime copy. Thread-safe."""
    # Without the lock, two workers judging their first Python submission at the
    # same time would both spend seconds building the same 50 MB tree.
    with _RUNTIME_LOCK:
        return _build_python_runtime_cache()


def _build_python_runtime_cache():
    """Build (once) and return the directory holding the Python runtime copy."""
    interp = _python_interpreter()
    stamp = f"{interp}\n{os.stat(interp).st_mtime_ns}\n"
    name = f"judge-pyruntime-{sys.version_info.major}.{sys.version_info.minor}-{os.getuid()}"
    final = os.path.join(config.TMP_ROOT, name)
    marker = os.path.join(final, ".complete")
    try:
        with open(marker) as f:
            if f.read() == stamp:
                return final
    except OSError:
        pass

    building = tempfile.mkdtemp(prefix=name + ".build-", dir=config.TMP_ROOT)
    try:
        stdlib = sysconfig.get_path("stdlib")
        platstdlib = sysconfig.get_path("platstdlib")
        prefix = os.path.dirname(os.path.dirname(interp))
        # Python finds its standard library relative to the interpreter file:
        #   <prefix>/bin/pythonX.Y  ->  <prefix>/lib/pythonX.Y/os.py
        jail_stdlib = os.path.join(prefix, "lib", f"python{sys.version_info.major}.{sys.version_info.minor}")

        _copy_into(building, interp)
        for path in _walk_files(stdlib):
            rel = os.path.relpath(path, stdlib)
            _copy_into(building, os.path.join(jail_stdlib, rel), source=path)
        if os.path.realpath(platstdlib) != os.path.realpath(stdlib):
            for path in _walk_files(platstdlib):
                rel = os.path.relpath(path, platstdlib)
                _copy_into(building, os.path.join(platstdlib, rel), source=path)

        # Shared libraries: ask the dynamic linker's own tool (ldd) which ones
        # the interpreter and every extension module needs.
        ldd = shutil.which("ldd")
        if ldd is None:
            raise SandboxError("ldd not found: cannot build the Python chroot runtime")
        dynload = os.path.join(jail_stdlib, "lib-dynload")
        targets = [interp] + sorted(
            p for p in _walk_files(os.path.join(building, dynload.lstrip("/"))) if p.endswith(".so")
        )
        libs = set()
        for line in _capture([ldd] + targets).splitlines():
            m = re.search(r"(/\S+)\s+\(0x", line)
            if m and os.path.exists(m.group(1)):
                libs.add(m.group(1))
        for lib in libs:
            _copy_into(building, lib)

        with open(os.path.join(building, ".complete"), "w") as f:
            f.write(stamp)
        try:
            shutil.rmtree(final)
        except OSError:
            pass
        os.rename(building, final)
        return final
    except BaseException:
        shutil.rmtree(building, ignore_errors=True)
        raise


def _link_tree(cache, root):
    """Recreate the runtime tree inside `root` using hard links (copy as fallback)."""
    for dirpath, dirnames, filenames in os.walk(cache):
        rel = os.path.relpath(dirpath, cache)
        target_dir = root if rel == "." else os.path.join(root, rel)
        os.makedirs(target_dir, mode=0o755, exist_ok=True)
        for name in filenames:
            if name == ".complete":
                continue
            src = os.path.join(dirpath, name)
            dst = os.path.join(target_dir, name)
            try:
                os.link(src, dst)
            except OSError:
                shutil.copy2(src, dst)   # different file system, for example


# ============================================================================
# cgroup v2: only probed and reported, not used (see README "Known limitations")
# ============================================================================
def probe_cgroup_v2():
    """
    Could the judge put each run in its own cgroup (memory.max, pids.max)?
    Returns (available, reason). In an unprivileged Docker container the answer
    is no: /sys/fs/cgroup is mounted read-only, and making it writable needs
    `privileged: true`, which would give back every capability we drop.
    """
    root = "/sys/fs/cgroup"
    if not os.path.exists(os.path.join(root, "cgroup.controllers")):
        return False, "no cgroup v2 hierarchy at /sys/fs/cgroup (cgroup v1 or none)"
    try:
        with open("/proc/self/cgroup") as f:
            mine = next((line.split("::", 1)[1].strip() for line in f if line.startswith("0::")), "/")
    except OSError:
        mine = "/"
    here = os.path.join(root, mine.lstrip("/"))
    with open(os.path.join(root, "cgroup.controllers")) as f:
        controllers = f.read().split()
    missing = [c for c in ("memory", "pids") if c not in controllers]
    if missing:
        return False, f"cgroup v2 without the {', '.join(missing)} controller"
    if not os.access(here, os.W_OK):
        return False, "cgroup v2 is read-only here (normal for an unprivileged container)"
    return True, f"cgroup v2 writable at {here} (memory and pids controllers present)"


# ============================================================================
# The compiler's own jail: a read-only copy of the C/C++ toolchain
# ============================================================================
# The compiler reads untrusted text, and the preprocessor opens any file it is
# told to: `#include "/app/problems/x/tests/5.in"` printed a HIDDEN test in the
# Compilation Error message, and the database could be read the same way. So
# gcc/g++ run chrooted too, in a copy of only what they need: the drivers, cc1,
# cc1plus, as, ld, the headers, the static libraries, and their shared
# libraries. It is built once (on disk, not in the tmpfs, because it is about
# 200 MB), owned by root and read-only for the sandbox users; every compile
# gets its own private folder /build/<random> inside it.
_TOOLCHAIN_LOCK = threading.Lock()
_TOOLCHAIN_FORMAT = "2"   # bump when the list of copied files changes


def _toolchain_cache():
    """Build (once) and return the toolchain jail directory. Thread-safe."""
    with _TOOLCHAIN_LOCK:
        return _build_toolchain_cache()


def _shared_libs(paths):
    """Shared libraries (and the loader) that the ELF files in `paths` need, from ldd."""
    ldd = shutil.which("ldd")
    if ldd is None:
        raise SandboxError("ldd not found: cannot build a chroot runtime")
    libs = set()
    for chunk in range(0, len(paths), 50):
        for line in _capture([ldd] + paths[chunk:chunk + 50]).splitlines():
            m = re.search(r"(/\S+)\s+\(0x", line)
            if m and os.path.exists(m.group(1)):
                libs.add(m.group(1))
    return libs


def _is_elf(path):
    try:
        with open(path, "rb") as f:
            return f.read(4) == b"\x7fELF"
    except OSError:
        return False


def _build_toolchain_cache():
    gcc, gxx = shutil.which("gcc"), shutil.which("g++")
    if gcc is None or gxx is None:
        raise SandboxError("gcc/g++ not found: cannot build the compiler jail")
    stamp = f"{_TOOLCHAIN_FORMAT}\n{os.path.realpath(gcc)}\n{os.stat(os.path.realpath(gcc)).st_mtime_ns}\n"
    final = config.TOOLCHAIN_DIR
    marker = os.path.join(final, ".complete")
    try:
        with open(marker) as f:
            if f.read() == stamp:
                return final
    except OSError:
        pass

    parent = os.path.dirname(final.rstrip("/"))
    os.makedirs(parent, exist_ok=True)
    building = tempfile.mkdtemp(prefix=os.path.basename(final) + ".build-", dir=parent)
    try:
        def prog(name):
            out = _capture([gcc, f"-print-prog-name={name}"]).strip()
            return out if os.path.isabs(out) else shutil.which(out)

        # Programs, at the path gcc looks for them (drivers and binutils are
        # symlinks on Ubuntu: the jail gets the real file under the usual name).
        programs = {"/usr/bin/gcc": gcc, "/usr/bin/g++": gxx, "/usr/bin/as": prog("as"), "/usr/bin/ld": prog("ld")}
        for at, src in programs.items():
            if src is None:
                raise SandboxError(f"cannot find {os.path.basename(at)} for the compiler jail")
            _copy_into(building, at, source=os.path.realpath(src))
        # cc1, cc1plus, collect2, the LTO plugin... (not lto1: no -flto here)
        libexec = os.path.dirname(prog("cc1"))
        libgcc_dir = os.path.dirname(_capture([gcc, "-print-libgcc-file-name"]).strip())
        trees = [libexec, libgcc_dir, "/usr/include"]
        for top in trees:
            for dirpath, _dirs, files in os.walk(top, followlinks=True):
                for name in files:
                    path = os.path.join(dirpath, name)
                    if name in ("lto1", "lto-dump") or not os.path.isfile(path):
                        continue
                    _copy_into(building, path, source=os.path.realpath(path))
        # glibc and libstdc++ for static linking: start files and archives
        # (libm.a is a small linker script naming libm-X.a and libmvec.a).
        # Only glibc's own files (package libc6-dev), not every .a on the
        # system; without dpkg, every .a/.o of the multiarch folder.
        multiarch = _capture([gcc, "-print-multiarch"]).strip() or "x86_64-linux-gnu"
        libdir = f"/usr/lib/{multiarch}"
        dpkg = shutil.which("dpkg-query")
        listed = _capture([dpkg, "-L", "libc6-dev"]).split() if dpkg else []
        wanted = [p for p in listed if p.endswith((".a", ".o"))]
        if not wanted and os.path.isdir(libdir):
            wanted = [os.path.join(libdir, n) for n in os.listdir(libdir) if n.endswith((".a", ".o"))]
        for path in wanted:
            if os.path.isfile(path):
                # /lib is a link to /usr/lib on merged-/usr systems: one copy, under /usr/lib.
                real = os.path.realpath(path)
                _copy_into(building, real if real.startswith("/usr/") else path, source=real)
        # Shared libraries of every program in the jail (and the loader).
        elves = sorted(p for p in (os.path.join(dp, n) for dp, _d, fs in os.walk(building) for n in fs)
                       if _is_elf(p) and os.access(p, os.X_OK))
        host_paths = [os.path.join("/", os.path.relpath(p, building)) for p in elves]
        for lib in _shared_libs([os.path.realpath(p) if os.path.exists(p) else p for p in host_paths]
                                + [os.path.realpath(src) for src in programs.values()]):
            _copy_into(building, lib)
        # Where each compile gets its private folder: enterable, not listable.
        os.mkdir(os.path.join(building, "build"), 0o711)
        for dirpath, dirnames, filenames in os.walk(building):
            os.chmod(dirpath, 0o711 if os.path.basename(dirpath) == "build" else 0o755)
        with open(os.path.join(building, ".complete"), "w") as f:
            f.write(stamp)
        os.chmod(building, 0o755)
        if os.path.isdir(final):
            shutil.rmtree(final, ignore_errors=True)
        os.rename(building, final)
        return final
    except BaseException:
        shutil.rmtree(building, ignore_errors=True)
        raise


# ============================================================================
# The child side of fork()
# ============================================================================
def _close_inherited_fds(keep):
    """
    fork() copies EVERY open file descriptor into the child. If we left them
    open, the user's program could read or write our files and pipes.
    We close everything except the descriptors listed in `keep`.
    """
    try:
        fds = [int(name) for name in os.listdir("/proc/self/fd")]
    except OSError:
        fds = range(3, min(os.sysconf("SC_OPEN_MAX"), 65536))
    for fd in fds:
        if fd not in keep:
            try:
                os.close(fd)
            except OSError:
                pass   # includes the fd that listdir() itself used


def _reset_signals():
    """
    execve() keeps signals that are IGNORED and keeps the signal mask.
    Python ignores SIGPIPE and SIGXFSZ at start-up, so without this reset the
    user's program would inherit that: a file-size limit would then fail with an
    error code instead of killing the program. We restore the default action
    for every signal and unblock them all.
    """
    for number in signal.valid_signals():
        try:
            signal.signal(number, signal.SIG_DFL)
        except (OSError, ValueError, RuntimeError, OverflowError):
            pass   # SIGKILL and SIGSTOP can never be changed
    signal.pthread_sigmask(signal.SIG_SETMASK, set())


def _child_main(err_w, argv, env, stdio_fds, limits, chroot_dir, cwd, creds, no_network=False):
    """
    Runs ONLY inside the forked child. It never returns: it either becomes the
    user's program (execve) or exits with _exit().

    The pipe `err_w` is the child's way to talk to the parent. It was created
    with the close-on-exec flag, so the kernel closes it by itself the moment
    execve() succeeds. The parent sees "end of file" and knows exec worked.
    If something fails before that, we write a message into the pipe instead.
    """
    step = "start"

    def say(name, **details):
        message = {"ts": time.time(), "pid": os.getpid(), "step": name, "details": details}
        os.write(err_w, (json.dumps(message) + "\n").encode())

    try:
        # --- 1. own session and process group -------------------------------
        # setsid() makes this process the leader of a NEW session and a NEW
        # process group (its group id equals its pid). Now the parent can kill
        # the program AND everything it forks with a single killpg().
        step = "setsid"
        os.setsid()
        say("setsid", pgid=os.getpgrp(), sid=os.getsid(0))

        # --- 2. redirect stdin / stdout / stderr -----------------------------
        # dup2(old, new) makes file descriptor `new` point to the same open file
        # as `old`. Descriptors 0, 1, 2 are what every program reads/writes.
        step = "dup2"
        os.dup2(stdio_fds[0], 0)
        os.dup2(stdio_fds[1], 1)
        os.dup2(stdio_fds[2], 2)

        # --- 3. close everything else we inherited ---------------------------
        step = "close_fds"
        _close_inherited_fds(keep={0, 1, 2, err_w})
        step = "reset_signals"
        _reset_signals()
        say("stdio_ready", note="fds 0,1,2 redirected, other inherited fds closed, signals reset")

        # --- 4. resource limits (setrlimit) ----------------------------------
        # Limits are inherited through execve(), so they apply to the program.
        # soft == hard for most of them, so the program cannot raise them again.
        step = "setrlimit"
        applied = {}
        if limits.get("cpu_s"):
            # CPU time: at the soft limit the kernel sends SIGXCPU, one second
            # later (hard limit) SIGKILL.
            resource.setrlimit(resource.RLIMIT_CPU, (limits["cpu_s"], limits["cpu_s"] + 1))
            applied["RLIMIT_CPU_s"] = limits["cpu_s"]
        if limits.get("fsize_bytes") is not None:
            # Biggest file the program may write (stdout included). Writing
            # past it raises SIGXFSZ.
            resource.setrlimit(resource.RLIMIT_FSIZE, (limits["fsize_bytes"], limits["fsize_bytes"]))
            applied["RLIMIT_FSIZE_mb"] = limits["fsize_bytes"] // (1024 * 1024)
        if limits.get("nofile") is not None:
            # Number of open files.
            resource.setrlimit(resource.RLIMIT_NOFILE, (limits["nofile"], limits["nofile"]))
            applied["RLIMIT_NOFILE"] = limits["nofile"]
        if limits.get("nproc") is not None:
            # Number of processes+threads of this user. fork() fails with EAGAIN
            # once the limit is reached, which defuses fork bombs.
            resource.setrlimit(resource.RLIMIT_NPROC, (limits["nproc"], limits["nproc"]))
            applied["RLIMIT_NPROC"] = limits["nproc"]
        # Core dump size 0: a crashing program must not write a huge core file.
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        applied["RLIMIT_CORE"] = 0
        say("limits_applied", **applied)

        # --- 5. chroot: change what "/" means --------------------------------
        if chroot_dir:
            step = "chroot"
            os.chroot(chroot_dir)
            # chdir() right after chroot() is mandatory: otherwise the old
            # working directory would still point outside the jail.
            os.chdir("/")
        step = "chdir"
        os.chdir(cwd)
        if chroot_dir:
            say("chroot_done", new_root=os.path.basename(chroot_dir), cwd=os.getcwd())

        # --- 6. stop being root ----------------------------------------------
        if creds:
            step = "setuid"
            uid, gid = creds
            os.setgroups([])                 # forget all supplementary groups
            os.setresgid(gid, gid, gid)      # real, effective and saved gid
            os.setresuid(uid, uid, uid)      # real, effective and saved uid
            try:
                os.setresuid(0, 0, 0)        # must FAIL: root cannot come back
            except PermissionError:
                pass
            else:
                raise RuntimeError("privilege drop failed: process could become root again")
            say("privileges_dropped", uid=os.getuid(), euid=os.geteuid(), gid=os.getgid())

        # --- 7. no network ---------------------------------------------------
        # A seccomp filter makes socket() fail with EACCES from here on, for
        # this process, everything it execs and everything it forks.
        if no_network:
            step = "seccomp"
            _install_network_filter()
            say("network_blocked", note="seccomp: no network (socket -> EACCES); ptrace, mount, unshare, bpf, kexec, modules... -> EPERM; clone with CLONE_NEW* -> EPERM")

        # --- 8. address-space limit, applied LAST ----------------------------
        # RLIMIT_AS caps the total virtual memory. The child is still a copy of
        # the Python judge, which already maps a lot of memory. If we lowered
        # the limit early, Python itself could fail to allocate the few bytes it
        # needs for the steps above. So we build the message first, set the
        # limit, and only then write it and call execve().
        step = "setrlimit_as"
        as_bytes = limits.get("as_bytes")
        as_message = None
        if as_bytes:
            as_message = (json.dumps({
                "ts": time.time(), "pid": os.getpid(), "step": "address_space_limit_applied",
                "details": {"RLIMIT_AS_mb": as_bytes // (1024 * 1024)},
            }) + "\n").encode()
            resource.setrlimit(resource.RLIMIT_AS, (as_bytes, as_bytes))
            os.write(err_w, as_message)

        # --- 9. become the user's program ------------------------------------
        # execve() replaces this process image. On success it never returns, the
        # close-on-exec pipe closes, and the parent knows we are running.
        step = "execve"
        try:
            os.execve(argv[0], argv, env)
        except OSError as exc:
            os.write(err_w, b"EXECFAIL %d\n" % exc.errno)
            os._exit(126)
    except BaseException as exc:   # noqa: B902 - the child must never fall back into parent code
        try:
            text = f"{step}: {exc!r}".encode("utf-8", "replace")[:500]
            os.write(err_w, b"SETUPFAIL " + text + b"\n")
        except BaseException:
            pass
        os._exit(125)


# ============================================================================
# The parent side of fork(): start the child, watch it, collect the result
# ============================================================================
def _spawn(argv, *, events, label, stdin_path, stdout_path, stderr_path,
           limits, wall_limit_s, cwd, chroot_dir=None, creds=None, env=None, no_network=False,
           watch_dir=None):
    """
    Start `argv` in a sandboxed child, wait for it, and return a result dict.

    Always cleans up: the child's process group is killed and the child is
    reaped (wait4) even if an exception such as Ctrl-C happens in the middle.
    """
    env = env or {"PATH": "/usr/bin:/bin"}
    # Convert to bytes now: less work (and less memory use) in the child.
    argv_b = [os.fsencode(a) for a in argv]
    env_b = {os.fsencode(k): os.fsencode(v) for k, v in env.items()}

    stdin_fd = stdout_fd = stderr_fd = err_r = err_w = None
    pid = None
    reaped = False
    try:
        # These files are opened by the PARENT (which may be root) before fork,
        # so the unprivileged child needs no access to the directory they are in.
        stdin_fd = os.open(stdin_path, os.O_RDONLY)
        stdout_fd = os.open(stdout_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        stderr_fd = os.open(stderr_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        # A pipe for the child to report setup problems. Python creates pipes
        # with the close-on-exec flag already set.
        err_r, err_w = os.pipe()

        # ---------------------------------------------------------------- fork
        # fork() creates a copy of this process. It returns 0 in the child and
        # the child's pid in the parent.
        pid = os.fork()
        if pid == 0:
            try:
                _child_main(err_w, argv_b, env_b, (stdin_fd, stdout_fd, stderr_fd),
                            limits, chroot_dir, cwd, creds, no_network)
            finally:
                os._exit(127)   # unreachable in practice; never return into the parent's code

        # ------------------------------------------------------------- parent
        events.emit("fork", pid, label=label, child_pid=pid, argv=[os.path.basename(argv[0])] + list(argv[1:]))
        # The child owns its own copies of these descriptors now.
        for fd in (stdin_fd, stdout_fd, stderr_fd, err_w):
            os.close(fd)
        stdin_fd = stdout_fd = stderr_fd = err_w = None

        # Read what the child reports until the pipe closes (= execve worked).
        buffer = b""
        deadline = time.monotonic() + SETUP_TIMEOUT_S
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise SandboxError("child did not reach execve() in time")
            if not _wait_readable(err_r, left):
                continue
            chunk = os.read(err_r, 4096)
            if not chunk:
                break
            buffer += chunk

        exec_errno = None
        setup_error = None
        for line in buffer.split(b"\n"):
            if not line:
                continue
            if line.startswith(b"{"):
                msg = json.loads(line)
                details = dict(msg["details"])
                details["label"] = label
                events.emit(msg["step"], msg["pid"], msg["ts"], **details)
            elif line.startswith(b"EXECFAIL "):
                exec_errno = int(line.split()[1])
            elif line.startswith(b"SETUPFAIL "):
                setup_error = line[len(b"SETUPFAIL "):].decode("utf-8", "replace")

        if setup_error is not None or exec_errno is not None:
            # The child is exiting on its own; reap it so it does not become a zombie.
            os.waitpid(pid, 0)
            reaped = True
            if setup_error is not None:
                raise SandboxError(f"sandbox setup failed in child ({label}): {setup_error}")
            events.emit("exec_failed", pid, label=label, errno=exec_errno, error=os.strerror(exec_errno))
            return {
                "pid": pid, "pgid": pid, "wall_s": 0.0, "cpu_s": 0.0, "user_s": 0.0, "sys_s": 0.0,
                "maxrss_kb": 0, "peak_hwm_kb": None, "peak_vm_kb": None, "exited": False,
                "exit_code": None, "signal": None, "core_dumped": False, "watchdog_fired": False,
                "group_cpu_exceeded": False, "exec_errno": exec_errno, "stray_killed": 0, "orphans_reaped": 0,
            }

        events.emit("exec", pid, label=label, note="execve succeeded (close-on-exec pipe reached end of file)")

        # ----------------------------------------------------------- watchdog
        # Wait for the child WITHOUT blocking forever. waitid() with WNOWAIT
        # tells us that the child has finished but leaves it as a zombie, so
        # its pid cannot be reused yet while we clean up its process group.
        t_exec = time.monotonic()
        deadline = t_exec + wall_limit_s
        spin_until = t_exec + SPIN_SECONDS
        peak_vm = peak_hwm = 0
        fired = False
        group_cpu_exceeded = False
        # The whole group may use the CPU limit plus a small grace (the leader's
        # own RLIMIT_CPU normally ends a single-process program first, with SIGXCPU).
        cpu_budget = limits.get("cpu_s")
        next_group_check = t_exec + GROUP_CPU_CHECK_S
        disk_exceeded = None
        next_disk_check = t_exec
        while True:
            if os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None:
                break
            sample = _read_vm(pid)
            if sample:
                peak_vm = max(peak_vm, sample["peak_vm_kb"])
                peak_hwm = max(peak_hwm, sample["peak_hwm_kb"])
            now = time.monotonic()
            if cpu_budget and not fired and now >= next_group_check:
                next_group_check = now + GROUP_CPU_CHECK_S
                used = _group_cpu_s(pid)
                if used > cpu_budget + 0.5:
                    fired = group_cpu_exceeded = True
                    _kill_group(pid)
                    events.emit("group_cpu_limit", pid, label=label, cpu_s=round(used, 2), budget_s=cpu_budget,
                                action="SIGKILL sent to the whole process group")
                    continue
            if watch_dir and not fired and now >= next_disk_check:
                # Total size and number of files in the working folder (see
                # config.DISK_LIMIT_MB): RLIMIT_FSIZE only limits one file.
                next_disk_check = now + config.DISK_CHECK_S
                used, files = _dir_usage(watch_dir, config.DISK_FILES_LIMIT)
                if used > config.DISK_LIMIT_MB * 1024 * 1024 or files > config.DISK_FILES_LIMIT:
                    fired = True
                    disk_exceeded = {"mb": round(used / 1048576, 1), "files": files}
                    _kill_group(pid)
                    if creds:
                        _kill_uid(creds[0], creds[1])    # also writers that left the group
                    events.emit("disk_limit", pid, label=label, mb=disk_exceeded["mb"], files=files,
                                limit_mb=config.DISK_LIMIT_MB, limit_files=config.DISK_FILES_LIMIT,
                                action="SIGKILL sent to the whole process group")
                    continue
            if not fired and now >= deadline:
                # The program used too much wall-clock time. SIGKILL cannot be
                # caught or ignored. Sending it to the group also kills children.
                fired = True
                _kill_group(pid)
                events.emit("watchdog_fired", pid, label=label, wall_limit_s=round(wall_limit_s, 3),
                            action="SIGKILL sent to the whole process group")
            elif fired and now > deadline + 5.0:
                raise SandboxError("child could not be killed (stuck in the kernel?)")
            if now >= spin_until:
                time.sleep(POLL_SLEEP_S)
        wall_s = time.monotonic() - t_exec

        # The leader has exited but is still a zombie, so its process group id
        # is still reserved. Anything else left in the group is a stray.
        members = [(p, state) for p, state in group_members(pid) if p != pid]
        strays = [p for p, state in members if state != "Z"]
        orphans = 0
        if strays:
            _kill_group(pid)
            events.emit("stray_processes_killed", pid, label=label, count=len(strays), pids=strays[:10])
        if members:
            # Dead descendants were adopted by us (subreaper). Reap them now.
            orphans = _reap_group(pid, leader=pid)
            events.emit("orphans_reaped", pid, label=label, count=orphans)
        # Processes that left the group (setsid) are not in `members`: sweep
        # the whole sandbox uid (see _sweep_uid). Only with a dedicated uid:
        # without the uid drop, the uid is the judge's own.
        escaped = _sweep_uid(creds[0], creds[1], leader=pid) if creds else 0
        if escaped:
            events.emit("escaped_processes_killed", pid, label=label, count=escaped,
                        note="left the process group with setsid(); killed with kill(-1) as the sandbox uid")

        # wait4() reaps the zombie (the kernel frees its process-table slot) and
        # returns the exit status plus the resource usage of the child.
        _, status, usage = os.wait4(pid, 0)
        # A child that made itself traced (ptrace(PTRACE_TRACEME); the seccomp
        # filter refuses that, but it may be unavailable) reports "stopped"
        # here instead of ending. Kill it and wait again until it really ends.
        while os.WIFSTOPPED(status):
            _kill_group(pid)
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            _, status, usage = os.wait4(pid, 0)
        reaped = True

        exited = os.WIFEXITED(status)
        signaled = os.WIFSIGNALED(status)
        exit_code = os.WEXITSTATUS(status) if exited else None
        term_signal = os.WTERMSIG(status) if signaled else None
        core = os.WCOREDUMP(status) if signaled else False
        if exited:
            events.emit("exited", pid, label=label, exit_code=exit_code)
        else:
            events.emit("killed_by_signal", pid, label=label, signal=signal.Signals(term_signal).name,
                        number=term_signal, core_dumped=core)
        cpu_s = usage.ru_utime + usage.ru_stime
        events.emit("reaped", pid, label=label, cpu_user_ms=round(usage.ru_utime * 1000, 2),
                    cpu_sys_ms=round(usage.ru_stime * 1000, 2), wall_ms=round(wall_s * 1000, 2),
                    maxrss_kb=usage.ru_maxrss)

        return {
            "pid": pid, "pgid": pid, "wall_s": wall_s, "cpu_s": cpu_s,
            "user_s": usage.ru_utime, "sys_s": usage.ru_stime, "maxrss_kb": usage.ru_maxrss,
            "peak_hwm_kb": peak_hwm or None, "peak_vm_kb": peak_vm or None,
            "exited": exited, "exit_code": exit_code, "signal": term_signal, "core_dumped": core,
            "watchdog_fired": fired and not group_cpu_exceeded and not disk_exceeded,
            "group_cpu_exceeded": group_cpu_exceeded, "disk_exceeded": disk_exceeded,
            "exec_errno": None, "stray_killed": len(strays), "orphans_reaped": orphans, "escaped_killed": escaped,
        }
    finally:
        # ---- guaranteed cleanup, also when an exception is in flight --------
        if pid is not None and not reaped:
            _kill_group(pid)
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                os.waitpid(pid, 0)   # reap: no zombie, whatever happened
            except ChildProcessError:
                pass
        for fd in (stdin_fd, stdout_fd, stderr_fd, err_r, err_w):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


# ============================================================================
# Verdict logic
# ============================================================================
def _signal_text(number):
    return f"{signal.Signals(number).name} ({signal.strsignal(number)})"


def _measured_memory(result, floor_kb):
    """
    Peak memory of the PROGRAM, in KB, and where the number came from.

    Gotcha: after fork()+exec() the kernel's ru_maxrss never goes below the
    size of the forked copy of the judge (here: `floor_kb`). So a tiny program
    would look as big as the judge. We measured that floor with a do-nothing
    program. If ru_maxrss is above it, it is the real peak. If not, we use the
    peak that we sampled from /proc while the program ran.
    """
    raw = result["maxrss_kb"]
    if raw > floor_kb * 1.05 + 256:
        return raw, "ru_maxrss"
    if result["peak_hwm_kb"]:
        return result["peak_hwm_kb"], "sampled /proc VmHWM"
    return None, "below measurement floor"


def _memory_exhausted(result, mem_kb, eff, as_limit_kb, stderr_head):
    """
    Did the program die because it ran out of memory?

    When RLIMIT_AS is hit, malloc() returns NULL or mmap() fails, and the
    program usually crashes with a signal or prints an error. The kernel does
    not say "out of memory", so we look for the clues it leaves behind.
    """
    if mem_kb is not None and mem_kb > eff["memory_kb"]:
        return True, f"peak memory {mem_kb // 1024} MB is over the {eff['memory_kb'] // 1024} MB limit"
    if mem_kb is not None and mem_kb >= config.MLE_RSS_RATIO * as_limit_kb:
        return True, f"died while using {mem_kb // 1024} MB of a {as_limit_kb // 1024} MB limit"
    if result["peak_vm_kb"] and result["peak_vm_kb"] >= config.MLE_VM_RATIO * as_limit_kb:
        return True, "address space limit reached (virtual size hit RLIMIT_AS)"
    if any(sig in stderr_head for sig in config.MLE_STDERR_SIGNATURES):
        return True, "allocation failed (out-of-memory message on stderr)"
    return False, ""


def classify_run(result, eff, as_limit_kb, mem_kb, stderr_head, output_bytes=0):
    """
    Turn the raw facts about a finished run into (verdict, message).
    Returns (None, "") when the program ran fine and only its output remains
    to be compared.
    """
    time_ms = result["cpu_s"] * 1000.0

    # 0. execve itself failed. ENOMEM means the program's static memory did not
    #    even fit under RLIMIT_AS, for example `static char a[1 << 30];`.
    if result["exec_errno"] is not None:
        if result["exec_errno"] == errno.ENOMEM:
            return config.MEMORY_LIMIT_EXCEEDED, "program could not be loaded: its static memory exceeds the limit"
        raise SandboxError(f"execve failed: {os.strerror(result['exec_errno'])}")

    # 0b. Output Limit Exceeded. stdout and stderr are files, so RLIMIT_FSIZE
    #     stops them at OUTPUT_LIMIT_MB: the write that would pass it fails,
    #     with SIGXFSZ (default: the program dies) or, if the program ignores
    #     that signal (Python does), with errno EFBIG. Either way the file is
    #     now full, which is what we check, before anything else: a program
    #     that floods its output and then crashes or loops is OLE first.
    if result.get("disk_exceeded"):
        d = result["disk_exceeded"]
        return (config.OUTPUT_LIMIT_EXCEEDED,
                f"wrote {d['mb']} MB in {d['files']} file(s) in its folder; the limits are "
                f"{config.DISK_LIMIT_MB} MB and {config.DISK_FILES_LIMIT} files")
    limit = config.OUTPUT_LIMIT_MB * 1024 * 1024
    if output_bytes >= limit:
        how = "SIGXFSZ" if result["signal"] == signal.SIGXFSZ else "the write failed with EFBIG"
        return (config.OUTPUT_LIMIT_EXCEEDED,
                f"printed {config.OUTPUT_LIMIT_MB} MB, the output limit; RLIMIT_FSIZE stopped it ({how})")

    # 1. The watchdog had to kill it: the whole group used too much CPU
    #    (e.g. a fork bomb: many processes, each under its own RLIMIT_CPU) ...
    if result.get("group_cpu_exceeded"):
        return (config.TIME_LIMIT_EXCEEDED,
                f"the program and the processes it started used more than {eff['time_ms']} ms of CPU time together")
    #    ... or too much wall-clock time (sleeping, blocked, or starved).
    if result["watchdog_fired"]:
        return (config.TIME_LIMIT_EXCEEDED,
                f"killed by the watchdog after {result['wall_s']:.2f} s of wall-clock time "
                f"({time_ms:.0f} ms of CPU)")

    abnormal = False
    reason = ""
    if result["signal"] is not None:
        sig = result["signal"]
        abnormal = True
        if sig == signal.SIGXCPU:
            return config.TIME_LIMIT_EXCEEDED, f"CPU time limit reached (SIGXCPU), limit {eff['time_ms']} ms"
        if sig == signal.SIGKILL and time_ms >= eff["time_ms"]:
            return config.TIME_LIMIT_EXCEEDED, "killed after using all its CPU time"
        reason = f"terminated by signal {_signal_text(sig)}"
        if sig == signal.SIGXFSZ:
            reason = "wrote more than the allowed file size (SIGXFSZ)"
    elif result["exit_code"] != 0:
        abnormal = True
        reason = f"exited with code {result['exit_code']}"

    # 2. Memory: a program that died abnormally may have run out of memory.
    if abnormal:
        exhausted, why = _memory_exhausted(result, mem_kb, eff, as_limit_kb, stderr_head)
        if exhausted:
            return config.MEMORY_LIMIT_EXCEEDED, why
    elif mem_kb is not None and mem_kb > eff["memory_kb"]:
        return config.MEMORY_LIMIT_EXCEEDED, f"peak memory {mem_kb // 1024} MB is over the limit"

    # 3. CPU time measured by the kernel, compared with the exact millisecond limit.
    if time_ms > eff["time_ms"]:
        return config.TIME_LIMIT_EXCEEDED, f"used {time_ms:.0f} ms of CPU, limit {eff['time_ms']} ms"

    # 4. Plain crashes.
    if abnormal:
        lines = stderr_head.decode("utf-8", "replace").strip().splitlines()
        extra = ""
        if lines:
            # A Python traceback ends with the useful line ("ZeroDivisionError: ...").
            # For other programs the first line is the most useful one.
            line = lines[-1] if lines[0].startswith("Traceback") else lines[0]
            extra = f": {line[:120]}"
        return config.RUNTIME_ERROR, reason + extra

    return None, ""


# ============================================================================
# The Sandbox: one private working area for one submission
# ============================================================================
class Sandbox:
    """
    Layout of the private temp directory (T = Sandbox.tmp):

        T/build/   source file + compiler output   (owned by the sandbox user)
        T/io/      stdout / stderr of every run    (root only, opened by the parent)
        T/root/    the chroot jail for user code
            prog | main.py (+ runtime libs for Python)   read-only for the user
            work/  the only place the program may write; wiped before each test

    Use it as a context manager so cleanup() always runs:
        with Sandbox("cpp", 1000, 256, events) as sb: ...
    """

    def __init__(self, language, time_limit_ms, memory_limit_mb, events=None, uid_slot=0):
        if language not in config.LANGUAGES:
            raise SandboxError(f"unsupported language: {language}")
        self.language = language
        self.events = events or EventLog()
        self.iso = get_isolation()
        self.subreaper = _become_subreaper()
        self.eff = config.effective_limits(language, time_limit_ms, memory_limit_mb)
        self.tmp = None
        self.compile_dir = None   # private folder inside the compiler jail
        # Each worker passes its own slot number, so user code of different
        # workers runs under different uids and their process quotas stay apart.
        self.uid_slot = uid_slot
        self._creds = ((config.SANDBOX_UID + uid_slot, config.SANDBOX_GID + uid_slot)
                       if self.iso.drop_privileges else None)

    # ------------------------------------------------------------- lifecycle
    def __enter__(self):
        try:
            self._create_dirs()
        except BaseException:
            self.cleanup()
            raise
        return self

    def __exit__(self, exc_type, exc, tb):
        self.cleanup()
        return False

    def _chown(self, path):
        """Give a path to the sandbox user (only meaningful when we are root)."""
        if self._creds:
            os.chown(path, self._creds[0], self._creds[1])

    def _create_dirs(self):
        # mkdtemp creates a directory only we can enter (mode 0700) and picks a
        # unique random name, so two submissions never share a folder.
        self.tmp = tempfile.mkdtemp(prefix="judge-", dir=config.TMP_ROOT)
        os.chmod(self.tmp, 0o755)   # the sandbox user must be able to walk through it
        self.build_dir = os.path.join(self.tmp, "build")
        self.io_dir = os.path.join(self.tmp, "io")
        self.root_dir = os.path.join(self.tmp, "root")
        self.work_dir = os.path.join(self.root_dir, "work")
        os.mkdir(self.build_dir, 0o700)
        self._chown(self.build_dir)
        os.mkdir(self.io_dir, 0o700)
        os.mkdir(self.root_dir, 0o755)
        os.mkdir(self.work_dir, 0o700)
        self._chown(self.work_dir)
        self.events.emit("sandbox_created", directory=self.tmp, isolation=self.iso.level,
                         language=self.language, subreaper=self.subreaper,
                         uid=self._creds[0] if self._creds else None, time_limit_ms=self.eff["time_ms"],
                         memory_limit_mb=self.eff["memory_kb"] // 1024)

    def cleanup(self):
        """Delete the temp directory. Safe to call twice; never raises."""
        if self.compile_dir is not None:
            shutil.rmtree(self.compile_dir, ignore_errors=True)
            self.compile_dir = None
        if self.tmp is None:
            return
        path, self.tmp = self.tmp, None
        # Directories that user code created may have strange permissions;
        # make them enterable first, then delete the whole tree.
        for dirpath, _dirs, _files in os.walk(path):
            try:
                os.chmod(dirpath, 0o700)
            except OSError:
                pass
        shutil.rmtree(path, ignore_errors=True)
        self.events.emit("cleanup", directory=path, removed=not os.path.exists(path))

    # --------------------------------------------------------------- compile
    def compile(self, source_text):
        """
        Compile the source. Returns {"ok", "message", "time_ms", "skipped"}.
        C and C++ are compiled by running gcc/g++ in the same kind of sandboxed
        child as user programs (limits, own process group, unprivileged user):
        a compiler reads untrusted text, so it must not run with extra rights.
        """
        lang = config.LANGUAGES[self.language]
        source_path = os.path.join(self.build_dir, lang["source_name"])
        with open(source_path, "w", encoding="utf-8", newline="") as f:
            f.write(source_text)
        self._chown(source_path)

        if lang["compiler"] is None:
            # Interpreted language: just put the script into the jail.
            script = os.path.join(self.root_dir, "main.py")
            shutil.copyfile(source_path, script)
            os.chmod(script, 0o644)
            if self.iso.chroot:
                _link_tree(_python_runtime_cache(), self.root_dir)
            self.events.emit("compile_skipped", language=self.language, note="interpreted language")
            return {"ok": True, "message": "", "time_ms": 0, "skipped": True}

        argv = list(lang["compiler"])
        compiler = shutil.which(argv[0])
        if compiler is None:
            raise SandboxError(f"compiler not found: {argv[0]}")
        build_host, build_seen, jail = self.build_dir, self.build_dir, None
        if self.iso.chroot:
            # Compile inside the toolchain jail: the preprocessor can only open
            # the toolchain and this submission's own folder (see _toolchain_cache).
            jail = _toolchain_cache()
            build_host = tempfile.mkdtemp(prefix="c-", dir=os.path.join(jail, "build"))
            self.compile_dir = build_host
            self._chown(build_host)
            build_seen = "/build/" + os.path.basename(build_host)
            shutil.copyfile(source_path, os.path.join(build_host, lang["source_name"]))
            self._chown(os.path.join(build_host, lang["source_name"]))
            argv[0] = "/usr/bin/" + os.path.basename(argv[0])
        else:
            argv[0] = compiler
        out_path = os.path.join(self.io_dir, "compile.out")
        err_path = os.path.join(self.io_dir, "compile.err")
        self.events.emit("compile_start", command=" ".join([os.path.basename(argv[0])] + argv[1:]))
        result = _spawn(
            argv, events=self.events, label="compile",
            stdin_path=os.devnull, stdout_path=out_path, stderr_path=err_path,
            limits={
                "cpu_s": config.COMPILE_TIME_LIMIT_S + 1,
                "as_bytes": config.COMPILE_MEMORY_MB * 1024 * 1024,
                "fsize_bytes": config.COMPILE_OUTPUT_FSIZE_MB * 1024 * 1024,
                "nofile": config.COMPILE_NOFILE_LIMIT,
                # No NPROC limit here: gcc starts cc1, as and ld as child
                # processes, and on a normal desktop the user already owns more
                # processes than any small limit would allow.
            },
            wall_limit_s=config.COMPILE_TIME_LIMIT_S,
            cwd=build_seen, chroot_dir=jail, creds=self._creds,
            env={"PATH": "/usr/bin:/bin", "TMPDIR": build_seen, "HOME": build_seen, "LANG": "C"},
            no_network=self.iso.no_network,
        )
        time_ms = round(result["wall_s"] * 1000)

        def read_text(path):
            with open(path, "rb") as f:
                data = f.read(config.COMPILE_MESSAGE_MAX_CHARS * 4)
            text = data.decode("utf-8", errors="replace").replace(build_seen + "/", "")
            return text[:config.COMPILE_MESSAGE_MAX_CHARS]

        if result["exec_errno"] is not None:
            raise SandboxError(f"could not start the compiler: {os.strerror(result['exec_errno'])}")
        if result["watchdog_fired"]:
            return {"ok": False, "time_ms": time_ms, "skipped": False,
                    "message": f"Compilation timed out after {config.COMPILE_TIME_LIMIT_S} s"}
        if result["signal"] is not None:
            return {"ok": False, "time_ms": time_ms, "skipped": False,
                    "message": f"The compiler was killed by {_signal_text(result['signal'])}\n"
                               + read_text(err_path)}
        if result["exit_code"] != 0:
            return {"ok": False, "time_ms": time_ms, "skipped": False,
                    "message": read_text(err_path) or "The compiler failed without a message"}

        built = os.path.join(build_host, "prog")
        if not os.path.isfile(built):
            return {"ok": False, "time_ms": time_ms, "skipped": False,
                    "message": "The compiler produced no program"}
        # Copy the binary into the jail. The copy is made by the parent, so it is
        # owned by root (or by us): the program cannot modify its own file.
        target = os.path.join(self.root_dir, "prog")
        shutil.copyfile(built, target)
        os.chmod(target, 0o755)
        # Warnings (exit code 0) are kept: they are useful for the student.
        return {"ok": True, "message": read_text(err_path), "time_ms": time_ms, "skipped": False}

    # ------------------------------------------------------------------ run
    def _reset_work_dir(self):
        """Give every test a fresh, empty working directory."""
        for dirpath, _dirs, _files in os.walk(self.work_dir):
            try:
                os.chmod(dirpath, 0o700)
            except OSError:
                pass
        shutil.rmtree(self.work_dir, ignore_errors=True)
        os.mkdir(self.work_dir, 0o700)
        self._chown(self.work_dir)

    def _run_command(self):
        """The command line of the user's program as seen from INSIDE the jail."""
        if self.iso.chroot:
            base, cwd = "", "/work"
        else:
            base, cwd = self.root_dir, self.work_dir
        if self.language == "python":
            # -I isolated mode (ignore PYTHON* environment and user site dir)
            # -S do not import the site module (faster start, nothing extra)
            # -B do not try to write .pyc files
            return [_python_interpreter(), "-I", "-S", "-B", f"{base}/main.py"], cwd
        return [f"{base}/prog"], cwd

    def _maxrss_floor_kb(self):
        """
        Measure the ru_maxrss floor (see _measured_memory) by running a program
        that does nothing through the very same fork()+exec() path.
        """
        true_path = shutil.which("true")
        if true_path is None:
            return 0
        out = os.path.join(self.io_dir, "floor.out")
        result = _spawn([true_path], events=EventLog(), label="calibration",
                        stdin_path=os.devnull, stdout_path=out, stderr_path=out,
                        limits={}, wall_limit_s=5.0, cwd=self.io_dir, env={"PATH": "/usr/bin:/bin"},
                        # Same setup as a real test: installing the seccomp
                        # filter touches pages too, which ru_maxrss counts.
                        no_network=self.iso.no_network)
        return result["maxrss_kb"]

    def run_test(self, index, input_path, expected_path, checker=None):
        """
        Run the program on one test and return a result dict (see below).
        checker: how outputs are compared ("exact", "tokens" or "float", see compare.py).
        """
        self._reset_work_dir()
        floor_kb = self._maxrss_floor_kb()
        stdout_path = os.path.join(self.io_dir, "stdout.txt")
        stderr_path = os.path.join(self.io_dir, "stderr.txt")
        argv, cwd = self._run_command()
        as_limit_kb = self.eff["memory_kb"]

        result = _spawn(
            argv, events=self.events, label=f"test {index}",
            stdin_path=input_path, stdout_path=stdout_path, stderr_path=stderr_path,
            limits={
                "cpu_s": self.eff["cpu_s"],
                "as_bytes": as_limit_kb * 1024,
                "fsize_bytes": config.FSIZE_LIMIT_MB * 1024 * 1024,
                "nofile": config.NOFILE_LIMIT,
                "nproc": config.NPROC_LIMIT,
            },
            wall_limit_s=self.eff["wall_s"], cwd=cwd,
            chroot_dir=self.root_dir if self.iso.chroot else None,
            creds=self._creds,
            env={"PATH": "/usr/bin:/bin", "HOME": cwd, "LANG": "C.UTF-8", "PYTHONIOENCODING": "utf-8"},
            no_network=self.iso.no_network,
            watch_dir=self.work_dir,
        )

        with open(stderr_path, "rb") as f:
            stderr_head = f.read(STDERR_HEAD_BYTES)
        # The first bytes of the program's output. Only the web API's "run on the
        # PUBLIC sample" feature shows it (to draw a diff); for hidden tests it is
        # never stored or sent anywhere.
        with open(stdout_path, "rb") as f:
            stdout_head = f.read(STDOUT_HEAD_BYTES)
        mem_kb, mem_source = _measured_memory(result, floor_kb)
        output_bytes = max(os.path.getsize(stdout_path), os.path.getsize(stderr_path))
        verdict, message = classify_run(result, self.eff, as_limit_kb, mem_kb, stderr_head, output_bytes)
        if verdict is None:
            comparison = compare_outputs(expected_path, stdout_path, checker)
            if comparison["equal"]:
                verdict, message = config.ACCEPTED, "output matches"
            else:
                verdict = config.WRONG_ANSWER
                message = difference_message(comparison)

        return {
            "test": index,
            "verdict": verdict,
            "message": message,
            "time_ms": round(result["cpu_s"] * 1000),
            "wall_ms": round(result["wall_s"] * 1000),
            "memory_kb": mem_kb,
            "memory_source": mem_source,
            "exit_code": result["exit_code"],
            "signal": signal.Signals(result["signal"]).name if result["signal"] else None,
            "stderr": stderr_head.decode("utf-8", "replace")[:500],
            "stdout": stdout_head.decode("utf-8", "replace"),
            "pgid": result["pgid"],
            "stray_processes_killed": result["stray_killed"],
            "orphans_reaped": result["orphans_reaped"],
            "escaped_processes_killed": result.get("escaped_killed", 0),
        }


# ============================================================================
# Problems and the judging loop
# ============================================================================
def load_problem(slug_or_path):
    """Load problems/<slug>/ (or any folder path) into a dict."""
    path = slug_or_path if os.path.isdir(slug_or_path) else os.path.join(config.PROBLEMS_DIR, slug_or_path)
    meta_path = os.path.join(path, "meta.json")
    if not os.path.isfile(meta_path):
        raise ProblemError(f"problem not found: {slug_or_path} (no meta.json in {path})")
    with open(meta_path, encoding="utf-8") as f:
        meta = json.load(f)
    tests_dir = os.path.join(path, "tests")
    numbers = sorted(int(m.group(1)) for m in
                     (re.fullmatch(r"(\d+)\.in", n) for n in os.listdir(tests_dir)) if m)
    if not numbers:
        raise ProblemError(f"problem {slug_or_path} has no tests")
    tests = []
    for n in numbers:
        in_path = os.path.join(tests_dir, f"{n}.in")
        out_path = os.path.join(tests_dir, f"{n}.out")
        if not os.path.isfile(out_path):
            raise ProblemError(f"missing {out_path}")
        tests.append({"index": n, "input": in_path, "expected": out_path})
    return {
        "slug": meta.get("slug", os.path.basename(path)),
        "title": meta.get("title", os.path.basename(path)),
        "time_limit_ms": int(meta.get("time_limit_ms", config.DEFAULT_TIME_LIMIT_MS)),
        "memory_limit_mb": int(meta.get("memory_limit_mb", config.DEFAULT_MEMORY_LIMIT_MB)),
        "checker": normalize_checker(meta.get("checker")),
        "tests": tests,
    }


def judge_submission(problem, language, source_text, on_event=None, on_test=None, uid_slot=None):
    """
    Judge one submission completely and return a result dict:

      verdict, message, problem, language, isolation, isolation_detail,
      compile {ok, message, time_ms}, tests [per-test results],
      total_tests, tests_run, time_ms (max), memory_kb (max),
      failed_test (number or None), events [lifecycle events]

    Stops at the first test that is not Accepted.

    on_event(event)   is called for every lifecycle event as it happens.
    on_test(outcome)  is called right after each test finishes (the workers use
                      it to save every test result to the database immediately).
    uid_slot          which sandbox uid to use (worker number, see config.py).
    """
    if uid_slot is None:
        # Not a server worker (a test tool or the CLI): a uid of its own, so a
        # tool run beside the server never shares, or sweeps, a worker's uid.
        uid_slot = config.CLI_UID_SLOT
    if isinstance(problem, str):
        problem = load_problem(problem)
    events = EventLog(on_event)
    iso = get_isolation()
    result = {
        "verdict": config.PENDING, "message": "", "problem": problem["slug"], "language": language,
        "isolation": iso.level, "isolation_detail": iso.description,
        "compile": None, "tests": [], "total_tests": len(problem["tests"]), "tests_run": 0,
        "time_ms": 0, "memory_kb": None, "failed_test": None, "events": events.events,
    }
    events.emit("judging_started", problem=problem["slug"], language=language, verdict=config.RUNNING)

    with Sandbox(language, problem["time_limit_ms"], problem["memory_limit_mb"], events,
                 uid_slot=uid_slot) as sandbox:
        compiled = sandbox.compile(source_text)
        result["compile"] = compiled
        if not compiled["ok"]:
            result["verdict"] = config.COMPILATION_ERROR
            result["message"] = compiled["message"]
        else:
            result["verdict"] = config.ACCEPTED
            result["message"] = "all tests passed"
            for test in problem["tests"]:
                events.emit("test_start", test=test["index"])
                outcome = sandbox.run_test(test["index"], test["input"], test["expected"],
                                           problem.get("checker"))
                events.emit("test_result", test=test["index"], verdict=outcome["verdict"],
                            time_ms=outcome["time_ms"], memory_kb=outcome["memory_kb"])
                result["tests"].append(outcome)
                if on_test is not None:
                    on_test(outcome)
                result["tests_run"] += 1
                result["time_ms"] = max(result["time_ms"], outcome["time_ms"])
                if outcome["memory_kb"] is not None:
                    result["memory_kb"] = max(result["memory_kb"] or 0, outcome["memory_kb"])
                if outcome["verdict"] != config.ACCEPTED:
                    result["verdict"] = outcome["verdict"]
                    result["message"] = f"test {test['index']}: {outcome['message']}"
                    result["failed_test"] = test["index"]
                    break
    events.emit("final_verdict", verdict=result["verdict"], failed_test=result["failed_test"])
    return result
