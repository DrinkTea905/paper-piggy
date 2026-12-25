# -*- coding: utf-8 -*-
"""llm 单元测试：服务商预设解析、请求体构造、Qwen3 思维链关闭、非流式/SSE 流式解析与错误翻译（100% 离线 mock）。"""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

import requests

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import llm as L  # noqa: E402


def _http_error(status_code):
    resp = requests.Response()
    resp.status_code = status_code
    return requests.exceptions.HTTPError(f"{status_code} Error", response=resp)


class _FakeStreamResponse:
    """模拟 requests 流式响应（默认 ISO-8859-1，验证 llm.chat_stream 强制改 UTF-8）。"""

    def __init__(self, raw_lines, status_code=200, midstream_exc=None):
        self._raw_lines = list(raw_lines)
        self.status_code = status_code
        self._midstream_exc = midstream_exc
        self.encoding = "ISO-8859-1"
        self.entered = False
        self.exited = False

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, exc_type, exc, tb):
        self.exited = True
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise _http_error(self.status_code)

    def iter_lines(self, decode_unicode=False):
        for raw in self._raw_lines:
            if decode_unicode:
                yield raw.decode(self.encoding, errors="replace")
            else:
                yield raw
        if self._midstream_exc is not None:
            raise self._midstream_exc


class ResolveAndPayloadTests(unittest.TestCase):
    def test_providers_presets_and_resolve(self):
        for name in ("deepseek", "siliconflow", "kimi", "zhipu", "openai", "custom"):
            self.assertIn(name, L.PROVIDERS)
            self.assertEqual(set(L.PROVIDERS[name].keys()), {"base", "model", "keyurl"})

        self.assertEqual(
            L.resolve("siliconflow", "", ""),
            ("https://api.siliconflow.cn/v1", "Qwen/Qwen3-8B"),
        )
        self.assertEqual(
            L.resolve("deepseek", "https://proxy.example.com/v1///", "deepseek-r1"),
            ("https://proxy.example.com/v1", "deepseek-r1"),
        )
        self.assertEqual(
            L.resolve("openai", "", "gpt-4.1-mini"),
            ("https://api.openai.com/v1", "gpt-4.1-mini"),
        )
        self.assertEqual(
            L.resolve("deepseek", "https://gateway.example.com/v1/", ""),
            ("https://gateway.example.com/v1", "deepseek-chat"),
        )
        self.assertEqual(
            L.resolve("kimi", None, None),
            ("https://api.moonshot.cn/v1", "moonshot-v1-32k"),
        )
        self.assertEqual(
            L.resolve("custom", "https://local.llm/v1/", "my-model"),
            ("https://local.llm/v1", "my-model"),
        )
        self.assertEqual(L.resolve("unknown_provider", "", ""), ("", ""))
        self.assertEqual(L.resolve(None, "", ""), ("", ""))

    def test_payload_sets_enable_thinking_false_only_for_qwen3(self):
        msgs = [{"role": "user", "content": "你好"}]
        for q3 in ("Qwen/Qwen3-8B", "QWEN3-32B", "qwen3-max"):
            body = L._payload(q3, msgs, 0.2, False)
            self.assertEqual(body, {
                "model": q3,
                "messages": msgs,
                "temperature": 0.2,
                "stream": False,
                "enable_thinking": False,
            })

        for other in ("deepseek-chat", "gpt-4o", "Qwen/Qwen2.5-7B-Instruct", "", None):
            body = L._payload(other, msgs, 0.5, True)
            self.assertNotIn("enable_thinking", body)
            self.assertEqual(body["stream"], True)
            self.assertEqual(body["temperature"], 0.5)


class FriendlyErrorTests(unittest.TestCase):
    def test_error_translation_covers_http_timeout_connection_and_generic(self):
        for code in (401, 403):
            err = L._friendly_error(_http_error(code))
            self.assertIsInstance(err, RuntimeError)
            self.assertEqual(str(err), "密钥无效或余额不足，请检查 API Key 与余额")

        self.assertEqual(str(L._friendly_error(_http_error(429))), "请求太频繁，请稍后再试")
        for code in (400, 500, 502, 503):
            self.assertEqual(
                str(L._friendly_error(_http_error(code))),
                f"模型服务返回错误（HTTP {code}），请稍后再试",
            )

        # response 为 None 的 HTTPError
        bare_http = requests.exceptions.HTTPError("no response", response=None)
        self.assertEqual(str(L._friendly_error(bare_http)), "模型服务返回错误（HTTP None），请稍后再试")

        for exc in (
            requests.exceptions.Timeout("timed out"),
            requests.exceptions.ConnectTimeout("connect"),
            requests.exceptions.ReadTimeout("read"),
            requests.exceptions.ConnectionError("dns failed"),
        ):
            self.assertEqual(str(L._friendly_error(exc)), "网络连接失败，请检查网络")

        self.assertEqual(
            str(L._friendly_error(requests.exceptions.RequestException("底层错误"))),
            "底层错误",
        )
        self.assertEqual(
            str(L._friendly_error(requests.exceptions.RequestException(""))),
            "调用模型失败，请稍后再试",
        )


class ChatOnceTests(unittest.TestCase):
    def test_rejects_missing_credentials_without_network_call(self):
        msgs = [{"role": "user", "content": "hi"}]
        with mock.patch.object(L.requests, "post") as post_mock:
            for base, key, model in [
                ("", "sk-1", "m"),
                (None, "sk-1", "m"),
                ("https://api.example/v1", "", "m"),
                ("https://api.example/v1", None, "m"),
                ("https://api.example/v1", "sk-1", ""),
                ("https://api.example/v1", "sk-1", None),
            ]:
                with self.assertRaisesRegex(ValueError, "尚未配置 LLM"):
                    L.chat_once(msgs, base, key, model)
        post_mock.assert_not_called()

    def test_success_request_construction_and_response_trimming(self):
        msgs = [{"role": "user", "content": "简述附条件不起诉"}]
        fake_resp = mock.Mock()
        fake_resp.raise_for_status.return_value = None
        fake_resp.json.return_value = {
            "choices": [{"message": {"content": "  附条件不起诉是少年司法分流制度。 \n"}}]
        }

        with mock.patch.object(L.requests, "post", return_value=fake_resp) as post_mock:
            text = L.chat_once(
                msgs,
                base_url="https://api.siliconflow.cn/v1/",
                api_key="sk-test-123",
                model="Qwen/Qwen3-8B",
                temperature=0.1,
                timeout=45,
                max_tokens="256",
            )

        self.assertEqual(text, "附条件不起诉是少年司法分流制度。")
        post_mock.assert_called_once()
        args, kwargs = post_mock.call_args
        self.assertEqual(args[0], "https://api.siliconflow.cn/v1/chat/completions")
        self.assertEqual(kwargs["headers"], {
            "Content-Type": "application/json",
            "Authorization": "Bearer sk-test-123",
        })
        self.assertEqual(kwargs["timeout"], 45)
        self.assertEqual(kwargs["json"], {
            "model": "Qwen/Qwen3-8B",
            "messages": msgs,
            "temperature": 0.1,
            "stream": False,
            "enable_thinking": False,
            "max_tokens": 256,
        })

    def test_handles_null_content_empty_choices_and_omits_max_tokens(self):
        msgs = [{"role": "user", "content": "hi"}]
        for payload in (
            {"choices": [{"message": {"content": None}}]},
            {"choices": [{"message": None}]},
            {"choices": []},
            {},
        ):
            fake_resp = mock.Mock()
            fake_resp.raise_for_status.return_value = None
            fake_resp.json.return_value = payload
            with mock.patch.object(L.requests, "post", return_value=fake_resp) as post_mock:
                self.assertEqual(
                    L.chat_once(msgs, "https://api.example/v1", "sk-x", "deepseek-chat"),
                    "",
                )
            self.assertNotIn("max_tokens", post_mock.call_args.kwargs["json"])
            self.assertNotIn("enable_thinking", post_mock.call_args.kwargs["json"])
            self.assertEqual(post_mock.call_args.kwargs["json"]["temperature"], 0.3)
            self.assertEqual(post_mock.call_args.kwargs["timeout"], 120)

        # max_tokens=0 为合法非 None 值，应序列化为 0 而非被当作假值跳过
        fake_zero = mock.Mock()
        fake_zero.raise_for_status.return_value = None
        fake_zero.json.return_value = {"choices": [{"message": {"content": "ok"}}]}
        with mock.patch.object(L.requests, "post", return_value=fake_zero) as post_mock:
            self.assertEqual(
                L.chat_once(msgs, "https://api.example/v1", "sk-x", "deepseek-chat", max_tokens=0),
                "ok",
            )
        self.assertEqual(post_mock.call_args.kwargs["json"]["max_tokens"], 0)

    def test_http_and_network_errors_translated_to_friendly_runtime_error(self):
        msgs = [{"role": "user", "content": "hi"}]
        # HTTP 状态码通过真实 requests.Response 返回，确保 r.raise_for_status() 真实被执行
        http_cases = [
            (401, "密钥无效或余额不足，请检查 API Key 与余额"),
            (403, "密钥无效或余额不足，请检查 API Key 与余额"),
            (429, "请求太频繁，请稍后再试"),
            (400, "模型服务返回错误（HTTP 400），请稍后再试"),
            (500, "模型服务返回错误（HTTP 500），请稍后再试"),
            (502, "模型服务返回错误（HTTP 502），请稍后再试"),
            (503, "模型服务返回错误（HTTP 503），请稍后再试"),
        ]
        for code, expected_msg in http_cases:
            with self.subTest(status=code):
                resp = requests.Response()
                resp.status_code = code
                resp.url = "https://api.example/v1/chat/completions"
                with mock.patch.object(L.requests, "post", return_value=resp) as post_mock:
                    with self.assertRaises(RuntimeError) as cm:
                        L.chat_once(msgs, "https://api.example/v1", "sk-x", "gpt-4o")
                self.assertEqual(str(cm.exception), expected_msg)
                # 当前实现无自动重试，单次失败直接透出友好错误
                self.assertEqual(post_mock.call_count, 1)

        # 传输层异常（超时/断连）
        net_cases = [
            (requests.exceptions.ReadTimeout("timeout"), "网络连接失败，请检查网络"),
            (requests.exceptions.ConnectTimeout("connect"), "网络连接失败，请检查网络"),
            (requests.exceptions.ConnectionError("refused"), "网络连接失败，请检查网络"),
        ]
        for exc, expected_msg in net_cases:
            with self.subTest(exc=type(exc).__name__):
                with mock.patch.object(L.requests, "post", side_effect=exc) as post_mock:
                    with self.assertRaises(RuntimeError) as cm:
                        L.chat_once(msgs, "https://api.example/v1", "sk-x", "gpt-4o")
                self.assertEqual(str(cm.exception), expected_msg)
                self.assertEqual(post_mock.call_count, 1)

    def test_invalid_json_body_on_200_raises_value_error(self):
        fake_resp = mock.Mock()
        fake_resp.raise_for_status.return_value = None
        fake_resp.json.side_effect = requests.exceptions.JSONDecodeError("bad json", "<html>", 0)
        with mock.patch.object(L.requests, "post", return_value=fake_resp):
            with self.assertRaises(ValueError):
                L.chat_once([{"role": "user", "content": "hi"}], "https://api.example/v1", "sk-x", "gpt-4o")


class ChatStreamTests(unittest.TestCase):
    def test_rejects_missing_credentials_on_iteration(self):
        msgs = [{"role": "user", "content": "hi"}]
        with mock.patch.object(L.requests, "post") as post_mock:
            # 生成器未迭代前不会发起请求
            gen = L.chat_stream(msgs, "https://api.example/v1", "sk-1", "m")
            post_mock.assert_not_called()
            gen.close()

            for base, key, model in [
                ("", "sk-1", "m"),
                (None, "sk-1", "m"),
                ("https://api.example/v1", "", "m"),
                ("https://api.example/v1", None, "m"),
                ("https://api.example/v1", "sk-1", ""),
                ("https://api.example/v1", "sk-1", None),
            ]:
                with self.assertRaisesRegex(ValueError, "尚未配置"):
                    list(L.chat_stream(msgs, base, key, model))
        post_mock.assert_not_called()

    def test_sse_streaming_forces_utf8_skips_noise_and_stops_at_done(self):
        sse_lines = [
            b"",
            b": keep-alive",
            b"event: message",
            b"id: 1",
            ("data: " + json.dumps({"choices": [{"delta": {"content": "少年"}}]}, ensure_ascii=False)).encode("utf-8"),
            ("data:" + json.dumps({"choices": [{"delta": {"content": "司法"}}]}, ensure_ascii=False)).encode("utf-8"),
            b'data: {"choices": [{"delta": {"content": null}}]}',
            b'data: {"choices": [{"delta": {}}]}',
            b'data: {"choices": [{"delta": null}]}',
            b'data: {"choices": []}',
            b"data: {malformed json should be skipped",
            b'data: {"choices": [{"delta": {"content": " "}}]}',
            ("data: " + json.dumps({"choices": [{"delta": {"content": "制度"}}]}, ensure_ascii=False)).encode("utf-8"),
            b"data: [DONE]",
            ("data: " + json.dumps({"choices": [{"delta": {"content": "不应产出"}}]}, ensure_ascii=False)).encode("utf-8"),
        ]
        fake_resp = _FakeStreamResponse(sse_lines)
        msgs = [{"role": "user", "content": "流式测试"}]

        with mock.patch.object(L.requests, "post", return_value=fake_resp) as post_mock:
            chunks = list(L.chat_stream(
                msgs,
                base_url="https://api.siliconflow.cn/v1/",
                api_key="sk-stream",
                model="Qwen/Qwen3-8B",
                temperature=0.4,
            ))

        self.assertEqual(chunks, ["少年", "司法", " ", "制度"])
        self.assertEqual(fake_resp.encoding, "utf-8")
        self.assertTrue(fake_resp.entered)
        self.assertTrue(fake_resp.exited)

        args, kwargs = post_mock.call_args
        self.assertEqual(args[0], "https://api.siliconflow.cn/v1/chat/completions")
        self.assertTrue(kwargs["stream"])
        self.assertEqual(kwargs["timeout"], 180)
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer sk-stream")
        self.assertEqual(kwargs["json"]["stream"], True)
        self.assertEqual(kwargs["json"]["enable_thinking"], False)

    def test_stream_http_and_midstream_network_errors(self):
        msgs = [{"role": "user", "content": "hi"}]

        # 连接期 HTTP 错误
        for status, expected in (
            (401, "密钥无效或余额不足，请检查 API Key 与余额"),
            (429, "请求太频繁，请稍后再试"),
            (500, "模型服务返回错误（HTTP 500），请稍后再试"),
        ):
            fake_err = _FakeStreamResponse([], status_code=status)
            with mock.patch.object(L.requests, "post", return_value=fake_err):
                with self.assertRaises(RuntimeError) as cm:
                    list(L.chat_stream(msgs, "https://api.example/v1", "sk-x", "gpt-4o"))
            self.assertEqual(str(cm.exception), expected)
            self.assertTrue(fake_err.exited)

        # 连接期网络异常（尚未进入 with 上下文即抛错）
        for exc in (
            requests.exceptions.ConnectionError("dns failed"),
            requests.exceptions.ConnectTimeout("connect timed out"),
        ):
            with mock.patch.object(L.requests, "post", side_effect=exc):
                with self.assertRaisesRegex(RuntimeError, "网络连接失败，请检查网络"):
                    list(L.chat_stream(msgs, "https://api.example/v1", "sk-x", "gpt-4o"))

        # 流式读取中途断网：先吐出已收增量，随后抛友好 RuntimeError
        partial = _FakeStreamResponse(
            [('data: {"choices": [{"delta": {"content": "前半段"}}]}').encode("utf-8")],
            midstream_exc=requests.exceptions.ReadTimeout("stream stalled"),
        )
        got = []
        with mock.patch.object(L.requests, "post", return_value=partial):
            with self.assertRaisesRegex(RuntimeError, "网络连接失败，请检查网络"):
                for part in L.chat_stream(msgs, "https://api.example/v1", "sk-x", "gpt-4o"):
                    got.append(part)
        self.assertEqual(got, ["前半段"])
        self.assertTrue(partial.exited)

    def test_stream_eof_without_done_and_early_generator_close(self):
        msgs = [{"role": "user", "content": "hi"}]
        # 无 [DONE] 结尾的正常 EOF：应完整产出并关闭连接；非 Qwen3 模型不带 enable_thinking，默认温度 0.3
        eof_resp = _FakeStreamResponse([
            ('data: {"choices": [{"delta": {"content": "甲"}}]}').encode("utf-8"),
            ('data: {"choices": [{"delta": {"content": "乙"}}]}').encode("utf-8"),
        ])
        with mock.patch.object(L.requests, "post", return_value=eof_resp) as post_mock:
            out = list(L.chat_stream(msgs, "https://api.example/v1", "sk-x", "deepseek-chat"))
        self.assertEqual(out, ["甲", "乙"])
        self.assertTrue(eof_resp.exited)
        sent_json = post_mock.call_args.kwargs["json"]
        self.assertNotIn("enable_thinking", sent_json)
        self.assertEqual(sent_json["temperature"], 0.3)

        # 调用方中途 close 生成器时，with 上下文应正常退出释放响应
        early_resp = _FakeStreamResponse([
            ('data: {"choices": [{"delta": {"content": "第一段"}}]}').encode("utf-8"),
            ('data: {"choices": [{"delta": {"content": "第二段"}}]}').encode("utf-8"),
        ])
        with mock.patch.object(L.requests, "post", return_value=early_resp):
            gen = L.chat_stream(msgs, "https://api.example/v1", "sk-x", "deepseek-chat")
            self.assertEqual(next(gen), "第一段")
            gen.close()
        self.assertTrue(early_resp.exited)


if __name__ == "__main__":
    unittest.main()
