#!/bin/sh
# Install the dslocal user record built by user-record.py. The password hash is inside ShadowHashData, the form
# a login session reads; dscl cannot set it here (no DirectoryService in the single-user shell, eDSUnknownNodeName)
# and the earlier ssh step needs the guest sshd, which does not always answer. The record is staged by the caller.
# Idempotent: a generateduid already on disk is kept, so group membership and file ownership stay put.
set -eu
U=${FIRSTBOOT_USER:-snap}
case "$U" in
  [a-z_]*) ;;
  *) echo "invalid FIRSTBOOT_USER: $U" >&2; exit 2 ;;
esac
case "$U" in *[!a-z0-9_-]*) echo "invalid FIRSTBOOT_USER: $U" >&2; exit 2 ;; esac
R=${FIRSTBOOT_RECORD:-}
[ -n "$R" ] && [ -f "$R" ] || { echo "FIRSTBOOT_RECORD is not a file" >&2; exit 2; }
D=/var/db/dslocal/nodes/Default
F="$D/users/$U.plist"
mkdir -p "$D/users"
GUID=$(/usr/bin/plutil -extract generateduid.0 raw "$F" 2>/dev/null || true)
[ -z "$GUID" ] || /usr/bin/plutil -replace generateduid.0 -string "$GUID" "$R"
cp "$R" "$F"
chown root:wheel "$F"; chmod 600 "$F"
mkdir -p "/Users/$U"; chown 501:20 "/Users/$U"; chmod 755 "/Users/$U"
touch /var/db/.AppleSetupDone; chown root:wheel /var/db/.AppleSetupDone
# Skip every first-run Setup Assistant pane: the intent is a desktop on the console, not a wizard in front of it.
for A in /Library/Preferences/com.apple.SetupAssistant.plist /Library/Preferences/com.apple.SetupAssistant.managed.plist; do
  test -e "$A" || /usr/bin/plutil -create xml1 "$A" 2>/dev/null || true
  for K in DidSeePrivacy DidSeeAppleID DidSeeSiriSetup DidSeeCloudSetup DidSeeScreenTime DidSeeAccessibility \
           DidSeeAppearanceSetup DidSeeDisplay DidSeeUpdate DidSeeLocation DidSeeTouchIDSetup DidSeePayment \
           DidSeeRegistration DidSeeiCloud; do
    /usr/bin/plutil -replace "$K" -bool YES "$A" 2>/dev/null || true
  done
  chown root:wheel "$A" 2>/dev/null || true; chmod 644 "$A" 2>/dev/null || true
  # the first-run panes are read again from the user domain: seed the same file under the new home
  mkdir -p "/Users/$U/Library/Preferences"
  cp "$A" "/Users/$U/Library/Preferences/${A##*/}" 2>/dev/null || true
done
chown -R 501:20 "/Users/$U/Library" 2>/dev/null || true
# Optional: a login agent that reports the session to the serial console, so a lab run can prove Dock and Finder
# without ssh or a UI. Enabled only when the caller sets FIRSTBOOT_PROOF=1.
if [ "${FIRSTBOOT_PROOF:-0}" = 1 ]; then
  P=/Library/LaunchAgents/com.snapintosh.proof.plist
  mkdir -p /Library/LaunchAgents
  cat > "$P" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.snapintosh.proof</string>
  <key>RunAtLoad</key><true/>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string><string>-c</string>
    <string>D=$(/usr/bin/pgrep -x Dock); F=$(/usr/bin/pgrep -x Finder); C=$(/usr/bin/who | /usr/bin/grep console | /usr/bin/awk '{print $1}'); /usr/bin/logger -t proof "Dock=$D Finder=$F Console=$C"; echo "PROOF Dock=$D Finder=$F Console=$C" > /dev/console</string>
  </array>
</dict>
</plist>
PLIST
  chown root:wheel "$P"; chmod 644 "$P"
fi
echo "user $U: installed (uid 501, ShadowHashData password)"
echo "user pass done"
sync
