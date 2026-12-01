import unittest

from nightadmin.llm import ChatOptions, LLMError, Ollama, parse_json_response


class ParseJsonTests(unittest.TestCase):
    def test_plain(self) -> None:
        self.assertEqual(parse_json_response('{"a": 1}'), {"a": 1})

    def test_fenced(self) -> None:
        self.assertEqual(parse_json_response('```json\n{"a": [1, 2]}\n```'), {"a": [1, 2]})

    def test_prose_around_object(self) -> None:
        raw = 'Sure! Here is the plan:\n{"decisions": [{"id": 1}]}\nHope it helps.'
        self.assertEqual(parse_json_response(raw)["decisions"][0]["id"], 1)

    def test_array(self) -> None:
        self.assertEqual(parse_json_response("[1, 2, 3]"), [1, 2, 3])

    def test_invalid_raises(self) -> None:
        with self.assertRaises(LLMError):
            parse_json_response("no json here")

    def test_chat_options_are_independent(self) -> None:
        a, b = ChatOptions(), ChatOptions()
        a.json_mode = True
        self.assertFalse(b.json_mode)


class ClientTests(unittest.TestCase):
    def test_unreachable_reports_available_false(self) -> None:
        client = Ollama("http://127.0.0.1:9", "missing:1b", timeout=0.5)
        ok, detail = client.available()
        self.assertFalse(ok)
        self.assertTrue(detail)


if __name__ == "__main__":
    unittest.main()
