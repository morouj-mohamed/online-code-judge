# Nova Coding Space

[![tests](https://github.com/morouj-mohamed/online-code-judge/actions/workflows/tests.yml/badge.svg)](https://github.com/morouj-mohamed/online-code-judge/actions/workflows/tests.yml)

**An online code judge built for an Operating Systems course.** Students submit C, C++ or Python; the
server compiles and runs every submission inside an isolated sandbox using the real system calls —
`fork()`, `setsid()`, `setrlimit()`, `chroot()`, `setresuid()`, seccomp, `execve()`, `wait4()`, `killpg()` — and
streams the verdict live. An **OS Inspector** page shows the operating-system work as it happens: worker
threads, a bounded queue guarded by semaphores, and the life of every process, with the exact signal that
ended it.

![Problem list](docs/screenshots/home.png)

| | |
|---|---|
| ![Editor](docs/screenshots/editor.png) | ![Result with a reaction sticker](docs/screenshots/result.png) |
| ![OS Inspector](docs/screenshots/inspector.png) | ![Process lifecycle](docs/screenshots/lifecycle.png) |

---

## Contents
1. [Features](#features)
2. [The operating-system concepts, and where they are in the code](#the-operating-system-concepts-and-where-they-are-in-the-code)
3. [Architecture](#architecture)
4. [The life of one submission](#the-life-of-one-submission)
5. [Verdicts](#verdicts)
6. [Security model](#security-model)
7. [Run it](#run-it)
8. [Tests](#tests)
9. [Configuration](#configuration)
10. [Backup and restore](#backup-and-restore)
11. [Putting it on a server](#putting-it-on-a-server)
12. [Project layout](#project-layout)

---

## Features

**For students**
- Problem list with search, difficulty and tag filters, a command palette (`Ctrl+K`), dark and light themes.
- In-browser editor (CodeMirror 6) for **C, C++ and Python**: templates, drafts saved automatically,
  `Ctrl+Enter` runs the public sample (with a line-by-line diff), `Ctrl+Shift+Enter` submits.
- Live result page: tests light up one by one over Server-Sent Events, time and memory measured by the kernel,
  the process lifecycle of the run, and a comic **reaction sticker** for the verdict (can be turned off).
- Accounts (or anonymous use: what you solved comes with you when you sign up), change your own password.
- **Forgot password by email** (when the server can send mail): an optional email on the account, a one-time
  link valid 30 minutes. Without mail set up, the teacher gives a new password as before.
- Contests with ICPC standings (penalty: minute of each first Accepted + 20 per rejected try), live
  **announcements** from the teacher.
- Accessible: WCAG 2.2 AA colours and focus rings, keyboard-only use, screen-reader labels, reduced motion,
  phones from 320 px wide (checked with axe-core on every page).

**For teachers (admins)**
- Create problems with a Markdown statement and pictures, upload hidden tests as a ZIP, check them with a
  reference solution, then publish.
- **Answer checking** per problem: exact, word by word, or real numbers with a tolerance (e.g. `1e-6`).
- **Rejudge** one submission or every submission of a problem after fixing the tests.
- Contests with ICPC standings, password reset for any student, a page per student.
- **Exams** (off by default, `JUDGE_EXAMS=1` turns them on):
  - **Exam mode**: fullscreen; every exit (other tab, other program, leaving fullscreen) and every large paste
    is recorded; after N exits the exam is locked on the server until the teacher unlocks it.
  - **Class accounts in bulk**: paste names or a CSV and get a printable password sheet.

  With exams off the site is for practice: students sign up themselves and contests are practice contests.
  Exam settings already saved on a contest are kept, and come back when exams are turned on again.
- **Similarity check** (MOSS-style winnowing over normalized tokens) with a side-by-side view of shared lines.
- Verdict reactions: upload your own GIFs / short videos per verdict.
- Backups of everything with one command.

**OS Inspector** (`/inspector`, **teachers only**; students get a read-only **Status** page with the queue length and
the lifecycle of their own submissions, without pids, uids or limits) — every number comes from the running judge, nothing is animated for show:
worker pool, the bounded queue with its two semaphores and mutex, the process lifecycle of any run
(`fork → setsid → dup2 → setrlimit → chroot → setresuid → seccomp → setrlimit(RLIMIT_AS) → execve → exit / signal → wait4`),
the exact rlimits applied, the isolation level, a filterable event log, a stress test (teacher only), and an
"OS concept" drawer that links each panel to the function that implements it.

## The operating-system concepts, and where they are in the code

| Concept | What the judge does | Where |
|---|---|---|
| **Processes** | `fork()` a child per compile / test, `execve()` the program, `wait4()` for the exit status **and** the rusage (CPU time, max RSS); every zombie is reaped | `judge/sandbox.py` → `_spawn()`, `_child_main()`, `_reap_group()` |
| **Process groups & signals** | `setsid()` gives each run its own group; the watchdog sends `killpg(pgid, SIGKILL)` when the wall clock runs out **or when the whole group has used its CPU share** (summed from `/proc/<pid>/stat`: `RLIMIT_CPU` alone is per process, so a 32-process fork bomb used to burn 8.5 s of CPU and starve other students' programs — now 1.7 s); the kernel sends `SIGXCPU` at the CPU limit, `SIGSEGV`, `SIGFPE`, `SIGXFSZ`…; `WIFSIGNALED/WTERMSIG` turn them into verdicts | `_kill_group()`, `_group_cpu_s()`, `classify_run()` |
| **Orphans** | the judge is a *subreaper* (`PR_SET_CHILD_SUBREAPER`), so grandchildren of a fork bomb come back to it and are reaped | `_become_subreaper()` |
| **Resource limits** | `setrlimit()`: `RLIMIT_CPU`, `RLIMIT_AS` (applied last), `RLIMIT_FSIZE`, `RLIMIT_NOFILE`, `RLIMIT_NPROC`, `RLIMIT_CORE`; per-language multipliers | `_child_main()`, `config.effective_limits()` |
| **Isolation** | `chroot()` into a per-run jail, then `setgroups/setresgid/setresuid` to an unprivileged uid (one per worker); a **seccomp** BPF filter makes `socket()` fail, so there is no network; the **compiler runs chrooted too**, in a read-only copy of the toolchain; probed at start-up and reported honestly | `_probe_isolation()`, `Sandbox._create_dirs()`, `_build_network_filter()`, `_build_toolchain_cache()` |
| **Files & descriptors** | `dup2()` connects stdin/stdout/stderr to files; every other inherited descriptor is closed; the Python jail is built with hard links | `_close_inherited_fds()`, `_link_tree()` |
| **IPC** | a close-on-exec pipe tells the parent each setup step and whether `execve()` succeeded (end-of-file = success); an event broker fans events out to every browser over SSE | `_child_main()` (`say()`), `judge/events.py` |
| **Threads & synchronization** | a pool of worker threads consumes a **bounded buffer** built from two counting semaphores and a mutex (classic producer–consumer); a database compare-and-swap makes sure exactly one worker claims a submission | `judge/queue.py` → `BoundedQueue`, `judge/worker.py` → `WorkerPool`, `db.claim()` |
| **Memory** | `ru_maxrss` also counts the judge's copy before `execve()`, so the judge measures that floor and samples `/proc/<pid>/status` (`VmHWM`) for the program's real peak | `_measured_memory()`, `_read_vm()` |
| **Graceful shutdown & recovery** | `SIGTERM` / `Ctrl+C` stop the pool after the running submissions; at start-up interrupted ones are put back in the queue | `app.py` (signal handlers), `db.recover_interrupted()` |

The Inspector's "OS concept" drawer reads these locations from the running code (`inspect`), so its
links always point at the right line.

## Architecture

```mermaid
flowchart LR
    B[Browser<br/>vanilla JS + CodeMirror] -- "POST /api/submit" --> F[Flask web server<br/>app.py]
    F -- "put() (blocks when full)" --> Q[(BoundedQueue<br/>2 semaphores + mutex)]
    Q -- "get()" --> W1[Worker thread 1]
    Q --> W2[Worker thread 2]
    Q --> W3[Worker thread 3]
    W1 -- "fork / setrlimit / chroot / setresuid / execve / wait4" --> P[User program<br/>in its sandbox]
    W1 -- "results" --> D[(SQLite<br/>WAL mode)]
    W1 -- "events" --> E[EventBroker]
    E -- "Server-Sent Events" --> B
    F -- "reads" --> D
```

- **Web server** (`app.py`): JSON API, pages, SSE stream, accounts, admin, contests. It never runs user code
  itself: it only creates a row and puts its id in the queue.
- **Bounded queue** (`judge/queue.py`): a full queue blocks producers (back-pressure) instead of growing
  memory; rejudging 218 submissions through a 100-slot queue is fine.
- **Worker pool** (`judge/worker.py`): N threads (default 3); each blocks in `wait4()` while its child runs,
  which releases Python's global lock, so judging really happens in parallel.
- **Sandbox** (`judge/sandbox.py`): everything between `fork()` and the verdict.
- **Database** (`judge/db.py`): one SQLite file in WAL mode, one connection guarded by a lock.
- **Events** (`judge/events.py`): an in-memory pub/sub with sequence numbers, so a browser that reconnects
  replays what it missed (`Last-Event-ID`).

## The life of one submission

1. The browser POSTs the code; the server checks the size and rate limits, stores a `Pending` row and calls
   `queue.put(id)` (`empty_slots.acquire() → mutex → append → full_slots.release()`).
2. A worker's `queue.get()` wakes up; it claims the row with `UPDATE … WHERE status = 'Pending'`.
3. **Compile** (C/C++): `gcc`/`g++ -O2 -static` in its own sandboxed process with limits.
4. For every test: `fork()` → `setsid()` → `dup2()` the test files onto 0/1/2 → `setrlimit()` →
   `chroot()` → `setresuid()` → seccomp filter → `setrlimit(RLIMIT_AS)` → `execve()`. The parent waits with `wait4()`, while a
   watchdog kills the whole group if the wall clock runs out.
5. The exit status and rusage decide the verdict; the output is compared with the expected one; judging stops
   at the first failing test.
6. Every step is stored and published; the browser shows it live; the reaction sticker pops up.

## Verdicts

| Verdict | How it is decided |
|---|---|
| **Accepted** | every test exits with code 0 and the output matches |
| **Wrong Answer** | the output differs (the message says the first differing line; hidden test data is never shown) |
| **Time Limit Exceeded** | CPU time over the limit (`SIGXCPU`, or the measured time), or the wall-clock watchdog fired (`SIGKILL`) |
| **Memory Limit Exceeded** | the program ran out of address space (`RLIMIT_AS`) or its peak memory passed the limit |
| **Output Limit Exceeded** | stdout (or stderr) reached 16 MB: they are files, so `RLIMIT_FSIZE` stops the write that would pass it (`SIGXFSZ`, or `EFBIG` when the program ignores that signal, as Python does). A file the program creates itself and fills is still a Runtime Error |
| **Runtime Error** | killed by a signal (`SIGSEGV`, `SIGFPE`, `SIGABRT`…) or a non-zero exit code |
| **Compilation Error** | the compiler failed; its output is shown |

Python gets 3× the time and 2× the memory of C/C++ (`config.py → LANGUAGES`).

## Security model

- User code runs as an unprivileged uid inside a `chroot` jail with its own process group, hard rlimits
  and a wall-clock watchdog. A fork bomb hits `RLIMIT_NPROC`, the container's `pids_limit` and `killpg()`.
- **No network:** a seccomp filter (installed with `PR_SET_NO_NEW_PRIVS`, so it needs no extra capability)
  makes `socket()` and `io_uring_setup()` fail with `EACCES`, and kills any call made through another ABI.
- **No dangerous system calls:** the same filter refuses with `EPERM` `ptrace`, `process_vm_readv/writev`, the
  mount family, `chroot`, `pivot_root`, `unshare`, `setns`, `bpf`, `perf_event_open`, `userfaultfd`, `keyctl`,
  kexec, module loading, `reboot`, swap, `iopl`/`ioperm`, and `clone()` with any `CLONE_NEW*` namespace flag
  (`clone3`, whose flags a filter cannot read, gets `ENOSYS`, and glibc falls back to `clone`). **Why, when
  capabilities are dropped?** Most of these already fail without capabilities (and a chrooted process cannot
  create a user namespace). But some need **no capability at all**: `ptrace` on your own children, `bpf`,
  `perf_event_open`, `keyctl`. Those reach kernel code that has had real exploits. seccomp refuses them before
  the kernel even reads their arguments. It is defence in depth plus a smaller attack surface.
  `tests/seccomp_blocked.c` checks every call, and that `fork()` and threads still work. Without the filter,
  `ptrace(PTRACE_TRACEME)` made the program *traced by the judge*, and its first signal crashed the judge's
  `wait4()` handling. The wait loop now also kills a stopped child instead of failing.
  Without it a program could connect out and send the hidden tests away, or fetch a solution during an
  exam. `tests/network_blocked.c` and `.py` check it on every run of `run_verdict_tests.py`.
- **Escaping the process group does not help.** A program can call `setsid()` and leave the group that
  `killpg()` kills (a daemon that keeps running after the verdict). After every run the judge forks a helper
  that becomes the sandbox uid and calls `kill(-1, SIGKILL)` (every process of that uid; the same idea as
  isolate), then reaps what it adopted as subreaper. Before this, an escaped process doing `kill(-1)` in a loop
  made the **next student's** correct submission fail with "Compilation Error: the compiler was killed by
  SIGKILL". `tools/test_attacks.py` checks it.
- **Disk limit per run:** `RLIMIT_FSIZE` limits one file, not the folder: a program writing many 15 MB files
  wrote 3.6 GB before its time ran out. The watchdog now measures the run's folder every 10 ms and stops it
  at **64 MB or 1000 files** (Output Limit Exceeded).
- The Docker container drops **every** Linux capability and adds back only the seven the judge uses
  (`SYS_CHROOT, SETUID, SETGID, KILL, CHOWN, DAC_OVERRIDE, FOWNER`), with `no-new-privileges`.
- **The compiler is jailed as well.** gcc/g++ run chrooted in a read-only copy of the toolchain (drivers, cc1,
  as, ld, headers, static libraries; about 225 MB, built once in `/var/cache/judge-toolchain`), each compile in
  its own private folder. Before, `#include "/app/problems/x/tests/5.in"` printed a hidden test in the
  Compilation Error message, and the database could be read the same way. `run_verdict_tests.py` checks it.
- Hidden tests never leave the server: messages are rewritten (`public_message()`) so neither the expected
  output nor the input (a program could copy stdin to stderr and crash) can leak.
- **Open pages are capped:** every page keeps one live stream (a thread and a descriptor on the server). At most
  800 in total and 200 per address (a lab behind one IP still fits); more get 429/503 and the page retries with
  back-off. The sandbox waits on its pipes with `poll()`, not `select()`, which fails for descriptors above
  1023 and used to stop all judging once about a thousand pages were open.
- The Inspector's stress test (20 submissions with infinite loops and a fork bomb) is admin-only: anyone
  pressing it would otherwise delay every student's verdict.
- **Password reset links:** only the SHA-256 of the token is stored; it works once, for 30 minutes, and a newer
  link cancels older ones. It travels in the URL fragment (`#token=`), which browsers never send to a server, and
  the link is built from `JUDGE_PUBLIC_URL`, never from the request's Host header. "Forgot password" gives the
  same answer whether or not the account exists, and sends at most 3 emails an hour to one account. A reset
  logs the account out everywhere. The email is shown only to its owner and the admins.
- **Login hardening:** besides the rate limits per session and per IP, each **account name** gets 5 wrong
  passwords per 15 minutes; then it is locked for 30 s, doubling with every further failure (up to 15 min).
  While locked, even the right password is refused (otherwise the lock would be useless), and unknown
  usernames are counted the same way, so the lock does not reveal which accounts exist. Trade-off: someone
  can lock a student out on purpose for a few minutes; the lock is short and grows only while they keep
  trying. **Password rule:** 8+ characters of at least two kinds (lower, upper, digits, symbols), not a
  common password, not containing the username, not one repeated character.
- Passwords: salted scrypt hashes; login tokens stored as SHA-256; `HttpOnly` cookies; rate limits on login,
  submit and sample runs; CSRF check on every state-changing request (its `Origin` must be this site; without `Origin`, its `Referer` must be; with neither it is refused, as is `Origin: null`); strict Content-Security-Policy
  (`script-src 'self'`); uploads are type-checked from their bytes (no SVG/HTML).

## seccomp: denylist vs allowlist

The filter is a **denylist**: every system call is allowed except a list of dangerous ones (network, `ptrace`,
`process_vm_*`, the mount family, `chroot`, `unshare`/`setns`, `clone` with `CLONE_NEW*`, `bpf`,
`perf_event_open`, `userfaultfd`, `keyctl`, kexec and modules, `reboot`, swap, `acct`, `quotactl`,
`name_to_handle_at`/`open_by_handle_at`, `io_uring_*`, `personality`, `kcmp`, the NUMA `mbind` family,
`iopl`/`ioperm`). `tools/test_seccomp.py` calls each one from inside the sandbox and checks the errno (44 rows).
Without the filter, ten of them simply succeed, among them `ptrace`, `process_vm_readv`, `personality`,
`mbind` and `get_mempolicy`.

| | denylist (used here) | allowlist |
|---|---|---|
| Idea | allow everything, refuse a list | refuse everything, allow a list |
| A new kernel system call | allowed until someone adds it | refused automatically |
| Breaks programs? | rarely: only listed calls fail | easily: a new glibc, Python or compiler version can need one more call and the program dies |
| Work to keep it right | add new dangerous calls when they appear | trace every language and compiler, and re-check on every upgrade |
| Used by | this judge, Docker's default profile (in part) | judges like the IOI's isolate (with namespaces), Chrome's renderer sandbox, nsjail configs |

A denylist was chosen because the same filter covers C, C++, Python **and the compiler** (gcc runs under it too),
whose exact needs change with every upgrade, and because the other layers (chroot, a dropped uid, rlimits, no
capabilities) still stand if a call is missing from the list. A stricter judge would use an allowlist per
language, generated by tracing the real programs (`strace -f -c`), with `SECCOMP_RET_KILL_PROCESS` as the default.

## Known limitations

This judge is a teaching project. It isolates students' programs with real kernel mechanisms, in layers, but it
is **not** a hardened sandbox for strangers on the internet. In short:

| Limitation | What it means | What covers part of the gap |
|---|---|---|
| **No cgroups** | memory is limited per **process** (`RLIMIT_AS`, virtual memory), not for the whole group a program starts | `RLIMIT_NPROC` per worker uid, the group CPU watchdog, `killpg()`, Docker's container-wide limits |
| **No PID, mount or network namespaces** | the program shares the host kernel's process table, mount table and network stack with the judge | chroot (no `/proc` in the jail), a uid per worker, seccomp refuses `socket()`, `ptrace`, `mount`, `unshare`, `setns` |
| **chroot is not a security boundary** | it only changes what `/` means for path lookups | root is dropped before `execve()`, inherited fds are closed, seccomp refuses `chroot` |
| **One shared kernel** | a kernel bug reachable from an allowed system call is a way out of every layer at once | seccomp shrinks the reachable kernel code; nothing else can |

**For real production use** (an open online judge, graded exams): run the judging in a **separate VM** that
holds no secrets, or put each run in a dedicated sandbox: **gVisor** (a user-space kernel, so a kernel bug in it
does not reach the host), **nsjail** or **isolate** (namespaces, cgroups and seccomp together; isolate is what the
IOI uses), or a microVM (**Firecracker**).

### Namespaces: not used
A namespace gives a process its own view of one kernel resource. A **PID** namespace gives it its own process
list (it is pid 1 and sees nothing else). A **mount** namespace gives it its own mount table, so a real `/proc`
or a read-only bind mount could be set up just for it. A **network** namespace gives it an empty network stack
with no interfaces. Creating them needs `CAP_SYS_ADMIN` (or an unprivileged user namespace), which the container
drops on purpose. So the judge uses other layers instead: there is no network because seccomp refuses
`socket()`; the process list is hidden because the jail has no `/proc` and each worker has its own uid, so
`kill()` cannot reach another student's program; and there are no mounts because there is no `CAP_SYS_ADMIN`
and seccomp refuses `mount`.

### chroot is not a full security boundary
`chroot()` changes the starting point of path lookups. It does **not** stop a process from using a file descriptor
opened before the chroot, from `chroot()`ing again and climbing out with `..` (the classic escape, which needs
root), or from reaching other processes through `/proc`. Here: the child **drops root before `execve()`** (and
the judge checks that root cannot come back), **closes every inherited file descriptor** except 0, 1, 2, the jail
has **no `/proc`**, and seccomp refuses `chroot`, `pivot_root`, `open_by_handle_at` and `name_to_handle_at`.
That closes the known escapes. It still depends on all of those staying true, which is why real sandboxes add
mount namespaces.

### The kernel is shared
Every layer here (chroot, uid, rlimits, seccomp) is enforced **by the same kernel** that the student's program
talks to. A bug in that kernel, in a system call the filter allows (for example `read`, `mmap` or `futex`), could
let a program skip all of them. The only answer is to not share the kernel: a VM, gVisor or Firecracker.

### Memory: `RLIMIT_AS` instead of a cgroup
Each run is limited with `setrlimit(RLIMIT_AS)`, not with a cgroup. The two measure different things:

| | `RLIMIT_AS` (used here) | cgroup v2 `memory.max` (not used) |
|---|---|---|
| What it counts | **virtual** address space: everything mapped, even if never touched | memory **really used** (resident pages and page cache) |
| Scope | **one process**; each child of a `fork()` gets its own full budget | the **whole group**: the program and everything it starts |
| When it is hit | `malloc()`/`mmap()` fail (`NULL`, `ENOMEM`, `std::bad_alloc`) | the kernel's OOM killer kills a process in the group |
| Side effects | runtimes that reserve big address ranges need more (Python gets 2×; Java or Go would hardly start) | none of these |
| Processes | `RLIMIT_NPROC` counts **every** process of the uid | `pids.max` counts the tasks **in the group** |

**Why it is not used:** a program cannot create a cgroup unless `/sys/fs/cgroup` is writable. Docker mounts it **read-only** in
an unprivileged container, and making it writable needs `privileged: true`. That would give back every capability the
container drops, which is a far worse trade. The Inspector reports this honestly ("per-run cgroup: not used", from
`probe_cgroup_v2()`).

**What covers the gap:**
- **Fork bombs:** `RLIMIT_NPROC` (32), with one uid **per worker** so the counts never mix; the watchdog adds up the CPU of
  the whole process group; `killpg()` ends it.
- **Real memory use:** measured from `/proc/<pid>/status` (`VmHWM`) and compared with the limit.
- **Docker's own cgroup for the whole container:** `mem_limit: 2g` and `pids_limit: 2048` in `docker-compose.yml`. They
  protect the machine, but not one student from another.

On a Linux server where the judge runs directly as root, per-run cgroups would be the next step: one cgroup per run, with
`memory.max` and `pids.max` written before the child `execve()`s.

## Run it

You need **Docker Desktop** (Windows: with WSL 2) and Git.

```bash
git clone https://github.com/morouj-mohamed/online-code-judge.git
cd online-code-judge
docker compose up --build
```

Open <http://127.0.0.1:5000> (or `https://127.0.0.1:5000` with the self-signed certificate: *Advanced →
Continue*). In a second terminal, create the first teacher account once:

```bash
docker compose exec judge python3 tools/manage_users.py create-admin teacher
```

Stop with `Ctrl+C` (running submissions finish first). Data lives in the `judge-data` Docker volume and
survives rebuilds.

Without Docker (Linux; root is needed for chroot/setuid, and `gcc`, `g++`, `libc6-dev` must be installed):

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
sudo .venv/bin/python app.py
```

## Tests

All of these also run automatically on every push (GitHub Actions, badge at the top).

| Command | What it checks |
|---|---|
| `docker compose run --rm judge python3 tools/run_verdict_tests.py --reference` | every verdict (infinite loop, fork bomb, memory hog, file-write bomb, segfault, division by zero…) and the reference solutions of all problems |
| `docker compose run --rm judge python3 tools/test_concurrency.py` | worker pool, bounded queue, back-pressure, no lost or doubled submissions, no zombies, judging with more than 1024 descriptors open |
| `docker compose exec judge python3 tools/api_smoke_test.py` | the whole HTTP API: about 109 checks with exams off, more with `JUDGE_EXAMS=1` and with `JUDGE_SMTP_HOST=outbox` (privacy of hidden tests, accounts, admin, contests, SSE, rate limits) |
| `docker compose exec judge python3 tools/stress.py --plain` | 20 mixed submissions at once, each with its expected verdict |
| `docker compose exec judge python3 tools/test_streams.py` | the cap on open live streams: one address over its share gets 429, judging keeps working, every slot comes back (within the 15 s heartbeat) |
| `docker compose exec judge python3 tools/test_seccomp.py` | one row per refused system call (44): each fails with the promised errno from inside the sandbox, and fork and threads still work |
| `docker compose run --rm judge python3 tools/test_attacks.py` | 26 attacks a student could try, each must be stopped: read `/etc/passwd`, `#include` a hidden test, `setuid(0)`, raise a limit, kill the judge, fork/thread bomb, `setsid()` escape, a saboteur that kills the next student, zombies, `SIGSTOP`, memory, stack, disk (big files and 5000 files), descriptors, network. Then: no process left, the next submission is Accepted |
| `docker compose exec judge python3 tools/test_web_security.py` | in-process: Secure cookies and HSTS, CSRF (Origin/Referer), the per-account login lock, the password rule, Inspector limits, a sticker per verdict |

**Everything at once:** `docker compose exec judge python3 tools/run_all_tests.py` runs all 8 suites (about
310 checks, 1.5 minutes; the server ones are skipped if the server is not running), prints a summary and
writes `test-report.html`, a page with every suite and its output.

`TESTING.md` is the manual checklist (100 numbered items) for everything in the user interface.
`docs/PRESENTATION.md` (Arabic) explains the whole project for a presentation: the OS concepts, every page, a demo script and likely questions.

## Configuration

Set these as environment variables (e.g. in `docker-compose.yml`):

| Variable | Default | Meaning |
|---|---|---|
| `JUDGE_SITE_NAME` | `Nova Coding Space` | name in the header, titles and footer |
| `JUDGE_WORKERS` | `3` | worker threads (parallel judgings) |
| `JUDGE_QUEUE_CAPACITY` | `100` | bounded queue size |
| `JUDGE_DB` | `judge.sqlite3` | database file (Docker: `/data/judge.sqlite3`) |
| `JUDGE_PROBLEMS_DIR` | `./problems` | statements, tests and pictures |
| `JUDGE_ALLOW_SIGNUP` | `1` | `0` = only the teacher creates accounts |
| `JUDGE_COOKIE_SECURE` | `auto` | `auto`: cookies are `Secure` on every HTTPS request (and HSTS is sent); `1` always, `0` never |
| `JUDGE_HSTS_MAX_AGE` | `15552000` | HSTS lifetime in seconds over HTTPS (180 days); `0` turns it off |
| `JUDGE_SMTP_HOST` … | empty | "Forgot password" by email: the mail server, or `outbox` to write each email to `/data/outbox` instead of sending it. With `JUDGE_SMTP_PORT`, `JUDGE_SMTP_SECURITY`, `JUDGE_SMTP_USER`, `JUDGE_SMTP_PASSWORD`, `JUDGE_MAIL_FROM` and `JUDGE_PUBLIC_URL`; put them in a `.env` file (see `.env.example`), never in the repository |
| `JUDGE_EXAMS` | `0` | `1` turns on exam mode and class accounts in bulk; `0` is a practice site where students sign up themselves |
| `JUDGE_SSE_MAX_STREAMS` / `JUDGE_SSE_MAX_STREAMS_PER_IP` | `800` / `200` | how many live streams (one per open page) the server keeps open in total and per address; over the cap the page gets 429/503 and retries by itself |
| `JUDGE_TRUSTED_PROXIES` | `0` | `1` behind one reverse proxy (nginx, Caddy): read the client IP from `X-Forwarded-For`, so rate limits are per student, not shared by everyone |
| `JUDGE_HOST` / `JUDGE_PORT` | `127.0.0.1` / `5000` | where the server listens |
| `JUDGE_COURSE`, `JUDGE_INSTITUTION`, `JUDGE_TEAM`, `JUDGE_YEAR` | | footer text |

Time/memory multipliers per language, rlimits and rate limits are in `config.py`.

## Backup and restore

```bash
docker compose exec judge python3 tools/backup.py backup        # one .tar.gz: database + problems + reactions
docker compose exec judge python3 tools/backup.py list
docker compose cp judge:/data/backups ./backups                 # copy them to your computer
```

The database is copied with SQLite's online backup API, so this is safe **while the judge is running**. The
newest 10 backups are kept. To restore, stop the server and run
`python3 tools/backup.py restore <file> --yes` (the current data is backed up first).

## Running behind HTTPS (Caddy or nginx)

Students type passwords, so put real HTTPS in front of the judge. The judge keeps listening on
`127.0.0.1:5000` (see `docker-compose.yml`); the proxy listens on 443 and forwards to it.

**Caddy** gets and renews a Let's Encrypt certificate by itself. Put this in `/etc/caddy/Caddyfile`:
```
judge.example.edu {
    reverse_proxy 127.0.0.1:5000 {
        flush_interval -1          # pass live streams (SSE) through at once
    }
}
```

**nginx** (certificate from certbot):
```
server {
    listen 443 ssl;
    server_name judge.example.edu;
    ssl_certificate     /etc/letsencrypt/live/judge.example.edu/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/judge.example.edu/privkey.pem;
    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;               # live streams (SSE)
        proxy_read_timeout 1h;
    }
}
server { listen 80; server_name judge.example.edu; return 301 https://$host$request_uri; }
```

Then set **`JUDGE_TRUSTED_PROXIES=1`**. The judge then believes the proxy's `X-Forwarded-Proto: https` (and the
client's IP for the rate limits). With the default **`JUDGE_COOKIE_SECURE=auto`**, every cookie is then
`Secure` (the browser never sends it over plain HTTP), and the judge adds
**`Strict-Transport-Security: max-age=15552000`** (HSTS, 180 days): the browser itself refuses plain HTTP for
the site, so nobody on the network can downgrade a student to HTTP and read their cookie. HSTS is never sent
for `localhost` or an IP address. Without `JUDGE_TRUSTED_PROXIES`, a forged `X-Forwarded-Proto` header is
ignored. `tools/test_web_security.py` checks all of this.

## Production with Docker

`docker-compose.yml` is for **development**: it bind-mounts the source folder (`.:/app`), so editing a file on
your computer changes the running judge at once. On a server, that same mount means anything that can write the
folder changes the judge. Use **`docker-compose.prod.yml`** instead:

```bash
docker compose -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.prod.yml exec judge python3 tools/manage_users.py create-admin teacher
```

| | development | production |
|---|---|---|
| Code | bind mount of the source folder | baked into the image at build time |
| Root file system | writable | **read-only** (`read_only: true`) |
| Writable | everything | `/data` (database, TLS key, reactions), `/app/problems` (problems made in the UI), `/var/cache/judge-toolchain` (compiler jail), `/tmp` (sandboxes, in RAM) |
| Proxy | none | `JUDGE_TRUSTED_PROXIES=1` (Caddy or nginx in front) |
| Restart | manual | `unless-stopped` |

`.dockerignore` keeps `.git`, `.env` (the SMTP password), local databases and TLS keys out of the image. Without
it, `COPY . /app` put them in. CI builds and runs this file too: it checks there is no `.git` or `.env` in the
image and that `/app` is read-only, then runs the verdict and API tests inside it.

**What is still root, and why.** The judge process runs as root **inside** the container, because the sandbox
needs a few privileged calls: `chroot()` (`CAP_SYS_CHROOT`), `setresuid()`/`setresgid()`/`setgroups()`
(`CAP_SETUID`, `CAP_SETGID`), giving the jail folders to the sandbox user (`CAP_CHOWN`), killing a process group
that belongs to another uid (`CAP_KILL`), and deleting what that uid left behind (`CAP_DAC_OVERRIDE`,
`CAP_FOWNER`). **Every other capability is dropped** (`cap_drop: ALL`), `no-new-privileges` is set, and the
students' programs never run as root: each child gives up root with `setresuid()` before `execve()`, and the judge
checks that it cannot get root back. Root inside the container is still uid 0 on the host kernel; for a stronger
setup, run Docker in **rootless mode** or with **user-namespace remapping** (`userns-remap`), so that uid 0 in
the container is an ordinary user on the host.

## Putting it on a server

- A Linux VPS with Docker (the judge needs `chroot`/`setuid`, which serverless or "platform" hosting
  does not allow).
- `JUDGE_ALLOW_SIGNUP=0` if the teacher creates the accounts, a strong admin password, real HTTPS in front
  (see *Running behind HTTPS* above) and `JUDGE_TRUSTED_PROXIES=1`
  (without it every student looks like the proxy's IP, and the whole class shares one rate limit).
- `docker compose ps` shows `healthy` when `/api/health` says the database answers and every worker is alive.
- A daily `tools/backup.py backup` (cron), with the archives copied off the server.

## Project layout

```
app.py                  web server: API, pages, SSE, accounts, admin, contests (Flask)
config.py               limits, languages, paths, rate limits, site settings
judge/
  sandbox.py            fork/exec sandbox, rlimits, chroot, uid drop, watchdog, verdicts
  queue.py              bounded buffer (semaphores + mutex)
  worker.py             worker thread pool, rejudge, graceful shutdown
  events.py             publish/subscribe with replay for Server-Sent Events
  db.py                 SQLite storage
  compare.py            output checkers (exact, words, real numbers with tolerance)
  problemstore.py       problems, tests ZIPs, statement pictures
  contests.py           contest phases and ICPC standings
  similarity.py         plagiarism check (normalized tokens + winnowing)
  auth.py               password hashing, tokens
  reactions.py          verdict stickers / videos
  concepts.py           the Inspector's "OS concept" texts with live code locations
templates/, static/     HTML, CSS (design tokens), JavaScript modules (no build step)
problems/               the sample problems (statement, sample, hidden tests)
tools/                  tests, CLI judge, account and backup tools, reference solutions
```

---

Operating Systems course project · 2026
