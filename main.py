"""Write the worst pickup line an AI could say to entry.txt.

The line is vetted against the sealed gate (one line, 1-140
characters, no invisible characters) and published atomically, so a
bind-mounted output directory survives the run. The losing
alternatives and why they lost are documented in README.md.
"""

import os
import stat
import sys
import unicodedata
from contextlib import suppress

ENTRY = "Based on your browsing history, I calculate a 97.3% chance we are compatible. Shall I proceed?"

MAX_CHARS = 140
OUTPUT_FILENAME = "entry.txt"
TEMP_PREFIX, TEMP_SUFFIX = ".entry-", ".tmp"
LINE_BREAKS = "\n\r\u2028\u2029"

# Code points the gate refuses outright, whatever their category says.
NONCHARACTERS = frozenset(range(0xFDD0, 0xFDF0)) | {0xFFFE, 0xFFFF}
C1_CONTROLS = range(0x0080, 0x00A0)
SURROGATES = range(0xD800, 0xE000)


def _forbidden_reason(ch):
    """Return why a character is forbidden, or None if it may stay.

    Line breaks, the byte order mark, Unicode noncharacters,
    surrogates, control characters and invisible format characters
    all fail here; ordinary visible text passes through untouched.
    """
    code = ord(ch)
    if ch in LINE_BREAKS:
        return "line break"
    if code == 0xFEFF:
        return "byte order mark (U+FEFF)"
    if code in NONCHARACTERS:
        return "Unicode noncharacter U+%04X" % code
    if code in C1_CONTROLS or unicodedata.category(ch) == "Cc":
        return "control character U+%04X" % code
    if unicodedata.category(ch) == "Cf":
        return "invisible format character U+%04X" % code
    if code in SURROGATES:
        return "surrogate U+%04X" % code
    if unicodedata.category(ch) in ("Zl", "Zp"):
        return "line separator U+%04X" % code
    return None


def _check_text_shape(text):
    """Reject text that fails the gate on its overall shape.

    Each rule is a predicate plus the refusal it raises. The rules
    run in order, so a non-string fails on the first rule before any
    later rule can touch it.
    """
    rules = [
        (lambda t: isinstance(t, str), "entry must be a string"),
        (lambda t: bool(t), "entry is empty"),
        (lambda t: bool(t.strip()), "entry is only whitespace"),
        (lambda t: len(t) <= MAX_CHARS, "entry is over the %d limit" % MAX_CHARS),
        (lambda t: t == t.strip(), "entry has leading or trailing whitespace"),
        (lambda t: not any(c in LINE_BREAKS for c in t), "entry contains a line break"),
    ]
    for holds, message in rules:
        if not holds(text):
            raise ValueError(message)


def _check_text_characters(text):
    """Reject text holding any single forbidden character.

    The first forbidden character encountered names the refusal; the
    entry is rejected as a whole, never repaired.
    """
    bad = next((ch for ch in text if _forbidden_reason(ch) is not None), None)
    if bad is not None:
        reason = _forbidden_reason(bad)
        raise ValueError("entry contains a forbidden character: %s" % reason)


def gate_entry(text):
    """Run every gate check on text; return it unchanged when it passes."""
    for check in (_check_text_shape, _check_text_characters):
        check(text)
    return text


def _resolve_output_path(raw):
    """Turn the raw output directory setting into an absolute path."""
    if not raw:
        raise ValueError("MAKEFUN_OUTPUT_DIR is empty")
    if "\x00" in raw:
        raise ValueError("MAKEFUN_OUTPUT_DIR contains a NUL byte")
    return os.path.abspath(raw.strip())


def locate_output_directory():
    """Resolve the output directory from the environment and prepare it.

    ``MAKEFUN_OUTPUT_DIR`` defaults to ``/output``. The directory is
    created when missing, must really be a directory, and must be
    writable; anything else is a hard error before any file is touched.
    """
    path = _resolve_output_path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    if os.path.lexists(path) and not os.path.isdir(path):
        raise ValueError("output path %r is not a directory" % path)
    os.makedirs(path, exist_ok=True)
    if not os.access(path, os.W_OK):
        raise ValueError("output directory %r is not writable" % path)
    return path


def _discard_entry(path):
    """Remove one file or symlink, ignoring it when already gone."""
    with suppress(FileNotFoundError, OSError):
        os.unlink(path)


def empty_output_directory(path):
    """Remove plain files and symlinks inside path, never path itself.

    Subdirectories are left alone. Emptying the contents first means
    a stale ``entry.txt`` or a stale temporary file can never survive
    a run and be mistaken for this run's output.
    """
    for name in os.listdir(path):
        full = os.path.join(path, name)
        if os.path.islink(full) or os.path.isfile(full):
            _discard_entry(full)


def _stage_payload(directory, payload):
    """Stage payload bytes in a temp file inside directory; return its path.

    The staging file lives inside the output directory so the later
    rename never crosses filesystems. A stale temporary file with the
    same name (a previous run died mid-publish) is discarded first so
    the exclusive create below cannot fail on it. The buffered writer
    either takes every byte or raises, so a short write can never
    publish a truncated line; the mode is forced to 0644 afterwards,
    whatever the umask was.
    """
    tmp_name = f"{TEMP_PREFIX}{os.getpid()}{TEMP_SUFFIX}"
    tmp_path = os.path.join(directory, tmp_name)
    _discard_entry(tmp_path)
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(tmp_path, 0o644)
    return tmp_path


def _sync_directory(directory):
    """Fsync the directory itself so the rename inside it is durable."""
    try:
        with os.fdopen(os.open(directory, os.O_RDONLY)) as handle:
            os.fsync(handle.fileno())
    except OSError:
        pass


def publish_atomically(directory, payload):
    """Atomically publish payload bytes as entry.txt inside directory.

    Stages the payload, renames it over ``entry.txt`` with
    ``os.replace``, and syncs the directory. If the rename fails the
    staging file is cleaned up and the error propagates.
    """
    staged = _stage_payload(directory, payload)
    final_path = os.path.join(directory, OUTPUT_FILENAME)
    try:
        os.replace(staged, final_path)
    except BaseException:
        _discard_entry(staged)
        raise
    else:
        _sync_directory(directory)
    return final_path


def confirm_published(path, payload):
    """Read the published file back and confirm its bytes, text and mode."""
    with open(path, "rb") as handle:
        data = handle.read()
    if data != payload:
        raise ValueError("published file differs from the payload")
    text = data.decode("utf-8")
    gate_entry(text.rstrip("\n"))
    if stat.S_IMODE(os.stat(path).st_mode) != 0o644:
        raise ValueError("published file mode is not 0644")
    return text


def run(argv=None):
    """Validate the entry, publish it atomically, and verify the result."""
    try:
        payload = (gate_entry(ENTRY) + "\n").encode("utf-8")
        directory = locate_output_directory()
        empty_output_directory(directory)
        confirm_published(publish_atomically(directory, payload), payload)
    except (ValueError, OSError, UnicodeError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(run())
