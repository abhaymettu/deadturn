"""Classifier claims C9 to C14."""

from deadturn.core import classify


def test_C9_structured_oom_beats_fail_closed_text():
    assert classify("401 Unauthorized: invalid api key", oom=True) == ("oom", True)


def test_C10_cloudflare_challenge_with_403_is_provider():
    text = "HTTP 403 Forbidden <title>Just a moment...</title> cf-ray: 8f00 Cloudflare"
    assert classify(text) == ("provider", True)


def test_C11_fail_closed_word_beats_retryable_word():
    assert classify("429 rate limit hit; your quota is exhausted") == ("quota", False)
    assert classify("connection reset, then 401 unauthorized") == ("auth", False)


def test_C12_word_at_char_5000_still_decides():
    pad = "x" * 5000
    assert classify(pad + " quota exceeded") == ("quota", False)
    assert classify(pad + " 403 cloudflare") == ("provider", True)
    assert classify(pad + " 401 unauthorized") == ("auth", False)


def test_C13_unknown_text_is_crash_retryable():
    assert classify("segmentation fault in libfoo") == ("crash", True)
    assert classify("") == ("crash", True)
    assert classify(None) == ("crash", True)


def test_C14_exit_codes_and_signals_without_text():
    assert classify(None, exit=137) == ("oom", True)
    assert classify(None, signal=9) == ("oom", True)
    assert classify(None, exit=143) == ("restart", True)
    assert classify(None, signal=15) == ("restart", True)


def test_classes_from_production_mix():
    assert classify("Error: Out of memory")[0] == "oom"
    assert classify("429 Too Many Requests")[0] == "rate_limit"
    assert classify("API Error: 529 overloaded_error")[0] == "provider"
    assert classify("You've hit your usage limit")[0] == "quota"
    assert classify("Request was aborted by the user")[0] == "cancelled"
    assert classify("model not_found: no such model")[0] == "config"
    assert classify("ECONNRESET socket hang up")[0] == "connection"
    assert classify("received SIGTERM, shutting down")[0] == "restart"


def test_C14_signal_names_join_their_class():
    assert classify(None, signal="SIGKILL") == ("oom", True)
    assert classify(None, signal="kill") == ("oom", True)
    assert classify(None, signal="SIGTERM") == ("restart", True)
    assert classify(None, signal="SIGSEGV") == ("crash", True)
