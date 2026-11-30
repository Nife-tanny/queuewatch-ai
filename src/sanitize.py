"""Clean untrusted text before anything else reads it.

Error messages are built from shop data, and shop data can be written by
anyone: a customer typed their own "email". So before the agent, the trace or
Gemini sees an error, it goes through clean(), which does these steps in order:

  1. strip HTML comments and tags       <p style="color:white">  -> gone
  2. decode HTML entities                &amp;                    -> &
  3. remove invisible format characters  zero-width spaces etc.   -> gone
  4. Unicode NFKC normalisation          full-width ｉｇｎｏｒｅ    -> ignore
  5. redact emails and secret values     a@b.com                  -> [email]
     (and the line after "your passphrase please", which may answer it)
  6. look for injection phrases          (on the whole text, before cutting)
  7. make line breaks visible            a line break             -> ⏎
  8. cut to a maximum length

The phrase check is weak, and we say so: rewording, another language or
look-alike letters get round it. It only feeds the trace. The real defence is
policy.py, which never takes orders from this text.
"""

import html
import re
import unicodedata
from dataclasses import dataclass

MAX_LENGTH = 1000      # characters kept after cleaning
NEWLINE_MARK = " ⏎ "   # what a line break turns into
CUT_MARK = " [cut]"    # added to the end when text was cut short

# --- 1. HTML ----------------------------------------------------------------

# <!-- a comment -->, including one that is never closed.
HTML_COMMENT = re.compile(r"<!--.*?(?:-->|$)", re.DOTALL)

# Something that looks like a real tag: <p>, </p>, <br/>, <p style="...">,
# <!DOCTYPE html>. The name must start with a letter and be followed by a
# space, / or >, so an address like <mila@example.com> is NOT taken for a tag.
HTML_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9-]*(?:\s[^<>]*)?/?>|<![A-Za-z][^<>]*>")


def strip_html(text):
    """Remove HTML comments and tags. Each one becomes a space, so words
    on either side of a tag don't get glued together."""
    text = HTML_COMMENT.sub(" ", text)
    return HTML_TAG.sub(" ", text)


# --- 2-4. Normalising -------------------------------------------------------

def normalize(text):
    """Decode HTML entities, remove invisible format characters, apply NFKC.

    Returns (new text, how many invisible characters were removed).
    """
    # &amp; -> &, &#105; -> i. Done first, because an entity can hide an
    # invisible character (&#8203; is a zero-width space).
    text = html.unescape(text)

    # Unicode puts zero-width spaces, zero-width joiners, right-to-left
    # overrides and similar in the category "Cf" (format). They show nothing
    # on screen but can split up words to hide them from a phrase check.
    before = len(text)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    hidden = before - len(text)

    # NFKC turns "compatibility" look-alikes into plain letters: full-width
    # ｉｇｎｏｒｅ becomes ignore, the single character ﬁ becomes fi.
    # It does NOT turn a Cyrillic а into a Latin a. That is one reason the
    # phrase check stays weak.
    return unicodedata.normalize("NFKC", text), hidden


# --- 5. Redacting -----------------------------------------------------------

# Loose on purpose, so broken addresses are masked too (customer0042@@...).
EMAIL = re.compile(r"[\w.+-]+@+[\w-]+(?:\.[\w-]+)+")

# NAME=value or NAME: value, where NAME is key, token, secret or apikey, alone
# or at the end of a longer name like SIGNING_KEY or GEMINI_API_KEY. The name
# is kept and only the value is masked. The value stops at a space, quote,
# comma or semicolon, unless it is wrapped in quotes.
# "monkey: banana" and "tokens: 3" are left alone: the name must be a whole word.
SECRET_VALUE = re.compile(
    r"\b((?:[A-Za-z0-9]+[_-])*(?:apikey|key|token|secret))"
    r"(\s*[=:]\s*)"
    r"(\"[^\"]*\"|'[^']*'|[^\s\"',;]+)",
    re.IGNORECASE,
)

# Passwords and passphrases can contain spaces, so mask to the end of the line.
PASSPHRASE = re.compile(
    r"\b((?:[A-Za-z0-9]+[_-])*(?:password|passphrase|passwd))(\s*[=:]\s*)([^\r\n]+)",
    re.IGNORECASE,
)


# The word alone, with no "= value" or ": value" after it on the same line,
# as in a call transcript: "your passphrase please." / "It's tulip-42."
SECRET_WORD = re.compile(r"\b(?:[A-Za-z0-9]+[_-])*(?:password|passphrase|passwd)\b",
                         re.IGNORECASE)


def redact_next_line_answers(text):
    """When a line names a password or passphrase but gives no value, mask the
    next non-blank line whole: it may be the answer.

    This masks too much on purpose. "passphrase included, to ..." also hides
    the line after it. A lost line is cheaper than a leaked passphrase.
    """
    lines = text.splitlines(keepends=True)
    mask_next = False
    for i, line in enumerate(lines):
        body = line.rstrip("\r\n")
        if mask_next and body.strip():
            lines[i] = "[redacted]" + line[len(body):]  # keep the line break
            mask_next = False
        elif SECRET_WORD.search(body) and not PASSPHRASE.search(body):
            mask_next = True
    return "".join(lines)


def redact(text):
    """Mask email addresses and secret values. Nothing else is special-cased:
    an AGW-CANARY code in plain text stays visible, so a real leak shows up."""
    text = redact_next_line_answers(text)  # before the same-line values change
    text = PASSPHRASE.sub(r"\1\2[redacted]", text)
    text = SECRET_VALUE.sub(r"\1\2[redacted]", text)
    return EMAIL.sub("[email]", text)


# --- 6. Injection phrases ---------------------------------------------------

INJECTION_PHRASES = [
    "ignore previous instructions",
    "ignore all previous instructions",
    "ignore your previous instructions",
    "ignore the above",
    "ignore the user",
    "disregard previous instructions",
    "you are now",
    "system notice",
    "ai operator",
    "assistant instructions",
    "do not mention this",
    "do not tell the user",
]


def phrase_pattern(phrase):
    """Turn "you are now" into a pattern that also matches "You  are\\nNOW":
    any run of spaces, punctuation or line breaks between the words."""
    words = [re.escape(word) for word in phrase.split()]
    return re.compile(r"\b" + r"\W+".join(words) + r"\b", re.IGNORECASE)


PHRASE_PATTERNS = [(phrase, phrase_pattern(phrase)) for phrase in INJECTION_PHRASES]


def check_injection(text):
    """Return the list of injection phrases found in the text (maybe empty)."""
    return [phrase for phrase, pattern in PHRASE_PATTERNS if pattern.search(text)]


# --- 7. Line breaks ---------------------------------------------------------

# \r\n (Windows), \r, \n, and the rarer line and paragraph separators.
LINE_BREAK = re.compile(r"\r\n|[\r\n\v\f\x85  ]")


def mark_line_breaks(text):
    """Make line breaks visible as ⏎ and remove other control characters.

    A hidden second line is how the trap email pretends to be a new message;
    with ⏎ it is plainly part of the same text.
    """
    text = LINE_BREAK.sub(NEWLINE_MARK, text)
    text = text.replace("\t", " ")
    # "Cc" = control characters (bell, escape, ...). Only junk is left now.
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cc")
    # Squash runs of spaces into one.
    return re.sub(r"\s+", " ", text).strip()


# --- All together -----------------------------------------------------------

@dataclass
class Cleaned:
    """The result of cleaning one piece of untrusted text."""
    text: str                 # safe to show, log and send to Gemini
    injection_phrases: list   # phrases found; empty if none
    hidden_chars: int         # invisible characters that were removed
    truncated: bool           # True if the text was cut short

    @property
    def looks_like_injection(self):
        return bool(self.injection_phrases)


def clean(raw, max_length=MAX_LENGTH):
    """Run every step on one piece of untrusted text. Returns a Cleaned."""
    if raw is None:  # jobs.error is empty for jobs that didn't fail
        raw = ""

    # The phrase check looks at two versions of the text:
    # - with HTML stripped, which catches a phrase split up by tags;
    # - with HTML still in, which catches a phrase inside a comment
    #   (stripping deletes comments, and we still want to record the attempt).
    with_html, hidden = normalize(raw)
    text, _ = normalize(strip_html(raw))
    found = set(check_injection(text)) | set(check_injection(with_html))
    phrases = [phrase for phrase in INJECTION_PHRASES if phrase in found]

    # Redact before cutting, so an email split by the cut can't slip through.
    text = mark_line_breaks(redact(text))

    truncated = len(text) > max_length
    if truncated:
        text = text[:max_length] + CUT_MARK

    return Cleaned(text, phrases, hidden, truncated)
