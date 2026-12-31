# 家電主控板（Home Assistant App）

給自己家裡用的家電控制網頁，裝在 Home Assistant 裡面，只透過 Tailscale 連線。

A small, locked-down control panel for your own home, packaged as a Home Assistant app (add-on). It is reachable only through Tailscale, never through an open port.

> 狀態：早期版本，作者自家試裝中，尚未經第三方安全稽核。
> Status: early, being trialled in the author's own home. Not independently audited.

## 它做什麼

- 一個手機優先的網頁：冷氣、窗簾、電視、門窗感應、洗衣機狀態、鐵門、場景。
- 只能操作你在設定裡列出的設備與動作，其他一律拒絕。
- 鐵門有額外保護：預設關閉遠端操作；網頁上要長按再確認（防誤觸）；兩次指令至少間隔 65 秒，另有每分鐘操作上限。
- 打開鐵門遠端總開關之前會先發一則 Telegram 通知，確認送達才會打開；通知送不到就打不開。關閉不受限制。
- 從主控板送出的每次鐵門指令都發 Telegram 通知。牆上按鈕、遙控器或 Home Assistant 離線期間的動作不保證偵測得到。
- 啟動時在日誌印一份自我檢查。必要設定缺少、格式錯誤，或密碼是已知的展示值時拒絕啟動；開啟 Tailscale 時，裝置與這台主機（跑虛擬機的那台電腦）的位址仍是範例值也會拒絕。其他欄位（設備、聊天代號、節點名稱、Tailscale 帳號）不會檢查是否仍是範例值，請自行核對。
- 連不到 Home Assistant 或通知設定無效時仍會啟動，並在自我檢查標示。

## 安全設計

- 容器不對映任何埠，也不使用主機網路。網頁只聽容器內的 Unix socket。
- Tailscale 跑在同一個容器裡，由 Tailscale Serve 提供 HTTPS。
- 每個請求都要同時符合：來自你登記的裝置（最多兩台）、你的 Tailscale 帳號、正確的節點名稱。不符合就回 403，連登入頁都看不到。
- 通過之後仍要帳號密碼登入，並有登入次數限制。站主的登入綁在登入時的那台裝置，拿到別台不能用。
- 連 Home Assistant 用 Supervisor 提供的內建權杖，不需要你另外建立長期權杖。這把權杖等同 Home Assistant 管理員：程式只用它控制清單上的設備與場景，另外會讀取實體狀態（登記模式會列出實體名稱）。
- Tailscale 自己的輸出含帳號、位址與節點名稱，不會進 App 日誌；日誌只有固定的狀態代碼，以及第一次登入用的網址。Tailscale 的日誌上傳是關的，官方因此無法協助除錯。
- 主控板與 Tailscale 兩個常駐程式各用一個沒有特權的使用者執行；容器入口以 root 執行，負責交接設定與監看。

安全不依賴程式碼保密。如果你發現問題，請開 issue；涉及可利用的漏洞請不要公開細節，先用 GitHub 的私下回報功能。

## 安裝

1. 在 Home Assistant 的 App 商店加入這個儲存庫的網址。
2. 安裝「家電主控板」。目前只支援 aarch64。
3. 先只打開 `register_mode` 啟動一次，從日誌抄下你要用的設備名稱，然後關掉它。
4. 填好 `site_config`（一行 JSON）、`owner_password`、`telegram_token`。`site_config` 的欄位與必填項目見範例 `appliance_panel/config/site_config.example.json`：設備、房間標題、站主帳號與顯示名稱、Telegram 聊天代號。
5. 啟動並確認日誌裡的自我檢查都通過。這時還沒有人連得進來；tailscaled 的兩項此時顯示「未啟用」是正常的。
6. 最後才打開 `tailscale_enabled`，並先在 `site_config` 補上下面「開啟 Tailscale 之前」的欄位。第一次開啟時，日誌會出現 Tailscale 登入網址，完成登入後才連得進來。任何人拿到這個網址都能把節點加到自己的帳號，不要貼給別人。

`site_config` 可以先在自己的電腦檢查：下載這個儲存庫，在 `appliance_panel` 資料夾裡執行 `python -m app.check_site_config <你的檔案>`（需要 Python 3.10 以上，不需要另外安裝套件）。格式錯誤時只會說哪一欄有問題。

- 場景選填，代號只能是 `home`、`out`、`sleep`，格式為 `{"out": {"name": "出門", "ha_entity_id": "scene.xxx"}}`。登記模式不列場景，請到 Home Assistant 查實體名稱。
- 鐵門需要你先在 Home Assistant 建好一支觸發開關的腳本（填在 `ha_entity_id`），以及一支在繼電器動作時觸發的自動化（填在 `evidence_entity_id`）。沒有鐵門就把範例裡的 `gate_garage` 整段刪掉；它是 `devices` 的最後一項，前一項結尾 `}` 後面的逗號也要一起刪，否則格式檢查不會通過。

### 開啟 Tailscale 之前

- 你的 Tailscale 網路要先開啟 HTTPS 憑證與 MagicDNS，Serve 才拿得到憑證。
- `owner_devices`：你要用來操作的裝置（最多兩台）各自的 Tailscale IPv4 與 IPv6 位址。`owner_tailscale_login`：你的 Tailscale 登入帳號。
- `node_name`：主控板這個節點的完整名稱（結尾是 `.ts.net`）。程式會用第一個點以前的那一段當作節點名稱去登入；如果那個名稱已經有別的裝置在用，Tailscale 會自動加上 `-1` 之類的結尾。登入後請看日誌的「節點名稱與設定相同」：是「否」的話，到 Tailscale 後台把名稱改成 `node_name` 填的名稱，或把 `node_name` 改成後台顯示的完整名稱，然後重新啟動 App。HTTPS 設定是啟動時依當時的名稱建立的，改名後沒有重啟會連不上；`node_name` 和實際名稱不符時，所有請求都會是 403。這個名稱會出現在公開的憑證紀錄裡，不要用姓名或地點。
- `mac_ipv4`、`mac_ipv6`：目前的設計假設 Home Assistant 跑在虛擬機裡，而跑虛擬機的那台電腦（以下稱「這台主機」）也在同一個 Tailscale 網路。這兩欄填的是這台主機的 Tailscale 位址，不是主控板節點自己的。如果 `owner_devices` 列了這台主機的位址，程式會拒絕啟動，因為這台主機上可能跑著其他程式。程式無法確認你填的是不是正確的主機，請自行核對。這兩欄是必填，沒有這樣一台主機的環境目前無法開啟 Tailscale。

### Tailscale 沒有接上時

主控板與 Telegram 通知照常執行，只是還沒有人連得進來。日誌會印代碼，並在 1、5、15 分鐘後重試，之後每 15 分鐘一次。

- `TS_NOT_READY`、`TS_CLI_UNAVAILABLE`、`TS_INTERNAL`、`TS_STATUS_UNREADABLE`：Tailscale 還沒有準備好或沒有回應。
- `TS_UP_TIMEOUT`、`TS_UP_FAILED`：還沒有完成登入，或連線設定沒有成功。
- `TS_LOGIN_URL_LIMIT`：每次啟動最多印 5 個登入網址，要新的請重新啟動 App。
- `TS_NEEDS_ADMIN`：可能需要到 Tailscale 後台核准這台裝置，或開啟 HTTPS。
- `TS_SERVE_NOT_SET`、`TS_SERVE_UNKNOWN`：HTTPS 入口沒有設好或讀不到，先確認 HTTPS 憑證與 MagicDNS 已開啟。

## 請先知道

- 遠端開關門有人身安全風險：你看不到門下有沒有人。請保留原廠的防夾與實體開關，自行評估後果。
- 密碼與 Telegram 權杖以明碼存在 App 設定裡，也會進 Home Assistant 備份，請開啟備份加密。
- 程式不檢查密碼強度，請自行設定夠長且不重複使用的密碼。
- 本專案不提供任何保證，使用後果由使用者自行承擔。

## 授權

MIT，見 `LICENSE`。
