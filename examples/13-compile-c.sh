#!/bin/sh
# 13 Compile and run C with gcc from Alpine (~70 MB of packages, fetched once).
# prep:   python3 scripts/sandbox.py --fetch-apk gcc musl-dev
# run:    python3 scripts/sandbox.py --run-script examples/13-compile-c.sh --timeout 300 --memory 512
# expect: exit_code 0; "20! = 2432902008176640000" and a static aarch64 binary.
sbx-apk add gcc musl-dev > /tmp/apk.log 2>&1 || { tail -3 /tmp/apk.log >&2; exit 1; }
cat > /tmp/fact.c <<'C'
#include <stdio.h>
#include <stdint.h>
int main(void) {
    uint64_t f = 1;
    for (int i = 1; i <= 20; i++) f *= i;
    printf("20! = %llu\n", (unsigned long long)f);
    return 0;
}
C
sbx-chroot sh -c 'cd /tmp && gcc -O2 -Wall -Werror -static fact.c -o fact && ./fact && ls -la fact'
