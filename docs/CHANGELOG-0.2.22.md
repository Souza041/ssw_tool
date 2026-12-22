# Nexus Local Agent 0.2.22

- Corrige o aviso "Failed to remove temporary directory: ...\Temp\_MEI..." que bloqueava o desligamento do Windows. O Chromium e o driver do Playwright rodavam de dentro da pasta temporária do executável único e continuavam vivos depois do agente. O agente agora é instalado em pasta (onedir) e não cria mais `_MEI`.
- O agente trata logoff, desligamento e reinicialização: responde ao Windows, fecha o próprio Chromium e termina em até 4 segundos. O desligamento nunca é bloqueado.
- Com uma automação em andamento no desligamento, o agente espera até 1,5 segundo e termina sem fechar o navegador antes da tarefa. Assim a OP930 mantém o último checkpoint para retomada. Uma gravação OP380 interrompida continua sem reenvio automático.
- "Sair" na bandeja conclui a tarefa em andamento, cancela um login SSW pendente e só termina depois que o Chromium fechou. Durante a espera a janela mostra "Encerrando após concluir a tarefa".
- Processos filhos ficam presos ao agente por um Job Object do Windows: terminam com ele mesmo em caso de falha. Navegadores do usuário e de outros aplicativos não são afetados.
- O instalador pede o encerramento ao agente e não atualiza nem desinstala durante uma tarefa. O `taskkill` por nome foi removido.
- Na atualização a partir da 0.2.21 ou anterior, use "Sair" na bandeja antes de instalar. O instalador avisa se o agente ainda estiver aberto e encerra sozinho o executável antigo que tiver ficado preso.
- AppId, diretório, inicialização automática, configuração, pareamento, credenciais DPAPI e checkpoints são preservados.
