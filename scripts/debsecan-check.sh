#!/usr/bin/env bash
# Report known CVEs in the packages of a built runtime image, using Debian's security tracker.
#
#   docker build --pull --no-cache --target runtime -t invoices-runtime:scan .
#   scripts/debsecan-check.sh invoices-runtime:scan
#
# debsecan is installed into a throwaway container as root, but it reads the dpkg status copied
# before that install, so the report covers exactly the packages that ship in the image.
# Writes Markdown to $GITHUB_STEP_SUMMARY (stdout when unset). Exits 1 when there is a
# high-urgency CVE, or a CVE that Debian has already fixed but the image does not have yet
# (then the base image or the apt sources are stale). Exits 2 when the scan itself fails.
set -euo pipefail

image=${1:?usage: $0 IMAGE}
suite=${DEBSECAN_SUITE:-trixie}
summary=${GITHUB_STEP_SUMMARY:-/dev/stdout}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

if ! docker run --rm --user root -e DEBIAN_FRONTEND=noninteractive "$image" sh -c '
    set -e
    cp /var/lib/dpkg/status /tmp/status.image
    apt-get update -qq >&2
    apt-get install -y -qq --no-install-recommends debsecan > /dev/null
    debsecan --suite "$1" --status /tmp/status.image --format summary
  ' sh "$suite" > "$work/all.txt"; then
  echo "debsecan scan failed" >&2
  exit 2
fi

# Summary lines look like "CVE-2026-1234 libfoo (fixed, remotely exploitable, high urgency)".
grep -E '\((.*, )?high urgency' "$work/all.txt" > "$work/high.txt" || true
grep -E '\(fixed[,)]' "$work/all.txt" > "$work/fixed.txt" || true
total=$(wc -l < "$work/all.txt")
high=$(wc -l < "$work/high.txt")
fixed=$(wc -l < "$work/fixed.txt")

{
  echo "## debsecan: $image ($suite)"
  echo
  echo "| | count |"
  echo "|---|---|"
  echo "| package/CVE pairs | $total |"
  echo "| high urgency | $high |"
  echo "| fix available in Debian, missing in image | $fixed |"
  echo
  if [ "$high" -gt 0 ] || [ "$fixed" -gt 0 ]; then
    echo "### Failing entries"
    echo
    echo '```'
    sort -u "$work/high.txt" "$work/fixed.txt"
    echo '```'
    echo
  fi
  echo "<details><summary>Open CVEs per package</summary>"
  echo
  echo '```'
  awk '{print $2}' "$work/all.txt" | sort | uniq -c | sort -rn
  echo '```'
  echo "</details>"
  echo
  echo "<details><summary>Full list</summary>"
  echo
  echo '```'
  cat "$work/all.txt"
  echo '```'
  echo "</details>"
} >> "$summary"

if [ "$high" -gt 0 ] || [ "$fixed" -gt 0 ]; then
  echo "debsecan: $high high-urgency, $fixed fixed-but-missing; rebuild the image and redeploy" >&2
  exit 1
fi
