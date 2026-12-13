# Running the QNX 8.0 QEMU target from Windows (WSL2)

QNX documents the QEMU quick-start target for Ubuntu 22.04/24.04 hosts. On Windows 11 the same image runs inside WSL2 Ubuntu 24.04, which exposes `/dev/kvm` (nested virtualisation). These are the steps used for Unsnarl.

## 1. Ubuntu and host packages (no QNX account needed)

```powershell
wsl --install -d Ubuntu-24.04
```
```sh
sudo apt-get update
sudo apt-get install -y qemu-system-x86 qemu-utils qemu-block-extra libvirt-daemon-system \
     libvirt-clients bridge-utils build-essential python3 openssh-client curl unzip
ls -l /dev/kvm            # must exist, or QEMU falls back to slow emulation
```

If `apt-get update` fails with `410 Gone` over plain HTTP, switch the sources to HTTPS:
`sudo sed -i 's#http://#https://#g' /etc/apt/sources.list.d/ubuntu.sources`.

## 2. QNX SDP 8.0 (needs your myQNX account)

1. Get the free non-commercial licence at <https://www.qnx.com/getqnx>, then accept and deploy it in myQNX.
2. Download the QNX Software Center for **Linux** (`qnx-setup-*-lin.run`) from your myQNX downloads. Inside Ubuntu, run:
   ```sh
   chmod +x qnx-setup-*-lin.run && ./qnx-setup-*-lin.run      # note the install folder it reports
   <install-folder>/qnxsoftwarecenter &                        # GUI opens via WSLg
   ```
3. In the Software Center: sign in, add an installation of **QNX SDP 8.0** at `~/qnx800`, and also install the package **`com.qnx.qnx800.quickstart.qemu`**.

## 3. Boot the target

```sh
source ~/qnx800/qnxsdp-env.sh
cd ~/qnx800/images/qemu && ./unpack_qemu_image.sh && cd qemu
sudo virsh net-start default 2>/dev/null || true    # creates virbr0, which the image's network uses
mkqnximage --run                                    # console login: root / root
mkqnximage --getip                                  # from a second terminal in the same folder
```

## 4. Build, deploy, record

```sh
cd /mnt/c/Users/<you>/Desktop/QNX/unsnarl     # or a clone inside WSL
make qnx
make deploy TARGET=root@<target-ip>
ssh root@<target-ip> sh /tmp/unsnarl/run-scenario.sh deadlock 20
sh scripts/collect.sh root@<target-ip>
```

The dashboard (`python3 host/unsnarl.py live`) listens on 127.0.0.1:8765 inside WSL. Windows browsers can reach it at `http://localhost:8765` because WSL forwards localhost.
