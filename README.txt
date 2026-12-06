DYNASTY FAMILY v9.5 — Discord WARN modal 50035 fix

ПРИЧИНА:
Файл discord.py 2.7.1 discord/components.py, метод TextInput.to_dict(),
всегда включает ключ 'label': None при сериализации TextInput.
Если такой TextInput вложен в discord.ui.Label, Discord отклоняет форму:
Cannot set label on a TextInput in a Label component (HTTP 400/50035).
В v9.4 аргумент label убрали, но ключ продолжал присутствовать при отправке.

ИСПРАВЛЕНИЕ:
В warn_features.py добавлен ModalTextInput, который удаляет ключ 'label'
из фактически отправляемой структуры. Он использован в трёх модальных окнах:
- форма отработки варна (причина, дата, скриншот);
- поиск по имени выдавшего варн;
- указание причины отклонения.
Все исходные права, каналы, SQLite и тексты панелей сохранены.

УСТАНОВКА (GitHub -> Docker-хостинг):
1. Скопируйте/сохраните базу данных data/bot.sqlite3 на всякий случай.
2. В GitHub замените ТОЛЬКО warn_features.py на файл из этого архива.
3. Убедитесь, что новый класс ModalTextInput есть в загруженном файле.
4. Commit changes.
5. На хостинге выполните Rebuild / Redeploy, не только Restart.
6. Убедитесь, что запущен именно новый Docker-образ. Параметры .env
   и строку COPY в Dockerfile НЕ меняйте, если warn_features.py уже копируется.
7. Перезапустите Discord, затем заново нажмите 'Отработать варн'.

ПРОВЕРКА ПОЛУЧИВШЕЙСЯ ФОРМЫ НА ХОСТИНГЕ (если есть терминал):
python -c "from warn_features import WarnModal; f=WarnModal(None, 1); a=f.to_dict()['components']; print([('label' in x['component'], x['component']['type']) for x in a]); assert all('label' not in x['component'] for x in a if x['component']['type']==4)"

Ожидаемый вывод:
[(False, 4), (False, 4), (False, 19)]

Если увидите (True, 4), значит внутри контейнера остался старый код
или сериализатор был изменён. Проверить присутствие обновления:
grep -n 'class ModalTextInput' /app/warn_features.py

ПРОВЕРКА В РАЗРАБОТКЕ:
python test_modal_payload_v9_5.py
Это автономный тест формы, имитирующий сериализацию discord.py 2.7.1.
Он НЕ заменяет реальную проверку взаимодействия с Discord API.

ПРИМЕЧАНИЯ:
- Не публикуйте DISCORD_TOKEN / файл .env.
- Не удаляйте базу SQLite и не переустанавливайте систему заявок.
- Старое сообщение панели отработки можно не переопубликовывать.
