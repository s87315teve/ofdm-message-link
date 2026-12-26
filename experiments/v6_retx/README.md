# 自動重送（`link.retx`）的關卡 R：兩個 node 走 UDP

不開 radio，**會起 node**。`gate_r_udp.py` 在兩個 node 中間當轉送程式：每個 burst 晚 20 ms 到（和 B210 的 TX lead 一樣），再依情境
弄丟或弄壞一些。每個情境 `arq` 與 `off` 各跑一次，種子固定，一次約 25 秒、用 2 核。

情境（`clean`、`blocks`、`bursts`、`outage`、`status`、`stall`、`restart1`、`restart2`、`alone`、`slow`、`overload`）與通過條件寫在程式開頭。量的是：第一次傳送的遺失、
重送之後的遺失、第一次就到與重送才到的延遲、重送與 STATUS 各占多少空中時間、兩端最多留了多少東西。

```bash
cd experiments/v6_link; OUT=<結果資料夾>
taskset -c 0-1 python batch.py ../v6_retx/gate_r_udp.py --out $OUT --jobs 1
python ../v6_retx/gate_r_udp.py report $OUT
```

延遲包含轉送的 20 ms，與兩個 node 擠在 2 核上的時間；要看的是同一個情境 `arq` 與 `off` 的差別，不是絕對值。
