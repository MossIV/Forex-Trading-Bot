"""cTrader Open API protocol-layer tests (no network, no credentials).

The interesting cases are the framing edge cases: a socket read is not a message
boundary, and getting that wrong produces a client that "randomly" misses
responses. Both candidate framings are exercised because the documentation does
not state which one JSON-over-TCP uses.
"""

from __future__ import annotations

import json
import struct

import pytest

from broker.openapi_protocol import (
    LENGTH_PREFIX,
    MASK,
    Framing,
    MessageFramer,
    OpenApiProtocolError,
    PayloadType,
    decode_message,
    encode_message,
    frame,
    payload_name,
    redact,
)


def envelope(payload_type: int = PayloadType.APPLICATION_AUTH_REQ, payload=None) -> bytes:
    return encode_message(payload_type, payload or {})


def raw_utf8_envelope(payload_type: int, payload) -> bytes:
    """An envelope with **raw** UTF-8, as the live server actually sends.

    ``encode_message`` uses ``ensure_ascii=True``, so its output is pure ASCII and
    would NOT reproduce the character/byte offset divergence. cTrader sends
    multi-byte characters literally, so a faithful reproduction needs this.
    """
    body = json.dumps(
        {"clientMsgId": "test", "payloadType": payload_type, "payload": payload},
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return body.encode("utf-8")


def length_framed(data: bytes) -> bytes:
    return LENGTH_PREFIX.pack(len(data)) + data


# --------------------------------------------------------------------------- #
# Encoding / decoding
# --------------------------------------------------------------------------- #

class TestEncoding:
    def test_envelope_shape(self):
        raw = encode_message(PayloadType.APPLICATION_AUTH_REQ, {"clientId": "abc"})
        decoded = json.loads(raw)
        assert decoded["payloadType"] == 2100
        assert decoded["payload"] == {"clientId": "abc"}
        assert decoded["clientMsgId"]  # auto-generated

    def test_client_msg_id_can_be_supplied(self):
        raw = encode_message(51, {}, client_msg_id="cm-1")
        assert json.loads(raw)["clientMsgId"] == "cm-1"

    def test_payload_defaults_to_empty_object(self):
        assert json.loads(encode_message(51))["payload"] == {}

    @pytest.mark.parametrize("bad", [0, -1, "2100", None])
    def test_invalid_payload_type_rejected(self, bad):
        with pytest.raises(OpenApiProtocolError, match="payload_type"):
            encode_message(bad)  # type: ignore[arg-type]

    def test_unserialisable_payload_rejected(self):
        with pytest.raises(OpenApiProtocolError, match="not JSON-serialisable"):
            encode_message(2100, {"bad": object()})


class TestDecoding:
    def test_round_trip(self):
        message = decode_message(envelope(payload={"clientId": "x"}))
        assert message["payloadType"] == 2100
        assert message["payload"]["clientId"] == "x"

    def test_accepts_str_and_bytes(self):
        raw = envelope()
        assert decode_message(raw) == decode_message(raw.decode())

    def test_invalid_json_rejected(self):
        with pytest.raises(OpenApiProtocolError, match="not valid JSON"):
            decode_message(b"{not json")

    def test_non_object_rejected(self):
        with pytest.raises(OpenApiProtocolError, match="must be a JSON object"):
            decode_message(b"[1,2,3]")

    def test_missing_payload_type_rejected(self):
        with pytest.raises(OpenApiProtocolError, match="payloadType"):
            decode_message(b'{"clientMsgId":"x"}')


# --------------------------------------------------------------------------- #
# Redaction — must never regress
# --------------------------------------------------------------------------- #

class TestRedaction:
    @pytest.mark.parametrize(
        "key", ["clientSecret", "accessToken", "refreshToken", "password", "code"]
    )
    def test_secret_keys_are_masked(self, key):
        assert redact({key: "hunter2"})[key] == MASK

    def test_nested_secrets_are_masked(self):
        payload = {"outer": {"accessToken": "secret-value"}, "clientId": "visible"}
        result = redact(payload)
        assert result["outer"]["accessToken"] == MASK
        assert result["clientId"] == "visible"
        assert "secret-value" not in json.dumps(result)

    def test_secrets_in_lists_are_masked(self):
        result = redact([{"accessToken": "abc"}])
        assert result[0]["accessToken"] == MASK

    def test_non_dict_values_pass_through(self):
        assert redact(7) == 7
        assert redact("plain") == "plain"
        assert redact(None) is None

    def test_full_message_can_be_logged_safely(self):
        message = decode_message(
            encode_message(2100, {"clientId": "cid", "clientSecret": "top-secret"})
        )
        rendered = json.dumps(redact(message))
        assert "top-secret" not in rendered
        assert "cid" in rendered


# --------------------------------------------------------------------------- #
# Framing
# --------------------------------------------------------------------------- #

class TestFraming:
    def test_length_framing_prefixes_the_size(self):
        data = b'{"a":1}'
        framed = frame(data, Framing.LENGTH)
        assert framed[:4] == struct.pack(">I", len(data))
        assert framed[4:] == data

    def test_newline_framing_appends_a_newline(self):
        assert frame(b'{"a":1}', Framing.NEWLINE) == b'{"a":1}\n'

    def test_framing_parse_is_case_insensitive(self):
        assert Framing.parse(" LENGTH ") == Framing.LENGTH
        assert Framing.parse("Newline") == Framing.NEWLINE

    def test_unknown_framing_rejected(self):
        with pytest.raises(OpenApiProtocolError, match="unknown framing"):
            Framing.parse("carrier-pigeon")


# --------------------------------------------------------------------------- #
# Stream decoding — the part that breaks silently if it is wrong
# --------------------------------------------------------------------------- #

class TestLengthFramer:
    def test_single_complete_message(self):
        framer = MessageFramer(Framing.LENGTH)
        messages = framer.feed(length_framed(envelope(payload={"clientId": "a"})))
        assert len(messages) == 1
        assert messages[0]["payload"]["clientId"] == "a"

    def test_message_split_across_chunks(self):
        # The classic failure: a socket read lands mid-message.
        framer = MessageFramer(Framing.LENGTH)
        framed = length_framed(envelope(payload={"clientId": "split"}))
        assert framer.feed(framed[:3]) == []
        assert framer.feed(framed[3:10]) == []
        messages = framer.feed(framed[10:])
        assert len(messages) == 1
        assert messages[0]["payload"]["clientId"] == "split"

    def test_byte_at_a_time(self):
        framer = MessageFramer(Framing.LENGTH)
        framed = length_framed(envelope(payload={"clientId": "drip"}))
        collected = []
        for i in range(len(framed)):
            collected.extend(framer.feed(framed[i : i + 1]))
        assert len(collected) == 1
        assert collected[0]["payload"]["clientId"] == "drip"

    def test_several_messages_in_one_chunk(self):
        framer = MessageFramer(Framing.LENGTH)
        blob = length_framed(envelope(2101)) + length_framed(envelope(2103))
        messages = framer.feed(blob)
        assert [m["payloadType"] for m in messages] == [2101, 2103]

    def test_bad_frame_is_counted_not_raised(self):
        # One malformed frame must not destroy the ones around it.
        framer = MessageFramer(Framing.LENGTH)
        blob = length_framed(b"not json") + length_framed(envelope(2101))
        messages = framer.feed(blob)
        assert framer.bad_messages == 1
        assert [m["payloadType"] for m in messages] == [2101]

    def test_oversized_declared_length_raises(self):
        # A wrong framing assumption shows up as an absurd length prefix.
        framer = MessageFramer(Framing.LENGTH, max_message_size=64)
        with pytest.raises(OpenApiProtocolError, match="exceeds"):
            framer.feed(LENGTH_PREFIX.pack(10_000))

    def test_pending_bytes_tracks_a_partial_message(self):
        framer = MessageFramer(Framing.LENGTH)
        framer.feed(length_framed(envelope())[:2])
        assert framer.pending_bytes == 2

    def test_empty_feed_is_a_noop(self):
        framer = MessageFramer(Framing.LENGTH)
        assert framer.feed(b"") == []


class TestNewlineFramer:
    def test_single_complete_message(self):
        framer = MessageFramer(Framing.NEWLINE)
        messages = framer.feed(envelope(payload={"clientId": "nl"}) + b"\n")
        assert len(messages) == 1
        assert messages[0]["payload"]["clientId"] == "nl"

    def test_message_split_across_chunks(self):
        framer = MessageFramer(Framing.NEWLINE)
        framed = envelope(payload={"clientId": "split"}) + b"\n"
        assert framer.feed(framed[:8]) == []
        messages = framer.feed(framed[8:])
        assert len(messages) == 1
        assert messages[0]["payload"]["clientId"] == "split"

    def test_several_messages_in_one_chunk(self):
        framer = MessageFramer(Framing.NEWLINE)
        blob = envelope(2101) + b"\n" + envelope(2103) + b"\n"
        assert [m["payloadType"] for m in framer.feed(blob)] == [2101, 2103]

    def test_no_newline_within_limit_raises(self):
        framer = MessageFramer(Framing.NEWLINE, max_message_size=16)
        with pytest.raises(OpenApiProtocolError, match="no newline"):
            framer.feed(b"x" * 32)


class TestRawFramer:
    """cTrader's actual JSON-over-TCP framing: concatenated JSON, no delimiter.

    Established by observation against demo.ctraderapi.com:5036, not from docs.
    """

    def test_single_object_with_no_delimiter(self):
        framer = MessageFramer(Framing.RAW)
        messages = framer.feed(envelope(payload={"clientId": "a"}))
        assert len(messages) == 1
        assert messages[0]["payload"]["clientId"] == "a"

    def test_two_objects_concatenated(self):
        framer = MessageFramer(Framing.RAW)
        blob = envelope(2101) + envelope(2150)
        assert [m["payloadType"] for m in framer.feed(blob)] == [2101, 2150]

    def test_three_objects_with_no_separators(self):
        framer = MessageFramer(Framing.RAW)
        blob = envelope(2101) + envelope(2150) + envelope(51)
        assert [m["payloadType"] for m in framer.feed(blob)] == [2101, 2150, 51]

    def test_object_split_across_chunks(self):
        framer = MessageFramer(Framing.RAW)
        blob = envelope(payload={"clientId": "split"})
        cut = len(blob) // 2
        assert framer.feed(blob[:cut]) == []
        messages = framer.feed(blob[cut:])
        assert len(messages) == 1
        assert messages[0]["payload"]["clientId"] == "split"

    def test_two_objects_arriving_in_one_chunk_then_a_third_split(self):
        framer = MessageFramer(Framing.RAW)
        first, second = envelope(2101), envelope(2150)
        third = envelope(51)
        assert [m["payloadType"] for m in framer.feed(first + second + third[:5])] == [2101, 2150]
        assert [m["payloadType"] for m in framer.feed(third[5:])] == [51]

    def test_byte_at_a_time(self):
        framer = MessageFramer(Framing.RAW)
        blob = envelope(payload={"clientId": "drip"})
        collected = []
        for i in range(len(blob)):
            collected.extend(framer.feed(blob[i : i + 1]))
        assert len(collected) == 1
        assert collected[0]["payload"]["clientId"] == "drip"

    def test_leading_whitespace_is_tolerated(self):
        framer = MessageFramer(Framing.RAW)
        messages = framer.feed(b"\n  " + envelope(2101))
        assert len(messages) == 1

    def test_incomplete_object_waits_rather_than_guessing(self):
        framer = MessageFramer(Framing.RAW)
        assert framer.feed(b'{"payloadType":2101,"payload":{"a":') == []
        assert framer.pending_bytes > 0

    def test_non_object_value_is_counted_not_returned(self):
        framer = MessageFramer(Framing.RAW)
        messages = framer.feed(b"[1,2,3]" + envelope(2101))
        assert [m["payloadType"] for m in messages] == [2101]
        assert framer.bad_messages == 1

    def test_object_without_payload_type_is_counted_bad(self):
        framer = MessageFramer(Framing.RAW)
        messages = framer.feed(b'{"hello":"world"}' + envelope(2101))
        assert [m["payloadType"] for m in messages] == [2101]
        assert framer.bad_messages == 1

    def test_raw_is_the_default_framing(self):
        # Settled empirically; the default must not silently drift back to a guess.
        assert Framing.DEFAULT == Framing.RAW
        assert MessageFramer().framing == Framing.RAW

    def test_raw_frame_sends_bare_json(self):
        data = b'{"payloadType":2100}'
        assert frame(data, Framing.RAW) == data

    def test_a_nested_object_does_not_split_the_frame(self):
        framer = MessageFramer(Framing.RAW)
        blob = envelope(2150, {"ctidTraderAccount": [{"ctidTraderAccountId": 99990001}]})
        messages = framer.feed(blob)
        assert len(messages) == 1
        assert messages[0]["payload"]["ctidTraderAccount"][0]["ctidTraderAccountId"] == 99990001

    def test_non_ascii_content_does_not_corrupt_the_stream(self):
        """Regression: consumed offsets were computed in CHARACTERS but deleted in
        BYTES. A multi-byte UTF-8 character made the two diverge, leaving stray
        bytes that permanently broke parsing. A 2714-symbol response (many with
        non-ASCII names) triggered it against the live demo.

        Uses raw UTF-8 (as the server sends), not \\u escapes.
        """
        framer = MessageFramer(Framing.RAW)
        first = raw_utf8_envelope(2115, {"symbol": [{"symbolName": "US Tech 100™"}, {"symbolName": "Café"}]})
        second = raw_utf8_envelope(2117, {"symbol": [{"symbolId": 1}]})
        messages = framer.feed(first + second)
        assert [m["payloadType"] for m in messages] == [2115, 2117]
        assert framer.pending_bytes == 0, "nothing may be left stranded in the buffer"

    def test_the_regression_test_would_actually_catch_the_bug(self):
        # Guards the guard: the envelope must contain multi-byte characters, or the
        # character/byte divergence is never exercised and the test is vacuous.
        blob = raw_utf8_envelope(2115, {"symbolName": "US Tech 100™"})
        assert len(blob) > len(blob.decode("utf-8")), "envelope must be multi-byte"

    def test_emoji_and_cjk_do_not_corrupt_the_stream(self):
        framer = MessageFramer(Framing.RAW)
        blob = (
            raw_utf8_envelope(2115, {"note": "🍎 日本円 €"})
            + raw_utf8_envelope(2101, {})
            + raw_utf8_envelope(2150, {})
        )
        messages = framer.feed(blob)
        assert [m["payloadType"] for m in messages] == [2115, 2101, 2150]
        assert framer.pending_bytes == 0

    def test_leading_whitespace_plus_non_ascii_still_frames(self):
        framer = MessageFramer(Framing.RAW)
        blob = b"  \n" + raw_utf8_envelope(2115, {"note": "naïve"}) + raw_utf8_envelope(2101, {})
        messages = framer.feed(blob)
        assert [m["payloadType"] for m in messages] == [2115, 2101]
        assert framer.pending_bytes == 0


class TestPayloadNames:
    def test_known_types_have_names(self):
        assert payload_name(2100) == "ProtoOAApplicationAuthReq"
        assert payload_name(2150) == "ProtoOAGetAccountListByAccessTokenRes"

    def test_unknown_type_falls_back_to_the_integer(self):
        assert payload_name(9999) == "payloadType=9999"
