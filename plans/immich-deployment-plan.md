# Immich Deployment Plan — k3s (prodesk1) + public exposure

Status: plan written after verification. No cluster changes made yet.

---

## 1. Verified facts (checked on the live system)

| Item | Result |
|---|---|
| Cluster | single node `prodesk1` (192.168.0.101), k3s v1.35.4+k3s1, Ubuntu 24.04.5, containerd |
| CPU | Intel i5-7500T @ 2.70GHz, 4 cores, AVX2 present → x86-64-v3 OK (Immich ML needs ≥ x86-64-v2) |
| RAM | 15.8 GiB total, 7.87 GiB used (49%) → **~7.9 GiB free** |
| Disk | `/` 230.7G, 94.5G free (57% used) |
| StorageClass | only `local-path` (rancher.io/local-path) — no NFS/Ceph |
| GPU | Intel iGPU present: `/dev/dri/card1`, `/dev/dri/renderD128` |
| NAS | 192.168.0.2, **SMB/CIFS 445 open, NFS 2049 closed** |
| NAS mounts on prodesk1 | `/mnt/nas-roms` (cifs, uid=1000 forceuid), `/mnt/nas/books`, `/mnt/nas/music`, `/mnt/nas-books` |
| Ingress | Traefik `ingresscontroller` ready |
| TLS | cert-manager `letsencrypt-prod` active (ClusterIssuer) |
| CF API | `cfat_` token works on `/accounts/{id}/tunnels` (tunnel CRUD) — **fails** `/user/tokens/verify`; DNS write needs a `cfut_` token (cluster secret `cert-manager/cloudflare-api-token` holds one) |
| Existing tunnels | karakeep, bookorbit, jellyfin, navidrome, homarr, mealie, linkding, audiobooks, grafana-monitoring, deeptutor, kitchenowl-test (healthy), + 5 inactive/down |
| Existing pattern | karakeep: Traefik Ingress w/ letsencrypt **and** in-cluster `cloudflared` Deployment (2 replicas) → CF Tunnel → public hostname |
| Flux | `~/homelab` GitOps repo, Flux v2 `HelmRelease` + `HelmChart` in `flux-system`, `apps/staging/<app>/` layout, SOPS+age for secrets |
| Chart | `immich` **0.12.0**, appVersion **v2.6.3** (images `ghcr.io/immich-app/immich-server:v2.6.3` and `immich-machine-learning:v2.6.3` both confirmed pullable, HTTP 200) |
| Chart gotchas | `postgresql` and `redis` subcharts were **removed in 0.10.0** → Postgres and Valkey must be provided separately; `immich.persistence.library.existingClaim` is **required** (string) → PVC must pre-exist; `valkey.enabled=false` by default |

---

## 2. Target architecture

```
phone / browser
      │  https://immich.silasgroskreutz.com
      ▼
Cloudflare edge  ──(CNAME → <tunnel>.cfargotunnel.com, proxied)
      ▼
Cloudflare Tunnel  ──(cloudflared Deployment, 2 replicas, in-cluster)
      ▼
Traefik ingress (optional, LAN-only host)  ──►  immich server svc :2283
                                                ├── immich microservices (same pod)
                                                ├── machine-learning svc :3003
                                                ├── postgres (immich-postgres) :5432
                                                └── valkey (chart subchart) :6379
```

Namespace: `immich`. Repo path: `~/homelab/apps/staging/immich/`.

### Storage decisions (the important part)

- **Postgres data → local PVC** (`local-path`, 10Gi). Never on CIFS. Postgres on SMB will corrupt/lock up.
- **Uploads/library (`IMMICH_MEDIA_LOCATION=/data`) → local PVC** (`local-path`, 60Gi). Immich writes thumbnails, encoded video and DB-backed file paths; SMB has no hardlink/rename semantics and the server runs as uid 1000 — CIFS-mounted storage causes flaky imports and permission errors.
- **Existing photo collection → NAS as an *external library*, read-only**, mounted into the server pod via `hostPath` → `/mnt/nas-roms` (already CIFS-mounted on the node with `uid=1000 forceuid`, which matches the immich container's uid 1000). Read-only mount + external library = correct supported pattern; it is scanned, never written by Immich.
  - Caveat: CIFS external libraries are slower to scan; the "external library" feature is officially read-oriented, which is what we want.
- ML model cache → local PVC (5Gi) so restarts don't re-download models.
- Rationale: 94.5G free on `/` cannot hold a full library *and* Postgres; NAS holds the library of record, local disk holds the mutable working set.

### Exposure decisions

- **Public**: Cloudflare Tunnel (same pattern as karakeep/bookorbit). No public port, no origin IP leak, Cloudflare handles TLS at the edge.
- **LAN**: Traefik Ingress + `letsencrypt-prod` ClusterIssuer on `immich.silasgroskreutz.com` — used by the tunnel as the upstream target *and* available on the LAN.
  - Simplification vs karakeep: the tunnel can point **directly at the Traefik service** (`http://immich.immich.svc.cluster.local` is awkward) — better: tunnel ingress → `http://traefik.traefik.svc.cluster.local` would need a Host header rule. Cleanest is to point the tunnel straight at the `immich` service on port 2283 and let Cloudflare terminate TLS; the Traefik Ingress then serves LAN access only. Both paths coexist (two hostnames is unnecessary; we keep ONE hostname and route: CF edge → tunnel → immich svc directly, plus a separate LAN-only hostname `immich.lan.silasgroskreutz.com` via Traefik+letsencrypt).
  - Decision: public hostname `immich.silasgroskreutz.com` (tunnel, edge TLS). LAN hostname `immich.silasgroskreutz.com` via Traefik too is impossible on the same name — so LAN-only ingress on `immich.lan.silasgroskreutz.com` (DNS-only A → 192.168.0.101) and the public name via tunnel only. Both terminate at the same immich service.

---

## 3. Resource budget (the binding constraint)

Free RAM ≈ 7.9 GiB. Planned steady state:

| Pod | request | limit |
|---|---|---|
| immich-server (+microservices) | 500m / 1Gi | 2 cpu / 3Gi |
| machine-learning (CPU) | 250m / 1Gi | 2 cpu / 3Gi |
| postgres | 250m / 512Mi | 1 cpu / 1.5Gi |
| valkey | 100m / 256Mi | 500m / 512Mi |
| **total** | **1.1 cpu / 2.75Gi** | **5.5 cpu / 8Gi** |

- ML stays on **CPU** with `MACHINE_LEARNING_WORKERS=1` (4 cores shared with the rest of the node).
- iGPU: `/dev/dri` is present, but there is **no released `v2.6.3-openvino` image tag** (only `main-openvino`/PR builds). Shipping a PR-tagged image to prod is a bad trade. Plan: CPU ML now; revisit OpenVINO later as a dedicated change (verify a stable `-openvino` tag exists, then flip `device` + mount `/dev/dri` + `LD_LIBRARY_PATH=/usr/lib/x86_64-linux-gnu/intel-opencl-icd`).
- Postgres storage type `SSD` (local NVMe/SSD-backed LVM) → `DB_STORAGE_TYPE=SSD`.

---

## 4. Files to create

```
~/homelab/apps/staging/immich/
  namespace.yaml          # Namespace immich
  helmrelease.yaml        # HelmRelease immich (chart immich 0.12.0) + postgresql + valkey subchart values
  pvc.yaml                # PVC immich-data (60Gi), immich-ml-cache (5Gi), immich-postgres (10Gi)
  postgres.yaml           # separate HelmRelease/HelmChart for postgres w/ vectorchord image
  cloudflare.yaml         # cloudflared Deployment + ConfigMap (immich tunnel)
  tunnel-secret.yaml      # SOPS-encrypted credentials.json for the immich tunnel
  secrets.yaml            # SOPS-encrypted DB password + admin password
  kustomization.yaml
```

Flux `HelmChart` source for the immich chart (`https://immich-app.github.io/immich-charts`) plus a `postgresql` chart source must be added to `flux-system` (bitnami repo is large → prefer `oci://registry-1.docker.io/bitnamicharts/postgresql`).

---

## 5. Chart values (exact)

```yaml
# helmrelease.yaml values
immich:
  persistence:
    library:
      existingClaim: immich-data          # REQUIRED by chart checks.yaml
  configurationKind: ConfigMap
  configuration:
    immich-config.yaml:
      server:
        storageTemplate:
          enabled: true
          template: "{{y}}/{{y}}/{{MM}}/{{filename}}{{#if albumName}}, {{albumName}}{{/if}}"
  environment:                             # chart maps this into the server env
    DB_HOSTNAME: immich-postgres
    DB_PORT: 5432
    DB_USERNAME: immich
    DB_PASSWORD_NAME: immich-postgres-password
    DB_DATABASE_NAME: immich
    DB_VECTOR_EXTENSION: vectorchord
    REDIS_HOSTNAME: immich-valkey
    IMMICH_MEDIA_LOCATION: /data
  server:
    controllers:
      main:
        containers:
          main:
            env:
              - name: DB_PASSWORD
                valueFrom: { secretKeyRef: { name: immich-postgres-password, key: password } }
            resources: { requests: { cpu: 500m, memory: 1Gi }, limits: { cpu: "2", memory: 3Gi } }
          microservices:
            resources: { requests: { cpu: 250m, memory: 512Mi }, limits: { cpu: "1", memory: 1Gi } }
  machine-learning:
    controllers:
      main:
        containers:
          main:
            env:
              - name: MACHINE_LEARNING_WORKERS
                value: "1"
              - name: MACHINE_LEARNING_CACHE_FOLDER
                value: /cache
            resources: { requests: { cpu: 250m, memory: 1Gi }, limits: { cpu: "2", memory: 3Gi } }
        persistence:
          cache:
            enabled: true
            existingClaim: immich-ml-cache
```

Postgres (separate HelmRelease, immich's own image so the vector extensions exist):

```yaml
image: { repository: ghcr.io/immich-app/postgres, tag: "17-vectorchord0.3.0-pgvector0.8.0-pgvectors0.3.0" }
auth: { username: immich, database: immich, existingSecret: immich-postgres-password }
primary.persistence.size: 10Gi
```

> Immich requires the `vectors`/`vectorchord` extension to be creatable in the DB. The `immich-app/postgres` image ships `vector`, `vectors` and `vchord`. After first boot, verify with
> `kubectl exec -n immich immich-postgres-0 -- psql -U immich -d immich -c '\dx'`.

Valkey: the chart still carries a `valkey` subchart → set `valkey.enabled: true` (do **not** pass a `redis:` key — checks.yaml hard-fails if `redis` is present). Then `REDIS_HOSTNAME=immich-valkey` (release name prefix is automatic in the chart; confirm the rendered Service name before relying on it).

---

## 6. Execution order (each step ends in a verification)

1. **Namespace + PVCs**
   `kubectl apply -f namespace.yaml pvc.yaml` → verify `kubectl get pvc -n immich` all `Bound` (local-path is WaitForFirstConsumer → they stay Pending until a pod uses them; create the pods next, then re-check).
2. **Postgres** → apply the postgresql HelmRelease; verify `kubectl get pods -n immich` postgres `Running`, `pg_isready` OK, `\dx` shows `vector`, `vectors`, `vchord`.
3. **Immich chart** → apply HelmRelease with Valkey enabled; Flux reconciles.
   Verify: `kubectl rollout status deploy/immich-server -n immich --timeout=5m`, `kubectl get pods -n immich`, server logs show `Server listening on http://immich-server:2283`.
4. **Ingress (LAN)** → Traefik Ingress on `immich.lan.silasgroskreutz.com` with `cert-manager.io/cluster-issuer: letsencrypt-prod`.
   Verify: `curl -I https://immich.lan.silasgroskreutz.com/api/server-info/ping` from the LAN → `200`.
5. **Cloudflare Tunnel**
   - Create the tunnel with the `cfat_` token (Account > Tunnel Edit):
     `POST /accounts/09fa860f2f4eeec41d96fb7adf308002/cfdb/tunnel` → save `credentials.json`.
   - `sops -e` it into `tunnel-secret.yaml` (same age key as karakeep).
   - Apply `cloudflare.yaml` (Deployment `cloudflared` ×2 + ConfigMap with
     `ingress: - hostname: immich.silasgroskreutz.com / service: http://immich:2283`).
   - **DNS**: create the CNAME `immich.silasgroskreutz.com → <tunnel-id>.cfargotunnel.com`, proxied. The locally-stored token is `cfat_` (tunnel CRUD, no DNS scope) → use the `cfut_` token from the cluster secret `cert-manager/cloudflare-api-token` for the DNS write, or create the record in the CF dashboard.
   - Verify: `curl -s https://immich.silasgroskreutz.com/api/server-info/ping` from the Mac → `{"res":"pong"}`; tunnel status `healthy` in the API.
6. **First admin account** → open the public URL, create the admin user (registration stays open only until the first account is created; Immich has no built-in "disable signup" — mitigate with CF Access or by closing the admin email domain *if* configured, otherwise rely on a strong admin password + 2FA).

> Correction to an earlier assumption: `letsencrypt-prod` on the *public* name would conflict with Cloudflare edge TLS. The public name is TLS-terminated by Cloudflare; cert-manager is only used for the LAN hostname.

---

## 7. Post-deploy hardening / operations

- **Backups**: Immich auto-dumps the DB to `UPLOAD_LOCATION/backups` (local PVC only → volatile). Add a nightly `pg_dump` + `restic`/`rsync` of `/data` to the NAS via a Kubernetes CronJob, and copy the DB dump to the NAS as well. 3-2-1 is out of scope but off-node copy is not.
- **Redis**: `valkey` is required by the server; chart's default persistence is `emptyDir` → set a real PVC (1Gi) or accept data loss on restart (Valkey is a cache/queue, acceptable but noisy).
- **Logging**: keep `IMMICH_LOG_LEVEL=log` (default); don't raise to debug in prod.
- **Version pinning**: pin chart 0.12.0 + appVersion v2.6.3; Immich requires server and ML images on the **exact same** version — add a Flux/CI check that `immich-server` and `immich-machine-learning` tags match.
- **Monitoring**: Prometheus is already in the cluster; scrape `/api/server-info/ping` or the metrics endpoint later.

---

## 8. Risks & rollbacks

| Risk | Mitigation |
|---|---|
| RAM pressure (7.9 GiB free, Immich wants ~8 GiB) | limits as budgeted; ML workers = 1; if OOM → move ML to CPU-only with 2 GiB limit or temporarily disable ML |
| CPU-only ML is slow (4 cores shared) | accepted; facial search / thumbnails will lag at first import — do the initial import overnight |
| CIFS external library scan failures | read-only mount; verify with the Immich UI "External Libraries → Scan" and check server logs; fallback is importing from a local copy |
| No NFS on NAS → no NFS-backed PVCs | all PVCs are local-path on prodesk1; single-node = no live failover, accepted for a photo library |
| CF token lacks DNS scope | use `cert-manager/cloudflare-api-token` (cluster) or dashboard |
| Cert-manager vs CF edge TLS conflict on same hostname | public name = CF tunnel only; LAN name = Traefik + letsencrypt |
| Immich is single-tenant | anyone with an account can upload; protect with CF Access (Zero Trust) if needed — not enabled by default |
| **Rollback** | `kubectl -n immich delete -f` the app manifests; the PVCs and the DB remain (data preserved). Nothing touches the NAS except read-only scans. |

---

## 9. Open items for Silas

1. **Public hostname**: `immich.silasgroskreutz.com` — OK?
2. **Initial library**: point the external library at `//192.168.0.2/public/...` — which share? (`nas-roms` is the ROMs share; photos may live elsewhere — need the real path.)
3. **ML on iGPU**: want me to chase a stable `-openvino` image later? (CPU works, just slower.)
4. **Auth**: plain public signup, or Cloudflare Access in front of it?
