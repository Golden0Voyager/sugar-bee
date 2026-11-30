#!/usr/bin/env bash
# Sugar Bee 每日冷备 → 智能体桶（异地副本）
#
# 为什么要有它：
#   backup_host.sh 每天 03:10 在本地拍快照（留 14 天），backup_to_github.sh
#   每周日 03:20 加密传 GitHub（异地）。缺的是「异地 + 细粒度」同时具备：
#   整机丢了、又只想退到昨天，上面两层都做不到。
#
# 为什么不并进 backup_to_github.sh：
#   那个是每周（releases 数量控制），这个是每天（对象存储按份保留），
#   频率与清理策略不同；分开跑也避免一个失败拖垮另一个。
#
# 加密：gzip + AES-256-CBC(pbkdf2)，与 GitHub 那份共用 /opt/sugar_bee/.backup_pass。
#   桶里只放密文——桶密钥泄露也解不开，健康数据不会因为对象存储而裸奔。
#   密钥必须离线另存；丢了它，本地冷备、GitHub 周备、本 COS 日备会一起作废。
#
# 部署位置：/opt/sugar_bee/backup_to_cos.sh
# 定时：30 3 * * *  （接在 03:10 快照、03:20 周日异地、03:25 octop 冷备之后，错开 IO）
#
# 用法：
#   backup_to_cos.sh --dry-run   完整跑加密与上传演练，但不落对象、不轮转
#
# 环境变量（主要用于测试，生产保持默认）：
#   SB_ROOT / SB_SNAP_DIR / SB_PASS_FILE / SB_BUCKET / SB_SPACE / SB_PREFIX / SB_KEEP
set -uo pipefail

ROOT="${SB_ROOT:-/opt/sugar_bee}"
SNAP_DIR="${SB_SNAP_DIR:-$ROOT/app/backups}"
PASS_FILE="${SB_PASS_FILE:-$ROOT/.backup_pass}"
BUCKET="${SB_BUCKET:-agentbucket}"
SPACE="${SB_SPACE:-dbtransfer}"
PREFIX="${SB_PREFIX:-sugarbee}"
KEEP="${SB_KEEP:-90}"
COSCLI="${SB_COSCLI:-/usr/local/bin/coscli}"
BARK_KEY_FILE="${SB_BARK_KEY_FILE:-$ROOT/.bark_key}"
DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1

ts() { date '+%F %T %Z'; }
log() { echo "[$(ts)] $*"; }

BARK_KEY=$(cat "$BARK_KEY_FILE" 2>/dev/null || true)
notify() {
  local title="$1" body="$2" level="${3:-critical}"
  [ -n "$BARK_KEY" ] || return 0
  [ "$DRY" = 1 ] && return 0
  python3 - "$BARK_KEY" "$title" "$body" "$level" <<'PYBARK' 2>/dev/null || true
import json, sys, urllib.request
key, title, body, level = sys.argv[1:5]
payload = json.dumps({"title": title, "body": body[:400], "level": level,
                      "group": "sugar-bee"}).encode()
req = urllib.request.Request("https://api.day.app/" + key, data=payload,
                             headers={"Content-Type": "application/json"})
urllib.request.urlopen(req, timeout=10)
PYBARK
}

fail() {
  log "ERROR $1"
  notify "Sugar Bee 云端日备失败" "$1"
  exit 1
}

for bin in python3 gzip openssl; do
  command -v "$bin" >/dev/null 2>&1 || fail "缺少命令 $bin"
done
[ -x "$COSCLI" ] || fail "缺少 coscli: $COSCLI"
[ -d "$SNAP_DIR" ] || fail "快照目录不存在: $SNAP_DIR"
[ -s "$PASS_FILE" ] || fail "缺少加密密钥: $PASS_FILE"

# ---- 1. 取最新快照 ----
SNAP=$(ls -t "$SNAP_DIR"/glucose_snap_*.db 2>/dev/null | head -1)
[ -n "$SNAP" ] || fail "在 $SNAP_DIR 下找不到 glucose_snap_*.db"
[ -s "$SNAP" ] || fail "最新快照为空: $SNAP"
SNAP_DAY=$(basename "$SNAP" | sed -E 's/glucose_snap_([0-9]{8})\.db/\1/')
log "最新快照 $(basename "$SNAP") ($(stat -c%s "$SNAP") 字节)"

# 快照日期过旧说明上游没在跑——宁可报警也不要安静地传一份陈数据
TODAY=$(date +%Y%m%d)
if [ "$SNAP_DAY" != "$TODAY" ]; then
  AGE_DAYS=$(( ( $(date -d "$TODAY" +%s) - $(date -d "$SNAP_DAY" +%s) ) / 86400 ))
  if [ "$AGE_DAYS" -gt 2 ]; then
    fail "最新快照是 ${SNAP_DAY}，已过期 ${AGE_DAYS} 天，backup_host.sh 可能没在跑"
  fi
  log "注意：最新快照非今日（${SNAP_DAY}），仍按最新一份上传"
fi

# 记录行数，用于上传后断言（数据量骤降通常是采集侧出问题）
ROWS=$(python3 - "$SNAP" <<'PYROWS' 2>/dev/null || echo ""
import sqlite3, sys
c = sqlite3.connect('file:%s?mode=ro' % sys.argv[1], uri=True)
print(c.execute('select count(*) from records').fetchone()[0])
PYROWS
)
[ -n "$ROWS" ] || fail "读取 records 行数失败，快照可能已损坏"
log "records=${ROWS} 行"
[ "$ROWS" -ge 1 ] || fail "records 行数为 $ROWS，快照内容异常"

ASSET="glucose_${SNAP_DAY}.db.gz.enc"
REMOTE="cos://${BUCKET}/${SPACE}/${PREFIX}/${ASSET}"
TMP=$(mktemp -d "${TMPDIR:-/tmp}/sb_cos.XXXXXX") || fail "无法创建临时目录"
trap 'rm -rf "$TMP"' EXIT INT TERM

# ---- 2. gzip + 加密（明文不落盘） ----
if ! gzip -c "$SNAP" | openssl enc -aes-256-cbc -pbkdf2 -salt \
       -pass "file:$PASS_FILE" -out "$TMP/$ASSET"; then
  fail "加密失败，检查 $PASS_FILE 是否可读"
fi
[ -s "$TMP/$ASSET" ] || fail "加密产物为空"
SIZE=$(stat -c%s "$TMP/$ASSET")
log "已加密 -> ${ASSET} (${SIZE} 字节)"

if [ "$DRY" = 1 ]; then
  log "[dry-run] 跳过上传与轮转，产物保留在 $TMP"
  trap - EXIT INT TERM
  exit 0
fi

# ---- 3. 上传（必须 --disable-crc64：智能体桶分片响应不返回 crc64 校验头） ----
if ! "$COSCLI" cp "$TMP/$ASSET" "$REMOTE" --disable-crc64 > "$TMP/up.log" 2>&1; then
  fail "上传失败: $(tail -2 "$TMP/up.log" | tr '\n' ' ')"
fi

# ---- 4. 回读验证：证明这一份真的能解密、能打开、行数对得上 ----
LIST=$("$COSCLI" ls "cos://${BUCKET}/${SPACE}/${PREFIX}/" 2>/dev/null | grep -F "$ASSET")
[ -n "$LIST" ] || fail "上传后云端找不到 ${ASSET}"
echo "$LIST" | grep -q "0.00 B" && fail "云端对象大小为 0"

if ! "$COSCLI" cp "$REMOTE" "$TMP/verify.enc" --disable-crc64 > /dev/null 2>&1; then
  fail "回读失败，无法证明备份可用"
fi
if ! openssl enc -d -aes-256-cbc -pbkdf2 -pass "file:$PASS_FILE" \
       -in "$TMP/verify.enc" 2>/dev/null | gunzip -c > "$TMP/verify.db" 2>/dev/null; then
  fail "回读解密失败，备份已损坏"
fi
R_ROWS=$(python3 - "$TMP/verify.db" <<'PYROWS2' 2>/dev/null || echo "0"
import sqlite3, sys
c = sqlite3.connect('file:%s?mode=ro' % sys.argv[1], uri=True)
print(c.execute('select count(*) from records').fetchone()[0])
PYROWS2
)
[ "$R_ROWS" = "$ROWS" ] || fail "回读行数不一致：本地 ${ROWS} vs 云端 ${R_ROWS}"
log "回读验证通过：${R_ROWS} 行，$(echo "$LIST" | awk -F'|' '{print $5}' | xargs)"

# ---- 5. 轮转：只留最近 KEEP 份 ----
OLD=$("$COSCLI" ls "cos://${BUCKET}/${SPACE}/${PREFIX}/" 2>/dev/null \
      | grep -oE "${PREFIX}/glucose_[0-9]{8}\.db\.gz\.enc" \
      | sed "s#^${PREFIX}/##" | sort -u | sort -r | tail -n +$((KEEP + 1)))
if [ -n "$OLD" ]; then
  while IFS= read -r f; do
    [ -z "$f" ] && continue
    if "$COSCLI" rm "cos://${BUCKET}/${SPACE}/${PREFIX}/$f" -f >/dev/null 2>&1; then
      log "已删除超期备份 $f"
    else
      log "WARN 删除失败 $f"
    fi
  done <<< "$OLD"
else
  log "无需轮转（未超过 ${KEEP} 份）"
fi

log "完成：${ASSET} 已备份到 ${SPACE}/${PREFIX}/，保留最近 ${KEEP} 份"
