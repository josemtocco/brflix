# Listas M3U BRFLIX (Filmes VOD + Canais ao vivo) para o SS IPTV

Projeto de geração automática de playlists a partir do site **BRFLIX**.

**Fonte principal (filmes):** https://brflix.lat/#/
**Fonte (canais ao vivo):** https://brflix.lat (aba Canais do app)

---

## O que o projeto entrega

| Arquivo | Conteúdo |
|---------|----------|
| `playlists/comandoplay.m3u` | **Filmes (VOD)** — catálogo do brflix.lat, agrupado por gênero |
| `playlists/brflix_canais.m3u` | **Canais ao vivo** do brflix.lat (categorias do site) |
| `estado_filmes.json` / `estado_canais.json` | Estado persistente (links, falhas, última visualização) |

Atributos SS IPTV incluídos: `content-type="video"` e `#EXTSIZE:medium`.
Cada filme traz `tvg-logo` (pôster), `group-title` (gênero) e duração (`#EXTINF:<segundos>` → barra de progresso e tempo).
A regra de remoção é a mesma do projeto anterior: **3 atualizações seguidas com falha**.

### Como a coleta funciona (brflix.lat)

- **Catálogo de filmes**: `https://brflix.lat/tmdb-cached/discover/movie` (páginas 1–30, mesmos filtros do site: `vote_count.gte=20`, sem conteúdo adulto, somente `_brflix_status = available`).
- **Detalhes**: `/tmdb-cached/movie/{id}` (duração, gêneros, ano) e `/tmdb-cached/movie/{id}/external_ids` (IMDb).
- **Links de stream**: resolvedores do próprio BRFLIX (`/best-stream-resolve`, `/zeus-resolve`, `/redeflix-resolve`, `/bscine-resolve`, `/pomfy-resolve`…), com resposta criptografada (AES-256-GCM) descriptografada pelo script.
- **Canais ao vivo**: `/api/live/channels` + `/api/live/resolve/<id>` (mesma criptografia).

> **Importante (geo):** os resolvedores de **filmes** do BRFLIX respondem **403 fora do Brasil**.
> Rode o `gerar_m3u.py` **no Brasil** (ou com um proxy brasileiro em `BRFLIX_PROXY`).
> Quando isso acontece o script **não altera** a lista/estado anteriores (proteção).
> A lista de **canais ao vivo funciona de qualquer país** (inclusive GitHub Actions).

---

## Como usar no Windows (Brasil)

1. Instale Python 3 (marque *Add to PATH*).
2. Extraia o zip em qualquer pasta.
3. Dê dois cliques em `rodar_no_brasil.bat`.
4. As listas saem em `playlists\comandoplay.m3u` e `playlists\brflix_canais.m3u`.

Na primeira execução o script instala a dependência `cryptography` automaticamente (para descriptografar as respostas do BRFLIX).

---

## Como colocar no GitHub

1. Suba estes arquivos para um repositório (privado).
2. **Settings → Actions → General → Workflow permissions** → *Read and write*.
3. Opcional: **Settings → Secrets → `BRFLIX_PROXY`** = um proxy/IP brasileiro (`http://user:pass@host:port`) para a resolução de filmes funcionar no GitHub Actions.
4. O workflow `.github/workflows/update.yml` roda a cada 6 horas (e pode ser disparado manualmente).

URLs das listas:

```
https://raw.githubusercontent.com/SEU_USUARIO/SEU_REPO/main/playlists/comandoplay.m3u
https://raw.githubusercontent.com/SEU_USUARIO/SEU_REPO/main/playlists/brflix_canais.m3u
```

No SS IPTV: ao adicionar a playlist, escolha tamanho de blocos **Médio** (a lista também já inclui `#EXTSIZE:medium`).
Depois de atualizar a lista, remova e adicione de novo a playlist para limpar o cache do app.

---

## Variáveis de ambiente

| Variável | Uso |
|----------|-----|
| `BRFLIX_AUDIO` | `dublado` (padrão, como no site) ou `legendado` |
| `BRFLIX_PAGINAS` | limite de páginas do catálogo de filmes (padrão 30) |
| `BRFLIX_PROXY` | proxy brasileiro opcional (`http://host:porta`) |
| `BRFLIX_LIMITE` | limita nº de canais (só para teste) |
| `VALIDAR_STREAMS` | `1` (padrão) valida os links por HTTP |
| `BRFLIX_DEBUG` | `1` para log detalhado |

---

## Estrutura

```
comandoplay/
├── gerar_m3u.py          # filme VOD (brflix.lat)
├── gerar_canais.py       # canais ao vivo (brflix.lat)
├── estado_filmes.json
├── estado_canais.json
├── playlists/
│   ├── comandoplay.m3u
│   └── brflix_canais.m3u
├── rodar_no_brasil.bat
├── .github/workflows/update.yml
└── README.md
```

---

Uso pessoal. Conteúdo e streams pertencem ao BRFLIX.
