#!/bin/bash
# Submit a built macOS disk image to Apple notarization, wait for acceptance,
# and staple + validate the ticket on the DMG itself. The .app inside was
# already notarized and stapled by electron-builder during signing.
#
# Credentials come from the environment (never argv):
#   APPLE_ID + APPLE_APP_SPECIFIC_PASSWORD + APPLE_TEAM_ID
# or
#   APPLE_KEYCHAIN_PROFILE (+ optional APPLE_KEYCHAIN)
#
# Usage: notarize-mac.sh <path-to.dmg>
set -euo pipefail

DMG=${1:?usage: notarize-mac.sh <path-to.dmg>}
[ -f "$DMG" ] || { echo "error: DMG not found: $DMG" >&2; exit 1; }

AUTH=()
if [ -n "${APPLE_ID:-}" ] || [ -n "${APPLE_APP_SPECIFIC_PASSWORD:-}" ] || [ -n "${APPLE_TEAM_ID:-}" ]; then
  if [ -z "${APPLE_ID:-}" ] || [ -z "${APPLE_APP_SPECIFIC_PASSWORD:-}" ] || [ -z "${APPLE_TEAM_ID:-}" ]; then
    echo "error: APPLE_ID, APPLE_APP_SPECIFIC_PASSWORD and APPLE_TEAM_ID must all be set" >&2
    exit 1
  fi
  AUTH=(--apple-id "$APPLE_ID" --password "$APPLE_APP_SPECIFIC_PASSWORD" --team-id "$APPLE_TEAM_ID")
elif [ -n "${APPLE_KEYCHAIN_PROFILE:-}" ]; then
  AUTH=(--keychain-profile "$APPLE_KEYCHAIN_PROFILE")
  if [ -n "${APPLE_KEYCHAIN:-}" ]; then AUTH+=(--keychain "$APPLE_KEYCHAIN"); fi
else
  echo "error: no notarization credentials configured (set APPLE_ID/APPLE_APP_SPECIFIC_PASSWORD/APPLE_TEAM_ID or APPLE_KEYCHAIN_PROFILE)" >&2
  exit 1
fi

echo "Submitting $DMG to Apple notarization (notarytool submit --wait)…"
SUBMIT_JSON=$(mktemp)
trap 'rm -f "$SUBMIT_JSON"' EXIT
xcrun notarytool submit "$DMG" "${AUTH[@]}" --wait --output-format json | tee "$SUBMIT_JSON"

STATUS=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("status",""))' "$SUBMIT_JSON")
if [ "$STATUS" != "Accepted" ]; then
  echo "error: notarization status was '$STATUS' (expected Accepted)" >&2
  ID=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("id",""))' "$SUBMIT_JSON")
  if [ -n "$ID" ]; then
    echo "--- notarization log $ID ---" >&2
    xcrun notarytool log "$ID" "${AUTH[@]}" >&2 || true
  fi
  exit 1
fi

echo "Stapling notarization ticket to $DMG…"
xcrun stapler staple "$DMG"
xcrun stapler validate "$DMG"
echo "Notarized and stapled: $DMG"
