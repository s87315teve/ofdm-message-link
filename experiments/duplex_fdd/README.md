# 雙向 FDD：`node_app`、link adaptation 與實機量測

什麼時候讀：要跑或改雙向的 `node_app`、它的 link adaptation（LA），或要引用雙向的實測數字時。
這裡是用法與結論；每一節的完整數據、設計細節與審查紀錄在[原文](../../docs/archive/experiments/duplex_fdd/README.md)（同樣的節號）。

一台 SDR 一個 `node_app` process，在一個頻率發、另一個頻率收（FDD），每個 burst 帶回 feedback，讓對方的 LA 為每個 burst 選 MCS。
**語意仍是 UDP**：掉了的 datagram 不重送；ARQ 只有提案（第 5 節）。`tx_app`、`rx_app` 不受影響：沒有設定 hook 時送出的 burst bit 相同（golden-hash 測試）。

數字分三種，每處都標明：**實測**（真的 run，有結果檔）、**模擬**（測試或 review script 的假 link）、**預測**（模型算的，沒有量）。
兩台 ADALM-Pluto（韌體 v0.39）：`…1e6e77` = node 1 = A，`…1ef9c6` = node 2 = B。A→B 是 2420 MHz，B→A 是 2460 MHz。

## 1. 結論

| 項目 | 結果 |
|---|---|
| 頻率 | FDD：node 1 TX 2420／RX 2460 MHz，node 2 相反（`configs/profiles/duplex_fdd_2420_2460.yaml`），備用 2405／2475 |
| 自干擾（M1，實測） | 間距 20／40／70 MHz、RX gain 15／30 dB 都量不到：底噪上升 ≤ 0.15 dB、peer SNR 下降 ≤ 0.6 dB；不需要 LBT |
| 一台 SDR 一個 process | TX 與 RX 在同一個 engine 子 process；Pluto 共用一個 libiio context（第二個 context 會 EBUSY）；有視窗與 `--headless` |
| UDP ports | `base = 52200 + 10·node_id`：node 1 的 ingress／egress／control／UDP sample 是 52211–52214，node 2 是 52221–52224 |
| 可替換的 LA 與 reporter | `LinkAdaptation`、`FeedbackReporter` 是 `typing.Protocol`；`--link-adaptation fixed\|olla\|arf\|module:Class\|file.py:Class`、`--feedback-reporter` |
| Feedback | 每個 burst 的第一個 MPDU 是有 `version` 的 CONTROL frame；沒資料時送 control-only burst（MCS 8，0.51 ms） |
| 預設 LA | 兩個 loop 的 OLLA，`target_loss=0.01`，從 `--mcs-index` 開始 |

- **限制是 USB 與 CPU，不是 RF。** Pluto 同時以 5 MS/s 接收時，USB 2.0 只讓 TX 推到 duty 約 0.78，所以 `--tx-duty-cap` 預設 0.7（M0，實測）。同時接收時 TX airtime 上限 0.66–0.70，低 MCS 會在發送端掉 datagram。
- **雙向不比單向多掉（M2，實測）**：MCS 12 在 −5／0 dB 遺失 0%／0.86%（各 3.25 Mbit/s）。雙向延遲較高（p50 最高 637 ms，單向約 100 ms），因為發送端接近 airtime 上限。B→A（Wi-Fi channel 11）有約 0.8–1.15% 的遺失下限。
- **路徑不對稱約 6 dB**（Pluto）：同樣 SNR，B→A 要多約 6 dB TX gain。
- **LA 跟著 gain 變化（M3，實測）**：A 的 gain −5 → −20 → −5 dB，OLLA 整個 run 3.19–3.23 Mbit/s，優於每個固定 MCS（最好的固定 12 是 2.92）。降階後頭 1.5 秒掉 188–209 個 subframe，之後在 1% 目標上。
- **la-tune 之後（M3b，實測）**：頭 1.5 秒降到 91–108 個 subframe、段遺失 2.27–2.40%、到 MCS ≤ 10 只要 0.16–0.22 秒；剩下的是 feedback 來回約 0.13 秒。
- **雙向影像（M4，實測）**：750 與 1300 kbit/s 兩端都解出完整 60 秒（877–884 frame）。
- **兩台 USRP B210（`--transport uhd`，實測）**：TX 80 dB、MCS 12、每方向 450/s，遺失 0.00%／0.01%；MCS 16、800/s 是 0.08%／0.04%（5.76 Mbit/s）。10 MS/s 雙向在 v2.0.1 修好 TX 規劃後到每方向 1600/s 遺失 0.03%／0.02%（11.52 Mbit/s）。
- **審查找到 7 個 LA／link 的 bug，全部修了**，每個都有先失敗後通過的測試（模擬）。

## 2. 做法

### 2.1 自干擾與頻率（M0、M1）

先量 USB（`usb_capacity.py`）與自干擾（`si_scan.py`），再決定頻率：FDD 2420／2460、RX gain 15 dB、analog BW 5 MHz。判定規則見原文 2.1。

### 2.2 `node_app` 架構

![兩個 node_app：A→B 2.420 GHz、B→A 2.460 GHz；每個 node 裡一個共用的 Pluto context、TX 與 RX chain、LinkController、LinkAdaptation 與 FeedbackReporter](../../docs/images/ofdm-message-link-duplex.png)

- 一個 engine 子 process 跑兩個方向（`node_engine.py`），重用單向 app 的 `TransmitWorker`、`ReceiveWorker`、decode pool 與 UDP ingress／egress。`LinkController` 同時是 burst policy、control handler 與 RX observer。
- **Pluto**：`pluto.SharedPlutoContext` 把一個 libiio context 租給 sink 與 source；TX 先開、先停，context 關掉前 TX attenuator 已回到最小輸出。
- **B210**（`--transport uhd`）：一台 B210 一個 node，TX 在 RF A、RX 在 RF B；TX LO 預設偏 8 MHz、TX analog filter 至少 25 MHz（`node_engine.py` 的預設，理由見第 4.6 節）。
- **`--transport udp`**：兩個 node 在同一台 PC 互送 samples，不需要 radio。
- **Headless**：每 0.5 秒寫一行 stats；`--gain-profile` 準時改 TX gain；localhost 的 JSON control socket（`set_gain`、`set_mcs`、`set_la`、`mark`、`stats`、`stop`）。SIGTERM 或 `--duration` 到時先停 TX 再停 RX，exit 0；radio 啟動失敗 exit 2，engine 中途結束 exit 3。
- decode workers 預設 3（兩個 node 常在同一台 PC）。命令列見 [docs/07 7.9](../../docs/07-reference.md#79-node_app雙向-node-的命令列)，架構見 [docs/01 1.7](../../docs/01-architecture.md#17-雙向-nodenode_app)，視窗見 [docs/02 2.8](../../docs/02-gui.md#28-雙向-node-的視窗node_app)。

### 2.3 LA 的介面與 2.4 wire format

LA 套件在 `src/ofdm_message_link/la/`；怎麼寫自己的模組見 [docs/03 3.4](../../docs/03-your-own-app.md#34-寫你自己的-link-adaptation-模組)。CONTROL frame 的格式見 [docs/07](../../docs/07-reference.md)。審查修的問題（2.5）與決策紀錄（2.6）在原文。

## 3. 怎麼跑

**會發射。** 每支硬體腳本都要 `--enable-rf`；第一次接天線或改了接線時，照 [docs/04 4.1](../../docs/04-ota-hardware.md) 從低 gain 開始。
每個 run 先拿 `flock /tmp/ofdm_hw.lock`（一次一個重的工作），1 分鐘 load average < 4 才開始、超過 8 標為無效；只 kill 自己啟動的 PID。
所有 Python 以 `OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1` 執行。

```bash
# 一次雙向 run：兩個 headless node_app，每個方向一個 udp_load.py
bash experiments/duplex_fdd/run_duplex.sh --enable-rf --out <run> --mcs 12 --la fixed --rate-ab 450 --rate-ba 450 --duration 60
bash experiments/duplex_fdd/run_duplex.sh --enable-rf --transport uhd --out <run> --mcs 12 --la fixed --tx-gain 80 --rx-gain 30 --rate-ab 450 --rate-ba 450 --duration 180
bash experiments/duplex_fdd/run_matrix.sh fixed|la --out-root <dir> --enable-rf     # M2、M3 的 matrix；--dry-run 印計畫
bash experiments/duplex_fdd/video_duplex.sh --enable-rf --out <run>                 # M4 雙向影像
python experiments/duplex_fdd/summarize_duplex.py <run>...    # summary.json、summary.md、PNG
python experiments/duplex_fdd/step_metrics.py <run>...        # 每個 gain step 後的遺失與到目標 MCS 的時間
python experiments/duplex_fdd/judge_run.py <run>...           # PASS／FAIL，寫 <run>/judge.json
```

`judge_run.py` 的判準：遺失 > 1%、缺 load 結果或 stats 就 FAIL；計數器（overflow、backpressure、underflow、late、被拒的 burst、ingress 丟棄）最後 3 個完整分鐘嚴格上升、而且最後一分鐘超過前面中位數的 2 倍且多 3 個以上才算「持續上升」；只有一分鐘高的尖峰列在 `spikes`。

**B210 桌上測試的 TX gain**：已接好、確認過、**沒有接功率放大器**的桌上空中測試，TX gain 從最大值（89.75 dB）開始往下調；看到 clipping（樣本頂到滿刻度，或 gain 往上 SNR 反而變差）就往下調。
**接上放大器或到戶外時不從最大值開始**：先登記放大器規格、量過 TX 80–85 dB 時實際的發射功率（兩件都還沒做）。

量測規則：`--overload-protection` 一律 `off`（預設）；`--realtime` 只在要量 RT 本身時開，並記在 run 的 meta；B210 量測加 `configs/profiles/b210_measurement.yaml`。

## 4. 數據

| 節 | 量測 | 重點（全部實測，除非註明） |
|---|---|---|
| 4.1 | M0：USB | Pluto 5 MS/s 收時 TX duty 上限約 0.78；`…1e6e77` 在這個上限每分鐘 overflow 177–224 次，`…1ef9c6` 不會 |
| 4.2 | M1：自干擾 | 量不到 SI（見第 1 節）；每個 phase 只有 200 個 burst，不能排除 < 0.5 dB 的影響 |
| 4.3 | M2：固定 MCS，雙向 | MCS 12：−5／0 dB 0%／0.86%，−12.5／−6.5 dB 0.02%／3%，−20／−14 dB 25%／60%；雙向與單向的遺失差 ≤ 0.7 個百分點、SNR 差 ≤ 0.2 dB |
| 4.4 | M3、la-tune、M3b | OLLA 3.19–3.23 Mbit/s、p50 61–72 ms；固定 12／15／10／8 是 2.92／2.64／2.22／1.13 Mbit/s；M3b 整個 run A→B 3.23／3.27 Mbit/s |
| 4.5 | M4：雙向影像 | A→B corrupt 行 2／4、MCS 17；B→A corrupt 行 96／155（ch 11 的遺失下限），OLLA 在約 MCS 10 |
| 4.6 | 兩台 USRP B210 | TX 68 dB、MCS 12、450/s、180 秒：遺失 1.77%／2.30%、p50 96–98 ms、overflow 0。修正前 25–30%，是 RX sink 在 queue 滿時忙等 GIL（`6a063d9` 改成最多等 5 ms 的 blocking put）。TX LO 不偏移時洩漏落在對方 RX 中心約 2.4 kHz，淹沒 acquisition，所以偏 8 MHz |
| 4.7 | B210 重測，TX 80 dB | 單向 5 MS/s MCS 17 到約 10.6 Mbit/s、遺失 ≤ 0.81%；10 MS/s 單向約 18 Mbit/s、≤ 0.83%（8 個 decode workers）；20 MS/s 單向與當時的 10 MS/s 雙向不能用（收端 CPU）。USB 不是 1x1 的限制：5–30.72 MS/s 都 0 overflow。A→B 比 B→A 弱約 12 dB。TX gain 程序見第 3 節 |
| 4.8 | CPU 加速與 v2.0.1 | native acquisition、header probe、Turbo、TX encode（開關見 [docs/07 7.10](../../docs/07-reference.md#710-效能開關與-native-模組)），與 Python 參考實作的輸出相同；v2.0.1 修了 TX 規劃瓶頸，10 MS/s 雙向從每方向 900/s 到至少 1600/s，5 MS/s 停在 airtime 上限（1600/s 6.7%，FAIL） |

每一節的完整表格、指令與限制在[原文](../../docs/archive/experiments/duplex_fdd/README.md)。

## 5. ARQ 提案（沒有實作）

LTE RLC AM（TS 36.322）式的設計：要完整送達的流量走另一組 ports（node 1 的 ingress 52215、egress 52216），原本的 ports 保持 UDP 語意。
RLC 的 SN 是獨立序號空間，重送的 PDU 拿新的 PHY sequence，所以 LA 量到的通道遺失不受重送影響；STATUS 走 `pdu_type 3`。完整提案在原文第 5 節。

## 6. 檔案

| 檔案 | 內容 |
|---|---|
| `usb_capacity.py`、`si_scan.py` | M0（USB 頻寬、第二個 context 的 probe）；M1（自干擾、離線解碼、判定） |
| `hw_common.py`、`cpu_multi.py`、`write_meta.py` | 硬體腳本共用（hardware lock、load gate、meta）；每個 node 的 CPU 取樣；`meta.json` |
| `run_duplex.sh`、`run_matrix.sh` | 一次雙向 run；M2、M3 的 matrix |
| `video_duplex.sh`、`video_counts.py` | M4 雙向影像與 corrupt／error 計數 |
| `summarize_duplex.py`、`run_table.py`、`segment_table.py`、`step_metrics.py`、`judge_run.py` | 結果整理、表格、每個 gain step 的指標、PASS／FAIL |
| `results/` | `usb/`、`usb_duty/`、`si/`、`m2/`、`m3/`、`m3b/`、`m4/`、`b210/`；4.7 與 v2.0.1 的原始資料在本機 `runs/`，不進版控 |

測試在 `tests/app/`：`test_la_*.py`、`test_control_wire.py`、`test_link_control.py`、`test_tx_policy.py`（golden hash）、`test_rx_observer.py`、`test_node_*.py`、`test_pluto_shared.py`、`test_config_duplex.py`、`test_duplex_experiments.py`、`test_summarize_duplex.py`。

## 7. 證據邊界

- M0–M4 只有 Pluto 對 Pluto、一個擺放、一天、一組頻率；每點多半只跑一次，延遲含 TX 排隊、收發在同一台 PC。
- B210 只有固定 MCS 的 run（4.6、4.7、v2.0.1），沒有 real-time priority（4.7）；OLLA、gain step、影像沒在 B210 上跑；N210 沒跑 `node_app`。B210 與 Pluto 的 gain 尺度不同，數字不能直接對照。
- B210 node 的 engine 約 0.91 core，離 1 core 的 GIL 上限不遠；`split` layout、LBT 只有設計，ARQ 只有提案。
- 2420／2460 在 Wi-Fi channel 1／11 裡，遺失含 Wi-Fi 的部分，沒有分開。
- 0.7 的 duty 上限是這兩台 Pluto、這台 PC 的 USB 拓撲量出來的。
- 審查修的 bug 的數字來自 review script 與單元測試的假 link，不是硬體。
