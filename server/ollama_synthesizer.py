"""Turns a meeting's completed captions into consolidated Markdown minutes via local Ollama."""
from __future__ import annotations

import base64
import io
import json
import re
import urllib.error
import urllib.request
import wave
from datetime import datetime
from pathlib import Path

SECTIONS = ["## Executive Summary", "## Consolidated Discussion by Topic", "## Key Decisions", "## Action Items"]
LANG_NAMES = {"it": "Italian", "en": "English", "de": "German", "fr": "French", "es": "Spanish"}

MINUTES_SCHEMA = {
    "type": "object",
    "properties": {
        "executive_summary": {"type": "string"},
        "topics": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string"},
                    "summary": {"type": "string"},
                    "key_points": {"type": "array", "items": {"type": "string"}},
                    "speakers": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["topic", "summary"],
            },
        },
        "key_decisions": {"type": "array", "items": {"type": "string"}},
        "action_items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "owner": {"type": "string"},
                    "task": {"type": "string"},
                    "deadline": {"type": "string"},
                },
                "required": ["owner", "task", "deadline"],
            },
        },
        "open_questions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["executive_summary", "topics", "key_decisions", "action_items"],
}
CHUNK_CHARS = 12000

SYSTEM_PROMPT = """You are an executive technical minute-taker.
You receive a time-ordered transcript where each line is `[Speaker] text`. Speech-to-text noise
(misspellings, mixed Italian/English, leftover filler) may appear: interpret charitably and NEVER
invent facts.

Rules:
1. NEVER copy-paste or quote the raw transcript verbatim. Distill into crisp, professional prose.
2. Ignore all filler words, greetings, and small talk unless they contain a technical decision or task.
3. `executive_summary`: 2-3 clear sentences covering the meeting's purpose and main outcome.
4. `topics`: Group discussion by clear topic names, each with a concise 1-2 sentence `summary`,
   concrete `key_points` bullets, and `speakers` involved.
5. `key_decisions`: Concrete decisions agreed upon (empty list if none).
6. `action_items`: Specific, actionable tasks with `owner` (speaker name or `Unassigned`), `task`
   (imperative verb + clear deliverable), and `deadline` (`YYYY-MM-DD` resolved from Today's Date,
   or `""` if none).
7. `open_questions`: Unresolved questions or blockers needing follow-up (empty list if none).
8. Write ALL text values in the specified Target Language.
9. Return ONLY valid JSON matching the schema.
   (Required Markdown headings when rendered: ## Executive Summary, ## Consolidated Discussion by Topic,
   ## Key Decisions, ## Action Items.)"""

_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE = re.compile(r"^\s*```[a-zA-Z]*\s*\n(.*?)\n\s*```\s*$", re.DOTALL)
_REPEAT_WORD = re.compile(r"\b(\w{1,20})(?:[\s,;]+\1){1,}\b", re.IGNORECASE)
_FILLER_ONLY = re.compile(r"^(?:[eaoiu]|s[iì]|no|ok|okay|allora|cio[eè]|ehm+|uhm+|ah+|beh|mah|va bene|grazie|ciao)[\s.,!?]*$", re.IGNORECASE)


class SynthesisUnavailable(Exception):
    pass


def clean_transcript_text(text: str) -> str:
    """Collapse Whisper stutter/repeating-word loops and strip pure filler utterances."""
    cleaned = _REPEAT_WORD.sub(lambda m: "" if len(m.group(1)) == 1 else m.group(1), text)
    cleaned = re.sub(r"(?:\s*,\s*){2,}", ", ", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,;")
    return "" if _FILLER_ONLY.fullmatch(cleaned) else cleaned


def transcript_lines(segments: list[dict]) -> list[str]:
    out = []
    for s in segments:
        t = clean_transcript_text(s.get("text", "").strip())
        if t:
            out.append(f"[{s['speaker']}] {t}")
    return out


def transcript_markdown(segments: list[dict]) -> str:
    """Fallback when the LLM is unavailable: the raw attributed transcript."""
    body = "\n".join(f"**[{s['speaker']}]** {s['text']}" for s in segments if s.get("text", "").strip())
    return f"## Transcript\n\n{body}\n"


def build_messages(segments: list[dict], meeting_id: str, language: str = "it") -> list[dict]:
    speakers = sorted({s["speaker"] for s in segments})
    ts = [float(s["ts"]) for s in segments if s.get("ts")]
    today = (datetime.fromtimestamp(min(ts)) if ts else datetime.now()).strftime("%Y-%m-%d")  # meeting day
    lang_label = LANG_NAMES.get(language, language)
    lang_hint = (f"Target Language: {lang_label} ({language}). Write ALL content in {lang_label}.\n"
                 if language and language != "auto" else "")
    user = (f"Today's Date: {today}\nMeeting id: {meeting_id}\n{lang_hint}"
            f"Participants: {', '.join(speakers)}\n\nTranscript:\n" + "\n".join(transcript_lines(segments)))
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]


def clean_response(text: str) -> str:
    text = _THINK.sub("", text).strip()
    m = _FENCE.match(text)
    if m:
        text = m.group(1)
    return text.strip() + "\n"


def render_minutes_json(data: dict) -> str:
    """Render deterministic Markdown from structured Ollama JSON output."""
    summary = re.sub(r"^#+\s*Executive Summary\s*", "", (data.get("executive_summary") or "").strip(), flags=re.IGNORECASE).strip() or "No summary."
    topics = []
    for t in data.get("topics") or []:
        title = re.sub(r"^#+\s*", "", str(t.get("topic") or "Discussion").strip()).strip()
        body = str(t.get("summary") or "").strip()
        sp = ", ".join(str(s).strip() for s in (t.get("speakers") or []) if str(s).strip())
        kps = [f"  - {str(kp).strip()}" for kp in (t.get("key_points") or []) if str(kp).strip()]
        if body or kps:
            line = f"- **{title}**: {body}" + (f" [{sp}]" if sp else "")
            topics.append("\n".join([line, *kps]))
    decisions = [f"- {str(d).strip()}" for d in (data.get("key_decisions") or []) if str(d).strip()]
    rows = []
    for item in data.get("action_items") or []:
        owner = str(item.get("owner") or "Unassigned").replace("|", "/").strip() or "Unassigned"
        task = str(item.get("task") or "").replace("|", "/").strip()
        dl = str(item.get("deadline") or "").replace("|", "/").strip()
        if task:
            rows.append(f"| {owner} | {task} | {dl} |")
    questions = [f"- {str(q).strip()}" for q in (data.get("open_questions") or []) if str(q).strip()]
    parts = [
        "## Executive Summary", summary, "",
        "## Consolidated Discussion by Topic", "\n".join(topics) if topics else "- No topics recorded.", "",
        "## Key Decisions", "\n".join(decisions) if decisions else "- None.", "",
        "## Action Items", "", "| Owner | Task | Deadline |", "| --- | --- | --- |",
        *rows,
    ]
    if questions:
        parts.extend(["", "## Open Questions", "\n".join(questions)])
    return "\n".join(parts).strip() + "\n"


def _call_ollama(messages: list[dict], url: str, model: str, timeout: float) -> str:
    payload = {"model": model, "messages": messages, "stream": False, "format": MINUTES_SCHEMA,
               "options": {"temperature": 0.2, "num_ctx": 16384}}
    req = urllib.request.Request(f"{url.rstrip('/')}/api/chat", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)["message"]["content"]
    except (urllib.error.URLError, OSError, KeyError, ValueError, TypeError) as e:
        raise SynthesisUnavailable(f"Ollama at {url} failed: {e}") from e


def _chunk_segments(segments: list[dict], max_chars: int = CHUNK_CHARS, overlap: int = 5) -> list[list[dict]]:
    non_empty = [s for s in segments if s.get("text", "").strip()]
    if sum(len(s["text"]) + len(s["speaker"]) + 4 for s in non_empty) <= max_chars:
        return [non_empty]
    chunks: list[list[dict]] = []
    i = 0
    while i < len(non_empty):
        cur, chars = [], 0
        j = i
        while j < len(non_empty) and (not cur or chars + len(non_empty[j]["text"]) <= max_chars):
            cur.append(non_empty[j])
            chars += len(non_empty[j]["text"]) + len(non_empty[j]["speaker"]) + 4
            j += 1
        chunks.append(cur)
        i = j if j >= len(non_empty) else max(i + 1, j - overlap)
    return chunks


def _parse_json_or_none(raw: str) -> dict | None:
    cleaned = _FENCE.sub(r"\1", _THINK.sub("", raw).strip()).strip()
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) and "executive_summary" in obj else None
    except ValueError:
        return None


def synthesize(segments: list[dict], meeting_id: str, url: str, model: str, timeout: float = 300,
               language: str = "it") -> str:
    chunks = _chunk_segments(segments)
    if len(chunks) == 1:
        content = _call_ollama(build_messages(segments, meeting_id, language=language), url, model, timeout)
        parsed = _parse_json_or_none(content)
        if parsed is not None:
            return render_minutes_json(parsed)
        md = clean_response(content)
        if "## Action Items" not in md:
            md += "\n## Action Items\n\n| Owner | Task | Deadline |\n| --- | --- | --- |\n"
        return md

    merged: dict = {"executive_summary": [], "topics": [], "key_decisions": [], "action_items": []}
    for idx, ch in enumerate(chunks, 1):
        content = _call_ollama(build_messages(ch, f"{meeting_id} (part {idx}/{len(chunks)})", language=language),
                               url, model, timeout)
        parsed = _parse_json_or_none(content)
        if parsed is None:
            continue
        if parsed.get("executive_summary"):
            merged["executive_summary"].append(str(parsed["executive_summary"]).strip())
        merged["topics"].extend(parsed.get("topics") or [])
        merged["key_decisions"].extend(parsed.get("key_decisions") or [])
        merged["action_items"].extend(parsed.get("action_items") or [])
    merged["executive_summary"] = " ".join(merged["executive_summary"]) or "No summary."
    return render_minutes_json(merged)


# --- second listen: an audio model corrects Whisper's draft ------------------------------------------------
# Tested on the server (Dec 2026, gemma4:12b): alone it invented sentences on silence and noise (577 of 1360
# words); given Whisper's draft and only the stretches where Whisper heard speech it fixed misheard words
# ("colla" -> "call") without inventing. Gemma 4 takes at most 30 s of audio per request.
REFINE_MAX_S, REFINE_PAD_S = 28.0, 0.4
REFINE_PROMPT = ("Below is a rough automatic transcript of this audio clip. Listen to the audio and return the "
                 "corrected transcript in the language that is spoken. Fix misheard words using the audio. Never add "
                 "sentences that are not clearly spoken in the clip; if the clip is unclear, return the draft "
                 "unchanged. Output only the transcript.\n\nDraft: ")


def model_hears_audio(url: str, model: str, timeout: float = 10) -> bool:
    req = urllib.request.Request(f"{url.rstrip('/')}/api/show", data=json.dumps({"model": model}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return "audio" in (json.load(r).get("capabilities") or [])
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _ask_audio(url: str, model: str, b64: str, draft: str, timeout: float = 120) -> str:
    payload = {"model": model, "stream": False, "think": False,
               "options": {"temperature": 0, "num_ctx": 8192, "num_predict": 400},  # default ctx made it 20x slower
               "messages": [{"role": "user", "images": [b64], "content": REFINE_PROMPT + draft}]}
    req = urllib.request.Request(f"{url.rstrip('/')}/api/chat", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)["message"]["content"].strip()
    except (urllib.error.URLError, OSError, KeyError, ValueError, TypeError) as e:
        raise SynthesisUnavailable(f"audio model failed: {e}") from e


def _clip_b64(path, start: float, end: float) -> str:
    with wave.open(str(path)) as w:
        rate = w.getframerate()
        w.setpos(min(w.getnframes(), int(start * rate)))
        frames = w.readframes(max(0, int((end - start) * rate)))
        buf = io.BytesIO()
        with wave.open(buf, "wb") as o:
            o.setnchannels(w.getnchannels()); o.setsampwidth(w.getsampwidth()); o.setframerate(rate)
            o.writeframes(frames)
    return base64.b64encode(buf.getvalue()).decode()


def refine_with_audio(rows: list[dict], audio_dir, url: str = "", model: str = "", ask=None) -> list[dict]:
    """Group each file's rows into <=28 s stretches, let the audio model correct them; on any doubt keep Whisper's."""
    ask = ask or (lambda b64, draft: _ask_audio(url, model, b64, draft))
    out = [r for r in rows if not r.get("file")]
    by_file: dict[str, list[dict]] = {}
    for r in rows:
        if r.get("file"):
            by_file.setdefault(r["file"], []).append(r)
    for name, file_rows in by_file.items():
        file_rows.sort(key=lambda r: r["start"])
        wins: list[list[dict]] = []
        for r in file_rows:
            if wins and r["end"] - wins[-1][0]["start"] <= REFINE_MAX_S:
                wins[-1].append(r)
            else:
                wins.append([r])
        for win in wins:
            draft = " ".join(r["text"] for r in win)
            try:
                text = ask(_clip_b64(Path(audio_dir) / name, max(0.0, win[0]["start"] - REFINE_PAD_S),
                                     win[-1]["end"] + REFINE_PAD_S), draft)
            except (SynthesisUnavailable, OSError, wave.Error, EOFError):
                text = ""
            if not text or len(text.split()) > 1.5 * len(draft.split()) + 6:  # invented, not corrected
                text = draft
            out.append({**win[0], "end": win[-1]["end"], "text": text, "rms": max(r.get("rms", 0) for r in win)})
    out.sort(key=lambda r: float(r.get("ts", 0)))
    return out
