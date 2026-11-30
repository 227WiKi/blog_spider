import unittest

from post_contract import assemble_bilingual_body, read_frontmatter, serialize_frontmatter, split_frontmatter, validate_post

FILENAME = "0" * 32 + ".md"
PHOTO = "https://res.227wiki.eu.org/archive/blog/mao/mobPhoto.png"
PHOTO_2 = "https://res.227wiki.eu.org/archive/blog/mao/mobOther.png"


class PostContractTests(unittest.TestCase):
    def test_yaml_strings_have_their_original_values(self):
        for title in ('12.', '#10', 'null', '[]', 'A: B # C', '"引用"', '', '行\u2028行'):
            with self.subTest(title=title):
                frontmatter = serialize_frontmatter(title, '2024-02-29', '麻丘真央', title, PHOTO)
                result = validate_post(FILENAME, frontmatter + '<p>日記</p>')
                self.assertTrue(result.valid, result.issues)
                self.assertEqual(result.metadata['title'], title)
                self.assertEqual(read_frontmatter(split_frontmatter(frontmatter)[0])['author'], '麻丘真央')

    def test_invalid_filename_yaml_author_and_date(self):
        frontmatter = serialize_frontmatter('記事', '2024-02-29', '椎名櫻月')
        cases = [
            ('nested/' + FILENAME, frontmatter, 'filename'),
            ('A' * 32 + '.md', frontmatter, 'filename'),
            (FILENAME, frontmatter.replace('title: ', 'title: []\ntitle: '), 'frontmatter'),
            (FILENAME, frontmatter.replace('2024-02-29', '2025-02-29'), 'date'),
            (FILENAME, frontmatter.replace('author: 椎名桜月', 'author: 椎名櫻月'), 'author-fields'),
            (FILENAME, frontmatter.replace('tags: 椎名桜月', 'tags: 麻丘真央'), 'author'),
        ]
        for filename, source, issue in cases:
            with self.subTest(issue=issue):
                checked = validate_post(filename, source + '<p>日記</p>')
                self.assertIn(issue, {error.code for error in checked.issues})

    def test_translation_model_is_optional_but_requires_translated_text(self):
        translated = serialize_frontmatter('記事', '2024-02-29', '麻丘真央', translated=True,
                                           translation_model='gemini-4-hydrogen')
        bilingual_body = assemble_bilingual_body('<p>日記</p>', '<p>日记</p>')
        checked = validate_post(FILENAME, translated + bilingual_body, require_translated=True)
        self.assertTrue(checked.valid, checked.issues)
        self.assertEqual(checked.metadata['translation_model'], 'gemini-4-hydrogen')

        untranslated = serialize_frontmatter('記事', '2024-02-29', '麻丘真央')
        cases = (
            (translated.replace('"gemini-4-hydrogen"', '" "') + bilingual_body),
            (translated.replace('"gemini-4-hydrogen"', '42') + bilingual_body),
            untranslated.removesuffix('---\n') + 'translation_model: "gemini-4-hydrogen"\n---\n<p>日記</p>',
        )
        for content in cases:
            checked = validate_post(FILENAME, content)
            self.assertFalse(checked.valid)
            self.assertIn('translation-model', {issue.code for issue in checked.issues})

    def test_images_correspond_and_unsafe_or_invalid_html_is_rejected(self):
        frontmatter = serialize_frontmatter('記事', '2024-02-29', '麻丘真央', cover=PHOTO, translated=True)
        original = f'<p>日記<img src="{PHOTO}"/><img src="{PHOTO_2}"/></p>'
        chinese = original.replace('日記', '日记')
        valid = validate_post(FILENAME, frontmatter + assemble_bilingual_body(original, chinese), require_translated=True)
        self.assertTrue(valid.valid, valid.issues)
        cases = [
            (chinese.replace(PHOTO, PHOTO_2), 'image-correspondence'),
            (chinese + '<div class="nananiji-img-placeholder"></div>', 'placeholder'),
            (chinese + '<script>bad</script>', 'invalid-html'),
            (chinese + '<p>', 'invalid-html'),
            (chinese + '<div class="article-translated-cn">重复</div>', 'language-structure'),
            (chinese.replace(PHOTO, 'https://elsewhere.example/a.png'), 'image-url'),
        ]
        for translation, issue in cases:
            with self.subTest(issue=issue):
                checked = validate_post(FILENAME, frontmatter + assemble_bilingual_body(original, translation))
                self.assertIn(issue, {error.code for error in checked.issues})
