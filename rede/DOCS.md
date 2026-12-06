# Rede

Interface única para o **OPNsense** e o **Omada Controller**, na barra lateral do Home Assistant.

## Separadores

- **Clientes**: lista única com nome, IP, MAC, rede/VLAN, ligação (AP + SSID ou switch + porta), sinal Wi-Fi
  e reserva DHCP. Junta as reservas e leases do Kea DHCP do OPNsense, a tabela ARP e os clientes do Omada (pelo MAC).
  O nome vem, por esta ordem, da descrição da reserva, do hostname da reserva, do nome no Omada e do hostname do DHCP.
  O botão **Reservar** cria uma reserva com o IP atual.
- **Mapa**: árvore OPNsense → switch → APs (incluindo mesh) → clientes, com a cor do sinal; atualiza a cada 30 s.
  Portas do switch com vários equipamentos aparecem como um nó "Porta N" (switch não gerido ou hipervisor). O que só
  aparece na ARP do OPNsense fica pendurado na rede respetiva. Clicar num AP/switch recolhe ou abre os clientes.
- **Wi-Fi** (clientes Wi-Fi, na tabela ou ao clicar no cliente no mapa): religar o cliente para procurar o AP com
  melhor sinal, prendê-lo a um AP (útil para câmaras e IoT que ficam agarrados a um AP fraco) ou soltá-lo. Prender
  manda logo religar se o cliente estiver noutro AP. O cliente fica sem rede alguns segundos.
- **Reservas DHCP**: lista, cria, edita e apaga reservas em cada rede do Kea DHCP do OPNsense. Pode usar a descrição como
  nome do cliente no Omada.
- **HAProxy**: domínios publicados (frontend → backend → servidor), com o estado de cada servidor visto pelo HA (TCP),
  ligar/desligar e editar servidores, publicar um domínio novo e remover um domínio.

Todas as alterações pedem confirmação e são aplicadas logo (o OPNsense demora alguns segundos a aplicar).

## Configuração

| Opção | Descrição |
| --- | --- |
| `opnsense_url` | GUI do OPNsense, com a porta (ex. `https://192.168.1.1:8443`). |
| `opnsense_api_key` / `opnsense_api_secret` | Chave API (key e secret) de um utilizador só para o add-on. |
| `omada_url` | Omada Controller (ex. `https://192.168.1.2:8043`). |
| `omada_id` | `omadacId` do controller. |
| `omada_client_id` / `omada_client_secret` | Aplicação da Open API (modo *Client*), com permissão de escrita para mudar nomes e religar/prender clientes. |
| `verify_ssl` | Verificar certificados (desligado por defeito). |

### OPNsense

1. Plugins: **os-haproxy** (separador HAProxy). O DHCP tem de ser o **Kea** (*Services → Kea DHCP*).
2. Em *System → Access → Users* criar um utilizador só para o add-on (sem login na GUI) com os privilégios
   (testados no OPNsense 26.7):
   - `page-status-interfaces` (*Status: Interfaces*: redes e VLANs);
   - `page-system-gateways` (*System: Gateways*: para excluir as interfaces WAN);
   - `page-dhcp-kea-v4` (*Services: Kea DHCPv4*: leases, reservas e aplicar);
   - `page-diagnostics-arptable` (*Diagnostics: ARP Table*);
   - `page-services-haproxy` (*Services: HAProxy*).
3. No mesmo utilizador, em *API keys*, criar uma chave e copiar a key e o secret para as opções.

## Notas

- Só o proxy de ingress do Home Assistant consegue abrir a interface (pedidos de outros IPs recebem 403).
- Um domínio novo no HAProxy tem de estar coberto pelo certificado do frontend; senão o browser mostra um erro de
  certificado. O serviço novo fica no fim das ações do frontend.
- Usar `https://` no `opnsense_url`: a chave vai em autenticação básica.
- Um frontend é considerado **público** se escutar num endereço que não é de uma rede local (ex. `0.0.0.0`). Um
  frontend ligado só a um IP da LAN mas exposto por um port forward na WAN aparece como LAN: nesse caso não há aviso.
- Um serviço aparece como **LAN** quando a ação tem também uma ACL `src` só com redes privadas (ex. `192.168.0.0/16`).
- O estado "sem resposta" no HAProxy é uma ligação TCP feita a partir do HA; não é o health check do HAProxy.
