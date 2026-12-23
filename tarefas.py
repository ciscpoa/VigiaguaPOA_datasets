# -*- coding: utf-8 -*-
"""Trabalhos em segundo plano e arquivos temporários da aplicação Dash."""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from nucleo_sisagua import (
    CanceladoPeloUsuario,
    Catalogo,
    Notificador,
    extrair,
    testar_acesso,
)

RAIZ = Path(os.environ.get("SISAGUA_JOB_DIR", "/tmp/sisaguapoa-jobs"))
RAIZ.mkdir(parents=True, exist_ok=True)
CATALOGO = Catalogo()
TAREFAS: dict[str, "Tarefa"] = {}
TRAVA = threading.RLock()
VAGA = threading.BoundedSemaphore(1)
EXPIRACAO_SEGUNDOS = 6 * 60 * 60
LOGGER = logging.getLogger(__name__)


class FilaOcupada(RuntimeError):
    pass


@dataclass
class Tarefa:
    id: str
    tipo: str
    banco: dict | None
    inicio: tuple[int, int] | None = None
    fim: tuple[int, int] | None = None
    pasta: Path | None = None
    status: str = "running"
    mensagem: str = "Preparando processamento..."
    progresso: float | None = None
    logs: list[str] = field(default_factory=list)
    arquivos: list[dict] = field(default_factory=list)
    resultado: dict = field(default_factory=dict)
    cancelamento: threading.Event = field(default_factory=threading.Event)
    criada_em: float = field(default_factory=time.time)
    finalizada_em: float | None = None

    def log(self, mensagem: str):
        with TRAVA:
            self.logs.append(f"[{datetime.now():%H:%M:%S}] {mensagem}")
            self.logs = self.logs[-100:]

    def definir_status(self, mensagem: str):
        with TRAVA:
            self.mensagem = str(mensagem)

    def definir_progresso(self, valor: float | None):
        with TRAVA:
            self.progresso = valor

    def snapshot(self):
        with TRAVA:
            return {
                "id": self.id,
                "tipo": self.tipo,
                "banco": self.banco["title"] if self.banco else "Catálogo SISAGUA",
                "status": self.status,
                "mensagem": self.mensagem,
                "progresso": self.progresso,
                "logs": list(self.logs),
                "arquivos": list(self.arquivos),
                "resultado": dict(self.resultado),
                "cancelamento_solicitado": self.cancelamento.is_set(),
            }


def _limpar_antigas():
    agora = time.time()
    with TRAVA:
        antigas = [
            id_ for id_, t in TAREFAS.items()
            if (
                t.status != "running"
                and t.finalizada_em is not None
                and agora - t.finalizada_em > EXPIRACAO_SEGUNDOS
            )
        ]
        removidas = [TAREFAS.pop(id_) for id_ in antigas]
    # Excluir arquivos grandes sem bloquear os callbacks de andamento.
    for tarefa in removidas:
        if tarefa.pasta:
            shutil.rmtree(tarefa.pasta, ignore_errors=True)


def _registrar_arquivos(tarefa: Tarefa):
    if tarefa.pasta is None:
        return
    xlsx = sorted(tarefa.pasta.glob("*.xlsx"))
    saidas = xlsx + list(tarefa.pasta.glob("*.zip"))
    if len(xlsx) > 1:
        pacote = tarefa.pasta / "SisaguaPOA_todas_as_partes.zip"
        with zipfile.ZipFile(pacote, "w", zipfile.ZIP_STORED) as z:
            for arquivo in xlsx:
                z.write(arquivo, arcname=arquivo.name)
        saidas.insert(0, pacote)
    tarefa.arquivos = [
        {"nome": p.name, "tamanho": p.stat().st_size, "tipo": "zip" if p.suffix == ".zip" else "xlsx"}
        for p in saidas
    ]


def _executar(tarefa: Tarefa):
    notificador = Notificador(
        log=tarefa.log,
        status=tarefa.definir_status,
        progresso=tarefa.definir_progresso,
    )
    try:
        if tarefa.tipo == "extracao":
            tarefa.log("Iniciando a extração na nuvem.")
            resultado = extrair(
                tarefa.banco,
                tarefa.inicio,
                tarefa.fim,
                tarefa.pasta,
                notificador,
                tarefa.cancelamento,
            )
            _registrar_arquivos(tarefa)
            tarefa.resultado = {
                "linhas": resultado.linhas,
                "lidos": resultado.registros_lidos,
                "avisos": resultado.avisos,
            }
            if resultado.linhas:
                tarefa.mensagem = (
                    f"Extração concluída: {resultado.linhas:,} registros em "
                    f"{len(resultado.arquivos)} arquivo(s) XLSX."
                ).replace(",", ".")
            else:
                tarefa.mensagem = "Consulta concluída, mas nenhum registro foi encontrado no filtro."
            tarefa.status = "done"
            tarefa.progresso = 1.0
        elif tarefa.tipo == "teste":
            tarefa.log("Testando os endereços oficiais sem baixar uma base completa.")
            resultados = testar_acesso(tarefa.banco, notificador, tarefa.cancelamento)
            tarefa.resultado = {"testes": resultados}
            tarefa.status = "done"
            tarefa.progresso = 1.0
            tarefa.mensagem = "Teste de acesso concluído. Veja o resultado no registro."
        elif tarefa.tipo == "catalogo":
            bancos = CATALOGO.atualizar(notificador, tarefa.cancelamento)
            tarefa.resultado = {"quantidade": len(bancos)}
            tarefa.status = "done"
            tarefa.progresso = 1.0
            tarefa.mensagem = f"Catálogo atualizado: {len(bancos)} bancos."
        else:
            raise ValueError("Tipo de tarefa desconhecido.")
    except CanceladoPeloUsuario:
        tarefa.status = "cancelled"
        tarefa.progresso = None
        tarefa.mensagem = "Processamento cancelado. Nenhum resultado incompleto foi disponibilizado."
        tarefa.log("Operação cancelada pelo usuário.")
    except Exception as exc:
        LOGGER.exception("Falha na tarefa %s (%s)", tarefa.id, tarefa.tipo)
        tarefa.status = "error"
        tarefa.progresso = None
        tarefa.mensagem = str(exc)
        tarefa.resultado = {"erro": str(exc)}
        tarefa.log(f"ERRO: {exc}")
    finally:
        tarefa.finalizada_em = time.time()
        VAGA.release()


def iniciar(tipo: str, banco_nome: str | None = None, inicio=None, fim=None) -> dict:
    _limpar_antigas()
    if tipo not in {"extracao", "teste", "catalogo"}:
        raise ValueError("Operação inválida.")
    if not VAGA.acquire(blocking=False):
        raise FilaOcupada(
            "Já existe um processamento em andamento nesta instância. "
            "Aguarde a conclusão para iniciar outro."
        )
    try:
        if tipo in {"extracao", "teste"} and not banco_nome:
            raise ValueError("Selecione um banco do SISAGUA antes de iniciar.")
        try:
            banco = CATALOGO.por_nome(banco_nome) if banco_nome else None
        except KeyError as exc:
            raise ValueError(
                "O banco selecionado não está mais disponível. Atualize os bancos e tente novamente."
            ) from exc
        id_ = uuid.uuid4().hex
        pasta = RAIZ / id_
        pasta.mkdir(parents=True, exist_ok=False)
        tarefa = Tarefa(id=id_, tipo=tipo, banco=banco, inicio=inicio, fim=fim, pasta=pasta)
        with TRAVA:
            TAREFAS[id_] = tarefa
        threading.Thread(target=_executar, args=(tarefa,), daemon=True).start()
        return tarefa.snapshot()
    except Exception:
        VAGA.release()
        raise


def obter(id_: str) -> dict | None:
    with TRAVA:
        tarefa = TAREFAS.get(id_)
        return tarefa.snapshot() if tarefa else None


def cancelar(id_: str) -> bool:
    with TRAVA:
        tarefa = TAREFAS.get(id_)
        if not tarefa or tarefa.status != "running":
            return False
        tarefa.cancelamento.set()
        tarefa.mensagem = "Cancelamento solicitado; aguardando o bloco atual terminar..."
        tarefa.log("Cancelamento solicitado pelo usuário.")
        return True


def quantidade_ativas() -> int:
    with TRAVA:
        return sum(tarefa.status == "running" for tarefa in TAREFAS.values())


def caminho_download(id_: str, nome: str) -> Path:
    with TRAVA:
        tarefa = TAREFAS.get(id_)
        if not tarefa or not tarefa.pasta:
            raise FileNotFoundError("Processamento não encontrado ou já expirado.")
        permitidos = {a["nome"] for a in tarefa.arquivos}
    if nome not in permitidos or Path(nome).name != nome:
        raise FileNotFoundError("Arquivo não disponibilizado.")
    caminho = (tarefa.pasta / nome).resolve()
    if tarefa.pasta.resolve() not in caminho.parents or not caminho.is_file():
        raise FileNotFoundError("Arquivo não encontrado ou já expirado.")
    return caminho
