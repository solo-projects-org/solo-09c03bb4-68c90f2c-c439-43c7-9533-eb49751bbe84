#!/usr/bin/env bash
# 可直接复制执行的 curl 样例（服务默认监听 127.0.0.1:8000）。
set -euo pipefail
BASE="${BASE_URL:-http://127.0.0.1:8000}"
cd "$(dirname "$0")"

echo "## 1) 导入固定水位测点集合"
curl -sS -X POST "$BASE/points/import" \
  -H 'Content-Type: application/json' \
  --data @sample_import.json; echo

echo "## 2) 查算水位 170cm（相邻点线性插值，返回版号）"
curl -sS "$BASE/capacity?level=170"; echo

echo "## 3) 超范围查算（不外推，期望 422）"
curl -sS "$BASE/capacity?level=999"; echo

echo "## 4) 批量勘误：更正 140、把 160 升为核定点（回执列出变更水位段）"
curl -sS -X POST "$BASE/points/corrections" \
  -H 'Content-Type: application/json' \
  --data @sample_correction.json; echo

echo "## 5) 矛盾勘误：核定点随水位下降，期望 409 整批退回"
curl -sS -X POST "$BASE/points/corrections" \
  -H 'Content-Type: application/json' \
  --data @sample_conflict.json; echo

echo "## 6) 查看当前曲线与健康状态"
curl -sS "$BASE/curves/active" | python3 -m json.tool --no-ensure-ascii
curl -sS "$BASE/health"; echo
