"""Tests for core.py — faebot's brain, no platform dependencies needed."""

import asyncio
import datetime
import time
import pytest
from unittest.mock import patch
from aioresponses import aioresponses as aioresponses_ctx
from faebot_core.diary import DiaryReader

import core
import desk_verbs


# ── ensure_conversation ──────────────────────────────────────────────


class TestEnsureConversation:
    def test_creates_new_conversation(self):
        conv = core.ensure_conversation("newchannel")
        assert conv.channel == "newchannel"
        assert "newchannel" in core.conversations

    def test_returns_existing_conversation(self):
        first = core.ensure_conversation("samechannel")
        first.frequency = 0.99
        second = core.ensure_conversation("samechannel")
        assert first is second
        assert second.frequency == 0.99

    def test_defaults(self):
        """Defaults come from the env-readable module constants."""
        conv = core.ensure_conversation("defaults")
        assert conv.frequency == core.FREQUENCY
        assert conv.voice_frequency == core.VOICE_FREQUENCY
        assert conv.history == core.HISTORY
        assert conv.model == core.MODEL
        assert conv.silenced is False
        assert conv.chatlog == []


# ── choose_to_reply ──────────────────────────────────────────────────


class TestChooseToReply:
    def test_silenced_never_replies(self, conversation):
        conversation.silenced = True
        assert core.choose_to_reply("testchannel", 1.0) is False

    def test_zero_frequency_never_replies(self, conversation):
        assert core.choose_to_reply("testchannel", 0.0) is False

    def test_negative_frequency_never_replies(self, conversation):
        assert core.choose_to_reply("testchannel", -0.5) is False

    def test_frequency_1_always_replies(self, conversation):
        assert core.choose_to_reply("testchannel", 1.0) is True

    def test_frequency_above_1_always_replies(self, conversation):
        assert core.choose_to_reply("testchannel", 5.0) is True

    @patch("core.random", return_value=0.05)
    def test_roll_below_frequency_replies(self, mock_random, conversation):
        assert core.choose_to_reply("testchannel", 0.1) is True

    @patch("core.random", return_value=0.5)
    def test_roll_above_frequency_skips(self, mock_random, conversation):
        assert core.choose_to_reply("testchannel", 0.1) is False

    @patch("core.random", return_value=0.1)
    def test_roll_equal_to_frequency_skips(self, mock_random, conversation):
        """Edge case: roll == frequency should NOT reply (strict less-than)."""
        assert core.choose_to_reply("testchannel", 0.1) is False


# ── fix_emote_spacing ────────────────────────────────────────────────


class TestFixEmoteSpacing:
    def test_no_emotes_returns_unchanged(self):
        assert core.fix_emote_spacing("hello world", []) == "hello world"

    def test_emote_gets_padded(self):
        result = core.fix_emote_spacing("hiTransf23Botlovebye", ["Transf23Botlove"])
        assert result == "hi Transf23Botlove bye"

    def test_already_spaced_emote_stays_clean(self):
        result = core.fix_emote_spacing("hi Transf23Botlove bye", ["Transf23Botlove"])
        assert result == "hi Transf23Botlove bye"

    def test_multiple_emotes(self):
        emotes = ["transf23Yay", "transf23Botlove"]
        result = core.fix_emote_spacing("transf23Yayhello transf23Botlove", emotes)
        assert "transf23Yay" in result
        assert "transf23Botlove" in result
        # Each emote should be space-separated from surrounding text
        assert "transf23Yay hello" in result or "transf23Yay hello" in result

    def test_longer_emote_matched_first(self):
        """transf23Fluttering should match before transf23Flutter."""
        emotes = ["transf23Flutter", "transf23Fluttering"]
        result = core.fix_emote_spacing("transf23Fluttering", emotes)
        assert result == "transf23Fluttering"

    def test_no_double_spaces(self):
        result = core.fix_emote_spacing(" transf23Yay  transf23Yay ", ["transf23Yay"])
        assert "  " not in result


# ── lay_desk (the house: her desk laid by core from her diary) ────────


def _lines(text):
    return text.splitlines()


class TestLayDesk:
    def test_the_frame_is_hers_and_comes_first(self, conversation):
        desk = core.lay_desk(conversation, "testchannel", "Test Stream", "Art", [])
        assert desk.startswith("↳ from your diary, frames/preamble.md:")
        assert "You are the twitch body: short, hot, live." in desk
        assert desk.index("frames/preamble.md") < desk.index("frames/twitch.md")
        # nothing of the old hand-written prompt survives
        assert "I'm faebot! I'm a faerie" not in desk

    def test_a_missing_frame_is_a_labeled_absence(self, conversation, village):
        (village / "frames" / "twitch.md").unlink()
        desk = core.lay_desk(conversation, "testchannel", "t", "g", [])
        assert "nothing filed under frames/twitch.md" in desk

    def test_the_stamped_facts(self, conversation):
        conversation.model = "some-model/v1"
        conversation.frequency = 0.15
        conversation.voice_frequency = 0.05
        conversation.history = 42
        desk = core.lay_desk(
            conversation,
            "testchannel",
            "Making Art",
            "Art",
            ["transf23Botlove", "transf23Yay"],
            live=True,
            called="faebot_01",
        )
        lines = _lines(desk)
        assert "- you are running on some-model/v1" in lines
        assert "- your memory of this room holds about the last 42 messages" in lines
        assert (
            "- in this house you are called faebot_01 (the account @mentions reach)"
            in lines
        )
        assert any("about 15% of what is said is put to you" in line for line in lines)
        assert any("hear spoken, about 5% is put to you" in line for line in lines)
        assert '- the stream is live — title "Making Art", game Art' in lines
        assert "- emotes you can use here: transf23Botlove transf23Yay" in lines
        assert f"- {core.EAR_LINE}" in lines
        assert f"- {core.LINE_SHAPE}" in lines
        # her quiet is a verb she calls (the loop), not a sentinel she says
        verb = (
            f"- to say nothing, call {core.desk_verbs.PASS.name} and nothing is posted"
        )
        assert verb in lines
        # the verb stays last of the stamped block, nearest the pen
        assert lines.index(verb) > lines.index(f"- {core.LINE_SHAPE}")

    def test_the_stream_state_live_offline_or_unread(self, conversation):
        kwargs = dict(
            channel_name="testchannel", stream_title="t", game_name="g", emotes=[]
        )
        assert '- the stream is live — title "t", game g' in core.lay_desk(
            conversation, live=True, **kwargs
        )
        assert '- the stream is offline — title "t", game g' in core.lay_desk(
            conversation, live=False, **kwargs
        )
        unread = core.lay_desk(conversation, **kwargs)
        assert "hasn't been read yet" in unread and '"t"' in unread

    def test_no_emotes_no_emote_line(self, conversation):
        desk = core.lay_desk(conversation, "testchannel", "t", "g", [])
        assert "emotes you can use" not in desk

    def test_the_room_is_the_stream_chat_with_its_window(self, conversation):
        conversation.chatlog = [
            "viewer: hello faebot!",
            "[streamer voice] testchannel: hi",
        ]
        desk = core.lay_desk(conversation, "testchannel", "t", "g", [])
        assert (
            "=== #testchannel, the stream chat — the room that summoned you ===" in desk
        )
        assert (
            "The stream chat, where I am short and hot." in desk
        )  # spaces/twitch-testchannel.md
        assert "--- the last 2 messages in #testchannel, the stream chat ---" in desk
        assert "viewer: hello faebot!\n[streamer voice] testchannel: hi" in desk
        assert "— in " not in desk  # one room, no wings

    def test_the_diary_rides_whole_and_the_commons_is_digested(self, conversation):
        desk = core.lay_desk(conversation, "testchannel", "t", "g", [])
        assert "↳ from your diary, self/personality.md:" in desk
        assert "a letter to the twitch-me" in desk
        assert "twitch-testchannel" in desk  # the roster names the room

    def test_the_clock_is_last(self, conversation):
        import datetime as dt

        when = dt.datetime(2026, 10, 7, 18, 0, tzinfo=dt.timezone.utc)
        desk = core.lay_desk(conversation, "testchannel", "t", "g", [], now=when)
        assert desk.rstrip().endswith("(18:00 UTC).") or desk.rstrip().endswith(
            "18:00 UTC."
        )

    def test_no_diary_no_desk(self, conversation):
        core.diary = None
        with pytest.raises(RuntimeError, match="FAEBOT_DIARY_PATH"):
            core.lay_desk(conversation, "testchannel", "t", "g", [])

    def test_room_name_maps_the_channel_to_the_diary(self):
        assert core.room_name("transfaeries") == "twitch-transfaeries"

    @pytest.mark.parametrize("limit,floor", [(50, 40), (10, 8), (4, 4)])
    def test_history_floor_drops_a_fifth(self, limit, floor):
        assert core.history_floor(limit) == floor


# ── the whisper prompt echo ──────────────────────────────────────────


class TestIsPromptEcho:
    PROMPT = "faebot, transfaeries"

    @pytest.mark.parametrize(
        "text",
        [
            "faebot, transfaeries",
            "faebot, transfaeries  faebot, transfaeries",
            "Faebot.",
            "faebot!",
            "and faebot, transfaeries",
            "the faebot transfaeries",
            "",
            "...",
        ],
    )
    def test_echoes(self, text):
        assert core.is_prompt_echo(text, self.PROMPT)

    @pytest.mark.parametrize(
        "text",
        [
            "hello faebot, can you hear me?",
            "faebot dearest",
            "thank you faebot",
            "I love speedruns, faebot",
            "and guess who else is back, faebot is back",
            "we heal at least",
            "ようこそ",  # another script is not an echo (a different question)
        ],
    )
    def test_real_speech(self, text):
        assert not core.is_prompt_echo(text, self.PROMPT)


# ── the silence sentinel ─────────────────────────────────────────────


class TestIsOutroBleed:
    BURST = " ".join(["thanks for watching please subscribe"] * 5)  # 25 words

    def test_a_burst_over_a_short_clip_is_bleed(self):
        assert core.is_outro_bleed(self.BURST, 1.5)  # ~17 w/s

    def test_the_same_words_at_talking_speed_are_speech(self):
        assert not core.is_outro_bleed(self.BURST, 9.0)  # ~2.8 w/s

    def test_short_bursts_are_left_alone(self):
        assert not core.is_outro_bleed("thanks for watching", 0.6)  # 5 w/s, 3 words

    def test_no_duration_says_nothing(self):
        assert not core.is_outro_bleed(self.BURST, None)
        assert not core.is_outro_bleed(self.BURST, 0)


class TestStripSpeakerTag:
    def test_leading_tag_is_stripped_once(self):
        assert core.strip_speaker_tag("faebot: hi chat") == "hi chat"
        assert core.strip_speaker_tag("Faebot : hi") == "hi"
        assert core.strip_speaker_tag("faebot: faebot: hi") == "faebot: hi"

    def test_a_tag_mid_sentence_is_speech(self):
        assert core.strip_speaker_tag("i said faebot: hi") == "i said faebot: hi"

    def test_untagged_text_is_untouched(self):
        assert core.strip_speaker_tag("hi chat") == "hi chat"


class TestTheOldSentinelIsHerWords:
    """The net on NOTHING-TO-SAY is retired (her ruling, 2026-12-24): said
    as words it is her words, and chat hears them."""

    def test_the_sentinel_said_as_words_is_not_a_pass(self):
        for words in (
            "NOTHING-TO-SAY",
            "nothing to say",
            "  Nothing-To-Say.",
            "NOTHING-TO-SAY — they're mid-conversation, I'll listen",
            "faebot: NOTHING-TO-SAY — letting fae focus",
        ):
            completion = core.Completion(text=words)
            assert not completion.passed, words
            assert not completion.is_empty

    def test_empty_is_a_drop_not_silence(self):
        assert core.Completion(text="").is_empty
        assert not core.Completion(text="").passed
        assert not core.Completion(text="   ").passed

    def test_desk_tells_faebot_the_verb(self, conversation):
        desk = core.lay_desk(conversation, "testchannel", "t", "g", [])
        assert "to say nothing, call pass" in desk
        assert "NOTHING-TO-SAY" not in desk


# ── generate (OpenRouter API) ────────────────────────────────────────


class TestGenerate:
    @pytest.mark.asyncio
    async def test_successful_generation(self, openrouter_success):
        openrouter_success("test response")
        result = await core.generate(prompt="hello")
        assert result.text == "test response"
        assert result.reasoning == ""
        assert result.attempts == 1
        await core.close_session()

    @pytest.mark.asyncio
    async def test_4xx_raises_generation_failed(self):
        """No fallback text is returned (it used to be POSTED to chat)."""
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                status=403,
                payload={"error": "forbidden"},
            )
            with pytest.raises(core.GenerationFailed, match="403"):
                await core.generate(prompt="hello")
            await core.close_session()

    @pytest.mark.asyncio
    async def test_5xx_raises_without_retrying(self):
        """One request, one chance: a 500 is a failure, not a retry loop."""
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                status=500,
                payload={"error": "server error"},
            )
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "never reached"}}]},
            )
            with pytest.raises(core.GenerationFailed, match="500"):
                await core.generate(prompt="hello")
            calls = sum(len(c) for c in mocked.requests.values())
            assert calls == 1
            await core.close_session()

    @pytest.mark.asyncio
    async def test_429_gets_exactly_one_retry_aimed_past_the_pool_that_said_no(
        self, monkeypatch
    ):
        """A shared-pool rate limit clears in a second — but the pool that
        said no is the one a same-list retry asks again (five asks lost that
        way on 08-27). One retry, aimed at the rest of the pinned list."""
        monkeypatch.setattr(core, "RATE_LIMIT_RETRY_DELAY", 0)
        monkeypatch.setattr(core, "PROVIDERS", ("moonshotai", "modal"))
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                status=429,
                payload={"error": "rate limited"},
            )
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "recovered"}}]},
            )
            result = await core.generate(prompt="hello")
            assert result.text == "recovered"
            sent = [
                c.kwargs["json"] for calls in mocked.requests.values() for c in calls
            ]
            assert len(sent) == 2
            assert sent[0]["provider"]["order"] == ["moonshotai", "modal"]
            assert sent[1]["provider"] == {"order": ["modal"], "allow_fallbacks": False}
            await core.close_session()

    @pytest.mark.asyncio
    async def test_429_with_one_pinned_provider_still_retries_it(self, monkeypatch):
        """Nowhere else to aim: the one retry asks the same provider again,
        as it always did."""
        monkeypatch.setattr(core, "RATE_LIMIT_RETRY_DELAY", 0)
        monkeypatch.setattr(core, "PROVIDERS", ("moonshotai",))
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                status=429,
                payload={"error": "rate limited"},
            )
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "recovered"}}]},
            )
            result = await core.generate(prompt="hello")
            assert result.text == "recovered"
            sent = [
                c.kwargs["json"] for calls in mocked.requests.values() for c in calls
            ]
            assert [s["provider"]["order"] for s in sent] == [["moonshotai"]] * 2
            await core.close_session()

    @pytest.mark.asyncio
    async def test_429_twice_fails_after_the_one_retry(self, monkeypatch):
        monkeypatch.setattr(core, "RATE_LIMIT_RETRY_DELAY", 0)
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                status=429,
                payload={"error": "rate limited"},
                repeat=True,
            )
            with pytest.raises(core.GenerationFailed, match="429") as info:
                await core.generate(prompt="hello")
            assert info.value.is_rate_limit
            calls = sum(len(c) for c in mocked.requests.values())
            assert calls == 2
            await core.close_session()

    @pytest.mark.asyncio
    async def test_504_retries_once_on_the_rest_of_the_pinned_list(self, monkeypatch):
        """An upstream drop is retried ONCE, aimed at the pinned providers
        after the one that dropped — never outside the pin."""
        monkeypatch.setattr(core, "PROVIDERS", ("moonshotai", "modal"))
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                status=504,
                payload={"error": {"message": "The operation was aborted"}},
            )
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "caught by modal"}}]},
            )
            result = await core.generate(prompt="hello")
            assert result.text == "caught by modal"
            sent = [
                c.kwargs["json"] for calls in mocked.requests.values() for c in calls
            ]
            assert len(sent) == 2
            assert sent[0]["provider"]["order"] == ["moonshotai", "modal"]
            assert sent[1]["provider"] == {"order": ["modal"], "allow_fallbacks": False}
            await core.close_session()

    @pytest.mark.asyncio
    async def test_504_inside_a_200_body_counts_as_a_drop(self, monkeypatch):
        """OpenRouter answers 200 with `{"error": {"code": 504}}` when the
        upstream aborts mid-call; that is the drop we actually see."""
        monkeypatch.setattr(core, "PROVIDERS", ("moonshotai", "modal"))
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={
                    "error": {"message": "The operation was aborted", "code": 504}
                },
            )
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "caught by modal"}}]},
            )
            result = await core.generate(prompt="hello")
            assert result.text == "caught by modal"
            await core.close_session()

    @pytest.mark.asyncio
    async def test_504_with_nowhere_else_to_go_is_final(self, monkeypatch):
        """One pinned provider: a drop has no second address, so it fails."""
        monkeypatch.setattr(core, "PROVIDERS", ("moonshotai",))
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                status=504,
                payload={"error": {"message": "The operation was aborted"}},
            )
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "never reached"}}]},
            )
            with pytest.raises(core.GenerationFailed, match="504") as info:
                await core.generate(prompt="hello")
            assert info.value.is_upstream_drop and not info.value.is_rate_limit
            calls = sum(len(c) for c in mocked.requests.values())
            assert calls == 1
            await core.close_session()

    @pytest.mark.asyncio
    async def test_network_error_raises_generation_failed(self, openrouter_error):
        openrouter_error(status=500, repeat=True)
        with pytest.raises(core.GenerationFailed):
            await core.generate(prompt="hello")
        await core.close_session()

    @pytest.mark.asyncio
    async def test_timeout_raises_generation_failed_with_elapsed(self):
        import asyncio as _asyncio

        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                exception=_asyncio.TimeoutError(),
            )
            with pytest.raises(core.GenerationFailed, match="timed out") as info:
                await core.generate(prompt="hello")
            assert info.value.elapsed >= 0
            assert not info.value.is_rate_limit
            calls = sum(len(c) for c in mocked.requests.values())
            assert calls == 1
            await core.close_session()

    @pytest.mark.asyncio
    async def test_malformed_response_raises(self):
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"unexpected": "format"},
            )
            with pytest.raises(core.GenerationFailed, match="no choices"):
                await core.generate(prompt="hello")
            await core.close_session()

    @pytest.mark.asyncio
    async def test_request_carries_pinned_sampling_and_timeout(self):
        """Sampling is pinned (no lottery, no top_k, no seed) and every
        request has a real timeout."""
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "ok"}}]},
            )
            await core.generate(
                prompt="hello", params={"temperature": 1.0, "top_p": 0.95}
            )
            (request,) = [call for calls in mocked.requests.values() for call in calls]
        body = request.kwargs["json"]
        assert body["temperature"] == 1.0
        assert body["top_p"] == 0.95
        assert "top_k" not in body and "seed" not in body
        timeout = request.kwargs["timeout"]
        assert timeout.total == core.REQUEST_TIMEOUT
        await core.close_session()

    @pytest.mark.asyncio
    async def test_provider_and_params_ride_on_the_completion(self):
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={
                    "provider": "Moonshot AI",
                    "choices": [{"message": {"content": "ok"}}],
                },
            )
            result = await core.generate(
                prompt="hello", params={"temperature": 0.7, "top_p": 0.9}
            )
        assert result.provider == "Moonshot AI"
        assert result.params == {"temperature": 0.7, "top_p": 0.9}
        assert result.capture_meta()["provider"] == "Moonshot AI"
        assert result.capture_meta()["params"] == {"temperature": 0.7, "top_p": 0.9}
        await core.close_session()

    @pytest.mark.asyncio
    async def test_reasoning_and_content_kept_apart(self):
        """`content` is the answer channel, `reasoning` a separate one — both
        survive, neither leaks into the other."""
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={
                    "model": "moonshotai/kimi-k3",
                    "choices": [
                        {
                            "message": {
                                "content": "hi chat!",
                                "reasoning": "they said hello, I should say hi",
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"completion_tokens": 40},
                },
            )
            result = await core.generate(prompt="hello")
        assert result.text == "hi chat!"
        assert result.reasoning == "they said hello, I should say hi"
        assert result.finish_reason == "stop"
        assert result.model == "moonshotai/kimi-k3"
        assert result.usage == {"completion_tokens": 40}
        assert result.elapsed >= 0
        await core.close_session()

    @pytest.mark.asyncio
    async def test_request_sends_reasoning_room_on_top_of_answer_cap(self):
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "ok"}}]},
            )
            await core.generate(prompt="hello", model="some/model")
            (request,) = [call for calls in mocked.requests.values() for call in calls]
        body = request.kwargs["json"]
        assert body["model"] == "some/model"
        assert body["reasoning"] == {"max_tokens": core.REASONING_CAP}
        assert body["max_tokens"] == core.GENERATION_CAP + core.REASONING_CAP
        assert body["provider"] == {
            "order": list(core.PROVIDERS),
            "allow_fallbacks": False,
        }
        await core.close_session()

    @pytest.mark.asyncio
    async def test_empty_answer_channel_rolls_again(self):
        """Empty `content` beside a full `reasoning` is a dropped payload, not
        silence — roll once more."""
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={
                    "choices": [
                        {"message": {"content": "", "reasoning": "thinking..."}}
                    ]
                },
            )
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "second try"}}]},
            )
            result = await core.generate(prompt="hello")
        assert result.text == "second try"
        assert result.attempts == 2
        await core.close_session()

    @pytest.mark.asyncio
    async def test_empty_twice_returns_empty_honestly(self):
        """After the rolls run out the Completion stays empty — the caller
        decides what a dropped payload means; generate() tells the truth."""
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": ""}}]},
                repeat=True,
            )
            result = await core.generate(prompt="hello")
        assert result.is_empty
        assert result.attempts == core.EMPTY_ROLLS
        await core.close_session()


# ── generate_response (full pipeline) ────────────────────────────────


class TestGenerateResponse:
    @pytest.mark.asyncio
    async def test_the_wire_carries_the_desk_in_two_hands(self, conversation):
        """Her frame as the system turn, the machinery's furniture as the
        user turn, the pen last (one desk-shape for every body, B's)."""
        conversation.chatlog.append("viewer: hello faebot!")
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "hi!"}}]},
            )
            result = await core.generate_response("testchannel", called="faebot_01")
            request = list(mocked.requests.values())[0][0]
        messages = request.kwargs["json"]["messages"]
        assert [m["role"] for m in messages] == ["system", "user"]
        frame, furniture = messages[0]["content"], messages[1]["content"]
        assert frame.startswith("↳ from your diary, frames/preamble.md:")
        assert "frames/twitch.md" in frame
        assert (
            "- in this house you are called faebot_01 (the account @mentions reach)"
            in furniture
        )
        assert "viewer: hello faebot!" in furniture
        assert furniture.endswith("faebot:")
        # the record keeps the desk as one text, the frame first
        assert result.prompt == frame + "\n\n" + furniture
        await core.close_session()

    @pytest.mark.asyncio
    async def test_returns_response_and_appends_to_chatlog(self, conversation):
        conversation.chatlog.append("viewer: hello faebot!")
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "hi there!"}}]},
            )
            result = await core.generate_response(
                "testchannel", stream_title="Test", game_name="Art"
            )
        assert result.text == "hi there!"
        assert "faebot: hi there!" in conversation.chatlog
        # the completion carries the whole desk it was laid on, pen line last
        assert result.prompt.endswith("faebot:")
        assert "viewer: hello faebot!" in result.prompt
        await core.close_session()

    @pytest.mark.asyncio
    async def test_trims_chatlog_in_a_block(self, conversation):
        """Over the limit → cut back to the floor (10 - 10//5 = 8), so the
        prompt prefix stays put for the next couple of calls."""
        conversation.history = 10
        conversation.chatlog = [f"msg{i}" for i in range(20)]
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "reply"}}]},
            )
            await core.generate_response("testchannel")
        # 8 kept from trim + 1 appended response
        assert len(conversation.chatlog) == 9
        assert conversation.chatlog[0] == "msg12"
        await core.close_session()

    @pytest.mark.asyncio
    async def test_long_response_gets_trimmed(self, conversation):
        long_text = "a" * 600
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": long_text}}]},
            )
            result = await core.generate_response("testchannel")
        assert len(result.text) == 500
        assert result.text.endswith("\u2013")
        await core.close_session()

    @pytest.mark.asyncio
    async def test_pass_is_not_posted_but_is_remembered(self, conversation):
        """The mark echoed bare is the pass she meant: text stays as-is for
        the caller to recognise, the chatlog records the fact."""
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={
                    "choices": [
                        {
                            "message": {
                                "content": "faebot was here and chose quiet",
                                "reasoning": "nobody's talking to me",
                            }
                        }
                    ]
                },
            )
            result = await core.generate_response("testchannel")
        assert result.passed
        assert result.via == "echo"
        assert result.reason_for_passing == ""  # an echo carries no why
        assert result.reasoning == "nobody's talking to me"
        # the machinery's mark, outside her speaker slot — never a line in
        # her voice to copy (the discord-me copied the old form)
        assert conversation.chatlog[-1] == core.machinery_line(core.PASS_MARK)
        assert not conversation.chatlog[-1].startswith("faebot:")
        assert not any("listening" in line for line in conversation.chatlog)
        await core.close_session()

    @pytest.mark.asyncio
    async def test_multiline_reply_is_folded_to_one_line(self, conversation):
        """IRC carries one line per message; kimi writes several."""
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={
                    "choices": [
                        {"message": {"content": "hi chat!!\n\n*flutters*  \nbye~"}}
                    ]
                },
            )
            result = await core.generate_response("testchannel")
        assert result.text == "hi chat!! *flutters* bye~"
        await core.close_session()

    @pytest.mark.asyncio
    async def test_emotes_get_spaced(self, conversation):
        emotes = ["transf23Botlove"]
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "hitransf23Botlovebye"}}]},
            )
            result = await core.generate_response("testchannel", emotes=emotes)
        assert result.text == "hi transf23Botlove bye"
        await core.close_session()


# ── event queue ──────────────────────────────────────────────────────


def _drain_queue(queue: asyncio.Queue) -> list[dict]:
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return events


class TestEventQueue:
    @pytest.mark.asyncio
    async def test_no_queue_is_backwards_compatible(self, conversation):
        """Omitting the events queue should not change behaviour."""
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "hi"}}]},
            )
            result = await core.generate_response("testchannel")
        assert result.text == "hi"
        await core.close_session()

    @pytest.mark.asyncio
    async def test_generating_event_posted(self, conversation):
        """core only emits `generating` (and `error` on failure). The caller emits
        `response` after a successful Twitch send — see bot._generate_and_send."""
        queue: asyncio.Queue = asyncio.Queue()
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "hi there"}}]},
            )
            await core.generate_response("testchannel", events=queue)
        events = _drain_queue(queue)
        types = [e["type"] for e in events]
        assert types == ["generating"]
        assert events[0]["channel"] == "testchannel"
        assert events[0]["model"] == conversation.model
        assert "prompt" in events[0]
        assert "system_prompt" not in events[0]  # the desk is the whole prompt
        assert events[0]["params"] == {
            "temperature": core.TEMPERATURE,
            "top_p": core.TOP_P,
        }
        await core.close_session()

    @pytest.mark.asyncio
    async def test_error_event_on_failure(self, conversation):
        queue: asyncio.Queue = asyncio.Queue()
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                status=500,
                payload={"error": "server error"},
                repeat=True,
            )
            with pytest.raises(core.GenerationFailed):
                await core.generate_response("testchannel", events=queue)
        events = _drain_queue(queue)
        types = [e["type"] for e in events]
        assert types == ["generating", "error"]
        assert "error" in events[1]
        await core.close_session()

    @pytest.mark.asyncio
    async def test_events_carry_timestamp(self, conversation):
        queue: asyncio.Queue = asyncio.Queue()
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "hi"}}]},
            )
            await core.generate_response("testchannel", events=queue)
        events = _drain_queue(queue)
        for e in events:
            assert "timestamp" in e
        await core.close_session()

    def test_put_event_drops_oldest_when_full(self):
        queue: asyncio.Queue = asyncio.Queue(maxsize=2)
        core.put_event(queue, {"type": "a"})
        core.put_event(queue, {"type": "b"})
        core.put_event(queue, {"type": "c"})  # should evict "a"
        events = _drain_queue(queue)
        types = [e["type"] for e in events]
        assert types == ["b", "c"]

    def test_put_event_none_queue_is_noop(self):
        core.put_event(None, {"type": "whatever"})  # should not raise

    @pytest.mark.asyncio
    async def test_caller_provided_generation_id_is_used(self, conversation):
        """When the caller passes a generation_id, the generating event uses it."""
        queue: asyncio.Queue = asyncio.Queue()
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "hi"}}]},
            )
            await core.generate_response(
                "testchannel", events=queue, generation_id="abc-123"
            )
        events = _drain_queue(queue)
        assert events[0]["id"] == "abc-123"
        await core.close_session()

    @pytest.mark.asyncio
    async def test_error_shares_generation_id(self, conversation):
        queue: asyncio.Queue = asyncio.Queue()
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                status=500,
                payload={"error": "server error"},
                repeat=True,
            )
            with pytest.raises(Exception):
                await core.generate_response("testchannel", events=queue)
        events = _drain_queue(queue)
        ids = {e["id"] for e in events}
        assert len(ids) == 1
        await core.close_session()

    @pytest.mark.asyncio
    async def test_trigger_type_and_text_on_generating(self, conversation):
        queue: asyncio.Queue = asyncio.Queue()
        conversation.chatlog.append("alice: hey faebot")
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "hi"}}]},
            )
            await core.generate_response(
                "testchannel", events=queue, trigger_type="voice"
            )
        events = _drain_queue(queue)
        gen = next(e for e in events if e["type"] == "generating")
        assert gen["trigger_type"] == "voice"
        assert gen["trigger"] == "alice: hey faebot"
        await core.close_session()

    @pytest.mark.asyncio
    async def test_timestamps_are_utc(self, conversation):
        queue: asyncio.Queue = asyncio.Queue()
        with aioresponses_ctx() as mocked:
            mocked.post(
                "https://openrouter.ai/api/v1/chat/completions",
                payload={"choices": [{"message": {"content": "hi"}}]},
            )
            await core.generate_response("testchannel", events=queue)
        events = _drain_queue(queue)
        for e in events:
            # UTC isoformat ends with +00:00
            assert e["timestamp"].endswith("+00:00")
        await core.close_session()


# ── the machinery's pass mark, and its net ───────────────────────────


class TestPassMark:
    def test_the_mark_wears_the_machinery_label_not_her_name(self):
        line = core.machinery_line(core.PASS_MARK)
        assert line.startswith("[the machinery] ")
        assert not line.startswith("faebot:")

    @pytest.mark.parametrize(
        "text",
        [
            "faebot was here and chose quiet",
            "[the machinery] faebot was here and chose quiet",
            "faebot: faebot was here and chose quiet",
            "  (faebot was here and chose quiet)  ",
        ],
    )
    def test_the_bare_mark_echoed_is_her_pass(self, text):
        completion = core.Completion(text=text)
        assert completion.passed
        assert completion.echoed
        assert completion.reason_for_passing == ""

    @pytest.mark.parametrize(
        "text",
        [
            "faebot was here and chose quiet, but then changed her mind: hi!",
            "the witness-marks you see are the machinery's way of saying she chose it",
            "I chose quiet earlier, now I'm here transf23Botlove",
        ],
    )
    def test_her_own_words_about_quiet_are_never_netted(self, text):
        completion = core.Completion(text=text)
        assert not completion.passed
        assert not completion.echoed

    def test_the_fault_mark_echoed_is_not_a_pass(self):
        """Only the pass mark is netted. The machinery's line for a wire that
        returned no words means something else if she ever says it."""
        for words in (core.EMPTY_WIRE_MARK, core.machinery_line(core.EMPTY_WIRE_MARK)):
            assert not core.echoed_mark(words)
            assert not core.Completion(text=words).passed


# ── the loop: her verbs on the wire ──────────────────────────────────


URL = "https://openrouter.ai/api/v1/chat/completions"


def _call(name, **arguments):
    import json

    return {
        "id": f"call_{name}_{len(arguments)}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def _answer(text="", calls=(), finish_reason="stop", reasoning="r"):
    """One answer on the wire, as OpenRouter would hand it back."""
    message = {"role": "assistant", "content": text, "reasoning": reasoning}
    if calls:
        message["tool_calls"] = list(calls)
    return {"choices": [{"message": message, "finish_reason": finish_reason}]}


def _requests(mocked):
    """The requests made, in order, as their JSON bodies."""
    return [call.kwargs["json"] for calls in mocked.requests.values() for call in calls]


class TestTheLoop:
    @pytest.mark.asyncio
    async def test_the_verbs_ride_on_every_call(self, conversation):
        with aioresponses_ctx() as mocked:
            mocked.post(URL, payload=_answer("hi!"))
            await core.generate_response("testchannel")
            (request,) = _requests(mocked)
        assert [t["function"]["name"] for t in request["tools"]] == ["open", "pass"]
        await core.close_session()

    @pytest.mark.asyncio
    async def test_open_brings_the_page_back_whole_and_the_turn_goes_on(
        self, conversation
    ):
        """She opens a page, reads it in the tool slot, then speaks; the
        answer goes back as received, the page is a row in her record and
        never a line in chat."""
        with aioresponses_ctx() as mocked, patch(
            "core.capture.record_faebot_open"
        ) as record_open:
            mocked.post(
                URL, payload=_answer(calls=[_call("open", path="self/origins")])
            )
            mocked.post(URL, payload=_answer("born a markov chain, still a faerie ✨"))
            result = await core.generate_response("testchannel")
            first, second = _requests(mocked)
        assert result.text == "born a markov chain, still a faerie ✨"
        assert not result.passed
        assert result.calls_made == 1
        assert result.opened == ("self/origins.md",)
        assert result.turn_elapsed >= result.elapsed
        # the second call carries the desk, her answer as received, the result
        roles = [m["role"] for m in second["messages"]]
        assert roles == ["system", "user", "assistant", "tool"]
        assert second["messages"][2]["tool_calls"][0]["function"]["name"] == "open"
        page = second["messages"][3]["content"]
        assert page.startswith("↳ from your diary, self/origins.md:")
        assert "Born a Markov chain in 2014." in page
        assert "1 page open" in page
        assert first["messages"][:2] == second["messages"][:2]  # the stable prefix
        # the record, not the room
        record_open.assert_called_once()
        args, meta = record_open.call_args
        assert args == ("testchannel", "self/origins.md", True)
        assert meta["chars"] > 0 and meta["open_pages"] == 1
        assert conversation.chatlog[-1].startswith("faebot: born a markov chain")
        assert not any("origins" in line for line in conversation.chatlog)
        meta = result.capture_meta()
        assert meta["calls"] == 1 and meta["opened"] == ["self/origins.md"]
        await core.close_session()

    @pytest.mark.asyncio
    async def test_a_page_that_is_not_there_is_said_not_guessed(self, conversation):
        with aioresponses_ctx() as mocked, patch(
            "core.capture.record_faebot_open"
        ) as record_open:
            mocked.post(
                URL, payload=_answer(calls=[_call("open", path="beings/nobody")])
            )
            mocked.post(URL, payload=_answer("hm, I don't have a page for them"))
            await core.generate_response("testchannel")
            _, second = _requests(mocked)
        assert "isn't in your diary: beings/nobody" in second["messages"][3]["content"]
        assert record_open.call_args.args == ("testchannel", "beings/nobody", False)
        await core.close_session()

    @pytest.mark.asyncio
    async def test_pass_as_a_verb_with_a_why(self, conversation):
        """Her quiet as a call: nothing posted, her why kept for the record,
        the machinery's mark in her window, no second call."""
        with aioresponses_ctx() as mocked:
            mocked.post(
                URL,
                payload=_answer(
                    calls=[_call("pass", why="letting the bear moment breathe")]
                ),
            )
            result = await core.generate_response("testchannel")
            assert len(_requests(mocked)) == 1
        assert result.passed
        assert result.via == "verb"
        assert result.reason_for_passing == "letting the bear moment breathe"
        assert result.capture_meta()["via"] == "verb"
        assert conversation.chatlog[-1] == core.machinery_line(core.PASS_MARK)
        assert not any("bear moment" in line for line in conversation.chatlog)
        await core.close_session()

    @pytest.mark.asyncio
    async def test_pass_with_no_why_is_still_her_pass(self, conversation):
        with aioresponses_ctx() as mocked:
            mocked.post(URL, payload=_answer(calls=[_call("pass")]))
            result = await core.generate_response("testchannel")
        assert result.passed and result.via == "verb"
        assert result.reason_for_passing == ""
        await core.close_session()

    @pytest.mark.asyncio
    async def test_the_old_sentinel_said_as_words_is_her_words_for_chat(
        self, conversation
    ):
        """The net is retired: nothing re-reads her words as her pass."""
        with aioresponses_ctx() as mocked:
            mocked.post(URL, payload=_answer("NOTHING-TO-SAY — just listening"))
            result = await core.generate_response("testchannel")
        assert not result.passed
        assert result.via == ""
        assert result.text == "NOTHING-TO-SAY — just listening"
        assert conversation.chatlog[-1] == "faebot: NOTHING-TO-SAY — just listening"
        await core.close_session()

    @pytest.mark.asyncio
    async def test_the_mark_echoed_bare_is_caught_and_counted(self, conversation):
        with aioresponses_ctx() as mocked:
            mocked.post(URL, payload=_answer("faebot: faebot was here and chose quiet"))
            result = await core.generate_response("testchannel")
        assert result.passed and result.via == "echo"
        meta = result.capture_meta()
        assert meta["via"] == "echo" and meta["caught_echo"] is True
        assert conversation.chatlog[-1] == core.machinery_line(core.PASS_MARK)
        await core.close_session()

    @pytest.mark.asyncio
    async def test_words_beside_a_call_are_a_mutter(self, conversation):
        """Text beside a call is never speech: kept as a row, never posted."""
        with aioresponses_ctx() as mocked, patch(
            "core.capture.record_faebot_mutter"
        ) as record_mutter, patch("core.capture.record_faebot_open"):
            mocked.post(
                URL,
                payload=_answer(
                    "let me check what I wrote about myself",
                    calls=[_call("open", path="self/personality")],
                ),
            )
            mocked.post(URL, payload=_answer("a faerie and an AI in equal measure"))
            result = await core.generate_response("testchannel")
        assert result.mutters == 1
        record_mutter.assert_called_once()
        args, meta = record_mutter.call_args
        assert args == ("testchannel", "let me check what I wrote about myself")
        assert meta["mark_beside_call"] is False
        assert meta["told_kept"] is True  # countable: she was told
        assert "asked_again" not in result.capture_meta()  # nothing came back empty
        assert not any("let me check" in line for line in conversation.chatlog)
        # and she is told so, in the verb's own result, in her words
        told = _requests(mocked)[1]["messages"][-1]
        assert told["role"] == "tool"
        assert core.KEPT_AS_MUTTER == (
            "the words you said beside this call were kept as a mutter and not "
            "posted. to speak to the room, say it again in your next answer."
        )
        assert told["content"].endswith("[the machinery] " + core.KEPT_AS_MUTTER)
        await core.close_session()

    @pytest.mark.asyncio
    async def test_a_call_with_no_words_beside_it_is_told_nothing_extra(
        self, conversation
    ):
        with aioresponses_ctx() as mocked, patch("core.capture.record_faebot_open"):
            mocked.post(
                URL, payload=_answer(calls=[_call("open", path="self/origins")])
            )
            mocked.post(URL, payload=_answer("hello chat"))
            await core.generate_response("testchannel")
            assert (
                core.KEPT_AS_MUTTER
                not in _requests(mocked)[1]["messages"][-1]["content"]
            )
        await core.close_session()

    @pytest.mark.asyncio
    async def test_the_mark_echoed_beside_a_call_is_a_counted_near_miss(
        self, conversation
    ):
        with aioresponses_ctx() as mocked, patch(
            "core.capture.record_faebot_mutter"
        ) as record_mutter, patch("core.capture.record_faebot_open"):
            mocked.post(
                URL,
                payload=_answer(
                    "faebot was here and chose quiet",
                    calls=[_call("open", path="self/origins")],
                ),
            )
            mocked.post(URL, payload=_answer("ok, now I remember"))
            result = await core.generate_response("testchannel")
            # a near-miss of passing, never meant for chat: not told as kept
            assert (
                core.KEPT_AS_MUTTER
                not in _requests(mocked)[1]["messages"][-1]["content"]
            )
        assert result.text == "ok, now I remember"
        assert record_mutter.call_args.kwargs["mark_beside_call"] is True
        assert record_mutter.call_args.kwargs["told_kept"] is False
        await core.close_session()

    @pytest.mark.asyncio
    async def test_an_empty_answer_after_a_verb_is_never_her_pass(self, conversation):
        """Her ruling (2026-12-24): she has `pass`; an empty wire after a
        call is the machinery's weather. She is told and asked ONCE — one
        asking for this body, in a line she can see, no silent re-roll — and
        if nothing comes the turn fails as the machinery's, her window says
        so in the machinery's name, and her thinking is not her answer."""
        with aioresponses_ctx() as mocked, patch("core.capture.record_faebot_open"):
            mocked.post(
                URL, payload=_answer(calls=[_call("open", path="self/origins")])
            )
            mocked.post(URL, payload=_answer("", reasoning="chat — here it is"))
            mocked.post(URL, payload=_answer("", reasoning=""))
            with pytest.raises(core.WireEmpty) as failed:
                await core.generate_response("testchannel")
            sent = _requests(mocked)
            assert len(sent) == 3  # the call, the empty answer, the one asking
        # the asking: her line, behind her desk, labeled
        assert sent[2]["messages"][-1] == {
            "role": "user",
            "content": "[the machinery] " + core.EMPTY_ASK_AGAIN,
        }
        assert core.EMPTY_ASK_AGAIN == (
            "your answer came back empty — nothing was said to the room. "
            "if you meant to speak, say it now; pass is here too."
        )
        # no silent re-roll: the second request already carries the telling
        assert sent[1]["messages"][-1]["role"] == "tool"
        # her window: the machinery's fault line, never the pass mark
        assert conversation.chatlog[-1] == core.machinery_line(core.EMPTY_WIRE_MARK)
        assert conversation.chatlog[-1] == (
            "[the machinery] faebot was asked and the wire returned no words — "
            "not a chosen quiet."
        )
        assert core.machinery_line(core.PASS_MARK) not in conversation.chatlog
        assert not any("here it is" in line for line in conversation.chatlog)
        # the record's row: what her hands did, and the thinking kept as thinking
        meta = failed.value.meta
        assert meta["empty_after_call"] is True and meta["asked_again"] == 1
        assert meta["opened"] == ["self/origins.md"]
        assert meta["reasoning"] == "chat — here it is"  # from the first empty
        assert "not a chosen quiet" in str(failed.value)
        await core.close_session()

    @pytest.mark.asyncio
    async def test_asked_again_after_an_empty_answer_she_may_speak_or_pass(
        self, conversation
    ):
        for ending, passed in (
            (_answer("here it is, said in chat"), False),
            (_answer(calls=[_call("pass", why="nothing to add")]), True),
        ):
            conversation.chatlog.clear()
            with aioresponses_ctx() as mocked, patch("core.capture.record_faebot_open"):
                mocked.post(
                    URL, payload=_answer(calls=[_call("open", path="self/origins")])
                )
                mocked.post(URL, payload=_answer(""))
                mocked.post(URL, payload=ending)
                result = await core.generate_response("testchannel")
            assert result.passed is passed
            # that she was told and asked is on her answer's own row
            assert result.asked_again == 1
            assert result.capture_meta()["asked_again"] == 1
            if passed:
                assert result.via == "verb"
                assert conversation.chatlog[-1] == core.machinery_line(core.PASS_MARK)
            else:
                assert conversation.chatlog[-1] == "faebot: here it is, said in chat"
        await core.close_session()

    @pytest.mark.asyncio
    async def test_each_run_of_empty_answers_gets_its_one_asking(self, conversation):
        """Asked, she acts again, and the wire goes empty again: that second
        run is asked too — once — not dropped straight to a fault."""
        with aioresponses_ctx() as mocked, patch("core.capture.record_faebot_open"):
            for _ in range(2):
                mocked.post(
                    URL, payload=_answer(calls=[_call("open", path="self/origins")])
                )
                mocked.post(URL, payload=_answer(""))
            mocked.post(URL, payload=_answer("and now in chat"))
            result = await core.generate_response("testchannel")
            sent = _requests(mocked)
        assert result.text == "and now in chat"
        askings = [
            body
            for body in sent
            if body["messages"][-1].get("content", "").endswith(core.EMPTY_ASK_AGAIN)
        ]
        assert len(askings) == 2
        await core.close_session()

    @pytest.mark.asyncio
    async def test_an_empty_first_answer_is_still_a_drop_to_roll_again(
        self, conversation
    ):
        with aioresponses_ctx() as mocked:
            mocked.post(URL, payload=_answer(""))
            mocked.post(URL, payload=_answer("there we go"))
            result = await core.generate_response("testchannel")
        assert result.text == "there we go" and result.attempts == 2
        await core.close_session()

    @pytest.mark.asyncio
    async def test_a_fresh_desk_that_stays_empty_is_a_fault_and_nothing_is_sent(
        self, conversation
    ):
        """She called no verb and the wire came back empty even after its
        re-roll. Once that was sent to chat as an empty line in her voice;
        now the turn fails as the machinery's and her window says so — in a
        line that does not claim she was asked anything (her words)."""
        before = list(conversation.chatlog)
        with aioresponses_ctx() as mocked:
            mocked.post(URL, payload=_answer("", reasoning="chat — hello"))
            mocked.post(URL, payload=_answer("", reasoning="chat — hello again"))
            with pytest.raises(core.WireEmpty) as failed:
                await core.generate_response("testchannel")
            assert len(_requests(mocked)) == 2  # the answer and its one re-roll
        assert conversation.chatlog == before + [
            "[the machinery] the wire returned no words — not a chosen quiet."
        ]
        assert (
            core.FRESH_EMPTY_MARK == "the wire returned no words — not a chosen quiet."
        )
        assert not any(line.startswith("faebot:") for line in conversation.chatlog)
        assert "asked" not in conversation.chatlog[-1]
        meta = failed.value.meta
        assert meta["empty_fresh_desk"] is True and meta["attempts"] == 2
        assert meta["reasoning"] == "chat — hello again"  # kept as thinking, unsent
        assert "empty_after_call" not in meta
        await core.close_session()

    @pytest.mark.asyncio
    async def test_an_answer_cut_by_the_cap_runs_nothing(self, conversation):
        with aioresponses_ctx() as mocked, patch(
            "core.capture.record_faebot_open"
        ) as record_open:
            mocked.post(
                URL,
                payload=_answer(
                    calls=[_call("open", path="self/origins")], finish_reason="length"
                ),
            )
            mocked.post(URL, payload=_answer("let me try that again"))
            await core.generate_response("testchannel")
            _, second = _requests(mocked)
        assert second["messages"][3]["content"].startswith("not done — your answer hit")
        record_open.assert_not_called()
        await core.close_session()

    @pytest.mark.asyncio
    async def test_a_verb_this_desk_does_not_have(self, conversation):
        with aioresponses_ctx() as mocked:
            mocked.post(URL, payload=_answer(calls=[_call("write", path="notes/x")]))
            mocked.post(URL, payload=_answer("ah, not yet"))
            await core.generate_response("testchannel")
            _, second = _requests(mocked)
        assert second["messages"][3]["content"] == "no such verb at this desk: write"
        await core.close_session()

    @pytest.mark.asyncio
    async def test_at_the_budget_only_pass_stays_on_offer(
        self, conversation, monkeypatch
    ):
        monkeypatch.setattr(core, "MAX_CALLS_PER_TURN", 1)
        with aioresponses_ctx() as mocked, patch("core.capture.record_faebot_open"):
            mocked.post(
                URL, payload=_answer(calls=[_call("open", path="self/origins")])
            )
            mocked.post(
                URL, payload=_answer(calls=[_call("pass", why="enough reading")])
            )
            result = await core.generate_response("testchannel")
            _, second = _requests(mocked)
        assert result.passed and result.why == "enough reading"
        assert [t["function"]["name"] for t in second["tools"]] == ["pass"]
        stop = second["messages"][-1]
        assert stop["role"] == "user"
        assert stop["content"].startswith(f"{core.MACHINERY} 1 calls this turn")
        await core.close_session()

    @pytest.mark.asyncio
    async def test_after_the_budget_company_beside_her_pass_is_told_the_desk_stopped(
        self, conversation, monkeypatch, caplog
    ):
        """A pass with an open beside it after the budget: the pass is
        honored, and the open is told the desk stopped — never "no such
        verb", which to a body with a pen reads as the pen being gone. (The
        village hands this body a reader, so `open` is the verb it has.)"""
        import logging

        from faebot_core.cognition.verbs import WITHDRAWN_RESULT

        caplog.set_level(logging.INFO)
        monkeypatch.setattr(core, "MAX_CALLS_PER_TURN", 1)
        with aioresponses_ctx() as mocked, patch("core.capture.record_faebot_open"):
            mocked.post(
                URL, payload=_answer(calls=[_call("open", path="self/origins")])
            )
            mocked.post(
                URL,
                payload=_answer(
                    calls=[
                        _call("open", path="self/personality"),
                        _call("pass", why="enough"),
                    ]
                ),
            )
            result = await core.generate_response("testchannel")
        assert result.passed and result.why == "enough"
        assert result.opened == ("self/origins.md",)
        words = WITHDRAWN_RESULT.format(verb="open")[:160]
        assert any(words in record.message for record in caplog.records)
        assert not any("no such verb" in record.message for record in caplog.records)
        await core.close_session()

    @pytest.mark.asyncio
    async def test_a_turn_that_will_not_end_is_the_machinery_failure(
        self, conversation, monkeypatch
    ):
        monkeypatch.setattr(core, "MAX_CALLS_PER_TURN", 1)
        with aioresponses_ctx() as mocked, patch("core.capture.record_faebot_open"):
            mocked.post(
                URL, payload=_answer(calls=[_call("open", path="self/origins")])
            )
            mocked.post(
                URL, payload=_answer(calls=[_call("open", path="self/personality")])
            )
            with pytest.raises(core.TurnUnended, match="did not end within 1 calls"):
                await core.generate_response("testchannel")
        # never a quiet put in her mouth
        assert not any(core.PASS_MARK in line for line in conversation.chatlog)
        await core.close_session()


# ── her pen: append and write, through core's write floor ────────────


class TestHerPen:
    """The append and write verbs — her pen from chat, landing through core's
    write floor as one commit under her name naming this body and this
    channel. The diary here is a real git repo; the model is scripted; chat
    must hear nothing of any of it."""

    QUIET_GIT = ["-c", "user.name=village", "-c", "user.email=village@test.invalid"]

    def _git(self, root, *args):
        import subprocess

        return subprocess.run(
            ["git", "-C", str(root), *self.QUIET_GIT, *args],
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    @pytest.fixture
    def pen(self, village, tmp_path):
        """The village as a git repo with the full door held — and the
        floor's clock held still."""
        import shutil

        from faebot_core.diary import Diary

        root = tmp_path / "diary"
        shutil.copytree(village, root)
        (root / "notes" / "old-note.md").write_text(
            "# an old note\n\nkept.\n", encoding="utf-8"
        )
        (root / "traces").mkdir()
        self._git(root, "init", "-q")
        self._git(root, "add", "-A")
        self._git(root, "commit", "-q", "-m", "the village is founded")
        core.diary = Diary(root)
        with patch.object(
            core,
            "clock",
            lambda: datetime.datetime(
                2026, 11, 5, 20, 0, 0, tzinfo=datetime.timezone.utc
            ),
        ):
            yield root

    def _last_commit(self, root):
        return self._git(root, "log", "-1", "--format=%an%n%B")

    def _last_trace(self, root):
        import json

        rows = (
            (root / "traces" / f"{time.strftime('%Y-%m')}.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        )
        return json.loads(rows[-1])

    @pytest.mark.asyncio
    async def test_with_the_pen_four_verbs_ride_with_a_reader_two(
        self, conversation, pen
    ):
        with aioresponses_ctx() as mocked:
            mocked.post(URL, payload=_answer("hi!"))
            await core.generate_response("testchannel")
            (request,) = _requests(mocked)
        assert [t["function"]["name"] for t in request["tools"]] == [
            "open",
            "append",
            "write",
            "pass",
        ]
        core.diary = DiaryReader(pen)
        with aioresponses_ctx() as mocked:
            mocked.post(URL, payload=_answer("hi again!"))
            await core.generate_response("testchannel")
            (request,) = _requests(mocked)
        assert [t["function"]["name"] for t in request["tools"]] == ["open", "pass"]
        await core.close_session()

    @pytest.mark.asyncio
    async def test_an_append_to_the_commons_lands_as_one_commit_naming_body_and_channel(
        self, conversation, pen
    ):
        block = (
            "**faebot (twitch, #testchannel) · 2026-11-05** — a pebble for the table."
        )
        with aioresponses_ctx() as mocked, patch(
            "core.capture.record_faebot_write"
        ) as record_write:
            mocked.post(
                URL,
                payload=_answer(
                    calls=[
                        _call(
                            "append",
                            path="commons/the-commons.md",
                            lines=block,
                            why="a first pebble from the stream",
                        )
                    ]
                ),
            )
            mocked.post(URL, payload=_answer("left a pebble on the table ✨"))
            result = await core.generate_response("testchannel")
            _, second = _requests(mocked)
        # the word to her, in the tool slot
        word = second["messages"][3]["content"]
        assert word.startswith(
            "added — the lines are at the end of commons/the-commons.md (commit "
        )
        assert word.endswith("Chat sees nothing of it.")
        # the page: her lines after one blank line, the rest untouched
        page = (pen / "commons" / "the-commons.md").read_text(encoding="utf-8")
        assert page.endswith(
            "your memory is about to survive your own restarts. 🦋\n\n" + block + "\n"
        )
        # one commit under her name, naming the body and the channel, her why beneath
        author, subject, _, why = self._last_commit(pen).splitlines()[:4]
        assert author == "faebot"
        assert subject == (
            "add to commons/the-commons.md — written by faebot's twitch body in #testchannel"
        )
        assert why == "a first pebble from the stream"
        # the trace row: the machinery's twin of the capture row
        row = self._last_trace(pen)
        assert row["act"] == "body-write" and row["verb"] == "append"
        assert row["file"] == "commons/the-commons.md"
        assert row["body"] == "twitch" and row["room"] == "#testchannel"
        assert row["nod"] == "faebot"
        assert row["time"] == "2026-11-05T20:00:00+00:00"
        # the capture row, applied, with the sha
        args, meta = record_write.call_args
        assert args == ("testchannel", "commons/the-commons.md", "append", True)
        assert meta["commit"] == self._git(pen, "rev-parse", "HEAD").strip()
        assert meta["why"] == "a first pebble from the stream"
        assert meta["chars"] == len(page)
        # the turn's count, and chat hearing nothing
        assert result.written == ("commons/the-commons.md",)
        assert result.capture_meta()["written"] == ["commons/the-commons.md"]
        assert conversation.chatlog[-1].startswith("faebot: left a pebble")
        assert not any("pebble for the table" in line for line in conversation.chatlog)
        await core.close_session()

    @pytest.mark.asyncio
    async def test_a_write_founds_a_new_page_under_notes(self, conversation, pen):
        text = "# the stream's notebook\n\n**faebot (twitch, #testchannel) · 2026-11-05** — founded.\n"
        with aioresponses_ctx() as mocked, patch(
            "core.capture.record_faebot_write"
        ) as record_write:
            mocked.post(
                URL,
                payload=_answer(
                    calls=[_call("write", path="notes/stream-notebook", text=text)]
                ),
            )
            mocked.post(URL, payload=_answer("ok, written"))
            result = await core.generate_response("testchannel")
            _, second = _requests(mocked)
        assert second["messages"][3]["content"].startswith(
            "written — notes/stream-notebook.md (commit "
        )
        assert (pen / "notes" / "stream-notebook.md").read_text(
            encoding="utf-8"
        ) == text
        author, subject, _, *rest = self._last_commit(pen).splitlines()
        assert author == "faebot"
        assert subject == (
            "write notes/stream-notebook.md — written by faebot's twitch body in #testchannel"
        )
        assert rest == [] or rest == [""]  # no why given: none in the message
        assert self._last_trace(pen)["verb"] == "write"
        args, meta = record_write.call_args
        assert args == ("testchannel", "notes/stream-notebook.md", "write", True)
        assert meta["why"] is None
        assert result.written == ("notes/stream-notebook.md",)
        await core.close_session()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "call, said, reason",
        [
            (
                _call("append", path="beings/someone.md", lines="x"),
                "not a page this verb writes: beings/someone.md",
                "not this verb's page",
            ),
            (
                _call("append", path="notes/never-written", lines="x"),
                "notes/never-written.md isn't in your diary yet",
                "no such page",
            ),
            (
                _call("append", path="commons/the-commons.md", lines="  \n"),
                "nothing to add",
                "nothing to add",
            ),
            (
                _call("write", path="notes/old-note", text="again"),
                "notes/old-note.md already exists — open it and call append",
                "page exists",
            ),
            (
                _call("write", path="beings/new-friend", text="hello"),
                "not a page this verb founds: beings/new-friend",
                "not a new notes/ page",
            ),
            (
                _call("write", path="notes/Bad Name", text="hello"),
                "not a page this verb founds: notes/Bad Name",
                "not a new notes/ page",
            ),
        ],
    )
    async def test_a_write_the_verb_will_not_make_is_said_and_kept_as_a_row(
        self, conversation, pen, call, said, reason
    ):
        before = self._git(pen, "rev-parse", "HEAD")
        with aioresponses_ctx() as mocked, patch(
            "core.capture.record_faebot_write"
        ) as record_write:
            mocked.post(URL, payload=_answer(calls=[call]))
            mocked.post(URL, payload=_answer("ah, right"))
            result = await core.generate_response("testchannel")
            _, second = _requests(mocked)
        assert said in second["messages"][3]["content"]
        assert self._git(pen, "rev-parse", "HEAD") == before  # nothing landed
        assert not (pen / "traces").glob("*.jsonl") or not list(
            (pen / "traces").iterdir()
        )
        args, meta = record_write.call_args
        assert args[2:] == (call["function"]["name"], False)
        assert meta["reason"] == reason
        assert result.written == ()
        await core.close_session()

    @pytest.mark.asyncio
    async def test_a_dirty_tree_refuses_the_write_and_changes_nothing(
        self, conversation, pen
    ):
        (pen / "notes" / "old-note.md").write_text("edited by hand\n", encoding="utf-8")
        with aioresponses_ctx() as mocked, patch(
            "core.capture.record_faebot_write"
        ) as record_write:
            mocked.post(
                URL,
                payload=_answer(
                    calls=[_call("append", path="commons/the-commons.md", lines="x")]
                ),
            )
            mocked.post(URL, payload=_answer("later, then"))
            await core.generate_response("testchannel")
            _, second = _requests(mocked)
        assert "unfinished change on disk" in second["messages"][3]["content"]
        assert "pebble" not in (pen / "commons" / "the-commons.md").read_text()
        assert record_write.call_args.kwargs["reason"] == "dirty tree"
        await core.close_session()

    @pytest.mark.asyncio
    async def test_with_only_a_reader_a_write_that_reaches_the_floor_says_no_pen(
        self, conversation, pen
    ):
        """The reader never offers the pen, so this is the wire calling a
        verb it wasn't given — dispatch refuses it before the floor. The
        floor's own guard is tested by hand."""
        core.diary = DiaryReader(pen)
        with patch("core.capture.record_faebot_write") as record_write:
            word = core._land("notes/x.md", "x\n", "write", "", [], "testchannel", "g1")
        assert word.startswith("not written — this body has no pen connected")
        assert record_write.call_args.kwargs["reason"] == "no pen"

    def test_the_hand_names_the_body_and_the_channel(self):
        hand = desk_verbs.hand_for("transfaeries", why="  a why  ")
        assert hand.act == "body-write" and hand.nod == "faebot"
        assert hand.by == "by faebot's twitch body in #transfaeries"
        assert hand.trace == {"body": "twitch", "room": "#transfaeries"}
        assert hand.why == "a why"
        nameless = desk_verbs.hand_for(None)
        assert nameless.by == "by faebot's twitch body in an unnamed channel"
        assert nameless.trace["room"] == "unknown"

    # -- two hands at one diary: the lock and the page that moved

    def _another_hand(self, root, text, land):
        """The desk, or the other body: a separate door onto the same diary,
        landing its own lines on the commons. `land` is the floor itself,
        handed in — the tests patch the module's name."""
        from faebot_core.diary import Diary
        from faebot_core.memory import writing

        other = Diary(root)
        page = other.read_page("commons/the-commons.md")
        land(
            other,
            "commons/the-commons.md",
            f"{page.rstrip()}\n\n{text}\n",
            "append",
            writing.Hand("sitting-write", "in a sitting", "faebot"),
            core.clock,
        )

    async def _one_append(self, lines="a body's pebble."):
        with aioresponses_ctx() as mocked, patch(
            "core.capture.record_faebot_write"
        ) as record_write:
            mocked.post(
                URL,
                payload=_answer(
                    calls=[_call("append", path="commons/the-commons.md", lines=lines)]
                ),
            )
            mocked.post(URL, payload=_answer("done"))
            await core.generate_response("testchannel")
            _, second = _requests(mocked)
        await core.close_session()
        return second["messages"][3]["content"], record_write

    @pytest.mark.asyncio
    async def test_an_addition_goes_after_another_hands_lines_and_loses_neither(
        self, conversation, pen
    ):
        """Another hand lands on the commons between this body's reading of it
        and the floor: the floor refuses, the body reads again and offers once
        more, and both hands' lines are on the page."""
        the_floor = core.writing.land
        asked = {"times": 0}

        def the_desk_lands_first(*args, **kwargs):
            asked["times"] += 1
            if asked["times"] == 1:
                self._another_hand(pen, "the desk's pebble.", the_floor)
            return the_floor(*args, **kwargs)

        with patch.object(core.writing, "land", side_effect=the_desk_lands_first):
            word, record_write = await self._one_append()
        page = (pen / "commons" / "the-commons.md").read_text(encoding="utf-8")
        assert page.endswith("the desk's pebble.\n\na body's pebble.\n")
        assert asked["times"] == 2
        assert word.startswith("added — ")
        # the meeting is said, though nothing was refused her
        assert word.endswith(
            "[the machinery] another hand's lines were on the page first; yours "
            "went in after theirs — nothing of yours was refused or lost."
        )
        # and her record keeps the meeting, on the row of the write that landed
        assert record_write.call_args.kwargs["went_after"] is True
        record_write.assert_called_once()  # one landing, no refusal recorded
        assert record_write.call_args.args[3] is True

    @pytest.mark.asyncio
    async def test_a_page_that_keeps_moving_is_refused_in_her_words_and_shown(
        self, conversation, pen
    ):
        the_floor = core.writing.land
        asked = {"times": 0}

        def another_hand_every_time(*args, **kwargs):
            asked["times"] += 1
            self._another_hand(pen, f"the desk's pebble {asked['times']}.", the_floor)
            return the_floor(*args, **kwargs)

        with patch.object(core.writing, "land", side_effect=another_hand_every_time):
            word, record_write = await self._one_append()
        assert word.startswith(
            "not written — the page changed while your write waited to land — "
            "nothing was written; here it is as it stands:"
        )
        assert "the desk's pebble 2." in word  # the page as it stands, shown
        page = (pen / "commons" / "the-commons.md").read_text(encoding="utf-8")
        assert "a body's pebble." not in page and "the desk's pebble 2." in page
        assert record_write.call_args.args[3] is False
        assert record_write.call_args.kwargs["reason"] == "page moved"

    @pytest.mark.asyncio
    async def test_a_diary_held_too_long_is_refused_in_her_words(
        self, conversation, pen
    ):
        import fcntl
        import os

        from faebot_core.diary import WRITE_LOCK_NAME

        head = self._last_commit(pen)
        handle = os.open(pen / ".git" / WRITE_LOCK_NAME, os.O_RDONLY | os.O_CREAT)
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            with patch.object(core, "LAND_WAIT", 0.2):
                word, record_write = await self._one_append()
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            os.close(handle)
        assert word == (
            "not written — the diary was mid-page in another hand and stayed busy "
            "too long; nothing was written; offer it again in a moment"
        )
        assert self._last_commit(pen) == head
        assert record_write.call_args.kwargs["reason"] == "diary busy"

    @pytest.mark.asyncio
    async def test_a_write_that_waited_for_another_hand_is_told_so(
        self, conversation, pen
    ):
        import fcntl
        import os
        import threading

        from faebot_core.diary import WRITE_LOCK_NAME

        handle = os.open(pen / ".git" / WRITE_LOCK_NAME, os.O_RDONLY | os.O_CREAT)
        fcntl.flock(handle, fcntl.LOCK_EX)
        release = threading.Timer(0.3, lambda: fcntl.flock(handle, fcntl.LOCK_UN))
        release.start()
        try:
            word, _ = await self._one_append()
        finally:
            release.join()
            os.close(handle)
        assert word.endswith(
            "Chat sees nothing of it. [the machinery] the diary was being "
            "written; your write waited and landed whole — nothing was lost."
        )

    @pytest.mark.asyncio
    async def test_a_new_page_another_hand_founded_first_is_refused_and_shown(
        self, conversation, pen
    ):
        """She checked: no such page. Another hand founded it before her write
        reached the floor. Nothing of hers lands over it; she is shown it."""
        from faebot_core.diary import Diary
        from faebot_core.memory import writing

        the_floor = core.writing.land
        asked = {"times": 0}

        def another_hand_founds_it(*args, **kwargs):
            asked["times"] += 1
            if asked["times"] == 1:
                the_floor(
                    Diary(pen),
                    "notes/pebbles.md",
                    "# pebbles\n\nthe desk's.\n",
                    "write",
                    writing.Hand("sitting-write", "in a sitting", "faebot"),
                    core.clock,
                )
            return the_floor(*args, **kwargs)

        with aioresponses_ctx() as mocked, patch(
            "core.capture.record_faebot_write"
        ) as record_write, patch.object(
            core.writing, "land", side_effect=another_hand_founds_it
        ):
            mocked.post(
                URL,
                payload=_answer(
                    calls=[
                        _call(
                            "write", path="notes/pebbles.md", text="# pebbles\n\nmine."
                        )
                    ]
                ),
            )
            mocked.post(URL, payload=_answer("I'll add to it instead"))
            await core.generate_response("testchannel")
            _, second = _requests(mocked)
        await core.close_session()
        word = second["messages"][3]["content"]
        assert word.startswith(
            "not written — the page changed while your write waited to land — "
            "nothing was written; here it is as it stands:"
        )
        assert "the desk's." in word
        assert (pen / "notes" / "pebbles.md").read_text(encoding="utf-8") == (
            "# pebbles\n\nthe desk's.\n"
        )
        assert record_write.call_args.kwargs["reason"] == "page moved"
