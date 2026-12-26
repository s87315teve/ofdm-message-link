# 遠距開頭（MCS 20–23）離線關卡 L-A：遺失率、認錯、偵測的核心用量

只算，不開 radio、不起 node。模組是 `src/ofdm_link/phy/sync_long.py`（偵測）與 `opening_long.py`（開頭收發），還沒接進串流接收端。先在 repo 根目錄 `python setup.py build_ext --inplace`。每一份各用一核、互不相干、亂數種子固定，結果是 JSON。

| 檔案 | 關卡 | 做什麼 | 份數 | 一份多久（單核） |
|---|---|---|---:|---|
| `long_chain.py` | L-A ①②④ | MCS 20–23 整條鏈的遺失率，與在哪一環丟的：白雜訊、20 km/h 多路徑、相位雜訊、截波、直流、中途雜訊變大（自己發射）、全部一起；MCS 24 當對照 | 35 | 55 秒 |
| `false_long.py` | L-A ③ | 不是長前導的東西會不會被接受：純雜訊、單音、錄音、短開頭的 burst；反過來長 burst 進短偵測器 | 8，加錄音每檔 1 份 | 約 1 分鐘（估的） |
| `detector_speed.py` | L-A ⑤ | 偵測在 10 MS/s 用幾顆核心；x86-64 與 aarch64 都要跑 | 1 | 約 20 秒（估的） |

```bash
cd experiments/v6_long
IQ=<放 iq_*.iq16 的資料夾>
python detector_speed.py --out results/speed_$(uname -m).json
python long_chain.py list | xargs -P 4 -I{} python long_chain.py run {} --out results/chain
python long_chain.py report results/chain
python false_long.py list --iq $IQ | xargs -P 4 -L 1 python false_long.py run --out results/false --iq $IQ
python false_long.py report results/false
```

- SNR 是 preamble SNR，和程式回報的同一個定義。
- `long_chain.py` 一份跑到時間到為止，所以次數隨機器快慢變，記在 JSON。
- 參考模擬（NumPy、還沒寫這些模組時做的）在 PRISM 的 `results/lotus_pond/2026-12-26_phy_upgrade/remote_sim_summary.txt`：白雜訊、900 B、MCS 20 的 1 % 門檻是 −6.4 dB。
