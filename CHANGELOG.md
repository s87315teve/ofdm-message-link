# 版本紀錄

新到舊。哪些硬體在哪一版實測過，見 [docs/08 8.11](docs/08-measurements.md#811-v230-實測pc-與-jetson-xavier-nx)。

## main（v3.0.0 之後，還沒有 tag）

**送出的東西沒變，但收端多認得一種新空中格式**（wire v6，MCS 20–46，[7.12 節](docs/07-reference.md#712-新空中格式wire-v6)）。預設不送；要送時兩端先都換成這一版。做過單元測試、錯誤率模擬、兩個 node 經 UDP 對接（`experiments/v6_link/`），與一次桌上的空中測試（2026-12-26，兩台 B210 相距約 30 cm、雙向同時、各級固定 MCS）：MCS 24–42 的 burst 遺失都不到 1 %，沒有溢位或晚送；MCS 42、44、46 當時有一個不隨 SNR 下降的遺失底（44、46 約 1.6–3 %），來自 B210 自己的發射開始或結束時，自己收訊的相位跳約 0.3 rad、約 10 µs。收端已修（見下面兩條），第一條在同一張桌上再量過：RSU 收的都沒有遺失，車端收的 MCS 42、44、46 剩 0.30、0.32、0.16 %，剩下的原因沒找到。移動中還沒測。`node_app` 另外多了 IQ 錄製與 gain 紀錄的欄位。

- 新格式的設定：`phy.v6.enabled_tx`（預設 `false`）、`phy.v6.midamble_symbols`、`phy.v6.fec.max_iterations`、`la.robust_mcs`；附加 profile `new_format_tx.yaml`。`set_mcs 12`／`set_mcs 33` 當場切換新舊。
- 遠距用的 MCS 20–23（長前導、SIG 送 6 次）可以收、可以送：`phy.v6.long_rx`（預設 `true`，偵測在自己的執行緒）、`phy.v6.midamble_symbols_long`。`_sync_long_native` 沒編好時，會送新格式的 app 啟動就停，其他的警告。stats 的 `rx.decoder` 多 `detected_long_candidates`、`long_rx_dropped_samples`、`long_rx`（`on`／`off`／`failed`）、`long_rx_errors`、`long_rx_last_error`；偵測出錯時重起；連續 5 次就先停（`failed`），每 1 s 再試一次，試的那次撐過 1 s 就回到 `on`。遠距 burst 的 `--events` 行 `pre` 是 `long`。
- `node_app` 開著 `phy.v6.enabled_tx` 時，control burst 依對方聽我們的情況在 `la.robust_mcs` 與 `la.robust_mcs_long` 之間換（`la.control.*`），每份 feedback 都自己走一個 control burst，只有接收統計的最多每 100 ms 一份；`--control-mcs-index` 這時不用。stats 多 `la.control_mode`，`--la-log` 多 `control_mode` 行，`--events` 的 `start` 行多 `long_rx`、`control_mode`、`robust_mcs_long`。`NodeSpec` 多 `robust_mcs_long`、`control_mode`，`LinkController` 多 `long_control_entry`、`control_mode`。
- 收到過新格式之後，sequence 缺號要等遠距偵測看過那段才算遺失，缺號之後那個 burst 的回報與 `--events` 行跟著等（通常約 1 ms）。
- 收新格式時，pilot 誤差超過前後 8 個 symbol 中位數 4 倍的 symbol 用自己的 pilot 重算相位與雜訊，不再讓一兩個 symbol 帶著飽和的錯誤 LLR 弄壞一塊（`payload_ofdm.py`）。空中格式不變。
- 收新格式（短開頭）時，若 payload 的 pilot 說前導量錯了頻偏（占誤差超過 5 %），就校正後整個再收一次，留 `sinr_db` 較好的那次（`burst_v6.py`）。跳動落在長訓練符號時，MCS 42–46 的 burst 本來會整個壞掉。那個 burst 的解碼時間約多 74–94 %，其他的不變。**只有模擬過，還沒上空中。**
- 收新格式時，payload 每個 symbol 的振幅也用 pilot 追（`payload_channel.py`，`_common_gain`），原本只追相位。B210 每次重新開始發射，振幅要約 100 µs 才穩；短 burst 的 MCS 39–46 因此解不開（桌上 MCS 44、46 幾乎全掉）。不假設爬升的形狀或時間常數；振幅平穩時，找到的值不超過雜訊會造成的，就不修。空中格式不變，只要換收端。`--events` 的 `sinr_db` 在這種 burst 會變高（以前把沒修的振幅也算成雜訊）。每個 burst 多約 50 µs。桌上靜止量過（B210、前導 SNR 約 19–24 dB，每組約 400 個 burst）：MCS 39–46 的封包遺失由 1–99 % 降到 0–0.2 %；移動中只有模擬。
- 晚到的同一個 sequence 來兩次時，遺失只扣一次（接重送之前要有的）。
- `UdpSampleSource` 沒收到東西時一次給 12 288 個 sample（原本 4 096），最後一個遠距 burst 才判得出來。
- `--events`：新格式的 `burst` 行多 `fmt`、`pre`、`bid`、`try`、`orig_bid`、`blk_n`、`blk_ok`、`blk_comb`、`mid`、`sinr_db`；`start` 行多 `v6_fields`、`v6_tx`。舊格式的 `burst` 行不變。stats 的 `rx.decoder` 多 `bursts_v6`、`v6_blocks_ok`、`v6_blocks_failed`。
- FEEDBACK 多一個 TLV 0x11（新格式 burst 的整段 SNR 與截波比例），收到新格式才送。
- Link adaptation 一律比每個 symbol 的 bit 數，不比編號：`LinkController` 多 `robust_mcs`、`v6_tx`，`LaContext` 多 `v6_tx`；`olla` 的 `fallback_mcs` 預設由 8 改成表裡最慢的一級（預設的表就是 8），有新格式的回報時用整段 SNR 與 preamble SNR 較小的那個；截波的比例只記錄與回報。`BurstReport` 多 `sinr_data_db`、`clipped`；新格式的 burst 全部的 DATA 都壞時也會有一份，`first_sequence` 是 `None`，自訂 reporter 要能處理。
- 自動重送（`link.retx`，預設 `off`，[7.13 節](docs/07-reference.md#713-自動重送linkretx)）：從新的 `--reliable-ingress-port`（node 1 是 52215、node 2 是 52225）進來的 datagram 掉了會再送，最多 2 次、200 ms；其他的不變。對方忙不過來時，因逾時的重送會停，單獨的 STATUS 最多每 0.2 秒一份；只有每一份 STATUS 都慢才算忙，而且只算 1 秒，之後要再證明一次。兩個 node 經 UDP 測過（`experiments/v6_retx/`），還沒有空中測試。重送的 burst 標頭多一個 SIG2，它的 bit 和固定常數 XOR 之後才送，否則整個 burst 會比第一次弱 0.7–1.5 dB；收送重送的兩端要一起換到有這一條的版本。關著時只有兩處不同：收端看得懂重送的 burst（內容丟掉），`--events` 的 `start` 行多 `retx_mode`。開著時 stats 多 `retx`，`sent` 行多 `bid`、`try`、`orig_bid`、`rel`、`status`，`burst` 行的 `kind` 多 `retx`。
- `ampdu.unpack_blocks` 改成一次拆一塊的 `unpack_block`。
- 拿掉 `link.require_v5_entry`（改成 `require_tx_entry`）與 `la.controller.ROBUST_MAX_MCS`。
- `_ldpc_native` 沒編好時，`phy.v6.enabled_tx` 開著的 app 啟動就停，並印出重編指令；沒開的只警告，舊格式照收。載入的路徑寫在 stderr 與 `--events` 的 `start` 行（`ldpc_module`）（[7.10 節](docs/07-reference.md#710-效能開關與-native-模組)）。
- `--realtime`：engine 裡不再有 thread 留在一般排程。以前 `--la-log` 的寫檔 thread 刻意留著，CPU 忙時它被擠掉，收送的 thread 跟著等 GIL；另外漏掉的是接上 radio 之後才出現的 thread（回覆的佇列，幾乎不動；出錯後重開的 `long-sync`），現在每 0.25 秒補一次。沒開 `--realtime` 時不變。拿掉 `realtime.keep_normal`、`release_normal`。
- `node_app` engine 的 garbage collector 門檻由 `(50000, 20, 100)` 改成 `(2000, 20, 2500)`：每次回收停住所有 thread 的時間由 9–17 ms 降到約 1 ms（[7.10 節](docs/07-reference.md#710-效能開關與-native-模組)）。
- `experiments/v6_link/`（新）：新舊格式的封包遺失、雜訊誤判、兩個 node 經 UDP 對接。
- `UdpDuplexFactory`、`UdpSampleSource` 多 `receive_buffer_bytes`（模擬傳輸的接收緩衝，預設同以前的 2 MB）。
- `node_app`：`--events` 的 `gain` 行多 `old_db`、`source`、`off_before`、`off_after`（[7.11 節](docs/07-reference.md#711-逐-burst-的接收事件--events)）；control socket 的 `set_gain` 多收選填的 `source`。改 gain 的行為與回覆不變。
- `node_app`：control socket 新增 `iq_start`、`iq_stop`，鏈路執行中把接收 IQ 錄成 `<path>.iq16` 與 `<path>.json`（`iq_record.py`，[7.9 節](docs/07-reference.md#79-node_app雙向-node-的命令列)的「IQ 錄製」）。寫不及時丟 IQ，不讓接收等；沒在錄時收發和以前一樣。
- `phy/block_codec.py`（新）：5G NR 的 LDPC 編解碼（TS 38.212，長塊低碼率在塊內切 2 段），新空中格式用。多一個 C++ 模組 `_ldpc_native`，x86-64 需要 AVX2；來源在 `third_party/ocudu`。
- `phy/segment_order.py`（新）：一塊切成兩個碼段時，兩段的 constellation symbol 輪流放，一陣雜訊或衰落由兩段分攤。**空中格式變了**，但只有 MCS 20–23、塊長 479–951 byte 的 burst；其他 burst 的波形不變。
- `phy/payload_ofdm.py`（新）：新空中格式的資料段，128 點 OFDM、中間訓練符號、依時間相關加權的 channel 估計、逐 symbol 的雜訊。`_tx_native` 多一個 `modulate_payload`，要重編。
- `experiments/keyed_probe/`：接收機被旁邊的 Wi-Fi 壓低時，不再判成發射端偏低。舊的判讀用在 2026-12-19 的錄音上會得到相反的結論。
- `experiments/rx_two_host/`（新）：PC 與 GB10 互錄 IQ，之後任何版本的接收端都能用同一份錄音比較。沒有自動測試。
- `docs/06`：UDP 模擬整個 burst 不見時，檢查 `net.core.rmem_max`。

## v3.0.0

在哪裡：`main`，tag `v3.0.0`（2026-12-21）。內容是 W2 延遲、W3 接收端與 W4 連續發射，PRISM v2.0.0 用的就是它。
PC 與 GB10 上部署的是 `55ea407`：執行的程式相同，只是版本號還寫 2.4.0（之後的 commit 只改文件與版本號）。

**預設行為相對 v2.4.0 的改變：**

- B210 TX：burst 的 `tx_time` 在 GNU Radio TX source 的 `work()` 把它交給 `usrp_sink` 時才決定（推算的裝置時間加上 lead，不早於前一個 burst 結束後 20 µs），不再在 `send()` 時讀 `get_time_now`；裝置時間約每秒讀一次，中間用主機時間推算（`tx_timing.py`）。`--tx-lead-ms` 的預設仍是 50 ms。
- B210 TX：`work()` 最多提前 lead 加 10 ms 交出 burst，其餘留在 sink 的 queue；停止時 queue 裡還沒交出的 burst 直接丟掉（`tx_source.bursts_dropped_at_stop`）。
- B210 TX：TX source 的 buffer（`UhdSinkLimits.source_buffer_samples`）預設從 65536 改成 524288 samples，並設 `set_min_noutput_items`，讓一個 burst 在一次 `work()` 交完；`usrp_sink` 一次最多拿 8 個滿封包（`set_max_noutput_items`，16320 samples），送完就釋放空間。lead 20 ms 飽和時 TX source 才來得及排下一個 burst（兩種 `--tx-keyed-runs` 都是）。
- 有 burst 在途、policy 又有 `on_air` 時，transmit worker 每 3 ms 醒一次去取 on_air 回報。
- B210 TX：接收端啟動時暫停排時間，等到啟動後的一次裝置時間讀數才繼續。
- B210 TX：BurstPolicy 的 `on_air`（reporter 的 `on_transmitted`）在 `work()` 排好時間之後才回報，比以前晚；每個回報配到它自己的 burst。給的仍是排定的時間。
- `set_tx_lead` 也影響已在 sink queue 裡、還沒交出的 burst；已交出的不變。
- B210 TX：最後一個 USB 封包剛好是 512 bytes 整數倍的 burst，尾端多補 1 個零 sample（`--tx-usb-tail-pad`，預設 `on`）。沒有短封包收尾時 B210 扣住那包、造成 burst 尾端 underflow，這個機制是推論的。
- `node_app`：workers 都閒著時，最多 4096 samples 的 burst 在 receive thread 解（`--rx-inline-decode-samples`，0 = v2.4.0 的行為）。
- `node_app`：engine 子 process 啟動完成後 `gc.freeze()`，GC 門檻改成 `(50000, 20, 100)`。
- stats log 的 `tx.transport` 多了 `tx_lead_setting_s`、`tx_auto_lead`、`max_scheduled_s`、`tx_source`、`tx_clock`、`tx_handoff_wait`、`usb_tail_pad`、`bursts_usb_tail_padded`；`rx.decode_pool` 多了 `inline_decoded`（[7.1 節](docs/07-reference.md#71-命令列參數)、[7.9 節](docs/07-reference.md#79-node_app雙向-node-的命令列)）。

**連續發射（W4），預設改變：** B210 TX 的 `--tx-keyed-runs on|off`（`node_app`）預設 **`on`**：排在前一個正後面的 burst 直接接著送，不關發射機、不加 250 µs 保護段；空下來就用 1 個帶 EOB 的零樣本關掉。`off` 是 v2.4.0 的行為。`tx_app` 用同一個 sink，也是 `on`，沒有選項可關。
`mac.aggregation.max_burst_airtime_ms` 預設 8 → **4 ms**（所有 sample rate、`tx_app` 與 `node_app`）；`min_burst_interval_ms` 不變（4 ms）。要舊的行為用 `--max-burst-airtime-ms 8`。
兩種都改用 `tx_sob`／`tx_eob` tag，B210 sink 不再有 length tag；啟動後的第一個 burst 短於 2041 samples 時尾端補零到 2041（否則 UHD 會漏掉它的 EOB）。空中格式不變。
stats log 的 `tx.transport` 多 `tx_runs`，`samples_enqueued` 改成不含保護段，`--events` 的 `start` 行多 `tx_keyed_runs`（[7.1 節](docs/07-reference.md#71-命令列參數)、[7.9 節](docs/07-reference.md#79-node_app雙向-node-的命令列)）。
量測（GB10 的 B210 自發自收，10 MS/s、MCS 17）：`on` 的飽和送達比 `off` 多 5.9 %；4 ms 對 8 ms，2800/s 的延遲中位數 31.2 對 35.9 ms，丟包與吞吐差不多，沒有晚送、underflow 或接收溢位。兩台對測還沒做。

**新增、預設關閉的選項（`node_app`）：** `--tx-auto-lead-ms`（late 或 underflow 後自動拉長 lead）、`--tx-max-scheduled-ms`（已排定的空中時間上限）、`--tx-queue-max-wait-ms`（最舊的 message 等太久就拒收新的）。

**介面：** `UhdSampleSink` 的 `last_send_device_time`、`last_clock_pair` 換成 `take_on_air()` 與 `clock_pair`，`send(samples, ticket=None)`。**相容：** 空中格式、設定檔格式不變，命令列只多了選項，可以和 v2.4.0 的 node 互通。

量測（GB10 上 B210 自發自收）：lead 5 ms 乾淨；補 sample 之後 1500/s 的 underflow 消失；lead 3 ms 仍偶有 late，留給 C++ 發射端或自動 lead。細節在 PRISM repo 的 `results/lotus_pond/2026-12-18_v2_upgrade/w2_latency/SLOT_B1_summary.md` 與 `SLOT_B2_summary.md`。

### v5 接收端（W3，分支 `v3-rx`）

空中格式與發射端不變。四項都預設開，`phy.rx` 可以各自關掉（[7.2 節](docs/07-reference.md#72-設定檔)），四項全關時和 v2.4.0 的接收端逐筆相同：

- `pilot_tracking: burst`：相位斜率與振幅用整個 burst 的 pilot 估，共同相位仍逐 symbol；接收增益突然變化的 symbol 改用自己的 pilot。payload 的 LLR 雜訊逐 symbol 跟著 payload 自己的判決誤差調高，所以 burst 中途通道或增益改變時，壞掉的那幾個 symbol 不會再帶著飽和的錯誤 LLR 進 Turbo。
- `sig_channel_training: true`：解出的 SIG 當訓練符號，重估 payload 的通道。
- `delay_window: auto`：每個 burst 自己選通道平滑的延遲窗。
- `turbo_extrinsic_scale: 0.75`：Turbo 的 extrinsic 乘 0.75。把 `pilot_tracking` 改回 `symbol` 時，這一項也改回 `1.0`：LLR 沒有跟著調整時，0.75 在 burst 內會變的通道上丟得比 1.0 多。

**EVM 與 `effective_snr_db` 的刻度變了，新舊紀錄不能直接比：** 同一批 burst，新接收端讀到的 EVM 比 v2.4.0 好約 0.8 dB（MCS 8、10）到 1.8–2 dB（MCS 12–17），訊號本身沒有變。preamble SNR（`link_snr`、`--events` 的 `snr_db`）不受影響。

量測（離線，用錄音與模擬，同一批樣本逐筆比）：10% 丟包需要的 SNR，固定通道的模擬少 1.6–2.9 dB，兩台對錄的錄音加雜訊少 1.4–2.1 dB；時速 20／40 km/h 的模擬沒有找到比 v2.4.0 差的情況，但 MCS 12–17 的長 burst（8 ms）兩版大多解不出來；下行 TX 80 的 4781 個 burst，v2.4.0 丟 100、新版丟 63（這批錄音也用來調過參數）。細節在 PRISM repo 的 `results/lotus_pond/2026-12-18_v2_rx/offline_ab/summary.md`。

## v2.4.0

在哪裡：tag `v2.4.0`（`5c2b4ee`）。

Plug-in 拿得到 B210 的裝置時間（給雙向對時用；上游只交出時間，不做對時）：reporter 可選的 `on_transmitted(report_seq, device_time_s)`（帶這份 report 的 burst 的 preamble 第一個 sample 上天線的裝置時間）與 `on_clock_pair(host_before_s, device_s, host_after_s)`（每秒最多一次，夾住發送端每個 burst 本來就讀的 `get_time_now`），`FeedbackReport.received_device_time_s`（帶這份 report 的 burst 的 preamble 起點，接收端的裝置時間；不需要 `--events`）。只有 UHD 有；udp、Pluto 不呼叫這兩個 hook，`received_device_time_s` 是 `None`。`UhdSampleSink` 多 `last_send_device_time`、`last_clock_pair`，BurstPolicy 多一個可選的 `on_air`，`ControlContext` 多 `device_time_s`，`MessageReceiver` 多 `set_device_clock`，`UhdSampleSource` 多 `device_time_at`（[3 章〈自訂 reporter〉](docs/03-your-own-app.md#自訂-reporter)）。也包含 v2.3.0 之後的 `--events` `nv_sig`／`nv_dec`。**相容：** 空中格式、設定檔、命令列都不變，可以和 v2.3.0 的 node 互通；沒有這些 hook 的 plug-in 行為不變。打 tag 前另加：`node_app --tx-lead-ms`（B210 sink 每個 burst 的 `tx_time` 排在裝置時間之後多少，預設仍是 50 ms）與 control socket 的 `set_tx_lead`（執行中改 TX lead），只有 `uhd`（[7.9 節](docs/07-reference.md#79-node_app雙向-node-的命令列)）。

## v2.3.0

在哪裡：`main`，tag `v2.3.0`。

慢的接收端（Jetson）的效能：UHD 接收端預設先在 GNU Radio 裡把 samples 湊成 N 的整數倍才交給 Python，sink 到 decoder 的 queue 最多放 100 ms（PC 預設每個 sample 最多等 2 ms，和 v2.2.0 併 chunk 的上限一樣），所以 `chunks_received`、`queue_full_backpressure_events` 的尺度變了，不能和之前的 run 直接比；新增 `--rx-min-feed-samples`／`--rx-max-merge-wait-ms`（`acceleration.rx_min_feed_samples`／`rx_max_merge_wait_ms`，預設仍是 8192 samples、2 ms），以及附加用的 `jetson_rx_feed.yaml`（Jetson 接收端）與 `tx_to_jetson.yaml`（送往 Jetson 的 PC）；每次 feed 的 Python 工作變少、rate matching 重用算過的結果、`node_app` 的 `--stats-log`／`--la-log`／`--events` 改由背景 thread 寫（[7.10 節](docs/07-reference.md#710-效能開關與-native-模組)）。行為改變：udp 與 UHD 的 send 失敗時保留那個 burst，每 50 ms 重送，失敗超過 2 s 才丟（Pluto 照舊直接丟），新計數 `send_failures`、`dropped_send_failed`、`dropped_encode_failed`；`node_app` 用 link adaptation 當下的 MCS 判斷 burst 滿了沒有，所以 LA 的 MCS 高於啟動的 `--mcs` 時，有負載時延遲最多多一個 `min_burst_interval_ms`（預設 4 ms）；decode worker 死掉只回報一次，無視窗的 `node_app` 以 exit 4 結束；一個 burst 出錯不再卡住整個 decode pool；`--events` 多了 `sent`、`tx_dropped` 行，`--la-log` 的 `la` 行多了 `first_sequence`，格式版本仍是 1（[7.11 節](docs/07-reference.md#711-逐-burst-的接收事件--events)）；Ctrl-C 不再偶爾讓視窗卡住，也不會弄壞 decode pool。**相容：** 空中格式不變，v2.2.0 與 v2.3.0 的 node 可以互通；v2.2.0 的設定檔 v2.3.0 照樣讀，反過來 v2.2.0 會拒絕 v2.3.0 的 `default.yaml` 與 `jetson_rx_feed.yaml`（`acceleration` 的新 key），每台主機用自己版本的設定檔。v2.3.0 在現在的硬體上的實測，以及其他硬體最後在哪一版量過，見 [8.11 節](docs/08-measurements.md#811-v230-實測pc-與-jetson-xavier-nx)。

## v2.2.0

在哪裡：tag `v2.2.0`。

文件全面更新到 v2.x 的行為；實驗腳本改成跑 v2.x（不再相容 v1.0）；記錄 15.36 MS/s 單向實測（[8.10 節](docs/08-measurements.md#810-1536-mss-單向ni-usrp-2901--b21024402460-mhz)）。`acceleration.cpu_cores` 與 `acceleration.decode_workers` 開始生效（以前程式不讀），新增 `--cpu-cores`；優先順序：命令列 > 設定檔 > app 預設（thread 1、`rx_app` 4、`node_app` 3），每個 app 啟動時印一行實際的值與來源。**從 v2.0–v2.1.2 複製的設定檔若還寫著 `decode_workers: 1`、`cpu_cores: 4`，現在會真的用這兩個值**；`decode_workers: 0`（舊的「auto」）等於 app 預設。見 [7.2 節](docs/07-reference.md#72-設定檔)。

## v2.1.2

在哪裡：tag `v2.1.2`。

修正 `--events`：接收端停住一次只寫一組 `lock lost`／`acquired`（v2.1.1 會寫 2–5 組；缺口前 payload 結果晚回來的 burst 被當成重新收到對方），其他輸出不變，見 [7.11 節](docs/07-reference.md#711-逐-burst-的接收事件--events)。

## v2.1.1

在哪裡：tag `v2.1.1`。

修正 `--events`：接收端自己 overflow 超過逾時也會寫 `lock lost`（UHD 改用裝置時間計時，`lock` 行加 `dev_t`）；兩個量測選項，預設不變：`--tx-guard-us`（B210 每個 burst 前的零值保護段，預設仍是 250 µs）與 `--snr-fft-advance`（preamble SNR 的 FFT window 提早量，預設仍是 0）；`start` 行記下兩者的值，見 [7.9 節](docs/07-reference.md#79-node_app雙向-node-的命令列)、[7.11 節](docs/07-reference.md#711-逐-burst-的接收事件--events)。

## v2.1.0

在哪裡：tag `v2.1.0`。

`node_app --events`：逐 burst 的接收事件（preamble SNR、雜訊變異數、clipping、header／payload／FCS 結果、裝置與主機時間，加上 gain、頻率、失鎖與 overflow），預設關閉，見 [7.11 節](docs/07-reference.md#711-逐-burst-的接收事件--events)。

## v2.0.1

在哪裡：tag [`v2.0.1`](https://github.com/s87315teve/ofdm-message-link/releases/tag/v2.0.1)。

修正 `node_app` 的 TX 規劃瓶頸（10 MS/s 雙向從每個方向 900/s 提高到至少 1600/s）；stats 加 wall-clock、平均 goodput／airtime 與 TX filter 讀回值；`experiments/duplex_fdd/judge_run.py`。

## v2.0

在哪裡：tag [`v2.0.0`](https://github.com/s87315teve/ofdm-message-link/releases/tag/v2.0.0)。

單向 `tx_app`／`rx_app`，加上雙向 FDD 的 `node_app`；C++ 加速（acquisition、header、Turbo、TX encode）；USRP 支援 15.36 MS/s。

## v1.0

在哪裡：branch [`v1.0`](https://github.com/s87315teve/ofdm-message-link/tree/v1.0)，tag [`v1.0.0`](https://github.com/s87315teve/ofdm-message-link/releases/tag/v1.0.0)。

只支援單向 link（TX → RX）。已凍結，不再更新。

## 切換版本與舊格式

v2.0 的 RX 預設不收 v1.0 TX 送的舊格式；兩端版本要一致，或在 v2.0 的 RX 加
`--overlay configs/profiles/ota_2p45ghz.yaml --overlay configs/profiles/legacy_rx.yaml`
（給了 `--overlay` 就不再自動套用預設 profile，所以兩個都要寫）。切換版本：

```bash
git fetch --tags origin
git checkout v1.0      # 用 v1.0（只有單向）
git checkout v2.4.0    # 目前的穩定版
pip install -e .       # 切換後重新安裝，C++ 模組才會跟著版本
```
