#!/usr/bin/env bash
# Rotate ONE Cloudflare tunnel secret in place, correctly.
#
# Rotating a tunnel secret is a three-way swap: the credential on
# Cloudflare's side, the Secret in the cluster namespace, and the
# SOPS-encrypted manifest in git. If any one of the three is left
# behind, the connectors fail to authenticate and the hostname goes
# dark. This script does all three, then restarts the connectors and
# verifies the tunnel comes back up.
#
# It rotates ONE tunnel per invocation, and refuses to run if that
# tunnel is shared with another namespace. A Cloudflare tunnel has
# exactly one remote configuration, so a tunnel shared by several
# namespaces can only serve one of them correctly - the others break.
# That mistake was made once already (three namespaces were pointed at
# a single tunnel named "homarr"), which is why the guard below exists.
#
# Usage:
#   rotate-tunnel.sh <namespace> [--dry-run] [--no-commit]
#
# Examples:
#   rotate-tunnel.sh audiobookshelf --dry-run
#   rotate-tunnel.sh audiobookshelf
#
# Requirements:
#   - kubectl context pointing at the cluster
#   - ~/.hermes/credentials/cloudflare.txt with CLOUDFLARE_API_TOKEN (an
#     ACCOUNT-scoped token, cfat_) and ACCOUNT_ID
#   - sops + an age identity able to decrypt this repo's secrets
#   - a clean git worktree in the repo

set -uo pipefail

REPO="${REPO:-$HOME/homelab}"
CRED_FILE="${CRED_FILE:-$HOME/.hermes/credentials/cloudflare.txt}"
API="https://api.cloudflare.com/client/v4"

NS=""
DRY_RUN=0
COMMIT=1

for arg in "$@"; do
  case "$arg" in
    --dry-run)   DRY_RUN=1 ;;
    --no-commit) COMMIT=0 ;;
    -*) echo "unknown flag: $arg" >&2; exit 64 ;;
    *)  NS="$arg" ;;
  esac
done

if [ -z "$NS" ]; then
  echo "usage: $0 <namespace> [--dry-run] [--no-commit]" >&2
  exit 64
fi

say()  { printf '%s\n' "$*"; }
step() { say ""; say "########## $* ##########"; }
die()  { say "FATAL: $*" >&2; exit 1; }

fp() { printf '%s' "$1" | shasum -a 256 | cut -c1-12; }

# ---------------------------------------------------------------- preflight
step "0. pre-flight"

command -v kubectl >/dev/null || die "kubectl not found"
command -v sops     >/dev/null || die "sops not found"
[ -f "$CRED_FILE" ] || die "missing credential file $CRED_FILE"

TOKEN="$(grep '^CLOUDFLARE_API_TOKEN=' "$CRED_FILE" | head -1 | cut -d= -f2-)"
ACCT="$(grep '^ACCOUNT_ID=' "$CRED_FILE" | head -1 | cut -d= -f2-)"
[ -n "$TOKEN" ] || die "CLOUDFLARE_API_TOKEN not found in $CRED_FILE"
[ -n "$ACCT" ]  || die "ACCOUNT_ID not found in $CRED_FILE"

# The credential must be ACCOUNT scoped. A zone-scoped token (cfut_) cannot
# read or mutate tunnels, which is a common way this script silently fails.
case "$TOKEN" in
  cfat_*) ;;
  *) die "credential is not an account token (expected cfat_..., got ${TOKEN%%_*}_...)" ;;
esac

SECRET_FILE="apps/staging/$NS/secret.yaml"
[ -f "$REPO/$SECRET_FILE" ] || die "no repo secret at $REPO/$SECRET_FILE"

say "  namespace   : $NS"
say "  repo secret : $SECRET_FILE"
say "  dry run     : $([ "$DRY_RUN" = 1 ] && echo yes || echo no)"

# Read the live credential to learn which tunnel this namespace uses. The
# namespace is the source of truth for the tunnel ID - never hardcode it.
LIVE_JSON="$(kubectl -n "$NS" get secret tunnel-credentials \
  -o jsonpath='{.data.credentials\.json}' 2>/dev/null | base64 -d)"
[ -n "$LIVE_JSON" ] || die "namespace $NS has no tunnel-credentials secret"

TID="$(printf '%s' "$LIVE_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["TunnelID"])')"
OLD_SECRET="$(printf '%s' "$LIVE_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["TunnelSecret"])')"
[ -n "$TID" ] || die "could not read TunnelID from the live secret"

say "  tunnel id   : $TID (from the live secret, not hardcoded)"
say "  old secret  : $(fp "$OLD_SECRET")"

# The guard. A tunnel shared between namespaces cannot work: Cloudflare
# holds one remote config per tunnel, and each namespace runs its own
# connector with its own credentials. Refuse rather than break two
# namespaces to fix one.
SHARED="$(for other in $(kubectl get ns -o jsonpath='{range .items[*]}{.metadata.name}{" "}{end}'); do
  [ "$other" = "$NS" ] && continue
  j="$(kubectl -n "$other" get secret tunnel-credentials \
        -o jsonpath='{.data.credentials\.json}' 2>/dev/null | base64 -d)"
  [ -z "$j" ] && continue
  t="$(printf '%s' "$j" | python3 -c 'import json,sys
try: print(json.load(sys.stdin)["TunnelID"])
except Exception: print("")' 2>/dev/null)"
  [ "$t" = "$TID" ] && echo "$other"
done | tr '\n' ' ' | sed 's/ $//')"

if [ -n "$SHARED" ]; then
  say ""
  say "  REFUSING: tunnel $TID is also used by: $SHARED"
  say "  A tunnel serves exactly one remote configuration. Splitting it means"
  say "  creating a dedicated tunnel per namespace and repointing DNS - not"
  say "  rotating a shared secret. See the homelab-tunnel-debugging skill."
  exit 1
fi
say "  shared      : no (this tunnel belongs to $NS alone)"

# The tunnel name on Cloudflare, for reporting only.
TUNNEL_NAME="$(curl -s --max-time 30 -H "Authorization: Bearer $TOKEN" \
  "$API/accounts/$ACCT/cfd_tunnel/$TID" \
  | python3 -c 'import json,sys
try: print((json.load(sys.stdin).get("result") or {}).get("name",""))
except Exception: print("")')"
say "  tunnel name : ${TUNNEL_NAME:-<unknown>}"

# ------------------------------------------------------- generate new secret
step "1. generate the new tunnel secret"

NEW_SECRET="$(head -c 32 /dev/urandom | base64)"
say "  new secret  : $(fp "$NEW_SECRET")"

if [ "$DRY_RUN" = 1 ]; then
  step "2. DRY RUN - stopping before any change"
  say "  would rotate tunnel $TID ($TUNNEL_NAME) for namespace $NS"
  say "  would update: Cloudflare secret, $NS/tunnel-credentials, $SECRET_FILE"
  exit 0
fi

# ---------------------------------------------------- Cloudflare side
step "2. rotate the secret on Cloudflare (tunnel id and DNS preserved)"

RESP="$(curl -s --max-time 30 -X PATCH \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  "$API/accounts/$ACCT/cfd_tunnel/$TID" \
  -d "{\"tunnel_secret\":\"$NEW_SECRET\"}")"

OK="$(printf '%s' "$RESP" | python3 -c 'import json,sys
try: print(json.load(sys.stdin).get("success"))
except Exception: print("False")')"
if [ "$OK" != "True" ]; then
  say "  response: $(printf '%s' "$RESP" | head -c 400)"
  die "Cloudflare refused the rotation - nothing else was changed"
fi
say "  Cloudflare secret rotated (tunnel id unchanged)"

GOT="$(curl -s --max-time 30 -H "Authorization: Bearer $TOKEN" \
  "$API/accounts/$ACCT/cfd_tunnel/$TID" \
  | python3 -c 'import json,sys
try: print((json.load(sys.stdin).get("result") or {}).get("tunnel_secret",""))
except Exception: print("")')"
if [ "$GOT" != "$NEW_SECRET" ]; then
  die "Cloudflare did not store the new secret - aborting before touching the cluster"
fi
say "  verified on Cloudflare: $(fp "$GOT")"

# ------------------------------------------------------- cluster side
step "3. write the new credential into namespace $NS"

# Preserve the exact byte layout of the existing credential, swapping only
# the secret value. Credentials carry fields (AccountTag, Endpoint) that
# cloudflared needs; rebuilding the JSON by hand is how they get lost.
printf '%s' "$LIVE_JSON" | OLD="$OLD_SECRET" NEW="$NEW_SECRET" python3 -c '
import os, sys
s = sys.stdin.read()
old, new = os.environ["OLD"], os.environ["NEW"]
assert old in s, "old secret not found in credential"
sys.stdout.write(s.replace(old, new))
' > /tmp/rotate-cred.json

kubectl -n "$NS" create secret generic tunnel-credentials \
  --from-file=credentials.json=/tmp/rotate-cred.json \
  --dry-run=client -o yaml | kubectl apply -f - >/dev/null
rm -f /tmp/rotate-cred.json
say "  $NS/tunnel-credentials updated"

# ------------------------------------------------------------- git side
step "4. update the encrypted manifest in git"

# Build the plaintext Secret in the same shape as the current file, with only
# the secret value replaced. Credentials carry fields (AccountTag, Endpoint)
# that cloudflared needs - rebuilding the JSON by hand is how they get lost.
REPO_SECRET="$(NEW_SECRET="$NEW_SECRET" python3 - "$REPO/$SECRET_FILE" <<'PY'
import base64, json, os, sys
d = json.load(open(sys.argv[1]))
for k, v in list(d.get("data", {}).items()):
    if k.endswith("credentials.json"):
        c = json.loads(base64.b64decode(v))
        c["TunnelSecret"] = os.environ["NEW_SECRET"]
        d["data"][k] = base64.b64encode(
            json.dumps(c, separators=(",", ":")).encode()).decode()
print(json.dumps(d, indent=2))
PY
)"

# Encrypt the plaintext and verify the round trip BEFORE replacing the file
# in git. sops must run from the repo root so it picks up .sops.yaml and
# therefore encrypts to the same age recipients as the committed file.
ENCRYPTED="$(printf '%s\n' "$REPO_SECRET" | (cd "$REPO" && sops --encrypt --output-type yaml /dev/stdin 2>/tmp/rotate-sops.err))"
if [ -z "$ENCRYPTED" ]; then
  say "  sops error: $(head -c 300 /tmp/rotate-sops.err 2>/dev/null)"
  die "sops encryption failed - the repo file was NOT changed"
fi
rm -f /tmp/rotate-sops.err

RT="$(printf '%s' "$ENCRYPTED" | sops -d /dev/stdin 2>/dev/null | python3 -c 'import json,sys,base64
d=json.load(sys.stdin)
for k,v in d.get("data",{}).items():
    if k.endswith("credentials.json"):
        print(json.loads(base64.b64decode(v))["TunnelSecret"])' 2>/dev/null)"
if [ "$RT" != "$NEW_SECRET" ]; then
  die "round-trip check failed - the repo file was NOT changed"
fi
say "  round-trip verified: $(fp "$RT")"

printf '%s\n' "$ENCRYPTED" > "$REPO/$SECRET_FILE"
say "  $SECRET_FILE re-encrypted"

if [ "$COMMIT" = 1 ]; then
  step "5. commit and push"
  git -C "$REPO" add "$SECRET_FILE"
  git -C "$REPO" commit -q -m "chore($NS): rotate Cloudflare tunnel secret

Rotated the tunnel secret for the $NS namespace in place. The tunnel id
and every DNS record are unchanged - only the shared secret between
Cloudflare and the cluster is replaced.

Co-Authored-By: Claude Opus 4.8 (1M context) <noreply@anthropic.com>"
  git -C "$REPO" push origin main
  say "  committed and pushed"
else
  step "5. commit skipped (--no-commit)"
fi

# ----------------------------------------------------------- restart + verify
step "6. restart the connectors so they re-authenticate"

kubectl -n "$NS" rollout restart deployment/cloudflared >/dev/null 2>&1
kubectl -n "$NS" rollout status deployment/cloudflared --timeout=180s >/dev/null 2>&1 \
  && say "  $NS/cloudflared ready" \
  || say "  WARNING: $NS/cloudflared did not become ready - check the logs"

step "7. verify the tunnel is healthy"

sleep 10
curl -s --max-time 30 -H "Authorization: Bearer $TOKEN" \
  "$API/accounts/$ACCT/cfd_tunnel/$TID" | python3 -c '
import json, sys
r = (json.load(sys.stdin).get("result") or {})
print("  tunnel   :", r.get("name"), r.get("id"))
print("  status   :", r.get("status"))
'
curl -s --max-time 30 -H "Authorization: Bearer $TOKEN" \
  "$API/accounts/$ACCT/cfd_tunnel/$TID/connections" | python3 -c '
import json, sys
c = json.load(sys.stdin).get("result") or []
print("  active connections:", len(c))
'

kubectl -n "$NS" get pods -l app=cloudflared \
  -o custom-columns="NAME:.metadata.name,READY:.status.containerStatuses[0].ready,RESTARTS:.status.containerStatuses[0].restartCount" \
  2>/dev/null | sed 's/^/  /'

say ""
say "########## rotation complete ##########"
