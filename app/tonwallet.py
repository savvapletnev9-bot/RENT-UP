"""Минимальная работа с кошельком TON W5 (v5r1) без сторонних библиотек:
ячейки (cells), BOC, ключи из 24 слов, адрес и подпись ton_proof.

Бот использует кошелёк ТОЛЬКО для подтверждения подключения к fragment.com.
Переводы и любые транзакции этот код подписывать не умеет — специально.
"""
import base64
import hashlib
import hmac
import struct


# ---------------- ячейки ----------------

class Cell:
    def __init__(self, bits: str = "", refs=None, exotic: bool = False, raw: bytes | None = None, nbits: int | None = None):
        # bits — строка из '0'/'1'; либо raw+nbits при разборе BOC
        if raw is not None:
            self.data, self.nbits = raw, nbits
        else:
            self.nbits = len(bits)
            self.data = _bits_to_bytes(bits)
        self.refs = list(refs or [])
        self.exotic = exotic
        self._hash = None
        self._depth = None

    def depth(self) -> int:
        if self._depth is None:
            self._depth = 0 if not self.refs else 1 + max(r.depth() for r in self.refs)
        return self._depth

    def descriptors(self) -> bytes:
        d1 = len(self.refs) + (8 if self.exotic else 0)
        d2 = self.nbits // 8 + (self.nbits + 7) // 8
        return bytes([d1, d2])

    def padded_data(self) -> bytes:
        nbytes = (self.nbits + 7) // 8
        data = bytearray(self.data[:nbytes])
        if self.nbits % 8:
            last = data[-1]
            keep = self.nbits % 8
            mask = (0xFF << (8 - keep)) & 0xFF
            last &= mask
            last |= 1 << (7 - keep)          # бит-заполнитель
            data[-1] = last
        return bytes(data)

    def hash(self) -> bytes:
        if self._hash is None:
            repr_ = self.descriptors() + self.padded_data()
            for r in self.refs:
                repr_ += struct.pack(">H", r.depth())
            for r in self.refs:
                repr_ += r.hash()
            self._hash = hashlib.sha256(repr_).digest()
        return self._hash


def _bits_to_bytes(bits: str) -> bytes:
    out = bytearray()
    for i in range(0, len(bits), 8):
        chunk = bits[i:i + 8].ljust(8, "0")
        out.append(int(chunk, 2))
    return bytes(out)


def uint_bits(v: int, n: int) -> str:
    return format(v & ((1 << n) - 1), f"0{n}b")


# ---------------- BOC ----------------

BOC_MAGIC = bytes.fromhex("b5ee9c72")


def boc_parse(data: bytes) -> Cell:
    """Разбор BOC с одним корнем."""
    if data[:4] != BOC_MAGIC:
        raise ValueError("не BOC")
    flags = data[4]
    has_idx = flags & 0x80
    has_crc = flags & 0x40
    size = flags & 0x07
    off_bytes = data[5]
    p = 6

    def rd(n):
        nonlocal p
        v = int.from_bytes(data[p:p + n], "big")
        p += n
        return v

    cells_n = rd(size)
    roots_n = rd(size)
    rd(size)              # absent
    rd(off_bytes)         # tot_cells_size
    roots = [rd(size) for _ in range(roots_n)]
    if has_idx:
        p += cells_n * off_bytes
    raw = []
    for _ in range(cells_n):
        d1, d2 = data[p], data[p + 1]
        p += 2
        nrefs = d1 & 7
        exotic = bool(d1 & 8)
        nbytes = (d2 + 1) // 2
        body = data[p:p + nbytes]
        p += nbytes
        if d2 % 2:  # неполный байт — убираем бит-заполнитель
            last = body[-1]
            trailing = (last & -last).bit_length() - 1 if last else 7
            nbits = (nbytes - 1) * 8 + (7 - trailing)
        else:
            nbits = nbytes * 8
        refs = [rd(size) for _ in range(nrefs)]
        raw.append((body, nbits, refs, exotic))
    if has_crc:
        p += 4
    cells: list[Cell | None] = [None] * cells_n
    for i in range(cells_n - 1, -1, -1):   # ссылки указывают только вперёд
        body, nbits, refs, exotic = raw[i]
        cells[i] = Cell(raw=body, nbits=nbits, refs=[cells[j] for j in refs], exotic=exotic)
    return cells[roots[0]]


def boc_serialize(root: Cell) -> bytes:
    order: list[Cell] = []
    index: dict[bytes, int] = {}

    def visit(c: Cell):
        h = c.hash()
        if h in index:
            return
        index[h] = -1
        order.append(c)
        for r in c.refs:
            visit(r)

    visit(root)
    # топологический порядок: родитель раньше детей
    order = _topo(root)
    index = {c.hash(): i for i, c in enumerate(order)}
    n = len(order)
    size = max(1, (n.bit_length() + 7) // 8)
    payload = bytearray()
    for c in order:
        payload += c.descriptors() + c.padded_data()
        for r in c.refs:
            payload += index[r.hash()].to_bytes(size, "big")
    off_bytes = max(1, (len(payload).bit_length() + 7) // 8)
    out = bytearray(BOC_MAGIC)
    out.append(size)                     # без индекса и crc
    out.append(off_bytes)
    out += n.to_bytes(size, "big") + (1).to_bytes(size, "big") + (0).to_bytes(size, "big")
    out += len(payload).to_bytes(off_bytes, "big")
    out += (0).to_bytes(size, "big")     # корень — ячейка 0
    out += payload
    return bytes(out)


def _topo(root: Cell) -> list[Cell]:
    seen, result = set(), []

    def dfs(c):
        h = c.hash()
        if h in seen:
            return
        seen.add(h)
        for r in c.refs:
            dfs(r)
        result.append(c)

    dfs(root)
    result.reverse()
    return result


# ---------------- ключи ----------------

def mnemonic_to_seed(words: list[str], password: str = "") -> bytes:
    """Как в Tonkeeper/tonweb: 32 байта приватного seed для Ed25519."""
    entropy = hmac.new(" ".join(words).encode(), password.encode(), hashlib.sha512).digest()
    seed = hashlib.pbkdf2_hmac("sha512", entropy, b"TON default seed", 100000, 64)
    return seed[:32]


def normalize_mnemonic(text: str) -> list[str]:
    words = [w.strip().lower() for w in text.replace(",", " ").split() if w.strip()]
    if len(words) != 24:
        raise ValueError(f"ожидалось 24 слова, получено {len(words)}")
    return words


# ---------------- кошелёк W5 ----------------

W5_MAINNET_WALLET_ID = (-239 ^ -(1 << 31)) & 0xFFFFFFFF    # = 2147483409


def w5_data(public_key: bytes, wallet_id: int = W5_MAINNET_WALLET_ID) -> Cell:
    bits = "1" + uint_bits(0, 32) + uint_bits(wallet_id, 32) + "".join(format(b, "08b") for b in public_key) + "0"
    return Cell(bits)


def state_init(code: Cell, data: Cell) -> Cell:
    return Cell("00110", refs=[code, data])


def address_from_friendly(addr: str) -> tuple[int, bytes]:
    raw = base64.urlsafe_b64decode(addr + "=" * (-len(addr) % 4))
    if len(raw) != 36:
        raise ValueError("неверный адрес")
    wc = raw[1] if raw[1] < 128 else raw[1] - 256
    return wc, raw[2:34]


def raw_address(wc: int, h: bytes) -> str:
    return f"{wc}:{h.hex()}"


# ---------------- ton_proof ----------------

def ton_proof_message(wc: int, addr_hash: bytes, domain: str, timestamp: int, payload: str) -> bytes:
    d = domain.encode()
    msg = (b"ton-proof-item-v2/" + struct.pack(">i", wc) + addr_hash + struct.pack("<I", len(d)) + d
           + struct.pack("<Q", timestamp) + payload.encode())
    return hashlib.sha256(b"\xff\xff" + b"ton-connect" + hashlib.sha256(msg).digest()).digest()
