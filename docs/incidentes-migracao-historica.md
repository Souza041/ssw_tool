# Migração histórica de Incidentes

A validação que compara o ctime do snapshot de incidentes e do volume OP930 é
frágil em arquivos restaurados ou copiados. No Linux, ctime indica alteração dos
metadados do inode. No Windows, o ctime usado atualmente reflete a criação do
arquivo. Nenhum deles identifica a execução que publicou o par.

Na migração histórica, substituir essa heurística por uma identidade comum de
publicação para os dois arquivos, preservando a validação de cobertura do volume.
A divergência observada em 11/12/2026 foi resolvida desativando o cache do
navegador. Não houve evidência de quebra da validação de volume em produção.
