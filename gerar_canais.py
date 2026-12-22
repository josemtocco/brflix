#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Lista extra: CANAIS AO VIVO do BRFLIX (brflix.lat) para o SS IPTV.

Fonte: https://brflix.lat  (/api/live/channels)
Sinal: https://brflix.lat/api/live/resolve/<id>  (resposta criptografada AES-GCM)

Nomes, categorias e logos vem exatamente como estao no site.
Esta coleta funciona de qualquer pais (nao so no Brasil).

Uso:
  python gerar_canais.py

Variaveis de ambiente:
  BRFLIX_DEBUG=1
  VALIDAR_STREAMS=1|0
  BRFLIX_LIMITE=N   (para testes rapidos)
  BRFLIX_PROXY=http://...
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gerar_m3u as g  # reaproveita HTTP, AES-GCM e helpers

BASE_URL = "https://brflix.lat"
AQUI = os.path.dirname(os.path.abspath(__file__))
SAIDA_M3U = os.path.join(AQUI, "playlists", "brflix_canais.m3u")
ESTADO_JSON = os.path.join(AQUI, "estado_canais.json")

MAX_FALHAS = 3
VALIDAR = os.environ.get("VALIDAR_STREAMS", "1") != "0"
LIMITE = int(os.environ.get("BRFLIX_LIMITE", "0") or 0)


def log(m):
    print(m, flush=True)


def dbg(m):
    if g.DEBUG:
        print("[debug] " + m, flush=True)


def get_channels():
    st, _hdrs, body = g.http_get(BASE_URL + "/api/live/channels")
    if st != 200:
        log("[erro] /api/live/channels HTTP %s" % st)
        return []
    try:
        d = json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return []
    chans = d.get("data") or d.get("channels") or []
    return [c for c in chans if isinstance(c, dict) and c.get("id")]


def resolver_canal(ch):
    cid = ch.get("id")
    st, _hdrs, body = g.http_get("%s/api/live/resolve/%s" % (BASE_URL, urllib.parse.quote(str(cid))),
                          extra_headers={"X-Brflix-Enc": "1"})
    if st != 200:
        dbg("canal %s HTTP %s" % (cid, st))
        return ch
    data = g.parse_stream_payload(body)
    if not isinstance(data, dict) or not data.get("ok"):
        dbg("canal %s sem sinal: %s" % (cid, (data or {}).get("error")))
        return ch

    cands = []
    for s in (data.get("directStreams") or []):
        if not isinstance(s, dict):
            continue
        raw = (s.get("rawUrl") or "").strip()
        prox = (s.get("url") or "").strip()
        prox_abs = g._abs_url(prox)
        cands.append({
            "url": raw,
            "proxy": prox_abs,
            "type": (s.get("type") or "hls").lower(),
            "label": s.get("label") or s.get("provider") or "",
            "provider": s.get("provider") or "",
        })
    # fallbacks
    for key in ("rawStreamUrl", "streamUrl", "hlsUrl"):
        u = (data.get(key) or "").strip()
        if u:
            cands.append({"url": g._abs_url(u) if u.startswith("/") else u,
                          "proxy": g._abs_url(u) if u.startswith("/") else "",
                          "type": "hls", "label": "", "provider": data.get("provider") or ""})

    escolhido = None
    for c in cands:
        if c.get("type") == "iframe":
            continue
        if c.get("url", "").startswith("http") or c.get("proxy", "").startswith("http"):
            escolhido = c
            break
    if escolhido:
        # prefere o link direto (raw) quando existir; senao usa o proxy do site
        ch["url"] = escolhido.get("url") or escolhido.get("proxy")
        ch["url_proxy"] = escolhido.get("proxy") or ""
        ch["provider"] = escolhido.get("provider") or escolhido.get("label") or ""
    return ch


def resolver_todos(chans):
    log("Resolvendo sinal de %d canais..." % len(chans))
    ok = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(resolver_canal, c): c for c in chans}
        for i, fut in enumerate(as_completed(futs), 1):
            c = futs[fut]
            try:
                fut.result()
            except Exception as e:
                dbg("erro %s: %s" % (c.get("name"), e))
            if c.get("url"):
                ok += 1
            if i % 25 == 0 or i == len(chans):
                log("  ... %d/%d (com sinal: %d)" % (i, len(chans), ok))
            time.sleep(0.02)
    log("Canais com sinal: %d / %d" % (ok, len(chans)))
    return chans


def carregar_estado():
    if not os.path.exists(ESTADO_JSON):
        return {}
    try:
        with open(ESTADO_JSON, "r", encoding="utf-8") as fp:
            d = json.load(fp)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def salvar_estado(estado):
    with open(ESTADO_JSON, "w", encoding="utf-8") as fp:
        json.dump(estado, fp, ensure_ascii=False, indent=2)


def reconciliar(canais, estado, status_map):
    agora = int(time.time())
    final, novo = [], {}
    for c in canais:
        cid = str(c["id"])
        prev = estado.get(cid, {})
        url = c.get("url") or prev.get("url") or ""
        if not url:
            continue
        ok = status_map.get(c.get("url"), True) if c.get("url") else True
        falhas = 0 if ok else int(prev.get("falhas", 0)) + 1
        reg = {
            "name": c.get("name") or prev.get("name") or cid,
            "logo": c.get("logo_url") or c.get("logo") or prev.get("logo", ""),
            "category": c.get("category") or prev.get("category") or "Geral",
            "url": url, "provider": c.get("provider") or prev.get("provider", ""),
            "falhas": falhas, "visto_em": agora,
        }
        novo[cid] = reg
        if falhas < MAX_FALHAS:
            final.append(reg)
        else:
            log("  [removido] %s (%d falhas)" % (reg["name"], falhas))
    for cid, ant in estado.items():
        if cid in novo:
            continue
        falhas = int(ant.get("falhas", 0)) + 1
        ant = {**ant, "falhas": falhas}
        if falhas < MAX_FALHAS and ant.get("url"):
            novo[cid] = ant
            final.append({"name": ant.get("name", "Canal"), "url": ant.get("url", ""),
                          "logo": ant.get("logo", ""), "category": ant.get("category", "Geral"),
                          "provider": ant.get("provider", "")})
        elif falhas >= MAX_FALHAS:
            log("  [removido] %s (sumiu %d rodadas)" % (ant.get("name", "?"), falhas))
    return final, novo


def escrever_m3u(canais):
    canais = sorted([c for c in canais if c.get("url")],
                    key=lambda c: (c.get("category", "").lower(), c["name"].lower()))
    linhas = ["#EXTM3U", "#EXTSIZE:medium"]
    for c in canais:
        logo = (c.get("logo") or "").replace('"', "")
        nome = c["name"].replace('"', "'")
        cat = (c.get("category") or "Geral").replace('"', "'")
        attrs = 'tvg-name="%s" group-title="%s" content-type="video"' % (nome, cat)
        if logo:
            attrs = 'tvg-logo="%s" %s' % (logo, attrs)
        linhas.append("#EXTINF:-1 %s,%s" % (attrs, nome))
        linhas.append(c["url"])
    os.makedirs(os.path.dirname(SAIDA_M3U), exist_ok=True)
    with open(SAIDA_M3U, "w", encoding="utf-8") as fp:
        fp.write("\n".join(linhas) + "\n")
    return len(canais)


def stream_ok_canal(url):
    """Confere se o link responde um manifesto/segmento valido."""
    if not url:
        return False
    st, _hdrs, body = g.http_get(url, timeout=20, site=False, limit=2048)
    if st != 200 or not body:
        return False
    head = body[:500].lstrip().lower()
    if head.startswith(b"<html") or head.startswith(b"<!doctype") or b"<html" in head[:120]:
        return False
    return True


def validar_todos(canais):
    alvos = [c["url"] for c in canais if c.get("url")]
    if not alvos:
        return {}
    log("Validando %d sinais..." % len(alvos))
    status = {}
    with ThreadPoolExecutor(max_workers=12) as ex:
        futs = {ex.submit(stream_ok_canal, u): u for u in alvos}
        for fut in as_completed(futs):
            u = futs[fut]
            try:
                status[u] = fut.result()
            except Exception:
                status[u] = False
    ok = sum(1 for v in status.values() if v)
    log("Sinais online: %d / %d" % (ok, len(alvos)))
    return status


def main():
    log("=" * 64)
    log("Gerador M3U — CANAIS AO VIVO BRFLIX → SS IPTV")
    log("Fonte: https://brflix.lat  (/api/live/channels)")
    log("=" * 64)

    estado = carregar_estado()
    log("Estado anterior: %d canais." % len(estado))

    canais = get_channels()
    if LIMITE:
        canais = canais[:LIMITE]
    log("Canais no site: %d" % len(canais))
    if not canais:
        log("[protecao] Lista vazia; mantendo playlist atual.")
        final = [v for v in estado.values() if v.get("url")]
        escrever_m3u(final)
        return

    canais = resolver_todos(canais)

    status_map = {}
    if VALIDAR:
        status_map = validar_todos(canais)
        ok = sum(1 for v in status_map.values() if v)
        if ok == 0:
            log("[protecao] Nenhum sinal respondeu; nao penalizo.")
            status_map = {c["url"]: True for c in canais if c.get("url")}
        elif ok < max(1, len([c for c in canais if c.get("url")]) // 4):
            log("[protecao] Poucos online; nao penalizo nesta rodada.")
            status_map = {c["url"]: True for c in canais if c.get("url")}

    final, novo = reconciliar(canais, estado, status_map)
    salvar_estado(novo)
    n = escrever_m3u(final)

    cats = {}
    for c in final:
        cats[c.get("category", "Geral")] = cats.get(c.get("category", "Geral"), 0) + 1
    log("-" * 64)
    log("Lista: %s" % SAIDA_M3U)
    log("Canais: %d  |  Categorias: %d" % (n, len(cats)))
    for k in sorted(cats):
        log("   - %-24s %d" % (k, cats[k]))
    log("=" * 64)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(1)
