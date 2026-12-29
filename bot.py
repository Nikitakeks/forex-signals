# -*- coding: utf-8 -*-
"""Сигнальный бот для GitHub Actions: один запуск = одна проверка.
Стратегия: Bollinger(20) + RSI(14), M15, экспирация 45 мин.
Напоминание в 17:50 МСК, окно сигналов: 18:00-22:00 МСК, цель 10 сигналов в день.
Пары: 10 отобранных мажоров и спокойных кроссов.
Любой, кто нажмёт Start у бота, получает приветствие и сигналы.
Статистика по каждой паре копится всё время работы и выводится в сводке.
Состояние хранится в state.json и коммитится в репозиторий."""
import json
import os
import requests
from datetime import datetime, timedelta, timezone

TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT_ID = int(os.environ.get("TG_CHAT_ID", "0") or 0)  # владелец
TEST_MODE = os.environ.get("TEST_MODE", "false").lower() == "true"
NOTIFY_LOSSES = True

PAIRS = {
    "EURUSD": "EURUSD=X", "USDJPY": "USDJPY=X", "GBPUSD": "GBPUSD=X",
    "USDCHF": "USDCHF=X", "AUDUSD": "AUDUSD=X", "USDCAD": "USDCAD=X",
    "EURGBP": "EURGBP=X", "EURJPY": "EURJPY=X", "EURCHF": "EURCHF=X",
    "NZDUSD": "NZDUSD=X",
}
INTERVAL = "15m"
EXPIRE_MIN = 45
BB_N = 20
AIM = 10
GUARD_LAST = 3
SESSION_UTC = (15, 19)
SUMMARY_HOUR_UTC = 19
REMINDER_UTC = (14, 50)
REMINDER_WINDOW_MIN = 25
MAX_LAG_SEC = 600
CLOSE_GRACE_SEC = 120
STATE_FILE = "state.json"
LEVELS = [(60, 40, 1.5), (57, 43, 1.45), (55, 45, 1.4), (52, 48, 1.35),
          (50, 50, 1.3), (50, 50, 1.2), (50, 50, 1.1)]

SUBSCRIBERS = []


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
    if candle_open_ts in ts_list:
        return closes[ts_list.index(candle_open_ts)]
    return None


def fmt_price(name, p):
    return f"{p:.3f}" if "JPY" in name or "CHF" in name else f"{p:.5f}"


def send_to(chat_id, text):
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=10,
        )
        if r.status_code in (400, 403):
            print(f"Адресат {chat_id} недоступен ({r.status_code}).")
            return False
    except Exception as e:
        print(f"Telegram недоступен: {e}")
    return True


def tg_send(text):
    for chat_id in SUBSCRIBERS:
        send_to(chat_id, text)


def collect_subscribers(state):
    """Читает сообщения боту: новые люди получают приветствие и сигналы."""
    global SUBSCRIBERS
    try:
        r = requests.get(
            f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates",
            params={"offset": state.get("upd_offset", 0), "timeout": 0},
            timeout=10,
        )
        data = r.json()
        if not data.get("ok"):
            print(f"getUpdates: {data}")
            return
        for upd in data.get("result", []):
            state["upd_offset"] = max(state.get("upd_offset", 0), upd["update_id"] + 1)
            msg = upd.get("message") or {}
            chat = msg.get("chat") or {}
            cid = chat.get("id")
            if chat.get("type") != "private" or not cid:
                continue
            if cid not in state["subscribers"]:
                state["subscribers"].append(cid)
                name = msg.get("from", {}).get("first_name", "")
                send_to(cid, f"Привет, {name}! 👋\n"
                             f"Я сигнальный бот. Сигналы приходят по будням: "
                             f"напоминание в 17:50, сессия 18:00-22:00 МСК, "
                             f"сводка дня в 22:00. Остальное сделаю сам.")
                print(f"Новый получатель: {cid}")
    except Exception as e:
        print(f"getUpdates error: {e}")
    SUBSCRIBERS = list(state["subscribers"])


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"date": "", "n": 0, "plus": 0, "minus": 0, "ret": 0,
            "last_sent": {}, "pending": [], "summary_date": "", "reminder_date": "",
            "pair_stats": {}, "subscribers": [], "upd_offset": 0}


def pair_wr(ps):
    d = ps["plus"] + ps["minus"]
    return ps["plus"] / d * 100 if d else 0.0


def main():
    now = datetime.now(timezone.utc)
    ts = now.timestamp()
    today = now.date().isoformat()
    print(f"Запуск {now.strftime('%H:%M:%S')} UTC")

    state = load_state()
    state.setdefault("pair_stats", {})
    state.setdefault("subscribers", [])
    if TG_CHAT_ID and TG_CHAT_ID not in state["subscribers"]:
        state["subscribers"].append(TG_CHAT_ID)
    collect_subscribers(state)
    if state["date"] != today:
        state.update({"date": today, "n": 0, "plus": 0, "minus": 0, "ret": 0})

    def winrate():
        decided = state["plus"] + state["minus"]
        return state["plus"] / decided * 100 if decided else 0.0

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

    for tr in state["pending"][:]:
        exit_open = tr["expire_ts"] - 15 * 60
        if ts < exit_open + 15 * 60 + CLOSE_GRACE_SEC:
            continue
        try:
            ts_list, closes = fetch_chart(tr["ticker"])
        except Exception as e:
            print(f"{tr['name']}: ошибка запроса — {e}")
            continue
        exit_price = close_of_candle(ts_list, closes, exit_open)
        if exit_price is None:
            if now.timestamp() - tr["expire_ts"] > 86400:
                state["pending"].remove(tr)
                state["ret"] += 1
                ps = state["pair_stats"].setdefault(tr["name"], {"plus": 0, "minus": 0, "ret": 0})
                ps["ret"] += 1
                tg_send(f"➖ {tr['name']} | Возврат (нет данных по свече выхода)\n"
                        f"📊 Сегодня: {state['plus']} плюс / {state['minus']} минус / "
                        f"{state['ret']} возврат | винрейт {winrate():.1f}%")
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
        ps = state["pair_stats"].setdefault(tr["name"], {"plus": 0, "minus": 0, "ret": 0})
        if verdict == "ВОЗВРАТ":
            state["ret"] += 1
            ps["ret"] += 1
        elif verdict == "В ПЛЮС 🎉":
            state["plus"] += 1
            ps["plus"] += 1
        else:
            state["minus"] += 1
            ps["minus"] += 1
        if verdict != "В МИНУС" or NOTIFY_LOSSES:
            tg_send(f"{emoji} {tr['name']} | {verdict}\n"
                    f"📥 Вход: {fmt_price(tr['name'], entry)} → "
                    f"Закрытие: {fmt_price(tr['name'], exit_price)}\n"
                    f"📊 Сегодня: {state['plus']} плюс / {state['minus']} минус / "
                    f"{state['ret']} возврат | винрейт {winrate():.1f}%")
        print(f"{tr['name']} {tr['direction']} -> {verdict} | вход {fmt_price(tr['name'], entry)}, "
              f"закрытие {fmt_price(tr['name'], exit_price)}")

    if now.hour >= SUMMARY_HOUR_UTC and state["summary_date"] != today:
        state["summary_date"] = today
        rows = sorted(state["pair_stats"].items(), key=lambda kv: -pair_wr(kv[1]))
        top = [f"🏆 {name}: {ps['plus']}/{ps['plus'] + ps['minus']} "
               f"({pair_wr(ps):.0f}%)" for name, ps in rows
               if ps["plus"] + ps["minus"] >= 3][:5]
        worst = [f"💀 {name}: {ps['plus']}/{ps['plus'] + ps['minus']} "
                 f"({pair_wr(ps):.0f}%)" for name, ps in reversed(rows)
                 if ps["plus"] + ps["minus"] >= 3][:3]
        msg = (f"📊 Итоги дня {now.strftime('%d.%m.%Y')}\n"
               f"🎯 Сигналов: {state['n']}\n"
               f"✅ Плюс: {state['plus']} | ❌ Минус: {state['minus']} | "
               f"➖ Возврат: {state['ret']}\n"
               f"📈 Винрейт: {winrate():.1f}% (без учёта возвратов)\n"
               f"⏳ В обработке: {len(state['pending'])}")
        if top:
            msg += "\n\nЛучшие пары (за всё время):\n" + "\n".join(top)
        if worst:
            msg += "\n\nХудшие пары:\n" + "\n".join(worst)
        tg_send(msg)
        print("Сводка дня отправлена.")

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
            i = len(ts_list) - 2 if ts_list[-1] + 15 * 60 > ts else len(ts_list) - 1
            if i < 0:
                continue
            cc = ts_list[i] + 15 * 60
            if state["last_sent"].get(name) == cc:
                continue
            state["last_sent"][name] = cc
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
    print(f"Состояние сохранено. Получателей: {len(state['subscribers'])}.")


if __name__ == "__main__":
    if TEST_MODE:
        state = load_state()
        SUBSCRIBERS = list(state.get("subscribers", []))
        if TG_CHAT_ID and TG_CHAT_ID not in SUBSCRIBERS:
            SUBSCRIBERS.append(TG_CHAT_ID)
        if SUBSCRIBERS:
            tg_send("чипсы 🍟")
        else:
            print("Получателей нет — проверьте секрет TG_CHAT_ID и Start у бота.")
    main()
