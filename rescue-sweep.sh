#!/bin/bash
# Librarian rescue sweep — deploys to Unraid as a User Script (every 20 min).
#
# Soulbeet's DownloadMonitor doesn't reliably trigger a beets import for every
# completed download under sustained concurrent load: fully-downloaded albums can
# sit in slskd's staging dir with no import ever attempted. This re-runs the exact
# beet import Soulbeet uses internally, via `docker exec` into the soulbeet
# container against Soulbeet's canonical library DB
# (/data/beets-libraries/music/.beets_library.db), so it uses the canonical beets
# version + config (no second beets install, no version drift, no docker.sock
# exposed to a container).
#
# Yielding to Soulbeet: Soulbeet and this sweep both write the same SQLite beets
# library DB. Before each import, inspect `docker top soulbeet -eo pid,args` for
# Soulbeet's import runner (`# Runs one beets import`) or any other
# `beet ... import` process. While one is active, poll every 10 s up to
# SWEEP_YIELD_MAX_SECONDS (or until SWEEP_MAX_MINUTES wall time is hit), then
# yield cleanly to the next run. Never start an import while Soulbeet's is active.
#
# Caps & progress: each run attempts at most SWEEP_MAX_FOLDERS (default 40)
# imports within SWEEP_MAX_MINUTES (default 15) wall time, ordered oldest mtime
# first. Recent attempts are tracked in SWEEP_STATE_FILE so folders that just
# failed or were "already in the library" aren't retried every 20 min (retry
# after SWEEP_RETRY_HOURS, default 6 h). Folders beets reports as already in the
# library are left in staging for drain-staging to clean up.
#
# Settle guard: slskd downloads files into /app/incomplete and moves each track
# into /app/downloads as it finishes, so an active album folder accumulates files
# over time. Any folder with a file modified in the last 15 minutes is skipped as
# busy so we never import an incomplete album.
#
# Install: /boot/config/plugins/user.scripts/scripts/librarian-rescue-sweep/script

DL_HOST="${DL_HOST:-/mnt/cluster/Media/slskd_downloads}"            # staging, as seen from the host
DL_CTR="${DL_CTR:-/downloads}"                                      # same dir, as seen inside soulbeet
BEETS_CFG="${BEETS_CFG:-/config/config.yaml}"                       # soulbeet's beets config (in-container)
LIB_DB="${LIB_DB:-/data/beets-libraries/music/.beets_library.db}"   # soulbeet's canonical library db (in-container)
LIB_DB_HOST="${LIB_DB_HOST:-/mnt/cache/appdata/soulbeet/data/beets-libraries/music/.beets_library.db}"
TARGET="${TARGET:-/music}"                                          # library destination (in-container)
SETTLE_MINUTES="${SETTLE_MINUTES:-15}"                              # skip folders with files modified within this window

SWEEP_MAX_FOLDERS="${SWEEP_MAX_FOLDERS:-40}"                        # max imports attempted per run
SWEEP_MAX_STAGED_MOVES="${SWEEP_MAX_STAGED_MOVES:-10}"              # max interrupted-import batches to move per run
SWEEP_MAX_MINUTES="${SWEEP_MAX_MINUTES:-15}"                        # max wall time (minutes) per run
SWEEP_RETRY_HOURS="${SWEEP_RETRY_HOURS:-6}"                         # skip folders attempted within this window
SWEEP_STATE_FILE="${SWEEP_STATE_FILE:-/mnt/cache/appdata/librarian/sweep-state.tsv}"
SWEEP_YIELD_POLL_SECONDS="${SWEEP_YIELD_POLL_SECONDS:-10}"          # poll interval while waiting for Soulbeet
SWEEP_YIELD_MAX_SECONDS="${SWEEP_YIELD_MAX_SECONDS:-300}"           # max seconds to wait per yield before exiting

SOULBEET_CONTAINER="${SOULBEET_CONTAINER:-soulbeet}"
DOCKER_BIN="${DOCKER_BIN:-docker}"
SQLITE_BIN="${SQLITE_BIN:-sqlite3}"
LOCK="${LOCK:-/tmp/librarian-rescue-sweep.lock}"

if ! "$DOCKER_BIN" ps --format '{{.Names}}' | grep -qx "$SOULBEET_CONTAINER"; then
  echo "soulbeet container not running; skipping sweep"
  exit 0
fi

# A sweep can outlive its 20-min interval on a big backlog. Never let two overlap:
# concurrent `beet import` against one library db races its schema/locking.
exec 9>"$LOCK"
if ! flock -n 9; then
  echo "a previous sweep is still running; skipping this run"
  exit 0
fi

if [ ! -d "$DL_HOST" ]; then
  echo "staging dir not found: $DL_HOST; skipping sweep"
  exit 0
fi

declare -A state_ts=()
declare -A state_res=()
state_loaded=0
state_dirty=0

load_state() {
  [ -n "${SWEEP_STATE_FILE:-}" ] || return 0
  if [ -f "$SWEEP_STATE_FILE" ]; then
    local line res rest ts key
    while IFS= read -r line || [ -n "$line" ]; do
      [ -n "$line" ] || continue
      res="${line##*$'\t'}"
      rest="${line%$'\t'*}"
      ts="${rest##*$'\t'}"
      key="${rest%$'\t'*}"
      if [ -n "$key" ] && [[ "$ts" =~ ^[0-9]+$ ]]; then
        state_ts["$key"]="$ts"
        state_res["$key"]="$res"
      fi
    done < "$SWEEP_STATE_FILE"
  fi
  state_loaded=1
}

save_state() {
  [ "${state_loaded:-0}" -eq 1 ] || return 0
  [ "${state_dirty:-0}" -eq 1 ] || return 0
  [ -n "${SWEEP_STATE_FILE:-}" ] || return 0
  local dir tmp k
  dir=$(dirname "$SWEEP_STATE_FILE")
  mkdir -p "$dir" 2>/dev/null || return 0
  tmp=$(mktemp "${SWEEP_STATE_FILE}.tmp.XXXXXX" 2>/dev/null) || return 0
  for k in "${!state_ts[@]}"; do
    [ -d "$DL_HOST/$k" ] || continue
    printf '%s\t%s\t%s\n' "$k" "${state_ts["$k"]}" "${state_res["$k"]}"
  done > "$tmp"
  mv -f "$tmp" "$SWEEP_STATE_FILE"
  state_dirty=0
}

soulbeet_import_active() {
  local procs
  if ! procs=$("$DOCKER_BIN" top "$SOULBEET_CONTAINER" -eo pid,args 2>/dev/null); then
    return 2
  fi
  awk '
    NR == 1 { next }
    {
      sub(/^[[:space:]]*[0-9]+[[:space:]]+/, "")
      if (index($0, "# Runs one beets import") > 0) { found = 1; exit 0 }
      if ($0 ~ /(^|[[:space:]\/])beet([[:space:]].*)?[[:space:]]import([[:space:]]|$)/) { found = 1; exit 0 }
    }
    END { exit(found ? 0 : 1) }
  ' <<< "$procs"
}

wait_for_soulbeet() {
  local folder_name="$1"
  local rc now wait_start waited rem_wait rem_wall sleep_s

  soulbeet_import_active
  rc=$?
  if [ "$rc" -eq 1 ]; then
    return 0
  elif [ "$rc" -ne 0 ]; then
    echo "[$(date +%H:%M:%S)] Unable to inspect $SOULBEET_CONTAINER processes; exiting"
    return 2
  fi

  waited_for_soulbeet=$((waited_for_soulbeet + 1))
  wait_start=$(date +%s)
  echo "[$(date +%H:%M:%S)] Soulbeet import active; waiting before [$folder_name] (poll ${SWEEP_YIELD_POLL_SECONDS}s, max ${SWEEP_YIELD_MAX_SECONDS}s)..."

  while true; do
    now=$(date +%s)
    if [ "$now" -ge "$deadline_ts" ]; then
      echo "[$(date +%H:%M:%S)] Wall-time cap (${SWEEP_MAX_MINUTES}m) reached while waiting for Soulbeet; yielding until next run"
      return 1
    fi
    waited=$((now - wait_start))
    if [ "$waited" -ge "$SWEEP_YIELD_MAX_SECONDS" ]; then
      echo "[$(date +%H:%M:%S)] Soulbeet import still active after ${waited}s; yielding until next run"
      return 1
    fi

    rem_wait=$((SWEEP_YIELD_MAX_SECONDS - waited))
    rem_wall=$((deadline_ts - now))
    sleep_s=$SWEEP_YIELD_POLL_SECONDS
    if [ "$rem_wait" -lt "$sleep_s" ]; then sleep_s=$rem_wait; fi
    if [ "$rem_wall" -lt "$sleep_s" ]; then sleep_s=$rem_wall; fi
    if [ "$sleep_s" -lt 1 ]; then sleep_s=1; fi
    sleep "$sleep_s"

    soulbeet_import_active
    rc=$?
    if [ "$rc" -eq 1 ]; then
      waited=$(($(date +%s) - wait_start))
      echo "[$(date +%H:%M:%S)] Soulbeet idle after ${waited}s; proceeding with [$folder_name]"
      return 0
    elif [ "$rc" -ne 0 ]; then
      echo "[$(date +%H:%M:%S)] Unable to inspect $SOULBEET_CONTAINER processes; exiting"
      return 2
    fi
  done
}

finish_interrupted_imports() {
  [ -f "$LIB_DB_HOST" ] || return 0
  command -v "$SQLITE_BIN" >/dev/null 2>&1 || return 0
  [ "$SWEEP_MAX_STAGED_MOVES" -gt 0 ] || return 0

  local dl_prefix="${DL_CTR%/}/"
  local sql_prefix="${dl_prefix//\'/\'\'}"
  local settle_cutoff=$((start_ts - SETTLE_MINUTES * 60))
  local -a rows=()
  mapfile -t rows < <(
    "$SQLITE_BIN" -readonly -cmd ".timeout 5000" -separator $'\t' "$LIB_DB_HOST" \
      "SELECT id, COALESCE(album_id, 0), CAST(path AS TEXT) FROM items WHERE CAST(path AS TEXT) LIKE '${sql_prefix}%' ORDER BY COALESCE(album_id, 0), id;" \
      2>/dev/null || true
  )
  [ "${#rows[@]}" -gt 0 ] || return 0

  local -a batch_keys=()
  local -A batch_ids=()
  local -A id_to_host=()
  local row id rest aid ctr_path rel host_path mtime key
  for row in "${rows[@]}"; do
    [ -n "$row" ] || continue
    id="${row%%$'\t'*}"
    rest="${row#*$'\t'}"
    aid="${rest%%$'\t'*}"
    ctr_path="${rest#*$'\t'}"
    [[ "$id" =~ ^[0-9]+$ ]] || continue
    [[ "$ctr_path" == "${dl_prefix}"* ]] || continue
    rel="${ctr_path#"$dl_prefix"}"
    host_path="${DL_HOST%/}/$rel"
    [ -f "$host_path" ] || continue
    mtime=$(stat -c %Y "$host_path" 2>/dev/null || echo 0)
    [ "$mtime" -lt "$settle_cutoff" ] || continue
    if [ "$aid" != "0" ] && [[ "$aid" =~ ^[0-9]+$ ]]; then
      key="album:$aid"
    else
      key="item:$id"
    fi
    if [ -z "${batch_ids["$key"]:-}" ]; then
      batch_keys+=("$key")
      batch_ids["$key"]="$id"
    else
      batch_ids["$key"]+=" $id"
    fi
    id_to_host["$id"]="$host_path"
  done
  [ "${#batch_keys[@]}" -gt 0 ] || return 0

  local attempted_moves=0
  local -a query_args=()
  local item_id live_count out rc
  for key in "${batch_keys[@]}"; do
    if [ "$attempted_moves" -ge "$SWEEP_MAX_STAGED_MOVES" ]; then
      echo "[$(date +%H:%M:%S)] Reached max staged-move cap ($SWEEP_MAX_STAGED_MOVES)"
      break
    fi
    if [ "$(date +%s)" -ge "$deadline_ts" ]; then
      echo "[$(date +%H:%M:%S)] Reached max wall time (${SWEEP_MAX_MINUTES}m) during interrupted-import moves"
      break
    fi
    if ! wait_for_soulbeet "staged:$key"; then
      yielded_early=1
      break
    fi

    query_args=()
    live_count=0
    for item_id in ${batch_ids["$key"]}; do
      [ -f "${id_to_host["$item_id"]}" ] || continue
      if [ "$live_count" -gt 0 ]; then
        query_args+=(",")
      fi
      query_args+=("id:$item_id")
      live_count=$((live_count + 1))
    done
    [ "$live_count" -gt 0 ] || continue

    attempted_moves=$((attempted_moves + 1))
    out=$("$DOCKER_BIN" exec "$SOULBEET_CONTAINER" beet -c "$BEETS_CFG" -l "$LIB_DB" -d "$TARGET" \
            move "${query_args[@]}" 2>&1); rc=$?
    if [ "$rc" -eq 0 ]; then
      staged_moved=$((staged_moved + 1))
      echo "moved interrupted import: $key ($live_count items)"
    else
      staged_move_failed=$((staged_move_failed + 1))
      echo "FAILED move [$key]: $(echo "$out" | tail -2)"
    fi
  done

  if [ "$attempted_moves" -gt 0 ]; then
    echo "Interrupted imports finished: $staged_moved moved, $staged_move_failed failed"
  fi
}

load_state
trap save_state EXIT

start_ts=$(date +%s)
deadline_ts=$((start_ts + SWEEP_MAX_MINUTES * 60))
retry_secs=$((SWEEP_RETRY_HOURS * 3600))

mapfile -d '' -t sorted_entries < <(
  find "$DL_HOST" -mindepth 1 -maxdepth 1 -type d ! -name '.*' -printf '%T@\t%f\0' 2>/dev/null \
    | sort -z -n
)

total=${#sorted_entries[@]}
imported=0; already_present=0; busy=0; empty=0; skipped_recent=0
waited_for_soulbeet=0; failed=0; attempted=0; processed=0
staged_moved=0; staged_move_failed=0; yielded_early=0

finish_interrupted_imports

for entry in "${sorted_entries[@]}"; do
  if [ "$yielded_early" -eq 1 ]; then
    break
  fi
  if [ "$attempted" -ge "$SWEEP_MAX_FOLDERS" ]; then
    echo "[$(date +%H:%M:%S)] Reached max folders cap ($SWEEP_MAX_FOLDERS); exiting"
    break
  fi
  if [ "$(date +%s)" -ge "$deadline_ts" ]; then
    echo "[$(date +%H:%M:%S)] Reached max wall time (${SWEEP_MAX_MINUTES}m); exiting"
    break
  fi

  name="${entry#*$'\t'}"
  d="$DL_HOST/$name"
  if [ ! -d "$d" ]; then
    processed=$((processed + 1))
    continue
  fi

  state_key="${name//$'\n'/ }"
  state_key="${state_key//$'\t'/ }"
  last_ts="${state_ts["$state_key"]:-}"
  now=$(date +%s)
  if [ -n "$last_ts" ] && [ $((now - last_ts)) -lt "$retry_secs" ]; then
    skipped_recent=$((skipped_recent + 1))
    processed=$((processed + 1))
    continue
  fi

  if [ -n "$(find "$d" -mmin "-$SETTLE_MINUTES" -type f 2>/dev/null | head -1)" ]; then
    busy=$((busy + 1))
    processed=$((processed + 1))
    continue
  fi

  n=$(find "$d" -type f \( -iname '*.flac' -o -iname '*.mp3' -o -iname '*.m4a' \
        -o -iname '*.aac' -o -iname '*.ogg' -o -iname '*.opus' \
        -o -iname '*.wav' -o -iname '*.wma' \) 2>/dev/null | wc -l)
  if [ "$n" -eq 0 ]; then
    empty=$((empty + 1))
    processed=$((processed + 1))
    continue
  fi

  if ! wait_for_soulbeet "$name"; then
    break
  fi

  # Soulbeet may have imported and removed this folder while we waited.
  if [ ! -d "$d" ]; then
    processed=$((processed + 1))
    continue
  fi

  attempted=$((attempted + 1))
  # single file -> singleton import (-s); multiple -> album import
  if [ "$n" -eq 1 ]; then
    out=$("$DOCKER_BIN" exec "$SOULBEET_CONTAINER" beet -c "$BEETS_CFG" -l "$LIB_DB" -d "$TARGET" \
            import -q -s "$DL_CTR/$name" 2>&1); rc=$?
  else
    out=$("$DOCKER_BIN" exec "$SOULBEET_CONTAINER" beet -c "$BEETS_CFG" -l "$LIB_DB" -d "$TARGET" \
            import -q "$DL_CTR/$name" 2>&1); rc=$?
  fi

  attempt_ts=$(date +%s)
  if echo "$out" | grep -qi "already in the library"; then
    already_present=$((already_present + 1))
    state_ts["$state_key"]="$attempt_ts"
    state_res["$state_key"]="already-present"
  elif [ "$rc" -eq 0 ]; then
    imported=$((imported + 1))
    state_ts["$state_key"]="$attempt_ts"
    state_res["$state_key"]="imported"
    echo "imported: $name ($n files)"
  else
    failed=$((failed + 1))
    state_ts["$state_key"]="$attempt_ts"
    state_res["$state_key"]="failed"
    echo "FAILED [$name]: $(echo "$out" | tail -2)"
  fi
  state_dirty=1
  save_state
  processed=$((processed + 1))
done

remaining=$((total - processed))
echo "Rescue sweep done: $imported imported, $already_present already-present, $busy busy, $empty empty, $skipped_recent skipped-recent, $waited_for_soulbeet waited-for-soulbeet, $failed failed, $remaining remaining (of $total folders)"
