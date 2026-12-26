#!/bin/bash
# Starts one part of the platform on Vercel (vercel.json, docs/deployment.md). Everything in a
# Vercel project gets all of its variables, so this keeps only the ones the part may have: the
# refund agent, for one, must never hold a provider key.
set -euo pipefail

allowed=" PATH HOME LANG PORT PYTHONUNBUFFERED PYTHONDONTWRITEBYTECODE TOMATO_DATABASE_URL TOMATO_REDIS_URL "
case "${1:-}" in
  gateway) allowed+="GROQ_API_KEY GEMINI_API_KEY " ;;
  control) allowed+="TOMATO_ADMIN_TOKEN TOMATO_GATEWAY_URL TOMATO_REFUND_AGENT_URL " ;;
  refund_agent) allowed+="TOMATO_REFUND_API_KEY TOMATO_REFUND_GATEWAY_URL " ;;
  workers) allowed+="TOMATO_EVAL_GATEWAY_URL " ;;
  *) echo "usage: vercel.sh gateway|control|refund_agent|workers" >&2; exit 2 ;;
esac
for name in $(compgen -e); do
  [[ $allowed == *" $name "* ]] || unset "$name"
done

# The evaluator deployment: anyone can make a team that lasts 24 hours, without signing in. All
# those teams together can spend this much a month.
export TOMATO_ENV=evaluator TOMATO_PROVIDER_MODE=real TOMATO_EVAL_ENABLED=true
export TOMATO_EVAL_MONTHLY_BUDGET_INR=200
export TOMATO_BIND_HOST=0.0.0.0 TOMATO_PORT="${PORT:-80}"
# Several copies of a service can run at once, and a small database allows few connections.
export TOMATO_DATABASE_CONNECTIONS=5
# The database is reached over the internet: encrypted, and only with a valid certificate.
export PGSSLMODE=verify-full PGSSLROOTCERT=/etc/ssl/certs/ca-certificates.crt
# Vercel adds its own certificate for calls between services to this same list.
export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt

if [[ $1 == gateway ]]; then
  # Vercel pauses the process when its last request ends.
  export TOMATO_FINISH_BEFORE_REPLY=true
  # A paused gateway misses the notice that a key was revoked, so it reads each key afresh.
  export TOMATO_CONFIG_CACHE_TTL_SECONDS=0
  # Shadow calls start after the reply, so they would be cut off half way. Off.
  export TOMATO_SHADOW_QUEUE_SIZE=0
  # Vercel ends a request after 300 seconds. This leaves time to settle its cost.
  export TOMATO_REQUEST_DEADLINE_SECONDS=270
fi
if [[ $1 != workers ]]; then exec python -m "apps.$1"; fi

# Both workers in one daemon, because the free plan counts memory by the hour. If one stops, so
# does the other, and Vercel starts the daemon again.
TOMATO_PORT=8001 python -m apps.trace_worker &
TOMATO_PORT=8002 python -m apps.eval_worker &
stop() { kill $(jobs -p) 2>/dev/null || true; }
trap stop TERM INT
wait -n || true
stop
wait || true
exit 1
