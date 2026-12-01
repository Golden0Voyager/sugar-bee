#!/usr/bin/env bash
# 用最新服务器快照刷新本地 dev 库（基底替换法，非增量合并）
# ============================================================================
# 为什么是「替换」不是「合并」（2026-12-01 全库对比的结论）：
#   records 本地是服务器快照的严格子集（本地独有 = 0），合并方向应该是
#   「快照为基底」，而不是「快照灌进本地」。本地独有内容只有：
#     · chat_messages 8 条 2026-03-09 测试对话
#     · garmin_daily_metrics 5 条本地测试写入
#   这些不是生产数据，混进 dev 库反而让 dev 不像 prod。
#
# 做三件事：
#   1. 从 from_lighthouse/ 取最新快照，复制为 dev_snapshot.db（绝不直接指向
#      备份本体——应用启动会 CREATE TABLE IF NOT EXISTS，直接指向会污染备份）
#   2. 本地旧 glucose.db 存档到 backups/dev_glucose_<ts>.db（保留 5 份）
#   3. 把 dev_snapshot.db 复制为 glucose.db（可选，见 --in-place）
#
# 用法：
#   ./use_latest_snapshot.sh              # 只生成 dev_snapshot.db，打印启动命令
#   ./use_latest_snapshot.sh --in-place   # 额外把 glucose.db 也替换掉
#
# 启动（脚本会打印）：
#   SUGAR_BEE_DB_PATH=<repo>/dev_snapshot.db PORT=5002 uv run python app.py
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SRC_DIR="$ROOT/backups/from_lighthouse"
LATEST="$SRC_DIR/glucose_latest.db"
DEST="$ROOT/dev_snapshot.db"
ARCHIVE_DIR="$ROOT/backups"
KEEP=5

ts() { date '+%F %T'; }
log() { echo "[$(ts)] $*"; }

# ---- 0. 前置检查 ----
if [ ! -f "$LATEST" ]; then
    # 软链断了就按文件名找最新
    LATEST=$(ls -1 "$SRC_DIR"/glucose_2*.db 2>/dev/null | sort | tail -1 || true)
    if [ -z "$LATEST" ]; then
        echo "ERROR: $SRC_DIR 下没有快照。先跑 scripts/sync_db_from_lighthouse.sh" >&2
        exit 1
    fi
fi
log "源快照: $LATEST"

IN_PLACE=0
[ "${1:-}" = "--in-place" ] && IN_PLACE=1

# ---- 1. 快照完整性检查（坏快照不落地） ----
python3 - "$LATEST" <<'PYCHK'
import sqlite3, sys
c = sqlite3.connect('file:%s?mode=ro' % sys.argv[1], uri=True)
r = c.execute('pragma integrity_check').fetchone()[0]
n = c.execute('select count(*) from records').fetchone()[0]
c.close()
assert r == 'ok', f'integrity_check = {r}'
assert n > 1000, f'records 只有 {n} 行，疑似坏快照'
print(f"  校验通过: integrity ok, records {n} 行")
PYCHK

# ---- 2. 复制为 dev_snapshot.db（cp 而非快照本体，防污染备份） ----
rm -f "$DEST" "$DEST-wal" "$DEST-shm"
cp "$LATEST" "$DEST"
log "已生成 $DEST"

# ---- 3. （可选）替换本地 glucose.db ----
if [ "$IN_PLACE" = 1 ]; then
    if [ -f "$ROOT/glucose.db" ]; then
        ARC="$ARCHIVE_DIR/dev_glucose_$(date +%Y%m%d_%H%M%S).db"
        cp "$ROOT/glucose.db" "$ARC"
        log "旧 glucose.db 已存档: $ARC"
        # 只留 KEEP 份 dev 存档
        ls -1t "$ARCHIVE_DIR"/dev_glucose_*.db 2>/dev/null | tail -n +$((KEEP + 1)) | while IFS= read -r f; do
            rm -f "$f" && log "已轮转删除旧存档: $f"
        done
    fi
    cp "$LATEST" "$ROOT/glucose.db"
    log "glucose.db 已替换为最新快照（旧库存档见 backups/dev_glucose_*.db）"
fi

# ---- 4. 打印启动命令 ----
echo
echo "=================================================================="
echo "  dev 库已就绪。启动："
echo
echo "  SUGAR_BEE_DB_PATH=$DEST PORT=5002 uv run python app.py"
echo
echo "  （--in-place 时直接 uv run python app.py 也是新数据）"
echo "=================================================================="
