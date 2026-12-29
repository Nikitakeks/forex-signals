# -*- coding: utf-8 -*-
"""Сигнальный бот для GitHub Actions: один запуск = одна проверка.
Стратегия: Bollinger(20) + RSI(14), M15, экспирация 45 мин.
Напоминание в 17:50 МСК (с запасом на задержки планировщика),
окно сигналов: 18:00-22:00 МСК, минимум 10 сигналов в день.
Состояние хранится в state.json и коммитится в репозиторий."""
import json
import os
import requests
from datetime import datetime, timedelta, timezone

TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT_ID = int(os.environ.get("TG_CHAT_ID", "0") or 0)
TEST_MODE = os.environ.get("TEST_MODE", "false").lower() == "true"
NOTIFY_LOSSES = True   # уведомления о минусах включены

PAIRS = {"EURUSD": "EURUSD=X", "GBPUSD": "GBPUSD=X", "USDJPY": "USDJPY=X"}
INTERVAL = "15m"
EXPIRE_MIN = 45
BB_N = 20
AIM = 10                      # дневная цель сигналов
GUARD_LAST = 3                # добор на последних N свечах окна
SESSION_UTC = (15, 19)        # 18:00-22:00 МСК
SUMMARY_HOUR_UTC = 19         # сводка после 22:00 МСК
REMINDER_UTC = (14, 50)       # напоминание с 17:50 МСК
REMINDER_WINDOW_MIN = 25      # ...и до 18:15 МСК на случай задержки планировщика
MAX_LAG_SEC = 600             # сигнал не шлём, если свеча закрыта давнее 10 минут
STATE_FILE = "state.json"
LEVELS = [(60, 40, 1.5), (57, 43, 1.45), (55, 45, 1.4), (52, 48, 1.35),
          (50, 50, 1.3), (50, 50, 1.2), (50, 50, 1.1)]


def fetch_chart(ticker):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
    params = {"interval": INTERVAL, "range": "7d", "includePrePost": "false"}
    r = requests.get(url, params=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    clean = [(t, c) for t, c in zip(res["timestamp"], res["indicators"]["quote"][0]["close"])
             if c is not None]
    return [t for t, _ in clean], [c for _, c in clean]


def rsi(closes, period=14):
    gains = [max(closes[i] - closes[i - 1], 0) for i in range(1, len(closes))]
    losses = [max(closes[i - 1] - closes[i], 0) for i in range(1, len(closes))]
    ag, al = sum(gains[:period]) / period, sum(losses[:period]) / period
    for i in range(period, len(gains)):
        ag = (ag * (period - 1) + gains[i]) / period
        al = (al * (period - 1) + losses[i]) / period
    return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)


def evaluate(closes, rhi, rlo, mult):
    window = closes[-BB_N:]
    mid = sum(window) / BB_N
    dev = (sum((v - mid) ** 2 for v in window) / BB_N) ** 0.5
    up, lo = mid + mult * dev, mid - mult * dev
    r = rsi(closes)
    price = closes[-1]
    info = f"цена {price:.5f} | BB {lo:.5f}/{mid:.5f}/{up:.5f} | RSI {r:.1f}"
    if price >= up and r >= rhi:
        return "PUT", info
    if price <= lo and r <= rlo:
        return "CALL", info
    return None, info


def fallback_signal(closes):
    window = closes[-BB_N:]
    mid = sum(window) / BB_N
    price = closes[-1]
    return ("PUT" if price > mid else "CALL"), f"цена {price:.5f} | добор к середине {mid:.5f}"


def close_of_candle(ts_list, closes, candle_open_ts):
    """Цена закрытия свечи, открывшейся в candle_open_ts."""
    if candle_open_ts in ts_list:
        return closes[ts_list.index(candle_open_ts)]
    return None


def fmt_price(name, p):
    return f"{p:.3f}" if "JPY" in name else f"{p:.5f}"


def tg_send(text):
    if not TG_TOKEN or not TG_CHAT_ID:
        print("TG_TOKEN или TG_CHAT_ID не заданы — сообщение не отправлено.")
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": text},
            timeout=10,
        )
    except Exception as e:
        print(f"Telegram недоступен: {e}")


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"date": "", "n": 0, "plus": 0, "minus": 0, "ret": 0,
            "last_sent": {}, "pending": [], "summary_date": "", "reminder_date": ""}


def main():
    now = datetime.now(timezone.utc)
    ts = now.timestamp()
    today = now.date().isoformat()
    print(f"Запуск {now.strftime('%H:%M:%S')} UTC")

    state = load_state()
    if state["date"] != today:
        state.update({"date": today, "n": 0, "plus": 0, "minus": 0, "ret": 0})

    def winrate():
        decided = state["plus"] + state["minus"]
        return state["plus"] / decided * 100 if decided else 0.0

    # 0) Напоминание перед сессией — один раз в день,
    #    отправляем в окне 14:50-15:15 UTC (17:50-18:15 МСК),
    #    чтобы задержка планировщика не приводила к пропуску
    rem_start = now.replace(hour=REMINDER_UTC[0], minute=REMINDER_UTC[1],
                            second=0, microsecond=0)
    if rem_start <= now < rem_start + timedelta(minutes=REMINDER_WINDOW_MIN):
        if state.get("reminder_date") != today:
            state["reminder_date"] = today
            tg_send("⏰ 17:50 | Открывай Pocket Option — сессия через 10 минут! 🕙")
            print("Напоминание отправлено.")
        else:
            print("Напоминание уже отправлено сегодня.")
    elif now < rem_start:
        print("До напоминания ещё рано.")

    # 1) Проверка результатов открытых сделок
    for tr in state["pending"][:]:
        try:
            ts_list, closes = fetch_chart(tr["ticker"])
        except Exception as e:
            print(f"{tr['name']}: ошибка запроса — {e}")
            continue
        exit_price = close_of_candle(ts_list, closes, tr["expire_ts"] - 15 * 60)
        if exit_price is None:
            continue
        state["pending"].remove(tr)
        entry = tr["entry"]
        if abs(exit_price - entry) < 1e-9:
            verdict, emoji = "ВОЗВРАТ", "➖"
        elif (tr["direction"] == "CALL" and exit_price > entry) or \
             (tr["direction"] == "PUT" and exit_price < entry):
            verdict, emoji = "В ПЛЮС 🎉", "✅"
        else:
            verdict, emoji = "В МИНУС", "❌"
        if verdict == "ВОЗВРАТ":
            state["ret"] += 1
        elif verdict == "В ПЛЮС 🎉":
            state["plus"] += 1
        else:
            state["minus"] += 1
        if verdict != "В МИНУС" or NOTIFY_LOSSES:
            tg_send(f"{emoji} {tr['name']} | {verdict}\n"
                    f"📥 Вход: {fmt_price(tr['name'], entry)} → "
                    f"Закрытие: {fmt_price(tr['name'], exit_price)}\n"
                    f"📊 Сегодня: {state['plus']} плюс / {state['minus']} минус / "
                    f"{state['ret']} возврат | винрейт {winrate():.1f}%")
        print(f"{tr['name']} {tr['direction']} -> {verdict} | вход {fmt_price(tr['name'], entry)}, "
              f"закрытие {fmt_price(tr['name'], exit_price)}")

    # 2) Сводка дня — после 22:00 МСК, один раз в сутки
    if now.hour >= SUMMARY_HOUR_UTC and state["summary_date"] != today:
        state["summary_date"] = today
        tg_send(f"📊 Итоги дня {now.strftime('%d.%m.%Y')}\n"
                f"🎯 Сигналов: {state['n']}\n"
                f"✅ Плюс: {state['plus']} | ❌ Минус: {state['minus']} | "
                f"➖ Возврат: {state['ret']}\n"
                f"📈 Винрейт: {winrate():.1f}% (без учёта возвратов)\n"
                f"⏳ В обработке: {len(state['pending'])}")
        print("Сводка дня отправлена.")

    # 3) Поиск сигналов — только в окне 15:00-19:00 UTC
    if SESSION_UTC[0] <= now.hour < SESSION_UTC[1]:
        total = (SESSION_UTC[1] - SESSION_UTC[0]) * 60
        elapsed = (now.hour - SESSION_UTC[0]) * 60 + now.minute
        rem_slots = max(0, (total - elapsed) // 15)
        progress = max(0.0, min(1.0, elapsed / total))
        need = AIM - state["n"]
        for name, ticker in PAIRS.items():
            try:
                ts_list, closes = fetch_chart(ticker)
            except Exception as e:
                print(f"{name}: ошибка запроса — {e}")
                continue
            if len(closes) < BB_N + 15:
                continue
            # последняя ЗАКРЫТАЯ свеча (последняя в списке ещё формируется)
            i = len(ts_list) - 2 if ts_list[-1] + 15 * 60 > ts else len(ts_list) - 1
            if i < 0:
                continue
            cc = ts_list[i] + 15 * 60  # момент закрытия этой свечи
            if state["last_sent"].get(name) == cc:
                continue
            state["last_sent"][name] = cc  # каждую свечу обрабатываем один раз
            if ts - cc > MAX_LAG_SEC:
                print(f"{name}: свеча закрыта более 10 мин назад — пропуск")
                continue
            hist = closes[:i + 1]
            if rem_slots <= GUARD_LAST and 0 < need <= rem_slots * 3 + GUARD_LAST * len(PAIRS):
                direction, info = fallback_signal(hist)
                tag = "добор"
            else:
                gap = AIM * progress - state["n"]
                lvl = int(min(6, max(0, round(gap * 2))))
                rhi, rlo, mult = LEVELS[lvl]
                direction, info = evaluate(hist, rhi, rlo, mult)
                tag = f"lvl{lvl}"
            if direction:
                state["n"] += 1
                state["pending"].append({
                    "name": name, "ticker": ticker, "direction": direction,
                    "entry": closes[i], "open_ts": ts_list[i],
                    "expire_ts": cc + EXPIRE_MIN * 60,
                })
                arrow = "ВВЕРХ 🟢" if direction == "CALL" else "ВНИЗ 🔴"
                tg_send(f"🎯 {name} | {arrow}\n"
                        f"⏱ Таймфрейм: {INTERVAL} | Экспирация: {EXPIRE_MIN} мин\n"
                        f"📥 Вход: по закрытию текущей свечи")
                print(f"{name} >>> {direction} <<< ({tag}) | {info}")

    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    print("Состояние сохранено.")


if __name__ == "__main__":
    if TEST_MODE:
        tg_send("✅ Проверка связи — бот подключён!")
    main()
