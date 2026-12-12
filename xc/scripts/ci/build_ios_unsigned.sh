#!/usr/bin/env bash
# Never repeat IPA signing, provisioning, archiving or publication here.
set -euo pipefail
[[ $# == 4 && $1 == --build-name && $3 == --build-number ]] || exit 2
log="$(mktemp)"
trap 'rm -f "$log"' EXIT

for attempt in 1 2 3; do
  if flutter build ios --release --no-codesign "$@" 2>&1 | tee "$log"; then
    exit 0
  else
    status=("${PIPESTATUS[@]}")
  fi
  (( status[1] == 0 )) || exit "${status[1]}"
  (( status[0] == 1 && attempt < 3 )) || exit "${status[0]}"

  # Require the entire CocoaPods error group to be DNS failures. A partial
  # log, HTTP denial or subsequent Xcode error must not qualify for retry.
  awk '
    { sub(/\r$/, "") }
    /CDN: trunk Repo update failed - [0-9]+ error\(s\):$/ { groups++; expected = $(NF-1) }
    groups && /CDN: trunk URL couldn\047t be downloaded:/ {
      count++
      if (/Response: Couldn\047t resolve host name$/) dns++
    }
    /^Error running pod install$/ { pod = 1 }
    /Xcode build failed/ { build_failed = 1 }
    END { exit !(pod && !build_failed && groups == 1 && dns > 0 && dns == count && count == expected) }
  ' "$log" || exit "${status[0]}"

  echo "::warning::CocoaPods CDN DNS lookup failed. Retrying unsigned iOS preparation ($attempt/2)."
  sleep "$((attempt * 10))"
done
