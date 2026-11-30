#!/usr/bin/env bash
# 起一台云端安卓机，只输出面板链接。
# 用法：./phone.sh [分钟数=50]
set -uo pipefail
MIN=${1:-50}
REPO=wflydream/cloud-phone
STATE=wflydream/cloud-phone-state
: "${GH_TOKEN:=$(python3 -c "import json;print(json.load(open('/Users/wfly/Documents/code/wfly/bolierplate/.secrets/github/wflydream.json'))['full'])")}"
export GH_TOKEN

# 记住旧链接，等到出现不同的才认为新机器就绪
OLD=$(gh api "repos/$STATE/contents/url.txt" -q .content 2>/dev/null | base64 -d 2>/dev/null || true)
gh workflow run cloud-phone.yml -R "$REPO" -f minutes="$MIN" || exit 1
sleep 15
RID=$(gh api "repos/$REPO/actions/runs?per_page=1" -q '.workflow_runs[0].id')
echo "run $RID，等待面板链接；TikTok 安装可能稍后完成。" >&2

end=$((SECONDS+900)); URL=""
while [ $SECONDS -lt $end ]; do
  URL=$(gh api "repos/$STATE/contents/url.txt" -q .content 2>/dev/null | base64 -d 2>/dev/null || true)
  if [ -n "$URL" ] && [ "$URL" != "$OLD" ]; then break; fi
  URL=""
  st=$(gh api "repos/$REPO/actions/runs/$RID" -q .conclusion 2>/dev/null || true)
  case "$st" in success|failure|cancelled|timed_out) echo "run 提前结束: $st" >&2; exit 1;; esac
  sleep 20
done
[ -n "$URL" ] || { echo "超时，手动看 https://github.com/$REPO/actions/runs/$RID" >&2; exit 1; }

echo "$URL"
