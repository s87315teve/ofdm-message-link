# 新空中格式的資料段：挑中間訓練符號、通道估計損失、速度

模組是 `src/ofdm_link/phy/payload_ofdm.py`、`payload_channel.py`、`payload_layout.py`。這裡的程式都不用 radio，也不含 FEC。

| 檔案 | 做什麼 |
|---|---|
| `pick_midamble.py` | 找峰均比最低的 Gold 序列初值，結果寫進 `MIDAMBLE_GOLD_INIT` 與單元測試 |
| `channel_loss.py` | 和「完全知道通道與雜訊」的接收端比，軟資訊差幾 dB：靜止、20、40 km/h，與頻偏、直流洩漏、截波、相位雜訊、中途雜訊變大 |
| `speed.py` | 單核心調變、解調時間（MCS 46） |

在 repo 根目錄，先 `python setup.py build_ext --inplace`。`channel_loss.py` 每份各用一核、互不相干，可以同時跑；亂數種子固定：

```bash
python experiments/v6_payload/pick_midamble.py --out midamble.json
python experiments/v6_payload/channel_loss.py list | xargs -P 8 -I{} python experiments/v6_payload/channel_loss.py run {} --out loss
python experiments/v6_payload/channel_loss.py report loss
python experiments/v6_payload/speed.py --out speed.json
```

對照值：`channel_loss.py` 的損失含相位追蹤、雜訊估計與軟資訊刻度的誤差，不只通道估計。
