# -*- coding: utf-8 -*-
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import tarefas
from nucleo_sisagua import ResultadoExtracao


class TestesTarefas(unittest.TestCase):
    def setUp(self):
        self.temporario = tempfile.TemporaryDirectory()
        self.raiz_original = tarefas.RAIZ
        tarefas.RAIZ = Path(self.temporario.name)
        with tarefas.TRAVA:
            tarefas.TAREFAS.clear()

    def tearDown(self):
        with tarefas.TRAVA:
            tarefas.TAREFAS.clear()
        tarefas.RAIZ = self.raiz_original
        self.temporario.cleanup()

    def test_execucao_conclui_registra_arquivo_e_libera_vaga(self):
        def extracao_falsa(_banco, _inicio, _fim, destino, *_args):
            destino = Path(destino)
            arquivo = destino / "resultado.xlsx"
            arquivo.write_bytes(b"conteudo de teste")
            return ResultadoExtracao(arquivos=[str(arquivo)], linhas=1, registros_lidos=2)

        with patch.object(tarefas, "extrair", side_effect=extracao_falsa):
            snap = tarefas.iniciar(
                "extracao",
                "sisagua-controle-mensal-infraestrutura-operacional",
                (2024, 1),
                (2024, 1),
            )
            limite = time.time() + 5
            while snap["status"] == "running" and time.time() < limite:
                time.sleep(0.02)
                snap = tarefas.obter(snap["id"])

        self.assertEqual(snap["status"], "done")
        self.assertEqual(snap["resultado"]["linhas"], 1)
        self.assertEqual(snap["arquivos"][0]["nome"], "resultado.xlsx")
        self.assertIsNotNone(tarefas.TAREFAS[snap["id"]].finalizada_em)
        self.assertTrue(tarefas.VAGA.acquire(blocking=False))
        tarefas.VAGA.release()

    def test_fila_ocupada_nao_cria_segunda_tarefa(self):
        self.assertTrue(tarefas.VAGA.acquire(blocking=False))
        try:
            with self.assertRaises(tarefas.FilaOcupada):
                tarefas.iniciar("catalogo")
        finally:
            tarefas.VAGA.release()

    def test_expiracao_conta_a_partir_da_conclusao(self):
        agora = time.time()
        pasta = Path(self.temporario.name) / "recente"
        pasta.mkdir()
        tarefa = tarefas.Tarefa(
            id="recente", tipo="teste", banco=None, pasta=pasta, status="done",
            criada_em=agora - 7 * 3600, finalizada_em=agora - 60,
        )
        tarefas.TAREFAS[tarefa.id] = tarefa
        tarefas._limpar_antigas()
        self.assertIn("recente", tarefas.TAREFAS)
        self.assertTrue(pasta.exists())

        tarefa.finalizada_em = agora - 7 * 3600
        tarefas._limpar_antigas()
        self.assertNotIn("recente", tarefas.TAREFAS)
        self.assertFalse(pasta.exists())

    def test_download_bloqueia_caminho_nao_autorizado(self):
        pasta = Path(self.temporario.name) / "job"
        pasta.mkdir()
        permitido = pasta / "resultado.xlsx"
        permitido.write_bytes(b"ok")
        tarefa = tarefas.Tarefa(
            id="job", tipo="extracao", banco=None, pasta=pasta, status="done",
            arquivos=[{"nome": permitido.name, "tamanho": 2, "tipo": "xlsx"}],
        )
        tarefas.TAREFAS[tarefa.id] = tarefa
        self.assertEqual(tarefas.caminho_download("job", "resultado.xlsx"), permitido)
        for nome in ["../resultado.xlsx", "outro.xlsx", "/tmp/resultado.xlsx"]:
            with self.subTest(nome=nome), self.assertRaises(FileNotFoundError):
                tarefas.caminho_download("job", nome)


if __name__ == "__main__":
    unittest.main()
