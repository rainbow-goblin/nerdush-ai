#!/usr/bin/env bash
set -euo pipefail

REDIS_CONTAINER="${REDIS_CONTAINER:-redis-stack}"
VECTOR_DB="${VECTOR_DB:-0}"
SESSION_DB="${SESSION_DB:-2}"

redis() {
  docker exec "$REDIS_CONTAINER" redis-cli "$@"
}

echo "Dropping legacy Nerdush routing indexes from Redis DB ${VECTOR_DB}..."
while IFS= read -r index; do
  [[ -n "$index" ]] || continue
  case "$index" in
    idx:nerdush:routing:*)
      echo "  FT.DROPINDEX $index DD"
      redis -n "$VECTOR_DB" FT.DROPINDEX "$index" DD >/dev/null
      ;;
  esac
done < <(redis -n "$VECTOR_DB" --raw FT._LIST)

for pattern in \
  'nerdush:routing-example:*' \
  'nerdush:routing-sample-reply:*' \
  'nerdush:routing-sample-origin:*'
do
  echo "Deleting leftover keys matching $pattern"
  while IFS= read -r key; do
    [[ -n "$key" ]] || continue
    redis -n "$VECTOR_DB" DEL "$key" >/dev/null
  done < <(redis -n "$VECTOR_DB" --raw --scan --pattern "$pattern")
done

echo "Removing obsolete route/style metadata fields from session hashes in DB ${SESSION_DB}..."
while IFS= read -r key; do
  [[ -n "$key" ]] || continue
  redis -n "$SESSION_DB" HDEL "$key" \
    route_override style_override \
    last_route last_style last_routing_source last_routing_confidence last_routing_reason \
    >/dev/null
done < <(redis -n "$SESSION_DB" --raw --scan --pattern 'nerdush:session:*:meta')

echo "Legacy classifier/routing Redis state removed."
