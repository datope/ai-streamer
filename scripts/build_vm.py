"""Automated VirtualBox Linux VM builder for AI Streamer (100% open-source stack).

Creates a cloud-init seed ISO (cidata.iso), imports official Ubuntu 24.04 OVA into
VirtualBox as 'ai-streamer-vm', configures 6 GB RAM, 4 vCPU, HDA audio to Windows/OBS,
NAT port forwarding (127.0.0.1:9222 -> guest 9222 for Playwright CDP), and boots it.
"""
from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pycdlib

ROOT = Path(__file__).resolve().parents[1]
VM_DIR = ROOT / "vm"
OVA_PATH = VM_DIR / "ubuntu-24.04.ova"
CIDATA_ISO = VM_DIR / "cidata.iso"
VM_NAME = "ai-streamer-vm"

META_DATA = """instance-id: ai-streamer-vm-01
local-hostname: ai-streamer
"""

USER_DATA = r"""#cloud-config
hostname: ai-streamer
manage_etc_hosts: true
users:
  - name: streamer
    gecos: AI Streamer
    sudo: ALL=(ALL) NOPASSWD:ALL
    groups: [adm, audio, video, plugdev, sudo]
    shell: /bin/bash
    lock_passwd: false
    plain_text_passwd: streamer

ssh_pwauth: true
package_update: true
packages:
  - xorg
  - openbox
  - lightdm
  - lightdm-gtk-greeter
  - pulseaudio
  - pavucontrol
  - socat
  - x11-xserver-utils
  - unclutter
  - virtualbox-guest-utils
  - virtualbox-guest-x11
  - python3-venv
  - python3-pip
  - curl
  - ca-certificates
  - fonts-noto-color-emoji
  - fonts-dejavu-core

write_files:
  - path: /etc/lightdm/lightdm.conf.d/50-autologin.conf
    content: |
      [Seat:*]
      autologin-user=streamer
      autologin-user-timeout=0
      user-session=openbox

  - path: /usr/local/bin/start-ai-browser.sh
    permissions: '0755'
    content: |
      #!/usr/bin/env bash
      set -e
      export DISPLAY=:0
      xsetroot -solid "#0e1015" || true
      xset s off || true
      xset -dpms || true
      xset s noblank || true

      # Start PulseAudio for VM -> Windows/OBS sound
      pulseaudio --start || true

      # Forward LAN/NAT port 9222 -> local Chromium CDP port 9223
      pkill -f "socat TCP-LISTEN:9222" 2>/dev/null || true
      socat TCP-LISTEN:9222,fork,reuseaddr TCP:127.0.0.1:9223 &

      # Locate open-source Playwright Chromium binary
      CHROME_BIN="$(find /opt/pw-browsers -name chrome -type f 2>/dev/null | head -n 1)"
      if [ -z "$CHROME_BIN" ]; then
        CHROME_BIN="$(command -v chromium-browser || command -v chromium || true)"
      fi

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

  - path: /home/streamer/.config/openbox/autostart
    permissions: '0755'
    content: |
      xsetroot -solid "#0e1015" &
      (sleep 2 && /usr/local/bin/start-ai-browser.sh) &

  - path: /home/streamer/.config/openbox/rc.xml
    permissions: '0644'
    content: |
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

runcmd:
  - mkdir -p /home/streamer/.config/openbox /home/streamer/ai-browser-profile /opt/pw-browsers
  - chown -R streamer:streamer /home/streamer
  - python3 -m venv /opt/pw-venv
  - /opt/pw-venv/bin/pip install --no-cache-dir playwright
  - env PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers /opt/pw-venv/bin/playwright install chromium
  - env PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers /opt/pw-venv/bin/playwright install-deps chromium
  - chmod -R a+rX /opt/pw-browsers
  - systemctl enable lightdm
  - systemctl set-default graphical.target
  - touch /var/lib/ai-streamer-vm-ready
  - systemctl restart lightdm
"""


def find_vboxmanage() -> str:
    found = shutil.which("VBoxManage")
    if found:
        return found
    for cand in (
        r"C:\Program Files\Oracle\VirtualBox\VBoxManage.exe",
        r"C:\Program Files (x86)\Oracle\VirtualBox\VBoxManage.exe",
    ):
        if Path(cand).exists():
            return cand
    raise FileNotFoundError("VBoxManage.exe not found — install Oracle VirtualBox first.")


def build_cidata_iso() -> Path:
    VM_DIR.mkdir(parents=True, exist_ok=True)
    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, joliet=3, vol_ident="CIDATA")

    meta_bytes = META_DATA.encode("utf-8")
    user_bytes = USER_DATA.encode("utf-8")

    iso.add_fp(
        io.BytesIO(meta_bytes),
        len(meta_bytes),
        "/META_DAT.;1",
        joliet_path="/meta-data",
    )
    iso.add_fp(
        io.BytesIO(user_bytes),
        len(user_bytes),
        "/USER_DAT.;1",
        joliet_path="/user-data",
    )
    if CIDATA_ISO.exists():
        CIDATA_ISO.unlink()
    iso.write(str(CIDATA_ISO))
    iso.close()
    print(f"[OK] Created cloud-init seed ISO: {CIDATA_ISO}")
    return CIDATA_ISO


def run_vbox(vbox: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    cmd = [vbox, *args]
    print("  >", " ".join(cmd))
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and res.returncode != 0:
        raise RuntimeError(f"VBoxManage failed ({res.returncode}): {res.stderr.strip() or res.stdout.strip()}")
    return res


def ensure_vm(vbox: str) -> None:
    existing = run_vbox(vbox, "list", "vms", check=False).stdout
    if f'"{VM_NAME}"' in existing:
        print(f"[INFO] VM '{VM_NAME}' already exists — updating settings.")
    else:
        if not OVA_PATH.exists():
            raise FileNotFoundError(f"OVA not found: {OVA_PATH}")
        print(f"[IMPORT] Importing {OVA_PATH.name} as '{VM_NAME}' ...")
        run_vbox(
            vbox,
            "import",
            str(OVA_PATH),
            "--vsys", "0",
            "--vmname", VM_NAME,
            "--memory", "6144",
            "--cpus", "4",
        )

    # Configure VM hardware: 6 GB RAM ceiling, 4 CPUs, VMSVGA 128 MB, NAT, HDA audio to Windows/OBS
    run_vbox(
        vbox,
        "modifyvm", VM_NAME,
        "--memory", "6144",
        "--cpus", "4",
        "--vram", "128",
        "--graphicscontroller", "vmsvga",
        "--nic1", "nat",
        "--audio-driver", "default",
        "--audio-controller", "hda",
        "--audio-out", "on",
        "--clipboard-mode", "bidirectional",
    )

    # Configure NAT port forwarding: 127.0.0.1:9222 -> guest:9222 (Playwright CDP), 2222 -> 22 (SSH)
    run_vbox(vbox, "modifyvm", VM_NAME, "--natpf1", "delete", "cdp", check=False)
    run_vbox(vbox, "modifyvm", VM_NAME, "--natpf1", "delete", "ssh", check=False)
    run_vbox(vbox, "modifyvm", VM_NAME, "--natpf1", "cdp,tcp,127.0.0.1,9222,,9222")
    run_vbox(vbox, "modifyvm", VM_NAME, "--natpf1", "ssh,tcp,127.0.0.1,2222,,22")

    # Attach cloud-init seed ISO as DVD drive so first boot auto-configures desktop + Chromium
    iso_path = build_cidata_iso()
    info = run_vbox(vbox, "showvminfo", VM_NAME, "--machinereadable").stdout
    ctrl_name = "IDE"
    for line in info.splitlines():
        if line.startswith("storagecontrollername") and ("IDE" in line or "SATA" in line or "SCSI" in line):
            val = line.split("=", 1)[1].strip().strip('"')
            if "IDE" in val or "SATA" in val:
                ctrl_name = val
                break

    # Try attaching DVD on port 1 device 0 (fallback port 2)
    attached = False
    for port, dev in (("1", "0"), ("0", "1"), ("2", "0")):
        res = run_vbox(
            vbox,
            "storageattach", VM_NAME,
            "--storagectl", ctrl_name,
            "--port", port,
            "--device", dev,
            "--type", "dvddrive",
            "--medium", str(iso_path),
            check=False,
        )
        if res.returncode == 0:
            attached = True
            print(f"[OK] Attached cidata.iso on {ctrl_name} port={port} dev={dev}")
            break
    if not attached:
        # Add dedicated IDE controller for cidata.iso
        run_vbox(vbox, "storagectl", VM_NAME, "--name", "CloudInitIDE", "--add", "ide", check=False)
        run_vbox(
            vbox,
            "storageattach", VM_NAME,
            "--storagectl", "CloudInitIDE",
            "--port", "0",
            "--device", "0",
            "--type", "dvddrive",
            "--medium", str(iso_path),
        )
        print("[OK] Attached cidata.iso on new CloudInitIDE controller")

    print(f"[READY] VM '{VM_NAME}' is ready! Start with: \"{vbox}\" startvm {VM_NAME} --type gui")


if __name__ == "__main__":
    vbox_bin = find_vboxmanage()
    ensure_vm(vbox_bin)
    if "--start" in sys.argv:
        run_vbox(vbox_bin, "startvm", VM_NAME, "--type", "gui")
