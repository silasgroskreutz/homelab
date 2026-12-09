# BookOrbit Text-to-Speech: Kokoro on Virgil

BookOrbit narrates ebooks using **Kokoro-FastAPI running on the Mac mini**
(Virgil, 192.168.0.105), reached over the LAN.

## Why it runs on the Mac

Kokoro needs Apple MPS acceleration, which only works on native macOS.
Docker Desktop cannot pass Metal into a Linux container, so a containerised
Kokoro falls back to CPU and narration starts slowly. The Mac is the only
place MPS is available.

## The pieces

| Piece | Where | Notes |
|---|---|---|
| Kokoro server | `~/Applications/kokoro/fastapi-native` | MPS device, port 8880, binds `0.0.0.0` |
| Service supervisor | `~/Library/LaunchAgents/ai.hermes.kokoro-tts.plist` | `KeepAlive` - restarts on crash and on reboot |
| Server script | `~/.hermes/scripts/kokoro_server.sh` | Sets the MPS env vars, execs uvicorn |
| In-cluster name | `charts/bookorbit/templates/kokoro-tts.yaml` | Service + EndpointSlice, no selector |
| Provider row | BookOrbit DB, `tts_providers` | id=1, baseUrl below |

## The base URL

```
http://kokoro.bookorbit.svc.cluster.local:8880/v1
```

**Not** `192.168.0.105:8880` directly, and **not** `host.docker.internal`
(that is Docker Desktop only - BookOrbit runs in k3s).

The Mac's address is a DHCP lease. Pointing the provider at the raw IP
would put a lease in the database: when the lease moves, narration breaks
with no error at the pod. The chart publishes the Mac behind a stable
in-cluster name instead, so a lease change is a one-line Git edit in
`charts/bookorbit/values.yaml` (`tts.kokoro.host`) and the Flux reconcile
rolls it. The provider row never has to change.

## Changing the Mac's address

Edit `charts/bookorbit/values.yaml`:

```yaml
tts:
  kokoro:
    host: 192.168.0.105
    port: 8880
```

Bump `charts/bookorbit/Chart.yaml` `version:` (Flux uses
`reconcileStrategy: ChartVersion`, so a version bump is what triggers the
upgrade) and push.

## The Mac must be listening on the LAN

```bash
curl -fsS http://127.0.0.1:8880/health          # {"status":"healthy"}
lsof -nP -iTCP:8880 -sTCP:LISTEN                 # must show *:8880, not 127.0.0.1:8880
```

## Memory

The pod's limit was raised from 2Gi to 4Gi (heap 1536 -> 2560 MB) because
the TTS synthesis service keeps two caches - plain audio and captioned
audio - 500 entries each, capped at 2 MB per entry. Those Buffers are
charged to the cgroup but live outside the V8 heap, so the old numbers left
roughly 500 MB of headroom for up to ~1.95 GB of cached audio.

Measured: pod memory sits at ~180 Mi idle and ~190 Mi after narrating a
full chapter.

## Verifying end to end

```bash
# 1. the Mac is up
curl -fsS http://127.0.0.1:8880/health

# 2. the pod can reach it through the in-cluster name
kubectl exec -n bookorbit deploy/bookorbit -- sh -c \
  'wget -q -O /dev/null --post-data="{\"model\":\"kokoro\",\"voice\":\"af_heart\",\"input\":\"hi\",\"response_format\":\"mp3\"}" \
   --header="Content-Type: application/json" \
   http://kokoro.bookorbit.svc.cluster.local:8880/v1/audio/speech && echo OK'

# 3. BookOrbit itself can synthesise (needs a login token)
kubectl -n bookorbit port-forward deploy/bookorbit 3000:3000
```

The `tts/synthesize/captioned` route (word-by-word highlighting) requires
an App Attest header, so it can only be exercised from a real browser
session - not from curl.
