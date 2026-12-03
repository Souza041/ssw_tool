# Nexus Local Agent 0.2.8

## Arquitetura

`windows_app.py` mantém pareamento, configuração, proxy e o motor operacional. A janela Qt em
`desktop.py` apenas apresenta estados e comanda preferências. O executor e o heartbeat continuam
na thread operacional; minimizar ou fechar a janela não encerra jobs. O histórico local grava
somente horário, identificador da tarefa e resultado, sem payloads ou credenciais.

## Proxy e correção residencial

A conexão Nexus e a conexão SSW têm seletores independentes. O padrão preserva a política
corporativa. O usuário pode escolher DIRECT para cada destino; nesse caso, não há fallback para
o proxy Rodobras. O proxy personalizado Nexus é validado e não aceita credenciais na URL.

Na descoberta WinHTTP, `12180` permite DIRECT somente quando WPAD automático era o único sinal
de proxy. Um PAC explícito, um proxy estático ou qualquer erro inesperado continuam bloqueando
a tentativa. Um resultado DIRECT de PAC continua distinto da ausência de infraestrutura WPAD.
Proxies estáticos e regras `no_proxy` fornecidos pelo Windows continuam em vigor. Códigos WinHTTP
são registrados sem URL, credenciais ou PAC e aparecem no diálogo de pareamento e no diagnóstico.
HTTPS e a autorização do servidor permanecem obrigatórios.

Referências WinHTTP: [erros](https://learn.microsoft.com/en-us/windows/win32/winhttp/error-messages),
[configuração do usuário](https://learn.microsoft.com/en-us/windows/win32/api/winhttp/ns-winhttp-winhttp_current_user_ie_proxy_config),
[autodescoberta](https://learn.microsoft.com/en-us/windows/win32/api/winhttp/nf-winhttp-winhttpgetproxyforurl).

## Build e instalação

No Windows, com Python 3.12, Inno Setup 6 e acesso à distribuição de pacotes:

```powershell
powershell -ExecutionPolicy Bypass -File scripts/build_windows_agent.ps1 -Version 0.2.8
```

O instalador e `SHA256SUMS.txt` ficam em `dist/installer/0.2.8/`. O build não remove
`dist/installer/0.2.7/`. O instalador por usuário substitui o executável anterior e preserva
`%LOCALAPPDATA%/Nexus/Agent`, incluindo pareamento, Credential Manager, `runtime.env`,
preferências e histórico. A primeira execução abre a janela. O fechamento a recolhe à bandeja.
Uma segunda execução restaura a janela existente.

Para atualizar, encerre ou aguarde os jobs em andamento e execute o instalador manualmente.
O aplicativo baixa por HTTPS do servidor pareado e verifica tamanho e SHA-256 antes de salvar.
Ele não executa o instalador automaticamente. Se o instalador possuir assinatura digital,
verifique-a com `Get-AuthenticodeSignature` antes da distribuição. Não publique builds sem
assinatura quando a política corporativa a exigir.

## Publicação na VPS

O diretório padrão de releases é `/var/lib/nexus/agent-releases`; pode ser alterado com
`NEXUS_AGENT_RELEASE_DIR`. Dê permissão de escrita somente ao serviço Nexus e aos
administradores de publicação. O painel `/admin/agent-releases` exige login administrativo e
CSRF. O painel aceita `NexusAgentSetup.exe` ou o nome versionado produzido pelo build.

Exemplo de publicação administrativa via shell, após copiar o instalador validado e um changelog
para a VPS (nenhum comando abaixo foi executado na VPS):

```bash
cd /opt/ssw_tool_multiuser
sha256sum /tmp/NexusAgentSetup.exe
sudo -u nexus NEXUS_AGENT_RELEASE_DIR=/var/lib/nexus/agent-releases \
  python -m scripts.nexus_agent_release publish /tmp/NexusAgentSetup.exe \
  --version 0.2.8 --minimum-version 0.2.7 --policy recommended \
  --changelog /tmp/agent-028.md --sha256 SHA256_CONFIRMADO
```

O release é publicado em diretório novo e imutável, com manifesto contendo versão, SHA-256,
tamanho, data, changelog, política e versão mínima. `current.json` aponta para a versão ativa.
`history.jsonl` registra ativações. Para rollback administrativo:

```bash
cd /opt/ssw_tool_multiuser
sudo -u nexus NEXUS_AGENT_RELEASE_DIR=/var/lib/nexus/agent-releases \
  python -m scripts.nexus_agent_release activate 0.2.7
```

Políticas `optional` e `recommended` avisam sem bloquear jobs. `required` impede novas
claims de agentes que anunciam versão inferior à mínima, sem interromper leases em execução.
Agentes legados sem versão anunciada continuam compatíveis.

## Verificações

Os testes WinHTTP internos simulam APIs nativas para 12180 residencial, PAC funcional,
PAC indisponível, DIRECT explícito, proxy estático e falhas inesperadas. Testes Qt usam o
backend offscreen. A suíte completa deve ser executada com diretório temporário externo ao
repositório; quando o sandbox do Windows gera caminhos longos demais, execute os testes
Whirlpool com `--basetemp` em um caminho curto e os testes que exigem diretório externo
separadamente.

Build local de 02/12/2026:

- `dist/installer/0.2.8/NexusAgentSetup-0.2.8.exe`: 378.875.646 bytes.
- SHA-256: `b0120bcf9a31902fcea96068fc6dd7ca9711af6808d95ac43b576873f1502168`.
- O executável instalado respondeu a `--help` com código 0; a instalação isolada e a
  desinstalação terminaram com código 0. O hash do executável instalado corresponde ao build.
- Regressão: 1.686 testes aprovados, 21 ignorados e 2 executados separadamente com aprovação;
  217 subtestes aprovados. O isolamento é necessário por requisitos opostos de caminho
  temporário de alguns testes e pelo limite de caminho do sandbox Windows.
- WinHTTP neste computador: autodetecção sem WPAD; `_proxy_session()` escolheu DIRECT.
- O instalador local está sem assinatura Authenticode. Assine e valide antes da publicação
  se a política corporativa exigir assinatura.

Não houve publicação na VPS, push, instalação em produção ou operação real no SSW.
