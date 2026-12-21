#!/bin/sh
# macOS: run `hone run` every 15 minutes in your login session. Each tick exits in seconds when there is
# nothing to do, outside the allowed hours, or above the usage thresholds (see ~/.hone/config.json).
# Remove with: launchctl bootout gui/$(id -u)/$LABEL && rm ~/Library/LaunchAgents/$LABEL.plist
set -eu
LABEL="${LABEL:-local.hone.run}"
here=$(cd "$(dirname "$0")/.." && pwd)
home="${HONE_HOME:-$HOME/.hone}"
claude_dir=$(dirname "$(command -v claude)")
plist="$HOME/Library/LaunchAgents/$LABEL.plist"
mkdir -p "$home/logs" "$HOME/Library/LaunchAgents"
cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$here/bin/hone</string><string>run</string></array>
  <key>StartInterval</key><integer>900</integer>
  <key>RunAtLoad</key><true/>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>$claude_dir:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>HONE_HOME</key><string>$home</string>
  </dict>
  <key>StandardOutPath</key><string>$home/logs/launchd.out</string>
  <key>StandardErrorPath</key><string>$home/logs/launchd.err</string>
</dict></plist>
PLIST
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$plist"
echo "installed $LABEL -> $plist"
