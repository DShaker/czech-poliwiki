#!/usr/bin/with-contenv bashio
# shellcheck shell=bash
# One run: fetch senat.cz with the czech-poliwiki Senate ingest from this
# (home) network, then force-push the resulting archive to the senate-data
# branch. The publish workflow replays that archive while senat.cz rejects
# GitHub Actions. Notifies Home Assistant when anything fails.
set -uo pipefail

REPO=$(bashio::config 'repository')
BRANCH=$(bashio::config 'branch')
CODE_REF=$(bashio::config 'code_ref')
TOKEN=$(bashio::config 'github_token')
NOTIFY=""
if bashio::config.has_value 'notify_service'; then
  NOTIFY=$(bashio::config 'notify_service')
fi

NOTIFICATION_ID=poliwiki_senate_fetch
WORK=/tmp/poliwiki
STEP_LOG=/tmp/step.log
# The archive must cover at least this many senat.cz pages (a full term is
# several hundred: senator lists, RSS feeds and profiles).
MIN_FILES=100

ha_service() {  # domain/service json
  curl -fsS -X POST \
    -H "Authorization: Bearer ${SUPERVISOR_TOKEN}" \
    -H "Content-Type: application/json" \
    -d "$2" "http://supervisor/core/api/services/$1" >/dev/null \
    || bashio::log.warning "Could not call $1"
}

fail() {
  local msg=$1
  bashio::log.error "${msg}"
  ha_service persistent_notification/create "$(jq -n --arg m "${msg}" --arg id "${NOTIFICATION_ID}" \
    '{title: "PoliWiki: Senate fetch failed", message: ($m + "\n\nSee the app log for details."), notification_id: $id}')"
  if [ -n "${NOTIFY}" ]; then
    ha_service "${NOTIFY/./\/}" "$(jq -n --arg m "${msg}" '{title: "PoliWiki: Senate fetch failed", message: $m}')"
  fi
  exit 1
}

step() {  # description command...; streams output to the app log
  local name=$1; shift
  bashio::log.info "${name}"
  "$@" 2>&1 | tee "${STEP_LOG}"
  local rc=${PIPESTATUS[0]}
  if [ "${rc}" -ne 0 ]; then
    fail "${name} failed (exit ${rc}): $(tail -n 1 "${STEP_LOG}" | cut -c1-300)"
  fi
}

[ -n "${TOKEN}" ] || fail "No GitHub token set in the app configuration."

rm -rf "${WORK}" && mkdir -p "${WORK}/src" "${WORK}/data/raw/psp" "${WORK}/data/senat-archive"
cd "${WORK}" || fail "Cannot create ${WORK}"

# Current pipeline code, so this app does not need updating when the ingest changes.
step "Downloading czech-poliwiki (${CODE_REF})" bash -c \
  "curl -fsSL 'https://codeload.github.com/${REPO}/tar.gz/${CODE_REF}' | tar -xz -C src --strip-components=1"

# Identities and birth dates come from psp.cz poslanci.zip (raw-data branch).
step "Downloading poslanci.zip" \
  curl -fsSL -o data/raw/psp/poslanci.zip "https://raw.githubusercontent.com/${REPO}/raw-data/psp/poslanci.zip"

# Previous archive: pages that no longer change are reused instead of fetched again.
if curl -fsSL "https://codeload.github.com/${REPO}/tar.gz/refs/heads/${BRANCH}" -o prev.tar.gz 2>/dev/null; then
  tar -xzf prev.tar.gz -C data/senat-archive --strip-components=1 && rm -f prev.tar.gz
  bashio::log.info "Seeded with the archive fetched $(cat data/senat-archive/FETCHED_AT 2>/dev/null || echo '?')"
else
  bashio::log.info "No ${BRANCH} branch yet: full fetch"
fi

step "Fetching senat.cz (about 1 request per second)" \
  env PYTHONPATH="${WORK}/src" python3 -m poliwiki --db "${WORK}/senat.sqlite" senat --psp-raw data/raw/psp
SUMMARY=$(grep -o 'Senát [0-9]*: .*' "${STEP_LOG}" | tail -n 1)

# The ingest only replaces the archive after a complete run, so a fresh
# FETCHED_AT means every page was read.
TODAY=$(date +%Y-%m-%d)
FETCHED=$(head -c 10 data/senat-archive/FETCHED_AT 2>/dev/null || true)
[ "${FETCHED}" = "${TODAY}" ] || fail "The ingest finished but the archive is dated '${FETCHED}', not ${TODAY}."
# shellcheck disable=SC2010  # names are SHA-1 hex digests written by the ingest
COUNT=$(ls data/senat-archive | grep -cE '^[0-9a-f]{40}$')
[ "${COUNT}" -ge "${MIN_FILES}" ] || fail "Only ${COUNT} senat.cz pages in the archive (expected at least ${MIN_FILES})."

cd data/senat-archive || fail "Archive directory missing"
cat > README.md <<EOF
senat.cz responses fetched from a home network by the Home Assistant app in
ha-apps/senate_fetch on ${TODAY}. The publish workflow replays them with
\`python -m poliwiki senat --offline\` while senat.cz rejects GitHub Actions.
Files are named by the SHA-1 of the URL. This branch is force-pushed daily.
EOF
step "Committing the archive" bash -c "git init -q -b '${BRANCH}' && git add -A && git \
  -c user.name='PoliWiki HA Senate fetch' -c user.email=poliwiki-ha@users.noreply.github.com \
  commit -q -m 'senat.cz archive fetched ${TODAY} from home network (${COUNT} pages)'"
AUTH=$(printf 'x-access-token:%s' "${TOKEN}" | base64 | tr -d '\n')
step "Pushing to ${REPO} ${BRANCH}" \
  git -c "http.extraHeader=Authorization: Basic ${AUTH}" push -q -f "https://github.com/${REPO}.git" "HEAD:refs/heads/${BRANCH}"

ha_service persistent_notification/dismiss "$(jq -n --arg id "${NOTIFICATION_ID}" '{notification_id: $id}')"
bashio::log.info "Done: ${COUNT} pages pushed to ${BRANCH}. ${SUMMARY}"
