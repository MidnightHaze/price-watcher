# Does Takealot let this phone read its product sitemap? Paste into Termux on Android:
#   curl -sL https://raw.githubusercontent.com/MidnightHaze/price-watcher/main/tools/phone_test.sh | bash
# Reads two files (about 1 MB), changes nothing and sends nothing anywhere else.
UA="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0 Safari/537.36"
SITE="${SITE:-https://www.takealot.com}"
T=$(mktemp -d) || exit 1
trap 'rm -rf "$T"' EXIT

get() {  # get URL FILE -> prints the HTTP code (000 = no connection)
  curl -sL --compressed -m 90 -A "$UA" -H "Accept-Language: en-ZA,en;q=0.9" -o "$2" -w '%{http_code}' "$1"
}
xml() {  # a sitemap file as plain text, gzipped or not
  gzip -dc "$1" 2>/dev/null || cat "$1" 2>/dev/null
}

echo "Asking Takealot, about 10 seconds..."
code1=$(get "$SITE/sitemap.xml" "$T/index")
xml "$T/index" > "$T/index.xml"
files=$(grep -o '<loc>[^<]*sitemap_nonbook_[^<]*</loc>' "$T/index.xml" | sed 's/<[^>]*>//g; s/[[:space:]]//g')
n=$(printf '%s' "$files" | grep -c .)
echo "1. List of files: HTTP $code1, $n product files"

links=0
if [ "$n" -gt 0 ]; then
  sleep 3
  code2=$(get "$(printf '%s\n' "$files" | head -n 1)" "$T/one")
  links=$(xml "$T/one" | grep -o '<loc>' | wc -l | tr -d ' ')
  echo "2. First product file: HTTP $code2, $links products"
fi

echo
if [ "$links" -gt 0 ]; then
  echo "RESULT: WORKS"
elif [ "$code1" = 000 ] || [ "${code2:-}" = 000 ]; then
  echo "RESULT: NO CONNECTION (check the internet and try again)"
else
  echo "RESULT: REFUSED"
fi
