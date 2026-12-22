# Nexus Local Agent 0.2.24

- Permite vários perfis SSW no mesmo computador, como ROD e BTR. Não é mais preciso desvincular um para usar o outro.
- Em Visão geral, escolha o perfil e use "Usar este perfil". "Adicionar perfil SSW" cadastra outro com a chave corporativa ou com um código de recuperação da TI.
- O pareamento atual vira o primeiro perfil automaticamente. Nenhum arquivo dele é movido ou alterado.
- Cada perfil tem dispositivo, token DPAPI, permissões, histórico, checkpoints e log próprios.
- Ao trocar, a janela do SSW é fechada e o novo perfil exige outro login. Uma sessão ROD nunca é usada em BTR, nem o contrário.
- A troca é recusada enquanto houver tarefa em andamento, OP930 pausada ou login SSW aberto.
- "Desvincular o perfil em uso" pede confirmação e preserva os demais perfis.
- Mantém o encerramento seguro no desligamento do Windows, a OP380 e a OP930 da 0.2.23.
- Inclui a unidade MDZ na OP380. A consulta da MDZ exige este agente ou superior.
- Ao atualizar da 0.2.21 ou anterior, use Sair no ícone da bandeja antes de instalar.
