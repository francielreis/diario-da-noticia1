# Passkeys no painel administrativo (rascunho para testes)

Esta branch **não está publicada**. Login por senha continua disponível.

## Antes de testar
1. Configurar no ambiente de testes `PASSKEY_ORIGIN=https://DOMINIO-EXATO` (sem barra final).
2. Manter `SECRET_KEY`, `ADMIN_USER`, `ADMIN_PASSWORD` e HTTPS configurados.
3. Instalar `requirements.txt`. O módulo cria somente a tabela `admin_passkeys`; não modifica notícias nem patrocinadores.
4. Entrar com usuário/senha, visitar `/admin` ainda autenticado e clicar em **Cadastrar biometria deste aparelho**.
5. Sair e usar **Entrar com biometria / passkey**.
6. Verificar Chrome Android, cancelamento, ausência de passkey, login com senha e falhas de rede.

## Segurança
- A biometria fica no dispositivo; o servidor armazena somente chave pública, ID da credencial e contador.
- O navegador pode oferecer digital, rosto ou PIN; não há garantia de uso de rosto.
- O cadastro exige sessão administrativa, token CSRF e confirmação do autenticador.
- O login valida challenge de uso único, origem, RP ID, assinatura e verificação de usuário.
- Não usar o banco de produção para testes iniciais.
- Testar autenticação, recuperação de conta, limites de tentativas e integração antes de mesclar.
- O endpoint `/admin/passkeys/revoke` está disponível apenas para administradores autenticados; interface de gerenciamento ainda deve ser criada.
- **Pendente:** testes automatizados, revisão de segurança, limites de requisições e validação de migração em ambiente de testes. Não mesclar/publicar sem essas etapas.
