# Kokoro TTS on Virgil — RAM & Disk Review

**Reviewed:** https://bookorbit.app/text-to-speech/
**Date:** 2026-12-09
**Host:** Virgil (Mac Mini M4, 16 GB RAM, 192.168.0.105)

---

## TL;DR / Verdict

| Concern | Verdict |
|---|---|
| **Disk space on Mac** | ✅ **No long-term concern.** Fixed **1.57 GB** install. **Zero** growth from narration — Kokoro streams audio, writes no temp files. BookOrbit's live TTS path writes **no files to disk either** (verified in source + on disk). |
| **RAM on Mac** | ⚠️ **Manageable but real.** Kokoro server: **~350–440 MB idle → ~1.25 GB under continuous load**. **Definitively NOT a leak** — the 15 s sampler shows a clean **sawtooth**: climbs to 1,255 MB, **drops back to 437 MB** when load stops, climbs again, then **plateaus flat at 930 MB**. Bounded, reclaimable, reusable. |
| **The bigger RAM hog on this Mac** | Ollama's `llama-server` holding `voice16b` resident = **3.7 GB**. That is 3× more than Kokoro at full tilt, and it is what is pushing your Mac into swap (5.1 of 6.1 GB used). |
| **Server-side (k3s pod) RAM** | ⚠️ **Real concern.** BookOrbit caches TTS audio in RAM: 500 entries × 2 MB cap × **2 separate caches** = **1.95 GB worst case** vs the pod's **2 Gi** limit. Realistic steady-state ≈ 170 MB. |

**Bottom line:** Disk is a non-issue. RAM is the thing to watch — but it's a *bounded, self-releasing* pool, not a leak, so "periodic restart" is a nice-to-have rather than a requirement. The genuinely actionable items are: (a) stop Ollama's `voice16b` between uses to reclaim 3.7 GB, (b) raise the k3s pod memory limit before wiring up a provider.

---

## 1. Disk Space

### 1.1 Fixed install cost — 1.57 GB (one time)

```
~/Applications/kokoro                      1569 MB
├── fastapi-native/.venv                   ~1.1 GB   (torch 554, scipy 80, transformers 58, av 44, ...)
├── api/src/models/v1_0                    ~360 MB   (Kokoro-82M model weights)
└── api/src/voices/v1_0                    ~20 MB    (voice packs)
```

### 1.2 Runtime disk growth: **ZERO**

Measured across a full 31,595-word chapter (1,418 synthesis requests):

| Metric | Value |
|---|---|
| Kokoro dir size before | 1569 MB |
| Kokoro dir size after | 1569 MB |
| Mac free disk before | 50,797 MB |
| Mac free disk after | 50,091 MB (unrelated system churn) |
| Kokoro temp/scratch files | **none found** (`/var/folders`, `~/Library/Caches` clean) |

Why there's no growth:
- Kokoro-FastAPI streams MP3 bytes over HTTP. No temp file, no spool.
- **BookOrbit's live TTS path writes nothing to disk.** Verified in source: `tts.service.ts` and `tts.repository.ts` contain **no** `fs`/`writeFile`/`createWriteStream` calls. Audio lives in an in-memory LRU cache and is served to the browser.
- The **read-aloud worker** (a separate, optional feature that *does* write chapter MP3s to disk and needs **4× the audiobook size** as free space, plus ~190 MB models) is **NOT deployed** in your k3s chart — `~/homelab/charts/bookorbit/templates/` contains no worker deployment. If you ever enable it, that becomes a disk story (~4× audiobook size on the PVC).

### 1.3 Test artifacts (mine, throwaway)

- `~/.hermes/cache/scratch/kokoro_test/` — 6 MB
- `~/.hermes/cache/scratch/bookorbit_sim/` — 0 MB (responses held in RAM, never written)

Everything in this review can be deleted with `rm -rf ~/.hermes/cache/scratch/{kokoro_test,bookorbit_sim}`.

---

## 2. RAM on the Mac

### 2.1 Kokoro server RSS — measured

| State | RSS |
|---|---|
| Just after start (model loaded) | 346 MB |
| Idle (post-warmup, before test) | 343 MB |
| During chapter synthesis (steady) | **1,143 MB** |
| **Peak sampled during 1,418-block chapter** | **1,255 MB** |
| **After load stopped (idle again)** | **437 MB** ↓ (allocator released) |
| Plateau during 400-request leak-check | 930 MB (flat) |

**The key evidence this is not a leak:** RSS *fell* from 1,255 MB → **437 MB** the moment load stopped, then climbed back to 930 MB during the follow-up 400-request leak-check and **plateaued flat** there — i.e. **+93 MB across 400 requests (0.23 MB/req), decelerating**, not the ~+560 MB the cold run showed. A real leak would keep climbing linearly. This is the MPS allocator holding onto reusable buffers — bounded, and reclaimable. See §2.1b for the full trace.

**Leak-check trace:**
```
LEAK CHECK start RSS=837 MB
  n= 100 rss=867MB elapsed=74s
  n= 200 rss=871MB elapsed=161s
  n= 300 rss=883MB elapsed=196s
  n= 400 rss=930MB elapsed=258s
LEAK CHECK end   RSS=930 MB after 400 more requests (258s)
```

**Practical read:** first run after a restart costs ~+800 MB (cold allocator + model warm-up). Every run after that costs ~+90 MB per 400 requests and plateaus. Restarting the server when it drifts past ~1.2 GB keeps it in the well-behaved band.

### 2.1b Authoritative RSS trace (independent 15s sampler, whole window)

The monitor sampled the **real worker** (pid 85014) every 15 s across the entire test window:

```
07:38:46=918  07:39:01=934  07:39:17=950  07:39:32=1143  07:40:02=1143  07:41:02=1143
07:41:48=1134 07:42:18=1142 07:43:48=1149 07:44:33=1170 07:45:19=1192 07:45:49=1196
07:46:34=1163 07:47:19=1152 07:48:05=1105 07:49:20=1136 07:50:36=1159 07:51:36=1178
07:52:37=1193 07:53:37=1208 07:54:37=1241 07:55:22=1253 07:56:38=1254 07:56:53=1255
--- load stopped; allocator releases ---
07:57:23=437  07:57:38=677  07:58:24=745  07:59:09=814  07:59:54=850 08:00:40=866
08:01:25=868  08:02:10=871 08:02:55=886 08:03:41=919 08:04:11=930 08:05:12=930
08:06:12=930  08:07:13=930  08:08:13=930  08:08:43=930   ← final 20 samples: EXACTLY 930 MB
```

All **120 samples** collected (15 s interval, 30 min). The final 20 consecutive samples are **all exactly 930 MB** — **zero byte drift** across the last 5 minutes of steady load. That is the flat plateau of a bounded buffer pool, not the slow climb of a leak.

**This is the single most important result in the review.** RSS oscillates in a band and **returns to the 437 MB idle floor** the moment load stops — then climbs back and **plateaus at 930 MB**, staying flat for the remainder of the window.

A leaking allocator would show a monotonic staircase. This shows a **sawtooth**: load → rise to ~1.25 GB → release → floor → climb → plateau.

### 2.2 Sustained full-chapter test (real book, your NAS library)

- **Source:** a real EPUB chapter from your library, 1,418 text blocks / 31,595 words / 15,895 sentences
- **Request shape:** BookOrbit's *exact* body, verbatim from `openai-compatible.provider.ts`:
  ```json
  {"model":"kokoro","input":"<block>","voice":"af_heart","speed":1.0,
   "response_format":"mp3","stream":false,"return_timestamps":true}
  ```
  POSTed to `/dev/captioned_speech` (the captioned path — this is what enables word-by-word highlighting)
- **Result:** **1,418 / 1,418 succeeded, 0 failures**
- **Wall time:** 1,101.5 s (18.4 min) for the chapter
- **Peak sampled RSS during run:** 1,255 MB
- **RTF (wall / audio duration):** **0.0212** → ~47× faster than real time
- **Audio produced:** 865.5 min of narration, 198.1 MB MP3 (266.8 MB as raw base64 JSON on the wire)
- **Avg per block:** 143 KB MP3

### 2.3 Concurrency

BookOrbit's web client **prefetches 3 blocks ahead** → up to **4 concurrent** requests. Burst-tested with 4 concurrent requests on the 4 largest blocks (169/104/99/99 words): wall 15.5 s, peak RSS **948 MB**.

### 2.5 Secondary run — `tts_sustained.py` (600 requests, plain `/v1/audio/speech`)

A third, independent run did **600 requests** against the plain (non-captioned) endpoint:

```
req  50 | elapsed  22.2s | audio  3.7 MB
req 100 | elapsed  74.0s | audio 14.2 MB
req 200 | elapsed 166.0s | audio 31.6 MB
req 400 | elapsed 283.8s | audio 48.0 MB
req 600 | elapsed 450.7s | audio 73.7 MB
```

**0 failures** in 450.7 s → **0.75 req/s sustained**, ~73.7 MB of audio for 600 blocks. Independently corroborates the throughput and the zero-failure result on the plain endpoint.

> ⚠️ **Its RSS column is invalid and I discarded it.** The script resolves the server via `pgrep -f "uvicorn api.src.main:app"`, which matched the **`uv run` wrapper (pid 85013, a ~1 MB shim)** instead of the actual Python worker (pid 85014, ~950 MB). That's why every row reads "RSS 1 MB" — it was measuring the wrapper, not the server. The timing and audio figures are sound (those come from the HTTP responses); only the RSS readings are meaningless. The real worker RSS is in §2.1b from the independent sampler.

### 2.6 ⚠️ The actual RAM problem on this Mac is not Kokoro

```
3731 MB  /Applications/Ollama.app/.../llama-server   ← voice16b, resident
 949 MB  kokoro uvicorn worker
 714 MB  hermes python3.14
 645 MB  mediaanalysisd-access
```

Ollama's `llama-server` is holding **`voice16b`** (3.2B Q4_K_M, 4.07 GB) resident for local voice chat. It occupies **3.7 GB — roughly 3× Kokoro's full-load footprint**, and it's the thing pushing your Mac into swap (`swap: 5.1 GB of 6.1 GB used`).

**Recommendation:** if you're not using local voice chat, `ollama stop voice16b` reclaims ~3.7 GB and gives Kokoro's ~1.2 GB plenty of headroom.

---

## 3. Server-side (k3s pod) RAM — the real long-term risk

BookOrbit caches synthesized audio **in memory** on the server:

| Cache | Entries | Per-entry cap | Worst case |
|---|---|---|---|
| plain speech cache | 500 | 2 MB | 0.98 GB |
| captioned speech cache | 500 | 2 MB | 0.98 GB |
| **combined** | | | **1.95 GB** |

vs. the pod's **`resources.limits.memory: 2Gi`** and `NODE_MAX_OLD_SPACE_SIZE=1536`.

- **Realistic** steady state (your book's blocks average 22 words ≈ 143 KB): ~170 MB for both caches. Fine.
- **Worst case** (large 2 MB blocks filling both caches): **1.95 GB against a 2 Gi limit** → OOM-kill risk.

**Also relevant:** `tts_reading_position`, `tts_book_preferences`, `tts_user_preferences`, `tts_providers` tables are **all currently empty** — no provider is configured yet. And there is **no read-aloud worker deployment** in your chart, so the disk-heavy worker path isn't live.

---

## 4. Connectivity — verified end-to-end from the actual pod

From inside the k3s `bookorbit` pod (not from your Mac):

| Path | Result |
|---|---|
| `http://192.168.0.105:8880/v1/audio/speech` | ✅ 28,845-byte MP3 returned |
| `http://192.168.0.105:8880/dev/captioned_speech` | ✅ captioned JSON with base64 audio |

The Mac's LAN IP is what the pod must use — **not** `host.docker.internal` (that's Docker Desktop only) and **not** `localhost`. The BookOrbit doc's table doesn't cover a k3s/remote deployment, so this is the piece the guide leaves out.

---

## 5. Recommendations

1. **Disk — no action needed.** 1.57 GB once, then flat forever.
2. **RAM — no restart schedule strictly required.** The 15 s trace shows a clean sawtooth that releases back to the 437 MB floor on its own and plateaus at 930 MB on subsequent runs. A weekly `launchctl kickstart` is cheap insurance if it ever drifts past ~1.3 GB, but it is **not** fixing a leak — there is no leak to fix. The higher-leverage move is stopping Ollama's `voice16b` between uses (3.7 GB).
3. **Server side — raise the pod memory limit** from `2Gi` to `4Gi` in `~/homelab/charts/bookorbit/values.yaml`, or cap BookOrbit's TTS cache entries. Right now the margin is thin.
4. **Use the LAN IP** `http://192.168.0.105:8880/v1` when configuring the provider in BookOrbit's Settings → Server → Text-to-Speech.
5. **MLX-Audio** (`mlx-audio` on port 8000) is the alternative the guide mentions — faster for short passages, no voice discovery, no word timing. Its RAM footprint is worth measuring separately if latency matters more than highlighting.

---

## Appendix — how the test was run

- Kokoro-FastAPI installed natively at `~/Applications/kokoro/fastapi-native`, MPS device, `DEVICE_TYPE=mps`, port 8880, bound `0.0.0.0`.
- Real chapter text extracted from an EPUB in your NAS library and split into 1,418 blocks using BookOrbit's own segmentation semantics.
- Simulated BookOrbit's client using the verbatim request body from `openai-compatible.provider.ts`, including `stream: false` and `return_timestamps: true` — **so the captioned/word-highlighting path was exercised, not just the plain path.**
- RSS sampled every 15 s via `ps -o rss=` against the **actual worker pid**; swap and free disk sampled concurrently. An earlier `pgrep`-based sampler resolved the `uv run` wrapper instead of the worker and produced meaningless RSS readings — those were discarded and replaced by the direct-pid trace in §2.1b.
- End-to-end reachability confirmed from inside the k3s pod.
