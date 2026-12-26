#!/bin/sh
# 18 Hello world compiled ON the BOOTCAMP disk, by the gcc that lives on
#    the disk, while booted from it. /tmp/hello ends up on the disk's own
#    /tmp. --guide disk-hello. Needs --memory 512 for gcc.
# prep:   rm -f <home>/share/tmp/*.sh && cp examples/18-bootcamp-hello.sh <home>/share/tmp/
# run:    python3 scripts/sandbox.py --disk <home>/share/dl/bootcamp.qcow2 --memory 512
# expect: console ends with "BOOTCAMP HELLO OK"; host file
#         <home>/share/tmp/bootcamp-result.txt has "hello from the bootcamp disk".
out=/mnt/share/tmp/bootcamp-result.txt
cat > /tmp/hello.c <<'C'
#include <stdio.h>
int main(void) {
    printf("hello from the bootcamp disk\n");
    return 0;
}
C
gcc /tmp/hello.c -o /tmp/hello 2>/tmp/hello-build.log
rc=$?
if [ "$rc" -eq 0 ]; then
    /tmp/hello > /tmp/hello-out.txt 2>&1
    rc=$?
    listing=$(ls -la /tmp/hello | sed 's/  */ /g')
    echo "build: ok | run: $(cat /tmp/hello-out.txt) | $listing"
    if [ "$rc" -eq 0 ]; then
        echo "BOOTCAMP HELLO OK"
    else
        echo "BOOTCAMP HELLO FAILED"
    fi
else
    echo "BUILD FAILED:" >&2
    cat /tmp/hello-build.log >&2
    cp /tmp/hello-build.log /tmp/build.log 2>/dev/null
    echo "BOOTCAMP HELLO FAILED"
fi
{
    if [ "$rc" -eq 0 ]; then
        echo "hello: $(cat /tmp/hello-out.txt)"
        echo "binary: $listing"
        echo "hello: OK"
    else
        echo "build log:"
        cat /tmp/hello-build.log
        echo "hello: FAILED"
    fi
} > "$out" 2>&1
exit "$rc"
