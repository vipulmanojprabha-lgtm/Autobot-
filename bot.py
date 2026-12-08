import os
import re
import json
import time
import asyncio
import logging
from datetime import datetime, timezone
import aiohttp
from aiohttp import web
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("SpiderApexPanelBot")

# ==================== CONFIG ====================
BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
PORT = int(os.getenv("PORT", "10000"))
STATE_FILE = os.getenv("STATE_FILE", "spider_bot_state.json")

API_ENDPOINTS = {
    "1min": [
        "https://draw.ar-lottery02.com/WinGo/WinGo_1M/GetHistoryIssuePage.json",
        "https://draw.ar-lottery03.com/WinGo/WinGo_1M/GetHistoryIssuePage.json",
        "https://draw.ar-lottery04.com/WinGo/WinGo_1M/GetHistoryIssuePage.json",
        "https://draw.ar-lottery05.com/WinGo/WinGo_1M/GetHistoryIssuePage.json",
    ],
    "30sec": [
        "https://draw.ar-lottery02.com/WinGo/WinGo_30S/GetHistoryIssuePage.json",
        "https://draw.ar-lottery03.com/WinGo/WinGo_30S/GetHistoryIssuePage.json",
        "https://draw.ar-lottery04.com/WinGo/WinGo_30S/GetHistoryIssuePage.json",
        "https://draw.ar-lottery05.com/WinGo/WinGo_30S/GetHistoryIssuePage.json",
    ],
}

active_endpoint_index = {"1min": 0, "30sec": 0}


def default_mode_state():
    return {
        "wins": 0,
        "losses": 0,
        "current_level": 1,
        "highest_level": 1,
        "signal_pool": [],
        "history": [],
        "pending": None,
        "seen_issues": [],
        "last_processed_issue": None,
    }


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return {
                "active_mode": data.get("active_mode", "1min"),
                "subscribers": data.get("subscribers", []),
                "auto_notify": data.get("auto_notify", True),
                "modes": {
                    "1min": {**default_mode_state(), **data.get("modes", {}).get("1min", {})},
                    "30sec": {**default_mode_state(), **data.get("modes", {}).get("30sec", {})},
                },
            }
        except Exception as e:
            logger.error(f"Failed to load state: {e}")
    return {
        "active_mode": "1min",
        "subscribers": [],
        "auto_notify": True,
        "modes": {
            "1min": default_mode_state(),
            "30sec": default_mode_state(),
        },
    }


STATE = load_state()


def save_state():
    try:
        for m in ("1min", "30sec"):
            STATE["modes"][m]["history"] = STATE["modes"][m]["history"][-200:]
            STATE["modes"][m]["signal_pool"] = STATE["modes"][m]["signal_pool"][-200:]
            STATE["modes"][m]["seen_issues"] = STATE["modes"][m]["seen_issues"][-300:]
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(STATE, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"Failed to save state: {e}")


# ==================== PREDICTION LOGIC (TOP-3 + LVL 2 REVERSE ONLY) ====================
def flip_side(s: str) -> str:
    return "S" if s == "B" else "B"


def is_level_2_reverse(lvl: int) -> bool:
    return int(lvl) == 2


def next_issue_id(issue: str):
    if not issue:
        return None
    m = re.match(r"^(.*?)(\d+)$", str(issue))
    if not m:
        return None
    prefix, num_str = m.group(1), m.group(2)
    return prefix + str(int(num_str) + 1).zfill(len(num_str))


def get_utc_period(mode: str) -> str:
    now = datetime.now(timezone.utc)
    y = now.year
    mo = str(now.month).zfill(2)
    d = str(now.day).zfill(2)
    h = now.hour
    mi = now.minute
    if mode == "1min":
        return f"{y}{mo}{d}1000{str(10001 + h * 60 + mi).zfill(5)}"
    total = h * 3600 + mi * 60 + now.second
    return f"{y}{mo}{d}1000{str(50001 + (total // 30)).zfill(5)}"


def get_target_period(mode: str) -> str:
    mstate = STATE["modes"][mode]
    return next_issue_id(mstate["last_processed_issue"]) or get_utc_period(mode)


def issue_greater(a: str, b: str) -> bool:
    x, y = str(a or ""), str(b or "")
    if x.isdigit() and y.isdigit():
        return int(x) > int(y)
    return x > y


def compute_prediction(mode: str):
    mstate = STATE["modes"][mode]
    pool = [s for s in mstate["signal_pool"] if s in ("B", "S")]
    lvl = int(mstate["current_level"]) or 1
    reverse_active = is_level_2_reverse(lvl)

    if len(pool) < 3:
        return {
            "is_skip": True,
            "final": "SKIP",
            "raw_dominant": None,
            "reversed": False,
            "level": lvl,
            "saved_count": len(pool),
            "top3": list(reversed(pool)),
            "b_count": sum(1 for x in pool if x == "B"),
            "s_count": sum(1 for x in pool if x == "S"),
        }

    top3 = list(reversed(pool[-3:]))
    b_count = sum(1 for x in top3 if x == "B")
    s_count = 3 - b_count
    raw_dominant = "B" if b_count > s_count else "S"
    final = flip_side(raw_dominant) if reverse_active else raw_dominant

    return {
        "is_skip": False,
        "final": final,
        "raw_dominant": raw_dominant,
        "reversed": reverse_active,
        "level": lvl,
        "saved_count": len(pool),
        "top3": top3,
        "b_count": b_count,
        "s_count": s_count,
    }


def ensure_pending_prediction(mode: str):
    mstate = STATE["modes"][mode]
    target = get_target_period(mode)
    lvl = int(mstate["current_level"]) or 1
    pending = mstate.get("pending")
    if pending and pending.get("issue") == target and pending.get("level") == lvl:
        return pending
    res = compute_prediction(mode)
    mstate["pending"] = {
        "issue": target,
        "pred": res["final"],
        "is_skip": res["is_skip"],
        "raw_dominant": res["raw_dominant"],
        "reversed": res["reversed"],
        "saved_count": res["saved_count"],
        "top3": res["top3"],
        "b_count": res["b_count"],
        "s_count": res["s_count"],
        "level": lvl,
    }
    save_state()
    return mstate["pending"]


def settle_prediction(mode: str, row: dict):
    mstate = STATE["modes"][mode]
    issue = str(row["issue"])
    if issue in mstate["seen_issues"]:
        return None

    pending = mstate.get("pending")
    if not pending or pending.get("issue") != issue:
        mstate["seen_issues"].append(issue)
        mstate["seen_issues"] = mstate["seen_issues"][-300:]
        save_state()
        return None

    lvl_used = int(pending.get("level") or mstate["current_level"] or 1)
    actual = row["value"]
    number = row["number"]

    if pending.get("is_skip") or pending.get("pred") == "SKIP":
        base_sig = "B" if actual == "B" else "S"
        mstate["signal_pool"].append(base_sig)
        entry = {
            "issue": issue,
            "pred": "SKIP",
            "recorded_signal": base_sig,
            "actual": actual,
            "number": number,
            "status": "SKIP",
            "level": lvl_used,
        }
        mstate["history"].append(entry)
        mstate["seen_issues"].append(issue)
        mstate["pending"] = None
        save_state()
        return entry

    win = pending.get("pred") == actual
    mstate["signal_pool"].append(pending.get("pred"))

    status = "WIN" if win else "LOSS"
    entry = {
        "issue": issue,
        "pred": pending.get("pred"),
        "recorded_signal": pending.get("pred"),
        "actual": actual,
        "number": number,
        "status": status,
        "level": lvl_used,
    }
    mstate["history"].append(entry)
    mstate["seen_issues"].append(issue)
    mstate["pending"] = None

    if win:
        mstate["wins"] += 1
        mstate["current_level"] = 1
    else:
        mstate["losses"] += 1
        mstate["current_level"] = lvl_used + 1

    if mstate["current_level"] > mstate["highest_level"]:
        mstate["highest_level"] = mstate["current_level"]

    save_state()
    return entry


def extract_rows(payload):
    found = {}
    seen = set()

    def walk(node, depth=0):
        if node is None or depth > 9:
            return
        if isinstance(node, (dict, list)):
            obj_id = id(node)
            if obj_id in seen:
                return
            seen.add(obj_id)

        if isinstance(node, list):
            for item in node:
                walk(item, depth + 1)
            return

        if isinstance(node, dict):
            issue = (
                node.get("issueNumber")
                or node.get("issue_number")
                or node.get("issue")
                or node.get("period")
                or node.get("periodNumber")
                or node.get("issue_no")
                or node.get("drawId")
            )
            raw = (
                node.get("number")
                if node.get("number") is not None
                else (
                    node.get("resultNumber")
                    or node.get("result_number")
                    or node.get("result")
                    or node.get("openNumber")
                    or node.get("open_number")
                    or node.get("winNumber")
                )
            )
            if issue is not None and raw is not None:
                m = re.search(r"(?:^|\D)([0-9])(?:\D|$)", str(raw))
                if m:
                    num = int(m.group(1))
                    iss_str = str(issue)
                    found[iss_str] = {
                        "issue": iss_str,
                        "number": num,
                        "value": "B" if num >= 5 else "S",
                    }
            for v in node.values():
                walk(v, depth + 1)

    walk(payload)
    return sorted(found.values(), key=lambda x: (len(x["issue"]), x["issue"]))


async def fetch_with_fallback(session: aiohttp.ClientSession, mode: str):
    endpoints = API_ENDPOINTS.get(mode, [])
    if not endpoints:
        return None
    start_idx = active_endpoint_index[mode]
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json, text/plain, */*",
    }
    for offset in range(len(endpoints)):
        idx = (start_idx + offset) % len(endpoints)
        sep = "&" if "?" in endpoints[idx] else "?"
        url = f"{endpoints[idx]}{sep}ts={int(time.time() * 1000)}"
        try:
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=4)) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    rows = extract_rows(data)
                    if rows:
                        active_endpoint_index[mode] = idx
                        return rows
        except Exception:
            continue
    return None


# ==================== PANEL-STYLE DASHBOARD (NO SCROLL BOX, FULL PAGE VIEW) ====================
def build_dashboard_text(mode: str) -> str:
    mstate = STATE["modes"][mode]
    pending = ensure_pending_prediction(mode)

    wins = mstate["wins"]
    losses = mstate["losses"]
    total = wins + losses
    acc = f"{round((wins / total) * 100)}%" if total > 0 else "—"
    cur_lvl = mstate["current_level"]
    max_lvl = mstate["highest_level"]
    mode_label = "1 MIN" if mode == "1min" else "30 SEC"
    notify_txt = "ON 🔔" if STATE.get("auto_notify", True) else "OFF 🔕"

    pred_code = pending.get("pred", "SKIP")
    if pred_code == "SKIP":
        pred_display = "⏭️ <b>SKIP</b>"
        rev_note = f"Warmup ({pending.get('saved_count', 0)}/3 saved) · Lvl 2 Reverse Only"
    else:
        pred_word = "BIG" if pred_code == "B" else "SMALL"
        pred_icon = "🔵" if pred_code == "B" else "🔴"
        pred_display = f"{pred_icon} <b>{pred_word}</b>"
        rev_note = "🔄 Level 2 Reverse ON" if pending.get("reversed") else f"✅ Level {pending.get('level', 1)} Direct (No Reverse)"

    top3_list = pending.get("top3") or []
    top3_txt = " · ".join("BIG" if s == "B" else "SMALL" for s in top3_list) if top3_list else "Waiting..."
    target_short = str(pending.get("issue", ""))[-5:] or "SYNC"

    lines = [
        f"⚡ <b>SPIDER APEX v12.1 · PANEL ({mode_label})</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🆔 <b>Target Period:</b> <code>#{target_short}</code>",
        f"🎯 <b>FINAL PREDICTION:</b> {pred_display}",
        f"⚙️ <b>Logic:</b> <code>{rev_note}</code>",
        f"📌 <b>Top 3 Pool:</b> <code>[{top3_txt}]</code>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"📊 <b>Current Level:</b> <code>Level {cur_lvl}</code>",
        f"🏔️ <b>Max Level Peak:</b> <code>Level {max_lvl}</code>",
        f"✅ <b>Wins:</b> <code>{wins}</code>  |  ❌ <b>Losses:</b> <code>{losses}</code>  |  🎯 <b>Acc:</b> <code>{acc}</code>",
        f"🔔 <b>Live Alerts:</b> <code>{notify_txt}</code>",
        "━━━━━━━━━━━━━━━━━━━━",
        "📜 <b>FULL HISTORY (Page Scroll View):</b>",
    ]

    full_hist = list(reversed(mstate["history"][-40:]))
    total_hist = len(mstate["history"])
    if not full_hist:
        lines.append("<i>Abhi koi history nahi hai...</i>")
    else:
        for idx, r in enumerate(full_hist):
            row_no = total_hist - idx
            short_p = str(r["issue"])[-5:]
            st = r["status"]
            lvl = r.get("level", 1)
            actual_word = "BIG" if r["actual"] == "B" else "SMALL"
            num = r["number"]

            if r.get("pred") == "SKIP":
                rec_s = "B" if r.get("recorded_signal") == "B" else "S"
                sig_txt = f"SKIP({rec_s})"
            else:
                sig_txt = "BIG" if r.get("pred") == "B" else "SMALL"

            if st == "WIN":
                st_badge = "✅ WIN"
            elif st == "LOSS":
                st_badge = "❌ LOSS"
            else:
                st_badge = "⏭️ SKIP"

            lines.append(
                f"<code>#{row_no}</code> | <code>{short_p}</code> | Sig:<b>{sig_txt}</b> | Act:<b>{actual_word}({num})</b> | {st_badge} | <code>L{lvl}</code>"
            )

    return "\n".join(lines)


def build_keyboard(mode: str) -> InlineKeyboardMarkup:
    one_label = "• 1 MIN •" if mode == "1min" else "1 MIN"
    thirty_label = "• 30 SEC •" if mode == "30sec" else "30 SEC"
    notify_label = "🔔 Alerts: ON" if STATE.get("auto_notify", True) else "🔕 Alerts: OFF"

    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(one_label, callback_data="mode_1min"),
            InlineKeyboardButton(thirty_label, callback_data="mode_30sec"),
        ],
        [
            InlineKeyboardButton("🔄 Refresh Panel", callback_data="refresh"),
            InlineKeyboardButton(notify_label, callback_data="toggle_notify"),
        ],
        [
            InlineKeyboardButton("🗑️ Reset Stats & Level", callback_data="reset_confirm"),
        ],
    ])


def is_authorized(user_id: int) -> bool:
    if ADMIN_ID == 0:
        return True
    return user_id == ADMIN_ID


def register_subscriber(chat_id: int):
    if chat_id not in STATE["subscribers"]:
        STATE["subscribers"].append(chat_id)
        save_state()


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat_id = update.effective_chat.id
    if not user or not is_authorized(user.id):
        await update.message.reply_text("⛔ Unauthorized user.")
        return

    register_subscriber(chat_id)
    mode = STATE.get("active_mode", "1min")
    ensure_pending_prediction(mode)
    await update.message.reply_text(
        build_dashboard_text(mode),
        parse_mode="HTML",
        reply_markup=build_keyboard(mode),
    )


async def cmd_history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat_id = update.effective_chat.id
    if not user or not is_authorized(user.id):
        return

    register_subscriber(chat_id)
    mode = STATE.get("active_mode", "1min")
    await update.message.reply_text(
        build_dashboard_text(mode),
        parse_mode="HTML",
        reply_markup=build_keyboard(mode),
    )


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user
    if not user or not is_authorized(user.id):
        await query.answer("⛔ Unauthorized", show_alert=True)
        return

    register_subscriber(query.message.chat_id)
    data = query.data
    mode = STATE.get("active_mode", "1min")

    if data == "mode_1min":
        STATE["active_mode"] = "1min"
        mode = "1min"
        ensure_pending_prediction(mode)
        save_state()
        await query.answer("Switched to 1 MIN")
    elif data == "mode_30sec":
        STATE["active_mode"] = "30sec"
        mode = "30sec"
        ensure_pending_prediction(mode)
        save_state()
        await query.answer("Switched to 30 SEC")
    elif data == "toggle_notify":
        STATE["auto_notify"] = not STATE.get("auto_notify", True)
        save_state()
        await query.answer(f"Live Alerts {'ON' if STATE['auto_notify'] else 'OFF'}")
    elif data == "reset_confirm":
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Haan, Reset Karein", callback_data="reset_do"),
                InlineKeyboardButton("❌ Cancel", callback_data="refresh"),
            ]
        ])
        await query.edit_message_text(
            f"⚠️ Kya aap <b>{mode.upper()}</b> mode ka saara Win/Loss history aur Level reset karna chahte hain?",
            parse_mode="HTML",
            reply_markup=kb,
        )
        await query.answer()
        return
    elif data == "reset_do":
        STATE["modes"][mode] = default_mode_state()
        ensure_pending_prediction(mode)
        save_state()
        await query.answer("Stats & Level Reset!")
    else:
        await query.answer("Updated!")

    try:
        await query.edit_message_text(
            build_dashboard_text(mode),
            parse_mode="HTML",
            reply_markup=build_keyboard(mode),
        )
    except Exception:
        pass


async def background_engine(app: Application):
    logger.info("Background prediction tracker loop started...")
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                for mode in ("1min", "30sec"):
                    rows = await fetch_with_fallback(session, mode)
                    if not rows:
                        continue

                    mstate = STATE["modes"][mode]
                    last_issue = mstate.get("last_processed_issue")

                    if last_issue is None:
                        mstate["last_processed_issue"] = rows[-1]["issue"]
                        ensure_pending_prediction(mode)
                        save_state()
                    else:
                        fresh = [r for r in rows if issue_greater(r["issue"], last_issue)]
                        for r in fresh:
                            settled = settle_prediction(mode, r)
                            mstate["last_processed_issue"] = r["issue"]
                            ensure_pending_prediction(mode)
                            save_state()

                            if (
                                settled
                                and settled["status"] in ("WIN", "LOSS")
                                and STATE.get("auto_notify", True)
                                and STATE.get("active_mode") == mode
                            ):
                                short_p = str(settled["issue"])[-5:]
                                actual_word = "BIG" if settled["actual"] == "B" else "SMALL"
                                res_badge = "✅ <b>WIN</b>" if settled["status"] == "WIN" else "❌ <b>LOSS</b>"
                                pred_word = "BIG" if settled.get("pred") == "B" else "SMALL"
                                alert_msg = (
                                    f"⚡ <b>ROUND SETTLED ({mode.upper()})</b>\n"
                                    f"🆔 Period: <code>#{short_p}</code>\n"
                                    f"🎯 Pred: <b>{pred_word}</b> | Actual: <b>{actual_word} ({settled['number']})</b>\n"
                                    f"📌 Result: {res_badge} (Played at <code>L{settled['level']}</code>)\n"
                                    f"━━━━━━━━━━━━━━━━━━━━\n"
                                    f"📊 <b>Current Level:</b> <code>Level {mstate['current_level']}</code>\n"
                                    f"🏔️ <b>Max Level Peak:</b> <code>Level {mstate['highest_level']}</code>\n"
                                    f"✅ Wins: <code>{mstate['wins']}</code> | ❌ Losses: <code>{mstate['losses']}</code>"
                                )
                                for chat_id in list(STATE.get("subscribers", [])):
                                    try:
                                        await app.bot.send_message(
                                            chat_id=chat_id,
                                            text=alert_msg,
                                            parse_mode="HTML",
                                        )
                                    except Exception as send_err:
                                        logger.warning(f"Failed sending alert to {chat_id}: {send_err}")
            except Exception as loop_err:
                logger.error(f"Engine error: {loop_err}")

            await asyncio.sleep(3.5)


async def start_health_server():
    app_web = web.Application()

    async def health(request):
        return web.Response(text="OK - Spider Apex Panel Bot Running")

    app_web.router.add_get("/", health)
    app_web.router.add_get("/health", health)
    runner = web.AppRunner(app_web)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"Health check server listening on port {PORT}")


async def post_init(app: Application):
    await start_health_server()
    asyncio.create_task(background_engine(app))


def run_bot():
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        raise RuntimeError("Please set BOT_TOKEN environment variable before running!")

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    application = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("history", cmd_history))
    application.add_handler(CommandHandler("status", cmd_history))
    application.add_handler(CallbackQueryHandler(callback_handler))

    logger.info("Starting Spider Apex Panel Bot...")
    try:
        application.run_polling(allowed_updates=Update.ALL_TYPES, stop_signals=None)
    finally:
        loop.close()


if __name__ == "__main__":
    run_bot()
