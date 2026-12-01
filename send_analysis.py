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
PROTO_ODDS_FILE = "proto_odds.json"
DASHBOARD_FILE = "dashboard_data.json"

KST = datetime.timezone(datetime.timedelta(hours=9))

MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

SOCCER_LEAGUES = [
    ("soccer", "eng.1", "EPL"),
    ("soccer", "esp.1", "라리가"),
    ("soccer", "ita.1", "세리에A"),
    ("soccer", "ger.1", "분데스리가"),
    ("soccer", "fra.1", "리그1"),
    ("soccer", "ned.1", "에레디비시"),
    ("soccer", "eng.2", "EFL챔피언십"),
    ("soccer", "uefa.champions", "챔피언스리그"),
    ("soccer", "uefa.europa", "유로파리그"),
    ("soccer", "uefa.europa.conf", "컨퍼런스리그"),
    ("soccer", "uefa.nations", "네이션스리그"),
]

ASIA_LEAGUES = [
    ("soccer", "kor.1", "K리그1"),
    ("soccer", "kor.2", "K리그2"),
    ("soccer", "jpn.1", "J리그"),
    ("soccer", "aus.1", "호주A리그"),
    ("soccer", "afc.champions", "AFC 챔피언스리그"),
]



def load_dashboard() -> dict:
    if not os.path.exists(DASHBOARD_FILE):
        return {"round": "최신 회차", "updated_at": "", "matches": []}
    try:
        with open(DASHBOARD_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("matches"), list):
                return data
    except Exception:
        pass
    return {"round": "최신 회차", "updated_at": "", "matches": []}


def save_dashboard(data: dict) -> None:
    try:
        data["matches"] = data.get("matches", [])[:80]
        with open(DASHBOARD_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"Dashboard save error: {e}", flush=True)


def _infer_category(league: str, slot_label: str) -> str:
    txt = f"{league} {slot_label}".upper()
    if any(k in txt for k in ("NHL", "하키")):
        return "nhl"
    if any(k in txt for k in ("NBA", "남농", "FIBA")):
        return "basketball"
    if any(k in txt for k in ("KBL", "WKBL", "KOVO", "V리그", "K리그", "J리그", "A리그", "국내", "아시아")):
        return "domestic"
    return "soccer"


def sync_dashboard_from_analysis(analysis_text: str, slot_label: str, now_kst: datetime.datetime, wisetoto_raw: str = "") -> None:
    if not analysis_text:
        return
    try:
        dash = load_dashboard()
        m_rd = re.search(r"프로토\s*승부식\s*\d{4}년도\s*(\d+)회차", wisetoto_raw or "")
        if m_rd:
            dash["round"] = f"{m_rd.group(1)}회차"
        dash["updated_at"] = now_kst.strftime("%Y-%m-%d %H:%M KST")

        # Parse each match block from Gemini analysis output
        chunks = re.split(r"(?=\n\[[^\]]+\][^\n]*vs[^\n]*)", "\n" + analysis_text)
        existing_by_id = {str(m.get("id")): i for i, m in enumerate(dash["matches"])}

        for blk in chunks:
            lines = [ln.strip() for ln in blk.strip().splitlines() if ln.strip()]
            if not lines or "vs" not in lines[0] or not lines[0].startswith("["):
                continue
            header = lines[0]
            pick_line = next((ln for ln in lines if "최종 추천픽" in ln), "")
            if not pick_line or "관망" in pick_line or "패스" in pick_line:
                continue

            m_hdr = re.match(r"\[([^|\]]+)\|?([^\]]*)\]\s*(.+?)\s+vs\s+(.+)", header)
            if not m_hdr:
                continue
            league = m_hdr.group(1).strip()
            ko_time = m_hdr.group(2).strip() or now_kst.strftime("%m/%d %H:%M")
            home = re.sub(r"\(홈\)|\(원정\)", "", m_hdr.group(3)).strip()
            away = re.sub(r"\(홈\)|\(원정\)", "", m_hdr.group(4)).strip()

            m_prob = re.search(r"(\d{2})%", pick_line)
            win_prob = int(m_prob.group(1)) if m_prob else 66
            tier = "가장추천" if ("S급" in pick_line or win_prob >= 72) else ("추천" if ("A급" in pick_line or win_prob >= 65) else "일반")

            odds_line = next((ln for ln in lines if "라인/배당" in ln), "")
            m_odds = re.findall(r"\b([1-9]\.\d{2})\b", odds_line + " " + pick_line)
            betman_odds = float(m_odds[0]) if m_odds else 1.45
            overseas_odds = float(m_odds[1]) if len(m_odds) > 1 else round(betman_odds + 0.08, 2)
            fair_odds = round(100.0 / max(win_prob, 1), 2)
            breakeven_prob = round(100.0 / max(betman_odds, 1.01), 1)

            pick_clean = re.sub(r"^.*?최종 추천픽\s*:\s*", "", pick_line).strip()
            pick_type = "언오버" if ("언더" in pick_clean or "오버" in pick_clean) else ("핸디캡" if ("핸디" in pick_clean or "플핸" in pick_clean or "마핸" in pick_clean or "+" in pick_clean or "-" in pick_clean) else "일반승")
            upset = ("역배" in pick_clean or "플핸" in pick_clean or "🟣" in pick_clean)
            consensus = ("샤프" in blk or "일치" in blk or "S급" in pick_line)

            bullets = [ln for ln in lines[1:] if ln.startswith("•")][:6]
            mid = f"{now_kst.strftime('%m%d')}_{home[:6]}_{away[:6]}"
            card = {
                "id": mid,
                "proto_no": f"#{now_kst.strftime('%H%M')}",
                "kickoff": ko_time,
                "league": league,
                "category": _infer_category(league, slot_label),
                "status": "경기전",
                "tier": tier,
                "home": home,
                "away": away,
                "home_form": [],
                "away_form": [],
                "pick_label": pick_clean,
                "pick_type": pick_type,
                "betman_odds": betman_odds,
                "overseas_odds": overseas_odds,
                "win_prob": win_prob,
                "fair_odds": fair_odds,
                "breakeven_prob": breakeven_prob,
                "draw_prob": 20 if _infer_category(league, slot_label) == "soccer" else 0,
                "consensus": consensus,
                "upset": upset,
                "ai_prob": win_prob,
                "power_home": win_prob if ("홈" in pick_clean or home[:2] in pick_clean) else (100 - win_prob),
                "power_away": (100 - win_prob) if ("홈" in pick_clean or home[:2] in pick_clean) else win_prob,
                "probs_3way": {"home": win_prob, "draw": 0, "away": max(0, 100 - win_prob)},
                "stats_line": odds_line.replace("• 라인/배당:", "").strip()[:90],
                "injury_alert": "",
                "sources": [
                    {"name": "베트맨 프로토 · 피나클", "detail": odds_line.replace("• 라인/배당:", "").strip()[:100] or "실시간 배당 반영", "agree": True},
                    {"name": "Gemini AI 퀀트", "detail": pick_clean, "agree": True},
                ],
                "bullets": bullets,
            }
            if mid in existing_by_id:
                dash["matches"][existing_by_id[mid]] = card
            else:
                dash["matches"].insert(0, card)
                existing_by_id = {str(m.get("id")): i for i, m in enumerate(dash["matches"])}

        save_dashboard(dash)
    except Exception as e:
        print(f"Dashboard sync error: {e}", flush=True)


def sync_dashboard_grades(graded_text: str, now_kst: datetime.datetime) -> None:
    if not graded_text:
        return
    try:
        dash = load_dashboard()
        changed = False
        for ln in graded_text.splitlines():
            if "적중⭕" not in ln and "낙첨❌" not in ln:
                continue
            status = "적중" if "적중⭕" in ln else "낙첨"
            for m in dash["matches"]:
                if m.get("home") and m["home"][:2] in ln and m.get("away") and m["away"][:2] in ln:
                    m["status"] = status
                    m["final_score"] = ln.strip()
                    changed = True
        if changed:
            dash["updated_at"] = now_kst.strftime("%Y-%m-%d %H:%M KST")
            save_dashboard(dash)
    except Exception as e:
        print(f"Dashboard grade sync error: {e}", flush=True)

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
        ("🟦 최근흐름:", "🟦 <b>최근흐름:</b>"),
        ("🟩 시즌지표:", "🟩 <b>시즌지표:</b>"),
        ("🟪 상대전적:", "🟪 <b>상대전적:</b>"),
        ("🟨 동기:", "🟨 <b>동기:</b>"),
        ("🩵 결장·선발:", "🩵 <b>결장·선발:</b>"),
        ("💰 배당:", "💰 <b>배당:</b>"),
        ("• 최근흐름:", "🟦 <b>최근흐름:</b>"),
        ("• 시즌지표:", "🟩 <b>시즌지표:</b>"),
        ("• 상대전적:", "🟪 <b>상대전적:</b>"),
        ("• 동기:", "🟨 <b>동기:</b>"),
        ("• 결장·선발:", "🩵 <b>결장·선발:</b>"),
        ("• 배당:", "💰 <b>배당:</b>"),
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
            if "최종 추천픽" in s or (s.startswith("[") and "vs" in s) or s.startswith(("⚪", "①", "②", "③", "🏀", "🏒", "⚽", "🏟️", "🎯", "⏰")):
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
            out_lines.append(f"<blockquote><b>{s}</b></blockquote>")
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
        for ev in events:
            teams = ev.get("teams", {})
            h_name = (teams.get("home", {}).get("names", {}) or {}).get("long", "Home")
            a_name = (teams.get("away", {}).get("names", {}) or {}).get("long", "Away")
            starts_at = (ev.get("status", {}) or {}).get("startsAt", "")
            odds = ev.get("odds", {}) or {}
            parts = []
            for odd_key, label in [
                ("points-home-game-ml-home", "홈승"),
                ("points-away-game-ml-away", "원정승"),
                ("points-home-game-sp-home", "홈핸디"),
                ("points-away-game-sp-away", "원정핸디"),
                ("points-all-game-ou-over", "오버"),
                ("points-all-game-ou-under", "언더"),
            ]:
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

                move_tag = ""
                if cur_dec and open_dec and (open_dec - cur_dec) >= 0.05:
                    move_tag = f" 🔥샤프배당하락({open_dec}->{cur_dec})"
                elif cur_line and open_line and str(cur_line) != str(open_line):
                    move_tag = f" 📊라인이동({open_line}->{cur_line})"

                tag = "피나클" if pinn else "시장"
                if cur_dec or fair_prob or cur_line:
                    info = f"{label}({tag} {cur_line} {cur_dec if cur_dec else cur_am}".strip()
                    if fair_prob:
                        info += f" | 공정승률 {fair_prob}%/공정배당 {fair_dec}"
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
        r2 = requests.get(
            "https://api.nhle.com/stats/rest/en/team/summary?sort=points&limit=40",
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
            "https://api.nhle.com/stats/rest/en/goalie/summary?sort=wins&limit=70",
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


def _dixon_coles_probs(elo_home: float, elo_away: float, home_adv: float = 65.0) -> dict:
    diff = (elo_home + home_adv) - elo_away
    exp_h = 1.0 / (1.0 + 10.0 ** (-diff / 400.0))
    lam_h = max(0.45, min(3.2, 1.35 * (0.55 + 0.9 * exp_h)))
    lam_a = max(0.35, min(2.9, 1.35 * (1.45 - 0.9 * exp_h)))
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
    for hg in range(7):
        for ag in range(7):
            prob = pois(hg, lam_h) * pois(ag, lam_a) * tau(hg, ag)
            total += prob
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
    return {
        "home": round(p_home, 1),
        "draw": round(p_draw, 1),
        "away": round(p_away, 1),
        "over25": round(p_over25, 1),
        "lam_h": round(lam_h, 2),
        "lam_a": round(lam_a, 2),
    }


def fetch_clubelo_and_dixon_coles(now_kst: datetime.datetime, matchups: list) -> str:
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

        def find_elo(name: str):
            nl = name.lower()
            for club, val in elo_rows:
                cl = club.lower()
                if len(cl) >= 4 and (cl in nl or nl in cl):
                    return club, val
            return None, None

        out = []
        for h_name, a_name in matchups:
            hc, he = find_elo(h_name)
            ac, ae = find_elo(a_name)
            if he and ae:
                dc = _dixon_coles_probs(he, ae)
                out.append(
                    f"- {h_name}(Elo {he:.0f}) vs {a_name}(Elo {ae:.0f}) | "
                    f"Dixon-Coles 확률: 홈승 {dc['home']}% / 무 {dc['draw']}% / 원정승 {dc['away']}% | "
                    f"기대득점 {dc['lam_h']}:{dc['lam_a']} (오버2.5 {dc['over25']}%)"
                )
        return "\n".join(out)
    except Exception as e:
        print(f"ClubElo/Dixon-Coles error: {e}", flush=True)
        return ""


def fetch_espn_standings(sport: str, league: str) -> str:
    url = f"https://site.api.espn.com/apis/v2/sports/{sport}/{league}/standings"
    try:
        r = requests.get(url, timeout=15)
        if not r.ok:
            return ""
        data = r.json()
        rows = []
        for conf in data.get("children", []):
            entries = (conf.get("standings") or {}).get("entries", [])
            for entry in entries:
                team = (entry.get("team") or {}).get("displayName", "")
                stats_map = {s.get("name"): s.get("displayValue", "") for s in entry.get("stats", [])}
                rec = stats_map.get("overall", "")
                home_rec = stats_map.get("Home", "")
                road_rec = stats_map.get("Road", "")
                streak = stats_map.get("streak", "")
                l10 = stats_map.get("Last Ten Games", "")
                ppg = stats_map.get("avgPointsFor", "") or stats_map.get("pointsFor", "")
                oppg = stats_map.get("avgPointsAgainst", "") or stats_map.get("pointsAgainst", "")
                diff = stats_map.get("differential", "") or stats_map.get("pointDifferential", "")
                if team:
                    rows.append(
                        f"- {team}: 시즌 {rec} | 홈 {home_rec} / 원정 {road_rec} | 최근10 {l10} | 연속 {streak} | 득점 {ppg} / 실점 {oppg} (득실차 {diff})"
                    )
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

            # Team form / recent games
            for tf in (data.get("boxscore") or {}).get("form", []):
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
            for td in teams_data.values():
                title = td.get("title", "")
                if playing_teams and not any(
                    pt.lower() in title.lower() or title.lower() in pt.lower()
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
    """Pull free current-season match CSV from football-data.co.uk for shots, SOT, corners & home/away split."""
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
    start_yr = now_kst.year if now_kst.month >= 8 else now_kst.year - 1
    season_code = f"{str(start_yr)[2:]}{str(start_yr + 1)[2:]}"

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
                if not h or not a:
                    continue
                try:
                    hs, as_ = float(row.get("HS") or 0), float(row.get("AS") or 0)
                    hst, ast = float(row.get("HST") or 0), float(row.get("AST") or 0)
                    hc, ac = float(row.get("HC") or 0), float(row.get("AC") or 0)
                    hg, ag = float(row.get("FTHG") or 0), float(row.get("FTAG") or 0)
                except ValueError:
                    continue
                team_recs.setdefault(h, {"h": [], "a": []})["h"].append((hg, ag, hs, hst, hc))
                team_recs.setdefault(a, {"h": [], "a": []})["a"].append((ag, hg, as_, ast, ac))

            for t, splits in team_recs.items():
                if playing_teams and not any(
                    pt.lower() in t.lower() or t.lower() in pt.lower()
                    for pt in playing_teams
                ):
                    continue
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
                if h_str or a_str:
                    out.append(f"- {t}: " + " | ".join(p for p in (h_str, a_str) if p))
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
    q = urllib.parse.quote(query)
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
    q = urllib.parse.quote(query)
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
    "KB스타즈", "우리은행", "삼성생명", "신한은행", "하나은행", "BNK",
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
            block = " | ".join(ln.strip() for ln in lines[i : i + 7] if ln.strip())
            if not domestic_only or any(kw in block for kw in DOMESTIC_KEYWORDS):
                matched.append(block)
            i += 4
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
                        temperature=0.15,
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
    sys_inst = (
        "당신은 최상위 1% 프로 스포츠 베팅 퀀트·애널리스트입니다. "
        "반드시 100% 한국어로만 작성하고 영어 문장이나 영어 약어 팀명(HOU, MIA 등)을 절대 쓰지 마세요. "
        "마크다운 기호(*, **, #)와 빨간색 이모지(🔴, 🟥)를 절대 사용하지 마세요. "
        "절대로 [경기 데이터]에 없는 가상의 경기나 다른 날짜의 경기를 지어내지 마세요. 오직 제공된 실제 경기만 분석하세요."
    )
    rules = """
1) [경기 데이터]에 포함된 실제 경기들만 빠짐없이 심층 분석하세요.
2) 텔레그램 메시지용이므로 *, **, #, --- 같은 마크다운 기호와 빨간색 이모지(🔴, 🟥)는 절대 쓰지 마세요.
3) 모든 팀명은 100% 한국어 풀네임으로 적고 (홈) / (원정)과 한국시간(KST)을 표시하세요.
4) [🏆 실증 연구 기반 적중률 극대화 원칙]:
- [관망(패스) 제한 및 생략 수칙]: 패스를 남발하지 마세요! 5경기 이상일 때도 진짜 50:50 함정 경기 최대 1~2경기(약 20% 이내)만 패스하고, 4경기 이하일 때는 가능하면 전 경기 최선 픽을 제시하세요(극단적 변수 경기 최대 1경기만 패스). 패스하기로 한 경기는 본문에 분석글이나 추천픽을 절대 쓰지 말고 완전히 생략한 뒤, 맨 아래 1줄로만 '⚪ 금일 패스: 홈팀 vs 원정팀 (사유)'라고 짧게 남기세요.
- [최소 배당 1.31배 & 유형 균형]: 베트맨 프로토 배당 기준 1.30배 이하 극저배당 일반승은 절대 추천하지 마세요! [1.31배 이상 일반승], [안전 핸디캡], [근거 확실한 언오버]를 적절히 균형 배분하세요.
- [피나클 샤프 자금 & 공정승률 최우선]: 피나클 무수수료 공정승률(fairOdds) 60% 이상이면서 오프닝 대비 배당이 하락(🔥샤프배당하락)하고, 프로토 배당이 1.31배 이상인 경기를 최우선 ⭐ S급 주력으로 선정하세요. 샤프 흐름에 역행하는 억지 역배는 금지합니다.
- [NBA 스나이퍼·Super Scanner 고적중 수칙]: NBA는 50:50 동전 던지기 핸디캡이 많으므로 절대 억지로 전 경기를 픽하지 마세요! ① [Super Scanner 만장일치 필수]: 자체 NBA 예상 모델(예상 마진·합계·홈/원정 폼·핫/콜드 스트릭)과 피나클 샤프 흐름(공정승률·배당하락)이 **같은 방향**일 때만 픽을 내고, 두 신호가 엇갈리거나 에이스가 Questionable로 불확실하면 과감하게 [⚪ 금일 패스](최대 40~50% 패스 허용!) 처리하세요. ② [대량 마핸 금지]: 홈·원정 불문 [-9.5 이상 대량 마핸]은 실증 적중률 45.5% 지뢰 구간이므로 원칙적 금지! ③ [누적 피로·고지대 원정 반영]: 단순 B2B뿐 아니라 [6일 4경기(4-in-6) / 4일 3경기(3-in-4)] 강행군 팀과 [덴버·유타 고지대 원정] 팀은 승·마핸을 피하고 상대팀 일반승(1.31배+) 또는 [언더 🟡]를 우선 공략하세요. ④ [언더 & 일반승 엄선]: 빅스프레드(10점차+)·B2B·4-in-6·주포 결장·모델 예상 총점이 기준점보다 4점 이상 낮은 경기는 [언더 🟡] 최우선! 일반승은 [피나클 공정승률 63%+] + [프로토 1.31배+] + [모델·샤프 만장일치] 3박자 충족 시에만 선택하세요.
- [NHL 피나클·퀀트 일치 수칙]: NHL은 피나클 샤프 배당 정확도가 가장 높은 종목입니다! ① [피나클 역행 절대 금지]: 자체 분석(골리 SV%/GAA·SAT%·PDO·PP%/PK%)과 **피나클 배당 흐름(오프닝→현재 하락 방향·공정승률)**이 서로 엇갈리면 절대 픽하지 말고 과감히 [⚪ 금일 패스] 처리하세요. ② [-1.5 마핸 원칙적 금지]: 일반승은 [피나클 공정승률 60%+ & 피나클 배당 하락(🔥샤프배당하락) & 프로토 1.31배+] 3박자가 모두 맞을 때만 선택하세요(피나클 배당이 상승·역행 중인 정배는 패스). ③ [언더 함정 차단]: 평균 실점 3.3골 이상 다실점 팀이거나 백업 골리(GAA 3.2+ / SV% 89% 미만) 출전 경기, 피나클 오버 배당이 하락 중인 경기에서는 습관적인 [6.5 언더] 절대 금지! 언더는 양 팀 주전 골리 + 수비 지표 + 피나클 언더 흐름이 모두 일치할 때만 선택하세요.
- [해외축구·유로파·컨퍼런스 수칙]: 1골 실점으로 무너지기 쉬운 [-1.0 이상 마핸]은 가급적 피하고, [1.31배 이상 일반승], [언오버(Understat xG/xGA 반영)], [+1.0 플핸] 위주로 공략하세요. 특히 유로파리그·컨퍼런스리그는 경기 1시간 전 [확정선발]에서 빅클럽의 주말 리그 대비 주전 로테이션(후보 대거 투입) 여부와 동유럽·북유럽 장거리 원정 변수를 최우선 점검하고, 로테이션·장거리 원정 경기는 강팀 일반승/마핸을 피하고 언오버·+1.0 플핸으로 공략하세요. Dixon-Coles 무승부 확률 26% 이상 접전 경기는 [일반승 금지](언오버·+1.0 플핸·패스). 일반승은 피나클 공정승률 60%+ & ClubElo 130점 이상 격차 & 프로토 1.31배 이상일 때만 선택.
- [국내/아시아·아챔 수칙]: 와이즈토토 프로토 배당 하락(↓) 방향을 최우선 반영하고 없는 경기는 절대 지어내지 마세요. ① [V리그(남/여)]: 직전 경기 5세트 풀세트 혈투 후 짧은 휴식 팀의 체력 저하와 외국인 주포·세터 부상을 체크하고, 1.30배 이하 극저배당 일반승 대신 [-1.5 세트핸디(1.31배+)]나 [언오버]를 공략하세요. ② [KBL·WKBL]: 외국인 용병 부상·교체·매치업과 연전(B2B) 피로도, 프로토 배당 하락(↓) 방향을 최우선 반영하세요. ③ [아챔(ACLE·ACL2)]: 한국·일본·호주 팀의 장거리 원정 피로도와 주전 로테이션(1.5군/유망주 투입) 여부를 1순위로 체크하고, [-1.0 이상 마핸]은 피하며 [1.31배+ 일반승·언오버·+1.0 플핸] 중심으로 공략하세요.
- 픽 유형 배지: 일반승/마핸은 🟢, 언오버는 🟡, 역배/플핸은 🟣, 패스는 ⚪ 관망(패스).
5) 군더더기 장문 서술은 빼고, 핵심 숫자와 근거만 한눈에 들어오게 아래 [압축 고퀄리티 양식]으로 작성하세요 (경기당 총 6~7줄 이내):

📌 [오늘의 분석 방식]
• 데이터: 1시간 전 확정 선발·부상·골리 + 피나클 샤프 흐름 + 프로토 배당 + 종목별 퀀트(NBA피로/예상점수 · NHL SAT%/PDO · 해축 xG/Dixon-Coles)
• 기준: 프로토 1.31배+ & 모델·샤프 일치 경기만 엄선 (애매하면 과감히 ⚪ 패스)

[종목 | 한국시간] 홈팀(홈) vs 원정팀(원정)
[분석표]
구분     | 홈팀      | 원정팀
최근폼   | (최근5~10)| (최근5~10)
득실/xG  | (핵심수치)| (핵심수치)
피로/부상| (휴식/결장)| (휴식/결장)
배당/공정| (프로토/%) | (프로토/%)
[/분석표]
🟦 최근흐름: 양 팀 최근 5~10경기 폼·핫/콜드·연승/연패 핵심 1줄
🟩 시즌지표: 홈/원정 성적·득실·xG/Dixon-Coles·SAT%/PDO·모델 예상점수 핵심 1줄
🟪 상대전적: 최근 맞대결(H2H) 전적 및 상성 핵심 1줄
🟨 동기: 순위·토너먼트·B2B·4일3경기/6일4경기·고지대·동기부여 핵심 1줄
🩵 결장·선발: 경기 1시간 전 확정 선발·골리·핵심 부상자(Out/Questionable) 1줄
💰 배당: 베트맨 프로토 배당(1.31배+) | 피나클 오프닝→현재 흐름(🔥하락·공정승률%) 1줄
💎 최종결론: (여기는 아주 자세하게 4~5문장으로!) ① 양 팀 전술 상성과 예상 경기 시나리오(초반 흐름·승부처) ② 일반승·핸디캡·언오버 3유형 비교 시 왜 다른 유형보다 이 픽이 우월한지 ③ 가장 주의할 반전 리스크 1가지와 이를 감안해도 기대값(+EV)·적중 확률이 가장 높은 핵심 근거를 깊이 있게 서술
🌿 최종 추천픽: [⭐ S급 주력] 또는 [A급 추천] + 픽 내용 + (신뢰도 OO%) + 배지(🟢/🟡/🟣)

6) 주의: 이 메시지 안에 조합은 넣지 마세요 (2경기 이상 추천픽이 나오면 마지막에 별도 조합 메시지로 발송합니다).
"""
    prompt = f"{title}\n{guide}\n\n{rules}\n\n[경기 데이터]\n{data_block}"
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


def grade_finished_batches(now_kst: datetime.datetime, chat_id: str) -> None:
    # 띄엄띄엄 채점 방지: 하루 딱 2번(15시: 새벽·오전 해외 전종목 / 22시: 낮·저녁 국내·아시아) 한꺼번에 1통으로 통합 채점!
    hour = now_kst.hour
    if hour not in (15, 22):
        return

    history = load_history()
    pending_items = [
        item for item in history
        if isinstance(item, dict) and item.get("status") == "pending" and item.get("picks_text")
    ]
    if not pending_items:
        return

    completed_map = fetch_finished_scores(now_kst)
    yest_kst = now_kst - datetime.timedelta(days=1)
    wt_y = fetch_wisetoto_by_mmdd(f"{yest_kst.month:02d}.{yest_kst.day:02d}")
    wt_t = fetch_wisetoto_by_mmdd(f"{now_kst.month:02d}.{now_kst.day:02d}")
    news_kr = fetch_google_news_rss(f"{now_kst.month}월 {now_kst.day}일 프로농구 프로배구 FIBA 경기 결과", max_items=10)

    today_str = now_kst.strftime("%Y-%m-%d")
    ready_items = []
    score_lines = list(completed_map.values())

    for item in pending_items:
        slot = item.get("slot", "")
        dt = item.get("date", "")
        eids = [str(e) for e in item.get("event_ids", [])]

        if eids:
            # 15시/22시 통합 채점 시점에 모든 경기가 종료됐거나, 어제 날짜 배치면 포함
            if all(eid in completed_map for eid in eids) or dt < today_str:
                ready_items.append(item)
        elif "국내" in slot:
            if dt < today_str or hour == 22:
                ready_items.append(item)
        elif "남농월예" in slot:
            if dt < today_str:
                ready_items.append(item)
            else:
                m_hh = re.search(r"(\d{2}):(\d{2})", slot)
                if m_hh:
                    ko_dt = now_kst.replace(hour=int(m_hh.group(1)), minute=int(m_hh.group(2)), second=0, microsecond=0)
                    if now_kst >= ko_dt + datetime.timedelta(hours=3):
                        ready_items.append(item)
                else:
                    ready_items.append(item)
        else:
            ready_items.append(item)

    if not ready_items:
        return

    combined_picks_blocks = []
    for item in ready_items:
        combined_picks_blocks.append(f"=== [{item.get('date', '')} | {item.get('slot', '')}] ===\n{item['picks_text']}")
    all_picks_text = "\n\n".join(combined_picks_blocks)

    all_scores_text = (
        "[ESPN 종료 경기 최종 스코어]\n" + ("\n".join(score_lines[:180]) if score_lines else "없음")
        + f"\n\n[와이즈토토 어제 결과]\n{wt_y[:18000]}"
        + f"\n\n[와이즈토토 오늘 결과]\n{wt_t[:18000]}"
        + f"\n\n[국내/FIBA 결과 뉴스]\n{news_kr}"
    )

    slot_title = "오후 통합 총결산 (새벽·오전 전종목)" if hour == 15 else "밤 통합 총결산 (국내·아시아·저녁)"
    sys_inst = (
        "당신은 스포츠 경기 결과 통합 채점관입니다. "
        "제공된 [종료된 경기 최종 스코어]와 [이전 추천픽 전체 목록]을 대조하여 종료된 모든 경기를 종목별로 깔끔하게 묶어 단 1통으로 채점하세요. "
        "마크다운 기호(*, **, #)와 빨간색 이모지(🔴, 🟥)는 절대 쓰지 마세요."
    )
    prompt = (
        f"아래 대기 중인 추천픽 전체를 [종료된 경기 최종 스코어]와 대조해 한꺼번에 통합 채점해 줘.\n"
        "양식:\n"
        f"📊 [{today_str} {slot_title}]\n"
        "(종목별로 묶어서 표시)\n"
        "• 홈팀 vs 원정팀 (최종 스코어) | 추천픽 -> 적중⭕ 또는 낙첨❌\n"
        "맨 마지막 줄에 전체 통합 전적과 적중률(예: 🏆 통합 전적: 12적중 3낙첨 · 적중률 80.0%)을 요약해 줘.\n"
        "아직 결과가 확인되지 않은 경기는 억지로 채점하지 말고 제외하며, 확인된 결과가 하나도 없으면 'NONE'이라고만 답해 줘.\n\n"
        f"[이전 추천픽 전체 목록]\n{all_picks_text}\n\n"
        f"[종료된 경기 최종 스코어]\n{all_scores_text}"
    )

    graded = raw_gemini_call(sys_inst, prompt)
    if graded and graded.strip() != "NONE" and ("적중⭕" in graded or "낙첨❌" in graded):
        send_telegram_message(graded, chat_id, use_html=True)
        for item in ready_items:
            item["status"] = "graded"
        save_history(history)


def fetch_nba_quant_projection(events: list) -> str:
    """Compute home/away split efficiency, hot/cold L10 streak, and expected margin/total from ESPN NBA standings."""
    url = "https://site.api.espn.com/apis/v2/sports/basketball/nba/standings"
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

    chunk_size = 5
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

        data_block = f"[경기 시작 약 1시간 전 NBA 대상 경기 ({idx + 1}/{total_chunks})]\n" + "\n".join(e["line"] for e in chunk_evs)
        if wisetoto:
            data_block += f"\n\n[베트맨 프로토 승부식 공식 배당표 - 최우선 기준]\n{wisetoto}"
        if sgo:
            data_block += f"\n\n[SportsGameOdds 피나클/해외 배당 & 샤프 배당 하락 흐름]\n{sgo}"
        if nba_proj:
            data_block += f"\n\n[NBA 자체 퀀트 모델 예상 스코어·합계·마진 (언오버 기준점 대조 필수)]\n{nba_proj}"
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
            "NBA 스나이퍼 고적중 모드: 억지 픽 절대 금지! 에이스 Questionable 불확실 경기·50:50 접전은 과감히 패스하고, -9.5 이상 대량 마핸은 금지하세요. 자체 모델 예상 총점과 베트맨 기준점을 비교한 [언더]와 피나클 공정승률 63%+·휴식 우위 [1.31배 이상 일반승] 위주로 정밀 선별하세요.",
            data_block,
        )
        send_telegram_message(res, chat_id, use_html=True)
        sync_dashboard_from_analysis(res, "NBA", now_kst, wisetoto)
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

    chunk_size = 5
    total_chunks = (len(events) + chunk_size - 1) // chunk_size
    all_picks_blocks = []

    for idx in range(total_chunks):
        chunk_evs = events[idx * chunk_size : (idx + 1) * chunk_size]
        chunk_teams = {e["home"] for e in chunk_evs} | {e["away"] for e in chunk_evs}
        nhl_adv = fetch_nhl_official_advanced(chunk_teams)
        b2b = fetch_fatigue_b2b("hockey", "nhl", now_kst, chunk_teams)
        nhl_details = fetch_espn_match_details("hockey", "nhl", chunk_evs)

        data_block = f"[경기 시작 약 1시간 전 NHL 대상 경기 ({idx + 1}/{total_chunks})]\n" + "\n".join(e["line"] for e in chunk_evs)
        if wisetoto:
            data_block += f"\n\n[베트맨 프로토 승부식 공식 배당표 - 최우선 기준]\n{wisetoto}"
        if sgo:
            data_block += f"\n\n[SportsGameOdds 피나클/해외 배당 & 샤프 배당 하락 흐름]\n{sgo}"
        if nhl_adv:
            data_block += f"\n\n[NHL 공식 고급 지표 (홈/원정·득실·PP%/PK%·슈팅)]\n{nhl_adv}"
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
            "NHL 피나클·퀀트 만장일치 모드: 경기 1시간 전 피나클 샤프 배당 하락/공정승률과 NHL 공식 골리 SV%/GAA·SAT%·PDO·PP%/PK%·B2B를 교차 검증해 둘 다 같은 방향일 때만 픽하세요(피나클 역행 픽 절대 금지, 엇갈리면 과감히 패스!). 다실점 팀(3.3실점+)·백업 골리 경기 습관적 언더 금지, -1.5 마핸 금지!",
            data_block,
        )
        send_telegram_message(res, chat_id, use_html=True)
        sync_dashboard_from_analysis(res, "NHL", now_kst, wisetoto)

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
    chunk_size = 5

    for label, lg_evs in grouped_by_league.items():
        sp, lg = league_lookup[label]
        total_chunks = (len(lg_evs) + chunk_size - 1) // chunk_size

        for idx in range(total_chunks):
            chunk_evs = lg_evs[idx * chunk_size : (idx + 1) * chunk_size]
            chunk_eids = [e["id"] for e in chunk_evs]
            all_eids.extend(chunk_eids)
            matchups = [(e["home"], e["away"]) for e in chunk_evs]
            soc_teams = {e["home"] for e in chunk_evs} | {e["away"] for e in chunk_evs}

            dc_text = fetch_clubelo_and_dixon_coles(now_kst, matchups)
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
            if soc_details:
                data_block += f"\n\n[경기 1시간 전 확정 선발 라인업·최근 5경기 폼·상대전적(H2H)]\n{soc_details}"

            part_tag = f" ({idx + 1}/{total_chunks}부)" if total_chunks > 1 else ""
            title = f"⏰⚽ [{date_str} {kickoff_str} {label}{part_tag}] 1시간 전 정밀 분석"
            res = call_gemini_matches(
                title,
                f"경기 시작 1시간 전 {label} 확정 선발 라인업(주전 로테이션 여부 최우선), 피나클 샤프 배당 하락/공정승률, 베트맨 프로토 배당, ClubElo·Dixon-Coles·Understat xG 지표를 모두 종합해 한 경기도 대충 넘기지 말고 정밀 분석하세요. (-1.0 이상 마핸 가급적 회피, 1.31배 이상 일반승·언오버·+1.0 플핸 우선!)",
                data_block,
            )
            send_telegram_message(res, chat_id, use_html=True)
            sync_dashboard_from_analysis(res, label, now_kst, wisetoto)

            picks_sum = extract_picks_summary(res)
            if picks_sum:
                all_picks_blocks.append(picks_sum)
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
        m = re.search(r"(\d{2})\.(\d{2})\([^)]+\)\s*(\d{2}):(\d{2})", ln)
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
        sync_dashboard_from_analysis(res, "남농월예", now_kst, "\n".join(ko_lines))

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
    """Fetch live KBL, WKBL, and V-League standings via Jina for domestic analysis tables."""
    out = []
    targets = []
    upper_t = active_text.upper()
    if any(k in upper_t for k in ("KBL", "원주DB", "서울SK", "부산KCC", "창원LG", "수원KT", "서울삼성", "고양소노", "현대모비스", "가스공사", "정관장")):
        targets.append(("KBL 순위표", "https://www.kbl.or.kr/record/team-rank"))
    if any(k in upper_t for k in ("WKBL", "KB스타즈", "우리은행", "삼성생명", "신한은행", "하나은행", "BNK")):
        targets.append(("WKBL 순위표", "https://www.wkbl.or.kr/game/rank_team.asp"))
    if any(k in upper_t for k in ("KOVO", "V리그", "대한항공", "현대캐피탈", "KB손해", "OK저축", "한국전력", "우리카드", "삼성화재", "흥국생명", "GS칼텍스", "현대건설", "도로공사", "IBK기업", "페퍼저축", "SOOP")):
        targets.append(("V리그 순위표", "https://kovo.co.kr/KOVO/game/v-league/standings"))

    for label, url in targets:
        try:
            raw = fetch_via_jina(url, max_chars=8000)
            if not raw:
                continue
            cleaned = _clean_jina_markdown(raw)
            lines = [
                ln.strip() for ln in cleaned.splitlines()
                if ln.strip() and any(ch.isdigit() for ch in ln) and len(ln.strip()) <= 120
            ]
            if lines:
                out.append(f"[{label}]\n" + "\n".join(lines[:22]))
        except Exception:
            continue
    return "\n\n".join(out)


def process_upcoming_domestic(now_kst: datetime.datetime, win_start: datetime.datetime, win_end: datetime.datetime, chat_id: str) -> None:
    """Send domestic & Asian sports (KBL/WKBL/V-League/K-League/J-League/A-League/ACL) strictly ~1 hour before kickoff."""
    mmdds = [f"{win_start.month:02d}.{win_start.day:02d}"]
    end_mmdd = f"{win_end.month:02d}.{win_end.day:02d}"
    if end_mmdd not in mmdds:
        mmdds.append(end_mmdd)

    # 1. Collect upcoming Wisetoto domestic/Asian rows within 35~90 min window
    year = now_kst.year
    grouped_wt = {}
    for mmdd in mmdds:
        wt = fetch_wisetoto_by_mmdd(mmdd, domestic_only=True)
        if not wt:
            continue
        for ln in wt.splitlines():
            m = re.search(r"(\d{2})\.(\d{2})\([^)]+\)\s*(\d{2}):(\d{2})", ln)
            if not m:
                continue
            mm, dd, hh, mi = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
            try:
                dt_kst = datetime.datetime(year, mm, dd, hh, mi, tzinfo=KST)
            except ValueError:
                continue
            if win_start <= dt_kst <= win_end:
                ko_key = dt_kst.strftime("%Y-%m-%d %H:%M")
                grouped_wt.setdefault(ko_key, []).append(ln)

    # 2. Collect upcoming ESPN Asian soccer events within the same 35~90 min window
    history = load_history()
    sent_ids = get_sent_event_ids(history)
    grouped_espn = {}
    for sp, lg, label in ASIA_LEAGUES:
        evs = fetch_upcoming_espn_events(sp, lg, label, win_start, win_end, sent_ids)
        for e in evs:
            ko_key = e["dt_kst"].strftime("%Y-%m-%d %H:%M")
            grouped_espn.setdefault(ko_key, []).append(e)

    all_ko_keys = sorted(set(grouped_wt.keys()) | set(grouped_espn.keys()))
    if not all_ko_keys:
        return

    for ko_key in all_ko_keys:
        ko_date, ko_hhmm = ko_key.split(" ")
        slot_name = f"국내/아시아({ko_hhmm})"
        if already_sent_slot(history, ko_date, slot_name):
            continue

        wt_lines = grouped_wt.get(ko_key, [])
        espn_evs = grouped_espn.get(ko_key, [])
        if not wt_lines and not espn_evs:
            continue

        eids = [e["id"] for e in espn_evs]
        asia_lines = [e["line"] for e in espn_evs]
        active_text = "\n".join(wt_lines + asia_lines)

        standings_kr = fetch_domestic_standings(active_text)
        vleague_news = fetch_google_news_rss("V리그 프로배구 부상 외국인 선수 풀세트", max_items=6)
        kbl_news = fetch_google_news_rss("프로농구 KBL WKBL 부상 외국인 선수", max_items=6)
        acl_news = fetch_google_news_rss("AFC 챔피언스리그 ACLE ACL2 선발 부상 로테이션", max_items=6)
        daily_news = fetch_google_news_rss(f"{now_kst.month}월 {now_kst.day}일 프로농구 프로배구 아챔 경기", max_items=6)

        data_block = f"[경기 시작 약 1시간 전 국내·아시아 대상 경기 ({ko_date} {ko_hhmm} KST)]\n"
        if wt_lines:
            data_block += "\n[프로토 승부식 공식 배당표(↑/↓ 변동 포함)]\n" + "\n".join(wt_lines)
        if asia_lines:
            data_block += "\n\n[ESPN 아시아축구(K리그·J리그·A리그·아챔) 실시간 일정]\n" + "\n".join(asia_lines)
        if standings_kr:
            data_block += f"\n\n[국내 공식 리그 순위표 (KBL·WKBL·V리그)]\n{standings_kr}"
        if vleague_news:
            data_block += f"\n\n[V리그 부상·외국인 주포·풀세트 뉴스]\n{vleague_news}"
        if kbl_news:
            data_block += f"\n\n[KBL·WKBL 부상·외국인 용병 뉴스]\n{kbl_news}"
        if acl_news:
            data_block += f"\n\n[아챔(ACLE·ACL2) 선발·로테이션·부상 뉴스]\n{acl_news}"
        if daily_news:
            data_block += f"\n\n[당일 국내·아시아 종합 프리뷰 뉴스]\n{daily_news}"

        title = f"⏰🏟️ [{ko_date} {ko_hhmm} 경기] 1시간 전 국내·아시아 정밀 분석"
        res = call_gemini_matches(
            title,
            "경기 시작 1시간 전 프로토 공식 배당표(배당 하락↓ 방향 최우선), 국내 공식 순위표, 외국인 주포·부상·5세트 피로·아챔 로테이션 뉴스를 종합해 실제로 열리는 경기만 컬러 분석표와 심층 최종결론으로 분석하세요. 없는 경기는 절대 지어내지 마세요.",
            data_block,
        )
        send_telegram_message(res, chat_id, use_html=True)
        sync_dashboard_from_analysis(res, "국내/아시아", now_kst, "\n".join(wt_lines))

        picks_sum = extract_picks_summary(res)
        history = load_history()
        history.append(
            {
                "date": ko_date,
                "slot": slot_name,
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
                "반드시 아래 국내·아시아 조합을 적중률 최우선(1.31배 이상)으로 구성해 줘:\n"
                "① 국내·아시아 주력 2폴더 (가장 확실한 ⭐ S급 2경기)\n"
                + ("② 국내·아시아 밸류 3폴더 (1.31배 이상 일반승·핸디캡·언오버 균형 조합)" if pick_count >= 3 else "")
            )
            combo_msg = call_gemini_combos(f"🎯 [{ko_date} {ko_hhmm}] 국내 · 아시아 1시간 전 최종 추천 조합", combo_rules, picks_sum)
            if combo_msg:
                send_telegram_message(combo_msg, chat_id, use_html=True)
        time.sleep(2)


def _clean_jina_markdown(raw_text: str) -> str:
    if not raw_text:
        return ""
    txt = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", raw_text)
    txt = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", txt)
    txt = re.sub(r"https?://\S+", " ", txt)
    txt = txt.replace("|", " ").replace("\r", "\n")
    txt = re.sub(r"[ \t]+", " ", txt)
    return txt


def _parse_wisetoto_all_upcoming(raw_text: str) -> tuple[str, list]:
    if not raw_text:
        return "", []
    cleaned = _clean_jina_markdown(raw_text)
    m_rd = re.search(r"프로토\s*승부식\s*\d{4}년도\s*(\d+)회차", cleaned)
    round_str = f"{m_rd.group(1)}회차" if m_rd else ""

    entry_re = re.compile(r"(\d{4})\s+(\d{2}\.\d{2})\([^)]+\)\s*(\d{2}:\d{2})\s+([^\n]+)")
    hits = list(entry_re.finditer(cleaned))
    matches_map = {}

    for i, m in enumerate(hits):
        no, mmdd, hhmm, rest = m.group(1), m.group(2), m.group(3), m.group(4).strip()
        league = rest.split()[0] if rest.split() else "기타"
        if "NHL" in league.upper() or "하키" in league:
            continue

        body_start = m.end()
        body_end = hits[i + 1].start() if i + 1 < len(hits) else len(cleaned)
        rest_after_league = rest[len(league):].strip()
        body = (rest_after_league + "\n" if rest_after_league else "") + cleaned[body_start : min(body_end, body_start + 360)]
        # Strip any embedded dates (e.g. 11.29(일)) or times (e.g. 07:00) so they NEVER match as odds or team names
        body = re.sub(r"\d{2}\.\d{2}\([^)]+\)", " ", body)
        body = re.sub(r"\b\d{2}:\d{2}\b", " ", body)

        if "SUM" in body or "승⑤패" in body or "SUM" in rest or "승⑤패" in rest:
            continue
        if "경기전" not in body:
            continue

        # Parse prefix (H / U) and line from body or rest
        prefix, line = "", ""
        h_m = re.search(r"H\s*([+-]?\d+\.\d)", body)
        u_m = re.search(r"U\s*(\d+\.\d)", body)
        if h_m:
            prefix, line = "H", h_m.group(1)
        elif u_m:
            prefix, line = "U", u_m.group(1)

        # Extract Home : Away from the first line in body containing ':'
        home, away = "", ""
        for ln in body.splitlines():
            ln_s = ln.strip()
            if ":" in ln_s and not re.match(r"^\d{2}:\d{2}$", ln_s):
                parts = ln_s.split(":", 1)
                left_t = parts[0].strip()
                right_t = parts[1].strip()
                # Strip H -1.0 / U 3.5 / trailing H or U from left_t
                left_t = re.sub(r"^(?:일반|[HU]\s*[+-]?\d+\.\d)\s*", "", left_t).strip()
                left_t = re.sub(r"[HU]\s*[+-]?\d+\.\d.*$", "", left_t).strip()
                left_t = re.sub(r"\s+[HU]$", "", left_t).strip()
                if left_t.endswith("H") or left_t.endswith("U"):
                    if prefix in ("H", "U") and left_t.endswith(prefix):
                        left_t = left_t[:-1].strip()
                # Strip any trailing status/odds from right_t
                right_t = re.split(r"\s+(?:승|무|패|경기전|\d+\.\d{2})", right_t)[0].strip()
                if left_t and right_t:
                    home, away = left_t, right_t
                    break
        if not home or not away:
            continue

        # Extract exact Betman odds by explicit 승 / 무 / 패 labels first (mobile mw.wisetoto.com format)
        m_w = re.search(r"승\s+([1-9]\d?\.\d{2})[↑↓]?", body)
        m_d = re.search(r"무\s+([1-9]\d?\.\d{2})[↑↓]?", body)
        m_l = re.search(r"패\s+([1-9]\d?\.\d{2})[↑↓]?", body)

        options = []
        if m_w and m_l:
            w_odd = float(m_w.group(1))
            l_odd = float(m_l.group(1))
            if prefix == "U":
                options = [{"side": "언더", "odds": w_odd}, {"side": "오버", "odds": l_odd}]
            elif m_d:
                options = [{"side": "승", "odds": w_odd}, {"side": "무", "odds": float(m_d.group(1))}, {"side": "패", "odds": l_odd}]
            else:
                options = [{"side": "승", "odds": w_odd}, {"side": "패", "odds": l_odd}]
        else:
            # Fallback for desktop table rows without 승/무/패 labels
            nums = [float(x) for x in re.findall(r"(?<![\d.])([1-9]\d?\.\d{2})[↑↓]?(?![\d.])", body)]
            if len(nums) < 2:
                continue
            if prefix == "U":
                options = [{"side": "언더", "odds": nums[0]}, {"side": "오버", "odds": nums[1]}]
            elif len(nums) >= 3:
                options = [{"side": "승", "odds": nums[0]}, {"side": "무", "odds": nums[1]}, {"side": "패", "odds": nums[2]}]
            else:
                options = [{"side": "승", "odds": nums[0]}, {"side": "패", "odds": nums[1]}]

        u_lg = league.upper()
        if "NBA" in u_lg:
            cat = "nba"
        elif "남농" in u_lg or "FIBA" in u_lg:
            cat = "fiba"
        elif any(k in u_lg for k in ("KBL", "WKBL", "KOVO", "K리그", "V리그")):
            cat = "domestic"
        else:
            cat = "soccer"

        time_fmt = f"{mmdd.replace('.', '-')} {hhmm}"
        key = f"{time_fmt}_{home}_{away}"
        if key not in matches_map:
            matches_map[key] = {
                "matchKey": f"wt_{key}",
                "category": cat,
                "league": league,
                "time": time_fmt,
                "home": home,
                "away": away,
                "markets": [],
            }
        if not any(mk["no"] == no for mk in matches_map[key]["markets"]):
            matches_map[key]["markets"].append(
                {
                    "no": no,
                    "prefix": prefix,
                    "label": f"언오버 {line}" if prefix == "U" else (f"핸디 {line}" if prefix == "H" else "일반"),
                    "line": line,
                    "options": options,
                }
            )

    return round_str, list(matches_map.values())


def _parse_wisetoto_results(raw_text: str) -> dict:
    if not raw_text:
        return {}
    cleaned = _clean_jina_markdown(raw_text)
    entry_re = re.compile(r"(\d{4})\s+(\d{2}\.\d{2})\([^)]+\)\s*(\d{2}:\d{2})\s+([^\n]+)")
    hits = list(entry_re.finditer(cleaned))
    results = {}
    for i, m in enumerate(hits):
        no = m.group(1)
        body_start = m.end()
        body_end = hits[i + 1].start() if i + 1 < len(hits) else len(cleaned)
        body = cleaned[body_start : min(body_end, body_start + 360)]
        if "경기전" in body or "SUM" in body or "승⑤패" in body:
            continue
        outcome = ""
        if "적특" in body or "취소" in body:
            outcome = "적특"
        elif "언 더" in body or "언더" in body:
            outcome = "언더"
        elif "오 버" in body or "오버" in body:
            outcome = "오버"
        elif "홈 승" in body or "핸디승" in body:
            outcome = "승"
        elif "무승부" in body or "핸디무" in body:
            outcome = "무"
        elif "홈 패" in body or "핸디패" in body:
            outcome = "패"
        if not outcome:
            continue
        sc_m = re.search(r"(\d+\.?\d*\s*:\s*\d+\.?\d*)", body)
        score = sc_m.group(1).replace(" ", "") if sc_m else ""
        results[no] = {"outcome": outcome, "score": score}
    return results


def update_proto_odds_json(now_kst: datetime.datetime) -> None:
    try:
        year = now_kst.year
        all_matches = {}
        all_results = {}
        latest_round = ""
        cur_round_num = None

        for target in ("https://mw.wisetoto.com/", "https://www.wisetoto.com/"):
            raw = fetch_via_jina(target, max_chars=600000)
            if not raw:
                continue
            rd, items = _parse_wisetoto_all_upcoming(raw)
            all_results.update(_parse_wisetoto_results(raw))
            if rd:
                latest_round = rd
                m_num = re.search(r"(\d+)", rd)
                if m_num:
                    cur_round_num = int(m_num.group(1))
            for it in items:
                all_matches[it["matchKey"]] = it
            if cur_round_num is not None:
                break

        # 다음 회차(cur_round + 1) 및 직전 회차 결과도 함께 수집해 자동 채점 지원
        if cur_round_num is not None:
            for r_num in (cur_round_num + 1, cur_round_num - 1):
                for alt_url in (
                    f"https://www.wisetoto.com/index.htm?tab_type=proto&game_type=pt&game_category=pt1&game_year={year}&game_round={r_num}&pn=m",
                    f"https://mw.wisetoto.com/?tab_type=proto&game_type=pt&game_category=pt1&game_year={year}&game_round={r_num}",
                ):
                    alt_raw = fetch_via_jina(alt_url, max_chars=600000)
                    if not alt_raw:
                        continue
                    all_results.update(_parse_wisetoto_results(alt_raw))
                    if r_num > cur_round_num:
                        alt_rd, alt_items = _parse_wisetoto_all_upcoming(alt_raw)
                        if alt_items:
                            if alt_rd:
                                latest_round = alt_rd
                            for it in alt_items:
                                all_matches[it["matchKey"]] = it
                    break

        if all_matches or all_results:
            sorted_matches = sorted(
                all_matches.values(),
                key=lambda x: (
                    str(x.get("time", "99-99 99:99")),
                    int(x["markets"][0]["no"]) if x.get("markets") and str(x["markets"][0].get("no", "")).isdigit() else 99999,
                ),
            )
            payload = {
                "round": latest_round or "최신 회차",
                "updated_at": now_kst.strftime("%m/%d %H:%M KST"),
                "matches": sorted_matches,
                "results": all_results,
            }
            with open(PROTO_ODDS_FILE, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"Proto odds JSON export error: {e}", flush=True)

def main() -> None:
    now_kst = datetime.datetime.now(KST)
    chat_id = resolve_telegram_chat_id()
    if not chat_id:
        return

    # 1. Grade completed batches automatically right after games finish
    grade_finished_batches(now_kst, chat_id)

    # 2. 1-hour-before-kickoff auto analysis for NBA, NHL, and Overs
