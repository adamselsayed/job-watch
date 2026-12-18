#!/usr/bin/env bash
# Temporary diagnostic: what do the two Jibe boards answer to the sweep's own request?
UA='Mozilla/5.0 (X11; Linux x86_64) job-watch/1.0'
probe() {
  echo "=================== $1"
  curl -sS -m 45 -o /tmp/body -D /tmp/hdr -A "$UA" -H 'Accept: application/json' -H 'Accept-Language: en-US,en;q=0.9' -w 'code=%{http_code} ip=%{remote_ip} t=%{time_total} size=%{size_download}\n' "$1" 2>&1
  grep -i -E '^(HTTP|server|location|content-type|cf-ray|cf-mitigated|x-|via|retry-after|set-cookie)' /tmp/hdr 2>/dev/null | cut -c1-200
  echo "--- body head"; head -c "${2:-700}" /tmp/body 2>/dev/null; echo
  rm -f /tmp/body /tmp/hdr
}
for h in careers.garmin.com careers.rivian.com; do
  echo "########## $h"; (dig +short "$h" || nslookup "$h") 2>&1 | head -6
  probe "https://$h/robots.txt" 600
  probe "https://$h/api/jobs?page=1&limit=3&sortBy=relevance&descending=false&internal=false&keywords=product" 900
  probe "https://$h/api/jobs?page=1&limit=3&keywords=product" 500
done
probe "https://careers.garmin.com/jobs" 300
probe "https://careers.garmin.com/careers-home/jobs" 300
probe "https://careers.rivian.com/careers-home/jobs" 300
for u in https://careers.garmin.com/jobs https://careers.rivian.com/careers-home/jobs; do
  echo "=================== page scan (following redirects): $u"
  curl -sS -L -m 45 -A "$UA" -H 'Accept: text/html' -w '\nfinal=%{url_effective} code=%{http_code} size=%{size_download}\n' "$u" -o /tmp/page 2>&1
  grep -o -i -E '<title>[^<]*|src="[^"]{0,160}"|(jibe|icims|phenom|workday|greenhouse|eightfold|smartrecruiters|radancy|talentbrew|avature|successfactors|oraclecloud)[a-z0-9./_-]{0,60}|/api/[a-zA-Z0-9/_?=&.-]{0,80}' /tmp/page 2>/dev/null | sort | uniq -c | sort -rn | head -45
done
