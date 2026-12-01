"""Calcola i terreni idonei per ogni cella della griglia (seeds/grid_eligibility.csv).

Input:
  - CORINE Land Cover 2018, raster a 100 m (U2018_CLC2018_V2020_20u1.tif, con accanto il file
    .tif.vat.dbf che traduce il valore del pixel nel codice di categoria);
  - Natura 2000, shapefile dei siti protetti (Natura2000_end2024_epsg3035.shp);
  - confini provinciali ISTAT (stessa cartella estratta usata da build_grid.py);
  - la griglia, seeds/grid_points.csv.

Metodo, in breve:
  1. il raster CORINE e' una tabella di pixel da 100 m (1 pixel = 1 ettaro = 0,01 km2) in
     proiezione ETRS89-LAEA (EPSG:3035), con misure in metri; si legge a strisce di righe;
  2. i confini ISTAT e i siti Natura 2000 italiani, che sono contorni, vengono "colorati" sulla
     stessa trama di pixel (un pixel e' dentro se il suo centro cade nel contorno);
  3. per ogni pixel italiano si calcola la cella della griglia a cui appartiene: il centro del pixel
     diventa latitudine e longitudine e si arrotonda al multiplo di 0,25 gradi piu' vicino;
  4. se e' indicata la cartella del modello di elevazione (--dem), per ogni pixel italiano si legge
     la pendenza del terreno, calcolata dalle quote Copernicus DEM a 30 m;
  5. un pixel e' idoneo se e' in Italia, la sua categoria e' ammessa, non e' in un sito protetto,
     la pendenza non supera la soglia della tecnologia e, per l'eolico, non e' a meno di 1 km da
     superfici artificiali;
  6. i pixel si contano per cella: pixel / 100 = km2, km2 / superficie della cella = quota.

I criteri (categorie ammesse, distanza, pendenza massima) sono le costanti PV_CODES, WIND_CODES,
URBAN_CODES, WIND_BUFFER_M, PV_MAX_SLOPE_DEG e WIND_MAX_SLOPE_DEG qui sotto. Il file prodotto ha
una riga per cella di grid_points.csv. Senza --dem la pendenza non viene applicata.

Uso:
  python scripts/build_eligibility.py --corine <U2018_CLC2018_V2020_20u1.tif> \\
      --natura <Natura2000_end2024_epsg3035.shp> --istat <cartella ISTAT estratta> \\
      [--dem <cartella con le tessere Copernicus DEM 30 m>] \\
      [--grid seeds/grid_points.csv] [--output seeds/grid_eligibility.csv] [--cells ID,ID]
"""
import argparse
import csv
import math
import re
import struct
import sys
import time
import zlib
from collections import OrderedDict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_grid import read_dbf, read_shp, utm32n_to_lonlat  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

# --- criteri di idoneita' (codici CORINE a tre cifre) -----------------------------------------
# fotovoltaico a terra: industriale, cave, discariche, seminativi non irrigui, pascoli, colture
# miste, aree agricole con vegetazione naturale, agroforestali, praterie, rocce nude, vegetazione rada
PV_CODES = {121, 131, 132, 211, 231, 241, 242, 243, 244, 321, 332, 333}
# eolico: tutta l'agricoltura (anche irrigua e colture permanenti), pascoli, praterie, brughiere,
# macchia, arbusteti, rocce nude, vegetazione rada; esclusi boschi, urbano, industriale, acque
WIND_CODES = {211, 212, 213, 221, 222, 223, 231, 241, 242, 243, 244,
              321, 322, 323, 324, 332, 333}
# superfici artificiali: per l'eolico si esclude chi dista meno di WIND_BUFFER_M da una di queste
URBAN_CODES = {111, 112, 121, 122, 123, 124}
WIND_BUFFER_M = 1000.0
# pendenza massima del terreno, in gradi (valori provvisori, da motivare con una fonte)
PV_MAX_SLOPE_DEG = 5.0
WIND_MAX_SLOPE_DEG = 20.0

# --- griglia e raster --------------------------------------------------------------------------
STEP = 0.25  # passo della griglia, in gradi
PIXEL_KM2 = 0.01  # un pixel di 100 m x 100 m
STRIP_ROWS = 512  # righe di raster elaborate per volta (multiplo del lato delle tessere, 128)
OUT_FIELDS = ["grid_id", "cell_area_km2", "land_km2", "protected_km2", "pv_eligible_km2",
              "pv_eligible_fraction", "wind_eligible_km2", "wind_eligible_fraction", "mean_slope_deg"]

# --- proiezione ETRS89-LAEA (EPSG:3035): Lambert azimutale equivalente su ellissoide GRS80 ------
_A = 6378137.0
_F = 1 / 298.257222101
_E2 = 2 * _F - _F * _F
_E = math.sqrt(_E2)
_LAT0 = math.radians(52.0)
_LON0 = math.radians(10.0)
_FE, _FN = 4321000.0, 3210000.0


def _q(phi):
    s = np.sin(phi)
    return (1 - _E2) * (s / (1 - _E2 * s * s) - (1 / (2 * _E)) * np.log((1 - _E * s) / (1 + _E * s)))


_QP = float(_q(math.pi / 2))
_B1 = math.asin(float(_q(_LAT0)) / _QP)
_RQ = _A * math.sqrt(_QP / 2)
_D = _A * (math.cos(_LAT0) / math.sqrt(1 - _E2 * math.sin(_LAT0) ** 2)) / (_RQ * math.cos(_B1))


def laea_forward(lat, lon):
    """Latitudine e longitudine in gradi -> x, y in metri (EPSG:3035)."""
    phi, dl = np.radians(lat), np.radians(lon) - _LON0
    beta = np.arcsin(_q(phi) / _QP)
    b = _RQ * np.sqrt(2 / (1 + math.sin(_B1) * np.sin(beta) + math.cos(_B1) * np.cos(beta) * np.cos(dl)))
    x = _FE + b * _D * np.cos(beta) * np.sin(dl)
    y = _FN + (b / _D) * (math.cos(_B1) * np.sin(beta) - math.sin(_B1) * np.cos(beta) * np.cos(dl))
    return x, y


def laea_inverse(x, y):
    """x, y in metri (EPSG:3035) -> latitudine e longitudine in gradi."""
    dx, dy = x - _FE, y - _FN
    rho = np.sqrt((dx / _D) ** 2 + (_D * dy) ** 2)
    ce = 2 * np.arcsin(rho / (2 * _RQ))
    beta = np.arcsin(np.cos(ce) * math.sin(_B1) + _D * dy * np.sin(ce) * math.cos(_B1) / rho)
    lon = _LON0 + np.arctan2(
        dx * np.sin(ce),
        _D * rho * math.cos(_B1) * np.cos(ce) - _D * _D * dy * math.sin(_B1) * np.sin(ce),
    )
    e4, e6 = _E2 ** 2, _E2 ** 3
    lat = (beta + (_E2 / 3 + 31 * e4 / 180 + 517 * e6 / 5040) * np.sin(2 * beta)
           + (23 * e4 / 360 + 251 * e6 / 3780) * np.sin(4 * beta)
           + (761 * e6 / 45360) * np.sin(6 * beta))
    return np.degrees(lat), np.degrees(lon)


def check_projection():
    """Controlli di coerenza: l'origine della proiezione e un andata e ritorno su punti d'Italia."""
    x, y = laea_forward(np.array([52.0]), np.array([10.0]))
    assert abs(x[0] - _FE) < 1e-6 and abs(y[0] - _FN) < 1e-6, "origine di EPSG:3035 non rispettata"
    lat = np.array([36.7, 38.0, 41.9028, 45.0, 47.0])
    lon = np.array([12.5, 15.0, 12.4964, 7.0, 12.0])
    back = laea_inverse(*laea_forward(lat, lon))
    assert np.abs(back[0] - lat).max() < 1e-7 and np.abs(back[1] - lon).max() < 1e-7, "inversa non coerente"
    x, y = laea_forward(np.array([41.9028]), np.array([12.4964]))
    assert abs(x[0] - 4528867) < 2 and abs(y[0] - 2092277) < 2, "Roma fuori posto"


# --- raster CORINE (GeoTIFF BigTIFF a tessere, compressione PackBits) ----------------------------
_TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 12: 8, 16: 8}
_TYPE_FMT = {1: "B", 3: "H", 4: "I", 12: "d", 16: "Q"}


def read_tiff_tags(fh):
    """Tag (proprieta') del primo blocco di un TIFF classico o BigTIFF little endian.

    Restituisce un dizionario numero del tag -> tupla di valori (testo per i tag di tipo ASCII).
    Un valore che entra nello spazio del campo (4 byte, 8 nel BigTIFF) e' scritto li'; uno piu'
    grande e' scritto altrove nel file e il campo ne contiene la posizione."""
    fh.seek(0)
    head = fh.read(16)
    if head[:2] != b"II":
        raise ValueError("atteso un TIFF little endian")
    magic = struct.unpack("<H", head[2:4])[0]
    if magic == 42:
        (ifd,), count_fmt, entry_fmt, offset_fmt = struct.unpack("<I", head[4:8]), "<H", "<HHI4s", "<I"
    elif magic == 43:
        (ifd,), count_fmt, entry_fmt, offset_fmt = struct.unpack("<Q", head[8:16]), "<Q", "<HHQ8s", "<Q"
    else:
        raise ValueError("non e' un TIFF")
    inline = struct.calcsize(offset_fmt)
    fh.seek(ifd)
    (count,) = struct.unpack(count_fmt, fh.read(struct.calcsize(count_fmt)))
    entries = [struct.unpack(entry_fmt, fh.read(struct.calcsize(entry_fmt))) for _ in range(count)]
    tags = {}
    for tag, typ, cnt, raw in entries:
        size = _TYPE_SIZE[typ] * cnt
        if size <= inline:
            data = raw[:size]
        else:
            fh.seek(struct.unpack(offset_fmt, raw)[0])
            data = fh.read(size)
        tags[tag] = data.decode("latin1").strip("\x00") if typ == 2 else struct.unpack("<%d%s" % (cnt, _TYPE_FMT[typ]), data)
    return tags


def packbits_decode(data: bytes) -> bytes:
    """Decodifica PackBits: un byte di controllo n, poi n+1 byte copiati (n < 128) oppure un byte
    ripetuto 257-n volte (n > 128); 128 non fa nulla."""
    out = bytearray()
    i, size = 0, len(data)
    while i < size:
        n = data[i]
        i += 1
        if n < 128:
            out += data[i:i + n + 1]
            i += n + 1
        elif n > 128:
            out += data[i:i + 1] * (257 - n)
            i += 1
    return bytes(out)


class CorineRaster:
    """Legge finestre rettangolari del raster senza caricarlo tutto (65.000 x 46.000 pixel)."""

    def __init__(self, path: Path):
        self.fh = open(path, "rb")
        tags = read_tiff_tags(self.fh)
        self.width, self.height = tags[256][0], tags[257][0]
        if tags[258][0] != 8 or tags[259][0] != 32773 or tags[339][0] != 2 or 317 in tags and tags[317][0] != 1:
            raise ValueError("formato non gestito: attesi pixel a 8 bit con segno, PackBits, senza predittore")
        self.tile_w, self.tile_h = tags[322][0], tags[323][0]
        self.offsets = np.array(tags[324], dtype=np.int64)
        self.counts = np.array(tags[325], dtype=np.int64)
        self.tiles_per_row = -(-self.width // self.tile_w)
        scale, tie = tags[33550], tags[33922]
        if abs(scale[0] - scale[1]) > 1e-9:
            raise ValueError("pixel non quadrati")
        self.pixel = scale[0]
        self.x0, self.y0 = tie[3], tie[4]  # angolo in alto a sinistra del raster, in metri
        # -128 con segno = 128 letto come byte senza segno
        self.nodata = int(float(tags[42113])) & 0xFF if 42113 in tags else 255
        self._cache = OrderedDict()

    def _tile(self, index):
        tile = self._cache.get(index)
        if tile is None:
            self.fh.seek(int(self.offsets[index]))
            raw = packbits_decode(self.fh.read(int(self.counts[index])))
            tile = np.frombuffer(raw, dtype=np.uint8).reshape(self.tile_h, self.tile_w)
            self._cache[index] = tile
            if len(self._cache) > 900:
                self._cache.popitem(last=False)
        return tile

    def read(self, c0, r0, c1, r1):
        """Valori dei pixel con colonne in [c0, c1) e righe in [r0, r1), come byte senza segno."""
        if c0 < 0 or r0 < 0 or c1 > self.width or r1 > self.height:
            raise ValueError("finestra fuori dal raster")
        out = np.empty((r1 - r0, c1 - c0), dtype=np.uint8)
        for tr in range(r0 // self.tile_h, (r1 - 1) // self.tile_h + 1):
            for tc in range(c0 // self.tile_w, (c1 - 1) // self.tile_w + 1):
                tile = self._tile(tr * self.tiles_per_row + tc)
                ra, ca = max(r0, tr * self.tile_h), max(c0, tc * self.tile_w)
                rb = min(r1, (tr + 1) * self.tile_h)
                cb = min(c1, (tc + 1) * self.tile_w)
                out[ra - r0:rb - r0, ca - c0:cb - c0] = tile[ra - tr * self.tile_h:rb - tr * self.tile_h,
                                                             ca - tc * self.tile_w:cb - tc * self.tile_w]
        return out

    def to_pixel_units(self, x, y):
        """Metri -> unita' di pixel, con il centro del pixel (colonna j, riga i) in u = j, v = i."""
        return (x - self.x0) / self.pixel - 0.5, (self.y0 - y) / self.pixel - 0.5


def load_legend(vat_path: Path):
    """Tabella delle classi: valore del pixel -> codice CORINE a tre cifre (111, 211, 312, ...)."""
    code_of = np.zeros(256, dtype=np.int32)  # 0 = nessun dato
    for row in read_dbf(vat_path):
        code_of[int(float(row["Value"]))] = int(row["CODE_18"])
    return code_of


# --- modello di elevazione e pendenza --------------------------------------------------------------
# Copernicus DEM GLO-30: tessere di 1 x 1 grado, 3600 x 3600 punti a distanza di 1 secondo d'arco
# (circa 30 m), quote in metri come decimali a 32 bit, in latitudine e longitudine (EPSG:4326). I punti
# sono al centro del pixel e cadono sulle linee dei secondi d'arco: la tessera N42 E012 ha il primo punto
# a 43,0 N e 12,0 E, e l'ultimo a 42,00028 N e 12,99972 E. L'ultima riga e l'ultima colonna di ogni
# tessera sono quindi la prima riga e la prima colonna della tessera vicina, e la griglia e' continua.
DEM_SIZE = 3600  # punti per lato di una tessera
SLOPE_SCALE = 4  # la pendenza si conserva in quarti di grado, in un byte
SLOPE_MISSING = 255  # pendenza non disponibile (tessera mancante)


class DemTile:
    """Una tessera del DEM: legge finestre di quote (decimali) senza caricarla tutta.

    I dati sono divisi in tessere interne di 1024 x 1024 punti, compresse con deflate e con il
    predittore in virgola mobile (TIFF Technical Note 3): in ogni riga i byte dei numeri sono
    ordinati per posizione (tutti i byte piu' significativi, poi i successivi) e ognuno e' scritto come
    differenza dal precedente."""

    def __init__(self, path: Path, cache: OrderedDict, lat0: int, lon0: int):
        self.fh = open(path, "rb")
        self.name = path.name
        self.cache = cache
        tags = read_tiff_tags(self.fh)
        self.width, self.height = tags[256][0], tags[257][0]
        if tags[258][0] != 32 or tags[339][0] != 3 or tags[259][0] != 8 or tags[317][0] != 3:
            raise ValueError(f"{path.name}: attesi decimali a 32 bit, deflate e predittore in virgola mobile")
        scale, tie = tags[33550], tags[33922]
        if (self.width, self.height) != (DEM_SIZE, DEM_SIZE) or abs(scale[0] - 1 / 3600) > 1e-12 \
                or abs(scale[1] - 1 / 3600) > 1e-12 or abs(tie[3] - lon0) > 1e-9 or abs(tie[4] - (lat0 + 1)) > 1e-9:
            raise ValueError(f"{path.name}: griglia diversa da quella attesa (3600 x 3600, passo 1 secondo d'arco)")
        self.tile_w, self.tile_h = tags[322][0], tags[323][0]
        self.offsets, self.counts = tags[324], tags[325]
        self.tiles_per_row = -(-self.width // self.tile_w)

    def _tile(self, index):
        key = (self.name, index)
        tile = self.cache.get(key)
        if tile is None:
            self.fh.seek(self.offsets[index])
            raw = zlib.decompress(self.fh.read(self.counts[index]))
            rows = np.frombuffer(raw, dtype=np.uint8).reshape(self.tile_h, self.tile_w * 4)
            rows = np.cumsum(rows, axis=1, dtype=np.uint8)  # somma modulo 256: annulla le differenze
            planes = rows.reshape(self.tile_h, 4, self.tile_w)  # piano 0 = byte piu' significativo
            tile = np.ascontiguousarray(planes[:, ::-1, :].transpose(0, 2, 1)).view("<f4")
            tile = tile.reshape(self.tile_h, self.tile_w)
            self.cache[key] = tile
            if len(self.cache) > 120:
                self.cache.popitem(last=False)
        return tile

    def block(self, r0, r1, c0, c1):
        """Quote delle righe in [r0, r1) e delle colonne in [c0, c1) della tessera."""
        out = np.empty((r1 - r0, c1 - c0), dtype=np.float32)
        for tr in range(r0 // self.tile_h, (r1 - 1) // self.tile_h + 1):
            for tc in range(c0 // self.tile_w, (c1 - 1) // self.tile_w + 1):
                tile = self._tile(tr * self.tiles_per_row + tc)
                ra, ca = max(r0, tr * self.tile_h), max(c0, tc * self.tile_w)
                rb, cb = min(r1, (tr + 1) * self.tile_h), min(c1, (tc + 1) * self.tile_w)
                out[ra - r0:rb - r0, ca - c0:cb - c0] = tile[ra - tr * self.tile_h:rb - tr * self.tile_h,
                                                             ca - tc * self.tile_w:cb - tc * self.tile_w]
        return out


def horn_slope_deg(pad, lat_rows):
    """Pendenza in gradi per i punti interni di pad (quote con un punto di margine su ogni lato).

    Metodo di Horn: la pendenza in un punto si ricava dalle 8 quote vicine, pesando di piu' le piu'
    vicine, come variazione di quota per metro verso est e verso sud. I passi in metri dipendono dalla
    latitudine del punto: la lunghezza di un secondo d'arco e' quella del parallelo (raggio di
    curvatura N per il coseno della latitudine) in direzione est-ovest e del meridiano (raggio M) in
    direzione nord-sud. lat_rows: latitudine di ogni riga interna, in gradi."""
    phi = np.radians(lat_rows)
    sin2 = np.sin(phi) ** 2
    step = math.radians(1 / 3600)
    dx = (_A / np.sqrt(1 - _E2 * sin2)) * np.cos(phi) * step
    dy = (_A * (1 - _E2) / (1 - _E2 * sin2) ** 1.5) * step
    z1, z2, z3 = pad[:-2, :-2], pad[:-2, 1:-1], pad[:-2, 2:]
    z4, z6 = pad[1:-1, :-2], pad[1:-1, 2:]
    z7, z8, z9 = pad[2:, :-2], pad[2:, 1:-1], pad[2:, 2:]
    dzdx = ((z3 + 2 * z6 + z9) - (z1 + 2 * z4 + z7)) / (8 * dx[:, None]).astype(np.float32)
    dzdy = ((z7 + 2 * z8 + z9) - (z1 + 2 * z2 + z3)) / (8 * dy[:, None]).astype(np.float32)
    return np.degrees(np.arctan(np.hypot(dzdx, dzdy)))


class DemSlopes:
    """Pendenza del terreno in un punto qualunque, dalle tessere del Copernicus DEM di una cartella."""

    def __init__(self, folder: Path):
        self.paths = {}
        for path in folder.glob("Copernicus_DSM_COG_10_*_DEM.tif"):
            m = re.fullmatch(r"Copernicus_DSM_COG_10_([NS])(\d+)_00_([EW])(\d+)_00_DEM\.tif", path.name)
            if m:
                lat0 = int(m[2]) * (1 if m[1] == "N" else -1)
                lon0 = int(m[4]) * (1 if m[3] == "E" else -1)
                self.paths[(lat0, lon0)] = path
        if not self.paths:
            raise SystemExit(f"nessuna tessera Copernicus DEM 30 m in {folder}")
        self._tiles = {}
        self._internal = OrderedDict()  # tessere interne decompresse, condivise da tutte le tessere
        self._slopes = OrderedDict()  # pendenza per tessera, in quarti di grado

    def _open(self, key):
        if key not in self.paths:
            return None
        if key not in self._tiles:
            self._tiles[key] = DemTile(self.paths[key], self._internal, *key)
        return self._tiles[key]

    def _slope_tile(self, key):
        """Matrice (3600, 3600) di pendenze in quarti di grado (byte), o None se la tessera manca."""
        if key in self._slopes:
            self._slopes.move_to_end(key)
            return self._slopes[key]
        center = self._open(key)
        if center is None:
            return None
        n = DEM_SIZE
        # quote con un punto di margine, preso dalle tessere vicine; una tessera vicina assente e' mare
        pad = np.zeros((n + 2, n + 2), dtype=np.float32)
        rows = {-1: (slice(0, 1), n - 1, n), 0: (slice(1, n + 1), 0, n), 1: (slice(n + 1, n + 2), 0, 1)}
        for dr, (pad_r, r0, r1) in rows.items():  # dr = -1: tessera a nord, +1: a sud
            for dc, (pad_c, c0, c1) in rows.items():  # dc = -1: tessera a ovest, +1: a est
                neighbour = center if (dr, dc) == (0, 0) else self._open((key[0] - dr, key[1] + dc))
                if neighbour is not None:
                    pad[pad_r, pad_c] = neighbour.block(r0, r1, c0, c1)
        lat_rows = key[0] + 1 - np.arange(n) / 3600  # latitudine del centro di ogni riga
        slope = horn_slope_deg(pad, lat_rows)
        quant = np.minimum(np.rint(slope * SLOPE_SCALE), SLOPE_MISSING - 1).astype(np.uint8)
        self._slopes[key] = quant
        if len(self._slopes) > 40:
            self._slopes.popitem(last=False)
        return quant

    def slope_at(self, lat, lon):
        """Pendenza nel punto del DEM piu' vicino a ogni coppia (lat, lon), in quarti di grado."""
        gi = np.rint(np.asarray(lat) * 3600).astype(np.int64)  # riga di latitudine, in secondi d'arco
        gj = np.rint(np.asarray(lon) * 3600).astype(np.int64)
        lat0 = (gi - 1) // 3600  # la tessera N42 contiene i punti da 42,00028 a 43,0
        lon0 = gj // 3600
        row = (lat0 + 1) * 3600 - gi
        col = gj - lon0 * 3600
        out = np.full(len(gi), SLOPE_MISSING, dtype=np.uint8)
        keys, inverse = np.unique(np.stack([lat0, lon0], axis=1), axis=0, return_inverse=True)
        inverse = inverse.reshape(-1)
        for k, (la, lo) in enumerate(keys):
            slopes = self._slope_tile((int(la), int(lo)))
            if slopes is not None:
                idx = np.nonzero(inverse == k)[0]
                out[idx] = slopes[row[idx], col[idx]]
        return out


# --- poligoni sulla trama dei pixel --------------------------------------------------------------
def fill_rings(rings, r0, c0, ny, nx):
    """Maschera (ny, nx) dei pixel il cui centro cade nel poligono (regola pari-dispari).

    rings: anelli in unita' di pixel assolute, array (n, 2) di (u, v); r0, c0: riga e colonna del
    primo pixel della maschera. Per ogni lato si cercano le righe di pixel che attraversa, si segna
    la colonna dell'incrocio e la somma cumulata lungo la riga, presa modulo 2, dice se il pixel e'
    dentro. I buchi del poligono si ottengono da soli con la regola pari-dispari."""
    width = nx + 1
    parts = []
    for ring in rings:
        u, v = ring[:, 0] - c0, ring[:, 1] - r0
        u1, v1, u2, v2 = u[:-1], v[:-1], u[1:], v[1:]
        low = np.maximum(np.ceil(np.minimum(v1, v2)), 0).astype(np.int64)
        high = np.minimum(np.ceil(np.maximum(v1, v2)) - 1, ny - 1).astype(np.int64)
        n_rows = np.maximum(high - low + 1, 0)
        total = int(n_rows.sum())
        if total == 0:
            continue
        edge = np.repeat(np.arange(len(u1)), n_rows)
        starts = np.cumsum(n_rows) - n_rows
        row = low[edge] + (np.arange(total) - starts[edge])
        cross = u1[edge] + (row - v1[edge]) * ((u2[edge] - u1[edge]) / (v2[edge] - v1[edge]))
        col = np.clip(np.ceil(cross), 0, nx).astype(np.int64)
        parts.append(row * width + col)
    if not parts:
        return np.zeros((ny, nx), dtype=bool)
    hits = np.bincount(np.concatenate(parts), minlength=ny * width).reshape(ny, width)
    return (np.cumsum(hits, axis=1, dtype=np.int32)[:, :nx] & 1).astype(bool)


class Polygons:
    """Insieme di poligoni (province o siti) in unita' di pixel, ognuno con il suo riquadro."""

    def __init__(self):
        self.items = []  # (rings, umin, umax, vmin, vmax, nome)

    def add(self, rings, name=""):
        rings = [r for r in rings if len(r) >= 4]
        if not rings:
            return
        allp = np.concatenate(rings)
        self.items.append((rings, allp[:, 0].min(), allp[:, 0].max(), allp[:, 1].min(), allp[:, 1].max(), name))

    def paint(self, mask, r0, c0):
        """Mette a True in mask (che parte dalla riga r0 e colonna c0) i pixel dentro ai poligoni.
        Ogni poligono e' disegnato solo nel suo riquadro; poligoni diversi si uniscono con un OR."""
        ny, nx = mask.shape
        for rings, umin, umax, vmin, vmax, _ in self.items:
            rs, re = max(int(math.floor(vmin)) - 1, r0), min(int(math.ceil(vmax)) + 2, r0 + ny)
            cs, ce = max(int(math.floor(umin)) - 1, c0), min(int(math.ceil(umax)) + 2, c0 + nx)
            if rs >= re or cs >= ce:
                continue
            mask[rs - r0:re - r0, cs - c0:ce - c0] |= fill_rings(rings, rs, cs, re - rs, ce - cs)


def load_istat(istat_dir: Path, raster: CorineRaster) -> Polygons:
    """Province ISTAT (UTM 32N) -> anelli in unita' di pixel del raster CORINE."""
    shp = next(istat_dir.glob("ProvCM*/*.shp"))
    polygons = Polygons()
    for rings_utm in read_shp(shp):
        rings = []
        for ring in rings_utm:
            lon, lat = utm32n_to_lonlat(ring[:, 0].copy(), ring[:, 1].copy())
            x, y = laea_forward(lat, lon)
            u, v = raster.to_pixel_units(x, y)
            rings.append(np.column_stack([u, v]))
        polygons.add(rings)
    return polygons


def load_natura(shp_path: Path, raster: CorineRaster, country="IT"):
    """Siti Natura 2000 del paese indicato (campo MS) -> anelli in unita' di pixel."""
    base = shp_path.with_suffix("")
    attributes = read_dbf(base.with_suffix(".dbf"))
    shx = base.with_suffix(".shx").read_bytes()
    polygons = Polygons()
    with open(shp_path, "rb") as fh:
        for i, row in enumerate(attributes):
            if row["MS"] != country:
                continue
            offset, length = struct.unpack(">ii", shx[100 + 8 * i:108 + 8 * i])  # in parole da 2 byte
            fh.seek(offset * 2 + 8)
            content = fh.read(length * 2)
            shape_type = struct.unpack("<i", content[:4])[0]
            if shape_type == 0:
                continue
            if shape_type not in (5, 15, 25):
                raise ValueError(f"tipo di shape non gestito: {shape_type}")
            n_parts, n_points = struct.unpack("<ii", content[36:44])
            starts = list(np.frombuffer(content, dtype="<i4", count=n_parts, offset=44)) + [n_points]
            pts = np.frombuffer(content, dtype="<f8", count=n_points * 2, offset=44 + 4 * n_parts).reshape(-1, 2)
            u, v = raster.to_pixel_units(pts[:, 0], pts[:, 1])
            rings = [np.column_stack([u[starts[k]:starts[k + 1]], v[starts[k]:starts[k + 1]]])
                     for k in range(n_parts)]
            polygons.add(rings, row["SITECODE"])
    return polygons


# --- distanza dalle superfici artificiali --------------------------------------------------------
def dilate_disk(mask, radius):
    """Pixel a distanza <= radius (in pixel) da almeno un pixel True di mask.

    Il disco si scompone in 2*radius+1 righe: per ogni scostamento verticale dy la larghezza
    orizzontale e' w = int(sqrt(radius^2 - dy^2)). La dilatazione orizzontale di w pixel si fa con
    le somme cumulate (somma sulla finestra [j-w, j+w] > 0) e si sposta di dy righe."""
    ny, nx = mask.shape
    csum = np.zeros((ny, nx + 1), dtype=np.int32)
    np.cumsum(mask, axis=1, dtype=np.int32, out=csum[:, 1:])
    cols = np.arange(nx)
    horizontal, out = {}, np.zeros_like(mask)
    for dy in range(-radius, radius + 1):
        w = int(math.sqrt(radius * radius - dy * dy))
        if w not in horizontal:
            lo, hi = np.clip(cols - w, 0, nx), np.clip(cols + w + 1, 0, nx)
            horizontal[w] = (csum[:, hi] - csum[:, lo]) > 0
        if dy >= 0:
            out[dy:] |= horizontal[w][:ny - dy]
        else:
            out[:ny + dy] |= horizontal[w][-dy:]
    return out


# --- celle ---------------------------------------------------------------------------------------
def cell_boundary(lat_c, lon_c, n=40):
    """Contorno della cella (quadrato di 0,25 gradi centrato sul punto) con n punti per lato."""
    h = STEP / 2
    a = np.linspace(-h, h, n, endpoint=False)
    lat = np.concatenate([np.full(n, lat_c - h), lat_c + a, np.full(n, lat_c + h), lat_c - a])
    lon = np.concatenate([lon_c + a, np.full(n, lon_c + h), lon_c - a, np.full(n, lon_c - h)])
    return laea_forward(lat, lon)


def polygon_area_km2(x, y):
    """Area col metodo di Gauss; la proiezione e' equivalente, quindi e' l'area vera sull'ellissoide."""
    return 0.5 * abs(float(np.sum(x * np.roll(y, -1) - np.roll(x, -1) * y))) / 1e6


def log(message):
    print(message, flush=True)


def main():
    parser = argparse.ArgumentParser(description="Terreni idonei per cella da CORINE e Natura 2000")
    parser.add_argument("--corine", required=True, type=Path, help="raster CORINE (.tif)")
    parser.add_argument("--natura", required=True, type=Path, help="shapefile Natura 2000 (.shp)")
    parser.add_argument("--istat", required=True, type=Path, help="cartella ISTAT estratta")
    parser.add_argument("--dem", type=Path, help="cartella con le tessere Copernicus DEM 30 m; se manca, niente pendenza")
    parser.add_argument("--grid", type=Path, default=ROOT / "seeds" / "grid_points.csv")
    parser.add_argument("--output", type=Path, default=ROOT / "seeds" / "grid_eligibility.csv")
    parser.add_argument("--cells", help="solo queste celle (grid_id separati da virgola), per le prove")
    args = parser.parse_args()
    started = time.time()

    check_projection()
    with open(args.grid, newline="", encoding="utf-8") as handle:
        grid = list(csv.DictReader(handle))
    n_cells = len(grid)
    lat_c = np.array([float(r["latitude"]) for r in grid])
    lon_c = np.array([float(r["longitude"]) for r in grid])
    wanted = set(args.cells.split(",")) if args.cells else {r["grid_id"] for r in grid}
    unknown = wanted - {r["grid_id"] for r in grid}
    if unknown:
        raise SystemExit(f"celle non presenti nella griglia: {sorted(unknown)}")

    # tabella di ricerca: indice di latitudine e longitudine (multipli di 0,25) -> posizione nella griglia
    iy, ix = np.rint(lat_c / STEP).astype(int), np.rint(lon_c / STEP).astype(int)
    iy0, ix0 = iy.min() - 1, ix.min() - 1
    lookup = np.full((iy.max() - iy0 + 2, ix.max() - ix0 + 2), -1, dtype=np.int32)
    lookup[iy - iy0, ix - ix0] = np.arange(n_cells)

    raster = CorineRaster(args.corine)
    code_of = load_legend(Path(str(args.corine) + ".vat.dbf"))
    # tabelle di ricerca sul valore del pixel (0-255): quali valori sono ammessi, quali artificiali
    pv_ok_value = np.isin(code_of, list(PV_CODES))
    wind_ok_value = np.isin(code_of, list(WIND_CODES))
    urban_value = np.isin(code_of, list(URBAN_CODES))
    log(f"raster {raster.width} x {raster.height} pixel di {raster.pixel:g} m; origine ({raster.x0:g}, {raster.y0:g})")

    # area di ogni cella e finestra di raster che le contiene tutte
    cell_area = np.zeros(n_cells)
    xmin = ymin = np.inf
    xmax = ymax = -np.inf
    for k in range(n_cells):
        x, y = cell_boundary(lat_c[k], lon_c[k])
        cell_area[k] = polygon_area_km2(x, y)
        if grid[k]["grid_id"] in wanted:
            xmin, xmax, ymin, ymax = min(xmin, x.min()), max(xmax, x.max()), min(ymin, y.min()), max(ymax, y.max())
    radius = int(round(WIND_BUFFER_M / raster.pixel))
    col_a = max(int((xmin - raster.x0) // raster.pixel) - 2, radius)
    col_b = min(int((xmax - raster.x0) // raster.pixel) + 3, raster.width - radius)
    row_a = max(int((raster.y0 - ymax) // raster.pixel) - 2, radius)
    row_a = max((row_a // raster.tile_h) * raster.tile_h, radius)  # le strisce partono dal bordo di una tessera
    row_b = min(int((raster.y0 - ymin) // raster.pixel) + 3, raster.height - radius)
    log(f"finestra: colonne {col_a}-{col_b} ({col_b - col_a}), righe {row_a}-{row_b} ({row_b - row_a})")

    provinces = load_istat(args.istat, raster)
    log(f"confini ISTAT: {len(provinces.items)} province ({time.time() - started:.0f} s)")
    sites = load_natura(args.natura, raster)
    log(f"Natura 2000: {len(sites.items)} siti italiani ({time.time() - started:.0f} s)")

    # contatori per cella; la posizione 0 raccoglie i pixel italiani fuori da ogni cella della griglia
    def new_counter():
        return np.zeros(n_cells + 1, dtype=np.int64)

    c_italy, c_prot, c_pv, c_wind = new_counter(), new_counter(), new_counter(), new_counter()
    slope_sum, slope_n = np.zeros(n_cells + 1), new_counter()  # per la pendenza media di ogni cella
    class_hist = np.zeros(256, dtype=np.int64)  # pixel italiani per valore CORINE
    # esclusioni in cascata: ogni voce conta solo i pixel rimasti dopo le precedenti
    cut = {"pv_class": 0, "pv_prot": 0, "pv_slope": 0,
           "wind_class": 0, "wind_prot": 0, "wind_near": 0, "wind_slope": 0, "no_slope": 0}
    dem = DemSlopes(args.dem) if args.dem else None
    if dem:
        log(f"modello di elevazione: {len(dem.paths)} tessere in {args.dem}; pendenza massima "
            f"{PV_MAX_SLOPE_DEG:g} gradi (fotovoltaico), {WIND_MAX_SLOPE_DEG:g} gradi (eolico)")

    for ra in range(row_a, row_b, STRIP_ROWS):
        rb = min(ra + STRIP_ROWS, row_b)
        ny, nx = rb - ra, col_b - col_a
        block = raster.read(col_a - radius, ra - radius, col_b + radius, rb + radius)
        value = block[radius:-radius, radius:-radius]

        italy = np.zeros((ny, nx), dtype=bool)
        provinces.paint(italy, ra, col_a)
        if not italy.any():
            continue
        protected = np.zeros((ny, nx), dtype=bool)
        sites.paint(protected, ra, col_a)
        near_urban = dilate_disk(urban_value[block], radius)[radius:-radius, radius:-radius]

        # solo i pixel italiani: posizione, centro in metri, gradi, cella
        rows, cols = np.nonzero(italy)
        x = raster.x0 + (col_a + cols + 0.5) * raster.pixel
        y = raster.y0 - (ra + rows + 0.5) * raster.pixel
        lat, lon = laea_inverse(x, y)
        cy = np.rint(lat / STEP).astype(int) - iy0
        cx = np.rint(lon / STEP).astype(int) - ix0
        inside = (cy >= 0) & (cy < lookup.shape[0]) & (cx >= 0) & (cx < lookup.shape[1])
        cell = np.full(len(rows), -1, dtype=np.int64)
        cell[inside] = lookup[cy[inside], cx[inside]]
        bucket = cell + 1

        val = value[rows, cols]
        prot = protected[rows, cols]
        pv_class = pv_ok_value[val]
        wind_class = wind_ok_value[val]
        near = near_urban[rows, cols]
        size = n_cells + 1

        # pendenza nel punto del DEM piu' vicino al centro del pixel (senza --dem non si applica)
        if dem:
            slope_q = dem.slope_at(lat, lon)
            known = slope_q != SLOPE_MISSING
            slope_deg = slope_q / SLOPE_SCALE  # un punto senza pendenza vale 63,75: sopra ogni soglia
            pv_slope_ok = slope_deg <= PV_MAX_SLOPE_DEG
            wind_slope_ok = slope_deg <= WIND_MAX_SLOPE_DEG
            slope_sum += np.bincount(bucket[known], weights=slope_deg[known], minlength=size)
            slope_n += np.bincount(bucket[known], minlength=size)
            cut["no_slope"] += int((~known).sum())
        else:
            pv_slope_ok = wind_slope_ok = np.ones(len(rows), dtype=bool)

        pv_free = pv_class & ~prot  # categoria ammessa e fuori dai siti
        pv = pv_free & pv_slope_ok
        wind_free = wind_class & ~prot
        wind_far = wind_free & ~near  # ... e a oltre 1 km da superfici artificiali
        wind = wind_far & wind_slope_ok

        c_italy += np.bincount(bucket, minlength=size)
        c_prot += np.bincount(bucket[prot], minlength=size)
        c_pv += np.bincount(bucket[pv], minlength=size)
        c_wind += np.bincount(bucket[wind], minlength=size)
        class_hist += np.bincount(val, minlength=256)
        cut["pv_class"] += int(pv_class.sum())
        cut["pv_prot"] += int((pv_class & prot).sum())
        cut["pv_slope"] += int((pv_free & ~pv_slope_ok).sum())
        cut["wind_class"] += int(wind_class.sum())
        cut["wind_prot"] += int((wind_class & prot).sum())
        cut["wind_near"] += int((wind_free & near).sum())
        cut["wind_slope"] += int((wind_far & ~wind_slope_ok).sum())
        log(f"  righe {ra}-{rb}: {len(rows)} pixel italiani ({time.time() - started:.0f} s)")

    # scrittura: pixel -> km2, km2 / area della cella -> quota
    rows_out, diffs = [], []
    for k, record in enumerate(grid):
        if record["grid_id"] not in wanted:
            continue
        land = c_italy[k + 1] * PIXEL_KM2
        pv_km2, wind_km2 = c_pv[k + 1] * PIXEL_KM2, c_wind[k + 1] * PIXEL_KM2
        rows_out.append({
            "grid_id": record["grid_id"],
            "cell_area_km2": f"{cell_area[k]:.2f}",
            "land_km2": f"{land:.2f}",
            "protected_km2": f"{c_prot[k + 1] * PIXEL_KM2:.2f}",
            "pv_eligible_km2": f"{pv_km2:.2f}",
            "pv_eligible_fraction": f"{pv_km2 / cell_area[k]:.4f}",
            "wind_eligible_km2": f"{wind_km2:.2f}",
            "wind_eligible_fraction": f"{wind_km2 / cell_area[k]:.4f}",
            "mean_slope_deg": f"{slope_sum[k + 1] / slope_n[k + 1]:.2f}" if slope_n[k + 1] else "",
        })
        diffs.append((abs(land / cell_area[k] - float(record["land_fraction"])), record["grid_id"]))
    with open(args.output, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=OUT_FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows_out)

    # riepilogo
    log(f"\n{len(rows_out)} righe scritte in {args.output} ({time.time() - started:.0f} s)")
    log(f"pixel italiani: {c_italy.sum()} = {c_italy.sum() * PIXEL_KM2:,.0f} km2; "
        f"fuori da ogni cella della griglia: {c_italy[0]}")
    log(f"nodata CORINE dentro l'Italia: {class_hist[raster.nodata]} pixel")
    log(f"protetti (in Italia): {c_prot.sum() * PIXEL_KM2:,.0f} km2")
    log(f"fotovoltaico: categoria ammessa {cut['pv_class'] * PIXEL_KM2:,.0f} km2, tolti perche' protetti "
        f"{cut['pv_prot'] * PIXEL_KM2:,.0f} km2, tolti per la pendenza {cut['pv_slope'] * PIXEL_KM2:,.0f} km2, "
        f"idonei {c_pv.sum() * PIXEL_KM2:,.0f} km2")
    log(f"eolico: categoria ammessa {cut['wind_class'] * PIXEL_KM2:,.0f} km2, tolti perche' protetti "
        f"{cut['wind_prot'] * PIXEL_KM2:,.0f} km2, tolti perche' vicini a zone artificiali "
        f"{cut['wind_near'] * PIXEL_KM2:,.0f} km2, tolti per la pendenza {cut['wind_slope'] * PIXEL_KM2:,.0f} km2, "
        f"idonei {c_wind.sum() * PIXEL_KM2:,.0f} km2")
    if dem:
        log(f"pendenza: pixel italiani senza pendenza {cut['no_slope']}; "
            f"pendenza media in Italia {slope_sum.sum() / max(slope_n.sum(), 1):.2f} gradi")
    diffs.sort(reverse=True)
    log(f"confronto con land_fraction: scarto massimo {diffs[0][0]:.4f} ({diffs[0][1]}), "
        f"celle con scarto > 0,05: {sum(d > 0.05 for d, _ in diffs)}")
    top = np.argsort(-class_hist)[:12]
    log("classi CORINE piu' frequenti in Italia: "
        + "; ".join(f"{code_of[v]}={class_hist[v] * PIXEL_KM2:,.0f} km2" for v in top if class_hist[v]))


if __name__ == "__main__":
    main()
