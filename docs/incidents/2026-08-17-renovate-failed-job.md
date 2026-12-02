# Renovate failed Job retained for months (KubeJobFailed never cleared)

**Date discovered:** 2026-12-02
**Symptom:** `KubeJobFailed` alert firing continuously since 2026-11-26 12:38 UTC.
**Failing object:** `Job/renovate-29783040` in namespace `renovate`.

## What happened

The `renovate` CronJob ran at 2026-08-17 16:00 UTC and failed. The Job exhausted its
backoff limit (6 retries → 7 failed pods) and was never cleaned up.

Because the CronJob had **no `ttlSecondsAfterFinished`**, the finished-and-failed Job object
stayed in the cluster indefinitely. The CronJob controller's own history limits do not save
you here: `failedJobsHistoryLimit` (default 1) only caps how many *recent* failed Jobs are
retained — it does not expire a Job by age, and a single failure therefore lingers forever
as the "most recent" one.

kube-state-metrics keeps reporting `kube_job_failed{job_name="renovate-29783040"} = 1` for as
long as the Job object exists, so the `KubeJobFailed` rule
(`kube_job_failed > 0`, `for: 900s`) stayed true and the alert never resolved.

Note the upstream runbook annotation for this alert: *"Removing failed job after investigation
should clear this alert."* The alert behaved exactly as designed — the bug was the unbounded
retention of a dead Job, not the rule.

## Evidence (captured 2026-12-02)

- `2026-08-17-renovate-failed-job.yaml` — full Job object as it existed.
- `2026-08-17-renovate-failed-job-describe.txt` — `kubectl describe` output.

From the describe output:

```
Name:             renovate-29783040
Start Time:       Mon, 17 Aug 2026 11:00:00 -0500
Pods Statuses:    0 Active (0 Ready) / 0 Succeeded / 7 Failed
Backoff Limit:    6
Events:                       <none>
```

**The underlying failure cause is unrecoverable.** The Job's 7 pods were themselves garbage
collected long ago, so no container logs, no pod events, and no terminated-container logs
survive. `kubectl logs` against the Job returns *"No resources found"*. We can state with
certainty *that* it failed and *how long* it was stuck; we cannot state *why* it failed.
Reconstructing that would require the cluster's event retention or external log shipping,
neither of which covers 2026-08-17.

The 3 most recent successful runs took 1.2–2.2 minutes, so renovate is healthy now and the
failure was most likely transient (image pull, network, or a transient upstream error) rather
than a persistent misconfiguration.

## Fix

Applied to `infrastructure/controllers/base/renovate/cronjob.yaml`:

```yaml
jobTemplate:
  spec:
    ttlSecondsAfterFinished: 3600
    activeDeadlineSeconds: 1800
```

- **`ttlSecondsAfterFinished: 3600`** — finished Jobs (failed ones included) are now
  garbage-collected 1 hour after completion. This is the actual fix. A future failed run
  still surfaces in the alert, but it self-clears within the hour instead of poisoning
  monitoring forever. This also matches the convention already used by every other CronJob
  in this repo (`apps/base/backup/cronjob-*.yaml` all use `ttlSecondsAfterFinished: 3600`).

- **`activeDeadlineSeconds: 1800`** — hard cap on total Job runtime. `concurrencyPolicy: Forbid`
  means a hung pod would otherwise wedge the CronJob and silently skip every subsequent hourly
  run. 30 minutes is ~15x the observed normal runtime (1.2–2.2 min).

The stale `Job/renovate-29783040` was then deleted, which clears the metric and the alert.

## Prevention notes

1. **Never rely on `failedJobsHistoryLimit` alone** to expire failed Jobs. Always set
   `ttlSecondsAfterFinished` on a CronJob.
2. `image: renovate/renovate:latest` with `imagePullPolicy: Always` — a floating tag means
   every run can pull different code. Worth pinning to a digest, but that is a separate
   change and was deliberately not bundled here.
3. This cluster has no log shipping for job pods, so **failed Job diagnosis is limited to
   whatever the Job object itself preserves** once pods are GC'd. Capturing pod logs before
   deleting a failed Job is the only way to preserve the cause.
