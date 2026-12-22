# BRFLIX M3U — Filmes e Canais para SS IPTV

Projeto que gera listas M3U a partir do portal **https://brflix.lat/#/**:

| Arquivo | Conteúdo |
|---|---|
| `playlists/brflix.m3u` | **Filmes (VOD)** — catálogo do site (559 títulos), por gênero |
| `playlists/brflix_canais.m3u` | **Canais ao vivo** (108 canais sintonizáveis, 9 categorias) |
| `estado_filmes.json` / `estado_canais.json` | Estado persistente (link atual, falhas, data) |
| `relatorio_filmes.txt` | Relatório da última execução (para diagnóstico) |

Atualização automática a cada **6 horas** pelo GitHub Actions.

## Como os filmes são resolvidos (novo)

O catálogo vem de `/tmdb-cached/discover/movie` (páginas 1–30, **todas** as
disponíveis; o site entrega ~20 itens por página).

Para cada filme o gerador monta uma lista de links candidatos, por ordem:

1. **Resolvedores do próprio BRFLIX** — `/best-stream-resolve`, `/zeus-resolve`,
   `/redeflix-resolve`, `/bscine-resolve`, `/pomfy-resolve`,
   `/froststream-resolve`, `/fenixflix-resolve` (funcionam no Brasil).
2. **API pública FenixFlix** — `https://fenixflix.fenixhub.online/stream/movie/<imdb>.json`
   (lista de fontes com resolução e áudio; funciona de qualquer país).

O primeiro candidato é escolhido pelo ranque (áudio dublado → HLS/MP4 → 1080p
→ 720p) e fica guardado com **4 links alternativos** para troca automática se o
principal parar de responder.

### Teste dos links (sem tomar bloqueio)

* O teste é feito com `Range GET` nos primeiros bytes (aceita MP4 `ftyp`,
  HLS `#EXTM3U`, TS; rejeita página HTML/erro).
* Para não disparar o bloqueio anti-abuso do servidor de streaming, o teste é
  **lento e limitado**: 1 link por vez com ~0,9 s de intervalo e no máximo
  **40 links por rodada** (`BRFLIX_VALIDAR_MAX`). Os demais entram sem teste
  (cada rodada testa os próximos).
* Se o servidor responder "suspenso anti-ataque"/403, a validação é adiada e
  **ninguém é penalizado** naquela rodada.
* Um filme só sai da lista depois de **3 atualizações consecutivas com falha**
  (regra `MAX_FALHAS = 3`).

## Como usar

### no Windows (Brasil)

```
rodar_no_brasil.bat
```

Gera/atualiza as duas listas em `playlists\`. O log completo fica em
`relatorio_filmes.txt`.

### no GitHub

Suba o projeto no repositório. O workflow `.github/workflows/update.yml` roda a
cada 6 horas, gera as listas, testa e faz commit.

Opção: `Settings → Secrets → BRFLIX_PROXY` com um proxy brasileiro (`http://...`)
para que os resolvedores do BRFLIX também funcionem nas execuções do GitHub.

### no SS IPTV

Adicione as URLs:

```
https://raw.githubusercontent.com/SEU_USUARIO/SEU_REPO/main/playlists/brflix.m3u
https://raw.githubusercontent.com/SEU_USUARIO/SEU_REPO/main/playlists/brflix_canais.m3u
```

Tamanho dos blocos: **Médio** (as listas já trazem `#EXTSIZE:medium`).

## Variáveis de ambiente (`gerar_m3u.py`)

| Variável | Padrão | Função |
|---|---|---|
| `BRFLIX_AUDIO` | `dublado` | `dublado` ou `legendado` |
| `BRFLIX_PAGINAS` | todas | Limite de páginas do catálogo |
| `BRFLIX_LIMITE` | 0 | Processa só os N primeiros filmes (teste) |
| `BRFLIX_VALIDAR_MAX` | 40 | Máx. de links testados por rodada |
| `BRFLIX_WORKERS` | 6 | Paralelismo na resolução |
| `BRFLIX_SEM_BRFLIX` | 0 | Usa só FenixFlix |
| `BRFLIX_PROXY` | — | Proxy brasileiro opcional |
| `VALIDAR_STREAMS` | 1 | 0 desliga o teste de links |
| `BRFLIX_DEBUG` | 0 | Log detalhado |

## Estrutura

```
brflix/
├── gerar_m3u.py          # filmes (VOD)
├── gerar_canais.py       # canais ao vivo
├── rodar_no_brasil.bat
├── estado_filmes.json
├── estado_canais.json
├── playlists/
│   ├── brflix.m3u
│   └── brflix_canais.m3u
└── .github/workflows/update.yml
```
