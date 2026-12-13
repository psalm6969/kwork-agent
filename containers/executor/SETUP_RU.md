# Этап 5. Установка на G и проверка контейнера

## Фактически использованный автономный режим на этом компьютере

Ubuntu и Docker уже установлены. Повторять установку и перезапуск WSL для обычной проверки не требуется. Каталог данных Docker находится внутри виртуального диска на G. Исходный код проектов и данные Windows не передаются в сборку.

Из обычного PowerShell при наличии локальных образов python:3.13-slim-bookworm и node:22-bookworm-slim

~~~powershell
Set-Location G:\codex\Kwork-AI-Agency
$env:DRY_RUN = '1'
.\.venv\Scripts\python.exe -B -X utf8 -m agency.container_check --offline-cache G:\WSL\agency-install-cache
~~~

В режиме --offline-cache в сжатый архив USTAR сборки включаются только Dockerfile, packages.py и два проверенных по хешам архива зависимостей из кэша на G. Образы уже импортированы, шаги сборки выполняются с --network=none. Docker Engine работает под Linux-пользователем с UID 1000. На компьютере при установке WSL не мог подключиться к внешним репозиториям, поэтому обычный режим с --pull может не сработать. Для автономного запуска сохраняйте кэш. Публичные ключи и индексы из каталога временной установки не меняют постоянные источники APT. Последующие обновления Docker потребуют доступа к подписанным пакетам.


Для Windows 11 LTSC x64 выбрана WSL 2 с отдельной Ubuntu 24.04 и Docker Engine в режиме rootless. Плата за API и подписка Docker Desktop не нужны. Сама подсистема WSL остаётся системным компонентом Windows. На G размещаются виртуальный диск Ubuntu, Docker Engine, кэш сборки и образы. Файлы обновлений Windows и файл подкачки могут занимать место на C.

## 1. Windows

В PowerShell **от имени администратора** выполните

~~~powershell
wsl --install --no-distribution --web-download
~~~

После успешного завершения сохраните работу и перезагрузите Windows. Если установка завершилась ошибкой, сохраните её код и текст. Не отключайте защиту Windows. Если уже есть зарегистрированная Ubuntu-24.04, не переустанавливайте её и не удаляйте.

В **обычном PowerShell** своего пользователя выполните

~~~powershell
wsl --update --web-download
wsl --set-default-version 2
New-Item -ItemType Directory -Force G:\WSL
wsl --install -d Ubuntu-24.04 --location G:\WSL\Ubuntu-24.04 --web-download
~~~

Задайте Linux-имя и отдельный пароль локально. Если Ubuntu не открылась, выполните `wsl -d Ubuntu-24.04`. При вводе пароля символы не отображаются. Для возврата в PowerShell введите `exit`.

~~~powershell
wsl -l -v
Get-ChildItem 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss' | ForEach-Object { Get-ItemProperty $_.PSPath | Select-Object DistributionName,Version,BasePath }
~~~

Ожидается Ubuntu-24.04 версии 2 с BasePath на G. При другой версии или папке остановитесь до установки Docker.

## 2. Docker Engine внутри новой Ubuntu

Для **новой** Ubuntu-24.04 и первого пользователя с UID 1000. Сценарий проверяет эти условия и systemd. Внутри Ubuntu он добавит подписанный репозиторий Docker, установит пакеты, остановит и отключит общесистемную службу Docker, настроит передачу ограничений CPU, памяти и процессов системной службе пользователя. Автозапуск агентства не настраивается.

В PowerShell выполните

~~~powershell
wsl -d Ubuntu-24.04 --cd / --exec bash /mnt/g/codex/Kwork-AI-Agency/containers/executor/setup-ubuntu.sh
~~~

Введите пароль Ubuntu при запросе sudo. Дождитесь сообщения о перезапуске дистрибутива. Сохраните все работы внутри этой Ubuntu и закройте её терминалы. Затем в PowerShell

~~~powershell
wsl --terminate Ubuntu-24.04
wsl -d Ubuntu-24.04
~~~

В открывшейся Ubuntu выполните

~~~bash
dockerd-rootless-setuptool.sh install
systemctl --user start docker
docker --host unix:///run/user/1000/docker.sock info
exit
~~~

В выводе должны присутствовать rootless, Cgroup Driver systemd и Cgroup Version 2. Не добавляйте пользователя в группу docker и не публикуйте TCP-сокет. При ошибке не запускайте исполнитель с sudo. Если PID 1 не systemd, проверьте [настройку systemd Microsoft](https://learn.microsoft.com/en-us/windows/wsl/systemd).

## 3. Проверка после установки

После подтверждения готовности Docker проверку может выполнить Codex. Для самостоятельного запуска из обычного PowerShell

~~~powershell
Set-Location G:\codex\Kwork-AI-Agency
$env:DRY_RUN = '1'
.\.venv\Scripts\python.exe -B -X utf8 -m agency.container_check
~~~

Сборка скачивает публичные базовые образы и два пакета по проверяемым хешам. В контекст сборки входят только Dockerfile и packages.py. Теги базовых образов подвижны, локальный запуск использует ID собранного образа. Сам контейнер запускается без сетевого доступа и без монтирования каталогов Windows. Входные данные передаются через stdin. До запуска клиентского кода проверяются UID, сетевые интерфейсы и лимиты cgroup. Затем проверяются офлайн-установка пакетов, сборка и тестирование Node.js, Python и 13 проверок сохранённых проектов. Успех только при сообщении PASS с ID образа. Первая сборка может занять несколько минут. Ключи и токены не нужны. Команда не снимает STOP и не запускает агентство.

Документация — [установка WSL](https://learn.microsoft.com/en-us/windows/wsl/install), [параметры WSL](https://learn.microsoft.com/en-us/windows/wsl/basic-commands), [Docker Engine для Ubuntu](https://docs.docker.com/engine/install/ubuntu/), [режим rootless](https://docs.docker.com/engine/security/rootless/), [ограничения ресурсов](https://docs.docker.com/engine/security/rootless/tips/).
