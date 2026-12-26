# 遠距開頭（MCS 20–23）離線關卡 L-A：遺失率、認錯、偵測的核心用量

只算，不開 radio、不起 node。模組是 `src/ofdm_link/phy/sync_long.py`（偵測）與 `opening_long.py`（開頭收發），還沒接進串流接收端。先在 repo 根目錄 `python setup.py build_ext --inplace`。每一份各用一核、互不相干、亂數種子固定，結果是 JSON。

| 檔案 | 關卡 | 做什麼 | 份數 | 一份多久（單核） |
|---|---|---|---:|---|
| `long_chain.py` | L-A ②④ | MCS 20–23 整條鏈的遺失率，與在哪一環丟的：白雜訊、20 km/h 多路徑、相位雜訊、截波、直流、中途雜訊變大（自己發射）、全部一起；MCS 24 當對照 | 35 | 預設 55 秒 |
| `opening_limit.py` | L-A ①④ | 只有開頭：偵測、標頭各從多少 dB 開始壞。整條鏈在資料全丟時就停了，看不到這一段 | 10 | 110 秒 |
| `false_long.py` | L-A ③ | 不是長前導的東西會不會被接受：純雜訊、單音、錄音、短開頭的 burst；反過來長 burst 進短偵測器。每種都要滿 60 秒的訊號 | 8，加錄音每檔 1 份 | 雜訊、單音、錄音約半分鐘，其餘 200 秒 |
| `detector_speed.py` | L-A ⑤ | 偵測在 10 MS/s 用幾顆核心；x86-64 與 aarch64 都要跑，綁一顆核心 | 1 | 約 10 秒 |

三支分批的都用 `../v6_link/batch.py` 跑：隨時可以停（Ctrl-C 或 SIGTERM），同一行指令再下一次就從沒跑完的接著跑。

```bash
cd experiments/v6_link
IQ=<放 iq_*.iq16 的資料夾>; OUT=<結果資料夾>
taskset -c 2 python ../v6_long/detector_speed.py --signal-seconds 5 --out $OUT/speed_$(uname -m).json
python batch.py ../v6_long/long_chain.py --out $OUT/chain --jobs 4 -- --seconds 110
python batch.py ../v6_long/opening_limit.py --out $OUT/opening --jobs 4
python batch.py ../v6_long/false_long.py --out $OUT/false --jobs 4 \
    --only $(python ../v6_long/false_long.py list --iq $IQ) -- --iq $IQ
for part in chain:long_chain opening:opening_limit false:false_long; do
    python ../v6_long/${part#*:}.py report $OUT/${part%:*}
done
```

- SNR 是 preamble SNR，和程式回報的同一個定義。
- `long_chain.py`、`opening_limit.py` 與 `false_long.py` 的 short、long 都是跑到時間到為止，所以次數隨機器快慢變，記在 JSON。
- 參考模擬（NumPy、還沒寫這些模組時做的）在 PRISM 的 `results/lotus_pond/2026-12-26_phy_upgrade/remote_sim_summary.txt`：白雜訊、900 B、MCS 20 的 1 % 門檻是 −6.4 dB。12-26 用這裡的程式跑的結果在同一層的 `long_p5/`。
