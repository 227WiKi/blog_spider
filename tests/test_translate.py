import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import translate

FRONTMATTER = "---\ntitle: テスト\ndate: 2025-01-01\ntags: 麻丘真央\n---\n"
BODY = '<div class="blog_detail__main"><p>こんにちは、みなさん✨ (*>_&lt;*)<br/><a href="https://example.com/">詳細</a></p><img src="https://res.227wiki.eu.org/archive/blog/mao/a.jpg"/></div>'
CHINESE = BODY.replace("こんにちは、みなさん", "大家好").replace("詳細", "详情")


class TranslateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.post = Path(directory.name) / "0123456789abcdef0123456789abcdef.md"
        sleep = patch.object(translate.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def run_with(self, content, reply):
        self.post.write_text(content, encoding="utf-8")
        with patch.object(translate, "generate_translation", side_effect=reply) as api:
            log = translate.process_single_file(str(self.post))
        return log, api.call_count, self.post.read_text(encoding="utf-8")

    def test_translation_keeps_original_and_marks_post(self):
        log, calls, written = self.run_with(FRONTMATTER + BODY, lambda body: SimpleNamespace(text=f"```html\n{CHINESE}\n```"))

        self.assertIsNone(log)
        self.assertEqual(calls, 1)
        frontmatter, body = translate.split_frontmatter(written)
        self.assertTrue(translate.check_is_translated(frontmatter))
        self.assertEqual(translate.read_frontmatter(frontmatter)["translation_model"], "gemini-4-hydrogen")
        self.assertIn("title: テスト", frontmatter)
        self.assertIn('<div class="article-original-jp">\n' + BODY, body)
        self.assertIn("{% raw %}\n" + CHINESE + "\n{% endraw %}", body)
        self.assertNotIn("nananiji-img-placeholder", body)

    def test_translation_records_same_model_the_api_received(self):
        client = Mock()
        client.models.generate_content.return_value = SimpleNamespace(text=CHINESE)
        for override, expected in ((None, "env-model"), (" custom-model ", "custom-model")):
            with self.subTest(override=override):
                self.post.write_text(FRONTMATTER + BODY, encoding="utf-8")
                with patch.object(translate, "get_client", return_value=client), patch.dict("os.environ", {"GEMINI_MODEL": "env-model"}):
                    self.assertIsNone(translate.process_single_file(self.post, model_name=override))
                request = client.models.generate_content.call_args.kwargs
                frontmatter, _ = translate.split_frontmatter(self.post.read_text(encoding="utf-8"))
                self.assertEqual(request["model"], expected)
                self.assertEqual(translate.read_frontmatter(frontmatter)["translation_model"], expected)

    def test_image_only_post_has_no_translation_model(self):
        source = FRONTMATTER + '<img src="https://res.227wiki.eu.org/archive/blog/mao/a.jpg"/>'
        log, calls, written = self.run_with(source, AssertionError)
        self.assertIsNone(log)
        self.assertEqual(calls, 0)
        frontmatter, _ = translate.split_frontmatter(written)
        metadata = translate.read_frontmatter(frontmatter)
        self.assertIs(metadata["translated"], True)
        self.assertNotIn("translation_model", metadata)

    def test_translated_post_is_not_sent_again(self):
        content = FRONTMATTER.replace("---\n", "---\ntranslated: true\n", 1) + BODY
        log, calls, written = self.run_with(content, AssertionError)

        self.assertIn("[SKIP]", log)
        self.assertEqual((calls, written), (0, content))

    def test_failed_translation_leaves_the_original_for_a_later_run(self):
        log, calls, written = self.run_with(FRONTMATTER + BODY, RuntimeError("blocked"))

        self.assertIn("[ABORT]", log)
        self.assertEqual(calls, 5)
        self.assertEqual(written, FRONTMATTER + BODY)

    def test_post_without_body_never_reaches_the_api(self):
        for body in ("", '<div class="blog_detail__main"> <br/>&nbsp;</div>'):
            log, calls, written = self.run_with(FRONTMATTER + body, AssertionError)

            self.assertIn("[SKIP]", log)
            self.assertEqual(calls, 0)
            self.assertEqual(written, FRONTMATTER + body)

    def test_existing_translation_without_marker_is_preserved(self):
        content = FRONTMATTER + '<div class="article-translated-cn">原有译文</div>'
        log, calls, written = self.run_with(content, AssertionError)
        self.assertIn("[SKIP]", log)
        self.assertEqual((calls, written), (0, content))

    def test_hydrogen_uses_configured_system_instruction_and_author(self):
        self.assertEqual(translate.DEFAULT_MODEL_NAME, "gemini-4-hydrogen")
        prompt = translate.load_system_prompt(translate.DEFAULT_PROMPT_PATH)
        self.assertIn("茉喵", prompt)
        self.assertIn("望月りの → 望月莉乃", prompt)
        self.assertIn("なお → 奈央", prompt)
        self.assertNotIn("{{", prompt)
        client = Mock()
        with patch.object(translate, "get_client", return_value=client), patch.dict("os.environ", {}, clear=True):
            translate.generate_translation(BODY, system_prompt="翻译说明", author_context="作者：麻丘真央")
        request = client.models.generate_content.call_args.kwargs
        self.assertEqual(request["model"], "gemini-4-hydrogen")
        self.assertEqual(request["config"].system_instruction, "翻译说明")
        self.assertIn("作者：麻丘真央", request["contents"])

    def test_rejects_changed_images_link_emoji_or_placeholders(self):
        for candidate in (
            CHINESE.replace('/a.jpg', '/b.jpg'), CHINESE.replace('✨', ''),
            CHINESE.replace('example.com', 'elsewhere.example'),
            CHINESE + '<div class="nananiji-img-placeholder"></div>',
        ):
            with self.subTest(candidate=candidate):
                log, _, written = self.run_with(FRONTMATTER + BODY, lambda body: SimpleNamespace(text=candidate))
                self.assertIn('[ABORT]', log)
                self.assertEqual(written, FRONTMATTER + BODY)

    def test_visible_links_ignore_following_text_across_breaks_and_prose(self):
        anchor = '<a href="https://example.com/a">https://example.com/a</a>'
        original = f'<p>{anchor}<br/>そういえば (https://example.com/b) https://example.com/cお時間合う方</p>'
        translated = f'<p>{anchor}<br/>说起来 （https://example.com/b） https://example.com/c有空的话</p>'

        self.assertEqual(translate.validate_translation_output(original, translated), (True, []))
        changed = translated.replace('https://example.com/c', 'https://example.com/d')
        self.assertIn('Visible link destinations changed', translate.validate_translation_output(original, changed)[1])

    def test_br_variance_allowed_while_structure_and_br_bounds_remain_strict(self):
        original = '<p><strong>見出し</strong>' + '<br/>本文' * 10 + '</p>'
        translated = '<p><strong>标题</strong>' + '<br/>正文' * 8 + '</p>'

        self.assertEqual(translate.validate_translation_output(original, translated), (True, []))
        for source, candidate in (
            (original, translated.replace('<br/>', '')),
            (original, translated.replace('<br/>', '', 4)),
            (original, translated.replace('<br/>', '<br class="x"/>', 1)),
            (original, translated.replace('标题</strong><br/>', '标题<br/></strong>', 1)),
            (original.replace('<br/>', ''), translated),
        ):
            with self.subTest(source=source, candidate=candidate):
                self.assertIn('HTML structure or attributes changed', translate.validate_translation_output(source, candidate)[1])

    def test_translated_asides_are_not_mistaken_for_kaomoji(self):
        original = "<p>楽しかった（たのしかった〜）(*>_<*)</p>"
        self.assertTrue(translate.validate_translation_output(original, "<p>好开心（好开心〜）(*>_<*)</p>")[0])
        self.assertFalse(translate.validate_translation_output(original, "<p>好开心（好开心〜）(*>_<)</p>")[0])

    def test_batch_failure_returns_nonzero_and_keeps_completed_translation(self):
        self.post.write_text(FRONTMATTER + BODY, encoding='utf-8')
        failing = self.post.with_name('1' * 32 + '.md')
        failing.write_text(FRONTMATTER + BODY.replace('こんにちは、みなさん', '失敗'), encoding='utf-8')
        def reply(body):
            return SimpleNamespace(text=CHINESE if '失敗' not in body else 'malformed')
        with patch.object(translate, 'generate_translation', side_effect=reply):
            self.assertEqual(translate.main(['--posts-dir', str(self.post.parent)]), 1)
        self.assertIn('translated: true', self.post.read_text())
        self.assertIn('失敗', failing.read_text())
        self.assertNotIn('translated: true', failing.read_text())


if __name__ == "__main__":
    unittest.main()
