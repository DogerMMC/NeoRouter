#!/usr/bin/env bash
set -Eeuo pipefail
umask 022

ROOT="${NEOROUTER_ROOT:-/opt/neorouter}"
STATE_DIR="${NEOROUTER_UPDATE_STATE_DIR:-/var/lib/neorouter-updater}"
REPO="${NEOROUTER_GITHUB_REPO:?set NEOROUTER_GITHUB_REPO=owner/repository}"
REF="${NEOROUTER_PRODUCTION_REF:-production}"
API_URL="${NEOROUTER_GITHUB_API_URL:-https://api.github.com}"
TOKEN_FILE="${NEOROUTER_RELEASE_TOKEN_FILE:-/etc/neorouter/github-release-token}"
SMOKE_BASE_URL="${NEOROUTER_SMOKE_BASE_URL:-http://127.0.0.1:8000}"
FRONTEND_URL="${NEOROUTER_FRONTEND_SMOKE_URL:-$SMOKE_BASE_URL}"
SMOKE_KEY="${NEOROUTER_SMOKE_KEY:?set a dedicated NeoRouter smoke Key}"
KEEP_RELEASES="${NEOROUTER_KEEP_RELEASES:-3}"
RETRY_DELAY="${NEOROUTER_UPDATE_RETRY_SECONDS:-300}"
SHA_RE='^[0-9a-f]{40}$'
DIGEST_RE='^[0-9a-f]{64}$'
[[ "$REPO" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ && "$REF" =~ ^[A-Za-z0-9._/-]+$ && "$KEEP_RELEASES" =~ ^[0-9]{1,3}$ && "$RETRY_DELAY" =~ ^[0-9]{1,6}$ ]] || { echo 'invalid updater configuration' >&2; exit 1; }
KEEP_RELEASES=$((10#$KEEP_RELEASES))
[[ "$SMOKE_KEY" =~ ^[A-Za-z0-9_.-]+$ ]] || { echo 'invalid smoke credential format' >&2; exit 1; }

mkdir -p "$STATE_DIR" "$ROOT/releases"
ROOT="$(realpath "$ROOT")"
exec 9>"$STATE_DIR/update.lock"
flock -n 9 || { echo 'update already running' >&2; exit 0; }
active="$STATE_DIR/active"
pending="$STATE_DIR/pending"
failed="$STATE_DIR/failed"
http=(--disable --fail --silent --show-error --connect-timeout 5 --max-time 10)
github=(--proto '=https' --proto-redir '=https' -H 'X-GitHub-Api-Version: 2022-11-28')
auth=()
if [[ -f "$TOKEN_FILE" ]]; then
  token="$(<"$TOKEN_FILE")"
  [[ "$token" =~ ^[A-Za-z0-9_./-]+$ ]] || { echo 'invalid release token file' >&2; exit 1; }
  # Feed curl the credential via stdin instead of exposing it in process arguments.
  auth=(--config -)
fi
gh_request() {
  local accept="$1"; shift
  printf 'header = "Authorization: Bearer %s"\n' "${token:-}" | \
    curl "${http[@]}" --max-time 120 "${github[@]}" "${auth[@]}" -H "Accept: $accept" "$@"
}
service() { sudo -n /usr/bin/systemctl "$@"; }
atomic_write() {
  local path="$1" value="$2" tmp
  tmp="$(mktemp "${path}.XXXXXX")"
  printf '%s\n' "$value" >"$tmp"
  chmod 0644 "$tmp"
  mv -Tf -- "$tmp" "$path"
}
point() {
  # Staging and destination share a filesystem, so rename replaces the link atomically.
  local path="$1" target="$2"
  rm -f -- "${path}.next"
  ln -s -- "$target" "${path}.next"
  mv -Tf -- "${path}.next" "$path"
}
read_current() {
  local target
  if [[ ! -e "$ROOT/current" && ! -L "$ROOT/current" ]]; then echo '-'; return; fi
  target="$(readlink -f -- "$ROOT/current")" || return 1
  [[ "$target" == "$ROOT/releases/"* && "${target##*/}" =~ $SHA_RE && -d "$target" ]] || return 1
  printf '%s\n' "${target##*/}"
}
json_probe() {
  local path="$1" field="$2" value="$3" sha="$4" response
  response="$(curl "${http[@]}" "$SMOKE_BASE_URL$path" 2>/dev/null)" || return 1
  python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(not(d.get(sys.argv[1])==sys.argv[2] and d.get("build_sha")==sys.argv[3]))' \
    "$field" "$value" "$sha" <<<"$response"
}
wait_probe() {
  local try
  for ((try=0; try<15; try++)); do
    json_probe "$@" && return 0
    sleep 2
  done
  return 1
}
rollback_pending() {
  local sha digest prior phase marker current
  read -r sha digest prior phase <"$pending" || return 1
  [[ "$sha" =~ $SHA_RE && "$digest" =~ $DIGEST_RE && ( "$prior" == '-' || "$prior" =~ $SHA_RE ) && ( "$phase" == 'prepare' || "$phase" == 'migrate' || "$phase" == 'switch' ) ]] || {
    echo 'invalid pending transaction; operator intervention required' >&2; return 1;
  }
  current="$(read_current)" || return 1
  [[ "$current" == "$prior" || "$current" == "$sha" ]] || { echo 'current changed outside updater; inspect pending transaction' >&2; return 1; }
  marker="$ROOT/releases/$sha/backend/deploy/worker-claim-enabled"
  if [[ -f "$active" && "$(<"$active")" == "$sha $digest" && "$current" == "$sha" ]]; then
    # A previous process committed before finishing its final cleanup.
    atomic_write "$marker" 1 || return 1
  else
    if [[ "$phase" == 'migrate' ]]; then
      service stop neorouter-migrate.service || return 1
    elif [[ "$phase" == 'switch' ]]; then
      echo "restoring previous release ($prior)" >&2
      service stop neorouter-worker.service || return 1
      if [[ "$prior" == '-' ]]; then
        service stop neorouter-api.service || return 1
        rm -f -- "$ROOT/current" || return 1
      else
        point "$ROOT/current" "$ROOT/releases/$prior" || return 1
        service restart neorouter-api.service || return 1
        service start neorouter-worker.service || return 1
        wait_probe /health/ready status ready "$prior" || return 1
        wait_probe /health/worker status ready "$prior" || return 1
      fi
    fi
    [[ "$sha" != "$prior" ]] || return 1
    rm -rf -- "$ROOT/releases/$sha" || return 1
    atomic_write "$failed" "$sha $digest $(date +%s)" || return 1
  fi
  rm -f -- "$ROOT/migration" "$pending"
}

# A interrupted activation must be resolved from local state before polling GitHub.
if [[ -f "$pending" ]]; then
  rollback_pending || { echo 'previous transaction could not be recovered; leaving state intact' >&2; exit 1; }
fi
current="$(read_current)" || { echo 'unexpected current link; operator intervention required' >&2; exit 1; }
if [[ "$current" == '-' ]]; then
  [[ ! -e "$active" ]] || { echo 'active record exists without current link' >&2; exit 1; }
else
  [[ -f "$active" && "$(<"$active")" =~ ^"$current "[0-9a-f]{64}$ ]] || { echo 'current and active record disagree' >&2; exit 1; }
fi
pointer_json="$(gh_request application/vnd.github+json "$API_URL/repos/$REPO/contents/RELEASE?ref=$REF")"
pointer="$(python3 -c 'import base64,json,sys; d=json.load(sys.stdin); print(base64.b64decode(d["content"]).decode().strip())' <<<"$pointer_json")"
read -r sha digest extra <<<"$pointer"
[[ "$sha" =~ $SHA_RE && "$digest" =~ $DIGEST_RE && -z "$extra" && "$pointer" == "$sha $digest" ]] || { echo 'production pointer must contain exactly a source SHA and archive SHA256' >&2; exit 1; }
if [[ "$current" == "$sha" ]]; then
  [[ "$(<"$active")" == "$pointer" ]] || { echo 'archive digest changed for active SHA' >&2; exit 1; }
  exit 0
fi
if [[ -f "$failed" ]]; then
  read -r failed_sha failed_digest failed_at <"$failed"
  if [[ "$failed_sha $failed_digest" == "$pointer" && "$failed_at" =~ ^[0-9]{1,12}$ ]] && (( $(date +%s) - 10#$failed_at < 10#$RETRY_DELAY )); then
    echo "candidate $sha is in failure backoff" >&2
    exit 0
  fi
fi

archive="neorouter-$sha.tar.gz"
release_json="$(gh_request application/vnd.github+json "$API_URL/repos/$REPO/releases/tags/neorouter-$sha")"
asset_id="$(python3 -c 'import json,sys; ids=[a["id"] for a in json.load(sys.stdin)["assets"] if a["name"]==sys.argv[1]]; assert len(ids)==1; print(ids[0])' "$archive" <<<"$release_json")"
[[ "$asset_id" =~ ^[0-9]+$ ]] || { echo 'invalid Release asset id' >&2; exit 1; }
work="$(mktemp -d)"
candidate="$ROOT/releases/$sha"
created=0
on_exit() {
  local rc=$?
  trap - EXIT INT TERM
  if [[ "$created" == 1 && -f "$pending" ]]; then
    rollback_pending || { echo 'transaction recovery incomplete; will retry next run' >&2; rc=1; }
  fi
  rm -rf -- "$work"
  exit "$rc"
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

gh_request application/octet-stream --location "$API_URL/repos/$REPO/releases/assets/$asset_id" -o "$work/$archive"
if ! printf '%s  %s\n' "$digest" "$work/$archive" | sha256sum --check --strict; then
  atomic_write "$failed" "$sha $digest $(date +%s)"
  exit 1
fi
schema() {
  python3 -c 'import json,re,sys; d=json.load(open(sys.argv[1],encoding="utf-8")); s=d["schema_revision"]; assert d["build_sha"]==sys.argv[2] and re.fullmatch(r"[A-Za-z0-9_]+",s); print(s)' "$1" "$2"
}
if [[ -e "$candidate" || -L "$candidate" ]]; then
  # Re-use a retained release only if it was previously verified and has the same digest.
  [[ -d "$candidate" && ! -L "$candidate" && -f "$candidate/archive.sha256" && "$(<"$candidate/archive.sha256")" == "$digest" ]] || { echo 'candidate directory already exists with unknown provenance' >&2; exit 1; }
fi
created=1
atomic_write "$pending" "$sha $digest $current prepare"
if [[ ! -d "$candidate" ]]; then
  mkdir "$candidate"
  python3 - "$work/$archive" "$candidate" <<'PY'
import sys, tarfile
with tarfile.open(sys.argv[1], "r:gz") as archive:
    members = archive.getmembers()
    if any(not (m.isfile() or m.isdir()) for m in members):
        raise ValueError("unsupported file type in release archive")
    archive.extractall(path=sys.argv[2], members=members, filter="data")
PY
  [[ -f "$candidate/backend/alembic.ini" && -f "$candidate/backend/requirements-release.txt" && -f "$candidate/frontend/dist/index.html" ]] || { echo 'invalid release layout' >&2; exit 1; }
  python3.12 -m venv "$candidate/.venv"
  "$candidate/.venv/bin/python" -m pip --disable-pip-version-check install --no-index --only-binary=:all: --require-hashes --find-links "$candidate/wheels" -r "$candidate/backend/requirements-release.txt"
  atomic_write "$candidate/archive.sha256" "$digest"
fi
revision="$(schema "$candidate/release.json" "$sha")"
if [[ "$current" != '-' && "$(schema "$ROOT/releases/$current/release.json" "$current")" != "$revision" ]]; then
  echo 'schema change blocked: stop timer and use the offline maintenance procedure before enabling a new schema' >&2
  exit 1
fi
mkdir -p "$candidate/backend/deploy"
atomic_write "$candidate/backend/deploy/worker-claim-enabled" 0
atomic_write "$candidate/build.env" "NEOROUTER_BUILD_SHA=$sha"
# First installation (or retry after a failed first install) initializes the DB as
# the application user, without handing DB or encryption credentials to the updater.
if [[ "$current" == '-' ]]; then
  atomic_write "$pending" "$sha $digest $current migrate"
  point "$ROOT/migration" "$candidate"
  service start neorouter-migrate.service
  rm -f -- "$ROOT/migration"
fi
atomic_write "$pending" "$sha $digest $current switch"
service stop neorouter-worker.service
point "$ROOT/current" "$candidate"
service restart neorouter-api.service
service start neorouter-worker.service
wait_probe /api/version build_sha "$sha" "$sha" || { echo 'API version probe failed' >&2; exit 1; }
json_probe /health/ready status ready "$sha" || { echo 'API readiness probe failed' >&2; exit 1; }
index="$(curl "${http[@]}" "$FRONTEND_URL/")"
[[ "$index" == *"<meta name=\"neorouter-build\" content=\"$sha\">"* ]] || { echo 'frontend build SHA probe failed' >&2; exit 1; }
models="$(printf 'header = "Authorization: Bearer %s"\n' "$SMOKE_KEY" | curl "${http[@]}" --config - "$SMOKE_BASE_URL/v1/models")"
python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(not(d.get("object")=="list" and isinstance(d.get("data"),list)))' <<<"$models"
wait_probe /health/worker status ready "$sha" || { echo 'gated worker heartbeat probe failed' >&2; exit 1; }

atomic_write "$active" "$pointer"
atomic_write "$candidate/backend/deploy/worker-claim-enabled" 1
rm -f -- "$pending" "$failed"
created=0
printf 'NeoRouter activated %s\n' "$sha"

# Retain the active and previous releases plus KEEP_RELEASES older verified releases.
kept=0
while IFS= read -r -d '' entry; do
  release="${entry#* }"
  [[ "${release##*/}" =~ $SHA_RE && -f "$release/archive.sha256" ]] || continue
  [[ "$release" == "$candidate" || "$release" == "$ROOT/releases/$current" ]] && continue
  kept=$((kept + 1))
  [[ "$kept" -le "$KEEP_RELEASES" ]] || rm -rf -- "$release"
done < <(find "$ROOT/releases" -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\0' | sort -znr)
