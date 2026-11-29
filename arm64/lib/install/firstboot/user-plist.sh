#!/bin/sh
# Make the first macOS account directly in dslocal: DirectoryService is not running in the single-user shell.
# The password is set here, offline, as SALTED-SHA512-PBKDF2 (the hash dscl writes); the earlier flow set it later
# over ssh, which the lab's guest sshd does not always serve. autologin is set by golden-phase1.sh right after this.
# Idempotent: an account the pass already made is kept and its password fields are rewritten.
set -eu
U=${FIRSTBOOT_USER:-snap}
case "$U" in
  [a-z_]*) ;;
  *) echo "invalid FIRSTBOOT_USER: $U" >&2; exit 2 ;;
esac
case "$U" in *[!a-z0-9_-]*) echo "invalid FIRSTBOOT_USER: $U" >&2; exit 2 ;; esac
SALT=${FIRSTBOOT_SALT:-}
ENTROPY=${FIRSTBOOT_ENTROPY:-}
case "$SALT$ENTROPY" in
  *[!A-Za-z0-9+/=]*) echo "FIRSTBOOT_SALT/FIRSTBOOT_ENTROPY are not base64" >&2; exit 2 ;;
esac
[ -n "$SALT" ] && [ -n "$ENTROPY" ] || { echo "FIRSTBOOT_SALT and FIRSTBOOT_ENTROPY are required" >&2; exit 2; }
D=/var/db/dslocal/nodes/Default
F="$D/users/$U.plist"
g=$(/usr/bin/plutil -extract generateduid.0 raw "$F" 2>/dev/null || /usr/bin/uuidgen)
cat > "$F" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>name</key><array><string>$U</string></array>
	<key>uid</key><array><string>501</string></array>
	<key>gid</key><array><string>20</string></array>
	<key>home</key><array><string>/Users/$U</string></array>
	<key>shell</key><array><string>/bin/zsh</string></array>
	<key>realname</key><array><string>$U</string></array>
	<key>passwd</key><array><string>SALTED-SHA512-PBKDF2</string></array>
	<key>SALTED-SHA512-PBKDF2</key>
	<dict>
		<key>entropy</key><data>$ENTROPY</data>
		<key>iterations</key><integer>40000</integer>
		<key>salt</key><data>$SALT</data>
	</dict>
	<key>generateduid</key><array><string>$g</string></array>
</dict>
</plist>
PLIST
chown root:wheel "$F"; chmod 600 "$F"
mkdir -p "/Users/$U"; chown 501:20 "/Users/$U"; chmod 755 "/Users/$U"
touch /var/db/.AppleSetupDone; chown root:wheel /var/db/.AppleSetupDone
echo "user $U: created or updated (uid 501, admin, SALTED-SHA512-PBKDF2)"
echo "user pass done"
sync
