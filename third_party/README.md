# third_party

| 資料夾 | 來源 | 授權 | 用在 |
|---|---|---|---|
| `ocudu/` | <https://gitlab.com/ocudu/ocudu>，commit `dd68007f3d64724f309324204a9af678ee688b03`（2026-12-21） | BSD-3-Clause-Open-MPI（`ocudu/LICENSE`） | `ofdm_link.phy._ldpc_native`：5G NR LDPC 的編碼器、解碼器與 CRC |
| `fmt_stub/` | 本專案寫的 | 同本專案 | 代替 OCUDU 需要的 {fmt} 標頭 |

- `ocudu/` 的檔案**一字未改**，路徑和上游相同，只留編譯需要的那些；速率匹配與交錯在
  `src/ofdm_link/phy/ldpc_native.cpp`，沒有用 OCUDU 的。
- OCUDU 只在 assert 與印 log 時用 {fmt}，我們編譯時 assert 是關的。`fmt_stub/` 只宣告它用到的名字、什麼都不印，
  省掉約 8000 行標頭。
- 換版：從新的 commit 複製同樣的檔案，改上面的 commit，重跑
  `experiments/ldpc_block_codec/vectors.py ocudu` 與 `tests/phy/test_block_codec.py`。
