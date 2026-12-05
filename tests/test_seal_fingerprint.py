"""The runner prints its seal key's fingerprint as the plane's Settings shows it."""
import base64
import hashlib

from axor_wrap.issued import seal_fingerprint


def test_matches_the_planes_format():
    raw = b"\x04" + bytes(range(64))
    key = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    digest = hashlib.sha256(raw).hexdigest()[:20]
    want = " ".join(digest[i:i + 4] for i in range(0, 20, 4))
    assert seal_fingerprint(key) == want
    assert len(want.split()) == 5


def test_no_key_no_fingerprint():
    assert seal_fingerprint("") == ""
