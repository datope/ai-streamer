#!/usr/bin/env bash
# ==============================================================================
# One-shot setup script for the isolated Linux VM (Xubuntu / Debian Xfce)
# Run inside the VM after installing Linux:
#   chmod +x vm_setup_linux.sh && ./vm_setup_linux.sh
# ==============================================================================
set -e

echo ">>> [1/4] Updating system and installing Chromium + socat..."
sudo apt-get update -y
sudo apt-get install -y chromium chromium-browser socat xdotool 2>/dev/null || \
  sudo apt-get install -y chromium socat xdotool

CHROME_BIN="$(command -v chromium || command -v chromium-browser || command -v google-chrome)"
echo ">>> Found browser binary: $CHROME_BIN"

echo ">>> [2/4] Cleaning desktop (empty dark background, zero icons)..."
mkdir -p "$HOME/Desktop"
rm -rf "$HOME/Desktop/"* 2>/dev/null || true
if command -v xfconf-query >/dev/null 2>&1; then
  xfconf-query -c xfce4-desktop -p /desktop-icons/style -n -t int -s 0 || true
fi

echo ">>> [3/4] Creating isolated browser profile and launch script..."
mkdir -p "$HOME/ai-browser-profile"

cat > "$HOME/start-ai-browser.sh" <<EOF
#!/usr/bin/env bash
# Expose Chromium DevTools Protocol on LAN port 9222 so Windows Playwright can control it.
# Note: Chromium binds CDP to 127.0.0.1 by default; socat bridges 0.0.0.0:9222 -> 127.0.0.1:9223.
pkill -f "socat TCP-LISTEN:9222" 2>/dev/null || true
socat TCP-LISTEN:9222,fork,reuseaddr TCP:127.0.0.1:9223 &

exec "$CHROME_BIN" \\
  --remote-debugging-port=9223 \\
  --user-data-dir="\$HOME/ai-browser-profile" \\
  --no-first-run \\
  --no-default-browser-check \\
  --disable-sync \\
  --disable-blink-features=AutomationControlled \\
  --autoplay-policy=no-user-gesture-required \\
  --start-maximized \\
  "about:blank"
EOF
chmod +x "$HOME/start-ai-browser.sh"

echo ">>> [4/4] Done!"
VM_IP="$(hostname -I | awk '{print $1}')"
echo "=================================================================="
echo "Run ./start-ai-browser.sh inside this VM."
echo "Then put this in your Windows ai-streamer/.env:"
echo "  BROWSER_CDP_URL=http://${VM_IP}:9222"
echo "=================================================================="
