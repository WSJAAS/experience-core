"""DeepSeek 适配器合同测试；外部 HTTP 使用替身，不消耗真实 Key。"""

from __future__ import annotations

import io
import json
import unittest
from email.message import Message
from unittest import mock
from urllib.error import HTTPError, URLError

from experience_core.adapters.deepseek import DEFAULT_MODEL, DeepSeekClient, parse_response
from experience_core.domain.schedule import EntryKind
from experience_core.errors import InvalidResultError, ProviderFailedError


def response() -> dict[str, object]:
    return {
        "model": DEFAULT_MODEL,
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "content": json.dumps(
                        {
                            "items": [
                                {
                                    "title": "合成事项",
                                    "kind": "task",
                                    "minutes": 30,
                                    "estimated": True,
                                    "priority": 2,
                                    "deadline": None,
                                    "fixed_start": None,
                                }
                            ]
                        }
                    )
                },
            }
        ],
        "usage": {"prompt_tokens": 120, "completion_tokens": 55},
    }


class DeepSeekTest(unittest.TestCase):
    def test_time_window_and_hour_candidates_are_preserved(self) -> None:
        value = {
            "model": DEFAULT_MODEL,
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps(
                            {
                                "items": [
                                    {
                                        "title": "下午安排",
                                        "kind": "task",
                                        "minutes": 30,
                                        "earliest_start": "2030-01-02T13:00:00+08:00",
                                        "latest_end": "2030-01-02T17:00:00+08:00",
                                    },
                                    {
                                        "title": "八点提醒",
                                        "kind": "reminder",
                                        "start_options": [
                                            "2030-01-02T08:00:00+08:00",
                                            "2030-01-02T20:00:00+08:00",
                                        ],
                                    },
                                ]
                            }
                        )
                    },
                }
            ],
        }
        parsed = parse_response(value)
        self.assertEqual(parsed.drafts[0].earliest_start, "2030-01-02T05:00:00+00:00")
        self.assertEqual(parsed.drafts[0].latest_end, "2030-01-02T09:00:00+00:00")
        self.assertEqual(len(parsed.drafts[1].start_options), 2)
        self.assertIsNone(parsed.drafts[1].remind_at)

    def test_valid_response_and_usage(self) -> None:
        parsed = parse_response(response())
        self.assertEqual(parsed.drafts[0].kind, EntryKind.TASK)
        self.assertTrue(parsed.drafts[0].estimated)
        self.assertEqual((parsed.prompt_tokens, parsed.completion_tokens), (120, 55))

    def test_missing_usage_is_unknown(self) -> None:
        value = response()
        value.pop("usage")
        result = parse_response(value)
        self.assertIsNone(result.prompt_tokens)
        self.assertIsNone(result.completion_tokens)

    def test_empty_or_truncated_content_rejected(self) -> None:
        for finish, content in (("length", "{}"), ("stop", ""), ("stop", "{}")):
            with (
                self.subTest(finish=finish, content=content),
                self.assertRaises(InvalidResultError),
            ):
                parse_response(
                    {
                        "model": DEFAULT_MODEL,
                        "choices": [{"finish_reason": finish, "message": {"content": content}}],
                    }
                )

    def test_request_uses_official_https_and_bounded_json(self) -> None:
        with mock.patch("experience_core.adapters.deepseek.build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(response()).encode())
            result = DeepSeekClient("synthetic-key").extract("明天写报告")
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, "https://api.deepseek.com/chat/completions")
            self.assertEqual(request.get_header("Authorization"), "Bearer synthetic-key")
            body = json.loads(request.data)
            self.assertEqual(body["model"], DEFAULT_MODEL)
            self.assertEqual(body["response_format"], {"type": "json_object"})
            self.assertEqual(body["thinking"], {"type": "disabled"})
            self.assertIn("明天写报告", body["messages"][1]["content"])
            self.assertEqual(result.prompt_tokens, 120)
            self.assertEqual(opener.return_value.open.call_count, 1)

    def test_http_failure_does_not_echo_response_or_retry(self) -> None:
        with mock.patch("experience_core.adapters.deepseek.build_opener") as opener:
            opener.return_value.open.side_effect = HTTPError(
                "https://api.deepseek.com/chat/completions",
                401,
                "SECRET-MUST-NOT-APPEAR",
                Message(),
                None,
            )
            with self.assertRaises(ProviderFailedError) as caught:
                DeepSeekClient("synthetic-key").extract("合成文本")
            self.assertNotIn("SECRET", str(caught.exception))
            self.assertEqual(opener.return_value.open.call_count, 1)

    def test_network_failure_keeps_unknown_result(self) -> None:
        with mock.patch("experience_core.adapters.deepseek.build_opener") as opener:
            opener.return_value.open.side_effect = URLError("synthetic timeout")
            with self.assertRaises(ProviderFailedError):
                DeepSeekClient("synthetic-key").extract("合成文本")
