#!/usr/bin/env bash
# Imports downloads that an arr blocked only because the indexer matched them by ID.
set -uo pipefail

BLOCK_PATTERN='release was matched to (movie|series) by ID'
MIN_RUNTIME_PERCENT=75
MAX_RUNTIME_PERCENT=125
failures=0

api() {
  local path=$1
  shift
  curl -fsS --max-time 60 -K <(printf 'header = "X-Api-Key: %s"\n' "$api_key") \
    -H 'Content-Type: application/json' "$@" "$base_url/api/v3/$path"
}

skip() { echo "[$app] skip | $1 | $title"; }

# Damaged files can keep a valid header, so decode near the start, middle and end.
video_plays() {
  local file=$1 duration=$2 percent start
  for percent in 10 50 90; do
    start=$((duration * percent / 100))
    # ffprobe falls back to earlier frames when it cannot read the requested position.
    timeout 120 ffprobe -v quiet -select_streams v:0 -read_intervals "${start}%+15" \
      -show_entries frame=best_effort_timestamp_time -of default=nw=1:nk=1 "$file" </dev/null |
      awk -v start="$start" '$1 + 0 >= start { found = 1 } END { exit !found }' || return 1
  done
}

process_download() {
  local download=$1 title id content_ids candidates file runtime duration percent payload
  title=$(jq -r .title <<<"$download")
  id=$(jq -r .downloadId <<<"$download")
  content_ids=$(jq -c .contentIds <<<"$download")

  candidates=$(api "manualimport?downloadId=$id&filterExistingFiles=false") || { skip "could not list files"; return 1; }

  if ! jq -e --argjson ids "$content_ids" --arg kind "$kind" '
      length > 0 and all(.[];
        (if $kind == "movie" then [.movie.id // -1] else [.episodes[]?.id] end) as $found |
        (.rejections | length) == 0 and ($found | length) > 0 and ($found - $ids) == [])' <<<"$candidates" >/dev/null; then
    skip "files have objections or belong to something else"
    return 0
  fi

  while IFS=$'\t' read -r runtime file; do
    duration=$(timeout 60 ffprobe -v quiet -show_entries format=duration -of default=nw=1:nk=1 "$file" </dev/null)
    duration=${duration%.*}
    [[ $duration =~ ^[0-9]+$ ]] && ((duration > 0)) || { skip "unreadable video"; return 0; }
    ((runtime > 0)) || { skip "expected runtime unknown"; return 0; }
    percent=$((duration * 100 / (runtime * 60)))
    ((percent >= MIN_RUNTIME_PERCENT && percent <= MAX_RUNTIME_PERCENT)) || { skip "length is ${percent}% of expected"; return 0; }
    video_plays "$file" "$duration" || { skip "video does not decode"; return 0; }
  done < <(jq -r --arg kind "$kind" '.[] |
    [(if $kind == "movie" then .movie.runtime else ([.episodes[].runtime] | if any(. == null or . == 0) then 0 else add end) end) // 0, .path] |
    map(tostring) | join("\t")' <<<"$candidates")

  payload=$(jq -c --arg id "$id" --arg kind "$kind" '{name: "ManualImport", importMode: "auto", files: [.[] |
    {path, folderName, releaseGroup, quality, languages, indexerFlags, downloadId: $id} +
    (if $kind == "movie" then {movieId: .movie.id}
     else {seriesId: .series.id, episodeIds: [.episodes[].id], releaseType} end)]}' <<<"$candidates")

  if [[ ${DRY_RUN:-false} == true ]]; then
    echo "[$app] would import | $title"
    return 0
  fi
  api command -X POST --data "$payload" >/dev/null || { skip "import request failed"; return 1; }
  echo "[$app] import requested | $title"
}

process_app() {
  local queue busy download
  app=$1 kind=$2 api_key=$3
  base_url=${BASE_URL_OVERRIDE:-http://$app.media.svc.cluster.local}

  busy=$(api command | jq '[.[] | select(.name == "ManualImport" and (.status == "queued" or .status == "started"))] | length') ||
    { echo "[$app] unreachable"; return 1; }
  ((busy == 0)) || { echo "[$app] an import is already running"; return 0; }

  queue=$(api 'queue?pageSize=1000') || { echo "[$app] unreachable"; return 1; }
  while IFS= read -r download; do
    process_download "$download" || failures=$((failures + 1))
  done < <(jq -c --arg pattern "$BLOCK_PATTERN" --arg kind "$kind" '
    .records | map(select(.downloadId)) | group_by(.downloadId)[] |
    [.[].statusMessages[]?] as $status |
    select(all(.[]; .trackedDownloadState == "importBlocked")) |
    select(($status | length) > 0 and all($status[];
      ((.messages // []) | length) > 0 and all(.messages[]; test($pattern)))) |
    {downloadId: .[0].downloadId, title: .[0].title,
     contentIds: (map(if $kind == "movie" then .movieId else .episodeId end) | map(select(.)) | unique)}' <<<"$queue")
}

process_app sonarr series "$SONARR_API_KEY" || failures=$((failures + 1))
process_app sonarr-4k series "$SONARR_4K_API_KEY" || failures=$((failures + 1))
process_app radarr movie "$RADARR_API_KEY" || failures=$((failures + 1))
process_app radarr-4k movie "$RADARR_4K_API_KEY" || failures=$((failures + 1))

echo "done | $failures failure(s)"
((failures == 0))
