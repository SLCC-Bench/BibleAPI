"""Source book names recognized as deuterocanonical books."""
import re
import unicodedata

DEUTEROCANONICAL_BOOKS = "Deuterocanonical Books"


def normalize_book_name(name):
    name = unicodedata.normalize("NFKD", str(name or "").casefold())
    name = "".join(char for char in name if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", name).strip()


_NAMES = {
    normalize_book_name(name) for name in (
        "Tobit", "Tobias", "Judith", "Judit", "Ester (Griego)", "Esther (Greek)",
        "Greek Esther", "Additions to Esther", "1 Macabeo", "2 Macabeo",
        "1 Maccabees", "2 Maccabees", "Ang Karunungan ni Solomon", "Wisdom",
        "Wisdom of Solomon", "Ecclesiastico", "Ecclesiasticus", "Sirach",
        "Baruc", "Baruch", "Liham ni Jeremias", "Letter of Jeremiah", "Epistle of Jeremiah",
        "Awit ng Tatlong Kabataan", "Song of the Three Young Men", "Song of the Three Children",
        "Prayer of Azariah", "Susana", "Susanna", "Si Bel at ang Dragon", "Bel and the Dragon",
    )
}


def get_book_category(name):
    return DEUTEROCANONICAL_BOOKS if normalize_book_name(name) in _NAMES else None
