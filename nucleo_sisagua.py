# -*- coding: utf-8 -*-
"""Núcleo de extração de dados abertos do SISAGUA para Porto Alegre."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import sys
import threading
import time
import unicodedata
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable

import pandas as pd
import requests
import xlsxwriter

APP_NOME = "SisaguaPOA"
PORTAL = "https://dadosabertos.saude.gov.br"
API_BASE = "https://apidadosabertos.saude.gov.br"
CODIGO_POA = 431490  # O SISAGUA usa o código municipal de seis dígitos.
CODIGO_POA_COMPLETO = 4314902
LIMITE_API = 1000
LIMITE_XLSX = 50_000  # Limite de registros por planilha entregue à equipe.
CHUNK_CSV = 50_000
CHUNK_DOWNLOAD = 1024 * 1024
TENTATIVAS_REDE = 2
USER_AGENT = "SisaguaPOA/1.3 (dados abertos; uso municipal)"
ILLEGAL_CHARACTERS_RE = re.compile(r"[\000-\010]|[\013-\014]|[\016-\037]")


class CanceladoPeloUsuario(Exception):
    pass


class EsquemaAlterado(Exception):
    pass


@dataclass
class ResultadoExtracao:
    arquivos: list[str] = field(default_factory=list)
    linhas: int = 0
    registros_lidos: int = 0
    avisos: list[str] = field(default_factory=list)
    fontes: list[str] = field(default_factory=list)


class Notificador:
    """Callbacks neutros; a interface gráfica encaminha estes eventos para uma fila."""

    def __init__(
        self,
        log: Callable[[str], None] | None = None,
        status: Callable[[str], None] | None = None,
        progresso: Callable[[float | None], None] | None = None,
    ):
        self._log = log or (lambda msg: None)
        self._status = status or (lambda msg: None)
        self._progresso = progresso or (lambda valor: None)

    def log(self, mensagem: str):
        self._log(str(mensagem))

    def status(self, mensagem: str):
        self._status(str(mensagem))

    def progresso(self, fracao: float | None):
        self._progresso(fracao)


def recurso_local(nome: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / nome


def pasta_dados() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    caminho = base / APP_NOME
    caminho.mkdir(parents=True, exist_ok=True)
    return caminho


def slug(texto: str) -> str:
    texto = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", texto.lower()).strip("-")


def normalizar_coluna(texto: object) -> str:
    texto = unicodedata.normalize("NFKD", str(texto).strip())
    texto = "".join(c for c in texto if not unicodedata.combining(c)).upper()
    return re.sub(r"[^A-Z0-9]+", "_", texto).strip("_")


def normalizar_texto(texto: object) -> str:
    texto = unicodedata.normalize("NFKD", str(texto).strip())
    texto = "".join(c for c in texto if not unicodedata.combining(c)).upper()
    return re.sub(r"\s+", " ", texto)


def conferir_cancelamento(evento: threading.Event | None):
    if evento is not None and evento.is_set():
        raise CanceladoPeloUsuario()


class _ParserNextData(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ativo = False
        self.partes: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("id") == "__NEXT_DATA__":
            self.ativo = True

    def handle_endtag(self, tag):
        if tag == "script":
            self.ativo = False

    def handle_data(self, data):
        if self.ativo:
            self.partes.append(data)


def _next_data(html: str) -> dict:
    parser = _ParserNextData()
    parser.feed(html)
    if not parser.partes:
        raise ValueError("O portal não retornou os metadados esperados.")
    return json.loads("".join(parser.partes))


class Catalogo:
    def __init__(self):
        self.cache = pasta_dados() / "catalogo_atualizado.json"
        self.bancos = self._carregar()

    def _carregar(self) -> list[dict]:
        origens = [self.cache, recurso_local("catalogo_sisagua.json")]
        for origem in origens:
            try:
                with origem.open("r", encoding="utf-8") as f:
                    bancos = json.load(f)
                if isinstance(bancos, list) and bancos:
                    return bancos
            except (OSError, ValueError):
                continue
        raise FileNotFoundError("Não foi possível carregar o catálogo de bancos do SISAGUA.")

    def por_nome(self, nome: str) -> dict:
        for banco in self.bancos:
            if banco["name"] == nome:
                return banco
        raise KeyError(f"Banco não encontrado: {nome}")

    def atualizar(self, notif: Notificador, cancelado: threading.Event | None = None) -> list[dict]:
        sessao = _sessao()
        sessao.headers["User-Agent"] = USER_AGENT
        notif.status("Consultando o catálogo oficial...")
        resposta = _requisicao(sessao, "GET", f"{PORTAL}/dataset?q=sisagua", timeout=(8, 45))
        dados = _next_data(resposta.text)["props"]["pageProps"]
        pacotes = [p for p in dados.get("packages", []) if p.get("name", "").startswith("sisagua-")]

        # Cada requisição é independente, sem compartilhar uma sessão entre threads.
        def buscar_seguro(pacote):
            conferir_cancelamento(cancelado)
            url = f"{PORTAL}/dataset/{pacote['name']}"
            r = _requisicao(_sessao(), "GET", url, timeout=(8, 45))
            pp = _next_data(r.text)["props"]["pageProps"]
            return {
                "name": pacote["name"],
                "title": pp.get("title", pacote.get("title", pacote["name"])),
                "notes": pp.get("notes", pacote.get("notes", "")),
                "resources": [
                    {"name": x.get("name"), "format": x.get("format"), "url": x.get("url")}
                    for x in pp.get("resources", [])
                ],
            }

        with ThreadPoolExecutor(max_workers=4) as executor:
            novos = list(executor.map(buscar_seguro, pacotes))
        if not novos:
            raise ValueError("Nenhum banco SISAGUA foi encontrado no catálogo oficial.")
        temp = self.cache.with_suffix(".tmp")
        temp.write_text(json.dumps(novos, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, self.cache)
        self.bancos = novos
        notif.log(f"Catálogo atualizado: {len(novos)} bancos.")
        return novos


# Somente endpoints com filtros de município/período úteis são usados.
API_CONFIG = {
    "sisagua-controle-mensal-parametros-basicos": {
        "path": "/sisagua/controle-mensal-parametros-basicos",
        "modo": "mensal_controle",
    },
    "sisagua-vigilancia-parametros-basicos": {
        "path": "/sisagua/vigilancia-parametros-basicos",
        "modo": "mensal_vigilancia",
    },
    "sisagua-controle-semestral": {
        "path": "/sisagua/controle-semestral",
        "modo": "semestral",
    },
    "sisagua-pontos-de-captacao": {
        "path": "/sisagua/pontos-de-captacao",
        "modo": "municipio",
    },
}


def _sessao() -> requests.Session:
    # PACSession lê o PAC das Opções de Internet do Windows e também tenta WPAD.
    # Sem PAC configurado, comporta-se como uma requests.Session convencional.
    if os.name == "nt":
        try:
            from pypac import PACSession
            sessao = PACSession()
        except ImportError:
            sessao = requests.Session()
    else:
        sessao = requests.Session()
    # JSON e HTML usam compressão HTTP; somente os ZIPs pedem identidade para
    # que o progresso e a retomada representem bytes reais do arquivo.
    sessao.headers.update({"User-Agent": USER_AGENT})
    return sessao


def _requisicao(sessao: requests.Session, metodo: str, url: str, **kwargs) -> requests.Response:
    ultimo = None
    for tentativa in range(1, TENTATIVAS_REDE + 1):
        try:
            resposta = sessao.request(metodo, url, **kwargs)
            if resposta.status_code in {429, 500, 502, 503, 504}:
                resposta.close()
                raise requests.exceptions.RetryError(f"HTTP {resposta.status_code}")
            resposta.raise_for_status()
            return resposta
        except requests.HTTPError as exc:
            # Erros como 400, 401, 403 e 404 não melhoram com nova tentativa.
            status = exc.response.status_code if exc.response is not None else "desconhecido"
            raise RuntimeError(f"Falha HTTP {status} em {url}.") from exc
        except (requests.RequestException, OSError) as exc:
            ultimo = exc
            if tentativa < TENTATIVAS_REDE:
                time.sleep(0.75 * tentativa)
    raise RuntimeError(f"Falha de rede após duas tentativas em {url}: {ultimo}") from ultimo


class CacheDownloads:
    def __init__(self):
        self.pasta = pasta_dados() / "downloads"
        self.pasta.mkdir(parents=True, exist_ok=True)
        self.sessao = _sessao()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.sessao.close()

    def _caminhos(self, url: str):
        chave = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
        return self.pasta / f"{chave}.zip", self.pasta / f"{chave}.json"

    def obter(self, url: str, notif: Notificador, cancelado: threading.Event | None = None) -> Path:
        destino, metadados = self._caminhos(url)
        parcial = destino.with_suffix(".part")
        etag = tamanho = None
        try:
            head = _requisicao(
                self.sessao, "HEAD", url, headers={"Accept-Encoding": "identity"},
                allow_redirects=True, timeout=(6, 20),
            )
            etag = head.headers.get("ETag")
            tamanho = int(head.headers.get("Content-Length", "0")) or None
        except Exception as exc:
            if destino.exists():
                notif.log(f"Servidor indisponível; usando o arquivo já armazenado: {destino.name}")
                return destino
            if isinstance(exc.__cause__, (requests.ConnectionError, requests.Timeout)):
                raise RuntimeError(
                    "Sem conexão HTTPS com o arquivo oficial e sem cópia local em cache. "
                    "A operação foi interrompida para evitar uma espera longa. Use 'Testar acesso' "
                    "e, se a falha persistir, encaminhe o diagnóstico à TI."
                ) from exc
            # Erros HTTP no HEAD (por exemplo, 403) não impedem tentar o GET.
            notif.log(f"Não foi possível consultar os metadados; tentando o download: {exc}")

        if destino.exists():
            try:
                meta = json.loads(metadados.read_text(encoding="utf-8"))
                mesmo_etag = etag is None or meta.get("etag") == etag
                mesmo_tamanho = tamanho is None or destino.stat().st_size == tamanho
                if mesmo_etag and mesmo_tamanho:
                    notif.log(f"Usando download existente ({destino.stat().st_size / 1048576:.1f} MB).")
                    return destino
            except (OSError, ValueError):
                pass

        ja_baixado = parcial.stat().st_size if parcial.exists() else 0
        headers = {"Accept-Encoding": "identity"}
        if ja_baixado:
            headers["Range"] = f"bytes={ja_baixado}-"
        if ja_baixado and etag:
            headers["If-Range"] = etag  # Não mistura partes de versões diferentes.
        modo = "ab" if ja_baixado else "wb"
        nome_remoto = url.rstrip("/").rsplit("/", 1)[-1]
        notif.status(f"Baixando {nome_remoto}...")
        resposta = _requisicao(
            self.sessao, "GET", url, headers=headers, stream=True,
            allow_redirects=True, timeout=(8, 90),
        )
        if ja_baixado and resposta.status_code != 206:
            modo = "wb"
            ja_baixado = 0
        total = int(resposta.headers.get("Content-Length", "0")) + ja_baixado
        if not total:
            total = tamanho or 0
        baixado = ja_baixado
        ultimo_aviso = 0.0
        try:
            with parcial.open(modo) as arquivo:
                for bloco in resposta.iter_content(CHUNK_DOWNLOAD):
                    conferir_cancelamento(cancelado)
                    if not bloco:
                        continue
                    arquivo.write(bloco)
                    baixado += len(bloco)
                    agora = time.monotonic()
                    if agora - ultimo_aviso >= 0.25:
                        notif.progresso(baixado / total if total else None)
                        notif.status(
                            f"Baixando: {baixado / 1048576:.1f} MB"
                            + (f" de {total / 1048576:.1f} MB" if total else "")
                        )
                        ultimo_aviso = agora
        finally:
            resposta.close()
        if total and baixado != total:
            raise IOError(f"Download incompleto: {baixado} de {total} bytes. Tente novamente para retomar.")
        if not zipfile.is_zipfile(parcial):
            raise zipfile.BadZipFile("O arquivo baixado não é um ZIP CSV válido.")
        os.replace(parcial, destino)
        metadados.write_text(json.dumps({"url": url, "etag": etag, "size": baixado}), encoding="utf-8")
        notif.progresso(1.0)
        notif.log(f"Download concluído: {baixado / 1048576:.1f} MB.")
        return destino


CODIGOS_MUNICIPIO = {
    "CO_MUNICIPIO_IBGE", "CODIGO_IBGE", "CODIGO_DO_IBGE", "CO_IBGE",
    "CO_MUNICIPIO", "CODIGO_DO_MUNICIPIO", "CODIGO_MUNICIPIO_IBGE",
}
NOMES_MUNICIPIO = {"NO_MUNICIPIO", "MUNICIPIO", "NM_MUNICIPIO", "NOME_DO_MUNICIPIO"}
ANOS = {"NU_ANO", "ANO", "ANO_DE_REFERENCIA", "NU_ANO_REFERENCIA", "ANO_REFERENCIA", "ANO_DA_COLETA"}
MESES = {"NU_MES", "MES", "MES_DE_REFERENCIA", "NU_MES_REFERENCIA", "MES_REFERENCIA", "MES_DA_COLETA"}
SEMESTRES = {"NU_SEMESTRE", "SEMESTRE", "SEMESTRE_DE_REFERENCIA", "NU_SEMESTRE_REFERENCIA"}
DATAS_COLETA = {"DT_COLETA", "DT_DA_COLETA", "DATA_COLETA", "DATA_DA_COLETA"}
CARRO_PIPA_PROCEDENCIA_COLUNAS = [
    "Região Geográfica", "UF", "Regional de Saúde", "Município", "Código IBGE",
    "Código do Carro-Pipa", "Placa", "Tipo da Forma de Abastecimento",
    "Código Forma de abastecimento", "Nome da Forma de Abastecimento",
    "Ano de referência", "Categoria do manancial superficial", "Nome do manancial superficial",
]


def _encontrar_coluna(colunas_norm: dict[str, str], exatas: set[str], fragmento: str | None = None):
    for nome in exatas:
        if nome in colunas_norm:
            return colunas_norm[nome]
    if fragmento:
        for norm, original in colunas_norm.items():
            if fragmento in norm:
                return original
    return None


def _numero(serie: pd.Series) -> pd.Series:
    texto = serie.astype("string").str.strip().str.replace(r"\.0$", "", regex=True)
    return pd.to_numeric(texto, errors="coerce")


def _converter_datas(serie: pd.Series) -> pd.Series:
    """Interpreta datas do SISAGUA sem trocar dia e mês nos formatos brasileiros."""
    texto = serie.astype("string").str.strip()
    datas = pd.Series(pd.NaT, index=serie.index, dtype="datetime64[ns]")
    formato_br = texto.str.match(r"^\d{1,2}[/-]\d{1,2}[/-]\d{4}(?:$|[ T])", na=False)

    def converter(valores: pd.Series, dia_primeiro: bool):
        try:
            return pd.to_datetime(valores, errors="coerce", format="mixed", dayfirst=dia_primeiro)
        except TypeError:  # Compatibilidade com versões antigas do pandas.
            return pd.to_datetime(valores, errors="coerce", dayfirst=dia_primeiro)

    if formato_br.any():
        # O pandas trata DD-MM-AAAA como ISO em alguns casos; unificar o
        # separador garante que 01/02 e 01-02 sejam sempre 1º de fevereiro.
        valores = texto.loc[formato_br].str.replace("-", "/", regex=False)
        datas.loc[formato_br] = converter(valores, dia_primeiro=True)
    demais = ~formato_br & texto.ne("").fillna(False)
    if demais.any():
        datas.loc[demais] = converter(texto.loc[demais], dia_primeiro=False)
    return datas


def filtrar_dataframe(df: pd.DataFrame, inicio: tuple[int, int], fim: tuple[int, int], avisos: list[str]):
    """Filtra município e competência sem alterar os nomes das colunas originais."""
    if df.empty:
        return df
    colunas_norm = {normalizar_coluna(c): c for c in df.columns}
    col_codigo = _encontrar_coluna(colunas_norm, CODIGOS_MUNICIPIO, "IBGE")
    col_nome = _encontrar_coluna(colunas_norm, NOMES_MUNICIPIO)
    if col_codigo is None and col_nome is None:
        raise ValueError(
            "Este banco não apresenta coluna reconhecível de município/código IBGE; "
            "a extração foi interrompida para evitar entregar dados de outros municípios."
        )

    nomes_poa = None
    if col_nome is not None:
        nomes = df[col_nome].astype("string").str.strip().str.normalize("NFKD")
        nomes = nomes.str.replace(r"[\u0300-\u036f]", "", regex=True).str.upper()
        nomes_poa = nomes.str.replace(r"\s+", " ", regex=True).eq("PORTO ALEGRE").fillna(False)

    if col_codigo is not None:
        codigos = _numero(df[col_codigo])
        codigo_valido = codigos.notna()
        codigo_poa = codigos.isin([CODIGO_POA, CODIGO_POA_COMPLETO])
        # O código IBGE é a chave principal. O nome só supre código ausente ou
        # inválido; nome e código conflitantes não podem contaminar a extração.
        mascara_municipio = codigo_poa
        if nomes_poa is not None:
            conflito = codigo_valido & ~codigo_poa & nomes_poa
            if conflito.any():
                aviso = (
                    "Registros com nome Porto Alegre e código IBGE divergente foram "
                    "descartados; o código municipal foi usado como referência."
                )
                if aviso not in avisos:
                    avisos.append(aviso)
            mascara_municipio = mascara_municipio | (~codigo_valido & nomes_poa)
    else:
        mascara_municipio = nomes_poa

    col_ano = _encontrar_coluna(colunas_norm, ANOS)
    col_mes = _encontrar_coluna(colunas_norm, MESES)
    col_semestre = _encontrar_coluna(colunas_norm, SEMESTRES)
    col_data = _encontrar_coluna(colunas_norm, DATAS_COLETA)
    col_transporte_inicio = _encontrar_coluna(
        colunas_norm, {"DT_TRANSPORTE_INICIO", "DATA_INICIO_DE_AUTORIZACAO"}
    )
    col_transporte_fim = _encontrar_coluna(
        colunas_norm, {"DT_TRANSPORTE_FIM", "DATA_FIM_DA_AUTORIZACAO"}
    )
    idx_inicio = inicio[0] * 12 + inicio[1]
    idx_fim = fim[0] * 12 + fim[1]
    data_inicio = pd.Timestamp(inicio[0], inicio[1], 1)
    data_fim = pd.Timestamp(fim[0], fim[1], 1) + pd.offsets.MonthEnd(1)
    mascara_data = pd.Series(pd.NA, index=df.index, dtype="boolean")

    def aplicar_periodo(mascara: pd.Series, validos: pd.Series):
        pendentes = mascara_data.isna() & validos.fillna(False)
        mascara_data.loc[pendentes] = mascara.loc[pendentes].astype("boolean")

    anos = _numero(df[col_ano]) if col_ano is not None else None
    if anos is not None and col_mes is not None:
        meses = _numero(df[col_mes])
        competencia = anos * 12 + meses
        validos = anos.notna() & meses.between(1, 12, inclusive="both")
        aplicar_periodo(competencia.between(idx_inicio, idx_fim, inclusive="both"), validos)

    if anos is not None and col_semestre is not None and mascara_data.isna().any():
        semestres = _numero(df[col_semestre])
        sem_inicio = anos * 12 + (semestres - 1) * 6 + 1
        sem_fim = sem_inicio + 5
        validos = anos.notna() & semestres.isin([1, 2])
        aplicar_periodo((sem_inicio <= idx_fim) & (sem_fim >= idx_inicio), validos)

    if anos is not None and col_mes is None and col_semestre is None and mascara_data.isna().any():
        aplicar_periodo(anos.between(inicio[0], fim[0], inclusive="both"), anos.notna())

    if col_transporte_inicio is not None and mascara_data.isna().any():
        transporte_inicio = _converter_datas(df[col_transporte_inicio])
        transporte_fim = (
            _converter_datas(df[col_transporte_fim])
            if col_transporte_fim is not None else transporte_inicio.copy()
        )
        transporte_fim = transporte_fim.fillna(transporte_inicio)
        mascara = (transporte_inicio <= data_fim) & (transporte_fim >= data_inicio)
        aplicar_periodo(mascara, transporte_inicio.notna())

    if col_data is not None and mascara_data.isna().any():
        datas = _converter_datas(df[col_data])
        aplicar_periodo(datas.between(data_inicio, data_fim, inclusive="both"), datas.notna())

    if all(c is None for c in [col_ano, col_mes, col_semestre, col_transporte_inicio, col_data]):
        aviso = "Este banco não possui competência/data reconhecível; foram mantidos todos os períodos de Porto Alegre."
        if aviso not in avisos:
            avisos.append(aviso)
        mascara_data[:] = True

    return df.loc[mascara_municipio & mascara_data.fillna(False).astype(bool)]


def _aparar_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    def aparar(valor):
        return valor.strip() if isinstance(valor, str) else valor

    return df.apply(lambda coluna: coluna.map(aparar))


class ExcelParticionado:
    def __init__(
        self,
        destino: Path,
        nome_base: str,
        fontes: list[str],
        banco: str,
        inicio: tuple[int, int],
        fim: tuple[int, int],
        notif: Notificador,
        colunas: list[str] | None = None,
        limite: int = LIMITE_XLSX,
        cancelado: threading.Event | None = None,
    ):
        self.destino = destino
        self.nome_base = nome_base
        self.fontes = fontes
        self.banco = banco
        self.inicio = inicio
        self.fim = fim
        self.notif = notif
        self.colunas = colunas
        self.limite = limite
        self.cancelado = cancelado
        self.arquivos: list[str] = []
        self.linhas = 0
        self.linhas_parte = 0
        self.parte = 0
        self.wb = None
        self.ws = None
        self.larguras: dict[int, int] = {}

    @staticmethod
    def _texto(valor) -> str:
        if valor is None:
            return ""
        if isinstance(valor, str):
            texto = valor
        else:
            if not isinstance(valor, (list, dict, tuple, set)) and pd.isna(valor):
                return ""
            texto = str(valor)
        if len(texto) > 32767:
            texto = texto[:32767]
        return ILLEGAL_CHARACTERS_RE.sub("", texto)

    def _nova_parte(self):
        self.parte += 1
        self.linhas_parte = 0
        self.larguras = {i: min(max(len(str(c)) + 2, 10), 45) for i, c in enumerate(self.colunas, 1)}
        caminho = self.destino / f"{self.nome_base}_parte{self.parte:03d}.xlsx"
        self.arquivos.append(str(caminho))
        temporario = caminho.with_suffix(".tmp")
        self.wb = xlsxwriter.Workbook(str(temporario), {
            "constant_memory": True,
            "strings_to_formulas": False,
            "strings_to_urls": False,
        })
        formato_cabecalho = self.wb.add_format({
            "bold": True, "font_color": "#FFFFFF", "bg_color": "#1F4E78", "valign": "vcenter",
        })

        ws_fontes = self.wb.add_worksheet("Fontes")
        ws_fontes.set_column(0, 0, 28)
        ws_fontes.set_column(1, 1, 115)
        ws_fontes.write_row(0, 0, ["Item", "Informação"], formato_cabecalho)
        metadados = [
            ("Banco", self.banco),
            ("Município", "Porto Alegre — código SISAGUA 431490"),
            ("Período inicial", f"{self.inicio[1]:02d}/{self.inicio[0]}"),
            ("Período final", f"{self.fim[1]:02d}/{self.fim[0]}"),
            ("Extração", datetime.now().astimezone().isoformat(timespec="seconds")),
            ("Parte", self.parte),
            ("Source Name", "Ministério da Saúde — Portal de Dados Abertos do SUS / API de Dados Abertos"),
        ]
        for linha, (item, valor) in enumerate(metadados, 1):
            ws_fontes.write(linha, 0, item)
            ws_fontes.write(linha, 1, valor)
        for i, url in enumerate(self.fontes, 1):
            ws_fontes.write(len(metadados) + i, 0, f"Source URL {i}")
            ws_fontes.write(len(metadados) + i, 1, url)

        self.ws = self.wb.add_worksheet("Dados")
        self.ws.freeze_panes(1, 0)
        self.ws.hide_gridlines(2)
        self.ws.set_row(0, 30)
        self.ws.write_row(0, 0, [self._texto(c) for c in self.colunas], formato_cabecalho)
        self.notif.log(f"Criando {caminho.name}...")

    def adicionar(self, df: pd.DataFrame):
        conferir_cancelamento(self.cancelado)
        if df.empty:
            return
        if self.colunas is None:
            self.colunas = [str(c) for c in df.columns]
        atuais = [str(c) for c in df.columns]
        extras = [c for c in atuais if c not in self.colunas]
        if extras:
            raise EsquemaAlterado(f"Novas colunas encontradas durante a extração: {extras}")
        df = df.reindex(columns=self.colunas)
        for numero, linha in enumerate(df.itertuples(index=False, name=None), 1):
            if numero % 1000 == 0:
                conferir_cancelamento(self.cancelado)
            if self.wb is None or self.linhas_parte >= self.limite:
                if self.wb is not None:
                    self._fechar_parte()
                self._nova_parte()
            valores = [self._texto(v) for v in linha]
            if self.linhas_parte < 500:
                for i, valor in enumerate(valores, 1):
                    self.larguras[i] = min(max(self.larguras.get(i, 10), len(valor) + 2), 45)
            resultado = self.ws.write_row(self.linhas_parte + 1, 0, valores)
            if resultado != 0:
                raise OSError(f"Não foi possível gravar a linha {self.linhas + 1} no XLSX (código {resultado}).")
            self.linhas += 1
            self.linhas_parte += 1

    def _fechar_parte(self):
        if self.wb is None:
            return
        for i, largura in self.larguras.items():
            self.ws.set_column(i - 1, i - 1, largura)
        self.ws.autofilter(0, 0, self.linhas_parte, len(self.colunas) - 1)
        caminho = Path(self.arquivos[-1])
        temporario = caminho.with_suffix(".tmp")
        try:
            self.wb.close()
            os.replace(temporario, caminho)
        finally:
            if temporario.exists():
                temporario.unlink()
            self.wb = None
            self.ws = None
        self.notif.log(f"Arquivo salvo: {caminho.name} ({self.linhas_parte:,} registros).".replace(",", "."))

    def finalizar(self) -> list[str]:
        if self.wb is not None:
            self._fechar_parte()
        if self.linhas == 0:
            return []
        return self.arquivos

    def descartar(self):
        if self.wb is not None:
            try:
                self.wb.close()
            except Exception:
                pass
        self.wb = None
        self.ws = None
        for nome in self.arquivos:
            caminho = Path(nome)
            for p in [caminho, caminho.with_suffix(".tmp")]:
                try:
                    p.unlink()
                except FileNotFoundError:
                    pass
        self.arquivos = []
        self.linhas = 0


def _recursos_csv(banco: dict, inicio: tuple[int, int], fim: tuple[int, int], avisos: list[str]):
    recursos = [r for r in banco.get("resources", []) if str(r.get("format", "")).upper() == "CSV" and r.get("url")]
    anuais = []
    completos = []
    urls_vistas = set()
    for recurso in recursos:
        if recurso["url"] in urls_vistas:
            aviso = f"Recurso duplicado no catálogo ignorado: {recurso['url']}"
            if aviso not in avisos:
                avisos.append(aviso)
            continue
        urls_vistas.add(recurso["url"])
        descricao = f"{recurso.get('name') or ''} {recurso['url']}"
        anos = re.findall(r"(?<!\d)(20\d{2})(?!\d)", descricao)
        if anos:
            anuais.append((int(anos[-1]), recurso))
        else:
            completos.append(recurso)
    if anuais:
        escolhidos = [r for ano, r in sorted(anuais) if inicio[0] <= ano <= fim[0]]
        disponiveis = {ano for ano, _ in anuais}
        faltantes = [ano for ano in range(inicio[0], fim[0] + 1) if ano not in disponiveis]
        if faltantes:
            avisos.append("Não há arquivo anual publicado para: " + ", ".join(map(str, faltantes)) + ".")
        return escolhidos
    return completos


def _membros_csv(zip_path: Path):
    with zipfile.ZipFile(zip_path) as zf:
        return [nome for nome in zf.namelist() if nome.lower().endswith(".csv") and not nome.endswith("/")]


def _amostra_zip(zip_path: Path, membro: str, tamanho=65536):
    with zipfile.ZipFile(zip_path) as zf, zf.open(membro) as f:
        return f.read(tamanho)


def _codificacao(amostra: bytes) -> str:
    try:
        amostra.decode("utf-8-sig")
        return "utf-8-sig"
    except UnicodeDecodeError:
        return "cp1252"


def _separador(amostra: bytes, encoding: str) -> str:
    texto = amostra.decode(encoding, errors="replace")
    primeira = texto.splitlines()[0] if texto.splitlines() else ""
    return max([";", ",", "\t", "|"], key=primeira.count)


def _cabecalho_zip(zip_path: Path, membro: str, sem_cabecalho: bool = False) -> list[str]:
    if sem_cabecalho:
        return CARRO_PIPA_PROCEDENCIA_COLUNAS.copy()
    amostra = _amostra_zip(zip_path, membro)
    encoding = _codificacao(amostra)
    sep = _separador(amostra, encoding)
    with zipfile.ZipFile(zip_path) as zf, zf.open(membro) as bruto:
        with io.TextIOWrapper(bruto, encoding=encoding, errors="replace", newline="") as texto:
            return next(csv.reader(texto, delimiter=sep, quotechar='"'))


def _iterar_csv_zip(
    zip_path: Path, membro: str, cancelado: threading.Event | None, sem_cabecalho: bool = False
):
    amostra = _amostra_zip(zip_path, membro)
    encoding = _codificacao(amostra)
    sep = _separador(amostra, encoding)
    opcoes_cabecalho = (
        {"header": None, "names": CARRO_PIPA_PROCEDENCIA_COLUNAS} if sem_cabecalho else {}
    )
    with zipfile.ZipFile(zip_path) as zf, zf.open(membro) as bruto:
        with io.TextIOWrapper(bruto, encoding=encoding, errors="replace", newline="") as texto:
            leitor = pd.read_csv(
                texto,
                sep=sep,
                quotechar='"',
                dtype=str,
                chunksize=CHUNK_CSV,
                keep_default_na=False,
                na_filter=False,
                on_bad_lines="error",
                **opcoes_cabecalho,
            )
            for chunk in leitor:
                conferir_cancelamento(cancelado)
                chunk.columns = [str(c).strip() for c in chunk.columns]
                yield chunk


def _meses(inicio: tuple[int, int], fim: tuple[int, int]):
    atual = inicio[0] * 12 + (inicio[1] - 1)
    final = fim[0] * 12 + (fim[1] - 1)
    while atual <= final:
        ano, mes_zero = divmod(atual, 12)
        yield ano, mes_zero + 1
        atual += 1


def _lista_registros(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        listas = [v for v in payload.values() if isinstance(v, list)]
        if listas:
            return listas[0]
    raise ValueError("A API retornou uma estrutura JSON inesperada.")


def _consultas_api(config: dict, inicio: tuple[int, int], fim: tuple[int, int]) -> list[dict]:
    """Agrupa períodos longos por ano para reduzir chamadas e filtra os meses localmente."""
    modo = config["modo"]
    if modo == "semestral":
        return [
            {"codigo_ibge": CODIGO_POA, "ano_de_referencia": ano}
            for ano in range(inicio[0], fim[0] + 1)
        ]
    if modo == "municipio":
        return [{"codigo_ibge": CODIGO_POA}]

    campo_ano = "ano_de_referencia" if modo == "mensal_controle" else "ano"
    campo_mes = "mes_de_referencia" if modo == "mensal_controle" else "mes"
    consultas = []
    for ano in range(inicio[0], fim[0] + 1):
        meses = [mes for ano_mes, mes in _meses(inicio, fim) if ano_mes == ano]
        if len(meses) <= 3:
            for mes in meses:
                consultas.append({"codigo_ibge": CODIGO_POA, campo_ano: ano, campo_mes: mes})
        else:
            consultas.append({"codigo_ibge": CODIGO_POA, campo_ano: ano})
    return consultas


def _consultar_api(
    banco: dict,
    inicio: tuple[int, int],
    fim: tuple[int, int],
    writer: ExcelParticionado,
    notif: Notificador,
    cancelado: threading.Event | None,
    avisos: list[str],
) -> int:
    config = API_CONFIG[banco["name"]]
    sessao = _sessao()
    sessao.headers["Accept"] = "application/json"
    url = API_BASE + config["path"]
    consultas = _consultas_api(config, inicio, fim)

    lidos = 0
    for numero, consulta in enumerate(consultas, 1):
        conferir_cancelamento(cancelado)
        offset = 0
        pagina = 0
        assinatura_anterior = None
        while True:
            conferir_cancelamento(cancelado)
            pagina += 1
            params = {**consulta, "limit": LIMITE_API, "offset": offset}
            resposta = _requisicao(sessao, "GET", url, params=params, timeout=(8, 60))
            try:
                registros = _lista_registros(resposta.json())
            finally:
                resposta.close()
            if registros:
                assinatura = hashlib.sha256(
                    json.dumps(registros, sort_keys=True, default=str).encode("utf-8")
                ).hexdigest()
                if pagina > 1 and assinatura == assinatura_anterior:
                    raise RuntimeError("A API repetiu a mesma página; extração interrompida por segurança.")
                assinatura_anterior = assinatura
                df = pd.DataFrame(registros)
                lidos += len(df)
                filtrado = filtrar_dataframe(df, inicio, fim, avisos)
                writer.adicionar(_aparar_dataframe(filtrado))
                notif.status(
                    f"API — consulta {numero}/{len(consultas)}; "
                    f"{lidos:,} lidos; {writer.linhas:,} selecionados.".replace(",", ".")
                )
            if len(registros) < LIMITE_API:
                break
            offset += LIMITE_API
            if pagina > 100000:
                raise RuntimeError("Limite de segurança de páginas da API excedido.")
        notif.progresso(numero / len(consultas))
    return lidos


def extrair(
    banco: dict,
    inicio: tuple[int, int],
    fim: tuple[int, int],
    destino: str | Path,
    notif: Notificador | None = None,
    cancelado: threading.Event | None = None,
) -> ResultadoExtracao:
    """Extrai um banco, usando API filtrada quando possível e CSV oficial como contingência."""
    notif = notif or Notificador(log=print, status=print)
    destino = Path(destino)
    destino.mkdir(parents=True, exist_ok=True)
    avisos: list[str] = []
    execucao = datetime.now().strftime("%Y%m%d_%H%M%S")
    nome_base = f"{slug(banco['name'])}_POA_{inicio[0]}{inicio[1]:02d}_{fim[0]}{fim[1]:02d}_{execucao}"
    resultado = ResultadoExtracao(avisos=avisos)

    if banco["name"] in API_CONFIG:
        url_api = API_BASE + API_CONFIG[banco["name"]]["path"]
        writer = ExcelParticionado(
            destino, nome_base, [url_api], banco["title"], inicio, fim, notif, cancelado=cancelado
        )
        try:
            notif.status("Consultando a API oficial com filtro de Porto Alegre...")
            notif.progresso(None)
            notif.log("Tentativa inicial pela API oficial (paginas de até 1.000 registros).")
            resultado.registros_lidos = _consultar_api(
                banco, inicio, fim, writer, notif, cancelado, avisos
            )
            resultado.linhas = writer.linhas
            resultado.arquivos = writer.finalizar()
            resultado.fontes = [url_api]
            if writer.linhas == 0:
                notif.log("A API concluiu a consulta e não encontrou registros no filtro informado.")
            return resultado
        except CanceladoPeloUsuario:
            writer.descartar()
            raise
        except Exception as exc:
            notif.log(f"A API não concluiu a extração: {exc}")
            notif.log("Iniciando contingência pelos arquivos CSV oficiais.")
            writer.descartar()
            avisos.append(f"A API falhou e foi substituída pelo CSV: {exc}")

    recursos = _recursos_csv(banco, inicio, fim, avisos)
    if not recursos:
        raise ValueError("Não há arquivo CSV publicado para o período selecionado.")
    arquivos_zip = []
    with CacheDownloads() as cache:
        for i, recurso in enumerate(recursos, 1):
            conferir_cancelamento(cancelado)
            notif.log(f"Recurso {i}/{len(recursos)}: {recurso.get('name') or recurso['url']}")
            zip_path = cache.obter(recurso["url"], notif, cancelado)
            membros = _membros_csv(zip_path)
            if not membros:
                raise ValueError(f"O ZIP não contém CSV: {recurso['url']}")
            arquivos_zip.append((recurso, zip_path, membros))

    # Une os cabeçalhos antes de escrever para comportar pequenas mudanças entre anos.
    sem_cabecalho = banco["name"] == "sisagua-cadastro-carro-pipa-procedencia"
    if sem_cabecalho:
        avisos.append(
            "O CSV de Carro-Pipa — Procedência não traz cabeçalho; os nomes das 13 colunas "
            "foram atribuídos pela ordem documentada no dicionário oficial."
        )
    colunas: list[str] = []
    for _, zip_path, membros in arquivos_zip:
        for membro in membros:
            for coluna in _cabecalho_zip(zip_path, membro, sem_cabecalho):
                coluna = coluna.strip()
                if coluna not in colunas:
                    colunas.append(coluna)
    if not colunas:
        raise ValueError("Os arquivos CSV não possuem cabeçalho utilizável.")

    fontes = [r["url"] for r, _, _ in arquivos_zip]
    writer = ExcelParticionado(
        destino, nome_base, fontes, banco["title"], inicio, fim, notif,
        colunas=colunas, cancelado=cancelado,
    )
    lidos = 0
    try:
        for recurso, zip_path, membros in arquivos_zip:
            for membro in membros:
                notif.status(f"Filtrando {membro} em blocos de {CHUNK_CSV:,} linhas...".replace(",", "."))
                notif.progresso(None)
                for chunk in _iterar_csv_zip(zip_path, membro, cancelado, sem_cabecalho):
                    lidos += len(chunk)
                    filtrado = filtrar_dataframe(chunk, inicio, fim, avisos)
                    writer.adicionar(_aparar_dataframe(filtrado))
                    if lidos % (CHUNK_CSV * 10) < CHUNK_CSV:
                        notif.status(
                            f"CSV — {lidos:,} lidos; {writer.linhas:,} de Porto Alegre no período.".replace(",", ".")
                        )
        resultado.registros_lidos = lidos
        resultado.linhas = writer.linhas
        resultado.arquivos = writer.finalizar()
        resultado.fontes = fontes
        return resultado
    except Exception:
        writer.descartar()
        raise


def testar_acesso(
    banco: dict, notif: Notificador, cancelado: threading.Event | None = None
) -> list[str]:
    """Testa portal, API e armazenamento sem baixar um banco inteiro."""
    resultados = []
    sessao = _sessao()  # Reutiliza o cache PAC entre os três testes.
    if os.name == "nt":
        resultados.append("Proxy do Windows: detecção automática PAC/WPAD ativada.")
    conferir_cancelamento(cancelado)
    try:
        r = _requisicao(sessao, "GET", f"{PORTAL}/dataset/{banco['name']}", timeout=(6, 20))
        resultados.append(f"Portal do SUS: OK (HTTP {r.status_code}).")
    except Exception as exc:
        resultados.append(f"Portal do SUS: FALHOU — {exc}")
    conferir_cancelamento(cancelado)
    if banco["name"] in API_CONFIG:
        try:
            r = _requisicao(sessao, "GET", f"{API_BASE}/static/swagger.json", timeout=(6, 20))
            resultados.append(f"API de Dados Abertos: OK (HTTP {r.status_code}).")
        except Exception as exc:
            resultados.append(f"API de Dados Abertos: FALHOU — {exc}")
    else:
        resultados.append("API de Dados Abertos: não se aplica a este banco; a extração usa o CSV oficial.")
    conferir_cancelamento(cancelado)
    recursos = [r for r in banco.get("resources", []) if str(r.get("format", "")).upper() == "CSV"]
    if recursos:
        try:
            r = _requisicao(sessao, "HEAD", recursos[0]["url"], allow_redirects=True, timeout=(6, 20))
            tamanho = int(r.headers.get("Content-Length", "0")) / 1048576
            resultados.append(f"Arquivo CSV/ZIP: OK (HTTP {r.status_code}; {tamanho:.1f} MB).")
        except Exception as exc:
            resultados.append(f"Arquivo CSV/ZIP: FALHOU — {exc}")
    if os.name == "nt" and hasattr(sessao, "get_pac"):
        try:
            pac = sessao.get_pac()
            resultados.append(
                "Proxy PAC/WPAD: arquivo PAC detectado e aplicado por endereço."
                if pac else
                "Proxy PAC/WPAD: nenhum PAC localizado; usando proxy fixo do Windows ou conexão direta."
            )
        except Exception as exc:
            resultados.append(f"Proxy PAC/WPAD: não foi possível confirmar o PAC — {exc}")
    for linha in resultados:
        notif.log(linha)
    return resultados
