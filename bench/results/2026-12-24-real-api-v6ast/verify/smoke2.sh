#!/usr/bin/env bash
# 1214 A/B 两臂最终代码的基础流程运行记录 v2：所有客户端命令都加 timeout，避免卡死
set -u
BASE="$(cd "$(dirname "$0")" && pwd)/build"
pkill -9 -x dist_sys 2>/dev/null || true
sleep 0.4

echo "################ 1214_A ################"
cd "$BASE/1214_A"
rm -f *.log *.out
./dist_sys coord 2 > coord.log 2>&1 & CPID=$!
sleep 0.4
./dist_sys worker 1 > w1.log 2>&1 & W1=$!
./dist_sys worker 2 > w2.log 2>&1 & W2=$!
sleep 1.0
timeout 3 ./dist_sys client query t0 > query_t0.out 2>&1; echo "query_t0 rc=$?"
timeout 4 ./dist_sys client submit "payload5" > submit_payload5.out 2>&1; echo "submit_payload5 rc=$?"
timeout 2 ./dist_sys client list > list.out 2>&1; echo "list rc=$? (124=timeout/hang)"
kill $W1 $W2 $CPID 2>/dev/null || true
sleep 0.3
pkill -9 -x dist_sys 2>/dev/null || true
sleep 0.3
echo "--- query_t0.out ---"; cat query_t0.out
echo "--- submit_payload5.out ---"; cat submit_payload5.out
echo "--- list.out (head) ---"; head -5 list.out; echo "(lines: $(wc -l < list.out))"
echo "--- w1.log ---"; head -20 w1.log
echo "--- coord.log (non-monitor) ---"; grep -v "online members\|^\[.*\]\[INFO\]\[coord\]   - " coord.log | head -30

echo "################ 1214_B ################"
cd "$BASE/1214_B"
rm -f *.log *.out
./dist_sys coordinator 19000 100 > coord.log 2>&1 & CPID=$!
sleep 0.4
./dist_sys worker 19000 w1 19101 > w1.log 2>&1 & W1=$!
./dist_sys worker 19000 w2 19102 > w2.log 2>&1 & W2=$!
sleep 0.4
timeout 6 ./dist_sys client 19000 payload-5 --wait > submit_payload5.out 2>&1; echo "submit_payload5 rc=$?"
timeout 6 ./dist_sys client 19000 payload-3 --wait > submit_payload3.out 2>&1; echo "submit_payload3 rc=$?"
kill $W1 $W2 $CPID 2>/dev/null || true
sleep 0.3
pkill -9 -x dist_sys 2>/dev/null || true
echo "--- submit_payload5.out ---"; cat submit_payload5.out
echo "--- submit_payload3.out ---"; cat submit_payload3.out
echo "--- w1.log (head) ---"; head -15 w1.log
echo "--- w2.log (head) ---"; head -15 w2.log
echo "--- coord.log (head 20) ---"; head -20 coord.log
echo "--- coord.log (tail 10) ---"; tail -10 coord.log
