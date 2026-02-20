# Teste de Navegação

Se você chegou até aqui, o menu lateral e os links internos estão funcionando perfeitamente! 

## Detalhes do Ambiente
| Componente | Status |
| :--- | :--- |
| **MkDocs** | Operacional  |
| **Nginx (Pod)** | Ativo  |
| **Kubernetes** | Bare-metal Proxmox  |
---
# Runbook: Deploy Manual do MkDocs

Este guia descreve os passos para realizar o build e a atualização manual da documentação no cluster.

## 1. Build Local

Prepare o ambiente e gere os arquivos estáticos:

```bash
source ~/kauan/mkdocs/bin/activate
cd ~/kauan/wp1-docs
mkdocs build
```

## 2. Sincronização com o Cluster

Utilize os comandos abaixo para atualizar o pod de teste `portal-teste`.

### Limpar o diretório do Nginx

```bash
kubectl exec portal-teste -- rm -rf /usr/share/nginx/html/*
```

### Copiar os novos arquivos

```bash
kubectl cp site/. portal-teste:/usr/share/nginx/html/
```

## 3. Validação

Verifique se a sincronização funcionou via port-forward:

```bash
kubectl port-forward portal-teste 8080:80
```
---
[← Voltar para a Home](index.md)
