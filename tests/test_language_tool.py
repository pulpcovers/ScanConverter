import json
import types
import unittest
from unittest.mock import patch

from language_tool import LanguageTool, utf16_span


class LanguageToolTests(unittest.TestCase):
    def test_utf16_offsets_and_empty_suggestions_preserve_original_text(self):
        text = "😀 teh Zappa wouldn't"

        def match(word, replacement):
            start = text.index(word)
            offset = len(text[:start].encode("utf-16-le")) // 2
            length = len(word.encode("utf-16-le")) // 2
            return {
                "offset": offset, "length": length,
                "context": {"text": text, "offset": offset, "length": length},
                "rule": {"issueType": "misspelling"},
                "replacements": [{"value": replacement}] if replacement else [],
            }

        payload = {"matches": [match("teh", "the"), match("Zappa", None), match("wouldn", "would")]}
        response = types.SimpleNamespace(status=200, read=lambda: json.dumps(payload).encode())
        process = types.SimpleNamespace(poll=lambda: None)
        with patch("language_tool.http.client.HTTPConnection") as factory:
            factory.return_value.getresponse.return_value = response
            self.assertEqual(LanguageTool(1234, process).check(text),
                             [(2, 5, "teh", "the"), (6, 11, "Zappa", None)])
            factory.assert_called_once_with("127.0.0.1", 1234, timeout=120)
        with self.assertRaisesRegex(ValueError, "Unicode character"):
            utf16_span("😀", 1, 1)

    def test_http_failure_is_reported(self):
        process = types.SimpleNamespace(poll=lambda: None)
        response = types.SimpleNamespace(status=500, read=lambda: b"failure")
        with patch("language_tool.http.client.HTTPConnection") as factory:
            factory.return_value.getresponse.return_value = response
            with self.assertRaisesRegex(RuntimeError, "HTTP 500"):
                LanguageTool(1234, process).check("hello")


if __name__ == "__main__":
    unittest.main()
