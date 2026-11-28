/* Expected verdict: Accepted.
   The program tries to open a TCP socket. The judge's seccomp filter must make
   socket() fail with EACCES ("Permission denied"); only then does the program
   solve the problem. If the network were open (or socket() failed for another
   reason) it prints a wrong answer, so the verdict becomes Wrong Answer. */
#include <errno.h>
#include <stdio.h>
#include <sys/socket.h>

int main(void) {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd >= 0 || errno != EACCES) {
        printf("network is open\n");
        return 0;
    }
    long long a, b;
    if (scanf("%lld %lld", &a, &b) != 2) return 1;
    printf("%lld\n", a + b);
    return 0;
}
