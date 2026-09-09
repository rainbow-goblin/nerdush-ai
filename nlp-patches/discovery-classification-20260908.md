# Классификация обхода 2026-09-08: 111 записей сбора → 67 машин
Источник: `obs-ansible_facts.json` (наблюдение обхода `c1b2a468`), `graph.json`, `obs-checkmk.json`, `ansible-hosts`.
Признак тождества: пересечение MAC **физических** интерфейсов. Виртуальные интерфейсы (`lo`, `virbr*`, `docker*`, `br-*`, `veth*`, `cilium*`, `lxc*`, `tun*`, `tap*`, `vnet*` и прочие) исключены — MAC моста libvirt по умолчанию совпадает на разных машинах и давал ложные объединения.

## Сводка
| Показатель | Значение |
|---|---|
| Записей сбора фактов | 111 |
| Различимых машин | 67 |
| Групп с объединением двух и более записей | 25 |
| Машин с ровно одним именем в Check_MK | 64 |
| Машин без имени в Check_MK | 3 |

## Машины, собранные под несколькими именами
| Каноническое имя (Check_MK) | hostname | Записей | Записи сбора | Доказательство (общий MAC) |
|---|---|---|---|---|
| `node2` | ceph-node2 | 10 | `192.168.73.202`, `192.168.73.203`, `192.168.73.205`, `agplenus-store.evogene.secure`, `agplenus-store.evogrid.internal`, `ip-store.evogene.secure`, `ip-store.evogrid.internal`, `lavie-store.evogene.secure`, `lavie-store.evogrid.internal`, `node2` | `d8:5e:d3:41:87:2c` |
| `node1` | ceph-node1 | 9 | `192.168.73.201`, `192.168.73.210`, `192.168.75.155`, `central-store.evogene.secure`, `central-store.evogrid.internal`, `node1`, `node1.evogrid.internal`, `operations-store.evogene.secure`, `operations-store.evogrid.internal` | `d8:5e:d3:41:87:62` |
| `intkvm1` | intkvm1 | 3 | `192.168.75.213`, `intkvm1`, `intkvm1.evogene.secure` | `80:18:44:e3:9e:54` |
| `intkvm2` | intkvm2 | 3 | `192.168.75.214`, `intkvm2`, `intkvm2.evogene.secure` | `00:25:90:7c:0d:6c` |
| `intkvm3` | intkvm3 | 3 | `192.168.75.212`, `intkvm3`, `intkvm3.evogene.secure` | `9c:69:b4:60:97:88` |
| `pve1` | pve1 | 3 | `192.168.22.124`, `192.168.75.24`, `pve1` | `d8:5e:d3:09:04:0b` |
| `— нет в Check_MK —` | pgnew | 2 | `192.168.75.220`, `pgnew.evogrid.internal` | `00:25:90:7e:20:02` |
| `agplenus-fepmonster` | agplenus-fepmonster | 2 | `agplenus-fepmonster`, `agplenus-fepmonster.evogrid.internal` | `74:56:3c:5d:4d:bd` |
| `monitoring` | monitoring | 2 | `monitoring`, `monitoring.evogene.secure` | `00:1b:21:93:e7:0c` |
| `nexus` | nexus | 2 | `nexus`, `nexus.evogene.secure` | `02:e2:c5:0f:10:03` |
| `nexus-ha` | nexus-ha | 2 | `nexus-ha`, `nexus-ha.evogene.secure` | `ee:ee:ee:22:01:49` |
| `postgres-hpc` | postgres-hpc | 2 | `postgres-hpc`, `postgres-hpc.evogene.secure` | `00:25:90:14:cc:f4` |
| `worker1-hpc` | worker1 | 2 | `worker1-22-hpc.evogene.secure`, `worker1-hpc` | `08:c0:eb:15:35:ec` |
| `worker10-hpc` | worker10 | 2 | `worker10-22-hpc.evogene.secure`, `worker10-hpc` | `b0:26:28:f2:18:76` |
| `worker2-hpc` | worker2 | 2 | `worker2-22-hpc.evogene.secure`, `worker2-hpc` | `20:47:47:84:59:4c` |
| `worker20-hpc` | worker20 | 2 | `worker20-22-hpc.evogene.secure`, `worker20-hpc` | `ee:ee:ee:21:00:20` |
| `worker21-hpc` | worker21 | 2 | `worker21-22-hpc.evogene.secure`, `worker21-hpc` | `ee:ee:ee:21:00:21` |
| `worker22-hpc` | worker22 | 2 | `192.168.21.22`, `worker22-hpc` | `ee:ee:ee:21:00:22` |
| `worker23-hpc` | worker23 | 2 | `worker23-22-hpc.evogene.secure`, `worker23-hpc` | `ee:ee:ee:21:00:23` |
| `worker24-hpc` | worker24 | 2 | `worker24-22-hpc.evogene.secure`, `worker24-hpc` | `ee:ee:ee:21:00:24` |
| `worker3-hpc` | worker3 | 2 | `worker3-22-hpc.evogene.secure`, `worker3-hpc` | `20:47:47:84:5d:14` |
| `worker4-hpc` | worker4 | 2 | `worker4-22-hpc.evogene.secure`, `worker4-hpc` | `20:47:47:84:54:04` |
| `worker5-hpc` | worker5 | 2 | `worker5-22-hpc.evogene.secure`, `worker5-hpc` | `a0:36:bc:cc:a4:92` |
| `worker6-hpc` | worker6 | 2 | `worker6-22-hpc.evogene.secure`, `worker6-hpc` | `a0:36:bc:cd:93:0d` |
| `worker7-hpc` | worker7 | 2 | `worker7-22-hpc.evogene.secure`, `worker7-hpc` | `00:25:90:5c:dd:b8` |

## Машины без имени в Check_MK
| hostname | fqdn | Записи сбора |
|---|---|---|
| pgnew | pgnew | `192.168.75.220`, `pgnew.evogrid.internal` |
| guest-vm | guest-vm.evogrid.internal | `guest-vm.evogrid.internal` |
| nikolayk-prd | nikolayk-prd.evogrid.internal | `nikolayk-prd.evogrid.internal` |

## Машины, собранные под одним именем

`agplenus-desktop`, `anatma-vm`, `boazm-prd`, `devopsidm`, `docker-cache`, `ds1`, `duduz-vm`, `evobmc`, `evoucsc`, `ex4550-01`, `gpu-dm`, `gpu-dm2`, `gpu-dm3`, `hamutale-prd`, `hamutale-vm`, `idm-replica-01`, `intkvm4`, `junos-310`, `junos-314`, `junos-nan-old`, `kvmk8s-1`, `kvmk8s-2`, `kvmk8s-3`, `kvmk8s-4`, `master1-hpc`, `master2-hpc`, `master3-hpc`, `master4-hpc`, `michala-vm`, `morank-vm`, `node3`, `postgres`, `pve2`, `pve3`, `qfx5110-02`, `robertoo-dm`, `robertoo-vm`, `shiraw-vm`, `taln-vm`, `yum-mirrors`
