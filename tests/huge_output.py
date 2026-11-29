# Expected verdict: Output Limit Exceeded.
# Prints without end. Python ignores SIGXFSZ, so at the output limit the write
# fails with OSError(EFBIG) instead; the judge sees the full stdout file either way.
line = "x" * 65536
while True:
    print(line)
