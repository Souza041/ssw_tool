# Nexus Local Agent 0.2.18

- OP930 mantém o lease durante falhas transitórias de proxy no heartbeat, com nova tentativa dentro da janela segura; HTTP 407 e perda persistente continuam interrompendo a execução.
- A OP101 reutiliza a consulta por CTRC no mesmo job e informa registros, consultas lógicas, tentativas HTTP, cache e retries. O XML reutiliza resultados por CTRC e sequencial.
- O backend evita transações de escrita ao sincronizar permissões operacionais inalteradas.
- O dashboard mostra a soma dos valores de carga conhecidos com indicação de cobertura parcial e reutiliza o Excel de volume enquanto a versão publicada não muda.
- Preserva pareamento, revogação, DPAPI, checkpoints OP101/XML, proxy, OC52, OP380 e as demais automações da 0.2.17.
