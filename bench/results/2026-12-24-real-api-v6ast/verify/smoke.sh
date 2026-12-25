#!/usr/bin/env bash
# 1214 A/B 两臂最终代码的基础流程运行记录：启动 coordinator + 2 worker → 提交任务 → 查看结果
set -u
BASE="$(cd "$(dirname "$0")" && pwd)/build"
pkill -f "/dist_sys" 2>/dev/null || true
sleep 0.5

echo "################ 1214_A ################"
cd "$BASE/1214_A"
./dist_sys coord 6 > coord.log 2>&1 & CPID=$!
sleep 0.6
./dist_sys worker 1 > w1.log 2>&1 & W1=$!
./dist_sys worker 2 > w2.log 2>&1 & W2=$!
sleep 1.2
./dist_sys client list > list_by_workers.out 2>&1 || true
./dist_sys client submit "payload-5" > submit_payload5.out 2>&1 || true
./dist_sys client submit "payload-3" > submit_payload3.out 2>&1 || true
./dist_sys client list > list_after_submit.out 2>&1 || true
kill $W1 $W2 2>/dev/null || true
sleep 0.3
kill $CPID 2>/dev/null || true
sleep 0.4
echo "--- coord.log (first 40 lines) ---"; head -40 coord.log
echo "--- w1.log ---"; head -15 w1.log
echo "--- list_by_workers.out ---"; cat list_by_workers.out
echo "--- submit_payload5.out ---"; cat submit_payload5.out
echo "--- submit_payload3.out ---"; cat submit_payload3.out
echo "--- list_after_submit.out ---"; cat list_after_submit.out

echo "################ 1214_B ################"
cd "$BASE/1214_B"
pkill -f "/dist_sys" 2>/dev/null || true
sleep 0.5
./dist_sys coordinator 19000 6 > coord.log 2>&1 & CPID=$!
sleep 0.6
./dist_sys worker 19000 w1 19101 > w1.log 2>&1 & W1=$!
./dist_sys worker 19000 w2 19102 > w2.log 2>&1 & W2=$!
sleep 1.2
./dist_sys client 19000 payload-5 --wait > submit_payload5.out 2>&1 || true
./dist_sys client 19000 payload-3 --wait > submit_payload3.out 2>&1 || true
kill $W1 $W2 2>/dev/null || true
sleep 0.3
kill $CPID 2>/dev/null || true
sleep 0.4
echo "--- coord.log (first 40 lines) ---"; head -40 coord.log
echo "--- w1.log ---"; head -15 w1.log
echo "--- submit_payload5.out ---"; cat submit_payload5.out
echo "--- submit_payload3.out ---"; cat submit_payload3.out
pkill -f "/dist_sys" 2>/dev/null || true
