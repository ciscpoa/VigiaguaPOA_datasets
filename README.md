# SisaguaPOA — aplicação Dash

Página web para consultar dados abertos do SISAGUA, filtrar **Porto Alegre** e um período, processar os arquivos em blocos e baixar planilhas XLSX de até **50.000 registros** por arquivo.

## O que o usuário final precisa fazer

1. Abrir o link da aplicação.
2. Selecionar banco e competências no formato `MM/AAAA`.
3. Clicar em **Baixar e filtrar**.
4. Manter a página aberta durante o processamento.
5. Baixar as planilhas ou o ZIP pelo navegador.

Não é necessário instalar Python, usar GitHub, acessar o Render, abrir o Colab ou editar código.

## Arquitetura

- **GitHub:** código e versionamento.
- **Render:** execução do servidor Dash/Python.
- **Navegador:** interface, progresso e download dos resultados.
- **Fontes oficiais:** Portal de Dados Abertos do SUS, API de Dados Abertos e arquivos CSV/ZIP do Ministério da Saúde.

A extração acontece na hospedagem, não na rede do usuário. A aplicação usa API quando há filtros úteis e CSV como contingência. Também possui cache temporário, cancelamento, atualização do catálogo e teste de conectividade.

## Publicação sem usar linha de comando

### 1. Criar o repositório no GitHub

1. Entre no GitHub e clique em **New repository**.
2. Escolha um nome, por exemplo `sisaguapoa-dash`.
3. Deixe o repositório público ou privado, conforme sua preferência.
4. Na página do repositório, clique em **uploading an existing file**.
5. Envie **todos os arquivos e pastas deste projeto**, mantendo `assets/`, `app.py`, `tarefas.py`, `nucleo_sisagua.py`, `catalogo_sisagua.json`, `requirements.txt`, `render.yaml`, `Procfile` e `runtime.txt` na raiz.
6. Clique em **Commit changes**.

Não é necessário instalar Git nem editar os arquivos.

### 2. Conectar o Render

1. Crie ou acesse sua conta gratuita no Render, preferencialmente conectando-a ao GitHub.
2. No Dashboard, clique em **New > Blueprint Instance**.
3. Autorize o acesso ao GitHub e selecione o repositório criado.
4. O Render lerá o `render.yaml` e apresentará o serviço `sisaguapoa`.
5. Confirme o plano **Free** e inicie a implantação.
6. Aguarde o build e o health check em `/healthz`.
7. Abra o endereço fornecido pelo Render no topo do serviço.

Se a opção Blueprint não estiver disponível, use **New > Web Service** e preencha:

- **Runtime:** Python
- **Build Command:** `pip install --upgrade pip && pip install -r requirements.txt`
- **Start Command:** `python -m gunicorn app:server --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 120`
- **Health Check Path:** `/healthz`
- **Python Version:** `3.12.8`
- **Plano:** Free

### 3. Primeiro uso

1. Abra o link. Na primeira abertura após hibernação, o serviço pode levar cerca de um minuto para acordar.
2. Clique em **Testar acesso**.
3. Se o CSV e a API responderem, execute uma extração pequena para validar o fluxo.
4. Compartilhe o link com os usuários do Vigiagua.

## Atualizações

Com `autoDeploy` ativo, alterações enviadas ao repositório iniciam uma nova implantação. Pelo próprio GitHub, é possível usar **Add file > Upload files** para substituir os arquivos.

## Limites e cuidados

- Cada planilha XLSX contém no máximo 50.000 registros. Resultados maiores são divididos em partes de 50.000 e também reunidos em um ZIP.
- Uma extração por vez nesta instância, para controlar memória e CPU do plano gratuito.
- A página deve permanecer aberta durante o processamento; o intervalo de atualização também mantém a atividade da sessão.
- Os resultados são temporários e a tarefa expira após seis horas. Reinicializações da hospedagem podem removê-los antes; baixe o resultado ao final.
- O armazenamento do plano gratuito é temporário. Cache e catálogo atualizado podem ser baixados novamente após uma reinicialização.
- O link é público para quem o conhecer. Não há autenticação, dados pessoais ou senhas no projeto.
- Não aumente o número de workers do Gunicorn sem substituir o gerenciamento local de tarefas por fila/armazenamento compartilhado.
- Para uso intenso ou necessidade de disponibilidade garantida, considere uma instância paga ou hospedagem interna da Prefeitura.

## Solução de problemas

- **Página demora para abrir:** aguarde a saída da hibernação.
- **API falha:** a aplicação tenta automaticamente os CSVs oficiais.
- **Portal, API e CSV falham:** abra os detalhes do teste de acesso e verifique o status dos serviços ou da conexão da hospedagem.
- **Já existe processamento em andamento:** aguarde a conclusão da tarefa atual.
- **Arquivo expirado:** execute novamente a extração e baixe o resultado imediatamente.
- **Memória insuficiente:** reduza o período selecionado; cada extração aceita no máximo 13 anos.
- **Nenhum registro encontrado:** pode ser um resultado legítimo; nem todo banco contém Porto Alegre em todas as competências.

## Execução local opcional

Esta etapa não é necessária para publicar nem para os usuários finais.

```bash
python -m venv .venv
.venv\Scripts\activate  # Windows
pip install -r requirements.txt
python app.py
```

Abra `http://127.0.0.1:8050`.

## Testes automatizados

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

Os testes não fazem download das bases oficiais. Eles cobrem filtros de município e período, datas brasileiras e ISO, consultas à API, falhas de rede, geração e particionamento de XLSX, cancelamento, expiração e segurança das rotas de download.

## Estrutura

- `app.py`: interface Dash, callbacks e rotas de download/health check.
- `tarefas.py`: fila local, segundo plano, cancelamento, expiração e pacotes ZIP.
- `nucleo_sisagua.py`: download, API, leitura em chunks, filtros e XLSX.
- `catalogo_sisagua.json`: bancos e recursos oficiais.
- `assets/`: estilos, fontes locais IBM Plex, imagem de Porto Alegre e logos institucionais.
- `render.yaml` / `Procfile`: inicialização no Render.
- `tests/` e `requirements-dev.txt`: testes automatizados de regressão e suas dependências adicionais.

## Verificações realizadas

- 36 testes automatizados de regressão, sem acesso às bases oficiais durante a execução.
- Navegação e validação de formulário em Chromium.
- Teste de acesso em segundo plano e tratamento de falhas.
- Extração real do CSV nacional de Infraestrutura Operacional, com 62 registros de Porto Alegre em 01/2015.
- Download do XLSX pelo navegador e conferência de município, ano, mês e quantidade de registros.
- Empacotamento de múltiplas partes em ZIP e bloqueio de caminhos não autorizados.
- Console sem erros e layout móvel sem rolagem horizontal.
- Inicialização com Gunicorn usando o mesmo comando do Render.

As fontes IBM Plex acompanham o projeto com sua licença; veja `CREDITS.md`.
