#!/usr/bin/env bash
# Validate e-invoice samples with the official validators (docs/EINVOICE-ISSUE.md, "Validation").
#
#   scripts/einvoice-validate.sh SAMPLES [REPORTS]
#   scripts/einvoice-validate.sh --versions     # cache key for CI
#
# SAMPLES holds *.pdf and *.xml from scripts/einvoice-samples.py. Every file goes to Mustang
# (ZUGFeRD / Factur-X XML rules; for PDFs also veraPDF PDF/A-3b), every XML with the XRechnung
# guideline ID also to the KoSIT validator with the XRechnung configuration. Fails on any invalid
# file or KoSIT reject. Reports land in REPORTS (default SAMPLES/reports).
#
# The jars are downloaded into $EINVOICE_TOOLS (default ~/.cache/einvoice-validators) and their
# SHA-256 is checked on every run, cached or not. Needs java (17 or newer), curl, unzip, sha256sum.
# To bump a version, change it and its checksum below (GitHub release asset digest, see
# docs/EINVOICE-ISSUE.md).
set -euo pipefail

KOSIT_VERSION=1.6.3
KOSIT_SHA256=799e64befca97d4080e03608c80b85dd5a5ecc5f4ae4f35d1116ec2855b9a7c9
XR_CONF_VERSION=2026-08-31
XR_CONF_FILE=xrechnung-3.0.2-validator-configuration-$XR_CONF_VERSION.zip
XR_CONF_SHA256=2530cd107c414511c5d0462ec10f886910395abfca820db82e83d70bf01221a8
MUSTANG_VERSION=2.27.0
MUSTANG_SHA256=731ec37f62048202ca28b0d05c4e66ec96363acd547ae0c39fec1d979a83bb70

if [ "${1:-}" = "--versions" ]; then
    echo "kosit-$KOSIT_VERSION-xr-$XR_CONF_VERSION-mustang-$MUSTANG_VERSION"
    exit 0
fi
if [ $# -lt 1 ] || [ $# -gt 2 ] || [ ! -d "$1" ]; then
    sed -n '4,5p' "$0" | sed 's/^# *//' >&2
    exit 2
fi
SAMPLES=$(cd "$1" && pwd)
REPORTS=${2:-$SAMPLES/reports}
TOOLS=${EINVOICE_TOOLS:-$HOME/.cache/einvoice-validators}
JAVA=${JAVA:-java}
mkdir -p "$REPORTS" "$TOOLS"
REPORTS=$(cd "$REPORTS" && pwd)

fetch() { # url sha256 file
    local url=$1 sum=$2 file=$TOOLS/$3
    if [ ! -f "$file" ]; then
        echo "Downloading $url"
        curl -fsSL --retry 3 -o "$file.part" "$url"
        mv "$file.part" "$file"
    fi
    if ! echo "$sum  $file" | sha256sum -c --quiet - >/dev/null 2>&1; then
        echo "SHA-256 mismatch for $file (expected $sum), removing it" >&2
        rm -f "$file"
        exit 1
    fi
}
fetch "https://github.com/itplr-kosit/validator/releases/download/v$KOSIT_VERSION/validator-$KOSIT_VERSION-standalone.jar" \
    "$KOSIT_SHA256" "kosit-validator-$KOSIT_VERSION.jar"
fetch "https://github.com/itplr-kosit/validator-configuration-xrechnung/releases/download/v$XR_CONF_VERSION/$XR_CONF_FILE" \
    "$XR_CONF_SHA256" "$XR_CONF_FILE"
fetch "https://github.com/ZUGFeRD/mustangproject/releases/download/core-$MUSTANG_VERSION/Mustang-CLI-$MUSTANG_VERSION.jar" \
    "$MUSTANG_SHA256" "Mustang-CLI-$MUSTANG_VERSION.jar"

# The configuration is unpacked fresh from the verified zip on every run.
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
unzip -q "$TOOLS/$XR_CONF_FILE" -d "$work/xr"

shopt -s nullglob
files=("$SAMPLES"/*.pdf "$SAMPLES"/*.xml)
if [ ${#files[@]} -eq 0 ]; then
    echo "No *.pdf or *.xml in $SAMPLES" >&2
    exit 1
fi

status=0
rows=()
row() { # file check result
    rows+=("| $1 | $2 | $3 |")
    printf '%-28s %-16s %s\n' "$1" "$2" "$3"
}

# Mustang, one run per file. A PDF gets a <pdf> (veraPDF) and an <xml> part, an XML only the latter;
# every <summary> must be valid.
for f in "${files[@]}"; do
    name=$(basename "$f")
    report=$REPORTS/$name.mustang.xml
    "$JAVA" -jar "$TOOLS/Mustang-CLI-$MUSTANG_VERSION.jar" --action validate --source "$f" --no-notices \
        >"$report" 2>"$REPORTS/$name.mustang.log" || true
    warnings=$(grep -c '<warning' "$report" || true)
    ok=1
    grep -q '<summary status="valid"/>' "$report" || ok=0
    bad=$(grep -o '<summary status="[^"]*"' "$report" | grep -cv 'status="valid"' || true)
    [ "$bad" = 0 ] || ok=0
    check=Mustang
    if [[ $name == *.pdf ]]; then
        check="Mustang+veraPDF"
        grep -q 'profileName="PDF/A-3b validation profile"[^>]*isCompliant="true"' "$report" || ok=0
    fi
    if [ $ok = 1 ]; then
        row "$name" "$check" "valid ($warnings warnings)"
    else
        row "$name" "$check" "**INVALID**"
        status=1
    fi
done

# KoSIT, one run for all XRechnung XMLs.
xr=()
for f in "$SAMPLES"/*.xml; do
    if grep -q 'urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0' "$f"; then xr+=("$f"); fi
done
if [ ${#xr[@]} -eq 0 ]; then
    row "(none)" KoSIT "**no XRechnung XML found**"
    status=1
else
    "$JAVA" -jar "$TOOLS/kosit-validator-$KOSIT_VERSION.jar" -r "$work/xr" -s "$work/xr/scenarios.xml" \
        -o "$REPORTS" -h "${xr[@]}" >"$REPORTS/kosit.log" 2>&1 || true
    for f in "${xr[@]}"; do
        name=$(basename "$f")
        report=$REPORTS/${name%.xml}-report.xml
        if [ -f "$report" ] && grep -q '<rep:accept' "$report" && ! grep -q '<rep:reject' "$report"; then
            row "$name" KoSIT accept
        else
            row "$name" KoSIT "**REJECT**"
            status=1
        fi
    done
fi

if [ $status = 0 ]; then result="all valid"; else result="FAILED, reports in $REPORTS"; fi
echo "E-invoice validation: $result"
if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    {
        echo "### E-invoice validation: $result"
        echo
        echo "KoSIT $KOSIT_VERSION with XRechnung configuration $XR_CONF_VERSION, Mustang $MUSTANG_VERSION (veraPDF PDF/A-3b)."
        echo
        echo "| File | Check | Result |"
        echo "|---|---|---|"
        printf '%s\n' "${rows[@]}"
    } >>"$GITHUB_STEP_SUMMARY"
fi
exit $status
