# Nexus Local Agent 0.2.16

- Corrige a serialização de datas nos checkpoints OP101/OP930 e preserva a retomada após falhas transitórias.
- Repete o envio de relatórios em erros HTTP transitórios, sem repetir a automação concluída.
- Cadastra novos dispositivos com chave corporativa rotativa, token individual provisório e vínculo após autenticação SSW.
- Aplica automaticamente o perfil operacional, mantendo bloqueios, revogações, auditoria e restrições administrativas.
- Simplifica o Access Center e oferece conexão Nexus automática, direta ou corporativa, com reconexão ao mudar de rede.
- Abre a interface mesmo sem internet e conserva tokens DPAPI, proxy, checkpoints, agendamentos e instalações existentes.
