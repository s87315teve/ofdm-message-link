# 新空中格式接成整條鏈路後的關卡：錯誤率、雜訊誤判、兩個 node 對接

前兩支只算、不開 radio、不起 node；第三支會起兩個 node（UDP 互傳樣本，也不開 radio）。先在 repo 根目錄 `python setup.py build_ext --inplace`。每一份各用一核、互不相干、亂數種子固定，結果是 JSON，最後用 `report` 彙整。

| 檔案 | 關卡 | 做什麼 | 份數 | 一份多久（單核） |
|---|---|---|---:|---|
| `burst_loss.py` | A ③⑤ | 新速率和效率相近的舊速率走同樣的通道、同樣約 4 ms 的 burst，比封包遺失：靜止、20、40 km/h（K＝6 dB），與頻偏、直流、截波、相位雜訊、中途雜訊變大 | 42 | 約 1 分鐘（90 個 burst） |
| `false_header.py` | A ⑥ | 純雜訊有沒有標頭被接受 | 5（各 60 s 雜訊） | 約 20 秒 |
| `two_nodes_udp.py` | B | 每級雙向各 1 萬包、內容逐位元比；傳輸中切 12／33 | 19 | **會起 node**；約 15–100 秒 |

```bash
cd experiments/v6_link
python batch.py burst_loss.py --out results/loss --jobs 4
python batch.py burst_loss.py --out results/loss1000 --jobs 2 --only kmh20-33v12 kmh40-33v12 -- --bursts 1000
python batch.py false_header.py --out results/noise --jobs 4
python batch.py two_nodes_udp.py --out results/nodes --only mcs33      # 先單獨一份，確認走得完、沒有殘留程序
python batch.py two_nodes_udp.py --out results/nodes --jobs 4
python burst_loss.py report results/loss                                # 另外兩支同樣有 report
```

`batch.py` 可以隨時停（Ctrl-C，或對它送 SIGTERM）：先把進行中的幾份停掉（會起 node 的先停 node）再結束。同一行指令再下一次，只跑還沒有結果的；進行中被停的那幾份重頭跑。沒過的也算有結果，要重跑就刪掉它的 JSON。`--` 後面的選項（例如 `--bursts`）不寫在檔名裡，換選項要換資料夾。

- `two_nodes_udp.py` 每個方向最多 24 個封包在途（`--window`）。原本是 48，MCS 8、24 會偶爾塞滿模擬傳輸收端的 64 格佇列而掉包，和空中格式無關。結果裡的 `samples_way` 記下傳輸自己丟了多少；那裡沒丟卻少了封包，才是程式的問題。兩端的計數不同時讀，差幾個 datagram 是正常的。
  `--workers N` 是每個 node 的 decode worker 數（預設 1）。4 個 worker 搶 4 核時，模擬傳輸 2 MB 的 socket 緩衝會滿而掉包，所以現在要 16 MB（`--buffer-mb`）；`net.core.rmem_max` 不夠時不必改系統，程式會自己減少在途的封包，並把實際的數目寫進結果的 `window`、`socket_buffer_granted`。
- 90 個 burst 夠看出門檻差約 1 dB。「MCS 33 在高 SNR 的遺失不到 MCS 12 的一半」要看千分之幾的遺失，`kmh20-33v12` 與 `kmh40-33v12` 用 `--bursts 1000`（約 12 分鐘）。
- 60 s 沒有誤判證明不了「一天不到一次」，所以 `false_header.py` 另外由標頭嘗試次數與 CRC 算出每天的預期值與上限。
