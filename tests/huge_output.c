/* Expected verdict: Output Limit Exceeded.
   Prints without end. stdout is a file, so RLIMIT_FSIZE stops it at the output
   limit (16 MB): the write that would pass it raises SIGXFSZ and the program dies. */
#include <stdio.h>
#include <string.h>
static char line[1 << 16];
int main(void) {
    memset(line, 'x', sizeof line - 1);
    for (;;) fputs(line, stdout);
}
