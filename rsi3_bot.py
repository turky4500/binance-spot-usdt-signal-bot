"""النظام التاسع — RSI3: اصطياد الهبوط الحاد داخل الاتجاه الصاعد (فريم 4H).

إشارات فقط — لا أوامر شراء/بيع أبدًا. نظام مستقل تمامًا: حالة ودفتر وكاش شرعي
ووركفلو خاصة، لا يلمس ملفات الأنظمة الأخرى.

القواعد (اعتمدها المستخدم 2026-12-03 بعد اختبار رجعي سنتين على 26 زوجًا مباحًا):
- الدخول: إغلاق شمعة 4H وRSI(3) أقل من 10 + الإغلاق فوق EMA200 (4H)
  + بوابة السوق: إغلاق BTC اليومي فوق EMA20 اليومي.
- الوقف: الدخول − 3 × ATR(14) — يُراقب لحظيًا بالسعر الحالي كل دورة.
- الخروج: RSI(3) يرجع فوق 50 (إغلاق شمعة)، أو مهلة 30 شمعة (5 أيام).
- الكون: الأزواج المباحة فقط (حكم 0) بعد دمج المصدرين الشرعيين.

نتيجة الاختبار الرجعي (ديسمبر 2024 → ديسمبر 2026، عمولة 0.1% لكل جهة):
304 صفقات، نجاح 72%، متوسط الرابحة +1.86% والخاسرة −2.20%، صافي +216%
(2025: +115%، 2026: +102%). الاختبار تقريبي: بلا انزلاق سعري، والماضي لا يضمن المستقبل.
"""
from __future__ import annotations

import csv
import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from src.binance_client import BinanceClient
from src.config import AppConfig
from src.halal import (
    load_primary_verdicts,
    merge_with_primary,
    refresh_if_stale,
    verdict_label,
)
from src.state import StateStore
from src.telegram_client import TelegramClient, install_redaction, is_muted
from src.utils import format_price, humanize_duration_ar, ms_to_local_text

log = logging.getLogger("rsi3")

STRATEGY_LABEL = "النظام التاسع — RSI3"
STRATEGY_ID = "rsi3"

_AR_MONTHS = (
    "يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
    "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر",
)

# عملات مستقرة/عملات ورقية مربوطة — ليست أهداف مضاربة وتُولّد إشارات ضجيج
_PEGGED_BASES = {
    "USDC", "FDUSD", "TUSD", "USDP", "DAI", "BUSD", "USDD", "PYUSD",
    "EUR", "GBP", "TRY", "BRL", "AUD", "AEUR", "EURI", "XUSD",
}

EXIT_REASONS_AR = {
    "rsi_exit": "ارتداد RSI(3) فوق 50",
    "stop_loss": "لمس وقف الخسارة",
    "timeout": "انتهاء مهلة 30 شمعة (5 أيام)",
}

JOURNAL_FIELDS = [
    "trade_id", "symbol", "strategy",
    "entry_time_ms", "entry_time_local",
    "entry_bar_open_time_ms", "entry_bar_open_time_local",
    "entry_price", "stop_price", "stop_pct",
    "atr_at_entry", "rsi_at_entry",
    "gate_btc_close", "gate_btc_ema",
    "halal_verdict", "max_price", "max_gain_pct",
    "outcome", "exit_reason", "exit_time_ms", "exit_time_local",
    "exit_price", "duration_minutes", "duration_text",
    "gross_return_pct", "net_return_pct",
]


def _base(symbol: str) -> str:
    sym = symbol.strip().upper()
    return sym[:-4] if sym.endswith("USDT") and sym != "USDT" else sym


def pct_label(value: float) -> str:
    return f"{value:+.1f}%".replace(".0%", "%")


def stamp_ms(ms: int, timezone_name: str) -> str:
    moment = datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone(ZoneInfo(timezone_name))
    hour12 = moment.hour % 12 or 12
    day_part = "صباحًا" if moment.hour < 12 else "مساءً"
    return f"{moment.day} {_AR_MONTHS[moment.month - 1]} — {hour12}:{moment.minute:02d} {day_part}"


@dataclass(slots=True)
class Rsi3Settings:
    state_file: str = os.getenv("RSI3_STATE_FILE", "data/state_rsi3.json")
    journal_file: str = os.getenv("RSI3_JOURNAL_FILE", "data/trades_log_rsi3.csv")
    halal_dir: str = os.getenv("RSI3_HALAL_DIR", "data/rsi3")
    interval: str = os.getenv("RSI3_INTERVAL", "4h")
    kline_limit: int = int(os.getenv("RSI3_KLINE_LIMIT", "300"))
    rsi_len: int = int(os.getenv("RSI3_RSI_LEN", "3"))
    entry_below: float = float(os.getenv("RSI3_ENTRY_BELOW", "10"))
    exit_above: float = float(os.getenv("RSI3_EXIT_ABOVE", "50"))
    ema_len: int = int(os.getenv("RSI3_EMA_LEN", "200"))
    atr_len: int = int(os.getenv("RSI3_ATR_LEN", "14"))
    stop_atr_mult: float = float(os.getenv("RSI3_STOP_ATR_MULT", "3"))
    max_bars: int = int(os.getenv("RSI3_MAX_BARS", "30"))
    gate_enabled: bool = os.getenv("RSI3_GATE_ENABLED", "1") == "1"
    gate_symbol: str = os.getenv("RSI3_GATE_SYMBOL", "BTCUSDT")
    gate_interval: str = os.getenv("RSI3_GATE_INTERVAL", "1d")
    gate_ema_len: int = int(os.getenv("RSI3_GATE_EMA_LEN", "20"))
    halal_only: bool = os.getenv("RSI3_HALAL_ONLY", "1") == "1"
    exclude_pegged: bool = os.getenv("EXCLUDE_PEGGED_STABLES", "1") == "1"
    commission_side_pct: float = float(os.getenv("RSI3_COMMISSION_SIDE_PCT", "0.1"))
    fail_skip_pct: float = float(os.getenv("RSI3_FAIL_SKIP_PCT", "5"))


# ─────────────────────────────────────────── المؤشرات (مطابقة للاختبار الرجعي)

def _ema(series, n: int):
    return series.ewm(span=n, adjust=False).mean()


def _rsi(close, n: int):
    delta = close.diff()
    up = delta.clip(lower=0)
    down = -delta.clip(upper=0)
    avg_gain = up.ewm(alpha=1 / n, adjust=False).mean()
    avg_loss = down.ewm(alpha=1 / n, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, float("nan"))
    rsi = 100 - 100 / (1 + rs)
    return rsi.fillna(100.0)


def _atr(df, n: int):
    prev_close = df["close"].shift(1)
    tr = (df["high"] - df["low"]).to_frame("hl")
    tr["hc"] = (df["high"] - prev_close).abs()
    tr["lc"] = (df["low"] - prev_close).abs()
    return tr.max(axis=1).rolling(n, min_periods=1).mean()


# ─────────────────────────────────────────── الدفتر (CSV)

def append_journal(path: str, record: dict) -> None:
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not file_path.exists()
    with file_path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=JOURNAL_FIELDS)
        if write_header:
            writer.writeheader()
        writer.writerow({k: record.get(k, "") for k in JOURNAL_FIELDS})


def update_journal_exit(path: str, trade_id: str, updates: dict) -> None:
    file_path = Path(path)
    if not file_path.exists():
        return
    with file_path.open("r", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    changed = False
    for row in rows:
        if row.get("trade_id") == trade_id:
            row.update({k: v for k, v in updates.items() if k in JOURNAL_FIELDS})
            changed = True
            break
    if not changed:
        return
    with file_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=JOURNAL_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


# ─────────────────────────────────────────── البوت

class Rsi3SignalBot:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.settings = Rsi3Settings()
        self.client = BinanceClient(
            timeout=config.request_timeout,
            max_workers=config.max_workers,
            base_url=config.binance_base_url,
        )
        self.telegram = TelegramClient(config.telegram_bot_token, config.telegram_chat_id, timeout=config.request_timeout)
        self.store = StateStore(self.settings.state_file)
        self.state = self.store.load()
        self.state.setdefault("open_trades", {})
        self.state.setdefault("last_entry_bar_time", {})
        self.state.setdefault("event_log", [])
        self.verdicts: dict[str, int] = {}
        self.ticks: dict[str, str] = {}

    # ── أدوات عامة ──────────────────────────────
    def _fmt(self, symbol: str, value: float) -> str:
        return format_price(value, self.ticks.get(symbol))

    def refresh_halal(self) -> None:
        cached = refresh_if_stale(self.settings.halal_dir, self.config.halal_refresh_hours)
        primary = load_primary_verdicts("halal_academy.json")
        self.verdicts = merge_with_primary(cached, primary) if primary else cached

    def halal_label(self, symbol: str) -> str:
        return verdict_label(self.verdicts, symbol)

    def pick_universe(self) -> list[str]:
        symbols = self.client.get_spot_usdt_symbols(self.config.quote_asset)
        self.ticks = self.client.get_price_ticks(self.config.quote_asset)
        picked = []
        for sym in symbols:
            base = _base(sym)
            if self.settings.exclude_pegged and base in _PEGGED_BASES:
                continue
            if self.settings.halal_only and self.verdicts.get(base) != 0:
                continue  # مباح (0) فقط؛ غير المباح/المشبوه/بلا حكم يُستبعد
            picked.append(sym)
        return picked

    def gate_state(self) -> tuple[bool, float, float]:
        """بوابة السوق: إغلاق BTC اليومي فوق EMA20 اليومي (آخر شمعة مغلقة)."""
        if not self.settings.gate_enabled:
            return True, 0.0, 0.0
        df = self.client.get_klines(self.settings.gate_symbol, self.settings.gate_interval, self.settings.gate_ema_len * 3)
        server_time = self.client.get_server_time()
        closed = df[df["close_time"] <= server_time]
        if closed.empty:
            return False, 0.0, 0.0
        ema = _ema(closed["close"], self.settings.gate_ema_len)
        last_close = float(closed["close"].iloc[-1])
        last_ema = float(ema.iloc[-1])
        return last_close > last_ema, last_close, last_ema

    # ── الرسائل ──────────────────────────────
    def _send(self, text: str) -> None:
        if is_muted():
            log.info("muted, message skipped: %s", text.splitlines()[0] if text else "")
            return
        self.telegram.send_message(text)

    def _entry_text(self, trade: dict) -> str:
        entry = float(trade["entry_price"])
        stop = float(trade["stop_price"])
        stop_pct = (stop / entry - 1.0) * 100.0
        symbol = trade["symbol"]
        return (
            f"📥 إشارة دخول — {symbol}\n"
            f"{STRATEGY_LABEL} • فريم 4H\n"
            "\n"
            f"💵 سعر الدخول: {self._fmt(symbol, entry)}\n"
            f"🎯 الخروج: ارتداد RSI(3) فوق {self.settings.exit_above:g} أو بعد {self.settings.max_bars} شمعة\n"
            f"🛑 الوقف: {self._fmt(symbol, stop)}   ({pct_label(stop_pct)})\n"
            "\n"
            f"⏱ {stamp_ms(int(trade['entry_time']), self.config.timezone_name)}\n"
            f"⚖️ الحكم الشرعي: {trade.get('halal_verdict', '')}"
        )

    def _exit_text(self, trade: dict, exit_price: float, reason: str, exit_time_ms: int) -> str:
        entry = float(trade["entry_price"])
        gross = (exit_price / entry - 1.0) * 100.0
        net = gross - 2.0 * self.settings.commission_side_pct
        symbol = trade["symbol"]
        if reason == "stop_loss":
            head = "🛑 وقف خسارة"
        elif net > 0:
            head = "✅ رابحة"
        else:
            head = "🛑 خاسرة"
        duration = humanize_duration_ar(int(trade["entry_time"]), exit_time_ms)
        return (
            f"{head} — {symbol}\n"
            f"{STRATEGY_LABEL}\n"
            "\n"
            f"الدخول: {self._fmt(symbol, entry)} ← الخروج: {self._fmt(symbol, exit_price)}\n"
            f"النتيجة: {pct_label(net)} بعد العمولة\n"
            f"سبب الخروج: {EXIT_REASONS_AR.get(reason, reason)}\n"
            f"المدة: {duration}\n"
            "\n"
            f"⏱ {stamp_ms(exit_time_ms, self.config.timezone_name)}\n"
            f"⚖️ الحكم الشرعي: {trade.get('halal_verdict', '')}"
        )

    # ── الدفتر والحالة ──────────────────────────────
    def _journal_entry(self, trade: dict, gate: tuple[bool, float, float]) -> None:
        entry = float(trade["entry_price"])
        stop = float(trade["stop_price"])
        append_journal(self.settings.journal_file, {
            "trade_id": trade["trade_id"],
            "symbol": trade["symbol"],
            "strategy": STRATEGY_LABEL,
            "entry_time_ms": trade["entry_time"],
            "entry_time_local": ms_to_local_text(trade["entry_time"], self.config.timezone_name),
            "entry_bar_open_time_ms": trade["entry_bar_open_time"],
            "entry_bar_open_time_local": ms_to_local_text(trade["entry_bar_open_time"], self.config.timezone_name),
            "entry_price": entry,
            "stop_price": stop,
            "stop_pct": round((stop / entry - 1.0) * 100.0, 4),
            "atr_at_entry": trade.get("atr_at_entry", ""),
            "rsi_at_entry": trade.get("rsi_at_entry", ""),
            "gate_btc_close": gate[1],
            "gate_btc_ema": gate[2],
            "halal_verdict": trade.get("halal_verdict", ""),
            "max_price": trade.get("max_price", entry),
            "max_gain_pct": 0.0,
        })

    def _close_trade(self, symbol: str, exit_price: float, reason: str, exit_time_ms: int) -> None:
        trade = self.state["open_trades"].pop(symbol, None)
        if trade is None:
            return
        entry = float(trade["entry_price"])
        gross = (exit_price / entry - 1.0) * 100.0
        net = gross - 2.0 * self.settings.commission_side_pct
        max_price = float(trade.get("max_price", entry))
        duration_minutes = max(int((exit_time_ms - int(trade["entry_time"])) // 60000), 0)
        update_journal_exit(self.settings.journal_file, trade["trade_id"], {
            "outcome": "win" if net > 0 else "loss",
            "exit_reason": reason,
            "exit_time_ms": exit_time_ms,
            "exit_time_local": ms_to_local_text(exit_time_ms, self.config.timezone_name),
            "exit_price": exit_price,
            "duration_minutes": duration_minutes,
            "duration_text": humanize_duration_ar(int(trade["entry_time"]), exit_time_ms),
            "gross_return_pct": round(gross, 6),
            "net_return_pct": round(net, 6),
            "max_price": max_price,
            "max_gain_pct": round((max_price / entry - 1.0) * 100.0, 6),
        })
        self.state["event_log"].append({
            "type": f"exit_{reason}", "symbol": symbol, "time_ms": exit_time_ms,
            "net_pct": round(net, 4),
        })
        self.state["event_log"] = self.state["event_log"][-500:]
        self._send(self._exit_text(trade, exit_price, reason, exit_time_ms))

    # ── رسائل بوابة السوق ──────────────────────────────
    def _handle_gate_flip(self, gate_open: bool, gate_close: float, gate_ema: float, now_ms: int) -> None:
        """رسالة عند كل انقلاب لبوابة BTC (فتح/إغلاق)؛ أول رصد يُخزَّن بصمت."""
        prev = self.state.get("gate_open")
        self.state["gate_open"] = gate_open
        if prev is None or bool(prev) == gate_open:
            return
        close_txt = format_price(gate_close, self.ticks.get("BTCUSDT"))
        ema_txt = format_price(gate_ema, self.ticks.get("BTCUSDT"))
        if gate_open:
            text = (
                "🟢 بوابة السوق مفتوحة — النظام التاسع\n"
                "\n"
                f"إغلاق BTC اليومي رجع فوق EMA20 اليومي ({close_txt} ← {ema_txt}).\n"
                "الإشارات الآن منتظرة: أول RSI(3) تحت 10 على زوج مباح فوق EMA200 = دخول.\n"
                "\n"
                f"⏱ {stamp_ms(now_ms, self.config.timezone_name)}"
            )
        else:
            text = (
                "🔴 بوابة السوق أُغلقت — النظام التاسع\n"
                "\n"
                f"إغلاق BTC اليومي نزل تحت EMA20 اليومي ({close_txt} ← {ema_txt}).\n"
                "لا دخول جديد حتى تفتح البوابة من جديد.\n"
                "الصفقات المفتوحة تُدار طبيعيًا (وقف / خروج RSI / مهلة).\n"
                "\n"
                f"⏱ {stamp_ms(now_ms, self.config.timezone_name)}"
            )
        self.state["event_log"].append({"type": "gate_open" if gate_open else "gate_closed", "time_ms": now_ms})
        self.state["event_log"] = self.state["event_log"][-500:]
        self._send(text)

    # ── التقرير اليومي ──────────────────────────────
    def _read_journal(self) -> list[dict]:
        path = Path(self.settings.journal_file)
        if not path.exists():
            return []
        try:
            with path.open("r", newline="", encoding="utf-8") as f:
                return list(csv.DictReader(f))
        except (OSError, csv.Error):
            return []

    def send_daily_report_if_due(self, now_ms: int, gate_open: bool) -> None:
        """تقرير يوم الأمس، يُرسل في أول ساعة بعد منتصف الليل بتوقيت الرياض (مرة واحدة)."""
        tz = ZoneInfo(self.config.timezone_name)
        now_local = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).astimezone(tz)
        if now_local.hour != 0:
            return
        report_day = (now_local - timedelta(days=1)).date()
        key = report_day.isoformat()
        if self.state["daily_report"].get("last_reported_for_date") == key:
            return
        day_start = datetime(report_day.year, report_day.month, report_day.day, tzinfo=tz)
        start_ms = int(day_start.timestamp() * 1000)
        end_ms = start_ms + 86_400_000

        def _ms(row: dict, field: str) -> int:
            try:
                return int(float(row.get(field) or 0))
            except (TypeError, ValueError):
                return 0

        rows = self._read_journal()
        entries = [r for r in rows if start_ms <= _ms(r, "entry_time_ms") < end_ms]
        exits = [r for r in rows if start_ms <= _ms(r, "exit_time_ms") < end_ms and r.get("outcome")]

        def _net(r: dict) -> float:
            try:
                return float(r.get("net_return_pct") or 0.0)
            except (TypeError, ValueError):
                return 0.0

        wins = [r for r in exits if _net(r) > 0]
        losses = [r for r in exits if _net(r) <= 0]
        total_net = sum(_net(r) for r in exits)
        win_rate = (100.0 * len(wins) / len(exits)) if exits else 0.0
        open_count = len(self.state["open_trades"])
        gate_txt = "🟢 مفتوحة" if gate_open else "🔴 مغلقة"
        day_name = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"][day_start.weekday()]
        text = (
            f"📊 التقرير اليومي — {STRATEGY_LABEL}\n"
            f"{day_name} {key}\n"
            "\n"
            f"📥 إشارات الدخول: {len(entries)}\n"
            f"✅ رابحة: {len(wins)}   🛑 خاسرة: {len(losses)}   (نسبة النجاح {win_rate:.0f}%)\n"
            f"💰 مجموع الصافي بعد العمولة: {pct_label(total_net)}\n"
            f"📂 صفقات مفتوحة الآن: {open_count}\n"
            f"🚪 بوابة السوق: {gate_txt}"
        )
        self._send(text)
        self.state["daily_report"]["last_reported_for_date"] = key

    # ── الدورة الرئيسية ──────────────────────────────
    def run_cycle(self) -> None:
        settings = self.settings
        server_time = self.client.get_server_time()

        self.refresh_halal()
        symbols = self.pick_universe()
        log.info("universe: %d halal symbols", len(symbols))
        if not symbols:
            log.warning("empty universe; skipping cycle")
            return

        gate_open, gate_close, gate_ema = self.gate_state()
        log.info("gate: %s (btc close %.2f vs ema %.2f)", "open" if gate_open else "CLOSED", gate_close, gate_ema)
        self._handle_gate_flip(gate_open, gate_close, gate_ema, server_time)

        klines_map = self.client.get_klines_for_symbols(symbols, settings.interval, settings.kline_limit)
        failed = getattr(self.client, "last_failed_symbols", [])
        if symbols and len(failed) / len(symbols) * 100.0 > settings.fail_skip_pct:
            log.warning("too many kline failures (%d/%d); skipping cycle", len(failed), len(symbols))
            return

        prices: dict[str, float] = {}
        open_trades = self.state["open_trades"]
        if open_trades:
            try:
                prices = self.client.get_all_prices()
            except Exception as exc:  # noqa: BLE001 — دورة بلا أسعار لحظية: نكتفي بفحص الشموع
                log.warning("price fetch failed: %s", exc)

        # 1) مراقبة الوقف لحظيًا بالسعر الحالي
        for symbol in list(open_trades):
            price = prices.get(symbol)
            if price is None:
                continue
            trade = open_trades[symbol]
            if price > float(trade.get("max_price", trade["entry_price"])):
                trade["max_price"] = price
            if price <= float(trade["stop_price"]):
                self._close_trade(symbol, float(trade["stop_price"]), "stop_loss", server_time)

        # 2) فحص الشموع المغلقة: خروج RSI/المهلة + إشارات دخول جديدة
        for symbol, df in klines_map.items():
            if df is None or df.empty:
                continue
            closed = df[df["close_time"] <= server_time]
            if len(closed) < settings.ema_len + 10:
                continue
            close = closed["close"]
            rsi = _rsi(close, settings.rsi_len)
            ema = _ema(close, settings.ema_len)
            atr = _atr(closed, settings.atr_len)
            last = closed.iloc[-1]
            bar_open_time = int(last["open_time"])
            last_close = float(last["close"])
            last_rsi = float(rsi.iloc[-1])
            last_ema = float(ema.iloc[-1])
            last_atr = float(atr.iloc[-1])

            trade = open_trades.get(symbol)
            if trade is not None:
                # عدّ الشموع الجديدة منذ الدخول
                if bar_open_time != int(trade.get("last_seen_bar", trade["entry_bar_open_time"])):
                    trade["bars_held"] = int(trade.get("bars_held", 0)) + 1
                    trade["last_seen_bar"] = bar_open_time
                    if last_close > float(trade.get("max_price", trade["entry_price"])):
                        trade["max_price"] = last_close
                    if last_rsi > settings.exit_above:
                        self._close_trade(symbol, last_close, "rsi_exit", int(last["close_time"]))
                    elif int(trade["bars_held"]) >= settings.max_bars:
                        self._close_trade(symbol, last_close, "timeout", int(last["close_time"]))
                continue

            # لا دخول جديد إلا ببوابة مفتوحة
            if not gate_open:
                continue
            # نفس شمعة الإشارة لا تُعالج مرتين
            if self.state["last_entry_bar_time"].get(symbol) == bar_open_time:
                continue
            if last_rsi < settings.entry_below and last_close > last_ema:
                entry = last_close
                stop = entry - settings.stop_atr_mult * last_atr
                if stop <= 0:
                    continue
                trade_id = uuid.uuid4().hex[:12]
                new_trade = {
                    "trade_id": trade_id,
                    "symbol": symbol,
                    "entry_time": int(last["close_time"]),
                    "entry_bar_open_time": bar_open_time,
                    "last_seen_bar": bar_open_time,
                    "entry_price": entry,
                    "stop_price": stop,
                    "atr_at_entry": round(last_atr, 10),
                    "rsi_at_entry": round(last_rsi, 4),
                    "halal_verdict": self.halal_label(symbol),
                    "max_price": entry,
                    "bars_held": 0,
                }
                open_trades[symbol] = new_trade
                self.state["last_entry_bar_time"][symbol] = bar_open_time
                self._journal_entry(new_trade, (gate_open, gate_close, gate_ema))
                self.state["event_log"].append({
                    "type": "entry", "symbol": symbol, "time_ms": int(last["close_time"]),
                    "price": entry, "rsi": round(last_rsi, 2),
                })
                self.state["event_log"] = self.state["event_log"][-500:]
                self._send(self._entry_text(new_trade))

        self.send_daily_report_if_due(server_time, gate_open)

        self.store.save(self.state)

    def run_once(self) -> None:
        self.run_cycle()


def build_rsi3_bot() -> Rsi3SignalBot:
    install_redaction()
    return Rsi3SignalBot(AppConfig.from_env())


def main() -> None:
    logging.basicConfig(
        level=getattr(logging, AppConfig.from_env().log_level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    build_rsi3_bot().run_once()


if __name__ == "__main__":
    main()
