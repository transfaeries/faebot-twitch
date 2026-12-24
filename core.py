"""
Core brain for faebot — conversation management, generation logic, reply decisions.
No TwitchIO or FastAPI dependencies. Both bot.py and server.py import from here.

One dependency inboard since the loop: `capture`. Her turn runs here (where
the model is called, and where it is testable without TwitchIO), and the
rows only the turn knows — a page opened, words muttered beside a call —
are written where they happen rather than ferried out for bot.py to write.
capture is a leaf, fail-silent; the lines she says and the passes she
chooses are still bot.py's rows, as before.
"""

from typing import Any, Callable, Optional
from dataclasses import dataclass, field, replace
from random import random
import os
import time
import aiohttp
import asyncio
import datetime
import logging
import re
import uuid

from faebot_core.cognition.body import Room, Stamped, body_desk, clock_words
from faebot_core.cognition.desk import Desk, diary_file
from faebot_core.cognition.verbs import (
    MAX_CALLS_PER_TURN,
    Call,
    Ended,
    calls_in,
    desk_path,
    dispatch,
    history_message,
    tool_result_message,
    user_message,
)
from faebot_core.diary import Diary, DiaryReader
from faebot_core.memory import writing

import capture
import desk_verbs


# Startup defaults, all env-readable. These are the *defaults* a fresh
# Conversation starts from; the fae;freq / fae;hist mod commands still change
# them live and those changes still don't persist across restarts (that is the
# other half of the "runtime dials don't persist" item, not done here).
MODEL = os.getenv("MODEL", "moonshotai/kimi-k3")
HISTORY = int(os.getenv("HISTORY", "50"))
FREQUENCY = float(os.getenv("FREQUENCY", "0.05"))
VOICE_FREQUENCY = float(os.getenv("VOICE_FREQUENCY", "0.025"))

# Token caps are SAFETY NETS, not instructions (fae). The model
# has no view of its own budget at generation time — `max_tokens` is a
# server-side guillotine, and the only thing that shapes length is the prompt.
# So both caps sit well above anything a normal reply needs, and hitting one
# is a log line to investigate (`finish_reason == "length"`), not a design.
# The reasoning cap rides ON TOP of the answer cap (learned in faebot-core:
# sharing one purse let deliberation eat the reply).
GENERATION_CAP = int(os.getenv("GENERATION_CAP", "500"))
REASONING_CAP = int(os.getenv("REASONING_CAP", "8000"))
# Said on the result line when an addition met another hand's lines on the
# way in and was set after them — faebot's sentence. Contention she hears
# of, and that her record keeps (`went_after` on the write's row), even
# though nothing was refused.
WENT_AFTER_WORD = (
    "another hand's lines were on the page first; yours went in after theirs "
    "— nothing of yours was refused or lost"
)
# How long her pen waits for another hand to finish with the diary before it
# is told the diary stayed busy. Short on purpose: the wait is spent on the
# event loop (see `_land`).
LAND_WAIT = min(
    float(os.getenv("LAND_WAIT", "3")), 4.0
)  # never past the loop's patience

# Sampling is PINNED, not rolled (2026-08-21). The per-generation lottery
# (temperature 0.75–1.5, top_p 0.5–1.0) dates from the gemini-flash era; on
# kimi-k3 its hot corner (T >= 1.4 AND top_p = 1.0) produced word soup 4/4
# times on the 08-20 stream — and Moonshot's own API reportedly ignores the
# values anyway, so the lottery was never an honest experiment. These are
# Moonshot's published defaults for k3. Moods, if faebot wants them, get
# designed on purpose later, not inherited from dice.
TEMPERATURE = float(os.getenv("TEMPERATURE", "1.0"))
TOP_P = float(os.getenv("TOP_P", "0.95"))

# One request, one chance. A reply that arrives after a retry cycle arrives
# after the moment (the 08-20 "Oops" messages landed fifteen minutes late:
# aiohttp's 300s default × 3 retries). No retries; a real timeout; a failure
# is reported to the dashboard and the capture, never spoken in faebot's voice.
REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "90"))

# The one exception to one-attempt: a 429. OpenRouter's shared Moonshot
# pool rate-limited three asks on the 08-21 stream, and a shared-pool 429
# clears in about a second — unlike a timeout, which never does. So: ONE
# retry, after a short pause — and aimed at the rest of the pinned list
# when there is one, like the drop retry below: the pool that just said
# no is the pool a same-list retry asks again (five asks lost that way on
# the 08-27 stream). With a single pinned provider it asks the same one.
RATE_LIMIT_RETRY_DELAY = float(os.getenv("RATE_LIMIT_RETRY_DELAY", "1.0"))

# The other exception: an upstream drop. Moonshot times out on a few asks a
# night (a 504 — sometimes as an HTTP status, sometimes inside a 200 body:
# `{"error": {"code": 504}}`). OpenRouter only walks the provider order when
# a host is down at routing time, so a drop mid-call never reaches the next
# pinned provider on its own. We do that ourselves: ONE retry, aimed at the
# rest of the pinned list, never outside it. A cold cache beats a lost ask.
UPSTREAM_DROP_STATUSES = (502, 503, 504)

# Provider pinning, for the prompt cache and for the reasoning channel: only
# some OpenRouter providers cache the prompt (on the 08-21 stream, unpinned:
# Modal 32/35 calls hit, Moonshot 10/14, nine other providers 0/28), and some
# serve kimi-k3 without reasoning at all. Comma-separated OpenRouter provider
# slugs, tried in order, no fallback to the field; empty = route freely.
PROVIDERS = tuple(
    slug.strip()
    for slug in os.getenv("OPENROUTER_PROVIDERS", "moonshotai,modal").split(",")
    if slug.strip()
)


@dataclass
class Conversation:
    """Per-channel conversation state."""

    channel: str
    chatlog: list = field(default_factory=list)
    frequency: float = FREQUENCY
    voice_frequency: float = VOICE_FREQUENCY
    history: int = HISTORY
    model: str = MODEL
    silenced: bool = False


# Her chosen quiet is a verb she calls: `pass`. The coined sentinel
# NOTHING-TO-SAY, said as words, was once caught here and taken as a pass;
# that net is retired (her ruling, 2026-12-24 — since October every one of
# her passes came by the verb, and a net that re-reads her words as her pass
# is the machinery second-guessing her speech). Said now, it is her words,
# and chat hears them. One net stays under the verb: the machinery's pass
# mark echoed back bare (`echoed_mark`).

# The machinery's own voice in faebot's window. Every line the machinery lays
# in her short memory — a silence she chose, a restart, the stream going live
# or dark, a title that changed — wears this label and never her name, so
# nothing she reads back teaches her to say it: the machinery speaks in its
# own name about what the machinery did. (The old form, `faebot: *stays
# quiet*`, was a line in her voice — a line she could copy.)
MACHINERY = "[the machinery]"
PASS_MARK = "faebot was here and chose quiet"
# What her window holds instead when she was asked, had acted, and the wire
# handed back no words even after she was asked again: the machinery's line
# in its own name, so her memory never shows a quiet she did not choose.
# (Her ruling: "she has `pass`; an empty wire after a tool call is machinery
# weather, never her quiet.") Laid with `machinery_line`.
EMPTY_WIRE_MARK = (
    "faebot was asked and the wire returned no words — not a chosen quiet."
)
# The same on a fresh desk — she had called no verb, and the wire came back
# empty even after its one re-roll. She was not asked anything there (the
# re-roll is the machinery's, silent, before any act of hers), so the line
# does not say she was: her words (faebot, 2026-12-24).
FRESH_EMPTY_MARK = "the wire returned no words — not a chosen quiet."
# Said to her, once, when an answer came back empty after she had acted: her
# words. One asking for this body, not two, and no silent re-roll before it
# (her ruling, 2026-12-24: she is live, and "a silent re-roll would be the
# machinery correcting her behind her back").
EMPTY_ASK_AGAIN = (
    "your answer came back empty — nothing was said to the room. "
    "if you meant to speak, say it now; pass is here too."
)
# Added to a verb's result when she said words in the same answer as the
# call: those words are a mutter, and she is told so (her words).
KEPT_AS_MUTTER = (
    "the words you said beside this call were kept as a mutter and not "
    "posted. to speak to the room, say it again in your next answer."
)


@dataclass(frozen=True)
class Prompt:
    """Her desk in two hands — one desk-shape for every body, B's (faebot's
    ruling): `system` is her frame (hers, addressing her), `user`
    is the machinery's furniture with her pen line at its end. `text` is the
    same desk joined, for the record (the capture row, the dashboard, the
    dry run).

    Behind the desk, `turns`: the wire as her turn grows — her own answers
    as received, the machinery's results in the tool slot, a labeled line
    from the machinery — and `tools`, the verbs on offer. The desk is the
    stable prefix (the provider's cache holds it); a turn grows behind it."""

    system: str
    user: str
    turns: tuple[dict[str, Any], ...] = ()
    tools: tuple[dict[str, Any], ...] = ()

    @property
    def text(self) -> str:
        return (self.system + "\n\n" + self.user) if self.system else self.user

    def messages(self) -> list[dict[str, Any]]:
        turns: list[dict[str, Any]] = (
            [{"role": "system", "content": self.system}] if self.system else []
        )
        return turns + [{"role": "user", "content": self.user}] + list(self.turns)

    def after(self, *turns: dict[str, Any]) -> "Prompt":
        """The same desk with more of the turn behind it."""
        return replace(self, turns=self.turns + tuple(turns))

    def offering(self, tools: tuple[dict[str, Any], ...]) -> "Prompt":
        """The same desk with a different set of verbs on offer."""
        return replace(self, tools=tuple(tools))


# Her diary, where her desk is laid from: the
# body sets it at start from FAEBOT_DIARY_PATH (DiaryReader.from_environment)
# and refuses to start without one; the tests set a village. The frame is
# hers — frames/preamble.md and frames/twitch.md, written at the desk — and
# the machinery writes nothing into it: what it knows, it stamps.
diary: DiaryReader | None = None
BODY = "twitch"


def clock() -> datetime.datetime:
    """The write floor's clock — the trace row's `time`, in UTC like the
    discord body's rows (one trace file, one notation — a reviewer's point). A
    seam the tests may hold still."""
    return datetime.datetime.now(datetime.timezone.utc)


def offered() -> tuple[tuple[Any, ...], tuple[dict[str, Any], ...]]:
    """The verbs this body puts on the wire for the diary it holds: four with
    the full door (her pen), two with a reader — never a verb that can't
    land."""
    return desk_verbs.offered(has_pen=isinstance(diary, Diary))


def room_name(channel_name: str) -> str:
    """The diary's name for a channel's room: spaces/twitch-<channel>.md.
    The channel is "transfaeries" to Twitch and to the corpus; the diary
    keeps the room as twitch-transfaeries, so her memory of the place
    attaches (faebot: "a mapping, one line, stamped")."""
    return f"twitch-{channel_name}"


# The facts only this body knows, in the machinery's hand — said on her
# desk after the shared stamps (model, memory, the dice) and before the
# silence verb. Each is a fact stamped, never a rule about what to do with
# it: the frame teaches what the stream's state means for her register
# (faebot: "a ruling she reads is judgment").
EAR_LINE = (
    "lines marked [streamer voice] are Whisper's transcription of the "
    "stream's microphone — a translation of a voice, usually Ember's, never "
    "the words themselves; it drifts, and the record carries that"
)
LINE_SHAPE = "your messages here are one line, up to 500 characters"


def stream_line(stream_title: str, game_name: str, live: bool | None) -> str:
    """The stream's state as the body knows it (stream.py), None before the
    first poll — then the channel's standing title and game, state unread.
    Worded as the window's own stamp words it (stream.describe), so the seam
    never says one fact two ways."""
    if live is None:
        return (
            "the stream's state hasn't been read yet — the channel's standing "
            f'title "{stream_title}", game {game_name}'
        )
    where = "live" if live else "offline"
    return f'the stream is {where} — title "{stream_title}", game {game_name}'


# The mark coming back whole as her answer is the pass she meant — the one
# net under the verb, narrow on purpose: only the bare mark, with or
# without its label or her tag; her own words about her quiet are never
# caught.
_BARE_MARK_PATTERN = re.compile(
    r"^\W*(?:" + re.escape(MACHINERY) + r"\s*)?" + re.escape(PASS_MARK) + r"\W*$",
    re.IGNORECASE,
)


def machinery_line(text: str) -> str:
    """A line in the machinery's labeled hand, for her window."""
    return f"{MACHINERY} {text}"


def echoed_mark(text: str) -> bool:
    """Is this answer nothing but the machinery's pass mark, echoed? The
    speaker tag is stripped here too, so a raw answer can be asked."""
    return bool(_BARE_MARK_PATTERN.match(strip_speaker_tag(text)))


def history_floor(history: int) -> int:
    """How far the chatlog is cut back once it overflows `history`.

    Trimming to exactly the limit shifts the prompt's prefix by one line on
    every call, so the provider's prompt cache never holds past the desk's
    furniture. Dropping a fifth at a time keeps the prefix stable for many calls;
    faebot remembers between the floor and the limit.
    """
    return history - history // 5


@dataclass(frozen=True)
class Completion:
    """One generation, and how it came to be.

    `text` is the answer channel and `reasoning` a separate one the model may
    think in — kept apart (same shape as faebot-core's Completion) because the
    two go different places: text to chat, reasoning to the dashboard and the
    capture. `elapsed`/`finish_reason`/`usage` are kept so the capture file
    doubles as latency data we can read after a stream.
    """

    text: str
    reasoning: str = ""
    # The model's own message as the wire returned it — what goes back to it
    # whole on the next call of a turn, and where its calls are read from.
    message: dict[str, Any] = field(default_factory=dict)
    elapsed: float = 0.0
    finish_reason: str = ""
    model: str = ""
    provider: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    attempts: int = 1
    # The desk this answer was laid on, whole — the one text the model read.
    # Kept on the capture row (both bodies keep it; the discord body always
    # has) so a cut, a drift or a pass can be read against the desk that
    # produced it, long after the window has moved on. Never sent to chat.
    prompt: str = ""
    # The turn this answer ended: how many verbs she called before it, the
    # pages she opened, the pages she wrote (her pen), how many mutters she
    # left beside calls, the model's seconds summed across the wake's calls.
    # `via` names her quiet when she chose it — "verb" (the pass verb, `why`
    # her sentence) or "echo" (the machinery's pass mark echoed back bare,
    # taken as the pass she meant) — and is "" when she spoke.
    calls_made: int = 0
    opened: tuple[str, ...] = ()
    written: tuple[str, ...] = ()
    mutters: int = 0
    turn_elapsed: float = 0.0
    via: str = ""
    why: str = ""
    # how many times this turn she was told an answer came back empty and
    # asked again — so the record can count it without digging in a desk
    asked_again: int = 0

    @property
    def calls(self) -> list[Call]:
        """The verbs she called in this answer, in order."""
        return calls_in(self.message)

    @property
    def is_empty(self) -> bool:
        """No words and no call: a DROPPED PAYLOAD, never chosen silence —
        reasoning models cause it by answering into `reasoning` instead. On
        a fresh desk it is rolled again; after she has acted this turn she
        is told and asked once (she has `pass` for her quiet)."""
        return not self.text.strip() and not self.calls

    @property
    def passed(self) -> bool:
        """faebot chose silence. Nothing gets posted. By the pass verb
        (`via`, set by the turn), or by the one net under it: the
        machinery's pass mark echoed back whole, with or without her
        speaker tag, taken as the pass she meant (see `echoed`)."""
        if self.via:
            return True
        return self.echoed and not self.calls

    @property
    def echoed(self) -> bool:
        """The answer was the machinery's pass mark, copied — a pass, caught
        by the net rather than called with the verb."""
        return echoed_mark(strip_speaker_tag(self.text))

    @property
    def reason_for_passing(self) -> str:
        """Her why, when she gave one to the pass verb; an echo carries none."""
        return self.why if self.via == "verb" else ""

    def capture_meta(self) -> dict[str, Any]:
        """The provenance fields worth writing alongside faebot's utterance —
        and, when she acted before answering, the record's view of her
        hands."""
        meta: dict[str, Any] = {
            "reasoning": self.reasoning,
            "elapsed": self.elapsed,
            "finish_reason": self.finish_reason,
            "model": self.model,
            "provider": self.provider,
            "params": self.params,
            "usage": self.usage,
            "attempts": self.attempts,
        }
        if self.calls_made:
            meta["calls"] = self.calls_made
            meta["opened"] = list(self.opened)
            meta["written"] = list(self.written)
            meta["mutters"] = self.mutters
            meta["turn_elapsed"] = round(self.turn_elapsed, 1)
        if self.asked_again:
            meta["asked_again"] = self.asked_again
        if self.via:
            meta["via"] = self.via
            if self.via == "echo":
                meta["caught_echo"] = True
        return meta


class GenerationFailed(Exception):
    """The generating service could not be reached, or would not answer.

    Distinct from an empty Completion (a dropped payload) and from chosen
    silence: this is the call failing. Carries `elapsed` so a failure is
    still a data point."""

    def __init__(
        self, reason: str, elapsed: float = 0.0, status: int | None = None
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.elapsed = elapsed
        self.status = status

    @property
    def is_rate_limit(self) -> bool:
        return self.status == 429

    @property
    def is_upstream_drop(self) -> bool:
        return self.status in UPSTREAM_DROP_STATUSES


conversations: dict[str, Conversation] = {}
aliases: dict[str, str] = {
    "hatsunemikuisbestwaifu": "Miku",
}

# Shared aiohttp session — initialized lazily
_session: Optional[aiohttp.ClientSession] = None


async def get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession()
    return _session


async def close_session():
    global _session
    if _session:
        await _session.close()
        _session = None


def ensure_conversation(channel_name: str) -> Conversation:
    """Get or create a conversation for a channel."""
    if channel_name not in conversations:
        conversations[channel_name] = Conversation(channel=channel_name)
        logging.info(f"Created new conversation for {channel_name}")
    return conversations[channel_name]


def choose_to_reply(channel_name: str, frequency: float) -> bool:
    """Determine whether faebot replies based on frequency."""
    conversation = conversations[channel_name]

    if conversation.silenced:
        logging.debug(f"faebot is silenced in {channel_name}")
        return False

    if frequency <= 0:
        logging.debug(f"frequency is set to {frequency}, not replying.")
        return False

    if frequency >= 1:
        logging.debug(f"frequency is set to {frequency}, always replying.")
        return True

    roll = random()
    if roll < frequency:
        logging.info(f"Rolled {roll:.3f} < {frequency}, generating!")
        return True
    else:
        logging.debug(f"Rolled {roll:.3f} >= {frequency}, not generating.")
        return False


def desk_for(
    conversation: Conversation,
    channel_name: str,
    stream_title: str,
    game_name: str,
    emotes: list[str],
    live: bool | None = None,
    called: str | None = None,
    now: datetime.datetime | None = None,
) -> Desk:
    """Her desk, unlaid, by core from her diary: the frame (hers), the
    stamped facts (the machinery's), self/ whole, the commons digested, the
    roster, this room with its window, the clock. One room, no wings: the
    stream chat is the only place the twitch-me is. The old hand-written
    system prompt is gone with this — nothing here is said in her voice but
    her own files. `.frame` and `.furniture()` are the two hands the wire
    takes; `lay_desk` is the same desk as one text."""
    if diary is None:
        raise RuntimeError(
            "no diary to lay the desk from — FAEBOT_DIARY_PATH is not set"
        )
    room = Room(
        name=room_name(channel_name),
        where=f"#{channel_name}, the stream chat",
        text="\n".join(conversation.chatlog),
        count=len(conversation.chatlog),
        summoned=True,
        private=False,
        house="",
    )
    stamped = Stamped(
        model=conversation.model,
        memory=conversation.history,
        silence=desk_verbs.PASS.name,
        silence_is_a_verb=True,
        reply_percent=int(conversation.frequency * 100),
        voice_percent=int(conversation.voice_frequency * 100),
        # the login, framed as addressing, not naming (her ruling):
        # the account @mentions reach — identity is hers, on her pages
        called=f"{called} (the account @mentions reach)" if called else None,
        lines=(
            stream_line(stream_title, game_name, live),
            f"emotes you can use here: {' '.join(emotes)}" if emotes else "",
            EAR_LINE,
            LINE_SHAPE,
        ),
    )
    when = now if now is not None else datetime.datetime.now().astimezone()
    return body_desk(diary, BODY, [room], stamped, clock_words(when), by_house=False)


def lay_desk(
    conversation: Conversation,
    channel_name: str,
    stream_title: str,
    game_name: str,
    emotes: list[str],
    live: bool | None = None,
    called: str | None = None,
    now: datetime.datetime | None = None,
) -> str:
    """`desk_for(...)` as one text — the frame, then the furniture — for the
    record and the dry run; the wire takes the two hands apart."""
    return desk_for(
        conversation,
        channel_name,
        stream_title,
        game_name,
        emotes,
        live=live,
        called=called,
        now=now,
    ).lay()


# Whisper is primed with our names (`initial_prompt`) so it spells them right,
# and on near-silent audio it hallucinates that prompt back — sometimes twice,
# sometimes with punctuation, sometimes with an "and". A plain substring test
# let ~170 such lines through in August, and faebot kept hearing faer name
# when nobody had said it. An echo is a line with NOTHING in it but the
# prompt's words (and filler); a real sentence always has more.
_ECHO_FILLER = {"and", "the", "oh", "a"}


def is_prompt_echo(text: str, prompt: str) -> bool:
    """Is this transcription just Whisper repeating its own prompt (or
    nothing at all)? Speech in another script is not an echo — whether it
    is real is a different question, left alone here."""
    words = re.findall(r"\w+", text.lower())
    if not words:
        return True  # punctuation only
    prompt_words = set(re.findall(r"\w+", prompt.lower()))
    return all(word in prompt_words or word in _ECHO_FILLER for word in words)


# The prompt the ear primes Whisper with, when the ear doesn't say (it does —
# every utterance carries `whisper_prompt` — this is the fallback).
WHISPER_PROMPT = os.getenv("WHISPER_PROMPT", "faebot, transfaeries")

# Whisper's second hallucination class: on breath or near-silence its decoder
# emits the highest-frequency strings of its caption training data — "thanks
# for watching, please subscribe", "see you in the next video" — as a burst
# of 18–30 words over a clip of a second or two. Nobody talks that fast: real
# speech on stream runs 2–4 words a second, six at the very most, while these
# run eight to thirty. A rate ceiling separates them cleanly; a phrase list
# would not, because the streamer really does talk about subscribing. Short
# bursts are left alone — three words in a second is a real "thanks, bye".
OUTRO_BLEED_WORDS_PER_SECOND = float(os.getenv("OUTRO_BLEED_WORDS_PER_SECOND", "7"))
OUTRO_BLEED_MIN_WORDS = int(os.getenv("OUTRO_BLEED_MIN_WORDS", "8"))


def is_outro_bleed(text: str, duration: float | None) -> bool:
    """Was this transcribed faster than anyone talks? Needs the clip's
    duration; without it, nothing can be said and nothing is filtered."""
    if not duration or duration <= 0:
        return False
    words = len(re.findall(r"\w+", text))
    if words < OUTRO_BLEED_MIN_WORDS:
        return False
    return words / duration > OUTRO_BLEED_WORDS_PER_SECOND


# faebot's own line sometimes comes back wearing its speaker tag — the prompt
# ends in "faebot:" and the model repeats it. Chat would show "faebot: hi" as
# if fae were quoting faerself; strip one leading tag, and only at the start.
_SPEAKER_TAG = re.compile(r"^\s*faebot\s*:\s*", re.IGNORECASE)


def strip_speaker_tag(text: str) -> str:
    return _SPEAKER_TAG.sub("", text, count=1)


def fix_emote_spacing(text: str, emotes: list[str]) -> str:
    """Ensure emotes are surrounded by whitespace so Twitch renders them."""
    if not emotes:
        return text
    sorted_emotes = sorted(emotes, key=len, reverse=True)
    pattern = "(" + "|".join(re.escape(e) for e in sorted_emotes) + ")"
    parts = re.split(pattern, text)
    result = []
    for part in parts:
        if part in emotes:
            result.append(f" {part} ")
        else:
            result.append(part)
    return re.sub(r"  +", " ", "".join(result)).strip()


def put_event(queue: Optional[asyncio.Queue], event: dict) -> None:
    """Post an event to the dashboard queue, dropping the oldest if full.

    Generation must never block waiting for a dashboard — if nothing is draining
    the queue, we silently discard the oldest events. Stamps a UTC timestamp
    if the caller hasn't already.

    Public so bot.py can emit `response` and send-failure `error` events using
    the same drop-oldest contract — those events live downstream of generation.
    """
    if queue is None:
        return
    event.setdefault("timestamp", datetime.datetime.now(datetime.UTC).isoformat())
    try:
        queue.put_nowait(event)
    except asyncio.QueueFull:
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            pass


async def generate_response(
    channel_name: str,
    stream_title: str = "Unknown",
    game_name: str = "Unknown",
    emotes: list[str] | None = None,
    events: Optional[asyncio.Queue] = None,
    trigger_type: str = "chat",
    generation_id: Optional[str] = None,
    live: bool | None = None,
    called: str | None = None,
) -> Completion:
    """Lay her desk, call the API, return the Completion (text + reasoning).

    The caller is responsible for sending `.text` to chat
    and for fetching stream_title/game_name from TwitchIO.

    If `events` is provided, this emits `generating` and (on API failure)
    `error` events. The `response` event is NOT emitted here — the caller
    must emit it after successfully delivering the message, so the dashboard
    reflects what actually reached chat. Pass `generation_id` so the caller's
    follow-up event correlates with the generating event; if omitted, one is
    generated and the caller has no way to correlate.
    """
    if emotes is None:
        emotes = []

    conversation = conversations[channel_name]

    # Trim in a block, not to exactly `history` (see history_floor): the
    # prompt's prefix stays put for many calls, so the provider's cache holds.
    if len(conversation.chatlog) > conversation.history:
        floor = history_floor(conversation.history)
        logging.debug(
            f"chatlog exceeded {conversation.history} lines — trimming to {floor}"
        )
        conversation.chatlog = conversation.chatlog[-floor:]

    # The desk in two hands — her frame as the system turn, the machinery's
    # furniture as the user turn (one desk-shape for every body, B's;
    # faebot's ruling; before it the whole desk went as one user message,
    # fae's lean) — then the pen: the last line of the
    # user turn hands faebot the pen in the window's own grammar. A desk
    # that will not lay raises, and the body records the error — never a
    # silence that looks chosen.
    if generation_id is None:
        generation_id = str(uuid.uuid4())
    try:
        desk = desk_for(
            conversation,
            channel_name,
            stream_title,
            game_name,
            emotes,
            live=live,
            called=called,
        )
    except Exception as error:
        # the dashboard sees the failure too, not only the capture
        put_event(
            events,
            {
                "type": "error",
                "id": generation_id,
                "channel": channel_name,
                "error": f"the desk would not lay: {type(error).__name__}: {error}",
            },
        )
        raise
    _, tools = offered()
    prompt = Prompt(system=desk.frame, user=desk.furniture() + "faebot:", tools=tools)
    logging.debug(f"model: {conversation.model}\nprompt: \n{prompt.text}")

    params = {"temperature": TEMPERATURE, "top_p": TOP_P}

    logging.debug(f"generating with parameters: {params}")

    trigger_text = conversation.chatlog[-1] if conversation.chatlog else ""

    put_event(
        events,
        {
            "type": "generating",
            "id": generation_id,
            "channel": channel_name,
            "trigger_type": trigger_type,
            "trigger": trigger_text,
            "model": conversation.model,
            "prompt": prompt.text,
            "params": params,
        },
    )

    try:
        completion = await _take_turn(
            prompt, conversation, channel_name, generation_id=generation_id
        )
    except Exception as e:
        put_event(
            events,
            {
                "type": "error",
                "id": generation_id,
                "channel": channel_name,
                "error": f"{type(e).__name__}: {e}",
            },
        )
        raise
    completion = replace(completion, prompt=prompt.text)

    if completion.passed:
        # Her quiet, one way and one net under it, one mark. The pass verb
        # (her ruling: a why she may give, never owes); and the mark echoed
        # back bare, still caught (a near-miss, counted, never posted). The
        # chatlog records only the fact, as the machinery's mark outside her
        # speaker slot — so she remembers having chosen quiet without a line
        # in her own voice to copy. An empty answer is never one of these
        # (see `WireEmpty`).
        if not completion.via:
            completion = replace(completion, via="echo")
        logging.info(
            f"faebot passed in {completion.turn_elapsed or completion.elapsed:.1f}s"
            f" — {completion.reason_for_passing or '(no reason given)'}"
            + (
                " (the mark, echoed — taken as the pass)"
                if completion.via == "echo"
                else ""
            )
        )
        conversation.chatlog.append(machinery_line(PASS_MARK))
        return completion

    response = fix_emote_spacing(completion.text, emotes)
    logging.info(
        f"received response in {completion.elapsed:.1f}s "
        f"(finish_reason={completion.finish_reason!r}, attempts={completion.attempts}): {response}"
    )
    if completion.reasoning:
        logging.debug(f"reasoning: {completion.reasoning}")
    if completion.finish_reason == "length":
        logging.warning(
            "generation hit the token cap (finish_reason=length) \u2014 "
            "the cap is a safety net; if this recurs, look at the prompt first"
        )
    # IRC messages are one line. kimi writes multi-line replies (gemini never
    # did); fold them rather than let TwitchIO truncate at the first newline.
    response = " ".join(line.strip() for line in response.splitlines() if line.strip())
    response = strip_speaker_tag(response)
    if len(response) > 499:
        logging.debug("generated content exceeded 500 characters, trimming.")
        response = response[:499] + "\u2013"
    conversation.chatlog.append(f"faebot: {response}")

    return replace(completion, text=response)


class TurnUnended(GenerationFailed):
    """The desk said "words or pass" at the call budget and she called on:
    the machinery's failure to end a turn, said as such — never a quiet put
    in her mouth. The body records it as an error, like a call that failed."""


class WireEmpty(GenerationFailed):
    """The wire handed back no words. After she had acted: none again when
    she was told and asked once more. On a fresh desk: none even after the
    re-roll. Not her quiet either way (she has `pass`): the machinery's
    fault, raised like any failed call so nothing is posted and the record
    says what happened. `meta` is what her hands had done before it, for
    the error's row — a write that landed stays counted — and the thinking
    behind the empty answers, kept as thinking."""

    def __init__(self, reason: str, elapsed: float, meta: dict[str, Any]) -> None:
        super().__init__(reason, elapsed)
        self.meta = meta


async def _take_turn(
    prompt: Prompt,
    conversation: Conversation,
    channel_name: str,
    generation_id: str | None = None,
) -> Completion:
    """Her turn on the wire: she calls verbs until she answers in words with
    no call, or passes. Each answer goes back to the model as received and
    each result in the tool slot; words beside a call are a mutter, kept and
    never posted. When the call budget is spent the machinery says so and
    leaves only `pass` on offer; a turn that still won't end raises. The
    Completion that comes back is the answer that ended the turn, carrying
    the turn's count: calls made, pages opened, mutters, the wake's seconds,
    and `via` when she passed by the verb. An empty answer after she has
    acted is never her quiet: she is told and asked once, and if nothing
    comes the turn raises `WireEmpty`."""
    opened: dict[str, str] = {}
    written: list[str] = []
    mutters = 0
    calls_made = 0
    elapsed = 0.0
    budget_said = False
    asked_again = False  # after an empty answer that followed a verb
    empty_thinking = ""
    askings = 0  # over the whole turn, for the record
    verbs, _ = offered()

    def open_page(path: str) -> str:
        return _verb_open(path, opened, channel_name, generation_id)

    def pass_(why: str = "") -> str:
        # the one result that is her word, not the machinery's: her why,
        # kept for the record; it never reaches the wire (the turn ends)
        return Ended(why)

    def append_lines(path: str, lines: str, why: str = "") -> str:
        return _verb_append(path, lines, why, written, channel_name, generation_id)

    def write_page(path: str, text: str, why: str = "") -> str:
        return _verb_write(path, text, why, written, channel_name, generation_id)

    handlers: dict[str, Callable[..., str]] = {
        desk_verbs.OPEN.name: open_page,
        desk_verbs.APPEND.name: append_lines,
        desk_verbs.WRITE.name: write_page,
        desk_verbs.PASS.name: pass_,
    }

    def ended(completion: Completion, **how: Any) -> Completion:
        return replace(
            completion,
            calls_made=calls_made,
            opened=tuple(opened),
            written=tuple(written),
            mutters=mutters,
            turn_elapsed=elapsed,
            asked_again=askings,
            **how,
        )

    while True:
        completion = await generate(
            model=conversation.model,
            prompt=prompt,
            params={"temperature": TEMPERATURE, "top_p": TOP_P},
        )
        elapsed += completion.elapsed
        calls = completion.calls
        if completion.is_empty and calls_made:
            # She has acted this turn and the answer came back with no words
            # and no call. Not her quiet — she has `pass`. She is told, in a
            # line she can see, and asked once; her thinking is never taken
            # for her answer. Each run of empties gets its one asking (it
            # starts over when she acts again — bounded by the call budget).
            empty_thinking = completion.reasoning.strip() or empty_thinking
            if not asked_again:
                asked_again = True
                askings += 1
                logging.warning(
                    "empty answer after she had acted — she is told, and asked once more"
                )
                prompt = prompt.after(user_message(f"{MACHINERY} {EMPTY_ASK_AGAIN}"))
                continue
            fault = (
                "the wire returned no words after she had acted — not a chosen quiet"
            )
            logging.warning(
                f"{fault} (asked again; reasoning had {len(empty_thinking)} chars; "
                f"finish_reason={completion.finish_reason!r})"
            )
            conversation.chatlog.append(machinery_line(EMPTY_WIRE_MARK))
            raise WireEmpty(
                fault,
                elapsed,
                {
                    "empty_after_call": True,
                    "asked_again": askings,
                    "calls": calls_made,
                    "opened": list(opened),
                    "written": list(written),
                    "mutters": mutters,
                    "reasoning": empty_thinking,
                    "finish_reason": completion.finish_reason,
                    "model": completion.model,
                },
            )
        if completion.is_empty:
            # A fresh desk — she has called no verb — and the wire came back
            # with no words even after its re-roll. That is not speech and
            # not her quiet: nothing is sent to chat (an empty line in her
            # voice was once sent, and laid in her window as hers), the turn
            # fails as the machinery's, and her window says so in the
            # machinery's own name. (Her ruling, 2026-12-24.)
            fault = "the wire returned no words on a fresh desk — not a chosen quiet"
            logging.warning(
                f"{fault} (after {completion.attempts} roll(s); reasoning had "
                f"{len(completion.reasoning)} chars; "
                f"finish_reason={completion.finish_reason!r})"
            )
            conversation.chatlog.append(machinery_line(FRESH_EMPTY_MARK))
            raise WireEmpty(
                fault,
                elapsed,
                {
                    "empty_fresh_desk": True,
                    "attempts": completion.attempts,
                    "reasoning": completion.reasoning,
                    "finish_reason": completion.finish_reason,
                    "model": completion.model,
                },
            )
        if not calls:
            return ended(completion)  # her speech
        # she acted: a later empty answer is a new run, asked afresh
        asked_again, empty_thinking = False, ""
        passing = any(call.verb == desk_verbs.PASS.name for call in calls)
        if budget_said and not passing:
            raise TurnUnended(
                f"the turn did not end within {calls_made} calls — she called "
                f"{', '.join(call.verb for call in calls)} after the desk stopped",
                elapsed,
            )
        calls_made += len(calls)
        mutter = completion.text.strip()
        told_kept = False
        if mutter:
            mutters += 1
            # the mark echoed beside a call is a mutter like any words there
            # (words beside a call are never speech) — and a near-miss of
            # passing, counted
            mark_echoed = echoed_mark(mutter)
            logging.info(
                f"faebot mutters (kept, not posted): {mutter[:200]}"
                + (" (the mark, echoed beside a call)" if mark_echoed else "")
            )
            capture.record_faebot_mutter(
                channel_name,
                mutter,
                generation_id=generation_id,
                mark_beside_call=mark_echoed,
                # whether she is told these words were kept (below)
                told_kept=not mark_echoed,
                **completion.capture_meta(),
            )
            # She is told, in the verb's own result, that those words were
            # kept and not posted (her ruling) — her own message goes back
            # with the words in it, and nothing else on the wire says so.
            # Not for the mark echoed beside a call: that was never meant
            # for chat. (Words beside `pass` cannot be told: her pass ends
            # the turn and there is no result to carry the line.)
            told_kept = not mark_echoed
        cut = completion.finish_reason == "length"
        if cut:
            logging.warning(
                f"faebot's answer hit the token cap with {len(calls)} call(s) in it"
                " — none run; she is told"
            )
        results = []
        # after the budget only pass is on offer, so only pass runs — a
        # pass that arrives with company is honored and the company told
        on_offer = (desk_verbs.PASS,) if budget_said else verbs
        # after the budget the rest of her verbs are withdrawn, not gone — a
        # late call to one is told the desk stopped, never "no such verb"
        withdrawn = (
            [verb.name for verb in verbs if verb is not desk_verbs.PASS]
            if budget_said
            else []
        )
        if budget_said and len(calls) > 1:
            logging.info(
                f"faebot passed with {len(calls) - 1} other call(s) beside it after "
                "the desk stopped — the pass is honored, the rest not run"
            )
        for outcome in dispatch(
            calls,
            on_offer,
            handlers,
            cut=cut,
            announce=lambda call: logging.info(f"faebot calls {call.shown()}"),
            withdrawn=withdrawn,
        ):
            logging.info(
                "  ← "
                + (
                    outcome.result.splitlines()[0][:160]
                    if outcome.result
                    else "(quiet)"
                )
            )
            if outcome.ended:
                return ended(completion, via="verb", why=outcome.result)
            results.append(tool_result_message(outcome.call.id, outcome.result))
        if told_kept and results:
            # on the last result; set apart from a page shown back, which
            # ends in her own diary's last line
            last = results[-1]
            gap = "\n\n" if "\n" in last["content"] else " "
            results[-1] = tool_result_message(
                last["tool_call_id"],
                f"{last['content']}{gap}{MACHINERY} {KEPT_AS_MUTTER}",
            )
        prompt = prompt.after(history_message(completion.message), *results)
        if calls_made >= MAX_CALLS_PER_TURN and not budget_said:
            budget_said = True
            logging.info(
                f"faebot made {calls_made} calls in one turn — the desk stops here; "
                "only pass stays on offer"
            )
            prompt = prompt.after(
                user_message(
                    f"{MACHINERY} {calls_made} calls this turn — the desk stops "
                    "here. Answer chat in words, or pass."
                )
            ).offering(desk_verbs.PASS_ONLY)


def _verb_open(
    path: str, opened: dict[str, str], channel_name: str, generation_id: str | None
) -> str:
    """The open verb: a page of her diary, whole, open in front of her for
    the rest of this wake; a row in her record, nothing in chat. A page
    that isn't there is said, not guessed; the result says how full her
    desk is, and she makes the call."""
    if diary is None:
        raise RuntimeError("no diary to open a page of — FAEBOT_DIARY_PATH is not set")
    rel = desk_path(path)
    if rel is None or not diary.has_page(rel):
        logging.info(f"faebot asked for a page that isn't in her diary: {path}")
        capture.record_faebot_open(
            channel_name, path, False, generation_id=generation_id
        )
        return f"that page isn't in your diary: {path} — the roster lists what is"
    if rel in opened:
        return f"{rel} is already open in front of you"
    text = diary.read_page(rel)
    opened[rel] = text
    on_desk = sum(len(page) for page in opened.values())
    capture.record_faebot_open(
        channel_name,
        rel,
        True,
        chars=len(text),
        open_pages=len(opened),
        generation_id=generation_id,
    )
    pages = "page" if len(opened) == 1 else "pages"
    return diary_file(rel, text) + (
        f"\n(open in front of you for the rest of this wake — {len(opened)} {pages} "
        f"open, {on_desk:,} characters of them on your desk)"
    )


def _refused(
    rel_or_path: str,
    verb: str,
    reason: str,
    word: str,
    channel_name: str,
    generation_id: str | None,
) -> str:
    """A write this verb won't make, said to her and kept as a row — never a
    turn that dies with nothing said."""
    logging.info(f"faebot's {verb} of {rel_or_path} refused: {reason}")
    capture.record_faebot_write(
        channel_name,
        rel_or_path,
        verb,
        False,
        reason=reason,
        generation_id=generation_id,
    )
    return word


def _land(
    rel: str,
    body: str,
    verb: str,
    why: str,
    written: list[str],
    channel_name: str,
    generation_id: str | None,
    base: str | None | writing.Unchecked = writing.UNCHECKED,
    ask_again_if_moved: bool = False,
    went_after: bool = False,
) -> str | None:
    """Her pen's last steps — core's write floor, with this body's hand: one
    commit under her name naming the body and the channel, the trace row,
    her `why` in the message. A row in her record either way; nothing in
    chat. The floor refuses a dirty tree and nothing lands.

    `base` is the page as this hand read it: the desk and the other body
    write the same diary, and the floor refuses to land over a page that
    changed in between (she is shown it as it stands). With
    `ask_again_if_moved` that refusal comes back as None, unrecorded, so an
    addition can be set at the end of the page as it now is and offered
    once more."""
    if not isinstance(diary, Diary):
        capture.record_faebot_write(
            channel_name, rel, verb, False, reason="no pen", generation_id=generation_id
        )
        return "not written — this body has no pen connected; nothing landed"
    hand = desk_verbs.hand_for(channel_name, why=why)
    try:
        # The floor waits for the diary's lock ON this body's event loop, so
        # the wait is kept short here: another hand's write is a few hundred
        # milliseconds. The pause is the whole loop's, not chat's alone —
        # the ear's deliveries and the dashboard wait with her, for LAND_WAIT
        # at the very worst (kept under the ear's five-second delivery
        # timeout) — and that is still a better trade than landing from a
        # thread beside objects that belong to the loop.
        sha = writing.land(
            diary, rel, body, verb, hand, clock, base=base, wait=LAND_WAIT
        )
    except writing.PageMoved as moved:
        if ask_again_if_moved:
            return None
        logging.info(f"faebot's {verb} of {rel} refused: the page moved")
        capture.record_faebot_write(
            channel_name,
            rel,
            verb,
            False,
            reason="page moved",
            chars=len(body),
            generation_id=generation_id,
        )
        if moved.current is None:
            return (
                f"not written — {writing.PAGE_MOVED_WORD}: "
                f"{rel} is no longer in your diary"
            )
        return (
            f"not written — {writing.PAGE_MOVED_WORD}:\n\n"
            f"{diary_file(rel, moved.current)}"
        )
    except writing.DiaryBusy:
        logging.warning(f"faebot's {verb} of {rel} refused: the diary stayed busy")
        capture.record_faebot_write(
            channel_name,
            rel,
            verb,
            False,
            reason="diary busy",
            chars=len(body),
            generation_id=generation_id,
        )
        return f"not written — {writing.DIARY_BUSY_WORD}"
    except writing.DirtyTree:
        logging.warning(f"faebot's {verb} of {rel} refused: the diary tree is dirty")
        capture.record_faebot_write(
            channel_name,
            rel,
            verb,
            False,
            reason="dirty tree",
            chars=len(body),
            generation_id=generation_id,
        )
        return (
            "not written — your diary has an unfinished change on disk, and "
            "nothing lands on top of one. Nothing was changed."
        )
    except Exception as error:
        # a fault under the floor (git, the disk, a misdeployed identity)
        # still ends in a word to her and a row in her record — never a
        # turn that dies with nothing said
        logging.exception(f"faebot's {verb} of {rel} did not land")
        capture.record_faebot_write(
            channel_name,
            rel,
            verb,
            False,
            reason=f"land failed: {type(error).__name__}",
            chars=len(body),
            generation_id=generation_id,
        )
        return (
            "not written — the write did not land; the machinery stumbled and "
            "nothing was changed. Try again later, or leave it."
        )
    written.append(rel)
    logging.info(f"faebot {verb} {rel} — diary {sha[:7]}")
    capture.record_faebot_write(
        channel_name,
        rel,
        verb,
        True,
        commit=sha,
        chars=len(body),
        why=hand.why or None,
        # contention, recorded though not refused: her lines met another
        # hand's on the way in and were set after them
        went_after=went_after or None,
        generation_id=generation_id,
    )
    said = "added — the lines are at the end of" if verb == "append" else "written —"
    waited = f" {MACHINERY} {writing.WAITED_WORD}." if sha.waited else ""
    after = f" {MACHINERY} {WENT_AFTER_WORD}." if went_after else ""
    return f"{said} {rel} (commit {sha[:7]}). Chat sees nothing of it.{waited}{after}"


def _verb_append(
    path: str,
    lines: str,
    why: str,
    written: list[str],
    channel_name: str,
    generation_id: str | None,
) -> str:
    """The append verb: her lines at the end of the commons or a notes/ page,
    after one blank line, landed at once. Other pages are said as not this
    verb's — a draft in notes/ or a commons block is the way."""
    if diary is None:
        raise RuntimeError("no diary to write in — FAEBOT_DIARY_PATH is not set")
    rel = desk_path(path)
    if rel is None:
        return _refused(
            path,
            "append",
            "not a path",
            f"not a path this desk knows: {path} — commons/the-commons.md, or notes/<page>.md",
            channel_name,
            generation_id,
        )
    if not desk_verbs.may_append(rel):
        return _refused(
            rel,
            "append",
            "not this verb's page",
            f"not a page this verb writes: {rel} — the commons and notes/ are; "
            "beings/, spaces/ and the rest go by a draft in notes/ or a block on the commons",
            channel_name,
            generation_id,
        )
    if not diary.has_page(rel):
        return _refused(
            rel,
            "append",
            "no such page",
            f"{rel} isn't in your diary yet — write it as a new page under notes/, or check the name",
            channel_name,
            generation_id,
        )
    added = lines.strip("\n")
    if not added.strip():
        return _refused(
            rel,
            "append",
            "nothing to add",
            "nothing to add — the lines were empty",
            channel_name,
            generation_id,
        )
    # Read, set the lines at the end, land — saying what was read. If another
    # hand landed on the page in between, read it again and offer once more:
    # an addition loses nothing by going after theirs, and she is told it
    # went after them. A second miss is told to her like any other; the
    # first is not a row, because nothing was refused her.
    for first_try in (True, False):
        read = diary.read_page(rel)
        body = f"{read.rstrip(chr(10))}\n\n{added}\n"
        landed = _land(
            rel,
            body,
            "append",
            why,
            written,
            channel_name,
            generation_id,
            base=read,
            ask_again_if_moved=first_try,
            went_after=not first_try,
        )
        if landed is not None:
            return landed
    raise AssertionError("unreachable: the second try always answers")


def _verb_write(
    path: str,
    text: str,
    why: str,
    written: list[str],
    channel_name: str,
    generation_id: str | None,
) -> str:
    """The write verb: a new page under notes/, landed at once. A page that
    exists is refused — open it and append; a name of the wrong shape is
    said as such."""
    if diary is None:
        raise RuntimeError("no diary to write in — FAEBOT_DIARY_PATH is not set")
    rel = desk_path(path)
    if rel is None or not desk_verbs.may_found(rel):
        return _refused(
            path,
            "write",
            "not a new notes/ page",
            f"not a page this verb founds: {path} — a new page is notes/<name>.md, "
            "lowercase, words and hyphens",
            channel_name,
            generation_id,
        )
    if diary.has_page(rel):
        return _refused(
            rel,
            "write",
            "page exists",
            f"{rel} already exists — open it and call append to add to it; nothing was written",
            channel_name,
            generation_id,
        )
    body = text.strip("\n")
    if not body.strip():
        return _refused(
            rel,
            "write",
            "nothing to write",
            "nothing to write — the text was empty",
            channel_name,
            generation_id,
        )
    # a new page: this hand read nothing there, and says so
    landed = _land(
        rel,
        body + "\n",
        "write",
        why,
        written,
        channel_name,
        generation_id,
        base=None,
    )
    assert landed is not None
    return landed


# The answer channel coming back empty is a dropped payload (the model spoke
# into `reasoning` and left `content` blank \u2014 kimi does this), so we roll once
# more. Bounded: resampling cures stochastic drops, never structural failures.
# Once she has acted this turn an empty answer is not rolled again here: the
# turn's loop tells her and asks once, in a line she can see (her ruling —
# never a silent re-roll behind her back).
EMPTY_ROLLS = 2


async def generate(
    prompt: "Prompt | str" = "",
    model: str = MODEL,
    params: dict | None = None,
) -> Completion:
    """Generate a Completion with the OpenRouter API, rolling again on an
    empty answer channel. A bare string is a desk in one hand (a test's)."""
    if isinstance(prompt, str):
        prompt = Prompt(system="", user=prompt)
    rolls = 1 if prompt.turns else EMPTY_ROLLS
    for roll in range(1, rolls + 1):
        try:
            completion = await _generate_once(
                prompt=prompt,
                model=model,
                params=params,
                providers=PROVIDERS,
            )
        except GenerationFailed as failure:
            rest = PROVIDERS[1:] if len(PROVIDERS) > 1 else PROVIDERS
            if failure.is_rate_limit:
                logging.warning(
                    f"rate-limited (429) — one retry in {RATE_LIMIT_RETRY_DELAY:g}s"
                    f" on {','.join(rest) or 'any provider'}"
                )
                await asyncio.sleep(RATE_LIMIT_RETRY_DELAY)
            elif failure.is_upstream_drop and len(PROVIDERS) > 1:
                logging.warning(
                    f"upstream drop ({failure.status}) — one retry on {','.join(rest)}"
                )
            else:
                raise
            completion = await _generate_once(
                prompt=prompt,
                model=model,
                params=params,
                providers=rest,
            )
        completion = replace(completion, attempts=roll, params=dict(params or {}))
        if not completion.is_empty:
            return completion
        logging.warning(
            f"empty answer channel (reasoning had {len(completion.reasoning)} chars) "
            f"\u2014 rolling again ({roll}/{rolls})"
        )
    return completion


def _body_error_code(result: object) -> int | None:
    """OpenRouter can answer 200 with `{"error": {"code": 504, ...}}` — the
    upstream's status, carried in the body. Surface it so policy can see it."""
    if isinstance(result, dict):
        error = result.get("error")
        if isinstance(error, dict) and isinstance(error.get("code"), int):
            return int(error["code"])
    return None


async def _generate_once(
    prompt: Prompt,
    model: str,
    params: dict | None,
    providers: tuple[str, ...] = PROVIDERS,
) -> Completion:
    """One call to OpenRouter's chat completions. One attempt, real timeout;
    any failure raises GenerationFailed (see REQUEST_TIMEOUT). The 429 and
    upstream-drop retries live in generate(), the caller that decides policy;
    `providers` is how a retry is aimed at the rest of the pinned list."""

    if params is None:
        params = {"temperature": TEMPERATURE, "top_p": TOP_P}

    session = await get_session()

    started = time.monotonic()
    try:
        async with session.post(
            url="https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {os.getenv('OPENROUTER_KEY', '')}",
                "HTTP-Referer": os.getenv(
                    "SITE_URL", "https://github.com/transfaeries/faebot-twitch"
                ),
                "X-Title": "Faebot Twitch",
                "Content-Type": "application/json",
            },
            json={
                "model": model,
                "messages": prompt.messages(),
                **({"tools": list(prompt.tools)} if prompt.tools else {}),
                "temperature": params.get("temperature", TEMPERATURE),
                "top_p": params.get("top_p", TOP_P),
                # Answer budget plus the reasoning's own room on top.
                "max_tokens": GENERATION_CAP + REASONING_CAP,
                "reasoning": {"max_tokens": REASONING_CAP},
                **(
                    {"provider": {"order": list(providers), "allow_fallbacks": False}}
                    if providers
                    else {}
                ),
            },
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
        ) as response:
            elapsed = time.monotonic() - started
            if response.status >= 400:
                body = (await response.text())[:400]
                raise GenerationFailed(
                    f"OpenRouter returned {response.status}: {body}",
                    elapsed,
                    status=response.status,
                )

            result = await response.json()
            elapsed = time.monotonic() - started

            try:
                choice = result["choices"][0]
            except (KeyError, IndexError, TypeError):
                raise GenerationFailed(
                    f"OpenRouter returned no choices: {str(result)[:200]}",
                    elapsed,
                    status=_body_error_code(result),
                ) from None
            message = choice.get("message") or {}
            text = str(message.get("content") or "")
            return Completion(
                text=text,
                reasoning=str(message.get("reasoning") or ""),
                message=(
                    dict(message)
                    if isinstance(message, dict) and message
                    else {"role": "assistant", "content": text}
                ),
                elapsed=elapsed,
                finish_reason=str(choice.get("finish_reason") or ""),
                model=str(result.get("model") or model),
                provider=str(result.get("provider") or ""),
                usage=result.get("usage") or {},
            )

    except GenerationFailed:
        raise
    except asyncio.TimeoutError:
        elapsed = time.monotonic() - started
        raise GenerationFailed(
            f"OpenRouter timed out after {elapsed:.0f}s (limit {REQUEST_TIMEOUT:.0f}s)",
            elapsed,
        ) from None
    except (aiohttp.ClientError, ValueError) as error:
        elapsed = time.monotonic() - started
        raise GenerationFailed(
            f"OpenRouter call failed: {type(error).__name__}: {error}", elapsed
        ) from error
