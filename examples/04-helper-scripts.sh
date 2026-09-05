#!/bin/sh
# 04 Multi-file tasks: generate a helper script and direct-exec it.
#    toybox sh CRASHES if you run `sh helper.sh` as a child -- always
#    chmod +x and run the path (the kernel honours the #! line).
# run:    python3 scripts/sandbox.py --run-script examples/04-helper-scripts.sh --no-9p
# expect: exit_code 0; helper output appears, then "helper rc=0".
cat > /tmp/helper <<'H'
#!/bin/sh
echo "helper: args=$# first=$1"
for i in 1 2 3; do echo "helper: step $i"; done
H
chmod +x /tmp/helper
/tmp/helper alpha beta
echo "helper rc=$?"
# WRONG (would crash toybox sh):   sh /tmp/helper alpha beta
