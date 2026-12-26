# LDPC 編解碼模組的比對與理想通道曲線

模組是 `src/ofdm_link/phy/block_codec.py`。這裡的程式都不用 radio。

| 檔案 | 做什麼 |
|---|---|
| `vectors.py` | 和 OCUDU、Sionna 逐位元比對，並把結果存成 `tests/phy/ldpc_vectors.csv`，給單元測試用 |
| `ocudu_reference.cpp` | 整條用 OCUDU（含它自己的基圖、切段、擴展倍數、速率匹配）的對照，`vectors.py` 會自己編 |
| `awgn.py` | 理想通道錯誤率、1 % 門檻、兩份合併；可換成 Sionna 的解碼器，用同一批塊與雜訊 |
| `timing.py` | 每種速率編碼、解碼一塊要多久（單核） |
| `nr_reference.py` | 照規格文字寫的速率匹配，與速率清單 |

在 repo 根目錄，先 `python setup.py build_ext --inplace`：

```bash
python experiments/ldpc_block_codec/vectors.py ocudu --source <完整的 OCUDU 原始碼>
python experiments/ldpc_block_codec/vectors.py sionna --jobs 4    # 有 Sionna 2.x 的環境
python experiments/ldpc_block_codec/awgn.py run --out awgn.jsonl    # 全部速率、900 B
python experiments/ldpc_block_codec/awgn.py report awgn.jsonl
```

沒有雜訊時，1128 組裡單獨一份就解得開的：rv 0 全部，rv 3 在 BG1 全部、BG2 到碼率約 0.6，rv 2 到約 0.46（BG2）／0.64（BG1），
rv 1 到約 0.25／0.48。解不開是因為缺太多系統位元，換任何訊息傳遞解碼器都一樣。

解碼器是 int8，LLR 整體乘錯倍數（雜訊估錯）會變差，`awgn.py run --scale` 量這個。

模組在碼率 ≤ 1/4、塊長 479–951 B 用 BG2 切 2 段。改用 BG1 一段加重複差多少，用 `awgn.py run --base-graph 1` 比，
只在這裡比，模組的選圖規則沒有這個選項。

Sionna 的 5G 編碼器只做 rv 0、碼率 ≥ 1/3（BG1）或 ≥ 1/5（BG2），也不重複。範圍外的組合由 Sionna 給各個 CRC 與整個碼字，
挑位元與交錯用 `nr_reference.py`；`sionna_scope` 欄寫明每一列是哪一種（`chain`／`codeword`）。
低碼率且塊長 952 B 以上，OCUDU 自己會選 BG2 切 3 段；我們用 BG1 一段，所以這幾列的基圖是指定給它的。
