# Diretrizes de Documentação Técnica - Testbed 5G

Este documento consolida os padrões de documentação e decisões de arquitetura para o gerenciamento do portal MkDocs e do ambiente Kubernetes.

---

## 1. Estrutura de Repositório (MkDocs)

A organização das pastas no diretório `docs/` deve seguir a lógica de ciclo de vida do projeto para garantir escalabilidade:

- **onboarding/**: Documentos de boas-vindas, configuração de ambiente e tutoriais iniciais.
- **architecture/**: Documentação de design de alto nível (HLD), registros de decisão (ADR) e mapeamento de rede.
- **operations/**: Procedimentos operacionais divididos em `runbooks/` (crise) e `post-mortems/` (análise de falhas).
- **guides/**: Guias do tipo "How-to" para tarefas técnicas específicas e recorrentes.

### Plugins Recomendados (mkdocs.yml)
- **multirepo**: Para centralizar documentação de múltiplos repositórios (ex: Open5GS, srsRAN).
- **mkdocstrings**: Para extração automática de documentação de código.

---

## 2. Formatos e Templates de Documentos

### A. Issues e Tarefas (GitLab)
Devem transformar atividades gerais em tarefas de engenharia acionáveis.
- **Estrutura**: Objetivo, Checklist de implementação, Critérios de Aceite (Definition of Done) e Referências Técnicas.

### B. Arquitetura (Três Pilares)
1. **High-Level Design (HLD)**: Diagramas de blocos demonstrando a interação entre Proxmox, nós do Kubernetes e componentes do Core 5G.
2. **Architecture Decision Records (ADR)**: Registro formal de escolhas tecnológicas (ex: escolha do CNI), contendo Contexto, Decisão e Consequências.
3. **Mapeamento de Rede**: Tabela técnica detalhando VLAN IDs, sub-redes Kube-OVN e definições de rede Multus (N2, N3 e N6).

### C. Runbooks vs. How-to Guides
- **Runbook**: Focado em execução sob pressão. Instruções passo a passo, checklists e procedimentos de recuperação de falhas críticas.
- **How-to Guide**: Focado em aprendizado e transferência de conhecimento. Explica como realizar uma configuração específica de forma didática.

### D. Post-mortem
Documento gerado após incidentes críticos.
- **Estrutura**: Resumo do impacto, linha do tempo, análise de causa raiz (5 porquês) e plano de ação preventivo.

### E. Onboarding e Tutorial "Minimum Viable Product"
Trilha de aprendizado para novos membros:
1. **Setup**: VPN, chaves SSH e configuração do Kubectl.
2. **Contexto**: Leitura obrigatória da arquitetura atual.
3. **Primeira Vitória**: Tutorial prático de validação (ex: teste de ping entre pods em redes distintas) para garantir que o ambiente do aluno está operacional.

---