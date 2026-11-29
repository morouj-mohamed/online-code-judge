/* Expected verdict: Accepted.
   Tries system calls a judged program must never use. The seccomp filter must
   refuse each with EPERM, while fork() and threads keep working. If any call
   gets through, the program prints a wrong answer (verdict: Wrong Answer) and
   names it on stderr. */
#define _GNU_SOURCE
#include <errno.h>
#include <pthread.h>
#include <sched.h>
#include <stdio.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <unistd.h>

static int bad = 0;
static void expect_eperm(const char *name, long r) {
    if (!(r == -1 && errno == EPERM)) { fprintf(stderr, "NOT BLOCKED: %s (r=%ld errno=%d)\n", name, r, errno); bad = 1; }
}
static void *worker(void *arg) { return arg; }

int main(void) {
    errno = 0; expect_eperm("ptrace",          syscall(SYS_ptrace, 0 /* PTRACE_TRACEME */, 0, 0, 0));
    errno = 0; expect_eperm("unshare(NEWUSER)", syscall(SYS_unshare, CLONE_NEWUSER));
    errno = 0; expect_eperm("unshare(NEWNET)",  syscall(SYS_unshare, CLONE_NEWNET));
    errno = 0; expect_eperm("mount",           syscall(SYS_mount, "none", "/", "tmpfs", 0, 0));
    errno = 0; expect_eperm("chroot",          syscall(SYS_chroot, "/"));
    errno = 0; expect_eperm("bpf",             syscall(SYS_bpf, 0, 0, 0));
    errno = 0; expect_eperm("userfaultfd",     syscall(SYS_userfaultfd, 0));
    errno = 0; expect_eperm("perf_event_open", syscall(SYS_perf_event_open, 0, 0, -1, -1, 0));
    errno = 0; expect_eperm("keyctl",          syscall(SYS_keyctl, 0, 0, 0, 0, 0));
    errno = 0; expect_eperm("clone(NEWPID)",   syscall(SYS_clone, CLONE_NEWPID | SIGCHLD, 0, 0, 0, 0));

    pid_t pid = fork();                                  /* plain fork must still work */
    if (pid == 0) _exit(0);
    int status = 0;
    if (pid < 0 || waitpid(pid, &status, 0) != pid || status != 0) { fprintf(stderr, "fork broken\n"); bad = 1; }
    pthread_t t;                                         /* threads must still work (clone3 -> clone) */
    if (pthread_create(&t, NULL, worker, NULL) != 0 || pthread_join(t, NULL) != 0) { fprintf(stderr, "threads broken\n"); bad = 1; }

    long long a, b;
    if (scanf("%lld %lld", &a, &b) != 2) return 1;
    printf("%lld\n", bad ? -1 : a + b);
    return 0;
}
