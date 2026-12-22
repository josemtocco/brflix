#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BRFLIX - Gerador de lista M3U de FILMES (VOD) para o SS IPTV.

Fonte do catalogo: https://brflix.lat/#/  (portal de filmes)
  Catalogo: https://brflix.lat/tmdb-cached/discover/movie  (paginas 1..30, todas)

De onde vem o link de cada filme (varias fontes, na ordem):
  1. Resolvedor do proprio BRFLIX (/best-stream-resolve e demais) - funciona no Brasil
  2. API publica FenixFlix (https://fenixflix.fenixhub.online/stream/movie/<imdb>.json)
     - funciona de qualquer pais, com audio pt-BR (dublado) e varioas qualidades

Cada link candidato e testado de verdade:
  - teste rapido: Range GET (bytes iniciais) - aceita MP4 (ftyp) / HLS (#EXTM3U) / TS
  - teste profundo: ffprobe (video + audio decodificaveis), quando o ffprobe existe

Regras do projeto: nomes e categorias como no site, estado persistente por
"filme:<tmdb_id>", removao somente apos 3 atualizacoes consecutivas com falha,
lista nunca e esvaziada por falha temporaria de rede/geo.

Uso:
  python gerar_m3u.py

Variaveis de ambiente:
  BRFLIX_AUDIO=dublado|legendado   (padrao: dublado)
  BRFLIX_PAGINAS=N                 (limite de paginas; padrao: todas)
  BRFLIX_LIMITE=N                  (processa so N filmes - teste rapido)
  BRFLIX_PROXY=http://...          (proxy brasileiro opcional)
  BRFLIX_SEM_BRFLIX=1              (nao usar resolvedores do site; so FenixFlix)
  VALIDAR_STREAMS=1|0              (teste rapido dos links; padrao 1)
  VALIDAR_PROFUNDO=1|0             (ffprobe nos links finais; padrao 1 se existir ffprobe)
  BRFLIX_DEBUG=1                   (log detalhado)
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

# --------------------------------------------------------------------------- #
# Configuracao
# --------------------------------------------------------------------------- #
BASE_URL = "https://brflix.lat"
FENIX_API = "https://fenixflix.fenixhub.online/stream/movie/%s.json"
AQUI = os.path.dirname(os.path.abspath(__file__))
SAIDA_M3U = os.path.join(AQUI, "playlists", "brflix.m3u")
ESTADO_JSON = os.path.join(AQUI, "estado_filmes.json")
RELATORIO = os.path.join(AQUI, "relatorio_filmes.txt")

MAX_FALHAS = 3
TIMEOUT = 25
WORKERS = int(os.environ.get("BRFLIX_WORKERS", "6") or 6)
WORKERS_CATALOGO = 10
DEBUG = os.environ.get("BRFLIX_DEBUG", "") == "1"
VALIDAR = os.environ.get("VALIDAR_STREAMS", "1") != "0"
PROFUNDO_PADRAO = "1" if (shutil.which("ffprobe") and shutil.which("ffmpeg")) else "0"
VALIDAR_PROFUNDO = os.environ.get("VALIDAR_PROFUNDO", PROFUNDO_PADRAO) == "1"
AUDIO = os.environ.get("BRFLIX_AUDIO", "dublado").strip().lower()
MAX_PAGINAS = int(os.environ.get("BRFLIX_PAGINAS", "0") or 0)
LIMITE = int(os.environ.get("BRFLIX_LIMITE", "0") or 0)
SEM_BRFLIX = os.environ.get("BRFLIX_SEM_BRFLIX", "") == "1"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# mesma chave usada pelo site para responder com X-Brflix-Enc: 1
STREAM_ENC_KEY_HEX = "4f9c2d1e8a7b6c5d0e1f2a3b4c5d6e7f8a9b0c1d2e3f4a5b6c7d8e9f0a1b2c3d"

# filtros que o proprio site usa no /discover (evita conteudo adulto/obscuro)
MIN_VOTE_COUNT = 20
BLOCKED_KEYWORDS = (
    "198385,195669,285672,155477,161919,362782,256466,233305,329280,349634,"
    "347060,5593,277271,272027,335853,176511,445,207767,10053,335048,325693,"
    "354470,364719"
)
EXPLICIT_TERMS = ("hentai", "ecchi", "porno", "pornogr", "x-rated", "erotic",
                  "erótic", "softcore", "nudity", "nudez")

_ctx = ssl.create_default_context()
_ctx.check_hostname = False
_ctx.verify_mode = ssl.CERT_NONE

_proxy = os.environ.get("BRFLIX_PROXY", "").strip()
if _proxy:
    _opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": _proxy, "https": _proxy}),
        urllib.request.HTTPSHandler(context=_ctx))
else:
    _opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=_ctx))

LOG_LINHAS = []


def log(msg):
    print(msg, flush=True)
    LOG_LINHAS.append(str(msg))


def dbg(msg):
    if DEBUG:
        log("[debug] " + str(msg))


# --------------------------------------------------------------------------- #
# AES-256-GCM (payload criptografado do BRFLIX)
# --------------------------------------------------------------------------- #
def _aesgcm():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        return AESGCM
    except Exception:
        pass
    if os.environ.get("BRFLIX_NO_PIP", "") != "1":
        try:
            log("  Instalando dependencia 'cryptography' (uma vez)...")
            subprocess.run([sys.executable, "-m", "pip", "install", "--quiet",
                            "cryptography"], check=False, timeout=180)
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            return AESGCM
        except Exception:
            pass
    return None


def decrypt_payload(packed):
    """payload = base64(iv):base64(tag):base64(cipher) -> dict"""
    if not isinstance(packed, str) or packed.count(":") != 2:
        return None
    AESGCM = _aesgcm()
    if AESGCM is None:
        return None
    try:
        iv_b64, tag_b64, cipher_b64 = packed.split(":")
        iv = base64.b64decode(iv_b64)
        tag = base64.b64decode(tag_b64)
        cipher = base64.b64decode(cipher_b64)
        key = bytes.fromhex(STREAM_ENC_KEY_HEX)
        pt = AESGCM(key).decrypt(iv, cipher + tag, None)
        return json.loads(pt.decode("utf-8"))
    except Exception as e:
        dbg("falha ao descriptografar: %s" % e)
        return None


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def _headers(extra=None, site=True):
    h = {
        "User-Agent": UA,
        "Accept": "*/*",
        "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
    }
    if site:
        h["Accept"] = "application/json, text/plain, */*"
        h["Origin"] = BASE_URL
        h["Referer"] = BASE_URL + "/"
    if extra:
        h.update(extra)
    return h


def http_get(url, extra_headers=None, timeout=TIMEOUT, site=True, limit=-1):
    """Devolve (status, headers_dict, bytes). status=-1 em erro de rede."""
    req = urllib.request.Request(url)
    for k, v in _headers(extra_headers, site=site).items():
        req.add_header(k, v)
    try:
        with _opener.open(req, timeout=timeout) as r:
            body = r.read(limit) if limit and limit > 0 else r.read()
            return r.status, dict(r.headers), body
    except urllib.error.HTTPError as e:
        try:
            body = e.read(limit) if limit and limit > 0 else e.read()
        except Exception:
            body = b""
        return e.code, dict(e.headers or {}), body
    except Exception as e:
        dbg("GET %s -> %s" % (url[:110], e))
        return -1, {}, str(e).encode("utf-8", "replace")


_PACE_LOCK = threading.Lock()
_PACE_PROX = {}


def _pacing(chave, intervalo):
    """Espalha as requisicoes por host para nao estourar o limite (429/403)."""
    with _PACE_LOCK:
        agora = time.time()
        alvo = max(agora, _PACE_PROX.get(chave, 0.0))
        _PACE_PROX[chave] = alvo + intervalo
    espera = alvo - time.time()
    if espera > 0:
        time.sleep(min(espera, 5.0))


def http_get_r(url, extra_headers=None, timeout=TIMEOUT, site=True, limit=-1,
               tentativas=4, intervalo=0.12):
    """http_get com espacamento por host e nova tentativa em 403/429/5xx."""
    chave = urllib.parse.urlparse(url).netloc
    st, hdr, body = -1, {}, b""
    for t in range(max(1, tentativas)):
        _pacing(chave, intervalo)
        st, hdr, body = http_get(url, extra_headers, timeout=timeout, site=site, limit=limit)
        if st in (403, 429, 406, 500, 502, 503, 504, -1):
            if t < tentativas - 1:
                time.sleep(min(10.0, 1.0 * (2 ** t)))
            continue
        return st, hdr, body
    return st, hdr, body


def get_json(path_or_url, site=True, tentativas=4):
    url = path_or_url if path_or_url.startswith("http") else BASE_URL + path_or_url
    st, _h, body = http_get_r(url, site=site, tentativas=tentativas,
                              intervalo=0.05 if site else 0.12)
    if st != 200:
        dbg("HTTP %s em %s" % (st, url[:120]))
        return None
    if not body:
        return None
    # Cloudflare challenge / HTML de bloqueio
    head = body[:200].lstrip().lower()
    if head.startswith(b"<!doctype") or head.startswith(b"<html") or b"just a moment" in head:
        dbg("bloqueio Cloudflare em %s" % url[:120])
        return None
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return None


def parse_stream_payload(body):
    """Resposta do BRFLIX: JSON normal ou {enc:true, payload:"..."}"""
    if not body:
        return None
    try:
        j = json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return None
    if isinstance(j, dict) and j.get("enc") and j.get("payload"):
        dec = decrypt_payload(j["payload"])
        return dec if dec is not None else None
    return j


# --------------------------------------------------------------------------- #
# Catalogo
# --------------------------------------------------------------------------- #
def _norm(s):
    if not s:
        return ""
    s = unicodedata.normalize("NFKD", str(s))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", s).strip().lower()


def explicit_content(item):
    if not item or item.get("adult"):
        return True
    text = " ".join(str(item.get(k) or "") for k in
                    ("title", "name", "original_title", "original_name", "overview")).lower()
    return any(t in text for t in EXPLICIT_TERMS)


def canon_categoria(nome):
    mapa = {
        "acao": "Ação", "action": "Ação",
        "aventura": "Aventura", "adventure": "Aventura",
        "animacao": "Animação", "animation": "Animação",
        "comedia": "Comédia", "comedy": "Comédia",
        "crime": "Crime",
        "documentario": "Documentário", "documentary": "Documentário",
        "drama": "Drama",
        "familia": "Família", "family": "Família",
        "fantasia": "Fantasia", "fantasy": "Fantasia",
        "historia": "História", "history": "História", "biography": "História",
        "terror": "Terror", "horror": "Terror",
        "guerra": "Guerra", "war": "Guerra",
        "infantil": "Infantil", "kids": "Infantil", "children": "Infantil",
        "musica": "Música", "music": "Música", "musical": "Música",
        "misterio": "Mistério", "mystery": "Mistério",
        "romance": "Romance",
        "ficcao cientifica": "Ficção científica", "science fiction": "Ficção científica",
        "sci-fi": "Ficção científica", "scifi": "Ficção científica",
        "suspense": "Suspense", "thriller": "Suspense",
        "cinema tv": "Cinema TV", "tv movie": "Cinema TV",
        "faroeste": "Faroeste", "western": "Faroeste",
    }
    n = _norm(nome)
    if not n:
        return "Geral"
    return mapa.get(n, " ".join(w.capitalize() for w in n.split()))


def _tipo_categoria(genres, genre_ids, genre_map):
    nomes = []
    if isinstance(genres, list) and genres:
        nomes = [g.get("name") for g in genres if isinstance(g, dict) and g.get("name")]
    elif genre_ids:
        nomes = [genre_map.get(g) for g in genre_ids if genre_map.get(g)]
    if not nomes:
        return "Geral"
    return canon_categoria(nomes[0])


def _duracao_min(seg):
    try:
        v = int(seg or 0)
    except Exception:
        v = 0
    return v if v > 0 else 0


def _fmt_duracao(seg):
    if not seg or seg <= 0:
        return ""
    h, m = seg // 3600, (seg % 3600) // 60
    if h and m:
        return "%dh %02dm" % (h, m)
    if h:
        return "%dh" % h
    return "%dm" % m


# Generos TMDB padrao (pt-BR) — fallback se o BRFLIX estiver bloqueado
GENRE_MAP_PADRAO = {
    28: "Ação", 12: "Aventura", 16: "Animação", 35: "Comédia", 80: "Crime",
    99: "Documentário", 18: "Drama", 10751: "Família", 14: "Fantasia",
    36: "História", 27: "Terror", 10402: "Música", 9648: "Mistério",
    10749: "Romance", 878: "Ficção científica", 10770: "Cinema TV",
    53: "Thriller", 10752: "Guerra", 37: "Faroeste",
}

CINEMETA_TOP = "https://v3-cinemeta.strem.io/catalog/movie/top/skip=%d.json"
CINEMETA_IMDB = "https://v3-cinemeta.strem.io/meta/movie/%s.json"


def _genre_map():
    gdata = get_json("/tmdb-cached/genre/movie/list?language=pt-BR") or {}
    genre_map = {g["id"]: g["name"] for g in gdata.get("genres", [])
                 if isinstance(g, dict) and g.get("id") is not None}
    if len(genre_map) < 5:
        log("Generos BRFLIX indisponiveis; usando mapa padrao TMDB.")
        genre_map = dict(GENRE_MAP_PADRAO)
    else:
        log("Generos carregados: %d" % len(genre_map))
    return genre_map


def _item_para_filme(it, genre_map):
    if not isinstance(it, dict) or not it.get("id"):
        return None
    if explicit_content(it):
        return None
    status = it.get("_brflix_status")
    if status and status != "available":
        return None
    nome = (it.get("title") or it.get("original_title") or it.get("name") or "").strip()
    if not nome:
        return None
    return {
        "id": it["id"],
        "name": nome,
        "poster": it.get("poster_path") or it.get("poster") or "",
        "category": _tipo_categoria(None, it.get("genre_ids") or [], genre_map),
        "genre_ids": it.get("genre_ids") or [],
        "year": (it.get("release_date") or it.get("year") or "")[:4]
                if (it.get("release_date") or it.get("year")) else "",
        "vote": it.get("vote_average"),
        "dub": bool(it.get("_brflix_dub")),
        "leg": bool(it.get("_brflix_leg")),
        "imdb": (it.get("imdb_id") or it.get("imdb") or ""),
        "duration": 0,
        "url": "",
    }


def _buscar_catalogo_brflix(genre_map):
    """Tenta o discover do BRFLIX com varias variantes de query e retries."""
    filmes = {}
    variantes = [
        {
            "sort_by": "popularity.desc",
            "language": "pt-BR",
            "vote_count.gte": str(MIN_VOTE_COUNT),
            "without_keywords": BLOCKED_KEYWORDS,
        },
        {
            "sort_by": "popularity.desc",
            "language": "pt-BR",
        },
    ]
    paths = [
        "/tmdb-cached/discover/movie?",
        "/tmdb-cached/movie/popular?",
    ]

    pagina = 1
    falhas_seguidas = 0
    max_falhas = 2
    variante_idx = 0
    path_idx = 0
    total_pages_hint = None

    while True:
        if MAX_PAGINAS and pagina > MAX_PAGINAS:
            log("  limite de paginas (BRFLIX_PAGINAS=%d) atingido." % MAX_PAGINAS)
            break
        if pagina > 500:
            break

        params = dict(variantes[variante_idx])
        params["page"] = str(pagina)
        q = urllib.parse.urlencode(params)
        path = paths[path_idx]
        d = get_json(path + q, tentativas=2)

        if not isinstance(d, dict):
            falhas_seguidas += 1
            dbg("pagina %d path=%s var=%d sem JSON" % (pagina, path, variante_idx))
            if falhas_seguidas >= max_falhas:
                if variante_idx + 1 < len(variantes):
                    variante_idx += 1
                    falhas_seguidas = 0
                    pagina = 1
                    filmes.clear()
                    log("  tentando variante de query %d..." % (variante_idx + 1))
                    continue
                if path_idx + 1 < len(paths):
                    path_idx += 1
                    variante_idx = 0
                    falhas_seguidas = 0
                    pagina = 1
                    filmes.clear()
                    log("  tentando endpoint alternativo %s ..." % paths[path_idx])
                    continue
                log("  [aviso] BRFLIX catalogo sem resposta apos varias tentativas.")
                break
            time.sleep(0.15 * falhas_seguidas)
            continue

        res = d.get("results") or d.get("items") or d.get("data") or []
        if not isinstance(res, list):
            res = []

        if pagina == 1 and res:
            total_pages_hint = d.get("total_pages") or d.get("totalPages")
            log("Catalogo BRFLIX: %s paginas | %s filmes reportados (path %s)"
                % (total_pages_hint, d.get("total_results") or d.get("totalResults"), path))

        if not res:
            falhas_seguidas += 1
            if falhas_seguidas >= 3:
                break
            pagina += 1
            continue

        falhas_seguidas = 0
        novos = 0
        for it in res:
            f = _item_para_filme(it, genre_map)
            if not f or f["id"] in filmes:
                continue
            filmes[f["id"]] = f
            novos += 1

        if pagina % 5 == 0 or pagina == 1:
            log("  pagina %d: +%d (total %d)" % (pagina, novos, len(filmes)))

        if total_pages_hint and pagina >= int(total_pages_hint):
            break
        pagina += 1
        time.sleep(0.05)

    return list(filmes.values())


def _buscar_catalogo_cinemeta(genre_map, max_filmes=600):
    """Fallback publico (Stremio Cinemeta): top filmes com imdb_id.
    Streams continuam via FenixFlix (mesma cadeia usada pelo BRFLIX)."""
    log("Fallback: catalogo Cinemeta (publico)...")
    filmes = {}
    skip = 0
    vazios = 0
    while len(filmes) < max_filmes:
        if MAX_PAGINAS and skip // 50 >= MAX_PAGINAS:
            break
        url = CINEMETA_TOP % skip
        d = get_json(url, site=False, tentativas=3)
        if not isinstance(d, dict):
            vazios += 1
            if vazios >= 3:
                break
            skip += 50
            continue
        metas = d.get("metas") or []
        if not metas:
            vazios += 1
            if vazios >= 2:
                break
            skip += 50
            continue
        vazios = 0
        for m in metas:
            if not isinstance(m, dict):
                continue
            imdb = (m.get("imdb_id") or "").strip()
            if not imdb.startswith("tt"):
                continue
            nome = (m.get("name") or "").strip()
            if not nome or explicit_content(m):
                continue
            tid = m.get("moviedb_id") or m.get("tmdb_id") or imdb
            try:
                tid_key = int(tid) if str(tid).isdigit() else imdb
            except Exception:
                tid_key = imdb
            if tid_key in filmes:
                continue
            genres = m.get("genres") or []
            cat = "Geral"
            if isinstance(genres, list) and genres:
                cat = canon_categoria(str(genres[0]))
            poster = m.get("poster") or m.get("background") or ""
            year = ""
            if m.get("releaseInfo"):
                year = str(m.get("releaseInfo"))[:4]
            elif m.get("year"):
                year = str(m.get("year"))[:4]
            filmes[tid_key] = {
                "id": tid_key,
                "name": nome,
                "poster": poster,
                "category": cat,
                "genre_ids": [],
                "year": year,
                "vote": m.get("imdbRating"),
                "dub": False,
                "leg": False,
                "imdb": imdb,
                "duration": 0,
                "url": "",
            }
            if len(filmes) >= max_filmes:
                break
        log("  cinemeta skip=%d -> total %d" % (skip, len(filmes)))
        skip += 50
        time.sleep(0.05)
        if skip > 5000:
            break
    log("Cinemeta: %d filmes" % len(filmes))
    return list(filmes.values())


def buscar_catalogo():
    """Le o catalogo de filmes: BRFLIX primeiro; se bloqueado, Cinemeta."""
    genre_map = _genre_map()
    filmes = _buscar_catalogo_brflix(genre_map)
    if filmes:
        log("Filmes disponiveis no catalogo BRFLIX: %d" % len(filmes))
        return filmes, genre_map

    log("[aviso] Catalogo BRFLIX vazio/bloqueado (Cloudflare/geo).")
    filmes = _buscar_catalogo_cinemeta(genre_map)
    log("Filmes disponiveis no catalogo: %d" % len(filmes))
    return filmes, genre_map



def completar_detalhes(filmes, genre_map):
    """Busca runtime, generos, titulo e imdb_id de cada filme."""
    log("Buscando detalhes e imdb_id de %d filmes..." % len(filmes))

    def um(f):
        mid = f["id"]
        d = get_json("/tmdb-cached/movie/%s?language=pt-BR" % mid)
        if isinstance(d, dict):
            rt = _duracao_min(d.get("runtime"))
            if rt:
                f["duration"] = rt * 60
            if isinstance(d.get("genres"), list) and d["genres"]:
                f["category"] = _tipo_categoria(d["genres"], None, genre_map)
            if d.get("title"):
                f["name"] = d["title"].strip()
            if d.get("release_date"):
                f["year"] = d["release_date"][:4]
            if d.get("poster_path"):
                f["poster"] = d["poster_path"]
        if not f.get("imdb"):
            ext = get_json("/tmdb-cached/movie/%s/external_ids" % mid)
            if isinstance(ext, dict) and ext.get("imdb_id"):
                f["imdb"] = ext["imdb_id"]
        if not f.get("imdb") and str(mid).startswith("tt"):
            f["imdb"] = str(mid)
        # fallback Cinemeta para imdb/poster quando BRFLIX esta bloqueado
        if not f.get("imdb") or not f.get("poster"):
            chave = f.get("imdb") or ("tt%s" % mid if str(mid).isdigit() else str(mid))
            if str(chave).startswith("tt"):
                meta = get_json(CINEMETA_IMDB % chave, site=False, tentativas=2)
                if isinstance(meta, dict):
                    m = meta.get("meta") or meta
                    if isinstance(m, dict):
                        if not f.get("imdb") and m.get("imdb_id"):
                            f["imdb"] = m["imdb_id"]
                        if not f.get("poster") and (m.get("poster") or m.get("background")):
                            f["poster"] = m.get("poster") or m.get("background")
                        if not f.get("year") and m.get("year"):
                            f["year"] = str(m.get("year"))[:4]
        return f

    with ThreadPoolExecutor(max_workers=WORKERS_CATALOGO) as ex:
        futs = [ex.submit(um, f) for f in filmes]
        for i, fut in enumerate(as_completed(futs), 1):
            try:
                fut.result()
            except Exception as e:
                dbg("detalhe falhou: %s" % e)
            if i % 150 == 0:
                log("  ... detalhes %d/%d" % (i, len(filmes)))
    return filmes


# --------------------------------------------------------------------------- #
# Testes de link
# --------------------------------------------------------------------------- #
def _parece_video_mp4(b):
    return len(b) >= 12 and b[4:8] == b"ftyp"


def _parece_html(b):
    h = b[:300].lstrip().lower()
    return h.startswith(b"<html") or h.startswith(b"<!doctype") or b"<html" in h[:120] or h.startswith(b"<head")


def testar_link_rapido(url):
    """Range GET nos primeiros bytes: aceita MP4/HLS/TS e rejeita HTML/erro."""
    if not url:
        return False
    st, hdr, body = http_get_r(url, extra_headers={"Range": "bytes=0-2047"},
                               site=url.startswith(BASE_URL), timeout=TIMEOUT,
                               limit=2048, tentativas=3, intervalo=0.12)
    if st not in (200, 206) or not body:
        return False
    if _parece_html(body):
        return False
    ct = (hdr.get("Content-Type") or hdr.get("content-type") or "").lower()
    if _parece_video_mp4(body):
        return True
    if body.lstrip().startswith(b"#EXTM3U"):
        return True
    if url.lower().split("?")[0].endswith(".m3u8") and b"#EXTM3U" in body[:200]:
        return True
    if len(body) > 0 and body[0:1] == b"\x47" and ("mp2t" in ct or len(body) > 188):
        return True
    if "video/" in ct and len(body) > 100:
        return True
    if "mpegurl" in ct:
        return True
    return False


def testar_link_profundo(url):
    """ffprobe: precisa decodificar video e audio (arquivo real, nao HTML)."""
    if not VALIDAR_PROFUNDO or not shutil.which("ffprobe"):
        return testar_link_rapido(url)
    cmd = ["ffprobe", "-v", "error", "-rw_timeout", "20000000",
           "-headers", "User-Agent: %s\r\n" % UA,
           "-show_entries", "stream=codec_type", "-of", "json", url]
    try:
        _pacing(urllib.parse.urlparse(url).netloc, 0.15)
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
        if p.returncode != 0:
            return False
        j = json.loads(p.stdout or "{}")
        tipos = {s.get("codec_type") for s in j.get("streams", [])}
        return "video" in tipos
    except Exception as e:
        dbg("ffprobe erro: %s" % e)
        return False


# --------------------------------------------------------------------------- #
# Fontes de stream
# --------------------------------------------------------------------------- #
RESOLVEDORES = [
    "best-stream-resolve",
    "zeus-resolve",
    "redeflix-resolve",
    "bscine-resolve",
    "pomfy-resolve",
    "froststream-resolve",
    "fenixflix-resolve",
]

BRFLIX_DISPONIVEL = not SEM_BRFLIX
_BRFLIX_403 = 0


def _abs_url(u):
    if not u:
        return ""
    u = u.strip()
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("/"):
        return BASE_URL + u
    if u.startswith("http"):
        return u
    return ""


def candidatos_de_resposta(data):
    """Extrai candidatos de stream da resposta do resolvedor do BRFLIX."""
    out = []
    if not isinstance(data, dict):
        return out

    def add(obj, tipo_padrao=""):
        if not isinstance(obj, dict):
            return
        u = _abs_url(obj.get("url") or obj.get("rawUrl") or obj.get("src"))
        if not u:
            return
        out.append({
            "url": u,
            "type": (obj.get("type") or tipo_padrao or "").lower(),
            "provider": obj.get("provider") or obj.get("label") or "BRFlix",
            "dubbed": obj.get("dubbed"),
            "fonte": "brflix",
        })

    add(data)
    for c in (data.get("candidates") or []):
        add(c)
    for s in (data.get("streams") or data.get("directStreams") or []):
        add(s)
    return out


def filtrar_candidatos(cands, pref_dublado=True):
    """Tira iframes/youtube e ordena por audio + tipo (hls/mp4)."""
    bons = []
    vistos = set()
    for c in cands:
        u = c["url"]
        low = u.lower()
        if u in vistos:
            continue
        if any(x in low for x in ("youtube.com/embed", "youtube-nocookie.com/embed",
                                  "rickroll", "rick_astley", "honeypot", "error.txt")):
            continue
        if c.get("type") == "iframe" or c.get("type") == "trailer":
            continue
        vistos.add(u)
        bons.append(c)
    if not bons:
        return []

    def rank(c):
        u = c["url"].lower()
        eh_hls = 0 if (c.get("type") == "hls" or ".m3u8" in u or "/stream-hls/" in u) else 1
        audio_ok = 0 if c.get("dubbed") is pref_dublado else 1
        return (audio_ok, eh_hls)

    bons.sort(key=rank)
    return bons


def candidatos_brflix(f, pref_dublado=True):
    """Resolvedores do proprio BRFLIX (funcionam no Brasil)."""
    global BRFLIX_DISPONIVEL
    if not BRFLIX_DISPONIVEL:
        return []
    base_q = {"mediaType": "movie", "tmdbId": str(f["id"]), "hq": "0",
              "dubbed": "1" if pref_dublado else "0"}
    if f.get("imdb"):
        base_q["imdbId"] = f["imdb"]
    qs = urllib.parse.urlencode(base_q)

    global _BRFLIX_403
    todos = []
    for ep in RESOLVEDORES:
        st, _h, body = http_get_r("%s/%s?%s" % (BASE_URL, ep, qs),
                                  extra_headers={"X-Brflix-Enc": "1"},
                                  tentativas=2, intervalo=0.08)
        if st == 403:
            # pode ser bloqueio por pais (IP fora do Brasil) ou apenas este filme
            _BRFLIX_403 += 1
            if _BRFLIX_403 >= 8:
                BRFLIX_DISPONIVEL = False
                log("  [brflix] 403 repetido (%d) -> sigo apenas com FenixFlix nesta execucao." % _BRFLIX_403)
            return []
        if st == 200:
            _BRFLIX_403 = 0
        if st != 200:
            continue
        data = parse_stream_payload(body)
        if not data:
            continue
        if isinstance(data, dict) and data.get("ok") is False:
            continue
        todos.extend(filtrar_candidatos(candidatos_de_resposta(data), pref_dublado))
        if ep == "best-stream-resolve" and todos:
            # o melhor resolvedor ja deu resposta direta
            break
    return todos


def _rank_resolucao(res):
    r = str(res or "").lower()
    for nome, nota in (("1080", 0), ("720", 1), ("480", 2), ("2160", 3), ("4k", 3), ("360", 4)):
        if nome in r:
            return nota
    return 5


def candidatos_fenix(f, pref_dublado=True):
    """API publica FenixFlix (lista de fontes) - funciona de qualquer pais."""
    chave = f.get("imdb") or f["id"]
    d = get_json(FENIX_API % chave, site=False, tentativas=4)
    if not isinstance(d, dict):
        return []
    streams = d.get("streams") or []
    out = []
    for s in streams:
        if not isinstance(s, dict):
            continue
        u = _abs_url(s.get("url"))
        if not u:
            continue
        aud = s.get("audioLanguages") or []
        titulo = (s.get("title") or "").lower()
        tem_pt = ("pt-BR" in aud or "pt" in [str(a).lower() for a in aud]
                  or "dublado" in titulo or "portugu" in titulo)
        if pref_dublado and not tem_pt:
            continue
        if (not pref_dublado) and tem_pt and "legendado" not in titulo:
            continue
        res = s.get("resolution") or ""
        tipo = "hls" if ".m3u8" in u.lower() else "mp4"
        host = (s.get("title") or "").split("\n")[-1].strip()
        out.append({
            "url": u,
            "type": tipo,
            "provider": (s.get("name") or "FenixFlix") + ((" " + host) if host else ""),
            "dubbed": True if tem_pt else False,
            "resolucao": res,
            "fonte": "fenix",
            "_rank": _rank_resolucao(res),
        })
    out.sort(key=lambda c: c["_rank"])
    if not out:
        # nenhum stream no audio pedido: usa qualquer audio disponivel (fallback)
        for s in streams:
            if not isinstance(s, dict):
                continue
            u = _abs_url(s.get("url"))
            if not u:
                continue
            out.append({
                "url": u,
                "type": "hls" if ".m3u8" in u.lower() else "mp4",
                "provider": (s.get("name") or "FenixFlix"),
                "dubbed": False,
                "resolucao": s.get("resolution") or "",
                "fonte": "fenix",
                "_rank": _rank_resolucao(s.get("resolution")),
            })
        out.sort(key=lambda c: c["_rank"])
    return out


def resolver_filme(f, pref_dublado=True, max_testes=8):
    """Monta a lista de candidatos (BRFLIX + FenixFlix) e escolhe o melhor pelo rank.

    A sondagem dos links e feita depois, em ritmo lento (validar_links), para nao
    disparar o bloqueio anti-abuso do servidor de streams.
    """
    cands = []
    cands.extend(candidatos_brflix(f, pref_dublado))
    cands.extend(candidatos_fenix(f, pref_dublado))
    if not cands:
        return f
    alts, vistos = [], set()
    for c in cands:
        u = c.get("url")
        if not u or u in vistos:
            continue
        vistos.add(u)
        alts.append({"url": u, "provider": c.get("provider") or "",
                     "fonte": c.get("fonte") or "", "type": c.get("type") or ""})
        if len(alts) >= max_testes:
            break
    if not alts:
        return f
    f["alts"] = alts
    f["url"] = alts[0]["url"]
    f["provider"] = alts[0]["provider"]
    f["fonte"] = alts[0]["fonte"]
    f["stream_type"] = alts[0]["type"]
    dbg("  %s -> %s (%s/%s)" % (f["name"], f["url"][:90], f["provider"], f["fonte"]))
    return f


def resolver_todos(filmes):
    pref = AUDIO != "legendado"
    log("Resolvendo streams de %d filmes (audio: %s)..." %
        (len(filmes), "dublado" if pref else "legendado"))
    ok = 0
    usados = {}
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(resolver_filme, f, pref): f for f in filmes}
        for i, fut in enumerate(as_completed(futs), 1):
            f = futs[fut]
            try:
                fut.result()
            except Exception as e:
                dbg("resolve erro %s: %s" % (f.get("name"), e))
            if f.get("url"):
                ok += 1
                usados[f.get("fonte", "?")] = usados.get(f.get("fonte", "?"), 0) + 1
            if i % 25 == 0 or i == len(filmes):
                log("  ... %d/%d (com link: %d)" % (i, len(filmes), ok))
    log("Filmes com link escolhido: %d / %d  (fontes: %s)" % (ok, len(filmes), usados))
    return filmes


# --------------------------------------------------------------------------- #
# Validacao profunda / estado / M3U
# --------------------------------------------------------------------------- #
BANIDO = False


def _body_banido(body):
    b = (body or b"")[:600].lower()
    return (b"suspended" in b or b"banido" in b or b"anti_attack" in b
            or b"anti-attack" in b or b"rate limit" in b)


def _link_valido(url, st, hdr, body):
    if st not in (200, 206) or not body:
        return False
    if _parece_html(body):
        return False
    ct = (hdr.get("Content-Type") or hdr.get("content-type") or "").lower()
    if _parece_video_mp4(body) or body.lstrip().startswith(b"#EXTM3U"):
        return True
    if "mpegurl" in ct or "video/" in ct:
        return True
    if body[0:1] == b"\x47" and len(body) > 188:
        return True
    return False


def validar_links(filmes):
    """Teste rapido (Range GET) em ritmo lento: no maximo N links por rodada.

    Se um link nao responde, tenta os candidatos alternativos do filme.
    Se o servidor pedir pausa (anti-abuso), a validacao e adiada sem penalizar ninguem.
    """
    global BANIDO
    status = {}
    if not VALIDAR:
        return status
    maximo = int(os.environ.get("BRFLIX_VALIDAR_MAX", "40") or 0)
    # prioridade: links novos/ainda nao testados, depois os que falharam
    alvos = [f for f in filmes if f.get("url")]
    alvos.sort(key=lambda f: (1 if f.get("teste_em") else 0, int(f.get("falhas", 0))))
    log("Testando ate %s links nesta rodada (ritmo lento anti-bloqueio)..." %
        (maximo if maximo else "todos"))
    feitos = 0
    for f in alvos:
        if BANIDO or (maximo and feitos >= maximo):
            break
        u = f["url"]
        st, hdr, body = http_get_r(u, extra_headers={"Range": "bytes=0-2047"},
                                   site=u.startswith(BASE_URL), limit=2048,
                                   tentativas=1, intervalo=0.9)
        feitos += 1
        if _body_banido(body):
            BANIDO = True
            log("  [aviso] servidor de streams pediu pausa (anti-abuso). "
                "Validacao adiada para a proxima rodada; nenhum filme foi penalizado.")
            break
        ok = _link_valido(u, st, hdr, body)
        for alt in (f.get("alts") or [])[1:4]:
            if ok or BANIDO:
                break
            au = alt.get("url")
            if not au or au == u:
                continue
            feitos += 1
            st2, h2, b2 = http_get_r(au, extra_headers={"Range": "bytes=0-2047"},
                                     site=au.startswith(BASE_URL), limit=2048,
                                     tentativas=1, intervalo=0.9)
            if _body_banido(b2):
                BANIDO = True
                log("  [aviso] servidor de streams pediu pausa (anti-abuso).")
                break
            if _link_valido(au, st2, h2, b2):
                ok = True
                f["url"] = au
                f["provider"] = alt.get("provider", "")
                f["fonte"] = alt.get("fonte", "")
                break
        f["_testado"] = True
        status[f["url"]] = ok
        if not ok:
            log("  [teste falhou] %s" % f["name"])
    ok_n = sum(1 for v in status.values() if v)
    log("Links testados: %d | ok: %d | falhas: %d" %
        (len(status), ok_n, len(status) - ok_n))
    return status


def carregar_estado():
    if not os.path.exists(ESTADO_JSON):
        return {}
    try:
        with open(ESTADO_JSON, "r", encoding="utf-8") as fp:
            d = json.load(fp)
        if not isinstance(d, dict):
            return {}
        if d and not any(k.startswith("filme:") for k in d):
            log("[aviso] estado anterior de outra fonte ignorado.")
            return {}
        return d
    except Exception:
        return {}


def salvar_estado(estado):
    with open(ESTADO_JSON, "w", encoding="utf-8") as fp:
        json.dump(estado, fp, ensure_ascii=False, indent=2)


def reconciliar(catalogo, estado, status_map):
    agora = int(time.time())
    final, novo = [], {}

    for c in catalogo:
        chave = "filme:%s" % c["id"]
        prev = estado.get(chave, {})
        url = c.get("url") or prev.get("url") or ""
        if not url:
            continue
        if c.get("url") and c.get("url") in status_map:
            ok = status_map[c.get("url")]
        else:
            ok = True
        falhas = 0 if ok else int(prev.get("falhas", 0)) + 1
        reg = {
            "name": c["name"], "logo": c.get("logo", ""),
            "category": c.get("category", "Geral"),
            "duration": c.get("duration", 0),
            "imdb": c.get("imdb", ""), "url": url,
            "provider": c.get("provider", prev.get("provider", "")),
            "fonte": c.get("fonte", prev.get("fonte", "")),
            "falhas": falhas, "visto_em": agora,
            "teste_em": agora if c.get("_testado") else prev.get("teste_em"),
            "alts": c.get("alts") or prev.get("alts") or [],
        }
        if falhas < MAX_FALHAS:
            novo[chave] = reg
            # link que falhou no teste de agora fica fora desta lista,
            # mas segue no estado para ser testado nas proximas rodadas
            if ok:
                final.append({**c, "url": url, "falhas": falhas})
            else:
                log("  [falhou teste] %s - fora da lista nesta rodada (%d/%d)" %
                    (c["name"], falhas, MAX_FALHAS))
        else:
            log("  [removido] %s (%d falhas)" % (c["name"], falhas))

    for chave, ant in estado.items():
        if chave in novo:
            continue
        falhas = int(ant.get("falhas", 0)) + 1
        ant = {**ant, "falhas": falhas}
        if falhas < MAX_FALHAS and ant.get("url"):
            novo[chave] = ant
            final.append({
                "name": ant.get("name", "Filme"), "url": ant.get("url", ""),
                "logo": ant.get("logo", ""), "category": ant.get("category", "Geral"),
                "duration": ant.get("duration", 0), "falhas": falhas,
            })
        elif falhas >= MAX_FALHAS:
            log("  [removido] %s (sumiu %d rodadas)" % (ant.get("name", "?"), falhas))
    return final, novo


def escrever_m3u(filmes):
    filmes = sorted([f for f in filmes if f.get("url")],
                    key=lambda c: (c.get("category", "").lower(), c["name"].lower()))
    linhas = ["#EXTM3U", "#EXTSIZE:medium"]
    for c in filmes:
        logo = (c.get("logo") or "").replace('"', "")
        nome = c["name"].replace('"', "'")
        cat = (c.get("category") or "Geral").replace('"', "'")
        dur = int(c.get("duration") or 0)
        dstr = _fmt_duracao(dur)
        titulo = ("%s (%s)" % (nome, dstr)) if dstr else nome
        attrs = 'tvg-name="%s" group-title="%s" content-type="video"' % (nome, cat)
        if logo:
            attrs = 'tvg-logo="%s" %s' % (logo, attrs)
        extinf = dur if dur > 0 else -1
        linhas.append("#EXTINF:%s %s,%s" % (extinf, attrs, titulo))
        linhas.append(c["url"])
    os.makedirs(os.path.dirname(SAIDA_M3U), exist_ok=True)
    with open(SAIDA_M3U, "w", encoding="utf-8") as fp:
        fp.write("\n".join(linhas) + "\n")
    return len(filmes)


def salvar_relatorio(extra=None):
    try:
        with open(RELATORIO, "w", encoding="utf-8") as fp:
            fp.write("\n".join(LOG_LINHAS) + "\n")
            if extra:
                fp.write("\n" + extra + "\n")
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main():
    log("=" * 64)
    log("BRFLIX - Gerador M3U de FILMES (VOD) -> SS IPTV")
    log("Fonte do catalogo: https://brflix.lat/#/")
    log("Teste de reproducao: %s | ffprobe: %s" % (VALIDAR, VALIDAR_PROFUNDO))
    log("=" * 64)

    estado = carregar_estado()
    log("Estado anterior: %d filmes." % len(estado))

    filmes, genre_map = buscar_catalogo()
    if LIMITE > 0:
        filmes = filmes[:LIMITE]
        log("[teste] BRFLIX_LIMITE=%d -> usando os %d primeiros filmes." % (LIMITE, len(filmes)))
    if not filmes:
        log("[protecao] Catalogo vazio; mantendo lista atual.")
        final = [{"name": v.get("name", "Filme"), "url": v.get("url", ""),
                  "logo": v.get("logo", ""), "category": v.get("category", "Geral"),
                  "duration": v.get("duration", 0)} for v in estado.values() if v.get("url")]
        n = escrever_m3u(final)
        log("Mantidos: %d filmes." % n)
        salvar_relatorio()
        return

    completar_detalhes(filmes, genre_map)
    for f in filmes:
        if f.get("poster"):
            p = f["poster"]
            f["logo"] = p if p.startswith("http") else "https://image.tmdb.org/t/p/w500" + p
        else:
            f["logo"] = ""

    reaproveitados = 0
    for f in filmes:
        prev = estado.get("filme:%s" % f["id"])
        if prev and prev.get("url") and not f.get("url"):
            f["url"] = prev["url"]
            f["provider"] = prev.get("provider", "")
            f["fonte"] = prev.get("fonte", "")
            reaproveitados += 1
    if reaproveitados:
        log("Links reaproveitados do estado: %d" % reaproveitados)

    pendentes = [f for f in filmes if not f.get("url")]
    if pendentes:
        resolver_todos(pendentes)
    log("Resolvedor BRFLIX ativo nesta execucao: %s" % ("sim" if BRFLIX_DISPONIVEL else "nao (usado FenixFlix)"))

    resolvidos_novos = sum(1 for f in filmes if f.get("url"))
    if resolvidos_novos == 0:
        log("[protecao] Nenhum filme resolveu link nesta execucao.")
        log("           Nada foi alterado; a lista/estado anteriores foram mantidos.")
        if estado:
            final = [{"name": v.get("name", "Filme"), "url": v.get("url", ""),
                      "logo": v.get("logo", ""), "category": v.get("category", "Geral"),
                      "duration": v.get("duration", 0)} for v in estado.values() if v.get("url")]
            escrever_m3u(final)
        salvar_relatorio()
        return

    status_map = {}
    if VALIDAR:
        status_map = validar_links(filmes)
        ok = sum(1 for v in status_map.values() if v)
        total_urls = len([f for f in filmes if f.get("url")])
        if status_map and total_urls and ok == 0:
            log("[protecao] Nenhum link testado passou. Nao penalizo nesta rodada.")
            status_map = {}
        elif status_map and total_urls and ok < max(1, len(status_map) // 3):
            log("[protecao] Poucos links ok (%d/%d). Nao penalizo nesta rodada." % (ok, len(status_map)))
            status_map = {}

    final, novo_estado = reconciliar(filmes, estado, status_map)
    salvar_estado(novo_estado)
    n = escrever_m3u(final)

    cats, fontes = {}, {}
    for c in final:
        cats[c["category"]] = cats.get(c["category"], 0) + 1
        fontes[c.get("fonte") or "?"] = fontes.get(c.get("fonte") or "?", 0) + 1
    log("-" * 64)
    log("Lista: %s" % SAIDA_M3U)
    log("Filmes: %d  |  Categorias: %d  |  Fontes: %s" % (n, len(cats), fontes))
    for k in sorted(cats):
        log("   - %-28s %d" % (k, cats[k]))
    log("=" * 64)
    log("SS IPTV: tamanho dos blocos -> Medio (a lista ja traz #EXTSIZE:medium)")
    log("=" * 64)
    salvar_relatorio()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(1)
