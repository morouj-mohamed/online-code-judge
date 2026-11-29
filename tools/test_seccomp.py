#!/usr/bin/env python3
"""
tools/test_seccomp.py - one check per system call on the seccomp denylist.

It writes ONE small C program that calls each refused system call directly
(syscall(SYS_x, ...), so no libc wrapper can hide the result), judges it in the
real sandbox, and reads one line per call from its stderr: the return value
and errno. Every call must fail with the errno the filter promises (EPERM for
the dangerous ones, EACCES for the network, ENOSYS for clone3). It also checks
that ordinary work still works: fork(), a thread, and reading the input.

Usage:  python3 tools/test_seccomp.py
Exit status: 0 if every row passed.
"""

import os
import platform
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from judge import sandbox  # noqa: E402

# (name, expected errno name, arguments)   arguments are harmless on purpose:
# if a call got through, it must not do anything real.
CALLS = [
    ("socket", "EACCES", "AF_INET, SOCK_STREAM, 0"),
    ("io_uring_setup", "EACCES", "1, 0"),
    ("io_uring_enter", "EPERM", "-1, 0, 0, 0, 0, 0"),
    ("io_uring_register", "EPERM", "-1, 0, 0, 0"),
    ("ptrace", "EPERM", "0, 0, 0, 0"),
    ("process_vm_readv", "EPERM", "1, 0, 0, 0, 0, 0"),
    ("process_vm_writev", "EPERM", "1, 0, 0, 0, 0, 0"),
    ("mount", "EPERM", '"none", "/", "tmpfs", 0, 0'),
    ("umount2", "EPERM", '"/", 0'),
    ("pivot_root", "EPERM", '"/", "/"'),
    ("chroot", "EPERM", '"/"'),
    ("unshare", "EPERM", "CLONE_NEWUSER"),
    ("setns", "EPERM", "-1, 0"),
    ("bpf", "EPERM", "0, 0, 0"),
    ("perf_event_open", "EPERM", "0, 0, -1, -1, 0"),
    ("userfaultfd", "EPERM", "0"),
    ("keyctl", "EPERM", "0, 0, 0, 0, 0"),
    ("add_key", "EPERM", "0, 0, 0, 0, 0"),
    ("request_key", "EPERM", "0, 0, 0, 0"),
    ("kexec_load", "EPERM", "0, 0, 0, 0"),
    ("init_module", "EPERM", "0, 0, 0"),
    ("finit_module", "EPERM", "-1, 0, 0"),
    ("delete_module", "EPERM", '"x", 0'),
    ("reboot", "EPERM", "0, 0, 0, 0"),
    ("swapon", "EPERM", '"/x", 0'),
    ("swapoff", "EPERM", '"/x"'),
    ("acct", "EPERM", "0"),
    ("quotactl", "EPERM", "0, 0, 0, 0"),
    ("name_to_handle_at", "EPERM", '-100, ".", 0, 0, 0'),
    ("open_by_handle_at", "EPERM", "-1, 0, 0"),
    ("personality", "EPERM", "0xffffffff"),
    ("kcmp", "EPERM", "1, 1, 0, 0, 0"),
    ("mbind", "EPERM", "0, 0, 0, 0, 0, 0"),
    ("set_mempolicy", "EPERM", "0, 0, 0"),
    ("get_mempolicy", "EPERM", "0, 0, 0, 0, 0"),
    ("migrate_pages", "EPERM", "0, 0, 0, 0"),
    ("move_pages", "EPERM", "0, 0, 0, 0, 0, 0"),
    ("set_mempolicy_home_node", "EPERM", "0, 0, 0, 0"),
    ("clone3", "ENOSYS", "0, 0"),
]
if platform.machine() == "x86_64":
    CALLS += [("iopl", "EPERM", "3"), ("ioperm", "EPERM", "0, 1, 1")]


def program():
    lines = ["#define _GNU_SOURCE", "#include <errno.h>", "#include <pthread.h>", "#include <sched.h>",
             "#include <stdio.h>", "#include <sys/socket.h>", "#include <sys/syscall.h>", "#include <sys/wait.h>",
             "#include <unistd.h>",
             "#ifndef SYS_set_mempolicy_home_node", "#define SYS_set_mempolicy_home_node 450", "#endif",
             "#ifndef SYS_clone3", "#define SYS_clone3 435", "#endif",
             "static void *worker(void *a) { return a; }",
             "int main(void) {", "    long r;"]
    for name, _want, args in CALLS:
        # one number per call: its errno if it failed, 0 if it went through (the judge keeps only
        # the first 500 characters of stderr, so the report has to be short)
        lines.append(f'    errno = 0; r = syscall(SYS_{name}, {args}); fprintf(stderr, "%d ", r == -1 ? errno : 0);')
    lines += ['    pid_t p = fork(); if (p == 0) _exit(0); int st = -1; waitpid(p, &st, 0);',
              '    fprintf(stderr, "%d ", (p > 0 && st == 0) ? 0 : 1);',
              '    pthread_t t; int e = pthread_create(&t, NULL, worker, NULL); if (!e) pthread_join(t, NULL);',
              '    fprintf(stderr, "%d\\n", e ? 1 : 0);',
              '    long long a, b; if (scanf("%lld %lld", &a, &b) != 2) return 1; printf("%lld\\n", a + b);',
              "    return 0;", "}"]
    return "\n".join(lines) + "\n"


def main():
    import errno as errno_mod
    iso = sandbox.get_isolation()
    print(f"Isolation: {iso.description}\n")
    result = sandbox.judge_submission(sandbox.load_problem("sum-two"), "c", program())
    if not result["tests"]:
        print(f"the probe did not run: {result['verdict']}: {result['message'][:300]}")
        return 1
    numbers = [int(x) for x in result["tests"][0]["stderr"].split() if x.lstrip("-").isdigit()]
    numbers += [None] * (len(CALLS) + 2 - len(numbers))     # the program died before reporting the rest
    rows, ok_all = [], True
    for (name, want, _args), err in zip(CALLS, numbers):
        ok = err == getattr(errno_mod, want)
        ok_all &= ok
        got = ("no report" if err is None else "went through!" if err == 0
               else errno_mod.errorcode.get(err, str(err)))
        rows.append((name, want, got, "PASS" if ok else "FAIL"))
    for name, broken in zip(("fork", "thread"), numbers[len(CALLS):]):
        ok_all &= broken == 0
        rows.append((name, "works", "ok" if broken == 0 else "no report" if broken is None else "broken",
                     "PASS" if broken == 0 else "FAIL"))
    ok_verdict = result["verdict"] == "Accepted"
    ok_all &= ok_verdict
    rows.append(("program", "Accepted", result["verdict"], "PASS" if ok_verdict else "FAIL"))
    w = max(len(r[0]) for r in rows)
    print(f"{'system call'.ljust(w)}  {'expected':9} {'got':14} result")
    for name, want, got, res in rows:
        print(f"{name.ljust(w)}  {want:9} {got:14} {res}")
    passed = sum(r[3] == "PASS" for r in rows)
    print(f"\n{passed}/{len(rows)} passed")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
