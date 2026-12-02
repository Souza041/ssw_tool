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
| `WHIRLPOOL_MAIL_SUBJECT`, `WHIRLPOOL_MAIL_BODY` | Assunto e corpo em texto aprovados para a operação. Use `$planta` e `$transporte` se o modelo exigir substituição. O repositório não contém o texto comercial legado. Campo vazio bloqueia a preparação da prévia. |
| `WHIRLPOOL_SMTP_ENABLED` | Mantenha `false` para a primeira validação. Em `true`, ainda exige o modo de produção e confirmação de cada prévia. |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_TIMEOUT` | Configuração SMTP compartilhada já existente. A porta 465 usa TLS implícito e as demais usam STARTTLS. |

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
2. Confira destinatários da aba `email`, assunto, corpo e os dois PDFs de cada
   transporte. Um transporte com destinatários ou estados divergentes fica
   bloqueado para revisão.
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
