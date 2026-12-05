import unittest
from routes.verse_text import merge_story_title, split_psalm_heading, strip_import_annotations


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


class TagalogPsalmHeadingTests(unittest.TestCase):
    def test_mbb_psalm_22_heading_is_not_verse_text(self):
        heading = 'Katha ni David upang awitin ng Punong Mang-aawit: ayon sa tono ng “Isang Usa sa Bukang-Liwayway”.'
        raw = '<pb/><e>' + heading + '</e> <pb/><t>O<f> ⓦ</f> Diyos ko! Diyos ko! Bakit mo ako pinabayaan?</t> <t>Sumisigaw ako ng saklolo, ngunit bakit di mo ako tinutulungan?</t>'
        body, subtitle = split_psalm_heading(raw, 'Mga Awit', 1)
        self.assertEqual(subtitle, heading)
        import re
        clean = re.sub(r'<[^>]+>', '', strip_import_annotations(body))
        self.assertEqual(' '.join(clean.split()), 'O Diyos ko! Diyos ko! Bakit mo ako pinabayaan? Sumisigaw ako ng saklolo, ngunit bakit di mo ako tinutulungan?')
        title = merge_story_title('Panambitan at Awit ng Papuri', subtitle)
        self.assertEqual(title, 'Panambitan at Awit ng Papuri\n' + heading)
        self.assertEqual(merge_story_title(title, subtitle), title)

    def test_explicit_heading_does_not_require_an_english_prefix(self):
        self.assertEqual(split_psalm_heading('<pb/><e>Tagubilin sa pag-awit.</e><t>Verse.</t>', 'Mga Awit', 1), ('<t>Verse.</t>', 'Tagubilin sa pag-awit.'))

    def test_previously_flattened_katha_heading_can_be_recovered(self):
        self.assertEqual(split_psalm_heading('Katha ni David. O Diyos ko!', 'Mga Awit', 1), ('O Diyos ko!', 'Katha ni David.'))

    def test_regular_emphasis_outside_psalm_start_is_unchanged(self):
        raw = '<e>Emphasized words.</e> Verse.'
        self.assertEqual(split_psalm_heading(raw, 'Mga Awit', 2), (raw, None))
        self.assertEqual(split_psalm_heading(raw, 'Genesis', 1), (raw, None))


class NivPsalmHeadingTests(unittest.TestCase):
    def test_tagged_and_flattened_niv_heading(self):
        heading = 'For the director of music. To the tune of “The Doe of the Morning.” A psalm of David.'
        body = 'My God, my God, why have you forsaken me?'
        self.assertEqual(split_psalm_heading('<pb/><e>' + heading + '</e><pb/><t>' + body + '</t>', 'Psalm', 1)[1], heading)
        self.assertEqual(split_psalm_heading(heading + ' ' + body, 'Psalm', 1), (body, heading))
