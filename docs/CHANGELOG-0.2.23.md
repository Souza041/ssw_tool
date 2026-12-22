# Nexus Local Agent 0.2.23

- Passa a atender os domínios SSW ROD e BTR. O domínio é o da sessão autenticada, e o servidor define quais são aceitos.
- OP475/OP506, OP101, OP103 e OP930 enviam ao SSW o domínio da sessão, em vez de ROD fixo. Para ROD, os valores enviados não mudam.
- Na OP475 em BTR, o nome da unidade vem do cadastro do SSW. Para ROD, continua o nome atual.
- O aplicativo reconhece o vínculo de um usuário BTR e deixa de exibir "Aguardando login SSW".
- Inclui as correções de encerramento da 0.2.22: instalação em pasta, sem a pasta temporária `_MEI`, e saída segura em logoff e desligamento do Windows.
- Na atualização a partir da 0.2.21 ou anterior, use "Sair" na bandeja antes de instalar.
- AppId, diretório, inicialização automática, configuração, pareamento, credenciais DPAPI e checkpoints são preservados.
