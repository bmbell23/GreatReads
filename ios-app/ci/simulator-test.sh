#!/bin/bash
# Run the built app in a simulator: once with no server (retry screen), once
# with a stub on the real server's address (page loads). Usage: simulator-test.sh <GreatReads.app>
# CI only: it puts the server's address on this Mac's loopback interface.
set -euo pipefail
APP="$1"
ID=com.bmbell23.greatreads
HERE="$(cd "$(dirname "$0")" && pwd)"
mkdir -p shots

UDID=$(xcrun simctl list devices available -j | python3 -c '
import json, sys
found = [d["udid"] for rt, ds in json.load(sys.stdin)["devices"].items() if "iOS" in rt
         for d in ds if d["name"].startswith("iPhone")]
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
xcrun simctl launch "$UDID" $ID
for _ in $(seq 30); do grep -q /js-ok stub.log && break; sleep 1; done
sleep 2
xcrun simctl io "$UDID" screenshot shots/2-loaded.png
cat stub.log
grep -q "GET /greatreads/" stub.log
grep -q "GET /js-ok" stub.log
xcrun simctl terminate "$UDID" $ID
echo "PASS"
