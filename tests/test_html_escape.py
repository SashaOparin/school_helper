"""Экранирование ответов контрольной под parse_mode="HTML".

Модель присылает ответы в виде ``1.<tg-spoiler>...</tg-spoiler>``, но внутри
пишет математику: «k<0», «b>0». Telegram принимает «<0» за открывающий тег и
отклоняет сообщение целиком (``BadRequest: unsupported start tag``).
"""

import unittest

from handlers.ui import escape_keeping_spoilers


class EscapeKeepingSpoilersTest(unittest.TestCase):
    def test_less_than_inside_spoiler_is_escaped(self):
        text = "15.<tg-spoiler>По знаку k: k>0 — возрастает, k<0 — убывает</tg-spoiler>"
        self.assertEqual(
            escape_keeping_spoilers(text),
            "15.<tg-spoiler>По знаку k: k&gt;0 — возрастает, k&lt;0 — убывает</tg-spoiler>",
        )

    def test_plain_text_inside_tag_is_unchanged(self):
        text = "1.<tg-spoiler>Функция вида y=kx+b</tg-spoiler>"
        self.assertEqual(escape_keeping_spoilers(text), text)

    def test_ampersand_is_escaped(self):
        text = "2.<tg-spoiler>a & b</tg-spoiler>"
        self.assertEqual(escape_keeping_spoilers(text), "2.<tg-spoiler>a &amp; b</tg-spoiler>")

    def test_text_without_tags_is_escaped(self):
        text = "x<0 и y>0"
        self.assertEqual(escape_keeping_spoilers(text), "x&lt;0 и y&gt;0")

    def test_quotes_are_not_escaped(self):
        text = '1.<tg-spoiler>Ответ "в кавычках"</tg-spoiler>'
        self.assertEqual(escape_keeping_spoilers(text), text)

    def test_multiple_spoilers_keep_order(self):
        text = "1.<tg-spoiler>k<0</tg-spoiler>\n2.<tg-spoiler>b>0</tg-spoiler>"
        self.assertEqual(
            escape_keeping_spoilers(text),
            "1.<tg-spoiler>k&lt;0</tg-spoiler>\n2.<tg-spoiler>b&gt;0</tg-spoiler>",
        )

    def test_unknown_tag_is_escaped(self):
        text = "1.<b>жирный</b>"
        self.assertEqual(escape_keeping_spoilers(text), "1.&lt;b&gt;жирный&lt;/b&gt;")


if __name__ == "__main__":
    unittest.main()
