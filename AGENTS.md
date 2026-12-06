# Regras para agentes de IA (Claude e outros)

Estas regras aplicam-se a qualquer agente que altere este repositório.

## 1. Todas as alterações passam por Pull Request

- Nunca fazer commit nem push diretamente para `main`.
- Cada alteração é feita num branch próprio (ex.: `feat/...`, `fix/...`, `docs/...`) e entra em `main`
  só através de um Pull Request.

## 2. Conventional Commits

- Todos os commits e títulos de PR seguem [Conventional Commits](https://www.conventionalcommits.org/):
  `<tipo>(<âmbito opcional>): <descrição>`.
- Tipos: `feat`, `fix`, `docs`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `revert`.
- Âmbitos habituais: `clientes`, `mapa`, `dhcp`, `haproxy`, `opnsense`, `omada`, `addon`, `docs`.
- Alterações incompatíveis: `!` depois do tipo/âmbito e rodapé `BREAKING CHANGE:`.

## 3. Revisão de código independente antes do PR

- Antes de abrir um PR, o código tem de ser revisto por um revisor independente (outra sessão ou
  subagente de IA, que não escreveu a alteração), com o objetivo de encontrar o maior número possível
  de erros: lógica, chamadas à API do OPNsense/Omada, alterações que possam cortar o acesso à rede ou
  publicar serviços por engano, segurança do ingress, credenciais.
- Corrigir o que for encontrado e resumir a revisão (o que foi verificado e o que foi corrigido)
  na descrição do PR.

## 4. Segurança

- Este repositório é **público**: nunca fazer commit de credenciais, chaves API, IPs públicos ou nomes de
  domínio que não sejam necessários. As credenciais ficam nas opções do add-on.
- Alterações que escrevem no OPNsense (DHCP, HAProxy) têm de pedir confirmação na interface antes de aplicar.

## 5. Versões

- Cada PR que altere o add-on sobe `version` em `rede/config.yaml` e acrescenta uma entrada em `rede/CHANGELOG.md`.
