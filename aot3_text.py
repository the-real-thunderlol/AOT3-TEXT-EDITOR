"""
AoT3 text: the .arc containers in asset/archive and the string tables inside them.

.arc layout (little endian)
    header 32 bytes:  magic 82 A4 86 91 | version 1 | header size 0x20 | 0 | entry size 0x20 | entry count | alignment 0x20 | 0
    entry  32 bytes:  name hash (8) | flags (8) | size (8) | offset (8)
    data:  every file aligned to 32 bytes, padding FF

Every file is encrypted: AES-256-CBC over the whole 16 byte blocks, leftover bytes use a byte chain
with a 19x16 table. Key, IV and table come from AOT3.exe and are shared by all archives.

String table (data1.arc = dialogue and names, data4.arc = interface text)
    header 16 bytes:  record count | string block size | 0 (8)
    records: 16, 20 or 24 bytes.  id (4) | offset (4) | ... | 24 byte records have a second offset at 12
    strings: utf-8, null terminated, in record order. offsets are relative to their own field.
"""

import struct
from pathlib import Path

from Crypto.Cipher import AES

MAGIC = bytes.fromhex("82a48691")
KEY = bytes.fromhex("67ab42c1af002eaca95a240030669bbf5756e30152a673ab9eddfb7abff6fb8a")
IV = bytes.fromhex("225ac50f559bc4078824058c03c8fff7")
TAIL = bytes.fromhex(
    "30f985be4425a4d0a521318662" "52e74d" "dd1033f5b5002141f554afa6153b99cf5d86d236ce6d28c05373e7d13c008050"
    "9db04acb10327c0854bbf5d9d39e5b65a64ed8662b31f7b1cdeb051f8c264027" "80c2e3209e3aa5c491b5ceb58c089094"
    "48ca201f9be5e6ce6d30dab71d8458daba2c3ef6fb4e3eb4275fd0530e1b96b1" "5968d0c8520fbf3910e1690356ffdd27"
    "0e1111abc12e00edce058f7c8ecd3b0b471d7576552c653c0d6c45f65e7949e0" "ee27df4b8966d721b166af9206f9e30e"
    "5bc112deefeb109eb9a230d7e1e7f549c04fc77258283df33c631c72ffe92427" "1e29e210d4bdb0bf2bb45ef139f8049b"
    "ae52b1770aec0c3766f48473e9aa614b33e03fc4467e237508bfb1198830b120" "65c3d2cdf0973e268edc659a1ca92bd3"
    "7969aca8386cf95b4897fe7195f0d581")

LANGUAGES = ["enUS", "esES", "frFR", "deDE", "koKR", "itIT", "jaJP", "zhCN", "zhHK"]
TABLES_PER_LANGUAGE = {"data1.arc": 726, "data4.arc": 8}
OFFSET_FIELDS = {16: (4,), 20: (4,), 24: (8, 12)}


def decrypt(data):
    full = len(data) // 16 * 16
    out = bytearray(AES.new(KEY, AES.MODE_CBC, IV).decrypt(data[:full]))
    previous = data[full - 16:full] if full else IV
    chain = previous[0]
    for i, byte in enumerate(data[full:]):
        out.append(byte ^ previous[i] ^ TAIL[(chain % 19) * 16 + i])
        chain = byte
    return bytes(out)


def encrypt(data):
    full = len(data) // 16 * 16
    out = bytearray(AES.new(KEY, AES.MODE_CBC, IV).encrypt(data[:full]))
    previous = out[full - 16:full] if full else IV
    chain = previous[0]
    for i, byte in enumerate(data[full:]):
        out.append(byte ^ previous[i] ^ TAIL[(chain % 19) * 16 + i])
        chain = out[-1]
    return bytes(out)


def read_arc(path):
    """[(hash, flags, raw bytes)] of every file in the archive"""
    data = Path(path).read_bytes()
    if data[:4] != MAGIC:
        raise ValueError(f"not an .arc file: {path}")
    count = struct.unpack_from("<I", data, 0x14)[0]
    entries = []
    for i in range(count):
        hash_, flags, size, offset = struct.unpack_from("<Q8sQQ", data, 0x20 + 0x20 * i)
        entries.append((hash_, flags, data[offset:offset + size]))
    return entries


def write_arc(path, entries):
    """the inverse of read_arc, byte identical for unchanged entries"""
    offset = -(-(0x20 + 0x20 * len(entries)) // 32) * 32
    table, blobs = [], []
    for hash_, flags, raw in entries:
        table.append(struct.pack("<Q8sQQ", hash_, flags, len(raw), offset))
        blobs.append(raw + b"\xff" * (-len(raw) % 32))
        offset += len(blobs[-1])
    header = MAGIC + struct.pack("<7I", 1, 0x20, 0, 0x20, len(entries), 0x20, 0)
    Path(path).write_bytes(header + b"".join(table) + b"\xff" * (-(0x20 + 0x20 * len(entries)) % 32) + b"".join(blobs))


def record_size(data):
    """size of the records of a string table, None when the data is not one"""
    if len(data) < 16:
        return None
    count, strings_size, zero = struct.unpack_from("<IIQ", data, 0)
    rest = len(data) - 16 - strings_size
    if zero or not count or rest <= 0 or rest % count:
        return None
    size = rest // count
    return size if size in OFFSET_FIELDS else None


def parse_table(data):
    """(record size, [(fixed record bytes, [strings])]). build_table rewrites the offset fields, the rest is kept as is"""
    count, block_size = struct.unpack_from("<II", data, 0)
    size = record_size(data)
    per_record = len(OFFSET_FIELDS[size])
    end = 16 + size * count
    # the string block holds exactly one string per offset field, in record order (test_format checks every table)
    texts = data[end:end + block_size].decode("utf-8").split("\0")
    return size, [(data[start:start + size], texts[i * per_record:(i + 1) * per_record])
                  for i, start in enumerate(range(16, end, size))]


def build_table(size, records):
    position = 16 + size * len(records)
    rows, strings = [], []
    for i, (fixed, texts) in enumerate(records):
        raw = bytearray(fixed)
        for field, text in zip(OFFSET_FIELDS[size], texts):
            struct.pack_into("<I", raw, field, position - (16 + size * i + field))
            strings.append(text.encode("utf-8") + b"\0")
            position += len(strings[-1])
        rows.append(bytes(raw))
    block = b"".join(strings)
    return struct.pack("<IIQ", len(records), len(block), 0) + b"".join(rows) + block


def decode_tables(entries):
    """{entry index: (record size, records)} of every string table among read_arc's entries"""
    decoded = {}
    for index, (_, _, raw) in enumerate(entries):
        data = decrypt(raw)
        if record_size(data):
            decoded[index] = parse_table(data)
    return decoded


def describe_tables(archive, decoded):
    """
    [(index, language, name, count of non-empty lines)] of the decoded tables of the archive (its file name, e.g. data1.arc).
    Names come from the directory tables (24 byte records: folder + file name, keyed by the first record id of the table they name).
    Tables past the nine language blocks are shared and listed under "common".
    """
    names = {}
    for size, records in decoded.values():
        if size == 24:
            for fixed, (_, file) in records:
                names[struct.unpack_from("<I", fixed, 0)[0]] = Path(file).stem.removesuffix("String")

    per_language = TABLES_PER_LANGUAGE.get(archive, len(decoded))
    result = []
    for index, (size, records) in decoded.items():
        block = index // per_language
        language = LANGUAGES[block] if block < len(LANGUAGES) else "common"
        first_id = struct.unpack_from("<I", records[0][0], 0)[0]
        non_empty = sum(1 for _, strings in records for text in strings if text)
        result.append((index, language, names.get(first_id, f"table_{index}"), non_empty))
    return result


def list_tables(archive_path):
    """describe_tables of an archive on disk"""
    return describe_tables(Path(archive_path).name.removesuffix(".bak"), decode_tables(read_arc(archive_path)))
