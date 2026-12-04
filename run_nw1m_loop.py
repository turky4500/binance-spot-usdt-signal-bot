"""NW (Nadaraya-Watson Envelope) على TSLABUSDT فريم 1 دقيقة، حلقة كل دقيقة بلا موعد نهاية.

ملف جديد بالتوازي مع البوتات الحالية: ما يعدّل أي ملف موجود. يعيد استخدام
build_nw_bot() كما هو (نفس الشروط والرسائل والحكم الشرعي)، ويبدّل فقط:
الفريم = 1m، الكون = TSLABUSDT فقط، سطر الفريم في الرسالة، وملف حالة منفصل.
الحلقة تشتغل NW1M_RUN_MINUTES دقيقة ثم تنتهي، والـ workflow يعيد تشغيل نفسه
(حد GitHub للمهمة الواحدة 6 ساعات). الحالة تنتقل بين التشغيلات عبر actions/cache،
بدون أي commit على المستودع.
NW1M_SEED_ENTRY = "سعر_الدخول,زمن_شمعة_التأكيد_ms,زمن_شمعة_الإشارة_ms": يزرع مركزًا
مفتوحًا فقط إذا الحالة ما فيها مركز (لتصل إشارة الخروج لصفقة بدأت قبل التشغيل).
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

os.environ.setdefault("NW_STATE_FILE", "data/state_nw1h_tslab.json")
os.environ.setdefault("NW_TRADE_LOG", "data/trades_log_nw1h_tslab.csv")

from nw_bot import build_nw_bot
from src.nw_halal_gate import Decision
from src.nw_state import NWStateStore, symbol_state
from src.telegram_client import install_redaction

RIYADH = ZoneInfo("Asia/Riyadh")
SYMBOL = os.getenv("NW1M_SYMBOL", "TSLABUSDT")
INTERVAL = os.getenv("NW1M_INTERVAL", "1m")
BAR_MS = {"1m": 60_000, "1h": 3_600_000}[INTERVAL]
RUN_MINUTES = float(os.getenv("NW1M_RUN_MINUTES", "300"))
FRAME_1H = "🕐 فريم الساعة (1H) · Nadaraya"
FRAME_1M = "🕐 فريم دقيقة (1M) · Nadaraya"
LOG = logging.getLogger("nw1m")


def build():
    bot = build_nw_bot()
    bot.interval = INTERVAL
    bot.state_path = os.environ["NW_STATE_FILE"]
    bot.store = NWStateStore(bot.state_path)
    bot.trade_log = os.environ["NW_TRADE_LOG"]
    def daily(now_ms):
        # تقرير يومي عبر تيليجرام 12:00 AM الرياض، بدالة المستودع نفسها ومفتاح حالة مستقل
        from src.nw_daily_report import send_daily_report_if_due
        send_daily_report_if_due(bot, now_ms, frame_label=f"NW {INTERVAL.upper()} · {SYMBOL}",
                                 state_key="daily_report_nw1m", interval_ms=BAR_MS)

    bot.send_daily_report_if_due = daily

    # استثناء صريح بأمر المستخدم (2026-12-04 12:29): TSLABUSDT وحده يتجاوز بوابة
    # الأكاديمية في مراقب 1M هذا فقط. أي رمز آخر يمرّ على البوابة الأصلية كما هي.
    gate = bot._entry_check

    def entry_check(symbol):
        if symbol == "TSLABUSDT":
            return Decision(True, "halal")
        return gate(symbol)

    for name in ("begin_cycle",):
        if hasattr(gate, name):
            setattr(entry_check, name, getattr(gate, name))
    bot._entry_check = entry_check
    original = bot._send_once

    def send_once(state, key, text):
        if INTERVAL == "1m":
            text = text.replace(FRAME_1H, FRAME_1M, 1)
        return original(state, key, text)

    bot._send_once = send_once
    return bot


def seed_position(bot) -> None:
    raw = os.getenv("NW1M_SEED_ENTRY", "").strip()
    if not raw:
        return
    try:
        price, confirm_ms, signal_ms = raw.split(",")
        state = bot.store.load()
        item = symbol_state(state, SYMBOL)
        if item.get("position") is not None:
            return
        item["position"] = {"entry_price": float(price), "entry_time": int(confirm_ms),
                            "signal_bar_time": int(signal_ms), "signal_price": float(price),
                            "entry_count": 1}
        item["entry_count"] = 1
        item["last_buy_bar"] = int(signal_ms)
        item["last_entry_price"] = float(price)
        state["buy_history"].setdefault(SYMBOL, []).append(int(signal_ms))
        bot.store.save(state)
        LOG.info("تم زرع مركز مفتوح من الحالة الخارجية: دخول %s", price)
    except Exception as e:
        LOG.error("فشل زرع المركز: %s", e)


def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
    install_redaction()
    bot = build()
    seed_position(bot)
    deadline = time.time() + RUN_MINUTES * 60
    n = 0
    while time.time() < deadline:
        n += 1
        try:
            bot.run_once(universe=[SYMBOL])
        except Exception as e:  # نكمل الحلقة حتى لو فشلت دورة
            LOG.error("فشلت الدورة %d: %s", n, e)
        # الدورة التالية بعد إغلاق الشمعة بـ 3 ثواني تقريبًا
        if INTERVAL == "1h":
            # 1H: الدورة التالية بعد إغلاق شمعة الساعة التالية بـ 5 ثواني
            # لا ننام بعد موعد الإنهاء حتى لا يتجاوز التشغيل حد الـ job وتنقطع السلسلة
            time.sleep(max(5, min(3600 - (time.time() % 3600) + 5, deadline - time.time())))
        else:
            time.sleep(max(5, 63 - (time.time() % 60)))
    LOG.info("انتهت هذه الجولة (%s) بعد %d دورة؛ التشغيل التالي يبدأ تلقائيًا.",
             datetime.now(RIYADH).strftime("%H:%M"), n)


if __name__ == "__main__":
    main()
