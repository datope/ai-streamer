"""Provision ai-streamer-vm over SSH (127.0.0.1:2222) and verify Chromium CDP on 127.0.0.1:9222."""
from __future__ import annotations

import subprocess
import time
import urllib.request

import paramiko

VBOX = r"C:\Program Files\Oracle\VirtualBox\VBoxManage.exe"
VM_NAME = "ai-streamer-vm"

SETUP_SCRIPT = r"""set -e
export DEBIAN_FRONTEND=noninteractive

echo ">>> [1/5] apt-get update & install desktop/audio packages..."
sudo apt-get update -y
sudo apt-get install -y \
  xorg openbox lightdm lightdm-gtk-greeter \
  pulseaudio socat x11-xserver-utils unclutter \
  python3-venv python3-pip curl ca-certificates \
  fonts-noto-color-emoji fonts-dejavu-core

echo ">>> [2/5] Installing open-source Playwright Chromium into /opt/pw-browsers..."
sudo mkdir -p /opt/pw-venv /opt/pw-browsers
sudo python3 -m venv /opt/pw-venv
sudo /opt/pw-venv/bin/pip install --no-cache-dir playwright
sudo env PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers /opt/pw-venv/bin/playwright install chromium
sudo env PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers /opt/pw-venv/bin/playwright install-deps chromium
sudo chmod -R a+rX /opt/pw-browsers

echo ">>> [3/5] Writing LightDM auto-login & clean empty Openbox config..."
sudo mkdir -p /etc/lightdm/lightdm.conf.d
sudo tee /etc/lightdm/lightdm.conf.d/50-autologin.conf >/dev/null <<'EOF'
[Seat:*]
autologin-user=streamer
autologin-user-timeout=0
user-session=openbox
EOF

sudo tee /usr/local/bin/start-ai-browser.sh >/dev/null <<'EOF'
#!/usr/bin/env bash
export DISPLAY=:0
xsetroot -solid "#0e1015" || true
xset s off || true
xset -dpms || true
xset s noblank || true

pulseaudio --start || true

pkill -f "socat TCP-LISTEN:9222" 2>/dev/null || true
socat TCP-LISTEN:9222,fork,reuseaddr TCP:127.0.0.1:9223 &

CHROME_BIN="$(find /opt/pw-browsers -name chrome -type f 2>/dev/null | head -n 1)"
mkdir -p /home/streamer/ai-browser-profile
if [ -n "$CHROME_BIN" ]; then
  exec "$CHROME_BIN" \
    --remote-debugging-port=9223 \
    --user-data-dir=/home/streamer/ai-browser-profile \
    --no-first-run \
    --no-default-browser-check \
    --disable-sync \
    --disable-blink-features=AutomationControlled \
    --autoplay-policy=no-user-gesture-required \
    --window-position=0,0 \
    --window-size=1280,720 \
    --start-maximized \
    "about:blank"
fi
EOF
sudo chmod +x /usr/local/bin/start-ai-browser.sh

mkdir -p /home/streamer/.config/openbox /home/streamer/ai-browser-profile
cat > /home/streamer/.config/openbox/autostart <<'EOF'
xsetroot -solid "#0e1015" &
(sleep 2 && /usr/local/bin/start-ai-browser.sh) &
EOF
chmod +x /home/streamer/.config/openbox/autostart

cat > /home/streamer/.config/openbox/rc.xml <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<openbox_config xmlns="http://openbox.org/3.4/rc">
  <desktops><number>1</number></desktops>
  <applications>
    <application class="*">
      <decor>no</decor>
      <maximized>yes</maximized>
    </application>
  </applications>
</openbox_config>
EOF

echo ">>> [4/5] Enabling graphical LightDM session..."
sudo systemctl enable lightdm
sudo systemctl set-default graphical.target

echo ">>> [5/5] Provisioning complete!"
"""


def run_ssh_setup() -> None:
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect("127.0.0.1", port=2222, username="streamer", password="streamer", timeout=15)
    chan = ssh.get_transport().open_session()
    chan.set_combine_stderr(True)
    chan.exec_command("bash -s")
    chan.sendall(SETUP_SCRIPT.encode("utf-8"))
    chan.shutdown_write()

    while True:
        if chan.recv_ready():
            chunk = chan.recv(4096).decode("utf-8", "replace")
            print(chunk, end="", flush=True)
        elif chan.exit_status_ready():
            while chan.recv_ready():
                print(chan.recv(4096).decode("utf-8", "replace"), end="", flush=True)
            break
        else:
            time.sleep(0.2)

    code = chan.recv_exit_status()
    ssh.close()
    if code != 0:
        raise RuntimeError(f"VM setup failed with exit code {code}")


def reboot_with_vmsvga() -> None:
    print("\n>>> Switching graphics controller to vmsvga and rebooting VM cleanly...")
    subprocess.run([VBOX, "controlvm", VM_NAME, "acpipowerbutton"], check=False)
    for _ in range(25):
        out = subprocess.run([VBOX, "list", "runningvms"], capture_output=True, text=True).stdout
        if f'"{VM_NAME}"' not in out:
            break
        time.sleep(1)
    else:
        subprocess.run([VBOX, "controlvm", VM_NAME, "poweroff"], check=False)
        time.sleep(2)

    subprocess.run([VBOX, "modifyvm", VM_NAME, "--graphicscontroller", "vmsvga", "--vram", "128"], check=True)
    subprocess.run([VBOX, "startvm", VM_NAME, "--type", "gui"], check=True)

    print(">>> Waiting for Chromium CDP on http://127.0.0.1:9222/json/version ...")
    for i in range(60):
        try:
            with urllib.request.urlopen("http://127.0.0.1:9222/json/version", timeout=2) as r:
                body = r.read().decode("utf-8", "replace")
                print(f"[SUCCESS] CDP LIVE after {i+1}s:\n{body}")
                return
        except Exception:
            time.sleep(1.5)
    raise RuntimeError("Timed out waiting for Chromium CDP on 127.0.0.1:9222")


if __name__ == "__main__":
    run_ssh_setup()
    reboot_with_vmsvga()
