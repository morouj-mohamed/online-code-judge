# Expected verdict: Accepted.
# Python threads still work under the seccomp filter: glibc first tries clone3(),
# gets ENOSYS from the filter, and falls back to clone() without CLONE_NEW* flags.
import threading

a, b = map(int, input().split())
result = []
t = threading.Thread(target=lambda: result.append(a + b))
t.start()
t.join()
print(result[0])
