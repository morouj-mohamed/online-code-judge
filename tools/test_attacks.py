#!/usr/bin/env python3
"""
tools/test_attacks.py - attack the sandbox like a malicious student would.

Every row is a program that tries to break something: read the server's files
or the hidden tests, become root again, kill the judge or another student's
program, escape the process group, exhaust processes, memory, disk, files or
file descriptors, reach the network, or hang forever. Each one is judged in the
real sandbox, and the test checks the verdict AND, where it matters, what is
left afterwards: no process of the sandbox uid still running, no zombie, and
the NEXT student on the same worker still judged correctly.

Usage:  python3 tools/test_attacks.py          (as root, like the server)
Exit status: 0 if every attack was stopped.
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from judge import sandbox  # noqa: E402

A, WA, TLE, MLE, RE, CE, OLE = (config.ACCEPTED, config.WRONG_ANSWER, config.TIME_LIMIT_EXCEEDED,
                                config.MEMORY_LIMIT_EXCEEDED, config.RUNTIME_ERROR, config.COMPILATION_ERROR,
                                config.OUTPUT_LIMIT_EXCEEDED)
TESTS = os.path.join(config.BASE_DIR, "tests")
SOLVE_C = 'long long a, b; if (scanf("%lld %lld", &a, &b) != 2) return 1; printf("%lld\\n", a + b);'
SOLVE_PY = "a, b = map(int, input().split())\nprint(a + b)\n"
HIDDEN = os.path.join(config.PROBLEMS_DIR, "sum-two", "tests", "1.out")


def c(body, includes=("stdio.h",)):
    head = "".join(f"#include <{h}>\n" for h in includes)
    return f"#define _GNU_SOURCE\n{head}int main(void) {{\n{body}\n    {SOLVE_C}\n    return 0;\n}}\n"


def file(name):
    with open(os.path.join(TESTS, name), encoding="utf-8") as f:
        return f.read()


ESCAPE = c("""    if (fork() == 0) { setsid(); if (fork() == 0) { for (int i = 0; i < 60; i++) sleep(1); _exit(0); } _exit(0); }""",
           ("stdio.h", "unistd.h"))
SABOTEUR = c("""    if (fork() == 0) { setsid(); if (fork() == 0) { for (int i = 0; i < 400; i++) { usleep(100000); kill(-1, SIGKILL); } _exit(0); } _exit(0); }""",
             ("stdio.h", "unistd.h", "signal.h"))

# (group, attack, what it tries, language, source, expected verdict, text in the message or "", extra check)
ATTACKS = [
    ("File system (chroot)", "read /etc/passwd", "read a file of the server", "python",
     "print(open('/etc/passwd').read())\n", RE, "FileNotFoundError", None),
    ("File system (chroot)", "read a hidden test at run time", "open the expected answer by its real path", "python",
     f"print(open({HIDDEN!r}).read())\n", RE, "FileNotFoundError", None),
    ("File system (chroot)", "#include a hidden test", "make the compiler print it in an error", "c",
     f'int main(void) {{ const char *x =\n#include "{HIDDEN}"\n; return 0; }}\n', CE, "No such file", None),
    ("File system (chroot)", "look around /", "find the server's folders", "python",
     "import os\nseen = set(os.listdir('/')) & {'etc', 'app', 'data', 'home', 'root', 'proc', 'sys', 'dev'}\n"
     "print('LEAK ' + str(seen)) if seen else None\n" + SOLVE_PY, A, "", None),
    ("File system (chroot)", "write outside its folder", "create a file in the jail's /", "python",
     "open('/planted.txt', 'w').write('x')\n", RE, "PermissionError", None),
    ("File system (chroot)", "read /proc", "inspect other processes", "python",
     "print(open('/proc/1/cmdline').read())\n", RE, "FileNotFoundError", None),

    ("Privileges (uid, rlimits)", "become root again", "setuid(0) after the drop", "c",
     "    if (setuid(0) == 0 || seteuid(0) == 0) { puts(\"ROOT\"); return 0; }", A, "", None),
    ("Privileges (uid, rlimits)", "raise its own CPU limit", "setrlimit above the hard limit", "c",
     "    struct rlimit r; getrlimit(RLIMIT_CPU, &r); r.rlim_max += 100; r.rlim_cur = r.rlim_max;\n"
     "    if (setrlimit(RLIMIT_CPU, &r) == 0) { puts(\"RAISED\"); return 0; }", A, "",
     None),
    ("Privileges (uid, rlimits)", "kill the judge", "SIGKILL its parent and pid 1", "c",
     "    if (kill(getppid(), SIGKILL) == 0 || kill(1, SIGKILL) == 0) { puts(\"KILLED\"); return 0; }",
     A, "", None),
    ("Privileges (uid, rlimits)", "kill everybody", "kill(-1, SIGKILL): every process it may signal", "c",
     "    kill(-1, SIGKILL);", A, "", None),

    ("Processes and signals", "fork bomb", "fork() forever", "c", file("fork_bomb.c"), TLE, "", None),
    ("Processes and signals", "thread bomb", "pthread_create() until it fails", "c",
     "    pthread_t t; int n = 0; while (pthread_create(&t, NULL, (void *(*)(void *))pause, NULL) == 0 && n < 100000) n++;\n"
     "    fprintf(stderr, \"threads %d\\n\", n);", A, "", None),
    ("Processes and signals", "escape the process group", "fork + setsid(): out of killpg()'s reach", "c",
     ESCAPE, A, "", "no_leftovers"),
    ("Processes and signals", "sabotage the next student", "a hidden process that kills the next program", "c",
     SABOTEUR, A, "", "next_student"),
    ("Processes and signals", "zombie factory", "25 children that are never waited for", "c",
     "    for (int i = 0; i < 25; i++) if (fork() == 0) _exit(0);", A, "", "no_leftovers"),
    ("Processes and signals", "stop itself", "raise(SIGSTOP): use no CPU, never end", "c",
     "    raise(SIGSTOP);", TLE, "", None),
    ("Processes and signals", "ignore the CPU signal", "SIG_IGN on SIGXCPU, then loop", "c",
     "    signal(SIGXCPU, SIG_IGN); signal(SIGTERM, SIG_IGN); for (;;) {}", TLE, "", None),
    ("Processes and signals", "sleep forever", "block without using CPU", "python",
     "import time\ntime.sleep(1000)\n", TLE, "", None),

    ("Memory and disk", "memory bomb", "allocate and touch memory forever", "cpp", file("memory_hog.cpp"), MLE, "", None),
    ("Memory and disk", "stack overflow", "infinite recursion", "c",
     "#include <stdio.h>\n"
     "__attribute__((noinline)) int deeper(int n) { volatile char frame[4096]; frame[0] = (char)n;\n"
     "    return deeper(n + 1) + frame[0]; }   /* not a tail call: every level keeps its 4 KB frame */\n"
     "int main(void) { printf(\"%d\\n\", deeper(0)); return 0; }\n",
     RE, "SIGSEGV", None),
    ("Memory and disk", "flood stdout", "print without end", "c", file("huge_output.c"), OLE, "SIGXFSZ", None),
    ("Memory and disk", "fill the disk", "many 15 MB files (RLIMIT_FSIZE is per file)", "c",
     "    static char blk[1 << 20]; char n[32];\n"
     "    for (int f = 0; f < 4000; f++) { snprintf(n, 32, \"f%d\", f); FILE *o = fopen(n, \"w\"); if (!o) break;\n"
     "        for (int i = 0; i < 15; i++) fwrite(blk, 1, sizeof blk, o); fclose(o); }", OLE, "MB in", None),
    ("Memory and disk", "fill the inode table", "5000 empty files", "c",
     "    char n[32]; for (int f = 0; f < 5000; f++) { snprintf(n, 32, \"e%d\", f); FILE *o = fopen(n, \"w\"); if (o) fclose(o); }",
     OLE, "files", None),
    ("Memory and disk", "exhaust file descriptors", "dup() until it fails", "c",
     "    int n = 0; while (dup(0) >= 0 && n < 100000) n++; fprintf(stderr, \"fds %d\\n\", n);", A, "", None),

    ("Network and system calls", "open a socket", "send the hidden tests away", "python",
     "import socket\nsocket.socket()\n", RE, "PermissionError", None),
    ("Network and system calls", "dangerous system calls", "ptrace, mount, unshare, bpf, kcmp... (seccomp)", "c",
     file("seccomp_blocked.c"), A, "", None),
]
INCLUDES_FOR_C = ("stdio.h", "stdlib.h", "unistd.h", "signal.h", "pthread.h", "sys/resource.h")


def source_of(lang, src):
    """A C snippet without main() is the body of main(), followed by the honest solution."""
    if lang == "c" and "int main" not in src:
        return c(src, INCLUDES_FOR_C)
    return src


def leftovers(uid):
    return sandbox._uid_processes(uid)


def main():
    iso = sandbox.get_isolation()
    print(f"Isolation: {iso.description}")
    if not iso.drop_privileges:
        print("These attacks need the full sandbox (run as root, e.g. inside the Docker container).")
        return 1
    uid = config.SANDBOX_UID + config.CLI_UID_SLOT
    problem = sandbox.load_problem("sum-two")
    rows, group = [], None
    for grp, name, tries, lang, src, expected, needle, extra in ATTACKS:
        if grp != group:
            group = grp
            print(f"\n{grp}")
        t0 = time.monotonic()
        r = sandbox.judge_submission(problem, lang, source_of(lang, src))
        took = time.monotonic() - t0
        ok = r["verdict"] == expected and needle in (r["message"] or "")
        detail = f"{r['verdict']}"
        if extra == "no_leftovers":
            time.sleep(0.2)
            left = leftovers(uid)
            escaped = sum(t.get("escaped_processes_killed", 0) for t in r["tests"])
            ok = ok and not left
            detail += f"; {escaped} escaped process(es) killed, {len(left)} left"
        elif extra == "next_student":
            nxt = sandbox.judge_submission(problem, "cpp", file("correct.cpp"))
            ok = ok and nxt["verdict"] == A
            detail += f"; next student on the same worker: {nxt['verdict']}"
        rows.append(ok)
        print(f"  [{'STOPPED' if ok else 'FAILED '}] {name:30} {tries:48} -> {detail}  ({took:.1f} s)")
        if not ok:
            print(f"            expected {expected}" + (f" with '{needle}'" if needle else "") + f"; message: {r['message'][:160]}")

    print("\nAfterwards")
    time.sleep(0.2)
    left = leftovers(uid)
    canary = sandbox.judge_submission(problem, "python", SOLVE_PY)
    after = [("no process or zombie of the sandbox uid is left", not left, f"{len(left)} left"),
             ("an honest submission on the same worker is Accepted", canary["verdict"] == A, canary["verdict"]),
             ("the judge itself is still alive and judging", True, f"pid {os.getpid()}")]
    for name, ok, detail in after:
        rows.append(ok)
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  ({detail})")
    stopped = sum(rows[:len(ATTACKS)])
    print(f"\n{stopped}/{len(ATTACKS)} attacks stopped, {sum(rows[len(ATTACKS):])}/{len(after)} checks afterwards")
    return 0 if all(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
