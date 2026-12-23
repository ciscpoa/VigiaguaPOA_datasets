# -*- coding: utf-8 -*-
import unittest

import app
import tarefas


class TestesPeriodos(unittest.TestCase):
    def test_aceita_exatamente_treze_anos(self):
        self.assertEqual(
            app.validar_periodos("01/2010", "12/2022"),
            ((2010, 1), (2022, 12)),
        )

    def test_recusa_treze_anos_e_um_mes(self):
        with self.assertRaisesRegex(ValueError, "no máximo 13 anos"):
            app.validar_periodos("01/2010", "01/2023")

    def test_exige_mm_aaaa_com_duas_casas_no_mes(self):
        for texto in [None, "", "1/2024", "13/2024", "00/2024", "01-2024"]:
            with self.subTest(texto=texto), self.assertRaises(ValueError):
                app.periodo(texto, "A competência")

    def test_recusa_periodo_invertido(self):
        with self.assertRaisesRegex(ValueError, "não pode ser posterior"):
            app.validar_periodos("02/2024", "01/2024")


class TestesRotasEEntradas(unittest.TestCase):
    def test_banco_inexistente_gera_erro_amigavel_e_libera_vaga(self):
        with self.assertRaisesRegex(ValueError, "não está mais disponível"):
            tarefas.iniciar("teste", "banco-inexistente")
        self.assertTrue(tarefas.VAGA.acquire(blocking=False))
        tarefas.VAGA.release()

    def test_extracao_exige_banco(self):
        with self.assertRaisesRegex(ValueError, "Selecione um banco"):
            tarefas.iniciar("extracao")

    def test_healthz_usa_instantaneo_das_tarefas(self):
        with app.server.test_client() as cliente:
            resposta = cliente.get("/healthz")
        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(resposta.get_json()["status"], "ok")
        self.assertIsInstance(resposta.get_json()["tarefas_ativas"], int)


if __name__ == "__main__":
    unittest.main()
