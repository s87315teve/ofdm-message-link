# AGENTS.md

OFDM 無線 link 的教學範例與 PRISM 用的鏈路：單向 `tx_app`／`rx_app`、雙向 `node_app`，GNU Radio 加 Python，C++ 加速。

## 版本與分支

- 目前的版本是 tag `v3.0.0`，PRISM v2.0.0 用它。舊穩定版是 tag `v2.4.0`（`5c2b4ee`），PRISM v1.0.0 用它，資料夾 `../ofdm-message-link` 不動。
- **統一在 `main` 開發**（使用者 2026-12-21），在資料夾 `../ofdm-message-link-main` 改。幾件事同時做才從 `main` 開短期分支與 worktree，做完併回。打 tag 由使用者決定。
- 資料夾 `ofdm-message-link-v3`（PC 與 GB10 各一份）是 PRISM 開機服務正在用的副本，不在裡面改檔、切分支或重編；要換版時兩台一起換到同一個 commit，再各自重編。

## 測試

- 用 conda env `ofdm-message-link` 的 python，加 `PYTHONPATH=<worktree>/src`。
- 那個 env 是指向穩定版的 editable install，所以先確認 import 到的是這個 worktree：
  `PYTHONPATH=$PWD/src python -c "import ofdm_message_link; print(ofdm_message_link.__file__)"`。
- 每個 worktree 自己編 C++ 模組：`python setup.py build_ext --inplace`。
- 然後 `PYTHONPATH=$PWD/src python -m pytest -q`；全部 headless，不需要 SDR。

## 什麼任務讀什麼

| 任務 | 讀 |
|---|---|
| 改 PHY、架構 | `docs/01-architecture.md` |
| 改 GUI | `docs/02-gui.md` |
| 寫 app、LA 或 reporter plug-in | `docs/03-your-own-app.md` |
| 要發射（先讀） | `docs/04-ota-hardware.md` |
| 加一種 SDR | `docs/05-add-a-new-sdr.md` |
| 命令列、設定檔、control socket、`--events` | `docs/07-reference.md` |
| 實測數字 | `docs/08-measurements.md`、`experiments/*/README.md` |
| 每版改了什麼 | `CHANGELOG.md` |

## 規則

- 改空中格式或對外介面（命令列、設定檔、control socket、`--events`、plug-in hook）要和 PRISM 同步。
- 發射前照 `docs/04-ota-hardware.md`；測試不碰硬體。
