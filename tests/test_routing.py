import base64
import hashlib
import unittest

import requests

from harambee_sdk import (
    HarambeeClient,
    NotPrimaryError,
    ReadError,
    submit_with_retry,
    verify_proof,
)


def single_leaf(key: str, value: str):
    kh = hashlib.sha256(key.encode()).digest()
    vh = hashlib.sha256(value.encode()).digest()
    root = hashlib.sha256(b"\x00" + kh + vh).digest()
    proof = {
        "Key": base64.b64encode(key.encode()).decode(),
        "Present": True,
        "Value": base64.b64encode(value.encode()).decode(),
        "Root": list(root),
        "LeafDepth": 0,
        "Siblings": [],
        "OccupantPath": None,
        "OccupantValue": None,
    }
    return proof, list(root)


class FakeResponse:
    def __init__(self, status_code, payload, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        return self._payload

    @property
    def text(self):
        return str(self._payload)

    def raise_for_status(self):
        if self.status_code >= 400:
            err = requests.HTTPError(f"HTTP {self.status_code}")
            err.response = self
            raise err


class FakeSession:
    """Minimal requests.Session stand-in: records calls and serves a queue."""

    def __init__(self, get_handler=None, post_handler=None):
        self.get_handler = get_handler or (lambda url, **kw: FakeResponse(404, {}))
        self.post_handler = post_handler or (lambda url, **kw: FakeResponse(200, {}))
        self.posts = []
        self.gets = []
        self.headers = {}
        self.verify = True

    def get(self, url, **kw):
        self.gets.append(url)
        return self.get_handler(url, **kw)

    def post(self, url, **kw):
        self.posts.append((url, kw.get("json")))
        return self.post_handler(url, **kw)

    def close(self):
        pass


def new_client(**kwargs):
    c = HarambeeClient("http://base")
    c.session = FakeSession(**kwargs)
    return c


class RoutingTests(unittest.TestCase):
    def test_submit_routes_to_primary_and_reuses_request_id_on_421(self):
        primary_posts = []

        def get_primary(url, **kw):
            return FakeResponse(200, {
                "primary": "n1", "primary_id": "id1",
                "primary_url": "http://primary", "isSelf": False,
            })

        def post(url, **kw):
            if url.startswith("http://base"):
                return FakeResponse(421, {
                    "error": "not_primary", "process": "p",
                    "primary": "n1", "primary_id": "id1",
                    "primary_url": "http://primary",
                    "self": "id2", "self_url": "http://base",
                })
            primary_posts.append(kw["json"])
            return FakeResponse(200, {"msg_id": "aa", "ok": True})

        c = new_client(get_handler=get_primary, post_handler=post)
        resp = c.submit("p", "set k=v", 1)
        self.assertEqual(resp["id"], "aa")
        self.assertEqual(len(primary_posts), 1)
        self.assertTrue(primary_posts[0]["request_id"])
        # The base was never posted to when /primary gave the route.
        self.assertEqual(len(c.session.posts), 1)
        self.assertTrue(c.session.posts[0][0].startswith("http://primary/api/v1/submit?async=1"))

    def test_not_primary_followed_once_with_same_request_id(self):
        primary_posts = []
        base_posts = []

        def get_404(url, **kw):
            return FakeResponse(404, {})

        def post(url, **kw):
            if url.startswith("http://base"):
                base_posts.append(kw["json"])
                return FakeResponse(421, {
                    "error": "not_primary", "process": "p",
                    "primary_url": "http://primary", "primary_id": "id1",
                    "primary": "n1", "self": "id2", "self_url": "http://base",
                })
            primary_posts.append(kw["json"])
            return FakeResponse(200, {"msg_id": "bb"})

        c = new_client(get_handler=get_404, post_handler=post)
        resp = c.submit("p", "set k=v", 1)
        self.assertEqual(resp["id"], "bb")
        self.assertEqual(len(base_posts), 1)
        self.assertEqual(len(primary_posts), 1)
        self.assertEqual(base_posts[0]["request_id"], primary_posts[0]["request_id"])

    def test_not_primary_without_url_raises_typed_error(self):
        def post(url, **kw):
            return FakeResponse(421, {
                "error": "not_primary", "process": "p",
                "primary_id": "id1", "primary": "n1",
                "primary_url": "", "self": "id2", "self_url": "http://base",
            })

        c = new_client(post_handler=post)
        with self.assertRaises(NotPrimaryError) as ctx:
            c.submit("p", "set k=v", 1)
        self.assertEqual(ctx.exception.primary_id, "id1")

    def test_mothers_who_parses_wrapper(self):
        def get(url, **kw):
            return FakeResponse(200, {
                "process": "p", "primary_id": "id1",
                "mothers": [{"address": "n1", "url": "http://n1", "is_primary": True}],
            })

        c = new_client(get_handler=get)
        mothers = c.mothers_who("p")
        self.assertEqual(len(mothers), 1)
        self.assertEqual(mothers[0]["url"], "http://n1")

    def test_submit_with_retry_never_resubmits(self):
        posts = []

        def post(url, **kw):
            posts.append(url)
            return FakeResponse(200, {"msg_id": "cc"})

        def get(url, **kw):
            if "/primary" in url:
                return FakeResponse(200, {
                    "primary_url": "http://base", "isSelf": True,
                })
            return FakeResponse(200, {"committed": False})

        c = new_client(get_handler=get, post_handler=post)
        out = submit_with_retry(c, "p", "set k=v", 1, timeout=0.05, poll_interval=0.01)
        self.assertEqual(out["id"], "cc")
        self.assertFalse(out["committed"])
        self.assertEqual(len([u for u in posts if "/api/v1/submit" in u]), 1)


class ReadTests(unittest.TestCase):
    def test_read_key_verifies_and_forwards_headers(self):
        proof, root = single_leaf("greeting", "hello")
        seen = {}

        def get(url, **kw):
            seen["url"] = url
            seen["headers"] = kw.get("headers")
            return FakeResponse(200, {
                "key": "greeting",
                "value": base64.b64encode(b"hello").decode(),
                "proof": proof,
                "root": root,
                "height": 9,
            })

        c = new_client(get_handler=get)
        out = c.read_key("app", "greeting", wallet="w", read_pass="p")
        self.assertEqual(out["value"], b"hello")
        self.assertTrue(out["present"])
        self.assertEqual(out["height"], 9)
        self.assertEqual(seen["headers"]["X-HB-Wallet"], "w")
        self.assertEqual(seen["headers"]["X-HB-ReadPass"], "p")

    def test_read_key_rejects_value_not_matching_proof(self):
        proof, root = single_leaf("greeting", "hello")

        def get(url, **kw):
            return FakeResponse(200, {
                "key": "greeting",
                "value": base64.b64encode(b"forged").decode(),
                "proof": proof,
                "root": root,
                "height": 9,
            })

        c = new_client(get_handler=get)
        with self.assertRaises(ValueError):
            c.read_key("app", "greeting")

    def test_read_key_raises_typed_error_on_429(self):
        def get(url, **kw):
            return FakeResponse(429, {"error": "rate limit"}, headers={"Retry-After": "1"})

        c = new_client(get_handler=get)
        with self.assertRaises(ReadError) as ctx:
            c.read_key("app", "greeting")
        self.assertEqual(ctx.exception.status, 429)
        self.assertEqual(ctx.exception.retry_after, 1.0)

    def test_verify_proof_rejects_tampering(self):
        proof, root = single_leaf("greeting", "hello")
        self.assertTrue(verify_proof(proof, root))
        forged = dict(proof)
        forged["Value"] = base64.b64encode(b"tampered").decode()
        self.assertFalse(verify_proof(forged, root))

    def test_registry_decodes_entries(self):
        def get(url, **kw):
            return FakeResponse(200, {
                "anchor": [1] + [0] * 31,
                "registry_root": [0] * 32,
                "entries": [{"id": "app", "module": "kv", "mothers": ["m1"], "primary": "m1"}],
            })

        c = new_client(get_handler=get)
        reg = c.registry()
        self.assertEqual(reg["entries"][0]["id"], "app")
        self.assertEqual(reg["entries"][0]["mothers"], ["m1"])


if __name__ == "__main__":
    unittest.main()
