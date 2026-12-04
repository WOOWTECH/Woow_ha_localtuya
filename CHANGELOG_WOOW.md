## 2026-12-04 — Correct LAN control timestamps

- Write the request timestamp into `t`, preserving `uid` when present. Protocol 3.4/3.5 control requests previously retained the literal `"int"` placeholder and added a timestamp as `uid` instead.
- Cover parent and child control payloads on protocols 3.3, 3.4 and 3.5. This corrects the wire format; infrared emission and AC compatibility still require physical verification.

## 2026-12-04 — Prevent stale branding behind image caches

- Keep native brand authentication and image fallbacks, but send private/no-store cache headers for woowtech home image responses. The external HA URL was caching these token-protected PNGs for four hours, allowing the old orange icon to remain visible after deployment.
- Scope the route to this integration; other integrations retain their normal image handling. HA versions without the native brands component remain compatible.

## 2026-12-04 — woowtech home branding

- Use woowtech home throughout the integration UI and installer page, including translated setup text and default entry titles. Keep existing identifiers and user-defined entry names.
- Bundle the owner-supplied blue symbol as local brand icons and logos, including high-resolution variants. Home Assistant 2026.3 or newer serves these images directly; older versions retain their upstream CDN images.

## 2026-12-04 — Preserve partial gateway imports

- Preserve the running entry when a platform cannot unload. Add a real Home Assistant lifecycle check for stored-key startup, local control after a rejected refresh, reload, failed unload, shutdown and restart; LAN traffic is simulated and no cloud credentials are needed.
- Run HACS and Hassfest validation in the active CI workflow; retire the duplicate inactive workflow without adding a recurring schedule. Correct the candidate version, display name and physical-validation scope in the installation instructions.
- Report nonempty, safe reasons when a child times out, rejects its key, or returns no data points. Record the product category and cloud availability separately; cloud-offline status alone does not diagnose a LAN failure.
- Keep healthy siblings when another child's product metadata cannot be mapped. Unsupported entity definitions remain explicit failures rather than being counted as imported.
- Failure logs contain a short device hash and reason code; they omit device names and raw exception payloads that could contain verification inputs.

## 2026-12-03 — Relay validation fixes

- Use a collapsed advanced section in the first gateway form; newer HA versions always enable the deprecated advanced-options property. The legacy cloud path remains available without dummy gateway inputs.
- Redact verification tags embedded in gateway/device names and discovery data from diagnostics, without changing the stored configuration.
- Reject a session handshake whose nonce HMAC does not match; do not log session keys. Relay onboarding on protocol 3.3 requires a decryptable status reply in addition to a heartbeat.
- Use the display name 渥屋家庭 woowtech home in HACS and HA translations; keep the integration domain `localtuya`.

# WoowTech 修改紀錄

基礎：[xZetsubou/hass-localtuya](https://github.com/xZetsubou/hass-localtuya) 2026.07.0，commit `5eb1939`（2026-09-25）。
以下是本倉庫在這之後的所有修改；每一項的原因與細節都寫在對應提交的說明中。

## Unreleased

### 中繼模式：不再需要雲端專案的 Access ID／Secret（新設定的預設）
- 新設定改走「金鑰代送站」（Cloudflare Worker，`https://home-keys.woowtech.io`）：HA 對每台網關只送出網關裝置 ID、渥屋家庭 App 的擁有者帳號和名稱標籤，代送站即時向雲端核對，通過才回傳那一台網關的金鑰、子設備清單和資料點規格。不需要登入或配對碼；中繼模式的設定畫面沒有 Access ID／Access Secret／資料中心欄位。
- 名稱標籤是安裝人員產生的 12 碼隨機英數字，在 App 加在網關名稱後面（`原名稱 #標籤`）。在 App 再改一次名稱，舊標籤立刻失效。
- 一台 HA 可以接多台網關，每台各有一組資料（網關裝置 ID、帳號、標籤、區網 IP）。
- 區網 IP 不會送給代送站，只用於 HA 端：連到該 IP 的 6668 埠，網關必須以同一個裝置 ID 回應、並能用代送站回傳的金鑰正常通訊；也用來分辨多台網關。
- 設定資料新增 `cloud_mode: "relay"`、`relay_url`、`gateways`。帳號、標籤和金鑰視為敏感資料：不寫入日誌、診斷資料中遮蔽。代送站網址有內建預設值，可在進階選項覆寫。
- 已經填過雲端專案金鑰的既有安裝繼續走原本的路徑，不受影響。

### 名稱
- 顯示名稱改為「渥屋家庭 woowtech home」（`manifest.json` 的 `name`）。domain 維持 `localtuya`（改 domain 會讓既有安裝失聯），中繼模式候選版版本為 `2026.12.0+woow.1`。

### 文件與安裝人員頁
- 新增 `installer-page/index.html`：單一檔案、離線可用、不需登入，在瀏覽器內以 `crypto.getRandomValues` 產生標籤，並說明 App 改名、HA 要填的 4 樣資料、多台網關、標籤外流的處理與隱私說明。
- README 與 `documentation/docs/usage/relay_mode.md` 新增繁體中文說明；`cloud_api.md`、`installation.md`、`index.md` 加註舊的雲端金鑰模式與新模式的關係。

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
