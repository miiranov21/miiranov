"""Автопилот: отбор → ревью (Claude смотрит кадры) → монтаж под площадки → проверка результата → публикация
в окна из стратегии «Доктора шортсов» → негодное в архив. Всё записывается в ленту и exchange/autopilot_log.json.

Работает в фоне из окна программы (переключатель «🤖 Автопилот»; «⏸ Пауза публикаций» останавливает только выкладку).
Без ключа Claude автопилот работает по правилам (без просмотра кадров) — это хуже, но работа не встаёт.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import time
from datetime import datetime, timedelta

from . import archive, exchange, library, paths, strategy

PLATFORMS = ("tiktok", "youtube", "instagram")
MAX_REVIEWS_PER_RUN = 6
FLAGS = 0x08000000 if os.name == "nt" else 0


# ---------- состояние ----------
def _state_file() -> str:
    return os.path.join(paths.default_work_dir(), "autopilot.json")


def load_state() -> dict:
    try:
        with open(_state_file(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"clips": {}}


def save_state(st: dict) -> None:
    tmp = _state_file() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, _state_file())


def journal(entry: dict) -> None:
    p = os.path.join(exchange.exchange_dir(), "autopilot_log.json")
    try:
        with open(p, encoding="utf-8") as f:
            items = json.load(f)
    except Exception:
        items = []
    items.append(dict(entry, time=datetime.now().isoformat(timespec="seconds")))
    with open(p, "w", encoding="utf-8") as f:
        json.dump(items[-2000:], f, ensure_ascii=False, indent=1)


# ---------- оценка и отбор ----------
def _days_old(c: dict) -> float:
    try:
        d = datetime.strptime(c.get("date", ""), "%d.%m.%Y")
        return max(0.0, (datetime.now() - d).total_seconds() / 86400)
    except ValueError:
        return 0.0


def _dur(c: dict) -> float:
    try:
        return float(c["end"]) - float(c["start"])
    except (KeyError, TypeError, ValueError):
        return 30.0


def score(c: dict, strat: dict) -> float:
    """Итоговая оценка 0–100 по весам из стратегии."""
    sc = strat.get("scoring") or {}
    w = sc.get("weights") or {}
    s = (c.get("score10") or 5) * float(w.get("rating", 6))
    ai = c.get("ai_score")
    s += (float(ai) if isinstance(ai, (int, float)) else (c.get("score10") or 5)) * float(w.get("ai_score", 3))
    if c.get("caption"):
        s += float(w.get("has_hook", 10))
    days = _days_old(c)
    if days > 3:
        s -= (days - 3) * float(w.get("stale_penalty_per_day_over_3", 5))
    else:
        s += (3 - days) * float(w.get("fresh_bonus_per_day_under_3", 0))
    s *= float((sc.get("streamer_weights") or {}).get((c.get("channel") or "").lower(), 1.0))
    d = _dur(c)
    if d < 7 or d > 60:
        s -= 15
    pol = c.get("policy") or {}
    if any(i.get("severity") == "high" for i in pol.get("issues", [])) and not pol.get("fixed"):
        s -= 25
    return max(0.0, min(100.0, s))


def already_posted(c: dict, clips: list[dict]) -> bool:
    """Уже выложено: отметка «выложено», запись о публикации или тот же момент стрима уже выложен другим клипом
    (например, его нарезал друг или клип перерезали)."""
    if any((c.get("posted") or {}).values()):
        return True
    pub = _published_cache()
    if os.path.normpath(c["path"]) in pub:
        return True
    m = float(c.get("moment", c.get("start", 0)) or 0)
    key = c.get("vod_url") or ""
    if not key:
        return False
    for o in clips:
        if o is c or (o.get("vod_url") or "") != key:
            continue
        if (any((o.get("posted") or {}).values()) or os.path.normpath(o["path"]) in pub) \
                and abs(float(o.get("moment", o.get("start", 0)) or 0) - m) < 25:
            return True
    return False


_PUB = {"t": 0.0, "data": set()}


def _published_cache() -> set:
    if time.time() - _PUB["t"] > 30:
        try:
            _PUB["data"] = {os.path.normpath(k) for k, v in library.load_published().items()
                            if any(pl in v for pl in ("tiktok", "youtube", "instagram"))}
        except Exception:
            _PUB["data"] = set()
        _PUB["t"] = time.time()
    return _PUB["data"]


def duplicates(clips: list[dict]) -> dict:
    """Один и тот же момент стрима (тот же vod_url, момент ближе 25 с): {проигравший путь: путь победителя}."""
    out = {}
    by_vod: dict = {}
    for c in clips:
        by_vod.setdefault(c.get("vod_url") or c.get("channel"), []).append(c)
    for group in by_vod.values():
        group.sort(key=lambda c: -(c.get("_score") or 0))
        kept = []
        for c in group:
            m = float(c.get("moment", c.get("start", 0)) or 0)
            win = next((k for k in kept if abs(float(k.get("moment", k.get("start", 0)) or 0) - m) < 25), None)
            if win:
                out[c["path"]] = win["path"]
            else:
                kept.append(c)
    return out


# ---------- тексты по правилам «Доктора» ----------
def clean_text(platform: str, title: str, description: str, hashtags: list, clip: dict, strat: dict) -> dict:
    tr = strat.get("text_rules") or {}
    banned = {t.lower() for t in tr.get("banned_hashtags", [])}
    banned |= {t.lower() for t in (tr.get("cross_platform_banned") or {}).get(platform, [])}
    tags, seen = [], set()
    for t in hashtags or []:
        t = "#" + str(t).strip().lstrip("#")
        if len(t) > 1 and t.lower() not in banned and t.lower() not in seen:
            seen.add(t.lower())
            tags.append(t)
    lo, hi = (tr.get("hashtags_count") or {}).get(platform, [3, 5])
    tags = tags[:hi]
    if len(tags) < lo:
        nick = "#" + re.sub(r"\W", "", (clip.get("channel") or "").lower())
        for t in (nick, "#gta6", "#gta"):
            if len(tags) >= lo:
                break
            if t.lower() not in seen and t.lower() not in banned and len(t) > 1:
                tags.append(t)
                seen.add(t.lower())
    # хэштеги из описания тоже чистим (чтобы #fyp не пролез в тексте)
    desc = " ".join(w for w in description.split(" ") if w.lower().strip(".,!?") not in banned)
    tmax = int((tr.get("title_max") or {}).get(platform, 100))
    title = " ".join(w for w in title.split() if w.lower().strip(".,!?") not in banned
                     and not (w.startswith("#") and platform != "youtube"))
    desc = exchange.with_author(desc, clip, platform)
    return {"title": title[:tmax].strip(), "description": desc, "hashtags": tags}


# ---------- Claude: ревью и проверка ----------
def _frames(path: str, n: int = 6) -> list[str]:
    from .montage import duration
    d = duration(path) or 30
    work = os.path.join(paths.default_work_dir(), "autopilot", "frames")
    os.makedirs(work, exist_ok=True)
    out = []
    for i in range(n):
        t = d * (i + 0.5) / n
        p = os.path.join(work, f"f{i}.jpg")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", path, "-frames:v", "1",
                        "-vf", "scale=360:-2", "-q:v", "5", p], capture_output=True, creationflags=FLAGS)
        if os.path.exists(p):
            with open(p, "rb") as f:
                out.append(base64.standard_b64encode(f.read()).decode())
    return out


def _claude(system: str, text: str, images: list[str], key: str) -> dict:
    import anthropic
    content: list = []
    for i, b in enumerate(images):
        content.append({"type": "text", "text": f"Frame {i + 1}"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b}})
    content.append({"type": "text", "text": text})
    client = anthropic.Anthropic(api_key=key, max_retries=3)
    resp = client.beta.messages.create(model="claude-opus-5-5", max_tokens=6000, output_config={"effort": "low"},
                                       betas=["server-side-fallback-2026-07-01"], fallbacks="default",
                                       system=system, messages=[{"role": "user", "content": content}])
    if resp.stop_reason == "refusal":
        raise RuntimeError("модель отказалась")
    raw = next((b.text for b in resp.content if b.type == "text"), "")
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        raise RuntimeError("Claude не прислал план")
    return json.loads(m.group(0))


REVIEW_PROMPT = """You are the autopilot editor of a channel that posts vertical clips from livestreams to TikTok, YouTube Shorts and Instagram Reels.
You get frames of one clip, its transcript and data, plus the channel strategy (platform fit, risk rules, text rules, edit style).
Decide for each platform whether to post, what must be edited, and write the texts. Follow the strategy strictly:
- check every risk rule (copyright music, swearing, nudity/blood/weapons on real people, foreign watermarks/QR/links, unoriginal raw re-upload, clickbait);
  if a risk cannot be fixed with edits — do not post on that platform;
- mandatory edits from the edit style: hook text in the first 0-3 s (only if the clip has no caption plate), word-by-word subtitles
  (only if the clip has no subtitles yet), author credit top-left, loudness -14 LUFS, cut silences > 0.7 s; for promotion add zoom
  punches on peaks, loop_end, progress_bar for clips longer than 30 s; bleep swearing for YouTube and Instagram;
- texts: in the language of the streamer's speech; must include the streamer's nickname and what exactly happened; no banned hashtags,
  no other platforms' tags; hashtag counts and title lengths from text_rules.
Available edits (times in seconds of the original clip): trim{cut_start,cut_end}, cut_silence{min_gap}, speed{t0,t1,rate},
crop_out{box}, blur{t0,t1,box}, zoom{t,scale,dur}, subtitles{style:karaoke|plain,pos:center|lower_center},
replace_hook{text} (replace the caption plate already burned into the clip — use it when that caption is generic, repeats other
clips, mentions the chat/viewers, or contains swearing),
hook{text,seconds,style:plate|outline}, credit{pos,text}, progress_bar{on}, mute{t0,t1}, bleep{t0,t1}, bleep_profanity{all},
replace_audio{t0,t1,sfx:silence|whoosh}, loudness{lufs}, loop_end{crossfade}, cover{t,text}. box = [x,y,w,h] fractions 0..1.
Answer with JSON only:
{"archive": false, "reason": "short reason in Russian if archive",
 "platforms": {"tiktok": {"post": true, "why": "in Russian", "title": "...", "description": "...", "hashtags": ["#..."], "edits": [...]},
               "youtube": {...}, "instagram": {...}}}"""

CHECK_PROMPT = """You check the FINISHED version of a vertical clip before it is published on {platform}.
Look at the frames: is anything from the risk rules still visible or audible (per the transcript), is the hook readable in the first
frames, are subtitles inside safe zones (not in the bottom 20%, not in the right 15%), no black bars, credit visible but not in the way?
Answer with JSON only: {{"ok": true|false, "problems": ["in Russian"], "fix_edits": [ ...extra edits in the same format... ]}}"""


SINGLE = ("cut_silence", "subtitles", "hook", "credit", "progress_bar", "loudness", "loop_end", "cover", "trim", "cold_open",
          "pattern_interrupt", "voice_boost", "instant_replay", "freeze_wait", "sfx", "context_line")


def _end_after_peak(words: list, p: float, dur: float) -> float:
    """Конец сразу после пика: первая пауза в речи после реакции (или фраза-панчлайн), но не позже пика + 6 с."""
    ws = []
    for w in words or []:
        try:
            ws.append((float(w[0]), float(w[1])))
        except (TypeError, ValueError, IndexError):
            pass
    ws.sort()
    after = [w for w in ws if w[1] > p + 1.2]
    end = None
    for a, b in zip(after, after[1:]):
        if b[0] - a[1] >= 0.4:
            end = a[1] + 0.3
            break
    if end is None:
        end = (after[-1][1] + 0.3) if after else p + 3.0
    return max(p + 1.5, min(dur, end, p + 6.0))


def _chat_line(c: dict) -> str:
    """Наша строка-комментарий без выдумки: самая частая реакция чата на этот момент («chat: NO WAY»)."""
    from .policy import censor_text, word_kind
    for m in c.get("top_messages") or []:
        m = re.sub(r"https?://\S+|@\S+|[\U00010000-\U0010FFFF\u2600-\u27BF]", "", str(m)).strip()  # эмодзи шрифт видео не рисует
        if 2 <= len(m) <= 28 and not any(word_kind(w) for w in m.split()):
            return "chat: " + censor_text(m).upper()
    return ""


def _context_text(c: dict) -> str:
    """Строка контекста только из названия стрима — без выдумки: без эмодзи, команд, ссылок и тегов; 2–7 слов."""
    import re
    t = c.get("vod_title") or ""
    t = re.split(r"\s[|•–—-]\s|\|", t)[0]
    t = re.sub(r"https?://\S+|[@#!]\S+|\[[^\]]*\]|\([^)]*\)", " ", t)
    t = re.sub(r"[^\w\s'?!.,&:-]", " ", t)
    words = t.split()
    if len(words) < 2:
        return ""
    t = " ".join(words[:7])
    return t if len(t) <= 48 else t[:46].rsplit(" ", 1)[0] + "…"


def tricks_plan(c: dict, strat: dict, platform: str, duration: float, have: set) -> list:
    """Длина и приёмы монтажа по clip_settings «Доктора» (с твоими ✋ поверх): обрезка до target площадки
    (подводка до пика не длиннее need_context_max_sec, конец сразу после пика), паузы, зум, холодный старт,
    смена картинки, ускорение речи, голос громче игры, повтор, стоп-кадр WAIT, звуки, строка контекста.
    Приём, который вытолкнет клип за target площадки, пропускается."""
    from . import shape
    from .caption import _category
    cd = ((strat.get("clip_settings") or {}).get("defaults") or {})
    lr = shape.length_rules()
    add = []
    if c.get("compilation"):  # подборка уже смонтирована и длиннее обычного клипа (20–30 с) — не режем
        return add
    peak = float(c.get("peak", 0) or 0) - float(c.get("start", 0) or 0)
    has_peak = 0 < peak < duration
    tgt = shape.target_for(platform)
    lo, hi = tgt or shape.min_max()
    try:
        hi = min(hi, float(lr.get("max_sec") or hi))
    except (TypeError, ValueError):
        pass
    co = cd.get("cold_open") is True
    start, end = 0.0, duration
    if "trim" not in have:
        if has_peak:
            fs = ((strat.get("quality_filters") or {}).get("first_seconds") or {})
            ctx = float(fs.get("need_context_max_sec") or 3) if isinstance(fs, dict) else 3.0
            pre = ctx + 1.0 if co else 1.5  # с холодным стартом — подводка 2–4 с, без него — пик в первые 1,5 с
            if cd.get("end_on_peak") is True:
                end = _end_after_peak(c.get("words") or [], peak, duration)
            start = max(0.0, peak - pre)
            if end - start < lo + 1.5:  # короче цели площадки — добавляем хвост, потом подводку
                end = min(duration, start + lo + 1.5)
                start = max(0.0, min(start, end - lo - 1.5))
            if end - start > hi:
                end = start + hi
        elif duration > hi + 0.5:
            start, end = (duration - hi) / 2, (duration + hi) / 2
        if start > 0.3 or duration - end > 0.3:
            add.append({"type": "trim", "cut_start": round(start, 2), "cut_end": round(max(0.0, duration - end), 2)})
        else:
            start, end = 0.0, duration
    exp = end - start  # ожидаемая длина (без учёта вырезанных пауз)
    gap = cd.get("cut_silence")
    if (shape.length_rules().get("cut") or gap) and "cut_silence" not in have:
        g = float(gap) if isinstance(gap, (int, float)) and not isinstance(gap, bool) and gap > 0 else 0.7
        add.append({"type": "cut_silence", "min_gap": max(0.25, min(1.5, g))})
    cat = _category(c.get("top_messages") or [])
    room = lambda extra: exp + extra <= hi  # приём не выталкивает клип за target
    if has_peak:
        z = cd.get("punch_in_zoom")  # резкий зум на пике
        if isinstance(z, (int, float)) and not isinstance(z, bool) and z > 1 and "zoom" not in have:
            add.append({"type": "zoom", "t": round(peak, 2), "scale": float(z), "dur": 0.6})
        st = cd.get("speed_talk")  # речь до реакции — чуть быстрее
        if isinstance(st, (int, float)) and not isinstance(st, bool) and st > 1 and "speed" not in have:
            t0, t1 = start, peak - 0.4
            spoken = sum(max(0.0, min(float(w[1]), t1) - max(float(w[0]), t0)) for w in c.get("words") or []
                         if isinstance(w, (list, tuple)) and len(w) >= 2)
            if t1 - t0 >= 2.0 and spoken >= 0.5 * (t1 - t0):
                add.append({"type": "speed", "t0": round(t0, 2), "t1": round(t1, 2), "rate": min(1.3, float(st))})
        if cd.get("instant_replay") and cat in ("fail", "shock", "hype") and room(3.0) and peak - start >= 1.0 \
                and "instant_replay" not in have:
            add.append({"type": "instant_replay", "t": round(peak, 2), "src": 1.5, "rate": 0.5})
            exp += 3.0
        if cd.get("freeze_wait") and peak - start > 2.0 and room(0.4) and "freeze_wait" not in have:
            add.append({"type": "freeze_wait", "t": round(peak, 2), "dur": 0.4, "text": "WAIT…"})
            exp += 0.4
        if co and peak - start > 1.5 and "cold_open" not in have:
            add.append({"type": "cold_open", "t": round(peak, 2), "dur": 1.0})
    pi = cd.get("pattern_interrupt_sec")
    if isinstance(pi, (int, float)) and not isinstance(pi, bool) and pi > 0 and "pattern_interrupt" not in have:
        add.append({"type": "pattern_interrupt", "every": float(pi), "scale": 1.08})
    vb = cd.get("voice_over_game_db")
    if isinstance(vb, (int, float)) and not isinstance(vb, bool) and vb > 0 and "voice_boost" not in have:
        add.append({"type": "voice_boost", "db": float(vb)})
    if cd.get("context_line") and "context_line" not in have:
        # строка-комментарий в середине клипа (против «перезалива»): реакция чата, иначе — название стрима
        txt = _chat_line(c) or _context_text(c)
        if txt:
            add.append({"type": "context_line", "text": txt, "t": round(start + (end - start) / 2, 2), "seconds": 2})
    if cd.get("sfx_accents") and "sfx" not in have:
        add.append({"type": "sfx"})
    return add


def merge_edits(ops: list, extra: list) -> list:
    """Исправления после проверки: одиночные приёмы (хук, подпись, субтитры...) ЗАМЕНЯЮТСЯ, а не дублируются."""
    out = list(ops)
    for e in extra:
        if not isinstance(e, dict) or not e.get("type"):
            continue
        if e["type"] in SINGLE:
            out = [o for o in out if o.get("type") != e["type"]]
        out.append(e)
    return out


def ensure_mandatory(ops: list, c: dict, strat: dict, platform: str, duration: float) -> list:
    """Обязательный монтаж из стратегии — даже если план его забыл: подпись автора, громкость,
    хук (если на клипе нет надписи), субтитры (если их нет), запикать мат для YouTube и Instagram."""
    have = {o.get("type") for o in ops}
    add = []
    cr = (strat.get("credit_rules") or {}).get("on_video") or {}
    if cr.get(platform, True) and "credit" not in have:
        add.append({"type": "credit", "pos": cr.get("pos") or "top-left"})
    if "loudness" not in have:
        add.append({"type": "loudness", "lufs": -14})
    if not c.get("caption") and "hook" not in have:
        pass  # текста хука нет — его должен придумать план (Claude); выдумывать не будем
    if not (c.get("words") or c.get("transcript")) and "subtitles" not in have:
        add.append({"type": "subtitles", "style": "karaoke"})
    # видео приходит в Telegram полностью готовым: мат запикан на ВСЕХ площадках (речь проверяется при монтаже),
    # нагота размыта — без этого выкладывать нельзя
    if not have & {"bleep", "bleep_profanity", "mute"}:
        add.append({"type": "bleep_profanity", "all": True})
    if "blur" not in have:
        for i in (c.get("policy") or {}).get("issues", []):
            if i.get("kind") == "nudity" and i.get("box") and i.get("severity") == "high":
                add.append({"type": "blur", "t0": i.get("t0", 0), "t1": i.get("t1", 0), "box": i["box"]})
    from . import shape
    cd = ((strat.get("clip_settings") or {}).get("defaults") or {})
    plan = tricks_plan(c, strat, platform, duration, have)
    add += plan
    if cd.get("end_on_peak") is True:  # конец сразу после пика, без затухания-петли
        ops = [o for o in ops if o.get("type") != "loop_end"]
    if duration > 30 and "progress_bar" not in have:
        add.append({"type": "progress_bar", "on": True})
    return list(ops) + add


def _strategy_brief(strat: dict) -> str:
    keep = {k: strat.get(k) for k in ("platform_fit", "risk_rules", "text_rules", "credit_rules", "lessons")}
    return json.dumps(keep, ensure_ascii=False)[:6000] + "\n\nEDIT STYLE:\n" + strategy.edit_style()[:3500]


def review(c: dict, strat: dict, key: str | None) -> dict:
    """План по площадкам. С ключом Claude — по кадрам и речи, без ключа — по правилам."""
    info = {k: c.get(k) for k in ("channel", "caption", "transcript", "lang", "score10", "ai_score")}
    info["duration"] = round(_dur(c), 1)
    info["has_hook"] = bool(c.get("caption"))
    info["has_subs"] = bool(c.get("words") or c.get("transcript"))
    info["policy_issues"] = [{k: i.get(k) for k in ("kind", "t0", "t1", "what")} for i in (c.get("policy") or {}).get("issues", [])]
    if key:
        return _claude(REVIEW_PROMPT, "CLIP:\n" + json.dumps(info, ensure_ascii=False) + "\n\nSTRATEGY:\n" + _strategy_brief(strat),
                       _frames(c["path"], 6), key)
    return rule_plan(c, strat, info)


def _paused(ap: dict, pl: str) -> bool:
    """«Доктор» поставил площадке 0 видео в день — площадка на паузе (её клипы ждут, а не уходят в архив)."""
    v = (ap.get("posts_per_day") or {}).get(pl)
    return v is not None and str(v).strip() in ("0", "0.0")


def rule_plan(c: dict, strat: dict, info: dict) -> dict:
    """Без Claude: обязательный монтаж из EDIT_STYLE и тексты по шаблону."""
    from .caption import free_post
    d = info["duration"]
    spots = (strat.get("scoring") or {}).get("duration_sweet_spot_sec") or {}
    prules = strat.get("platform_rules") or {}
    swear = any(i["kind"] in ("profanity", "slur") for i in info["policy_issues"])
    nude = any(i["kind"] == "nudity" for i in info["policy_issues"])
    peak = None
    if c.get("peak") is not None and c.get("start") is not None:
        peak = float(c["peak"]) - float(c["start"])
    plats = {}
    for pl in PLATFORMS:
        lo, hi = (prules.get(pl) or {}).get("length_sec") or spots.get(pl, [8, 60])
        post = free_post(pl, c.get("channel", ""), c.get("caption", ""), c.get("vod_title", ""), c.get("transcript", ""),
                         c.get("top_messages") or [], c.get("lang") or "en", c.get("words") or [], peak,
                         display=c.get("credit_name") or "")
        edits = []  # паузы, зум, холодный старт и прочие приёмы добавит ensure_mandatory по clip_settings
        if not info["has_hook"] and c.get("caption"):
            edits.append({"type": "hook", "text": c["caption"], "seconds": 3})
        if not info["has_subs"]:
            edits.append({"type": "subtitles", "style": "karaoke"})
        edits += [{"type": "credit", "pos": "top-left"}, {"type": "loudness", "lufs": -14}, {"type": "loop_end"}]
        if d > 30:
            edits.append({"type": "progress_bar", "on": True})
        if swear and pl in ("youtube", "instagram"):
            edits.append({"type": "bleep_profanity", "all": True})
        if pl == "instagram" and c.get("caption"):  # обложка с крупным текстом — видна в сетке профиля
            edits.append({"type": "cover", "text": " ".join(c["caption"].split()[:4]),
                          "t": max(0.0, (peak or 3.0))})
        # длиннее, чем любит площадка, — не беда: ensure_mandatory сделает версию короче (trim)
        comp_day = ((strat.get("autopilot") or {}).get("compilation") or {}).get("per_day") or {}
        ok = (d >= lo - 3 or c.get("compilation")) and not nude and not (c.get("compilation") and not comp_day.get(pl))
        plats[pl] = {"post": ok, "why": "по правилам (без ключа Claude)" if ok else "не подходит по длине или рискам",
                     "title": post["title"], "description": post["description"],
                     "hashtags": post["hashtags"], "edits": edits}
    return {"archive": not any(p["post"] for p in plats.values()), "reason": "ни одна площадка не подходит",
            "platforms": plats}


def check(render_path: str, platform: str, plan: dict, strat: dict, key: str | None) -> dict:
    """Проверка готовой версии. С Claude — по кадрам; без него — локально (нагота и мат)."""
    if key:
        return _claude(CHECK_PROMPT.format(platform=platform),
                       "PLAN:\n" + json.dumps(plan, ensure_ascii=False)[:3000] + "\n\nRISK RULES:\n"
                       + json.dumps(strat.get("risk_rules"), ensure_ascii=False)[:3000], _frames(render_path, 5), key)
    from . import policy
    found = policy.check_nudity(render_path, log=lambda m: None)
    return {"ok": not found, "problems": ["в кадре найдено обнажённое тело"] if found else [], "fix_edits":
            [{"type": "blur", "t0": i["t0"], "t1": i["t1"], "box": i["box"]} for i in found]}


# ---------- расписание ----------
def _parse(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None


def next_slot(platform: str, st: dict, strat: dict, now: datetime | None = None) -> datetime:
    """Ближайшее свободное время для площадки: окно публикаций, пауза между постами, не больше N в день,
    сдвиг между площадками (чтобы не выходить везде одновременно)."""
    ap = strat.get("autopilot") or {}
    now = now or datetime.now()
    slots_et = (ap.get("target_slots_et") or {}).get(platform)
    slots = (ap.get("target_slots_msk") or {}).get(platform)
    if slots_et:  # расписание под США: постоянное время аудитории (ET), по Москве сдвигается само
        return _target_slot(platform, slots_et, st, ap, now, zone="et")
    if slots:  # запасной вариант: слоты по московскому времени
        return _target_slot(platform, slots, st, ap, now)
    win = ap.get("post_window_local") or {"from": 12, "to": 23}
    gap = timedelta(hours=float(ap.get("min_gap_hours", 4)))
    stagger = timedelta(minutes=float(ap.get("platform_stagger_minutes", 20)))
    per_day = int((ap.get("posts_per_day") or {}).get(platform, 3))
    taken = []
    for c in st["clips"].values():
        for pl, q in (c.get("queue") or {}).items():
            t = _parse(q.get("when"))
            if t:
                taken.append((pl, t))
    mine = sorted(t for pl, t in taken if pl == platform)
    t = max(now + timedelta(minutes=2), (mine[-1] + gap) if mine else now)
    for _ in range(2000):
        if t.hour < int(win["from"]):
            t = t.replace(hour=int(win["from"]), minute=0, second=0, microsecond=0)
        if t.hour >= int(win["to"]):
            t = (t + timedelta(days=1)).replace(hour=int(win["from"]), minute=0, second=0, microsecond=0)
            continue
        same_day = [x for x in mine if x.date() == t.date()]
        if len(same_day) >= per_day:
            t = (t + timedelta(days=1)).replace(hour=int(win["from"]), minute=0, second=0, microsecond=0)
            continue
        if any(abs((t - x).total_seconds()) < gap.total_seconds() for x in mine):
            t += timedelta(minutes=15)
            continue
        if any(pl != platform and abs((t - x).total_seconds()) < stagger.total_seconds() for pl, x in taken):
            t += timedelta(minutes=5)
            continue
        return t.replace(second=0, microsecond=0)
    return t


def _target_slot(platform: str, slots: list, st: dict, ap: dict, now: datetime, zone: str = "msk") -> datetime:
    """Первый свободный слот площадки. Если публикацию планируют в приложении (schedule_in_app), слот должен быть
    позже следующей дневной отправки пачки в Telegram (+30 мин) — иначе его не успеют запланировать."""
    from . import schedule
    per_day = int((ap.get("posts_per_day") or {}).get(platform, len(slots)))
    slots = list(slots)[:max(1, per_day)]
    earliest = now + timedelta(minutes=2)
    if ap.get("schedule_in_app") and ap.get("telegram_delivery_msk"):
        _, nxt = schedule.deliveries(ap["telegram_delivery_msk"], now)
        if nxt:
            earliest = max(earliest, nxt + timedelta(minutes=30))
    mine = set()
    for c in st["clips"].values():
        q = (c.get("queue") or {}).get(platform)
        t = _parse((q or {}).get("when"))
        if t and (q or {}).get("status") not in ("skipped", "error"):
            mine.add(t.replace(second=0, microsecond=0))
    inst = schedule.slot_instances_et(slots, now, days=30) if zone == "et" else schedule.slot_instances(slots, now, days=30)
    for t in inst:
        if t >= earliest and t.replace(second=0, microsecond=0) not in mine:
            return t.replace(second=0, microsecond=0)
    return earliest.replace(second=0, microsecond=0)


# ---------- пересборка всего расписания (queue_rules «Доктора») ----------
FIXED = ("sent", "published")  # уже ушло в Telegram или выложено — время не трогаем


def _clip_age_h(path: str) -> float:
    try:
        return max(0.0, (time.time() - os.path.getmtime(path)) / 3600)
    except OSError:
        return 1e9


def _channel_lang_ok(c: dict) -> bool:
    """Канал под один язык (account.streamers_language): клип стримера на другом языке в план не ставим."""
    acc = strategy.get().get("account") or {}
    need = (acc.get("streamers_language") or acc.get("language") or "").lower()
    if not need:
        return True
    from .caption import streamer_langs
    lang = streamer_langs().get((c.get("channel") or "").lower().lstrip("@")) or c.get("lang") or need
    return lang == need


def _alive(path: str, pl: str, live: dict, archived: set, posted: dict) -> str | None:
    """None — клип живой; иначе — почему его нельзя ставить в план."""
    p = os.path.normpath(path)
    if p in archived:
        return "в архиве"
    if p not in live or not os.path.exists(path):
        return "удалён или в корзине"
    if (posted.get(p) or {}).get(pl):
        return "уже выложен"
    if not _channel_lang_ok(live[p]):
        return "стример не англоязычный"
    return None


def _moment_posted(path: str, pl: str, live: dict, posted: dict) -> str | None:
    """Тот же момент стрима уже выложен на этой площадке другим клипом (друг нарезал, перерезали) — второй не нужен."""
    c = live.get(os.path.normpath(path)) or {}
    key = c.get("vod_url") or ""
    if not key:
        return None
    m = float(c.get("moment", c.get("start", 0)) or 0)
    for p, o in live.items():
        if p != os.path.normpath(path) and (o.get("vod_url") or "") == key and (posted.get(p) or {}).get(pl) \
                and abs(float(o.get("moment", o.get("start", 0)) or 0) - m) < 25:
            return "этот момент уже выложен"
    return None


def priority_streamers(ap: dict) -> set:
    """Стримеры, чьи клипы ставим первыми (autopilot.streamer_mix): список priority_streamers или ники,
    названные в тексте priority до слова «первыми» («Kai Cenat держит лучше всех … ставить его клипы первыми»)."""
    mix = ap.get("streamer_mix") or {}
    if not isinstance(mix, dict):
        return set()
    if isinstance(mix.get("priority_streamers"), list):
        return {str(x).lower().lstrip("@") for x in mix["priority_streamers"]}
    text = str(mix.get("priority") or "")
    head = re.split(r"первыми|first", text, flags=re.I)[0].lower().replace(" ", "")
    if not head or head == text.lower().replace(" ", "") and "первыми" not in text.lower():
        return set()
    known = set()
    try:
        for d in library.list_dates()[:14]:
            known |= {str(c.get("channel") or "").lower() for c in library.list_clips(d)}
    except Exception:
        pass
    return {k for k in known if k and k in head}


def rebuild_schedule(now: datetime | None = None, event=None) -> dict:
    """Пересобрать расписание целиком: живые клипы (есть в папке, не в корзине и не в архиве, не выложены на этой
    площадке) — по слотам «Доктора» с ближайшего; свежие (до 24 ч) первыми, потом по оценке; старше 3 дней —
    только если свежих нет; «поднятые» пользователем — самыми первыми. Мёртвые снимаются с плана и из Telegram."""
    from . import archive, tg_assist
    now = now or datetime.now()
    strat = strategy.get()
    ap = strat.get("autopilot") or {}
    st = load_state()
    tst = tg_assist.load()
    live = {os.path.normpath(c["path"]): c for d in library.list_dates() for c in library.list_clips(d)}
    archived = {os.path.normpath(p) for p in archive.archived_paths()}
    posted = {os.path.normpath(k): v for k, v in library.load_posted().items()}
    jobs_by = {(os.path.normpath(j.get("path", "")), j.get("platform")): (jid, j) for jid, j in tst.get("jobs", {}).items()}
    removed = []
    prio = priority_streamers(ap)
    want: dict = {}  # площадка → [(приоритет, путь, q)]
    fixed: dict = {}  # площадка → занятые времена
    for path, rec in st.get("clips", {}).items():
        for pl, q in (rec.get("queue") or {}).items():
            job = jobs_by.get((os.path.normpath(path), pl), (None, {}))[1]
            status = "sent" if job.get("status") in ("sent",) else ("published" if job.get("status") == "posted"
                                                                     else q.get("status"))
            if status == "sent" and _alive(path, pl, live, archived, posted) not in (None, "уже выложен"):
                status = "waiting"  # уже ушло в Telegram, но клип удалён / в архиве / не тот язык — тоже снимаем
            if status in FIXED:
                t = _parse(q.get("when"))
                if t:
                    fixed.setdefault(pl, set()).add(t.replace(second=0, microsecond=0))
                continue
            if status != "waiting":
                continue
            why = ("площадка на паузе" if _paused(ap, pl) else None) or _alive(path, pl, live, archived, posted) \
                or _moment_posted(path, pl, live, posted)
            if why:
                q["status"] = "removed"
                q["why"] = why
                removed.append((path, pl, why))
                continue
            age = _clip_age_h(path)
            tier = 0 if q.get("pin") else (1 if age <= 24 else (2 if age <= 72 else 3))
            ch_ = ((live.get(os.path.normpath(path)) or {}).get("channel") or "").lower()
            want.setdefault(pl, []).append(((tier, -(q.get("pin") or 0), 0 if ch_ in prio else 1,
                                             -float(rec.get("score") or 0)), path, q))
    moved = 0
    from . import schedule
    for pl, items in want.items():
        items.sort(key=lambda x: x[0])
        if any(t[0][0] <= 1 for t in items):  # есть свежие — старше 3 дней ждут
            items = [t for t in items if t[0][0] < 3] + [t for t in items if t[0][0] >= 3]
        slots_et = (ap.get("target_slots_et") or {}).get(pl)
        per_day = int((ap.get("posts_per_day") or {}).get(pl, len(slots_et or []) or 3))
        earliest = now + timedelta(minutes=30)  # полчаса — успеть загрузить видео и поставить «Запланировать»
        taken = set(fixed.get(pl, set()))
        if slots_et:
            inst = [t for t in schedule.slot_instances_et(list(slots_et)[:max(1, per_day)], now, days=30) if t >= earliest]
        else:
            inst = []
        # streamer_mix: подряд не один и тот же стример (если есть другие), одному — не больше половины слотов за день
        mix = True
        chan = lambda p_: ((live.get(os.path.normpath(p_)) or {}).get("channel") or "").lower()
        cap = max(1, -(-per_day // 2))
        pool = list(items)
        last_ch, day_count = None, {}
        while pool:
            t = next((x for x in inst if x.replace(second=0, microsecond=0) not in taken), None)
            if t is None:
                t = next_slot(pl, {"clips": {f"x{i}": {"queue": {pl: {"when": w.isoformat()}}} for i, w in enumerate(taken)}},
                              strat, now)
            t = t.replace(second=0, microsecond=0)
            day = schedule.et(t).date().isoformat()
            pick = None
            if mix and len({chan(p_) for _, p_, _ in pool}) > 1:
                for cand in pool:  # первый по приоритету, кто не повторяет стримера и не превысил долю за день
                    ch = chan(cand[1])
                    if ch != last_ch and day_count.get((day, ch), 0) < cap:
                        pick = cand
                        break
                if pick is None:
                    pick = next((c_ for c_ in pool if chan(c_[1]) != last_ch), None)
            pick = pick or pool[0]
            pool.remove(pick)
            _, path, q = pick
            ch = chan(path)
            last_ch = ch
            day_count[(day, ch)] = day_count.get((day, ch), 0) + 1
            taken.add(t)
            new = t.isoformat(timespec="minutes")
            if q.get("when") != new:
                q["when"] = new
                moved += 1
    save_state(st)
    # Telegram: снятые — убрать из очереди; ещё не отправленные — новое время
    changed = False
    for path, pl, why in removed:
        jid, job = jobs_by.get((os.path.normpath(path), pl), (None, None))
        if jid and job.get("status") in ("pending", "error", "blocked", "sent"):
            if job.get("status") == "sent":  # у тебя и друга кнопки меняются: выкладывать не надо
                try:
                    from . import telegram
                    tg_assist._edit_all(telegram.load(), job, f"🗑 Не выкладываем — клип {why}")
                except Exception:
                    pass
            tst["jobs"].pop(jid, None)
            changed = True
        exchange.drop_platform(path, pl)
    for path, rec in st.get("clips", {}).items():
        for pl, q in (rec.get("queue") or {}).items():
            jid, job = jobs_by.get((os.path.normpath(path), pl), (None, None))
            if jid and job.get("status") == "pending" and q.get("status") == "waiting" and job.get("when") != q.get("when"):
                job["when"] = q["when"]
                changed = True
    for jid, job in list(tst.get("jobs", {}).items()):  # задания «Доктора» по мёртвым клипам
        if job.get("status") == "pending" and _alive(job.get("path", ""), job.get("platform"), live, archived, posted):
            tst["jobs"].pop(jid)
            exchange.drop_platform(job.get("path", ""), job.get("platform"))
            changed = True
    if changed:
        tg_assist.save(tst)
    if event and removed:
        event("🗓", f"План: снял с публикации {len(removed)} (" +
              ", ".join(sorted({w for _, _, w in removed})) + "), слоты отданы следующим", None, "info")
    return {"removed": len(removed), "moved": moved}


def plan_diagnosis() -> dict:
    """Почему в плане столько, сколько есть: что с клипами (для окна, когда план пуст)."""
    strat = strategy.get()
    ap = strat.get("autopilot") or {}
    st = load_state()
    dates = library.list_dates()
    clips = [c for d in dates for c in library.list_clips(d)]
    pool = [c for d in dates for c in library.list_clips(d, include_missing=True)]
    scores = library.frozen_ratings(pool) if pool else {}
    from . import policy
    pres = policy.load_results()
    minimum = float(ap.get("min_score_to_post", 55))
    out = {"clips": len(clips), "posted": 0, "planned": len(plan_rows()), "foreign": 0, "low_score": 0,
           "waiting_review": 0, "rejected": 0, "min_score": minimum, "stages": {}, "archived_recent": []}
    for c in clips:
        rec = st.get("clips", {}).get(c["path"])
        if already_posted(c, clips):
            out["posted"] += 1
            continue
        if not _channel_lang_ok(c):
            out["foreign"] += 1
            continue
        if rec:
            stage = rec.get("stage") or "?"
            out["stages"][stage] = out["stages"].get(stage, 0) + 1
            if stage in ("rejected", "rejected_by_user"):
                out["rejected"] += 1
            continue
        c["score10"] = scores.get(c["path"], 5)
        c["policy"] = pres.get(os.path.normpath(c["path"])) or {}
        if score(c, strat) < minimum:
            out["low_score"] += 1
        else:
            out["waiting_review"] += 1
    reasons: dict = {}
    for a in archive.load():
        if a.get("restored"):
            continue
        r = str(a.get("reason") or "?").split(":")[0][:60]
        reasons[r] = reasons.get(r, 0) + 1
    out["archive_reasons"] = sorted(reasons.items(), key=lambda kv: -kv[1])[:6]
    return out


def fill_plan(say, event, key=None, budget: int = 30) -> dict:
    """«⚡ Заполнить план»: сразу отобрать и смонтировать до budget клипов (а не по 6 за 5 минут)."""
    return run_step(key, False, say, event, budget=budget)


def plan_rows() -> list[dict]:
    """План публикаций для окна: что, куда и когда (ещё не выложенное и только живые клипы)."""
    from . import tg_assist
    live = {os.path.normpath(c["path"]): c for d in library.list_dates() for c in library.list_clips(d)}
    archived = {os.path.normpath(p) for p in archive.archived_paths()}
    posted = {os.path.normpath(k): v for k, v in library.load_posted().items()}
    tst = tg_assist.load()
    jobs_by = {(os.path.normpath(j.get("path", "")), j.get("platform")): j for j in tst.get("jobs", {}).values()}
    rows = []
    for path, rec in load_state().get("clips", {}).items():
        for pl, q in (rec.get("queue") or {}).items():
            if q.get("status") != "waiting" or _alive(path, pl, live, archived, posted):
                continue
            job = jobs_by.get((os.path.normpath(path), pl)) or {}
            rows.append({"path": path, "platform": pl, "when": q.get("when"), "title": q.get("title", ""),
                         "pin": bool(q.get("pin")), "sent": job.get("status") == "sent"})
    return sorted(rows, key=lambda r: r.get("when") or "")


def plan_remove(path: str, platform: str) -> None:
    st = load_state()
    q = ((st["clips"].get(path) or {}).get("queue") or {}).get(platform)
    if q:
        q["status"] = "removed"
        q["why"] = "убран пользователем"
        save_state(st)
    from . import tg_assist
    tst = tg_assist.load()
    for jid, j in list(tst.get("jobs", {}).items()):
        if os.path.normpath(j.get("path", "")) == os.path.normpath(path) and j.get("platform") == platform \
                and j.get("status") in ("pending", "sent", "error"):
            tst["jobs"].pop(jid)
    tg_assist.save(tst)
    exchange.drop_platform(path, platform)
    rebuild_schedule()


def plan_raise(path: str, platform: str) -> None:
    st = load_state()
    q = ((st["clips"].get(path) or {}).get("queue") or {}).get(platform)
    if q:
        q["pin"] = time.time()
        save_state(st)
    rebuild_schedule()


# ---------- один проход ----------
def run_step(key: str | None, paused: bool, say, event, budget: int = MAX_REVIEWS_PER_RUN) -> dict:
    """Один проход автопилота. say(текст) — что делаю сейчас; event(значок, текст, путь|None, вид) — в ленту."""
    strategy.refresh(log=lambda m: None)
    from .caption import claude_allowed
    if not claude_allowed():  # стратегия: бесплатный режим, Claude не трогаем даже при наличии ключа
        key = None
    try:  # разовые команды «Доктора» (например, сбросить отметки «выложено» после удаления видео с площадок)
        from . import commands
        commands.run(event)
    except Exception as e:
        event("❌", f"Команды «Доктора»: {e}"[:200], None, "error")
    strat = strategy.get()
    ap = strat.get("autopilot") or {}
    st = load_state()
    stats = {"published": 0, "reviewed": 0, "archived": 0, "queued": 0}
    dates = library.list_dates()
    clips = [c for d in dates for c in library.list_clips(d)]
    pool = [c for d in dates for c in library.list_clips(d, include_missing=True)]
    scores = library.frozen_ratings(pool) if pool else {}
    from . import policy
    pres = policy.load_results()
    for c in clips:
        c["score10"] = scores.get(c["path"], 5)
        c["policy"] = pres.get(os.path.normpath(c["path"])) or {}
        c["_score"] = score(c, strat)
    by_path = {c["path"]: c for c in clips}
    try:  # подборка дня (autopilot.compilation): 2–3 момента одного стримера с нумерацией — в план как клип
        from . import compilation
        if compilation.make_today(st, clips, event):
            save_state(st)
    except Exception as e:
        event("❌", f"Подборка дня не собралась: {e}"[:200], None, "error")

    # 0) уже выложенное с серьёзным нарушением — снять: YouTube сами (приватно), TikTok/Instagram — сказать, что удалить вручную
    unpublish_flagged(st, event)

    # 1) публикация того, чему пора (в режиме «через Telegram» выкладку ведёт tg_assist — бот присылает пост в слот)
    from . import tg_assist
    from . import publisher
    direct = publisher.direct_platforms()
    if not paused and ap.get("auto_publish", True) and (tg_assist.mode() != "telegram_assist" or direct):
        # «Выпускающий»: подключённые площадки — сам; остальные в режиме Telegram — через бота
        stats["published"] += _publish_due(st, by_path, strat, say, event,
                                           only=None if tg_assist.mode() != "telegram_assist" else direct)

    # 1б) фильтры качества для уже нарезанных клипов: спит / отошёл / молчит при неподвижной картинке → в архив
    try:
        stats["archived"] += quality_sweep(clips, st, event, say)
    except Exception as e:
        event("❌", f"Проверка качества клипов: {e}"[:200], None, "error")
    clips = [c for c in clips if os.path.exists(c["path"])]

    # 2) отбор
    fresh = [c for c in clips if c["path"] not in st["clips"] and not already_posted(c, clips)]
    up_upload = os.path.normpath(library.upload_dir())
    fresh = [c for c in fresh if not os.path.normpath(c["path"]).startswith(up_upload)]
    # канал под один язык: клипы стримеров на другом языке в план не ставим (и не архивируем — пригодятся другому каналу)
    acc = strat.get("account") or {}
    need = (acc.get("streamers_language") or acc.get("language") or "").lower()
    if need:
        from .caption import streamer_langs
        langs = streamer_langs()
        fresh = [c for c in fresh
                 if (langs.get((c.get("channel") or "").lower()) or c.get("lang") or need) == need]
    if ap.get("auto_delete", True):
        # тот же момент мог нарезать и друг (общая папка): сравниваем и с уже стоящими в плане — в план идёт один
        planned = [c for c in clips if c["path"] in st["clips"] and (st["clips"][c["path"]].get("queue") or {})]
        dups = duplicates(fresh + planned)
        for c in list(fresh):
            reason = None
            if c["path"] in dups:
                reason = f"дубликат клипа {os.path.basename(dups[c['path']])[:-4]}"
            elif _dur(c) < 5:
                reason = "короче 5 секунд"
            elif c["_score"] < float(ap.get("archive_below_score", 20)):
                reason = f"оценка {c['_score']:.0f} ниже порога {ap.get('archive_below_score', 20)}"
            elif _days_old(c) > 7:
                reason = "старше 7 дней и не попал в отбор"
            if reason:
                _to_archive(c, reason, st, event)
                fresh.remove(c)
                stats["archived"] += 1
    cands = [c for c in fresh if c["_score"] >= float(ap.get("min_score_to_post", 55))]
    # свежие первыми (до 24 ч), потом по оценке; старше 3 дней — только если свежих нет
    if any(_clip_age_h(c["path"]) <= 24 for c in cands):
        cands = [c for c in cands if _clip_age_h(c["path"]) <= 72]
    cands.sort(key=lambda c: (0 if _clip_age_h(c["path"]) <= 24 else 1, -c["_score"]))
    for c in cands[:budget]:
        try:
            _process_clip(c, st, strat, key, say, event, stats)
        except Exception as e:
            st["clips"][c["path"]] = {"stage": "failed", "error": str(e)[:300], "time": time.time()}
            event("❌", f"{c.get('channel', '')}: автопилот не справился с клипом — {e}"[:240], None, "error")
            journal({"clip": exchange.clip_id(c["path"]), "action": "error", "why": str(e)[:300]})
        save_state(st)
    save_state(st)
    try:
        rebuild_schedule(event=event)
    except Exception as e:
        event("❌", f"План публикаций не пересобрался: {e}"[:200], None, "error")
    return stats


def unpublish_flagged(st: dict, event) -> None:
    from . import policy, publisher
    warned = st.setdefault("unpublish_warned", [])
    yt_ok = publisher.connected().get("youtube")
    for f in policy.flagged_posted():
        c, pl = f["clip"], f["platform"]
        key = f"{c['path']}|{pl}"
        name = f"{c.get('channel', '')} {os.path.basename(c['path'])[:-4]}"
        if pl == "youtube" and f["id"] and yt_ok:
            try:
                publisher.youtube_set_privacy(f["id"], "private")
                library.set_posted(c["path"], False, pl)
                event("⛔", f"{name}: снял с YouTube (сделал приватным) — {f['reason']}", c["path"], "warn")
                journal({"clip": exchange.clip_id(c["path"]), "action": "unpublish", "platform": pl, "why": f["reason"],
                         "how": "private"})
                continue
            except Exception as e:
                event("❌", f"{name}: не смог снять с YouTube — {e}"[:220], None, "error")
        if key not in warned:
            warned.append(key)
            how = {"instagram": "удаление через API Instagram недоступно — заархивируй вручную в приложении",
                   "tiktok": "удаления через API TikTok нет — удали вручную в приложении"}.get(
                pl, "удали или сделай приватным в YouTube Studio")
            event("⛔", f"{name}: выложен в {pl}, но в нём нарушение ({f['reason']}) — {how}. Список: «Клипы → Ещё → "
                       f"⛔ Снять с публикации»", c["path"], "error")
            journal({"clip": exchange.clip_id(c["path"]), "action": "unpublish_manual", "platform": pl, "why": f["reason"],
                     "how": how})


SWEEP_V = 3


def quality_sweep(clips: list, st: dict, event, say=None, limit: int | None = 25) -> int:
    """Готовые клипы, которые ещё не проверяли фильтрами качества: не прошедшие (и нигде не выложенные) — в архив.
    Проверка: чат момента про сон (топ сообщений клипа) + картинка, вебка и голос стримера. limit=None — все сразу."""
    from . import quality
    if not quality.enabled():
        return 0
    checked = st.setdefault("quality_checked", {})
    rs = quality.rules().get("reject_sleep") or {}
    hit = quality._matcher([w.lower() for w in (rs.get("chat_keywords") or quality.DEFAULT_SLEEP_WORDS)])
    todo = [c for c in clips if os.path.exists(c["path"])
            and (checked.get(os.path.normpath(c["path"])) or {}).get("v") != SWEEP_V
            and not any((c.get("posted") or {}).values())]
    n = 0
    for i, c in enumerate(todo[:limit] if limit else todo, 1):
        p = os.path.normpath(c["path"])
        if say:
            say(f"💤 проверяю, не спит ли стример ({i}/{len(todo) if not limit else min(limit, len(todo))}): "
                f"{c.get('channel', '')} {os.path.basename(p)[:-4]}")
        why = None
        top = [m for m in (c.get("top_messages") or []) if m]
        if top and (sum(1 for m in top if hit(m)) / len(top) >= 0.5 or sum(1 for m in top[:3] if hit(m)) >= 2):
            why = f"стример спит (чат: {', '.join(top[:3])})"
            m = {"chat": top[:5]}
        else:
            why, m = quality.check_clip(c["path"], (0.0, 0.0, 1.0, 0.42), c.get("words") or [])
            if m.get("face_seen", 0) < 0.1:  # в верхней части лица нет вовсе — клип без вебки, судим без неё
                why = quality.verdict(m, m.get("voice", 0), False, by_energy=m.get("by") == "energy")
            if not why:  # вторая, строгая проверка — сумма признаков сна
                why, m2 = quality.deep_check(c["path"], c.get("words") or [], c.get("vod_title") or "",
                                             c.get("top_messages") or [])
                m = dict(m, deep=m2)
        checked[p] = {"why": why, "m": m, "t": time.time(), "v": SWEEP_V}
        if why:
            reason = f"стример спит / нет активности: {why}"
            event("💤", f"{c.get('channel', '')} {os.path.basename(p)[:-4]}: {why} — убираю в архив", c["path"], "info")
            st["clips"].pop(c["path"], None)
            _to_archive(c, reason, st, event)
            n += 1
        if i % 5 == 0:
            save_state(st)
    save_state(st)
    return n


def sweep_all(event, say=None) -> dict:
    """Кнопка «💤 Убрать спящих»: проверить сразу все клипы и пересобрать план."""
    st = load_state()
    clips = [c for d in library.list_dates() for c in library.list_clips(d)]
    n = quality_sweep(clips, st, event, say, limit=None)
    r = rebuild_schedule(event=event)
    return {"checked": len(clips), "archived": n, "plan_removed": r.get("removed", 0)}


def _to_archive(c: dict, reason: str, st: dict, event):
    rec = archive.archive_clip(c, reason, round(c.get("_score") or 0))
    st["clips"][c["path"]] = {"stage": "archived", "reason": reason, "time": time.time()}
    event("🗄", f"{c.get('channel', '')} {os.path.basename(c['path'])[:-4]}: в архив — {reason} "
               f"(освобождено {max(0, rec.get('freed', 0)) / 1e6:.0f} МБ)", None, "info")
    journal({"clip": exchange.clip_id(c["path"]), "action": "archive", "why": reason})


def _process_clip(c: dict, st: dict, strat: dict, key: str | None, say, event, stats: dict):
    from . import edits
    name = c.get("channel", "")
    say(f"🔍 {name}: смотрю клип и решаю, куда и как выкладывать...")
    plan = review(c, strat, key)
    stats["reviewed"] += 1
    rec = {"stage": "reviewed", "plan": plan, "score": round(c["_score"]), "time": time.time(), "queue": {},
           "renders": {}}
    st["clips"][c["path"]] = rec
    if plan.get("archive") or not any((p or {}).get("post") for p in (plan.get("platforms") or {}).values()):
        st["clips"].pop(c["path"], None)
        _to_archive(c, plan.get("reason") or "автопилот: ни одна площадка не подходит", st, event)
        stats["archived"] += 1
        return
    ap_ = strat.get("autopilot") or {}
    if all(_paused(ap_, pl) for pl, p in (plan.get("platforms") or {}).items() if (p or {}).get("post")):
        st["clips"].pop(c["path"], None)  # подходит только площадкам на паузе — вернёмся к клипу, когда их включат
        return
    out_dir = os.path.join(paths.default_work_dir(), "autopilot", "renders")
    os.makedirs(out_dir, exist_ok=True)
    for pl, p in (plan.get("platforms") or {}).items():
        if pl not in PLATFORMS or not (p or {}).get("post") or _paused(ap_, pl):
            continue
        ops = ensure_mandatory(merge_edits([], p.get("edits") or []), c, strat, pl, _dur(c))
        out = os.path.join(out_dir, f"{int(time.time())}_{pl}_{os.path.basename(c['path'])}")
        ok, problems = False, []
        for attempt in range(3):  # первая сборка + не больше 2 переделок
            say(f"✂ {name}: монтаж для {pl}" + (f" (переделка {attempt})" if attempt else "") + "...")
            res = edits.build_variant(c, ops, out, log=lambda m: None, platform=pl)
            say(f"👁 {name}: проверяю готовую версию для {pl}...")
            chk = check(out, pl, p, strat, key)
            if chk.get("ok"):
                ok = True
                break
            problems = chk.get("problems") or ["не прошла проверку"]
            ops = merge_edits(ops, chk.get("fix_edits") or [])
        if not ok:
            event("⚠", f"{name}: версия для {pl} не прошла проверку — {'; '.join(problems)[:150]}", None, "warn")
            journal({"clip": exchange.clip_id(c["path"]), "action": "reject", "platform": pl, "why": "; ".join(problems)})
            continue
        texts = clean_text(pl, p.get("title") or c.get("caption") or "", p.get("description") or "",
                           p.get("hashtags") or [], c, strat)
        when = next_slot(pl, st, strat)
        rec["renders"][pl] = {"path": out, "applied": [a["type"] for a in res.get("applied", [])],
                              "skipped": res.get("skipped", [])}
        rec["queue"][pl] = {"when": when.isoformat(timespec="minutes"), "status": "waiting", "file": out, **texts,
                            "why": p.get("why", "")}
        stats["queued"] += 1
        event("🗓", f"{name}: {pl} — в очередь на {when.strftime('%d.%m %H:%M')} «{texts['title'][:50]}»", out, "clip")
        journal({"clip": exchange.clip_id(c["path"]), "action": "queue", "platform": pl, "when": rec["queue"][pl]["when"],
                 "why": p.get("why", ""), "edits": rec["renders"][pl]["applied"]})
    rec["stage"] = "queued" if rec["queue"] else "rejected"
    if not rec["queue"]:
        st["clips"].pop(c["path"], None)
        _to_archive(c, "ни одна версия не прошла проверку", st, event)
        stats["archived"] += 1
    else:  # видно в колонке «Совет» и в плане «Выложить → По плану»
        exchange.set_decision(c["path"], {pl: {"post": True, "when": q["when"], "title": q["title"],
                                               "description": q["description"], "hashtags": q["hashtags"]}
                                          for pl, q in rec["queue"].items()}, source="autopilot")


def _publish_due(st: dict, by_path: dict, strat: dict, say, event, only: set | None = None) -> int:
    from . import publisher
    now = datetime.now()
    conn = publisher.connected()
    n = 0
    for path, rec in st["clips"].items():
        for pl, q in (rec.get("queue") or {}).items():
            if only is not None and pl not in only:
                continue
            when = _parse(q.get("when"))
            if q.get("status") != "waiting" or not when or when > now:
                continue
            c = by_path.get(path)
            if c is None or c["posted"].get(pl):
                q["status"] = "skipped"
                continue
            from . import policy
            block = policy.publish_block(path, (rec.get("renders") or {}).get(pl, {}).get("applied"))
            if block:  # жёсткое правило — никакой выкладки с неисправленным серьёзным нарушением
                q["status"] = "blocked"
                event("⛔", f"{c.get('channel', '')}: {pl} — не публикую: {block}", path, "error")
                journal({"clip": exchange.clip_id(path), "action": "blocked", "platform": pl, "why": block})
                continue
            if not conn.get(pl):
                if not q.get("warned"):
                    q["warned"] = True
                    event("📤", f"{c.get('channel', '')}: пора публиковать в {pl}, но площадка не подключена "
                               f"(Настройки → Автопубликация)", None, "warn")
                continue
            say(f"📤 {c.get('channel', '')}: публикую в {pl}...")
            from .caption import good_title
            q["title"] = good_title(q.get("title", ""), q.get("description", ""), pl)
            try:
                res = publisher.publish(pl, q["file"], q.get("title", ""), q.get("description", "") +
                                        ("\n\n" + " ".join(q.get("hashtags") or []) if q.get("hashtags") else ""),
                                        q.get("hashtags") or [], log=lambda m: None)
            except Exception as e:
                q["errors"] = 3 if isinstance(e, publisher.PublishRefused) else q.get("errors", 0) + 1
                q["when"] = (now + timedelta(minutes=30)).isoformat(timespec="minutes")
                if q["errors"] >= 3:
                    q["status"] = "error"
                    try:  # владельцу — просто сообщение, без запасных путей
                        from . import telegram
                        if telegram.enabled():
                            telegram.send_text(f"❌ Не получилось выложить · {pl} · {c.get('channel', '')}\n"
                                               f"{q.get('title', '')}\n{e}"[:900])
                    except Exception:
                        pass
                event("❌", f"{c.get('channel', '')}: не опубликовалось в {pl} — {e}"[:240], None, "error")
                journal({"clip": exchange.clip_id(path), "action": "publish_error", "platform": pl, "why": str(e)[:300]})
                continue
            q["status"] = "published"
            q["result"] = res
            library.set_posted(path, True, pl)
            library.record_published(path, pl, q.get("title", ""), q.get("description", ""), res.get("id", ""),
                                     res.get("url", ""))
            n += 1
            what = "черновик TikTok — открой его в телефоне и нажми «Опубликовать»" if res.get("draft") else (res.get("url") or "")
            event("✅", f"{c.get('channel', '')}: опубликовано в {pl} — {what} {res.get('note', '')}".strip(), path, "clip")
            try:  # отчёт в Telegram — только посмотреть, без кнопок и без действий
                from . import telegram
                if telegram.enabled():
                    names = {"youtube": "YouTube", "instagram": "Instagram", "tiktok": "TikTok"}
                    telegram.send_text(f"✅ Вышло · {names.get(pl, pl)} · {c.get('channel', '')}\n{q.get('title', '')}\n"
                                       f"{res.get('url') or what}" + (f"\n⚠ {res['note']}" if res.get("note") else ""))
            except Exception:
                pass
            journal({"clip": exchange.clip_id(path), "action": "publish", "platform": pl, "url": res.get("url", ""),
                     "draft": bool(res.get("draft")), "note": res.get("note", "")})
    save_state(st)
    return n


def queue_overview() -> list[dict]:
    """Очередь автопилота для окна: что, куда и когда."""
    out = []
    for path, rec in load_state()["clips"].items():
        for pl, q in (rec.get("queue") or {}).items():
            out.append({"path": path, "platform": pl, **{k: q.get(k) for k in ("when", "status", "title", "why")}})
    return sorted(out, key=lambda x: x.get("when") or "")


# ---------- «🏆 Оставить лучшие»: разовый отбор среди уже нарезанных клипов ----------
def _stream_key(c: dict) -> str:
    return c.get("vod_url") or f"{c.get('channel', '')}|{c.get('date', '')}"


def _stream_hours(key: str, group: list) -> float:
    """Сколько часов этого стрима разобрано: по памяти «что разобрано», иначе по разбросу клипов."""
    try:
        from . import progress
        for e in progress.load().values():
            if e.get("url") and e.get("url") == key and e.get("ranges"):
                return max(0.25, sum(b - a for a, b in e["ranges"]) / 3600)
    except Exception:
        pass
    try:
        a = min(float(c.get("start") or 0) for c in group)
        b = max(float(c.get("end") or 0) for c in group)
        return max(0.5, (b - a) / 3600)
    except ValueError:
        return 1.0


def pick_best(per_hour: int, say=None) -> dict:
    """Решение (ничего не меняет): какие клипы оставить — не больше per_hour на час стрима, только сильные и
    без брака (лаг, тихое начало, спящий стример). Выложенные клипы остаются всегда и занимают место в квоте."""
    from . import quality, strategy
    from .caption import _category
    strat = strategy.get()
    wts = (strat.get("scoring") or {}).get("moment_type_weights") or {}
    cd = ((strat.get("clip_settings") or {}).get("defaults") or {})
    rel = float(((quality.rules().get("moment") or {}) if isinstance(quality.rules().get("moment"), dict) else {})
                .get("min_relative", 0.6))
    clips = [c for d in library.list_dates() for c in library.list_clips(d) if os.path.exists(c["path"])]
    st = load_state()
    checked = st.get("quality_checked") or {}
    drop, keep = [], []
    groups: dict = {}
    streams = {_stream_key(c) for c in clips}
    for i, c in enumerate(clips, 1):
        posted = any((c.get("posted") or {}).values())
        if say:
            say(f"🏆 смотрю клип {i}/{len(clips)}: {c.get('channel', '')} {os.path.basename(c['path'])[:-4]}")
        why = None
        if not posted:
            prev = checked.get(os.path.normpath(c["path"])) or {}
            if prev.get("why"):
                why = f"стример спит / нет активности: {prev['why']}"
            if not why:
                why = quality.lag_check(c["path"])
            if not why and c.get("peak") is not None and c.get("start") is not None:
                pk = float(c["peak"]) - float(c["start"])
                if pk > 0:
                    # у клипов до обновления пик записан по чату (он запаздывает) — ищем крик шире
                    why = quality.first_seconds_check(c["path"], pk, cd.get("cold_open") is True, 3.0, 4.0)
        if why:
            drop.append((c, why))
            continue
        cat = _category(c.get("top_messages") or [])
        sc = float(c.get("score") or 0) or float(c.get("rating") or 0) * 3
        c["_best"] = round(sc * float(wts.get(cat, 1.0)), 2)
        c["_posted"] = posted
        groups.setdefault(_stream_key(c), []).append(c)
    for key, g in groups.items():
        quota = max(1, int(per_hour * _stream_hours(key, g) + 0.5))
        g.sort(key=lambda c: (not c["_posted"], -c["_best"]))
        best = max((c["_best"] for c in g), default=0)
        for c in g:
            if c["_posted"]:
                keep.append(c)
                quota -= 1
            elif quota > 0 and (best <= 0 or c["_best"] >= best * rel):
                keep.append(c)
                quota -= 1
            elif quota <= 0:
                drop.append((c, f"не в числе {per_hour} лучших за час этого стрима"))
            else:
                drop.append((c, f"слабее лучших моментов этого стрима ({c['_best']:.0f} из {best:.0f})"))
    return {"total": len(clips), "keep": keep, "drop": drop, "streams": len(streams)}


def apply_pick(drop: list, event, keep: list | None = None, say=None, key: str | None = None) -> dict:
    """Не прошедшие отбор — в архив (вернуть можно из вкладки «Архив»); план переделывается под лучшие:
    плохие снимаются с плана и из Telegram (у отправленных кнопки меняются на «🗑 Не выкладываем»), их слоты
    занимают лучшие; лучшие, которых в плане ещё не было, отбираются и монтируются сразу (новый монтаж);
    у ещё не отправленных — видео пересобирается с новыми приёмами монтажа."""
    from . import tg_assist
    st = load_state()
    n = 0
    for c, why in drop:
        try:
            st["clips"].pop(c["path"], None)
            _to_archive(c, f"отбор лучших: {why}", st, event)
            n += 1
        except Exception as e:
            event("❌", f"{os.path.basename(c['path'])}: не удалось убрать в архив — {e}", None, "error")
    reset = 0
    keep_paths = {os.path.normpath(c["path"]) for c in keep or []}
    for c in keep or []:  # лучшие, которых автопилот раньше отложил (низкая оценка, архив, ошибка), — на новый отбор
        rec = st["clips"].get(c["path"])
        if rec and rec.get("stage") in ("archived", "rejected", "failed", "skipped") and not any(
                (q or {}).get("status") in ("waiting", "sent", "published") for q in (rec.get("queue") or {}).values()):
            st["clips"].pop(c["path"], None)
            reset += 1
    save_state(st)
    tst = tg_assist.load()
    rebuilt = 0
    for job in tst.get("jobs", {}).values():  # ещё не отправленные видео лучших — пересобрать новым монтажом
        if os.path.normpath(job.get("path", "")) in keep_paths and job.get("status") == "pending" and job.get("file"):
            try:
                if os.path.exists(job["file"]):
                    os.remove(job["file"])
            except OSError:
                pass
            job.pop("file", None)
            job.pop("applied", None)
            rebuilt += 1
    tg_assist.save(tst)
    r = rebuild_schedule(event=event)
    filled = {}
    if keep:
        if say:
            say("🗓 ставлю лучшие клипы в план и монтирую...")
        over = strategy.user_overrides()  # отобранные лучшие идут в план, даже если старая оценка ниже порога
        had = "min_score_to_post" in (over.get("autopilot") or {})
        old_min = (over.get("autopilot") or {}).get("min_score_to_post")
        over.setdefault("autopilot", {})["min_score_to_post"] = 0
        strategy.save_user_overrides(over)
        try:
            filled = fill_plan(say or (lambda m: None), event, key, budget=len(keep)) or {}
        except Exception as e:
            event("❌", f"план не дозаполнился: {e}", None, "error")
        finally:
            over = strategy.user_overrides()
            if had:
                over.setdefault("autopilot", {})["min_score_to_post"] = old_min
            else:
                (over.get("autopilot") or {}).pop("min_score_to_post", None)
            strategy.save_user_overrides(over)
        r2 = rebuild_schedule(event=event)
        r["removed"] = r.get("removed", 0) + r2.get("removed", 0)
    return {"archived": n, "plan_removed": r.get("removed", 0), "planned": len(plan_rows()),
            "re_reviewed": reset, "rebuilt": rebuilt, "queued": (filled or {}).get("queued", 0)}
