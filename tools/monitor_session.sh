#!/bin/bash
# 用户操作过程增量监测：只捕获异常，不回溯历史日志。
# 输出：logs/monitor-alerts.log（追加）
cd "$(dirname "$0")/.." || exit 1

APP=logs/rs-system.log
UVI=logs/uvicorn-stdout.log
ALERT=logs/monitor-alerts.log
SEEN=logs/monitor-seen.txt
PY="/c/Program Files/Python315/python.exe"

: > "$ALERT"; : > "$SEEN"
L1=$(wc -l < "$APP" 2>/dev/null || echo 0)
L2=$(wc -l < "$UVI" 2>/dev/null || echo 0)
echo "[$(date '+%F %T')] MONITOR START app=$L1 uvicorn=$L2" >> "$ALERT"

while true; do
  # 1) 应用日志：ERROR / CRITICAL / Traceback / Exception / WARNING
  n1=$(wc -l < "$APP" 2>/dev/null || echo 0)
  if [ "$n1" -gt "$L1" ]; then
    sed -n "$((L1+1)),${n1}p" "$APP" \
      | grep -aE "ERROR|CRITICAL|Traceback|Exception|WARNING" \
      | while IFS= read -r line; do
          echo "[$(date '+%F %T')] APP  $line" >> "$ALERT"
        done
    L1=$n1
  fi

  # 2) 访问日志：4xx / 5xx 与堆栈
  n2=$(wc -l < "$UVI" 2>/dev/null || echo 0)
  if [ "$n2" -gt "$L2" ]; then
    sed -n "$((L2+1)),${n2}p" "$UVI" \
      | grep -aE '" [45][0-9][0-9] |Traceback|Error|error' \
      | grep -avE '" (401|403) ' \
      | while IFS= read -r line; do
          echo "[$(date '+%F %T')] HTTP $line" >> "$ALERT"
        done
    L2=$n2
  fi

  # 3) 任务表：failed 或带 error 的记录（按 task_id|updated 去重）
  "$PY" - "$SEEN" <<'PY' >> "$ALERT" 2>/dev/null
import sqlite3, sys, os, time

def datetime_now():
    return time.strftime('%Y-%m-%d %H:%M:%S')

seen_path = sys.argv[1]
seen = set()
if os.path.exists(seen_path):
    seen = set(l.strip() for l in open(seen_path, encoding='utf-8') if l.strip())
try:
    db = sqlite3.connect('data/tasks.sqlite3', timeout=3)
    rows = db.execute(
        "select task_id, kind, substr(coalesce(message,''),1,80), "
        "substr(coalesce(error,''),1,400), updated from tasks "
        "where status='failed' or (error is not null and error<>'') "
        "order by updated").fetchall()
except Exception as e:
    print("[%s] DB   tasks.sqlite3 读取失败：%s" % (datetime_now(), e)); sys.exit(0)

new = []
for tid, kind, msg, err, upd in rows:
    key = "%s|%s" % (tid, upd)
    if key in seen:
        continue
    seen.add(key)
    new.append(key)
    print("[%s] TASK %s kind=%s step=%s err=%s" %
          (datetime_now(), tid, kind, msg, err.replace('\n', ' | ')))
if new:
    with open(seen_path, 'a', encoding='utf-8') as f:
        f.write("\n".join(new) + "\n")
PY

  sleep 3
done
