# Cadastro automático do Nexus Local Agent

O administrador ativa `NEXUS_LOCAL_AGENT_PAIRING_ENABLED=true` e mantém as allowlists
globais e de delegação existentes. A chave corporativa é gerada no Access Center ou,
na primeira instalação da VPS, com `scripts/nexus_local_agent_admin.py
--rotate-registration-key` usando o arquivo privado `--env-file`. A chave é exibida
uma vez; o banco guarda somente salt e hash derivado com scrypt. Distribua a chave
por canal corporativo controlado. Ela não pertence ao instalador, a arquivos de
configuração do agente ou ao código da interface.

No primeiro início, o aplicativo pede a chave e cadastra um dispositivo provisório.
Esse token individual, protegido por DPAPI no Windows, alcança apenas o canal de
autenticação SSW; não pode reivindicar automações. O usuário entra no portal Nexus
com domínio `ROD`, seu usuário SSW e o identificador exibido no aplicativo. O
Chromium local confirma o login e o backend vincula a identidade ao dispositivo.
Somente então o agente recebe as tarefas permitidas pelo perfil, pelas allowlists
globais e pelos bloqueios existentes. Um perfil já registrado preserva suas
restrições; um perfil novo recebe o teto operacional configurado. A chave pode ser
rotacionada sem invalidar tokens individuais já emitidos.

O Access Center mostra usuários, dispositivos, estado, conectividade, versão,
último contato e históricos. Bloqueio de usuário e revogação de dispositivo
continuam imediatos para novas tarefas. Pedidos antigos de pareamento deixam de
ser aceitos após configurar a chave; agentes antigos já pareados continuam válidos.

O backend confia na confirmação enviada pelo agente registrado depois que o
Chromium local valida o SSW, como no login remoto anterior. Sem um serviço de
identidade corporativo ou prova SSW verificável no servidor, o backend não consegue
atestar independentemente que um cliente modificado realizou login real. Por isso,
a chave corporativa deve ser tratada como credencial privilegiada de cadastro.
