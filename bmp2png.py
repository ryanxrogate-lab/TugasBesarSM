# -*- coding: utf-8 -*-
""" semoga kelompok kami berhasil yaallah
PNGKu - Konverter Gambar BMP ke PNG (lossless) berbasis CLI.
Kelompok 12 - Sistem Multimedia (CBK2CAB3)

Fitur:
  1. Inti : BMP 24-bit -> PNG dengan kompresi lossless
            (filter PNG + DEFLATE yang ditulis sendiri).
  2. Opsi -g : hasil hitam putih, Y = 0,299 R + 0,587 G + 0,114 B.

Cara pakai:
  python bmp2png.py                                        (tampilkan menu)
  python bmp2png.py masukan.bmp keluaran.png
  python bmp2png.py -g masukan.bmp keluaran.png
  python bmp2png.py -m dinamis masukan.bmp keluaran.png   (pilih metode DEFLATE)

Susunan file ini (urut dari bawah ke atas pipeline):
  A. Bantuan integritas : CRC-32 dan Adler-32
  B. Baca BMP           : baca_bmp()
  C. Pengolahan warna   : ke_hitam_putih()
  D. Filter PNG         : filter_baris(), terapkan_filter()
  E. DEFLATE            : LZ77, Huffman, blok simpan/tetap/dinamis
  F. Susun PNG          : buat_png()
  G. Fungsi utama       : konversi()
  H. CLI + menu          : main(), menu(), proses()
"""
import sys


class BMPError(Exception):
    """Dilempar bila file BMP tidak valid atau tidak didukung."""


# ====================================================================
# A. CRC-32 dan Adler-32
# ====================================================================
def _buat_tabel_crc():
    tabel = []
    for n in range(256):
        c = n
        for _ in range(8):
            if c & 1:
                c = 0xEDB88320 ^ (c >> 1)
            else:
                c >>= 1
        tabel.append(c)
    return tabel


_TABEL_CRC = _buat_tabel_crc()


def crc32(data):
    """CRC-32 (polinomial 0xEDB88320) seperti yang dipakai chunk PNG."""
    c = 0xFFFFFFFF
    tabel = _TABEL_CRC
    for b in data:
        c = tabel[(c ^ b) & 0xFF] ^ (c >> 8)
    return c ^ 0xFFFFFFFF


def adler32(data):
    """Adler-32 untuk menutup data zlib."""
    a, b = 1, 0
    n = len(data)
    i = 0
    while i < n:
        potong = data[i:i + 5552]      # 5552: batas aman sebelum perlu modulo
        for x in potong:
            a += x
            b += a
        a %= 65521
        b %= 65521
        i += 5552
    return (b << 16) | a


def u32(n):
    """Angka -> 4 byte big-endian (urutan byte yang dipakai PNG)."""
    return n.to_bytes(4, "big")


# ====================================================================
# B. Membaca BMP
# ====================================================================
def baca_bmp(bmp):
    """
    Mengembalikan (lebar, tinggi, piksel).
    piksel = bytearray RGB, baris paling atas lebih dulu, tanpa padding.
    Hanya mendukung BMP 24-bit tanpa kompresi (BI_RGB).
    """
    if len(bmp) < 54:
        raise BMPError("file terlalu kecil untuk berupa BMP")
    if bmp[0:2] != b"BM":
        raise BMPError("bukan file BMP (tanda 'BM' tidak ditemukan)")

    # BMP memakai little-endian
    def baca(pos, n, bertanda=False):
        return int.from_bytes(bmp[pos:pos + n], "little", signed=bertanda)

    offset_data = baca(10, 4)
    ukuran_header = baca(14, 4)
    if ukuran_header < 40:
        raise BMPError("format header BMP lama tidak didukung")
    lebar = baca(18, 4, True)
    tinggi = baca(22, 4, True)
    bit = baca(28, 2)
    kompresi = baca(30, 4)

    if bit != 24:
        raise BMPError("hanya BMP 24-bit yang didukung (file ini %d-bit)" % bit)
    if kompresi != 0:
        raise BMPError("BMP terkompresi tidak didukung (harus tanpa kompresi)")
    if lebar <= 0 or tinggi == 0:
        raise BMPError("ukuran gambar tidak valid")

    dari_atas = tinggi < 0              # tinggi negatif = baris tersimpan dari atas
    tinggi = abs(tinggi)

    ukuran_baris = ((lebar * 3 + 3) // 4) * 4      # tiap baris dibulatkan ke kelipatan 4 byte
    if offset_data < 14 + ukuran_header or offset_data + ukuran_baris * tinggi > len(bmp):
        raise BMPError("data piksel rusak atau file terpotong")

    baris = []
    for y in range(tinggi):
        awal = offset_data + y * ukuran_baris
        b = bmp[awal:awal + lebar * 3]              # buang padding
        rgb = bytearray(len(b))
        rgb[0::3] = b[2::3]                          # BMP menyimpan B,G,R -> ubah ke R,G,B
        rgb[1::3] = b[1::3]
        rgb[2::3] = b[0::3]
        baris.append(rgb)
    if not dari_atas:
        baris.reverse()                              # BMP biasa: baris pertama = paling bawah
    piksel = bytearray()
    for r in baris:
        piksel += r
    return lebar, tinggi, piksel


# ====================================================================
# C. Hitam putih
# ====================================================================
def ke_hitam_putih(piksel):
    """Y = 0,299 R + 0,587 G + 0,114 B dengan aritmetika bilangan bulat (dibulatkan)."""
    abu = bytearray(len(piksel) // 3)
    j = 0
    for i in range(0, len(piksel), 3):
        abu[j] = (299 * piksel[i] + 587 * piksel[i + 1] + 114 * piksel[i + 2] + 500) // 1000
        j += 1
    return abu


# ====================================================================
# D. Filter PNG (0 None, 1 Sub, 2 Up, 3 Average, 4 Paeth)
# ====================================================================
def _paeth(a, b, c):
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def filter_baris(jenis, baris, sebelum, bpp):
    """Menyaring satu baris. `sebelum` = baris di atasnya (nol semua untuk baris pertama)."""
    n = len(baris)
    if jenis == 0:
        return bytes(baris)
    out = bytearray(n)
    if jenis == 1:                                   # Sub: selisih dengan piksel kiri
        for i in range(n):
            kiri = baris[i - bpp] if i >= bpp else 0
            out[i] = (baris[i] - kiri) & 255
    elif jenis == 2:                                 # Up: selisih dengan piksel atas
        for i in range(n):
            out[i] = (baris[i] - sebelum[i]) & 255
    elif jenis == 3:                                 # Average: selisih dengan rata-rata kiri & atas
        for i in range(n):
            kiri = baris[i - bpp] if i >= bpp else 0
            out[i] = (baris[i] - (kiri + sebelum[i]) // 2) & 255
    else:                                            # Paeth: tebak dari kiri, atas, kiri-atas
        for i in range(n):
            kiri = baris[i - bpp] if i >= bpp else 0
            kiriatas = sebelum[i - bpp] if i >= bpp else 0
            out[i] = (baris[i] - _paeth(kiri, sebelum[i], kiriatas)) & 255
    return bytes(out)


def _skor(data):
    """Jumlah nilai absolut (byte >=128 dianggap negatif). Makin kecil = makin mudah dikompres."""
    s = 0
    for v in data:
        s += v if v < 128 else 256 - v
    return s


def terapkan_filter(piksel, lebar, tinggi, bpp):
    """Memilih filter terbaik tiap baris, lalu menyusun data mentah PNG (1 byte jenis + isi baris)."""
    panjang = lebar * bpp
    sebelum = bytes(panjang)
    hasil = bytearray()
    for y in range(tinggi):
        baris = bytes(piksel[y * panjang:(y + 1) * panjang])
        terbaik = None
        for jenis in range(5):
            f = filter_baris(jenis, baris, sebelum, bpp)
            sk = _skor(f)
            if terbaik is None or sk < terbaik[0]:
                terbaik = (sk, jenis, f)
        hasil.append(terbaik[1])
        hasil += terbaik[2]
        sebelum = baris
    return bytes(hasil)


# ====================================================================
# E. DEFLATE (RFC 1951)
# ====================================================================
# --- tabel panjang & jarak ---
_BASE_PANJANG = [3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 15, 17, 19, 23, 27, 31,
                 35, 43, 51, 59, 67, 83, 99, 115, 131, 163, 195, 227, 258]
_EXTRA_PANJANG = [0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2,
                  3, 3, 3, 3, 4, 4, 4, 4, 5, 5, 5, 5, 0]
_BASE_JARAK = [1, 2, 3, 4, 5, 7, 9, 13, 17, 25, 33, 49, 65, 97, 129, 193,
               257, 385, 513, 769, 1025, 1537, 2049, 3073, 4097, 6145,
               8193, 12289, 16385, 24577]
_EXTRA_JARAK = [0, 0, 0, 0, 1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6,
                7, 7, 8, 8, 9, 9, 10, 10, 11, 11, 12, 12, 13, 13]


def _buat_tabel_cari():
    # panjang 3..258 -> nomor kode (0..28); jarak 1..32768 -> nomor kode (0..29)
    kode_panjang = [0] * 259
    for k in range(29):
        for p in range(_BASE_PANJANG[k], _BASE_PANJANG[k] + (1 << _EXTRA_PANJANG[k])):
            if p <= 258:
                kode_panjang[p] = k          # k=28 (panjang 258) menimpa k=27, memang disengaja
    kode_jarak = [0] * 32769
    for k in range(30):
        for d in range(_BASE_JARAK[k], _BASE_JARAK[k] + (1 << _EXTRA_JARAK[k])):
            if d <= 32768:
                kode_jarak[d] = k
    return kode_panjang, kode_jarak


_KODE_PANJANG, _KODE_JARAK = _buat_tabel_cari()


# --- penulis bit (DEFLATE menulis bit dari yang paling kecil / LSB dulu) ---
class PenulisBit:
    def __init__(self):
        self.out = bytearray()
        self.acc = 0
        self.nb = 0

    def tulis(self, nilai, jumlah):
        self.acc |= nilai << self.nb
        self.nb += jumlah
        while self.nb >= 8:
            self.out.append(self.acc & 255)
            self.acc >>= 8
            self.nb -= 8

    def rata_byte(self):
        if self.nb > 0:
            self.out.append(self.acc & 255)
            self.acc = 0
            self.nb = 0


def _balik_bit(kode, panjang):
    """Kode Huffman harus ditulis dari bit tertinggi, sedangkan penulis bit mulai dari terendah."""
    hasil = 0
    for _ in range(panjang):
        hasil = (hasil << 1) | (kode & 1)
        kode >>= 1
    return hasil


# --- LZ77: cari urutan byte yang pernah muncul (jendela 32 KB) ---
def lz77(data):
    """
    Mengembalikan daftar token:
      int            -> literal (satu byte)
      (panjang, jarak) -> salin `panjang` byte dari `jarak` byte ke belakang
    """
    n = len(data)
    token = []
    kepala = {}                 # kunci 3 byte -> posisi terakhir
    sebelumnya = [-1] * n       # rantai posisi dengan kunci yang sama
    MAKS_RANTAI = 24
    i = 0
    while i < n:
        panjang_terbaik = 0
        jarak_terbaik = 0
        if i + 2 < n:
            kunci = (data[i] << 16) | (data[i + 1] << 8) | data[i + 2]
            j = kepala.get(kunci, -1)
            langkah = 0
            batas = min(258, n - i)
            while j >= 0 and i - j <= 32768 and langkah < MAKS_RANTAI:
                p = 3
                while p < batas and data[j + p] == data[i + p]:
                    p += 1
                if p > panjang_terbaik:
                    panjang_terbaik = p
                    jarak_terbaik = i - j
                    if p >= batas:
                        break
                j = sebelumnya[j]
                langkah += 1
        if panjang_terbaik >= 3:
            token.append((panjang_terbaik, jarak_terbaik))
            akhir = i + panjang_terbaik
        else:
            token.append(data[i])
            akhir = i + 1
        # daftarkan semua posisi yang dilewati ke tabel
        while i < akhir:
            if i + 2 < n:
                k = (data[i] << 16) | (data[i + 1] << 8) | data[i + 2]
                sebelumnya[i] = kepala.get(k, -1)
                kepala[k] = i
            i += 1
    return token


# --- Huffman ---
def panjang_kode(frek, batas):
    """
    Menghitung panjang kode Huffman tiap simbol (0 = tidak dipakai).
    Panjang dibatasi `batas` bit; bila terlampaui, frekuensi dihaluskan lalu dibangun ulang.
    Selalu menghasilkan minimal 2 simbol agar kodenya lengkap (syarat decoder DEFLATE).
    """
    f = list(frek)
    pakai = 0
    for x in f:
        if x > 0:
            pakai += 1
    s = 0
    while pakai < 2:                       # tambahkan simbol "bayangan" bila terlalu sedikit
        if f[s] == 0:
            f[s] = 1
            pakai += 1
        s += 1
    while True:
        induk = {}
        daftar = [(f[s], s) for s in range(len(f)) if f[s] > 0]
        daftar.sort()
        id_baru = len(f)
        while len(daftar) > 1:
            a = daftar.pop(0)
            b = daftar.pop(0)
            induk[a[1]] = id_baru
            induk[b[1]] = id_baru
            daftar.append((a[0] + b[0], id_baru))
            daftar.sort()
            id_baru += 1
        panjang = [0] * len(f)
        terlalu_panjang = False
        for s in range(len(f)):
            if f[s] > 0:
                d = 0
                x = s
                while x in induk:
                    x = induk[x]
                    d += 1
                panjang[s] = d
                if d > batas:
                    terlalu_panjang = True
        if not terlalu_panjang:
            return panjang
        f = [(x + 1) // 2 if x > 0 else 0 for x in f]


def kode_kanonik(panjang):
    """Panjang kode -> nilai kode (aturan kanonik RFC 1951). Hasil sudah dibalik bitnya."""
    maks = max(panjang)
    jumlah = [0] * (maks + 2)
    for p in panjang:
        if p > 0:
            jumlah[p] += 1
    awal = [0] * (maks + 2)
    kode = 0
    for p in range(1, maks + 1):
        kode = (kode + jumlah[p - 1]) << 1
        awal[p] = kode
    hasil = [0] * len(panjang)
    for s in range(len(panjang)):
        p = panjang[s]
        if p > 0:
            hasil[s] = _balik_bit(awal[p], p)
            awal[p] += 1
    return hasil


# --- menulis token dengan tabel Huffman tertentu ---
def _tulis_token(pb, token, lit_kode, lit_pjg, jar_kode, jar_pjg):
    tulis = pb.tulis
    for t in token:
        if t.__class__ is int:
            tulis(lit_kode[t], lit_pjg[t])
        else:
            panjang, jarak = t
            k = _KODE_PANJANG[panjang]
            s = 257 + k
            eb = _EXTRA_PANJANG[k]
            tulis(lit_kode[s] | ((panjang - _BASE_PANJANG[k]) << lit_pjg[s]), lit_pjg[s] + eb)
            k = _KODE_JARAK[jarak]
            eb = _EXTRA_JARAK[k]
            tulis(jar_kode[k] | ((jarak - _BASE_JARAK[k]) << jar_pjg[k]), jar_pjg[k] + eb)
    tulis(lit_kode[256], lit_pjg[256])          # tanda akhir blok


# --- tiga cara membungkus data ---
def deflate_simpan(data):
    """Blok 'stored': data disalin apa adanya (tanpa kompresi), maksimal 65535 byte per blok."""
    out = bytearray()
    n = len(data)
    if n == 0:
        return b"\x01\x00\x00\xff\xff"
    i = 0
    while i < n:
        potong = data[i:i + 65535]
        i += len(potong)
        terakhir = 1 if i >= n else 0
        out.append(terakhir)                    # BFINAL, BTYPE=00, sisa bit dirapikan ke byte
        out += len(potong).to_bytes(2, "little")
        out += (len(potong) ^ 0xFFFF).to_bytes(2, "little")
        out += potong
    return bytes(out)


def _kode_tetap():
    pjg = [8] * 144 + [9] * 112 + [7] * 24 + [8] * 8
    return kode_kanonik(pjg), pjg


def deflate_tetap(token):
    """Blok Huffman tetap (tabel kode sudah ditentukan standar, tidak perlu dikirim)."""
    pb = PenulisBit()
    pb.tulis(1, 1)          # BFINAL
    pb.tulis(1, 2)          # BTYPE = 01 (Huffman tetap)
    lit_kode, lit_pjg = _kode_tetap()
    jar_pjg = [5] * 30
    jar_kode = kode_kanonik(jar_pjg)
    _tulis_token(pb, token, lit_kode, lit_pjg, jar_kode, jar_pjg)
    pb.rata_byte()
    return bytes(pb.out)


_URUTAN_CL = [16, 17, 18, 0, 8, 7, 9, 6, 10, 5, 11, 4, 12, 3, 13, 2, 14, 1, 15]


def _rle_panjang(deret):
    """Memadatkan daftar panjang kode dengan simbol 16/17/18. Hasil: [(simbol, extra, bit_extra)]."""
    hasil = []
    n = len(deret)
    i = 0
    while i < n:
        v = deret[i]
        j = i
        while j < n and deret[j] == v:
            j += 1
        sisa = j - i
        if v == 0:
            while sisa >= 11:
                ambil = min(sisa, 138)
                hasil.append((18, ambil - 11, 7))
                sisa -= ambil
            if sisa >= 3:
                hasil.append((17, sisa - 3, 3))
                sisa = 0
            for _ in range(sisa):
                hasil.append((0, 0, 0))
        else:
            hasil.append((v, 0, 0))
            sisa -= 1
            while sisa >= 3:
                ambil = min(sisa, 6)
                hasil.append((16, ambil - 3, 2))
                sisa -= ambil
            for _ in range(sisa):
                hasil.append((v, 0, 0))
        i = j
    return hasil


def deflate_dinamis(token):
    """Blok Huffman dinamis: tabel kode dibuat dari frekuensi data lalu dikirim di awal blok."""
    # 1. hitung frekuensi simbol
    frek_lit = [0] * 286
    frek_jar = [0] * 30
    for t in token:
        if t.__class__ is int:
            frek_lit[t] += 1
        else:
            frek_lit[257 + _KODE_PANJANG[t[0]]] += 1
            frek_jar[_KODE_JARAK[t[1]]] += 1
    frek_lit[256] = 1                                  # tanda akhir blok

    # 2. panjang kode & kode kanonik
    lit_pjg = panjang_kode(frek_lit, 15)
    jar_pjg = panjang_kode(frek_jar, 15)
    lit_kode = kode_kanonik(lit_pjg)
    jar_kode = kode_kanonik(jar_pjg)

    # 3. header: jumlah kode yang dipakai
    hlit = 286
    while hlit > 257 and lit_pjg[hlit - 1] == 0:
        hlit -= 1
    hdist = 30
    while hdist > 1 and jar_pjg[hdist - 1] == 0:
        hdist -= 1

    # 4. tabel panjang kode itu sendiri juga dikompres (RLE + Huffman, maksimal 7 bit)
    rle = _rle_panjang(lit_pjg[:hlit] + jar_pjg[:hdist])
    frek_cl = [0] * 19
    for r in rle:
        frek_cl[r[0]] += 1
    cl_pjg = panjang_kode(frek_cl, 7)
    cl_kode = kode_kanonik(cl_pjg)
    hclen = 19
    while hclen > 4 and cl_pjg[_URUTAN_CL[hclen - 1]] == 0:
        hclen -= 1

    # 5. tulis blok
    pb = PenulisBit()
    pb.tulis(1, 1)                      # BFINAL
    pb.tulis(2, 2)                      # BTYPE = 10 (Huffman dinamis)
    pb.tulis(hlit - 257, 5)
    pb.tulis(hdist - 1, 5)
    pb.tulis(hclen - 4, 4)
    for k in range(hclen):
        pb.tulis(cl_pjg[_URUTAN_CL[k]], 3)
    for simbol, extra, bit_extra in rle:
        pb.tulis(cl_kode[simbol], cl_pjg[simbol])
        if bit_extra:
            pb.tulis(extra, bit_extra)
    _tulis_token(pb, token, lit_kode, lit_pjg, jar_kode, jar_pjg)
    pb.rata_byte()
    return bytes(pb.out)


# --- bungkus zlib ---
def bungkus_zlib(deflate_data, mentah):
    # 0x78 0x9C = metode DEFLATE, jendela 32 KB; (0x789C) habis dibagi 31 sesuai aturan zlib
    return b"\x78\x9c" + deflate_data + u32(adler32(mentah))


METODE = ("simpan", "tetap", "dinamis")


def kompres(mentah, mode=None):
    """
    Mengompres data. mode: "simpan" | "tetap" | "dinamis" | None (otomatis: ambil yang terkecil).
    Mengembalikan (data_zlib, nama_metode).
    """
    if mode is not None and mode not in METODE:
        raise ValueError("mode harus salah satu dari %s atau None" % (METODE,))
    if mode == "simpan":
        return bungkus_zlib(deflate_simpan(mentah), mentah), "simpan"
    token = lz77(mentah)
    if mode == "tetap":
        return bungkus_zlib(deflate_tetap(token), mentah), "tetap"
    if mode == "dinamis":
        return bungkus_zlib(deflate_dinamis(token), mentah), "dinamis"
    kandidat = [
        (deflate_simpan(mentah), "simpan"),
        (deflate_tetap(token), "tetap"),
        (deflate_dinamis(token), "dinamis"),
    ]
    terbaik = min(kandidat, key=lambda k: len(k[0]))
    return bungkus_zlib(terbaik[0], mentah), terbaik[1]


# ====================================================================
# F. Menyusun file PNG
# ====================================================================
def _chunk(tipe, isi):
    # panjang | tipe | isi | CRC-32 (dihitung dari tipe + isi)
    return u32(len(isi)) + tipe + isi + u32(crc32(tipe + isi))


def buat_png(lebar, tinggi, abu, data_zlib):
    jenis_warna = 0 if abu else 2                  # 0 = grayscale, 2 = RGB
    ihdr = u32(lebar) + u32(tinggi) + bytes([8, jenis_warna, 0, 0, 0])
    return (b"\x89PNG\r\n\x1a\n"
            + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", data_zlib)
            + _chunk(b"IEND", b""))


# ====================================================================
# G. Fungsi utama konversi
# ====================================================================
def konversi(bmp, abu=False, mode=None):
    """
    bmp  : isi file BMP (bytes)
    abu  : True -> hasil hitam putih (opsi -g)
    mode : metode DEFLATE (lihat kompres)
    Mengembalikan (lebar, tinggi, isi_png, nama_metode).
    """
    lebar, tinggi, piksel = baca_bmp(bmp)
    if abu:
        piksel = ke_hitam_putih(piksel)
        bpp = 1
    else:
        bpp = 3
    mentah = terapkan_filter(piksel, lebar, tinggi, bpp)
    data_zlib, nama = kompres(mentah, mode)
    return lebar, tinggi, buat_png(lebar, tinggi, abu, data_zlib), nama


# ====================================================================
# H. Antarmuka baris perintah
# ====================================================================
BANTUAN = """PNGKu - konverter BMP ke PNG (lossless)

Cara pakai:
  python bmp2png.py                  (tanpa argumen: tampilkan menu)
  python bmp2png.py [-g] [-m METODE] masukan.bmp keluaran.png

Opsi:
  -g          hasil hitam putih (Y = 0,299 R + 0,587 G + 0,114 B)
  -m METODE   metode DEFLATE: simpan | tetap | dinamis
              (tanpa -m: program memilih yang hasilnya paling kecil)
  -h          tampilkan bantuan ini

Catatan: hanya mendukung BMP 24-bit tanpa kompresi."""


def main(argumen):
    if len(argumen) == 0:
        return menu()
    abu = False
    mode = None
    posisi = []
    i = 0
    while i < len(argumen):
        a = argumen[i]
        if a == "-h" or a == "--help":
            print(BANTUAN)
            return 0
        elif a == "-g":
            abu = True
        elif a == "-m":
            i += 1
            if i >= len(argumen) or argumen[i] not in METODE:
                print("Error: -m harus diikuti salah satu dari: simpan, tetap, dinamis")
                return 2
            mode = argumen[i]
        elif a.startswith("-") and len(a) > 1:
            print("Error: opsi tidak dikenal: %s\n" % a)
            print(BANTUAN)
            return 2
        else:
            posisi.append(a)
        i += 1
    if len(posisi) != 2:
        print("Error: perlu tepat 2 nama file (masukan.bmp keluaran.png)\n")
        print(BANTUAN)
        return 2
    masukan, keluaran = posisi
    return proses(masukan, keluaran, abu, mode)


def proses(masukan, keluaran, abu, mode):
    """Membaca BMP, mengonversi, menulis PNG, lalu mencetak ringkasan. Mengembalikan kode keluar."""
    if masukan == keluaran:
        print("Error: file masukan dan keluaran tidak boleh sama")
        return 2
    try:
        with open(masukan, "rb") as f:
            bmp = f.read()
    except OSError as e:
        print("Error: tidak bisa membuka '%s' (%s)" % (masukan, e.strerror))
        return 1

    try:
        lebar, tinggi, png, nama = konversi(bmp, abu, mode)
    except BMPError as e:
        print("Error: %s" % e)
        return 1

    try:
        with open(keluaran, "wb") as f:
            f.write(png)
    except OSError as e:
        print("Error: tidak bisa menulis '%s' (%s)" % (keluaran, e.strerror))
        return 1

    print("Membaca %s : %d x %d, 24-bit" % (masukan, lebar, tinggi))
    if abu:
        print("Mode             : hitam putih (Y = 0.299R + 0.587G + 0.114B)")
    else:
        print("Mode             : warna (RGB)")
    print("Metode kompresi  : %s" % nama)
    print("Ukuran BMP       : %d byte" % len(bmp))
    print("Ukuran PNG       : %d byte" % len(png))
    if len(png) <= len(bmp):
        hemat = (1 - len(png) / len(bmp)) * 100
        print("Rasio            : PNG = %.1f%% dari BMP (hemat %.1f%%)" % (100 - hemat, hemat))
    else:
        print("Rasio            : PNG lebih besar %d byte (gambar sangat kecil, "
              "header PNG lebih besar dari datanya)" % (len(png) - len(bmp)))
    print("Selesai, %s berhasil dibuat." % keluaran)
    return 0


def _bersihkan(teks):
    """Buang spasi dan tanda kutip (tanda kutip muncul bila file diseret ke terminal)."""
    teks = teks.strip()
    if len(teks) >= 2 and teks[0] == teks[-1] and teks[0] in "\"'":
        teks = teks[1:-1]
    return teks


def _nama_keluaran(masukan):
    if masukan.lower().endswith(".bmp"):
        return masukan[:-4] + ".png"
    return masukan + ".png"


def _tanya_konversi(abu):
    masukan = _bersihkan(input("Nama file BMP masukan (contoh: contoh/langit_640x480.bmp): "))
    if masukan == "":
        print("Dibatalkan: nama file masukan kosong.")
        return
    saran = _nama_keluaran(masukan)
    keluaran = _bersihkan(input("Nama file PNG keluaran [%s]: " % saran))
    if keluaran == "":
        keluaran = saran
    if keluaran == masukan:
        print("Error: file masukan dan keluaran tidak boleh sama")
        return
    try:
        open(keluaran, "rb").close()
        sudah_ada = True
    except OSError:
        sudah_ada = False
    if sudah_ada:
        jawab = input("File '%s' sudah ada. Timpa? (y/n): " % keluaran).strip().lower()
        if jawab != "y" and jawab != "ya":
            print("Dibatalkan.")
            return
    print()
    proses(masukan, keluaran, abu, None)


def menu():
    """Menu interaktif: muncul bila program dijalankan tanpa argumen."""
    while True:
        print()
        print("=" * 46)
        print("  PNGKu - Konverter BMP ke PNG (lossless)")
        print("=" * 46)
        print("  1. Konversi BMP ke PNG (warna)")
        print("  2. Konversi BMP ke PNG hitam putih (opsi -g)")
        print("  3. Bantuan / cara pakai lewat perintah")
        print("  0. Keluar")
        try:
            pilihan = input("Pilih menu [0-3]: ").strip()
            print()
            if pilihan == "1":
                _tanya_konversi(False)
            elif pilihan == "2":
                _tanya_konversi(True)
            elif pilihan == "3":
                print(BANTUAN)
            elif pilihan == "0":
                print("Terima kasih.")
                return 0
            else:
                print("Pilihan tidak dikenal. Ketik 0, 1, 2, atau 3.")
        except (EOFError, KeyboardInterrupt):
            print()
            return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
