#!/bin/bash
# Rebuild futures-sync-runner. WARNING: a rebuild changes the code hash, so
# macOS forgets the Desktop grant — kickstart the job afterwards and click
# Allow on the prompt (or the reports push goes back to EPERM / push_rev=23).
set -e
cd "$(dirname "$0")"
/usr/bin/clang -O2 -Wall -o futures-sync-runner futures-sync-runner.c
/usr/bin/codesign -s - -f -i com.joe.futures-sync-runner futures-sync-runner
/usr/bin/codesign -dv futures-sync-runner 2>&1 | grep -E 'Identifier|CDHash'
