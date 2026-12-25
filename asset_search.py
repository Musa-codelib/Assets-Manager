"""
Search engine for Asset Manager — standard library only.

The whole library is held in a small in-memory inverted index that is rebuilt
whenever the database changes. That is quick for tens of thousands of assets
and allows things SQLite's full-text search can't do on its own:

  * plurals and verb forms     cars = car, praying = pray, women = woman
  * synonyms                   whoosh = swoosh = woosh, mosque = masjid
  * typos                      "mosqe" -> mosque, "nigth" -> night
  * glued words                "ball tipping" finds RedBalltippingdown.mov
  * folder names               "nasheed", "risers", "acapella" ...
  * any script                 Arabic, Urdu, accented letters
"""

import bisect
import math
import re
import unicodedata

# How much a hit in each part of an asset is worth.
W_NAME, W_KEYWORD, W_FOLDER, W_DESC, W_TAG = 10.0, 6.0, 5.0, 3.0, 2.0

# How much each kind of word match is worth (exact = 1).
Q_STEM, Q_SYNONYM, Q_PREFIX, Q_FUZZY, Q_INSIDE = 0.9, 0.55, 0.5, 0.45, 0.3

# Filler words ignored in a query (unless the query is nothing but these).
STOPWORDS = {"a", "an", "the", "of", "in", "on", "at", "to", "for", "and",
             "or", "with", "is", "it", "my", "me", "by", "as"}

# Words an editor uses interchangeably. Add your own lines freely.
SYNONYM_GROUPS = [
    "whoosh woosh swoosh",
    "mosque masjid",
    "quran koran",
    "kaaba kabah kaba",
    "pray prayer salah salat namaz",
    "adhan adan azan athan",
    "nasheed nashid anasheed anashid",
    "ramadan ramadhan ramzan",
    "muslim islamic",
    "money cash dollar currency",
    "car vehicle automobile",
    "child kid",
    "woman lady female",
    "man male",
    "person people",
    "sea ocean",
    "phone smartphone mobile",
    "photo picture pic image",
    "bg background",
    "sfx sound",
    "drone aerial",
    "hijab headscarf",
]

_CAMEL_RE = re.compile(
    r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])"
    r"|(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])")
_WORD_RE = re.compile(r"[^\W_]+")
_NEGATED_RE = re.compile(
    r"\b(?:no|without)\s+(?:(?:visible|any)\s+)?[a-z]+", re.IGNORECASE)
_ARABIC = str.maketrans({"ى": "ي", "ة": "ه", "ـ": None})
_IRREGULAR = {"women": "woman", "men": "man", "children": "child",
              "feet": "foot", "teeth": "tooth", "mice": "mouse",
              "leaves": "leaf", "knives": "knife"}


def fold(text):
    """Lower-case and drop accents / Arabic vowel marks."""
    if text.isascii():
        return text.lower()
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return text.casefold().translate(_ARABIC)


def words(text):
    """Plain words of a text: 'b-roll_02.MP4' -> ['b', 'roll', '02', 'mp4']."""
    return _WORD_RE.findall(fold(text or ""))


def split_words(text):
    """[(whole_word, [camelCase / letter-digit parts])] for one segment."""
    out = []
    for raw in _WORD_RE.findall(unicodedata.normalize("NFC", text or "")):
        whole = fold(raw)
        if not whole:
            continue
        parts = [fold(p) for p in _CAMEL_RE.sub(" ", raw).split()]
        out.append((whole, parts if len(parts) > 1 else []))
    return out


def stem(word):
    """Very light English stemmer — only has to map word forms together."""
    if word in _IRREGULAR:
        return _IRREGULAR[word]
    if len(word) <= 3 or not (word.isascii() and word.isalpha()):
        return word
    w = word
    if w.endswith("ies") and len(w) > 4:
        w = w[:-3] + "y"
    elif w.endswith(("sses", "ches", "shes", "xes", "zzes")):
        w = w[:-2]
    elif w.endswith("s") and not w.endswith(("ss", "us", "is")):
        w = w[:-1]
    base = None
    if w.endswith("ing") and len(w) > 5:
        base = w[:-3]
    elif w.endswith("ed") and len(w) > 4 and not w.endswith("eed"):
        base = w[:-2]
    if base and any(c in "aeiouy" for c in base):
        if base[-1] == base[-2] and base[-1] not in "aeioulsz":
            base = base[:-1]                              # running -> run
        elif (len(base) == 3 and base[1] in "aeiou" and base[0] not in "aeiou"
              and base[2] not in "aeiouwxy"):
            base += "e"                                   # making -> make
        w = base
    if len(w) > 4 and w.endswith("e"):
        w = w[:-1]
    return w


_SYNONYMS = {}
for _group in SYNONYM_GROUPS:
    _stems = {stem(w) for w in _group.split()}
    for _s in _stems:
        _SYNONYMS.setdefault(_s, set()).update(_stems - {_s})


def parse_query(q):
    """-> (terms, phrases, excluded_terms, excluded_phrases)

    car -night "black background" -"sound effect"
    """
    q = (q or "").replace("“", '"').replace("”", '"')   # macOS smart quotes
    phrases, neg_phrases, terms, neg_terms = [], [], [], []

    def take(match):
        phrase = words(match.group(2))
        if phrase:
            (neg_phrases if match.group(1) else phrases).append(phrase)
        return " "

    q = re.sub(r'(?<!\S)(-?)"([^"]*)"', take, q)
    for raw in q.replace('"', " ").split():
        negated = raw.startswith("-") and len(raw) > 1
        (neg_terms if negated else terms).extend(words(raw))

    terms = list(dict.fromkeys(terms))
    meaningful = [t for t in terms
                  if t not in STOPWORDS and (len(t) > 1 or not t.isascii()
                                             or t.isdigit())]
    # a lone letter is someone still typing, not a search
    terms = (meaningful or [t for t in terms
                            if len(t) > 1 or not t.isascii() or t.isdigit()])[:12]
    return (terms, phrases[:5],
            list(dict.fromkeys(neg_terms))[:12], neg_phrases[:5])


def _edit_distance(a, b, limit):
    """Edit distance counting a swapped pair as one; > limit means 'too far'."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev2, prev = None, list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = a[i - 1] != b[j - 1]
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if (i > 1 and j > 1 and a[i - 1] == b[j - 2]
                    and a[i - 2] == b[j - 1]):
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        if min(cur) > limit:
            return limit + 1
        prev2, prev = prev, cur
    return prev[-1]


# ------------------------------------------------------------------ index ---


class _Doc:
    """The searchable form of one database row."""

    __slots__ = ("weights", "segments")

    def __init__(self, row, folder):
        self.weights = {}      # word -> weight of the best field holding it
        self.segments = []     # " stem stem stem " strings, for phrases
        keywords = [k for k in (row.get("keywords") or "").split(",")
                    if k.strip() and not _NEGATED_RE.match(k.strip())]
        # "no people" must not make a clip match (or be excluded by) "people"
        desc = _NEGATED_RE.sub(" ", row.get("description") or "")
        # some model replies put their keyword list in the description
        desc_weight = W_DESC if row.get("model_keywords") else W_KEYWORD

        self._add(row.get("name") or "", W_NAME, glue=True)
        for keyword in keywords:
            self._add(keyword, W_KEYWORD, glue=True)
        for part in folder.split("/"):
            self._add(part, W_FOLDER, glue=True)
        self._add(desc, desc_weight)
        self._add(" ".join(_tags(row)), W_TAG)

    def _put(self, word, weight):
        if weight > self.weights.get(word, 0):
            self.weights[word] = weight

    def _add(self, text, weight, glue=False):
        found = split_words(text)
        if not found:
            return
        flat = []
        for whole, parts in found:
            self._put(whole, weight)
            for part in parts:
                self._put(part, weight)
            flat.extend(parts or [whole])
        if glue:                       # "time lapse" also findable as one word
            for a, b in zip(flat, flat[1:]):
                if a.isalpha() and b.isalpha():
                    self._put(a + b, weight * 0.9)
        self.segments.append(" " + " ".join(map(stem, flat)) + " ")
        wholes = [w for w, _ in found]
        if wholes != flat:
            self.segments.append(" " + " ".join(map(stem, wholes)) + " ")


def _tags(row):
    """Facts from the file's metadata that people type as words."""
    tags = [row.get("type") or ""]
    w, h = row.get("width"), row.get("height")
    if w and h:
        if h > w:
            tags.append("vertical")
        elif w > h:
            tags.append("horizontal")
        if max(w, h) >= 3840:
            tags.append("4k")
    return tags


def relative_folder(path, roots):
    """Folder of a file, starting at its registered root's own name.

    The part above the root (/Users/you/Documents/...) is left out so that
    words like 'documents' don't match the entire library.
    """
    folder = path.rsplit("/", 1)[0] if "/" in path else ""
    for root in roots:
        root = root.rstrip("/")
        if folder == root or folder.startswith(root + "/"):
            return folder[len(root.rsplit("/", 1)[0]) + 1:]
    return "/".join(folder.split("/")[-2:])


class SearchIndex:
    def __init__(self, rows, roots, cache=None):
        """rows: dicts from the files table. roots: registered folder paths.
        cache: dict reused between rebuilds so unchanged rows aren't re-read."""
        cache = {} if cache is None else cache
        fresh = {}
        self.rows = rows
        self.docs = []
        postings = {}
        visible = set()                # words seen in a file or folder name
        for i, row in enumerate(rows):
            folder = relative_folder(row["path"], roots)
            key = (row.get("name"), folder, row.get("keywords"),
                   row.get("description"), row.get("model_keywords"),
                   row.get("type"), row.get("width"), row.get("height"))
            doc = cache.get(key) or _Doc(row, folder)
            fresh[key] = doc
            self.docs.append(doc)
            for word, weight in doc.weights.items():
                postings.setdefault(word, []).append((i, weight))
                if weight >= W_FOLDER * 0.9:
                    visible.add(word)
        cache.clear()
        cache.update(fresh)
        self.postings = postings
        self.vocab = sorted(postings)
        self.visible = sorted(visible)
        self.stems = {}
        for word in self.vocab:
            self.stems.setdefault(stem(word), []).append(word)

    # ---- one query word -> the indexed words it should match

    def _prefixed(self, prefix):
        i = bisect.bisect_left(self.vocab, prefix)
        while i < len(self.vocab) and self.vocab[i].startswith(prefix):
            yield self.vocab[i]
            i += 1

    def expand(self, term):
        """-> ({indexed_word: quality}, corrected_spelling_or_None)"""
        found = {}

        def add(word, quality):
            if quality > found.get(word, 0):
                found[word] = quality

        root = stem(term)
        if term in self.postings:
            add(term, 1.0)
        for word in self.stems.get(root, ()):
            add(word, Q_STEM)
        for other in _SYNONYMS.get(root, ()):
            for word in self.stems.get(other, ()):
                add(word, Q_SYNONYM)
        if len(term) >= 2:
            for word in self._prefixed(term):
                add(word, Q_PREFIX)
        if len(term) >= (4 if term.isascii() else 3):
            for word in self.visible:
                if term in word:
                    add(word, Q_INSIDE)
        if found or len(term) < 4 or not term.isalpha():
            return found, None

        # nothing matched at all: assume a typo
        limit = 1 if len(term) < 8 else 2
        near = []
        for word in self.vocab:
            if abs(len(word) - len(term)) <= limit and word.isalpha():
                d = _edit_distance(term, word, limit)
                if d <= limit:
                    near.append((d, word[0] != term[0],
                                 -len(self.postings[word]), word))
        near.sort()
        if not near:
            return found, None
        best = near[0][:2]
        for d, first, _, word in near[:4]:
            if (d, first) == best:
                for form in self.stems.get(stem(word), ()):
                    add(form, Q_FUZZY)
        return found, near[0][3]

    # ---- whole query

    def _excluded(self, neg_terms, neg_phrases):
        out = set()
        for term in neg_terms:
            matches = set(self.stems.get(stem(term), ()))
            if len(term) >= 4:                    # -night also drops nighttime
                matches.update(self._prefixed(term))
            for word in matches:
                out.update(i for i, _ in self.postings[word])
        if neg_phrases:
            needles = [" " + " ".join(map(stem, p)) + " " for p in neg_phrases]
            for i, doc in enumerate(self.docs):
                if any(n in seg for n in needles for seg in doc.segments):
                    out.add(i)
        return out

    def search(self, query, allowed=None):
        """Rank the library against a query.

        allowed: predicate(row) applying the folder / type / orientation filters.
        Returns a dict:
          full     rows matching every word, best first
          partial  rows matching only some words, best first
          words    indexed words that matched (for highlighting)
          corrections {typed: used} for misspelled words
        """
        terms, phrases, neg_terms, neg_phrases = parse_query(query)
        excluded = self._excluded(neg_terms, neg_phrases)

        def ok(i):
            return i not in excluded and (allowed is None
                                          or allowed(self.rows[i]))

        for phrase in phrases:        # quoted words take part in ranking too
            terms += [w for w in phrase if w not in terms]

        if not terms:                 # browsing: newest first
            order = sorted(range(len(self.rows)),
                           key=lambda i: -(self.rows[i].get("id") or 0))
            return {"full": [self.rows[i] for i in order if ok(i)],
                    "partial": [], "words": [], "corrections": {},
                    "browse": True}

        scores, hits, solid = {}, {}, {}
        highlight, corrections = set(), {}
        total = max(len(self.rows), 1)
        # "point connect" should find pointconnect.mov as firmly as two words
        glued = {}
        for a, b in zip(terms, terms[1:]):
            for word in self._prefixed(a + b):
                for i, weight in self.postings[word]:
                    for term in (a, b):
                        docs = glued.setdefault(term, {})
                        docs[i] = max(docs.get(i, 0), Q_STEM * weight)
                highlight.add(word)
        for term in terms:
            expansion, corrected = self.expand(term)
            if corrected:
                corrections[term] = corrected
            best, whole = {}, set()      # whole: more than a partial-word hit
            for word, quality in expansion.items():
                for i, weight in self.postings[word]:
                    value = quality * weight
                    if value > best.get(i, 0):
                        best[i] = value
                    if quality > Q_PREFIX:
                        whole.add(i)
            for i, value in glued.get(term, {}).items():
                best[i] = max(best.get(i, 0), value)
                whole.add(i)
            if not best:
                continue
            highlight.update(expansion)
            rarity = math.log(1 + total / len(best))     # rare words count more
            for i, value in best.items():
                scores[i] = scores.get(i, 0.0) + rarity * value
                hits[i] = hits.get(i, 0) + 1
                solid[i] = solid.get(i, 0) + (i in whole)

        needles = [" " + " ".join(map(stem, p)) + " " for p in phrases]
        together = " " + " ".join(map(stem, terms)) + " "
        full, partial = [], []
        for i in scores:
            if not ok(i):
                continue
            segments = self.docs[i].segments
            if not all(any(n in s for s in segments) for n in needles):
                continue
            if len(terms) > 1 and any(together in s for s in segments):
                scores[i] *= 1.25                  # words next to each other
            (full if hits[i] == len(terms) else partial).append(i)

        def key(i):
            row = self.rows[i]
            return (-hits[i], -solid[i], -scores[i],
                    (row.get("name") or "").lower(), row["path"])

        return {"full": [self.rows[i] for i in sorted(full, key=key)],
                "partial": [self.rows[i] for i in sorted(partial, key=key)],
                "words": sorted(highlight), "corrections": corrections}
