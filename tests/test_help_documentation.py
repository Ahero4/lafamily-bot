import unittest

from tools.render_help_guide import GUIDE_PATH, guide_from_registered_bot


class HelpDocumentationTests(unittest.IsolatedAsyncioTestCase):
    async def test_published_guide_matches_registered_commands_and_help(self):
        self.assertEqual(
            GUIDE_PATH.read_text(encoding="utf-8"),
            await guide_from_registered_bot(),
            "Обновите справочник команд: python -m tools.render_help_guide",
        )
