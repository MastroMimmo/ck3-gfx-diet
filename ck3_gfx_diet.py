#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ck3_gfx_diet.py - generate a "graphics diet" mod for Crusader Kings III

WHY THIS EXISTS
---------------
With a large mod list CK3 can crash during loading, always at the same place: the
initialisation of the interface icon databases. In debug.log the last line is a truncated
"Database Node Init Time: C...IconDatabase", followed by EXCEPTION_ACCESS_VIOLATION.

This is NOT a broken mod. It is a ceiling on interface graphics that you reach by stacking
mods. That is why bisecting never converges: every round "finds" a different culprit, and
removing it does not help, because the culprit is the total.

The material cause is waste. Many mods ship their .dds files UNCOMPRESSED, 4 bytes per
pixel. A single 1920x1080 bookmark weighs 8.3 MB instead of 2.1. This tool finds those
files among the mods you already have installed and generates a DXT5 (BC3) version at the
SAME resolution, inside a local mod that loads last. Same images, a quarter of the memory.

IT REDISTRIBUTES NOTHING. It reads the mods on your machine and writes the output on your
machine. Do not publish what it generates: that contains other authors' artwork.

USAGE
-----
  python3 ck3_gfx_diet.py scan                 # analysis only: how much is there to gain
  python3 ck3_gfx_diet.py build                # generate the diet mod
  python3 ck3_gfx_diet.py build --enable       # generate it and add it last in the playset
  python3 ck3_gfx_diet.py build --resize 50    # also halve each side (another factor of 4)

Useful options:
  --all-installed      scan every installed mod (default: only those in the playset)
  --min-kb N           skip files smaller than N KB (default 32)
  --out-name NAME      name of the generated mod/folder (default zz_gfx_diet)
  --jobs N             parallel conversions (default: CPU count)
  --mod-dir / --workshop-dir    force the paths if autodetection gets them wrong
  --include-portraits  also convert gfx/portraits (NOT RECOMMENDED, see below)

WHY ONLY gfx/interface
----------------------
The crash happens in the icon databases, and portrait textures (genes, normal maps, masks)
must be in the exact formats the game expects: recompressing them can wreck faces. The gain
is in the interface anyway, where bookmarks, loading screens and event illustrations live.

DEPENDENCIES
------------
None: the DXT5 encoder is built in. If numpy is available the conversion is much faster; if
texconv.exe or ImageMagick are on PATH they are used instead, faster still. --resize needs
numpy or one of those two.

Licence: MIT. No warranty.
"""

import argparse, json, os, re, shutil, struct, subprocess, sys, threading, time
from concurrent.futures import ThreadPoolExecutor

# ---------------------------------------------------------------- percorsi di gioco

def _esiste_dir(p):
    return p and os.path.isdir(p)

def trova_percorsi(mod_dir=None, workshop_dir=None):
    """Ritorna (cartella_mod_utente, cartella_workshop). Prova, in ordine: argomenti,
    variabili d'ambiente, percorsi tipici di Windows, WSL, Linux nativo e Proton."""
    mod_dir = mod_dir or os.environ.get("CK3_MOD_DIR")
    workshop_dir = workshop_dir or os.environ.get("CK3_WORKSHOP_DIR")
    cand_mod, cand_ws = [], []

    doc = "Documents/Paradox Interactive/Crusader Kings III/mod"
    if os.name == "nt":
        up = os.environ.get("USERPROFILE", "")
        if up: cand_mod.append(os.path.join(up, doc.replace("/", os.sep)))
        for pf in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"), "C:\\Steam"):
            if pf: cand_ws.append(os.path.join(pf, "Steam", "steamapps", "workshop", "content", "1158310"))
    else:
        # WSL: i dischi di Windows sono sotto /mnt/<lettera>
        for lettera in "cdefghijkl":
            base = f"/mnt/{lettera}"
            if not _esiste_dir(base): continue
            utenti = os.path.join(base, "Users")
            if _esiste_dir(utenti):
                for u in os.listdir(utenti):
                    cand_mod.append(os.path.join(utenti, u, doc))
            for pf in ("Program Files (x86)", "Program Files"):
                cand_ws.append(os.path.join(base, pf, "Steam", "steamapps", "workshop", "content", "1158310"))
        # Linux nativo
        home = os.path.expanduser("~")
        cand_mod.append(os.path.join(home, ".local/share/Paradox Interactive/Crusader Kings III/mod"))
        cand_ws.append(os.path.join(home, ".steam/steam/steamapps/workshop/content/1158310"))
        cand_ws.append(os.path.join(home, ".local/share/Steam/steamapps/workshop/content/1158310"))
        # Proton
        pfx = os.path.join(home, ".steam/steam/steamapps/compatdata/1158310/pfx/drive_c/users/steamuser")
        cand_mod.append(os.path.join(pfx, doc))

    # librerie Steam su altri dischi, lette da libraryfolders.vdf
    for c in list(cand_ws):
        vdf = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(c))), "libraryfolders.vdf")
        if os.path.isfile(vdf):
            try: testo = open(vdf, encoding="utf-8", errors="ignore").read()
            except OSError: continue
            for p in re.findall(r'"path"\s*"([^"]+)"', testo):
                p = p.replace("\\\\", "\\")
                if os.name != "nt" and re.match(r"^[A-Za-z]:", p):
                    p = f"/mnt/{p[0].lower()}" + p[2:].replace("\\", "/")
                cand_ws.append(os.path.join(p, "steamapps", "workshop", "content", "1158310"))

    if not mod_dir:
        mod_dir = next((c for c in cand_mod if _esiste_dir(c)), None)
    if not workshop_dir:
        workshop_dir = next((c for c in cand_ws if _esiste_dir(c)), None)
    return mod_dir, workshop_dir

# ---------------------------------------------------------------- lettura DDS

DDPF_FOURCC, DDPF_RGB = 0x4, 0x40

def leggi_dds_non_compresso(path):
    """Se il file e' un DDS NON compresso ritorna (larghezza, altezza, bytes RGBA).
    Altrimenti None: i file gia' compressi non ci interessano, sono gia' a posto."""
    with open(path, "rb") as f:
        testa = f.read(128)
        if len(testa) < 128 or testa[:4] != b"DDS ": return None
        (dwSize, flags, h, w, pitch, depth, mips) = struct.unpack_from("<7I", testa, 4)
        if dwSize != 124: return None
        pf_flags, fourcc, bitcount, rmask, gmask, bmask, amask = struct.unpack_from("<I4s5I", testa, 80)
        if pf_flags & DDPF_FOURCC:
            if fourcc != b"DX10": return None          # DXT/BC: gia' compresso
            ext = f.read(20)
            if len(ext) < 20: return None
            dxgi = struct.unpack_from("<I", ext, 0)[0]
            # 28 = R8G8B8A8_UNORM, 87 = B8G8R8A8_UNORM (gli unici non compressi che trattiamo)
            if dxgi == 28:   ordine = (0, 1, 2, 3)
            elif dxgi == 87: ordine = (2, 1, 0, 3)
            else: return None
            bitcount = 32
        elif pf_flags & DDPF_RGB:
            if bitcount not in (24, 32): return None
            def idx(m):
                return {0x000000FF: 0, 0x0000FF00: 1, 0x00FF0000: 2, 0xFF000000: 3}.get(m)
            r, g, b = idx(rmask), idx(gmask), idx(bmask)
            a = idx(amask) if bitcount == 32 and amask else None
            if None in (r, g, b): return None
            ordine = (r, g, b, a)
        else:
            return None
        n = w * h * (bitcount // 8)
        dati = f.read(n)
        if len(dati) < n: return None

    bpp = bitcount // 8
    rgba = bytearray(w * h * 4)
    r, g, b, a = ordine
    for i in range(w * h):
        s = i * bpp; d = i * 4
        rgba[d]     = dati[s + r]
        rgba[d + 1] = dati[s + g]
        rgba[d + 2] = dati[s + b]
        rgba[d + 3] = dati[s + a] if (a is not None and bpp == 4) else 255
    return w, h, bytes(rgba)

def peso_previsto_dxt5(w, h):
    return max(1, (w + 3) // 4) * max(1, (h + 3) // 4) * 16

def intestazione_dxt5(w, h):
    """Intestazione DDS per una texture DXT5 senza mipmap."""
    flags = 0x1 | 0x2 | 0x4 | 0x1000 | 0x80000        # CAPS HEIGHT WIDTH PIXELFORMAT LINEARSIZE
    testa = bytearray(128)
    testa[0:4] = b"DDS "
    # offset 4: dwSize dwFlags dwHeight dwWidth dwPitchOrLinearSize dwDepth dwMipMapCount
    struct.pack_into("<7I", testa, 4, 124, flags, h, w, peso_previsto_dxt5(w, h), 0, 0)
    struct.pack_into("<I", testa, 76, 32)             # ddspf.dwSize
    # offset 80: dwFlags dwFourCC dwRGBBitCount e le quattro maschere
    struct.pack_into("<I4s5I", testa, 80, DDPF_FOURCC, b"DXT5", 0, 0, 0, 0, 0)
    struct.pack_into("<I", testa, 108, 0x1000)        # DDSCAPS_TEXTURE
    return bytes(testa)

# ---------------------------------------------------------------- encoder DXT5

def _blocchi(w, h, rgba):
    """Divide in blocchi 4x4, ripetendo il bordo dove la dimensione non e' multipla di 4."""
    bw, bh = (w + 3) // 4, (h + 3) // 4
    for by in range(bh):
        for bx in range(bw):
            blocco = []
            for y in range(4):
                sy = min(by * 4 + y, h - 1)
                for x in range(4):
                    sx = min(bx * 4 + x, w - 1)
                    o = (sy * w + sx) * 4
                    blocco.append(rgba[o:o + 4])
            yield blocco

def _blocco_alpha(a):
    amax, amin = max(a), min(a)
    if amax == amin:
        return bytes([amax, amin, 0, 0, 0, 0, 0, 0])
    valori = [amax, amin] + [((7 - i) * amax + i * amin) // 7 for i in range(1, 7)]
    bits = 0
    for i, v in enumerate(a):
        j = min(range(8), key=lambda k: abs(v - valori[k]))
        bits |= j << (3 * i)
    return bytes([amax, amin]) + bits.to_bytes(6, "little")

def _a565(c):
    """Quantizza a RGB565 arrotondando al valore piu' vicino. Troncare (>>3) sembra
    equivalente ma introduce un errore sistematico verso il basso su ogni tinta piatta,
    cioe' su tutte le icone: e' la differenza fra un errore medio di 4 e uno di 0,8."""
    r = (c[0] * 31 + 127) // 255
    g = (c[1] * 63 + 127) // 255
    b = (c[2] * 31 + 127) // 255
    return (r << 11) | (g << 5) | b

def _da565(v):
    r = (v >> 11) & 31; g = (v >> 5) & 63; b = v & 31
    return ((r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2))

# pesi dei due estremi per i quattro indici: idx0=c0, idx1=c1, idx2=2/3c0+1/3c1, idx3=1/3c0+2/3c1
_W0 = (1.0, 0.0, 2.0 / 3.0, 1.0 / 3.0)
_W1 = (0.0, 1.0, 1.0 / 3.0, 2.0 / 3.0)

def _tavolozza(c0, c1):
    a, b = _da565(c0), _da565(c1)
    return [a, b,
            tuple((2 * a[i] + b[i]) // 3 for i in range(3)),
            tuple((a[i] + 2 * b[i]) // 3 for i in range(3))]

def _indici_colore(px, tav):
    return [min(range(4), key=lambda k: (p[0]-tav[k][0])**2 + (p[1]-tav[k][1])**2 + (p[2]-tav[k][2])**2)
            for p in px]

def _blocco_colore(px):
    """Estremi iniziali dal riquadro di delimitazione, poi UN passaggio di raffinamento ai
    minimi quadrati: dati gli indici scelti, ricalcola i due estremi che minimizzano
    l'errore. Sulle icone con pochi colori la differenza si vede."""
    lo = [min(p[i] for p in px) for i in range(3)]
    hi = [max(p[i] for p in px) for i in range(3)]
    c0, c1 = _a565(hi), _a565(lo)
    if c0 < c1: c0, c1 = c1, c0
    tav = _tavolozza(c0, c1)
    idx = _indici_colore(px, tav)

    a = sum(_W0[j] * _W0[j] for j in idx)
    b = sum(_W0[j] * _W1[j] for j in idx)
    c = sum(_W1[j] * _W1[j] for j in idx)
    det = a * c - b * b
    if abs(det) > 1e-9:
        d = [sum(_W0[j] * px[i][k] for i, j in enumerate(idx)) for k in range(3)]
        e = [sum(_W1[j] * px[i][k] for i, j in enumerate(idx)) for k in range(3)]
        n0 = [max(0.0, min(255.0, (c * d[k] - b * e[k]) / det)) for k in range(3)]
        n1 = [max(0.0, min(255.0, (a * e[k] - b * d[k]) / det)) for k in range(3)]
        r0 = _a565([int(v + 0.5) for v in n0]); r1 = _a565([int(v + 0.5) for v in n1])
        if r0 < r1: r0, r1 = r1, r0
        tav2 = _tavolozza(r0, r1)
        idx2 = _indici_colore(px, tav2)
        def errore(t, ix):
            return sum((px[i][k] - t[j][k]) ** 2 for i, j in enumerate(ix) for k in range(3))
        if errore(tav2, idx2) < errore(tav, idx):
            c0, c1, idx = r0, r1, idx2

    bits = 0
    for i, j in enumerate(idx):
        bits |= j << (2 * i)
    return struct.pack("<HHI", c0, c1, bits)

def codifica_dxt5_puro(w, h, rgba):
    out = bytearray()
    for blocco in _blocchi(w, h, rgba):
        out += _blocco_alpha([p[3] for p in blocco])
        out += _blocco_colore(blocco)
    return bytes(out)

def codifica_dxt5_numpy(w, h, rgba, np):
    bw, bh = (w + 3) // 4, (h + 3) // 4
    img = np.frombuffer(rgba, dtype=np.uint8).reshape(h, w, 4)
    if bh * 4 != h or bw * 4 != w:                    # ripete il bordo
        img = np.pad(img, ((0, bh * 4 - h), (0, bw * 4 - w), (0, 0)), mode="edge")
    blk = img.reshape(bh, 4, bw, 4, 4).transpose(0, 2, 1, 3, 4).reshape(-1, 16, 4).astype(np.int16)
    n = blk.shape[0]

    # --- alpha (BC4, modalita' a 8 valori)
    a = blk[:, :, 3]
    amax = a.max(axis=1); amin = a.min(axis=1)
    val = np.empty((n, 8), dtype=np.int16)
    val[:, 0] = amax; val[:, 1] = amin
    for i in range(1, 7):
        val[:, 1 + i] = ((7 - i) * amax + i * amin) // 7
    idxa = np.abs(a[:, :, None] - val[:, None, :]).argmin(axis=2).astype(np.uint64)
    piatto = amax == amin
    idxa[piatto] = 0
    bits_a = np.zeros(n, dtype=np.uint64)
    for i in range(16):
        bits_a |= idxa[:, i] << np.uint64(3 * i)

    # --- colore (BC1, sempre modalita' a 4 colori dentro BC3)
    lo = blk[:, :, :3].min(axis=1); hi = blk[:, :, :3].max(axis=1)
    def a565(c):                                   # arrotonda, non troncare (vedi _a565)
        c = c.astype(np.int32)
        return (((c[:, 0] * 31 + 127) // 255) << 11) | (((c[:, 1] * 63 + 127) // 255) << 5) \
               | ((c[:, 2] * 31 + 127) // 255)
    c0 = a565(hi).astype(np.uint16); c1 = a565(lo).astype(np.uint16)
    scambia = c0 < c1
    c0[scambia], c1[scambia] = c1[scambia], c0[scambia]
    def da565(v):
        v = v.astype(np.int16)
        r = (v >> 11) & 31; g = (v >> 5) & 63; b = v & 31
        return np.stack([(r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)], axis=1)
    px = blk[:, :, :3]
    def tavolozza(c0, c1):
        A, B = da565(c0), da565(c1)
        return np.stack([A, B, (2 * A + B) // 3, (A + 2 * B) // 3], axis=1)     # (n,4,3)
    def indici_ed_errore(tav):
        d = (px[:, :, None, :].astype(np.int32) - tav[:, None, :, :].astype(np.int32)) ** 2
        s = d.sum(axis=3)
        ix = s.argmin(axis=2)
        return ix, np.take_along_axis(s, ix[:, :, None], axis=2)[:, :, 0].sum(axis=1)
    tav = tavolozza(c0, c1)
    idxc, err = indici_ed_errore(tav)

    # raffinamento ai minimi quadrati: dati gli indici, ricalcola i due estremi migliori
    W0 = np.array([1.0, 0.0, 2.0/3.0, 1.0/3.0]); W1 = np.array([0.0, 1.0, 1.0/3.0, 2.0/3.0])
    w0 = W0[idxc]; w1 = W1[idxc]                                               # (n,16)
    A_ = (w0 * w0).sum(axis=1); B_ = (w0 * w1).sum(axis=1); C_ = (w1 * w1).sum(axis=1)
    det = A_ * C_ - B_ * B_
    buono = np.abs(det) > 1e-9
    if buono.any():
        pf = px.astype(np.float64)
        D_ = (w0[:, :, None] * pf).sum(axis=1); E_ = (w1[:, :, None] * pf).sum(axis=1)
        dd = np.where(buono, det, 1.0)[:, None]
        n0 = np.clip((C_[:, None] * D_ - B_[:, None] * E_) / dd, 0, 255)
        n1 = np.clip((A_[:, None] * E_ - B_[:, None] * D_) / dd, 0, 255)
        q0 = np.floor(n0 + 0.5).astype(np.int16); q1 = np.floor(n1 + 0.5).astype(np.int16)
        r0 = a565(q0).astype(np.uint16); r1 = a565(q1).astype(np.uint16)
        sc = r0 < r1
        r0[sc], r1[sc] = r1[sc], r0[sc]
        tav2 = tavolozza(r0, r1)
        idx2, err2 = indici_ed_errore(tav2)
        meglio = buono & (err2 < err)
        c0 = np.where(meglio, r0, c0).astype(np.uint16)
        c1 = np.where(meglio, r1, c1).astype(np.uint16)
        idxc = np.where(meglio[:, None], idx2, idxc)
    idxc = idxc.astype(np.uint32)
    bits_c = np.zeros(n, dtype=np.uint32)
    for i in range(16):
        bits_c |= idxc[:, i] << np.uint32(2 * i)

    out = np.empty((n, 16), dtype=np.uint8)
    out[:, 0] = amax; out[:, 1] = amin
    ba = bits_a.view(np.uint8).reshape(n, 8)
    out[:, 2:8] = ba[:, :6]
    out[:, 8:10] = c0.view(np.uint8).reshape(n, 2)
    out[:, 10:12] = c1.view(np.uint8).reshape(n, 2)
    out[:, 12:16] = bits_c.view(np.uint8).reshape(n, 4)
    return out.tobytes()

# ---------------------------------------------------------------- backend esterni

def trova_backend():
    """Ritorna (nome, funzione) del convertitore piu' veloce disponibile."""
    for exe in ("texconv", "texconv.exe"):
        p = shutil.which(exe)
        if p: return "texconv", p
    for exe in ("magick", "convert"):
        p = shutil.which(exe)
        if p:
            # su Windows "convert" e' un comando di sistema che non c'entra nulla
            if exe == "convert" and os.name == "nt": continue
            return "imagemagick", p
    try:
        import numpy  # noqa: F401
        return "numpy", None
    except ImportError:
        return "python", None

def converti_esterno(backend, exe, src, dst, resize):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if backend == "texconv":
        cmd = [exe, "-f", "BC3_UNORM", "-m", "1", "-y", "-nologo", "-o", os.path.dirname(dst)]
        if resize:
            wh = leggi_dds_non_compresso(src)
            if wh: cmd += ["-w", str(max(1, wh[0] * resize // 100)), "-h", str(max(1, wh[1] * resize // 100))]
        cmd.append(src)
        r = subprocess.run(cmd, capture_output=True)
        prodotto = os.path.join(os.path.dirname(dst), os.path.basename(src))
        if r.returncode == 0 and os.path.exists(prodotto):
            if prodotto != dst: os.replace(prodotto, dst)
            return True
        return False
    cmd = [exe, src]
    if resize: cmd += ["-resize", f"{resize}%"]
    cmd += ["-define", "dds:compression=dxt5", "-define", "dds:mipmaps=0", dst]
    return subprocess.run(cmd, capture_output=True).returncode == 0 and os.path.exists(dst)

def converti_interno(src, dst, resize, np):
    letto = leggi_dds_non_compresso(src)
    if not letto: return False
    w, h, rgba = letto
    if resize:
        if np is None: return False
        img = np.frombuffer(rgba, dtype=np.uint8).reshape(h, w, 4)
        nw, nh = max(1, w * resize // 100), max(1, h * resize // 100)
        yi = (np.arange(nh) * h // nh).clip(0, h - 1)
        xi = (np.arange(nw) * w // nw).clip(0, w - 1)
        img = img[yi][:, xi]
        w, h, rgba = nw, nh, img.tobytes()
    dati = codifica_dxt5_numpy(w, h, rgba, np) if np is not None else codifica_dxt5_puro(w, h, rgba)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".parziale"
    with open(tmp, "wb") as f:
        f.write(intestazione_dxt5(w, h)); f.write(dati)
    os.replace(tmp, dst)
    return True

# ---------------------------------------------------------------- mod e ordine di carico

def cartella_di_mod(mod_dir, workshop_dir, voce):
    """Da una voce di dlc_load.json ('mod/ugc_123.mod') alla cartella dei file."""
    nome = os.path.basename(voce)
    desc = os.path.join(mod_dir, nome)
    if os.path.isfile(desc):
        try:
            for ln in open(desc, encoding="utf-8-sig", errors="ignore"):
                m = re.match(r'\s*path\s*=\s*"(.*)"', ln)
                if m:
                    p = m.group(1)
                    if os.name != "nt" and re.match(r"^[A-Za-z]:", p):
                        p = f"/mnt/{p[0].lower()}" + p[2:].replace("\\", "/")
                    if os.path.isdir(p): return p
        except OSError:
            pass
    m = re.match(r"ugc_(\d+)\.mod$", nome)
    if m and workshop_dir:
        p = os.path.join(workshop_dir, m.group(1))
        if os.path.isdir(p): return p
    p = os.path.join(mod_dir, nome[:-4]) if nome.endswith(".mod") else None
    return p if _esiste_dir(p) else None

def ordine_di_carico(mod_dir, workshop_dir, tutte_installate):
    """Ritorna la lista delle cartelle mod nell'ORDINE IN CUI IL GIOCO LE CARICA.
    Conta, perche' quando due mod spediscono lo stesso percorso vince l'ultima: la dieta
    deve ricomprimere quella, non un'altra."""
    dlc = os.path.join(os.path.dirname(mod_dir), "dlc_load.json")
    cartelle, note = [], []
    if os.path.isfile(dlc):
        try:
            attive = json.load(open(dlc, encoding="utf-8-sig")).get("enabled_mods", [])
        except (OSError, ValueError):
            attive = []
        for v in attive:
            c = cartella_di_mod(mod_dir, workshop_dir, v)
            if c and c not in cartelle: cartelle.append(c)
        if cartelle: note.append(f"load order read from dlc_load.json ({len(cartelle)} enabled mods)")
    if tutte_installate:
        extra = []
        if workshop_dir:
            extra += [os.path.join(workshop_dir, d) for d in sorted(os.listdir(workshop_dir))]
        if mod_dir:
            extra += [os.path.join(mod_dir, d) for d in sorted(os.listdir(mod_dir))]
        agg = [p for p in extra if os.path.isdir(p) and p not in cartelle]
        if agg:
            note.append(f"plus {len(agg)} mods installed but not in the playset (appended)")
        cartelle += agg
    if not cartelle:
        note.append("WARNING: no playset found, falling back to alphabetical order")
    return cartelle, note

def raccogli(cartelle, sottocartelle, min_kb, avanzamento=None):
    """Percorso relativo -> file da convertire. L'ultima mod che lo spedisce vince,
    esattamente come fa il gioco."""
    piano, scartati_compressi = {}, 0
    for n_mod, base in enumerate(cartelle, 1):
        if avanzamento: avanzamento(n_mod, len(cartelle), len(piano))
        for sub in sottocartelle:
            radice = os.path.join(base, sub)
            if not os.path.isdir(radice): continue
            for dp, _, fs in os.walk(radice):
                for f in fs:
                    if not f.lower().endswith(".dds"): continue
                    p = os.path.join(dp, f)
                    try: dim = os.path.getsize(p)
                    except OSError: continue
                    if dim < min_kb * 1024: continue
                    info = leggi_intestazione_veloce(p)
                    if info is None:
                        scartati_compressi += 1
                        continue
                    w, h = info
                    if dim < w * h * 3.5: continue          # non e' 4 byte/pixel: gia' compresso
                    piano[os.path.relpath(p, base).replace("\\", "/")] = (p, dim, w, h)
    return piano, scartati_compressi

def leggi_intestazione_veloce(path):
    """(w,h) se e' un DDS non compresso trattabile, altrimenti None. Legge solo 148 byte."""
    try:
        with open(path, "rb") as f:
            testa = f.read(148)
    except OSError:
        return None
    if len(testa) < 128 or testa[:4] != b"DDS ": return None
    if struct.unpack_from("<I", testa, 4)[0] != 124: return None
    h, w = struct.unpack_from("<2I", testa, 12)
    pf_flags, fourcc, bitcount = struct.unpack_from("<I4sI", testa, 80)
    if pf_flags & DDPF_FOURCC:
        if fourcc != b"DX10" or len(testa) < 148: return None
        if struct.unpack_from("<I", testa, 128)[0] not in (28, 87): return None
        return w, h
    if pf_flags & DDPF_RGB and bitcount in (24, 32): return w, h
    return None

def scrivi_descrittori(mod_dir, out_name, titolo, n_file):
    cartella = os.path.join(mod_dir, out_name)
    testo = (f'version="1.0.0"\n'
             f'tags={{\n\t"Graphics"\n\t"Utilities"\n}}\n'
             f'name="{titolo}"\n'
             f'supported_version="1.19.*"\n')
    with open(os.path.join(cartella, "descriptor.mod"), "w", encoding="utf-8") as f:
        f.write(testo)
    percorso = os.path.join(mod_dir, out_name).replace("\\", "/")
    if os.name != "nt" and percorso.startswith("/mnt/"):
        lettera = percorso[5]
        percorso = f"{lettera.upper()}:/" + percorso[7:]
    with open(os.path.join(mod_dir, out_name + ".mod"), "w", encoding="utf-8") as f:
        f.write(testo + f'path="{percorso}"\n')
    return cartella

def attiva_nel_playset(mod_dir, out_name):
    """Mette la dieta IN CODA a dlc_load.json (deve caricare per ultima) e nel DB del
    launcher, se c'e'. Fa un backup del file prima di toccarlo."""
    ck3 = os.path.dirname(mod_dir)
    dlc = os.path.join(ck3, "dlc_load.json")
    if not os.path.isfile(dlc):
        return "dlc_load.json not found: enable the mod by hand in the launcher"
    d = json.load(open(dlc, encoding="utf-8-sig"))
    voce = f"mod/{out_name}.mod"
    ordine = [m for m in d.get("enabled_mods", []) if m != voce] + [voce]
    if not os.path.exists(dlc + ".prima_della_dieta"):
        shutil.copy2(dlc, dlc + ".prima_della_dieta")
    d["enabled_mods"] = ordine
    json.dump(d, open(dlc, "w", encoding="utf-8"), separators=(",", ":"))
    msg = f"enabled last in dlc_load.json ({len(ordine)} mods)"
    db = os.path.join(ck3, "launcher-v2.sqlite")
    if os.path.isfile(db):
        try:
            import sqlite3, uuid
            if not os.path.exists(db + ".prima_della_dieta"):
                shutil.copy2(db, db + ".prima_della_dieta")
            con = sqlite3.connect(db); cur = con.cursor()
            riga = cur.execute("SELECT id FROM mods WHERE gameRegistryId=?", (voce,)).fetchone()
            mid = riga[0] if riga else str(uuid.uuid5(uuid.NAMESPACE_URL, voce))
            if not riga:
                cur.execute("INSERT INTO mods (id,gameRegistryId,displayName,status,source,requiredVersion)"
                            " VALUES (?,?,?,?,?,?)",
                            (mid, voce, "ZZ Graphics Diet", "ready_to_play", "local", "1.19.*"))
            noti = {g: i for g, i in cur.execute("SELECT gameRegistryId,id FROM mods")}
            noti[voce] = mid
            pid = cur.execute("SELECT id FROM playsets WHERE isActive=1").fetchone()
            if pid:
                cur.execute("DELETE FROM playsets_mods WHERE playsetId=?", (pid[0],))
                for pos, r in enumerate([m for m in ordine if m in noti], 1):
                    cur.execute("INSERT INTO playsets_mods (playsetId,modId,enabled,position)"
                                " VALUES (?,?,1,?)", (pid[0], noti[r], pos))
            con.commit(); con.close()
            msg += " and in the launcher database"
        except Exception as e:                       # il DB e' un extra: se fallisce, pazienza
            msg += f" (launcher database not updated: {e})"
    return msg

def mb(n): return n / 1048576.0

# ---------------------------------------------------------------- comandi

def main():
    ap = argparse.ArgumentParser(description="Generate a diet mod for CK3 interface graphics.")
    ap.add_argument("comando", choices=["scan", "build"])
    ap.add_argument("--mod-dir"); ap.add_argument("--workshop-dir")
    ap.add_argument("--out-name", default="zz_gfx_diet")
    ap.add_argument("--title", default="ZZ Graphics Diet (generated locally)")
    ap.add_argument("--min-kb", type=int, default=32)
    ap.add_argument("--resize", type=int, default=0, metavar="PERCENT",
                    help="scale each side to PERCENT (e.g. 50). Needs numpy or an external tool")
    ap.add_argument("--all-installed", action="store_true",
                    help="scan every installed mod, not just the ones in the playset")
    ap.add_argument("--only-active", action="store_true",
                    help=argparse.SUPPRESS)      # ora e' il predefinito: tenuto per compatibilita'
    ap.add_argument("--include-portraits", action="store_true")
    ap.add_argument("--enable", action="store_true", help="add the mod last in the playset")
    ap.add_argument("--jobs", type=int, default=0)
    ap.add_argument("--force", action="store_true", help="reconvert files that are already there")
    a = ap.parse_args()

    mod_dir, ws_dir = trova_percorsi(a.mod_dir, a.workshop_dir)
    if not mod_dir:
        sys.exit("Cannot find the CK3 mod folder. Pass it with --mod-dir "
                 "(the one holding the .mod files, under Documents/Paradox Interactive/Crusader Kings III).")
    print(f"mod folder:      {mod_dir}")
    print(f"workshop folder: {ws_dir or '(not found, using local mods only)'}")

    sub = ["gfx/interface"] + (["gfx/portraits"] if a.include_portraits else [])
    if a.include_portraits:
        print("WARNING: --include-portraits also recompresses portrait textures. The game "
              "expects exact formats for genes and masks: this can wreck faces.")

    cartelle, note = ordine_di_carico(mod_dir, ws_dir, a.all_installed)
    for n in note: print(f"  {n}")
    if not cartelle: sys.exit("no mods found")

    t0 = time.time()
    ultimo = [0.0]
    def avanzamento(i, tot, trovati):
        if time.time() - ultimo[0] > 2.0:
            ultimo[0] = time.time()
            print(f"  scanning {i}/{tot} mods, {trovati} files so far...", flush=True)
    print(f"\nscanning {len(cartelle)} mods (this can take a few minutes on a cold disk)")
    piano, saltati = raccogli(cartelle, sub, a.min_kb, avanzamento)
    prima = sum(v[1] for v in piano.values())
    dopo = sum(peso_previsto_dxt5(v[2] if not a.resize else max(1, v[2] * a.resize // 100),
                                 v[3] if not a.resize else max(1, v[3] * a.resize // 100))
               for v in piano.values())
    print(f"scanned {len(cartelle)} mods in {time.time()-t0:.1f}s")
    print(f"uncompressed files found: {len(piano):,}")
    print(f"  they take now  {mb(prima):,.0f} MB")
    print(f"  after the diet {mb(dopo):,.0f} MB")
    print(f"  SAVED          {mb(prima-dopo):,.0f} MB")
    if not piano:
        print("\nNothing to do: the interface graphics of your mods are already compressed.")
        return

    peggiori = sorted(piano.items(), key=lambda kv: -kv[1][1])[:8]
    print("\nheaviest files:")
    for rel, (p, dim, w, h) in peggiori:
        print(f"  {mb(dim):6.1f} MB  {w}x{h}  {rel}")

    if a.comando == "scan":
        print("\n(analysis only. To generate the mod: build)")
        return

    backend, exe = trova_backend()
    nomi = {"texconv": "texconv (DirectXTex)", "imagemagick": "ImageMagick",
            "numpy": "built-in encoder, numpy accelerated", "python": "built-in encoder, pure Python"}
    print(f"\nencoder: {nomi[backend]}")
    if backend == "python":
        print("  without numpy this is slow (minutes per hundred MB).")
        print("  install numpy if you can: python3 -m pip install numpy")
    if a.resize and backend in ("python",):
        sys.exit("--resize requires numpy, texconv or ImageMagick")

    np = None
    if backend == "numpy":
        import numpy as _np; np = _np

    cartella = os.path.join(mod_dir, a.out_name)
    os.makedirs(cartella, exist_ok=True)
    scrivi_descrittori(mod_dir, a.out_name, a.title, len(piano))

    fatti = falliti = riusati = 0
    scritti = 0
    lock_msg = [time.time()]
    # i contatori sono condivisi fra i thread: "x += 1" e' leggi-modifica-scrivi e senza
    # lock gli aggiornamenti si perdono, falsando il rapporto finale
    lock = threading.Lock()

    def lavora(voce):
        nonlocal fatti, falliti, riusati, scritti
        rel, (src, dim, w, h) = voce
        dst = os.path.join(cartella, rel.replace("/", os.sep))
        if not a.force and os.path.exists(dst):
            try:
                if os.path.getmtime(dst) >= os.path.getmtime(src):
                    with lock:
                        riusati += 1; scritti += os.path.getsize(dst)
                    return
            except OSError: pass
        ok = (converti_esterno(backend, exe, src, dst, a.resize) if backend in ("texconv", "imagemagick")
              else converti_interno(src, dst, a.resize, np))
        if ok and os.path.exists(dst) and os.path.getsize(dst) > 0:
            with lock:
                fatti += 1; scritti += os.path.getsize(dst)
        else:
            with lock:
                falliti += 1
            if os.path.exists(dst):
                os.remove(dst)          # meglio nessun file che uno rotto: resta l'originale della mod
        if time.time() - lock_msg[0] > 3:
            lock_msg[0] = time.time()   # stampa approssimata: non vale un lock
            print(f"  ...{fatti+riusati+falliti}/{len(piano)}", flush=True)

    jobs = a.jobs or min(16, (os.cpu_count() or 4))
    with ThreadPoolExecutor(max_workers=jobs) as ex:
        list(ex.map(lavora, piano.items()))

    print(f"\nconverted {fatti:,} | reused from a previous diet {riusati:,} | not convertible {falliti:,}")
    if falliti:
        print("  files that failed keep the mod's original: no missing graphics.")
    print(f"generated mod: {cartella}")
    print(f"  takes {mb(scritti):,.0f} MB instead of {mb(prima):,.0f} MB")

    if a.enable:
        print("  " + attiva_nel_playset(mod_dir, a.out_name))
    else:
        print("\nNow enable the mod in the launcher and put it LAST in the load order,")
        print("otherwise the original mods override the lighter version.")
        print("(or run again with --enable and I will put it last for you)")

    print("\nNOTE: this mod contains copies of other authors' artwork. Do not publish it.")
    print("After a heavy mod updates, run the tool again to regenerate it.")

if __name__ == "__main__":
    main()
