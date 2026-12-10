import unittest

from bmclab.fru import FRU_SIZE, build_fru


def _fields(area: bytes, pos: int, count: int):
    out = []
    for _ in range(count):
        tl = area[pos]
        assert tl >> 6 == 3, "要 8 位元 ASCII 型態"
        n = tl & 0x3F
        out.append(area[pos + 1:pos + 1 + n].decode("ascii"))
        pos += 1 + n
    return out, pos


def parse(fru: bytes):
    """獨立的 FRU 解析器（IPMI Platform Management FRU 規格）。"""
    hdr = fru[:8]
    assert hdr[0] == 1 and sum(hdr) % 256 == 0, "共同標頭版本或 checksum 錯"
    res = {}
    b = hdr[3] * 8
    blen = fru[b + 1] * 8
    barea = fru[b:b + blen]
    assert barea[0] == 1 and sum(barea) % 256 == 0, "Board 區 checksum 錯"
    f, pos = _fields(barea, 6, 5)
    assert barea[pos] == 0xC1
    res["board"] = dict(zip(("mfg", "name", "serial", "part", "fileid"), f))
    p = hdr[4] * 8
    plen = fru[p + 1] * 8
    parea = fru[p:p + plen]
    assert parea[0] == 1 and sum(parea) % 256 == 0, "Product 區 checksum 錯"
    f, pos = _fields(parea, 3, 7)
    assert parea[pos] == 0xC1
    res["product"] = dict(zip(("mfg", "name", "part", "ver", "serial", "asset", "fileid"), f))
    res["ranges"] = ((b, b + blen), (p, p + plen))
    return res


class FruTest(unittest.TestCase):
    def setUp(self):
        self.fru = build_fru()

    def test_大小是16384(self):
        self.assertEqual(len(self.fru), FRU_SIZE)
        self.assertEqual(FRU_SIZE, 16384)

    def test_解析回來的Board和Product(self):
        r = parse(self.fru)
        self.assertEqual(r["board"]["name"], "E3C246D4I")
        self.assertEqual(r["board"]["mfg"], "ASRockRack")
        self.assertEqual(r["board"]["serial"], "BMCLAB0001")
        self.assertEqual(r["product"]["name"], "E3C246D4I")
        self.assertEqual(r["product"]["mfg"], "ASRockRack")
        self.assertEqual(r["product"]["serial"], "BMCLAB0001")

    def test_每區checksum為零(self):
        self.assertEqual(sum(self.fru[:8]) % 256, 0)
        for a, b in parse(self.fru)["ranges"]:
            self.assertEqual(sum(self.fru[a:b]) % 256, 0)

    def test_區的長度是8的倍數且不重疊(self):
        (b0, b1), (p0, p1) = parse(self.fru)["ranges"]
        self.assertEqual((b1 - b0) % 8, 0)
        self.assertEqual((p1 - p0) % 8, 0)
        self.assertLessEqual(b1, p0)

    def test_MAC在0x3f80(self):
        self.assertEqual(self.fru[0x3F80:0x3F86], bytes.fromhex("525400123456"))

    def test_其餘填0(self):
        end = parse(self.fru)["ranges"][1][1]
        self.assertEqual(self.fru[end:0x3F80], b"\x00" * (0x3F80 - end))
        self.assertEqual(self.fru[0x3F86:], b"\x00" * (FRU_SIZE - 0x3F86))


if __name__ == "__main__":
    unittest.main()
