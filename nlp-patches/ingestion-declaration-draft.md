# Объявление раскладки фактов обхода — проект для просмотра

**Основание:** полное наблюдение `ansible_facts` обхода от 8 сентября 2026, 112 машин, 7,1 МБ.
**Состояние репозитория:** `0.9.26`, патч `0029` наложен.
**Статус документа:** проект. Кода по нему не написано.

Все числа получены из выгрузки, ни одно не оценочное.

---

## 1. Зачем

Сейчас соответствие «факт источника → место в графе» нигде не записано. Оно существует
россыпью обращений по ключу в `topology/graph.py`: `data.get("ipv4")`, `data.get("addresses", [])`,
`facts.get("ansible_default_ipv4")`. У такого устройства три следствия, все наблюдаемые:

- обращение к несуществующему ключу молча возвращает пустоту — `data.get("addresses", [])`
  читает ключ, которого у фактов Linux нет вовсе, и потому всегда пуст;
- нельзя ответить на вопрос, какие собранные факты никуда не разложены;
- нельзя проверить, что новый источник разложен так же, как старый.

Объявление устраняет все три: назначение записывается декларативно, отсутствие назначения
становится измеримым, а обращение мимо объявления — ошибкой сборки.

---

## 2. Установление личности

### 2.1 Порядок признаков

Признаки применяются по убыванию надёжности. Первый, давший результат, решает.

| № | Признак | Различает | Ложные объединения | Применимость |
|---|---|---|---|---|
| 1 | `ansible_product_uuid` | 63 | **0** | значение не вырождено |
| 2 | пересечение MAC физических интерфейсов | 68 | **0** | есть хотя бы один физический интерфейс |
| 3 | `ansible_net_serialnum` | 5 | 0 | устройства NETCONF |

Вырожденными считаются значения `00000000-0000-0000-0000-000000000000`, `NA`, `None`,
`Not Specified`, пустая строка. У `postgres` UUID вырожден, и его различает только признак 2.

### 2.2 Признаки, которые участвовать не должны

| Признак | Почему отвергнут |
|---|---|
| `ansible_machine_id` | 20 групп ложных объединений: `worker20`…`worker24` имеют один идентификатор на пятерых |
| `ansible_ssh_host_key_*_public` | те же 20 групп — ключи хоста скопированы вместе с образом |
| `ansible_product_serial` | заглушки BIOS: `1234567890` у четырёх машин, `0123456789` у трёх |
| `ansible_hostname` | `ceph-node1`/`ceph-node2` — имена отменённого проекта, машинам не соответствуют |
| имя из обратного разрешения DNS | `agplenus-store.evogene.secure` и ещё девять — служебные адреса, а не машины |

Сохранять их в фактах нужно: расхождение между `machine_id` и `product_uuid` — это и есть
признак клонирования, полезный сам по себе. Решение о тождестве на них строить нельзя.

### 2.3 Признак физического интерфейса

Проверены три критерия, все дают 68 групп без ложных объединений:

| Критерий | Основание |
|---|---|
| наличие `pciid` | у 423 интерфейсов из 1763 |
| наличие `pciid` или `module` | то же множество |
| имя не из чёрного списка | список приходится вести вручную |

**Предлагается `pciid`** как основной: он берётся из данных, а не из списка, который надо
поддерживать. Чёрный список имён (`lo`, `virbr*`, `docker*`, `br-*`, `veth*`, `cilium*`, `lxc*`,
`tun*`, `tap*`, `vnet*`) остаётся запасным для источников без `pciid` и ведётся в `config.yml`.

Необходимость критерия доказана: MAC моста `virbr0` (`52:54:00:96:26:0c`) совпадает у
`intkvm1` и `intkvm3`, а `52:54:00:e4:39:53` — у `hamutale-prd` и `robertoo-dm`.

### 2.4 Именование

Каноническое имя принадлежит Check_MK. На выгрузке 64 машины из 67 отображаются ровно на одно
имя Check_MK, ни одной с двумя. `ansible_hostname`, `ansible_fqdn`, `ansible_nodename` и имена
обратного разрешения DNS сохраняются как псевдонимы с указанием происхождения и признаком
«не подтверждено Check_MK».

### 2.5 Право на подключение

В группу `[linux]` попадает машина, подтверждённая Check_MK или явной строкой базовой линии.
Обнаружение сканером такого права не даёт.

---

## 3. Таблица раскладки

Форма записи: **назначение ← поле источника**, источник, применимость, что означает пустота.

### 3.1 Личность

| Назначение | Поле источника | Источник | Применимость | Если пусто |
|---|---|---|---|---|
| `host.identity.uuid` | `ansible_product_uuid` | `ansible_setup` | не вырождено | `absent_by_state` |
| `host.identity.macs[]` | `ansible_<iface>.macaddress`, где есть `pciid` | `ansible_setup` | физический интерфейс | `not_applicable` |
| `host.identity.serial` | `ansible_product_serial` | `ansible_setup` | не заглушка | `absent_by_state` |
| `host.identity.board_serial` | `ansible_board_serial` | `ansible_setup` | — | `absent_by_state` |
| `host.identity.chassis_serial` | `ansible_chassis_serial` | `ansible_setup` | — | `absent_by_state` |
| `host.identity.machine_id` | `ansible_machine_id` | `ansible_setup` | — | `absent_by_state` |
| `host.identity.host_keys[]` | `ansible_ssh_host_key_*_public` | `ansible_setup` | — | `absent_by_state` |
| `host.identity.net_serial` | `ansible_net_serialnum` | `openssh_netconf` | устройство NETCONF | `not_applicable` |

`machine_id` и ключи хоста объявлены как **признаки**, а не как якоря: по ним считается
и показывается клонирование, решение о тождестве принимается без них.

### 3.2 Именование

| Назначение | Поле источника | Источник | Применимость | Если пусто |
|---|---|---|---|---|
| `host.naming.canonical` | `name` | `checkmk_livestatus` | хост в Check_MK | `source_failed` |
| `host.naming.aliases[].reported_hostname` | `ansible_hostname` | `ansible_setup` | — | `absent_by_state` |
| `host.naming.aliases[].fqdn` | `ansible_fqdn` | `ansible_setup` | — | `absent_by_state` |
| `host.naming.aliases[].nodename` | `ansible_nodename` | `ansible_setup` | — | `absent_by_state` |
| `host.naming.aliases[].domain` | `ansible_domain` | `ansible_setup` | — | `absent_by_state` |
| `host.naming.aliases[].dns` | `hostnames[]` | `nmap` | обратное разрешение дало ответ | `absent_by_state` |
| `host.naming.aliases[].inventory` | ключ записи | `ansible_inventory` | — | `not_applicable` |

Каждый псевдоним несёт источник и признак подтверждения Check_MK.

### 3.3 Адреса

| Назначение | Поле источника | Источник | Применимость | Если пусто |
|---|---|---|---|---|
| `host.addresses.primary` | `address` | `checkmk_livestatus` | хост в Check_MK | `source_failed` |
| `host.addresses.default_ipv4` | `ansible_default_ipv4.address` | `ansible_setup` | — | `absent_by_state` |
| `host.addresses.all_ipv4[]` | `ansible_all_ipv4_addresses` | `ansible_setup` | — | `absent_by_state` |
| `host.addresses.all_ipv6[]` | `ansible_all_ipv6_addresses` | `ansible_setup` | — | `absent_by_state` |
| `host.addresses.locally_reachable[]` | `ansible_locally_reachable_ips` | `ansible_setup` | — | `absent_by_state` |
| `host.addresses.observed[]` | `ip` | `nmap` | адрес отвечал | `absent_by_state` |

`ansible_all_ipv4_addresses` присутствует у 107 машин и **сейчас не читается построителем
графа вообще**. Это единственное поле, покрывающее все адреса машины независимо от того,
оформлены они вторичными на интерфейсе или отдельными интерфейсами.

### 3.4 Интерфейсы

| Назначение | Поле источника | Источник | Применимость | Если пусто |
|---|---|---|---|---|
| `interface.name` | ключ `ansible_interfaces[]` | `ansible_setup` | — | `source_failed` |
| `interface.mac` | `ansible_<iface>.macaddress` | `ansible_setup` | — | `absent_by_state` |
| `interface.ipv4` | `ansible_<iface>.ipv4.address` | `ansible_setup` | адрес назначен | `absent_by_state` |
| `interface.ipv4_secondaries[]` | `ansible_<iface>.ipv4_secondaries[].address` | `ansible_setup` | вторичные назначены | `absent_by_state` |
| `interface.ipv6` | `ansible_<iface>.ipv6.address` | `ansible_setup` | — | `absent_by_state` |
| `interface.physical` | наличие `ansible_<iface>.pciid` | `ansible_setup` | — | `not_applicable` |
| `interface.driver` | `ansible_<iface>.module` | `ansible_setup` | физический | `not_applicable` |
| `interface.speed` | `ansible_<iface>.speed` | `ansible_setup` | — | `absent_by_state` |
| `interface.mtu` | `ansible_<iface>.mtu` | `ansible_setup` | — | `absent_by_state` |
| `interface.active` | `ansible_<iface>.active` | `ansible_setup` | — | `absent_by_state` |

**`ipv4_secondaries` присутствует у 280 интерфейсов из 1763 и не читается никем.** Построитель
графа читает `data.get("addresses", [])` — ключ, существующий только у фактов NETCONF.
Это прямая причина того, что вторичные адреса не попадают в множество личности хоста.

### 3.5 Платформа, ёмкость, хранилище

Поля этих разделов уже читаются через `_SECTION_PREFIXES` в `hardware.py` и переносятся
в объявление без изменения смысла: `ansible_distribution*`, `ansible_kernel*`, `ansible_os_family`,
`ansible_architecture`, `ansible_virtualization_*`, `ansible_processor*`, `ansible_mem*`,
`ansible_swap*`, `ansible_devices`, `ansible_mounts`, `ansible_lvm`, `ansible_device_links`.

Смысл переноса — не изменить поведение, а сделать его объявленным и проверяемым.

### 3.6 Происхождение

| Назначение | Поле источника | Источник |
|---|---|---|
| `host.provenance.gather_subset` | `gather_subset` | `ansible_setup` |
| `host.provenance.collected_at` | `ansible_date_time.iso8601` | `ansible_setup` |
| `host.provenance.collector_address` | `ansible_env.SSH_CLIENT` | `ansible_setup` |
| `host.provenance.collector_user` | `ansible_env.USER` | `ansible_setup` |
| `host.provenance.interpreter` | `discovered_interpreter_python` | `ansible_setup` |

Сейчас происхождение не фиксируется ни в каком виде. Между тем `SSH_CLIENT` показывает два
источника сбора — `192.168.8.181` и `192.168.55.181`, — и это стоит знать при разборе расхождений.

---

## 4. Ключи без назначения

Из 113 содержательных ключей построитель графа читает 23, ещё 60 попадают в разделы показа
`hardware.py`. **47 ключей не читает никто.** Предлагаемое распоряжение:

**Объявить (18):** `ansible_machine_id`, `ansible_ssh_host_key_*_public` и их `_keytype` (8 ключей),
`ansible_nodename`, `ansible_locally_reachable_ips`, `ansible_default_ipv6`,
`ansible_distribution_major_version`, `ansible_distribution_minor_version`,
`ansible_distribution_release`, `ansible_kernel_version`, `ansible_swaptotal_mb`,
`ansible_swapfree_mb`, `ansible_memfree_mb`, `ansible_date_time`, `gather_subset`.

**Хранить без назначения, помечая `unmapped` (11):** `ansible_env`, `ansible_local`, `ansible_lsb`,
`ansible_flags`, `ansible_proc_cmdline`, `ansible_python`, `ansible_python_version`,
`ansible_selinux_python_present`, `ansible_system_capabilities`,
`ansible_system_capabilities_enforced`, `discovered_interpreter_python`.

**Не хранить (18):** `ansible_effective_group_id`, `ansible_effective_user_id`,
`ansible_real_group_id`, `ansible_real_user_id`, `ansible_user_dir`, `ansible_user_gecos`,
`ansible_user_gid`, `ansible_user_id`, `ansible_user_shell`, `ansible_user_uid`,
`ansible_distribution_file_parsed`, `ansible_distribution_file_path`,
`ansible_distribution_file_search_string`, `ansible_distribution_file_variety`,
`module_setup`, и три производных locale-ключа. Это свойства учётной записи сбора и
внутренние отметки Ansible; к машине они отношения не имеют.

Пометка `unmapped` — существующий статус из `evidence/records.py`, и она означает
именно то, что нужно: факт собран, сохранён, назначения не имеет. Аудит считает такие поля
на каждом обходе, и их число становится показателем, а не тайной.

---

## 5. Что это чинит

| Поломка | Наблюдение | Чем закрывается |
|---|---|---|
| 42 сбора из 111 не попадают в граф | ключ индекса обрезан по первой точке, поиск идёт полным именем | объявление задаёт форму ключа один раз |
| Вторичные адреса теряются | `data.get("addresses", [])` пуст для Linux | `interface.ipv4_secondaries` |
| 24 записи в `[unmonitored]` — дубликаты | личность не устанавливается | признаки из раздела 2 |
| Аппаратные идентификаторы не используются | собраны, лежат, не читаются | `host.identity.*` |
| Нельзя измерить потери | обращения по ключу россыпью | статус `unmapped` и аудит |

---

## 6. Требование к внедрению

Построитель графа читает факты **только** через объявление. Обращение по ключу мимо него —
ошибка, проверяемая тем же аудитом, что уже написан для `config.yml`. Без этого требования
объявление станет третьим необязательным слоем после `path_map.py` и реестра доказательств,
и проект такого не выдержит.

---

## 7. Вопросы к просмотру

1. Раздел 4, «не хранить» — 18 ключей. Согласны или что-то оставить?
2. `interface.physical` по `pciid`, а не по чёрному списку имён — возражений нет?
3. Именование назначений (`host.identity.*`, `interface.*`) — предложено мной, ничему
   существующему не наследует. Если у вас есть принятая схема, назовите, переделаю.
4. Порядок работ: объявление и перевод построителя графа на него одним шагом или двумя?
   Я за два — сначала объявление с параллельной проверкой на живых данных, затем снятие
   прямых обращений. Так расхождение будет видно до того, как старый путь исчезнет.
