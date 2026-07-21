#!/usr/bin/env bash
# Continuous soft localization worker: pick highest priority queued slug, ASR+translate first N, soft package.
set -euo pipefail
DIR=/opt/opshub/state/drama/soft-queue
LOG=$DIR/logs/localize-worker.log
LOCK=/tmp/soft-localize-worker.lock
exec 9>"$LOCK"
if ! flock -n 9; then
  echo "$(date -u +%FT%TZ) another localize worker holds lock" >>"$LOG"
  exit 0
fi
mkdir -p "$DIR/logs"
MAX_EPS="${SOFT_LOCALIZE_MAX_EPS:-10}"
MAX_JOBS="${SOFT_LOCALIZE_MAX_JOBS:-3}"
FREE_MIN_GB="${SOFT_FREE_MIN_GB:-2}"
done_jobs=0
while [ "$done_jobs" -lt "$MAX_JOBS" ]; do
  free_b=$(python3 -c 'import shutil;print(shutil.disk_usage("/opt").free)')
  free_gb=$(python3 -c "print(round($free_b/1e9,2))")
  if python3 -c "import sys; sys.exit(0 if $free_b >= $FREE_MIN_GB*10**9 else 1)"; then
    :
  else
    echo "$(date -u +%FT%TZ) BLOCKED free=${free_gb}G < ${FREE_MIN_GB}G" | tee -a "$LOG"
    # try cleanup once
    DRAMA_STATE_DIR=/opt/opshub/state/drama DRAMA_DB_PATH=/opt/opshub/state/drama/drama-library.db \
      /opt/opshub/releases/drama/current/scripts/drama-upload-and-cleanup.sh >>/opt/opshub/state/drama/logs/upload.log 2>&1 || true
    free_b=$(python3 -c 'import shutil;print(shutil.disk_usage("/opt").free)')
    if python3 -c "import sys; sys.exit(0 if $free_b >= $FREE_MIN_GB*10**9 else 1)"; then
      :
    else
      echo "$(date -u +%FT%TZ) still low free, exit" | tee -a "$LOG"
      exit 0
    fi
  fi
  slug=$(python3 - <<'PY'
import json
from pathlib import Path
q=json.loads(Path('/opt/opshub/state/drama/soft-queue/queue.json').read_text())
items=[i for i in q.get('items',[]) if i.get('status')=='queued']
items.sort(key=lambda x: (x.get('priority',100), x.get('created_at','')))
print(items[0]['slug'] if items else '')
PY
)
  if [ -z "$slug" ]; then
    echo "$(date -u +%FT%TZ) queue empty" | tee -a "$LOG"
    exit 0
  fi
  # skip if no local eps
  n=$(find "/opt/opshub/state/drama/downloads/narto/$slug" -name 'ep*.mp4' 2>/dev/null | wc -l || true)
  if [ "${n:-0}" -lt 1 ]; then
    python3 - <<PY
import json
from pathlib import Path
from datetime import datetime, timezone
qpath=Path('/opt/opshub/state/drama/soft-queue/queue.json')
q=json.loads(qpath.read_text())
for it in q['items']:
  if it['slug']=='$slug' and it['status']=='queued':
    it['status']='blocked'
    it['error']='no local ep mp4'
    it['updated_at']=datetime.now(timezone.utc).isoformat()
q['updated_at']=datetime.now(timezone.utc).isoformat()
qpath.write_text(json.dumps(q,ensure_ascii=False,indent=2))
print('blocked $slug no local')
PY
    continue
  fi
  echo "$(date -u +%FT%TZ) START slug=$slug max_eps=$MAX_EPS local_eps=$n free=${free_gb}G" | tee -a "$LOG"
  # mark running
  python3 - <<PY
import json
from pathlib import Path
from datetime import datetime, timezone
qpath=Path('/opt/opshub/state/drama/soft-queue/queue.json')
q=json.loads(qpath.read_text())
for it in q['items']:
  if it['slug']=='$slug' and it['status']=='queued':
    it['status']='running'
    it['progress']='localizing'
    it['updated_at']=datetime.now(timezone.utc).isoformat()
q['updated_at']=datetime.now(timezone.utc).isoformat()
qpath.write_text(json.dumps(q,ensure_ascii=False,indent=2))
PY
  if /usr/bin/python3 "$DIR/localize_slug.py" --slug "$slug" --max-eps "$MAX_EPS" --start-ep 1 --soft-package >>"$LOG" 2>&1; then
    python3 - <<PY
import json
from pathlib import Path
from datetime import datetime, timezone
qpath=Path('/opt/opshub/state/drama/soft-queue/queue.json')
q=json.loads(qpath.read_text())
for it in q['items']:
  if it['slug']=='$slug':
    it['status']='done'
    it['progress']='localized_soft_ep01_$MAX_EPS'
    it['error']=''
    it['updated_at']=datetime.now(timezone.utc).isoformat()
q['updated_at']=datetime.now(timezone.utc).isoformat()
qpath.write_text(json.dumps(q,ensure_ascii=False,indent=2))
print('done $slug')
PY
    done_jobs=$((done_jobs+1))
  else
    python3 - <<PY
import json
from pathlib import Path
from datetime import datetime, timezone
qpath=Path('/opt/opshub/state/drama/soft-queue/queue.json')
q=json.loads(qpath.read_text())
for it in q['items']:
  if it['slug']=='$slug':
    it['status']='failed'
    it['progress']='localize_failed'
    it['attempts']=int(it.get('attempts') or 0)+1
    it['updated_at']=datetime.now(timezone.utc).isoformat()
q['updated_at']=datetime.now(timezone.utc).isoformat()
qpath.write_text(json.dumps(q,ensure_ascii=False,indent=2))
print('failed $slug')
PY
    done_jobs=$((done_jobs+1))
  fi
done
echo "$(date -u +%FT%TZ) worker finished jobs=$done_jobs" | tee -a "$LOG"
