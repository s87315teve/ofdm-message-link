# 緊接的 burst 不送 EOB：B210 真的會照做嗎

連續發射（做法 B）的前提：排在正後面的 burst 直接接上、不送 EOB、不加 250 µs 空白；空下來時送 1 個樣本、帶 EOB 的小封包關掉發射機。
這支程式在真的 B210 上量這件事成不成立，**不經過 node**，用 `create_b210_untagged_diagnostic_sink`。

| 點 | 要成立的事 | 哪一項量 |
|---|---|---|
| a | 一串裡第二個 burst 從第一個樣本起就是滿功率 | `bench` |
| b | 正常收尾、斷糧、行程被 SIGKILL 之後，發射放大器都關掉 | `dwell`、`kill`（由 PC 的 USRP 看） |
| c | 斷糧之後，下一個帶時間的 burst 準時 | `bench` |
| d | 60 秒緊接的 burst 沒有 underflow、late | `soak` |

## 發射什麼

`probe.py --dry-run` 印出計畫（不開無線電）。頻率與 TX 增益寫死在 `schedule.py`：5766.5 MHz、TX 70 dB、LO 偏 +8 MHz、10 MS/s，沒接放大器。
命令列只能把 `dwell` 一項改成 80 dB（`--dwell-tx-gain 80`，PC 在 70 dB 分不出開關時才用）。
接收固定在 5771.5 MHz（+5 MHz），一次同時看到訊號（−2.7 MHz）與 LO 洩漏（+3 MHz）；沒有直接調到 +8 MHz，因為那樣 LO 洩漏會落在接收機自己的 DC 上。

- `bench`：201 串，每 30 ms 一串。一串 = 250 µs 空白或不留空白、3 個 2 ms 的 burst、3 ms 零樣本，然後四種結束之一：
  `eob`（準時收尾）、`starve`（什麼都不送）、`starve_eob`／`starve_sobeob`（斷糧 10 ms 後才補收尾，後者同時貼 `tx_sob`、不帶時間）。順序打亂。
- `dwell`：四種結束各 5 次，每 1.05 秒一串：零樣本 200 ms、訊號 100 ms、結束、靜 0.7 秒（補收尾的在 350 ms 才補）。靜得久，PC 才能積分。
- `kill`：零樣本 1 秒、訊號 1 秒，SIGKILL，2 秒不碰無線電，再做 `off`。
- `soak`：一串 60 秒，每個 burst 在上空中前 15 ms 才交給 sink（和設計的上限一樣）。
- `off`：用 TX 增益 0 重開裝置，送 1 個零樣本加 EOB，看有沒有載波。

## 怎麼判定

門檻都在 `analysis.py` 開頭。2026-12-19 第一次上機後換過量法（門檻數值沒動）：單機看到的 LO 洩漏大半在晶片內部，放大器關著也有 −59 dB，所以 b 改由 PC 看。

| 判定 | 門檻 | 理由 |
|---|---|---|
| a 滿功率 | 沒受干擾的緊接 burst（至少 200 個）全部：開頭 10 µs 和**自己**後半段的穩定功率差 ≤ 1 dB | 冷啟動的偏低約 1.7 dB |
| 受干擾 | 扣掉自己的訊號（含它緩慢的振幅變化）、鏡像、LO、DC 之後，開頭那 10 µs **以外**的前 30 µs 或後 30 µs 裡有一個 10 µs 的功率比整場平常高 5 dB 以上，或穩定段有超過 5% 的 10 µs 是這樣 | 鄰近的強訊號會把接收機壓低 2～7 dB。不看開頭自己，才不會把真的偏低的排除掉。門檻在 2026-12-19 的 run2 上定好就不再動 |
| a 不挑資料的對照 | 全部緊接的 burst 都算：開頭 10 µs 偏離超過 1 dB 的比例，不顯著高於同一個 burst 中段（第 800 µs 起）的 10 µs（單尾 Fisher，p ≥ 0.05） | 外來訊號不會挑開頭打。兩列都成立，a 才成立 |
| a 分不出來 | 對照（關掉再開、不留空白）沒受干擾的那些，開頭中位數沒有低 1.5 dB 以上，或 Fisher p ≥ 0.05；或沒受干擾的不到 200 個而且沒有偏離的 | 同一套方法看不到對照的暫態，就不能說緊接的沒有 |
| b 關／開（PC） | 同調積分 20 ms。不超過「關的上限」算關，離「確定開」≤ 3 dB 算開，中間兩個都不算。關的上限取三者最大：「確定關」+3 dB、底噪平均 +10 dB、「確定關」的振幅加 2.8 倍底噪振幅 | 關得乾淨時單一讀值大多是雜訊，常比中位數高 3 dB 以上 |
| b 分不出來 | 「確定開」與「確定關」差不到 10 dB，或關的上限離「確定開」不到 3 dB | 兩個範圍不能碰在一起 |
| b 佐證（單機） | `bench` 的讀值扣掉閒置時的固定耦合（收發同一個時鐘，相位是直線）後，比「確定開」低 10 dB 以上算關，要 95% 以上是關、沒有一個是開 | 只能推翻 PC 的結論：兩者不一致就寫「分不出來」 |
| c 準時 | 斷糧後有補收尾的兩種，沒受干擾的串（每種至少 15 個）全部：開始位置和正常收尾後的那些串差 ≤ 10 個樣本（1 µs），而且開頭滿功率 | 晚到是整個封包不見（2040 個樣本），不會只差一點 |
| d | U、L、序號錯誤都是 0；收尾有 ack、沒有看不懂的事件；最後一個 burst 的位置差 ≤ 10 個樣本 | 中間有沒有漏只靠 UHD 的計數，所以要先確定計數收得到；位置只確認最後一個真的送出、時間沒有偏 |
| 每項做完載波消失 | PC 聽到的訊號與 LO 都回到那一項開始之前（GB10 沒有行程開著裝置）的 +3 dB 以內 | 沒確認就不做下一項 |

「確定關」是串流已啟動、還沒送過任何樣本的時候（`pc_dwell.json` 另外記了裝置沒開時的值，看得出晶片開著本身有沒有洩漏）；「確定開」是一串中間的零樣本（放大器開著、沒有訊號）。
斷糧的次數要和 UHD 回報的 underflow 次數相同，否則 b 的斷糧算沒量成。量測本身有問題（截波、漏錄、對照延遲不對）時不下判定。

a、c 只有「個數不夠」或「分不出來」時可以重跑 `pc-bench`，最多兩次；判成不成立就不重跑。每一次的結果都要報。

`report` 的結論：全部成立 → 做法 B；任何一項不成立 → 做法 A；有分不出來的 → 還不能決定。

## 怎麼跑

```bash
# 都在 PC，repo 根目錄，依序做；前一項印出 "confirmed_off": true 才做下一項
python experiments/keyed_probe/probe.py --dry-run
python experiments/keyed_probe/probe.py pc-bench --enable-rf --out <資料夾>
python experiments/keyed_probe/probe.py pc-dwell --enable-rf --out <資料夾>
python experiments/keyed_probe/probe.py pc-kill --enable-rf --out <資料夾>
python experiments/keyed_probe/probe.py pc-soak --enable-rf --out <資料夾>
# 把 GB10 的 runs/keyed_probe/ 裡的 bench.json、soak.json、*.iq16 複製到同一個資料夾之後
python experiments/keyed_probe/probe.py report --out <資料夾>
```

PC 這邊的 `pc_<項目>_<n>.npz` 是每 1 ms 的複數頻譜；GB10 那邊的 `bench.iq16`、`soak.iq16` 是原始 IQ（int16，I、Q 交錯），
每一段的起點（裝置樣本編號）與長度在同名 `.json` 的 `schedule.iq_stretches`。
另一台分不出 LO 洩漏的高低時，先把 `pc-dwell` 改用 `--dwell-tx-gain 80`；再不行就停下來，不要改門檻。

把 `--enable-rf` 換成 `--simulate` 就走同一條路、不開任何無線電（FPGA 發射控制的模型在 `radio.py` 的 `fpga`）。模擬通過只表示程式走得通，不是量測結果。
測試：`PYTHONPATH=src python -m pytest -q experiments/keyed_probe/test_probe.py`。

## 怎麼停

- **Ctrl-C 一次**（或 SIGTERM；`pc-*` 斷線時 GB10 那邊也會自己停）：子程序把 TX 增益設 0、送 EOB 結束，接著自動做 `off`。看到 `"off_done", "ok": true` 才算停了。
  `off` 進行中再按 Ctrl-C 不會中斷它（它有自己的 40 秒計時器）。單機的 `off` 確認比較弱（晶片內耦合蓋住了洩漏），有 PC 在聽時以 `"confirmed_off": true` 為準。
- `"ok": null`（「缺參考值，無法確認」）：關閉步驟做完了，只是這個資料夾沒有同樣設定的 `bench.json` 可以比。先跑過 `bench`、用同一個 `--out` 與 `--rx-gain` 就不會出現。
- 子程序卡住：3 秒後 SIGKILL。另外每個子程序都在自己的 `timeout -s KILL` 底下（秒數見 `--dry-run` 的表，含開裝置）。
- 主程式被 SIGKILL：子程序跟著結束，但沒有人做 `off`，要自己在 GB10 跑 `probe.py off --enable-rf`。
- 印出「沒有確認發射已關掉」：拔掉那台 USRP 的 USB 線。

## 鎖

- 每台主機的 `/tmp/ofdm_hw.lock`：主程式與子程序都拿著；有人拿就不開始。
- PC 的 `/run/user/<uid>/lotus_rf.lock`（PRISM 的 SAFETY.md §6）：
  - 在 GB10 上直接跑 `bench`、`soak` 時只有 GB10 動作，**不拿**。
  - `pc-*` 都用到 PC 的 USRP，由程式自己放 `lotus_rf_wanted`、拿獨占（最多等 15 分鐘），量完立刻放開並刪掉 `lotus_rf_wanted`。
    刪檔由一個獨立的小程序負責，怎麼結束都會刪，被 SIGKILL 也一樣。外面**不要**再包一層 `flock`，會等不到自己。

發射前會回讀 TX／RX 增益、天線埠、LO 偏移，和要求的不符就不發射；回讀值記在 `readback`。
