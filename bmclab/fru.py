"""產生 FRU EEPROM 內容（16384 位元組）。BMC 靠 Board 名稱載入內建的主機板設定。"""
from __future__ import annotations

FRU_SIZE = 16384
MAC_OFFSET = 0x3F80
MAC = bytes.fromhex("525400123456")  # 52:54:00:12:34:56，網卡從這裡讀
BOARD_NAME = "E3C246D4I"
MANUFACTURER = "ASRockRack"
SERIAL = "BMCLAB0001"


def _field(text: str) -> bytes:
    """type/length 欄位：8 位元 ASCII，長度放低 6 位元。"""
    data = text.encode("ascii")
    if len(data) > 63:
        raise ValueError("FRU 欄位太長")
    return bytes([0xC0 | len(data)]) + data


def _checksum(data: bytes) -> int:
    return (-sum(data)) & 0xFF


def _area(fields: list[bytes], first: bytes) -> bytes:
    """組一個區：版本、長度（8 位元組為單位）、第一段固定內容、欄位、0xC1 結尾、補 0、checksum。"""
    body = b"\x01\x00" + first + b"".join(fields) + b"\xc1"
    total = (len(body) + 1 + 7) // 8 * 8  # 含 checksum，補到 8 的倍數
    body = body + b"\x00" * (total - len(body) - 1)
    body = body[0:1] + bytes([total // 8]) + body[2:]
    return body + bytes([_checksum(body)])


def build_fru() -> bytes:
    board = _area(
        [_field(MANUFACTURER), _field(BOARD_NAME), _field(SERIAL), _field(""), _field("")],
        b"\x00" + b"\x00\x00\x00",  # 語言（English）、製造日期（未指定）
    )
    product = _area(
        [_field(MANUFACTURER), _field(BOARD_NAME), _field(""), _field(""), _field(SERIAL),
         _field(""), _field("")],
        b"\x00",  # 語言
    )
    board_off = 8
    product_off = board_off + len(board)
    header = bytes([1, 0, 0, board_off // 8, product_off // 8, 0, 0])
    header += bytes([_checksum(header)])
    data = header + board + product
    out = bytearray(FRU_SIZE)
    out[:len(data)] = data
    out[MAC_OFFSET:MAC_OFFSET + 6] = MAC
    return bytes(out)
