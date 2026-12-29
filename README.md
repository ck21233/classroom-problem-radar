# 電腦教室即時問題雷達

元智大學 115-1 EEB611A「智慧物聯網高階實務」期末專題
組員：郭晉嘉（S1154830）、章哲綸（S1154875）

學生在教室電腦上**一鍵求助**，系統依電腦的 IP 自動辨識座位。老師在網頁看板上即時看到排隊順序與等待時間。系統另外會偵測三種狀況：

- 多人卡在同一個問題（**群體問題**）時發出警示。
- 學生等待太久時提醒老師。
- 上述兩種狀況都會透過 **LINE** 推播到老師手機，**LCD1602** 也會在教室現場顯示排隊狀態。

整套系統跑在一台 Raspberry Pi 5 上。

- 展示影片：〔YouTube 連結〕

![系統架構](docs/images/architecture.png)

## 目錄

- [功能](#功能)
- [系統架構](#系統架構)
- [硬體需求](#硬體需求)
- [軟體需求](#軟體需求)
- [安裝與設定](#安裝與設定)
- [操作方式](#操作方式)
- [成果展示](#成果展示)
- [檔案說明](#檔案說明)
- [API](#api)
- [常見問題](#常見問題)

## 功能

| 編號 | 功能 | 說明 |
| --- | --- | --- |
| F1 | 學生求助 | 選問題類別、可加備註，一鍵送出；可看到前面還有幾人，也可取消 |
| F2 | 座位自動辨識 | 以教室電腦的固定 IP 對照 `seats.csv`，學生不需登入 |
| F3 | 老師即時看板 | 用 Server-Sent Events（SSE）即時更新，可按「前往處理」「已解決」「退回」 |
| F4 | 群體問題偵測 | 5 分鐘內有 3 個不同座位問同一類問題，就發出紅色警示 |
| F5 | 等待過久提醒 | 等待超過 5 分鐘標紅；LINE 通知合併成一則，至少間隔 5 分鐘 |
| F6 | LINE 推播 | 用 LINE Messaging API（Push），預設只推群體問題與等待過久，節省每月 200 則額度 |
| F7 | 統計頁 | matplotlib 畫 5 種圖表，可切換今天、最近 7 天、全部 |
| F8 | LCD1602 現場顯示 | 顯示等待人數、下一位座位、處理中人數、群體警示座位 |

門檻（5 分鐘、3 個座位）和問題類別都可以在 `.env` 修改。

## 系統架構

```
 教室電腦（學生頁）──HTTP POST──┐
                                ▼
                    ┌───────────────────────┐        SSE        ┌──────────────┐
                    │  Raspberry Pi 5       │ ────────────────▶ │ 老師頁 /teacher│
                    │  Flask（app.py）       │ ────────────────▶ │ 統計頁 /stats  │
                    │  SQLite（radar.db）    │       PNG         └──────────────┘
                    │  偵測：群體、等待過久   │
                    │  hardware.py ─ I2C ─▶ LCD1602
                    └──────────┬────────────┘
                               │ HTTPS Push API
                               ▼
                       LINE 官方帳號 ─▶ 老師手機
```

- 學生電腦、Pi、老師使用的電腦都在學校內網。只有 Pi 會主動連到外部的 LINE API，所以老師手機不必連學校網路也收得到通知。
- 所有判斷都在 Pi 本地完成，屬於邊緣運算，不依賴雲端。
- `hardware.py` 在背景每 2 秒讀一次資料庫更新 LCD，所以 LCD 和老師頁顯示一致。

整合的課程技術：

| 類別 | 使用技術 |
| --- | --- |
| 感測與致動 | LCD1602（PCF8574 I2C 轉接板）、smbus2 |
| 邊緣運算 | Raspberry Pi 5、Python |
| 網路通訊 | HTTP、Server-Sent Events |
| 雲端運算 | LINE Messaging API |
| 資料管理 | SQLite（WAL 模式） |
| 人機互動與視覺化 | Flask 網頁、matplotlib 統計圖、LCD |

## 硬體需求

| 項目 | 規格／說明 |
| --- | --- |
| Raspberry Pi | Raspberry Pi 5（Raspberry Pi OS），接上教室網路 |
| LCD | LCD1602 + PCF8574 I2C 轉接板（位址常見 0x27 或 0x3F） |
| 杜邦線 | 母對母 4 條 |
| 教室電腦 | 有瀏覽器即可；**IP 需固定**（重開機不變），系統用 IP 辨識座位 |
| 老師手機 | 安裝 LINE，加入專題的 LINE 官方帳號為好友 |

### LCD 接線

| LCD 轉接板 | Raspberry Pi 5 |
| --- | --- |
| GND | Pin 6（GND） |
| VCC | Pin 2（5V） |
| SDA | Pin 3（GPIO 2） |
| SCL | Pin 5（GPIO 3） |

沒有 LCD 也能執行，把 `.env` 的 `HARDWARE_ON` 設成 `0` 即可。

## 軟體需求

- Python 3.11 以上（Raspberry Pi OS 內建）
- Flask：網頁伺服器
- matplotlib、fonts-noto-cjk：統計圖與中文字型
- smbus2：LCD（選配）
- LINE 官方帳號，並啟用 Messaging API，用來取得 Channel Access Token 與 userId

## 安裝與設定

### 1. 下載程式

```bash
cd ~
git clone 〔GitHub 倉庫網址〕 workspace_FINAL
cd workspace_FINAL
```

### 2. 安裝套件

```bash
sudo apt update
sudo apt install -y python3-flask python3-matplotlib fonts-noto-cjk python3-smbus2 i2c-tools
```

### 3. 開啟 I2C（有接 LCD 才需要）

```bash
sudo raspi-config        # Interface Options → I2C → Enable
i2cdetect -y 1           # 應該看到 27（或 3f），就是 LCD 的位址
```

### 4. 取得 LINE 的 token 與 userId

1. 在 [LINE Official Account Manager](https://manager.line.biz/) 建立官方帳號：「設定」→「Messaging API」→「啟用 Messaging API」。
2. 到 [LINE Developers Console](https://developers.line.biz/console/) 點進該 channel：
   - 「Messaging API」分頁最下方的 **Channel access token**，按 Issue 產生。
   - 「Basic settings」分頁的 **Your user ID**（U 開頭、33 碼），這是老師自己的 userId。
3. 用老師的手機加入官方帳號為好友，才收得到推播。

### 5. 建立設定檔 `.env`

```bash
cp .env.example .env
nano .env
```

至少要填：

```
LINE_CHANNEL_ACCESS_TOKEN=（步驟 4 的 token）
LINE_TO_USER_ID=（步驟 4 的 userId）
TEACHER_KEY=（自訂老師頁密碼）
HARDWARE_ON=1            # 沒接 LCD 就設 0
LCD_ADDR=0x27            # i2cdetect 看到的位址
```

其他可調整的設定（群體門檻、等待過久分鐘數、問題類別、LINE 推播事件）在 `.env.example` 裡都有說明。

> ⚠️ `.env` 含有 LINE token 與老師密碼，**不要上傳到 GitHub**。本倉庫的 `.gitignore` 已排除 `.env` 與 `radar.db`。

### 6. 建立座位表 `seats.csv`

一行一台電腦，寫 IP 和座位。改完存檔就生效，不用重啟：

```
ip,seat
192.168.1.60,01
192.168.1.17,2-1
192.168.1.18,2-2
```

要查某台電腦的 IP，可以在那台電腦打開學生頁：沒登記的電腦會顯示「未登記(IP)」。座位名稱請用英數字，LCD 不能顯示中文。

### 7. 執行

先手動執行測試：

```bash
python3 app.py
```

看到「問題雷達啟動」就成功了，用 `hostname -I` 查 Pi 的 IP。確認沒問題後按 `Ctrl + C` 停止，再設定開機自動啟動。

### 8. 開機自動啟動（systemd）

先把 `radar.service` 裡的使用者名稱和路徑改成你自己的，預設是 `rpi5-05` 與 `/home/rpi5-05/workspace_FINAL`：

```bash
nano radar.service
sudo cp radar.service /etc/systemd/system/radar.service
sudo systemctl daemon-reload
sudo systemctl enable --now radar
systemctl status radar          # 看到 active (running) 就成功
```

| 想做的事 | 指令 |
| --- | --- |
| 看即時記錄 | `journalctl -u radar -f` |
| 改了程式後重啟 | `sudo systemctl restart radar` |
| 停止 | `sudo systemctl stop radar` |
| 取消開機啟動 | `sudo systemctl disable radar` |

改用 systemd 後，就不要再手動執行 `python3 app.py`，否則會出現 8000 埠被佔用。

## 操作方式

| 角色 | 網址 | 做什麼 |
| --- | --- | --- |
| 學生 | `http://<Pi的IP>:8000/` | 頁面顯示自己的座位；選類別送出求助，可看到前面還有幾人，或按「取消求助」 |
| 老師 | `http://<Pi的IP>:8000/teacher?key=<TEACHER_KEY>` | 看所有未結案的求助；依序按「前往處理」「已解決」，或「退回」放回排隊；群體警示按「知道了」關閉 |
| 老師 | `http://<Pi的IP>:8000/stats` | 統計頁，選圖表與時間範圍 |
| 現場 | LCD1602 | 不用操作，自動顯示排隊狀態 |
| 老師 | LINE | 群體問題與等待過久時收到推播 |

統計圖表也可以直接用網址開啟：

| 圖表 | 網址 |
| --- | --- |
| 各類問題次數 | `/stats?chart=category` |
| 各類平均等待時間 | `/stats?chart=wait` |
| 各時段求助數 | `/stats?chart=timeline` |
| 處理時間分布 | `/stats?chart=handle` |
| 群體警示次數 | `/stats?chart=alerts` |

加上 `&range=today`、`&range=7d` 或 `&range=all` 可以切換時間範圍，預設是今天。

### 展示前清除測試資料

```bash
cd ~/workspace_FINAL
sudo systemctl stop radar
rm -f radar.db radar.db-wal radar.db-shm
sudo systemctl start radar
```

## 成果展示

以下畫面都是組員在電腦教室實際操作的結果，由組員扮演老師與學生。

| 學生頁 | 老師頁（群體警示） |
| --- | --- |
| ![學生頁](docs/images/student.png) | ![老師頁](docs/images/teacher.png) |

| 統計頁 | LINE 合併通知 |
| --- | --- |
| ![統計頁](docs/images/stats.png) | ![LINE](docs/images/line.png) |

| Raspberry Pi 5 + LCD1602 | LCD 四種畫面 |
| --- | --- |
| ![硬體](docs/images/hardware.png) | ![LCD](docs/images/lcd.png) |

LCD 的四種畫面分別是：無人求助、有人等待（顯示下一位座位）、老師處理中、群體警示（顯示相關座位）。

## 檔案說明

| 檔案 | 用途 |
| --- | --- |
| `app.py` | 主程式：網頁、API、座位辨識、群體偵測、等待過久偵測（每 15 秒）、SSE 推送 |
| `line_notify.py` | LINE 推播，在背景送出，失敗只記錄、不影響伺服器 |
| `stats.py` | 統計頁 `/stats` 與 5 種 matplotlib 圖表 |
| `hardware.py` | LCD1602 顯示，在背景每 2 秒讀取資料庫；LCD 無法使用時伺服器照常運作 |
| `templates/student.html` | 學生頁 |
| `templates/teacher.html` | 老師頁 |
| `templates/stats.html` | 統計頁 |
| `seats.csv` | IP 對座位表（範例） |
| `.env.example` | 設定範本，複製成 `.env` 後填值 |
| `radar.service` | systemd 開機自動啟動設定 |
| `requirements.txt` | Python 套件清單 |
| `radar.db` | 執行後自動產生的 SQLite 資料庫（不上傳） |

資料表：

- `requests`：每則求助的座位、類別、狀態（waiting、helping、resolved、cancelled）與各時間點。
- `alerts`：群體警示的類別、座位與時間。

## API

| 方法 | 路徑 | 誰用 | 說明 |
| --- | --- | --- | --- |
| GET | `/api/me` | 學生 | 自己目前的求助與前面還有幾人 |
| POST | `/api/requests` | 學生 | `{"category": "...", "note": "..."}`；同一台電腦重送只會更新，不重複排隊 |
| POST | `/api/requests/<id>/cancel` | 學生 | 只能取消自己那台送出的 |
| GET | `/api/requests` | 老師 | 未結案求助與群體警示 |
| POST | `/api/requests/<id>/status` | 老師 | `{"status": "helping" / "resolved" / "waiting"}` |
| POST | `/api/alerts/<id>/dismiss` | 老師 | 關閉群體警示 |
| GET | `/api/stream` | 老師 | SSE 即時事件：created、updated、overdue、alert、alert_dismissed |

老師用的 API 需要 `TEACHER_KEY`，可以放在網址的 `?key=`、Cookie 或 `X-Teacher-Key` 標頭。

## 常見問題

| 狀況 | 原因與處理 |
| --- | --- |
| 啟動時出現 `Address already in use` | 8000 埠被其他程式佔用。用 `sudo ss -ltnp \| grep :8000` 查 pid 再 `kill`，或在 `.env` 改 `PORT` |
| 學生頁顯示「未登記(IP)」 | 那台電腦的 IP 還沒寫進 `seats.csv` |
| 改了程式卻沒效果 | 確認實際在跑的是哪一份：`grep -c "stats" app.py`、`ps aux \| grep "[a]pp.py"`；改完要 `sudo systemctl restart radar` |
| `/stats` 出現 Not Found | 執行中的是沒有統計頁的舊版 `app.py`，同上處理 |
| LINE 沒有通知 | 預設只有群體問題與等待過久才推；看 `journalctl -u radar \| grep -i line`。HTTP 429 是本月額度用完，401 是 token 錯誤 |
| LCD 沒有字 | 調整轉接板背面的可變電阻（對比）；`i2cdetect -y 1` 確認位址，並與 `.env` 的 `LCD_ADDR` 一致 |
| 統計圖中文變方塊 | 沒裝中文字型：`sudo apt install -y fonts-noto-cjk`，再重啟服務 |

## 限制

- 只適用於教室電腦 IP 固定的環境；換教室要重建座位表。
- LINE 免費方案每月 200 則。
- LCD 每行只有 16 字，群體警示的座位清單過長時會被截斷。
- 目前以組員扮演老師與學生的方式實測，尚未在整堂課、全班 40 人同時使用的情況下測試。

## 參考資料

- [Flask Documentation](https://flask.palletsprojects.com/)
- [LINE Messaging API reference](https://developers.line.biz/en/reference/messaging-api/)
- [SQLite Write-Ahead Logging](https://www.sqlite.org/wal.html)
- [MDN：Using server-sent events](https://developer.mozilla.org/en-US/docs/Web/API/Server-sent_events/Using_server-sent_events)
- [Raspberry Pi Documentation：I2C](https://www.raspberrypi.com/documentation/computers/configuration.html)
- [smbus2](https://pypi.org/project/smbus2/)
- 林柏江，「智慧物聯網高階實務」課程講義，元智大學。
