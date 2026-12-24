# WardLens

WardLens 是給台灣 PGY／住院醫師使用的 Windows 工具，分為「本班工作台」、「查房前整理」與「急症處置」。它以唯讀方式整理 VGH EMR 病人清單與選取病人的 admission note、progress note、用藥、生命徵象、檢驗趨勢及報告索引，再由使用者決定是否把「先去識別、再人工預覽」的內容送往 OpenRouter。

> 狀態：`v0.11.4` 是本機網頁介面的 portable pilot，更新燈號與住院核對、新增「我的病人」和跨清單診斷，保留桌面備援。使用者已回報上一版資料載入、AI 與獨立瀏覽器測試可用；新版介面與臨床資料涵蓋仍需院內實機驗收。病歷擷取沿用既有 Requests 流程，主介面不需要 Selenium 或 WebDriver。它不是已核准的醫療器材，不會自動寫回 EMR。

**個人版只需下載一包。** 在可信任的個人電腦上，點「設定 → 製作個人版 ZIP」。貼一次 Key 和獨立通關片語，取出 WardLens.exe 旁的私人 ZIP 或按「下載個人版 ZIP」。院內完整解壓，點「解鎖 AI」，不用再輸入長 Key。加密包只供本人使用，請勿上傳 GitHub 或交給他人。[詳細步驟與限制](docs/SHIFT_PILOT.md)

## 院內測試與問題回報

v0.11.4 單人載入遇到無法辨識的床位文字時，改用病歷號與住院選單核對。畫面及匯出會標示「床位未核對」。按床整理、急查與暫存仍要確認床位。\n\nv0.11.3 區分床位顯示格式和實際欄位不一致。可辨識的純數字床號補零或病房床號連寫會再查當下病房清單。無法確認時仍會停止，診斷不含實際床位。\n\nv0.11.2 在病歷號複查缺少床位時，自動以最新病房清單核對病歷號、床位和住院序號。遇到轉床、衝突或無法確認的清單會中止載入。

v0.11.1 改善燈號清單欄位對齊、隱藏病歷號與多行表頭辨識。無法核對的列以原因和數量合併顯示。若整批被略過，請改用病房或病歷號核對。診斷增加表單與清單的結構統計。

同一次登入先比對「醫師燈號」與「我的病人」，再由病房或病歷號整理一床。遇到「需核對」請看卡片上的代碼。請在登出前選「院內測試 → 下載診斷檔 JSON」，按 Ctrl+J 找到 `WardLens-Debug.json`。檔案只記錄固定分類、計數與旗標，分享前請確認內容與院內規定。不要將診斷檔或病歷貼到公開 Issue。

## 目前功能

- 網頁版可釘選、儲存本班筆記或將 AI 草稿加入筆記，登出清除。選床與單床頁顯示帶時間的小型趨勢圖。同時有衝突數值時並列，請回原系統確認。
- 查房增加體重、報告階段、管路／處置線索和用藥摘要。僅在明確標示時排除取消醫囑，查房可折疊可辨識的例行沖管。原文可核對。按「整理用藥與抗生素起始日」準備問題，核對後再送出。
- 「設定 → 選擇常用模型」可按路由與廠牌套用內建選項或載入 [OpenRouter ZDR 目錄](https://openrouter.ai/docs/guides/features/zdr)。選單無法保證帳戶有額度或該路由支援所選推理參數。

- 顯示超過 15 人的清單，追蹤分頁、去重、頁面宣告總數與實際取得數。
- 只在使用者選取病人後抓詳細內容，不預抓整批病歷。
- [本班工作台和院內驗收操作表](docs/SHIFT_PILOT.md)涵蓋病房＋床號、燈號、三床整理、急查、定時待辦與免終端機回報。可單獨使用本機整理功能。網頁版可選醫師燈號、我的病人、病房或病歷號。輸入燈號會保留前後字母並轉大寫。
- 本機整理最新 admission note 頂端 TODO、近期報告與用藥；未辨識 TODO 時只顯示原文摘錄，不當成醫囑。
- 程式直接從來源表格整理趨勢，CBC 優先 WBC／Hb／PLT，differential 可展開。每列顯示最近一次時間與跨度，展開可看完整觀測點的座標圖與資料表；未知時間另列，不同單位、檢體與方法分組，含少見及定性檢驗。
- 產生查房重點、英文 Admission Note、自由提問與成人住院急症處置草稿。
- 兩個 AI 頁各有可編輯病人資料框、問題／目前病況框與回答區；資料框刪改後，不會另外附回原始病歷。各頁可帶入已載入資料或重新抓取。
- 回答顯示 Markdown 標題、表格與清單，可複製純文字或展開 Markdown 原文。背景 prompt 與完整 input 平時收合，按「預覽並送出」才檢查。
- 內建 prompt 以精簡問題與趨勢為主，主文不堆疊 SRC／hash／D±日碼；仍保留會影響判斷的時間間隔、資料過舊與矛盾。既有自訂 prompt 不會被覆寫。
- 保留快速整理／急症第一輪與慢速複核，提供 OpenAI、Claude、Gemini 共七條路由。
- OpenRouter 瀏覽器一鍵登入（OAuth PKCE），不必手打長 key；亦可貼上一次並存入 Windows Credential Manager。
- 開發者模式可調整七條路由的模型 ID、reasoning、max tokens 與四套 system prompt，並從 OpenRouter 即時載入最新／ZDR 模型目錄；升級保留自訂模型與 prompt。
- 預覽遇到疑似長識別碼時，可在本機編輯遮罩後重新檢查；不會直接解除阻擋。
- 預設近一年，可選 1／3／6／12／24 個月。依院內頁面選單發現檢驗類別、追蹤一般報告索引與明細分頁，不再只取 CBC／生化或最新 12 份。顯示擷取進度，可停止並保留部分資料；失敗或未核對的涵蓋會明示。
- 一般報告以段落與表格呈現，可搜尋標題及本機已取得全文。完整報告按需展開，原文保留在本次記憶體供核對。
- 載入 AI 資料框時先自動移除有標示的姓名、病歷號、報告／檢體編號等行政欄；保留年齡、檢驗、檢體、數值、單位與臨床日期間隔。兩頁顯示處理狀態，手動貼文後可按「重新去識別化」。
- 另讀本次住院 TPR 表，保留生命徵象時間與欄位；缺少 BP／HR／T／RR／SpO₂ 或日期會明示，舊數值不代表現在狀況。
- 預設不傳 `max_tokens`，由供應商決定額度；開發者模式仍可手動設定。舊版內建額度會遷移，模型／prompt 保留。
- 「院內測試」中的瀏覽器相容性測試以 Edge／WebDriver 開啟本機合成頁，測試中文、18 列表格與動態更新，並可儲存不含病歷的診斷紀錄。這是 Selenium 前置測試，尚未替換 EMR 擷取。
- 開發者設定可匯入／匯出 JSON；不含 API key，但會包含完整自訂 prompt。
- 一鍵複製「實際去識別 input」到其他 AI；60 秒後在瀏覽器權限允許、剪貼簿仍相同時嘗試清除，不保證清除成功。
- 匯出本機 DOCX／CSV patient list；未載入欄位明確標示「不代表沒有資料」。
- 合成 18 人 Demo，可在不連 EMR、不使用 API key 的情況驗證介面。

## 快速使用

1. [直接下載 v0.11.4 Portable ZIP（含 WardLens.exe）](https://github.com/YHHuan/wardlens/releases/download/v0.11.4/WardLens-Portable.zip)，或從 [GitHub Releases](https://github.com/YHHuan/wardlens/releases) 選 `WardLens-Portable.zip`。不是「Code → Download ZIP」或 `WardLens-Source.zip`。
2. 將 ZIP **完整解壓縮**到本機資料夾；`WardLens.exe`、`runtime`、`app`、`packages` 必須放在一起，不可只複製單一 EXE／BAT。
3. 雙擊 **`WardLens.exe`**，會出現小控制視窗並優先以 Edge InPrivate 開啟本機工作台；Edge 不可用時嘗試預設瀏覽器。第一次使用「合成資料 Demo」登入，確認能載入 18 人清單。若需查看啟動訊息，可用同包的 `Start-WardLens.bat`。
4. 真實環境取消 Demo，輸入入口網帳密和自訂本班 PIN（6 至 12 位數字）。帳密只留在本次記憶體，不會儲存。
5. 輸入醫師燈號／病房後載入清單，選一名病人；病人標題旁選回溯月份（預設 12，即一年），再載入詳細資料。更改範圍後需重新載入。
6. 若院方允許外部 AI，到「設定」啟用外部 AI、確認政策，再按「用瀏覽器登入 OpenRouter」；新連線預設只用於本班。
7. 可先按「檢查連線 / 模型」確認 key 與公開目錄（不傳病歷、不生成）；再用合成 Demo 測試實際生成。帳戶須有足夠 credits／key 額度。
8. 「查房前整理」先顯示本機總覽與趨勢。「查房前整理」及「急症處置」各有獨立的病人資料框、問題／病況框與回答。背景 prompt 不必操作；需要修改時進開發者模式。
9. 按「預覽並送出」，閱讀去識別資料及本次模型。識別碼須先遮罩並「重新檢查」；若為誤判的臨床值，可逐項勾選核對；背景 prompt／完整 input 可展開核對。勾選本次確認後才按「確認送出」。

重新整理網頁會失去本次連線憑證，請從控制視窗按「開啟工作台」。需要舊介面時，按「切換桌面備援」、執行 `Start-WardLens-Desktop.bat`，或以 `WardLens.exe --desktop` 啟動。關閉控制視窗或按「結束」會停止本機服務；只關網頁不等於結束程式。操作說明見 [本機工作台](docs/LOCAL_UI.md)。

從舊版升級請關閉舊視窗，將新 ZIP 解壓縮到另一個資料夾，再確認版本為 `0.11.4`。API key、自訂模型與 prompt 沿用原本的本機設定；病歷草稿只在記憶體，不會搬到新版、桌面備援或自動存檔。

目標電腦不需要安裝 Python、pip 或套件，也不需要系統管理員權限。若沒有出現視窗，雙擊 `Diagnose-WardLens.bat`；它會保留命令視窗並產生不含病歷、帳密、API key 與絕對使用者路徑的 `WardLens-Diagnostics.txt`。

若登入與清單正常，但載入病歷出現「未預期錯誤」，v0.3.1 會顯示操作／例外代碼及 `operation-error.log` 的位置（通常是 `%LOCALAPPDATA%\WardLens`）。該檔只包含版本、錯誤類型與程式位置，不含病歷、帳密、API key、原始回應或例外訊息。請回報這份診斷，不要上傳病歷 HTML。`Diagnose-WardLens.bat` 是離線檢查，無法單憑它確認院內連線正常。

急症頁面的文字框可用 Windows `Win+H` 語音輸入。若病人有 peri-arrest、嚴重呼吸窘迫、休克、意識惡化或大出血，先叫 senior／RRT／Code／ICU，不要等待模型。

## Fast 與 Slow 怎麼選

| 模式 | 預設模型 | 推理 | 建議用途 |
|---|---|---|---|
| `fast` | `openai/gpt-6.1-sol` | low | 日常查房整理、TODO、報告摘要 |
| `emergency_fast` | `openai/gpt-6.1-sol` | low | 急症第一輪；不可等 AI 才處置 |
| `deep` | `openai/gpt-6-astra` | high | 複雜處置、來源矛盾、第一輪後複核 |
| `gemini_fast` | `google/gemini-3.8-flash` | low | 快速替代模型 |
| `claude_second` | `anthropic/claude-sonnet-5.5` | high | 跨模型第二意見 |
| `claude_deep` | `anthropic/claude-opus-5.5` | high | Claude 深入複核 |
| `gemini_deep` | `google/gemini-4-argon` | high | Gemini 深入複核 |

型號於 **2026-10-16** 依 [OpenAI 官方目錄](https://developers.openai.com/api/docs/models)、[Claude 官方目錄](https://platform.claude.com/docs/en/models/overview)、[Gemini 官方目錄](https://ai.google.dev/gemini-api/docs/models) 與 [OpenRouter 即時模型資料](https://openrouter.ai/api/v1/models) 核對。這不是臨床效能評測；快速／深入是工作流程配置，沒有保證秒數。Anthropic 另有更新的 Fable 5.1，但核對當下沒有 OpenRouter ZDR endpoint，因此不列為本版臨床預設。

急症採「Sol/low 先整理 → 病人穩定後 Astra/high 或跨模型複核」。實際延遲取決於 input 長度、推理預算、provider 與網路。每次送出前會檢查當前模型／reasoning 相容性及 ZDR 目錄，不自動換模型或放寬隱私條件。若已自訂舊模型，可在網頁開發者編輯器更新 model ID；桌面備援另有「模型改用新版內建值（保留 prompt）」按鈕。

OpenAI 官方建議以較低 reasoning effort 壓低延遲，只有在評測顯示有實質收益時提高；OpenRouter 支援 per-request `provider.zdr=true`。WardLens 會先即時檢查該模型是否仍有 ZDR endpoint，檢查失敗就不送出。[OpenAI model guide](https://developers.openai.com/api/docs/guides/latest-model) · [OpenRouter ZDR](https://openrouter.ai/docs/guides/features/zdr)

## API key 不必手打

推薦按「用瀏覽器登入 OpenRouter」：WardLens 會產生 PKCE verifier、只在 `127.0.0.1` 暫時監聽一次 callback，開啟 OpenRouter 官方授權頁，再自動交換 user-controlled API key。callback 只帶短效授權碼，不帶病歷；網頁版新連線預設只在記憶體，取消「新連線只在本班使用」才儲存至 Windows Credential Manager。OpenRouter 官方支援桌面／local-first app 使用任意 localhost port。[OpenRouter OAuth PKCE](https://openrouter.ai/docs/guides/overview/auth/oauth)

院內瀏覽器若擋 OAuth，可在「設定 → 貼上 API key」貼上一次並驗證儲存。Key 不會從後端回傳到網頁狀態；清空輸入框不等於清除系統剪貼簿。桌面備援仍提供「從剪貼簿貼上一次」。移除本機 key 不等於在 OpenRouter 撤銷，停用時仍須到 OpenRouter 帳戶撤銷該 key。

## 開發者模式

在「設定」啟用開發者模式並儲存，再按「開啟編輯器」可操作以下項目；桌面備援的入口仍是「隱私與模型」：

- 編輯上述七條路由的模型 ID、reasoning 與 token 上限；可只更新模型並保留 prompt。
- 即時取得 OpenRouter 全部模型或目前具有 ZDR endpoint 的模型清單。
- 分別編輯查房、Admission Note、急症與病人問答 prompt；變更後既有 outbound 預覽會立即失效。
- 跨電腦匯入／匯出不含 key 的 JSON；桌面備援另可回復內建值。

傳輸端刻意固定為 OpenRouter；開發者設定不能偷偷改成其他 host。完整操作與安全邊界見 [docs/DEVELOPER_MODE.md](docs/DEVELOPER_MODE.md)。

## 隱私與安全邊界

- 雲端 AI 預設關閉；ZDR 預設開啟且 fail closed。
- 去識別是 deterministic 過濾加人工預覽，不代表法律上的匿名化。姓名、病歷號、床位、電話、email、精確日期等會被移除／相對化，未標示的疑似長碼會暫停並要求逐項人工核對或遮罩。
- 實際送出的 canonical prompt 必須與使用者看到的 SHA-256 完全一致。
- API key 不寫死、不放 GitHub；使用 Windows Credential Manager。EMR 帳密不保存。
- 不把病歷、prompt 或 response 寫入 log；audit 只有時間、事件、模型與 payload hash。
- 不自動寫回 EMR，不自動下 order，個人 Windows 帳戶可選擇加密保存最多 24 小時的部分數值，預設關閉。共用帳戶請勿啟用。
- 網頁只連 `127.0.0.1` 本機服務；靜態資源隨包附上，不用 CDN。臨床狀態及連線 token 留在記憶體，不寫入網頁儲存空間；`no-store` 與 InPrivate 不保證瀏覽器、擴充功能或作業系統絕不留痕。

台灣《個人資料保護法》把病歷、醫療與健康檢查列為個人資料及特種資料，且要求不得逾越特定目的必要範圍；是否可把院內資料交由外部處理者，必須由院方依其契約、告知、跨境、安全維護與內規判斷，不是勾選 ZDR 就自動合法。[全國法規資料庫](https://law.moj.gov.tw/LawClass/LawAll.aspx?pcode=I0050021)

「院內電腦是封閉環境」只適用於本機擷取與整理。按下送出 OpenRouter 時，去識別後的 payload 仍會經網路交給 OpenRouter／上游 provider；ZDR 是留存控制，不代表資料從未離開院內。WardLens 因此不會略過預覽、逐次確認或 ZDR fail-closed。

完整威脅模型見 [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md)。

## EXE 與 portable package

實際比對可運作的 `vgh-psy-extract` 後，關鍵不是 BAT 本身能繞過防護：BAT 最後仍啟動一份 Python。它使用 Python Software Foundation 官方發行的 runtime，而舊 WardLens one-file／onedir 則含每次 build 都會改變、且沒有可信 publisher 的 PyInstaller executable。院內端點政策很可能在 Python process 啟動前就封鎖後者，因此 WardLens 看起來「完全沒反應」，也來不及寫 Python 錯誤紀錄。

`v0.3.0` 起使用官方 PSF runtime：完整 runtime ZIP 先以 python.org SPDX 所列 SHA-256 驗證，CI 再驗證 `python.exe`、`pythonw.exe`、`python314.dll` 的 Authenticode publisher。應用邏輯與第三方套件都是 `.py`／resource，第三方 pure-Python wheels 全部鎖版本與 SHA-256。

`WardLens.exe` 是從本 repo C 原始碼編譯的小型啟動器，只以明確路徑啟動同包的官方 `pythonw.exe`，不解壓到暫存目錄、不安裝、不下載、不呼叫 shell，也不需要管理員權限。預設開啟控制視窗與本機網頁，目標電腦不需要 Node、pip 或 WebDriver；BAT 保留為啟動與診斷備援。**專案啟動器尚未有 Authenticode 簽章；PSF 的簽章只涵蓋其 runtime**，不能因此保證院內一定放行。編譯來源、launcher SHA-256 和 runtime 來源記在 `BUILD_PROVENANCE.txt`。

這會大幅減少未知 executable，但不能保證任何特定醫院政策一定放行。若仍被阻擋，應把 Release 的 `SHA256SUMS.txt`、`BUILD_PROVENANCE.txt` 與診斷結果交給院內 IT 做 publisher／hash allowlist；不要停用 Defender 或規避政策。

## VGH adapter 的防呆

依公開工具與 `labdata_runner` 經驗重新實作，沒有直接複製未授權原始碼：

- 每名病人先跑 `findPatient → findEmr` 建立 context，再讀後續 endpoint。
- 所有 request 共用 rolling 60/min limiter，避免病人內 detail request burst。
- 網路例外後丟棄整個 `requests.Session`；不在壞 session 上假裝重新登入。
- `resdtable`／`reslist` 不存在時視為介面異常，不回傳空資料。
- `Error.jsp`／強 block marker 會乾淨停止；正式報告文字中的單字 `blocked` 不會誤判。
- 病人清單總數不符、重複頁面或達上限時標示 incomplete。
- 不使用 `resdtmonth=00`；預設 12 個月，介面可選 1／3／6／12／24 個月。舊版預設 3／60 個月會遷移一次，之後自行選回 3 個月會保留。
- 跨年索引分年查詢，日期未知的可讀報告也保留並標記。只追蹤核對過的同院、同病人、唯讀連結；未知或不安全的頁面不猜網址。保留有限請求／頁數上限以防循環；觸頂、失敗或截短會標示部分完成，不宣稱完整涵蓋。

預覽修正、OpenRouter 連線及趨勢限制見 [AI 與歷史資料操作說明](docs/AI_AND_TRENDS.md)。

真實 pilot 步驟見 [docs/VGH_PILOT.md](docs/VGH_PILOT.md)。

## 瀏覽器測試與回傳紀錄

這是評估未來 Selenium 擷取的獨立測試，**不是使用本機網頁的必要步驟**。開啟「院內測試」中的瀏覽器相容性測試→「執行本機測試」→「儲存診斷紀錄」，將 `WardLens-Browser-Diagnostics.txt` 回傳即可。先檢查 Edge／驅動版本；未準備驅動或版本不合仍會產生紀錄。

首次可在自己的連網電腦按「從 Microsoft 準備驅動（需外網）」，再把完整資料夾帶到自己的院內電腦測試。公開 ZIP 不含 Microsoft WebDriver，因其附帶 EULA 限制重新散布。準備動作明確從 Microsoft 下載並核對 SHA-256，不安裝或更改系統政策。測試本身只用新的暫時設定檔與合成頁，不登入醫院。PASS 尚不代表院內 EMR 可操作，也不能保證不被辨識或阻擋；完整步驟與代碼見 [docs/BROWSER_TEST.md](docs/BROWSER_TEST.md)。

## 開發

原始碼開發需求：Python 3.11+；Release 使用鎖定的官方 Windows Python 3.14.7 runtime。

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[dev]"
.\.venv\Scripts\python -m pytest
.\.venv\Scripts\python -m wardlens --demo
```

在 Windows 建立免安裝版本（build 電腦需可連 python.org／PyPI，目標電腦不需連線安裝）：

```powershell
.\scripts\build_windows.ps1
```

輸出位於 `dist\release`。GitHub tag `v*` 會在 Windows runner 重建並建立 Release。詳見 [docs/RELEASE.md](docs/RELEASE.md)。

## 參考專案

- [max870121/Auto_Anes](https://github.com/max870121/Auto_Anes)
- [max870121/VGH_web](https://github.com/max870121/VGH_web)
- [max870121/Autogenerate-admission](https://github.com/max870121/Autogenerate-admission)
- [medinoter](https://medinoter.vercel.app/)（介面／workflow 概念參考）

本專案參考公開 endpoint 行為與查房欄位安排，程式碼自行實作。本版沒有複製上游程式碼；日後若要重用，須先核對各專案的授權文件與條件。
