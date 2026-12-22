#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Gerador de lista M3U de FILMES (VOD) do BRFLIX para o SS IPTV.

Fonte: https://brflix.lat/#/   (portal de filmes/series/animes)
Catalogo:  https://brflix.lat/tmdb-cached/*   (API publica do proprio portal)
Streams:   https://brflix.lat/best-stream-resolve (+ zeus/redeflix/bscine/pomfy...)

Como funciona:
  1. Le os generos em /tmdb-cached/genre/movie/list
  2. Varre /tmdb-cached/discover/movie (paginas 1..30, igual ao site) e
     mantem somente itens com _brflix_status == "available"
  3. Busca detalhes (duracao, generos, ano) e o imdb_id de cada filme
  4. Resolve o link de cada filme pelo resolvedor do proprio BRFLIX
  5. Valida os links, aplica a regra das 3 falhas e grava a M3U

* Os resolvedores de stream do BRFLIX respondem 403 fora do Brasil.
  Rode no Brasil (rodar_no_brasil.bat) ou com um proxy brasileiro em BRFLIX_PROXY.
  Quando a resolucao esta bloqueada o script preserva a lista/estado anteriores.

Uso:
  python gerar_m3u.py

Variaveis de ambiente:
  BRFLIX_AUDIO=dublado|legendado  (padrao: dublado, como no site)
  BRFLIX_PAGINAS=N               (limite de paginas do discover; padrao 30)
  BRFLIX_PROXY=http://...        (proxy brasileiro opcional)
  VALIDAR_STREAMS=1|0            (padrao 1)
  BRFLIX_DEBUG=1                 (log detalhado)
"""
from __future__ import annotations

import base64
import json
import os
import re
import ssl
import sys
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
AQUI = os.path.dirname(os.path.abspath(__file__))
SAIDA_M3U = os.path.join(AQUI, "playlists", "comandoplay.m3u")
ESTADO_JSON = os.path.join(AQUI, "estado_filmes.json")

MAX_FALHAS = 3
TIMEOUT = 25
WORKERS_RESOLVE = 8
WORKERS_VALIDAR = 12
DEBUG = os.environ.get("BRFLIX_DEBUG", "") == "1"
VALIDAR = os.environ.get("VALIDAR_STREAMS", "1") != "0"
AUDIO = os.environ.get("BRFLIX_AUDIO", "dublado").strip().lower()
MAX_PAGINAS = int(os.environ.get("BRFLIX_PAGINAS", "30") or 30)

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
        urllib.request.ProxyHandler({"http": _proxy, "https": _proxy}))
else:
    _opener = urllib.request.build_opener()
_opener_direct = urllib.request.build_opener()


def log(msg):
    print(msg, flush=True)


def dbg(msg):
    if DEBUG:
        print("[debug] " + msg, flush=True)


# --------------------------------------------------------------------------- #
# AES-256-GCM (payload criptografado do BRFLIX)
# --------------------------------------------------------------------------- #
def _aesgcm():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        return AESGCM
    except Exception:
        pass
    # tenta instalar uma vez (necessario apenas para descriptografar)
    if os.environ.get("BRFLIX_NO_PIP", "") != "1":
        try:
            import subprocess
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
def _headers(extra=None):
    h = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
        "Origin": BASE_URL,
        "Referer": BASE_URL + "/",
    }
    if extra:
        h.update(extra)
    return h


def http_get(url, extra_headers=None, timeout=TIMEOUT, use_proxy=True):
    """Devolve (status, bytes). status=-1 em erro de rede."""
    req = urllib.request.Request(url)
    for k, v in _headers(extra_headers).items():
        req.add_header(k, v)
    op = _opener if use_proxy else opener_direct
    try:
        with op.open(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except Exception:
            body = b""
        return e.code, body
    except Exception as e:
        dbg("GET %s -> %s" % (url[:110], e))
        return -1, str(e).encode("utf-8", "replace")


def get_json(path_or_url):
    url = path_or_url if path_or_url.startswith("http") else BASE_URL + path_or_url
    st, body = http_get(url)
    if st != 200:
        dbg("HTTP %s em %s" % (st, url[:120]))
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
        "acao": "Ação", "aventura": "Aventura", "animacao": "Animação",
        "comedia": "Comédia", "crime": "Crime", "documentario": "Documentário",
        "drama": "Drama", "familia": "Família", "fantasia": "Fantasia",
        "historia": "História", "terror": "Terror", "guerra": "Guerra",
        "infantil": "Infantil", "musica": "Música", "misterio": "Mistério",
        "romance": "Romance", "ficcao cientifica": "Ficção científica",
        "suspense": "Suspense", "cinema tv": "Cinema TV", "faroeste": "Faroeste",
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


def buscar_catalogo():
    """Le o discover de filmes do BRFLIX (mesmos filtros do site) e devolve lista."""
    gdata = get_json("/tmdb-cached/genre/movie/list?language=pt-BR") or {}
    genre_map = {g["id"]: g["name"] for g in gdata.get("genres", [])
                 if isinstance(g, dict) and g.get("id") is not None}
    log("Generos carregados: %d" % len(genre_map))

    filmes = {}
    pagina = 1
    total_paginas = MAX_PAGINAS
    while pagina <= min(total_paginas, MAX_PAGINAS):
        q = urllib.parse.urlencode({
            "sort_by": "popularity.desc",
            "page": pagina,
            "language": "pt-BR",
            "vote_count.gte": MIN_VOTE_COUNT,
            "without_keywords": BLOCKED_KEYWORDS,
        })
        d = get_json("/tmdb-cached/discover/movie?" + q)
        if not isinstance(d, dict):
            log("  [aviso] pagina %d sem resposta; parando." % pagina)
            break
        res = d.get("results") or []
        if pagina == 1:
            tp = d.get("total_pages") or 0
            total_paginas = min(tp if tp > 0 else MAX_PAGINAS, MAX_PAGINAS)
            log("Catalogo BRFLIX: %s paginas (~%s filmes)" %
                (d.get("total_pages"), d.get("total_results")))
        if not res:
            break
        novos = 0
        for it in res:
            if not isinstance(it, dict) or not it.get("id"):
                continue
            if explicit_content(it):
                continue
            status = it.get("_brflix_status")
            if status and status != "available":
                continue
            if it["id"] in filmes:
                continue
            filmes[it["id"]] = {
                "id": it["id"],
                "name": (it.get("title") or it.get("original_title") or "").strip(),
                "poster": it.get("poster_path") or "",
                "category": _tipo_categoria(None, it.get("genre_ids") or [], genre_map),
                "genre_ids": it.get("genre_ids") or [],
                "year": (it.get("release_date") or "")[:4],
                "vote": it.get("vote_average"),
                "status": status,
                "imdb": "",
                "duration": 0,
                "url": "",
            }
            novos += 1
        if pagina % 5 == 0 or pagina == 1:
            log("  pagina %d/%d: +%d (total %d)" % (pagina, total_paginas, novos, len(filmes)))
        if not res:
            break
        pagina += 1
        time.sleep(0.05)

    log("Filmes disponiveis no catalogo: %d" % len(filmes))
    return list(filmes.values()), genre_map


def completar_detalhes(filmes, genre_map):
    """Busca runtime, generos e imdb_id de cada filme (2 chamadas por filme)."""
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
        ext = get_json("/tmdb-cached/movie/%s/external_ids" % mid)
        if isinstance(ext, dict) and ext.get("imdb_id"):
            f["imdb"] = ext["imdb_id"]
        return f

    with ThreadPoolExecutor(max_workers=10) as ex:
        futs = [ex.submit(um, f) for f in filmes]
        for i, fut in enumerate(as_completed(futs), 1):
            try:
                fut.result()
            except Exception as e:
                dbg("detalhe falhou: %s" % e)
            if i % 100 == 0:
                log("  ... %d/%d" % (i, len(filmes)))
    return filmes


# --------------------------------------------------------------------------- #
# Resolucao de stream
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
    """Extrai candidatos de stream da resposta do resolvedor."""
    out = []
    if not isinstance(data, dict):
        return out

    def add(obj):
        if not isinstance(obj, dict):
            return
        u = _abs_url(obj.get("url") or obj.get("rawUrl") or obj.get("src"))
        if not u:
            return
        out.append({
            "url": u,
            "type": (obj.get("type") or "").lower(),
            "provider": obj.get("provider") or obj.get("label") or "",
            "dubbed": obj.get("dubbed"),
        })

    for c in (data.get("candidates") or []):
        add(c)
    add(data)
    for s in (data.get("streams") or data.get("directStreams") or []):
        add(s)
    return out


def escolher_candidato(cands, pref_dublado=True):
    """Escolhe o melhor candidato reproduzivel (HLS/MP4), respeitando audio."""
    bons = []
    for c in cands:
        u = c["url"].lower()
        if any(x in u for x in ("youtube.com/embed", "youtube-nocookie.com/embed",
                                "rickroll", "rick_astley", "honeypot", "error.txt")):
            continue
        if c.get("type") == "iframe":
            continue
        nativo = (c.get("type") in ("hls", "mp4") or ".m3u8" in u or ".mp4" in u
                  or "/hls/" in u or "stream-proxy" in u or "dynamic-proxy" in u
                  or "stream-hls" in u)
        if not nativo:
            continue
        bons.append(c)
    if not bons:
        return None
    # filtra por audio preferido se houver ambos
    mesmo_audio = [c for c in bons if c.get("dubbed") is pref_dublado]
    if mesmo_audio:
        bons = mesmo_audio
    # prefere hls, depois mp4
    bons.sort(key=lambda c: (0 if (c.get("type") == "hls" or ".m3u8" in c["url"].lower()) else 1))
    return bons[0]


def resolver_stream(f, pref_dublado=True):
    """Tenta todos os resolvedores do BRFLIX para um filme."""
    base_q = {"mediaType": "movie", "tmdbId": str(f["id"]), "hq": "0",
              "dubbed": "1" if pref_dublado else "0"}
    if f.get("imdb"):
        base_q["imdbId"] = f["imdb"]
    qs = urllib.parse.urlencode(base_q)

    bloqueado = False
    for ep in RESOLVEDORES:
        st, body = http_get("%s/%s?%s" % (BASE_URL, ep, qs),
                            extra_headers={"X-Brflix-Enc": "1"})
        if st == 403:
            return None, True   # geo-bloqueio / IP nao-BR
        if st != 200:
            continue
        data = parse_stream_payload(body)
        if not data:
            continue
        cand = escolher_candidato(candidatos_de_resposta(data), pref_dublado)
        if cand:
            f["url"] = cand["url"]
            f["provider"] = cand.get("provider") or ep
            f["stream_type"] = cand.get("type") or ""
            dbg("  %s -> %s (%s)" % (f["name"], cand["url"][:90], f.get("provider")))
            return f, bloqueado
        # tenta o audio alternativo apenas no primeiro resolvedor
        if ep == RESOLVEDORES[0]:
            alt_q = dict(base_q)
            alt_q["dubbed"] = "0" if pref_dublado else "1"
            st2, body2 = http_get("%s/%s?%s" % (BASE_URL, ep, urllib.parse.urlencode(alt_q)),
                                  extra_headers={"X-Brflix-Enc": "1"})
            if st2 == 403:
                return None, True
            if st2 == 200:
                d2 = parse_stream_payload(body2)
                c2 = escolher_candidato(candidatos_de_resposta(d2), pref_dublado)
                if c2:
                    f["url"] = c2["url"]
                    f["provider"] = c2.get("provider") or ep
                    f["stream_type"] = c2.get("type") or ""
                    return f, bloqueado
    return f, bloqueado


def resolver_todos(filmes):
    pref = AUDIO != "legendado"
    log("Resolvendo streams de %d filmes (audio: %s)..." %
        (len(filmes), "dublado" if pref else "legendado"))
    ok = 0
    bloqueado_vezes = 0
    with ThreadPoolExecutor(max_workers=WORKERS_RESOLVE) as ex:
        futs = {ex.submit(resolver_stream, f, pref): f for f in filmes}
        for i, fut in enumerate(as_completed(futs), 1):
            f = futs[fut]
            try:
                _, bloq = fut.result()
            except Exception as e:
                dbg("resolve erro %s: %s" % (f.get("name"), e))
                bloq = False
            if f.get("url"):
                ok += 1
            if bloq:
                bloqueado_vezes += 1
            if i % 25 == 0 or i == len(filmes):
                log("  ... %d/%d (com link: %d)" % (i, len(filmes), ok))
            if i >= 5 and ok == 0 and bloqueado_vezes >= 5:
                log("  [bloqueado] resolvedores responderam 403 (fora do Brasil). Parando.")
                for ff in filmes:
                    if not ff.get("url"):
                        ff["_bloqueado"] = True
                try:
                    ex.shutdown(wait=False, cancel_futures=True)
                except Exception:
                    pass
                break
            time.sleep(0.02)
    log("Streams resolvidos: %d / %d" % (ok, len(filmes)))
    return filmes


# --------------------------------------------------------------------------- #
# Validacao / estado / M3U
# --------------------------------------------------------------------------- #
def stream_ok(url):
    if not url:
        return False
    st, body = http_get(url, timeout=TIMEOUT)
    if st != 200 or not body:
        return False
    head = body[:400].lstrip().lower()
    if head.startswith(b"<html") or head.startswith(b"<!doctype") or b"<html" in head[:120]:
        return False
    return True


def validar_todos(filmes):
    status = {}
    alvos = [f["url"] for f in filmes if f.get("url")]
    if not alvos:
        return status
    log("Validando %d links..." % len(alvos))
    with ThreadPoolExecutor(max_workers=WORKERS_VALIDAR) as ex:
        futs = {ex.submit(stream_ok, u): u for u in alvos}
        for fut in as_completed(futs):
            u = futs[fut]
            try:
                status[u] = fut.result()
            except Exception:
                status[u] = False
    ok = sum(1 for v in status.values() if v)
    log("Links online: %d / %d" % (ok, len(alvos)))
    return status


def carregar_estado():
    if not os.path.exists(ESTADO_JSON):
        return {}
    try:
        with open(ESTADO_JSON, "r", encoding="utf-8") as fp:
            d = json.load(fp)
        if not isinstance(d, dict):
            return {}
        # formato antigo (chave = URL de outra fonte) -> ignora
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
        ok = status_map.get(c.get("url"), True) if c.get("url") else True
        falhas = 0 if ok else int(prev.get("falhas", 0)) + 1
        reg = {
            "name": c["name"], "logo": c.get("logo", ""),
            "category": c.get("category", "Geral"),
            "duration": c.get("duration", 0),
            "imdb": c.get("imdb", ""), "url": url,
            "provider": c.get("provider", prev.get("provider", "")),
            "falhas": falhas, "visto_em": agora,
        }
        novo[chave] = reg
        if falhas < MAX_FALHAS:
            final.append({**c, "url": url, "falhas": falhas})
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


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main():
    log("=" * 64)
    log("Gerador M3U VOD (Filmes) — BRFLIX → SS IPTV")
    log("Fonte: https://brflix.lat/#/")
    log("=" * 64)

    estado = carregar_estado()
    log("Estado anterior: %d filmes." % len(estado))

    filmes, genre_map = buscar_catalogo()
    if not filmes:
        log("[protecao] Catalogo vazio; mantendo lista atual.")
        final = [{"name": v.get("name", "Filme"), "url": v.get("url", ""),
                  "logo": v.get("logo", ""), "category": v.get("category", "Geral"),
                  "duration": v.get("duration", 0)} for v in estado.values() if v.get("url")]
        n = escrever_m3u(final)
        log("Mantidos: %d filmes." % n)
        return

    completar_detalhes(filmes, genre_map)
    for f in filmes:
        if f.get("poster"):
            p = f["poster"]
            f["logo"] = p if p.startswith("http") else "https://image.tmdb.org/t/p/w500" + p
        else:
            f["logo"] = ""

    # se ja existe link no estado, reaproveita para nao resolver de novo todo mundo
    reaproveitados = 0
    for f in filmes:
        prev = estado.get("filme:%s" % f["id"])
        if prev and prev.get("url") and not f.get("url"):
            f["url"] = prev["url"]
            f["provider"] = prev.get("provider", "")
            reaproveitados += 1
    if reaproveitados:
        log("Links reaproveitados do estado: %d" % reaproveitados)

    pendentes = [f for f in filmes if not f.get("url")]
    if pendentes:
        resolver_todos(pendentes)

    bloqueado = sum(1 for f in filmes if f.get("_bloqueado"))
    resolvidos_novos = sum(1 for f in pendentes if f.get("url"))
    if bloqueado and resolvidos_novos == 0:
        log("[protecao] Resolucao bloqueada neste IP (fora do Brasil).")
        log("           Nada foi alterado; a lista/estado anteriores foram mantidos.")
        if estado:
            final = [{"name": v.get("name", "Filme"), "url": v.get("url", ""),
                      "logo": v.get("logo", ""), "category": v.get("category", "Geral"),
                      "duration": v.get("duration", 0)} for v in estado.values() if v.get("url")]
            escrever_m3u(final)
        return

    status_map = {}
    if VALIDAR:
        status_map = validar_todos(filmes)
        ok = sum(1 for v in status_map.values() if v)
        if filmes and ok == 0 and any(f.get("url") for f in filmes):
            log("[protecao] Nenhum link respondeu. Nao penalizo nesta rodada.")
            status_map = {f["url"]: True for f in filmes if f.get("url")}
        elif filmes and ok < max(1, len([f for f in filmes if f.get("url")]) // 4):
            log("[protecao] Poucos online. Nao penalizo nesta rodada.")
            status_map = {f["url"]: True for f in filmes if f.get("url")}

    final, novo_estado = reconciliar(filmes, estado, status_map)
    salvar_estado(novo_estado)
    n = escrever_m3u(final)

    cats = {}
    for c in final:
        cats[c["category"]] = cats.get(c["category"], 0) + 1
    log("-" * 64)
    log("Lista: %s" % SAIDA_M3U)
    log("Filmes: %d  |  Categorias: %d" % (n, len(cats)))
    for k in sorted(cats):
        log("   - %-28s %d" % (k, cats[k]))
    log("=" * 64)
    log("SS IPTV: tamanho dos blocos -> Medio (a lista ja traz #EXTSIZE:medium)")
    log("=" * 64)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(1)
