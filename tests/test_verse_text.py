import unittest
from routes.verse_text import split_psalm_heading, strip_import_annotations


class PsalmHeadingTests(unittest.TestCase):
    def test_nasb_heading_is_separate(self):
        self.assertEqual(split_psalm_heading("(A Psalm of David.) The Lord is my shepherd.", "Psalms", 1),
                         ("The Lord is my shepherd.", "A Psalm of David."))

    def test_multiple_superscriptions(self):
        self.assertEqual(split_psalm_heading("(For the choir director.) (A Psalm of David.) Answer me.", "Psalms", 1),
                         ("Answer me.", "For the choir director. A Psalm of David."))

    def test_ordinary_parentheses_are_preserved(self):
        for book, verse, text in [("Genesis", 1, "(A Psalm of David.) Example"),
                                  ("Psalms", 2, "(A Psalm of David.) Example"),
                                  ("Psalms", 1, "(that is, an explanation) Text"),
                                  ("Psalms", 1, "The verse (with an explanation).")]:
            self.assertEqual(split_psalm_heading(text, book, verse), (text, None))

    def test_bracketed_heading_and_idempotence(self):
        text, title = split_psalm_heading("([A Psalm] of David.) Verse text.", "Psalms", 1)
        self.assertEqual(title, "[A Psalm] of David.")
        self.assertEqual(split_psalm_heading(text, "Psalms", 1), (text, None))

    def test_heading_only_does_not_erase_a_verse(self):
        self.assertEqual(split_psalm_heading("(A Psalm of David.)", "Psalms", 1),
                         ("(A Psalm of David.)", None))

    def test_nkjv_markup_is_separated_before_cleaning(self):
        raw = '<pb/><e>A Psalm of David.</e> <pb/><t> <n>[1]</n> The LORD <i>is</i> <f>[1†]</f>my shepherd; </t><t> <f>[2†]</f>I shall not want.</t>'
        text, title = split_psalm_heading(raw, 'The Book of PSALMS', 1)
        self.assertEqual(title, 'A Psalm of David.')
        self.assertNotIn('<e>', text)
        self.assertIn('The LORD', text)

    def test_older_nkjv_response(self):
        self.assertEqual(split_psalm_heading('A Psalm of David. The LORD is my shepherd;', 'The Book of PSALMS', 1),
                         ('The LORD is my shepherd;', 'A Psalm of David.'))


class ImportAnnotationTests(unittest.TestCase):
    def test_esv_source_number_and_footnotes_are_removed(self):
        raw = '<pb/><e>A Psalm of David.</e> <pb/><t><n>1</n> <f>[†1-6]</f> The LORD is my <f>ⓓ</f>shepherd; I shall not <f>ⓔ</f>want.</t>'
        body, title = split_psalm_heading(raw, 'Psalms', 1)
        import re
        clean = re.sub(r'<[^>]+>', '', strip_import_annotations(body))
        self.assertEqual(' '.join(clean.split()), 'The LORD is my shepherd; I shall not want.')
        self.assertEqual(title, 'A Psalm of David.')

    def test_annotations_and_real_numbers(self):
        self.assertEqual(strip_import_annotations('<N>[1]</N>There are 12 tribes.<F>note</F>'), 'There are 12 tribes.')
        self.assertEqual(strip_import_annotations('1 genuine number remains.'), '1 genuine number remains.')
