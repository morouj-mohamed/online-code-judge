# Expected verdict: Accepted.
# Same idea as network_blocked.c, from Python: socket.socket() must raise
# PermissionError (EACCES from the seccomp filter). If a socket can be created,
# the program prints a wrong answer.
import socket

try:
    socket.socket(socket.AF_INET, socket.SOCK_STREAM).close()
    print("network is open")
except PermissionError:
    a, b = map(int, input().split())
    print(a + b)
