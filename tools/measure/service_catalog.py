#!/usr/bin/env python3
"""service_catalog.py — discover the deployed homelab estate and emit a human wiki
plus a machine-readable JSON inventory.

This is the executable half of the "document every service and container as it is
deployed" process. Run it after any deploy, and on a schedule, so the wiki and the
JSON never drift from reality.

Scope of discovery:
  * Kubernetes workloads, services, ingresses, ingressroutes, storage, TLS,
    Flux sources/kustomizations, Helm releases, backup and maintenance CronJobs.
  * Cloudflare tunnels: in-cluster connectors, tunnel UUIDs, remote
    hostname -> service rules, and live status from the Cloudflare API.
  * Host-level Docker containers (including the port each container actually
    listens on internally), systemd units, and published host ports.
  * Mac-level launchd services that front or support the cluster.
  * Public DNS classification and HTTP reachability for every public hostname.
  * Heuristic findings (broken port bindings, down tunnels, config drift,
    shared tunnel credentials, restart storms, orphaned pods, duplicate app
    copies, missing TLS secrets).

Usage:
    service_catalog.py --out-dir ~/.hermes/workspace/homelab-wiki
    service_catalog.py --out-dir DIR --json-only
    service_catalog.py --out-dir DIR --check     # drift report vs. existing JSON

Safety: read-only. Performs no writes to the cluster, no kubectl apply, and no
changes to any container or tunnel. Only the output files are written.

Secrets: no credential, token, private key, or tunnel secret value is ever read
into the output. Tunnel UUIDs and Cloudflare DNS record metadata are recorded
(they are identifiers, not credentials); the Cloudflare account and zone IDs are
never emitted.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import timezone

HOME = os.path.expanduser("~")
KUBE_HOST = os.environ.get("HOMELAB_KUBE_HOST", "silas@192.168.0.101")
CF_TOKEN_FILE = os.environ.get("CF_TOKEN_FILE", os.path.join(HOME, ".hermes/credentials/cloudflare.txt"))
CF_ACCOUNT_FILE = os.environ.get("CF_ACCOUNT_FILE", os.path.join(HOME, ".hermes/credentials/cloudflare.txt"))

# Namespaces that hold cluster platform components rather than user applications.
PLATFORM_NS = {
    "flux-system", "cert-manager", "kube-system", "kube-public", "kube-node-lease",
    "monitoring", "backup", "renovate", "homelab-infra",
}

# Never report a workload in these namespaces as part of the application estate.
IGNORE_NAMESPACES = {"kube-system", "kube-public", "kube-node-lease"}

# The tunnel connector is intentionally deployed once per application namespace.
# It is not a duplicated application, so it is excluded from duplicate-app checks.
CONNECTOR_NAME = "cloudflared"


# --------------------------------------------------------------------------
# shell helpers
# --------------------------------------------------------------------------

def run(cmd, timeout=25):
    """Run a command, return (ok, stdout, stderr)."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode == 0, p.stdout.strip(), p.stderr.strip()
    except subprocess.TimeoutExpired:
        return False, "", f"timeout after {timeout}s"
    except Exception as exc:  # noqa: BLE001
        return False, "", str(exc)


def sh(cmd, timeout=25):
    """Run through bash so pipes and redirects work."""
    return run(["bash", "-lc", cmd], timeout=timeout)


def kubectl_json(args, timeout=30):
    ok, out, _ = run(["kubectl"] + args + ["-o", "json"], timeout=timeout)
    if not ok or not out:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def preflight():
    """Fail loudly before writing anything if the cluster is unreachable.

    This generator REPLACES the previous inventory and deletes the pages of
    namespaces that have disappeared. If the cluster query fails, a naive run
    produces an empty catalog and wipes the entire wiki - a silent, total
    loss dressed up as "everything was removed". So the cluster must be
    reachable and must return a plausible number of workloads before a single
    file is written.

    Also note the PATH trap: cron runs with a minimal PATH that does not
    include /usr/local/bin, where kubectl lives on this machine. An empty
    result from a missing binary is indistinguishable from an empty cluster
    unless the binary is checked for by absolute path.
    """
    kubectl = shutil.which("kubectl") or "/usr/local/bin/kubectl"
    if not (os.path.isfile(kubectl) and os.access(kubectl, os.X_OK)):
        raise SystemExit(
            "FATAL: kubectl not found at %r and not on PATH.\n"
            "Refusing to write the catalog: an unreachable cluster looks "
            "identical to an empty one, and writing it would delete every "
            "page of the wiki." % kubectl
        )

    data = kubectl_json(["get", "deployments", "-A"], timeout=45)
    if data is None:
        raise SystemExit(
            "FATAL: 'kubectl get deployments -A' returned nothing.\n"
            "The cluster is unreachable or the kubeconfig is wrong. "
            "Refusing to write the catalog - an empty result would delete "
            "every page of the wiki."
        )

    count = len(data.get("items", []))
    if count < 5:
        raise SystemExit(
            "FATAL: cluster reports only %d deployment(s), which is implausible "
            "for this cluster.\nRefusing to write the catalog - this looks like "
            "a failed query, not a real inventory, and writing it would delete "
            "every page of the wiki." % count
        )
    return count


def ssh_prodesk(cmd, timeout=25):
    return sh(f"ssh -o BatchMode=yes -o ConnectTimeout=8 {shlex.quote(KUBE_HOST)} {shlex.quote(cmd)}",
              timeout=timeout)


def now_iso():
    return datetime.datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def age_days(timestamp):
    if not timestamp:
        return None
    try:
        t = datetime.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return max(0, (datetime.datetime.now(timezone.utc) - t).days)


# --------------------------------------------------------------------------
# Kubernetes discovery
# --------------------------------------------------------------------------

def probe_summary(container):
    out = []
    for kind in ("livenessProbe", "readinessProbe", "startupProbe"):
        p = container.get(kind)
        if not p:
            continue
        target = ""
        for key in ("httpGet", "tcpSocket", "exec"):
            if key in p:
                v = p[key]
                if key == "httpGet":
                    target = f"{v.get('scheme','HTTP')} {v.get('port')} {v.get('path','')}".strip()
                elif key == "tcpSocket":
                    target = f"tcp:{v.get('port')}"
                else:
                    target = "exec"
                break
        out.append({
            "kind": kind,
            "target": target,
            "initialDelaySeconds": p.get("initialDelaySeconds"),
            "periodSeconds": p.get("periodSeconds"),
            "failureThreshold": p.get("failureThreshold"),
            "timeoutSeconds": p.get("timeoutSeconds"),
        })
    return out


def collect_workloads():
    """Deployments and StatefulSets, normalized into one shape."""
    services = []

    for kind, resource in (("Deployment", "deployments"), ("StatefulSet", "statefulsets")):
        data = kubectl_json(["get", resource, "-A"])
        if not data:
            continue
        for item in data.get("items", []):
            meta = item["metadata"]
            ns = meta["namespace"]
            if ns in IGNORE_NAMESPACES:
                continue
            spec = item.get("spec", {})
            status = item.get("status", {})
            labels = meta.get("labels", {}) or {}

            containers = []
            for c in spec.get("template", {}).get("spec", {}).get("containers", []):
                resources = c.get("resources", {}) or {}
                containers.append({
                    "name": c.get("name"),
                    "image": c.get("image", ""),
                    "imagePullPolicy": c.get("imagePullPolicy"),
                    "ports": [{"containerPort": p.get("containerPort"), "name": p.get("name"),
                               "protocol": p.get("protocol")}
                              for p in c.get("ports", []) or []],
                    "env": [e.get("name") for e in c.get("env", []) or []],
                    "envFrom": [f.get("secretRef", {}).get("name") or f.get("configMapRef", {}).get("name")
                                for f in c.get("envFrom", []) or []],
                    "resources": {"requests": resources.get("requests", {}),
                                  "limits": resources.get("limits", {})},
                    "probes": probe_summary(c),
                })

            cstats = {}
            for cs in status.get("containerStatuses", []) or []:
                last = (cs.get("lastState", {}).get("terminated", {}) or {})
                cstats[cs.get("name")] = {
                    "ready": cs.get("ready"),
                    "restartCount": cs.get("restartCount", 0),
                    "image": cs.get("image"),
                    "startedAt": (cs.get("state", {}).get("running", {}) or {}).get("startedAt"),
                    "lastTermination": {
                        "finishedAt": last.get("finishedAt"),
                        "reason": last.get("reason"),
                        "exitCode": last.get("exitCode"),
                        "message": (last.get("message") or "")[:200] or None,
                    } if last else None,
                }

            pod_age = age_days(meta.get("creationTimestamp"))
            total_restarts = sum(v["restartCount"] for v in cstats.values())
            services.append({
                "id": f"{ns}/{meta['name']}",
                "name": meta["name"],
                "namespace": ns,
                "kind": kind,
                "platform": "kubernetes",
                "images": [c["image"] for c in containers],
                "replicas": {"desired": spec.get("replicas"),
                             "ready": status.get("readyReplicas", 0),
                             "updated": status.get("updatedReplicas"),
                             "available": status.get("availableReplicas")},
                "createdAt": meta.get("creationTimestamp"),
                "ageDays": pod_age,
                "totalRestarts": total_restarts,
                "restartsPerDay": round(total_restarts / pod_age, 2) if pod_age else None,
                "serviceAccountName": spec.get("template", {}).get("spec", {}).get("serviceAccountName"),
                "containers": containers,
                "containerStatus": cstats,
                "volumes": [v.get("name") for v in spec.get("template", {}).get("spec", {}).get("volumes", []) or []],
                "nodeSelector": spec.get("template", {}).get("spec", {}).get("nodeSelector"),
                "fluxManaged": bool(labels.get("kustomize.toolkit.fluxcd.io/name")
                                    or labels.get("helm.toolkit.fluxcd.io/name")),
                "gitopsLabels": {k: v for k, v in labels.items() if "fluxcd.io" in k},
            })
    return services


def collect_k8s_services():
    out = []
    data = kubectl_json(["get", "services", "-A"])
    if not data:
        return out
    for item in data.get("items", []):
        meta = item["metadata"]
        spec = item.get("spec", {})
        kind = ("Headless" if spec.get("clusterIP") == "None"
                else "ExternalName" if spec.get("type") == "ExternalName"
                else spec.get("type", "ClusterIP"))
        out.append({
            "id": f"{meta['namespace']}/{meta['name']}",
            "namespace": meta["namespace"],
            "name": meta["name"],
            "type": kind,
            "clusterIP": spec.get("clusterIP"),
            "selector": spec.get("selector"),
            "ports": [{"port": p.get("port"), "targetPort": p.get("targetPort"),
                       "protocol": p.get("protocol"), "name": p.get("name")}
                      for p in spec.get("ports", []) or []],
            "externalName": spec.get("externalName"),
        })
    return out


def collect_ingresses():
    out = []
    data = kubectl_json(["get", "ingress", "-A"])
    if not data:
        return out
    for item in data.get("items", []):
        meta = item["metadata"]
        spec = item.get("spec", {})
        ann = meta.get("annotations", {}) or {}
        out.append({
            "id": f"{meta['namespace']}/{meta['name']}",
            "namespace": meta["namespace"],
            "name": meta["name"],
            "class": ann.get("kubernetes.io/ingress.class"),
            "tls": [f"{t.get('secretName')} @ {','.join(t.get('hosts', []))}" for t in spec.get("tls", []) or []],
            "rules": [{
                "host": r.get("host"),
                "paths": [{
                    "path": p.get("path"),
                    "type": p.get("pathType"),
                    "backend": f"{p.get('backend', {}).get('service', {}).get('name')}:"
                               f"{p.get('backend', {}).get('service', {}).get('port', {}).get('number')}",
                } for p in r.get("http", {}).get("paths", []) or []],
            } for r in spec.get("rules", []) or []],
            "annotations": {k: v for k, v in ann.items() if "traefik" in k or "cert-manager" in k},
            "createdAt": meta.get("creationTimestamp"),
        })
    return out


def collect_ingressroutes():
    out = []
    data = kubectl_json(["get", "ingressroute.traefik.io", "-A"])
    if not data:
        return out
    for item in data.get("items", []):
        meta = item["metadata"]
        spec = item.get("spec", {})
        out.append({
            "id": f"{meta['namespace']}/{meta['name']}",
            "namespace": meta["namespace"],
            "name": meta["name"],
            "entryPoints": spec.get("entryPoints", []),
            "rules": [{"match": r.get("match"), "service": r.get("service"),
                       "middlewares": r.get("middlewares", [])} for r in spec.get("routes", []) or []],
            "createdAt": meta.get("creationTimestamp"),
        })
    return out


def collect_traefik_stores():
    out = []
    data = kubectl_json(["get", "tlsstore.traefik.io", "-A"])
    for item in (data or {}).get("items", []):
        meta = item["metadata"]
        out.append({
            "id": f"{meta['namespace']}/{meta['name']}",
            "namespace": meta["namespace"],
            "name": meta["name"],
            "defaultCertificate": (item.get("spec", {}) or {}).get("defaultCertificate"),
        })
    return out


def collect_pvcs():
    out = []
    data = kubectl_json(["get", "pvc", "-A"])
    if not data:
        return out
    for item in data.get("items", []):
        meta = item["metadata"]
        spec = item.get("spec", {})
        out.append({
            "id": f"{meta['namespace']}/{meta['name']}",
            "namespace": meta["namespace"],
            "name": meta["name"],
            "requestedGi": str(spec.get("resources", {}).get("requests", {}).get("storage", "")),
            "storageClass": spec.get("storageClassName"),
            "status": item.get("status", {}).get("phase"),
            "volumeName": spec.get("volumeName"),
            "localPath": (spec.get("volumeName") or "").startswith("pvc-"),
        })
    return out


def collect_certificates():
    out = []
    data = kubectl_json(["get", "certificates.cert-manager.io", "-A"])
    if not data:
        return out
    for item in data.get("items", []):
        meta = item["metadata"]
        spec = item.get("spec", {})
        out.append({
            "id": f"{meta['namespace']}/{meta['name']}",
            "namespace": meta["namespace"],
            "name": meta["name"],
            "secretName": spec.get("secretName"),
            "issuer": spec.get("issuerRef", {}).get("name"),
            "issuerKind": spec.get("issuerRef", {}).get("kind"),
            "dnsNames": spec.get("dnsNames", []),
            "status": item.get("status", {}).get("phase"),
            "notAfter": item.get("status", {}).get("notAfter"),
        })
    return out


def collect_flux():
    flux = {"kustomizations": [], "helmReleases": [], "sources": [], "helmCharts": []}

    data = kubectl_json(["get", "kustomizations.kustomize.toolkit.fluxcd.io", "-A"])
    for item in (data or {}).get("items", []):
        meta = item["metadata"]
        st = item.get("status", {})
        flux["kustomizations"].append({
            "id": f"{meta['namespace']}/{meta['name']}",
            "namespace": meta["namespace"],
            "name": meta["name"],
            "path": item.get("spec", {}).get("path"),
            "prune": item.get("spec", {}).get("prune"),
            "sourceRef": item.get("spec", {}).get("sourceRef", {}),
            "revision": st.get("lastAppliedRevision"),
            "ready": next((c.get("status") for c in st.get("conditions", []) if c.get("type") == "Ready"), None),
            "message": next((c.get("message") for c in st.get("conditions", []) if c.get("status") == "False"), None),
        })

    data = kubectl_json(["get", "helmreleases.helm.toolkit.fluxcd.io", "-A"])
    for item in (data or {}).get("items", []):
        meta = item["metadata"]
        st = item.get("status", {})
        spec = item.get("spec", {}).get("chart", {}).get("spec", {})
        flux["helmReleases"].append({
            "id": f"{meta['namespace']}/{meta['name']}",
            "namespace": meta["namespace"],
            "name": meta["name"],
            "chart": f"{spec.get('chart')}@{spec.get('version') or ''}",
            "storageNamespace": item.get("spec", {}).get("storageNamespace"),
            "revision": st.get("lastAppliedRevision"),
            "ready": next((c.get("status") for c in st.get("conditions", []) if c.get("type") == "Ready"), None),
        })

    for crd, key in (("gitrepositories.source.toolkit.fluxcd.io", "sources"),
                     ("helmrepositories.source.toolkit.fluxcd.io", "sources"),
                     ("helmcharts.helm.toolkit.fluxcd.io", "helmCharts")):
        data = kubectl_json(["get", crd, "-A"])
        for item in (data or {}).get("items", []):
            meta = item["metadata"]
            st = item.get("status", {})
            spec = item.get("spec", {})
            entry = {
                "id": f"{meta['namespace']}/{meta['name']}",
                "namespace": meta["namespace"],
                "name": meta["name"],
                "kind": crd.split(".")[0],
                "url": spec.get("url"),
                "interval": spec.get("interval"),
                "revision": st.get("lastAppliedRevision") or st.get("artifact", {}).get("revision"),
                "ready": next((c.get("status") for c in st.get("conditions", []) if c.get("type") == "Ready"), None),
            }
            if key == "helmCharts":
                entry.update({"chart": spec.get("chart"), "version": spec.get("version"),
                              "sourceRef": spec.get("sourceRef", {})})
            flux[key].append(entry)

    return flux


def collect_cronjobs():
    out = []
    data = kubectl_json(["get", "cronjobs", "-A"])
    if not data:
        return out
    for item in data.get("items", []):
        meta = item["metadata"]
        spec = item.get("spec", {})
        st = item.get("status", {})
        job = spec.get("jobTemplate", {}).get("spec", {})
        out.append({
            "id": f"{meta['namespace']}/{meta['name']}",
            "namespace": meta["namespace"],
            "name": meta["name"],
            "schedule": spec.get("schedule"),
            "timeZone": spec.get("timeZone"),
            "suspend": spec.get("suspend", False),
            "concurrencyPolicy": spec.get("concurrencyPolicy"),
            "successfulJobs": st.get("successfulJobs", 0),
            "failedJobs": st.get("failedJobs", 0),
            "lastScheduleTime": st.get("lastScheduleTime"),
            "lastSuccessfulTime": st.get("lastSuccessfulTime"),
            "image": next((c.get("image") for c in
                           job.get("template", {}).get("spec", {}).get("containers", []) or []), None),
            "backoffLimit": job.get("backoffLimit"),
        })
    return out


def collect_pods_health():
    """Restart storms and orphaned (ownerless) pods."""
    data = kubectl_json(["get", "pods", "-A"])
    restarts, orphans = [], []
    if not data:
        return restarts, orphans
    for item in data.get("items", []):
        meta = item["metadata"]
        phase = item.get("status", {}).get("phase")
        total = 0
        worst = None
        for cs in item.get("status", {}).get("containerStatuses", []) or []:
            rc = cs.get("restartCount", 0)
            total += rc
            if rc >= 10:
                last = (cs.get("lastState", {}).get("terminated", {}) or {})
                worst = {"container": cs.get("name"), "restarts": rc,
                         "reason": last.get("reason"), "exitCode": last.get("exitCode"),
                         "finishedAt": last.get("finishedAt")}
        pod_age = age_days(meta.get("creationTimestamp"))
        if worst:
            restarts.append({
                "pod": f"{meta['namespace']}/{meta['name']}",
                "namespace": meta["namespace"],
                "totalRestarts": total,
                "podAgeDays": pod_age,
                "restartsPerDay": round(total / pod_age, 2) if pod_age else None,
                "worst": worst,
                "phase": phase,
            })
        if not meta.get("ownerReferences") and phase in ("Succeeded", "Failed"):
            orphans.append({
                "pod": f"{meta['namespace']}/{meta['name']}",
                "namespace": meta["namespace"],
                "phase": phase,
                "createdAt": meta.get("creationTimestamp"),
                "ageDays": pod_age,
            })
    return restarts, orphans


def collect_missing_secrets():
    """Secrets referenced by ingresses / traefik stores that do not exist."""
    existing = set()
    data = kubectl_json(["get", "secrets", "-A"])
    for item in (data or {}).get("items", []):
        existing.add(f"{item['metadata']['namespace']}/{item['metadata']['name']}")

    missing = []
    for ing in collect_ingresses():
        for tls in ing["tls"]:
            secret = tls.split(" @ ")[0]
            key = f"{ing['namespace']}/{secret}"
            if key not in existing:
                missing.append({"namespace": ing["namespace"], "secret": secret,
                                "referencedBy": ing["id"]})
    for store in collect_traefik_stores():
        cert = (store.get("defaultCertificate") or "")
        if "/" in cert:
            ns, name = cert.split("/", 1)
            if f"{ns}/{name}" not in existing:
                missing.append({"namespace": ns, "secret": name,
                                "referencedBy": store["id"]})
    return missing


# --------------------------------------------------------------------------
# Cloudflare tunnels
# --------------------------------------------------------------------------

def cf_token():
    try:
        with open(CF_TOKEN_FILE) as fh:
            for line in fh:
                if "CLOUDFLARE_API_TOKEN" in line and "=" in line:
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        return None
    return None


def cf_account_id():
    """Account ID is required for the tunnel API but is never emitted."""
    for candidate in (CF_ACCOUNT_FILE,
                      os.path.join(HOME, ".hermes/credentials/cloudflare-account.txt")):
        try:
            with open(candidate) as fh:
                for line in fh:
                    if "ACCOUNT_ID" in line and "=" in line:
                        return line.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            continue
    return None


def cf_api(path, timeout=25):
    token, acct = cf_token(), cf_account_id()
    if not token or not acct:
        return None
    url = f"https://api.cloudflare.com/client/v4/accounts/{acct}{path}"
    ok, out, _ = run(["curl", "-s", "-H", f"Authorization: Bearer {token}", url], timeout=timeout)
    if not ok or not out:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def parse_cloudflared_config(text):
    """Extract hostname -> service rules from a cloudflared config.yaml.

    The stock cloudflared template ships a `hello.example.com -> hello_world`
    debugging rule. It is boilerplate in every generated config, so it is
    excluded from routing comparisons but reported separately.
    """
    rules = []
    host = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#") or not line:
            continue
        if line.startswith("- hostname:") or line.startswith("hostname:"):
            host = line.split(":", 1)[1].strip()
        elif line.startswith("service:") and host:
            service = line.split(":", 1)[1].strip()
            if host == "hello.example.com" or service == "hello_world":
                host = None
                continue
            rules.append({"hostname": host, "service": service})
            host = None
    return rules


def collect_tunnels():
    """In-cluster cloudflared connectors + their tunnel identity + live status."""
    connectors = []

    # The tunnel UUID lives inside the credentials.json blob mounted by each connector.
    creds_by_namespace = {}
    data = kubectl_json(["get", "secret", "-A"])
    for item in (data or {}).get("items", []):
        meta = item["metadata"]
        blob = (item.get("data", {}) or {}).get("credentials.json")
        if not blob:
            continue
        try:
            parsed = json.loads(base64.b64decode(blob).decode())
        except Exception:  # noqa: BLE001
            continue
        tid = parsed.get("TunnelID")
        if tid:
            creds_by_namespace[meta["namespace"]] = {
                "tunnelId": tid,
                "tunnelName": parsed.get("TunnelName") or parsed.get("Name"),
                "secretRef": f"{meta['namespace']}/{meta['name']}",
            }

    cm_data = kubectl_json(["get", "configmap", "-A"])
    for item in (cm_data or {}).get("items", []):
        meta = item["metadata"]
        name = meta["name"]
        if not name.startswith(CONNECTOR_NAME):
            continue
        data_map = item.get("data", {}) or {}
        text = data_map.get("config.yaml") or data_map.get("config.yml") or ""
        if not text:
            continue
        tunnel_name = None
        for line in text.splitlines():
            if line.strip().startswith("tunnel:"):
                tunnel_name = line.split(":", 1)[1].strip()
                break
        cred = creds_by_namespace.get(meta["namespace"], {})
        connectors.append({
            "namespace": meta["namespace"],
            "configMap": f"{meta['namespace']}/{name}",
            "tunnelName": tunnel_name or cred.get("tunnelName") or name,
            "tunnelId": cred.get("tunnelId"),
            "secretRef": cred.get("secretRef"),
            "rules": parse_cloudflared_config(text),
        })

    # Live status for every tunnel in the account, plus each one's remote config.
    listing = cf_api("/cfd_tunnel")
    status_by_id = {}
    if listing and listing.get("success"):
        for t in listing.get("result", []):
            tid = t.get("id")
            status_by_id[tid] = {"name": t.get("name"), "status": t.get("status"),
                                 "connections": len(t.get("connections") or [])}
            cfg = cf_api(f"/cfd_tunnel/{tid}/configurations")
            remote = []
            if cfg and cfg.get("success"):
                for rule in (cfg.get("result", {}).get("config", {}) or {}).get("ingress", []) or []:
                    if rule.get("hostname"):
                        remote.append({"hostname": rule["hostname"], "service": rule.get("service")})
            status_by_id[tid]["remoteRules"] = remote

    for c in connectors:
        info = status_by_id.get(c["tunnelId"]) or {}
        c["status"] = info.get("status", "unknown")
        c["connections"] = info.get("connections", 0)
        c["remoteRules"] = info.get("remoteRules", [])
        c["cloudflareName"] = info.get("name")
        local_hosts = {r["hostname"] for r in c["rules"]}
        remote_hosts = {r["hostname"] for r in c["remoteRules"]}
        c["ruleMismatch"] = sorted(local_hosts ^ remote_hosts)

    # A tunnel shared by several namespaces has one remote config, so only one
    # connector can match it. Mismatch is only meaningful for exclusive tunnels.
    id_counts = {}
    for c in connectors:
        if c.get("tunnelId"):
            id_counts[c["tunnelId"]] = id_counts.get(c["tunnelId"], 0) + 1
    shared_ids = {tid for tid, count in id_counts.items() if count > 1}
    for c in connectors:
        c["sharedTunnel"] = bool(c.get("tunnelId") in shared_ids)
        if c["sharedTunnel"]:
            c["ruleMismatch"] = []

    orphans = []
    for tid, info in status_by_id.items():
        if not any(c.get("tunnelId") == tid for c in connectors):
            orphans.append({"tunnelId": tid, "name": info.get("name"),
                            "status": info.get("status"), "connections": info.get("connections"),
                            "remoteRules": info.get("remoteRules", [])})

    return connectors, orphans


def collect_cf_dns_records():
    """Authoritative list of DNS records in the managed zone."""
    token = cf_token()
    if not token:
        return []
    ok, out, _ = run(["curl", "-s", "-H", f"Authorization: Bearer {token}",
                      "https://api.cloudflare.com/client/v4/zones?per_page=50"], timeout=25)
    if not ok or not out:
        return []
    try:
        zones = json.loads(out).get("result") or []
    except json.JSONDecodeError:
        return []
    records = []
    for zone in zones:
        zid = zone.get("id")
        ok2, out2, _ = run(["curl", "-s", "-H", f"Authorization: Bearer {token}",
                           f"https://api.cloudflare.com/client/v4/zones/{zid}/dns_records?per_page=200"],
                          timeout=25)
        if not ok2 or not out2:
            continue
        try:
            recs = json.loads(out2).get("result") or []
        except json.JSONDecodeError:
            continue
        for r in recs:
            records.append({"name": r.get("name"), "type": r.get("type"),
                            "content": r.get("content"), "proxied": r.get("proxied"),
                            "zone": zone.get("name")})
    return records


# --------------------------------------------------------------------------
# Host-level discovery
# --------------------------------------------------------------------------

def container_internal_ports(name):
    """TCP ports the container process actually listens on, read from /proc/net/tcp."""
    ports = set()
    for proto in ("tcp", "tcp6"):
        ok, raw, _ = ssh_prodesk(f"docker exec {shlex.quote(name)} cat /proc/net/{proto} 2>/dev/null")
        if not ok or not raw:
            continue
        for line in raw.splitlines()[1:]:
            parts = line.split()
            if len(parts) > 3 and ":" in parts[1]:
                try:
                    ports.add(int(parts[1].split(":")[1], 16))
                except ValueError:
                    pass
    return sorted(ports)


def collect_docker():
    out = []
    ok, raw, _ = ssh_prodesk("docker ps -a --format '{{.Names}}'")
    if not ok or not raw:
        return out
    for name in [n for n in raw.splitlines() if n.strip()]:
        ok, inspect_raw, _ = ssh_prodesk(
            f"docker inspect {shlex.quote(name)} --format '{{{{json .}}}}'", timeout=20)
        if not ok or not inspect_raw:
            continue
        try:
            d = json.loads(inspect_raw)
        except json.JSONDecodeError:
            continue
        if isinstance(d, list):
            d = d[0]
        cfg = d.get("Config", {}) or {}
        host = d.get("HostConfig", {}) or {}
        state = d.get("State", {}) or {}
        labels = cfg.get("Labels", {}) or {}

        published = []
        for cport, arr in (host.get("PortBindings", {}) or {}).items():
            for entry in arr or []:
                published.append({"containerPort": cport,
                                  "hostPort": entry.get("HostPort"),
                                  "hostIp": entry.get("HostIp") or "0.0.0.0"})

        net_mode = host.get("NetworkMode")
        # Host-network containers share the node's network stack; their
        # /proc/net/tcp is the host's socket table, not the app's own listeners.
        internal = [] if net_mode == "host" else container_internal_ports(name)

        out.append({
            "name": name,
            "image": cfg.get("Image"),
            "platform": "docker",
            "state": state.get("Status"),
            "health": (state.get("Health", {}) or {}).get("Status"),
            "startedAt": state.get("StartedAt"),
            "networkMode": net_mode,
            "restartPolicy": host.get("RestartPolicy", {}).get("Name"),
            "publishedPorts": published,
            "exposedPorts": list((cfg.get("ExposedPorts") or {}).keys()),
            "internalListenPorts": internal,
            "composeProject": labels.get("com.docker.compose.project"),
            "composeWorkDir": labels.get("com.docker.compose.project.working_dir"),
            "composeFile": labels.get("com.docker.compose.project.config_files"),
        })
    return out


def collect_host_units():
    out = []
    ok, raw, _ = ssh_prodesk(
        "systemctl list-units --type=service --state=running --no-legend --no-pager | awk '{print $1}'")
    if not ok or not raw:
        return out
    for unit in raw.split():
        out.append({"unit": unit, "platform": "systemd"})
    return out


def collect_host_ports():
    ok, raw, _ = ssh_prodesk("ss -ltnH 2>/dev/null | awk '{print $4}'")
    seen = set()
    for line in (raw if ok else "").splitlines():
        line = line.strip()
        if ":" not in line:
            continue
        bind, _, port = line.rpartition(":")
        if not port.isdigit():
            continue
        seen.add((bind, int(port)))
    return [{"host": KUBE_HOST.split("@")[-1], "bind": b, "port": p}
            for b, p in sorted(seen, key=lambda x: x[1])]


def collect_mac_services():
    interesting = re.compile(r"hermes|ollama|cloudflared|kokoro|nas|radar|fence|boot-relay|memory")
    out = []
    ok, raw, _ = sh("launchctl list 2>/dev/null | awk 'NR>1 {print $3}'")
    if not ok or not raw:
        return out
    for label in raw.split():
        if interesting.search(label):
            out.append({"label": label, "platform": "launchd", "host": "mac-mini"})
    return sorted(out, key=lambda x: x["label"])


def collect_nas_mounts():
    out = []
    ok, raw, _ = ssh_prodesk("grep -E '^//' /etc/fstab 2>/dev/null")
    if not ok or not raw:
        return out
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("//"):
            continue
        parts = line.split()
        if len(parts) >= 3:
            out.append({"remote": parts[0], "mountPoint": parts[1], "fsType": parts[2],
                        "options": parts[3] if len(parts) > 3 else ""})
    return out


# --------------------------------------------------------------------------
# DNS + reachability
# --------------------------------------------------------------------------

def collect_dns(hostnames):
    out = []
    for host in hostnames:
        ok, raw, _ = sh(f"dig +short {shlex.quote(host)} A 2>/dev/null")
        addrs = [a for a in raw.split() if a] if ok else []
        cname = ""
        ok2, raw2, _ = sh(f"dig +short {shlex.quote(host)} CNAME 2>/dev/null")
        if ok2 and raw2.strip():
            cname = raw2.strip().splitlines()[0]
        if not addrs:
            ok3, raw3, _ = sh(f"dig +short @{shlex.quote('1.1.1.1')} {shlex.quote(host)} A 2>/dev/null")
            addrs = [a for a in raw3.split() if a] if ok3 else []
        if not addrs:
            kind = "NXDOMAIN"
        elif any(a.startswith("104.21.") or a.startswith("172.67.") for a in addrs):
            kind = "cloudflare-proxied"
        elif addrs[0] == "192.168.0.101":
            kind = "lan-a-record"
        elif addrs[0] == "192.168.0.105":
            kind = "lan-a-record-mac"
        else:
            kind = "other"
        out.append({"hostname": host, "addresses": addrs, "cname": cname or None, "kind": kind})
    return out


def collect_reachability(hostnames):
    out = []
    for host in hostnames:
        ok, code, _ = sh(
            f"curl -s -o /dev/null -w '%{{http_code}}' --max-time 12 https://{shlex.quote(host)}/ 2>/dev/null",
            timeout=20)
        status = int(code) if ok and code.isdigit() else None
        out.append({"hostname": host, "httpStatus": status,
                    "reachable": status is not None and status < 500})
    return out


# --------------------------------------------------------------------------
# Findings
# --------------------------------------------------------------------------

def derive_findings(catalog):
    findings = []
    dns_by_host = {d["hostname"]: d for d in catalog["dns"]}
    reach_by_host = {r["hostname"]: r for r in catalog["reachability"]}
    host_port_set = {p["port"] for p in catalog["hostPorts"]}

    # 1. A published port that forwards to a port the container is not listening on.
    for c in catalog["containers"]:
        internal = set(c.get("internalListenPorts") or [])
        for p in c.get("publishedPorts", []):
            cport = p["containerPort"].split("/")[0]
            try:
                cport_num = int(cport)
            except ValueError:
                continue
            if not internal or cport_num in internal:
                continue
            findings.append({
                "severity": "high",
                "component": c["name"],
                "title": "Published host port forwards to a port the container is not listening on",
                "detail": f"Host port {p['hostPort']} is published to container port {cport}, "
                          f"but the container is listening on {sorted(internal)}. Traffic sent to "
                          f"the host port is dropped because nothing accepts it.",
                "evidence": f"docker inspect {c['name']} PortBindings -> {cport}; "
                            f"/proc/net/tcp inside container -> {sorted(internal)}",
            })

    # 2. Published host ports with nothing listening on the node.
    for c in catalog["containers"]:
        for p in c.get("publishedPorts", []):
            hp = p.get("hostPort")
            if not hp or not str(hp).isdigit():
                continue
            if int(hp) in host_port_set:
                continue
            findings.append({
                "severity": "high",
                "component": c["name"],
                "title": "Published host port has no listener on the node",
                "detail": f"Host port {hp} is published by container {c['name']} but no process is "
                          f"listening on it on the node.",
                "evidence": "ss -ltn on the k3s node",
            })

    # 3. Tunnels that are down or inactive.
    for t in catalog["tunnels"]:
        if t.get("status") in ("down", "inactive", "degraded"):
            findings.append({
                "severity": "medium",
                "component": f"tunnel/{t['tunnelName']}",
                "title": f"Cloudflare tunnel is {t['status']}",
                "detail": f"Tunnel {t['tunnelName']} ({t['tunnelId']}) in namespace "
                          f"{t['namespace']} reports {t['status']} with {t.get('connections', 0)} "
                          f"active connections.",
                "evidence": f"CF API /cfd_tunnel status={t['status']} connections={t.get('connections')}",
            })

    # 4. Connector config and tunnel remote config disagree.
    for t in catalog["tunnels"]:
        mismatch = t.get("ruleMismatch") or []
        if mismatch:
            findings.append({
                "severity": "medium",
                "component": f"tunnel/{t['tunnelName']}",
                "title": "Connector config and the tunnel's remote config disagree",
                "detail": f"Hostnames present in only one of the two configs: {mismatch}. Cloudflare "
                          f"routes using the remote config, so the other hostname is not served.",
                "evidence": f"local rules={[r['hostname'] for r in t['rules']]} / "
                            f"remote rules={[r['hostname'] for r in t['remoteRules']]}",
            })

    # 5. Multiple namespaces sharing one tunnel UUID.
    by_id = {}
    for t in catalog["tunnels"]:
        if t.get("tunnelId"):
            by_id.setdefault(t["tunnelId"], []).append(t)
    for tid, entries in sorted(by_id.items()):
        namespaces = sorted(e["namespace"] for e in entries)
        if len(namespaces) < 2:
            continue
        cf_name = next((e.get("cloudflareName") for e in entries if e.get("cloudflareName")), None)
        local_names = sorted({e["tunnelName"] for e in entries})
        served = sorted({r["hostname"] for e in entries for r in e["remoteRules"]})
        findings.append({
            "severity": "high",
            "component": f"tunnel/{cf_name or tid}",
            "title": "One tunnel credential shared by multiple namespaces",
            "detail": f"Namespaces {namespaces} all mount credentials for the same tunnel "
                      f"{cf_name or tid}. A Cloudflare tunnel has exactly one remote config, so the "
                      f"connectors overwrite each other and only the last one to connect wins. Right "
                      f"now the tunnel routes only {served or 'nothing'}, so the other namespaces' "
                      f"hostnames are not served over the tunnel at all — they only work because "
                      f"their DNS points at the node's LAN address instead. The connector configs "
                      f"also each declare a different tunnel name ({local_names}), which is the "
                      f"signature of a copy-paste when these were provisioned.",
            "evidence": "TunnelID decoded from each namespace's tunnel-credentials secret; "
                        "remote config read from the Cloudflare tunnel API",
        })

    # 6. Restart storms: rate matters more than the raw count.
    for r in catalog["restartStorms"]:
        rate = r.get("restartsPerDay") or 0
        if rate >= 1.0 and r["totalRestarts"] >= 25:
            findings.append({
                "severity": "medium",
                "component": r["pod"],
                "title": f"Container restarts {rate} times per day ({r['totalRestarts']} total)",
                "detail": f"The pod object is {r['podAgeDays']} days old and its container has been "
                          f"restarted {r['totalRestarts']} times "
                          f"(last exit {r['worst'].get('exitCode')}, reason "
                          f"{r['worst'].get('reason')}). A liveness probe on /ready measures upstream "
                          f"edge connectivity rather than local process health, so every dropped QUIC "
                          f"session kills the container. The counter resets when the pod is recreated, "
                          f"which is why recently rolled namespaces show a low number.",
                "evidence": "kubectl get pods -A -o json containerStatuses",
            })

    # 7. Hostnames with no DNS record.
    for host in catalog["hostnames"]:
        entry = dns_by_host.get(host)
        if entry and entry["kind"] == "NXDOMAIN":
            findings.append({
                "severity": "medium",
                "component": host,
                "title": "Hostname has no DNS record",
                "detail": f"{host} does not resolve from the LAN or from 1.1.1.1.",
                "evidence": "dig +short",
            })

    # 8. Non-2xx/3xx responses.
    for host in catalog["hostnames"]:
        entry = reach_by_host.get(host)
        if entry and entry.get("httpStatus") is not None and entry["httpStatus"] >= 400:
            findings.append({
                "severity": "medium",
                "component": host,
                "title": f"Public endpoint returns HTTP {entry['httpStatus']}",
                "detail": f"https://{host}/ returned {entry['httpStatus']}.",
                "evidence": "curl -o /dev/null -w '%{http_code}'",
            })

    # 9. Orphaned completed pods.
    for o in catalog["orphanedPods"]:
        if (o.get("ageDays") or 0) >= 3:
            findings.append({
                "severity": "low",
                "component": o["pod"],
                "title": "Orphaned pod left behind by a debug run",
                "detail": f"Pod has no owner reference and has been {o['phase']} for {o['ageDays']} days.",
                "evidence": "kubectl get pods -A (no ownerReferences)",
            })

    # 10. The same app deployed into more than one namespace.
    app_ns = {}
    for s in catalog["services"]:
        if s["namespace"] in PLATFORM_NS or s["name"] == CONNECTOR_NAME:
            continue
        app_ns.setdefault(s["name"], set()).add(s["namespace"])
    for name, namespaces in sorted(app_ns.items()):
        if len(namespaces) > 1:
            findings.append({
                "severity": "medium",
                "component": name,
                "title": "Same app deployed in multiple namespaces",
                "detail": f"{name} exists in namespaces {sorted(namespaces)}. Each copy carries its own "
                          f"persistent volumes, so they are independent data sets rather than one app.",
                "evidence": "kubectl get deploy -A",
            })

    # 11. Secrets referenced but absent.
    for m in catalog["missingSecrets"]:
        findings.append({
            "severity": "low",
            "component": f"{m['namespace']}/{m['secret']}",
            "title": "Referenced secret does not exist",
            "detail": f"{m['referencedBy']} points at secret {m['namespace']}/{m['secret']}, which does "
                      f"not exist. The reference stays in the cluster and logs an error on every reload.",
            "evidence": "kubectl get secret -A / kubectl get ingress,tlsstore -A",
        })

    order = {"high": 0, "medium": 1, "low": 2}
    findings.sort(key=lambda f: (order.get(f["severity"], 3), f["component"]))
    return findings


# --------------------------------------------------------------------------
# Assembly
# --------------------------------------------------------------------------

def build_catalog():
    catalog = {
        "schemaVersion": 2,
        "generatedAt": now_iso(),
        "generator": "homelab/tools/measure/service_catalog.py",
        "host": {"k8sNode": KUBE_HOST},
    }

    catalog["services"] = collect_workloads()
    catalog["k8sServices"] = collect_k8s_services()
    catalog["ingresses"] = collect_ingresses()
    catalog["ingressRoutes"] = collect_ingressroutes()
    catalog["traefikStores"] = collect_traefik_stores()
    catalog["pvcs"] = collect_pvcs()
    catalog["certificates"] = collect_certificates()
    catalog["flux"] = collect_flux()
    catalog["cronjobs"] = collect_cronjobs()
    catalog["restartStorms"], catalog["orphanedPods"] = collect_pods_health()
    catalog["missingSecrets"] = collect_missing_secrets()
    catalog["tunnels"], catalog["tunnelsWithoutConnector"] = collect_tunnels()
    catalog["cfDnsRecords"] = collect_cf_dns_records()
    catalog["containers"] = collect_docker()
    catalog["hostUnits"] = collect_host_units()
    catalog["hostPorts"] = collect_host_ports()
    catalog["macServices"] = collect_mac_services()
    catalog["nasMounts"] = collect_nas_mounts()

    # Public hostnames: tunnel rules (local and remote), ingress hosts, cert DNS names.
    hosts = set()
    for t in catalog["tunnels"]:
        for r in t["rules"] + t["remoteRules"]:
            if r.get("hostname") and not r["hostname"].endswith(".example.com"):
                hosts.add(r["hostname"])
    for t in catalog["tunnelsWithoutConnector"]:
        for r in t.get("remoteRules", []):
            if r.get("hostname") and not r["hostname"].endswith(".example.com"):
                hosts.add(r["hostname"])
    for i in catalog["ingresses"]:
        for rule in i["rules"]:
            if rule.get("host"):
                hosts.add(rule["host"])
    for c in catalog["certificates"]:
        hosts.update(c["dnsNames"])
    for r in catalog["ingressRoutes"]:
        for rule in r["rules"]:
            m = re.search(r"Host\(`([^`]+)`\)", rule.get("match") or "")
            if m:
                hosts.add(m.group(1))
    catalog["hostnames"] = sorted(h for h in hosts if h)

    catalog["dns"] = collect_dns(catalog["hostnames"])
    catalog["reachability"] = collect_reachability(catalog["hostnames"])
    catalog["findings"] = derive_findings(catalog)
    return catalog


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def md_table(headers, rows):
    if not rows:
        return "_none_\n"
    out = ["| " + " | ".join(headers) + " |",
           "|" + "|".join(["---"] * len(headers)) + "|"]
    for r in rows:
        out.append("| " + " | ".join(str(c) for c in r) + " |")
    return "\n".join(out) + "\n"


def render_app_page(catalog, ns, services):
    lines = [f"# {ns}", ""]
    ing = [i for i in catalog["ingresses"] if i["namespace"] == ns]
    routes = [r for r in catalog["ingressRoutes"] if r["namespace"] == ns]
    tunnels = [t for t in catalog["tunnels"] if t["namespace"] == ns]
    pvcs = [p for p in catalog["pvcs"] if p["namespace"] == ns]
    certs = [c for c in catalog["certificates"] if c["namespace"] == ns]
    cron = [c for c in catalog["cronjobs"] if c["namespace"] == ns]
    svcs = [s for s in catalog["k8sServices"] if s["namespace"] == ns]

    lines += ["## Workloads", ""]
    lines.append(md_table(
        ["Workload", "Images", "Ready", "Restarts", "Age (d)", "GitOps"],
        [[f"`{s['name']}`", "<br>".join(f"`{i}`" for i in s["images"]),
          f"{s['replicas']['ready']}/{s['replicas']['desired']}",
          s["totalRestarts"], s["ageDays"],
          "flux" if s["fluxManaged"] else "manual"] for s in services]))

    lines += ["## Container detail", ""]
    for s in services:
        lines += [f"### {s['name']} ({s['kind']})", ""]
        for c in s["containers"]:
            lines.append(f"- **{c['name']}** — `{c['image']}` (pull: {c['imagePullPolicy']})")
            if c["ports"]:
                lines.append("  - ports: " + ", ".join(str(p["containerPort"]) for p in c["ports"]))
            req, lim = c["resources"]["requests"], c["resources"]["limits"]
            if req or lim:
                lines.append(f"  - resources: requests={req or '-'} limits={lim or '-'}")
            for p in c["probes"]:
                lines.append(f"  - {p['kind']}: {p['target']} period={p['periodSeconds']}s "
                             f"failureThreshold={p['failureThreshold']} "
                             f"initialDelay={p['initialDelaySeconds']}s timeout={p['timeoutSeconds']}s")
            if c["envFrom"]:
                lines.append("  - envFrom: " + ", ".join(str(x) for x in c["envFrom"]))
        for name, st in s["containerStatus"].items():
            lt = st.get("lastTermination")
            extra = ""
            if lt:
                extra = (f" — last exit {lt.get('exitCode')} ({lt.get('reason')}) "
                         f"at {lt.get('finishedAt')}")
            lines.append(f"- status `{name}`: ready={st['ready']} restarts={st['restartCount']}{extra}")
        lines.append("")

    if svcs:
        lines += ["## Services", ""]
        lines.append(md_table(
            ["Service", "Type", "Port -> Target", "Selector"],
            [[f"`{s['name']}`", s["type"],
              ", ".join(f"{p['port']}->{p['targetPort']}" for p in s["ports"]),
              str(s["selector"])] for s in svcs]))
        lines.append("")

    if ing:
        lines += ["## Ingress", ""]
        for i in ing:
            for rule in i["rules"]:
                backends = ", ".join(f"`{p['backend']}` {p['path']}" for p in rule["paths"])
                lines.append(f"- `{rule['host']}` -> {backends}  (class: {i['class']})")
            for t in i["tls"]:
                lines.append(f"- TLS: {t}")
        lines.append("")

    if routes:
        lines += ["## IngressRoutes (Traefik CRD)", ""]
        for r in routes:
            for rule in r["rules"]:
                mw = ", ".join((m.get("name") if isinstance(m, dict) else str(m))
                               for m in (rule.get("middlewares") or [])) or "-"
                lines.append(f"- `{r['name']}` entryPoints={r['entryPoints']} "
                             f"service={rule.get('service')} middlewares={mw}")
        lines.append("")

    if tunnels:
        lines += ["## Cloudflare tunnel", ""]
        for t in tunnels:
            lines.append(f"- **{t['tunnelName']}** (`{t['tunnelId']}`) — status: {t['status']}, "
                         f"connections: {t.get('connections')}")
            for r in t["rules"]:
                lines.append(f"  - local rule: `{r['hostname']}` -> `{r['service']}`")
            for r in t["remoteRules"]:
                lines.append(f"  - remote rule: `{r['hostname']}` -> `{r['service']}`")
            if t.get("ruleMismatch"):
                lines.append(f"  - **rule drift**: {t['ruleMismatch']}")
        lines.append("")

    if pvcs:
        lines += ["## Storage", ""]
        lines.append(md_table(
            ["PVC", "Size", "Class", "Status"],
            [[f"`{p['name']}`", p["requestedGi"], p["storageClass"], p["status"]] for p in pvcs]))
        lines.append("")

    if certs:
        lines += ["## TLS certificates", ""]
        lines.append(md_table(
            ["Certificate", "Secret", "Issuer", "DNS names", "Expires"],
            [[f"`{c['name']}`", c["secretName"], c["issuer"], ", ".join(c["dnsNames"]), c["notAfter"]]
             for c in certs]))
        lines.append("")

    if cron:
        lines += ["## Scheduled jobs", ""]
        lines.append(md_table(
            ["CronJob", "Schedule", "TZ", "Last success", "Image"],
            [[f"`{c['name']}`", f"`{c['schedule']}`", c["timeZone"] or "-",
              c["lastSuccessfulTime"] or "-", f"`{c['image']}`"] for c in cron]))
        lines.append("")

    findings = [f for f in catalog["findings"]
                if f["component"] == ns or f["component"].startswith(f"{ns}/")
                or ns in f.get("detail", "") or f["component"].endswith(f"/{ns}")]
    if findings:
        lines += ["## Findings for this namespace", ""]
        for f in findings:
            lines.append(f"- **{f['severity'].upper()}** — {f['title']}  \n  {f['detail']}")
        lines.append("")

    return "\n".join(lines)


def render_host_page(catalog):
    lines = ["# Host services (non-Kubernetes)", "",
             f"Node: `{KUBE_HOST.split('@')[-1]}` — Docker containers, systemd units, published ports.",
             ""]
    lines += ["## Docker containers", ""]
    lines.append(md_table(
        ["Container", "Image", "State", "Health", "Network", "Restart", "Published ports"],
        [[f"`{c['name']}`", f"`{c['image']}`", c["state"], c.get("health") or "-",
          c["networkMode"], c.get("restartPolicy"),
          ", ".join(f"{p['hostIp']}:{p['hostPort']}->{p['containerPort']}" for p in c["publishedPorts"])
          or "-"] for c in catalog["containers"]]))
    lines += ["", "### Container detail", ""]
    for c in catalog["containers"]:
        lines.append(f"- **`{c['name']}`** — `{c['image']}`")
        if c["exposedPorts"]:
            lines.append(f"  - image exposes: {', '.join(c['exposedPorts'])}")
        if c.get("internalListenPorts"):
            lines.append(f"  - actually listening on: {', '.join(str(p) for p in c['internalListenPorts'])}")
        if c["publishedPorts"]:
            lines.append("  - published: " + ", ".join(
                f"host {p['hostPort']} -> container {p['containerPort']}" for p in c["publishedPorts"]))
        lines.append(f"  - compose project: {c.get('composeProject') or '_none_'} "
                     f"({c.get('composeWorkDir') or 'started outside compose'})")
    lines.append("")

    lines += ["## Listening TCP ports on the node", ""]
    lines.append(md_table(["Bind", "Port"], [[f"`{p['bind']}`", p["port"]] for p in catalog["hostPorts"]]))
    lines.append("")

    lines += ["## Running systemd units", ""]
    lines.append(", ".join(f"`{u['unit']}`" for u in catalog["hostUnits"]))
    lines.append("")

    if catalog["nasMounts"]:
        lines += ["## NAS mounts (fstab)", ""]
        lines.append(md_table(
            ["Remote", "Mount point", "Type", "Options"],
            [[f"`{m['remote']}`", f"`{m['mountPoint']}`", m["fsType"], f"`{m['options']}`"]
             for m in catalog["nasMounts"]]))
        lines.append("")

    return "\n".join(lines)


def render_platform_page(catalog):
    lines = ["# Platform services", "",
             "Flux, TLS, monitoring, backup and other cluster-level components.", ""]
    lines += ["## Flux Kustomizations", ""]
    lines.append(md_table(
        ["Name", "Path", "Prune", "Ready", "Revision"],
        [[f"`{k['name']}`", f"`{k['path']}`", k["prune"], k["ready"], f"`{k['revision']}`"]
         for k in catalog["flux"]["kustomizations"]]))
    lines += ["", "## Flux sources", ""]
    lines.append(md_table(
        ["Kind", "Name", "URL", "Ready", "Revision"],
        [[s["kind"], f"`{s['name']}`", f"`{s['url']}`", s["ready"], f"`{s.get('revision')}`"]
         for s in catalog["flux"]["sources"]]))
    lines += ["", "## Helm releases", ""]
    lines.append(md_table(
        ["Release", "Namespace", "Chart", "Ready", "Revision"],
        [[f"`{h['name']}`", h["namespace"], f"`{h['chart']}`", h["ready"], f"`{h.get('revision')}`"]
         for h in catalog["flux"]["helmReleases"]]))
    lines += ["", "## In-repo Helm charts", ""]
    lines.append(md_table(
        ["Chart", "Namespace", "Version", "Source", "Ready"],
        [[f"`{h.get('chart')}`", h["namespace"], h.get("version"),
          f"`{h.get('sourceRef', {}).get('name')}`", h["ready"]]
         for h in catalog["flux"]["helmCharts"]]))
    lines += ["", "## Scheduled jobs (all namespaces)", ""]
    lines.append(md_table(
        ["CronJob", "Namespace", "Schedule", "TZ", "Last success", "Failures"],
        [[f"`{c['name']}`", c["namespace"], f"`{c['schedule']}`", c["timeZone"] or "-",
          c["lastSuccessfulTime"] or "-", c["failedJobs"]] for c in catalog["cronjobs"]]))
    lines += ["", "## Mac-side services", "",
              "launchd labels on the Mac mini that participate in the homelab.", ""]
    lines.append(", ".join(f"`{s['label']}`" for s in catalog["macServices"]))
    lines.append("")
    return "\n".join(lines)


def render_network_page(catalog):
    lines = ["# Network exposure and tunnels", ""]
    lines += ["## Public hostnames", ""]
    dns_by_host = {d["hostname"]: d for d in catalog["dns"]}
    reach_by_host = {r["hostname"]: r for r in catalog["reachability"]}
    lines.append(md_table(
        ["Hostname", "DNS kind", "Resolves to", "HTTP", "Reachable"],
        [[f"`{h}`", dns_by_host.get(h, {}).get("kind", "?"),
          ", ".join(dns_by_host.get(h, {}).get("addresses", [])) or "-",
          reach_by_host.get(h, {}).get("httpStatus", "-"),
          "yes" if reach_by_host.get(h, {}).get("reachable") else "no"]
         for h in catalog["hostnames"]]))
    lines += ["", "## Cloudflare tunnels (in-cluster connectors)", ""]
    lines.append(md_table(
        ["Tunnel", "Namespace", "UUID", "Status", "Conns", "Local rules", "Remote rules"],
        [[f"`{t['tunnelName']}`", t["namespace"], f"`{t['tunnelId']}`", t["status"],
          t.get("connections"),
          "<br>".join(f"{r['hostname']} -> {r['service']}" for r in t["rules"]) or "-",
          "<br>".join(f"{r['hostname']} -> {r['service']}" for r in t["remoteRules"]) or "-"]
         for t in catalog["tunnels"]]))
    if catalog["tunnelsWithoutConnector"]:
        lines += ["", "## Tunnels in the Cloudflare account with no in-cluster connector", ""]
        lines.append(md_table(
            ["Name", "UUID", "Status", "Connections", "Remote rules"],
            [[f"`{t.get('name')}`", f"`{t['tunnelId']}`", t["status"], t["connections"],
              "<br>".join(f"{r['hostname']} -> {r['service']}" for r in t.get("remoteRules", [])) or "-"]
             for t in catalog["tunnelsWithoutConnector"]]))
    if catalog["cfDnsRecords"]:
        lines += ["", "## Cloudflare DNS records in the managed zone", ""]
        lines.append(md_table(
            ["Name", "Type", "Content", "Proxied"],
            [[f"`{r['name']}`", r["type"], f"`{r['content']}`", "yes" if r["proxied"] else "no"]
             for r in catalog["cfDnsRecords"]]))
    lines.append("")
    return "\n".join(lines)


def render_findings_page(catalog):
    lines = ["# Findings", "",
             f"Generated {catalog['generatedAt']}. Severity: high = broken or actively misleading, "
             f"medium = degraded or drifting, low = cleanup.", ""]
    if not catalog["findings"]:
        lines.append("No findings.")
        return "\n".join(lines)
    for sev in ("high", "medium", "low"):
        fs = [f for f in catalog["findings"] if f["severity"] == sev]
        if not fs:
            continue
        lines += [f"## {sev.capitalize()}", ""]
        for f in fs:
            lines += [f"### {f['component']} — {f['title']}", "", f["detail"], "",
                      f"_Evidence: {f['evidence']}_", ""]
    return "\n".join(lines)


def render_index(catalog):
    grouped = {}
    for s in catalog["services"]:
        grouped.setdefault(s["namespace"], []).append(s)

    lines = ["# Homelab service catalog", "",
             f"Live inventory of every deployed service and container. Generated "
             f"{catalog['generatedAt']} by `tools/measure/service_catalog.py`.",
             "",
             "This file is generated. Edit the generator, not the output.", ""]

    counts = {
        "Kubernetes workloads": len(catalog["services"]),
        "Kubernetes services": len(catalog["k8sServices"]),
        "Ingresses": len(catalog["ingresses"]),
        "Cloudflare tunnels": len(catalog["tunnels"]),
        "Docker containers": len(catalog["containers"]),
        "Public hostnames": len(catalog["hostnames"]),
        "Findings": len(catalog["findings"]),
    }
    lines += ["## At a glance", ""]
    lines.append(md_table(["Metric", "Count"], [[k, v] for k, v in counts.items()]))
    lines += ["", "## Pages", ""]
    lines.append("- [Platform services](platform.md) — Flux, TLS, monitoring, backups")
    lines.append("- [Host services](host-services.md) — Docker containers and systemd on the node")
    lines.append("- [Network exposure](network.md) — public hostnames, DNS, tunnels")
    lines.append("- [Findings](findings.md) — what is broken right now")
    lines.append("")
    lines += ["", "## Applications", ""]
    rows = []
    for ns in app_namespaces(catalog):
        svcs = grouped[ns]
        hosts = sorted({r.get("host") for i in catalog["ingresses"] if i["namespace"] == ns
                        for r in i["rules"] if r.get("host")} |
                       {r["hostname"] for t in catalog["tunnels"] if t["namespace"] == ns
                        for r in t["rules"] + t["remoteRules"]})
        images = sorted({i for s in svcs for i in s["images"] if CONNECTOR_NAME not in i})
        rows.append([f"[{ns}](apps/{ns}.md)",
                     "<br>".join(f"`{i}`" for i in images) or "-",
                     ", ".join(hosts) or "_internal only_"])
    lines.append(md_table(["Namespace", "Images", "Public hostnames"], rows))
    lines += ["", "## Cloudflare tunnels at a glance", ""]
    lines.append(md_table(
        ["Tunnel", "Namespace", "Status", "Conns"],
        [[f"`{t['tunnelName']}`", t["namespace"], t["status"], t.get("connections")]
         for t in catalog["tunnels"]]))
    lines.append("")
    return "\n".join(lines)


def app_namespaces(catalog):
    """Namespaces that get their own page (platform components are grouped)."""
    grouped = {}
    for s in catalog["services"]:
        grouped.setdefault(s["namespace"], []).append(s)
    return sorted(ns for ns in grouped if ns not in PLATFORM_NS)


def render_mkdocs(catalog):
    """mkdocs.yml so the generated catalog is a browsable site."""
    nav = ["  - Home: index.md",
           "  - Platform: platform.md",
           "  - Host services: host-services.md",
           "  - Network: network.md",
           "  - Findings: findings.md",
           "  - Applications:"]
    for ns in app_namespaces(catalog):
        nav.append(f"    - {ns}: apps/{ns}.md")

    return "\n".join([
        "site_name: Homelab Service Catalog",
        "site_description: Live inventory of every deployed service and container",
        "site_author: Silas",
        "docs_dir: docs",
        "site_dir: site",
        "",
        "theme:",
        "  name: material",
        "  palette:",
        "    scheme: default",
        "    primary: deep purple",
        "    accent: purple",
        "  features:",
        "    - navigation.tabs",
        "    - navigation.sections",
        "    - navigation.top",
        "    - content.code.copy",
        "",
        "nav:",
        *nav,
        "",
        "markdown_extensions:",
        "  - pymdownx.highlight:",
        "      anchor_linenums: true",
        "  - pymdownx.mark",
        "  - pymdownx.tilde",
        "  - tables",
        "",
    ])


def render_all(catalog, out_dir):
    """Write the wiki into <out_dir>/docs, the site config at <out_dir>/mkdocs.yml,
    and the machine-readable inventory at <out_dir>/inventory.json."""
    docs_dir = os.path.join(out_dir, "docs")
    os.makedirs(docs_dir, exist_ok=True)
    os.makedirs(os.path.join(docs_dir, "apps"), exist_ok=True)
    written = []
    removed_pages = []

    def write(rel, text):
        path = os.path.join(docs_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)
        written.append(f"docs/{rel}")

    write("index.md", render_index(catalog))
    write("platform.md", render_platform_page(catalog))
    write("host-services.md", render_host_page(catalog))
    write("network.md", render_network_page(catalog))
    write("findings.md", render_findings_page(catalog))

    grouped = {}
    for s in catalog["services"]:
        grouped.setdefault(s["namespace"], []).append(s)
    for ns, services in sorted(grouped.items()):
        if ns in PLATFORM_NS:
            continue
        write(f"apps/{ns}.md", render_app_page(catalog, ns, services))

    # Remove app pages left over from an earlier run. Without this, a
    # namespace that no longer has any services keeps a stale page that
    # documents workloads which have since been deleted - the wiki then
    # describes the cluster as it was, which is worse than not having the
    # page at all. Only files this generator owns are considered.
    apps_dir = os.path.join(docs_dir, "apps")
    keep = set(grouped) - set(PLATFORM_NS)
    for name in sorted(os.listdir(apps_dir)):
        if not name.endswith(".md"):
            continue
        ns = name[:-3]
        if ns not in keep:
            os.remove(os.path.join(apps_dir, name))
            removed_pages.append(f"docs/apps/{name}")

    with open(os.path.join(out_dir, "mkdocs.yml"), "w") as fh:
        fh.write(render_mkdocs(catalog))
    written.append("mkdocs.yml")

    with open(os.path.join(out_dir, "inventory.json"), "w") as fh:
        fh.write(json.dumps(catalog, indent=2) + "\n")
    written.append("inventory.json")
    return written, removed_pages


def do_check(catalog, out_dir):
    """Diff freshly discovered state against the stored inventory."""
    path = os.path.join(out_dir, "inventory.json")
    if not os.path.exists(path):
        print(f"no baseline at {path} — run without --check first")
        return 1
    with open(path) as fh:
        old = json.load(fh)

    def ids(items):
        return {i.get("id") or i.get("name") for i in items}

    drift = []
    for key in ("services", "k8sServices", "ingresses", "containers"):
        added = sorted(ids(catalog[key]) - ids(old.get(key, [])))
        removed = sorted(ids(old.get(key, [])) - ids(catalog[key]))
        if added:
            drift.append(f"added   {key}: {added}")
        if removed:
            drift.append(f"removed {key}: {removed}")

    old_img = {s["id"]: s["images"] for s in old.get("services", [])}
    for s in catalog["services"]:
        prev = old_img.get(s["id"])
        if prev is not None and prev != s["images"]:
            drift.append(f"image changed {s['id']}: {prev} -> {s['images']}")

    old_findings = {f["title"] for f in old.get("findings", [])}
    for f in catalog["findings"]:
        if f["title"] not in old_findings:
            drift.append(f"new finding [{f['severity']}] {f['component']}: {f['title']}")

    # Stale app pages on disk: a namespace that no longer has services but
    # still has a page means the wiki describes workloads that are gone.
    apps_dir = os.path.join(out_dir, "docs", "apps")
    if os.path.isdir(apps_dir):
        current = set(app_namespaces(catalog))
        for name in sorted(os.listdir(apps_dir)):
            if name.endswith(".md") and name[:-3] not in current:
                drift.append(f"stale page apps/{name} (namespace has no services)")

    if not drift:
        print("no drift")
        return 0
    print("drift detected:")
    for d in drift:
        print(f"  {d}")
    return 2


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out-dir", default=os.path.join(HOME, ".hermes/workspace/homelab-wiki"),
                    help="output directory for the wiki and inventory.json")
    ap.add_argument("--json-only", action="store_true", help="write only inventory.json")
    ap.add_argument("--check", action="store_true",
                    help="compare against the stored inventory and report drift; write nothing")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    started = time.time()
    preflight()
    catalog = build_catalog()
    elapsed = round(time.time() - started, 1)

    if args.check:
        return do_check(catalog, args.out_dir)

    if args.json_only:
        os.makedirs(args.out_dir, exist_ok=True)
        path = os.path.join(args.out_dir, "inventory.json")
        with open(path, "w") as fh:
            json.dump(catalog, fh, indent=2)
        if not args.quiet:
            print(f"wrote {path} in {elapsed}s")
        return 0

    written, removed_pages = render_all(catalog, args.out_dir)
    if not args.quiet:
        print(f"wrote {len(written)} files to {args.out_dir} in {elapsed}s")
        for w in written:
            print(f"  {w}")
        for r in removed_pages:
            print(f"  removed {r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
