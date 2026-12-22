@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

echo ============================================================
echo  BRFLIX - Gerador M3U para SS IPTV
echo  Fonte: https://brflix.lat/#/
echo  Rode este arquivo no BRASIL (IP brasileiro)
echo ============================================================
echo.

REM --- Python ---
where python >nul 2>&1
if errorlevel 1 (
  where py >nul 2>&1
  if errorlevel 1 (
    echo [ERRO] Python nao encontrado no PATH.
    echo Instale em https://www.python.org/downloads/
    echo Marque a opcao "Add Python to PATH".
    pause
    exit /b 1
  )
  set PY=py -3
) else (
  set PY=python
)

REM === AUDIO (dublado | legendado) ===
set "BRFLIX_AUDIO=dublado"

REM === VALIDACAO HTTP dos links (1 = sim) ===
set "VALIDAR_STREAMS=1"

REM === Proxy brasileiro opcional (deixe vazio se estiver no Brasil) ===
set "BRFLIX_PROXY="

REM === Log detalhado (0/1) ===
set "BRFLIX_DEBUG=0"

echo Gerando lista de FILMES (VOD)...
echo.
%PY% "%~dp0gerar_m3u.py"

echo.
echo Gerando lista de CANAIS AO VIVO...
echo.
%PY% "%~dp0gerar_canais.py"

echo.
if exist "%~dp0playlists\comandoplay.m3u" echo Filmes: %~dp0playlists\comandoplay.m3u
if exist "%~dp0playlists\brflix_canais.m3u" echo Canais: %~dp0playlists\brflix_canais.m3u
echo.
echo No SS IPTV: tamanho dos blocos = Medio (a lista ja traz #EXTSIZE:medium)
echo.
pause
endlocal
