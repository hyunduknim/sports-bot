import os
import math
import csv
import io
import html
import json
import re
import time
import datetime
import urllib.parse
import xml.etree.ElementTree as ET
import requests
from google import genai
from google.genai import types

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip().strip('"').strip("'")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip().strip('"').strip("'")
SPORTSGAMEODDS_KEY = os.environ.get("SPORTSGAMEODDS_KEY", "").strip().strip('"').strip("'")
STATSHAWK_KEY = os.environ.get("STATSHAWK_KEY", "").strip().strip('"').strip("'")
HISTORY_FILE = "picks_history.json"

KST = datetime.timezone(datetime.timedelta(hours=9))

MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

SOCCER_LEAGUES = [
    ("soccer", "uefa.champions", "챔피언스리그"),
    ("soccer", "uefa.europa", "유로파리그"),
    ("soccer", "uefa.europa.conf", "컨퍼런스리그"),
    ("soccer", "eng.1", "EPL"),
    ("soccer", "esp.1", "라리가"),
    ("soccer", "ita.1", "세리에A"),
    ("soccer", "ger.1", "분데스리가"),
    ("soccer", "fra.1", "리그1"),
    ("soccer", "ned.1", "에레디비시"),
    ("soccer", "eng.2", "EFL챔피언십"),
    ("soccer", "por.1", "프리메이라리가"),
    ("soccer", "eng.league_cup", "카라바오컵"),
    ("soccer", "ita.coppa_italia", "코파이탈리아"),
    ("soccer", "esp.copa_del_rey", "코파델레이"),
    ("soccer", "ger.dfb_pokal", "DFB포칼"),
    ("soccer", "uefa.nations", "네이션스리그"),
]

ASIA_LEAGUES = [
    ("soccer", "kor.1", "K리그1"),
    ("soccer", "kor.2", "K리그2"),
    ("soccer", "jpn.1", "J1리그"),
    ("soccer", "jpn.2", "J2리그"),
    ("soccer", "aus.1", "호주A리그"),
    ("soccer", "afc.champions", "AFC 챔피언스리그"),
]



def load_history() -> list:
    if not os.path.exists(HISTORY_FILE):
        return []
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def save_history(history: list) -> None:
    try:
        meta_items = [x for x in history if isinstance(x, dict) and x.get("meta") == "chat_id"][:1]
        pick_items = [x for x in history if isinstance(x, dict) and x.get("meta") != "chat_id"][-80:]
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(meta_items + pick_items, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"History save error: {e}", flush=True)


def get_sent_event_ids(history: list) -> set:
    ids = set()
    for item in history:
        if isinstance(item, dict):
            for eid in item.get("event_ids", []):
                ids.add(str(eid))
    return ids


def already_sent_slot(history: list, date_str: str, slot: str) -> bool:
    return any(
        isinstance(x, dict)
        and x.get("date") == date_str
        and x.get("slot") == slot
        and x.get("status") != "empty"
        for x in history
    )



# ==============================================================================
# 🛡️ Sniper Low-Loss Engine (두 자릿수 낙첨 원천 차단: 일일 상한 + 피나클 샤프 사전 필터)
# Based on selective betting / Pinnacle Shin no-vig + CLV steam-move filtering
# ==============================================================================
SPORT_DAILY_CAPS = {
    "해외축구": 8,
    "NBA": 4,
    "NHL": 4,
    "국내": 3,
}


def count_today_picks(history: list, date_str: str, sport_prefix: str = "") -> int:
    total = 0
    for item in history:
        if item.get("date") == date_str and item.get("status") in ("pending", "graded"):
            slot = item.get("slot", "")
            if sport_prefix and not slot.startswith(sport_prefix):
                continue
            pt = item.get("picks_text", "")
            total += pt.count("최종 추천픽")
    return total


def pre_filter_sniper_events(events: list, sgo_text: str, max_candidates: int = 5) -> tuple[list, list]:
    """Rank upcoming events by Pinnacle Shin probability & steam-move alignment
    BEFORE Gemini sees them, dropping low-edge / noisy coin-flip games on huge slates
    (like 18-game Europa/Conference League nights)."""
    if len(events) <= max_candidates:
        return events, []

    sgo_lines = [ln for ln in (sgo_text or "").splitlines() if ln.strip()]
    scored = []
    for ev in events:
        score = 0.0
        h_key = ev.get("home", "").lower()[:6]
        a_key = ev.get("away", "").lower()[:6]
        matched_ln = ""
        for ln in sgo_lines:
            low = ln.lower()
            if (h_key and h_key in low) or (a_key and a_key in low):
                matched_ln = ln
                break
        if matched_ln:
            # Extract highest Shin fair probability in the line (e.g., 64.2%)
            probs = [float(p) for p in re.findall(r"(\d{2}\.\d)%", matched_ln)]
            max_p = max(probs) if probs else 50.0
            if max_p >= 68.0:
                score += 4.0
            elif max_p >= 62.0:
                score += 2.5
            elif max_p <= 54.0:
                score -= 2.0  # 50:50 coin-flip penalty
            # Reward Pinnacle sharp steam move
            if "🔥" in matched_ln or "스팀" in matched_ln:
                score += 3.0
            # Penalize extreme reverse-line / trap warnings
            if "역행" in matched_ln or "주의" in matched_ln:
                score -= 2.5
        scored.append((score, ev))

    scored.sort(key=lambda x: x[0], reverse=True)
    kept = [ev for _, ev in scored[:max_candidates]]
    dropped = [ev for _, ev in scored[max_candidates:]]
    return kept, dropped


def resolve_telegram_chat_id() -> str:
    bot_id = TELEGRAM_BOT_TOKEN.split(":")[0].strip() if ":" in TELEGRAM_BOT_TOKEN else ""
    history = load_history()
    for item in history:
        if isinstance(item, dict) and item.get("meta") == "chat_id":
            cid = str(item.get("chat_id", "")).strip()
            if cid and cid != bot_id:
                return cid

    if TELEGRAM_BOT_TOKEN:
        try:
            r = requests.get(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates",
                timeout=10,
            )
            if r.ok:
                for item in reversed(r.json().get("result", [])):
                    msg = item.get("message") or item.get("edited_message") or {}
                    chat = msg.get("chat", {})
                    frm = msg.get("from", {})
                    cid = str(chat.get("id", "")).strip()
                    if cid and cid != bot_id and not frm.get("is_bot", False) and chat.get("type") == "private":
                        history.insert(0, {"meta": "chat_id", "chat_id": cid})
                        save_history(history)
                        print(f"Resolved human chat_id: {cid}", flush=True)
                        return cid
        except Exception as e:
            print(f"getUpdates error: {e}", flush=True)

    print("No human chat_id found. Send /start to @hyunduk_sportsbot first.", flush=True)
    return ""


def clean_telegram_text(text: str) -> str:
    text = text.replace("**", "").replace("*", "").replace("###", "").replace("##", "").replace("#", "")
    text = text.replace("---", "")
    text = text.replace("🔴", "🌿").replace("🟥", "🌿")
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def format_telegram_html(text: str) -> str:
    cleaned = clean_telegram_text(text)
    escaped = html.escape(cleaned)
    lines = escaped.splitlines()
    out_lines = []
    in_table = False
    table_buf = []
    in_conclusion = False
    concl_buf = []

    def flush_table():
        nonlocal in_table, table_buf
        if table_buf:
            out_lines.append("<pre>" + "\n".join(table_buf) + "</pre>")
            table_buf = []
        in_table = False

    def flush_conclusion():
        nonlocal in_conclusion, concl_buf
        if concl_buf:
            out_lines.append("<blockquote>" + "\n".join(concl_buf) + "</blockquote>")
            concl_buf = []
        in_conclusion = False

    label_prefixes = (
        ("🟦 시즌기록:", "🟦 <code>시즌기록</code> <b>|</b>"),
        ("🟩 최근 5경기 전적:", "🟩 <code>최근 5경기</code> <b>|</b>"),
        ("🟪 상대방과 전적:", "🟪 <code>상대전적</code> <b>|</b>"),
        ("🟨 평균 득점·실점:", "🟨 <code>평균 득실</code> <b>|</b>"),
        ("🩵 경기내용:", "🩵 <code>경기내용</code> <b>|</b>"),
        ("⚡ 일정·체력:", "⚡ <code>일정·체력</code> <b>|</b>"),
        ("💰 배당:", "💰 <code>배당·샤프</code> <b>|</b>"),
        ("🔍 전력·전술 매치업:", "🔍 <b>전력·전술 매치업</b> |"),
        ("🏦 오즈메이커·배당:", "🏦 <b>오즈메이커·배당</b> |"),
        ("🎯 승부 시나리오:", "🎯 <b>승부 시나리오</b> |"),
        ("• 시즌기록:", "🟦 <code>시즌기록</code> <b>|</b>"),
        ("• 최근 5경기 전적:", "🟩 <code>최근 5경기</code> <b>|</b>"),
        ("• 상대방과 전적:", "🟪 <code>상대전적</code> <b>|</b>"),
        ("• 평균 득점·실점:", "🟨 <code>평균 득실</code> <b>|</b>"),
        ("• 경기내용:", "🩵 <code>경기내용</code> <b>|</b>"),
        ("• 일정·체력:", "⚡ <code>일정·체력</code> <b>|</b>"),
        ("• 배당:", "💰 <code>배당·샤프</code> <b>|</b>"),
    )

    for ln in lines:
        s = ln.strip()

        # Table block handling ([분석표] ... [/분석표] or consecutive '|' rows)
        if s in ("[분석표]", "📊 [분석표]"):
            flush_conclusion()
            in_table = True
            continue
        if s == "[/분석표]":
            flush_table()
            continue
        if in_table:
            if "|" in s and not s.startswith(("🟦", "🟩", "🟪", "🟨", "🩵", "💰", "💎", "🌿", "•", "[")):
                table_buf.append(s)
                continue
            else:
                flush_table()

        if not s:
            flush_conclusion()
            out_lines.append("")
            continue

        # Multi-line detailed 최종결론 blockquote
        if s.startswith(("💎 최종결론:", "• 최종결론:", "최종결론:")):
            flush_conclusion()
            body = re.sub(r"^(?:💎|•)?\s*최종결론\s*:\s*", "", s)
            concl_buf = [f"💎 <b><u>최종결론</u></b>\n{body}" if body else "💎 <b><u>최종결론</u></b>"]
            in_conclusion = True
            continue

        if in_conclusion:
            if "최종 추천픽" in s or (s.startswith("[") and "vs" in s) or s.startswith(("🥇", "🥈", "🥉", "⚪", "①", "②", "③", "🏀", "🏒", "⚽", "🏟️", "🎯", "⏰")):
                flush_conclusion()
            else:
                concl_buf.append(s)
                continue

        if s.startswith(("🏀", "🏒", "⚽", "🏟️", "📊", "🎯", "🔥", "📌", "⏰")):
            out_lines.append(f"<b>{s}</b>")
        elif s.startswith(("①", "②", "③")):
            out_lines.append(f"<b><u>{s}</u></b>")
        elif s.startswith("[") and "vs" in s:
            m_h = re.match(r"(\[[^\]]+\])\s*(.+)", s)
            if m_h:
                out_lines.append(f"━━━━━━━━━━━━━━━\n<code>{m_h.group(1)}</code> <b><u>{m_h.group(2)}</u></b>")
            else:
                out_lines.append(f"━━━━━━━━━━━━━━━\n<b><u>{s}</u></b>")
        elif "최종 추천픽" in s:
            out_lines.append(f"<blockquote><b><u>{s}</u></b></blockquote>")
        elif s.startswith(("🥇", "🥈", "🥉")):
            m_rk = re.match(r"((?:🥇|🥈|🥉)\s*\d순위픽\s*:?)\s*(.+)", s)
            if m_rk:
                out_lines.append(f"<code>{m_rk.group(1)}</code> <b>{m_rk.group(2)}</b>")
            else:
                out_lines.append(f"<b>{s}</b>")
        elif s.startswith(("- 1폴더:", "- 2폴더:", "- 3폴더:", "1폴더:", "2폴더:", "3폴더:")):
            out_lines.append(f"<blockquote><b>{s}</b></blockquote>")
        else:
            matched_lbl = False
            for raw_p, styled_p in label_prefixes:
                if s.startswith(raw_p):
                    rest = s[len(raw_p):].strip()
                    out_lines.append(f"{styled_p} {rest}")
                    matched_lbl = True
                    break
            if not matched_lbl:
                out_lines.append(ln)

    flush_table()
    flush_conclusion()
    return "\n".join(out_lines)


def send_telegram_message(text: str, chat_id: str, use_html: bool = True) -> None:
    if not TELEGRAM_BOT_TOKEN or not text or not chat_id:
        return
    formatted = format_telegram_html(text) if use_html else clean_telegram_text(text)
    paragraphs = formatted.split("\n\n")
    chunks = []
    current = ""
    for p in paragraphs:
        if len(current) + len(p) + 2 <= 3700:
            current = f"{current}\n\n{p}".strip() if current else p
        else:
            if current:
                chunks.append(current)
            if len(p) <= 3700:
                current = p
            else:
                for i in range(0, len(p), 3700):
                    chunks.append(p[i : i + 3700])
                current = ""
    if current:
        chunks.append(current)

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    for chunk in chunks:
        try:
            payload = {"chat_id": chat_id, "text": chunk}
            if use_html:
                payload["parse_mode"] = "HTML"
            r = requests.post(url, json=payload, timeout=15)
            if not r.ok and use_html:
                plain_chunk = re.sub(r"<[^>]+>", "", chunk)
                plain_chunk = html.unescape(plain_chunk)
                r = requests.post(url, json={"chat_id": chat_id, "text": plain_chunk}, timeout=15)
            if not r.ok:
                print(f"Telegram error: {r.status_code} {r.text}", flush=True)
            time.sleep(0.5)
        except Exception as e:
            print(f"Telegram send exception: {e}", flush=True)


def _american_to_prob_and_dec(am_str) -> tuple[float, float]:
    try:
        v = float(str(am_str).replace("+", "").strip())
        if v == 0:
            return 0.0, 0.0
        if v < 0:
            prob = (-v) / (-v + 100.0)
            dec = 1.0 + (100.0 / (-v))
        else:
            prob = 100.0 / (v + 100.0)
            dec = 1.0 + (v / 100.0)
        return round(prob * 100.0, 1), round(dec, 2)
    except Exception:
        return 0.0, 0.0


def _shin_devig(dec_odds: list[float]) -> tuple[list[float], float]:
    """Shin (1993) de-vigging (mberk/shin algorithm): removes bookmaker margin & insider bias z.
    Returns (true_probs_list, margin_pct)."""
    valid = [float(o) for o in dec_odds if o and float(o) > 1.0]
    if len(valid) != len(dec_odds) or len(valid) < 2:
        return [], 0.0
    inv = [1.0 / o for o in valid]
    s = sum(inv)
    margin_pct = round((s - 1.0) * 100.0, 2)
    if s <= 1.0:
        return [p / s for p in inv], margin_pct

    n = len(inv)
    if n == 2:
        # Exact analytical solution for 2-way markets
        d = inv[0] - inv[1]
        z = ((s - 1.0) * (d * d - s)) / (s * (d * d - 1.0)) if abs(d * d - 1.0) > 1e-12 else 0.0
        z = max(0.0, min(0.5, z))
    else:
        # Fixed-point iteration for 3-way markets
        z = 0.0
        for _ in range(100):
            denom = sum(math.sqrt(z * z + 4.0 * (1.0 - z) * (p * p) / s) for p in inv)
            if denom <= 0:
                break
            z_new = (denom - 2.0) / (n - 2.0)
            z_new = max(0.0, min(0.5, z_new))
            if abs(z_new - z) < 1e-10:
                z = z_new
                break
            z = z_new

    probs = []
    for p in inv:
        val = (math.sqrt(z * z + 4.0 * (1.0 - z) * (p * p) / s) - z) / (2.0 * (1.0 - z))
        probs.append(max(0.001, val))
    psum = sum(probs)
    return [p / psum for p in probs], margin_pct




def _kelly_unit_tag(prob_pct: float, dec_odds: float) -> str:
    """Quarter-Kelly stake sizing (from NBA-Machine-Learning-Sports-Betting):
    classifies edge + confidence into 2u / 1u / 0.5u units."""
    if not prob_pct or not dec_odds or dec_odds <= 1.0:
        return ""
    p = prob_pct / 100.0
    q = 1.0 - p
    b = dec_odds - 1.0
    full_kelly = (b * p - q) / b if b > 0 else 0.0
    q_kelly = max(0.0, full_kelly * 0.25)
    if (q_kelly >= 0.03 and prob_pct >= 62.0) or (prob_pct >= 70.0 and dec_odds >= 1.31):
        return "🔥2유닛 강승부"
    if q_kelly >= 0.008 or (prob_pct >= 60.0 and dec_odds >= 1.31):
        return "✅1유닛 기본"
    return "💧0.5유닛 소액"


def fetch_sportsgameodds(league_ids: str, start_kst: datetime.datetime, end_kst: datetime.datetime) -> str:
    if not SPORTSGAMEODDS_KEY:
        return ""
    url = "https://api.sportsgameodds.com/v2/events"
    params = {
        "leagueID": league_ids,
        "oddsAvailable": "true",
        "startsAfter": start_kst.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "startsBefore": end_kst.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "limit": 50,
    }
    try:
        r = requests.get(url, headers={"x-api-key": SPORTSGAMEODDS_KEY}, params=params, timeout=15)
        if not r.ok:
            print(f"SportsGameOdds status {r.status_code}: {r.text[:200]}", flush=True)
            return ""
        events = r.json().get("data", [])
        lines = []
        market_keys = [
            ("points-home-game-ml-home", "홈승"),
            ("points-all-game-ml-draw", "무"),
            ("points-away-game-ml-away", "원정승"),
            ("points-home-game-sp-home", "홈핸디"),
            ("points-away-game-sp-away", "원정핸디"),
            ("points-all-game-ou-over", "오버"),
            ("points-all-game-ou-under", "언더"),
        ]
        for ev in events:
            teams = ev.get("teams", {})
            h_name = (teams.get("home", {}).get("names", {}) or {}).get("long", "Home")
            a_name = (teams.get("away", {}).get("names", {}) or {}).get("long", "Away")
            starts_at = (ev.get("status", {}) or {}).get("startsAt", "")
            odds = ev.get("odds", {}) or {}

            parsed = {}
            for odd_key, label in market_keys:
                o = odds.get(odd_key)
                if not isinstance(o, dict):
                    continue
                pinn = (o.get("byBookmaker") or {}).get("pinnacle")
                src = pinn if isinstance(pinn, dict) else o
                cur_am = src.get("odds") or o.get("bookOdds") or ""
                open_am = src.get("openOdds") or o.get("openBookOdds") or ""
                fair_am = o.get("fairOdds") or ""
                cur_line = src.get("spread") or src.get("overUnder") or o.get("bookSpread") or o.get("bookOverUnder") or ""
                open_line = src.get("openSpread") or src.get("openOverUnder") or o.get("openBookSpread") or o.get("openBookOverUnder") or ""

                fair_prob, fair_dec = _american_to_prob_and_dec(fair_am)
                cur_prob, cur_dec = _american_to_prob_and_dec(cur_am)
                open_prob, open_dec = _american_to_prob_and_dec(open_am)
                parsed[label] = {
                    "tag": "피나클" if pinn else "시장",
                    "cur_dec": cur_dec,
                    "open_dec": open_dec,
                    "cur_prob": cur_prob,
                    "open_prob": open_prob,
                    "fair_prob": fair_prob,
                    "fair_dec": fair_dec,
                    "cur_line": cur_line,
                    "open_line": open_line,
                    "cur_am": cur_am,
                }

            # Run Shin de-vigging across ML (2-way or 3-way), Spread (2-way), and O/U (2-way)
            shin_groups = [
                ["홈승", "무", "원정승"] if "무" in parsed else ["홈승", "원정승"],
                ["홈핸디", "원정핸디"],
                ["오버", "언더"],
            ]
            for grp in shin_groups:
                if all(k in parsed and parsed[k]["cur_dec"] > 1.0 for k in grp):
                    s_probs, margin = _shin_devig([parsed[k]["cur_dec"] for k in grp])
                    if s_probs:
                        for k, sp in zip(grp, s_probs):
                            parsed[k]["shin_prob"] = round(sp * 100.0, 1)
                            parsed[k]["shin_fair"] = round(1.0 / sp, 2)
                            parsed[k]["margin"] = margin

            parts = []
            for _, label in market_keys:
                d = parsed.get(label)
                if not d:
                    continue
                cur_dec, open_dec = d["cur_dec"], d["open_dec"]
                cur_prob, open_prob = d["cur_prob"], d["open_prob"]
                cur_line, open_line = d["cur_line"], d["open_line"]
                shin_p = d.get("shin_prob") or d["fair_prob"]
                shin_f = d.get("shin_fair") or d["fair_dec"]

                move_tag = ""
                if cur_prob and open_prob:
                    delta_p = round(cur_prob - open_prob, 1)
                    if delta_p >= 2.5 or (cur_dec and open_dec and (open_dec - cur_dec) >= 0.05):
                        move_tag = f" 🔥스팀유입({open_dec}->{cur_dec}, +{delta_p}%p)"
                    elif delta_p <= -2.5:
                        move_tag = f" 📉배당상승({open_dec}->{cur_dec}, {delta_p}%p)"
                if not move_tag and cur_line and open_line and str(cur_line) != str(open_line):
                    move_tag = f" 📊라인이동({open_line}->{cur_line})"

                if cur_dec or shin_p or cur_line:
                    info = f"{label}({d['tag']} {cur_line} {cur_dec if cur_dec else d['cur_am']}".strip()
                    if shin_p:
                        u_tag = _kelly_unit_tag(shin_p, cur_dec) if cur_dec else ""
                        info += f" | Shin진짜승률 {shin_p}%/적정배당 {shin_f}" + (f"/{u_tag}" if u_tag else "")
                    info += f"){move_tag}"
                    parts.append(info)
            if parts:
                lines.append(f"- [{starts_at}] {h_name}(홈) vs {a_name}(원정) | " + ", ".join(parts))
        return "\n".join(lines)
    except Exception as e:
        print(f"SportsGameOdds error: {e}", flush=True)
        return ""


def fetch_espn_nba_injuries(playing_teams: set) -> str:
    url = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"
    try:
        r = requests.get(url, timeout=15)
        if not r.ok:
            return ""
        out = []
        for team_block in r.json().get("injuries", []):
            t_name = team_block.get("displayName", "")
            if playing_teams and not any(
                pt.lower() in t_name.lower() or t_name.lower() in pt.lower()
                for pt in playing_teams
            ):
                continue
            players = []
            for inj in team_block.get("injuries", []):
                status = inj.get("status", "")
                if status not in ("Out", "Doubtful", "Questionable", "Day-To-Day"):
                    continue
                ath = inj.get("athlete") or {}
                p_name = ath.get("displayName", "")
                pos = (ath.get("position") or {}).get("abbreviation", "")
                if p_name:
                    players.append(f"{p_name}({pos}, {status})")
            if players:
                out.append(f"- {t_name}: " + ", ".join(players[:6]))
        return "\n".join(out)
    except Exception as e:
        print(f"ESPN NBA injuries error: {e}", flush=True)
        return ""


def fetch_nhl_official_advanced(playing_teams: set) -> str:
    out = []
    standings_map = {}
    try:
        r = requests.get("https://api-web.nhle.com/v1/standings/now", timeout=15)
        if r.ok:
            for st in r.json().get("standings", []):
                t_name = (st.get("teamName") or {}).get("default", "")
                t_abbr = (st.get("teamAbbrev") or {}).get("default", "")
                if playing_teams and not any(
                    pt.lower() in t_name.lower() or t_name.lower() in pt.lower()
                    for pt in playing_teams
                ):
                    continue
                gp = st.get("gamesPlayed", 1) or 1
                gf_pg = round((st.get("goalFor", 0) or 0) / gp, 2)
                ga_pg = round((st.get("goalAgainst", 0) or 0) / gp, 2)
                standings_map[t_name] = (gf_pg, ga_pg, t_abbr)
                hw, hl, ho = st.get("homeWins", 0), st.get("homeLosses", 0), st.get("homeOtLosses", 0)
                rw, rl, ro = st.get("roadWins", 0), st.get("roadLosses", 0), st.get("roadOtLosses", 0)
                l10w, l10l, l10o = st.get("l10Wins", 0), st.get("l10Losses", 0), st.get("l10OtLosses", 0)
                stk = f"{st.get('streakCode', '')}{st.get('streakCount', '')}"
                out.append(
                    f"- {t_name}: 홈({hw}-{hl}-{ho}) 원정({rw}-{rl}-{ro}) | L10({l10w}-{l10l}-{l10o}) 연속:{stk} | 득{gf_pg}/실{ga_pg}"
                )
    except Exception as e:
        print(f"NHL official standings error: {e}", flush=True)

    try:
        _now_nhl = datetime.datetime.now(KST)
        _nhl_yr = _now_nhl.year if _now_nhl.month >= 8 else _now_nhl.year - 1
        _nhl_sid = f"{_nhl_yr}{_nhl_yr + 1}"
        r2 = requests.get(
            f"https://api.nhle.com/stats/rest/en/team/summary?sort=points&limit=40&cayenneExp=seasonId%3D{_nhl_sid}%20and%20gameTypeId%3D2",
            timeout=15,
        )
        if r2.ok:
            pp_lines = []
            for row in r2.json().get("data", []):
                t_name = row.get("teamFullName", "")
                if playing_teams and not any(
                    pt.lower() in t_name.lower() or t_name.lower() in pt.lower()
                    for pt in playing_teams
                ):
                    continue
                pp = round((row.get("powerPlayPct") or 0) * 100, 1)
                pk = round((row.get("penaltyKillPct") or 0) * 100, 1)
                sf = float(row.get("shotsForPerGame") or 0)
                sa = float(row.get("shotsAgainstPerGame") or 0)
                gf_pg = float(row.get("goalsForPerGame") or 0)
                ga_pg = float(row.get("goalsAgainstPerGame") or 0)
                sat_pct = round((sf / (sf + sa)) * 100, 1) if (sf + sa) > 0 else 50.0
                sh_pct = (gf_pg / sf * 100.0) if sf > 0 else 10.0
                sv_pct = (1.0 - ga_pg / sa) * 100.0 if sa > 0 else 90.0
                pdo = round(sh_pct + sv_pct, 1)
                pdo_tag = "⚠️행운거품(회귀주의)" if pdo >= 102.0 else ("🔥불운반등기대" if pdo <= 98.0 else "정상")
                pp_lines.append(
                    f"- {t_name}: PP {pp}%/PK {pk}% | 슈팅점유(SAT%) {sat_pct}% ({sf:.1f}:{sa:.1f}) | PDO {pdo}({pdo_tag})"
                )
            if pp_lines:
                out.append("\n[NHL 특수팀 · 슈팅점유율(SAT%) · 행운거품(PDO)]")
                out.extend(pp_lines)
    except Exception as e:
        print(f"NHL special teams error: {e}", flush=True)

    try:
        r3 = requests.get(
            f"https://api.nhle.com/stats/rest/en/goalie/summary?sort=wins&limit=70&cayenneExp=seasonId%3D{_nhl_sid}%20and%20gameTypeId%3D2",
            timeout=12,
        )
        if r3.ok:
            g_lines = []
            abbrs = {v[2] for v in standings_map.values() if v[2]}
            for row in r3.json().get("data", []):
                t_ab = row.get("teamAbbrevs", "")
                if abbrs and not any(ab in t_ab for ab in abbrs):
                    continue
                gp = row.get("gamesPlayed", 0) or 0
                if gp < 3:
                    continue
                nm = row.get("goalieFullName", "")
                sv = round((row.get("savePct") or 0) * 100, 1)
                gaa = round(row.get("goalsAgainstAverage") or 0, 2)
                g_lines.append(f"- {t_ab} {nm}: {gp}경기 SV% {sv}% / GAA {gaa}")
            if g_lines:
                out.append("\n[NHL 팀별 주요 골리 SV% · GAA (백업 여부 대조)]")
                out.extend(g_lines[:24])
    except Exception:
        pass

    return "\n".join(out)




def fetch_moneypuck_nhl(playing_teams: set) -> str:
    """Fetch 2026-27 NHL 5v5 xGF%, High-Danger Shots, and Goalie GSAx (Goals Saved Above Expected) from MoneyPuck."""
    now_k = datetime.datetime.now(KST)
    season_yr = now_k.year if now_k.month >= 9 else now_k.year - 1
    base = f"https://moneypuck.com/moneypuck/playerData/seasonSummary/{season_yr}/regular"
    headers = {"User-Agent": "Mozilla/5.0"}
    out = []

    team_kw = {t.lower() for t in playing_teams}
    # 1) Team 5v5 xGF% & High-Danger Shots
    try:
        r = requests.get(f"{base}/teams.csv", headers=headers, timeout=12)
        if r.ok and "xGoalsPercentage" in r.text:
            t_lines = []
            for row in csv.DictReader(io.StringIO(r.text)):
                if (row.get("situation") or "").strip() != "5on5":
                    continue
                t_name = (row.get("name") or row.get("team") or "").strip()
                t_abbr = (row.get("team") or "").strip()
                if team_kw and not any(t_abbr.lower() in tk or t_name.lower() in tk or tk in t_name.lower() for tk in team_kw):
                    # Also match if any word of ESPN team name matches MoneyPuck team name
                    if not any(w in t_name.lower() for tk in team_kw for w in tk.split() if len(w) >= 4):
                        continue
                xgf_pct = round(float(row.get("xGoalsPercentage") or 0) * 100.0, 1)
                xg_for = round(float(row.get("xGoalsFor") or 0), 1)
                xg_ag = round(float(row.get("xGoalsAgainst") or 0), 1)
                hd_for = row.get("highDangerShotsFor") or "0"
                hd_ag = row.get("highDangerShotsAgainst") or "0"
                t_lines.append(f"- {t_abbr}({t_name}): 5v5 xGF% {xgf_pct}% (xGF {xg_for} / xGA {xg_ag}, 고위험슈팅 {hd_for}:{hd_ag})")
            if t_lines:
                out.append("[MoneyPuck 5v5 기대득점률(xGF%) · 고위험 슈팅]")
                out.extend(t_lines[:20])
    except Exception as e:
        print(f"MoneyPuck teams error: {e}", flush=True)

    # 2) Goalie GSAx (Goals Saved Above Expected = xGoals - goals)
    try:
        r2 = requests.get(f"{base}/goalies.csv", headers=headers, timeout=12)
        if r2.ok and "xGoals" in r2.text:
            g_rows = []
            for row in csv.DictReader(io.StringIO(r2.text)):
                if (row.get("situation") or "").strip() != "all":
                    continue
                gp = int(float(row.get("games_played") or 0))
                if gp < 3:
                    continue
                t_abbr = (row.get("team") or "").strip()
                if team_kw and not any(t_abbr.lower() in tk or tk in t_abbr.lower() for tk in team_kw):
                    pass  # keep filtering light via team abbr or include top active goalies if abbrs don't match
                nm = (row.get("name") or "").strip()
                xg = float(row.get("xGoals") or 0)
                ga = float(row.get("goals") or 0)
                gsax = round(xg - ga, 2)
                ong = float(row.get("ongoal") or 0)
                sv = round(((ong - ga) / ong * 100.0), 1) if ong > 0 else 0.0
                g_rows.append((gp, t_abbr, nm, gsax, sv))
            if g_rows:
                # Sort by games played descending, show up to 24
                g_rows.sort(reverse=True)
                g_lines = [f"- {ab} {nm}({gp}G): GSAx {gsax:+.2f}골 / SV% {sv}%" for gp, ab, nm, gsax, sv in g_rows[:24]]
                out.append("\n[MoneyPuck 골리 기대실점대비 선방(GSAx: +면 거품아닌 진짜 실력)]")
                out.extend(g_lines)
    except Exception as e:
        print(f"MoneyPuck goalies error: {e}", flush=True)

    return "\n".join(out)


def fetch_fatigue_b2b(sport: str, league: str, now_kst: datetime.datetime, playing_teams: set) -> str:
    if not playing_teams:
        return ""
    played_days = {t: [] for t in playing_teams}
    for days_ago in (1, 2, 3):
        d_str = (now_kst - datetime.timedelta(days=days_ago)).strftime("%Y%m%d")
        url = f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/scoreboard?dates={d_str}"
        try:
            r = requests.get(url, timeout=8)
            if not r.ok:
                continue
            for ev in r.json().get("events", []):
                dt_str = ev.get("date", "")
                if not dt_str:
                    continue
                dt_kst = datetime.datetime.fromisoformat(dt_str.replace("Z", "+00:00")).astimezone(KST)
                diff_days = (now_kst.date() - dt_kst.date()).days
                if diff_days <= 0 or diff_days > 3:
                    continue
                comp = (ev.get("competitions") or [{}])[0]
                for c in comp.get("competitors", []):
                    t_name = (c.get("team") or {}).get("displayName", "")
                    if t_name in played_days and diff_days not in played_days[t_name]:
                        played_days[t_name].append(diff_days)
        except Exception:
            continue

    lines = []
    for t in sorted(playing_teams):
        days = sorted(played_days.get(t, []))
        flags = []
        if 1 in days:
            flags.append("백투백(B2B·승률급락 주의)")
        if len(days) >= 3:
            flags.append("최근 4일 3경기(강행군)")
        if not days:
            flags.append("3일 이상 충분한 휴식")
        elif 1 not in days:
            flags.append(f"휴식 {days[0]-1}일")
        lines.append(f"- {t}: " + ", ".join(flags))
    return "\n".join(lines)


def _dixon_coles_probs(elo_home: float, elo_away: float, home_adv: float = 65.0, is_cup: bool = False) -> dict:
    diff = (elo_home + home_adv) - elo_away
    exp_h = 1.0 / (1.0 + 10.0 ** (-diff / 400.0))
    lam_h = max(0.45, min(3.2, 1.35 * (0.55 + 0.9 * exp_h)))
    lam_a = max(0.35, min(2.9, 1.35 * (1.45 - 0.9 * exp_h)))
    if is_cup:
        # Cup/Knockout modifier (ai-football-prediction-engine): -8% goal expectancy
        lam_h = max(0.40, lam_h * 0.92)
        lam_a = max(0.32, lam_a * 0.92)
    rho = -0.10

    def pois(k: int, lam: float) -> float:
        return (lam ** k) * math.exp(-lam) / math.factorial(k)

    def tau(x: int, y: int) -> float:
        if x == 0 and y == 0:
            return max(0.01, 1.0 - lam_h * lam_a * rho)
        if x == 0 and y == 1:
            return max(0.01, 1.0 + lam_h * rho)
        if x == 1 and y == 0:
            return max(0.01, 1.0 + lam_a * rho)
        if x == 1 and y == 1:
            return max(0.01, 1.0 - rho)
        return 1.0

    p_home = p_draw = p_away = p_over25 = 0.0
    total = 0.0
    score_probs = []
    for hg in range(7):
        for ag in range(7):
            prob = pois(hg, lam_h) * pois(ag, lam_a) * tau(hg, ag)
            total += prob
            score_probs.append((prob, f"{hg}-{ag}"))
            if hg > ag:
                p_home += prob
            elif hg == ag:
                p_draw += prob
            else:
                p_away += prob
            if hg + ag >= 3:
                p_over25 += prob
    if total > 0:
        p_home, p_draw, p_away, p_over25 = (
            p_home / total * 100,
            p_draw / total * 100,
            p_away / total * 100,
            p_over25 / total * 100,
        )
        score_probs = [(p / total * 100.0, sc) for p, sc in score_probs]
    score_probs.sort(reverse=True)
    top_scores = ", ".join(f"{sc}({p:.1f}%)" for p, sc in score_probs[:3])
    return {
        "home": round(p_home, 1),
        "draw": round(p_draw, 1),
        "away": round(p_away, 1),
        "over25": round(p_over25, 1),
        "under25": round(100.0 - p_over25, 1),
        "lam_h": round(lam_h, 2),
        "lam_a": round(lam_a, 2),
        "top_scores": top_scores,
    }


def fetch_clubelo_and_dixon_coles(now_kst: datetime.datetime, matchups: list, is_cup: bool = False) -> str:
    if not matchups:
        return ""
    d_str = now_kst.strftime("%Y-%m-%d")
    try:
        r = requests.get(f"http://api.clubelo.com/{d_str}", timeout=15)
        if not r.ok or "Club,Country" not in r.text:
            return ""
        elo_rows = []
        for row in csv.DictReader(io.StringIO(r.text)):
            club = (row.get("Club") or "").strip()
            elo = (row.get("Elo") or "").strip()
            if club and elo:
                elo_rows.append((club, float(elo)))

        def _norm_soc(s: str) -> str:
            s = re.sub(r"\b(fc|afc|cf|sc|ac|city|town|united|albion|wanderers|athletic|hotspur|rovers|county)\b", "", s.lower())
            return re.sub(r"[^a-z0-9]", "", s)

        def find_elo(name: str):
            nl = name.lower()
            nn = _norm_soc(name)
            for club, val in elo_rows:
                cl = club.lower()
                cn = _norm_soc(club)
                if (len(cl) >= 4 and (cl in nl or nl in cl)) or (len(cn) >= 4 and (cn in nn or nn in cn)):
                    return club, val
            return None, None

        out = []
        for h_name, a_name in matchups:
            hc, he = find_elo(h_name)
            ac, ae = find_elo(a_name)
            if he and ae:
                dc = _dixon_coles_probs(he, ae, is_cup=is_cup)
                out.append(
                    f"- {h_name}(Elo {he:.0f}) vs {a_name}(Elo {ae:.0f}) | "
                    f"Dixon-Coles 확률: 홈승 {dc['home']}% / 무 {dc['draw']}% / 원정승 {dc['away']}% | "
                    f"기대득점 {dc['lam_h']}:{dc['lam_a']} (오버2.5 {dc['over25']}% · 언더2.5 {dc['under25']}%) | "
                    f"예상스코어 Top3: {dc['top_scores']}"
                )
        return "\n".join(out)
    except Exception as e:
        print(f"ClubElo/Dixon-Coles error: {e}", flush=True)
        return ""


def fetch_espn_standings(sport: str, league: str) -> str:
    now_k = datetime.datetime.now(KST)
    if sport == "basketball":
        s_yr = now_k.year + 1 if now_k.month >= 8 else now_k.year
    else:
        s_yr = now_k.year if now_k.month >= 7 else now_k.year - 1
    url = f"https://site.api.espn.com/apis/v2/sports/{sport}/{league}/standings?season={s_yr}"
    try:
        r = requests.get(url, timeout=15)
        if not r.ok:
            r = requests.get(f"https://site.api.espn.com/apis/v2/sports/{sport}/{league}/standings", timeout=15)
        if not r.ok:
            return ""
        data = r.json()
        rows = []
        for conf in data.get("children", []):
            entries = (conf.get("standings") or {}).get("entries", [])
            for idx, entry in enumerate(entries, 1):
                team = (entry.get("team") or {}).get("displayName", "")
                stats_map = {s.get("name"): s.get("displayValue", "") for s in entry.get("stats", [])}
                rec = stats_map.get("overall", "")
                if not rec:
                    w = stats_map.get("wins", "")
                    t = stats_map.get("ties", "")
                    l = stats_map.get("losses", "")
                    gp = stats_map.get("gamesPlayed", "")
                    pts = stats_map.get("points", "")
                    rk = stats_map.get("rank", str(idx))
                    if w != "" and l != "":
                        rec = f"{gp}전 {w}승 {t}무 {l}패 (승점 {pts}, {rk}위)" if t != "" else f"{w}승 {l}패 ({rk}위)"
                home_rec = stats_map.get("Home", "")
                road_rec = stats_map.get("Road", "")
                streak = stats_map.get("streak", "")
                l10 = stats_map.get("Last Ten Games", "")
                ppg = stats_map.get("avgPointsFor", "") or stats_map.get("pointsFor", "")
                oppg = stats_map.get("avgPointsAgainst", "") or stats_map.get("pointsAgainst", "")
                diff = stats_map.get("differential", "") or stats_map.get("pointDifferential", "")
                if team:
                    parts = [f"시즌 {rec}" if rec else ""]
                    if home_rec or road_rec:
                        parts.append(f"홈 {home_rec} / 원정 {road_rec}")
                    if l10:
                        parts.append(f"최근10 {l10}")
                    if streak:
                        parts.append(f"연속 {streak}")
                    if ppg or oppg:
                        parts.append(f"득점 {ppg} / 실점 {oppg} (득실차 {diff})")
                    rows.append(f"- {team}: " + " | ".join(p for p in parts if p))
        return "\n".join(rows)
    except Exception as e:
        print(f"ESPN standings error ({league}): {e}", flush=True)
        return ""


def fetch_upcoming_espn_events(
    sport: str,
    league: str,
    label: str,
    win_start: datetime.datetime,
    win_end: datetime.datetime,
    sent_ids: set,
) -> list:
    dates = set()
    cur = win_start - datetime.timedelta(days=1)
    while cur.date() <= (win_end + datetime.timedelta(days=1)).date():
        dates.add(cur.strftime("%Y%m%d"))
        cur += datetime.timedelta(days=1)

    found = []
    seen = set()
    for d in sorted(dates):
        url = f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/scoreboard?dates={d}"
        try:
            r = requests.get(url, timeout=15)
            if not r.ok:
                continue
            for ev in r.json().get("events", []):
                ev_id = str(ev.get("id", ""))
                if not ev_id or ev_id in seen or ev_id in sent_ids:
                    continue
                status_type = (ev.get("status") or {}).get("type") or {}
                if status_type.get("completed", False) or status_type.get("state") == "in":
                    continue
                date_str = ev.get("date", "")
                if not date_str:
                    continue
                dt_utc = datetime.datetime.fromisoformat(date_str.replace("Z", "+00:00"))
                dt_kst = dt_utc.astimezone(KST)
                if not (win_start <= dt_kst <= win_end):
                    continue
                seen.add(ev_id)

                comp = (ev.get("competitions") or [{}])[0]
                competitors = comp.get("competitors", [])
                home = next((c for c in competitors if c.get("homeAway") == "home"), {})
                away = next((c for c in competitors if c.get("homeAway") == "away"), {})
                h_name = home.get("team", {}).get("displayName", "Home")
                a_name = away.get("team", {}).get("displayName", "Away")
                h_rec = ", ".join(
                    f"{rec.get('name', '')}:{rec.get('summary', '')}"
                    for rec in (home.get("records") or [])[:3]
                )
                a_rec = ", ".join(
                    f"{rec.get('name', '')}:{rec.get('summary', '')}"
                    for rec in (away.get("records") or [])[:3]
                )

                odds_info = ""
                odds_list = comp.get("odds") or []
                if odds_list:
                    o = odds_list[0]
                    details = o.get("details", "")
                    ou = o.get("overUnder", "")
                    odds_info = f" | ESPN라인: {details}, O/U: {ou}"

                found.append(
                    {
                        "id": ev_id,
                        "label": label,
                        "dt_kst": dt_kst,
                        "home": h_name,
                        "away": a_name,
                        "line": f"- [{label} | {dt_kst.strftime('%m/%d %H:%M')} KST] {h_name}(홈, {h_rec}) vs {a_name}(원정, {a_rec}){odds_info}",
                    }
                )
        except Exception as e:
            print(f"ESPN upcoming error ({league} {d}): {e}", flush=True)
    return found


def fetch_espn_match_details(sport: str, league: str, events: list) -> str:
    blocks = []
    for ev in events[:25]:
        ev_id = ev.get("id", "")
        if not ev_id:
            continue
        url = f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/summary?event={ev_id}"
        try:
            r = requests.get(url, timeout=12)
            if not r.ok:
                continue
            data = r.json()
            parts = []

            # Recent 5-game form (soccer & basketball)
            box_teams = data.get("rosters") or []
            for rb in box_teams:
                t_name = (rb.get("team") or {}).get("displayName", "")
                starters = [
                    (pl.get("athlete") or {}).get("displayName", "")
                    for pl in (rb.get("roster") or [])
                    if pl.get("starter")
                ]
                if t_name and starters:
                    parts.append(f"확정선발({t_name}): " + ", ".join(starters[:11]))

            # Team form / recent games (check both boxscore.form and top-level form)
            form_list = (data.get("boxscore") or {}).get("form") or data.get("form") or []
            for tf in form_list:
                t_name = (tf.get("team") or {}).get("displayName", "")
                ev_res = [
                    f"{g.get('gameResult', '')}({g.get('score', '')})"
                    for g in (tf.get("events") or [])[:5]
                ]
                if t_name and ev_res:
                    parts.append(f"최근5경기({t_name}): " + ", ".join(ev_res))

            # Head-to-Head (H2H)
            h2h_list = []
            for h_grp in data.get("headToHeadGames") or []:
                for g in (h_grp.get("events") or [])[:3]:
                    sc = g.get("score", "")
                    opp = (g.get("opponent") or {}).get("displayName", "")
                    res = g.get("gameResult", "")
                    dt = (g.get("gameDate") or "")[:10]
                    if sc:
                        h2h_list.append(f"{dt} vs {opp} {res}({sc})")
            if h2h_list:
                parts.append("최근 맞대결(H2H): " + " / ".join(h2h_list[:4]))

            # Injury list inside summary (if present)
            inj_list = []
            for inj_grp in data.get("injuries") or []:
                t_name = (inj_grp.get("team") or {}).get("displayName", "")
                p_names = [
                    f"{(i.get('athlete') or {}).get('displayName', '')}({i.get('status', '')})"
                    for i in (inj_grp.get("injuries") or [])[:5]
                ]
                if t_name and p_names:
                    inj_list.append(f"{t_name}: " + ", ".join(p_names))
            if inj_list:
                parts.append("경기별 부상자: " + " | ".join(inj_list))

            if sport == "soccer" and not any("확정선발" in p or "부상자" in p for p in parts):
                tn = fetch_en_news_rss(f"{ev['home']} {ev['away']} team news injury lineup", max_items=3)
                if tn:
                    parts.append("팀 뉴스·부상/선발 참고: " + " | ".join(ln.lstrip("- ") for ln in tn.splitlines()[:3]))
            if parts:
                blocks.append(f"[{ev['home']} vs {ev['away']}]\n  " + "\n  ".join(parts))
        except Exception:
            continue
    return "\n".join(blocks)


def fetch_understat_xg(league_codes: set, playing_teams: set) -> str:
    # Map ESPN league codes to Understat league slugs
    slug_map = {
        "EPL": "EPL",
        "라리가": "La_liga",
        "분데스리가": "Bundesliga",
        "세리에A": "Serie_A",
        "리그1": "Ligue_1",
    }
    now_kst = datetime.datetime.now(KST)
    season = str(now_kst.year if now_kst.month >= 8 else now_kst.year - 1)
    target_labels = set(league_codes)
    if target_labels & {"챔피언스리그", "유로파리그", "컨퍼런스리그"}:
        target_labels.update(slug_map.keys())
    out = []
    for label in sorted(target_labels):
        slug = slug_map.get(label)
        if not slug:
            continue
        url = f"https://understat.com/league/{slug}/{season}"
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=12)
            if not r.ok:
                continue
            m = re.search(r"teamsData\s*=\s*JSON\.parse\('([^']+)'\)", r.text)
            if not m:
                continue
            raw_json = m.group(1).encode("utf-8").decode("unicode_escape")
            teams_data = json.loads(raw_json)
            def _norm_us(s: str) -> str:
                s = re.sub(r"\b(fc|afc|cf|sc|ac|city|town|united|albion|wanderers|athletic|hotspur|rovers|county)\b", "", s.lower())
                return re.sub(r"[^a-z0-9]", "", s)

            for td in teams_data.values():
                title = td.get("title", "")
                tn = _norm_us(title)
                if playing_teams and not any(
                    pt.lower() in title.lower() or title.lower() in pt.lower()
                    or (len(tn) >= 4 and (tn in _norm_us(pt) or _norm_us(pt) in tn))
                    for pt in playing_teams
                ):
                    continue
                hist = td.get("history") or []
                if not hist:
                    continue
                recent = hist[-5:]
                n = len(recent)
                xg = sum(float(x.get("xG", 0)) for x in recent) / n
                xga = sum(float(x.get("xGA", 0)) for x in recent) / n
                scored = sum(float(x.get("scored", 0)) for x in recent) / n
                missed = sum(float(x.get("missed", 0)) for x in recent) / n
                diff_xg = round(scored - xg, 2)
                tag = "득점거품주의" if diff_xg >= 0.45 else ("득점저평가·반등기대" if diff_xg <= -0.45 else "정상흐름")
                out.append(
                    f"- [{label}] {title}: 최근{n}경기 평균 xG {xg:.2f} / xGA {xga:.2f} | 실제득실 {scored:.2f}:{missed:.2f} ({tag})"
                )
        except Exception:
            continue
    return "\n".join(out)



def fetch_football_data_stats(league_labels: set, playing_teams: set) -> str:
    """Pull free current-season match CSV from football-data.co.uk for Last-5 form, exact rest days, home/away split, SOT & corners."""
    div_map = {
        "EPL": "E0",
        "라리가": "SP1",
        "세리에A": "I1",
        "분데스리가": "D1",
        "리그1": "F1",
        "에레디비시": "N1",
        "EFL챔피언십": "E1",
    }
    now_kst = datetime.datetime.now(KST)
    today_date = now_kst.date()
    start_yr = now_kst.year if now_kst.month >= 8 else now_kst.year - 1
    season_code = f"{str(start_yr)[2:]}{str(start_yr + 1)[2:]}"

    def _norm_fd(s: str) -> str:
        s = re.sub(r"\b(fc|afc|cf|sc|ac|city|town|united|albion|wanderers|athletic|hotspur|rovers|county)\b", "", s.lower())
        return re.sub(r"[^a-z0-9]", "", s)

    target_divs = [div_map[lb] for lb in league_labels if lb in div_map]
    if not target_divs and (league_labels & {"챔피언스리그", "유로파리그", "컨퍼런스리그"}):
        target_divs = ["E0", "SP1", "I1", "D1", "F1"]

    out = []
    for div in target_divs[:5]:
        url = f"https://www.football-data.co.uk/mmz4281/{season_code}/{div}.csv"
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=12)
            if not r.ok or "HomeTeam" not in r.text:
                continue
            rows = list(csv.DictReader(io.StringIO(r.text)))
            team_recs = {}
            for row in rows:
                h = (row.get("HomeTeam") or "").strip()
                a = (row.get("AwayTeam") or "").strip()
                dt_raw = (row.get("Date") or "").strip()
                if not h or not a:
                    continue
                try:
                    hs, as_ = float(row.get("HS") or 0), float(row.get("AS") or 0)
                    hst, ast = float(row.get("HST") or 0), float(row.get("AST") or 0)
                    hc, ac = float(row.get("HC") or 0), float(row.get("AC") or 0)
                    hg, ag = float(row.get("FTHG") or 0), float(row.get("FTAG") or 0)
                except ValueError:
                    continue
                parsed_dt = None
                for fmt in ("%d/%m/%Y", "%d/%m/%y"):
                    try:
                        parsed_dt = datetime.datetime.strptime(dt_raw, fmt).date()
                        break
                    except ValueError:
                        continue
                h_res = "승" if hg > ag else ("무" if hg == ag else "패")
                a_res = "승" if ag > hg else ("무" if ag == hg else "패")

                team_recs.setdefault(h, {"h": [], "a": [], "all": []})
                team_recs[h]["h"].append((hg, ag, hs, hst, hc))
                team_recs[h]["all"].append((parsed_dt, h_res, f"{int(hg)}:{int(ag)}", a))

                team_recs.setdefault(a, {"h": [], "a": [], "all": []})
                team_recs[a]["a"].append((ag, hg, as_, ast, ac))
                team_recs[a]["all"].append((parsed_dt, a_res, f"{int(ag)}:{int(hg)}", h))

            for t, splits in team_recs.items():
                tn = _norm_fd(t)
                if playing_teams and not any(
                    pt.lower() in t.lower() or t.lower() in pt.lower() or (len(tn) >= 4 and (tn in _norm_fd(pt) or _norm_fd(pt) in tn))
                    for pt in playing_teams
                ):
                    continue
                last5 = splits["all"][-5:]
                form_str = "".join(x[1] for x in last5)
                last5_detail = ", ".join(f"{x[1]}({x[2]} vs {x[3]})" for x in last5)
                rest_str = ""
                if last5 and last5[-1][0]:
                    rest_days = (today_date - last5[-1][0]).days
                    rest_str = f"직전경기 {last5[-1][0].strftime('%m/%d')} (휴식 {max(0, rest_days)}일)"

                h_games = splits["h"][-6:]
                a_games = splits["a"][-6:]
                h_str = (
                    f"홈({len(h_games)}G 득{sum(x[0] for x in h_games)/len(h_games):.1f}/실{sum(x[1] for x in h_games)/len(h_games):.1f}, 유효슈팅 {sum(x[3] for x in h_games)/len(h_games):.1f}, 코너 {sum(x[4] for x in h_games)/len(h_games):.1f})"
                    if h_games else ""
                )
                a_str = (
                    f"원정({len(a_games)}G 득{sum(x[0] for x in a_games)/len(a_games):.1f}/실{sum(x[1] for x in a_games)/len(a_games):.1f}, 유효슈팅 {sum(x[3] for x in a_games)/len(a_games):.1f}, 코너 {sum(x[4] for x in a_games)/len(a_games):.1f})"
                    if a_games else ""
                )
                parts = [p for p in (f"최근5경기 {form_str} [{last5_detail}]" if last5 else "", rest_str, h_str, a_str) if p]
                if parts:
                    out.append(f"- {t}: " + " | ".join(parts))
        except Exception:
            continue
    return "\n".join(out[:25])


def fetch_rotowire_nba_injuries(playing_teams: set) -> str:
    url = "https://www.rotowire.com/basketball/tables/injury-report.php?team=ALL&pos=ALL"
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=12)
        if not r.ok:
            return ""
        rows = r.json()
        if not isinstance(rows, list):
            return ""
        grouped = {}
        for row in rows:
            team = str(row.get("team", "")).strip()
            player = str(row.get("player", "")).strip()
            status = str(row.get("status", "")).strip()
            injury = str(row.get("injury", "")).strip()
            if not team or not player:
                continue
            grouped.setdefault(team, []).append(f"{player}({status}, {injury})")
        lines = []
        for t, plist in grouped.items():
            lines.append(f"- {t}: " + ", ".join(plist[:5]))
        return "\n".join(lines[:30])
    except Exception:
        return ""


def fetch_nba_referees() -> str:
    try:
        txt = fetch_via_jina("https://official.nba.com/referee-assignments/", max_chars=4000)
        if not txt:
            return ""
        lines = [ln.strip() for ln in txt.splitlines() if "@" in ln or "Referee" in ln or "Crew" in ln]
        return "\n".join(lines[:18])
    except Exception:
        return ""


def fetch_en_news_rss(query: str, max_items: int = 8) -> str:
    q = urllib.parse.quote(f"{query} when:3d")
    url = f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
    try:
        r = requests.get(url, timeout=15)
        if not r.ok:
            return ""
        root = ET.fromstring(r.text)
        items = []
        for item in root.findall(".//item")[:max_items]:
            title = item.findtext("title", "").strip()
            pub = item.findtext("pubDate", "").strip()
            if title:
                items.append(f"- {title} ({pub})")
        return "\n".join(items)
    except Exception:
        return ""


def fetch_google_news_rss(query: str, max_items: int = 8) -> str:
    q = urllib.parse.quote(f"{query} when:3d")
    url = f"https://news.google.com/rss/search?q={q}&hl=ko&gl=KR&ceid=KR:ko"
    try:
        r = requests.get(url, timeout=15)
        if not r.ok:
            return ""
        root = ET.fromstring(r.text)
        items = []
        for item in root.findall(".//item")[:max_items]:
            title = item.findtext("title", "").strip()
            pub = item.findtext("pubDate", "").strip()
            if title:
                items.append(f"- {title} ({pub})")
        return "\n".join(items)
    except Exception:
        return ""


def fetch_via_jina(target_url: str, max_chars: int = 350000) -> str:
    try:
        r = requests.get(
            f"https://r.jina.ai/{target_url}",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=30,
        )
        if r.ok and r.text:
            return r.text[:max_chars]
    except Exception:
        pass
    return ""


DOMESTIC_KEYWORDS = (
    "KBL", "WKBL", "V리그", "KOVO", "남자배구", "여자배구", "K리그", "J리그", "J1", "J2", "A리그", "ACLE", "ACL",
    "우리카드", "삼성화재", "현대건설", "한국전력", "현대캐피탈", "대한항공", "KB손해", "OK저축",
    "도로공사", "흥국생명", "GS칼텍스", "IBK기업", "정관장", "SOOP", "페퍼저축",
    "원주DB", "서울SK", "부산KCC", "창원LG", "수원KT", "서울삼성", "고양소노", "현대모비스", "가스공사",
    "KB스타즈", "우리은행", "삼성생명", "신한은행", "하나은행", "BNK", "KB손보", "한국전", "대한항", "현대캐", "우리카", "삼성화", "흥국생", "현대건", "도로공", "페퍼", "정관장", "소노", "모비스", "서울삼", "원주DB", "창원LG", "수원KT", "부산KC", "가스공",
    "울산HD", "전북현대", "포항스틸", "FC서울", "강원FC", "김천상무", "수원FC", "제주SK", "광주FC", "대전하나", "대구FC", "인천유나", "부천FC", "전남드래", "ACL2", "아챔", "비셀고베", "가와사키", "요코하마", "히로시마", "멜버시티", "센트럴코", "부리람", "조호르", "상하이",
)


def _extract_mmdd_lines(raw: str, target_mmdd: str, domestic_only: bool = False) -> list:
    if not raw or target_mmdd not in raw:
        return []
    lines = raw.splitlines()
    matched = []
    i = 0
    while i < len(lines):
        if target_mmdd in lines[i]:
            buf = [lines[i].strip()]
            j = i + 1
            while j < len(lines) and j < i + 16:
                s = lines[j].strip()
                if re.match(r"^\d{4}\s+\d{2}\.\d{2}", s):
                    break
                if s:
                    buf.append(s)
                if s in ("경기전", "홈 승", "홈 패", "무승부", "언 더", "오 버", "핸디승", "핸디패", "핸디무", "적특"):
                    j += 1
                    break
                j += 1
            block = " | ".join(buf)
            if not domestic_only or any(kw in block for kw in DOMESTIC_KEYWORDS):
                matched.append(block)
            i = max(j, i + 1)
        else:
            i += 1
    return matched


def fetch_wisetoto_by_mmdd(target_mmdd: str, domestic_only: bool = False) -> str:
    year = datetime.datetime.now(KST).year
    collected = []
    seen = set()

    def _add(rows: list) -> None:
        for row in rows:
            if row not in seen:
                seen.add(row)
                collected.append(row)

    cur_round = None
    for target in ["https://mw.wisetoto.com/", "https://www.wisetoto.com/"]:
        raw = fetch_via_jina(target, max_chars=600000)
        if not raw:
            continue
        _add(_extract_mmdd_lines(raw, target_mmdd, domestic_only=domestic_only))
        if cur_round is None:
            m = re.search(r"프로토\s*승부식\s*\d{4}년도\s*(\d+)회차", raw)
            if m:
                cur_round = int(m.group(1))
        if cur_round is not None:
            break

    # 회차 경계일(예: 이전 회차에 새벽 해외경기, 다음 회차에 저녁 국내경기가 걸친 날) 누락 방지:
    # 기본 회차에 매칭이 있어도 반드시 다음 회차(cur_round + 1)까지 병합 수집
    if cur_round is not None:
        rounds_to_check = [cur_round + 1, cur_round + 2]
        if not collected:
            rounds_to_check.append(cur_round - 1)
        for r_num in rounds_to_check:
            for alt_url in (
                f"https://www.wisetoto.com/index.htm?tab_type=proto&game_type=pt&game_category=pt1&game_year={year}&game_round={r_num}&pn=m",
                f"https://mw.wisetoto.com/?tab_type=proto&game_type=pt&game_category=pt1&game_year={year}&game_round={r_num}",
            ):
                alt_raw = fetch_via_jina(alt_url, max_chars=600000)
                alt_rows = _extract_mmdd_lines(alt_raw, target_mmdd, domestic_only=domestic_only)
                if alt_rows:
                    _add(alt_rows)
                    break

    return "\n".join(collected[:250]) if collected else ""


def fetch_finished_scores(now_kst: datetime.datetime) -> dict:
    leagues = [("basketball", "nba", "NBA"), ("hockey", "nhl", "NHL")] + SOCCER_LEAGUES + ASIA_LEAGUES
    dates = [
        (now_kst - datetime.timedelta(days=2)).strftime("%Y%m%d"),
        (now_kst - datetime.timedelta(days=1)).strftime("%Y%m%d"),
        now_kst.strftime("%Y%m%d"),
    ]
    completed_map = {}
    for sport, league, label in leagues:
        for d in dates:
            url = f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/scoreboard?dates={d}"
            try:
                r = requests.get(url, timeout=12)
                if not r.ok:
                    continue
                for ev in r.json().get("events", []):
                    ev_id = str(ev.get("id", ""))
                    if not ev_id or ev_id in completed_map:
                        continue
                    status = ev.get("status", {}).get("type", {}).get("completed", False)
                    if not status:
                        continue
                    comp = (ev.get("competitions") or [{}])[0]
                    competitors = comp.get("competitors", [])
                    home = next((c for c in competitors if c.get("homeAway") == "home"), {})
                    away = next((c for c in competitors if c.get("homeAway") == "away"), {})
                    h_name = home.get("team", {}).get("displayName", "")
                    a_name = away.get("team", {}).get("displayName", "")
                    h_score = home.get("score", "")
                    a_score = away.get("score", "")
                    completed_map[ev_id] = f"[{label}] {h_name}(홈) {h_score} : {a_score} {a_name}(원정)"
            except Exception:
                continue
    return completed_map


def raw_gemini_call(sys_inst: str, prompt: str) -> str:
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is missing")
    client = genai.Client(api_key=GEMINI_API_KEY)
    last_err = None
    for round_idx in range(1, 4):
        for model_name in MODELS:
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=sys_inst,
                        temperature=0.25,
                    ),
                )
                if response and response.text:
                    return clean_telegram_text(response.text)
            except Exception as e:
                last_err = e
                print(f"Round {round_idx} | Model {model_name} failed: {e}", flush=True)
                time.sleep(3 * round_idx)
    print(f"All models failed. Last error: {last_err}", flush=True)
    return ""


def call_gemini_matches(title: str, guide: str, data_block: str) -> str:
    now_kst_str = datetime.datetime.now(KST).strftime("%Y년 %m월 %d일 %H:%M KST")
    cur_yr = datetime.datetime.now(KST).year
    season_label = f"{cur_yr}-{str(cur_yr + 1)[2:]} 시즌" if datetime.datetime.now(KST).month >= 8 else f"{cur_yr - 1}-{str(cur_yr)[2:]} 시즌"
    sys_inst = (
        f"당신은 최상위 1% 프로 스포츠 베팅 퀀트·애널리스트입니다. 현재 기준 시각은 [{now_kst_str}] ({season_label})입니다. "
        "반드시 100% 한국어로만 작성하고 영어 문장이나 영어 약어 팀명(HOU, MIA 등)을 절대 쓰지 마세요. "
        "마크다운 기호(*, **, #)와 빨간색 이모지(🔴, 🟥)를 절대 사용하지 마세요. "
        "절대로 [경기 데이터]에 없는 가상의 경기나 다른 날짜의 경기를 지어내지 마세요. "
        f"[🚨 작년/과거 시즌 기억 절대 금지]: 당신의 사전 학습 기억 속 작년(과거 시즌) 승패·순위·최근 5경기·선수 로스터를 절대로 가져다 쓰지 마세요! "
        f"모든 시즌기록·최근 5경기·득실·상대전적은 오직 아래 [경기 데이터]에 실제로 들어온 최신 {season_label} 수치와 뉴스만 정확히 인용하세요. "
        "[🚨 과거 시즌 승패 날조 절대 금지 + '미제공' 금지 — 데이터에 있는 2026-27 승패·순위 숫자만 그대로 복사]: 출력문에 '미제공', '최신 기록 미제공', '미표기', '정보 없음' 같은 빈칸 문구를 절대 쓰지 마세요! "
        "특정 세부 항목(예: H2H 과거 전적이나 오프닝 배당)이 별도로 없을 때는 없는 숫자를 지어내지 말고, 대신 제공된 올 시즌 공수 지표·홈/원정 성적·전술 상성·프로토 배당 흐름 등 실제 데이터로 해당 칸을 알차고 자연스럽게 채우세요."
    )
    rules = """
1) [경기 데이터]에 포함된 실제 경기들만 분석하세요. 텔레그램용이므로 *, **, #, --- 같은 마크다운 기호와 빨간색 이모지(🔴, 🟥)는 절대 쓰지 마세요.
2) 모든 팀명·선수명은 100% 한국어로 적고 (홈)/(원정)과 한국시간(KST)을 표시하세요.
3) [🎯 적중률 최우선 · 프로 애널리스트 실전 수칙]:
- [배당 욕심 버리고 적중률 1순위]: 2배 넘는 무리한 역배·마핸 도박을 금지합니다! **프로토 1.31~1.72배 사이의 고확률 안전 구간(확실한 정배 일반승 🟢 / +1.0·+1.5 플핸 🟣 / 지표 일치 언오버 🟡)**으로 적중률을 극대화하세요. (1.30배 이하 극저배당 일반승은 제외)
- [적정 선별 비율]: 배치 경기 중 **약 50~70%(2~3경기)**는 가장 적중률 높은 최선 픽으로 추천하고, 진짜 50:50 혼전이나 피나클 역행(정배 상승↑) 함정 **1~2경기만** 본문 생략 후 맨 아래 '⚪ 금일 패스: 홈팀 vs 원정팀 (사유)' 1줄로 빼세요. (전부 패스 금지, 억지 난사 금지!)
- [축구 고적중 규칙]: ① **-1.0 이상 마핸 원칙적 금지** (1골 차 승리에 무너짐). ② **일반승(🟢)**은 오직 [피나클 Shin 공정승률 62%+ & 확정선발 주전 이상 없음 & 프로토 1.31배+]일 때만 선택! ③ 피나클 승률 52~61% 구간이거나 Dixon-Coles 무승부 확률 25%+ 경기는 무리한 일반승 대신 **[+1.0 플핸 🟣]**(무승부 방어) 또는 **[Understat xG·유효슈팅 일치 언오버 🟡]**로 우회하세요.
- [NBA 고적중 규칙]: ① **-5.5 이상 마핸 금지** (막판 파울·가비지타임 변동성 차단). ② 피나클 역행 절대 금지! 피나클 Shin 62%+ & 1.31배+ **[일반승 🟢]**과 상대 B2B·4일3경기·고지대 원정 피로 매치업을 1순위로 잡으세요. ③ 언오버는 피나클 스팀(🔥하락)과 최근 5경기 실제 득점 페이스·핵심 득점원 결장이 일치할 때만 선택(습관적 언더 금지).
- [NHL 고적중 규칙]: ① **-1.5 마핸 절대 금지**. ② **주전 골리(SV%/GAA) 확정 + 피나클 Shin 60%+ 하락 흐름** 일치 시 [일반승 🟢], 1골 차 접전 예상 경기는 NHL 최고 적중률 시장인 **[+1.5 플핸 🟣]** 또는 지표 일치 **[언오버 🟡]**로 공략하세요(백업 골리·다실점 3.3+ 팀 습관적 언더 금지).
- [국내경기(KBL·WKBL·V리그) 고적중 규칙]: ① 프로토 정배인데 배당이 상승(↑) 중이면 현장 악재 신호이므로 정배 일반승·마핸 절대 금지(언더독 +핸디·언오버·패스). ② KBL/WKBL **-6.5 이상 마핸·연전 팀 마핸 금지**, V리그 **5세트 혈투 직후 3일 이내 팀 -1.5 세트핸디 금지**. 배당 하락(↓) 일치 경기만 엄선하세요.
- [조잡한 글 금지 — 프로 리포트 작성법]: '공격력이 좋다', '홈에서 강하다' 같은 뻔한 빈말과 [분석표] 숫자 단순 반복을 절대 금지합니다! 반드시 **실제 확정 선발/결장 선수·골리 이름, 구체적 수치(xG·슈팅·SAT%·GAA·휴식일·피나클 배당 변화), 전술 상성(왜 이 팀이 저 팀을 뚫거나 막는지)**을 콕 집어 전문가 리포트처럼 깊이 있고 깔끔하게 쓰세요.

4) 아래 [프로 애널리스트 깔끔 양식]을 100% 그대로 지키세요 (중복 항목·지저분한 1/2/3순위 나열 금지):

[종목 | 한국시간] 홈팀(홈) vs 원정팀(원정)
[분석표]
구분     | 홈팀        | 원정팀
순위전적 | (순위/승무패)| (순위/승무패)
최근5전  | (최근5경기) | (최근5경기)
득실지표 | (득실/핵심) | (득실/핵심)
일정체력 | (휴식/연전) | (휴식/연전)
배당공정 | (프로토/Shin)| (프로토/Shin)
[/분석표]
🔍 전력·전술 매치업: 실제 확정 선발·부상 결장자·선발 골리 이름을 명시하고, 양 팀 공수 전술 상성(예: 압박·역습·외곽/페인트존·파워플레이·xG/SAT% 격차)과 체력·동기부여 차이를 전문가 시각으로 깊이 있게 3~4문장 분석
🏦 오즈메이커·배당: 피나클 오프닝→현재 배당 변화(스팀유입↓/역행↑)·Shin 공정승률(%)·베트맨 프로토 배당 및 기대값(EV%)을 근거로 오즈메이커가 이 경기를 어떻게 보고 있는지 2문장 해석
🎯 승부 시나리오: 초반 전개 → 핵심 승부처 → 예상 스코어(축구는 Dixon-Coles 예상스코어 Top3 인용)와 가장 주의할 반전 변수 1가지를 짚은 뒤, 일반승·핸디캡·언오버 중 왜 아래 최종 픽이 가장 적중 확률이 높은지 3~4문장 논리적 결론
🌿 최종 추천픽: [⭐ S급 주력] 또는 [A급 엄선] + [🔥2유닛 강승부 / ✅1유닛 기본 / 💧0.5유닛 소액] + 가장 확실한 픽 1개 + 프로토 배당 + (적중확률 OO%) + 배지(🟢/🟡/🟣)
└ 안전 대안: (보조로 묶기 좋은 안전 픽 1줄, 없으면 생략)

5) 주의: 이 메시지 안에 조합은 넣지 마세요 (2경기 이상 추천픽이 나오면 마지막에 별도 조합 메시지로 발송합니다).
"""
    prompt = f"[현재 기준 날짜: {now_kst_str} | 적용 시즌: {season_label} — 과거 시즌 기억 사용 절대 금지!]\n{title}\n{guide}\n\n{rules}\n\n[경기 데이터]\n{data_block}"
    res = raw_gemini_call(sys_inst, prompt)
    if res:
        return res
    return f"{title}\n(일시적 AI 서버 혼잡으로 실시간 수집된 경기 및 배당 원본을 먼저 전달합니다)\n\n{data_block}"


def call_gemini_combos(title: str, combo_rules: str, picks_context: str) -> str:
    sys_inst = (
        "당신은 적중률 최우선 스포츠 베팅 조합 전문 퀀트입니다. "
        "인사말이나 자기소개 없이 바로 제목과 조합만 출력하세요. "
        "반드시 제공된 [최종 추천픽 목록] 안에서만 1.31배 이상 최상위 확신 경기를 골라 조합하세요. "
        "100% 한국어로 작성하고 마크다운 기호(*, **, #)와 빨간색 이모지(🔴, 🟥)는 절대 쓰지 마세요."
    )
    prompt = (
        f"{title}\n\n"
        f"[조합 구성 필수 규칙]\n{combo_rules}\n\n"
        "각 조합 형식:\n"
        "① 조합 이름\n"
        "- 1폴더: 경기명 | 추천픽 (배지)\n"
        "- 2폴더: 경기명 | 추천픽 (배지)\n"
        "(3폴더 조합이면 - 3폴더 추가)\n"
        "• 조합 포인트: 선정 이유 1~2줄\n\n"
        f"[최종 추천픽 목록]\n{picks_context}"
    )
    return raw_gemini_call(sys_inst, prompt)


def extract_picks_summary(analysis_text: str) -> str:
    blocks = []
    cur_match = ""
    cur_line = ""
    for raw_ln in analysis_text.splitlines():
        ln = raw_ln.strip()
        if "vs" in ln and ln.startswith("["):
            cur_match = ln
            cur_line = ""
        elif "라인/배당" in ln or ln.startswith(("• 배당", "💰 배당")):
            cur_line = ln
        elif "최종 추천픽" in ln:
            if "관망" in ln or "패스" in ln:
                cur_match = ""
                continue
            part = [p for p in (cur_match, cur_line, ln) if p]
            if part:
                blocks.append("\n".join(part))
            cur_match = ""
    return "\n\n".join(blocks)


def _count_wl_from_graded(text: str) -> tuple[int, int]:
    w_cnt, l_cnt = 0, 0
    for ln in (text or "").splitlines():
        if "->" in ln or "→" in ln or ln.strip().startswith("•"):
            if "적중⭕" in ln:
                w_cnt += 1
            elif "낙첨❌" in ln:
                l_cnt += 1
    if w_cnt == 0 and l_cnt == 0:
        w_cnt = text.count("적중⭕")
        l_cnt = text.count("낙첨❌")
    return w_cnt, l_cnt


def grade_finished_batches(now_kst: datetime.datetime, chat_id: str) -> None:
    # 하루 3회 통합 채점 (지연 시에도 누락 없도록 07~08시 / 15~16시 / 23시 창 적용, 중복 방지로 각 1통씩만 발송):
    # 07시: 해외축구 | 15시: 아침(NBA·NHL) | 23시: 저녁·국내 + 하루 전체 통합 총결산
    hour = now_kst.hour
    if hour in (7, 8):
        slot_key, slot_title = "07시", "07:00 해외축구 통합 채점"
    elif hour in (15, 16):
        slot_key, slot_title = "15시", "15:00 아침경기(NBA·NHL) 통합 채점"
    elif hour == 23:
        slot_key, slot_title = "23시", "23:00 저녁·국내경기 통합 채점"
    else:
        return

    history = load_history()
    today_str = now_kst.strftime("%Y-%m-%d")

    tally = None
    for x in history:
        if isinstance(x, dict) and x.get("meta") == "daily_tally" and x.get("date") == today_str:
            tally = x
            break
    if tally is None:
        tally = {"meta": "daily_tally", "date": today_str, "slots": {}, "summary_sent": False}
        history.append(tally)

    pending_items = [
        item for item in history
        if isinstance(item, dict) and item.get("status") == "pending" and item.get("picks_text")
    ]

    ready_items = []
    completed_map = {}
    matched_score_lines = []
    if pending_items:
        completed_map = fetch_finished_scores(now_kst)
        for item in pending_items:
            slot = item.get("slot", "")
            dt = item.get("date", "")
            eids = [str(e) for e in item.get("event_ids", [])]

            if slot_key == "07시":
                if "해외축구" not in slot and dt >= today_str:
                    continue
                if eids and not (any(eid in completed_map for eid in eids) or dt < today_str):
                    continue
                ready_items.append(item)
            elif slot_key == "15시":
                if ("국내" in slot or "아시아" in slot) and dt >= today_str:
                    continue
                if eids and not (any(eid in completed_map for eid in eids) or dt < today_str):
                    continue
                ready_items.append(item)
            else:
                if eids and not (any(eid in completed_map for eid in eids) or dt < today_str):
                    continue
                ready_items.append(item)

        # Prioritize exact matched event_ids at the VERY TOP so they are NEVER truncated
        seen_eids = set()
        for item in ready_items:
            for eid in item.get("event_ids", []):
                es = str(eid)
                if es in completed_map and es not in seen_eids:
                    matched_score_lines.append(completed_map[es])
                    seen_eids.add(es)

    graded = ""
    if ready_items:
        yest_kst = now_kst - datetime.timedelta(days=1)
        wt_y = fetch_wisetoto_by_mmdd(f"{yest_kst.month:02d}.{yest_kst.day:02d}")
        wt_t_dom = fetch_wisetoto_by_mmdd(f"{now_kst.month:02d}.{now_kst.day:02d}", domestic_only=True)
        wt_t = fetch_wisetoto_by_mmdd(f"{now_kst.month:02d}.{now_kst.day:02d}")
        news_kr = fetch_google_news_rss(f"{now_kst.month}월 {now_kst.day}일 프로농구 프로배구 아챔 경기 결과", max_items=12)
        other_scores = [v for k, v in completed_map.items() if k not in {str(e) for it in ready_items for e in it.get("event_ids", [])}]

        combined_picks_blocks = [
            f"=== [{item.get('date', '')} | {item.get('slot', '')}] ===\n{item['picks_text']}"
            for item in ready_items
        ]
        all_picks_text = "\n\n".join(combined_picks_blocks)
        dom_live_res = fetch_domestic_standings(all_picks_text) if slot_key == "23시" else ""
        all_scores_text = (
            "[우리 추천픽 매칭 종료 경기 최종 스코어 (최우선)]\n"
            + ("\n".join(matched_score_lines) if matched_score_lines else "아래 전체 스코어/와이즈토토 참조")
            + "\n\n[기타 ESPN 종료 경기 스코어]\n" + ("\n".join(other_scores[:150]) if other_scores else "없음")
            + (f"\n\n[와이즈토토 오늘 국내·아시아 결과]\n{wt_t_dom[:25000]}" if wt_t_dom else "")
            + (f"\n\n[Livesport 국내·아시아 최신 경기 결과]\n{dom_live_res[:12000]}" if dom_live_res else "")
            + f"\n\n[와이즈토토 오늘 전체 결과(후반부)]\n{wt_t[-20000:]}"
            + f"\n\n[와이즈토토 어제 결과]\n{wt_y[-15000:]}"
            + f"\n\n[국내·아시아 결과 뉴스]\n{news_kr}"
        )

        sys_inst = (
            "당신은 스포츠 경기 결과 통합 채점관입니다. "
            "제공된 [종료된 경기 최종 스코어]와 [이전 추천픽 목록]을 대조하여 종료된 경기를 종목별로 깔끔하게 묶어 단 1통으로 채점하세요. "
            "마크다운 기호(*, **, #)와 빨간색 이모지(🔴, 🟥)는 절대 쓰지 마세요."
        )
        prompt = (
            f"아래 대기 중인 추천픽을 [종료된 경기 최종 스코어]와 대조해 [{slot_title}]으로 한꺼번에 채점해 줘.\n"
            "[⚠️ 채점 필수 수학 검산 규칙 — 오채점 절대 금지!]\n"
            "1) 반드시 [홈팀 점수 : 원정팀 점수] 순서를 정확히 확인하고 절대 뒤집지 마세요.\n"
            "2) 핸디캡(마핸/플핸) 계산: (픽한 팀의 실제 점수/세트 + 핸디캡) > 상대팀 실제 점수/세트 일 때만 적중⭕!\n"
            "   - 배구 +1.5 플핸 예시: 픽한 팀이 1:3 패배 → 1 + 1.5 = 2.5 < 3 이므로 반드시 낙첨❌! (최소 2:3 이상이어야 적중)\n"
            "   - 배구 -1.5 마핸 예시: 픽한 팀이 3:2 승리 → 3 - 1.5 = 1.5 < 2 이므로 반드시 낙첨❌! (3:0 또는 3:1이어야 적중)\n"
            "   - 축구 ±1.0 핸디캡(승부식 3방향): 핸디 적용 후 동점이면 핸디 무승부이므로 핸디 승/패 픽은 낙첨❌!\n"
            "3) 언오버 계산: 양 팀 합산 점수 > 기준점이면 오버 적중, < 기준점이면 언더 적중.\n"
            "4) 맨 마지막 총 전적은 위 본문에 적은 적중⭕ 개수와 낙첨❌ 개수를 정확히 다시 세어 100% 일치시키세요.\n\n"
            "양식:\n"
            f"📊 [{today_str} {slot_title}]\n"
            "(반드시 ⚽ 축구 -> 🏀 농구 -> 🏒 하키 -> 🏐 배구 순서로 종목별 구분 표시)\n"
            "• 홈팀 vs 원정팀 (홈점수:원정점수) | 추천픽 -> 적중⭕ 또는 낙첨❌\n"
            "맨 마지막 줄에 해당 시간대 전적과 적중률(예: 📌 시간대 전적: 4적중 1낙첨 · 적중률 80.0%)을 요약해 줘.\n"
            "아직 진행 중이거나 결과가 확인되지 않은 경기는 억지로 채점하지 말고 제외하며, 확인된 결과가 하나도 없으면 'NONE'이라고만 답해 줘.\n\n"
            f"[이전 추천픽 목록]\n{all_picks_text}\n\n"
            f"[종료된 경기 최종 스코어]\n{all_scores_text}"
        )

        graded = raw_gemini_call(sys_inst, prompt)
        if graded and graded.strip() != "NONE" and ("적중⭕" in graded or "낙첨❌" in graded):
            w_cnt, l_cnt = _count_wl_from_graded(graded)
            prev = tally["slots"].get(slot_key, {"w": 0, "l": 0})
            tally["slots"][slot_key] = {"w": prev.get("w", 0) + w_cnt, "l": prev.get("l", 0) + l_cnt}
            for item in ready_items:
                item["status"] = "graded"

            if slot_key != "23시":
                send_telegram_message(graded, chat_id, use_html=True)
                save_history(history)
                return
        elif slot_key != "23시":
            return
    elif slot_key != "23시":
        return

    # 23시: 저녁·국내 채점 + 하루 전체(07시 해외축구 + 15시 NBA·NHL + 23시 저녁·국내) 통합 전적 1통 발송
    has_graded = bool(graded and graded.strip() != "NONE" and ("적중⭕" in graded or "낙첨❌" in graded))
    if slot_key == "23시":
        lines = []
        if has_graded:
            lines.append(graded)
        if not tally.get("summary_sent") and tally.get("slots"):
            slots_data = tally["slots"]
            total_w = sum(v.get("w", 0) for v in slots_data.values())
            total_l = sum(v.get("l", 0) for v in slots_data.values())
            total_g = total_w + total_l
            if total_g > 0:
                rate = (total_w / total_g) * 100.0
                if lines:
                    lines.append("")
                lines.append(f"🏆 [{today_str} 하루 전체 모든 경기 통합 전적]")
                for k, lbl in (("07시", "⚽ 07시 해외축구"), ("15시", "🏀🏒 15시 아침(NBA·NHL)"), ("23시", "🏟️ 23시 저녁·국내")):
                    if k in slots_data:
                        sw, sl = slots_data[k].get("w", 0), slots_data[k].get("l", 0)
                        sg = sw + sl
                        sr = (sw / sg * 100.0) if sg > 0 else 0.0
                        lines.append(f"• {lbl}: {sw}적중 {sl}낙첨 ({sr:.1f}%)")
                lines.append(f"🔥 오늘 하루 총합: {total_w}적중 {total_l}낙첨 · 전체 적중률 {rate:.1f}%")
                tally["summary_sent"] = True
        if lines:
            send_telegram_message("\n".join(lines), chat_id, use_html=True)
            save_history(history)
        elif ready_items:
            save_history(history)


def fetch_nba_quant_projection(events: list) -> str:
    """Compute home/away split efficiency, hot/cold L10 streak, and expected margin/total from ESPN NBA standings."""
    _nk = datetime.datetime.now(KST)
    _nba_s = _nk.year + 1 if _nk.month >= 8 else _nk.year
    url = f"https://site.api.espn.com/apis/v2/sports/basketball/nba/standings?season={_nba_s}"
    try:
        r = requests.get(url, timeout=12)
        if not r.ok:
            return ""
        data = r.json()
        team_stats = {}
        for grp in data.get("children", []):
            for ent in (grp.get("standings", {}) or {}).get("entries", []):
                tname = (ent.get("team", {}) or {}).get("displayName", "")
                if not tname:
                    continue
                st_val = {}
                st_disp = {}
                for s in ent.get("stats", []):
                    nm = s.get("name", "")
                    st_val[nm] = s.get("value")
                    st_disp[nm] = s.get("displayValue", "")
                ppg = st_val.get("avgPointsFor")
                oppg = st_val.get("avgPointsAgainst")
                win_pct = st_val.get("winPercent") or 0.5
                if ppg is not None and oppg is not None:
                    l10_str = st_disp.get("Last Ten Games", "")
                    l10_pct = float(win_pct)
                    m_l10 = re.match(r"(\d+)-(\d+)", l10_str)
                    if m_l10:
                        w10, l10 = int(m_l10.group(1)), int(m_l10.group(2))
                        if w10 + l10 > 0:
                            l10_pct = w10 / (w10 + l10)
                    delta = l10_pct - float(win_pct)
                    streak_tag = "🔥상승세" if delta >= 0.15 else ("🧊침체기" if delta <= -0.15 else "보통")
                    team_stats[tname] = {
                        "ppg": float(ppg),
                        "oppg": float(oppg),
                        "home_rec": st_disp.get("Home", ""),
                        "road_rec": st_disp.get("Road", ""),
                        "l10": l10_str,
                        "streak_tag": streak_tag,
                    }

        if not team_stats:
            return ""

        league_avg_ppg = sum(v["ppg"] for v in team_stats.values()) / len(team_stats)
        lines = []
        for ev in events:
            h, a = ev["home"], ev["away"]
            hs = team_stats.get(h)
            as_ = team_stats.get(a)
            if not hs or not as_:
                continue
            h_proj = (hs["ppg"] + as_["oppg"]) / 2.0 + 1.1
            a_proj = (as_["ppg"] + hs["oppg"]) / 2.0 - 1.1
            tot_proj = round(h_proj + a_proj, 1)
            margin_proj = round(h_proj - a_proj, 1)
            lines.append(
                f"- {h}(홈 {hs['home_rec']}, L10 {hs['l10']} {hs['streak_tag']}, 득{hs['ppg']:.1f}/실{hs['oppg']:.1f}) vs "
                f"{a}(원정 {as_['road_rec']}, L10 {as_['l10']} {as_['streak_tag']}, 득{as_['ppg']:.1f}/실{as_['oppg']:.1f}) "
                f"=> 모델 예상: {h_proj:.1f} : {a_proj:.1f} (예상합계 {tot_proj}점, 예상마진 홈 {margin_proj:+.1f}점 | 리그평균 {league_avg_ppg*2:.1f})"
            )
        return "\n".join(lines)
    except Exception:
        return ""


def fetch_nba_schedule_density_and_altitude(now_kst: datetime.datetime, events: list) -> str:
    """Detect B2B, 3-in-4, 4-in-6 schedule fatigue and Denver/Utah high-altitude road trips."""
    playing_teams = {e["home"] for e in events} | {e["away"] for e in events}
    if not playing_teams:
        return ""

    played_days = {t: [] for t in playing_teams}
    # Check past 6 days of ESPN NBA scoreboards
    for d_ago in range(1, 7):
        dt_str = (now_kst - datetime.timedelta(days=d_ago)).strftime("%Y%m%d")
        url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={dt_str}"
        try:
            r = requests.get(url, timeout=8)
            if not r.ok:
                continue
            for ev in r.json().get("events", []):
                comp = (ev.get("competitions") or [{}])[0]
                for c in comp.get("competitors", []):
                    tname = (c.get("team", {}) or {}).get("displayName", "")
                    if tname in played_days:
                        played_days[tname].append(d_ago)
        except Exception:
            continue

    lines = []
    for ev in events:
        h, a = ev["home"], ev["away"]
        alt_flag = " | 🏔️고지대 원정 체력주의(덴버/유타)" if any(k in h for k in ("Denver", "Nuggets", "Utah", "Jazz")) else ""
        parts = []
        for role, team in (("홈", h), ("원정", a)):
            days = sorted(set(played_days.get(team, [])))
            b2b = 1 in days
            cnt_3d = sum(1 for d in days if d <= 3)  # + today = in 4 days
            cnt_5d = sum(1 for d in days if d <= 5)  # + today = in 6 days
            rest = (days[0] - 1) if days else 3
            flags = []
            if b2b:
                flags.append("B2B연전⚠️")
            if cnt_3d >= 2:
                flags.append("4일3경기⚠️")
            if cnt_5d >= 3:
                flags.append("6일4경기🚨")
            flag_str = ", ".join(flags) if flags else f"휴식 {rest}일(양호)"
            parts.append(f"{team}({role}: {flag_str})")
        lines.append(f"- {' vs '.join(parts)}{alt_flag}")
    return "\n".join(lines)




def fetch_nba_com_advanced(playing_teams: set) -> str:
    """Fetch official NBA.com Advanced Team Stats (Pace, ORtg, DRtg, NetRtg, TS%) with zero API key."""
    if not playing_teams:
        return ""
    now_k = datetime.datetime.now(KST)
    s_yr = now_k.year if now_k.month >= 8 else now_k.year - 1
    season_str = f"{s_yr}-{str(s_yr + 1)[2:]}"
    url = "https://stats.nba.com/stats/leaguedashteamstats"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Referer": "https://www.nba.com/",
        "Origin": "https://www.nba.com",
        "Accept": "application/json, text/plain, */*",
        "x-nba-stats-origin": "stats",
        "x-nba-stats-token": "true",
    }
    params = {
        "MeasureType": "Advanced",
        "PerMode": "PerGame",
        "PlusMinus": "N",
        "PaceAdjust": "N",
        "Rank": "N",
        "LeagueID": "00",
        "Season": season_str,
        "SeasonType": "Regular Season",
        "PORound": "0",
        "Outcome": "",
        "Location": "",
        "Month": "0",
        "SeasonSegment": "",
        "DateFrom": "",
        "DateTo": "",
        "OpponentTeamID": "0",
        "VsConference": "",
        "VsDivision": "",
        "GameSegment": "",
        "Period": "0",
        "ShotClockRange": "",
        "LastNGames": "0",
        "GameScope": "",
        "PlayerExperience": "",
        "PlayerPosition": "",
        "StarterBench": "",
        "TwoWay": "0",
        "GameSubtype": "",
    }
    try:
        r = requests.get(url, headers=headers, params=params, timeout=10)
        if not r.ok:
            return ""
        rs = (r.json().get("resultSets") or [{}])[0]
        hdrs = rs.get("headers") or []
        rows = rs.get("rowSet") or []
        if not hdrs or not rows:
            return ""
        idx = {h: i for i, h in enumerate(hdrs)}
        low_teams = {t.lower() for t in playing_teams}
        lines = []
        for row in rows:
            t_name = str(row[idx["TEAM_NAME"]])
            tl = t_name.lower()
            if not any(lt in tl or tl in lt or any(w in tl for w in lt.split() if len(w) >= 4) for lt in low_teams):
                continue
            pace = round(float(row[idx["PACE"]]), 1)
            ortg = round(float(row[idx["OFF_RATING"]]), 1)
            drtg = round(float(row[idx["DEF_RATING"]]), 1)
            nrtg = round(float(row[idx["NET_RATING"]]), 1)
            ts = round(float(row[idx["TS_PCT"]]) * 100.0, 1)
            lines.append(f"- {t_name}: Pace {pace} | ORtg {ortg} / DRtg {drtg} (Net {nrtg:+.1f}) | TS% {ts}%")
        if lines:
            return "[NBA.com 공식 고급 지표 (템포 Pace · 공격/수비 효율 ORtg/DRtg · NetRtg)]\n" + "\n".join(lines)
    except Exception as e:
        print(f"NBA.com advanced error: {e}", flush=True)
    return ""


def process_upcoming_nba(now_kst: datetime.datetime, win_start: datetime.datetime, win_end: datetime.datetime, chat_id: str) -> None:
    history = load_history()
    sent_ids = get_sent_event_ids(history)
    events = fetch_upcoming_espn_events("basketball", "nba", "NBA", win_start, win_end, sent_ids)
    if not events:
        return

    eids = [e["id"] for e in events]
    kickoff_str = events[0]["dt_kst"].strftime("%H:%M")
    date_str = now_kst.strftime("%Y-%m-%d")

    wisetoto = fetch_wisetoto_by_mmdd(f"{now_kst.month:02d}.{now_kst.day:02d}")
    sgo = fetch_sportsgameodds("NBA", win_start - datetime.timedelta(minutes=30), win_end + datetime.timedelta(minutes=30))
    standings = fetch_espn_standings("basketball", "nba")
    nba_refs = fetch_nba_referees()

    remaining_budget = max(0, SPORT_DAILY_CAPS["NBA"] - count_today_picks(history, date_str, "NBA"))
    if remaining_budget <= 0:
        print(f"[NBA-Sniper] NBA daily cap ({SPORT_DAILY_CAPS['NBA']}) reached — skipping.", flush=True)
        return
    nba_max_picks = min(4, remaining_budget)
    events, dropped_evs = pre_filter_sniper_events(events, sgo, max_candidates=4)
    chunk_size = 3
    total_chunks = (len(events) + chunk_size - 1) // chunk_size
    all_picks_blocks = []

    for idx in range(total_chunks):
        chunk_evs = events[idx * chunk_size : (idx + 1) * chunk_size]
        teams = {e["home"] for e in chunk_evs} | {e["away"] for e in chunk_evs}
        inj = fetch_espn_nba_injuries(teams)
        b2b = fetch_fatigue_b2b("basketball", "nba", now_kst, teams)
        sched_density = fetch_nba_schedule_density_and_altitude(now_kst, chunk_evs)
        match_details = fetch_espn_match_details("basketball", "nba", chunk_evs)
        roto_inj = fetch_rotowire_nba_injuries(teams)
        nba_proj = fetch_nba_quant_projection(chunk_evs)
        nba_adv = fetch_nba_com_advanced(teams)

        data_block = f"[경기 시작 약 1시간 전 NBA 대상 경기 ({idx + 1}/{total_chunks})]\n" + "\n".join(e["line"] for e in chunk_evs)
        if wisetoto:
            data_block += f"\n\n[베트맨 프로토 승부식 공식 배당표 - 최우선 기준]\n{wisetoto}"
        if sgo:
            data_block += f"\n\n[SportsGameOdds 피나클/해외 배당 & 샤프 배당 하락 흐름]\n{sgo}"
        if nba_proj:
            data_block += f"\n\n[NBA 자체 퀀트 모델 예상 스코어·합계·마진 (언오버 기준점 대조 필수)]\n{nba_proj}"
        if nba_adv:
            data_block += f"\n\n{nba_adv}"
        if inj:
            data_block += f"\n\n[경기 1시간 전 ESPN NBA 공식 부상자 명단]\n{inj}"
        if roto_inj:
            data_block += f"\n\n[RotoWire 실시간 NBA 부상/결장 교차 검증]\n{roto_inj}"
        if sched_density:
            data_block += f"\n\n[NBA 누적 일정 피로도(B2B·4일3경기·6일4경기) & 고지대 원정 경고]\n{sched_density}"
        elif b2b:
            data_block += f"\n\n[NBA 팀별 백투백(B2B) 및 휴식일 피로도]\n{b2b}"
        if standings:
            data_block += f"\n\n[NBA 팀별 시즌·홈/원정·최근10·득실차 지표]\n{standings}"
        if match_details:
            data_block += f"\n\n[경기별 최근 폼·상대전적(H2H)·부상 세부 리포트]\n{match_details}"
        if nba_refs:
            data_block += f"\n\n[NBA 오늘의 공식 심판 배정 (언오버·파울 성향 참고)]\n{nba_refs}"

        part_tag = f" ({idx + 1}/{total_chunks}부)" if total_chunks > 1 else ""
        title = f"⏰🏀 [{date_str} {kickoff_str} NBA{part_tag}] 1시간 전 스나이퍼 정밀 분석"
        res = call_gemini_matches(
            title,
            f"NBA 고적중 균형 모드: 패스를 남발하지 말고 이번 배치에서 적중확률 60%+ 최선 픽 최대 {nba_max_picks}경기를 정상 추천하세요(진짜 역행 함정·50:50 1경기 정도만 패스). 피나클 Shin 58%+ 일반승을 우선하고, 접전은 언오버·플핸으로 공략(-8.5+ 대량 마핸 금지)!",
            data_block,
        )
        send_telegram_message(res, chat_id, use_html=True)
        ps = extract_picks_summary(res)
        if ps:
            all_picks_blocks.append(ps)
        if idx + 1 < total_chunks:
            time.sleep(3)

    picks_sum = "\n\n".join(all_picks_blocks)
    history = load_history()
    history.append(
        {
            "date": date_str,
            "slot": f"NBA({kickoff_str})",
            "status": "pending" if picks_sum else "empty",
            "event_ids": eids,
            "picks_text": picks_sum,
        }
    )
    save_history(history)

    pick_count = picks_sum.count("최종 추천픽")
    if pick_count >= 2:
        time.sleep(4)
        combo_rules = (
            "반드시 아래 NBA 조합을 적중률 최우선(1.31배 이상)으로 구성해 줘:\n"
            "① NBA 최정예 주력 2폴더 (가장 확실한 ⭐ S급 2경기)\n"
            + ("② NBA 밸류 3폴더 (1.31배 이상 일반승·핸디캡·언오버 균형 조합)" if pick_count >= 3 else "")
        )
        combo_msg = call_gemini_combos(f"🎯 [{date_str} {kickoff_str}] NBA 1시간 전 최종 추천 조합", combo_rules, picks_sum)
        if combo_msg:
            send_telegram_message(combo_msg, chat_id, use_html=True)


def process_upcoming_nhl(now_kst: datetime.datetime, win_start: datetime.datetime, win_end: datetime.datetime, chat_id: str) -> None:
    history = load_history()
    sent_ids = get_sent_event_ids(history)
    events = fetch_upcoming_espn_events("hockey", "nhl", "NHL", win_start, win_end, sent_ids)
    if not events:
        return

    eids = [e["id"] for e in events]
    kickoff_str = events[0]["dt_kst"].strftime("%H:%M")
    date_str = now_kst.strftime("%Y-%m-%d")

    wisetoto = fetch_wisetoto_by_mmdd(f"{now_kst.month:02d}.{now_kst.day:02d}")
    sgo = fetch_sportsgameodds("NHL", win_start - datetime.timedelta(minutes=30), win_end + datetime.timedelta(minutes=30))
    goalie_news = fetch_en_news_rss("NHL confirmed starting goalies today", max_items=10)

    remaining_budget = max(0, SPORT_DAILY_CAPS["NHL"] - count_today_picks(history, date_str, "NHL"))
    if remaining_budget <= 0:
        print(f"[NHL-Sniper] NHL daily cap ({SPORT_DAILY_CAPS['NHL']}) reached — skipping.", flush=True)
        return
    nhl_max_picks = min(4, remaining_budget)
    events, dropped_evs = pre_filter_sniper_events(events, sgo, max_candidates=4)

    chunk_size = 3
    total_chunks = (len(events) + chunk_size - 1) // chunk_size
    all_picks_blocks = []

    for idx in range(total_chunks):
        chunk_evs = events[idx * chunk_size : (idx + 1) * chunk_size]
        chunk_teams = {e["home"] for e in chunk_evs} | {e["away"] for e in chunk_evs}
        nhl_adv = fetch_nhl_official_advanced(chunk_teams)
        moneypuck = fetch_moneypuck_nhl(chunk_teams)
        b2b = fetch_fatigue_b2b("hockey", "nhl", now_kst, chunk_teams)
        nhl_details = fetch_espn_match_details("hockey", "nhl", chunk_evs)

        data_block = f"[경기 시작 약 1시간 전 NHL 대상 경기 ({idx + 1}/{total_chunks})]\n" + "\n".join(e["line"] for e in chunk_evs)
        if wisetoto:
            data_block += f"\n\n[베트맨 프로토 승부식 공식 배당표 - 최우선 기준]\n{wisetoto}"
        if sgo:
            data_block += f"\n\n[SportsGameOdds 피나클/해외 배당 & 샤프 배당 하락 흐름]\n{sgo}"
        if nhl_adv:
            data_block += f"\n\n[NHL 공식 고급 지표 (홈/원정·득실·PP%/PK%·슈팅)]\n{nhl_adv}"
        if moneypuck:
            data_block += f"\n\n{moneypuck}"
        if b2b:
            data_block += f"\n\n[NHL 팀별 백투백(B2B) 및 휴식일 피로도]\n{b2b}"
        if nhl_details:
            data_block += f"\n\n[NHL 경기별 최근 폼·상대전적(H2H)·부상자 세부 리포트]\n{nhl_details}"
        if goalie_news:
            data_block += f"\n\n[경기 1시간 전 NHL 선발 골리 확정 뉴스]\n{goalie_news}"

        part_tag = f" ({idx + 1}/{total_chunks}부)" if total_chunks > 1 else ""
        title = f"⏰🏒 [{date_str} {kickoff_str} NHL{part_tag}] 1시간 전 정밀 분석"
        res = call_gemini_matches(
            title,
            f"NHL 고적중 균형 모드: 패스를 남발하지 말고 이번 배치에서 적중확률 60%+ 최선 픽 최대 {nhl_max_picks}경기를 정상 추천하세요(진짜 엇갈리는 1경기 정도만 패스). 피나클 흐름과 골리·SAT%·PDO를 반영해 일반승·+1.5플핸·언오버를 균형 있게 뽑고 -1.5 마핸은 금지!",
            data_block,
        )
        send_telegram_message(res, chat_id, use_html=True)

        picks_sum = extract_picks_summary(res)
        if picks_sum:
            all_picks_blocks.append(picks_sum)
        if idx + 1 < total_chunks:
            time.sleep(3)

    combined_picks = "\n\n".join(all_picks_blocks)
    history = load_history()
    history.append(
        {
            "date": date_str,
            "slot": f"NHL({kickoff_str})",
            "status": "pending" if combined_picks else "empty",
            "event_ids": eids,
            "picks_text": combined_picks,
        }
    )
    save_history(history)

    pick_count = combined_picks.count("최종 추천픽")
    if pick_count >= 2:
        time.sleep(4)
        combo_rules = (
            "반드시 아래 NHL 통합 조합을 적중률 최우선(1.31배 이상, -1.5 마핸 제외)으로 구성해 줘:\n"
            "① NHL 최정예 주력 2폴더 (피나클 샤프 흐름 + 일반승/6.5언더 최상위 2경기)\n"
            + ("② NHL 밸류 3폴더 (1.31배 이상 일반승·+1.5플핸·언오버 중심 3폴더)" if pick_count >= 3 else "")
        )
        combo_msg = call_gemini_combos(f"🎯 [{date_str} {kickoff_str}] NHL 1시간 전 최종 추천 조합", combo_rules, combined_picks)
        if combo_msg:
            send_telegram_message(combo_msg, chat_id, use_html=True)


def process_upcoming_soccer(now_kst: datetime.datetime, win_start: datetime.datetime, win_end: datetime.datetime, chat_id: str) -> None:
    history = load_history()
    sent_ids = get_sent_event_ids(history)
    events = []
    league_lookup = {}
    for sp, lg, label in SOCCER_LEAGUES:
        evs = fetch_upcoming_espn_events(sp, lg, label, win_start, win_end, sent_ids)
        if evs:
            events.extend(evs)
            league_lookup[label] = (sp, lg)
    if not events:
        return

    kickoff_str = events[0]["dt_kst"].strftime("%H:%M")
    date_str = now_kst.strftime("%Y-%m-%d")

    wisetoto = fetch_wisetoto_by_mmdd(f"{now_kst.month:02d}.{now_kst.day:02d}")
    sgo_parts = []
    sgo_main = fetch_sportsgameodds(
        "EPL,LA_LIGA,IT_SERIE_A,BUNDESLIGA,LIGUE_1,UEFA_CHAMPIONS_LEAGUE,UEFA_EUROPA_LEAGUE",
        win_start - datetime.timedelta(minutes=30),
        win_end + datetime.timedelta(minutes=30),
    )
    if sgo_main:
        sgo_parts.append(sgo_main)
    if any(e["label"] == "컨퍼런스리그" for e in events):
        sgo_conf = fetch_sportsgameodds(
            "UEFA_EUROPA_CONFERENCE_LEAGUE",
            win_start - datetime.timedelta(minutes=30),
            win_end + datetime.timedelta(minutes=30),
        )
        if sgo_conf:
            sgo_parts.append(sgo_conf)
    sgo = "\n".join(sgo_parts)

    # 유로파·컨퍼런스 등 동시 15~20경기 대형 매치데이 누락/출력 잘림 방지:
    # 리그별 분리 + 최대 5경기씩 분할 분석 후 마지막에 통합 최정예 조합 발송
    grouped_by_league = {}
    for ev in events:
        grouped_by_league.setdefault(ev["label"], []).append(ev)

    all_picks_blocks = []
    all_eids = []
    chunk_size = 3

    remaining_budget = max(0, SPORT_DAILY_CAPS["해외축구"] - count_today_picks(history, date_str, "해외축구"))
    if remaining_budget <= 0:
        print(f"[Soccer-Sniper] Soccer daily cap ({SPORT_DAILY_CAPS['해외축구']}) reached — skipping.", flush=True)
        return

    for label, lg_evs in grouped_by_league.items():
        if remaining_budget <= 0:
            break
        sp, lg = league_lookup[label]
        is_high_variance_cup = label in ("유로파리그", "컨퍼런스리그")
        max_cand = 3 if is_high_variance_cup else 4
        lg_max_picks = min(3 if is_high_variance_cup else 4, remaining_budget)
        all_eids.extend([e["id"] for e in lg_evs])  # Mark all seen so dropped coin-flips aren't re-processed
        lg_evs, dropped_soc = pre_filter_sniper_events(lg_evs, sgo, max_candidates=max_cand)
        if dropped_soc:
            print(f"[Soccer-Sniper] {label}: kept top {len(lg_evs)} sharp games, filtered out {len(dropped_soc)} low-edge games", flush=True)
        soc_standings = fetch_espn_standings(sp, lg)
        total_chunks = (len(lg_evs) + chunk_size - 1) // chunk_size

        for idx in range(total_chunks):
            chunk_evs = lg_evs[idx * chunk_size : (idx + 1) * chunk_size]
            chunk_eids = [e["id"] for e in chunk_evs]
            all_eids.extend(chunk_eids)
            matchups = [(e["home"], e["away"]) for e in chunk_evs]
            soc_teams = {e["home"] for e in chunk_evs} | {e["away"] for e in chunk_evs}

            is_cup_lg = label in ("챔피언스리그", "유로파리그", "컨퍼런스리그", "카라바오컵", "코파이탈리아", "코파델레이", "DFB포칼")
            dc_text = fetch_clubelo_and_dixon_coles(now_kst, matchups, is_cup=is_cup_lg)
            xg_text = fetch_understat_xg({label}, soc_teams)
            fd_text = fetch_football_data_stats({label}, soc_teams)
            soc_details = fetch_espn_match_details(sp, lg, chunk_evs)

            data_block = f"[경기 시작 약 1시간 전 {label} 대상 경기 ({idx + 1}/{total_chunks})]\n" + "\n".join(e["line"] for e in chunk_evs)
            if wisetoto:
                data_block += f"\n\n[베트맨 프로토 승부식 공식 배당표 - 최우선 기준]\n{wisetoto}"
            if sgo:
                data_block += f"\n\n[SportsGameOdds 피나클/해외 배당 & 샤프 배당 하락 흐름]\n{sgo}"
            if dc_text:
                data_block += f"\n\n[ClubElo 전력 점수 & Dixon-Coles 통계 모델 확률/기대득점]\n{dc_text}"
            if xg_text:
                data_block += f"\n\n[Understat 유럽 5대 리그 실제 기대득점(xG/xGA) & 거품/저평가 지표]\n{xg_text}"
            if fd_text:
                data_block += f"\n\n[Football-Data 홈/원정 분리 슈팅·유효슈팅·코너킥 지표]\n{fd_text}"
            if soc_standings:
                data_block += f"\n\n[{label} 현재 시즌 실시간 공식 순위표]\n{soc_standings}"
            if soc_details:
                data_block += f"\n\n[경기 1시간 전 확정 선발 라인업·최근 5경기 폼·상대전적(H2H)]\n{soc_details}"

            part_tag = f" ({idx + 1}/{total_chunks}부)" if total_chunks > 1 else ""
            title = f"⏰⚽ [{date_str} {kickoff_str} {label}{part_tag}] 1시간 전 정밀 분석"
            res = call_gemini_matches(
                title,
                f"고적중 균형 모드 ({label}): 패스를 남발하지 말고 이번 배치 경기의 60~75% 이상(최대 {lg_max_picks}경기)은 일반승(🟢)·언오버(🟡)·+1.0 플핸(🟣) 중 가장 안전한 픽으로 정상 추천하세요! 일반승이 애매하면 패스 전에 언오버·+1.0 플핸을 먼저 검토하고, 진짜 답 없는 1~2경기만 ⚪ 패스 처리하세요.",
                data_block,
            )
            send_telegram_message(res, chat_id, use_html=True)

            picks_sum = extract_picks_summary(res)
            if picks_sum:
                all_picks_blocks.append(picks_sum)
                remaining_budget = max(0, remaining_budget - picks_sum.count("최종 추천픽"))
            time.sleep(3)

    combined_picks = "\n\n".join(all_picks_blocks)
    history = load_history()
    history.append(
        {
            "date": date_str,
            "slot": f"해외축구({kickoff_str})",
            "status": "pending" if combined_picks else "empty",
            "event_ids": all_eids,
            "picks_text": combined_picks,
        }
    )
    save_history(history)

    pick_count = combined_picks.count("최종 추천픽")
    if pick_count >= 2:
        time.sleep(4)
        combo_rules = (
            "반드시 아래 해외축구(유로파·컨퍼런스 포함) 통합 조합을 적중률 최우선(1.31배 이상, -1.0 마핸·무승부 위험 일반승 제외)으로 구성해 줘:\n"
            "① 최정예 안정형 주력 2폴더 (가장 확실한 ⭐ S급 2경기)\n"
            + ("② 일반승 + 플핸/핸디캡 + 언오버 3폴더 밸류 조합" if pick_count >= 3 else "")
        )
        combo_msg = call_gemini_combos(f"🎯 [{date_str} {kickoff_str}] 해외축구 1시간 전 최종 추천 조합", combo_rules, combined_picks)
        if combo_msg:
            send_telegram_message(combo_msg, chat_id, use_html=True)


def process_upcoming_fiba(now_kst: datetime.datetime, win_start: datetime.datetime, win_end: datetime.datetime, chat_id: str) -> None:
    mmdds = [f"{win_start.month:02d}.{win_start.day:02d}"]
    end_mmdd = f"{win_end.month:02d}.{win_end.day:02d}"
    if end_mmdd not in mmdds:
        mmdds.append(end_mmdd)

    raw_rows = []
    for mmdd in mmdds:
        wt = fetch_wisetoto_by_mmdd(mmdd)
        if wt:
            for ln in wt.splitlines():
                if "남농월예" in ln:
                    raw_rows.append(ln)
    if not raw_rows:
        return

    year = now_kst.year
    grouped_by_ko = {}
    for ln in raw_rows:
        m = re.search(r"(\d{2})[.\-/](\d{2})(?:\([^)]+\))?[\s|]+(\d{2}):(\d{2})", ln)
        if not m:
            continue
        mm, dd, hh, mi = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
        try:
            dt_kst = datetime.datetime(year, mm, dd, hh, mi, tzinfo=KST)
        except ValueError:
            continue
        if win_start <= dt_kst <= win_end:
            ko_key = dt_kst.strftime("%Y-%m-%d %H:%M")
            grouped_by_ko.setdefault(ko_key, []).append(ln)

    if not grouped_by_ko:
        return

    history = load_history()
    fiba_news_kr = fetch_google_news_rss("FIBA 남자농구 월드컵 예선 로스터 부상", max_items=8)
    fiba_news_en = fetch_en_news_rss("FIBA Basketball World Cup 2027 Qualifiers European Americas preview roster", max_items=10)

    for ko_key in sorted(grouped_by_ko.keys()):
        ko_date, ko_hhmm = ko_key.split(" ")
        slot_name = f"남농월예({ko_hhmm})"
        if already_sent_slot(history, ko_date, slot_name):
            continue

        ko_lines = grouped_by_ko[ko_key]
        data_block = (
            f"[경기 시작 약 1시간 전 FIBA 남자농구 월드컵 예선 대상 경기 ({ko_date} {ko_hhmm} KST)]\n"
            + "\n".join(ko_lines)
        )
        if fiba_news_kr:
            data_block += f"\n\n[FIBA 남자농구 월드컵 예선 한국 뉴스]\n{fiba_news_kr}"
        if fiba_news_en:
            data_block += f"\n\n[FIBA World Cup 2027 Qualifiers 공식·해외 로스터 뉴스]\n{fiba_news_en}"

        title = f"⏰🏀 [{ko_date} {ko_hhmm} 경기] 1시간 전 FIBA 남자농구 월드컵 예선 정밀 분석"
        guide = (
            "위 프로토 승부식 공식 배당표(남농월예)에 편성된 실제 경기만 빠짐없이 초정밀 분석하세요. "
            "각 경기 분석 안에 반드시 '• 3유형 정밀 평가: [일반승] ... / [핸디캡] ... / [언오버] ...' 항목을 넣어 "
            "일반승·핸디캡(마핸/플핸)·언오버 3가지를 전부 명확히 평가하고, NBA·유로리그 주전 차출 여부와 조별 본선 진출 동기부여·배당 변동(↑/↓)을 반영해 "
            "프로토 1.31배 이상 중 가장 적중 확률이 높은 1개를 🌿 최종 추천픽으로 선정하세요. "
            "(1.30배 이하 극저배당 일반승은 최종 추천픽 금지!)"
        )
        res = call_gemini_matches(title, guide, data_block)
        send_telegram_message(res, chat_id, use_html=True)

        picks_sum = extract_picks_summary(res)
        history = load_history()
        history.append(
            {
                "date": ko_date,
                "slot": slot_name,
                "status": "pending" if picks_sum else "empty",
                "event_ids": [],
                "picks_text": picks_sum,
            }
        )
        save_history(history)

        pick_count = picks_sum.count("최종 추천픽")
        if pick_count >= 2:
            time.sleep(4)
            combo_rules = (
                "반드시 아래 FIBA 남자농구 월드컵 예선 조합을 적중률 최우선(1.31배 이상)으로 구성해 줘:\n"
                "① 남농월예 최정예 주력 2폴더 (가장 확실한 ⭐ S급 2경기)\n"
                + ("② 남농월예 밸류 3폴더 (일반승·핸디캡·언오버 균형 조합)" if pick_count >= 3 else "")
            )
            combo_msg = call_gemini_combos(f"🎯 [{ko_date} {ko_hhmm}] FIBA 남농월예 1시간 전 최종 추천 조합", combo_rules, picks_sum)
            if combo_msg:
                send_telegram_message(combo_msg, chat_id, use_html=True)
        time.sleep(2)


def fetch_domestic_standings(active_text: str) -> str:
    """Fetch LIVE 2026/2027 KBL, WKBL, V-League(Men/Women), K-League, and ACL standings + recent 5-game form from Livesport.com."""
    out = []
    targets = []
    upper_t = active_text.upper()

    if any(k in upper_t for k in ("KBL", "원주DB", "서울SK", "부산KCC", "창원LG", "수원KT", "서울삼성", "고양소노", "현대모비스", "가스공사", "정관장")):
        targets.append(("KBL 2026/27 실시간 순위표 & 최근5경기", "https://www.livesport.com/kr/basketball/south-korea/kbl/standings/"))
        targets.append(("KBL 2026/27 최근 경기 결과(득점페이스·연전확인)", "https://www.livesport.com/kr/basketball/south-korea/kbl/results/"))
    if any(k in upper_t for k in ("WKBL", "KB스타즈", "우리은행", "삼성생명", "신한은행", "하나은행", "BNK")):
        targets.append(("WKBL 2026/27 실시간 순위표 & 최근5경기", "https://www.livesport.com/kr/basketball/south-korea/wkbl-women/standings/"))
        targets.append(("WKBL 2026/27 최근 경기 결과(득점페이스·연전확인)", "https://www.livesport.com/kr/basketball/south-korea/wkbl-women/results/"))
    if any(k in upper_t for k in ("KOVO남", "남자배구", "대한항공", "현대캐피탈", "KB손해", "KB손보", "OK저축", "한국전력", "우리카드", "삼성화재")):
        targets.append(("V리그 남자부 2026/27 실시간 순위표 & 최근5경기", "https://www.livesport.com/kr/volleyball/south-korea/volleyball-league/standings/"))
        targets.append(("V리그 남자부 최근 경기 결과", "https://www.livesport.com/kr/volleyball/south-korea/volleyball-league/"))
    if any(k in upper_t for k in ("KOVO여", "여자배구", "흥국생명", "GS칼텍스", "현대건설", "도로공사", "IBK기업", "페퍼저축", "SOOP", "숲 수퍼스")):
        targets.append(("V리그 여자부 2026/27 실시간 순위표 & 최근5경기", "https://www.livesport.com/kr/volleyball/south-korea/volleyball-league-women/standings/"))
        targets.append(("V리그 여자부 최근 경기 결과", "https://www.livesport.com/kr/volleyball/south-korea/volleyball-league-women/"))
    if any(k in upper_t for k in ("K리그1", "K리그", "울산HD", "전북현대", "포항스틸", "FC서울", "강원FC", "김천상무", "수원FC", "제주SK", "광주FC", "대전하나", "대구FC", "인천유나")):
        targets.append(("K리그1 2026 실시간 순위표 & 최근5경기", "https://www.livesport.com/kr/soccer/south-korea/k-league-1/standings/"))
    if any(k in upper_t for k in ("K리그2", "부천FC", "전남드래", "수원삼성", "서울이랜", "부산아이", "성남FC", "안산그리", "충남아산")):
        targets.append(("K리그2 2026 실시간 순위표 & 최근5경기", "https://www.livesport.com/kr/soccer/south-korea/k-league-2/standings/"))
    if any(k in upper_t for k in ("J1", "J리그", "가시마", "가와사키", "비셀고베", "요코하마", "히로시마", "우라와", "감바오사", "세레소", "나고야", "마치다", "도쿄")):
        targets.append(("J1리그 2026/27 실시간 순위표 & 최근5경기", "https://www.livesport.com/kr/soccer/japan/j1-league/standings/"))
    if any(k in upper_t for k in ("J2", "니가타", "센다이", "오미야", "이와타", "쇼난", "삿포로", "사간도스", "오이타", "야마가타", "고후")):
        targets.append(("J2리그 2026/27 실시간 순위표 & 최근5경기", "https://www.livesport.com/kr/soccer/japan/j2-league/standings/"))
    if any(k in upper_t for k in ("A리그", "호주", "맥아서", "멜버시티", "멜버빅토", "시드니FC", "웰링턴", "오클랜드", "웨스턴시", "브리즈번", "퍼스글로", "센트럴코", "애들레이")):
        targets.append(("호주 A리그 2026/27 실시간 순위표 & 최근5경기", "https://www.livesport.com/kr/soccer/australia/a-league/standings/"))
    if any(k in upper_t for k in ("ACLE", "ACL", "아챔", "비셀고베", "가와사키", "요코하마", "히로시마", "부리람", "상하이")):
        targets.append(("AFC 챔피언스리그 2026/27 실시간 순위표", "https://www.livesport.com/kr/soccer/asia/afc-champions-league/"))

    for label, url in targets:
        try:
            raw = fetch_via_jina(url, max_chars=28000)
            if not raw:
                continue
            cleaned = _clean_jina_markdown(raw)
            raw_lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip() and len(ln.strip()) <= 140]
            start_pos = 0
            for idx_l, s in enumerate(raw_lines):
                if s.startswith("1.") or s in ("순위", "최근 점수", "오늘의 경기") or "2026/2027" in s:
                    start_pos = idx_l
                    break
            kept = []
            for s in raw_lines[start_pos:]:
                if any(skip in s for skip in ("광고", "쿠키", "개인정보", "Livesport.com", "Copyright", "App Store", "Google Play", "아카이브", "2025/2026", "2024/2025")):
                    if "아카이브" in s or "2025/2026" in s:
                        break
                    continue
                kept.append(s)
                if len(kept) >= 95:
                    break
            if kept:
                out.append(f"[{label}]\n" + "\n".join(kept))
        except Exception:
            continue
    return "\n\n".join(out)


def analyze_domestic_proto_odds(wt_rows: list) -> str:
    """Parse Wisetoto Proto domestic rows to compute Shin de-vigged fair probability,
    detect Betman odds drops (↓) vs. trap rises (↑), and flag 50:50 coin-flip traps."""
    if not wt_rows:
        return ""
    signals = []
    for row in wt_rows[:60]:
        # Find decimal odds with optional ↑ / ↓ arrows (e.g. 1.52↓, 2.15↑, 1.85)
        clean_row = re.sub(r"\b(?:0[1-9]|1[0-2])\.(?:0[1-9]|[12]\d|3[01])\b", " ", row)
        tokens = re.findall(r"(\d+\.\d{2})([↑↓]?)", clean_row)
        # Filter plausible odds values (1.01 ~ 25.00)
        odds_pairs = [(float(v), arr) for v, arr in tokens if 1.01 <= float(v) <= 25.0]
        if len(odds_pairs) < 2:
            continue
        # Detect 2-way (basketball/volleyball/H/U) vs 3-way (soccer ML)
        is_three_way = len(odds_pairs) >= 3 and any(k in row for k in ("일반", "승무패", "K리그", "J리그", "J1", "J2", "A리그", "ACL")) and not any(k in row for k in ("핸디", "언더오버", "언오버", "U/O"))
        use_pairs = odds_pairs[:3] if is_three_way else odds_pairs[:2]
        dec_list = [p[0] for p in use_pairs]
        probs, margin = _shin_devig(dec_list)
        if not probs:
            continue

        tags = []
        # Identify favorite (lowest odds)
        fav_idx = min(range(len(use_pairs)), key=lambda idx: use_pairs[idx][0])
        fav_odd, fav_arr = use_pairs[fav_idx]
        fav_prob = probs[fav_idx] * 100.0

        # Signal 1: Sharp Betman odds drop (↓) vs. Trap rise (↑)
        if fav_arr == "↓":
            tags.append(f"🔥정배하락(↓) 자금유입({fav_odd:.2f}, Shin {fav_prob:.1f}%)")
        elif fav_arr == "↑":
            tags.append(f"🚨정배상승(↑) 역행함정경보({fav_odd:.2f}↑ — 정배 일반승/마핸 금지!)")

        # Check underdog/other side drop
        for idx, (odd_v, arr_v) in enumerate(use_pairs):
            if idx != fav_idx and arr_v == "↓":
                tags.append(f"⚡반대쪽 배당하락(↓ {odd_v:.2f}, Shin {probs[idx]*100:.1f}%)")

        # Signal 2: 50:50 coin-flip warning (both sides in 1.65~2.05 range on 2-way)
        if len(use_pairs) == 2 and all(1.65 <= p[0] <= 2.10 for p in use_pairs):
            tags.append("⚖️50:50 혼전구간(승패 억지픽 금지 -> 언오버/플핸/패스 우선)")
        elif fav_odd <= 1.30:
            tags.append(f"⛔극저배당({fav_odd:.2f}<=1.30 -> 일반승 금지, 핸디/언오버 검토)")
        elif fav_prob >= 58.0 and fav_odd >= 1.31 and fav_arr != "↑":
            u_tag = _kelly_unit_tag(fav_prob, fav_odd)
            tags.append(f"✅적정주력권({fav_odd:.2f}, Shin {fav_prob:.1f}%, {u_tag})")

        if tags:
            short_row = row[:95].replace("\n", " ")
            signals.append(f"• {short_row} => " + " | ".join(tags))
    return "\n".join(signals[:35])


def _extract_playing_domestic_teams(wt_rows: list, kw_list: tuple) -> list:
    found = []
    joined = " ".join(wt_rows)
    skip = {"KBL", "WKBL", "V리그", "KOVO", "남자배구", "여자배구", "K리그", "J리그", "J1", "J2", "A리그", "ACLE", "ACL", "아챔"}
    for kw in kw_list:
        if kw in skip or len(kw) < 3:
            continue
        if kw in joined and kw not in found:
            found.append(kw)
    return found[:8]


def process_upcoming_domestic(now_kst: datetime.datetime, win_start: datetime.datetime, win_end: datetime.datetime, chat_id: str) -> None:
    """Guaranteed daily evening dispatch separated cleanly by sport in exact order:
    ⚽ 축구(K리그·J리그·A리그·아챔) -> 🏀 농구(KBL·WKBL) -> 🏐 배구(V리그 남·여).
    Weekdays 18:00~18:59 KST (1 hour before 19:00 games for final lineups & Proto odds drops) | Weekends 12:00~18:59 KST."""
    is_weekend = now_kst.weekday() >= 5
    hour = now_kst.hour
    due = (is_weekend and 12 <= hour <= 18) or (not is_weekend and 18 <= hour <= 18)
    if not due:
        return

    date_str = now_kst.strftime("%Y-%m-%d")
    slot_name = "국내/아시아_저녁"
    history = load_history()
    if already_sent_slot(history, date_str, slot_name):
        return

    today_mmdd = f"{now_kst.month:02d}.{now_kst.day:02d}"
    wt_dom = fetch_wisetoto_by_mmdd(today_mmdd, domestic_only=True)
    wt_lines = [ln for ln in wt_dom.splitlines() if ln.strip()] if wt_dom else []

    # Separate Wisetoto rows strictly by sport
    soccer_kw = ("K리그", "J리그", "J1", "J2", "A리그", "ACLE", "ACL", "아챔", "울산HD", "전북현대", "포항스틸", "FC서울", "강원FC", "김천상무", "수원FC", "제주SK", "광주FC", "대전하나", "대구FC", "인천유나", "부천FC", "전남드래", "비셀고베", "가와사키", "요코하마", "히로시마", "멜버시티", "센트럴코", "부리람", "조호르", "상하이")
    basket_kw = ("KBL", "WKBL", "원주DB", "서울SK", "부산KCC", "부산KC", "창원LG", "수원KT", "서울삼성", "서울삼", "고양소노", "소노", "현대모비스", "모비스", "가스공사", "가스공", "안양정관", "KB스타즈", "우리은행", "삼성생명", "신한은행", "하나은행", "BNK")
    volley_kw = ("V리그", "KOVO", "남자배구", "여자배구", "우리카드", "우리카", "삼성화재", "삼성화", "현대건설", "현대건", "한국전력", "한국전", "현대캐피탈", "현대캐", "대한항공", "대한항", "KB손해", "KB손보", "OK저축", "도로공사", "도로공", "흥국생명", "흥국생", "GS칼텍스", "IBK기업", "페퍼저축", "페퍼", "SOOP", "숲 수퍼스")

    wt_soccer = [ln for ln in wt_lines if any(k in ln for k in soccer_kw)]
    wt_volley = [ln for ln in wt_lines if any(k in ln for k in volley_kw)]
    wt_basket = [ln for ln in wt_lines if any(k in ln for k in basket_kw) and ln not in wt_volley]

    # ESPN Asian Soccer
    day_start = now_kst.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = now_kst.replace(hour=23, minute=59, second=59, microsecond=0)
    asia_evs = []
    for sp, lg, label in ASIA_LEAGUES:
        asia_evs.extend(fetch_upcoming_espn_events(sp, lg, label, day_start, day_end, set()))
    asia_lines = [e["line"] for e in asia_evs]
    eids = [e["id"] for e in asia_evs]

    # Fast Korean RSS per sport + targeted today-team injury/foreign-player news
    daily_news = fetch_google_news_rss(f"{now_kst.month}월 {now_kst.day}일 프로농구 프로배구", max_items=6)
    acl_news = fetch_google_news_rss("AFC 챔피언스리그 ACLE ACL2 K리그 J리그 경기", max_items=5) if (wt_soccer or asia_lines) else ""
    bk_teams = _extract_playing_domestic_teams(wt_basket, basket_kw)
    vb_teams = _extract_playing_domestic_teams(wt_volley, volley_kw)
    kbl_news = fetch_google_news_rss("프로농구 KBL WKBL 부상 결장 외국인 선수", max_items=6)
    if bk_teams:
        kbl_team_news = fetch_google_news_rss(f"{' '.join(bk_teams[:4])} 부상 결장 외국인", max_items=6)
        if kbl_team_news:
            kbl_news = (kbl_news + "\n" + kbl_team_news).strip()
    vleague_news = fetch_google_news_rss("V리그 프로배구 부상 결장 외국인 세터", max_items=6)
    if vb_teams:
        vb_team_news = fetch_google_news_rss(f"{' '.join(vb_teams[:4])} 부상 결장 외국인", max_items=6)
        if vb_team_news:
            vleague_news = (vleague_news + "\n" + vb_team_news).strip()

    print(
        f"[Domestic-Split] {date_str} | soccer={len(wt_soccer)+len(asia_lines)} basket={len(wt_basket)} volley={len(wt_volley)}",
        flush=True,
    )

    sport_batches = []
    # ① ⚽ 축구 (국내·아시아)
    if wt_soccer or asia_lines:
        st_soc = fetch_domestic_standings(" ".join(wt_soccer + asia_lines))
        sig_soc = analyze_domestic_proto_odds(wt_soccer)
        db = f"[오늘 날짜(KST): {date_str} | ⚽ 국내·아시아 축구 전용 분석]\n"
        if sig_soc:
            db += f"\n[프로토 배당 퀀트 시그널(Shin 공정승률·배당하락↓·역행함정↑)]\n{sig_soc}\n"
        if wt_soccer:
            db += f"\n[프로토 공식 배당표]\n" + "\n".join(wt_soccer[:80])
        if asia_lines:
            db += "\n\n[ESPN 아시아축구 실시간 일정]\n" + "\n".join(asia_lines)
        if st_soc:
            db += f"\n\n[2026/27 실시간 순위표 & 최근 5경기]\n{st_soc[:10000]}"
        if acl_news:
            db += f"\n\n[축구·아챔 최신 뉴스]\n{acl_news}"
        sport_batches.append(("⚽ 국내·아시아 축구", f"⚽ [{date_str} 18시] 국내·아시아 축구(K리그·J리그·아챔) 정밀 분석", db))

    # ② 🏀 농구 (KBL · WKBL)
    if wt_basket or ("프로농구" in daily_news or "KBL" in daily_news or "WKBL" in daily_news):
        st_bk = fetch_domestic_standings("KBL WKBL " + " ".join(wt_basket))
        sig_bk = analyze_domestic_proto_odds(wt_basket)
        db = f"[오늘 날짜(KST): {date_str} | 🏀 국내 농구(KBL·WKBL) 전용 분석]\n"
        if sig_bk:
            db += f"\n[프로토 배당 퀀트 시그널(Shin 공정승률·배당하락↓·역행함정↑·50:50경보)]\n{sig_bk}\n"
        if wt_basket:
            db += f"\n[프로토 공식 배당표]\n" + "\n".join(wt_basket[:80])
        if st_bk:
            db += f"\n\n[2026/27 KBL·WKBL 실시간 순위표·최근 5경기·최근 경기 스코어]\n{st_bk[:12000]}"
        if kbl_news:
            db += f"\n\n[KBL·WKBL 당일 출전팀 부상·외국인 용병 뉴스]\n{kbl_news}"
        if daily_news:
            db += f"\n\n[오늘 경기 일정 뉴스]\n{daily_news}"
        sport_batches.append(("🏀 국내 농구", f"🏀 [{date_str} 18시] 국내 농구(KBL·WKBL) 정밀 분석", db))

    # ③ 🏐 배구 (V리그 남·여)
    if wt_volley or ("프로배구" in daily_news or "V리그" in daily_news):
        st_vb = fetch_domestic_standings("KOVO남 KOVO여 " + " ".join(wt_volley))
        sig_vb = analyze_domestic_proto_odds(wt_volley)
        db = f"[오늘 날짜(KST): {date_str} | 🏐 국내 배구(V리그 남·여) 전용 분석]\n"
        if sig_vb:
            db += f"\n[프로토 배당 퀀트 시그널(Shin 공정승률·배당하락↓·역행함정↑·50:50경보)]\n{sig_vb}\n"
        if wt_volley:
            db += f"\n[프로토 공식 배당표]\n" + "\n".join(wt_volley[:80])
        if st_vb:
            db += f"\n\n[2026/27 V리그 남·여 실시간 순위표·최근 5경기·최근 경기 스코어]\n{st_vb[:12000]}"
        if vleague_news:
            db += f"\n\n[V리그 당일 출전팀 부상·외국인 주포·풀세트 뉴스]\n{vleague_news}"
        if daily_news:
            db += f"\n\n[오늘 경기 일정 뉴스]\n{daily_news}"
        sport_batches.append(("🏐 국내 배구", f"🏐 [{date_str} 18시] 국내 배구(V리그 남·여) 정밀 분석", db))

    if not sport_batches:
        return

    all_picks = []
    for sp_label, title, db in sport_batches:
        res = call_gemini_matches(
            title,
            f"오늘 실제로 열리는 [{sp_label}] 경기만 다른 종목과 섞지 말고 분석하세요. [프로토 배당 퀀트 시그널]의 정배상승(↑) 역행함정 경기는 절대 정배 일반승/마핸을 찍지 말고 플핸·언오버 또는 과감히 ⚪ 패스 처리하세요. 50:50 혼전 구간도 승패 억지픽 금지! 오늘 해당 종목 경기가 실제로 없으면 절대 지어내지 말고 '금일 예정 경기 없음'이라고만 답하세요.",
            db,
        )
        if res and "예정 경기 없음" not in res:
            send_telegram_message(res, chat_id, use_html=True)
            ps = extract_picks_summary(res)
            if ps:
                all_picks.append(ps)
            time.sleep(3)

    combined_picks = "\n\n".join(all_picks)
    history = load_history()
    history.append(
        {
            "date": date_str,
            "slot": slot_name,
            "status": "pending" if combined_picks else "empty",
            "event_ids": eids,
            "picks_text": combined_picks,
        }
    )
    save_history(history)

    pick_count = combined_picks.count("최종 추천픽")
    if pick_count >= 2:
        time.sleep(3)
        combo_rules = (
            "반드시 아래 국내·아시아 조합을 적중률 최우선(1.31배 이상)으로 구성해 줘:\n"
            "① 국내·아시아 주력 2폴더 (가장 확실한 ⭐ S급 2경기)\n"
            + ("② 국내·아시아 밸류 3폴더 (1.31배 이상 일반승·핸디캡·언오버 균형 조합)" if pick_count >= 3 else "")
        )
        combo_msg = call_gemini_combos(f"🎯 [{date_str} 저녁] 국내 · 아시아 최종 추천 조합", combo_rules, combined_picks)
        if combo_msg:
            send_telegram_message(combo_msg, chat_id, use_html=True)



def _clean_jina_markdown(raw_text: str) -> str:
    if not raw_text:
        return ""
    txt = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", raw_text)
    txt = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", txt)
    txt = re.sub(r"https?://\S+", " ", txt)
    txt = txt.replace("|", " ").replace("\r", "\n")
    txt = re.sub(r"[ \t]+", " ", txt)
    return txt


def main() -> None:
    now_kst = datetime.datetime.now(KST)
    chat_id = resolve_telegram_chat_id()
    if not chat_id:
        return

    # 경기 누락 원천 차단: GitHub Scheduled가 2~3시간 밀려도 절대 놓치지 않게 0분(킥오프 직전)~210분(3.5시간) 전으로 확대
    # (중복 방지 event_ids로 경기당 딱 1회만 발송!)
    win_start = now_kst
    win_end = now_kst + datetime.timedelta(minutes=210)
    print(f"[RUN] {now_kst.strftime('%Y-%m-%d %H:%M KST')} | window: {win_start.strftime('%H:%M')}~{win_end.strftime('%H:%M')}", flush=True)

    # 각 단계를 독립 try/except로 격리 -> 한 종목 API가 흔들려도 나머지 전 종목은 100% 정상 발송!
    steps = [
        ("Grading(07/15/23)", lambda: grade_finished_batches(now_kst, chat_id)),
        ("Soccer(해외축구)", lambda: process_upcoming_soccer(now_kst, win_start, win_end, chat_id)),
        ("Basketball(NBA)", lambda: process_upcoming_nba(now_kst, win_start, win_end, chat_id)),
        ("Basketball(FIBA)", lambda: process_upcoming_fiba(now_kst, win_start, win_end, chat_id)),
        ("Hockey(NHL)", lambda: process_upcoming_nhl(now_kst, win_start, win_end, chat_id)),
        ("Domestic(축구·농구·배구 분리)", lambda: process_upcoming_domestic(now_kst, win_start, win_end, chat_id)),
    ]
    for step_name, fn in steps:
        try:
            fn()
        except Exception as e:
            print(f"[{step_name}] error (isolated): {e}", flush=True)


if __name__ == "__main__":
    main()
