#!/usr/bin/env bash
# 复用运行中的云手机，或启动一台新设备。标准输出只含面板链接。
# 用法：./phone.sh [--new] [分钟数=50]
set -euo pipefail

NEW=0
if [ "${1:-}" = "--new" ]; then
  NEW=1
  shift
fi
MIN=${1:-50}
if [ "$#" -gt 1 ] || ! [[ "$MIN" =~ ^[1-9][0-9]*$ ]]; then
  echo '用法：./phone.sh [--new] [分钟数=50]' >&2
  exit 2
fi

REPO=wflydream/cloud-phone
STATE=wflydream/cloud-phone-state
: "${GH_TOKEN:=$(python3 -c "import json;print(json.load(open('/Users/wfly/Documents/code/wfly/bolierplate/.secrets/github/wflydream.json'))['full'])")}"
export GH_TOKEN
FIXED_HOST=$(gh variable get CLOUD_PHONE_HOSTNAME -R "$REPO" 2>/dev/null || true)
if ! [[ "$FIXED_HOST" =~ ^[a-z0-9-]+(\.[a-z0-9-]+)+$ ]]; then
  FIXED_HOST=""
fi

latest_run() {
  gh run list -R "$REPO" --workflow cloud-phone.yml --limit 20 --json databaseId,status,displayTitle \
    --jq "map(select(.displayTitle != \"cloud-phone app test\" and .displayTitle != \"cloud-phone region test\")) | $1"
}

RID=""
if [ "$NEW" -eq 0 ]; then
  RID=$(latest_run '[.[] | select(.status != "completed")][0].databaseId // empty')
fi

if [ -n "$RID" ]; then
  echo "复用运行中的云手机 $RID" >&2
else
  PREVIOUS=$(latest_run '.[0].databaseId // empty')
  DISPATCH=$(gh workflow run cloud-phone.yml -R "$REPO" -f minutes="$MIN")
  if [[ "$DISPATCH" =~ /actions/runs/([0-9]+)[[:space:]]*$ ]]; then
    RID=${BASH_REMATCH[1]}
  else
    for ((attempt = 0; attempt < 15; attempt++)); do
      RID=$(latest_run '.[0].databaseId // empty')
      if [ -n "$RID" ] && [ "$RID" != "$PREVIOUS" ]; then break; fi
      RID=""
      sleep 2
    done
  fi
  [ -n "$RID" ] || { echo '已提交启动请求，暂未查到运行编号。' >&2; exit 1; }
  echo "已启动云手机 ${RID}，等待面板就绪。" >&2
fi

end=$((SECONDS + 900))
while [ "$SECONDS" -lt "$end" ]; do
  run=$(gh run view "$RID" -R "$REPO" --json status,startedAt,conclusion)
  status=$(printf '%s' "$run" | jq -r .status)
  if [ "$status" = completed ]; then
    printf '云手机任务已结束（%s）\n' "$(printf '%s' "$run" | jq -r .conclusion)" >&2
    exit 1
  fi
  started=$(printf '%s' "$run" | jq -r '.startedAt // ""')
  if [ "$status" = in_progress ] && [ -n "$started" ]; then
    # Publishing the same fixed URL creates a commit without changing url.txt.
    rows=$(gh api -X GET "repos/$STATE/commits" -F per_page=20 \
      --jq '.[] | [.sha,.commit.committer.date,.commit.message] | @tsv')
    row=$(printf '%s\n' "$rows" | awk -F '\t' -v marker="cloud-phone run $RID" '
      $3 == marker { print; found = 1; exit }
      $3 == "url" && legacy == "" { legacy = $0 }
      END { if (!found && legacy != "") print legacy }
    ')
    if [ -n "$row" ]; then
      IFS=$'\t' read -r ref published message <<< "$row"
      # 兼容仍在运行的旧版：其私有状态提交仅标记为 url。
      if [ "$message" = "cloud-phone run $RID" ] ||
        { [ "$message" = url ] && [[ "$published" > "$started" ]]; }; then
        url=$(gh api -X GET "repos/$STATE/contents/url.txt" -f ref="$ref" --jq .content | base64 -d)
        if [[ "$url" =~ ^https://[a-z0-9-]+\.trycloudflare\.com/panel\.html$ ]] ||
           [[ -n "$FIXED_HOST" && "$url" == "https://$FIXED_HOST/panel.html" ]]; then
          response=$(curl -s -o /dev/null -w '%{http_code} %{redirect_url}' --max-time 7 "$url" || true)
          if [ "$response" = '401 ' ] || [ "$response" = "303 ${url%/panel.html}/login.html" ]; then
            printf '%s\n' "$url"
            exit 0
          fi
        fi
      fi
    fi
  fi
  sleep 15
done

echo "等待面板超时，查看 https://github.com/$REPO/actions/runs/$RID" >&2
exit 1
