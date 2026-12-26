# 新空中格式接成整條鏈路後的關卡：錯誤率、雜訊誤判、兩個 node 對接

前兩支只算、不開 radio、不起 node；第三支會起兩個 node（UDP 互傳樣本，也不開 radio）。先在 repo 根目錄 `python setup.py build_ext --inplace`。每一份各用一核、互不相干、亂數種子固定，結果是 JSON，最後用 `report` 彙整。

| 檔案 | 關卡 | 做什麼 | 份數 | 一份多久（單核） |
|---|---|---|---:|---|
| `burst_loss.py` | A ③⑤ | 新速率和效率相近的舊速率走同樣的通道、同樣約 4 ms 的 burst，比封包遺失：靜止、20、40 km/h（K＝6 dB），與頻偏、直流、截波、相位雜訊、中途雜訊變大 | 42 | 約 1 分鐘（90 個 burst） |
| `false_header.py` | A ⑥ | 純雜訊有沒有標頭被接受 | 一份 60 s 雜訊，可加份 | 約 20 秒 |
| `two_nodes_udp.py` | B | 每級雙向各 1 萬包、內容逐位元比；傳輸中切 12／33 | 19 | **會起 node**；沒量過 |

```bash
cd experiments/v6_link
python burst_loss.py list | xargs -P 4 -I{} python burst_loss.py run {} --out results/loss
python burst_loss.py report results/loss
seq 0 4 | xargs -P 4 -I{} python false_header.py run {} --out results/noise
python false_header.py report results/noise
python two_nodes_udp.py list | xargs -P 2 -I{} python two_nodes_udp.py run {} --out results/nodes
python two_nodes_udp.py report results/nodes
```

- 90 個 burst 夠看出門檻差約 1 dB。「MCS 33 在高 SNR 的遺失不到 MCS 12 的一半」要看千分之幾的遺失，`kmh20-33v12` 與 `kmh40-33v12` 用 `--bursts 1000`（約 12 分鐘）。
- 60 s 沒有誤判證明不了「一天不到一次」，所以 `false_header.py` 另外由標頭嘗試次數與 CRC 算出每天的預期值與上限。
