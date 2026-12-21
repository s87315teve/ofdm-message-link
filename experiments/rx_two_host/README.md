# rx_two_host：PC 與 GB10 互錄 IQ

兩台 USRP（PC 的 2901、GB10 的 B210）各自用自己的時鐘，互相錄對方的 burst。用來回答：兩台之間的訊號品質上限、
兩個方向為什麼不同，以及新舊接收端解同一批真實訊號的門檻差。**`two_host_iq.py --enable-rf` 會發射**，
規則見 PRISM 的 `experiments/lotus_pond/SAFETY.md`。

| 檔案 | 用途 |
|---|---|
| `two_host_iq.py` | 在 PC 跑，指揮兩台。`--plan` 列出每段的頻率、增益、秒數；`--dry-run` 用模擬無線電走完（GB10 那支經 SSH 在 GB10 跑，`--local` 兩支都在本機） |
| `iq_host.py` | 兩台各一支，拿著 USRP，照 stdin 的 JSON 指令發射與錄音。不要單獨跑 |
| `two_host_analysis.py` | `ceiling`（誤差預算與兩方向差異）、`decode`（用 `PYTHONPATH` 上的接收端解門檻錄音）、`dips`（錄音時接收增益掉落的 burst）、`thresholds`（10% 與 1% 錯誤率的 SNR：真的降增益的點，與最高增益錄音加已知雜訊的點） |

錄音格式與 `rx_ceiling/gb10_capture.py` 相同（int16 I/Q、`steps.jsonl`），所以 `rx_ceiling/` 的分析與
`rx_ab/gb10_ab.py`（設 `RX_AB_CAPTURES`、`RX_AB_RESULTS`）直接讀得到。

GB10 的程式要和這裡同一個 commit（先在這裡 commit）。放在自己的資料夾，不要用開機服務的 `ofdm-message-link-v3`：

```bash
G=steve_gb10@192.168.0.201; D=Desktop/ofdm-message-link-rx-two-host
git bundle create - HEAD | ssh $G "cat > /tmp/rx2host.bundle"
ssh $G "mkdir -p $D && cd $D && git init -q && git fetch -q /tmp/rx2host.bundle HEAD && git checkout -qf FETCH_HEAD && rm /tmp/rx2host.bundle && ~/Desktop/miniforge3/envs/ofdm-message-link/bin/python setup.py build_ext --inplace --force && git rev-parse HEAD"
```

`--dry-run` 驗證過：在模擬裡把 PC 的發射端或 GB10 的接收端相位雜訊加大 3 dB，`ceiling` 都指到加大的那一個。
