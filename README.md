# ofdm-message-link：用 OFDM 傳影像與資料

把 webcam 的影像、或你自己程式的資料，經過一條 OFDM 無線 link 送到另一端。

這是一個用 GNU Radio 與 Python 寫的**教學用通訊系統範例**，讓你做兩件事：

1. **傳影像**：webcam → ffmpeg → OFDM link → ffplay，掉 packet 時畫面會破，link 品質一眼就看得出來。
2. **用 UDP 傳任何資料**：把 bytes 送進發送端的 UDP `:52001`，從接收端的 UDP `:52002` 拿出來。
   你的程式只要會開 socket，不需要懂底下的 OFDM。

過程中的 spectrum、constellation、SNR 與 packet loss 都會即時畫出來。

- **沒有硬體也能跑**：`--transport udp` 用本機 UDP 模擬 channel，不需要 SDR、root 或 GPU。
  下面的三個步驟全部可以在一台筆電上完成。
- **有 SDR 就能真的發射**：`--transport uhd` 支援 USRP B210、NI USRP-2901 與 USRP N210；
  `--transport pluto` 支援 ADALM-Pluto。哪些硬體在哪一版實測過，見[實測紀錄 8.11](docs/08-measurements.md#811-v230-實測pc-與-jetson-xavier-nx)。
- **可以自己加 SDR**：sample transport 是一個小介面，見 [新增一種 SDR](docs/05-add-a-new-sdr.md)。

TX 和 RX 是**兩個各自啟動的 process**，彼此只透過 sample transport 溝通，所以接收端顯示的內容
一定是真的從 waveform 解出來的。

[![System block diagram：上排 TX chain，右邊 channel，下排 RX chain](docs/images/ofdm-message-link-architecture.png)](https://s87315teve.github.io/ofdm-message-link/guide/)

> 👉 **互動導覽：<https://s87315teve.github.io/ofdm-message-link/guide/>**
> 點任何一個模組，看它做什麼、對應哪一段程式、在 GUI 的哪裡看得到；也可以調 message 大小與 MCS，
> 看 packet 怎麼一層層包起來。離線時用瀏覽器開 [`guide/index.html`](guide/index.html) 也一樣。

## 版本

| 版本 | 在哪裡 | 內容 |
|---|---|---|
| **v2.4.0**（目前） | branch `device-time-stamps`（尚未合併、尚未打 tag） | Plug-in 拿得到 B210 的裝置時間（給雙向對時用；上游只交出時間，不做對時）：reporter 可選的 `on_transmitted(report_seq, device_time_s)`（帶這份 report 的 burst 的 preamble 第一個 sample 上天線的裝置時間）與 `on_clock_pair(host_before_s, device_s, host_after_s)`（每秒最多一次，夾住發送端每個 burst 本來就讀的 `get_time_now`），`FeedbackReport.received_device_time_s`（帶這份 report 的 burst 的 preamble 起點，接收端的裝置時間；不需要 `--events`）。只有 UHD 有；udp、Pluto 不呼叫這兩個 hook，`received_device_time_s` 是 `None`。`UhdSampleSink` 多 `last_send_device_time`、`last_clock_pair`，BurstPolicy 多一個可選的 `on_air`，`ControlContext` 多 `device_time_s`，`MessageReceiver` 多 `set_device_clock`，`UhdSampleSource` 多 `device_time_at`（[3 章〈自訂 reporter〉](docs/03-your-own-app.md#自訂-reporter)）。也包含 v2.3.0 之後的 `--events` `nv_sig`／`nv_dec`。**相容：** 空中格式、設定檔、命令列都不變，可以和 v2.3.0 的 node 互通；沒有這些 hook 的 plug-in 行為不變 |
| **v2.3.0** | `main`，tag `v2.3.0` | 慢的接收端（Jetson）的效能：UHD 接收端預設先在 GNU Radio 裡把 samples 湊成 N 的整數倍才交給 Python，sink 到 decoder 的 queue 最多放 100 ms（PC 預設每個 sample 最多等 2 ms，和 v2.2.0 併 chunk 的上限一樣），所以 `chunks_received`、`queue_full_backpressure_events` 的尺度變了，不能和之前的 run 直接比；新增 `--rx-min-feed-samples`／`--rx-max-merge-wait-ms`（`acceleration.rx_min_feed_samples`／`rx_max_merge_wait_ms`，預設仍是 8192 samples、2 ms），以及附加用的 `jetson_rx_feed.yaml`（Jetson 接收端）與 `tx_to_jetson.yaml`（送往 Jetson 的 PC）；每次 feed 的 Python 工作變少、rate matching 重用算過的結果、`node_app` 的 `--stats-log`／`--la-log`／`--events` 改由背景 thread 寫（[7.10 節](docs/07-reference.md#710-效能開關與-native-模組)）。行為改變：udp 與 UHD 的 send 失敗時保留那個 burst，每 50 ms 重送，失敗超過 2 s 才丟（Pluto 照舊直接丟），新計數 `send_failures`、`dropped_send_failed`、`dropped_encode_failed`；`node_app` 用 link adaptation 當下的 MCS 判斷 burst 滿了沒有，所以 LA 的 MCS 高於啟動的 `--mcs` 時，有負載時延遲最多多一個 `min_burst_interval_ms`（預設 4 ms）；decode worker 死掉只回報一次，無視窗的 `node_app` 以 exit 4 結束；一個 burst 出錯不再卡住整個 decode pool；`--events` 多了 `sent`、`tx_dropped` 行，`--la-log` 的 `la` 行多了 `first_sequence`，格式版本仍是 1（[7.11 節](docs/07-reference.md#711-逐-burst-的接收事件--events)）；Ctrl-C 不再偶爾讓視窗卡住，也不會弄壞 decode pool。**相容：** 空中格式不變，v2.2.0 與 v2.3.0 的 node 可以互通；v2.2.0 的設定檔 v2.3.0 照樣讀，反過來 v2.2.0 會拒絕 v2.3.0 的 `default.yaml` 與 `jetson_rx_feed.yaml`（`acceleration` 的新 key），每台主機用自己版本的設定檔。v2.3.0 在現在的硬體上的實測，以及其他硬體最後在哪一版量過，見 [8.11 節](docs/08-measurements.md#811-v230-實測pc-與-jetson-xavier-nx) |
| **v2.2.0** | tag `v2.2.0` | 文件全面更新到 v2.x 的行為；實驗腳本改成跑 v2.x（不再相容 v1.0）；記錄 15.36 MS/s 單向實測（[8.10 節](docs/08-measurements.md#810-1536-mss-單向ni-usrp-2901--b21024402460-mhz)）。`acceleration.cpu_cores` 與 `acceleration.decode_workers` 開始生效（以前程式不讀），新增 `--cpu-cores`；優先順序：命令列 > 設定檔 > app 預設（thread 1、`rx_app` 4、`node_app` 3），每個 app 啟動時印一行實際的值與來源。**從 v2.0–v2.1.2 複製的設定檔若還寫著 `decode_workers: 1`、`cpu_cores: 4`，現在會真的用這兩個值**；`decode_workers: 0`（舊的「auto」）等於 app 預設。見 [7.2 節](docs/07-reference.md#72-設定檔) |
| **v2.1.2** | tag `v2.1.2` | 修正 `--events`：接收端停住一次只寫一組 `lock lost`／`acquired`（v2.1.1 會寫 2–5 組；缺口前 payload 結果晚回來的 burst 被當成重新收到對方），其他輸出不變，見 [7.11 節](docs/07-reference.md#711-逐-burst-的接收事件--events) |
| **v2.1.1** | tag `v2.1.1` | 修正 `--events`：接收端自己 overflow 超過逾時也會寫 `lock lost`（UHD 改用裝置時間計時，`lock` 行加 `dev_t`）；兩個量測選項，預設不變：`--tx-guard-us`（B210 每個 burst 前的零值保護段，預設仍是 250 µs）與 `--snr-fft-advance`（preamble SNR 的 FFT window 提早量，預設仍是 0）；`start` 行記下兩者的值，見 [7.9 節](docs/07-reference.md#79-node_app雙向-node-的命令列)、[7.11 節](docs/07-reference.md#711-逐-burst-的接收事件--events) |
| **v2.1.0** | tag `v2.1.0` | `node_app --events`：逐 burst 的接收事件（preamble SNR、雜訊變異數、clipping、header／payload／FCS 結果、裝置與主機時間，加上 gain、頻率、失鎖與 overflow），預設關閉，見 [7.11 節](docs/07-reference.md#711-逐-burst-的接收事件--events) |
| **v2.0.1** | tag [`v2.0.1`](https://github.com/s87315teve/ofdm-message-link/releases/tag/v2.0.1) | 修正 `node_app` 的 TX 規劃瓶頸（10 MS/s 雙向從每個方向 900/s 提高到至少 1600/s）；stats 加 wall-clock、平均 goodput／airtime 與 TX filter 讀回值；`experiments/duplex_fdd/judge_run.py` |
| **v2.0** | tag [`v2.0.0`](https://github.com/s87315teve/ofdm-message-link/releases/tag/v2.0.0) | 單向 `tx_app`／`rx_app`，加上雙向 FDD 的 `node_app`；C++ 加速（acquisition、header、Turbo、TX encode）；USRP 支援 15.36 MS/s |
| **v1.0** | branch [`v1.0`](https://github.com/s87315teve/ofdm-message-link/tree/v1.0)，tag [`v1.0.0`](https://github.com/s87315teve/ofdm-message-link/releases/tag/v1.0.0) | 只支援單向 link（TX → RX）。已凍結，不再更新 |

v2.0 的 RX 預設不收 v1.0 TX 送的舊格式；兩端版本要一致，或在 v2.0 的 RX 加
`--overlay configs/profiles/ota_2p45ghz.yaml --overlay configs/profiles/legacy_rx.yaml`
（給了 `--overlay` 就不再自動套用預設 profile，所以兩個都要寫）。切換版本：

```bash
git fetch --tags origin
git checkout v1.0      # 用 v1.0（只有單向）
git checkout main      # 用最新版
pip install -e .       # 切換後重新安裝，C++ 模組才會跟著版本
```

## 這個範例是什麼、不是什麼

`tx_app` 與 `rx_app` 這兩個視窗是**單向** link：只有 TX → RX，沒有回傳路徑。所以：

- **沒有 ACK、沒有重傳（ARQ）、沒有 TDD**。掉的 packet 就是掉了，不會自己回來。
- 這讓你可以直接觀察「channel 變差時會發生什麼事」，不會被重傳機制蓋掉。
- 畫面上的 throughput、loss、SNR 是觀察用的即時讀數，不是正式的系統效能量測。

兩個視窗最上方都會一直標示這一點。

另有一個**雙向**的 `node_app`：兩台 ADALM-Pluto（或兩台 USRP B210，`--transport uhd`）各跑一個，FDD（2420／2460 MHz）同時收發，每個方向仍是 UDP 語意
（沒有 ARQ），並且預設用 `olla` link adaptation 依 peer 回報的 SNR 與遺失調 MCS。每個方向可同時載
3.2 Mbit/s（MCS 12），同時傳兩路影像也實測過。用法見 [`docs/07-reference.md` 7.9](docs/07-reference.md#79-node_app雙向-node-的命令列)
與 [`docs/03-your-own-app.md` 3.4](docs/03-your-own-app.md#34-寫你自己的-link-adaptation-模組)，架構見
[`docs/01-architecture.md` 1.7](docs/01-architecture.md#17-雙向-nodenode_app)，設計與量測見
[`experiments/duplex_fdd/`](experiments/duplex_fdd/README.md)。

![兩個 node_app：A→B 2.420 GHz、B→A 2.460 GHz；每個 node 裡一個共用的 Pluto context、TX 與 RX chain、LinkController（BurstPolicy、ControlHandler、ReceiveObserver）、LinkAdaptation（預設 olla）與 FeedbackReporter](docs/images/ofdm-message-link-duplex.png)

不用 radio 也能在一台 PC 上跑雙向 link（`--transport udp` 是預設）：

```bash
python -m ofdm_message_link.node_app --node-id 1     # 終端機 1；送給它的 bytes 進 UDP 52211
python -m ofdm_message_link.node_app --node-id 2     # 終端機 2；node 1 送來的從 UDP 52222 出去
```

## 安裝

需要 Linux（在 Ubuntu 上開發與測試）與 [conda](https://docs.conda.io/)（Miniconda 或 Anaconda 都可以）。

```bash
git clone https://github.com/s87315teve/ofdm-message-link.git
cd ofdm-message-link

conda env create -f environment.yml      # 第一次約需數分鐘；GNU Radio、UHD、libiio、PyQt5 都在裡面
conda activate ofdm-message-link
pip install -e .                         # 會編譯 C++ 的 Turbo decoder 與 acquisition、header、TX 的 native 模組

python -m pytest -q                      # 選用：確認安裝正確，全部應該通過
```

之後每開一個新的終端機，都要先 `cd` 到這個資料夾並 `conda activate ofdm-message-link`。
**所有指令都從 repository root 執行**（程式用相對路徑讀 `configs/`）。

## 三步上手（不需要硬體）

### 第一步：先讓 link 通

開**兩個終端機**。

**① 終端機 1：接收端**（先開，它要先佔住 sample transport 的 port）：

```bash
python -m ofdm_message_link.rx_app --snr-db 20
```

**② 終端機 2：發送端**：

```bash
python -m ofdm_message_link.tx_app
```

**③ 在發送端視窗的輸入框打字、按 Enter。** 接收端視窗會列出這則訊息、更新 constellation 與 spectrum，
並累加統計。`--snr-db 20` 讓接收端加上 AWGN，constellation 才看得出 noise 擴散。

| 發送端 | 接收端 |
|---|---|
| ![Transmitter window: top cards with an OK light and SIMULATED badge, MCS 8 (QPSK 1/3) selected, the 60-second goodput curve and the Log tab listing sent messages](docs/images/ofdm-message-link-tx.png) | ![Receiver window: GOOD light at 15.4 dB SNR with 0.00 % loss on MCS 8, the 60-second goodput and SNR curve and the Signal tab with a four-cluster QPSK constellation](docs/images/ofdm-message-link-rx.png) |

兩個視窗先不要關，下面兩步會繼續用。

### 第二步：用 UDP 傳你自己的資料

再開兩個終端機：

```bash
# 終端機 3：收。印出從 link 另一端出來的每一則 message
python -m ofdm_message_link.udp_recv

# 終端機 4：送
python -m ofdm_message_link.udp_send "Hello over OFDM!"
python -m ofdm_message_link.udp_send '{"altitude": 150.3, "velocity": 18.7}'
python -m ofdm_message_link.udp_send --file /path/to/photo.jpg
```

自己的程式也只要幾行：

```python
import socket
socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"hi", ("127.0.0.1", 52001))
```

一個 UDP datagram 就是一則 message。大於 968 bytes 的 message 會自動切成多個 fragment、在接收端組回來。

### 第三步：傳影像

把 `udp_recv` 關掉（終端機 3 按 Ctrl-C），並把接收端**重新啟動**，讓它把資料轉到 ffplay 用的 port：

```bash
# 終端機 1：接收端（Ctrl-C 關掉原本的，改用這行）
python -m ofdm_message_link.rx_app --snr-db 20 --egress-port 52012

# 終端機 3：播放
ffplay -fflags nobuffer -flags low_delay -framedrop \
    "udp://127.0.0.1:52012?fifo_size=100000&overrun_nonfatal=1"

# 終端機 4：webcam → H.264 → 752-byte UDP datagram
ffmpeg -nostdin -f v4l2 -input_format mjpeg -video_size 1280x720 -framerate 15 -i /dev/video0 \
    -vf format=yuv420p -c:v libx264 -preset ultrafast -tune zerolatency \
    -b:v 750k -maxrate 750k -minrate 750k -bufsize 375k \
    -x264-params "nal-hrd=cbr:force-cfr=1:intra-refresh=1:keyint=30:repeat-headers=1" \
    -muxrate 832k -f mpegts "udp://127.0.0.1:52001?pkt_size=752"
```

ffplay 的視窗會出現 webcam 的畫面。沒有 webcam 的話，把 `-f v4l2 -input_format mjpeg -video_size
1280x720 -framerate 15 -i /dev/video0` 換成 `-re -f lavfi -i testsrc=size=1280x720:rate=15`，
會送出測試圖樣。

**現在可以動手試：**

1. 把接收端的 `--snr-db` 降到 8 再重開，看畫面什麼時候開始破、`Link` light 怎麼變色。
2. 在 TX 視窗的 `MCS for next message` 選單換成 MCS 12（16QAM 1/2），同樣的 SNR 下比較畫面。
3. MCS 10 以上能承載比較高的 bitrate：把 ffmpeg 的 `750k`／`375k`／`832k` 換成 `1300k`／`650k`／`1440k`
   （需要較高的 SNR）。

每個參數為什麼這樣設、怎麼選 MCS 與 bitrate、一鍵啟動的腳本，見
[用 UDP 傳資料與傳影像](docs/03-your-own-app.md)。

### 換成真的 SDR

上面三步把 `--transport udp` 換成 `--transport uhd` 或 `--transport pluto`，就是真的無線傳輸。
**發射前請先讀[用真的 SDR 發射](docs/04-ota-hardware.md)**：先用 cable 加 attenuator，
並向指導老師確認可以使用的頻段與功率。

## 接下來讀什麼

要傳影像或資料，直接看第 3 篇。想弄懂原理，從第 1 篇開始。前三篇不需要硬體。

| # | 文件 | 內容 |
|---|---|---|
| 1 | [系統架構](docs/01-architecture.md) | OFDM、FEC、MCS 各自解決什麼問題；每個 block 做什麼、在哪個檔案 |
| 2 | [看懂 GUI](docs/02-gui.md) | Spectrum 與 constellation 怎麼讀、怎麼量 packet loss、每個統計數字的意義與限制 |
| **3** | **[用 UDP 傳資料與傳影像](docs/03-your-own-app.md)** | **用 UDP socket 收送資料；webcam 影像串流的完整說明與一鍵腳本** |
| 4 | [用真的 SDR 發射](docs/04-ota-hardware.md) | **發射前必讀的注意事項**；USRP 與 ADALM-Pluto 的設定 |
| 5 | [新增一種 SDR](docs/05-add-a-new-sdr.md) | Sample transport 的介面，以及加一種新裝置要改哪幾個地方 |
| 6 | [收不到東西？](docs/06-troubleshooting.md) | 照順序檢查的排錯清單 |
| 7 | [參考資料](docs/07-reference.md) | 全部的命令列參數、MCS 表、設計上的技術細節 |
| 8 | [實測紀錄](docs/08-measurements.md) | 實機 OTA 的量測結果，以及完整的 [throughput 實驗報告](experiments/ota_udp_throughput/README.md)（舊格式）與 [wire v5 報告](experiments/tx_v5/README.md) |

## 專案結構

```
ofdm-message-link/
├── src/
│   ├── ofdm_message_link/   應用程式：兩個視窗、雙向 node_app、datagram、sample transport、GUI、la/（link adaptation）
│   └── ofdm_link/           PHY library：FEC、OFDM、synchronization、equalization，以及 USRP 介面
├── configs/                 設定檔：default.yaml 加上 profiles/ 裡的一個 profile；la/ 是 SNR threshold 表
├── docs/                    上表的文件
├── guide/                   互動導覽（純 HTML/JS，不需要 server）
├── experiments/             量測腳本與報告
├── scripts/                 webcam 影像 demo 的一鍵腳本
└── tests/                   測試：全部不需要硬體、display 或 root
```

兩個 package 的分工：**`ofdm_message_link` 只處理 bytes、視窗與 radio 的選擇；`ofdm_link.phy` 才是
把 bytes 變成 waveform 的地方。** 想研究 OFDM 或 FEC 的實作，讀 `src/ofdm_link/phy/`；想改 GUI
或加新的 SDR，讀 `src/ofdm_message_link/`。

## 測試

```bash
python -m pytest -q
```

全部 headless：不需要 SDR、display 或 root。修改程式之後先跑一次，可以馬上知道有沒有弄壞既有行為。
`tests/phy/` 測 PHY 的每一層，`tests/app/` 測應用程式（包含用上面的指令實際啟動兩個 app）。
`OFDM_LINK_NATIVE=python python -m pytest -q` 讓每個 native 模組都改走 Python 參考實作，用來確認兩條路徑都對。

## 效能開關

Acquisition、header probe、Turbo decoder 與發送端的 encode 有 C++ 版（`pip install -e .` 會編），每一塊都能用
`--native-backend` 或 `OFDM_LINK_NATIVE*` 換回 Python 參考實作。`--cpu-affinity`、`--realtime[=PRIO]`、
`--overload-protection` 都是選用的，**預設全部關閉**；過載保護在量測時一律不開。Decode worker 數與 NumPy 的
thread 數可以用 `--decode-workers`／`--cpu-cores` 或設定檔的 `acceleration.decode_workers`／`cpu_cores` 調整，
預設值不變（[7.2 節](docs/07-reference.md#72-設定檔)）。接收端把短 chunk 併成多大的 feed、最多等多久，可以用
`--rx-min-feed-samples`／`--rx-max-merge-wait-ms` 或 `acceleration.rx_min_feed_samples`／`rx_max_merge_wait_ms`
調整；預設（PC）是 8192 samples、2 ms，Jetson 建議 65536、15 ms：接收端的 `--overlay` 會取代預設 profile，所以先寫出
profile，再加 `--overlay configs/profiles/jetson_rx_feed.yaml`。在 Xavier NX + B210、5 MS/s 量到單向 200/s 遺失 0 %
（預設約 0.3 %）、雙向 50/25 的 PC→Jetson 1.3 %（預設 9.2 %，各一次）；飽和點（單向約 300/s）不變，單向時推測是
Jetson 的總 CPU 不夠，雙向的瓶頸還沒找到（量測條件見 [7.10 節](docs/07-reference.md#710-效能開關與-native-模組)）。UHD 接收端也用同一組值：GNU Radio 先把 samples
湊成 N 的整數倍才交給 Python（N = min(feed 大小, 等待時間內的 samples, 每次上限)，例如 Jetson 在 5 MS/s 是 65536），
Python sink 每秒被呼叫的次數從約 843 次降到約 76 次。分組時接收端不再為了湊 feed 等待，每次 feed 平常就是 N（上限壓住 N
時會比 feed 設定小）；sink 到 decoder 之間的 queue 最多放 100 ms 的 samples。所以
`chunks_received` 與 `queue_full_backpressure_events` 的數字尺度和之前版本不同（7.10 節）。

送往 Jetson 的 PC 發送端（`tx_app`，或雙向時 PC 的 `node_app`）可以再加
`--overlay configs/profiles/tx_to_jetson.yaml`（一樣接在 profile 後面）：只把 `mac.aggregation.min_burst_interval_ms`
從預設的 4 ms 改成 25 ms，burst 變少、每個裝比較多，Jetson 每個 burst 的固定成本付得比較少。程式預設不變，兩台 PC 之間
不用加。Xavier NX + B210、5 MS/s、MCS 12，跟量測 harness 原本的 PC TX 設定（單向 wait 20 ms、雙向 interval 20 ms）比，
各 3 次：PC→Jetson 遺失單向 300/s 7.9 % → 2.6 %、雙向 100/50 15.5 % → 5.2 %、雙向 50/25 0.13 % → 0 %，單向 200/s 兩者都是
0 %；換掉 wait 20 讓 20/s 的延遲中位數少約 20 ms。代價是有負載時延遲變長：單向 300/s 中位數多 43 ms、200/s 多 8 ms。
舊的 SDR 擺放上量到同樣的方向（[7.10 節](docs/07-reference.md#710-效能開關與-native-模組)）。

**v2.0 的預設值：** aggregation 最多 32 個 subframe、PSDU 最多 16384 byte；RX 只找 wire v5（legacy acquisition 關）。
要收 v1.0 的 TX，RX 加 `--overlay configs/profiles/ota_2p45ghz.yaml --overlay configs/profiles/legacy_rx.yaml`。細節見
[7.10 節](docs/07-reference.md#710-效能開關與-native-模組)。

## License

[GPL-3.0-or-later](LICENSE)。
