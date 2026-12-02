# Whirlpool E-mails em produção

O fluxo é manual pela página **Whirlpool · E-mails**. A sessão Nexus existente
identifica o usuário, e `WHIRLPOOL_PORTAL_AUTHORIZED_USERS` libera o módulo por
usuário do login, sem distinção de caixa. A Whirlpool não consulta o SSW nem o
Local Agent. O login global do Nexus permanece como está.

## Ambiente

Acrescente as variáveis Whirlpool de `.env.example` ao `.env` privado que o
Nexus carrega no checkout. Preserve os campos existentes e mantenha o arquivo
com modo `0600`. No bootstrap via Supervisor, o arquivo específico do Local
Agent (normalmente `/etc/nexus/local-agent.env`) tem outra finalidade.

| Variáveis | Valores |
|---|---|
| `WHIRLPOOL_DATA_DIR` | Diretório privado e persistente, por exemplo `/var/lib/nexus/whirlpool`. Todos os processos da instância precisam usar o mesmo diretório no mesmo host. |
| `WHIRLPOOL_PORTAL_AUTHORIZED_USERS` | Usuários Nexus aprovados, separados por vírgula. Vale para todo o módulo, inclusive simulação e download. |
| `WHIRLPOOL_PORTAL_ENABLED`, `WHIRLPOOL_PORTAL_DRY_RUN` | Para preparar prévias em produção, `true` e `false`. Para consultar o portal em modo de homologação sem envio, ambos `true`. |
| `WHIRLPOOL_PORTAL_URL_1/2`, `WHIRLPOOL_PORTAL_USER_1/2`, `WHIRLPOOL_PORTAL_PASSWORD_1/2` | URLs HTTPS e credenciais já aprovadas do portal Whirlpool. |
| `WHIRLPOOL_PORTAL_ALLOWED_HOSTS` | Hosts adicionais exatos de autenticação, redirecionamento e download, separados por vírgula. Hosts das duas URLs são incluídos automaticamente. |
| `WHIRLPOOL_PORTAL_MAX_TRANSPORTS`, `WHIRLPOOL_PORTAL_TIMEOUT_MS`, `WHIRLPOOL_PORTAL_NAVIGATION_TIMEOUT_MS`, `WHIRLPOOL_PORTAL_MAX_PDF_BYTES` | Limites do portal. Os padrões são 10 transportes, 45 s, 90 s e 25 MiB por PDF. |
| `WHIRLPOOL_PROXY_SERVER`, `WHIRLPOOL_PROXY_USER`, `WHIRLPOOL_PROXY_PASSWORD` | Use somente se o portal exigir o proxy já autorizado. |
| `WHIRLPOOL_MAIL_SUBJECT`, `WHIRLPOOL_MAIL_BODY` | Modelo comercial do legado incluído abaixo. O assunto preserva o padrão oficial. Os campos disponíveis são `$coletas`, `$transporte`, `$oi`, `$nf`, `$chave`, `$prazo` e `$planta`. |
| `WHIRLPOOL_SMTP_ENABLED` | Mantenha `false` para a primeira validação. Em `true`, ainda exige o modo de produção e confirmação de cada prévia. |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_TIMEOUT` | Configuração SMTP compartilhada já existente. A porta 465 usa TLS implícito e as demais usam STARTTLS. |

## Bloco para o .env

Copie o bloco e preencha os campos vazios com os valores autorizados. Preserve a
configuração `SMTP_*` existente. Grave em UTF-8 e mantenha as aspas simples do
assunto e do HTML multilinha. Use `$campo` sem chaves para evitar a interpolação
do python-dotenv. Use `$$` caso o HTML configurado precise de um dólar literal.

```dotenv
# Whirlpool: armazenamento privado, fora de /downloads e dos arquivos estaticos.
WHIRLPOOL_DATA_DIR=/var/lib/nexus/whirlpool
WHIRLPOOL_PORTAL_ENABLED=true
WHIRLPOOL_PORTAL_DRY_RUN=false
# Lista de usuarios Nexus (mesmo identificador do login), separada por virgulas.
WHIRLPOOL_PORTAL_AUTHORIZED_USERS=
WHIRLPOOL_SMTP_ENABLED=false
# Modelo oficial. Use variáveis com dólar e sem chaves.
WHIRLPOOL_MAIL_SUBJECT='Coleta: $coletas TR $transporte OI $oi NF $nf Chave $chave Prazo Máximo $prazo -'
WHIRLPOOL_MAIL_BODY='<p>Prezados,</p>
    <p>Segue em anexo pré cálculo de coleta/devolução, atentar-se para o tipo de operação.</p>
    <p>Qualquer problema informar no email
    <a href="mailto:reversa2@rodobrastransp.com.br">reversa2@rodobrastransp.com.br</a>,
    <a href="mailto:reversa3@rodobrastransp.com.br">reversa3@rodobrastransp.com.br</a>.
    </p>
    <p>Gratos,</p>
    <p><b>ATUALIZAR SEMPRE O SSW OPÇÃO 003</b></p>
    <p>Por gentileza coletar em até 3 dias úteis a mercadoria referente a declaração em anexo.<br>
    Em caso de:</p>
    <p>
    Coleta SIMULTÂNEA - Observe que a nfd está em anexo;<br>
    Coleta de RECUSA - SOLICITAR ressalva, é com esse documento que provamos o insucesso no cliente. O material está em sua unidade. Emitir e embarcar a partir da solicitação;<br>
    COLETA NORMAL - Realizar agendamento com o cliente. Contato enviado em e-mail paralelo;
    </p>
    <p>Emitir o cte conforme pré cálculo em anexo.</p>
    <p>O descumprimento de quaisquer item acima está passível de multa.</p>
    <p>Grato,</p>'
WHIRLPOOL_MAIL_CC=
WHIRLPOOL_MAIL_FROM_NAME=
WHIRLPOOL_MAIL_SIGNATURE_FILE=
WHIRLPOOL_PORTAL_MAX_TRANSPORTS=10
WHIRLPOOL_PORTAL_TIMEOUT_MS=45000
WHIRLPOOL_PORTAL_NAVIGATION_TIMEOUT_MS=90000
WHIRLPOOL_PORTAL_MAX_PDF_BYTES=26214400
WHIRLPOOL_PORTAL_URL_1=
WHIRLPOOL_PORTAL_URL_2=
WHIRLPOOL_PORTAL_USER_1=
WHIRLPOOL_PORTAL_PASSWORD_1=
WHIRLPOOL_PORTAL_USER_2=
WHIRLPOOL_PORTAL_PASSWORD_2=
WHIRLPOOL_PORTAL_ALLOWED_HOSTS=
WHIRLPOOL_PROXY_SERVER=
WHIRLPOOL_PROXY_USER=
WHIRLPOOL_PROXY_PASSWORD=
# O envio Whirlpool reutiliza SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD,
# SMTP_FROM e SMTP_TIMEOUT ja configurados no Nexus.
```

- `WHIRLPOOL_MAIL_CC` aceita endereços explícitos separados por vírgula ou ponto e vírgula.
- `WHIRLPOOL_MAIL_FROM_NAME` define o nome de exibição do remetente usado no SMTP.
- `WHIRLPOOL_MAIL_SIGNATURE_FILE` aceita caminho absoluto de arquivo HTML privado
  em UTF-8. Em Linux, use modo `0600`. O HTML da assinatura e do corpo é
  sanitizado uma vez para a prévia e o SMTP. Tags de texto, links HTTPS, HTTP ou
  mailto e destaques são preservados. Scripts, estilos e conteúdo externo ativo
  ficam fora de ambas as versões.
- Use células como texto para chaves de NF-e e identificadores longos. O Excel
  pode perder precisão em células numéricas com mais de 15 dígitos. Essas linhas
  ficam em pendência. A planilha original é preservada.

## Aplicação na VPS

O exemplo usa o checkout, usuário e ambiente virtual definidos na referência
do Supervisor no repositório. Execute depois que o commit aprovado estiver
disponível no remoto. Para adiantar a configuração, execute a partir de
`install -d` e deixe o SMTP desativado.

```bash
sudo -u automacao git -C /home/automacao/bots/ssw_tool fetch origin feat/nexus-agent-multiuser
sudo -u automacao git -C /home/automacao/bots/ssw_tool switch feat/nexus-agent-multiuser
sudo -u automacao git -C /home/automacao/bots/ssw_tool merge --ff-only origin/feat/nexus-agent-multiuser
sudo install -d -m 700 -o automacao -g automacao /var/lib/nexus/whirlpool
sudo -u automacao touch /home/automacao/bots/ssw_tool/.env
sudo -u automacao chmod 600 /home/automacao/bots/ssw_tool/.env
sudo -u automacao nano /home/automacao/bots/ssw_tool/.env
```

No editor, configure as variáveis acima. Depois, no mesmo checkout:

```bash
cd /home/automacao/bots/ssw_tool
sudo -u automacao /home/automacao/venv/bin/python -m pip install -r requirements.txt
sudo /home/automacao/venv/bin/python -m playwright install-deps chromium
sudo -Hu automacao /home/automacao/venv/bin/python -m playwright install chromium
sudo supervisorctl restart ssw_web
sudo supervisorctl status ssw_web
```

## Operação e recuperação

1. Carregue uma planilha aprovada, simule, consulte o portal e abra a prévia.
2. Confira TO da aba `email`, CC configurado, assunto, corpo HTML e os dois PDFs.
   Só transportes elegíveis e pendentes são consultados. Um transporte com
   campos comerciais, destinatários ou estados divergentes fica bloqueado.
   Linhas equivalentes podem compartilhar uma mensagem e seus PDFs.
3. Após aprovação operacional, habilite SMTP e reinicie o serviço. Entre
   novamente no Nexus, prepare e revise uma nova prévia e digite
   `CONFIRMAR ENVIO`. Abra o relatório final. `ENVIADO` indica
   aceitação por todos os destinatários no SMTP, sem garantia de entrega final.
4. Para `VERIFICAR_ENVIO` ou execução interrompida, confira o servidor SMTP e
   o registro persistido. A aplicação bloqueia novo envio da mesma operação
   ante incerteza, inclusive após reinício. Mantenha `idempotency.json` e os
   registros em backup e encaminhe a conciliação ao operador responsável.

Para suspender o envio, ajuste `WHIRLPOOL_SMTP_ENABLED=false` e reinicie
`ssw_web`. O histórico persistente da deduplicação vale para envios registrados
pela Whirlpool do Nexus. As marcações prévias de `EMAIL ENVIADO` da planilha
continuam sendo respeitadas.
