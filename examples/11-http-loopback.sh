#!/bin/sh
# 11 The guest has NO external network, but the TCP stack works: serve a
#    directory with toybox httpd on loopback and fetch from it with wget.
# run:    python3 scripts/sandbox.py --run-script examples/11-http-loopback.sh --no-9p
# expect: exit_code 0; the served line echoed back, then "404 as expected".
ifconfig lo 127.0.0.1 netmask 255.0.0.0 up
mkdir -p /tmp/www && echo "served by toybox httpd on $(uname -m)" > /tmp/www/index.html
netcat -p 8080 -s 127.0.0.1 -L httpd /tmp/www 2>/dev/null &
sleep 1
wget -O - http://127.0.0.1:8080/index.html 2>/dev/null || { echo "wget failed" >&2; exit 1; }
wget -O /dev/null http://127.0.0.1:8080/missing 2>/dev/null && echo "unexpected 200" >&2 || echo "404 as expected"
exit 0   # the background server is simply abandoned: the guest powers off
