# Prodesk node fstab — NAS CIFS mounts

Prodesk (192.168.0.101, k3s node) mounts the TOS NAS at `192.168.0.2`.
This is node-level state, NOT managed by Flux. It lives in the node's
`/etc/fstab` and is not in this repo.

## The mounts

```
//192.168.0.2/public/Books /mnt/nas-books cifs credentials=/root/.smbcred_nas,vers=3.0,_netdev,x-systemd.automount,nofail 0 0
//192.168.0.2/public/Music /mnt/nas/music cifs credentials=/root/.smbcred_nas,vers=3.0,_netdev,x-systemd.automount,nofail 0 0
//192.168.0.2/public /mnt/nas-roms cifs guest,uid=1000,gid=0,forceuid,file_mode=0755,dir_mode=0755,_netdev,x-systemd.automount,nofail 0 0
```

There are exactly **three** mounts. `/mnt/nas/books` was a fourth entry that
mounted the *same* `public/Books` share as `/mnt/nas-books`; it was a duplicate
with nothing consuming it and was removed on 2026-12-25. Credentials come from
the root-only file `/root/.smbcred_nas` (mode 600) — never inline in fstab,
because `/etc/fstab` is world-readable.

`/mnt/nas-roms` must be the **entire** `public` share. `Books`, `Backups`,
`Music` and `Movies` are siblings of `roms` inside `public`, not children of
it. BookOrbit mounts `/mnt/nas-roms/Books` and the backup CronJobs write to
`/mnt/nas-roms/Backups`; both break if `/mnt/nas-roms` points at
`public/roms`.

`uid=1000,forceuid` on `/mnt/nas-roms` is what lets the BookOrbit container
(written as uid 1000) write into the share. The other two are read-mostly
and stay uid 0.

## Why `_netdev,x-systemd.automount,nofail`

Prodesk boots faster than the NAS answers. With a plain fstab mount the boot
loses the race and every CIFS mount fails:

```
CIFS: VFS: Error connecting to socket. Aborting operation. (rc=-101)
```

`x-systemd.automount` defers the mount to first access, by which time the
network is up. `nofail` stops a dead NAS from blocking the boot.

## The stale-bind trap (why a pod can see an empty NAS)

`x-systemd.automount` means the mount point is an **empty directory on the
root filesystem** until something touches it, and the automount trigger is
**asynchronous**: the first access returns that empty directory while the real
CIFS mount spins up in the background.

Kubernetes resolves a `hostPath` volume **once**, when it creates the pod's
sandbox. If that happens during the window before the automount has
materialised, the container is bound to the empty directory **forever** — even
after the CIFS mount appears on the node. The mount is live on the host; the
container just cannot see it.

This happened on 2026-11-17. Prodesk rebooted at 14:42, k3s came up, and
kubelet recreated the navidrome sandbox at ~14:43 — before the CIFS mount
materialised at 14:48:44. The pod then sat on an empty `/music` for 34 days.
Navidrome's own scanner saw an empty library, marked all **21,789** tracks
`missing=1`, and the Subsonic API (which the phone app uses) returned an empty
library while the web UI kept showing the metadata it had cached in SQLite.

**How to recognise it** — the node and the pod disagree about the filesystem:

```bash
# node says CIFS, pod says something else:
ssh prodesk 'stat -c %d /mnt/nas/music'
kubectl exec -n navidrome deploy/navidrome -- stat -c %d /music
kubectl exec -n navidrome deploy/navidrome -- ls -A /music | wc -l    # 0 = stale
```

The device IDs must match. If the pod's ID differs from the node's, the pod
holds a stale bind. Same symptom from the app side: the web UI shows albums
but the Subsonic API returns `{"albumList2":{}}` and streams 404.

**The fix** — delete the pod so a new sandbox re-resolves the path:

```bash
kubectl -n navidrome delete pod <pod> --grace-period=0 --force
```

Then rescan, so the `missing` flags clear:

```bash
kubectl -n navidrome exec deploy/navidrome -- \
  /app/navidrome scan -f --datafolder /data --musicfolder /music
```

A full scan (`-f`) re-imports ~12,975 tracks and takes about 20 minutes over
CIFS on 2.4 GHz. A quick scan is not enough — it trusts the folder
timestamps, which did not change while the mount was stale.

## The boot guard (prevents the race)

`tools/nas-mounts-guard.sh` starts each generated `.mount` unit and waits
until the path is genuinely a CIFS mount. It runs as
`nas-mounts-guard.service` with **`Before=k3s.service`**, so the mounts are
established before kubelet can create any sandbox. It always exits 0, so a
dead NAS can never block the cluster from booting.

Installed on Prodesk at `/usr/local/bin/nas-mounts-guard.sh` with the unit at
`/etc/systemd/system/nas-mounts-guard.service`. The install steps are in the
script's header comment.

One trap: the generated unit name for a path containing a hyphen is
**escaped**, so `systemctl start mnt-nas-books.mount` targets the wrong unit.
Use `systemd-escape --path --suffix=mount` to derive it:

| path | unit |
|---|---|
| `/mnt/nas/music` | `mnt-nas-music.mount` |
| `/mnt/nas-books` | `mnt-nas\x2dbooks.mount` |
| `/mnt/nas-roms` | `mnt-nas\x2droms.mount` |

Also note `findmnt -T` on an automount path reports **two** fstypes
(`autofs,cifs`), so test for `cifs` among them rather than comparing the
whole output to one string.

## Recovery after a node reboot

```bash
mount | grep nas                                  # what's actually mounted
sudo /usr/bin/mount -a                            # plain `mount -a` may not be on PATH
ls -d /mnt/nas-roms/Books /mnt/nas-roms/Backups    # share ROOT must resolve
stat -c '%u %g %a %n' /mnt/nas-roms/Books          # expect 1000 0 755
```

If `/mnt/nas-roms/Books` is missing, the mount source is wrong (`public/roms`
instead of `public`) — fix the fstab line, not the pod.

Stale pods after a node reboot show STATUS `Unknown`, which the
`status.phase!=Running` field selector does not catch. Delete them by name:

```bash
sudo /usr/local/bin/k3s kubectl -n <ns> delete pod <pod> --grace-period=0 --force
```

A pod can also be Running and still hold a stale bind (see above) — check the
device IDs, not just the pod status.

## Diagnosing what was mounted before a reboot

`/home/silas/sweep.log` on Prodesk records the previous boot's full mount
table. It is the fastest way to see the mount configuration that actually
worked, rather than what someone intended to configure.

## Verify the backup pipeline end to end

The BookOrbit backup CronJob exercises the write path through the mount:

```bash
sudo /usr/local/bin/k3s kubectl -n backup create job \
  --from=cronjob/bookorbit-backup verify-$(date +%s)
sudo /usr/local/bin/k3s kubectl -n backup logs job/verify-<ts> --tail=14
```

Expect `published /backups/Backups/bookorbit/...` and a matching sha256, then
confirm the artifact exists at `/mnt/nas-roms/Backups/bookorbit/`.
