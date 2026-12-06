# Changelog

## 0.4.0

- **O add-on passa a falar com o OPNsense em vez do pfSense** (API MVC, autenticação com chave e segredo).
  - Clientes e mapa: leases do Kea DHCP e tabela ARP do OPNsense.
  - Reservas DHCP: reservas do Kea, por rede (subnet); aplicar reconfigura o Kea.
  - HAProxy: modelo do plugin os-haproxy (servidores, backends, ACLs e ações ligadas por UUID). Publicar um
    domínio cria servidor + backend + ACL `hdr` + ação `use_backend` e junta a ação ao frontend; remover desfaz.
    A configuração é testada (configtest) antes de aplicar.
  - Serviços com uma ACL de origem só de redes privadas aparecem como **LAN**, mesmo num frontend público.
- BREAKING CHANGE: as opções `pfsense_url` e `pfsense_api_key` são substituídas por `opnsense_url`,
  `opnsense_api_key` e `opnsense_api_secret`. O pfSense deixa de ser suportado (usar a 0.3.0).

## 0.3.0

- Clientes Wi-Fi: botão **Wi-Fi** na tabela e no mapa (ao clicar no cliente) para:
  - **religar** o cliente (desliga-o para voltar a ligar, normalmente ao AP com melhor sinal);
  - **prender** a um AP (e religar logo, se estiver noutro);
  - **soltar** um cliente preso.
- Mostra o AP atual, o sinal, o canal e se o cliente está preso a algum AP.

## 0.2.1

- Corrige o erro "Cannot read properties of null" depois de atualizar: o browser misturava o index.html novo com o app.js antigo em cache. Os ficheiros levam agora a versão no URL e são sempre revalidados.

## 0.2.0

- Mapa novo em árvore horizontal (SVG próprio, sem vis-network): linhas curvas, ícones por tipo, clientes em cápsulas,
  Wi-Fi e mesh a tracejado com a cor do sinal, canais e número de clientes por AP.
- Usa a topologia do Omada (v2): mostra a cadeia mesh entre APs.
- Portas do switch com vários equipamentos aparecem como nó intermédio (switch não gerido / hipervisor).
- Atualiza sozinho a cada 30 s com animação; zoom, posição e ramos recolhidos ficam guardados.
- Procurar, ajustar, expandir/recolher; clicar num AP/switch recolhe os clientes.

## 0.1.0

- Primeira versão: lista única de clientes (pfSense + Omada), mapa da rede, reservas DHCP e HAProxy.
