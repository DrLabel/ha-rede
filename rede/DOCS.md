# Rede

Interface única para o **pfSense** e o **Omada Controller**, na barra lateral do Home Assistant.

## Separadores

- **Clientes**: lista única com nome, IP, MAC, rede/VLAN, ligação (AP + SSID ou switch + porta), sinal Wi-Fi
  e reserva DHCP. Junta as reservas e leases do DHCP do pfSense, a tabela ARP e os clientes do Omada (pelo MAC).
  O nome vem, por esta ordem, da descrição da reserva, do hostname da reserva, do nome no Omada e do hostname do DHCP.
  O botão **Reservar** cria uma reserva com o IP atual.
- **Mapa**: árvore pfSense → switch → APs (incluindo mesh) → clientes, com a cor do sinal; atualiza a cada 30 s.
  Portas do switch com vários equipamentos aparecem como um nó "Porta N" (switch não gerido ou hipervisor). O que só
  aparece na ARP do pfSense fica pendurado na rede respetiva. Clicar num AP/switch recolhe ou abre os clientes.
- **Wi-Fi** (clientes Wi-Fi, na tabela ou ao clicar no cliente no mapa): religar o cliente para procurar o AP com
  melhor sinal, prendê-lo a um AP (útil para câmaras e IoT que ficam agarrados a um AP fraco) ou soltá-lo. Prender
  manda logo religar se o cliente estiver noutro AP. O cliente fica sem rede alguns segundos.
- **Reservas DHCP**: lista, cria, edita e apaga reservas em cada interface do pfSense. Pode usar a descrição como
  nome do cliente no Omada.
- **HAProxy**: domínios publicados (frontend → backend → servidor), com o estado de cada servidor visto pelo HA (TCP),
  ligar/desligar e editar servidores, publicar um domínio novo e remover um domínio.

Todas as alterações pedem confirmação e são aplicadas logo (o pfSense aplica em segundo plano, demora alguns segundos).

## Configuração

| Opção | Descrição |
| --- | --- |
| `pfsense_url` | GUI do pfSense, com a porta (ex. `https://192.168.1.1:8443`). |
| `pfsense_api_key` | Chave do pacote [REST API v2](https://pfrest.org) (`X-API-Key`). |
| `omada_url` | Omada Controller (ex. `https://192.168.1.2:8043`). |
| `omada_id` | `omadacId` do controller. |
| `omada_client_id` / `omada_client_secret` | Aplicação da Open API (modo *Client*), com permissão de escrita para mudar nomes e religar/prender clientes. |
| `verify_ssl` | Verificar certificados (desligado por defeito). |

### pfSense

1. Instalar o pacote REST API v2 da versão certa do pfSense
   (`pkg-static add -f https://github.com/jaredhendrickson13/pfsense-api/releases/download/<versão>/pfSense-<versão-pfSense>-pkg-RESTAPI.pkg`).
   O pacote tem de ser reinstalado depois de cada upgrade do pfSense.
2. Em *System → REST API → Settings* ativar **Key** como método de autenticação.
3. Criar um utilizador só para o add-on, com os privilégios:
   - `api-v2-services-haproxy-*` (sem os `*s-delete`/`*s-put` em massa);
   - `api-v2-services-dhcp-servers-get`, `api-v2-services-dhcp-server-get`,
     `api-v2-services-dhcp-server-static-mappings-get`, `api-v2-services-dhcp-server-static-mapping-{get,post,patch,delete}`,
     `api-v2-services-dhcp-server-apply-{get,post}`;
   - `api-v2-status-dhcp-server-leases-get`, `api-v2-diagnostics-arp-table-get`,
     `api-v2-interfaces-get`, `api-v2-interface-vlans-get`;
   - `api-v2-auth-key-post` (para gerar a chave com esse utilizador).

## Notas

- Só o proxy de ingress do Home Assistant consegue abrir a interface (pedidos de outros IPs recebem 403).
- Um domínio novo no HAProxy tem de estar coberto pelo certificado do frontend: o pfSense acrescenta essa condição
  a cada `use_backend` e responde 503 aos outros domínios.
- O estado "sem resposta" no HAProxy é uma ligação TCP feita a partir do HA; não é o health check do HAProxy.
