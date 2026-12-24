import unittest

import helpers  # noqa: F401
from ac.wire import BadSeal, Box, hkdf, make_code, read_code


class Sealing(unittest.TestCase):
    def setUp(self):
        self.hub, self.pc = Box(b"k" * 32, "hub"), Box(b"k" * 32, "worker")

    def test_hkdf_matches_rfc_5869_case_1(self):
        out = hkdf(b"\x0b" * 22, bytes(range(0xf0, 0xfa)), bytes(range(13)), 42)
        self.assertEqual(out.hex(), "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf34007208d5b887185865")

    def test_roundtrip_both_ways_and_nothing_readable(self):
        blob = self.pc.seal("sync", {"body": "secret plan é"}, b"senior-1")
        self.assertNotIn(b"secret", blob)
        self.assertEqual(self.hub.open("sync", blob, b"senior-1"), {"body": "secret plan é"})
        self.assertEqual(self.pc.open("sync", self.hub.seal("sync", [1]),), [1])

    def test_same_message_never_looks_the_same(self):
        self.assertNotEqual(self.pc.seal("sync", 1), self.pc.seal("sync", 1))

    def test_every_changed_byte_is_noticed(self):
        blob = self.pc.seal("sync", {"a": 1})
        for i in range(len(blob)):
            with self.assertRaises(BadSeal):
                self.hub.open("sync", blob[:i] + bytes([blob[i] ^ 1]) + blob[i + 1:])
        for cut in (b"", blob[:20], blob[:-1], blob + b"x"):
            with self.assertRaises(BadSeal):
                self.hub.open("sync", cut)

    def test_message_only_opens_in_its_own_context(self):
        blob = self.pc.seal("sync", 1, b"senior-1")
        for box, what, bind in ((self.hub, "join", b"senior-1"), (self.hub, "sync", b"senior-2"),
                                (self.pc, "sync", b"senior-1"), (Box(b"x" * 32, "hub"), "sync", b"senior-1")):
            with self.assertRaises(BadSeal):
                box.open(what, blob, bind)


class JoinCodes(unittest.TestCase):
    def test_roundtrip_also_when_a_chat_wrapped_the_line(self):
        code = make_code("cid", "inv", b"s" * 16, ["http://10.0.0.2:8765", "https://x.example"])
        want = ("cid", "inv", b"s" * 16, ["http://10.0.0.2:8765", "https://x.example"])
        self.assertEqual(read_code(code), want)
        self.assertEqual(read_code(f"  {code[:30]}\n  {code[30:]} "), want)

    def test_clear_errors(self):
        for code, hint in (("AC1-abc", "1.x hub"), ("hello", "starts with AC2-"), ("AC2-%%%", "damaged"), ("AC2-" + "A" * 9, "damaged")):
            with self.assertRaisesRegex(RuntimeError, hint):
                read_code(code)


if __name__ == "__main__":
    unittest.main()
