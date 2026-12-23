# -*- coding: utf-8 -*-
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import requests
from openpyxl import load_workbook

from nucleo_sisagua import (
    API_CONFIG,
    CanceladoPeloUsuario,
    ExcelParticionado,
    Notificador,
    _consultas_api,
    _converter_datas,
    _recursos_csv,
    _requisicao,
    _sessao,
    filtrar_dataframe,
    testar_acesso as verificar_acesso_sisagua,
)


class RespostaFalsa:
    def __init__(self, status_code):
        self.status_code = status_code
        self.headers = {}
        self.closed = False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)

    def close(self):
        self.closed = True


class SessaoFalsa:
    def __init__(self, respostas):
        self.respostas = list(respostas)
        self.chamadas = 0

    def request(self, *_args, **_kwargs):
        self.chamadas += 1
        return self.respostas.pop(0)


class TestesDatas(unittest.TestCase):
    def test_formatos_brasileiros_ambiguos_usam_dia_primeiro(self):
        serie = pd.Series(["01/02/2024", "01-02-2024", "13/02/2024"])
        datas = _converter_datas(serie)
        self.assertEqual(datas.iloc[0], pd.Timestamp("2024-02-01"))
        self.assertEqual(datas.iloc[1], pd.Timestamp("2024-02-01"))
        self.assertEqual(datas.iloc[2], pd.Timestamp("2024-02-13"))

    def test_formatos_iso_permanecem_ano_mes_dia(self):
        datas = _converter_datas(pd.Series(["2024-02-01", "2024/02/01", "2024-02-01T10:30:00"]))
        self.assertEqual(datas.iloc[0], pd.Timestamp("2024-02-01"))
        self.assertEqual(datas.iloc[1], pd.Timestamp("2024-02-01"))
        self.assertEqual(datas.iloc[2], pd.Timestamp("2024-02-01 10:30:00"))

    def test_data_invalida_retorna_nat(self):
        self.assertTrue(pd.isna(_converter_datas(pd.Series(["99/99/2024"])).iloc[0]))


class TestesFiltro(unittest.TestCase):
    def test_codigo_ibge_tem_prioridade_sobre_nome_conflitante(self):
        df = pd.DataFrame({
            "Código IBGE": [123456, None, 431490, 4314902],
            "Município": ["Porto Alegre"] * 4,
            "Ano": [2024] * 4,
            "Mês": [2] * 4,
        })
        avisos = []
        saida = filtrar_dataframe(df, (2024, 2), (2024, 2), avisos)
        self.assertEqual(saida.index.tolist(), [1, 2, 3])
        self.assertEqual(len(avisos), 1)
        self.assertIn("código IBGE divergente", avisos[0])

    def test_nome_e_usado_quando_codigo_esta_ausente_ou_invalido(self):
        df = pd.DataFrame({
            "Código IBGE": ["", "sem código", "123456"],
            "Município": [" Porto  Alegre ", "PORTO ALEGRE", "Porto Alegre"],
            "Ano": [2024] * 3,
            "Mês": [2] * 3,
        })
        saida = filtrar_dataframe(df, (2024, 2), (2024, 2), [])
        self.assertEqual(saida.index.tolist(), [0, 1])

    def test_data_da_coleta_supre_competencia_ausente(self):
        df = pd.DataFrame({
            "Município": ["Porto Alegre"] * 3,
            "Ano": ["", "", "2024"],
            "Mês": ["", "", "2"],
            "Data da coleta": ["01/02/2024", "01/01/2024", "2024-02-15"],
        })
        saida = filtrar_dataframe(df, (2024, 2), (2024, 2), [])
        self.assertEqual(saida.index.tolist(), [0, 2])

    def test_data_brasileira_filtra_o_mes_correto(self):
        df = pd.DataFrame({
            "Município": ["Porto Alegre"] * 3,
            "Data da coleta": ["01/02/2024", "02/01/2024", "01-02-2024"],
        })
        saida = filtrar_dataframe(df, (2024, 2), (2024, 2), [])
        self.assertEqual(saida["Data da coleta"].tolist(), ["01/02/2024", "01-02-2024"])

    def test_semestre_usa_sobreposicao_com_o_periodo(self):
        df = pd.DataFrame({
            "Município": ["Porto Alegre"] * 3,
            "Ano": [2024] * 3,
            "Semestre": [1, 2, 3],
        })
        saida = filtrar_dataframe(df, (2024, 6), (2024, 7), [])
        self.assertEqual(saida["Semestre"].tolist(), [1, 2])

    def test_banco_anual_entra_quando_o_ano_se_sobrepoe(self):
        df = pd.DataFrame({"Município": ["Porto Alegre"], "Ano": [2024]})
        self.assertEqual(len(filtrar_dataframe(df, (2024, 2), (2024, 2), [])), 1)
        self.assertEqual(len(filtrar_dataframe(df, (2025, 1), (2025, 12), [])), 0)

    def test_banco_sem_data_mantendo_municipio_gera_aviso(self):
        df = pd.DataFrame({"Município": ["Porto Alegre", "Canoas"]})
        avisos = []
        saida = filtrar_dataframe(df, (2024, 1), (2024, 12), avisos)
        self.assertEqual(saida["Município"].tolist(), ["Porto Alegre"])
        self.assertEqual(len(avisos), 1)

    def test_banco_sem_municipio_e_recusado(self):
        with self.assertRaisesRegex(ValueError, "município/código IBGE"):
            filtrar_dataframe(pd.DataFrame({"Valor": [1]}), (2024, 1), (2024, 12), [])


class TestesConsultasAPI(unittest.TestCase):
    def test_ano_completo_agrupa_em_uma_consulta(self):
        config = API_CONFIG["sisagua-controle-mensal-parametros-basicos"]
        consultas = _consultas_api(config, (2024, 1), (2024, 12))
        self.assertEqual(consultas, [{"codigo_ibge": 431490, "ano_de_referencia": 2024}])

    def test_ate_tres_meses_mantem_consultas_mensais(self):
        config = API_CONFIG["sisagua-controle-mensal-parametros-basicos"]
        consultas = _consultas_api(config, (2024, 1), (2024, 3))
        self.assertEqual(len(consultas), 3)
        self.assertEqual([c["mes_de_referencia"] for c in consultas], [1, 2, 3])

    def test_quatro_meses_agrupam_por_ano_e_filtro_local_limita_o_periodo(self):
        config = API_CONFIG["sisagua-vigilancia-parametros-basicos"]
        consultas = _consultas_api(config, (2024, 2), (2024, 5))
        self.assertEqual(consultas, [{"codigo_ibge": 431490, "ano": 2024}])
        registros = pd.DataFrame({
            "codigo_ibge": [431490] * 5,
            "ano": [2024] * 5,
            "mes": [1, 2, 3, 4, 5],
        })
        saida = filtrar_dataframe(registros, (2024, 2), (2024, 5), [])
        self.assertEqual(saida["mes"].tolist(), [2, 3, 4, 5])

    def test_periodo_entre_anos_agrupa_cada_ano(self):
        config = API_CONFIG["sisagua-controle-mensal-parametros-basicos"]
        consultas = _consultas_api(config, (2023, 1), (2024, 12))
        self.assertEqual(len(consultas), 2)
        self.assertEqual([c["ano_de_referencia"] for c in consultas], [2023, 2024])


class TestesRedeERecursos(unittest.TestCase):
    def test_erro_http_permanente_nao_tenta_novamente(self):
        sessao = SessaoFalsa([RespostaFalsa(404)])
        with self.assertRaisesRegex(RuntimeError, "HTTP 404"):
            _requisicao(sessao, "GET", "https://exemplo.test")
        self.assertEqual(sessao.chamadas, 1)

    def test_erro_temporario_tenta_novamente(self):
        sessao = SessaoFalsa([RespostaFalsa(503), RespostaFalsa(200)])
        with patch("nucleo_sisagua.time.sleep"):
            resposta = _requisicao(sessao, "GET", "https://exemplo.test")
        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(sessao.chamadas, 2)

    def test_json_nao_desativa_compressao_http(self):
        sessao = _sessao()
        try:
            self.assertNotEqual(sessao.headers.get("Accept-Encoding"), "identity")
        finally:
            sessao.close()

    def test_banco_sem_endpoint_nao_testa_api_desnecessariamente(self):
        banco = {"name": "sisagua-controle-mensal-infraestrutura-operacional", "resources": []}
        with patch("nucleo_sisagua._requisicao", return_value=RespostaFalsa(200)) as requisicao:
            linhas = verificar_acesso_sisagua(banco, Notificador())
        urls = [chamada.args[2] for chamada in requisicao.call_args_list]
        self.assertFalse(any("/static/swagger.json" in url for url in urls))
        self.assertTrue(any("não se aplica a este banco" in linha for linha in linhas))

    def test_ano_pode_ser_identificado_na_url_e_urls_duplicadas_sao_ignoradas(self):
        recurso = {"name": "CSV", "format": "CSV", "url": "https://exemplo.test/base_2024_csv.zip"}
        banco = {"resources": [recurso, dict(recurso)]}
        avisos = []
        selecionados = _recursos_csv(banco, (2024, 1), (2024, 12), avisos)
        self.assertEqual(selecionados, [recurso])
        self.assertEqual(len(avisos), 1)


class TestesExcel(unittest.TestCase):
    def test_particao_conteudo_estilo_e_protecao_contra_formulas(self):
        with tempfile.TemporaryDirectory() as tmp:
            writer = ExcelParticionado(
                Path(tmp), "teste", ["https://fonte.test"], "Banco teste",
                (2024, 1), (2024, 12), Notificador(), limite=2,
            )
            writer.adicionar(pd.DataFrame({
                "A": ["=1+1", "x\x01y", None],
                "B": [1, pd.NA, "texto"],
            }))
            arquivos = writer.finalizar()
            self.assertEqual(len(arquivos), 2)
            self.assertEqual(writer.linhas, 3)

            wb = load_workbook(arquivos[0], data_only=False)
            self.assertEqual(wb.sheetnames, ["Fontes", "Dados"])
            ws = wb["Dados"]
            self.assertEqual(ws.max_row, 3)
            self.assertEqual(ws["A2"].value, "=1+1")
            self.assertEqual(ws["A2"].data_type, "s")
            self.assertEqual(ws["A3"].value, "xy")
            self.assertEqual(ws.freeze_panes, "A2")
            self.assertEqual(ws.auto_filter.ref, "A1:B3")
            self.assertFalse(ws.sheet_view.showGridLines)
            self.assertIn("https://fonte.test", [c.value for c in wb["Fontes"]["B"]])

            segunda = load_workbook(arquivos[1], read_only=True)["Dados"]
            self.assertEqual(segunda.max_row, 2)
            self.assertEqual(segunda["B2"].value, "texto")

    def test_cancelamento_descarta_arquivos_incompletos(self):
        with tempfile.TemporaryDirectory() as tmp:
            evento = threading.Event()
            evento.set()
            writer = ExcelParticionado(
                Path(tmp), "teste", [], "Banco", (2024, 1), (2024, 12),
                Notificador(), cancelado=evento,
            )
            with self.assertRaises(CanceladoPeloUsuario):
                writer.adicionar(pd.DataFrame({"A": [1]}))
            writer.descartar()
            self.assertEqual(list(Path(tmp).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
