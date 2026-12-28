# WoowTech 修改紀錄

基礎：[xZetsubou/hass-localtuya](https://github.com/xZetsubou/hass-localtuya) 2026.07.0，commit `5eb1939`（2026-09-25）。
以下是本倉庫在這之後的所有修改；每一項的原因與細節都寫在對應提交的說明中。

版本號：寫在 `custom_components/localtuya/manifest.json`，發行的 tag 與它相同。`+` 前面的數字每一次發行都要增加；
HACS 與 Home Assistant 比較版本時忽略 `+` 之後的部分，只改 `woow.N` 的版本不會出現在更新提示裡。

## 2026.12.1+woow.4

### 重點
- 新的設定預設使用**中繼模式**：不需要雲端開發者平台帳號，也不用在 HA 輸入 Access ID／Secret。
- 已經用雲端專案金鑰（或停用雲端）設定好的既有安裝照原本的方式運作。
- 需要 Home Assistant 2025.1.0 以上。
- 中繼模式用的金鑰代送站是**測試階段，只提供給受邀的測試戶**，不保證持續提供。代送站無法使用時，已經設定好的設備照常在區網控制，但不能新增網關或子設備，也拿不到新換的金鑰。

### 中繼模式：不再需要雲端專案的 Access ID／Secret（新設定的預設）
- 新設定改走「金鑰代送站」（Cloudflare Worker，`https://home-keys.woowtech.io`）：HA 對每台網關只送出網關裝置 ID、woowtech home App 的擁有者帳號和名稱標籤，代送站即時向雲端核對，通過才回傳那一台網關的金鑰、子設備清單和資料點規格。不需要登入或配對碼；中繼模式的設定畫面沒有 Access ID／Access Secret／資料中心欄位。
- 名稱標籤是安裝人員產生的 12 碼隨機英數字，在 App 加在網關名稱後面（`原名稱 #標籤`）。在 App 再改一次名稱，舊標籤立刻失效。
- 一台 HA 可以接多台網關，每台各有一組資料（網關裝置 ID、帳號、標籤、區網 IP）。
- 區網 IP 不會送給代送站，只用於 HA 端：連到該 IP 的 6668 埠，網關必須以同一個裝置 ID 回應、並能用代送站回傳的金鑰正常通訊；也用來分辨多台網關。
- 設定資料新增 `cloud_mode: "relay"`、`relay_url`、`gateways`。帳號、標籤和金鑰視為敏感資料：不寫入日誌、診斷資料中遮蔽。代送站網址有內建預設值，可在進階選項覆寫。
- 已經填過雲端專案金鑰的既有安裝繼續走原本的路徑，不受影響。

### 名稱
- 顯示名稱改為「woowtech home」（`manifest.json` 的 `name`）。domain 維持 `localtuya`（改 domain 會讓既有安裝失聯）。

### 文件與安裝人員頁
- 新增 `installer-page/index.html`：單一檔案、離線可用、不需登入，在瀏覽器內以 `crypto.getRandomValues` 產生標籤，並說明 App 改名、HA 要填的 4 樣資料、多台網關、標籤外流的處理與隱私說明。
- README 與 `documentation/docs/usage/relay_mode.md` 新增繁體中文說明；`cloud_api.md`、`installation.md`、`index.md` 加註舊的雲端金鑰模式與新模式的關係。

### 發行前修正
- 中繼模式：「新增設備」勾選「自動設定所有可辨識的設備」時不再出錯。
- 修改網關子設備實體的 `entity_id` 後，實體不再從較新的 Home Assistant（測試版本 2026.12.3）消失。
- 子設備一直失敗、代送站回報上游錯誤，或標籤、帳號已經對不上（例如照建議拿掉了標籤）時，向代送站重新取得金鑰的間隔會逐次拉長（金鑰沒變最長 6 小時、上游錯誤最長 1 小時、對不上時從 30 分鐘起最長 6 小時）。原本連得上的子設備失敗時，「金鑰沒變」的等待最多每小時提早結束一次。重新啟動 HA、重新載入整合，或用「新增或更新網關」儲存後重新計算。
- 代送站網址必須是 `https://`（只有本機位址可用 `http://`，供測試用），也不跟隨重新導向。
- 3.3 網關只回覆「data unvalid」時，顯示專屬的說明，不再說 IP 上的設備不對。
- 網關的子設備都已經設定過時，直接說明原因與做法，不再要求按子設備上的按鈕。改用中繼模式的步驟寫在 `documentation/docs/usage/relay_mode.md`。
- 中繼模式：網關名稱在 App 裡帶著的名稱標籤，整合收到後就拿掉，不會出現在裝置清單、確認訊息和日誌裡（先前「自動設定所有可辨識的設備」會把含標籤的網關名稱顯示在畫面上、寫進 INFO 日誌）。
- 重新設定既有設備時，如果雲端回傳了新金鑰，日誌（INFO 等級，預設不輸出）不再印出新舊金鑰。上游原版也有這個問題；開過 INFO 或 DEBUG 日誌的人，分享舊日誌前請先檢查。
- **名稱裡沒刪掉的舊標籤不再帶進 HA**：裝安裝人員頁格式（`#` 加 12 碼英數字）的其他標籤，和目前這個一樣會從網關名稱拿掉。之前舊標籤會出現在確認畫面和診斷資料，而代送站仍然接受它。
- 安裝人員頁：改名步驟提醒先刪掉名稱裡以前加的 `#標籤`：舊標籤只要還在名稱裡，代送站仍然接受它。README 與中繼模式說明同步補上。
- 安裝人員頁：「已複製」、複製失敗與重新產生的提示固定顯示在畫面下方。原本接在標籤清單後面，手機上有 3 台網關時就看不到。
- 安裝人員頁：移除其中一台後，其他網關的編號不再往前遞補，避免把標籤貼到別台。
- 網關主動送來一個讀不出內容的狀態訊框（3.3 的「data unvalid」）時直接忽略，不再丟出程式錯誤（`TypeError`／`AttributeError`）。
- 繁體中文「儲存網關」確認畫面不再要求按一個不存在的「提交」鈕。
- 中繼模式：雲端拒絕提供資料點（呼叫額度用完、方案到期等）時，代送站仍回傳金鑰並註明 `specs_unavailable`；整合照常使用金鑰、保留已知的資料點，沒有資料點的子設備顯示雲端的原因而不是「請喚醒設備」，之後自動重新索取。
- 中繼模式：上一項的雲端原因跟著 Home Assistant 的系統語言顯示（英文、繁體中文），包括新增／更新網關的確認畫面、「自動設定」的錯誤和批次新增清單。手動新增的設備即使在區網有回報資料點，也先說明雲端沒有提供（其他語言看到英文）。批次自動設定一台都加不了時列出原因，不再直接回到表單。
- 中繼模式：「沒有可以加入的子設備」的逐台原因改列在畫面說明裡，紅色錯誤框不再出現程式碼符號和擠成一段的清單。
- 中繼模式：雲端沒有給完整資料時，不再把已知的整數資料點改成整合讀不懂的類型（之後的自動設定會漏掉上下限、間距和倍率）。
- 網關斷線時（例如 3.4／3.5 網關重新配對、舊金鑰握手失敗），日誌不再每次重試都多一筆 ERROR「Future exception was never retrieved」。
- 繁體中文翻譯補齊：英文翻譯檔的每一個字串都有中文。
- 中繼模式：3.1～3.3 網關重新配對後，即使它還接受連線、照回心跳（畫面看起來正常但控不動），只要這條連線上沒有任何能用舊金鑰讀出的內容，整合會記一行 WARNING 並向代送站重新取得金鑰。**只用模擬網關測過**；名稱標籤已經拿掉時仍要手動更新。
- 網關子設備改成「前一台 3 秒沒回就先問下一台」：被牆壁開關斷電的燈不再讓後面的設備各多等 25 秒，代送站沒有回應時也不再卡住其他子設備。
- 版本號改為每次發行 `+` 前面的數字都增加。

### 紅外線遙控器（`remote` 實體）
- 兩台以上紅外線遙控器時，存任一台的碼不再蓋掉其他台學過的碼。所有遙控器共用記憶體裡同一份資料；儲存檔名與格式不變，舊版學到的碼升級後和降版後都讀得到。
- 刪除別台遙控器學的指令後，同名稱的其他指令不再暫時找不到。例外：某台上某個名稱的指令刪光後，其他遙控器仍可能找不到別台學的同名稱指令（舊版重新啟動後也一樣）。
- 新加入的紅外線遙控器可以直接發送和學習，不再回報「is turned off」要先開啟或重新啟動。
- 學習只收開始學習之後收到的碼：閒置時、剛連線時或上次逾時後網關回報的碼，不會再被存成下一個指令。
- 以上只用自動化測試和模擬的紅外線網關測過，沒有實機驗證。

### 升級須知
- 更新後請重新啟動 Home Assistant。
- 從 `2026.7.0+woow.1` 或候選版 `2026.12.0+woow.3` 升級，既有的整合項目不需要重新設定。在 Home Assistant 2025.1.0 與 2026.12.3 上的離線演練（模擬的網關與雲端，沒有實機）中，舊式與中繼模式的項目升級前後，實體 ID、名稱與網關連結一致。
- 仍是預設標題（`localtuya`、`LocalTuya`、「渥屋家庭 woowtech home」）的整合項目會改名為 `woowtech home`；自己取的名稱保留。
- 要從雲端專案金鑰模式改用中繼模式，請先看 `relay_mode.md` 的「從雲端專案金鑰模式改用中繼模式」。

### 驗證範圍
- 實機（2026-12-28，一個案場、一台網關）：從 `2026.12.0+woow.3` 換成本版，198 個實體與實體 ID 不變、沒有錯誤日誌；一個牆壁開關開、關各一次，設備有回報，沒有人在現場目視。測完換回上一版。
- 上面「發行前修正」與紅外線的各項修正只經過自動化測試與模擬器驗證，**沒有在實機上逐項驗證**。
- 實機紀錄與沒有驗證的項目，見 README 的「實機驗證」。

### 已知限制
- **降版**：降回 `2026.7.0+woow.1` 後，中繼模式的整合項目無法載入（設定錯誤），它的實體不可用。要降版請先刪除中繼模式的項目；如果已經降版，升回本版即恢復，不需重新設定。舊式與停用雲端的項目降版後照常運作。
- **網關重新配對後，不要等整合自己更新金鑰**：3.4／3.5 網關一律不會自己取得新金鑰，3.3 網關只有在名稱標籤還掛在 App 的網關名稱上時才可能自己更新（只用模擬網關測過）（上一版 `2026.12.0+woow.3` 就是如此）。請產生新標籤、在 App 把網關改名，再到整合的設定選單選「新增或更新網關」重新填 4 項資料。
- **不能只移除一台網關**：中繼模式的整合項目沒有移除單一網關的選項。刪掉它的子設備後，網關的紀錄（帳號、標籤、IP）仍留在設定裡，之後仍可能向代送站查詢；要清掉只能刪除整個整合項目（其他網關也會一起移除）。
- 中繼模式只帶入網關底下的子設備；自己連 Wi-Fi 的設備不在其中。
- 3.3／3.4 網關只有自動化測試，沒有實機驗證。只回覆「data unvalid」的 3.3 網關目前無法用中繼模式加入。
- 少數由程式組出的文字仍是英文：批次新增與舊式網關上架的確認訊息、子設備加入失敗的原因（雲端沒有提供資料點這一項除外）、設定實體畫面的部分字句。

### 開發紀錄（2026-12-03～12-04，英文）

#### 2026-12-04 — Correct LAN control timestamps

- Write the request timestamp into `t`, preserving `uid` when present. Protocol 3.4/3.5 control requests previously retained the literal `"int"` placeholder and added a timestamp as `uid` instead.
- Cover parent and child control payloads on protocols 3.3, 3.4 and 3.5. This corrects the wire format; infrared emission and AC compatibility still require physical verification.

#### 2026-12-04 — Prevent stale branding behind image caches

- Keep native brand authentication and image fallbacks, but send private/no-store cache headers for woowtech home image responses. The external HA URL was caching these token-protected PNGs for four hours, allowing the old orange icon to remain visible after deployment.
- Scope the route to this integration; other integrations retain their normal image handling. HA versions without the native brands component remain compatible.

#### 2026-12-04 — woowtech home branding

- Use woowtech home throughout the integration UI and installer page, including translated setup text and default entry titles. Keep existing identifiers and user-defined entry names.
- Bundle the owner-supplied blue symbol as local brand icons and logos, including high-resolution variants. Home Assistant 2026.3 or newer serves these images directly; older versions retain their upstream CDN images.

#### 2026-12-04 — Preserve partial gateway imports

- Preserve the running entry when a platform cannot unload. Add a real Home Assistant lifecycle check for stored-key startup, local control after a rejected refresh, reload, failed unload, shutdown and restart; LAN traffic is simulated and no cloud credentials are needed.
- Run HACS and Hassfest validation in the active CI workflow; retire the duplicate inactive workflow without adding a recurring schedule. Correct the candidate version, display name and physical-validation scope in the installation instructions.
- Report nonempty, safe reasons when a child times out, rejects its key, or returns no data points. Record the product category and cloud availability separately; cloud-offline status alone does not diagnose a LAN failure.
- Keep healthy siblings when another child's product metadata cannot be mapped. Unsupported entity definitions remain explicit failures rather than being counted as imported.
- Failure logs contain a short device hash and reason code; they omit device names and raw exception payloads that could contain verification inputs.

#### 2026-12-03 — Relay validation fixes

- Use a collapsed advanced section in the first gateway form; newer HA versions always enable the deprecated advanced-options property. The legacy cloud path remains available without dummy gateway inputs.
- Redact verification tags embedded in gateway/device names and discovery data from diagnostics, without changing the stored configuration.
- Reject a session handshake whose nonce HMAC does not match; do not log session keys. Relay onboarding on protocol 3.3 requires a decryptable status reply in addition to a heartbeat.
- Use the display name 渥屋家庭 woowtech home in HACS and HA translations; keep the integration domain `localtuya`.

## 2026.7.0+woow.1（2026-09-29）

### 快照：實測案場部署的版本（`023742e`，2026-09-24～25 開發）
這一批最早是在另一台機器上開發並逐項提交，那一份目前無法取用，所以在這裡以「部署在實測案場的程式碼」整批收錄。內容包括：

- 燈：白光／色溫指令不再夾帶彩色 DP，彩色指令不再夾帶色溫 DP
- 重連：一般設備改為指數退避（5→60 秒），同一輪的重試之間稍作間隔
- 借來代表網關的子設備查不到狀態時，不再拆掉整條網關連線
- 網關連線改用網關廣播的協定版本，不用子設備上設定的版本
- 子設備查不到資料點時，先請網關刷新、再查一次
- 握手第一步失敗時，錯誤訊息會說明可能原因（金鑰錯誤或連線數已滿）
- 新功能：以 IP 上架整台網關（設定選單 `add_gateway`）
- 上架時用一條共用連線逐台驗證子設備（`GatewaySession`）
- 共用連線：單一逾時不再牽連其他請求；取消改為失敗；序號分配與送出合為一步；子設備回覆最長等 25 秒
- 分批的子設備在線報告：看完一整輪才判定缺席（`split_subdev_report`）
- 網關閒置後第一次連線常被拒，改為自動重試
- 子設備的資料點只查一次，不再重複查四個範圍
- 上架改為背景執行並顯示進度，不會因網頁逾時而中斷
- 電池型子設備以雲端描述的資料點上架；忙碌中的網關漏掉的查詢會重試

### 之後的提交
| 提交 | 內容 |
|---|---|
| `643669f` | 情境開關（0/1/2 型按鍵）與紅外線控制器可以上架；紅外線這類只能送不能收的子設備不再被查詢狀態 |
| `5421174` | 情境按鍵同時接受雲端兩種 DP 名稱（`switchN_value` 與 `switch_modeN`） |
| `2c73718` | 上架時等待 HA 現有的網關連線恢復並共用，不另開連線；上架失敗一定留下原因；修正實體跨設備沿用 |
| `7cf4f03` | 挑選插電、會回應的子設備來代表網關連線；網關連線不繼承電池設備的睡眠設定 |
| `103ef8d` | 網關連線斷線後同一輪內重試，最長等 10 秒 |
| `b9a7614` | 等待回覆時不再佔住請求鎖，心跳不會被睡眠中的設備擋住 |
| `05832c0` | 支援協定 3.3、3.4 網關：心跳自動偵測、無廣播時以握手判斷版本、3.3 `data unvalid` 不影響共用連線 |
| `b60e895` | 補回網關相關的測試 |
| `a4aaef2` | 翻譯檔維持上游原本的格式（只有新增的項目） |
| `f75b9f3` | 只能送不能收的子設備（紅外線控制器）斷線重連後會恢復可用，不再一直顯示不可用 |
| `c1a0de0` | 子設備狀態回覆改用 cid 配對：M1 不沿用請求序號，開機時分批的在線清單會讓回覆錯開，重啟後部分實體一直不可用；實體可用狀態與 HA 不一致時一定更新 |
| 本版 | 新倉庫設定：README、manifest 與 HACS 名稱、移除上游的文件發佈／過期議題／發行草稿流程、收錄 `tools/tuya-gw-onboard` |
