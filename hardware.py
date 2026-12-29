"""LCD1602（I2C）顯示求助狀態，可選配一顆 LED。

接線（I2C 轉接板 PCF8574）
  LCD VCC → Pi 5V（Pin 2）     LCD GND → Pi GND（Pin 6）
  LCD SDA → GPIO 2（Pin 3）    LCD SCL → GPIO 3（Pin 5）

.env 設定
  HARDWARE_ON=1        1=啟用，0 或沒寫=不啟用（沒接硬體時伺服器照常運作）
  LCD_ADDR=0x27        i2cdetect -y 1 看到的位址，常見 0x27 或 0x3F
  LED_PIN=             選配：LED 接的 GPIO 編號（例如 17），空白=不用 LED

LCD 只能顯示英數字，所以問題類別會轉成英文縮寫。

畫面（每 2 秒更新一次）
  平常：  Wait:2  Help:1   /  Next:2-1   03:12
  沒人：  Wait:0  Help:0   /  All clear
  等太久：第二行開頭加 !，例如 !Next:01    06:40
  群體警示（老師頁還沒按「知道了」）：和平常畫面輪流顯示
          !! GROUP 3 seats /  Code error

LED（選配）：沒人求助=滅、有人等待=亮、等太久或群體警示=閃爍
"""

from __future__ import annotations

import atexit
import json
import logging
import re
import time

log = logging.getLogger("radar.hw")

# 中文類別 → LCD 上的英文（最多 16 字）。類別改了就在這裡補。
CATEGORY_EN = {
    "程式錯誤": "Code error",
    "環境或安裝": "Env / install",
    "登入或帳號": "Login / account",
    "看不懂題目": "Question unclear",
    "其他": "Other",
}


# ---------- LCD1602 驅動（PCF8574，4-bit 模式） ----------

class LCD1602:
    BACKLIGHT = 0x08
    ENABLE = 0x04
    RS = 0x01

    def __init__(self, addr: int = 0x27, bus: int = 1):
        from smbus2 import SMBus  # 放在這裡：沒裝 smbus2 時伺服器仍可啟動
        self.addr = addr
        self.bus = SMBus(bus)
        self.backlight = self.BACKLIGHT
        time.sleep(0.05)
        # 開機程序：切到 4-bit 模式
        for nibble in (0x30, 0x30, 0x30, 0x20):
            self._write4(nibble)
            time.sleep(0.005)
        self._cmd(0x28)  # 2 行、5x8 字型
        self._cmd(0x0C)  # 顯示開、游標關
        self._cmd(0x06)  # 寫完游標往右
        self.clear()

    def _write4(self, data: int) -> None:
        b = data | self.backlight
        self.bus.write_byte(self.addr, b | self.ENABLE)
        time.sleep(0.0005)
        self.bus.write_byte(self.addr, b & ~self.ENABLE)
        time.sleep(0.0001)

    def _send(self, value: int, mode: int) -> None:
        self._write4(mode | (value & 0xF0))
        self._write4(mode | ((value << 4) & 0xF0))

    def _cmd(self, c: int) -> None:
        self._send(c, 0)

    def clear(self) -> None:
        self._cmd(0x01)
        time.sleep(0.002)

    def show(self, line1: str, line2: str = "") -> None:
        for row, text in ((0x80, line1), (0xC0, line2)):
            self._cmd(row)
            for ch in to_lcd(text):
                self._send(ord(ch), self.RS)

    def set_backlight(self, on: bool) -> None:
        self.backlight = self.BACKLIGHT if on else 0
        self.bus.write_byte(self.addr, self.backlight)

    def close(self) -> None:
        self.bus.close()


def to_lcd(text: str) -> str:
    """LCD 只認 ASCII：非 ASCII 換成 ?，補空白到 16 字（把舊字蓋掉）。"""
    text = "".join(c if 32 <= ord(c) < 127 else "?" for c in text)
    return text[:16].ljust(16)


def seat_short(seat: str) -> str:
    """「未登記(192.168.1.17)」→「?.17」，已登記的座位原樣。"""
    m = re.match(r"未登記\((?:\d+\.){3}(\d+)\)", seat)
    return f"?.{m.group(1)}" if m else seat


def mmss(sec: float) -> str:
    sec = max(0, int(sec))
    return f"{min(sec // 60, 99):02d}:{sec % 60:02d}"


# ---------- 讀資料庫，決定要顯示什麼 ----------

def read_state(db, overdue_sec: float) -> dict:
    now = time.time()
    with db() as conn:
        waiting = conn.execute("SELECT COUNT(*) FROM requests WHERE status='waiting'").fetchone()[0]
        helping = conn.execute("SELECT COUNT(*) FROM requests WHERE status='helping'").fetchone()[0]
        first = conn.execute(
            "SELECT seat, created_at FROM requests WHERE status='waiting' ORDER BY created_at LIMIT 1"
        ).fetchone()
        alert = conn.execute(
            "SELECT category, seats FROM alerts WHERE dismissed=0 ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    wait_sec = now - first["created_at"] if first else 0
    return {
        "waiting": waiting,
        "helping": helping,
        "next_seat": seat_short(first["seat"]) if first else None,
        "wait_sec": wait_sec,
        "overdue": bool(first) and wait_sec >= overdue_sec,
        "alert": (alert["category"], len(json.loads(alert["seats"]))) if alert else None,
    }


def screens(st: dict) -> list[tuple[str, str]]:
    """回傳要輪流顯示的畫面（每個畫面兩行）。"""
    line1 = f"Wait:{st['waiting']:<3}Help:{st['helping']}"
    if st["next_seat"]:
        mark = "!" if st["overdue"] else ""
        head = f"{mark}Next:{st['next_seat']}"
        line2 = head[:10].ljust(11) + mmss(st["wait_sec"])
    elif st["helping"]:
        line2 = "Teacher on way"
    else:
        line2 = "All clear"
    out = [(line1, line2)]
    if st["alert"]:
        cat, n = st["alert"]
        out.insert(0, (f"!! GROUP {n} seats", CATEGORY_EN.get(cat, cat)))
    return out


# ---------- 背景執行緒 ----------

def loop(db, env: dict, overdue_sec: float, interval: float = 2.0) -> None:
    if env.get("HARDWARE_ON", "0") != "1":
        log.info("硬體顯示未啟用（.env 的 HARDWARE_ON 不是 1）")
        return

    lcd = None
    try:
        lcd = LCD1602(int(env.get("LCD_ADDR", "0x27"), 16))
        lcd.show("Classroom Radar", "Starting...")
        log.info("LCD1602 已連線，位址 %s", env.get("LCD_ADDR", "0x27"))
    except Exception as e:  # 沒接好、位址錯、沒開 I2C、沒裝 smbus2
        log.warning("LCD 無法使用，略過：%s", e)
        lcd = None

    led = None
    if env.get("LED_PIN", "").strip():
        try:
            from gpiozero import LED
            led = LED(int(env["LED_PIN"]))
            log.info("LED 已啟用，GPIO %s", env["LED_PIN"])
        except Exception as e:
            log.warning("LED 無法使用，略過：%s", e)

    if not lcd and not led:
        return

    def shutdown():
        try:
            if lcd:
                lcd.show("Radar stopped", "")
                lcd.close()
            if led:
                led.off()
        except Exception:
            pass
    atexit.register(shutdown)

    last_shown = None
    led_mode = None
    tick = 0
    while True:
        try:
            st = read_state(db, overdue_sec)
            pages = screens(st)
            page = pages[tick % len(pages)]
            if lcd and page != last_shown:
                lcd.show(*page)
                last_shown = page
            if led:
                mode = "blink" if (st["alert"] or st["overdue"]) else ("on" if st["waiting"] else "off")
                if mode != led_mode:
                    led.blink(0.3, 0.3) if mode == "blink" else (led.on() if mode == "on" else led.off())
                    led_mode = mode
        except Exception as e:
            log.warning("硬體更新失敗：%s", e)
            last_shown = None  # 下次重畫
        tick += 1
        time.sleep(interval)
