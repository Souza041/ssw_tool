# Nexus 0.2.22 · encerramento do agente Windows

Release somente do agente: não há mudança de API, schema, allowlist ou backend. O backend em produção não precisa de deploy. Publicação e instalação são manuais; a 0.2.21 não foi sobrescrita.

## Causa

| Defeito | Correção |
| --- | --- |
| No onefile, `chrome.exe` e `node.exe` rodavam de `%TEMP%\_MEI...`. Vivos após o agente, impediam o bootloader de apagar a pasta, e ele abria o aviso que segura o desligamento. | Pacote onedir em `{app}\_internal`. Não há pasta temporária a apagar. |
| `_BrowserWorker.close()` retornava antes de o Chromium fechar, e o processo terminava no meio do fechamento. | `close()` espera a thread do navegador terminar. |
| Um login SSW pendente retinha o lock das sessões por até 15 minutos, bloqueando a saída. | O login é cancelável, e o cancelamento não depende desse lock. |
| Não havia tratamento de `WM_QUERYENDSESSION` e `WM_ENDSESSION`. | `modules/local_agent/lifecycle.py`, com prazo total de 4 s. |
| Filhos sobreviviam a um término abrupto. | Job Object com `KILL_ON_JOB_CLOSE`, só para descendentes do agente. |

## Artefatos

| Arquivo | SHA256 | Bytes |
| --- | --- | ---: |
| `NexusAgentSetup-0.2.22.exe` | `d7d2cf997d97bdbe008bc12eb10ab34439a2911acf15a92752a64feb532eb811` | 270.164.733 |
| `NexusAgent.exe` (dentro do instalador) | `346eccd8fd15c6963b0646055df7b6b2d0927edabfc1e40584a0a47c123b1595` | |
| `NexusAgentSetup-0.2.21.exe` (inalterado) | `77fff653e4c7cb25fb6b2f2608af2391f9ac8a6d39e997f1813817127893c654` | 378.059.370 |

Sem assinatura Authenticode, como nas versões anteriores. O pacote instalado ocupa cerca de 850 MB em `{localappdata}\Programs\Nexus Local Agent`; antes, espaço semelhante era extraído em `%TEMP%` a cada abertura.

## Validação

Feita com o pacote real, Chromium real na tela de login do SSW e servidor Nexus simulado, em perfil isolado. O agente instalado, o pareamento e o servidor de produção não foram usados. Em todos os cenários não sobrou processo do agente nem pasta `_MEI`, e configuração e checkpoints ficaram idênticos.

| Cenário | Resultado |
| --- | --- |
| Sair (mesma rotina acionada pela bandeja) | 1 a 2 s |
| Desligamento e logoff (`WM_QUERYENDSESSION`/`WM_ENDSESSION`) | cerca de 1 s, sem bloqueio |
| Término abrupto do processo | filhos encerrados em 0,2 s |
| Segunda abertura e nova abertura após encerrar | instância única mantida |
| 0.2.22 sobre 0.2.22 em execução | atualizado |
| 0.2.21 aberta | instalador recusa e pede "Sair"; o agente segue vivo |
| 0.2.21 com bootloader preso | bootloader encerrado e versão atualizada |
| Rollback para 0.2.21 com a 0.2.22 em execução | instalado |
| Desinstalação com o agente em execução | removido; dados do usuário mantidos |
| Chromium independente aberto durante os testes | intacto |

Os testes de instalador usaram o mesmo script com outro AppId, sem atalhos e sem compressão. Tarefa ativa durante desligamento, saída e atualização é coberta por testes automatizados.

**Pendente:** um desligamento real do Windows e o clique no menu da bandeja, que não foram executados na estação. Teste mínimo em uma estação:

1. Instale a 0.2.22, faça login no SSW pelo Nexus e deixe o Chromium aberto.
2. Reinicie o Windows. Não deve aparecer aviso do Nexus.
3. Confira em `%LOCALAPPDATA%\Nexus\Agent\agent.log` a linha `Fim de sessao do Windows tarefa=- chromium_fechado=True` e que o agente voltou pareado.
4. Use "Sair" na bandeja e confira a linha `Encerramento concluido worker=True chromium=True`.

## Publicação

Transfira `NexusAgentSetup-0.2.22.exe` e `CHANGELOG-0.2.22.md` para `/home/automacao/nexus-release-0222/`. Na VPS:

```bash
set -euo pipefail
cd /home/automacao/bots/ssw_tool
R=/home/automacao/nexus-release-0222
/home/automacao/venv/bin/python -m scripts.nexus_agent_release \
  --root /var/lib/nexus/agent-releases publish "$R/NexusAgentSetup-0.2.22.exe" \
  --version 0.2.22 --minimum-version 0.2.7 --policy optional \
  --changelog "$R/CHANGELOG-0.2.22.md" \
  --sha256 d7d2cf997d97bdbe008bc12eb10ab34439a2911acf15a92752a64feb532eb811
```

## Rollback

```bash
cd /home/automacao/bots/ssw_tool
/home/automacao/venv/bin/python -m scripts.nexus_agent_release --root /var/lib/nexus/agent-releases activate 0.2.21
```

Nas estações, execute o instalador 0.2.21 por cima. A pasta `_internal` que sobra não é usada pela 0.2.21 e é substituída na próxima atualização.

## Pastas `_MEI` antigas

As versões anteriores podem ter deixado pastas `_MEI*` em `%TEMP%`, com cerca de 250 MB ou mais cada. O instalador não as apaga, porque outros programas feitos com PyInstaller usam o mesmo prefixo. As que contêm `playwright-browsers` são do Nexus e podem ser removidas com o agente fechado.
