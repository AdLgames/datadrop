#!/usr/bin/env bash
# Fetch a DIRECT Neon connection string for a role via the Neon API and export it
# to later steps of a GitHub Actions job as $2, masked in all logs.
#   scripts/neon_url.sh <role> <ENV_VAR_NAME>
# Needs NEON_API_KEY (secret) and NEON_PROJECT_ID; branch from NEON_BRANCH (default production).
set -euo pipefail
role="$1"; var="$2"
[[ "$var" =~ ^[A-Z_][A-Z0-9_]*$ ]] || { echo "::error::bad variable name"; exit 1; }
: "${NEON_API_KEY:?NEON_API_KEY secret is not set (Neon Console > Integrations > GitHub)}"
: "${NEON_PROJECT_ID:?NEON_PROJECT_ID is not set}"
url=$(npx -y neon@latest connection-string "${NEON_BRANCH:-production}" \
        --project-id "$NEON_PROJECT_ID" --role-name "$role")
pw=$(python3 -c 'import re,sys; m=re.match(r"^[a-z]+://[^:@/]+:([^@]+)@", sys.argv[1]); print(m.group(1) if m else "")' "$url")
[ -n "$pw" ] && echo "::add-mask::$pw"
echo "::add-mask::$url"
case "$url" in
  postgres://*|postgresql://*) ;;
  *) echo "::error::Neon did not return a connection string for role $role"; exit 1 ;;
esac
case "$url" in *-pooler.*) echo "::error::got a pooled URL; expected direct"; exit 1 ;; esac
echo "${var}=${url}" >> "$GITHUB_ENV"
echo "resolved a direct connection for role ${role} into ${var}"
