#!/bin/bash
# Run the built app in a simulator: once with no server (retry screen), once
# with a stub on the real server's address: load a page, open a book, switch apps
# and leave the book. An iPad, because that's the device it's for, and hiding the
# clock there makes the page taller, which the test measures. Usage: simulator-test.sh <GreatReads.app>
# CI only: it puts the server's address on this Mac's loopback interface.
set -euo pipefail
APP="$1"
ID=com.bmbell23.greatreads
HERE="$(cd "$(dirname "$0")" && pwd)"
mkdir -p shots

UDID=$(xcrun simctl list devices available -j | python3 -c '
import json, sys
found = [d["udid"] for rt, ds in json.load(sys.stdin)["devices"].items() if "iOS" in rt
         for d in ds if d["name"].startswith("iPad")]
print(found[-1])')
xcrun simctl boot "$UDID"
xcrun simctl bootstatus "$UDID" -b
xcrun simctl install "$UDID" "$APP"

echo "== no server"
xcrun simctl launch "$UDID" $ID
sleep 25   # the app gives up after 10s
xcrun simctl io "$UDID" screenshot shots/1-offline.png
xcrun simctl terminate "$UDID" $ID   # fails if the app crashed

echo "== stub server"
sudo ifconfig lo0 alias 100.69.184.113/32
python3 "$HERE/stub_server.py" 2> stub.log &
trap 'kill %1' EXIT
sleep 2
START=$(date '+%Y-%m-%d %H:%M:%S')
seen() {   # wait for a page to report back
    for _ in $(seq 60); do grep -q "GET /$1" stub.log && return; sleep 1; done
    echo "FAIL: the page never fetched /$1"; cat stub.log; exit 1
}
height() { grep -o "GET /$1?h=[0-9]*" stub.log | tail -1 | grep -o '[0-9]*$'; }

xcrun simctl launch "$UDID" $ID
seen js-ok
sleep 1
xcrun simctl io "$UDID" screenshot shots/2-loaded.png

echo "== open a book"
touch go-reader
seen reader-ok
xcrun simctl io "$UDID" screenshot shots/3-reader.png

echo "== switch to another app and back"
xcrun simctl launch "$UDID" com.apple.Preferences
sleep 4
xcrun simctl launch "$UDID" $ID
sleep 4

echo "== leave the book"
touch go-leave
seen left-ok
xcrun simctl io "$UDID" screenshot shots/4-left.png
xcrun simctl terminate "$UDID" $ID   # fails if the app crashed

cat stub.log
xcrun simctl spawn "$UDID" log show --start "$START" --style compact \
    --predicate 'subsystem == "com.bmbell23.greatreads"' | tee app.log

fail=0
check() { if eval "$2"; then echo "ok   $1"; else echo "FAIL $1"; fail=1; fi; }
L=$(height js-ok); R=$(height reader-ok); B=$(height left-ok)
echo "page height: library $L, reader $R, after $B"
check "clock hides in a book"        '[ "$R" -gt "$L" ]'
check "clock returns after the book" '[ "$B" -eq "$L" ]'
# In order: the book's requests, brightness handed back while away and reapplied on
# return, then everything released on leaving.
order=$(grep -oE 'awake (true|false)|brightness (applied 0.40|restored)' app.log | uniq | tr '\n' ',')
echo "app log: $order"
check "keep awake and brightness, in order" \
    '[[ "$order" == *"awake true,brightness applied 0.40,brightness restored,brightness applied 0.40,awake false,brightness restored,"* ]]'
[ $fail = 0 ] && echo PASS
exit $fail
