# ofdm-message-link：用 OFDM 傳影像與資料

把 webcam 的影像、或你自己程式的資料，經過一條 OFDM 無線 link 送到另一端。

這是用 GNU Radio 與 Python 寫的**教學用通訊系統範例**：把 bytes 送進發送端的 UDP `:52001`，從接收端的 UDP `:52002` 拿出來，
不需要懂底下的 OFDM；也能傳 webcam 影像。spectrum、constellation、SNR 與 packet loss 都會即時畫出來。

- **沒有硬體也能跑**：`--transport udp` 用本機 UDP 模擬 channel，不需要 SDR、root 或 GPU。
- **有 SDR 就能真的發射**：`--transport uhd` 支援 USRP B210、NI USRP-2901 與 USRP N210；
  `--transport pluto` 支援 ADALM-Pluto。哪些硬體在哪一版實測過，見[實測紀錄 8.11](docs/08-measurements.md#811-v230-實測pc-與-jetson-xavier-nx)。
- **可以自己加 SDR**：sample transport 是一個小介面，見 [新增一種 SDR](docs/05-add-a-new-sdr.md)。

TX 和 RX 是**兩個各自啟動的 process**，彼此只透過 sample transport 溝通，所以接收端顯示的內容
一定是真的從 waveform 解出來的。

[![System block diagram：上排 TX chain，右邊 channel，下排 RX chain](docs/images/ofdm-message-link-architecture.png)](https://s87315teve.github.io/ofdm-message-link/guide/)

> 👉 **互動導覽：<https://s87315teve.github.io/ofdm-message-link/guide/>**
> 點任何一個模組，看它做什麼、對應哪一段程式；離線時開 [`guide/index.html`](guide/index.html)。

## 版本

目前的版本是 **v3.0.0**（tag `v3.0.0`）；舊穩定版是 **v2.4.0**（tag `v2.4.0`，`5c2b4ee`）。每一版改了什麼、相容性與切換方法見 [CHANGELOG.md](CHANGELOG.md)。

## 這個範例是什麼、不是什麼

`tx_app` 與 `rx_app` 是**單向** link：沒有 ACK、沒有重傳（ARQ）、沒有 TDD，掉的 packet 就是掉了。
這讓你直接看到「channel 變差時會發生什麼事」。畫面上的 throughput、loss、SNR 是觀察用的即時讀數，不是正式的效能量測。

另有**雙向**的 `node_app`：兩台 SDR 各跑一個，FDD（2420／2460 MHz）同時收發，每個方向仍是 UDP 語意，
預設用 `olla` link adaptation 調 MCS。用法見 [7.9 節](docs/07-reference.md#79-node_app雙向-node-的命令列)，
設計與量測見 [`experiments/duplex_fdd/`](experiments/duplex_fdd/README.md)。不用 radio 也能在一台 PC 上跑：

```bash
python -m ofdm_message_link.node_app --node-id 1     # 終端機 1；送給它的 bytes 進 UDP 52211
python -m ofdm_message_link.node_app --node-id 2     # 終端機 2；node 1 送來的從 UDP 52222 出去
```

## 安裝

需要 Linux（Ubuntu）與 [conda](https://docs.conda.io/)。

```bash
git clone https://github.com/s87315teve/ofdm-message-link.git
cd ofdm-message-link

conda env create -f environment.yml      # 第一次約需數分鐘；GNU Radio、UHD、libiio、PyQt5 都在裡面
conda activate ofdm-message-link
pip install -e .                         # 會編譯 C++ 的 Turbo decoder 與 acquisition、header、TX 的 native 模組

python -m pytest -q                      # 選用：確認安裝正確，全部應該通過
```

每個終端機先 `conda activate ofdm-message-link`；**所有指令都從 repository root 執行**（程式用相對路徑讀 `configs/`）。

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

**③ 在發送端視窗的輸入框打字、按 Enter。** 接收端視窗會列出這則訊息、更新 constellation 與 spectrum。
`--snr-db 20` 讓接收端加上 AWGN，constellation 才看得出 noise。兩個視窗先不要關，下面兩步會繼續用。

### 第二步：用 UDP 傳你自己的資料

```bash
python -m ofdm_message_link.udp_recv                       # 終端機 3：印出從 link 另一端出來的每一則 message
python -m ofdm_message_link.udp_send "Hello over OFDM!"    # 終端機 4：送；--file 送檔案
```

自己的程式只要把 bytes 送進 UDP `127.0.0.1:52001`。一個 datagram 就是一則 message；大於 968 bytes 的會自動切開、在接收端組回來。

### 第三步：傳影像

webcam → ffmpeg → link → ffplay 的完整指令、參數為什麼這樣設、怎麼選 MCS 與 bitrate、一鍵腳本，見
[用 UDP 傳資料與傳影像](docs/03-your-own-app.md)。掉 packet 時畫面會破，link 品質一眼就看得出來。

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

**`ofdm_message_link` 只處理 bytes、視窗與 radio 的選擇；`ofdm_link.phy` 才把 bytes 變成 waveform。**

## 測試

```bash
python -m pytest -q
```

全部 headless：不需要 SDR、display 或 root。`tests/phy/` 測 PHY，`tests/app/` 測應用程式。
`OFDM_LINK_NATIVE=python python -m pytest -q` 讓 native 模組都改走 Python 參考實作。開發者的規則見 [AGENTS.md](AGENTS.md)。

## 效能開關

Acquisition、header probe、Turbo decoder 與發送端的 encode 有 C++ 版（`pip install -e .` 會編），每一塊都能換回 Python 參考實作。
`--cpu-affinity`、`--realtime`、`--overload-protection` 預設全部關閉，量測時過載保護一律不開。
Decode worker、NumPy thread、接收端的 feed 大小，以及 Jetson 用的 `jetson_rx_feed.yaml`、送往 Jetson 的 `tx_to_jetson.yaml`（`min_burst_interval_ms` 4 → 25 ms），
說明與實測數字都在 [7.10 節](docs/07-reference.md#710-效能開關與-native-模組)。

## License

[GPL-3.0-or-later](LICENSE)。
