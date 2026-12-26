#!/usr/bin/env bash
# Takealot's hidden-listing scan, run from an Android phone (Termux), because Takealot
# refuses it from GitHub's servers. Set up or update, in Termux:
#   curl -sL https://raw.githubusercontent.com/MidnightHaze/price-watcher/main/tools/phone_scan.sh -o ~/scan.sh && bash ~/scan.sh setup
# Then:  bash ~/scan.sh status | now | stop
#
# Android wakes it about every 30 minutes; it scans once after each of 09:45 and 18:00 SA
# time (about 100 files, 93 MB) and carries on where it stopped if Android ends it early.
# It sends the links that look wanted to the private ntfy topic "<your topic>-scan". The cloud
# watcher reads that (sitemaps: phone_scan in watchlist.yaml), alerts and tracks new ones.
# The topic is kept only on the phone, never in this repo.
export PATH="${PREFIX:-/data/data/com.termux/files/usr}/bin:$PATH"
DIR="$HOME/.takealot-scan"
W="$DIR/work"
SITE="${SITE:-https://www.takealot.com}"
NTFY="${NTFY:-https://ntfy.sh}"
DELAY="${DELAY:-3}"
JOB=3001
UA="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0 Safari/537.36"
mkdir -p "$DIR"; chmod 700 "$DIR"

say() {
  echo "$(date '+%d %b %H:%M') $*" | tee -a "$DIR/log"
  tail -n 200 "$DIR/log" > "$DIR/log.new" && mv "$DIR/log.new" "$DIR/log"
}
get() {  # get URL FILE -> prints the HTTP code (000 = no connection)
  curl -sL --compressed -m 90 -A "$UA" -H "Accept-Language: en-ZA,en;q=0.9" -o "$2" -w '%{http_code}' "$1"
}
xml() { gzip -dc "$1" 2>/dev/null || cat "$1" 2>/dev/null; }
locs() { tr '\r\n' '  ' | tr '<' '\n' | sed -n 's/^loc>//p' | tr -d ' '; }  # each <loc>, one per line
wanted() {  # same rule as SITEMAP_MATCH in watch.py
  awk '{ l = tolower($0) } l ~ /30th-celebration/ || (l ~ /pok.?.?mon/ && l ~ /30th|ultra-premium|figure-collection|ditto/)'
}
send() {  # send TEXT to the cloud watcher
  local code
  code=$(curl -s -m 30 -o /dev/null -w '%{http_code}' --data-binary "$1" "$NTFY/$(cat "$DIR/topic")-scan")
  [ "$code" = 200 ]
}
last_slot() {  # the latest 09:45 or 18:00 (SA time, UTC+2) that has passed, as a number
  local sa=$(( $(date +%s) + 7200 )) day
  day=$(( sa - sa % 86400 ))
  if [ "$sa" -ge $(( day + 64800 )) ]; then echo $(( day + 64800 ))
  elif [ "$sa" -ge $(( day + 35100 )) ]; then echo $(( day + 35100 ))
  else echo $(( day - 21600 )); fi
}
refused() {  # refused WHERE CODE: stop knocking for 6 hours
  echo $(( $(date +%s) + 21600 )) > "$DIR/hold"
  say "Takealot refused $1 (HTTP $2). Trying again in 6 hours."
  send "takealot-scan refused http=$2"
}

scan() {  # scan SLOT
  local slot=$1 code n url total todo msg line
  if [ "$(cat "$W/slot" 2>/dev/null)" != "$slot" ]; then  # a new scan, not a half-done one
    rm -rf "$W"; mkdir -p "$W"
    code=$(get "$SITE/sitemap.xml" "$W/index")
    if [ "$code" = 000 ]; then say "No internet; trying again later."; return 1; fi
    xml "$W/index" | locs | grep sitemap_nonbook_ > "$W/todo"
    total=$(grep -c . "$W/todo")
    if [ "$code" != 200 ] || [ "$total" = 0 ]; then refused "the list of files" "$code"; return 1; fi
    echo "$total" > "$W/total"; echo 0 > "$W/links"; : > "$W/found"
    echo "$slot" > "$W/slot"
    say "Scan started: $total files"
  else
    say "Carrying on: $(grep -c . "$W/todo") files left"
  fi
  total=$(cat "$W/total")
  while url=$(head -n 1 "$W/todo"); [ -n "$url" ]; do
    sleep "$DELAY"
    code=$(get "$url" "$W/file")
    if [ "$code" = 403 ] || [ "$code" = 429 ]; then refused "a file" "$code"; return 1; fi
    if [ "$code" != 200 ]; then say "Couldn't read a file (HTTP $code); carrying on later."; return 1; fi
    xml "$W/file" | locs > "$W/urls"
    n=$(grep -c . "$W/urls")
    if [ "$n" = 0 ]; then refused "a file (bot check)" "$code"; return 1; fi
    wanted < "$W/urls" >> "$W/found"
    echo $(( $(cat "$W/links") + n )) > "$W/links"
    tail -n +2 "$W/todo" > "$W/todo.new" && mv "$W/todo.new" "$W/todo"
    todo=$(grep -c . "$W/todo")
    [ -t 1 ] && printf '\r%s of %s files, %s wanted ' $(( total - todo )) "$total" "$(sort -u "$W/found" | grep -c .)"
  done
  [ -t 1 ] && echo

  # ntfy messages hold 4096 bytes, so a long list goes in parts
  msg="takealot-scan ok files=$total links=$(cat "$W/links")"
  while IFS= read -r line; do
    if [ $(( ${#msg} + ${#line} )) -gt 3500 ]; then
      send "$msg" || { say "Couldn't send the finds; trying again later."; return 1; }
      msg="takealot-scan more"
    fi
    msg="$msg"$'\n'"$line"
  done < <(sort -u "$W/found")
  send "$msg" || { say "Couldn't send the finds; trying again later."; return 1; }
  echo "$slot" > "$DIR/done"
  say "Scan done: $total files, $(cat "$W/links") products, $(sort -u "$W/found" | grep -c .) look wanted. Sent to the cloud watcher."
  rm -rf "$W"
}

locked_scan() {
  if ! mkdir "$DIR/lock" 2>/dev/null; then
    if kill -0 "$(cat "$DIR/lock/pid" 2>/dev/null)" 2>/dev/null; then echo "A scan is already running."; return 0; fi
    rm -rf "$DIR/lock"; mkdir "$DIR/lock" || return 1  # left behind by a scan Android ended
  fi
  echo $$ > "$DIR/lock/pid"
  trap 'rm -rf "$DIR/lock"; command -v termux-wake-unlock >/dev/null && termux-wake-unlock' EXIT
  command -v termux-wake-lock >/dev/null && termux-wake-lock
  scan "$1"
}

setup() {
  local t out
  echo "Type the ntfy topic that your alerts use (in the ntfy app: tap the topic, its name is at the top)."
  echo "It stays on this phone."
  read -r -p "Topic: " t
  t=${t%/}; t=${t##*/}; t=${t//[[:space:]]/}
  if ! printf '%s' "$t" | grep -qE '^[A-Za-z0-9_-]{1,59}$'; then echo "That doesn't look like a topic name. Run setup again."; exit 1; fi
  (umask 077; echo "$t" > "$DIR/topic")
  send "takealot-scan hello" || { echo "Couldn't reach ntfy. Check the internet and run setup again."; exit 1; }

  if ! command -v termux-job-scheduler >/dev/null; then pkg install -y termux-api; fi
  cp "$0" "$DIR/scan.sh"
  printf '#!%s\nexport HOME="%s" PREFIX="%s"\nexec bash "%s" tick\n' \
    "$(command -v bash)" "$HOME" "${PREFIX:-}" "$DIR/scan.sh" > "$DIR/job.sh"
  chmod 700 "$DIR/job.sh"
  out=$(timeout 30 termux-job-scheduler --job-id $JOB --script "$DIR/job.sh" --period-ms 1800000 --persisted true 2>&1)
  echo
  case "$out" in
    *"response 1"*) echo "SCHEDULE: ON" ;;
    *) echo "SCHEDULE: FAILED. Please send this to Claude: ${out:-no answer from termux-job-scheduler}" ;;
  esac
  echo "First scan starting. Keep Termux open, it takes about 6 to 10 minutes."
  rm -f "$DIR/hold"
  locked_scan "$(last_slot)"
}

[ "${1:-}" = setup ] || [ -s "$DIR/topic" ] || { echo "Not set up yet. Run: bash ~/scan.sh setup"; exit 1; }
case "${1:-status}" in
  setup) setup ;;
  now) rm -f "$DIR/hold"; locked_scan "$(last_slot)" ;;
  tick)
    slot=$(last_slot)
    date +%s > "$DIR/tick"
    [ "$(cat "$DIR/done" 2>/dev/null || echo 0)" -ge "$slot" ] && exit 0
    [ "$(cat "$DIR/hold" 2>/dev/null || echo 0)" -gt "$(date +%s)" ] && exit 0
    locked_scan "$slot" ;;
  stop) timeout 30 termux-job-scheduler --cancel --job-id $JOB ;;
  status)
    [ -s "$DIR/tick" ] && echo "Android last woke it $(( ($(date +%s) - $(cat "$DIR/tick")) / 60 )) minutes ago." \
      || echo "Android hasn't woken it yet (the first time can take 30 minutes)."
    tail -n 8 "$DIR/log" 2>/dev/null ;;
  *) echo "Use: setup, now, status or stop" ;;
esac
