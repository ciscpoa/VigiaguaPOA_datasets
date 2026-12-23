# -*- coding: utf-8 -*-
"""Aplicação web Dash do SisaguaPOA, pronta para GitHub + Render."""

from __future__ import annotations

import os
import re
from datetime import datetime

os.environ.setdefault("XDG_CACHE_HOME", "/tmp/sisaguapoa-cache")

import dash
import tarefas
from dash import Input, Output, State, dcc, html, no_update
from dash.exceptions import PreventUpdate
from flask import jsonify, send_file


def opcoes_bancos():
    return [{"label": b["title"], "value": b["name"]} for b in tarefas.CATALOGO.bancos]


def render_dicionarios():
    cartoes = []
    for banco in tarefas.CATALOGO.bancos:
        recursos = [
            r for r in banco.get("resources", [])
            if str(r.get("format", "")).upper() in {"ODT", "PDF"} and r.get("url")
        ]
        for recurso in recursos:
            titulo = banco["title"].removeprefix("SISAGUA - ")
            formato = str(recurso["format"]).upper()
            cartoes.append(html.A(
                className="cartao-dicionario",
                href=recurso["url"],
                target="_blank",
                rel="noopener noreferrer",
                **{"aria-label": f"Baixar {recurso.get('name') or 'dicionário'} em {formato}"},
                children=[
                    html.Span(f"{formato} · documento oficial", className="formato-dicionario"),
                    html.Strong(titulo),
                    html.Span(recurso.get("name") or "Dicionário de dados", className="nome-dicionario"),
                ],
            ))
    if not cartoes:
        return html.P("Nenhum dicionário foi encontrado no catálogo.", className="estado-vazio")
    return cartoes


def periodo(texto: str | None, rotulo: str):
    texto = (texto or "").strip()
    try:
        if not re.fullmatch(r"(?:0[1-9]|1[0-2])/\d{4}", texto):
            raise ValueError
        data = datetime.strptime(texto, "%m/%Y")
        return data.year, data.month
    except ValueError:
        raise ValueError(f"{rotulo} deve usar o formato MM/AAAA, por exemplo 01/2025.") from None


def validar_periodos(inicio_texto, fim_texto):
    inicio = periodo(inicio_texto, "A competência inicial")
    fim = periodo(fim_texto, "A competência final")
    if inicio > fim:
        raise ValueError("A competência inicial não pode ser posterior à final.")
    meses = (fim[0] * 12 + fim[1]) - (inicio[0] * 12 + inicio[1]) + 1
    if meses > 156:
        raise ValueError("Selecione no máximo 13 anos por extração para preservar a hospedagem gratuita.")
    return inicio, fim


def tamanho_humano(bytes_: int):
    mb = bytes_ / 1048576
    return f"{mb:.1f} MB" if mb >= 1 else f"{bytes_ / 1024:.0f} KB"


def link_arquivo(id_tarefa: str, arquivo: dict, principal=False):
    return html.A(
        f"Baixar {arquivo['nome']} ({tamanho_humano(arquivo['tamanho'])})",
        href=f"/download/{id_tarefa}/{arquivo['nome']}",
        target="_blank",
        rel="noopener noreferrer",
        className="botao botao-primario download-principal" if principal else "link-download",
        **{"aria-label": f"Baixar {arquivo['nome']}, {tamanho_humano(arquivo['tamanho'])}"},
    )


def render_resultado(snap):
    if not snap:
        return html.Div(className="estado-vazio", children=[
            html.H3("Os arquivos aparecem aqui"),
            html.P("Após a extração, esta área oferecerá o download das planilhas ou do pacote ZIP."),
        ])
    status = snap["status"]
    tipo = snap["tipo"]
    if status == "running":
        return html.Div(className="estado-vazio", children=[
            html.H3("Preparando os arquivos"),
            html.P("Mantenha esta página aberta. Os downloads serão liberados automaticamente ao final."),
        ])
    if status == "error":
        return html.Div(className="aviso aviso-erro", role="alert", children=[
            html.Strong("Não foi possível concluir"),
            html.P(snap["mensagem"]),
            html.P("Revise o período, execute o teste de acesso e consulte os detalhes técnicos abaixo."),
        ])
    if status == "cancelled":
        return html.Div(className="aviso", children=[
            html.Strong("Processamento cancelado"),
            html.P("Você pode ajustar os filtros e iniciar uma nova extração."),
        ])
    if tipo == "teste":
        testes = snap["resultado"].get("testes", [])
        api_ok = any("API de Dados Abertos: OK" in linha for linha in testes)
        csv_ok = any("Arquivo CSV/ZIP: OK" in linha for linha in testes)
        if not api_ok and not csv_ok:
            return html.Div(className="aviso aviso-erro", children=[
                html.Strong("Nenhuma fonte de extração respondeu"),
                html.P("Veja cada resultado no registro de execução e tente novamente."),
            ])
        if csv_ok:
            titulo = "Fontes de extração disponíveis" if api_ok else "Extração disponível pelo arquivo CSV/ZIP"
            mensagem = (
                "Você já pode iniciar a extração." if api_ok else
                "O arquivo oficial respondeu. Portal e API são opcionais para esta contingência; você já pode iniciar a extração."
            )
        else:
            titulo = "Extração disponível pela API"
            mensagem = "A API oficial respondeu; você já pode iniciar a extração."
        return html.Div(className="aviso aviso-sucesso", children=[
            html.Strong(titulo),
            html.P(mensagem),
        ])
    if tipo == "catalogo":
        return html.Div(className="aviso aviso-sucesso", children=[
            html.Strong("Catálogo atualizado"),
            html.P(snap["mensagem"]),
        ])
    linhas = snap["resultado"].get("linhas", 0)
    if not linhas:
        return html.Div(className="estado-vazio", children=[
            html.H3("Nenhum registro encontrado"),
            html.P("Não há registros de Porto Alegre no banco e período selecionados. Isso pode ser um resultado legítimo."),
        ])
    arquivos = snap["arquivos"]
    zip_principal = next((a for a in arquivos if a["tipo"] == "zip"), None)
    xlsx = [a for a in arquivos if a["tipo"] == "xlsx"]
    avisos = snap["resultado"].get("avisos", [])
    return html.Div(children=[
        html.Div(className="aviso aviso-sucesso", children=[
            html.Strong(f"{linhas:,} registros prontos para download".replace(",", ".")),
            html.P("Cada planilha tem no máximo 100.000 registros e uma aba Fontes."),
        ]),
        html.Div(className="downloads", children=[
            link_arquivo(snap["id"], zip_principal, True) if zip_principal else None,
            html.Div(className="lista-downloads" if not zip_principal else "lista-downloads secundaria", children=[
                link_arquivo(snap["id"], a, not zip_principal and i == 0) for i, a in enumerate(xlsx)
            ]) if not zip_principal else html.Details(className="partes", children=[
                html.Summary(f"Baixar as {len(xlsx)} partes separadamente"),
                html.Div(className="lista-downloads", children=[link_arquivo(snap["id"], a) for a in xlsx]),
            ]),
        ]),
        html.Details(className="avisos-extracao" if avisos else "sem-exibicao", children=[
            html.Summary("Observações da extração"),
            html.Ul([html.Li(a) for a in avisos]),
        ]) if avisos else None,
    ])


app = dash.Dash(
    __name__,
    meta_tags=[{"name": "viewport", "content": "width=device-width, initial-scale=1"}],
    title="SisaguaPOA",
    update_title="Processando...",
)
server = app.server
app.title = "VIGIAGUA — Dados de Porto Alegre"
app.index_string = """<!DOCTYPE html>
<html lang="pt-BR">
    <head>
        {%metas%}
        <title>{%title%}</title>
        <meta name="theme-color" content="#176a9d">
        <meta name="description" content="VIGIAGUA: dados do município de Porto Alegre, com planilhas de até 100.000 registros.">
        {%favicon%}
        {%css%}
    </head>
    <body>
        {%app_entry%}
        <footer>
            {%config%}
            {%scripts%}
            {%renderer%}
        </footer>
    </body>
</html>"""

hoje = datetime.now()
app.layout = html.Div(className="app-shell", children=[
    html.A("Pular para o conteúdo", href="#conteudo", className="skip-link"),
    html.Header(className="logos-painel", children=[
        html.Img(
            src="/assets/logos-saude.png",
            alt="CISC, DVS, SUS e Prefeitura de Porto Alegre — Secretaria de Saúde",
            className="logos-saude",
        ),
    ]),
    html.Main(id="conteudo", className="conteudo", children=[
        html.Header(className="cabecalho", children=[
            html.P("Vigilância da Qualidade da Água para Consumo Humano", className="sobre-titulo"),
            html.H1("VIGIAGUA: Dados do município de Porto Alegre"),
            html.P(
                "Escolha o banco e o período. O sistema filtra município e competência, processa em blocos e separa o resultado em arquivos de até 100.000 registros.",
                className="texto-apoio",
            ),
        ]),
        html.Section(id="filtros", className="secao", children=[
            html.Div(className="rotulo-secao", children=[html.Span("01"), html.H2("Filtros")]),
            html.Div(className="conteudo-secao", children=[
                html.Div(className="campo campo-banco", children=[
                    html.Label("Banco do SISAGUA", htmlFor="banco"),
                    dcc.Dropdown(
                        id="banco",
                        options=opcoes_bancos(),
                        value="sisagua-controle-mensal-infraestrutura-operacional",
                        clearable=False,
                        searchable=True,
                    ),
                ]),
                html.Div(className="campos-periodo", children=[
                    html.Div(className="campo", children=[
                        html.Label("Competência inicial", htmlFor="inicio"),
                        dcc.Input(
                            id="inicio", type="text", value=f"01/{hoje.year - 1}",
                            placeholder="MM/AAAA", maxLength=7, inputMode="numeric",
                        ),
                    ]),
                    html.Div(className="campo", children=[
                        html.Label("Competência final", htmlFor="fim"),
                        dcc.Input(
                            id="fim", type="text", value=f"{hoje.month:02d}/{hoje.year}",
                            placeholder="MM/AAAA", maxLength=7, inputMode="numeric",
                        ),
                    ]),
                ]),
                html.P(
                    "Use MM/AAAA. O filtro considera competência ou ano/mês da coleta. Bancos anuais e semestrais entram quando seus períodos se sobrepõem.",
                    id="ajuda-periodo", className="texto-menor",
                ),
                html.Div(className="acoes", children=[
                    html.Button("Baixar e filtrar", id="btn-extrair", type="button", className="botao botao-primario"),
                    html.Button("Testar acesso", id="btn-testar", type="button", className="botao"),
                    html.Button("Atualizar bancos", id="btn-catalogo", type="button", className="botao botao-discreto"),
                    html.Button("Cancelar", id="btn-cancelar", type="button", className="botao botao-perigo", disabled=True),
                ]),
                html.Div(id="form-message", className="mensagem-formulario", role="alert", **{"aria-live": "polite"}),
                html.P("Uma extração por vez nesta instância. Mantenha a página aberta durante o processamento.", className="texto-menor"),
            ]),
        ]),
        html.Section(id="andamento", className="secao", children=[
            html.Div(className="rotulo-secao", children=[html.Span("02"), html.H2("Andamento")]),
            html.Div(className="conteudo-secao", children=[
                html.Div(className="status", role="status", **{"aria-live": "polite"}, children=[
                    html.H3(id="status-titulo", children="Nenhum processamento iniciado"),
                    html.P(id="status-mensagem", children="Os estágios de download, leitura e gravação aparecerão aqui."),
                ]),
                html.Progress(id="progresso", max="100", value=None, className="progresso-indeterminado", **{"aria-label": "Progresso do processamento"}),
                html.Details(className="detalhes-log", children=[
                    html.Summary("Detalhes técnicos da execução"),
                    html.Pre(id="log", children="", tabIndex=0, **{"aria-label": "Registro técnico da execução"}),
                ]),
            ]),
        ]),
        html.Section(id="arquivos", className="secao", children=[
            html.Div(className="rotulo-secao", children=[html.Span("03"), html.H2("Arquivos")]),
            html.Div(id="resultados", className="conteudo-secao", children=render_resultado(None)),
        ]),
        html.Section(id="dicionarios", className="secao secao-final", children=[
            html.Div(className="rotulo-secao", children=[html.Span("04"), html.H2("Dicionários de dados")]),
            html.Div(className="conteudo-secao", children=[
                html.P(
                    "Consulte o significado das colunas, categorias e regras de cada banco. Os documentos oficiais abrem em uma nova guia e estão em ODT ou PDF.",
                    className="texto-apoio texto-dicionarios",
                ),
                html.Div(id="lista-dicionarios", className="grade-dicionarios", children=render_dicionarios()),
            ]),
        ]),
        html.Footer(className="rodape", children=[
            html.P("Dados públicos. Nenhuma senha institucional é solicitada ou armazenada."),
            html.P("Os arquivos temporários da hospedagem expiram; baixe o resultado ao final."),
        ]),
    ]),
    dcc.Store(id="job-atual"),
    dcc.Store(id="cancelamento-registrado"),
    dcc.Interval(id="poll", interval=2000, n_intervals=0, disabled=True),
])


@app.callback(
    Output("job-atual", "data"),
    Output("form-message", "children"),
    Output("poll", "disabled", allow_duplicate=True),
    Output("resultados", "children", allow_duplicate=True),
    Output("log", "children", allow_duplicate=True),
    Output("status-titulo", "children", allow_duplicate=True),
    Output("status-mensagem", "children", allow_duplicate=True),
    Input("btn-extrair", "n_clicks"),
    Input("btn-testar", "n_clicks"),
    Input("btn-catalogo", "n_clicks"),
    State("banco", "value"),
    State("inicio", "value"),
    State("fim", "value"),
    prevent_initial_call=True,
)
def iniciar_operacao(n_extrair, n_testar, n_catalogo, banco, inicio_texto, fim_texto):
    if not dash.callback_context.triggered:
        raise PreventUpdate
    botao = dash.callback_context.triggered[0]["prop_id"].split(".")[0]
    try:
        if botao == "btn-extrair":
            inicio, fim = validar_periodos(inicio_texto, fim_texto)
            snap = tarefas.iniciar("extracao", banco, inicio, fim)
        elif botao == "btn-testar":
            snap = tarefas.iniciar("teste", banco)
        elif botao == "btn-catalogo":
            snap = tarefas.iniciar("catalogo")
        else:
            raise PreventUpdate
    except (ValueError, tarefas.FilaOcupada) as exc:
        return (
            no_update,
            html.Span(str(exc), className="texto-erro"),
            no_update,
            no_update,
            no_update,
            no_update,
            no_update,
        )
    return (
        snap,
        "",
        False,
        render_resultado(snap),
        "\n".join(snap["logs"]),
        "Processamento em andamento",
        snap["mensagem"],
    )


@app.callback(
    Output("status-titulo", "children"),
    Output("status-mensagem", "children"),
    Output("progresso", "value"),
    Output("progresso", "className"),
    Output("log", "children"),
    Output("resultados", "children"),
    Output("btn-extrair", "disabled"),
    Output("btn-testar", "disabled"),
    Output("btn-catalogo", "disabled"),
    Output("btn-cancelar", "disabled"),
    Output("poll", "disabled"),
    Output("banco", "options"),
    Output("lista-dicionarios", "children"),
    Input("poll", "n_intervals"),
    State("job-atual", "data"),
    prevent_initial_call=True,
)
def acompanhar(_intervalos, job):
    if not job or not job.get("id"):
        raise PreventUpdate
    snap = tarefas.obter(job["id"])
    if snap is None:
        return (
            "Processamento expirado",
            "A hospedagem removeu esta tarefa temporária. Inicie uma nova extração.",
            None,
            "progresso-indeterminado",
            "",
            html.Div(className="aviso aviso-erro", children="Resultado temporário expirado. Inicie uma nova extração."),
            False,
            False,
            False,
            True,
            True,
            no_update,
            no_update,
        )
    running = snap["status"] == "running"
    titulos = {
        "running": "Processamento em andamento",
        "done": "Processamento concluído",
        "error": "Processamento interrompido",
        "cancelled": "Processamento cancelado",
    }
    progresso = snap["progresso"]
    if progresso is not None:
        progresso = round(progresso * 100, 2)
    atualizou_catalogo = snap["tipo"] == "catalogo" and snap["status"] == "done"
    opcoes = opcoes_bancos() if atualizou_catalogo else no_update
    dicionarios = render_dicionarios() if atualizou_catalogo else no_update
    return (
        titulos.get(snap["status"], "Andamento"),
        snap["mensagem"],
        progresso,
        "progresso-indeterminado" if running and snap["progresso"] is None else "progresso-determinado",
        "\n".join(snap["logs"]),
        render_resultado(snap),
        running,
        running,
        running,
        not running,
        not running,
        opcoes,
        dicionarios,
    )


@app.callback(
    Output("cancelamento-registrado", "data"),
    Input("btn-cancelar", "n_clicks"),
    State("job-atual", "data"),
    prevent_initial_call=True,
)
def solicitar_cancelamento(_cliques, job):
    if not job or not job.get("id"):
        raise PreventUpdate
    tarefas.cancelar(job["id"])
    return {"id": job["id"], "em": datetime.now().isoformat()}


@server.route("/download/<id_tarefa>/<path:nome>")
def baixar(id_tarefa, nome):
    try:
        caminho = tarefas.caminho_download(id_tarefa, nome)
    except FileNotFoundError as exc:
        return jsonify({"erro": str(exc)}), 404
    return send_file(
        caminho,
        as_attachment=True,
        download_name=caminho.name,
        conditional=True,
        max_age=0,
    )


@server.route("/healthz")
def healthz():
    return jsonify({"status": "ok", "tarefas_ativas": tarefas.quantidade_ativas()})


@server.after_request
def cabecalhos_seguranca(resposta):
    resposta.headers["X-Content-Type-Options"] = "nosniff"
    resposta.headers["Referrer-Policy"] = "no-referrer"
    resposta.headers["X-Frame-Options"] = "DENY"
    if resposta.mimetype == "text/html":
        resposta.headers["Cache-Control"] = "no-store"
    return resposta


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8050")),
        debug=os.environ.get("DASH_DEBUG") == "1",
    )
