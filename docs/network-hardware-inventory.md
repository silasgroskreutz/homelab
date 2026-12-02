# Network Hardware Inventory

Last gathered: 2026-12-01 (from Virgil, 192.168.0.105). Re-verify with the commands in
`~/.hermes/skills/homelab/network-hardware-inventory/SKILL.md`.

## Summary

| Device | Model | Serial / ID | IP | MAC |
|---|---|---|---|---|
| Router / gateway | Actiontec T3260 (TDS) | serial: N/A | 192.168.0.1 | 84:e8:92:22:5d:80 |
| NAS | TerraMaster F2-223 (2-bay) | device name TNAS-3141, TOS 5.1.123-00529 | 192.168.0.2 | 6c:bf:b5:3:31:42 |
| Printer | HP OfficeJet Pro 9010 series | TH09B770XR / UUID 2799a0fa-b46b-56c2-eb05-bd3c6162fb92 | 192.168.0.4 | 84:2a:fd:9f:d:17 |
| Prodesk | HP ProDesk 600 G3 DM | 8CG73356PQ | 192.168.0.101 | a0:47:d7:4d:ad:cf (WiFi) |
| Virgil (Mac mini) | Mac mini M4 (Mac16,10, MU9D3LL/A) | YHRHL216T5 | 192.168.0.105 | de:af:e3:02:63:f5 |

## Mac mini "Virgil" — 192.168.0.105

- Apple M4, 10 cores (4 performance / 6 efficiency), 16 GB unified memory
- Internal SSD: `APPLE SSD AP0256Z`
- System firmware 13822.61.10, OS Loader 11881.140.96
- Hardware UUID 7786BD6D-6A81-5498-8115-1C7FF01A9707
- Provisioning UDID 00008132-001410820AD3801C
- macOS 15.7.3, en1 = 192.168.0.105
- Role: Hermes gateway (8644), dashboard (9119), webapp (9120), Ollama (11434), Camofox (9377)

## Prodesk — 192.168.0.101

- HP ProDesk 600 G3 DM, system serial **8CG73356PQ**, board serial PGAXV0ENN91ASD
- BIOS P22 Ver. 02.45
- CPU: Intel Core i5-7500T @ 2.70 GHz, 4 cores / 4 threads, 800 MHz – 3300 MHz
- RAM: 16 GB (15 GiB visible), swap 4 GiB
- Storage: Samsung SSD SM841 256 GB (7 mm), serial `S12LNEAD500858`, `sda`
  - sda1 1G /boot/efi, sda2 2G /boot, sda3 235.4G LVM `ubuntu--vg-ubuntu--lv` → /
- OS: Ubuntu 24.04.5 LTS, kernel 7.0.0-43-generic
- k3s v1.35.4+k3s1, node `prodesk1` (control-plane, up 202d), containerd 2.2.3-k3s1
- Networking: wired `eno1` DOWN; **on WiFi `wlxa047d74dadcf`** — this is the only
  default route, so `nmcli con up` on this box bounces the node's single route
- Docker registry `homelab-registry` runs here on :5000

## NAS "TNAS-3141" — 192.168.0.2

- TerraMaster **F2-223**, 2-bay NAS
- TOS firmware **5.1.123-00529**
- Pool: 7.3 TiB total / 5.2 TiB used / 2.1 TiB free (72%)
- SMB shares: `public` (all media), `AI_bot` (home dirs), `Plex`, `usbshare1`, `IPC$`
- SMB user: AI_bot — creds `~/.hermes/credentials/nas-smb.txt` (600)
- TOS web UI: http://192.168.0.2:8181/tos/ (also https://192.168.0.2:5443/)
- macOS mount: `~/NAS` via launchd `com.nas.mount` → `//AI_bot@TNAS-3141/public`
- NAS hostnames in SMB metadata are `TNAS-3141`; mount with the hostname, not the IP,
  or macOS may re-resolve to a stale path.

## Printer — 192.168.0.4

- HP OfficeJet Pro 9010 series, serial **TH09B770XR**
- AirPrint + IPP; CUPS queue on Virgil is `hp9010` → `ipp://192.168.0.4:631/ipp/print`
- Enable with: `lp -d hp9010 f.pdf`
- Serial is exposed unauthenticated at
  `http://192.168.0.4/DevMgmt/ProductConfigDyn.xml` (`<dd:SerialNumber>`)

## Router / gateway — 192.168.0.1

- Actiontec T3260 (TDS Telecom), firmware 32.165L.06f
- Serial reported as `N/A` by the device itself
- Static web UI on port 80 (micro_httpd); device info is embedded in
  `modemstatus_home.html` as
  `var devinfo='T3260|N/A|32.165L.06f|5483895.52|tmp_hardware1.0'`
  (model | serial | firmware | uptime_secs | hardware)
- Pull it unauthenticated: `curl -s http://192.168.0.1/modemstatus_home.html | grep -oE "devinfo='[^']*'"`

## Other hosts seen on 192.168.0.0/24

| IP | MAC | OUI vendor | Notes |
|---|---|---|---|
| .3 | — | — | pingable, no open ports, ttl 64 |
| .5 | 94:bb:43:f3:f4:f7 | AzureWave Technology | pingable ttl 128 |
| .7 | 8:8f:c3:b4:d6:1b | Compal Information (Kunshan) | pingable ttl 128 — laptop NIC |
| .13 | dc:e9:94:8f:c7:8d | Cloud Network Technology (Singapore) | pingable ttl 128 |
| .8 .9 .10 .11 .14 | — | — | pingable, no open ports |

None of these publish hostnames. .14 was in the ping sweep but not in the ARP cache.

## Known gaps

- **NAS drive models / serials / SMART** — behind the TOS 5.1 web login. Only model,
  firmware and device name are readable unauthenticated
  (`/v2/welcome`, `/v2/Initialise/GetDeviceName`).
- **Prodesk SMART attributes** — `smartctl` needs sudo on that box.
- **Router serial** — device reports N/A.
- **Identities of .5 / .7 / .13** — OUI vendor only.
